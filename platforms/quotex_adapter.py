import random
from core.signal_engine import generate_mock_candles
from platforms.base_adapter import BasePlatformAdapter


class QuotexAdapter(BasePlatformAdapter):
    name = "quotex"

    def __init__(self, payout_rate: float = 0.82):
        self.payout_rate = payout_rate
        self._pairs = {
            "EUR/USD OTC": 1.0842,
            "GBP/USD OTC": 1.2715,
            "USD/JPY OTC": 149.85,
            "AUD/CAD OTC": 0.9012,
            "BTC/USD OTC": 96420.0,
        }

    def get_candidate_pairs(self) -> dict[str, list[float]]:
        out = {}
        for pair, px in self._pairs.items():
            bias = random.choice([-0.0003, 0.0, 0.0003]) * px
            candles = generate_mock_candles(px, bias=bias, count=20)
            self._pairs[pair] = candles[-1]
            out[pair] = candles
        return out

    def execute_order(self, pair: str, direction: str, stake_usd: float, expiry_sec: int, auto_mode: bool) -> dict:
        # Demo / paper execution mode (safe before wiring live bridge)
        won = random.random() < 0.56
        pnl = round(stake_usd * self.payout_rate, 2) if won else round(-stake_usd, 2)
        mode_label = "AUTO-DEMO" if auto_mode else "SIGNAL-DEMO"
        return {
            "platform": self.name,
            "mode": mode_label,
            "pair": pair,
            "direction": direction,
            "stake_usd": stake_usd,
            "expiry_sec": expiry_sec,
            "result": "WIN" if won else "LOSS",
            "pnl_usd": pnl,
        }

    def info(self) -> str:
        return f"Quotex Adapter | Payout: {int(self.payout_rate*100)}% | Pairs: {len(self._pairs)} | Mode: Safe Demo/Bridge-Ready"
