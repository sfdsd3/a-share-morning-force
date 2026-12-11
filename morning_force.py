#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A股早盘资金合力 Top10 选股

每个交易日早盘（目标 10:00 前）监测全市场买卖动向，用多类资金同向程度
（主力/超大单/大单/中单净流入 + 小单反向流出 + 量价配合）做“合力”评分，
选出资金合力最强的 N 只股票。

数据源（自动降级，绝不编造数据）：
  1) 主源：AKShare -> 东方财富个股资金流排名（stock_fund_flow_individual_rank_em）
     + 新浪全市场行情补成交额；量比由腾讯行情批量接口补。
  2) 备用：腾讯 QQ Finance 资金流 API 全市场并发采集（参考
     maxs98/a-share-fundflow-collector 的接口思路，自行实现）
     + 新浪行情（价格/涨幅/成交额）+ 腾讯行情批量接口补量比。

硬过滤（按无双创权限的账户设计）：
  - 只保留主板：沪 600/601/603/605，深 000/001/002/003
    （剔除科创板 688/689、创业板 300/301、北交所及其它）
  - 剔除 ST/*ST/名称含“退”
  - 主力净流入 <= 0 剔除；成交额 < 3000 万元剔除；停牌/无成交剔除

注意：免费资金流是按成交单大小分类的估算，不是真实机构账户数据；
早盘样本噪声大。本工具输出仅供参考，不是投资建议。

用法：
  python morning_force.py [--top 10] [--proxy] [--source auto|em|tencent]
  --proxy  表示用当前时点（如收盘后全天）数据跑的代理样本，会在输出中明确标注。
"""

import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

import pandas as pd
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "outputs")

# 主板代码前缀白名单（无双创权限账户可买范围）
ALLOWED_PREFIXES = ("600", "601", "603", "605", "000", "001", "002", "003")
MIN_TURNOVER = 30_000_000  # 成交额下限 3000 万元（早盘为当日累计口径）
TARGET_POOL = 80  # 评分池目标下限：第一层候选过滤后不足此数时自动补抓第二层（2026-12-11 扩池改造）

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:150.0) Gecko/20100101 Firefox/150.0"
QQ_HEADERS = {
    "User-Agent": UA,
    "Referer": "https://gu.qq.com/",
    "Origin": "https://gu.qq.com",
    "Accept": "*/*",
}


def pct_rank(series):
    """百分位排名 0~100。"""
    return series.rank(pct=True) * 100.0


def board_allowed(code):
    return str(code).zfill(6).startswith(ALLOWED_PREFIXES)


def name_bad(name):
    n = str(name).upper()
    return ("ST" in n) or ("退" in str(name))


def price_health_score(chg):
    """涨幅健康度 0~100：早盘涨幅 1.5%~7% 最佳。"""
    if chg is None or (isinstance(chg, float) and math.isnan(chg)):
        return 0.0
    if 1.5 <= chg <= 7.0:
        return 100.0
    if 0.0 <= chg < 1.5:
        return 60.0 + (chg / 1.5) * 40.0
    if 7.0 < chg <= 9.5:
        return 100.0 - (chg - 7.0) / 2.5 * 60.0
    if chg > 9.5:
        return 20.0
    if -3.0 <= chg < 0.0:
        return 50.0 + chg * 5.0
    if -5.0 <= chg < -3.0:
        return 35.0 + (chg + 3.0) * 7.5
    return 10.0


