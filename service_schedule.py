"""
Model-wise TVS Service Schedule (2026 Final), Paid Service intervals
(Moped = 90 days, all other models = 120 days), EV Periodic Schedule
(1st = 6 months / 4,000 km, subsequent = 120 days / 4,000 km),
Smart KM Velocity calculation, Palanichettipatti 8 km branch classifier,
and 1st Free Service SMS/WhatsApp message builder.
"""

from datetime import date, datetime, timedelta
import json as _json
import re
import time as _time

_SCHEDULE_MASTER_CACHE = {}
_FRAME_OVERRIDE_CACHE = {}
_CACHE_TTL_SECONDS = 30.0


def invalidate_schedule_caches():
    """Clear in-memory schedule master and per-frame override caches."""
    _SCHEDULE_MASTER_CACHE.clear()
    _FRAME_OVERRIDE_CACHE.clear()

# Palanichettipatti (625534 / Palanichettipatti-side <= 6 km South-West villages)
# Note: Rathinam Nagar / Theni-side localities (Annanji, Bommayagoundanpatti, Aranmanaipudur,
# Bangalamedu, Unjampatti, Allinagaram) are excluded so they route strictly to Rathinam Nagar.
PALANICHETTIPATTI_PINCODES = ("625534", "625532")
PALANICHETTIPATTI_LOCALITIES = (
    "PALANICHETTIPATTI",
    "PALANI CHETTIPATTI",
    "P.C.PATTI",
    "PCPATTI",
    "PC PATTI",
    "VEERAPANDI",
    "KODUVILARPATTI",
    "UPPARPATTI",
    "BOOTHIPURAM",
    "BUTHIPURAM",
    "KUNNUR",
    "GOVINDANAGARAM",
    "KODANGIPATTI",
    "THAPPUGUNDU",
    "POOSANAMPATTI",
    "VAZHAIYATHUPATTI",
    "ADHIPATTI",
)

