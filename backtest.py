"""Backtest honesto del CLM Gold Bot (FASE equivalente a la 3 del encargo).

Principios (reglas 2, 7 y 10):
- La señal es clm_strategy.CLMState + bias_at sobre velas CERRADAS: exactamente
  el mismo código que el vivo. Sin lookahead: la señal de la vela t solo usa
  velas <= t y la entrada se ejecuta en el OPEN de la vela t+1 (con slippage).
- Costes: comisión taker en entrada y salida, slippage en bps a ambos lados y
  funding cada 8h mientras hay posición (long paga, short cobra; costo constante
  configurable si no hay histórico de funding). Si SL y TP caen en la misma vela,
  cuenta SL. Gap adversa en el open: se ejecuta al open (peor que el nivel).
- Sizing idéntico al vivo: riesgo RISK_PER_TRADE_PCT del equity según la
  distancia al SL, sin piramidar (1 posición; las señales con posición abierta
  se ignoran, igual que open_position_for_symbol en el vivo).
- IS/OOS por corte temporal (backtest_is_fraction) y Monte Carlo de drawdown.
- Informe honesto (BACKTEST_REPORT.md): si la estrategia pierde dinero o no
  cumple los mínimos, lo dice sin maquillar.

Uso:
  python backtest.py                      # descarga (o reusa caché) y ejecuta
  python backtest.py --days 40            # ventana del backtest
  python backtest.py --offline            # solo caché, sin red
"""
import argparse
import logging
import os
import random
import sqlite3
import statistics
import sys
import time
from contextlib import closing

import clm_strategy
import exchange
from config import (
    BACKTEST_DAYS,
    BACKTEST_EQUITY_START,
    BACKTEST_FUNDING_FALLBACK_PCT,
    BACKTEST_IS_FRACTION,
    BACKTEST_MONTE_CARLO_N,
    BACKTEST_SEED,
    BACKTEST_SLIPPAGE_BPS,
    BACKTEST_TAKER_FEE_PCT,
    CLM_BIAS_TIMEFRAME,
    CLM_SYMBOL,
    CLM_TIMEFRAME,
    DB_PATH,
    RISK_PER_TRADE_PCT,
)

logger = logging.getLogger("backtest")

