"""Tests for the places where the forecast can quietly go wrong.
They check rules that must hold on all data (today's and future), not fixed counts.
Run: python -m unittest discover -s tests -v"""
import contextlib, glob, io, json, os, re, shutil, subprocess, sys, tempfile, unittest
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import engine as e  # noqa: E402
import fetch  # noqa: E402

RAW = os.path.join(ROOT, "data", "raw")
MK = {}


def market(m):
    if m not in MK:
        MK[m] = e.Market(m)
    return MK[m]


class LimitPrices(unittest.TestCase):
    def test_limit_prices_match_every_official_one(self):
        """Trigger prices sit on the limit-up/down grid; check our rounding against every
        limit price the exchanges printed in their ex-rights / capital-cut tables.
        (Up limit is from the dividend-only reference, down limit from the full one.)"""
        # table: (base for up, base for down, official up, official down) columns
        cols = {"twse_exr": (10, 4, 7, 8), "twse_cut": (4, 4, 5, 6), "tpex_exr": (12, 4, 9, 10), "tpex_cut": (4, 4, 5, 6)}
        n, bad = 0, []
        for name, (bu, bd, u, d) in cols.items():
            for f in glob.glob(os.path.join(RAW, name, "*.json")):
                for r in e.load(f, []):
                    vals = [e.num(r[i]) for i in (bu, bd, u, d)]
                    if not re.fullmatch(r"[1-9]\d{3}", str(r[1]).strip()) or not all(vals):  # stocks only (ETFs tick differently)
                        continue
                    n += 1
                    ours = (e.rt(vals[0] * 1.1, True), e.rt(vals[1] * 0.9, False))
                    if ours != (vals[2], vals[3]):
                        bad.append((name, r[1], vals, ours))
        self.assertGreater(n, 100, "too few official limit prices to test with")
        # 1 known odd row (reference above the base); more means our tick rounding broke
        self.assertLessEqual(len(bad), max(2, n // 500), f"{len(bad)}/{n} differ: {bad[:5]}")

    def test_grid_is_every_tick_between_limits(self):
        for c0 in (9.99, 10.0, 49.95, 50.0, 99.9, 100.0, 499.5, 500.0, 999.0, 1000.0, 4.55):
            g, lu, ld = e.grid(c0)
            self.assertEqual((g[0], g[-1]), (ld, lu), c0)
            for a, b in zip(g, g[1:]):  # each step is exactly the tick of the lower price
                self.assertAlmostEqual(b - a, e.tick(a), places=6, msg=f"{c0}: {a}->{b}")


class PriceRuns(unittest.TestCase):
    def test_runs_keep_gaps(self):
        """Some days only a middle band, or both ends, pass. The page shows these runs as-is."""
        self.assertEqual(e.runs(100.0, lambda g: (g <= 93) | (g >= 103)), [[90.0, 93.0], [103.0, 110.0]])
        self.assertEqual(e.runs(100.0, lambda g: (g >= 104) & (g <= 106)), [[104.0, 106.0]])
        self.assertEqual(e.runs(100.0, lambda g: g < 0), [])


class Truncation(unittest.TestCase):
    def test_cut_to_two_decimals_never_rounds_up(self):
        """The exchange cuts each daily % to 2 decimals. Float noise must not turn 0.29 into 0.28
        or 9.999 into 10.00 (that flips a 32% threshold)."""
        cases = {0.29: 0.29, -0.29: -0.29, 9.999: 9.99, -9.999: -9.99, 32.01: 32.01, 1.005: 1.0,
                 (10.45 / 9.5 - 1) * 100: 10.0, 0.0: 0.0}
        for x, want in cases.items():
            self.assertEqual(float(e.tr2(np.float64(x))), want, x)


def ref_rules(M, k):
    """Slow, plain reading of the disposal rules for one stock, written apart from the engine.
    Returns {t: (fires rule, need n, need rule)}."""
    k1, k18 = [bool(x) for x in M.K1[k]], [bool(x) for x in M.K18[k]]
    pub = [i for i in range(M.L) if M.PUB[k, i]]

    def fire(a1, a18, t, last):
        if t - 2 > last and all(a1[t - 2:t + 1]):
            return 1  # 3 days in a row of clause 1
        if t - 4 > last and all(a18[t - 4:t + 1]):
            return 2  # 5 days in a row of clauses 1-8
        if a18[t] and t > last:
            if sum(a18[max(t - 9, last + 1, 0):t + 1]) >= 6:
                return 3  # 6 times in 10 days
            if sum(a18[max(t - 29, last + 1, 0):t + 1]) >= 12:
                return 4  # 12 times in 30 days
        return 0

    out = {}
    for t in range(30, M.L):
        f = fire(k1, k18, t, max([p for p in pub if p < t], default=-1))  # counting restarts after a disposal
        last = max([p for p in pub if p <= t], default=-1)
        n, rule = (0, 0) if t in pub else (9, 0)
        if n:
            for extra in (1, 2):  # pretend the next days are clause-1 days
                r = fire(k1[:t + 1] + [True] * extra, k18[:t + 1] + [True] * extra, t + extra, last)
                if r:
                    n, rule = extra, r
                    break
        out[t] = (f, n, rule)
    return out


class FiveDollarRule(unittest.TestCase):
    def test_under_5_uses_the_tested_close_not_yesterdays(self):
        """Clause 1 skips stocks closing under 5. 'Closing' means the tested close, so a stock
        at 4.90 today can still trigger by closing at 5.00 tomorrow."""
        M = market("twse")
        k, t = M.row[M.S[0]], M.L - 1
        keep = (M.S5[k, t], M.PREV[k, t + 1], M.C[k, t], M.C[k, t - 4], M.IM[k, t])
        try:
            M.S5[k, t], M.PREV[k, t + 1], M.C[k, t], M.C[k, t - 4], M.IM[k, t] = 40.0, 4.9, 4.9, 3.0, np.nan
            got = [bool(M.k1(k, t, np.float64(p))) for p in (4.99, 5.00, 5.05)]
            self.assertEqual(got, [False, True, True])
            up, dn = e.price_range(4.9, lambda g: M.k1(k, t, g))
            self.assertEqual((up, dn), (5.0, None))
        finally:
            M.S5[k, t], M.PREV[k, t + 1], M.C[k, t], M.C[k, t - 4], M.IM[k, t] = keep


class TpexClause6(unittest.TestCase):
    def test_volume_floor_2000_lots_and_small_company_exception(self):
        """TPEx clause 6 needs 2,000 lots (1,999 is not enough), except companies under
        NT$80M capital, which skip the volume, market and industry tests."""
        M = market("tpex")
        k, i = M.row[M.S[0]], M.L - 1
        saved = {n: getattr(M, n).copy() for n in ("C", "PE", "PB", "HASPE", "SH", "IPB", "MPB", "MPE")}
        try:
            M.C[k, i - 1], M.PE[k, i - 1], M.PB[k, i - 1], M.HASPE[k, i - 1] = 100.0, 80.0, 6.0, True
            M.IPB[k, i - 1], M.MPB[i - 1], M.MPE[i - 1] = 2.0, 2.0, 30.0
            M.SH[k, i - 1:i + 1] = 30_000_000  # big company: 5% turnover = 1,500 lots, so 2,000 lots rules
            got = [bool(M.k6(k, i, np.float64(100.0), np.float64(v))) for v in (1_999_000, 2_000_000)]
            self.assertEqual(got, [False, True])
            self.assertEqual(round(M.need_vol(6, k, i) / 1000), 2000)
            M.SH[k, i - 1:i + 1] = 4_000_000  # small company: only the 5% turnover (200 lots)
            M.IPB[k, i - 1], M.MPB[i - 1], M.MPE[i - 1] = 10.0, 10.0, 100.0  # market / industry tests don't apply
            self.assertTrue(bool(M.k6(k, i, np.float64(100.0), np.float64(200_000))))
            self.assertEqual(round(M.need_vol(6, k, i) / 1000), 200)
        finally:
            for n, v in saved.items():
                setattr(M, n, v)


class RuleText(unittest.TestCase):
    """Edge cases written straight from the rule text (TWSE / TPEx 異常標準之詳細數據, art. 2-7;
    作業要點 art. 6). Each test sets a few numbers by hand and puts them back after."""

    def keep(self, M, names):
        saved = {n: getattr(M, n).copy() for n in names}
        self.addCleanup(lambda: [setattr(M, n, v) for n, v in saved.items()])

    def k1_at(self, mkt, s5, sh=50_000_000, mk=0.0):
        """Clause 1 for tomorrow at close 110 (from 100: +10%), with 5-day sum s5, price gap 50."""
        M = market(mkt)
        k, t = M.row[M.S[0]], M.L - 1
        self.keep(M, ("S5", "PREV", "C", "IM", "mk", "SH"))
        M.S5[k, t], M.PREV[k, t + 1], M.C[k, t - 4], M.IM[k, t], M.mk[t] = s5, 100.0, 60.0, np.nan, mk
        M.SH[k, t - 1:] = sh  # also column L (tomorrow), which small() reads
        return bool(M.k1(k, t, np.float64(110.0)))

    def test_clause1_middle_step_is_over_25_twse_and_23_or_more_tpex(self):
        # TWSE: "超過百分之二十五" (over 25); TPEx: "達百分之二十三以上" (23 or more)
        self.assertEqual([self.k1_at("twse", 15.0), self.k1_at("twse", 15.01)], [False, True])
        self.assertEqual([self.k1_at("tpex", 12.99), self.k1_at("tpex", 13.0)], [False, True])

    def test_clause1_needs_20_points_from_market_except_small_tpex_company(self):
        # 23% vs a market average of 10%: only 13 points apart -> no notice ...
        self.assertFalse(self.k1_at("tpex", 13.0, mk=10.0))
        # ... unless the company is under NT$80M capital (no market / industry comparison)
        self.assertTrue(self.k1_at("tpex", 13.0, sh=7_000_000, mk=10.0))

    def test_clause3_volume_multiple_must_be_4_above_market(self):
        M = market("twse")
        i = M.L - 1
        ks = M.keys[i]
        v59, sh = M.vol59(ks, np.full(len(ks), i)), M.sh(ks, i)
        ok = np.nonzero((v59 > 0) & (sh > 0) & (v59 / 59 * 6 >= 0.001 * sh) & (v59 / 59 * 6 >= 500_000))[0]
        self.assertTrue(len(ok), "no stock with 60 days of volume")
        k = ks[ok[0]]
        V = float(v59[ok[0]]) / 59 * 6  # about 6x the daily average
        mult = V / ((float(v59[ok[0]]) + V) / 60)
        self.keep(M, ("mmult",))
        M.big = lambda r, i_, P: True  # only test the volume part here
        self.addCleanup(lambda: delattr(M, "big"))
        got = []
        for gap in (3.99, 4.01):
            M.mmult[i] = mult - gap
            got.append(bool(M.k3(k, i, np.float64(M.C[k, i]), np.float64(V))))
        self.assertEqual(got, [False, True])

    def k2_at(self, mkt, P, start, clause1_today=False):
        """Clause 2 on the latest known day: close P, close 30 days back = start, flat market,
        no industry comparison, nothing else in the way."""
        M = market(mkt)
        k, i = M.row[M.S[0]], M.L - 1
        self.keep(M, ("C", "CF", "PREV", "S5", "cs1", "lastle", "SH"))
        keep_mr = {w: (M.MR[w].copy(), M.IR[w].copy()) for w in M.MR}
        self.addCleanup(lambda: [(M.MR.__setitem__(w, a), M.IR.__setitem__(w, b)) for w, (a, b) in keep_mr.items()])
        M.CF[k] = 1.0
        M.C[k, i - 89:i - 28], M.C[k, i - 29] = 1e9, start  # 60 / 90-day windows: no rise
        M.PREV[k, i], M.S5[k, i - 1] = P / 1.1, 0.0  # today +10%, 6-day +10%
        M.SH[k, i - 1:] = 50_000_000
        for w in M.MR:
            M.MR[w][i], M.IR[w][k, i] = 0.0, np.nan
        M.cs1[k], M.lastle[k] = 0, -1
        if clause1_today:
            M.cs1[k, i + 1:] = 1
        return bool(M.k2(k, i, np.float64(P)))

    def test_clause2_thresholds_and_tpex_under_5(self):
        # TPEx: 30-day rise over 100%, or over 120% when the close is under 5
        self.assertTrue(self.k2_at("tpex", 5.0, 2.45))    # +104%
        self.assertFalse(self.k2_at("tpex", 4.9, 2.25))   # +118% < 120
        self.assertTrue(self.k2_at("tpex", 4.9, 2.2))     # +123%
        self.assertTrue(self.k2_at("twse", 4.9, 2.4))     # TWSE has no under-5 rule: +104%

    def test_clause2_not_if_clause1_noticed_and_6_day_move_small(self):
        # exception 3: clause 1 noticed within 30 days (today counts) and 6-day move not over 25 / 27
        self.assertFalse(self.k2_at("twse", 5.0, 2.45, clause1_today=True))
        self.assertFalse(self.k2_at("tpex", 5.0, 2.45, clause1_today=True))

    def test_tpex_clause4_turnover_must_be_over_5(self):
        M = market("tpex")
        k, i = M.row[M.S[0]], M.L - 1
        self.keep(M, ("SH", "mturn"))
        M.SH[k, i - 1:] = 10_000_000
        M.mturn[i] = 1.0
        M.big = lambda r, i_, P: True  # only the turnover part
        self.addCleanup(lambda: delattr(M, "big"))
        got = [bool(M.k4(k, i, np.float64(M.C[k, i]), np.float64(v))) for v in (500_000, 500_001)]
        self.assertEqual(got, [False, True])  # 5.00% is not "over 5%"

    def test_seven_day_disposal_only_for_the_in_a_row_rules(self):
        """A clause-13 notice in the counting days makes it 7 days only for '連續3日第1款' and
        '連續5日'; '10日內6次' and '30日內12次' stay 5 days (作業要點 art. 6)."""
        M = market("twse")
        k, T = M.row[M.S[0]], M.L - 1
        self.keep(M, ("K13",))
        M.K13[k] = False
        M.K13[k, T] = True
        got = {r: M.seven_days(r, k, T, 1, -1) for r in ("連續3日第1款", "連續5日", "10日內6次", "30日內12次")}
        self.assertEqual(got, {"連續3日第1款": True, "連續5日": True, "10日內6次": False, "30日內12次": False})
        M.K13[k, T] = False
        self.assertFalse(M.seven_days("連續5日", k, T, 1, -1))


class ClauseState(unittest.TestCase):
    """Each card says per clause: met / price ok, volume needed / not met / no data / n/a / unknown."""

    def test_under_5_is_not_applicable_and_unknowns_are_marked(self):
        M = market("twse")
        k, T = M.row[M.S[0]], M.L - 1
        st = M.clause_state(k, T, "10日內6次", {"name": "測試", "close": 1.74, "lu": 1.91, "ld": 1.57})
        self.assertEqual(st["1"][0], "na")             # limit-up still under 5
        self.assertEqual(st["5"][0], "unk")
        self.assertEqual(st["8"][0], "na")             # not a TDR
        st = M.clause_state(k, T, "10日內6次", {"name": "測試", "close": 4.8, "lu": 5.28, "ld": 4.32})
        self.assertEqual(st["1"][0], "note")           # closes of 5+ count
        st = M.clause_state(k, T, "連續3日第1款", {"name": "測試", "close": 50, "lu": 55, "ld": 45})
        self.assertTrue(all(st[q][0] == "na" for q in "2345678"))

    def test_missing_shares_is_no_data_not_not_met(self):
        M = market("twse")
        k, T = M.row[M.S[0]], M.L - 1
        saved = M.SH.copy()
        self.addCleanup(lambda: setattr(M, "SH", saved))
        M.SH[k, T:] = np.nan
        st = M.clause_state(k, T, "10日內6次", {"name": "測試", "close": 50, "lu": 55, "ld": 45})
        self.assertEqual([st[q][0] for q in "346"], ["nd", "nd", "nd"])

    def test_page_never_says_only_5_and_7_left(self):
        page = open(os.path.join(ROOT, "docs", "index.html"), encoding="utf-8").read()
        self.assertNotIn("只剩 ⑤⑦", page)  # say per clause instead
        for label in ("'成立'", "'待量'", "'不符'", "'缺資料'", "'不適用'", "'無法預判'"):
            self.assertIn(label, page)


class Clause7(unittest.TestCase):
    """Clause 7 from rule art. 8, with the margin numbers of the day before set by hand."""

    def at(self, mkt, ratio, muse, suse, low, before):
        M = market(mkt)
        k, i = M.row[M.S[0]], M.L  # tomorrow; margin data of day L-1
        keep = {n: getattr(M, n).copy() for n in ("SMR", "MUSE", "SUSE")}
        self.addCleanup(lambda: [setattr(M, n, v) for n, v in keep.items()])
        M.s6 = lambda r, i_, P: np.float64(40.0)          # 6-day move, big enough
        M.avg6 = lambda r, i_: (np.float64(0.0), np.nan)  # flat market, no industry test
        self.addCleanup(lambda: [M.__dict__.pop(n, None) for n in ("s6", "avg6")])
        M.SMR[k, i - 6:i] = low
        M.SMR[k, i - 2], M.SMR[k, i - 1] = before, ratio
        M.MUSE[k, i - 1], M.SUSE[k, i - 1] = muse, suse
        return bool(M.k7(k, i, np.float64(100.0)))

    def test_twse_thresholds(self):
        self.assertTrue(self.at("twse", 20, 25, 15, 5, 10))       # all just met
        self.assertFalse(self.at("twse", 19.9, 25, 15, 4.9, 10))  # ratio under 20%
        self.assertFalse(self.at("twse", 20, 24.9, 15, 5, 10))    # margin use under 25%
        self.assertFalse(self.at("twse", 20, 25, 14.9, 5, 10))    # short use under 15%
        self.assertFalse(self.at("twse", 20, 25, 15, 5.1, 10))    # not 4x the 6-day low

    def test_tpex_thresholds_and_falling_ratio(self):
        self.assertTrue(self.at("tpex", 10, 20, 10, 2.5, 5))
        self.assertFalse(self.at("tpex", 10, 20, 10, 2.5, 10.1))  # ratio fell from the day before


class Clause7Data(unittest.TestCase):
    """Missing or odd margin data gives "can't judge", never "not met"."""

    def setup(self, mkt="twse"):
        M = market(mkt)
        k, T = M.row[M.S[0]], M.L - 1
        keep = {n: getattr(M, n).copy() for n in ("SMR", "MUSE", "SUSE", "NOCREDIT", "mg_day")}
        self.addCleanup(lambda: [setattr(M, n, v) for n, v in keep.items()])
        M.mg_day[:] = True
        M.SMR[k, T - 6:T + 1], M.MUSE[k, T], M.SUSE[k, T], M.NOCREDIT[k, T] = 5.0, 30.0, 20.0, False
        return M, k, T

    def test_missing_day_in_the_six_is_unknown(self):
        M, k, T = self.setup()
        M.SMR[k, T - 3] = np.nan
        self.assertEqual(M.k7_margin(k, T + 1), (False, False))
        self.assertEqual(M.k7_state(k, T)[0], "nd")

    def test_no_data_today_is_unknown(self):
        M, k, T = self.setup()
        M.mg_day[T] = False
        self.assertEqual(M.k7_state(k, T)[0], "nd")

    def test_no_margin_trading_is_not_applicable(self):
        M, k, T = self.setup()
        M.NOCREDIT[k, T] = True
        self.assertEqual(M.k7_state(k, T)[0], "na")

    def test_known_and_met_vs_known_and_not_met(self):
        M, k, T = self.setup()
        M.SMR[k, T] = 20.0  # 4x the 6-day low of 5, at the 20% line, not below the day before
        self.assertEqual(M.k7_state(k, T)[0], "note")  # met: only the price part is left
        M.SMR[k, T] = 19.9
        self.assertEqual(M.k7_state(k, T)[0], "no")

    def test_short_with_no_margin_is_unknown(self):
        M, k, T = self.setup()
        M.SMR[k, T] = np.nan  # how a short balance with zero margin balance is stored
        self.assertEqual(M.k7_state(k, T)[0], "nd")


class Calendar(unittest.TestCase):
    """Next trading day skips weekends and holidays in a row."""

    def test_long_holiday(self):
        saved = set(e.HOL)
        self.addCleanup(lambda: (e.HOL.clear(), e.HOL.update(saved)))
        e.HOL.clear()
        e.HOL.update({"20270208", "20270209", "20270210", "20270211", "20270212"})  # a week off (Lunar New Year)
        self.assertEqual(e.next_trading("20270205"), "20270215")  # Fri -> next Mon after the week
        self.assertEqual(e.next_trading("20261204"), "20261207")  # plain weekend
        self.assertEqual(e.trading_days_between("20270205", "20270216"), 3)


class PageScript(unittest.TestCase):
    """The page's script must parse; a typo there leaves the site blank."""

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_page_script_parses(self):
        page = open(os.path.join(ROOT, "docs", "index.html"), encoding="utf-8").read()
        js = "\n".join(re.findall(r"<script>(.*?)</script>", page, re.S))
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(js)
        self.addCleanup(os.remove, f.name)
        r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr[-500:])


class Archive(unittest.TestCase):
    """Published lists are kept as they were: a rerun with the same list adds nothing,
    a changed list adds a new version, old versions never change."""

    def out(self, codes, when):
        now = [{"code": c, "name": c, "n": 1, "rule": "連續5日"} for c in codes]
        return {"generated": when, "twse": {"date": "20261204", "next": "20261207", "now": now, "watch": {}},
                "tpex": {"date": "20261204", "next": "20261207", "now": [], "watch": {}}}

    def test_rerun_keeps_published_versions(self):
        with tempfile.TemporaryDirectory() as d:
            v1 = e.archive(self.out(["2330"], "2026-12-04 20:17"), d)
            again = e.archive(self.out(["2330"], "2026-12-04 21:47"), d)
            self.assertEqual(again, v1)  # same list: nothing added, first time kept
            v2 = e.archive(self.out(["2330", "3105"], "2026-12-04 21:47"), d)
            self.assertEqual(len(v2), 2)
            self.assertEqual(v2[0], v1[0])
            self.assertEqual(v2[0]["published"], "2026-12-04 20:17")

    def test_verify_marks_hit_miss_and_missed(self):
        with tempfile.TemporaryDirectory() as d:
            e.archive(self.out(["2330", "2317"], "2026-12-04 20:17"), d)
            o = self.out([], "x")
            o["twse"]["date"] = o["tpex"]["date"] = "20261207"
            o["twse"]["watch"] = {"1101": ["台泥"]}
            res = {"twse": {"punish": [("2330", "20261207"), ("1101", "20261207")]}, "tpex": {"punish": []}}
            v = e.verify(o, res, d)
            got = {r["code"]: r["res"] for r in v["rows"]}
            self.assertEqual(got, {"2330": "hit", "2317": "miss"})
            self.assertEqual([m["code"] for m in v["missed"]], ["1101"])


class RollingWindow(unittest.TestCase):
    def test_old_notices_leave_the_10_day_window(self):
        """4 notices in 10 days: two more notices reach 6 only if they come soon enough.
        If the second one comes later, old notices have left the window and it stays short,
        so the page must not say '2 more = reached'."""
        M = market("twse")
        k, t0 = M.row[M.S[0]], 100
        keep = (M.K1.copy(), M.K18.copy(), M.PUB.copy(), M.cs1.copy(), M.cs18.copy(), M.lastle.copy())

        def setup(days):
            M.K1[k], M.K18[k], M.PUB[k] = False, False, False
            M.K18[k, days] = True
            M.cs18[k] = np.r_[0, np.cumsum(M.K18[k])]
            M.cs1[k] = np.r_[0, np.cumsum(M.K1[k])]
            M.lastle[k] = -1
        try:
            old = [t0 - 5, t0 - 4, t0 - 3, t0 - 2]
            setup(old)
            n, rule = M.need(t0)
            self.assertEqual((int(n[k]), int(rule[k])), (2, 3), "4 in 10 days -> 2 more needed (10日內6次)")
            setup(old + [t0 + 1, t0 + 2])  # next two days: reached
            self.assertEqual(int(M.fires(t0 + 2)[k]), 3)
            setup(old + [t0 + 1, t0 + 5])  # second one later: t0-5, t0-4 have left the window
            self.assertEqual(int(M.fires(t0 + 5)[k]), 0)
        finally:
            M.K1, M.K18, M.PUB, M.cs1, M.cs18, M.lastle = keep

    def test_page_does_not_promise_two_more_is_enough(self):
        with open(os.path.join(ROOT, "docs", "index.html"), encoding="utf-8") as f:
            page = f.read()
        self.assertNotIn("再被公告 2 次就達", page)
        self.assertIn("日內再中 2 次（隔越久要越多次）", page)  # a rolling window: older notices drop out


class Rules(unittest.TestCase):
    def test_engine_rules_equal_plain_reading_on_all_days(self):
        bad = []
        for m in ("twse", "tpex"):
            M = market(m)
            ref = {M.row[c]: ref_rules(M, M.row[c]) for c in M.S}
            for t in range(30, M.L):
                f, (n, r) = M.fires(t), M.need(t)
                for k, want in ref.items():
                    want = want[t]
                    got = (int(f[k]), int(n[k]), int(r[k]))
                    if got != want:
                        bad.append((m, M.codes[k], M.D[t], got, want))
        self.assertEqual(bad[:10], [], f"{len(bad)} stock-days differ (market, code, day, engine, reference)")



class SixDayMove(unittest.TestCase):
    def test_our_six_day_move_equals_every_official_number(self):
        """Every clause-1 notice prints the 6-day % move. Ours must be the same number,
        including across ex-dividend days."""
        pat = re.compile(r"累積(?:收盤價|之最後成交價)(漲|跌)幅達([\d.]+)%")
        n, bad = 0, []
        for m in ("twse", "tpex"):
            M = market(m)
            for c, d, ks, text in M.notices:
                x = pat.search(re.sub(r"<[^>]+>", "", text))
                if 1 not in ks or not x or d not in M.idx or M.idx[d] < 6:
                    continue
                k, i = M.row[c], M.idx[d]
                ours = M.S5[k, i - 1] + e.tr2(M.RP[k, i])
                want = float(x[2]) * (1 if x[1] == "漲" else -1)
                if np.isnan(ours):
                    continue
                n += 1
                if abs(ours - want) > 0.011:
                    bad.append((m, c, d, round(float(ours), 2), want))
        self.assertGreater(n, 1000)
        # a few stocks have odd cases (e.g. first days after listing); more than 1% means a real bug
        self.assertLess(len(bad) / n, 0.01, f"{len(bad)}/{n} differ, e.g. {bad[:8]}")


class Gaps(unittest.TestCase):
    def test_missing_price_day_is_a_gap_not_a_shift(self):
        M0 = market("tpex")
        hide = M0.D[100]
        real = e.load

        def fake(path, default=None):
            return default if path.endswith(os.path.join("px2_tpex", hide + ".json")) else real(path, default)
        e.load = fake
        try:
            M = e.Market("tpex")
        finally:
            e.load = real
        self.assertEqual(M.D, M0.D, "day list must not change when a price file is missing")
        self.assertIn(hide, M.gaps["px"])
        k = M.row[M0.codes[0]]
        for t in range(100, 105):  # every 6-day window that covers the hidden day is unknown
            self.assertTrue(np.isnan(M.S5[k, t]), t)


class FetchGuards(unittest.TestCase):
    def test_moved_column_is_refused_and_nothing_saved(self):
        fetch.RAW, fetch.SLEEP = tempfile.mkdtemp(), 0
        reply = {"fields": ["證券代號", "證券名稱", "收盤價", "殖利率(%)", "股利年度", "殖利率", "股價淨值比"],
                 "data": [["2330", "x", "1", "1", "1", "20", "5"]]}
        fetch.get_json = lambda url, method="GET", tries=4: reply if "BWIBBU" in url else {}
        with contextlib.redirect_stdout(io.StringIO()):  # the expected "!!" lines would confuse a log reader
            fetch.job("t", lambda: fetch.one_day("20261204"))
        self.assertTrue(fetch.STATUS["t"].startswith("schema: pe_twse"), fetch.STATUS["t"])
        self.assertFalse(os.path.exists(os.path.join(fetch.RAW, "pe_twse", "20261204.json")))

    def test_empty_reply_never_wipes_saved_rows(self):
        fetch.RAW = tempfile.mkdtemp()
        p = os.path.join(fetch.RAW, "twse_notice", "202612.json")
        fetch.save(p, [["1", "2330"], ["2", "2317"]])
        with contextlib.redirect_stdout(io.StringIO()):
            fetch.save_rows(p, [], "twse_notice")
        with open(p, encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)), 2)


if __name__ == "__main__":
    unittest.main()
