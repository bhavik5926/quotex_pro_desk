from abc import ABC, abstractmethod


class BasePlatformAdapter(ABC):
    name: str = "base"

    @abstractmethod
    def get_candidate_pairs(self) -> dict[str, list[float]]:
        """Returns {pair_name: [recent_close_prices]}"""
        raise NotImplementedError

    @abstractmethod
    def execute_order(self, pair: str, direction: str, stake_usd: float, expiry_sec: int, auto_mode: bool) -> dict:
        """Executes or simulates order and returns outcome dict."""
        raise NotImplementedError

    @abstractmethod
    def info(self) -> str:
        raise NotImplementedError
