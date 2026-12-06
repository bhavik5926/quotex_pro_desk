import math
import random
from typing import Any


def _calc_ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    ema = [float(values[0])]
    for v in values[1:]:
        ema.append((float(v) * k) + (ema[-1] * (1.0 - k)))
    return ema


def _calc_rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) <= period:
        return 50.0
    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = float(closes[i]) - float(closes[i - 1])
        gains.append(max(0.0, diff))
        losses.append(max(0.0, -diff))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def _calc_atr(candles: list[dict], period: int = 10) -> float:
    if len(candles) < 2:
        return 0.0
    trs = []
    for i in range(1, len(candles)):
        cur = candles[i]
        prev = candles[i - 1]
        high = float(cur.get("high", cur["close"]))
        low = float(cur.get("low", cur["close"]))
        prev_close = float(prev["close"])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)
    window = trs[-period:] if len(trs) >= period else trs
    return sum(window) / max(1, len(window))


def _calc_vwap(candles: list[dict]) -> float:
    if not candles:
        return 0.0
    pv_sum = 0.0
    vol_sum = 0.0
    for c in candles:
        high = float(c.get("high", c["close"]))
        low = float(c.get("low", c["close"]))
        close = float(c["close"])
        typical = (high + low + close) / 3.0
        vol = float(c.get("volume", 1.0))
        if vol <= 0:
            vol = 1.0
        pv_sum += typical * vol
        vol_sum += vol
    return pv_sum / max(1e-9, vol_sum)


def _calc_supertrend(candles: list[dict], period: int = 10, multiplier: float = 2.0) -> tuple[str, float]:
    if len(candles) < 3:
        return "UP", float(candles[-1]["close"]) if candles else 0.0
    atr = _calc_atr(candles, period=period)
    last = candles[-1]
    high = float(last.get("high", last["close"]))
    low = float(last.get("low", last["close"]))
    close = float(last["close"])
    hl2 = (high + low) / 2.0
    upper_band = hl2 + (multiplier * atr)
    lower_band = hl2 - (multiplier * atr)

    prev = candles[-2]
    prev_close = float(prev["close"])
    ema_fast = _calc_ema([float(x["close"]) for x in candles], min(8, len(candles)))[-1]

    if close >= lower_band and prev_close >= ema_fast * 0.999:
        return "UP", round(lower_band, 6)
    if close <= upper_band and prev_close <= ema_fast * 1.001:
        return "DOWN", round(upper_band, 6)
    return ("UP" if close >= hl2 else "DOWN"), round(hl2, 6)


def evaluate_multi_agent_setup(
    pair: str,
    candles: list[dict],
    mg_step: int = 0,
) -> dict[str, Any]:
    if not candles or len(candles) < 6:
        return {
            "pair": pair,
            "action": "SKIP",
            "score": 0,
            "confidence": 0,
            "reason": "Insufficient candle history",
            "agents": {},
        }

    closes = [float(c["close"]) for c in candles]
    last_close = closes[-1]
    prev_close = closes[-2]
    vwap = _calc_vwap(candles)
    st_dir, st_line = _calc_supertrend(candles, period=10, multiplier=2.0)
    rsi = _calc_rsi(closes, period=14)
    atr = _calc_atr(candles, period=10)
    atr_pct = (atr / max(1e-9, last_close)) * 100.0

    bullish_votes = 0
    bearish_votes = 0

    if st_dir == "UP":
        bullish_votes += 1
    else:
        bearish_votes += 1

    if last_close >= vwap:
        bullish_votes += 1
    else:
        bearish_votes += 1

    if last_close >= prev_close:
        bullish_votes += 1
    else:
        bearish_votes += 1

    if bullish_votes >= 2 and bullish_votes > bearish_votes:
        action = "CALL"
    elif bearish_votes >= 2 and bearish_votes > bullish_votes:
        action = "PUT"
    else:
        return {
            "pair": pair,
            "action": "SKIP",
            "score": 45,
            "confidence": 45,
            "reason": f"Mixed trend/VWAP signals (ST={st_dir}, Close={last_close:.5f}, VWAP={vwap:.5f})",
            "agents": {
                "trend_agent": 45,
                "momentum_agent": 45,
                "risk_agent": 50,
            },
        }

    # Agent 1: Trend & Structure (VWAP + SuperTrend) -> 0..40
    trend_score = 18
    if (action == "CALL" and st_dir == "UP") or (action == "PUT" and st_dir == "DOWN"):
        trend_score += 12
    if (action == "CALL" and last_close > vwap) or (action == "PUT" and last_close < vwap):
        trend_score += 10
    trend_score = min(40, trend_score)

    # Agent 2: Momentum & Timing (RSI) -> 0..35
    momentum_score = 15
    if action == "CALL":
        if 48 <= rsi <= 68:
            momentum_score += 20
        elif 40 <= rsi < 48 or 68 < rsi <= 74:
            momentum_score += 12
        else:
            momentum_score += 4
    else:
        if 32 <= rsi <= 52:
            momentum_score += 20
        elif 26 <= rsi < 32 or 52 < rsi <= 60:
            momentum_score += 12
        else:
            momentum_score += 4
    momentum_score = min(35, momentum_score)

    # Agent 3: Risk & Volatility Guard -> 0..25
    risk_score = 15
    if 0.015 <= atr_pct <= 0.35:
        risk_score += 10
    elif atr_pct > 0.60:
        risk_score -= 8
    if mg_step >= 3:
        risk_score -= 3
    risk_score = max(0, min(25, risk_score))

    total_score = max(0, min(100, int(round(trend_score + momentum_score + risk_score))))
    confidence = min(95, max(50, total_score))

    reason = (
        f"ST={st_dir} ({st_line:.5f}), VWAP={vwap:.5f}, RSI={rsi:.1f}, ATR%={atr_pct:.3f}% "
        f"[T:{trend_score}/40, M:{momentum_score}/35, R:{risk_score}/25]"
    )

    return {
        "pair": pair,
        "action": action,
        "score": total_score,
        "confidence": confidence,
        "reason": reason,
        "agents": {
            "trend_agent": trend_score,
            "momentum_agent": momentum_score,
            "risk_agent": risk_score,
        },
    }


