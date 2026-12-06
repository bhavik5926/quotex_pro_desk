import os
import time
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
    DEFAULT_MIN_SCORE = 75

    def __init__(self, min_score: int | None = None):
        self.token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        self.default_chat_id = (os.getenv("TG_CHAT_ID") or "").strip()
        env_score = os.getenv("MIN_SCORE_TO_TRADE")
        resolved_score = (
            min_score
            if min_score is not None
            else (int(env_score) if env_score and env_score.strip().isdigit() else self.DEFAULT_MIN_SCORE)
        )
        self.min_score = max(40, min(95, int(resolved_score)))

        self.adapters = {
            "quotex": QuotexAdapter(),
            "other": CustomPlatformAdapter(),
        }
        self.active_platform_key = "quotex"
        self.timeframe = "1M"
        self.auto_mode = False
        self.bankroll = 200.0
        self.peak_bankroll = 200.0
        self.max_drawdown_usd = 0.0
        self.max_drawdown_pct = 0.0
        self.total_trades = 0
        self.win_count = 0
        self.loss_count = 0
        self.guard = RiskGuard(
            base_stake_usd=2.0,
            martingale_multiplier=2.0,
            max_martingale_steps=8,
            max_daily_loss_usd=200.0,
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

    def _update_equity_stats(self, result: str, pnl_usd: float):
        self.total_trades += 1
        if str(result).upper() == "WIN" or pnl_usd > 0:
            self.win_count += 1
        elif str(result).upper() == "LOSS" or pnl_usd < 0:
            self.loss_count += 1

        if self.bankroll > self.peak_bankroll:
            self.peak_bankroll = round(self.bankroll, 2)

        dd_usd = round(max(0.0, self.peak_bankroll - self.bankroll), 2)
        if dd_usd > self.max_drawdown_usd:
            self.max_drawdown_usd = dd_usd

        if self.peak_bankroll > 0:
            dd_pct = round((dd_usd / self.peak_bankroll) * 100.0, 2)
            if dd_pct > self.max_drawdown_pct:
                self.max_drawdown_pct = dd_pct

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
                [{"text": "⏱ Timeframe"}, {"text": "🤖 Auto Mode"}],
                [{"text": "📈 Recent Trades"}, {"text": "📄 Sheet Sync"}],
                [{"text": "🌐 Platforms"}],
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

    def send_with_menu(
        self,
        chat_id: str,
        text: str,
        with_detail_btn: bool = False,
        tf_picker: bool = False,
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

        enriched: list[dict] = []
        for item in base_ranked:
            pair_name = str(item.get("pair", ""))
            raw_info = raw_map.get(pair_name, item)
            candles = self._extract_candles(pair_name, raw_info)
            ma = evaluate_multi_agent_setup(
                pair=pair_name,
                candles=candles,
                mg_step=self.guard.martingale_step,
            )

            base_score = int(item.get("score", 0))
            ma_score = int(ma.get("score", base_score))
            # Blend multi-agent score with base quant score when available
            combined_score = int(round((ma_score * 0.75) + (base_score * 0.25))) if base_score > 0 else ma_score

            action = ma.get("action") if ma.get("action") in ("CALL", "PUT") else item.get("direction", "SKIP")
            reason_txt = ma.get("reason") or item.get("reason", "")

            enriched.append(
                {
                    **item,
                    "pair": pair_name,
                    "score": combined_score,
                    "ma_score": ma_score,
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
            else {"expiry_sec": 60}
        )
        return int(ai_dec.get("expiry_sec") or tf_meta.get("expiry_sec") or 60)

    def _execute_and_log(self, top: dict, ai_dec: dict, expiry_sec: int, trigger: str, chat_id: str):
        stake_used = self.guard.next_stake(self.bankroll)
        if stake_used <= 0:
            self.auto_mode = False
            self.send_with_menu(chat_id, "💀 Equity $0.00 ho gaya hai! Simulation test stop.")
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
        self._update_equity_stats(trade.get("result", ""), trade.get("pnl_usd", 0.0))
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

        self.last_detail_card = (
            f"🔍 FULL SIGNAL & PAIR DETAILS ({trigger.upper()})\n"
            f"Platform: {self.active_platform_key.upper()} | Timeframe: {self.timeframe}\n"
            f"Min Score Rule: {self.min_score}/100 (All Trades)\n"
            f"Best Pair: {top['pair']} | Combined Score: {top['score']}/100 (MA: {top.get('ma_score', top['score'])})\n"
            f"Agents: {top.get('agents')}\n"
            f"Indicator Note: {top.get('reason')}\n"
            f"AI Decision: {chosen_action} (Conf: {ai_dec['confidence']}%, Exp: {expiry_sec}s)\n"
            f"AI Reason: {ai_dec['reason']}\n"
            f"Trade Stake: ${stake_used:.2f} (MG Step {step_before}/{self.guard.max_martingale_steps})\n"
            f"Result: {trade['result']} ({trade['pnl_usd']:+.2f}$) | Equity: ${self.bankroll:.2f}\n"
            f"Win Rate: {self.win_rate_pct:.2f}% ({self.win_count}W/{self.loss_count}L)\n"
            f"Max DD: -${self.max_drawdown_usd:.2f} ({self.max_drawdown_pct:.2f}%)\n"
            f"Next Stake: ${self.guard.stake_usd:.2f} (MG Step {self.guard.martingale_step}/{self.guard.max_martingale_steps})\n"
            f"Daily PnL: {self.guard.daily_pnl:+.2f}$ | Loss Streak: {self.guard.consecutive_losses}"
        )

        mg_note = f"MG Step {step_before} → Next ${self.guard.stake_usd:.2f}"
        msg = (
            f"🤖 AUTO TRADE ({self.active_platform_key.upper()} | {self.timeframe})\n"
            f"Pair: {top['pair']} → {chosen_action} (Score {top['score']}/100 | Min {self.min_score})\n"
            f"Stake: ${stake_used:.2f} | {trade['result']} ({trade['pnl_usd']:+.2f}$)\n"
            f"Equity: ${self.bankroll:.2f} | WR: {self.win_rate_pct:.1f}% | DD: -${self.max_drawdown_usd:.2f}\n"
            f"{mg_note}"
        )
        self.send_with_menu(chat_id, msg, with_detail_btn=True)

        if self.bankroll <= 0:
            self.auto_mode = False
            self.send_with_menu(chat_id, "💀 Account equity $0.00 tak pahunch gayi (Wipeout test complete).")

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
            f"• {item['pair']}: Score {item['score']}/100 ({item['direction']})"
            for item in ranked[:4]
        )

        self.last_detail_card = (
            f"🔍 SCAN & SETUP DETAILS (SCAN ONLY)\n"
            f"Platform: {self.active_platform_key.upper()} | Timeframe: {self.timeframe}\n"
            f"Min Score Threshold: {self.min_score}/100 (Qualifies: {'YES' if qualifies else 'NO'})\n"
            f"Best Pair: {top['pair']} | Combined Score: {top['score']}/100 (MA: {top.get('ma_score', top['score'])})\n"
            f"Agents: {top.get('agents')}\n"
            f"Indicator Note: {top.get('reason')}\n"
            f"AI Setup: {chosen_action} (Conf: {ai_dec['confidence']}%, Exp: {expiry_sec}s)\n"
            f"AI Reason: {ai_dec['reason']}\n"
            f"Win Rate: {self.win_rate_pct:.2f}% | Max DD: -${self.max_drawdown_usd:.2f} ({self.max_drawdown_pct:.2f}%)\n"
            f"Next Stake: ${next_st:.2f} (MG Step {self.guard.martingale_step}/{self.guard.max_martingale_steps})\n"
            f"Equity: ${self.bankroll:.2f} | Daily PnL: {self.guard.daily_pnl:+.2f}$ | Auto: {'ON' if self.auto_mode else 'OFF'}"
        )

        msg = (
            f"🎯 BEST PAIR SCAN ({self.active_platform_key.upper()} | {self.timeframe})\n"
            f"Top Setup: {top['pair']} → {chosen_action} (Score {top['score']}/100 | Min {self.min_score})\n"
            f"Auto Score Trade: {'ON' if self.auto_mode else 'OFF'} | Next Stake: ${next_st:.2f}\n\n"
            f"Top Scored Pairs:\n{top_scores_txt}"
        )
        self.send_with_menu(chat_id, msg, with_detail_btn=True)

    def run_continuous_tick(self, min_score: int | None = None):
        if not self.auto_mode or not self.default_chat_id:
            return
        can, reason = self.guard.can_trade(self.bankroll)
        if not can:
            self.auto_mode = False
            self.send_with_menu(self.default_chat_id, f"⛔ Auto-Scan Stopped: {reason}")
            return

        threshold = self.min_score if min_score is None else int(min_score)
        ranked = self._get_ranked_pairs()
        top = ranked[0] if ranked else None
        if not top or int(top.get("score", 0)) < threshold:
            return

        ai_dec = analyze_top_setup(top, platform=f"{self.active_platform_key} ({self.timeframe})")
        chosen_action = ai_dec.get("action") if ai_dec.get("action") in ("CALL", "PUT") else top.get("direction")
        if chosen_action not in ("CALL", "PUT"):
            return

        ai_dec = {**ai_dec, "action": chosen_action}
        expiry_sec = self._get_expiry_sec(ai_dec)
        self._execute_and_log(top, ai_dec, expiry_sec, trigger="auto_loop", chat_id=self.default_chat_id)

    def handle_text(self, text: str, chat_id: str):
        t = (text or "").strip()
        low = t.lower().split("@")[0]

        if low in ("/start", "/menu", "menu"):
            self.send_with_menu(
                chat_id,
                f"🚀 Quotex AI Pro Desk Ready!\n"
                f"Equity: ${self.bankroll:.2f} | WR: {self.win_rate_pct:.1f}% | Max DD: -${self.max_drawdown_usd:.2f}\n"
                f"Base: ${self.guard.base_stake_usd:.2f} | Next: ${self.guard.next_stake(self.bankroll):.2f} | MG: {self.guard.martingale_step}/{self.guard.max_martingale_steps}\n"
                f"Min Score: {self.min_score} | TF: {self.timeframe} | Auto: {'ON' if self.auto_mode else 'OFF'}",
            )
        elif t == "🎯 Best Pair Scan" or low == "/scan":
            self.run_best_pair_scan(chat_id)
        elif t == "⏱ Timeframe" or low == "/tf":
            self.send_with_menu(
                chat_id,
                f"⏱ Timeframe Chunein (Active: {self.timeframe})\nOptions: 1M, 3M, 5M, 15M",
                tf_picker=True,
            )
        elif t == "📊 Pro Status" or low == "/status":
            can, reason = self.guard.can_trade(self.bankroll)
            self.send_with_menu(
                chat_id,
                f"📊 PRO STATUS\n"
                f"Platform: {self.active_platform_key.upper()} | Timeframe: {self.timeframe}\n"
                f"Min Score Threshold: {self.min_score}/100 (All Trades)\n"
                f"Equity: ${self.bankroll:.2f} (Peak: ${self.peak_bankroll:.2f})\n"
                f"Win Rate: {self.win_rate_pct:.2f}% ({self.win_count}W / {self.loss_count}L | {self.total_trades} Total)\n"
                f"Max Drawdown: -${self.max_drawdown_usd:.2f} ({self.max_drawdown_pct:.2f}%)\n"
                f"Base Stake: ${self.guard.base_stake_usd:.2f} | Next Stake: ${self.guard.next_stake(self.bankroll):.2f}\n"
                f"Martingale Step: {self.guard.martingale_step}/{self.guard.max_martingale_steps} ({self.guard.martingale_multiplier}x)\n"
                f"Daily PnL: {self.guard.daily_pnl:+.2f}$ | Loss Streak: {self.guard.consecutive_losses}\n"
                f"3-Loss Auto-Pause: OFF (Test Mode) | Status: {'ACTIVE (' + reason + ')' if not can else 'RUNNING'}",
            )
        elif t == "🤖 Auto Mode" or low == "/auto":
            self.auto_mode = not self.auto_mode
            if self.auto_mode and self.guard.halted and self.bankroll > 0:
                self.guard.reset_halt(self.bankroll)
            self.send_with_menu(
                chat_id,
                f"🤖 Auto Mode ab {'ON' if self.auto_mode else 'OFF'} hai (Min Score: {self.min_score} | Equity: ${self.bankroll:.2f} | WR: {self.win_rate_pct:.1f}% | Max DD: -${self.max_drawdown_usd:.2f}).",
            )
        elif t == "📈 Recent Trades" or low == "/trades":
            if not self.recent_trades:
                self.send_with_menu(chat_id, "Abhi koi recent trade log nahi hai.")
                return
            lines = [f"📈 RECENT TRADES (WR: {self.win_rate_pct:.1f}% | Max DD: -${self.max_drawdown_usd:.2f}):"]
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
        except Exception as e:
            print(f"TG_POLL err: {e}", flush=True)
            time.sleep(2)
