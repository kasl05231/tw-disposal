"""Disposal (處置股) engine: replays the official rules, reverse-calculates trigger prices
for clauses 1/2/3/4/6, backtests, and writes docs/data.json and docs/series.json.
Data is held as numpy matrices [stock x day]; sums keep the old left-to-right order
so every number matches the earlier version exactly."""
import json, os, re, math, glob, statistics as st, datetime as dt
from bisect import bisect_left, bisect_right
from functools import lru_cache
import numpy as np
import orjson

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data", "raw")
NEW_RULE = "20260810"  # disposal period was shortened from this day
# Numbers from the official rules (TWSE: 公布或通知注意交易資訊暨處置作業要點第四條異常標準之
# 詳細數據及除外情形, arts 2-7; TPEx: the same-named TPEx rules, arts 2-7; both as of 2026-08-03).
# 1: hi = 6-day % over this; mid (+ price gap >= diff) also counts; mid_ge: TPEx says "達…以上" (>=).
#    Must be 20+ points from both the market and the same-industry average.
#    Industry test skipped if the industry has < 5 stocks or PE is negative / >= pe_ind.
# 2: (days, % over, points from market and industry); low5 = TPEx thresholds when close < 5;
#    ex1 = if clause 1 was noticed in 30 days: 6-day % must be over ex1[0] and ex1[1]+ points
#    from the market or industry average, else clause 2 doesn't apply.
# 3: 6-day % over k34 (+20 points rule) and volume 5x the 60-day average and 4x above the
#    market's average multiple; not if turnover < k3min[0] % or volume < k3min[1] lots.
# 4: 6-day % over k34 (+20 points) and turnover >= k4t % (TPEx: over, k4gt) and k4mkt points
#    above the market average.
# 6: PE negative, or >= k6pe and over 2x market PE; PB >= k6pb and over 2x market PB;
#    turnover >= k6t % and volume >= k6lots; PB >= k6x times the industry PB.
#    Market and industry PE/PB are "weighted by issued shares"; wt = which reading (see below).
#    The broker / big-investor alternative of item 4 can't be seen in public data.
# 7: 6-day % over k34 (+20 points rule); the day before: short/margin ratio (券資比) >= k7[0] %,
#    margin use >= k7[1] %, short use >= k7[2] %, and the ratio 4x+ its lowest of the 6 days up to
#    the day before; not if that ratio fell from the day before it (rule art. 8).
# small: TPEx companies under NT$80M capital (< 8M shares at NT$10) skip all market /
#    industry comparisons (and the clause-3/6 volume floors).
# exr: column of the ex-rights table to measure moves from; priv: leave private-placement
#    shares out of turnover (TWSE share count includes them; TPEx's already doesn't).
CFG = {
    "twse": dict(hi=32, mid=25, mid_ge=False, diff=50, pe_ind=60,
                 k2=[(30, 100, 85), (60, 130, 110), (90, 160, 135)], low5=None, ex1=(25, 20),
                 k34=25, k3m=5, k3mkt=4, k3min=(0.1, 500), k4t=10, k4gt=False, k4mkt=5,
                 k6pe=60, k6pb=6, k6t=5, k6lots=3000, k6x=4, k7=(20, 25, 15), small=0, exr=10, priv=True,
                 wt=dict(ipb="cap", mpb="mean", mpe="cap")),
    "tpex": dict(hi=30, mid=23, mid_ge=True, diff=40, pe_ind=65,
                 k2=[(30, 100, 80), (60, 140, 80), (90, 160, 80)], low5=[120, 180, 240], ex1=(27, 15),
                 k34=27, k3m=5, k3mkt=4, k3min=(1, 300), k4t=5, k4gt=True, k4mkt=3,
                 k6pe=65, k6pb=4, k6t=5, k6lots=2000, k6x=2, k7=(10, 20, 10), small=8_000_000, exr=4, priv=False,
                 wt=dict(ipb="mean", mpb="mean", mpe="cap"))}
CN = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
      "十一": 11, "十二": 12, "十三": 13, "十四": 14}
RULES = [None, "連續3日第1款", "連續5日", "10日內6次", "30日內12次"]
PERIOD = re.compile(r"(\d+)/(\d+)/(\d+)\D+(\d+)/(\d+)/(\d+)\s*$")
nan = float("nan")


def load(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, "rb") as f:
        return orjson.loads(f.read())


@lru_cache(maxsize=None)
def roc(s):  # "115/12/04" or "*115.12.04" -> "20261204"
    y, m, d = re.split(r"[./]", re.sub(r"^[^0-9]+", "", s.strip()))[:3]
    return f"{int(y)+1911}{int(m):02d}{int(d):02d}"




def any_date(s):  # "115年03月17日", "115/08/03" or "1150825" -> "20260317"
    p = re.findall(r"\d+", str(s))
    return ymd(*p[:3]) if len(p) >= 3 else ymd(p[0][:-4], p[0][-4:-2], p[0][-2:]) if p else ""


def num(s):
    try:
        return float(str(s).replace(",", ""))
    except ValueError:
        return None


def ymd(y, m, d):
    return f"{int(y)+1911}{int(m):02d}{int(d):02d}"


def kuan(text):
    return [CN[k] for k in re.findall(r"第([一二三四五六七八九十]+)款", text) if k in CN]


def split_reasons(text):
    """Official notice text -> [[clause no, reason], ...]."""
    t = re.sub(r"<[^>]+>", "", text)
    return [[CN.get(m[2], 0), re.sub(r"^[。，、\s且]+", "", m[1]).strip()]
            for m in re.finditer(r"(.+?)[﹝(（]第([一二三四五六七八九十]+)款[﹞)）]", t)]


HOL = set(load(os.path.join(RAW, "holidays.json"), []))


def next_trading(d):
    t = dt.datetime.strptime(d, "%Y%m%d")
    while True:
        t += dt.timedelta(days=1)
        if t.weekday() < 5 and t.strftime("%Y%m%d") not in HOL:
            return t.strftime("%Y%m%d")


def trading_days_between(a, b):
    n = 0
    while a <= b:
        n, a = n + 1, next_trading(a)
    return n


# ---------- prices and ticks ----------
def tr2(x):  # cut a % to 2 decimals, the way the exchange does
    return np.trunc(x * 100 + np.where(x >= 0, 1e-7, -1e-7)) / 100


TICKS = [(1, 1000), (5, 5000), (10, 10000), (50, 50000), (100, 100000), (500, 10**12)]  # (tick, below) in cents


def tick(p):
    return 0.01 if p < 10 else 0.05 if p < 50 else 0.1 if p < 100 else 0.5 if p < 500 else 1 if p < 1000 else 5


def rt(p, up):
    k = tick(p)
    return round((math.floor(p / k + 1e-9) if up else math.ceil(p / k - 1e-9)) * k, 2)


@lru_cache(maxsize=None)
def grid(c0):
    """All tradable prices from limit-down to limit-up."""
    lu, ld = rt(c0 * 1.1, True), rt(c0 * 0.9, False)
    x, hi, parts = round(ld * 100), round(lu * 100), []  # work in cents (exact ints)
    while x <= hi:
        step, top = next((s, b) for s, b in TICKS if x < b)
        seq = np.arange(x, min(top - 1, hi) + 1, step)
        parts.append(seq)
        x = int(seq[-1]) + step
    return np.concatenate(parts) / 100, lu, ld


def runs(c0, ok_fn):
    """Every passing close tomorrow, as [low, high] runs on the tick grid (exact, gaps kept)."""
    if not c0 or math.isnan(c0):
        return []
    g, _, _ = grid(c0)
    ok = np.asarray(ok_fn(g), bool)
    edges = np.flatnonzero(np.diff(np.r_[0, ok.astype(int), 0]))
    return [[float(g[a]), float(g[b - 1])] for a, b in zip(edges[::2], edges[1::2])]


def price_range(c0, ok_fn):
    """(up, dn): up = lowest passing close at/above the flat block, dn = highest passing close below it."""
    if not c0 or math.isnan(c0):
        return None, None
    g, lu, ld = grid(c0)
    ok = ok_fn(g)
    k0 = int(np.argmin(np.abs(g - c0)))
    if ok[k0]:
        k = k0
        while k > 0 and ok[k - 1]:
            k -= 1
        up, low = float(g[k]), k
    else:
        hi = np.flatnonzero(ok[k0:])
        up, low = (float(g[k0 + hi[0]]) if len(hi) else None), k0
    lo = np.flatnonzero(ok[:max(low, 0)])
    return up, (float(g[lo[-1]]) if len(lo) else None)


def rows(rs, n):
    """List of rows -> float matrix with n columns (None or missing -> NaN)."""
    rs = list(rs)
    try:
        a = np.array(rs, float)
        if a.ndim == 2 and a.shape[1] == n:
            return a
    except ValueError:
        pass
    return np.array([(list(r) + [None] * n)[:n] for r in rs], float).reshape(len(rs), n)


def seqsum(v):
    """Sum left to right, same result as a Python loop."""
    return float(np.cumsum(v)[-1]) if len(v) else 0.0


