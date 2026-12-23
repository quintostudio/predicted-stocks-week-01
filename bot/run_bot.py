"""Live trading runner for predicted-stocks-week-01 across all 5 NYSE sessions.

Features:
  - Startup order-sequence recovery from GET /v1/orders + atomic JSON state file
    so client_order_id mf1.<commit8>.<n> never collides after restarts.
  - Dynamic stock universe validation against GET /v1/instruments?asset_class=stock.
  - Clock-aware polling: fast ticks during NYSE regular session, low-rate sleep
    when market is closed / overnight / Christmas Dec 25 / weekend.
  - Structured JSONL audit log (gitignored) + concise stdout telemetry.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from .config import (
    ASSET_CLASS,
    COMPETITION_SLUG,
    DEFAULT_API_URL,
    DEFAULT_UNIVERSE,
    RACE_OPEN_UTC,
    StrategyConfig,
)
from .feeds import EquityDataFeed, parse_reference_prices
from .predicted_api import PredictedClient, parse_iso_utc
from .strategy import OrderIntent, PositionSnapshot, StrategyMemory, WeeklyEquitiesStrategy

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _load_runtime_state(state_path: Path) -> tuple[int, StrategyMemory]:
    if not state_path.exists():
        return 0, StrategyMemory()
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        seq = int(raw.get("seq") or 0)
        mem = StrategyMemory.from_dict(raw.get("memory") or {})
        return seq, mem
    except Exception:
        return 0, StrategyMemory()


def recover_max_sequence(client: PredictedClient, commit8: str, local_seq: int) -> int:
    """Scan venue order history so mf1.<commit8>.<n> continues monotonically after restarts."""
    prefix = f"mf1.{commit8.lower()}."
    max_seq = local_seq
    try:
        orders = client.list_orders(limit=200, max_pages=5)
        for item in orders:
            cid = str(item.get("client_order_id") or "")
            if cid.lower().startswith(prefix):
                tail = cid[len(prefix) :]
                if tail.isdigit():
                    max_seq = max(max_seq, int(tail))
    except Exception as exc:
        print(f"[WARN] Could not scan /v1/orders for sequence recovery: {exc}", file=sys.stderr)
    return max_seq


def count_window_stock_fills(client: PredictedClient, open_utc_iso: str = RACE_OPEN_UTC) -> int:
    """Count accepted stock fills inside the official race window."""
    open_dt = parse_iso_utc(open_utc_iso)
    fills = client.list_fills(limit=200, max_pages=5)
    count = 0
    for item in fills:
        if str(item.get("asset_class") or "") != ASSET_CLASS:
            continue
        ts = parse_iso_utc(item.get("filled_at") or item.get("created_at"))
        if open_dt is None or ts is None or ts >= open_dt:
            count += 1
    return count


def filter_tradable_symbols(client: PredictedClient, requested: list[str]) -> list[str]:
    """Filter candidate universe against live GET /v1/instruments?asset_class=stock."""
    try:
        instruments = client.list_instruments(asset_class=ASSET_CLASS, limit=200)
    except Exception as exc:
        print(f"[WARN] Could not fetch /v1/instruments, using requested universe: {exc}", file=sys.stderr)
        return requested

    tradable: set[str] = set()
    for inst in instruments:
        sym = str(inst.get("symbol") or "").upper()
        if not sym:
            continue
        close_only = bool(inst.get("close_only", False))
        status = str(inst.get("status") or "active").lower()
        tradable_flag = inst.get("tradable", True)
        if not close_only and status != "inactive" and bool(tradable_flag):
            tradable.add(sym)

    if not tradable:
        return requested
    filtered = [s for s in requested if s in tradable]
    return filtered or requested[:3]


def _append_audit(audit_path: Path, event: dict[str, Any]) -> None:
    try:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        with audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, separators=(",", ":")) + "\n")
    except OSError:
        pass


class LiveBotRunner:
    """Orchestrates live ticks against predicted.gg and external market feeds."""

    def __init__(
        self,
        *,
        client: PredictedClient,
        feed: EquityDataFeed,
        strategy: WeeklyEquitiesStrategy,
        commit8: str,
        symbols: list[str],
        state_path: Path,
        audit_path: Path,
        dry_run: bool = False,
    ) -> None:
        self.client = client
        self.feed = feed
        self.strategy = strategy
        self.commit8 = commit8.lower()
        self.symbols = symbols
        self.state_path = state_path
        self.audit_path = audit_path
        self.dry_run = dry_run

        local_seq, self.mem = _load_runtime_state(state_path)
        self.seq = recover_max_sequence(client, self.commit8, local_seq)
        self.active_symbols = filter_tradable_symbols(client, symbols)

    def _persist(self) -> None:
        _atomic_write_json(
            self.state_path,
            {
                "slug": COMPETITION_SLUG,
                "commit8": self.commit8,
                "seq": self.seq,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "memory": self.mem.to_dict(),
            },
        )

    def run_cycle(self) -> dict[str, Any]:
        clock = self.client.get_clock()
        account = self.client.get_account()
        equity = float(account.get("equity") or 0.0)
        cash = float(account.get("cash") or equity)

        raw_positions = self.client.get_positions()
        positions: dict[str, PositionSnapshot] = {}
        for item in raw_positions:
            if str(item.get("asset_class") or ASSET_CLASS) != ASSET_CLASS:
                continue
            sym = str(item.get("symbol") or "").upper()
            qty = float(item.get("qty") or 0.0)
            if not sym or qty <= 0.0:
                continue
            raw_mark = item.get("mark_price")
            positions[sym] = PositionSnapshot(
                symbol=sym,
                qty=qty,
                avg_cost=float(item.get("avg_cost") or 0.0),
                mark_price=float(raw_mark) if raw_mark is not None else None,
            )

        # Skip external feed fetches when market is closed
        if not (clock.open_flag and clock.session == "regular" and clock.takes_market_orders):
            ts = clock.now_utc.isoformat()
            summary = {
                "ts": ts,
                "session": clock.session,
                "action": "WAIT_SESSION_CLOSED",
                "equity": round(equity, 2),
                "open_positions": len(positions),
            }
            print(f"[{ts}] session={clock.session} equity=${equity:,.2f} (waiting for NYSE regular session)")
            return summary

        window_fills = count_window_stock_fills(self.client)
        fetch_syms = list(dict.fromkeys(list(self.active_symbols) + list(positions.keys())))
        bars_by_symbol = {}
        for sym in fetch_syms:
            mark = positions[sym].mark_price if sym in positions else None
            try:
                res = self.feed.fetch_bars(sym, mark_price=mark)
                bars_by_symbol[sym] = res.bars
            except Exception as exc:
                print(f"[WARN] Feed skipped for {sym}: {exc}", file=sys.stderr)

        intents, telemetry = self.strategy.evaluate(
            clock=clock,
            equity=equity,
            cash=cash,
            positions=positions,
            bars_by_symbol=bars_by_symbol,
            window_fills=window_fills,
            mem=self.mem,
        )

        executed: list[dict[str, Any]] = []
        for intent in intents:
            rec = self._execute_intent(intent)
            if rec is not None:
                executed.append(rec)

        self._persist()
        event = {
            "ts": clock.now_utc.isoformat(),
            "telemetry": telemetry,
            "executed": executed,
        }
        _append_audit(self.audit_path, event)
        print(
            f"[{event['ts']}] action={telemetry.get('action')} equity=${equity:,.2f} "
            f"day={telemetry.get('day_ret_pct', 0.0):+.3f}% fills={window_fills} "
            f"orders={len(executed)} mins_to_close={telemetry.get('mins_to_close')}"
        )
        return event

    def _execute_intent(self, intent: OrderIntent) -> dict[str, Any] | None:
        self.seq += 1
        cid = f"mf1.{self.commit8}.{self.seq}"
        if self.dry_run:
            return {
                "dry_run": True,
                "client_order_id": cid,
                "symbol": intent.symbol,
                "side": intent.side,
                "notional": intent.notional,
                "qty": intent.qty,
                "reason": intent.reason,
            }

        if intent.side == "buy":
            assert intent.notional is not None and intent.notional > 0.0
            resp = self.client.place_stock_market_order(
                cid,
                intent.symbol,
                "buy",
                notional=f"{intent.notional:.2f}",
            )
        else:
            assert intent.qty is not None and intent.qty > 0.0
            qty_str = f"{intent.qty:.6f}".rstrip("0").rstrip(".")
            resp = self.client.place_stock_market_order(
                cid,
                intent.symbol,
                "sell",
                qty=qty_str,
            )

        order = resp.get("order") if isinstance(resp.get("order"), dict) else {}
        receipt = resp.get("receipt") if isinstance(resp.get("receipt"), dict) else {}
        return {
            "client_order_id": cid,
            "order_id": receipt.get("order_id") or order.get("id") or "",
            "status": order.get("status") or "accepted",
            "symbol": intent.symbol,
            "side": intent.side,
            "notional": intent.notional,
            "qty": intent.qty,
            "reason": intent.reason,
        }


def compute_sleep_seconds(clock_session: str, poll_sec: int, closed_poll_sec: int) -> int:
    return poll_sec if clock_session == "regular" else closed_poll_sec


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live US equities bot for predicted-stocks-week-01")
    parser.add_argument("--api-url", default=os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL") or DEFAULT_API_URL)
    parser.add_argument("--commit8", default=os.environ.get("RACE_COMMIT8", ""))
    parser.add_argument("--symbols", default=os.environ.get("TRADE_SYMBOLS", ",".join(DEFAULT_UNIVERSE)))
    parser.add_argument("--poll-sec", type=int, default=int(os.environ.get("POLL_INTERVAL_SEC", "120")))
    parser.add_argument("--closed-poll-sec", type=int, default=int(os.environ.get("CLOSED_POLL_SEC", "300")))
    parser.add_argument("--state-file", default=os.environ.get("BOT_STATE_FILE", ".state_stocks_week01.json"))
    parser.add_argument("--audit-file", default=os.environ.get("BOT_AUDIT_FILE", ".audit_stocks_week01.jsonl"))
    parser.add_argument("--once", action="store_true", default=os.environ.get("ONCE", "") == "1")
    parser.add_argument("--dry-run", action="store_true", default=os.environ.get("DRY_RUN", "") == "1")
    args = parser.parse_args(argv)

    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing required environment variable: CT_API_KEY")
    commit8 = args.commit8.strip().lower()
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex chars from your submitted commit SHA")

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    ref_single_raw = os.environ.get("REFERENCE_PRICE", "").strip()
    ref_single = float(ref_single_raw) if ref_single_raw else None

    client = PredictedClient(api_key=api_key, base_url=args.api_url)
    feed = EquityDataFeed(
        price_feed_url=os.environ.get("PRICE_FEED_URL", ""),
        reference_prices=parse_reference_prices(),
        reference_price=ref_single,
    )
    runner = LiveBotRunner(
        client=client,
        feed=feed,
        strategy=WeeklyEquitiesStrategy(StrategyConfig()),
        commit8=commit8,
        symbols=symbols,
        state_path=Path(args.state_file),
        audit_path=Path(args.audit_file),
        dry_run=args.dry_run,
    )

    print(
        f"Starting {COMPETITION_SLUG} live bot | commit8={commit8} | "
        f"universe={','.join(runner.active_symbols)} | seq_start={runner.seq} | dry_run={args.dry_run}"
    )

    while True:
        session_name = "closed"
        try:
            event = runner.run_cycle()
            session_name = str(event.get("session") or (event.get("telemetry") or {}).get("session") or "closed")
        except Exception as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] cycle error: {exc}", file=sys.stderr)
        if args.once:
            break
        time.sleep(compute_sleep_seconds(session_name, max(15, args.poll_sec), max(60, args.closed_poll_sec)))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"run_bot.py fatal: {exc}", file=sys.stderr)
        raise SystemExit(1)
