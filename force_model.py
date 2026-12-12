"""V3 评分。金额为元，比例为百分点，时间为带时区的 ISO 8601。"""

from collections import defaultdict
from datetime import datetime
from statistics import mean
from math import isfinite

import json
from pathlib import Path

CONFIG = json.loads(Path(__file__).with_name("model.json").read_text(encoding="utf8"))
WEIGHTS = CONFIG["weights"]
if sum(WEIGHTS.values()) != 100 or min(WEIGHTS.values()) < 0 or max(WEIGHTS.values()) >= 100:
    raise ValueError("权重必须非负且合计 100")
NOISE = CONFIG["noise_pct"]
BUCKETS = ("super", "big", "mid", "small")


def clip(x):
    return min(100.0, max(0.0, x))


def direction(super_pct, big_pct, mid_pct):
    a, b, m = (x >= NOISE for x in (super_pct, big_pct, mid_pct))
    if a and b:
        balance = 2 * min(super_pct, big_pct) / (super_pct + big_pct)
        return 55 + 30 * balance + 15 * m, "多层资金共振" if m else "大资金共振"
    if a or b:
        if m:
            return 45, "超大单与中单同向" if a else "大中单同向"
        return 20, "超大单独强" if a else "大单独强"
    return 0, "大资金未共振"


def dynamics(row, history):
    """只用连续、同口径的有效窗口。缺失数据不视作零流入。"""
    s = dict(
        trend="样本不足",
        persistence=None,
        acceleration=None,
        withdrawal=False,
        streak=0,
        windows=0,
        net_5m=None,
        net_10m=None,
        interval_pct=None,
        drawdown_pct=None,
        speed=None,
        speed_change=None,
        interval_seconds=None,
        price_drawdown_pct=None,
    )
    current = row
    intervals = []
    peak, high = row["main_net"], row["price"]
    for prev in reversed(history):
        if not prev or not current["usable"] or not prev["usable"]:
            break
        end, start = (datetime.fromisoformat(x["flow_at"]) for x in (current, prev))
        seconds = (end - start).total_seconds()
        cash = current["turnover"] - prev["turnover"]
        net = current["main_net"] - prev["main_net"]
        if start.date() != end.date() or not 210 <= seconds <= 390 or cash <= 0 or abs(net) > cash:
            break
        pct = net / cash * 100
        intervals.append((net, pct, net * 60 / seconds, seconds))
        peak = max(peak, prev["main_net"])
        high = max(high, prev["price"])
        current = prev
    if not intervals:
        return s
    net, pct, speed, seconds = intervals[0]
    dd = 100 * (peak - row["main_net"]) / peak if peak > 0 else None
    s.update(
        net_5m=net,
        interval_pct=pct,
        speed=speed,
        interval_seconds=seconds,
        drawdown_pct=dd,
        windows=len(intervals),
        price_drawdown_pct=100 * (high - row["price"]) / high,
    )
    recent = intervals[:6]
    for _, value, *_ in intervals:
        if value < NOISE:
            break
        s["streak"] += 1
    if len(intervals) >= 2:
        old_net, old_pct, old_speed, old_seconds = intervals[1]
        if 510 <= seconds + old_seconds <= 690:
            s["net_10m"] = net + old_net
        change = (speed - old_speed) / max(abs(speed), abs(old_speed), 1)
        s.update(
            speed_change=speed - old_speed,
            acceleration=clip(50 + 50 * change) if pct >= NOISE else min(50, clip(50 + 50 * change)),
        )
        s["persistence"] = 70 * mean(v >= NOISE for _, v, *_ in recent) + 30 * min(s["streak"] / 3, 1)
    else:
        old_pct = change = 0
    if pct <= -NOISE:
        s["withdrawal"] = bool(peak > 0 and (old_pct <= -NOISE or dd >= CONFIG["exit_pct"]))
        s["trend"] = "资金撤退" if s["withdrawal"] else "区间流出"
    elif pct < NOISE:
        s["trend"] = "基本持平"
    elif old_pct < NOISE:
        s["trend"] = "区间流入"
    elif change >= 0.2:
        s["trend"] = "加速流入"
    elif change <= -0.2:
        s["trend"] = "增速放缓"
    else:
        s["trend"] = "持续流入"
    if len(recent) >= 2:
        positive = [max(0, v[2]) for v in recent]
        total = sum(positive)
        concentration = max(positive) / total if total else 1
        s["peak_share"] = concentration
        s["stability"] = 100 * (1 - concentration) / (1 - 1 / len(recent))
    return s


