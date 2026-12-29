"""
Call Register Verification & Audit Blueprint
==========================================
Uploads daily/multi-day Balasanka Tracker Excel files, reads ONLY the
'Call register' sheet, matches each portal CCE by:
  1. Name match (exact case-insensitive or unique first-name match), else
  2. Mobile number match (last 10 digits of mobile/official_mobile/personal_mobile)
against the 'Agent' column — strictly respecting the active dealer's cces master.

Cross-checks followup_activity_logs date-by-date (1 day, 10 days, or any range)
for ONLY the dates present in the Call register sheet.
If a CCE has NO Call register rows on a date, entries are marked
'Data Not Available' (NOT falsely flagged as 'No Call / Fake').
"""

import io
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, date

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from flask import Blueprint, jsonify, render_template, request, send_file, session

from db import (
    clean_mobile_str,
    db_session,
    get_active_dealer_code,
    init_db,
    normalize_date_iso,
)

call_register_audit_bp = Blueprint("call_register_audit", __name__)

# Real CCE call-based activity types to verify
_AUDITABLE_ACTION_TYPES = frozenset({
    "followup_round_1",
    "followup_round_2",
    "followup_round_3",
    "followup_save",
    "callback_update",
    "reschedule",
    "low_km_reschedule",
    "appointment_not_contactable",
    "appointment_dropped",
    "inbound_appointment_book",
    "new_inbound_enquiry",
})

_UNREACHABLE_KEYWORDS = (
    "ringing not response",
    "ringing no response",
    "not reachable",
    "switch off",
    "switched off",
    "cut the call",
    "incoming call cut",
    "not contactable",
    "busy",
    "no response",
    "not answered",
    "wrong number",
    "wrong no",
)

_SPOKEN_KEYWORDS = (
    "contacted",
    "appointment fixed",
    "call back",
    "callback",
    "out of station",
    "local service",
    "other dealer",
    "vehicle sold",
    "shifting to",
    "dropped / cancelled",
    "dropped/cancelled",
    "spoken",
)

SHORT_CALL_MAX_MIN = 0.167  # ~10 seconds


def _digits10(val):
    d = re.sub(r"\D", "", str(val or ""))
    if len(d) >= 10:
        return d[-10:]
    return ""


def _norm_text(val):
    return re.sub(r"\s+", " ", str(val or "").strip()).lower()


def _parse_dt_and_date(val):
    if val is None:
        return "", ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d %H:%M:%S"), val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d 00:00:00"), val.strftime("%Y-%m-%d")
    s = str(val).strip()
    if not s:
        return "", ""
    d_iso = normalize_date_iso(s) or ""
    if not d_iso:
        m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
        if m:
            d_iso = m.group(1)
    return s, d_iso


def _parse_duration_min(val):
    if val is None or val == "":
        return 0.0
    try:
        return max(0.0, float(val))
    except Exception:
        s = str(val).strip()
        m = re.match(r"^(\d+):(\d{1,2})(?::(\d{1,2}))?$", s)
        if m:
            a, b, c = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
            if c or m.group(3) is not None:
                return round(a * 60 + b + c / 60.0, 3)
            return round(a + b / 60.0, 3)
        return 0.0


def _classify_entry_expectation(followup_status, contacted_status, to_stage, action_type):
    """Return 'unreachable', 'spoken', or 'either' for a portal activity log entry."""
    fs = _norm_text(followup_status)
    cs = _norm_text(contacted_status)
    ts = _norm_text(to_stage)
    at = _norm_text(action_type)

    if at == "appointment_not_contactable":
        return "unreachable"
    # Explicit unreachable statuses take precedence (even if contacted_status says Call Back)
    if any(k in fs for k in _UNREACHABLE_KEYWORDS):
        # Exception: customer called back & appointment was actually fixed
        if "appointment fixed" in cs:
            return "spoken"
        return "unreachable"
    if any(k in fs for k in _SPOKEN_KEYWORDS) or any(k in cs for k in _SPOKEN_KEYWORDS):
        return "spoken"
    if "appointment fixed" in ts or "blacklisted" in ts:
        return "spoken"
    return "either"


