"""Local point-in-time snapshots. One atomic record per source, mode and minute."""

import json
import sqlite3
from collections import defaultdict
from contextlib import closing

from datetime import timedelta
from pathlib import Path


class SnapshotStore:
    def __init__(self, directory):
        directory = Path(directory)
        directory.mkdir(exist_ok=True, parents=True)
        self.path = directory / "force_v2.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS snapshots (
                day TEXT, minute TEXT, source TEXT, mode TEXT, started TEXT, payload TEXT,
                PRIMARY KEY(day, minute, source, mode))""")

            db.execute("""CREATE TABLE IF NOT EXISTS signals (
                day TEXT, minute TEXT, source TEXT, mode TEXT, code TEXT, score REAL,
                confirmed INTEGER, withdrawal INTEGER, net_5m REAL,
                PRIMARY KEY(day, minute, source, mode, code))""")
            db.execute("CREATE INDEX IF NOT EXISTS signals_code ON signals(code,day,minute)")

    def save(self, at, source, mode, rows, top, **meta):
        data = json.dumps(
            dict(rows=rows, top=[r["code"] for r in top], **meta),
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?,?)",
                (at.date().isoformat(), at.strftime("%H:%M"), source, mode, at.isoformat(), data),
            )

            key = (at.date().isoformat(), at.strftime("%H:%M"), source, mode)
            db.execute("DELETE FROM signals WHERE day=? AND minute=? AND source=? AND mode=?", key)
            db.executemany(
                "INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    (
                        *key,
                        r["code"],
                        r.get("force_score"),
                        r.get("confirmed"),
                        r.get("withdrawal"),
                        r.get("net_5m"),
                    )
                    for r in rows
                ],
            )

    def history(self, at, source, mode):
        if mode not in ("morning_live", "afternoon_live"):
            return [], {}
        day, minute = at.date().isoformat(), at.strftime("%H:%M")
        with closing(sqlite3.connect(self.path)) as db:
            past = db.execute(
                """SELECT payload FROM snapshots WHERE day=? AND minute<?
                AND source=? AND mode=? ORDER BY minute""",
                (day, minute, source, mode),
            )
            history = [{r["code"]: r for r in json.loads(data)["rows"]} for (data,) in past]
            prior = defaultdict(list)
            for (data,) in db.execute(
                """SELECT payload FROM snapshots WHERE day<? AND minute=?
                    AND source=? AND mode=? ORDER BY day DESC LIMIT 20""",
                (day, minute, source, mode),
            ):
                for r in json.loads(data)["rows"]:
                    if r["usable"]:
                        prior[r["code"]].append(r["main_pct"])
        return history, dict(prior)

    def watch(self, at):
        with closing(sqlite3.connect(self.path)) as db:
            tracked = set()
            for (data,) in db.execute(
                """SELECT payload FROM snapshots WHERE day=? AND minute<?
                    AND minute>=? AND mode='morning_live'""",
                (
                    at.date().isoformat(),
                    at.strftime("%H:%M"),
                    (at - timedelta(minutes=30)).strftime("%H:%M"),
                ),
            ):
                snapshot = json.loads(data)
                tracked.update(snapshot["top"])
                tracked.update(
                    r["code"] for r in snapshot["rows"] if r.get("confirmed") or r.get("withdrawal")
                )
            return tracked

    def panel(self, at, source):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                """SELECT payload FROM snapshots WHERE day=? AND source=?
                AND mode='morning_live' AND minute<? ORDER BY minute LIMIT 1""",
                (at.date().isoformat(), source, at.strftime("%H:%M")),
            ).fetchone()
        if not row:
            return set()
        return {r["code"] for r in json.loads(row[0])["rows"] if r["usable"]}

    def market_history(self, at, source):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(
                """SELECT day,minute,json_extract(payload,'$.market') FROM snapshots
                WHERE source=? AND mode='morning_live' AND
                ((day=? AND minute<?) OR (day<? AND minute=?)) ORDER BY day DESC,minute DESC LIMIT 25""",
                (
                    source,
                    at.date().isoformat(),
                    at.strftime("%H:%M"),
                    at.date().isoformat(),
                    at.strftime("%H:%M"),
                ),
            )
            return [(day, minute, json.loads(market)) for day, minute, market in rows if market]

    def runs(self):
        with closing(sqlite3.connect(self.path)) as db:
            for day, src, minute, data in db.execute("""SELECT day,source,minute,payload
                    FROM snapshots WHERE mode='morning_live' ORDER BY day,source,minute"""):
                yield day, src, minute, json.loads(data)

    def frames(self, day, source, mode):
        with closing(sqlite3.connect(self.path)) as db:
            for stamp, blob in db.execute(
                """SELECT minute,payload FROM snapshots
                    WHERE day=? AND source=? AND mode=? ORDER BY minute""",
                (day, source, mode),
            ):
                yield stamp, json.loads(blob)
