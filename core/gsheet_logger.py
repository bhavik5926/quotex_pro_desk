import os
import time
import requests


def push_to_gsheet(event_type: str, data: dict) -> tuple[bool, str]:
    url = (os.getenv("GSHEET_WEBHOOK_URL") or "").strip()
    if not url:
        return False, "GSHEET_WEBHOOK_URL not set"
    payload = {
        "ok": True,
        "source": "quotex_pro_desk",
        "event": event_type,
        "ts": int(time.time()),
        "data": data,
    }
    try:
        r = requests.post(url, json=payload, timeout=12)
        if r.ok:
            return True, "Synced to Google Sheet"
        return False, f"Sheet HTTP {r.status_code}"
    except Exception as e:
        return False, f"Sheet error: {e}"
