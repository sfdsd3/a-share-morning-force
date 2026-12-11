#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
同花顺个股资金流预筛 — Scrapling 传输/解析辅助脚本（跑在 .venv-scrapling）。

由 morning_force.py 以子进程方式调用：
  .venv-scrapling/bin/python ths_prescreen_scrapling.py --tokens-file <令牌池文件>

职责边界：只负责抓取 + 解析同花顺 ggzjl 全部页面，输出原始行
（code/name/净额原文/成交额原文）；板块/名称/金额过滤仍由 morning_force.py
用其原有 parse_cn_amount 等逻辑统一完成，避免两处口径漂移。

令牌策略（2026-12-05 实测修正）：hexin-v 令牌由主进程（.venv-ak）用 AKShare
的 ths.js 逻辑批量生成后写入令牌池文件传入。实测同一令牌只能用约 10 次，
超限后服务端间歇性返回 401（并非令牌过期，稍后同令牌偶能成功）；每页换一个
新令牌时 25/25 全部成功。因此本脚本每页（每次重试）都从池中取一个新令牌，
与 AKShare 逐页生成令牌的行为等价，只是生成被批量前置了。

退出码：
  0  成功，最后一行 stdout 为 JSON：{"rows":[...], "pages":N, "elapsed":秒}
  4  令牌池耗尽——主进程可重新生成令牌池后重试一次
  3  其它抓取/解析异常（行数异常、列定位失败等）——主进程应回退 AKShare
  2  --force-fail 测试开关触发（仅供回退验证）