# ---------- one market ----------
class Market:
    def __init__(self, mkt):
        self.mkt, self.cfg = mkt, CFG[mkt]
        cfg = self.cfg
        notices, punish, names, last = [], {}, {}, ""
        for f in sorted(glob.glob(os.path.join(RAW, f"{mkt}_notice", "*.json"))):
            for r in load(f, []):
                last = max(last, roc(r[5]))  # latest notice day (any row)
                if re.fullmatch(r"\d{4}", str(r[1])):
                    notices.append((str(r[1]), roc(r[5]), kuan(r[4]), r[4]))
                    names[str(r[1])] = re.sub(r"\(.*$", "", r[2]).strip()
        j = (2, 1, 5, 7, 6, 3) if mkt == "twse" else (2, 1, 6, 7, 5, 3)
        for f in sorted(glob.glob(os.path.join(RAW, f"{mkt}_punish", "*.json"))):
            for r in load(f, []):
                code = str(r[j[0]])
                if re.fullmatch(r"\d{4}", code):
                    punish[(code, roc(r[j[1]]))] = (code, roc(r[j[1]]), r[j[2]], r[j[3]], r[j[4]])
                    names.setdefault(code, re.sub(r"\(.*$", "", r[j[5]]).strip())
        self.notices, self.punish, self.names = notices, list(punish.values()), names
        self.px = px = {os.path.basename(f)[:8]: load(f) or {} for f in glob.glob(os.path.join(RAW, f"px2_{mkt}", "*.json"))}
        # Day list = the official trading calendar (index history), not "days we have files for":
        # a missing price day must show up as a gap (NaN), never silently shift the 6-day windows.
        cal = {any_date(r[0]) for f in glob.glob(os.path.join(RAW, "cal", "*.json")) for r in load(f, [])}
        first = min((d for d in px if px[d]), default="")
        self.D = D = sorted(d for d in (cal or set(px)) if first <= d <= last)  # days whose notices are out
        self.gaps = {"period": sorted({p for c, p, r, m_, per in self.punish if not PERIOD.search(per or "")}),
                     "px": [d for d in D if not px.get(d)],
                     "pe": [d for d in D if not os.path.exists(os.path.join(RAW, f"pe_{mkt}", d + ".json"))]}
        for d in D:
            px.setdefault(d, {})
        self.idx = idx = {d: i for i, d in enumerate(D)}
        L = self.L = len(D)
        # stocks "S": anyone with a notice or disposal in range, in first-seen order
        order = list(dict.fromkeys([c for c, d, *_ in notices if d in idx] + [c for c, p, *_ in self.punish if p in idx]))
        codes = list(dict.fromkeys(order + [c for d in D for c in px[d]]))
        self.row = row = {c: k for k, c in enumerate(codes)}
        self.codes, self.S = codes, order
        N = len(codes)
        shares = load(os.path.join(RAW, f"{mkt}_shares.json"), {})
        fb = np.array([shares.get(c) or nan for c in codes], float)
        C, V = np.full((N, L + 1), nan), np.full((N, L + 1), nan)  # column L = tomorrow (empty)
        SH = np.repeat(fb[:, None], L + 1, axis=1)
        self.keys = []  # rows of each day in file order (for ordered sums)
        for i, d in enumerate(D):
            ks = [row[c] for c in px[d]]
            self.keys.append(np.array(ks, int))
            a = rows(px[d].values(), 4)  # [open, close, volume, shares]; None -> NaN
            C[ks, i] = np.where(a[:, 1] == 0, nan, a[:, 1])
            V[ks, i] = a[:, 2]
            SH[ks, i] = np.where(np.isnan(a[:, 3]) | (a[:, 3] == 0), SH[ks, i], a[:, 3])
        # private placement shares don't trade: turnover leaves them out
        priv = (load(os.path.join(RAW, "private.json"), {}) or {}).get(mkt, {}) if cfg["priv"] else {}
        SH -= np.array([priv.get(c) or 0 for c in codes], float)[:, None]
        SH[SH <= 0] = nan
        # PREV = price that today's move is measured from: the reference price on
        # ex-dividend / ex-rights days, else yesterday's close. Column L (tomorrow) = today's close.
        PREV = np.full((N, L + 1), nan)
        PREV[:, 1:] = C[:, :L]
        for kind, col in (("exr", cfg["exr"]), ("cut", 4)):  # ex-dividend/rights, capital reduction
            for f in glob.glob(os.path.join(RAW, f"{mkt}_{kind}", "*.json")):
                for r in load(f, []):
                    d, c, v = any_date(r[0]), str(r[1]).strip(), num(r[col])
                    if d in idx and c in row and v:
                        PREV[row[c], idx[d]] = v
        with np.errstate(all="ignore"):
            # CF: running product of (last close / reference); turns raw price ratios into adjusted ones.
            # "Last close" is carried over halted days, so capital reductions are caught too.
            last = C[:, :L].copy()
            for i in range(1, L):
                last[:, i] = np.where(np.isnan(last[:, i]), last[:, i - 1], last[:, i])
            last = np.c_[np.full(N, nan), last[:, :L - 1]]
            self.CF = np.cumprod(np.where(np.isnan(PREV[:, :L]) | np.isnan(last), 1.0, last / PREV[:, :L]), axis=1)
        self.CF = np.c_[self.CF, self.CF[:, -1:]]
        self.PREV = PREV
        self.C, self.V, self.SH = C, V, SH
        # margin and short balances / limits (lots): clause 7 uses the day before
        mg = {os.path.basename(f)[:8]: load(f) for f in glob.glob(os.path.join(RAW, f"margin_{mkt}", "*.json"))}
        MG = np.full((4, N, L + 1), nan)
        for i, d in enumerate(D):
            it = [(row[c], v) for c, v in (mg.get(d) or {}).items() if c in row]
            if it:
                MG[:, [k for k, _ in it], i] = np.array([v for _, v in it], float).T
        with np.errstate(all="ignore"):
            # 券資比 %: short / margin balance. No margin and no short -> 0; short with no margin -> unknown
            self.SMR = np.where(MG[0] > 0, MG[2] / MG[0] * 100, np.where((MG[0] == 0) & (MG[2] == 0), 0.0, nan))
            self.MUSE = np.where(MG[1] > 0, MG[0] / MG[1] * 100, nan)  # 融資使用率 %
            self.SUSE = np.where(MG[3] > 0, MG[2] / MG[3] * 100, nan)  # 融券使用率 %
            day = np.array([d in mg for d in D] + [False])
            # no margin trading: both limits 0, or not in that day's margin list at all
            self.NOCREDIT = ((MG[1] == 0) & (MG[3] == 0)) | (np.isnan(MG[0]) & np.isnan(MG[2]) & day)
        self.mg_day = np.array([d in mg for d in D] + [False])
        pe = {os.path.basename(f)[:8]: load(f) for f in glob.glob(os.path.join(RAW, f"pe_{mkt}", "*.json"))}
        self.PE, self.PB = np.full((N, L + 1), nan), np.full((N, L + 1), nan)
        self.HASPE = np.zeros((N, L + 1), bool)
        self.pe_day = np.array([d in pe for d in D] + [False])
        for i, d in enumerate(D):
            it = [(row[c], v) for c, v in pe.get(d, {}).items() if c in row]
            if it:
                ks, a = [k for k, _ in it], rows([v for _, v in it], 2)
                a[a == 0] = nan
                self.PE[ks, i], self.PB[ks, i], self.HASPE[ks, i] = a[:, 0], a[:, 1], True
        # industry PB per stock per day (NaN = industry unknown -> check skipped)
        ind = (load(os.path.join(RAW, "industry.json"), {}) or {}).get(mkt, {})
        gid = {g: n for n, g in enumerate(sorted(set(ind.values())))}
        G = np.array([gid.get(ind.get(c), -1) for c in codes])
        self.IPB = np.full((N, L + 1), nan)
        self.MPB, self.MPE = np.full(L, nan), np.full(L, nan)
        with np.errstate(all="ignore"):
            for i in range(L):
                # "weighted by issued shares" (依發行單位數加權) has two readings; the rule gives no formula:
                #   "mean": sum(ratio x shares) / sum(shares)
                #   "cap":  sum(price x shares) / sum(book or earnings x shares) = total value / total book
                # cfg "wt" picks the reading that matches past official notices (see clauseCheck).
                pb, pe, sh = self.PB[:, i], self.PE[:, i], SH[:, i]
                mv = C[:, i] * sh

                def wavg(x, ok, how, grp=None):
                    a, b = (mv, mv / x) if how == "cap" else (x * sh, sh)
                    if grp is None:
                        return a[ok].sum() / b[ok].sum() if ok.any() else nan
                    top, den = np.bincount(grp[ok], a[ok], len(gid)), np.bincount(grp[ok], b[ok], len(gid))
                    return np.where(den > 0, top / np.where(den > 0, den, 1), nan)
                v = wavg(pb, (G >= 0) & (pb > 0) & (mv > 0), cfg["wt"]["ipb"], G)
                self.IPB[G >= 0, i] = v[G[G >= 0]]
                self.MPB[i] = wavg(pb, (pb > 0) & (mv > 0), cfg["wt"]["mpb"])
                self.MPE[i] = wavg(pe, (pe > 0) & (mv > 0), cfg["wt"]["mpe"])
        # notice / disposal flags
        def flags(pick, txt=lambda t: True):
            m = np.zeros((N, L), bool)
            for c, d, ks, t in notices:
                if d in idx and pick(ks) and txt(t):
                    m[row[c], idx[d]] = True
            return m
        self.K1, self.K18, self.K13 = flags(lambda ks: 1 in ks), flags(lambda ks: any(1 <= k <= 8 for k in ks)), flags(lambda ks: 13 in ks)
        self.ACT = {k: flags(lambda ks, k=k: k in ks) for k in (2, 3, 4, 6, 7)}
        # clause 6 notices we can check: the ones that came by the industry-PB path (the big-trader
        # path can't be seen). TWSE names it; TPEx prints the multiple, and under 2x means the other path.
        def pb_path(t):
            if mkt == "twse":
                return "股價淨值比較該類股" in t
            x = re.search(r"所屬產業類別股價淨值比之([\d.]+)倍", t)
            return not x or float(x[1]) >= 2
        self.ACT6PB = flags(lambda ks: 6 in ks, pb_path)
        self.PUB = np.zeros((N, L), bool)
        for c, p, *_ in self.punish:
            if p in idx:
                self.PUB[row[c], idx[p]] = True
        # disposals whose reason was clause 2 only (clause-2 exception 4). The disposal notice gives
        # the rule (3 / 5 in a row, 6 in 10, 12 in 30 days), not the clauses, so we look at the
        # notices in that many days up to the disposal (after the previous disposal): all clause 2 only?
        # This is an estimate: the exchange's own counting can differ.
        k18 = {}
        for c, d, ks, t in notices:
            if d in idx:
                k18.setdefault((row[c], idx[d]), set()).update(k for k in ks if 1 <= k <= 8)
        self.ONLY2 = np.zeros((N, L), bool)
        prev = {}
        for c, p, why, *_ in sorted(self.punish, key=lambda q: q[1]):
            if p not in idx:
                continue
            r_, p_ = row[c], idx[p]
            w = 30 if re.search("三十|30", why) else 10 if re.search("十|10", why) else 5 if re.search("五|5", why) else 3
            lo = max(p_ - w + 1, prev.get(r_, -1) + 1, 0)
            got = set().union(*[k18.get((r_, j), set()) for j in range(lo, p_ + 1)])
            self.ONLY2[r_, p_] = got == {2}
            prev[r_] = p_
        ar = np.arange(L)
        self.lastle = np.maximum.accumulate(np.where(self.PUB, ar, -1), axis=1)  # last disposal day <= t
        self.cs1 = np.concatenate([np.zeros((N, 1), int), np.cumsum(self.K1, axis=1)], axis=1)
        self.cs18 = np.concatenate([np.zeros((N, 1), int), np.cumsum(self.K18, axis=1)], axis=1)
        # daily % (raw and cut to 2 decimals) and sums of the last 5 days
        with np.errstate(all="ignore"):
            RP = np.full((N, L + 1), nan)
            RP[:, 1:L] = (C[:, 1:L] / PREV[:, 1:L] - 1) * 100
            TR = tr2(RP)
            S5 = np.full((N, L + 1), nan)  # S5[:, t] = cut % of days t-4..t, added in that order
            for t in range(5, L):
                S5[:, t] = (((TR[:, t] + TR[:, t - 1]) + TR[:, t - 2]) + TR[:, t - 3]) + TR[:, t - 4]
            self.RP, self.S5 = RP, S5
            VZ = np.nan_to_num(V[:, :L])
            self.cumV = np.concatenate([np.zeros((N, 1)), np.cumsum(VZ, axis=1)], axis=1)
            self.cntV = np.concatenate([np.zeros((N, 1), int), np.cumsum(~np.isnan(V[:, :L]), axis=1)], axis=1)
            # market averages per day
            # clause 1 compares tomorrow's 6-day move with the market and same-industry averages
            # over the same 6 days. Tomorrow is unknown, so we use the 5 known days (tomorrow = 0).
            self.mk = np.zeros(L)     # market average of the 5-day raw % ending each day
            self.IM = np.full((N, L), nan)  # same, for each stock's industry (needs 5+ stocks)
            self.M6, self.I6 = np.full(L, nan), np.full((N, L), nan)  # full 6-day averages (known days)
            self.mmult, self.mturn = np.full(L, nan), np.full(L, nan)  # clause 3 / 4 market averages
            self.MR = {w: np.full(L, nan) for w, *_ in cfg["k2"]}       # clause 2 market average return
            self.IR = {w: np.full((N, L), nan) for w, *_ in cfg["k2"]}  # ... and industry average
            for i in range(L):
                ks = self.keys[i]
                if i >= 5:
                    sm = (((RP[ks, i] + RP[ks, i - 1]) + RP[ks, i - 2]) + RP[ks, i - 3]) + RP[ks, i - 4]
                    ok = ~np.isnan(sm)
                    self.mk[i] = seqsum(sm[ok]) / ok.sum() if ok.any() else 0.0
                    g = G[ks] >= 0
                    tot = np.bincount(G[ks][ok & g], sm[ok & g], len(gid))
                    cnt = np.bincount(G[ks][ok & g], None, len(gid))
                    v = np.where(cnt >= 5, tot / np.maximum(cnt, 1), nan)
                    self.IM[G >= 0, i] = v[G[G >= 0]]
                    s6 = sm + RP[ks, i - 5]  # 6 days i-5..i, for clauses 2-4 on days already known
                    ok = ~np.isnan(s6)
                    self.M6[i] = s6[ok].mean() if ok.any() else nan
                    tot, cnt = np.bincount(G[ks][ok & g], s6[ok & g], len(gid)), np.bincount(G[ks][ok & g], None, len(gid))
                    v = np.where(cnt >= 5, tot / np.maximum(cnt, 1), nan)
                    self.I6[G >= 0, i] = v[G[G >= 0]]
                # clause 2: w-day returns (adjusted for ex-rights) averaged over market and industry
                for w, *_ in cfg["k2"]:
                    if i - w + 1 < 0:
                        continue
                    R = (C[ks, i] / C[ks, i - w + 1] * self.CF[ks, i] / self.CF[ks, i - w + 1] - 1) * 100
                    ok = ~np.isnan(R)
                    self.MR[w][i] = R[ok].mean() if ok.any() else nan
                    g = ok & (G[ks] >= 0)
                    tot, cnt = np.bincount(G[ks][g], R[g], len(gid)), np.bincount(G[ks][g], None, len(gid))
                    v = np.where(cnt >= 5, tot / np.maximum(cnt, 1), nan)
                    self.IR[w][G >= 0, i] = v[G[G >= 0]]
                # clause 3: average volume multiple; clause 4: average turnover (plain mean of all stocks)
                vv, sh = V[ks, i], SH[ks, i]
                v59 = self.vol59(ks, np.full(len(ks), i))
                okm = (vv > 0) & (v59 > 0)
                self.mmult[i] = (vv[okm] / ((v59[okm] + vv[okm]) / 60)).mean() if okm.any() else nan
                okt = (vv >= 0) & (sh > 0)
                self.mturn[i] = (vv[okt] / sh[okt] * 100).mean() if okt.any() else nan


    # ---- lookups (index L = tomorrow; out of range -> NaN / default) ----
    def at(self, M, r, j):
        if isinstance(j, (int, np.integer)):  # fast path: one day
            return M[r, j] if 0 <= j < M.shape[1] else nan
        j = np.asarray(j)
        ok = (j >= 0) & (j < M.shape[1])
        return np.where(ok, M[r, np.clip(j, 0, M.shape[1] - 1)], nan)

    def day(self, a, j, default):
        if isinstance(j, (int, np.integer)):
            return a[j] if 0 <= j < self.L else default
        j = np.asarray(j)
        return np.where((j >= 0) & (j < self.L), a[np.clip(j, 0, self.L - 1)], default)

    def kn(self, i):  # day i if its data is known, else the latest known day (for tomorrow)
        return np.minimum(i, self.L - 1)

    def vol59(self, r, i):
        """Volume of the 59 days before day i (NaN unless all 59 days have data)."""
        i = np.asarray(i)
        lo, hi = i - 59, np.minimum(i, self.L)
        lo_c = np.clip(lo, 0, None)
        ok = (lo >= 0) & (hi - lo >= 59) & (self.cntV[r, hi] - self.cntV[r, lo_c] >= 59)
        return np.where(ok, self.cumV[r, hi] - self.cumV[r, lo_c], nan)

    def sh(self, r, i):  # issued shares on day i, else the day before
        a = self.at(self.SH, r, i)
        return np.where(np.isnan(a), self.at(self.SH, r, i - 1), a)

    def s6(self, r, i, P):
        prev = self.at(self.PREV, r, i)
        with np.errstate(all="ignore"):
            return self.at(self.S5, r, i - 1) + tr2((P / prev - 1) * 100)

    def small(self, r, i):  # TPEx company under NT$80M capital: market / industry tests don't apply
        with np.errstate(invalid="ignore"):
            return self.sh(r, i) < self.cfg["small"]

    def apart(self, r, i, X, mk, im, d):
        """X is d+ points from the market average mk and (if it applies) the industry average im.
        Industry test skipped: < 5 stocks in the industry, or PE negative / >= pe_ind (day i-1)."""
        pe = self.at(self.PE, r, i - 1)
        no_ind = np.isnan(im) | ((self.at(self.HASPE, r, i - 1) == 1) & (np.isnan(pe) | (pe >= self.cfg["pe_ind"])))
        with np.errstate(invalid="ignore"):
            return self.small(r, i) | ((np.abs(X - mk) >= d) & (no_ind | (np.abs(X - im) >= d)))

    def avg6(self, r, i):
        """Market and industry 6-day averages for day i: exact when day i is known,
        else (tomorrow) the 5 known days with tomorrow = 0."""
        if isinstance(i, (int, np.integer)) and i >= self.L:
            return self.day(self.mk, i - 1, 0), self.at(self.IM, r, i - 1)
        i = np.asarray(i)
        fut = i >= self.L
        return (np.where(fut, self.day(self.mk, i - 1, 0), self.day(self.M6, self.kn(i), nan)),
                np.where(fut, self.at(self.IM, r, i - 1), self.at(self.I6, r, self.kn(i))))

    def big(self, r, i, P):  # clauses 3/4: 6-day % over k34 and 20+ points from market and industry
        s = self.s6(r, i, P)
        with np.errstate(invalid="ignore"):
            return (np.abs(s) > self.cfg["k34"]) & self.apart(r, i, s, *self.avg6(r, i), 20)

    # ---- clauses: arrays of rows r, days i, closes P, volumes V -> bool ----
    # Market / industry averages: the same day when known (history), else the latest known day
    # (tomorrow's averages can't be known in advance, which is why trigger prices are estimates).
    # Clause 1 always uses the 5 known days + tomorrow = 0 (it is only used to forecast, and the
    # trigger check measures that forecast). Clauses 2-4 use exact averages on known days.
    def k1(self, r, t, P):
        """Clause 1 on day t+1 at close P (rule art. 2)."""
        c = self.cfg
        with np.errstate(all="ignore"):
            S = self.at(self.S5, r, t) + tr2((P / self.at(self.PREV, r, t + 1) - 1) * 100)
            a = np.abs(S)
            mid = (a >= c["mid"]) if c["mid_ge"] else (a > c["mid"])
            ok = (a > c["hi"]) | (mid & (np.abs(P - self.at(self.C, r, t - 4)) >= c["diff"]))
            return (P >= 5) & ok & self.apart(r, t + 1, S, self.day(self.mk, t, 0), self.at(self.IM, r, t), 20)

    def k2(self, r, i, P, V=None):
        """Clause 2 (rule art. 3): long-window rise, far above market and industry, up day."""
        c = self.cfg
        prev = self.at(self.PREV, r, i)
        with np.errstate(all="ignore"):
            hit = np.zeros(np.broadcast(r, i, P).shape, bool)
            for n, (w, th, d) in enumerate(c["k2"]):  # moves adjusted for dividends / rights in between
                R = (P / self.at(self.C, r, i - w + 1) * self.at(self.CF, r, i) / self.at(self.CF, r, i - w + 1) - 1) * 100
                th = np.where(P < 5, c["low5"][n], th) if c["low5"] else th
                hit |= (R > th) & self.apart(r, i, R, self.day(self.MR[w], self.kn(i), nan), self.at(self.IR[w], r, self.kn(i)), d)
            # exception: clause 1 noticed in the last 30 days and the 6-day move isn't big enough
            # clause 1 noticed in the 30 days up to and including day i (for tomorrow: the 29 known days)
            lo = np.clip(np.asarray(i) - 29, 0, self.L)
            k1 = self.cs1[r, np.clip(np.asarray(i) + 1, 0, self.L)] - self.cs1[r, lo] > 0
            s = self.s6(r, i, P)
            e0, e1 = c["ex1"]
            mk, im = self.avg6(r, i)
            pe = self.at(self.PE, r, i - 1)
            ind = ~np.isnan(im) & ~((self.at(self.HASPE, r, i - 1) == 1) & (np.isnan(pe) | (pe >= c["pe_ind"])))
            far = self.small(r, i) | (np.abs(s - mk) >= e1) | (ind & (np.abs(s - im) >= e1))
            # exception: last disposal in 60 days was for clause 2 only, and the 6-day move is small
            far5 = self.small(r, i) | (np.abs(s - mk) >= 5) | (ind & (np.abs(s - im) >= 5))
            last = self.lastle[r, np.maximum(self.kn(np.asarray(i) - 1), 0)]  # disposals before today
            d2 = (last >= 0) & (np.asarray(i) - last < 60) & self.ONLY2[r, np.maximum(last, 0)]
            return (P > prev) & hit & ~(k1 & ~((s > e0) & far)) & ~(d2 & ~((s > 10) & far5))

    def k3(self, r, i, P, V):
        """Clause 3 (rule art. 4): big 6-day move and volume 5x its 60-day average, 4x above the market's."""
        c = self.cfg
        v59, sh, small = self.vol59(r, i), self.sh(r, i), self.small(r, i)
        with np.errstate(all="ignore"):
            mult = V / ((v59 + V) / 60)
            enough = (V / sh * 100 >= c["k3min"][0]) & (small | (V >= c["k3min"][1] * 1000))
            mkt = small | (mult - self.day(self.mmult, self.kn(i), nan) >= c["k3mkt"])
            return (V > 0) & (v59 > 0) & enough & self.big(r, i, P) & (mult >= c["k3m"]) & mkt

    def k4(self, r, i, P, V):
        """Clause 4 (rule art. 5): big 6-day move and high turnover, well above the market's."""
        c = self.cfg
        sh, small = self.sh(r, i), self.small(r, i)
        with np.errstate(all="ignore"):
            t = V / sh * 100
            mkt = small | (t - self.day(self.mturn, self.kn(i), nan) >= c["k4mkt"])
            floor = (t > c["k4t"]) if c["k4gt"] else (t >= c["k4t"])
            return (V > 0) & (sh > 0) & self.big(r, i, P) & floor & mkt

    def k7_margin(self, r, i):
        """The margin part of clause 7 for day i, from days i-1 back (published the evening before,
        so it is known in advance). Returns (met, known). known is False when a needed number is
        missing (no data, short with no margin, under 6 days of history) or the stock has no margin
        trading: then the clause can't be judged, never "not met"."""
        rt, mu, su = self.cfg["k7"]
        j = np.asarray(i) - 1
        with np.errstate(all="ignore"):
            six = np.stack([self.at(self.SMR, r, j - d) for d in range(6)])  # T-1 .. T-6
            R1, R2 = six[0], six[1]
            mf, sf = self.at(self.MUSE, r, j), self.at(self.SUSE, r, j)
            known = ~np.isnan(six).any(axis=0) & ~np.isnan(mf) & ~np.isnan(sf) & (np.asarray(j) >= 5)
            lo = six.min(axis=0)
            base = (R1 >= rt) & (mf >= mu) & (sf >= su) & ~(R1 < R2)  # T-1 below T-2: not applicable
            # "4x the lowest of the 6 days" (the lowest includes T-1 itself: 從當日之前一個營業日起).
            # A low of 0 makes the multiple a division by zero: can't judge, but only matters when
            # everything else is met (騰輝 4/22 had a low of 0 and was not noticed).
            known &= ~(base & (lo <= 0))
            met = base & (R1 >= 4 * lo)
            nocredit = self.at(self.NOCREDIT, r, j)  # no margin trading at all: known, clause can't apply
            return met & known & ~nocredit, known | nocredit

    def k7(self, r, i, P, V=None):
        """Clause 7 (rule art. 8): big 6-day move and short selling swelling against margin buying.
        Unknown margin data gives False here; clause_state and the check report it as unknown."""
        c = self.cfg
        mg, _ = self.k7_margin(r, i)
        with np.errstate(all="ignore"):
            s = self.s6(r, i, P)
            # art. 8 has no small-company exception, so compare with market and industry always
            mk, im = self.avg6(r, i)
            pe = self.at(self.PE, r, i - 1)
            no_ind = np.isnan(im) | ((self.at(self.HASPE, r, i - 1) == 1) & (np.isnan(pe) | (pe >= c["pe_ind"])))
            far = (np.abs(s - mk) >= 20) & (no_ind | (np.abs(s - im) >= 20))
            return mg & (np.abs(s) > c["k34"]) & far

    def k6(self, r, i, P, V):
        """Clause 6 (rule art. 7), the industry-PB path. The broker / big-investor path can't be seen."""
        c = self.cfg
        c0 = self.at(self.C, r, i - 1)
        has = self.at(self.HASPE, r, i - 1) == 1
        with np.errstate(all="ignore"):
            pe, pb = self.at(self.PE, r, i - 1) * P / c0, self.at(self.PB, r, i - 1) * P / c0
            sh, ip, small = self.sh(r, i), self.at(self.IPB, r, i - 1), self.small(r, i)
            mpe, mpb = self.day(self.MPE, i - 1, nan), self.day(self.MPB, i - 1, nan)
            pe_ok = np.isnan(pe) | ((pe >= c["k6pe"]) & (small | np.isnan(mpe) | (pe > 2 * mpe)))
            pb_ok = (pb >= c["k6pb"]) & (small | np.isnan(mpb) | (pb > 2 * mpb))
            vol_ok = (sh > 0) & (V / sh * 100 >= c["k6t"]) & (small | (V >= c["k6lots"] * 1000))
            return has & (c0 > 0) & ~np.isnan(pb) & (V > 0) & pe_ok & pb_ok & vol_ok & \
                (small | (pb >= c["k6x"] * ip))  # industry unknown -> can't say it fires (NaN = False)
        # Small TPEx companies skip the industry comparison by the rule, so item 4 is taken as met.

    def need_vol(self, k, r, i):
        """Smallest volume (shares) that meets clause 3, 4 or 6 on day i."""
        c, sh = self.cfg, float(self.sh(r, i))
        if math.isnan(sh):
            return None
        small = sh < c["small"]
        if k == 3:
            v59 = float(self.vol59(r, i))
            m = c["k3m"] if small else max(c["k3m"], float(self.day(self.mmult, self.kn(i), nan)) + c["k3mkt"])
            if not v59 or math.isnan(v59) or math.isnan(m) or m >= 60:
                return None
            return max(m * v59 / (60 - m), c["k3min"][0] / 100 * sh, 0 if small else c["k3min"][1] * 1000)
        if k == 4:
            t = c["k4t"] if small else max(c["k4t"], float(self.day(self.mturn, self.kn(i), nan)) + c["k4mkt"])
            if math.isnan(t):
                return None
            v = t / 100 * sh
            return v + 1 if c["k4gt"] and t == c["k4t"] else v  # "over 5%": one share more
        return c["k6t"] / 100 * sh if small else max(c["k6t"] / 100 * sh, c["k6lots"] * 1000)

    def clause_state(self, k, T, rule, x):
        """Why a clause can't be estimated for the next day: {clause: [state, reason]}.
        state: "na" = rule doesn't apply, "nd" = data missing, "unk" = can't be known in advance,
        "note" = estimate shown, with a condition. Clauses not listed are estimated from the
        price runs in x (the page shows "met at price", "price ok, volume needed" or "not met")."""
        i, st = T + 1, {}
        if x.get("lu") is None:
            st["1"] = ["nd", "沒有今天的收盤價"]
        elif math.isnan(self.S5[k, T]):
            st["1"] = ["nd", "近 6 日股價資料不足"]
        elif x["lu"] < 5:
            st["1"] = ["na", "漲停價也未滿 5 元，第 1 款不適用"]
        elif x["close"] < 5:
            st["1"] = ["note", "收盤要 ≥ 5 元，第 1 款才適用"]
        if rule == "連續3日第1款":
            for q in "2345678":
                st[q] = ["na", "這條規則只算第 1 款"]
            return st
        if math.isnan(self.at(self.C, k, i - 30 + 1)):
            st["2"] = ["nd", "沒有 30 個交易日前的收盤價"]
        sh = float(self.sh(k, i))
        v59 = float(self.vol59(k, i))
        if math.isnan(sh):
            for q in "346":
                st[q] = ["nd", "沒有股本資料，算不出週轉率"]
        elif math.isnan(v59) or not v59:
            st["3"] = ["nd", "近 60 日成交量資料不足"]
        if "3" not in st and math.isnan(self.day(self.mmult, self.kn(i), nan)):
            st["3"] = ["nd", "沒有全市場的量能平均"]
        if "4" not in st and math.isnan(self.day(self.mturn, self.kn(i), nan)):
            st["4"] = ["nd", "沒有全市場的週轉率平均"]
        if "6" not in st and (not self.pe_day[T] or not self.HASPE[k, T] or math.isnan(self.PB[k, T])):
            st["6"] = ["nd", "沒有今天的本益比／淨值比資料"]
        st["5"] = ["unk", "要看當天券商買賣明細"]
        st["7"] = self.k7_state(k, T)
        nm = x.get("name") or ""
        st["8"] = ["unk", "要看存託憑證溢折價"] if nm.endswith("-DR") else ["na", "只適用存託憑證（TDR）"]
        return st

    def k7_state(self, k, T):
        """Clause 7 for day T+1, margin part (known tonight) said apart from the price part."""
        rt, mu, su = self.cfg["k7"]
        if not self.mg_day[T]:
            return ["nd", "沒有今天的融資融券資料"]
        if self.NOCREDIT[k, T]:
            return ["na", "不能融資融券（限額為 0 或不在信用交易名單）"]
        met, known = self.k7_margin(k, T + 1)
        R1, mf, sf = (float(a[k, T]) for a in (self.SMR, self.MUSE, self.SUSE))
        lo = float(np.min(self.SMR[k, max(T - 5, 0):T + 1]))
        if not known:
            if lo == 0 and not np.isnan(self.SMR[k, max(T - 5, 0):T + 1]).any():
                return ["nd", "近 6 日最低券資比是 0，放大倍數算不出來"]
            return ["nd", "融資融券資料不全（缺值、近 6 日不足或有券無資）"]
        v = f"今天券資比 {R1:.1f}%（門檻 {rt}%、6 日最低 {lo:.1f}% 的 4 倍），融資使用率 {mf:.1f}%（{mu}%），融券使用率 {sf:.1f}%（{su}%）"
        if float(self.SMR[k, T]) < float(self.SMR[k, T - 1]):
            v += "；券資比比前一天低，不適用"
        return ["note", "融資券條件已符合（已確定）：" + v] if met else ["no", "融資券條件不符（已確定）：" + v]

    def miss_why(self):
        """Why each 1-more stock of the latest checked prediction was not disposed:
        {target: {code: reason}}. Uses only that day's real close and the official notices."""
        vdir = os.path.join(ROOT, "data", "forecast", "v2")
        files = sorted(f for f in glob.glob(os.path.join(vdir, "*.json")) if os.path.basename(f)[:8] in self.idx)
        out = {}
        for f in files[-5:]:
            target, vers = os.path.basename(f)[:8], load(f, [])
            if not vers:
                continue
            i = self.idx[target]
            cl = {}
            for code, d, ks, _ in self.notices:
                if d == target:
                    cl.setdefault(code, set()).update(ks)
            why = {}
            for y in vers[-1]["list"]:
                k = self.row.get(y["code"])
                if y["m"] != self.mkt or y["n"] != 1 or k is None:
                    continue
                c, p = float(self.C[k, i]), float(self.C[k, i - 1])
                got = f"實際收 {c:g}（{(c / p - 1) * 100:+.1f}%）" if c == c and p == p else "當天沒有收盤價"
                ks = sorted(q for q in cl.get(y["code"], ()) if 1 <= q <= 8)
                t1 = self.k1_trigger(k, i - 1)
                need = ""
                if t1 and (t1["up"] or t1["dn"]):
                    need = "，第 1 款要" + "或".join(x for x in (
                        f"收 ≥ {t1['up']:g}" if t1["up"] else "", f"收 ≤ {t1['dn']:g}" if t1["dn"] else "") if x)
                if y["rule"] == "連續3日第1款" or not y["rule"]:
                    why[y["code"]] = (f"有被列注意（{'、'.join(map(str, ks))} 款），但不是第 1 款，連 3 日斷了" if ks and 1 not in ks
                                      else "第 1 款有中，但當天沒公告處置" if 1 in ks
                                      else f"價格沒達標：{got}{need}")
                else:
                    why[y["code"]] = (f"有被列注意（{'、'.join(map(str, ks))} 款），但當天沒公告處置" if ks
                                      else f"當天沒被列注意（第 1～8 款都沒中）：{got}{need}")
            out[target] = why
        return out

    def seven_days(self, rule, k, T, n, last):
        """Disposal is 7 days (not 5) only when it comes from "clause 1 three days in a row" or
        "five days in a row" AND a clause-13 (day-trade) notice falls in the counting days
        (TWSE and TPEx rule art. 6, as of 2026-08-10). 10-in-6 / 30-in-12 stay 5 days."""
        w = {"連續3日第1款": 3, "連續5日": 5}.get(rule)
        return bool(w) and bool(self.K13[k, max(last + 1, T + n - w + 1):T + 1].any())

    # ---- rules: which rule fires, and how many more clause-1 days are needed ----
    def cnt(self, cs, lo, hi):  # flags in days lo..hi (lo clipped at 0), per row
        rows = np.arange(cs.shape[0])
        lo = np.broadcast_to(np.clip(lo, 0, None), rows.shape)
        return np.where(hi >= lo, cs[rows, min(max(hi, 0), self.L - 1) + 1] - cs[rows, np.minimum(lo, self.L)], 0)

    def fires(self, t):
        """Rule id (1-4, 0 = none) that announces a disposal on day t, for every row."""
        last = self.lastle[:, t - 1] if t > 0 else np.full(len(self.codes), -1)
        A = (t - 2 > last) & self.K1[:, t] & self.K1[:, t - 1] & self.K1[:, t - 2]
        B = (t - 4 > last) & (self.cnt(self.cs18, t - 4, t) == 5)
        h = self.K18[:, t] & (t > last)
        Cc = h & (self.cnt(self.cs18, np.maximum(t - 9, last + 1), t) >= 6)
        Dd = h & (self.cnt(self.cs18, np.maximum(t - 29, last + 1), t) >= 12)
        return np.select([A, B, Cc, Dd], [1, 2, 3, 4], 0)

    def need(self, t, most=2):
        """As of day t: (n, rule) per row. n = 0 disposed today, 1..most = clause-1 days still needed, 9 = more."""
        last = self.lastle[:, t]
        n_out, rule = np.full(len(self.codes), 9), np.zeros(len(self.codes), int)
        for n in range(most, 0, -1):  # smallest n wins: fill from the largest
            def real(cs, a, size):  # real days a..t all flagged and after the last disposal
                return np.ones(len(last), bool) if a > t else (a >= 0) & (a > last) & (self.cnt(cs, a, t) == size)
            A = real(self.cs1, t + n - 2, t - (t + n - 2) + 1)
            B = real(self.cs18, t + n - 4, t - (t + n - 4) + 1)
            Cc = n + self.cnt(self.cs18, np.maximum(t + n - 9, last + 1), t) >= 6
            Dd = n + self.cnt(self.cs18, np.maximum(t + n - 29, last + 1), t) >= 12
            rr = np.select([A, B, Cc, Dd], [1, 2, 3, 4], 0)
            n_out, rule = np.where(rr > 0, n, n_out), np.where(rr > 0, rr, rule)
        return np.where(self.PUB[:, t], 0, n_out), np.where(self.PUB[:, t], 0, rule)

    def k1_trigger(self, k, t):
        """Clause-1 trigger prices for day t+1 (None if not enough price history)."""
        if math.isnan(self.S5[k, t]):
            return None
        c0 = float(self.C[k, t])
        up, dn = price_range(c0, lambda g: self.k1(k, t, g))
        _, lu, ld = grid(c0)
        req = min(99 if up is None else max((up / c0 - 1) * 100, 0), 99 if dn is None else max((1 - dn / c0) * 100, 0))
        return {"close": c0, "up": up, "dn": dn, "req": round(req, 2), "lu": lu, "ld": ld}

    def run_of(self, k, T):
        last, run, i = self.lastle[k, T], 0, T
        while i > last and self.K1[k, i]:
            run, i = run + 1, i - 1
        return run, int(self.cnt(self.cs18[k:k + 1], max(T - 9, last + 1), T)[0]), last

    def progress(self, k, T):
        """Where each disposal rule stands on day T, counting only after the last disposal:
        A: days in a row with clause 1 (of 3), B: days in a row with clauses 1-8 (of 5),
        C: days with clauses 1-8 in 10 days (of 6), D: same in 30 days (of 12).
        None = not enough history to count the window."""
        last = int(self.lastle[k, T])

        def streak(F):
            n, i = 0, T
            while i > last and F[k, i]:
                n, i = n + 1, i - 1
            return n
        cnt = lambda w: None if T - (w - 1) < 0 else int(self.cnt(self.cs18[k:k + 1], max(T - w + 1, last + 1), T)[0])
        return {"A": streak(self.K1), "B": streak(self.K18), "C": cnt(10), "D": cnt(30)}

    # ---------- everything for data.json ----------
    def run(self):
        D, L, row = self.D, self.L, self.row
        T = L - 1
        rows_S = np.array([row[c] for c in self.S], int)
        # A) replay the rules on history
        tp = fp = fn = 0
        for t in range(30, L):
            pr, act = self.fires(t)[rows_S] > 0, self.PUB[rows_S, t]
            tp, fp, fn = tp + int((pr & act).sum()), fp + int((pr & ~act).sum()), fn + int((act & ~pr).sum())
        # B) forecast backtest, no look-ahead
        bt, by_rule = {}, {}
        n1 = h1 = n2 = h2 = rec = tot = 0
        for t in range(30, T):
            n, rule = self.need(t)
            n, rule = n[rows_S], rule[rows_S]
            hit = self.PUB[rows_S, t + 1]
            for j in np.nonzero(n == 1)[0]:
                k = rows_S[j]
                if rule[j] == 1:
                    kt = self.k1_trigger(k, t)
                    q = kt["req"] if kt else None
                    key = "A_" + ("na" if q is None else "flat" if q <= 0 else "le3" if q <= 3 else
                                  "3to6" if q <= 6 else "6to10" if q <= 9.9 else "none")
                else:
                    key = "B_6y" if self.ACT[6][k, t] else "B_no6"
                for dct, kk in ((bt, key), (by_rule, RULES[rule[j]])):
                    dct.setdefault(kk, [0, 0])
                    dct[kk][0] += int(hit[j])
                    dct[kk][1] += 1
            n1, h1 = n1 + int((n == 1).sum()), h1 + int((hit & (n == 1)).sum())
            if t + 2 <= T:
                m2 = n == 2
                n2, h2 = n2 + int(m2.sum()), h2 + int((self.PUB[rows_S, t + 2] & m2).sum())
            tot, rec = tot + int(hit.sum()), rec + int((hit & (n == 1)).sum())
        # C) trigger price accuracy: clause-1 test at the real next close vs the real notice
        ttp = tfp = tfn = 0
        for t in range(6, T):
            ks = self.keys[t + 1]
            P = self.C[ks, t + 1]
            g = ~np.isnan(P) & ~np.isnan(self.S5[ks, t])
            ks, P = ks[g], P[g]
            pr, act = self.k1(ks, t, P), self.K1[ks, t + 1]
            ttp, tfp, tfn = ttp + int((pr & act).sum()), tfp + int((pr & ~act).sum()), tfn + int((act & ~pr).sum())
        # D) clauses 2/3/4/6 checked on history
        check, rep6, unk7 = {}, [0, 0], 0
        for k, fn_, start in ((2, self.k2, 90), (3, self.k3, 60), (4, self.k4, 6), (6, self.k6, 6), (7, self.k7, 8)):
            a = b = f = 0
            for i in range(start, T + 1):
                ks = self.keys[i]
                P, Vv = self.C[ks, i], self.V[ks, i]
                g = ~np.isnan(P)
                if k > 2:
                    g &= ~np.isnan(Vv) & (Vv != 0)
                if k == 3:
                    g &= ~np.isnan(self.vol59(ks, np.full(len(ks), i)))
                if k in (4, 6):
                    g &= ~np.isnan(self.sh(ks, i))
                if k == 6 and not self.pe_day[i - 1] or k == 7 and not (self.mg_day[i - 1] and self.mg_day[i - 2]):
                    continue
                if k == 7:  # rows whose margin numbers are missing can't be judged: count, don't score
                    kn = self.k7_margin(ks, i)[1]
                    unk7 += int((g & ~kn).sum())
                    g &= kn
                ks, P, Vv = ks[g], P[g], Vv[g]
                pr, ac, anyn = fn_(ks, i, P, Vv), (self.ACT6PB if k == 6 else self.ACT[k])[ks, i], self.ACT[k][ks, i]
                a, b, f = a + int((pr & ac).sum()), b + int((pr & ~anyn).sum()), f + int((ac & ~pr).sum())
                if k == 6:
                    y = pr & self.ACT[6][ks, i - 1]
                    rep6 = [rep6[0] + int((y & anyn).sum()), rep6[1] + int(y.sum())]
            check[k] = [a, b, f]
        check["rep6"] = rep6
        check["unk7"] = unk7
        # E) today's lists
        kt, why = {}, {}
        for code, d, ks, text in self.notices:
            if d == D[T]:
                kt.setdefault(code, set()).update(ks)
                why.setdefault(code, []).extend(split_reasons(text))
        nT, rT = self.need(T)
        n3, _ = self.need(T, most=3)
        now = []
        for c in self.S:
            k = row[c]
            n, rule = int(nT[k]), RULES[rT[k]]
            if n not in (1, 2):
                continue
            run, c10, last = self.run_of(k, T)
            d7 = self.seven_days(rule, k, T, n, last)
            t1 = self.k1_trigger(k, T)
            x = {"code": c, "name": self.names.get(c, ""), "n": n, "rule": rule, "run": run, "c10": c10, "d7": d7,
                 "kt": sorted(kt.get(c, [])), "why": why.get(c, [])}
            x.update({**{q: t1[q] for q in ("close", "up", "dn", "req", "lu", "ld")}, "lt5": t1["close"] < 5}
                     if t1 else {"close": None if math.isnan(self.C[k, T]) else float(self.C[k, T])})
            if not t1 and x["close"]:  # limit prices are still known without clause-1 history
                _, x["lu"], x["ld"] = grid(x["close"])
            # other clauses for the next day
            c0 = float(self.C[k, T])
            x["r"] = runs(c0, lambda g: self.k1(k, T, g))  # exact passing closes, clause 1
            f2 = lambda g: self.k2(k, T + 1, g)
            x["k"] = {"2": {"up": price_range(c0, f2)[0], "r": runs(c0, f2)}}
            met7, known7 = self.k7_margin(k, T + 1)
            if known7 and met7:  # clause 7: margin part already met; the price decides the rest
                f7 = lambda g: self.k7(k, T + 1, g)
                x["k"]["7"] = {"r": runs(c0, f7)}
            for q, fn_ in ((3, self.k3), (4, self.k4), (6, self.k6)):
                v = self.need_vol(q, k, T + 1)
                if v:
                    fq = lambda g, fn_=fn_, v=v: fn_(k, T + 1, g, v)
                    up, dn = price_range(c0, fq)
                    x["k"][str(q)] = {"up": up, "dn": dn, "lots": round(v / 1000), "r": runs(c0, fq)}
            x["k"]["6y"] = bool(self.ACT[6][k, T])
            x["st"] = self.clause_state(k, T, rule, x)
            x["prog"] = self.progress(k, T)
            # official notices in the last 30 trading days: [day, [clauses]]
            hist = {}
            for code_, d_, ks_, _ in self.notices:
                if code_ == c and d_ in self.idx and self.idx[d_] >= T - 29:
                    hist.setdefault(d_, set()).update(ks_)
            x["hist"] = [[d_, sorted(v)] for d_, v in sorted(hist.items())]
            # what the clause-1 estimate is based on, so it can be checked after the close
            im = float(self.IM[k, T]) if not math.isnan(self.IM[k, T]) else None
            pe = float(self.PE[k, T]) if self.HASPE[k, T] and not math.isnan(self.PE[k, T]) else None
            x["basis"] = {"s5": None if math.isnan(self.S5[k, T]) else round(float(self.S5[k, T]), 2),
                          "mk": round(float(self.mk[T]), 2), "im": None if im is None else round(im, 2),
                          "ind": im is not None and not (self.HASPE[k, T] and (pe is None or pe >= self.cfg["pe_ind"])),
                          "c4": None if math.isnan(self.C[k, T - 4]) else float(self.C[k, T - 4])}
            # if put on notice on the forecast day and disposed: start next trading day, 5 days (7 with clause 13)
            fday = next_trading(D[T])
            for _ in range(n - 1):
                fday = next_trading(fday)
            st = next_trading(fday)
            en = st
            for _ in range((7 if d7 else 5) - 1):
                en = next_trading(en)
            x["when"] = {"notice": fday, "start": st, "end": en, "out": next_trading(en)}
            now.append(x)
        # F) disposals still running
        cur, nxt = [], next_trading(D[T])
        for code, pub, reason, measure, period in self.punish:
            m = PERIOD.search(period or "")
            if m and ymd(*m.groups()[3:]) >= nxt:
                end = ymd(*m.groups()[3:])
                cur.append({"code": code, "name": self.names.get(code, ""), "pub": pub, "reason": reason, "end": end,
                            "start": ymd(*m.groups()[:3]), "out": next_trading(end),
                            "left": trading_days_between(nxt, end), "measure": measure,
                            "period": f"{int(m[2])}/{int(m[3])}～{int(m[5])}/{int(m[6])}"})
        cur.sort(key=lambda x: x["pub"], reverse=True)
        cmap = {y["code"]: y for y in cur}
        for x in now:
            x["inDisp"] = x["code"] in cmap
            if x["inDisp"]:  # the current official disposal comes first; a new one overlapping it is up to the exchange
                y = cmap[x["code"]]
                x["curDisp"] = {"start": y["start"], "end": y["end"], "out": y["out"]}
                x["when"]["overlap"] = x["when"]["start"] <= y["end"]
        # G) every stock for the watch list:
        #    [name, n, counted notices in 10 days, run, clauses today, clause-1 up price,
        #     all notices in 10 days (any clause, before or after a disposal), last notice day]
        allnot = {}
        for code, d, ks, _ in self.notices:
            if d in self.idx and self.idx[d] >= T - 9:
                allnot.setdefault(code, set()).add(d)
        last_not = {}
        for code, d, ks, _ in self.notices:
            if d <= D[T] and d > last_not.get(code, ""):
                last_not[code] = d
        allnames = load(os.path.join(RAW, f"names_{self.mkt}.json"), {})
        inS = set(self.S)
        watch = {}
        for c in set(self.px[D[T]]) | inS:
            nm = allnames.get(c) or self.names.get(c, "")
            if c not in inS:
                watch[c] = [nm, 3, 0, 0, [], None, len(allnot.get(c, ())), last_not.get(c)]
                continue
            k = row[c]
            run, c10, _ = self.run_of(k, T)
            t1 = self.k1_trigger(k, T) if n3[k] <= 3 else None
            watch[c] = [nm, int(n3[k]), c10, run, sorted(kt.get(c, [])), t1["up"] if t1 else None,
                        len(allnot.get(c, ())), last_not.get(c)]
        return {"date": D[T], "days": L, "first": D[0], "gaps": self.gaps, "replay": [tp, fp, fn], "clauseCheck": check,
                "replayRange": [D[30], D[T]], "exante": [h1, n1 - h1, tot - rec], "exanteRange": [D[31], D[T]],
                "bt": bt, "byRule": by_rule, "hit1": [h1, n1], "hit2": [h2, n2], "recall": [rec, tot],
                "trigger": [ttp, tfp, tfn], "now": now, "cur": cur, "stats": self.stats(),
                "btFrom": D[30] if L > 30 else None, "watch": watch, "next": nxt, "mkt": round(float(self.mk[T]), 2),
                "missWhy": self.miss_why()}

    # ---------- price moves around disposals ----------
    def stats(self):
        D, idx, C, px = self.D, self.idx, self.C, self.px
        mret = {}
        for i in range(1, self.L):  # market average daily return, stocks in file order
            ks = self.keys[i]
            rs = C[ks, i] / C[ks, i - 1] - 1
            rs = rs[~np.isnan(rs)]
            mret[D[i]] = seqsum(rs) / len(rs) if len(rs) else 0
        def cl(k, i):
            return float(C[k, i]) if 0 <= i < self.L and not math.isnan(C[k, i]) else None
        r = lambda a, b: (a / b - 1) if a and b else None
        ev = []
        for code, pub, reason, measure, period in self.punish:
            t0 = idx.get(pub)
            if t0 is None or t0 < 6:
                continue
            k, m, te = self.row[code], PERIOD.search(period or ""), None
            if m and ymd(*m.groups()[3:]) <= D[-1]:
                te = bisect_right(D, ymd(*m.groups()[3:])) - 1
            o1 = px.get(D[t0 + 1], {}).get(code, [None])[0] if t0 + 1 < self.L else None
            c0, d1 = cl(k, t0), r(cl(k, t0 + 1), cl(k, t0))
            ev.append({"first": "第一次" in measure, "new": pub >= NEW_RULE, "pre5": r(c0, cl(k, t0 - 5)),
                       "o1": r(o1, c0), "d1": d1, "d3": r(cl(k, t0 + 3), c0),
                       "end": r(cl(k, te), c0) if te else None, "a5": r(cl(k, te + 5), c0) if te else None,
                       "a10": r(cl(k, te + 10), c0) if te else None,
                       "x1": d1 - mret[D[t0 + 1]] if d1 is not None else None})
        med = lambda a: round(st.median(a) * 100, 2) if a else None
        win = lambda a: round(sum(x > 0 for x in a) / len(a) * 100, 1) if a else None
        out = {}
        for g, f in {"all": lambda e: True, "first": lambda e: e["first"], "again": lambda e: not e["first"],
                     "old": lambda e: not e["new"], "new": lambda e: e["new"]}.items():
            sub = [e for e in ev if f(e)]
            out[g] = {"n": len(sub)}
            for q in ("pre5", "o1", "d1", "d3", "end", "a5", "a10"):
                vals = [e[q] for e in sub if e[q] is not None]
                out[g][q] = [med(vals), win(vals)]
        o = [e["x1"] for e in ev if not e["new"] and e["x1"] is not None]
        n = [e["x1"] for e in ev if e["new"] and e["x1"] is not None]
        out["excess_d1"] = {"old": med(o), "new": med(n), "p": mwu_p(o, n), "nOld": len(o), "nNew": len(n)}
        return out

    def series(self, days=60):
        """Last 60 closes of every stock + notice days + disposal periods, for the small chart."""
        D = self.D[-days:]
        i0 = self.L - len(D)
        closes = {c: [self.px[d].get(c, [None, None])[1] for d in D] for c in self.px[D[-1]]}
        marks = {}
        for c, d, ks, _ in self.notices:
            if d in self.idx and self.idx[d] >= i0 and c in closes:
                m, j = marks.setdefault(c, {}), self.idx[d] - i0
                m[j] = 1 if 1 in ks or m.get(j) == 1 else 2
        disp = {}
        for c, pub, reason, measure, period in self.punish:
            m = PERIOD.search(period or "")
            if not m or c not in closes:
                continue
            a, b = ymd(*m.groups()[:3]), ymd(*m.groups()[3:])
            if b < D[0] or a > D[-1]:
                continue
            si, ei = bisect_left(D, a), bisect_right(D, b) - 1
            if si <= ei:
                disp.setdefault(c, []).append([si, ei])
        return {"dates": D, "c": closes, "n": {c: [[i, t] for i, t in sorted(m.items())] for c, m in marks.items()}, "d": disp}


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
        ranks[i:j] = [(i + j + 1) / 2] * (j - i)
        i = j
    n1, n2 = len(a), len(b)
    U = sum(r for r, (v, g) in zip(ranks, allv) if g == 0) - n1 * (n1 + 1) / 2
    z = (U - n1 * n2 / 2) / math.sqrt(n1 * n2 * (n1 + n2 + 1) / 12)
    return round(math.erfc(abs(z) / math.sqrt(2)), 4)


