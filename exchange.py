"""Datos públicos de BingX (futuros perpetuos USDT) con ccxt. No usa claves ni opera.

CLM Gold Bot opera UN símbolo (oro: NCCOGOLD2USD/USDT:USDT por defecto), así que
no hace falta el escáner multi-mercado del bot anterior: solo velas, libro de
órdenes y funding del símbolo configurado.
"""
import logging
import time

import ccxt

logger = logging.getLogger(__name__)


def create_clients() -> dict:
    """Clientes públicos. Devuelve {"bingx": cliente} (misma forma que antes para
    que el resto del código no cambie)."""
    return {"bingx": ccxt.bingx({"enableRateLimit": True, "timeout": 20000})}


def candles(client, symbol: str, timeframe: str, limit: int, since_ms: int = None) -> list:
    """Velas [ts, open, high, low, close, volumen]. Sin since_ms devuelve las más
    recientes. BingX necesita el parámetro 'until' (verificado en vivo)."""
    step = client.parse_timeframe(timeframe) * 1000
    since = since_ms or int(time.time() * 1000) - limit * step
    params = {"until": since + limit * step} if client.id == "bingx" else {}
    return client.fetch_ohlcv(symbol, timeframe, since=since, limit=limit, params=params)


def fetch_candles_range(client, symbol: str, timeframe: str, start_ms: int, end_ms: int,
                        limit: int = 1000) -> list:
    """Descarga paginada de velas [start_ms, end_ms] (histórico para el arranque
    y el backtest). Devuelve la lista ordenada y sin duplicados."""
    step = client.parse_timeframe(timeframe) * 1000
    downloaded: dict = {}
    cursor = start_ms
    while cursor < end_ms:
        until = min(cursor + limit * step, end_ms)
        params = {"until": until} if client.id == "bingx" else {}
        try:
            batch = client.fetch_ohlcv(symbol, timeframe, since=cursor, limit=limit, params=params)
        except Exception as e:
            logger.warning("%s %s: fetch falló (%s); se deja de paginar",
                           symbol, timeframe, type(e).__name__)
            break
        batch = [c for c in batch if cursor <= c[0] <= until]
        if not batch:
            break
        for c in batch:
            downloaded[c[0]] = c
        if batch[-1][0] <= cursor:  # sin progreso: evitar bucle infinito
            break
        cursor = batch[-1][0] + 1
        time.sleep(0.12)
    return [downloaded[ts] for ts in sorted(downloaded)]


def order_book(client, symbol: str, pct: float = 2.0):
    """Profundidad en USD a ±pct % y spread. None si el libro está vacío."""
    book = client.fetch_order_book(symbol, limit=100)
    if not book["bids"] or not book["asks"]:
        return None
    size = client.market(symbol).get("contractSize") or 1  # en futuros puede venir en contratos
    bid, ask = book["bids"][0][0], book["asks"][0][0]
    mid = (bid + ask) / 2
    return {
        "bid_usd": sum(p * q * size for p, q, *_ in book["bids"] if p >= mid * (1 - pct / 100)),
        "ask_usd": sum(p * q * size for p, q, *_ in book["asks"] if p <= mid * (1 + pct / 100)),
        "spread_pct": (ask - bid) / mid * 100,
    }


def funding_rate(client, symbol: str):
    try:
        return client.fetch_funding_rate(symbol).get("fundingRate")
    except Exception as e:
        logger.debug(f"Sin funding para {symbol}: {type(e).__name__}")
        return None
