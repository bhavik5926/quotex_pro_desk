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

    if desk.default_chat_id:
        desk.send_with_menu(
            desk.default_chat_id,
            "🚀 Quotex AI Pro Desk Online! Neeche menu buttons use karein.",
        )

    print("Quotex AI Pro Desk polling started...", flush=True)
    while True:
        desk.poll_once()
        time.sleep(1)


if __name__ == "__main__":
    main()
