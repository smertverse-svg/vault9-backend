import hmac
import os
import re
import uuid
from decimal import Decimal
import requests

FLW_BASE_URL = "https://api.flutterwave.com/v3"

PLANS = {
    # --- Individual Plans (Single-User, ZMW) ---
    "IND_PER_W": {
        "plan_code": "ind_personal_weekly",
        "label": "Vault 9 Personal (Weekly)",
        "unit_amount": Decimal("250.00"),
        "default_qty": 1,
        "duration_days": 7,
        "is_corporate": False,
        "max_seats": 1,
    },
    "IND_PER_M": {
        "plan_code": "ind_personal_monthly",
        "label": "Vault 9 Personal (Monthly)",
        "unit_amount": Decimal("1000.00"),
        "default_qty": 1,
        "duration_days": 30,
        "is_corporate": False,
        "max_seats": 1,
    },
    "IND_PER_Y": {
        "plan_code": "ind_personal_annual",
        "label": "Vault 9 Personal (Annual)",
        "unit_amount": Decimal("4800.00"),
        "default_qty": 1,
        "duration_days": 365,
        "is_corporate": False,
        "max_seats": 1,
    },
    "IND_NGO_W": {
        "plan_code": "ind_ngo_weekly",
        "label": "Vault 9 NGO Individual (Weekly)",
        "unit_amount": Decimal("500.00"),
        "default_qty": 1,
        "duration_days": 7,
        "is_corporate": False,
        "max_seats": 1,
    },
    "IND_NGO_M": {
        "plan_code": "ind_ngo_monthly",
        "label": "Vault 9 NGO Individual (Monthly)",
        "unit_amount": Decimal("2500.00"),
        "default_qty": 1,
        "duration_days": 30,
        "is_corporate": False,
        "max_seats": 1,
    },
    "IND_NGO_Y": {
        "plan_code": "ind_ngo_annual",
        "label": "Vault 9 NGO Individual (Annual)",
        "unit_amount": Decimal("10800.00"),
        "default_qty": 1,
        "duration_days": 365,
        "is_corporate": False,
        "max_seats": 1,
    },
    "IND_CORP_W": {
        "plan_code": "ind_corp_weekly",
        "label": "Vault 9 Corporate Individual (Weekly)",
        "unit_amount": Decimal("750.00"),
        "default_qty": 1,
        "duration_days": 7,
        "is_corporate": False,
        "max_seats": 1,
    },
    "IND_CORP_M": {
        "plan_code": "ind_corp_monthly",
        "label": "Vault 9 Corporate Individual (Monthly)",
        "unit_amount": Decimal("3500.00"),
        "default_qty": 1,
        "duration_days": 30,
        "is_corporate": False,
        "max_seats": 1,
    },
    "IND_CORP_Y": {
        "plan_code": "ind_corp_annual",
        "label": "Vault 9 Corporate Individual (Annual)",
        "unit_amount": Decimal("24000.00"),
        "default_qty": 1,
        "duration_days": 365,
        "is_corporate": False,
        "max_seats": 1,
    },
    # --- Business Licenses (Multi-Seat Company Accounts, ZMW) ---
    "BIZ_NGO_M": {
        "plan_code": "biz_ngo_team_monthly",
        "label": "Vault 9 NGO Team (Monthly • 15 Staff + 1 HR)",
        "unit_amount": Decimal("8500.00"),
        "default_qty": 1,
        "duration_days": 30,
        "is_corporate": True,
        "max_seats": 16,
    },
    "BIZ_NGO_Y": {
        "plan_code": "biz_ngo_team_annual",
        "label": "Vault 9 NGO Team (Annual • 15 Staff + 1 HR)",
        "unit_amount": Decimal("72000.00"),
        "default_qty": 1,
        "duration_days": 365,
        "is_corporate": True,
        "max_seats": 16,
    },
    "BIZ_SME_M": {
        "plan_code": "biz_sme_monthly",
        "label": "Vault 9 SME Business (Monthly • 25 Staff + 2 HR)",
        "unit_amount": Decimal("12000.00"),
        "default_qty": 1,
        "duration_days": 30,
        "is_corporate": True,
        "max_seats": 27,
    },
    "BIZ_SME_Y": {
        "plan_code": "biz_sme_annual",
        "label": "Vault 9 SME Business (Annual • 25 Staff + 2 HR)",
        "unit_amount": Decimal("108000.00"),
        "default_qty": 1,
        "duration_days": 365,
        "is_corporate": True,
        "max_seats": 27,
    },
    "BIZ_CORP_M": {
        "plan_code": "biz_corp_std_monthly",
        "label": "Vault 9 Corporate Standard (Monthly • 75 Staff + 5 HR)",
        "unit_amount": Decimal("28000.00"),
        "default_qty": 1,
        "duration_days": 30,
        "is_corporate": True,
        "max_seats": 80,
    },
    "BIZ_CORP_Y": {
        "plan_code": "biz_corp_std_annual",
        "label": "Vault 9 Corporate Standard (Annual • 75 Staff + 5 HR)",
        "unit_amount": Decimal("240000.00"),
        "default_qty": 1,
        "duration_days": 365,
        "is_corporate": True,
        "max_seats": 80,
    },
}

# Backwards-compatible aliases if any existing code still references PERSONAL or ENTERPRISE
PLANS["PERSONAL"] = PLANS["IND_PER_M"]
PLANS["ENTERPRISE"] = PLANS["BIZ_CORP_M"]


def get_flw_secret_key() -> str:
    return (os.environ.get("FLW_SECRET_KEY") or "").strip()


def get_flw_webhook_hash() -> str:
    return (
        os.environ.get("FLW_WEBHOOK_HASH")
        or os.environ.get("FLW_SECRET_HASH")
        or ""
    ).strip()


def verify_webhook_signature(verif_hash: str) -> bool:
    expected = get_flw_webhook_hash()
    if not expected or not verif_hash:
        return False
    return hmac.compare_digest(verif_hash.strip(), expected)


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