"""Disposal (處置股) engine: replay official rules, reverse-calc trigger prices, backtest, write docs/data.json."""
import json, os, re, math, glob, statistics as st, datetime as dt

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data", "raw")
NEW_RULE = "20260810"  # TWSE/TPEx shortened disposal period from this day
CFG = {"twse": {"hi": 32, "mid": 25, "diff": 50}, "tpex": {"hi": 30, "mid": 23, "diff": 40}}
CN = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
      "十一": 11, "十二": 12, "十三": 13, "十四": 14}


def load(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def roc(s):
    # new announcements are marked like "*115/12/04"
    y, m, d = re.split(r"[./]", re.sub(r"^[^0-9]+", "", s.strip()))[:3]
    return f"{int(y)+1911}{int(m):02d}{int(d):02d}"


def kuan(text):
    return [CN[k] for k in re.findall(r"第([一二三四五六七八九十]+)款", text) if k in CN]


def split_reasons(text):
    """Split official notice text into [(clause no, reason)] pieces."""
    t = re.sub(r"<[^>]+>", "", text)
    out = []
    for m in re.finditer(r"(.+?)[﹝(（]第([一二三四五六七八九十]+)款[﹞)）]", t):
        r = re.sub(r"^[。，、\s且]+", "", m[1]).strip()
        out.append([CN.get(m[2], 0), r])
    return out


def clean_name(s):
    return re.sub(r"\(.*$", "", s).strip()


# ---------- load raw ----------
def load_market(mkt):
    notices, punish, names = [], {}, {}
    for f in sorted(glob.glob(os.path.join(RAW, f"{mkt}_notice", "*.json"))):
        for r in load(f, []):
            code = str(r[1])
            if not re.fullmatch(r"\d{4}", code):
                continue
            notices.append((code, roc(r[5]), kuan(r[4]), r[4]))
            names[code] = clean_name(r[2])
    for f in sorted(glob.glob(os.path.join(RAW, f"{mkt}_punish", "*.json"))):
        for r in load(f, []):
            if mkt == "twse":
                code, pub, reason, measure, period, name = str(r[2]), roc(r[1]), r[5], r[7], r[6], r[3]
            else:
                code, pub, reason, measure, period, name = str(r[2]), roc(r[1]), r[6], r[7], r[5], r[3]
            if not re.fullmatch(r"\d{4}", code):
                continue
            punish[(code, pub)] = (code, pub, reason, measure, period)
            names.setdefault(code, clean_name(name))
    # prices: new files have [open, close, volume, shares]; old ones only [open, close]
    px = {}
    for sub in (f"px_{mkt}", f"px2_{mkt}"):
        for f in glob.glob(os.path.join(RAW, sub, "*.json")):
            px[os.path.basename(f)[:8]] = load(f)
    return notices, list(punish.values()), names, px


# ---------- rule engine ----------
class Stock:
    __slots__ = ("k1", "k18", "k13", "pub")

    def __init__(self):
        self.k1, self.k18, self.k13, self.pub = set(), set(), set(), []


def build(notices, punish, D):
    idx = {d: i for i, d in enumerate(D)}
    S = {}
    for code, d, ks, *_ in notices:
        if d not in idx:
            continue
        s = S.setdefault(code, Stock())
        i = idx[d]
        if 1 in ks:
            s.k1.add(i)
        if any(1 <= k <= 8 for k in ks):
            s.k18.add(i)
        if 13 in ks:
            s.k13.add(i)
    for code, pub, *_ in punish:
        if pub in idx:
            S.setdefault(code, Stock()).pub.append(idx[pub])
    for s in S.values():
        s.pub = sorted(set(s.pub))
    return S


def trig(s, t, upto=None, extra=()):
    """Return rule name if disposal is announced on day t. Counts restart the day after the last disposal announcement.
    upto: only use real data on/before this day (no look-ahead). extra: hypothetical 第一款 days."""
    lim = t if upto is None else upto
    last = max([p for p in s.pub if p < t and p <= lim], default=-1)
    h1 = lambda i: i > last and ((i in s.k1 and i <= lim) or i in extra)
    h18 = lambda i: i > last and ((i in s.k18 and i <= lim) or i in extra)
    if h1(t) and h1(t - 1) and h1(t - 2):
        return "連續3日第1款"
    if all(h18(t - j) for j in range(5)):
        return "連續5日"
    if h18(t) and sum(h18(t - j) for j in range(10)) >= 6:
        return "10日內6次"
    if h18(t) and sum(h18(t - j) for j in range(30)) >= 12:
        return "30日內12次"
    return None


def need(s, t, most=2):
    """As of close of day t: 0 = disposed today, 1/2/3 = more 第一款 days needed, 9 = far."""
    if t in s.pub:
        return 0, None
    for n in range(1, most + 1):
        r = trig(s, t + n, upto=t, extra=set(range(t + 1, t + n + 1)))
        if r:
            return n, r
    return 9, None


# ---------- 第一款 trigger price ----------
def tr2(x):
    return math.trunc(x * 100 + (1e-7 if x >= 0 else -1e-7)) / 100


def tick(p):
    return 0.01 if p < 10 else 0.05 if p < 50 else 0.1 if p < 100 else 0.5 if p < 500 else 1 if p < 1000 else 5


def rt(p, up):
    k = tick(p)
    return round((math.floor(p / k + 1e-9) if up else math.ceil(p / k - 1e-9)) * k, 2)


def close(px, D, i, c):
    if i < 0 or i >= len(D):
        return None
    v = px.get(D[i], {}).get(c)
    return v[1] if v and v[1] else None


def k1_hit(P, s5, c0, base, cfg, mk):
    if P < 5:  # 收盤價未滿5元不適用
        return False
    S = s5 + tr2((P / c0 - 1) * 100)
    a = abs(S)
    return (a > cfg["hi"] or (a > cfg["mid"] and abs(P - base) >= cfg["diff"])) and abs(S - mk) >= 20


def s5_of(px, D, t, c):
    s5 = 0.0
    for k in range(5):
        a, b = close(px, D, t - k, c), close(px, D, t - k - 1, c)
        if not a or not b:
            return None
        s5 += tr2((a / b - 1) * 100)
    return s5


def k1_trigger(px, D, t, c, cfg, mk):
    s5 = s5_of(px, D, t, c)
    if s5 is None:
        return None
    c0, base = close(px, D, t, c), close(px, D, t - 4, c)
    lu, ld = rt(c0 * 1.1, True), rt(c0 * 0.9, False)
    up = dn = None
    if k1_hit(c0, s5, c0, base, cfg, mk):
        p = c0
        while p > ld:
            q = round(p - tick(p - 1e-9), 2)
            if not k1_hit(q, s5, c0, base, cfg, mk):
                break
            p = q
        up = p
    else:
        p = c0
        while p < lu:
            p = round(p + tick(p), 2)
            if k1_hit(p, s5, c0, base, cfg, mk):
                up = p
                break
    p = c0
    while p > ld:
        p = round(p - tick(p - 1e-9), 2)
        if k1_hit(p, s5, c0, base, cfg, mk) and not (up is not None and p >= up):
            dn = p
            break
    req = min(99 if up is None else max((up / c0 - 1) * 100, 0), 99 if dn is None else max((1 - dn / c0) * 100, 0))
    return {"close": c0, "s5": round(s5, 2), "up": up, "dn": dn, "req": round(req, 2), "lu": lu, "ld": ld}


def market_avg(px, D):
    """Average 6-day cumulative % of all stocks, per day (used for the 差幅≥20% condition)."""
    mk = {}
    for i in range(6, len(D)):
        tot = n = 0
        for c, v in px.get(D[i], {}).items():
            sm = 0.0
            ok = True
            for k in range(6):
                a, b = close(px, D, i - k, c), close(px, D, i - k - 1, c)
                if not a or not b:
                    ok = False
                    break
                sm += (a / b - 1) * 100
            if ok:
                tot += sm
                n += 1
        mk[D[i]] = tot / n if n else 0.0
    return mk


def bucket(q):
    return "flat" if q <= 0 else "le3" if q <= 3 else "3to6" if q <= 6 else "6to10" if q <= 9.9 else "none"


# ---------- stats ----------
def med(a):
    a = [x for x in a if x is not None]
    return round(st.median(a) * 100, 2) if a else None


def win(a):
    a = [x for x in a if x is not None]
    return round(sum(x > 0 for x in a) / len(a) * 100, 1) if a else None


def mwu_p(a, b):
    """Two-sided Mann-Whitney U p-value (normal approximation)."""
    if len(a) < 5 or len(b) < 5:
        return None
    allv = sorted([(v, 0) for v in a] + [(v, 1) for v in b])
    ranks, i = [0.0] * len(allv), 0
    while i < len(allv):
        j = i
        while j < len(allv) and allv[j][0] == allv[i][0]:
            j += 1
        for k in range(i, j):
            ranks[k] = (i + j + 1) / 2
        i = j
    ra = sum(r for r, (v, g) in zip(ranks, allv) if g == 0)
    n1, n2 = len(a), len(b)
    U = ra - n1 * (n1 + 1) / 2
    z = (U - n1 * n2 / 2) / math.sqrt(n1 * n2 * (n1 + n2 + 1) / 12)
    return round(math.erfc(abs(z) / math.sqrt(2)), 4)


def events(punish, D, px):
    idx = {d: i for i, d in enumerate(D)}
    mret = {}
    for i in range(1, len(D)):
        rs = [v[1] / px[D[i - 1]][c][1] - 1 for c, v in px.get(D[i], {}).items()
              if v[1] and px.get(D[i - 1], {}).get(c) and px[D[i - 1]][c][1]]
        mret[D[i]] = sum(rs) / len(rs) if rs else 0
    ev = []
    for code, pub, reason, measure, period in punish:
        t0 = idx.get(pub)
        if t0 is None or t0 < 6:
            continue
        m = re.search(r"(\d+)/(\d+)/(\d+)\D+(\d+)/(\d+)/(\d+)\s*$", period or "")
        te = None
        if m:
            end = f"{int(m[4])+1911}{int(m[5]):02d}{int(m[6]):02d}"
            if end <= D[-1]:
                te = max(i for i, d in enumerate(D) if d <= end)
        C = lambda k: close(px, D, k, code)
        o1 = px.get(D[t0 + 1], {}).get(code, [None])[0] if t0 + 1 < len(D) else None
        c0 = C(t0)
        r = lambda a, b: (a / b - 1) if a and b else None
        d1 = r(C(t0 + 1), c0)
        ev.append({"pub": pub, "first": "第一次" in measure, "new": pub >= NEW_RULE,
                   "pre5": r(c0, C(t0 - 5)), "o1": r(o1, c0), "d1": d1, "d3": r(C(t0 + 3), c0),
                   "end": r(C(te), c0) if te else None, "a5": r(C(te + 5), c0) if te else None,
                   "a10": r(C(te + 10), c0) if te else None,
                   "x1": d1 - mret[D[t0 + 1]] if d1 is not None else None})
    return ev


def summarize(ev):
    keys = ["pre5", "o1", "d1", "d3", "end", "a5", "a10"]
    groups = {"all": lambda e: True, "first": lambda e: e["first"], "again": lambda e: not e["first"],
              "old": lambda e: not e["new"], "new": lambda e: e["new"]}
    out = {}
    for g, f in groups.items():
        sub = [e for e in ev if f(e)]
        out[g] = {"n": len(sub), **{k: [med([e[k] for e in sub]), win([e[k] for e in sub])] for k in keys}}
    o = [e["x1"] for e in ev if not e["new"] and e["x1"] is not None]
    n = [e["x1"] for e in ev if e["new"] and e["x1"] is not None]
    out["excess_d1"] = {"old": med(o), "new": med(n), "p": mwu_p(o, n), "nOld": len(o), "nNew": len(n)}
    return out


# ---------- trading calendar ----------
HOL = set(load(os.path.join(RAW, "holidays.json"), []))


def next_trading(d):
    t = dt.datetime.strptime(d, "%Y%m%d")
    while True:
        t += dt.timedelta(days=1)
        if t.weekday() < 5 and t.strftime("%Y%m%d") not in HOL:
            return t.strftime("%Y%m%d")


def trading_days_between(a, b):
    """Count trading days from a to b, both included."""
    n, d = 0, a
    while d <= b:
        n += 1
        d = next_trading(d)
    return n


# ---------- main per market ----------
def run_market(mkt):
    notices, punish, names, px = load_market(mkt)
    # only use days whose attention notices are out (prices come out hours earlier)
    last_notice = max(roc(r[5]) for f in glob.glob(os.path.join(RAW, f"{mkt}_notice", "*.json")) for r in load(f, []))
    D = sorted(d for d in px if px[d] and d <= last_notice)
    cfg = CFG[mkt]
    S = build(notices, punish, D)
    mk = market_avg(px, D)
    T = len(D) - 1

    # A) replay: rules vs actual disposals
    tp = fp = fn = 0
    for s in S.values():
        for t in range(30, len(D)):
            pr, act = trig(s, t) is not None, t in s.pub
            tp += pr and act
            fp += pr and not act
            fn += act and not pr

    k6days = {(c, d) for c, d, ks, *_ in notices if 6 in ks}
    # B) forecast backtest (no look-ahead)
    bt, by_rule = {}, {}
    n1 = h1 = n2 = h2 = rec = tot = 0
    for c, s in S.items():
        for t in range(30, T):
            n, rule = need(s, t)
            hit = (t + 1) in s.pub
            if n == 1:
                n1 += 1
                h1 += hit
                k = k1_trigger(px, D, t, c, cfg, mk.get(D[t], 0))
                key = ("A_" + (bucket(k["req"]) if k else "na")) if rule == "連續3日第1款" else \
                      ("B_6y" if (c, D[t]) in k6days else "B_no6")
                # store as [hits, total]
                bt.setdefault(key, [0, 0])
                bt[key][0] += hit
                bt[key][1] += 1
                by_rule.setdefault(rule, [0, 0])
                by_rule[rule][0] += hit
                by_rule[rule][1] += 1
            if n == 2 and t + 2 <= T:
                n2 += 1
                h2 += (t + 2) in s.pub
            if hit:
                tot += 1
                rec += n == 1

    # C) trigger price accuracy: condition at actual next close vs actual 第一款
    k1set = {(c, d) for c, d, ks, *_ in notices if 1 in ks}
    ttp = tfp = tfn = 0
    for t in range(6, T):
        d1 = D[t + 1]
        for c, v in px[d1].items():
            p = v[1]
            s5 = s5_of(px, D, t, c)
            if not p or s5 is None:
                continue
            pred = k1_hit(p, s5, close(px, D, t, c), close(px, D, t - 4, c), cfg, mk.get(D[t], 0))
            act = (c, d1) in k1set
            ttp += pred and act
            tfp += pred and not act
            tfn += act and not pred

    # D) today's lists
    kt, why = {}, {}  # 款 numbers and official reason text on the last day
    for code, d, ks, text in notices:
        if d == D[T]:
            kt.setdefault(code, set()).update(ks)
            why.setdefault(code, []).extend(split_reasons(text))
    now = []
    for c, s in S.items():
        n, rule = need(s, T)
        if n not in (1, 2):
            continue
        last = max([p for p in s.pub if p <= T], default=-1)
        run = 0
        i = T
        while i > last and i in s.k1:
            run += 1
            i -= 1
        c10 = sum(1 for j in range(10) if T - j > last and (T - j) in s.k18)
        # day-trade notice (第十三款) inside the counted window -> 7-day disposal
        w = {"連續3日第1款": 3, "連續5日": 5, "10日內6次": 10, "30日內12次": 30}[rule]
        d7 = any(i in s.k13 for i in range(max(last + 1, T + n - w + 1), T + 1))
        k = k1_trigger(px, D, T, c, cfg, mk.get(D[T], 0))
        now.append({"code": c, "name": names.get(c, ""), "n": n, "rule": rule, "run": run, "c10": c10, "d7": d7, "kt": sorted(kt.get(c, [])), "why": why.get(c, []),
                    **({"close": k["close"], "up": k["up"], "dn": k["dn"], "req": k["req"], "lu": k["lu"], "ld": k["ld"],
                        "lt5": k["close"] < 5} if k else {"close": close(px, D, T, c)})})

    # G) status of every stock for the watch list: [name, n, c10, run, kt, k1 up price]
    allnames = load(os.path.join(RAW, f"names_{mkt}.json"), {})
    watch = {}
    for c in set(px[D[T]]) | set(S):
        s = S.get(c)
        if s is None:
            watch[c] = [allnames.get(c) or names.get(c, ""), 3, 0, 0, [], None]
            continue
        n, _ = need(s, T, most=3)
        last = max([p for p in s.pub if p <= T], default=-1)
        run = 0
        i = T
        while i > last and i in s.k1:
            run += 1
            i -= 1
        c10 = sum(1 for j in range(10) if T - j > last and (T - j) in s.k18)
        k = k1_trigger(px, D, T, c, cfg, mk.get(D[T], 0)) if n <= 3 else None
        watch[c] = [allnames.get(c) or names.get(c, ""), n, c10, run, sorted(kt.get(c, [])), k["up"] if k else None]

    # E) currently in disposal
    cur = []
    nxt = next_trading(D[T])
    for code, pub, reason, measure, period in punish:
        m = re.search(r"(\d+)/(\d+)/(\d+)\D+(\d+)/(\d+)/(\d+)\s*$", period or "")
        end = f"{int(m[4])+1911}{int(m[5]):02d}{int(m[6]):02d}" if m else ""
        if m and end >= nxt:
            cur.append({"code": code, "name": names.get(code, ""), "pub": pub, "reason": reason, "end": end,
                        "left": trading_days_between(nxt, end),
                        "measure": measure, "period": f"{int(m[2])}/{int(m[3])}～{int(m[5])}/{int(m[6])}"})
    cur.sort(key=lambda x: x["pub"], reverse=True)
    incur = {x["code"] for x in cur}
    for x in now:
        x["inDisp"] = x["code"] in incur

    # F) clauses 2/3/4: validate on history and get tomorrow's conditions
    import clauses
    pe = {os.path.basename(f)[:8]: load(f) for f in glob.glob(os.path.join(RAW, f"pe_{mkt}", "*.json"))}
    cx = clauses.Ctx(mkt, px, D, notices, punish, shares=load(os.path.join(RAW, f"{mkt}_shares.json"), {}), pe=pe)
    acts = {k: {(c, d) for c, d, ks, *_ in notices if k in ks} for k in (2, 3, 4, 6)}
    check = {}
    rep6 = [0, 0]  # hit clause 6 yesterday and base part ok today -> hit again?
    for k, chk in ((2, cx.k2), (3, cx.k3), (4, cx.k4), (6, cx.k6)):
        a = b = f = 0
        start = {2: 90, 3: 60, 4: 1, 6: 1}[k]
        for i in range(start, T + 1):
            for c, r in px[D[i]].items():
                if not r[1] or (k > 2 and (len(r) < 3 or not r[2])):
                    continue
                # skip days where the data needed for this clause is missing
                if k == 3 and cx.vol59(i, c) is None:
                    continue
                if k in (4, 6) and not (cx.sh(i, c) or cx.sh(i - 1, c)):
                    continue
                if k == 6 and D[i - 1] not in pe:
                    continue
                pr, ac = chk(i, c, r[1], r[2] if len(r) > 2 else None), (c, D[i]) in acts[k]
                a += pr and ac
                b += pr and not ac
                f += ac and not pr
                if k == 6 and pr and (c, D[i - 1]) in acts[6]:
                    rep6[1] += 1
                    rep6[0] += ac
        check[k] = [a, b, f]
    check["rep6"] = rep6
    for x in now:
        c, i = x["code"], T + 1
        x["k"] = {}
        up, dn = cx.price_range(i, c, cx.k2)
        x["k"]["2"] = {"up": up}
        for k, chk, nf in ((3, cx.k3, cx.need3), (4, cx.k4, cx.need4), (6, cx.k6, cx.need6)):
            V = nf(i, c)
            if V:
                up, dn = cx.price_range(i, c, chk, V)
                x["k"][str(k)] = {"up": up, "dn": dn, "lots": round(V / 1000)}
        x["k"]["6y"] = (c, D[T]) in acts[6]  # hit clause 6 today already

    return {"date": D[T], "days": len(D), "first": D[0], "replay": [tp, fp, fn], "clauseCheck": check,
            "bt": bt, "byRule": by_rule, "hit1": [h1, n1], "hit2": [h2, n2], "recall": [rec, tot],
            "trigger": [ttp, tfp, tfn], "now": now, "cur": cur, "stats": summarize(events(punish, D, px)),
            "btFrom": D[30] if len(D) > 30 else None, "watch": watch, "next": next_trading(D[T]), "mkt": round(mk.get(D[T], 0), 2)}


def forward_track(out):
    """Save today's 差1 list; score earlier saved forecasts against what actually happened."""
    fdir = os.path.join(ROOT, "data", "forecast")
    os.makedirs(fdir, exist_ok=True)
    date = out["twse"]["date"]
    today = {m: sorted(x["code"] for x in out[m]["now"] if x["n"] == 1) for m in ("twse", "tpex")}
    with open(os.path.join(fdir, date + ".json"), "w", encoding="utf-8") as f:
        json.dump(today, f, ensure_ascii=False)
    # actual disposals by announcement date
    actual = {}
    for m in ("twse", "tpex"):
        _, punish, _, _ = load_market(m)
        for code, pub, *_ in punish:
            actual.setdefault(pub, set()).add(code)
    days = sorted({os.path.basename(f)[:8] for sub in ("px_twse", "px2_twse") for f in glob.glob(os.path.join(RAW, sub, "*.json"))})
    rows = []
    for f in sorted(glob.glob(os.path.join(fdir, "*.json"))):
        d = os.path.basename(f)[:8]
        if d not in days or days.index(d) + 1 >= len(days):
            continue
        nd = days[days.index(d) + 1]
        fc = load(f)
        codes = fc["twse"] + fc["tpex"]
        hit = [c for c in codes if c in actual.get(nd, set())]
        missed = sorted(actual.get(nd, set()) - set(codes))
        rows.append({"date": d, "next": nd, "n": len(codes), "hit": len(hit), "missed": missed})
    return rows


def official_check(out):
    oc = load(os.path.join(RAW, "official_candidates.json"), {})
    res = {}
    for m in ("twse", "tpex"):
        title = oc.get(m + "_title") or ""
        mm = re.search(r"(\d+)年(\d+)月(\d+)日", title)
        odate = f"{int(mm[1])+1911}{int(mm[2]):02d}{int(mm[3]):02d}" if mm else None
        if not odate:
            # TPEx title has no date: use the latest date written in the rows
            ds = [f"{int(a)+1911}{int(b):02d}{int(c):02d}" for r in oc.get(m, [])
                  for a, b, c in re.findall(r"(\d+)年(\d+)月(\d+)日", str(r[-1]))]
            odate = max(ds) if ds else None
        off = sorted({r[0] for r in oc.get(m, []) if re.fullmatch(r"\d{4}", str(r[0]))})
        mine = sorted(x["code"] for x in out[m]["now"] if x["n"] == 1)
        res[m] = {"officialDate": odate, "official": off, "mine": mine, "same": off == mine,
                  "fresh": odate == out[m]["date"] if odate else None}
    return res


def series(mkt, days=60):
    """Last `days` closes of every stock, with attention-notice days and disposal periods,
    for the small chart on the page. Written to docs/series.json (loaded only when needed)."""
    notices, punish, names, px = load_market(mkt)
    last_notice = max(roc(r[5]) for f in glob.glob(os.path.join(RAW, f"{mkt}_notice", "*.json")) for r in load(f, []))
    D = sorted(d for d in px if px[d] and d <= last_notice)[-days:]
    idx = {d: i for i, d in enumerate(D)}
    closes = {}
    for c in px[D[-1]]:
        closes[c] = [px[d].get(c, [None, None])[1] for d in D]
    marks = {}  # code -> {day index: 1 (clause 1) or 2 (other clause)}
    for c, d, ks, *_ in notices:
        if d in idx and c in closes:
            m = marks.setdefault(c, {})
            m[idx[d]] = 1 if 1 in ks or m.get(idx[d]) == 1 else 2
    disp = {}  # code -> [[start index, end index], ...]
    for c, pub, reason, measure, period in punish:
        mm = re.search(r"(\d+)/(\d+)/(\d+)\D+(\d+)/(\d+)/(\d+)\s*$", period or "")
        if not mm or c not in closes:
            continue
        a = f"{int(mm[1])+1911}{int(mm[2]):02d}{int(mm[3]):02d}"
        b = f"{int(mm[4])+1911}{int(mm[5]):02d}{int(mm[6]):02d}"
        if b < D[0] or a > D[-1]:
            continue
        si = next((i for i, d in enumerate(D) if d >= a), len(D))
        ei = max((i for i, d in enumerate(D) if d <= b), default=-1)
        if si <= ei:
            disp.setdefault(c, []).append([si, ei])
    return {"dates": D, "c": closes, "n": {c: [[i, t] for i, t in sorted(m.items())] for c, m in marks.items()},
            "d": disp}


def main():
    out = {"generated": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
           "twse": run_market("twse"), "tpex": run_market("tpex")}
    out["official"] = official_check(out)
    out["forward"] = forward_track(out)
    os.makedirs(os.path.join(ROOT, "docs"), exist_ok=True)
    with open(os.path.join(ROOT, "docs", "data.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(ROOT, "docs", "series.json"), "w", encoding="utf-8") as f:
        json.dump({"twse": series("twse"), "tpex": series("tpex")}, f, ensure_ascii=False, separators=(",", ":"))
    for m in ("twse", "tpex"):
        o = out[m]
        print(m, o["date"], "replay", o["replay"], "hit1", o["hit1"], "trigger", o["trigger"],
              "now1", [x["code"] for x in o["now"] if x["n"] == 1])
    print("official", json.dumps(out["official"], ensure_ascii=False))


if __name__ == "__main__":
    main()
