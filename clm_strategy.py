"""Cartel Liquidity Model (CLM) — port fiel a Python del Pine Script.

Fuente: "CARTEL LIQUIDITY MODEL PRO · THE XAU CARTEL" (Pine v6, indicator).
El Pine es CONTEXT-ONLY (sin señales); el modelo de trading está implícito en
su ENGINE 8 (MODEL STATS), que se porta aquí como señal operable:

  1. Niveles de liquidez: PDH/PDL (día previo), PWH/PWL (semana previa),
     EQH/EQL (pivotes iguales dentro de eqTol·ATR), máximos/mínimos de sesión
     (Asia 00-07, Londres 07-13, Nueva York 13-17 UTC) y pivotes de swing con
     retardo de confirmación (swLen, como ta.pivothigh/low). Los niveles se
     fusionan si están a <= mrgTol·ATR (igual que el Pine) y tope maxLevels.
  2. Sweep + reclaim: mecha atraviesa el nivel y la vela CIERRA de vuelta
     (high>nivel y close<nivel -> sweep de máximos; low<nivel y close>nivel ->
     sweep de mínimos). El nivel se elimina al consumirse (igual que el Pine).
  3. Señal (ENGINE 8 del Pine): dirección = contrario del lado barreido
     (sweep de máximos -> SHORT; de mínimos -> LONG). Entrada = cierre de la
     vela del sweep (en backtest/vivo se ejecuta en el open siguiente: sin
     lookahead). Stop = más allá de la mecha del sweep ± buffer ($).
     Objetivo = entrada ± R·riesgo. Timeout = max_bars velas.
  4. Filtro de sesgo opcional (configurable): la dirección debe coincidir con
     el sesgo de estructura del timeframe medio (f_bias del Pine: pivotes +
     ruptura del último swing; sin lookahead: solo velas cerradas antes de ts).

Diferencias documentadas con el Pine (sin impacto en la lógica central):
- Sesgo calculado con la última vela del TF superior CERRADA antes de la vela
  de entrada (el Pine usa request.security con lookahead_on + [1]; esta versión
  es estrictamente conservadora).
- Si una vela barriera varios niveles, se toma el más cercano al cierre
  (el Pine registra uno por vela; el más cercano es el más relevante).
- Sin zonas S/R, OTE, FVG, volumen profile, delta/CVD ni judas: son contexto
  visual en el Pine; el modelo de trades del propio Pine (ENGINE 8) solo usa
  sweep+reclaim+sesgo (la zona/OTE como filtro adicional queda fuera de v1
  para mantener pocos parámetros, decisión registrada en PROGRESO.md).
"""
import bisect
from collections import namedtuple

Level = namedtuple("Level", "price is_high name")


def bias_at(bias_ts: list, bias_values: list, ts: int, bias_step_ms: int):
    """Sesgo conocido en la vela de entrada `ts` SIN lookahead: último valor del TF
    de sesgo cuya vela YA CERRÓ antes de que empiece la vela de entrada
    (B + bias_step <= ts). Lo usan el vivo y el backtest (mismo código).
    Es estrictamente conservador: el Pine usa request.security con lookahead_on,
    esta versión solo usa información pasada."""
    if not bias_ts:
        return 0
    idx = bisect.bisect_right(bias_ts, ts - bias_step_ms) - 1
    return bias_values[idx] if idx >= 0 else 0

# Sesiones UTC por defecto (hora inicio, fin) — mismas que el Pine.
SESSIONS = (("Asia", 0, 7), ("London", 7, 13), ("New York", 13, 17))


class CLMConfig:
    """Parámetros del CLM (defaults = inputs del Pine para oro)."""

    def __init__(self, sw_len=None, b_len=3, buffer_usd=3.5, r_target=1.5,
                 max_bars=16, eq_tol=0.25, mrg_tol=0.30, max_levels=40,
                 use_sessions=True, use_pd=True, use_pw=True, use_eq=True,
                 bias_filter=True, max_risk_pct=2.0, sessions=SESSIONS):
        self.sw_len = sw_len            # None = automático por TF (autoLen del Pine)
        self.b_len = int(b_len)
        self.buffer_usd = float(buffer_usd)
        self.r_target = float(r_target)
        self.max_bars = int(max_bars)
        self.eq_tol = float(eq_tol)
        self.mrg_tol = float(mrg_tol)
        self.max_levels = int(max_levels)
        self.use_sessions = bool(use_sessions)
        self.use_pd = bool(use_pd)
        self.use_pw = bool(use_pw)
        self.use_eq = bool(use_eq)
        self.bias_filter = bool(bias_filter)
        self.max_risk_pct = float(max_risk_pct)   # descartar si riesgo > % del precio
        self.sessions = sessions

    def swing_len(self, tf_sec: int) -> int:
        """autoLen del Pine: TF más bajo -> pivotes más fuertes."""
        if self.sw_len:
            return self.sw_len
        if tf_sec <= 60:
            return 15
        if tf_sec <= 300:
            return 10
        if tf_sec <= 900:
            return 7
        if tf_sec <= 3600:
            return 5
        return 3