# Model schedule definitions based on TVS_All_Models_Service_Schedule_2026-v3.docx
# Each free_step is (days_from_sale, cutoff_km, service_label)
MODEL_SCHEDULES = {
    "TVS XL100": {
        "category": "moped",
        "is_ev": False,
        "paid_days": 90,
        "paid_km": 3000,
        "free_steps": [
            (30, 750, "First Free Service"),
            (90, 3000, "Second Free Service"),
            (180, 6000, "Third Free Service"),
        ],
    },
    "TVS Zest 110": {
        "category": "scooter",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 6000,
        "free_steps": [
            (60, 750, "First Free Service"),
            (180, 6000, "Second Free Service"),
            (365, 12000, "Third Free Service"),
        ],
    },
    "TVS Jupiter 110": {
        "category": "scooter",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 6000,
        "free_steps": [
            (60, 750, "First Free Service"),
            (180, 6000, "Second Free Service"),
            (365, 12000, "Third Free Service"),
        ],
    },
    "TVS Jupiter 125": {
        "category": "scooter",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 6000,
        "free_steps": [
            (60, 750, "First Free Service"),
            (180, 6000, "Second Free Service"),
            (365, 12000, "Third Free Service"),
        ],
    },
    "TVS Ntorq 125": {
        "category": "scooter",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 6000,
        "free_steps": [
            (60, 750, "First Free Service"),
            (180, 6000, "Second Free Service"),
            (365, 12000, "Third Free Service"),
        ],
    },
    "TVS Ntorq 150": {
        "category": "scooter",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 6000,
        "free_steps": [
            (60, 750, "First Free Service"),
            (180, 6000, "Second Free Service"),
            (365, 12000, "Third Free Service"),
        ],
    },
    "TVS Sport": {
        "category": "motorcycle",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 3000,
        "free_steps": [
            (30, 750, "First Free Service"),
            (90, 3000, "Second Free Service"),
            (180, 6000, "Third Free Service"),
            (270, 9000, "Fourth Free Service"),
            (365, 12000, "Fifth Free Service"),
        ],
    },
    "TVS Star City+": {
        "category": "motorcycle",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 3000,
        "free_steps": [
            (30, 750, "First Free Service"),
            (90, 3000, "Second Free Service"),
            (180, 6000, "Third Free Service"),
            (270, 9000, "Fourth Free Service"),
            (365, 12000, "Fifth Free Service"),
        ],
    },
    "TVS Radeon": {
        "category": "motorcycle",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 6000,
        "free_steps": [
            (30, 750, "First Free Service"),
            (180, 6000, "Second Free Service"),
            (365, 12000, "Third Free Service"),
        ],
    },
    "TVS Apache": {
        "category": "motorcycle",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 6000,
        "free_steps": [
            (30, 750, "First Free Service"),
            (180, 6000, "Second Free Service"),
            (365, 12000, "Third Free Service"),
        ],
    },
    "TVS Raider": {
        "category": "motorcycle",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 6000,
        "free_steps": [
            (30, 750, "First Free Service"),
            (180, 6000, "Second Free Service"),
            (365, 12000, "Third Free Service"),
        ],
    },
    "TVS Ronin": {
        "category": "motorcycle",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 6000,
        "free_steps": [
            (30, 750, "First Free Service"),
            (180, 6000, "Second Free Service"),
            (365, 12000, "Third Free Service"),
        ],
    },
    "TVS Motorcycle": {
        "category": "motorcycle",
        "is_ev": False,
        "paid_days": 120,
        "paid_km": 6000,
        "free_steps": [
            (30, 750, "First Free Service"),
            (180, 6000, "Second Free Service"),
            (365, 12000, "Third Free Service"),
        ],
    },
    "TVS iQube": {
        "category": "ev",
        "is_ev": True,
        "paid_days": 180,
        "paid_km": 4000,
        "free_steps": [],
    },
    "TVS Orbiter": {
        "category": "ev",
        "is_ev": True,
        "paid_days": 180,
        "paid_km": 4000,
        "free_steps": [],
    },
}


def normalize_model_family(raw_model):
    """Map raw DMS Model / Model Color string to canonical TVS schedule family."""
    txt = re.sub(r"\s+", " ", str(raw_model or "").strip().upper())
    compact = txt.replace(" ", "")
    if "XL100" in compact or "XL-100" in txt or "XL 100" in txt or "HEAVYDUTY" in compact or "SUPER XL" in txt:
        return "TVS XL100"
    if "ZEST" in txt:
        return "TVS Zest 110"
    if "JUPITER" in txt:
        return "TVS Jupiter 125" if "125" in txt else "TVS Jupiter 110"
    if "NTORQ" in txt:
        return "TVS Ntorq 150" if "150" in txt else "TVS Ntorq 125"
    if "SPORT" in txt:
        return "TVS Sport"
    if "STAR" in txt and ("CITY" in txt or "CYTY" in txt):
        return "TVS Star City+"
    if "RADEON" in txt:
        return "TVS Radeon"
    if "APACHE" in compact:
        return "TVS Apache"
    if "RAIDER" in txt:
        return "TVS Raider"
    if "RONIN" in txt:
        return "TVS Ronin"
    if "IQUBE" in compact:
        return "TVS iQube"
    if "ORBITER" in txt:
        return "TVS Orbiter"
    return "TVS Motorcycle"


