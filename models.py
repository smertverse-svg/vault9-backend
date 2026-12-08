from datetime import datetime, timezone
from database import db


def utc_now():
    return datetime.now(timezone.utc)


class Company(db.Model):
    __tablename__ = 'companies'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    invite_code = db.Column(db.String(64), unique=True, nullable=False, index=True)
    industry = db.Column(db.String(120), default='General Enterprise')
    corporate_context = db.Column(db.Text, nullable=True)
    license_tier = db.Column(db.String(64), default='corporate_pilot')
    max_seats = db.Column(db.Integer, default=50, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=True)
    logo_url = db.Column(db.String(500), nullable=True)
    brand_color = db.Column(db.String(20), default='#C8963E', nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)

    users = db.relationship('UserState', backref='company', lazy=True)
    whitelists = db.relationship('SeatWhitelist', backref='company', lazy=True, cascade='all, delete-orphan')

    def active_seat_count(self) -> int:
        return sum(1 for u in self.users if u.is_licensed)

    def has_open_seat(self) -> bool:
        if not self.is_active:
            return False
        if self.expires_at:
            now = utc_now()
            exp = self.expires_at if self.expires_at.tzinfo else self.expires_at.replace(tzinfo=timezone.utc)
            if now > exp:
                return False
        return self.active_seat_count() < self.max_seats


class SeatWhitelist(db.Model):
    __tablename__ = 'seat_whitelists'

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=False, index=True)
    phone_number = db.Column(db.String(32), nullable=False, index=True)
    full_name = db.Column(db.String(160), nullable=True)
    department = db.Column(db.String(120), nullable=True)
    role_title = db.Column(db.String(120), nullable=True)
    claimed = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now)


class Farmer(db.Model):
    __tablename__ = 'farmers'

    id = db.Column(db.Integer, primary_key=True)
    phone_number = db.Column(db.String(32), unique=True, nullable=False, index=True)
    name = db.Column(db.String(100), nullable=True)
    location = db.Column(db.String(100), nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)

    # 9-Vault Deterministic FSM & Profile State
    active_flow = db.Column(db.String(48), nullable=True)
    active_step = db.Column(db.String(48), nullable=True)
    flow_expires_at = db.Column(db.DateTime, nullable=True)
    district = db.Column(db.String(120), nullable=True)
    language = db.Column(db.String(24), default='EN', nullable=False)
    plan = db.Column(db.String(32), default='TRIAL', nullable=False)
    vision = db.Column(db.Text, nullable=True)
    goal_2027 = db.Column(db.Text, nullable=True)
    trial_end = db.Column(db.DateTime, nullable=True)
    reminders_paused_until = db.Column(db.DateTime, nullable=True)

    audits = db.relationship('AuditSubmission', backref='farmer', lazy=True)


class AuditSubmission(db.Model):
    __tablename__ = 'audit_submissions'

    id = db.Column(db.Integer, primary_key=True)
    farmer_id = db.Column(db.Integer, db.ForeignKey('farmers.id'), nullable=True, index=True)
    submitter_phone = db.Column(db.String(32), nullable=True, index=True)
    sector = db.Column(db.String(64), default='GENERAL', nullable=True, index=True)
    department = db.Column(db.String(120), nullable=True, index=True)
    title = db.Column(db.String(200), nullable=True)
    details = db.Column(db.Text, nullable=True)
    raw_payload = db.Column(db.JSON, nullable=True)
    message_type = db.Column(db.String(30), default='text', nullable=False)
    content = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), default='PENDING', nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now, index=True)


