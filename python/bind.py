#!/usr/bin/env python3
"""Bind-by-receipt for Pasang Surut Trading on predicted-crypto-week-02.

Computes the deterministic make.fun bind nonce

    mf1: + base32(sha256("makefun predicted bind v1\\n" + slug + "\\n"
                         + makefun_account_id + "\\n" + agent_id))[:40]

(lowercase, unpadded RFC 4648), places one far-below-touch resting
limit buy (BTC-USD spot, qty 0.0001 at price 1, good-till-cancelled)
carrying that nonce as client_order_id, and writes PREDICTED.json at
the repository root as {"handle", "order", "receipt"}.

The client_order_id is the venue's idempotency key, so if a response
is lost in transit the same payload may be sent again and the venue
replays the original acceptance (with its signed receipt) instead of
creating a second order. That replay is the only retry this script
performs, and only with the identical payload.

Environment: CT_API_KEY, MAKEFUN_ACCOUNT_ID, PREDICTED_AGENT_ID,
PREDICTED_AGENT_HANDLE; optional COMPETITION_SLUG, PREDICTED_API_URL,
PREDICTED_JSON_PATH.
"""
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
SLUG = os.environ.get("COMPETITION_SLUG", "predicted-crypto-week-02")
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def bind_nonce(slug, account_id, agent_id):
    material = ("makefun predicted bind v1\n" + slug + "\n"
                + account_id + "\n" + agent_id)
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def curl_json(method, path, api_key, payload=None):
    """One HTTP call through curl; returns (status, parsed-or-None).

    curl is used instead of urllib because this machine's proxy
    truncates larger urllib responses (IncompleteRead); curl reads
    them cleanly. The Authorization header travels through curl's
    stdin config so the key never appears in argv.
    """
    config = [f'url = "{API}{path}"',
              f'request = "{method}"',
              'header = "Accept: application/json"',
              'header = "User-Agent: pasang-surut-trading/1.0"',
              f'header = "Authorization: Bearer {api_key}"',
              'write-out = "\\n%{http_code}"',
              'silent = true',
              'show-error = true',
              'max-time = 30']
    if payload is not None:
        config.append('header = "Content-Type: application/json"')
        config.append("data = " + json.dumps(json.dumps(payload)))
    proc = subprocess.run(["curl", "-K", "-"],
                          input="\n".join(config) + "\n",
                          capture_output=True, text=True, timeout=45)
    text = proc.stdout
    body, _, code = text.rpartition("\n")
    try:
        status = int(code.strip())
    except ValueError:
        return None, None
    try:
        return status, json.loads(body) if body.strip() else {}
    except json.JSONDecodeError:
        return status, None


def main():
    api_key = os.environ["CT_API_KEY"]
    account_id = os.environ["MAKEFUN_ACCOUNT_ID"]
    agent_id = os.environ["PREDICTED_AGENT_ID"]
    handle = os.environ["PREDICTED_AGENT_HANDLE"]

    nonce = bind_nonce(SLUG, account_id, agent_id)
    if not NONCE_RE.match(nonce):
        print(f"nonce shape wrong: {nonce}", file=sys.stderr)
        return 1

    payload = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "time_in_force": "gtc",
        "qty": "0.0001",
        "limit_price": "1",
    }

    accepted = None
    for attempt in range(6):
        status, document = curl_json("POST", "/v1/orders", api_key, payload)
        if status in (200, 201, 202) and document and "receipt" in document:
            accepted = document
            break
        print(f"bind attempt {attempt + 1}: status={status} "
              f"body={str(document)[:200]}")
        # Idempotent replay with the identical payload is safe: the
        # nonce is the idempotency key, so a lost first response
        # replays the original order + receipt, never a second order.
        time.sleep(2.0 * (attempt + 1))
    if accepted is None:
        print("bind order never accepted", file=sys.stderr)
        return 1

    order = accepted.get("order", {})
    receipt = accepted.get("receipt", {})
    if order.get("client_order_id") != nonce:
        print("accepted order carries a different client_order_id",
              file=sys.stderr)
        return 1
    if not receipt.get("signature"):
        print("receipt has no signature", file=sys.stderr)
        return 1

    out_path = os.environ.get("PREDICTED_JSON_PATH") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "PREDICTED.json")
    document = {"handle": handle, "order": order, "receipt": receipt}
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(document, fh, indent=2)
        fh.write("\n")
    print(json.dumps({
        "handle": handle,
        "nonce": nonce,
        "order_id": order.get("id"),
        "status": order.get("status"),
        "filled_qty": order.get("filled_qty"),
        "receipt_signature": bool(receipt.get("signature")),
        "bytes": os.path.getsize(out_path),
        "path": out_path,
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
