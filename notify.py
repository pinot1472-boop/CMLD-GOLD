"""Mensajes de Telegram (formato HTML) — CLM Gold Bot."""
import html
import logging
import re

import requests

from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

logger = logging.getLogger(__name__)

TITLES = {"LONG": "🟢 CLM LONG · sweep de mínimos recuperado",
          "SHORT": "🔴 CLM SHORT · sweep de máximos rechazado"}
SIDE_BIAS = {1: "alcista", -1: "bajista", 0: "neutro"}


def send(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.warning("Telegram sin configurar.")
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", timeout=10,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True})
        if not r.ok:
            logger.error(f"Telegram respondió {r.status_code}: {r.text[:200]}")
        return r.ok
    except requests.RequestException as e:
        logger.error(f"Error enviando a Telegram: {type(e).__name__}")  # la URL lleva el token
        return False


def plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _money(x: float) -> str:
    for limit, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if x >= limit:
            return f"${x / limit:.1f}{suffix}"
    return f"${x:.0f}"


def format_signal(s: dict) -> str:
    """Aviso de señal CLM. s: señal enriquecida por main.py (kind, symbol, price,
    sl_price, tp_price, level, atr, bias, r_target, max_bars, timeframe...)."""
    title = TITLES.get(s["kind"], s["kind"])
    lines = [
        f"<b>{title}</b>",
        f"🪙 {html.escape(s['symbol'])} · entrada ~{s['price']:.4f}",
        f"📍 Nivel barreido: <b>{html.escape(str(s.get('level', '?')))}</b> · "
        f"mecha {s.get('extreme', 0):.4f}",
        f"🛑 SL {s['sl_price']:.4f} (más allá de la mecha + buffer) · "
        f"🎯 TP {s['tp_price']:.4f} ({s.get('r_target', 1.5):g}R)",
    ]
    extras = []
    if s.get("atr"):
        extras.append(f"⚡ ATR {s['atr']:.2f}")
    if s.get("bias") is not None:
        extras.append(f"🧭 sesgo {SIDE_BIAS.get(s['bias'], '?')}")
    if s.get("funding") is not None:
        extras.append(f"💸 funding {s['funding'] * 100:+.3f}%")
    if extras:
        lines.append(" · ".join(extras))
    lines.append(f"⏱️ TF {s.get('timeframe', '?')} · caduca tras {s.get('max_bars', '?')} velas "
                 f"si no toca ni SL ni TP")
    for w in s.get("warnings", []):
        lines.append(f"⚠️ {html.escape(w)}")
    return "\n".join(lines)


def format_summary(stats_text: str) -> str:
    """Resumen periódico: resultados reales del libro (storage.stats ya formatea)."""
    return f"<b>📊 Resumen CLM</b>\n\n{stats_text}"


def startup_message(symbol: str, timeframe: str, mode: str) -> str:
    lines = ["🤖 <b>CLM Gold Bot iniciado</b>",
              f"🪙 Símbolo: {html.escape(symbol)} · TF {timeframe} (sesgo 1h)",
              "✅ Modelo: sweep de liquidez + reclaim (Cartel Liquidity Model)",
              f"🔧 Modo: {html.escape(mode)}"]
    return "\n".join(lines)
