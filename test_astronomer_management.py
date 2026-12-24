"""Offline deterministic planning, state and mocked broker tests. No orders."""
from copy import deepcopy
import datetime as dt
import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import MagicMock,patch

from astronomer_management import *


def evidence(side="long"):
    stop=90 if side=="long" else 110
    return {"sweep_invalidation_price":stop/(1-STOP_BUFFER_PCT if side=="long" else 1+STOP_BUFFER_PCT),
            "opposing_cluster_price":115 if side=="long" else 85,
            "sweep_time":"2026-12-24T19:00:00Z"}


class PlanTests(unittest.TestCase):
    def test_original_and_cost_aware_formula_both_sides(self):
        for side in ["long","short"]:
            p=plan_position(side,100,1,evidence(side),4)
            self.assertAlmostEqual(p["gross_reward_risk"],1.5)
            self.assertAlmostEqual(p["gross_partial_fraction"],0.4)
            self.assertGreater(p["cost_adjusted_fraction"],p["gross_partial_fraction"])
            self.assertGreaterEqual(p["partial_qty"],p["cost_adjusted_fraction"]*p["original_qty"]-1e-8)
            self.assertLess(p["partial_qty"],p["original_qty"])

    def test_low_notional_or_nonprofitable_target(self):
        p=plan_position("long",100,0.1,evidence(),4)
        self.assertIsNone(p["partial_qty"]);self.assertEqual(p["partial_status"],"not_executable")
        e={**evidence(),"opposing_cluster_price":100.1}
        p=plan_position("long",100,1,e,4)
        self.assertIsNone(p["partial_qty"])
        with self.assertRaises(ValueError):plan_position("long",120,1,evidence(),4)

    def test_no_partial_on_manually_changed_position(self):
        p=plan_position("long",100,1,evidence(),4)
        for pos in [{"size":2,"entry_px":100},{"size":-1,"entry_px":100},{"size":1,"entry_px":110}]:
            self.assertEqual(next_action(p,pos,120),"mismatch")

    def test_stop_target_and_no_retry(self):
        p=plan_position("long",100,1,evidence(),4)
        pos={"size":1,"entry_px":100}
        self.assertEqual(next_action(p,pos,89),"close")
        self.assertEqual(next_action(p,pos,110),"hold")
        self.assertEqual(next_action(p,pos,116),"partial")
        p["partial_status"]="attempted"
        self.assertEqual(next_action(p,pos,116),"hold")
        self.assertEqual(next_action(p,pos,89),"close")

    def test_credit_actual_fill_and_runner(self):
        p=plan_position("long",100,1,evidence(),4)
        r=confirmed_partial(p,{"status":"filled","fill_size":p["partial_qty"],"fill_price":115})
        self.assertEqual(r["partial_status"],"filled")
        self.assertAlmostEqual(r["expected_qty"],1-p["partial_qty"])
        self.assertGreater(r["estimated_realized_net_usd"],0)
        self.assertEqual(next_action(r,{"size":r["expected_qty"],"entry_px":100},120),"hold")
        self.assertEqual(next_action(r,{"size":r["expected_qty"],"entry_px":100},89),"close")

    def test_incomplete_or_unknown_fill_never_retries(self):
        p=plan_position("short",100,1,evidence("short"),4)
        r=confirmed_partial(p,{"status":"filled","fill_size":p["partial_qty"]/2,"fill_price":85})
        self.assertEqual(r["partial_status"],"partial_fill")
        self.assertEqual(next_action(r,{"size":-r["expected_qty"],"entry_px":100},80),"hold")
        r=confirmed_partial(p,{"status":"unknown"})
        self.assertEqual(r["partial_status"],"needs_review")
        self.assertNotIn("estimated_realized_net_usd",r)


