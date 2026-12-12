#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A股早盘资金合力 Top10 选股

V3 按订单方向、增量持续性、资金强度、行业、量价及加速度评分。
保留负流入观测用于识别撤退，风险单列。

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
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

import pandas as pd
import requests

from market import summary, external_market, enrich
from force_model import assess, peers
from snapshots import SnapshotStore
from dashboard import render


def now():
    return datetime.now(TZ)



BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "outputs")

# 主板代码前缀白名单（无双创权限账户可买范围）
ALLOWED_PREFIXES = ("600", "601", "603", "605", "000", "001", "002", "003")
MIN_TURNOVER = 30_000_000  # 成交额下限 3000 万元（早盘为当日累计口径）
TARGET_POOL = 80  # 评分池目标下限：第一层候选过滤后不足此数时自动补抓第二层（2026-12-11 扩池改造）
FLOW_PCT_COLUMNS = ["main_pct", "super_pct", "big_pct", "mid_pct", "small_pct"]
FLOW_NET_COLUMNS = ["main_net", "super_net", "big_net", "mid_net", "small_net"]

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
    """返回腾讯批量行情中的量比和行情时间，分别按股票代码索引。"""
    result = {}
    quote_times = {}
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
                code = var.replace("v_sh", "").replace("v_sz", "").replace("v_bj", "")
                if len(fields) > 30 and len(fields[30]) == 14 and fields[30].isdigit():
                    try:
                        quote_times[code] = datetime.strptime(
                            fields[30], "%Y%m%d%H%M%S").replace(tzinfo=TZ).isoformat()
                    except ValueError:
                        pass
                if len(fields) > 49:
                    try:
                        ratio = float(fields[49])
                        result[code] = ratio if math.isfinite(ratio) else None
                    except ValueError:
                        result[code] = None
        except Exception:
            pass
        time.sleep(0.1)
    return result, quote_times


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
        "shares": pd.to_numeric(df.get("成交量"), errors="coerce"),
        "spot_at": now().isoformat(),
        "sina_time": df.get("时间戳"),

    })
    return out


