class RiskGuard:
    def __init__(
        self,
        stake_usd: float = 5.0,
        max_daily_loss_usd: float = 20.0,
        max_consecutive_losses: int = 3,
    ):
        self.stake_usd = stake_usd
        self.max_daily_loss_usd = max_daily_loss_usd
        self.max_consecutive_losses = max_consecutive_losses
        self.consecutive_losses = 0
        self.daily_pnl = 0.0
        self.halted = False
        self.halt_reason = ""

    def can_trade(self) -> tuple[bool, str]:
        if self.halted:
            return False, self.halt_reason or "Risk guard halted"
        if self.daily_pnl <= -abs(self.max_daily_loss_usd):
            self.halted = True
            self.halt_reason = f"Daily loss limit hit ({self.daily_pnl:+.2f}$)"
            return False, self.halt_reason
        if self.consecutive_losses >= self.max_consecutive_losses:
            self.halted = True
            self.halt_reason = f"{self.consecutive_losses} consecutive losses hit"
            return False, self.halt_reason
        return True, "OK"

    def record_outcome(self, pnl_usd: float):
        self.daily_pnl = round(self.daily_pnl + pnl_usd, 2)
        if pnl_usd < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0
        self.can_trade()

    def reset_halt(self):
        self.halted = False
        self.halt_reason = ""
        self.consecutive_losses = 0
