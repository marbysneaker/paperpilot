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
        self.assertIn("same trade", text)

    def test_rate_thresholds(self):
        res = cf.compare(self.sip, synthetic_universe(START, END))
        rows = res["rows"]
        self.assertEqual(cf.PASS_AT, 0.90)
        self.assertEqual(cf.FAIL_BELOW, 0.80)
        self.assertTrue(all(r["same"] for r in rows))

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
