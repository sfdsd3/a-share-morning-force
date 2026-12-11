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
    return [(r[k] if r.get(k) is not None else 50)/100 for k in WEIGHTS]


def learn(samples):
    """只用于研究的带正则线性概率模型，裁掉负系数并归一化。"""
    if len(samples) < 200 or len({x[0] for x in samples}) < 20:
        return None
    x = np.asarray([r[1] for r in samples])
    y = np.asarray([r[2] for r in samples])
    x = x - x.mean(axis=0)
    beta = np.linalg.solve(x.T @ x + np.eye(len(WEIGHTS)), x.T @ (y-y.mean()))
    beta = np.maximum(0, beta)
    return beta / beta.sum() if beta.sum() > 1e-8 else None


def outcome(path, horizon):
    if any(not r or not r["usable"] for r in path):
        return None
    begin, end = path[0], path[-1]
    elapsed = (datetime.fromisoformat(end["flow_at"]) -
               datetime.fromisoformat(begin["flow_at"])).total_seconds()
    if abs(elapsed - horizon*60) > 90:
        return None
    high = begin["price"]
    dd = 0
    for a, b in zip(path, path[1:]):
        amount = b["turnover"]-a["turnover"]
        if amount <= 0 or abs(b["main_net"]-a["main_net"]) > amount:
            return None
        high = max(high, b["price"])
        dd = max(dd, 100*(1-b["price"]/high))
    return (int(end["main_net"] > begin["main_net"]),
            100*(end["price"]/begin["price"]-1), dd)


def summarize(selected):
    valid = [x for x in selected if x is not None]
    def avg(i):
        return round(mean(x[i] for x in valid), 4) if valid else None
    return dict(selected=len(selected), observed=len(valid),
                coverage_pct=round(100*len(valid)/len(selected), 2) if selected else None,
                flow_hit_pct=round(100*mean(x[0] for x in valid), 2) if valid else None,
                mean_return_pct=avg(1), mean_max_drawdown_pct=avg(2),
                mean_excess_vs_pool_pct=avg(3))


def evaluate(store, horizon, top):
    history = defaultdict(list)
    tracks = {k: [] for k in ["v2", "legacy", "main_pct", "confirmed", "learned", "pool"]}
    weights_by_source = {}
    for (day, src), runs in groupby(store.runs(), key=lambda x: x[:2]):
        # 固定当天权重后，才加载当天训练标签。各源独立。
        weights = learn(history[src])
        if weights is not None:
            weights_by_source[src] = dict(day=day, weights=dict(zip(WEIGHTS, weights.tolist())))
        frames = {}
        for _, _, clock, data in runs:
            hour, minute = map(int, clock.split(":"))
            frames[60*hour+minute] = {r["code"]: r for r in data["rows"]}
        for t, frame in frames.items():
            if t+horizon > 11*60+30:
                continue
            window = [frames.get(j, {}) for j in range(t, t+horizon+1, 5)]
            pool = [r for r in frame.values() if r["eligible"] and r["usable"]]
            labels = {}
            for r in pool:
                code = r["code"]
                ans = outcome([p.get(code) for p in window], horizon)
                if ans:
                    labels[code] = ans
                    history[src].append((day, features(r), ans[0]))
            baseline = mean(x[1] for x in labels.values()) if labels else None
            targets = {code: (*value, value[1]-baseline) for code, value in labels.items()}
            def ordered(key):
                return sorted(pool, key=lambda r: (-r[key], r["code"]))
            ranking = ordered("force_score")
            groups = dict(v2=ranking[:top], legacy=ordered("legacy_score")[:top],
                          main_pct=ordered("main_pct")[:top], pool=pool,
                          confirmed=[r for r in ranking if r["confirmed"]][:top])
            if weights is not None:
                groups["learned"] = sorted(pool, key=lambda r: (-np.dot(features(r), weights),
                                                                r["code"]))[:top]
            for name, picks in groups.items():
                tracks[name].extend(targets.get(r["code"]) for r in picks)
    return {**{k: summarize(v) for k, v in tracks.items()}, "last_test_weights": weights_by_source}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path(__file__).parent / "outputs")
    parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args()
    if args.top < 1:
        parser.error("--top 必须为正")
    store = SnapshotStore(args.directory)
    print(json.dumps({f"{h}m": evaluate(store, h, args.top) for h in (15, 30)},
                     indent=2, ensure_ascii=False, allow_nan=False))
