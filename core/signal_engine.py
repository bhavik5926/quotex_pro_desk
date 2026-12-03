import math
import random


def score_pair_setup(pair: str, candles: list[float], session_choppy: bool = False) -> dict:
    """
     candles: recent close prices (at least 15 values).
    Returns score (0-100), direction ('CALL' | 'PUT' | 'SKIP'), and indicator summary.
    """
    if len(candles) < 15:
        return {
            "pair": pair,
            "score": 0,
            "direction": "SKIP",
            "reason": "Insufficient candle history",
            "metrics": {},
        }

    short_ma = sum(candles[-5:]) / 5.0
    mid_ma = sum(candles[-14:]) / 14.0
    last_px = candles[-1]
    prev_px = candles[-2]
    mom_pct = ((last_px - prev_px) / prev_px * 100.0) if prev_px else 0.0
    trend_diff_pct = ((short_ma - mid_ma) / mid_ma * 100.0) if mid_ma else 0.0

    diffs = [abs(candles[i] - candles[i - 1]) / candles[i - 1] * 100.0 for i in range(1, len(candles)) if candles[i - 1] > 0]
    avg_vol = (sum(diffs[-10:]) / len(diffs[-10:])) if diffs else 0.0

    # Chop / over-extended wick penalty
    if session_choppy or avg_vol > 0.65 or abs(mom_pct) > 0.85:
        return {
            "pair": pair,
            "score": 25,
            "direction": "SKIP",
            "reason": "Choppy/high-spike market filtered out",
            "metrics": {
                "short_ma": round(short_ma, 5),
                "mid_ma": round(mid_ma, 5),
                "mom_pct": round(mom_pct, 3),
                "vol_pct": round(avg_vol, 3),
            },
        }

    score = 50
    direction = "SKIP"

    if trend_diff_pct > 0.04 and mom_pct > 0.02:
        direction = "CALL"
        score += min(30, int(trend_diff_pct * 250) + int(mom_pct * 120))
    elif trend_diff_pct < -0.04 and mom_pct < -0.02:
        direction = "PUT"
        score += min(30, int(abs(trend_diff_pct) * 250) + int(abs(mom_pct) * 120))
    else:
        score = 38
        direction = "SKIP"

    # Penalize near-zero volatility (flat market)
    if avg_vol < 0.02:
        score = max(15, score - 25)
        direction = "SKIP"

    score = max(0, min(98, score))
    reason = (
        f"Trend {'bullish' if direction == 'CALL' else 'bearish' if direction == 'PUT' else 'flat'} "
        f"(MA diff {trend_diff_pct:+.3f}%, mom {mom_pct:+.3f}%, vol {avg_vol:.3f}%)"
    )

    return {
        "pair": pair,
        "score": score,
        "direction": direction,
        "reason": reason,
        "metrics": {
            "short_ma": round(short_ma, 5),
            "mid_ma": round(mid_ma, 5),
            "mom_pct": round(mom_pct, 3),
            "vol_pct": round(avg_vol, 3),
        },
    }


def rank_pairs_by_score(pair_candles_map: dict[str, list[float]]) -> list[dict]:
    ranked = [score_pair_setup(p, c) for p, c in pair_candles_map.items()]
    ranked.sort(key=lambda x: x["score"], reverse=True)
    return ranked


def generate_mock_candles(base_price: float, bias: float = 0.0, count: int = 20) -> list[float]:
    px = base_price
    out = []
    for _ in range(count):
        step = random.gauss(bias, base_price * 0.0012)
        px = max(base_price * 0.5, px + step)
        out.append(round(px, 6))
    return out
