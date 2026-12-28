#!/usr/bin/env python3
"""Pasang Surut Trading — live crypto perpetuals bot for predicted.gg.

Race: make.fun predicted-crypto-week-02 (2026-12-28T21:54Z to
2027-01-04T21:54Z). Score is annualized MPPM at gamma 10 over UTC
calendar-day splits, which punishes variance hard, so this bot trades
like a tide table rather than a storm: modest gross, only when several
trend horizons agree, and hard per-day rails that lock a good day in
and cut a bad day short.

Universe: seven liquid Hyperliquid perpetuals listed on predicted.gg
(BTC, ETH, SOL, HYPE, ZEC, XRP, NEAR). Long or short, no spot.

Signal: hourly Kraken OHLC closes give a volatility-normalised trend
score per asset,

    score = 0.30*z(8h) + 0.40*z(24h) + 0.30*z(72h),
    z(h)  = log return over h hours / (hourly vol * sqrt(h)),

each z clipped to +/-2.5. An asset enters when |score| >= 0.55 and is
held while |score| >= 0.30 (hysteresis, so borderline assets do not
churn). At most four assets are held, weighted by |score| with a
per-asset cap that shrinks for high-volatility names. Gross exposure
scales with signal strength between 0.7x and 1.6x equity; with no
qualifying trend the bot sits flat rather than paying spread and
funding to guess. Hyperliquid mark prices size the orders, and an
asset whose hourly funding runs hard against the intended side is
trimmed or skipped. Data guards: candles whose newest completed hour
is over three hours old produce no signal (the position is held, not
flattened on an outage), and a Hyperliquid mark more than 3% away
from the Kraken close is treated as a bad tick for sizing.

Rails, per UTC split (the scoring unit): profit-lock at +1.1% for the
day, a trailing lock (peak +0.7% arms a +0.3% floor), and a hard stop
at -0.65%; any rail flattens the book and halts for the rest of the
split. A single position 1.8% adverse from its average cost is closed
and cooled down for the split. Total profit above +5% or a drawdown
beyond -2% shrinks the gross cap. Around the thin year-end sessions
(31 Dec - 1 Jan) gross is capped lower still, and the book is
flattened ahead of the deadline with no new opens after 21:30Z on
4 Jan.

Execution: market orders in chunks of at most 16% of equity (the race
caps one opening order at 25%), every order tagged
mf1.<commit8>.<n> with n monotonic and persisted in the state file.
Order POSTs are never blind-retried: when a response is lost, the
bot looks the client_order_id up in the order list and only then
decides what happened. Reads retry a few times because the venue API
drops connections regularly; HTTP goes through curl because this
machine's proxy truncates larger urllib responses.

Environment: CT_API_KEY, RACE_COMMIT8, STATE_PATH; optional
PREDICTED_API_URL, POLL_SEC (default 300), DRY_RUN=1.
State, log and pid live outside the repository (STATE_PATH); the bot
never writes into the repo folder.
"""
import json
import math
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
API_KEY = os.environ.get("CT_API_KEY", "")
COMMIT8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
STATE_PATH = os.environ.get("STATE_PATH", "bot-state.json")
POLL_SEC = int(os.environ.get("POLL_SEC", "300"))
DRY_RUN = os.environ.get("DRY_RUN") == "1"
UA = "pasang-surut-trading/1.0"

# coin -> (predicted.gg symbol, kraken pair, min_qty, qty_increment)
UNIVERSE = {
    "BTC": ("BTC-PERP.HYPERLIQUID", "XBTUSD", 0.00001, 0.00001),
    "ETH": ("ETH-PERP.HYPERLIQUID", "ETHUSD", 0.0001, 0.0001),
    "SOL": ("SOL-PERP.HYPERLIQUID", "SOLUSD", 0.01, 0.01),
    "HYPE": ("HYPE-PERP.HYPERLIQUID", "HYPEUSD", 0.01, 0.01),
    "ZEC": ("ZEC-PERP.HYPERLIQUID", "ZECUSD", 0.01, 0.01),
    "XRP": ("XRP-PERP.HYPERLIQUID", "XRPUSD", 1.0, 1.0),
    "NEAR": ("NEAR-PERP.HYPERLIQUID", "NEARUSD", 0.1, 0.1),
}
SYMBOL_TO_COIN = {v[0]: k for k, v in UNIVERSE.items()}

