#!/usr/bin/env python3
"""Quiet Tape Equities — live paper-trading runner for predicted.gg.

Strategy (one regular NYSE session, MPPM gamma=10 aware):
  * Observe the open; classify direction from SPY/QQQ vs previous close,
    vs the opening print, and short-horizon slope (external Yahoo quotes;
    predicted.gg serves no market data).
  * Up day: long SPY + QQQ. Down day: long inverse ETFs PSQ + DOG + RWM
    (long-only mechanics, no short-sale failure modes). Flat tape: small
    long SPY/QQQ tranches so the fill/activity gates still clear.
  * Enter in escalating tranches (max ~60% of equity), only while the
    trend agrees; take profit ~+0.40%, stop ~-0.28% per basket.
  * Equity guards from the venue account itself: lock profit to cash at
    +0.35% equity; cut and reassess (smaller) after a -0.30% excursion.
  * Flatten everything by 15:50 ET. Guarantee >=10 stock fills with small
    tagged round trips late in the session if somehow short.
  * Every race order is tagged client_order_id=mf1.<commit8>.<n> with a
    counter persisted to disk BEFORE sending; the venue treats the id as
    an idempotency key, so restarts/retries can never double-order.

Runs as a detached loop (no cron/systemd): state on disk, idempotent
ticks, safe to kill and restart at any point.
Env: CT_API_KEY (required), COMMIT8 (required), STATE_PATH, LOG_PATH,
     PREDICTED_API_URL (default https://api.predicted.gg), DRY_RUN=1.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
API_KEY = os.environ.get("CT_API_KEY", "")
COMMIT8 = os.environ.get("COMMIT8", "")
STATE_PATH = os.environ.get("STATE_PATH", os.path.join(os.path.dirname(__file__), "state.json"))
LOG_PATH = os.environ.get("LOG_PATH", os.path.join(os.path.dirname(__file__), "runner.log"))
DRY = os.environ.get("DRY_RUN") == "1"
UA = "QuietTapeEquities/1.0 (predicted.gg paper trading bot)"

UP_BASKET = [("SPY", 0.55), ("QQQ", 0.45)]
DOWN_BASKET = [("PSQ", 0.45), ("DOG", 0.30), ("RWM", 0.25)]
TRANCHES_USD = [8000, 10000, 12000, 14000, 16000]  # max $60k of $100k
TP_PCT = 0.0040
SL_PCT = -0.0028
PROFIT_LOCK_EQUITY = 100350.0
CUT_EQUITY = 99700.0
FLATTEN_ET = (15, 50)
LAST_ENTRY_ET = (14, 45)


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()} {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_state() -> dict:
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"n": 0, "direction": None, "tranches_done": 0, "phase": "observe",
                "open_px": {}, "history": [], "fills_seen": 0, "done": False,
                "attempt": 1, "last_tranche_ts": 0, "decided_at": None}


def save_state(st: dict) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_PATH)


def api(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """Venue call via curl (urllib POSTs get dropped by the edge proxy)."""
    cmd = ["curl", "-sS", "-m", "45", "-A", UA, "-X", method,
           "-H", f"Authorization: Bearer {API_KEY}",
           "-H", "Content-Type: application/json",
           "-w", "\n%{http_code}", BASE + path]
    if body is not None:
        cmd += ["-d", json.dumps(body)]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    text = out.stdout.strip()
    if "\n" in text:
        payload, _, code = text.rpartition("\n")
    else:
        payload, code = text, "0"
    try:
        return int(code), json.loads(payload) if payload else {}
    except ValueError:
        return int(code or 0), {"raw": payload[:400]}


def quote(sym: str) -> dict | None:
    """Yahoo chart quote: price, prev close, 1m closes for slope/VWAP-ish EMA."""
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(sym) + "?interval=1m&range=1d&includePrePost=false")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            data = json.load(r)
        res = data["chart"]["result"][0]
        meta = res["meta"]
        closes = [c for c in res["indicators"]["quote"][0].get("close", []) if c]
        return {"price": float(meta["regularMarketPrice"]),
                "prev": float(meta.get("chartPreviousClose") or meta["regularMarketPrice"]),
                "closes": closes}
    except Exception as exc:  # noqa: BLE001 - quote failure = skip tick
        log(f"quote {sym} failed: {exc}")
        return None


def place_order(st: dict, symbol: str, side: str, qty: float, why: str) -> dict | None:
    st["n"] += 1
    cid = f"mf1.{COMMIT8}.{st['n']}"
    save_state(st)  # counter persisted BEFORE send: restart-safe, idempotent
    body = {"client_order_id": cid, "symbol": symbol, "asset_class": "stock",
            "side": side, "type": "market", "qty": f"{qty:.6f}".rstrip("0").rstrip("."),
            "time_in_force": "day"}
    if DRY:
        log(f"DRY order {cid} {side} {qty} {symbol} ({why})")
        return {"order": {"id": "dry", "status": "filled", "filled_qty": str(qty)}}
    for attempt in range(3):
        try:
            code, resp = api("POST", "/v1/orders", body)
        except Exception as exc:  # noqa: BLE001
            log(f"order {cid} attempt {attempt} error {exc}")
            time.sleep(5)
            continue
        if code in (200, 201, 202):
            o = resp.get("order", {})
            log(f"order {cid} {side} {qty} {symbol} ({why}) -> {o.get('status')} "
                f"filled={o.get('filled_qty')} id={o.get('id')}")
            return resp
        log(f"order {cid} {side} {qty} {symbol} HTTP {code}: {json.dumps(resp)[:300]}")
        if code == 429:
            time.sleep(30)
            continue
        if code == 422 and "session_closed" in json.dumps(resp):
            return None
        time.sleep(5)
    return None


def positions() -> list[dict]:
    code, resp = api("GET", "/v1/positions")
    if code != 200:
        log(f"positions HTTP {code}")
        return []
    return [p for p in resp.get("items", []) if float(p.get("qty", 0)) != 0]


def equity() -> float | None:
    code, resp = api("GET", "/v1/account")
    if code != 200:
        return None
    # equities domain equity is the mark-to-market truth (cash drops when invested)
    for d in resp.get("domains", []):
        if d.get("domain") == "equities_options":
            return float(d.get("domain_equity", 0)) or None
    for key in ("equity", "net_liquidation"):
        if resp.get(key) is not None:
            return float(resp[key])
    return None


def fills_count() -> int:
    code, resp = api("GET", "/v1/orders?limit=200")
    if code != 200:
        return -1
    items = resp.get("items") or resp.get("orders") or []
    n = 0
    for o in items:
        if o.get("asset_class") == "stock" and float(o.get("filled_qty", 0) or 0) > 0:
            n += 1
    return n


def flatten(st: dict, why: str) -> None:
    for p in positions():
        qty = float(p["qty"])
        if qty > 0:
            place_order(st, p["symbol"], "sell", qty, f"flatten:{why}")
        elif qty < 0:
            place_order(st, p["symbol"], "buy", abs(qty), f"flatten:{why}")
    st["tranches_done"] = 0


def basket_pnl_pct(pos: list[dict]) -> float | None:
    cost = sum(float(p.get("cost_basis", 0) or 0) for p in pos)
    if cost <= 0:
        return None
    value = sum(float(p["qty"]) * float(p.get("mark_price", 0) or 0) for p in pos)
    return (value - cost) / cost


def decide_direction(st: dict, spy: dict, qqq: dict) -> str | None:
    """Score the tape: vs prev close, vs open print, 10m slope."""
    def score(q: dict, sym: str) -> float:
        vs_prev = q["price"] / q["prev"] - 1
        op = st["open_px"].get(sym)
        vs_open = (q["price"] / op - 1) if op else 0.0
        closes = q["closes"]
        slope = (closes[-1] / closes[-11] - 1) if len(closes) >= 11 else 0.0
        return vs_prev * 1.0 + vs_open * 1.5 + slope * 2.0
    s = 0.55 * score(spy, "SPY") + 0.45 * score(qqq, "QQQ")
    log(f"direction score {s:+.5f} SPY {spy['price']} QQQ {qqq['price']}")
    if s > 0.0008:
        return "up"
    if s < -0.0008:
        return "down"
    return None


def tick(st: dict) -> None:
    now_et = datetime.now(ET)
    hm = (now_et.hour, now_et.minute)
    if st.get("done"):
        return
    if hm < (9, 30):
        return  # pre-open: idle (quotes still warm the log hourly via main)
    spy, qqq = quote("SPY"), quote("QQQ")
    if not spy or not qqq:
        return
    for sym, q in (("SPY", spy), ("QQQ", qqq)):
        st["open_px"].setdefault(sym, q["price"])
    eq = equity()
    pos = positions()
    pnl = basket_pnl_pct(pos)
    log(f"tick ET {hm[0]:02d}:{hm[1]:02d} SPY {spy['price']} QQQ {qqq['price']} "
        f"equity {eq} pos {[(p['symbol'], p['qty']) for p in pos]} basket_pnl {pnl}")

    # Hard flatten near close.
    if hm >= FLATTEN_ET:
        if pos:
            flatten(st, "close")
        st["phase"] = "flattened"
        save_state(st)
        return

    # Profit lock: clearly positive -> cash, done trading (fills already >=10
    # by construction once tranches + exits have printed; guard below).
    if eq is not None and eq >= PROFIT_LOCK_EQUITY and pos:
        flatten(st, "profit-lock")
        st["phase"] = "locked"
        save_state(st)
        return
    if st["phase"] == "locked":
        return

    # Basket exits.
    if pos and pnl is not None:
        if pnl >= TP_PCT:
            flatten(st, "take-profit")
            st["phase"] = "observe"
            st["direction"] = None
            st["decided_at"] = None
            save_state(st)
            return
        if pnl <= SL_PCT:
            flatten(st, "stop-loss")
            st["phase"] = "cooldown"
            st["direction"] = None
            st["decided_at"] = None
            st["attempt"] += 1
            st["cooldown_until"] = time.time() + 1800
            save_state(st)
            return
    if eq is not None and eq <= CUT_EQUITY and pos:
        flatten(st, "equity-cut")
        st["phase"] = "cooldown"
        st["direction"] = None
        st["attempt"] += 1
        st["cooldown_until"] = time.time() + 1800
        save_state(st)
        return
    if st["phase"] == "cooldown" and time.time() < st.get("cooldown_until", 0):
        return
    if st["phase"] == "cooldown":
        st["phase"] = "observe"

    # Direction decision (wait for the opening range to form).
    if st["direction"] is None:
        if hm < (9, 40):
            save_state(st)
            return
        d = decide_direction(st, spy, qqq)
        if d is None and hm < (10, 30):
            save_state(st)
            return
        st["direction"] = d or "up"  # flat tape: small long basket for fills
        st["flat"] = d is None
        st["decided_at"] = time.time()
        log(f"direction = {st['direction']} flat={st['flat']} attempt={st['attempt']}")

    # Entries: escalating tranches, spaced, trend must still agree.
    basket = UP_BASKET if st["direction"] == "up" else DOWN_BASKET
    if (st["tranches_done"] < len(TRANCHES_USD) and hm < LAST_ENTRY_ET
            and time.time() - st.get("last_tranche_ts", 0) >= 600):
        # trend agreement check on SPY slope
        closes = spy["closes"]
        slope = (closes[-1] / closes[-11] - 1) if len(closes) >= 11 else 0.0
        agree = slope >= -0.0005 if st["direction"] == "up" else slope <= 0.0005
        if agree or st["tranches_done"] == 0:
            scale = 0.4 if st.get("flat") else (1.0 if st["attempt"] == 1 else 0.6)
            usd = TRANCHES_USD[st["tranches_done"]] * scale
            for sym, w in basket:
                q = spy if sym == "SPY" else qqq if sym == "QQQ" else quote(sym)
                if not q:
                    continue
                qty = max(1, int(usd * w / q["price"]))
                place_order(st, sym, "buy", qty, f"tranche{st['tranches_done']+1}")
            st["tranches_done"] += 1
            st["last_tranche_ts"] = time.time()
            st["phase"] = "in"
    save_state(st)


def fills_guard(st: dict) -> None:
    """Late-session guarantee of >=10 stock fills (tiny tagged round trips)."""
    now_et = datetime.now(ET)
    if (now_et.hour, now_et.minute) < (15, 0) or st.get("fills_guard_done"):
        return
    if positions():
        return  # still trading; exits will print fills
    n = fills_count()
    log(f"fills guard: stock fills so far {n}")
    if n < 0:
        return
    while n < 12:
        r = place_order(st, "SPY", "buy", 5, "fills-guard")
        if not r:
            break
        time.sleep(20)
        r = place_order(st, "SPY", "sell", 5, "fills-guard")
        if not r:
            break
        n += 2
        time.sleep(20)
    st["fills_guard_done"] = True
    save_state(st)


def main() -> int:
    if not API_KEY or not COMMIT8:
        print("CT_API_KEY and COMMIT8 required", file=sys.stderr)
        return 2
    st = load_state()
    log(f"runner start commit8={COMMIT8} dry={DRY} state n={st['n']} phase={st['phase']}")
    if os.environ.get("ONCE") == "1":
        tick(st)
        return 0
    while True:
        try:
            tick(st)
            fills_guard(st)
            now_et = datetime.now(ET)
            if (now_et.hour, now_et.minute) >= (16, 5):
                if positions():
                    flatten(st, "after-close-sweep")
                log(f"session over; fills={fills_count()} equity={equity()}")
                st["done"] = True
                save_state(st)
                return 0
        except Exception as exc:  # noqa: BLE001 - loop must survive ticks
            log(f"tick error: {exc!r}")
        time.sleep(45)


if __name__ == "__main__":
    raise SystemExit(main())
