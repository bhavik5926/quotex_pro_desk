import math
import os
import time
from typing import Any
import requests
from core.gsheet_logger import push_to_gsheet
from core.multi_agent_engine import evaluate_multi_agent_setup, generate_sample_candles
from core.pro_analyst import analyze_top_setup
from core.risk_guard import RiskGuard
from core.signal_engine import rank_pairs_by_score
from platforms.custom_platform_adapter import CustomPlatformAdapter
from platforms.quotex_adapter import QuotexAdapter


class ProMenuDesk:
    VALID_TIMEFRAMES = ("1M", "3M", "5M", "15M")
    SCORE_PRESETS = (80, 82, 83, 86, 90)
    MG_STEP_PRESETS = (2, 3, 4)
    MG_MULT_PRESETS = (1.5, 2.0, 2.2)
    DEFAULT_MIN_SCORE = 84

    def __init__(self, min_score: int | None = None):
        self.token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        self.default_chat_id = (os.getenv("TG_CHAT_ID") or "").strip()
        env_score = os.getenv("MIN_SCORE_TO_TRADE")
        resolved_score = (
            min_score
            if min_score is not None
            else (int(env_score) if env_score and env_score.strip().isdigit() else self.DEFAULT_MIN_SCORE)
        )
        self.min_score = max(40, min(98, int(resolved_score)))

        self.adapters = {
            "quotex": QuotexAdapter(),
            "other": CustomPlatformAdapter(),
        }
        self.active_platform_key = "quotex"
        self.timeframe = "3M"
        self.auto_mode = False

        self.bankroll = 200.0
        self.session_start_bankroll = 200.0
        self.peak_bankroll = 200.0
        self.max_drawdown_usd = 0.0
        self.max_drawdown_pct = 0.0
        self.total_trades = 0
        self.win_count = 0
        self.loss_count = 0

        # TP / SL Controls (None = OFF)
        self.take_profit_usd: float | None = 500.0
        self.stop_loss_usd: float | None = 150.0
        self.awaiting_input: str | None = None

        # Cooldowns to prevent chop/revenge clustering
        self.loss_cooldown_sec = 90
        self.last_loss_ts = 0.0
        self.pair_loss_streaks: dict[str, int] = {}
        self.pair_cooldown_until: dict[str, float] = {}

        self.guard = RiskGuard(
            base_stake_usd=2.0,
            martingale_multiplier=2.0,
            max_martingale_steps=3,
            max_daily_loss_usd=150.0,
            halt_on_consecutive_losses=False,
            max_consecutive_losses=3,
        )
        self.recent_trades: list[dict] = []
        self.last_detail_card = "Abhi koi scan detail nahi hai."
        self.offset = 0

    @property
    def adapter(self):
        return self.adapters[self.active_platform_key]

    @property
    def win_rate_pct(self) -> float:
        if self.total_trades <= 0:
            return 0.0
        return round((self.win_count / self.total_trades) * 100.0, 2)

    @property
    def session_pnl(self) -> float:
        return round(self.bankroll - self.session_start_bankroll, 2)

    def _sync_guard_stake(self):
        step = int(getattr(self.guard, "martingale_step", 0) or 0)
        max_steps = int(getattr(self.guard, "max_martingale_steps", 3) or 3)
        mult = float(getattr(self.guard, "martingale_multiplier", 2.0) or 2.0)
        base = float(getattr(self.guard, "base_stake_usd", 2.0) or 2.0)

        if step > max_steps:
            self.guard.martingale_step = 0
            step = 0

        if step <= 0:
            self.guard.stake_usd = round(base, 2)
        else:
            self.guard.stake_usd = round(base * (mult ** step), 2)

    def _set_mg_steps(self, steps: int) -> int:
        clamped = max(0, min(10, int(steps)))
        self.guard.max_martingale_steps = clamped
        self._sync_guard_stake()
        return clamped

    def _set_mg_mult(self, mult: float) -> float:
        clamped = round(max(1.0, min(5.0, float(mult))), 2)
        self.guard.martingale_multiplier = clamped
        self._sync_guard_stake()
        return clamped

    def _update_equity_stats(self, result: str, pnl_usd: float, pair_name: str = ""):
        self.total_trades += 1
        if str(result).upper() == "WIN" or pnl_usd > 0:
            self.win_count += 1
            if pair_name:
                self.pair_loss_streaks[pair_name] = 0
        elif str(result).upper() == "LOSS" or pnl_usd < 0:
            self.loss_count += 1
            self.last_loss_ts = time.time()
            if pair_name:
                streak = self.pair_loss_streaks.get(pair_name, 0) + 1
                self.pair_loss_streaks[pair_name] = streak
                if streak >= 2:
                    self.pair_cooldown_until[pair_name] = time.time() + 300  # 5-min cooldown on pair

        if self.bankroll > self.peak_bankroll:
            self.peak_bankroll = round(self.bankroll, 2)

        dd_usd = round(max(0.0, self.peak_bankroll - self.bankroll), 2)
        if dd_usd > self.max_drawdown_usd:
            self.max_drawdown_usd = dd_usd

        if self.peak_bankroll > 0:
            dd_pct = round((dd_usd / self.peak_bankroll) * 100.0, 2)
            if dd_pct > self.max_drawdown_pct:
                self.max_drawdown_pct = dd_pct

    def _check_tp_sl(self, next_stake: float = 0.0) -> tuple[bool, str]:
        pnl = self.session_pnl
        if self.take_profit_usd is not None and pnl >= self.take_profit_usd:
            return True, f"🎯 TAKE PROFIT HIT! Session PnL: {pnl:+.2f}$ (Target: +${self.take_profit_usd:.2f})"
        if self.stop_loss_usd is not None:
            if pnl <= -abs(self.stop_loss_usd):
                return True, f"🛑 STOP LOSS HIT! Session PnL: {pnl:+.2f}$ (Limit: -${self.stop_loss_usd:.2f})"
            if next_stake > 0 and (pnl - next_stake) < -abs(self.stop_loss_usd):
                return (
                    True,
                    f"🛡️ SL GUARD TRIGGERED! Next stake (${next_stake:.2f}) SL limit (-${self.stop_loss_usd:.2f}) tod dega. Current PnL: {pnl:+.2f}$",
                )
        return False, ""

    @staticmethod
    def _calc_ema(values: list[float], period: int) -> float:
        if not values:
            return 0.0
        k = 2.0 / (period + 1)
        ema = values[0]
        for v in values[1:]:
            ema = (v * k) + (ema * (1.0 - k))
        return ema

    @staticmethod
    def _calc_rsi(closes: list[float], period: int = 14) -> float:
        if len(closes) < period + 1:
            return 50.0
        gains = []
        losses = []
        for i in range(-period, 0):
            diff = closes[i] - closes[i - 1]
            gains.append(max(0.0, diff))
            losses.append(max(0.0, -diff))
        avg_gain = sum(gains) / period
        avg_loss = sum(losses) / period
        if avg_loss == 0:
            return 100.0 if avg_gain > 0 else 50.0
        rs = avg_gain / avg_loss
        return round(100.0 - (100.0 / (1.0 + rs)), 2)

    def _analyze_price_action_and_indicators(self, candles: list[dict]) -> dict:
        """
        Combines Price Action (S/R zones, Trend/EMA, Candle Psychology)
        with Confirmation Indicators (Bollinger Bands, EMA 9/21, RSI 14).
        """
        if not candles or len(candles) < 10:
            return {
                "pa_score": 65,
                "pa_direction": "SKIP",
                "trend": "UNKNOWN",
                "sr_note": "Insufficient candles",
                "candle_pattern": "NONE",
                "rsi": 50.0,
                "bb_pos": "MID",
                "summary": "Insufficient candle history",
            }

        opens = [float(c.get("open", c.get("o", 0.0))) for c in candles]
        highs = [float(c.get("high", c.get("h", 0.0))) for c in candles]
        lows = [float(c.get("low", c.get("l", 0.0))) for c in candles]
        closes = [float(c.get("close", c.get("c", 0.0))) for c in candles]

        last_o, last_h, last_l, last_c = opens[-1], highs[-1], lows[-1], closes[-1]
        prev_o, prev_h, prev_l, prev_c = opens[-2], highs[-2], lows[-2], closes[-2]

        # 1. Moving Averages (EMA 9 & EMA 21) -> Trend
        ema9 = self._calc_ema(closes[-25:], 9)
        ema21 = self._calc_ema(closes[-35:], 21)
        ema_spread = abs(ema9 - ema21)
        avg_range = max(1e-8, sum(highs[-15][i] - lows[-15][i] for i in range(min(15, len(highs)))) / min(15, len(highs)))

        if ema9 > ema21 and last_c > ema9 and ema_spread > avg_range * 0.12:
            trend = "UPTREND"
        elif ema9 < ema21 and last_c < ema9 and ema_spread > avg_range * 0.12:
            trend = "DOWNTREND"
        else:
            trend = "SIDEWAYS"

        # 2. Support & Resistance (last 24 completed candles)
        lookback_h = highs[-25:-1] if len(highs) >= 25 else highs[:-1]
        lookback_l = lows[-25:-1] if len(lows) >= 25 else lows[:-1]
        resistance = max(lookback_h) if lookback_h else last_h
        support = min(lookback_l) if lookback_l else last_l
        sr_span = max(1e-8, resistance - support)
        dist_to_res = (resistance - last_c) / sr_span
        dist_to_sup = (last_c - support) / sr_span

        near_support = dist_to_sup <= 0.16
        near_resistance = dist_to_res <= 0.16

        # 3. Candlestick Psychology (Engulfing, Rejection Wick, Momentum Body)
        body = abs(last_c - last_o)
        total_wick = max(1e-8, last_h - last_l)
        upper_wick = last_h - max(last_o, last_c)
        lower_wick = min(last_o, last_c) - last_l
        body_ratio = body / total_wick

        bullish_engulf = (
            prev_c < prev_o and last_c > last_o and last_c >= prev_o and last_o <= prev_c and body > abs(prev_c - prev_o)
        )
        bearish_engulf = (
            prev_c > prev_o and last_c < last_o and last_c <= prev_o and last_o >= prev_c and body > abs(prev_c - prev_o)
        )
        bullish_pin = lower_wick >= (body * 1.8) and upper_wick <= (body * 0.7) and total_wick >= avg_range * 0.5
        bearish_pin = upper_wick >= (body * 1.8) and lower_wick <= (body * 0.7) and total_wick >= avg_range * 0.5
        doji_chop = body_ratio < 0.18

        candle_pattern = "NEUTRAL"
        if bullish_engulf:
            candle_pattern = "BULL_ENGULF"
        elif bearish_engulf:
            candle_pattern = "BEAR_ENGULF"
        elif bullish_pin:
            candle_pattern = "BULL_REJECTION_WICK"
        elif bearish_pin:
            candle_pattern = "BEAR_REJECTION_WICK"
        elif doji_chop:
            candle_pattern = "DOJI_CHOP"
        elif last_c > last_o and body_ratio >= 0.55:
            candle_pattern = "BULL_MOMENTUM"
        elif last_c < last_o and body_ratio >= 0.55:
            candle_pattern = "BEAR_MOMENTUM"

        # 4. Bollinger Bands (20, 2)
        bb_slice = closes[-20:] if len(closes) >= 20 else closes
        sma20 = sum(bb_slice) / len(bb_slice)
        variance = sum((x - sma20) ** 2 for x in bb_slice) / len(bb_slice)
        std20 = math.sqrt(variance)
        bb_upper = sma20 + (2.0 * std20)
        bb_lower = sma20 - (2.0 * std20)
        bb_width = (bb_upper - bb_lower) / max(1e-8, sma20)
        bb_squeeze = bb_width < 0.0008

        if last_c >= bb_upper * 0.9995:
            bb_pos = "UPPER_BAND"
        elif last_c <= bb_lower * 1.0005:
            bb_pos = "LOWER_BAND"
        elif last_c > sma20:
            bb_pos = "UPPER_HALF"
        else:
            bb_pos = "LOWER_HALF"

        # 5. RSI (14)
        rsi = self._calc_rsi(closes, 14)

        # Score CALL vs PUT confluence
        call_pts = 50
        put_pts = 50

        if trend == "UPTREND":
            call_pts += 14
            put_pts -= 10
        elif trend == "DOWNTREND":
            put_pts += 14
            call_pts -= 10
        else:
            call_pts -= 6
            put_pts -= 6

        # S/R logic: bounce from S/R is good; buying right into resistance is bad
        if near_support:
            call_pts += 12
            put_pts -= 14
        if near_resistance:
            put_pts += 12
            call_pts -= 14

        # Candle psychology points
        if candle_pattern in ("BULL_ENGULF", "BULL_REJECTION_WICK"):
            call_pts += 14
            put_pts -= 10
        elif candle_pattern == "BULL_MOMENTUM":
            call_pts += 8
        elif candle_pattern in ("BEAR_ENGULF", "BEAR_REJECTION_WICK"):
            put_pts += 14
            call_pts -= 10
        elif candle_pattern == "BEAR_MOMENTUM":
            put_pts += 8
        elif candle_pattern == "DOJI_CHOP":
            call_pts -= 12
            put_pts -= 12

        # BB + RSI confluence
        if bb_pos == "LOWER_BAND" and rsi <= 34:
            call_pts += 12
        elif bb_pos == "UPPER_BAND" and rsi >= 66:
            put_pts += 12

        if trend == "UPTREND" and 48 <= rsi <= 68:
            call_pts += 8
        elif trend == "DOWNTREND" and 32 <= rsi <= 52:
            put_pts += 8

        # Avoid chasing extreme overbought/oversold in same direction
        if rsi >= 74:
            call_pts -= 14
        elif rsi <= 26:
            put_pts -= 14

        if bb_squeeze:
            call_pts -= 8
            put_pts -= 8

        if call_pts >= put_pts and call_pts >= 62:
            pa_dir = "CALL"
            pa_score = max(40, min(98, call_pts))
        elif put_pts > call_pts and put_pts >= 62:
            pa_dir = "PUT"
            pa_score = max(40, min(98, put_pts))
        else:
            pa_dir = "SKIP"
            pa_score = max(40, min(75, max(call_pts, put_pts)))

        sr_note = (
            "Near Support"
            if near_support
            else ("Near Resistance" if near_resistance else f"Mid-Zone ({int(dist_to_sup*100)}% S / {int(dist_to_res*100)}% R)")
        )
        summary = f"Trend:{trend} | SR:{sr_note} | Candle:{candle_pattern} | RSI:{rsi} | BB:{bb_pos}"
        return {
            "pa_score": pa_score,
            "pa_direction": pa_dir,
            "trend": trend,
            "sr_note": sr_note,
            "candle_pattern": candle_pattern,
            "rsi": rsi,
            "bb_pos": bb_pos,
            "summary": summary,
        }

    def _api(self, method: str, payload: dict) -> dict:
        if not self.token:
            return {}
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{self.token}/{method}",
                json=payload,
                timeout=12,
            )
            return r.json() if r.ok else {}
        except Exception as e:
            print(f"TG_API err ({method}): {e}", flush=True)
            return {}

    def main_menu_keyboard(self) -> dict:
        return {
            "keyboard": [
                [{"text": "🎯 Best Pair Scan"}, {"text": "📊 Pro Status"}],
                [{"text": "⏱ Timeframe"}, {"text": "🎚 Min Score"}],
                [{"text": "⚙️ MG Setup"}, {"text": "🎯 TP / SL"}],
                [{"text": "🤖 Auto Mode"}, {"text": "📈 Recent Trades"}],
                [{"text": "📄 Sheet Sync"}, {"text": "🌐 Platforms"}],
            ],
            "resize_keyboard": True,
            "is_persistent": True,
        }

    def timeframe_inline_keyboard(self) -> dict:
        row = []
        for tf in self.VALID_TIMEFRAMES:
            mark = "✅ " if tf == self.timeframe else ""
            row.append({"text": f"{mark}{tf}", "callback_data": f"set_tf:{tf}"})
        return {"inline_keyboard": [row]}

    def score_inline_keyboard(self) -> dict:
        preset_row = []
        for sc in self.SCORE_PRESETS:
            mark = "✅ " if sc == self.min_score else ""
            preset_row.append({"text": f"{mark}{sc}", "callback_data": f"set_score:{sc}"})
        return {
            "inline_keyboard": [
                preset_row,
                [{"text": "✏️ Custom Score (40-98)", "callback_data": "ask_score"}],
            ]
        }

    def mg_inline_keyboard(self) -> dict:
        cur_steps = int(getattr(self.guard, "max_martingale_steps", 3) or 3)
        cur_mult = float(getattr(self.guard, "martingale_multiplier", 2.0) or 2.0)

        step_row = []
        for st in self.MG_STEP_PRESETS:
            mark = "✅ " if st == cur_steps else ""
            step_row.append({"text": f"{mark}MG {st}", "callback_data": f"set_mg_steps:{st}"})

        mult_row = []
        for ml in self.MG_MULT_PRESETS:
            mark = "✅ " if abs(ml - cur_mult) < 1e-6 else ""
            mult_row.append({"text": f"{mark}{ml:g}x", "callback_data": f"set_mg_mult:{ml:g}"})

        return {
            "inline_keyboard": [
                step_row,
                mult_row,
                [
                    {"text": "✏️ Custom Steps", "callback_data": "ask_mg_steps"},
                    {"text": "✏️ Custom Mult", "callback_data": "ask_mg_mult"},
                ],
            ]
        }

    def tpsl_inline_keyboard(self) -> dict:
        return {
            "inline_keyboard": [
                [
                    {"text": "TP $500", "callback_data": "set_tp:500"},
                    {"text": "TP $1000", "callback_data": "set_tp:1000"},
                    {"text": "✏️ Custom TP", "callback_data": "ask_tp"},
                ],
                [
                    {"text": "SL $100", "callback_data": "set_sl:100"},
                    {"text": "SL $200", "callback_data": "set_sl:200"},
                    {"text": "✏️ Custom SL", "callback_data": "ask_sl"},
                ],
                [
                    {"text": "🔄 Reset Session PnL", "callback_data": "reset_session_pnl"},
                    {"text": "❌ TP/SL OFF", "callback_data": "tpsl_off"},
                ],
            ]
        }

    def send_with_menu(
        self,
        chat_id: str,
        text: str,
        with_detail_btn: bool = False,
        tf_picker: bool = False,
        score_picker: bool = False,
        mg_picker: bool = False,
        tpsl_picker: bool = False,
    ):
        target = str(chat_id or self.default_chat_id).strip()
        if not target:
            return
        payload = {
            "chat_id": target,
            "text": text,
            "reply_markup": self.main_menu_keyboard(),
        }
        if tf_picker:
            payload["reply_markup"] = self.timeframe_inline_keyboard()
        elif score_picker:
            payload["reply_markup"] = self.score_inline_keyboard()
        elif mg_picker:
            payload["reply_markup"] = self.mg_inline_keyboard()
        elif tpsl_picker:
            payload["reply_markup"] = self.tpsl_inline_keyboard()
        elif with_detail_btn:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": "🔍 Full Details", "callback_data": "show_details"}]
                ]
            }
        self._api("sendMessage", payload)

    def answer_callback(self, cb_id: str, text: str = ""):
        if cb_id:
            self._api("answerCallbackQuery", {"callback_query_id": cb_id, "text": text[:180]})

    def _extract_candles(self, pair_name: str, raw_info: Any) -> list[dict]:
        if isinstance(raw_info, dict):
            for key in ("candles", "ohlc", "history"):
                cand = raw_info.get(key)
                if isinstance(cand, list) and len(cand) >= 6:
                    return cand
        if hasattr(self.adapter, "get_candles"):
            try:
                cand = self.adapter.get_candles(pair_name, timeframe=self.timeframe)
                if isinstance(cand, list) and len(cand) >= 6:
                    return cand
            except TypeError:
                try:
                    cand = self.adapter.get_candles(pair_name)
                    if isinstance(cand, list) and len(cand) >= 6:
                        return cand
                except Exception:
                    pass
            except Exception:
                pass
        seed_val = sum(ord(ch) for ch in f"{pair_name}:{self.timeframe}:{self.total_trades // 5}")
        return generate_sample_candles(count=35, start_price=1.0850, seed=seed_val)

    def _get_ranked_pairs(self) -> list[dict]:
        if hasattr(self.adapter, "get_candidate_pairs"):
            try:
                pairs_data = self.adapter.get_candidate_pairs(timeframe=self.timeframe)
            except TypeError:
                pairs_data = self.adapter.get_candidate_pairs()
        else:
            pairs_data = {}

        base_ranked = rank_pairs_by_score(pairs_data)
        raw_map = pairs_data if isinstance(pairs_data, dict) else {}
        now_ts = time.time()

        enriched: list[dict] = []
        for item in base_ranked:
            pair_name = str(item.get("pair", ""))
            # Skip pair temporarily if it hit 2 consecutive losses
            if self.pair_cooldown_until.get(pair_name, 0.0) > now_ts:
                continue

            raw_info = raw_map.get(pair_name, item)
            candles = self._extract_candles(pair_name, raw_info)
            ma = evaluate_multi_agent_setup(
                pair=pair_name,
                candles=candles,
                mg_step=self.guard.martingale_step,
            )
            pa = self._analyze_price_action_and_indicators(candles)

            base_score = int(item.get("score", 0))
            ma_score = int(ma.get("score", base_score))
            pa_score = int(pa.get("pa_score", ma_score))

            # Blend: 45% Multi-Agent + 35% Price Action/Indicators + 20% Base Quant
            if base_score > 0:
                combined_score = int(round((ma_score * 0.45) + (pa_score * 0.35) + (base_score * 0.20)))
            else:
                combined_score = int(round((ma_score * 0.55) + (pa_score * 0.45)))

            action = ma.get("action") if ma.get("action") in ("CALL", "PUT") else item.get("direction", "SKIP")
            pa_dir = pa.get("pa_direction", "SKIP")

            # Confluence penalties if Price Action or Base engine contradicts direction
            if pa_dir in ("CALL", "PUT") and action in ("CALL", "PUT") and pa_dir != action:
                combined_score -= 10
            elif pa_dir == "SKIP":
                combined_score -= 6

            if (
                base_score > 0
                and item.get("direction") in ("CALL", "PUT")
                and action in ("CALL", "PUT")
                and item.get("direction") != action
            ):
                combined_score -= 6

            combined_score = max(35, min(98, combined_score))
            reason_txt = f"{pa['summary']} | {ma.get('reason') or item.get('reason', '')}"

            enriched.append(
                {
                    **item,
                    "pair": pair_name,
                    "score": combined_score,
                    "ma_score": ma_score,
                    "pa_score": pa_score,
                    "pa_summary": pa["summary"],
                    "direction": action,
                    "reason": reason_txt,
                    "agents": ma.get("agents", {}),
                }
            )

        enriched.sort(key=lambda x: int(x.get("score", 0)), reverse=True)
        return enriched

    def _get_expiry_sec(self, ai_dec: dict) -> int:
        tf_meta = (
            self.adapter.get_timeframe_meta(self.timeframe)
            if hasattr(self.adapter, "get_timeframe_meta")
            else {"expiry_sec": 180}
        )
        default_exp = {"1M": 60, "3M": 180, "5M": 300, "15M": 900}.get(self.timeframe, 180)
        return int(ai_dec.get("expiry_sec") or tf_meta.get("expiry_sec") or default_exp)

    def _execute_and_log(self, top: dict, ai_dec: dict, expiry_sec: int, trigger: str, chat_id: str):
        stake_used = self.guard.next_stake(self.bankroll)
        if stake_used <= 0:
            self.auto_mode = False
            self.send_with_menu(chat_id, "💀 Equity $0.00 ho gaya hai! Trading stop.")
            return

        hit, hit_msg = self._check_tp_sl(next_stake=stake_used)
        if hit:
            self.auto_mode = False
            self.send_with_menu(chat_id, f"{hit_msg}\n🤖 Auto Mode OFF kar diya gaya hai.")
            return

        chosen_action = ai_dec.get("action") if ai_dec.get("action") in ("CALL", "PUT") else top.get("direction", "CALL")

        try:
            trade = self.adapter.execute_order(
                pair=top["pair"],
                direction=chosen_action,
                stake_usd=stake_used,
                expiry_sec=expiry_sec,
                auto_mode=True,
                timeframe=self.timeframe,
            )
        except TypeError:
            trade = self.adapter.execute_order(
                pair=top["pair"],
                direction=chosen_action,
                stake_usd=stake_used,
                expiry_sec=expiry_sec,
                auto_mode=True,
            )

        step_before = self.guard.martingale_step
        trade.setdefault("timeframe", self.timeframe)
        trade["martingale_step_used"] = step_before
        self.bankroll = round(max(0.0, self.bankroll + trade["pnl_usd"]), 2)
        self._update_equity_stats(trade.get("result", ""), trade.get("pnl_usd", 0.0), pair_name=top["pair"])
        self.guard.record_outcome(trade["pnl_usd"], self.bankroll)
        self.recent_trades.append(trade)

        push_to_gsheet(
            "trade",
            {
                **trade,
                "bankroll": self.bankroll,
                "peak_bankroll": self.peak_bankroll,
                "max_drawdown_usd": self.max_drawdown_usd,
                "max_drawdown_pct": self.max_drawdown_pct,
                "win_rate_pct": self.win_rate_pct,
                "min_score_filter": self.min_score,
                "score": top["score"],
                "agents": top.get("agents", {}),
                "timeframe": self.timeframe,
                "martingale_step_used": step_before,
                "next_martingale_step": self.guard.martingale_step,
                "next_stake_usd": self.guard.stake_usd,
                "trigger": trigger,
            },
        )

        tp_txt = f"+${self.take_profit_usd:.0f}" if self.take_profit_usd is not None else "OFF"
        sl_txt = f"-${self.stop_loss_usd:.0f}" if self.stop_loss_usd is not None else "OFF"

        self.last_detail_card = (
            f"🔍 FULL SIGNAL & PA DETAILS ({trigger.upper()})\n"
            f"Platform: {self.active_platform_key.upper()} | Timeframe: {self.timeframe}\n"
            f"Best Pair: {top['pair']} | Score: {top['score']}/100 (MA: {top.get('ma_score')} | PA: {top.get('pa_score')})\n"
            f"PA & Indicators: {top.get('pa_summary', 'N/A')}\n"
            f"Agents: {top.get('agents')}\n"
            f"AI Decision: {chosen_action} (Conf: {ai_dec['confidence']}%, Exp: {expiry_sec}s)\n"
            f"AI Reason: {ai_dec['reason']}\n"
            f"Trade Stake: ${stake_used:.2f} (MG Step {step_before}/{self.guard.max_martingale_steps} | {self.guard.martingale_multiplier:g}x)\n"
            f"Result: {trade['result']} ({trade['pnl_usd']:+.2f}$) | Equity: ${self.bankroll:.2f}\n"
            f"Session PnL: {self.session_pnl:+.2f}$ (TP: {tp_txt} | SL: {sl_txt})\n"
            f"Win Rate: {self.win_rate_pct:.2f}% ({self.win_count}W/{self.loss_count}L)\n"
            f"Next Stake: ${self.guard.stake_usd:.2f} (MG Step {self.guard.martingale_step}/{self.guard.max_martingale_steps})"
        )

        mg_note = f"MG Step {step_before} → Next ${self.guard.stake_usd:.2f}"
        msg = (
            f"🤖 AUTO TRADE ({self.active_platform_key.upper()} | {self.timeframe})\n"
            f"Pair: {top['pair']} → {chosen_action} (Score {top['score']}/100 | PA {top.get('pa_score')})\n"
            f"Stake: ${stake_used:.2f} | {trade['result']} ({trade['pnl_usd']:+.2f}$)\n"
            f"Equity: ${self.bankroll:.2f} | Session: {self.session_pnl:+.2f}$ | WR: {self.win_rate_pct:.1f}%\n"
            f"{mg_note}"
        )
        self.send_with_menu(chat_id, msg, with_detail_btn=True)

        hit_after, hit_after_msg = self._check_tp_sl(next_stake=0.0)
        if hit_after:
            self.auto_mode = False
            self.send_with_menu(chat_id, f"{hit_after_msg}\n🤖 Auto Mode OFF kar diya gaya hai.")
            return

        if self.bankroll <= 0:
            self.auto_mode = False
            self.send_with_menu(chat_id, "💀 Account equity $0.00 tak pahunch gayi.")

    def run_best_pair_scan(self, chat_id: str):
        can, reason = self.guard.can_trade(self.bankroll)
        if not can:
            self.send_with_menu(chat_id, f"⛔ Status Alert: {reason}")
            return

        ranked = self._get_ranked_pairs()
        top = ranked[0] if ranked else None
        if not top:
            self.send_with_menu(chat_id, "Koi pair data nahi mila.")
            return

        ai_dec = analyze_top_setup(top, platform=f"{self.active_platform_key} ({self.timeframe})")
        chosen_action = ai_dec.get("action") if ai_dec.get("action") in ("CALL", "PUT") else top.get("direction", "SKIP")
        expiry_sec = self._get_expiry_sec(ai_dec)
        next_st = self.guard.next_stake(self.bankroll)
        qualifies = int(top.get("score", 0)) >= self.min_score

        top_scores_txt = "\n".join(
            f"• {item['pair']}: Score {item['score']} (PA {item.get('pa_score')}) → {item['direction']}"
            for item in ranked[:4]
        )

        self.last_detail_card = (
            f"🔍 SCAN & PA CONFLUENCE DETAILS\n"
            f"Platform: {self.active_platform_key.upper()} | Timeframe: {self.timeframe}\n"
            f"Min Score Threshold: {self.min_score}/100 (Qualifies: {'YES' if qualifies else 'NO'})\n"
            f"Best Pair: {top['pair']} | Score: {top['score']}/100 (MA: {top.get('ma_score')} | PA: {top.get('pa_score')})\n"
            f"PA & Indicators: {top.get('pa_summary', 'N/A')}\n"
            f"Agents: {top.get('agents')}\n"
            f"AI Setup: {chosen_action} (Conf: {ai_dec['confidence']}%, Exp: {expiry_sec}s)\n"
            f"AI Reason: {ai_dec['reason']}\n"
            f"Next Stake: ${next_st:.2f} (MG Step {self.guard.martingale_step}/{self.guard.max_martingale_steps} | {self.guard.martingale_multiplier:g}x)\n"
            f"Equity: ${self.bankroll:.2f} | Session PnL: {self.session_pnl:+.2f}$ | Auto: {'ON' if self.auto_mode else 'OFF'}"
        )

        msg = (
            f"🎯 BEST PAIR SCAN ({self.active_platform_key.upper()} | {self.timeframe})\n"
            f"Top Setup: {top['pair']} → {chosen_action} (Score {top['score']}/100 | Min {self.min_score})\n"
            f"PA Check: {top.get('pa_summary', 'N/A')}\n"
            f"Auto Mode: {'ON' if self.auto_mode else 'OFF'} | Next Stake: ${next_st:.2f}\n\n"
            f"Top Scored Pairs:\n{top_scores_txt}"
        )
        self.send_with_menu(chat_id, msg, with_detail_btn=True)

    def run_continuous_tick(self, min_score: int | None = None):
        if not self.auto_mode or not self.default_chat_id:
            return

        if self.last_loss_ts > 0 and (time.time() - self.last_loss_ts) < self.loss_cooldown_sec:
            return

        next_st = self.guard.next_stake(self.bankroll)
        hit, hit_msg = self._check_tp_sl(next_stake=next_st)
        if hit:
            self.auto_mode = False
            self.send_with_menu(self.default_chat_id, f"{hit_msg}\n🤖 Auto Mode OFF kar diya gaya hai.")
            return

        can, reason = self.guard.can_trade(self.bankroll)
        if not can:
            self.auto_mode = False
            self.send_with_menu(self.default_chat_id, f"⛔ Auto-Scan Stopped: {reason}")
            return

        base_threshold = self.min_score if min_score is None else int(min_score)
        # MG Step-Aware Strictness: require +4 score & higher confidence during MG recovery
        mg_step = int(getattr(self.guard, "martingale_step", 0) or 0)
        effective_threshold = min(96, base_threshold + (4 if mg_step >= 1 else 0))
        required_conf = 80 if mg_step >= 1 else 75

        ranked = self._get_ranked_pairs()
        top = ranked[0] if ranked else None
        if not top or int(top.get("score", 0)) < effective_threshold:
            return

        ai_dec = analyze_top_setup(top, platform=f"{self.active_platform_key} ({self.timeframe})")
        if int(ai_dec.get("confidence", 0)) < required_conf:
            return

        chosen_action = ai_dec.get("action") if ai_dec.get("action") in ("CALL", "PUT") else top.get("direction")
        if chosen_action not in ("CALL", "PUT"):
            return

        ai_dec = {**ai_dec, "action": chosen_action}
        expiry_sec = self._get_expiry_sec(ai_dec)
        self._execute_and_log(top, ai_dec, expiry_sec, trigger="auto_loop", chat_id=self.default_chat_id)

    def _format_tpsl_status(self) -> str:
        tp_s = f"+${self.take_profit_usd:.2f}" if self.take_profit_usd is not None else "OFF"
        sl_s = f"-${self.stop_loss_usd:.2f}" if self.stop_loss_usd is not None else "OFF"
        return (
            f"🎯 TP / SL SETTINGS\n"
            f"• Take Profit (TP): {tp_s}\n"
            f"• Stop Loss (SL): {sl_s}\n"
            f"• Current Session PnL: {self.session_pnl:+.2f}$ (Base Equity: ${self.session_start_bankroll:.2f})\n\n"
            f"Preset button dabao ya chat mein likho: `TP 750` / `SL 150`"
        )

    def _format_score_status(self) -> str:
        return (
            f"🎚 MIN SCORE TO TRADE\n"
            f"• Current Min Score: **{self.min_score}/100** (MG 1+ par auto +4 strictness)\n"
            f"• Active Market Tip: **82–84** | High Precision: **86–90**\n\n"
            f"Button chunein ya chat mein likho: `score 83`"
        )

    def _format_mg_status(self) -> str:
        cur_steps = int(getattr(self.guard, "max_martingale_steps", 3) or 3)
        cur_mult = float(getattr(self.guard, "martingale_multiplier", 2.0) or 2.0)
        cur_step = int(getattr(self.guard, "martingale_step", 0) or 0)
        next_st = self.guard.next_stake(self.bankroll)
        return (
            f"⚙️ MARTINGALE SETUP\n"
            f"• Max MG Steps: **{cur_steps}** (Current Step: {cur_step}/{cur_steps})\n"
            f"• Multiplier: **{cur_mult:g}x**\n"
            f"• Base Stake: **${self.guard.base_stake_usd:.2f}** | Next Stake: **${next_st:.2f}**\n\n"
            f"Button dabao ya likho: `mg 3` / `mult 2.0`"
        )

    def handle_text(self, text: str, chat_id: str):
        t = (text or "").strip()
        low = t.lower().split("@")[0].strip()

        if self.awaiting_input in ("custom_tp", "custom_sl", "custom_score", "custom_mg_steps", "custom_mg_mult"):
            mode = self.awaiting_input
            self.awaiting_input = None
            cleaned = low.replace("$", "").replace("+", "").replace("-", "").replace("%", "").replace("x", "").strip()
            try:
                if mode == "custom_score":
                    sc_val = int(float(cleaned))
                    if not (40 <= sc_val <= 98):
                        raise ValueError
                    self.min_score = sc_val
                    self.send_with_menu(chat_id, f"✅ Min Score set to **{self.min_score}/100**.")
                    return
                if mode == "custom_mg_steps":
                    st_val = int(float(cleaned))
                    if not (0 <= st_val <= 10):
                        raise ValueError
                    applied_st = self._set_mg_steps(st_val)
                    self.send_with_menu(
                        chat_id,
                        f"✅ Max MG Steps set to **{applied_st}** (Next Stake: ${self.guard.next_stake(self.bankroll):.2f}).",
                    )
                    return
                if mode == "custom_mg_mult":
                    ml_val = float(cleaned)
                    if not (1.0 <= ml_val <= 5.0):
                        raise ValueError
                    applied_ml = self._set_mg_mult(ml_val)
                    self.send_with_menu(
                        chat_id,
                        f"✅ Multiplier set to **{applied_ml:g}x** (Next Stake: ${self.guard.next_stake(self.bankroll):.2f}).",
                    )
                    return

                val = round(float(cleaned), 2)
                if val <= 0:
                    raise ValueError
                if mode == "custom_tp":
                    self.take_profit_usd = val
                    self.send_with_menu(chat_id, f"✅ Take Profit set to **+${val:.2f}** (Session PnL: {self.session_pnl:+.2f}$).")
                elif mode == "custom_sl":
                    self.stop_loss_usd = val
                    self.guard.max_daily_loss_usd = val
                    self.send_with_menu(chat_id, f"✅ Stop Loss set to **-${val:.2f}** (Session PnL: {self.session_pnl:+.2f}$).")
                return
            except ValueError:
                self.send_with_menu(chat_id, "⚠️ Invalid value. Dobara button se try karein.")
                return

        if low.startswith("tp "):
            try:
                val = round(float(low.split()[1].replace("$", "")), 2)
                if val > 0:
                    self.take_profit_usd = val
                    self.send_with_menu(chat_id, f"✅ Take Profit updated to **+${val:.2f}**.")
                    return
            except Exception:
                pass
        elif low.startswith("sl "):
            try:
                val = round(float(low.split()[1].replace("$", "")), 2)
                if val > 0:
                    self.stop_loss_usd = val
                    self.guard.max_daily_loss_usd = val
                    self.send_with_menu(chat_id, f"✅ Stop Loss updated to **-${val:.2f}**.")
                    return
            except Exception:
                pass
        elif low.startswith("score "):
            try:
                sc_val = int(float(low.split()[1]))
                if 40 <= sc_val <= 98:
                    self.min_score = sc_val
                    self.send_with_menu(chat_id, f"✅ Min Score updated to **{self.min_score}/100**.")
                    return
            except Exception:
                pass
        elif low.startswith(("mg ", "steps ")):
            try:
                st_val = int(float(low.split()[1]))
                if 0 <= st_val <= 10:
                    applied_st = self._set_mg_steps(st_val)
                    self.send_with_menu(
                        chat_id,
                        f"✅ Max MG Steps updated to **{applied_st}** (Next Stake: ${self.guard.next_stake(self.bankroll):.2f}).",
                    )
                    return
            except Exception:
                pass
        elif low.startswith(("mult ", "x ")):
            try:
                ml_val = float(low.split()[1].replace("x", ""))
                if 1.0 <= ml_val <= 5.0:
                    applied_ml = self._set_mg_mult(ml_val)
                    self.send_with_menu(
                        chat_id,
                        f"✅ Multiplier updated to **{applied_ml:g}x** (Next Stake: ${self.guard.next_stake(self.bankroll):.2f}).",
                    )
                    return
            except Exception:
                pass

        if low in ("/start", "/menu", "menu"):
            tp_s = f"+${self.take_profit_usd:.0f}" if self.take_profit_usd is not None else "OFF"
            sl_s = f"-${self.stop_loss_usd:.0f}" if self.stop_loss_usd is not None else "OFF"
            self.send_with_menu(
                chat_id,
                f"🚀 Quotex AI Pro Desk Ready (PA + Indicators Active)!\n"
                f"Equity: ${self.bankroll:.2f} | Session: {self.session_pnl:+.2f}$ | WR: {self.win_rate_pct:.1f}%\n"
                f"Base: ${self.guard.base_stake_usd:.2f} | Next: ${self.guard.next_stake(self.bankroll):.2f} | MG: {self.guard.martingale_step}/{self.guard.max_martingale_steps} ({self.guard.martingale_multiplier:g}x)\n"
                f"TP: {tp_s} | SL: {sl_s} | Min Score: {self.min_score} | TF: {self.timeframe} | Auto: {'ON' if self.auto_mode else 'OFF'}",
            )
        elif t == "🎯 Best Pair Scan" or low == "/scan":
            self.run_best_pair_scan(chat_id)
        elif t == "⏱ Timeframe" or low == "/tf":
            self.send_with_menu(
                chat_id,
                f"⏱ Timeframe Chunein (Active: {self.timeframe})\nOptions: 1M, 3M, 5M, 15M",
                tf_picker=True,
            )
        elif t == "🎚 Min Score" or low in ("/score", "/minscore"):
            self.send_with_menu(chat_id, self._format_score_status(), score_picker=True)
        elif t == "⚙️ MG Setup" or low in ("/mg", "/mult"):
            self.send_with_menu(chat_id, self._format_mg_status(), mg_picker=True)
        elif t == "🎯 TP / SL" or low in ("/tpsl", "/tp", "/sl"):
            self.send_with_menu(chat_id, self._format_tpsl_status(), tpsl_picker=True)
        elif t == "📊 Pro Status" or low == "/status":
            can, reason = self.guard.can_trade(self.bankroll)
            tp_s = f"+${self.take_profit_usd:.2f}" if self.take_profit_usd is not None else "OFF"
            sl_s = f"-${self.stop_loss_usd:.2f}" if self.stop_loss_usd is not None else "OFF"
            self.send_with_menu(
                chat_id,
                f"📊 PRO STATUS (PA + BB/EMA/RSI)\n"
                f"Platform: {self.active_platform_key.upper()} | Timeframe: {self.timeframe}\n"
                f"Min Score: {self.min_score}/100 (MG 1+: {min(96, self.min_score + 4)}/100)\n"
                f"Equity: ${self.bankroll:.2f} (Peak: ${self.peak_bankroll:.2f})\n"
                f"Session PnL: {self.session_pnl:+.2f}$ | TP: {tp_s} | SL: {sl_s}\n"
                f"Win Rate: {self.win_rate_pct:.2f}% ({self.win_count}W / {self.loss_count}L | {self.total_trades} Total)\n"
                f"Max Drawdown: -${self.max_drawdown_usd:.2f} ({self.max_drawdown_pct:.2f}%)\n"
                f"Base Stake: ${self.guard.base_stake_usd:.2f} | Next Stake: ${self.guard.next_stake(self.bankroll):.2f}\n"
                f"Martingale Step: {self.guard.martingale_step}/{self.guard.max_martingale_steps} ({self.guard.martingale_multiplier:g}x)\n"
                f"Status: {'PAUSED (' + reason + ')' if not can else ('RUNNING' if self.auto_mode else 'STANDBY')}",
            )
        elif t == "🤖 Auto Mode" or low == "/auto":
            self.auto_mode = not self.auto_mode
            if self.auto_mode:
                if self.guard.halted and self.bankroll > 0:
                    self.guard.reset_halt(self.bankroll)
                hit, _ = self._check_tp_sl(next_stake=self.guard.next_stake(self.bankroll))
                if hit:
                    self.session_start_bankroll = self.bankroll
            self.send_with_menu(
                chat_id,
                f"🤖 Auto Mode ab {'ON' if self.auto_mode else 'OFF'} hai (TF: {self.timeframe} | Min Score: {self.min_score} | MG: {self.guard.max_martingale_steps} @ {self.guard.martingale_multiplier:g}x | Equity: ${self.bankroll:.2f}).",
            )
        elif t == "📈 Recent Trades" or low == "/trades":
            if not self.recent_trades:
                self.send_with_menu(chat_id, "Abhi koi recent trade log nahi hai.")
                return
            lines = [f"📈 RECENT TRADES (WR: {self.win_rate_pct:.1f}% | Session: {self.session_pnl:+.2f}$):"]
            for tr in self.recent_trades[-6:]:
                tf_tag = tr.get("timeframe", self.timeframe)
                mg_s = tr.get("martingale_step_used", 0)
                st_v = tr.get("stake_usd", self.guard.base_stake_usd)
                lines.append(
                    f"• [{tf_tag}|MG{mg_s}|${st_v:.0f}] {tr['pair']} {tr['direction']} → {tr['result']} ({tr['pnl_usd']:+.2f}$)"
                )
            self.send_with_menu(chat_id, "\n".join(lines))
        elif t == "📄 Sheet Sync" or low == "/sync":
            ok, msg = push_to_gsheet(
                "status_sync",
                {
                    "platform": self.active_platform_key,
                    "timeframe": self.timeframe,
                    "min_score_filter": self.min_score,
                    "bankroll": self.bankroll,
                    "peak_bankroll": self.peak_bankroll,
                    "win_rate_pct": self.win_rate_pct,
                    "max_drawdown_usd": self.max_drawdown_usd,
                    "max_drawdown_pct": self.max_drawdown_pct,
                    "base_stake_usd": self.guard.base_stake_usd,
                    "next_stake_usd": self.guard.next_stake(self.bankroll),
                    "martingale_step": self.guard.martingale_step,
                    "daily_pnl": self.guard.daily_pnl,
                    "trades_count": self.total_trades,
                },
            )
            self.send_with_menu(chat_id, f"📄 Google Sheet: {msg} ({'OK' if ok else 'Check URL'})")
        elif t == "🌐 Platforms" or low == "/platforms":
            lines = [f"🌐 PLATFORMS (Active: {self.active_platform_key.upper()} | TF: {self.timeframe}):"]
            for k, ad in self.adapters.items():
                lines.append(f"• {k}: {ad.info()}")
            self.send_with_menu(chat_id, "\n".join(lines))

    def poll_once(self):
        url = f"https://api.telegram.org/bot{self.token}/getUpdates"
        try:
            r = requests.get(url, params={"offset": self.offset, "timeout": 15}, timeout=20)
            if not r.ok:
                print(f"TG_POLL HTTP {r.status_code}: {r.text[:150]}", flush=True)
                time.sleep(3)
                return
            data = r.json()
            if not data.get("ok"):
                print(f"TG_POLL not ok: {data}", flush=True)
                time.sleep(3)
                return
            for upd in data.get("result", []):
                self.offset = upd["update_id"] + 1
                if "message" in upd:
                    msg = upd["message"]
                    txt = msg.get("text", "")
                    cid = str((msg.get("chat") or {}).get("id", ""))
                    print(f"TG_MSG [{cid}]: {txt}", flush=True)
                    if txt and cid:
                        self.handle_text(txt, cid)
                elif "callback_query" in upd:
                    cq = upd["callback_query"]
                    cb_id = cq.get("id", "")
                    data_cb = cq.get("data", "")
                    cid = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
                    if data_cb == "show_details":
                        self.answer_callback(cb_id, "Details opened")
                        if cid:
                            self.send_with_menu(cid, self.last_detail_card)
                    elif data_cb.startswith("set_tf:"):
                        chosen_tf = data_cb.split(":", 1)[1].upper()
                        if chosen_tf in self.VALID_TIMEFRAMES:
                            self.timeframe = chosen_tf
                            self.answer_callback(cb_id, f"Timeframe set to {chosen_tf}")
                            if cid:
                                self.send_with_menu(
                                    cid,
                                    f"⏱ Timeframe updated to **{self.timeframe}**.",
                                )
                    elif data_cb.startswith("set_score:"):
                        sc_val = int(data_cb.split(":", 1)[1])
                        self.min_score = max(40, min(98, sc_val))
                        self.answer_callback(cb_id, f"Min Score set to {self.min_score}")
                        if cid:
                            self.send_with_menu(cid, f"🎚 Min Score set to **{self.min_score}/100**.")
                    elif data_cb == "ask_score":
                        self.awaiting_input = "custom_score"
                        self.answer_callback(cb_id, "Enter custom score")
                        if cid:
                            self.send_with_menu(cid, "✏️ Custom **Min Score (40-98)** likh kar bhejein (e.g. `82`):")
                    elif data_cb.startswith("set_mg_steps:"):
                        st_val = int(data_cb.split(":", 1)[1])
                        applied_st = self._set_mg_steps(st_val)
                        self.answer_callback(cb_id, f"Max MG set to {applied_st}")
                        if cid:
                            self.send_with_menu(
                                cid,
                                f"⚙️ Max MG Steps set to **{applied_st}** (Next Stake: ${self.guard.next_stake(self.bankroll):.2f}).",
                            )
                    elif data_cb.startswith("set_mg_mult:"):
                        ml_val = float(data_cb.split(":", 1)[1])
                        applied_ml = self._set_mg_mult(ml_val)
                        self.answer_callback(cb_id, f"Multiplier set to {applied_ml:g}x")
                        if cid:
                            self.send_with_menu(
                                cid,
                                f"⚙️ Multiplier set to **{applied_ml:g}x** (Next Stake: ${self.guard.next_stake(self.bankroll):.2f}).",
                            )
                    elif data_cb == "ask_mg_steps":
                        self.awaiting_input = "custom_mg_steps"
                        self.answer_callback(cb_id, "Enter custom MG steps")
                        if cid:
                            self.send_with_menu(cid, "✏️ Custom **Max MG Steps (0-10)** likh kar bhejein (e.g. `3`):")
                    elif data_cb == "ask_mg_mult":
                        self.awaiting_input = "custom_mg_mult"
                        self.answer_callback(cb_id, "Enter custom multiplier")
                        if cid:
                            self.send_with_menu(cid, "✏️ Custom **Multiplier (1.0-5.0)** likh kar bhejein (e.g. `1.8` ya `2.0`):")
                    elif data_cb.startswith("set_tp:"):
                        val = float(data_cb.split(":", 1)[1])
                        self.take_profit_usd = val
                        self.answer_callback(cb_id, f"TP set to +${val:.0f}")
                        if cid:
                            self.send_with_menu(cid, f"🎯 Take Profit set to **+${val:.2f}**.")
                    elif data_cb.startswith("set_sl:"):
                        val = float(data_cb.split(":", 1)[1])
                        self.stop_loss_usd = val
                        self.guard.max_daily_loss_usd = val
                        self.answer_callback(cb_id, f"SL set to -${val:.0f}")
                        if cid:
                            self.send_with_menu(cid, f"🛑 Stop Loss set to **-${val:.2f}**.")
                    elif data_cb == "ask_tp":
                        self.awaiting_input = "custom_tp"
                        self.answer_callback(cb_id, "Enter custom TP")
                        if cid:
                            self.send_with_menu(cid, "✏️ Custom **Take Profit ($)** likh kar bhejein (e.g. `750`):")
                    elif data_cb == "ask_sl":
                        self.awaiting_input = "custom_sl"
                        self.answer_callback(cb_id, "Enter custom SL")
                        if cid:
                            self.send_with_menu(cid, "✏️ Custom **Stop Loss ($)** likh kar bhejein (e.g. `120`):")
                    elif data_cb == "reset_session_pnl":
                        self.session_start_bankroll = self.bankroll
                        self.answer_callback(cb_id, "Session PnL Reset")
                        if cid:
                            self.send_with_menu(cid, f"🔄 Session PnL reset! Naya base equity: **${self.bankroll:.2f}**.")
                    elif data_cb == "tpsl_off":
                        self.take_profit_usd = None
                        self.stop_loss_usd = None
                        self.answer_callback(cb_id, "TP/SL OFF")
                        if cid:
                            self.send_with_menu(cid, "❌ TP aur SL dono **OFF** kar diye gaye hain.")
        except Exception as e:
            print(f"TG_POLL err: {e}", flush=True)
            time.sleep(2)
