"""按日期滚动检验未来资金增量；只读取本地早盘实采快照。"""

import argparse
import json
from collections import defaultdict
from datetime import datetime
from itertools import groupby
from pathlib import Path
from statistics import mean

import numpy as np

from force_model import WEIGHTS
from snapshots import SnapshotStore


def features(r):
    return [(r[k] if r.get(k) is not None else 50) / 100 for k in WEIGHTS]


def learn(samples):
    """只用于研究的带正则线性概率模型，裁掉负系数并归一化。"""
    if len(samples) < 200 or len({x[0] for x in samples}) < 20:
        return None
    x = np.asarray([r[1] for r in samples])
    y = np.asarray([r[2] for r in samples])
    x = x - x.mean(axis=0)
    beta = np.linalg.solve(x.T @ x + np.eye(len(WEIGHTS)), x.T @ (y - y.mean()))
    beta = np.maximum(0, beta)
    return beta / beta.sum() if beta.sum() > 1e-8 else None


def outcome(path, horizon):
    if any(not r or not r["usable"] for r in path):
        return None
    begin, end = path[0], path[-1]
    elapsed = (
        datetime.fromisoformat(end["flow_at"]) - datetime.fromisoformat(begin["flow_at"])
    ).total_seconds()
    if abs(elapsed - horizon * 60) > 90:
        return None
    high = begin["price"]
    dd = 0
    for a, b in zip(path, path[1:]):
        amount = b["turnover"] - a["turnover"]
        seconds = (
            datetime.fromisoformat(b["flow_at"]) - datetime.fromisoformat(a["flow_at"])
        ).total_seconds()
        if not 210 <= seconds <= 390:
            return None
        if amount <= 0 or abs(b["main_net"] - a["main_net"]) > amount:
            return None
        high = max(high, b["price"])
        dd = max(dd, 100 * (1 - b["price"] / high))
    return (int(end["main_net"] > begin["main_net"]), 100 * (end["price"] / begin["price"] - 1), dd)


def summarize(selected):
    valid = [x for x in selected if x is not None]

    def avg(i):
        return round(mean(x[i] for x in valid), 4) if valid else None

    return dict(
        selected=len(selected),
        observed=len(valid),
        coverage_pct=round(100 * len(valid) / len(selected), 2) if selected else None,
        flow_hit_pct=round(100 * mean(x[0] for x in valid), 2) if valid else None,
        mean_return_pct=avg(1),
        mean_max_drawdown_pct=avg(2),
        mean_excess_vs_pool_pct=avg(3),
    )


def ablated(row, omitted):
    weight = WEIGHTS[omitted]
    score = sum(
        w * (row[k] if row.get(k) is not None else 50) for k, w in WEIGHTS.items() if k != omitted
    ) / (100 - weight)
    if row.get("withdrawal"):
        return min(score, 39)
    if row.get("trend") == "区间流出":
        return min(score, 59)
    return score


def signals(frames, t, code, field):
    previous = frames.get(t - 5, {}).get(code)
    return not previous or not previous.get(field)


def ordered(pool, key):
    return sorted(pool, key=lambda row: (-row[key], row["code"]))