礼貌抓取：并发上限 4，页间带随机小间隔；单页失败最多重试 4 次（每次换令牌）。
"""

import argparse
import json
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from scrapling.fetchers import Fetcher

BASE = "http://data.10jqka.com.cn/funds/ggzjl"
COUNT_URL = BASE + "/field/code/order/desc/ajax/1/free/1/"
PAGE_URL = BASE + "/field/zdf/order/desc/page/{}/ajax/1/free/1/"
MAX_WORKERS = 4
MAX_ATTEMPTS = 4


class TokenPool:
    """线程安全的令牌池：每次取一个新令牌，用完不放回。"""

    def __init__(self, tokens):
        self._tokens = list(tokens)
        self._lock = threading.Lock()
        self.used = 0

    def take(self):
        with self._lock:
            if not self._tokens:
                return None
            self.used += 1
            return self._tokens.pop(0)


class PageError(Exception):
    pass


class PoolExhausted(Exception):
    pass


def make_headers(token):
    return {
        "Accept": "text/html, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "hexin-v": token,
        "Referer": "http://data.10jqka.com.cn/funds/hyzjl/",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/90.0.4430.85 Safari/537.36",
        "X-Requested-With": "XMLHttpRequest",
    }


def cell_text(td):
    parts = td.css("::text").getall()
    return "".join(p.strip() for p in parts).strip()


def cell_link_text(td):
    t = td.css("a::text").get()
    return t.strip() if t else ""


def locate_columns(page):
    """按表头关键词定位列下标；失败返回 None 由调用方报错回退。"""
    heads = ["".join(t.strip() for t in th.css("::text").getall())
             for th in page.css("table thead th")]
    heads = [h for h in heads if h]
    idx = {}
    for i, h in enumerate(heads):
        if "代码" in h:
            idx.setdefault("code", i)
        elif "简称" in h:
            idx.setdefault("name", i)
        elif "净额" in h:
            idx.setdefault("net", i)
        elif "成交额" in h:
            idx.setdefault("turnover", i)
    if len(idx) == 4:
        return idx
    return None


def parse_rows(page, cols):
    rows = []
    for tr in page.css("table tbody tr"):
        tds = tr.css("td")
        if len(tds) <= max(cols.values()):
            continue
        code = cell_link_text(tds[cols["code"]]) or cell_text(tds[cols["code"]])
        name = cell_link_text(tds[cols["name"]]) or cell_text(tds[cols["name"]])
        net = cell_text(tds[cols["net"]])
        turnover = cell_text(tds[cols["turnover"]])
        if not code:
            continue
        rows.append({"code": code, "name": name, "net": net, "turnover": turnover})
    return rows


def fetch_url(url, pool):
    """带令牌轮换的抓取：每次尝试取一个新令牌；401/非200/空表都重试。
    返回 scrapling page；令牌耗尽抛 PoolExhausted，多次失败抛 PageError。"""
    last = None
    for attempt in range(MAX_ATTEMPTS):
        token = pool.take()
        if token is None:
            raise PoolExhausted("token pool exhausted")
        try:
            time.sleep(random.uniform(0.1, 0.3))
            p = Fetcher.get(url, headers=make_headers(token), timeout=30)
            if p.status == 200 and p.css("table tbody tr"):
                return p
            last = "status {}".format(p.status)
        except Exception as e:
            last = repr(e)
        time.sleep(0.8 * (attempt + 1))
    raise PageError("{} -> failed after {} attempts ({})".format(url, MAX_ATTEMPTS, last))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tokens-file", required=True, help="令牌池 JSON 文件（字符串数组）")
    ap.add_argument("--force-fail", action="store_true", help="测试开关：立即失败退出")
    args = ap.parse_args()

    if args.force_fail:
        print("force-fail switch on", file=sys.stderr)
        return 2

    try:
        with open(args.tokens_file, "r", encoding="utf-8") as f:
            tokens = json.load(f)
    except Exception as e:
        print("tokens file unreadable: {!r}".format(e), file=sys.stderr)
        return 3
    finally:
        try:
            os.unlink(args.tokens_file)
        except OSError:
            pass
    if not tokens:
        print("empty token pool", file=sys.stderr)
        return 4
    pool = TokenPool(tokens)

    t0 = time.time()

    # 1) 取总页数（与 AKShare 同一入口）
    try:
        p0 = fetch_url(COUNT_URL, pool)
    except PoolExhausted:
        print("token pool exhausted at count request", file=sys.stderr)
        return 4
    except PageError as e:
        print(str(e), file=sys.stderr)
        return 3
    info = p0.css("span.page_info::text").get()
    try:
        total_pages = int(str(info).split("/")[1])
    except Exception:
        print("page_info parse failed: {!r}".format(info), file=sys.stderr)
        return 3
    if total_pages < 1 or total_pages > 300:
        print("page count abnormal: {}".format(total_pages), file=sys.stderr)
        return 3

    # 2) 第 1 页单独抓，用于定位列
    try:
        p1 = fetch_url(PAGE_URL.format(1), pool)
    except PoolExhausted:
        print("token pool exhausted at page 1", file=sys.stderr)
        return 4
    except PageError as e:
        print(str(e), file=sys.stderr)
        return 3
    cols = locate_columns(p1)
    if cols is None:
        print("column locate failed", file=sys.stderr)
        return 3

    pages_rows = {1: parse_rows(p1, cols)}

    # 3) 其余页并发抓取（上限 4，每页独立令牌）
    if total_pages > 1:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futs = {ex.submit(fetch_url, PAGE_URL.format(n), pool): n
                    for n in range(2, total_pages + 1)}
            for fut in as_completed(futs):
                n = futs[fut]
                try:
                    p = fut.result()
                except PoolExhausted:
                    print("token pool exhausted at page {}".format(n), file=sys.stderr)
                    return 4
                except PageError as e:
                    print(str(e), file=sys.stderr)
                    return 3
                pages_rows[n] = parse_rows(p, cols)

    rows = []
    for n in range(1, total_pages + 1):
        rows.extend(pages_rows[n])

    # 4) 完整性校验：总行数应接近 页数*50（末页可少），且明显大于单页
    if len(rows) < 500 or len(rows) > total_pages * 50:
        print("row count abnormal: {} rows / {} pages".format(len(rows), total_pages),
              file=sys.stderr)
        return 3
    bad_code = sum(1 for r in rows if not (len(r["code"]) == 6 and r["code"].isdigit()))
    if bad_code > len(rows) * 0.02:
        print("too many bad codes: {}".format(bad_code), file=sys.stderr)
        return 3

    print(json.dumps({
        "rows": rows,
        "pages": total_pages,
        "tokens_used": pool.used,
        "elapsed": round(time.time() - t0, 2),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