def generate_sample_candles(
    count: int = 300,
    start_price: float = 1.0850,
    seed: int = 42,
) -> list[dict]:
    """
    Creates realistic-looking synthetic OHLCV candles when no external
    candle file/CSV is available yet (for logic/backtest dry runs only).
    """
    rng = random.Random(seed)
    candles: list[dict] = []
    price = float(start_price)

    for i in range(count):
        wave = math.sin(i / 18.0) * 0.0004
        drift = rng.gauss(0.0, 0.00045) + wave
        open_p = price
        close_p = max(0.0001, open_p + drift)
        wick_up = abs(rng.gauss(0.0, 0.00025))
        wick_dn = abs(rng.gauss(0.0, 0.00025))
        high_p = max(open_p, close_p) + wick_up
        low_p = max(0.0001, min(open_p, close_p) - wick_dn)
        vol = round(rng.uniform(250.0, 1200.0), 2)
        candles.append(
            {
                "open": round(open_p, 6),
                "high": round(high_p, 6),
                "low": round(low_p, 6),
                "close": round(close_p, 6),
                "volume": vol,
            }
        )
        price = close_p

    return candles


def run_backtest(
    pair: str = "EUR/USD OTC",
    candles: list[dict] | None = None,
    payout_rate: float = 0.82,
    min_score: int = 75,
    start_equity: float = 200.0,
    base_stake: float = 2.0,
    multiplier: float = 2.0,
    max_mg_steps: int = 8,
    lookback: int = 20,
) -> dict[str, Any]:
    if candles is None:
        candles = generate_sample_candles(count=300, start_price=1.0850, seed=42)

    equity = float(start_equity)
    peak_equity = float(start_equity)
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    mg_step = 0
    max_mg_reached = 0
    wins = 0
    losses = 0

    for i in range(lookback, len(candles) - 1):
        if equity <= 0:
            break
        window = candles[i - lookback : i + 1]
        cur_close = float(candles[i]["close"])
        next_close = float(candles[i + 1]["close"])

        sig = evaluate_multi_agent_setup(pair=pair, candles=window, mg_step=mg_step)
        if sig["action"] not in ("CALL", "PUT") or sig["score"] < min_score:
            continue

        stake = round(min(equity, base_stake * (multiplier ** mg_step)), 2)
        if stake <= 0:
            break

        won = (sig["action"] == "CALL" and next_close > cur_close) or (
            sig["action"] == "PUT" and next_close < cur_close
        )
        pnl = round(stake * payout_rate, 2) if won else round(-stake, 2)
        equity = round(max(0.0, equity + pnl), 2)

        if equity > peak_equity:
            peak_equity = equity
        dd_usd = round(max(0.0, peak_equity - equity), 2)
        if dd_usd > max_dd_usd:
            max_dd_usd = dd_usd
        if peak_equity > 0:
            dd_pct = round((dd_usd / peak_equity) * 100.0, 2)
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct

        if won:
            wins += 1
            mg_step = 0
        else:
            losses += 1
            max_mg_reached = max(max_mg_reached, mg_step)
            mg_step = (mg_step + 1) if mg_step < max_mg_steps else 0

    total = wins + losses
    win_rate = round((wins / total) * 100.0, 2) if total > 0 else 0.0

    return {
        "pair": pair,
        "start_equity": start_equity,
        "end_equity": equity,
        "net_pnl": round(equity - start_equity, 2),
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate,
        "max_drawdown_usd": max_dd_usd,
        "max_drawdown_pct": max_dd_pct,
        "max_mg_step_reached": max_mg_reached,
    }
