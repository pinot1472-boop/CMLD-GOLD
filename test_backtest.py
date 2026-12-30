"""Tests del motor de backtest: métricas, veredicto honesto y la garantía de que
la entrada es en el open de la vela SIGUIENTE a la señal (sin lookahead)."""
import unittest

import backtest
import clm_strategy
from backtest import BTConfig, compute_metrics, max_drawdown_pct, monte_carlo, sharpe_ratio, verdict_reasons


def _flat_candles(n, start_ts=0, step=900_000, price=2000.0):
    return [[start_ts + i * step, price, price + 5.0, price - 5.0, price, 1.0]
            for i in range(n)]


class TestMetrics(unittest.TestCase):
    def test_max_drawdown(self):
        curve = [(0, 100.0), (1, 120.0), (2, 90.0), (3, 130.0)]
        self.assertAlmostEqual(max_drawdown_pct(curve), 25.0)  # de 120 a 90

    def test_sharpe_signo(self):
        up = [(i, 100.0 + i) for i in range(10)]
        self.assertGreater(sharpe_ratio(up), 0)
        self.assertIsNone(sharpe_ratio([(0, 100.0)]))  # muy pocos puntos

    def test_compute_metrics_vacio(self):
        m = compute_metrics([], [], 1000.0)
        self.assertEqual(m["trades"], 0)
        self.assertEqual(m["final_equity"], 1000.0)

    def test_compute_metrics_con_trades(self):
        trades = [
            {"pnl": 30.0, "r": 1.0, "risk_usd": 30.0, "bars_held": 2},
            {"pnl": -15.0, "r": -0.5, "risk_usd": 30.0, "bars_held": 4},
            {"pnl": 45.0, "r": 1.5, "risk_usd": 30.0, "bars_held": 6},
        ]
        m = compute_metrics(trades, [(0, 1000.0), (1, 1060.0)], 1000.0)
        self.assertEqual(m["trades"], 3)
        self.assertAlmostEqual(m["net_pnl"], 60.0)
        self.assertAlmostEqual(m["profit_factor"], 75.0 / 15.0)
        self.assertAlmostEqual(m["win_rate"], 200.0 / 3.0)
        self.assertAlmostEqual(m["expectancy_r"], (1.0 - 0.5 + 1.5) / 3.0)
        self.assertAlmostEqual(m["final_equity"], 1060.0)

    def test_verdict_exige_los_minimos(self):
        m = compute_metrics([], [], 1000.0)
        reasons = verdict_reasons(m)
        self.assertTrue(any("profit factor" in r for r in reasons))
        self.assertTrue(any("trades" in r for r in reasons))
        good = {"profit_factor": 1.5, "max_dd_pct": 10.0, "trades": 250,
                "expectancy_r": 0.1}
        self.assertEqual(verdict_reasons(good), [])

    def test_monte_carlo_reproducible(self):
        trades = [{"r": r, "risk_usd": 10.0} for r in (1.0, -0.5, 0.8, -0.5, 1.2, -0.5, 0.9)]
        a = monte_carlo(trades, 0.5, 200, seed=42)
        b = monte_carlo(trades, 0.5, 200, seed=42)
        self.assertEqual(a, b)
        self.assertIsNone(monte_carlo(trades[:3], 0.5, 100, seed=1))  # <5 trades


class TestSimulateSinLookahead(unittest.TestCase):
    """La señal de la vela t debe ejecutarse en el OPEN de la vela t+1."""

    def _cfg(self, **kw):
        # use_sessions=True es imprescindible: el seguimiento de día/semana (y por
        # tanto PDH/PDL) vive en _update_sessions.
        kw.setdefault("clm_cfg", clm_strategy.CLMConfig(use_pw=False, bias_filter=False))
        kw.setdefault("timeframe", "15m")
        kw.setdefault("slippage_bps", 0.0)
        kw.setdefault("taker_fee_pct", 0.0)
        kw.setdefault("funding_fallback_pct", 0.0)
        kw.setdefault("equity_start", 10000.0)
        return BTConfig(**kw)

    def _sweep_short_series(self):
        """Día 0 con rango 1990..2010; vela del día 1 con mecha 2015 que barre el
        máximo previo y cierra en 2005 -> señal SHORT en el cierre de esa vela."""
        candles = []
        ts = 0
        for _ in range(96):  # día 0 completo (96 velas de 15m)
            candles.append([ts, 2000.0, 2010.0, 1990.0, 2000.0, 1.0])
            ts += 900_000
        candles.append([ts, 2005.0, 2015.0, 2004.0, 2005.0, 1.0])  # sweep -> SHORT
        signal_ts = ts
        ts += 900_000
        candles.append([ts, 2000.0, 2001.0, 1980.0, 1985.0, 1.0])  # open = entrada
        entry_ts = ts
        for _ in range(10):
            ts += 900_000
            candles.append([ts, 1985.0, 1986.0, 1950.0, 1955.0, 1.0])
        return candles, signal_ts, entry_ts, ts

    def test_entrada_en_el_open_siguiente_y_tp(self):
        candles, signal_ts, entry_ts, end_ts = self._sweep_short_series()
        trades, curve = backtest.simulate(candles, [], [], self._cfg(),
                                          start_ms=0, end_ms=end_ts)
        self.assertEqual(len(trades), 1)
        t = trades[0]
        self.assertEqual(t["side"], "short")
        self.assertEqual(t["entry_ts"], entry_ts)        # open de la vela t+1
        self.assertGreater(t["entry_ts"], signal_ts)     # nunca en la vela de la señal
        self.assertAlmostEqual(t["entry"], 2000.0)       # open sin slippage
        self.assertEqual(t["reason"], "tp")
        self.assertGreater(t["pnl"], 0.0)

    def test_sl_y_tp_en_la_misma_vela_cuenta_sl(self):
        candles = _flat_candles(96)                       # rango 1995..2005
        ts = candles[-1][0] + 900_000
        candles.append([ts, 1995.0, 1996.0, 1985.0, 2000.0, 1.0])  # barre PDL -> LONG
        ts += 900_000
        candles.append([ts, 2000.0, 2001.0, 1999.0, 2000.0, 1.0])  # open = entrada
        ts += 900_000
        candles.append([ts, 2000.0, 2030.0, 1980.0, 2010.0, 1.0])  # toca SL y TP
        ts += 900_000
        for _ in range(6):
            candles.append([ts, 2010.0, 2011.0, 2009.0, 2010.0, 1.0])
            ts += 900_000
        trades, _ = backtest.simulate(candles, [], [], self._cfg(),
                                      start_ms=0, end_ms=ts)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["side"], "long")
        self.assertEqual(trades[0]["reason"], "sl")  # SL tiene prioridad
        self.assertLess(trades[0]["pnl"], 0.0)


if __name__ == "__main__":
    unittest.main()