class UserState(db.Model):
    __tablename__ = 'user_states'

    id = db.Column(db.Integer, primary_key=True)
    phone_number = db.Column(db.String(32), unique=True, nullable=False, index=True)

    # Licensing, sector & role identity ('solo' | 'corporate' | 'parliament_mp' | sector)
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=True, index=True)
    is_licensed = db.Column(db.Boolean, default=True, nullable=False)
    account_type = db.Column(db.String(32), default='solo', nullable=False)
    full_name = db.Column(db.String(160), nullable=True)
    department = db.Column(db.String(120), nullable=True)
    role_title = db.Column(db.String(120), nullable=True)
    primary_kpi = db.Column(db.Text, nullable=True)

    # Onboarding state: 'NONE' | 'AWAIT_ROLE_DEPT' | 'AWAIT_PRIMARY_KPI' | 'ACTIVE'
    onboarding_step = db.Column(db.String(24), default='ACTIVE', nullable=False)

    # 3-Stage Engine: 'AWAKENING' (Scan) -> 'REGENERATION' (Build) -> 'MASTERY' (Release)
    current_stage = db.Column(db.String(24), default='AWAKENING', nullable=False)
    scan_step = db.Column(db.Integer, default=1, nullable=False)  # 1..3 during AWAKENING
    scan_completed = db.Column(db.Boolean, default=False, nullable=False)

    # Core coaching & telemetry state
    momentum_score = db.Column(db.Float, default=50.0, nullable=False)  # 0 to 100 scale
    confidence_index = db.Column(db.Float, default=50.0, nullable=False)  # 0 to 100 scale
    cognitive_load = db.Column(db.String(20), default='balanced')  # strategic, tactical, overwhelmed, balanced
    emotional_valence = db.Column(db.String(20), default='neutral')  # driven, stressed, fatigued, focused, neutral
    core_friction = db.Column(db.Text, nullable=True)
    compromised_capital = db.Column(db.String(50), default='Financial')  # Tracks 9 Capitals / 7 Pillars under threat
    checkins_count = db.Column(db.Integer, default=0, nullable=False)
    high_momentum_streaks = db.Column(db.Integer, default=0, nullable=False)
    last_checkin_note = db.Column(db.String(500), nullable=True)
    last_checkin_at = db.Column(db.DateTime, nullable=True)
    last_blocker = db.Column(db.String(500), nullable=True)
    last_updated = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    # 9-Vault Deterministic FSM & Profile State
    active_flow = db.Column(db.String(48), nullable=True)
    active_step = db.Column(db.String(48), nullable=True)
    flow_expires_at = db.Column(db.DateTime, nullable=True)
    district = db.Column(db.String(120), nullable=True)
    language = db.Column(db.String(24), default='EN', nullable=False)
    plan = db.Column(db.String(32), default='TRIAL', nullable=False)
    vision = db.Column(db.Text, nullable=True)
    goal_2027 = db.Column(db.Text, nullable=True)
    trial_end = db.Column(db.DateTime, nullable=True)
    reminders_paused_until = db.Column(db.DateTime, nullable=True)


class ConversationHistory(db.Model):
    __tablename__ = 'conversation_histories'

    id = db.Column(db.Integer, primary_key=True)
    sender_phone = db.Column(db.String(50), index=True, nullable=False)
    role = db.Column(db.String(20), nullable=False)  # 'user' or 'assistant'
    message = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now, index=True)


class CorporateEscalation(db.Model):
    __tablename__ = 'corporate_escalations'

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=False, index=True)
    reporter_phone = db.Column(db.String(30), nullable=False)
    reporter_name = db.Column(db.String(120), nullable=True)
    department = db.Column(db.String(120), nullable=True)
    role_title = db.Column(db.String(120), nullable=True)
    summary = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(30), default='OPEN', nullable=False)  # OPEN | IN_PROGRESS | RESOLVED
    resolution_note = db.Column(db.Text, nullable=True)
    resolved_by = db.Column(db.String(120), nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)


class OffboardingHandover(db.Model):
    __tablename__ = 'offboarding_handovers'

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=False, index=True)
    employee_phone = db.Column(db.String(32), nullable=False, index=True)
    employee_name = db.Column(db.String(160), nullable=True)
    department = db.Column(db.String(120), nullable=True)
    role_title = db.Column(db.String(120), nullable=True)
    successor_name = db.Column(db.String(160), nullable=True)
    handover_summary = db.Column(db.Text, nullable=False)
    pending_items = db.Column(db.Text, nullable=True)
    seat_released = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now)


