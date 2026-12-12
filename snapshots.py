"""Local point-in-time snapshots. One atomic record per source, mode and minute."""
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from html import escape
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

    def save(self, at, source, mode, rows, top, **meta):
        data = json.dumps(dict(rows=rows, top=[r["code"] for r in top], **meta),
                          allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?,?)",
                       (at.date().isoformat(), at.strftime("%H:%M"), source, mode,
                        at.isoformat(), data))

    def history(self, at, source, mode):
        if mode not in ("morning_live", "afternoon_live"):
            return [], {}
        day, minute = at.date().isoformat(), at.strftime("%H:%M")
        with closing(sqlite3.connect(self.path)) as db:
            past = db.execute("""SELECT payload FROM snapshots WHERE day=? AND minute<?
                AND source=? AND mode=? ORDER BY minute""", (day, minute, source, mode))
            history = [{r["code"]: r for r in json.loads(data)["rows"]} for data, in past]
            prior = defaultdict(list)
            for data, in db.execute("""SELECT payload FROM snapshots WHERE day<? AND minute=?
                    AND source=? AND mode=? ORDER BY day DESC LIMIT 20""", (day, minute, source, mode)):
                for r in json.loads(data)["rows"]:
                    if r["usable"]:
                        prior[r["code"]].append(r["main_pct"])
        return history, dict(prior)

    def watch(self, at):
        with closing(sqlite3.connect(self.path)) as db:
            tracked = set()
            for data, in db.execute("""SELECT payload FROM snapshots WHERE day=? AND minute<?
                    AND minute>=? AND mode='morning_live'""",
                    (at.date().isoformat(), at.strftime("%H:%M"),
                     (at-timedelta(minutes=30)).strftime("%H:%M"))):
                snapshot = json.loads(data)
                tracked.update(snapshot["top"])
                tracked.update(r["code"] for r in snapshot["rows"] if r.get("confirmed") or r.get("withdrawal"))
            return tracked

    def panel(self, at, source):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("""SELECT payload FROM snapshots WHERE day=? AND source=?
                AND mode='morning_live' AND minute<? ORDER BY minute LIMIT 1""",
                (at.date().isoformat(), source, at.strftime("%H:%M"))).fetchone()
        if not row:
            return set()
        return {r["code"] for r in json.loads(row[0])["rows"] if r["usable"]}

    def market_history(self, at, source):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""SELECT day,minute,json_extract(payload,'$.market') FROM snapshots
                WHERE source=? AND mode='morning_live' AND
                ((day=? AND minute<?) OR (day<? AND minute=?)) ORDER BY day DESC,minute DESC LIMIT 25""",
                (source,at.date().isoformat(),at.strftime("%H:%M"),at.date().isoformat(),at.strftime("%H:%M")))
            return [(day, minute, json.loads(market)) for day,minute,market in rows if market]

    def runs(self):
        with closing(sqlite3.connect(self.path)) as db:
            for day, src, minute, data in db.execute("""SELECT day,source,minute,payload
                    FROM snapshots WHERE mode='morning_live' ORDER BY day,source,minute"""):
                yield day, src, minute, json.loads(data)


def dashboard(path, meta):
    def table(records):
        cells = []
        for r in records:
            value = r["net_5m"]
            fields = [r["code"], r["name"], r["force_score"], r["structure"], r["trend"],
                      "—" if value is None else f"{value/10000:+,.1f}", r["streak"],
                      r["risk"], r["quality"]]
            cells.append("<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in fields) + "</tr>")
        if not cells:
            return "<p>暂无符合条件的记录</p>"
        return ("<div><table><thead><tr>" + "".join(f"<th>{x}</th>" for x in
                ["代码","名称","合力分","方向","趋势","近5分钟（万元）","连续流入段","风险","数据质量"])
                + "</tr></thead><tbody>" + "".join(cells) + "</tbody></table></div>")

    html = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="60">
<title>早盘资金合力</title><style>body{font:16px system-ui;background:#f3f6fa;color:#142d44;
margin:4vw}div{overflow:auto}table{border-collapse:collapse;background:white;width:100%}
th,td{padding:12px;text-align:left;white-space:nowrap;border-bottom:1px solid #dae4ed}
th{background:#14354b;color:white}td:nth-child(3){font-weight:bold;color:#006957}
h2{margin-top:2em}p{line-height:1.7}small{color:#42576a}</style><h1>早盘资金合力</h1>"""
    html += "<p>" + escape(" · ".join([meta["generated_at"], meta["mode"], meta["data_source"]])) + "</p>"
    html += "<small>按成交单规模估算，不能识别账户身份。页面每分钟重读本地结果，采集需单独运行。</small>"
    html += "<h2>已确认强合力</h2>" + table(meta["strong"])
    html += "<h2>撤退提醒</h2>" + table(meta["withdrawals"])
    html += "<h2>本次排名</h2>" + table(meta["top"])
    html += "<p>" + escape(" · ".join(meta["notes"])) + "</p></html>"
    path.write_text(html, encoding="utf8")