def atr_series(highs, lows, closes):
    """ATR(14) de Wilder sobre series completas (lista alineada, None antes
    de tener 14 velas). Equivalente a ta.atr(14)."""
    out = [None] * len(closes)
    if len(closes) < 15:
        return out
    trs = []
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                       abs(lows[i] - closes[i - 1])))
    atr = sum(trs[:14]) / 14.0
    out[14] = atr
    for i, tr in enumerate(trs[14:], start=15):
        atr = (atr * 13 + tr) / 14.0
        out[i] = atr
    return out


def bias_series(candles, length):
    """f_bias del Pine sobre velas CERRADAS de un TF superior. candles:
    [[ts,o,h,l,c,v],...]. Devuelve la dirección (-1/0/1) conocida al cierre de
    cada vela: pivotes con retardo `length`; la dirección cambia al cerrar por
    encima del último pivot high / por debajo del último pivot low. Sin
    lookahead (sustituye al request.security con lookahead_on + [1] del Pine)."""
    n = len(candles)
    out = [0] * n
    if n < 2 * length + 2:
        return out
    lh = ll = None
    direction = 0
    for i in range(n):
        p = i - length   # pivot confirmado en esta vela (retardo = length)
        if p - length >= 0 and p + length <= n - 1:
            ph = candles[p][2]
            pl = candles[p][3]
            win_h = [candles[j][2] for j in range(p - length, p + length + 1) if j != p]
            win_l = [candles[j][3] for j in range(p - length, p + length + 1) if j != p]
            if win_h and ph > max(win_h):
                lh = ph
            if win_l and pl < min(win_l):
                ll = pl
        close = candles[i][4]
        if lh is not None and close > lh:
            direction = 1
            lh = None
        if ll is not None and close < ll:
            direction = -1
            ll = None
        out[i] = direction
    return out