def _parse_call_register_excel(file_bytes, filename=""):
    """Read ONLY the 'Call register' sheet from an uploaded .xlsx/.xls workbook."""
    low_name = str(filename or "").lower()
    rows_raw = []
    sheet_used = ""

    if low_name.endswith(".xls") and not low_name.endswith(".xlsx"):
        import xlrd
        wb = xlrd.open_workbook(file_contents=file_bytes)
        target_name = None
        for sn in wb.sheet_names():
            if _norm_text(sn) == "call register":
                target_name = sn
                break
        if not target_name:
            for sn in wb.sheet_names():
                if "call register" in _norm_text(sn):
                    target_name = sn
                    break
        if not target_name:
            raise ValueError("ஃபைலில் 'Call register' என்ற Sheet இல்லை. தயவுசெய்து Balasanka Tracker Call List ஃபைலை அப்லோடு செய்யவும்.")
        sheet_used = target_name
        sh = wb.sheet_by_name(target_name)
        for rx in range(sh.nrows):
            row_vals = []
            for cx in range(sh.ncols):
                cell = sh.cell(rx, cx)
                if cell.ctype == xlrd.XL_CELL_DATE:
                    dt_t = xlrd.xldate_as_tuple(cell.value, wb.datemode)
                    row_vals.append(datetime(*dt_t))
                else:
                    row_vals.append(cell.value)
            rows_raw.append(row_vals)
    else:
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
        try:
            target_name = None
            for sn in wb.sheetnames:
                if _norm_text(sn) == "call register":
                    target_name = sn
                    break
            if not target_name:
                for sn in wb.sheetnames:
                    if "call register" in _norm_text(sn):
                        target_name = sn
                        break
            if not target_name:
                # Fallback ONLY if active sheet directly has Call Register headers
                first_ws = wb[wb.sheetnames[0]]
                preview = list(first_ws.iter_rows(max_row=6, values_only=True))
                has_cr_hdr = any(
                    r and any("customer number" in _norm_text(c) for c in r if c)
                    and any(_norm_text(c) == "agent" for c in r if c)
                    for r in preview
                )
                if has_cr_hdr:
                    target_name = wb.sheetnames[0]
                else:
                    raise ValueError(
                        f"ஃபைலில் 'Call register' Sheet கிடைக்கவில்லை. (இருக்கும் Sheets: {', '.join(wb.sheetnames[:8])})"
                    )
            sheet_used = target_name
            ws = wb[target_name]
            for r in ws.iter_rows(values_only=True):
                rows_raw.append(list(r) if r else [])
        finally:
            wb.close()

    # Locate header row
    hdr_idx = None
    col_map = {}
    for idx in range(min(10, len(rows_raw))):
        row = rows_raw[idx]
        if not row:
            continue
        normed = [_norm_text(c) for c in row]
        if any(x == "agent" or "agent" in x for x in normed) and any("customer" in x or "number" in x or "phone" in x for x in normed):
            hdr_idx = idx
            for ci, h in enumerate(normed):
                if h == "time" or "date" in h or "when" in h:
                    col_map.setdefault("time", ci)
                elif h == "agent" or "agent" in h:
                    col_map.setdefault("agent", ci)
                elif "showroom" in h or "branch" in h or "company" in h:
                    col_map.setdefault("showroom", ci)
                elif "channel" in h:
                    col_map.setdefault("channel", ci)
                elif "customer number" in h or ("customer" in h and "name" not in h) or "phone" in h or "mobile" in h:
                    col_map.setdefault("cust_no", ci)
                elif "contact name" in h:
                    col_map.setdefault("contact_name", ci)
                elif h == "type" or "direction" in h or "outcome" in h:
                    col_map.setdefault("type", ci)
                elif "length" in h or "duration" in h or "min" in h:
                    col_map.setdefault("duration", ci)
            break

    if hdr_idx is None or "agent" not in col_map or "cust_no" not in col_map or "time" not in col_map:
        raise ValueError("'Call register' Sheet-ல் Time / Agent / Customer number தலைப்புகள் (headers) சரியாக இல்லை.")

    def _get(row, key, default=""):
        ci = col_map.get(key)
        if ci is None or ci >= len(row):
            return default
        return row[ci]

    calls = []
    dates_set = set()
    showrooms_counter = Counter()

    for row in rows_raw[hdr_idx + 1:]:
        if not row or not any(c is not None and str(c).strip() != "" for c in row):
            continue
        ts_str, dt_iso = _parse_dt_and_date(_get(row, "time"))
        if not dt_iso:
            continue
        agent_raw = str(_get(row, "agent") or "").strip()
        if not agent_raw:
            continue
        showroom_raw = str(_get(row, "showroom") or "").strip()
        cust_no_raw = str(_get(row, "cust_no") or "").strip()
        cust_p10 = _digits10(cust_no_raw)
        ctype = str(_get(row, "type") or "").strip()
        channel = str(_get(row, "channel") or "Normal").strip()
        dur_min = _parse_duration_min(_get(row, "duration", 0))

        dates_set.add(dt_iso)
        if showroom_raw:
            showrooms_counter[showroom_raw] += 1
        calls.append({
            "time": ts_str,
            "date": dt_iso,
            "agent": agent_raw,
            "agent_low": _norm_text(agent_raw),
            "agent_digits": _digits10(agent_raw),
            "showroom": showroom_raw,
            "channel": channel,
            "cust_no": cust_no_raw,
            "cust_p10": cust_p10,
            "type": ctype,
            "type_low": _norm_text(ctype),
            "duration_min": round(dur_min, 2),
        })

    if not calls:
        raise ValueError("'Call register' Sheet-ல் எந்த கால் டேட்டாவும் இல்லை.")

    return {
        "sheet_used": sheet_used,
        "calls": calls,
        "dates": sorted(dates_set),
        "showrooms": [{"name": k, "count": v} for k, v in showrooms_counter.most_common()],
    }


