from pathlib import Path
import os
import uuid
import requests
from io import BytesIO
from PIL import Image, ImageDraw, ImageFont

CARD_DIR = "/tmp/vault9_cards"
os.makedirs(CARD_DIR, exist_ok=True)



def _paste_shadow(base_img, box, radius=16, offset=(0, 8), blur_radius=10, alpha=95):
    from PIL import Image, ImageDraw, ImageFilter
    x1, y1, x2, y2 = [int(v) for v in box]
    pad = blur_radius * 2 + max(abs(offset[0]), abs(offset[1])) + 6
    sx1 = max(0, x1 - pad)
    sy1 = max(0, y1 - pad)
    sx2 = min(base_img.width, x2 + pad)
    sy2 = min(base_img.height, y2 + pad)
    if sx2 <= sx1 or sy2 <= sy1:
        return
    patch = Image.new("RGBA", (sx2 - sx1, sy2 - sy1), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(patch)
    rx1 = (x1 - sx1) + offset[0]
    ry1 = (y1 - sy1) + offset[1]
    rx2 = (x2 - sx1) + offset[0]
    ry2 = (y2 - sy1) + offset[1]
    pdraw.rounded_rectangle([rx1, ry1, rx2, ry2], radius=radius, fill=(0, 0, 0, alpha))
    patch = patch.filter(ImageFilter.GaussianBlur(blur_radius))
    base_img.paste(patch, (sx1, sy1), patch)

def _load_font(size: int, bold: bool = False):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def _fetch_logo(logo_url):
    local_logo = Path(__file__).resolve().parent / "assets" / "trade_kings_logo.png"
    url_str = (logo_url or "").strip()

    # If local trade_kings_logo.png exists and URL is local/brand asset or empty, use disk directly
    if local_logo.exists() and (
        not url_str
        or "/brand-logo" in url_str
        or "/assets/trade_kings_logo.png" in url_str
        or "YOUR_HOSTED_LOGO_URL" in url_str
        or "REAL_TRADE_KINGS_LOGO_URL" in url_str
    ):
        try:
            return Image.open(local_logo).convert("RGBA")
        except Exception:
            pass

    if url_str:
        try:
            resp = requests.get(url_str, timeout=6)
            if resp.status_code == 200 and resp.content:
                return Image.open(io.BytesIO(resp.content)).convert("RGBA")
        except Exception:
            pass

    if local_logo.exists():
        try:
            return Image.open(local_logo).convert("RGBA")
        except Exception:
            pass
    return None

def _hex_to_rgb(hex_color: str, fallback=(200, 150, 62)):
    try:
        h = (hex_color or "").lstrip("#")
        if len(h) == 6:
            return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))
    except Exception:
        pass
    return fallback


def render_worker_dashboard_card(company, user, whitelist_entry) -> str:
    W, H = 1080, 1080
    accent = _hex_to_rgb(getattr(company, "brand_color", "#C8963E"))
    bg = (14, 17, 23)
    card_bg = (24, 29, 39)
    white = (245, 247, 250)
    muted = (156, 163, 175)

    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)

    draw.rectangle([48, 44, W - 48, 220], fill=card_bg, outline=accent, width=3)
    logo = _fetch_logo(getattr(company, "logo_url", None))
    text_x = 80
    if logo:
        badge_x1, badge_y1, badge_x2, badge_y2 = 64, 52, 248, 236
        _paste_shadow(img, [badge_x1, badge_y1, badge_x2, badge_y2], radius=20, offset=(0, 8), blur_radius=10, alpha=110)
        draw.rounded_rectangle(
            [badge_x1, badge_y1, badge_x2, badge_y2],
            radius=20,
            fill=(255, 255, 255),
            outline=accent,
            width=2,
        )
        badge_logo = logo.copy().convert("RGBA")
        bbox = badge_logo.getbbox()
        if bbox:
            badge_logo = badge_logo.crop(bbox)
        badge_logo.thumbnail((badge_x2 - badge_x1 - 16, badge_y2 - badge_y1 - 16))
        px = badge_x1 + ((badge_x2 - badge_x1) - badge_logo.width) // 2
        py = badge_y1 + ((badge_y2 - badge_y1) - badge_logo.height) // 2
        img.paste(badge_logo, (px, py), badge_logo)
        text_x = badge_x2 + 26

    f_company = _load_font(34, bold=True)
    f_sub = _load_font(22, bold=False)
    f_title = _load_font(40, bold=True)
    f_body = _load_font(26, bold=False)
    f_metric = _load_font(54, bold=True)
    f_label = _load_font(20, bold=True)

    company_name = (company.name or "ENTERPRISE PILOT").upper()
    draw.text((text_x, 78), company_name, fill=accent, font=f_company)
    draw.text((text_x, 128), "EXECUTIVE PERFORMANCE SCORECARD", fill=muted, font=f_sub)

    draw.rectangle([48, 248, W - 48, 450], fill=card_bg)
    emp_name = getattr(whitelist_entry, "full_name", None) or getattr(user, "name", None) or "Team Member"
    dept = getattr(whitelist_entry, "department", None) or "General"
    role = getattr(whitelist_entry, "role_title", None) or "Specialist"
    draw.text((80, 276), emp_name, fill=white, font=f_title)
    draw.text((80, 336), f"{dept}  |  {role}", fill=accent, font=f_body)

    stage = getattr(user, "current_stage", "Awakening") or "Awakening"
    draw.text((80, 392), f"ACTIVE STAGE: {stage.upper()}", fill=muted, font=f_label)

    mom = round(float(getattr(user, "momentum_score", 50.0) or 50.0), 1)
    conf = round(float(getattr(user, "confidence_index", 50.0) or 50.0), 1)

    draw.rectangle([48, 478, 524, 680], fill=card_bg)
    draw.text((80, 505), "MOMENTUM SCORE", fill=muted, font=f_label)
    draw.text((80, 548), f"{mom} / 100", fill=white, font=f_metric)

    draw.rectangle([556, 478, W - 48, 680], fill=card_bg)
    draw.text((588, 505), "CONFIDENCE INDEX", fill=muted, font=f_label)
    draw.text((588, 548), f"{conf} / 100", fill=accent, font=f_metric)

    draw.rectangle([48, 708, W - 48, 960], fill=card_bg)
    draw.text((80, 736), "LOCKED 30-DAY EXECUTION KPI", fill=accent, font=f_label)
    kpi = getattr(user, "active_kpi", None) or "No 30-day KPI locked yet."
    words = kpi.split()
    lines, cur = [], ""
    for w in words:
        if len(cur + " " + w) <= 52:
            cur = (cur + " " + w).strip()
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    for idx, line in enumerate(lines[:4]):
        draw.text((80, 782 + idx * 38), line, fill=white, font=f_body)

    draw.text((80, 995), f"Powered by Vault 9 Enterprise  •  Code: {company.invite_code}", fill=muted, font=f_label)

    filename = f"worker_{uuid.uuid4().hex}.png"
    out_path = os.path.join(CARD_DIR, filename)
    img.save(out_path, "PNG")
    return filename


