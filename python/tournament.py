#!/usr/bin/env python3
"""Strategy tournament for predicted-options-all-week-01.

Eight candidate families are simulated on FRED SP500 + VIXCLS daily history
(2023 -> present) over every rolling 5-trading-day window, scored exactly the
way the race scores: annualized MPPM(gamma=10), 252 periods/year, over the
five daily splits. Options are Black-Scholes repriced daily at IV = VIX;
fills pay half-spread + fees modelled per family. The winner's parameters are
what python/bot.py trades live.

Families:
  cash            par floor
  ditm_always50   long deep-ITM call, 50% delta exposure, always
  ditm_trend50    trend-gated deep-ITM call/put, 50% (EMA10 vs EMA30 sign)
  ditm_trend35    same at 35%
  ditm_trend80gov trend-gated 80% with daily brake -0.30% / lock +0.40%
  put_credit      short 3%/6% OTM put credit spread, 14d, sized to 2% max loss
  condor          short 3%/6% iron condor, 14d, sized to 2% max loss
  straddle        long ATM straddle, 14d, premium budget 1.5% of equity
  mom_atm         long ATM call/put on 5d momentum sign, premium budget 1.5%
"""
from __future__ import annotations

import csv
import io
import math
import statistics
import subprocess

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"


def fred(series: str) -> list[tuple[str, float]]:
    cache = f"/tmp/{series.lower()}.csv"
    try:
        with open(cache) as fh:
            text = fh.read()
        if "observation_date" in text or "DATE" in text:
            return _parse_fred(text)
    except OSError:
        pass
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}&cosd=2022-06-01"
    # curl, not urllib: this VM's egress resets plain Python HTTPS reads,
    # and even curl intermittently returns empty — retry a few times.
    text = ""
    for _ in range(4):
        text = subprocess.run(["curl", "-s", "-m", "40", "-A", UA, url],
                              capture_output=True, text=True, timeout=60).stdout
        if "observation_date" in text or "DATE" in text:
            break
    else:
        raise RuntimeError(f"FRED {series} fetch failed: {text[:120]!r}")
    return _parse_fred(text)


def _parse_fred(text: str) -> list[tuple[str, float]]:
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        vals = list(row.values())
        try:
            out.append((vals[0], float(vals[1])))
        except (ValueError, IndexError):
            continue
    return out


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs(S: float, K: float, T: float, vol: float, call: bool) -> float:
    if T <= 0:
        return max(0.0, S - K) if call else max(0.0, K - S)
    d1 = (math.log(S / K) + 0.5 * vol * vol * T) / (vol * math.sqrt(T))
    d2 = d1 - vol * math.sqrt(T)
    if call:
        return S * norm_cdf(d1) - K * norm_cdf(d2)
    return K * norm_cdf(-d2) - S * norm_cdf(-d1)


def ema(vals: list[float], span: int) -> float:
    k = 2.0 / (span + 1)
    acc = vals[0]
    for v in vals[1:]:
        acc += k * (v - acc)
    return acc


def mppm(rets: list[float], gamma: float = 10.0) -> float:
    g = [max(1e-9, 1.0 + r) ** (1.0 - gamma) for r in rets]
    return (252.0 / (1.0 - gamma)) * math.log(sum(g) / len(g))


def spread_value(S, iv, T, legs):
    """legs: list of (qty_sign, strike_mult, is_call) relative to spot at open."""
    return sum(q * bs(S, K, T, iv, c) for q, K, c in legs)


