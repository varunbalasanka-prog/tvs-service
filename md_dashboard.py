"""Executive MD Live Workshop & CCE Dashboard blueprint (pure, fast, granular-permissioned)."""
import re
import time as _t_cache
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, redirect, render_template, request, session

from db import (
    CLOSED_OR_DONE_STATUS_TOKENS,
    PSF_COMPLAINT_CUTOFF_DATE,
    get_psf_cutoff_date,
    STOCK_CUTOFF_DATE,
    clean_mobile_str,
    clean_vehicle_id,
    db_session,
    get_role_permissions_matrix,
    init_db,
    normalize_branch_label,
    normalize_date_iso,
    parse_date_obj,
    parse_permissions_list,
    resolve_branch_by_jc_or_staff,
)
from followup import (
    _build_psf_vehicle_enrichment_maps,
    _build_staff_canon_map,
    _canon_staff_name,
    _classify_cce_hourly_log,
    _classify_cce_service_conversion,
    _classify_fuel_type,
    _enrich_psf_card_dict,
    _iter_canonical_stock_entries,
    _parse_any_dt_safe,
    _resolve_sv_delivery_status,
    _workshop_job_bucket,
)

md_dashboard_bp = Blueprint("md_dashboard", __name__)

MD_SECTION_KEYS = (
    "md_workshop_stock",
    "md_hourly_avg",
    "md_complaints",
    "md_cce_appt",
    "md_revenue_labour",
)

_MD_DASHBOARD_CACHE = {}
_MD_DASHBOARD_TTL = 0.0


def invalidate_md_dashboard_cache():
    """Clear MD dashboard cache (kept for compatibility; MD screen reads live DB)."""
    _MD_DASHBOARD_CACHE.clear()


def _resolve_md_permissions(conn):
    """Resolve authoritative server-side section permissions for the current session user."""
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_name = str(session.get("user_name") or "").strip()
    sess_lid = str(session.get("login_id") or "").strip()

    if not sess_role:
        return {"authenticated": False, "allowed": False}

    if sess_role == "super_admin":
        return {
            "authenticated": True,
            "allowed": True,
            "role": "super_admin",
            "user_name": sess_name or "Super Admin",
            "advisor_scope": "",
            "is_advisor_only": False,
            "tv_mode": True,
            "sections": {
                "workshop_stock": True,
                "hourly_avg": True,
                "complaints": True,
                "cce_appt": True,
                "revenue_labour": True,
            },
        }

    # Check per-user custom permission override first (Super Admin User Access Matrix)
    from db import get_effective_user_permissions
    eff_perms, is_custom_perm = get_effective_user_permissions(conn, sess_role, sess_name)
    if not is_custom_perm and sess_lid and sess_lid.lower() != sess_name.lower():
        eff_perms_lid, is_custom_lid = get_effective_user_permissions(conn, sess_role, sess_lid)
        if is_custom_lid:
            eff_perms, is_custom_perm = eff_perms_lid, True
    if is_custom_perm:
        if not eff_perms.get("md_live_screen", False):
            return {"authenticated": True, "allowed": False, "role": sess_role}
        return {
            "authenticated": True,
            "allowed": True,
            "role": sess_role,
            "user_name": sess_name or sess_lid or sess_role.replace("_", " ").title(),
            "advisor_scope": sess_name if sess_role == "advisor" else "",
            "is_advisor_only": (sess_role == "advisor"),
            "tv_mode": True,
            "sections": {
                "workshop_stock": True,
                "hourly_avg": True,
                "complaints": True,
                "cce_appt": True,
                "revenue_labour": sess_role in ("super_admin", "admin"),
            },
        }

    role_matrix = get_role_permissions_matrix(conn)

    if sess_role == "admin":
        adm_rm = role_matrix.get("admin", {})
        if not adm_rm.get("md_dashboard_view", True):
            return {"authenticated": True, "allowed": False, "role": "admin"}
        row = conn.execute(
            """
            SELECT permissions_json FROM admins
            WHERE (? != '' AND LOWER(TRIM(login_id)) = ?)
               OR (? != '' AND LOWER(TRIM(name)) = ?)
            LIMIT 1
            """,
            (sess_lid.lower(), sess_lid.lower(), sess_name.lower(), sess_name.lower()),
        ).fetchone()
        user_perms = set(parse_permissions_list(row["permissions_json"]) if row else [])
        has_all = "all" in user_perms
        has_any_md = has_all or ("md_dashboard_view" in user_perms) or any(k in user_perms for k in MD_SECTION_KEYS)
        if not has_any_md:
            return {"authenticated": True, "allowed": False, "role": "admin"}

        # If admin has explicit sub-section checkboxes ticked, honor ONLY those exact checkboxes;
        # if only 'md_dashboard_view' was checked without sub-checkboxes, allow role-enabled non-revenue defaults.
        has_explicit_md_subs = any(k in user_perms for k in MD_SECTION_KEYS)
        base_md_view = "md_dashboard_view" in user_perms and not has_explicit_md_subs
        sec = {
            "workshop_stock": has_all or ((("md_workshop_stock" in user_perms) or base_md_view) and bool(adm_rm.get("md_workshop_stock", True))),
            "hourly_avg": has_all or ((("md_hourly_avg" in user_perms) or base_md_view) and bool(adm_rm.get("md_hourly_avg", True))),
            "complaints": has_all or ((("md_complaints" in user_perms) or base_md_view) and bool(adm_rm.get("md_complaints", True))),
            "cce_appt": has_all or ((("md_cce_appt" in user_perms) or base_md_view) and bool(adm_rm.get("md_cce_appt", True))),
            "revenue_labour": has_all or ("md_revenue_labour" in user_perms and bool(adm_rm.get("md_revenue_labour", True))),
        }
        return {
            "authenticated": True,
            "allowed": True,
            "role": "admin",
            "user_name": sess_name or sess_lid or "Admin",
            "advisor_scope": "",
            "is_advisor_only": False,
            "tv_mode": has_all or ("md_dashboard_view" in user_perms),
            "sections": sec,
        }

    if sess_role == "advisor":
        adv_rm = role_matrix.get("advisor", {})
        if not adv_rm.get("md_advisor_view", True) or not sess_name:
            return {"authenticated": True, "allowed": False, "role": "advisor"}
        return {
            "authenticated": True,
            "allowed": True,
            "role": "advisor",
            "user_name": sess_name,
            "advisor_scope": sess_name,
            "is_advisor_only": True,
            "tv_mode": False,
            "sections": {
                "workshop_stock": True,
                "hourly_avg": False,
                "complaints": True,
                "cce_appt": False,
                "revenue_labour": True,
            },
        }

    return {"authenticated": True, "allowed": False, "role": sess_role}


def _classify_open_jc_stage(jc_status, tech_name=""):
    """Map service_vehicles jc_status -> 'not_started' | 'in_process' | 'job_completed'.
    Rule: No technician allotted -> ALWAYS 'not_started' (even if DMS says Allocated/WIP)."""
    st = re.sub(r"\s+", " ", str(jc_status or "").strip().lower())
    if "job completed" in st or "ready for del" in st or "completed" in st:
        return "job_completed"
    if not str(tech_name or "").strip():
        return "not_started"
    if "unalloc" in st or "not start" in st:
        return "not_started"
    return "in_process"


def _age_bucket_7(age_days):
    if age_days <= 0:
        return "d0"
    if age_days == 1:
        return "d1"
    if age_days == 2:
        return "d2"
    if age_days == 3:
        return "d3"
    if age_days == 4:
        return "d4"
    if age_days == 5:
        return "d5"
    return "dgt5"


def _psf_age_bucket_5(age_days):
    if age_days <= 0:
        return "d0"
    if age_days == 1:
        return "d1"
    if age_days == 2:
        return "d2"
    if age_days == 3:
        return "d3"
    return "d4p"


def _append_drill(drilldowns, key, item):
    lst = drilldowns.setdefault(key, [])
    if len(lst) < 500:
        lst.append(item)


