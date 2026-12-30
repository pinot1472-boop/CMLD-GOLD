"""Configuración validada al arrancar con pydantic-settings — CLM Gold Bot.

Todo se lee del archivo .env o de variables de entorno. La clase `Settings`
valida TIPOS, RANGOS y REGLAS CRUZADAS en el import: una configuración inviable
hace fallar el arranque con un error claro en vez de comportarse de forma
silenciosa o reventar a mitad de una operación.

Seguridad (regla 5): las claves van SOLO por variable de entorno; nunca en el
código, logs ni commits. Los campos sensibles se enmascaran en `repr`/`str` y
`hide_input_in_errors` evita que los errores de validación ecoen sus valores.

Compatibilidad: tras validar, se derivan constantes de módulo (MAYÚSCULAS) de la
instancia `settings`, de modo que todos los `from config import X` funcionan.
"""
import os

from dotenv import load_dotenv
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv()

# Campos que NUNCA deben aparecer en logs ni en repr (regla 5).
_SENSITIVE = frozenset({
    "telegram_bot_token", "bingx_api_key", "bingx_api_secret",
})


class Settings(BaseSettings):
    """Configuración validada. Un valor fuera de rango o una regla cruzada
    incumplida lanza pydantic.ValidationError al instanciarse (al arrancar)."""

    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", case_sensitive=False,
        hide_input_in_errors=True,
    )

    # --- Avisos ---
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # --- Bucle ---
    scan_interval_seconds: float = Field(60.0, ge=10)

    # --- Símbolo y timeframes (oro en BingX) ---
    # NCCOGOLD2USD = perp de oro de BingX (el de mayor volumen; verificado en vivo).
    # Alternativa: XAUT/USDT:USDT (Tether Gold).
    clm_symbol: str = "NCCOGOLD2USD/USDT:USDT"
    clm_timeframe: str = "15m"        # TF de entrada (estructura 15M del Pine)
    clm_bias_timeframe: str = "1h"    # TF de sesgo (TF medio del Pine)
    clm_history_days: int = Field(30, ge=7)  # reconstrucción de estado al arrancar

    # --- Parámetros CLM (defaults = inputs del Pine para oro) ---
    clm_sw_len: int = Field(0, ge=0)          # 0 = automático por TF (autoLen del Pine)
    clm_b_len: int = Field(3, ge=1, le=10)    # fuerza estructural del sesgo
    clm_buffer_usd: float = Field(3.5, gt=0)  # SL más allá de la mecha del sweep ($)
    clm_r_target: float = Field(1.5, gt=0)    # objetivo en múltiplos de riesgo
    clm_max_bars: int = Field(16, ge=2)       # timeout de la operación (velas de entrada)
    clm_eq_tol: float = Field(0.25, gt=0)     # tolerancia EQH/EQL (× ATR)
    clm_mrg_tol: float = Field(0.30, ge=0)    # fusión de niveles cercanos (× ATR)
    clm_max_levels: int = Field(40, ge=5)
    clm_use_sessions: bool = True             # máximos/mínimos Asia/Londres/NY
    clm_use_pd: bool = True                   # PDH/PDL (día previo)
    clm_use_pw: bool = True                   # PWH/PWL (semana previa)
    clm_use_eq: bool = True                   # EQH/EQL (pivotes iguales)
    clm_bias_filter: bool = True              # exigir sesgo de estructura coincidente
    clm_max_risk_pct: float = Field(2.0, gt=0)  # descartar señal si riesgo > % del precio
    clm_cooldown_minutes: float = Field(60.0, ge=0)  # no repetir misma dirección

    # --- Trading en futuros perpetuos de BingX ---
    # Seguridad por defecto: DRY_RUN=true NUNCA envía órdenes reales (usa un exchange
    # simulado con precios públicos reales de BingX). ENABLE_TRADING=false deja el bot
    # solo en modo señales/avisos. Con DRY_RUN=false hacen falta claves (validado
    # abajo): no hay fallback silencioso a simulado.
    dry_run: bool = True
    enable_trading: bool = False
    # Claves: SOLO por variable de entorno. Nunca en el código, logs ni commits.
    bingx_api_key: str = ""
    bingx_api_secret: str = ""
    bingx_vst: bool = False  # True = entorno demo VST de BingX (open-api-vst)
    trade_notional_usd: float = Field(25.0, gt=0)  # fallback sin RiskManager
    trade_leverage: float = Field(3.0, gt=0, le=125)
    order_poll_timeout_seconds: float = Field(15.0, gt=0)
    order_poll_interval_seconds: float = Field(0.5, gt=0)
    reconcile_interval_seconds: float = Field(60.0, gt=0)
    sl_verify_tolerance_pct: float = Field(0.75, gt=0)
    rate_limit_min_interval: float = Field(0.25, ge=0)
    client_order_prefix: str = "clm"

    # --- Gestión de riesgo ---
    # Riesgo fijo por operación: % de la cuenta arriesgado según la distancia al SL.
    risk_per_trade_pct: float = Field(0.5, gt=0, le=5)
    max_open_positions: int = Field(1, ge=1, le=50)  # símbolo único: 1 posición
    max_total_exposure_pct: float = Field(100.0, ge=0)
    max_direction_exposure_pct: float = Field(100.0, ge=0)
    max_leverage: float = Field(3.0, gt=0, le=125)
    # Kill switches (0 = desactivado). La pérdida diaria usa el PnL realizado del día
    # (UTC) contra el equity actual; el drawdown contra el pico de equity persistido.
    max_daily_loss_pct: float = Field(3.0, ge=0)
    max_drawdown_pct: float = Field(15.0, ge=0)
    # El SL debe caber holgado antes de la liquidación: distancia_SL <= ratio*(100/apal).
    sl_liq_safety_ratio: float = Field(0.8, gt=0, le=1)
    # Filtros de mercado antes de abrir (libro del símbolo operado).
    risk_min_depth_usd: float = Field(20_000.0, ge=0)
    risk_max_spread_pct: float = Field(0.8, gt=0)
    risk_max_funding_pct: float = Field(0.1, gt=0)
    # Comandos de Telegram. Solo el chat ID configurado; los demás chats se ignoran.
    telegram_commands: bool = True
    close_all_confirm_window_seconds: float = Field(60.0, ge=0)

    # --- Backtest honesto ---
    # Costes modelados; taker de BingX NO verificado contra docs oficiales todavía
    # (regla 2): valor conservador, a verificar en VST antes de dinero real.
    backtest_taker_fee_pct: float = Field(0.05, ge=0)
    backtest_slippage_bps: float = Field(5.0, ge=0)
    backtest_funding_fallback_pct: float = Field(0.01, ge=0)  # % por 8h; long paga, short cobra
    backtest_equity_start: float = Field(10_000.0, gt=0)
    backtest_days: int = Field(60, ge=10)
    backtest_is_fraction: float = Field(0.7, gt=0.1, lt=0.95)  # corte temporal IS/OOS
    backtest_monte_carlo_n: int = Field(2000, ge=0)
    backtest_seed: int = 42

    # --- Observabilidad ---
    # "text" = legible en local; "json" = logs estructurados (recomendado Railway).
    log_level: str = "INFO"
    log_format: str = "text"
    heartbeat_interval_seconds: float = Field(300.0, ge=0)   # 0 = desactivado
    heartbeat_telegram_hours: float = Field(0.0, ge=0)       # 0 = solo log, sin aviso
    error_alert_cooldown_seconds: float = Field(900.0, ge=0)  # throttle por origen

    # --- Infra (Railway inyecta PORT y RAILWAY_VOLUME_MOUNT_PATH) ---
    port: int = Field(8080, ge=1, le=65535)
    db_path: str = ""
    railway_volume_mount_path: str = ""

    @field_validator("log_format")
    @classmethod
    def _validate_log_format(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("text", "json"):
            raise ValueError("LOG_FORMAT debe ser 'text' o 'json'")
        return v

    @field_validator("clm_timeframe", "clm_bias_timeframe")
    @classmethod
    def _validate_timeframe(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("5m", "15m", "30m", "1h", "2h", "4h"):
            raise ValueError("timeframe debe ser 5m/15m/30m/1h/2h/4h")
        return v

    @model_validator(mode="before")
    @classmethod
    def _accept_si_variants(cls, values):
        # Acepta también "si"/"sí" como true (convención del .env en español).
        if isinstance(values, dict):
            for key, val in values.items():
                if isinstance(val, str) and val.strip().lower() in ("si", "sí"):
                    values[key] = "true"
        return values

    @model_validator(mode="after")
    def _trading_safety(self):
        # Regla cruzada: trading real sin claves es imposible -> fallar AL ARRANCAR
        # (execution.build_client lo revisa también, como defensa en profundidad).
        if self.enable_trading and not self.dry_run:
            if not self.bingx_api_key.strip() or not self.bingx_api_secret.strip():
                raise ValueError(
                    "ENABLE_TRADING=true con DRY_RUN=false requiere BINGX_API_KEY y "
                    "BINGX_API_SECRET (solo por variable de entorno; nunca en el código)")
        return self

    def __repr__(self) -> str:
        masked = {name: ("***" if name in _SENSITIVE and getattr(self, name)
                         else getattr(self, name))
                  for name in type(self).model_fields}
        return f"Settings({masked})"

    __str__ = __repr__


# Instanciación = validación al arrancar. Una config inviable aborta aquí con un
# error claro de pydantic (sin ecoar valores sensibles: hide_input_in_errors=True).
settings = Settings()

# Constantes de módulo derivadas de la instancia validada (compatibilidad con los
# `from config import X` existentes en todo el código).
for _name, _value in settings.model_dump().items():
    globals()[_name.upper()] = _value

# Base de datos: en Railway se guarda en el volumen si existe (si no, se pierde en
# cada despliegue). DB_PATH explícito tiene prioridad.
_volume = settings.railway_volume_mount_path
DB_PATH = settings.db_path or (os.path.join(_volume, "clm_history.db") if _volume else "clm_history.db")
