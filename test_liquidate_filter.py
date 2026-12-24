"""Offline deterministic integration tests. No exchange API or paper/live orders."""
import copy
import datetime as dt
import os
import unittest
from unittest.mock import MagicMock, patch
import importlib.util
from pathlib import Path

import liquidate_filter as lf

UTC = dt.timezone.utc
NOW = dt.datetime(2026,12,24,19,37,tzinfo=UTC)
END = lf.floor5(NOW)
START = END-lf.WINDOW


def meta(t,coin="BTC"):
    return {"as_of":lf.iso(t),"alerts":[],"coin":coin}


def level(price,side):
    return {"side":side,"price":price,"low":price,"high":price,"cluster":True,
            "swept":False,"cover":1.2,"site_label_usd":2_000_000}


def fixture(side="long"):
    sign=1 if side=="long" else -1
    prices=[101,101,101,99,99.5,100.5,100.8,101,101,101.2,101.3,101.4]
    if side=="short": prices=[200-x for x in prices]
    side_l="liq_long_usd" if side=="long" else "liq_short_usd"
    flow=[]
    for i,p in enumerate(prices):
        row={"t":lf.iso(START+i*lf.FIVE_MIN),"open":prices[max(0,i-1)],"close":p,
             "perp_buy_usd":500_000,"perp_sell_usd":500_000,
             "perp_net_usd":sign*100_000,"spot_net_usd":sign*15_000,
             "liq_long_usd":0,"liq_short_usd":0}
        if i==3: row[side_l]=10_000
        flow.append(row)
    oi=[]
    for i in range(12):
        q=1000 if i<3 else 990
        oi.append({"t":lf.iso(START+i*lf.FIVE_MIN),"price":prices[i],
                   "by_venue":{"A":prices[i]*q*0.6,"B":prices[i]*q*0.4}})
    opposing=level(104 if side=="long" else 96,"short" if side=="long" else "long")
    snap={"meta":meta(NOW),"price":{"at":lf.iso(NOW),"last":prices[-1]},
          "funding_pct":0.007,"accounts_long_pct":57,
          "liquidation_map":{"cluster_above":opposing if side=="long" else None,
                             "cluster_below":opposing if side=="short" else None}}
    historical={"meta":meta(START),"heat_at":lf.iso(START),"levels":[level(100,side)]}
    return snap,historical,{"meta":meta(END),"buckets":flow},{"meta":meta(END),"buckets":oi}