def forward_track(out, res, fdir=None):
    """Save today's 1-more list (once per data day: a rerun never changes it);
    score earlier saved lists against what really happened next day."""
    fdir = fdir or os.path.join(ROOT, "data", "forecast")
    os.makedirs(fdir, exist_ok=True)
    f0 = os.path.join(fdir, out["twse"]["date"] + ".json")
    if not os.path.exists(f0) and out["twse"]["date"] == out["tpex"]["date"]:  # both markets on the same day
        with open(f0, "w", encoding="utf-8") as f:
            json.dump({m: sorted(x["code"] for x in out[m]["now"] if x["n"] == 1) for m in res}, f, ensure_ascii=False)
    actual = {}
    for m in res.values():
        for code, pub in m["punish"]:
            actual.setdefault(pub, set()).add(code)
    days = res["twse"]["days"]
    rows = []
    for f in sorted(glob.glob(os.path.join(fdir, "*.json"))):
        d = os.path.basename(f)[:8]
        if d in days and days.index(d) + 1 < len(days):
            nd, fc = days[days.index(d) + 1], load(f)
            codes = fc["twse"] + fc["tpex"]
            rows.append({"date": d, "next": nd, "n": len(codes), "hit": sum(c in actual.get(nd, set()) for c in codes),
                         "missed": sorted(actual.get(nd, set()) - set(codes))})
    return rows


