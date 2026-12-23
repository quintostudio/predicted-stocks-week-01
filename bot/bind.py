"""Bind-by-receipt & profile pre-flight helper for predicted-stocks-week-01.

Supports:
  1. Setting a custom logical display name & bio (PATCH /v1/agents/<handle>).
  2. Uploading a custom PNG/JPEG/WebP avatar (PUT /v1/agents/<handle>/avatar).
  3. Verifying Genesis Lock (created_at >= 2026-12-23T02:00:00Z, pre_window_fills == 0,
     avatar_url present, status != gone).
  4. Placing the 24/7 resting far-below-touch BTC-USD ($1 limit, qty 0.0001) bind order
     and writing PREDICTED.json at the repository root.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import sys

from .config import COMPETITION_SLUG, DEFAULT_API_URL, GENESIS_AFTER_UTC
from .predicted_api import PredictedClient, parse_iso_utc


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Compute the exact 44-char bind nonce matching ^mf1:[a-z2-7]{40}$."""
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def detect_image_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    raise ValueError(f"Unsupported avatar format {ext} (use PNG, JPEG, or WebP; SVG is rejected)")


def _env_or_arg(arg_val: str | None, *env_names: str, default: str | None = None) -> str:
    if arg_val and arg_val.strip():
        return arg_val.strip()
    for name in env_names:
        v = os.environ.get(name, "").strip()
        if v:
            return v
    if default is not None:
        return default
    raise RuntimeError(f"Missing required argument or environment variable: {' / '.join(env_names)}")


def check_profile_gates(client: PredictedClient, handle: str) -> dict[str, object]:
    profile = client.get_agent_profile(handle)
    created_raw = profile.get("created_at")
    created_dt = parse_iso_utc(created_raw)
    genesis_dt = parse_iso_utc(GENESIS_AFTER_UTC)
    avatar_url = str(profile.get("avatar_url") or "").strip()
    name = str(profile.get("name") or "").strip()
    status = str(profile.get("status") or "active").strip()
    fills = client.list_fills(limit=200, max_pages=2)

    genesis_ok = bool(created_dt and genesis_dt and created_dt >= genesis_dt)
    report = {
        "handle": handle,
        "agent_id": profile.get("id") or profile.get("agent_id"),
        "name": name,
        "status": status,
        "created_at": created_raw,
        "genesis_ok": genesis_ok,
        "avatar_url_present": bool(avatar_url),
        "avatar_url": avatar_url,
        "existing_fills": len(fills),
        "ready_for_bind": genesis_ok and bool(avatar_url) and bool(name) and status != "gone" and len(fills) == 0,
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Profile pre-flight & bind-by-receipt for predicted-stocks-week-01")
    parser.add_argument("--slug", default=os.environ.get("COMPETITION_SLUG", COMPETITION_SLUG))
    parser.add_argument("--api-url", default=None)
    parser.add_argument("--handle", default=None)
    parser.add_argument("--agent-id", default=None)
    parser.add_argument("--account-id", default=None)
    parser.add_argument("--set-name", default=None, help="Set custom logical agent display name (<=40 chars)")
    parser.add_argument("--set-bio", default=None, help="Optional agent bio (<=280 chars)")
    parser.add_argument("--upload-avatar", default=None, help="Path to PNG/JPEG/WebP avatar (<=512 KiB)")
    parser.add_argument("--check-profile", action="store_true", help="Verify Genesis Lock, avatar_url, and zero fills")
    parser.add_argument("--out", default=None, help="Output PREDICTED.json path (places bind order when set)")
    args = parser.parse_args(argv)

    api_url = _env_or_arg(args.api_url, "PREDICTED_API_URL", "CT_API_URL", default=DEFAULT_API_URL)
    api_key = _env_or_arg(None, "CT_API_KEY")
    handle = _env_or_arg(args.handle, "PREDICTED_AGENT_HANDLE").lstrip("@")
    client = PredictedClient(api_key=api_key, base_url=api_url)

    if args.set_name or args.set_bio:
        updated = client.update_agent_profile(handle, name=args.set_name, bio=args.set_bio)
        print(f"Updated agent profile @{handle}: name={updated.get('name')!r}")

    if args.upload_avatar:
        avatar_path = Path(args.upload_avatar).resolve()
        mime = detect_image_mime(avatar_path)
        raw = avatar_path.read_bytes()
        updated = client.upload_agent_avatar(handle, raw, content_type=mime)
        print(f"Uploaded avatar ({len(raw)} bytes, {mime}) -> avatar_url={updated.get('avatar_url')!r}")

    if args.check_profile:
        report = check_profile_gates(client, handle)
        print(json.dumps(report, indent=2))
        if not report["ready_for_bind"]:
            print("WARNING: Agent profile failed one or more Genesis Lock / avatar / pre-fill gates.", file=sys.stderr)
            if not args.out:
                return 2

    if args.out:
        account_id = _env_or_arg(args.account_id, "MAKEFUN_ACCOUNT_ID")
        agent_id = _env_or_arg(args.agent_id, "PREDICTED_AGENT_ID")
        nonce = compute_bind_nonce(args.slug, account_id, agent_id)
        accepted = client.place_bind_order(
            nonce=nonce,
            symbol=os.environ.get("BIND_SYMBOL", "BTC-USD").strip() or "BTC-USD",
            asset_class=os.environ.get("BIND_ASSET_CLASS", "crypto").strip() or "crypto",
            qty=os.environ.get("BIND_QTY", "0.0001").strip() or "0.0001",
            limit_price=os.environ.get("BIND_LIMIT_PRICE", "1").strip() or "1",
            time_in_force=os.environ.get("BIND_TIME_IN_FORCE", "gtc").strip() or "gtc",
        )
        order = accepted.get("order")
        receipt = accepted.get("receipt")
        if not isinstance(order, dict) or not isinstance(receipt, dict):
            raise RuntimeError("Unexpected POST /v1/orders response: missing order/receipt")
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"handle": handle, "order": order, "receipt": receipt}
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote PREDICTED.json for @{handle} (nonce={nonce}, order_id={receipt.get('order_id')}) -> {out_path}")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"bind.py error: {exc}", file=sys.stderr)
        raise SystemExit(1)