def split_window(row, prev, suffix):
    cash = row["turnover"] - prev["turnover"]
    changes = {}
    for key in BUCKETS:
        field = key + "_net"
        if row.get(field) is None or prev.get(field) is None:
            return {}
        change = row[field] - prev[field]
        if not isfinite(change) or abs(change) > cash:
            return {}
        changes[key + "_" + suffix] = change
    net = row["main_net"] - prev["main_net"]
    if abs(changes["super_" + suffix] + changes["big_" + suffix] - net) > max(5, cash * 0.002):
        return {}
    pct = [100 * changes[k + "_" + suffix] / cash for k in BUCKETS[:3]]
    score, label = direction(*pct)
    if min(pct[:2]) <= -NOISE and max(pct[:2]) >= NOISE:
        label = "超大单与大单分歧"
    changes.update({"direction_" + suffix: score, "structure_" + suffix: label})
    return changes


def update_state(row, history, s):
    prev = history[-1] if history else None
    joint = s.get("direction_5m", 0) >= 55
    for key in BUCKETS:
        delta = s.get(key + "_5m")
        cash = row["turnover"] - prev["turnover"] if s["windows"] else 0
        s[key + "_streak"] = (
            1 + prev.get(key + "_streak", 0) if delta is not None and delta >= NOISE * cash / 100 else 0
        )
    s["joint_streak"] = 1 + prev.get("joint_streak", 0) if joint and s["streak"] else 0
    last = next((r for r in reversed(history) if r and r.get("usable")), None)
    pending = bool(last and last.get("withdrawal"))
    s["exit_started"] = s["withdrawal"] and not pending
    s["recovered"] = False
    if pending or s["withdrawal"]:
        peak = last.get("exit_peak", last["main_net"]) if pending else None
        if peak is None:
            peak = max(x["main_net"] for x in [row, *history[-s["windows"] :]] if x)
        low = last.get("exit_low", last["main_net"]) if pending else row["main_net"]
        if row["usable"]:
            low = min(row["main_net"], low)
        s.update(exit_peak=peak, exit_low=low)
        restored = row["main_net"] >= low + CONFIG["recovery_fraction"] * (peak - low)
        s["recovered"] = (
            s["joint_streak"] >= 2
            and s["streak"] >= 2
            and restored
            and s["interval_pct"] >= CONFIG["min_interval_pct"]
        )
        s["withdrawal"] = not s["recovered"]
        if s["recovered"]:
            s["trend"] = "资金回流确认"
        elif not s["exit_started"]:
            s["trend"] = "回流待确认" if s["streak"] else "撤退观察"


def realtime(row, history, s, prior):
    s.setdefault("stability", None)
    s["interval_10m_pct"] = None
    if s["windows"]:
        s.update(split_window(row, history[-1], "5m"))
        s["price_change_5m"] = 100 * (row["price"] / history[-1]["price"] - 1)
        if abs(s["interval_pct"]) >= NOISE:
            s["price_response"] = s["price_change_5m"] / abs(s["interval_pct"])
    if s["net_10m"] is not None:
        cash = row["turnover"] - history[-2]["turnover"]
        s["interval_10m_pct"] = 100 * s["net_10m"] / cash
        s.update(split_window(row, history[-2], "10m"))
    cumulative, label = direction(row["super_pct"], row["big_pct"], row["mid_pct"])
    s["cumulative_structure"] = label
    s["structure"] = s.get("structure_5m", label)
    s["consistency"] = (
        (0.6 * s["direction_5m"] + 0.3 * s.get("direction_10m", 50) + 0.1 * cumulative)
        if "direction_5m" in s
        else cumulative
    )
    s["direction_basis"] = "增量" if "direction_5m" in s else "累计"
    s["history_days"] = len(prior)
    s["historical_pct"] = None
    if len(prior) >= 5:
        s["historical_pct"] = 100 * mean(
            (x < row["main_pct"]) + 0.5 * (x == row["main_pct"]) for x in prior
        )
    cap = row.get("float_cap")
    s["float_net_pct"] = row["main_net"] * 100 / cap if cap and cap > 0 else None
    cumulative_strength = clip(row["main_pct"] * 5)

    def intensity(value):
        return clip(100 * value / CONFIG["full_interval_pct"]) if value is not None else 50

    s["strength"] = (
        0.4 * intensity(s["interval_pct"])
        + 0.3 * intensity(s["interval_10m_pct"])
        + 0.2 * cumulative_strength
        + 0.1 * intensity_history(s["historical_pct"])
    )
    update_state(row, history, s)


