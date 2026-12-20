from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re
from database import db
from models import Farmer, VaultDailyLog, VaultGrowReport, VaultLegacyEntry, VaultMoneyEntry

LUSAKA_TZ = timezone(timedelta(hours=2))

def lusaka_now():
    return datetime.now(LUSAKA_TZ)

def lusaka_today_str():
    return lusaka_now().strftime("%Y-%m-%d")

def lusaka_week_key():
    dt = lusaka_now()
    return f"{dt.isocalendar().year}-W{dt.isocalendar().week:02d}"

def get_or_create_daily_log(farmer, log_date=None):
    day = log_date or lusaka_today_str()
    row = VaultDailyLog.query.filter_by(farmer_id=getattr(farmer, "id", None), log_date=day).first()
    if not row:
        row = VaultDailyLog(farmer_id=getattr(farmer, "id", None), log_date=day)
        db.session.add(row)
        db.session.flush()
    return row

def compute_daily_score(log):
    score = 0
    if any(bool((t or "").strip()) for t in (log.top_1, log.top_2, log.top_3)):
        score += 20
    if log.done_1 or log.done_2 or log.done_3:
        score += 30
    if VaultMoneyEntry.query.filter_by(farmer_id=log.farmer_id, log_date=log.log_date).first() is not None:
        score += 15
    if log.water_ok or log.walk_ok or log.sleep_ok:
        score += 15
    if bool((log.learning_note or "").strip()):
        score += 10
    if bool((log.evening_win or "").strip()) or bool(log.work_closed):
        score += 10
    log.daily_score = min(100, score)
    return log.daily_score

def _set_flow(farmer, flow, step, ttl_minutes=30):
    setattr(farmer, "active_flow", flow)
    setattr(farmer, "active_step", step)
    setattr(farmer, "flow_expires_at", datetime.utcnow() + timedelta(minutes=ttl_minutes) if flow else None)

def _clear_flow(farmer):
    setattr(farmer, "active_flow", None)
    setattr(farmer, "active_step", None)
    setattr(farmer, "flow_expires_at", None)

def _expire_if_needed(farmer):
    if getattr(farmer, "active_flow", None) and getattr(farmer, "flow_expires_at", None) and datetime.utcnow() > getattr(farmer, "flow_expires_at", None):
        _clear_flow(farmer)

def _format_menu(farmer):
    name = (getattr(farmer, 'full_name', None) or "Partner").split()[0]
    return (
        f"*Vault 9 Menu* ({name})\n"
        "• *VISION* — Set 2027 vision\n"
        "• *TOP3* — Set today Top 3 priorities\n"
        "• *WORK* / *DONE* / *STUCK* — Execution & blockers\n"
        "• *MONEY* / *REPORT* — Cashflow (+500 sale, -120 seed)\n"
        "• *HEALTH* / *WALK DONE* — Water, walk, sleep\n"
        "• *PEOPLE* — Daily check-in\n"
        "• *LEARN* — Log today insight\n"
        "• *WIN:* <note> / *CLOSE* — Evening win & shutdown\n"
        "• *SCORE* — Today 100-pt score\n"
        "• *GROW REPORT* / *TEAM SCORE*\n"
        "• *LANGUAGE* / *PAY* / *STOP* / *HELP*"
    )

def _format_score(farmer):
    log = get_or_create_daily_log(farmer)
    score = compute_daily_score(log)
    db.session.commit()
    streak = getattr(farmer, "high_momentum_streaks", 0) or 0
    done_count = sum(1 for x in (log.done_1, log.done_2, log.done_3) if x)
    return f"*Score ({log.log_date})*: *{score}/100* | Streak: *{streak}d* | Top3 Done: *{done_count}/3*"

