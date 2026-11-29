import os
import requests


def _meta_creds():
    token = (os.getenv("WHATSAPP_ACCESS_TOKEN") or os.getenv("WHATSAPP_TOKEN") or "").strip()
    phone_id = (os.getenv("PHONE_NUMBER_ID") or os.getenv("WHATSAPP_PHONE_NUMBER_ID") or "").strip()
    return token, phone_id


def extract_incoming_text(message: dict) -> str:
    msg_type = message.get("type")
    if msg_type == "text":
        return (message.get("text", {}).get("body") or "").strip()
    if msg_type == "interactive":
        inter = message.get("interactive", {})
        inter_type = inter.get("type")
        if inter_type == "button_reply":
            return (inter.get("button_reply", {}).get("id") or inter.get("button_reply", {}).get("title") or "").strip()
        if inter_type == "list_reply":
            return (inter.get("list_reply", {}).get("id") or inter.get("list_reply", {}).get("title") or "").strip()
    return ""


def send_whatsapp_image(to_phone: str, image_url: str, caption: str = "") -> bool:
    token, phone_id = _meta_creds()
    if not token or not phone_id or not to_phone or not image_url:
        return False
    url = f"https://graph.facebook.com/v21.0/{phone_id}/messages"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "image",
        "image": {"link": image_url},
    }
    if caption:
        payload["image"]["caption"] = caption[:1024]
    resp = requests.post(url, headers=headers, json=payload, timeout=15)
    return resp.status_code in (200, 201)


def send_whatsapp_buttons(to_phone: str, body_text: str, buttons: list) -> bool:
    token, phone_id = _meta_creds()
    if not token or not phone_id or not to_phone or not buttons:
        return False
    url = f"https://graph.facebook.com/v21.0/{phone_id}/messages"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    formatted_buttons = [
        {
            "type": "reply",
            "reply": {"id": str(b["id"])[:256], "title": str(b["title"])[:20]},
        }
        for b in buttons[:3]
    ]
    payload = {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body_text[:1024]},
            "action": {"buttons": formatted_buttons},
        },
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=15)
    return resp.status_code in (200, 201)


def send_whatsapp_list(to_phone: str, header_text: str, body_text: str, button_label: str, rows: list) -> bool:
    token, phone_id = _meta_creds()
    if not token or not phone_id or not to_phone or not rows:
        return False
    url = f"https://graph.facebook.com/v21.0/{phone_id}/messages"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    formatted_rows = [
        {
            "id": str(r["id"])[:200],
            "title": str(r["title"])[:24],
            "description": str(r.get("description", ""))[:72],
        }
        for r in rows[:10]
    ]
    payload = {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "interactive",
        "interactive": {
            "type": "list",
            "header": {"type": "text", "text": header_text[:60]},
            "body": {"text": body_text[:1024]},
            "action": {
                "button": button_label[:20],
                "sections": [{"title": "Command Center", "rows": formatted_rows}],
            },
        },
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=15)
    return resp.status_code in (200, 201)
