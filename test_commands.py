"""Tests de los comandos de Telegram: seguridad por chat ID y /close_all con confirmación."""
import os
import tempfile
import unittest

import storage
from commands import BotContext, handle_command
from sim_exchange import SimBingX

SYM = "NCCOGOLD2USD/USDT:USDT"
MY_CHAT = "1111"


class CommandsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.tmp, "test_cmds.db")
        storage.init_db()

    def tearDown(self):
        storage.DB_PATH = self._old_db

    def _ctx(self, executor=None):
        return BotContext(executor=executor, mode_label="TEST", chat_id=MY_CHAT)


class TestChatSecurity(CommandsTestCase):
    def test_chat_ajeno_se_ignora(self):
        ctx = self._ctx()
        self.assertIsNone(handle_command("/status", "9999", ctx))
        self.assertIsNone(handle_command("/close_all confirm", "9999", ctx))

    def test_comando_desconocido(self):
        ctx = self._ctx()
        out = handle_command("/nada", MY_CHAT, ctx)
        self.assertIn("desconocido", out)

    def test_no_comando_se_ignora(self):
        self.assertIsNone(handle_command("hola", MY_CHAT, self._ctx()))

    def test_help(self):
        out = handle_command("/help", MY_CHAT, self._ctx())
        self.assertIn("/close_all", out)


class TestCloseAll(CommandsTestCase):
    def _executor_with_position(self):
        sim = SimBingX(price_fn=lambda s: 2000.0)
        from execution import Executor, RateLimiter
        ex = Executor(sim, dry_run=True, label="TEST", notifier=lambda t: None,
                      sleep=lambda s: None, poll_timeout=2.0, poll_interval=0.05,
                      rate_limiter=RateLimiter(0), notional_usd=25.0)
        sig = {"side": "long", "symbol": SYM, "sl_price": 1990.0, "tp_price": 2020.0}
        pos_id = ex.on_signal(sig, signal_id=1)
        self.assertIsNotNone(pos_id)
        return ex

    def test_pide_confirmacion_y_cierra(self):
        ex = self._executor_with_position()
        ctx = self._ctx(executor=ex)
        out = handle_command("/close_all", MY_CHAT, ctx)
        self.assertIn("Confirma", out)
        self.assertEqual(len(storage.open_positions()), 1)  # aún no se ha cerrado
        out = handle_command("/close_all confirm", MY_CHAT, ctx)
        self.assertIn("Cierre total ejecutado", out)
        self.assertEqual(len(storage.open_positions()), 0)

    def test_confirmacion_expirada(self):
        ex = self._executor_with_position()
        ctx = self._ctx(executor=ex)
        handle_command("/close_all", MY_CHAT, ctx)
        ctx.pending_close_all_until = 0.0  # simular ventana expirada
        out = handle_command("/close_all confirm", MY_CHAT, ctx)
        self.assertIn("expirada", out)
        self.assertEqual(len(storage.open_positions()), 1)

    def test_close_all_sin_posiciones(self):
        from execution import Executor
        real = Executor(SimBingX(price_fn=lambda s: 2000.0), dry_run=True,
                        label="TEST", notifier=lambda t: None)
        ctx2 = self._ctx(executor=real)
        out = handle_command("/close_all", MY_CHAT, ctx2)
        self.assertIn("No hay posiciones", out)


if __name__ == "__main__":
    unittest.main()
