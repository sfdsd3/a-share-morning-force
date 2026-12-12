"""单日早盘采集入口。节假日由外部交易日调度器跳过。"""
import argparse
from datetime import timedelta
from io import BytesIO
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import urlopen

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


def refresh(path, local=None):
    url = "https://www.swsresearch.com/swindex/pdf/SwClass2021/StockClassifyUse_stock.xls"
    if local:
        content = local.read_bytes()
    else:
        with urlopen(url, timeout=30) as response:
            content = response.read()
    data = pd.read_excel(BytesIO(content), dtype={"股票代码": str, "行业代码": str})
    table = industries(data, now().date())
    if table.empty:
        raise ValueError("未取得有效申万分类，保留原缓存")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    table.to_csv(tmp, index=False, encoding="utf-8-sig")
    tmp.replace(path)
    print(f"缓存 {len(table)} 只股票的行业分类，最新更新日期 {table.updated.max()}，路径 {path}")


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
