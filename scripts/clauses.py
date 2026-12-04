"""Clauses 2, 3, 4, 6 of the attention rules (第二、三、四、六款).

Each check works on one stock for one day i, with a given close P and volume V
(shares). Only data before day i is used, so the same check is used to
validate history (real P, V) and to predict the next day (try many P).
"""
import engine as e

# thresholds per market, from the official rules and checked against notices
CFG = {
    "twse": {"k2": [(30, 100), (60, 130), (90, 160)], "k34_pct": 25, "k3_mult": 5, "k3_mkt": 4,
             "k4_turn": 10, "k4_mkt": 5, "k6_pe": 60, "k6_pb": 6, "k6_turn": 5, "k6_lots": 3000},
    "tpex": {"k2": [(30, 100), (60, 140), (90, 160)], "k34_pct": 27, "k3_mult": 5, "k3_mkt": 4,
             "k4_turn": 5, "k4_mkt": 3, "k6_pe": 65, "k6_pb": 4, "k6_turn": 5, "k6_lots": 0},
}


class Ctx:
    """Per-market data with fast lookups."""

    def __init__(self, mkt, px, D, notices, punish, shares=None, pe=None):
        self.mkt, self.px, self.D, self.cfg = mkt, px, D, CFG[mkt]
        self.idx = {d: i for i, d in enumerate(D)}
        self.shares = shares or {}
        self.pe = pe or {}
        self.k1 = {}
        for c, d, ks, *_ in notices:
            if 1 in ks and d in self.idx:
                self.k1.setdefault(c, set()).add(self.idx[d])
        self._vcum = {}  # running volume sums per stock (see vol59)
        self.mk6 = {}    # market average 6-day cumulative %
        self.mmult = {}  # market average volume multiple vs 60-day mean
        self.mturn = {}  # market average turnover %
        self.mpe, self.mpb = {}, {}  # market PE/PB weighted by issued shares
        for i in range(len(D)):
            self._market(i)
            self._valuation(i)

    def c(self, i, code):
        return e.close(self.px, self.D, i, code)

    def v(self, i, code):
        if i < 0 or i >= len(self.D):
            return None
        r = self.px.get(self.D[i], {}).get(code)
        return r[2] if r and len(r) > 2 else None

    def sh(self, i, code):
        r = self.px.get(self.D[i], {}).get(code) if 0 <= i < len(self.D) else None
        if r and len(r) > 3 and r[3]:
            return r[3]
        return self.shares.get(code)

    def s5(self, i, code):
        """Sum of the 5 daily % changes before day i (days i-5..i-1)."""
        return e.s5_of(self.px, self.D, i - 1, code)

    def vol59(self, i, code):
        """Sum of volume over the 59 days before day i (None if any day is missing).
        Uses running sums per stock: much faster than adding 59 numbers each time."""
        if i - 59 < 0:
            return None
        cs = self._vcum.get(code)
        if cs is None:
            tot, cnt, acc_t, acc_c = [0.0], [0], 0.0, 0
            for k in range(len(self.D)):
                x = self.v(k, code)
                if x is not None:
                    acc_t += x
                    acc_c += 1
                tot.append(acc_t)
                cnt.append(acc_c)
            cs = self._vcum[code] = (tot, cnt)
        tot, cnt = cs
        lo, hi = i - 59, min(i, len(self.D))
        if hi - lo < 59 or cnt[hi] - cnt[lo] < 59:
            return None
        return tot[hi] - tot[lo]

    def _market(self, i):
        d = self.D[i]
        s6 = mult = turn = 0.0
        n6 = nm = nt = 0
        for code, r in self.px.get(d, {}).items():
            s5 = self.s5(i, code)
            prev = self.c(i - 1, code)
            if s5 is not None and r[1] and prev:
                s6 += s5 + (r[1] / prev - 1) * 100
                n6 += 1
            if len(r) > 2 and r[2]:
                v59 = self.vol59(i, code) if i >= 59 else None
                if v59:
                    mult += r[2] / ((v59 + r[2]) / 60)
                    nm += 1
                sh = self.sh(i, code)
                if sh:
                    turn += r[2] / sh * 100
                    nt += 1
        self.mk6[i] = s6 / n6 if n6 else 0
        self.mmult[i] = mult / nm if nm else 1
        self.mturn[i] = turn / nt if nt else 0

    def _valuation(self, i):
        pe = self.pe.get(self.D[i], {})
        spe = spb = wpe = wpb = 0.0
        for code, (a, b) in pe.items():
            sh = self.sh(i, code)
            if not sh:
                continue
            if a and a > 0:
                spe += a * sh
                wpe += sh
            if b and b > 0:
                spb += b * sh
                wpb += sh
        self.mpe[i] = spe / wpe if wpe else None
        self.mpb[i] = spb / wpb if wpb else None

    def val(self, i, code, P):
        """PE and PB on day i at close P, scaled from the day before (same EPS / book value)."""
        r = self.pe.get(self.D[i - 1], {}).get(code) if i - 1 < len(self.D) else None
        c0 = self.c(i - 1, code)
        if not r or not c0:
            return None, None
        pe = r[0] * P / c0 if r[0] else None   # None: negative or no earnings
        pb = r[1] * P / c0 if r[1] else None
        return pe, pb

    def k6(self, i, code, P, V):
        """Clause 6 base part: high PE (or loss), high PB, enough turnover.
        The extra part (PB vs industry, or one broker/investor buying a lot) is not checked."""
        # the "2x market average" parts are left out: our averages did not match
        # the official ones, and without them 97-100% of real cases are still found
        cfg = self.cfg
        pe, pb = self.val(i, code, P)
        if pb is None or not V:
            return False
        if not (pe is None or pe >= cfg["k6_pe"]) or pb < cfg["k6_pb"]:
            return False
        sh = self.sh(i, code) or self.sh(i - 1, code)
        if not sh or V / sh * 100 < cfg["k6_turn"] or V < cfg["k6_lots"] * 1000:
            return False
        return True

    def need6(self, i, code):
        sh = self.sh(i - 1, code)
        if not sh:
            return None
        return max(self.cfg["k6_turn"] / 100 * sh, self.cfg["k6_lots"] * 1000)

    # ---- shared pieces ----
    def s6(self, i, code, P):
        s5, prev = self.s5(i, code), self.c(i - 1, code)
        if s5 is None or not prev:
            return None
        return s5 + e.tr2((P / prev - 1) * 100)

    def big_move(self, i, code, P, pct):
        """6-day move over pct and at least 20 points away from the market average."""
        s = self.s6(i, code, P)
        return s is not None and abs(s) > pct and abs(s - self.mk6.get(i - 1, 0)) >= 20

    # ---- clauses ----
    def k2(self, i, code, P, V=None):
        prev = self.c(i - 1, code)
        if not prev or P <= prev or P < 5:
            return False
        hit = any(self.c(i - w + 1, code) and (P / self.c(i - w + 1, code) - 1) * 100 > th for w, th in self.cfg["k2"])
        if hit and any(i - 29 <= j < i for j in self.k1.get(code, ())):
            # already flagged by clause 1 in 30 days: needs a big 6-day move too
            s = self.s6(i, code, P)
            if s is None or s <= 25 or s - self.mk6.get(i - 1, 0) < 20:
                return False
        return hit

    def k3(self, i, code, P, V):
        v59 = self.vol59(i, code)
        if not V or not v59 or not self.big_move(i, code, P, self.cfg["k34_pct"]):
            return False
        mult = V / ((v59 + V) / 60)
        return mult >= self.cfg["k3_mult"] and mult - self.mmult.get(i - 1, 1) >= self.cfg["k3_mkt"]

    def k4(self, i, code, P, V):
        sh = self.sh(i, code) or self.sh(i - 1, code)
        if not V or not sh or not self.big_move(i, code, P, self.cfg["k34_pct"]):
            return False
        t = V / sh * 100
        return t >= self.cfg["k4_turn"] and t - self.mturn.get(i - 1, 0) >= self.cfg["k4_mkt"]

    # ---- what is needed tomorrow ----
    def need3(self, i, code):
        """Volume (shares) needed for clause 3 on day i."""
        v59 = self.vol59(i, code)
        if not v59:
            return None
        m = max(self.cfg["k3_mult"], self.mmult.get(i - 1, 1) + self.cfg["k3_mkt"])
        # V >= m * (v59 + V) / 60  ->  V >= m * v59 / (60 - m)
        return m * v59 / (60 - m) if m < 60 else None

    def need4(self, i, code):
        sh = self.sh(i - 1, code)
        if not sh:
            return None
        t = max(self.cfg["k4_turn"], self.mturn.get(i - 1, 0) + self.cfg["k4_mkt"])
        return t / 100 * sh

    def price_range(self, i, code, fn, V=None):
        """Trigger prices for day i: (up, dn).
        up = lowest close at or above the flat-close block that passes; dn = highest close below it that passes."""
        c0 = self.c(i - 1, code)
        if not c0:
            return None, None
        lu, ld = e.rt(c0 * 1.1, True), e.rt(c0 * 0.9, False)
        ticks, p = [], ld
        while p <= lu + 1e-9:
            ticks.append(p)
            p = round(p + e.tick(p), 2)
        ok = [fn(i, code, q, V) for q in ticks]
        k0 = min(range(len(ticks)), key=lambda k: abs(ticks[k] - c0))
        up = dn = None
        if ok[k0]:
            k = k0
            while k > 0 and ok[k - 1]:
                k -= 1
            up, low = ticks[k], k
        else:
            k = next((k for k in range(k0, len(ticks)) if ok[k]), None)
            up, low = (ticks[k] if k is not None else None), k0
        k = next((k for k in range(low - 1, -1, -1) if ok[k]), None)
        dn = ticks[k] if k is not None else None
        return up, dn