def _compute_workshop_and_revenue(
    conn,
    from_date,
    to_date,
    branch_filter="",
    advisor_scope="",
    include_stock=True,
    include_hourly=True,
    include_revenue=True,
):
    """Compute unified stock (via canonical `_iter_canonical_stock_entries`), service-type summary,
    hourly inflow/delivery averages, and Today/MTD Labour-Spares-Discount totals."""
    from db import get_dealer_default_branch
    _def_br_md, _has_brs_md = get_dealer_default_branch(conn)
    br_norm = (normalize_branch_label(branch_filter) if branch_filter else "") if _has_brs_md else ""
    ref_end_dt = parse_date_obj(to_date) or datetime.now().date()
    ref_end_iso = ref_end_dt.strftime("%Y-%m-%d")

    adv_cmap, _ = _build_staff_canon_map(conn, "advisors")
    tech_cmap, _ = _build_staff_canon_map(conn, "technicians")
    adv_scope_canon = _canon_staff_name(advisor_scope, adv_cmap, fallback=advisor_scope) if advisor_scope else ""

    drilldowns = {}
    cats = ("ICE", "EV")

    def _empty_stage_map():
        return {"not_started": 0, "in_process": 0, "job_completed": 0, "total": 0}

    opening = {c: {**_empty_stage_map(), "delivered_today": 0} for c in cats}
    today_in = {c: {**_empty_stage_map(), "delivered_same_day": 0, "total_in": 0} for c in cats}
    closing = {c: _empty_stage_map() for c in cats}

    svc_order = (
        ("Free Service", "Free Service (ICE)"),
        ("Paid Service", "Paid Service (ICE)"),
        ("Running Repair / Rework", "Running Repair / Rework (ICE)"),
        ("PSF", "PSF (ICE)"),
        ("Accident Work", "Accident Work (ICE)"),
        ("EV - Paid Service", "EV — Paid Service (iQube / Orbiter)"),
        ("EV - Running Repair / Rework", "EV — Running Repair / Rework"),
        ("EV - PSF", "EV — PSF"),
        ("EV - Accident Work", "EV — Accident Work"),
    )
    svc_summary = {
        k: {
            "key": k,
            "slug": re.sub(r"[^a-z]+", "_", k.lower()).strip("_"),
            "label": lbl,
            "opening": 0,
            "today_in": 0,
            "today_del": 0,
            "mtd_in": 0,
            "mtd_del": 0,
            "closing": 0,
        }
        for k, lbl in svc_order
    }
    inflow_job_types = {
        "Free Service": 0, "Paid Service": 0, "Running Repair / Rework": 0, "PSF": 0,
        "EV": 0, "Accident Work": 0, "EV - Accident Work": 0, "total": 0,
    }
    accident_box = {
        "opening": 0, "today_in": 0, "not_started": 0, "in_process": 0,
        "job_completed": 0, "delivered_today": 0, "closing_total": 0,
        "ice_opening": 0, "ev_opening": 0,
        "ice_today_in": 0, "ev_today_in": 0,
        "ice_delivered_today": 0, "ev_delivered_today": 0,
        "ice_closing": 0, "ev_closing": 0,
    }
    age_cols = ("d0", "d1", "d2", "d3", "d4", "d5", "dgt5", "total")
    aging_matrix = {
        "job_completed": {k: 0 for k in age_cols},
        "in_process": {k: 0 for k in age_cols},
        "not_started": {k: 0 for k in age_cols},
        "total": {k: 0 for k in age_cols},
    }
    delivery_kpis = {
        "opening_delivered_today": 0,
        "same_day_delivered_today": 0,
        "total_delivered_today": 0,
        "today_in_total": 0,
        "same_day_pct": 0.0,
        "mtd_delivered": 0,
        "mtd_in": 0,
        "newly_job_completed_waiting_today": 0,
        "completed_or_delivered_today": 0,
    }
    advisor_stock = {}

    if include_stock:
        # Single Canonical Stock Source of Truth: GUARANTEES 100% match with Workshop Stock Report!
        canon_entries, _, _ = _iter_canonical_stock_entries(
            conn,
            ref_start=from_date,
            ref_end=ref_end_iso,
            branch_filter=branch_filter,
            include_s605_only_deliveries=True,
        )
        for e in canon_entries:
            adv_c = e["adv_stock_key"]
            if adv_scope_canon and adv_c.lower() != adv_scope_canon.lower():
                continue

            fuel = e["fuel"]
            jt = e["job_type"]
            md_cat = "EV" if fuel == "EV" else "ICE"
            if fuel == "EV":
                if jt in ("Running Repair / Rework", "PSF", "Accident Work"):
                    svc_key = f"EV - {jt}"
                else:
                    svc_key = "EV - Paid Service"
            else:
                svc_key = jt
            if svc_key not in svc_summary:
                svc_key = "Paid Service"
            svc_slug = svc_summary[svc_key]["slug"]

            jc_iso = e["jc_iso"]
            del_iso = e["del_iso"]
            is_delivered = e["is_delivered"]
            has_jc_src = e["has_jc_src"]
            tech_c = _canon_staff_name(e.get("technician_name"), tech_cmap, fallback="")

            jc_dt = parse_date_obj(jc_iso)
            age_days = max(0, (ref_end_dt - jc_dt).days) if jc_dt else 0
            stage_key = _classify_open_jc_stage(e["jc_status"], tech_c)
            stage_lbl = "Job Completed" if stage_key == "job_completed" else ("In Process" if stage_key == "in_process" else "Work Not Started")

            row_detail = {
                "jc_no": e["jc_no"] or "-",
                "reg_no": e["reg_no"] or e["frame_no"] or "-",
                "customer_name": e["customer_name"] or "-",
                "mobile": clean_mobile_str(e.get("mobile")),
                "model": e["model"] or "-",
                "category": md_cat,
                "service_type": e["service_type"] or jt,
                "branch": e["eff_br"],
                "advisor": adv_c,
                "technician": tech_c or "-",
                "jc_date": jc_iso or "-",
                "delivery_date": del_iso or "-",
                "aging_days": age_days,
                "status": "Delivered" if (is_delivered and del_iso and del_iso <= ref_end_iso) else stage_lbl,
            }

            was_open_today = has_jc_src and (jc_iso < ref_end_iso) and ((not is_delivered) or (del_iso >= ref_end_iso))
            is_del_today = bool(is_delivered and del_iso == ref_end_iso)
            is_in_today = (has_jc_src or is_del_today) and (jc_iso == ref_end_iso)
            is_mtd_del = e["is_del_in_rng"]
            is_mtd_in = (from_date <= jc_iso <= ref_end_iso) and (has_jc_src or is_mtd_del)
            is_closing = e["is_closing_open"]

            if is_mtd_in:
                svc_summary[svc_key]["mtd_in"] += 1
                delivery_kpis["mtd_in"] += 1
                _append_drill(drilldowns, f"svc_{svc_slug}_mtd_in", row_detail)
                _append_drill(drilldowns, "svc_all_mtd_in", row_detail)

            if is_mtd_del:
                svc_summary[svc_key]["mtd_del"] += 1
                delivery_kpis["mtd_delivered"] += 1
                _append_drill(drilldowns, f"svc_{svc_slug}_mtd_del", row_detail)
                _append_drill(drilldowns, "del_mtd", row_detail)

            if was_open_today:
                opening[md_cat]["total"] += 1
                svc_summary[svc_key]["opening"] += 1
                _append_drill(drilldowns, f"svc_{svc_slug}_opening", row_detail)
                _append_drill(drilldowns, "svc_all_opening", row_detail)
                _append_drill(drilldowns, f"open_{md_cat}_total", row_detail)
                _append_drill(drilldowns, "open_all_total", row_detail)
                if jt == "Accident Work":
                    accident_box["opening"] += 1
                    accident_box["ev_opening" if fuel == "EV" else "ice_opening"] += 1
                    _append_drill(drilldowns, "acc_opening", row_detail)
                    _append_drill(drilldowns, "acc_ev_opening" if fuel == "EV" else "acc_ice_opening", row_detail)
                if is_del_today:
                    opening[md_cat]["delivered_today"] += 1
                    delivery_kpis["opening_delivered_today"] += 1
                    delivery_kpis["total_delivered_today"] += 1
                    _append_drill(drilldowns, f"open_{md_cat}_delivered_today", row_detail)
                    _append_drill(drilldowns, "open_all_delivered_today", row_detail)
                    _append_drill(drilldowns, "del_opening_today", row_detail)
                    _append_drill(drilldowns, "del_total_today", row_detail)
                else:
                    opening[md_cat][stage_key] += 1
                    _append_drill(drilldowns, f"open_{md_cat}_{stage_key}", row_detail)
                    _append_drill(drilldowns, f"open_all_{stage_key}", row_detail)

            if is_in_today:
                today_in[md_cat]["total_in"] += 1
                delivery_kpis["today_in_total"] += 1
                svc_summary[svc_key]["today_in"] += 1
                _append_drill(drilldowns, f"svc_{svc_slug}_today_in", row_detail)
                _append_drill(drilldowns, f"in_{md_cat}_total_in", row_detail)
                _append_drill(drilldowns, "in_all_total_in", row_detail)
                _append_drill(drilldowns, "in_all_total", row_detail)
                if jt == "Accident Work":
                    accident_box["today_in"] += 1
                    accident_box["ev_today_in" if fuel == "EV" else "ice_today_in"] += 1
                    _append_drill(drilldowns, "acc_today_in", row_detail)
                    _append_drill(drilldowns, "acc_ev_today_in" if fuel == "EV" else "acc_ice_today_in", row_detail)
                    if fuel == "EV":
                        inflow_job_types["EV - Accident Work"] += 1
                        inflow_job_types["EV"] += 1
                        _append_drill(drilldowns, "in_jt_ev", row_detail)
                    else:
                        inflow_job_types["Accident Work"] += 1
                        _append_drill(drilldowns, "in_jt_acc", row_detail)
                elif md_cat == "EV":
                    inflow_job_types["EV"] += 1
                    _append_drill(drilldowns, "in_jt_ev", row_detail)
                else:
                    inflow_job_types[jt] = inflow_job_types.get(jt, 0) + 1
                    jt_slug = re.sub(r"[^a-z]+", "_", jt.lower()).strip("_")
                    _append_drill(drilldowns, f"in_jt_{jt_slug}", row_detail)
                inflow_job_types["total"] += 1

                if is_del_today:
                    today_in[md_cat]["delivered_same_day"] += 1
                    delivery_kpis["same_day_delivered_today"] += 1
                    delivery_kpis["total_delivered_today"] += 1
                    delivery_kpis["completed_or_delivered_today"] += 1
                    _append_drill(drilldowns, f"in_{md_cat}_delivered_same_day", row_detail)
                    _append_drill(drilldowns, "in_all_delivered_same_day", row_detail)
                    _append_drill(drilldowns, "del_same_day_today", row_detail)
                    _append_drill(drilldowns, "del_total_today", row_detail)
                    _append_drill(drilldowns, "today_finished_or_del", row_detail)
                else:
                    today_in[md_cat][stage_key] += 1
                    _append_drill(drilldowns, f"in_{md_cat}_{stage_key}", row_detail)
                    _append_drill(drilldowns, f"in_all_{stage_key}", row_detail)
                    if stage_key == "job_completed":
                        delivery_kpis["completed_or_delivered_today"] += 1
                        _append_drill(drilldowns, "today_finished_or_del", row_detail)
            elif is_del_today and not was_open_today:
                delivery_kpis["total_delivered_today"] += 1
                _append_drill(drilldowns, "del_total_today", row_detail)

            if is_del_today:
                svc_summary[svc_key]["today_del"] += 1
                _append_drill(drilldowns, f"svc_{svc_slug}_today_del", row_detail)
                ast = advisor_stock.setdefault(adv_c, {"advisor": adv_c, "closing": 0, "job_completed": 0, "in_process": 0, "not_started": 0, "today_in": 0, "today_del": 0})
                ast["today_del"] += 1
                _append_drill(drilldowns, f"adv_stk_{adv_c}_today_del", row_detail)
                if jt == "Accident Work":
                    accident_box["delivered_today"] += 1
                    accident_box["ev_delivered_today" if fuel == "EV" else "ice_delivered_today"] += 1
                    _append_drill(drilldowns, "acc_delivered_today", row_detail)
                    _append_drill(drilldowns, "acc_ev_delivered_today" if fuel == "EV" else "acc_ice_delivered_today", row_detail)

            if is_in_today:
                ast = advisor_stock.setdefault(adv_c, {"advisor": adv_c, "closing": 0, "job_completed": 0, "in_process": 0, "not_started": 0, "today_in": 0, "today_del": 0})
                ast["today_in"] += 1
                _append_drill(drilldowns, f"adv_stk_{adv_c}_today_in", row_detail)

            if is_closing:
                closing[md_cat][stage_key] += 1
                closing[md_cat]["total"] += 1
                svc_summary[svc_key]["closing"] += 1
                _append_drill(drilldowns, f"svc_{svc_slug}_closing", row_detail)
                _append_drill(drilldowns, f"close_{md_cat}_{stage_key}", row_detail)
                _append_drill(drilldowns, f"close_{md_cat}_total", row_detail)
                _append_drill(drilldowns, f"close_all_{stage_key}", row_detail)
                _append_drill(drilldowns, "close_all_total", row_detail)

                jc_comp_d = normalize_date_iso(e.get("job_completed_at"))
                if stage_key == "job_completed" and (jc_comp_d == ref_end_iso or jc_iso == ref_end_iso):
                    delivery_kpis["newly_job_completed_waiting_today"] += 1
                    _append_drill(drilldowns, "today_newly_job_completed", row_detail)

                if jt == "Accident Work":
                    accident_box[stage_key] += 1
                    accident_box["closing_total"] += 1
                    accident_box["ev_closing" if fuel == "EV" else "ice_closing"] += 1
                    _append_drill(drilldowns, f"acc_{stage_key}", row_detail)
                    _append_drill(drilldowns, "acc_closing_total", row_detail)
                    _append_drill(drilldowns, "acc_ev_closing" if fuel == "EV" else "acc_ice_closing", row_detail)

                abkt = _age_bucket_7(age_days)
                aging_matrix[stage_key][abkt] += 1
                aging_matrix[stage_key]["total"] += 1
                aging_matrix["total"][abkt] += 1
                aging_matrix["total"]["total"] += 1
                _append_drill(drilldowns, f"age_{stage_key}_{abkt}", row_detail)
                _append_drill(drilldowns, f"age_{stage_key}_total", row_detail)
                _append_drill(drilldowns, f"age_total_{abkt}", row_detail)
                _append_drill(drilldowns, "age_total_total", row_detail)

                ast = advisor_stock.setdefault(adv_c, {"advisor": adv_c, "closing": 0, "job_completed": 0, "in_process": 0, "not_started": 0, "today_in": 0, "today_del": 0})
                ast["closing"] += 1
                ast[stage_key] += 1
                _append_drill(drilldowns, f"adv_stk_{adv_c}_{stage_key}", row_detail)
                _append_drill(drilldowns, f"adv_stk_{adv_c}_closing", row_detail)

    # Hourly 08:00 to 20:00 & Labour/Spares/Discount (lightweight single pass when permitted)
    hours_list = list(range(8, 20))
    hourly_in = {h: 0 for h in hours_list}
    hourly_del = {h: 0 for h in hours_list}
    hourly_in_today = {h: 0 for h in hours_list}
    hourly_del_today = {h: 0 for h in hours_list}
    hourly_active_days = set()
    rev = {
        "today": {"count": 0, "labour": 0.0, "spares": 0.0, "gross": 0.0, "labour_disc": 0.0, "spares_disc": 0.0, "header_disc": 0.0, "discount": 0.0, "grand_total": 0.0},
        "mtd": {"count": 0, "labour": 0.0, "spares": 0.0, "gross": 0.0, "labour_disc": 0.0, "spares_disc": 0.0, "header_disc": 0.0, "discount": 0.0, "grand_total": 0.0},
    }

    if include_hourly or include_revenue:
        hr_rev_rows = conn.execute(
            """
            SELECT jc_no, reg_no, frame_no, customer_name, mobile, mobile_1, model,
                   service_type, jc_status, jc_closed_time, delivery_date, inflow_date,
                   job_card_date, veh_in_time, veh_out_time,
                   advisor_name, technician_name, branch, resolved_branch,
                   invoiced_parts, invoiced_labour, parts_discount, labour_disc, header_disc,
                   COALESCE(has_s604, 0) AS has_s604, COALESCE(has_s904, 0) AS has_s904, has_s605, sheet_type
            FROM service_vehicles
            WHERE COALESCE(is_pdi, 0) = 0
              AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
              AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
              AND (COALESCE(has_s605, 0) = 1 OR sheet_type = 'S605'
                   OR COALESCE(has_s904, 0) = 1 OR TRIM(COALESCE(veh_in_time, '')) != ''
                   OR TRIM(COALESCE(jc_closed_time, '')) != '')
            """
        ).fetchall()
        for sr in hr_rev_rows:
            jc_iso = normalize_date_iso(sr["job_card_date"] or sr["inflow_date"])
            eff_br = resolve_branch_by_jc_or_staff(
                conn, sr["jc_no"], "advisor", sr["advisor_name"], jc_iso,
                fallback_branch=sr["resolved_branch"] or sr["branch"] or "",
            ) or _def_br_md
            if br_norm and eff_br.lower() != br_norm.lower():
                continue
            adv_c = _canon_staff_name(sr["advisor_name"], adv_cmap, fallback="Unassigned")
            if adv_scope_canon and adv_c.lower() != adv_scope_canon.lower():
                continue
            tech_c = _canon_staff_name(sr["technician_name"], tech_cmap, fallback="")
            sheet_tp = str(sr["sheet_type"] or "").strip().upper()
            has_s605 = bool(sr["has_s605"] or sheet_tp == "S605")
            del_iso, is_delivered = _resolve_sv_delivery_status(sr)
            fuel = _classify_fuel_type(sr["model"])
            jt = _workshop_job_bucket(sr["service_type"], fuel_type=fuel)
            md_cat = "EV" if fuel == "EV" else "ICE"

            row_detail = {
                "jc_no": str(sr["jc_no"] or "-"),
                "reg_no": str(sr["reg_no"] or sr["frame_no"] or "-"),
                "customer_name": str(sr["customer_name"] or "-"),
                "mobile": clean_mobile_str(sr["mobile_1"] or sr["mobile"]),
                "model": str(sr["model"] or "-"),
                "category": md_cat,
                "service_type": str(sr["service_type"] or jt),
                "branch": eff_br,
                "advisor": adv_c,
                "technician": tech_c or "-",
                "jc_date": jc_iso or "-",
                "delivery_date": del_iso or "-",
                "aging_days": 0,
                "status": "Delivered" if is_delivered else (str(sr["jc_status"] or "Open")),
            }

            if include_hourly:
                vin_dt = _parse_any_dt_safe(sr["veh_in_time"]) if (sr["has_s904"] or has_s605 or sheet_tp in ("S904", "S605")) else None
                if vin_dt:
                    vin_d_iso = vin_dt.strftime("%Y-%m-%d")
                    if from_date <= vin_d_iso <= to_date:
                        hourly_active_days.add(vin_d_iso)
                        if 8 <= vin_dt.hour < 20:
                            hourly_in[vin_dt.hour] += 1
                            _append_drill(drilldowns, f"hr_in_{vin_dt.hour:02d}", row_detail)
                            _append_drill(drilldowns, "hr_in_all", row_detail)
                    if vin_d_iso == ref_end_iso and 8 <= vin_dt.hour < 20:
                        hourly_in_today[vin_dt.hour] += 1
                        _append_drill(drilldowns, f"hr_in_today_{vin_dt.hour:02d}", row_detail)
                        _append_drill(drilldowns, "hr_in_today_all", row_detail)
                vout_dt = _parse_any_dt_safe(sr["veh_out_time"] or sr["jc_closed_time"]) if (has_s605 or is_delivered) else None
                if vout_dt:
                    vout_d_iso = vout_dt.strftime("%Y-%m-%d")
                    if from_date <= vout_d_iso <= to_date:
                        hourly_active_days.add(vout_d_iso)
                        if 8 <= vout_dt.hour < 20:
                            hourly_del[vout_dt.hour] += 1
                            _append_drill(drilldowns, f"hr_del_{vout_dt.hour:02d}", row_detail)
                            _append_drill(drilldowns, "hr_del_all", row_detail)
                    if vout_d_iso == ref_end_iso and 8 <= vout_dt.hour < 20:
                        hourly_del_today[vout_dt.hour] += 1
                        _append_drill(drilldowns, f"hr_del_today_{vout_dt.hour:02d}", row_detail)
                        _append_drill(drilldowns, "hr_del_today_all", row_detail)

            if include_revenue and has_s605 and del_iso:
                in_mtd = from_date <= del_iso <= to_date
                in_today = del_iso == ref_end_iso
                if in_mtd or in_today:
                    parts = float(sr["invoiced_parts"] or 0.0)
                    labour = float(sr["invoiced_labour"] or 0.0)
                    gross = round(parts + labour, 2)
                    pdisc = float(sr["parts_discount"] or 0.0)
                    ldisc = float(sr["labour_disc"] or 0.0)
                    hdisc = float(sr["header_disc"] or 0.0)
                    tot_disc = round(pdisc + ldisc + hdisc, 2)
                    net_grand = round(max(0.0, gross - tot_disc), 2)
                    for b_name, flag in (("today", in_today), ("mtd", in_mtd)):
                        if flag:
                            rb = rev[b_name]
                            rb["count"] += 1
                            rb["labour"] = round(rb["labour"] + labour, 2)
                            rb["spares"] = round(rb["spares"] + parts, 2)
                            rb["gross"] = round(rb["gross"] + gross, 2)
                            rb["labour_disc"] = round(rb["labour_disc"] + ldisc, 2)
                            rb["spares_disc"] = round(rb["spares_disc"] + pdisc, 2)
                            rb["header_disc"] = round(rb["header_disc"] + hdisc, 2)
                            rb["discount"] = round(rb["discount"] + tot_disc, 2)
                            rb["grand_total"] = round(rb["grand_total"] + net_grand, 2)
                    if in_today:
                        _append_drill(drilldowns, "rev_today_count", row_detail)
                    if in_mtd:
                        _append_drill(drilldowns, "rev_mtd_count", row_detail)

    # Grand totals: ICE + EV
    opening_grand = {k: sum(opening[c][k] for c in cats) for k in ("not_started", "in_process", "job_completed", "total", "delivered_today")}
    today_in_grand = {k: sum(today_in[c][k] for c in cats) for k in ("not_started", "in_process", "job_completed", "delivered_same_day", "total_in")}
    closing_grand = {k: sum(closing[c][k] for c in cats) for k in ("not_started", "in_process", "job_completed", "total")}
    delivery_kpis["same_day_pct"] = round(
        (delivery_kpis["same_day_delivered_today"] * 100.0 / delivery_kpis["today_in_total"]), 1
    ) if delivery_kpis["today_in_total"] else 0.0

    svc_rows_list = [svc_summary[k] for k, _ in svc_order]
    svc_grand = {
        "key": "ALL",
        "slug": "all",
        "label": "Grand Total (ICE + EV)",
        "opening": sum(r["opening"] for r in svc_rows_list),
        "today_in": sum(r["today_in"] for r in svc_rows_list),
        "today_del": sum(r["today_del"] for r in svc_rows_list),
        "mtd_in": sum(r["mtd_in"] for r in svc_rows_list),
        "mtd_del": sum(r["mtd_del"] for r in svc_rows_list),
        "closing": sum(r["closing"] for r in svc_rows_list),
    }

    # Hourly averages
    n_days = max(1, len(hourly_active_days))
    hourly_slots = []
    peak_in_slot = None
    peak_del_slot = None
    for hr in hours_list:
        lbl = f"{hr:02d}:00-{hr + 1:02d}:00"
        short_lbl = f"{hr if hr <= 12 else hr - 12}-{(hr + 1) if (hr + 1) <= 12 else (hr + 1) - 12} {'AM' if hr < 12 else 'PM'}"
        ic = hourly_in[hr]
        dc = hourly_del[hr]
        it_c = hourly_in_today[hr]
        dt_c = hourly_del_today[hr]
        slot_obj = {
            "hour": hr,
            "key": f"{hr:02d}",
            "label": lbl,
            "short_label": short_lbl,
            "today_in": it_c,
            "in_count": ic,
            "in_avg": round(ic / n_days, 1),
            "today_del": dt_c,
            "del_count": dc,
            "del_avg": round(dc / n_days, 1),
        }
        hourly_slots.append(slot_obj)
        if ic > 0 and (peak_in_slot is None or ic > peak_in_slot["in_count"]):
            peak_in_slot = slot_obj
        if dc > 0 and (peak_del_slot is None or dc > peak_del_slot["del_count"]):
            peak_del_slot = slot_obj

    return {
        "workshop_stock": {
            "categories": list(cats),
            "service_rows": svc_rows_list,
            "service_grand": svc_grand,
            "opening": opening,
            "opening_grand": opening_grand,
            "today_in": today_in,
            "today_in_grand": today_in_grand,
            "inflow_job_types": inflow_job_types,
            "closing": closing,
            "closing_grand": closing_grand,
            "delivery": delivery_kpis,
            "aging_matrix": aging_matrix,
            "accident_box": accident_box,
            "by_advisor": sorted(advisor_stock.values(), key=lambda x: (-x["closing"], -x["today_in"], x["advisor"])),
        },
        "hourly_avg": {
            "active_days": n_days,
            "total_today_in": sum(hourly_in_today.values()),
            "total_today_del": sum(hourly_del_today.values()),
            "total_in": sum(hourly_in.values()),
            "total_del": sum(hourly_del.values()),
            "total_in_avg": round(sum(hourly_in.values()) / n_days, 1),
            "total_del_avg": round(sum(hourly_del.values()) / n_days, 1),
            "peak_in": peak_in_slot,
            "peak_del": peak_del_slot,
            "slots": hourly_slots,
        },
        "revenue": rev,
        "drilldowns": drilldowns,
    }


