"""Download raw data from TWSE and TPEx into data/raw (cached, incremental).
Note: GitHub may start scheduled runs late; a push to scripts/ also starts a run."""
import json, os, re, sys, time, datetime as dt
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data", "raw")
START = dt.date(2026, 3, 1)          # first month to keep
SLEEP = 2.5                          # be polite: TWSE blocks fast callers
MAX_SECONDS = 35 * 60                # stop backfilling after this, next run continues
T0 = time.time()

S = requests.Session()
S.headers.update({"User-Agent": "Mozilla/5.0 (tw-disposal daily updater)"})


class OutOfTime(Exception):
    pass


class SchemaError(Exception):
    """The exchange changed a table's columns: stop, don't save wrong numbers."""


# Columns we read, by position. If the exchange moves a column, fetch stops with a clear message.
SCHEMA = {
    "cal": {0: "日期", 4: "發行量加權股價指數"},
    "twse_notice": {1: "證券代號", 2: "證券名稱", 4: "注意交易資訊", 5: "日期"},
    "twse_punish": {1: "公布日期", 2: "證券代號", 3: "證券名稱", 5: "處置條件", 6: "處置起迄時間", 7: "處置措施"},
    "tpex_notice": {1: "證券代號", 2: "證券名稱", 4: "注意交易資訊", 5: "公告日期"},
    "tpex_punish": {1: "公布日期", 2: "證券代號", 3: "證券名稱", 5: "處置起訖時間", 6: "處置原因", 7: "處置措施"},
    "twse_exr": {0: "資料日期", 1: "股票代號", 10: "減除股利參考價"},
    "twse_cut": {0: "恢復買賣日期", 1: "股票代號", 4: "恢復買賣參考價"},
    "tpex_exr": {0: "除權息日期", 1: "代號", 4: "除權息參考價"},
    "tpex_cut": {0: "恢復買賣日期", 1: "股票代號", 4: "減資恢復買賣開始日參考價格"},
    "px_twse": {0: "證券代號", 1: "證券名稱", 2: "成交股數", 5: "開盤價", 8: "收盤價"},
    "px_tpex": {0: "代號", 1: "名稱", 2: "收盤", 4: "開盤", 8: "成交股數", 15: "發行股數"},
    "pe_twse": {0: "證券代號", 5: "本益比", 6: "股價淨值比"},
    "pe_tpex": {0: "股票代號", 2: "本益比", 6: "股價淨值比"},
    "margin_twse": {0: "代號", 6: "今日餘額", 7: "限額", 12: "今日餘額", 13: "限額"},
    "margin_tpex": {0: "代號", 6: "資餘額", 9: "資限額", 14: "券餘額", 17: "券限額"},
}
STATUS = {}  # source -> "ok" / "fail: ..." / "schema: ..." (saved to data/raw/fetch_status.json)


def table(j, name):
    """Rows of a TWSE ({fields, data}) or TPEx ({tables: [{fields, data}]}) reply, columns checked."""
    t = j if "fields" in j or "data" in j else (j.get("tables") or [{}])[0]
    fields, rows = t.get("fields") or [], t.get("data") or []
    if rows:
        bad = {i: (fields[i] if i < len(fields) else None) for i, want in SCHEMA[name].items()
               if i >= len(fields) or want not in fields[i]}
        if bad:
            raise SchemaError(f"{name}: columns changed, expected {SCHEMA[name]}, got {fields}")
    return rows


def job(name, fn):
    """Run one download; record the result so a failure is never silent."""
    try:
        fn()
        STATUS.setdefault(name, "ok")
    except OutOfTime as e:
        STATUS[name] = f"fail: out of time at {e}"
    except SchemaError as e:
        STATUS[name] = f"schema: {e}"
    except Exception as e:
        STATUS[name] = f"fail: {type(e).__name__}: {e}"
    if STATUS[name] != "ok":
        print(f"!! {name}: {STATUS[name]}", flush=True)