class FilterTests(unittest.TestCase):
    def evaluate(self, payloads, side="long", regime="range"):
        client=MagicMock()
        client.observations.return_value=payloads
        return lf.check_entry("BTC",side,regime,client,NOW)

    def test_long_and_short(self):
        for side in ["long","short"]:
            passed,_,e=self.evaluate(fixture(side),side)
            self.assertTrue(passed)
            self.assertEqual(e["sweep_level"],100)
            self.assertAlmostEqual(e["adjusted_oi_change_pct"],-1)
            self.assertEqual(e["opposing_cluster_price"],104 if side=="long" else 96)

    def test_countertrend_and_unsupported_skip_calls(self):
        c=MagicMock()
        for coin,side,regime in [("BTC","long","down"),("BTC","short","up"),("SUI","long","range"),("AVAX","long","range"),("BTC","long","unknown")]:
            self.assertFalse(lf.check_entry(coin,side,regime,c,NOW)[0])
        c.observations.assert_not_called()

    def test_stale_or_future(self):
        for i in range(4):
            for shift in [-1000,1000]:
                p=fixture();p[i]["meta"]["as_of"]=lf.iso(lf.utc(p[i]["meta"]["as_of"])+dt.timedelta(seconds=shift))
                self.assertFalse(self.evaluate(p)[0])
        p=fixture();p[1]["heat_at"]=lf.iso(START+dt.timedelta(seconds=1))
        self.assertFalse(self.evaluate(p)[0])
        p=fixture();p[0]["price"]["at"]=lf.iso(NOW-dt.timedelta(minutes=3))
        self.assertFalse(self.evaluate(p)[0])

    def test_missing_or_partial_flow(self):
        p=fixture();p[2]["buckets"].pop(4)
        self.assertFalse(self.evaluate(p)[0])
        p=fixture();p[2]["buckets"][-1]["to"]=lf.iso(END-dt.timedelta(minutes=1))
        self.assertFalse(self.evaluate(p)[0])
        p=fixture();p[2]["buckets"][-1]["spot_net_usd"]=None
        self.assertFalse(self.evaluate(p)[0])

    def test_no_forced_flow_or_no_reclaim(self):
        p=fixture();p[2]["buckets"][3]["liq_long_usd"]=0
        self.assertFalse(self.evaluate(p)[0])
        p=fixture();p[2]["buckets"][-1]["spot_net_usd"]=-1
        self.assertFalse(self.evaluate(p)[0])
        p=fixture();p[2]["buckets"][-2]["close"]=99
        self.assertFalse(self.evaluate(p)[0])

    def test_price_adjust_oi_and_same_venues(self):
        p=fixture()
        for b in p[3]["buckets"]:
            b["by_venue"]={"A":b["price"]*600,"B":b["price"]*400}
        self.assertFalse(self.evaluate(p)[0])
        p=fixture();p[3]["buckets"][-1]["by_venue"].pop("A")
        self.assertFalse(self.evaluate(p)[0])

    def test_no_opposing_cluster_or_price_drift(self):
        p=fixture();p[0]["liquidation_map"]["cluster_above"]["swept"]=True
        self.assertFalse(self.evaluate(p)[0])
        p=fixture();p[0]["price"]["last"]=103
        self.assertFalse(self.evaluate(p)[0])

    def test_alert_wrong_coin_and_nan(self):
        p=fixture();p[0]["meta"]["alerts"]=["stale"]
        self.assertFalse(self.evaluate(p)[0])
        p=fixture();p[0]["meta"]["coin"]="ETH"
        self.assertFalse(self.evaluate(p)[0])
        p=fixture();p[2]["buckets"][-1]["spot_net_usd"]=float("nan")
        self.assertFalse(self.evaluate(p)[0])

    def test_failure_does_not_leak_body(self):
        c=MagicMock();c.observations.side_effect=lf.Unavailable("Liquidate.fun HTTP 429")
        self.assertEqual(lf.check_entry("BTC","long","range",c,NOW),(False,"Liquidate.fun HTTP 429",{}))
        with patch.dict(os.environ,{},clear=True):
            with self.assertRaises(lf.Unavailable):
                lf.LiquidateClient().fetch("snapshot","BTC")

    def test_regime_uses_only_contiguous_completed_4h_bars(self):
        import pandas as pd
        boundary=pd.Timestamp(NOW).floor("4h")
        idx=pd.date_range(end=boundary-pd.Timedelta(minutes=30),periods=24*8,freq="30min",tz="UTC")
        frame=pd.DataFrame({"Close":[100+i*.07 for i in range(len(idx))]},index=idx)
        self.assertEqual(lf.regime_from_candles(frame,NOW),"up")
        down=frame.copy();down["Close"]=200-frame["Close"]
        self.assertEqual(lf.regime_from_candles(down,NOW),"down")
        flat=frame.copy();flat["Close"]=100
        self.assertEqual(lf.regime_from_candles(flat,NOW),"range")
        with_future=pd.concat([frame,pd.DataFrame({"Close":[1]},index=[boundary])])
        self.assertEqual(lf.regime_from_candles(with_future,NOW),"up")
        self.assertEqual(lf.regime_from_candles(frame.drop(frame.index[-1]),NOW),"unknown")

    def test_astronomer_requires_prior_crowding_and_logs_anatomy(self):
        p=fixture()
        c=MagicMock();c.observations.return_value=p
        self.assertFalse(lf.check_entry("BTC","long","range",c,NOW,astronomer=True)[0])
        for b in p[3]["buckets"]: b["funding_pct"]=.007
        c.fetch.return_value={"meta":meta(END),"takers_bought":{"opening_longs_usd":500,"closing_shorts_usd":300},
                              "takers_sold":{"opening_shorts_usd":200,"closing_longs_usd":100}}
        passed,_,e=lf.check_entry("BTC","long","range",c,NOW,astronomer=True)
        self.assertTrue(passed)
        self.assertEqual(e["hl_new_longs_usd"],500)
        self.assertEqual(e["pre_sweep_funding_pct"],.007)
        c.fetch.assert_called_once_with("hl_anatomy","BTC",minutes=15,wallets="no",end=lf.iso(END))
        c.fetch.return_value["meta"]["alerts"]=["stale"]
        self.assertFalse(lf.check_entry("BTC","long","range",c,NOW,astronomer=True)[0])

    def test_client_temporal_query(self):
        client=lf.LiquidateClient(token="dummy")
        client.fetch=MagicMock(side_effect=[{}, {}, {}, {}])
        client.observations("BTC",NOW)
        self.assertEqual(client.fetch.call_args_list[0].kwargs["at"], lf.iso(START))
        self.assertEqual(client.fetch.call_args_list[1].kwargs["end"], lf.iso(END))
        self.assertEqual(client.fetch.call_args_list[-1].args[0],"snapshot")


