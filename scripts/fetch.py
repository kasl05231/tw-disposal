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


def safe(fn):
    """Run one download job; a failure is logged and skipped so other data still saves."""
    try:
        fn()
    except OutOfTime as e:
        print("out of time at", e, flush=True)
    except Exception as e:
        print("skip:", e, flush=True)


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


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
        ]
        for name, url, method in jobs:
            path = os.path.join(RAW, name, key + ".json")
            if os.path.exists(path) and m not in recent:
                continue
            print("fetch", name, key, flush=True)
            j = get_json(url, method)
            rows = j.get("data") if "data" in j else (j.get("tables") or [{}])[0].get("data")
            save(path, rows or [])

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
    safe(lambda: keep_rows(os.path.join(RAW, "twse_punish", "today.json"),
                           get_json("https://www.twse.com.tw/rwd/zh/announcement/punish?response=json").get("data") or []))
    safe(lambda: keep_rows(os.path.join(RAW, "tpex_punish", "today.json"),
                           ((get_json("https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?response=json", "POST").get("tables") or [{}])[0].get("data")) or []))

    # 2) small daily files first: holidays, official lists, issued shares
    safe(lambda: holidays(today))
    safe(official)
    safe(shares)

    # 5) daily data per day, newest first so recent days are ready even if backfill stops
    #    px2: [open, close, volume (shares), issued shares (tpex only)]   pe: [PE, PB]
    for d in sorted(days, reverse=True):
        if time.time() - T0 > MAX_SECONDS:
            print("time budget used, continue next run", flush=True)
            break
        try:
            one_day(d)
        except OutOfTime:
            break
        except Exception as e:
            print("skip day", d, e, flush=True)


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
    ref_*: reference price = close - change. It differs from the day-before close
    after ex-dividend / ex-rights / capital changes; the exchange measures moves from it."""
    if True:
        ds = f"{d[:4]}/{d[4:6]}/{d[6:]}"
        p, pr = os.path.join(RAW, "px2_twse", d + ".json"), os.path.join(RAW, "ref_twse", d + ".json")
        if not os.path.exists(p) or not os.path.exists(pr):
            print("px twse", d, flush=True)
            j = get_json(f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d}&type=ALLBUT0999&response=json")
            tb = next((t for t in j.get("tables", []) if t.get("fields") and t["fields"][0] == "證券代號"), None)
            rows = [r for r in (tb["data"] if tb else []) if re.fullmatch(r"\d{4}", r[0])]
            if rows and not os.path.exists(p):
                save(p, {r[0]: [num(r[5]), num(r[8]), num(r[2]), None] for r in rows})
                save_names("twse", {r[0]: r[1].strip() for r in rows})
            if rows:  # r[9] holds the sign (html), r[10] the size of the change
                save(pr, {r[0]: round(num(r[8]) - num(r[10]) * (-1 if "-" in r[9] else 1), 4)
                          for r in rows if num(r[8]) and num(r[10]) is not None and "X" not in r[9]})
        p, pr = os.path.join(RAW, "px2_tpex", d + ".json"), os.path.join(RAW, "ref_tpex", d + ".json")
        if not os.path.exists(p) or not os.path.exists(pr):
            print("px tpex", d, flush=True)
            j = get_json(f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={ds}&response=json", "POST")
            rows = [r for r in ((j.get("tables") or [{}])[0].get("data")) or [] if re.fullmatch(r"\d{4}", r[0])]
            if rows and not os.path.exists(p):
                save(p, {r[0]: [num(r[4]), num(r[2]), num(r[8]), num(r[15])] for r in rows})
                save_names("tpex", {r[0]: r[1].strip() for r in rows})
            if rows:  # r[3] is the signed change, e.g. "+1.50"
                save(pr, {r[0]: round(num(r[2]) - num(r[3]), 4) for r in rows
                          if num(r[2]) and num(r[3]) is not None})
        p = os.path.join(RAW, "pe_twse", d + ".json")
        if not os.path.exists(p):
            print("pe twse", d, flush=True)
            j = get_json(f"https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date={d}&selectType=ALL&response=json")
            out = {r[0]: [num(r[5]), num(r[6])] for r in (j.get("data") or []) if re.fullmatch(r"\d{4}", r[0])}
            if out:
                save(p, out)
        p = os.path.join(RAW, "pe_tpex", d + ".json")
        if not os.path.exists(p):
            print("pe tpex", d, flush=True)
            j = get_json(f"https://www.tpex.org.tw/www/zh-tw/afterTrading/peQryDate?date={ds}&response=json", "POST")
            rows = ((j.get("tables") or [{}])[0].get("data")) or []
            out = {r[0]: [num(r[2]), num(r[6])] for r in rows if re.fullmatch(r"\d{4}", r[0])}
            if out:
                save(p, out)


if __name__ == "__main__":
    sys.exit(main())