def _build_cce_agent_matcher(cce_rows, raw_agents):
    """
    Build strict CCE -> matched Call Register agent key(s) mapping:
      1. FIRST try Name match in 'Agent' column (exact case-insensitive, else unique first-name token).
      2. ONLY if Name is NOT found in 'Agent', try Mobile match (last 10 digits of
         mobile / official_mobile / personal_mobile from the active dealer's cces table).
    """
    raw_agents_low = {_norm_text(a): a for a in raw_agents if str(a or "").strip()}
    raw_agent_digits = defaultdict(list)
    for a in raw_agents:
        d10 = _digits10(a)
        if d10:
            raw_agent_digits[d10].append(a)

    # First-name uniqueness map among CCEs (so "Sangeetha" matches "Sangeetha P" only when unique)
    first_name_counts = Counter()
    for c in cce_rows:
        toks = _norm_text(c["name"]).split()
        if toks and len(toks[0]) >= 3:
            first_name_counts[toks[0]] += 1

    cce_info = {}
    agent_to_cce = {}

    for c in cce_rows:
        cname = str(c["name"] or "").strip()
        if not cname:
            continue
        clow = _norm_text(cname)
        mobs = []
        for col in ("mobile", "official_mobile", "personal_mobile"):
            d = _digits10(c[col] if col in c.keys() else "")
            if d and d not in mobs:
                mobs.append(d)

        matched_agents = []
        match_method = ""

        # 1. Exact full name match
        if clow in raw_agents_low:
            matched_agents.append(raw_agents_low[clow])
            match_method = "name_exact"
        else:
            # 1b. Unique first-name match (e.g. "Sangeetha" -> "Sangeetha P")
            toks = clow.split()
            if toks and len(toks[0]) >= 3 and first_name_counts[toks[0]] == 1:
                fn = toks[0]
                for alow, aorig in raw_agents_low.items():
                    if alow.isdigit() or _digits10(aorig):
                        continue
                    atoks = alow.split()
                    if atoks and atoks[0] == fn:
                        matched_agents.append(aorig)
                        match_method = "name_first"
                        break

        # 2. ONLY if NO Name match found, fall back to CCE mobile number(s)
        if not matched_agents and mobs:
            for m10 in mobs:
                if m10 in raw_agent_digits:
                    for aorig in raw_agent_digits[m10]:
                        if aorig not in matched_agents:
                            matched_agents.append(aorig)
                    match_method = "mobile"

        cce_info[clow] = {
            "name": cname,
            "branch": str(c["branch"] or "").strip(),
            "followup_type": str(c["followup_type"] or "").strip(),
            "mobiles": mobs,
            "matched_agents": matched_agents,
            "match_method": match_method,
        }
        for aorig in matched_agents:
            agent_to_cce.setdefault(_norm_text(aorig), cname)

    return cce_info, agent_to_cce


def _is_connected_call(call_row):
    tl = call_row["type_low"]
    dur = float(call_row["duration_min"] or 0)
    if tl in ("outgoing", "incoming"):
        return dur > 0
    if "answer" in tl and "not" not in tl:
        return dur > 0
    return False


def _is_attempt_call(call_row):
    tl = call_row["type_low"]
    return any(k in tl for k in ("not answered", "rejected", "missed", "busy", "failed")) or tl == "outgoing"


def _evaluate_entry(expectation, matched_calls):
    """Return (verdict, label, badge_color, best_call_summary, call_count, connected_count, max_dur_min)."""
    if not matched_calls:
        return "no_call_found", "No Call Found (கால் இல்லை!)", "#dc2626", "", 0, 0, 0.0

    conn_calls = [x for x in matched_calls if _is_connected_call(x)]
    out_conn = [x for x in conn_calls if "outgoing" in x["type_low"]]
    best_conn = max(conn_calls, key=lambda x: x["duration_min"]) if conn_calls else None
    max_dur = float(best_conn["duration_min"]) if best_conn else 0.0
    any_long_conn = any(float(x["duration_min"]) >= SHORT_CALL_MAX_MIN for x in conn_calls)

    # Build concise summary of calls (up to 3)
    def _fmt_c(x):
        t_part = x["time"][11:16] if len(x["time"]) >= 16 else x["time"]
        d_sec = int(round(float(x["duration_min"] or 0) * 60))
        dur_s = f"{x['duration_min']:.1f}m" if d_sec >= 60 else (f"{d_sec}s" if d_sec > 0 else "0s")
        ch_s = " WA" if _norm_text(x["channel"]) == "whatsapp" else ""
        return f"{t_part} {x['type']}{ch_s} ({dur_s})"

    shown = sorted(matched_calls, key=lambda x: x["time"], reverse=True)[:3]
    summary = " | ".join(_fmt_c(x) for x in shown)
    if len(matched_calls) > 3:
        summary += f" (+{len(matched_calls) - 3} more)"

    if expectation == "unreachable":
        if out_conn and any(float(x["duration_min"]) >= SHORT_CALL_MAX_MIN for x in out_conn):
            return "mismatch_connected", "Mismatch: Connected >=10s (ஆனால் Unreachable!)", "#d97706", summary, len(matched_calls), len(conn_calls), max_dur
        if conn_calls and not any_long_conn:
            return "short_call", "Short Call (<10s)", "#ca8a04", summary, len(matched_calls), len(conn_calls), max_dur
        if any_long_conn:
            return "mismatch_connected", "Mismatch: Connected Call உள்ளது", "#d97706", summary, len(matched_calls), len(conn_calls), max_dur
        return "verified_attempted", "Verified (Attempted)", "#0f766e", summary, len(matched_calls), len(conn_calls), max_dur

    if expectation == "spoken":
        if any_long_conn:
            return "verified_connected", "Verified (Connected)", "#15803d", summary, len(matched_calls), len(conn_calls), max_dur
        if conn_calls:
            return "short_call", "Short Call (<10s)", "#ca8a04", summary, len(matched_calls), len(conn_calls), max_dur
        return "mismatch_unanswered", "Mismatch: Spoken ஆனால் 0s Not Answered", "#ea580c", summary, len(matched_calls), 0, 0.0

    # 'either'
    if any_long_conn:
        return "verified_connected", "Verified (Connected)", "#15803d", summary, len(matched_calls), len(conn_calls), max_dur
    if conn_calls:
        return "short_call", "Short Call (<10s)", "#ca8a04", summary, len(matched_calls), len(conn_calls), max_dur
    return "verified_attempted", "Verified (Attempted)", "#0f766e", summary, len(matched_calls), 0, 0.0