def fetch_em_fundflow(retries=2):
    """东方财富个股资金流排名，失败重试 retries 次。返回 (df, err)。"""
    import akshare as ak
    cooldown = Path(OUTPUT_DIR)/"eastmoney.retry"
    try:
        until = float(cooldown.read_text("ascii"))
        if time.time() < until:
            return None, ak.RateLimitError(f"冷却至 {datetime.fromtimestamp(until, TZ):%H:%M:%S}")
    except (OSError, ValueError):
        pass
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
            for key, label in zip(("super","big","mid","small"), ("超大单","大单","中单","小单")):
                out[key+"_net"] = pd.to_numeric(df[f"今日{label}净流入-净额"], errors="coerce")
            out["flow_at"] = now().isoformat()
            return out, None
        except ak.RateLimitError as exc:
            cooldown.parent.mkdir(parents=True, exist_ok=True)
            cooldown.write_text(str(time.time()+45*60), encoding="ascii")
            return None, exc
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
        r.raise_for_status()
        data = r.json()
        ff = data.get("data", {}).get("todayFundFlow", {})
        if not isinstance(ff, Mapping) or not ff:
            return None

        def f(key):
            try:
                value = float(ff.get(key))
            except (TypeError, ValueError):
                return math.nan
            return value if math.isfinite(value) else math.nan

        return {
            "code": symbol[2:],
            "flow_at": now().isoformat(),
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
    tv = merged["turnover"].where(merged["turnover"] > 0)
    merged["main_pct"] = merged["main_net"] / tv * 100.0
    merged["super_pct"] = merged["super_net"] / tv * 100.0
    merged["big_pct"] = merged["big_net"] / tv * 100.0
    merged["mid_pct"] = merged["mid_net"] / tv * 100.0
    merged["small_pct"] = merged["small_net"] / tv * 100.0
    return merged


def apply_hard_filters(df, positive=True):
    """硬过滤：主板白名单 / 非ST / 主力净流入>0 / 有价 / 成交额>=3000万 / 分单占比齐全。
    返回过滤后的 df（即评分池）。主流程与自适应扩池共用，保证口径一致。"""
    df = df[df["code"].apply(board_allowed)]
    df = df[~df["name"].apply(name_bad)]
    if positive:
        df = df[df["main_net"] > 0]
    df = df[df["price"].notna() & (df["price"] > 0)]
    df = df[df["turnover"].notna() & (df["turnover"] >= MIN_TURNOVER)]
    required = [*FLOW_PCT_COLUMNS, "main_net", "chg_pct", "price", "turnover"]
    df = df.dropna(subset=required)
    df = df[~df[required].isin([math.inf, -math.inf]).any(axis=1)]
    return df


def fetch_tencent_batch(spot, stage):
    df = fetch_tencent_fundflow(spot)
    requested = len(spot)
    responded = len(df) if df is not None else 0
    valid = len(df.dropna(subset=FLOW_NET_COLUMNS)) if df is not None else 0
    pool_size = len(apply_hard_filters(df)) if df is not None else 0
    report = {
        "stage": stage,
        "requested": requested,
        "responded": responded,
        "valid": valid,
        "valid_response_rate": valid / requested if requested else None,
        "pool_size": pool_size,
    }
    print(f"[腾讯/{stage}] 请求 {requested} 只，返回 {responded} 只，"
          f"有效 {valid} 只，硬过滤后 {pool_size} 只")
    return df, report


def legacy_scores(df):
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


def prepare_observation(row, at, info, live):
    """保留来源时间，无法验证时明确标记。时间偏离过大时停止区间计算。"""
    row.update(info)
    for key in ("super_net","big_net","mid_net","small_net","shares","volume_ratio"):
        if row.get(key) is not None and not math.isfinite(row[key]):
            row[key] = None
    row.setdefault("flow_at", at.isoformat())
    taken = datetime.fromisoformat(row["flow_at"])
    spot = datetime.fromisoformat(row.get("spot_at") or at.isoformat())
    row["skew_seconds"] = abs((taken - spot).total_seconds())
    issues = []
    if row.get("estimated"):
        issues.append("成交额估算")
    if row.get("spot_at") and row["skew_seconds"] > 90:
        issues.append("采集错位")
    if live:
        if taken.date() != at.date() or not 0 <= (taken-at).total_seconds() <= 300:
            issues.append("资金采集超时")
        if row.get("sina_time"):
            try:
                stamp = datetime.fromisoformat(f'{at.date()}T{row["sina_time"]}')
                stamp = stamp.replace(tzinfo=TZ)
                if abs((stamp-taken).total_seconds()) > 120:
                    issues.append("新浪行情滞后")
            except ValueError:
                issues.append("新浪时间未知")
        qt = row.get("tencent_quote_at")
        if qt and abs((datetime.fromisoformat(qt)-taken).total_seconds()) > 120:
            row["volume_ratio"] = None
            row["volume_stale"] = True
    if abs(row["main_pct"]-row["super_pct"]-row["big_pct"]) > .2:
        issues.append("分单不符")
    if abs(row["main_net"]) > row["turnover"] or abs(row["main_pct"]) > 100:
        issues.append("净额异常")
    shares = row.get("shares")
    vwap = row["turnover"]/shares if shares and shares > 0 else None
    row["vwap"] = vwap if vwap and .7 < vwap/row["price"] < 1.3 else None
    row["static_only"] = issues == ["成交额估算"]
    row["usable"] = not issues
    row["quality"] = "、".join(issues) or "采集时间"
    if row.get("volume_stale"):
        row["quality"] += "、量比过期"


def load_universe(path):
    if not path:
        return {}
    data = pd.read_csv(path, dtype={"code": str}, encoding="utf-8-sig")
    if (data["code"].isna().any() or data["code"].duplicated().any()
            or not data["code"].str.fullmatch(r"[0-9]{6}").all()):
        raise ValueError("行业表需要唯一的六位 code")
    result = {}
    for r in data.to_dict("records"):
        info = {}
        if pd.notna(r.get("sector")):
            info["sector"] = str(r["sector"])
        if pd.notna(r.get("float_cap")):
            cap = float(r["float_cap"])
            if math.isfinite(cap) and cap > 0:
                info["float_cap"] = cap
        result[r["code"]] = info
    return result


def score_snapshot(frame, at, source, mode, store, info, quote_times):
    history, prior = store.history(at, source, mode)
    rows = frame.astype(object).where(frame.notna(), None).to_dict("records")
    for r in rows:
        r["tencent_quote_at"] = quote_times.get(r["code"])
        prepare_observation(r, at, info.get(r["code"], {}), mode.endswith("_live"))
    # 腾讯经过净流入预筛，会高估行业广度，不对该子集计算共振。
    sector = peers(rows) if source == "em" else {}
    for r in rows:
        code = r["code"]
        r.update(assess(r, [h.get(code) for h in history], sector.get(code), prior.get(code, [])))
        # 保留东财反推成交额的静态观察能力，禁止用估算值计算增量。
        r["eligible"] = r["main_net"] > 0 and (r["usable"] or r["static_only"])
    pool = [r for r in rows if r["eligible"]]
    if pool:
        old = legacy_scores(pd.DataFrame(pool))
        for r, legacy, pct in zip(pool, old["force_score"], old["s_main"]):
            r.update(legacy_score=legacy, relative_pct=pct)
    pool.sort(key=lambda r: (-r["force_score"], r["code"]))
    return rows, pool


def turnover_with_estimates(df, notes, context=None):
    try:
        spot = fetch_sina_spot()
        if context is not None:
            context["spot"] = spot
        df = df.merge(spot.reindex(columns=["code", "turnover", "shares", "spot_at", "sina_time"]), on="code", how="left")
    except Exception as e:
        notes.append(f"新浪行情补成交额失败（{type(e).__name__}）")
        df = df.assign(turnover=math.nan)

    missing = df["turnover"].isna() | ~df["turnover"].map(math.isfinite)
    valid_ratio = df["main_pct"].gt(0) & df["main_pct"].map(math.isfinite)
    estimate = df["main_net"] / (df["main_pct"].where(valid_ratio) / 100.0)
    fill = missing & estimate.gt(0) & estimate.map(math.isfinite)
    df["turnover"] = df["turnover"].mask(missing).where(~fill, estimate)
    df["estimated"] = fill
    count = int(fill.sum())
    if count:
        notes.append(f"按东财主力净额 / 净占比反推成交额 {count} 只")
    return df, count


def compare_morning_reports(started_at, source_label, pool_size, top_limit, records, strong_only=False):
    """读取当天最新的 09:40 首版，并与 10:00 复核版比对。"""
    date = started_at.strftime("%Y%m%d")
    paths = sorted(Path(OUTPUT_DIR).glob(f"top10_{date}_094[0-9].json"), reverse=True)
    # 五分钟采样时优先 09:40，避免误取 09:45。
    paths.sort(key=lambda p: p.stem[-4:])
    for path in paths:
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
            if previous.get("strong_only", False) != strong_only:
                continue
            if previous["mode"] != "morning_live" or previous.get("top_limit", top_limit) != top_limit:
                continue
            previous_start = datetime.fromisoformat(
                previous.get("started_at") or previous["generated_at"])
            if previous_start.tzinfo is None:  # 兼容此前保存的北京时间
                previous_start = previous_start.replace(tzinfo=TZ)
            previous_start = previous_start.astimezone(TZ)
            if (previous_start.date() != started_at.date()
                    or not clock_time(9, 40) <= previous_start.time() < clock_time(9, 50)):
                continue
            previous_pool = int(previous["pool_size"])
            previous_source = previous["data_source"]
            previous_stocks = {
                row["code"]: (row["name"], int(row["rank"])) for row in previous["top"]
            }
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if previous_stocks:
            break
    else:
        return None

    same_source = previous_source == source_label and previous.get("model") == "v3"
    current_codes = {row["code"] for row in records}
    retained, added = [], []
    for row in records:
        code = row["code"]
        stock = {"code": code, "name": row["name"]}
        if code not in previous_stocks:
            added.append(stock)
            continue
        if same_source:
            old_rank = previous_stocks[code][1]
            stock.update(previous_rank=old_rank, current_rank=row["rank"],
                         rank_change=old_rank - row["rank"])
        retained.append(stock)
    dropped = [
        {"code": code, "name": name}
        for code, (name, _) in previous_stocks.items() if code not in current_codes
    ]
    return {
        "previous_started_at": previous_start.isoformat(timespec="seconds"),
        "previous_data_source": previous_source,
        "previous_pool_size": previous_pool,
        "current_pool_size": pool_size,
        "same_source": same_source,
        "retained": retained,
        "added": added,
        "dropped": dropped,
    }


def main():
    ap = argparse.ArgumentParser(description="A股早盘资金合力 Top10")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--proxy", action="store_true",
                    help="代理样本模式（如收盘后用全天数据验证管道），输出明确标注")
    ap.add_argument("--source", choices=["auto", "em", "tencent"], default="auto")
    ap.add_argument("--strong-only", action="store_true", help="只列确认强合力，允许空榜")
    ap.add_argument("--universe", help="行业和流通市值 CSV，code,sector,float_cap")
    ap.add_argument("--market", action="store_true", help="同时读取行业、概念和指数")
    args = ap.parse_args()
    cache = Path(OUTPUT_DIR)/"industries.csv"
    info = load_universe(args.universe or (cache if cache.is_file() else None))
    store = SnapshotStore(OUTPUT_DIR)
    if args.top < 1:
        ap.error("--top 必须大于 0")

    started_at = now()
    context = {}
    notes = []
    tencent_batches = []
    estimated_turnover_count = 0
    source_label = ""
    df = None

    if args.source in ("auto", "em"):
        em_df, err = fetch_em_fundflow(retries=2)
        if em_df is not None and len(em_df) > 0:
            source_label = "东方财富资金流排名（AKShare）"
            df, estimated_turnover_count = turnover_with_estimates(em_df, notes, context)
        else:
            reason = f"{type(err).__name__} {str(err)[:120]}" if err else "empty"
            notes.append(f"东财不可用（{reason}），自动模式使用腾讯资金流")
            if args.source == "em":
                print(f"ERROR: 东财不可用 {reason}", file=sys.stderr)
                return 1

    if df is None:
        # 降级路线 A：同花顺全市场总净额预筛候选池 -> 腾讯逐只补分单明细
        # （腾讯接口经当前网络单请求延迟高，全市场逐只不可行，必须先预筛）
        tier1, tier2 = None, []
        try:
            tier1, tier2 = fetch_ths_prescreen()
            notes.append("降级路线：同花顺多维并集预筛（净占比前150∪净额前100∪成交额前100，总净额口径，预筛路线：{}）第一层候选 {} 只，再用腾讯资金流逐只补超大/大/中/小单明细".format(LAST_PRESCREEN_ROUTE or "未知", len(tier1)))
        except Exception as e:
            notes.append("同花顺预筛失败（{}），改走腾讯直查（按成交额取前 400 只）".format(type(e).__name__))
        try:
            spot = fetch_sina_spot()
        except Exception as e:
            print(f"ERROR: 新浪行情不可用（{e}）", file=sys.stderr)
            return 1
        context["spot"] = spot
        spot = spot[spot["code"].apply(board_allowed)]
        watch = store.watch(started_at) if not args.proxy and started_at.hour < 12 else set()
        if not args.proxy and started_at.hour < 12:
            watch.update(store.panel(started_at, "tencent"))
        if tier1:
            tier1 = sorted(set(tier1) | watch)
            tier2 = sorted(set(tier2) - watch)
            df, report = fetch_tencent_batch(spot[spot["code"].isin(tier1)], "tier1")
            tencent_batches.append(report)
            pool_now = report["pool_size"]
            if pool_now < TARGET_POOL and tier2:
                df2, report = fetch_tencent_batch(spot[spot["code"].isin(tier2)], "tier2")
                tencent_batches.append(report)
                notes.append(f"自适应扩池：第一层评分池 {pool_now} 只，"
                             f"第二层过滤后 {report['pool_size']} 只")
                if df2 is not None:
                    df = df2 if df is None else pd.concat(
                        [df, df2], ignore_index=True).drop_duplicates(subset=["code"])
        else:
            df, report = fetch_tencent_batch(
                spot[spot["code"].isin(watch | set(spot.nlargest(400, "turnover")["code"]))], "direct")
            tencent_batches.append(report)
        if df is None or len(df) == 0:
            print("ERROR: 腾讯资金流备用源也未取到数据，未编造数据，退出。", file=sys.stderr)
            return 1
        source_label = "腾讯QQ Finance资金流（备用源）+ 新浪行情" + ("（候选池经同花顺预筛）" if tier1 else "")

    source = "em" if not tencent_batches else "tencent"
    universe_size = len(df)
    df = apply_hard_filters(df, positive=False).drop_duplicates("code").copy()
    if df.empty:
        print("过滤后无有效行情，未生成快照。")
        return 1
    vr, quote_times = fetch_volume_ratio(df.loc[df["main_net"] > 0, "code"].tolist())
    df["volume_ratio"] = df["code"].map(vr)
    if df["volume_ratio"].isna().all():
        notes.append("量比缺失，量价项使用其余有效指标")

    start_time = started_at.time()
    mode, mode_label = "outside_session", "【常规交易时段外采集】"
    if started_at.weekday() < 5:
        if clock_time(9, 30) <= start_time < clock_time(11, 30):
            mode, mode_label = "morning_live", "【早盘时段采集】"
        elif clock_time(13) <= start_time < clock_time(15):
            mode, mode_label = "afternoon_live", "【午盘时段采集】"
    if args.proxy:
        mode, mode_label = "proxy_full_day", f"【代理样本 PROXY】{mode_label}"

    rows, pool = score_snapshot(df, started_at, source, mode, store, info, quote_times)
    pool_size = len(pool)
    strong = [r for r in pool if r["confirmed"]]
    withdrawals = [r for r in rows if r["withdrawal"]]
    records = [dict(r, rank=i) for i, r in enumerate(
        (strong if args.strong_only else pool)[:args.top], 1)]
    market = summary(context.get("spot"), info)
    market["strong_count"] = len(strong)
    if args.market:
        market.update(external_market(notes, started_at))
        market["observed_at"] = now().isoformat()
    if mode == "morning_live":
        enrich(market, store.market_history(started_at, source), started_at)
    if rows and sum(r["usable"] for r in rows)/len(rows) < .8:
        notes.append("告警：可用于增量计算的样本不足 80%")
    if tencent_batches and any((b["valid_response_rate"] or 0) < .8 for b in tencent_batches):
        notes.append("告警：腾讯分单有效返回率低于 80%")
    valid = [r for r in rows if r["usable"]]
    breadth = None
    if valid and source == "em":
        breadth = dict(sample_size=len(valid),
                       positive_pct=100*sum(r["main_net"] > 0 for r in valid)/len(valid),
                       rising_pct=100*sum(r["chg_pct"] > 0 for r in valid)/len(valid),
                       net_pct=100*sum(r["main_net"] for r in valid)/sum(r["turnover"] for r in valid))
        notes.append(f"有效主板样本净流入家数占比 {breadth['positive_pct']:.1f}%，"
                     f"上涨家数占比 {breadth['rising_pct']:.1f}%")
    if not any(r["sector_score"] is not None for r in rows):
        notes.append("无可比行业样本，板块项按中性分处理")
    for note in notes:
        if note.startswith("告警"):
            with (Path(OUTPUT_DIR)/"alerts.log").open("a",encoding="utf8") as log:
                print(started_at.isoformat(),note,file=log)
    notes.append(f"不参与区间计算 {sum(not r['usable'] for r in rows)} 只，"
                 f"确认强合力 {len(strong)} 只，资金撤退 {len(withdrawals)} 只")
    print("# A股资金合力 Top{} {}".format(args.top, mode_label))
    print("- 开始时间：{}".format(started_at.isoformat(timespec="seconds")))
    print("- 数据源：{}".format(source_label))
    print("- 样本：采集返回 {} 只 -> 硬过滤（主板/非ST/主力净流入>0/成交额≥3000万）后评分池 {} 只，取前 {}".format(universe_size, pool_size, args.top))
    for n in notes:
        print("- 降级/备注：{}".format(n))
    print()
    print("|排名|代码|名称|合力分|一致性|近5分钟净额(万)|状态|")
    print("|---|---|---|---|---|---|---|")
    for r in records:
        net = r["net_5m"]
        delta = "-" if net is None else f"{net/10000:+.1f}"
        print(f"|{r['rank']}|{r['code']}|{r['name']}|{r['force_score']}|"
              f"{r['consistency']:.1f}|{delta}|{r['reason']}|")
    for r in withdrawals:
        dd = r["drawdown_pct"]
        print(f"- 撤退提醒 {r['code']} {r['name']} " + (f"峰值回撤 {dd:.1f}%" if dd is not None else "待复核"))
    stamp = started_at.strftime("%Y%m%d_%H%M")
    if args.proxy:
        stamp += "_proxy"
    comparison = None
    if mode == "morning_live" and clock_time(10) <= start_time < clock_time(10, 10):
        comparison = compare_morning_reports(started_at, source_label, pool_size, args.top, records, args.strong_only)
        print("\n## 早盘复核")
        if comparison is None:
            print("当天 09:40 首版缺失，无法比对。")
        else:
            print(f"- 评分池：首版 {comparison['previous_pool_size']} 只，"
                  f"复核版 {pool_size} 只")
            print(f"- 首版数据源：{comparison['previous_data_source']}")
            if not comparison["same_source"]:
                print("- 两版数据源或模型不同，仅比较上榜名单。")
            for label, key in (("两版均上榜", "retained"), ("新上榜", "added"), ("掉榜", "dropped")):
                stocks = []
                for stock in comparison[key]:
                    item = f"{stock['code']} {stock['name']}"
                    if "rank_change" in stock:
                        item += f"（第 {stock['previous_rank']} 名 → 第 {stock['current_rank']} 名）"
                    stocks.append(item)
                print(f"- {label}：{'、'.join(stocks) or '无'}")

    print("\n> 免费资金流为按成交单大小分类的估算，非真实机构账户；仅供参考，不是投资建议。")
    generated_at = now().isoformat(timespec="microseconds")
    print(f"- 榜单生成时间：{generated_at}")
    meta = {
        "started_at": started_at.isoformat(timespec="seconds"),
        "generated_at": generated_at,
        "mode": mode,
        "data_source": source_label,
        "notes": notes,
        "universe_size": int(universe_size),
        "pool_size": int(pool_size),
        "top_limit": args.top,
        "estimated_turnover_count": estimated_turnover_count,
        "tencent_batches": tencent_batches,
        "comparison": comparison,
        "model": "v3",
        "market_breadth": breadth,
        "market": market,
        "strong_only": args.strong_only,
        "strong": strong,
        "withdrawals": withdrawals,
        "top": records,
    }
    store.save(started_at, source, mode, rows, records, market=market, generated_at=generated_at,
               model="v3", notes=notes, data_source=source_label)
    csv_path = os.path.join(OUTPUT_DIR, "top10_{}.csv".format(stamp))
    json_path = os.path.join(OUTPUT_DIR, "top10_{}.json".format(stamp))
    report = pd.DataFrame(records) if records else pd.DataFrame(columns=["rank", *rows[0]])
    for col in ("legacy_score", "relative_pct"):
        if col not in report:
            report[col] = [r[col] for r in records]
    report.to_csv(csv_path, index=False, encoding="utf-8-sig")
    render(OUTPUT_DIR, started_at.date().isoformat(), source, mode,
           Path(OUTPUT_DIR) / ("proxy.html" if args.proxy else "latest.html"))
    # 复核进程只读取已写完的 JSON，避免并行执行时读到半份首版。
    fd, temp_path = tempfile.mkstemp(dir=OUTPUT_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2, allow_nan=False)
        os.replace(temp_path, json_path)
    finally:
        Path(temp_path).unlink(missing_ok=True)
    print("")
    print("已保存：{}".format(csv_path))
    print("已保存：{}".format(json_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