def _compute_complaints_data(conn, from_date, to_date, branch_filter="", advisor_scope=""):
    """Compute separate PSF Complaints (with 0D/1D/2D/3D/4D+ Not Started & In Follow-up aging)
    and Service Follow-up Dissatisfied (Open / In Follow-up / Closed), with Advisor & Mechanic breakdown."""
    from db import get_dealer_default_branch
    _def_br_md, _has_brs_md = get_dealer_default_branch(conn)
    br_norm = (normalize_branch_label(branch_filter) if branch_filter else "") if _has_brs_md else ""
    ref_end_dt = parse_date_obj(to_date) or datetime.now().date()
    ref_end_iso = ref_end_dt.strftime("%Y-%m-%d")

    adv_cmap, _ = _build_staff_canon_map(conn, "advisors")
    tech_cmap, _ = _build_staff_canon_map(conn, "technicians")
    adv_scope_canon = _canon_staff_name(advisor_scope, adv_cmap, fallback=advisor_scope) if advisor_scope else ""

    drilldowns = {}
    age_cols = ("d0", "d1", "d2", "d3", "d4p", "total")

    def _empty_psf_sum():
        return {"total": 0, "not_started": 0, "in_followup": 0, "closed": 0, "pending": 0}

    psf_mtd = _empty_psf_sum()
    psf_till = _empty_psf_sum()
    psf_aging = {
        "not_started": {k: 0 for k in age_cols},
        "in_followup": {k: 0 for k in age_cols},
        "total_pending": {k: 0 for k in age_cols},
    }
    psf_by_adv = {}
    psf_by_tech = {}

    maps = _build_psf_vehicle_enrichment_maps(conn)
    psf_rows = conn.execute(
        """
        SELECT * FROM psf_cards
        ORDER BY id DESC
        """
    ).fetchall()

    for r in psf_rows:
        d = _enrich_psf_card_dict(dict(r), maps)
        br = normalize_branch_label(d.get("branch") or "") or ""
        if br_norm and br and br.lower() != br_norm.lower():
            continue
        adv = _canon_staff_name(d.get("original_advisor") or d.get("advisor_name"), adv_cmap, fallback="Unassigned")
        tech = _canon_staff_name(d.get("technician_name"), tech_cmap, fallback="Unassigned")
        if adv_scope_canon and adv.lower() != adv_scope_canon.lower():
            continue

        ref_iso = normalize_date_iso(d.get("psf_date") or d.get("delivery_date") or d.get("jc_date") or d.get("created_at"))
        if ref_iso and ref_iso < get_psf_cutoff_date(conn=conn):
            continue
        if ref_iso and ref_iso > ref_end_iso:
            continue
        in_mtd = bool(ref_iso and from_date <= ref_iso <= to_date)

        st_low = str(d.get("status") or "").strip().lower()
        adm_app_low = str(d.get("admin_approval_status") or "").strip().lower()
        is_closed = ("clos" in st_low) or ("resolv" in st_low) or ("complet" in st_low) or (adm_app_low == "approved")
        has_started = bool(str(d.get("first_followup_at") or "").strip()) or (st_low not in ("", "open"))
        bucket = "closed" if is_closed else ("in_followup" if has_started else "not_started")

        age_ref_dt = parse_date_obj(d.get("psf_date") or d.get("created_at")) or ref_end_dt
        age_days = max(0, (ref_end_dt - age_ref_dt).days)
        abkt = _psf_age_bucket_5(age_days)

        det = {
            "reg_no": str(d.get("reg_no") or d.get("frame_no") or "-"),
            "customer_name": str(d.get("customer_name") or "-"),
            "mobile": clean_mobile_str(d.get("mobile")),
            "model": str(d.get("model") or "-"),
            "branch": br or "-",
            "advisor": adv,
            "technician": tech,
            "date": ref_iso or "-",
            "aging_days": age_days,
            "status": str(d.get("status") or "Open"),
            "complaint": str(d.get("complaint_text") or "-"),
        }

        # Till Date summary
        psf_till["total"] += 1
        psf_till[bucket] += 1
        _append_drill(drilldowns, "psf_till_total", det)
        _append_drill(drilldowns, f"psf_till_{bucket}", det)
        if not is_closed:
            psf_till["pending"] += 1
            _append_drill(drilldowns, "psf_till_pending", det)
            # Pending Aging Matrix (1D/2D/In-followup/Not Started)
            psf_aging[bucket][abkt] += 1
            psf_aging[bucket]["total"] += 1
            psf_aging["total_pending"][abkt] += 1
            psf_aging["total_pending"]["total"] += 1
            _append_drill(drilldowns, f"psf_age_{bucket}_{abkt}", det)
            _append_drill(drilldowns, f"psf_age_{bucket}_total", det)
            _append_drill(drilldowns, f"psf_age_pending_{abkt}", det)
            _append_drill(drilldowns, "psf_age_pending_total", det)

        if in_mtd:
            psf_mtd["total"] += 1
            psf_mtd[bucket] += 1
            _append_drill(drilldowns, "psf_mtd_total", det)
            _append_drill(drilldowns, f"psf_mtd_{bucket}", det)
            if not is_closed:
                psf_mtd["pending"] += 1
                _append_drill(drilldowns, "psf_mtd_pending", det)

        for mp, pfx in ((psf_by_adv, "psf_adv"), (psf_by_tech, "psf_tech")):
            nm = adv if pfx == "psf_adv" else tech
            row_s = mp.setdefault(nm, {"name": nm, "today": 0, "total": 0, "not_started": 0, "in_followup": 0, "closed": 0, "pending": 0})
            row_s["total"] += 1
            row_s[bucket] += 1
            _append_drill(drilldowns, f"{pfx}_{nm}_total", det)
            _append_drill(drilldowns, f"{pfx}_{nm}_{bucket}", det)
            if ref_iso == ref_end_iso:
                row_s["today"] += 1
                _append_drill(drilldowns, f"{pfx}_{nm}_today", det)
            if not is_closed:
                row_s["pending"] += 1
                _append_drill(drilldowns, f"{pfx}_{nm}_pending", det)

    # 2. Service Follow-up Dissatisfied (from customers, excluding S702 PSF)
    sfu_mtd = {"total": 0, "open_not_started": 0, "in_followup": 0, "closed": 0}
    sfu_till = {"total": 0, "open_not_started": 0, "in_followup": 0, "closed": 0}
    sfu_by_adv = {}
    sfu_by_tech = {}

    dissat_rows = conn.execute(
        """
        SELECT id, reg_no, frame_no, customer_name, mobile_1, model, branch,
               prev_service_advisor, prev_service_technician, current_status,
               complaint_status, advisor_calling_status, advisor_calling_datetime,
               customer_complaints, dissatisfied_reason, complaint_datetime, f1_date, updated_at, psf_source
        FROM customers
        WHERE (LOWER(COALESCE(current_status, '')) LIKE '%dissatisfied%'
               OR LOWER(COALESCE(current_status, '')) LIKE '%complaint%'
               OR TRIM(COALESCE(customer_complaints, '')) != '')
          AND UPPER(TRIM(COALESCE(psf_source, ''))) != 'S702'
        """
    ).fetchall()

    for cr in dissat_rows:
        br = normalize_branch_label(cr["branch"] or "") or ""
        if br_norm and br and br.lower() != br_norm.lower():
            continue
        adv = _canon_staff_name(cr["prev_service_advisor"], adv_cmap, fallback="Unassigned")
        tech = _canon_staff_name(cr["prev_service_technician"], tech_cmap, fallback="Unassigned")
        if adv_scope_canon and adv.lower() != adv_scope_canon.lower():
            continue

        ref_iso = normalize_date_iso(cr["complaint_datetime"] or cr["f1_date"] or cr["updated_at"])
        if ref_iso and ref_iso > ref_end_iso:
            continue
        in_mtd = bool(ref_iso and from_date <= ref_iso <= to_date)

        comb = f"{cr['complaint_status'] or ''} {cr['current_status'] or ''}".strip().lower()
        is_closed = (
            any(tok in comb for tok in ("resolv", "clos", "complet", "service done", "drop", "not interested"))
            or bool(re.search(r"\bsatisfied\b", comb))
        )
        has_adv_call = bool(str(cr["advisor_calling_status"] or cr["advisor_calling_datetime"] or "").strip())
        bucket = "closed" if is_closed else ("in_followup" if has_adv_call else "open_not_started")

        age_ref_dt = parse_date_obj(ref_iso) or ref_end_dt
        age_days = max(0, (ref_end_dt - age_ref_dt).days)
        det = {
            "reg_no": str(cr["reg_no"] or cr["frame_no"] or "-"),
            "customer_name": str(cr["customer_name"] or "-"),
            "mobile": clean_mobile_str(cr["mobile_1"]),
            "model": str(cr["model"] or "-"),
            "branch": br or "-",
            "advisor": adv,
            "technician": tech,
            "date": ref_iso or "-",
            "aging_days": age_days,
            "status": str(cr["complaint_status"] or cr["current_status"] or "Dissatisfied"),
            "complaint": str(cr["customer_complaints"] or cr["dissatisfied_reason"] or "-"),
        }

        sfu_till["total"] += 1
        sfu_till[bucket] += 1
        _append_drill(drilldowns, "sfu_till_total", det)
        _append_drill(drilldowns, f"sfu_till_{bucket}", det)
        if in_mtd:
            sfu_mtd["total"] += 1
            sfu_mtd[bucket] += 1
            _append_drill(drilldowns, "sfu_mtd_total", det)
            _append_drill(drilldowns, f"sfu_mtd_{bucket}", det)

        for mp, pfx in ((sfu_by_adv, "sfu_adv"), (sfu_by_tech, "sfu_tech")):
            nm = adv if pfx == "sfu_adv" else tech
            row_s = mp.setdefault(nm, {"name": nm, "today": 0, "total": 0, "open_not_started": 0, "in_followup": 0, "closed": 0, "pending": 0})
            row_s["total"] += 1
            row_s[bucket] += 1
            _append_drill(drilldowns, f"{pfx}_{nm}_total", det)
            _append_drill(drilldowns, f"{pfx}_{nm}_{bucket}", det)
            if ref_iso == ref_end_iso:
                row_s["today"] += 1
                _append_drill(drilldowns, f"{pfx}_{nm}_today", det)
            if not is_closed:
                row_s["pending"] += 1
                _append_drill(drilldowns, f"{pfx}_{nm}_pending", det)

    return {
        "psf": {
            "mtd": psf_mtd,
            "till": psf_till,
            "aging": psf_aging,
            "by_advisor": sorted(psf_by_adv.values(), key=lambda x: (-x["pending"], -x["total"], x["name"])),
            "by_technician": sorted(psf_by_tech.values(), key=lambda x: (-x["pending"], -x["total"], x["name"])),
        },
        "service_dissatisfied": {
            "mtd": sfu_mtd,
            "till": sfu_till,
            "by_advisor": sorted(sfu_by_adv.values(), key=lambda x: (-x["pending"], -x["total"], x["name"])),
            "by_technician": sorted(sfu_by_tech.values(), key=lambda x: (-x["pending"], -x["total"], x["name"])),
        },
        "drilldowns": drilldowns,
    }