def _money_summary_text(farmer, day):
    entries = VaultMoneyEntry.query.filter_by(farmer_id=getattr(farmer, "id", None), log_date=day).order_by(VaultMoneyEntry.id.asc()).all()
    if not entries:
        return f"No money entries for *{day}*. Send `+500 sale` or `-120 seed`."
    total_in = sum((Decimal(e.amount_zmw) for e in entries if e.direction == "IN"), Decimal("0.00"))
    total_out = sum((Decimal(e.amount_zmw) for e in entries if e.direction == "OUT"), Decimal("0.00"))
    net = total_in - total_out
    lines = [f"*Money Report ({day})*"]
    for e in entries[-10:]:
        sign = "+" if e.direction == "IN" else "-"
        lines.append(f"• {sign}ZMW {Decimal(e.amount_zmw):,.2f}" + (f" — {e.note}" if e.note else ""))
    lines.append(f"In: *ZMW {total_in:,.2f}* | Out: *ZMW {total_out:,.2f}* | Net: *ZMW {net:,.2f}*")
    return "\n".join(lines)

def _parse_money_line(text):
    m = re.match(r"^\s*([+-])\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)\s*(.*)$", text.strip())
    if not m:
        return None
    sign, amt_str, note = m.groups()
    try:
        amt = Decimal(amt_str.replace(",", ""))
    except InvalidOperation:
        return None
    if amt <= 0:
        return None
    return ("IN" if sign == "+" else "OUT"), amt, (note or "").strip()[:300]

