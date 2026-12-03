import time
import requests
from tg_ui.menu_bot import ProMenuDesk


def main():
    desk = ProMenuDesk()
    if not desk.token:
        print("Set TELEGRAM_BOT_TOKEN in environment variables.", flush=True)
        return

    try:
        requests.post(
            f"[https://api.telegram.org/bot](https://api.telegram.org/bot){desk.token}/deleteWebhook",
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