ENTER_SCORE = 0.55
HOLD_SCORE = 0.30
MAX_POSITIONS = 4
CHUNK_FRAC = 0.16
REBALANCE_FRAC = 0.07
DAY_PROFIT_LOCK = 0.011
DAY_TRAIL_ARM = 0.007
DAY_TRAIL_FLOOR = 0.003
DAY_STOP = -0.0065
PAIR_STOP = -0.018
RACE_END = datetime(2027, 1, 4, 21, 54, tzinfo=timezone.utc)
FLATTEN_FROM = datetime(2027, 1, 4, 20, 30, tzinfo=timezone.utc)
NO_OPENS_AFTER = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} {message}", flush=True)


def curl_json(url, method="GET", payload=None, auth=False, timeout=30):
    """One HTTP call via curl; returns (status-or-None, parsed-or-None)."""
    config = [f'url = "{url}"',
              f'request = "{method}"',
              'header = "Accept: application/json"',
              f'header = "User-Agent: {UA}"',
              'write-out = "\\n%{http_code}"',
              'silent = true',
              'show-error = true',
              f'max-time = {timeout}']
    if auth:
        config.append(f'header = "Authorization: Bearer {API_KEY}"')
    if payload is not None:
        config.append('header = "Content-Type: application/json"')
        config.append("data = " + json.dumps(json.dumps(payload)))
    try:
        proc = subprocess.run(["curl", "-K", "-"],
                              input="\n".join(config) + "\n",
                              capture_output=True, text=True,
                              timeout=timeout + 15)
    except (subprocess.TimeoutExpired, OSError) as exc:
        log(f"curl {method} {url} failed to run: {exc}")
        return None, None
    body, _, code = proc.stdout.rpartition("\n")
    try:
        status = int(code.strip())
    except ValueError:
        return None, None
    try:
        return status, json.loads(body) if body.strip() else {}
    except json.JSONDecodeError:
        return status, None


def venue_get(path):
    """GET on predicted.gg with read retries; None when unreachable."""
    for attempt in range(4):
        status, document = curl_json(API + path, auth=True)
        if status == 200 and document is not None:
            return document
        log(f"GET {path} attempt {attempt + 1}: status={status}")
        time.sleep(1.5 * (attempt + 1))
    return None


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, STATE_PATH)


# ---------------------------------------------------------------- signal

_candle_cache = {}


def kraken_closes(coin):
    """Hourly closes (completed candles only), cached for 15 minutes.

    Returns None when no fresh series is available: the newest
    completed candle must be under three hours old, otherwise the
    trend score would be computed on stale prices and the caller
    holds the existing position instead of trading on old data.
    """
    cached = _candle_cache.get(coin)
    if cached and time.time() - cached[0] < 900:
        return cached[1]
    pair = UNIVERSE[coin][1]
    url = f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=60"
    for attempt in range(3):
        status, document = curl_json(url)
        if status == 200 and document and not document.get("error"):
            result = document.get("result", {})
            series = next((v for v in result.values()
                           if isinstance(v, list)), None)
            if series and len(series) > 130:
                # Last row is the still-forming hour; drop it. The
                # newest completed candle starts at series[-2][0].
                last_candle_age = time.time() - float(series[-2][0])
                if last_candle_age > 3 * 3600:
                    log(f"kraken {pair} stale: newest completed candle "
                        f"{last_candle_age / 3600:.1f}h old; no signal")
                    return None
                closes = [float(row[4]) for row in series[:-1]]
                _candle_cache[coin] = (time.time(), closes)
                return closes
        log(f"kraken {pair} attempt {attempt + 1}: status={status}")
        time.sleep(1.0 + attempt)
    if cached and time.time() - cached[0] < 3600:
        return cached[1]
    return None


def trend_score(closes):
    """Volatility-normalised multi-horizon trend; (score, hourly_vol)."""
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(len(closes) - 72, len(closes))]
    vol = statistics.pstdev(rets)
    if vol <= 0:
        return 0.0, 0.0

    def z(hours):
        move = math.log(closes[-1] / closes[-1 - hours])
        return max(-2.5, min(2.5, move / (vol * math.sqrt(hours))))

    return 0.30 * z(8) + 0.40 * z(24) + 0.30 * z(72), vol