class CLMState:
    """Máquina de estados por símbolo sobre velas CERRADAS del TF de entrada.
    on_bar(ts, o, h, l, c, v, bias_mid=None) devuelve la señal o None.
    El vivo y el backtest usan EXACTAMENTE esta clase."""

    def __init__(self, cfg: CLMConfig, tf_sec: int):
        self.cfg = cfg
        self.tf_sec = tf_sec
        self.sw_len = cfg.swing_len(tf_sec)
        self.highs, self.lows, self.closes = [], [], []
        self.levels = []                       # [Level]
        self.atr = None
        self.last_ph = None                    # último pivot high (para EQH)
        self.last_pl = None
        self._sess = {}                        # nombre -> {"h","l"} sesión en curso
        self._day = None                       # (día_utc, h, l) día en curso
        self._week = None
        self._prev_day = None                  # (h, l) del día anterior
        self._prev_week = None
        self._n = 0                            # velas procesadas

    # ---------- niveles externos (día/semana previos) ----------

    def set_prev_day(self, high, low):
        if self.cfg.use_pd and high is not None:
            self._add(high, True, "PDH")
            self._add(low, False, "PDL")

    def set_prev_week(self, high, low):
        if self.cfg.use_pw and high is not None:
            self._add(high, True, "PWH")
            self._add(low, False, "PWL")

    def _add(self, price, is_high, name):
        if price is None:
            return
        atr = self.atr or 0.0
        for idx, lvl in enumerate(self.levels):
            if lvl.is_high == is_high and atr and abs(lvl.price - price) <= atr * self.cfg.mrg_tol:
                if name not in lvl.name:
                    self.levels[idx] = Level(lvl.price, lvl.is_high, lvl.name + " · " + name)
                return
        self.levels.append(Level(price, is_high, name))
        while len(self.levels) > self.cfg.max_levels:
            self.levels.pop(0)

    # ---------- vela ----------

    def on_bar(self, ts, o, h, l, c, v, bias_mid=None):
        self._n += 1
        self.highs.append(h)
        self.lows.append(l)
        self.closes.append(c)
        self.atr = self._update_atr(h, l, c)
        self._update_sessions(ts, h, l)
        self._update_pivots()
        swept = self._detect_sweeps(h, l, c)
        if not swept or self.atr is None:
            return None
        # nivel barreado más cercano al cierre (decisión documentada)
        price, is_high, name = min(swept, key=lambda lv: abs(lv.price - c))
        direction = -1 if is_high else 1        # sweep de máximos -> SHORT
        extreme = h if is_high else l
        stop = extreme + self.cfg.buffer_usd if is_high else extreme - self.cfg.buffer_usd
        entry = c
        risk = abs(entry - stop)
        if risk <= 0 or (self.cfg.max_risk_pct
                         and risk > entry * self.cfg.max_risk_pct / 100.0):
            return None
        if (self.cfg.bias_filter and bias_mid is not None and bias_mid != 0
                and bias_mid != direction):
            return None
        target = entry + direction * risk * self.cfg.r_target
        return {"ts": ts, "dir": direction, "entry": entry, "stop": stop,
                "target": target, "level": name, "extreme": extreme,
                "atr": self.atr}

    def _update_atr(self, h, l, c):
        if self._n < 2:
            return self.atr
        prev_close = self.closes[-2]
        tr = max(h - l, abs(h - prev_close), abs(l - prev_close))
        if self.atr is None:
            if self._n < 15:
                return None
            trs = []
            for i in range(1, 15):
                trs.append(max(self.highs[i] - self.lows[i],
                               abs(self.highs[i] - self.closes[i - 1]),
                               abs(self.lows[i] - self.closes[i - 1])))
            self.atr = sum(trs) / 14.0
            return self.atr
        self.atr = (self.atr * 13 + tr) / 14.0
        return self.atr

    def _update_sessions(self, ts, h, l):
        if not self.cfg.use_sessions:
            return
        hour = (ts // 3_600_000) % 24
        in_session = None
        for name, start, end in self.cfg.sessions:
            if start <= hour < end:
                in_session = name
                cur = self._sess.get(name)
                if cur is None:
                    self._sess[name] = {"h": h, "l": l}
                else:
                    cur["h"] = max(cur["h"], h)
                    cur["l"] = min(cur["l"], l)
                break
        # sesiones que estaban activas y ya terminaron -> niveles
        for name in list(self._sess):
            if name != in_session:
                cur = self._sess.pop(name)
                self._add(cur["h"], True, f"{name} H")
                self._add(cur["l"], False, f"{name} L")
        # día y semana previos
        day = ts // 86_400_000
        if self._day is None:
            self._day = (day, h, l)
        elif day != self._day[0]:
            self._prev_day = (self._day[1], self._day[2])
            self._day = (day, h, l)
            self.set_prev_day(*self._prev_day)
        else:
            self._day = (day, max(self._day[1], h), min(self._day[2], l))
        week = ts // (7 * 86_400_000)
        if self._week is None:
            self._week = (week, h, l)
        elif week != self._week[0]:
            self._prev_week = (self._week[1], self._week[2])
            self._week = (week, h, l)
            self.set_prev_week(*self._prev_week)
        else:
            self._week = (week, max(self._week[1], h), min(self._week[2], l))

    def _update_pivots(self):
        i = self._n - 1
        sw = self.sw_len
        p = i - sw
        if p - sw < 0 or self.atr is None:
            return
        ph = self.highs[p]
        pl = self.lows[p]
        win_h = [self.highs[j] for j in range(p - sw, p + sw + 1) if j != p]
        win_l = [self.lows[j] for j in range(p - sw, p + sw + 1) if j != p]
        if win_h and ph > max(win_h):
            if (self.cfg.use_eq and self.last_ph is not None
                    and abs(ph - self.last_ph) <= self.atr * self.cfg.eq_tol):
                self._add(max(ph, self.last_ph), True, "EQH")
            self.last_ph = ph
        if win_l and pl < min(win_l):
            if (self.cfg.use_eq and self.last_pl is not None
                    and abs(pl - self.last_pl) <= self.atr * self.cfg.eq_tol):
                self._add(min(pl, self.last_pl), False, "EQL")
            self.last_pl = pl

    def _detect_sweeps(self, h, l, c):
        swept = []
        for lvl in list(self.levels):
            if lvl.is_high and h > lvl.price and c < lvl.price:
                swept.append(lvl)
                self.levels.remove(lvl)
            elif (not lvl.is_high) and l < lvl.price and c > lvl.price:
                swept.append(lvl)
                self.levels.remove(lvl)
        return swept
