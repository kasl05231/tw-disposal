"""Daily self check. Exits with an error (GitHub then emails the owner) when:
- the rule replay no longer matches real disposals,
- our "1 more time" list differs from the official list for the same day,
- a stock announced for disposal on the data day is still listed as "1-2 more",
- the late run finds that today's data never arrived, or data is 2+ trading days old,
- a trading day has no price / PE file (6-day windows would be wrong),
- the exchange changed a table's columns (fetch refused to save it),
- docs/data.json is missing something the page needs.
Each message says where to look first.
"""
import datetime as dt
import re
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import engine  # noqa: E402  (holiday list and file helpers)

problems = []
d = json.load(open(os.path.join(ROOT, "docs", "data.json"), encoding="utf-8"))

if "verify" not in d:
    problems.append("data.json has no 'verify' (last trading day check)")
# today's list must be in the archive (data/forecast/v2/<next day>.json), as published
nx = (d.get("twse") or {}).get("next")
if nx and not os.path.exists(os.path.join(ROOT, "data", "forecast", "v2", nx + ".json")):
    problems.append(f"forecast archive for {nx} is missing -> check archive() in engine.py")

for m in ("twse", "tpex"):
    o = d.get(m) or {}
    for key in ("date", "replay", "now", "cur", "watch", "bt", "stats", "clauseCheck"):
        if key not in o:
            problems.append(f"{m}: data.json has no '{key}'")
    nost = [x["code"] for x in o.get("now", []) if set(x.get("st") or {}) < {"5", "7", "8"}]
    if nost:
        problems.append(f"{m}: no per-clause state for {nost[:5]} -> check clause_state in engine.py")
    tp, fp, fn = o.get("replay", [0, 0, 0])
    if tp + fn and tp / (tp + fn) < 0.99:
        problems.append(f"{m}: rule replay found only {tp}/{tp + fn} real disposals")
    if fp > 2:
        problems.append(f"{m}: rule replay made {fp} disposals that did not happen")
    # stocks already announced for disposal on the data day must not be in the 1-2 more list
    disposed = {str(r[2]) for f in glob.glob(os.path.join(ROOT, "data", "raw", f"{m}_punish", "*.json"))
                for r in engine.load(f, []) if engine.roc(r[1]) == o.get("date")}
    clash = sorted(x["code"] for x in o.get("now", []) if x["code"] in disposed)
    if clash:
        problems.append(f"{m}: {clash} were announced for disposal on {o.get('date')} but are still listed")
    for kind, files in (("px", "px2"), ("pe", "pe")):
        if (o.get("gaps") or {}).get(kind):
            problems.append(f"{m}: no {kind} data for {o['gaps'][kind]} -> check data/raw/{files}_{m}/ and the fetch log")
    if (o.get("gaps") or {}).get("period"):
        problems.append(f"{m}: disposal period text not understood on {o['gaps']['period']} -> check PERIOD in engine.py")
    off = d.get("official", {}).get(m, {})
    if not off.get("fresh"):
        print(f"warning: {m}: official list is not for {o.get('date')} (date {off.get('officialDate')}), not compared")
    if off.get("fresh") and not off.get("same"):
        problems.append(f"{m}: 1-more list {off.get('mine')} != official {off.get('official')}")

# freshness: only checked late in the evening on a trading day
now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
today = now.strftime("%Y%m%d")
trading = now.weekday() < 5 and today not in engine.HOL
if trading and now.hour * 60 + now.minute >= 21 * 60 + 30:
    for m in ("twse", "tpex"):
        if d.get(m, {}).get("date") != today:
            problems.append(f"{m}: data is still {d.get(m, {}).get('date')}, today is {today} -> see fetch summary")
# last trading day before today: from the index history (knows typhoon closures), else the holiday list
cal = sorted(engine.any_date(r[0]) for f in glob.glob(os.path.join(ROOT, "data", "raw", "cal", "*.json"))
             for r in engine.load(f, []))
prev = max((x for x in cal if x < today), default=None)
if not prev:
    p = now.date() - dt.timedelta(days=1)
    while p.weekday() > 4 or p.strftime("%Y%m%d") in engine.HOL:
        p -= dt.timedelta(days=1)
    prev = p.strftime("%Y%m%d")
for m in ("twse", "tpex"):
    if (d.get(m, {}).get("date") or "") < prev:
        problems.append(f"{m}: data is from {d.get(m, {}).get('date')}, older than the last trading day {prev}")

# the page version in data.json must match the page, or every visitor would reload in a loop
with open(os.path.join(ROOT, "docs", "index.html"), encoding="utf-8") as f:
    ui = (re.search(r"const UI='([0-9a-f]*)'", f.read()) or [None, None])[1]
if d.get("ui") != ui:
    problems.append(f"page version {ui} != data.json ui {d.get('ui')} -> run scripts/engine.py again")

# fetch problems: a changed table is an error; a network failure is only a warning (next run retries)
st = engine.load(os.path.join(ROOT, "data", "raw", "fetch_status.json"), {}) or {}
try:
    age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(st["time"])
    if age > dt.timedelta(hours=3):
        print(f"warning: fetch_status.json is {age} old -> fetch may not have run; see the fetch step log")
except (KeyError, ValueError, TypeError):
    print("warning: fetch_status.json missing or unreadable")
for k, v in (st.get("bad") or {}).items():
    if v.startswith("schema"):
        problems.append(f"fetch {k}: {v} -> update SCHEMA and column numbers in scripts/fetch.py")
    else:
        print(f"warning: fetch {k}: {v}")

if problems:
    print("SELFTEST FAILED")
    for p in problems:
        print(" -", p)
    sys.exit(1)
print("selftest ok:", d["twse"]["date"], d["tpex"]["date"])