def _compute_cce_followup_and_appts(conn, from_date, to_date, branch_filter=""):
    """Compute CCE Fresh vs Previous Follow-ups, Pending, Appointment Creation, Conversion,
    Exact Same-Day Arrivals, Dropped %, and Not Contacted % with clickable lists."""
    from db import get_dealer_default_branch
    _def_br_md, _has_brs_md = get_dealer_default_branch(conn)
    br_norm = (normalize_branch_label(branch_filter) if branch_filter else "") if _has_brs_md else ""
    ref_end_iso = normalize_date_iso(to_date) or datetime.now().strftime("%Y-%m-%d")
    cce_cmap, cce_info = _build_staff_canon_map(conn, "cces")

    drilldowns = {}
    cce_map = {}

    def _ensure_cce(cn, br=""):
        if cn not in cce_map:
            cce_map[cn] = {
                "cce_name": cn,
                "branch": br or (cce_info.get(cn.lower()) or {}).get("branch") or "",
                "fresh_today": 0,
                "prev_today": 0,
                "spoke_today": 0,
                "fu_total_period": 0,
                "not_contacted_period": 0,
                "contacted_period": 0,
                "mtd_allocated": 0,
                "mtd_followed": 0,
                "mtd_pending": 0,
                "old_pending": 0,
                "today_due_pending": 0,
                "pending_today": 0,
                "appt_created_today": 0,
                "appt_created_period": 0,
                "appt_created_till": 0,
                "resched_today": 0,
                "commitment_today": 0,
                "appt_open_today": 0,
                "appt_arrived_today": 0,
                "appt_arrived_period": 0,
                "exact_same_day_period": 0,
                "appt_dropped_period": 0,
                "appt_pending_now": 0,
                "creation_pct": 0.0,
                "not_contacted_pct": 0.0,
                "conversion_pct": 0.0,
                "same_day_pct": 0.0,
                "drop_pct": 0.0,
            }
        return cce_map[cn]

    for ci in cce_info.values():
        ci_br = normalize_branch_label(ci.get("branch") or "") if ci.get("branch") else ""
        if br_norm and ci_br and ci_br.lower() != br_norm.lower():
            continue
        _ensure_cce(ci["name"], ci_br)

    # 1. Follow-up activity logs in [from_date, to_date]
    logs = conn.execute(
        """
        SELECT l.id, l.customer_id, l.cce_name, l.actor_name, l.actor_role, l.action_type,
               l.from_stage, l.to_stage, l.followup_status, l.contacted_status,
               l.event_timestamp, l.event_date, l.remarks,
               c.reg_no, c.frame_no, c.customer_name, c.mobile_1, c.model, c.service_type, c.branch AS cust_branch
        FROM followup_activity_logs l
        LEFT JOIN customers c ON c.id = l.customer_id
        WHERE l.event_date >= ? AND l.event_date <= ?
        ORDER BY l.event_timestamp ASC, l.id ASC
        """,
        (from_date, to_date),
    ).fetchall()

    seen_log_cust_day = set()
    for lr in logs:
        d = dict(lr)
        if str(d.get("actor_role") or "").strip().lower() in ("system", "super_admin", "admin", "uploader"):
            continue
        act_low = str(d.get("action_type") or "").strip().lower()
        if act_low == "cherry_pick_blocked":
            continue
        cls = _classify_cce_hourly_log(d)
        if not cls:
            continue

        raw_actor = str(d.get("actor_name") or "").strip()
        raw_cce = str(d.get("cce_name") or "").strip()
        if raw_cce and raw_cce.lower() in cce_cmap:
            cn = cce_cmap[raw_cce.lower()]
        elif raw_actor and raw_actor.lower() in cce_cmap:
            cn = cce_cmap[raw_actor.lower()]
        else:
            continue
        if not cn or cn.lower() not in cce_info:
            continue
        cce_br = normalize_branch_label((cce_info.get(cn.lower()) or {}).get("branch") or d.get("cust_branch") or "")
        if br_norm and cce_br and cce_br.lower() != br_norm.lower():
            continue

        ent = _ensure_cce(cn, cce_br)
        ev_d = normalize_date_iso(d.get("event_date") or d.get("event_timestamp"))
        det = {
            "reg_no": str(d.get("reg_no") or d.get("frame_no") or "-"),
            "customer_name": str(d.get("customer_name") or "-"),
            "mobile": clean_mobile_str(d.get("mobile_1")),
            "model": str(d.get("model") or "-"),
            "branch": cce_br or "-",
            "cce": cn,
            "date": ev_d or "-",
            "status": str(d.get("to_stage") or d.get("contacted_status") or d.get("followup_status") or "-"),
            "remarks": str(d.get("remarks") or ""),
        }

        ent["fu_total_period"] += 1
        _append_drill(drilldowns, f"cce_fu_{cn}_total", det)
        _append_drill(drilldowns, "cce_fu_all_total", det)
        if not cls["is_connected"]:
            ent["not_contacted_period"] += 1
            _append_drill(drilldowns, f"cce_fu_{cn}_nc", det)
            _append_drill(drilldowns, "cce_fu_all_nc", det)
        else:
            ent["contacted_period"] += 1

        if ev_d == ref_end_iso:
            cid_k = (d.get("customer_id"), cn, cls["bucket"])
            if cid_k not in seen_log_cust_day:
                seen_log_cust_day.add(cid_k)
                ent["spoke_today"] += 1
                _append_drill(drilldowns, f"cce_spoke_today_{cn}", det)
                _append_drill(drilldowns, "cce_spoke_today_all", det)
                if cls["bucket"] == "new":
                    ent["fresh_today"] += 1
                    _append_drill(drilldowns, f"cce_fresh_today_{cn}", det)
                    _append_drill(drilldowns, "cce_fresh_today_all", det)
                else:
                    ent["prev_today"] += 1
                    _append_drill(drilldowns, f"cce_prev_today_{cn}", det)
                    _append_drill(drilldowns, "cce_prev_today_all", det)

    # 2. Customers table for Pending Follow-up Today & Appointment Funnel (Created, Conversion, Exact Same-Day, Dropped)
    cust_rows = conn.execute(
        """
        SELECT id, reg_no, frame_no, customer_name, mobile_1, model, branch, cce_name, service_type,
               service_due_date, uploaded_at, created_at, current_status, contacted_status, f1_date,
               cb1_date, cb1_actual, cb2_date, cb2_actual, cb3_date, cb3_actual,
               f2_due, f2_actual, f3_due, f3_actual,
               appointment_date, first_appointment_date, first_appt_created_at, appointment_calling_date,
               resched_1_date, resched_1_calling_date, resched_2_date, resched_2_calling_date, reentry_due_date,
               actual_service_date, dropped_reason, appointment_not_done_reason
        FROM customers
        """
    ).fetchall()

    for cr in cust_rows:
        br = normalize_branch_label(cr["branch"] or "") or ""
        if br_norm and br and br.lower() != br_norm.lower():
            continue
        cn = _canon_staff_name(cr["cce_name"], cce_cmap, fallback="")
        if not cn or cn.lower() not in cce_info:
            continue
        ent = _ensure_cce(cn, br)
        st_l = str(cr["current_status"] or "").strip().lower()

        det_c = {
            "reg_no": str(cr["reg_no"] or cr["frame_no"] or "-"),
            "customer_name": str(cr["customer_name"] or "-"),
            "mobile": clean_mobile_str(cr["mobile_1"]),
            "model": str(cr["model"] or "-"),
            "branch": br or "-",
            "cce": cn,
            "date": normalize_date_iso(cr["appointment_date"] or cr["service_due_date"]) or "-",
            "status": str(cr["current_status"] or "Follow-up Not Started"),
            "remarks": str(cr["dropped_reason"] or cr["appointment_not_done_reason"] or ""),
        }

        # Monthly Allocation (MTD): Allocated / Followed / Pending (within [from_date, to_date])
        due_iso = normalize_date_iso(cr["service_due_date"])
        up_iso = normalize_date_iso(cr["uploaded_at"] or cr["created_at"])
        in_mtd_alloc = bool((due_iso and from_date <= due_iso <= to_date) or (not due_iso and up_iso and from_date <= up_iso <= to_date))
        is_closed = any(tok in st_l for tok in CLOSED_OR_DONE_STATUS_TOKENS) or ("dissatisfied" in st_l) or ("local service" in st_l) or ("other dealer" in st_l) or st_l == "deferred - within 90 days"
        if in_mtd_alloc:
            ent["mtd_allocated"] += 1
            _append_drill(drilldowns, f"cce_mtd_alloc_{cn}", det_c)
            _append_drill(drilldowns, "cce_mtd_alloc_all", det_c)
            has_fu_started_m = bool(str(cr["f1_date"] or "").strip()) or st_l not in ("", "pending", "not started", "follow-up not started") or is_closed
            if has_fu_started_m:
                ent["mtd_followed"] += 1
                _append_drill(drilldowns, f"cce_mtd_followed_{cn}", det_c)
                _append_drill(drilldowns, "cce_mtd_followed_all", det_c)
            else:
                ent["mtd_pending"] += 1
                _append_drill(drilldowns, f"cce_mtd_pend_{cn}", det_c)
                _append_drill(drilldowns, "cce_mtd_pend_all", det_c)

        # Remaining Pending Today: only count dated dues (never dump blank-due-date backlog into Today Pending)
        if not is_closed:
            if st_l in ("", "pending", "not started", "follow-up not started"):
                if due_iso and due_iso <= ref_end_iso:
                    ent["pending_today"] += 1
                    _append_drill(drilldowns, f"cce_pend_{cn}", det_c)
                    _append_drill(drilldowns, "cce_pend_all", det_c)
                    if due_iso < ref_end_iso:
                        ent["old_pending"] += 1
                        _append_drill(drilldowns, f"cce_old_pend_{cn}", det_c)
                        _append_drill(drilldowns, "cce_old_pend_all", det_c)
                    else:
                        ent["today_due_pending"] += 1
                        _append_drill(drilldowns, f"cce_today_pend_{cn}", det_c)
                        _append_drill(drilldowns, "cce_today_pend_all", det_c)
            else:
                due_dates_active = [
                    normalize_date_iso(cr[dc])
                    for dc, ac in (("cb1_date", "cb1_actual"), ("cb2_date", "cb2_actual"), ("cb3_date", "cb3_actual"), ("f2_due", "f2_actual"), ("f3_due", "f3_actual"))
                    if normalize_date_iso(cr[dc]) and normalize_date_iso(cr[dc]) <= ref_end_iso and not str(cr[ac] or "").strip()
                ]
                if due_dates_active:
                    ent["pending_today"] += 1
                    _append_drill(drilldowns, f"cce_pend_{cn}", det_c)
                    _append_drill(drilldowns, "cce_pend_all", det_c)
                    if min(due_dates_active) < ref_end_iso:
                        ent["old_pending"] += 1
                        _append_drill(drilldowns, f"cce_old_pend_{cn}", det_c)
                        _append_drill(drilldowns, "cce_old_pend_all", det_c)
                    else:
                        ent["today_due_pending"] += 1
                        _append_drill(drilldowns, f"cce_today_pend_{cn}", det_c)
                        _append_drill(drilldowns, "cce_today_pend_all", det_c)

        # Appointment tracking
        has_appt = any(
            str(cr[col] or "").strip()
            for col in ("first_appointment_date", "appointment_date", "resched_1_date", "resched_2_date", "reentry_due_date")
        ) or ("appointment" in st_l or "resched" in st_l or "re-entry" in st_l or "re entry" in st_l)
        if not has_appt:
            continue

        created_iso = normalize_date_iso(cr["first_appt_created_at"] or cr["appointment_calling_date"] or cr["f1_date"])
        is_drop_appt = any(tok in st_l for tok in ("dropped", "cancel", "not interested", "blacklisted"))
        conv_kind, _, act_d = _classify_cce_service_conversion(cr)
        is_arrived = conv_kind in ("exact_first", "exact_resched", "shifted_appt") or ("service done" in st_l and not is_drop_appt and "without" not in st_l)
        is_exact_sd = conv_kind in ("exact_first", "exact_resched")

        ent["appt_created_till"] += 1
        _append_drill(drilldowns, f"appt_till_{cn}", det_c)
        _append_drill(drilldowns, "appt_till_all", det_c)

        if created_iso == ref_end_iso:
            ent["appt_created_today"] += 1
            _append_drill(drilldowns, f"appt_today_{cn}", det_c)
            _append_drill(drilldowns, "appt_today_all", det_c)

        rs1_call_iso = normalize_date_iso(cr["resched_1_calling_date"])
        rs2_call_iso = normalize_date_iso(cr["resched_2_calling_date"])
        if ref_end_iso in (rs1_call_iso, rs2_call_iso):
            ent["resched_today"] += 1
            _append_drill(drilldowns, f"appt_resched_today_{cn}", det_c)
            _append_drill(drilldowns, "appt_resched_today_all", det_c)

        sched_iso = normalize_date_iso(cr["resched_2_date"] or cr["resched_1_date"] or cr["reentry_due_date"] or cr["appointment_date"] or cr["first_appointment_date"])
        if sched_iso == ref_end_iso and not is_drop_appt:
            ent["commitment_today"] += 1
            _append_drill(drilldowns, f"appt_commit_today_{cn}", det_c)
            _append_drill(drilldowns, "appt_commit_today_all", det_c)

        if not is_arrived and not is_drop_appt and "service done" not in st_l and (sched_iso == ref_end_iso or "appointment" in st_l or "resched" in st_l):
            if sched_iso == ref_end_iso:
                ent["appt_open_today"] += 1
                _append_drill(drilldowns, f"appt_open_today_{cn}", det_c)
                _append_drill(drilldowns, "appt_open_today_all", det_c)

        act_iso = normalize_date_iso(act_d or cr["actual_service_date"])
        if is_arrived and act_iso == ref_end_iso:
            ent["appt_arrived_today"] += 1
            _append_drill(drilldowns, f"appt_arr_today_{cn}", det_c)
            _append_drill(drilldowns, "appt_arr_today_all", det_c)
        in_period = (created_iso and from_date <= created_iso <= to_date) or (not created_iso and sched_iso and from_date <= sched_iso <= to_date)
        if in_period:
            ent["appt_created_period"] += 1
            _append_drill(drilldowns, f"appt_period_{cn}", det_c)
            _append_drill(drilldowns, "appt_period_all", det_c)
            if is_arrived:
                ent["appt_arrived_period"] += 1
                _append_drill(drilldowns, f"appt_arr_{cn}", det_c)
                _append_drill(drilldowns, "appt_arr_all", det_c)
            if is_exact_sd:
                ent["exact_same_day_period"] += 1
                _append_drill(drilldowns, f"appt_exact_{cn}", det_c)
                _append_drill(drilldowns, "appt_exact_all", det_c)
            if is_drop_appt:
                ent["appt_dropped_period"] += 1
                _append_drill(drilldowns, f"appt_drop_{cn}", det_c)
                _append_drill(drilldowns, "appt_drop_all", det_c)

        if not is_arrived and not is_drop_appt and "service done" not in st_l:
            ent["appt_pending_now"] += 1
            _append_drill(drilldowns, f"appt_pend_{cn}", det_c)
            _append_drill(drilldowns, "appt_pend_all", det_c)

    # Calculate per-CCE percentages cleanly
    rows_out = []
    for ent in cce_map.values():
        ft = ent["fu_total_period"]
        ac = ent["appt_created_period"]
        ent["not_contacted_pct"] = round(ent["not_contacted_period"] * 100.0 / ft, 1) if ft else 0.0
        ent["creation_pct"] = round(ac * 100.0 / ft, 1) if ft else 0.0
        ent["conversion_pct"] = round(ent["appt_arrived_period"] * 100.0 / ac, 1) if ac else 0.0
        ent["same_day_pct"] = round(ent["exact_same_day_period"] * 100.0 / ac, 1) if ac else 0.0
        ent["drop_pct"] = round(ent["appt_dropped_period"] * 100.0 / ac, 1) if ac else 0.0
        rows_out.append(ent)

    rows_out.sort(key=lambda x: (-x["appt_created_period"], -(x["fresh_today"] + x["prev_today"]), x["cce_name"]))

    tot = {
        "fresh_today": sum(r["fresh_today"] for r in rows_out),
        "prev_today": sum(r["prev_today"] for r in rows_out),
        "spoke_today": sum(r["spoke_today"] for r in rows_out),
        "fu_total_period": sum(r["fu_total_period"] for r in rows_out),
        "not_contacted_period": sum(r["not_contacted_period"] for r in rows_out),
        "contacted_period": sum(r["contacted_period"] for r in rows_out),
        "mtd_allocated": sum(r["mtd_allocated"] for r in rows_out),
        "mtd_followed": sum(r["mtd_followed"] for r in rows_out),
        "mtd_pending": sum(r["mtd_pending"] for r in rows_out),
        "old_pending": sum(r["old_pending"] for r in rows_out),
        "today_due_pending": sum(r["today_due_pending"] for r in rows_out),
        "pending_today": sum(r["pending_today"] for r in rows_out),
        "appt_created_today": sum(r["appt_created_today"] for r in rows_out),
        "appt_created_period": sum(r["appt_created_period"] for r in rows_out),
        "appt_created_till": sum(r["appt_created_till"] for r in rows_out),
        "resched_today": sum(r["resched_today"] for r in rows_out),
        "commitment_today": sum(r["commitment_today"] for r in rows_out),
        "appt_open_today": sum(r["appt_open_today"] for r in rows_out),
        "appt_arrived_today": sum(r["appt_arrived_today"] for r in rows_out),
        "appt_arrived_period": sum(r["appt_arrived_period"] for r in rows_out),
        "exact_same_day_period": sum(r["exact_same_day_period"] for r in rows_out),
        "appt_dropped_period": sum(r["appt_dropped_period"] for r in rows_out),
        "appt_pending_now": sum(r["appt_pending_now"] for r in rows_out),
    }
    tot["not_contacted_pct"] = round(tot["not_contacted_period"] * 100.0 / tot["fu_total_period"], 1) if tot["fu_total_period"] else 0.0
    tot["creation_pct"] = round(tot["appt_created_period"] * 100.0 / tot["fu_total_period"], 1) if tot["fu_total_period"] else 0.0
    tot["conversion_pct"] = round(tot["appt_arrived_period"] * 100.0 / tot["appt_created_period"], 1) if tot["appt_created_period"] else 0.0
    tot["same_day_pct"] = round(tot["exact_same_day_period"] * 100.0 / tot["appt_created_period"], 1) if tot["appt_created_period"] else 0.0
    tot["drop_pct"] = round(tot["appt_dropped_period"] * 100.0 / tot["appt_created_period"], 1) if tot["appt_created_period"] else 0.0

    return {"totals": tot, "by_cce": rows_out, "drilldowns": drilldowns}