def intensity_history(value):
    return 50 if value is None else value


def peers(rows):
    groups = defaultdict(list)
    for r in rows:
        if r.get("sector") and r["usable"]:
            groups[r["sector"]].append(r)
    result = {}
    for group in groups.values():
        count = len(group) - 1
        if count < 3:
            continue
        net = sum(r["main_net"] for r in group)
        amount = sum(r["turnover"] for r in group)
        positive = sum(r["main_net"] > 0 for r in group)
        rising = sum(r["chg_pct"] > 0 for r in group)
        for r in group:
            breadth = (positive - (r["main_net"] > 0)) * 100 / count
            up = (rising - (r["chg_pct"] > 0)) * 100 / count
            ratio = (net - r["main_net"]) * 100 / (amount - r["turnover"])
            result[r["code"]] = dict(
                peer_count=count,
                peer_positive_pct=breadth,
                peer_up_pct=up,
                peer_net_pct=ratio,
                sector_score=0.4 * breadth + 0.3 * up + 0.3 * clip(50 + 5 * ratio),
            )
    return result


def assess(row, history, sector, prior):
    s = dynamics(row, history)
    s["model"] = "v3"
    realtime(row, history, s, prior)
    s["sector_score"] = None
    s.update(sector or {})
    support = []
    if row.get("vwap"):
        support.append(clip(50 + 2500 * (row["price"] / row["vwap"] - 1)))
    if s["price_drawdown_pct"] is not None:
        support.append(clip(100 - 25 * s["price_drawdown_pct"]))
    if row.get("volume_ratio") is not None:
        support.append(clip(row["volume_ratio"] * 25))
    s["support"] = mean(support) if support else None
    s["coverage"] = sum(w for key, w in WEIGHTS.items() if s[key] is not None)
    confidence = s["coverage"]
    if "direction_5m" not in s:
        confidence -= WEIGHTS["consistency"] * 0.6
    if "direction_10m" not in s:
        confidence -= WEIGHTS["consistency"] * 0.3
    if s["interval_pct"] is None:
        confidence -= WEIGHTS["strength"] * 0.4
    if s["interval_10m_pct"] is None:
        confidence -= WEIGHTS["strength"] * 0.3
    if s["historical_pct"] is None:
        confidence -= WEIGHTS["strength"] * 0.1
    s["confidence"] = max(0, confidence) if row["usable"] else 0
    # 缺项按中性分收缩，防止缺少历史的股票轻易得到极高分。
    score = sum((s[k] if s[k] is not None else 50) * w for k, w in WEIGHTS.items()) / 100
    if s["withdrawal"]:
        score = min(score, 39)
    elif s["trend"] == "区间流出":
        score = min(score, 59)
    s["force_score"] = round(score, 2)
    s["confirmed"] = bool(
        row["usable"]
        and s["streak"] >= 2
        and s["joint_streak"] >= 2
        and s.get("direction_10m", 0) >= 55
        and not s["withdrawal"]
        and s["interval_pct"] >= CONFIG["min_interval_pct"]
        and s["force_score"] >= CONFIG["confirm_score"]
        and row["main_pct"] >= CONFIG["min_main_pct"]
    )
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
    if s.get("price_change_5m", 0) > 0 and (s["net_5m"] or 0) < 0:
        risks.append("流出伴随上涨")
    if s["windows"] and "direction_5m" not in s:
        risks.append("分单增量缺失")
    if (s["interval_pct"] or 0) >= 5 and abs(s.get("price_change_5m", 0)) < 0.1:
        risks.append("流入伴随滞涨")
    s["risk"] = "、".join(risks) or "未触发"
    s["reason"] = "；".join(
        [
            s["structure"],
            s["trend"],
            "强合力" if s["confirmed"] else "观察",
            "风险 " + s["risk"],
            row["quality"],
        ]
    )
    return s