class BrokerBoundaryTests(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{"AGGRESSIVE_KILL_SWITCH":"ON","AGGRESSIVE_SIGNAL_MODE":"astronomer"},clear=True)
        env.start();self.addCleanup(env.stop)
        spec=importlib.util.spec_from_file_location("astronomer_test_executor",Path(__file__).with_name("aggressive_executor.py"))
        self.b=importlib.util.module_from_spec(spec)
        with patch.dict("sys.modules",{m:MagicMock() for m in ("requests","intraday_data_loader","aggressive_strategy","hyperliquid_executor","backtester")}):
            spec.loader.exec_module(self.b)
        b=self.b
        b.ASSETS=b.HL_SYMBOL_MAP={"SOL":"SOL","BTC":"BTC"}
        self.i,self.e=MagicMock(),MagicMock()
        self.e.account_address="mock"
        self.i.open_orders.return_value=[]
        self.i.all_mids.return_value=b.ASSETS
        b.get_client.return_value=(self.i,self.e,"mock")
        b.get_account_equity.return_value=1000
        self.plan=plan_position("long",100,1,evidence(),4)
        self.pos={"size":1,"entry_px":100,"unrealized_pnl":15}
        b.get_open_positions.return_value={"SOL":self.pos}
        b.get_mid_price.return_value=116
        b.get_size_decimals.return_value=4
        b.compute_aggressive_signals=lambda:{"SOL":{"action":"hold_long","signal":1,"osc":1,"pyramid_added":True,"liquidity_regime":"range"}}
        self.trade={"ticker":"SOL","hl_coin":"SOL","side":"long","action":"partial"}
        b._parse_response.side_effect=lambda trade,resp,*args:{**trade,**resp}
        self.e.order.return_value={"status":"filled","fill_size":self.plan["partial_qty"],"fill_price":115}

    def test_exact_reduce_quantity_with_no_entry_route(self):
        r=self.b.execute_partial(self.i,self.e,self.trade,self.plan)
        self.e.order.assert_called_once_with("SOL",False,self.plan["partial_qty"],114.84,{"limit":{"tif":"Ioc"}},reduce_only=True)
        self.e.market_open.assert_not_called()
        self.assertEqual(r["status"],"filled")

    def test_wrong_price_orders_or_position_block(self):
        for case in ["price","order","size"]:
            self.e.order.reset_mock()
            self.b.get_mid_price.return_value=110 if case=="price" else 116
            self.i.open_orders.return_value=[{"coin":"SOL"}] if case=="order" else []
            self.b.get_open_positions.return_value={"SOL":{**self.pos,"size":2 if case=="size" else 1}}
            r=self.b.execute_partial(self.i,self.e,self.trade,self.plan)
            self.assertEqual(r["status"],"skipped")
            self.e.order.assert_not_called()

    def test_transport_unknown_has_one_attempt(self):
        self.e.order.side_effect=RuntimeError("connection failed")
        r=self.b.execute_partial(self.i,self.e,self.trade,self.plan)
        self.assertEqual(r["status"],"unknown")
        self.assertEqual(self.e.order.call_count,1)

    def test_baseline_close_has_priority_and_no_pyramids(self):
        baseline=[{"ticker":"SOL","hl_coin":"SOL","action":"close","side":"long"},
                  {"ticker":"SOL","hl_coin":"SOL","action":"pyramid_long","side":"long"}]
        r=self.b.management_trades(self.i,{},{"SOL":self.pos},{"SOL":self.plan},baseline)
        self.assertEqual([v["action"] for v in r],["close"])

    def test_management_is_before_new_entry(self):
        baseline=[{"ticker":"BTC","hl_coin":"BTC","action":"open_long","side":"long"},
                  {"ticker":"SOL","hl_coin":"SOL","action":"pyramid_long","side":"long"}]
        r=self.b.management_trades(self.i,{},{"SOL":self.pos},{"SOL":self.plan},baseline)
        self.assertEqual([v["action"] for v in r],["partial","open_long"])
        self.b.get_mid_price.return_value=89
        r=self.b.management_trades(self.i,{},{"SOL":self.pos},{"SOL":self.plan},baseline)
        self.assertEqual([v["action"] for v in r],["close","open_long"])

    def test_durable_intent_before_reduction_and_runner_owned(self):
        b=self.b
        state={"owned_coins":["SOL"],"astronomer_plans":{"SOL":dict(self.plan)}}
        b.load_state=lambda:state
        saved=[]
        b.save_state=MagicMock(side_effect=lambda s:saved.append(deepcopy(s)))
        partial=self.plan["partial_qty"]
        # First read open position, second partial preflight, last after fill:
        b.get_open_positions.side_effect=[{"SOL":self.pos},{"SOL":self.pos},
                                           {"SOL":{**self.pos,"size":1-partial}}]
        b.check_entry=MagicMock()
        b.execute_trade=MagicMock()
        b.main()
        self.assertEqual(saved[0]["astronomer_plans"]["SOL"]["partial_status"],"attempted")
        self.assertEqual(state["astronomer_plans"]["SOL"]["partial_status"],"filled")
        self.assertIn("SOL",state["owned_coins"])
        self.assertAlmostEqual(state["astronomer_plans"]["SOL"]["expected_qty"],1-partial)
        self.e.order.assert_called_once()
        b.check_entry.assert_not_called();b.execute_trade.assert_not_called()

    def test_baseline_mode_does_not_use_management(self):
        os.environ["AGGRESSIVE_SIGNAL_MODE"]="oscillator"
        b=self.b
        state={"owned_coins":["SOL"],"astronomer_plans":{"SOL":dict(self.plan)}}
        b.load_state=lambda:state;b.save_state=MagicMock()
        b.compute_aggressive_signals=lambda:{"SOL":{"action":"hold_long","signal":1,"osc":1,"pyramid_added":False}}
        b.main()
        self.e.order.assert_not_called();self.e.market_open.assert_not_called()

    def test_plan_missing_does_not_modify_old_position(self):
        b=self.b
        b.load_state=lambda:{"owned_coins":["SOL"]};b.save_state=MagicMock()
        b.main()
        self.e.order.assert_not_called();self.e.market_open.assert_not_called()


if __name__=="__main__":unittest.main()