def archive(out, vdir=None):
    """Keep every published candidate list, by the trading day it is for (data/forecast/v2/<day>.json).
    A new version is added only when the list changes, so reruns never rewrite what was published.
    (If the checks fail, the workflow throws away data/forecast, so only published versions stay.)"""
    vdir = vdir or os.path.join(ROOT, "data", "forecast", "v2")
    os.makedirs(vdir, exist_ok=True)
    if out["twse"]["date"] != out["tpex"]["date"]:  # one market's data is late: don't file a mixed list
        return None
    target = out["twse"]["next"]
    lst = [{"m": m, "code": x["code"], "name": x["name"], "n": x["n"], "rule": x["rule"],
            "inDisp": bool(x.get("inDisp"))} for m in ("twse", "tpex") for x in out[m]["now"]]
    lst.sort(key=lambda y: (y["n"], y["m"], y["code"]))
    path = os.path.join(vdir, target + ".json")
    vers = load(path, []) or []
    if not vers or vers[-1]["list"] != lst:
        vers.append({"published": out["generated"], "target": target,
                     "dataDate": {m: out[m]["date"] for m in ("twse", "tpex")}, "list": lst})
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(vers, f, ensure_ascii=False, indent=0)
        os.replace(tmp, path)
    return vers


def live_stats(out, res, vdir=None):
    """Every list we really published ahead of time (archive), scored per market:
    [TP, FP, FN, first day, last day, days]. Stocks already in disposal when predicted are left out."""
    vdir = vdir or os.path.join(ROOT, "data", "forecast", "v2")
    known = min(out[m]["date"] for m in ("twse", "tpex"))
    st = {m: [0, 0, 0, None, None, 0] for m in ("twse", "tpex")}
    for f in sorted(glob.glob(os.path.join(vdir, "*.json"))):
        target = os.path.basename(f)[:8]
        vers = load(f, [])
        if target > known or not vers:
            continue
        last = vers[-1]
        for m in st:
            pub = {c for c, p in res[m]["punish"] if p == target}
            pred = {y["code"] for y in last["list"] if y["m"] == m and y["n"] == 1 and not y.get("inDisp")}
            a = st[m]
            a[0] += len(pred & pub); a[1] += len(pred - pub); a[2] += len(pub - pred)
            a[3] = a[3] or target; a[4] = target; a[5] += 1
    return st


