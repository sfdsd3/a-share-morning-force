"""独立于个股预筛的行情背景。行业分类来源分开显示。"""

from datetime import date, timedelta
import json
from pathlib import Path

import pandas as pd


def calendar_open(days, day):
    if not days or day < min(days) or day > max(days):
        return None
    return day in days


def trading_day(root, day):
    import akshare as ak

    path = Path(root) / "trading_days.json"
    if path.exists():
        days = [date.fromisoformat(x) for x in json.loads(path.read_text("utf8"))]
        if calendar_open(days, day) is not None:
            return day in days
    days = list(ak.calendar_trade_date_hist_sina()["trade_date"])
    result = calendar_open(days, day)
    if result is None:
        raise ValueError("日历未覆盖今天，请核实交易日")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([d.isoformat() for d in days]), encoding="utf8")
    return result


def summary(spot, info):
    if spot is None or spot.empty:
        return {}
    data = spot[(spot.turnover > 0) & spot.chg_pct.notna()].drop_duplicates("code").copy()
    if data.empty:
        return {}
    data["sector"] = data.code.map(lambda code: info.get(code, {}).get("sector"))
    sectors = []
    for name, group in data.groupby("sector"):
        sectors.append(
            dict(
                name=name,
                count=len(group),
                change=float(group.chg_pct.mean()),
                up_pct=100 * float((group.chg_pct > 0).mean()),
            )
        )
    return dict(
        count=len(data),
        up_pct=100 * float((data.chg_pct > 0).mean()),
        rising=int((data.chg_pct > 0).sum()),
        falling=int((data.chg_pct < 0).sum()),
        turnover=float(data.turnover.sum()),
        sectors=sectors,
    )


def external_market(notes, at):
    import akshare as ak

    out = {}
    for key, fun, fields in [
        (
            "industries",
            lambda: ak.stock_fund_flow_industry_ths(),
            {"行业": "name", "行业-涨跌幅": "change", "净额": "net", "领涨股": "leader"},
        ),
        (
            "concepts",
            lambda: ak.stock_sector_spot("概念"),
            {"板块": "name", "涨跌幅": "change", "股票名称": "leader"},
        ),
        ("indices", lambda: ak.index_zh_spot_sina(), {"名称": "name", "涨跌幅": "change"}),
    ]:
        try:
            frame = fun()[list(fields)].rename(columns=fields)
            if key == "indices":
                frame = frame[frame.name.isin(["上证指数", "深证成指", "创业板指", "沪深300"])]
            frame["change"] = pd.to_numeric(frame.change, errors="coerce")
            if "net" in frame:
                frame["net"] = pd.to_numeric(frame.net, errors="coerce")
            out[key] = json.loads(
                frame.dropna()
                .drop_duplicates("name")
                .sort_values("change", ascending=False)
                .to_json(orient="records")
            )
        except Exception as exc:
            notes.append(f"{key} 暂缺 {type(exc).__name__}")
    if at.weekday() < 5:
        for name, fetch in (("limit_up", ak.stock_zt_pool_em), ("limit_down", ak.stock_zt_pool_dtgc_em)):
            try:
                out[name] = len(fetch(date=at.strftime("%Y%m%d")))
            except Exception as exc:
                notes.append(f"{name} 暂缺 {type(exc).__name__}")
    return out


def enrich(market, history, at):
    today = []
    expected = at
    for day, minute, data in history:
        expected -= timedelta(minutes=5)
        if day != at.date().isoformat() or minute != expected.strftime("%H:%M"):
            break
        today.append(data)
    prior = next((m for d, _, m in history if d < at.date().isoformat()), {})
    if market.get("turnover") and prior.get("turnover"):
        market["turnover_change_pct"] = 100 * (market["turnover"] / prior["turnover"] - 1)
    if today:
        market["strong_change"] = market["strong_count"] - today[0].get("strong_count", 0)
    for sector in market.get("industries", []):
        last = sector["net"]
        sector["inflow_streak"] = 0
        for frame in today:
            prev = next((r for r in frame.get("industries", []) if r["name"] == sector["name"]), None)
            if not prev:
                break
            if "net_change" not in sector:
                sector["net_change"] = last - prev["net"]
            if last <= prev["net"]:
                break
            sector["inflow_streak"] += 1
            last = prev["net"]
