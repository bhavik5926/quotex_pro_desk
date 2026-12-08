import json
import os
import threading
import time
from dataclasses import dataclass, asdict, field
from typing import Callable, Dict, List, Optional, Tuple
from flask import Flask, jsonify

# ==========================================
# 1. CONFIGURATION (2.25x + Win-Rate Plan)
# ==========================================
MIN_SCORE = 85                 # Target 83-85+ range (85 for higher win-rate quality)
DEEP_MG_EXTRA_SCORE = 1        # Require +1 higher score when MG step >= 3

ALLOWED_PAIRS = [
    "BTC/USD OTC",
    "EUR/USD OTC",
]
OPTIONAL_FALLBACK_PAIRS = [
    "AUD/CAD OTC",
]
ALLOWED_TIMEFRAMES = ["1M", "3M"]

BASE_STAKE = 2.0               # Base stake ($)
MG_MULTIPLIER = 2.25           # 2.25x progression so wins don't stay ~$10 behind
PAYOUT_RATE = 0.82             # ~82% payout
MAX_DIAGNOSTIC_MG_STEP = 8     # Diagnostic up to 8 steps

CONSECUTIVE_LOSS_COOLDOWN = 2  # Pause after 2 consecutive losses
COOLDOWN_CYCLES = 1
PAIR_LOSS_STREAK_LIMIT = 2     # Cooldown a specific pair after 2 losses in a row
PAIR_COOLDOWN_CYCLES = 2
MAX_STAKE_EQUITY_RATIO = 0.35  # Balance safety cap (no max equity drawdown stop)

DEFAULT_START_EQUITY = 200.0
STATE_FILE = "bot_runtime_state.json"


# ==========================================
# 2. PERSISTENT STATE (Resume After Sleep)
# ==========================================
@dataclass
class BotState:
    equity: float = DEFAULT_START_EQUITY
    mg_step: int = 0
    cum_loss: float = 0.0
    consecutive_losses: int = 0
    cooldown_remaining: int = 0
    pair_losses: Dict[str, int] = field(default_factory=dict)
    pair_cooldowns: Dict[str, int] = field(default_factory=dict)
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    last_updated: float = 0.0


class StateManager:
    def __init__(
        self,
        state_path: str = STATE_FILE,
        sheet_loader: Optional[Callable[[], Optional[Dict]]] = None,
        sheet_saver: Optional[Callable[[Dict], None]] = None,
    ):
        self.state_path = state_path
        self.sheet_loader = sheet_loader
        self.sheet_saver = sheet_saver
        self.lock = threading.Lock()
        self.state = self._load_initial_state()

    def _load_initial_state(self) -> BotState:
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                st = BotState(
                    equity=float(data.get("equity", DEFAULT_START_EQUITY)),
                    mg_step=int(data.get("mg_step", 0)),
                    cum_loss=float(data.get("cum_loss", 0.0)),
                    consecutive_losses=int(data.get("consecutive_losses", 0)),
                    cooldown_remaining=int(data.get("cooldown_remaining", 0)),
                    pair_losses=dict(data.get("pair_losses", {})),
                    pair_cooldowns=dict(data.get("pair_cooldowns", {})),
                    total_trades=int(data.get("total_trades", 0)),
                    wins=int(data.get("wins", 0)),
                    losses=int(data.get("losses", 0)),
                    last_updated=float(data.get("last_updated", time.time())),
                )
                if st.equity <= 0:
                    st.equity = DEFAULT_START_EQUITY
                return st
            except Exception as e:
                print(f"[StateManager] JSON load fallback: {e}")

        if self.sheet_loader:
            try:
                ext = self.sheet_loader()
                if ext and "equity" in ext and float(ext["equity"]) > 0:
                    return BotState(
                        equity=float(ext["equity"]),
                        mg_step=int(ext.get("mg_step", 0)),
                        cum_loss=float(ext.get("cum_loss", 0.0)),
                        consecutive_losses=int(ext.get("consecutive_losses", 0)),
                        cooldown_remaining=int(ext.get("cooldown_remaining", 0)),
                        pair_losses=dict(ext.get("pair_losses", {})),
                        pair_cooldowns=dict(ext.get("pair_cooldowns", {})),
                        total_trades=int(ext.get("total_trades", 0)),
                        wins=int(ext.get("wins", 0)),
                        losses=int(ext.get("losses", 0)),
                        last_updated=time.time(),
                    )
            except Exception as e:
                print(f"[StateManager] Sheet load fallback: {e}")

        return BotState(equity=DEFAULT_START_EQUITY, last_updated=time.time())

    def save(self) -> None:
        with self.lock:
            self.state.last_updated = time.time()
            payload = asdict(self.state)
            tmp_path = f"{self.state_path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_path, self.state_path)

            if self.sheet_saver:
                try:
                    self.sheet_saver(payload)
                except Exception as e:
                    print(f"[StateManager] Sheet save warning: {e}")


