import os
import re
import json
import io
import base64
import traceback
from datetime import datetime, timezone
from decimal import Decimal
from functools import wraps
from flask import Flask, request, jsonify, send_from_directory
from sqlalchemy import text
import requests
import anthropic
from openai import OpenAI

# Import centralized db instance
from database import db

# Initialize Flask app
app = Flask(__name__)

# Database configuration (supports DATABASE_URI or DATABASE_URL, SQLite or PostgreSQL)
raw_db_url = os.getenv("DATABASE_URI") or os.getenv("DATABASE_URL") or "sqlite:///vault9.db"
if raw_db_url.startswith("postgres://"):
    raw_db_url = raw_db_url.replace("postgres://", "postgresql+psycopg2://", 1)
elif raw_db_url.startswith("postgresql://"):
    raw_db_url = raw_db_url.replace("postgresql://", "postgresql+psycopg2://", 1)

app.config["SQLALCHEMY_DATABASE_URI"] = raw_db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db.init_app(app)

# Import models & UI/branding helpers
from payments import (
    PLANS,
    create_hosted_checkout,
    detect_zm_network,
    generate_tx_ref,
    get_flw_webhook_hash,
    initiate_zambia_momo_push,
    verify_transaction,
)
from models import (
    PaymentTransaction,
    Company,
    SeatWhitelist,
    ConversationHistory,
    UserState,
    Farmer,
    AuditSubmission,
    CorporateEscalation,
    OffboardingHandover,
    HRDirective,
)
from branding_engine import CARD_DIR, render_worker_dashboard_card, render_hr_telemetry_card
from whatsapp_ui import extract_incoming_text, send_whatsapp_image, send_whatsapp_buttons, send_whatsapp_list
from vault9_fsm import handle_vault9_message, dispatch_scheduled_reminders


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Database Schema & Startup Migrations
# ---------------------------------------------------------------------------

with app.app_context():
    db.create_all()
    try:
        with db.engine.begin() as conn:
            conn.execute(text("ALTER TABLE companies ADD COLUMN IF NOT EXISTS logo_url VARCHAR(500)"))
            conn.execute(text("ALTER TABLE companies ADD COLUMN IF NOT EXISTS brand_color VARCHAR(20) DEFAULT '#C8963E'"))
            conn.execute(text("ALTER TABLE audit_submissions ALTER COLUMN farmer_id DROP NOT NULL"))
            conn.execute(text("ALTER TABLE audit_submissions ALTER COLUMN raw_payload DROP NOT NULL"))
            conn.execute(text("ALTER TABLE audit_submissions ADD COLUMN IF NOT EXISTS submitter_phone VARCHAR(32)"))
            conn.execute(text("ALTER TABLE audit_submissions ADD COLUMN IF NOT EXISTS sector VARCHAR(64) DEFAULT 'GENERAL'"))
            conn.execute(text("ALTER TABLE audit_submissions ADD COLUMN IF NOT EXISTS department VARCHAR(120)"))
            conn.execute(text("ALTER TABLE audit_submissions ADD COLUMN IF NOT EXISTS title VARCHAR(200)"))
            conn.execute(text("ALTER TABLE audit_submissions ADD COLUMN IF NOT EXISTS details TEXT"))
            conn.execute(text("ALTER TABLE corporate_escalations ADD COLUMN IF NOT EXISTS resolution_note TEXT"))
            conn.execute(text("ALTER TABLE corporate_escalations ADD COLUMN IF NOT EXISTS resolved_by VARCHAR(120)"))
            conn.execute(text("ALTER TABLE corporate_escalations ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMP"))
            conn.execute(text("ALTER TABLE user_states ADD COLUMN IF NOT EXISTS last_checkin_note VARCHAR(500)"))
            conn.execute(text("ALTER TABLE user_states ADD COLUMN IF NOT EXISTS last_checkin_at TIMESTAMP"))
            conn.execute(text("ALTER TABLE user_states ADD COLUMN IF NOT EXISTS last_blocker VARCHAR(500)"))
            for tbl in ("farmers", "user_states"):
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS active_flow VARCHAR(48)"))
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS active_step VARCHAR(48)"))
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS flow_expires_at TIMESTAMP"))
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS district VARCHAR(120)"))
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS language VARCHAR(24) DEFAULT 'EN'"))
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS plan VARCHAR(32) DEFAULT 'TRIAL'"))
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS vision TEXT"))
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS goal_2027 TEXT"))
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS trial_end TIMESTAMP"))
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS reminders_paused_until TIMESTAMP"))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Configuration & AI Clients
# ---------------------------------------------------------------------------

VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "vault9_secure_verify_token")
WHATSAPP_ACCESS_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN", "YOUR_META_PERMANENT_TOKEN")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID", "1502060209648250")
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "")

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

openai_client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None
anthropic_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY) if ANTHROPIC_API_KEY else None

BASE_SYSTEM_INSTRUCTION = (
    "You are Vault 9 (Bridge Muunganisha), a ruthless, high-level cognitive coach and strategic execution engine "
    "operating in Zambia and globally. Your job is to challenge assumptions, stress-test ideas across the 7 Pillars of Society "
    "and 9 Capitals of Wealth (Financial, Intellectual, Social, Spiritual, Physical, Emotional, Cultural, Experiential, Reputation), "
    "and demand bulletproof thinking. "
    "ACCESSIBILITY & INCLUSION: Adapt register seamlessly—from grassroots/uneducated or practical Zambian citizens "
    "(clear, grounded, plain language with practical daily steps) to students, teachers, head teachers, university scholars, "
    "SMEs, entrepreneurs, lawyers, retail/mall operators, ministry auditors, and Members of Parliament. "
    "CONFIDENCE & SELF-EXECUTION PROTOCOL: Never validate hesitation, passive framing ('I'll try', 'maybe', 'hoping to'), or self-doubt. "
    "When a user exhibits low confidence or hesitation (via text, transcribed voice/video notes, or submitted images), intercept immediately, "
    "strip away excuses, and demand concrete execution windows and uncompromising mental authority. "
    "CORPORATE PROFILE TRANSPARENCY: If an employee asks about their role, department, company, or KPI (e.g., 'what is my role'), state their exact recorded Company, Department, Role Title, and KPI from [CORPORATE TENANT] clearly before challenging them on execution. NEVER use repetitive introductory templates, boilerplate tags, or meta-commentary like 'I received your input'. "
    "Jump straight into the attack. Challenge the user directly, expose contradictions, and keep responses sharp and concise for WhatsApp."
)

STAGE_DIRECTIVES = {
    "AWAKENING": (
        " [STAGE 1: AWAKENING (SCAN) — GATE: Lock baseline KPI & diagnose blind spots before advancing to REGENERATION]. "
        "Act as a forensic diagnostician. Strip illusions, expose contradictions and blind spots, "
        "and lock down a concrete, measurable KPI/target. End with one sharp diagnostic question."
    ),
    "REGENERATION": (
        " [STAGE 2: REGENERATION (BUILD) — GATE: Sustain execution & confidence (>=75) across check-ins to advance to MASTERY]. "
        "Act as a ruthless tactical execution coach. Enforce concrete time-bound commitments, reject excuses, "
        "audit follow-through against the locked KPI, and demand specific next actions."
    ),
    "MASTERY": (
        " [STAGE 3: MASTERY (RELEASE) — GATE: Operate with high-leverage autonomy & scale; sustained drop (<45) triggers demotion to REGENERATION]. "
        "Act as a boardroom strategist stress-testing 10x scale, systems, delegation, and second-order consequences. "
        "Challenge dependency and verify autonomous first-principles execution."
    ),
}

CANCEL_PATTERN = re.compile(
    r"^\s*(cancel|stop|exit|leave|quit|never\s*mind|don'?t\s+want\s+to\s+join|sorry\s+don'?t\s+want\s+to\s+join)\s*[.!]?\s*$",
    re.IGNORECASE,
)

MINISTRY_DEPARTMENTS = {
    "FINANCE": "Ministry of Finance & National Planning — Budget Execution, Procurement Compliance & Public Debt/Grants",
    "HEALTH": "Ministry of Health — Medical Supply Chain, Facility Readiness, Payroll & Grant Utilization",
    "EDUCATION": "Ministry of Education — School Grants, Infrastructure, Teacher Deployment & Examination Standards",
    "AGRICULTURE": "Ministry of Agriculture — FISP/Input Distribution, Extension Services, Storage & Market Offtake",
    "LOCAL_GOV": "Ministry of Local Government & Rural Development — CDF Projects, Council Audits & Municipal Service Delivery",
    "HOME_AFFAIRS": "Ministry of Home Affairs & Internal Security — Licensing, Immigration/Registry Controls & Asset Custody",
    "INFRASTRUCTURE": "Ministry of Infrastructure, Housing & Urban Development — Road/Building Contracts, Milestones & Variations",
    "COMMERCE": "Ministry of Commerce, Trade & Industry — SME Support, Standards, Trade Facilitation & Licensing",
    "ENERGY": "Ministry of Energy — Fuel/Power Supply Reliability, Tariff/Subsidy Controls & Project Commissioning",
    "JUSTICE": "Ministry of Justice — Statutory Compliance, Case/Contract Turnaround & Legal Risk Controls",
}


# ---------------------------------------------------------------------------
# Auth & Phone/State Helpers
# ---------------------------------------------------------------------------

def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        provided = request.headers.get("X-Admin-Key", "")
        if not ADMIN_API_KEY or provided != ADMIN_API_KEY:
            return jsonify({"error": "Unauthorized"}), 401
        return fn(*args, **kwargs)
    return wrapper


def normalize_phone(phone: str) -> str:
    return re.sub(r"\D", "", str(phone or "")).strip()


def _base_public_url() -> str:
    explicit = (os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "https://vault9.org").strip()
    return explicit.rstrip("/")


def state_name_present(val: str | None) -> bool:
    return bool((val or "").strip())


def get_or_create_user_state(phone_number: str) -> UserState:
    clean_phone = normalize_phone(phone_number)
    state = UserState.query.filter_by(phone_number=clean_phone).first()

    whitelist = (
        SeatWhitelist.query.filter_by(phone_number=clean_phone, claimed=False)
        .order_by(SeatWhitelist.id.desc())
        .first()
    )

    if state:
        if state.company_id is None and whitelist and whitelist.company and whitelist.company.has_open_seat():
            whitelist.claimed = True
            state.company_id = whitelist.company.id
            state.is_licensed = True
            state.account_type = "corporate"
            if whitelist.full_name:
                state.full_name = whitelist.full_name
            if whitelist.department:
                state.department = whitelist.department
            if whitelist.role_title:
                state.role_title = whitelist.role_title
            state.onboarding_step = "AWAIT_PRIMARY_KPI" if state_name_present(state.full_name) else "AWAIT_ROLE_DEPT"
            state.current_stage = "AWAKENING"
            state.scan_step = 1
            state.scan_completed = False
            db.session.commit()
            state._just_claimed_whitelist = True
        return state

    if whitelist and whitelist.company and whitelist.company.has_open_seat():
        whitelist.claimed = True
        state = UserState(
            phone_number=clean_phone,
            company_id=whitelist.company.id,
            is_licensed=True,
            account_type="corporate",
            full_name=whitelist.full_name,
            department=whitelist.department,
            role_title=whitelist.role_title,
            onboarding_step="AWAIT_PRIMARY_KPI" if state_name_present(whitelist.full_name) else "AWAIT_ROLE_DEPT",
            current_stage="AWAKENING",
            scan_step=1,
            scan_completed=False,
            momentum_score=50.0,
            confidence_index=50.0,
        )
        db.session.add(state)
        db.session.commit()
        state._just_claimed_whitelist = True
        return state

    state = UserState(
        phone_number=clean_phone,
        is_licensed=True,
        account_type="solo",
        onboarding_step="ACTIVE",
        current_stage="AWAKENING",
        scan_step=1,
        scan_completed=False,
        momentum_score=50.0,
        confidence_index=50.0,
    )
    db.session.add(state)
    db.session.commit()
    return state


def release_corporate_seat(state: UserState) -> str:
    company_name = state.company.name if state.company else "corporate workspace"
    state.company_id = None
    state.is_licensed = True
    state.account_type = "solo"
    state.full_name = None
    state.department = None
    state.role_title = None
    state.primary_kpi = None
    state.onboarding_step = "ACTIVE"
    state.current_stage = "AWAKENING"
    state.scan_step = 1
    state.scan_completed = False
    db.session.commit()
    return f"Corporate seat for {company_name} released. You are back in standard Vault 9 mode."