def get_model_schedule(raw_model):
    """Look up model schedule from DB service_schedule_master (cached), falling back to built-in MODEL_SCHEDULES."""
    txt_up = re.sub(r"\s+", " ", str(raw_model or "").strip().upper())
    compact = txt_up.replace(" ", "")
    try:
        from db import db_session, get_active_dealer_code, is_yamaha_dealer
        dc = get_active_dealer_code()
        now_ts = _time.monotonic()
        entry = _SCHEDULE_MASTER_CACHE.get(dc) or {"ts": 0.0, "rows": None}
        cached_rows = entry.get("rows")
        if cached_rows is None or (now_ts - entry.get("ts", 0.0)) > _CACHE_TTL_SECONDS:
            with db_session() as conn:
                db_rows = conn.execute(
                    "SELECT model_keyword, model_family, category, is_ev, paid_days, paid_km, free_steps_json FROM service_schedule_master WHERE is_active = 1 ORDER BY LENGTH(model_keyword) DESC, id ASC"
                ).fetchall()
            parsed_rows = []
            default_row = None
            for r in db_rows:
                kw = str(r["model_keyword"] or "").strip().upper()
                if not kw:
                    continue
                steps = _json.loads(r["free_steps_json"] or "[]")
                sdict = {
                    "category": str(r["category"] or "motorcycle"),
                    "is_ev": bool(r["is_ev"]),
                    "paid_days": int(r["paid_days"] or 120),
                    "paid_km": int(r["paid_km"] or 6000),
                    "free_steps": [(int(s[0]), int(s[1]), str(s[2])) for s in steps],
                }
                if kw in ("MOTORCYCLE_DEFAULT", "YAMAHA_DEFAULT"):
                    default_row = (str(r["model_family"]), sdict)
                    continue
                parsed_rows.append((kw, kw.replace(" ", ""), str(r["model_family"]), sdict))
            _SCHEDULE_MASTER_CACHE[dc] = {"rows": parsed_rows, "default": default_row, "ts": now_ts}
            cached_rows = parsed_rows
        else:
            default_row = entry.get("default")
        for kw, kw_compact, fam, sched_dict in cached_rows:
            if kw in txt_up or kw_compact in compact:
                return fam, sched_dict
        if is_yamaha_dealer(dc) and default_row:
            return default_row
    except Exception:
        pass
    family = normalize_model_family(raw_model)
    return family, MODEL_SCHEDULES[family]


def classify_branch_by_address(address):
    """
    Assign 'Palanichettipatti' for Palanichettipatti (625531) and its ~8 km
    surrounding villages/pincodes; assign 'Rathinam Nagar' to all others.
    """
    addr = str(address or "").strip().upper()
    if not addr:
        return "Rathinam Nagar"
    for pin in PALANICHETTIPATTI_PINCODES:
        if pin in addr:
            return "Palanichettipatti"
    for loc in PALANICHETTIPATTI_LOCALITIES:
        if loc in addr:
            return "Palanichettipatti"
    return "Rathinam Nagar"


def _parse_date(val):
    if not val:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except Exception:
            pass
    return None


def _parse_int(val):
    try:
        s = re.sub(r"[^\d.]", "", str(val or ""))
        return int(float(s)) if s else 0
    except Exception:
        return 0


def _free_ordinal(service_type):
    low = str(service_type or "").strip().lower()
    if not low or "free" not in low:
        if "first periodic" in low or "1st periodic" in low:
            return 1
        return 0
    if "first" in low or "1st" in low or "1 " in low:
        return 1
    if "second" in low or "2nd" in low or "2 " in low:
        return 2
    if "third" in low or "3rd" in low or "3 " in low:
        return 3
    if "fourth" in low or "4th" in low or "4 " in low:
        return 4
    if "fifth" in low or "5th" in low or "5 " in low:
        return 5
    return 0


def estimate_km_velocity(sv_history, sale_dt):
    """
    Calculate daily km velocity (km/day) from non-PDI service history.
    Returns (km_per_day_or_None, latest_km, latest_jc_date).
    """
    valid_pts = []
    for item in sv_history:
        jc_dt = _parse_date(item.get("jc_date"))
        km_v = _parse_int(item.get("km"))
        if jc_dt and km_v > 0:
            valid_pts.append((jc_dt, km_v))
    if not valid_pts:
        return None, 0, None
    valid_pts.sort(key=lambda x: x[0])
    latest_jc, latest_km = valid_pts[-1]

    if len(valid_pts) >= 2:
        for i in range(len(valid_pts) - 2, -1, -1):
            prev_jc, prev_km = valid_pts[i]
            days_diff = (latest_jc - prev_jc).days
            km_diff = latest_km - prev_km
            if days_diff >= 7 and km_diff > 0:
                rate = km_diff / float(days_diff)
                if 0 < rate <= 300:
                    return rate, latest_km, latest_jc

    if sale_dt:
        days_since_sale = (latest_jc - sale_dt).days
        if days_since_sale >= 7:
            rate = latest_km / float(days_since_sale)
            if 0 < rate <= 300:
                return rate, latest_km, latest_jc

    return None, latest_km, latest_jc


