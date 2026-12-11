"""V2 评分。金额为元，比例为百分点，时间为带时区的 ISO 8601。"""
from collections import defaultdict
from datetime import datetime
from statistics import mean

WEIGHTS = dict(consistency=25, persistence=25, strength=20, sector_score=15,
               support=10, acceleration=5)
NOISE = 0.5


def clip(x):
    return min(100., max(0., x))


def direction(super_pct, big_pct, mid_pct):
    a, b, m = (x >= NOISE for x in (super_pct, big_pct, mid_pct))
    if a and b:
        balance = 2 * min(super_pct, big_pct) / (super_pct + big_pct)
        return 55 + 30*balance + 15*m, "多层资金共振" if m else "大资金共振"
    if a or b:
        if m:
            return 45, "超大单与中单同向" if a else "大中单同向"
        return 20, "超大单独强" if a else "大单独强"
    return 0, "大资金未共振"


def dynamics(row, history):
    """只用连续、同口径的有效窗口。缺失数据不视作零流入。"""
    s = dict(trend="样本不足", persistence=None, acceleration=None,
             withdrawal=False, streak=0, windows=0, net_5m=None, net_10m=None,
             interval_pct=None, drawdown_pct=None, speed=None, speed_change=None,
             interval_seconds=None, price_drawdown_pct=None)
    current = row
    intervals = []
    peak, high = row["main_net"], row["price"]
    for prev in reversed(history):
        if not prev or not current["usable"] or not prev["usable"]:
            break
        end, start = (datetime.fromisoformat(x["flow_at"]) for x in (current, prev))
        seconds = (end-start).total_seconds()
        cash = current["turnover"] - prev["turnover"]
        net = current["main_net"] - prev["main_net"]
        if (start.date() != end.date() or not 210 <= seconds <= 390
                or cash <= 0 or abs(net) > cash):
            break
        pct = net / cash * 100
        intervals.append((net, pct, net * 60 / seconds, seconds))
        peak = max(peak, prev["main_net"])
        high = max(high, prev["price"])
        current = prev
    if not intervals:
        return s
    net, pct, speed, seconds = intervals[0]
    dd = 100*(peak-row["main_net"])/peak if peak > 0 else None
    s.update(net_5m=net, interval_pct=pct, speed=speed, interval_seconds=seconds,
             drawdown_pct=dd, windows=len(intervals),
             price_drawdown_pct=100*(high-row["price"])/high)
    recent = intervals[:6]
    for _, value, *_ in intervals:
        if value < NOISE:
            break
        s["streak"] += 1
    if len(intervals) >= 2:
        old_net, old_pct, old_speed, old_seconds = intervals[1]
        if 510 <= seconds + old_seconds <= 690:
            s["net_10m"] = net + old_net
        change = (speed-old_speed) / max(abs(speed), abs(old_speed), 1)
        s.update(speed_change=speed-old_speed, acceleration=clip(50 + 50*change))
        s["persistence"] = (70 * mean(v >= NOISE for _, v, *_ in recent)
                            + 30 * min(s["streak"]/3, 1))
    else:
        old_pct = change = 0
    if pct <= -NOISE:
        s["withdrawal"] = bool(peak > 0 and (old_pct <= -NOISE or dd >= 20))
        s["trend"] = "资金撤退" if s["withdrawal"] else "区间流出"
    elif pct < NOISE:
        s["trend"] = "基本持平"
    elif old_pct < NOISE:
        s["trend"] = "区间流入"
    elif change >= .2:
        s["trend"] = "加速流入"
    elif change <= -.2:
        s["trend"] = "增速放缓"
    else:
        s["trend"] = "持续流入"
    return s


def peers(rows):
    groups = defaultdict(list)
    for r in rows:
        if r.get("sector") and r["usable"]:
            groups[r["sector"]].append(r)
    result = {}
    for group in groups.values():
        count = len(group)-1
        if count < 3:
            continue
        net = sum(r["main_net"] for r in group)
        amount = sum(r["turnover"] for r in group)
        positive = sum(r["main_net"] > 0 for r in group)
        rising = sum(r["chg_pct"] > 0 for r in group)
        for r in group:
            breadth = (positive - (r["main_net"] > 0))*100/count
            up = (rising - (r["chg_pct"] > 0))*100/count
            ratio = (net-r["main_net"])*100/(amount-r["turnover"])
            result[r["code"]] = dict(peer_count=count, peer_positive_pct=breadth,
                                     peer_up_pct=up, peer_net_pct=ratio,
                                     sector_score=.4*breadth+.3*up+.3*clip(50+5*ratio))
    return result


def assess(row, history, sector, prior):
    s = dynamics(row, history)
    s["consistency"], s["structure"] = direction(row["super_pct"], row["big_pct"], row["mid_pct"])
    s["sector_score"] = None
    s.update(sector or {})
    s["history_days"] = len(prior)
    s["historical_pct"] = None
    strength = [clip(row["main_pct"]*5)] * 3
    if len(prior) >= 5:
        s["historical_pct"] = 100*mean((x < row["main_pct"]) + .5*(x == row["main_pct"]) for x in prior)
        strength.append(s["historical_pct"])
    cap = row.get("float_cap")
    s["float_net_pct"] = row["main_net"]*100/cap if cap and cap > 0 else None
    if s["float_net_pct"] is not None:
        strength.append(clip(s["float_net_pct"]*200))
    s["strength"] = mean(strength)
    support = []
    if row.get("vwap"):
        support.append(clip(50+2500*(row["price"]/row["vwap"]-1)))
    if s["price_drawdown_pct"] is not None:
        support.append(clip(100-25*s["price_drawdown_pct"]))
    if row.get("volume_ratio") is not None:
        support.append(clip(row["volume_ratio"]*25))
    s["support"] = mean(support) if support else None
    s["coverage"] = sum(w for key, w in WEIGHTS.items() if s[key] is not None)
    # 缺项按中性分收缩，防止缺少历史的股票轻易得到极高分。
    score = sum((s[k] if s[k] is not None else 50)*w for k, w in WEIGHTS.items())/100
    if s["withdrawal"]:
        score = min(score, 39)
    elif s["trend"] == "区间流出":
        score = min(score, 59)
    s["force_score"] = round(score, 2)
    s["confirmed"] = bool(row["usable"] and s["streak"] >= 2 and s["consistency"] >= 55
                          and s["force_score"] >= 70 and row["main_pct"] >= 5)
    risks = []
    if row["chg_pct"] >= 9.5:
        risks.append("高涨幅")
    if row["chg_pct"] <= -5:
        risks.append("大幅下跌")
    if (s["price_drawdown_pct"] or 0) >= 3:
        risks.append("冲高回落")
    if s["withdrawal"]:
        risks.append("净流入回撤")
    if s["net_5m"] is not None and s["net_5m"] > 0 and row["price"] < history[-1]["price"]:
        risks.append("流入伴随下跌")
    s["risk"] = "、".join(risks) or "未触发"
    s["reason"] = "；".join([s["structure"], s["trend"], "强合力" if s["confirmed"] else "观察",
                          "风险 " + s["risk"], row["quality"]])
    return s