def _handle_active_step(farmer, raw_text, upper_text, ai_reply_fn=None):
    flow = getattr(farmer, "active_flow", None)
    step = getattr(farmer, "active_step", None)
    if not flow or not step:
        return None
    if flow == "ONBOARD":
        if step == "NAME":
            setattr(farmer, "full_name", raw_text.strip()[:160])
            _set_flow(farmer, "ONBOARD", "DISTRICT")
            db.session.commit()
            return f"Welcome, *{getattr(farmer, 'full_name', None)}*. Which *district* are you in?"
        if step == "DISTRICT":
            setattr(farmer, "district", raw_text.strip()[:120])
            _set_flow(farmer, "ONBOARD", "LANG")
            db.session.commit()
            return "Choose language: *EN*, *NY*, or *BM*."
        if step == "LANG":
            setattr(farmer, "language", upper_text.strip()[:24] if upper_text.strip() in ("EN", "NY", "BM") else "EN")
            _set_flow(farmer, "ONBOARD", "VISION")
            db.session.commit()
            return "What is your *2027 Vision* in one clear sentence?"
        if step == "VISION":
            setattr(farmer, "vision", raw_text.strip()[:1000])
            setattr(farmer, "goal_2027", getattr(farmer, "vision", None))
            if not getattr(farmer, "trial_end", None):
                setattr(farmer, "trial_end", datetime.utcnow() + timedelta(days=14))
            _clear_flow(farmer)
            db.session.commit()
            district = getattr(farmer, 'district', None)
            vision = getattr(farmer, 'vision', None)
            return f"Vision saved for *{district}*: _{vision}_. Send *TOP3* to start today."
    if flow == "VISION":
        if step == "CONFIRM_REPLACE" and getattr(farmer, "vision", None):
            if upper_text in ("YES", "Y", "UPDATE", "REPLACE"):
                _set_flow(farmer, "VISION", "AWAIT_TEXT")
                db.session.commit()
                return "Send your new *2027 Vision*:"
            _clear_flow(farmer)
            db.session.commit()
            _v9_vision_1 = getattr(farmer, 'vision', None)
            return f"Kept vision: _{_v9_vision_1}_"
        setattr(farmer, "vision", raw_text.strip()[:1000])
        setattr(farmer, "goal_2027", getattr(farmer, "vision", None))
        _clear_flow(farmer)
        db.session.commit()
        _v9_vision_1 = getattr(farmer, 'vision', None)
        return f"Updated vision: _{_v9_vision_1}_"
    if flow == "TOP3":
        log = get_or_create_daily_log(farmer)
        if step == "T1":
            log.top_1 = raw_text.strip()[:300]
            _set_flow(farmer, "TOP3", "T2")
            db.session.commit()
            return "Saved #1. What is *Priority #2* today?"
        if step == "T2":
            log.top_2 = raw_text.strip()[:300]
            _set_flow(farmer, "TOP3", "T3")
            db.session.commit()
            return "Saved #2. What is *Priority #3* today?"
        if step == "T3":
            log.top_3 = raw_text.strip()[:300]
            compute_daily_score(log)
            _clear_flow(farmer)
            db.session.commit()
            return f"*Top 3 Set*\n1. {log.top_1}\n2. {log.top_2}\n3. {log.top_3}\nScore: *{log.daily_score}/100*"
    if flow == "DONE" and step == "PICK":
        log = get_or_create_daily_log(farmer)
        c = upper_text.strip()
        if c in ("1", "T1"):
            log.done_1 = True
        elif c in ("2", "T2"):
            log.done_2 = True
        elif c in ("3", "T3"):
            log.done_3 = True
        elif c in ("ALL", "3/3"):
            log.done_1 = True
            if log.top_2:
                log.done_2 = True
            if log.top_3:
                log.done_3 = True
        else:
            return "Reply *1*, *2*, *3*, or *ALL*."
        compute_daily_score(log)
        _clear_flow(farmer)
        db.session.commit()
        return f"Updated! Score: *{log.daily_score}/100*."
    if flow == "STUCK" and step == "DESCRIBE":
        problem = raw_text.strip()
        _clear_flow(farmer)
        if hasattr(farmer, "core_friction"):
            setattr(farmer, "core_friction", problem[:1000])
        db.session.commit()
        if callable(ai_reply_fn):
            out = ai_reply_fn(f"User is stuck on: {problem}. Give a concise 3-step unblock plan.")
            if out:
                return f"*Unblock Plan*\n{out}"
        return f"Blocker noted: {problem}. Take one 15-min step and reply *DONE*."
    if flow == "HEALTH" and step == "CHECK":
        log = get_or_create_daily_log(farmer)
        t = upper_text.strip()
        if "WATER" in t or "1" in t:
            log.water_ok = True
        if "WALK" in t or "2" in t:
            log.walk_ok = True
        if "SLEEP" in t or "REST" in t or "3" in t:
            log.sleep_ok = True
        if t in ("ALL", "YES", "DONE", "OK"):
            log.water_ok = log.walk_ok = log.sleep_ok = True
        if not (log.water_ok or log.walk_ok or log.sleep_ok):
            log.water_ok = True
        compute_daily_score(log)
        _clear_flow(farmer)
        db.session.commit()
        return f"Health saved. Score: *{log.daily_score}/100*."
    if flow == "PEOPLE" and step == "WHO":
        log = get_or_create_daily_log(farmer)
        log.person_checked = raw_text.strip()[:200]
        _clear_flow(farmer)
        db.session.commit()
        return f"People check-in saved: *{log.person_checked}*."
    if flow == "LEARN" and step == "NOTE":
        log = get_or_create_daily_log(farmer)
        log.learning_note = raw_text.strip()[:1000]
        compute_daily_score(log)
        _clear_flow(farmer)
        db.session.commit()
        return f"Learning saved. Score: *{log.daily_score}/100*."
    if flow == "WIN" and step == "NOTE":
        log = get_or_create_daily_log(farmer)
        log.evening_win = raw_text.strip()[:1000]
        log.work_closed = True
        compute_daily_score(log)
        _clear_flow(farmer)
        db.session.commit()
        return f"Win saved & day closed. Score: *{log.daily_score}/100*."
    if flow == "LANGUAGE" and step == "PICK":
        m = {"1": "EN", "EN": "EN", "2": "NY", "NY": "NY", "3": "BM", "BM": "BM"}
        if upper_text.strip() not in m:
            return "Reply *1* (EN), *2* (NY), or *3* (BM)."
        setattr(farmer, "language", m[upper_text.strip()])
        _clear_flow(farmer)
        db.session.commit()
        _v9_language_1 = getattr(farmer, 'language', None)
        return f"Language set to *{_v9_language_1}*."
    if flow == "GROW_REPORT":
        if step == "DISTRICT":
            setattr(farmer, "core_friction", f"GR_DIST:{raw_text.strip()[:120]}")
            setattr(farmer, "active_step", "COOP")
            db.session.commit()
            return "Which *cooperative* is this for?"
        if step == "COOP":
            setattr(farmer, "core_friction", (getattr(farmer, "core_friction", None) or "") + f"|GR_COOP:{raw_text.strip()[:200]}")
            setattr(farmer, "active_step", "ACTIVITY")
            db.session.commit()
            return "Describe the *activity* completed:"
        if step == "ACTIVITY":
            setattr(farmer, "core_friction", (getattr(farmer, "core_friction", None) or "") + f"|GR_ACT:{raw_text.strip()[:300]}")
            setattr(farmer, "active_step", "COUNTS")
            db.session.commit()
            return "Enter counts as `Men, Women, Youth` (e.g. `10, 15, 5`):"
        if step == "COUNTS":
            parts = [int(x) for x in re.findall(r"\d+", raw_text)]
            men = parts[0] if len(parts) > 0 else 0
            women = parts[1] if len(parts) > 1 else 0
            youth = parts[2] if len(parts) > 2 else 0
            meta = dict(seg.split(":", 1) for seg in (getattr(farmer, "core_friction", None) or "").split("|") if ":" in seg)
            rep = VaultGrowReport(
                farmer_id=getattr(farmer, "id", None),
                company_id=getattr(farmer, "company_id", None),
                district=meta.get("GR_DIST") or (getattr(farmer, "district", None) or "Lusaka"),
                cooperative=meta.get("GR_COOP") or "Coop",
                activity=meta.get("GR_ACT") or "Activity",
                men_count=men,
                women_count=women,
                youth_count=youth,
            )
            db.session.add(rep)
            _clear_flow(farmer)
            db.session.commit()
            return f"Grow Report #{rep.id} saved ({rep.district}) — M:{men}, W:{women}, Y:{youth}."
    return None


