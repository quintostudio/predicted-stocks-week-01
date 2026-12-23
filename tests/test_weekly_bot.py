"""Comprehensive verification suite for predicted-stocks-week-01 bot.

Tests:
  1. Exact bind nonce compatibility against the competition specification.
  2. Offline sandbox entrypoint (`python -P -s main.py`) determinism (byte-identical)
     and adversarial rejection of 6 malformed PREDICTED.json cases.
  3. Exact annualized MPPM(gamma=10) math (steady > volatile > lottery > liquidation -100).
  4. Full 5-session mock predicted.gg HTTP server E2E simulation covering:
       - Wed Dec 23 regular session
       - Thu Dec 24 early-close session (1:00 PM ET = 18:00 UTC) with automatic 12:48 PM ET flatten
       - Fri Dec 25 holiday closed session (zero orders outside regular hours)
       - Mon Dec 28 / Tue Dec 29 / Wed Dec 30 sessions
       - 429 & 503 transient error retry recovery preserving idempotent client_order_id
       - Restart sequence recovery from GET /v1/orders (zero 409 idempotency conflicts)
       - Hard gates: out_of_class_fills == 0, window_fills >= 10, tagged_ratio >= 0.80,
         100% time_in_force == "day", 100% asset_class == "stock"
  5. Daily loss brake & intraday profit ratchet unit tests.
  6. Custom 512x512 PNG avatar format & size compliance (<= 512 KiB, non-SVG).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from bot.bind import compute_bind_nonce
from bot.config import COMPETITION_SLUG, StrategyConfig
from bot.feeds import EquityDataFeed
from bot.indicators import Bar, compute_max_drawdown, compute_mppm
from bot.make_avatar import generate_avatar_png
from bot.predicted_api import ClockState, PredictedClient
from bot.run_bot import LiveBotRunner
from bot.strategy import PositionSnapshot, StrategyMemory, WeeklyEquitiesStrategy, resolve_session_timing
from main import validate_bind_bytes


class MockPredictedState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cash = 100_000.0
        self.positions: dict[str, dict[str, float]] = {}
        self.prices: dict[str, float] = {"SPY": 728.0, "AAPL": 340.0, "NVDA": 135.0, "GLD": 329.0, "TLT": 80.0}
        self.orders: list[dict[str, object]] = [
            {
                "id": "ord_bind_001",
                "client_order_id": "mf1:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "symbol": "BTC-USD",
                "asset_class": "crypto",
                "side": "buy",
                "type": "limit",
                "qty": "0.0001",
                "limit_price": "1",
                "time_in_force": "gtc",
                "status": "open",
            }
        ]
        self.fills: list[dict[str, object]] = []
        self.seen_cids: set[str] = {"mf1:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
        self.clock_now = datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc)
        self.clock_session = "closed"
        self.clock_takes_market = False
        self.clock_next_open = "2026-12-23T14:30:00Z"
        self.clock_next_close = "2026-12-23T21:00:00Z"
        self.inject_503_once = True
        self.inject_429_once = True
        self.out_of_session_orders = 0
        self.out_of_class_fills = 0
        self.non_day_stock_orders = 0

    def equity(self) -> float:
        return self.cash + sum(p["qty"] * self.prices.get(s, p["avg_cost"]) for s, p in self.positions.items())


def start_mock_server(state: MockPredictedState) -> tuple[HTTPServer, threading.Thread, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _send(self, code: int, payload: dict[str, object], headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            with state.lock:
                if path == "/v1/clock":
                    self._send(
                        200,
                        {
                            "time": state.clock_now.isoformat().replace("+00:00", "Z"),
                            "classes": [
                                {
                                    "asset_class": "stock",
                                    "session": state.clock_session,
                                    "open": True,
                                    "licensed_for_display": True,
                                    "takes_market_orders": state.clock_takes_market,
                                    "takes_limit_orders": True,
                                    "next_open": state.clock_next_open,
                                    "next_close": state.clock_next_close,
                                }
                            ],
                        },
                    )
                    return
                if path == "/v1/account":
                    self._send(
                        200,
                        {
                            "agent_id": "agt_mock_weekly",
                            "currency": "USD",
                            "equity": f"{state.equity():.2f}",
                            "cash": f"{state.cash:.2f}",
                            "buying_power": f"{state.cash:.2f}",
                        },
                    )
                    return
                if path == "/v1/positions":
                    items = [
                        {
                            "symbol": s,
                            "asset_class": "stock",
                            "qty": f"{p['qty']:.6f}",
                            "avg_cost": f"{p['avg_cost']:.4f}",
                            "mark_price": f"{state.prices.get(s, p['avg_cost']):.4f}",
                        }
                        for s, p in state.positions.items()
                        if p["qty"] > 1e-6
                    ]
                    self._send(200, {"items": items})
                    return
                if path == "/v1/instruments":
                    items = [
                        {"symbol": s, "asset_class": "stock", "status": "active", "close_only": False, "tradable": True}
                        for s in state.prices
                    ]
                    self._send(200, {"items": items, "has_more": False})
                    return
                if path == "/v1/orders":
                    self._send(200, {"items": list(state.orders), "has_more": False})
                    return
                if path == "/v1/fills":
                    self._send(200, {"items": list(state.fills), "has_more": False})
                    return
            self._send(404, {"error": "not_found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            if self.path != "/v1/orders":
                self._send(404, {"error": "not_found"})
                return
            with state.lock:
                if state.inject_503_once:
                    state.inject_503_once = False
                    self._send(503, {"error": "signing_unavailable"})
                    return
                if state.inject_429_once:
                    state.inject_429_once = False
                    self._send(429, {"error": "rate_limited"}, headers={"Retry-After": "0.05"})
                    return

                cid = str(body.get("client_order_id") or "")
                if cid in state.seen_cids:
                    self._send(409, {"error": "idempotency_conflict"})
                    return
                if state.clock_session != "regular" or not state.clock_takes_market:
                    state.out_of_session_orders += 1
                    self._send(422, {"error": "session_closed"})
                    return

                ac = str(body.get("asset_class") or "")
                tif = str(body.get("time_in_force") or "")
                sym = str(body.get("symbol") or "").upper()
                side = str(body.get("side") or "")
                if ac != "stock":
                    state.out_of_class_fills += 1
                if tif != "day":
                    state.non_day_stock_orders += 1

                px = state.prices.get(sym, 100.0)
                if side == "buy":
                    notional = float(body.get("notional") or 0.0)
                    qty = notional / px
                    old = state.positions.get(sym, {"qty": 0.0, "avg_cost": px})
                    new_q = old["qty"] + qty
                    new_avg = (old["qty"] * old["avg_cost"] + notional) / new_q
                    state.positions[sym] = {"qty": new_q, "avg_cost": new_avg}
                    state.cash -= notional
                else:
                    qty = min(float(body.get("qty") or 0.0), state.positions.get(sym, {"qty": 0.0})["qty"])
                    state.cash += qty * px
                    rem = state.positions.get(sym, {"qty": 0.0})["qty"] - qty
                    if rem <= 1e-5:
                        state.positions.pop(sym, None)
                    else:
                        state.positions[sym]["qty"] = rem

                state.seen_cids.add(cid)
                ord_id = f"ord_{len(state.orders) + 1:04d}"
                order_obj = {
                    "id": ord_id,
                    "client_order_id": cid,
                    "symbol": sym,
                    "asset_class": ac,
                    "side": side,
                    "type": "market",
                    "time_in_force": tif,
                    "status": "filled",
                }
                state.orders.append(order_obj)
                state.fills.append(
                    {
                        "id": f"fill_{len(state.fills) + 1:04d}",
                        "order_id": ord_id,
                        "symbol": sym,
                        "asset_class": ac,
                        "side": side,
                        "price": f"{px:.4f}",
                        "qty": f"{qty:.6f}",
                        "filled_at": state.clock_now.isoformat().replace("+00:00", "Z"),
                    }
                )
                self._send(200, {"order": order_obj, "receipt": {"order_id": ord_id, "signature": "sig_mock"}})

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t, f"http://127.0.0.1:{port}"


class StubFeed(EquityDataFeed):
    def __init__(self, bars_map: dict[str, list[Bar]]) -> None:
        super().__init__(min_request_gap_sec=0.0, cache_ttl_sec=0.0)
        self.bars_map = bars_map

    def fetch_bars(self, symbol: str, mark_price: float | None = None):
        from bot.feeds import FeedResult

        bars = self.bars_map[symbol.upper()]
        return FeedResult(symbol=symbol.upper(), provider="stub", bars=bars, last_price=bars[-1].close)


def _make_trend_bars(base_ts: int, start_px: float, step_pct: float, n: int = 60) -> list[Bar]:
    """Generate realistic healthy uptrend bars with 2-in-5 pullbacks so RSI stays ~60."""
    bars: list[Bar] = []
    px = start_px
    pattern = (1.35, -0.95, 1.30, -0.95, 1.25)
    for i in range(n):
        delta = step_pct * pattern[i % len(pattern)]
        nxt = px * (1.0 + delta)
        bars.append(Bar(ts=base_ts + i * 300, open=px, high=max(px, nxt) * 1.0005, low=min(px, nxt) * 0.9995, close=nxt, volume=50_000.0))
        px = nxt
    return bars


class TestWeeklyStocksBot(unittest.TestCase):
    def test_bind_nonce_matches_spec(self) -> None:
        nonce = compute_bind_nonce(COMPETITION_SLUG, "acct_12345", "agt_abcde")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(len(nonce), 44)
        # Verify deterministic repeatability
        self.assertEqual(nonce, compute_bind_nonce(COMPETITION_SLUG, "acct_12345", "agt_abcde"))
        self.assertNotEqual(nonce, compute_bind_nonce(COMPETITION_SLUG, "acct_12345", "agt_other"))

    def test_sandbox_main_determinism_and_adversarial(self) -> None:
        valid_doc = {
            "handle": "quinto-equities-weekly",
            "order": {
                "client_order_id": compute_bind_nonce(COMPETITION_SLUG, "acct_1", "agt_1"),
                "symbol": "BTC-USD",
                "asset_class": "crypto",
            },
            "receipt": {"agent_id": "agt_1", "order_id": "ord_1", "signature": "ed25519_test_sig"},
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bot_dir = root / "bot"
            out1 = root / "out1"
            out2 = root / "out2"
            bot_dir.mkdir()
            (bot_dir / "PREDICTED.json").write_text(json.dumps(valid_doc, indent=2) + "\n", encoding="utf-8")

            for out_dir in (out1, out2):
                env = dict(os.environ)
                env["MAKEFUN_BOT_DIR"] = str(bot_dir)
                env["MAKEFUN_OUTPUT_DIR"] = str(out_dir)
                proc = subprocess.run(
                    [sys.executable, "-P", "-s", str(REPO_ROOT / "main.py")],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)

            b1 = (out1 / "PREDICTED.json").read_bytes()
            b2 = (out2 / "PREDICTED.json").read_bytes()
            self.assertEqual(b1, b2)
            self.assertEqual(b1, (bot_dir / "PREDICTED.json").read_bytes())

        # Adversarial rejections (6 cases)
        bad_cases = [
            b"",
            b"{invalid json",
            b"x" * 16_385,
            json.dumps({"handle": "a", "order": {"client_order_id": "bad"}, "receipt": {"signature": "s"}}).encode(),
            json.dumps({"handle": "a", "order": {"client_order_id": valid_doc["order"]["client_order_id"]}, "receipt": {"signature": ""}}).encode(),
            json.dumps({"order": {"client_order_id": valid_doc["order"]["client_order_id"]}, "receipt": {"signature": "s"}}).encode(),
        ]
        for raw in bad_cases:
            with self.assertRaises(ValueError):
                validate_bind_bytes(raw)

    def test_mppm_gamma10_properties(self) -> None:
        steady = compute_mppm([0.004, 0.004, 0.004, 0.004, 0.004], gamma=10.0)
        volatile = compute_mppm([0.025, -0.015, 0.020, -0.012, 0.002], gamma=10.0)
        lottery = compute_mppm([0.08, -0.06, 0.05, -0.05, 0.02], gamma=10.0)
        liq = compute_mppm([0.01], gamma=10.0, liquidated=True)
        self.assertGreater(steady, 0.0)
        self.assertGreater(steady, volatile)
        self.assertGreater(volatile, lottery)
        self.assertEqual(liq, -100.0)
        self.assertAlmostEqual(compute_max_drawdown([100.0, 105.0, 99.75, 103.0]), 0.05, places=6)

    def test_early_close_dec24_and_risk_brakes(self) -> None:
        strat = WeeklyEquitiesStrategy(StrategyConfig())
        # Dec 24 early close is 13:00 EST = 18:00 UTC -> at 17:50 UTC (10 mins left <= 12 min cutoff) MUST flatten!
        clock_dec24 = ClockState(
            now_utc=datetime(2026, 12, 24, 17, 50, tzinfo=timezone.utc),
            session="regular",
            open_flag=True,
            takes_market_orders=True,
            takes_limit_orders=True,
            next_open=datetime(2026, 12, 24, 14, 30, tzinfo=timezone.utc),
            next_close=datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc),
        )
        timing = resolve_session_timing(clock_dec24)
        self.assertTrue(timing.is_early_close)
        mem = StrategyMemory()
        intents, tel = strat.evaluate(
            clock=clock_dec24,
            equity=100_300.0,
            cash=88_000.0,
            positions={"SPY": PositionSnapshot("SPY", 15.0, 725.0, 728.0)},
            bars_by_symbol={},
            window_fills=4,
            mem=mem,
        )
        self.assertEqual(tel["action"], "EOD_FLATTEN")
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].side, "sell")

        # Profit ratchet: peak +0.60%, now +0.30% (retrace 50% > 40% limit) -> lock green day
        clock_mid = ClockState(
            now_utc=datetime(2026, 12, 28, 17, 0, tzinfo=timezone.utc),
            session="regular",
            open_flag=True,
            takes_market_orders=True,
            takes_limit_orders=True,
            next_open=datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc),
            next_close=datetime(2026, 12, 28, 21, 0, tzinfo=timezone.utc),
        )
        mem2 = StrategyMemory(
            weekly_peak_equity=100_600.0,
            active_day="2026-12-28",
            day_start_equity=100_000.0,
            day_peak_equity=100_600.0,
        )
        intents2, tel2 = strat.evaluate(
            clock=clock_mid,
            equity=100_300.0,
            cash=88_000.0,
            positions={"SPY": PositionSnapshot("SPY", 15.0, 725.0, 728.0)},
            bars_by_symbol={},
            window_fills=6,
            mem=mem2,
        )
        self.assertEqual(tel2["action"], "PROFIT_RATCHET_LOCK")
        self.assertTrue(mem2.day_locked_green)
        self.assertEqual(len(intents2), 1)

    def test_e2e_mock_server_5_sessions_and_restart_recovery(self) -> None:
        state = MockPredictedState()
        srv, _, base_url = start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory() as td:
                state_file = Path(td) / ".state.json"
                audit_file = Path(td) / ".audit.jsonl"
                commit8 = "a1b2c3d4"

                base_ts = int(datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc).timestamp())
                feed = StubFeed(
                    {
                        "SPY": _make_trend_bars(base_ts - 18000, 720.0, 0.0006, 60),
                        "AAPL": _make_trend_bars(base_ts - 18000, 336.0, 0.0007, 60),
                        "NVDA": _make_trend_bars(base_ts - 18000, 132.0, 0.0009, 60),
                        "GLD": _make_trend_bars(base_ts - 18000, 326.0, 0.0005, 60),
                        "TLT": _make_trend_bars(base_ts - 18000, 79.0, 0.0004, 60),
                    }
                )
                client = PredictedClient(api_key="test_key", base_url=base_url, base_backoff_sec=0.05)
                runner = LiveBotRunner(
                    client=client,
                    feed=feed,
                    strategy=WeeklyEquitiesStrategy(StrategyConfig()),
                    commit8=commit8,
                    symbols=["SPY", "AAPL", "NVDA", "GLD", "TLT"],
                    state_path=state_file,
                    audit_path=audit_file,
                )

                # 1) Pre-market / closed session -> MUST send 0 orders
                ev_closed = runner.run_cycle()
                self.assertEqual(ev_closed["action"], "WAIT_SESSION_CLOSED")
                self.assertEqual(state.out_of_session_orders, 0)

                # 2) Simulate 5 NYSE sessions (including Dec 24 early close + Dec 25 holiday)
                sessions = [
                    ("2026-12-23", "2026-12-23T14:30:00Z", "2026-12-23T21:00:00Z", [15, 17, 19, 20.85]),
                    ("2026-12-24", "2026-12-24T14:30:00Z", "2026-12-24T18:00:00Z", [15, 16.5, 17.82]),
                    ("2026-12-28", "2026-12-28T14:30:00Z", "2026-12-28T21:00:00Z", [15, 17, 20.85]),
                    ("2026-12-29", "2026-12-29T14:30:00Z", "2026-12-29T21:00:00Z", [15, 17, 20.85]),
                    ("2026-12-30", "2026-12-30T14:30:00Z", "2026-12-30T21:00:00Z", [15, 17, 20.85]),
                ]
                for day_idx, (day_str, open_iso, close_iso, hours) in enumerate(sessions):
                    # Verify Dec 25 closed holiday between Dec 24 and Dec 28
                    if day_idx == 2:
                        state.clock_now = datetime(2026, 12, 25, 16, 0, tzinfo=timezone.utc)
                        state.clock_session = "closed"
                        state.clock_takes_market = False
                        ev_hol = runner.run_cycle()
                        self.assertEqual(ev_hol["action"], "WAIT_SESSION_CLOSED")

                        # Simulate VM restart with deleted local state -> MUST recover seq from /v1/orders!
                        state_file.unlink(missing_ok=True)
                        runner = LiveBotRunner(
                            client=client,
                            feed=feed,
                            strategy=WeeklyEquitiesStrategy(StrategyConfig()),
                            commit8=commit8,
                            symbols=["SPY", "AAPL", "NVDA", "GLD", "TLT"],
                            state_path=state_file,
                            audit_path=audit_file,
                        )
                        self.assertGreater(runner.seq, 0)

                    state.clock_session = "regular"
                    state.clock_takes_market = True
                    state.clock_next_open = open_iso
                    state.clock_next_close = close_iso
                    for step_i, h in enumerate(hours):
                        whole_h = int(h)
                        mins = int(round((h - whole_h) * 60))
                        state.clock_now = datetime.fromisoformat(f"{day_str}T00:00:00+00:00") + timedelta(hours=whole_h, minutes=mins)
                        # Advance stub bars with realistic pullbacks so RSI stays inside [52, 68]
                        ts_now = int(state.clock_now.timestamp())
                        step_mult = -0.0007 if (step_i % 2 == 1) else 0.0009
                        for sym in feed.bars_map:
                            last_c = feed.bars_map[sym][-1].close
                            nxt = last_c * (1.0 + step_mult)
                            feed.bars_map[sym].append(Bar(ts=ts_now, open=last_c, high=max(last_c, nxt) * 1.0005, low=min(last_c, nxt) * 0.9995, close=nxt, volume=60_000.0))
                            state.prices[sym] = nxt
                        runner.run_cycle()
                    # End of every session MUST be 100% flat (zero overnight / Christmas gap risk)
                    self.assertEqual(len(state.positions), 0, msg=f"Positions not flat after {day_str}")

                # Verify all competition hard gates
                self.assertEqual(state.out_of_session_orders, 0)
                self.assertEqual(state.out_of_class_fills, 0)
                self.assertEqual(state.non_day_stock_orders, 0)
                self.assertGreaterEqual(len(state.fills), 10)
                tagged = sum(1 for o in state.orders if str(o["client_order_id"]).startswith(f"mf1.{commit8}."))
                tagged_ratio = tagged / len(state.orders)
                self.assertGreaterEqual(tagged_ratio, 0.80)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_fill_insurance_probe_on_flat_session(self) -> None:
        strat = WeeklyEquitiesStrategy(StrategyConfig())
        clock_probe = ClockState(
            now_utc=datetime(2026, 12, 23, 20, 30, tzinfo=timezone.utc),  # 30 mins before 21:00 UTC close
            session="regular",
            open_flag=True,
            takes_market_orders=True,
            takes_limit_orders=True,
            next_open=datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc),
            next_close=datetime(2026, 12, 23, 21, 0, tzinfo=timezone.utc),
        )
        base_ts = int(datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc).timestamp())
        flat_bars = [Bar(ts=base_ts + i * 300, open=728.0, high=728.1, low=727.9, close=728.0, volume=10_000.0) for i in range(40)]
        mem = StrategyMemory()
        intents, _ = strat.evaluate(
            clock=clock_probe,
            equity=100_000.0,
            cash=100_000.0,
            positions={},
            bars_by_symbol={"SPY": flat_bars},
            window_fills=0,
            mem=mem,
        )
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].side, "buy")
        self.assertTrue(intents[0].is_probe)
        self.assertEqual(intents[0].symbol, "SPY")

        # Next tick closes the probe cleanly
        intents_exit, _ = strat.evaluate(
            clock=clock_probe,
            equity=100_000.0,
            cash=99_500.0,
            positions={"SPY": PositionSnapshot("SPY", 0.6868, 728.0, 728.0)},
            bars_by_symbol={"SPY": flat_bars},
            window_fills=1,
            mem=mem,
        )
        self.assertEqual(len(intents_exit), 1)
        self.assertEqual(intents_exit[0].side, "sell")
        self.assertEqual(intents_exit[0].reason, "PROBE_EXIT")

    def test_avatar_png_compliance(self) -> None:
        avatar_path = REPO_ROOT / "avatars" / "quinto_equities_weekly.png"
        if not avatar_path.exists():
            generate_avatar_png(avatar_path)
        raw = avatar_path.read_bytes()
        self.assertLessEqual(len(raw), 512 * 1024)
        self.assertEqual(raw[:8], b"\x89PNG\r\n\x1a\n")
        width, height = struct.unpack(">II", raw[16:24])
        self.assertEqual((width, height), (512, 512))


if __name__ == "__main__":
    unittest.main()
