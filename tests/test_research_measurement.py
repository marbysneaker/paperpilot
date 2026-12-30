"""Tests for research-only measurement; all inputs are synthetic."""
import unittest
from dataclasses import replace
from datetime import date, timedelta, time

from paperpilot.exchange_calendar import sessions_between, session_close
from paperpilot.intraday.backtest import Costs, run_orb
from paperpilot.intraday.bars import MinuteBar, SymbolData, at
from paperpilot.intraday.strategy import RuleConfig, ScanConfig
from research.measurement import (Plan, Session, build_plans, choose, full_session, paired,
                                  planned_loss, replay, report, summary, canonical_hash)


RULE = RuleConfig()
SCAN = ScanConfig(lookback=2,min_history=2,min_dollar_volume=0,min_rel_volume=1.5)
COST = Costs(1,.01,0)


def bars(d, volume=100, breakout=True, gap=False):
    start=at(d,time(9,30))
    end=at(d,session_close(d))
    out=[]
    while start < end:
        px=100
        if breakout and start.time()>=time(10,1):
            px=103
        if gap and start.time()>=time(10,30):
            px=95
        close=103 if breakout and start.time()==time(10,0) else px
        out.append(MinuteBar(start,px,max(px,close)+.5,min(px,close)-.5,close,volume))
        start+=timedelta(minutes=1)
    return out


def fixture():
    dates=sessions_between(date(2026,12,7),date(2026,12,16))
    universe={s:SymbolData(s,{d:bars(d,volume=(100 if i<2 else (400 if s=="A" else 250)),
                                         breakout=i!=4,gap=(i==3))
                              for i,d in enumerate(dates)},True)
              for s in ("SPY","A")}
    return universe,dates