# ==========================================
# 3. FILTERS & 2.25x STAKE CALCULATOR
# ==========================================
def tick_pair_cooldowns(state: BotState) -> None:
    expired = []
    for p, rem in state.pair_cooldowns.items():
        if rem <= 1:
            expired.append(p)
        else:
            state.pair_cooldowns[p] = rem - 1
    for p in expired:
        del state.pair_cooldowns[p]


def is_signal_valid(
    state: BotState,
    pair: str,
    timeframe: str,
    score: float,
    allow_fallback_pair: bool = False,
) -> Tuple[bool, str]:
    tf_norm = timeframe.upper().strip()
    if tf_norm not in [t.upper() for t in ALLOWED_TIMEFRAMES]:
        return False, f"Timeframe {timeframe} not allowed"

    if state.pair_cooldowns.get(pair, 0) > 0:
        return False, f"Pair {pair} in cooldown ({state.pair_cooldowns[pair]} left)"

    valid_pairs = list(ALLOWED_PAIRS)
    if allow_fallback_pair:
        valid_pairs.extend(OPTIONAL_FALLBACK_PAIRS)

    if pair not in valid_pairs:
        return False, f"Pair {pair} not in preferred list"

    required_score = MIN_SCORE + (DEEP_MG_EXTRA_SCORE if state.mg_step >= 3 else 0)
    if score < required_score:
        return False, f"Score {score} < required {required_score}"

    return True, "OK"


def calculate_mg_225_stake(
    equity: float,
    mg_step: int,
    base_stake: float = BASE_STAKE,
    multiplier: float = MG_MULTIPLIER,
) -> Tuple[float, bool]:
    step = max(0, mg_step)
    raw_stake = round(base_stake * (multiplier ** step), 2)

    max_allowed = round(max(1.0, equity * MAX_STAKE_EQUITY_RATIO), 2)
    capped = False

    if raw_stake > max_allowed:
        raw_stake = max_allowed
        capped = True

    if raw_stake > equity:
        raw_stake = round(max(0.0, equity), 2)
        capped = True

    return raw_stake, capped


