"""单日早盘采集入口。节假日由外部交易日调度器跳过。"""
import argparse
import hashlib
import ssl
import requests
from datetime import timedelta
from io import BytesIO
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory

import pandas as pd

from market import trading_day
from morning_force import OUTPUT_DIR, now


def slots(at):
    if at.weekday() >= 5:
        return
    start = at.replace(hour=9, minute=35, second=0, microsecond=0)
    for i in range(19):  # 09:35 .. 11:05，给 10:30 的信号留下 30 分钟验证期
        target = start + timedelta(minutes=5*i)
        if at < target + timedelta(minutes=1):
            yield target


def industries(data, day):
    data = data.copy()
    for col in ("计入日期", "更新日期"):
        data[col] = pd.to_datetime(data[col], errors="coerce").dt.date
    data = data[(data["计入日期"] <= day) & (data["更新日期"] <= day)]
    data = data.sort_values(["计入日期", "更新日期"]).drop_duplicates("股票代码", keep="last")
    code = data["股票代码"].astype(str).str.zfill(6)
    industry = data["行业代码"].astype(str)
    valid = code.str.fullmatch(r"[0-9]{6}") & industry.str.fullmatch(r"[0-9]{6}")
    return pd.DataFrame(dict(code=code[valid], sector="SW"+industry[valid].str[:2],
                             updated=data.loc[valid, "更新日期"]))


def download_sw():
    url = "https://www.swsresearch.com/swindex/pdf/SwClass2021/StockClassifyUse_stock.xls"
    headers = {"User-Agent":"Mozilla/5.0", "Referer":"https://www.swsresearch.com/"}
    try:
        response = requests.get(url, headers=headers, timeout=20)
    except requests.exceptions.SSLError:
        # 仅在本站证书链缺少中间证书时补齐，仍由受信任根验证。
        issuer = requests.get("https://cacerts.digicert.com/GeoTrustG2TLSCNRSA4096SHA2562022CA1.crt", timeout=10)
        issuer.raise_for_status()
        if hashlib.sha256(issuer.content).hexdigest() != "05dc9edc0fddfa975a1432ef806ec780078b5362ad45af76db15c907630db25d":
            raise ValueError("申万中间证书指纹已变化")
        with TemporaryDirectory() as folder:
            bundle = Path(folder)/"sw.pem"
            roots = Path(requests.certs.where()).read_bytes()
            bundle.write_bytes(roots+b"\n"+ssl.DER_cert_to_PEM_cert(issuer.content).encode("ascii"))
            response = requests.get(url, headers=headers, verify=str(bundle), timeout=30)
    response.raise_for_status()
    return response.content


def component_table():
    import akshare as ak
    groups = ak.index_first_info_sw().drop_duplicates("行业代码")
    if len(groups) < 31:
        raise ValueError("申万一级行业清单不完整")
    parts = []
    for _, group in groups.iterrows():
        time.sleep(3)
        try:
            frame = ak.index_third_cons_sw(symbol=group["行业代码"])
        except ValueError as exc:
            raise ValueError(f"{group['行业名称']} 成分表未返回，稍后再刷新") from exc
        codes = frame["股票代码"].astype(str).str.extract(r"^(\d{6})(?:\.(?:SH|SZ|BJ))?$", expand=False)
        codes = codes.dropna().drop_duplicates()
        if len(codes) < max(1, .9*int(group["成份个数"])):
            raise ValueError(f"{group['行业名称']} 成分股覆盖不足")
        parts.append(pd.DataFrame(dict(code=codes,sector=group["行业名称"],
                                       fetched=now().date(),source="乐咕乐股申万一级成分")))
    table = pd.concat(parts,ignore_index=True)
    if table.code.duplicated().any() or len(table)<4000:
        raise ValueError("申万成分股存在重复归属或总量异常")
    return table


def refresh(path, local=None):
    try:
        content = local.read_bytes() if local else download_sw()
        data = pd.read_excel(BytesIO(content), dtype={"股票代码": str, "行业代码": str})
        table = industries(data, now().date())
        if table.empty or (not local and (len(table)<4000 or table.sector.nunique()<31)):
            raise ValueError("申万分类覆盖不足")
        print(f"申万原表最新更新日期 {table.updated.max()}")
    except (OSError, ValueError, KeyError) as exc:
        if local or path.exists():
            raise
        print(f"申万原表暂不可用（{exc}），改用乐咕乐股申万一级行业成分")
        table = component_table()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    table.to_csv(tmp, index=False, encoding="utf-8-sig")
    tmp.replace(path)
    print(f"缓存 {len(table)} 只股票，覆盖 {table.sector.nunique()} 个行业，路径 {path}")


def alert(message):
    print(message, file=sys.stderr, flush=True)
    path = Path(OUTPUT_DIR)/"alerts.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf8") as log:
        print(now().isoformat(), message, file=log)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh-industries", action="store_true", help="仅刷新行业缓存并退出")
    parser.add_argument("--industry-file", type=Path, help="用本地申万分类表刷新缓存并退出")
    parser.add_argument("--strong-only", action="store_true")
    parser.add_argument("--source", choices=["auto", "em", "tencent"], default="auto")
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--universe", type=Path)
    args = parser.parse_args()
    cache = Path(OUTPUT_DIR)/"industries.csv"
    if args.refresh_industries or args.industry_file:
        try:
            refresh(cache, args.industry_file)
        except (OSError, ValueError, KeyError) as err:
            print(f"行业缓存更新失败，原缓存保留。可用 --industry-file 导入本地申万表。{err}",
                  file=sys.stderr)
            return 1
        return 0
    if args.top <= 0 or (args.universe and not args.universe.is_file()):
        parser.error("请检查 --top 或 --universe")
    cmd = [sys.executable, "-X", "utf8", str(Path(__file__).with_name("morning_force.py")),
           "--source", args.source, "--top", str(args.top)]
    cmd.append("--market")
    if args.strong_only:
        cmd.append("--strong-only")
    if args.universe or cache.exists():
        cmd.extend(["--universe", str(args.universe or cache)])
    failed = 0
    targets = list(slots(now()))
    if not targets:
        print("今天没有剩余早盘采样时点。")
    if targets:
        try:
            if not trading_day(OUTPUT_DIR, targets[0].date()):
                print("休市日，跳过采集")
                return 0
        except Exception as exc:
            alert(f"交易日历不可用，跳过自动采集 {exc}")
            return 1
    for target in targets:
        delay = (target-now()).total_seconds()
        if delay <= -60:
            failed += 1
            print(f"跳过已错过的 {target:%H:%M}", flush=True)
            continue
        time.sleep(max(delay, 0))
        if (now()-target).total_seconds() >= 60:
            failed += 1
            continue
        try:
            result = subprocess.run(cmd, timeout=285)
            if result.returncode:
                alert(f"{target:%H:%M} 采集失败，退出码 {result.returncode}")
                failed += 1
        except subprocess.TimeoutExpired:
            alert(f"{target:%H:%M} 采集超时，等待下一个时点")
            failed += 1
    return int(failed > 0)


if __name__ == "__main__":
    sys.exit(main())