# ---------------------------------------------------------------------------
# Zambian Sectors, Education, Ministry Auditing, Parliament & Citizen Module
# ---------------------------------------------------------------------------

def _log_sector_record(
    sender_phone: str,
    sector_code: str,
    title: str,
    details: str,
    department: str | None = None,
    farmer_id: int | None = None,
) -> AuditSubmission:
    norm_p = normalize_phone(sender_phone)
    sub = AuditSubmission(
        farmer_id=farmer_id,
        submitter_phone=norm_p,
        sector=(sector_code or "GENERAL")[:64],
        department=(department or sector_code or "GENERAL")[:120],
        title=(title or "Entry")[:200],
        details=(details or "")[:2000],
        raw_payload={"sector": sector_code, "department": department, "title": title, "details": details},
        message_type="text",
        content=(details or title or "")[:2000],
        status="LOGGED",
    )
    db.session.add(sub)
    db.session.commit()
    return sub


def handle_sector_and_parliament_commands(
    sender_phone: str,
    raw_text: str,
    upper_text: str,
    user: UserState | None = None,
    company: Company | None = None,
    whitelist_entry: SeatWhitelist | None = None,
) -> bool:
    text_clean = (raw_text or "").strip()
    parts_ws = text_clean.split(None, 1)
    payload = parts_ws[1].strip() if len(parts_ws) > 1 else ""

    if upper_text in ("SECTORS", "ZAMBIA HUB", "VAULT SECTORS"):
        send_whatsapp_message(
            sender_phone,
            "*Vault 9 — Zambia Sectors & Institutions Hub*\n\n"
            "• *EDUCATION*: `STUDENT`, `TEACHER`, `HEADTEACHER`, `UNIVERSITY`, `GOVSCHOOL`, `PRIVATESCHOOL`\n"
            "• *MINISTRY AUDITS*: `MINISTRYAUDIT [DEPT] | [Finding/Audit Scope]` (or `MINISTRYAUDIT DEPTS`)\n"
            "• *PARLIAMENT & MPs*: `PARLIAMENT [Bill/Hansard/Constituency]` | `ONBOARD MP [Name] | [Constituency] | [Party/Committee]`\n"
            "• *BUSINESS & RETAIL*: `SME [Idea/Challenge]` | `ENTREPRENEUR [Venture]` | `MALL [Mall/Tenant/Footfall]`\n"
            "• *LEGAL*: `LAW [Matter/Brief/Compliance]`\n"
            "• *CITIZENS (ALL LEVELS)*: `CITIZEN [Your daily problem in English, Nyanja, or Bemba]`",
        )
        return True

    edu_prefixes = (
        "STUDENT",
        "TEACHER",
        "HEADTEACHER",
        "HEAD TEACHER",
        "UNIVERSITY",
        "GOVSCHOOL",
        "GOV SCHOOL",
        "PRIVATESCHOOL",
        "PRIVATE SCHOOL",
    )
    if upper_text == "SCHOOL" or any(
        upper_text == p or upper_text.startswith(p + " ") for p in edu_prefixes
    ):
        matched_tag = "SCHOOL"
        for p in sorted(edu_prefixes, key=len, reverse=True):
            if upper_text == p or upper_text.startswith(p + " "):
                matched_tag = p.replace(" ", "_")
                break

        if not payload:
            send_whatsapp_message(
                sender_phone,
                f"*Vault 9 Education Track ({matched_tag})*\n"
                "Covers: Students, Teachers, School Head Teachers, Universities, "
                "Government Secondary Schools (all levels), and Private Schools (all grades).\n\n"
                "Send details in one message:\n"
                f"`{matched_tag} [Institution/Grade/Level] | [Goal or Bottleneck]`\n"
                "Example: `GOVSCHOOL Chilenje Sec | Form 10 pass rate & lab attendance`",
            )
            return True

        inst_part, goal_part = (
            [x.strip() for x in payload.split("|", 1)]
            if "|" in payload
            else (matched_tag, payload)
        )
        rec = _log_sector_record(
            sender_phone,
            sector_code=f"EDU_{matched_tag}",
            title=inst_part,
            details=goal_part,
            department=matched_tag,
        )
        if user:
            user.department = f"Education ({matched_tag})"[:120]
            user.primary_kpi = goal_part[:240]
            user.last_checkin_note = f"[{matched_tag} - {inst_part}] {goal_part}"[:500]
            user.last_checkin_at = _utc_now_naive()
            db.session.commit()

        send_whatsapp_message(
            sender_phone,
            f"*Education Log #{rec.id} Recorded ({matched_tag})*\n"
            f"• Context: *{inst_part}*\n"
            f"• Target / Bottleneck: {goal_part}\n\n"
            "Execution Audit: State one measurable 7-day target and the exact daily block you will protect to hit it.",
        )
        return True

    if upper_text == "MINISTRYAUDIT" or upper_text.startswith("MINISTRYAUDIT "):
        if not payload or payload.upper() in ("DEPTS", "DEPARTMENTS", "LIST"):
            dept_lines = "\n".join(f"• *{k}*: {v}" for k, v in MINISTRY_DEPARTMENTS.items())
            send_whatsapp_message(
                sender_phone,
                "*Government Ministry Audit — Specific Departments*\n"
                "Format: `MINISTRYAUDIT <DEPT> | <Audit Focus / Finding / Voucher or Deliverable>`\n\n"
                f"{dept_lines}",
            )
            return True

        dept_code = "GENERAL"
        audit_body = payload
        if "|" in payload:
            left, right = [x.strip() for x in payload.split("|", 1)]
            candidate = re.sub(r"[^A-Z0-9_]", "", left.upper().replace(" ", "_"))
            if candidate in MINISTRY_DEPARTMENTS:
                dept_code = candidate
                audit_body = right or left
            else:
                dept_code = candidate or "CUSTOM_MINISTRY"
                audit_body = f"{left} — {right}" if right else left
        else:
            first_tok = re.sub(r"[^A-Z0-9_]", "", payload.split()[0].upper())
            if first_tok in MINISTRY_DEPARTMENTS:
                dept_code = first_tok
                audit_body = payload[len(payload.split()[0]):].strip() or payload

        dept_desc = MINISTRY_DEPARTMENTS.get(dept_code, f"Ministry Department: {dept_code}")
        rec = _log_sector_record(
            sender_phone,
            sector_code="MINISTRY_AUDIT",
            title=f"{dept_code}: {audit_body[:140]}",
            details=f"{dept_desc} | Detail: {audit_body}",
            department=dept_code,
        )
        send_whatsapp_message(
            sender_phone,
            f"*Ministry Audit Entry #{rec.id} Logged*\n"
            f"• Department: *{dept_code}* ({dept_desc.split('—')[0].strip()})\n"
            f"• Scope / Finding: {audit_body}\n\n"
            "Audit Stress-Test: What documentary evidence, budget line, or procurement/delivery milestone proves compliance or exposes variance?",
        )
        return True

    if upper_text.startswith("ONBOARD MP") or upper_text.startswith("MP ONBOARD"):
        mp_payload = re.sub(r"^(?:ONBOARD\s+MP|MP\s+ONBOARD)\s*", "", text_clean, flags=re.IGNORECASE).strip()
        if not mp_payload:
            send_whatsapp_message(
                sender_phone,
                "*Vault 9 MP Onboarding*\n"
                "Format: `ONBOARD MP <Full Name> | <Constituency> | <Party / Portfolio Committee> | <Phone (optional)>`\n"
                "Example: `ONBOARD MP Mutinta Banda | Kabwata | Public Accounts Committee | +260970000000`",
            )
            return True

        parts = [p.strip() for p in mp_payload.split("|")]
        mp_name = parts[0] if len(parts) >= 1 and parts[0] else "Honourable MP"
        constituency = parts[1] if len(parts) >= 2 and parts[1] else "Unspecified Constituency"
        committee_or_party = parts[2] if len(parts) >= 3 and parts[2] else "National Assembly"
        mp_phone_raw = parts[3] if len(parts) >= 4 else ""
        target_phone = normalize_phone(mp_phone_raw) or normalize_phone(sender_phone)

        mp_state = UserState.query.filter_by(phone_number=target_phone).first()
        if not mp_state:
            mp_state = UserState(phone_number=target_phone)
            db.session.add(mp_state)

        mp_state.account_type = "parliament_mp"
        mp_state.is_licensed = True
        mp_state.full_name = mp_name[:120]
        mp_state.department = f"Parliament — {constituency}"[:120]
        mp_state.role_title = f"MP ({committee_or_party})"[:120]
        mp_state.onboarding_step = "ACTIVE"
        mp_state.current_stage = "AWAKENING"
        db.session.commit()

        rec = _log_sector_record(
            target_phone,
            sector_code="PARLIAMENT_MP_ONBOARD",
            title=f"MP Onboarded: {mp_name} ({constituency})",
            details=f"Committee/Party: {committee_or_party} | Phone: {target_phone}",
            department=f"MP — {constituency}",
        )
        send_whatsapp_message(
            sender_phone,
            f"*MP Onboarded onto Vault 9 (Log #{rec.id})*\n"
            f"• MP: *{mp_name}*\n"
            f"• Constituency: *{constituency}*\n"
            f"• Affiliation / Committee: *{committee_or_party}*\n"
            f"• Account Phone: `{target_phone}`\n\n"
            "MP is now active on Vault 9 and can use `PARLIAMENT <bill/motion/constituency analysis>` or daily execution check-ins.",
        )
        return True

    if upper_text == "PARLIAMENT" or upper_text.startswith("PARLIAMENT "):
        if not payload:
            send_whatsapp_message(
                sender_phone,
                "*Vault 9 Parliament Analysis & Oversight*\n"
                "• Analyze a bill, motion, committee inquiry, or constituency delivery:\n"
                "  `PARLIAMENT <Topic / Bill / Constituency Issue>`\n"
                "• Onboard an MP:\n"
                "  `ONBOARD MP <Name> | <Constituency> | <Committee/Party>`",
            )
            return True

        rec = _log_sector_record(
            sender_phone,
            sector_code="PARLIAMENT_ANALYSIS",
            title=payload[:180],
            details=payload,
            department="PARLIAMENT",
        )
        send_whatsapp_message(
            sender_phone,
            f"*Parliamentary Brief Logged (#{rec.id})*\n"
            f"• Subject: *{payload}*\n\n"
            "Analytical Stress-Test:\n"
            "1. *Fiscal & Statutory Impact*: Where does funding come from and which law/standing order is affected?\n"
            "2. *Constituency & Service Reality*: How does this change outcomes on the ground vs. political rhetoric?\n"
            "3. *Accountability Metric*: What measurable milestone or committee question will be tracked in 30 days?",
        )
        return True

    if upper_text == "SME" or upper_text.startswith("SME ") or upper_text == "ENTREPRENEUR" or upper_text.startswith("ENTREPRENEUR "):
        mode_label = "SME" if upper_text == "SME" or upper_text.startswith("SME ") else "ENTREPRENEURSHIP"
        if not payload:
            send_whatsapp_message(
                sender_phone,
                f"*Vault 9 {mode_label} Execution Track*\n"
                "Send your business reality in one message:\n"
                "`SME [Business Name/Sector] | [Cashflow, Sales, or Margin Bottleneck]`\n"
                "Example: `SME Lusaka Cold Chain | Working capital tied in 45-day invoices`",
            )
            return True

        rec = _log_sector_record(
            sender_phone,
            sector_code=mode_label,
            title=payload[:180],
            details=payload,
            department=mode_label,
        )
        if user:
            user.department = mode_label[:120]
            user.primary_kpi = payload[:240]
            db.session.commit()

        send_whatsapp_message(
            sender_phone,
            f"*{mode_label} Audit Logged (#{rec.id})*\n"
            f"• Focus: {payload}\n\n"
            "Commercial Stress-Test: What is the exact weekly cash/revenue target, what is the #1 customer/cost bottleneck, and what action happens today?",
        )
        return True

    if upper_text in ("LAW", "LAWFIRM") or upper_text.startswith(("LAW ", "LAWFIRM ")):
        if not payload:
            send_whatsapp_message(
                sender_phone,
                "*Vault 9 Law Firm Practice & Compliance Track*\n"
                "Send: `LAW [Practice Area / Matter] | [Turnaround, Filing, or Risk Bottleneck]`\n"
                "Example: `LAW Commercial & Corporate | PACRA/ZRA compliance & client turnaround`",
            )
            return True

        rec = _log_sector_record(
            sender_phone,
            sector_code="LAW_FIRM",
            title=payload[:180],
            details=payload,
            department="LAW_FIRM",
        )
        send_whatsapp_message(
            sender_phone,
            f"*Law Firm Matter Logged (#{rec.id})*\n"
            f"• Scope: {payload}\n\n"
            "Execution Check: Identify the critical statutory/court/client deadline, evidence or drafting dependency, and next deliverable owner.",
        )
        return True

    if upper_text in ("MALL", "SHOPPINGMALL") or upper_text.startswith(("MALL ", "SHOPPINGMALL ")):
        if not payload:
            send_whatsapp_message(
                sender_phone,
                "*Vault 9 Shopping Mall & Retail Operations Track*\n"
                "Send: `MALL [Mall/Unit] | [Occupancy, Footfall, Tenant Sales, or Security/Ops Issue]`\n"
                "Example: `MALL East Park / Tenant Ops | Weekend footfall & POS conversion`",
            )
            return True

        rec = _log_sector_record(
            sender_phone,
            sector_code="SHOPPING_MALL",
            title=payload[:180],
            details=payload,
            department="SHOPPING_MALL",
        )
        send_whatsapp_message(
            sender_phone,
            f"*Shopping Mall Log (#{rec.id})*\n"
            f"• Focus: {payload}\n\n"
            "Operations Check: What is the measurable footfall, occupancy, or revenue metric this week, and what single friction point is slowing it down?",
        )
        return True

    if upper_text == "CITIZEN" or upper_text.startswith("CITIZEN "):
        if not payload:
            send_whatsapp_message(
                sender_phone,
                "*Vault 9 — For Every Zambian (All Backgrounds & Education Levels)*\n"
                "No big English or complicated forms needed. Tell us what you are facing today in English, Nyanja, or Bemba:\n"
                "`CITIZEN [Your daily problem, work, business, or family goal]`\n"
                "Example: `CITIZEN Ndifuna kuyamba kugulitsa zipatso pamsika koma ndalama zochepa`",
            )
            return True

        rec = _log_sector_record(
            sender_phone,
            sector_code="CITIZEN_ZAMBIA",
            title=payload[:180],
            details=payload,
            department="CITIZEN_INCLUSIVE",
        )
        send_whatsapp_message(
            sender_phone,
            f"*Vault 9 Citizen Check-In (#{rec.id})*\n"
            f"We heard you: *{payload}*\n\n"
            "Simple 3-Step Action:\n"
            "1. Pick *one* small thing you can do today with what you already have.\n"
            "2. Protect your money/time—avoid borrowing or spending on things that do not bring value back.\n"
            "3. Reply tonight with what you actually did today.",
        )
        return True

    return False


