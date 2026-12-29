"""Small, deterministic strategy selector for the paper auto desk.

The agent does not predict prices. It scores how each strategy's recent
direction calls would have done over the next bar, net of a round-trip fee per
direction change, and switches only when one has a clear edge over the other.
That gives the desk a data-driven answer to "EMA or breakout?" while a
hysteresis threshold prevents it from flipping on noise. When both rules score
negative the agent picks ``flat``: no new entries until one turns positive.

No key, no exchange write, no external model call.
"""

from __future__ import annotations

from typing import Any

STRATEGIES = ("ema", "breakout")
FLAT = "flat"
DEFAULT_STRATEGY = "ema"
MIN_EDGE_BPS = 20.0
# 120 bars reaches ~60 usable bars on the shortest interval; the 1m desk
# passes a smaller interval-matched lookback/min-bars pair (see auto.py).
MIN_BARS = 60
ROUND_TRIP_FEE_BPS = 9.0


def ema_full(values: list[float], period: int) -> list[float | None]:
    """Return an EMA series aligned with ``values``, None before the seed."""
    out: list[float | None] = [None] * len(values)
    if len(values) < period:
        return out
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    multiplier = 2 / (period + 1)
    for index in range(period, len(values)):
        seed = (values[index] - seed) * multiplier + seed
        out[index] = seed
    return out


def directions(candles: list[dict[str, Any]], strategy: str) -> list[str | None]:
    """Direction per bar, using the same rules as the live desk."""
    closes = [float(row["close"]) for row in candles]
    if strategy == "breakout":
        lookback = 20
        out: list[str | None] = [None] * len(closes)
        for index in range(lookback, len(closes)):
            prior = closes[index - lookback : index]
            high, low = max(prior), min(prior)
            out[index] = "long" if closes[index] >= (high + low) / 2 else "short"
        return out
    fast = ema_full(closes, 9)
    slow = ema_full(closes, 21)
    return [
        None
        if fast[index] is None or slow[index] is None
        else ("long" if fast[index] >= slow[index] else "short")
        for index in range(len(closes))
    ]


def score_strategy(
    candles: list[dict[str, Any]],
    strategy: str,
    *,
    lookback: int = 120,
    fee_bps: float = ROUND_TRIP_FEE_BPS,
) -> dict[str, Any]:
    """Score one strategy's recent direction calls.

    Each bar's direction is multiplied by the next bar's close-to-close move in
    basis points. A direction change pays a round-trip fee. This is a signal
    quality score, not a full bracket simulation: stops, targets, depth and the
    desk's one-position-at-a-time rule are deliberately not modeled.
    """
    closes = [float(row["close"]) for row in candles]
    if len(closes) < 30:
        return {"score_bps": 0.0, "raw_bps": 0.0, "bars": 0, "flips": 0, "fee_bps": 0.0}
    series = directions(candles, strategy)
    start = max(22, len(closes) - max(1, int(lookback)))
    raw = 0.0
    flips = 0
    bars = 0
    previous: str | None = None
    for index in range(start, len(closes) - 1):
        side = series[index]
        if side is None:
            continue
        if previous is not None and side != previous:
            flips += 1
        previous = side
        move_bps = (closes[index + 1] / closes[index] - 1) * 10_000 if closes[index] else 0.0
        raw += move_bps if side == "long" else -move_bps
        bars += 1
    fee = flips * float(fee_bps)
    return {
        "score_bps": raw - fee,
        "raw_bps": raw,
        "bars": bars,
        "flips": flips,
        "fee_bps": fee,
    }


def choose_strategy(
    candles_by_coin: dict[str, list[dict[str, Any]]],
    *,
    current: str = DEFAULT_STRATEGY,
    min_edge_bps: float = MIN_EDGE_BPS,
    min_bars: int = MIN_BARS,
    lookback: int = 120,
) -> dict[str, Any]:
    """Pick EMA, breakout or stand-aside from recent per-coin scores.

    Standing aside is the honest choice when neither rule has a positive
    recent score; the desk should not keep paying fees for a negative edge.
    Hysteresis still prevents churn between two positive rules, and leaving
    stand-aside needs at least ``min_edge_bps`` of evidence.
    """
    current = str(current or DEFAULT_STRATEGY).lower()
    if current not in (*STRATEGIES, FLAT):
        current = DEFAULT_STRATEGY
    totals = {strategy: 0.0 for strategy in STRATEGIES}
    counts = {strategy: 0 for strategy in STRATEGIES}
    samples: dict[str, dict[str, Any]] = {}
    for coin, candles in candles_by_coin.items():
        row: dict[str, Any] = {}
        for strategy in STRATEGIES:
            score = score_strategy(candles, strategy, lookback=lookback)
            row[strategy] = score
            if score["bars"] >= min_bars:
                totals[strategy] += float(score["score_bps"])
                counts[strategy] += 1
        samples[coin] = row

    averages = {
        strategy: (totals[strategy] / counts[strategy] if counts[strategy] else None)
        for strategy in STRATEGIES
    }
    usable = [strategy for strategy in STRATEGIES if averages[strategy] is not None]
    if not usable:
        return {
            "strategy": current,
            "changed": False,
            "scores": averages,
            "coins": 0,
            "reason": f"not enough recent bars to score either strategy; kept {current}",
            "samples": samples,
        }

    best = max(usable, key=lambda strategy: float(averages[strategy] or 0.0))
    best_score = float(averages[best] or 0.0)
    current_score = averages.get(current) if current in STRATEGIES else None
    current_value = float(current_score) if current_score is not None else None
    scores = {
        strategy: (None if value is None else round(float(value), 1))
        for strategy, value in averages.items()
    }
    score_text = f"{scores.get('ema')} bps EMA / {scores.get('breakout')} bps breakout"

    if best_score <= 0:
        pick = FLAT
        changed = current != FLAT
        reason = (
            f"{score_text}; both rules are negative, standing aside"
            if changed
            else f"{score_text}; still negative, staying flat until one turns positive"
        )
    elif current == FLAT:
        pick = best if best_score >= float(min_edge_bps) else FLAT
        changed = pick != FLAT
        reason = (
            f"{score_text}; {best} at +{best_score:.0f} bps clears the "
            f"{float(min_edge_bps):.0f} bps bar, leaving stand-aside"
            if changed
            else f"{score_text}; best is +{best_score:.0f} bps, waiting for "
            f"{float(min_edge_bps):.0f} bps before leaving stand-aside"
        )
    elif best == current:
        pick = current
        changed = False
        reason = f"{score_text}; {current} still has the better recent edge"
    elif current_value is None or current_value <= 0 or best_score - current_value >= float(
        min_edge_bps
    ):
        pick = best
        changed = True
        reason = (
            f"recent score favours {best} by {best_score - (current_value or 0.0):.0f} bps "
            f"over {counts[best]} coin(s); switched from {current}"
        )
    else:
        pick = current
        changed = False
        reason = f"{score_text}; no clear edge over {current}"
    return {
        "strategy": pick,
        "changed": changed,
        "scores": scores,
        "coins": max(counts.values()),
        "reason": reason,
        "samples": samples,
    }
