import os
import time
import requests
from core.gsheet_logger import push_to_gsheet
from core.pro_analyst import analyze_top_setup
from core.risk_guard import RiskGuard
from core.signal_engine import rank_pairs_by_score
from platforms.custom_platform_adapter import CustomPlatformAdapter
from platforms.quotex_adapter import QuotexAdapter


class ProMenuDesk:
    def __init__(self):
        self.token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        self.default_chat_id = (os.getenv("TG_CHAT_ID") or "").strip()
        self.adapters = {
            "quotex": QuotexAdapter(),
            "other": CustomPlatformAdapter(),
        }
        self.active_platform_key = "quotex"
        self.auto_mode = True
        self.bankroll = 200.0
        self.guard = RiskGuard(stake_usd=5.0, max_daily_loss_usd=25.0, max_consecutive_losses=3)
        self.recent_trades: list[dict] = []
        self.last_detail_card = "Abhi koi scan detail nahi hai."
        self.offset = 0

    @property
    def adapter(self):
        return self.adapters[self.active_platform_key]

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
                [{"text": "🤖 Auto Mode"}, {"text": "📈 Recent Trades"}],
                [{"text": "📄 Sheet Sync"}, {"text": "🌐 Platforms"}],
            ],
            "resize_keyboard": True,
            "is_persistent": True,
        }

    def send_with_menu(self, chat_id: str, text: str, with_detail_btn: bool = False):
        target = str(chat_id or self.default_chat_id).strip()
        if not target:
            return
        payload = {
            "chat_id": target,
            "text": text,
            "reply_markup": self.main_menu_keyboard(),
        }
        if with_detail_btn:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": "🔍 Full Details", "callback_data": "show_details"}]
                ]
            }
        self._api("sendMessage", payload)

    def answer_callback(self, cb_id: str, text: str = ""):
        if cb_id:
            self._api("answerCallbackQuery", {"callback_query_id": cb_id, "text": text[:180]})

    def run_best_pair_scan(self, chat_id: str):
        can, reason = self.guard.can_trade()
        if not can:
            self.send_with_menu(chat_id, f"⛔ Risk Guard Active: {reason}\nAuto Mode pause rakha hai.")
            return

        pairs_data = self.adapter.get_candidate_pairs()
        ranked = rank_pairs_by_score(pairs_data)
        top = ranked[0] if ranked else None
        if not top:
            self.send_with_menu(chat_id, "Koi pair data nahi mila.")
            return

        ai_dec = analyze_top_setup(top, platform=self.active_platform_key)
        top_scores_txt = "\n".join(
            f"• {item['pair']}: Score {item['score']}/100 ({item['direction']})"
            for item in ranked[:4]
        )

        self.last_detail_card = (
            f"🔍 FULL SIGNAL & PAIR DETAILS\n"
            f"Platform: {self.active_platform_key.upper()}\n"
            f"Best Pair: {top['pair']} | Quant Score: {top['score']}/100\n"
            f"Metrics: {top.get('metrics')}\n"
            f"Quant Note: {top.get('reason')}\n"
            f"AI Decision: {ai_dec['action']} (Conf: {ai_dec['confidence']}%, Exp: {ai_dec['expiry_sec']}s)\n"
            f"AI Reason: {ai_dec['reason']}\n"
            f"Stake: ${self.guard.stake_usd:.2f} | Daily PnL: {self.guard.daily_pnl:+.2f}$ | Loss Streak: {self.guard.consecutive_losses}"
        )

        if ai_dec["action"] in ("CALL", "PUT") and self.auto_mode:
            trade = self.adapter.execute_order(
                pair=top["pair"],
                direction=ai_dec["action"],
                stake_usd=self.guard.stake_usd,
                expiry_sec=ai_dec["expiry_sec"],
                auto_mode=self.auto_mode,
            )
            self.bankroll = round(self.bankroll + trade["pnl_usd"], 2)
            self.guard.record_outcome(trade["pnl_usd"])
            self.recent_trades.append(trade)
            ok_s, msg_s = push_to_gsheet("trade", {**trade, "bankroll": self.bankroll, "score": top["score"]})

            summary = (
                f"🎯 BEST PAIR SIGNAL ({self.active_platform_key.upper()})\n"
                f"Top Pair: {top['pair']} → {ai_dec['action']} (Score {top['score']}/100)\n"
                f"Result: {trade['result']} ({trade['pnl_usd']:+.2f}$) | Bank: ${self.bankroll:.2f}\n"
                f"Sheet: {'OK' if ok_s else msg_s}\n\n"
                f"Top Scored Pairs:\n{top_scores_txt}"
            )
            self.send_with_menu(chat_id, summary, with_detail_btn=True)
        else:
            msg = (
                f"🎯 BEST PAIR SCAN ({self.active_platform_key.upper()})\n"
                f"Best Candidate: {top['pair']} (Score {top['score']}/100)\n"
                f"Action: {ai_dec['action']} | Auto: {'ON' if self.auto_mode else 'OFF'}\n\n"
                f"Top Scored Pairs:\n{top_scores_txt}"
            )
            self.send_with_menu(chat_id, msg, with_detail_btn=True)

    def handle_text(self, text: str, chat_id: str):
        t = (text or "").strip()
        low = t.lower().split("@")[0]

        if low in ("/start", "/menu", "menu"):
            self.send_with_menu(
                chat_id,
                f"🚀 Quotex AI Pro Desk Ready!\n"
                f"Platform: {self.active_platform_key.upper()} | Auto: {'ON' if self.auto_mode else 'OFF'}\n"
                f"Neeche menu buttons se sab check karein.",
            )
        elif t == "🎯 Best Pair Scan" or low == "/scan":
            self.run_best_pair_scan(chat_id)
        elif t == "📊 Pro Status" or low == "/status":
            can, reason = self.guard.can_trade()
            self.send_with_menu(
                chat_id,
                f"📊 PRO STATUS\n"
                f"Platform: {self.active_platform_key.upper()}\n"
                f"Bankroll: ${self.bankroll:.2f}\n"
                f"Auto Execution: {'ON' if self.auto_mode else 'OFF'}\n"
                f"Daily PnL: {self.guard.daily_pnl:+.2f}$ | Loss Streak: {self.guard.consecutive_losses}\n"
                f"Guard Status: {'ACTIVE (' + reason + ')' if not can else 'HEALTHY'}",
            )
        elif t == "🤖 Auto Mode" or low == "/auto":
            self.auto_mode = not self.auto_mode
            if self.auto_mode and self.guard.halted:
                self.guard.reset_halt()
            self.send_with_menu(
                chat_id,
                f"🤖 Auto Mode ab {'ON' if self.auto_mode else 'OFF'} hai ({self.active_platform_key.upper()}).",
            )
        elif t == "📈 Recent Trades" or low == "/trades":
            if not self.recent_trades:
                self.send_with_menu(chat_id, "Abhi koi recent trade log nahi hai.")
                return
            lines = ["📈 RECENT TRADES:"]
            for tr in self.recent_trades[-6:]:
                lines.append(
                    f"• {tr['pair']} {tr['direction']} → {tr['result']} ({tr['pnl_usd']:+.2f}$)"
                )
            self.send_with_menu(chat_id, "\n".join(lines))
        elif t == "📄 Sheet Sync" or low == "/sync":
            ok, msg = push_to_gsheet(
                "status_sync",
                {
                    "platform": self.active_platform_key,
                    "bankroll": self.bankroll,
                    "daily_pnl": self.guard.daily_pnl,
                    "trades_count": len(self.recent_trades),
                },
            )
            self.send_with_menu(chat_id, f"📄 Google Sheet: {msg} ({'OK' if ok else 'Check URL'})")
        elif t == "🌐 Platforms" or low == "/platforms":
            lines = [f"🌐 PLATFORMS (Active: {self.active_platform_key.upper()}):"]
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
                    self.answer_callback(cb_id, "Details opened")
                    if data_cb == "show_details" and cid:
                        self.send_with_menu(cid, self.last_detail_card)
        except Exception as e:
            print(f"TG_POLL err: {e}", flush=True)
            time.sleep(2)