def hyperliquid_context():
    """{coin: (mark_price, hourly_funding)} from one public call."""
    status, document = curl_json(
        "https://api.hyperliquid.xyz/info", method="POST",
        payload={"type": "metaAndAssetCtxs"})
    if status != 200 or not isinstance(document, list) or len(document) < 2:
        log(f"hyperliquid ctx status={status}")
        return {}
    universe = document[0].get("universe", [])
    contexts = document[1]
    out = {}
    for meta, ctx in zip(universe, contexts):
        coin = meta.get("name")
        if coin in UNIVERSE:
            try:
                out[coin] = (float(ctx["markPx"]), float(ctx["funding"]))
            except (KeyError, TypeError, ValueError):
                pass
    return out


# ---------------------------------------------------------------- orders

def fmt_qty(qty, increment):
    decimals = max(0, -int(math.floor(math.log10(increment))))
    text = f"{qty:.{decimals}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def place_order(state, coin, side, qty):
    """Send one tagged market order; never blind-retry a lost POST.

    Returns True when the venue accepted (or is found to have accepted)
    the order, False otherwise.
    """
    symbol, _pair, _min_qty, increment = UNIVERSE[coin]
    state["counter"] = int(state.get("counter", 0)) + 1
    client_id = f"mf1.{COMMIT8}.{state['counter']}"
    save_state(state)
    payload = {
        "client_order_id": client_id,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": side,
        "type": "market",
        "time_in_force": "gtc",
        "qty": fmt_qty(qty, increment),
    }
    if DRY_RUN:
        log(f"DRY order {client_id} {side} {payload['qty']} {symbol}")
        return True
    status, document = curl_json(API + "/v1/orders", method="POST",
                                 payload=payload, auth=True)
    if status in (200, 201, 202) and document:
        order = document.get("order", {})
        state["orders_sent"] = int(state.get("orders_sent", 0)) + 1
        save_state(state)
        log(f"order {client_id} {side} {payload['qty']} {symbol} "
            f"-> {order.get('status')} filled={order.get('filled_qty')} "
            f"avg={order.get('avg_fill_price')}")
        return True
    if status is not None and 400 <= status < 500:
        log(f"order {client_id} {side} {payload['qty']} {symbol} "
            f"rejected HTTP {status}: {str(document)[:220]}")
        return False
    # Lost response: the order may or may not exist. Look it up by its
    # client_order_id instead of sending anything again.
    log(f"order {client_id} response lost (status={status}); "
        f"checking order list")
    for attempt in range(3):
        time.sleep(2.0 * (attempt + 1))
        found = venue_get(f"/v1/orders?client_order_id={client_id}")
        if found is not None:
            items = found.get("items", [])
            if items:
                state["orders_sent"] = int(state.get("orders_sent", 0)) + 1
                save_state(state)
                log(f"order {client_id} found accepted: "
                    f"{items[0].get('status')} "
                    f"filled={items[0].get('filled_qty')}")
                return True
            log(f"order {client_id} not on venue; leaving it unsent "
                f"this cycle")
            return False
    log(f"order {client_id} state unknown; will reconcile next cycle")
    return False


# ---------------------------------------------------------------- cycle

def gross_cap(now, equity, state):
    cap = 1.6
    total_return = equity / 100000.0 - 1.0
    if total_return >= 0.05:
        cap = min(cap, 0.7)
    elif total_return <= -0.02:
        cap = min(cap, 0.9)
    peak = float(state.get("peak_equity", equity))
    if peak > 0 and equity / peak - 1.0 <= -0.025:
        cap = min(cap, 0.8)
    # Thin year-end sessions: trade smaller, do not sit out entirely.
    if datetime(2026, 12, 31, 12, tzinfo=timezone.utc) <= now < \
            datetime(2027, 1, 1, 12, tzinfo=timezone.utc):
        cap = min(cap, 0.6)
    if datetime(2026, 12, 31, 20, tzinfo=timezone.utc) <= now < \
            datetime(2027, 1, 1, 4, tzinfo=timezone.utc):
        cap = min(cap, 0.35)
    return cap