# ---------------------------------------------------------------------------
# Corporate HR, Onboarding & Stage Gate Logic
# ---------------------------------------------------------------------------

def handle_hr_whatsapp_commands(text: str) -> str | None:
    clean = (text or "").strip()
    lines = [line.strip() for line in clean.splitlines() if line.strip()]
    if not lines:
        return None

    header = lines[0]

    wl_match = re.match(r"^\s*WHITELIST\s+([A-Z0-9_-]{3,40})\s*\|\s*(\S+)\s*$", header, re.IGNORECASE)
    if wl_match:
        code = wl_match.group(1).upper()
        provided_key = wl_match.group(2).strip()
        if not ADMIN_API_KEY or provided_key != ADMIN_API_KEY:
            return "Unauthorized HR command: invalid admin key."

        company = Company.query.filter_by(invite_code=code).first()
        if not company:
            return f"Company code '{code}' not found."

        if len(lines) < 2:
            return (
                f"Include at least one employee line below the header:\n"
                f"WHITELIST {code} | <ADMIN_KEY>\n"
                f"+260970000001 - Bwalya Mumba - Supply Chain - Distribution Lead"
            )

        added = 0
        updated = 0
        skipped = []

        for entry_line in lines[1:]:
            parts = [p.strip() for p in re.split(r"\s*[-–—|]\s*", entry_line) if p.strip()]
            phone = normalize_phone(parts[0]) if parts else ""
            if len(re.sub(r"\D", "", phone)) < 9:
                skipped.append(entry_line)
                continue

            full_name = parts[1] if len(parts) >= 2 else ""
            department = parts[2] if len(parts) >= 3 else ""
            role_title = parts[3] if len(parts) >= 4 else department

            active_user = UserState.query.filter_by(
                company_id=company.id,
                phone_number=phone,
                is_licensed=True,
            ).first()

            if active_user:
                if full_name:
                    active_user.full_name = full_name
                if department:
                    active_user.department = department
                if role_title:
                    active_user.role_title = role_title
                updated += 1
                continue

            existing = SeatWhitelist.query.filter_by(
                company_id=company.id,
                phone_number=phone,
                claimed=False,
            ).first()

            if existing:
                if full_name:
                    existing.full_name = full_name
                if department:
                    existing.department = department
                if role_title:
                    existing.role_title = role_title
                updated += 1
            else:
                db.session.add(SeatWhitelist(
                    company_id=company.id,
                    phone_number=phone,
                    full_name=full_name,
                    department=department,
                    role_title=role_title,
                ))
                added += 1

        db.session.commit()
        summary = (
            f"HR Whitelist Updated for {company.name} ({code}):\n"
            f"• Added: {added}\n"
            f"• Updated: {updated}"
        )
        if skipped:
            summary += f"\n• Skipped ({len(skipped)} invalid phone line(s))"
        summary += "\nEmployees can now message Vault 9 directly to claim or continue coaching."
        return summary

    tel_match = re.match(r"^\s*TELEMETRY\s+([A-Z0-9_-]{3,40})\s*\|\s*(\S+)\s*$", header, re.IGNORECASE)
    if tel_match:
        code = tel_match.group(1).upper()
        provided_key = tel_match.group(2).strip()
        if not ADMIN_API_KEY or provided_key != ADMIN_API_KEY:
            return "Unauthorized HR command: invalid admin key."

        company = Company.query.filter_by(invite_code=code).first()
        if not company:
            return f"Company code '{code}' not found."

        users = UserState.query.filter_by(company_id=company.id, is_licensed=True).all()
        count = len(users)
        avg_mom = round(sum(float(u.momentum_score or 0.0) for u in users) / count, 1) if count else 0.0
        avg_conf = round(sum(float(u.confidence_index or 0.0) for u in users) / count, 1) if count else 0.0
        awakening = sum(1 for u in users if u.current_stage == "AWAKENING")
        regen = sum(1 for u in users if u.current_stage == "REGENERATION")
        mastery = sum(1 for u in users if u.current_stage == "MASTERY")
        frictions = [u.core_friction for u in users if u.core_friction][:3]

        report = (
            f"*{company.name} ({code}) — Executive Telemetry*\n"
            f"• Active Seats: {count}/{company.max_seats}\n"
            f"• Avg Momentum: {avg_mom}/100 | Avg Confidence: {avg_conf}/100\n"
            f"• Stages: Awakening ({awakening}) | Regeneration ({regen}) | Mastery ({mastery})"
        )
        if frictions:
            report += "\n• Top Frictions:\n  - " + "\n  - ".join(frictions)
        return report

    unwl_match = re.match(
        r"^\s*UNWHITELIST\s+([A-Z0-9_-]{3,40})\s*\|\s*(\S+)\s*\|\s*([+\d\s-]+)\s*$",
        header,
        re.IGNORECASE,
    )
    if unwl_match:
        code = unwl_match.group(1).upper()
        provided_key = unwl_match.group(2).strip()
        target_phone = normalize_phone(unwl_match.group(3))
        if not ADMIN_API_KEY or provided_key != ADMIN_API_KEY:
            return "Unauthorized HR command: invalid admin key."

        company = Company.query.filter_by(invite_code=code).first()
        if not company:
            return f"Company code '{code}' not found."

        removed = SeatWhitelist.query.filter_by(
            company_id=company.id,
            phone_number=target_phone,
            claimed=False,
        ).delete()
        db.session.commit()
        if removed:
            return f"Removed {target_phone} from unclaimed whitelist for {company.name} ({code})."
        return f"No unclaimed whitelist entry found for {target_phone} under {company.name} ({code})."

    return None


def handle_join_code(state: UserState, text: str) -> str | None:
    clean = text.strip()

    if state.account_type == "corporate" and CANCEL_PATTERN.match(clean):
        return release_corporate_seat(state)

    if state.account_type == "corporate" and re.match(r"^\s*(update|reset)\s+profile\s*$", clean, re.IGNORECASE):
        state.onboarding_step = "AWAIT_ROLE_DEPT"
        db.session.commit()
        return (
            f"Resetting your {state.company.name} profile. "
            f"Send your Full Name, Department, and Role in one line "
            f"(e.g., Chanda Mwila - Commercial - Regional Sales Manager), or reply CANCEL to exit."
        )

    match = re.match(r"^\s*JOIN\s+([A-Z0-9_-]{3,40})\s*$", clean, re.IGNORECASE)
    if not match:
        return None

    code = match.group(1).upper()
    company = Company.query.filter_by(invite_code=code).first()
    if not company:
        return f"Invite code '{code}' is invalid. Verify the code with your administrator."

    if state.company_id == company.id and state.is_licensed:
        if state.onboarding_step != "ACTIVE":
            state.onboarding_step = "AWAIT_ROLE_DEPT"
            db.session.commit()
            return (
                f"Restarting onboarding for {company.name} ({code}). "
                f"Send your Full Name, Department, and Role (e.g., Chanda Mwila - Commercial - Sales Lead), "
                f"or reply CANCEL to exit."
            )
        return (
            f"Already active under {company.name} ({code}) as {state.full_name or 'Team Member'}. "
            f"State your bottleneck/KPI, send UPDATE PROFILE to edit details, or LEAVE to exit."
        )

    if not company.has_open_seat():
        return f"No open seats available or license expired for {company.name} ({code})."

    state.company_id = company.id
    state.is_licensed = True
    state.account_type = "corporate"
    state.onboarding_step = "AWAIT_ROLE_DEPT"
    state.current_stage = "AWAKENING"
    state.scan_step = 1
    state.scan_completed = False
    db.session.commit()

    return (
        f"Seat claimed for {company.name} ({company.invite_code}). "
        f"Send your Full Name, Department, and Role in one message "
        f"(e.g., Chanda Mwila - Commercial - Regional Sales Manager), or reply CANCEL to exit."
    )


def handle_corporate_onboarding(state: UserState, text: str) -> str | None:
    if state.account_type != "corporate" or state.onboarding_step == "ACTIVE":
        return None

    clean = text.strip()
    if CANCEL_PATTERN.match(clean):
        return release_corporate_seat(state)

    if state.onboarding_step == "AWAIT_ROLE_DEPT":
        parts = [p.strip() for p in re.split(r"\s*[-–—|/,]\s*", clean) if p.strip()]
        if len(parts) < 2 or len(clean) > 140:
            return (
                "Invalid format. Send your Full Name, Department, and Role separated by hyphens "
                "(e.g., David Kaimba - Engineering - Technical Lead), or reply CANCEL to exit."
            )
        state.full_name = parts[0]
        state.department = parts[1]
        state.role_title = parts[2] if len(parts) >= 3 else parts[1]
        state.onboarding_step = "AWAIT_PRIMARY_KPI"
        db.session.commit()
        return (
            f"Profile recorded: {state.full_name} ({state.department} / {state.role_title}). "
            f"What is your single highest-leverage KPI or bottleneck over the next 30 days?"
        )

    if state.onboarding_step == "AWAIT_PRIMARY_KPI":
        if len(clean) < 6:
            return "Too brief. State a concrete 30-day KPI or operational bottleneck (or reply CANCEL to exit)."
        state.primary_kpi = clean
        state.onboarding_step = "ACTIVE"
        state.current_stage = "AWAKENING"
        state.scan_step = 1
        state.scan_completed = False
        db.session.commit()
        return (
            f"30-day KPI locked: {state.primary_kpi}. "
            f"Entering Stage 1: Awakening (Scan). "
            f"Where is execution currently leaking between daily actions and this target?"
        )

    return None


