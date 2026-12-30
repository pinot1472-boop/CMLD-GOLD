"""CLM Gold Bot — Cartel Liquidity Model sobre oro (perpetuos de BingX).

Señal: sweep de liquidez + reclaim en velas CERRADAS (port del ENGINE 8 del Pine
"CARTEL LIQUIDITY MODEL PRO · THE XAU CARTEL"). Por defecto (DRY_RUN=true y
ENABLE_TRADING=false) solo avisa por Telegram; con DRY_RUN=true NUNCA se envían
órdenes reales aunque ENABLE_TRADING=true (usa el exchange simulado sim_exchange.py
con precios públicos reales de BingX). Ver .env.example, PROGRESO.md y CHECKLISTS.md.
"""
import argparse
import logging
import os
import signal
import sys
import threading
import time

import clm_strategy
import exchange
import execution
import logging_setup
import notify
import risk
import storage
from config import (
    BINGX_API_KEY,
    BINGX_API_SECRET,
    BINGX_VST,
    CLM_BIAS_FILTER,
    CLM_BIAS_TIMEFRAME,
    CLM_BUFFER_USD,
    CLM_COOLDOWN_MINUTES,
    CLM_EQ_TOL,
    CLM_HISTORY_DAYS,
    CLM_MAX_BARS,
    CLM_MAX_LEVELS,
    CLM_MAX_RISK_PCT,
    CLM_MRG_TOL,
    CLM_R_TARGET,
    CLM_SW_LEN,
    CLM_SYMBOL,
    CLM_TIMEFRAME,
    CLM_USE_EQ,
    CLM_USE_PD,
    CLM_USE_PW,
    CLM_USE_SESSIONS,
    DRY_RUN,
    ENABLE_TRADING,
    ERROR_ALERT_COOLDOWN_SECONDS,
    HEARTBEAT_INTERVAL_SECONDS,
    HEARTBEAT_TELEGRAM_HOURS,
    LOG_FORMAT,
    LOG_LEVEL,
    RECONCILE_INTERVAL_SECONDS,
    SCAN_INTERVAL_SECONDS,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    TELEGRAM_COMMANDS,
    TRADE_LEVERAGE,
)

logger = logging.getLogger("bot")

SHUTDOWN = threading.Event()  # lo activa SIGTERM/SIGINT: apagado limpio del bucle

TF_SECONDS = {"5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "2h": 7200, "4h": 14400}


def fmt_ts(ts_ms) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts_ms / 1000)) if ts_ms else "-"


def install_signal_handlers() -> None:
    """SIGTERM (redeploy de Railway) e SIGINT/SIGBREAK (local): detener el bucle
    limpiamente. Las órdenes protectoras (SL/TP) se quedan en el exchange a
    propósito: protegen las posiciones abiertas durante el reinicio."""
    def handler(signum, _frame):
        logger.warning("Señal %s recibida: apagado limpio en curso...", signum)
        SHUTDOWN.set()
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            signal.signal(number, handler)
        except (ValueError, OSError):
            pass  # plataforma que no soporta esa señal


def build_clm_config() -> clm_strategy.CLMConfig:
    """CLMConfig desde la configuración validada (sw_len=0 -> None = automático)."""
    return clm_strategy.CLMConfig(
        sw_len=CLM_SW_LEN or None, b_len=3, buffer_usd=CLM_BUFFER_USD,
        r_target=CLM_R_TARGET, max_bars=CLM_MAX_BARS, eq_tol=CLM_EQ_TOL,
        mrg_tol=CLM_MRG_TOL, max_levels=CLM_MAX_LEVELS, use_sessions=CLM_USE_SESSIONS,
        use_pd=CLM_USE_PD, use_pw=CLM_USE_PW, use_eq=CLM_USE_EQ,
        bias_filter=CLM_BIAS_FILTER, max_risk_pct=CLM_MAX_RISK_PCT)