def render_hr_telemetry_card(company, active_count: int, max_seats: int, avg_mom: float, avg_conf: float, stage_counts: dict, open_escalations: int) -> str:
    W, H = 1080, 1080
    accent = _hex_to_rgb(getattr(company, "brand_color", "#C8963E"))
    bg = (14, 17, 23)
    card_bg = (24, 29, 39)
    white = (245, 247, 250)
    muted = (156, 163, 175)

    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)

    draw.rectangle([48, 44, W - 48, 220], fill=card_bg, outline=accent, width=3)
    logo = _fetch_logo(getattr(company, "logo_url", None))
    text_x = 80
    if logo:
        badge_x1, badge_y1, badge_x2, badge_y2 = 64, 52, 248, 236
        _paste_shadow(img, [badge_x1, badge_y1, badge_x2, badge_y2], radius=20, offset=(0, 8), blur_radius=10, alpha=110)
        draw.rounded_rectangle(
            [badge_x1, badge_y1, badge_x2, badge_y2],
            radius=20,
            fill=(255, 255, 255),
            outline=accent,
            width=2,
        )
        badge_logo = logo.copy().convert("RGBA")
        bbox = badge_logo.getbbox()
        if bbox:
            badge_logo = badge_logo.crop(bbox)
        badge_logo.thumbnail((badge_x2 - badge_x1 - 16, badge_y2 - badge_y1 - 16))
        px = badge_x1 + ((badge_x2 - badge_x1) - badge_logo.width) // 2
        py = badge_y1 + ((badge_y2 - badge_y1) - badge_logo.height) // 2
        img.paste(badge_logo, (px, py), badge_logo)
        text_x = badge_x2 + 26

    f_company = _load_font(34, bold=True)
    f_sub = _load_font(22, bold=False)
    f_metric = _load_font(52, bold=True)
    f_label = _load_font(20, bold=True)
    f_body = _load_font(28, bold=True)

    draw.text((text_x, 78), (company.name or "ENTERPRISE").upper(), fill=accent, font=f_company)
    draw.text((text_x, 128), "HR EXECUTIVE COMMAND TELEMETRY", fill=muted, font=f_sub)

    draw.rectangle([48, 250, 524, 460], fill=card_bg)
    draw.text((80, 280), "ACTIVE PILOT SEATS", fill=muted, font=f_label)
    draw.text((80, 330), f"{active_count} / {max_seats}", fill=white, font=f_metric)

    draw.rectangle([556, 250, W - 48, 460], fill=card_bg)
    draw.text((588, 280), "OPEN WORKER BLOCKERS", fill=muted, font=f_label)
    draw.text((588, 330), str(open_escalations), fill=accent if open_escalations else white, font=f_metric)

    draw.rectangle([48, 490, 524, 700], fill=card_bg)
    draw.text((80, 520), "AVG TEAM MOMENTUM", fill=muted, font=f_label)
    draw.text((80, 570), f"{avg_mom:.1f} / 100", fill=white, font=f_metric)

    draw.rectangle([556, 490, W - 48, 700], fill=card_bg)
    draw.text((588, 520), "AVG TEAM CONFIDENCE", fill=muted, font=f_label)
    draw.text((588, 570), f"{avg_conf:.1f} / 100", fill=accent, font=f_metric)

    draw.rectangle([48, 730, W - 48, 950], fill=card_bg)
    draw.text((80, 760), "WORKFORCE STAGE DISTRIBUTION", fill=accent, font=f_label)
    aw = stage_counts.get("Awakening", 0)
    rg = stage_counts.get("Regeneration", 0)
    ms = stage_counts.get("Mastery", 0)
    draw.text((80, 825), f"Awakening: {aw}    |    Regeneration: {rg}    |    Mastery: {ms}", fill=white, font=f_body)

    draw.text((80, 995), f"Vault 9 Enterprise Telemetry  •  Tenant: {company.invite_code}", fill=muted, font=f_label)

    filename = f"hr_{uuid.uuid4().hex}.png"
    out_path = os.path.join(CARD_DIR, filename)
    img.save(out_path, "PNG")
    return filename
