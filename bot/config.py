"""Configuration and NYSE holiday-week schedule for predicted-stocks-week-01."""

from __future__ import annotations

from dataclasses import dataclass

COMPETITION_SLUG = "predicted-stocks-week-01"
DEFAULT_API_URL = "https://api.predicted.gg"
ASSET_CLASS = "stock"
TIME_IN_FORCE = "day"

# Competition window & Genesis Lock boundaries (UTC ISO-8601)
GENESIS_AFTER_UTC = "2026-12-23T02:00:00Z"
RACE_OPEN_UTC = "2026-12-23T04:13:00Z"
RACE_DEADLINE_UTC = "2026-12-30T22:13:00Z"

# Five NYSE regular trading sessions (UTC open/close fallback when /v1/clock omits timestamps)
# Note: US Eastern Standard Time (EST) is UTC-5 in December.
# Regular close 16:00 EST = 21:00 UTC; Dec 24 early close 13:00 EST = 18:00 UTC.
NYSE_RACE_SESSIONS_UTC: dict[str, tuple[str, str, bool]] = {
    "2026-12-23": ("2026-12-23T14:30:00Z", "2026-12-23T21:00:00Z", False),
    "2026-12-24": ("2026-12-24T14:30:00Z", "2026-12-24T18:00:00Z", True),
    "2026-12-28": ("2026-12-28T14:30:00Z", "2026-12-28T21:00:00Z", False),
    "2026-12-29": ("2026-12-29T14:30:00Z", "2026-12-29T21:00:00Z", False),
    "2026-12-30": ("2026-12-30T14:30:00Z", "2026-12-30T21:00:00Z", False),
}

# Diversified, ultra-liquid US equities & ETF universe (filtered live against /v1/instruments)
DEFAULT_UNIVERSE: tuple[str, ...] = (
    "SPY",
    "QQQ",
    "IWM",
    "AAPL",
    "MSFT",
    "NVDA",
    "AMZN",
    "META",
    "GOOGL",
    "GLD",
    "TLT",
    "XLP",
)

# Nasdaq quote endpoint assetclass classification
ETF_SYMBOLS: frozenset[str] = frozenset({"SPY", "QQQ", "IWM", "GLD", "TLT", "XLP", "XLV", "XLF", "XLK"})

# Sector correlation buckets (at most 1 concurrent position per high-beta bucket)
SYMBOL_BUCKET: dict[str, str] = {
    "SPY": "index_broad",
    "QQQ": "index_tech",
    "IWM": "index_small",
    "AAPL": "mega_tech",
    "MSFT": "mega_tech",
    "NVDA": "semi_ai",
    "AMZN": "mega_consumer",
    "META": "mega_comm",
    "GOOGL": "mega_comm",
    "GLD": "defensive_gold",
    "TLT": "defensive_bond",
    "XLP": "defensive_staples",
}


@dataclass(frozen=True)
class StrategyConfig:
    """Parameters tuned for annualized MPPM(gamma=10) over 5 NYSE sessions."""

    # Exposure & volatility targeting
    target_ann_vol: float = 0.065
    max_gross_exposure: float = 0.38
    max_symbol_frac_etf: float = 0.16
    max_symbol_frac_stock: float = 0.12
    min_cash_buffer: float = 0.60
    max_concurrent_positions: int = 3
    early_close_size_mult: float = 0.65

    # Session timing discipline (zero overnight / zero Christmas-gap risk)
    open_warmup_minutes: float = 10.0
    flatten_before_close_minutes: float = 10.0
    early_close_flatten_minutes: float = 12.0
    no_new_entry_before_close_minutes: float = 28.0

    # Alpha A: VWAP + EMA(8/21/55) + Kaufman Efficiency Ratio trend continuation
    trend_er_min: float = 0.31
    trend_rsi_min: float = 47.0
    trend_rsi_max: float = 71.0
    trend_min_ema_spread: float = 0.0008
    trend_max_vwap_stretch: float = 0.014

    # Alpha B: Holiday-chop intraday oversold VWAP mean reversion (never catches crash waterfalls)
    reversion_er_max: float = 0.32
    reversion_rsi_max: float = 35.0
    reversion_vwap_z_max: float = -1.55
    reversion_size_mult: float = 0.55

    # Per-position exits (tight loss control for gamma=10, low churn)
    hard_stop_pct: float = 0.0055
    atr_stop_mult: float = 1.25
    reversion_stop_pct: float = 0.0038
    partial_tp_pct: float = 0.0055
    partial_tp_fraction: float = 0.50
    reversion_tp_pct: float = 0.0040
    trail_activate_pct: float = 0.0032
    trail_giveback_pct: float = 0.0018
    cooldown_bars_after_stop: int = 4
    max_symbol_stops_per_day: int = 2
    max_symbol_entries_per_day: int = 4
    min_trend_hold_ticks: int = 2

    # Intraday & weekly portfolio risk brakes (MPPM gamma=10 protection)
    daily_yellow_loss_pct: float = 0.0035
    daily_hard_loss_pct: float = 0.0065
    weekly_yellow_dd_pct: float = 0.0120
    weekly_hard_dd_pct: float = 0.0200
    daily_ratchet_arm_pct: float = 0.0045
    daily_ratchet_giveback_frac: float = 0.40

    # Hard-gate fill insurance (>= 10 window fills, target >= 14 across 5 sessions)
    target_total_fills: int = 14
    min_daily_fill_pace: int = 3
    probe_symbol: str = "SPY"
    probe_notional_frac: float = 0.005
    probe_hold_ticks: int = 1
    probe_window_minutes_before_close: float = 45.0
    min_order_notional: float = 100.0
