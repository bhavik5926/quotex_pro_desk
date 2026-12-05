import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests
from tg_ui.menu_bot import ProMenuDesk


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK - Quotex AI Pro Desk")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    print(f"Health server listening on 0.0.0.0:{port}", flush=True)


def start_auto_scanner(desk: ProMenuDesk):
    interval_sec = max(10, int(os.getenv("AUTO_SCAN_SEC", "20")))
    min_score = max(40, min(95, int(os.getenv("MIN_SCORE_TO_TRADE", "65"))))

    def _loop():
        print(f"Auto-scanner active (every {interval_sec}s, min_score={min_score})...", flush=True)
        while True:
            time.sleep(interval_sec)
            try:
                if not desk.default_chat_id:
                    print("AUTO_SCAN skipped: TG_CHAT_ID is empty", flush=True)
                    continue
                desk.run_continuous_tick(min_score=min_score)
            except Exception as e:
                print(f"AUTO_SCAN err: {e}", flush=True)

    t = threading.Thread(target=_loop, daemon=True)
    t.start()


def main():
    start_health_server()
    desk = ProMenuDesk()
    if not desk.token:
        print("Set TELEGRAM_BOT_TOKEN in environment variables.", flush=True)
        while True:
            time.sleep(30)

    try:
        requests.post(
            f"https://api.telegram.org/bot{desk.token}/deleteWebhook",
            params={"drop_pending_updates": False},
            timeout=10,
        )
    except Exception:
        pass

    start_auto_scanner(desk)

    if desk.default_chat_id:
        desk.send_with_menu(
            desk.default_chat_id,
            f"🚀 Quotex AI Pro Desk Online!\nAuto-Scan: {'ON' if desk.auto_mode else 'OFF'} | Equity: ${desk.bankroll:.2f}",
        )

    print("Quotex AI Pro Desk polling started...", flush=True)
    while True:
        desk.poll_once()
        time.sleep(1)


if __name__ == "__main__":
    main()
