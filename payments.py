import hashlib
import hmac
import os
import re
import uuid
from decimal import Decimal
import requests

LENCO_BASE_URL = "https://api.lenco.co/access/v2"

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


def get_lenco_secret_key() -> str:
    return (
        os.environ.get("LENCO_SECRET_KEY")
        or os.environ.get("LENCO_API_KEY")
        or ""
    ).strip()


def get_lenco_webhook_secret() -> str:
    return (os.environ.get("LENCO_WEBHOOK_SECRET") or "").strip()


def verify_webhook_signature(raw_body: bytes, signature_header: str) -> bool:
    """
    Verifies Lenco webhook signature.
    Uses LENCO_WEBHOOK_SECRET if explicitly configured; otherwise falls back to
    HMAC-SHA512 over raw_body keyed with SHA256(LENCO_SECRET_KEY).hexdigest().
    """
    if not signature_header:
        return False
    provided = signature_header.strip()

    explicit_secret = get_lenco_webhook_secret()
    if explicit_secret:
        expected_hex = hmac.new(
            explicit_secret.encode("utf-8"),
            raw_body,
            hashlib.sha512,
        ).hexdigest()
        return hmac.compare_digest(provided.lower(), expected_hex.lower())

    api_key = get_lenco_secret_key()
    if not api_key:
        return False
    derived_key = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    expected_hex = hmac.new(
        derived_key.encode("utf-8"),
        raw_body,
        hashlib.sha512,
    ).hexdigest()
    return hmac.compare_digest(provided.lower(), expected_hex.lower())


def generate_tx_ref(prefix: str = "V9") -> str:
    clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "", prefix or "V9") or "V9"
    return f"{clean_prefix}-{uuid.uuid4().hex[:16].upper()}"


def detect_zm_network(phone: str) -> str:
    """Returns Lenco Zambia operator enum: 'mtn', 'airtel', or 'zamtel'."""
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("260"):
        digits = "0" + digits[3:]
    elif not digits.startswith("0") and len(digits) == 9:
        digits = "0" + digits
    if digits.startswith(("096", "076")):
        return "mtn"
    if digits.startswith(("097", "077")):
        return "airtel"
    if digits.startswith(("095", "075")):
        return "zamtel"
    return "mtn"


def normalize_zm_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("260") and len(digits) == 12:
        return "0" + digits[3:]
    if len(digits) == 9:
        return "0" + digits
    return digits


def _auth_headers() -> dict:
    secret = get_lenco_secret_key()
    if not secret:
        raise RuntimeError("LENCO_SECRET_KEY is not configured in environment.")
    return {
        "Authorization": f"Bearer {secret}",
        "accept": "application/json",
        "content-type": "application/json",
    }


def initiate_zambia_momo_push(
    *,
    tx_ref: str,
    amount: Decimal,
    phone_number: str,
    operator: str | None = None,
    bearer: str = "merchant",
    customer_name: str | None = None,
    customer_email: str | None = None,
    meta: dict | None = None,
) -> dict:
    """
    Initiates a Zambia mobile money collection via Lenco v2
    POST /access/v2/collections/mobile-money.
    Customer authorizes offline on handset (status typically starts as 'pay-offline').
    """
    local_phone = normalize_zm_phone(phone_number)
    resolved_operator = (operator or detect_zm_network(local_phone)).strip().lower()
    if resolved_operator not in {"mtn", "airtel", "zamtel"}:
        resolved_operator = detect_zm_network(local_phone)

    resolved_bearer = (bearer or "merchant").strip().lower()
    if resolved_bearer not in {"merchant", "customer"}:
        resolved_bearer = "merchant"

    payload = {
        "amount": float(Decimal(str(amount))),
        "reference": tx_ref,
        "phone": local_phone,
        "operator": resolved_operator,
        "country": "zm",
        "bearer": resolved_bearer,
    }
    if customer_name:
        payload["customerName"] = customer_name
    if customer_email:
        payload["customerEmail"] = customer_email
    if meta:
        payload["metadata"] = meta

    resp = requests.post(
        f"{LENCO_BASE_URL}/collections/mobile-money",
        json=payload,
        headers=_auth_headers(),
        timeout=15,
    )
    data = resp.json()
    if resp.status_code >= 400 or not data.get("status"):
        raise RuntimeError(data.get("message") or f"Lenco MoMo push error ({resp.status_code})")
    return data


def verify_transaction(reference: str) -> dict:
    """Requeries Lenco v2 collection status by your unique reference."""
    resp = requests.get(
        f"{LENCO_BASE_URL}/collections/status/{reference}",
        headers=_auth_headers(),
        timeout=15,
    )
    data = resp.json()
    if resp.status_code >= 400 or not data.get("status"):
        raise RuntimeError(data.get("message") or f"Lenco status check failed ({resp.status_code})")
    return data.get("data") or {}
def create_hosted_checkout(*args, **kwargs):
    """Deprecated Flutterwave helper retained for import compatibility."""
    raise RuntimeError(
        "Hosted checkout is not supported with Lenco v2; use initiate_zambia_momo_push()."
    )

def get_flw_webhook_hash() -> str:
    """Deprecated Flutterwave helper retained for import compatibility."""
    return get_lenco_webhook_secret()
