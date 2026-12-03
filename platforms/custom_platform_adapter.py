from core.signal_engine import generate_mock_candles
from platforms.base_adapter import BasePlatformAdapter


class CustomPlatformAdapter(BasePlatformAdapter):
    name = "other_platform"

    def get_candidate_pairs(self) -> dict[str, list[float]]:
        return {
            "PAIR_A": generate_mock_candles(100.0, bias=0.04, count=20),
            "PAIR_B": generate_mock_candles(50.0, bias=-0.02, count=20),
        }

    def execute_order(self, pair: str, direction: str, stake_usd: float, expiry_sec: int, auto_mode: bool) -> dict:
        return {
            "platform": self.name,
            "mode": "AUTO-DEMO" if auto_mode else "SIGNAL-DEMO",
            "pair": pair,
            "direction": direction,
            "stake_usd": stake_usd,
            "expiry_sec": expiry_sec,
            "result": "WIN",
            "pnl_usd": round(stake_usd * 0.8, 2),
        }

    def info(self) -> str:
        return "Custom Platform Adapter | Ready to wire another broker/exchange"