def fetch_volume_ratio(codes):
    """腾讯 gtimg 批量行情，字段 49 为量比。返回 {code: 量比 or None}"""
    result = {}
    symbols = []
    for c in codes:
        c = str(c).zfill(6)
        prefix = "sh" if c.startswith("6") else "sz"
        symbols.append(prefix + c)
    for i in range(0, len(symbols), 60):
        batch = symbols[i:i + 60]
        url = "https://qt.gtimg.cn/q=" + ",".join(batch)
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=35)
            r.encoding = "gbk"
            for line in r.text.strip().split(";"):
                line = line.strip()
                if not line or "=" not in line:
                    continue
                var, _, payload = line.partition("=")
                payload = payload.strip().strip('"')
                fields = payload.split("~")
                if len(fields) > 49:
                    code = var.replace("v_sh", "").replace("v_sz", "").replace("v_bj", "")
                    try:
                        result[code] = float(fields[49])
                    except ValueError:
                        result[code] = None
        except Exception:
            pass
        time.sleep(0.1)
    return result


def fetch_sina_spot():
    """新浪全市场行情（AKShare stock_zh_a_spot，新浪源）。"""
    import akshare as ak
    try:
        df = ak.stock_zh_a_spot_sina()
    except AttributeError:
        df = ak.stock_zh_a_spot()
    out = pd.DataFrame({
        "code": df["代码"].astype(str).str[-6:],
        "name": df["名称"].astype(str),
        "price": pd.to_numeric(df["最新价"], errors="coerce"),
        "chg_pct": pd.to_numeric(df["涨跌幅"], errors="coerce"),
        "turnover": pd.to_numeric(df["成交额"], errors="coerce"),
    })
    return out


def fetch_em_fundflow(retries=2):
    """东方财富个股资金流排名，失败重试 retries 次。返回 (df, err)。"""
    import akshare as ak
    last_err = None
    for attempt in range(retries + 1):
        try:
            df = ak.stock_fund_flow_individual_rank_em(indicator="今日")
            out = pd.DataFrame({
                "code": df["代码"].astype(str).str.zfill(6),
                "name": df["名称"].astype(str),
                "price": pd.to_numeric(df["最新价"], errors="coerce"),
                "chg_pct": pd.to_numeric(df["今日涨跌幅"], errors="coerce"),
                "main_net": pd.to_numeric(df["今日主力净流入-净额"], errors="coerce"),
                "main_pct": pd.to_numeric(df["今日主力净流入-净占比"], errors="coerce"),
                "super_pct": pd.to_numeric(df["今日超大单净流入-净占比"], errors="coerce"),
                "big_pct": pd.to_numeric(df["今日大单净流入-净占比"], errors="coerce"),
                "mid_pct": pd.to_numeric(df["今日中单净流入-净占比"], errors="coerce"),
                "small_pct": pd.to_numeric(df["今日小单净流入-净占比"], errors="coerce"),
            })
            return out, None
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(20 * (attempt + 1))
    return None, last_err


def _qq_one(symbol):
    url = (
        "https://proxy.finance.qq.com/cgi/cgi-bin/fundflow/hsfundtab"
        "?code=" + symbol + "&type=todayFundFlow&klineNeedDay=1"
    )
    try:
        r = requests.get(url, headers=QQ_HEADERS, timeout=30)
        data = r.json()
        ff = data.get("data", {}).get("todayFundFlow", {})
        if not ff:
            return None

        def f(key):
            try:
                return float(ff.get(key) or 0)
            except (TypeError, ValueError):
                return 0.0

        return {
            "code": symbol[2:],
            "main_net": f("mainNetIn"),
            "super_net": f("superFlow"),
            "big_net": f("bigFlow"),
            "mid_net": f("normalFlow"),
            "small_net": f("smallFlow"),
        }
    except Exception:
        return None



def parse_cn_amount(s):
    """同花顺金额字符串如 '1.71亿' / '2196.44万' / '-5715.52万' -> 元 float"""
    if s is None:
        return None
    t = str(s).strip().replace(",", "")
    if t in ("", "-", "--"):
        return None
    mult = 1.0
    if t.endswith("亿"):
        mult = 1e8
        t = t[:-1]
    elif t.endswith("万"):
        mult = 1e4
        t = t[:-1]
    try:
        return float(t) * mult
    except ValueError:
        return None