def handle_vault9_message(farmer, raw_text, ai_reply_fn=None):
    if not farmer:
        return None
    _expire_if_needed(farmer)
    txt = (raw_text or "").strip()
    if not txt:
        return None
    upper = txt.upper()

    if upper in ("START", "BEGIN"):
        if hasattr(farmer, "onboarding_step") and getattr(farmer, "onboarding_step") != "ACTIVE":
            if "_start_onboarding" in globals():
                return _start_onboarding(farmer)
        if "_format_menu" in globals():
            return _format_menu(farmer)
        return "Vault 9 active. Reply MENU to view commands or TOP3 to set your top 3 priorities."

    if upper in ("MENU", "VAULT MENU", "VAULTS"):
        if "_format_menu" in globals():
            return _format_menu(farmer)
        return "Vault 9 Menu:\n- TOP3: Set/view top 3 daily priorities\n- SCORE: View daily execution score\n- MENU: Show this menu"
    if upper in ("CANCEL", "EXIT", "RESET"):
        _clear_flow(farmer)
        db.session.commit()
        return "Cleared. Send *MENU* anytime."
    if upper in ("MENU", "VAULT MENU", "VAULTS"):
        _clear_flow(farmer)
        db.session.commit()
        return _format_menu(farmer)
    if upper in ("HELP", "?"):
        return "Commands: `HI`, `START`, `VISION`, `TOP3`, `WORK`, `DONE`, `STUCK`, `+500 sale`, `MONEY`, `REPORT`, `HEALTH`, `WALK DONE`, `PEOPLE`, `LEARN`, `WIN: <note>`, `CLOSE`, `SCORE`, `GROW REPORT`, `TEAM SCORE`, `LANGUAGE`, `PAY`, `STOP`"
    if upper in ("STOP", "PAUSE"):
        setattr(farmer, "reminders_paused_until", datetime.utcnow() + timedelta(days=7))
        _clear_flow(farmer)
        db.session.commit()
        return "Reminders paused for 7 days. Send *START* to resume."
    if upper in ("HI", "HELLO", "HEY", "VAULT 9", "VAULT9", "START", "MENU"):
        if not getattr(farmer, 'full_name', None) or not getattr(farmer, "district", None) or not getattr(farmer, "vision", None):
            _set_flow(farmer, "ONBOARD", "NAME")
            db.session.commit()
            return "Welcome to *Vault 9*. What is your *full name*?"
        setattr(farmer, "reminders_paused_until", None)
        _clear_flow(farmer)
        db.session.commit()
        return _format_menu(farmer)
    pm = _parse_money_line(txt)
    if pm:
        direction, amt, note = pm
        day = lusaka_today_str()
        db.session.add(VaultMoneyEntry(farmer_id=getattr(farmer, "id", None), log_date=day, direction=direction, amount_zmw=amt, note=note))
        log = get_or_create_daily_log(farmer, day)
        compute_daily_score(log)
        db.session.commit()
        sign = "+" if direction == "IN" else "-"
        return f"Saved *{sign}ZMW {amt:,.2f}*{(' — ' + note) if note else ''}. Score: *{log.daily_score}/100*"
    step_out = _handle_active_step(farmer, txt, upper, ai_reply_fn=ai_reply_fn)
    if step_out is not None:
        return step_out
    if upper == "VISION" or upper.startswith("VISION "):
        tail = txt[6:].strip() if upper.startswith("VISION ") else ""
        if tail:
            setattr(farmer, "vision", tail[:1000])
            setattr(farmer, "goal_2027", getattr(farmer, "vision", None))
            db.session.commit()
            _v9_vision_1 = getattr(farmer, 'vision', None)
            return f"Vision saved: _{_v9_vision_1}_"
        if getattr(farmer, "vision", None):
            _set_flow(farmer, "VISION", "CONFIRM_REPLACE")
            db.session.commit()
            _v9_vision_1 = getattr(farmer, 'vision', None)
            return f"Current Vision: _{_v9_vision_1}_\nReply *YES* to update or *NO* to keep."
        _set_flow(farmer, "VISION", "AWAIT_TEXT")
        db.session.commit()
        return "What is your *2027 Vision* in one clear sentence?"
    if upper in ("TOP3", "TOP 3"):
        _set_flow(farmer, "TOP3", "T1")
        db.session.commit()
        return "What is *Priority #1* today?"
    if upper in ("WORK", "TODAY", "TASKS"):
        log = get_or_create_daily_log(farmer)
        return f"*Work ({log.log_date})*\n1. {log.top_1 or '-'} ({'Done' if log.done_1 else 'Open'})\n2. {log.top_2 or '-'} ({'Done' if log.done_2 else 'Open'})\n3. {log.top_3 or '-'} ({'Done' if log.done_3 else 'Open'})"
    if upper == "DONE":
        _set_flow(farmer, "DONE", "PICK")
        db.session.commit()
        return "Which priority did you finish? Reply *1*, *2*, *3*, or *ALL*."
    if upper == "STUCK" or upper.startswith("STUCK "):
        tail = txt[5:].strip() if upper.startswith("STUCK ") else ""
        if tail:
            if hasattr(farmer, "core_friction"):
                setattr(farmer, "core_friction", tail[:1000])
                db.session.commit()
            if callable(ai_reply_fn):
                out = ai_reply_fn(f"User is stuck on: {tail}. Give a concise 3-step unblock plan.")
                if out:
                    return f"*Unblock Plan*\n{out}"
            return f"Blocker noted: {tail}. Reply *DONE* when unblocked."
        _set_flow(farmer, "STUCK", "DESCRIBE")
        db.session.commit()
        return "What are you stuck on?"
    if upper in ("MONEY", "REPORT", "CASH"):
        return _money_summary_text(farmer, lusaka_today_str())
    if upper in ("WALK DONE", "WALKDONE"):
        log = get_or_create_daily_log(farmer)
        log.walk_ok = True
        compute_daily_score(log)
        db.session.commit()
        return f"Walk done! Score: *{log.daily_score}/100*."
    if upper == "HEALTH":
        _set_flow(farmer, "HEALTH", "CHECK")
        db.session.commit()
        return "Health check: reply *WATER*, *WALK*, *SLEEP*, or *ALL*."
    if upper == "PEOPLE":
        _set_flow(farmer, "PEOPLE", "WHO")
        db.session.commit()
        return "Who did you check in with today?"
    if upper == "LEARN" or upper.startswith("LEARN "):
        tail = txt[5:].strip() if upper.startswith("LEARN ") else ""
        if tail:
            log = get_or_create_daily_log(farmer)
            log.learning_note = tail[:1000]
            compute_daily_score(log)
            db.session.commit()
            return f"Learning logged. Score: *{log.daily_score}/100*."
        _set_flow(farmer, "LEARN", "NOTE")
        db.session.commit()
        return "What is one lesson from today?"
    if upper.startswith("WIN:") or upper.startswith("WIN ") or upper in ("WIN", "CLOSE"):
        note = txt.split(":", 1)[1].strip() if upper.startswith("WIN:") else (txt[3:].strip() if upper.startswith("WIN ") else "")
        if note:
            log = get_or_create_daily_log(farmer)
            log.evening_win = note[:1000]
            log.work_closed = True
            compute_daily_score(log)
            db.session.commit()
            return f"Win saved & closed. Score: *{log.daily_score}/100*."
        _set_flow(farmer, "WIN", "NOTE")
        db.session.commit()
        return "What was your *win* today?"
    if upper in ("SCORE", "MY SCORE"):
        return _format_score(farmer)
    if upper in ("LANGUAGE", "LANG"):
        _set_flow(farmer, "LANGUAGE", "PICK")
        db.session.commit()
        return "Choose language: *1* EN, *2* NY, *3* BM."
    if upper == "PAY":
        return f"Plan: *{getattr(farmer, 'plan', 'TRIAL')}*. Reply *UPGRADE* to activate full access."
    if upper in ("TEAM SCORE", "TEAM"):
        comp_id = getattr(farmer, "company_id", None)
        members = (Farmer.query.filter_by(company_id=comp_id) if comp_id else Farmer.query).limit(20).all()
        day = lusaka_today_str()
        lines = [f"*Team Score ({day})*"]
        for m in members:
            ml = VaultDailyLog.query.filter_by(farmer_id=m.id, log_date=day).first()
            lines.append(f"• {m.full_name or m.phone_number}: *{ml.daily_score if ml else 0}/100*")
        return "\n".join(lines)
    if upper in ("GROW REPORT", "GROWREPORT"):
        _set_flow(farmer, "GROW_REPORT", "DISTRICT")
        db.session.commit()
        return "*Grow Report* — which *district*?"
    if upper.startswith("LEGACY ") or upper.startswith("LEGACY:"):
        ref = txt.split(":", 1)[1].strip() if ":" in txt else txt[6:].strip()
        if ref:
            db.session.add(VaultLegacyEntry(farmer_id=getattr(farmer, "id", None), week_key=lusaka_week_key(), reflection=ref[:2000]))
            db.session.commit()
            return "Legacy reflection saved."
    return None


