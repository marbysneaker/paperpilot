"""Reference sizing tests, synthetic only."""
import unittest
from dataclasses import replace
from datetime import date

from paperpilot.intraday.backtest import Costs, run_orb
from research.measurement import build_plans
from research.sizing_audit import Opportunity, audit, freeze, replay_sizing, size_one, stats, week_resamples
from test_research_measurement import RULE, SCAN, COST, fixture


D=date(2026,12,16)


class SizingTests(unittest.TestCase):
    def test_cash_risk_and_tie(self):
        op=Opportunity(D,"signal","A",100.,98.,105.,"time","strict")
        for cap,bound,q in [(5.,"risk",2.5),(10.,"tie",5.),(25.,"cash",5.)]:
            r=size_one(op,500.,cap,Costs(0,0,0))
            self.assertEqual(r.bound,bound)
            self.assertAlmostEqual(r.quantity,q)
            self.assertAlmostEqual(r.planned,2*q)
            self.assertAlmostEqual(r.pnl,5*q)
        r=size_one(op,500.,5.,Costs(0,0,0),whole_shares=True)
        self.assertEqual(r.quantity,2)
        self.assertEqual(r.rounding_removed,.5)
        self.assertEqual(size_one(op,500.,.01,Costs(0,0,0)).status,"size_refused")

    def test_fee_slippage_gap_and_unchanged_planned_risk(self):
        op=Opportunity(D,"signal","A",100.01,98.,96.,"stop","strict")
        c=Costs(1,.01,.05)
        base=size_one(op,500.,5.,c)
        shock=size_one(op,500.,5.,c,gap_shock_per_share=1.)
        self.assertAlmostEqual(base.planned,5.)
        self.assertEqual(base.quantity,shock.quantity)
        self.assertEqual(base.planned,shock.planned)
        self.assertLess(shock.realized_r,base.realized_r)
        self.assertLess(base.realized_r,-1.)

    def test_replay_matches_existing_backtest_in_both_cost_lanes(self):
        u,ds=fixture()
        ps=build_plans(u,ds[2],ds[-1],RULE,SCAN)
        for c in (COST,COST.scaled(2)):
            for mode in ("strict","combined"):
                frozen=freeze(u,ps,mode,RULE,c)
                for cap in (2.5,5.,10.,25.,50.):
                    for whole in (False,True):
                        rows=replay_sizing(frozen,500.,cap,c,whole_shares=whole)
                        ref=run_orb(u,ds[2:],name=mode,rule=RULE,scan=SCAN,capital=500.,costs=c,
                                    loss_limit=cap,fallback=mode=="combined",whole_shares=whole)
                        self.assertAlmostEqual(stats(rows,500.)["net_pnl"],ref.final_value-500.)
                        self.assertAlmostEqual(stats(rows,500.)["max_drawdown"],ref.max_drawdown)
                        self.assertEqual(sum(r.status=="filled" for r in rows),len(ref.trades))

    def test_missing_suppresses_total_and_stress(self):
        ops=[Opportunity(D,"missing"),Opportunity(date(2026,12,17),"no_pick")]
        rows=replay_sizing(ops,500.,25.,COST)
        self.assertIsNone(rows[0].pnl)
        self.assertEqual(rows[1].pnl,0.)
        self.assertIsNone(stats(rows,500.)["net_pnl"])
        self.assertEqual(week_resamples(ops,5,10),[])

    def test_week_sample_reproducible(self):
        u,ds=fixture()
        ps=build_plans(u,ds[2],ds[-1],RULE,SCAN)
        ops=freeze(u,ps,"combined",RULE,COST)
        self.assertEqual(week_resamples(ops,3,10),week_resamples(ops,3,10))
        self.assertEqual(len(week_resamples(ops,3,10)),10)

    def test_full_grid_and_gap_sensitivity(self):
        u,ds=fixture()
        ps=build_plans(u,ds[2],ds[-1],RULE,SCAN)
        r=audit(u,ps,RULE,COST,seed=4,draws=10,gap_shock_per_share=1.)
        self.assertEqual(len(r["lanes"]),2*2*8*2)
        self.assertTrue(any(x["capital"]==2000 and x["risk_cap"]==50 for x in r["lanes"]))
        self.assertTrue(any(x["capital"]==500 and x["risk_cap"]==12.5 for x in r["lanes"]))
        for x in r["lanes"]:
            self.assertEqual(x["stress"]["draws"],10)
            self.assertEqual(len(x["ledger"]),len(ps))
        with self.assertRaises(ValueError):
            audit(u,ps,RULE,COST,seed=4,draws=10,gap_shock_per_share=-1.)

    def test_sizing_cli_json(self):
        import contextlib
        import io
        import json
        from pathlib import Path
        from unittest.mock import patch
        from research.measurement import main
        spec={"commit":"fixture","feed":"synthetic","window_start":"2026-12-14",
              "window_end":"2026-12-16","watchlist":["SPY","A"],"rule":{},
              "scan":{"lookback":2,"min_history":2,"min_dollar_volume":0},
              "costs":{},"capital":500,"loss_limit":25,"seeds":[7],"bootstrap_seed":99,
              "draws":10,"duration_tolerance":5,"trial_family":["fixture sizing, shock 1/share"],
              "whole_shares":False,"fixed_symbol":"SPY","data_manifest_sha256":None}
        stream=io.StringIO()
        with patch.object(Path,"read_text",return_value=json.dumps(spec)),contextlib.redirect_stdout(stream):
            self.assertEqual(main(["spec.json","--synthetic","--sizing-audit","--gap-shock-per-share","1"]),0)
        output=json.loads(stream.getvalue())
        self.assertEqual(len(output["lanes"]),64)
        self.assertTrue(output["metadata"]["sizing_audit"])
        self.assertEqual(output["metadata"]["gap_shock_per_share"],1.)


if __name__=="__main__":
    unittest.main()