def get_frame_free_override(frame_no):
    """Look up per-frame S408 4th/5th Free Service override if present (cached)."""
    fno = re.sub(r"[^A-Z0-9]", "", str(frame_no or "").strip().upper())
    if not fno:
        return None
    try:
        from db import db_session, get_active_dealer_code
        dc = get_active_dealer_code()
        now_ts = _time.monotonic()
        ent = _FRAME_OVERRIDE_CACHE.get(dc) or {"ts": 0.0, "map": None}
        cached_map = ent.get("map")
        if cached_map is None or (now_ts - ent.get("ts", 0.0)) > _CACHE_TTL_SECONDS:
            with db_session() as conn:
                rows = conn.execute("SELECT * FROM vehicle_free_service_overrides").fetchall()
            cached_map = {str(r["frame_no"] or "").strip().upper(): dict(r) for r in rows if r["frame_no"]}
            _FRAME_OVERRIDE_CACHE[dc] = {"map": cached_map, "ts": now_ts}
        return cached_map.get(fno)
    except Exception:
        return None


def compute_vehicle_service_plan(raw_model, sale_date_val, sv_history, today_dt=None, dms_paid_locked=False, frame_no=""):
    """
    Compute the exact next service_type, service_due_date, and cutoff_km
    using TVS 2026 model schedule, Free Service window expiry, Paid Service
    rules (Moped = 90d, Others = 120d; EV Paid Only), KM velocity,
    DMS Paid Service Lock (once Paid Service in DMS, never revert to Free),
    and per-frame S408 4th/5th Free Service overrides.

    `sv_history` must contain ONLY non-PDI service records, each with keys:
    `jc_date`, `service_type`, `km`.
    """
    today_dt = today_dt or date.today()
    sale_dt = _parse_date(sale_date_val)
    family, sched = get_model_schedule(raw_model)
    free_steps = list(sched["free_steps"])
    paid_days = sched["paid_days"]
    paid_km = sched["paid_km"]
    is_ev = sched["is_ev"]

    frame_ov = get_frame_free_override(frame_no) if (frame_no and not is_ev) else None
    if frame_ov and int(frame_ov.get("max_free_ord") or 0) >= 4 and len(free_steps) < int(frame_ov.get("max_free_ord") or 0):
        max_ord = int(frame_ov.get("max_free_ord") or 0)
        if len(free_steps) == 3:
            free_steps = [
                free_steps[0],
                (90, 3000, "Second Free Service"),
                (180, 6000, "Third Free Service"),
                (270, 9000, "Fourth Free Service"),
            ]
        elif len(free_steps) == 4:
            pass
        if max_ord >= 5 and len(free_steps) == 4:
            free_steps.append((365, 12000, "Fifth Free Service"))

    sorted_hist = sorted(
        [h for h in (sv_history or []) if _parse_date(h.get("jc_date"))],
        key=lambda x: _parse_date(x.get("jc_date")),
    )
    def _is_non_periodic(st_val):
        tl = str(st_val or "").strip().lower()
        return bool(
            any(tok in tl for tok in ("rework", "re-work", "re work", "running repair", "running rep", "psf", "accident", "pdi"))
            or re.search(r"\br[\s/.\-]*repair\b", tl)
        )

    periodic_hist = [h for h in sorted_hist if not _is_non_periodic(h.get("service_type"))]
    # Paid/Free service date is the true anchor; Rework/Running Repair must NEVER reset the Paid Service clock
    anchor_hist = periodic_hist if periodic_hist else sorted_hist
    last_jc_dt = _parse_date(anchor_hist[-1]["jc_date"]) if anchor_hist else None
    done_free_ord = 0
    has_paid_done = bool(dms_paid_locked)
    for h in sorted_hist:
        ord_v = _free_ordinal(h.get("service_type"))
        if ord_v > done_free_ord:
            done_free_ord = ord_v
        if "paid" in str(h.get("service_type") or "").lower():
            has_paid_done = True

    km_rate, latest_km, km_jc_dt = estimate_km_velocity(sorted_hist, sale_dt)

    def _apply_km_velocity(base_due_dt, target_km):
        if not km_rate or not km_jc_dt or target_km <= latest_km:
            return base_due_dt
        rem_km = target_km - latest_km
        est_days = max(1, int(round(rem_km / km_rate)))
        if est_days > 3650:
            return base_due_dt
        km_due = km_jc_dt + timedelta(days=est_days)
        return min(base_due_dt, km_due)

    # EV Schedule (iQube / Orbiter): 1st Periodic = 180 days (6 months) from sale_dt; subsequent = paid_days (120 days)
    if is_ev:
        if last_jc_dt:
            anchor = last_jc_dt
            ev_days = paid_days
        else:
            anchor = sale_dt or today_dt
            ev_days = 180
        base_due = anchor + timedelta(days=ev_days)
        target_km = (latest_km + paid_km) if latest_km > 0 else paid_km
        due_dt = _apply_km_velocity(base_due, target_km)
        return {
            "model_family": family,
            "service_type": "Paid Service",
            "service_due_date": due_dt.isoformat(),
            "cutoff_km": target_km,
            "is_ev": True,
        }

    # Petrol Models: check Free Service windows first
    if not has_paid_done and done_free_ord < len(free_steps) and sale_dt:
        days_since_sale = (today_dt - sale_dt).days
        chosen_step = None
        for idx in range(done_free_ord, len(free_steps)):
            step_days, step_km, step_label = free_steps[idx]
            if days_since_sale <= step_days:
                chosen_step = (step_days, step_km, step_label)
                break
        if chosen_step:
            step_days, step_km, step_label = chosen_step
            base_due = sale_dt + timedelta(days=step_days)
            if last_jc_dt:
                base_due = min(base_due, last_jc_dt + timedelta(days=paid_days))
            due_dt = _apply_km_velocity(base_due, step_km)
            return {
                "model_family": family,
                "service_type": step_label,
                "service_due_date": due_dt.isoformat(),
                "cutoff_km": step_km,
                "is_ev": False,
            }
        # All Free Service windows expired -> Paid Service
        anchor = last_jc_dt or (sale_dt + timedelta(days=free_steps[-1][0]))
        base_due = anchor + timedelta(days=paid_days)
        target_km = (latest_km + paid_km) if latest_km > 0 else paid_km
        due_dt = _apply_km_velocity(base_due, target_km)
        return {
            "model_family": family,
            "service_type": "Paid Service",
            "service_due_date": due_dt.isoformat(),
            "cutoff_km": target_km,
            "is_ev": False,
        }

    # Already on Paid Service cycle (or no sale_date available)
    anchor = last_jc_dt or sale_dt or today_dt
    base_due = anchor + timedelta(days=paid_days)
    target_km = (latest_km + paid_km) if latest_km > 0 else paid_km
    due_dt = _apply_km_velocity(base_due, target_km)
    return {
        "model_family": family,
        "service_type": "Paid Service",
        "service_due_date": due_dt.isoformat(),
        "cutoff_km": target_km,
        "is_ev": False,
    }


