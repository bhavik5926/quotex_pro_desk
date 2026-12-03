import json
import os

try:
    from google import genai
except Exception:
    genai = None


def _client():
    key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not key or genai is None:
        return None
    try:
        return genai.Client(api_key=key)
    except Exception:
        return None


def analyze_top_setup(setup: dict, platform: str = "quotex") -> dict:
    """
    Returns dict with keys: action ('CALL'|'PUT'|'SKIP'), confidence (0-100), expiry_sec (int), reason (str)
    """
    base_action = setup.get("direction", "SKIP")
    base_score = int(setup.get("score", 0))
    fallback = {
        "action": base_action if base_score >= 68 else "SKIP",
        "confidence": base_score,
        "expiry_sec": 60,
        "reason": setup.get("reason", "Score filter"),
    }

    client = _client()
    if client is None:
        return fallback

    prompt = f"""
You are a disciplined short-term trading signal evaluator for {platform}.
Evaluate this candidate setup:
Pair: {setup.get("pair")}
Quant Score: {base_score}/100
Quant Direction: {base_action}
Metrics: {json.dumps(setup.get("metrics", {}))}
Notes: {setup.get("reason", "")}

Rules:
- Only approve CALL or PUT if quant score >= 68 and direction is not SKIP; otherwise return SKIP.
- Keep reason concise (max 18 words) and realistic. No guaranteed profit claims.
- Return ONLY valid JSON: {{"action": "CALL|PUT|SKIP", "confidence": 0-100, "expiry_sec": 60, "reason": "..."}}
"""
    try:
        resp = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        raw = (getattr(resp, "text", "") or "").strip()
        if raw.startswith("```"):
            raw = raw.strip("`")
            if raw.lower().startswith("json"):
                raw = raw[4:].strip()
        parsed = json.loads(raw)
        act = str(parsed.get("action") or "SKIP").upper()
        if act not in ("CALL", "PUT", "SKIP"):
            act = "SKIP"
        conf = max(0, min(100, int(parsed.get("confidence") or base_score)))
        exp = int(parsed.get("expiry_sec") or 60)
        rsn = str(parsed.get("reason") or fallback["reason"]).strip()[:140]
        return {"action": act, "confidence": conf, "expiry_sec": exp, "reason": rsn}
    except Exception:
        return fallback