def run() -> None:
    spx = fred("SP500")
    vix = dict(fred("VIXCLS"))
    rows = [(d, s, vix[d] / 100.0) for d, s in spx if d in vix]
    closes = [r[1] for r in rows]
    print(f"history {rows[0][0]}..{rows[-1][0]} n={len(rows)} last SPX={closes[-1]:.2f} VIX={rows[-1][2]*100:.2f}")

    # daily index returns
    rets = [0.0] + [closes[i] / closes[i - 1] - 1.0 for i in range(1, len(closes))]
    trend = []
    for i in range(len(closes)):
        if i < 40:
            trend.append(0)
        else:
            f = ema(closes[i - 39:i + 1], 10)
            s = ema(closes[i - 39:i + 1], 30)
            trend.append(1 if f > s else -1)
    mom5 = [0.0] * len(closes)
    for i in range(5, len(closes)):
        mom5[i] = closes[i] / closes[i - 5] - 1.0

    names = ["cash", "ditm_always50", "ditm_trend50", "ditm_trend35",
             "ditm_trend80gov", "put_credit", "condor", "straddle", "mom_atm",
             "ditm_always80gov", "ditm_trend60gov", "combo_gov_condor",
             "combo_trend50_condor"]
    scores: dict[str, list[float]] = {n: [] for n in names}
    week_rets: dict[str, list[float]] = {n: [] for n in names}

    DRAG_DITM = 0.00012   # theta + amortised spread/fees per day at 50% exposure
    for start in range(60, len(rows) - 5):
        S0, iv0 = rows[start][1], rows[start][2]
        daily: dict[str, list[float]] = {n: [] for n in names}
        # option structures opened at `start`, 14 calendar days to expiry
        T0 = 14 / 365.0
        put_legs = [(-1, 0.97 * S0, False), (1, 0.94 * S0, False)]
        condor_legs = put_legs + [(-1, 1.03 * S0, True), (1, 1.06 * S0, True)]
        strad_legs = [(1, S0, True), (1, S0, False)]
        mom_call = mom5[start] >= 0
        mom_legs = [(1, S0, mom_call)]
        # sizing: credit spreads to 2% max loss; long premium budget 1.5%
        pc_credit = -spread_value(S0, iv0, T0, put_legs) / S0
        pc_maxloss = 0.03 - pc_credit
        pc_units = 0.02 / pc_maxloss if pc_maxloss > 0 else 0.0
        ic_credit = -spread_value(S0, iv0, T0, condor_legs) / S0
        ic_maxloss = 0.03 - ic_credit
        ic_units = 0.02 / ic_maxloss if ic_maxloss > 0 else 0.0
        strad_cost = spread_value(S0, iv0, T0, strad_legs) / S0
        strad_units = 0.015 / strad_cost if strad_cost > 0 else 0.0
        mom_cost = spread_value(S0, iv0, T0, mom_legs) / S0
        mom_units = 0.015 / mom_cost if mom_cost > 0 else 0.0
        # entry crossing cost: 12% of credit / 6% of premium (spread+fees)
        entry_cost = {
            "put_credit": 0.12 * pc_credit * pc_units,
            "condor": 0.12 * ic_credit * ic_units,
            "straddle": 0.06 * 0.015,
            "mom_atm": 0.06 * 0.015,
        }
        prev = {"put_credit": spread_value(S0, iv0, T0, put_legs) / S0 * pc_units,
                "condor": spread_value(S0, iv0, T0, condor_legs) / S0 * ic_units,
                "straddle": 0.015, "mom_atm": 0.015}
        legs = {"put_credit": (put_legs, pc_units), "condor": (condor_legs, ic_units),
                "straddle": (strad_legs, strad_units), "mom_atm": (mom_legs, mom_units)}
        for j in range(1, 6):
            i = start + j
            r = rets[i]
            T = max(0.0, T0 - j * 1.4 / 365.0)
            daily["cash"].append(0.0)
            daily["ditm_always50"].append(0.50 * r - DRAG_DITM)
            sgn = trend[start]
            daily["ditm_trend50"].append(sgn * 0.50 * r - DRAG_DITM)
            daily["ditm_trend35"].append(sgn * 0.35 * r - DRAG_DITM * 0.7)
            gov = sgn * 0.80 * r - DRAG_DITM * 1.6
            gov = max(-0.0030, min(0.0040, gov))  # brake / profit lock
            daily["ditm_trend80gov"].append(gov)
            agov = max(-0.0030, min(0.0040, 0.80 * r - DRAG_DITM * 1.6))
            daily["ditm_always80gov"].append(agov)
            g60 = max(-0.0030, min(0.0040, sgn * 0.60 * r - DRAG_DITM * 1.2))
            daily["ditm_trend60gov"].append(g60)
            for name, (lg, units) in legs.items():
                val = spread_value(rows[i][1], rows[i][2], T, lg) / S0 * units
                pnl = val - prev[name]
                if j == 1:
                    pnl -= entry_cost[name]
                daily[name].append(pnl)
                prev[name] = val
            daily["combo_gov_condor"].append(
                0.75 * daily["ditm_trend80gov"][-1] + daily["condor"][-1])
            daily["combo_trend50_condor"].append(
                daily["ditm_trend50"][-1] + daily["condor"][-1])
        for n in names:
            scores[n].append(mppm(daily[n]))
            week_rets[n].append(sum(daily[n]))

    print(f"{'family':<18} {'medMPPM':>8} {'meanMPPM':>9} {'%>0':>6} {'medWeek%':>9} {'p10Week%':>9}")
    for n in names:
        sc = sorted(scores[n])
        wk = sorted(week_rets[n])
        med = statistics.median(sc)
        mean = sum(sc) / len(sc)
        pos = 100.0 * sum(1 for x in sc if x > 0) / len(sc)
        print(f"{n:<18} {med:8.3f} {mean:9.3f} {pos:5.1f}% "
              f"{statistics.median(wk)*100:8.3f}% {wk[len(wk)//10]*100:8.3f}%")
    print(f"windows={len(scores['cash'])}")


if __name__ == "__main__":
    run()