def calculate_low_km_reschedule_date(current_km, last_km, last_dt_str, sale_dt_str, raw_model, target_km=0, today_dt=None, current_due_date_str=""):
    """
    Calculate actual km/day and a rescheduled service follow-up date when a customer
    reports a lower current odometer reading than expected.
    Never exceeds the model's calendar due date (whichever comes first: KM or Days).
    """
    today_dt = today_dt or date.today()
    cur_km = _parse_int(current_km)
    if cur_km <= 0:
        return {"status": "error", "message": "Please enter a valid Current Odometer KM (> 0)."}
    _, sched = get_model_schedule(raw_model)
    paid_days = int(sched.get("paid_days") or 120)
    paid_km = int(sched.get("paid_km") or 6000)

    last_dt = _parse_date(last_dt_str)
    sale_dt = _parse_date(sale_dt_str)
    anchor_dt = last_dt or sale_dt or (today_dt - timedelta(days=30))
    anchor_km = _parse_int(last_km) if last_dt else 0
    if cur_km < anchor_km:
        anchor_km = 0

    days_elapsed = max(1, (today_dt - anchor_dt).days)
    ran_km = max(0, cur_km - anchor_km)
    km_per_day = round(ran_km / float(days_elapsed), 2) if ran_km > 0 else round(paid_km / float(paid_days), 2)
    eff_rate = max(1.0, min(300.0, km_per_day))

    tgt_km = _parse_int(target_km)
    if tgt_km <= 0:
        tgt_km = (anchor_km + paid_km) if anchor_km > 0 else paid_km

    calendar_due_dt = anchor_dt + timedelta(days=paid_days)
    existing_due_dt = _parse_date(current_due_date_str)
    if existing_due_dt and existing_due_dt < calendar_due_dt:
        calendar_due_dt = existing_due_dt
    max_allowed_dt = max(today_dt, calendar_due_dt)

    if cur_km >= tgt_km:
        rem_km = 0
        est_days = 0
        new_due_dt = today_dt
    else:
        rem_km = tgt_km - cur_km
        est_days = max(1, int(round(rem_km / eff_rate)))
        km_due_dt = today_dt + timedelta(days=est_days)
        new_due_dt = min(km_due_dt, max_allowed_dt)
        est_days = max(0, (new_due_dt - today_dt).days)

    return {
        "status": "success",
        "current_km": cur_km,
        "anchor_km": anchor_km,
        "ran_km": ran_km,
        "days_elapsed": days_elapsed,
        "km_per_day": km_per_day,
        "target_km": tgt_km,
        "remaining_km": rem_km,
        "est_days": est_days,
        "calendar_due_date": max_allowed_dt.isoformat(),
        "new_due_date": new_due_dt.isoformat(),
    }