def verify(out, res, vdir=None):
    """Last trading day's check: the list published for it vs the official disposals that day.
    Uses the newest target day whose disposals are already known in both markets."""
    vdir = vdir or os.path.join(ROOT, "data", "forecast", "v2")
    known = min(out[m]["date"] for m in ("twse", "tpex"))
    files = sorted(f for f in glob.glob(os.path.join(vdir, "*.json")) if os.path.basename(f)[:8] <= known)
    if not files:
        return None
    vers = load(files[-1], [])
    if not vers:
        return None
    target, last = vers[-1]["target"], vers[-1]
    pub = {(m, c) for m in res for c, p in res[m]["punish"] if p == target}
    rows = []
    for y in last["list"]:
        if y["n"] != 1:
            continue
        hit = (y["m"], y["code"]) in pub
        r = {**y, "res": "hit" if hit else "inDisp" if y["inDisp"] else "miss"}
        if r["res"] == "miss":
            r["why"] = ((out[y["m"]].get("missWhy") or {}).get(target) or {}).get(y["code"], "")
        rows.append(r)
    n2 = {(y["m"], y["code"]) for y in last["list"] if y["n"] == 2}
    names = {(m, c): (out[m]["watch"].get(c) or [""])[0] for m, c in pub}
    missed = [{"m": m, "code": c, "name": names[(m, c)], "was2": (m, c) in n2}
              for m, c in sorted(pub) if not any(r["m"] == m and r["code"] == c for r in rows)]
    return {"target": target, "versions": [[v["published"], sum(y["n"] == 1 for y in v["list"])] for v in vers],
            "dataDate": last["dataDate"], "rows": rows, "missed": missed, "legacy": bool(last.get("legacy"))}