class CLMRunner:
    """Estado CLM incremental sobre velas CERRADAS del TF de entrada.

    bootstrap() reconstruye el estado desde el histórico (sobrevive reinicios sin
    estado propio: la reconstrucción es determinista). update() alimenta las velas
    nuevas y devuelve las señales de las velas que acaban de cerrar. Solo velas
    CERRADAS (ts + tf <= ahora): sin repintado ni lookahead."""

    def __init__(self, client, cfg: clm_strategy.CLMConfig, symbol: str,
                 timeframe: str, bias_timeframe: str):
        self.client = client
        self.cfg = cfg
        self.symbol = symbol
        self.timeframe = timeframe
        self.bias_timeframe = bias_timeframe
        self.tf_sec = TF_SECONDS[timeframe]
        self.bias_sec = TF_SECONDS[bias_timeframe]
        self.state = clm_strategy.CLMState(cfg, self.tf_sec)
        self.last_ts = 0            # ts (ms) de la última vela alimentada
        self._bias_ts: list = []
        self._bias_values: list = []
        self._emit = False          # durante el bootstrap no se emiten señales

    def _now_ms(self) -> int:
        return int(time.time() * 1000)

    def _closed(self, candles: list) -> list:
        now = self._now_ms()
        return [c for c in candles if c[0] + self.tf_sec * 1000 <= now]

    def _set_bias(self, bias_candles: list) -> None:
        now = self._now_ms()
        closed = [c for c in bias_candles if c[0] + self.bias_sec * 1000 <= now]
        self._bias_ts = [c[0] for c in closed]
        self._bias_values = clm_strategy.bias_series(closed, self.cfg.b_len)

    def _feed(self, candle):
        ts = candle[0]
        if ts <= self.last_ts:
            return None
        bias = clm_strategy.bias_at(self._bias_ts, self._bias_values, ts, self.bias_sec * 1000)
        sig = self.state.on_bar(ts, candle[1], candle[2], candle[3], candle[4], candle[5],
                                bias_mid=bias)
        self.last_ts = ts
        if sig is not None and self._emit:
            sig["bias"] = bias
            return sig
        return None

    def bootstrap(self) -> None:
        """Reconstruye el estado con CLM_HISTORY_DAYS de velas (1-3 peticiones)."""
        end = self._now_ms()
        start = end - CLM_HISTORY_DAYS * 86_400_000
        candles = self._closed(exchange.fetch_candles_range(
            self.client, self.symbol, self.timeframe, start, end))
        self._set_bias(exchange.fetch_candles_range(
            self.client, self.symbol, self.bias_timeframe, start - 14 * 86_400_000, end))
        fed = 0
        for candle in candles:
            self._feed(candle)
            fed += 1
        self._emit = True
        logger.info("Estado CLM reconstruido: %d velas %s alimentadas (última %s UTC)",
                    fed, self.timeframe, fmt_ts(self.last_ts))

    def update(self) -> list:
        """Alimenta velas nuevas desde last_ts y devuelve las señales generadas."""
        if not self.last_ts:
            self.bootstrap()
            return []
        end = self._now_ms()
        candles = self._closed(exchange.fetch_candles_range(
            self.client, self.symbol, self.timeframe, self.last_ts + 1, end))
        self._set_bias(exchange.fetch_candles_range(
            self.client, self.symbol, self.bias_timeframe,
            end - (CLM_HISTORY_DAYS + 14) * 86_400_000, end))
        signals = []
        for candle in candles:
            sig = self._feed(candle)
            if sig is not None:
                signals.append(sig)
        return signals

    def levels_summary(self, n: int = 3):
        """Niveles de liquidez más cercanos por encima y por debajo (para --once)."""
        above = sorted((lv for lv in self.state.levels if lv.is_high), key=lambda lv: lv.price)[:n]
        below = sorted((lv for lv in self.state.levels if not lv.is_high),
                       key=lambda lv: -lv.price)[:n]
        return above, below


def build_notify_sig(runner: "CLMRunner", sig: dict) -> dict:
    """Dict único para aviso, almacenamiento y ejecución (misma señal)."""
    direction = 1 if sig["dir"] == 1 else -1
    return {
        "kind": "LONG" if direction == 1 else "SHORT",
        "side": "long" if direction == 1 else "short",
        "symbol": runner.symbol,
        "base": runner.symbol.split("/")[0],
        "exchange": "bingx",
        "price": sig["entry"],
        "sl_price": sig["stop"],
        "tp_price": sig["target"],
        "level": sig["level"],
        "extreme": sig["extreme"],
        "atr": sig["atr"],
        "bias": sig.get("bias"),
        "r_target": runner.cfg.r_target,
        "max_bars": runner.cfg.max_bars,
        "timeframe": runner.timeframe,
        "warnings": [],
    }