class ExecutorBoundaryTests(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{"AGGRESSIVE_KILL_SWITCH":"ON"},clear=True)
        env.start();self.addCleanup(env.stop)
        spec=importlib.util.spec_from_file_location("liq_test_executor",Path(__file__).with_name("aggressive_executor.py"))
        self.b=importlib.util.module_from_spec(spec)
        with patch.dict("sys.modules",{m:MagicMock() for m in ("requests","intraday_data_loader","aggressive_strategy","hyperliquid_executor","backtester")}):
            spec.loader.exec_module(self.b)
        b=self.b
        b.ASSETS=b.HL_SYMBOL_MAP={"BTC":"BTC","ETH":"ETH","SOL":"SOL"}
        self.info,self.exchange=MagicMock(),MagicMock()
        self.info.all_mids.return_value=b.ASSETS
        b.get_client.return_value=(self.info,self.exchange,"mock")
        b.get_account_equity.return_value=1000
        b.get_open_positions.return_value={"SOL":{"size":1}}
        b.compute_aggressive_signals=lambda: {"SOL":{"action":"flat","osc":0},"BTC":{"action":"buy","osc":2,"liquidity_regime":"range"}}
        self.state={"owned_coins":["SOL"]}
        b.load_state=lambda:self.state
        b.save_state=MagicMock()
        b.execute_trade=MagicMock(side_effect=lambda i,e,t,*a:{**t,"status":"filled"})
        b.check_entry=MagicMock(return_value=(False,"test abstention",{}))

    def test_default_has_no_vendor_calls(self):
        self.b.main()
        self.b.check_entry.assert_not_called()
        self.assertEqual([c.args[2]["action"] for c in self.b.execute_trade.call_args_list],["close","open_long"])

    def test_filter_blocks_entry_but_never_exit(self):
        os.environ["AGGRESSIVE_SIGNAL_MODE"]="liquidity_filter"
        self.b.main()
        self.assertEqual([c.args[2]["action"] for c in self.b.execute_trade.call_args_list],["close"])
        self.b.check_entry.assert_called_once_with("BTC","long","range")
        self.assertFalse(self.state["last_liquidity_decisions"][0]["allowed"])

    def test_pass_and_mid_check(self):
        os.environ["AGGRESSIVE_SIGNAL_MODE"]="liquidity_filter"
        self.b.check_entry.return_value=(True,"test pass",{"snapshot_price":100,"sweep_time":lf.iso(START+3*lf.FIVE_MIN)})
        self.b.get_mid_price.return_value=100
        self.b.main()
        self.assertEqual([c.args[2]["action"] for c in self.b.execute_trade.call_args_list],["close","open_long"])

    def test_same_sweep_cannot_add_again(self):
        os.environ["AGGRESSIVE_SIGNAL_MODE"]="liquidity_filter"
        sweep=lf.iso(START+3*lf.FIVE_MIN)
        self.state["liquidity_filled_sweeps"]={"BTC:long":sweep}
        self.b.check_entry.return_value=(True,"test pass",{"snapshot_price":100,"sweep_time":sweep})
        self.b.get_mid_price.return_value=100
        self.b.main()
        self.assertEqual([c.args[2]["action"] for c in self.b.execute_trade.call_args_list],["close"])
        self.assertEqual(self.state["last_liquidity_decisions"][0]["reason"],"missing or already-filled sweep")

    def test_drift_blocks(self):
        os.environ["AGGRESSIVE_SIGNAL_MODE"]="liquidity_filter"
        self.b.check_entry.return_value=(True,"test pass",{"snapshot_price":100,"sweep_time":lf.iso(START+3*lf.FIVE_MIN)})
        self.b.get_mid_price.return_value=102
        self.b.main()
        self.assertEqual([c.args[2]["action"] for c in self.b.execute_trade.call_args_list],["close"])

    def test_invalid_mode_keeps_exit(self):
        os.environ["AGGRESSIVE_SIGNAL_MODE"]="invalid"
        self.b.main()
        self.b.check_entry.assert_not_called()
        self.assertEqual([c.args[2]["action"] for c in self.b.execute_trade.call_args_list],["close"])

    def test_gate_exception_does_not_stop_close(self):
        os.environ["AGGRESSIVE_SIGNAL_MODE"]="liquidity_filter"
        self.b.check_entry.side_effect=RuntimeError("no data")
        self.b.main()
        self.assertEqual([c.args[2]["action"] for c in self.b.execute_trade.call_args_list],["close"])


if __name__=="__main__":
    unittest.main()