def official_check(out):
    oc, res = load(os.path.join(RAW, "official_candidates.json"), {}), {}
    for m in ("twse", "tpex"):
        mm = re.search(r"(\d+)年(\d+)月(\d+)日", oc.get(m + "_title") or "")
        # TPEx title has no date: use the latest date written in the rows
        ds = [ymd(*mm.groups())] if mm else [ymd(*x) for r in oc.get(m, []) for x in re.findall(r"(\d+)年(\d+)月(\d+)日", str(r[-1]))]
        odate = max(ds) if ds else None
        off = sorted({r[0] for r in oc.get(m, []) if re.fullmatch(r"\d{4}", str(r[0]))})
        mine = sorted(x["code"] for x in out[m]["now"] if x["n"] == 1)
        res[m] = {"officialDate": odate, "official": off, "mine": mine, "same": off == mine,
                  "fresh": odate == out[m]["date"] if odate else None}
    return res


def build(m):
    """Everything for one market."""
    t0 = dt.datetime.now()
    M = Market(m)
    out = M.run()
    cov = (f"{m}: days {M.D[0]}..{M.D[-1]} ({M.L}), stocks {len(M.codes)}, notices {len(M.notices)}, "
           f"disposals {len(M.punish)}, price gaps {M.gaps['px'] or 'none'}, PE gaps {M.gaps['pe'] or 'none'}, "
           f"industry {'ok' if not np.isnan(M.IPB).all() else 'MISSING'}, {(dt.datetime.now() - t0).total_seconds():.1f}s")
    return {"out": out, "series": M.series(), "punish": [(c, p) for c, p, *_ in M.punish], "days": sorted(M.px), "cov": cov}