def dispatch_scheduled_reminders(send_fn):
    now_local = lusaka_now()
    hhmm = now_local.strftime("%H:%M")
    weekday = now_local.weekday()
    day_str = now_local.strftime("%Y-%m-%d")
    utc_now = datetime.utcnow()
    sent = 0
    schedule = {
        "06:30": "Good morning. Reply *TOP3* to set today Top 3 priorities.",
        "10:00": "10:00 AM check: water & Priority #1 in progress?",
        "12:00": "Midday check: reply *DONE* or *STUCK*.",
        "15:00": "3:00 PM money check: send `+amount note` or `-amount note`.",
        "17:30": "5:30 PM walk reminder: reply *WALK DONE*.",
        "19:00": "7:00 PM reflection: reply *LEARN* with one takeaway.",
        "21:00": "9:00 PM wrap-up: reply *WIN: <note>* or *CLOSE* and check *SCORE*.",
    }
    msg = schedule.get(hhmm)
    if not msg and hhmm == "09:00":
        msg = "9:00 AM reminder: reply *TOP3* to set today priorities."
    elif not msg and weekday == 4 and hhmm == "17:00":
        msg = "Friday wrap-up: reply *SCORE* and *REPORT*."
    elif not msg and weekday == 6 and hhmm == "18:00":
        msg = "Sunday legacy check: reply `LEGACY: <your reflection>`."
    if not msg:
        return {"lusaka_time": now_local.isoformat(), "sent": 0}
    for f in Farmer.query.all():
        if not getattr(f, "phone_number", None):
            continue
        if getattr(f, "reminders_paused_until", None) and f.reminders_paused_until > utc_now:
            continue
        if hhmm == "09:00":
            log = VaultDailyLog.query.filter_by(farmer_id=f.id, log_date=day_str).first()
            if log and (log.top_1 or log.top_2 or log.top_3):
                continue
        if callable(send_fn):
            send_fn(f.phone_number, msg)
            sent += 1
    return {"lusaka_time": now_local.isoformat(), "sent": sent}
