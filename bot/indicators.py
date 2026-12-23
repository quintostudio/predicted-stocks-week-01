"""Quantitative indicators and exact MPPM(gamma=10) metrics (Python stdlib only)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Sequence

EST_OFFSET = timezone(timedelta(hours=-5))


@dataclass(frozen=True)
class Bar:
    """Single OHLCV market bar with UTC Unix epoch timestamp in seconds."""

    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def ema_series(values: Sequence[float], period: int) -> list[float]:
    """Compute exponential moving average series with SMA initialization."""
    if not values or period <= 0:
        return []
    if len(values) < period:
        avg = sum(values) / len(values)
        return [avg for _ in values]
    alpha = 2.0 / (period + 1.0)
    seed = sum(values[:period]) / period
    out = [seed] * period
    cur = seed
    for val in values[period:]:
        cur = alpha * val + (1.0 - alpha) * cur
        out.append(cur)
    return out


def rsi(closes: Sequence[float], period: int = 14) -> float:
    """Compute Wilder RSI(period) on close prices; returns 50.0 when insufficient data."""
    if len(closes) < period + 1:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        delta = closes[i] - closes[i - 1]
        if delta >= 0.0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gain = delta if delta > 0.0 else 0.0
        loss = -delta if delta < 0.0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss <= 1e-12:
        return 100.0 if avg_gain > 1e-12 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def atr(bars: Sequence[Bar], period: int = 14) -> float:
    """Compute Wilder ATR(period) from OHLC bars."""
    if len(bars) < 2:
        return 0.0
    trs: list[float] = []
    for i in range(1, len(bars)):
        cur = bars[i]
        prev_c = bars[i - 1].close
        tr = max(
            cur.high - cur.low,
            abs(cur.high - prev_c),
            abs(cur.low - prev_c),
        )
        trs.append(max(0.0, tr))
    if not trs:
        return 0.0
    if len(trs) <= period:
        return sum(trs) / len(trs)
    val = sum(trs[:period]) / period
    for tr in trs[period:]:
        val = (val * (period - 1) + tr) / period
    return val


def kaufman_er(closes: Sequence[float], window: int = 12) -> float:
    """Unsigned Kaufman Efficiency Ratio in [0, 1] over the last `window` intervals."""
    if len(closes) < window + 1 or window <= 0:
        return 0.0
    segment = closes[-(window + 1) :]
    net = abs(segment[-1] - segment[0])
    path = sum(abs(segment[i] - segment[i - 1]) for i in range(1, len(segment)))
    if path <= 1e-12:
        return 0.0
    return min(1.0, max(0.0, net / path))


def realized_vol_annualized(closes: Sequence[float], bars_per_day: int = 78, lookback: int = 36) -> float:
    """Annualized log-return volatility from 5-minute bars (78 regular bars/day, 252 days/yr)."""
    if len(closes) < 6:
        return 0.20
    seg = closes[-(lookback + 1) :] if len(closes) > lookback + 1 else closes
    rets: list[float] = []
    for i in range(1, len(seg)):
        if seg[i - 1] > 0.0 and seg[i] > 0.0:
            rets.append(math.log(seg[i] / seg[i - 1]))
    if len(rets) < 4:
        return 0.20
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / max(1, len(rets) - 1)
    ann = math.sqrt(max(0.0, var)) * math.sqrt(float(bars_per_day) * 252.0)
    return min(1.50, max(0.04, ann))


def session_vwap_and_zscore(bars: Sequence[Bar]) -> tuple[float, float, int]:
    """Compute intraday US/Eastern session VWAP, z-score of last close vs VWAP, and bar count."""
    if not bars:
        return 0.0, 0.0, 0
    last_day = datetime.fromtimestamp(bars[-1].ts, tz=EST_OFFSET).date()
    session_bars = [
        b for b in bars if datetime.fromtimestamp(b.ts, tz=EST_OFFSET).date() == last_day
    ]
    if not session_bars:
        session_bars = list(bars[-12:])

    pv_sum = 0.0
    vol_sum = 0.0
    for b in session_bars:
        typical = (b.high + b.low + b.close) / 3.0
        vol = b.volume if b.volume > 0.0 else 1.0
        pv_sum += typical * vol
        vol_sum += vol
    vwap = pv_sum / vol_sum if vol_sum > 0.0 else session_bars[-1].close

    devs = [(b.close - vwap) for b in session_bars]
    if len(devs) >= 3:
        var = sum(d * d for d in devs) / len(devs)
        std = math.sqrt(max(0.0, var))
    else:
        std = 0.0
    floor_std = max(vwap * 0.0012, 1e-6)
    zscore = (session_bars[-1].close - vwap) / max(std, floor_std)
    return vwap, zscore, len(session_bars)


def compute_mppm(
    period_returns: Sequence[float],
    gamma: float = 10.0,
    periods_per_year: float = 252.0,
    rf_per_period: float = 0.0,
    liquidated: bool = False,
) -> float:
    """Exact annualized Goetzmann-Ingersoll-Spiegel-Welch MPPM(gamma)."""
    if liquidated or not period_returns:
        return -100.0 if liquidated else 0.0
    one_minus_gamma = 1.0 - gamma
    acc = 0.0
    for r in period_returns:
        if 1.0 + r <= 0.0:
            return -100.0
        ratio = (1.0 + r) / (1.0 + rf_per_period)
        acc += ratio ** one_minus_gamma
    mean_g = acc / len(period_returns)
    if mean_g <= 0.0 or not math.isfinite(mean_g):
        return -100.0
    return (periods_per_year / one_minus_gamma) * math.log(mean_g)


def compute_max_drawdown(equity_curve: Sequence[float]) -> float:
    """Return max peak-to-trough drawdown as a non-negative fraction in [0, 1]."""
    if not equity_curve:
        return 0.0
    peak = equity_curve[0]
    max_dd = 0.0
    for eq in equity_curve:
        if eq > peak:
            peak = eq
        if peak > 0.0:
            dd = (peak - eq) / peak
            if dd > max_dd:
                max_dd = dd
    return min(1.0, max(0.0, max_dd))
