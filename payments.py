import os
import re
import uuid
from decimal import Decimal
import requests

FLW_BASE_URL = "https://api.flutterwave.com/v3"

PLANS = {
    "PERSONAL": {
        "plan_code": "personal_pro",
        "label": "Vault 9 Personal Pro (Monthly)",
        "unit_amount": Decimal("150.00"),
        "default_qty": 1,
        "is_corporate": False,
    },
    "ENTERPRISE": {
        "plan_code": "enterprise_seats",
        "label": "Vault 9 Enterprise / Hospital Pack (+10 Seats)",
        "unit_amount": Decimal("250.00"),
        "default_qty": 10,
        "is_corporate": True,
    },
}


def get_flw_secret_key() -> str:
    return (os.environ.get("FLW_SECRET_KEY") or "").strip()


def get_flw_webhook_hash() -> str:
    return (os.environ.get("FLW_WEBHOOK_HASH") or "").strip()


def generate_tx_ref(prefix: str = "V9") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16].upper()}"


def detect_zm_network(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("260"):
        digits = "0" + digits[3:]
    elif not digits.startswith("0") and len(digits) == 9:
        digits = "0" + digits
    if digits.startswith(("096", "076")):
        return "MTN"
    if digits.startswith(("097", "077")):
        return "Airtel"
    if digits.startswith(("095", "075")):
        return "Zamtel"
    return "MTN"


def normalize_zm_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("260") and len(digits) == 12:
        return "0" + digits[3:]
    if len(digits) == 9:
        return "0" + digits
    return digits


def _auth_headers() -> dict:
    secret = get_flw_secret_key()
    if not secret:
        raise RuntimeError("FLW_SECRET_KEY is not configured in environment.")
    return {
        "Authorization": f"Bearer {secret}",
        "Content-Type": "application/json",
    }


def create_hosted_checkout(
    *,
    tx_ref: str,
    amount: Decimal,
    customer_phone: str,
    customer_name: str,
    customer_email: str,
    title: str,
    description: str,
    redirect_url: str,
    meta: dict | None = None,
) -> dict:
    payload = {
        "tx_ref": tx_ref,
        "amount": float(amount),
        "currency": "ZMW",
        "redirect_url": redirect_url,
        "payment_options": "card,mobilemoneyzambia",
        "customer": {
            "email": customer_email,
            "phonenumber": customer_phone,
            "name": customer_name,
        },
        "customizations": {
            "title": title[:60],
            "description": description[:120],
        },
        "meta": meta or {},
    }
    resp = requests.post(
        f"{FLW_BASE_URL}/payments",
        json=payload,
        headers=_auth_headers(),
        timeout=15,
    )
    data = resp.json()
    if resp.status_code >= 400 or data.get("status") != "success":
        raise RuntimeError(data.get("message") or f"Flutterwave checkout error ({resp.status_code})")
    return data


def initiate_zambia_momo_push(
    *,
    tx_ref: str,
    amount: Decimal,
    phone_number: str,
    customer_name: str,
    customer_email: str,
    network: str | None = None,
    meta: dict | None = None,
) -> dict:
    local_phone = normalize_zm_phone(phone_number)
    resolved_network = network or detect_zm_network(local_phone)
    payload = {
        "tx_ref": tx_ref,
        "amount": float(amount),
        "currency": "ZMW",
        "email": customer_email,
        "phone_number": local_phone,
        "fullname": customer_name,
        "network": resolved_network,
        "meta": meta or {},
    }
    resp = requests.post(
        f"{FLW_BASE_URL}/charges?type=mobile_money_zambia",
        json=payload,
        headers=_auth_headers(),
        timeout=15,
    )
    data = resp.json()
    if resp.status_code >= 400 or data.get("status") != "success":
        raise RuntimeError(data.get("message") or f"Flutterwave MoMo push error ({resp.status_code})")
    return data


def verify_transaction(flw_tx_id: str | int) -> dict:
    resp = requests.get(
        f"{FLW_BASE_URL}/transactions/{flw_tx_id}/verify",
        headers=_auth_headers(),
        timeout=15,
    )
    data = resp.json()
    if resp.status_code >= 400 or data.get("status") != "success":
        raise RuntimeError(data.get("message") or f"Transaction verify failed ({resp.status_code})")
    return data.get("data") or {}