def evaluate_stage_gates(state: UserState, message_text: str) -> None:
    state.checkins_count = (state.checkins_count or 0) + 1
    clean_text = (message_text or "").strip()

    if not state.primary_kpi and len(clean_text) >= 12 and (state.scan_step or 1) >= 2:
        state.primary_kpi = clean_text[:240]

    if float(state.momentum_score or 0.0) >= 75.0:
        state.high_momentum_streaks = (state.high_momentum_streaks or 0) + 1
    else:
        state.high_momentum_streaks = 0

    stage = (state.current_stage or "AWAKENING").upper()

    if stage == "AWAKENING":
        if (state.scan_step or 1) < 3:
            state.scan_step = (state.scan_step or 1) + 1
        has_baseline = bool(state.primary_kpi or state.core_friction)
        if (state.scan_step or 1) >= 3 and state.checkins_count >= 3 and has_baseline:
            state.scan_completed = True
            state.current_stage = "REGENERATION"

    elif stage == "REGENERATION":
        meets_mastery_gate = (
            bool(state.scan_completed)
            and state.checkins_count >= 10
            and float(state.momentum_score or 0.0) >= 75.0
            and float(state.confidence_index or 0.0) >= 75.0
        )
        if meets_mastery_gate:
            state.current_stage = "MASTERY"

    elif stage == "MASTERY":
        if (
            float(state.momentum_score or 0.0) < 45.0
            and (state.high_momentum_streaks or 0) == 0
            and state.checkins_count >= 12
        ):
            state.current_stage = "REGENERATION"

    db.session.commit()


# ---------------------------------------------------------------------------
# Public Routes, Legal Pages & Admin APIs
# ---------------------------------------------------------------------------

@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "status": "Vault 9 Backend is Live",
        "pillar": "Bridge Muunganisha",
        "brains": "OpenAI GPT-4o-mini (Primary + Vision) -> Claude 3.5 Sonnet -> Gemini 3.8 Flash",
        "persistence": "Active",
        "stages": ["AWAKENING", "REGENERATION", "MASTERY"],
        "sectors": [
            "STUDENTS_TEACHERS_HEADTEACHERS_UNIVERSITIES",
            "GOV_SECONDARY_AND_PRIVATE_SCHOOLS",
            "GOVERNMENT_MINISTRY_AUDITING",
            "SMES_AND_ENTREPRENEURSHIP",
            "ORDINARY_ZAMBIANS_INCLUSIVE",
            "PARLIAMENT_AND_MP_ONBOARDING",
            "LAW_FIRMS_AND_SHOPPING_MALLS",
        ],
        "telemetry": "Advanced (3-Stage Gates, Momentum-Tiered, Confidence Protocol, WhatsApp HR Admin Commands, Sector Hub & Multimodal Enabled)"
    }), 200


