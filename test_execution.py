"""Tests de la capa de ejecución (FASE 1) sobre el exchange simulado SimBingX.

Cubren: idempotencia por clientOrderId, SL verificado en el exchange (y cierre
si no se puede verificar), llenados parciales, reconciliación en ambas direcciones,
reintentos sólo para errores transitorios y rate limiter.
"""
import os
import tempfile
import time
import unittest

import ccxt

import storage
from execution import Executor, RateLimiter, build_client, call_with_retry
from sim_exchange import SimBingX

SYM = "NCCOGOLD2USD/USDT:USDT"


class ExecutionTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.tmp, "test_exec.db")
        storage.init_db()

    def tearDown(self):
        storage.DB_PATH = self._old_db

    def _executor(self, sim, **kw):
        kw.setdefault("notifier", lambda t: None)
        kw.setdefault("sleep", lambda s: None)
        kw.setdefault("poll_timeout", 2.0)
        kw.setdefault("poll_interval", 0.05)
        kw.setdefault("rate_limiter", RateLimiter(0))
        kw.setdefault("notional_usd", 25.0)
        return Executor(sim, dry_run=True, label="TEST", **kw)

    def _signal(self, side="long", sl=1990.0, tp=2020.0):
        return {"side": side, "symbol": SYM, "sl_price": sl, "tp_price": tp}


class TestBuildClient(ExecutionTestCase):
    def test_dry_run_devuelve_simulado(self):
        self.assertIsInstance(build_client(dry_run=True), SimBingX)

    def test_real_sin_claves_termina_explicitamente(self):
        with self.assertRaises(SystemExit):
            build_client(dry_run=False, api_key="", api_secret="")


class TestOpenAndProtect(ExecutionTestCase):
    def test_abre_con_sl_verificado(self):
        sim = SimBingX(price_fn=lambda s: 2000.0)
        ex = self._executor(sim)
        pos_id = ex.on_signal(self._signal(), signal_id=1)
        self.assertIsNotNone(pos_id)
        pos = storage.get_position(pos_id)
        self.assertEqual(pos["status"], "OPEN")
        self.assertEqual(pos["sl_verified"], 1)
        self.assertAlmostEqual(pos["amount"], 0.0125)  # 25 USDT / 2000

    def test_idempotente_por_signal_id(self):
        sim = SimBingX(price_fn=lambda s: 2000.0)
        ex = self._executor(sim)
        self.assertIsNotNone(ex.on_signal(self._signal(), signal_id=2))
        self.assertIsNone(ex.on_signal(self._signal(), signal_id=2))
        self.assertEqual(len(storage.open_positions()), 1)

    def test_sl_no_verificado_cierra_la_posicion(self):
        sim = SimBingX(price_fn=lambda s: 2000.0, fail_attached_sl=True)
        ex = self._executor(sim)
        pos_id = ex.on_signal(self._signal(), signal_id=3)
        self.assertIsNotNone(pos_id)
        pos = storage.get_position(pos_id)
        self.assertEqual(pos["status"], "CLOSED")
        self.assertEqual(pos["close_reason"], "sl_no_verificado")

    def test_llenado_parcial_se_completa(self):
        sim = SimBingX(price_fn=lambda s: 2000.0, partial_fill_fraction=0.5)
        ex = self._executor(sim)
        pos_id = ex.on_signal(self._signal(), signal_id=4)
        self.assertIsNotNone(pos_id)
        pos = storage.get_position(pos_id)
        self.assertAlmostEqual(pos["amount"], 0.0125)
        self.assertEqual(pos["sl_verified"], 1)

    def test_close_position_calcula_pnl(self):
        sim = SimBingX()
        sim.set_price(SYM, 2000.0)
        ex = self._executor(sim)
        pos_id = ex.on_signal(self._signal(), signal_id=5)
        sim.set_price(SYM, 2010.0)
        self.assertTrue(ex.close_position(pos_id, "test"))
        pos = storage.get_position(pos_id)
        self.assertEqual(pos["status"], "CLOSED")
        self.assertAlmostEqual(pos["realized_pnl"], 0.125, places=6)  # (2010-2000)*0.0125


class TestReconcile(ExecutionTestCase):
    def test_posicion_cerrada_en_exchange_se_cierra_en_el_libro(self):
        sim = SimBingX()
        sim.set_price(SYM, 2000.0)
        ex = self._executor(sim)
        pos_id = ex.on_signal(self._signal(), signal_id=6)
        sim.set_price(SYM, 1985.0)  # dispara el SL adjunto (1990) en el "exchange"
        discrepancies = ex.reconcile()
        self.assertGreaterEqual(discrepancies, 1)
        pos = storage.get_position(pos_id)
        self.assertEqual(pos["status"], "CLOSED")
        self.assertEqual(pos["close_reason"], "sl")
        self.assertAlmostEqual(pos["realized_pnl"], -0.125, places=6)

    def test_posicion_ajena_sin_sl_se_cierra(self):
        sim = SimBingX(price_fn=lambda s: 2000.0)
        sim.create_order(SYM, "market", "buy", 1.0)  # posición sin SL en el exchange
        ex = self._executor(sim)
        discrepancies = ex.reconcile()
        self.assertGreaterEqual(discrepancies, 1)
        self.assertEqual(len(storage.open_positions()), 0)
        closed = storage._query("SELECT * FROM positions")
        self.assertEqual(closed[0]["close_reason"], "sin_sl_en_exchange")


class TestRetryAndLimiter(unittest.TestCase):
    def test_reintenta_solo_transitorios(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise ccxt.NetworkError("transitorio")
            return "ok"

        self.assertEqual(call_with_retry(flaky, attempts=4, sleep=lambda s: None), "ok")
        self.assertEqual(len(calls), 3)

    def test_error_no_transitorio_no_se_reintenta(self):
        calls = []

        def bad():
            calls.append(1)
            raise ccxt.BadSymbol("no")

        with self.assertRaises(ccxt.BadSymbol):
            call_with_retry(bad, attempts=4, sleep=lambda s: None)
        self.assertEqual(len(calls), 1)

    def test_agota_intentos_y_lanza(self):
        calls = []

        def always():
            calls.append(1)
            raise ccxt.NetworkError("x")

        with self.assertRaises(ccxt.NetworkError):
            call_with_retry(always, attempts=2, sleep=lambda s: None)
        self.assertEqual(len(calls), 2)

    def test_rate_limiter_separa_llamadas(self):
        rl = RateLimiter(0.05)
        t0 = time.monotonic()
        rl.wait()
        rl.wait()
        self.assertGreaterEqual(time.monotonic() - t0, 0.04)


if __name__ == "__main__":
    unittest.main()
