import dataclasses
import random
import unittest
from datetime import date

from paperpilot.intraday.synthetic import synthetic_universe
from scripts import compare_feeds as cf

START, END = date(2026, 8, 3), date(2026, 12, 24)


def thinned(universe, seed=1, volume=(0.01, 0.05), drop=0.05):
    """A fake 'IEX' copy: much lower volume and some missing minutes (never 09:30)."""
    rnd = random.Random(seed)
    out = {}
    for sym, data in universe.items():
        days = {}
        for d, bars in data.days.items():
            days[d] = [dataclasses.replace(b, volume=max(1.0, b.volume * rnd.uniform(*volume)))
                       for b in bars if b.ts.minute == 30 and b.ts.hour == 9 or rnd.random() > drop]
        out[sym] = dataclasses.replace(data, days=days, cache={})
    return out


class CompareFeedsTest(unittest.TestCase):
    def setUp(self):
        self.sip = synthetic_universe(START, END)

    def test_identical_feeds_pass(self):
        res = cf.compare(self.sip, synthetic_universe(START, END))
        self.assertGreater(res["sessions"], 50)
        self.assertEqual(res["same_trade"], res["sessions"])
        self.assertEqual(res["verdict"], "PASS")

    def test_live_mismatch_fails_even_when_feeds_agree(self):
        res = cf.compare(self.sip, synthetic_universe(START, END))
        day = next(r for r in res["rows"] if r["iex_pick"] != cf.NONE)
        res = cf.compare(self.sip, synthetic_universe(START, END), live={day["date"]: cf.NONE})
        self.assertEqual(res["live_misses"], [day["date"]])
        self.assertEqual(res["verdict"], "FAIL")

    def test_thinned_feed_is_compared_and_rendered(self):
        res = cf.compare(self.sip, thinned(self.sip))
        self.assertIn(res["verdict"], {"PASS", "LOOK INTO IT", "FAIL"})
        text = cf.render(res)
        self.assertIn("verdict:", text)
        self.assertIn("same entry signal", text)

    def test_verdict_at_the_thresholds(self):
        self.assertEqual(cf.verdict(0.79, 100), "FAIL")
        self.assertEqual(cf.verdict(0.80, 100), "LOOK INTO IT")
        self.assertEqual(cf.verdict(0.89, 100), "LOOK INTO IT")
        self.assertEqual(cf.verdict(0.90, 100), "PASS")
        self.assertEqual(cf.verdict(0.95, 100, live_misses=[START]), "FAIL")
        self.assertEqual(cf.verdict(1.0, 100, live_unscored=[START]), "NOT EVALUABLE")
        self.assertEqual(cf.verdict(1.0, 100, missing_symbols={"iex": ["AMD"]}), "NOT EVALUABLE")
        self.assertEqual(cf.verdict(1.0, 0), "NOT EVALUABLE")

    def test_verdict_from_real_rates(self):
        # 100 sessions, n of them different: check the boundaries through compare's own rate.
        for differ, want in ((21, "FAIL"), (20, "LOOK INTO IT"), (11, "LOOK INTO IT"), (10, "PASS")):
            self.assertEqual(cf.verdict((100 - differ) / 100, 100), want, differ)

    def test_live_date_outside_the_data_is_not_evaluable(self):
        res = cf.compare(self.sip, synthetic_universe(START, END), live={date(2027, 1, 4): cf.NONE})
        self.assertEqual(res["live_unscored"], [date(2027, 1, 4)])
        self.assertEqual(res["verdict"], "NOT EVALUABLE")

    def test_live_date_in_the_warm_up_or_before_from_is_not_evaluable(self):
        warm = self.sip["SPY"].dates[5]
        res = cf.compare(self.sip, synthetic_universe(START, END), live={warm: cf.NONE})
        self.assertEqual(res["verdict"], "NOT EVALUABLE")
        early = self.sip["SPY"].dates[30]
        res = cf.compare(self.sip, synthetic_universe(START, END), live={early: cf.NONE},
                         start=self.sip["SPY"].dates[40])
        self.assertEqual(res["live_unscored"], [early])
        self.assertEqual(res["verdict"], "NOT EVALUABLE")

    def test_missing_symbol_is_not_evaluable(self):
        iex = synthetic_universe(START, END)
        gone = next(x for x in sorted(iex) if x != "SPY")
        del iex[gone]
        res = cf.compare(self.sip, iex, symbols=sorted(self.sip))
        self.assertEqual(res["missing_symbols"], {"iex": [gone]})
        self.assertEqual(res["verdict"], "NOT EVALUABLE")
        self.assertIn(f"MISSING from iex: {gone}", cf.render(res))

    def test_missing_session_is_reported(self):
        iex = synthetic_universe(START, END)
        sym = next(x for x in sorted(iex) if x != "SPY")
        day = iex["SPY"].dates[40]
        del iex[sym].days[day]
        iex[sym].cache.clear()
        res = cf.compare(self.sip, iex)
        self.assertEqual(res["coverage"]["iex"][sym][0], 1)
        self.assertIn(f"{sym} 1", cf.render(res))

    def test_spy_session_missing_on_one_feed_is_reported(self):
        iex = synthetic_universe(START, END)
        day = iex["SPY"].dates[40]
        del iex["SPY"].days[day]
        iex["SPY"].cache.clear()
        res = cf.compare(self.sip, iex)
        self.assertEqual(res["spy_sip_only"], [day])
        self.assertEqual(res["spy_iex_only"], [])
        self.assertNotIn(day, [r["date"] for r in res["rows"]])
        self.assertIn(f"SPY sessions only in SIP (not compared): 1 ({day})", cf.render(res))

    def test_session_missing_from_both_feeds_is_reported(self):
        sip, iex = synthetic_universe(START, END), synthetic_universe(START, END)
        day = sip["SPY"].dates[40]
        for u in (sip, iex):
            for data in u.values():
                data.days.pop(day, None)
                data.cache.clear()
        res = cf.compare(sip, iex)
        self.assertIn(day, res["absent_both"])
        self.assertIn("calendar sessions missing from both feeds: ", cf.render(res))

    def test_active_day_agreement_is_reported(self):
        res = cf.compare(self.sip, synthetic_universe(START, END))
        self.assertGreater(res["active_days"], 0)
        self.assertEqual(res["active_same"], res["active_days"])
        self.assertIn("same entry on days either feed has one", cf.render(res))

    def test_constant_relative_volume_gives_unavailable_correlation(self):
        self.assertIsNone(cf.correlation([(1.5, 2.0), (1.5, 3.0), (1.5, 4.0)]))
        self.assertIsNone(cf.correlation([(1.0, 2.0)]))
        self.assertAlmostEqual(cf.correlation([(1.0, 2.0), (2.0, 4.0), (3.0, 6.0)]), 1.0)

    def test_warm_up_sessions_are_skipped(self):
        res = cf.compare(self.sip, synthetic_universe(START, END))
        self.assertEqual(res["rows"][0]["date"], self.sip["SPY"].dates[20])

    def test_parse_live(self):
        self.assertEqual(cf.parse_live(["2026-12-22=none", "2026-12-23=tsla"]),
                         {date(2026, 12, 22): "none", date(2026, 12, 23): "TSLA"})
        with self.assertRaises(ValueError):
            cf.parse_live(["2026-12-22"])


if __name__ == "__main__":
    unittest.main()