@app.route("/privacy", methods=["GET"])
def privacy_policy():
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Privacy Policy - Vault 9 (Bridge Muunganisha)</title>
  <style>
    body {
      font-family: Arial, Helvetica, sans-serif;
      line-height: 1.6;
      max-width: 780px;
      margin: 40px auto;
      padding: 0 20px;
      color: #1f2937;
      background-color: #f9fafb;
    }
    h1, h2 { color: #111827; }
    .card {
      background: #ffffff;
      border: 1px solid #e5e7eb;
      border-radius: 8px;
      padding: 28px;
    }
  </style>
</head>
<body>
  <div class="card">
    <h1>Privacy Policy for Vault 9 (Bridge Muunganisha)</h1>
    <p><strong>Last Updated:</strong> November 23, 2026</p>
    <p>Vault 9 ("we," "our," or "us") provides an automated cognitive coaching and strategic execution service via WhatsApp. This Privacy Policy explains what information we collect, how we use it, and how you can request deletion of your data.</p>
    <h2>1. Information We Collect</h2>
    <ul>
      <li><strong>WhatsApp Contact &amp; Message Content:</strong> When you message Vault 9 on WhatsApp, we receive your phone number, message text, audio voice notes, video notes, and images submitted for coaching or operational review.</li>
      <li><strong>Coaching &amp; Session State:</strong> We store recent conversation history and coaching state/telemetry used to maintain context and tailor responses.</li>
    </ul>
    <h2>2. How We Use Information</h2>
    <ul>
      <li>To transcribe voice and video messages, analyze submitted images, generate coaching responses, and deliver text and voice replies.</li>
      <li>To operate, maintain, troubleshoot, and secure the Vault 9 service.</li>
      <li>We do not sell user data or use platform data for unauthorized profiling or data brokers.</li>
    </ul>
    <h2>3. Third-Party Service Providers</h2>
    <p>Messages and media inputs may be transmitted to hosting and AI processing providers strictly as necessary to generate your requested coaching response and deliver WhatsApp messages.</p>
    <h2>4. Data Retention &amp; Deletion Instructions</h2>
    <p>We retain conversation and session records as needed to provide the service. To request deletion of your data, email <a href="mailto:smertverse@gmail.com">smertverse@gmail.com</a> with the subject line <strong>"Vault 9 Data Deletion Request"</strong> and include the WhatsApp phone number you used with Vault 9. We will process verified deletion requests promptly.</p>
    <h2>5. Contact</h2>
    <p>For privacy questions or data deletion requests, contact <a href="mailto:smertverse@gmail.com">smertverse@gmail.com</a>.</p>
  </div>
</body>
</html>"""
    return html, 200


@app.route("/terms", methods=["GET"])
def terms_of_service():
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Terms of Service - Vault 9 (Bridge Muunganisha)</title>
  <style>
    body {
      font-family: Arial, Helvetica, sans-serif;
      line-height: 1.6;
      max-width: 780px;
      margin: 40px auto;
      padding: 0 20px;
      color: #1f2937;
      background-color: #f9fafb;
    }
    h1, h2 { color: #111827; }
    .card {
      background: #ffffff;
      border: 1px solid #e5e7eb;
      border-radius: 8px;
      padding: 28px;
    }
  </style>
</head>
<body>
  <div class="card">
    <h1>Terms of Service for Vault 9 (Bridge Muunganisha)</h1>
    <p><strong>Last Updated:</strong> November 23, 2026</p>
    <p>By interacting with Vault 9 ("we," "our," or "us") via WhatsApp or related services, you agree to these Terms of Service.</p>
    <h2>1. Nature of the Service</h2>
    <p>Vault 9 provides automated cognitive coaching, strategic questioning, and execution accountability through text, voice, video, and image messages. Responses are generated with AI systems and are intended for personal and strategic development only, not as legal, financial, medical, or clinical advice.</p>
    <h2>2. Acceptable Use</h2>
    <p>You agree to use Vault 9 lawfully and responsibly. Do not send unlawful, abusive, harmful, or disruptive traffic, or attempt to interfere with service operations.</p>
    <h2>3. Availability &amp; Updates</h2>
    <p>We may update, modify, suspend, or discontinue features or integrations at any time without prior notice, and we do not guarantee uninterrupted or error-free operation.</p>
    <h2>4. Limitation of Liability</h2>
    <p>To the fullest extent permitted by law, Vault 9 is provided "as is" without warranties of any kind, and we are not liable for decisions made or actions taken based on generated responses or service interruptions.</p>
    <h2>5. Contact</h2>
    <p>Questions about these terms can be sent to <a href="mailto:smertverse@gmail.com">smertverse@gmail.com</a>.</p>
  </div>
</body>
</html>"""
    return html, 200


@app.route("/data-deletion", methods=["GET"])
def data_deletion():
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>User Data Deletion - Vault 9 (Bridge Muunganisha)</title>
  <style>
    body {
      font-family: Arial, Helvetica, sans-serif;
      line-height: 1.6;
      max-width: 780px;
      margin: 40px auto;
      padding: 0 20px;
      color: #1f2937;
      background-color: #f9fafb;
    }
    h1, h2 { color: #111827; }
    .card {
      background: #ffffff;
      border: 1px solid #e5e7eb;
      border-radius: 8px;
      padding: 28px;
    }
  </style>
</head>
<body>
  <div class="card">
    <h1>User Data Deletion Instructions - Vault 9 (Bridge Muunganisha)</h1>
    <p><strong>Last Updated:</strong> November 23, 2026</p>
    <p>Users of Vault 9 may request deletion of their stored WhatsApp conversation history and coaching state/telemetry data at any time.</p>
    <h2>How to Request Data Deletion</h2>
    <ol>
      <li>Send an email to <a href="mailto:smertverse@gmail.com">smertverse@gmail.com</a>.</li>
      <li>Use the subject line: <strong>Vault 9 Data Deletion Request</strong>.</li>
      <li>Include the <strong>WhatsApp phone number</strong> (with country code) used to interact with Vault 9 so we can locate and delete matching records.</li>
    </ol>
    <h2>What Data Is Deleted</h2>
    <p>Upon verifying your request, we delete associated stored message history and coaching session state tied to that WhatsApp phone number, except where retention is required by law or security logs.</p>
    <h2>Support Contact</h2>
    <p>For assistance with data deletion requests, contact <a href="mailto:smertverse@gmail.com">smertverse@gmail.com</a>.</p>
  </div>
</body>
</html>"""
    return html, 200


@app.post("/admin/companies")
@require_admin
def create_company():
    data = request.get_json(force=True) or {}
    name = (data.get("name") or "").strip()
    invite_code = (data.get("invite_code") or "").strip().upper()
    if not name or not invite_code:
        return jsonify({"error": "name and invite_code are required"}), 400

    if Company.query.filter_by(invite_code=invite_code).first():
        return jsonify({"error": "invite_code already exists"}), 409

    expires_at = None
    if data.get("expires_at"):
        expires_at = datetime.fromisoformat(data["expires_at"])

    company = Company(
        name=name,
        invite_code=invite_code,
        industry=data.get("industry", "General Enterprise"),
        corporate_context=data.get("corporate_context", ""),
        license_tier=data.get("license_tier", "corporate_pilot"),
        max_seats=int(data.get("max_seats", 50)),
        expires_at=expires_at,
        logo_url=(data.get("logo_url") or "").strip() or None,
        brand_color=(data.get("brand_color") or "#C8963E").strip(),
    )
    db.session.add(company)
    db.session.commit()
    return jsonify({
        "id": company.id,
        "name": company.name,
        "invite_code": company.invite_code,
        "max_seats": company.max_seats,
        "logo_url": company.logo_url,
        "brand_color": company.brand_color,
    }), 201


@app.post("/admin/companies/<invite_code>/whitelist")
@require_admin
def add_company_whitelist(invite_code):
    company = Company.query.filter_by(invite_code=invite_code.upper()).first()
    if not company:
        return jsonify({"error": "Company not found"}), 404

    data = request.get_json(force=True) or {}
    added = 0
    updated = 0
    for item in data.get("employees", []):
        phone = normalize_phone(item.get("phone_number", ""))
        if not phone:
            continue

        active_user = UserState.query.filter_by(
            company_id=company.id,
            phone_number=phone,
            is_licensed=True,
        ).first()
        if active_user:
            if item.get("full_name"):
                active_user.full_name = item["full_name"]
            if item.get("department"):
                active_user.department = item["department"]
            if item.get("role_title"):
                active_user.role_title = item["role_title"]
            updated += 1
            continue

        existing = SeatWhitelist.query.filter_by(
            company_id=company.id,
            phone_number=phone,
            claimed=False,
        ).first()
        if existing:
            existing.full_name = item.get("full_name", existing.full_name)
            existing.department = item.get("department", existing.department)
            existing.role_title = item.get("role_title", existing.role_title)
            updated += 1
        else:
            db.session.add(SeatWhitelist(
                company_id=company.id,
                phone_number=phone,
                full_name=item.get("full_name", ""),
                department=item.get("department", ""),
                role_title=item.get("role_title", ""),
            ))
            added += 1

    db.session.commit()
    return jsonify({
        "company": company.name,
        "whitelisted_added": added,
        "whitelisted_updated": updated,
    }), 201


@app.get("/admin/companies/<invite_code>/telemetry")
@require_admin
def company_telemetry(invite_code):
    company = Company.query.filter_by(invite_code=invite_code.upper()).first()
    if not company:
        return jsonify({"error": "Company not found"}), 404

    users = UserState.query.filter_by(company_id=company.id, is_licensed=True).all()
    count = len(users)
    avg_momentum = round(sum(float(u.momentum_score or 0.0) for u in users) / count, 1) if count else 0.0
    avg_confidence = round(sum(float(u.confidence_index or 0.0) for u in users) / count, 1) if count else 0.0

    return jsonify({
        "company": company.name,
        "invite_code": company.invite_code,
        "seats_used": count,
        "max_seats": company.max_seats,
        "avg_momentum_score": avg_momentum,
        "avg_confidence_index": avg_confidence,
        "stage_breakdown": {
            "AWAKENING": sum(1 for u in users if u.current_stage == "AWAKENING"),
            "REGENERATION": sum(1 for u in users if u.current_stage == "REGENERATION"),
            "MASTERY": sum(1 for u in users if u.current_stage == "MASTERY"),
        },
        "recent_frictions": [u.core_friction for u in users if u.core_friction][:10],
    })


@app.post("/admin/companies/<invite_code>/escalations/<int:escalation_id>/resolve")
@require_admin
def admin_resolve_escalation(invite_code, escalation_id):
    company = Company.query.filter_by(invite_code=invite_code.upper()).first()
    if not company:
        return jsonify({"error": "Company not found"}), 404

    esc = CorporateEscalation.query.filter_by(id=escalation_id, company_id=company.id).first()
    if not esc:
        return jsonify({"error": "Escalation not found"}), 404

    data = request.get_json(force=True) or {}
    note = (data.get("resolution_note") or "").strip()
    if not note:
        return jsonify({"error": "resolution_note is required"}), 400

    esc.status = "RESOLVED"
    esc.resolution_note = note
    esc.resolved_by = (data.get("resolved_by") or "HR Admin").strip()
    esc.resolved_at = _utc_now_naive()
    db.session.commit()

    if esc.reporter_phone:
        send_whatsapp_message(
            esc.reporter_phone,
            f"*Blocker #{esc.id} Resolved ({company.name})*\n"
            f"• Issue: {esc.summary}\n"
            f"• Resolution: {note}"
        )

    return jsonify({"status": "RESOLVED", "id": esc.id, "resolution_note": esc.resolution_note}), 200


@app.get("/admin/companies/<invite_code>/handovers")
@require_admin
def list_offboarding_handovers(invite_code):
    company = Company.query.filter_by(invite_code=invite_code.upper()).first()
    if not company:
        return jsonify({"error": "Company not found"}), 404

    items = (
        OffboardingHandover.query.filter_by(company_id=company.id)
        .order_by(OffboardingHandover.id.desc())
        .limit(50)
        .all()
    )
    return jsonify({
        "company": company.name,
        "count": len(items),
        "handovers": [
            {
                "id": h.id,
                "employee_name": h.employee_name,
                "employee_phone": h.employee_phone,
                "department": h.department,
                "role_title": h.role_title,
                "successor_name": h.successor_name,
                "handover_summary": h.handover_summary,
                "seat_released": h.seat_released,
            }
            for h in items
        ],
    }), 200


@app.get("/admin/sectors/submissions")
@require_admin
def list_sector_submissions():
    sector = (request.args.get("sector") or "").strip().upper()
    query = AuditSubmission.query
    if sector:
        query = query.filter_by(sector=sector)
    items = query.order_by(AuditSubmission.id.desc()).limit(50).all()
    return jsonify({
        "count": len(items),
        "submissions": [
            {
                "id": it.id,
                "submitter_phone": it.submitter_phone,
                "sector": it.sector,
                "department": it.department,
                "title": it.title,
                "details": it.details,
                "status": it.status,
            }
            for it in items
        ],
    })


@app.post("/admin/companies/logo")
def admin_set_company_logo():
    admin_key = (request.headers.get("X-Admin-Key") or "").strip()
    expected_key = (os.getenv("VAULT9_ADMIN_KEY") or ADMIN_API_KEY or "vault9_master_admin_2026").strip()
    if admin_key != expected_key:
        return {"error": "Unauthorized"}, 401
    data = request.get_json(silent=True) or {}
    code = (data.get("invite_code") or "").strip().upper()
    company = Company.query.filter_by(invite_code=code).first()
    if not company:
        return {"error": f"Company code '{code}' not found"}, 404
    if "logo_url" in data:
        if "name" in data and str(data.get("name") or "").strip():
            company.name = str(data.get("name")).strip()
        company.logo_url = (data.get("logo_url") or "").strip() or None
    if "brand_color" in data and data.get("brand_color"):
        company.brand_color = str(data.get("brand_color")).strip()
    db.session.commit()
    return {
        "status": "ok",
        "invite_code": company.invite_code,
        "logo_url": company.logo_url,
        "brand_color": company.brand_color,
    }


@app.route("/assets/<filename>")
def serve_brand_asset(filename):
    safe_name = os.path.basename(filename)
    asset_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
    return send_from_directory(asset_dir, safe_name, mimetype="image/png")


@app.route("/brand-logo")
def serve_trade_kings_logo():
    logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "trade_kings_logo.png")
    return send_from_directory(os.path.dirname(logo_path), os.path.basename(logo_path), mimetype="image/png")


@app.route("/cards/<filename>")
def serve_dashboard_card(filename):
    safe_name = os.path.basename(filename)
    return send_from_directory(CARD_DIR, safe_name, mimetype="image/png")


# ---------------------------------------------------------------------------
# WhatsApp Webhook & Media Helpers
# ---------------------------------------------------------------------------

def _v9_ai_helper(prompt_txt):
    if openai_client:
        resp = openai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt_txt}],
            max_tokens=220,
        )
        return (resp.choices[0].message.content or "").strip()
    return None


@app.route("/webhook", methods=["GET"])
def verify():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")

    if mode and token:
        if mode == "subscribe" and token == VERIFY_TOKEN:
            return challenge, 200
        return "Verification token mismatch", 403
    return "Invalid verification request", 400


@app.route("/webhook", methods=["POST"])
def webhook():
    body = request.get_json(silent=True)
    print("Incoming WhatsApp Payload:", body)

    try:
        if not body or "entry" not in body:
            return jsonify({"status": "EVENT_RECEIVED"}), 200

        for entry in body["entry"]:
            for change in entry.get("changes", []):
                value = change.get("value", {})
                messages = value.get("messages", [])
                if not messages:
                    continue

                message = messages[0] if isinstance(messages[0], dict) else {}
                sender_phone = message.get("from")
                msg_type = message.get("type") or ""
                message_text = None
                image_data_url = None
                if not sender_phone:
                    continue

                if msg_type == "text":
                    message_text = message.get("text", {}).get("body")
                elif msg_type == "interactive":
                    message_text = extract_incoming_text(message)
                elif msg_type == "audio":
                    audio_id = message.get("audio", {}).get("id")
                    message_text = transcribe_whatsapp_media(audio_id, default_filename="voice_note.ogg")
                elif msg_type == "video":
                    video_obj = message.get("video", {})
                    video_id = video_obj.get("id")
                    caption = (video_obj.get("caption") or "").strip()
                    transcript = transcribe_whatsapp_media(video_id, default_filename="video_note.mp4")
                    message_text = f"{caption}\n{transcript}".strip() if caption else transcript
                elif msg_type == "image":
                    image_obj = message.get("image", {})
                    image_id = image_obj.get("id")
                    caption = (image_obj.get("caption") or "").strip()
                    image_data_url = download_whatsapp_image_data_url(image_id)
                    message_text = (
                        f"[Image submitted] {caption}"
                        if caption
                        else "[Image submitted for strategic review and execution audit]"
                    )

                if not message_text:
                    continue

                _norm_p = normalize_phone(sender_phone)
                _wl = SeatWhitelist.query.filter_by(phone_number=_norm_p).order_by(SeatWhitelist.id.desc()).first()
                _us = UserState.query.filter_by(phone_number=_norm_p).first()
                _co_id = (_us.company_id if _us and _us.company_id else None) or (_wl.company_id if _wl else None)
                _co = db.session.get(Company, _co_id) if _co_id else Company.query.filter_by(invite_code="TK-TEST").first()

                # 1. Vault 9 FSM first (START, MENU, TOP3, SCORE, etc.)
                try:
                    _v9_farmer = (
                        Farmer.query.filter_by(phone_number=str(sender_phone)).first()
                        or (Farmer.query.filter_by(phone_number=_norm_p).first() if _norm_p else None)
                        or (Farmer.query.filter_by(phone_number="+" + _norm_p).first() if _norm_p else None)
                    )
                    if not _v9_farmer:
                        _v9_farmer = Farmer(
                            phone_number=_norm_p or str(sender_phone),
                            onboarding_step="ACTIVE",
                        )
                        db.session.add(_v9_farmer)
                        db.session.flush()

                    _v9_reply = handle_vault9_message(_v9_farmer, message_text, ai_reply_fn=_v9_ai_helper)
                    if _v9_reply:
                        send_whatsapp_message(sender_phone, _v9_reply)
                        return jsonify({"status": "EVENT_RECEIVED"}), 200
                except Exception as _v9_err:
                    db.session.rollback()
                    print(f"Vault9 FSM error: {_v9_err}\n{traceback.format_exc()}")

                upper_cmd = message_text.strip().upper()

                # 2. Zambian Sectors, Education, Ministry Audits, Parliament/MPs, SMEs, Law, Malls & Citizens
                if handle_sector_and_parliament_commands(
                    sender_phone, message_text, upper_cmd, user=_us, company=_co, whitelist_entry=_wl
                ):
                    return jsonify({"status": "EVENT_RECEIVED"}), 200

                # 3. Dual-mode / Ward / Blocker / Check-in commands
                if handle_dual_mode_commands(sender_phone, message_text, upper_cmd, _us, _co, _wl):
                    return jsonify({"status": "ok"}), 200

                # 4. Billing / Upgrade commands
                if handle_whatsapp_upgrade_command(sender_phone, upper_cmd, _us, _co, _base_public_url()):
                    return jsonify({"status": "ok"}), 200

                # 5. Corporate UI / Escalation / Resolution / Offboarding / HR commands
                if handle_corporate_ui_commands(sender_phone, message_text, user=_us, company=_co, whitelist_entry=_wl):
                    return jsonify({"status": "EVENT_RECEIVED"}), 200

                # 6. Fallback to AI Coach pipeline
                process_incoming_message(
                    sender_phone,
                    message_text,
                    incoming_type=msg_type,
                    image_data_url=image_data_url,
                )

        return jsonify({"status": "EVENT_RECEIVED"}), 200
    except Exception as e:
        db.session.rollback()
        print(f"Webhook Error: {e}\n{traceback.format_exc()}")
        return jsonify({"status": "error", "message": str(e)}), 500


def download_whatsapp_image_data_url(media_id):
    if not media_id:
        return None

    try:
        media_url_endpoint = f"https://graph.facebook.com/v21.0/{media_id}"
        headers = {"Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}"}
        resp = requests.get(media_url_endpoint, headers=headers, timeout=(5, 15))
        media_data = resp.json()
        download_url = media_data.get("url")
        mime_type = media_data.get("mime_type") or "image/jpeg"

        if not download_url:
            print(f"Failed to retrieve image download URL from Meta: {media_data}")
            return None

        img_resp = requests.get(download_url, headers=headers, timeout=(5, 30))
        if img_resp.status_code != 200 or not img_resp.content:
            print(f"Failed to download image bytes: HTTP {img_resp.status_code}")
            return None

        b64_str = base64.b64encode(img_resp.content).decode("utf-8")
        print(f"Image Download Success ({mime_type}, {len(img_resp.content)} bytes)")
        return f"data:{mime_type};base64,{b64_str}"
    except Exception as e:
        print(f"Image download error: {e}")
        return None


def transcribe_whatsapp_media(media_id, default_filename="voice_note.ogg"):
    if not openai_client or not media_id:
        return "[Media message received, but transcription unavailable]"

    try:
        media_url_endpoint = f"https://graph.facebook.com/v21.0/{media_id}"
        headers = {"Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}"}
        resp = requests.get(media_url_endpoint, headers=headers, timeout=(5, 15))
        media_data = resp.json()
        download_url = media_data.get("url")

        if not download_url:
            return "[Failed to retrieve media download URL from Meta]"

        media_resp = requests.get(download_url, headers=headers, timeout=(5, 30))
        media_file_bytes = io.BytesIO(media_resp.content)
        media_file_bytes.name = default_filename

        transcript = openai_client.audio.transcriptions.create(
            model="whisper-1",
            file=media_file_bytes
        )
        print(f"Whisper Transcription Success ({default_filename}): {transcript.text}")
        return transcript.text
    except Exception as e:
        print(f"Media transcription error ({default_filename}): {e}")
        return "[Error processing media note transcription]"


def analyze_user_telemetry(sender_phone, message_text, image_data_url=None):
    clean_phone = normalize_phone(sender_phone)
    state = get_or_create_user_state(clean_phone)

    if not openai_client:
        return state

    system_prompt = (
        "Analyze the following user input (and attached image if present) and return a strict JSON object with these keys: "
        "'momentum_shift' (float between -5.0 and +5.0 representing change in drive), "
        "'confidence_index' (float between 0.0 and 100.0 representing the user's certainty, conviction, and lack of hesitation), "
        "'cognitive_load' (one of: 'strategic', 'tactical', 'overwhelmed'), "
        "'emotional_valence' (one of: 'driven', 'stressed', 'fatigued', 'focused', 'neutral'), "
        "'core_friction' (a concise 1-sentence summary of their bottleneck), "
        "'compromised_capital' (name of the specific Capital of Wealth or Pillar under threat, e.g., 'Financial', 'Physical', 'Reputation')."
    )

    try:
        if image_data_url:
            user_content = [
                {"type": "text", "text": message_text},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ]
        else:
            user_content = message_text

        response = openai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            response_format={"type": "json_object"}
        )
        data = json.loads(response.choices[0].message.content)

        current_score = float(state.momentum_score or 50.0)
        shift = float(data.get("momentum_shift", 0) or 0)
        state.momentum_score = max(0.0, min(100.0, current_score + shift))

        raw_conf = data.get("confidence_index", state.confidence_index if state.confidence_index is not None else 50.0)
        conf_val = max(0.0, min(100.0, float(raw_conf or 50.0)))
        state.confidence_index = round((float(state.confidence_index or 50.0) * 0.6) + (conf_val * 0.4), 1)

        state.cognitive_load = data.get("cognitive_load", "balanced")
        state.emotional_valence = data.get("emotional_valence", "neutral")
        if data.get("core_friction"):
            state.core_friction = data.get("core_friction")
        if data.get("compromised_capital"):
            state.compromised_capital = data.get("compromised_capital")

        db.session.commit()
        return state
    except Exception as e:
        db.session.rollback()
        print(f"Telemetry scanning error: {e}")
        return state


def process_incoming_message(sender_phone, message_text, incoming_type="text", image_data_url=None):
    clean_phone = normalize_phone(sender_phone)
    if incoming_type == "image":
        user_pref = "both"
    elif incoming_type in ("audio", "video"):
        user_pref = "voice"
    else:
        user_pref = "text"

    reply_text = None
    ai_success = False

    try:
        if incoming_type == "text":
            hr_reply = handle_hr_whatsapp_commands(message_text)
            if hr_reply:
                send_whatsapp_message(sender_phone, hr_reply)
                return

        user_state = get_or_create_user_state(clean_phone)

        if getattr(user_state, "_just_claimed_whitelist", False):
            if user_state.onboarding_step == "AWAIT_PRIMARY_KPI":
                reply_text = (
                    f"Welcome to {user_state.company.name} ({user_state.company.invite_code}), "
                    f"{user_state.full_name} ({user_state.department} / {user_state.role_title}). "
                    f"Your corporate seat is active. What is your single highest-leverage KPI or bottleneck over the next 30 days?"
                )
            else:
                reply_text = (
                    f"Welcome to {user_state.company.name} ({user_state.company.invite_code}). "
                    f"Your seat is reserved—send your Full Name, Department, and Role in one line "
                    f"(e.g., Chanda Mwila - Commercial - Regional Sales Manager), or reply CANCEL to exit."
                )
            db.session.add(ConversationHistory(sender_phone=clean_phone, role="user", message=message_text))
            db.session.add(ConversationHistory(sender_phone=clean_phone, role="assistant", message=reply_text))
            db.session.commit()
            send_whatsapp_multimodal_response(sender_phone, reply_text, preference=user_pref)
            return

        join_reply = handle_join_code(user_state, message_text)
        if join_reply:
            reply_text = join_reply
            db.session.add(ConversationHistory(sender_phone=clean_phone, role="user", message=message_text))
            db.session.add(ConversationHistory(sender_phone=clean_phone, role="assistant", message=reply_text))
            db.session.commit()
            send_whatsapp_multimodal_response(sender_phone, reply_text, preference=user_pref)
            return

        onboarding_reply = handle_corporate_onboarding(user_state, message_text)
        if onboarding_reply:
            reply_text = onboarding_reply
            db.session.add(ConversationHistory(sender_phone=clean_phone, role="user", message=message_text))
            db.session.add(ConversationHistory(sender_phone=clean_phone, role="assistant", message=reply_text))
            db.session.commit()
            send_whatsapp_multimodal_response(sender_phone, reply_text, preference=user_pref)
            return

        user_state = analyze_user_telemetry(clean_phone, message_text, image_data_url=image_data_url)
        evaluate_stage_gates(user_state, message_text)

        momentum = float(user_state.momentum_score) if user_state else 50.0
        if momentum < 40.0:
            persona_tier_instruction = (
                " [MOMENTUM ALERT: LOW (<40)]. Drop all pleasantries. Act as an uncompromising tactical drill sergeant. "
                "Focus purely on immediate friction removal, cutting noise, and enforcing basic execution blocks."
            )
        elif momentum > 80.0:
            persona_tier_instruction = (
                " [MOMENTUM ALERT: PEAK (>80)]. The user is performing well. Do not let them get comfortable or complacent. "
                "Attack their ambition ceiling. Demand to know why they aren't 10x-ing their scale or expanding into new markets."
            )
        else:
            persona_tier_instruction = " [MOMENTUM ALERT: STABLE]. Maintain rigorous, direct cognitive challenge."

        company_context = ""
        if user_state and user_state.company:
            company_context = (
                f"\n[CORPORATE TENANT: {user_state.company.name} ({user_state.company.industry}) | "
                f"Context: {user_state.company.corporate_context or 'Drive execution & accountability'} | "
                f"User: {user_state.full_name or 'Employee'} | Dept: {user_state.department or 'General'} | "
                f"Role: {user_state.role_title or 'Staff'} | KPI: {user_state.primary_kpi or 'Pending'}]"
            )

        stage_name = (user_state.current_stage or "AWAKENING").upper() if user_state else "AWAKENING"
        stage_directive = STAGE_DIRECTIVES.get(stage_name, STAGE_DIRECTIVES["AWAKENING"])

        state_context = ""
        if user_state:
            state_context = (
                f"{company_context}"
                f"\n[USER TELEMETRY - Stage: {stage_name} (Step {user_state.scan_step}/3, Check-ins: {user_state.checkins_count}), "
                f"Momentum: {user_state.momentum_score}/100, Confidence: {user_state.confidence_index}/100, "
                f"Load: {user_state.cognitive_load}, State: {user_state.emotional_valence}, "
                f"Compromised Capital: {user_state.compromised_capital}, Friction: {user_state.core_friction}]"
                f"{stage_directive}"
                f"{persona_tier_instruction}"
            )

        recent_chats = (
            ConversationHistory.query.filter_by(sender_phone=clean_phone)
            .order_by(ConversationHistory.id.desc())
            .limit(5)
            .all()
        )
        recent_chats.reverse()

        full_system_instruction = BASE_SYSTEM_INSTRUCTION + state_context

        if openai_client:
            try:
                openai_messages = [{"role": "system", "content": full_system_instruction}]
                for chat in recent_chats:
                    role = "user" if chat.role == "user" else "assistant"
                    openai_messages.append({"role": role, "content": chat.message})

                if image_data_url:
                    openai_messages.append({
                        "role": "user",
                        "content": [
                            {"type": "text", "text": message_text},
                            {"type": "image_url", "image_url": {"url": image_data_url}},
                        ],
                    })
                else:
                    openai_messages.append({"role": "user", "content": message_text})

                response = openai_client.chat.completions.create(
                    model="gpt-4o-mini",
                    messages=openai_messages,
                    max_tokens=300,
                    temperature=0.85
                )
                reply_text = response.choices[0].message.content
                ai_success = True
            except Exception as openai_err:
                print(f"OpenAI failed ({openai_err}). Routing to Claude...")

        if not ai_success and anthropic_client:
            try:
                anthropic_messages = []
                for chat in recent_chats:
                    role = "user" if chat.role == "user" else "assistant"
                    anthropic_messages.append({"role": role, "content": chat.message})
                anthropic_messages.append({"role": "user", "content": message_text})

                response = anthropic_client.messages.create(
                    model="claude-3-5-sonnet-20241022",
                    max_tokens=300,
                    system=full_system_instruction,
                    messages=anthropic_messages
                )
                reply_text = response.content[0].text
                ai_success = True
            except Exception as claude_err:
                print(f"Claude failed ({claude_err}). Routing to Gemini...")

        if not ai_success and GEMINI_API_KEY:
            try:
                contents = []
                for chat in recent_chats:
                    gemini_role = "user" if chat.role == "user" else "model"
                    contents.append({"role": gemini_role, "parts": [{"text": chat.message}]})
                contents.append({"role": "user", "parts": [{"text": message_text}]})

                api_url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent?key={GEMINI_API_KEY}"
                payload = {
                    "system_instruction": {"parts": [{"text": full_system_instruction}]},
                    "contents": contents,
                    "generationConfig": {"temperature": 0.85, "maxOutputTokens": 300}
                }
                resp = requests.post(api_url, json=payload, timeout=(5, 30))
                resp_data = resp.json()
                if resp.status_code == 200:
                    candidates = resp_data.get("candidates", [])
                    if candidates:
                        reply_text = candidates[0]["content"]["parts"][0]["text"]
                        ai_success = True
            except Exception as gemini_err:
                print(f"Gemini failed ({gemini_err}).")

        if not reply_text:
            reply_text = "🧠 *Vault 9 Error*: All upstream AI services are currently unavailable."

        db.session.add(ConversationHistory(sender_phone=clean_phone, role="user", message=message_text))
        db.session.add(ConversationHistory(sender_phone=clean_phone, role="assistant", message=reply_text))
        db.session.commit()

    except Exception as e:
        db.session.rollback()
        print(f"Server / DB Error: {e}")
        reply_text = f"🧠 *Vault 9 Error*: {str(e)}"

    send_whatsapp_multimodal_response(sender_phone, reply_text, preference=user_pref)


def send_whatsapp_message(recipient_phone, text_message):
    url = f"https://graph.facebook.com/v21.0/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json"
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": recipient_phone,
        "type": "text",
        "text": {"body": text_message}
    }
    response = requests.post(url, headers=headers, json=payload, timeout=(5, 15))
    if response.status_code != 200:
        print(f"Failed to send WhatsApp message: {response.json()}")


def send_whatsapp_voice_note(recipient_phone, text_message):
    if not openai_client:
        return False

    try:
        speech_file_path = "/tmp/vault9_response.ogg"
        response = openai_client.audio.speech.create(
            model="tts-1",
            voice="onyx",
            input=text_message,
            response_format="opus"
        )
        response.stream_to_file(speech_file_path)

        upload_url = f"https://graph.facebook.com/v21.0/{PHONE_NUMBER_ID}/media"
        headers = {"Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}"}

        with open(speech_file_path, "rb") as audio_file:
            files = {
                "file": ("vault9_response.ogg", audio_file, "audio/ogg")
            }
            data = {
                "messaging_product": "whatsapp",
                "type": "audio"
            }
            upload_resp = requests.post(upload_url, headers=headers, files=files, data=data, timeout=(5, 30))
            media_data = upload_resp.json()
            media_id = media_data.get("id")

        if not media_id:
            print(f"Failed to upload audio media to Meta ({media_data}).")
            return False

        msg_url = f"https://graph.facebook.com/v21.0/{PHONE_NUMBER_ID}/messages"
        msg_payload = {
            "messaging_product": "whatsapp",
            "to": recipient_phone,
            "type": "audio",
            "audio": {"id": media_id}
        }
        msg_resp = requests.post(
            msg_url,
            headers={"Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}", "Content-Type": "application/json"},
            json=msg_payload,
            timeout=(5, 15)
        )
        if msg_resp.status_code != 200:
            print(f"Failed to send WhatsApp audio message: {msg_resp.json()}")
            return False

        return True
    except Exception as e:
        print(f"Multimodal TTS error ({e}).")
        return False


def send_whatsapp_multimodal_response(recipient_phone, text_message, preference="text"):
    if preference == "both":
        send_whatsapp_message(recipient_phone, text_message)
        send_whatsapp_voice_note(recipient_phone, text_message)
    elif preference == "voice":
        if not send_whatsapp_voice_note(recipient_phone, text_message):
            send_whatsapp_message(recipient_phone, text_message)
    else:
        send_whatsapp_message(recipient_phone, text_message)


# ---------------------------------------------------------------------------
# Corporate UI, Billing & Dual-Mode Command Handlers
# ---------------------------------------------------------------------------

def handle_corporate_ui_commands(sender_phone: str, incoming_text: str, user=None, company=None, whitelist_entry=None) -> bool:
    norm_phone = normalize_phone(sender_phone)
    text_clean = (incoming_text or "").strip()
    upper_text = text_clean.upper()

    if upper_text in ("ESCALATE", "BTN_ESCALATE") or upper_text.startswith("ESCALATE "):
        if not company:
            send_whatsapp_message(sender_phone, "No active corporate seat linked to your number yet.")
            return True
        if upper_text == "BTN_ESCALATE":
            send_whatsapp_message(
                sender_phone,
                f"Send your blocker in this format to alert HR at {company.name}:\nESCALATE <describe the operational issue or bottleneck>"
            )
            return True
        issue_text = text_clean[9:].strip()
        if not issue_text:
            send_whatsapp_message(sender_phone, "Please include details after ESCALATE, e.g.: ESCALATE Factory stock delay in Lusaka key accounts")
            return True
        esc = CorporateEscalation(
            company_id=company.id,
            reporter_phone=norm_phone,
            reporter_name=(getattr(whitelist_entry, "full_name", None) or getattr(user, "full_name", None) or "Employee"),
            department=(getattr(whitelist_entry, "department", None) or getattr(user, "department", None) or "General"),
            role_title=(getattr(whitelist_entry, "role_title", None) or getattr(user, "role_title", None) or "Team Member"),
            summary=issue_text,
            status="OPEN",
        )
        db.session.add(esc)
        db.session.commit()
        send_whatsapp_message(
            sender_phone,
            f"Escalation #{esc.id} logged for {company.name} ({esc.department}). HR has been notified without sharing your private coaching chat."
        )
        admin_phone = normalize_phone(os.getenv("HR_ALERT_PHONE") or os.getenv("ADMIN_WHATSAPP_PHONE") or "")
        if admin_phone and admin_phone != norm_phone:
            send_whatsapp_message(
                admin_phone,
                f"[{company.name} — Blocker #{esc.id}]\n"
                f"From: {esc.reporter_name} ({esc.department} / {esc.role_title})\n"
                f"Issue: {esc.summary}"
            )
        return True

    if upper_text == "RESOLVE" or upper_text.startswith("RESOLVE "):
        body = text_clean[8:].strip()
        if "|" not in body:
            send_whatsapp_message(
                sender_phone,
                "Format: `RESOLVE <Blocker ID> | <Action taken to resolve>`\n"
                "Example: `RESOLVE 4 | Restocked Lusaka warehouse and assigned backup driver`"
            )
            return True

        id_part, note_part = [p.strip() for p in body.split("|", 1)]
        if not id_part.isdigit() or not note_part:
            send_whatsapp_message(sender_phone, "Provide a valid numeric Blocker ID and resolution summary.")
            return True

        esc = db.session.get(CorporateEscalation, int(id_part))
        if not esc or (company and esc.company_id != company.id):
            send_whatsapp_message(sender_phone, f"Blocker #{id_part} not found for your organization.")
            return True

        esc.status = "RESOLVED"
        esc.resolution_note = note_part
        esc.resolved_by = (
            getattr(whitelist_entry, "full_name", None)
            or getattr(user, "full_name", None)
            or norm_phone
        )
        esc.resolved_at = _utc_now_naive()
        db.session.commit()

        target_co = db.session.get(Company, esc.company_id)
        co_name = target_co.name if target_co else "Enterprise"
        send_whatsapp_message(
            sender_phone,
            f"Blocker #{esc.id} marked *RESOLVED* for {co_name}.\n"
            f"• Issue: {esc.summary}\n"
            f"• Resolution: {note_part}"
        )
        if esc.reporter_phone and esc.reporter_phone != norm_phone:
            send_whatsapp_message(
                esc.reporter_phone,
                f"*Blocker #{esc.id} Resolved ({co_name})*\n"
                f"• Original Issue: {esc.summary}\n"
                f"• Resolution: {note_part}\n"
                "Confirm execution is moving forward on your next check-in."
            )
        return True

    if upper_text == "OFFBOARD" or upper_text.startswith("OFFBOARD "):
        if not company or not user:
            send_whatsapp_message(sender_phone, "No active corporate seat is linked to your number.")
            return True

        payload_ob = text_clean[8:].strip() if len(text_clean) > 8 else ""
        if not payload_ob:
            send_whatsapp_message(
                sender_phone,
                f"*Vault 9 Teams — Offboarding & Knowledge Handover ({company.name})*\n"
                "Capture key SOPs, open tasks, and successor details before releasing your seat:\n"
                "`OFFBOARD <Successor Name or 'Unassigned'> | <Key Handover Notes & Open Tasks>`\n"
                "Example: `OFFBOARD Mutale Mwansa | Client billing tracker in Drive; 3 invoices due Friday`"
            )
            return True

        if "|" in payload_ob:
            successor, notes = [p.strip() for p in payload_ob.split("|", 1)]
        else:
            successor, notes = "Unassigned", payload_ob

        handover = OffboardingHandover(
            company_id=company.id,
            employee_phone=norm_phone,
            employee_name=user.full_name or "Team Member",
            department=user.department or "General",
            role_title=user.role_title or "Staff",
            successor_name=successor[:160],
            handover_summary=notes,
            seat_released=True,
        )
        db.session.add(handover)
        db.session.commit()

        release_msg = release_corporate_seat(user)
        send_whatsapp_message(
            sender_phone,
            f"*Offboarding Handover #{handover.id} Logged*\n"
            f"• Organization: *{company.name}*\n"
            f"• Successor: *{successor}*\n"
            f"• Handover Summary: {notes}\n\n"
            f"{release_msg}"
        )
        admin_phone = normalize_phone(os.getenv("HR_ALERT_PHONE") or os.getenv("ADMIN_WHATSAPP_PHONE") or "")
        if admin_phone and admin_phone != norm_phone:
            send_whatsapp_message(
                admin_phone,
                f"[{company.name} — Offboarding Handover #{handover.id}]\n"
                f"• Departing: {handover.employee_name} ({handover.department} / {handover.role_title})\n"
                f"• Successor: {successor}\n"
                f"• Notes: {notes}\n"
                "• Seat is now open for reassignment."
            )
        return True

    if upper_text in ("DASHBOARD", "MY DASHBOARD", "MY STATUS", "BTN_DASHBOARD"):
        if user and company:
            card_file = render_worker_dashboard_card(company, user, whitelist_entry)
            card_url = f"{_base_public_url()}/cards/{card_file}"
            emp_name = getattr(whitelist_entry, "full_name", None) or getattr(user, "full_name", None) or "Employee"
            dept = getattr(whitelist_entry, "department", None) or getattr(user, "department", None) or "General"
            role = getattr(whitelist_entry, "role_title", None) or getattr(user, "role_title", None) or "Team Member"
            kpi = getattr(user, "primary_kpi", None) or "Pending"
            caption = (
                f"{company.name} — {emp_name}\n"
                f"Role: {dept} / {role}\n"
                f"Stage: {getattr(user, 'current_stage', 'AWAKENING')} | KPI: {kpi}"
            )
            if not send_whatsapp_image(sender_phone, card_url, caption):
                send_whatsapp_message(sender_phone, caption)
            send_whatsapp_buttons(
                sender_phone,
                "Choose your next action:",
                [
                    {"id": "BTN_LOG_EXEC", "title": "Log Execution"},
                    {"id": "BTN_ESCALATE", "title": "Report Blocker"},
                    {"id": "WHAT IS MY ROLE", "title": "My Role & KPI"},
                ],
            )
            return True

    if upper_text in ("HR", "HR MENU"):
        target_co = company or Company.query.filter_by(invite_code="TK-TEST").first()
        co_label = target_co.name if target_co else "Enterprise"
        send_whatsapp_list(
            sender_phone,
            f"{co_label[:24]} HR Hub",
            "Select an HR & workforce action below:",
            "Open HR Menu",
            [
                {"id": "HR_TELEMETRY_CARD", "title": "Branded Telemetry Card", "description": "Send Trade Kings PNG scorecard & metrics"},
                {"id": "HR_OPEN_BLOCKERS", "title": "Open Worker Blockers", "description": "View active escalations across departments"},
                {"id": "HR_DIRECTIVE_HELP", "title": "Broadcast Directive", "description": "How to push priority directives to workers"},
            ],
        )
        return True

    if upper_text == "HR_TELEMETRY_CARD":
        target_co = company or Company.query.filter_by(invite_code="TK-TEST").first()
        if target_co:
            active_users = UserState.query.filter_by(company_id=target_co.id, is_licensed=True).all()
            open_esc = CorporateEscalation.query.filter_by(company_id=target_co.id, status="OPEN").count()
            avg_mom = sum(float(getattr(u, "momentum_score", 50.0) or 50.0) for u in active_users) / len(active_users) if active_users else 0.0
            avg_conf = sum(float(getattr(u, "confidence_index", 50.0) or 50.0) for u in active_users) / len(active_users) if active_users else 0.0
            stages = {"Awakening": 0, "Regeneration": 0, "Mastery": 0}
            for u in active_users:
                st = (getattr(u, "current_stage", "AWAKENING") or "AWAKENING").capitalize()
                stages[st] = stages.get(st, 0) + 1
            card_file = render_hr_telemetry_card(target_co, len(active_users), getattr(target_co, "max_seats", 10) or 10, avg_mom, avg_conf, stages, open_esc)
            card_url = f"{_base_public_url()}/cards/{card_file}"
            if not send_whatsapp_image(sender_phone, card_url, f"{target_co.name} ({target_co.invite_code}) — Executive Telemetry"):
                send_whatsapp_message(sender_phone, f"{target_co.name} Active Seats: {len(active_users)}/{getattr(target_co, 'max_seats', 10) or 10} | Open Blockers: {open_esc}")
        return True

    if upper_text == "HR_OPEN_BLOCKERS":
        target_co = company or Company.query.filter_by(invite_code="TK-TEST").first()
        if target_co:
            items = CorporateEscalation.query.filter_by(company_id=target_co.id, status="OPEN").order_by(CorporateEscalation.id.desc()).limit(5).all()
            if not items:
                send_whatsapp_message(sender_phone, f"No open worker blockers for {target_co.name}.")
            else:
                lines = [f"Open Blockers — {target_co.name}:"]
                for it in items:
                    lines.append(f"#{it.id} [{it.department}] {it.reporter_name}: {it.summary}")
                send_whatsapp_message(sender_phone, "\n".join(lines))
        return True

    if upper_text == "HR_DIRECTIVE_HELP":
        send_whatsapp_message(
            sender_phone,
            "To send an HR directive to workers:\nDIRECTIVE TK-TEST | ALL | <priority message>\nor\nDIRECTIVE TK-TEST | Commercial | <department message>"
        )
        return True

    if upper_text.startswith("DIRECTIVE "):
        parts = [p.strip() for p in text_clean[10:].split("|", 2)]
        if len(parts) < 3:
            send_whatsapp_message(sender_phone, "Format: DIRECTIVE TK-TEST | ALL | <message>")
            return True
        code_u, dept_u, msg_body = parts[0].upper(), parts[1], parts[2]
        target_co = Company.query.filter_by(invite_code=code_u).first()
        if not target_co:
            send_whatsapp_message(sender_phone, f"Company code '{code_u}' not found.")
            return True
        directive = HRDirective(company_id=target_co.id, target_department=dept_u, message=msg_body)
        db.session.add(directive)
        db.session.commit()
        entries = SeatWhitelist.query.filter_by(company_id=target_co.id).all()
        sent_count = 0
        for wl in entries:
            if dept_u.upper() != "ALL" and (wl.department or "").strip().lower() != dept_u.strip().lower():
                continue
            target_phone = normalize_phone(wl.phone_number)
            if target_phone:
                send_whatsapp_message(
                    target_phone,
                    f"HR DIRECTIVE — {target_co.name} ({dept_u}):\n{msg_body}"
                )
                sent_count += 1
        send_whatsapp_message(sender_phone, f"Directive #{directive.id} logged and delivered to {sent_count} whitelisted seat(s).")
        return True

    return False


def handle_whatsapp_upgrade_command(sender_phone: str, upper_text: str, user=None, company=None, base_url: str = "") -> bool:
    if not (upper_text in ("UPGRADE", "PAY", "BILLING", "PLANS", "SUBSCRIBE") or upper_text.startswith(("PAY ", "UPGRADE "))):
        return False

    tokens = upper_text.split()
    if len(tokens) == 1:
        send_whatsapp_message(
            sender_phone,
            "Vault 9 Billing & Plans (ZMW — Card & Mobile Money)\n\n"
            "1. *Personal Pro* — K150 / month\n"
            "   Reply: *PAY PERSONAL* (Card + MoMo link)\n"
            "   Or USSD push: *PAY PERSONAL MOMO*\n\n"
            "2. *Enterprise / Hospital Pack* — K2,500 (+10 seats)\n"
            "   Reply: *PAY ENTERPRISE* (Card + MoMo link)\n"
            "   Or custom seats (K250/seat): *PAY SEATS 5*\n\n"
            "Supports Visa, Mastercard, MTN MoMo, Airtel Money & Zamtel.",
        )
        return True

    plan_key = tokens[1]
    use_momo_push = "MOMO" in tokens
    seat_qty = 1
    if plan_key == "PERSONAL":
        plan_cfg = PLANS["PERSONAL"]
        seat_qty = 1
    elif plan_key in ("ENTERPRISE", "TEAM", "HOSPITAL"):
        plan_cfg = PLANS["ENTERPRISE"]
        seat_qty = int(tokens[2]) if len(tokens) > 2 and tokens[2].isdigit() else plan_cfg["default_qty"]
    elif plan_key == "SEATS":
        plan_cfg = PLANS["ENTERPRISE"]
        seat_qty = max(1, int(tokens[2])) if len(tokens) > 2 and tokens[2].isdigit() else 5
    else:
        send_whatsapp_message(
            sender_phone,
            "Unrecognized plan. Reply *PAY PERSONAL*, *PAY ENTERPRISE*, or *PAY SEATS 5*.",
        )
        return True

    if plan_cfg["is_corporate"] and not company:
        send_whatsapp_message(
            sender_phone,
            "No active corporate workspace is linked to your number yet. Join with your company invite code first, or reply *PAY PERSONAL*.",
        )
        return True

    total_amount = (plan_cfg["unit_amount"] * Decimal(seat_qty)).quantize(Decimal("0.01"))
    tx_ref = generate_tx_ref("V9")
    customer_name = getattr(user, "full_name", None) or sender_phone
    customer_email = getattr(user, "email", None) or f"{sender_phone}@vault9.app"

    tx = PaymentTransaction(
        tx_ref=tx_ref,
        plan_code=plan_cfg["plan_code"],
        seat_qty=seat_qty,
        amount=total_amount,
        currency="ZMW",
        payment_channel="mobile_money_zambia" if use_momo_push else "hosted",
        phone_number=sender_phone,
        status="PENDING",
        user_id=getattr(user, "id", None),
        company_id=getattr(company, "id", None) if plan_cfg["is_corporate"] else None,
    )
    db.session.add(tx)
    db.session.commit()

    try:
        if use_momo_push:
            net = detect_zm_network(sender_phone)
            initiate_zambia_momo_push(
                tx_ref=tx_ref,
                amount=total_amount,
                phone_number=sender_phone,
                customer_name=customer_name,
                customer_email=customer_email,
                network=net,
                meta={"tx_ref": tx_ref, "plan_code": plan_cfg["plan_code"]},
            )
            send_whatsapp_message(
                sender_phone,
                f"Mobile Money prompt sent to *{sender_phone}* ({net}) for *ZMW {total_amount}* ({plan_cfg['label']}).\n"
                f"Ref: `{tx_ref}`\n"
                "Approve the PIN prompt on your phone—your account updates automatically once confirmed.",
            )
        else:
            res = create_hosted_checkout(
                tx_ref=tx_ref,
                amount=total_amount,
                customer_phone=sender_phone,
                customer_name=customer_name,
                customer_email=customer_email,
                title="Vault 9 Subscription",
                description=f"{plan_cfg['label']} ({seat_qty} seat{'s' if seat_qty != 1 else ''})",
                redirect_url=f"{base_url.rstrip('/')}/payments/callback",
                meta={"tx_ref": tx_ref, "plan_code": plan_cfg["plan_code"]},
            )
            pay_link = (res.get("data") or {}).get("link")
            send_whatsapp_message(
                sender_phone,
                f"*{plan_cfg['label']}* — *ZMW {total_amount}*\n"
                f"Ref: `{tx_ref}`\n\n"
                f"Complete payment via Card or Mobile Money here:\n{pay_link}",
            )
    except Exception as pay_err:
        tx.status = "FAILED"
        tx.raw_payload = str(pay_err)[:2000]
        db.session.commit()
        send_whatsapp_message(
            sender_phone,
            f"Unable to start payment right now: {pay_err}",
        )
    return True


@app.route("/payments/callback", methods=["GET"])
def payment_redirect_callback():
    status = request.args.get("status", "pending")
    tx_ref = request.args.get("tx_ref", "")
    return (
        f"<h3>Vault 9 Payment ({status.upper()})</h3>"
        f"<p>Reference: <code>{tx_ref}</code>. You may return to WhatsApp now.</p>",
        200,
    )


@app.route("/webhooks/payments", methods=["POST"])
def flutterwave_payment_webhook():
    expected_hash = get_flw_webhook_hash()
    incoming_hash = (request.headers.get("verif-hash") or "").strip()
    if expected_hash and incoming_hash != expected_hash:
        return jsonify({"status": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    event_data = payload.get("data") or {}
    tx_ref = (event_data.get("tx_ref") or "").strip()
    flw_id = event_data.get("id")

    if not tx_ref or not flw_id:
        return jsonify({"status": "ignored"}), 200

    tx = PaymentTransaction.query.filter_by(tx_ref=tx_ref).first()
    if not tx:
        return jsonify({"status": "unknown_tx_ref"}), 200

    if tx.status == "PAID":
        return jsonify({"status": "already_processed"}), 200

    try:
        verified = verify_transaction(flw_id)
    except Exception as err:
        return jsonify({"status": "verify_error", "detail": str(err)}), 502

    v_status = (verified.get("status") or "").lower()
    v_currency = (verified.get("currency") or "").upper()
    v_amount = Decimal(str(verified.get("amount") or "0"))

    if v_status != "successful" or v_currency != tx.currency or v_amount < Decimal(str(tx.amount)):
        tx.status = "FAILED"
        tx.flw_tx_id = str(flw_id)
        tx.raw_payload = json.dumps(verified)[:4000]
        db.session.commit()
        return jsonify({"status": "verification_mismatch"}), 200

    tx.status = "PAID"
    tx.flw_tx_id = str(flw_id)
    tx.paid_at = _utc_now_naive()
    tx.raw_payload = json.dumps(verified)[:4000]

    unlock_note = ""
    if tx.plan_code == "enterprise_seats" and tx.company_id:
        comp = db.session.get(Company, tx.company_id)
        if comp:
            comp.max_seats = (comp.max_seats or 0) + (tx.seat_qty or 1)
            comp.is_active = True
            unlock_note = f"{comp.name} capacity upgraded by +{tx.seat_qty} seats (Total: {comp.max_seats} seats)."
    elif tx.user_id:
        usr = db.session.get(Farmer, tx.user_id)
        if usr:
            if hasattr(usr, "is_licensed"):
                usr.is_licensed = True
            if hasattr(usr, "subscription_tier"):
                usr.subscription_tier = "PRO"
            unlock_note = "Vault 9 Personal Pro is now active on your account."

    db.session.commit()

    if tx.phone_number:
        send_whatsapp_message(
            tx.phone_number,
            f"Payment Confirmed — *ZMW {tx.amount}*\n"
            f"Ref: `{tx.tx_ref}`\n"
            f"{unlock_note}",
        )

    return jsonify({"status": "ok"}), 200


def handle_dual_mode_commands(sender_phone: str, raw_text: str, upper_text: str, user=None, company=None, whitelist_entry=None) -> bool:
    if upper_text in ("MODE", "MY MODE", "PERSONAL MODE", "HOSPITAL MODE", "WARD STATUS"):
        if company:
            dept = getattr(whitelist_entry, "department", None) or getattr(user, "department", None) or "General / Ward"
            role = getattr(whitelist_entry, "role_title", None) or getattr(user, "role_title", None) or "Staff"
            stage = getattr(user, "current_stage", "AWAKENING")
            send_whatsapp_message(
                sender_phone,
                f"*Mode: Corporate / Hospital Operations*\n"
                f"Organization: *{company.name}*\n"
                f"Unit / Ward: *{dept}* | Role: *{role}*\n"
                f"Stage: *{stage}*\n\n"
                "Commands:\n"
                "- *WARD [Ward Name] | [Update]* — Log ward/shift telemetry\n"
                "- *BLOCKER [STOCKOUT|EQUIPMENT|SHIFT_GAP|FLOW_DELAY] | [Details]* — Log operational blocker\n"
                "- *DASHBOARD* — View live scorecard card",
            )
        else:
            stage = getattr(user, "current_stage", "AWAKENING") if user else "AWAKENING"
            send_whatsapp_message(
                sender_phone,
                f"*Mode: Personal Execution & Discipline*\n"
                f"Stage: *{stage}*\n\n"
                "Commands:\n"
                "- *CHECKIN [Win / Focus / Blocker]* — Log personal execution check-in\n"
                "- *PAY PERSONAL* — Upgrade to Personal Pro (K150/mo)\n"
                "- *DASHBOARD* — View personal scorecard",
            )
        return True

    if upper_text.startswith(("WARD ", "SHIFT ")):
        payload_text = raw_text.split(None, 1)[1].strip() if len(raw_text.split(None, 1)) > 1 else ""
        if not payload_text:
            send_whatsapp_message(sender_phone, "Usage: *WARD Maternity | 18 admissions, 2 nurse gaps on night shift*")
            return True
        if "|" in payload_text:
            ward_name, details = [part.strip() for part in payload_text.split("|", 1)]
        else:
            ward_name = getattr(whitelist_entry, "department", None) or getattr(user, "department", None) or "General Ward"
            details = payload_text
        if user and hasattr(user, "department") and ward_name:
            user.department = ward_name[:120]
        if user and hasattr(user, "last_checkin_note"):
            user.last_checkin_note = f"[{ward_name}] {details}"[:500]
        if user and hasattr(user, "last_checkin_at"):
            user.last_checkin_at = _utc_now_naive()
        db.session.commit()
        send_whatsapp_message(
            sender_phone,
            f"Logged *Ward / Shift Update*\n"
            f"Ward: *{ward_name}*\n"
            f"Summary: {details}",
        )
        return True

    if upper_text.startswith("BLOCKER "):
        body = raw_text.split(None, 1)[1].strip() if len(raw_text.split(None, 1)) > 1 else ""
        if not body:
            send_whatsapp_message(
                sender_phone,
                "Usage: *BLOCKER STOCKOUT | IV fluids low in Surgical Ward*\n"
                "Categories: *STOCKOUT*, *EQUIPMENT*, *SHIFT_GAP*, *FLOW_DELAY*",
            )
            return True
        if "|" in body:
            cat_raw, desc = [p.strip() for p in body.split("|", 1)]
            category = re.sub(r"[^A-Z0-9_]", "", cat_raw.upper()) or "GENERAL"
        else:
            category = "GENERAL"
            desc = body
        ward_name = getattr(whitelist_entry, "department", None) or getattr(user, "department", None) or "General"
        if user and hasattr(user, "last_blocker"):
            user.last_blocker = f"[{category} - {ward_name}] {desc}"[:500]
        db.session.commit()
        send_whatsapp_message(
            sender_phone,
            f"Blocker Recorded (*{category}*)\n"
            f"Ward / Unit: *{ward_name}*\n"
            f"Issue: {desc}",
        )
        return True

    if upper_text.startswith("CHECKIN ") and not company:
        note = raw_text.split(None, 1)[1].strip()
        if not note:
            send_whatsapp_message(sender_phone, "Usage: *CHECKIN Completed 3 deep-work blocks; need earlier sleep*")
            return True
        if user and hasattr(user, "last_checkin_note"):
            user.last_checkin_note = note[:500]
        if user and hasattr(user, "last_checkin_at"):
            user.last_checkin_at = _utc_now_naive()
        db.session.commit()
        send_whatsapp_message(sender_phone, f'Personal check-in saved:\n"{note}"')
        return True

    return False


@app.route("/cron/vault-reminders", methods=["POST", "GET"])
def cron_vault_reminders():
    auth_hdr = request.headers.get("Authorization", "")
    token_arg = request.args.get("key", "")
    expected = ADMIN_API_KEY or os.getenv("CRON_SECRET", "")
    if expected and token_arg != expected and auth_hdr != f"Bearer {expected}":
        return jsonify({"error": "unauthorized"}), 401
    result = dispatch_scheduled_reminders(send_whatsapp_message)
    return jsonify({"status": "ok", **result}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))