def enrich_signal(s: dict, client) -> dict:
    """Añade datos de los filtros de riesgo (libro, funding). Best effort: si
    fallan, quedan ausentes y risk.check_trade no los usa como bloqueantes."""
    out = dict(s)
    try:
        book = exchange.order_book(client, s["symbol"])
        if book:
            out.update(book)
    except Exception as e:
        logger.debug("libro no disponible (%s)", type(e).__name__)
    try:
        out["funding"] = exchange.funding_rate(client, s["symbol"])
    except Exception:
        out["funding"] = None
    return out


def process_signal(runner: "CLMRunner", sig: dict, client, executor) -> None:
    """Guarda la señal ANTES de avisar (no se duplica si Telegram falla), aplica
    el cooldown por símbolo+dirección, avisa y, si el trading está activo, ejecuta."""
    base = runner.symbol.split("/")[0]
    kind = "LONG" if sig["dir"] == 1 else "SHORT"
    if CLM_COOLDOWN_MINUTES > 0:
        last = storage.last_signal(base, kind)
        if last and time.time() - last[0] < CLM_COOLDOWN_MINUTES * 60:
            logger.info("%s %s: en cooldown (%g min); se omite", kind, base, CLM_COOLDOWN_MINUTES)
            return
    enriched = enrich_signal(build_notify_sig(runner, sig), client)
    signal_id = storage.save_signal({
        "base": base, "exchange": "bingx", "symbol": runner.symbol, "kind": kind,
        "score": 0, "price": enriched["price"],
        "flags": f"{sig['level']} · bias {sig.get('bias')} · ATR {sig['atr']:.2f}",
    })
    if notify.send(notify.format_signal(enriched)):
        storage.mark_signal_notified(signal_id)
        logger.info("Aviso enviado: %s %s @ %.4f", kind, base, enriched["price"])
    if executor is not None:
        try:
            executor.on_signal(enriched, signal_id)
        except Exception:
            logger.exception("Error de ejecución para %s %s", kind, base)


def build_executor(clients: dict):
    """Devuelve el Executor si ENABLE_TRADING=true; si no, None (modo señales).

    Con DRY_RUN=true el cliente es el simulado (sim_exchange.SimBingX) alimentado
    con el precio público REAL de BingX y con estado persistido junto a la DB, para
    que el paper-trading sobreviva reinicios y redeplloys. Con DRY_RUN=false se
    usa el cliente autenticado (VST si BINGX_VST=true); sin claves, build_client
    termina de forma explícita: no hay fallback silencioso a simulado."""
    if not ENABLE_TRADING:
        return None
    public_bingx = clients.get("bingx")

    def price_fn(symbol: str):
        try:
            return public_bingx.fetch_ticker(symbol)["last"] if public_bingx else None
        except Exception:
            return None

    state_path = None
    if DRY_RUN:
        state_path = os.path.join(os.path.dirname(os.path.abspath(storage.DB_PATH)), "sim_state.db")
    client = execution.build_client(dry_run=DRY_RUN, api_key=BINGX_API_KEY,
                                    api_secret=BINGX_API_SECRET, vst=BINGX_VST,
                                    price_fn=price_fn, state_path=state_path)
    label = "DRY_RUN" if DRY_RUN else ("VST" if BINGX_VST else "REAL")
    risk_manager = risk.RiskManager(client, requested_leverage=TRADE_LEVERAGE, notifier=notify.send)
    logger.info("Capa de ejecución activa en modo %s (ENABLE_TRADING=true)", label)
    return execution.Executor(client, dry_run=DRY_RUN, label=label, risk=risk_manager)