class MeasurementTests(unittest.TestCase):
    def test_cost_aware_r_and_gap(self):
        u,ds=fixture()
        p=[Plan(ds[3],("A",),("A","SPY"))]
        row=replay(u,p,mode="strict",rule=RULE,costs=COST,capital=500,loss_limit=10)[0]
        self.assertEqual(row.status,"filled")
        self.assertAlmostEqual(row.planned_loss,10)
        self.assertEqual(row.exit_reason,"stop")
        self.assertLess(row.r,-1)
        self.assertAlmostEqual(row.r,row.pnl/row.planned_loss)
        self.assertAlmostEqual(planned_loss(100,98,2,Costs(0,.5,1)),7)

    def test_no_trade_and_missing_not_equal(self):
        u,ds=fixture()
        plans=[Plan(ds[2],(),("A",)),Plan(ds[3],(),(),True),Plan(ds[4],("A",),("A",))]
        rows=replay(u,plans,mode="strict",rule=RULE,costs=COST,capital=500,loss_limit=25)
        self.assertEqual([r.status for r in rows],["no_pick","missing","no_signal"])
        self.assertEqual([r.r for r in rows],[0,None,0])
        m=summary(rows)
        self.assertEqual(m["observed_only_pnl"],0)
        self.assertIsNone(m["net_pnl"])
        self.assertIsNone(m["r_per_session"])
        self.assertEqual(m["unknown_sessions"],1)

    def test_complete_replay_matches_reference(self):
        u,ds=fixture()
        ps=build_plans(u,ds[2],ds[-1],RULE,SCAN)
        self.assertTrue(all(not p.unknown for p in ps))
        for name,fallback in [("strict",False),("combined",True)]:
            rr=replay(u,ps,mode=name,rule=RULE,costs=COST,capital=500,loss_limit=25)
            old=run_orb(u,ds[2:],name=name,rule=RULE,scan=SCAN,capital=500,costs=COST,
                        loss_limit=25,fallback=fallback)
            self.assertAlmostEqual(summary(rr)["net_pnl"],old.final_value-500)
            self.assertAlmostEqual(summary(rr)["max_drawdown"],old.max_drawdown)
            self.assertEqual(sum(r.status=="filled" for r in rr),len(old.trades))

    def test_missing_minute_masks_common_session_and_history(self):
        u,ds=fixture()
        u["A"].days[ds[3]].pop()
        self.assertFalse(full_session(u["A"],ds[3]))
        ps=build_plans(u,ds[2],ds[-1],RULE,SCAN)
        self.assertEqual([p.day for p in ps if p.unknown],ds[3:6])
        self.assertTrue(all(not p.strict for p in ps if p.unknown))

    def test_random_pool_and_date_key(self):
        d=date(2026,12,16)
        p=Plan(d,("A","B"),("C","A","B"))
        for seed in range(10):
            self.assertIn(choose(p,"random_strict",seed),p.strict)
            self.assertIn(choose(p,"random_eligible",seed),p.eligible)
            self.assertEqual(choose(p,"random_eligible",seed),
                             choose(replace(p,eligible=tuple(reversed(p.eligible))),"random_eligible",seed))
            self.assertIsNone(choose(replace(p,strict=()),"random_eligible_on_strict",seed))
        self.assertEqual(choose(p,"strict"),"A")
        self.assertEqual(choose(replace(p,strict=()),"combined"),"C")

    def test_paired_bootstrap_preserves_weeks(self):
        ds=[date(2026,12,7),date(2026,12,8),date(2026,12,14),date(2026,12,15)]
        a=[Session(d,"filled","A",100,10 if i<2 else -10,10,5)
           for i,d in enumerate(ds)]
        b=[replace(r,pnl=0) for r in a]
        result=paired(a,b,seed=3,draws=500)
        self.assertEqual(result["weeks"],2)
        self.assertAlmostEqual(result["mean_difference"],0)
        self.assertEqual(result["ci95"],[-.1,.1])
        self.assertEqual(result,paired(a,b,seed=3,draws=500))
        b[0]=replace(b[0],pnl=None)
        b[1]=replace(b[1],minutes=100)
        matched=paired(a,b,seed=3,draws=50,duration_tolerance=10)
        self.assertEqual(matched["missing_pairs"],1)
        self.assertEqual(matched["unmatched_exposure"],1)
        self.assertEqual(matched["paired_sessions"],2)
        self.assertIsNone(matched["ci95"])
        with self.assertRaises(ValueError):
            paired(a,b[::-1],seed=3,draws=2)

    def test_cli_synthetic_json(self):
        import contextlib
        import io
        import json
        from pathlib import Path
        from unittest.mock import patch
        from research.measurement import main
        spec = {"commit":"fixture","feed":"synthetic","window_start":"2026-12-14",
                "window_end":"2026-12-16","watchlist":["SPY","A"],"rule":{},
                "scan":{"lookback":2,"min_history":2,"min_dollar_volume":0},
                "costs":{},"capital":500,"loss_limit":25,"seeds":[7],"bootstrap_seed":99,
                "draws":10,"duration_tolerance":5,"trial_family":["fixture"],
                "whole_shares":False,"fixed_symbol":"SPY","data_manifest_sha256":None}
        stream=io.StringIO()
        with patch.object(Path,"read_text",return_value=json.dumps(spec)),contextlib.redirect_stdout(stream):
            self.assertEqual(main(["spec.json","--synthetic"]),0)
        output=json.loads(stream.getvalue())
        self.assertTrue(output["metadata"]["synthetic"])
        self.assertEqual(output["metadata"]["config_sha256"],canonical_hash(spec))
        self.assertEqual(output["metadata"]["declared_trial_count"],1)
        self.assertEqual(len(output["scenarios"]["base"]["ledger"]["strict"]),3)

    def test_reports_all_seeds_cost_lanes_and_context(self):
        u,ds=fixture()
        ps=build_plans(u,ds[2],ds[-1],RULE,SCAN)
        kwargs=dict(rule=RULE,costs=COST,capital=500,loss_limit=25,seeds=(7,13),
                    bootstrap_seed=99,draws=10,duration_tolerance=5)
        out=report(u,ps,**kwargs,spy_total_returns={p.day:.01 for p in ps})
        self.assertEqual(set(out["scenarios"]),{"base","2x"})
        self.assertAlmostEqual(out["spy_total_return_context"],1.01**len(ps)-1)
        for s in out["scenarios"].values():
            self.assertEqual(s["spy_price_only"]["dividends"],"excluded")
            self.assertEqual(s["random_return_distribution"]["random_strict"]["complete_accounts"],2)
            self.assertEqual(len(s["ledger"]["random_strict:7"]),len(ps))
            self.assertIn("combined minus random_eligible:13",s["pairs"])
            self.assertEqual(s["spy_same_minutes"]["combined"]["matched_trades"],s["metrics"]["combined"]["trades"])
            self.assertEqual(s["metrics"]["combined"]["trade_r_week_ci"]["paired_sessions"],s["metrics"]["combined"]["trades"])
        self.assertEqual(out,report(u,ps,**kwargs,spy_total_returns={p.day:.01 for p in ps}))
        self.assertEqual(canonical_hash({"b":1,"a":2}),canonical_hash({"a":2,"b":1}))


if __name__=="__main__":
    unittest.main()
