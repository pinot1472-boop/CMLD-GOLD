"""Tests del núcleo: estrategia CLM pura (sin lookahead) y configuración validada."""
import unittest

import pydantic

import clm_strategy
from config import Settings


class TestCLMStrategy(unittest.TestCase):
    def _state(self, **kw):
        kw.setdefault("use_sessions", False)
        kw.setdefault("use_pw", False)
        return clm_strategy.CLMState(clm_strategy.CLMConfig(**kw), 900)

    def _feed_flat(self, state, n=20, price=2000.0):
        for i in range(n):
            state.on_bar(i * 900_000, price, price + 1, price - 1, price, 1.0)

    def test_sweep_de_maximos_genera_short(self):
        st = self._state()
        self._feed_flat(st)
        st.set_prev_day(2010.0, 1990.0)
        sig = st.on_bar(20 * 900_000, 2000.0, 2015.0, 1999.0, 2000.0, 1.0)
        self.assertIsNotNone(sig)
        self.assertEqual(sig["dir"], -1)  # sweep de máximos -> SHORT
        self.assertAlmostEqual(sig["stop"], 2018.5)  # mecha + buffer 3.5
        self.assertAlmostEqual(sig["target"], 2000.0 - 1.5 * (2018.5 - 2000.0))
        # el nivel se consume: repetirlo no vuelve a disparar
        self.assertIsNone(st.on_bar(21 * 900_000, 2000.0, 2015.0, 1999.0, 2000.0, 1.0))

    def test_sweep_de_minimos_genera_long(self):
        st = self._state()
        self._feed_flat(st)
        st.set_prev_day(2010.0, 1990.0)
        sig = st.on_bar(20 * 900_000, 2000.0, 2001.0, 1985.0, 2000.0, 1.0)
        self.assertIsNotNone(sig)
        self.assertEqual(sig["dir"], 1)  # sweep de mínimos -> LONG
        self.assertAlmostEqual(sig["stop"], 1981.5)  # mecha - buffer

    def test_filtro_sesgo_bloquea(self):
        st = self._state()
        self._feed_flat(st)
        st.set_prev_day(2010.0, 1990.0)
        # sweep de máximos -> dirección -1; sesgo +1 debe bloquear la señal
        sig = st.on_bar(20 * 900_000, 2000.0, 2015.0, 1999.0, 2000.0, 1.0, bias_mid=1)
        self.assertIsNone(sig)

    def test_bias_at_sin_lookahead(self):
        ts = [0, 1000, 2000]
        vals = [1, -1, 1]
        # vela de entrada en 2000 (step 1000): solo la vela ts=1000 ya cerró (1000+1000<=2000)
        self.assertEqual(clm_strategy.bias_at(ts, vals, 2000, 1000), -1)
        # en ts=1000 solo puede usar la de ts=0
        self.assertEqual(clm_strategy.bias_at(ts, vals, 1000, 1000), 1)
        self.assertEqual(clm_strategy.bias_at([], [], 5, 1000), 0)

    def test_atr_series(self):
        out = clm_strategy.atr_series([10.0] * 20, [8.0] * 20, [9.0] * 20)
        self.assertTrue(all(v is None for v in out[:14]))
        self.assertAlmostEqual(out[14], 2.0)  # TR constante = 2


class TestConfig(unittest.TestCase):
    def test_rango_invalido_falla(self):
        with self.assertRaises(pydantic.ValidationError):
            Settings(scan_interval_seconds=1)  # ge=10

    def test_trading_real_sin_claves_falla(self):
        with self.assertRaises(pydantic.ValidationError):
            Settings(enable_trading=True, dry_run=False,
                     bingx_api_key="", bingx_api_secret="")

    def test_variantes_si_como_true(self):
        self.assertTrue(Settings(dry_run="si").dry_run)
        self.assertTrue(Settings(dry_run="sí").dry_run)

    def test_repr_enmascara_secretos(self):
        s = Settings(bingx_api_key="SECRETO123", bingx_api_secret="OTROSECRETO")
        r = repr(s)
        self.assertNotIn("SECRETO123", r)
        self.assertNotIn("OTROSECRETO", r)
        self.assertIn("***", r)

    def test_timeframe_invalido_falla(self):
        with self.assertRaises(pydantic.ValidationError):
            Settings(clm_timeframe="7m")


if __name__ == "__main__":
    unittest.main()