def run_call_register_audit(conn, parsed, showroom_filter="", dealer_display_name=""):
    """Execute full date-wise verification against followup_activity_logs + customers."""
    all_calls = parsed["calls"]
    dates = parsed["dates"]
    showrooms = parsed["showrooms"]

    # Determine showroom filter (auto-match only if user explicitly passed or exact single showroom)
    sf = str(showroom_filter or "").strip()
    if sf and sf.lower() != "all":
        calls = [c for c in all_calls if _norm_text(c["showroom"]) == _norm_text(sf)]
        dates = sorted({c["date"] for c in calls}) if calls else dates
    else:
        sf = "All"
        calls = all_calls

    if not calls:
        raise ValueError(f"தேர்வு செய்த Showroom ('{showroom_filter}')-க்கு Call register-ல் எந்த காலும் இல்லை.")

    # Load active dealer's CCE Master
    cce_rows = conn.execute(
        "SELECT id, name, branch, followup_type, mobile, official_mobile, personal_mobile FROM cces ORDER BY name ASC"
    ).fetchall()
    cce_by_low = {_norm_text(r["name"]): r for r in cce_rows if str(r["name"] or "").strip()}

    raw_agents = sorted({c["agent"] for c in calls})
    cce_info, agent_to_cce = _build_cce_agent_matcher(cce_rows, raw_agents)

    # Index calls:
    #   by_date_cce_phone[(date, cce_low, p10)] -> [call, ...]
    #   by_date_phone[(date, p10)] -> [call, ...]
    #   cce_date_stats[(date, cce_low)] -> {calls, conn, not_ans, talk_min, uniq_nums}
    by_date_cce_phone = defaultdict(list)
    by_date_phone = defaultdict(list)
    cce_date_stats = defaultdict(lambda: {"calls": 0, "connected": 0, "not_answered": 0, "incoming": 0, "outgoing": 0, "missed": 0, "talk_min": 0.0, "uniq_nums": set()})
    cce_has_data_dates = defaultdict(set)
    unmapped_stats = defaultdict(lambda: {"calls": 0, "connected": 0, "uniq_nums": set(), "showrooms": set(), "dates": set()})

    # Also build advisor mobile lookup just to label unmapped advisors helpfully
    adv_mob_map = {}
    for ar in conn.execute("SELECT name, mobile FROM advisors").fetchall():
        d10 = _digits10(ar["mobile"])
        if d10:
            adv_mob_map[d10] = str(ar["name"] or "").strip()

    for c in calls:
        dt = c["date"]
        alow = c["agent_low"]
        p10 = c["cust_p10"]
        if p10:
            by_date_phone[(dt, p10)].append(c)

        matched_cce = agent_to_cce.get(alow)
        if matched_cce:
            clow = _norm_text(matched_cce)
            cce_has_data_dates[clow].add(dt)
            if p10:
                by_date_cce_phone[(dt, clow, p10)].append(c)
            st = cce_date_stats[(dt, clow)]
            st["calls"] += 1
            if _is_connected_call(c):
                st["connected"] += 1
            if "not answered" in c["type_low"]:
                st["not_answered"] += 1
            if "incoming" in c["type_low"]:
                st["incoming"] += 1
            if "outgoing" in c["type_low"]:
                st["outgoing"] += 1
            if "missed" in c["type_low"]:
                st["missed"] += 1
            st["talk_min"] += float(c["duration_min"] or 0)
            if p10:
                st["uniq_nums"].add(p10)
        else:
            us = unmapped_stats[c["agent"]]
            us["calls"] += 1
            if _is_connected_call(c):
                us["connected"] += 1
            if p10:
                us["uniq_nums"].add(p10)
            if c["showroom"]:
                us["showrooms"].add(c["showroom"])
            us["dates"].add(dt)

    # Fetch followup_activity_logs for ONLY the dates present in Call register
    ph = ",".join("?" for _ in dates)
    at_list = sorted(_AUDITABLE_ACTION_TYPES)
    ph_at = ",".join("?" for _ in at_list)
    fal_rows = conn.execute(
        f"""
        SELECT f.id, f.customer_id, f.cce_name, f.actor_name, f.actor_role,
               f.action_type, f.from_stage, f.to_stage, f.followup_status,
               f.contacted_status, f.appointment_date, f.event_timestamp,
               f.event_date, f.remarks,
               c.customer_name, c.reg_no, c.frame_no, c.model, c.branch,
               c.mobile_1, c.mobile_2, c.mobile_3, c.mobile_4
        FROM followup_activity_logs f
        LEFT JOIN customers c ON c.id = f.customer_id
        WHERE f.event_date IN ({ph})
          AND LOWER(TRIM(COALESCE(f.actor_role, ''))) = 'cce'
          AND LOWER(TRIM(COALESCE(f.action_type, ''))) IN ({ph_at})
        ORDER BY f.event_date DESC, f.event_timestamp DESC
        """,
        list(dates) + at_list,
    ).fetchall()

    # Preload extra customer phones (customer_phone_statuses + pickup_drop) for those customer_ids
    cids = sorted({r["customer_id"] for r in fal_rows if r["customer_id"] is not None})
    extra_phones = defaultdict(set)
    for i in range(0, len(cids), 300):
        chunk = cids[i:i + 300]
        cph = ",".join("?" for _ in chunk)
        try:
            for pr in conn.execute(
                f"SELECT customer_id, phone_normalized, raw_phone FROM customer_phone_statuses WHERE customer_id IN ({cph})",
                chunk,
            ).fetchall():
                for pcol in ("phone_normalized", "raw_phone"):
                    d = _digits10(pr[pcol])
                    if d:
                        extra_phones[pr["customer_id"]].add(d)
        except Exception:
            pass
        try:
            for pdr in conn.execute(
                f"SELECT customer_id, mobile_1, mobile_2, mobile_3, mobile_4, confirmed_pickup_phone FROM pickup_drop WHERE customer_id IN ({cph})",
                chunk,
            ).fetchall():
                for mc in ("mobile_1", "mobile_2", "mobile_3", "mobile_4", "confirmed_pickup_phone"):
                    d = _digits10(pdr[mc])
                    if d:
                        extra_phones[pdr["customer_id"]].add(d)
        except Exception:
            pass

    # Evaluate each activity log entry
    details = []
    cce_summary = defaultdict(lambda: {
        "cce_name": "",
        "branch": "",
        "matched_agents": "",
        "match_method": "",
        "mobiles": "",
        "dates_with_calls": set(),
        "total_entries": 0,
        "verified_connected": 0,
        "verified_attempted": 0,
        "short_call": 0,
        "mismatch_connected": 0,
        "mismatch_unanswered": 0,
        "no_call_found": 0,
        "data_na": 0,
        "register_calls": 0,
        "register_connected": 0,
        "register_talk_min": 0.0,
    })
    date_summary = defaultdict(lambda: {
        "date": "",
        "register_calls": 0,
        "total_entries": 0,
        "verified": 0,
        "short_call": 0,
        "mismatch": 0,
        "no_call_found": 0,
        "data_na": 0,
    })

    for c in calls:
        date_summary[c["date"]]["date"] = c["date"]
        date_summary[c["date"]]["register_calls"] += 1

    overall = Counter()

    # Seed summary for all CCEs that had calls OR entries
    for clow, info in cce_info.items():
        cs = cce_summary[clow]
        cs["cce_name"] = info["name"]
        cs["branch"] = info["branch"]
        cs["matched_agents"] = ", ".join(info["matched_agents"]) if info["matched_agents"] else "-"
        cs["match_method"] = info["match_method"] or "not_found"
        cs["mobiles"] = ", ".join(info["mobiles"]) if info["mobiles"] else "-"
        for dt in cce_has_data_dates.get(clow, set()):
            cs["dates_with_calls"].add(dt)
            st = cce_date_stats[(dt, clow)]
            cs["register_calls"] += st["calls"]
            cs["register_connected"] += st["connected"]
            cs["register_talk_min"] += st["talk_min"]

    for r in fal_rows:
        ev_date = str(r["event_date"] or "").strip()
        actor = str(r["actor_name"] or r["cce_name"] or "").strip()
        if not actor:
            continue
        actor_low = _norm_text(actor)
        # Resolve actor name to canonical CCE row if possible
        if actor_low not in cce_info:
            # try unique first name match against cces
            toks = actor_low.split()
            if toks:
                hits = [k for k in cce_info if k.split() and k.split()[0] == toks[0]]
                if len(hits) == 1:
                    actor_low = hits[0]

        info = cce_info.get(actor_low)
        display_cce = info["name"] if info else actor
        cs = cce_summary[actor_low]
        if not cs["cce_name"]:
            cs["cce_name"] = display_cce
            cs["branch"] = str(r["branch"] or "").strip()
            cs["matched_agents"] = "-"
            cs["match_method"] = "not_in_master"
            cs["mobiles"] = "-"

        # Gather ALL customer mobile numbers (last 10 digits)
        cust_phones = []
        seen_p = set()
        for mc in ("mobile_1", "mobile_2", "mobile_3", "mobile_4"):
            d = _digits10(r[mc])
            if d and d not in seen_p:
                seen_p.add(d)
                cust_phones.append(d)
        for d in sorted(extra_phones.get(r["customer_id"], set())):
            if d not in seen_p:
                seen_p.add(d)
                cust_phones.append(d)

        has_cce_reg_today = ev_date in cce_has_data_dates.get(actor_low, set())
        exp = _classify_entry_expectation(r["followup_status"], r["contacted_status"], r["to_stage"], r["action_type"])

        other_agent_note = ""
        if not has_cce_reg_today:
            verdict = "data_na"
            label = "Data Not Available (கால் லிஸ்ட் இல்லை)"
            badge_color = "#64748b"
            call_sum = ""
            c_cnt = 0
            conn_cnt = 0
            max_dur = 0.0
        else:
            matched_calls = []
            seen_call_ids = set()
            for p10 in cust_phones:
                for cr in by_date_cce_phone.get((ev_date, actor_low, p10), []):
                    cid_key = (cr["time"], cr["agent"], cr["cust_p10"], cr["type"])
                    if cid_key not in seen_call_ids:
                        seen_call_ids.add(cid_key)
                        matched_calls.append(cr)

            verdict, label, badge_color, call_sum, c_cnt, conn_cnt, max_dur = _evaluate_entry(exp, matched_calls)

            # Helpful note if another agent called this customer on the same date
            if verdict == "no_call_found" and cust_phones:
                other_hits = []
                for p10 in cust_phones:
                    for cr in by_date_phone.get((ev_date, p10), []):
                        if _norm_text(cr["agent"]) not in {_norm_text(a) for a in (info["matched_agents"] if info else [])}:
                            other_hits.append(f"{cr['agent']} ({cr['type']} {cr['duration_min']:.1f}m)")
                if other_hits:
                    other_agent_note = "Other agent called: " + ", ".join(sorted(set(other_hits))[:3])

        cs["total_entries"] += 1
        cs[verdict] += 1
        overall[verdict] += 1
        overall["total_entries"] += 1

        ds = date_summary[ev_date]
        ds["date"] = ev_date
        ds["total_entries"] += 1
        if verdict in ("verified_connected", "verified_attempted"):
            ds["verified"] += 1
        elif verdict == "short_call":
            ds["short_call"] += 1
        elif verdict in ("mismatch_connected", "mismatch_unanswered"):
            ds["mismatch"] += 1
        elif verdict == "no_call_found":
            ds["no_call_found"] += 1
        elif verdict == "data_na":
            ds["data_na"] += 1

        details.append({
            "date": ev_date,
            "time": str(r["event_timestamp"] or "")[11:19],
            "cce_name": display_cce,
            "matched_agent": cs["matched_agents"],
            "customer_id": r["customer_id"],
            "customer_name": str(r["customer_name"] or "").strip(),
            "reg_no": str(r["reg_no"] or r["frame_no"] or "").strip(),
            "model": str(r["model"] or "").strip(),
            "branch": str(r["branch"] or "").strip(),
            "phones": ", ".join(cust_phones),
            "action_type": str(r["action_type"] or "").strip(),
            "followup_status": str(r["followup_status"] or "").strip(),
            "contacted_status": str(r["contacted_status"] or "").strip(),
            "to_stage": str(r["to_stage"] or "").strip(),
            "expectation": exp,
            "verdict": verdict,
            "verdict_label": label,
            "badge_color": badge_color,
            "call_count": c_cnt,
            "connected_count": conn_cnt,
            "max_duration_min": round(max_dur, 2),
            "call_summary": call_sum,
            "other_agent_note": other_agent_note,
            "remarks": str(r["remarks"] or "").strip()[:160],
        })

    # Finalize CCE summary rows
    cce_list = []
    for cs in cce_summary.values():
        if cs["total_entries"] == 0 and cs["register_calls"] == 0:
            continue
        auditable = cs["total_entries"] - cs["data_na"]
        verified_ok = cs["verified_connected"] + cs["verified_attempted"] + cs["short_call"]
        genuine_pct = round((verified_ok * 100.0) / auditable, 1) if auditable > 0 else None
        cce_list.append({
            "cce_name": cs["cce_name"],
            "branch": cs["branch"],
            "matched_agents": cs["matched_agents"],
            "match_method": cs["match_method"],
            "mobiles": cs["mobiles"],
            "days_with_calls": len(cs["dates_with_calls"]),
            "total_entries": cs["total_entries"],
            "verified_connected": cs["verified_connected"],
            "verified_attempted": cs["verified_attempted"],
            "short_call": cs["short_call"],
            "mismatch_connected": cs["mismatch_connected"],
            "mismatch_unanswered": cs["mismatch_unanswered"],
            "no_call_found": cs["no_call_found"],
            "data_na": cs["data_na"],
            "genuine_pct": genuine_pct,
            "register_calls": cs["register_calls"],
            "register_connected": cs["register_connected"],
            "register_talk_min": round(cs["register_talk_min"], 1),
        })
    cce_list.sort(key=lambda x: (-x["no_call_found"], -x["total_entries"], x["cce_name"]))

    # Unmapped agents list
    unmapped_list = []
    for ag, us in sorted(unmapped_stats.items(), key=lambda i: -i[1]["calls"]):
        d10 = _digits10(ag)
        hint = f"Advisor: {adv_mob_map[d10]}" if d10 and d10 in adv_mob_map else ""
        unmapped_list.append({
            "agent": ag,
            "calls": us["calls"],
            "connected": us["connected"],
            "unique_numbers": len(us["uniq_nums"]),
            "showrooms": ", ".join(sorted(us["showrooms"])),
            "dates": ", ".join(sorted(us["dates"])),
            "hint": hint,
        })

    date_list = [date_summary[d] for d in sorted(date_summary.keys(), reverse=True)]
    tot_ent = overall["total_entries"]
    data_na = overall["data_na"]
    auditable_tot = tot_ent - data_na
    ver_ok_tot = overall["verified_connected"] + overall["verified_attempted"] + overall["short_call"]
    mismatch_tot = overall["mismatch_connected"] + overall["mismatch_unanswered"]
    genuine_pct_tot = round((ver_ok_tot * 100.0) / auditable_tot, 1) if auditable_tot > 0 else None

    summary = {
        "sheet_used": parsed["sheet_used"],
        "showroom_filter": sf,
        "available_showrooms": showrooms,
        "dates": dates,
        "date_count": len(dates),
        "total_calls": len(calls),
        "total_entries": tot_ent,
        "auditable_entries": auditable_tot,
        "verified_connected": overall["verified_connected"],
        "verified_attempted": overall["verified_attempted"],
        "verified_total": overall["verified_connected"] + overall["verified_attempted"],
        "short_call": overall["short_call"],
        "mismatch_connected": overall["mismatch_connected"],
        "mismatch_unanswered": overall["mismatch_unanswered"],
        "mismatch_total": mismatch_tot,
        "no_call_found": overall["no_call_found"],
        "data_na": data_na,
        "genuine_pct": genuine_pct_tot,
        "cce_summary": cce_list,
        "date_summary": date_list,
    }
    return summary, details, unmapped_list