@md_dashboard_bp.route("/md_dashboard", methods=["GET"])
def md_dashboard_page():
    """Dedicated clean Executive / MD Live Dashboard + TV View page."""
    init_db()
    with db_session() as conn:
        perm = _resolve_md_permissions(conn)
    if not perm.get("authenticated"):
        return redirect("/")
    if not perm.get("allowed"):
        return (
            "<div style='font-family:Segoe UI,sans-serif;max-width:520px;margin:70px auto;padding:24px;border:1px solid #fecaca;background:#fff1f2;color:#991b1b;border-radius:12px;text-align:center;'>"
            "<h2 style='margin:0 0 8px 0;'>Access Restricted</h2>"
            "<p style='margin:0 0 16px 0;'>You do not have permission to view the MD Executive Live Dashboard. Contact Super Admin.</p>"
            "<a href='/followup_dashboard' style='display:inline-block;padding:8px 16px;background:#1e3a8a;color:#fff;border-radius:6px;text-decoration:none;font-weight:700;'>Back to Portal</a>"
            "</div>"
        ), 403
    return render_template("md_dashboard.html")


@md_dashboard_bp.route("/api/md_dashboard", methods=["GET"])
def api_md_dashboard_data():
    """Single batched endpoint returning strictly permitted MD Live Dashboard sections & drilldowns."""
    init_db()
    with db_session() as conn:
        perm = _resolve_md_permissions(conn)
        if not perm.get("authenticated"):
            return jsonify({"status": "error", "message": "Authentication required!"}), 401
        if not perm.get("allowed"):
            return jsonify({"status": "error", "message": "Access denied for MD Executive Dashboard!"}), 403

        today_iso = datetime.now().strftime("%Y-%m-%d")
        from_date = normalize_date_iso(str(request.args.get("from_date") or "").strip()) or f"{today_iso[:7]}-01"
        to_date = normalize_date_iso(str(request.args.get("to_date") or "").strip()) or today_iso
        if from_date > to_date:
            from_date, to_date = to_date, from_date
        branch_filter = str(request.args.get("branch") or "").strip()
        adv_scope = perm.get("advisor_scope") or ""
        secs = perm["sections"]
        force_refresh = str(request.args.get("refresh") or "") == "1"

        cache_k = (
            perm["role"],
            adv_scope.lower(),
            from_date,
            to_date,
            normalize_branch_label(branch_filter).lower() if branch_filter else "",
            tuple(sorted((k, bool(v)) for k, v in secs.items())),
        )
        now_mono = _t_cache.monotonic()
        if _MD_DASHBOARD_TTL > 0 and not force_refresh:
            cached = _MD_DASHBOARD_CACHE.get(cache_k)
            if cached and (now_mono - cached[0]) < _MD_DASHBOARD_TTL:
                return jsonify(cached[1])

        merged_drilldowns = {}
        payload = {
            "status": "success",
            "generated_at": datetime.now().strftime("%Y-%m-%d %I:%M:%S %p"),
            "from_date": from_date,
            "to_date": to_date,
            "today_iso": today_iso,
            "branch": normalize_branch_label(branch_filter) if branch_filter else "All Branches",
            "viewer": {
                "role": perm["role"],
                "name": perm["user_name"],
                "is_advisor_only": perm["is_advisor_only"],
                "tv_mode": perm["tv_mode"],
                "sections": secs,
            },
        }

        if secs["workshop_stock"] or secs["hourly_avg"] or secs["revenue_labour"]:
            ws_res = _compute_workshop_and_revenue(
                conn,
                from_date=from_date,
                to_date=to_date,
                branch_filter=branch_filter,
                advisor_scope=adv_scope,
                include_stock=secs["workshop_stock"],
                include_hourly=secs["hourly_avg"],
                include_revenue=secs["revenue_labour"],
            )
            if secs["workshop_stock"]:
                payload["workshop_stock"] = ws_res["workshop_stock"]
            if secs["hourly_avg"]:
                payload["hourly_avg"] = ws_res["hourly_avg"]
            if secs["revenue_labour"]:
                payload["revenue"] = ws_res["revenue"]
            merged_drilldowns.update(ws_res["drilldowns"])

        if secs["complaints"]:
            cmp_res = _compute_complaints_data(
                conn,
                from_date=from_date,
                to_date=to_date,
                branch_filter=branch_filter,
                advisor_scope=adv_scope,
            )
            payload["complaints"] = {
                "psf": cmp_res["psf"],
                "service_dissatisfied": cmp_res["service_dissatisfied"],
            }
            merged_drilldowns.update(cmp_res["drilldowns"])

        if secs["cce_appt"]:
            cce_res = _compute_cce_followup_and_appts(
                conn,
                from_date=from_date,
                to_date=to_date,
                branch_filter=branch_filter,
            )
            payload["cce_followup"] = {
                "totals": cce_res["totals"],
                "by_cce": cce_res["by_cce"],
            }
            merged_drilldowns.update(cce_res["drilldowns"])

        amc_res = _compute_amc_summary(
            conn,
            from_date=from_date,
            to_date=to_date,
            today_iso=today_iso,
            branch_filter=branch_filter,
            advisor_scope=adv_scope,
        )
        payload["amc_summary"] = amc_res["amc_summary"]
        merged_drilldowns.update(amc_res["drilldowns"])

        payload["drilldowns"] = merged_drilldowns
        if _MD_DASHBOARD_TTL > 0:
            _MD_DASHBOARD_CACHE[cache_k] = (now_mono, payload)
        return jsonify(payload)