def render_template_placeholders(tpl_body, ctx):
    """Safely replace all {variable} placeholders in a custom or built-in template."""
    out = str(tpl_body or "")
    for k, v in (ctx or {}).items():
        out = out.replace("{" + str(k) + "}", str(v if v is not None else ""))
    return out


def get_active_message_template(trigger_stage, target_role="Customer"):
    """Fetch active custom/built-in template from DB message_templates."""
    try:
        from db import db_session
        with db_session() as conn:
            row = conn.execute(
                """
                SELECT body FROM message_templates
                WHERE is_active = 1 AND trigger_stage = ?
                  AND (? = '' OR LOWER(target_role) = LOWER(?))
                ORDER BY is_builtin ASC, id DESC LIMIT 1
                """,
                (trigger_stage, target_role, target_role),
            ).fetchone()
            if row and row["body"]:
                return str(row["body"])
    except Exception:
        pass
    return None


def build_first_service_message(customer_name, model, due_date, cutoff_km, appointment_link, cce_name, cce_mobile="", reg_no="", branch=""):
    """Build 1st Free Service SMS/WhatsApp message using Super Admin's active template (or built-in default)."""
    c_name = str(customer_name or "வாடிக்கையாளர்").strip()
    m_name = str(model or "TVS").strip()
    d_str = str(due_date or "").strip()
    if len(d_str) == 10 and d_str[4] == "-":
        try:
            d_str = datetime.strptime(d_str, "%Y-%m-%d").strftime("%d-%m-%Y")
        except Exception:
            pass
    km_val = cutoff_km or 750
    link_val = str(appointment_link or "").strip()
    cce_val = str(cce_name or "சர்வீஸ் குழு").strip()
    cce_mob_val = str(cce_mobile or "").strip()
    _, sched = get_model_schedule(m_name)

    stage_key = "1st_free_ev" if sched["is_ev"] else "1st_free_petrol"
    db_tpl = get_active_message_template(stage_key, "Customer")
    if db_tpl:
        return render_template_placeholders(db_tpl, {
            "customer_name": c_name,
            "model": m_name,
            "due_date": d_str,
            "cutoff_km": km_val,
            "appointment_link": link_val,
            "cce_name": cce_val,
            "cce_mobile": cce_mob_val,
            "reg_no": reg_no or "",
            "vehicle_no": reg_no or "",
            "branch": branch or "",
            "appointment_date": "",
            "appointment_time": "",
        })

    if sched["is_ev"]:
        oil_para = (
            f"தங்களது {m_name} வாகனத்தின் பேட்டரி மற்றும் எலெக்ட்ரிக் பாகங்கள் நீண்ட காலம் சிறப்பாகவும், "
            f"நல்ல ரேஞ்சுடனும் இயங்க முதல் சர்வீஸ் மிகவும் முக்கியம்."
        )
    else:
        oil_para = (
            f"தங்களது {m_name} வாகனத்தின் இன்ஜின் நீண்ட காலம் சிறப்பாகவும், நல்ல மைலேஜுடனும் இயங்க "
            f"முதல் சர்வீஸ் மிகவும் முக்கியம். இதில் இன்ஜின் ஆயில் மாற்றுவதால் வாகனத்தின் பெர்ஃபார்மன்ஸ் சிறப்பாக இருக்கும்."
        )

    cce_sig = f"{cce_val} ({cce_mob_val})" if cce_mob_val else cce_val

    from db import get_dealer_branding
    _comp_ta = get_dealer_branding().get("company_name_tamil") or "முருகேசன் மோட்டார் எல்எல்பி"
    return (
        f"வணக்கம் {c_name} அவர்களே,\n\n"
        f"{_comp_ta} சார்பாகத் தாங்கள் எங்களிடம் {m_name} வாகனம் வாங்கியதற்கு மனமார்ந்த நன்றி!\n\n"
        f"{oil_para}\n\n"
        f"• சர்வீஸ் பார்க்க வேண்டிய கடைசி தேதி: {d_str}\n"
        f"• கிலோமீட்டர் வரம்பு: {km_val} km-க்குள்\n\n"
        f"கிலோமீட்டர் அல்லது மாதம் — இவற்றில் எது முதலில் வருகிறதோ அதற்குள் சர்வீஸுக்கு வர வேண்டும். "
        f"குறிப்பிட்ட கிலோமீட்டர் அல்லது மாதம் கடந்துவிட்டால், முதல் இலவச சர்வீஸை (Free Service) என்ட்ரி செய்ய இயலாது என்பதைத் தாழ்மையுடன் தெரிவித்துக் கொள்கிறோம்.\n\n"
        f"சர்வீஸுக்கு வருவதற்கு முன்பே கீழ்க்கண்ட லிங்க் மூலமாகவோ அல்லது எங்களது மொபைல் நம்பருக்குத் தொடர்பு கொண்டோ "
        f"அப்பாயின்மென்ட் புக்கிங் செய்து கொண்டு வாகனத்தைக் கொண்டு வரவும்:\n"
        f"{link_val}\n\n"
        f"நன்றி!\n"
        f"{cce_sig}\n"
        f"{_comp_ta} — TVS அங்கீகரிக்கப்பட்ட சர்வீஸ் மையம்"
    )