@call_register_audit_bp.route("/call_register_audit")
def call_register_audit_page():
    sess_role = str(session.get("user_role") or "").strip().lower()
    if sess_role not in ("admin", "super_admin"):
        return (
            "<h3>Access Denied — Admin / Super Admin only.</h3><a href='/followup_dashboard'>Back</a>",
            403,
        )
    return render_template("call_register_audit.html")


@call_register_audit_bp.route("/api/call_register_audit/upload", methods=["POST"])
def api_call_register_audit_upload():
    init_db()
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"status": "error", "message": "தயவுசெய்து Call List Excel ஃபைலைத் தேர்வு செய்யவும்."}), 400
    showroom_filter = str(request.form.get("showroom") or "").strip()
    try:
        file_bytes = f.read()
        if not file_bytes:
            return jsonify({"status": "error", "message": "ஃபைல் காலியாக உள்ளது."}), 400
        parsed = _parse_call_register_excel(file_bytes, f.filename)
        with db_session() as conn:
            summary, details, unmapped = run_call_register_audit(conn, parsed, showroom_filter=showroom_filter)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            actor = str(session.get("user_name") or session.get("login_id") or "Admin").strip()
            audit_id = conn.execute(
                """
                INSERT INTO call_register_audits (
                    filename, uploaded_by, uploaded_at, showroom_filter, dates_json,
                    total_calls, total_entries, verified_count, short_call_count,
                    mismatch_count, no_call_count, data_na_count,
                    summary_json, details_json, unmapped_agents_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f.filename,
                    actor,
                    now_str,
                    summary["showroom_filter"],
                    json.dumps(summary["dates"]),
                    summary["total_calls"],
                    summary["total_entries"],
                    summary["verified_total"],
                    summary["short_call"],
                    summary["mismatch_total"],
                    summary["no_call_found"],
                    summary["data_na"],
                    json.dumps(summary, ensure_ascii=False),
                    json.dumps(details, ensure_ascii=False),
                    json.dumps(unmapped, ensure_ascii=False),
                ),
            ).lastrowid
        return jsonify({
            "status": "success",
            "audit_id": audit_id,
            "filename": f.filename,
            "uploaded_at": now_str,
            "uploaded_by": actor,
            "summary": summary,
            "details": details,
            "unmapped_agents": unmapped,
        })
    except ValueError as ve:
        return jsonify({"status": "error", "message": str(ve)}), 400
    except Exception as exc:
        return jsonify({"status": "error", "message": f"Call Register ஆய்வில் பிழை: {exc}"}), 500


@call_register_audit_bp.route("/api/call_register_audit/history", methods=["GET"])
def api_call_register_audit_history():
    init_db()
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT id, filename, uploaded_by, uploaded_at, showroom_filter, dates_json,
                   total_calls, total_entries, verified_count, short_call_count,
                   mismatch_count, no_call_count, data_na_count
            FROM call_register_audits
            ORDER BY id DESC
            LIMIT 25
            """
        ).fetchall()
        out = []
        for r in rows:
            try:
                dts = json.loads(r["dates_json"] or "[]")
            except Exception:
                dts = []
            out.append({
                "id": r["id"],
                "filename": r["filename"],
                "uploaded_by": r["uploaded_by"],
                "uploaded_at": r["uploaded_at"],
                "showroom_filter": r["showroom_filter"],
                "dates": dts,
                "total_calls": r["total_calls"],
                "total_entries": r["total_entries"],
                "verified_count": r["verified_count"],
                "short_call_count": r["short_call_count"],
                "mismatch_count": r["mismatch_count"],
                "no_call_count": r["no_call_count"],
                "data_na_count": r["data_na_count"],
            })
    return jsonify({"status": "success", "history": out})