def _amc_model_bucket(model_desc, amc_desc):
    s = f"{model_desc or ''} {amc_desc or ''}".lower()
    if "orbiter" in s:
        return "Orbiter"
    if "iqube" in s:
        return "iQube"
    if "xl 100" in s or "xl100" in s or "moped" in s:
        return "XL 100"
    if "jupiter" in s:
        return "Jupiter"
    if "scoot" in s or "ntorq" in s or "zest" in s or "pep" in s or "wego" in s:
        return "Scooter"
    if any(k in s for k in ("raider", "apache", "ronin", "radeon", "sport", "star", "motorcycle")):
        return "Raider/MC"
    return "Other"


def _compute_amc_summary(conn, from_date, to_date, today_iso, branch_filter="", advisor_scope=""):
    """Compute Advisor-wise x Model-wise AMC Sales (MTD + Today) with clickable drilldowns."""
    model_cols = ["iQube", "Orbiter", "XL 100", "Jupiter", "Scooter", "Raider/MC", "Other"]
    rows = conn.execute(
        """
        SELECT frame_no, amc_invoice_no, amc_invoice_date, customer_name, contact_no,
               model_desc, amc_description, amc_tot_amt, valid_till, branch, advisor_name,
               entitled_services, paid_availed_since_amc, remaining_services
        FROM amc_contracts
        WHERE amc_invoice_date >= ? AND amc_invoice_date <= ?
        ORDER BY amc_invoice_date DESC, id DESC
        """,
        (from_date, to_date),
    ).fetchall()

    br_f = normalize_branch_label(branch_filter) if branch_filter else ""
    adv_f = str(advisor_scope or "").strip().lower()
    by_adv = {}
    drilldowns = {"amc_all_total": [], "amc_today_total": [], "amc_rn_total": [], "amc_pcp_total": []}
    today_cnt = 0
    today_amt = 0.0
    mtd_cnt = 0
    mtd_amt = 0.0
    rn_cnt = 0
    pcp_cnt = 0

    for r in rows:
        br = normalize_branch_label(r["branch"] or "") or str(r["branch"] or "").strip()
        if br_f and br.lower() != br_f.lower():
            continue
        adv = str(r["advisor_name"] or "").strip() or "Unassigned"
        if adv_f and adv.lower() != adv_f:
            continue
        mb = _amc_model_bucket(r["model_desc"], r["amc_description"])
        amt = float(r["amc_tot_amt"] or 0.0)
        inv_d = str(r["amc_invoice_date"] or "")
        item = {
            "reg_no": r["frame_no"],
            "jc_no": r["amc_invoice_no"],
            "customer_name": r["customer_name"],
            "mobile": r["contact_no"],
            "model": r["model_desc"],
            "service_type": r["amc_description"],
            "branch": br,
            "advisor": adv,
            "tech": f"Ent:{r['entitled_services']} Avl:{r['paid_availed_since_amc']} Rem:{r['remaining_services']}",
            "jc_date": inv_d,
            "del_date": r["valid_till"] or "",
            "age_days": 0,
            "status": f"Rs.{amt:.0f}",
        }
        mtd_cnt += 1
        mtd_amt += amt
        drilldowns["amc_all_total"].append(item)
        if inv_d == today_iso:
            today_cnt += 1
            today_amt += amt
            drilldowns["amc_today_total"].append(item)
        if br.lower() == "rathinam nagar":
            rn_cnt += 1
            drilldowns["amc_rn_total"].append(item)
        elif br.lower() == "palanichettipatti":
            pcp_cnt += 1
            drilldowns["amc_pcp_total"].append(item)

        ent = by_adv.setdefault(adv, {
            "advisor": adv,
            "branch": br,
            "total": 0,
            "amount": 0.0,
            "models": {m: 0 for m in model_cols},
        })
        ent["total"] += 1
        ent["amount"] = round(ent["amount"] + amt, 2)
        ent["models"][mb] = ent["models"].get(mb, 0) + 1
        drilldowns.setdefault(f"amc_adv_{adv}_total", []).append(item)
        drilldowns.setdefault(f"amc_adv_{adv}_{mb}", []).append(item)

    adv_list = sorted(by_adv.values(), key=lambda x: (-x["total"], x["advisor"]))
    return {
        "amc_summary": {
            "today_count": today_cnt,
            "today_amt": round(today_amt, 2),
            "month_count": mtd_cnt,
            "month_amt": round(mtd_amt, 2),
            "rn_count": rn_cnt,
            "pcp_count": pcp_cnt,
            "model_cols": model_cols,
            "by_advisor": adv_list,
        },
        "drilldowns": drilldowns,
    }
