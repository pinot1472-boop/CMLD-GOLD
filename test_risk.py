"""Tests de gestión de riesgo (FASE 2): sizing, límites, kill switches y filtros."""
import os
import tempfile
import time
import unittest

import storage
from risk import HALTED_KEY, PEAK_EQUITY_KEY, RiskManager
from sim_exchange import SimBingX

SYM = "NCCOGOLD2USD/USDT:USDT"


class RiskTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.tmp, "test_risk.db")
        storage.init_db()
        self.client = SimBingX(price_fn=lambda s: 2000.0)  # balance total: 10000 USDT

    def tearDown(self):
        storage.DB_PATH = self._old_db

    def _rm(self, **kw):
        kw.setdefault("notifier", None)
        return RiskManager(self.client, **kw)


class TestSizing(RiskTestCase):
    def test_qty_por_riesgo_fijo(self):
        rm = self._rm(risk_per_trade_pct=0.5)
        allowed, reason, qty = rm.check_trade(SYM, "long", 2000.0, 1990.0)
        self.assertTrue(allowed, reason)
        # riesgo 0.5% de 10000 = 50 USDT; distancia al SL = 10 -> qty = 5
        self.assertAlmostEqual(qty, 5.0, places=6)

    def test_sin_equity_no_operas(self):
        class NoBalance:
            def fetch_balance(self):
                raise RuntimeError("caído")

        rm = RiskManager(NoBalance())
        allowed, reason, qty = rm.check_trade(SYM, "long", 2000.0, 1990.0)
        self.assertFalse(allowed)
        self.assertIn("equity", reason)
        self.assertEqual(qty, 0.0)

    def test_apalancamiento_capado(self):
        rm = self._rm(requested_leverage=10.0, max_leverage=3.0)
        self.assertEqual(rm.effective_leverage(), 3.0)

    def test_sl_demasiado_cerca_de_liquidacion(self):
        rm = self._rm(requested_leverage=3.0, max_leverage=3.0)
        # distancia SL = 4% > 0.8 * 100/3 = 26.7%? no; usar SL a 30%:
        allowed, reason, _ = rm.check_trade(SYM, "long", 2000.0, 1400.0)
        self.assertFalse(allowed)
        self.assertIn("liquidación", reason)


class TestLimits(RiskTestCase):
    def test_pause_bloquea(self):
        rm = self._rm()
        rm.pause("test")
        allowed, reason, _ = rm.check_trade(SYM, "long", 2000.0, 1990.0)
        self.assertFalse(allowed)
        self.assertIn("pausa", reason)

    def test_halt_bloquea(self):
        rm = self._rm()
        rm.halt("test")
        allowed, reason, _ = rm.check_trade(SYM, "long", 2000.0, 1990.0)
        self.assertFalse(allowed)
        self.assertIn("kill switch", reason)

    def test_max_posiciones(self):
        rm = self._rm(max_open_positions=1)
        storage.insert_position(None, SYM, "long", 1.0, 2000.0)
        allowed, reason, _ = rm.check_trade(SYM, "long", 2000.0, 1990.0)
        self.assertFalse(allowed)
        self.assertIn("máximo", reason)

    def test_filtros_mercado(self):
        rm = self._rm()
        allowed, reason, _ = rm.check_trade(SYM, "long", 2000.0, 1990.0, depth_usd=1000.0)
        self.assertFalse(allowed)
        self.assertIn("libro fino", reason)
        allowed, reason, _ = rm.check_trade(SYM, "long", 2000.0, 1990.0, spread_pct=2.0)
        self.assertFalse(allowed)
        self.assertIn("spread", reason)
        allowed, reason, _ = rm.check_trade(SYM, "long", 2000.0, 1990.0, funding=0.002)
        self.assertFalse(allowed)
        self.assertIn("funding", reason)


class TestKillSwitches(RiskTestCase):
    def test_drawdown_detona_halt(self):
        rm = self._rm(max_drawdown_pct=15.0, max_daily_loss_pct=0.0)
        storage.set_risk_state(PEAK_EQUITY_KEY, 10000.0)
        stopped = rm.monitor(equity=8000.0)  # drawdown 20% >= 15%
        self.assertTrue(stopped)
        self.assertTrue(rm.is_halted())

    def test_perdida_diaria_detona_halt(self):
        rm = self._rm(max_drawdown_pct=0.0, max_daily_loss_pct=3.0)
        pos_id = storage.insert_position(None, SYM, "long", 1.0, 2000.0)
        storage.update_position(pos_id, status="CLOSED", closed_ts=time.time(),
                                realized_pnl=-400.0)
        stopped = rm.monitor(equity=10000.0)  # límite 3% = 300; pérdida 400
        self.assertTrue(stopped)
        self.assertEqual(storage.get_risk_state(HALTED_KEY), "1")  # persistido

    def test_resume_levanta_el_halt(self):
        rm = self._rm(max_drawdown_pct=15.0, max_daily_loss_pct=0.0)
        storage.set_risk_state(PEAK_EQUITY_KEY, 10000.0)
        rm.monitor(equity=8000.0)
        self.assertTrue(rm.is_halted())
        rm.resume()
        self.assertFalse(rm.is_halted())
        self.assertFalse(rm.is_paused())


if __name__ == "__main__":
    unittest.main()
