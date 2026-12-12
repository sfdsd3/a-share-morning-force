"""Generate a standalone dashboard, including point-in-time intraday replay."""

import argparse
from datetime import date
import json
from pathlib import Path
from snapshots import SnapshotStore

FIELDS = (
    "code name force_score structure direction_basis trend net_5m confidence risk "
    "main_net main_pct super_5m big_5m mid_5m small_5m confirmed withdrawal "
    "drawdown_pct speed_change usable eligible interval_pct"
).split()


def render(root, day, source, mode, path):
    store = SnapshotStore(root)
    frames = []
    for stamp, data in store.frames(day, source, mode):
        rows = data["rows"]
        leaders = sorted(
            (r for r in rows if r.get("eligible") and r.get("trend") == "加速流入"),
            key=lambda r: -r["speed_change"],
        )[:10]
        exits = [r["code"] for r in rows if r.get("withdrawal")]
        confirmed = [r["code"] for r in rows if r.get("confirmed")]
        frames.append(
            dict(
                time=stamp,
                ready=data.get("generated_at"),
                top=data["top"],
                market=data.get("market", {}),
                notes=data.get("notes", []),
                fast=[r["code"] for r in leaders],
                exits=exits,
                strong=confirmed,
                rows={r["code"]: {k: r[k] for k in FIELDS if k in r} for r in rows},
            )
        )
    if not frames:
        raise ValueError("所选日期、来源和模式没有可回放的快照")
    metrics = Path(root) / "evaluation.json"
    analysis = json.loads(metrics.read_text("utf8")) if metrics.exists() else {}
    payload = dict(
        day=day,
        source=source,
        mode=mode,
        frames=frames,
        analysis=analysis,
        live=path.name == "latest.html",
    )
    html = Path(__file__).with_name("dashboard.html").read_text("utf8")
    blob = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace(
        "<", r"\u003c"
    )
    tmp = path.with_suffix(".tmp.html")
    tmp.write_text(html.replace("__PAYLOAD__", blob), encoding="utf8")
    tmp.replace(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--source", choices=["em", "tencent"], default="tencent")
    parser.add_argument(
        "--mode", choices=["morning_live", "afternoon_live", "proxy_full_day"], default="morning_live"
    )
    args = parser.parse_args()
    root = Path(__file__).parent / "outputs"
    path = root / f"replay_{args.date}_{args.source}_{args.mode}.html"
    render(root, str(args.date), args.source, args.mode, path)
    print(path)