def main():
    parser = argparse.ArgumentParser(description="CLM Gold Bot (BingX)")
    parser.add_argument("--once", action="store_true",
                        help="reconstruye el estado, un escaneo y el resumen de niveles; sin Telegram")
    parser.add_argument("--stats", action="store_true", help="resultados reales del libro")
    parser.add_argument("--verify-bingx", action="store_true",
                        help="verificación SOLO DE LECTURA de los endpoints de BingX (no coloca órdenes)")
    parser.add_argument("--vst", action="store_true",
                        help="con --verify-bingx: usar el entorno demo VST de BingX")
    args = parser.parse_args()
    # Las consolas de Windows usan cp1252 por defecto y revientan (UnicodeEncodeError)
    # al imprimir los emojis de los avisos. Forzamos UTF-8 con sustitución segura.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    # Railway marca como error todo lo que sale por stderr: logs siempre a stdout.
    logging_setup.setup_logging(LOG_LEVEL, json_format=(LOG_FORMAT == "json"))

    if args.verify_bingx:
        ok = execution.verify_bingx(vst=args.vst, api_key=BINGX_API_KEY, api_secret=BINGX_API_SECRET)
        raise SystemExit(0 if ok else 1)

    storage.init_db()
    clients = exchange.create_clients()
    client = clients["bingx"]

    if args.stats:
        print(notify.plain(storage.stats()))
        return

    if args.once:
        runner = CLMRunner(client, build_clm_config(), CLM_SYMBOL, CLM_TIMEFRAME, CLM_BIAS_TIMEFRAME)
        runner.bootstrap()
        signals = runner.update()
        if signals:
            for sig in signals:
                print(notify.plain(notify.format_signal(build_notify_sig(runner, sig))), end="\n\n")
        else:
            print(f"Sin señales nuevas (última vela cerrada: {fmt_ts(runner.last_ts)} UTC).")
            above, below = runner.levels_summary()
            print("Liquidez encima: " + (" · ".join(f"{lv.name} {lv.price:.2f}" for lv in above) or "-"))
            print("Liquidez debajo: " + (" · ".join(f"{lv.name} {lv.price:.2f}" for lv in below) or "-"))
        return

    install_signal_handlers()
    executor = build_executor(clients)
    if TELEGRAM_COMMANDS:
        import commands as commands_module
        command_ctx = commands_module.BotContext(
            executor=executor,
            mode_label=executor.label if executor is not None else "OFF",
            chat_id=TELEGRAM_CHAT_ID)
        commands_module.start_command_thread(command_ctx, SHUTDOWN)
    # Observabilidad: alertas de error a Telegram + heartbeat de vida.
    telegram_ok = bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)
    if telegram_ok:
        logging.getLogger().addHandler(logging_setup.TelegramErrorAlerts(
            notify.send, cooldown_seconds=ERROR_ALERT_COOLDOWN_SECONDS))

    mode_label = executor.label if executor is not None else "OFF"
    heartbeat = logging_setup.Heartbeat(
        interval_seconds=HEARTBEAT_INTERVAL_SECONDS,
        telegram_hours=HEARTBEAT_TELEGRAM_HOURS,
        sender=notify.send if telegram_ok else None,
        stats_fn=lambda: {"mode": mode_label}, shutdown=SHUTDOWN)
    heartbeat.start()

    runner = CLMRunner(client, build_clm_config(), CLM_SYMBOL, CLM_TIMEFRAME, CLM_BIAS_TIMEFRAME)
    startup_text = notify.startup_message(CLM_SYMBOL, CLM_TIMEFRAME, mode_label)
    try:
        runner.bootstrap()
        startup_text += f"\n📚 Estado reconstruido · última vela {fmt_ts(runner.last_ts)} UTC"
    except Exception:
        logger.exception("No se pudo reconstruir el estado CLM (se reintentará en el escaneo)")
    if executor is not None:
        startup_text += "\n" + executor.startup()  # reconciliación inicial: el exchange manda
    if not notify.send(startup_text):
        raise SystemExit("Telegram no funciona: revisa TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID")

    started_at = time.time()
    next_reconcile = started_at + RECONCILE_INTERVAL_SECONDS if executor is not None else 0
    while not SHUTDOWN.is_set():
        started = time.time()
        try:
            for sig in runner.update():
                process_signal(runner, sig, client, executor)
            if executor is not None and executor.risk is not None:
                executor.risk.monitor()  # kill switches: pérdida diaria y drawdown
            if executor is not None and started >= next_reconcile:
                executor.reconcile()
                next_reconcile = started + RECONCILE_INTERVAL_SECONDS
        except Exception:
            logger.exception("Error en el escaneo")
        # Duerme en trozos para responder rápido a SIGTERM (apagado limpio).
        deadline = time.time() + max(10, SCAN_INTERVAL_SECONDS - (time.time() - started))
        while time.time() < deadline and not SHUTDOWN.is_set():
            time.sleep(min(1.0, max(0.05, deadline - time.time())))
    heartbeat.stop()
    if executor is not None:
        executor.shutdown()  # deja de aceptar trabajo; los SL/TP siguen en el exchange
    logger.info("Bot detenido limpiamente.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Bot detenido.")