def stamp_ui():
    """Write a short hash of docs/index.html into the page itself and return it.
    data.json carries the same hash, so an old cached page can tell it is old and reload."""
    import hashlib
    p = os.path.join(ROOT, "docs", "index.html")
    with open(p, encoding="utf-8") as f:
        page = f.read()
    blank = re.sub(r"const UI='[0-9a-f]*'", "const UI=''", page)
    h = hashlib.sha1(blank.encode("utf-8")).hexdigest()[:8]
    new = blank.replace("const UI=''", f"const UI='{h}'", 1)
    if new != page:
        with open(p, "w", encoding="utf-8") as f:
            f.write(new)
    return h


def main():
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor
    # the two markets are independent: run them side by side ("spawn" = clean new processes, no fork issues)
    with ProcessPoolExecutor(2, mp_context=mp.get_context("spawn")) as ex:
        res = dict(zip(("twse", "tpex"), ex.map(build, ("twse", "tpex"))))
    out = {"generated": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
           **{m: res[m]["out"] for m in res}}
    out["official"] = official_check(out)
    out["ui"] = stamp_ui()
    out["forward"] = forward_track(out, res)
    archive(out)
    out["verify"] = verify(out, res)
    out["live"] = live_stats(out, res)
    os.makedirs(os.path.join(ROOT, "docs"), exist_ok=True)
    for name, obj in (("data.json", out), ("series.json", {m: res[m]["series"] for m in res})):
        with open(os.path.join(ROOT, "docs", name), "wb") as f:
            f.write(orjson.dumps(obj, option=orjson.OPT_NON_STR_KEYS | orjson.OPT_SERIALIZE_NUMPY))  # big files: fast writer
    for m in res:
        print(res[m]["cov"])  # data coverage: read this first when something looks wrong
    for m in res:
        o = out[m]
        print(m, o["date"], "replay", o["replay"], "hit1", o["hit1"], "trigger", o["trigger"],
              "now1", [x["code"] for x in o["now"] if x["n"] == 1])
    print("official", json.dumps(out["official"], ensure_ascii=False))


if __name__ == "__main__":
    main()