MS_15M = 900_000
MS_1H = 3_600_000
MS_8H = 28_800_000
MS_DAY = 86_400_000
TF_STEP_MS = {"5m": 300_000, "15m": 900_000, "30m": 1_800_000,
              "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000}
TF_SEC = {"5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "2h": 7200, "4h": 14400}


def cache_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "backtest_cache.db")


def _connect():
    return sqlite3.connect(cache_path(), timeout=30)


def init_cache():
    with closing(_connect()) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS candles (
            symbol TEXT NOT NULL, timeframe TEXT NOT NULL, ts INTEGER NOT NULL,
            open REAL, high REAL, low REAL, close REAL, volume REAL,
            PRIMARY KEY (symbol, timeframe, ts))""")


def save_candles(symbol: str, timeframe: str, candles: list) -> None:
    if not candles:
        return
    with closing(_connect()) as conn, conn:
        conn.executemany(
            "INSERT OR REPLACE INTO candles (symbol, timeframe, ts, open, high, low, close, volume) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [(symbol, timeframe, c[0], c[1], c[2], c[3], c[4], c[5]) for c in candles])


def load_candles(symbol: str, timeframe: str, start_ms: int, end_ms: int) -> list:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT ts, open, high, low, close, volume FROM candles "
            "WHERE symbol=? AND timeframe=? AND ts>=? AND ts<=? ORDER BY ts",
            (symbol, timeframe, start_ms, end_ms)).fetchall()
    return [list(r) for r in rows]


def load_or_fetch(client, symbol: str, timeframe: str, start_ms: int, end_ms: int,
                  offline: bool = False) -> list:
    expected = max(1, int((end_ms - start_ms) / TF_STEP_MS[timeframe]) - 2)
    candles = load_candles(symbol, timeframe, start_ms, end_ms)
    if len(candles) >= expected * 0.9:
        return candles
    if offline or client is None:
        raise SystemExit(f"histórico cacheado insuficiente para {symbol} {timeframe} "
                         f"({len(candles)}/{expected} velas); ejecuta con red")
    logger.info("%s %s: descargando %d velas (%d en caché)", symbol, timeframe, expected, len(candles))
    downloaded = exchange.fetch_candles_range(client, symbol, timeframe, start_ms, end_ms)
    save_candles(symbol, timeframe, downloaded)
    return downloaded


class BTConfig:
    """Parámetros del backtest (mismos de riesgo que el vivo)."""

    def __init__(self, equity_start=BACKTEST_EQUITY_START,
                 risk_per_trade_pct=RISK_PER_TRADE_PCT,
                 taker_fee_pct=BACKTEST_TAKER_FEE_PCT,
                 slippage_bps=BACKTEST_SLIPPAGE_BPS,
                 funding_fallback_pct=BACKTEST_FUNDING_FALLBACK_PCT,
                 max_total_exposure_pct=100.0, clm_cfg=None, timeframe=CLM_TIMEFRAME):
        self.equity_start = float(equity_start)
        self.risk_per_trade_pct = float(risk_per_trade_pct)
        self.taker_fee_pct = float(taker_fee_pct)
        self.slippage_bps = float(slippage_bps)
        self.funding_fallback_pct = float(funding_fallback_pct)
        self.max_total_exposure_pct = float(max_total_exposure_pct)
        self.clm_cfg = clm_cfg
        self.timeframe = timeframe


def _unrealized(position, price):
    if not position:
        return 0.0
    return position["qty"] * (price - position["entry"]) * position["dir"]


def simulate(m5, bias_ts, bias_values, cfg: BTConfig, start_ms, end_ms):
    """Replica el vivo vela a vela sobre velas CERRADAS. Devuelve (trades, curve).

    Garantías de honestidad (testeadas en test_backtest.py):
    - La señal de la vela t usa solo velas <= t; la entrada es el OPEN de t+1.
    - SL y TP en la misma vela: cuenta SL. Gap adversa en el open: se ejecuta al
      open (peor que el nivel); gap que salta el SL antes de entrar: trade inválido.
    - Comisión taker en entrada y salida, slippage en ambos lados, funding cada 8h
      (long paga, short cobra; costo constante configurable).
    - Timeout a max_bars velas (cierre en el close), como el modelo del Pine.
    - Sin piramidar: con posición abierta las señales se ignoran (como el vivo).
    """
    tf_sec = TF_SEC[cfg.timeframe]
    bias_step_ms = TF_SEC[CLM_BIAS_TIMEFRAME] * 1000
    slip = cfg.slippage_bps / 10000.0
    fee = cfg.taker_fee_pct / 100.0
    funding_rate = cfg.funding_fallback_pct / 100.0
    state = clm_strategy.CLMState(cfg.clm_cfg, tf_sec)
    trades, curve = [], []
    equity = cfg.equity_start
    position = None
    pending = None
    last_day = None
    last_in_window = None  # (ts, close) de la última vela DENTRO de la ventana

    def close_position(exit_price, reason, ts):
        nonlocal equity, position
        pos = position
        position = None
        exit_slip = -slip if pos["dir"] == 1 else slip
        fill = exit_price * (1 + exit_slip)
        exit_fee = pos["qty"] * fill * fee
        gross = pos["qty"] * (fill - pos["entry"]) * pos["dir"]
        pnl = gross - pos["fees"] - exit_fee - pos["funding"]
        equity += pnl
        trades.append({
            "symbol": CLM_SYMBOL, "side": "long" if pos["dir"] == 1 else "short",
            "entry_ts": pos["entry_ts"], "exit_ts": ts,
            "entry": pos["entry"], "exit": fill, "qty": pos["qty"],
            "fees": pos["fees"] + exit_fee, "funding": pos["funding"],
            "pnl": pnl, "risk_usd": pos["risk_usd"], "reason": reason,
            "r": pnl / pos["risk_usd"] if pos["risk_usd"] > 0 else 0.0,
            "bars_held": pos["bars"],
        })

    for ts, o, h, low, c, v in m5:
        if ts > end_ms:
            break
        day = ts // MS_DAY
        if last_day is not None and day != last_day:
            curve.append((last_day * MS_DAY + MS_DAY - 1, equity + _unrealized(position, c)))
        last_day = day
        last_in_window = (ts, c)
        bias = clm_strategy.bias_at(bias_ts, bias_values, ts, bias_step_ms)
        if ts < start_ms:  # warmup: alimenta el estado, no opera
            state.on_bar(ts, o, h, low, c, v, bias_mid=bias)
            continue
        # 1) funding cada 8h con posición abierta (long paga, short cobra)
        if position is not None and ts % MS_8H == 0:
            position["funding"] += position["qty"] * position["entry"] * funding_rate * position["dir"]
        # 2) entrada en el open de la vela siguiente a la señal
        if pending is not None and position is None:
            sig = pending
            pending = None
            direction = sig["dir"]
            fill = o * (1 + slip) if direction == 1 else o * (1 - slip)
            gapped_through_stop = ((direction == 1 and fill <= sig["stop"])
                                   or (direction == -1 and fill >= sig["stop"]))
            if gapped_through_stop:
                pass  # gap que salta el SL: entrada inválida, se descarta
            else:
                risk_usd = equity * cfg.risk_per_trade_pct / 100.0
                per_unit = abs(fill - sig["stop"])
                qty = risk_usd / per_unit if per_unit > 0 else 0.0
                qty = min(qty, equity * cfg.max_total_exposure_pct / 100.0 / fill)
                if qty > 0:
                    position = {"qty": qty, "dir": direction, "entry": fill, "entry_ts": ts,
                                "stop": sig["stop"], "target": sig["target"],
                                "risk_usd": risk_usd, "fees": qty * fill * fee,
                                "funding": 0.0, "bars": 0}
                    if ((direction == 1 and fill >= sig["target"])
                            or (direction == -1 and fill <= sig["target"])):
                        close_position(o, "tp_gap", ts)  # gap favorable: TP en el open
        # 3) SL/TP y timeout de la posición (SL primero; misma vela -> SL)
        if position is not None:
            position["bars"] += 1
            d = position["dir"]
            if d == 1:
                if o <= position["stop"]:
                    close_position(o, "sl_gap", ts)
                elif low <= position["stop"]:
                    close_position(position["stop"], "sl", ts)
                elif o >= position["target"]:
                    close_position(o, "tp_gap", ts)
                elif h >= position["target"]:
                    close_position(position["target"], "tp", ts)
            else:
                if o >= position["stop"]:
                    close_position(o, "sl_gap", ts)
                elif h >= position["stop"]:
                    close_position(position["stop"], "sl", ts)
                elif o <= position["target"]:
                    close_position(o, "tp_gap", ts)
                elif low <= position["target"]:
                    close_position(position["target"], "tp", ts)
            if position is not None and position["bars"] >= cfg.clm_cfg.max_bars:
                close_position(c, "timeout", ts)
        # 4) señal de la vela CERRADA t -> entrada en el open de t+1
        sig = state.on_bar(ts, o, h, low, c, v, bias_mid=bias)
        if sig is not None and position is None and pending is None:
            pending = sig
    if position is not None and last_in_window is not None:
        close_position(last_in_window[1], "fin_de_ventana", last_in_window[0])
    if last_day is not None:
        curve.append((last_day * MS_DAY + MS_DAY - 1, equity))
    return trades, curve


# ---------- métricas y estadística ----------

def max_drawdown_pct(curve):
    """Máximo drawdown (%) de una curva de equity [(ts, equity)]."""
    peak = None
    max_dd = 0.0
    for _, equity in curve:
        if peak is None or equity > peak:
            peak = equity
        if peak and peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak * 100.0)
    return max_dd


def sharpe_ratio(curve):
    """Sharpe anualizado (rf=0) desde los puntos diarios de la curva."""
    equities = [e for _, e in curve]
    if len(equities) < 3:
        return None
    returns = [equities[i] / equities[i - 1] - 1
               for i in range(1, len(equities)) if equities[i - 1] > 0]
    if len(returns) < 2:
        return None
    std = statistics.pstdev(returns)
    if std == 0:
        return None
    return statistics.mean(returns) / std * (365 ** 0.5)


def compute_metrics(trades, curve, equity_start):
    n = len(trades)
    base = {"trades": n, "net_pnl": 0.0, "net_pct": 0.0, "expectancy_r": 0.0,
            "profit_factor": None, "max_dd_pct": max_drawdown_pct(curve) if curve else 0.0,
            "sharpe": sharpe_ratio(curve) if curve else None, "win_rate": 0.0,
            "avg_win": 0.0, "avg_loss": 0.0, "avg_hold_bars": 0.0,
            "final_equity": equity_start}
    if n == 0:
        return base
    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gross_win = sum(wins)
    gross_loss = -sum(losses)
    rs = [t["r"] for t in trades if t["risk_usd"] > 0]
    base.update({
        "net_pnl": sum(pnls),
        "net_pct": (sum(pnls) / equity_start * 100.0) if equity_start else 0.0,
        "expectancy_r": statistics.mean(rs) if rs else 0.0,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0
                         else (float("inf") if gross_win > 0 else None),
        "win_rate": len(wins) / n * 100.0,
        "avg_win": (gross_win / len(wins)) if wins else 0.0,
        "avg_loss": (sum(losses) / len(losses)) if losses else 0.0,
        "avg_hold_bars": statistics.mean([t["bars_held"] for t in trades]),
        "final_equity": equity_start + sum(pnls)})
    return base


def slice_curve(curve, start_ts, end_ts):
    return [(ts, eq) for ts, eq in curve if start_ts <= ts <= end_ts]


def monte_carlo(trades, cfg_risk_pct, n_sim, seed):
    """Remuestreo de los múltiplos R (con reemplazo): distribución del máximo
    drawdown y probabilidad de terminar en pérdidas."""
    rs = [t["r"] for t in trades if t["risk_usd"] > 0]
    if len(rs) < 5:
        return None
    rng = random.Random(seed)
    risk_pct = cfg_risk_pct / 100.0
    dds = []
    negative = 0
    for _ in range(n_sim):
        equity = 1.0
        peak = 1.0
        max_dd = 0.0
        for r in rng.choices(rs, k=len(rs)):
            equity *= (1 + r * risk_pct)
            peak = max(peak, equity)
            if peak > 0:
                max_dd = max(max_dd, (peak - equity) / peak)
        dds.append(max_dd * 100.0)
        negative += 1 if equity < 1.0 else 0
    dds.sort()

    def pct(p):
        return dds[min(len(dds) - 1, int(p / 100 * len(dds)))]

    return {"n_sims": n_sim, "dd_p50": pct(50), "dd_p95": pct(95),
            "p_dd_gt_20": sum(1 for d in dds if d > 20) / len(dds) * 100.0,
            "p_negative": negative / len(dds) * 100.0}


GATES = {"min_pf": 1.3, "max_dd_pct": 20.0, "min_trades": 200}


def verdict_reasons(metrics):
    """Motivos por los que NO se cumplen los mínimos (vacío = cumple)."""
    reasons = []
    pf = metrics["profit_factor"]
    if pf is None or (pf != float("inf") and pf < GATES["min_pf"]):
        reasons.append(f"profit factor {pf if pf is not None else '—'} < {GATES['min_pf']}")
    if metrics["max_dd_pct"] > GATES["max_dd_pct"]:
        reasons.append(f"max drawdown {metrics['max_dd_pct']:.1f}% > {GATES['max_dd_pct']:.0f}%")
    if metrics["trades"] < GATES["min_trades"]:
        reasons.append(f"{metrics['trades']} trades < {GATES['min_trades']}")
    if metrics["expectancy_r"] <= 0:
        reasons.append(f"expectativa {metrics['expectancy_r']:+.3f}R ≤ 0")
    return reasons


def metrics_table(rows):
    """rows: [(etiqueta, métricas)]. PF/Sharpe de segmentos sin curva: '—'."""
    lines = ["| Segmento | Trades | Neto USDT | Neto % | Expect. R | PF | Max DD % | Sharpe | Win % |",
             "|---|---|---|---|---|---|---|---|---|"]
    for label, m in rows:
        pf = m["profit_factor"]
        pf_s = "∞" if pf == float("inf") else (f"{pf:.2f}" if pf else "—")
        sharpe = f"{m['sharpe']:.2f}" if m["sharpe"] is not None else "—"
        dd = f"{m['max_dd_pct']:.1f}" if m["trades"] else "—"
        lines.append(f"| {label} | {m['trades']} | {m['net_pnl']:+,.2f} | {m['net_pct']:+.2f}% | "
                     f"{m['expectancy_r']:+.3f} | {pf_s} | {dd} | {sharpe} | {m['win_rate']:.1f}% |")
    return "\n".join(lines)


def build_report(ctx):
    """Informe markdown completo y honesto. ctx: dict con todos los resultados."""
    cfg = ctx["cfg"]
    lines = []
    add = lines.append
    add("# Backtest honesto — CLM Gold Bot (oro, perpetuos de BingX)")
    add("")
    add(f"- **Fecha de ejecución**: {ctx['run_date']}")
    add(f"- **Símbolo**: {ctx['symbol']} · TF entrada {ctx['timeframe']} · sesgo {ctx['bias_tf']}")
    add(f"- **Ventana**: {ctx['window_days']} días "
        f"({time.strftime('%Y-%m-%d', time.gmtime(ctx['start_ms'] / 1000))} → "
        f"{time.strftime('%Y-%m-%d', time.gmtime(ctx['end_ms'] / 1000))}) · "
        f"warmup {ctx['warmup_days']} días")
    add(f"- **Equity inicial**: {cfg.equity_start:,.0f} USDT · riesgo por operación "
        f"{cfg.risk_per_trade_pct}% (según distancia al SL) · R objetivo {ctx['r_target']:g} · "
        f"timeout {ctx['max_bars']} velas · buffer SL ${ctx['buffer_usd']:g}")
    add(f"- **Costes**: comisión taker {cfg.taker_fee_pct}% por lado "
        f"(**sin verificar** contra docs oficiales; validar en VST antes de real), "
        f"slippage {cfg.slippage_bps:g} bps por lado, funding {cfg.funding_fallback_pct:g}%/8h "
        f"(long paga, short cobra)")
    add("- **Señal**: `clm_strategy.CLMState` sobre velas CERRADAS (exactamente el mismo código "
        "que el vivo). Entrada en el open de la vela siguiente a la señal. SL y TP en la misma "
        "vela: cuenta SL. Gaps: ejecución al open (adverso) o descarte (gap que salta el SL).")
    add("")
    add("## Resumen global")
    add("")
    add(metrics_table([("Full periodo", ctx["metrics_full"]),
                       (f"In-sample (primer {ctx['is_fraction']:.0%})", ctx["is_metrics"]),
                       ("Out-of-sample (resto)", ctx["oos_metrics"])]))
    add("")
    if ctx["variants"]:
        add("## Experimentos (una hipótesis a la vez, misma ventana)")
        add("")
        add("Cada variante cambia UN parámetro respecto a la base. Se reportan TODAS, ganen o "
            "pierdan (sin cherry-picking silencioso).")
        add("")
        add(metrics_table([(name, m) for name, m in ctx["variants"]]))
        add("")
    add("## Desglose por mes (UTC, full periodo)")
    add("")
    by_month = {}
    for t in ctx["trades_full"]:
        by_month.setdefault(time.strftime("%Y-%m", time.gmtime(t["exit_ts"] / 1000)), []).append(t)
    add(metrics_table([(month, compute_metrics(trades, [], cfg.equity_start))
                       for month, trades in sorted(by_month.items())]))
    add("")
    add("## Desglose por dirección y motivo de cierre")
    add("")
    by_side = {}
    for t in ctx["trades_full"]:
        by_side.setdefault(t["side"], []).append(t)
    add(metrics_table([(f"{side} ({len(ts)} trades)",
                        compute_metrics(ts, [], cfg.equity_start))
                       for side, ts in sorted(by_side.items())]))
    add("")
    reasons_count = {}
    for t in ctx["trades_full"]:
        reasons_count[t["reason"]] = reasons_count.get(t["reason"], 0) + 1
    add("Motivos de cierre: " + (" · ".join(f"{k}: {v}" for k, v in sorted(reasons_count.items()))
                                 or "sin trades"))
    add("")
    if ctx["mc"]:
        mc = ctx["mc"]
        add("## Monte Carlo del drawdown (remuestreo de múltiplos R)")
        add("")
        add(f"- Simulaciones: {mc['n_sims']} (semilla {ctx['seed']})")
        add(f"- Max drawdown mediano: **{mc['dd_p50']:.1f}%** · p95: **{mc['dd_p95']:.1f}%**")
        add(f"- Probabilidad de drawdown > 20%: **{mc['p_dd_gt_20']:.1f}%**")
        add(f"- Probabilidad de terminar en pérdidas: **{mc['p_negative']:.1f}%**")
        add("")
    add("## Veredicto honesto")
    add("")
    add(f"Mínimos exigibles: PF ≥ {GATES['min_pf']}, max DD ≤ {GATES['max_dd_pct']:.0f}%, "
        f"≥ {GATES['min_trades']} trades, expectativa > 0 (evaluados en OUT-OF-SAMPLE).")
    add("")
    reasons = ctx["verdict_reasons"]
    if reasons:
        add("**NO SE CUMPLEN los mínimos en out-of-sample.** Motivos: " + "; ".join(reasons) + ".")
        add("")
        add("Decisión: **no procede pasar a dinero real con esta configuración**. La estrategia "
            "no tiene ventaja demostrada en la ventana testeada. Opciones: más histórico, "
            "refinar hipótesis (una a una, aceptando solo lo que mejore OOS) o descartarla.")
    else:
        add("Se cumplen los mínimos en out-of-sample. Esto NO autoriza dinero real: faltan la "
            "verificación de costes/endpoints en VST y el paper-trading ≥ 4 semanas con "
            "comparación paper vs backtest (CHECKLISTS.md).")
    add("")
    add("## Limitaciones (leer siempre)")
    add("")
    add("- **Un solo símbolo y ventana corta**: el histórico 15m de BingX para este perp es "
        "limitado; la muestra de trades es pequeña y el valor estadístico del veredicto es débil.")
    add("- **Comisiones y slippage son hipótesis**, no mediciones (taker sin verificar; el "
        "slippage en barridos de oro puede ser mayor).")
    add("- **Funding constante**: sin histórico de funding en el backtest; se usa el costo "
        "constante configurable (conservador para longs, favorable para shorts).")
    add("- La liquidación no se modela (el SL va holgado por diseño; verificar en VST).")
    add("- El sesgo usa velas 1h CERRADAS estrictamente anteriores a la vela de entrada "
        "(más conservador que el Pine, que usa request.security con lookahead).")
    add("- Si se elige una variante mirando OOS hay sesgo de selección: se reportan todas las "
        "pruebas y la decisión final requiere más datos.")
    return "\n".join(lines)


# ---------- ejecución ----------

def _variant_cfg(base, **overrides):
    """Copia la CLMConfig base cambiando UN parámetro (una hipótesis a la vez)."""
    c = clm_strategy.CLMConfig(
        sw_len=base.sw_len, b_len=base.b_len, buffer_usd=base.buffer_usd,
        r_target=base.r_target, max_bars=base.max_bars, eq_tol=base.eq_tol,
        mrg_tol=base.mrg_tol, max_levels=base.max_levels, use_sessions=base.use_sessions,
        use_pd=base.use_pd, use_pw=base.use_pw, use_eq=base.use_eq,
        bias_filter=base.bias_filter, max_risk_pct=base.max_risk_pct)
    for key, value in overrides.items():
        setattr(c, key, value)
    return c


VARIANTS = [
    ("Base (sesgo ON, sesiones ON, R=1.5)", {}),
    ("Sin filtro de sesgo", {"bias_filter": False}),
    ("Sin sesiones (solo PD/PW/EQ)", {"use_sessions": False}),
    ("R objetivo 2.0", {"r_target": 2.0}),
    ("R objetivo 1.0", {"r_target": 1.0}),
    ("Sin EQH/EQL", {"use_eq": False}),
]


def prepare(client, symbol, days, offline):
    """Descarga (o reusa caché) velas de entrada y de sesgo con warmup.
    Devuelve (m5, bias_ts, bias_values, start_ms, end_ms)."""
    init_cache()
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - days * MS_DAY
    warmup_ms = 14 * MS_DAY
    m5 = load_or_fetch(client, symbol, CLM_TIMEFRAME, start_ms - warmup_ms, end_ms, offline)
    bias_raw = load_or_fetch(client, symbol, CLM_BIAS_TIMEFRAME,
                             start_ms - warmup_ms - 14 * MS_DAY, end_ms, offline)
    bias_step = TF_SEC[CLM_BIAS_TIMEFRAME] * 1000
    bias_closed = [c for c in bias_raw if c[0] + bias_step <= end_ms]
    bias_ts = [c[0] for c in bias_closed]
    from main import build_clm_config
    bias_values = clm_strategy.bias_series(bias_closed, build_clm_config().b_len)
    m5_closed = [c for c in m5 if c[0] + TF_SEC[CLM_TIMEFRAME] * 1000 <= end_ms]
    if len(m5_closed) < 100:
        raise SystemExit(f"histórico insuficiente: {len(m5_closed)} velas {CLM_TIMEFRAME}")
    return m5_closed, bias_ts, bias_values, start_ms, end_ms


def main():
    parser = argparse.ArgumentParser(description="Backtest honesto del CLM Gold Bot")
    parser.add_argument("--days", type=int, default=BACKTEST_DAYS)
    parser.add_argument("--symbol", default=CLM_SYMBOL)
    parser.add_argument("--offline", action="store_true", help="no usar red; solo caché")
    parser.add_argument("--no-variants", action="store_true", help="saltar los experimentos")
    parser.add_argument("--report", default="BACKTEST_REPORT.md")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    from main import build_clm_config
    clm_cfg = build_clm_config()
    cfg = BTConfig(clm_cfg=clm_cfg)
    client = None if args.offline else exchange.create_clients()["bingx"]
    m5, bias_ts, bias_values, start_ms, end_ms = prepare(
        client, args.symbol, args.days, args.offline)
    logger.info("%d velas %s en ventana (%s → %s UTC)", len(m5), CLM_TIMEFRAME,
                time.strftime("%Y-%m-%d %H:%M", time.gmtime(start_ms / 1000)),
                time.strftime("%Y-%m-%d %H:%M", time.gmtime(end_ms / 1000)))

    trades, curve = simulate(m5, bias_ts, bias_values, cfg, start_ms, end_ms)
    split_ts = start_ms + (end_ms - start_ms) * BACKTEST_IS_FRACTION
    is_trades = [t for t in trades if t["exit_ts"] <= split_ts]
    oos_trades = [t for t in trades if t["exit_ts"] > split_ts]
    metrics_full = compute_metrics(trades, curve, cfg.equity_start)
    is_metrics = compute_metrics(is_trades, slice_curve(curve, start_ms, split_ts), cfg.equity_start)
    oos_metrics = compute_metrics(oos_trades, slice_curve(curve, split_ts, end_ms), cfg.equity_start)

    variants = []
    if not args.no_variants:
        for name, overrides in VARIANTS:
            vcfg = BTConfig(clm_cfg=_variant_cfg(clm_cfg, **overrides))
            vtrades, vcurve = simulate(m5, bias_ts, bias_values, vcfg, start_ms, end_ms)
            variants.append((name, compute_metrics(vtrades, vcurve, vcfg.equity_start)))
            logger.info("variante %-40s -> %d trades, neto %+.2f%%",
                        name, variants[-1][1]["trades"], variants[-1][1]["net_pct"])

    mc = monte_carlo(trades, cfg.risk_per_trade_pct, BACKTEST_MONTE_CARLO_N, BACKTEST_SEED)
    ctx = {
        "run_date": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "symbol": args.symbol, "timeframe": CLM_TIMEFRAME, "bias_tf": CLM_BIAS_TIMEFRAME,
        "window_days": args.days, "warmup_days": 14,
        "start_ms": start_ms, "end_ms": end_ms, "cfg": cfg,
        "r_target": clm_cfg.r_target, "max_bars": clm_cfg.max_bars,
        "buffer_usd": clm_cfg.buffer_usd, "is_fraction": BACKTEST_IS_FRACTION,
        "trades_full": trades, "metrics_full": metrics_full,
        "is_metrics": is_metrics, "oos_metrics": oos_metrics,
        "variants": variants, "mc": mc, "seed": BACKTEST_SEED,
        "verdict_reasons": verdict_reasons(oos_metrics),
    }
    report = build_report(ctx)
    with open(args.report, "w", encoding="utf-8") as fh:
        fh.write(report + "\n")
    print(report)
    print(f"\nInforme escrito en {os.path.abspath(args.report)}")


if __name__ == "__main__":
    main()