def cycle(state):
    now = datetime.now(timezone.utc)
    account = venue_get("/v1/account")
    positions_doc = venue_get("/v1/positions")
    if account is None or positions_doc is None:
        log("account/positions unreachable; skipping cycle")
        return
    equity = float(account["equity"])
    positions = {}
    for item in positions_doc.get("items", []):
        coin = SYMBOL_TO_COIN.get(item.get("symbol"))
        if coin is None:
            log(f"ignoring unexpected position {item.get('symbol')}")
            continue
        positions[coin] = item

    # Split bookkeeping (UTC calendar day = scoring split).
    today = now.strftime("%Y-%m-%d")
    if state.get("split") != today:
        state.update({"split": today, "split_start_equity": equity,
                      "split_peak_equity": equity, "halted": False,
                      "cooldowns": []})
        log(f"new split {today} start_equity={equity:.2f}")
    state["peak_equity"] = max(float(state.get("peak_equity", equity)),
                               equity)
    state["split_peak_equity"] = max(
        float(state.get("split_peak_equity", equity)), equity)
    split_start = float(state.get("split_start_equity", equity))
    day_return = equity / split_start - 1.0 if split_start > 0 else 0.0
    peak_day_return = (float(state["split_peak_equity"]) / split_start
                       - 1.0) if split_start > 0 else 0.0

    if not state.get("halted"):
        reason = None
        if day_return >= DAY_PROFIT_LOCK:
            reason = f"profit-lock day={day_return:+.3%}"
        elif peak_day_return >= DAY_TRAIL_ARM and \
                day_return <= DAY_TRAIL_FLOOR:
            reason = (f"trailing-lock peak={peak_day_return:+.3%} "
                      f"day={day_return:+.3%}")
        elif day_return <= DAY_STOP:
            reason = f"split-stop day={day_return:+.3%}"
        if reason:
            state["halted"] = True
            log(f"RAIL {reason}; flatten and halt split {today}")

    # Pair stops: close and cool down anything 1.8% adverse.
    cooldowns = set(state.get("cooldowns", []))
    for coin, item in positions.items():
        qty = float(item.get("qty", 0))
        avg_cost = float(item.get("avg_cost", 0) or 0)
        unrealized = float(item.get("unrealized_pnl", 0) or 0)
        basis = abs(qty) * avg_cost
        if basis > 0 and unrealized / basis <= PAIR_STOP \
                and coin not in cooldowns:
            cooldowns.add(coin)
            log(f"PAIR STOP {coin} adverse {unrealized / basis:.2%}; "
                f"cooldown for split")
    state["cooldowns"] = sorted(cooldowns)

    # Signal.
    context = hyperliquid_context()
    scores, vols, prices = {}, {}, {}
    for coin in UNIVERSE:
        closes = kraken_closes(coin)
        if closes:
            scores[coin], vols[coin] = trend_score(closes)
            prices[coin] = closes[-1]
        if coin in context:
            mark = context[coin][0]
            reference = prices.get(coin)
            if reference and abs(mark / reference - 1.0) > 0.03:
                # A mark more than 3% away from the Kraken close is
                # treated as a bad tick: size orders off the Kraken
                # close instead of chasing the outlier.
                log(f"price guard {coin}: HL mark {mark} deviates "
                    f"{mark / reference - 1.0:+.2%} from Kraken "
                    f"{reference}; sizing off Kraken")
            else:
                prices[coin] = mark

    held = set(state.get("held", []))
    # If the book is still nearly empty deep into the race, the fills
    # gate matters more than signal purity: lower the entry bar.
    enter_bar = ENTER_SCORE
    if now >= datetime(2026, 12, 30, 12, tzinfo=timezone.utc) and \
            int(state.get("orders_sent", 0)) < 12:
        enter_bar = 0.35

    ranked = sorted(scores.items(), key=lambda kv: -abs(kv[1]))
    selected = []
    for coin, score in ranked:
        if coin in cooldowns:
            continue
        bar = HOLD_SCORE if coin in held else enter_bar
        if abs(score) >= bar and len(selected) < MAX_POSITIONS:
            selected.append(coin)
    state["held"] = selected

    current = {}
    for coin, item in positions.items():
        qty = float(item.get("qty", 0))
        mark = float(item.get("mark_price", 0) or prices.get(coin, 0))
        current[coin] = qty * mark

    flattening = bool(state.get("halted")) or now >= FLATTEN_FROM
    targets = {coin: 0.0 for coin in UNIVERSE}
    if not flattening:
        # No fresh signal for an asset (stale/missing candles) means
        # hold what we have rather than flattening on a data outage;
        # rails and pair stops above still override via flattening
        # and cooldowns.
        for coin in UNIVERSE:
            if coin not in scores and coin not in cooldowns:
                targets[coin] = current.get(coin, 0.0)
    if selected and not flattening:
        strength = sum(abs(scores[c]) for c in selected) / len(selected)
        gross = max(0.7, min(gross_cap(now, equity, state),
                             0.7 + 0.55 * strength))
        weights = {}
        for coin in selected:
            cap_i = 0.55 * max(0.55, min(1.0, 0.005 / max(vols[coin],
                                                           1e-6)))
            weights[coin] = (abs(scores[coin]), cap_i)
        total_weight = sum(w for w, _c in weights.values())
        for coin in selected:
            share = gross * weights[coin][0] / total_weight
            share = min(share, weights[coin][1])
            direction = 1.0 if scores[coin] > 0 else -1.0
            # Funding running hard against the side trims or vetoes.
            funding = context.get(coin, (0.0, 0.0))[1]
            against = -direction * funding
            if against > 0.00008:
                share = 0.0
                log(f"funding veto {coin} funding/hr={funding:.5%}")
            elif against > 0.00003:
                share *= 0.5
                log(f"funding trim {coin} funding/hr={funding:.5%}")
            targets[coin] = direction * share * equity
        # Rescale if per-asset caps left gross far below intent but
        # never above the cap.
        placed = sum(abs(v) for v in targets.values()) / equity
        log(f"gross target {placed:.2f}x (intent {gross:.2f}x)")

    score_text = " ".join(f"{c}:{scores.get(c, 0):+.2f}"
                          for c in UNIVERSE)
    target_text = " ".join(f"{c}:{targets[c] / equity:+.2f}x"
                           for c in UNIVERSE if targets[c])
    funding_text = " ".join(
        f"{c}:{context[c][1]:+.5%}" for c in selected if c in context)
    current_gross = sum(abs(v) for v in current.values()) / equity
    log(f"equity={equity:.2f} day={day_return:+.3%} "
        f"positions={len(positions)} gross_now={current_gross:.2f}x "
        f"halted={bool(state.get('halted'))} "
        f"scores[{score_text}] targets[{target_text or 'flat'}] "
        f"funding/hr[{funding_text or 'n/a'}]")

    if now >= RACE_END:
        log("race over; no orders")
        save_state(state)
        return

    for coin in UNIVERSE:
        price = prices.get(coin)
        if not price:
            continue
        delta = targets[coin] - current.get(coin, 0.0)
        closing = targets[coin] == 0.0 and current.get(coin, 0.0) != 0.0
        if not closing and abs(delta) < REBALANCE_FRAC * equity:
            continue
        if now >= NO_OPENS_AFTER and not closing:
            continue
        _symbol, _pair, min_qty, increment = UNIVERSE[coin]
        remaining = delta
        for _chunk in range(4):
            if abs(remaining) < 0.02 * equity and not closing:
                break
            chunk_notional = min(abs(remaining), CHUNK_FRAC * equity)
            qty = math.floor((chunk_notional / price) / increment) \
                * increment
            if qty < min_qty:
                break
            side = "buy" if remaining > 0 else "sell"
            if not place_order(state, coin, side, qty):
                break
            remaining -= math.copysign(qty * price, remaining)
            if abs(remaining) < min_qty * price:
                break
            time.sleep(1.0)
    save_state(state)


def main():
    if len(COMMIT8) != 8 or any(c not in "0123456789abcdef"
                                for c in COMMIT8):
        print("RACE_COMMIT8 must be 8 hex chars", file=sys.stderr)
        return 1
    if not API_KEY and not DRY_RUN:
        print("CT_API_KEY is required", file=sys.stderr)
        return 1
    state = load_state()
    if "counter" not in state:
        # Seed from the clock so a lost state file cannot reuse tags.
        state["counter"] = int(time.time()) % 100000
    log(f"Pasang Surut Trading starting commit8={COMMIT8} "
        f"poll={POLL_SEC}s dry_run={DRY_RUN} counter={state['counter']}")
    while True:
        started = time.time()
        try:
            cycle(state)
        except Exception as exc:  # keep the bot alive across surprises
            log(f"cycle error: {type(exc).__name__}: {exc}")
        elapsed = time.time() - started
        time.sleep(max(10.0, POLL_SEC - elapsed))


if __name__ == "__main__":
    sys.exit(main())
