"""Weekly US equities dual-regime trading strategy optimized for MPPM(gamma=10).

Designed specifically for the five NYSE trading sessions of predicted-stocks-week-01
(Wed Dec 23, Thu Dec 24 early close 13:00 ET, Mon Dec 28, Tue Dec 29, Wed Dec 30):
  - Zero overnight / zero Christmas-weekend gap exposure (mandatory EOD flatten).
  - Cross-sectional volatility-adjusted momentum + intraday VWAP & Kaufman ER filter.
  - Holiday-chop intraday oversold VWAP mean-reversion sleeve.
  - Defensive ETF inclusion (GLD, TLT, XLP) to capture positive days during equity pullbacks.
  - Strict intraday daily loss limit, weekly drawdown brake, and profit ratchet.
  - Controlled low-impact fill-count insurance guaranteeing >= 10 clean tagged stock fills.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from typing import Any

from .config import ETF_SYMBOLS, NYSE_RACE_SESSIONS_UTC, SYMBOL_BUCKET, StrategyConfig
from .indicators import (
    EST_OFFSET,
    Bar,
    atr,
    ema_series,
    kaufman_er,
    realized_vol_annualized,
    rsi,
    session_vwap_and_zscore,
)
from .predicted_api import ClockState, parse_iso_utc


@dataclass
class PositionSnapshot:
    symbol: str
    qty: float
    avg_cost: float
    mark_price: float | None = None


@dataclass
class OrderIntent:
    symbol: str
    side: str  # "buy" or "sell"
    reason: str
    notional: float | None = None
    qty: float | None = None
    is_probe: bool = False


@dataclass
class ManagedPosition:
    symbol: str
    sleeve: str  # "trend" | "reversion" | "probe"
    entry_price: float
    peak_price: float
    trimmed: bool = False
    ticks_held: int = 0


@dataclass
class StrategyMemory:
    """Serializable runtime memory persisted across restarts."""

    weekly_peak_equity: float = 0.0
    active_day: str = ""
    day_start_equity: float = 0.0
    day_peak_equity: float = 0.0
    day_locked_green: bool = False
    day_halted_loss: bool = False
    day_fills_baseline: int = 0
    managed: dict[str, ManagedPosition] = field(default_factory=dict)
    cooldown_ticks: dict[str, int] = field(default_factory=dict)
    day_stop_counts: dict[str, int] = field(default_factory=dict)
    day_entry_counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "weekly_peak_equity": self.weekly_peak_equity,
            "active_day": self.active_day,
            "day_start_equity": self.day_start_equity,
            "day_peak_equity": self.day_peak_equity,
            "day_locked_green": self.day_locked_green,
            "day_halted_loss": self.day_halted_loss,
            "day_fills_baseline": self.day_fills_baseline,
            "managed": {
                sym: {
                    "symbol": mp.symbol,
                    "sleeve": mp.sleeve,
                    "entry_price": mp.entry_price,
                    "peak_price": mp.peak_price,
                    "trimmed": mp.trimmed,
                    "ticks_held": mp.ticks_held,
                }
                for sym, mp in self.managed.items()
            },
            "cooldown_ticks": dict(self.cooldown_ticks),
            "day_stop_counts": dict(self.day_stop_counts),
            "day_entry_counts": dict(self.day_entry_counts),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> StrategyMemory:
        mem = cls(
            weekly_peak_equity=float(raw.get("weekly_peak_equity") or 0.0),
            active_day=str(raw.get("active_day") or ""),
            day_start_equity=float(raw.get("day_start_equity") or 0.0),
            day_peak_equity=float(raw.get("day_peak_equity") or 0.0),
            day_locked_green=bool(raw.get("day_locked_green", False)),
            day_halted_loss=bool(raw.get("day_halted_loss", False)),
            day_fills_baseline=int(raw.get("day_fills_baseline") or 0),
            cooldown_ticks={str(k): int(v) for k, v in (raw.get("cooldown_ticks") or {}).items()},
            day_stop_counts={str(k): int(v) for k, v in (raw.get("day_stop_counts") or {}).items()},
            day_entry_counts={str(k): int(v) for k, v in (raw.get("day_entry_counts") or {}).items()},
        )
        for sym, item in (raw.get("managed") or {}).items():
            if isinstance(item, dict):
                mem.managed[str(sym)] = ManagedPosition(
                    symbol=str(item.get("symbol") or sym),
                    sleeve=str(item.get("sleeve") or "trend"),
                    entry_price=float(item.get("entry_price") or 0.0),
                    peak_price=float(item.get("peak_price") or 0.0),
                    trimmed=bool(item.get("trimmed", False)),
                    ticks_held=int(item.get("ticks_held") or 0),
                )
        return mem


@dataclass
class SessionTiming:
    day_key: str
    is_regular: bool
    is_early_close: bool
    minutes_since_open: float
    minutes_to_close: float


def resolve_session_timing(clock: ClockState) -> SessionTiming:
    """Resolve NYSE session open/close windows, explicitly honoring Dec 24 early close."""
    now_utc = clock.now_utc.astimezone(timezone.utc)
    day_key = now_utc.astimezone(EST_OFFSET).strftime("%Y-%m-%d")
    is_regular = clock.open_flag and clock.session == "regular" and clock.takes_market_orders

    fallback = NYSE_RACE_SESSIONS_UTC.get(day_key)
    open_dt: datetime | None = parse_iso_utc(fallback[0]) if fallback else None
    close_dt: datetime | None = clock.next_close
    is_early_close = bool(fallback[2]) if fallback else False

    if close_dt is None and fallback:
        close_dt = parse_iso_utc(fallback[1])

    if open_dt is None and close_dt is not None:
        # Derive 09:30 EST open on the same EST calendar date
        local_day = close_dt.astimezone(EST_OFFSET)
        open_dt = local_day.replace(hour=9, minute=30, second=0, microsecond=0).astimezone(timezone.utc)

    if open_dt is not None and close_dt is not None:
        session_hours = (close_dt - open_dt).total_seconds() / 3600.0
        if 0.5 < session_hours <= 4.5:
            is_early_close = True

    mins_since_open = (now_utc - open_dt).total_seconds() / 60.0 if open_dt else 60.0
    mins_to_close = (close_dt - now_utc).total_seconds() / 60.0 if close_dt else 120.0
    return SessionTiming(
        day_key=day_key,
        is_regular=is_regular,
        is_early_close=is_early_close,
        minutes_since_open=mins_since_open,
        minutes_to_close=mins_to_close,
    )


def _format_sell_qty(qty: float) -> float:
    return max(0.0, round(qty, 6))


class WeeklyEquitiesStrategy:
    """MPPM(gamma=10) regime-adaptive equities strategy for predicted-stocks-week-01."""

    def __init__(self, cfg: StrategyConfig | None = None) -> None:
        self.cfg = cfg or StrategyConfig()

    def _roll_session_state(
        self,
        mem: StrategyMemory,
        day_key: str,
        equity: float,
        window_fills: int,
    ) -> None:
        if equity > mem.weekly_peak_equity:
            mem.weekly_peak_equity = equity
        if mem.active_day != day_key:
            mem.active_day = day_key
            mem.day_start_equity = equity
            mem.day_peak_equity = equity
            mem.day_locked_green = False
            mem.day_halted_loss = False
            mem.day_fills_baseline = window_fills
            mem.cooldown_ticks.clear()
            mem.day_stop_counts.clear()
            mem.day_entry_counts.clear()
        elif equity > mem.day_peak_equity:
            mem.day_peak_equity = equity

    def _compute_symbol_features(self, symbol: str, bars: list[Bar]) -> dict[str, float]:
        closes = [b.close for b in bars]
        price = closes[-1]
        e8 = ema_series(closes, 8)[-1]
        e21_s = ema_series(closes, 21)
        e21 = e21_s[-1]
        e21_prev = e21_s[-4] if len(e21_s) >= 4 else e21_s[0]
        e55 = ema_series(closes, 55)[-1] if len(closes) >= 20 else e21
        rsi14 = rsi(closes, 14)
        atr14 = atr(bars, 14)
        er12 = kaufman_er(closes, 12)
        ann_vol = realized_vol_annualized(closes, bars_per_day=78, lookback=36)
        vwap, vwap_z, sess_bars = session_vwap_and_zscore(bars)
        ema_spread = (e8 - e21) / e21 if e21 > 0.0 else 0.0
        ema21_slope = (e21 - e21_prev) / e21_prev if e21_prev > 0.0 else 0.0
        ret_3 = (closes[-1] - closes[-4]) / closes[-4] if len(closes) >= 4 and closes[-4] > 0 else 0.0
        prev_close = closes[-2] if len(closes) >= 2 else price
        bull_bar = 1.0 if (bars[-1].close >= bars[-1].open or price > prev_close) else 0.0
        return {
            "price": price,
            "e8": e8,
            "e21": e21,
            "e55": e55,
            "rsi14": rsi14,
            "atr14": atr14,
            "er12": er12,
            "ann_vol": ann_vol,
            "vwap": vwap,
            "vwap_z": vwap_z,
            "sess_bars": float(sess_bars),
            "ema_spread": ema_spread,
            "ema21_slope": ema21_slope,
            "ret_3": ret_3,
            "bull_bar": bull_bar,
        }

    def _flatten_all(
        self,
        positions: dict[str, PositionSnapshot],
        mem: StrategyMemory,
        reason: str,
    ) -> list[OrderIntent]:
        intents: list[OrderIntent] = []
        for sym, pos in sorted(positions.items()):
            if pos.qty > 1e-6:
                intents.append(OrderIntent(symbol=sym, side="sell", qty=_format_sell_qty(pos.qty), reason=reason))
                mem.managed.pop(sym, None)
        return intents

    def evaluate(
        self,
        *,
        clock: ClockState,
        equity: float,
        cash: float,
        positions: dict[str, PositionSnapshot],
        bars_by_symbol: dict[str, list[Bar]],
        window_fills: int,
        mem: StrategyMemory,
    ) -> tuple[list[OrderIntent], dict[str, Any]]:
        """Evaluate one live strategy tick and return ordered stock intents + telemetry."""
        cfg = self.cfg
        timing = resolve_session_timing(clock)
        telemetry: dict[str, Any] = {
            "day": timing.day_key,
            "session": clock.session,
            "is_regular": timing.is_regular,
            "is_early_close": timing.is_early_close,
            "mins_since_open": round(timing.minutes_since_open, 1),
            "mins_to_close": round(timing.minutes_to_close, 1),
            "equity": round(equity, 2),
            "cash": round(cash, 2),
            "window_fills": window_fills,
        }

        if not timing.is_regular or equity <= 0.0:
            telemetry["action"] = "WAIT_SESSION_CLOSED"
            return [], telemetry

        self._roll_session_state(mem, timing.day_key, equity, window_fills)

        # Decrement stop-loss cooldowns
        for sym in list(mem.cooldown_ticks.keys()):
            mem.cooldown_ticks[sym] -= 1
            if mem.cooldown_ticks[sym] <= 0:
                mem.cooldown_ticks.pop(sym, None)

        # Reconcile managed position records against actual venue holdings
        for sym in list(mem.managed.keys()):
            if sym not in positions or positions[sym].qty <= 1e-6:
                mem.managed.pop(sym, None)
        for sym, pos in positions.items():
            if pos.qty > 1e-6 and sym not in mem.managed:
                px = pos.mark_price or pos.avg_cost or (bars_by_symbol[sym][-1].close if sym in bars_by_symbol else 0.0)
                mem.managed[sym] = ManagedPosition(symbol=sym, sleeve="trend", entry_price=px, peak_price=px)

        day_ret = (equity - mem.day_start_equity) / mem.day_start_equity if mem.day_start_equity > 0 else 0.0
        day_peak_ret = (mem.day_peak_equity - mem.day_start_equity) / mem.day_start_equity if mem.day_start_equity > 0 else 0.0
        weekly_dd = (mem.weekly_peak_equity - equity) / mem.weekly_peak_equity if mem.weekly_peak_equity > 0 else 0.0
        day_fills = max(0, window_fills - mem.day_fills_baseline)

        telemetry.update(
            {
                "day_ret_pct": round(day_ret * 100.0, 3),
                "day_peak_ret_pct": round(day_peak_ret * 100.0, 3),
                "weekly_dd_pct": round(weekly_dd * 100.0, 3),
                "day_fills": day_fills,
            }
        )

        # 1. Mandatory EOD flatten (zero overnight & Christmas-weekend gap risk)
        flatten_cutoff = (
            cfg.early_close_flatten_minutes if timing.is_early_close else cfg.flatten_before_close_minutes
        )
        if timing.minutes_to_close <= flatten_cutoff:
            intents = self._flatten_all(positions, mem, reason="EOD_FLATTEN")
            telemetry["action"] = "EOD_FLATTEN" if intents else "EOD_FLAT_HOLD"
            return intents, telemetry

        # 2. Portfolio daily loss brake & weekly drawdown brake
        if day_ret <= -cfg.daily_hard_loss_pct:
            mem.day_halted_loss = True
        if weekly_dd >= cfg.weekly_hard_dd_pct:
            intents = self._flatten_all(positions, mem, reason="WEEKLY_HARD_DD_BRAKE")
            telemetry["action"] = "WEEKLY_HARD_DD_BRAKE"
            return intents, telemetry
        if mem.day_halted_loss:
            intents = self._flatten_all(positions, mem, reason="DAILY_HARD_LOSS_BRAKE")
            telemetry["action"] = "DAILY_HARD_LOSS_BRAKE"
            return intents, telemetry

        # 3. Intraday Profit Ratchet (lock green day for MPPM gamma=10 consistency)
        if day_peak_ret >= cfg.daily_ratchet_arm_pct:
            floor_ret = day_peak_ret * (1.0 - cfg.daily_ratchet_giveback_frac)
            if day_ret <= floor_ret:
                mem.day_locked_green = True
        if mem.day_locked_green:
            intents = self._flatten_all(positions, mem, reason="PROFIT_RATCHET_LOCK")
            telemetry["action"] = "PROFIT_RATCHET_LOCK"
            return intents, telemetry

        # 4. Opening auction warmup (skip chaotic 9:30-9:40 AM ET opening print)
        if timing.minutes_since_open < cfg.open_warmup_minutes:
            telemetry["action"] = "OPEN_WARMUP"
            return [], telemetry

        # Compute features for every priced symbol
        features: dict[str, dict[str, float]] = {}
        for sym, bars in bars_by_symbol.items():
            if len(bars) >= 24:
                features[sym] = self._compute_symbol_features(sym, bars)

        intents: list[OrderIntent] = []

        # 5. Manage open positions (probe close, hard stop, trailing stop, partial TP, trend break)
        for sym, pos in sorted(positions.items()):
            if pos.qty <= 1e-6:
                continue
            mp = mem.managed[sym]
            mp.ticks_held += 1
            feat = features.get(sym)
            price = feat["price"] if feat else (pos.mark_price or pos.avg_cost)
            if price <= 0.0:
                continue
            if mp.entry_price <= 0.0:
                mp.entry_price = price
            if price > mp.peak_price:
                mp.peak_price = price

            gain = (price - mp.entry_price) / mp.entry_price
            draw_from_peak = (mp.peak_price - price) / mp.peak_price if mp.peak_price > 0 else 0.0

            if mp.sleeve == "probe":
                if mp.ticks_held >= cfg.probe_hold_ticks:
                    intents.append(OrderIntent(symbol=sym, side="sell", qty=_format_sell_qty(pos.qty), reason="PROBE_EXIT", is_probe=True))
                    mem.managed.pop(sym, None)
                continue

            atr_pct = (feat["atr14"] / price) if feat and price > 0 else cfg.hard_stop_pct
            if mp.sleeve == "reversion":
                stop_pct = min(cfg.reversion_stop_pct, max(0.0025, cfg.atr_stop_mult * atr_pct))
                if gain <= -stop_pct:
                    intents.append(OrderIntent(symbol=sym, side="sell", qty=_format_sell_qty(pos.qty), reason="REVERSION_STOP"))
                    mem.managed.pop(sym, None)
                    mem.cooldown_ticks[sym] = cfg.cooldown_bars_after_stop
                    mem.day_stop_counts[sym] = mem.day_stop_counts.get(sym, 0) + 1
                    continue
                vwap_hit = bool(feat and price >= feat["vwap"] * 0.9995 and gain > 0.001)
                if gain >= cfg.reversion_tp_pct or vwap_hit or mp.ticks_held >= 12:
                    intents.append(OrderIntent(symbol=sym, side="sell", qty=_format_sell_qty(pos.qty), reason="REVERSION_TP"))
                    mem.managed.pop(sym, None)
                    continue
            else:
                stop_pct = min(cfg.hard_stop_pct, max(0.0030, cfg.atr_stop_mult * atr_pct))
                if gain <= -stop_pct:
                    intents.append(OrderIntent(symbol=sym, side="sell", qty=_format_sell_qty(pos.qty), reason="TREND_STOP_LOSS"))
                    mem.managed.pop(sym, None)
                    mem.cooldown_ticks[sym] = cfg.cooldown_bars_after_stop
                    mem.day_stop_counts[sym] = mem.day_stop_counts.get(sym, 0) + 1
                    continue

                peak_gain = (mp.peak_price - mp.entry_price) / mp.entry_price
                if peak_gain >= cfg.trail_activate_pct and draw_from_peak >= cfg.trail_giveback_pct:
                    intents.append(OrderIntent(symbol=sym, side="sell", qty=_format_sell_qty(pos.qty), reason="TRAIL_STOP"))
                    mem.managed.pop(sym, None)
                    continue

                # Partial profit-take locks realized gains + generates clean tagged stock fills
                if not mp.trimmed and gain >= cfg.partial_tp_pct:
                    trim_qty = _format_sell_qty(pos.qty * cfg.partial_tp_fraction)
                    if trim_qty * price >= cfg.min_order_notional:
                        intents.append(OrderIntent(symbol=sym, side="sell", qty=trim_qty, reason="PARTIAL_TP"))
                        mp.trimmed = True
                        continue

                # Trend breakdown exit (after min hold, lost both EMA21 and VWAP)
                if (
                    mp.ticks_held >= cfg.min_trend_hold_ticks
                    and feat
                    and feat["e8"] < feat["e21"] * 0.9990
                    and price < feat["vwap"] * 0.9990
                ):
                    intents.append(OrderIntent(symbol=sym, side="sell", qty=_format_sell_qty(pos.qty), reason="TREND_BREAK"))
                    mem.managed.pop(sym, None)
                    continue

        # Estimate post-exit exposure & active buckets
        exiting_full = {it.symbol for it in intents if it.side == "sell" and it.reason != "PARTIAL_TP"}
        current_exposure_usd = 0.0
        active_buckets: set[str] = set()
        open_count = 0
        for sym, pos in positions.items():
            if sym in exiting_full or pos.qty <= 1e-6:
                continue
            px = features[sym]["price"] if sym in features else (pos.mark_price or pos.avg_cost)
            qty_rem = pos.qty * (1.0 - cfg.partial_tp_fraction) if any(it.symbol == sym and it.reason == "PARTIAL_TP" for it in intents) else pos.qty
            current_exposure_usd += max(0.0, qty_rem * px)
            open_count += 1
            active_buckets.add(SYMBOL_BUCKET.get(sym, sym))

        # 6. No new alpha entries near market close
        allow_new_entries = timing.minutes_to_close > cfg.no_new_entry_before_close_minutes

        # Risk multiplier from yellow drawdown brakes and Dec 24 early close
        risk_mult = 1.0
        if timing.is_early_close:
            risk_mult *= cfg.early_close_size_mult
        if day_ret <= -cfg.daily_yellow_loss_pct or weekly_dd >= cfg.weekly_yellow_dd_pct:
            risk_mult *= 0.50

        max_gross_usd = equity * cfg.max_gross_exposure * risk_mult
        available_cash_usd = max(0.0, cash - equity * cfg.min_cash_buffer)
        remaining_budget_usd = min(max(0.0, max_gross_usd - current_exposure_usd), available_cash_usd)

        # 7. Cross-sectional candidate scoring (Alpha A: Trend; Alpha B: Holiday-Chop Reversion)
        spy_feat = features.get("SPY")
        market_stress = bool(
            spy_feat
            and spy_feat["e8"] < spy_feat["e21"] * 0.9985
            and spy_feat["price"] < spy_feat["vwap"]
        )
        if allow_new_entries and open_count < cfg.max_concurrent_positions and remaining_budget_usd >= cfg.min_order_notional:
            candidates: list[tuple[float, str, str, dict[str, float]]] = []
            for sym, feat in features.items():
                if sym in positions and positions[sym].qty > 1e-6:
                    continue
                if sym in mem.cooldown_ticks:
                    continue
                if mem.day_stop_counts.get(sym, 0) >= cfg.max_symbol_stops_per_day:
                    continue
                if mem.day_entry_counts.get(sym, 0) >= cfg.max_symbol_entries_per_day:
                    continue
                bucket = SYMBOL_BUCKET.get(sym, sym)
                if bucket in active_buckets:
                    continue

                price = feat["price"]
                er12 = feat["er12"]
                rsi14 = feat["rsi14"]
                vwap = feat["vwap"]
                vwap_z = feat["vwap_z"]
                ema_spread = feat["ema_spread"]
                ema21_slope = feat["ema21_slope"]
                ann_vol = feat["ann_vol"]
                is_defensive = bucket.startswith("defensive_")

                # Alpha A: Clean directional intraday trend aligned with EMA55, EMA21 & VWAP
                # Avoid parabolic overextension above VWAP to reduce whipsaw reversal entries.
                if (
                    er12 >= cfg.trend_er_min
                    and ema_spread >= cfg.trend_min_ema_spread
                    and feat["e21"] >= feat["e55"] * 0.9992
                    and ema21_slope >= -0.0001
                    and vwap < price <= vwap * (1.0 + cfg.trend_max_vwap_stretch)
                    and price > feat["e21"]
                    and cfg.trend_rsi_min <= rsi14 <= cfg.trend_rsi_max
                ):
                    score = (ema_spread * 100.0 + max(0.0, feat["ret_3"]) * 40.0) * er12 / max(0.08, ann_vol)
                    candidates.append((score, sym, "trend", feat))
                    continue

                # Alpha B: Holiday-chop oversold dip below VWAP (blocked during broad market selloffs
                # and structural downtrends so we never catch falling knives).
                if (
                    (not market_stress or is_defensive)
                    and feat["e21"] >= feat["e55"] * 0.9965
                    and feat["ret_3"] > -0.0075
                    and er12 <= cfg.reversion_er_max
                    and rsi14 <= cfg.reversion_rsi_max
                    and vwap_z <= cfg.reversion_vwap_z_max
                    and feat["bull_bar"] >= 0.5
                    and feat["sess_bars"] >= 6.0
                ):
                    score = (abs(vwap_z) * (cfg.reversion_rsi_max - rsi14 + 5.0) * 0.05) / max(0.08, ann_vol)
                    candidates.append((score, sym, "reversion", feat))

            candidates.sort(key=lambda row: row[0], reverse=True)
            for score, sym, sleeve, feat in candidates:
                if open_count >= cfg.max_concurrent_positions or remaining_budget_usd < cfg.min_order_notional:
                    break
                bucket = SYMBOL_BUCKET.get(sym, sym)
                if bucket in active_buckets:
                    continue

                sym_cap = cfg.max_symbol_frac_etf if sym in ETF_SYMBOLS else cfg.max_symbol_frac_stock
                vol_weight = cfg.target_ann_vol / max(0.08, feat["ann_vol"])
                target_frac = min(sym_cap, max(0.04, vol_weight * 0.35)) * risk_mult
                if sleeve == "reversion":
                    target_frac *= cfg.reversion_size_mult

                notional = min(equity * target_frac, remaining_budget_usd)
                if notional < cfg.min_order_notional:
                    continue

                intents.append(
                    OrderIntent(
                        symbol=sym,
                        side="buy",
                        notional=round(notional, 2),
                        reason=f"ALPHA_{sleeve.upper()}_SCORE_{score:.2f}",
                    )
                )
                mem.managed[sym] = ManagedPosition(
                    symbol=sym,
                    sleeve=sleeve,
                    entry_price=feat["price"],
                    peak_price=feat["price"],
                )
                mem.day_entry_counts[sym] = mem.day_entry_counts.get(sym, 0) + 1
                active_buckets.add(bucket)
                open_count += 1
                remaining_budget_usd -= notional

        # 8. Hard-gate fill-count insurance (>= 10 total fills required, pace >= 3/day)
        # If market is dead flat and we are behind fill pace with <45m left (and >15m left),
        # run a tiny 0.5% SPY micro-probe closed on the next tick (<0.01% equity variance).
        needs_fills = window_fills < cfg.target_total_fills and day_fills < cfg.min_daily_fill_pace
        in_probe_window = (flatten_cutoff + 4.0) < timing.minutes_to_close <= cfg.probe_window_minutes_before_close
        probe_sym = cfg.probe_symbol if cfg.probe_symbol in bars_by_symbol else (next(iter(bars_by_symbol.keys()), ""))
        if (
            needs_fills
            and in_probe_window
            and not intents
            and probe_sym
            and (probe_sym not in positions or positions[probe_sym].qty <= 1e-6)
        ):
            probe_notional = max(cfg.min_order_notional, round(equity * cfg.probe_notional_frac, 2))
            if cash >= probe_notional + equity * 0.20:
                px = bars_by_symbol[probe_sym][-1].close
                intents.append(
                    OrderIntent(
                        symbol=probe_sym,
                        side="buy",
                        notional=probe_notional,
                        reason="FILL_INSURANCE_PROBE",
                        is_probe=True,
                    )
                )
                mem.managed[probe_sym] = ManagedPosition(
                    symbol=probe_sym,
                    sleeve="probe",
                    entry_price=px,
                    peak_price=px,
                )

        telemetry["action"] = "ORDERS" if intents else "HOLD"
        telemetry["intents"] = len(intents)
        telemetry["open_positions"] = len(mem.managed)
        return intents, telemetry