class HRDirective(db.Model):
    __tablename__ = 'hr_directives'

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=False, index=True)
    target_department = db.Column(db.String(120), default='ALL', nullable=False)
    message = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now)


class PaymentTransaction(db.Model):
    __tablename__ = 'payment_transactions'

    id = db.Column(db.Integer, primary_key=True)
    tx_ref = db.Column(db.String(96), unique=True, nullable=False, index=True)
    flw_tx_id = db.Column(db.String(64), nullable=True, index=True)
    provider = db.Column(db.String(32), nullable=False, default='flutterwave')
    plan_code = db.Column(db.String(48), nullable=False)
    seat_qty = db.Column(db.Integer, nullable=False, default=1)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    currency = db.Column(db.String(8), nullable=False, default='ZMW')
    payment_channel = db.Column(db.String(32), nullable=False, default='hosted')
    phone_number = db.Column(db.String(32), nullable=True)
    status = db.Column(db.String(24), nullable=False, default='PENDING', index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('farmers.id'), nullable=True, index=True)
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=True, index=True)
    raw_payload = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)
    paid_at = db.Column(db.DateTime, nullable=True)


class VaultDailyLog(db.Model):
    __tablename__ = 'vault_daily_logs'

    id = db.Column(db.Integer, primary_key=True)
    farmer_id = db.Column(db.Integer, db.ForeignKey('farmers.id'), nullable=False, index=True)
    log_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD (Africa/Lusaka)
    top_1 = db.Column(db.String(300), nullable=True)
    top_2 = db.Column(db.String(300), nullable=True)
    top_3 = db.Column(db.String(300), nullable=True)
    done_1 = db.Column(db.Boolean, default=False, nullable=False)
    done_2 = db.Column(db.Boolean, default=False, nullable=False)
    done_3 = db.Column(db.Boolean, default=False, nullable=False)
    water_ok = db.Column(db.Boolean, default=False, nullable=False)
    walk_ok = db.Column(db.Boolean, default=False, nullable=False)
    sleep_ok = db.Column(db.Boolean, default=False, nullable=False)
    person_checked = db.Column(db.String(200), nullable=True)
    learning_note = db.Column(db.Text, nullable=True)
    evening_win = db.Column(db.Text, nullable=True)
    work_closed = db.Column(db.Boolean, default=False, nullable=False)
    daily_score = db.Column(db.Integer, default=0, nullable=False)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)


class VaultMoneyEntry(db.Model):
    __tablename__ = 'vault_money_entries'

    id = db.Column(db.Integer, primary_key=True)
    farmer_id = db.Column(db.Integer, db.ForeignKey('farmers.id'), nullable=False, index=True)
    log_date = db.Column(db.String(10), nullable=False, index=True)
    direction = db.Column(db.String(8), nullable=False)  # IN | OUT
    amount_zmw = db.Column(db.Numeric(12, 2), nullable=False)
    note = db.Column(db.String(300), nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)


class VaultLegacyEntry(db.Model):
    __tablename__ = 'vault_legacy_entries'

    id = db.Column(db.Integer, primary_key=True)
    farmer_id = db.Column(db.Integer, db.ForeignKey('farmers.id'), nullable=False, index=True)
    week_key = db.Column(db.String(16), nullable=False, index=True)
    reflection = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now)


class VaultGrowReport(db.Model):
    __tablename__ = 'vault_grow_reports'

    id = db.Column(db.Integer, primary_key=True)
    farmer_id = db.Column(db.Integer, db.ForeignKey('farmers.id'), nullable=False, index=True)
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=True, index=True)
    district = db.Column(db.String(120), nullable=False)
    cooperative = db.Column(db.String(200), nullable=False)
    activity = db.Column(db.String(300), nullable=False)
    men_count = db.Column(db.Integer, default=0, nullable=False)
    women_count = db.Column(db.Integer, default=0, nullable=False)
    youth_count = db.Column(db.Integer, default=0, nullable=False)
    photo_url = db.Column(db.String(500), nullable=True)
    gps_coords = db.Column(db.String(120), nullable=True)
    status = db.Column(db.String(24), default='PENDING', nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now)