# ---------------- 同花顺预筛：Scrapling 路线（带 AKShare 自动回退） ----------------
# Scrapling 辅助脚本的解释器：可用环境变量 MORNING_FORCE_SCRAPLING_PYTHON 指定，
# 默认指向本机约定的独立 venv 路径（不存在时自动回退 AKShare 预筛路线）。
SCRAPLING_VENV_PY = os.environ.get(
    "MORNING_FORCE_SCRAPLING_PYTHON",
    os.path.expanduser("~/workspace/github-playground/.venv-scrapling/bin/python"))
THS_HELPER = os.path.join(BASE_DIR, "ths_prescreen_scrapling.py")
THS_TOKEN_POOL_SIZE = 220  # 105 页 + 页数请求 + 重试余量
LAST_PRESCREEN_ROUTE = ""  # 最近一次预筛实际走的路线，供 main() 写备注

# 测试/运维开关（环境变量）：
#   MORNING_FORCE_NO_SCRAPLING=1    跳过 Scrapling 路线，直接走 AKShare
#   MORNING_FORCE_HEXINV_FORCE=<v>  强制使用指定令牌（必失败），验证自动回退


def _gen_hexin_v_pool(n):
    """用 AKShare 的 ths.js 逻辑一次性批量生成 n 个 hexin-v 令牌。
    实测同一令牌只能用约 10 次（超限后服务端间歇 401），故每页换一个新令牌，
    与 AKShare 逐页生成等价，只是生成被批量前置（约 0.2s/170 个）。"""
    import py_mini_racer
    from akshare.stock.flow.stock_fund_flow import _get_file_content_ths
    js = py_mini_racer.MiniRacer()
    js.eval(_get_file_content_ths("ths.js"))
    return [js.call("v") for _ in range(n)]


