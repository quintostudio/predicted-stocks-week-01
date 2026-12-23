"""Sandbox entrypoint for predicted-stocks-week-01 (program/v1, Python 3.13, stdlib only).

Runs offline with env_secrets=false. Strictly validates PREDICTED.json at the
repository root (/bot/PREDICTED.json) and copies its exact bytes to
/output/PREDICTED.json so two sandbox runs produce byte-identical outputs.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

MAX_BIND_BYTES = 16_384
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def validate_bind_bytes(raw: bytes) -> None:
    if not raw or len(raw) > MAX_BIND_BYTES:
        raise ValueError(f"PREDICTED.json byte size out of range (1..{MAX_BIND_BYTES}): {len(raw)}")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"PREDICTED.json is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("PREDICTED.json top-level value must be a JSON object")

    order = doc.get("order")
    receipt = doc.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise ValueError("PREDICTED.json must include 'order' and 'receipt' objects")

    nonce = order.get("client_order_id")
    if not isinstance(nonce, str) or not NONCE_RE.match(nonce):
        raise ValueError("PREDICTED.json order.client_order_id must match ^mf1:[a-z2-7]{40}$")

    sig = receipt.get("signature")
    if not isinstance(sig, str) or not sig.strip():
        raise ValueError("PREDICTED.json receipt.signature must be a non-empty string")

    handle = doc.get("handle")
    agent_id = receipt.get("agent_id")
    has_handle = isinstance(handle, str) and bool(handle.strip())
    has_agent_id = isinstance(agent_id, str) and bool(agent_id.strip())
    if not (has_handle or has_agent_id):
        raise ValueError("PREDICTED.json must contain a non-empty 'handle' or 'receipt.agent_id'")


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"

    try:
        raw = src.read_bytes()
        validate_bind_bytes(raw)
        output_dir.mkdir(parents=True, exist_ok=True)
        tmp = output_dir / ".PREDICTED.json.tmp"
        tmp.write_bytes(raw)
        os.replace(tmp, dst)
    except Exception as exc:
        print(f"Sandbox bind copy failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
