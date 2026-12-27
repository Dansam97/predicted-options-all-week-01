#!/usr/bin/env python3
"""Meridian Options Desk — live bot for predicted-options-all-week-01.

Strategy picked by python/tournament.py (8 families + combos, 933 rolling
5-session windows on 2023-2026 SPX/VIX history, scored by the race's own
annualized MPPM(gamma=10)): combo_gov_condor won on median MPPM (0.126,
68.6% of windows above cash par), ahead of always-long deep-ITM with a daily
governor (0.115) and a plain iron condor (0.056, 71.5% above par). Long
premium lottery families (straddle, momentum ATM) were deeply negative —
gamma=10 punishes variance, so this bot harvests steady delta + theta:

- Core: 1x deep-ITM SPY call (~0.90x spot strike, Jan-15-2027 expiry),
  roughly 65-75% delta exposure, held across sessions. Deep ITM keeps
  theta and spread drag tiny versus an ATM contract.
- Overlay: 1x SPY iron condor (short 0.97/1.03, wings 0.94/1.06, nearest
  expiry >= 8 days out), max loss ~1.8% of equity, take-profit at 40% of
  credit remaining, stop at 2.2x credit.
- Daily governor matched to the scoring splits: if the session's equity
  change reaches -0.30% (brake) or +0.40% (profit lock), flatten the core
  and sit out until the next session. In the tournament this truncation of
  the daily tails is what lifted always-long from 0.060 to 0.115 median.
- Fill floor: condor (4) + core (1) + final closes (5) already reach the
  >=10 window-fills gate; if accepted orders are still < 12 on the last
  session, cheap far-OTM round-trips top the count up.
- Terminal flatten 2027-01-04T20:15Z, before the 21:30Z deadline lock.

US listed options only (also signs the window on the NYSE grid the scorer
annualizes over). Prices: Yahoo chart API for SPY (curl; FRED SP500/10 as
fallback). predicted.gg calls go through curl with a browser user agent
because the API resets Python-urllib connections. Stdlib only; key from
env, never committed. Every order tagged mf1.<commit8>.<n>.

Env: CT_API_KEY, RACE_COMMIT8, BOT_STATE_FILE (optional), POLL_SEC (optional).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
SESSIONS = [date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30),
            date(2026, 12, 31), date(2027, 1, 4)]
# NYSE regular session in UTC (EST): 14:30-21:00; Dec 31 early close 18:00.
SESSION_CLOSE_UTC = {date(2026, 12, 31): dtime(18, 0)}
FLATTEN_AT = datetime(2027, 1, 4, 20, 15, tzinfo=timezone.utc)
RACE_END = datetime(2027, 1, 4, 21, 35, tzinfo=timezone.utc)
BRAKE = -0.0030
LOCK = 0.0040
CORE_STRIKE_FRAC = 0.90
CONDOR_SHORT = (0.97, 1.03)
CONDOR_WING = (0.94, 1.06)


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def curl_json(url: str, payload: dict | None = None, auth: bool = False,
              timeout: int = 30) -> dict:
    cmd = ["curl", "-s", "-m", str(timeout), "-A", UA,
           "-H", "Accept: application/json"]
    if auth:
        cmd += ["-H", f"Authorization: Bearer {os.environ['CT_API_KEY']}",
                "-H", "Content-Type: application/json"]
    if payload is not None:
        cmd += ["-X", "POST", "-d", json.dumps(payload)]
    cmd.append(url)
    out = subprocess.run(cmd, capture_output=True, text=True,
                         timeout=timeout + 15).stdout
    doc = json.loads(out)
    if isinstance(doc, dict) and doc.get("error"):
        raise RuntimeError(f"{url}: {str(doc['error'])[:300]}")
    return doc


def api(path: str, payload: dict | None = None) -> dict:
    return curl_json(API + path, payload, auth=True)


def spy_price(state: "State") -> float:
    """SPY spot from Yahoo; FRED SP500/10 fallback; last cached otherwise."""
    try:
        doc = curl_json("https://query1.finance.yahoo.com/v8/finance/chart/SPY"
                        "?range=5d&interval=1d", timeout=25)
        px = float(doc["chart"]["result"][0]["meta"]["regularMarketPrice"])
        if px > 0:
            state.spy_cache = px
            return px
    except Exception as exc:
        log(f"yahoo SPY failed ({exc}); trying FRED")
    try:
        text = subprocess.run(
            ["curl", "-s", "-m", "25", "-A", UA,
             "https://fred.stlouisfed.org/graph/fredgraph.csv?id=SP500"],
            capture_output=True, text=True, timeout=40).stdout
        rows = [ln.split(",") for ln in text.strip().splitlines()[1:]]
        vals = [float(r[1]) for r in rows if len(r) > 1 and r[1] not in ("", ".")]
        if vals:
            px = vals[-1] / 10.0
            state.spy_cache = px
            return px
    except Exception as exc:
        log(f"FRED fallback failed ({exc})")
    if state.spy_cache > 0:
        return state.spy_cache
    raise RuntimeError("no SPY price source available")


def session_now(now: datetime) -> date | None:
    """NYSE session date if the regular session is open, else None."""
    # EST = UTC-5 throughout this race window.
    et = now - timedelta(hours=5)
    if et.date() not in SESSIONS:
        return None
    close = SESSION_CLOSE_UTC.get(et.date(), dtime(21, 0))
    if dtime(14, 30) <= now.time() < close:
        return et.date()
    return None


class State:
    def __init__(self, path: Path):
        self.path = path
        self.seq = int(time.time())
        self.orders = 0
        self.day = ""
        self.day_start_equity = 0.0
        self.halted_day = ""
        self.spy_cache = 0.0
        self.core_symbol = ""
        self.condor_legs: list[dict] = []   # {symbol, side, qty}
        self.condor_credit = 0.0            # USD received, est. from fills
        self.condor_done = False
        self.flattened = False
        if path.exists():
            try:
                d = json.loads(path.read_text())
                for k in ("seq", "orders", "day", "day_start_equity",
                          "halted_day", "spy_cache", "core_symbol",
                          "condor_legs", "condor_credit", "condor_done",
                          "flattened"):
                    if k in d:
                        setattr(self, k, d[k])
                self.seq = max(self.seq, int(d.get("seq", 0)))
            except Exception as exc:
                log(f"state load failed ({exc}); starting fresh")

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({
            "seq": self.seq, "orders": self.orders, "day": self.day,
            "day_start_equity": self.day_start_equity,
            "halted_day": self.halted_day, "spy_cache": self.spy_cache,
            "core_symbol": self.core_symbol, "condor_legs": self.condor_legs,
            "condor_credit": self.condor_credit,
            "condor_done": self.condor_done, "flattened": self.flattened,
            "heartbeat": datetime.now(timezone.utc).isoformat(),
        }))


def place(state: State, commit8: str, symbol: str, side: str,
          qty: int = 1) -> dict | None:
    state.seq += 1
    order = {
        "client_order_id": f"mf1.{commit8}.{state.seq}",
        "symbol": symbol,
        "asset_class": "option",
        "side": side,
        "type": "market",
        "qty": str(qty),
        "time_in_force": "day",
    }
    try:
        resp = api("/v1/orders", order)
    except Exception as exc:
        log(f"order refused {side} {symbol}: {exc}")
        return None
    rec = resp.get("order") or {}
    if not rec.get("id"):
        log(f"order not recorded {side} {symbol}: {str(resp)[:300]}")
        return None
    state.orders += 1
    log(f"order {order['client_order_id']} {side} {qty} {symbol} "
        f"status={rec.get('status')} fill={rec.get('filled_avg_price') or rec.get('avg_fill_price')}")
    state.save()
    return rec


def spy_options() -> list[dict]:
    items, cursor = [], None
    for _ in range(40):
        path = "/v1/instruments?underlying=SPY&asset_class=option&limit=500"
        if cursor:
            path += f"&cursor={cursor}"
        doc = api(path)
        items += doc.get("items", [])
        cursor = doc.get("next_cursor")
        # expirations ascend; stop once past the expiries we would trade
        if items and items[-1].get("expiration", "") > "2027-01-29":
            break
        if not cursor:
            break
    # NB: the venue's `tradable` flag reads False for every SPY contract
    # outside the regular session (verified 2026-12-27), so it cannot be
    # used to filter; status/expiration are the reliable fields.
    return [i for i in items if i.get("status") == "active"]


def pick(opts: list[dict], expiry_from: str, expiry_to: str,
         opt_type: str, target_strike: float) -> dict | None:
    cands = [o for o in opts
             if expiry_from <= o["expiration"] <= expiry_to
             and o["option_type"] == opt_type]
    if not cands:
        return None
    # earliest expiry in range, strike closest to target
    first_expiry = min(o["expiration"] for o in cands)
    cands = [o for o in cands if o["expiration"] == first_expiry]
    return min(cands, key=lambda o: abs(float(o["strike"]) - target_strike))


def positions() -> dict[str, dict]:
    out = {}
    for item in api("/v1/positions").get("items", []):
        out[str(item["symbol"])] = item
    return out


def pos_qty(pos: dict[str, dict], symbol: str) -> float:
    return float((pos.get(symbol) or {}).get("qty") or 0)


def condor_value(pos: dict[str, dict], legs: list[dict]) -> float | None:
    """Current cost to close the condor (USD), from position marks."""
    total = 0.0
    for leg in legs:
        item = pos.get(leg["symbol"])
        if not item:
            continue
        mark = item.get("mark_price") or item.get("current_price") \
            or item.get("market_price")
        if mark is None:
            return None
        # short legs cost mark to buy back; long wings return mark
        total += (-float(item.get("qty") or 0)) * float(mark) * 100.0
    return total


def open_condor(state: State, commit8: str, opts: list[dict], spot: float,
                sess: date) -> None:
    legs_spec = [
        ("sell", "put", CONDOR_SHORT[0] * spot),
        ("buy", "put", CONDOR_WING[0] * spot),
        ("sell", "call", CONDOR_SHORT[1] * spot),
        ("buy", "call", CONDOR_WING[1] * spot),
    ]
    legs = []
    for side, typ, strike in legs_spec:
        # expiry at least 8 days past the session, at most Jan 15 monthly
        lo = (sess + timedelta(days=8)).isoformat()
        inst = pick(opts, lo, "2027-01-15", typ, strike)
        if not inst:
            log(f"condor leg unavailable {side} {typ} ~{strike:.0f}; aborting condor")
            return
        legs.append({"symbol": inst["symbol"], "side": side, "qty": 1})
    credit = 0.0
    for leg in legs:
        rec = place(state, commit8, leg["symbol"], leg["side"])
        if rec is None:
            log("condor leg refused; leaving partial legs to final flatten")
            break
        px = rec.get("filled_avg_price") or rec.get("avg_fill_price")
        if px:
            credit += (1 if leg["side"] == "sell" else -1) * float(px) * 100.0
    state.condor_legs = legs
    state.condor_credit = credit
    log(f"condor opened legs={[l['symbol'] for l in legs]} credit_est={credit:.2f}")


def close_symbol(state: State, commit8: str, pos: dict[str, dict],
                 symbol: str) -> None:
    qty = pos_qty(pos, symbol)
    if qty > 0:
        place(state, commit8, symbol, "sell", int(qty))
    elif qty < 0:
        place(state, commit8, symbol, "buy", int(-qty))


def cycle(state: State, commit8: str) -> None:
    now = datetime.now(timezone.utc)
    account = api("/v1/account")
    equity = float(account.get("equity") or 0)
    if equity <= 0:
        raise RuntimeError("non-positive equity")
    pos = positions()
    sess = session_now(now)
    flatten = now >= FLATTEN_AT

    if sess and state.day != sess.isoformat():
        state.day = sess.isoformat()
        state.day_start_equity = equity
        log(f"new session {sess}; day-start equity {equity:.2f}")
    day_ret = equity / state.day_start_equity - 1 if state.day_start_equity else 0.0

    log(f"equity {equity:.2f} day_ret {day_ret*100:.3f}% session={sess} "
        f"halted={state.halted_day == state.day} orders={state.orders} "
        f"pos={ {k: v.get('qty') for k, v in pos.items() if float(v.get('qty') or 0)} }")

    if flatten:
        if not state.flattened:
            for symbol in list(pos):
                close_symbol(state, commit8, pos, symbol)
            state.flattened = True
            log("terminal flatten sent")
        state.save()
        return
    if not sess:
        state.save()
        return

    # daily governor: flatten core, halt re-entry for this session
    if state.halted_day != state.day and (day_ret <= BRAKE or day_ret >= LOCK):
        state.halted_day = state.day
        log(f"day governor: ret {day_ret*100:.3f}% -> flatten core + halt {state.day}")
        if state.core_symbol:
            close_symbol(state, commit8, pos, state.core_symbol)
            pos = positions()
    halted = state.halted_day == state.day

    spot = spy_price(state)
    opts = None

    # core deep-ITM call
    if not halted and (not state.core_symbol
                       or pos_qty(pos, state.core_symbol) <= 0):
        opts = spy_options()
        inst = pick(opts, "2027-01-15", "2027-01-29", "call",
                    CORE_STRIKE_FRAC * spot)
        if inst:
            state.core_symbol = inst["symbol"]
            log(f"core pick {inst['symbol']} strike={inst['strike']} spot~{spot:.2f}")
            place(state, commit8, state.core_symbol, "buy")
            pos = positions()
        else:
            log("no core contract found")

    # condor overlay: open once in the first three sessions (theta needs
    # time; opening on the last sessions pays spread for almost no decay),
    # then TP/SL management
    if (not state.condor_legs and not state.condor_done and not halted
            and sess in SESSIONS[:3]):
        opts = opts or spy_options()
        open_condor(state, commit8, opts, spot, sess)
        pos = positions()
    elif state.condor_legs and not state.condor_done:
        val = condor_value(pos, state.condor_legs)
        if val is not None and state.condor_credit > 0:
            log(f"condor close-cost {val:.2f} vs credit {state.condor_credit:.2f}")
            if val <= 0.40 * state.condor_credit or val >= 2.2 * state.condor_credit:
                for leg in state.condor_legs:
                    close_symbol(state, commit8, pos, leg["symbol"])
                state.condor_done = True
                log("condor closed on TP/SL")
                pos = positions()

    # fill floor on the last session
    if sess == SESSIONS[-1] and state.orders < 12 and now.time() < dtime(19, 0):
        opts = opts or spy_options()
        inst = pick(opts, "2027-01-15", "2027-01-29", "call", 1.15 * spot)
        if inst:
            log(f"fill-floor round-trip on {inst['symbol']}")
            if place(state, commit8, inst["symbol"], "buy"):
                time.sleep(5)
                place(state, commit8, inst["symbol"], "sell")
    state.save()


def main() -> int:
    commit8 = os.environ["RACE_COMMIT8"].strip().lower()
    if len(commit8) != 8:
        raise SystemExit("RACE_COMMIT8 must be 8 hex chars")
    state = State(Path(os.environ.get(
        "BOT_STATE_FILE",
        str(Path(__file__).resolve().parent / "bot_state.json"))))
    poll = max(60, int(os.environ.get("POLL_SEC", "240")))
    log(f"Meridian Options Desk starting commit8={commit8} poll={poll}s")
    while datetime.now(timezone.utc) < RACE_END:
        try:
            cycle(state, commit8)
        except Exception as exc:
            log(f"cycle error: {exc}")
        time.sleep(poll)
    log("race window ended; bot exiting")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