def get_json(url, method="GET", tries=4):
    for i in range(tries):
        if time.time() - T0 > MAX_SECONDS + 300:
            raise OutOfTime(url)
        try:
            r = S.request(method, url, timeout=(10, 30))
            r.raise_for_status()
            time.sleep(SLEEP)
            return r.json()
        except Exception as e:  # network error or blocked
            print(f"  retry {i+1}: {url} -> {e}", flush=True)
            time.sleep(10 * (i + 1))
    raise RuntimeError(f"failed: {url}")


def save(path, obj):
    """Write via a temp file so a killed run never leaves half a JSON file behind."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def save_rows(path, rows, name):
    """Save a month of rows, but never let an empty or half-size reply wipe rows we already have
    (a glitchy reply). A few rows fewer is allowed: the exchange can correct a list."""
    old = load(path, [])
    if len(rows) < len(old) / 2:
        print(f"!! {name}: got {len(rows)} rows, saved file has {len(old)}; keeping saved file", flush=True)
        STATUS[name] = f"fail: reply much shorter than saved file ({len(rows)} < {len(old)})"
        return
    if len(rows) < len(old):
        print(f"note: {name}: {len(old)} -> {len(rows)} rows (exchange removed some)", flush=True)
    save(path, rows)


def load(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def months(today):
    m = dt.date(START.year, START.month, 1)
    while m <= today:
        yield m
        m = dt.date(m.year + (m.month == 12), m.month % 12 + 1, 1)


def month_end(m):
    nxt = dt.date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    return nxt - dt.timedelta(days=1)


def num(s):
    try:
        return float(str(s).replace(",", ""))
    except ValueError:
        return None


def main():
    """Status is saved even if this run crashes, so selftest never reads an old "all ok"."""
    try:
        run()
    except BaseException as e:
        STATUS["fetch"] = f"fail: crashed: {type(e).__name__}: {e}"
        raise
    finally:
        done()


def run():
    today = dt.date.today()
    all_months = list(months(today))
    recent = set(all_months[-2:])   # always refresh last 2 months

    # 1) trading calendar + notices + disposals, by month
    for m in all_months:
        key = m.strftime("%Y%m")
        e = min(month_end(m), today)
        s1, e1 = m.strftime("%Y%m%d"), e.strftime("%Y%m%d")
        s2, e2 = m.strftime("%Y/%m/%d"), e.strftime("%Y/%m/%d")
        jobs = [
            ("cal", f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={s1}&response=json", "GET"),
            ("twse_notice", f"https://www.twse.com.tw/rwd/zh/announcement/notice?startDate={s1}&endDate={e1}&response=json", "GET"),
            ("twse_punish", f"https://www.twse.com.tw/rwd/zh/announcement/punish?startDate={s1}&endDate={e1}&response=json", "GET"),
            ("tpex_notice", f"https://www.tpex.org.tw/www/zh-tw/bulletin/attention?startDate={s2}&endDate={e2}&response=json", "POST"),
            ("tpex_punish", f"https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?startDate={s2}&endDate={e2}&response=json", "POST"),
            # ex-dividend / ex-rights and capital-reduction reference prices: the exchange
            # measures price moves from these, not from the day-before close
            ("twse_exr", f"https://www.twse.com.tw/rwd/zh/exRight/TWT49U?startDate={s1}&endDate={e1}&response=json", "GET"),
            ("twse_cut", f"https://www.twse.com.tw/rwd/zh/reducation/TWTAUU?startDate={s1}&endDate={e1}&response=json", "GET"),
            ("tpex_exr", f"https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ?startDate={s2}&endDate={e2}&response=json", "POST"),
            ("tpex_cut", f"https://www.tpex.org.tw/www/zh-tw/bulletin/revivt?startDate={s2}&endDate={e2}&response=json", "POST"),
        ]
        for name, url, method in jobs:
            path = os.path.join(RAW, name, key + ".json")
            if os.path.exists(path) and m not in recent:
                continue
            print("fetch", name, key, flush=True)
            job(name, lambda: save_rows(path, table(get_json(url, method), name), name))

    # trading days from calendar
    days = []
    for m in all_months:
        for r in load(os.path.join(RAW, "cal", m.strftime("%Y%m") + ".json"), []):
            y, mm, dd = r[0].split("/")
            days.append(f"{int(y)+1911}{mm}{dd}")
    days = sorted(set(days))
    print("trading days:", len(days), days[-1] if days else None, flush=True)

    # today's disposal lists: a disposal announced today only shows up in the
    # date-range query once its period starts, so also keep the plain list.
    # Merge, never overwrite: after midnight the plain list drops yesterday's new ones.
    job("twse_punish_today", lambda: keep_rows(os.path.join(RAW, "twse_punish", "today.json"), table(
        get_json("https://www.twse.com.tw/rwd/zh/announcement/punish?response=json"), "twse_punish")))
    job("tpex_punish_today", lambda: keep_rows(os.path.join(RAW, "tpex_punish", "today.json"), table(
        get_json("https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?response=json", "POST"), "tpex_punish")))

    # 2) small daily files first: holidays, official lists, issued shares
    job("holidays", lambda: holidays(today))
    job("official", official)
    job("shares", shares)

    # 5) daily data per day, newest first so recent days are ready even if backfill stops
    #    px2: [open, close, volume (shares), issued shares (tpex only)]   pe: [PE, PB]
    for d in sorted(days, reverse=True):
        if time.time() - T0 > MAX_SECONDS:
            print("time budget used, continue next run", flush=True)
            break
        job(f"day {d}", lambda: one_day(d))
        if STATUS[f"day {d}"].startswith("fail: out of time"):
            break


def done():
    """Print one summary line per problem and save the status file selftest reads."""
    bad = {k: v for k, v in STATUS.items() if v != "ok"}
    print(f"fetch summary: {len(STATUS) - len(bad)} ok, {len(bad)} failed")
    for k, v in bad.items():
        print(f"   {k}: {v}")
    save(os.path.join(RAW, "fetch_status.json"),
         {"time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "bad": bad})


def keep_rows(path, rows):
    """Add new disposal rows to the file; a row is the same if code and date match."""
    old = load(path, [])
    seen = {(str(r[2]), str(r[1])) for r in old}
    save(path, old + [r for r in rows if (str(r[2]), str(r[1])) not in seen])


def save_names(mkt, names):
    """Keep a code -> name list (newest names win)."""
    p = os.path.join(RAW, f"names_{mkt}.json")
    old = load(p, {})
    old.update(names)
    save(p, old)


def holidays(today):
    hol = []
    for y in (today.year, today.year + 1):
        j = get_json(f"https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date={y}0101&response=json")
        for r in j.get("data") or []:
            if "開始交易" in r[1] or "開始交易" in r[2]:
                continue  # these rows are trading days
            hol.append(r[0].replace("-", ""))
    if hol:
        save(os.path.join(RAW, "holidays.json"), sorted(set(hol)))


def official():
    """Official "may reach disposal" lists (today only, for cross-check)."""
    j = get_json("https://www.twse.com.tw/rwd/zh/announcement/notetrans?response=json")
    t = get_json("https://www.tpex.org.tw/www/zh-tw/bulletin/warning?response=json", "POST")
    save(os.path.join(RAW, "official_candidates.json"), {
        "twse_title": j.get("title"), "twse": [r[1:4] for r in j.get("data") or []],
        "tpex_title": (t.get("tables") or [{}])[0].get("title"),
        "tpex": [r[1:4] for r in ((t.get("tables") or [{}])[0].get("data") or [])],
    })


def shares():
    """Company basics, refreshed once a week: TWSE issued shares, and the
    industry code of each stock (clause 6 compares PB with its industry)."""
    p, pi, pp = (os.path.join(RAW, f) for f in ("twse_shares.json", "industry.json", "private.json"))
    if os.path.exists(pp) and time.time() - os.path.getmtime(pp) < 6 * 86400:
        return
    rows = get_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L")
    key = next(k for k in rows[0] if "已發行普通股數" in k)
    save(p, {r["公司代號"]: num(r[key]) for r in rows if r.get("公司代號")})
    ind = {"twse": {r["公司代號"]: r["產業別"] for r in rows if r.get("公司代號")}}
    # private placement shares can't trade; turnover is counted without them
    priv = {"twse": {r["公司代號"]: num(r["私募股數"]) for r in rows if r.get("公司代號") and num(r.get("私募股數"))}}
    rows = get_json("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O")
    ind["tpex"] = {r["SecuritiesCompanyCode"]: r["SecuritiesIndustryCode"] for r in rows if r.get("SecuritiesCompanyCode")}
    priv["tpex"] = {r["SecuritiesCompanyCode"]: num(r["PrivateStock.shares"]) for r in rows
                    if r.get("SecuritiesCompanyCode") and num(r.get("PrivateStock.shares"))}
    save(pi, ind)
    save(pp, priv)


def one_day(d):
    """Prices, volume and PE/PB of one trading day (skips files already saved).
    An empty reply (data not out yet) saves nothing, so the next run tries again."""
    ds = f"{d[:4]}/{d[4:6]}/{d[6:]}"
    stock = lambda rows: [r for r in rows if re.fullmatch(r"\d{4}", r[0])]
    for mkt, url, method, cols in (
            ("twse", f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d}&type=ALLBUT0999&response=json", "GET", (5, 8, 2, None)),
            ("tpex", f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={ds}&response=json", "POST", (4, 2, 8, 15))):
        p = os.path.join(RAW, f"px2_{mkt}", d + ".json")
        if not os.path.exists(p):
            print("px", mkt, d, flush=True)
            j = get_json(url, method)
            if mkt == "twse":  # MI_INDEX has many tables; the stock table starts with 證券代號
                j = next((t for t in j.get("tables", []) if (t.get("fields") or [""])[0] == "證券代號"), {})
            rows = stock(table(j, f"px_{mkt}"))
            if rows:  # [open, close, volume (shares), issued shares (tpex only)]
                save(p, {r[0]: [num(r[c]) if c is not None else None for c in cols] for r in rows})
                save_names(mkt, {r[0]: r[1].strip() for r in rows})
    for mkt, url, method, cols in (
            ("twse", f"https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date={d}&selectType=ALL&response=json", "GET", (5, 6)),
            ("tpex", f"https://www.tpex.org.tw/www/zh-tw/afterTrading/peQryDate?date={ds}&response=json", "POST", (2, 6))):
        p = os.path.join(RAW, f"pe_{mkt}", d + ".json")
        if not os.path.exists(p):
            print("pe", mkt, d, flush=True)
            rows = stock(table(get_json(url, method), f"pe_{mkt}"))
            if rows:  # [PE, PB]
                save(p, {r[0]: [num(r[cols[0]]), num(r[cols[1]])] for r in rows})
    # margin / short balances and limits, for clause 7: [margin, margin limit, short, short limit] (lots)
    for mkt, url, method, cols in (
            ("twse", f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={d}&selectType=ALL&response=json", "GET", (6, 7, 12, 13)),
            ("tpex", f"https://www.tpex.org.tw/www/zh-tw/margin/balance?date={ds}&response=json", "POST", (6, 9, 14, 17))):
        p = os.path.join(RAW, f"margin_{mkt}", d + ".json")
        if not os.path.exists(p):
            print("margin", mkt, d, flush=True)
            j = get_json(url, method)
            if mkt == "twse":  # the per-stock table is the one that starts with 代號
                j = next((t for t in j.get("tables", []) if (t.get("fields") or [""])[0] == "代號"), {})
            rows = stock(table(j, f"margin_{mkt}"))
            if rows:
                save(p, {r[0]: [num(r[c]) for c in cols] for r in rows})


if __name__ == "__main__":
    sys.exit(main())