# ==========================================
# 4. TRADE OUTCOME & LOOP CONTROLLER
# ==========================================
class TradingEngine:
    def __init__(
        self,
        state_mgr: StateManager,
        notify_tg: Optional[Callable[[str], None]] = None,
        log_trade: Optional[Callable[[Dict], None]] = None,
    ):
        self.state_mgr = state_mgr
        self.notify_tg = notify_tg or (lambda msg: print("[TG]", msg))
        self.log_trade = log_trade or (lambda row: None)
        self.running = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def get_next_trade_plan(self, signal: Dict) -> Optional[Dict]:
        st = self.state_mgr.state
        tick_pair_cooldowns(st)

        if st.cooldown_remaining > 0:
            st.cooldown_remaining -= 1
            self.state_mgr.save()
            return None

        ok, _ = is_signal_valid(
            state=st,
            pair=signal.get("pair", ""),
            timeframe=signal.get("timeframe", ""),
            score=float(signal.get("score", 0)),
            allow_fallback_pair=False,
        )
        if not ok:
            self.state_mgr.save()
            return None

        stake, capped = calculate_mg_225_stake(
            equity=st.equity,
            mg_step=st.mg_step,
        )
        if stake <= 0:
            return None

        self.state_mgr.save()
        return {
            "pair": signal["pair"],
            "timeframe": signal["timeframe"].upper(),
            "direction": signal["direction"].upper(),
            "score": signal["score"],
            "mg_step": st.mg_step,
            "stake": stake,
            "capped_by_equity": capped,
            "equity_before": st.equity,
        }

    def record_result(self, plan: Dict, is_win: bool, actual_payout: Optional[float] = None) -> Dict:
        st = self.state_mgr.state
        stake = float(plan["stake"])
        pair = plan["pair"]
        payout_mult = actual_payout if actual_payout is not None else PAYOUT_RATE

        if is_win:
            pnl = round(stake * payout_mult, 2)
            st.equity = round(st.equity + pnl, 2)
            st.wins += 1
            st.mg_step = 0
            st.cum_loss = 0.0
            st.consecutive_losses = 0
            st.pair_losses[pair] = 0
            result_str = "WIN"
        else:
            pnl = round(-stake, 2)
            st.equity = round(max(0.0, st.equity + pnl), 2)
            st.losses += 1
            st.consecutive_losses += 1
            st.cum_loss = round(st.cum_loss + stake, 2)

            p_loss = st.pair_losses.get(pair, 0) + 1
            if p_loss >= PAIR_LOSS_STREAK_LIMIT:
                st.pair_cooldowns[pair] = PAIR_COOLDOWN_CYCLES
                st.pair_losses[pair] = 0
            else:
                st.pair_losses[pair] = p_loss

            if st.mg_step + 1 > MAX_DIAGNOSTIC_MG_STEP:
                st.mg_step = 0
                st.cum_loss = 0.0
            else:
                st.mg_step += 1

            if st.consecutive_losses >= CONSECUTIVE_LOSS_COOLDOWN:
                st.cooldown_remaining = COOLDOWN_CYCLES
                st.consecutive_losses = 0

            result_str = "LOSS"

        st.total_trades += 1
        self.state_mgr.save()

        record = {
            "pair": pair,
            "timeframe": plan["timeframe"],
            "direction": plan["direction"],
            "score": plan["score"],
            "mg_step_used": plan["mg_step"],
            "stake": stake,
            "result": result_str,
            "pnl": pnl,
            "equity": st.equity,
            "next_mg_step": st.mg_step,
            "cum_loss": st.cum_loss,
            "cooldown_remaining": st.cooldown_remaining,
        }
        self.log_trade(record)
        return record

    def start_loop(
        self,
        fetch_signal_fn: Callable[[], Optional[Dict]],
        execute_trade_fn: Callable[[Dict], bool],
        poll_interval_sec: int = 15,
    ) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self.running = True
        st = self.state_mgr.state
        self.notify_tg(
            f"ENGINE STARTED (2.25x | Resumed)\n"
            f"Equity: ${st.equity:.2f} | MG Step: {st.mg_step} | CumLoss: ${st.cum_loss:.2f}\n"
            f"Pairs: {ALLOWED_PAIRS} | TFs: {ALLOWED_TIMEFRAMES} | MinScore: {MIN_SCORE}"
        )

        def _worker():
            while not self._stop_event.is_set():
                try:
                    sig = fetch_signal_fn()
                    if sig:
                        plan = self.get_next_trade_plan(sig)
                        if plan:
                            won = execute_trade_fn(plan)
                            rec = self.record_result(plan, is_win=won)
                            self.notify_tg(
                                f"{rec['result']} | {rec['pair']} ({rec['timeframe']}) {rec['direction']} "
                                f"Score:{rec['score']} MG:{rec['mg_step_used']} Stake:${rec['stake']:.2f} "
                                f"PnL:{rec['pnl']:+.2f} | Eq:${rec['equity']:.2f}"
                            )
                except Exception as exc:
                    print(f"[TradingEngine Loop Error] {exc}")
                self._stop_event.wait(poll_interval_sec)
            self.running = False

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()

    def stop_loop(self) -> None:
        self._stop_event.set()
        self.running = False


# ==========================================
# 5. ANTI-SLEEP /HEALTH ENDPOINT (UptimeRobot)
# ==========================================
app = Flask(__name__)
_state_manager_ref: Optional[StateManager] = None
_engine_ref: Optional[TradingEngine] = None


def attach_health_app(state_mgr: StateManager, engine: TradingEngine) -> Flask:
    global _state_manager_ref, _engine_ref
    _state_manager_ref = state_mgr
    _engine_ref = engine
    return app


@app.route("/health", methods=["GET"])
@app.route("/", methods=["GET"])
def health_check():
    st = _state_manager_ref.state if _state_manager_ref else None
    return jsonify({
        "status": "ok",
        "multiplier": MG_MULTIPLIER,
        "running": bool(_engine_ref.running) if _engine_ref else False,
        "equity": st.equity if st else None,
        "mg_step": st.mg_step if st else None,
        "timestamp": time.time(),
    }), 200
