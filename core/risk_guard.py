class RiskGuard:
    def __init__(
        self,
        base_stake_usd: float = 2.0,
        martingale_multiplier: float = 2.0,
        max_martingale_steps: int = 5,
        max_daily_loss_usd: float = 200.0,
        halt_on_consecutive_losses: bool = False,
        max_consecutive_losses: int = 3,
    ):
        self.base_stake_usd = round(float(base_stake_usd), 2)
        self.stake_usd = self.base_stake_usd
        self.martingale_multiplier = float(martingale_multiplier)
        self.max_martingale_steps = int(max_martingale_steps)
        self.max_daily_loss_usd = float(max_daily_loss_usd)
        self.halt_on_consecutive_losses = bool(halt_on_consecutive_losses)
        self.max_consecutive_losses = int(max_consecutive_losses)

        self.martingale_step = 0
        self.consecutive_losses = 0
        self.consecutive_wins = 0
        self.daily_pnl = 0.0
        self.halted = False
        self.halt_reason = ""

    def next_stake(self, current_bankroll: float) -> float:
        if current_bankroll <= 0:
            return 0.0
        raw_stake = self.base_stake_usd * (self.martingale_multiplier ** self.martingale_step)
        rounded = round(raw_stake, 2)
        # Never exceed available bankroll
        return round(min(rounded, current_bankroll), 2)

    def can_trade(self, current_bankroll: float = 200.0) -> tuple[bool, str]:
        if current_bankroll <= 0:
            return False, "Account balance $0.00 (wiped out)"
        if self.halted:
            return False, self.halt_reason or "Risk guard halted"
        if self.max_daily_loss_usd > 0 and self.daily_pnl <= -abs(self.max_daily_loss_usd):
            self.halted = True
            self.halt_reason = f"Daily loss limit hit ({self.daily_pnl:+.2f}$)"
            return False, self.halt_reason
        if self.halt_on_consecutive_losses and self.consecutive_losses >= self.max_consecutive_losses:
            self.halted = True
            self.halt_reason = f"{self.consecutive_losses} consecutive losses hit"
            return False, self.halt_reason
        return True, "OK"

    def record_outcome(self, pnl_usd: float, current_bankroll: float = 200.0):
        self.daily_pnl = round(self.daily_pnl + pnl_usd, 2)
        if pnl_usd > 0:
            # Win (either base or martingale recovery) -> reset back to regular base stake
            self.consecutive_wins += 1
            self.consecutive_losses = 0
            self.martingale_step = 0
        elif pnl_usd < 0:
            # Loss -> advance martingale step (up to max_martingale_steps, then reset to base)
            self.consecutive_losses += 1
            self.consecutive_wins = 0
            if self.martingale_step < self.max_martingale_steps:
                self.martingale_step += 1
            else:
                self.martingale_step = 0
        self.stake_usd = self.next_stake(current_bankroll)
        self.can_trade(current_bankroll)

    def reset_halt(self, current_bankroll: float = 200.0):
        self.halted = False
        self.halt_reason = ""
        self.consecutive_losses = 0
        self.martingale_step = 0
        self.stake_usd = self.next_stake(current_bankroll)
