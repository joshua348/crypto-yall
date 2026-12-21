"""Offline checks only: the executor never imports a real exchange client."""
import datetime as dt
import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch


class GuardTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"AGGRESSIVE_KILL_SWITCH": "ON", "AGGRESSIVE_DD_PCT": "11"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        spec = importlib.util.spec_from_file_location("test_bot", Path(__file__).with_name("aggressive_executor.py"))
        b = self.b = importlib.util.module_from_spec(spec)
        with patch.dict("sys.modules", {m: MagicMock() for m in (
                "requests", "intraday_data_loader", "aggressive_strategy", "hyperliquid_executor", "backtester")}):
            spec.loader.exec_module(b)
        self.i, self.e = MagicMock(), MagicMock()
        self.i.open_orders.return_value = []
        self.i.user_state.return_value = {"withdrawable": "100"}
        b.get_open_positions.return_value = {}
        b.get_mid_price.return_value = 10
        b.get_size_decimals.return_value = 2
        self.trade = dict(action="open_long", hl_coin="SOL", side="long")

    def plan(self):
        return self.b.entry_plan(self.i, self.e, self.trade, 900, 5)

    def test_off(self):
        for v in ("OFF", "", "invalid"):
            os.environ["AGGRESSIVE_KILL_SWITCH"] = v
            with self.assertRaises(SystemExit):
                self.b.main()
        self.b.get_client.assert_not_called()

    def test_uniform(self):
        for coin in "BTC ETH SOL LINK AVAX XRP SUI".split():
            self.trade["hl_coin"] = coin
            self.assertEqual(self.plan(), (2.5, 3))
        os.environ["AGGRESSIVE_LEVERAGE"] = "10"
        self.assertEqual(self.plan(), (2.5, 10))
        for v in ("2","11","3.5"):
            os.environ["AGGRESSIVE_LEVERAGE"] = v
            self.assertRaises(ValueError, self.plan)

    def test_limits(self):
        self.i.open_orders.return_value = [{"coin":"SOL"}]
        self.assertRaises(ValueError, self.plan)
        self.i.open_orders.return_value = []
        self.b.get_open_positions.return_value = dict.fromkeys(range(5))
        self.assertRaises(ValueError, self.plan)
        self.b.get_open_positions.return_value = {}
        self.i.user_state.return_value = {"withdrawable":"1"}
        self.assertRaises(ValueError, self.plan)

    def test_add(self):
        self.trade["action"] = "pyramid_long"
        pos = {"size": 5, "unrealized_pnl": 1}
        self.b.get_open_positions.return_value = {"SOL":pos}
        self.assertEqual(self.plan(), (2.5, 3))
        for size, pnl in [(5,-1),(-5,1),(7.6,1),(10,2)]:
            pos.update(size=size, unrealized_pnl=pnl)
            self.assertRaises(ValueError, self.plan)

    def test_halt(self):
        b = self.b
        b.get_client.return_value = (self.i,self.e,"mock")
        b.ASSETS = b.HL_SYMBOL_MAP = {"SOL":"SOL","ETH":"ETH","BTC":"BTC"}
        self.i.all_mids.return_value = b.ASSETS
        b.get_open_positions.return_value = {"SOL":{"size":1},"BTC":{"size":1}}
        b.compute_aggressive_signals = lambda: {
            "SOL":{"action":"flat","osc":0},
            "BTC":{"action":"hold_long","signal":1,"pyramid_added":True,"osc":1},
            "ETH":{"action":"buy","osc":2}}
        today = dt.date.today().isoformat()
        state = {"owned_coins":["SOL","BTC"], "day_start_"+today:1000}
        b.load_state = lambda: state
        b.save_state = MagicMock()
        b.execute_trade = MagicMock(return_value={"status":"filled","hl_coin":"SOL","ticker":"SOL","action":"close"})
        b.get_account_equity.return_value = 890
        b.main()
        self.assertEqual(state["halted_today"], today)
        self.assertEqual(b.execute_trade.call_count,1)
        self.assertEqual(b.execute_trade.call_args.args[2]["action"],"close")
        b.get_account_equity.return_value = 990
        b.get_open_positions.return_value = {"BTC":{"size":1}}
        b.main()
        self.assertEqual(b.execute_trade.call_count,1)


if __name__ == "__main__":
    unittest.main()