def evaluate(store, horizon, top):
    history = defaultdict(list)
    tracks = defaultdict(list)
    by_source = defaultdict(lambda: defaultdict(list))
    days = defaultdict(list)
    events = defaultdict(list)
    durations, leads = [], []
    weights_by_source = {}
    for (day, src), runs in groupby(store.runs(), key=lambda x: x[:2]):
        weights = learn(history[src])
        if weights is not None:
            weights_by_source[src] = dict(day=day, weights=dict(zip(WEIGHTS, weights.tolist())))
        frames, info = {}, {}
        for _, _, clock, data in runs:
            hour, minute = map(int, clock.split(":"))
            t = 60 * hour + minute
            frames[t] = {r["code"]: r for r in data["rows"]}
            info[t] = data
        panel = {code for code, row in frames[min(frames)].items() if row["usable"]}
        for t, frame in frames.items():
            version = info[t].get("model", "v2")
            # 旧快照没有榜单可见时间，仅用于原口径复盘。
            entry = t + 5 if version == "v3" else t
            if entry + horizon > 690:
                continue
            generated = info[t].get("generated_at")
            window = [frames.get(j, {}) for j in range(entry, entry + horizon + 1, 5)]
            pool = [r for r in frame.values() if r["eligible"] and r["usable"]]
            labels = {}
            for r in frame.values():
                if not r["usable"]:
                    continue
                code = r["code"]
                path = [p.get(code) for p in window]
                if version == "v3":
                    if not generated or not path[0]:
                        continue
                    ready = datetime.fromisoformat(generated)
                    if any(
                        datetime.fromisoformat(path[0].get(key) or path[0]["flow_at"]) <= ready
                        for key in ("spot_at", "flow_at")
                    ):
                        continue
                ans = outcome(path, horizon)
                if ans:
                    labels[code] = ans
                    if r["eligible"] and version == "v3":
                        history[src].append((day, features(r), ans[0]))
            valid = [labels[r["code"]][1] for r in pool if r["code"] in labels]
            baseline = mean(valid) if valid else 0
            targets = {code: (*value, value[1] - baseline) for code, value in labels.items()}


            ranking = ordered(pool, "force_score")
            groups = {
                version: ranking[:top],
                "legacy": ordered(pool, "legacy_score")[:top],
                "main_pct": ordered(pool, "main_pct")[:top],
                "pool": pool,
                "confirmed": [r for r in ranking if r["confirmed"]][:top],
            }
            if version != "v3":
                groups = {("v2_" + k if k != "v2" else k): v for k, v in groups.items()}
                # 只有旧数据时保留原有字段，混合期使用独立的 V3 对照组。
            if version == "v3":
                fixed = [r for r in ranking if r["code"] in panel]
                groups["fixed_v3"] = fixed[:top]
                for metric in ("legacy_score", "main_pct"):
                    groups["fixed_" + metric] = [r for r in ordered(pool, metric) if r["code"] in panel][:top]
                for factor in WEIGHTS:
                    groups["without_" + factor] = sorted(
                        fixed, key=lambda r: (-ablated(r, factor), r["code"])
                    )[:top]
                if weights is not None:
                    groups["learned"] = sorted(
                        fixed, key=lambda r: (-np.dot(features(r), weights), r["code"])
                    )[:top]
                for r in frame.values():
                    code = r["code"]
                    if not r["usable"]:
                        continue
                    if r["eligible"]:
                        band = int(min(99, r["force_score"]) // 10) * 10
                        events[f"score_{band}"].append(targets.get(code))
                    if r["confirmed"] and signals(frames, t, code, "confirmed"):
                        events["confirmed"].append(targets.get(code))
                        end = t + 5
                        while frames.get(end, {}).get(code, {}).get("confirmed"):
                            end += 5
                        if frames.get(end, {}).get(code, {}).get("usable"):
                            durations.append(end - t)
                    if r.get("exit_started"):
                        events["exit"].append(
                            (
                                *targets[code],
                                int(window[-1][code]["main_net"] < window[0][code]["main_net"]),
                            )
                            if code in labels
                            else None
                        )
                        if code in labels:
                            for j, future in enumerate(window):
                                if future[code]["price"] <= r["price"] * 0.99:
                                    leads.append(entry - t + 5 * j)
                                    break
            for name, picks in groups.items():
                values = [targets.get(r["code"]) for r in picks]
                tracks[name].extend(values)
                by_source[src][name].extend(values)
                if version == "v3" and name == "v3":
                    days[day].extend(values)

    def report(data):
        return {k: summarize(v) for k, v in data.items()}

    result = report(tracks)
    if "v3" not in result:
        for name in ("legacy", "main_pct", "pool", "confirmed"):
            if "v2_" + name in result:
                result[name] = result["v2_" + name]
    exits = [x for x in events["exit"] if x is not None]
    result.update(
        events=report(events),
        by_source={k: report(v) for k, v in by_source.items()},
        by_day=report(days),
        last_test_weights=weights_by_source,
        mean_confirmed_minutes=mean(durations) if durations else None,
        completed_episodes=len(durations),
        exit_decline_pct=100 * mean(x[4] for x in exits) if exits else None,
        mean_minutes_to_one_pct_drop=mean(leads) if leads else None,
        observed_price_drops=len(leads),
    )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path(__file__).parent / "outputs")
    parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args()
    if args.top < 1:
        parser.error("--top 必须为正")
    store = SnapshotStore(args.directory)
    results = {f"{h}m": evaluate(store, h, args.top) for h in (5, 15, 30)}
    print(json.dumps(results, indent=2, ensure_ascii=False, allow_nan=False))
    (args.directory / "evaluation.json").write_text(
        json.dumps(results, ensure_ascii=False, allow_nan=False), encoding="utf8"
    )