@call_register_audit_bp.route("/api/call_register_audit/view/<int:audit_id>", methods=["GET"])
def api_call_register_audit_view(audit_id):
    init_db()
    with db_session() as conn:
        r = conn.execute(
            "SELECT * FROM call_register_audits WHERE id = ?", (audit_id,)
        ).fetchone()
    if not r:
        return jsonify({"status": "error", "message": "Audit record கிடைக்கவில்லை."}), 404
    return jsonify({
        "status": "success",
        "audit_id": r["id"],
        "filename": r["filename"],
        "uploaded_by": r["uploaded_by"],
        "uploaded_at": r["uploaded_at"],
        "summary": json.loads(r["summary_json"] or "{}"),
        "details": json.loads(r["details_json"] or "[]"),
        "unmapped_agents": json.loads(r["unmapped_agents_json"] or "[]"),
    })


@call_register_audit_bp.route("/api/call_register_audit/export/<int:audit_id>", methods=["GET"])
def api_call_register_audit_export(audit_id):
    init_db()
    with db_session() as conn:
        r = conn.execute(
            "SELECT * FROM call_register_audits WHERE id = ?", (audit_id,)
        ).fetchone()
    if not r:
        return jsonify({"status": "error", "message": "Audit record கிடைக்கவில்லை."}), 404

    summary = json.loads(r["summary_json"] or "{}")
    details = json.loads(r["details_json"] or "[]")
    unmapped = json.loads(r["unmapped_agents_json"] or "[]")

    wb = openpyxl.Workbook()
    hdr_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    hdr_font = Font(color="FFFFFF", bold=True)

    # Sheet 1: CCE Summary
    ws1 = wb.active
    ws1.title = "CCE Summary"
    h1 = [
        "CCE Name", "Branch", "Matched Agent(s)", "Match Method", "Master Mobile(s)",
        "Days w/ Calls", "Total Entries", "Verified Connected", "Verified Attempted",
        "Short (<10s)", "Mismatch (Conn)", "Mismatch (0s)", "No Call Found",
        "Data Not Available", "Genuine %", "Register Calls", "Register Connected", "Talk Time (min)",
    ]
    ws1.append(h1)
    for col in range(1, len(h1) + 1):
        c = ws1.cell(1, col)
        c.fill = hdr_fill
        c.font = hdr_font
        c.alignment = Alignment(horizontal="center")
    for x in summary.get("cce_summary", []):
        ws1.append([
            x["cce_name"], x["branch"], x["matched_agents"], x["match_method"], x["mobiles"],
            x["days_with_calls"], x["total_entries"], x["verified_connected"], x["verified_attempted"],
            x["short_call"], x["mismatch_connected"], x["mismatch_unanswered"], x["no_call_found"],
            x["data_na"], f"{x['genuine_pct']}%" if x["genuine_pct"] is not None else "N/A",
            x["register_calls"], x["register_connected"], x["register_talk_min"],
        ])

    # Sheet 2: Date Breakdown
    ws2 = wb.create_sheet("Date Summary")
    h2 = ["Date", "Register Calls", "Total Entries", "Verified", "Short (<10s)", "Mismatch", "No Call Found", "Data Not Available"]
    ws2.append(h2)
    for col in range(1, len(h2) + 1):
        c = ws2.cell(1, col)
        c.fill = hdr_fill
        c.font = hdr_font
    for d in summary.get("date_summary", []):
        ws2.append([
            d["date"], d["register_calls"], d["total_entries"], d["verified"],
            d["short_call"], d["mismatch"], d["no_call_found"], d["data_na"],
        ])

    # Sheet 3: Detailed Entries
    ws3 = wb.create_sheet("Detailed Entries")
    h3 = [
        "Date", "Time", "CCE Name", "Matched Agent", "Customer", "Regn / Frame",
        "Model", "Branch", "Customer Phone(s)", "Action Type", "Follow-up Status",
        "Contacted Status", "To Stage", "Verdict", "Calls", "Connected",
        "Max Duration (min)", "Call Details", "Other Agent Note", "Remarks",
    ]
    ws3.append(h3)
    for col in range(1, len(h3) + 1):
        c = ws3.cell(1, col)
        c.fill = hdr_fill
        c.font = hdr_font
    for d in details:
        ws3.append([
            d["date"], d["time"], d["cce_name"], d["matched_agent"], d["customer_name"], d["reg_no"],
            d["model"], d["branch"], d["phones"], d["action_type"], d["followup_status"],
            d["contacted_status"], d["to_stage"], d["verdict_label"], d["call_count"], d["connected_count"],
            d["max_duration_min"], d["call_summary"], d["other_agent_note"], d["remarks"],
        ])

    # Sheet 4: Unmapped Agents
    ws4 = wb.create_sheet("Unmapped Agents")
    h4 = ["Agent", "Calls", "Connected", "Unique Numbers", "Showrooms", "Dates", "Hint"]
    ws4.append(h4)
    for col in range(1, len(h4) + 1):
        c = ws4.cell(1, col)
        c.fill = hdr_fill
        c.font = hdr_font
    for u in unmapped:
        ws4.append([u["agent"], u["calls"], u["connected"], u["unique_numbers"], u["showrooms"], u["dates"], u["hint"]])

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    dates_lbl = "_".join(summary.get("dates", [])[:2]) or "report"
    return send_file(
        buf,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=f"Call_Register_Audit_{dates_lbl}.xlsx",
    )