def _fetch_ths_rows_scrapling():
    """子进程调 ths_prescreen_scrapling.py 抓同花顺全部页。
    返回 (rows, elapsed)；任何异常都抛错，由调用方回退 AKShare 路线。
    令牌池耗尽（退出码 4）时重新生成令牌池重试一次。"""
    if os.environ.get("MORNING_FORCE_NO_SCRAPLING"):
        raise RuntimeError("MORNING_FORCE_NO_SCRAPLING 已设置，跳过 Scrapling 路线")
    force_bad = os.environ.get("MORNING_FORCE_HEXINV_FORCE")
    last_err = None
    for attempt in range(2):
        if force_bad:
            tokens = [force_bad] * 8  # 测试开关：伪造令牌池，让 Scrapling 路线必失败
        else:
            tokens = _gen_hexin_v_pool(THS_TOKEN_POOL_SIZE)
        fd, pool_path = tempfile.mkstemp(prefix="ths_tokens_", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(tokens, f)
            out = subprocess.run(
                [SCRAPLING_VENV_PY, THS_HELPER, "--tokens-file", pool_path],
                capture_output=True, text=True, timeout=300)
        finally:
            try:
                os.unlink(pool_path)
            except OSError:
                pass
        if out.returncode == 0:
            data = json.loads(out.stdout.strip().splitlines()[-1])
            rows = data["rows"]
            if len(rows) < 500:
                raise RuntimeError("Scrapling 返回行数异常：{}".format(len(rows)))
            return rows, data.get("elapsed")
        tail = (out.stderr or "").strip().splitlines()
        last_err = RuntimeError("辅助脚本退出码 {}：{}".format(
            out.returncode, tail[-1] if tail else "无 stderr"))
        if out.returncode != 4:
            break  # 只有令牌池耗尽值得换池重试，其余直接回退
    raise last_err


def fetch_ths_prescreen():
    """同花顺个股资金流（即时）：只有总净额，没有分单明细。
    用途：东财不可用时先全市场预筛出候选池，再用腾讯逐只补分单明细。
    返回 (第一层候选, 第二层候选) 两个代码列表（已做板块/名称/金额过滤）。

    2026-12-11 扩池改造（方案 1+2）：
    - 多维并集预筛：第一层 = 净占比(净额/成交额)前150 ∪ 净额绝对值前100
      ∪ 成交额前100（均为净额>0），避免只按净占比排序漏掉大成交额大票；
    - 第二层为扩池储备 = 净占比151-350名 ∪ 净额101-250名 ∪ 成交额101-250名，
      扣除第一层后供主流程在评分池不足 TARGET_POOL 时自适应补抓。

    路线：优先 Scrapling 辅助脚本（令牌池轮换 + 4 并发抓页，实测约 30s）；
    任何异常自动回退 AKShare 逐页路线（约 2.7 分钟）。实际路线记录在
    LAST_PRESCREEN_ROUTE 并打印日志。"""
    global LAST_PRESCREEN_ROUTE
    try:
        rows, elapsed = _fetch_ths_rows_scrapling()
        out = pd.DataFrame({
            "code": [str(r["code"]).zfill(6) for r in rows],
            "name": [str(r["name"]) for r in rows],
            "net": [parse_cn_amount(r["net"]) for r in rows],
            "turnover_ths": [parse_cn_amount(r["turnover"]) for r in rows],
        })
        LAST_PRESCREEN_ROUTE = "scrapling"
        print("[预筛] 路线=scrapling（同花顺 {} 行，抓取 {}s）".format(
            len(rows), elapsed))
    except Exception as e:
        print("[预筛] Scrapling 路线失败（{}），自动回退 AKShare 逐页路线".format(e))
        import akshare as ak
        df = ak.stock_fund_flow_individual_ths(symbol="即时")
        out = pd.DataFrame({
            "code": df["股票代码"].astype(str).str.zfill(6),
            "name": df["股票简称"].astype(str),
            "net": df["净额"].apply(parse_cn_amount),
            "turnover_ths": df["成交额"].apply(parse_cn_amount),
        })
        LAST_PRESCREEN_ROUTE = "akshare-fallback"
        print("[预筛] 路线=akshare-fallback（同花顺 {} 行）".format(len(out)))
    out = out[out["code"].apply(board_allowed)]
    out = out[~out["name"].apply(name_bad)]
    out = out[out["net"] > 0]
    out = out[out["turnover_ths"].notna() & (out["turnover_ths"] >= MIN_TURNOVER)]
    out["net_ratio"] = out["net"] / out["turnover_ths"]

    def _slice(col, start, end):
        return out.sort_values(col, ascending=False).iloc[start:end]["code"].tolist()

    tier1 = []
    for codes in (_slice("net_ratio", 0, 150), _slice("net", 0, 100),
                  _slice("turnover_ths", 0, 100)):
        for c in codes:
            if c not in tier1:
                tier1.append(c)
    tier2 = []
    for codes in (_slice("net_ratio", 150, 350), _slice("net", 100, 250),
                  _slice("turnover_ths", 100, 250)):
        for c in codes:
            if c not in tier1 and c not in tier2:
                tier2.append(c)
    print("[预筛] 多维并集候选：第一层 {} 只，第二层储备 {} 只".format(
        len(tier1), len(tier2)))
    return tier1, tier2


def fetch_tencent_fundflow(spot):
    """对主板股票并发拉腾讯资金流，净占比用新浪成交额换算。"""
    symbols = []
    for _, row in spot.iterrows():
        c = str(row["code"]).zfill(6)
        prefix = "sh" if c.startswith("6") else "sz"
        symbols.append(prefix + c)
    rows = []
    with ThreadPoolExecutor(max_workers=24) as ex:
        futs = {ex.submit(_qq_one, s): s for s in symbols}
        for fut in as_completed(futs):
            res = fut.result()
            if res:
                rows.append(res)
    if not rows:
        return None
    ff = pd.DataFrame(rows)
    merged = spot.merge(ff, on="code", how="inner")
    tv = merged["turnover"].replace(0, pd.NA)
    merged["main_pct"] = merged["main_net"] / tv * 100.0
    merged["super_pct"] = merged["super_net"] / tv * 100.0
    merged["big_pct"] = merged["big_net"] / tv * 100.0
    merged["mid_pct"] = merged["mid_net"] / tv * 100.0
    merged["small_pct"] = merged["small_net"] / tv * 100.0
    return merged


def apply_hard_filters(df):
    """硬过滤：主板白名单 / 非ST / 主力净流入>0 / 有价 / 成交额>=3000万 / 分单占比齐全。
    返回过滤后的 df（即评分池）。主流程与自适应扩池共用，保证口径一致。"""
    df = df[df["code"].apply(board_allowed)]
    df = df[~df["name"].apply(name_bad)]
    df = df[df["main_net"] > 0]
    df = df[df["price"].notna() & (df["price"] > 0)]
    df = df[df["turnover"].notna() & (df["turnover"] >= MIN_TURNOVER)]
    df = df.dropna(subset=["main_pct", "super_pct", "big_pct", "mid_pct",
                           "small_pct", "chg_pct"])
    return df


def score_universe(df):
    df = df.copy()
    df["s_main"] = pct_rank(df["main_pct"])
    df["s_super"] = pct_rank(df["super_pct"])
    df["s_big"] = pct_rank(df["big_pct"])
    mid_comp = pct_rank(df["mid_pct"])
    small_comp = pct_rank(-df["small_pct"])
    df["s_resonance"] = 0.5 * mid_comp + 0.5 * small_comp
    vol_amt = pct_rank(df["turnover"])
    if df["volume_ratio"].notna().any():
        vol_vr = pct_rank(df["volume_ratio"].fillna(df["volume_ratio"].median()))
        df["s_volume"] = 0.5 * vol_vr + 0.5 * vol_amt
    else:
        df["s_volume"] = vol_amt
    df["s_price"] = df["chg_pct"].apply(price_health_score)
    df["force_score"] = (
        0.35 * df["s_main"]
        + 0.20 * df["s_super"]
        + 0.15 * df["s_big"]
        + 0.15 * df["s_resonance"]
        + 0.10 * df["s_volume"]
        + 0.05 * df["s_price"]
    )
    df.loc[df["chg_pct"] <= -5.0, "force_score"] *= 0.70
    df.loc[df["chg_pct"] >= 9.5, "force_score"] *= 0.85
    return df


def make_reason(row):
    parts = []
    if row["main_pct"] >= 10:
        parts.append("主力净占比{:.1f}%强势吸筹".format(row["main_pct"]))
    elif row["main_pct"] > 0:
        parts.append("主力净占比{:.1f}%".format(row["main_pct"]))
    if row["super_pct"] > 0 and row["big_pct"] > 0:
        parts.append("超大单与大单同向流入")
    elif row["super_pct"] > 0:
        parts.append("超大单领衔流入")
    if row["mid_pct"] > 0:
        parts.append("中单同向共振")
    if row["small_pct"] < 0:
        parts.append("小单净流出、筹码向主力集中")
    vr = row.get("volume_ratio")
    if vr is not None and not (isinstance(vr, float) and math.isnan(vr)) and vr >= 2:
        parts.append("量比{:.1f}放量".format(vr))
    if row["chg_pct"] >= 9.5:
        parts.append("已涨停/近涨停，追高风险")
    elif row["chg_pct"] < 0 and row["main_pct"] > 0:
        parts.append("逆势承接")
    return "；".join(parts) if parts else "多类资金同向净流入"


def main():
    ap = argparse.ArgumentParser(description="A股早盘资金合力 Top10")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--proxy", action="store_true",
                    help="代理样本模式（如收盘后用全天数据验证管道），输出明确标注")
    ap.add_argument("--source", choices=["auto", "em", "tencent"], default="auto")
    args = ap.parse_args()

    now = datetime.now(TZ)
    notes = []
    source_label = ""
    df = None

    if args.source in ("auto", "em"):
        em_df, err = fetch_em_fundflow(retries=2)
        if em_df is not None and len(em_df) > 0:
            df = em_df
            source_label = "东方财富资金流排名（AKShare）"
            try:
                spot = fetch_sina_spot()
                df = df.merge(spot[["code", "turnover"]], on="code", how="left")
            except Exception as e:
                notes.append("新浪行情补成交额失败（{}），改用主力净额/净占比反推成交额".format(type(e).__name__))
                df["turnover"] = (df["main_net"] / (df["main_pct"] / 100.0)).where(df["main_pct"] > 0)
        else:
            notes.append("东方财富资金流接口失败/限流（{}），已自动降级到腾讯资金流".format(type(err).__name__ if err else "empty"))
            if args.source == "em":
                print("ERROR: 指定 --source em 但东财接口不可用，未编造数据，退出。", file=sys.stderr)
                return 1

    if df is None:
        try:
            spot = fetch_sina_spot()
        except Exception as e:
            print("ERROR: 新浪行情也不可用（{}），无法运行，未编造数据。".format(e), file=sys.stderr)
            return 1
        spot = spot[spot["code"].apply(board_allowed)]
        # 降级路线 A：同花顺全市场总净额预筛候选池 -> 腾讯逐只补分单明细
        # （腾讯接口经当前网络单请求延迟高，全市场逐只不可行，必须先预筛）
        tier1, tier2 = None, []
        try:
            tier1, tier2 = fetch_ths_prescreen()
            notes.append("降级路线：同花顺多维并集预筛（净占比前150∪净额前100∪成交额前100，总净额口径，预筛路线：{}）第一层候选 {} 只，再用腾讯资金流逐只补超大/大/中/小单明细".format(LAST_PRESCREEN_ROUTE or "未知", len(tier1)))
        except Exception as e:
            notes.append("同花顺预筛失败（{}），改走腾讯直查（按成交额取前 400 只）".format(type(e).__name__))
        if tier1:
            df = fetch_tencent_fundflow(spot[spot["code"].isin(tier1)])
            # 自适应扩池：第一层过滤后评分池不足 TARGET_POOL 时补抓第二层储备
            if df is not None and len(df) > 0 and tier2:
                pool_now = len(apply_hard_filters(df))
                if pool_now < TARGET_POOL:
                    print("[扩池] 第一层评分池 {} 只 < {}，补抓第二层 {} 只候选".format(
                        pool_now, TARGET_POOL, len(tier2)))
                    df2 = fetch_tencent_fundflow(spot[spot["code"].isin(tier2)])
                    if df2 is not None and len(df2) > 0:
                        df = pd.concat([df, df2], ignore_index=True).drop_duplicates(
                            subset=["code"], keep="first")
                        notes.append("自适应扩池：第一层评分池仅 {} 只（<{}），已补抓第二层候选 {} 只合并评分".format(pool_now, TARGET_POOL, len(tier2)))
                    else:
                        notes.append("自适应扩池：第一层评分池仅 {} 只，第二层补抓未取到数据".format(pool_now))
        else:
            df = fetch_tencent_fundflow(
                spot.sort_values("turnover", ascending=False).head(400))
        if df is None or len(df) == 0:
            print("ERROR: 腾讯资金流备用源也未取到数据，未编造数据，退出。", file=sys.stderr)
            return 1
        source_label = "腾讯QQ Finance资金流（备用源）+ 新浪行情" + ("（候选池经同花顺预筛）" if tier1 else "")
        df = df[["code", "name", "price", "chg_pct", "turnover",
                 "main_net", "main_pct", "super_pct", "big_pct", "mid_pct", "small_pct"]]

    universe_size = len(df)

    df = apply_hard_filters(df)
    if len(df) == 0:
        print("过滤后无符合条件的股票（可能非交易时段或数据未更新），未编造数据。")
        return 0

    vr = fetch_volume_ratio(df["code"].tolist())
    df["volume_ratio"] = df["code"].map(vr)
    if df["volume_ratio"].isna().all():
        notes.append("量比未取到，量价分仅用成交额百分位")

    df = score_universe(df)
    pool_size = len(df)
    df = df.sort_values("force_score", ascending=False).head(args.top).reset_index(drop=True)
    df["rank"] = df.index + 1
    df["reason"] = df.apply(make_reason, axis=1)

    mode_label = "【全天代理样本 PROXY：非早盘10点前数据，仅验证管道】" if args.proxy else "【早盘实时】"
    print("# A股资金合力 Top{} {}".format(args.top, mode_label))
    print("- 时间：{}".format(now.strftime("%Y-%m-%d %H:%M:%S")))
    print("- 数据源：{}".format(source_label))
    print("- 样本：全市场 {} 只 -> 硬过滤（主板/非ST/主力净流入>0/成交额≥3000万）后评分池 {} 只，取前 {}".format(universe_size, pool_size, args.top))
    for n in notes:
        print("- 降级/备注：{}".format(n))
    print()
    print("| 排名 | 代码 | 名称 | 现价 | 涨幅% | 主力净流入(亿) | 主力净占比% | 超大单% | 大单% | 中单% | 小单% | 量比 | 成交额(亿) | 合力分 | 入选理由 |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for _, r in df.iterrows():
        vr_txt = "{:.2f}".format(r["volume_ratio"]) if pd.notna(r["volume_ratio"]) else "-"
        print("| {} | {} | {} | {:.2f} | {:+.2f} | {:.2f} | {:.2f} | {:.2f} | {:.2f} | {:.2f} | {:.2f} | {} | {:.2f} | {:.1f} | {} |".format(
            int(r["rank"]), r["code"], r["name"], r["price"], r["chg_pct"],
            r["main_net"] / 1e8, r["main_pct"], r["super_pct"], r["big_pct"],
            r["mid_pct"], r["small_pct"], vr_txt, r["turnover"] / 1e8,
            r["force_score"], r["reason"]))
    print()
    print("> 免费资金流为按成交单大小分类的估算，非真实机构账户；仅供参考，不是投资建议。")

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    stamp = now.strftime("%Y%m%d_%H%M")
    records = []
    for _, r in df.iterrows():
        records.append({
            "rank": int(r["rank"]),
            "code": str(r["code"]),
            "name": str(r["name"]),
            "price": None if pd.isna(r["price"]) else float(r["price"]),
            "chg_pct": float(r["chg_pct"]),
            "main_net": float(r["main_net"]),
            "main_pct": float(r["main_pct"]),
            "super_pct": float(r["super_pct"]),
            "big_pct": float(r["big_pct"]),
            "mid_pct": float(r["mid_pct"]),
            "small_pct": float(r["small_pct"]),
            "volume_ratio": None if pd.isna(r["volume_ratio"]) else float(r["volume_ratio"]),
            "turnover": float(r["turnover"]),
            "force_score": float(r["force_score"]),
            "reason": str(r["reason"]),
        })
    meta = {
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "proxy_full_day" if args.proxy else "morning_live",
        "data_source": source_label,
        "notes": notes,
        "universe_size": int(universe_size),
        "pool_size": int(pool_size),
        "top": records,
    }
    csv_path = os.path.join(OUTPUT_DIR, "top10_{}.csv".format(stamp))
    json_path = os.path.join(OUTPUT_DIR, "top10_{}.json".format(stamp))
    pd.DataFrame(records).to_csv(csv_path, index=False, encoding="utf-8-sig")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    print("")
    print("已保存：{}".format(csv_path))
    print("已保存：{}".format(json_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
