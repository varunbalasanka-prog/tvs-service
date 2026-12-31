import csv
from datetime import datetime, timedelta
import hashlib
import io
import json
import os
import re
import threading
import time
from urllib.parse import quote
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from flask import Blueprint, Response, jsonify, render_template, request, session
from paths import BASE_DIR
from service_schedule import build_first_service_message, get_model_schedule

from security import customer_link_sig
from db import (
    ALL_TIME_SLOTS,
    BRANCH_LOCATIONS,
    MASTER_TVS_MODELS,
    PSF_COMPLAINT_CUTOFF_DATE,
    get_psf_cutoff_date,
    STOCK_CUTOFF_DATE,
    SUPER_ADMIN_WHATSAPP,
    audit_and_reverse_same_day_misuse,
    auto_pick_technician_pair,
    auto_revert_expired_temp_cce,
    backfill_missing_customer_service_details,
    build_pd_duty_sig,
    build_sv_latest_date_map,
    build_sv_latest_details_map,
    clean_mobile_str,
    clean_vehicle_id,
    compose_pickup_otp_messages,
    compute_earliest_drop_dt,
    compute_service_gap_info,
    compute_vehicle_age_info,
    create_cce_overtake_alert,
    customer_row_to_sheet_dict,
    db_session,
    derive_customer_stage,
    detect_request_device_type,
    ensure_one_time_dup_cleanup,
    ensure_psf_refollowup_table,
    estimate_pd_trip_minutes,
    evaluate_call_timing_and_classify,
    extract_coords_from_location,
    extract_customer_mobiles,
    extract_date_and_slot_12h,
    extract_tech_contacts,
    find_sibling_customer_with_active_appointment,
    filter_sunday_slots,
    format_commitment_window,
    format_date_iso,
    format_time_12h,
    generate_4digit_otp,
    get_advisor_mobile_mapping,
    get_amc_service_master_list,
    get_booked_slots_for_date,
    get_cce_mobile_mapping,
    get_customer_by_ref,
    get_dealer_sunday_policy,
    get_dynamic_super_admin_whatsapp,
    get_effective_user_permissions,
    get_existing_pickup_row,
    ROLE_DEFAULT_FEATURE_PERMS,
    user_has_feature_perm,
    get_pd_charge_config,
    get_place_display_for_location,
    get_service_category,
    get_tech_mobile_lookup,
    has_followup_started,
    haversine_km,
    init_db,
    is_customer_within_90d_hold,
    is_not_contactable_token,
    is_sunday_date,
    is_valid_location_link,
    log_followup_transition,
    now_ist_str,
    log_misuse_event,
    log_security_tamper,
    log_sync_event,
    normalize_branch_label,
    normalize_date_iso,
    normalize_master_vehicle_model,
    parse_date_obj,
    pd_slot_transaction,
    today_ist_date,
    reject_with_misuse_log,
    validate_pd_schedule_slots,
    resolve_branch_by_jc_or_staff,
    resolve_branch_from_jc_no,
    resolve_staff_branch,
    parse_dt_flexible,
    parse_permissions_list,
    parse_previous_history,
    pick_matching_cces,
    pick_next_advisor_round_robin,
    pick_next_cce_round_robin,
    record_call_button_click,
    record_card_open_event,
    run_auto_portal_cleanup,
    predict_next_available_slot,
    round_charge_clean,
    round_km_half_up,
    skip_sunday_date,
    sync_existing_90d_holds,
    sync_pickup_drop_row,
    validate_future_horizon,
    validate_not_backdated,
    check_card_mutable,
    check_cce_card_ownership,
    upsert_amc_service_master,
)

followup_bp = Blueprint("followup_bp", __name__)


def _parse_saved_names_raw(raw_text):
    raw = str(raw_text or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            return [str(x).strip() for x in json.loads(raw) if str(x).strip()]
        except Exception:
            return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def _get_scoped_selection_with_meta(conn, list_type, branch_filter="", category_filter="all", target_date=""):
    """Fetch saved selection names (with previous-day carry-forward) + eligible staff list."""
    t_date = normalize_date_iso(target_date)
    br_part = (branch_filter or "all").strip().lower()
    saved_names = []
    meta = {"carry_forwarded": False, "source_date": ""}

    if t_date:
        exact_keys = [f"{list_type}:{br_part}:{t_date}"]
        if br_part != "all":
            exact_keys.append(f"{list_type}:all:{t_date}")
        for sk in exact_keys:
            row = conn.execute(
                "SELECT selected_names FROM allocation_selections WHERE LOWER(scope_key) = LOWER(?)",
                (sk,),
            ).fetchone()
            if row and row["selected_names"]:
                saved_names = _parse_saved_names_raw(row["selected_names"])
                if saved_names:
                    meta["source_date"] = t_date
                    break

        # Previous-day evening carry-forward (checks yesterday & day before e.g. Saturday->Monday)
        if not saved_names:
            try:
                dt_obj = datetime.strptime(t_date, "%Y-%m-%d").date()
            except Exception:
                dt_obj = None
            if dt_obj:
                for back_days in (1, 2, 3):
                    prev_iso = (dt_obj - timedelta(days=back_days)).strftime("%Y-%m-%d")
                    prev_keys = [f"{list_type}:{br_part}:{prev_iso}"]
                    if br_part != "all":
                        prev_keys.append(f"{list_type}:all:{prev_iso}")
                    for sk in prev_keys:
                        row = conn.execute(
                            "SELECT selected_names FROM allocation_selections WHERE LOWER(scope_key) = LOWER(?)",
                            (sk,),
                        ).fetchone()
                        if row and row["selected_names"]:
                            saved_names = _parse_saved_names_raw(row["selected_names"])
                            if saved_names:
                                meta["carry_forwarded"] = True
                                meta["source_date"] = prev_iso
                                break
                    if saved_names:
                        break

    if not saved_names:
        fallback_keys = [f"{list_type}:{br_part}", f"{list_type}::{branch_filter or 'ALL'}"]
        if br_part != "all":
            fallback_keys.extend([f"{list_type}:all", f"{list_type}::ALL"])
        for sk in fallback_keys:
            row = conn.execute(
                "SELECT selected_names FROM allocation_selections WHERE LOWER(scope_key) = LOWER(?)",
                (sk,),
            ).fetchone()
            if row and row["selected_names"]:
                saved_names = _parse_saved_names_raw(row["selected_names"])
                if saved_names:
                    break

    if list_type == "advisor":
        rows = conn.execute(
            "SELECT name, branch, mobile, status FROM advisors ORDER BY id ASC"
        ).fetchall()
        candidates = []
        for r in rows:
            br = str(r["branch"] or "").strip()
            if branch_filter and branch_filter.lower() != "all" and br and br.lower() != branch_filter.lower():
                continue
            candidates.append({
                "name": str(r["name"] or ""),
                "branch": br,
                "mobile": str(r["mobile"] or ""),
                "designation": "Service Advisor",
                "status": str(r["status"] or "Active"),
            })
        return saved_names, candidates, meta

    rows = conn.execute(
        "SELECT name, branch, designation, mobile, status FROM technicians ORDER BY id ASC"
    ).fetchall()
    candidates = []
    for r in rows:
        br = str(r["branch"] or "").strip()
        desig = str(r["designation"] or "Technician").strip()
        if branch_filter and branch_filter.lower() != "all" and br and br.lower() != branch_filter.lower():
            continue
        if category_filter == "pickup_drop" and "advisor" in desig.lower():
            continue
        candidates.append({
            "name": str(r["name"] or ""),
            "branch": br,
            "mobile": str(r["mobile"] or ""),
            "designation": desig,
            "status": str(r["status"] or "Active"),
        })
    return saved_names, candidates, meta


def _get_scoped_selection(conn, list_type, branch_filter="", category_filter="all", target_date=""):
    """Fetch saved selection names + eligible staff list from SQLite."""
    saved_names, candidates, _ = _get_scoped_selection_with_meta(
        conn, list_type, branch_filter=branch_filter, category_filter=category_filter, target_date=target_date
    )
    return saved_names, candidates


@followup_bp.route("/api/pickup_drop/lookup_otp", methods=["GET"])
def lookup_pickup_drop_otp():
    q = str(request.args.get("q") or request.args.get("reg_no") or "").strip()
    q_clean = re.sub(r"\s+", "", q).lower()
    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM pickup_drop ORDER BY id DESC LIMIT 200").fetchall()
            if not q_clean:
                items = []
                for r in rows:
                    req_t = str(r["type_of_request"] or "Pickup & Drop").strip()
                    is_p_only = req_t.lower() == "pickup only"
                    mobs_list = [m for m in (clean_mobile_str(r["mobile_1"]), clean_mobile_str(r["mobile_2"]), clean_mobile_str(r["mobile_3"])) if m]
                    items.append({
                        "row_index": r["customer_id"] or r["id"],
                        "link_sig": customer_link_sig(r["customer_id"] or r["id"]),
                        "reg_no": str(r["reg_no"] or "").strip(),
                        "frame_no": str(r["frame_no"] or "").strip(),
                        "mobile": ", ".join(mobs_list),
                        "customer_name": str(r["customer_name"] or "").strip(),
                        "model": str(r["model"] or "").strip(),
                        "branch": str(r["branch"] or "").strip(),
                        "type_of_request": req_t,
                        "pickup_otp": str(r["pickup_otp"] or "").strip(),
                        "drop_otp": "" if is_p_only else str(r["drop_otp"] or "").strip(),
                        "pickup_date": str(r["pickup_req_time"] or "").strip(),
                    })
                return jsonify({"status": "success", "items": items})

            for r in rows:
                reg = clean_vehicle_id(r["reg_no"]).lower()
                frame = clean_vehicle_id(r["frame_no"]).lower()
                m1 = clean_mobile_str(r["mobile_1"])
                m2 = clean_mobile_str(r["mobile_2"])
                m3 = clean_mobile_str(r["mobile_3"])
                mobs_list = [m for m in (m1, m2, m3) if m]
                hay = [reg, frame] + mobs_list
                if any(q_clean in h or (len(q_clean) >= 4 and h.endswith(q_clean)) for h in hay if h):
                    req_t = str(r["type_of_request"] or "Pickup & Drop").strip()
                    is_p_only = req_t.lower() == "pickup only"
                    return jsonify({
                        "status": "success",
                        "data": {
                            "row_index": r["customer_id"] or r["id"],
                            "link_sig": customer_link_sig(r["customer_id"] or r["id"]),
                            "reg_no": str(r["reg_no"] or "").strip(),
                            "frame_no": str(r["frame_no"] or "").strip(),
                            "mobile": ", ".join(mobs_list),
                            "customer_name": str(r["customer_name"] or "").strip(),
                            "model": str(r["model"] or "").strip(),
                            "branch": str(r["branch"] or "").strip(),
                            "type_of_request": req_t,
                            "pickup_otp": str(r["pickup_otp"] or "").strip(),
                            "drop_otp": "" if is_p_only else str(r["drop_otp"] or "").strip(),
                        },
                    })
        return jsonify({"status": "error", "message": "No OTP record found for this Registration No / Frame No / Mobile No!"}), 404
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/pickup_drop/get_selection_list", methods=["GET"])
def api_get_selection_list():
    list_type = str(request.args.get("type", "technician")).strip().lower()
    branch_filter = str(request.args.get("branch", "")).strip()
    category_filter = str(request.args.get("category", "all")).strip().lower()
    target_date = str(request.args.get("date", "")).strip()
    if list_type not in ["technician", "advisor"]:
        return jsonify({"status": "error", "message": "Invalid list type!"}), 400

    init_db()
    with db_session() as conn:
        saved_names, candidates, meta = _get_scoped_selection_with_meta(
            conn, list_type, branch_filter=branch_filter, category_filter=category_filter, target_date=target_date
        )

    return jsonify({
        "status": "success",
        "type": list_type,
        "category": category_filter,
        "branch": branch_filter,
        "date": normalize_date_iso(target_date),
        "manpower_alerted": bool(len(saved_names) > 0),
        "carry_forwarded": meta["carry_forwarded"],
        "carry_forward_from_date": meta["source_date"],
        "saved_names": saved_names,
        "candidates": candidates,
    })


@followup_bp.route("/api/pickup_drop/save_selection_list", methods=["POST"])
def api_save_selection_list():
    data = request.get_json() or {}
    list_type = str(data.get("type", "technician")).strip().lower()
    branch_filter = str(data.get("branch", "")).strip()
    target_date = normalize_date_iso(str(data.get("date", "")).strip())
    selected_names = data.get("selected_names", [])
    if not isinstance(selected_names, list):
        selected_names = []
    cleaned = [str(x).strip() for x in selected_names if str(x).strip()]

    if list_type not in ["technician", "advisor"]:
        return jsonify({"status": "error", "message": "Invalid list type!"}), 400
    if not cleaned:
        return jsonify({"status": "error", "message": "Please select at least one person!"}), 400

    init_db()
    try:
        br_part = (branch_filter or "all").strip().lower()
        scope_key = f"{list_type}:{br_part}:{target_date}" if target_date else f"{list_type}:{br_part}"
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        joined_str = ", ".join(cleaned)
        with db_session() as conn:
            conn.execute(
                """
                INSERT INTO allocation_selections (scope_key, list_type, branch, selected_names, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    list_type = excluded.list_type,
                    branch = excluded.branch,
                    selected_names = excluded.selected_names,
                    updated_at = excluded.updated_at
                """,
                (scope_key, list_type, branch_filter or "All", joined_str, now_str),
            )
        return jsonify({
            "status": "success",
            "saved_names": cleaned,
            "date": target_date,
            "message": f"Saved {len(cleaned)} {list_type}(s) for {branch_filter or 'All Branches'}{f' ({target_date})' if target_date else ''}!",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/pickup_drop/reshuffle", methods=["POST"])
def api_reshuffle_allocation():
    data = request.get_json() or {}
    role = str(data.get("role", "")).strip().lower()
    branch_filter = normalize_branch_label(str(data.get("branch", "")).strip())
    target_date = normalize_date_iso(str(data.get("date", "")).strip())
    selected_names = data.get("selected_names", [])

    if role not in ["technician", "advisor"]:
        return jsonify({"status": "error", "message": "Invalid allocation role!"}), 400
    if not isinstance(selected_names, list) or not [x for x in selected_names if str(x).strip()]:
        return jsonify({"status": "error", "message": "Please select staff first!"}), 400
    cleaned = [str(x).strip() for x in selected_names if str(x).strip()]

    init_db()
    try:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM pickup_drop ORDER BY id ASC").fetchall()
            if role == "advisor":
                adv_br_map = {
                    str(a["name"] or "").strip().lower(): normalize_branch_label(a["branch"] or "")
                    for a in conn.execute("SELECT name, branch FROM advisors WHERE LOWER(COALESCE(status,'Active'))='active'").fetchall()
                }
                advs_by_br = {}
                for adv_nm in cleaned:
                    abr = adv_br_map.get(adv_nm.lower(), "")
                    if branch_filter and abr and abr.lower() != branch_filter.lower():
                        continue
                    advs_by_br.setdefault((abr or branch_filter or "unassigned").lower(), []).append(adv_nm)
                if branch_filter and not advs_by_br.get(branch_filter.lower()):
                    return jsonify({"status": "error", "message": f"Strict Branch Rule: No {branch_filter} Advisors in selected list!"}), 400
                ptr_by_br = {}
                reshuffled = 0
                for r in rows:
                    br = normalize_branch_label(r["branch"] or "")
                    if branch_filter and branch_filter.lower() != "all" and br.lower() != branch_filter.lower():
                        continue
                    if str(r["pickup_otp_status"] or "").strip().lower() != "verified":
                        continue
                    if target_date:
                        p_d, _ = extract_date_and_slot_12h(r["pickup_req_time"])
                        d_d, _ = extract_date_and_slot_12h(r["drop_req_time"])
                        v_d = normalize_date_iso(r["pickup_verified_time"])
                        if target_date not in (p_d, d_d, v_d):
                            continue
                    br_k = (br or branch_filter or "unassigned").lower()
                    br_pool = advs_by_br.get(br_k) or []
                    if not br_pool:
                        continue
                    adv_idx = ptr_by_br.get(br_k, 0)
                    chosen_adv = br_pool[adv_idx % len(br_pool)]
                    ptr_by_br[br_k] = adv_idx + 1
                    conn.execute(
                        "UPDATE pickup_drop SET allocated_advisor = ?, updated_at = ? WHERE id = ?",
                        (chosen_adv, now_str, r["id"]),
                    )
                    reshuffled += 1
                return jsonify({
                    "status": "success",
                    "reshuffled_count": reshuffled,
                    "message": f"Reshuffled {reshuffled} Service Advisor allocation(s) strictly within same branch!",
                })

            tech_br_map = {
                str(t["name"] or "").strip().lower(): normalize_branch_label(t["branch"] or "")
                for t in conn.execute("SELECT name, branch FROM technicians").fetchall()
            }
            names_by_br = {}
            for tnm in cleaned:
                tbr = tech_br_map.get(tnm.lower(), "")
                if branch_filter and tbr and tbr.lower() != branch_filter.lower():
                    continue
                names_by_br.setdefault((tbr or branch_filter or "unassigned").lower(), []).append(tnm)

            def _build_br_pairs(nl):
                out_p = []
                if len(nl) >= 2:
                    for i in range(0, len(nl), 2):
                        p1 = nl[i]
                        p2 = nl[i + 1] if (i + 1) < len(nl) else nl[0]
                        out_p.append(f"{p1}, {p2}" if p1.lower() != p2.lower() else p1)
                elif len(nl) == 1:
                    out_p.append(nl[0])
                return out_p

            pairs_by_br = {bk: _build_br_pairs(nl) for bk, nl in names_by_br.items()}
            if branch_filter and not pairs_by_br.get(branch_filter.lower()):
                return jsonify({"status": "error", "message": f"Strict Branch Rule: No {branch_filter} Technicians in selected list!"}), 400

            ptr_by_br = {}
            reshuffled = 0
            for r in rows:
                br = normalize_branch_label(r["branch"] or "")
                if branch_filter and branch_filter.lower() != "all" and br.lower() != branch_filter.lower():
                    continue
                if str(r["pickup_status"] or "").strip().lower() == "done":
                    continue
                if target_date:
                    p_d, _ = extract_date_and_slot_12h(r["pickup_req_time"])
                    d_d, _ = extract_date_and_slot_12h(r["drop_req_time"])
                    if target_date not in (p_d, d_d):
                        continue
                br_k = (br or branch_filter or "unassigned").lower()
                br_pairs = pairs_by_br.get(br_k) or []
                if not br_pairs:
                    continue
                ptr = ptr_by_br.get(br_k, 0)
                chosen_pair = br_pairs[ptr % len(br_pairs)]
                ptr_by_br[br_k] = ptr + 1
                import secrets as _sec_pd
                conn.execute(
                    "UPDATE pickup_drop SET allocated_technician = ?, duty_link_token = ?, updated_at = ? WHERE id = ?",
                    (chosen_pair, _sec_pd.token_hex(6), now_str, r["id"]),
                )
                reshuffled += 1

        return jsonify({
            "status": "success",
            "reshuffled_count": reshuffled,
            "message": f"Reshuffled {reshuffled} Technician allocation(s)!",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/pickup_drop/confirm_booking", methods=["POST"])
def confirm_online_pickup_drop_booking():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    from db import get_dealer_branding
    _cpd_brand = get_dealer_branding()
    _cpd_eff = [str(b.get("name") or "").strip() for b in (_cpd_brand.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
    branch_val = str(data.get("branch", "")).strip() or (_cpd_eff[0] if _cpd_eff else "Rathinam Nagar")
    req_type = str(data.get("type_of_request", "Pickup & Drop")).strip()
    is_p_only = req_type.lower() == "pickup only"
    vehicle_cond = str(data.get("vehicle_condition", "Running Condition")).strip()
    p_loc = str(data.get("pickup_location", "")).strip()
    d_loc = "" if is_p_only else str(data.get("dropping_location", "")).strip()
    confirmed_pickup_phone = clean_mobile_str(data.get("confirmed_pickup_phone", ""))

    if not row_index:
        return jsonify({"status": "error", "message": "Invalid row index!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer record not found!"}), 404

            pd_row = get_existing_pickup_row(conn, cust_row)
            if not pd_row:
                return jsonify({"status": "error", "message": "Pickup & Drop record not found!"}), 404

            active_p_loc = p_loc or str(pd_row["pickup_location"] or "").strip()
            active_d_loc = "" if is_p_only else (d_loc or str(pd_row["dropping_location"] or "").strip() or active_p_loc)
            if not is_valid_location_link(active_p_loc):
                return jsonify({"status": "error", "message": "முதலில் Choose Location (Map) மூலம் Pickup Location Link தேர்வு செய்யவும். Location இல்லாமல் OTP ஜெனரேட் ஆகாது."}), 400
            if not is_p_only and not is_valid_location_link(active_d_loc):
                return jsonify({"status": "error", "message": "முதலில் Choose Location (Map) மூலம் Dropping Location Link தேர்வு செய்யவும். Location இல்லாமல் OTP ஜெனரேட் ஆகாது."}), 400

            existing_tech = str(pd_row["allocated_technician"] or "").strip()

            p_otp = str(pd_row["pickup_otp"] or "").strip() or generate_4digit_otp()
            d_otp = "" if is_p_only else (str(pd_row["drop_otp"] or "").strip() or generate_4digit_otp())
            p_comm = str(pd_row["pickup_commitment_time"] or "").strip() or format_commitment_window(pd_row["pickup_req_time"])
            d_comm = "" if is_p_only else (str(pd_row["drop_commitment_time"] or "").strip() or format_commitment_window(pd_row["drop_req_time"]))

            pd_updates = {
                "branch": branch_val,
                "type_of_request": req_type,
                "vehicle_condition": vehicle_cond,
                "pickup_location": active_p_loc,
                "dropping_location": active_d_loc,
                "pickup_commitment_time": p_comm,
                "drop_commitment_time": d_comm,
                "allocated_technician": existing_tech,
                "pickup_otp": p_otp,
                "drop_otp": d_otp,
                "pickup_otp_status": str(pd_row["pickup_otp_status"] or "") or "Generated",
                "drop_otp_status": "" if is_p_only else (str(pd_row["drop_otp_status"] or "") or "Generated"),
                "booking_confirmation_status": "Confirmed",
            }
            if confirmed_pickup_phone:
                pd_updates["confirmed_pickup_phone"] = confirmed_pickup_phone
            _, saved_pd = sync_pickup_drop_row(conn, cust_row, pd_updates, allow_external_geo=True)

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cur_st_low = str(cust_row["current_status"] or "").strip().lower()
            p_req_val = str(saved_pd.get("pickup_req_time") or pd_row["pickup_req_time"] or now_str[:10]).strip()
            src_val = str(saved_pd.get("source") or pd_row["source"] or "Online Booking").strip()
            c_set = ["updated_at = ?"]
            c_params = [now_str]
            if branch_val:
                c_set.append("branch = ?")
                c_params.append(branch_val)
            if not str(cust_row["f1_date"] or "").strip():
                c_set.append("f1_date = ?")
                c_params.append(now_str)
            if not str(cust_row["f1_status"] or "").strip():
                c_set.append("f1_status = ?")
                c_params.append("Contacted")
            if not str(cust_row["contacted_status"] or "").strip():
                c_set.append("contacted_status = ?")
                c_params.append("Appointment Fixed")
            if not str(cust_row["appointment_calling_date"] or "").strip():
                c_set.append("appointment_calling_date = ?")
                c_params.append(now_str)
            if not str(cust_row["appointment_date"] or "").strip():
                c_set.append("appointment_date = ?")
                c_params.append(p_req_val)
            if not str(cust_row["appointment_through"] or "").strip():
                c_set.append("appointment_through = ?")
                c_params.append(src_val)
            if not cur_st_low or cur_st_low in ("follow-up not started", "not started"):
                c_set.append("current_status = ?")
                c_params.append(f"Appointment Fixed (P&D: {p_req_val})")
            c_params.append(cust_row["id"])
            conn.execute(f"UPDATE customers SET {', '.join(c_set)} WHERE id = ?", c_params)

        return jsonify({
            "status": "success",
            "message": "Online Pickup & Drop booking verified & confirmed with OTP!",
            "booking_confirmation_status": "Confirmed",
            "allocated_technician": existing_tech,
            "pickup_km": round_km_half_up(saved_pd.get("pickup_km") or 0),
            "drop_km": round_km_half_up(saved_pd.get("drop_km") or 0),
            "pickup_charge": round_charge_clean(saved_pd.get("pickup_charge") or 0),
            "drop_charge": round_charge_clean(saved_pd.get("drop_charge") or 0),
            "total_charge": round_charge_clean(saved_pd.get("total_pd_charge") or 0),
            "pickup_commitment": p_comm,
            "drop_commitment": d_comm,
            "pickup_otp": p_otp,
            "drop_otp": d_otp,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/followup_dashboard")
def followup_dashboard():
    return render_template("followup.html")


@followup_bp.route("/api/pickup_drop/allocation_candidates", methods=["GET"])
def get_pd_allocation_candidates():
    target_date = normalize_date_iso(request.args.get("date", "").strip())
    branch_filter = request.args.get("branch", "").strip()
    list_type = str(request.args.get("type", "technician")).strip().lower()
    category_filter = str(request.args.get("category", "all")).strip().lower()

    init_db()
    try:
        with db_session() as conn:
            saved_names, eligible_staff = _get_scoped_selection(
                conn,
                list_type if list_type in ["technician", "advisor"] else "technician",
                branch_filter=branch_filter,
                category_filter=category_filter,
                target_date=target_date,
            )

            matching_trips = 0
            if target_date:
                rows = conn.execute("SELECT branch, pickup_req_time, drop_req_time FROM pickup_drop").fetchall()
                for pm in rows:
                    p_br = str(pm["branch"] or "").strip()
                    if branch_filter and branch_filter.lower() != "all" and p_br.lower() != branch_filter.lower():
                        continue
                    p_req = str(pm["pickup_req_time"] or "").strip()
                    d_req = str(pm["drop_req_time"] or "").strip()
                    p_d, _ = extract_date_and_slot_12h(p_req)
                    d_d, _ = extract_date_and_slot_12h(d_req)
                    if (target_date == p_d) or (target_date == d_d) or (target_date in p_req) or (target_date in d_req):
                        matching_trips += 1

        return jsonify({
            "status": "success",
            "date": target_date,
            "branch": branch_filter,
            "category": category_filter,
            "manpower_alerted": bool(len(saved_names) > 0),
            "saved_names": saved_names,
            "matching_trips_count": matching_trips,
            "staff": eligible_staff,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/pickup_drop/auto_allocate", methods=["POST"])
def auto_allocate_pickup_drop():
    """Disabled: Manual-Only Pickup & Drop mode is enforced across all dealerships."""
    return jsonify({
        "status": "error",
        "message": "Auto-allocation நிறுத்தப்பட்டுள்ளது (Manual-Only mode). P&D Command Center-இல் நேரடியாக ஒவ்வொரு வண்டிக்கும் ஆட்களைத் தேர்வு செய்யவும்.",
    }), 400


@followup_bp.route("/api/followup/change_branch", methods=["POST"])
def change_customer_branch():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    new_branch = str(data.get("branch", "")).strip()
    new_pickup_time = str(data.get("new_pickup_time", "")).strip()
    new_drop_time = str(data.get("new_drop_time", "")).strip()

    from db import get_dealer_branding
    _ub_brand = get_dealer_branding()
    _ub_valid = [str(b.get("name") or "").strip() for b in (_ub_brand.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
    if not row_index or (_ub_valid and new_branch not in _ub_valid):
        return jsonify({"status": "error", "message": f"சரியான கிளையைத் ({' / '.join(_ub_valid)}) தேர்ந்தெடுக்கவும்."}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404

            pd_row = get_existing_pickup_row(conn, cust_row)
            if not pd_row:
                conn.execute(
                    "UPDATE customers SET branch = ?, updated_at = ? WHERE id = ?",
                    (new_branch, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), cust_row["id"]),
                )
                return jsonify({
                    "status": "success",
                    "branch": new_branch,
                    "new_pickup_slot": "",
                    "new_drop_slot": "",
                    "message": f"கிளை {new_branch} என மாற்றப்பட்டது!",
                })

            req_type = str(pd_row["type_of_request"] or "Pickup & Drop").strip()
            is_p_only = req_type.lower() == "pickup only"
            p_req_raw = str(pd_row["pickup_req_time"] or cust_row["appointment_date"] or "").strip()
            d_req_raw = "" if is_p_only else str(pd_row["drop_req_time"] or "").strip()
            p_date, p_slot = extract_date_and_slot_12h(p_req_raw)
            d_date, d_slot = extract_date_and_slot_12h(d_req_raw)

            with pd_slot_transaction(conn):
                booked_on_p = set(get_booked_slots_for_date(conn, p_date, new_branch, exclude_customer_id=cust_row["id"])) if p_date else set()
                booked_on_d = set(get_booked_slots_for_date(conn, d_date, new_branch, exclude_customer_id=cust_row["id"])) if (d_date and not is_p_only) else set()

                pickup_conflict = bool(p_date and p_slot and (p_slot in booked_on_p))
                drop_conflict = False if is_p_only else bool(d_date and d_slot and (d_slot in booked_on_d))

                if (pickup_conflict and not new_pickup_time) or (drop_conflict and not new_drop_time):
                    return jsonify({
                        "status": "conflict",
                        "message": f"{new_branch} கிளையில் இந்த நேரத்தில் புக்கிங் ஏற்கனவே உள்ளது. வேறு நேரத்தைத் தேர்ந்தெடுக்கவும்.",
                        "branch": new_branch,
                        "pickup_date": p_date,
                        "current_pickup_time": p_slot,
                        "pickup_conflict": pickup_conflict,
                        "available_pickup_slots": [s for s in (filter_sunday_slots(ALL_TIME_SLOTS, get_dealer_sunday_policy(conn=conn), for_pd=True) if is_sunday_date(p_date) else ALL_TIME_SLOTS) if s not in booked_on_p] if p_date else [],
                        "drop_date": "" if is_p_only else d_date,
                        "current_drop_time": "" if is_p_only else d_slot,
                        "drop_conflict": drop_conflict,
                        "available_drop_slots": [] if is_p_only else ([s for s in (filter_sunday_slots(ALL_TIME_SLOTS, get_dealer_sunday_policy(conn=conn), for_pd=True) if is_sunday_date(d_date) else ALL_TIME_SLOTS) if s not in booked_on_d] if d_date else []),
                    }), 409

                if pickup_conflict and new_pickup_time and new_pickup_time in booked_on_p:
                    return jsonify({"status": "error", "message": f"{new_pickup_time} is also booked on {p_date} in {new_branch}!"}), 409
                if drop_conflict and new_drop_time and new_drop_time in booked_on_d:
                    return jsonify({"status": "error", "message": f"{new_drop_time} is also booked on {d_date} in {new_branch}!"}), 409

                final_p_str = f"{p_date} {new_pickup_time}" if (pickup_conflict and new_pickup_time and p_date) else ""
                final_d_str = "" if is_p_only else (f"{d_date} {new_drop_time}" if (drop_conflict and new_drop_time and d_date) else "")

                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                cust_updates = {"branch": new_branch, "updated_at": now_str}
                if final_p_str:
                    cust_updates["appointment_date"] = final_p_str
                    cur_st = str(cust_row["current_status"] or "").strip()
                    if "online" in cur_st.lower():
                        cust_updates["current_status"] = f"Appointment Fixed ({final_p_str}) - Online"
                    else:
                        cust_updates["current_status"] = f"Appointment Fixed (P&D: {final_p_str})"

                set_c_sql = ", ".join(f"{k} = ?" for k in cust_updates.keys())
                conn.execute(
                    f"UPDATE customers SET {set_c_sql} WHERE id = ?",
                    list(cust_updates.values()) + [cust_row["id"]],
                )
                if final_p_str:
                    log_followup_transition(
                        conn,
                        cust_row,
                        action_type="change_branch_slot",
                        actor_role="admin",
                        updates_applied=cust_updates,
                        notes=f"Branch changed to {new_branch} ({final_p_str})",
                    )

                pd_updates = {"branch": new_branch}
                if final_p_str:
                    pd_updates["pickup_req_time"] = final_p_str
                    pd_updates["pickup_commitment_time"] = format_commitment_window(final_p_str)
                if final_d_str:
                    pd_updates["drop_req_time"] = final_d_str
                    pd_updates["drop_commitment_time"] = format_commitment_window(final_d_str)
                # Clear cross-branch advisor/technician if branch changed
                if pd_row:
                    old_adv = str(pd_row["allocated_advisor"] or "").strip()
                    if old_adv:
                        adv_br_r = conn.execute(
                            "SELECT branch FROM advisors WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) LIMIT 1",
                            (old_adv,),
                        ).fetchone()
                        if adv_br_r and normalize_branch_label(adv_br_r["branch"] or "").lower() != new_branch.lower():
                            pd_updates["allocated_advisor"] = ""
                            pd_updates["advisor_assigned_status"] = ""
                    old_tech = str(pd_row["allocated_technician"] or "").strip()
                    if old_tech:
                        t_br_rows = conn.execute("SELECT name, branch FROM technicians").fetchall()
                        t_br_lk = {str(x["name"] or "").strip().lower(): normalize_branch_label(x["branch"] or "") for x in t_br_rows}
                        first_t = old_tech.replace("(Bus)", "").split(",")[0].strip().lower()
                        if t_br_lk.get(first_t) and t_br_lk[first_t].lower() != new_branch.lower():
                            pd_updates["allocated_technician"] = ""
                    old_drop_t = str(pd_row["allocated_drop_person"] or "").strip() if "allocated_drop_person" in pd_row.keys() else ""
                    if old_drop_t:
                        t_br_rows = conn.execute("SELECT name, branch FROM technicians").fetchall()
                        t_br_lk = {str(x["name"] or "").strip().lower(): normalize_branch_label(x["branch"] or "") for x in t_br_rows}
                        first_dt = old_drop_t.replace("(Bus)", "").split(",")[0].strip().lower()
                        if t_br_lk.get(first_dt) and t_br_lk[first_dt].lower() != new_branch.lower():
                            pd_updates["allocated_drop_person"] = ""

                sync_pickup_drop_row(conn, cust_row, pd_updates, allow_external_geo=False)

        return jsonify({
            "status": "success",
            "branch": new_branch,
            "new_pickup_slot": final_p_str,
            "new_drop_slot": final_d_str,
            "message": f"கிளை {new_branch} என மாற்றப்பட்டது!",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/pickup_drop/save_allocation_status", methods=["POST"])
def save_pickup_drop_allocation_status():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    allocated_person = str(data.get("allocated_person", "")).strip()
    allocated_drop_person = str(data.get("allocated_drop_person", "")).strip()
    pd_mode = str(data.get("pd_mode", "")).strip().lower()
    pickup_status = str(data.get("pickup_status", "")).strip()
    drop_status = str(data.get("drop_status", "")).strip()
    allow_revised = str(data.get("allow_revised_pickup_drop", "")).strip()
    reschedule_dt = str(data.get("reschedule_dt", "")).strip()
    remarks = str(data.get("remarks", "")).strip()
    delay_reason = str(data.get("delay_reason", "")).strip()
    updated_pickup_loc = str(data.get("pickup_location", "")).strip()
    updated_drop_loc = str(data.get("dropping_location", "")).strip()
    updated_pickup_charge = data.get("pickup_charge", "")
    updated_drop_charge = data.get("drop_charge", "")
    updated_total_charge = data.get("total_pd_charge", "")

    if not row_index:
        return jsonify({"status": "error", "message": "Invalid row index!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer record not found!"}), 404

            now_str = now_ist_str()
            cust_updates = {"updated_at": now_str}
            if remarks:
                existing_rem = str(cust_row["remarks"] or "").strip()
                cust_updates["remarks"] = f"{existing_rem}, {remarks}" if existing_rem and existing_rem.lower() != "nan" else remarks

            pd_row = get_existing_pickup_row(conn, cust_row)
            has_r1 = bool(str(cust_row["resched_1_date"] or "").strip()) or bool(
                pd_row and str(pd_row["resched_1_pickup_date"] or "").strip()
            )
            resched_stage = ""
            if reschedule_dt:
                ok_bd, err_bd = validate_not_backdated(reschedule_dt, "Reschedule Date")
                if not ok_bd:
                    return jsonify({"status": "error", "message": err_bd}), 400
                if not str(cust_row["first_appointment_date"] or "").strip() and str(cust_row["appointment_date"] or "").strip():
                    cust_updates["first_appointment_date"] = str(cust_row["appointment_date"]).strip()
                cust_updates["appointment_date"] = reschedule_dt
                if not has_r1:
                    resched_stage = "1st"
                    cust_updates["appointment_status"] = "Not Done"
                    cust_updates["resched_1_calling_date"] = now_str
                    cust_updates["resched_1_date"] = reschedule_dt
                    cust_updates["resched_1_status"] = "Pending"
                    cust_updates["current_status"] = f"1st Reschedule (P&D: {reschedule_dt})"
                else:
                    resched_stage = "2nd"
                    cust_updates["resched_1_status"] = "Not Done"
                    cust_updates["resched_2_calling_date"] = now_str
                    cust_updates["resched_2_date"] = reschedule_dt
                    cust_updates["current_status"] = f"2nd Reschedule (P&D: {reschedule_dt})"
            elif any(k in (pickup_status + " " + drop_status).lower() for k in ["drop", "cancel"]):
                cust_updates["current_status"] = "Appointment Dropped / Cancelled"

            assigned_adv_name = ""
            assigned_adv_mob = ""
            advisor_msg = ""
            customer_msg = ""

            if pd_row or allocated_person or allocated_drop_person or updated_pickup_loc or updated_drop_loc or reschedule_dt or pd_mode in ("single", "pair"):
                # Compare incoming allocation against existing row so CCE can freely reschedule / edit location / remarks / status!
                old_tech_str = str((pd_row["allocated_technician"] if pd_row else "") or "").strip()
                old_drop_str = str((pd_row["allocated_drop_person"] if pd_row else "") or "").strip()
                old_mode_str = str((pd_row["pd_mode"] if pd_row else "") or "").strip().lower()
                _norm_staff_cmp = lambda v: ", ".join(sorted(x.strip().lower() for x in str(v or "").replace("(Bus)", "").split(",") if x.strip()))
                alloc_changed = bool(allocated_person) and (_norm_staff_cmp(allocated_person) != _norm_staff_cmp(old_tech_str))
                drop_alloc_changed = bool(allocated_drop_person) and (_norm_staff_cmp(allocated_drop_person) != _norm_staff_cmp(old_drop_str))
                _alloc_role = str(session.get("user_role") or "").strip().lower().replace(" ", "_")
                _can_edit_pd_staff = _alloc_role in ("admin", "super_admin", "superadmin", "uploader")
                if (alloc_changed or drop_alloc_changed) and not _can_edit_pd_staff:
                    return jsonify({"status": "error", "message": "Only Admin, Super Admin, or Uploader can change Pickup/Drop technicians!"}), 403

                # Strict branch & duplicate validation ONLY when staff is actually being changed
                card_branch_norm = normalize_branch_label(
                    (pd_row["branch"] if pd_row else "") or cust_row["branch"] or ""
                )
                if alloc_changed:
                    p_parts = [x.strip() for x in allocated_person.replace("(Bus)", "").split(",") if x.strip()]
                    if len(p_parts) >= 2 and p_parts[0].lower() == p_parts[1].lower():
                        return jsonify({"status": "error", "message": "Same person cannot be selected in both Slot 1 and Slot 2!"}), 400
                    if card_branch_norm:
                        tech_br_rows = conn.execute("SELECT name, branch FROM technicians").fetchall()
                        tech_br_map = {str(tr["name"] or "").strip().lower(): normalize_branch_label(tr["branch"] or "") for tr in tech_br_rows}
                        for pname in p_parts:
                            tbr = tech_br_map.get(pname.lower(), "")
                            if tbr and tbr.lower() != card_branch_norm.lower():
                                return jsonify({
                                    "status": "error",
                                    "message": f"Branch mismatch: '{pname}' belongs to {tbr}, cannot assign to {card_branch_norm} vehicle!",
                                }), 400
                if drop_alloc_changed and card_branch_norm:
                    d_parts = [x.strip() for x in allocated_drop_person.replace("(Bus)", "").split(",") if x.strip()]
                    tech_br_rows = conn.execute("SELECT name, branch FROM technicians").fetchall()
                    tech_br_map = {str(tr["name"] or "").strip().lower(): normalize_branch_label(tr["branch"] or "") for tr in tech_br_rows}
                    for dname in d_parts:
                        tbr = tech_br_map.get(dname.lower(), "")
                        if tbr and tbr.lower() != card_branch_norm.lower():
                            return jsonify({
                                "status": "error",
                                "message": f"Branch mismatch: '{dname}' belongs to {tbr}, cannot assign drop to {card_branch_norm} vehicle!",
                            }), 400

                pd_updates = {}
                if alloc_changed and _can_edit_pd_staff:
                    pd_updates["allocated_technician"] = allocated_person
                if drop_alloc_changed and _can_edit_pd_staff:
                    pd_updates["allocated_drop_person"] = allocated_drop_person
                if pd_mode in ("single", "pair") and _can_edit_pd_staff and pd_mode != old_mode_str:
                    pd_updates["pd_mode"] = pd_mode
                if allow_revised:
                    pd_updates["allow_revised"] = allow_revised
                if updated_pickup_loc:
                    pd_updates["pickup_location"] = updated_pickup_loc
                if updated_drop_loc:
                    pd_updates["dropping_location"] = updated_drop_loc
                if str(updated_pickup_charge).strip() != "":
                    pd_updates["pickup_charge"] = float(updated_pickup_charge)
                if str(updated_drop_charge).strip() != "":
                    pd_updates["drop_charge"] = float(updated_drop_charge)
                if str(updated_total_charge).strip() != "":
                    pd_updates["total_pd_charge"] = float(updated_total_charge)
                if reschedule_dt:
                    p_d_v, p_s_v = extract_date_and_slot_12h(reschedule_dt)
                    drop_resched_dt = str(data.get("drop_reschedule_dt") or "").strip()
                    ex_req_t = str((pd_row["type_of_request"] if pd_row else "") or "Pickup & Drop").strip()
                    auto_shifted_drop_str = ""
                    if drop_resched_dt:
                        d_d_v, d_s_v = extract_date_and_slot_12h(drop_resched_dt)
                    elif ex_req_t.lower() != "pickup only":
                        old_dd, old_ds = extract_date_and_slot_12h(str((pd_row["drop_req_time"] if pd_row else "") or ""))
                        p_dt_obj = parse_dt_flexible(f"{p_d_v} {p_s_v}")
                        old_d_obj = parse_dt_flexible(f"{old_dd} {old_ds}") if (old_dd and old_ds) else None
                        if old_d_obj and p_dt_obj and old_d_obj >= (p_dt_obj + timedelta(hours=3)):
                            d_d_v, d_s_v = old_dd, old_ds
                        elif p_dt_obj:
                            # Auto-advance Drop forward so rescheduling Pickup to tomorrow NEVER fails due to yesterday's Drop date!
                            shifted_d = compute_earliest_drop_dt(p_dt_obj)
                            d_d_v = shifted_d.strftime("%Y-%m-%d")
                            d_s_v = shifted_d.strftime("%I:%M %p")
                            if d_s_v not in ALL_TIME_SLOTS:
                                d_s_v = ALL_TIME_SLOTS[-1] if shifted_d.hour >= 19 else ALL_TIME_SLOTS[0]
                            if d_d_v == p_d_v and old_ds in ALL_TIME_SLOTS and ALL_TIME_SLOTS.index(old_ds) >= ALL_TIME_SLOTS.index(d_s_v):
                                d_s_v = old_ds
                            auto_shifted_drop_str = f"{d_d_v} {d_s_v}"
                        else:
                            d_d_v, d_s_v = "", ""
                    else:
                        d_d_v, d_s_v = "", ""
                    eff_br_v = normalize_branch_label(str((pd_row["branch"] if pd_row else "") or cust_row["branch"] or "").strip())
                    ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                        conn,
                        branch=eff_br_v,
                        pickup_date=p_d_v,
                        pickup_time=p_s_v,
                        drop_date=d_d_v,
                        drop_time=d_s_v,
                        pickup_required=True,
                        type_of_request=ex_req_t,
                        exclude_customer_id=cust_row["id"],
                    )
                    if not ok_sch:
                        # If auto-shifted drop collided with an existing booking, find the next free valid slot on d_d_v
                        if auto_shifted_drop_str and "Dropping slot" in str(err_sch):
                            booked_d_set = set(get_booked_slots_for_date(conn, d_d_v, eff_br_v, exclude_customer_id=cust_row["id"]))
                            cand_slots = [s for s in ALL_TIME_SLOTS if s not in booked_d_set and (d_s_v not in ALL_TIME_SLOTS or ALL_TIME_SLOTS.index(s) >= ALL_TIME_SLOTS.index(d_s_v))]
                            if cand_slots:
                                d_s_v = cand_slots[0]
                                auto_shifted_drop_str = f"{d_d_v} {d_s_v}"
                                ok_sch = True
                        if not ok_sch:
                            return jsonify({"status": "error", "message": err_sch}), code_sch
                    p_comm = format_commitment_window(reschedule_dt)
                    if has_r1:
                        pd_updates["resched_2_pickup_date"] = reschedule_dt
                        pd_updates["resched_2_pickup_commitment"] = p_comm
                        pd_updates["resched_2_pickup_status"] = "Pending"
                    else:
                        pd_updates["resched_1_pickup_date"] = reschedule_dt
                        pd_updates["resched_1_pickup_commitment"] = p_comm
                        pd_updates["resched_1_pickup_status"] = "Pending"
                    old_p_date_iso, _ = extract_date_and_slot_12h(str((pd_row["pickup_req_time"] if pd_row else "") or ""))
                    old_d_date_iso, _ = extract_date_and_slot_12h(str((pd_row["drop_req_time"] if pd_row else "") or ""))
                    pd_updates["pickup_req_time"] = reschedule_dt
                    pd_updates["pickup_commitment_time"] = p_comm
                    # When moved to a new date, reset stale tech dispatch so today's tech is freed & tomorrow starts clean as Waiting for Pickup!
                    if p_d_v and old_p_date_iso and p_d_v != old_p_date_iso:
                        pd_updates["duty_card_shared_at"] = ""
                        pd_updates["duty_card_shared_by"] = ""
                        if not alloc_changed:
                            pd_updates["allocated_technician"] = ""
                    final_drop_resched = drop_resched_dt or auto_shifted_drop_str
                    if final_drop_resched:
                        new_d_date_iso, _ = extract_date_and_slot_12h(final_drop_resched)
                        pd_updates["drop_req_time"] = final_drop_resched
                        pd_updates["drop_commitment_time"] = format_commitment_window(final_drop_resched)
                        if new_d_date_iso and old_d_date_iso and new_d_date_iso != old_d_date_iso:
                            pd_updates["drop_duty_card_shared_at"] = ""
                            pd_updates["drop_duty_card_shared_by"] = ""
                            if not drop_alloc_changed:
                                pd_updates["allocated_drop_person"] = ""
                    conn.execute(
                        "UPDATE customers SET appointment_date = ? WHERE id = ?",
                        (reschedule_dt, cust_row["id"]),
                    )
                if pickup_status:
                    pd_updates["pickup_status"] = pickup_status
                if drop_status:
                    pd_updates["drop_status"] = drop_status
                if "delay_reason" in data or delay_reason:
                    pd_updates["delay_reason"] = delay_reason

                if "done" in pickup_status.lower():
                    pd_updates["actual_pickup_time"] = now_str
                    existing_adv = str((pd_row["allocated_advisor"] if pd_row else "") or "").strip()
                    branch_nm = normalize_branch_label(str((pd_row["branch"] if pd_row else "") or cust_row["branch"] or "Rathinam Nagar").strip()) or "Rathinam Nagar"
                    if existing_adv:
                        adv_br_r = conn.execute(
                            "SELECT branch FROM advisors WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) LIMIT 1",
                            (existing_adv,),
                        ).fetchone()
                        if adv_br_r and normalize_branch_label(adv_br_r["branch"] or "").lower() != branch_nm.lower():
                            existing_adv = ""
                    if existing_adv:
                        assigned_adv_name = existing_adv
                        assigned_adv_mob = get_advisor_mobile_mapping(conn).get(existing_adv.lower(), "")
                    else:
                        model_pd = str((pd_row["model"] if pd_row else "") or cust_row["model"] or "").strip()
                        assigned_adv_name, assigned_adv_mob = pick_next_advisor_round_robin(conn, branch_nm, model_str=model_pd)
                        if assigned_adv_name:
                            pd_updates["allocated_advisor"] = assigned_adv_name
                            pd_updates["advisor_assigned_status"] = "Pending Job Card"
                            pd_updates["advisor_assigned_time"] = now_str

                if "done" in drop_status.lower() or "delivered" in drop_status.lower():
                    pd_updates["actual_drop_time"] = now_str

                if drop_alloc_changed and _can_edit_pd_staff and not (pd_row and str(pd_row["drop_otp"] or "").strip()):
                    pd_updates["drop_otp"] = generate_4digit_otp()
                    pd_updates["drop_otp_status"] = "Generated"

                _, saved_pd = sync_pickup_drop_row(conn, cust_row, pd_updates, allow_external_geo=False)
                cust_dict_pd = customer_row_to_sheet_dict(cust_row)
                deliv_msgs = compose_pickup_otp_messages(saved_pd, cust_row=cust_dict_pd)
                dropping_person_msg = deliv_msgs.get("dropping_person_message", "")
                cust_delivery_msg = deliv_msgs.get("customer_delivery_message", "")
                out_drop_otp = str(saved_pd.get("drop_otp") or "").strip()

                if "done" in pickup_status.lower():
                    from pickup_drop import _compose_pd_messages
                    advisor_msg, customer_msg = _compose_pd_messages(
                        saved_pd,
                        cust_dict_pd,
                        adv_name=assigned_adv_name,
                        adv_mob=assigned_adv_mob,
                        tech_name=allocated_person or saved_pd.get("allocated_technician", ""),
                        branch_name=card_branch_norm or str(saved_pd.get("branch") or "Rathinam Nagar"),
                    )

            set_c_sql = ", ".join(f"{k} = ?" for k in cust_updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_c_sql} WHERE id = ?",
                list(cust_updates.values()) + [cust_row["id"]],
            )
            if len(cust_updates) > 1:
                log_followup_transition(
                    conn,
                    cust_row,
                    action_type="pd_allocation_update",
                    actor_name=str(session.get("user_name") or "").strip(),
                    actor_role=str(session.get("user_role") or "staff").strip(),
                    updates_applied=cust_updates,
                    notes=remarks or pickup_status or drop_status or "P&D allocation updated",
                )

        _sp = locals().get("saved_pd") or {}
        return jsonify({
            "status": "success",
            "message": "Pickup allocation / location / status updated!",
            "reschedule_stage": resched_stage,
            "allocated_technician": str(_sp.get("allocated_technician") or "") if _sp else "",
            "allocated_drop_person": str(_sp.get("allocated_drop_person") or "") if _sp else "",
            "pd_mode": str(_sp.get("pd_mode") or "") if _sp else "",
            "pickup_req_time": str(_sp.get("pickup_req_time") or "") if _sp else "",
            "drop_req_time": str(_sp.get("drop_req_time") or "") if _sp else "",
            "duty_card_shared_at": str(_sp.get("duty_card_shared_at") or "") if _sp else "",
            "duty_card_shared_by": str(_sp.get("duty_card_shared_by") or "") if _sp else "",
            "drop_duty_card_shared_at": str(_sp.get("drop_duty_card_shared_at") or "") if _sp else "",
            "drop_duty_card_shared_by": str(_sp.get("drop_duty_card_shared_by") or "") if _sp else "",
            "allocated_advisor": assigned_adv_name,
            "advisor_mobile": assigned_adv_mob,
            "advisor_message": advisor_msg,
            "customer_message": customer_msg,
            "customer_delivery_message": locals().get("cust_delivery_msg", ""),
            "dropping_person_message": locals().get("dropping_person_msg", ""),
            "drop_otp": locals().get("out_drop_otp", ""),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/revised_booking/<int:row_index>", methods=["GET", "POST"])
def revised_booking_page(row_index):
    init_db()
    with db_session() as conn:
        cust_row = get_customer_by_ref(conn, row_index)
        if not cust_row:
            return "Customer link is invalid or expired.", 404

        cce_mob_map = get_cce_mobile_mapping(conn)
        cust_data = customer_row_to_sheet_dict(cust_row, cce_mobile_map=cce_mob_map)
        cce_name = str(cust_data.get("CCE Name") or "").strip()
        cce_mobile = str(cust_data.get("CCE Mobile") or cce_mob_map.get(cce_name.lower(), "") or get_dynamic_super_admin_whatsapp(conn)).strip()
        cust_data["CCE Mobile"] = cce_mobile

        mobiles = extract_customer_mobiles(cust_data)
        _rb_sun = get_dealer_sunday_policy(conn=conn)
        _tom = (datetime.now() + timedelta(days=1)).date()
        min_date = (skip_sunday_date(_tom) if _rb_sun["mode"] == "closed" else _tom).strftime("%Y-%m-%d")

        pd_row = get_existing_pickup_row(conn, cust_row)
        has_prev_pickup = bool(pd_row)
        allow_revised_pickup = (str(pd_row["allow_revised"] or "Yes").strip().lower() != "no") if pd_row else True
        prev_pickup_date = str(pd_row["pickup_req_time"] or "").strip() if pd_row else ""

        if request.method == "POST":
            selected_branch = request.form.get("branch", "").strip() or str(cust_data.get("Branch") or "").strip()
            pickup_req = request.form.get("pickup_required", "இல்லை").strip() if allow_revised_pickup else "இல்லை"
            type_of_request = request.form.get("type_of_request", "").strip()
            is_p_only = type_of_request.lower() == "pickup only"
            vehicle_condition = request.form.get("vehicle_condition", "Running Condition").strip()
            new_mobile = request.form.get("new_mobile", "").strip()
            cust_address = request.form.get("customer_address", "").strip()
            landmark = request.form.get("landmark", "").strip()
            p_loc = request.form.get("pickup_location", "").strip()
            d_mode = request.form.get("drop_location_mode", "same").strip()
            d_loc = "" if is_p_only else (p_loc if d_mode == "same" else request.form.get("dropping_location", "").strip())
            p_chg = request.form.get("pickup_charge", "").strip()
            d_chg = "" if is_p_only else request.form.get("drop_charge", "").strip()
            t_chg = request.form.get("total_pd_charge", "").strip()

            from db import get_dealer_branding
            _rb_brand = get_dealer_branding(conn)
            _rb_valid_branches = [str(b.get("name") or "").strip() for b in (_rb_brand.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
            if not _rb_brand.get("has_branches") and _rb_valid_branches:
                if not selected_branch or selected_branch not in _rb_valid_branches:
                    selected_branch = _rb_valid_branches[0]
            elif _rb_valid_branches and selected_branch not in _rb_valid_branches:
                return render_template(
                    "revised_booking.html",
                    cust=cust_data,
                    row_index=cust_row["id"],
                    cce_mobile=cce_mobile,
                    mobiles=mobiles,
                    min_date=min_date,
                    has_prev_pickup=has_prev_pickup,
                    allow_revised_pickup=allow_revised_pickup,
                    prev_pickup_date=prev_pickup_date,
                    error_msg=f"கிளையைத் ({' / '.join(_rb_valid_branches)}) தேர்ந்தெடுக்கவும்.",
                )

            p_req_time = ""
            d_req_time = ""
            reentry_appt_str = ""

            with pd_slot_transaction(conn):
                if pickup_req == "ஆம்":
                    if is_p_only:
                        p_date = request.form.get("pickup_date")
                        p_time = request.form.get("pickup_time")
                        if not p_date or not p_time:
                            return render_template("revised_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, has_prev_pickup=has_prev_pickup, allow_revised_pickup=allow_revised_pickup, prev_pickup_date=prev_pickup_date, error_msg="பிக்கப் தேதி மற்றும் நேரத்தைத் தேர்ந்தெடுக்கவும்.")
                        ok_sch, err_sch, _ = validate_pd_schedule_slots(
                            conn, branch=selected_branch, pickup_date=p_date, pickup_time=p_time,
                            pickup_required=True, type_of_request="Pickup Only", exclude_customer_id=cust_row["id"],
                        )
                        if not ok_sch:
                            return render_template("revised_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, has_prev_pickup=has_prev_pickup, allow_revised_pickup=allow_revised_pickup, prev_pickup_date=prev_pickup_date, error_msg=err_sch)
                        p_req_time = f"{p_date} {p_time}"
                        reentry_appt_str = p_req_time
                    else:
                        type_of_request = "Pickup & Drop"
                        p_date = request.form.get("pickup_date")
                        p_time = request.form.get("pickup_time")
                        d_date = request.form.get("drop_date")
                        d_time = request.form.get("drop_time")
                        if not p_date or not p_time or not d_date or not d_time:
                            return render_template("revised_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, has_prev_pickup=has_prev_pickup, allow_revised_pickup=allow_revised_pickup, prev_pickup_date=prev_pickup_date, error_msg="பிக்கப் மற்றும் டிராப்பிங் தேதி/நேரத்தைத் தேர்ந்தெடுக்கவும்.")
                        ok_sch, err_sch, _ = validate_pd_schedule_slots(
                            conn, branch=selected_branch, pickup_date=p_date, pickup_time=p_time,
                            drop_date=d_date, drop_time=d_time, pickup_required=True, type_of_request="Pickup & Drop",
                            exclude_customer_id=cust_row["id"],
                        )
                        if not ok_sch:
                            return render_template("revised_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, has_prev_pickup=has_prev_pickup, allow_revised_pickup=allow_revised_pickup, prev_pickup_date=prev_pickup_date, error_msg=err_sch)
                        p_req_time = f"{p_date} {p_time}"
                        d_req_time = f"{d_date} {d_time}"
                        reentry_appt_str = p_req_time
                else:
                    a_date = request.form.get("appointment_date")
                    a_time = request.form.get("appointment_time")
                    if not a_date or not a_time:
                        return render_template("revised_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, has_prev_pickup=has_prev_pickup, allow_revised_pickup=allow_revised_pickup, prev_pickup_date=prev_pickup_date, error_msg="ரீ-என்ட்ரி சர்வீஸ் தேதி மற்றும் நேரத்தைத் தேர்ந்தெடுக்கவும்.")
                    ok_sch, err_sch, _ = validate_pd_schedule_slots(
                        conn, branch=selected_branch, appt_date=a_date, appt_time=a_time,
                        pickup_required=False, exclude_customer_id=cust_row["id"],
                    )
                    if not ok_sch:
                        return render_template("revised_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, has_prev_pickup=has_prev_pickup, allow_revised_pickup=allow_revised_pickup, prev_pickup_date=prev_pickup_date, error_msg=err_sch)
                    reentry_appt_str = f"{a_date} {a_time}"

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            has_prior_appt = bool(
                str(cust_row["appointment_date"] or "").strip()
                or str(cust_row["reentry_due_date"] or "").strip()
            )
            if has_prior_appt:
                updates = {
                    "branch": selected_branch,
                    "reentry_creation_date": now_str,
                    "reentry_creation_through": "Online (Revised)",
                    "reentry_due_date": reentry_appt_str,
                    "reentry_status": "Pending",
                    "appointment_date": reentry_appt_str,
                    "current_status": f"Re Entry Appointment Fixed ({reentry_appt_str}) - Online",
                    "updated_at": now_str,
                }
            else:
                updates = {
                    "branch": selected_branch,
                    "contacted_status": "Appointment Fixed",
                    "appointment_date": reentry_appt_str,
                    "current_status": f"Appointment Fixed ({reentry_appt_str}) - Online",
                    "updated_at": now_str,
                }
            if cust_address:
                updates["address"] = cust_address
            if landmark:
                updates["landmark"] = landmark
            if new_mobile:
                c_new = clean_mobile_str(new_mobile)
                if c_new and c_new not in mobiles:
                    for col_name in ("mobile_2", "mobile_3", "mobile_4"):
                        if not str(cust_row[col_name] or "").strip():
                            updates[col_name] = c_new
                            break

            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
            log_followup_transition(
                conn,
                cust_row,
                action_type="revised_online_booking",
                actor_name="Online Customer",
                actor_role="customer",
                updates_applied=updates,
                notes=f"Revised booking ({selected_branch}, {reentry_appt_str})",
            )

            if pickup_req == "ஆம்":
                def _opt_num(v):
                    try:
                        return float(v) if str(v or "").strip() != "" else None
                    except Exception:
                        return None

                pd_updates = {
                    "branch": selected_branch,
                    "vehicle_condition": vehicle_condition,
                    "revised_created_through": "Online (Revised)",
                    "revised_request_type": type_of_request or "Pickup & Drop",
                    "type_of_request": type_of_request or "Pickup & Drop",
                    "revised_created_time": now_str,
                    "revised_pickup_req_date": p_req_time,
                    "revised_pickup_commitment_date": format_commitment_window(p_req_time) if p_req_time else "",
                    "revised_pickup_status": "Revised Scheduled",
                    "pickup_req_time": p_req_time,
                    "pickup_commitment_time": format_commitment_window(p_req_time) if p_req_time else "",
                    "drop_req_time": d_req_time,
                    "drop_commitment_time": format_commitment_window(d_req_time) if d_req_time else "",
                    "pickup_location": p_loc,
                    "dropping_location": d_loc,
                    "pickup_charge": _opt_num(p_chg),
                    "drop_charge": _opt_num(d_chg),
                    "total_pd_charge": _opt_num(t_chg),
                }
                updated_cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cust_row["id"],)).fetchone()
                sync_pickup_drop_row(conn, updated_cust, pd_updates, allow_external_geo=False)

            from db import create_cce_overtake_alert
            create_cce_overtake_alert(
                conn,
                cce_name,
                "online_booking",
                cust_row=cust_row,
                title="🚨 புதிய Revised Online Booking வந்துள்ளது!",
                message=f"{cust_data.get('Customer Name') or 'Customer'} ({cust_data.get('Regn. No') or cust_data.get('Frame Number') or ''}) Revised Online Booking செய்துள்ளார்.\nBranch: {selected_branch} | Date: {reentry_appt_str}",
                payload={"branch": selected_branch, "appt_datetime": reentry_appt_str, "is_pickup_drop": pickup_req == "ஆம்"},
            )

            return render_template(
                "revised_booking_success.html",
                confirmed_date=reentry_appt_str,
                cust=cust_data,
                cce_mobile=cce_mobile,
            )

        return render_template(
            "revised_booking.html",
            cust=cust_data,
            row_index=cust_row["id"],
            cce_mobile=cce_mobile,
            mobiles=mobiles,
            min_date=min_date,
            has_prev_pickup=has_prev_pickup,
            allow_revised_pickup=allow_revised_pickup,
            prev_pickup_date=prev_pickup_date,
            error_msg="",
        )


@followup_bp.route("/api/master/vehicle_models", methods=["GET"])
def api_master_vehicle_models():
    """Return canonical TVS Master Vehicle Models (without variant/color clutter)."""
    return jsonify({"status": "success", "models": MASTER_TVS_MODELS})


_GUIDE_META_LOCK = threading.Lock()
_GUIDE_META_CACHE = {}


def _get_portal_guide_update_info():
    """Read portal guide manifest and content hash from templates/guide.html, cached by file mtime/size."""
    guide_path = os.path.join(BASE_DIR, "templates", "guide.html")
    try:
        st = os.stat(guide_path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {
            "guide_version": "unknown",
            "updated_at": "",
            "title": "போர்ட்டல் வழிகாட்டி (Portal Guide) புதுப்பிக்கப்பட்டுள்ளது!",
            "highlights": [],
        }
    with _GUIDE_META_LOCK:
        cached = _GUIDE_META_CACHE.get(guide_path)
        if cached and cached[0] == sig:
            return cached[1]
    try:
        with open(guide_path, "r", encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        raw = ""
    sha10 = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    manifest = {}
    m = re.search(r'<script[^>]+id="guideUpdateManifest"[^>]*>(.*?)</script>', raw, flags=re.S | re.I)
    if m:
        try:
            manifest = json.loads(m.group(1).strip()) or {}
        except Exception:
            manifest = {}
    base_ver = str(manifest.get("version") or "v1").strip()
    info = {
        "guide_version": f"{base_ver}__{sha10}",
        "updated_at": str(manifest.get("updated_at") or "").strip(),
        "title": str(manifest.get("title") or "போர்ட்டல் வழிகாட்டி (Portal Guide) புதுப்பிக்கப்பட்டுள்ளது!").strip(),
        "highlights": manifest.get("highlights") if isinstance(manifest.get("highlights"), list) else [],
    }
    with _GUIDE_META_LOCK:
        _GUIDE_META_CACHE[guide_path] = (sig, info)
    return info


def _current_portal_user_key():
    """Canonical staff key derived from active login session (or query/body fallback)."""
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_ident = str(session.get("login_id") or session.get("user_name") or "").strip().lower()
    if sess_role and sess_ident:
        return f"{sess_role}:{sess_ident}", sess_role
    return "", sess_role


def _ensure_portal_guide_acks_table(conn):
    """Ensure portal_guide_acks exists even before cold init refresh."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS portal_guide_acks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_key TEXT NOT NULL,
            guide_version TEXT NOT NULL,
            acked_at TEXT DEFAULT (datetime('now', 'localtime')),
            UNIQUE(user_key, guide_version)
        )
        """
    )


@followup_bp.route("/guide", methods=["GET"])
def portal_visual_guide():
    return render_template("guide.html")


@followup_bp.route("/api/portal/guide_update_status", methods=["GET"])
def api_portal_guide_update_status():
    """Return whether current logged-in staff has seen the latest Portal Guide version."""
    user_key, sess_role = _current_portal_user_key()
    info = _get_portal_guide_update_info()
    if not user_key:
        return jsonify({
            "status": "success",
            "has_update": False,
            "seen": True,
            **info,
            "user_key": "",
            "role": sess_role,
        })
    init_db()
    with db_session() as conn:
        _ensure_portal_guide_acks_table(conn)
        row = conn.execute(
            "SELECT 1 FROM portal_guide_acks WHERE user_key = ? AND guide_version = ? LIMIT 1",
            (user_key, info["guide_version"]),
        ).fetchone()
    seen = bool(row)
    return jsonify({
        "status": "success",
        "has_update": not seen,
        "seen": seen,
        **info,
        "user_key": user_key,
        "role": sess_role,
    })


@followup_bp.route("/api/portal/guide_update_ack", methods=["POST"])
def api_portal_guide_update_ack():
    """Record one-time acknowledgment after the staff clicks to view the updated Full Guide."""
    user_key, _ = _current_portal_user_key()
    if not user_key:
        return jsonify({"status": "error", "message": "User session required"}), 401
    data = request.get_json(silent=True) or {}
    info = _get_portal_guide_update_info()
    gv = str(data.get("guide_version") or info["guide_version"]).strip() or info["guide_version"]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    init_db()
    with db_session() as conn:
        _ensure_portal_guide_acks_table(conn)
        conn.execute(
            "INSERT OR IGNORE INTO portal_guide_acks (user_key, guide_version, acked_at) VALUES (?, ?, ?)",
            (user_key, gv, now_str),
        )
    return jsonify({"status": "success", "guide_version": gv, "user_key": user_key})


@followup_bp.route("/api/admin/self_check/card", methods=["POST"])
def api_self_check_card():
    """Diagnose and optionally auto-fix Card View / Schedule / Status mismatches for a Regn No or Frame No."""
    data = request.get_json() or {}
    q = clean_vehicle_id(data.get("query") or "")
    auto_fix = bool(data.get("auto_fix", False))
    if not q:
        return jsonify({"status": "error", "message": "Enter Registration No or Frame No!"}), 400

    init_db()
    today_iso = datetime.now().strftime("%Y-%m-%d")
    with db_session() as conn:
        sv_rows = conn.execute(
            """
            SELECT id, reg_no, frame_no, jc_no, job_card_date, inflow_date, delivery_date,
                   veh_out_time, jc_closed_time, jc_status, service_type, advisor_name,
                   branch, resolved_branch, has_s604, has_s605, sheet_type, is_pdi
            FROM service_vehicles
            WHERE UPPER(REPLACE(COALESCE(reg_no, ''), ' ', '')) = ?
               OR UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) = ?
               OR UPPER(REPLACE(COALESCE(jc_no, ''), '.0', '')) = ?
            ORDER BY job_card_date DESC, id DESC
            LIMIT 10
            """,
            (q, q, q),
        ).fetchall()

        stock_rows = []
        for sr in sv_rows:
            s_jc_iso = normalize_date_iso(sr["job_card_date"] or sr["inflow_date"])
            s_del_iso, s_is_del = _resolve_sv_delivery_status(sr)
            s_br = resolve_branch_by_jc_or_staff(
                conn, sr["jc_no"], "advisor", sr["advisor_name"], s_jc_iso,
                fallback_branch=sr["resolved_branch"] or sr["branch"] or "",
            ) or "Rathinam Nagar"
            s_st_low = str(sr["jc_status"] or "").strip().lower()
            s_closed_iso = normalize_date_iso(sr["jc_closed_time"]) if s_st_low in ("closed", "jc closed", "job card closed") else ""
            s_stored_del_iso = normalize_date_iso(sr["delivery_date"])
            if auto_fix:
                if (not sr["has_s605"]) and s_st_low not in ("", "closed", "jc closed", "job card closed") and str(sr["delivery_date"] or "").strip():
                    conn.execute("UPDATE service_vehicles SET delivery_date = '' WHERE id = ?", (sr["id"],))
                    fixed_actions.append(f"Cleared polluted delivery_date '{sr['delivery_date']}' on non-closed JC #{sr['jc_no']}.")
                elif s_closed_iso and (not s_stored_del_iso or s_stored_del_iso < s_closed_iso):
                    conn.execute("UPDATE service_vehicles SET delivery_date = ? WHERE id = ?", (s_closed_iso, sr["id"]))
                    fixed_actions.append(f"Updated JC #{sr['jc_no']} delivery_date -> '{s_closed_iso}' from JC Closed Time.")
            has_604 = bool(sr["has_s604"] or sr["sheet_type"] == "S604")
            if sr["is_pdi"] or "pdi" in str(sr["service_type"] or "").lower():
                open_st = "Excluded: PDI"
            elif "cancel" in s_st_low:
                open_st = "Excluded: Cancelled"
            elif not s_jc_iso or s_jc_iso < STOCK_CUTOFF_DATE:
                open_st = f"Excluded: JC Date ({s_jc_iso or '-'}) before cutoff"
            elif s_jc_iso == today_iso:
                open_st = "Today In (Not Opening)"
            elif s_jc_iso > today_iso:
                open_st = f"Excluded: Future JC Date ({s_jc_iso})"
            elif s_is_del and s_del_iso and s_del_iso < today_iso:
                open_st = f"Excluded: Delivered before today ({s_del_iso})"
            elif not has_604 and not (s_is_del and s_del_iso == today_iso):
                open_st = "Excluded: has_s604 = 0 (No S604)"
            else:
                open_st = f"Included in Opening Stock ({s_br})"
            stock_rows.append({
                "jc_no": sr["jc_no"] or "-",
                "jc_date": s_jc_iso or "-",
                "jc_status": sr["jc_status"] or "-",
                "jc_closed_time": sr["jc_closed_time"] or "-",
                "delivery_date": sr["delivery_date"] or "-",
                "veh_out_time": sr["veh_out_time"] or "-",
                "has_s604": int(sr["has_s604"] or 0),
                "has_s605": int(sr["has_s605"] or 0),
                "branch": s_br,
                "eff_delivery": s_del_iso if s_is_del else "In Workshop",
                "opening_status": open_st,
            })

        rows = conn.execute(
            """
            SELECT * FROM customers
            WHERE UPPER(REPLACE(COALESCE(reg_no, ''), ' ', '')) = ?
               OR UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) = ?
            ORDER BY id DESC
            """,
            (q, q),
        ).fetchall()
        if not rows and not stock_rows:
            return jsonify({"status": "error", "message": f"No customer card or workshop JC found for '{q}'."}), 404
        if not rows:
            if auto_fix and fixed_actions:
                conn.commit()
            return jsonify({
                "status": "success",
                "customer": {"reg_no": q, "customer_name": "Workshop JC Only", "current_status": "No Follow-up Card"},
                "issues": [],
                "fixed_actions": fixed_actions,
                "stock_rows": stock_rows,
                "healthy": True,
            })

        from service_schedule import compute_vehicle_service_plan
        issues = []
        fixed_actions = []

        # Check duplicate open rows
        open_rows = [
            r for r in rows
            if not any(t in str(r["current_status"] or "").lower() for t in ("service done", "blacklisted", "dropped", "cancel", "skipped", "not interested"))
        ]
        if len(open_rows) > 1:
            issues.append(f"Duplicate open cards found ({len(open_rows)} rows: IDs {[r['id'] for r in open_rows]}).")
            if auto_fix:
                keep_id = open_rows[0]["id"]
                for dup_r in open_rows[1:]:
                    conn.execute("DELETE FROM customers WHERE id = ?", (dup_r["id"],))
                fixed_actions.append(f"Removed {len(open_rows) - 1} duplicate open row(s), kept ID {keep_id}.")

        r = dict(rows[0])
        cid = r["id"]
        fk = clean_vehicle_id(r.get("frame_no")).upper()
        rk = clean_vehicle_id(r.get("reg_no")).upper()
        sd_iso = normalize_date_iso(r.get("sale_date"))
        lsd_iso = normalize_date_iso(r.get("last_service_date"))
        sdd_iso = normalize_date_iso(r.get("service_due_date"))
        cur_st = str(r.get("current_status") or "").strip()
        cur_st_low = cur_st.lower()

        # 1. Impossible last_service_date (< sale_date or > today)
        if lsd_iso and ((sd_iso and lsd_iso < sd_iso) or lsd_iso > today_iso):
            issues.append(f"Invalid Last Service Date ({lsd_iso}) vs Sale Date ({sd_iso or 'N/A'}) / Today ({today_iso}).")
            if auto_fix:
                svs = conn.execute(
                    """
                    SELECT job_card_date, service_type, km FROM service_vehicles
                    WHERE COALESCE(is_pdi, 0) = 0
                      AND ((? != '' AND UPPER(TRIM(frame_no)) = ?) OR (? != '' AND UPPER(TRIM(reg_no)) = ?))
                      AND (? = '' OR job_card_date >= ?) AND job_card_date <= ?
                    ORDER BY job_card_date ASC
                    """,
                    (fk, fk, rk, rk, sd_iso, sd_iso, today_iso),
                ).fetchall()
                hist = []
                new_lsd, new_lst, new_km = "", "", ""
                for sv in svs:
                    jd = parse_date_obj(sv["job_card_date"])
                    if jd:
                        hist.append({"jc_date": jd, "service_type": sv["service_type"], "km": str(sv["km"] or "").split(".")[0]})
                        new_lsd = jd.isoformat()
                        new_lst = str(sv["service_type"] or "").strip()
                        new_km = str(sv["km"] or "").split(".")[0]
                plan = compute_vehicle_service_plan(r.get("model") or "", sd_iso, hist, frame_no=fk)
                conn.execute(
                    "UPDATE customers SET last_service_date=?, last_service_type=?, last_service_km=?, service_type=?, service_due_date=? WHERE id=?",
                    (new_lsd, new_lst, new_km, plan["service_type"], plan["service_due_date"], cid),
                )
                fixed_actions.append(f"Corrected Last Service Date -> '{new_lsd or 'Cleared'}', Due Date -> {plan['service_due_date']}.")

        # 2. Schedule / Due Date mismatch for Not Started cards
        if cur_st_low in ("", "follow-up not started") and sd_iso:
            plan = compute_vehicle_service_plan(r.get("model") or "", sd_iso, [], frame_no=fk)
            if not lsd_iso and (sdd_iso != plan["service_due_date"] or str(r.get("service_type") or "").strip() != plan["service_type"]):
                issues.append(f"Schedule mismatch: DB has {r.get('service_type')} ({sdd_iso}), Expected {plan['service_type']} ({plan['service_due_date']}).")
                if auto_fix:
                    conn.execute(
                        "UPDATE customers SET service_type=?, service_due_date=? WHERE id=?",
                        (plan["service_type"], plan["service_due_date"], cid),
                    )
                    fixed_actions.append(f"Updated Schedule -> {plan['service_type']} ({plan['service_due_date']}).")

        # 3. Blacklist status mismatch
        bl_st = str(r.get("blacklist_status") or "").strip()
        if cur_st_low == "blacklisted" and bl_st:
            issues.append(f"Card shows plain 'Blacklisted' instead of '{bl_st}'.")
            if auto_fix:
                conn.execute("UPDATE customers SET current_status=? WHERE id=?", (bl_st, cid))
                fixed_actions.append(f"Updated status to '{bl_st}'.")
        elif bl_st and "blacklisted" not in cur_st_low and not ("pending" in cur_st_low and "audit" in cur_st_low):
            issues.append(f"Stale Blacklist flag '{bl_st}' on active status '{cur_st}'.")
            if auto_fix:
                conn.execute("UPDATE customers SET blacklist_status='' WHERE id=?", (cid,))
                fixed_actions.append("Cleared stale blacklist_status.")

        # 4. S605 Service Done not synced
        if "service done" not in cur_st_low:
            sv_done = conn.execute(
                """
                SELECT jc_no, job_card_date, service_type FROM service_vehicles
                WHERE COALESCE(has_s605, 0) = 1 AND COALESCE(is_pdi, 0) = 0
                  AND ((? != '' AND UPPER(TRIM(frame_no)) = ?) OR (? != '' AND UPPER(TRIM(reg_no)) = ?))
                  AND (? = '' OR job_card_date >= ?)
                ORDER BY job_card_date DESC LIMIT 1
                """,
                (fk, fk, rk, rk, sd_iso, sd_iso),
            ).fetchone()
            if sv_done and (not lsd_iso or sv_done["job_card_date"] > lsd_iso):
                issues.append(f"S605 JC #{sv_done['jc_no']} ({sv_done['job_card_date']}) found in Workshop, but card is still '{cur_st or 'Not Started'}'.")
                if auto_fix:
                    conn.execute(
                        "UPDATE customers SET current_status='Service Done Without Appointment', actual_service_date=?, last_service_date=? WHERE id=?",
                        (sv_done["job_card_date"], sv_done["job_card_date"], cid),
                    )
                    fixed_actions.append(f"Synced Service Done from JC #{sv_done['jc_no']} ({sv_done['job_card_date']}).")

        if auto_fix and fixed_actions:
            conn.commit()

        return jsonify({
            "status": "success",
            "customer": {
                "id": cid, "reg_no": rk, "frame_no": fk, "customer_name": r.get("customer_name"),
                "cce_name": r.get("cce_name"), "current_status": cur_st or "Follow-up Not Started",
                "sale_date": sd_iso, "last_service_date": lsd_iso, "service_due_date": sdd_iso,
            },
            "issues": issues,
            "fixed_actions": fixed_actions,
            "stock_rows": stock_rows,
            "healthy": len(issues) == 0,
        })


@followup_bp.route("/api/admin/self_check/stock", methods=["POST"])
def api_self_check_stock():
    """Verify Portal Opening/Closing Stock against DMS numbers and diagnose/reconcile mismatches."""
    data = request.get_json() or {}
    branch = str(data.get("branch") or "").strip()
    dms_open = data.get("dms_opening")
    dms_close = data.get("dms_closing")
    auto_fix = bool(data.get("auto_fix", False))

    init_db()
    today_iso = datetime.now().strftime("%Y-%m-%d")
    with db_session() as conn:
        fixed_actions = []
        if auto_fix:
            # 0. Heal any S904-only rows that previously stored Technician JC End Time in jc_closed_time
            conn.execute(
                """
                UPDATE service_vehicles
                SET job_completed_at = CASE WHEN TRIM(COALESCE(job_completed_at, '')) = '' THEN jc_closed_time ELSE job_completed_at END,
                    jc_closed_time = '',
                    delivery_date = ''
                WHERE COALESCE(has_s604, 0) = 0
                  AND COALESCE(has_s605, 0) = 0
                  AND sheet_type = 'S904'
                  AND (TRIM(COALESCE(jc_closed_time, '')) != '' OR TRIM(COALESCE(delivery_date, '')) != '')
                """
            )
            # 0b. Normalize abbreviated Running Repair labels ('R Repair', etc.) stored by earlier S904 uploads
            cur_rr = conn.execute(
                """
                UPDATE service_vehicles
                SET service_type = 'Running Repair',
                    service_category = 'Paid Service'
                WHERE LOWER(TRIM(COALESCE(service_type, ''))) IN ('r repair', 'r/repair', 'r-repair', 'r.repair', 'rrepair', 'r / repair', 'running rep')
                """
            )
            rr_healed = cur_rr.rowcount or 0
            # 1. Clear polluted delivery_date on non-closed S604-only rows (Unallocated / Allocated / Job Completed)
            cur_clr = conn.execute(
                """
                UPDATE service_vehicles
                SET delivery_date = '',
                    jc_closed_time = CASE WHEN LOWER(TRIM(COALESCE(jc_status, ''))) NOT IN ('', 'closed', 'jc closed', 'job card closed') THEN '' ELSE jc_closed_time END
                WHERE COALESCE(has_s605, 0) = 0
                  AND LOWER(TRIM(COALESCE(jc_status, ''))) NOT IN ('', 'closed', 'jc closed', 'job card closed')
                  AND (TRIM(COALESCE(delivery_date, '')) != '' OR TRIM(COALESCE(jc_closed_time, '')) != '')
                """
            )
            clr_cnt = cur_clr.rowcount or 0
            # 2. Reconcile S604 Closed rows missing delivery_date or carrying an older stale delivery_date (< jc_closed_time)
            upd = 0
            for sr_cl in conn.execute(
                """
                SELECT id, jc_closed_time, delivery_date, veh_out_time, jc_status, has_s605 FROM service_vehicles
                WHERE (LOWER(TRIM(COALESCE(jc_status, ''))) IN ('closed', 'jc closed', 'job card closed') AND TRIM(COALESCE(jc_closed_time, '')) != '')
                   OR (COALESCE(has_s605, 0) = 1 AND TRIM(COALESCE(veh_out_time, '')) != '')
                """
            ).fetchall():
                st_l = str(sr_cl["jc_status"] or "").strip().lower()
                d_iso_cl = normalize_date_iso(sr_cl["jc_closed_time"]) if st_l in ("closed", "jc closed", "job card closed") else normalize_date_iso(sr_cl["veh_out_time"])
                cur_del_iso = normalize_date_iso(sr_cl["delivery_date"])
                if d_iso_cl and d_iso_cl <= today_iso and (not cur_del_iso or cur_del_iso < d_iso_cl):
                    conn.execute("UPDATE service_vehicles SET delivery_date = ? WHERE id = ?", (d_iso_cl, sr_cl["id"]))
                    upd += 1
            if clr_cnt or upd or rr_healed:
                conn.commit()
                invalidate_analytics_cache()
                if rr_healed:
                    fixed_actions.append(f"Normalized {rr_healed} abbreviated 'R Repair' row(s) to 'Running Repair'.")
                if clr_cnt:
                    fixed_actions.append(f"Cleared polluted delivery_date on {clr_cnt} non-closed (Unallocated/Allocated/Job Completed) row(s).")
                if upd:
                    fixed_actions.append(f"Synced delivery_date on {upd} S604 Closed row(s).")

        ws_rows, ws_details, today_iso = _compute_workshop_stock_data(conn, branch_filter=branch)
        grand = next((x for x in ws_rows if x.get("is_grand")), {})
        portal_open = int(grand.get("open_total") or 0)
        portal_in = int(grand.get("today_in") or 0)
        portal_del = int(grand.get("del_total") or 0)
        portal_close = int(grand.get("close_total") or 0)
        open_veh_list = [
            {
                "jc_no": d.get("jc_no") or "-",
                "reg_no": d.get("reg_no") or "-",
                "jc_date": d.get("jc_date") or "-",
                "jc_status": d.get("jc_status") or "-",
                "advisor": d.get("advisor") or "-",
                "job_type": d.get("job_type") or "-",
            }
            for d in (ws_details or [])
            if any(str(b or "").startswith("open_") for b in (d.get("buckets") or []))
        ]

        br_clause = "AND LOWER(COALESCE(resolved_branch, branch, '')) LIKE ?" if branch else ""
        br_args = [f"%{branch.lower().split()[0]}%"] if branch else []
        job_comp_open = conn.execute(
            f"""
            SELECT jc_no, reg_no, job_card_date FROM service_vehicles
            WHERE COALESCE(has_s604,0)=1 AND COALESCE(has_s605,0)=0
              AND LOWER(COALESCE(jc_status,'')) LIKE '%job completed%'
              AND job_card_date >= ? {br_clause}
            ORDER BY job_card_date DESC LIMIT 20
            """,
            [STOCK_CUTOFF_DATE] + br_args,
        ).fetchall()

        open_diff = (portal_open - int(dms_open)) if str(dms_open or "").strip() != "" else None
        close_diff = (portal_close - int(dms_close)) if str(dms_close or "").strip() != "" else None
        reasons = []
        if open_diff:
            reasons.append(f"Opening Stock difference: Portal {portal_open} vs DMS {dms_open} ({open_diff:+d}). Check if carryover S605 invoices were billed today with yesterday's Veh Out Time.")
        if close_diff:
            reasons.append(f"Closing Stock difference: Portal {portal_close} vs DMS {dms_close} ({close_diff:+d}). Check if latest S604/S605 was uploaded.")
        if job_comp_open:
            reasons.append(f"{len(job_comp_open)} 'Job Completed' (unbilled) JC(s) are correctly held in Open Stock (never counted as Delivered): {[r['jc_no'] for r in job_comp_open[:6]]}.")

        return jsonify({
            "status": "success",
            "branch": branch or "All Branches",
            "as_on": today_iso,
            "portal": {"open": portal_open, "in": portal_in, "del": portal_del, "close": portal_close},
            "open_diff": open_diff,
            "close_diff": close_diff,
            "reasons": reasons,
            "fixed_actions": fixed_actions,
            "portal_open_vehicles": open_veh_list,
        })


@followup_bp.route("/api/admin/self_check/same_day_misuse", methods=["POST"])
def api_self_check_same_day_misuse():
    """Scan (and optionally reverse) same-day / before-due Follow-up, Call Back & Reschedule misuse."""
    data = request.get_json() or {}
    auto_fix = bool(data.get("auto_fix", False))
    init_db()
    with db_session() as conn:
        res = audit_and_reverse_same_day_misuse(conn, apply_fix=auto_fix)
    return jsonify({"status": "success", **res})


@followup_bp.route("/api/followup/sources", methods=["GET"])
def get_followup_sources():
    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute(
                "SELECT DISTINCT TRIM(source) AS s FROM customers WHERE TRIM(COALESCE(source, '')) != ''"
            ).fetchall()
            sources = sorted({str(r["s"]).strip() for r in rows if str(r["s"]).strip().lower() not in {"nan", "source"}})
        return jsonify({"status": "success", "sources": sources})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/followup/cce_list", methods=["GET"])
def get_cce_list():
    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute(
                "SELECT DISTINCT TRIM(cce_name) AS c FROM customers WHERE TRIM(COALESCE(cce_name, '')) != ''"
            ).fetchall()
            cces = sorted({str(r["c"]).strip() for r in rows if str(r["c"]).strip().lower() not in {"nan", "cce", "cce name"}})
        return jsonify({"status": "success", "cce_list": cces})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



_PROMOTE_90D_STATE = {"last": 0.0}
_PROMOTE_90D_LOCK = threading.Lock()


_SV_KM_HIST_CACHE = {"sig": None, "data": {}}


def _maybe_promote_due_90d(min_interval_sec=300):
    """The 90-day promotion is a date-based batch write; running it on every list load (as before)
    cost seconds per request and held the write lock. Run it at most every 5 minutes per process."""
    now = time.time()
    with _PROMOTE_90D_LOCK:
        if now - _PROMOTE_90D_STATE["last"] < min_interval_sec:
            return
        _PROMOTE_90D_STATE["last"] = now
    try:
        from upload import promote_due_90d_customers
        promote_due_90d_customers(skip_repair=True)
    except Exception:
        pass


@followup_bp.route("/api/followup/customers", methods=["GET"])
def get_followup_customers():
    source_filter = str(request.args.get("source", "")).strip()
    cce_filter = str(request.args.get("cce", "")).strip()
    role_filter = str(request.args.get("role", "")).strip().lower()
    user_name_filter = str(request.args.get("user_name", "")).strip().lower()
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_name = str(session.get("user_name") or "").strip().lower()
    if sess_role == "cce" and sess_name:
        role_filter = "cce"
        user_name_filter = sess_name
        cce_filter = sess_name
    elif sess_role == "advisor" and sess_name:
        role_filter = "advisor"
        user_name_filter = sess_name
        cce_filter = ""
        source_filter = ""
    search_q = str(request.args.get("search", "")).strip().lower()
    pd_only_flag = str(request.args.get("pd_only") or "").strip() == "1"
    raw_page = request.args.get("page")
    raw_limit = request.args.get("limit")
    page_num = max(1, int(raw_page)) if str(raw_page or "").isdigit() else None
    page_limit = max(1, min(500, int(raw_limit))) if str(raw_limit or "").isdigit() else 50

    init_db()
    try:
        _maybe_promote_due_90d(0 if str(request.args.get("refresh") or "") == "1" else 300)
        with db_session() as conn:
            cce_vis_limit = _get_cce_visible_cards_limit(conn)
            ensure_one_time_dup_cleanup(conn)
            auto_revert_expired_temp_cce(conn)
            cce_mapping = get_cce_mobile_mapping(conn)
            adv_mob_map = get_advisor_mobile_mapping(conn)
            tech_lookup = get_tech_mobile_lookup(conn)

            # Auto-heal any contradictory rows: P&D Confirmed but Customer still 'Follow-up Not Started'
            contradict_rows = conn.execute(
                """
                SELECT pd.customer_id, pd.pickup_req_time, pd.source, pd.branch AS pd_branch,
                       c.id AS cid, c.current_status, c.f1_date, c.f1_status, c.contacted_status,
                       c.appointment_date, c.appointment_through, c.appointment_calling_date
                FROM pickup_drop pd
                JOIN customers c ON c.id = pd.customer_id
                WHERE LOWER(TRIM(COALESCE(pd.booking_confirmation_status, ''))) = 'confirmed'
                  AND (TRIM(COALESCE(c.current_status, '')) = '' OR LOWER(TRIM(c.current_status)) IN ('follow-up not started', 'not started'))
                """
            ).fetchall()
            if contradict_rows:
                heal_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                for cr_h in contradict_rows:
                    p_req_h = str(cr_h["pickup_req_time"] or heal_now[:10]).strip()
                    src_h = str(cr_h["source"] or "Online Booking").strip()
                    conn.execute(
                        """
                        UPDATE customers
                        SET current_status = ?,
                            f1_date = CASE WHEN TRIM(COALESCE(f1_date,''))='' THEN ? ELSE f1_date END,
                            f1_status = CASE WHEN TRIM(COALESCE(f1_status,''))='' THEN 'Contacted' ELSE f1_status END,
                            contacted_status = CASE WHEN TRIM(COALESCE(contacted_status,''))='' THEN 'Appointment Fixed' ELSE contacted_status END,
                            appointment_calling_date = CASE WHEN TRIM(COALESCE(appointment_calling_date,''))='' THEN ? ELSE appointment_calling_date END,
                            appointment_date = CASE WHEN TRIM(COALESCE(appointment_date,''))='' THEN ? ELSE appointment_date END,
                            appointment_through = CASE WHEN TRIM(COALESCE(appointment_through,''))='' THEN ? ELSE appointment_through END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (f"Appointment Fixed (P&D: {p_req_h})", heal_now, heal_now, p_req_h, src_h, heal_now, cr_h["cid"]),
                    )

            # Build P&D lookup strictly from SQLite WITHOUT external Nominatim HTTP calls
            pd_by_cid = {}
            pd_by_reg = {}
            pd_by_name = {}
            psf_pd_list = []

            # Preload per-number call statuses & active wrong-number registry in 2 O(1) queries (no N+1)
            cps_by_cid = {}
            wn_by_cid = {}
            wn_by_reg = {}
            wn_by_frm = {}
            vr_by_cid = {}
            vr_by_reg = {}
            vr_by_frm = {}
            try:
                for cps_r in conn.execute("SELECT customer_id, phone_normalized, call_status, is_wrong_number, is_verified_right, is_new_dms_number, notes, updated_by, updated_at FROM customer_phone_statuses").fetchall():
                    ph_k = clean_mobile_str(cps_r["phone_normalized"])
                    if cps_r["customer_id"] and ph_k:
                        cps_by_cid.setdefault(cps_r["customer_id"], {})[ph_k] = dict(cps_r)
                        if int(cps_r["is_verified_right"] or 0) == 1 and not vr_by_cid.get(cps_r["customer_id"]):
                            vr_by_cid[cps_r["customer_id"]] = ph_k
                        if int(cps_r["is_wrong_number"] or 0) == 1:
                            wn_by_cid.setdefault(cps_r["customer_id"], set()).add(ph_k)
                for wn_r in conn.execute("SELECT customer_id, reg_no, frame_no, wrong_phone, verified_right_phone FROM wrong_numbers_registry WHERE is_active = 1").fetchall():
                    wp = clean_mobile_str(wn_r["wrong_phone"])
                    vrp = clean_mobile_str(wn_r["verified_right_phone"])
                    rk_w = clean_vehicle_id(wn_r["reg_no"]).upper()
                    fk_w = clean_vehicle_id(wn_r["frame_no"]).upper()
                    if wp:
                        if wn_r["customer_id"]:
                            wn_by_cid.setdefault(wn_r["customer_id"], set()).add(wp)
                        if rk_w:
                            wn_by_reg.setdefault(rk_w, set()).add(wp)
                        if fk_w:
                            wn_by_frm.setdefault(fk_w, set()).add(wp)
                    if vrp:
                        if wn_r["customer_id"] and not vr_by_cid.get(wn_r["customer_id"]):
                            vr_by_cid[wn_r["customer_id"]] = vrp
                        if rk_w and not vr_by_reg.get(rk_w):
                            vr_by_reg[rk_w] = vrp
                        if fk_w and not vr_by_frm.get(fk_w):
                            vr_by_frm[fk_w] = vrp
            except Exception:
                pass

            pd_sv_reg, pd_sv_frame = _build_sv_pd_jc_maps(conn)
            pd_rows = conn.execute("SELECT * FROM pickup_drop ORDER BY id ASC").fetchall()
            for pr in pd_rows:
                _p_st_chk = str(pr["pickup_status"] or "").strip().lower()
                _b_cs_chk = str(pr["booking_confirmation_status"] or "").strip().lower()
                # Converted P&D -> Self Walk-in Appointment: keep DB row for audit, but do NOT attach as active P&D card!
                if _b_cs_chk == "cancelled" and "walk-in" in _p_st_chk:
                    continue
                raw_src = str(pr["revised_created_through"] or pr["source"] or "").strip()
                conf_st = str(pr["booking_confirmation_status"] or ("Confirmed" if "cce" in raw_src.lower() else "Pending")).strip()
                req_t_raw = str(pr["revised_request_type"] or pr["type_of_request"] or "Pickup & Drop").strip()
                is_p_only = req_t_raw.lower() == "pickup only"

                p_req_raw = str(pr["revised_pickup_req_date"] or pr["pickup_req_time"] or "").strip()
                d_req_raw = "" if is_p_only else str(pr["drop_req_time"] or "").strip()
                # Anchor JC lookup to earliest of actual pickup date & scheduled pickup date so early pickups (e.g. picked up 28 Dec for 29 Dec appt) always match their JC!
                _act_pk_raw = str(pr["actual_pickup_time"] or "").strip() if "actual_pickup_time" in pr.keys() else ""
                _d_act_pk = parse_date_obj(_act_pk_raw)
                _d_req_pk = parse_date_obj(p_req_raw)
                _anchor_dt_pick = ""
                if _d_act_pk and _d_req_pk:
                    _anchor_dt_pick = format_date_iso(min(_d_act_pk, _d_req_pk))
                elif _d_act_pk:
                    _anchor_dt_pick = format_date_iso(_d_act_pk)
                else:
                    _anchor_dt_pick = p_req_raw or str(pr["created_at"] or "")
                sv_pd = _match_sv_for_pd(pd_sv_reg, pd_sv_frame, pr["reg_no"], pr["frame_no"], _anchor_dt_pick, strict_on_or_after=bool(_d_act_pk or _d_req_pk))
                p_comm_raw = str(pr["revised_pickup_commitment_date"] or pr["pickup_commitment_time"] or "").strip()
                d_comm_raw = "" if is_p_only else str(pr["drop_commitment_time"] or "").strip()

                p_win = (p_comm_raw or format_commitment_window(p_req_raw)) if (conf_st.lower() == "confirmed" or "cce" in raw_src.lower()) else ""
                d_win = "" if is_p_only else ((d_comm_raw or format_commitment_window(d_req_raw)) if (conf_st.lower() == "confirmed" or "cce" in raw_src.lower()) else "")

                alloc_tech_str = str(pr["allocated_technician"] or "").strip()
                alloc_drop_str = str(pr["allocated_drop_person"] or "").strip() if "allocated_drop_person" in pr.keys() else ""
                tech_contacts_bundle = extract_tech_contacts(conn, alloc_tech_str, alloc_drop_str, tech_lookup=tech_lookup)
                first_tech_mob = (tech_contacts_bundle["pickup"][0]["mobile"] if tech_contacts_bundle["pickup"] else "")
                drop_person_mob = (tech_contacts_bundle["drop"][0]["mobile"] if tech_contacts_bundle["drop"] else first_tech_mob)
                pd_mode_val = str(pr["pd_mode"] or "pair").strip() if "pd_mode" in pr.keys() else "pair"
                pd_mobs_all = []
                for pm_col in ("mobile_1", "mobile_2", "mobile_3", "mobile_4"):
                    if pm_col in pr.keys():
                        pv = clean_mobile_str(pr[pm_col])
                        if pv and pv not in pd_mobs_all:
                            pd_mobs_all.append(pv)
                raw_share_targets = []
                if "duty_card_share_targets_json" in pr.keys() and pr["duty_card_share_targets_json"]:
                    try:
                        raw_share_targets = json.loads(pr["duty_card_share_targets_json"])
                    except Exception:
                        raw_share_targets = []
                conf_pk_ph = clean_mobile_str(pr["confirmed_pickup_phone"]) if "confirmed_pickup_phone" in pr.keys() else ""
                duty_sig_val = build_pd_duty_sig(pr, pr["customer_id"] or (9000000 + int(pr["id"])), pr["branch"])

                alloc_adv_str = str(pr["allocated_advisor"] or "").strip()
                adv_mob_val = adv_mob_map.get(alloc_adv_str.lower(), "") if alloc_adv_str else ""

                raw_p_loc = str(pr["pickup_location"] or "").strip()
                raw_d_loc = str(pr["dropping_location"] or "").strip()

                # Cached / stored place labels ONLY (allow_external=False -> fast <1s)
                p_label = str(pr["pickup_place_name"] or "").strip()
                if not p_label and raw_p_loc:
                    p_label = get_place_display_for_location(raw_p_loc, allow_external=False)
                d_label = ""
                if not is_p_only:
                    d_label = str(pr["drop_place_name"] or "").strip()
                    if not d_label and (raw_d_loc or raw_p_loc):
                        d_label = get_place_display_for_location(raw_d_loc or raw_p_loc, allow_external=False)

                info_obj = {
                    "pd_id": pr["id"],
                    "pd_customer_id": pr["customer_id"],
                    "pd_reg_no": str(pr["reg_no"] or "").strip(),
                    "pd_frame_no": str(pr["frame_no"] or "").strip(),
                    "pd_customer_name": str(pr["customer_name"] or "").strip(),
                    "pd_mobile": (conf_pk_ph or (pd_mobs_all[0] if pd_mobs_all else "")),
                    "pd_mobiles": pd_mobs_all,
                    "pd_confirmed_pickup_phone": conf_pk_ph,
                    "pd_duty_sig": duty_sig_val,
                    "pd_model": str(pr["model"] or "").strip(),
                    "pd_pickup_req_time": str(pr["pickup_req_time"] or "").strip(),
                    "pd_branch": str(pr["branch"] or "").strip(),
                    "pd_created_date": str(pr["created_at"] or "").strip(),
                    "pd_address": str(pr["address"] or "").strip(),
                    "pd_landmark": str(pr["landmark"] or "").strip(),
                    "pd_pickup_location": raw_p_loc,
                    "pd_dropping_location": raw_d_loc,
                    "pd_pickup_place_label": p_label,
                    "pd_drop_place_label": "" if is_p_only else d_label,
                    "pd_source": raw_src,
                    "pd_booking_confirmation_status": conf_st,
                    "pd_pickup_otp_status": str(pr["pickup_otp_status"] or "").strip(),
                    "pd_drop_otp_status": "" if is_p_only else str(pr["drop_otp_status"] or "").strip(),
                    "pd_allocated_advisor": alloc_adv_str,
                    "pd_advisor_mobile": adv_mob_val,
                    "pd_advisor_status": str(pr["advisor_assigned_status"] or "") or ("Pending Job Card" if alloc_adv_str else ""),
                    "pd_pickup_km": str(round_km_half_up(pr["pickup_km"] or 0)),
                    "pd_drop_km": "0" if is_p_only else str(round_km_half_up(pr["drop_km"] or 0)),
                    "pd_vehicle_condition": str(pr["vehicle_condition"] or "Running Condition").strip(),
                    "pd_type_of_request": req_t_raw,
                    "pd_pickup_req": p_req_raw,
                    "pd_drop_req": d_req_raw,
                    "pd_pickup_commitment": p_win,
                    "pd_drop_commitment": d_win,
                    "pd_pickup_status": str(pr["pickup_status"] or "Pending").strip(),
                    "pd_drop_status": "" if is_p_only else (str(pr["drop_status"] or "Pending").strip()),
                    "pd_allocated_person": alloc_tech_str,
                    "pd_first_tech_mobile": first_tech_mob,
                    "pd_tech_contacts": tech_contacts_bundle["pickup"],
                    "pd_allocated_drop_person": alloc_drop_str,
                    "pd_drop_person_mobile": drop_person_mob,
                    "pd_drop_tech_contacts": tech_contacts_bundle["drop"],
                    "pd_mode": pd_mode_val,
                    "duty_card_shared_at": str(pr["duty_card_shared_at"] or "").strip() if "duty_card_shared_at" in pr.keys() else "",
                    "duty_card_shared_by": str(pr["duty_card_shared_by"] or "").strip() if "duty_card_shared_by" in pr.keys() else "",
                    "drop_duty_card_shared_at": str(pr["drop_duty_card_shared_at"] or "").strip() if "drop_duty_card_shared_at" in pr.keys() else "",
                    "drop_duty_card_shared_by": str(pr["drop_duty_card_shared_by"] or "").strip() if "drop_duty_card_shared_by" in pr.keys() else "",
                    "duty_card_share_targets": raw_share_targets,
                    "pd_pickup_otp": str(pr["pickup_otp"] or "").strip(),
                    "pd_drop_otp": "" if is_p_only else str(pr["drop_otp"] or "").strip(),
                    "pd_pickup_otp_msg_sent": bool(int(pr["pickup_otp_msg_sent"] or 0)) if "pickup_otp_msg_sent" in pr.keys() else False,
                    "pd_pickup_otp_msg_sent_at": str(pr["pickup_otp_msg_sent_at"] or "").strip() if "pickup_otp_msg_sent_at" in pr.keys() else "",
                    "pd_pickup_otp_msg_sent_by": str(pr["pickup_otp_msg_sent_by"] or "").strip() if "pickup_otp_msg_sent_by" in pr.keys() else "",
                    "pd_drop_otp_msg_sent": False if is_p_only else (bool(int(pr["drop_otp_msg_sent"] or 0)) if "drop_otp_msg_sent" in pr.keys() else False),
                    "pd_drop_otp_msg_sent_at": "" if is_p_only else (str(pr["drop_otp_msg_sent_at"] or "").strip() if "drop_otp_msg_sent_at" in pr.keys() else ""),
                    "pd_drop_otp_msg_sent_by": "" if is_p_only else (str(pr["drop_otp_msg_sent_by"] or "").strip() if "drop_otp_msg_sent_by" in pr.keys() else ""),
                    "pd_allow_revised": str(pr["allow_revised"] or "Yes").strip(),
                    "pd_pickup_charge": str(round_charge_clean(pr["pickup_charge"] or 0)),
                    "pd_drop_charge": "0" if is_p_only else str(round_charge_clean(pr["drop_charge"] or 0)),
                    "pd_total_charge": str(round_charge_clean(pr["total_pd_charge"] or 0)),
                    "pd_delay_reason": str(pr["delay_reason"] or "").strip(),
                    "pd_actual_pickup_time": str(pr["actual_pickup_time"] or pr["pickup_verified_time"] or "").strip(),
                    "pd_actual_drop_time": str(pr["actual_drop_time"] or "").strip(),
                    "pd_pickup_trip_mins": estimate_pd_trip_minutes(pr["pickup_km"] or 0),
                    "pd_drop_trip_mins": 0 if is_p_only else estimate_pd_trip_minutes(pr["drop_km"] or 0),
                    "is_psf_pd": "psf" in raw_src.lower(),
                    "pd_drop_closed_without_otp": bool(int(pr["drop_closed_without_otp"] or 0)) if "drop_closed_without_otp" in pr.keys() else False,
                    "pd_drop_close_reason": str(pr["drop_close_reason"] or "").strip() if "drop_close_reason" in pr.keys() else "",
                    "pd_drop_closed_by": str(pr["drop_closed_by"] or "").strip() if "drop_closed_by" in pr.keys() else "",
                    "pd_drop_closed_at": str(pr["drop_closed_at"] or "").strip() if "drop_closed_at" in pr.keys() else "",
                    "pd_has_open_jc": bool(sv_pd),
                    "pd_is_invoiced": bool(sv_pd and sv_pd.get("has_605")),
                    "pd_jc_no": (sv_pd.get("jc_no") or "") if sv_pd else "",
                    "pd_jc_date": (sv_pd.get("jc_iso") or "") if sv_pd else "",
                    "pd_pickup_date": normalize_date_iso(p_req_raw),
                    "pd_drop_date": normalize_date_iso(d_req_raw),
                    "pd_pickup_completed_date": (
                        normalize_date_iso(pr["actual_pickup_time"] or pr["pickup_verified_time"])
                        or ((sv_pd.get("jc_iso") or "") if sv_pd else "")
                        or (normalize_date_iso(p_req_raw) if any(tok in str(pr["pickup_status"] or "").lower() for tok in ("done", "picked", "complet", "jc opened")) else "")
                    ),
                    "pd_drop_completed_date": "" if is_p_only else (
                        normalize_date_iso(pr["actual_drop_time"] or (pr["drop_closed_at"] if "drop_closed_at" in pr.keys() else ""))
                        or ((sv_pd.get("del_iso") or "") if (sv_pd and sv_pd.get("has_605")) else "")
                        or (normalize_date_iso(d_req_raw) if any(tok in str(pr["drop_status"] or "").lower() for tok in ("done", "deliver", "complet", "closed")) else "")
                    ),
                }
                p_st_chk_psf = str(pr["pickup_status"] or "").strip().lower()
                p_done_psf = any(tok in p_st_chk_psf for tok in ("done", "picked", "complet", "jc opened", "cancel")) or bool(sv_pd)
                if info_obj.get("is_psf_pd") and not p_done_psf:
                    psf_pd_list.append(info_obj)
                if pr["customer_id"]:
                    pd_by_cid[pr["customer_id"]] = info_obj
                else:
                    # Only index ORPHAN pickup_drop rows (no customer_id) by reg/frame/name,
                    # so a P&D row linked to Customer A NEVER duplicates onto sibling Customer B (e.g. TN60AH8678)!
                    pr_reg = clean_vehicle_id(pr["reg_no"]).lower()
                    pr_frm = clean_vehicle_id(pr["frame_no"]).lower()
                    pr_nm = str(pr["customer_name"] or "").strip().lower()
                    if pr_reg:
                        pd_by_reg[pr_reg] = info_obj
                    if pr_frm:
                        pd_by_reg[pr_frm] = info_obj
                    if pr_nm:
                        pd_by_name[pr_nm] = info_obj

            hold_90d_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM customers WHERE LOWER(TRIM(COALESCE(current_status, ''))) = 'deferred - within 90 days'"
                ).fetchone()[0]
                or 0
            )
            if role_filter == "cce":
                if not user_name_filter and not cce_filter:
                    return jsonify({
                        "status": "success",
                        "data": [],
                        "deferred_90d_hold_count": 0,
                        "service_done_without_followup_count": 0,
                        "service_done_without_appointment_count": 0,
                    })
                target_cce = user_name_filter or cce_filter.lower()
                pd_clause = " AND id IN (SELECT DISTINCT customer_id FROM pickup_drop WHERE customer_id IS NOT NULL)" if pd_only_flag else ""
                cust_rows = conn.execute(
                    f"""
                    SELECT * FROM customers
                    WHERE LOWER(TRIM(COALESCE(current_status, ''))) != 'deferred - within 90 days'
                      AND (LOWER(TRIM(COALESCE(cce_name, ''))) = ? OR LOWER(TRIM(COALESCE(temp_assigned_cce, ''))) = ?)
                      {pd_clause}
                    ORDER BY id ASC
                    """,
                    (target_cce, target_cce),
                ).fetchall()
            elif role_filter == "advisor":
                hold_90d_count = 0
                cust_rows = conn.execute(
                    """
                    SELECT * FROM customers
                    WHERE LOWER(TRIM(COALESCE(current_status, ''))) != 'deferred - within 90 days'
                      AND (
                          LOWER(COALESCE(current_status, '')) LIKE '%dissatisfied%'
                          OR LOWER(COALESCE(current_status, '')) LIKE '%complaint%'
                      )
                    ORDER BY id ASC
                    """
                ).fetchall()
            else:
                pd_clause = " AND id IN (SELECT DISTINCT customer_id FROM pickup_drop WHERE customer_id IS NOT NULL)" if pd_only_flag else ""
                cust_rows = conn.execute(
                    f"SELECT * FROM customers WHERE LOWER(TRIM(COALESCE(current_status, ''))) != 'deferred - within 90 days'{pd_clause} ORDER BY id ASC"
                ).fetchall()
            sv_latest_map = build_sv_latest_date_map(conn)
            sv_det_by_reg, sv_det_by_frame = build_sv_latest_details_map(conn)
            recent_done_cutoff = (datetime.now().date() - timedelta(days=90)).isoformat()
            recent_done_keys = set()
            for dr in conn.execute(
                """
                SELECT reg_no, frame_no FROM customers
                WHERE LOWER(COALESCE(current_status, '')) LIKE '%service done%'
                  AND TRIM(COALESCE(actual_service_date, '')) >= ?
                """,
                (recent_done_cutoff,),
            ).fetchall():
                for k in (clean_vehicle_id(dr["reg_no"]).lower(), clean_vehicle_id(dr["frame_no"]).lower()):
                    if k:
                        recent_done_keys.add(k)
            from db import get_active_dealer_code
            _km_dc = get_active_dealer_code()
            km_sig_r = conn.execute("SELECT COALESCE(MAX(id), 0), COUNT(*) FROM service_vehicles WHERE TRIM(COALESCE(km, '')) != ''").fetchone()
            km_sig = (_km_dc, int(km_sig_r[0] or 0), int(km_sig_r[1] or 0)) if km_sig_r else (_km_dc, 0, 0)
            if _SV_KM_HIST_CACHE["sig"] == km_sig and _SV_KM_HIST_CACHE["data"]:
                sv_km_hist = _SV_KM_HIST_CACHE["data"]
            else:
                sv_km_hist = {}
                for svr in conn.execute("SELECT reg_no, frame_no, job_card_date, km FROM service_vehicles WHERE TRIM(COALESCE(km, '')) != ''").fetchall():
                    pt = {"jc_date": svr["job_card_date"], "km": svr["km"]}
                    for k in (clean_vehicle_id(svr["reg_no"]).lower(), clean_vehicle_id(svr["frame_no"]).lower()):
                        if k:
                            sv_km_hist.setdefault(k, []).append(pt)
                _SV_KM_HIST_CACHE["sig"] = km_sig
                _SV_KM_HIST_CACHE["data"] = sv_km_hist
            from service_schedule import estimate_km_velocity
            today_dt = datetime.now().date()
            curr_ym = today_dt.strftime("%Y-%m")
            free_open_cutoff_iso = (today_dt + timedelta(days=7)).isoformat()

            filtered_data = []
            seen_pd_ids = set()
            sd_without_fu_count = 0
            sd_without_appt_count = 0

            for r in cust_rows:
                raw_cur_status = str(r["current_status"] or "").strip()
                if "ved" in raw_cur_status.lower() and "audit" in raw_cur_status.lower():
                    current_status = re.sub(r"\bvedh?a\s*", "", raw_cur_status, flags=re.IGNORECASE).strip()
                else:
                    current_status = raw_cur_status
                st_init_low = current_status.lower()
                if st_init_low == "deferred - within 90 days":
                    hold_90d_count += 1
                    continue
                if st_init_low in ("", "follow-up not started") and (
                    "free" in str(r["service_type"] or "").lower()
                    or "v301" in str(r["source"] or "").lower()
                    or any(tok in str(r["model"] or "").lower() for tok in ("iqube", "i-qube", "orbiter"))
                ):
                    due_iso_chk = normalize_date_iso(r["service_due_date"])
                    if due_iso_chk and due_iso_chk > free_open_cutoff_iso:
                        hold_90d_count += 1
                        continue
                rk_det = clean_vehicle_id(r["reg_no"]).lower()
                fk_det = clean_vehicle_id(r["frame_no"]).lower()
                if st_init_low in ("", "follow-up not started") and ((rk_det and rk_det in recent_done_keys) or (fk_det and fk_det in recent_done_keys)):
                    hold_90d_count += 1
                    continue
                sv_det = (sv_det_by_reg.get(rk_det) if rk_det else None) or (sv_det_by_frame.get(fk_det) if fk_det else None) or {}
                r_keys = r.keys()
                prev_adv = (
                    str(r["prev_service_advisor"] or "").strip()
                    or str(sv_det.get("prev_service_advisor") or "").strip()
                    or (str(r["psf_advisor"] or "").strip() if "psf_advisor" in r_keys else "")
                )
                prev_tech = (
                    str(r["prev_service_technician"] or "").strip()
                    or str(sv_det.get("prev_service_technician") or "").strip()
                    or (str(r["psf_technician"] or "").strip() if "psf_technician" in r_keys else "")
                )
                prev_svc_type = str(r["last_service_type"] or "").strip() or str(sv_det.get("last_service_type") or "").strip()
                prev_svc_date = str(r["last_service_date"] or "").strip() or str(sv_det.get("last_service_date") or "").strip()
                prev_svc_km = str(r["last_service_km"] or "").strip() or str(sv_det.get("last_service_km") or "").strip()
                psf_rating_val = str(r["psf_rating"] or "").strip() if "psf_rating" in r_keys else ""
                orig_cce_name = str(r["cce_name"] or "").strip()
                temp_cce_name = str(r["temp_assigned_cce"] or "").strip() if "temp_assigned_cce" in r.keys() else ""
                is_temp_leave_cover = bool(temp_cce_name)
                cce_name = temp_cce_name or orig_cce_name
                def _clean_appt_token(v):
                    s = str(v or "").strip()
                    return "" if s.lower() in ("", "-", "nan", "nat", "none", "n/a", "null", "0") else s

                appt_date_val = _clean_appt_token(r["appointment_date"])
                appt_through = _clean_appt_token(r["appointment_through"])

                has_appt_flag = bool(
                    appt_date_val
                    or appt_through
                    or _clean_appt_token(r["reentry_due_date"])
                    or _clean_appt_token(r["resched_1_date"])
                )
                fu_started_flag = has_followup_started(r)
                st_low = current_status.lower()
                is_sd_without_fu_raw = ("service done" in st_low) and (
                    "without follow-up" in st_low
                    or "without followup" in st_low
                    or (not has_appt_flag and not fu_started_flag)
                )
                _sd_dt_iso = normalize_date_iso(r["actual_service_date"]) or normalize_date_iso(r["last_service_date"]) or ""
                is_sd_without_fu = bool(is_sd_without_fu_raw and _sd_dt_iso.startswith(curr_ym + "-"))
                is_sd_without_appt = ("service done" in st_low) and (not has_appt_flag) and (not is_sd_without_fu_raw)

                if role_filter != "advisor":
                    if is_sd_without_fu:
                        sd_without_fu_count += 1
                    if is_sd_without_appt:
                        sd_without_appt_count += 1

                if role_filter == "cce" and user_name_filter:
                    if cce_name.lower() != user_name_filter:
                        continue
                elif role_filter == "advisor":
                    comp_st_low = str(r["complaint_status"] or "").strip().lower()
                    is_active_dissat = ("dissatisfied" in st_low or "complaint" in st_low) and not (
                        comp_st_low == "satisfied" and ("appointment" in st_low or "call back" in st_low)
                    )
                    if not is_active_dissat:
                        continue
                    if user_name_filter and prev_adv.lower() != user_name_filter:
                        continue

                src = str(r["source"] or "").strip()
                if source_filter and src.lower() != source_filter.lower():
                    continue
                if cce_filter and cce_name.lower() != cce_filter.lower():
                    continue

                cce_mobile = cce_mapping.get(cce_name.lower(), "") if cce_name else ""
                if not cce_mobile or len(cce_mobile) < 5:
                    cce_mobile = clean_mobile_str(r["cce_mobile"]) or get_dynamic_super_admin_whatsapp(conn)

                cust_name = str(r["customer_name"] or "").strip()
                service_type = str(r["service_type"] or "").strip() or "Paid Service"

                reg_no = str(r["reg_no"] or "").split(".")[0].strip()
                frame_no = str(r["frame_no"] or "").split(".")[0].strip()
                if reg_no == frame_no and reg_no:
                    reg_no = ""
                display_vehicle_id = reg_no if reg_no else frame_no
                model = str(r["model"] or "").strip()

                pd_match = (
                    pd_by_cid.get(r["id"])
                    or pd_by_reg.get(clean_vehicle_id(reg_no).lower())
                    or pd_by_reg.get(clean_vehicle_id(frame_no).lower())
                    or {}
                )
                has_pickup_drop = bool(pd_match)
                if has_pickup_drop and str(pd_match.get("pd_pickup_status") or "Pending").strip().lower() == "pending" and str(pd_match.get("pd_pickup_otp_status") or "").strip().lower() != "verified" and not pd_match.get("pd_has_open_jc"):
                    is_sd_without_fu = False
                    is_sd_without_appt = False

                rk_u = clean_vehicle_id(reg_no).upper()
                fk_u = clean_vehicle_id(frame_no).upper()
                row_wrong_set = set(wn_by_cid.get(r["id"]) or set())
                if rk_u:
                    row_wrong_set.update(wn_by_reg.get(rk_u) or set())
                if fk_u:
                    row_wrong_set.update(wn_by_frm.get(fk_u) or set())
                row_vr = vr_by_cid.get(r["id"]) or (vr_by_reg.get(rk_u) if rk_u else "") or (vr_by_frm.get(fk_u) if fk_u else "") or ""
                row_cps = cps_by_cid.get(r["id"]) or {}

                raw_all_m = []
                seen_m = set()
                row_conf_pk = clean_mobile_str(pd_match.get("pd_confirmed_pickup_phone") or "")
                if row_conf_pk and row_conf_pk in row_wrong_set:
                    row_conf_pk = ""
                for cand_m in ([row_conf_pk, row_vr] + [r[c] for c in ("mobile_1", "mobile_2", "mobile_3", "mobile_4")] + list(pd_match.get("pd_mobiles") or []) + list(row_cps.keys())):
                    m_val = clean_mobile_str(cand_m)
                    if m_val and m_val not in seen_m:
                        seen_m.add(m_val)
                        raw_all_m.append(m_val)

                mobiles = []
                blocked_wrong_list = []
                phone_details = []
                v_slot = 0
                for ph_m in raw_all_m:
                    st_d = row_cps.get(ph_m) or {}
                    is_w = (ph_m in row_wrong_set) or int(st_d.get("is_wrong_number") or 0) == 1
                    is_vr = (ph_m == row_vr) or int(st_d.get("is_verified_right") or 0) == 1
                    is_cpk = (not is_w) and bool(row_conf_pk and ph_m == row_conf_pk)
                    is_nn = (not is_w) and int(st_d.get("is_new_dms_number") or 0) == 1
                    c_st = str(st_d.get("call_status") or ("Wrong Number" if is_w else ("Verified" if is_vr else ""))).strip()
                    if is_w:
                        blocked_wrong_list.append(ph_m)
                        lbl_m = "Wrong Number (Blocked)"
                    else:
                        v_slot += 1
                        if is_cpk:
                            lbl_m = "Confirmed Contact"
                        elif is_vr:
                            lbl_m = "Verified Right"
                        elif is_nn:
                            lbl_m = "New Number"
                        else:
                            lbl_m = "Primary" if v_slot == 1 else f"Alt {v_slot - 1}"
                        mobiles.append(ph_m)
                    phone_details.append({
                        "phone": ph_m,
                        "label": lbl_m,
                        "call_status": c_st,
                        "is_wrong_number": is_w,
                        "is_verified_right": is_vr,
                        "is_confirmed_pickup": is_cpk,
                        "is_new_number": is_nn,
                    })

                # Live 90-Day (3-Month Hold) Filter even on previously uploaded / un-synced records
                is_h90, _, _ = is_customer_within_90d_hold(
                    r, sv_latest_map=sv_latest_map, today_date=today_dt, has_active_pd=has_pickup_drop
                )
                if is_h90:
                    hold_90d_count += 1
                    continue

                pd_src_val = pd_match.get("pd_source") or appt_through or ("Online" if "online" in st_low else "CCE")
                pd_conf_st = pd_match.get("pd_booking_confirmation_status") or ("Confirmed" if "cce" in pd_src_val.lower() else "Pending")
                req_type_final = pd_match.get("pd_type_of_request", "")
                is_p_only_final = req_type_final.strip().lower() == "pickup only"

                p_commit_final = pd_match.get("pd_pickup_commitment") or (
                    format_commitment_window(appt_date_val) if (has_pickup_drop and pd_conf_st.lower() == "confirmed") else ""
                )
                d_commit_final = "" if is_p_only_final else (pd_match.get("pd_drop_commitment") or "")
                branch_val = str(r["branch"] or "").strip() or pd_match.get("pd_branch", "")

                prev_hist_raw = str(r["previous_history_json"] or "").strip()
                prev_hist_parsed = parse_previous_history(prev_hist_raw)
                raw_last_svc_dt = str(r["last_service_date"] or "").strip()
                raw_sale_dt = str(r["sale_date"] or "").strip()
                gap_info = compute_service_gap_info(raw_last_svc_dt)
                age_info = compute_vehicle_age_info(raw_sale_dt)
                master_model = normalize_master_vehicle_model(model) or model
                serv_cat = get_service_category(service_type)

                km_hist_row = sv_km_hist.get(clean_vehicle_id(r["reg_no"]).lower()) or sv_km_hist.get(clean_vehicle_id(r["frame_no"]).lower()) or []
                if km_hist_row:
                    km_vel_rate, km_latest_val, _ = estimate_km_velocity(km_hist_row, parse_date_obj(r["sale_date"]))
                    km_vel_num = round(float(km_vel_rate), 1) if (km_vel_rate or 0) > 0 else 0
                else:
                    km_vel_rate, km_latest_val, km_vel_num = 0, 0, 0
                if pd_match.get("pd_id"):
                    seen_pd_ids.add(pd_match["pd_id"])
                row_sig = customer_link_sig(r["id"])
                has_special_phone = any(
                    p.get("call_status") or p.get("is_wrong_number") or p.get("is_verified_right") or p.get("is_confirmed_pickup") or p.get("is_new_number")
                    for p in phone_details
                )
                row_out = {
                    "id": r["id"],
                    "row_index": r["id"],
                    "link_sig": row_sig,
                    "parent_customer_id": r["parent_customer_id"],
                    "customer_name": cust_name or "N/A",
                    "service_type": service_type,
                    "service_category": serv_cat,
                    "last_service_date": raw_last_svc_dt,
                    "sale_date": normalize_date_iso(raw_sale_dt) or raw_sale_dt,
                    "vehicle_age_days": age_info["days"],
                    "vehicle_age_bucket": age_info["bucket"],
                    "vehicle_age_label": age_info["label"],
                    "service_gap_days": gap_info["days"],
                    "service_gap_months": gap_info["months"],
                    "service_gap_bucket": gap_info["bucket"],
                    "service_gap_label": gap_info["label"],
                    "source": src,
                    "cce_mobile": cce_mobile,
                    "reg_no": reg_no,
                    "frame_no": frame_no,
                    "vehicle_id": display_vehicle_id,
                    "model": master_model or model,
                    "raw_model": model,
                    "mobile": mobiles[0] if mobiles else "N/A",
                    "all_mobiles": mobiles,
                    "blocked_wrong_phones": blocked_wrong_list,
                    "verified_right_phone": row_vr,
                    "branch": branch_val,
                    "address": pd_match.get("pd_address") or str(r["address"] or "").strip(),
                    "landmark": pd_match.get("pd_landmark") or str(r["landmark"] or "").strip(),
                    "has_pickup_drop": has_pickup_drop,
                    "is_psf_pd": bool(pd_match.get("is_psf_pd")),
                    "has_appointment": has_appt_flag,
                    "service_done_without_followup": is_sd_without_fu,
                    "service_done_without_appointment": is_sd_without_appt,
                    "confirmed_pickup_phone": row_conf_pk,
                    "is_invoiced_or_delivered": bool("service done" in st_low or str(r["actual_service_date"] or "").strip() or pd_match.get("pd_is_invoiced")),
                    "uploaded_at": str(r["uploaded_at"] or "").strip(),
                    "actual_service_date": str(r["actual_service_date"] or "").strip(),
                    "2nd Follow-up Due": str(r["f2_due"] or "").strip(),
                    "2nd Follow-up Status": str(r["f2_status"] or "").strip(),
                    "3rd Follow-up Due": str(r["f3_due"] or "").strip(),
                    "3rd Follow-up Status": str(r["f3_status"] or "").strip(),
                    "1st Call Back Date": str(r["cb1_date"] or "").strip(),
                    "1st Call Back Status": str(r["cb1_status"] or "").strip(),
                    "2nd Call Back Date": str(r["cb2_date"] or "").strip(),
                    "2nd Call Back Status": str(r["cb2_status"] or "").strip(),
                    "3rd Call Back Date": str(r["cb3_date"] or "").strip(),
                    "3rd Call Back Status": str(r["cb3_status"] or "").strip(),
                    "prev_service_type": prev_svc_type or "N/A",
                    "prev_service_date": prev_svc_date or "N/A",
                    "prev_service_km": prev_svc_km or "N/A",
                    "prev_advisor": prev_adv,
                    "prev_technician": prev_tech,
                    "psf_rating": psf_rating_val,
                    "Customer Complaint Date & Time": str(r["complaint_datetime"] or "").strip() or (str(r["f1_date"] or r["updated_at"] or "").strip() if ("dissatisfied" in st_low or "complaint" in st_low) else ""),
                    "Customer Complaints": str(r["customer_complaints"] or "").strip() or (str(r["dissatisfied_reason"] or r["remarks"] or "").strip() if ("dissatisfied" in st_low or "complaint" in st_low) else ""),
                    "Customer Complaint Status": str(r["complaint_status"] or "").strip(),
                    "Advisor Calling Date Time": str(r["advisor_calling_datetime"] or "").strip(),
                    "Advisor Calling Status": str(r["advisor_calling_status"] or "").strip(),
                    "Advisor 1st Retry Date & Time": str(r["advisor_retry_1_datetime"] or "").strip(),
                    "Advisor 1st Retry Status": str(r["advisor_retry_1_status"] or "").strip(),
                    "Advisor 2nd Retry Date & Time": str(r["advisor_retry_2_datetime"] or "").strip(),
                    "Advisor 2nd Retry Status": str(r["advisor_retry_2_status"] or "").strip(),
                    "Advisor 3rd Retry Date & Time": str(r["advisor_retry_3_datetime"] or "").strip(),
                    "Advisor 3rd Retry Status": str(r["advisor_retry_3_status"] or "").strip(),
                    "Advisor Action Taken": str(r["advisor_action_taken"] or "").strip(),
                    "amc_joining": str(r["amc_joining_date"] or "").strip(),
                    "amc_valid": str(r["amc_valid_till"] or "").strip(),
                    "amc_availed": str(r["amc_availed"] or "").strip(),
                    "amc_pending": str(r["amc_pending"] or "").strip(),
                    "cce_name": cce_name,
                    "original_cce_name": orig_cce_name,
                    "is_temp_leave_cover": is_temp_leave_cover,
                    "temp_cover_from_cce": orig_cce_name if is_temp_leave_cover else "",
                    "temp_cce_from": str(r["temp_cce_from"] or "").strip() if "temp_cce_from" in r.keys() else "",
                    "temp_cce_to": str(r["temp_cce_to"] or "").strip() if "temp_cce_to" in r.keys() else "",
                    "temp_leave_reason": str(r["temp_leave_reason"] or "").strip() if "temp_leave_reason" in r.keys() else "",
                    "cce_transfer_note": str(r["cce_transfer_note"] or "").strip() if "cce_transfer_note" in r.keys() else "",
                    "service_due_date": normalize_date_iso(r["service_due_date"]) or str(r["service_due_date"] or "").strip(),
                    "Service Due Date": normalize_date_iso(r["service_due_date"]) or str(r["service_due_date"] or "").strip(),
                    "km_per_day": km_vel_num,
                    "latest_km": int(km_latest_val or 0),
                    "is_high_km": bool((km_vel_rate or 0) >= 40),
                    "first_msg_sent_date": normalize_date_iso(r["first_msg_sent_date"]) if "first_msg_sent_date" in r.keys() else "",
                    "first_msg_channel": str(r["first_msg_channel"] or "").strip() if "first_msg_channel" in r.keys() else "",
                    "first_msg_sent_by": str(r["first_msg_sent_by"] or "").strip() if "first_msg_sent_by" in r.keys() else "",
                    "current_status": current_status,
                    "1st Follow-up Status": str(r["f1_status"] or "").strip(),
                    "Contacted Status": str(r["contacted_status"] or "").strip(),
                    "Appointment Date": appt_date_val,
                    "Appointment Status": str(r["appointment_status"] or "").strip(),
                    "Appointment Creation Through": appt_through,
                    "Appointment Calling Date": str(r["appointment_calling_date"] or "").strip(),
                    "1st Follow-up Date": str(r["f1_date"] or "").strip(),
                    "2nd Follow-up Actual": str(r["f2_actual"] or "").strip(),
                    "3rd Follow-up Actual": str(r["f3_actual"] or "").strip(),
                    "1st Call Back Actual": str(r["cb1_actual"] or "").strip(),
                    "2nd Call Back Actual": str(r["cb2_actual"] or "").strip(),
                    "3rd Call Back Actual": str(r["cb3_actual"] or "").strip(),
                    "1st Reschedule Date": str(r["resched_1_date"] or "").strip(),
                    "1st Reschedule Status": str(r["resched_1_status"] or "").strip(),
                    "1st Reschedule Calling Date": str(r["resched_1_calling_date"] or "").strip(),
                    "2nd Reschedule Date": str(r["resched_2_date"] or "").strip(),
                    "2nd Reschedule Calling Date": str(r["resched_2_calling_date"] or "").strip() if "resched_2_calling_date" in r_keys else "",
                    "Re Entry Appointment Creation Date": str(r["reentry_creation_date"] or "").strip(),
                    "Re Entry Appointment Creation Through": str(r["reentry_creation_through"] or "").strip(),
                    "Re Entry Appointment Due Date": str(r["reentry_due_date"] or "").strip(),
                    "Re Entry Appointment Status": str(r["reentry_status"] or "").strip(),
                    "Dropped Reason": str(r["dropped_reason"] or "").strip(),
                    "Blacklist Status": str(r["blacklist_status"] or "").strip(),
                    "Other Dealer Service Status": str(r["other_dealer_service_status"] or "").strip() if "other_dealer_service_status" in r_keys else "",
                    "Remarks": str(r["remarks"] or "").strip(),
                    "remarks": str(r["remarks"] or "").strip(),
                    "previous_history_json": prev_hist_raw,
                    "previous_history": prev_hist_parsed,
                }
                if has_special_phone:
                    row_out["phone_details"] = phone_details
                if has_pickup_drop:
                    d_sig = pd_match.get("pd_duty_sig") or row_sig
                    row_out.update({
                        "pd_type_of_request": req_type_final,
                        "pd_vehicle_condition": pd_match.get("pd_vehicle_condition", ""),
                        "pd_pickup_location": pd_match.get("pd_pickup_location", ""),
                        "pd_dropping_location": "" if is_p_only_final else pd_match.get("pd_dropping_location", ""),
                        "pd_pickup_place_label": pd_match.get("pd_pickup_place_label", ""),
                        "pd_drop_place_label": "" if is_p_only_final else pd_match.get("pd_drop_place_label", ""),
                        "pd_pickup_req": pd_match.get("pd_pickup_req", ""),
                        "pd_drop_req": "" if is_p_only_final else pd_match.get("pd_drop_req", ""),
                        "pd_pickup_commitment": p_commit_final,
                        "pd_drop_commitment": d_commit_final,
                        "pd_pickup_status": pd_match.get("pd_pickup_status", "Pending"),
                        "pd_drop_status": "" if is_p_only_final else (pd_match.get("pd_drop_status", "Pending")),
                        "pd_allocated_person": pd_match.get("pd_allocated_person", ""),
                        "pd_first_tech_mobile": pd_match.get("pd_first_tech_mobile", ""),
                        "pd_tech_contacts": pd_match.get("pd_tech_contacts") or [],
                        "pd_allocated_drop_person": pd_match.get("pd_allocated_drop_person", ""),
                        "pd_drop_person_mobile": pd_match.get("pd_drop_person_mobile", ""),
                        "pd_drop_tech_contacts": pd_match.get("pd_drop_tech_contacts") or [],
                        "pd_mode": pd_match.get("pd_mode", "pair"),
                        "duty_sig": d_sig,
                        "duty_card_url": f"/tech_duty/{r['id']}?stage=pickup&s={d_sig}",
                        "pickup_duty_url": f"/tech_duty/{r['id']}?stage=pickup&s={d_sig}",
                        "drop_duty_url": f"/tech_duty/{r['id']}?stage=drop&s={d_sig}",
                        "duty_card_shared_at": pd_match.get("duty_card_shared_at", ""),
                        "duty_card_shared_by": pd_match.get("duty_card_shared_by", ""),
                        "drop_duty_card_shared_at": pd_match.get("drop_duty_card_shared_at", ""),
                        "drop_duty_card_shared_by": pd_match.get("drop_duty_card_shared_by", ""),
                        "duty_card_share_targets": pd_match.get("duty_card_share_targets") or [],
                        "pd_pickup_otp": pd_match.get("pd_pickup_otp", ""),
                        "pd_drop_otp": "" if is_p_only_final else pd_match.get("pd_drop_otp", ""),
                        "pd_pickup_otp_msg_sent": bool(pd_match.get("pd_pickup_otp_msg_sent")),
                        "pd_pickup_otp_msg_sent_at": pd_match.get("pd_pickup_otp_msg_sent_at", ""),
                        "pd_pickup_otp_msg_sent_by": pd_match.get("pd_pickup_otp_msg_sent_by", ""),
                        "pd_drop_otp_msg_sent": False if is_p_only_final else bool(pd_match.get("pd_drop_otp_msg_sent")),
                        "pd_drop_otp_msg_sent_at": "" if is_p_only_final else pd_match.get("pd_drop_otp_msg_sent_at", ""),
                        "pd_drop_otp_msg_sent_by": "" if is_p_only_final else pd_match.get("pd_drop_otp_msg_sent_by", ""),
                        "pd_allow_revised": pd_match.get("pd_allow_revised", "Yes"),
                        "pd_created_by": pd_src_val,
                        "pd_booking_confirmation_status": pd_conf_st,
                        "pd_pickup_otp_status": pd_match.get("pd_pickup_otp_status", ""),
                        "pd_drop_otp_status": "" if is_p_only_final else pd_match.get("pd_drop_otp_status", ""),
                        "pd_allocated_advisor": pd_match.get("pd_allocated_advisor", ""),
                        "pd_advisor_mobile": pd_match.get("pd_advisor_mobile", ""),
                        "pd_advisor_status": pd_match.get("pd_advisor_status", ""),
                        "pd_pickup_km": pd_match.get("pd_pickup_km", "0"),
                        "pd_drop_km": "0" if is_p_only_final else pd_match.get("pd_drop_km", "0"),
                        "pd_pickup_charge": pd_match.get("pd_pickup_charge", "0"),
                        "pd_drop_charge": "0" if is_p_only_final else pd_match.get("pd_drop_charge", "0"),
                        "pd_total_charge": pd_match.get("pd_total_charge", "0"),
                        "pd_delay_reason": pd_match.get("pd_delay_reason", ""),
                        "pd_actual_pickup_time": pd_match.get("pd_actual_pickup_time", ""),
                        "pd_actual_drop_time": pd_match.get("pd_actual_drop_time", ""),
                        "pd_drop_closed_without_otp": bool(pd_match.get("pd_drop_closed_without_otp")),
                        "pd_drop_close_reason": pd_match.get("pd_drop_close_reason", ""),
                        "pd_drop_closed_by": pd_match.get("pd_drop_closed_by", ""),
                        "pd_drop_closed_at": pd_match.get("pd_drop_closed_at", ""),
                        "pd_has_open_jc": bool(pd_match.get("pd_has_open_jc")),
                        "pd_is_invoiced": bool(pd_match.get("pd_is_invoiced")),
                        "pd_jc_no": pd_match.get("pd_jc_no", ""),
                        "pd_jc_date": pd_match.get("pd_jc_date", ""),
                        "pd_pickup_date": pd_match.get("pd_pickup_date") or normalize_date_iso(pd_match.get("pd_pickup_req") or ""),
                        "pd_drop_date": "" if is_p_only_final else (pd_match.get("pd_drop_date") or normalize_date_iso(pd_match.get("pd_drop_req") or "")),
                        "pd_pickup_completed_date": pd_match.get("pd_pickup_completed_date") or "",
                        "pd_drop_completed_date": "" if is_p_only_final else (pd_match.get("pd_drop_completed_date") or ""),
                        "pd_pickup_trip_mins": pd_match.get("pd_pickup_trip_mins", 20),
                        "pd_drop_trip_mins": pd_match.get("pd_drop_trip_mins", 20),
                    })
                _CORE_KEEP = {
                    "id", "row_index", "link_sig", "customer_name", "reg_no", "frame_no",
                    "vehicle_id", "model", "mobile", "all_mobiles", "branch", "cce_name",
                    "service_type", "current_status", "has_pickup_drop", "has_appointment",
                }
                row_out = {
                    k: v for k, v in row_out.items()
                    if (k in _CORE_KEEP) or (v not in ("", [], None, False, 0))
                }
                filtered_data.append(row_out)

            # Ensure standalone PSF Free P&D items (not attached to an active customer card) still appear in CCE P&D queue
            for p_item in ([] if role_filter == "advisor" else psf_pd_list):
                if p_item["pd_id"] in seen_pd_ids:
                    continue
                src_p = str(p_item.get("pd_source") or "")
                m_cce = re.search(r"\(([^)]+)\)", src_p)
                alloc_cce_p = m_cce.group(1).strip() if m_cce else ""
                if role_filter == "cce" and user_name_filter and alloc_cce_p.lower() != user_name_filter:
                    continue
                if cce_filter and alloc_cce_p.lower() != cce_filter.lower():
                    continue
                psf_mobs = [clean_mobile_str(x) for x in (p_item.get("pd_mobiles") or []) if clean_mobile_str(x)]
                p_mob = psf_mobs[0] if psf_mobs else clean_mobile_str(p_item.get("pd_mobile") or "")
                if p_mob and p_mob not in psf_mobs:
                    psf_mobs.insert(0, p_mob)
                psf_cid = p_item.get("pd_customer_id") or (9000000 + int(p_item["pd_id"]))
                psf_dsig = p_item.get("pd_duty_sig") or customer_link_sig(psf_cid)
                psf_cpk = clean_mobile_str(p_item.get("pd_confirmed_pickup_phone") or "")
                filtered_data.append({
                    "row_index": psf_cid,
                    "link_sig": customer_link_sig(psf_cid),
                    "duty_sig": psf_dsig,
                    "confirmed_pickup_phone": psf_cpk,
                    "duty_card_url": f"/tech_duty/{psf_cid}?stage=pickup&s={psf_dsig}",
                    "pickup_duty_url": f"/tech_duty/{psf_cid}?stage=pickup&s={psf_dsig}",
                    "drop_duty_url": f"/tech_duty/{psf_cid}?stage=drop&s={psf_dsig}",
                    "customer_name": p_item.get("pd_customer_name") or "PSF Customer",
                    "vehicle_id": p_item.get("pd_reg_no") or p_item.get("pd_frame_no") or "N/A",
                    "model": p_item.get("pd_model") or "TVS",
                    "mobile": p_mob or "N/A",
                    "all_mobiles": psf_mobs,
                    "phone_details": [{"phone": m, "label": "Primary" if idx == 0 else f"Alt {idx}", "call_status": "", "is_wrong_number": False, "is_verified_right": False} for idx, m in enumerate(psf_mobs)],
                    "branch": p_item.get("pd_branch") or "Rathinam Nagar",
                    "service_type": "PSF Complaint P&D",
                    "cce_name": alloc_cce_p or "Unassigned",
                    "current_status": f"PSF Pickup & Drop Appointment ({p_item.get('pd_pickup_req_time') or '-'})",
                    "has_pickup_drop": True,
                    "is_psf_pd": True,
                    "has_appointment": True,
                    **p_item,
                })

        if search_q:
            filtered_data = [
                row for row in filtered_data
                if search_q in str(row.get("customer_name") or "").lower()
                or search_q in str(row.get("reg_no") or "").lower()
                or search_q in str(row.get("frame_no") or "").lower()
                or search_q in str(row.get("mobile") or "").lower()
            ]
        total_rows = len(filtered_data)
        pagination_meta = None
        if page_num is not None:
            start_idx = (page_num - 1) * page_limit
            end_idx = start_idx + page_limit
            filtered_data = filtered_data[start_idx:end_idx]
            pagination_meta = {
                "page": page_num,
                "limit": page_limit,
                "total": total_rows,
                "total_pages": max(1, (total_rows + page_limit - 1) // page_limit),
            }

        resp_payload = {
            "status": "success",
            "data": filtered_data,
            "service_done_without_followup_count": sd_without_fu_count,
            "service_done_without_appointment_count": sd_without_appt_count,
            "deferred_90d_hold_count": hold_90d_count,
            "cce_visible_cards_limit": cce_vis_limit,
        }
        if pagination_meta is not None:
            resp_payload["pagination"] = pagination_meta
        return jsonify(resp_payload)
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/followup/first_service_message/<int:cid>", methods=["GET"])
def api_get_first_service_message(cid):
    try:
        with db_session() as conn:
            row = conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone()
            if not row:
                return jsonify({"status": "error", "message": "Customer not found"}), 404
            r = dict(row)
            cce_mob_map = get_cce_mobile_mapping(conn)
        st_low = str(r.get("current_status") or "").strip().lower()
        if any(tok in st_low for tok in ("service done", "service skipped", "dropped", "cancel", "blacklisted", "vehicle sold")):
            return jsonify({"status": "error", "message": "SMS/WhatsApp blocked: Vehicle is already serviced or closed."}), 400
        today_iso = datetime.now().strftime("%Y-%m-%d")
        due_date = normalize_date_iso(r.get("service_due_date")) or str(r.get("service_due_date") or "").strip()
        if not due_date or today_iso >= due_date:
            return jsonify({
                "status": "error",
                "message": f"SMS/WhatsApp blocked: Due Date ({due_date or 'N/A'}) has arrived or passed. Use Call Follow-up only.",
            }), 400
        model_str = str(r.get("model") or "TVS").strip()
        _, sched = get_model_schedule(model_str)
        if sched.get("is_ev"):
            return jsonify({
                "status": "error",
                "message": "EV vehicles (iQube / Orbiter) are Paid Service only and do not have First Free Service reminders.",
            }), 400
        cutoff_km = sched["free_steps"][0][1] if sched["free_steps"] else 750
        cce_name = str(r.get("temp_assigned_cce") or r.get("cce_name") or "").strip() or "சர்வீஸ் குழு"
        cce_mob = cce_mob_map.get(cce_name.lower(), "") or clean_mobile_str(r.get("cce_mobile")) or get_dynamic_super_admin_whatsapp(conn)
        host_base = request.host_url.rstrip("/")
        appt_link = f"{host_base}/revised_booking/{cid}?s={customer_link_sig(cid)}"
        msg = build_first_service_message(
            customer_name=r.get("customer_name") or "வாடிக்கையாளர்",
            model=model_str,
            due_date=due_date,
            cutoff_km=cutoff_km,
            appointment_link=appt_link,
            cce_name=cce_name,
            cce_mobile=cce_mob,
            reg_no=str(r.get("reg_no") or "").strip(),
            branch=str(r.get("branch") or "").strip(),
        )
        mobiles = extract_customer_mobiles(r)
        return jsonify({
            "status": "success",
            "message_text": msg,
            "mobile": mobiles[0] if mobiles else "",
            "due_date": due_date,
            "cutoff_km": cutoff_km,
            "appointment_link": appt_link,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@followup_bp.route("/api/followup/mark_first_msg_sent", methods=["POST"])
def api_mark_first_msg_sent():
    data = request.get_json(silent=True) or {}
    cid = data.get("customer_id") or data.get("id")
    channel = str(data.get("channel") or "WhatsApp").strip()
    actor = str(data.get("actor_name") or "CCE").strip()
    if not cid:
        return jsonify({"status": "error", "message": "customer_id is required"}), 400
    today_iso = datetime.now().strftime("%Y-%m-%d")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as conn:
            row = conn.execute("SELECT id, customer_name, cce_name, remarks, service_due_date, current_status FROM customers WHERE id = ?", (cid,)).fetchone()
            if not row:
                return jsonify({"status": "error", "message": "Customer not found"}), 404
            st_low = str(row["current_status"] or "").strip().lower()
            if any(tok in st_low for tok in ("service done", "service skipped", "dropped", "cancel", "blacklisted", "vehicle sold")):
                return jsonify({"status": "error", "message": "Blocked: Vehicle is already serviced or closed."}), 400
            due_iso = normalize_date_iso(row["service_due_date"])
            if not due_iso or today_iso >= due_iso:
                return jsonify({"status": "error", "message": f"Blocked: Due Date ({due_iso or 'N/A'}) has arrived or passed."}), 400
            old_rem = str(row["remarks"] or "").strip()
            note = f"[{now_str}] 1st Free {channel} Sent by {actor}"
            new_rem = f"{old_rem} | {note}".strip(" |")
            conn.execute(
                """
                UPDATE customers
                SET first_msg_sent_date = ?, first_msg_channel = ?, first_msg_sent_by = ?,
                    remarks = ?, updated_at = ?
                WHERE id = ?
                """,
                (today_iso, channel, actor, new_rem, now_str, cid),
            )
            log_followup_transition(
                conn, row, action_type="first_msg_sent",
                actor_name=actor,
                notes=note,
            )
        return jsonify({
            "status": "success",
            "first_msg_sent_date": today_iso,
            "first_msg_channel": channel,
            "message": f"Message Sent saved ({today_iso}). Moves to 1st Call Follow-up tomorrow!",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@followup_bp.route("/api/followup/transfer_request", methods=["POST"])
def api_create_transfer_request():
    """CCE submits a Transfer Request (for started/appointment cards) for Admin/Uploader approval."""
    data = request.get_json(silent=True) or {}
    cid = data.get("customer_id") or data.get("id")
    target_cce = str(data.get("target_cce_name") or "").strip()
    reason = str(data.get("reason") or "").strip()
    actor = str(data.get("actor_name") or "CCE").strip()
    if not cid or not target_cce:
        return jsonify({"status": "error", "message": "customer_id and target_cce_name are required"}), 400
    try:
        with db_session() as conn:
            cust = conn.execute("SELECT id, cce_name, current_status FROM customers WHERE id = ?", (cid,)).fetchone()
            if not cust:
                return jsonify({"status": "error", "message": "Customer not found"}), 404
            from_cce = str(cust["cce_name"] or "").strip()
            conn.execute(
                """
                INSERT INTO transfer_requests (customer_id, from_cce, to_cce, reason, requested_by, status)
                VALUES (?, ?, ?, ?, ?, 'pending')
                """,
                (cid, from_cce, target_cce, reason, actor),
            )
        return jsonify({
            "status": "success",
            "message": f"Transfer Request sent ({from_cce} -> {target_cce}). Pending Admin/Uploader approval.",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@followup_bp.route("/api/followup/transfer_requests", methods=["GET"])
def api_list_transfer_requests():
    role_chk = str(session.get("user_role") or request.args.get("role") or "").strip().lower().replace(" ", "_")
    name_chk = str(session.get("user_name") or request.args.get("user_name") or "").strip()
    init_db()
    with db_session() as conn:
        if not user_has_feature_perm(conn, role_chk, name_chk, "transfer_requests"):
            return jsonify({"status": "error", "message": "Only Super Admin (or authorized user) can view Transfer Requests."}), 403
    status_q = str(request.args.get("status") or "pending").strip().lower()
    try:
        with db_session() as conn:
            rows = conn.execute(
                """
                SELECT tr.*, c.reg_no, c.frame_no, c.customer_name, c.model, c.current_status, c.service_type
                FROM transfer_requests tr
                LEFT JOIN customers c ON c.id = tr.customer_id
                WHERE (? = 'all' OR LOWER(tr.status) = ?)
                ORDER BY tr.id DESC LIMIT 200
                """,
                (status_q, status_q),
            ).fetchall()
        return jsonify({"status": "success", "count": len(rows), "data": [dict(r) for r in rows]})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


def _reassign_active_cycle_logs_on_transfer(conn, customer_id, old_cce, new_cce):
    """Move open-cycle followup_activity_logs credit from old_cce to new_cce on ownership transfer."""
    old_c = str(old_cce or "").strip()
    new_c = str(new_cce or "").strip()
    if not customer_id or not new_c or old_c.lower() == new_c.lower():
        return 0
    last_sd = conn.execute(
        """
        SELECT COALESCE(MAX(id), 0) AS mx_id
        FROM followup_activity_logs
        WHERE customer_id = ?
          AND LOWER(COALESCE(action_type, '')) IN ('service_done', 'service_done_sync')
        """,
        (int(customer_id),),
    ).fetchone()
    min_id = int(last_sd["mx_id"] or 0) if last_sd else 0
    if old_c:
        res = conn.execute(
            """
            UPDATE followup_activity_logs
            SET cce_name = ?
            WHERE customer_id = ?
              AND id > ?
              AND LOWER(TRIM(COALESCE(cce_name, ''))) = LOWER(TRIM(?))
            """,
            (new_c, int(customer_id), min_id, old_c),
        )
    else:
        res = conn.execute(
            """
            UPDATE followup_activity_logs
            SET cce_name = ?
            WHERE customer_id = ?
              AND id > ?
              AND TRIM(COALESCE(cce_name, '')) = ''
            """,
            (new_c, int(customer_id), min_id),
        )
    return int(res.rowcount or 0)


def _close_duplicate_active_siblings(conn, keep_cust_id, reg_no, frame_no, actor="System", reason="Duplicate active card merged"):
    """
    Safely close any OTHER non-closed sibling customer rows for the same vehicle (reg_no/frame_no)
    that do NOT own a separate pickup_drop record. Never deletes rows — marks current_status as
    'Merged Duplicate (Closed)' with a clear audit note pointing to keep_cust_id.
    """
    rk = clean_vehicle_id(reg_no).upper()
    fk = clean_vehicle_id(frame_no).upper()
    if not rk and not fk:
        return 0
    keep_id = int(keep_cust_id)
    sibs = conn.execute(
        """
        SELECT id, cce_name, current_status, remarks
        FROM customers
        WHERE id != ?
          AND (
              (? != '' AND REPLACE(UPPER(TRIM(COALESCE(reg_no, ''))), ' ', '') = ?)
              OR (? != '' AND REPLACE(UPPER(TRIM(COALESCE(frame_no, ''))), ' ', '') = ?)
          )
        """,
        (keep_id, rk, rk, fk, fk),
    ).fetchall()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    closed_cnt = 0
    closed_toks = ("service done", "dropped", "cancelled", "cancel", "blacklisted", "merged duplicate", "deferred - within 90 days", "skipped")
    for sr in sibs:
        st_l = str(sr["current_status"] or "").strip().lower()
        if any(tok in st_l for tok in closed_toks):
            continue
        # Only auto-close if this sibling holds NO pickup_drop row of its own!
        has_own_pd = conn.execute(
            "SELECT id FROM pickup_drop WHERE customer_id = ? LIMIT 1",
            (sr["id"],),
        ).fetchone()
        if has_own_pd:
            continue
        note = f"[{now_str}] Merged into #{keep_id} by {actor} ({reason}; prev status: {sr['current_status'] or 'Open'})"
        new_rem = f"{str(sr['remarks'] or '').strip()} | {note}".strip(" |")
        conn.execute(
            """
            UPDATE customers
            SET current_status = 'Merged Duplicate (Closed)',
                appointment_status = CASE WHEN TRIM(COALESCE(appointment_date, '')) != '' THEN 'Merged Duplicate' ELSE appointment_status END,
                cb1_status = CASE WHEN TRIM(COALESCE(cb1_date, '')) != '' AND LOWER(COALESCE(cb1_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Merged Duplicate' ELSE cb1_status END,
                cb2_status = CASE WHEN TRIM(COALESCE(cb2_date, '')) != '' AND LOWER(COALESCE(cb2_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Merged Duplicate' ELSE cb2_status END,
                cb3_status = CASE WHEN TRIM(COALESCE(cb3_date, '')) != '' AND LOWER(COALESCE(cb3_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Merged Duplicate' ELSE cb3_status END,
                f2_status = CASE WHEN TRIM(COALESCE(f2_due, '')) != '' AND LOWER(COALESCE(f2_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Merged Duplicate' ELSE f2_status END,
                f3_status = CASE WHEN TRIM(COALESCE(f3_due, '')) != '' AND LOWER(COALESCE(f3_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Merged Duplicate' ELSE f3_status END,
                remarks = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (new_rem, now_str, sr["id"]),
        )
        closed_cnt += 1
    return closed_cnt


@followup_bp.route("/api/followup/transfer_request_action", methods=["POST"])
def api_action_transfer_request():
    data = request.get_json(silent=True) or {}
    role_chk = str(session.get("user_role") or data.get("role") or "").strip().lower().replace(" ", "_")
    name_chk = str(session.get("user_name") or data.get("actor_name") or "").strip()
    init_db()
    with db_session() as conn_p:
        if not user_has_feature_perm(conn_p, role_chk, name_chk, "transfer_requests"):
            return jsonify({"status": "error", "message": "Only Super Admin can approve/reject Transfer Requests."}), 403
    req_id = data.get("request_id") or data.get("id")
    decision = str(data.get("decision") or "").strip().lower()
    reviewer = str(data.get("actor_name") or "Admin").strip()
    if not req_id or decision not in ("approve", "reject"):
        return jsonify({"status": "error", "message": "request_id and decision (approve/reject) are required"}), 400
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as conn:
            tr = conn.execute("SELECT * FROM transfer_requests WHERE id = ?", (req_id,)).fetchone()
            if not tr:
                return jsonify({"status": "error", "message": "Transfer request not found"}), 404
            if decision == "approve":
                cce_row = conn.execute(
                    "SELECT name, COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS mob FROM cces WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) LIMIT 1",
                    (tr["to_cce"],),
                ).fetchone()
                canon_target = str(cce_row["name"]).strip() if cce_row else str(tr["to_cce"]).strip()
                target_mob = clean_mobile_str(cce_row["mob"]) if cce_row else ""
                note = f"[{now_str}] Transfer Approved ({reviewer}): {tr['from_cce']} -> {canon_target} ({tr['reason'] or '-'})"
                conn.execute(
                    """
                    UPDATE customers
                    SET cce_name = ?, cce_mobile = ?,
                        cce_transfer_note = TRIM(COALESCE(cce_transfer_note, '') || ' ; ' || ?, ' ;'),
                        remarks = TRIM(COALESCE(remarks, '') || ' | ' || ?, ' |'),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (canon_target, target_mob, note, note, now_str, tr["customer_id"]),
                )
                conn.execute(
                    "UPDATE transfer_requests SET status = 'approved', reviewed_by = ?, reviewed_at = ? WHERE id = ?",
                    (reviewer, now_str, req_id),
                )
                _reassign_active_cycle_logs_on_transfer(conn, tr["customer_id"], tr["from_cce"], canon_target)
                _tc_row = conn.execute("SELECT reg_no, frame_no FROM customers WHERE id = ?", (tr["customer_id"],)).fetchone()
                _merged_n = _close_duplicate_active_siblings(
                    conn, tr["customer_id"],
                    _tc_row["reg_no"] if _tc_row else "",
                    _tc_row["frame_no"] if _tc_row else "",
                    actor=reviewer,
                    reason=f"Transfer Approved -> {canon_target}",
                ) if _tc_row else 0
                msg = f"Approved! Transferred to {canon_target}." + (f" ({_merged_n} duplicate sibling card(s) closed.)" if _merged_n else "")
            else:
                conn.execute(
                    "UPDATE transfer_requests SET status = 'rejected', reviewed_by = ?, reviewed_at = ? WHERE id = ?",
                    (reviewer, now_str, req_id),
                )
                msg = "Transfer request rejected."
        return jsonify({"status": "success", "message": msg})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@followup_bp.route("/api/followup/transfer_cce", methods=["POST"])
def api_transfer_cce():
    data = request.get_json(silent=True) or {}
    role_chk = str(session.get("user_role") or data.get("role") or "").strip().lower().replace(" ", "_")
    name_chk = str(session.get("user_name") or data.get("actor_name") or "").strip()
    init_db()
    with db_session() as conn_p:
        if not user_has_feature_perm(conn_p, role_chk, name_chk, "transfer_requests"):
            return jsonify({"status": "error", "message": "Follow-up Transfer is restricted to Super Admin only."}), 403
    cid = data.get("customer_id") or data.get("id")
    target_cce = str(data.get("target_cce_name") or "").strip()
    actor = str(data.get("actor_name") or "CCE").strip()
    reason = str(data.get("reason") or "").strip()
    if not cid or not target_cce:
        return jsonify({"status": "error", "message": "customer_id and target_cce_name are required"}), 400
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as conn:
            cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone()
            if not cust:
                return jsonify({"status": "error", "message": "Customer not found"}), 404
            st_chk = str(cust["current_status"] or "").lower()
            ct_chk = str(cust["contacted_status"] or "").lower()
            if not any(t in st_chk for t in ("appointment", "reschedule", "re-entry", "re entry")) and "appointment" not in ct_chk:
                return jsonify({
                    "status": "error",
                    "message": "Transfer is allowed ONLY when Appointment Fixed is active (not Call Back / other statuses).",
                }), 400
            cce_row = conn.execute(
                "SELECT name, COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS mob FROM cces WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) LIMIT 1",
                (target_cce,),
            ).fetchone()
            if not cce_row:
                return jsonify({"status": "error", "message": f"CCE '{target_cce}' not found"}), 404
            canon_target = str(cce_row["name"]).strip()
            target_mob = clean_mobile_str(cce_row["mob"])
            old_cce = str(cust["cce_name"] or "").strip() or "Unassigned"
            t_note = f"[{now_str}] Transferred: {old_cce} -> {canon_target} (by {actor})" + (f" | {reason}" if reason else "")
            old_t_note = str(cust["cce_transfer_note"] or "").strip()
            new_t_note = f"{old_t_note} ; {t_note}".strip(" ;")
            old_rem = str(cust["remarks"] or "").strip()
            new_rem = f"{old_rem} | {t_note}".strip(" |")
            conn.execute(
                """
                UPDATE customers
                SET cce_name = ?, cce_mobile = ?, temp_assigned_cce = '', temp_cce_from = '', temp_cce_to = '',
                    cce_transfer_note = ?, remarks = ?, updated_at = ?
                WHERE id = ?
                """,
                (canon_target, target_mob, new_t_note, new_rem, now_str, cid),
            )
            log_followup_transition(
                conn, cust, action_type="cce_transfer",
                actor_name=actor,
                actor_role=role_chk or "super_admin",
                updates_applied={"cce_name": canon_target},
                notes=t_note,
            )
            _reassign_active_cycle_logs_on_transfer(conn, cid, old_cce, canon_target)
            _merged_n = _close_duplicate_active_siblings(
                conn, cid, cust["reg_no"], cust["frame_no"], actor=actor, reason=f"Direct Transfer -> {canon_target}"
            )
        return jsonify({
            "status": "success",
            "from_cce": old_cce,
            "to_cce": canon_target,
            "cce_mobile": target_mob,
            "transfer_note": t_note,
            "merged_duplicates": _merged_n,
            "message": f"Follow-up transferred from {old_cce} to {canon_target}!" + (f" ({_merged_n} duplicate sibling card(s) closed.)" if _merged_n else ""),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


def _query_appointment_activity_rows(conn, target_date, cce_filter=""):
    """
    Fetch all Appointments Created or Rescheduled on `target_date` (YYYY-MM-DD),
    including Round-1/Callback appointments where appointment_calling_date may be blank.
    """
    t_iso = normalize_date_iso(target_date) or datetime.now().strftime("%Y-%m-%d")
    cce_low = str(cce_filter or "").strip().lower()
    pd_cids = {
        int(pr[0]) for pr in conn.execute("SELECT DISTINCT customer_id FROM pickup_drop WHERE customer_id IS NOT NULL").fetchall()
    }
    rows = conn.execute(
        """
        SELECT id, reg_no, frame_no, model, customer_name, mobile_1, mobile_2, mobile_3, mobile_4,
               cce_name, branch, service_type, appointment_date, appointment_calling_date,
               first_appt_created_at, first_appointment_date,
               resched_1_date, resched_1_calling_date, resched_2_date, resched_2_calling_date,
               current_status, contacted_status,
               f1_date, f2_actual, f3_actual, cb1_actual, cb2_actual, cb3_actual, updated_at
        FROM customers
        WHERE SUBSTR(COALESCE(first_appt_created_at, ''), 1, 10) = ?
           OR SUBSTR(COALESCE(appointment_calling_date, ''), 1, 10) = ?
           OR SUBSTR(COALESCE(resched_1_calling_date, ''), 1, 10) = ?
           OR SUBSTR(COALESCE(resched_2_calling_date, ''), 1, 10) = ?
           OR (
               TRIM(COALESCE(appointment_date, '')) != ''
               AND (LOWER(COALESCE(current_status, '')) LIKE '%appointment%' OR LOWER(COALESCE(contacted_status, '')) LIKE '%appointment%')
               AND (
                   SUBSTR(COALESCE(f1_date, ''), 1, 10) = ?
                   OR SUBSTR(COALESCE(f2_actual, ''), 1, 10) = ?
                   OR SUBSTR(COALESCE(f3_actual, ''), 1, 10) = ?
                   OR SUBSTR(COALESCE(cb1_actual, ''), 1, 10) = ?
                   OR SUBSTR(COALESCE(cb2_actual, ''), 1, 10) = ?
                   OR SUBSTR(COALESCE(cb3_actual, ''), 1, 10) = ?
               )
           )
        ORDER BY id DESC
        """,
        (t_iso, t_iso, t_iso, t_iso, t_iso, t_iso, t_iso, t_iso, t_iso, t_iso),
    ).fetchall()

    def _fmt_readable_dt(raw_v):
        s = str(raw_v or "").strip()
        if not s:
            return ""
        d_i, slot_i = extract_date_and_slot_12h(s)
        if d_i:
            dt_o = parse_date_obj(d_i)
            d_disp = dt_o.strftime("%d-%b-%Y") if dt_o else d_i
            return f"{d_disp} {slot_i}".strip()
        return s.replace("T", " ")

    results = []
    for r in rows:
        cce_nm = str(r["cce_name"] or "").strip()
        if cce_low and cce_nm.lower() != cce_low:
            continue
        cur_st = str(r["current_status"] or "").strip()
        cur_st_low = cur_st.lower()
        # Exclude dropped/cancelled, blacklisted, and auto-bumped "Not Contactable" cards (customer did not reschedule)
        if any(tok in cur_st_low for tok in ("dropped", "cancel", "blacklisted", "not contactable", "skipped", "not interested")):
            continue
        rs1_call = normalize_date_iso(r["resched_1_calling_date"])
        rs2_call = normalize_date_iso(r["resched_2_calling_date"])
        is_resched = (rs1_call == t_iso) or (rs2_call == t_iso)
        action_lbl = "Rescheduled" if is_resched else "Created"

        # Accurate created timestamp (prefer explicit appt creation or matching callback/followup on t_iso)
        matched_call_ts = ""
        for col_ts in (
            r["appointment_calling_date"], r["first_appt_created_at"],
            r["cb3_actual"], r["cb2_actual"], r["cb1_actual"],
            r["f3_actual"], r["f2_actual"], r["f1_date"],
        ):
            ts_s = str(col_ts or "").strip()
            if ts_s and normalize_date_iso(ts_s) == t_iso:
                matched_call_ts = ts_s
                break
        first_created_at = str(matched_call_ts or r["first_appt_created_at"] or r["appointment_calling_date"] or r["f1_date"] or "").strip()
        first_appt = str(r["first_appointment_date"] or r["appointment_date"] or "").strip()
        resched_called_at = str((r["resched_2_calling_date"] if rs2_call == t_iso else r["resched_1_calling_date"]) or "").strip()
        resched_dt = str((r["resched_2_date"] if rs2_call == t_iso else r["resched_1_date"]) or r["resched_2_date"] or r["resched_1_date"] or "").strip()
        arrival_dt = (resched_dt or first_appt) if is_resched else first_appt
        arr_iso, _ = extract_date_and_slot_12h(arrival_dt)
        is_done = "service done" in cur_st_low
        is_pd = (r["id"] in pd_cids) or ("p&d" in cur_st_low)
        mobiles = extract_customer_mobiles(dict(r))
        results.append({
            "id": r["id"],
            "reg_no": str(r["reg_no"] or "").strip(),
            "frame_no": str(r["frame_no"] or "").strip(),
            "model": str(r["model"] or "").strip(),
            "customer_name": str(r["customer_name"] or "").strip(),
            "mobile": ", ".join(mobiles) if mobiles else "",
            "service_type": str(r["service_type"] or "").strip(),
            "is_pd": is_pd,
            "is_service_done": is_done,
            "first_appt_created_at": first_created_at,
            "first_appointment_date": _fmt_readable_dt(first_appt) or first_appt,
            "resched_called_at": resched_called_at if is_resched else "",
            "rescheduled_date": (_fmt_readable_dt(resched_dt) or resched_dt) if is_resched else "",
            "arrival_date": _fmt_readable_dt(arrival_dt) or arrival_dt,
            "arrival_sort_key": f"{0 if not is_resched else 1}|{arr_iso or '9999-99-99'}|{arrival_dt}",
            "action_type": action_lbl,
            "cce_name": cce_nm,
            "branch": str(r["branch"] or "").strip(),
            "current_status": cur_st,
        })
    results.sort(key=lambda x: (x["arrival_sort_key"], x["customer_name"].lower()))
    return t_iso, results


@followup_bp.route("/api/followup/appointment_list", methods=["GET"])
def api_get_appointment_list():
    sess_role = str(session.get("user_role") or "").strip().lower()
    req_role = str(request.args.get("role") or "").strip().lower()
    if sess_role == "advisor" or req_role == "advisor":
        return jsonify({"status": "error", "message": "Appointment List is restricted to CCE / Admin roles."}), 403
    target_date = request.args.get("date") or datetime.now().strftime("%Y-%m-%d")
    cce_filter = str(request.args.get("cce") or "").strip()
    if sess_role == "cce" and session.get("user_name"):
        cce_filter = str(session.get("user_name") or "").strip()
    try:
        with db_session() as conn:
            t_iso, rows = _query_appointment_activity_rows(conn, target_date, cce_filter)
        return jsonify({"status": "success", "date": t_iso, "count": len(rows), "data": rows})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@followup_bp.route("/api/followup/appointment_list/export", methods=["GET"])
def api_export_appointment_list():
    sess_role = str(session.get("user_role") or "").strip().lower()
    req_role = str(request.args.get("role") or "").strip().lower()
    if sess_role == "advisor" or req_role == "advisor":
        return jsonify({"status": "error", "message": "Appointment List export is restricted to CCE / Admin roles."}), 403
    target_date = request.args.get("date") or datetime.now().strftime("%Y-%m-%d")
    cce_filter = str(request.args.get("cce") or "").strip()
    if sess_role == "cce" and session.get("user_name"):
        cce_filter = str(session.get("user_name") or "").strip()
    try:
        with db_session() as conn:
            t_iso, rows = _query_appointment_activity_rows(conn, target_date, cce_filter)

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Appointment List"
        headers = [
            "S.No", "Action", "Mode", "Service Type", "Registration No", "Frame No", "Model",
            "Customer Name", "Mobile Number(s)", "First Created At", "First Appt Fixed Date",
            "Reschedule Follow-up At", "New Reschedule Date", "DMS Arrival Date", "Status", "CCE Name", "Branch",
        ]
        ws.append(headers)
        hdr_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
        hdr_font = Font(bold=True, color="FFFFFF")
        fill_created = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
        fill_resched = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
        fill_done = PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid")
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = hdr_fill
            cell.font = hdr_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

        for idx, r in enumerate(rows, 1):
            mode_lbl = "Pickup & Drop" if r.get("is_pd") else "Walk-in"
            st_lbl = "Service Done" if r.get("is_service_done") else "Pending Visit"
            ws.append([
                idx,
                r["action_type"],
                mode_lbl,
                r.get("service_type") or "",
                r["reg_no"],
                r["frame_no"],
                r["model"],
                r["customer_name"],
                r["mobile"],
                r["first_appt_created_at"],
                r["first_appointment_date"],
                r["resched_called_at"],
                r["rescheduled_date"],
                r["arrival_date"],
                st_lbl,
                r["cce_name"],
                r["branch"],
            ])
            row_fill = fill_done if r.get("is_service_done") else (fill_resched if r["action_type"] == "Rescheduled" else fill_created)
            ws.cell(row=idx + 1, column=2).fill = row_fill
            ws.cell(row=idx + 1, column=15).fill = row_fill

        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 42)

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        suffix = f"_{cce_filter.replace(' ', '_')}" if cce_filter else "_All_CCEs"
        fname = f"Appointment_List_{t_iso}{suffix}.xlsx"
        return Response(
            buf.getvalue(),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@followup_bp.route("/api/followup/first_free_audit_queue", methods=["GET"])
def api_first_free_audit_queue():
    """Return 1st Free Service records marked Dropped / Other Dealer / Vehicle Sold awaiting Admin/Super Admin/Uploader confirmation."""
    role_chk = str(session.get("user_role") or request.args.get("role") or "").strip().lower().replace(" ", "_")
    name_chk = str(session.get("user_name") or request.args.get("user_name") or "").strip()
    init_db()
    try:
        with db_session() as conn:
            if role_chk and not user_has_feature_perm(conn, role_chk, name_chk, "audit_queue"):
                return jsonify({"status": "error", "message": "Access denied: Audit Queue permission required."}), 403
            rows = conn.execute(
                """
                SELECT id, reg_no, frame_no, customer_name, model, sale_date, service_type,
                       service_due_date, cce_name, branch, current_status, dropped_reason,
                       other_dealer_service_status, contacted_status, blacklist_status,
                       remarks, updated_at, mobile_1, mobile_2, mobile_3, mobile_4
                FROM customers
                WHERE LOWER(COALESCE(current_status, '')) LIKE 'pending%audit%'
                ORDER BY updated_at DESC, id DESC
                """
            ).fetchall()
        out_rows = []
        for r in rows:
            d = dict(r)
            raw_st = str(d.get("current_status") or "").strip()
            if "ved" in raw_st.lower() and "audit" in raw_st.lower():
                d["current_status"] = re.sub(r"\bvedh?a\s*", "", raw_st, flags=re.IGNORECASE).strip() or "Pending Audit"
            mobs = []
            for mc in ("mobile_1", "mobile_2", "mobile_3", "mobile_4"):
                mv = clean_mobile_str(d.get(mc))
                if mv and mv not in mobs:
                    mobs.append(mv)
            d["all_mobiles"] = mobs
            d["mobile"] = mobs[0] if mobs else ""
            d["drop_reason_display"] = (
                str(d.get("dropped_reason") or "").strip()
                or str(d.get("other_dealer_service_status") or "").strip()
                or str(d.get("blacklist_status") or "").strip()
                or str(d.get("contacted_status") or "").strip()
            )
            out_rows.append(d)
        return jsonify({"status": "success", "count": len(out_rows), "data": out_rows})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@followup_bp.route("/api/followup/first_free_audit_action", methods=["POST"])
def api_first_free_audit_action():
    """Admin / Super Admin / Uploader confirms (final close) or rejects (returns to CCE) a 1st Free Service audit item."""
    data = request.get_json(silent=True) or {}
    role_chk = str(session.get("user_role") or data.get("role") or "").strip().lower().replace(" ", "_")
    name_chk = str(session.get("user_name") or data.get("actor_name") or "").strip()
    cid = data.get("customer_id") or data.get("id")
    decision = str(data.get("decision") or "").strip().lower()  # 'approve' or 'reject'
    actor = str(data.get("actor_name") or "Admin / Uploader").strip()
    note = str(data.get("note") or "").strip()
    if not cid or decision not in ("approve", "reject"):
        return jsonify({"status": "error", "message": "customer_id and valid decision (approve/reject) are required"}), 400
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    init_db()
    try:
        with db_session() as conn:
            if role_chk and not user_has_feature_perm(conn, role_chk, name_chk, "audit_queue"):
                return jsonify({"status": "error", "message": "Access denied: Audit Queue permission required."}), 403
            row = conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone()
            if not row:
                return jsonify({"status": "error", "message": "Customer not found"}), 404
            old_rem = str(row["remarks"] or "").strip()
            if decision == "approve":
                drp = str(row["dropped_reason"] or "").strip() or "Dropped (Audit Confirmed)"
                final_st = drp if any(k in drp.lower() for k in ("vehicle sold", "other dealer", "blacklisted")) else "Appointment Dropped / Cancelled"
                new_rem = f"{old_rem} | [{now_str}] Audit Approved by {actor}" + (f": {note}" if note else "")
                conn.execute(
                    "UPDATE customers SET current_status = ?, remarks = ?, updated_at = ? WHERE id = ?",
                    (final_st, new_rem.strip(" |"), now_str, cid),
                )
                msg = f"Approved & Closed as '{final_st}'."
            else:
                new_rem = f"{old_rem} | [{now_str}] Audit Reopened by {actor} -> Returned to CCE" + (f": {note}" if note else "")
                conn.execute(
                    """
                    UPDATE customers
                    SET current_status = 'Follow-up Not Started',
                        dropped_reason = '',
                        blacklist_status = '',
                        other_dealer_service_status = '',
                        out_of_station_type = '',
                        remarks = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (new_rem.strip(" |"), now_str, cid),
                )
                msg = "Reopened & Returned to CCE active follow-up queue."
            log_followup_transition(conn, row, action_type=f"audit_{decision}", actor_name=actor, notes=note)
        return jsonify({"status": "success", "message": msg})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@followup_bp.route("/api/reports/advisor_stock_details", methods=["GET"])
def api_advisor_stock_details():
    """Return exact vehicle rows for a clicked cell in Advisor-wise Stock Report (including Unassigned)."""
    advisor_q = str(request.args.get("advisor") or "").strip()
    col_q = str(request.args.get("col") or "closing_stock").strip().lower()
    branch_q = str(request.args.get("branch") or "").strip()
    from_date = normalize_date_iso(request.args.get("from_date"))
    to_date = normalize_date_iso(request.args.get("to_date"))

    try:
        with db_session() as conn:
            entries, _, _ = _iter_canonical_stock_entries(
                conn,
                ref_start=from_date,
                ref_end=to_date,
                branch_filter=branch_q,
                include_s605_only_deliveries=True,
            )
            matched = []
            for e in entries:
                if advisor_q and e["adv_stock_key"].lower() != advisor_q.lower():
                    continue
                hit = (
                    (col_q == "previous_stock" and e["was_open_at_start"])
                    or (col_q in ("today_jc", "today_inflow") and e["is_inflow_in_rng"])
                    or (col_q == "today_delivery" and e["is_del_in_rng"])
                    or (col_q == "closing_stock" and e["is_closing_open"])
                )
                if hit:
                    matched.append({
                        "jc_no": e["jc_no"],
                        "reg_no": e["reg_no"],
                        "frame_no": e["frame_no"],
                        "customer_name": e["customer_name"],
                        "model": e["model"],
                        "job_card_date": e["jc_iso"],
                        "veh_in_time": e["veh_in_time"],
                        "jc_closed_time": e["jc_closed_time"] or e["del_iso"] or "",
                        "service_type": e["service_type"],
                        "advisor_name": e["adv_stock_key"],
                        "branch": e["eff_br"],
                        "jc_status": e["jc_status"] or ("Closed" if e["is_delivered"] else "Open"),
                    })
        return jsonify({"status": "success", "count": len(matched), "data": matched})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@followup_bp.route("/api/admin/sync_90d_hold", methods=["POST"])
def api_sync_90d_hold():
    """Run existing DB 90-day Last Service Date cleanup / re-evaluation (Super Admin / Admin)."""
    data = request.get_json(silent=True) or {}
    role = str(data.get("role") or request.args.get("role") or "").strip().lower()
    if role not in ("super_admin", "admin"):
        return jsonify({"status": "error", "message": "Admin / Super Admin role required!"}), 403
    init_db()
    from upload import promote_due_90d_customers
    res_prom = promote_due_90d_customers()
    res_hold = sync_existing_90d_holds()
    return jsonify({
        "status": "success",
        "held_count": res_hold.get("held_count", 0),
        "promoted_count": res_prom.get("promoted_count", 0),
        "checked_count": res_hold.get("checked_count", 0),
        "message": f"3-Month (<90D) Hold Sync Complete: {res_hold.get('held_count', 0)} moved to Hold, {res_prom.get('promoted_count', 0)} released to Follow-up.",
    })


@followup_bp.route("/api/followup/update_customer", methods=["POST"])
def update_customer():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    if not row_index:
        return jsonify({"status": "error", "message": "Invalid row index!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404
            ok_own, err_own = check_cce_card_ownership(cust_row)
            if not ok_own:
                return jsonify({"status": "error", "message": err_own}), 403

            updates = {"updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
            if str(data.get("customer_name", "")).strip():
                updates["customer_name"] = str(data.get("customer_name", "")).strip()
            if str(data.get("model", "")).strip():
                updates["model"] = normalize_master_vehicle_model(data.get("model", "")) or str(data.get("model", "")).strip()
            if str(data.get("address", "")).strip():
                updates["address"] = str(data.get("address", "")).strip()
            if str(data.get("reg_no", "")).strip():
                updates["reg_no"] = clean_vehicle_id(data.get("reg_no", ""))
            if str(data.get("frame_no", "")).strip():
                updates["frame_no"] = clean_vehicle_id(data.get("frame_no", ""))
            if str(data.get("mobile1", "")).strip():
                updates["mobile_1"] = str(data.get("mobile1", "")).strip()
            if str(data.get("mobile2", "")).strip():
                updates["mobile_2"] = str(data.get("mobile2", "")).strip()
            if str(data.get("mobile3", "")).strip():
                updates["mobile_3"] = str(data.get("mobile3", "")).strip()
            if str(data.get("prev_service_type", "")).strip():
                updates["last_service_type"] = str(data.get("prev_service_type", "")).strip()
            if str(data.get("prev_service_date", "")).strip():
                updates["last_service_date"] = str(data.get("prev_service_date", "")).strip()
            if str(data.get("prev_service_km", "")).strip():
                updates["last_service_km"] = str(data.get("prev_service_km", "")).strip()

            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
        return jsonify({"status": "success", "message": "Customer details updated successfully!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/followup/service_done", methods=["POST"])
def service_done():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    actual_date = str(data.get("actual_service_date", "")).strip()
    remarks = str(data.get("remarks", "")).strip()
    is_reentry = bool(data.get("is_reentry", False))

    if not row_index or not actual_date:
        return jsonify({"status": "error", "message": "Row index and Actual Service Date are required!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404
            ok_own, err_own = check_cce_card_ownership(cust_row)
            if not ok_own:
                return reject_with_misuse_log(err_own, "Cross-CCE Ownership Blocked", status_code=403, conn=conn, cust_row=cust_row)
            ok_mut, err_mut = check_card_mutable(cust_row)
            if not ok_mut:
                return reject_with_misuse_log(err_mut, "Terminal Card Overwrite Blocked", status_code=400, conn=conn, cust_row=cust_row)

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            existing_rem = str(cust_row["remarks"] or "").strip()
            final_rem = existing_rem
            if remarks:
                final_rem = f"{existing_rem}, {remarks}" if existing_rem and existing_rem.lower() != "nan" else remarks

            # Auto-verify against S604/S605 service_vehicles before leaving card in 'Awaiting S604'
            from db import find_recent_service_jc_for_customer
            _f1_iso = normalize_date_iso(cust_row["f1_date"] or "")
            _due_iso = normalize_date_iso(cust_row["service_due_date"] or "")
            _lsd_iso = normalize_date_iso(cust_row["last_service_date"] or "")
            _min_chk = ""
            if _lsd_iso:
                _min_chk = _lsd_iso
            elif _f1_iso:
                _min_chk = _f1_iso
            elif _due_iso:
                _d_obj = parse_date_obj(_due_iso)
                _min_chk = format_date_iso(_d_obj - timedelta(days=90)) if _d_obj else ""
            _sv_hit = find_recent_service_jc_for_customer(conn, cust_row, min_date_iso=_min_chk)
            if _sv_hit:
                _jc_dt = _sv_hit["jc_date"]
                _came_before_fu = (not _f1_iso) or (_jc_dt < _f1_iso)
                _tgt_st = "Service Done Without Follow-up" if _came_before_fu else "Service Done"
                _upd_sv = {
                    "current_status": _tgt_st,
                    "actual_service_date": _jc_dt,
                    "last_service_date": _jc_dt,
                    "last_service_type": _sv_hit["service_type"],
                    "remarks": final_rem,
                    "updated_at": now_str,
                }
                if _came_before_fu:
                    for _bk in (
                        "f1_date", "f1_status", "f2_due", "f2_actual", "f2_status",
                        "f3_due", "f3_actual", "f3_status", "cb1_date", "cb1_actual", "cb1_status",
                        "cb2_date", "cb2_actual", "cb2_status", "cb3_date", "cb3_actual", "cb3_status",
                        "appointment_date", "appointment_through", "appointment_status",
                        "resched_1_date", "resched_1_status", "resched_2_date",
                        "reentry_due_date", "reentry_status",
                    ):
                        _upd_sv[_bk] = ""
                elif is_reentry:
                    _upd_sv["reentry_status"] = "Service Done"
                elif str(cust_row["resched_1_date"] or "").strip():
                    _upd_sv["resched_1_status"] = "Service Done"
                else:
                    _upd_sv["appointment_status"] = "Service Done"
                _set_sv = ", ".join(f"{k} = ?" for k in _upd_sv.keys())
                conn.execute(f"UPDATE customers SET {_set_sv} WHERE id = ?", list(_upd_sv.values()) + [cust_row["id"]])
                log_followup_transition(
                    conn, cust_row, action_type="service_done_auto_verified", actor_role="cce",
                    updates_applied=_upd_sv,
                    notes=f"Auto-closed via {_sv_hit['service_type']} JC #{_sv_hit['jc_no']} ({_jc_dt})",
                )
                return jsonify({
                    "status": "success",
                    "auto_closed": True,
                    "message": f"✅ S604/S605 JC #{_sv_hit['jc_no']} ({_jc_dt}, {_sv_hit['service_type']}) ஏற்கனவே உள்ளது — '{_tgt_st}' என மாற்றப்பட்டது!",
                })

            updates = {
                "current_status": f"Appointment Done - Awaiting S604 ({actual_date})",
                "remarks": final_rem,
                "updated_at": now_str,
            }
            if is_reentry:
                updates["reentry_status"] = "Appointment Done (Awaiting S604)"
            elif str(cust_row["resched_1_date"] or "").strip():
                updates["resched_1_status"] = "Appointment Done (Awaiting S604)"
            else:
                updates["appointment_status"] = "Appointment Done (Awaiting S604)"

            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
            log_followup_transition(
                conn,
                cust_row,
                action_type="appointment_done_awaiting_s604",
                actor_role="cce",
                updates_applied=updates,
                notes=remarks or f"Appointment Done - Awaiting S604 ({actual_date})",
            )
        return jsonify({"status": "success", "message": "Appointment Done recorded (Awaiting S604 verification)."})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/followup/reschedule", methods=["POST"])
def reschedule_appointment():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    reschedule_date = str(data.get("reschedule_date", "")).strip()
    reason = str(data.get("reason", "")).strip()
    action_mode = str(data.get("action_mode", "")).strip().lower()
    pickup_required = str(data.get("pickup_required", "No")).strip()
    pd_req_type = str(data.get("pd_type_of_request", "Pickup & Drop")).strip()
    is_p_only = pd_req_type.lower() == "pickup only"
    pd_branch = str(data.get("pd_branch", "")).strip()
    pd_condition = str(data.get("pd_vehicle_condition", "Running Condition")).strip()
    pd_pickup_dt = str(data.get("pd_pickup_dt", "")).strip()
    pd_drop_dt = "" if is_p_only else str(data.get("pd_drop_dt", "")).strip()
    pd_pickup_loc = str(data.get("pd_pickup_location", "")).strip()
    pd_drop_loc = "" if is_p_only else str(data.get("pd_dropping_location", "")).strip()
    pd_pickup_chg = data.get("pd_pickup_charge", "")
    pd_drop_chg = "" if is_p_only else data.get("pd_drop_charge", "")
    pd_total_chg = data.get("pd_total_charge", "")

    if not row_index or not reschedule_date:
        return jsonify({"status": "error", "message": "Row index and Reschedule Date are required!"}), 400

    for chk_val, chk_lbl in ((reschedule_date, "Reschedule Date"), (pd_pickup_dt, "Pickup Reschedule Date"), (pd_drop_dt, "Drop Reschedule Date")):
        if chk_val:
            ok_bd, err_bd = validate_not_backdated(chk_val, chk_lbl)
            if not ok_bd:
                return reject_with_misuse_log(err_bd, "Backdated Entry Blocked", customer_id=row_index)
            ok_fh, err_fh = validate_future_horizon(chk_val, chk_lbl, max_days=30)
            if not ok_fh:
                return reject_with_misuse_log(err_fh, "Far-Future Date Blocked", customer_id=row_index)

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404
            ok_own, err_own = check_cce_card_ownership(cust_row)
            if not ok_own:
                return reject_with_misuse_log(err_own, "Cross-CCE Ownership Blocked", status_code=403, conn=conn, cust_row=cust_row)
            ok_mut, err_mut = check_card_mutable(cust_row)
            if not ok_mut:
                return reject_with_misuse_log(err_mut, "Terminal Card Overwrite Blocked", status_code=400, conn=conn, cust_row=cust_row)

            now_dt = datetime.now()
            now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            today_iso_r = now_dt.strftime("%Y-%m-%d")
            existing_rem = str(cust_row["remarks"] or "").strip()
            final_rem = existing_rem
            if reason:
                final_rem = f"{existing_rem}, Resched: {reason}" if existing_rem and existing_rem.lower() != "nan" else f"Resched: {reason}"

            updates = {"remarks": final_rem, "updated_at": now_str}
            if pd_branch:
                updates["branch"] = pd_branch

            is_pd_flag = pickup_required in ["Yes", "ஆம்"]
            eff_resched = (pd_pickup_dt or reschedule_date) if is_pd_flag else reschedule_date
            target_iso = normalize_date_iso(eff_resched)
            is_same_day_tc = (action_mode == "same_day_time_change") or (target_iso == today_iso_r)

            r1 = str(cust_row["resched_1_date"] or "").strip()
            r2 = str(cust_row["resched_2_date"] or "").strip()
            re_due = str(cust_row["reentry_due_date"] or "").strip()
            cur_st_low = str(cust_row["current_status"] or "").strip().lower()

            if is_same_day_tc:
                if target_iso != today_iso_r:
                    return jsonify({"status": "error", "message": "Same-Day Time Change இன்றைய தேதிக்கு மட்டுமே அனுமதிக்கப்படும்."}), 400
                t_dt_obj = parse_dt_flexible(eff_resched)
                if t_dt_obj and t_dt_obj <= now_dt:
                    return jsonify({"status": "error", "message": "Same-Day Time Change-க்கு தற்போதைய நேரத்திற்குப் பிந்தைய நேரத்தைத் தேர்ந்தெடுக்கவும்!"}), 400
                tc_cnt = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM followup_activity_logs WHERE customer_id = ? AND action_type = 'same_day_time_change' AND event_date = ?",
                    (cust_row["id"], today_iso_r),
                ).fetchone()["cnt"]
                if int(tc_cnt or 0) >= 2:
                    return reject_with_misuse_log(
                        "ஒரே நாளில் அதிகபட்சம் 2 முறை மட்டுமே Same-Day Time Change செய்ய முடியும்! அடுத்த நாளுக்கு Reschedule செய்யவும்.",
                        "Excess Same-Day Time Change Blocked",
                        conn=conn,
                        cust_row=cust_row,
                    )
            else:
                if r2 or re_due or "re-entry" in cur_st_low or "re entry" in cur_st_low:
                    return reject_with_misuse_log(
                        "After 2nd Reschedule or on Re-entry Appointment, further Reschedule is not allowed! Please mark Service Done or Not Done.",
                        "Excess Reschedule Blocked",
                        conn=conn,
                        cust_row=cust_row,
                    )
                if r1:
                    r1_call_raw = str(cust_row["resched_1_calling_date"] or "").strip()
                    r1_call_dt = parse_dt_flexible(r1_call_raw)
                    r1_call_iso = normalize_date_iso(r1_call_raw)
                    if r1_call_dt and abs((now_dt - r1_call_dt).total_seconds()) < 120:
                        return reject_with_misuse_log(
                            "1st Reschedule was just saved moments ago! Duplicate 2nd Reschedule blocked.",
                            "Rapid Duplicate Reschedule (<2m) Blocked",
                            conn=conn,
                            cust_row=cust_row,
                        )
                    _r1_stat_low = str(cust_row["resched_1_status"] or "").strip().lower()
                    _r1_was_unreach = any(
                        tok in _r1_stat_low
                        for tok in ("not contactable", "not reachable", "switch off", "ringing not response")
                    )
                    if r1_call_iso and r1_call_iso == today_iso_r and not _r1_was_unreach:
                        return reject_with_misuse_log(
                            "ஒரே நாளில் 1st Reschedule மற்றும் 2nd Reschedule இரண்டையும் செய்ய முடியாது! Reschedule தேதிக்குப் பிறகு முயற்சிக்கவும்.",
                            "Same-Day 2nd Reschedule Blocked",
                            conn=conn,
                            cust_row=cust_row,
                        )
                    if r1_call_iso and r1_call_iso == today_iso_r and _r1_was_unreach:
                        final_rem = f"{final_rem} | [Customer Called Back]".strip(" |") if final_rem else "[Customer Called Back]"
                        updates["remarks"] = final_rem
            eff_br = pd_branch or str(cust_row["branch"] or "").strip()
            existing_pd_row = get_existing_pickup_row(conn, cust_row) if is_same_day_tc else None
            effective_pd_update = is_pd_flag or bool(existing_pd_row and str(existing_pd_row["booking_confirmation_status"] or "").lower() != "cancelled")
            with pd_slot_transaction(conn):
                if effective_pd_update:
                    p_d, p_s = extract_date_and_slot_12h(eff_resched)
                    if is_pd_flag:
                        d_d, d_s = extract_date_and_slot_12h(pd_drop_dt) if (not is_p_only and pd_drop_dt) else ("", "")
                        chk_req_type = pd_req_type
                    else:
                        ex_req_t = str(existing_pd_row["type_of_request"] or "Pickup & Drop").strip()
                        chk_req_type = ex_req_t
                        if ex_req_t.lower() == "pickup only":
                            d_d, d_s = "", ""
                        else:
                            d_raw_ex = str(existing_pd_row["drop_req_time"] or "").strip()
                            d_d, d_s = extract_date_and_slot_12h(d_raw_ex)
                    ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                        conn,
                        branch=eff_br,
                        pickup_date=p_d,
                        pickup_time=p_s,
                        drop_date=d_d,
                        drop_time=d_s,
                        appt_date=target_iso,
                        pickup_required=True,
                        type_of_request=chk_req_type,
                        exclude_customer_id=cust_row["id"],
                        allow_same_day_pd=bool(is_same_day_tc),
                    )
                    if not ok_sch:
                        return jsonify({"status": "error", "message": err_sch}), code_sch
                else:
                    a_d_r, a_s_r = extract_date_and_slot_12h(reschedule_date)
                    if a_d_r and a_s_r and eff_br:
                        ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                            conn, branch=eff_br, appt_date=a_d_r, appt_time=a_s_r,
                            pickup_required=False, exclude_customer_id=cust_row["id"],
                        )
                        if not ok_sch:
                            return jsonify({"status": "error", "message": err_sch}), code_sch
            if not str(cust_row["first_appointment_date"] or "").strip() and str(cust_row["appointment_date"] or "").strip():
                updates["first_appointment_date"] = str(cust_row["appointment_date"]).strip()
            if is_same_day_tc:
                updates["appointment_date"] = eff_resched
                if r1 and normalize_date_iso(r1) == today_iso_r:
                    updates["resched_1_date"] = eff_resched
                if r2 and normalize_date_iso(r2) == today_iso_r:
                    updates["resched_2_date"] = eff_resched
                updates["current_status"] = f"Appointment Fixed ({'P&D: ' if effective_pd_update else ''}Time Changed: {eff_resched})"
            else:
                if is_pd_flag:
                    updates["appointment_date"] = eff_resched
                if not r1:
                    updates["appointment_status"] = "Not Done"
                    updates["appointment_not_done_reason"] = reason
                    updates["resched_1_calling_date"] = now_str
                    updates["resched_1_date"] = eff_resched
                    updates["resched_1_status"] = "Pending"
                    updates["current_status"] = f"1st Reschedule ({'P&D: ' if is_pd_flag else ''}{eff_resched})"
                else:
                    updates["resched_1_status"] = "Not Done"
                    updates["resched_1_not_done_reason"] = reason
                    updates["resched_2_calling_date"] = now_str
                    updates["resched_2_date"] = eff_resched
                    updates["current_status"] = f"2nd Reschedule ({'P&D: ' if is_pd_flag else ''}{eff_resched})"

            actor_resched = str(session.get("user_name") or cust_row["cce_name"] or "").strip()
            _, timing_meta = evaluate_call_timing_and_classify(
                conn,
                cust_row["id"],
                actor_name=actor_resched,
                status_label="Same-Day Time Change" if is_same_day_tc else "Reschedule",
                is_non_contactable=False,
                open_event_id=data.get("open_event_id"),
                now_dt=now_dt,
            )
            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
            if is_same_day_tc and existing_pd_row and not is_pd_flag:
                sync_pickup_drop_row(conn, cust_row, {
                    "branch": eff_br,
                    "pickup_req_time": eff_resched,
                    "pickup_commitment_time": format_commitment_window(eff_resched),
                }, allow_external_geo=False)
            log_followup_transition(
                conn,
                cust_row,
                action_type="same_day_time_change" if is_same_day_tc else "reschedule",
                actor_name=actor_resched,
                actor_role="cce",
                updates_applied=updates,
                notes=reason or f"Rescheduled to {eff_resched}",
                details=timing_meta,
            )

            if is_pd_flag:
                updated_cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cust_row["id"],)).fetchone()
                def _opt_num(v):
                    try:
                        return float(v) if str(v or "").strip() != "" else None
                    except Exception:
                        return None

                p_comm = format_commitment_window(pd_pickup_dt or reschedule_date)
                pd_updates = {
                    "branch": pd_branch or str(cust_row["branch"] or "Rathinam Nagar"),
                    "vehicle_condition": pd_condition,
                    "type_of_request": pd_req_type,
                    "pickup_req_time": pd_pickup_dt or reschedule_date,
                    "drop_req_time": pd_drop_dt,
                    "pickup_commitment_time": p_comm,
                    "drop_commitment_time": format_commitment_window(pd_drop_dt) if pd_drop_dt else "",
                    "pickup_location": pd_pickup_loc,
                    "dropping_location": pd_drop_loc,
                    "pickup_charge": _opt_num(pd_pickup_chg),
                    "drop_charge": _opt_num(pd_drop_chg),
                    "total_pd_charge": _opt_num(pd_total_chg),
                    "booking_confirmation_status": "Confirmed",
                }
                if r1:
                    pd_updates["resched_2_pickup_date"] = eff_resched
                    pd_updates["resched_2_pickup_commitment"] = p_comm
                    pd_updates["resched_2_pickup_status"] = "Pending"
                else:
                    pd_updates["resched_1_pickup_date"] = eff_resched
                    pd_updates["resched_1_pickup_commitment"] = p_comm
                    pd_updates["resched_1_pickup_status"] = "Pending"
                sync_pickup_drop_row(conn, updated_cust, pd_updates, allow_external_geo=False)

        return jsonify({"status": "success", "message": "Appointment rescheduled successfully!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/followup/not_contactable", methods=["POST"])
def not_contactable():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    remarks = str(data.get("remarks", "")).strip()
    if not row_index:
        return jsonify({"status": "error", "message": "Row index is required!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404
            ok_own, err_own = check_cce_card_ownership(cust_row)
            if not ok_own:
                return reject_with_misuse_log(err_own, "Cross-CCE Ownership Blocked", status_code=403, conn=conn, cust_row=cust_row)
            ok_mut, err_mut = check_card_mutable(cust_row)
            if not ok_mut:
                return reject_with_misuse_log(err_mut, "Terminal Card Overwrite Blocked", status_code=400, conn=conn, cust_row=cust_row)

            now_dt_nc = datetime.now()
            now_str = now_dt_nc.strftime("%Y-%m-%d %H:%M:%S")
            next_day_9am = (now_dt_nc + timedelta(days=1)).strftime("%Y-%m-%d 09:00 AM")
            actor_nc = str(session.get("user_name") or cust_row["cce_name"] or "").strip()
            blocked_tm, timing_meta = evaluate_call_timing_and_classify(
                conn,
                cust_row["id"],
                actor_name=actor_nc,
                status_label="Not Contactable",
                is_non_contactable=True,
                open_event_id=data.get("open_event_id"),
                now_dt=now_dt_nc,
            )
            if blocked_tm:
                return reject_with_misuse_log(blocked_tm, "Rapid Non-Contactable Blocked", conn=conn, cust_row=cust_row)

            existing_rem = str(cust_row["remarks"] or "").strip()
            final_rem = existing_rem
            if remarks:
                final_rem = f"{existing_rem}, Not Contactable: {remarks}" if existing_rem and existing_rem.lower() != "nan" else f"Not Contactable: {remarks}"

            updates = {"remarks": final_rem, "updated_at": now_str}
            r1 = str(cust_row["resched_1_date"] or "").strip()
            today_iso_nc = datetime.now().strftime("%Y-%m-%d")
            if r1:
                r1_call_iso = normalize_date_iso(cust_row["resched_1_calling_date"])
                r1_due_iso = normalize_date_iso(r1)
                if r1_call_iso and r1_call_iso == today_iso_nc:
                    return reject_with_misuse_log("ஒரே நாளில் 1st Reschedule செய்து உடனே Not Contactable போட முடியாது!", "Same-Day Reschedule Not-Contactable Blocked", conn=conn, cust_row=cust_row)
                if r1_due_iso and today_iso_nc < r1_due_iso:
                    return reject_with_misuse_log(f"Reschedule தேதி ({r1_due_iso}) இன்னும் வரவில்லை!", "Before-Due Reschedule Not-Contactable Blocked", conn=conn, cust_row=cust_row)
            else:
                appt_due_iso = normalize_date_iso(cust_row["appointment_date"])
                if appt_due_iso and today_iso_nc < appt_due_iso:
                    return reject_with_misuse_log(f"Appointment தேதி ({appt_due_iso}) இன்னும் வரவில்லை!", "Before-Due Appointment Not-Contactable Blocked", conn=conn, cust_row=cust_row)
            if not str(cust_row["first_appointment_date"] or "").strip() and str(cust_row["appointment_date"] or "").strip():
                updates["first_appointment_date"] = str(cust_row["appointment_date"]).strip()
            if not r1:
                updates["appointment_status"] = "Not Done"
                updates["appointment_not_done_reason"] = remarks
                updates["resched_1_calling_date"] = now_str
                updates["resched_1_date"] = next_day_9am
                updates["current_status"] = f"1st Reschedule ({next_day_9am}) - Not Contactable"
            else:
                updates["resched_1_status"] = "Not Contactable"
                updates["resched_1_not_done_reason"] = remarks
                updates["resched_2_calling_date"] = now_str
                updates["resched_2_date"] = next_day_9am
                updates["current_status"] = f"2nd Reschedule ({next_day_9am}) - Not Contactable"

            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
            log_followup_transition(
                conn,
                cust_row,
                action_type="appointment_not_contactable",
                actor_name=actor_nc,
                actor_role="cce",
                updates_applied=updates,
                notes=f"Not Contactable: {remarks}".strip(": "),
                details=timing_meta,
            )
        return jsonify({"status": "success", "next_date": next_day_9am, "message": "Not Contactable status saved!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/followup/dropped", methods=["POST"])
def dropped_appointment():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    remarks = str(data.get("remarks", "")).strip()
    is_reentry_close = bool(data.get("is_reentry_close", False))
    if not row_index:
        return jsonify({"status": "error", "message": "Row index is required!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404
            ok_own, err_own = check_cce_card_ownership(cust_row)
            if not ok_own:
                return reject_with_misuse_log(err_own, "Cross-CCE Ownership Blocked", status_code=403, conn=conn, cust_row=cust_row)
            ok_mut, err_mut = check_card_mutable(cust_row)
            if not ok_mut:
                return reject_with_misuse_log(err_mut, "Terminal Card Overwrite Blocked", status_code=400, conn=conn, cust_row=cust_row)

            if not is_reentry_close and str(cust_row["resched_1_date"] or "").strip():
                r1_call_iso_drp = normalize_date_iso(cust_row["resched_1_calling_date"])
                if r1_call_iso_drp and r1_call_iso_drp == datetime.now().strftime("%Y-%m-%d"):
                    return reject_with_misuse_log("ஒரே நாளில் 1st Reschedule செய்து உடனே Dropped செய்ய முடியாது!", "Same-Day Reschedule Drop Blocked", conn=conn, cust_row=cust_row)
            now_dt_drp = datetime.now()
            now_str = now_dt_drp.strftime("%Y-%m-%d %H:%M:%S")
            actor_drp = str(session.get("user_name") or cust_row["cce_name"] or "").strip()
            _, timing_meta = evaluate_call_timing_and_classify(
                conn,
                cust_row["id"],
                actor_name=actor_drp,
                status_label="Dropped / Cancelled",
                is_non_contactable=False,
                open_event_id=data.get("open_event_id"),
                now_dt=now_dt_drp,
            )
            existing_rem = str(cust_row["remarks"] or "").strip()
            final_rem = existing_rem
            if remarks:
                final_rem = f"{existing_rem}, Dropped: {remarks}" if existing_rem and existing_rem.lower() != "nan" else f"Dropped: {remarks}"

            svc_low_drp = str(cust_row["service_type"] or "").lower()
            is_1st_free_drp = ("first" in svc_low_drp or "1st" in svc_low_drp) and ("free" in svc_low_drp or "periodic" in svc_low_drp)
            target_st_drp = (
                "Pending Audit (Dropped: " + (remarks or "Dropped / Cancelled") + ")"
                if is_1st_free_drp
                else "Appointment Dropped / Cancelled"
            )
            updates = {
                "remarks": final_rem,
                "dropped_reason": remarks or "Dropped / Cancelled",
                "current_status": target_st_drp,
                "updated_at": now_str,
            }
            if is_reentry_close:
                updates["reentry_status"] = "Dropped / Cancelled"
            elif str(cust_row["resched_1_date"] or "").strip():
                updates["resched_1_status"] = "Dropped / Cancelled"
                updates["resched_1_not_done_reason"] = remarks
                updates["resched_1_calling_date"] = now_str
            else:
                updates["appointment_status"] = "Dropped / Cancelled"
                updates["appointment_not_done_reason"] = remarks
                updates["appointment_calling_date"] = now_str

            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
            log_followup_transition(
                conn,
                cust_row,
                action_type="appointment_dropped",
                actor_name=actor_drp,
                actor_role="cce",
                updates_applied=updates,
                notes=remarks or "Dropped / Cancelled",
                details=timing_meta,
            )
        return jsonify({"status": "success", "message": "Status updated successfully!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==============================================================================
# COMPREHENSIVE BUSINESS & CCE ACTIVITY PERFORMANCE REPORT
# ==============================================================================


def _in_date_range(raw_dt_str, from_d, to_d):
    iso = normalize_date_iso(raw_dt_str)
    if not iso:
        return False
    if from_d and iso < from_d:
        return False
    if to_d and iso > to_d:
        return False
    return True


def _build_cce_business_report(conn, params):
    """Build executive Business & CCE Performance report with transitions, arrivals & assigned-date stats."""
    today_iso = datetime.now().strftime("%Y-%m-%d")
    date_mode = str(params.get("date_mode", "range")).strip().lower()
    from_date = normalize_date_iso(params.get("from_date", ""))
    to_date = normalize_date_iso(params.get("to_date", ""))
    assigned_date = normalize_date_iso(params.get("assigned_date", ""))
    cce_filter = str(params.get("cce_name") or params.get("cce") or "").strip()
    branch_filter = str(params.get("branch", "")).strip()
    svc_cat_filter = str(params.get("service_category", "")).strip()
    role_filter = str(params.get("role", "")).strip().lower()
    user_name = str(params.get("user_name", "")).strip()

    if role_filter == "cce" and user_name:
        cce_filter = user_name

    if date_mode == "today":
        from_date = today_iso
        to_date = today_iso
    elif date_mode == "all":
        from_date = ""
        to_date = ""
    elif not from_date and not to_date and not assigned_date:
        from_date = today_iso
        to_date = today_iso

    cce_meta = {}
    for cr in conn.execute("SELECT name, followup_type, branch FROM cces ORDER BY id ASC").fetchall():
        nm = str(cr["name"] or "").strip()
        if nm:
            cce_meta[nm.lower()] = {
                "cce_name": nm,
                "followup_type": str(cr["followup_type"] or "Paid Service").strip(),
                "branch": str(cr["branch"] or "").strip(),
            }

    cust_rows = conn.execute("SELECT * FROM customers ORDER BY id ASC").fetchall()
    sv_latest_map_rpt = build_sv_latest_date_map(conn)
    today_dt_rpt = datetime.now().date()
    cust_by_id = {}
    filtered_custs = []
    for cr in cust_rows:
        d = dict(cr)
        cust_by_id[d["id"]] = d
        is_h90, _, _ = is_customer_within_90d_hold(d, sv_latest_map=sv_latest_map_rpt, today_date=today_dt_rpt)
        if is_h90:
            continue
        c_cce = str(d.get("cce_name") or "").strip()
        c_br = str(d.get("branch") or "").strip()
        c_cat = get_service_category(d.get("service_type"))
        c_assigned = normalize_date_iso(d.get("uploaded_at") or d.get("created_at") or "")

        if cce_filter and c_cce.lower() != cce_filter.lower():
            continue
        if branch_filter and branch_filter.lower() != "all" and c_br.lower() != branch_filter.lower():
            continue
        if svc_cat_filter and svc_cat_filter.lower() != "all" and c_cat.lower() != svc_cat_filter.lower():
            continue
        if assigned_date and c_assigned != assigned_date:
            continue

        d["_stage"] = derive_customer_stage(d)
        d["_assigned_date"] = c_assigned
        d["_service_category"] = c_cat
        filtered_custs.append(d)

    filtered_id_set = {d["id"] for d in filtered_custs}

    _fal_conds = []
    _fal_params = []
    if from_date and to_date:
        _fal_conds.append("((TRIM(COALESCE(event_date, '')) != '' AND event_date >= ? AND event_date <= ?) OR TRIM(COALESCE(event_date, '')) = '')")
        _fal_params.extend([from_date, to_date])
    elif from_date:
        _fal_conds.append("((TRIM(COALESCE(event_date, '')) != '' AND event_date >= ?) OR TRIM(COALESCE(event_date, '')) = '')")
        _fal_params.append(from_date)
    elif to_date:
        _fal_conds.append("((TRIM(COALESCE(event_date, '')) != '' AND event_date <= ?) OR TRIM(COALESCE(event_date, '')) = '')")
        _fal_params.append(to_date)
    if _fal_conds:
        log_rows = conn.execute(
            "SELECT * FROM followup_activity_logs WHERE " + " AND ".join(_fal_conds) + " ORDER BY id DESC",
            _fal_params,
        ).fetchall()
    else:
        log_rows = conn.execute("SELECT * FROM followup_activity_logs ORDER BY id DESC").fetchall()
    matched_logs = []
    logged_cust_dates = set()
    for lr in log_rows:
        cid = lr["customer_id"]
        if cid is not None and cid not in filtered_id_set:
            continue
        ev_d = str(lr["event_date"] or "").strip() or normalize_date_iso(lr["event_timestamp"])
        if from_date and (not ev_d or ev_d < from_date):
            continue
        if to_date and (not ev_d or ev_d > to_date):
            continue
        ld = dict(lr)
        ld["_event_date"] = ev_d
        matched_logs.append(ld)
        if cid:
            logged_cust_dates.add((cid, ev_d))

    synthetic_events = []
    for d in filtered_custs:
        cid = d["id"]
        stage_now = d["_stage"]
        c_cce = str(d.get("cce_name") or "").strip() or "Unassigned"
        assigned_d = d["_assigned_date"]
        f1_iso = normalize_date_iso(d.get("f1_date"))
        f2_iso = normalize_date_iso(d.get("f2_actual"))
        f3_iso = normalize_date_iso(d.get("f3_actual"))
        act_svc_iso = normalize_date_iso(d.get("actual_service_date"))
        has_appt = bool(
            str(d.get("appointment_date") or "").strip()
            or str(d.get("appointment_through") or "").strip()
            or str(d.get("reentry_due_date") or "").strip()
            or str(d.get("resched_1_date") or "").strip()
        )

        if f1_iso and _in_date_range(f1_iso, from_date, to_date) and (cid, f1_iso) not in logged_cust_dates:
            synthetic_events.append({
                "customer_id": cid,
                "cce_name": c_cce,
                "from_stage": "Follow-up Not Started",
                "to_stage": stage_now if not (f2_iso or f3_iso) else "In Follow-up",
                "followup_status": str(d.get("f1_status") or "").strip(),
                "contacted_status": str(d.get("contacted_status") or "").strip(),
                "appointment_date": str(d.get("appointment_date") or "").strip(),
                "event_timestamp": str(d.get("f1_date") or f1_iso),
                "_event_date": f1_iso,
                "assigned_date": assigned_d,
                "action_type": "followup_round_1",
                "remarks": str(d.get("remarks") or "").strip(),
            })

        if "service done" in str(d.get("current_status") or "").lower() and act_svc_iso and _in_date_range(act_svc_iso, from_date, to_date) and (cid, act_svc_iso) not in logged_cust_dates:
            synthetic_events.append({
                "customer_id": cid,
                "cce_name": c_cce,
                "from_stage": "Appointment Fixed" if has_appt else "Follow-up Not Started",
                "to_stage": stage_now,
                "followup_status": str(d.get("f1_status") or "").strip(),
                "contacted_status": str(d.get("contacted_status") or "").strip(),
                "appointment_date": str(d.get("appointment_date") or "").strip(),
                "event_timestamp": str(d.get("actual_service_date") or act_svc_iso),
                "_event_date": act_svc_iso,
                "assigned_date": assigned_d,
                "action_type": "service_done_sync",
                "remarks": "Service Done",
            })

    all_events = matched_logs + synthetic_events

    def _new_cce_row(name):
        meta = cce_meta.get(name.lower(), {})
        return {
            "cce_name": meta.get("cce_name") or name or "Unassigned",
            "followup_type": meta.get("followup_type") or "-",
            "branch": meta.get("branch") or "-",
            "assigned_total": 0,
            "assigned_in_period": 0,
            "not_started": 0,
            "fresh_followups": 0,
            "followup_touches": 0,
            "callbacks_scheduled": 0,
            "appointments_created": 0,
            "pd_created": 0,
            "arrived_for_service": 0,
            "sd_without_appt": 0,
            "sd_without_fu": 0,
            "not_contactable": 0,
            "dissatisfied": 0,
            "dropped_blacklisted": 0,
        }

    cce_stats = {}
    for _, meta in cce_meta.items():
        if cce_filter and meta["cce_name"].lower() != cce_filter.lower():
            continue
        cce_stats[meta["cce_name"].lower()] = _new_cce_row(meta["cce_name"])

    assigned_summary_map = {}
    arrived_vehicles = []

    assigned_on_date_count = 0
    not_started_count = 0
    arrived_overall_appts = 0
    total_appts_overall = 0
    sd_without_appt_overall = 0
    sd_without_fu_overall = 0
    dropped_overall = 0

    for d in filtered_custs:
        c_cce = str(d.get("cce_name") or "").strip() or "Unassigned"
        ck = c_cce.lower()
        if ck not in cce_stats:
            cce_stats[ck] = _new_cce_row(c_cce)
        row_s = cce_stats[ck]
        row_s["assigned_total"] += 1

        ass_d = d["_assigned_date"] or "Unknown"
        if ass_d not in assigned_summary_map:
            assigned_summary_map[ass_d] = {
                "assigned_date": ass_d,
                "assigned_count": 0,
                "not_started": 0,
                "fresh_followups": 0,
                "appointments_created": 0,
                "arrived_for_service": 0,
                "not_contactable": 0,
            }
        as_row = assigned_summary_map[ass_d]
        as_row["assigned_count"] += 1

        in_ass_period = (
            (assigned_date and d["_assigned_date"] == assigned_date)
            or (not assigned_date and from_date and _in_date_range(d["_assigned_date"], from_date, to_date))
            or (not assigned_date and not from_date)
        )
        if in_ass_period:
            row_s["assigned_in_period"] += 1
            assigned_on_date_count += 1

        st = d["_stage"]
        if st == "Follow-up Not Started":
            row_s["not_started"] += 1
            not_started_count += 1
            as_row["not_started"] += 1
        if str(d.get("f1_date") or "").strip():
            as_row["fresh_followups"] += 1
        has_appt = bool(
            str(d.get("appointment_date") or "").strip()
            or str(d.get("appointment_through") or "").strip()
            or str(d.get("reentry_due_date") or "").strip()
            or str(d.get("resched_1_date") or "").strip()
        )
        if has_appt:
            total_appts_overall += 1
            as_row["appointments_created"] += 1
        if st == "Service Done" and has_appt:
            arrived_overall_appts += 1
            as_row["arrived_for_service"] += 1
        elif st == "Service Done Without Appointment":
            sd_without_appt_overall += 1
            row_s["sd_without_appt"] += 1
        elif st == "Service Done Without Follow-up":
            sd_without_fu_overall += 1
            row_s["sd_without_fu"] += 1
        elif st == "Dropped":
            dropped_overall += 1
        if is_not_contactable_token(d.get("f1_status")) or is_not_contactable_token(d.get("f2_status")) or is_not_contactable_token(d.get("current_status")):
            as_row["not_contactable"] += 1

    transition_matrix = {}
    daily_map = {}
    summary_period = {
        "fresh_followup_count": 0,
        "total_followup_touches": 0,
        "appointments_created_count": 0,
        "pd_created_count": 0,
        "arrived_for_service_count": 0,
        "service_done_without_appt_count": 0,
        "not_contactable_count": 0,
        "callback_count": 0,
        "dissatisfied_count": 0,
        "dropped_count": 0,
        "blacklisted_count": 0,
    }

    recent_transitions = []
    for ev in all_events:
        cid = ev.get("customer_id")
        cust = cust_by_id.get(cid, {})
        c_cce = str(ev.get("cce_name") or cust.get("cce_name") or "").strip() or "Unassigned"
        ck = c_cce.lower()
        if ck not in cce_stats:
            cce_stats[ck] = _new_cce_row(c_cce)
        row_s = cce_stats[ck]

        from_s = str(ev.get("from_stage") or "").strip() or "Unknown"
        to_s = str(ev.get("to_stage") or "").strip() or "Unknown"
        f_stat = str(ev.get("followup_status") or "").strip()
        act_t = str(ev.get("action_type") or "").strip().lower()
        ev_d = str(ev.get("_event_date") or "").strip() or today_iso

        tr_key = (from_s, to_s)
        transition_matrix[tr_key] = transition_matrix.get(tr_key, 0) + 1

        if ev_d not in daily_map:
            daily_map[ev_d] = {
                "date": ev_d,
                "fresh_followups": 0,
                "total_touches": 0,
                "appointments_created": 0,
                "arrived_for_service": 0,
                "not_contactable": 0,
                "callbacks": 0,
                "dropped": 0,
            }
        dm = daily_map[ev_d]
        dm["total_touches"] += 1
        row_s["followup_touches"] += 1
        summary_period["total_followup_touches"] += 1

        is_fresh = (from_s == "Follow-up Not Started" and act_t != "service_done_sync") or act_t == "followup_round_1"
        if is_fresh:
            row_s["fresh_followups"] += 1
            summary_period["fresh_followup_count"] += 1
            dm["fresh_followups"] += 1

        if to_s in {"Appointment Fixed", "Pickup & Drop", "Re-entry Appointment"} and from_s not in {"Appointment Fixed", "Pickup & Drop", "Re-entry Appointment"}:
            row_s["appointments_created"] += 1
            summary_period["appointments_created_count"] += 1
            dm["appointments_created"] += 1
            if to_s == "Pickup & Drop":
                row_s["pd_created"] += 1
                summary_period["pd_created_count"] += 1
        elif to_s == "Call Back":
            row_s["callbacks_scheduled"] += 1
            summary_period["callback_count"] += 1
            dm["callbacks"] += 1
        elif to_s == "Service Done":
            row_s["arrived_for_service"] += 1
            summary_period["arrived_for_service_count"] += 1
            dm["arrived_for_service"] += 1
            arrived_vehicles.append({
                "customer_id": cid,
                "customer_name": cust.get("customer_name") or "",
                "reg_no": cust.get("reg_no") or "",
                "frame_no": cust.get("frame_no") or "",
                "model": cust.get("model") or "",
                "service_type": cust.get("service_type") or "",
                "cce_name": c_cce,
                "branch": cust.get("branch") or "",
                "appointment_date": cust.get("appointment_date") or "",
                "actual_service_date": cust.get("actual_service_date") or ev_d,
                "from_stage": from_s,
            })
        elif to_s == "Service Done Without Appointment":
            summary_period["service_done_without_appt_count"] += 1
        elif to_s == "Service Done Without Follow-up":
            summary_period["service_done_without_fu_count"] = summary_period.get("service_done_without_fu_count", 0) + 1
        elif to_s == "Dissatisfied":
            row_s["dissatisfied"] += 1
            summary_period["dissatisfied_count"] += 1
        elif to_s == "Dropped":
            row_s["dropped_blacklisted"] += 1
            summary_period["dropped_count"] += 1
            dm["dropped"] += 1
        elif to_s == "Blacklisted":
            row_s["dropped_blacklisted"] += 1
            summary_period["blacklisted_count"] += 1

        if is_not_contactable_token(f_stat) or "not contactable" in act_t or "not contactable" in str(ev.get("remarks") or "").lower():
            row_s["not_contactable"] += 1
            summary_period["not_contactable_count"] += 1
            dm["not_contactable"] += 1

        if len(recent_transitions) < 250:
            recent_transitions.append({
                "customer_id": cid,
                "customer_name": cust.get("customer_name") or "",
                "reg_no": cust.get("reg_no") or cust.get("frame_no") or "",
                "service_type": cust.get("service_type") or "",
                "cce_name": c_cce,
                "from_stage": from_s,
                "to_stage": to_s,
                "followup_status": f_stat,
                "contacted_status": ev.get("contacted_status") or "",
                "appointment_date": ev.get("appointment_date") or "",
                "actual_service_date": cust.get("actual_service_date") or "",
                "event_timestamp": ev.get("event_timestamp") or ev_d,
                "assigned_date": ev.get("assigned_date") or cust.get("_assigned_date") or "",
                "remarks": ev.get("remarks") or "",
            })

    if not arrived_vehicles:
        for d in filtered_custs:
            if d["_stage"] == "Service Done":
                act_iso = normalize_date_iso(d.get("actual_service_date"))
                if (not from_date and not to_date) or (act_iso and _in_date_range(act_iso, from_date, to_date)):
                    arrived_vehicles.append({
                        "customer_id": d["id"],
                        "customer_name": d.get("customer_name") or "",
                        "reg_no": d.get("reg_no") or "",
                        "frame_no": d.get("frame_no") or "",
                        "model": d.get("model") or "",
                        "service_type": d.get("service_type") or "",
                        "cce_name": d.get("cce_name") or "",
                        "branch": d.get("branch") or "",
                        "appointment_date": d.get("appointment_date") or "",
                        "actual_service_date": d.get("actual_service_date") or "",
                        "from_stage": "Appointment Fixed",
                    })

    cce_breakdown = sorted(
        cce_stats.values(),
        key=lambda x: (-x["fresh_followups"], -x["appointments_created"], -x["assigned_total"], x["cce_name"].lower()),
    )
    for row in cce_breakdown:
        appts = row["appointments_created"]
        arr = row["arrived_for_service"]
        row["arrival_conversion_pct"] = round((arr / appts) * 100.0, 1) if appts > 0 else 0.0

    stage_transitions = [
        {"from_stage": k[0], "to_stage": k[1], "count": v}
        for k, v in sorted(transition_matrix.items(), key=lambda item: (-item[1], item[0][0], item[0][1]))
    ]
    assigned_date_summary = sorted(
        assigned_summary_map.values(),
        key=lambda x: x["assigned_date"],
        reverse=True,
    )[:30]
    daily_activity = sorted(daily_map.values(), key=lambda x: x["date"], reverse=True)

    appts_created = summary_period["appointments_created_count"]
    arrived_cnt = summary_period["arrived_for_service_count"]
    arrival_pct = round((arrived_cnt / appts_created) * 100.0, 1) if appts_created > 0 else (
        round((arrived_overall_appts / total_appts_overall) * 100.0, 1) if total_appts_overall > 0 else 0.0
    )

    # P&D Schedule Time vs Actual Done Time & Delay Reasons
    pd_rows = conn.execute("SELECT * FROM pickup_drop ORDER BY id DESC").fetchall()
    pd_timeliness_rows = []
    delay_reason_counts = {}
    pickups_done = 0
    pickups_on_time = 0
    pickups_delayed = 0
    drops_done = 0
    drops_on_time = 0
    drops_delayed = 0
    pickup_delay_sum = 0
    now_dt = datetime.now()

    for pr in pd_rows:
        pr_cid = pr["customer_id"]
        if (cce_filter or svc_cat_filter) and pr_cid and pr_cid not in filtered_id_set:
            continue
        pr_br = str(pr["branch"] or "").strip()
        if branch_filter and branch_filter.lower() != "all" and pr_br.lower() != branch_filter.lower():
            continue

        p_req = str(pr["pickup_req_time"] or "").strip()
        p_act = str(pr["actual_pickup_time"] or pr["pickup_verified_time"] or "").strip()
        d_req = str(pr["drop_req_time"] or "").strip()
        d_act = str(pr["actual_drop_time"] or "").strip()

        ev_date_pd = (
            normalize_date_iso(p_act)
            or normalize_date_iso(p_req)
            or normalize_date_iso(d_act)
            or normalize_date_iso(d_req)
            or normalize_date_iso(pr["created_at"])
        )
        if from_date and (not ev_date_pd or ev_date_pd < from_date):
            continue
        if to_date and (not ev_date_pd or ev_date_pd > to_date):
            continue

        p_req_dt = parse_dt_flexible(p_req)
        p_act_dt = parse_dt_flexible(p_act)
        d_req_dt = parse_dt_flexible(d_req)
        d_act_dt = parse_dt_flexible(d_act)

        p_delay_mins = None
        if p_req_dt and p_act_dt:
            diff_m = int(round((p_act_dt - p_req_dt).total_seconds() / 60.0))
            p_delay_mins = max(0, diff_m)
            pickups_done += 1
            if diff_m <= 15:
                pickups_on_time += 1
                p_timely = "On Time"
            else:
                pickups_delayed += 1
                pickup_delay_sum += p_delay_mins
                p_timely = f"Delayed (+{p_delay_mins}m)"
        elif p_act_dt:
            pickups_done += 1
            pickups_on_time += 1
            p_timely = "Done"
        elif "done" in str(pr["pickup_status"] or "").lower():
            pickups_done += 1
            pickups_on_time += 1
            p_timely = "Done"
        elif p_req_dt and p_req_dt < now_dt and "pending" in str(pr["pickup_status"] or "pending").lower():
            over_m = int(round((now_dt - p_req_dt).total_seconds() / 60.0))
            p_delay_mins = max(0, over_m)
            p_timely = f"Overdue ({over_m}m)"
        else:
            p_timely = "Scheduled"

        d_delay_mins = None
        if d_req_dt and d_act_dt:
            diff_dm = int(round((d_act_dt - d_req_dt).total_seconds() / 60.0))
            d_delay_mins = max(0, diff_dm)
            drops_done += 1
            if diff_dm <= 15:
                drops_on_time += 1
            else:
                drops_delayed += 1
        elif d_act_dt or "done" in str(pr["drop_status"] or "").lower():
            drops_done += 1
            drops_on_time += 1

        d_reason = str(pr["delay_reason"] or "").strip()
        if d_reason:
            delay_reason_counts[d_reason] = delay_reason_counts.get(d_reason, 0) + 1

        pd_timeliness_rows.append({
            "pd_id": pr["id"],
            "customer_id": pr_cid,
            "customer_name": str(pr["customer_name"] or ""),
            "reg_no": str(pr["reg_no"] or pr["frame_no"] or ""),
            "branch": pr_br,
            "type_of_request": str(pr["type_of_request"] or ""),
            "allocated_technician": str(pr["allocated_technician"] or ""),
            "allocated_advisor": str(pr["allocated_advisor"] or ""),
            "pickup_req_time": p_req,
            "actual_pickup_time": p_act,
            "pickup_status": str(pr["pickup_status"] or "Pending"),
            "pickup_delay_mins": p_delay_mins,
            "timeliness_status": p_timely,
            "drop_req_time": d_req,
            "actual_drop_time": d_act,
            "drop_status": str(pr["drop_status"] or "Pending"),
            "drop_delay_mins": d_delay_mins,
            "delay_reason": d_reason,
            "pickup_km": round_km_half_up(pr["pickup_km"] or 0),
        })

    pd_timeliness_summary = {
        "total_pd": len(pd_timeliness_rows),
        "pickups_done": pickups_done,
        "pickups_on_time": pickups_on_time,
        "pickups_delayed": pickups_delayed,
        "drops_done": drops_done,
        "drops_on_time": drops_on_time,
        "drops_delayed": drops_delayed,
        "avg_pickup_delay_mins": round(pickup_delay_sum / pickups_delayed, 1) if pickups_delayed > 0 else 0.0,
        "delay_reason_counts": delay_reason_counts,
    }

    return {
        "status": "success",
        "today_date": today_iso,
        "filters": {
            "date_mode": date_mode,
            "from_date": from_date,
            "to_date": to_date,
            "assigned_date": assigned_date,
            "cce_name": cce_filter,
            "branch": branch_filter,
            "service_category": svc_cat_filter,
        },
        "summary": {
            "total_customers": len(filtered_custs),
            "assigned_on_date_count": assigned_on_date_count,
            "not_started_count": not_started_count,
            "total_appointments_overall": total_appts_overall,
            "arrived_overall_from_appts": arrived_overall_appts,
            "sd_without_appt_overall": sd_without_appt_overall,
            "sd_without_fu_overall": sd_without_fu_overall,
            "dropped_overall": dropped_overall,
            "arrival_conversion_pct": arrival_pct,
            "service_done_without_fu_count": summary_period.get("service_done_without_fu_count", 0),
            **summary_period,
        },
        "cce_breakdown": cce_breakdown,
        "stage_transitions": stage_transitions,
        "recent_transitions": recent_transitions,
        "assigned_date_summary": assigned_date_summary,
        "daily_activity": daily_activity,
        "arrived_vehicles": arrived_vehicles[:200],
        "pd_timeliness_summary": pd_timeliness_summary,
        "pd_timeliness_rows": pd_timeliness_rows[:200],
    }


@followup_bp.route("/api/reports/cce_business", methods=["GET"])
def api_reports_cce_business():
    init_db()
    try:
        with db_session() as conn:
            report = _build_cce_business_report(conn, request.args)
        return jsonify(report)
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/reports/cce_business/export", methods=["GET"])
def api_reports_cce_business_export():
    init_db()
    report_type = str(request.args.get("report_type", "cce")).strip().lower()
    try:
        with db_session() as conn:
            report = _build_cce_business_report(conn, request.args)

        buf = io.StringIO()
        writer = csv.writer(buf)

        if report_type == "transitions":
            writer.writerow([
                "Customer ID", "Customer Name", "Vehicle No", "Service Type", "CCE Name",
                "From Stage", "To Stage", "Follow-up Status", "Contacted Status",
                "Appointment Date", "Actual Service Date", "Event Time", "Assigned Date", "Remarks",
            ])
            for r in report["recent_transitions"]:
                writer.writerow([
                    r["customer_id"], r["customer_name"], r["reg_no"], r["service_type"], r["cce_name"],
                    r["from_stage"], r["to_stage"], r["followup_status"], r["contacted_status"],
                    r["appointment_date"], r["actual_service_date"], r["event_timestamp"], r["assigned_date"], r["remarks"],
                ])
        elif report_type == "assigned":
            writer.writerow([
                "Assigned Date", "Total Assigned", "Not Started", "Fresh Follow-ups Done",
                "Appointments Created", "Arrived for Service", "Not Contactable",
            ])
            for r in report["assigned_date_summary"]:
                writer.writerow([
                    r["assigned_date"], r["assigned_count"], r["not_started"], r["fresh_followups"],
                    r["appointments_created"], r["arrived_for_service"], r["not_contactable"],
                ])
        elif report_type == "pd_timeliness":
            writer.writerow([
                "Customer ID", "Customer Name", "Vehicle No", "Branch", "Request Type",
                "Technician", "Advisor", "Pickup Req Time", "Actual Pickup Time",
                "Pickup Delay (Mins)", "Pickup Status", "Drop Req Time", "Actual Drop Time",
                "Drop Status", "Timeliness Status", "Delay Reason", "Pickup KM",
            ])
            for r in report.get("pd_timeliness_rows", []):
                writer.writerow([
                    r["customer_id"], r["customer_name"], r["reg_no"], r["branch"], r["type_of_request"],
                    r["allocated_technician"], r["allocated_advisor"], r["pickup_req_time"], r["actual_pickup_time"],
                    "" if r["pickup_delay_mins"] is None else r["pickup_delay_mins"], r["pickup_status"],
                    r["drop_req_time"], r["actual_drop_time"], r["drop_status"],
                    r["timeliness_status"], r["delay_reason"], r["pickup_km"],
                ])
        elif report_type == "arrivals":
            writer.writerow([
                "Customer ID", "Customer Name", "Reg No", "Frame No", "Model", "Service Type",
                "CCE Name", "Branch", "Appointment Date", "Actual Service Date", "Previous Stage",
            ])
            for r in report["arrived_vehicles"]:
                writer.writerow([
                    r["customer_id"], r["customer_name"], r["reg_no"], r["frame_no"], r["model"], r["service_type"],
                    r["cce_name"], r["branch"], r["appointment_date"], r["actual_service_date"], r["from_stage"],
                ])
        else:
            writer.writerow([
                "CCE Name", "Followup Type", "Branch", "Total Assigned", "Assigned In Period",
                "Not Started", "Fresh Follow-ups", "Total Touches", "Call Backs",
                "Appointments Created", "Pickup & Drop", "Arrived For Service",
                "Not Contactable", "Dissatisfied", "Dropped/Blacklisted", "Arrival %",
            ])
            for r in report["cce_breakdown"]:
                writer.writerow([
                    r["cce_name"], r["followup_type"], r["branch"], r["assigned_total"], r["assigned_in_period"],
                    r["not_started"], r["fresh_followups"], r["followup_touches"], r["callbacks_scheduled"],
                    r["appointments_created"], r["pd_created"], r["arrived_for_service"],
                    r["not_contactable"], r["dissatisfied"], r["dropped_blacklisted"], r["arrival_conversion_pct"],
                ])

        csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
        fname = f"tvs_{report_type}_report_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
        return Response(
            csv_bytes,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={fname}"},
        )
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==============================================================================
# INBOUND / WALK-IN / TELECALLING ENQUIRY & SMART EXISTING RECORD CHECK
# ==============================================================================


def _search_existing_records(conn, reg_no="", mobile="", frame_no="", q=""):
    """Search customers (all stages & CCEs) and service_vehicles for matching reg, frame, or mobile."""
    reg_q = clean_vehicle_id(reg_no or "").lower()
    frm_q = clean_vehicle_id(frame_no or "").lower()
    mob_q = clean_mobile_str(mobile or "")
    raw_q = str(q or "").strip()
    raw_q_veh = clean_vehicle_id(raw_q).lower()
    raw_q_mob = clean_mobile_str(raw_q)

    def _matches_row(r_val, f_val, m_vals):
        rv = clean_vehicle_id(r_val).lower()
        fv = clean_vehicle_id(f_val).lower()
        mobs = [clean_mobile_str(m) for m in m_vals if clean_mobile_str(m)]

        if reg_q and rv and (rv == reg_q or (len(reg_q) >= 4 and reg_q in rv)):
            return True
        if reg_q and fv and (fv == reg_q or (len(reg_q) >= 5 and reg_q in fv)):
            return True
        if frm_q and fv and (fv == frm_q or (len(frm_q) >= 5 and frm_q in fv)):
            return True
        if mob_q:
            for m in mobs:
                if m == mob_q or (len(mob_q) >= 7 and (m.endswith(mob_q) or mob_q in m)):
                    return True
        if raw_q_veh:
            if rv and (rv == raw_q_veh or (len(raw_q_veh) >= 4 and raw_q_veh in rv)):
                return True
            if fv and (fv == raw_q_veh or (len(raw_q_veh) >= 5 and raw_q_veh in fv)):
                return True
        if raw_q_mob:
            for m in mobs:
                if m == raw_q_mob or (len(raw_q_mob) >= 7 and (m.endswith(raw_q_mob) or raw_q_mob in m)):
                    return True
        return False

    cce_mob_map = get_cce_mobile_mapping(conn)
    cust_matches = []
    _srch_conds = []
    _srch_params = []
    for _tok in (reg_q, frm_q, raw_q_veh):
        if _tok and len(_tok) >= 4:
            _pat = f"%{_tok}%"
            _srch_conds.append("(LOWER(REPLACE(COALESCE(reg_no, ''), ' ', '')) LIKE ? OR LOWER(REPLACE(COALESCE(frame_no, ''), ' ', '')) LIKE ?)")
            _srch_params.extend([_pat, _pat])
    for _mtok in (mob_q, raw_q_mob):
        if _mtok and len(_mtok) >= 7:
            _mpat = f"%{_mtok[-7:]}%"
            _srch_conds.append("(COALESCE(mobile_1, '') LIKE ? OR COALESCE(mobile_2, '') LIKE ? OR COALESCE(mobile_3, '') LIKE ? OR COALESCE(mobile_4, '') LIKE ?)")
            _srch_params.extend([_mpat, _mpat, _mpat, _mpat])
    if _srch_conds:
        _srch_rows = conn.execute(
            "SELECT * FROM customers WHERE (" + " OR ".join(_srch_conds) + ") ORDER BY id DESC LIMIT 250",
            _srch_params,
        ).fetchall()
    else:
        _srch_rows = conn.execute("SELECT * FROM customers ORDER BY id DESC").fetchall()
    for r in _srch_rows:
        if not _matches_row(r["reg_no"], r["frame_no"], [r["mobile_1"], r["mobile_2"], r["mobile_3"], r["mobile_4"]]):
            continue
        stage = derive_customer_stage(r)
        cce_nm = str(r["cce_name"] or "").strip() or "Unassigned"
        cce_mob = str(r["cce_mobile"] or "").strip() or cce_mob_map.get(cce_nm.lower(), "")
        pd_row = get_existing_pickup_row(conn, r)
        if stage == "Call Back":
            rec_url = f"/callback/{r['id']}"
        elif stage == "Dissatisfied":
            rec_url = f"/complaint/{r['id']}"
        elif stage == "Pickup & Drop":
            rec_url = f"/pickup_drop/{r['id']}"
        else:
            rec_url = f"/calling/{r['id']}"

        cust_matches.append({
            "id": r["id"],
            "row_index": r["id"],
            "link_sig": customer_link_sig(r["id"]),
            "customer_name": str(r["customer_name"] or "").strip() or "N/A",
            "reg_no": str(r["reg_no"] or "").strip(),
            "frame_no": str(r["frame_no"] or "").strip(),
            "model": str(r["model"] or "").strip(),
            "mobile_1": str(r["mobile_1"] or "").strip(),
            "mobile_2": str(r["mobile_2"] or "").strip(),
            "service_type": str(r["service_type"] or "").strip() or "Paid Service",
            "source": str(r["source"] or "").strip(),
            "cce_name": cce_nm,
            "cce_mobile": cce_mob,
            "branch": str(r["branch"] or "").strip(),
            "stage": stage,
            "current_status": str(r["current_status"] or "").strip(),
            "f1_status": str(r["f1_status"] or "").strip(),
            "contacted_status": str(r["contacted_status"] or "").strip(),
            "appointment_date": str(r["appointment_date"] or "").strip(),
            "last_service_date": str(r["last_service_date"] or "").strip(),
            "last_service_type": str(r["last_service_type"] or "").strip(),
            "uploaded_at": str(r["uploaded_at"] or "").strip(),
            "remarks": str(r["remarks"] or "").strip(),
            "has_pickup_drop": bool(pd_row),
            "has_followup_started": bool(has_followup_started(r)),
            "recommended_url": rec_url,
        })
        if len(cust_matches) >= 15:
            break

    sv_matches = []
    _sv_conds, _sv_params = [], []
    for _tok in (reg_q, frm_q, raw_q_veh):
        _t_up = str(_tok or "").strip().upper()
        if _t_up and len(_t_up) >= 4:
            _sv_conds.append("UPPER(REPLACE(COALESCE(reg_no, ''), ' ', '')) LIKE ?")
            _sv_params.append(f"%{_t_up}%")
            _sv_conds.append("UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) LIKE ?")
            _sv_params.append(f"%{_t_up}%")
    for _mt in (mob_q, raw_q_mob):
        _m_s = str(_mt or "").strip()
        if _m_s and len(_m_s) >= 7:
            _sv_conds.append("COALESCE(mobile, '') LIKE ? OR COALESCE(mobile_1, '') LIKE ? OR COALESCE(mobile_2, '') LIKE ?")
            _sv_params.extend([f"%{_m_s}%", f"%{_m_s}%", f"%{_m_s}%"])
    if _sv_conds:
        _sv_sql = (
            "SELECT id, customer_name, reg_no, frame_no, model, mobile, mobile_1, mobile_2, "
            "branch, job_card_date, service_type, km, source FROM service_vehicles WHERE ("
            + " OR ".join(_sv_conds)
            + ") ORDER BY job_card_date DESC, id DESC LIMIT 50"
        )
        _sv_cand = conn.execute(_sv_sql, _sv_params).fetchall()
    else:
        _sv_cand = []
    for sv in _sv_cand:
        if not _matches_row(sv["reg_no"], sv["frame_no"], [sv["mobile"], sv["mobile_1"], sv["mobile_2"]]):
            continue
        sv_matches.append({
            "id": sv["id"],
            "customer_name": str(sv["customer_name"] or "").strip() or "N/A",
            "reg_no": str(sv["reg_no"] or "").strip(),
            "frame_no": str(sv["frame_no"] or "").strip(),
            "model": str(sv["model"] or "").strip(),
            "mobile_1": str(sv["mobile_1"] or sv["mobile"] or "").strip(),
            "mobile_2": str(sv["mobile_2"] or "").strip(),
            "branch": str(sv["branch"] or "").strip(),
            "job_card_date": str(sv["job_card_date"] or "").strip(),
            "service_type": str(sv["service_type"] or "").strip(),
            "km": str(sv["km"] or "").strip(),
            "source": str(sv["source"] or "").strip(),
        })
        if len(sv_matches) >= 10:
            break

    return cust_matches, sv_matches


@followup_bp.route("/api/enquiry/lookup", methods=["GET"])
def api_enquiry_lookup():
    reg_no = str(request.args.get("reg_no", "")).strip()
    mobile = str(request.args.get("mobile", "")).strip()
    frame_no = str(request.args.get("frame_no", "")).strip()
    q = str(request.args.get("q", "")).strip()

    if not any([reg_no, mobile, frame_no, q]):
        return jsonify({
            "status": "error",
            "message": "Enter Vehicle Registration No, Mobile No, or Frame No to search!",
        }), 400

    init_db()
    try:
        with db_session() as conn:
            cust_matches, sv_matches = _search_existing_records(conn, reg_no=reg_no, mobile=mobile, frame_no=frame_no, q=q)

        prefill = {
            "reg_no": clean_vehicle_id(reg_no) or (clean_vehicle_id(q) if not clean_mobile_str(q) else ""),
            "mobile_1": clean_mobile_str(mobile) or (clean_mobile_str(q) if clean_mobile_str(q) else ""),
            "frame_no": clean_vehicle_id(frame_no),
            "customer_name": "",
            "model": "",
            "last_service_date": "",
            "branch": "",
        }
        if sv_matches and not cust_matches:
            top_sv = sv_matches[0]
            prefill.update({
                "reg_no": top_sv["reg_no"] or prefill["reg_no"],
                "frame_no": top_sv["frame_no"] or prefill["frame_no"],
                "mobile_1": top_sv["mobile_1"] or prefill["mobile_1"],
                "customer_name": "" if top_sv["customer_name"] == "N/A" else top_sv["customer_name"],
                "model": top_sv["model"],
                "last_service_date": top_sv["job_card_date"],
                "branch": top_sv["branch"],
            })

        return jsonify({
            "status": "success",
            "exists_in_customers": len(cust_matches) > 0,
            "exists_in_service_vehicles": len(sv_matches) > 0,
            "customer_matches": cust_matches,
            "service_vehicle_matches": sv_matches,
            "prefill": prefill,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/enquiry/quick_walkin_appointment", methods=["POST"])
def api_enquiry_quick_walkin():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    branch_val = str(data.get("branch", "")).strip()
    appt_date = str(data.get("appointment_date", "")).strip()
    appt_time = str(data.get("appointment_time", "")).strip()
    enquiry_source = str(data.get("enquiry_source", "Walk-in")).strip() or "Walk-in"
    remarks = str(data.get("remarks", "")).strip()
    actor_name = str(data.get("actor_name", "")).strip()
    actor_role = str(session.get("user_role") or data.get("actor_role") or "").strip().lower().replace(" ", "_")
    if session.get("user_name"):
        actor_name = str(session.get("user_name") or "").strip()
    target_cce_in = str(data.get("target_cce_name") or "").strip()

    if not row_index or not branch_val or not appt_date:
        return jsonify({"status": "error", "message": "Customer ID, Branch, and Appointment Date are required!"}), 400

    appt_iso = normalize_date_iso(appt_date) or appt_date[:10]
    today_iso = datetime.now().strftime("%Y-%m-%d")
    if enquiry_source.lower() == "walk-in" and appt_iso <= today_iso:
        return jsonify({
            "status": "error",
            "message": "Walk-in Entry-ல் இன்றைய தேதிக்கு (Today Date) Appointment போட முடியாது! நாளை அல்லது அடுத்த தேதியைத் தேர்ந்தெடுக்கவும்.",
        }), 400

    appt_full = f"{appt_date} {appt_time}".strip()
    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Existing customer record not found!"}), 404
            cur_st_qw = str(cust_row["current_status"] or "").strip().lower()
            if ("service done" not in cur_st_qw and "dropped" not in cur_st_qw and "cancel" not in cur_st_qw
                    and ("appointment" in cur_st_qw or "reschedule" in cur_st_qw or "re-entry" in cur_st_qw)):
                return jsonify({
                    "status": "error",
                    "message": f"இந்த வாகனத்திற்கு (#{cust_row['id']}, {cust_row['cce_name'] or 'CCE'}) ஏற்கனவே Active Appointment ({cust_row['current_status']}) உள்ளது! இரண்டாவது Appointment உருவாக்க முடியாது.",
                }), 409
            sib = find_sibling_customer_with_active_appointment(
                conn, cust_row["reg_no"], cust_row["frame_no"], exclude_customer_id=cust_row["id"]
            )
            if sib:
                return jsonify({
                    "status": "error",
                    "message": f"இந்த வாகனத்திற்கு (#{sib['id']}, {sib.get('cce_name') or 'CCE'}) ஏற்கனவே Active Appointment ({sib.get('current_status')}) உள்ளது! Duplicate Appointment அனுமதிக்கப்படாது.",
                }), 409
            orig_cce = str(cust_row["cce_name"] or "").strip()
            fu_started = has_followup_started(cust_row)
            cce_map = get_cce_mobile_mapping(conn)
            if fu_started and actor_role.lower() == "cce" and actor_name and orig_cce and actor_name.lower() != orig_cce.lower():
                orig_mob = cce_map.get(orig_cce.lower(), "") or clean_mobile_str(cust_row["cce_mobile"])
                return jsonify({
                    "status": "error",
                    "strict_block": True,
                    "original_cce": orig_cce,
                    "original_cce_mobile": orig_mob,
                    "message": f"Strict Block: இந்த வாகனத்திற்கு ஏற்கனவே '{orig_cce}' Follow-up தொடங்கிவிட்டார்! வேறொரு CCE Ownership மாற்றவோ Appointment எடுக்கவோ அனுமதி இல்லை.",
                }), 403
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            old_rem = str(cust_row["remarks"] or "").strip()
            note = f"[{now_str}] {enquiry_source} Appointment booked by {actor_name or 'Portal'} -> {appt_full}"
            if remarks:
                note = f"{note} ({remarks})"
            final_rem = f"{old_rem} | {note}".strip(" |") if old_rem and old_rem.lower() != "nan" else note

            updates = {
                "branch": branch_val,
                "contacted_status": "Appointment Fixed",
                "appointment_date": appt_full,
                "first_appointment_date": str(cust_row["first_appointment_date"] or "").strip() or appt_full,
                "first_appt_created_at": str(cust_row["first_appt_created_at"] or "").strip() or now_str,
                "appointment_calling_date": str(cust_row["appointment_calling_date"] or "").strip() or now_str,
                "appointment_through": enquiry_source,
                "appointment_status": "Pending",
                "current_status": f"Appointment Fixed ({appt_full}) - {enquiry_source}",
                "remarks": final_rem,
                "updated_at": now_str,
            }
            final_cce_qw = orig_cce
            is_dropped_qw = ("dropped" in cur_st_qw) or ("pending audit" in cur_st_qw)
            if is_dropped_qw:
                updates["dropped_reason"] = ""
            if actor_role.lower() in ("admin", "uploader"):
                orig_active = False
                if orig_cce:
                    orig_active = bool(conn.execute(
                        "SELECT 1 FROM cces WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) AND COALESCE(is_left, 0) = 0 LIMIT 1",
                        (orig_cce,),
                    ).fetchone())
                if (not fu_started) or (not orig_cce) or (not orig_active) or is_dropped_qw:
                    rr_qw = pick_next_cce_round_robin(conn, branch=branch_val, service_type=str(cust_row["service_type"] or ""))
                    if rr_qw:
                        final_cce_qw = rr_qw["name"]
                        if final_cce_qw.lower() != orig_cce.lower():
                            updates["cce_name"] = final_cce_qw
                            updates["cce_mobile"] = rr_qw["mobile"]
                            updates["cce_transfer_note"] = f"Auto Round-Robin ({actor_role}): {orig_cce or 'Unassigned'} -> {final_cce_qw}"
            elif actor_role.lower() != "cce" and target_cce_in:
                cce_r_qw = conn.execute(
                    "SELECT name, COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS mob FROM cces WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) AND COALESCE(is_left, 0) = 0 LIMIT 1",
                    (target_cce_in,),
                ).fetchone()
                if not cce_r_qw:
                    return jsonify({"status": "error", "message": f"Selected CCE '{target_cce_in}' not found in active CCE list!"}), 400
                final_cce_qw = str(cce_r_qw["name"]).strip()
                if final_cce_qw.lower() != orig_cce.lower():
                    updates["cce_name"] = final_cce_qw
                    updates["cce_mobile"] = clean_mobile_str(cce_r_qw["mob"])
                    if orig_cce:
                        updates["cce_transfer_note"] = f"Assigned by {actor_role} ({actor_name}): {orig_cce} -> {final_cce_qw}"
            elif ((not fu_started) or is_dropped_qw) and actor_role.lower() == "cce" and actor_name and actor_name.lower() != orig_cce.lower():
                updates["cce_name"] = actor_name
                final_cce_qw = actor_name
                new_mob = cce_map.get(actor_name.lower(), "")
                if new_mob:
                    updates["cce_mobile"] = new_mob
                if orig_cce:
                    updates["cce_transfer_note"] = f"Transfer from {orig_cce}"
            if not str(cust_row["f1_date"] or "").strip():
                updates["f1_date"] = now_str
                updates["f1_status"] = "Contacted"

            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
            if final_cce_qw and orig_cce and final_cce_qw.lower() != orig_cce.lower():
                _reassign_active_cycle_logs_on_transfer(conn, cust_row["id"], orig_cce, final_cce_qw)
            log_cust_qw = dict(cust_row)
            log_cust_qw["cce_name"] = final_cce_qw or orig_cce
            log_followup_transition(
                conn,
                log_cust_qw,
                action_type="inbound_existing_appointment",
                actor_name=actor_name or final_cce_qw or "Portal",
                actor_role=actor_role or "cce",
                updates_applied=updates,
                notes=note,
            )

        return jsonify({
            "status": "success",
            "row_index": cust_row["id"],
            "link_sig": customer_link_sig(cust_row["id"]),
            "cce_name": final_cce_qw or "Unassigned",
            "message": f"Appointment updated on existing record (#{cust_row['id']}, Allotted CCE: {final_cce_qw or 'Unassigned'})!",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/enquiry/create", methods=["POST"])
def api_enquiry_create():
    data = request.get_json() or {}
    cust_name = str(data.get("customer_name", "")).strip()
    mob_1 = clean_mobile_str(data.get("mobile_1", ""))
    mob_2 = clean_mobile_str(data.get("mobile_2", ""))
    reg_no = clean_vehicle_id(data.get("reg_no", ""))
    frame_no = clean_vehicle_id(data.get("frame_no", ""))
    if reg_no and reg_no == frame_no:
        reg_no = ""

    model = normalize_master_vehicle_model(data.get("model", "")) or str(data.get("model", "")).strip()
    last_svc_date = normalize_date_iso(data.get("last_service_date", "")) or str(data.get("last_service_date", "")).strip()
    service_type = str(data.get("service_type", "")).strip() or "Paid Service"
    enquiry_source = str(data.get("enquiry_source", "Inbound Call")).strip() or "Inbound Call"
    branch = str(data.get("branch", "")).strip()
    appt_date = str(data.get("appointment_date", "")).strip()
    appt_time = str(data.get("appointment_time", "")).strip()
    pickup_required = str(data.get("pickup_required", "No")).strip()
    type_of_request = str(data.get("type_of_request", "Pickup & Drop")).strip()
    vehicle_condition = str(data.get("vehicle_condition", "Running Condition")).strip()
    pickup_date = str(data.get("pickup_date", "")).strip()
    pickup_time = str(data.get("pickup_time", "")).strip()
    drop_date = str(data.get("drop_date", "")).strip()
    drop_time = str(data.get("drop_time", "")).strip()
    pickup_location = str(data.get("pickup_location", "")).strip()
    dropping_location = str(data.get("dropping_location", "")).strip()
    address = str(data.get("address", "")).strip()
    landmark = str(data.get("landmark", "")).strip()
    remarks = str(data.get("remarks", "")).strip()
    actor_name = str(data.get("actor_name", "")).strip()
    actor_role = str(session.get("user_role") or data.get("actor_role") or "").strip().lower().replace(" ", "_")
    if session.get("user_name"):
        actor_name = str(session.get("user_name") or "").strip()
    target_cce_in = str(data.get("target_cce_name") or "").strip().lower()
    requested_cce = str(data.get("cce_name", "")).strip()

    if not cust_name or not mob_1:
        return jsonify({"status": "error", "message": "Customer Name and valid Mobile Number 1 are required!"}), 400
    if not reg_no and not frame_no:
        return jsonify({"status": "error", "message": "Vehicle Registration No. or Frame/Chassis No. is required!"}), 400
    if enquiry_source.lower() == "walk-in" and appt_date:
        appt_iso_c = normalize_date_iso(appt_date) or appt_date[:10]
        if appt_iso_c <= datetime.now().strftime("%Y-%m-%d"):
            return jsonify({
                "status": "error",
                "message": "Walk-in Entry-ல் இன்றைய தேதிக்கு (Today Date) Appointment போட முடியாது! நாளை அல்லது அடுத்த தேதியைத் தேர்ந்தெடுக்கவும்.",
            }), 400
    if pickup_required in ["Yes", "ஆம்"]:
        from db import get_dealer_branding
        _pd_brand = get_dealer_branding()
        _pd_valid = [str(b.get("name") or "").strip() for b in (_pd_brand.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
        if not _pd_brand.get("has_branches") and _pd_valid:
            if not branch or branch not in _pd_valid:
                branch = _pd_valid[0]
        elif _pd_valid and branch not in _pd_valid:
            return jsonify({"status": "error", "message": f"Select Branch ({' / '.join(_pd_valid)}) for Pickup & Drop!"}), 400
        if not pickup_date or not pickup_time:
            return jsonify({"status": "error", "message": "Pickup Date & Slot are required for Pickup & Drop!"}), 400
        if type_of_request == "Pickup & Drop" and (not drop_date or not drop_time):
            return jsonify({"status": "error", "message": "Dropping Date & Time Slot are required when Request Type is Pickup & Drop!"}), 400
        if not is_valid_location_link(pickup_location):
            return jsonify({"status": "error", "message": "Please choose Pickup Location on Map!"}), 400
        if type_of_request == "Pickup & Drop" and not is_valid_location_link(dropping_location or pickup_location):
            return jsonify({"status": "error", "message": "Please choose Dropping Location on Map!"}), 400

    init_db()
    try:
        with db_session() as conn:
            # Strict duplicate guard across all existing customer lists & CCEs
            cust_matches, _ = _search_existing_records(conn, reg_no=reg_no, mobile=mob_1, frame_no=frame_no)
            if cust_matches:
                top_m = cust_matches[0]
                return jsonify({
                    "status": "duplicate",
                    "message": (
                        f"இந்த வாகனம் / மொபைல் எண் ஏற்கனவே '{top_m['cce_name']}' ({top_m['stage']}) "
                        f"லிஸ்ட்டில் உள்ளது! Duplicate பதிவு அனுமதிக்கப்படாது."
                    ),
                    "existing_record": top_m,
                }), 409

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            # Resolve CCE allocation
            cce_rows = conn.execute(
                "SELECT name, branch, followup_type, COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS eff_mob FROM cces WHERE COALESCE(is_left, 0) = 0 ORDER BY id ASC"
            ).fetchall()
            cce_list = [
                {
                    "name": str(r["name"] or "").strip(),
                    "branch": normalize_branch_label(r["branch"] or ""),
                    "type": str(r["followup_type"] or "").strip(),
                    "mobile": str(r["eff_mob"] or "").strip(),
                }
                for r in cce_rows if str(r["name"] or "").strip()
            ]
            cce_mob_map = get_cce_mobile_mapping(conn)
            br_norm_enq = normalize_branch_label(branch)

            if requested_cce and actor_role not in ("admin", "uploader"):
                assigned_cce = requested_cce
                assigned_cce_mob = cce_mob_map.get(requested_cce.lower(), "")
            elif actor_role == "cce" and actor_name:
                assigned_cce = actor_name
                assigned_cce_mob = cce_mob_map.get(actor_name.lower(), "")
            else:
                rr_enq = pick_next_cce_round_robin(conn, branch=br_norm_enq, service_type=service_type)
                if rr_enq:
                    assigned_cce = rr_enq["name"]
                    assigned_cce_mob = rr_enq["mobile"]
                else:
                    assigned_cce = actor_name or "Unassigned"
                    assigned_cce_mob = ""

            appt_full = f"{appt_date} {appt_time}".strip() if appt_date else ""
            p_req_time = f"{pickup_date} {pickup_time}".strip() if (pickup_required in ["Yes", "ஆம்"] and pickup_date and pickup_time) else ""
            d_req_time = f"{drop_date} {drop_time}".strip() if (pickup_required in ["Yes", "ஆம்"] and drop_date and drop_time and type_of_request != "Pickup Only") else ""

            generated_p_otp = ""
            generated_d_otp = ""
            assigned_tech = ""

            with pd_slot_transaction(conn):
                if pickup_required in ["Yes", "ஆம்"]:
                    ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                        conn,
                        branch=branch,
                        pickup_date=pickup_date,
                        pickup_time=pickup_time,
                        drop_date=drop_date,
                        drop_time=drop_time,
                        appt_date=appt_date,
                        pickup_required=True,
                        type_of_request=type_of_request,
                    )
                    if not ok_sch:
                        return jsonify({"status": "error", "message": err_sch}), code_sch
                    final_appt_dt = appt_full or p_req_time
                    current_status = f"Appointment Fixed (P&D: {final_appt_dt})"
                    contacted_status = "Appointment Fixed"
                    f1_status = "Contacted"
                    f1_date = now_str
                    appt_through = f"{enquiry_source} ({assigned_cce})"
                    appt_status = "Pending"
                    generated_p_otp = generate_4digit_otp()
                    if type_of_request != "Pickup Only":
                        generated_d_otp = generate_4digit_otp()
                elif final_appt_dt := appt_full:
                    ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                        conn, branch=branch, appt_date=appt_date, appt_time=appt_time, pickup_required=False
                    )
                    if not ok_sch:
                        return jsonify({"status": "error", "message": err_sch}), code_sch
                    current_status = f"Appointment Fixed ({final_appt_dt}) - {enquiry_source}"
                    contacted_status = "Appointment Fixed"
                    f1_status = "Contacted"
                    f1_date = now_str
                    appt_through = f"{enquiry_source} ({assigned_cce})"
                    appt_status = "Pending"
                else:
                    final_appt_dt = ""
                    current_status = ""
                    contacted_status = ""
                    f1_status = ""
                    f1_date = ""
                    appt_through = ""
                    appt_status = ""

            max_sno_row = conn.execute("SELECT COALESCE(MAX(s_no), MAX(id), 0) AS mx FROM customers").fetchone()
            next_sno = int(max_sno_row["mx"] or 0) + 1

            enq_sale_date = ""
            enq_last_svc_type = ""
            sv_enq_row = conn.execute(
                """
                SELECT sale_date, job_card_date, service_type
                FROM service_vehicles
                WHERE (TRIM(COALESCE(?, '')) != '' AND REPLACE(UPPER(TRIM(reg_no)), ' ', '') = REPLACE(UPPER(TRIM(?)), ' ', ''))
                   OR (TRIM(COALESCE(?, '')) != '' AND UPPER(TRIM(frame_no)) = UPPER(TRIM(?)))
                ORDER BY job_card_date DESC LIMIT 1
                """,
                (reg_no, reg_no, frame_no, frame_no),
            ).fetchone()
            if sv_enq_row:
                enq_sale_date = str(sv_enq_row["sale_date"] or "").strip()
                enq_last_svc_type = str(sv_enq_row["service_type"] or "").strip()
                if not last_svc_date and sv_enq_row["job_card_date"]:
                    last_svc_date = str(sv_enq_row["job_card_date"]).strip()
            if not enq_sale_date and frame_no:
                vs_enq_row = conn.execute(
                    "SELECT invoice_date FROM vehicle_sales WHERE UPPER(TRIM(frame_no)) = UPPER(TRIM(?)) LIMIT 1",
                    (frame_no,),
                ).fetchone()
                if vs_enq_row and vs_enq_row["invoice_date"]:
                    enq_sale_date = str(vs_enq_row["invoice_date"]).strip()

            cur = conn.execute(
                """
                INSERT INTO customers (
                    s_no, uploaded_at, customer_name, address, landmark,
                    mobile_1, mobile_2, reg_no, model, frame_no, sale_date,
                    service_type, last_service_date, last_service_type, source,
                    cce_name, cce_mobile, branch,
                    f1_date, f1_status, contacted_status,
                    appointment_date, first_appointment_date, first_appt_created_at,
                    appointment_calling_date, appointment_through, appointment_status,
                    current_status, remarks, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    next_sno, now_str, cust_name, address, landmark,
                    mob_1, mob_2, reg_no, model, frame_no, enq_sale_date,
                    service_type, last_svc_date, enq_last_svc_type, enquiry_source,
                    assigned_cce, assigned_cce_mob, branch,
                    f1_date, f1_status, contacted_status,
                    final_appt_dt, final_appt_dt, (now_str if final_appt_dt else ""),
                    (now_str if final_appt_dt else ""), appt_through, appt_status,
                    current_status, remarks, now_str, now_str,
                ),
            )
            new_cid = cur.lastrowid
            new_cust_row = conn.execute("SELECT * FROM customers WHERE id = ?", (new_cid,)).fetchone()

            if pickup_required in ["Yes", "ஆம்"]:
                assigned_tech = ""
                sync_pickup_drop_row(conn, new_cust_row, {
                    "created_at": now_str,
                    "source": appt_through,
                    "branch": branch,
                    "vehicle_condition": vehicle_condition,
                    "type_of_request": type_of_request,
                    "pickup_req_time": p_req_time,
                    "drop_req_time": d_req_time,
                    "pickup_commitment_time": format_commitment_window(p_req_time),
                    "drop_commitment_time": format_commitment_window(d_req_time) if d_req_time else "",
                    "pickup_location": pickup_location,
                    "dropping_location": dropping_location or pickup_location,
                    "booking_confirmation_status": "Confirmed",
                    "pickup_otp": generated_p_otp,
                    "drop_otp": generated_d_otp,
                    "pickup_otp_status": "Generated" if generated_p_otp else "",
                    "drop_otp_status": "Generated" if generated_d_otp else "",
                    "allocated_technician": assigned_tech,
                    "pickup_status": "Pending",
                    "drop_status": "Pending",
                    "allow_revised": "Yes",
                }, allow_external_geo=True)
                try:
                    _saved_pd_new = get_existing_pickup_row(conn, new_cust_row)
                    _new_deliv_msgs = compose_pickup_otp_messages(_saved_pd_new, cust_row=dict(new_cust_row), otp_code=generated_p_otp) if _saved_pd_new else {}
                except Exception:
                    _new_deliv_msgs = {}
            else:
                _new_deliv_msgs = {}

            log_followup_transition(
                conn,
                new_cust_row,
                action_type="new_inbound_enquiry",
                actor_name=actor_name or assigned_cce,
                actor_role=actor_role or "cce",
                from_stage_override="New Enquiry",
                to_stage_override=derive_customer_stage(new_cust_row),
                notes=remarks or f"{enquiry_source}: {service_type}",
            )
            log_sync_event(
                conn,
                action_type="new_enquiry",
                summary=f"Created new {enquiry_source} record #{new_cid} ({reg_no or frame_no}) -> CCE {assigned_cce}",
                details={"customer_id": new_cid, "source": enquiry_source, "cce_name": assigned_cce},
            )

        return jsonify({
            "status": "success",
            "id": new_cid,
            "row_index": new_cid,
            "cce_name": assigned_cce,
            "pickup_otp": generated_p_otp,
            "drop_otp": generated_d_otp,
            "allocated_technician": assigned_tech,
            "customer_message": _new_deliv_msgs.get("customer_message", ""),
            "advisor_message": _new_deliv_msgs.get("advisor_message", ""),
            "customer_delivery_message": _new_deliv_msgs.get("customer_delivery_message", ""),
            "dropping_person_message": _new_deliv_msgs.get("dropping_person_message", ""),
            "message": f"New {enquiry_source} enquiry saved (#{new_cid}, CCE: {assigned_cce})!",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==============================================================================
# P&D COMMAND WINDOW, ADVISOR AVAILABILITY & 1-YEAR VEHICLE HISTORY
# ==============================================================================

@followup_bp.route("/api/pickup_drop/command_center", methods=["GET"])
def api_pickup_drop_command_center():
    """Return Today/Tomorrow P&D schedule, travel-time ETA, Advisor Job Card status & Manpower advice."""
    branch_filter = str(request.args.get("branch", "")).strip()
    target_date = normalize_date_iso(str(request.args.get("date", "")).strip()) or datetime.now().strftime("%Y-%m-%d")

    init_db()
    try:
        target_dt = datetime.strptime(target_date, "%Y-%m-%d").date()
        tomorrow_iso = (target_dt + timedelta(days=1)).strftime("%Y-%m-%d")
        tomorrow_is_sunday = (target_dt + timedelta(days=1)).weekday() == 6

        with db_session() as conn:
            sess_role_cmd = str(session.get("user_role") or request.args.get("role") or "").strip().lower()
            sess_name_cmd = str(session.get("user_name") or request.args.get("cce_name") or "").strip().lower()
            if sess_role_cmd == "cce" and sess_name_cmd:
                pd_rows = conn.execute(
                    """
                    SELECT pd.* FROM pickup_drop pd
                    LEFT JOIN customers c ON c.id = pd.customer_id
                    WHERE LOWER(TRIM(COALESCE(c.cce_name, ''))) = ?
                       OR LOWER(TRIM(COALESCE(c.temp_assigned_cce, ''))) = ?
                       OR LOWER(COALESCE(pd.source, '')) LIKE ?
                    ORDER BY pd.id DESC
                    """,
                    (sess_name_cmd, sess_name_cmd, f"%({sess_name_cmd})%"),
                ).fetchall()
            else:
                pd_rows = conn.execute("SELECT * FROM pickup_drop ORDER BY id DESC").fetchall()
            tech_rows = conn.execute("SELECT id, name, branch, designation, mobile, status FROM technicians ORDER BY id ASC").fetchall()
            adv_rows = conn.execute("SELECT id, name, branch, mobile, status FROM advisors ORDER BY id ASC").fetchall()
            adm_rows = conn.execute("SELECT name, mobile, permissions_json FROM admins ORDER BY id ASC").fetchall()

            br_key_norm = (branch_filter or "all").strip().lower()
            exact_saved_row = conn.execute(
                "SELECT selected_names FROM allocation_selections WHERE LOWER(scope_key) = LOWER(?)",
                (f"technician:{br_key_norm}:{target_date}",),
            ).fetchone()
            date_saved_explicit = bool(exact_saved_row and str(exact_saved_row["selected_names"] or "").strip())

            leave_rows = conn.execute(
                "SELECT * FROM pd_staff_leaves WHERE leave_date = ? ORDER BY id ASC",
                (target_date,),
            ).fetchall()
            leaves_by_name = {}
            active_leaves = []
            for lr in leave_rows:
                d_lv = dict(lr)
                active_leaves.append(d_lv)
                leaves_by_name[str(lr["staff_name"] or "").strip().lower()] = d_lv

            saved_pd_techs, _, carry_meta = _get_scoped_selection_with_meta(
                conn, "technician", branch_filter=branch_filter, category_filter="pickup_drop", target_date=target_date
            )
            inbuilt_active_techs = [
                nm for nm in saved_pd_techs
                if not (nm.lower() in leaves_by_name and str(leaves_by_name[nm.lower()].get("leave_slot") or "full_day") == "full_day")
            ]

            counts = {
                "today_total_pickups": 0,
                "today_pending_pickups": 0,
                "today_done_pickups": 0,
                "today_total_drops": 0,
                "today_pending_drops": 0,
                "today_done_drops": 0,
                "tomorrow_scheduled_pickups": 0,
                "tomorrow_scheduled_drops": 0,
                "overall_pending_pickups": 0,
                "overall_pending_drops": 0,
                "pending_job_cards": 0,
            }

            tech_map = {}
            for tr in tech_rows:
                if str(tr["status"] or "Active").strip().lower() != "active":
                    continue
                nm = str(tr["name"] or "").strip()
                br = str(tr["branch"] or "").strip()
                if not nm:
                    continue
                if branch_filter and branch_filter.lower() != "all" and br and br.lower() != branch_filter.lower():
                    continue
                lv = leaves_by_name.get(nm.lower())
                lv_slot = str(lv.get("leave_slot") or "").strip() if lv else ""
                is_full_leave = lv is not None and lv_slot == "full_day"
                is_sel = False if is_full_leave else ((nm in inbuilt_active_techs) if saved_pd_techs else (str(tr["status"] or "Active").strip().lower() == "active"))
                tech_map[nm.lower()] = {
                    "id": tr["id"],
                    "name": nm,
                    "branch": br,
                    "designation": str(tr["designation"] or "Technician").strip(),
                    "mobile": str(tr["mobile"] or "").strip(),
                    "status": "Leave" if is_full_leave else ("Half-Day Leave" if lv else str(tr["status"] or "Active").strip()),
                    "on_leave": bool(lv),
                    "leave_slot": lv_slot,
                    "leave_reason": str(lv.get("reason") or "") if lv else "",
                    "is_selected": is_sel,
                    "today_trips": 0,
                    "pending_trips": 0,
                    "total_round_trip_mins": 0,
                    "next_available_time": "",
                    "_latest_next_iso": "",
                }

            adv_map = {}
            for ar in adv_rows:
                nm = str(ar["name"] or "").strip()
                br = str(ar["branch"] or "").strip()
                if not nm:
                    continue
                if branch_filter and branch_filter.lower() != "all" and br and br.lower() != branch_filter.lower():
                    continue
                adv_map[nm.lower()] = {
                    "id": ar["id"],
                    "name": nm,
                    "branch": br,
                    "mobile": str(ar["mobile"] or "").strip(),
                    "status": str(ar["status"] or "Active").strip(),
                    "pending_job_cards": [],
                    "completed_today": 0,
                }

            schedule_items = []
            max_km_seen = 0.0
            cmd_sv_reg, cmd_sv_frame = _build_sv_pd_jc_maps(conn)

            for pr in pd_rows:
                if str(pr["booking_confirmation_status"] or "").strip().lower() == "cancelled":
                    continue
                pr_br = str(pr["branch"] or "").strip()
                if branch_filter and branch_filter.lower() != "all" and pr_br and pr_br.lower() != branch_filter.lower():
                    continue

                p_req = str(pr["pickup_req_time"] or "").strip()
                d_req = str(pr["drop_req_time"] or "").strip()
                p_date_iso = normalize_date_iso(p_req)
                d_date_iso = normalize_date_iso(d_req)
                p_st = str(pr["pickup_status"] or "Pending").strip()
                d_st = str(pr["drop_status"] or "Pending").strip()
                is_p_only = str(pr["type_of_request"] or "").strip().lower() == "pickup only"
                sv_cmd = _match_sv_for_pd(cmd_sv_reg, cmd_sv_frame, pr["reg_no"], pr["frame_no"], p_req or pr["created_at"])

                p_otp_ok = str(pr["pickup_otp_status"] or "").strip().lower() == "verified"
                d_closed_ok = bool(int(pr["drop_closed_without_otp"] or 0)) if "drop_closed_without_otp" in pr.keys() else False
                p_done = any(tok in p_st.lower() for tok in ("done", "picked", "complet", "jc opened")) or p_otp_ok or bool(sv_cmd)
                p_drop = "drop" in p_st.lower() or "cancel" in p_st.lower()
                d_done = any(tok in d_st.lower() for tok in ("done", "deliver", "complet", "closed")) or d_closed_ok or bool(sv_cmd and sv_cmd.get("has_605"))
                d_drop = "drop" in d_st.lower() or "cancel" in d_st.lower()
                if p_done and not any(tok in p_st.lower() for tok in ("done", "picked", "complet", "jc opened")):
                    p_st = "Completed (Serviced)" if (sv_cmd and sv_cmd.get("has_605")) else ("Done (JC Opened - No OTP)" if sv_cmd else "Done")
                if not is_p_only and d_done and not any(tok in d_st.lower() for tok in ("done", "deliver", "complet", "closed")):
                    d_st = "Completed (Serviced)" if (sv_cmd and sv_cmd.get("has_605")) else "Done"

                if p_date_iso == target_date:
                    counts["today_total_pickups"] += 1
                    if p_done:
                        counts["today_done_pickups"] += 1
                    elif not p_drop:
                        counts["today_pending_pickups"] += 1
                elif p_date_iso == tomorrow_iso and not p_drop:
                    counts["tomorrow_scheduled_pickups"] += 1

                if not is_p_only:
                    if d_date_iso == target_date:
                        counts["today_total_drops"] += 1
                        if d_done:
                            counts["today_done_drops"] += 1
                        elif not d_drop:
                            counts["today_pending_drops"] += 1
                    elif d_date_iso == tomorrow_iso and not d_drop:
                        counts["tomorrow_scheduled_drops"] += 1

                if not p_done and not p_drop:
                    counts["overall_pending_pickups"] += 1
                if not is_p_only and not d_done and not d_drop:
                    counts["overall_pending_drops"] += 1

                p_km = round_km_half_up(pr["pickup_km"] or 0)
                d_km = 0 if is_p_only else round_km_half_up(pr["drop_km"] or 0)
                max_km_seen = max(max_km_seen, float(p_km), float(d_km))
                p_trip_mins, nxt_iso, nxt_disp = predict_next_available_slot(p_req, p_km)
                d_trip_mins = 0 if is_p_only else estimate_pd_trip_minutes(d_km)

                alloc_techs = [
                    re.sub(r"\s*\(.*?\)\s*$", "", x).strip()
                    for x in str(pr["allocated_technician"] or "").split(",")
                    if x.strip()
                ]
                for tn in alloc_techs:
                    tk = tn.lower()
                    if tk not in tech_map:
                        lv_fb = leaves_by_name.get(tk)
                        lv_fb_slot = str(lv_fb.get("leave_slot") or "").strip() if lv_fb else ""
                        tech_map[tk] = {
                            "id": None,
                            "name": tn,
                            "branch": pr_br,
                            "designation": "Technician",
                            "mobile": "",
                            "status": "Active",
                            "on_leave": bool(lv_fb),
                            "leave_slot": lv_fb_slot,
                            "leave_reason": str(lv_fb.get("reason") or "") if lv_fb else "",
                            "is_selected": True,
                            "today_trips": 0,
                            "pending_trips": 0,
                            "total_round_trip_mins": 0,
                            "next_available_time": "",
                            "_latest_next_iso": "",
                        }
                    if p_date_iso == target_date or d_date_iso == target_date:
                        tech_map[tk]["today_trips"] += 1
                    if (not p_done and not p_drop) or (not is_p_only and not d_done and not d_drop):
                        tech_map[tk]["pending_trips"] += 1
                        tech_map[tk]["total_round_trip_mins"] += p_trip_mins
                        if nxt_iso and nxt_iso > tech_map[tk]["_latest_next_iso"]:
                            tech_map[tk]["_latest_next_iso"] = nxt_iso
                            tech_map[tk]["next_available_time"] = nxt_disp

                alloc_adv = str(pr["allocated_advisor"] or "").strip()
                adv_st = str(pr["advisor_assigned_status"] or "").strip()
                if alloc_adv and alloc_adv.lower() in adv_map:
                    if p_done and not sv_cmd and ("pending" in adv_st.lower() or not adv_st):
                        counts["pending_job_cards"] += 1
                        adv_map[alloc_adv.lower()]["pending_job_cards"].append({
                            "customer_id": pr["customer_id"],
                            "customer_name": pr["customer_name"],
                            "reg_no": pr["reg_no"] or pr["frame_no"] or "",
                            "model": pr["model"] or "",
                            "assigned_time": str(pr["advisor_assigned_time"] or ""),
                            "pickup_place": (
                            str(pr["pickup_place_name"] or "").strip()
                            if (str(pr["pickup_place_name"] or "").strip() and not re.fullmatch(r"[\d.\s,-]+", str(pr["pickup_place_name"] or "").strip()))
                            else get_place_display_for_location(pr["pickup_location"], allow_external=False)
                        ) or "Map Location",
                        })
                    elif p_date_iso == target_date and p_done:
                        adv_map[alloc_adv.lower()]["completed_today"] += 1

                if p_date_iso in (target_date, tomorrow_iso) or d_date_iso in (target_date, tomorrow_iso) or (not p_done and not p_drop):
                    p_coords = extract_coords_from_location(pr["pickup_location"])
                    pd_mode_val = str(pr["pd_mode"] or "pair").strip() if "pd_mode" in pr.keys() else "pair"
                    drop_person_val = str(pr["allocated_drop_person"] or "").strip() if "allocated_drop_person" in pr.keys() else ""
                    schedule_items.append({
                        "pd_id": pr["id"],
                        "customer_id": pr["customer_id"],
                        "customer_name": str(pr["customer_name"] or ""),
                        "reg_no": str(pr["reg_no"] or pr["frame_no"] or ""),
                        "model": str(pr["model"] or ""),
                        "branch": pr_br,
                        "type_of_request": str(pr["type_of_request"] or "Pickup & Drop"),
                        "pickup_place": (
                            str(pr["pickup_place_name"] or "").strip()
                            if (str(pr["pickup_place_name"] or "").strip() and not re.fullmatch(r"[\d.\s,-]+", str(pr["pickup_place_name"] or "").strip()))
                            else get_place_display_for_location(pr["pickup_location"], allow_external=False)
                        ) or "Map Location",
                        "pickup_location": str(pr["pickup_location"] or ""),
                        "dropping_location": str(pr["dropping_location"] or ""),
                        "lat": p_coords[0] if p_coords else None,
                        "lng": p_coords[1] if p_coords else None,
                        "pickup_req_time": p_req,
                        "drop_req_time": "" if is_p_only else d_req,
                        "pickup_status": p_st,
                        "drop_status": "N/A" if is_p_only else d_st,
                        "allocated_technician": str(pr["allocated_technician"] or ""),
                        "allocated_drop_person": drop_person_val,
                        "pd_mode": pd_mode_val,
                        "allocated_advisor": alloc_adv,
                        "advisor_assigned_status": adv_st,
                        "pickup_km": p_km,
                        "drop_km": d_km,
                        "pickup_round_trip_mins": p_trip_mins,
                        "drop_round_trip_mins": d_trip_mins,
                        "predicted_next_available_pickup": nxt_disp,
                        "actual_pickup_time": str(pr["actual_pickup_time"] or pr["pickup_verified_time"] or ""),
                        "actual_drop_time": str(pr["actual_drop_time"] or ""),
                        "delay_reason": str(pr["delay_reason"] or ""),
                        "nearby_cluster_id": "",
                        "nearby_mates": [],
                        "single_rider_recommended": False,
                        "schedule_bucket": (
                            "Today" if target_date in (p_date_iso, d_date_iso)
                            else ("Tomorrow" if tomorrow_iso in (p_date_iso, d_date_iso) else "Open Pending")
                        ),
                    })

            # Detect Smart Nearby Clusters (>10 km from branch and within 3-4 km of each other)
            long_dist_indices = [
                idx for idx, it in enumerate(schedule_items)
                if it.get("schedule_bucket") == "Today"
                and it.get("lat") is not None and it.get("lng") is not None
                and float(it.get("pickup_km") or 0) >= 10.0
            ]
            parent_uf = {i: i for i in long_dist_indices}
            def _find(x):
                while parent_uf[x] != x:
                    parent_uf[x] = parent_uf[parent_uf[x]]
                    x = parent_uf[x]
                return x
            pair_dists = {}
            for i_pos in range(len(long_dist_indices)):
                for j_pos in range(i_pos + 1, len(long_dist_indices)):
                    ia, ib = long_dist_indices[i_pos], long_dist_indices[j_pos]
                    dist = haversine_km(schedule_items[ia]["lat"], schedule_items[ia]["lng"], schedule_items[ib]["lat"], schedule_items[ib]["lng"])
                    if dist <= 4.0:
                        pair_dists[(ia, ib)] = round(dist, 2)
                        ra, rb = _find(ia), _find(ib)
                        if ra != rb:
                            parent_uf[rb] = ra
            clusters_grouped = {}
            for idx in long_dist_indices:
                clusters_grouped.setdefault(_find(idx), []).append(idx)

            nearby_clusters = []
            c_num = 1
            for grp_indices in clusters_grouped.values():
                if len(grp_indices) < 2:
                    continue
                cid_lbl = f"Cluster-{c_num}"
                c_num += 1
                places = sorted({schedule_items[i]["pickup_place"] or schedule_items[i]["reg_no"] for i in grp_indices})
                cluster_trips = []
                for i in grp_indices:
                    it = schedule_items[i]
                    mates = [
                        f"{schedule_items[j]['reg_no']} ({schedule_items[j]['pickup_place'] or 'Nearby'})"
                        for j in grp_indices if j != i
                    ]
                    it["nearby_cluster_id"] = cid_lbl
                    it["nearby_mates"] = mates
                    it["single_rider_recommended"] = True
                    cluster_trips.append({
                        "pd_id": it["pd_id"],
                        "customer_id": it["customer_id"],
                        "reg_no": it["reg_no"],
                        "customer_name": it["customer_name"],
                        "pickup_place": it["pickup_place"],
                        "pickup_km": it["pickup_km"],
                        "pickup_req_time": it["pickup_req_time"],
                        "pd_mode": it["pd_mode"],
                        "allocated_technician": it["allocated_technician"],
                        "lat": it["lat"],
                        "lng": it["lng"],
                    })
                avg_km = round(sum(float(tr["pickup_km"] or 0) for tr in cluster_trips) / max(1, len(cluster_trips)), 1)
                nearby_clusters.append({
                    "cluster_id": cid_lbl,
                    "area_summary": " / ".join(places),
                    "trip_count": len(grp_indices),
                    "avg_distance_km": avg_km,
                    "trips": cluster_trips,
                    "recommendation": (
                        f"{len(grp_indices)} pickups (>10 km away) within 4 km ({', '.join(places)}): "
                        "Single rider (bus) can pick up first bike and use it to collect the nearby bike(s) instead of sending a 2-person pair!"
                    ),
                })

            tech_list = []
            for t in tech_map.values():
                t.pop("_latest_next_iso", None)
                tech_list.append(t)

            available_backup_techs = [
                t for t in tech_list
                if not t["is_selected"] and not (t["on_leave"] and t["leave_slot"] == "full_day")
            ]

            active_pd_staff = [t for t in tech_list if not t["on_leave"] and t["is_selected"]]
            active_advs = [a for a in adv_map.values() if a["status"].lower() == "active"]

            advice = []
            pair_capacity = max(1, len(active_pd_staff) // 2) if len(active_pd_staff) >= 2 else len(active_pd_staff)
            pending_total = counts["today_pending_pickups"] + counts["today_pending_drops"]
            if nearby_clusters:
                advice.append(
                    f"🎯 Nearby Long-Distance Cluster ({len(nearby_clusters)}): " + nearby_clusters[0]["recommendation"]
                )
            if active_leaves:
                leave_names = ", ".join(f"{lv['staff_name']} ({lv['leave_slot']})" for lv in active_leaves)
                advice.append(
                    f"🌴 Staff on Leave ({target_date}): {leave_names}. Use 'Add Persons' (Technician / Asst Technician backup) & 'Save & Allocate' if needed."
                )
            if not date_saved_explicit:
                advice.append(
                    f"⚠️ {target_date} P&D list not yet explicitly saved by Admin — showing inbuilt/carried-forward names ({len(inbuilt_active_techs)})."
                )
            if max_km_seen >= 20:
                est_40 = estimate_pd_trip_minutes(40)
                est_20 = estimate_pd_trip_minutes(20)
                advice.append(
                    f"Long-distance route alert (Max {int(max_km_seen)} km one-way): 20km ~{est_20}m, 40km ~{est_40}m. Pair morning 9–10 AM / Noon 2 PM."
                )
            if pending_total > pair_capacity * 3:
                advice.append(
                    f"High P&D load ({pending_total} pending today vs {pair_capacity} pair(s)): Activate backup Technician/Asst Tech from Add Persons."
                )
            else:
                advice.append(
                    f"P&D capacity healthy ({len(active_pd_staff)} active staff / {pair_capacity} pair(s) for {pending_total} pending trips)."
                )
            if counts["pending_job_cards"] > max(2, len(active_advs) * 2):
                advice.append(
                    f"Advisor bottleneck: {counts['pending_job_cards']} vehicles waiting for Job Card across {len(active_advs)} Advisor(s)."
                )

            admin_contacts = []
            for ar in adm_rows:
                amob = clean_mobile_str(ar["mobile"])
                aname = str(ar["name"] or "Admin").strip()
                if amob:
                    warn_msg = f"⚠️ P&D Allocation Alert ({target_date}): இந்தத் தேதிக்கு P&D நபர்கள் இன்னும் Save செய்யப்படவில்லை. தயவுசெய்து P&D Command Window-இல் Save செய்யவும்."
                    admin_contacts.append({
                        "name": aname,
                        "mobile": amob,
                        "whatsapp_url": f"https://wa.me/91{amob[-10:]}?text={quote(warn_msg)}",
                    })

        return jsonify({
            "status": "success",
            "date": target_date,
            "tomorrow_date": tomorrow_iso,
            "tomorrow_is_sunday": tomorrow_is_sunday,
            "branch": branch_filter or "ALL",
            "date_saved": date_saved_explicit,
            "inbuilt_selected_names": inbuilt_active_techs,
            "carry_forwarded": carry_meta["carry_forwarded"],
            "carry_forward_from_date": carry_meta["source_date"],
            "active_leaves": active_leaves,
            "available_backup_techs": available_backup_techs,
            "nearby_clusters": nearby_clusters,
            "admin_contacts": admin_contacts,
            "counts": counts,
            "schedule_items": schedule_items[:150],
            "technician_loads": tech_list,
            "advisor_status_list": list(adv_map.values()),
            "manpower_advice": advice,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/advisor/toggle_status", methods=["POST"])
def api_advisor_toggle_status():
    """Update Service Advisor availability status (Active / Busy / Leave)."""
    data = request.get_json() or {}
    advisor_name = str(data.get("advisor_name") or data.get("name") or "").strip()
    new_status = str(data.get("status") or "Active").strip()
    if new_status not in ("Active", "Busy", "Leave", "Inactive"):
        new_status = "Active"
    if not advisor_name:
        return jsonify({"status": "error", "message": "Advisor name is required!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cur = conn.execute(
                "UPDATE advisors SET status = ? WHERE LOWER(TRIM(name)) = LOWER(?)",
                (new_status, advisor_name),
            )
            if cur.rowcount == 0:
                return jsonify({"status": "error", "message": f"Advisor '{advisor_name}' not found!"}), 404
        return jsonify({"status": "success", "advisor_name": advisor_name, "new_status": new_status, "message": f"{advisor_name} status updated to {new_status}."})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/pickup_drop/save_leaves", methods=["POST"])
def api_save_pd_leaves():
    """Save Single-day or Multi-day (2-3 days) Staff Leave and optionally remove from day's P&D pool."""
    data = request.get_json() or {}
    staff_name = str(data.get("staff_name") or "").strip()
    from_date = normalize_date_iso(str(data.get("from_date") or data.get("date") or "").strip())
    to_date = normalize_date_iso(str(data.get("to_date") or from_date).strip()) or from_date
    leave_slot = str(data.get("leave_slot") or "full_day").strip().lower()
    if leave_slot not in ("full_day", "afternoon"):
        leave_slot = "full_day"
    branch = str(data.get("branch") or "").strip()
    reason = str(data.get("reason") or "Leave").strip()
    created_by = str(data.get("created_by") or "Admin").strip()

    if not staff_name or not from_date:
        return jsonify({"status": "error", "message": "Staff name and Leave From Date are required!"}), 400
    d1 = parse_date_obj(from_date)
    d2 = parse_date_obj(to_date) or d1
    if not d1:
        return jsonify({"status": "error", "message": "Invalid date format!"}), 400
    if d2 < d1:
        d2 = d1
    if (d2 - d1).days > 14:
        return jsonify({"status": "error", "message": "Max 14 consecutive leave days allowed per entry!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    saved_dates = []
    try:
        with db_session() as conn:
            cur_d = d1
            while cur_d <= d2:
                d_iso = cur_d.strftime("%Y-%m-%d")
                conn.execute(
                    """
                    INSERT INTO pd_staff_leaves (staff_name, leave_date, leave_slot, branch, reason, created_by, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(staff_name, leave_date) DO UPDATE SET
                        leave_slot = excluded.leave_slot,
                        branch = excluded.branch,
                        reason = excluded.reason,
                        created_by = excluded.created_by
                    """,
                    (staff_name, d_iso, leave_slot, branch, reason, created_by, now_str),
                )
                saved_dates.append(d_iso)
                cur_d += timedelta(days=1)

            if leave_slot == "full_day":
                for d_iso in saved_dates:
                    sel_rows = conn.execute(
                        "SELECT scope_key, selected_names FROM allocation_selections WHERE LOWER(scope_key) LIKE LOWER(?)",
                        (f"technician:%:{d_iso}",),
                    ).fetchall()
                    for sr in sel_rows:
                        rem_names = [nm for nm in _parse_saved_names_raw(sr["selected_names"]) if nm.lower() != staff_name.lower()]
                        conn.execute(
                            "UPDATE allocation_selections SET selected_names = ?, updated_at = ? WHERE scope_key = ?",
                            (", ".join(rem_names), now_str, sr["scope_key"]),
                        )

        return jsonify({
            "status": "success",
            "saved_dates": saved_dates,
            "message": f"Saved {leave_slot} leave for '{staff_name}' across {len(saved_dates)} day(s): {', '.join(saved_dates)}.",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/pickup_drop/remove_leave", methods=["POST"])
def api_remove_pd_leave():
    data = request.get_json() or {}
    staff_name = str(data.get("staff_name") or "").strip()
    leave_date = normalize_date_iso(str(data.get("leave_date") or data.get("date") or "").strip())
    if not staff_name or not leave_date:
        return jsonify({"status": "error", "message": "staff_name and leave_date required!"}), 400
    init_db()
    with db_session() as conn:
        conn.execute(
            "DELETE FROM pd_staff_leaves WHERE LOWER(TRIM(staff_name)) = LOWER(?) AND leave_date = ?",
            (staff_name, leave_date),
        )
    return jsonify({"status": "success", "message": f"Leave cancelled for {staff_name} on {leave_date}."})


@followup_bp.route("/api/pickup_drop/command_save_and_allocate", methods=["POST"])
def api_command_save_and_allocate():
    """Manual-Only mode: Save Day P&D Team list ONLY (no auto-allocation) + return 1-hour overlap staffing warning."""
    data = request.get_json() or {}
    sess_role = str(session.get("user_role") or "").strip().lower().replace(" ", "_")
    if sess_role not in ("admin", "super_admin", "superadmin", "uploader"):
        return jsonify({"status": "error", "message": "Only Admin, Super Admin, or Uploader can update P&D team!"}), 403
    target_date = normalize_date_iso(str(data.get("date") or "").strip()) or datetime.now().strftime("%Y-%m-%d")
    branch_filter = str(data.get("branch") or "").strip()
    selected_names = data.get("selected_names") or []
    cleaned = [str(x).strip() for x in selected_names if str(x).strip()]
    if not cleaned:
        return jsonify({"status": "error", "message": "Select at least 1 active P&D staff member!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    br_part = (branch_filter or "all").strip().lower()
    scope_key = f"technician:{br_part}:{target_date}"
    mp_scope_key = f"pd_manpower:{branch_filter or 'All'}:{target_date}"
    try:
        with db_session() as conn:
            for sk, lt in ((scope_key, "technician"), (mp_scope_key, "pd_manpower")):
                conn.execute(
                    """
                    INSERT INTO allocation_selections (scope_key, list_type, branch, selected_names, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(scope_key) DO UPDATE SET
                        branch = excluded.branch,
                        selected_names = excluded.selected_names,
                        updated_at = excluded.updated_at
                    """,
                    (sk, lt, branch_filter or "All", ", ".join(cleaned), now_str),
                )
            min_staff_req, max_conc = _compute_pd_min_staff_required(conn, target_date, branch_filter)
        warn_msg = ""
        if len(cleaned) < min_staff_req:
            warn_msg = f"⚠️ {target_date}-க்கு ஒரே நேரத்தில் (60 நிமிட இடைவெளிக்குள்) {max_conc} வண்டிகள் உள்ளன — குறைந்தது {min_staff_req} பேர் தேவை (தற்போது {len(cleaned)} பேர் மட்டுமே)!"

        return jsonify({
            "status": "success",
            "saved_names": cleaned,
            "allocated_count": 0,
            "manual_only": True,
            "min_staff_required": min_staff_req,
            "max_concurrent_trips": max_conc,
            "min_staff_warning": warn_msg,
            "date": target_date,
            "message": f"Saved {len(cleaned)} P&D staff for {target_date} (Manual-Only: இப்போது ஒவ்வொரு வண்டிக்கும் நீங்களே ஆட்களைத் தேர்வு செய்யலாம்)." + (f" {warn_msg}" if warn_msg else ""),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


def _compute_pd_min_staff_required(conn, target_date, branch_filter=""):
    """Compute peak overlapping (< 60 mins) open Pickup/Drop trips on target_date (2 staff per trip)."""
    br_f = normalize_branch_label(branch_filter or "")
    events = []
    rows = conn.execute(
        """
        SELECT branch, pickup_req_time, drop_req_time, pickup_status, drop_status,
               pickup_otp_status, drop_otp_status, type_of_request
        FROM pickup_drop
        WHERE SUBSTR(COALESCE(pickup_req_time, ''), 1, 10) = ?
           OR SUBSTR(COALESCE(drop_req_time, ''), 1, 10) = ?
        """,
        (target_date, target_date),
    ).fetchall()
    for r in rows:
        br = normalize_branch_label(r["branch"] or "")
        if br_f and br and br.lower() != br_f.lower():
            continue
        p_st_l = str(r["pickup_status"] or "").strip().lower()
        d_st_l = str(r["drop_status"] or "").strip().lower()
        p_otp_l = str(r["pickup_otp_status"] or "").strip().lower()
        d_otp_l = str(r["drop_otp_status"] or "").strip().lower()
        is_p_only = "pickup only" in str(r["type_of_request"] or "").lower()
        p_d, _ = extract_date_and_slot_12h(r["pickup_req_time"])
        d_d, _ = extract_date_and_slot_12h(r["drop_req_time"])
        p_closed = any(t in p_st_l for t in ("done", "picked", "complet", "deliver", "cancel")) or p_otp_l == "verified"
        d_closed = is_p_only or any(t in d_st_l for t in ("done", "deliver", "complet", "cancel", "closed")) or d_otp_l == "verified"
        if p_d == target_date and not p_closed:
            pm = _parse_hhmm_minutes(r["pickup_req_time"])
            if pm is not None:
                events.append((br.lower(), pm))
        if d_d == target_date and not d_closed:
            dm = _parse_hhmm_minutes(r["drop_req_time"])
            if dm is not None:
                events.append((br.lower(), dm))
    max_conc = 1 if events else 0
    for bi, mi in events:
        # Half-open interval [t, t + 60): 09:00 pair is FREE at 10:00, so {09:00, 09:30, 10:00} peaks at 2 (needs 4 staff, not 6!)
        cnt = sum(1 for bj, mj in events if (bi == bj or not bi or not bj) and mj <= mi < (mj + 60))
        if cnt > max_conc:
            max_conc = cnt
    return (max(2, max_conc * 2) if max_conc > 0 else 0), max_conc


@followup_bp.route("/api/pickup_drop/admin_override_mode", methods=["POST"])
def api_pd_admin_override_mode():
    """
    Admin Rights:
    1. Switch a trip from Pair (2 persons) -> Single rider (for bus/nearby >10km optimization).
    2. Change Dropping Person separately (when pickup staff takes afternoon leave).
    """
    data = request.get_json() or {}
    role = str(data.get("role") or "").strip().lower()
    perms = parse_permissions_list(data.get("permissions", []))
    if role not in ("super_admin", "admin"):
        return jsonify({"status": "error", "message": "Only Admin / Super Admin can override rider mode or dropping person!"}), 403
    if role == "admin" and perms and ("manage_pd_command" not in perms and "manage_pd" not in perms and "all" not in perms):
        return jsonify({"status": "error", "message": "Admin does not have P&D override permission!"}), 403

    pd_id = data.get("pd_id")
    row_index = data.get("row_index")
    pd_mode = str(data.get("pd_mode") or "").strip().lower()
    single_person = str(data.get("single_person") or data.get("allocated_technician") or "").strip()
    drop_person = str(data.get("allocated_drop_person") or "").strip()

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as conn:
            pr = None
            if pd_id:
                pr = conn.execute("SELECT * FROM pickup_drop WHERE id = ?", (pd_id,)).fetchone()
            elif row_index:
                cust_r = get_customer_by_ref(conn, row_index)
                if cust_r:
                    pr = get_existing_pickup_row(conn, cust_r)
            if not pr:
                return jsonify({"status": "error", "message": "Pickup & Drop record not found!"}), 404

            updates = {"updated_at": now_str}
            if pd_mode in ("single", "pair"):
                updates["pd_mode"] = pd_mode
            if single_person:
                updates["allocated_technician"] = single_person
            if drop_person:
                updates["allocated_drop_person"] = drop_person
                if not str(pr["drop_otp"] or "").strip():
                    updates["drop_otp"] = generate_4digit_otp()
                    updates["drop_otp_status"] = "Generated"

            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(f"UPDATE pickup_drop SET {set_sql} WHERE id = ?", list(updates.values()) + [pr["id"]])
            pr_new = dict(conn.execute("SELECT * FROM pickup_drop WHERE id = ?", (pr["id"],)).fetchone())
            cust_r = get_customer_by_ref(conn, pr_new["customer_id"]) if pr_new.get("customer_id") else None
            msgs = compose_pickup_otp_messages(pr_new, dict(cust_r) if cust_r else None)

        return jsonify({
            "status": "success",
            "pd_id": pr_new["id"],
            "pd_mode": pr_new.get("pd_mode", "pair"),
            "allocated_technician": pr_new.get("allocated_technician", ""),
            "allocated_drop_person": pr_new.get("allocated_drop_person", ""),
            "drop_otp": pr_new.get("drop_otp", ""),
            "dropping_person_message": msgs.get("dropping_person_message", ""),
            "customer_delivery_message": msgs.get("customer_delivery_message", ""),
            "message": "Updated rider mode / dropping person successfully!",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/pickup_drop/unsaved_warning", methods=["GET"])
def api_pd_unsaved_warning():
    """Check if `target_date` P&D selection has been explicitly saved by Admin; return warning + Admin WA links."""
    target_date = normalize_date_iso(str(request.args.get("date") or "").strip()) or today_ist_date().strftime("%Y-%m-%d")
    branch_filter = str(request.args.get("branch") or "").strip()
    br_part = (branch_filter or "all").strip().lower()
    init_db()
    with db_session() as conn:
        row = conn.execute(
            "SELECT selected_names FROM allocation_selections WHERE LOWER(scope_key) IN (LOWER(?), LOWER(?)) LIMIT 1",
            (f"technician:{br_part}:{target_date}", f"technician:all:{target_date}"),
        ).fetchone()
        saved = bool(row and str(row["selected_names"] or "").strip())
        adm_rows = conn.execute("SELECT name, mobile FROM admins ORDER BY id ASC").fetchall()
        admin_links = []
        warn_msg = f"⚠️ Alert: {target_date} Pickup & Drop நபர்கள் பட்டியல் இன்னும் Save செய்யப்படவில்லை. தயவுசெய்து P&D Command Window-இல் Save செய்யவும்."
        for ar in adm_rows:
            mob = clean_mobile_str(ar["mobile"])
            if mob:
                admin_links.append({
                    "name": str(ar["name"] or "Admin").strip(),
                    "whatsapp_url": f"https://wa.me/91{mob[-10:]}?text={quote(warn_msg)}",
                })
    return jsonify({
        "status": "success",
        "date": target_date,
        "date_saved": saved,
        "warning_message": "" if saved else f"⚠️ இந்தத் தேதிக்கு ({target_date}) P&D நபர்கள் இன்னும் Save செய்யப்படவில்லை!",
        "admin_links": admin_links,
    })


@followup_bp.route("/api/pickup_drop/manage_manpower", methods=["POST"])
def api_manage_pd_manpower():
    """Add or Remove Technician/P&D manpower by role category directly from P&D Command Window."""
    data = request.get_json() or {}
    action = str(data.get("action") or "add").strip().lower()
    name = str(data.get("name") or "").strip()
    branch = str(data.get("branch") or "Rathinam Nagar").strip()
    designation = str(data.get("designation") or "Pickup & Drop").strip()
    mobile = clean_mobile_str(data.get("mobile") or "")
    if not name:
        return jsonify({"status": "error", "message": "Staff name is required!"}), 400

    init_db()
    try:
        with db_session() as conn:
            if action == "remove":
                conn.execute("DELETE FROM technicians WHERE LOWER(TRIM(name)) = LOWER(?)", (name,))
                return jsonify({"status": "success", "message": f"Removed '{name}' from P&D / Technician list."})
            if action == "toggle":
                new_st = str(data.get("status") or "Active").strip()
                conn.execute("UPDATE technicians SET status = ? WHERE LOWER(TRIM(name)) = LOWER(?)", (new_st, name))
                return jsonify({"status": "success", "message": f"'{name}' status set to {new_st}."})

            existing = conn.execute("SELECT id FROM technicians WHERE LOWER(TRIM(name)) = LOWER(?)", (name,)).fetchone()
            if existing:
                conn.execute(
                    "UPDATE technicians SET branch = ?, designation = ?, mobile = COALESCE(NULLIF(?, ''), mobile), status = 'Active' WHERE id = ?",
                    (branch, designation, mobile, existing["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO technicians (name, branch, designation, mobile, login_id, password, status)
                    VALUES (?, ?, ?, ?, ?, ?, 'Active')
                    """,
                    (name, branch, designation, mobile, name.lower().replace(" ", ""), "1234"),
                )
        return jsonify({"status": "success", "message": f"Saved '{name}' ({designation}, {branch}) to P&D manpower!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



def _format_vh_dt_parts(raw_val, fallback_date_iso=""):
    """Format a DMS datetime or ISO date cleanly for Vehicle History display."""
    s = re.sub(r"\s+", " ", str(raw_val or "").strip())
    has_time = bool(s and ":" in s)
    dt_obj = _parse_any_dt_safe(s) if s else None
    d_iso = dt_obj.strftime("%Y-%m-%d") if dt_obj else (normalize_date_iso(fallback_date_iso) or "")
    if not d_iso and dt_obj is None:
        return {"date_iso": "", "date_dmy": "", "time_str": "", "display": "", "dt_obj": None}
    if dt_obj is None:
        d_only = parse_date_obj(d_iso)
        dt_obj = datetime(d_only.year, d_only.month, d_only.day) if d_only else None
    d_dmy = dt_obj.strftime("%d-%m-%Y") if dt_obj else d_iso
    if has_time and dt_obj is not None:
        t_str = dt_obj.strftime("%I:%M %p").lstrip("0")
        return {"date_iso": d_iso, "date_dmy": d_dmy, "time_str": t_str, "display": f"{d_dmy} {t_str}", "dt_obj": dt_obj}
    return {"date_iso": d_iso, "date_dmy": d_dmy, "time_str": "", "display": d_dmy, "dt_obj": None}


def _format_workshop_tat_label(in_parts, del_parts, is_delivered, today_date):
    """Return human-readable service duration (hours/days) between Intake and Delivery."""
    in_d = parse_date_obj(in_parts.get("date_iso"))
    if not is_delivered:
        if in_d:
            open_days = max(0, (today_date - in_d).days)
            return f"Open in Workshop ({open_days}d)"
        return "Open in Workshop"
    del_d = parse_date_obj(del_parts.get("date_iso"))
    if in_parts.get("dt_obj") and del_parts.get("dt_obj") and del_parts["dt_obj"] >= in_parts["dt_obj"]:
        mins = int((del_parts["dt_obj"] - in_parts["dt_obj"]).total_seconds() // 60)
        hrs, rem_m = divmod(mins, 60)
        if hrs < 24:
            return f"{hrs}h {rem_m}m" if hrs > 0 else f"{rem_m}m"
        d_cnt, rem_h = divmod(hrs, 24)
        return f"{d_cnt}d {rem_h}h"
    if in_d and del_d and del_d >= in_d:
        dd = (del_d - in_d).days
        return "Same Day" if dd == 0 else f"{dd} Days"
    return ""


@followup_bp.route("/api/vehicle/history", methods=["GET"])
def api_vehicle_history():
    """Return 1-year service history, visit count, intake/delivery timestamps & trend tag."""
    q = str(request.args.get("q") or "").strip()
    cid = request.args.get("customer_id")
    init_db()
    today_date_ref = datetime.now().date()
    try:
        with db_session() as conn:
            reg_q = ""
            frm_q = ""
            mobs_q = set()
            cust_ref = None
            if cid:
                cust_ref = get_customer_by_ref(conn, cid)
                if cust_ref:
                    reg_q = clean_vehicle_id(cust_ref["reg_no"])
                    frm_q = clean_vehicle_id(cust_ref["frame_no"])
                    for col in ("mobile_1", "mobile_2", "mobile_3", "mobile_4"):
                        cm = clean_mobile_str(cust_ref[col])
                        if cm:
                            mobs_q.add(cm)

            if not reg_q and not frm_q and q:
                cq = clean_vehicle_id(q)
                cm = clean_mobile_str(q)
                if cm:
                    mobs_q.add(cm)
                if cq:
                    reg_q = cq
                    frm_q = cq

            if not reg_q and not frm_q and not mobs_q:
                return jsonify({"status": "error", "message": "Provide Vehicle Regn No, Frame No, Mobile, or Customer ID."}), 400

            _vh_conds, _vh_params = [], []
            if reg_q:
                _vh_conds.append("UPPER(REPLACE(COALESCE(reg_no, ''), ' ', '')) = ?")
                _vh_params.append(reg_q.upper())
            if frm_q:
                _vh_conds.append("UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) = ?")
                _vh_params.append(frm_q.upper())
            for _mq in mobs_q:
                _vh_conds.append("COALESCE(mobile, '') LIKE ? OR COALESCE(mobile_1, '') LIKE ? OR COALESCE(mobile_2, '') LIKE ?")
                _vh_params.extend([f"%{_mq}%", f"%{_mq}%", f"%{_mq}%"])
            if _vh_conds:
                sv_all = conn.execute(
                    "SELECT * FROM service_vehicles WHERE (" + " OR ".join(_vh_conds) + ") ORDER BY job_card_date DESC, id DESC LIMIT 100",
                    _vh_params,
                ).fetchall()
            else:
                sv_all = []
            matched_sv = []
            for sv in sv_all:
                sr = clean_vehicle_id(sv["reg_no"])
                sf = clean_vehicle_id(sv["frame_no"])
                sm = {
                    m for m in (
                        clean_mobile_str(sv["mobile"]),
                        clean_mobile_str(sv["mobile_1"]),
                        clean_mobile_str(sv["mobile_2"]),
                    ) if m
                }
                is_veh_match = (reg_q and sr and sr == reg_q) or (frm_q and sf and sf == frm_q)
                is_mob_only_search = (not cid) and (not reg_q or reg_q == clean_vehicle_id(q)) and bool(mobs_q and (sm & mobs_q) and clean_mobile_str(q))
                if is_veh_match or is_mob_only_search:
                    sv_jc_dt = normalize_date_iso(sv["job_card_date"]) or str(sv["job_card_date"] or "")
                    sv_inflow_iso = normalize_date_iso(sv["inflow_date"]) or sv_jc_dt
                    sv_jc_st = str(sv["jc_status"] or "").strip()
                    sv_jc_st_low = sv_jc_st.lower()
                    is_del_visit = (
                        bool(sv["has_s605"])
                        or sv_jc_st_low in ("closed", "jc closed", "job card closed")
                        or (
                            bool(str(sv["delivery_date"] or "").strip())
                            and "job completed" not in sv_jc_st_low
                            and "allocated" not in sv_jc_st_low
                        )
                    )
                    intake_raw = str(sv["veh_in_time"] or "").strip() or str(sv["inflow_date"] or "").strip() or sv_jc_dt
                    in_parts = _format_vh_dt_parts(intake_raw, fallback_date_iso=sv_inflow_iso or sv_jc_dt)
                    is_open_current_stock = bool(sv_jc_dt and sv_jc_dt >= STOCK_CUTOFF_DATE)
                    if is_del_visit:
                        del_raw = str(sv["jc_closed_time"] or sv["veh_out_time"] or sv["delivery_date"] or "").strip()
                        del_fallback = str(sv["delivery_date"] or "").strip() or (sv_jc_dt if sv["has_s605"] else "")
                        del_parts = _format_vh_dt_parts(del_raw, fallback_date_iso=del_fallback)
                    else:
                        del_parts = {"date_iso": "", "date_dmy": "", "time_str": "", "display": "", "dt_obj": None}
                    sv_del_dt = del_parts["date_iso"]
                    ref_visit_dt = parse_date_obj(sv_del_dt or sv_jc_dt)
                    days_since_visit = max(0, (today_date_ref - ref_visit_dt).days) if ref_visit_dt else None
                    tat_label = _format_workshop_tat_label(in_parts, del_parts, is_del_visit, today_date_ref) if (is_del_visit or is_open_current_stock) else "Old S604 Only"
                    sv_eff_br = resolve_staff_branch(
                        conn, "advisor", sv["advisor_name"], sv_jc_dt,
                        fallback_branch=sv["resolved_branch"] or sv["branch"] or "",
                    )
                    matched_sv.append({
                        "jc_no": str(sv["jc_no"] or "").strip(),
                        "jc_status": sv_jc_st,
                        "is_delivered": is_del_visit,
                        "job_card_date": sv_jc_dt,
                        "inflow_date": in_parts["date_iso"] or sv_inflow_iso,
                        "intake_datetime": in_parts["display"],
                        "intake_time": in_parts["time_str"],
                        "delivery_date": sv_del_dt,
                        "delivery_datetime": del_parts["display"] if is_del_visit else ("Open in Workshop" if is_open_current_stock else "Pending / No S605"),
                        "delivery_time": del_parts["time_str"],
                        "days_since_visit": days_since_visit,
                        "workshop_tat_label": tat_label,
                        "service_type": str(sv["service_type"] or ""),
                        "service_category": str(sv["service_category"] or ""),
                        "km": str(sv["km"] or "").split(".")[0].strip(),
                        "branch": sv_eff_br,
                        "reg_no": sr,
                        "frame_no": sf,
                        "model": str(sv["model"] or "").strip(),
                        "mobile": str(sv["mobile_1"] or sv["mobile"] or "").strip(),
                        "customer_name": str(sv["customer_name"] or ""),
                        "advisor_name": str(sv["advisor_name"] or ""),
                        "technician_name": str(sv["technician_name"] or ""),
                        "psf_status": str(sv["psf_status"] or ""),
                        "psf_rating": str(sv["psf_rating"] or ""),
                        "psf_remarks": str(sv["psf_remarks"] or ""),
                        "invoiced_parts": float(sv["invoiced_parts"] or sv["spares_net"] or 0),
                        "invoiced_labour": float(sv["invoiced_labour"] or sv["labour_net"] or 0),
                        "total_bill": float(sv["total_bill"] or (float(sv["spares_net"] or 0) + float(sv["labour_net"] or 0))),
                        "spares_taxable": float(sv["spares_taxable"] or 0),
                        "spares_net": float(sv["spares_net"] or sv["invoiced_parts"] or 0),
                        "labour_taxable": float(sv["labour_taxable"] or 0),
                        "labour_net": float(sv["labour_net"] or sv["invoiced_labour"] or 0),
                        "bill_items_json": str(sv["bill_items_json"] or ""),
                        "invoice_no": str(sv["invoice_no"] or ""),
                        "service_mode": str(sv["service_mode"] or ""),
                        "convenience_mode": str(sv["convenience_mode"] or ""),
                        "sheet_type": str(sv["sheet_type"] or ""),
                        "sale_date": str(sv["sale_date"] or ""),
                    })
                    if sr and not reg_q:
                        reg_q = sr
                    if sf and not frm_q:
                        frm_q = sf

            _cu_conds, _cu_params = [], []
            if cid and str(cid).isdigit():
                _cu_conds.append("id = ?")
                _cu_params.append(int(cid))
            if reg_q:
                _cu_conds.append("UPPER(REPLACE(COALESCE(reg_no, ''), ' ', '')) = ?")
                _cu_params.append(reg_q.upper())
            if frm_q:
                _cu_conds.append("UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) = ?")
                _cu_params.append(frm_q.upper())
            for _mq in mobs_q:
                _cu_conds.append("COALESCE(mobile_1, '') LIKE ? OR COALESCE(mobile_2, '') LIKE ? OR COALESCE(mobile_3, '') LIKE ? OR COALESCE(mobile_4, '') LIKE ?")
                _cu_params.extend([f"%{_mq}%", f"%{_mq}%", f"%{_mq}%", f"%{_mq}%"])
            if _cu_conds:
                cu_all = conn.execute(
                    "SELECT * FROM customers WHERE (" + " OR ".join(_cu_conds) + ") ORDER BY id DESC LIMIT 50",
                    _cu_params,
                ).fetchall()
            else:
                cu_all = []
            matched_cu = []
            for cr in cu_all:
                cr_reg = clean_vehicle_id(cr["reg_no"])
                cr_frm = clean_vehicle_id(cr["frame_no"])
                cr_mobs = {
                    m for m in (
                        clean_mobile_str(cr["mobile_1"]),
                        clean_mobile_str(cr["mobile_2"]),
                        clean_mobile_str(cr["mobile_3"]),
                        clean_mobile_str(cr["mobile_4"]),
                    ) if m
                }
                if (
                    (cid and str(cr["id"]) == str(cid))
                    or (reg_q and cr_reg and cr_reg == reg_q)
                    or (frm_q and cr_frm and cr_frm == frm_q)
                    or (mobs_q and (cr_mobs & mobs_q))
                ):
                    matched_cu.append(dict(cr))

            if not matched_sv and not matched_cu:
                return jsonify({"status": "not_found", "message": "No history found for this vehicle/mobile."}), 404

            # Pull matching pickup_drop + followup_activity_logs for complete Advisor / Technician / Follow-up details
            cust_id_set = {cr.get("id") for cr in matched_cu if cr.get("id")}
            _pd_conds = []
            _pd_params = []
            if cust_id_set:
                _pd_ph = ", ".join("?" for _ in cust_id_set)
                _pd_conds.append(f"customer_id IN ({_pd_ph})")
                _pd_params.extend(list(cust_id_set))
            if reg_q:
                _pd_conds.append("UPPER(REPLACE(COALESCE(reg_no, ''), ' ', '')) = ?")
                _pd_params.append(reg_q.upper())
            if frm_q:
                _pd_conds.append("UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) = ?")
                _pd_params.append(frm_q.upper())
            if _pd_conds:
                pd_rows = conn.execute(
                    "SELECT * FROM pickup_drop WHERE (" + " OR ".join(_pd_conds) + ") ORDER BY id DESC LIMIT 100",
                    _pd_params,
                ).fetchall()
            else:
                pd_rows = []
            matched_pd = []
            for pr in pd_rows:
                p_reg = clean_vehicle_id(pr["reg_no"])
                p_frm = clean_vehicle_id(pr["frame_no"])
                if (
                    (pr["customer_id"] in cust_id_set)
                    or (reg_q and p_reg and p_reg == reg_q)
                    or (frm_q and p_frm and p_frm == frm_q)
                ):
                    matched_pd.append(dict(pr))

            fal_rows = []
            if cust_id_set:
                ph_q = ", ".join("?" for _ in cust_id_set)
                fal_rows = [
                    dict(lr)
                    for lr in conn.execute(
                        f"SELECT * FROM followup_activity_logs WHERE customer_id IN ({ph_q}) ORDER BY id DESC LIMIT 100",
                        list(cust_id_set),
                    ).fetchall()
                ]

            today = datetime.now().date()
            one_year_ago = today - timedelta(days=365)

            visits_1y = []
            visit_dates = []
            for sv in matched_sv:
                jc_iso = sv["job_card_date"]
                dt = parse_date_obj(jc_iso)
                if dt:
                    visit_dates.append(dt)
                    if dt >= one_year_ago:
                        visits_1y.append(sv)

                # Attach Advisor, Follow-up CCE & Technician names for each service visit
                adv_nm = str(sv.get("advisor_name") or "").strip()
                tech_nm = str(sv.get("technician_name") or "").strip()
                cce_nm = ""
                for pr in matched_pd:
                    p_d = normalize_date_iso(pr.get("actual_pickup_time") or pr.get("pickup_req_time") or pr.get("created_at"))
                    if p_d and jc_iso and abs((parse_date_obj(jc_iso) - parse_date_obj(p_d)).days) <= 7 if (parse_date_obj(jc_iso) and parse_date_obj(p_d)) else False:
                        adv_nm = adv_nm or str(pr.get("allocated_advisor") or "").strip()
                        tech_nm = tech_nm or str(pr.get("allocated_technician") or "").strip()
                        break
                for cr in matched_cu:
                    act_d = normalize_date_iso(cr.get("actual_service_date"))
                    if act_d and jc_iso and act_d == jc_iso:
                        cce_nm = str(cr.get("cce_name") or "").strip() if has_followup_started(cr) else "Without Follow-up"
                        adv_nm = adv_nm or str(cr.get("prev_service_advisor") or "").strip()
                        tech_nm = tech_nm or str(cr.get("prev_service_technician") or "").strip()
                        break
                if not adv_nm and matched_cu:
                    for cr in matched_cu:
                        if str(cr.get("prev_service_advisor") or "").strip():
                            adv_nm = str(cr.get("prev_service_advisor") or "").strip()
                            break
                if not tech_nm and matched_cu:
                    for cr in matched_cu:
                        if str(cr.get("prev_service_technician") or "").strip():
                            tech_nm = str(cr.get("prev_service_technician") or "").strip()
                            break
                sv["advisor_name"] = adv_nm or "-"
                sv["technician_name"] = tech_nm or "-"
                sv["followup_cce_name"] = cce_nm or "Without Follow-up"

            visit_dates = sorted(set(visit_dates))
            intervals = [
                (visit_dates[i] - visit_dates[i - 1]).days
                for i in range(1, len(visit_dates))
                if (visit_dates[i] - visit_dates[i - 1]).days > 0
            ]
            avg_interval = round(sum(intervals) / len(intervals), 1) if intervals else None

            prev_cces = []
            total_followup_attempts = 0
            for cr in matched_cu:
                c_nm = str(cr.get("cce_name") or "").strip() if has_followup_started(cr) else "Without Follow-up"
                if c_nm and c_nm not in prev_cces:
                    prev_cces.append(c_nm)
            for lr in fal_rows:
                if str(lr.get("actor_role") or "").strip().lower() == "system":
                    lr["cce_name"] = "System Sync"
                for round_col in ("f1_status", "f2_status", "f3_status", "cb1_status", "cb2_status", "cb3_status", "appointment_calling_date", "resched_1_calling_date"):
                    if str(cr.get(round_col) or "").strip():
                        total_followup_attempts += 1

            def _is_periodic_sv(sv_item):
                tl = str(sv_item.get("service_type") or "").strip().lower()
                if any(tok in tl for tok in ("running", "rework", "re-work", "re work", "psf", "accident", "pdi")):
                    return False
                return True

            latest_periodic_sv = next((s for s in matched_sv if _is_periodic_sv(s)), None)
            latest_sv = latest_periodic_sv or (matched_sv[0] if matched_sv else {})
            latest_cu = matched_cu[0] if matched_cu else {}
            last_svc_date = (
                latest_sv.get("job_card_date")
                or normalize_date_iso(latest_cu.get("actual_service_date"))
                or normalize_date_iso(latest_cu.get("last_service_date"))
                or ""
            )
            last_intake_date = latest_sv.get("inflow_date") or latest_sv.get("job_card_date") or last_svc_date or ""
            last_intake_dt = latest_sv.get("intake_datetime") or (_format_vh_dt_parts(last_intake_date).get("display") if last_intake_date else "")
            last_del_date = latest_sv.get("delivery_date") or ""
            last_del_dt = latest_sv.get("delivery_datetime") or ""
            last_del_time = latest_sv.get("delivery_time") or ""
            last_workshop_tat = latest_sv.get("workshop_tat_label") or ""
            last_svc_km = latest_sv.get("km") or str(latest_cu.get("last_service_km") or "").strip()
            last_svc_type = latest_sv.get("service_type") or str(latest_cu.get("last_service_type") or "").strip()
            eff_sale_date = normalize_date_iso(
                latest_cu.get("sale_date") or latest_sv.get("sale_date")
            ) or str(latest_cu.get("sale_date") or latest_sv.get("sale_date") or "").strip()
            _sale_frame = (
                str(latest_cu.get("frame_no") or "").strip()
                or next((str(c.get("frame_no") or "").strip() for c in matched_cu if str(c.get("frame_no") or "").strip()), "")
                or str(latest_sv.get("frame_no") or "").strip()
                or next((str(s.get("frame_no") or "").strip() for s in matched_sv if str(s.get("frame_no") or "").strip()), "")
                or frm_q
            )
            if not eff_sale_date and _sale_frame:
                fk_vh = clean_vehicle_id(_sale_frame).upper()
                vs_r = conn.execute("SELECT invoice_date FROM vehicle_sales WHERE UPPER(TRIM(frame_no)) = ?", (fk_vh,)).fetchone()
                if vs_r and vs_r["invoice_date"]:
                    eff_sale_date = str(vs_r["invoice_date"]).strip()

            last_dt = parse_date_obj(last_svc_date)
            days_since_last = max(0, (today - last_dt).days) if last_dt else None
            last_del_dt_obj = parse_date_obj(last_del_date)
            days_since_delivery = max(0, (today - last_del_dt_obj).days) if last_del_dt_obj else days_since_last

            # Classify Customer Behaviour Category from Service History, Follow-up Effort & PSF Rating
            due_delays = []
            has_tough_followup = False
            has_low_psf = False
            has_f1_easy = False
            for cr in matched_cu:
                st_now = str(cr.get("current_status") or "").lower()
                if any(tok in st_now for tok in ("dissatisfied", "dropped", "skipped", "re entry", "re-entry")):
                    has_tough_followup = True
                if str(cr.get("f3_status") or "").strip() or str(cr.get("resched_2_date") or "").strip() or "30d" in str(cr.get("source") or "").lower():
                    has_tough_followup = True
                if str(cr.get("f1_status") or "").strip().lower() == "contacted" and "appointment" in str(cr.get("contacted_status") or "").lower() and not str(cr.get("f2_actual") or "").strip():
                    has_f1_easy = True
                try:
                    _pr_num = float(str(cr.get("psf_rating") or "").strip())
                    if _pr_num > 0 and _pr_num <= 3:
                        has_low_psf = True
                except Exception:
                    pass
                due_d = parse_date_obj(cr.get("service_due_date"))
                act_d = parse_date_obj(cr.get("actual_service_date"))
                if due_d and act_d:
                    due_delays.append((act_d - due_d).days)

            avg_due_delay = (sum(due_delays) / len(due_delays)) if due_delays else None
            total_sv_cnt = len(matched_sv)
            if has_low_psf or has_tough_followup or (avg_due_delay is not None and avg_due_delay > 30):
                trend_tag = "Tough / High-Effort"
                trend_reason = (
                    "Low PSF / Dissatisfied history — needs careful handling"
                    if has_low_psf
                    else "Needed multi-round follow-up (F2/F3/Reschedule) or arrived 30+ days late"
                )
            elif total_sv_cnt <= 1 and (days_since_last is None or days_since_last <= 200):
                trend_tag = "New / Early"
                trend_reason = "Early service history (1 or fewer visits so far)"
            elif (avg_interval is not None and avg_interval > 200) or (len(visits_1y) <= 1 and days_since_last is not None and days_since_last > 200):
                trend_tag = "Occasional / Yearly"
                trend_reason = f"Visits ~once a year / on own schedule (Avg gap: {int(round(avg_interval)) if avg_interval else days_since_last}d)"
            elif (avg_interval is not None and avg_interval <= 125) or len(visits_1y) >= 3 or (has_f1_easy and (avg_due_delay is None or avg_due_delay <= 15)):
                trend_tag = "Regular / Easy (3-4M)"
                trend_reason = f"Regular 3-4M customer (1Y visits: {len(visits_1y)}, Avg gap: {int(round(avg_interval)) if avg_interval else '-'}d)"
            else:
                trend_tag = "Periodic (5-6M)"
                trend_reason = f"Comes every 5-6 months (~2 visits/year; Avg gap: {int(round(avg_interval)) if avg_interval else '-'}d)"

            followup_timeline = [
                {
                    "customer_id": cr.get("id"),
                    "uploaded_at": str(cr.get("uploaded_at") or "")[:10],
                    "source": str(cr.get("source") or ""),
                    "service_type": str(cr.get("service_type") or ""),
                    "service_category": get_service_category(cr.get("service_type")),
                    "cce_name": str(cr.get("cce_name") or "") if has_followup_started(cr) else "Without Follow-up",
                    "current_status": str(cr.get("current_status") or "Not Started"),
                    "f1_date": str(cr.get("f1_date") or ""),
                    "f1_status": str(cr.get("f1_status") or ""),
                    "f2_actual": str(cr.get("f2_actual") or ""),
                    "f2_status": str(cr.get("f2_status") or ""),
                    "f3_actual": str(cr.get("f3_actual") or ""),
                    "f3_status": str(cr.get("f3_status") or ""),
                    "cb1_date": str(cr.get("cb1_date") or ""),
                    "cb1_status": str(cr.get("cb1_status") or ""),
                    "cb2_date": str(cr.get("cb2_date") or ""),
                    "cb2_status": str(cr.get("cb2_status") or ""),
                    "cb3_date": str(cr.get("cb3_date") or ""),
                    "cb3_status": str(cr.get("cb3_status") or ""),
                    "resched_1_date": str(cr.get("resched_1_date") or ""),
                    "resched_2_date": str(cr.get("resched_2_date") or ""),
                    "service_due_date": str(cr.get("service_due_date") or ""),
                    "actual_service_date": str(cr.get("actual_service_date") or ""),
                    "appointment_date": str(cr.get("appointment_date") or ""),
                    "prev_service_advisor": str(cr.get("prev_service_advisor") or ""),
                    "prev_service_technician": str(cr.get("prev_service_technician") or ""),
                    "remarks": str(cr.get("remarks") or ""),
                }
                for cr in matched_cu
            ]

            _real_reg = (
                str(latest_cu.get("reg_no") or "").strip()
                or next((str(c.get("reg_no") or "").strip() for c in matched_cu if str(c.get("reg_no") or "").strip()), "")
                or str(latest_sv.get("reg_no") or "").strip()
                or next((str(s.get("reg_no") or "").strip() for s in matched_sv if str(s.get("reg_no") or "").strip()), "")
                or reg_q
            )
            _real_frame = (
                str(latest_cu.get("frame_no") or "").strip()
                or next((str(c.get("frame_no") or "").strip() for c in matched_cu if str(c.get("frame_no") or "").strip()), "")
                or str(latest_sv.get("frame_no") or "").strip()
                or next((str(s.get("frame_no") or "").strip() for s in matched_sv if str(s.get("frame_no") or "").strip()), "")
            )
            _real_model = (
                str(latest_cu.get("model") or "").strip()
                or next((str(c.get("model") or "").strip() for c in matched_cu if str(c.get("model") or "").strip()), "")
                or str(latest_sv.get("model") or "").strip()
                or next((str(s.get("model") or "").strip() for s in matched_sv if str(s.get("model") or "").strip()), "")
            )
            if _real_frame and not _real_model:
                _vs_mod = conn.execute(
                    "SELECT model_family, model_color FROM vehicle_sales WHERE UPPER(TRIM(frame_no)) = ? LIMIT 1",
                    (clean_vehicle_id(_real_frame).upper(),),
                ).fetchone()
                if _vs_mod:
                    _real_model = str(_vs_mod["model_family"] or _vs_mod["model_color"] or "").strip()
            _real_mobile = (
                str(latest_cu.get("mobile_1") or "").strip()
                or next((str(c.get("mobile_1") or "").strip() for c in matched_cu if str(c.get("mobile_1") or "").strip()), "")
                or str(latest_sv.get("mobile") or "").strip()
                or next((str(s.get("mobile") or "").strip() for s in matched_sv if str(s.get("mobile") or "").strip()), "")
            )

            return jsonify({
                "status": "success",
                "vehicle": {
                    "reg_no": _real_reg,
                    "frame_no": _real_frame,
                    "customer_name": str(latest_cu.get("customer_name") or latest_sv.get("customer_name") or "N/A"),
                    "model": _real_model,
                    "sale_date": eff_sale_date,
                    "mobile": _real_mobile,
                    "service_category": get_service_category(latest_cu.get("service_type") or latest_sv.get("service_type")),
                },
                "summary": {
                    "trend_tag": trend_tag,
                    "trend_reason": trend_reason,
                    "sale_date": eff_sale_date,
                    "visits_1y": len(visits_1y),
                    "total_visits": len(matched_sv),
                    "followup_cycles_count": len(matched_cu),
                    "total_followup_attempts": max(total_followup_attempts, len(fal_rows)),
                    "last_service_date": last_svc_date,
                    "last_service_km": last_svc_km,
                    "last_service_type": last_svc_type,
                    "last_intake_date": last_intake_date,
                    "last_intake_datetime": last_intake_dt,
                    "last_delivery_date": last_del_date,
                    "last_delivery_datetime": last_del_dt,
                    "last_delivery_time": last_del_time,
                    "last_workshop_tat": last_workshop_tat,
                    "days_since_last": days_since_last,
                    "days_since_delivery": days_since_delivery,
                    "avg_interval_days": avg_interval,
                    "previous_cces": prev_cces,
                },
                "service_visits": matched_sv,
                "followup_history": followup_timeline,
                "activity_logs": fal_rows,
            })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==============================================================================
# 1:00 PM MID-DAY PENDING REPORT (UPLOADER -> SUPER ADMIN & ADMIN WHATSAPP)
# ==============================================================================

@followup_bp.route("/api/reports/midday_pending", methods=["GET"])
def api_midday_pending_report():
    """Return 1:00 PM & 7:00 PM Today's Due / Done / Pending Follow-up Summary by CCE & Work Type."""
    target_date = normalize_date_iso(str(request.args.get("date") or "").strip()) or today_ist_date().strftime("%Y-%m-%d")
    report_slot = str(request.args.get("slot") or "1pm").strip().lower()
    if report_slot not in ("1pm", "7pm"):
        report_slot = "1pm"
    slot_title = "7:00 PM END-OF-DAY" if report_slot == "7pm" else "1:00 PM MID-DAY"

    init_db()
    try:
        with db_session() as conn:
            cust_rows = conn.execute("SELECT * FROM customers").fetchall()
            log_rows = conn.execute(
                """
                SELECT DISTINCT customer_id, cce_name
                FROM followup_activity_logs
                WHERE event_date = ?
                  AND LOWER(COALESCE(actor_role, '')) != 'system'
                  AND LOWER(COALESCE(action_type, '')) NOT IN ('promote_90d_deferred', 'service_done_sync', 'hold_90d_auto_sync', 'cherry_pick_blocked')
                """,
                (target_date,),
            ).fetchall()
            touched_ids_today = {r["customer_id"] for r in log_rows if r["customer_id"] is not None}

            cce_rows = conn.execute("SELECT name, followup_type, branch, COALESCE(NULLIF(official_mobile, ''), mobile) AS mobile FROM cces ORDER BY id ASC").fetchall()
            admin_rows = conn.execute("SELECT name, COALESCE(NULLIF(official_mobile, ''), mobile) AS mobile, permissions_json FROM admins ORDER BY id ASC").fetchall()
            sa_rows = conn.execute("SELECT name, COALESCE(NULLIF(official_mobile, ''), personal_mobile) AS personal_mobile, category FROM super_admin ORDER BY id ASC").fetchall()

            stats = {}
            for cr in cce_rows:
                nm = str(cr["name"] or "").strip()
                if nm:
                    stats[nm] = {
                        "cce_name": nm,
                        "followup_type": str(cr["followup_type"] or ""),
                        "branch": str(cr["branch"] or ""),
                        "today_works_total": 0,
                        "completed_today": 0,
                        "pending_total": 0,
                        "fresh_today": 0,
                        "pending_callback": 0,
                        "pending_in_followup": 0,
                        "pending_appointment": 0,
                        "pending_reschedule": 0,
                        "done_callback": 0,
                        "done_in_followup": 0,
                        "done_appointment": 0,
                        "done_reschedule": 0,
                    }

            def _ensure_cce(nm):
                k = nm or "Unassigned"
                if k not in stats:
                    stats[k] = {
                        "cce_name": k,
                        "followup_type": "-",
                        "branch": "-",
                        "today_works_total": 0,
                        "completed_today": 0,
                        "pending_total": 0,
                        "fresh_today": 0,
                        "pending_callback": 0,
                        "pending_in_followup": 0,
                        "pending_appointment": 0,
                        "pending_reschedule": 0,
                        "done_callback": 0,
                        "done_in_followup": 0,
                        "done_appointment": 0,
                        "done_reschedule": 0,
                    }
                return stats[k]

            act_cols = (
                "f1_date", "f2_actual", "f3_actual",
                "cb1_actual", "cb2_actual", "cb3_actual",
                "appointment_calling_date", "resched_1_calling_date",
            )
            cat_totals = {
                "callback": {"label": "Call Back", "due": 0, "done": 0, "pending": 0},
                "in_followup": {"label": "In Follow-up (2nd/3rd/Retry)", "due": 0, "done": 0, "pending": 0},
                "appointment": {"label": "Appointment", "due": 0, "done": 0, "pending": 0},
                "reschedule": {"label": "Appointment Reschedule / Re-entry", "due": 0, "done": 0, "pending": 0},
            }

            sv_latest_md = build_sv_latest_date_map(conn)
            today_dt_md = datetime.now().date()
            for r in cust_rows:
                st_low = str(r["current_status"] or "").strip().lower()
                is_h90, _, _ = is_customer_within_90d_hold(r, sv_latest_map=sv_latest_md, today_date=today_dt_md)
                if is_h90:
                    continue
                if any(tok in st_low for tok in ("service done", "blacklisted", "vehicle sold", "dropped", "cancel", "skipped", "dissatisfied", "other dealer")):
                    cce_nm = str(r["cce_name"] or "").strip() or "Unassigned"
                    touched_today = (r["id"] in touched_ids_today) or any(
                        normalize_date_iso(r[col]) == target_date for col in act_cols
                    )
                    if touched_today and cce_nm.lower() != "unassigned":
                        # Check if it had a prior due date <= target_date; if not, it is a Today Fresh Follow-up!
                        had_prior_due = any(
                            (normalize_date_iso(r[dcol]) and normalize_date_iso(r[dcol]) <= target_date)
                            for dcol in ("f2_due", "f3_due", "cb1_date", "cb2_date", "cb3_date", "resched_1_date", "resched_2_date", "reentry_due_date", "appointment_date")
                        )
                        entry = _ensure_cce(cce_nm)
                        if had_prior_due:
                            entry["completed_today"] += 1
                            entry["today_works_total"] += 1
                            entry["done_in_followup"] += 1
                            cat_totals["in_followup"]["due"] += 1
                            cat_totals["in_followup"]["done"] += 1
                        else:
                            entry["fresh_today"] = entry.get("fresh_today", 0) + 1
                    continue

                cce_nm = str(r["cce_name"] or "").strip() or "Unassigned"
                if cce_nm.lower() == "unassigned" or not cce_nm:
                    continue
                touched_today = (r["id"] in touched_ids_today) or any(
                    normalize_date_iso(r[col]) == target_date for col in act_cols
                )

                f2_d = normalize_date_iso(r["f2_due"])
                f3_d = normalize_date_iso(r["f3_due"])
                cb1_d = normalize_date_iso(r["cb1_date"])
                cb2_d = normalize_date_iso(r["cb2_date"])
                cb3_d = normalize_date_iso(r["cb3_date"])
                appt_d = normalize_date_iso(r["appointment_date"])
                rs1_d = normalize_date_iso(r["resched_1_date"])
                rs2_d = normalize_date_iso(r["resched_2_date"])
                re_d = normalize_date_iso(r["reentry_due_date"])

                # Strictly Today Due works (prior day follow-ups scheduled for today/overdue — NEVER bulk Follow-up Not Started!)
                work_cat = None
                if (cb1_d and cb1_d <= target_date and not str(r["cb1_status"] or "").strip()) or (
                    cb2_d and cb2_d <= target_date and not str(r["cb2_status"] or "").strip()
                ) or (cb3_d and cb3_d <= target_date and not str(r["cb3_status"] or "").strip()):
                    work_cat = "callback"
                elif (f2_d and f2_d <= target_date and not str(r["f2_status"] or "").strip()) or (
                    f3_d and f3_d <= target_date and not str(r["f3_status"] or "").strip()
                ):
                    work_cat = "in_followup"
                elif (rs1_d and rs1_d <= target_date) or (rs2_d and rs2_d <= target_date) or (re_d and re_d <= target_date):
                    work_cat = "reschedule"
                elif appt_d and appt_d <= target_date:
                    work_cat = "appointment"
                elif "call back" in st_low and (cb1_d == target_date or cb2_d == target_date or cb3_d == target_date):
                    work_cat = "callback"
                elif any(tok in st_low for tok in ("follow-up due", "not reachable", "switch off", "rnr", "ringing", "cut the call", "incoming call cut")) and not touched_today:
                    work_cat = "in_followup"
                else:
                    # 1st Free Service 7-Day Advance (Message Due) & Next-Day 1st Call Follow-up
                    svc_low = str(r["service_type"] or "").strip().lower()
                    is_1st_free = ("first" in svc_low or "1st" in svc_low) and ("free" in svc_low or "periodic" in svc_low)
                    due_iso_r = normalize_date_iso(r["service_due_date"])
                    msg_sent_iso = normalize_date_iso(r["first_msg_sent_date"]) if "first_msg_sent_date" in r.keys() else ""
                    adv7_cutoff = (today_dt_md + timedelta(days=7)).strftime("%Y-%m-%d")
                    if is_1st_free and not has_followup_started(dict(r)):
                        if not msg_sent_iso and due_iso_r and due_iso_r <= adv7_cutoff:
                            work_cat = "in_followup"
                        elif msg_sent_iso and msg_sent_iso < target_date:
                            work_cat = "in_followup"

                entry = _ensure_cce(cce_nm)
                if work_cat and touched_today:
                    entry["completed_today"] += 1
                    entry["today_works_total"] += 1
                    entry[f"done_{work_cat}"] += 1
                    cat_totals[work_cat]["due"] += 1
                    cat_totals[work_cat]["done"] += 1
                elif work_cat:
                    entry["today_works_total"] += 1
                    entry["pending_total"] += 1
                    entry[f"pending_{work_cat}"] += 1
                    cat_totals[work_cat]["due"] += 1
                    cat_totals[work_cat]["pending"] += 1
                elif touched_today:
                    entry["fresh_today"] = entry.get("fresh_today", 0) + 1

            cce_list = sorted(stats.values(), key=lambda x: (-x["pending_total"], -x.get("fresh_today", 0), x["cce_name"].lower()))
            total_due_all = sum(c["today_works_total"] for c in cce_list)
            total_done_all = sum(c["completed_today"] for c in cce_list)
            total_pending_all = sum(c["pending_total"] for c in cce_list)
            total_fresh_all = sum(c.get("fresh_today", 0) for c in cce_list)

            from db import get_dealer_branding
            _dlr_shw = get_dealer_branding().get("showroom_name") or "Shri Murugesan Motor LLP"
            lines = [
                f"🕐 *{slot_title} PENDING FOLLOW-UP REPORT ({target_date})*",
                f"{_dlr_shw} | Due: *{total_due_all}* | Done: *{total_done_all}* | Pending: *{total_pending_all}* | Today Fresh: *{total_fresh_all}*",
                "",
            ]
            for c in cce_list:
                if c["today_works_total"] == 0 and c["pending_total"] == 0 and c.get("fresh_today", 0) == 0:
                    continue
                types_parts = []
                if c["pending_callback"]:
                    types_parts.append(f"Call Back: {c['pending_callback']}")
                if c["pending_in_followup"]:
                    types_parts.append(f"In Follow-up: {c['pending_in_followup']}")
                if c["pending_appointment"]:
                    types_parts.append(f"Appt: {c['pending_appointment']}")
                if c["pending_reschedule"]:
                    types_parts.append(f"Resched: {c['pending_reschedule']}")
                type_detail = ", ".join(types_parts) if types_parts else "All Done ✅"
                lines.append(
                    f"• *{c['cce_name']}* ({c['followup_type']}): Due {c['today_works_total']} | Done {c['completed_today']} | *Pending: {c['pending_total']}* | Fresh Today: {c.get('fresh_today', 0)} [{type_detail}]"
                )
            lines.append(
                "\nதயவுசெய்து இரவு 7:00 மணிக்குள் விடுபட்ட ஃபாலோ-அப்களை முடிக்கவும்."
                if report_slot == "7pm"
                else "\nதயவுசெய்து மதியம் 1:00 மணிக்குள் விடுபட்ட ஃபாலோ-அப்களை முடிக்கவும்."
            )
            wa_message = "\n".join(lines)

            recipients = []
            seen_sa_mobs = set()
            for idx_sa, sr in enumerate(sa_rows):
                sa_mob = clean_mobile_str(sr["personal_mobile"]) or (SUPER_ADMIN_WHATSAPP if idx_sa == 0 else "")
                sa_nm = str(sr["name"] or "Super Admin").strip()
                if sa_mob and sa_mob not in seen_sa_mobs:
                    seen_sa_mobs.add(sa_mob)
                    recipients.append({
                        "role": "super_admin",
                        "name": sa_nm,
                        "category": str(sr["category"] or "Owner") if "category" in sr.keys() else "Owner",
                        "mobile": sa_mob,
                        "whatsapp_url": f"https://wa.me/91{sa_mob[-10:]}?text={quote(wa_message)}",
                    })
            if not recipients:
                recipients.append({
                    "role": "super_admin",
                    "name": "Super Admin",
                    "category": "Owner",
                    "mobile": SUPER_ADMIN_WHATSAPP,
                    "whatsapp_url": f"https://wa.me/91{SUPER_ADMIN_WHATSAPP}?text={quote(wa_message)}",
                })
            for adm in admin_rows:
                am = clean_mobile_str(adm["mobile"])
                perms = parse_permissions_list(adm["permissions_json"]) if "permissions_json" in adm.keys() else []
                if am and ("view_pending_1pm_7pm" in perms or "all" in perms):
                    recipients.append({
                        "role": "admin",
                        "name": str(adm["name"] or "Admin").strip(),
                        "mobile": am,
                        "whatsapp_url": f"https://wa.me/91{am[-10:]}?text={quote(wa_message)}",
                    })

        return jsonify({
            "status": "success",
            "date": target_date,
            "slot": report_slot,
            "total_due_today": total_due_all,
            "total_completed_today": total_done_all,
            "total_pending_today": total_pending_all,
            "fresh_today_total": total_fresh_all,
            "category_totals": list(cat_totals.values()),
            "cce_rows": cce_list,
            "whatsapp_message": wa_message,
            "recipients": recipients,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==============================================================================
# CCE-TO-CCE / ADMIN / ADVISOR INTERNAL MESSAGING + SUPER ADMIN AUDIT LOG
# ==============================================================================

@followup_bp.route("/api/messages/recipients", methods=["GET"])
def api_messages_recipients():
    """Return categorized message recipients (CCEs, Admins, Advisors, Super Admins)."""
    init_db()
    with db_session() as conn:
        cces = [{"name": str(r["name"]).strip(), "role": "cce"} for r in conn.execute("SELECT name FROM cces WHERE COALESCE(is_left, 0) = 0 ORDER BY name ASC").fetchall() if str(r["name"] or "").strip()]
        admins = [{"name": str(r["name"]).strip(), "role": "admin"} for r in conn.execute("SELECT name FROM admins ORDER BY name ASC").fetchall() if str(r["name"] or "").strip()]
        advisors = [{"name": str(r["name"]).strip(), "role": "advisor"} for r in conn.execute("SELECT name FROM advisors WHERE LOWER(COALESCE(status, 'Active')) != 'inactive' ORDER BY name ASC").fetchall() if str(r["name"] or "").strip()]
        sas = [{"name": str(r["name"]).strip(), "role": "super_admin"} for r in conn.execute("SELECT name FROM super_admin ORDER BY id ASC").fetchall() if str(r["name"] or "").strip()]
    return jsonify({
        "status": "success",
        "cces": cces,
        "admins": admins,
        "advisors": advisors,
        "super_admins": sas,
    })


@followup_bp.route("/api/messages/inbox", methods=["GET"])
def api_messages_inbox():
    user_name = str(request.args.get("user_name") or "").strip()
    role = str(request.args.get("role") or "").strip().lower()
    if not user_name:
        return jsonify({"status": "success", "inbox": [], "sent": [], "dismissed_notifications": []})

    init_db()
    try:
        with db_session() as conn:
            u_low = user_name.lower()
            inbox_rows = conn.execute(
                """
                SELECT * FROM portal_messages
                WHERE deleted_by_recipient = 0
                  AND (LOWER(TRIM(recipient_name)) = ? OR UPPER(TRIM(recipient_name)) = 'ALL')
                ORDER BY id DESC LIMIT 100
                """,
                (u_low,),
            ).fetchall()

            sent_rows = conn.execute(
                """
                SELECT * FROM portal_messages
                WHERE deleted_by_sender = 0 AND LOWER(TRIM(sender_name)) = ?
                ORDER BY id DESC LIMIT 80
                """,
                (u_low,),
            ).fetchall()

            dis_rows = conn.execute(
                "SELECT notif_key FROM dismissed_notifications WHERE LOWER(TRIM(user_key)) = ?",
                (u_low,),
            ).fetchall()

        return jsonify({
            "status": "success",
            "inbox": [dict(r) for r in inbox_rows],
            "sent": [dict(r) for r in sent_rows],
            "dismissed_notifications": [r["notif_key"] for r in dis_rows],
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/messages/send", methods=["POST"])
def api_messages_send():
    data = request.get_json() or {}
    sender_name = str(data.get("sender_name") or "").strip()
    sender_role = str(data.get("sender_role") or "cce").strip().lower()
    recipient_name = str(data.get("recipient_name") or "").strip()
    recipient_role = str(data.get("recipient_role") or "cce").strip().lower()
    customer_id = data.get("customer_id")
    vehicle_no = str(data.get("vehicle_no") or "").strip().upper()
    message_type = str(data.get("message_type") or "general").strip()
    message_text = str(data.get("message_text") or "").strip()
    transfer_owner = bool(data.get("transfer_owner", False))

    if not sender_name or not recipient_name or not message_text:
        return jsonify({"status": "error", "message": "Sender, Recipient, and Message text are required!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as conn:
            cur = conn.execute(
                """
                INSERT INTO portal_messages (
                    sender_name, sender_role, recipient_name, recipient_role, customer_id,
                    vehicle_no, message_type, message_text, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sender_name, sender_role, recipient_name, recipient_role, customer_id, vehicle_no, message_type, message_text, now_str),
            )
            msg_id = cur.lastrowid

            transferred = False
            if transfer_owner and customer_id and recipient_role == "cce" and recipient_name.upper() != "ALL":
                cce_mob_map = get_cce_mobile_mapping(conn)
                new_mob = cce_mob_map.get(recipient_name.lower(), "")
                cust_row = get_customer_by_ref(conn, customer_id)
                if cust_row:
                    conn.execute(
                        "UPDATE customers SET cce_name = ?, cce_mobile = COALESCE(NULLIF(?, ''), cce_mobile), updated_at = ? WHERE id = ?",
                        (recipient_name, new_mob, now_str, cust_row["id"]),
                    )
                    log_followup_transition(
                        conn,
                        cust_row,
                        action_type="cce_handoff_transfer",
                        actor_name=sender_name,
                        actor_role=sender_role,
                        updates_applied={"cce_name": recipient_name},
                        notes=f"Transferred from {sender_name} to {recipient_name}: {message_text}",
                    )
                    transferred = True

        return jsonify({
            "status": "success",
            "message_id": msg_id,
            "transferred": transferred,
            "message": f"Message sent to {recipient_name} ({recipient_role.upper()})!" + (" (Customer follow-up transferred)" if transferred else ""),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/messages/delete", methods=["POST"])
def api_messages_delete():
    """Staff soft-delete ONLY: hides from sender/recipient inbox while preserving Super Admin audit log."""
    data = request.get_json() or {}
    msg_id = data.get("message_id")
    box = str(data.get("box") or "inbox").strip().lower()
    if not msg_id:
        return jsonify({"status": "error", "message": "message_id is required!"}), 400

    init_db()
    try:
        with db_session() as conn:
            if box == "sent":
                conn.execute("UPDATE portal_messages SET deleted_by_sender = 1 WHERE id = ?", (msg_id,))
            else:
                conn.execute("UPDATE portal_messages SET deleted_by_recipient = 1, is_read = 1 WHERE id = ?", (msg_id,))
        return jsonify({"status": "success", "message": "Message removed from your inbox (Audit log preserved for Super Admin)!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/admin/messages_audit", methods=["GET"])
def api_admin_messages_audit():
    """Super Admin exclusive audit log across CCE -> CCE, CCE -> Admin, CCE -> Advisor flows."""
    role = str(request.args.get("role") or request.headers.get("X-User-Role") or "").strip().lower()
    if role != "super_admin":
        return jsonify({"status": "error", "message": "Super Admin access required!"}), 403
    flow = str(request.args.get("flow") or "").strip().lower()

    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM portal_messages ORDER BY id DESC LIMIT 300").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                r_role = str(d.get("recipient_role") or "cce").strip().lower()
                s_role = str(d.get("sender_role") or "cce").strip().lower()
                flow_tag = f"{s_role}_to_{r_role}"
                if flow and flow != "all" and flow != flow_tag:
                    continue
                d["flow_tag"] = flow_tag
                out.append(d)
        return jsonify({"status": "success", "messages": out})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/admin/messages_audit_delete", methods=["POST"])
def api_admin_messages_audit_delete():
    """Only Super Admin may permanently delete internal messages from audit log."""
    data = request.get_json() or {}
    role = str(data.get("role") or request.headers.get("X-User-Role") or "").strip().lower()
    if role != "super_admin":
        return jsonify({"status": "error", "message": "Only Super Admin can permanently delete messages!"}), 403
    msg_id = data.get("message_id")
    clear_all = bool(data.get("clear_all", False))
    init_db()
    with db_session() as conn:
        if clear_all:
            conn.execute("DELETE FROM portal_messages")
        elif msg_id:
            conn.execute("DELETE FROM portal_messages WHERE id = ?", (msg_id,))
        else:
            return jsonify({"status": "error", "message": "Provide message_id or clear_all=True!"}), 400
    return jsonify({"status": "success", "message": "Permanently deleted from audit log!"})


@followup_bp.route("/api/notifications/dismiss", methods=["POST"])
def api_notifications_dismiss():
    data = request.get_json() or {}
    user_key = str(data.get("user_key") or "").strip().lower()
    notif_keys = data.get("notif_keys") or ([data.get("notif_key")] if data.get("notif_key") else [])
    if not user_key or not notif_keys:
        return jsonify({"status": "error", "message": "user_key and notif_key are required!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as conn:
            for nk in notif_keys:
                s = str(nk or "").strip()
                if s:
                    conn.execute(
                        """
                        INSERT INTO dismissed_notifications (user_key, notif_key, dismissed_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(user_key, notif_key) DO UPDATE SET dismissed_at = excluded.dismissed_at
                        """,
                        (user_key, s, now_str),
                    )
        return jsonify({"status": "success", "dismissed_count": len(notif_keys)})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==============================================================================
# S605 COMPREHENSIVE ANALYTICS, LIVE CCE TICKER, ADVISOR PSF CARDS & BLACKLIST AUDIT
# ==============================================================================

def _parse_any_dt_safe(s):
    v = re.sub(r"\s+", " ", str(s or "").strip())
    if not v or v.lower() in {"nan", "none", "nat"}:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
        "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
        "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M",
        "%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M",
        "%d %b %Y %H:%M:%S", "%d %b %Y %H:%M",
        "%d-%b-%y %H:%M:%S", "%d-%b-%y %H:%M",
        "%d %b %y %H:%M:%S", "%d %b %y %H:%M",
        "%Y-%m-%d %I:%M:%S %p", "%Y-%m-%d %I:%M %p",
        "%d-%m-%Y %I:%M:%S %p", "%d-%m-%Y %I:%M %p",
        "%d-%b-%Y %I:%M:%S %p", "%d-%b-%Y %I:%M %p",
        "%d %b %Y %I:%M:%S %p", "%d %b %Y %I:%M %p",
        "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y",
    ):
        try:
            return datetime.strptime(v[:25], fmt)
        except Exception:
            pass
    d = parse_date_obj(v)
    return datetime(d.year, d.month, d.day) if d else None


def _parse_dt_with_time(s):
    """Parse datetime ONLY if an explicit time (HH:MM) is present; return None for date-only values."""
    v = re.sub(r"\s+", " ", str(s or "").strip())
    if not v or not re.search(r"\d{1,2}:\d{2}", v):
        return None
    dt = _parse_any_dt_safe(v)
    return dt


_S605_ANALYTICS_CACHE = {}
_S605_ANALYTICS_TTL = 30.0


def invalidate_analytics_cache():
    """Clear S605 analytics and MD dashboard caches after data uploads or edits."""
    _S605_ANALYTICS_CACHE.clear()
    try:
        from md_dashboard import invalidate_md_dashboard_cache
        invalidate_md_dashboard_cache()
    except Exception:
        pass


@followup_bp.route("/api/reports/s605_analytics", methods=["GET"])
def api_s605_analytics_report():
    """
    Comprehensive S604/S605 Analytics: Same-Day Delivery %, AMC vs Non-AMC Billing/Discount,
    Appointment Punctuality, P&D On-Time/Advance/Late & TAT, Cross-Branch Serviced,
    Date/Time-wise Job Cards, Advisor JC Making, Same-Date Appointment Done,
    Branch/JobType/Advisor/Technician/CCE Revenue (Admin/SA only), and Self-Analysis.
    """
    from_date = normalize_date_iso(str(request.args.get("from_date") or "").strip())
    to_date = normalize_date_iso(str(request.args.get("to_date") or "").strip())
    branch_filter = str(request.args.get("branch") or "").strip()
    role_req = str(request.args.get("role") or "").strip().lower()
    staff_filter = str(request.args.get("staff_name") or "").strip().lower()
    time_slot = str(request.args.get("time_slot") or "all").strip().lower()
    from db import get_active_dealer_code
    cache_key = (get_active_dealer_code(), from_date, to_date, branch_filter, role_req, staff_filter, time_slot)
    import time as _t_cache
    now_mono = _t_cache.monotonic()
    cached_ent = _S605_ANALYTICS_CACHE.get(cache_key)
    if cached_ent and (now_mono - cached_ent[0]) < _S605_ANALYTICS_TTL:
        return jsonify(cached_ent[1])

    def _match_time_slot(dt_obj):
        if not dt_obj or time_slot in ("", "all"):
            return True
        hr = dt_obj.hour
        if time_slot == "morning":
            return hr < 12
        if time_slot == "afternoon":
            return 12 <= hr < 16
        if time_slot == "evening":
            return hr >= 16
        return True

    init_db()
    try:
        with db_session() as conn:
            def _build_canon_map(tbl_name):
                cmap = {}
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl_name})").fetchall()}
                sel_sql = f"SELECT name, dms_aliases FROM {tbl_name} ORDER BY id ASC" if "dms_aliases" in cols else f"SELECT name, '' AS dms_aliases FROM {tbl_name} ORDER BY id ASC"
                for mr in conn.execute(sel_sql).fetchall():
                    canon = str(mr["name"] or "").strip()
                    if not canon:
                        continue
                    cmap[canon.lower()] = canon
                    alnum_c = re.sub(r"[^a-z0-9]+", "", canon.lower())
                    if alnum_c:
                        cmap.setdefault(alnum_c, canon)
                    for al in str(mr["dms_aliases"] or "").split(","):
                        als = al.strip()
                        if als:
                            cmap[als.lower()] = canon
                            alnum_a = re.sub(r"[^a-z0-9]+", "", als.lower())
                            if alnum_a:
                                cmap.setdefault(alnum_a, canon)
                return cmap

            adv_canon_map = _build_canon_map("advisors")
            tech_canon_map = _build_canon_map("technicians")
            cce_canon_map = _build_canon_map("cces")

            def _canon_staff(raw_nm, cmap, fallback="Unassigned"):
                s = re.sub(r"\s+", " ", str(raw_nm or "").strip())
                if not s:
                    return fallback
                low = s.lower()
                if low == "unassigned":
                    return fallback
                if low in cmap:
                    return cmap[low]
                alnum = re.sub(r"[^a-z0-9]+", "", low)
                if alnum and alnum in cmap:
                    return cmap[alnum]
                cmap[low] = s
                if alnum:
                    cmap[alnum] = s
                return s

            s604_rows = conn.execute(
                """
                SELECT jc_no, inflow_date, job_card_date, jc_closed_time, delivery_date, veh_in_time, veh_out_time,
                       service_type, reg_no, frame_no, is_pdi, jc_status, has_s604, has_s605, COALESCE(has_s904, 0) AS has_s904,
                       sheet_type, advisor_name, technician_name, resolved_branch, branch
                FROM service_vehicles
                WHERE COALESCE(has_s604, 0) = 1 OR COALESCE(has_s904, 0) = 1 OR sheet_type IN ('S604', 'S904')
                """
            ).fetchall()
            # Pre-map S605 technician_name by JC no & reg_no as fallback when S604 lacks mechanic name
            _s605_tech_by_jc = {}
            for _tr_fb in conn.execute(
                "SELECT jc_no, technician_name FROM service_vehicles WHERE (COALESCE(has_s605, 0) = 1 OR sheet_type = 'S605') AND TRIM(COALESCE(technician_name, '')) != ''"
            ).fetchall():
                _jck = str(_tr_fb["jc_no"] or "").strip().upper()
                if _jck and _jck not in _s605_tech_by_jc:
                    _s605_tech_by_jc[_jck] = str(_tr_fb["technician_name"] or "").strip()
            inflow_by_date = {}
            inflow_by_branch = {}
            total_inflow = 0
            same_day_total = same_day_hit = 0
            same_day_by_adv = {}
            same_day_by_tech = {}
            from db import get_dealer_default_branch
            _def_br_s605, _has_brs_s605 = get_dealer_default_branch(conn)
            br_filter_norm = (normalize_branch_label(branch_filter) if branch_filter else "") if _has_brs_s605 else ""
            for r in s604_rows:
                jstat_l = str(r["jc_status"] or "").lower()
                if r["is_pdi"] or "pdi" in str(r["service_type"] or "").lower() or "cancel" in jstat_l or "pending" in jstat_l or "online" in jstat_l:
                    continue
                d_iso = normalize_date_iso(r["inflow_date"] or r["job_card_date"])
                eff_br = resolve_branch_by_jc_or_staff(conn, r["jc_no"], "advisor", r["advisor_name"], d_iso, fallback_branch=r["resolved_branch"] or r["branch"] or "") or _def_br_s605
                if br_filter_norm and eff_br.lower() != br_filter_norm.lower():
                    continue
                if from_date and d_iso and d_iso < from_date:
                    continue
                if to_date and d_iso and d_iso > to_date:
                    continue
                inflow_by_date[d_iso or "Unknown"] = inflow_by_date.get(d_iso or "Unknown", 0) + 1
                inflow_by_branch[eff_br] = inflow_by_branch.get(eff_br, 0) + 1
                total_inflow += 1

                adv_604 = _canon_staff(r["advisor_name"], adv_canon_map)
                if not staff_filter or staff_filter in adv_604.lower():
                    same_day_total += 1
                    adv_sd = same_day_by_adv.setdefault(adv_604, {"advisor": adv_604, "total": 0, "same_day": 0, "delivered": 0, "not_delivered": 0})
                    adv_sd["total"] += 1
                    jc_d_604 = normalize_date_iso(r["job_card_date"] or r["inflow_date"])
                    del_d_604 = normalize_date_iso(r["jc_closed_time"] or r["delivery_date"] or r["veh_out_time"])
                    vin_604 = _parse_any_dt_safe(r["veh_in_time"])
                    vout_604 = _parse_any_dt_safe(r["jc_closed_time"]) or _parse_any_dt_safe(r["veh_out_time"])
                    is_sd_hit = bool(r["has_s605"]) and (
                        (vin_604 and vout_604 and vin_604.date() == vout_604.date())
                        or (jc_d_604 and del_d_604 and del_d_604 == jc_d_604)
                    )
                    if is_sd_hit:
                        same_day_hit += 1
                        adv_sd["same_day"] += 1
                        adv_sd["delivered"] += 1
                    else:
                        adv_sd["not_delivered"] += 1

                _jc_k_fb = str(r["jc_no"] or "").strip().upper()
                _raw_t604 = str(r["technician_name"] or "").strip() or _s605_tech_by_jc.get(_jc_k_fb, "")
                tech_604 = _canon_staff(_raw_t604, tech_canon_map)
                if not staff_filter or staff_filter in tech_604.lower():
                    t_sd = same_day_by_tech.setdefault(tech_604, {
                        "technician": tech_604, "total": 0, "same_day": 0, "later_delivered": 0, "not_delivered": 0
                    })
                    t_sd["total"] += 1
                    jc_d_t = normalize_date_iso(r["job_card_date"] or r["inflow_date"])
                    del_d_t = normalize_date_iso(r["jc_closed_time"] or r["delivery_date"] or r["veh_out_time"])
                    vin_t = _parse_any_dt_safe(r["veh_in_time"])
                    vout_t = _parse_any_dt_safe(r["jc_closed_time"]) or _parse_any_dt_safe(r["veh_out_time"])
                    _is_t_sd = bool(r["has_s605"]) and (
                        (vin_t and vout_t and vin_t.date() == vout_t.date())
                        or (jc_d_t and del_d_t and del_d_t == jc_d_t)
                    )
                    if _is_t_sd:
                        t_sd["same_day"] += 1
                    elif bool(r["has_s605"]):
                        t_sd["later_delivered"] += 1
                    else:
                        t_sd["not_delivered"] += 1

            s605_rows = conn.execute(
                "SELECT * FROM service_vehicles WHERE COALESCE(has_s605, 0) = 1 OR sheet_type = 'S605'"
            ).fetchall()
            amc_stats = {
                "AMC": {"count": 0, "parts": 0.0, "labour": 0.0, "total": 0.0, "parts_disc": 0.0, "labour_disc": 0.0, "header_disc": 0.0},
                "Non-AMC": {"count": 0, "parts": 0.0, "labour": 0.0, "total": 0.0, "parts_disc": 0.0, "labour_disc": 0.0, "header_disc": 0.0},
            }
            punctuality = {"on_time": 0, "late": 0, "no_appointment": 0}
            branch_rev = {}
            job_type_rev = {}
            advisor_rev = {}
            tech_rev = {}
            service_mode_counts = {}
            conv_mode_counts = {}
            missing_sale_date = 0
            missing_mobile = 0

            # Hourly Job Card creation & Advisor Job Card making
            jc_hourly_map = {}
            advisor_jc_map = {}
            sv_by_reg_in = {}
            sv_dates_by_reg = {}

            for r in s605_rows:
                if r["is_pdi"] or "pdi" in str(r["service_type"] or "").lower():
                    continue
                jc_iso = normalize_date_iso(r["job_card_date"])
                if from_date and jc_iso and jc_iso < from_date:
                    continue
                if to_date and jc_iso and jc_iso > to_date:
                    continue

                br = resolve_branch_by_jc_or_staff(
                    conn, r["jc_no"], "advisor", r["advisor_name"], jc_iso,
                    fallback_branch=r["resolved_branch"] or r["branch"] or "",
                ) or "Unassigned"
                if br_filter_norm and br.lower() != br_filter_norm.lower():
                    continue

                adv = _canon_staff(r["advisor_name"], adv_canon_map)
                tech = _canon_staff(r["technician_name"], tech_canon_map)
                if staff_filter and staff_filter not in adv.lower() and staff_filter not in tech.lower():
                    continue

                vin_dt = _parse_any_dt_safe(r["veh_in_time"])
                vout_dt = _parse_any_dt_safe(r["jc_closed_time"]) or _parse_any_dt_safe(r["veh_out_time"])
                if not _match_time_slot(vin_dt):
                    continue

                jtype = str(r["service_type"] or "Other").strip() or "Other"
                parts = float(r["invoiced_parts"] or 0)
                labour = float(r["invoiced_labour"] or 0)
                tot = float(r["total_bill"] or (parts + labour))
                pdisc = float(r["parts_discount"] or 0)
                ldisc = float(r["labour_disc"] or 0)
                hdisc = float(r["header_disc"] or 0)

                if vin_dt:
                    hr_lbl = f"{vin_dt.hour:02d}:00 - {vin_dt.hour:02d}:59"
                    jc_hourly_map[hr_lbl] = jc_hourly_map.get(hr_lbl, 0) + 1
                    ajc = advisor_jc_map.setdefault(adv, {"advisor": adv, "total_jcs": 0, "morning": 0, "afternoon": 0, "evening": 0})
                    ajc["total_jcs"] += 1
                    if vin_dt.hour < 12:
                        ajc["morning"] += 1
                    elif vin_dt.hour < 16:
                        ajc["afternoon"] += 1
                    else:
                        ajc["evening"] += 1

                rk = clean_vehicle_id(r["reg_no"]).lower()
                if rk:
                    if jc_iso:
                        sv_dates_by_reg.setdefault(rk, set()).add(jc_iso)
                    if vin_dt:
                        sv_by_reg_in.setdefault(rk, []).append((vin_dt, br, adv))

                amc_key = "AMC" if str(r["is_amc"] or "").strip().lower() == "yes" else "Non-AMC"
                amc_stats[amc_key]["count"] += 1
                amc_stats[amc_key]["parts"] = round(amc_stats[amc_key]["parts"] + parts, 2)
                amc_stats[amc_key]["labour"] = round(amc_stats[amc_key]["labour"] + labour, 2)
                amc_stats[amc_key]["total"] = round(amc_stats[amc_key]["total"] + tot, 2)
                amc_stats[amc_key]["parts_disc"] = round(amc_stats[amc_key]["parts_disc"] + pdisc, 2)
                amc_stats[amc_key]["labour_disc"] = round(amc_stats[amc_key]["labour_disc"] + ldisc, 2)
                amc_stats[amc_key]["header_disc"] = round(amc_stats[amc_key]["header_disc"] + hdisc, 2)

                appt_dt = _parse_any_dt_safe(r["appoint_date"])
                if appt_dt and vin_dt:
                    if vin_dt.date() <= appt_dt.date():
                        punctuality["on_time"] += 1
                    else:
                        punctuality["late"] += 1
                else:
                    punctuality["no_appointment"] += 1

                for bucket_map, key_val in ((branch_rev, br), (job_type_rev, jtype), (advisor_rev, adv), (tech_rev, tech)):
                    b = bucket_map.setdefault(key_val, {"name": key_val, "count": 0, "parts": 0.0, "labour": 0.0, "total": 0.0})
                    b["count"] += 1
                    b["parts"] = round(b["parts"] + parts, 2)
                    b["labour"] = round(b["labour"] + labour, 2)
                    b["total"] = round(b["total"] + tot, 2)

                sm = str(r["service_mode"] or "Unknown").strip() or "Unknown"
                cm = str(r["convenience_mode"] or "Unknown").strip() or "Unknown"
                service_mode_counts[sm] = service_mode_counts.get(sm, 0) + 1
                conv_mode_counts[cm] = conv_mode_counts.get(cm, 0) + 1

                if not str(r["sale_date"] or "").strip():
                    missing_sale_date += 1
                if not str(r["customer_mobile_1"] or r["mobile_1"] or r["mobile"] or "").strip():
                    missing_mobile += 1

            # CCE-wise Revenue (STRICTLY ONLY where CCE actually tried at least 1 follow-up!) + Same-Date Appointment Done
            cce_rev = {}
            cross_branch_rows = []
            same_date_appt_done = []
            cust_sd_rows = conn.execute("SELECT * FROM customers").fetchall()
            sv_bill_by_reg = {}
            for r in s605_rows:
                rk = clean_vehicle_id(r["reg_no"]).lower()
                if rk and rk not in sv_bill_by_reg:
                    sv_bill_by_reg[rk] = (float(r["invoiced_parts"] or 0), float(r["invoiced_labour"] or 0), float(r["total_bill"] or 0))

            for cr in cust_sd_rows:
                st_low = str(cr["current_status"] or "").strip().lower()
                appt_iso = normalize_date_iso(cr["appointment_date"])
                act_iso = normalize_date_iso(cr["actual_service_date"])
                rk = clean_vehicle_id(cr["reg_no"]).lower()
                if appt_iso and (
                    (act_iso and act_iso == appt_iso)
                    or (rk and appt_iso in sv_dates_by_reg.get(rk, set()))
                ):
                    if (not from_date or appt_iso >= from_date) and (not to_date or appt_iso <= to_date):
                        same_date_appt_done.append({
                            "reg_no": cr["reg_no"],
                            "customer_name": cr["customer_name"],
                            "appointment_date": appt_iso,
                            "service_date": act_iso or appt_iso,
                            "cce_name": cr["cce_name"],
                            "branch": cr["branch"],
                            "status": cr["current_status"],
                        })

                if "service done" not in st_low:
                    continue
                if str(cr["cross_branch_note"] or "").strip() or "serviced at" in st_low:
                    cross_branch_rows.append({
                        "customer_name": cr["customer_name"],
                        "reg_no": cr["reg_no"],
                        "assigned_branch": cr["branch"],
                        "cce_name": cr["cce_name"],
                        "service_date": cr["actual_service_date"],
                        "status": cr["current_status"],
                        "note": cr["cross_branch_note"],
                    })

                # STRICT CCE GUARD: Never credit CCE revenue unless CCE genuinely attempted at least 1 follow-up!
                if not has_followup_started(cr):
                    continue
                cce_n = _canon_staff(cr["cce_name"], cce_canon_map, fallback="")
                if not cce_n:
                    continue
                p_v, l_v, t_v = sv_bill_by_reg.get(rk, (0.0, 0.0, 0.0))
                cb = cce_rev.setdefault(cce_n, {"name": cce_n, "count": 0, "parts": 0.0, "labour": 0.0, "total": 0.0})
                cb["count"] += 1
                cb["parts"] = round(cb["parts"] + p_v, 2)
                cb["labour"] = round(cb["labour"] + l_v, 2)
                cb["total"] = round(cb["total"] + t_v, 2)

            # P&D On-Time / Advance / Late + Turnaround Verification
            pd_tat_rows = []
            pd_summary = {"pickup_advance": 0, "pickup_on_time": 0, "pickup_late": 0, "drop_advance": 0, "drop_on_time": 0, "drop_late": 0}
            for pr in conn.execute("SELECT * FROM pickup_drop").fetchall():
                p_sched = _parse_any_dt_safe(pr["pickup_req_time"])
                p_act = _parse_any_dt_safe(pr["pickup_verified_time"] or pr["actual_pickup_time"])
                p_cls = ""
                if p_sched and p_act:
                    p_diff = (p_act - p_sched).total_seconds() / 60.0
                    if p_diff < -15:
                        pd_summary["pickup_advance"] += 1
                        p_cls = f"Advance ({abs(int(p_diff))}m)"
                    elif p_diff <= 15:
                        pd_summary["pickup_on_time"] += 1
                        p_cls = "On-Time"
                    else:
                        pd_summary["pickup_late"] += 1
                        p_cls = f"Late (+{int(p_diff)}m)"

                d_sched = _parse_any_dt_safe(pr["drop_req_time"])
                d_act = _parse_any_dt_safe(pr["actual_drop_time"])
                d_cls = ""
                if d_sched and d_act:
                    d_diff = (d_act - d_sched).total_seconds() / 60.0
                    if d_diff < -15:
                        pd_summary["drop_advance"] += 1
                        d_cls = f"Advance ({abs(int(d_diff))}m)"
                    elif d_diff <= 15:
                        pd_summary["drop_on_time"] += 1
                        d_cls = "On-Time"
                    else:
                        pd_summary["drop_late"] += 1
                        d_cls = f"Late (+{int(d_diff)}m)"

                rk = clean_vehicle_id(pr["reg_no"]).lower()
                if rk and p_act and rk in sv_by_reg_in:
                    for vin_dt, br_v, adv_v in sv_by_reg_in[rk]:
                        diff_mins = round((vin_dt - p_act).total_seconds() / 60.0, 1)
                        if -60 <= diff_mins <= 1440:
                            pd_tat_rows.append({
                                "reg_no": pr["reg_no"],
                                "customer_name": pr["customer_name"],
                                "technician": pr["allocated_technician"],
                                "branch": br_v,
                                "pickup_otp_time": pr["pickup_verified_time"] or pr["actual_pickup_time"],
                                "pickup_punctuality": p_cls or "-",
                                "drop_punctuality": d_cls or "-",
                                "veh_in_time": vin_dt.strftime("%Y-%m-%d %H:%M"),
                                "turnaround_mins": diff_mins,
                            })
                            break

            same_day_adv_list = []
            for v in same_day_by_adv.values():
                v["pct"] = round((v["same_day"] * 100.0 / v["total"]), 1) if v["total"] else 0.0
                same_day_adv_list.append(v)
            same_day_adv_list.sort(key=lambda x: (-x["pct"], -x["total"]))

            same_day_tech_list = []
            for v in same_day_by_tech.values():
                v["pct"] = round((v["same_day"] * 100.0 / v["total"]), 1) if v["total"] else 0.0
                same_day_tech_list.append(v)
            same_day_tech_list.sort(key=lambda x: (-x["pct"], -x["total"]))

            # Service Follow-up Complaints vs PSF Complaints (Advisor-wise & Technician-wise)
            def _classify_comp_bucket(status_str, cust_status_str=""):
                s = f"{status_str or ''} {cust_status_str or ''}".strip().lower()
                if "drop" in s or "not visiting" in s or "not interested" in s or "cancel" in s:
                    return "dropped"
                if "escalat" in s or "admin" in s or "review" in s:
                    return "admin_review"
                if "resolv" in s or "clos" in s or "satisf" in s or "complet" in s or "service done" in s:
                    return "closed"
                return "open"

            def _tally_comp(bmap, key_name, bucket):
                k = str(key_name or "Unassigned").strip() or "Unassigned"
                ent = bmap.setdefault(k, {"name": k, "total": 0, "open": 0, "closed": 0, "admin_review": 0, "dropped": 0})
                ent["total"] += 1
                ent[bucket] += 1

            sfu_by_adv, sfu_by_tech = {}, {}
            psf_by_adv, psf_by_tech = {}, {}
            for cr in cust_sd_rows:
                st_l = str(cr["current_status"] or "").strip().lower()
                has_comp = bool(str(cr["customer_complaints"] or "").strip()) or ("dissatisfied" in st_l)
                if not has_comp or str(cr["psf_source"] or "").strip().upper() == "S702":
                    continue
                bkt = _classify_comp_bucket(cr["complaint_status"], cr["current_status"])
                _tally_comp(sfu_by_adv, _canon_staff(cr["prev_service_advisor"], adv_canon_map), bkt)
                _tally_comp(sfu_by_tech, _canon_staff(cr["prev_service_technician"], tech_canon_map), bkt)

            psf_cutoff = get_psf_cutoff_date(conn=conn)
            for pc in conn.execute(
                "SELECT * FROM psf_cards WHERE COALESCE(NULLIF(TRIM(psf_date), ''), TRIM(jc_date), '') >= ?",
                (psf_cutoff,),
            ).fetchall():
                bkt = _classify_comp_bucket(pc["status"])
                _tally_comp(psf_by_adv, _canon_staff(pc["original_advisor"] or pc["advisor_name"], adv_canon_map), bkt)
                _tally_comp(psf_by_tech, _canon_staff(pc["technician_name"], tech_canon_map), bkt)

            resp = {
                "status": "success",
                "s604_inflow": {"total": total_inflow, "by_date": sorted(inflow_by_date.items(), reverse=True)[:31]},
                "job_card_hourly": sorted(jc_hourly_map.items()),
                "advisor_jc_making": sorted(advisor_jc_map.values(), key=lambda x: -x["total_jcs"]),
                "same_day_delivery": {
                    "total_checked": same_day_total,
                    "same_day_count": same_day_hit,
                    "pct": round((same_day_hit * 100.0 / same_day_total), 1) if same_day_total else 0.0,
                    "by_advisor": same_day_adv_list,
                    "by_technician": same_day_tech_list,
                },
                "same_date_appt_done": {"count": len(same_date_appt_done), "rows": same_date_appt_done[:200]},
                "appointment_punctuality": punctuality,
                "pd_punctuality_summary": pd_summary,
                "pd_turnaround": pd_tat_rows[:100],
                "cross_branch_serviced": cross_branch_rows[:200],
                "complaints_report": {
                    "service_followup": {
                        "by_advisor": sorted(sfu_by_adv.values(), key=lambda x: -x["total"]),
                        "by_technician": sorted(sfu_by_tech.values(), key=lambda x: -x["total"]),
                    },
                    "psf": {
                        "by_advisor": sorted(psf_by_adv.values(), key=lambda x: -x["total"]),
                        "by_technician": sorted(psf_by_tech.values(), key=lambda x: -x["total"]),
                    },
                },
                "self_analysis": {
                    "service_modes": service_mode_counts,
                    "convenience_modes": conv_mode_counts,
                    "missing_sale_date": missing_sale_date,
                    "missing_mobile": missing_mobile,
                },
            }

            # --- POINT 5, 6, 7, 8, 9, 10 EXTENDED ANALYTICS ---
            # 1. CCE Productivity (Allocated, Date-wise, Hourly, Tried, Connected, Appt, Conversion, P&D) & Serviced Before Follow-up
            cce_prod = {}
            dropped_reasons = {}
            serviced_before_fu = []
            non_conn_toks = ("not reachable", "switch off", "switched off", "not contactable", "rnr", "ringing", "wrong number")
            today_iso_an = datetime.now().strftime("%Y-%m-%d")
            month_start_an = f"{today_iso_an[:7]}-01"

            for cr in cust_sd_rows:
                cn = _canon_staff(cr["cce_name"], cce_canon_map, fallback="")
                if not cn:
                    continue
                if staff_filter and staff_filter not in cn.lower():
                    continue
                cp = cce_prod.setdefault(cn, {
                    "cce_name": cn, "allocated": 0, "tried": 0, "connected": 0,
                    "not_contactable": 0, "appt_created": 0, "appt_conversion": 0,
                    "pd_created": 0, "pd_conversion": 0, "fresh_today": 0,
                    "labour_rev": 0.0, "spares_rev": 0.0, "total_rev": 0.0,
                })
                cp["allocated"] += 1
                fu_started = has_followup_started(cr)
                f1_iso = normalize_date_iso(cr["f1_date"])
                if f1_iso == today_iso_an:
                    cp["fresh_today"] += 1
                cs_l = str(cr["contacted_status"] or "").strip().lower()
                st_l = str(cr["current_status"] or "").strip().lower()
                if fu_started:
                    cp["tried"] += 1
                    if cs_l and not any(tok in cs_l for tok in non_conn_toks):
                        cp["connected"] += 1
                    elif any(tok in st_l for tok in non_conn_toks):
                        cp["not_contactable"] += 1
                    if str(cr["appointment_date"] or "").strip():
                        cp["appt_created"] += 1
                if str(cr["dropped_reason"] or "").strip():
                    dr_k = str(cr["dropped_reason"]).strip()
                    dropped_reasons[dr_k] = dropped_reasons.get(dr_k, 0) + 1
                if "service done" in st_l:
                    act_d = normalize_date_iso(cr["actual_service_date"])
                    if fu_started and (not f1_iso or not act_d or f1_iso <= act_d):
                        cp["appt_conversion"] += 1
                        rk = clean_vehicle_id(cr["reg_no"]).lower()
                        p_v, l_v, t_v = sv_bill_by_reg.get(rk, (0.0, 0.0, 0.0))
                        cp["spares_rev"] = round(cp["spares_rev"] + p_v, 2)
                        cp["labour_rev"] = round(cp["labour_rev"] + l_v, 2)
                        cp["total_rev"] = round(cp["total_rev"] + t_v, 2)
                    else:
                        serviced_before_fu.append({
                            "reg_no": cr["reg_no"], "customer_name": cr["customer_name"],
                            "cce_name": cn, "service_date": act_d, "status": cr["current_status"],
                        })

            for pr in conn.execute("SELECT customer_id, allocated_technician, pickup_verified_time FROM pickup_drop").fetchall():
                c_match = conn.execute("SELECT cce_name FROM customers WHERE id = ?", (pr["customer_id"],)).fetchone() if pr["customer_id"] else None
                cn = _canon_staff(c_match["cce_name"], cce_canon_map, fallback="") if c_match else ""
                if cn and cn in cce_prod:
                    cce_prod[cn]["pd_created"] += 1
                    if str(pr["pickup_verified_time"] or "").strip():
                        cce_prod[cn]["pd_conversion"] += 1

            if role_req == "cce":
                for cp in cce_prod.values():
                    cp.pop("labour_rev", None)
                    cp.pop("spares_rev", None)
                    cp.pop("total_rev", None)

            # 2. Advisor Hourly Job Card Grid (8-9 AM .. 7-8 PM + Total row) & Job-Type + AMC Split
            hour_slots = [(h, f"{h:02d}-{(h+1):02d}") for h in range(8, 20)]
            adv_hourly_grid = {}
            adv_jt_amc = {}
            tech_prod_map = {}

            def _jt_bucket(raw_st):
                s = str(raw_st or "").lower()
                if "free" in s:
                    return "Free Service"
                if "paid" in s:
                    return "Paid Service"
                if "psf" in s:
                    return "PSF"
                if "accident" in s:
                    return "Accident Work"
                return "Running Repair"

            for r in s605_rows:
                if r["is_pdi"] or "pdi" in str(r["service_type"] or "").lower():
                    continue
                jc_iso = normalize_date_iso(r["job_card_date"])
                if from_date and jc_iso and jc_iso < from_date:
                    continue
                if to_date and jc_iso and jc_iso > to_date:
                    continue
                adv = _canon_staff(r["advisor_name"], adv_canon_map)
                tech = _canon_staff(r["technician_name"], tech_canon_map)
                jb = _jt_bucket(r["service_type"])
                is_amc_yes = str(r["is_amc"] or "").strip().lower() == "yes"
                vin_dt = _parse_any_dt_safe(r["veh_in_time"])

                aj = adv_jt_amc.setdefault(adv, {
                    "advisor": adv, "Free Service": 0, "Paid Service": 0,
                    "Running Repair": 0, "PSF": 0, "Accident Work": 0,
                    "total": 0, "amc": 0, "non_amc": 0,
                })
                aj[jb] += 1
                aj["total"] += 1
                aj["amc" if is_amc_yes else "non_amc"] += 1

                tp = tech_prod_map.setdefault(tech, {
                    "technician": tech, "Free Service": 0, "Paid Service": 0,
                    "Running Repair": 0, "PSF": 0, "Accident Work": 0,
                    "total": 0, "amc": 0, "non_amc": 0, "labour_rev": 0.0, "spares_rev": 0.0,
                })
                tp[jb] += 1
                tp["total"] += 1
                tp["amc" if is_amc_yes else "non_amc"] += 1
                tp["spares_rev"] = round(tp["spares_rev"] + float(r["invoiced_parts"] or 0), 2)
                tp["labour_rev"] = round(tp["labour_rev"] + float(r["invoiced_labour"] or 0), 2)

                if vin_dt and 8 <= vin_dt.hour < 20:
                    hr_row = adv_hourly_grid.setdefault(adv, {"advisor": adv, **{lbl: 0 for _, lbl in hour_slots}, "total": 0})
                    lbl = f"{vin_dt.hour:02d}-{(vin_dt.hour+1):02d}"
                    hr_row[lbl] += 1
                    hr_row["total"] += 1

            hourly_grand_totals = {lbl: sum(r[lbl] for r in adv_hourly_grid.values()) for _, lbl in hour_slots}
            hourly_grand_totals["total"] = sum(r["total"] for r in adv_hourly_grid.values())

            if role_req == "cce":
                for tp in tech_prod_map.values():
                    tp.pop("labour_rev", None)
                    tp.pop("spares_rev", None)

            # 3. Advisor-wise Vehicle Stock Report + Branch Stock + Unallocated + Turnaround + Aging (Single Canonical Engine)
            stock_by_adv = {}
            unallocated_stock = []
            stock_by_branch = {}
            aging_by_adv = {}
            turnaround_by_adv = {}
            turnaround_totals = {"same_day": 0, "day_1": 0, "day_2": 0, "day_3": 0, "above_3": 0, "total": 0}

            stock_entries, _, ref_end = _iter_canonical_stock_entries(
                conn,
                ref_start=from_date,
                ref_end=today_iso_an if not to_date else to_date,
                branch_filter=branch_filter,
                staff_filter=staff_filter,
                include_s605_only_deliveries=True,
            )
            ref_end_dt_an = parse_date_obj(ref_end) or datetime.now().date()
            for e in stock_entries:
                eff_br = e["eff_br"]
                adv_stock_key = e["adv_stock_key"]
                jc_iso_s = e["jc_iso"]
                del_iso_s = e["del_iso"]
                is_delivered = e["is_delivered"]

                br_s = stock_by_branch.setdefault(eff_br, {
                    "branch": eff_br, "previous_stock": 0, "today_inflow": 0, "today_delivery": 0, "closing_stock": 0,
                })
                if e["was_open_at_start"]:
                    br_s["previous_stock"] += 1
                if e["is_inflow_in_rng"]:
                    br_s["today_inflow"] += 1
                if e["is_del_in_rng"]:
                    br_s["today_delivery"] += 1
                if e["is_closing_open"]:
                    br_s["closing_stock"] += 1

                sb = stock_by_adv.setdefault(adv_stock_key, {
                    "advisor": adv_stock_key, "branch": "All" if adv_stock_key == "Unassigned" else eff_br,
                    "previous_stock": 0, "today_jc": 0, "today_delivery": 0, "closing_stock": 0,
                })
                if e["was_open_at_start"]:
                    sb["previous_stock"] += 1
                if e["is_inflow_in_rng"]:
                    sb["today_jc"] += 1
                if e["is_del_in_rng"]:
                    sb["today_delivery"] += 1
                if e["is_closing_open"]:
                    sb["closing_stock"] += 1

                if is_delivered:
                    in_rng = (not from_date or del_iso_s >= from_date) and (not to_date or del_iso_s <= to_date)
                    if in_rng:
                        jc_d_obj = parse_date_obj(jc_iso_s)
                        del_d_obj = parse_date_obj(del_iso_s)
                        diff_d = max(0, (del_d_obj - jc_d_obj).days) if (jc_d_obj and del_d_obj) else 0
                        bkt = "same_day" if diff_d == 0 else ("day_1" if diff_d == 1 else ("day_2" if diff_d == 2 else ("day_3" if diff_d == 3 else "above_3")))
                        turnaround_totals[bkt] += 1
                        turnaround_totals["total"] += 1
                        ta = turnaround_by_adv.setdefault(adv_stock_key, {"advisor": adv_stock_key, "branch": eff_br, "same_day": 0, "day_1": 0, "day_2": 0, "day_3": 0, "above_3": 0, "total": 0})
                        ta[bkt] += 1
                        ta["total"] += 1

                if e["is_closing_open"]:
                    if not e["raw_adv"]:
                        unallocated_stock.append({
                            "sv_id": e["sv_id"], "reg_no": e["reg_no"], "customer_name": e["customer_name"],
                            "model": e["model"], "job_card_date": jc_iso_s, "service_type": e["service_type"], "branch": eff_br,
                        })
                    jc_d_obj = parse_date_obj(jc_iso_s)
                    age_d = max(0, (ref_end_dt_an - jc_d_obj).days) if jc_d_obj else 0
                    abkt = "today_0d" if age_d == 0 else (f"day_{age_d}" if 1 <= age_d <= 5 else "above_5d")
                    ag = aging_by_adv.setdefault(adv_stock_key, {"advisor": adv_stock_key, "branch": "All" if adv_stock_key == "Unassigned" else eff_br, "today_0d": 0, "day_1": 0, "day_2": 0, "day_3": 0, "day_4": 0, "day_5": 0, "above_5d": 0, "total": 0})
                    ag[abkt] += 1
                    ag["total"] += 1

            # 4. P&D Staff-wise (crediting both paired staff) & Advisor-wise Report
            pd_by_adv = {}
            pd_by_staff_day = {}
            for pr in conn.execute("SELECT allocated_advisor, allocated_technician, pickup_req_time, branch FROM pickup_drop").fetchall():
                adv_p = _canon_staff(pr["allocated_advisor"], adv_canon_map)
                pd_by_adv[adv_p] = pd_by_adv.get(adv_p, 0) + 1
                p_dt = normalize_date_iso(pr["pickup_req_time"]) or "Unscheduled"
                for member in [m.strip() for m in str(pr["allocated_technician"] or "").split(",") if m.strip()]:
                    member_c = _canon_staff(member, tech_canon_map, fallback=member)
                    key = f"{p_dt}|{member_c}"
                    ent = pd_by_staff_day.setdefault(key, {"date": p_dt, "staff": member_c, "trips": 0})
                    ent["trips"] += 1

            # 5. Date-wise (01..30/31) Matrix Reports (Advisor JC, Hourly JC, CCE Follow-ups, Technician Services, Branch Inflow vs Delivery)
            import calendar
            target_ym = (from_date or to_date or today_iso_an)[:7]
            try:
                ym_y, ym_m = int(target_ym[:4]), int(target_ym[5:7])
                num_days_m = calendar.monthrange(ym_y, ym_m)[1]
            except Exception:
                num_days_m = 30
            day_cols = [f"{d:02d}" for d in range(1, num_days_m + 1)]

            def _mk_dw_matrix(row_names_dict):
                rows_out = []
                bot_totals = {dc: 0 for dc in day_cols}
                bot_totals["total"] = 0
                for nm, dmap in sorted(row_names_dict.items(), key=lambda kv: (-sum(kv[1].values()), kv[0].lower())):
                    row_obj = {"name": nm, "total": 0}
                    for dc in day_cols:
                        v = int(dmap.get(dc, 0))
                        row_obj[dc] = v
                        row_obj["total"] += v
                        bot_totals[dc] += v
                        bot_totals["total"] += v
                    rows_out.append(row_obj)
                return {"days": day_cols, "month": target_ym, "rows": rows_out, "totals": bot_totals}

            adv_dw_map = {}
            hr_dw_map = {lbl: {} for _, lbl in hour_slots}
            tech_dw_map = {}
            inflow_del_dw = {dc: {"day": dc, "rn_inflow": 0, "rn_delivery": 0, "ps_inflow": 0, "ps_delivery": 0, "total_inflow": 0, "total_delivery": 0} for dc in day_cols}

            for r in s604_rows:
                jstat_l = str(r["jc_status"] or "").lower()
                if r["is_pdi"] or "pdi" in str(r["service_type"] or "").lower() or "cancel" in jstat_l or "pending" in jstat_l or "online" in jstat_l:
                    continue
                d_iso = normalize_date_iso(r["job_card_date"] or r["inflow_date"])
                if not d_iso.startswith(target_ym + "-"):
                    continue
                dc = d_iso[8:10]
                if dc not in inflow_del_dw:
                    continue
                eff_br = resolve_branch_by_jc_or_staff(conn, r["jc_no"], "advisor", r["advisor_name"], d_iso, fallback_branch=r["resolved_branch"] or r["branch"] or "") or _def_br_s605
                if br_filter_norm and eff_br.lower() != br_filter_norm.lower():
                    continue
                if eff_br.lower().startswith("palani"):
                    inflow_del_dw[dc]["ps_inflow"] += 1
                else:
                    inflow_del_dw[dc]["rn_inflow"] += 1
                inflow_del_dw[dc]["total_inflow"] += 1
                adv_dw_604 = _canon_staff(r["advisor_name"], adv_canon_map)
                if not staff_filter or staff_filter in adv_dw_604.lower():
                    adv_dw_map.setdefault(adv_dw_604, {})[dc] = adv_dw_map.get(adv_dw_604, {}).get(dc, 0) + 1

            for r in s605_rows:
                if r["is_pdi"] or "pdi" in str(r["service_type"] or "").lower():
                    continue
                jc_iso = normalize_date_iso(r["job_card_date"])
                del_iso = normalize_date_iso(r["jc_closed_time"] or r["delivery_date"] or r["veh_out_time"]) or jc_iso
                adv = _canon_staff(r["advisor_name"], adv_canon_map)
                tech = _canon_staff(r["technician_name"], tech_canon_map)
                br_s = resolve_branch_by_jc_or_staff(conn, r["jc_no"], "advisor", r["advisor_name"], jc_iso, fallback_branch=r["resolved_branch"] or r["branch"] or "") or _def_br_s605
                if br_filter_norm and br_s.lower() != br_filter_norm.lower():
                    continue

                if jc_iso.startswith(target_ym + "-"):
                    dc = jc_iso[8:10]
                    if dc in inflow_del_dw:
                        if not staff_filter or staff_filter in adv.lower():
                            if not r["has_s604"]:
                                adv_dw_map.setdefault(adv, {})[dc] = adv_dw_map.get(adv, {}).get(dc, 0) + 1
                            vin_dt = _parse_any_dt_safe(r["veh_in_time"])
                            if vin_dt:
                                h_lbl = f"{vin_dt.hour:02d}:00 - {vin_dt.hour:02d}:59"
                                if h_lbl in hr_dw_map:
                                    hr_dw_map[h_lbl][dc] = hr_dw_map[h_lbl].get(dc, 0) + 1
                        if not staff_filter or staff_filter in tech.lower():
                            tech_dw_map.setdefault(tech, {})[dc] = tech_dw_map.get(tech, {}).get(dc, 0) + 1

                if del_iso.startswith(target_ym + "-"):
                    dc_d = del_iso[8:10]
                    if dc_d in inflow_del_dw:
                        if br_s.lower().startswith("palani"):
                            inflow_del_dw[dc_d]["ps_delivery"] += 1
                        else:
                            inflow_del_dw[dc_d]["rn_delivery"] += 1
                        inflow_del_dw[dc_d]["total_delivery"] += 1

            cce_dw_map = {}
            for lg in conn.execute(
                """
                SELECT cce_name, event_date
                FROM followup_activity_logs
                WHERE event_date LIKE ?
                  AND LOWER(COALESCE(actor_role, '')) != 'system'
                  AND LOWER(COALESCE(action_type, '')) NOT IN ('promote_90d_deferred', 'service_done_sync', 'hold_90d_auto_sync', 'cherry_pick_blocked')
                """,
                (f"{target_ym}-%",),
            ).fetchall():
                cn = _canon_staff(lg["cce_name"], cce_canon_map, fallback="")
                ed = str(lg["event_date"] or "").strip()
                if not cn or len(ed) < 10:
                    continue
                if staff_filter and staff_filter not in cn.lower():
                    continue
                dc = ed[8:10]
                if dc in inflow_del_dw:
                    cce_dw_map.setdefault(cn, {})[dc] = cce_dw_map.get(cn, {}).get(dc, 0) + 1

            inflow_del_rows = [inflow_del_dw[dc] for dc in day_cols]
            inflow_del_tot = {
                "rn_inflow": sum(x["rn_inflow"] for x in inflow_del_rows),
                "rn_delivery": sum(x["rn_delivery"] for x in inflow_del_rows),
                "ps_inflow": sum(x["ps_inflow"] for x in inflow_del_rows),
                "ps_delivery": sum(x["ps_delivery"] for x in inflow_del_rows),
                "total_inflow": sum(x["total_inflow"] for x in inflow_del_rows),
                "total_delivery": sum(x["total_delivery"] for x in inflow_del_rows),
            }

            resp["datewise_reports"] = {
                "month": target_ym,
                "days": day_cols,
                "advisor_jc": _mk_dw_matrix(adv_dw_map),
                "hourly_jc": _mk_dw_matrix(hr_dw_map),
                "cce_followups": _mk_dw_matrix(cce_dw_map),
                "technician_services": _mk_dw_matrix(tech_dw_map),
                "inflow_delivery": {"month": target_ym, "rows": inflow_del_rows, "totals": inflow_del_tot},
            }

            resp["cce_productivity"] = sorted(cce_prod.values(), key=lambda x: (-x["appt_conversion"], -x["tried"]))

            # CCE-wise Appointment Labour & Spares Revenue Report (matched by Appointment Date + S605 arrival bill)
            _s605_bills_by_key = {}
            for _sr in s605_rows:
                if _sr["is_pdi"] or "pdi" in str(_sr["service_type"] or "").lower():
                    continue
                _sd_jc = normalize_date_iso(_sr["job_card_date"] or _sr["inflow_date"])
                _sd_del = normalize_date_iso(_sr["delivery_date"] or _sr["jc_closed_time"] or _sd_jc)
                _sp = float(_sr["invoiced_parts"] or (_sr["spares_net"] if "spares_net" in _sr.keys() else 0) or 0)
                _lb = float(_sr["invoiced_labour"] or (_sr["labour_net"] if "labour_net" in _sr.keys() else 0) or 0)
                _tt = float(_sr["total_bill"] or (_sp + _lb))
                _bill_rec = {"jc_date": _sd_jc, "del_date": _sd_del, "spares": _sp, "labour": _lb, "total": _tt}
                for _vk in (clean_vehicle_id(_sr["reg_no"]).lower(), clean_vehicle_id(_sr["frame_no"]).lower()):
                    if _vk:
                        _s605_bills_by_key.setdefault(_vk, []).append(_bill_rec)
            for _vlist in _s605_bills_by_key.values():
                _vlist.sort(key=lambda x: (x["jc_date"] or "", 0 if x["total"] > 0 else 1, -x["total"]))

            cce_appt_rev_map = {}
            cce_appt_rev_vehicles = []
            for cr in cust_sd_rows:
                _cn_ar = _canon_staff(cr["cce_name"], cce_canon_map, fallback="")
                if not _cn_ar:
                    continue
                if staff_filter and staff_filter not in _cn_ar.lower():
                    continue
                _br_ar = normalize_branch_label(cr["branch"] or "") or _def_br_s605
                if br_filter_norm and _br_ar.lower() != br_filter_norm.lower():
                    continue
                _raw_ap = str(cr["resched_2_date"] or cr["resched_1_date"] or cr["appointment_date"] or cr["first_appointment_date"] or "").strip()
                if not _raw_ap:
                    continue
                _ap_iso = normalize_date_iso(_raw_ap)
                if from_date and (not _ap_iso or _ap_iso < from_date):
                    continue
                if to_date and (not _ap_iso or _ap_iso > to_date):
                    continue
                _f1_ar = normalize_date_iso(cr["f1_date"]) or normalize_date_iso(cr["first_appointment_date"]) or _ap_iso
                _matched_bill = None
                for _vk in (clean_vehicle_id(cr["reg_no"]).lower(), clean_vehicle_id(cr["frame_no"]).lower()):
                    if not _vk:
                        continue
                    for _b in _s605_bills_by_key.get(_vk, []):
                        if not _f1_ar or not _b["jc_date"] or _b["jc_date"] >= _f1_ar:
                            _matched_bill = _b
                            break
                    if _matched_bill:
                        break
                _st_ar_l = str(cr["current_status"] or "").strip().lower()
                _arrived = bool(_matched_bill) or ("service done" in _st_ar_l and "without follow" not in _st_ar_l)
                _sp_v = round(_matched_bill["spares"], 2) if _matched_bill else 0.0
                _lb_v = round(_matched_bill["labour"], 2) if _matched_bill else 0.0
                _tt_v = round(_matched_bill["total"], 2) if _matched_bill else 0.0
                _ar_row = cce_appt_rev_map.setdefault(_cn_ar, {
                    "cce_name": _cn_ar,
                    "appt_booked": 0,
                    "arrived_count": 0,
                    "not_arrived": 0,
                    "arrival_pct": 0.0,
                    "labour_rev": 0.0,
                    "spares_rev": 0.0,
                    "total_rev": 0.0,
                    "avg_bill": 0.0,
                })
                _ar_row["appt_booked"] += 1
                if _arrived:
                    _ar_row["arrived_count"] += 1
                    _ar_row["labour_rev"] = round(_ar_row["labour_rev"] + _lb_v, 2)
                    _ar_row["spares_rev"] = round(_ar_row["spares_rev"] + _sp_v, 2)
                    _ar_row["total_rev"] = round(_ar_row["total_rev"] + _tt_v, 2)
                else:
                    _ar_row["not_arrived"] += 1
                cce_appt_rev_vehicles.append({
                    "cce_name": _cn_ar,
                    "reg_no": str(cr["reg_no"] or cr["frame_no"] or "-").strip(),
                    "customer_name": str(cr["customer_name"] or "-").strip(),
                    "model": str(cr["model"] or "-").strip(),
                    "branch": _br_ar,
                    "appt_date": _ap_iso or "-",
                    "service_date": (_matched_bill["jc_date"] if _matched_bill else normalize_date_iso(cr["actual_service_date"])) or "-",
                    "arrived": "Yes" if _arrived else "No",
                    "labour": _lb_v,
                    "spares": _sp_v,
                    "total": _tt_v,
                })

            _cce_ar_rows = []
            for _r_ar in cce_appt_rev_map.values():
                _r_ar["arrival_pct"] = round((_r_ar["arrived_count"] * 100.0 / _r_ar["appt_booked"]), 1) if _r_ar["appt_booked"] else 0.0
                _r_ar["avg_bill"] = round(_r_ar["total_rev"] / _r_ar["arrived_count"], 0) if _r_ar["arrived_count"] else 0.0
                _cce_ar_rows.append(_r_ar)
            _cce_ar_rows.sort(key=lambda x: (-x["total_rev"], -x["arrived_count"], -x["appt_booked"]))
            _ar_tot_bk = sum(x["appt_booked"] for x in _cce_ar_rows)
            _ar_tot_av = sum(x["arrived_count"] for x in _cce_ar_rows)
            _ar_tot_lb = round(sum(x["labour_rev"] for x in _cce_ar_rows), 2)
            _ar_tot_sp = round(sum(x["spares_rev"] for x in _cce_ar_rows), 2)
            _ar_tot_tt = round(sum(x["total_rev"] for x in _cce_ar_rows), 2)
            cce_appt_rev_vehicles.sort(key=lambda x: (x["arrived"] != "Yes", x["cce_name"], x["appt_date"]))
            resp["cce_appt_revenue"] = {
                "rows": _cce_ar_rows,
                "totals": {
                    "appt_booked": _ar_tot_bk,
                    "arrived_count": _ar_tot_av,
                    "not_arrived": _ar_tot_bk - _ar_tot_av,
                    "arrival_pct": round((_ar_tot_av * 100.0 / _ar_tot_bk), 1) if _ar_tot_bk else 0.0,
                    "labour_rev": _ar_tot_lb,
                    "spares_rev": _ar_tot_sp,
                    "total_rev": _ar_tot_tt,
                    "avg_bill": round(_ar_tot_tt / _ar_tot_av, 0) if _ar_tot_av else 0.0,
                },
                "vehicles": cce_appt_rev_vehicles[:500],
                "total_vehicles_count": len(cce_appt_rev_vehicles),
            }
            # Source-wise Appointment Conversion Report (Phone Follow-up / Inbound / Workshop / Online / Walk-in)
            _src_conv_map = {}
            _ws_adv_map = {}
            _low_km_hold_rows = []
            for cr in cust_sd_rows:
                _st_sc_l = str(cr["current_status"] or "").strip().lower()
                if "low km hold" in _st_sc_l:
                    _low_km_hold_rows.append({
                        "id": cr["id"],
                        "reg_no": str(cr["reg_no"] or cr["frame_no"] or "-").strip(),
                        "customer_name": str(cr["customer_name"] or "-").strip(),
                        "model": str(cr["model"] or "-").strip(),
                        "branch": normalize_branch_label(cr["branch"] or "") or _def_br_s605,
                        "cce_name": _canon_staff(cr["cce_name"], cce_canon_map, fallback="Unassigned"),
                        "hold_until": normalize_date_iso(cr["service_due_date"]) or "-",
                        "status": str(cr["current_status"] or ""),
                        "remarks": str(cr["remarks"] or "")[-180:],
                    })
                _br_sc = normalize_branch_label(cr["branch"] or "") or _def_br_s605
                if br_filter_norm and _br_sc.lower() != br_filter_norm.lower():
                    continue
                _raw_ap_sc = str(cr["resched_2_date"] or cr["resched_1_date"] or cr["appointment_date"] or cr["first_appointment_date"] or "").strip()
                if not _raw_ap_sc:
                    continue
                _ap_iso_sc = normalize_date_iso(_raw_ap_sc)
                if from_date and (not _ap_iso_sc or _ap_iso_sc < from_date):
                    continue
                if to_date and (not _ap_iso_sc or _ap_iso_sc > to_date):
                    continue
                _thr_l = f"{cr['appointment_through'] or ''} {cr['source'] or ''}".strip().lower()
                if "workshop appointment" in _thr_l:
                    _src_lbl = "Workshop Appointment"
                elif "inbound" in _thr_l:
                    _src_lbl = "Inbound Appointment"
                elif "online" in _thr_l or "web" in _thr_l:
                    _src_lbl = "Online Booking"
                elif "walk" in _thr_l:
                    _src_lbl = "Walk-in / Other"
                else:
                    _src_lbl = "Phone Follow-up"

                _f1_sc = normalize_date_iso(cr["f1_date"]) or normalize_date_iso(cr["first_appointment_date"]) or _ap_iso_sc
                _mb_sc = None
                for _vk in (clean_vehicle_id(cr["reg_no"]).lower(), clean_vehicle_id(cr["frame_no"]).lower()):
                    if not _vk:
                        continue
                    for _b in _s605_bills_by_key.get(_vk, []):
                        if not _f1_sc or not _b["jc_date"] or _b["jc_date"] >= _f1_sc:
                            _mb_sc = _b
                            break
                    if _mb_sc:
                        break
                _arr_sc = bool(_mb_sc) or ("service done" in _st_sc_l and "without follow" not in _st_sc_l)
                _sr_b = _src_conv_map.setdefault(_src_lbl, {
                    "source": _src_lbl, "booked": 0, "arrived": 0, "not_arrived": 0,
                    "conversion_pct": 0.0, "labour_rev": 0.0, "spares_rev": 0.0, "total_rev": 0.0,
                })
                _sr_b["booked"] += 1
                if _arr_sc:
                    _sr_b["arrived"] += 1
                    _sr_b["labour_rev"] = round(_sr_b["labour_rev"] + (float(_mb_sc["labour"]) if _mb_sc else 0.0), 2)
                    _sr_b["spares_rev"] = round(_sr_b["spares_rev"] + (float(_mb_sc["spares"]) if _mb_sc else 0.0), 2)
                    _sr_b["total_rev"] = round(_sr_b["total_rev"] + (float(_mb_sc["total"]) if _mb_sc else 0.0), 2)
                else:
                    _sr_b["not_arrived"] += 1

                if _src_lbl == "Workshop Appointment":
                    _m_adv = re.search(r"created by\s+(?:Advisor|Admin|Super_Admin|Super Admin|Uploader)?\s*([^->|\n]+)", str(cr["remarks"] or ""), flags=re.I)
                    _adv_nm_ws = (_m_adv.group(1).strip() if _m_adv else "Workshop Staff") or "Workshop Staff"
                    _aw = _ws_adv_map.setdefault(_adv_nm_ws, {"advisor": _adv_nm_ws, "booked": 0, "arrived": 0, "conversion_pct": 0.0})
                    _aw["booked"] += 1
                    if _arr_sc:
                        _aw["arrived"] += 1

            _src_rows = []
            for _sv_r in _src_conv_map.values():
                _sv_r["conversion_pct"] = round((_sv_r["arrived"] * 100.0 / _sv_r["booked"]), 1) if _sv_r["booked"] else 0.0
                _src_rows.append(_sv_r)
            _src_rows.sort(key=lambda x: (-x["booked"], -x["arrived"]))
            _ws_adv_rows = []
            for _aw_r in _ws_adv_map.values():
                _aw_r["conversion_pct"] = round((_aw_r["arrived"] * 100.0 / _aw_r["booked"]), 1) if _aw_r["booked"] else 0.0
                _ws_adv_rows.append(_aw_r)
            _ws_adv_rows.sort(key=lambda x: (-x["booked"], -x["arrived"]))
            _low_km_hold_rows.sort(key=lambda x: x["hold_until"])
            resp["cce_source_conversion"] = {
                "rows": _src_rows,
                "workshop_by_advisor": _ws_adv_rows,
            }
            resp["low_km_hold_list"] = _low_km_hold_rows[:300]

            resp["dropped_reasons"] = sorted(dropped_reasons.items(), key=lambda x: -x[1])
            resp["serviced_before_followup"] = serviced_before_fu[:100]
            resp["advisor_hourly_jc"] = {"slots": [lbl for _, lbl in hour_slots], "rows": list(adv_hourly_grid.values()), "totals": hourly_grand_totals}
            resp["advisor_jobtype_amc"] = sorted(adv_jt_amc.values(), key=lambda x: -x["total"])
            resp["technician_productivity"] = {
                "num_mechanics": len(tech_prod_map),
                "total_services": sum(x["total"] for x in tech_prod_map.values()),
                "rows": sorted(tech_prod_map.values(), key=lambda x: -x["total"]),
            }
            resp["advisor_stock"] = {
                "cutoff_date": STOCK_CUTOFF_DATE,
                "by_advisor": list(stock_by_adv.values()),
                "by_branch": list(stock_by_branch.values()),
                "inflow_by_branch": inflow_by_branch,
                "unallocated": unallocated_stock[:200],
            }
            resp["delivery_turnaround"] = {
                "totals": turnaround_totals,
                "by_advisor": sorted(turnaround_by_adv.values(), key=lambda x: -x["total"]),
            }
            resp["advisor_stock_aging"] = sorted(aging_by_adv.values(), key=lambda x: -x["total"])
            resp["pd_staff_report"] = {"by_advisor": sorted(pd_by_adv.items(), key=lambda x: -x[1]), "by_staff_day": sorted(pd_by_staff_day.values(), key=lambda x: (x["date"], -x["trips"]), reverse=True)[:100]}
            if role_req != "cce":
                resp["amc_vs_non_amc"] = amc_stats
                resp["revenue"] = {
                    "by_branch": sorted(branch_rev.values(), key=lambda x: -x["total"]),
                    "by_job_type": sorted(job_type_rev.values(), key=lambda x: -x["total"]),
                    "by_advisor": sorted(advisor_rev.values(), key=lambda x: -x["total"]),
                    "by_technician": sorted(tech_rev.values(), key=lambda x: -x["total"]),
                    "by_cce": sorted(cce_rev.values(), key=lambda x: -x["total"]),
                }
            _S605_ANALYTICS_CACHE[cache_key] = (_t_cache.monotonic(), resp)
            return jsonify(resp)
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



def _build_staff_canon_map(conn, tbl_name):
    """Build canonical alias map and details list from advisors, technicians, or cces table."""
    cmap = {}
    info_map = {}
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl_name})").fetchall()}
    sel_sql = (
        f"SELECT name, mobile, branch, dms_aliases FROM {tbl_name} ORDER BY id ASC"
        if "dms_aliases" in cols
        else f"SELECT name, mobile, branch, '' AS dms_aliases FROM {tbl_name} ORDER BY id ASC"
    )
    for mr in conn.execute(sel_sql).fetchall():
        canon = str(mr["name"] or "").strip()
        if not canon:
            continue
        info_map[canon.lower()] = {
            "name": canon,
            "mobile": str(mr["mobile"] or ""),
            "branch": str(mr["branch"] or ""),
        }
        cmap[canon.lower()] = canon
        alnum_c = re.sub(r"[^a-z0-9]+", "", canon.lower())
        if alnum_c:
            cmap.setdefault(alnum_c, canon)
        for al in str(mr["dms_aliases"] or "").split(","):
            als = al.strip()
            if als:
                cmap[als.lower()] = canon
                alnum_a = re.sub(r"[^a-z0-9]+", "", als.lower())
                if alnum_a:
                    cmap.setdefault(alnum_a, canon)
    return cmap, info_map


def _canon_staff_name(raw_nm, cmap, fallback="Unassigned"):
    """Normalize a staff name via exact and alphanumeric canonical lookup."""
    s = re.sub(r"\s+", " ", str(raw_nm or "").strip())
    if not s or s.lower() == "unassigned":
        return fallback
    low = s.lower()
    if low in cmap:
        return cmap[low]
    alnum = re.sub(r"[^a-z0-9]+", "", low)
    if alnum and alnum in cmap:
        return cmap[alnum]
    cmap[low] = s
    if alnum:
        cmap[alnum] = s
    return s


def _classify_cce_service_conversion(cr):
    """Classify a genuine CCE Service Done conversion into:
    ('exact_first' | 'exact_resched' | 'shifted_appt' | 'followup_only' | None, target_appt_iso, actual_iso).
    Returns None if customer arrived BEFORE CCE follow-up started or lacks service done."""
    st_l = str(cr["current_status"] or "").strip().lower()
    if "service done" not in st_l:
        return None, "", ""
    if not has_followup_started(cr):
        return None, "", ""
    act_d = normalize_date_iso(cr["actual_service_date"])
    f1_d = normalize_date_iso(cr["f1_date"])
    if not act_d:
        return None, "", ""
    if f1_d and f1_d > act_d:
        return None, "", ""

    curr_d = normalize_date_iso(cr["appointment_date"])
    first_d = normalize_date_iso(cr["first_appointment_date"] if "first_appointment_date" in cr.keys() else "")
    rs1_d = normalize_date_iso(cr["resched_1_date"])
    rs2_d = normalize_date_iso(cr["resched_2_date"])
    re_d = normalize_date_iso(cr["reentry_due_date"])
    committed = {d for d in (curr_d, first_d, rs1_d, rs2_d, re_d) if d}
    if not committed:
        return "followup_only", "", act_d

    target_d = rs2_d or rs1_d or re_d or curr_d or first_d
    resched_dates = {d for d in (rs1_d, rs2_d) if d}
    exact_candidates = {d for d in (curr_d, rs1_d, rs2_d, re_d) if d}
    if act_d == target_d or act_d in exact_candidates:
        if resched_dates and act_d in resched_dates:
            return "exact_resched", target_d, act_d
        return "exact_first", target_d, act_d
    return "shifted_appt", target_d, act_d


def _count_cce_overdue_pending_map(conn, ref_date_iso, cce_canon_map):
    """Count open overdue scheduled callbacks / next follow-ups (<= ref_date_iso) per canonical CCE."""
    counts = {}
    rows = conn.execute(
        """
        SELECT cce_name, cb1_date, cb1_actual, cb2_date, cb2_actual, cb3_date, cb3_actual,
               f2_due, f2_actual, f3_due, f3_actual, current_status
        FROM customers
        WHERE LOWER(COALESCE(current_status, '')) NOT LIKE '%service done%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%appointment%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%reschedul%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%re-entry%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%re entry%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%awaiting s604%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%blacklisted%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%dropped%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%cancel%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%dissatisfied%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%skipped%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%pending%audit%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%other dealer%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%local service%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%out of station%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%deferred%'
        """
    ).fetchall()
    for r in rows:
        cn = _canon_staff_name(r["cce_name"], cce_canon_map, fallback="")
        if not cn:
            continue
        is_overdue = False
        # Evaluate only the latest active scheduled slot for Call Back and Follow-up
        for slot_group in (
            (("cb3_date", "cb3_actual"), ("cb2_date", "cb2_actual"), ("cb1_date", "cb1_actual")),
            (("f3_due", "f3_actual"), ("f2_due", "f2_actual")),
        ):
            for dcol, acol in slot_group:
                dv = normalize_date_iso(r[dcol])
                if dv:
                    av = str(r[acol] or "").strip()
                    if dv <= ref_date_iso and not av:
                        is_overdue = True
                    break
            if is_overdue:
                break
        if is_overdue:
            k = cn.lower()
            counts[k] = counts.get(k, 0) + 1
    return counts


def _evaluate_advisor_open_stock_penalty(entry, ref_date):
    """Evaluate Advisor stock penalty with job-type grace windows before minus points apply:
    - Accident Work: grace 15 days from JC Date (minus applies only after > 15 days).
    - Free Service: same day only (minus starts next day if undelivered).
    - Paid / Running / PSF / Other: 48 hours from Veh-In Time, valid till night of expiry day (minus starts next day).
    Overdue Job Completed undelivered = -3.0 pts; Overdue Open (Allocated/Unallocated) = -1.0 pt."""
    jc_dt = parse_date_obj(entry.get("jc_iso")) or ref_date
    aging_d = max(0, (ref_date - jc_dt).days)
    svc_low = str(entry.get("service_type") or "").strip().lower()
    jt_low = str(entry.get("job_type") or "").strip().lower()
    is_jc_comp = "job completed" in str(entry.get("jc_status") or "").strip().lower()

    if any(tok in jt_low or tok in svc_low for tok in ("accident", "acc", "body", "insurance")):
        grace_end_dt = jc_dt + timedelta(days=15)
        rule_lbl = "Accident (15d Grace)"
    elif "free" in jt_low or "free" in svc_low:
        grace_end_dt = jc_dt
        rule_lbl = "Free Service (Same-Day)"
    else:
        in_dt = _parse_any_dt_safe(entry.get("veh_in_time")) or datetime.combine(jc_dt, datetime.min.time().replace(hour=9))
        grace_end_dt = (in_dt + timedelta(hours=48)).date()
        rule_lbl = "Paid Service (48h + EOD)"

    is_overdue = ref_date > grace_end_dt
    pen_pts = (3.0 if is_jc_comp else 1.0) if is_overdue else 0.0
    grace_status = (
        f"Penalty Active ({rule_lbl} expired {grace_end_dt.isoformat()})"
        if is_overdue
        else f"Within Validity (till {grace_end_dt.isoformat()} Night)"
    )
    return {
        "aging_days": aging_d,
        "is_job_completed": is_jc_comp,
        "is_penalty_due": is_overdue,
        "grace_end_date": grace_end_dt.isoformat(),
        "rule_label": rule_lbl,
        "grace_status": grace_status,
        "penalty_pts": pen_pts,
    }


def _get_advisor_pending_delivery_data(conn, target_date_iso, advisor_filter=""):
    """Build Advisor Open Stock & Job Completed (ready for delivery) list with validity-aware penalty impact."""
    adv_cmap, _ = _build_staff_canon_map(conn, "advisors")
    filt_canon = _canon_staff_name(advisor_filter, adv_cmap, fallback="") if advisor_filter else ""
    entries, _, ref_end = _iter_canonical_stock_entries(
        conn, ref_start=target_date_iso, ref_end=target_date_iso, include_s605_only_deliveries=True
    )
    ref_dt = parse_date_obj(ref_end) or datetime.now().date()
    mob_by_sv = {}
    for sr in conn.execute("SELECT id, mobile, mobile_1, mobile_2, customer_mobile_1 FROM service_vehicles").fetchall():
        mob_by_sv[int(sr["id"])] = clean_mobile_str(sr["mobile_1"] or sr["customer_mobile_1"] or sr["mobile"] or sr["mobile_2"])

    job_completed_items = []
    open_stock_items = []
    overdue_cnt = 0
    overdue_jc_cnt = 0
    grace_cnt = 0
    total_minus_pts = 0.0

    for e in entries:
        if not e["is_closing_open"]:
            continue
        if filt_canon and e["adv_stock_key"].lower() != filt_canon.lower():
            continue
        ev = _evaluate_advisor_open_stock_penalty(e, ref_dt)
        st_raw = str(e["jc_status"] or "").strip() or "Open"
        if ev["is_penalty_due"]:
            overdue_cnt += 1
            if ev["is_job_completed"]:
                overdue_jc_cnt += 1
        else:
            grace_cnt += 1
        total_minus_pts += ev["penalty_pts"]

        item = {
            "sv_id": e["sv_id"],
            "jc_no": e["jc_no"],
            "reg_no": e["reg_no"],
            "frame_no": e["frame_no"],
            "customer_name": e["customer_name"],
            "mobile": mob_by_sv.get(int(e["sv_id"]), ""),
            "model": e["model"],
            "service_type": e["service_type"],
            "job_type": e["job_type"],
            "advisor_name": e["adv_stock_key"],
            "branch": e["eff_br"],
            "jc_date": e["jc_iso"],
            "aging_days": ev["aging_days"],
            "jc_status": st_raw,
            "is_job_completed": ev["is_job_completed"],
            "is_penalty_due": ev["is_penalty_due"],
            "grace_end_date": ev["grace_end_date"],
            "rule_label": ev["rule_label"],
            "grace_status": ev["grace_status"],
            "penalty_pts": ev["penalty_pts"],
        }
        open_stock_items.append(item)
        if ev["is_job_completed"]:
            job_completed_items.append(item)

    open_stock_items.sort(key=lambda x: (0 if x["is_penalty_due"] else 1, 0 if x["is_job_completed"] else 1, -x["aging_days"], x["jc_date"]))
    job_completed_items.sort(key=lambda x: (0 if x["is_penalty_due"] else 1, -x["aging_days"], x["jc_date"]))
    return {
        "target_date": ref_end,
        "advisor": filt_canon or advisor_filter,
        "open_stock_count": len(open_stock_items),
        "job_completed_count": len(job_completed_items),
        "overdue_stock_count": overdue_cnt,
        "overdue_job_completed_count": overdue_jc_cnt,
        "grace_stock_count": grace_cnt,
        "non_jc_open_count": max(0, len(open_stock_items) - len(job_completed_items)),
        "stock_minus_pts": round(total_minus_pts, 1),
        "job_completed_items": job_completed_items,
        "open_stock_items": open_stock_items,
    }


@followup_bp.route("/api/cce/live_ticker", methods=["GET"])
def api_cce_live_ticker():
    """
    Live Auto-Scrolling CCE Ticker & Daily + As-On-Date (1st to Date) Ranking.
    Weights Exact-Date / Rescheduled Same-Date Appointment Conversions highest,
    followed by Shifted Appt Conversions and Follow-up-only arrivals, plus Timely Adherence bonus/penalty.
    STRICTLY NO Revenue Value shown in CCE Ticker!
    """
    target_date = normalize_date_iso(str(request.args.get("date") or "").strip()) or today_ist_date().strftime("%Y-%m-%d")
    month_start = f"{target_date[:7]}-01"
    init_db()
    try:
        with db_session() as conn:
            cce_canon_map, cce_info_map = _build_staff_canon_map(conn, "cces")
            cce_extra_map = {}
            for cr_ft in conn.execute("SELECT name, followup_type FROM cces").fetchall():
                nm_ft = str(cr_ft["name"] or "").strip()
                if nm_ft:
                    cce_extra_map[nm_ft.lower()] = str(cr_ft["followup_type"] or "")
            non_contact_tokens = ("not reachable", "switch off", "switched off", "not contactable", "rnr", "ringing", "wrong number")

            sv_bill_map = {}
            for svr in conn.execute("SELECT reg_no, total_bill, invoiced_parts, invoiced_labour, job_card_date FROM service_vehicles").fetchall():
                rk = clean_vehicle_id(svr["reg_no"]).lower()
                if not rk:
                    continue
                lab_v = float(svr["invoiced_labour"] or 0)
                prt_v = float(svr["invoiced_parts"] or 0)
                if lab_v > 0 or prt_v > 0:
                    w_rev = (lab_v * 0.70) + (prt_v * 0.30)
                else:
                    w_rev = float(svr["total_bill"] or 0) * 0.50
                sd_iso = normalize_date_iso(svr["job_card_date"])
                if w_rev > 0:
                    sv_bill_map.setdefault(rk, []).append((sd_iso, w_rev))

            cust_rows_all = conn.execute(
                """
                SELECT id, cce_name, reg_no, current_status, contacted_status,
                       f1_date, f2_due, f2_actual, f3_due, f3_actual,
                       cb1_date, cb1_actual, cb2_date, cb2_actual, cb3_date, cb3_actual,
                       appointment_date, first_appointment_date, resched_1_date, resched_2_date,
                       reentry_due_date, actual_service_date
                FROM customers
                """
            ).fetchall()
            overdue_map = _count_cce_overdue_pending_map(conn, target_date, cce_canon_map)

            def _compute_board(start_d, end_d):
                board = {}
                for k_low, cinfo in cce_info_map.items():
                    nm = cinfo["name"]
                    board[k_low] = {
                        "cce_name": nm,
                        "mobile": cinfo["mobile"],
                        "branch": cinfo["branch"],
                        "followup_type": cce_extra_map.get(k_low, ""),
                        "followups": 0,
                        "contacted": 0,
                        "appointments": 0,
                        "exact_appt_conv": 0,
                        "exact_first_conv": 0,
                        "exact_resched_conv": 0,
                        "shifted_appt_conv": 0,
                        "followup_only_conv": 0,
                        "arrived_conversions": 0,
                        "overdue_pending_cnt": overdue_map.get(k_low, 0),
                        "exact_appt_pct": 0.0,
                        "revenue": 0.0,
                        "conversion_pct": 0.0,
                        "plus_pts": 0.0,
                        "minus_pts": 0.0,
                        "score": 0.0,
                        "rank": 0,
                    }
                logs = conn.execute(
                    """
                    SELECT cce_name, contacted_status, to_stage, appointment_date, action_type
                    FROM followup_activity_logs
                    WHERE event_date >= ? AND event_date <= ?
                      AND LOWER(COALESCE(actor_role, '')) NOT IN ('system', 'super_admin')
                      AND LOWER(COALESCE(action_type, '')) NOT IN (
                          'promote_90d_deferred', 'service_done_sync', 'hold_90d_auto_sync',
                          'super_admin_status_override', 'complaint_create', 'cherry_pick_blocked'
                      )
                    """,
                    (start_d, end_d),
                ).fetchall()

                def _ensure_cce_ent(raw_name):
                    cn = _canon_staff_name(raw_name, cce_canon_map, fallback="")
                    if not cn or cn.lower() in ("unassigned", "cce", "system"):
                        return None
                    return board.get(cn.lower())

                for lg in logs:
                    ent = _ensure_cce_ent(lg["cce_name"])
                    if not ent:
                        continue
                    ent["followups"] += 1
                    cs_low = str(lg["contacted_status"] or "").strip().lower()
                    st_low = str(lg["to_stage"] or "").strip().lower()
                    if cs_low and not any(tok in cs_low for tok in non_contact_tokens):
                        ent["contacted"] += 1
                    elif "appointment" in st_low or "call back" in st_low or "other dealer" in cs_low or "local service" in cs_low or str(lg["appointment_date"] or "").strip():
                        ent["contacted"] += 1
                    if "appointment" in st_low or str(lg["appointment_date"] or "").strip():
                        ent["appointments"] += 1

                for cr in cust_rows_all:
                    conv_kind, _, act_d = _classify_cce_service_conversion(cr)
                    if not conv_kind or not act_d or not (start_d <= act_d <= end_d):
                        continue
                    ent = _ensure_cce_ent(cr["cce_name"])
                    if not ent:
                        continue
                    ent["arrived_conversions"] += 1
                    if conv_kind == "exact_first":
                        ent["exact_first_conv"] += 1
                        ent["exact_appt_conv"] += 1
                    elif conv_kind == "exact_resched":
                        ent["exact_resched_conv"] += 1
                        ent["exact_appt_conv"] += 1
                    elif conv_kind == "shifted_appt":
                        ent["shifted_appt_conv"] += 1
                    else:
                        ent["followup_only_conv"] += 1
                    rk = clean_vehicle_id(cr["reg_no"]).lower()
                    bills = sv_bill_map.get(rk, [])
                    matched_b = sum(b for sd, b in bills if not sd or (start_d <= sd <= end_d))
                    ent["revenue"] = round(ent["revenue"] + matched_b, 2)

                ranked = list(board.values())
                for item in ranked:
                    item["conv_quality_raw"] = (
                        (item["exact_appt_conv"] * 12.0)
                        + (item["shifted_appt_conv"] * 6.0)
                        + (item["followup_only_conv"] * 3.0)
                    )
                max_fu = max([x["followups"] for x in ranked] or [1]) or 1
                max_ap = max([x["appointments"] for x in ranked] or [1]) or 1
                max_cq = max([x["conv_quality_raw"] for x in ranked] or [1.0]) or 1.0
                max_rv = max([x["revenue"] for x in ranked] or [1.0]) or 1.0

                for item in ranked:
                    denom = max(item["contacted"], item["appointments"]) or item["followups"]
                    item["conversion_pct"] = min(100.0, round((item["appointments"] * 100.0 / denom), 1)) if denom else 0.0
                    appt_arrivals = item["exact_appt_conv"] + item["shifted_appt_conv"]
                    item["exact_appt_pct"] = round((item["exact_appt_conv"] * 100.0 / appt_arrivals), 1) if appt_arrivals else 0.0
                    item["followups_today"] = item["followups"]
                    item["contacted_today"] = item["contacted"]
                    item["appointments_today"] = item["appointments"]
                    item["raw_score"] = round(
                        item["followups"] * 1.0
                        + item["appointments"] * 4.0
                        + item["conv_quality_raw"]
                        + item["conversion_pct"] * 0.4
                        + (item["revenue"] / 500.0),
                        1,
                    )
                    if item["followups"] == 0 and item["appointments"] == 0 and item["arrived_conversions"] == 0:
                        item["plus_pts"] = 0.0
                        item["minus_pts"] = min(15.0, round(item["overdue_pending_cnt"] * 1.5, 1)) if start_d == target_date else 0.0
                        item["score"] = 0.0
                    else:
                        pts_calls = (item["followups"] / float(max_fu)) * 20.0
                        pts_appts = (item["appointments"] / float(max_ap)) * 20.0
                        pts_cq = (item["conv_quality_raw"] / float(max_cq)) * 25.0
                        pts_conv = min(15.0, (item["conversion_pct"] / 100.0) * 15.0)
                        pts_rev = (item["revenue"] / float(max_rv)) * 15.0
                        timely_bonus = 5.0 if item["overdue_pending_cnt"] == 0 else 0.0
                        plus_total = pts_calls + pts_appts + pts_cq + pts_conv + pts_rev + timely_bonus
                        minus_total = min(15.0, item["overdue_pending_cnt"] * 1.5)
                        item["plus_pts"] = round(plus_total, 1)
                        item["minus_pts"] = round(minus_total, 1)
                        item["score"] = round(min(100.0, max(0.0, plus_total - minus_total)), 1)

                ranked.sort(key=lambda x: (-x["score"], -x["exact_appt_conv"], -x["appointments"], -x["conversion_pct"], -x["followups"], x["cce_name"].lower()))
                for idx, item in enumerate(ranked, start=1):
                    item["rank"] = idx
                return ranked

            today_toppers = _compute_board(target_date, target_date)
            today_winner = today_toppers[0] if (today_toppers and (today_toppers[0]["followups"] > 0 or today_toppers[0]["score"] > 0)) else None
            as_on_date_board = _compute_board(month_start, target_date)
            as_on_date_top2 = as_on_date_board[:2]
            t_dt_obj = parse_date_obj(target_date) or datetime.now().date()
            is_month_end = (t_dt_obj + timedelta(days=1)).month != t_dt_obj.month
            prev_month_topper = None
            if is_month_end:
                pm_end = t_dt_obj.replace(day=1) - timedelta(days=1)
                pm_start = pm_end.replace(day=1)
                pm_board = _compute_board(pm_start.isoformat(), pm_end.isoformat())
                if pm_board and pm_board[0]["followups"] > 0 and pm_board[0]["score"] > 0:
                    prev_month_topper = pm_board[0]

            return jsonify({
                "status": "success",
                "date": target_date,
                "is_month_end": is_month_end,
                "ticker": today_toppers,
                "today_toppers": today_toppers,
                "as_on_date": as_on_date_board,
                "as_on_date_top2": as_on_date_top2,
                "today_winner": today_winner,
                "today_topper": today_winner,
                "prev_month_topper": prev_month_topper,
            })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



def _build_psf_vehicle_enrichment_maps(conn):
    """Build vehicle, customer & technician lookup maps so PSF cards always show Advisor/Tech/Rating."""
    sv_det_reg, sv_det_frame = build_sv_latest_details_map(conn)
    sv_psf_by_key = {}
    sv_psf_by_jc = {}
    for sr in conn.execute(
        """
        SELECT reg_no, frame_no, job_card_date, delivery_date, advisor_name, technician_name,
               psf_rating, psf_status, psf_date, branch, resolved_branch,
               mobile, mobile_1, mobile_2, customer_mobile_1, customer_mobile_2, customer_mobile_3, customer_mobile_4
        FROM service_vehicles
        WHERE COALESCE(is_pdi, 0) = 0
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
        ORDER BY COALESCE(has_s605, 0) DESC, job_card_date DESC, id DESC
        """
    ).fetchall():
        d_sr = dict(sr)
        rk = clean_vehicle_id(sr["reg_no"]).lower()
        fk = clean_vehicle_id(sr["frame_no"]).lower()
        jc_iso = normalize_date_iso(sr["job_card_date"]) or str(sr["job_card_date"] or "").strip()
        for vk in (rk, fk):
            if not vk:
                continue
            cur = sv_psf_by_key.get(vk)
            if not cur:
                sv_psf_by_key[vk] = dict(d_sr)
            else:
                for fld in ("advisor_name", "technician_name", "psf_rating", "psf_status", "psf_date", "delivery_date", "resolved_branch", "branch"):
                    if not str(cur.get(fld) or "").strip() and str(d_sr.get(fld) or "").strip():
                        cur[fld] = d_sr[fld]
            if jc_iso and (vk, jc_iso) not in sv_psf_by_jc:
                sv_psf_by_jc[(vk, jc_iso)] = dict(d_sr)

    cust_det_map = {}
    cust_mobs_map = {}
    for cmr in conn.execute(
        "SELECT reg_no, frame_no, mobile_1, mobile_2, mobile_3, mobile_4, prev_service_advisor, prev_service_technician, psf_advisor, psf_technician, psf_rating, branch FROM customers ORDER BY id DESC"
    ).fetchall():
        m_list = [clean_mobile_str(cmr[mc]) for mc in ("mobile_1", "mobile_2", "mobile_3", "mobile_4") if clean_mobile_str(cmr[mc])]
        d_cm = dict(cmr)
        for vk in (clean_vehicle_id(cmr["reg_no"]).lower(), clean_vehicle_id(cmr["frame_no"]).lower()):
            if not vk:
                continue
            if m_list:
                cust_mobs_map.setdefault(vk, []).extend(m_list)
            if vk not in cust_det_map:
                cust_det_map[vk] = d_cm

    tech_map = get_tech_mobile_lookup(conn)
    tech_alnum_map = {re.sub(r"[^a-z0-9]+", "", k): v for k, v in tech_map.items() if re.sub(r"[^a-z0-9]+", "", k)}
    return sv_det_reg, sv_det_frame, sv_psf_by_key, sv_psf_by_jc, cust_det_map, cust_mobs_map, tech_map, tech_alnum_map


def _enrich_psf_card_dict(d, maps):
    """Cross-fill advisor_name, technician_name, rating, branch & technician_mobile on a PSF card."""
    sv_det_reg, sv_det_frame, sv_psf_by_key, sv_psf_by_jc, cust_det_map, cust_mobs_map, tech_map, tech_alnum_map = maps
    rk = clean_vehicle_id(d.get("reg_no")).lower()
    fk = clean_vehicle_id(d.get("frame_no")).lower()
    jc_iso = normalize_date_iso(d.get("jc_date")) or str(d.get("jc_date") or "").strip()
    sv_jc = (sv_psf_by_jc.get((rk, jc_iso)) if rk and jc_iso else None) or (sv_psf_by_jc.get((fk, jc_iso)) if fk and jc_iso else None) or {}
    sv_lat = (sv_psf_by_key.get(rk) if rk else None) or (sv_psf_by_key.get(fk) if fk else None) or {}
    sv_det = (sv_det_reg.get(rk) if rk else None) or (sv_det_frame.get(fk) if fk else None) or {}
    cm = (cust_det_map.get(rk) if rk else None) or (cust_det_map.get(fk) if fk else None) or {}

    if not str(d.get("advisor_name") or "").strip():
        d["advisor_name"] = (
            str(sv_jc.get("advisor_name") or "").strip()
            or str(sv_lat.get("advisor_name") or "").strip()
            or str(sv_det.get("prev_service_advisor") or "").strip()
            or str(cm.get("psf_advisor") or cm.get("prev_service_advisor") or "").strip()
            or str(d.get("original_advisor") or "").strip()
        )
    if not str(d.get("technician_name") or "").strip():
        d["technician_name"] = (
            str(sv_jc.get("technician_name") or "").strip()
            or str(sv_lat.get("technician_name") or "").strip()
            or str(sv_det.get("prev_service_technician") or "").strip()
            or str(cm.get("psf_technician") or cm.get("prev_service_technician") or "").strip()
        )
    cur_rat = str(d.get("rating") or "").strip()
    if not cur_rat or cur_rat == "-":
        d["rating"] = (
            str(sv_jc.get("psf_rating") or "").strip()
            or str(sv_lat.get("psf_rating") or "").strip()
            or str(cm.get("psf_rating") or "").strip()
        )
    if not str(d.get("branch") or "").strip():
        d["branch"] = (
            str(sv_jc.get("resolved_branch") or sv_jc.get("branch") or "").strip()
            or str(sv_lat.get("resolved_branch") or sv_lat.get("branch") or "").strip()
            or str(cm.get("branch") or "").strip()
        )

    sv_mobs = [
        clean_mobile_str(src.get(mf))
        for src in (sv_jc, sv_lat)
        for mf in ("mobile", "mobile_1", "mobile_2", "customer_mobile_1", "customer_mobile_2", "customer_mobile_3", "customer_mobile_4")
    ]
    raw_mobs = [clean_mobile_str(d.get("mobile"))] + sv_mobs + (cust_mobs_map.get(rk, []) if rk else []) + (cust_mobs_map.get(fk, []) if fk else [])
    d["all_mobiles"] = list(dict.fromkeys([m for m in raw_mobs if m]))
    if not d.get("mobile") and d["all_mobiles"]:
        d["mobile"] = d["all_mobiles"][0]
    t_key = str(d.get("technician_name") or "").strip().lower()
    t_alnum = re.sub(r"[^a-z0-9]+", "", t_key)
    t_info = tech_map.get(t_key) or (tech_alnum_map.get(t_alnum) if t_alnum else {}) or {}
    d["technician_mobile"] = str(t_info.get("mobile") or "")
    return d


@followup_bp.route("/api/psf_cards", methods=["GET"])
def api_get_psf_cards():
    """Return Advisor PSF Cards with 72h SLA, 3h/15h Not Started flags, Ageing, and no-phone Tech WA messages."""
    role = str(request.args.get("role") or session.get("user_role") or "").strip().lower()
    if role == "cce":
        return jsonify({"status": "success", "cards": [], "advisors": []})
    user_name = str(request.args.get("user") or session.get("user_name") or "").strip()
    advisor_filter = user_name if role == "advisor" else str(request.args.get("advisor") or "").strip()
    status_filter = str(request.args.get("status") or "").strip().lower()
    init_db()
    try:
        from service_schedule import get_active_message_template, render_template_placeholders
        now_dt = datetime.now()
        with db_session() as conn:
            psf_cutoff = get_psf_cutoff_date(conn=conn)
            sql = "SELECT * FROM psf_cards WHERE COALESCE(NULLIF(TRIM(delivery_date), ''), NULLIF(TRIM(psf_date), ''), TRIM(jc_date), '') >= ?"
            params = [psf_cutoff]
            if status_filter and status_filter != "all":
                sql += " AND LOWER(TRIM(status)) = ?"
                params.append(status_filter)
            sql += " ORDER BY psf_date DESC, id DESC"
            maps = _build_psf_vehicle_enrichment_maps(conn)
            tpl_nc = get_active_message_template("psf_not_contactable", "Customer")
            tpl_cb = get_active_message_template("psf_callback_freepd", "Customer")
            tpl_ap = get_active_message_template("psf_appt_confirmed", "Customer")
            tpl_t1 = get_active_message_template("psf_tech_complaint", "Technician")
            tpl_t2 = get_active_message_template("psf_tech_appt", "Technician")
            host_base = request.host_url.rstrip("/")

            adv_cmap, _ = _build_staff_canon_map(conn, "advisors")
            adv_filter_canon = _canon_staff_name(advisor_filter, adv_cmap, fallback=advisor_filter).lower() if advisor_filter else ""
            adv_names_set = {
                str(ar["name"] or "").strip()
                for ar in conn.execute("SELECT name FROM advisors ORDER BY name ASC").fetchall()
                if str(ar["name"] or "").strip()
            }
            cards = []
            status_counts = {"not_started": 0, "in_process": 0, "appointment_fixed": 0, "completed": 0}
            for r in conn.execute(sql, params).fetchall():
                d = _enrich_psf_card_dict(dict(r), maps)
                canon_adv = _canon_staff_name(d.get("advisor_name"), adv_cmap, fallback=str(d.get("advisor_name") or "").strip())
                if canon_adv:
                    d["advisor_name"] = canon_adv
                    adv_names_set.add(canon_adv)
                if adv_filter_canon and canon_adv.lower() != adv_filter_canon:
                    continue
                st_low = str(d.get("status") or "").strip().lower()
                is_closed = st_low.startswith("closed") or ("complet" in st_low) or ("resolv" in st_low)
                is_appt = ("appoint" in st_low) or bool(str(d.get("psf_appointment_date") or "").strip())
                created_dt = parse_dt_flexible(d.get("created_at")) or now_dt
                hours_elapsed = max(0.0, (now_dt - created_dt).total_seconds() / 3600.0)
                age_days = max(1, int(hours_elapsed // 24) + 1)
                age_bucket = "4-Day+" if age_days >= 4 else f"{age_days}-Day"
                has_fu = bool(str(d.get("first_followup_at") or "").strip()) or (st_low not in ("", "open"))
                if is_closed:
                    status_counts["completed"] += 1
                    d["psf_stage"] = "completed"
                elif is_appt:
                    status_counts["appointment_fixed"] += 1
                    d["psf_stage"] = "appointment_fixed"
                elif has_fu:
                    status_counts["in_process"] += 1
                    d["psf_stage"] = "in_process"
                else:
                    status_counts["not_started"] += 1
                    d["psf_stage"] = "not_started"
                d["is_completed"] = is_closed
                d["hours_elapsed"] = round(hours_elapsed, 1)
                d["sla_remaining_hours"] = 0.0 if is_closed else max(0.0, round(72.0 - hours_elapsed, 1))
                d["sla_breached"] = bool((not is_closed) and hours_elapsed > 72.0)
                d["age_days"] = age_days
                d["age_bucket"] = age_bucket
                d["not_started_3h"] = bool((not is_closed) and (not has_fu) and hours_elapsed >= 3.0)
                d["not_started_15h"] = bool((not is_closed) and (not has_fu) and hours_elapsed >= 15.0)

                ctx = {
                    "customer_name": d.get("customer_name") or "வாடிக்கையாளர்",
                    "vehicle_no": d.get("reg_no") or "",
                    "reg_no": d.get("reg_no") or "",
                    "model": d.get("model") or "TVS",
                    "due_date": d.get("delivery_date") or d.get("jc_date") or "-",
                    "advisor_name": d.get("advisor_name") or "Service Advisor",
                    "technician_name": d.get("technician_name") or "Technician",
                    "complaint_text": d.get("complaint_text") or "",
                    "appointment_date": d.get("psf_appointment_date") or "",
                    "branch": d.get("branch") or "Rathinam Nagar",
                    "appointment_link": f"{host_base}/revised_booking/{d.get('customer_id') or d.get('id')}?s={customer_link_sig(d.get('customer_id') or d.get('id'))}",
                }
                d["technician_wa_complaint_msg"] = render_template_placeholders(tpl_t1, ctx) if tpl_t1 else (
                    f"வணக்கம் {ctx['technician_name']},\nகடந்த {ctx['due_date']} அன்று சர்வீஸ் செய்த {ctx['vehicle_no']} ({ctx['model']}) வாகனத்திற்கு {ctx['customer_name']} PSF புகார் தெரிவித்துள்ளார்.\n• புகார்: {ctx['complaint_text']}\n• Advisor {ctx['advisor_name']} ஃபாலோ-அப் செய்கிறார்."
                )
                d["technician_wa_appt_msg"] = render_template_placeholders(tpl_t2, ctx) if tpl_t2 else (
                    f"வணக்கம் {ctx['technician_name']},\nPSF புகார் சரிசெய்ய {ctx['vehicle_no']} ({ctx['model']}) வாகனம் {ctx['appointment_date'] or '-'} அன்று வருகிறது.\n• புகார்: {ctx['complaint_text']}\n• Advisor: {ctx['advisor_name']}"
                )
                d["cust_not_contacted_msg"] = render_template_placeholders(tpl_nc, ctx) if tpl_nc else ""
                d["cust_callback_msg"] = render_template_placeholders(tpl_cb, ctx) if tpl_cb else ""
                d["cust_appt_msg"] = render_template_placeholders(tpl_ap, ctx) if tpl_ap else ""
                d["technician_wa_message"] = d["technician_wa_complaint_msg"]
                cards.append(d)

            # Batch-fetch PSF follow-up history logs in ONE query (zero N+1!)
            psf_hist_map = {}
            card_ids = [int(c["id"]) for c in cards if c.get("id")]
            if card_ids:
                try:
                    for idx_c in range(0, len(card_ids), 200):
                        chunk = card_ids[idx_c:idx_c + 200]
                        ph = ",".join("?" for _ in chunk)
                        for lg in conn.execute(
                            f"SELECT id, psf_card_id, action_type, status_after, reason, remarks, scheduled_date, actor_name, actor_role, created_at FROM psf_activity_logs WHERE psf_card_id IN ({ph}) ORDER BY created_at DESC, id DESC",
                            chunk,
                        ).fetchall():
                            psf_hist_map.setdefault(int(lg["psf_card_id"]), []).append({
                                "id": lg["id"],
                                "action_type": str(lg["action_type"] or ""),
                                "status_after": str(lg["status_after"] or ""),
                                "reason": str(lg["reason"] or ""),
                                "remarks": str(lg["remarks"] or ""),
                                "scheduled_date": str(lg["scheduled_date"] or ""),
                                "actor_name": str(lg["actor_name"] or ""),
                                "actor_role": str(lg["actor_role"] or ""),
                                "created_at": str(lg["created_at"] or ""),
                            })
                except Exception:
                    psf_hist_map = {}
            for c in cards:
                hist_list = psf_hist_map.get(int(c["id"]), [])
                c["followup_history"] = hist_list
                c["followup_attempts"] = max(len(hist_list), int(c.get("not_contacted_count") or 0))
        return jsonify({"status": "success", "cards": cards, "advisors": sorted(adv_names_set), "status_counts": status_counts})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@followup_bp.route("/api/psf_cards/action", methods=["POST"])
def api_psf_card_action():
    """Handle PSF calling actions, shared Free P&D booking, rare-case close request, and JC-gated final close."""
    data = request.get_json(silent=True) or {}
    card_id = data.get("id")
    action = str(data.get("action") or "").strip().lower()
    actor = str(data.get("actor_name") or "Advisor").strip()
    if not card_id or not action:
        return jsonify({"status": "error", "message": "id and action are required"}), 400
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    init_db()
    with db_session() as conn:
        card = conn.execute("SELECT * FROM psf_cards WHERE id = ?", (int(card_id),)).fetchone()
        if not card:
            return jsonify({"status": "error", "message": "PSF Card not found"}), 404
        c_dict = dict(card)
        first_fu = str(c_dict.get("first_followup_at") or "").strip() or now_str

        if action == "not_contacted":
            nc_reason = str(data.get("reason") or "Not Reachable").strip()
            nc_rem = str(data.get("remarks") or "").strip()
            if "wrong" in nc_reason.lower():
                return jsonify({"status": "error", "message": "Wrong Number is not allowed in PSF Flow!"}), 400
            last_psf_dt = parse_dt_flexible(c_dict.get("last_followup_at"))
            if last_psf_dt and abs((datetime.now() - last_psf_dt).total_seconds()) < 120:
                return jsonify({"status": "error", "message": "PSF Not Contacted already saved moments ago! Please wait at least 2 minutes before retrying."}), 400
            new_cnt = int(c_dict.get("not_contacted_count") or 0) + 1
            new_st = f"Not Contacted ({nc_reason}) - #{new_cnt}"
            old_rem_nc = str(c_dict.get("remarks") or "").strip()
            upd_rem_nc = (f"{old_rem_nc} | {nc_rem}".strip(" |") if (old_rem_nc and nc_rem) else (nc_rem or old_rem_nc))
            conn.execute(
                """
                UPDATE psf_cards
                SET not_contacted_count = ?, not_contacted_reason = ?, status = ?, remarks = ?,
                    first_followup_at = ?, last_followup_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_cnt, nc_reason, new_st, upd_rem_nc, first_fu, now_str, now_str, int(card_id)),
            )
            from db import log_psf_activity
            log_psf_activity(conn, card_id, "not_contacted", status_after=new_st, reason=nc_reason, remarks=nc_rem, actor_name=actor, actor_role=str(session.get("user_role") or "advisor"), created_at=now_str)
            return jsonify({"status": "success", "message": f"PSF marked {new_st} (No auto-close)."})

        if action == "callback":
            cb_dt = str(data.get("callback_date") or "").strip()
            rem = str(data.get("remarks") or "").strip()
            if not cb_dt:
                return jsonify({"status": "error", "message": "callback_date is required"}), 400
            ok_bd, err_bd = validate_not_backdated(cb_dt, "PSF Call Back Date")
            if not ok_bd:
                return jsonify({"status": "error", "message": err_bd}), 400
            ok_fh, err_fh = validate_future_horizon(cb_dt, "PSF Call Back Date", max_days=30)
            if not ok_fh:
                return jsonify({"status": "error", "message": err_fh}), 400
            new_st = f"Call Back ({cb_dt})"
            conn.execute(
                """
                UPDATE psf_cards
                SET callback_date = ?, status = ?, remarks = ?,
                    first_followup_at = ?, last_followup_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (cb_dt, new_st, rem, first_fu, now_str, now_str, int(card_id)),
            )
            from db import log_psf_activity
            log_psf_activity(conn, card_id, "callback", status_after=new_st, remarks=rem, scheduled_date=cb_dt, actor_name=actor, actor_role=str(session.get("user_role") or "advisor"), created_at=now_str)
            return jsonify({"status": "success", "message": f"PSF Call Back scheduled for {cb_dt}."})

        if action == "psf_appointment":
            appt_dt = str(data.get("appointment_date") or "").strip()
            pd_req = str(data.get("pd_required") or "No").strip()
            eff_br = normalize_branch_label(data.get("branch") or c_dict.get("branch") or "") or "Rathinam Nagar"
            rem = str(data.get("remarks") or "").strip()
            if not appt_dt:
                return jsonify({"status": "error", "message": "appointment_date is required"}), 400
            ok_bd, err_bd = validate_not_backdated(appt_dt, "PSF Appointment Date")
            if not ok_bd:
                return jsonify({"status": "error", "message": err_bd}), 400
            ok_fh, err_fh = validate_future_horizon(appt_dt, "PSF Appointment Date", max_days=30)
            if not ok_fh:
                return jsonify({"status": "error", "message": err_fh}), 400

            pd_id_val = c_dict.get("pd_id")
            assigned_cce = str(c_dict.get("assigned_cce") or "").strip()
            with pd_slot_transaction(conn):
                if pd_req in ("Yes", "ஆம்"):
                    p_dt = str(data.get("pd_pickup_dt") or appt_dt).strip()
                    d_dt = str(data.get("pd_drop_dt") or "").strip()
                    p_loc = str(data.get("pd_pickup_location") or "").strip()
                    d_loc = str(data.get("pd_dropping_location") or p_loc).strip()
                    p_d, p_s = extract_date_and_slot_12h(p_dt)
                    d_d, d_s = extract_date_and_slot_12h(d_dt) if d_dt else ("", "")
                    req_t_psf = "Pickup & Drop" if d_dt else "Pickup Only"
                    ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                        conn,
                        branch=eff_br,
                        pickup_date=p_d,
                        pickup_time=p_s,
                        drop_date=d_d,
                        drop_time=d_s,
                        pickup_required=True,
                        type_of_request=req_t_psf,
                        exclude_customer_id=c_dict.get("customer_id"),
                    )
                    if not ok_sch:
                        return jsonify({"status": "error", "message": err_sch}), code_sch

                    # Allocate CCE: existing followup CCE if any, else random active CCE in same branch
                    if not assigned_cce and c_dict.get("customer_id"):
                        cu_r = conn.execute("SELECT cce_name, f1_status FROM customers WHERE id = ?", (c_dict["customer_id"],)).fetchone()
                        if cu_r and str(cu_r["cce_name"] or "").strip() and str(cu_r["f1_status"] or "").strip():
                            assigned_cce = str(cu_r["cce_name"]).strip()
                    eff_br_norm = normalize_branch_label(eff_br) or eff_br
                    if not assigned_cce:
                        br_cces = [
                            str(r["name"]).strip()
                            for r in conn.execute("SELECT name, branch FROM cces WHERE COALESCE(is_left, 0) = 0 ORDER BY id ASC").fetchall()
                            if normalize_branch_label(r["branch"] or "").lower() == eff_br_norm.lower()
                        ]
                        if br_cces:
                            assigned_cce = br_cces[int(card_id) % len(br_cces)]

                    p_otp = generate_4digit_otp()
                    d_otp = generate_4digit_otp()
                    cur_pd = conn.execute(
                        """
                        INSERT INTO pickup_drop (
                            customer_id, reg_no, frame_no, customer_name, mobile_1, model,
                            branch, source, type_of_request, vehicle_condition,
                            pickup_req_time, drop_req_time, pickup_commitment_time, drop_commitment_time,
                            pickup_location, dropping_location,
                            pickup_km, drop_km, pickup_charge, drop_charge, total_pd_charge,
                            pickup_otp, drop_otp, pickup_status, drop_status,
                            booking_confirmation_status, allocated_advisor, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, ?, ?, 'Pending', 'Pending', 'Confirmed', ?, ?, ?)
                        """,
                        (
                            c_dict.get("customer_id"), c_dict.get("reg_no") or "", c_dict.get("frame_no") or "",
                            c_dict.get("customer_name") or "", c_dict.get("mobile") or "", c_dict.get("model") or "",
                            eff_br, f"PSF Complaint Pickup & Drop ({assigned_cce})", req_t_psf, "Running Condition",
                            p_dt, d_dt, format_commitment_window(p_dt), (format_commitment_window(d_dt) if d_dt else ""),
                            p_loc, d_loc, p_otp, d_otp, c_dict.get("advisor_name") or "", now_str, now_str,
                        ),
                    )
                    pd_id_val = cur_pd.lastrowid
                    if c_dict.get("customer_id") and assigned_cce:
                        conn.execute(
                            "UPDATE customers SET cce_name = COALESCE(NULLIF(TRIM(cce_name), ''), ?) WHERE id = ?",
                            (assigned_cce, c_dict["customer_id"]),
                        )

            new_st = f"PSF Appointment Created ({appt_dt})" + (" [Free P&D]" if pd_req in ("Yes", "ஆம்") else "")
            conn.execute(
                """
                UPDATE psf_cards
                SET psf_appointment_date = ?, pd_required = ?, pd_id = ?, assigned_cce = ?,
                    branch = ?, status = ?, remarks = ?,
                    first_followup_at = ?, last_followup_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (appt_dt, pd_req, pd_id_val, assigned_cce, eff_br, new_st, rem, first_fu, now_str, now_str, int(card_id)),
            )
            from db import log_psf_activity
            log_psf_activity(conn, card_id, "psf_appointment", status_after=new_st, reason=("Free P&D" if pd_req in ("Yes", "ஆம்") else "Walk-in"), remarks=rem, scheduled_date=appt_dt, actor_name=actor, actor_role=str(session.get("user_role") or "advisor"), created_at=now_str)
            return jsonify({"status": "success", "message": f"PSF Appointment saved! Free P&D CCE: {assigned_cce or 'N/A'}"})

        if action == "request_rare_close":
            c_reason = str(data.get("closure_reason") or "").strip()
            c_rem = str(data.get("closure_remarks") or "").strip()
            if not c_reason or not c_rem:
                return jsonify({"status": "error", "message": "Closure reason and remarks are required for Admin approval."}), 400
            conn.execute(
                """
                UPDATE psf_cards
                SET closure_reason = ?, closure_remarks = ?, admin_approval_status = 'pending',
                    status = 'Pending Admin Close Approval', first_followup_at = ?, last_followup_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (c_reason, c_rem, first_fu, now_str, now_str, int(card_id)),
            )
            from db import log_psf_activity
            log_psf_activity(conn, card_id, "request_rare_close", status_after="Pending Admin Close Approval", reason=c_reason, remarks=c_rem, actor_name=actor, actor_role=str(session.get("user_role") or "advisor"), created_at=now_str)
            return jsonify({"status": "success", "message": "Rare-case closure request sent to Admin / Super Admin for approval!"})

        if action == "final_close":
            if not str(c_dict.get("rework_jc_no") or "").strip() or not str(c_dict.get("rework_jc_closed_at") or "").strip():
                return jsonify({
                    "status": "error",
                    "message": "Cannot close PSF Card without opening & closing a Rework Job Card (JC)! Use Admin Rare-Case Approval if customer refuses.",
                }), 400
            rem = str(data.get("remarks") or "Customer Satisfied after Rework JC").strip()
            conn.execute(
                """
                UPDATE psf_cards
                SET status = 'Closed - Resolved', closure_reason = 'Rework JC Completed & Satisfied',
                    closure_remarks = ?, first_followup_at = ?, last_followup_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (rem, first_fu, now_str, now_str, int(card_id)),
            )
            from db import log_psf_activity
            log_psf_activity(conn, card_id, "final_close", status_after="Closed - Resolved", reason=f"Rework JC #{c_dict.get('rework_jc_no')}", remarks=rem, actor_name=actor, actor_role=str(session.get("user_role") or "advisor"), created_at=now_str)
            return jsonify({"status": "success", "message": f"PSF Card #{card_id} Final Closed (Resolved)!"})

        return jsonify({"status": "error", "message": f"Unsupported action '{action}'"}), 400


@followup_bp.route("/api/psf_cards/admin_close_action", methods=["POST"])
def api_psf_admin_close_action():
    """Admin / Super Admin approves or rejects rare-case PSF closure without JC."""
    data = request.get_json(silent=True) or {}
    card_id = data.get("id")
    decision = str(data.get("decision") or "").strip().lower()
    actor = str(data.get("actor_name") or "Admin").strip()
    role = str(data.get("role") or "").strip().lower()
    if role not in ("admin", "super_admin"):
        return jsonify({"status": "error", "message": "Only Admin or Super Admin can approve rare-case PSF closure!"}), 403
    if not card_id or decision not in ("approve", "reject"):
        return jsonify({"status": "error", "message": "id and valid decision (approve/reject) are required"}), 400
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as conn:
        card = conn.execute("SELECT * FROM psf_cards WHERE id = ?", (int(card_id),)).fetchone()
        if not card:
            return jsonify({"status": "error", "message": "PSF Card not found"}), 404
        if decision == "approve":
            cr = str(card["closure_reason"] or "Complaint Not Resolved Closed").strip()
            conn.execute(
                """
                UPDATE psf_cards
                SET admin_approval_status = 'approved', admin_approved_by = ?,
                    status = ?, updated_at = ?
                WHERE id = ?
                """,
                (actor, f"Closed - {cr}", now_str, int(card_id)),
            )
            from db import log_psf_activity
            log_psf_activity(conn, card_id, "admin_approve_close", status_after=f"Closed - {cr}", reason=cr, remarks=str(card["closure_remarks"] or ""), actor_name=actor, actor_role=role, created_at=now_str)
            return jsonify({"status": "success", "message": f"PSF Card #{card_id} approved & closed ({cr})."})
        conn.execute(
            """
            UPDATE psf_cards
            SET admin_approval_status = 'rejected', admin_approved_by = ?,
                status = 'Open', updated_at = ?
            WHERE id = ?
            """,
            (actor, now_str, int(card_id)),
        )
        from db import log_psf_activity
        log_psf_activity(conn, card_id, "admin_reject_close", status_after="Open", reason="Admin Rejected Rare Close", actor_name=actor, actor_role=role, created_at=now_str)
    return jsonify({"status": "success", "message": f"PSF Card #{card_id} rejected & returned to Advisor."})


@followup_bp.route("/api/psf_cards/sla_analytics", methods=["GET"])
def api_psf_sla_analytics():
    """Return 3h/15h Not Started, 72h SLA breached, and 1d/2d/3d/4d+ Ageing PSF summary & rows."""
    role = str(request.args.get("role") or session.get("user_role") or "").strip().lower()
    user_name = str(request.args.get("user") or session.get("user_name") or "").strip()
    advisor_filter = user_name if role == "advisor" else str(request.args.get("advisor") or "").strip()
    if role == "cce":
        return jsonify({"status": "error", "message": "Access restricted to Advisor / Admin / Super Admin"}), 403
    now_dt = datetime.now()
    with db_session() as conn:
        adv_cmap, _ = _build_staff_canon_map(conn, "advisors")
        adv_filter_canon = _canon_staff_name(advisor_filter, adv_cmap, fallback=advisor_filter).lower() if advisor_filter else ""
        psf_cutoff = get_psf_cutoff_date(conn=conn)
        sql = "SELECT * FROM psf_cards WHERE COALESCE(NULLIF(TRIM(delivery_date), ''), NULLIF(TRIM(psf_date), ''), TRIM(jc_date), '') >= ? AND LOWER(COALESCE(status, '')) NOT LIKE 'closed%' AND LOWER(COALESCE(status, '')) NOT LIKE '%complet%' AND LOWER(COALESCE(status, '')) NOT LIKE '%resolv%'"
        maps = _build_psf_vehicle_enrichment_maps(conn)
        rows = []
        for r in conn.execute(sql, [psf_cutoff]).fetchall():
            d = _enrich_psf_card_dict(dict(r), maps)
            canon_adv = _canon_staff_name(d.get("advisor_name"), adv_cmap, fallback=str(d.get("advisor_name") or "").strip())
            if canon_adv:
                d["advisor_name"] = canon_adv
            if adv_filter_canon and canon_adv.lower() != adv_filter_canon:
                continue
            rows.append(d)
    buckets = {"not_started_3h": [], "not_started_15h": [], "age_1d": [], "age_2d": [], "age_3d": [], "age_4d_plus": [], "sla_breached": [], "pending_admin": []}
    for d in rows:
        st_low = str(d.get("status") or "").strip().lower()
        created_dt = parse_dt_flexible(d.get("created_at")) or now_dt
        hrs = max(0.0, (now_dt - created_dt).total_seconds() / 3600.0)
        days = max(1, int(hrs // 24) + 1)
        has_fu = bool(str(d.get("first_followup_at") or "").strip()) or (st_low not in ("", "open"))
        d["hours_elapsed"] = round(hrs, 1)
        if not has_fu and hrs >= 3.0:
            buckets["not_started_3h"].append(d)
        if not has_fu and hrs >= 15.0:
            buckets["not_started_15h"].append(d)
        if hrs > 72.0:
            buckets["sla_breached"].append(d)
        if str(d.get("admin_approval_status") or "").lower() == "pending":
            buckets["pending_admin"].append(d)
        if days == 1:
            buckets["age_1d"].append(d)
        elif days == 2:
            buckets["age_2d"].append(d)
        elif days == 3:
            buckets["age_3d"].append(d)
        else:
            buckets["age_4d_plus"].append(d)
    return jsonify({
        "status": "success",
        "counts": {k: len(v) for k, v in buckets.items()},
        "buckets": buckets,
    })


@followup_bp.route("/api/psf_cards/update", methods=["POST"])
def api_update_psf_card():
    data = request.get_json() or {}
    card_id = data.get("id")
    new_status = str(data.get("status") or "").strip()
    if not card_id or not new_status:
        return jsonify({"status": "error", "message": "id and status are required!"}), 400
    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as conn:
            conn.execute(
                "UPDATE psf_cards SET status = ?, updated_at = ? WHERE id = ?",
                (new_status, now_str, card_id),
            )
        return jsonify({"status": "success", "message": f"PSF Card #{card_id} updated to {new_status}!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/admin/blacklist_audit", methods=["GET"])
def api_get_blacklist_audit():
    init_db()
    status_f = str(request.args.get("status") or "").strip().lower()
    try:
        with db_session() as conn:
            sql = "SELECT * FROM blacklisted_reentry_audit"
            params = []
            if status_f and status_f != "all":
                sql += " WHERE LOWER(TRIM(verification_status)) = ?"
                params.append(status_f)
            sql += " ORDER BY id DESC LIMIT 300"
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        return jsonify({"status": "success", "rows": rows})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/admin/blacklist_audit/resolve", methods=["POST"])
def api_resolve_blacklist_audit():
    data = request.get_json() or {}
    audit_id = data.get("id")
    action = str(data.get("action") or "").strip().lower()
    note = str(data.get("explanation_note") or "").strip()
    actor = str(data.get("actor_name") or "Admin").strip()
    if not audit_id or not action:
        return jsonify({"status": "error", "message": "id and action are required!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as conn:
            row = conn.execute("SELECT * FROM blacklisted_reentry_audit WHERE id = ?", (audit_id,)).fetchone()
            if not row:
                return jsonify({"status": "error", "message": "Audit record not found!"}), 404

            if action == "approve_unblacklist":
                new_status = "Mobile Updated & Unblacklisted"
                first_new = str(row["new_mobiles"] or "").split(",")[0].strip()
                if row["customer_id"]:
                    conn.execute(
                        """
                        UPDATE customers
                        SET blacklist_status = '',
                            dropped_reason = '',
                            mobile_1 = CASE WHEN ? != '' THEN ? ELSE mobile_1 END,
                            current_status = 'Not Started',
                            remarks = TRIM(COALESCE(remarks, '') || ' | [Unblacklisted via Audit: ' || ? || ']'),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (first_new, first_new, now_str, now_str, row["customer_id"]),
                    )
            elif action == "verify_genuine":
                new_status = "Verified - Genuine"
            else:
                new_status = "Kept Blacklisted"

            conn.execute(
                """
                UPDATE blacklisted_reentry_audit
                SET verification_status = ?, explanation_note = ?, resolved_by = ?, resolved_at = ?
                WHERE id = ?
                """,
                (new_status, note, actor, now_str, audit_id),
            )
        return jsonify({"status": "success", "message": f"Audit #{audit_id} updated: {new_status}"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/stock/allocate_advisor", methods=["POST"])
def api_stock_allocate_advisor():
    """Allocate an Advisor to an unallocated S604 In-Stock vehicle."""
    data = request.get_json() or {}
    sv_id = data.get("sv_id")
    advisor_name = str(data.get("advisor_name") or "").strip()
    if not sv_id or not advisor_name:
        return jsonify({"status": "error", "message": "sv_id and advisor_name are required!"}), 400
    init_db()
    try:
        with db_session() as conn:
            sv_r = conn.execute("SELECT branch, jc_no FROM service_vehicles WHERE id = ?", (sv_id,)).fetchone()
            adv_r = conn.execute("SELECT branch FROM advisors WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) LIMIT 1", (advisor_name,)).fetchone()
            if sv_r and adv_r:
                sv_br = normalize_branch_label(sv_r["branch"] or resolve_branch_from_jc_no(sv_r["jc_no"]) or "")
                adv_br = normalize_branch_label(adv_r["branch"] or "")
                if sv_br and adv_br and sv_br.lower() != adv_br.lower():
                    return jsonify({
                        "status": "error",
                        "message": f"Strict Branch Rule: Advisor '{advisor_name}' ({adv_br}) cannot be assigned to {sv_br} vehicle!",
                    }), 400
            conn.execute(
                "UPDATE service_vehicles SET advisor_name = ? WHERE id = ?",
                (advisor_name, sv_id),
            )
        invalidate_analytics_cache()
        return jsonify({"status": "success", "message": f"Stock vehicle #{sv_id} allocated to {advisor_name}!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==============================================================================
# P&D MANPOWER ALLOCATION (TODAY / NEXT DAY, CHECKBOXES, TEMP REMOVE, DROPPING SYNC)
# ==============================================================================

def _parse_hhmm_minutes(t_str):
    s = str(t_str or "").strip().upper()
    if not s:
        return None
    m = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)?", s)
    if not m:
        return None
    hr = int(m.group(1))
    mn = int(m.group(2))
    ap = m.group(3) or ""
    if ap == "PM" and hr < 12:
        hr += 12
    elif ap == "AM" and hr == 12:
        hr = 0
    return hr * 60 + mn


@followup_bp.route("/api/pickup_drop/manpower_state", methods=["GET"])
def api_pd_manpower_state():
    """Return Today & Next Day P&D Manpower checkboxes (branch-filtered), stepwise Add pools, and 5:00 PM warning."""
    now_dt = datetime.now()
    today_iso = now_dt.strftime("%Y-%m-%d")
    next_day_iso = skip_sunday_date(now_dt.date() + timedelta(days=1)).strftime("%Y-%m-%d")
    req_date = normalize_date_iso(str(request.args.get("date") or "").strip()) or next_day_iso
    if req_date not in (today_iso, next_day_iso):
        req_date = next_day_iso
    branch_f = normalize_branch_label(str(request.args.get("branch") or "").strip())
    cce_name = str(request.args.get("cce_name") or "CCE").strip()

    init_db()
    try:
        with db_session() as conn:
            scope_key = f"pd_manpower:{branch_f or 'All'}:{req_date}"
            sel_row = conn.execute("SELECT selected_names FROM allocation_selections WHERE scope_key = ?", (scope_key,)).fetchone()
            if not sel_row and branch_f:
                sel_row = conn.execute("SELECT selected_names FROM allocation_selections WHERE scope_key = ?", (f"pd_manpower:All:{req_date}",)).fetchone()
            selected_raw_list = _parse_saved_names_raw(sel_row["selected_names"]) if sel_row else []
            selected_set = {x.strip().lower() for x in selected_raw_list}

            excl_rows = conn.execute(
                "SELECT staff_name, removed_at, replaced_by, replace_after_time FROM pd_daily_exclusions WHERE target_date = ?",
                (req_date,),
            ).fetchall()
            excluded_map = {str(r["staff_name"] or "").strip().lower(): dict(r) for r in excl_rows}

            all_techs = conn.execute("SELECT name, branch, designation, mobile, status FROM technicians ORDER BY id ASC").fetchall()
            pd_staff = []
            asst_techs = []
            add_step1_pd = []
            add_step2_asst = []
            add_step3_tech = []

            for t in all_techs:
                if str(t["status"] or "Active").strip().lower() != "active":
                    continue
                t_br = normalize_branch_label(t["branch"] or "")
                if branch_f and t_br and t_br.lower() != branch_f.lower():
                    continue
                nm = str(t["name"] or "").strip()
                nl = nm.lower()
                desig = str(t["designation"] or "Technician").strip()
                dl = desig.lower()
                is_sel = nl in selected_set
                is_excl = nl in excluded_map
                item = {
                    "name": nm, "branch": t_br, "designation": desig,
                    "mobile": str(t["mobile"] or "").strip(),
                    "checked": is_sel and not is_excl,
                    "excluded_today": is_excl,
                }
                if "pickup" in dl or "drop" in dl or "breakdown" in dl:
                    pd_staff.append(item)
                    if not is_sel and not is_excl:
                        add_step1_pd.append(item)
                elif "assistant" in dl:
                    asst_techs.append(item)
                    if not is_sel and not is_excl:
                        add_step2_asst.append(item)
                else:
                    if not is_sel and not is_excl:
                        add_step3_tech.append(item)

            # Check 5:00 PM Next-Day Reminder
            nxt_sel = conn.execute(
                "SELECT COUNT(*) AS c FROM allocation_selections WHERE scope_key LIKE ? AND TRIM(COALESCE(selected_names, '')) != ''",
                (f"pd_manpower:%:{next_day_iso}",),
            ).fetchone()["c"]
            is_after_5pm = now_dt.hour >= 17
            admin_rows = conn.execute("SELECT name, COALESCE(NULLIF(official_mobile, ''), mobile) AS mobile FROM admins ORDER BY id ASC").fetchall()
            warn_msg = f"நாளைக்கு ({next_day_iso}) Pickup & Drop-க்கு manpower allot பண்ணவில்லை, Pickup & Drop manpower allot பண்ணவும் — {cce_name}"
            admin_wa = [
                {"name": r["name"], "mobile": clean_mobile_str(r["mobile"]), "wa_url": f"https://wa.me/91{clean_mobile_str(r['mobile'])[-10:]}?text={quote(warn_msg)}"}
                for r in admin_rows if clean_mobile_str(r["mobile"])
            ]

        return jsonify({
            "status": "success",
            "today_iso": today_iso,
            "next_day_iso": next_day_iso,
            "active_date": req_date,
            "branch": branch_f or "All",
            "pd_staff": pd_staff,
            "assistant_techs": asst_techs,
            "add_pools": {"step1_pd": add_step1_pd, "step2_asst": add_step2_asst, "step3_tech": add_step3_tech},
            "selected_names": [x for x in selected_raw_list if x.strip().lower() not in excluded_map],
            "excluded_today": list(excluded_map.values()),
            "is_tomorrow_allotted": nxt_sel > 0,
            "show_5pm_cce_reminder": bool(is_after_5pm and nxt_sel == 0),
            "cce_reminder_text": warn_msg,
            "admin_wa_links": admin_wa,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/pickup_drop/save_day_manpower", methods=["POST"])
def api_pd_save_day_manpower():
    """
    Save Today or Next Day P&D Manpower checkboxes, auto-inherit Dropping from Pickup,
    and handle temporary One-Day-Only Remove + Time-After replacement on Dropping.
    """
    data = request.get_json() or {}
    now_dt = datetime.now()
    today_iso = now_dt.strftime("%Y-%m-%d")
    next_day_iso = skip_sunday_date(now_dt.date() + timedelta(days=1)).strftime("%Y-%m-%d")
    target_date = normalize_date_iso(str(data.get("date") or "").strip()) or next_day_iso
    if target_date not in (today_iso, next_day_iso):
        return jsonify({"status": "error", "message": "Only Today and Next Day dates are allowed for P&D allocation!"}), 400

    branch_f = normalize_branch_label(str(data.get("branch") or "").strip())
    action = str(data.get("action") or "save").strip().lower()
    selected_names = [str(x).strip() for x in (data.get("selected_names") or []) if str(x).strip()]
    removed_staff = str(data.get("removed_staff") or "").strip()
    replacement_staff = str(data.get("replacement_staff") or "").strip()
    replace_after_time = str(data.get("replace_after_time") or now_dt.strftime("%H:%M")).strip()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    init_db()
    try:
        with db_session() as conn:
            scope_key = f"pd_manpower:{branch_f or 'All'}:{target_date}"
            if action == "remove_today":
                cur_sel = conn.execute("SELECT selected_names FROM allocation_selections WHERE scope_key = ?", (scope_key,)).fetchone()
                cur_list = _parse_saved_names_raw(cur_sel["selected_names"]) if cur_sel else []
                to_excl = [removed_staff] if removed_staff else cur_list
                for nm in to_excl:
                    conn.execute(
                        """
                        INSERT INTO pd_daily_exclusions (staff_name, target_date, branch, removed_at, replaced_by, replace_after_time)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(staff_name, target_date) DO UPDATE SET
                            removed_at = excluded.removed_at,
                            replaced_by = excluded.replaced_by,
                            replace_after_time = excluded.replace_after_time
                        """,
                        (nm, target_date, branch_f, now_str, replacement_staff, replace_after_time),
                    )
                new_list = [nm for nm in cur_list if nm.lower() not in {x.lower() for x in to_excl}]
                if replacement_staff and replacement_staff.lower() not in {x.lower() for x in new_list}:
                    new_list.append(replacement_staff)
                conn.execute(
                    """
                    INSERT INTO allocation_selections (scope_key, selected_names, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(scope_key) DO UPDATE SET selected_names = excluded.selected_names, updated_at = excluded.updated_at
                    """,
                    (scope_key, ", ".join(new_list), now_str),
                )

                # Time-After Replacement on Dropping ONLY (morning Pickups/completed trips stay untouched!)
                updated_drops = 0
                if removed_staff and replacement_staff:
                    cutoff_mins = _parse_hhmm_minutes(replace_after_time) or (now_dt.hour * 60 + now_dt.minute)
                    pd_rows = conn.execute(
                        "SELECT id, drop_req_time, allocated_drop_person, allocated_technician, drop_status FROM pickup_drop WHERE SUBSTR(COALESCE(drop_req_time, ''), 1, 10) = ?",
                        (target_date,),
                    ).fetchall()
                    for pr in pd_rows:
                        if str(pr["drop_status"] or "").lower() in ("completed", "dropped", "done"):
                            continue
                        dt_mins = _parse_hhmm_minutes(pr["drop_req_time"])
                        if dt_mins is not None and dt_mins <= cutoff_mins:
                            continue
                        cur_dp = str(pr["allocated_drop_person"] or pr["allocated_technician"] or "").strip()
                        if removed_staff.lower() in cur_dp.lower():
                            parts = [p.strip() for p in cur_dp.split(",") if p.strip()]
                            new_parts = [replacement_staff if p.lower() == removed_staff.lower() else p for p in parts]
                            conn.execute(
                                "UPDATE pickup_drop SET allocated_drop_person = ?, updated_at = ? WHERE id = ?",
                                (", ".join(new_parts), now_str, pr["id"]),
                            )
                            updated_drops += 1
                return jsonify({
                    "status": "success",
                    "updated_drops": updated_drops,
                    "message": f"Temporary One-Day removal applied for {target_date}. Updated {updated_drops} scheduled Drop(s) after {replace_after_time}.",
                })

            # Manual-Only mode: Save selected checkboxes ONLY (NO auto-allocation / NO round-robin overwrite!)
            conn.execute(
                """
                INSERT INTO allocation_selections (scope_key, list_type, branch, selected_names, updated_at)
                VALUES (?, 'pd_manpower', ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET selected_names = excluded.selected_names, updated_at = excluded.updated_at
                """,
                (scope_key, branch_f or "All", ", ".join(selected_names), now_str),
            )
            tech_scope_key = f"technician:{(branch_f or 'all').strip().lower()}:{target_date}"
            conn.execute(
                """
                INSERT INTO allocation_selections (scope_key, list_type, branch, selected_names, updated_at)
                VALUES (?, 'technician', ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET selected_names = excluded.selected_names, updated_at = excluded.updated_at
                """,
                (tech_scope_key, branch_f or "All", ", ".join(selected_names), now_str),
            )

            min_staff_req, max_conc = _compute_pd_min_staff_required(conn, target_date, branch_f)
            warn_msg = ""
            if len(selected_names) < min_staff_req:
                warn_msg = f"⚠️ {target_date}-க்கு ஒரே நேரத்தில் (60 நிமிட இடைவெளிக்குள்) {max_conc} வண்டிகள் உள்ளன — குறைந்தது {min_staff_req} பேர் தேவை (தற்போது {len(selected_names)} பேர் மட்டுமே தேர்வு செய்யப்பட்டனர்)!"

            # Collect nearby pickup locations (<= 4 km) for optional visual awareness only
            nearby_candidates = []
            pd_trips = conn.execute(
                """
                SELECT id, reg_no, frame_no, customer_name, branch,
                       pickup_req_time, pickup_status, pickup_otp_status, allocated_technician,
                       pickup_location, pickup_place_name, pickup_km
                FROM pickup_drop
                WHERE SUBSTR(COALESCE(pickup_req_time, ''), 1, 10) = ?
                ORDER BY id ASC
                """,
                (target_date,),
            ).fetchall()
            for tr in pd_trips:
                tr_br = normalize_branch_label(tr["branch"] or "")
                if branch_f and tr_br and tr_br.lower() != branch_f.lower():
                    continue
                p_st_l = str(tr["pickup_status"] or "").strip().lower()
                p_otp_l = str(tr["pickup_otp_status"] or "").strip().lower()
                if any(tok in p_st_l for tok in ("done", "picked", "complet", "deliver", "cancel", "drop")) or p_otp_l == "verified":
                    continue
                coords = extract_coords_from_location(tr["pickup_location"])
                nearby_candidates.append({
                    "pd_id": tr["id"],
                    "reg_no": tr["reg_no"] or tr["frame_no"] or "-",
                    "customer_name": tr["customer_name"] or "-",
                    "pickup_place": str(tr["pickup_place_name"] or "").strip(),
                    "pickup_km": float(tr["pickup_km"] or 0),
                    "allocated_technician": str(tr["allocated_technician"] or "").strip(),
                    "lat": coords[0] if coords else None,
                    "lng": coords[1] if coords else None,
                })

            nearby_clusters = []
            used_idx = set()
            for i in range(len(nearby_candidates)):
                if i in used_idx:
                    continue
                grp = [i]
                for j in range(i + 1, len(nearby_candidates)):
                    if j in used_idx:
                        continue
                    a, b = nearby_candidates[i], nearby_candidates[j]
                    same_place = bool(a["pickup_place"] and b["pickup_place"] and a["pickup_place"].lower() == b["pickup_place"].lower())
                    near_geo = bool(a["lat"] is not None and b["lat"] is not None and haversine_km(a["lat"], a["lng"], b["lat"], b["lng"]) <= 4.0)
                    if same_place or near_geo:
                        grp.append(j)
                if len(grp) >= 2:
                    for gi in grp:
                        used_idx.add(gi)
                    nearby_clusters.append({
                        "trip_count": len(grp),
                        "area_summary": " / ".join(sorted({nearby_candidates[k]["pickup_place"] or nearby_candidates[k]["reg_no"] for k in grp})),
                        "trips": [nearby_candidates[k] for k in grp],
                    })

        return jsonify({
            "status": "success",
            "allocated_trips": 0,
            "manual_only": True,
            "min_staff_required": min_staff_req,
            "max_concurrent_trips": max_conc,
            "min_staff_warning": warn_msg,
            "nearby_clusters": nearby_clusters,
            "message": f"Saved {len(selected_names)} staff for {target_date} ({branch_f or 'All'}). கீழே ஒவ்வொரு Pickup / Drop கார்டுக்கும் நீங்களே ஆட்களைத் தேர்வு செய்யவும்." + (f" {warn_msg}" if warn_msg else ""),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@followup_bp.route("/api/super_admin/override_status", methods=["POST"])
def api_super_admin_override_status():
    """Point 2: Super Admin ONLY status override / reverse with mandatory reason & clean field reset."""
    data = request.get_json() or {}
    role = str(session.get("user_role") or data.get("role") or "").strip().lower()
    actor = str(session.get("user_name") or data.get("actor_name") or "Super Admin").strip()
    row_index = data.get("row_index")
    target_status = str(data.get("target_status") or "").strip()
    reason = str(data.get("reason") or "").strip()
    target_date = str(data.get("target_date") or "").strip()

    from db import user_has_feature_perm
    with db_session() as _perm_conn:
        has_ov_perm = (role == "super_admin") or user_has_feature_perm(_perm_conn, role, actor, "status_override")
    if not has_ov_perm:
        return jsonify({"status": "error", "message": "Only Super Admin or authorized users (Status Override permission) can override Current Status!"}), 403
    if not row_index or not target_status:
        return jsonify({"status": "error", "message": "Customer ID and Target Status are required!"}), 400
    if not reason:
        return jsonify({"status": "error", "message": "Reason is mandatory to override or reverse Current Status!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            old_status = str(cust_row["current_status"] or "").strip()
            old_rem = str(cust_row["remarks"] or "").strip()
            audit_note = f"[{now_str}] Super Admin Status Override ({old_status or 'Pending'} -> {target_status}) | Reason: {reason} | By: {actor}"
            final_rem = f"{old_rem} | {audit_note}".strip(" |") if old_rem and old_rem.lower() != "nan" else audit_note

            updates = {"updated_at": now_str, "remarks": final_rem}
            tl = target_status.lower()
            if tl in ("pending", "not started", "fresh follow-up", "follow-up not started"):
                is_full_reset = (tl == "follow-up not started")
                clean_rem = f"[{now_str}] Super Admin Reset -> Follow-up Not Started | Remarks: {reason} | By: {actor}" if is_full_reset else final_rem
                updates.update({
                    "current_status": "Follow-up Not Started" if is_full_reset else "Pending",
                    "remarks": clean_rem,
                    "f1_date": "", "f1_status": "", "f2_due": "", "f2_actual": "", "f2_status": "",
                    "f3_due": "", "f3_actual": "", "f3_status": "",
                    "contacted_status": "", "cb1_date": "", "cb1_actual": "", "cb1_status": "",
                    "cb2_date": "", "cb2_actual": "", "cb2_status": "",
                    "cb3_date": "", "cb3_actual": "", "cb3_status": "",
                    "appointment_date": "", "appointment_status": "", "appointment_through": "",
                    "appointment_not_done_reason": "", "appointment_calling_date": "",
                    "resched_1_date": "", "resched_1_status": "", "resched_1_not_done_reason": "", "resched_1_calling_date": "",
                    "resched_2_date": "",
                    "reentry_creation_date": "", "reentry_creation_through": "", "reentry_due_date": "", "reentry_status": "",
                    "dropped_reason": "", "not_interested_reason": "", "actual_service_date": "", "local_service_date": "",
                    "out_of_station_type": "", "other_dealer_service_status": "", "blacklist_status": "",
                    "complaint_datetime": "", "customer_complaints": "", "complaint_status": "",
                    "advisor_calling_datetime": "", "advisor_calling_status": "",
                    "advisor_retry_1_datetime": "", "advisor_retry_1_status": "",
                    "advisor_retry_2_datetime": "", "advisor_retry_2_status": "",
                    "advisor_retry_3_datetime": "", "advisor_retry_3_status": "",
                    "advisor_action_taken": "", "dissatisfied_reason": "", "advisor_remarks": "",
                    "psf_source": "", "psf_rating": "", "psf_date": "", "psf_advisor": "", "psf_technician": "", "psf_branch": "",
                })
            elif tl == "1st call back":
                cb_dt = target_date or datetime.now().strftime("%Y-%m-%d 10:00 AM")
                updates.update({
                    "current_status": f"Call Back Scheduled ({cb_dt})",
                    "f1_status": "Contacted", "contacted_status": "Call Back",
                    "cb1_date": cb_dt, "cb1_actual": "", "cb1_status": "",
                    "cb2_date": "", "cb2_actual": "", "cb2_status": "",
                    "cb3_date": "", "cb3_actual": "", "cb3_status": "",
                    "appointment_date": "", "appointment_status": "", "appointment_not_done_reason": "",
                    "resched_1_date": "", "resched_1_status": "", "resched_1_not_done_reason": "", "resched_1_calling_date": "",
                    "resched_2_date": "", "resched_2_calling_date": "",
                    "reentry_creation_date": "", "reentry_creation_through": "", "reentry_due_date": "", "reentry_status": "",
                    "dropped_reason": "", "actual_service_date": "",
                })
            elif tl == "2nd call back":
                cb_dt = target_date or datetime.now().strftime("%Y-%m-%d 10:00 AM")
                updates.update({
                    "current_status": f"2nd Call Back Scheduled ({cb_dt})",
                    "f1_status": "Contacted", "contacted_status": "Call Back",
                    "cb1_status": "Call Back", "cb2_date": cb_dt, "cb2_actual": "", "cb2_status": "",
                    "cb3_date": "", "cb3_actual": "", "cb3_status": "",
                    "appointment_date": "", "appointment_status": "", "appointment_not_done_reason": "",
                    "resched_1_date": "", "resched_1_status": "", "resched_1_not_done_reason": "", "resched_1_calling_date": "",
                    "resched_2_date": "", "resched_2_calling_date": "",
                    "reentry_creation_date": "", "reentry_creation_through": "", "reentry_due_date": "", "reentry_status": "",
                    "dropped_reason": "", "actual_service_date": "",
                })
            elif tl == "3rd call back":
                cb_dt = target_date or datetime.now().strftime("%Y-%m-%d 10:00 AM")
                updates.update({
                    "current_status": f"3rd Call Back Scheduled ({cb_dt})",
                    "f1_status": "Contacted", "contacted_status": "Call Back",
                    "cb2_status": "Call Back", "cb3_date": cb_dt, "cb3_actual": "", "cb3_status": "",
                    "appointment_date": "", "appointment_status": "", "appointment_not_done_reason": "",
                    "resched_1_date": "", "resched_1_status": "", "resched_1_not_done_reason": "", "resched_1_calling_date": "",
                    "resched_2_date": "", "resched_2_calling_date": "",
                    "reentry_creation_date": "", "reentry_creation_through": "", "reentry_due_date": "", "reentry_status": "",
                    "dropped_reason": "", "actual_service_date": "",
                })
            elif tl == "appointment fixed":
                ap_dt = target_date or str(cust_row["appointment_date"] or "").strip() or (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d 10:00 AM")
                updates.update({
                    "current_status": f"Appointment Fixed ({ap_dt})",
                    "f1_status": str(cust_row["f1_status"] or "").strip() or "Contacted",
                    "f1_date": str(cust_row["f1_date"] or "").strip() or now_str,
                    "contacted_status": "Appointment Fixed",
                    "appointment_date": ap_dt,
                    "appointment_status": "Pending",
                    "appointment_calling_date": now_str,
                    "appointment_through": f"Super Admin Override ({actor})",
                    "appointment_not_done_reason": "",
                    "resched_1_date": "", "resched_1_status": "", "resched_1_not_done_reason": "", "resched_1_calling_date": "",
                    "resched_2_date": "", "resched_2_calling_date": "",
                    "reentry_creation_date": "", "reentry_creation_through": "", "reentry_due_date": "", "reentry_status": "",
                    "dropped_reason": "", "actual_service_date": "",
                })
            elif tl == "dropped / cancelled":
                updates.update({
                    "current_status": f"Dropped / Cancelled ({reason})",
                    "dropped_reason": reason,
                })
            else:
                updates["current_status"] = target_status

            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(f"UPDATE customers SET {set_sql} WHERE id = ?", list(updates.values()) + [cust_row["id"]])
            # If Super Admin overrides to a non-P&D stage (e.g. Follow-up Not Started, Call Back, Regular Appointment, Dropped),
            # clear any pending/online pickup_drop record so the customer does not remain stuck in P&D Booking/Confirmation.
            is_non_pd_override = tl in (
                "pending", "not started", "fresh follow-up", "follow-up not started",
                "1st call back", "2nd call back", "3rd call back", "appointment fixed", "dropped / cancelled",
            ) or not any(tok in tl for tok in ("pickup", "drop", "p&d", "otp verified"))
            if is_non_pd_override:
                pd_existing = get_existing_pickup_row(conn, cust_row)
                if pd_existing:
                    conn.execute("DELETE FROM pickup_drop WHERE id = ?", (pd_existing["id"],))
                    updates["pickup_drop_cleared"] = pd_existing["id"]
            if tl in ("follow-up not started", "not started"):
                conn.execute("DELETE FROM followup_activity_logs WHERE customer_id = ?", (cust_row["id"],))
            log_followup_transition(
                conn,
                cust_row,
                action_type="super_admin_status_override",
                actor_name=actor,
                actor_role=role or "admin",
                updates_applied=updates,
                notes=audit_note,
            )
        return jsonify({
            "status": "success",
            "row_index": cust_row["id"],
            "new_status": updates["current_status"],
            "message": f"Status updated to '{updates['current_status']}' & logged in Audit Trail.",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

def _classify_fuel_type(model_str):
    m = str(model_str or "").strip().upper()
    if re.search(r"\b(IQUBE|I-QUBE|ORBITER|TVS\s+X|ELECTRIC|EV)\b", m):
        return "EV"
    return "ICE"


def _workshop_job_bucket(raw_st, fuel_type="ICE"):
    s = str(raw_st or "").strip().lower()
    if "accident" in s:
        return "Accident Work"
    if "psf" in s:
        return "PSF"
    if "rework" in s or "running" in s or re.search(r"\br[\s/.\-]*repair\b", s):
        return "Running Repair / Rework"
    if "free" in s:
        return "Paid Service" if fuel_type == "EV" else "Free Service"
    return "Paid Service"


def _resolve_sv_delivery_status(sr):
    """Resolve canonical (del_iso, is_delivered) for a service_vehicles row.
    Rule: S605 Invoice (has_s605=1 / sheet_type='S605') counts as Delivered
    unless cancelled/reopened; S604 Closed with Closed Time also counts as Delivered;
    Unallocated, Allocated, WIP, and Job Completed without S605 remain in Open Stock."""
    keys = sr.keys() if hasattr(sr, "keys") else ()
    has_605 = bool(sr["has_s605"] or ("sheet_type" in keys and sr["sheet_type"] == "S605"))
    has_604 = bool(("has_s604" in keys and sr["has_s604"]) or ("sheet_type" in keys and sr["sheet_type"] == "S604"))
    jc_st_low = str(sr["jc_status"] or "").strip().lower() if "jc_status" in keys else ""
    if "cancel" in jc_st_low or "reopen" in jc_st_low:
        return "", False
    jc_iso = normalize_date_iso(sr["job_card_date"] or (sr["inflow_date"] if "inflow_date" in keys else ""))
    closed_iso = normalize_date_iso(sr["jc_closed_time"]) if ("jc_closed_time" in keys) else ""
    is_closed_604 = has_604 and (jc_st_low in ("closed", "jc closed", "job card closed")) and bool(closed_iso)
    if (not has_605) and (not is_closed_604):
        return "", False
    del_iso = normalize_date_iso(
        sr["delivery_date"]
        or (sr["jc_closed_time"] if (has_605 or is_closed_604) else "")
        or sr["veh_out_time"]
    )
    if closed_iso and (not del_iso or del_iso < closed_iso):
        del_iso = closed_iso
    vout_iso = normalize_date_iso(sr["veh_out_time"]) if has_605 else ""
    if has_605 and (not is_closed_604) and vout_iso and (not del_iso or del_iso < vout_iso):
        del_iso = vout_iso
    if has_605 and not del_iso:
        del_iso = jc_iso
    is_delivered = bool((has_605 or is_closed_604) and del_iso and (not jc_iso or del_iso >= jc_iso))
    return (del_iso, True) if is_delivered else ("", False)


def _build_sv_pd_jc_maps(conn):
    """Build lightweight reg/frame lookup of active S604/S904/S605 Job Cards for P&D status resolution."""
    by_reg = {}
    by_frame = {}
    cutoff_90d = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
    for sr in conn.execute(
        """
        SELECT reg_no, frame_no, jc_no, job_card_date, inflow_date, delivery_date,
               jc_closed_time, veh_in_time, veh_out_time, jc_status, sheet_type,
               COALESCE(has_s604, 0) AS has_s604,
               COALESCE(has_s904, 0) AS has_s904,
               COALESCE(has_s605, 0) AS has_s605
        FROM service_vehicles
        WHERE COALESCE(is_pdi, 0) = 0
          AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%pending%'
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%online%'
          AND (job_card_date >= ? OR inflow_date >= ?)
        ORDER BY COALESCE(has_s605, 0) DESC, job_card_date DESC, id DESC
        """,
        (cutoff_90d, cutoff_90d),
    ).fetchall():
        rk = clean_vehicle_id(sr["reg_no"]).lower()
        fk = clean_vehicle_id(sr["frame_no"]).lower()
        jc_d = parse_date_obj(sr["job_card_date"] or sr["inflow_date"])
        if not jc_d:
            continue
        stp = str(sr["sheet_type"] or "").strip().upper()
        has_605 = bool(sr["has_s605"] or stp == "S605")
        has_jc = bool(sr["has_s604"] or sr["has_s904"] or has_605 or stp in ("S604", "S904", "S605"))
        if not has_jc:
            continue
        del_iso, is_del = _resolve_sv_delivery_status(sr)
        jc_d_str = jc_d.strftime("%Y-%m-%d")
        item = {
            "jc_date": jc_d,
            "jc_iso": jc_d_str,
            "jc_no": str(sr["jc_no"] or "").strip(),
            "jc_status": str(sr["jc_status"] or "").strip(),
            "has_605": bool(has_605 or is_del),
            "veh_in": str(sr["veh_in_time"] or "").strip(),
            "del_iso": del_iso or jc_d_str,
        }
        if rk:
            by_reg.setdefault(rk, []).append(item)
        if fk:
            by_frame.setdefault(fk, []).append(item)
    return by_reg, by_frame


def _match_sv_for_pd(sv_by_reg, sv_by_frame, reg_no, frame_no, pd_anchor_raw, strict_on_or_after=False):
    """Return latest matching service_vehicles dict on/after pd_anchor (or -2d if no scheduled pickup date), if any."""
    rk = clean_vehicle_id(reg_no).lower()
    fk = clean_vehicle_id(frame_no).lower()
    cands = (sv_by_reg.get(rk, []) if rk else []) + (sv_by_frame.get(fk, []) if fk else [])
    if not cands:
        return None
    pd_anchor = parse_date_obj(pd_anchor_raw)
    min_delta = 0 if strict_on_or_after else -2
    best = None
    for c_sv in cands:
        if pd_anchor and (c_sv["jc_date"] - pd_anchor).days < min_delta:
            continue
        if best is None or (c_sv["has_605"] and not best["has_605"]) or c_sv["jc_date"] > best["jc_date"]:
            best = c_sv
    return best


def _iter_canonical_stock_entries(
    conn,
    ref_start="",
    ref_end="",
    branch_filter="",
    fuel_filter="All",
    staff_filter="",
    include_s605_only_deliveries=True,
):
    """Single canonical Stock engine shared by Workshop Stock, Advisor Stock, Stock Aging,
    Advisor Drilldown, Self Check, and DMS Stock Verify so all numbers remain 100% uniform."""
    today_iso = datetime.now().strftime("%Y-%m-%d")
    r_start = normalize_date_iso(ref_start) or today_iso
    r_end = normalize_date_iso(ref_end) or today_iso
    from db import get_dealer_default_branch
    _def_br_stk, _has_brs_stk = get_dealer_default_branch(conn)
    br_filter_norm = (normalize_branch_label(branch_filter) if branch_filter else "") if _has_brs_stk else ""
    ff_norm = str(fuel_filter or "All").strip().upper()
    st_filter_low = str(staff_filter or "").strip().lower()

    adv_canon_map = {}
    active_adv_names = []
    active_adv_low = {}
    for mr in conn.execute("SELECT name, dms_aliases FROM advisors ORDER BY id ASC").fetchall():
        nm = str(mr["name"] or "").strip()
        if not nm:
            continue
        active_adv_names.append(nm)
        active_adv_low[nm.lower()] = nm
        adv_canon_map[nm.lower()] = nm
        alnum_c = re.sub(r"[^a-z0-9]+", "", nm.lower())
        if alnum_c:
            adv_canon_map.setdefault(alnum_c, nm)
        for al in str(mr["dms_aliases"] or "").split(","):
            als = al.strip()
            if als:
                adv_canon_map[als.lower()] = nm
                alnum_a = re.sub(r"[^a-z0-9]+", "", als.lower())
                if alnum_a:
                    adv_canon_map.setdefault(alnum_a, nm)

    sv_adv_fallback_map = {}
    for avr in conn.execute(
        "SELECT reg_no, frame_no, advisor_name FROM service_vehicles WHERE TRIM(COALESCE(advisor_name, '')) != '' ORDER BY job_card_date DESC, id DESC"
    ).fetchall():
        anm = str(avr["advisor_name"] or "").strip()
        for ak in (clean_vehicle_id(avr["reg_no"]).lower(), clean_vehicle_id(avr["frame_no"]).lower()):
            if ak and ak not in sv_adv_fallback_map:
                sv_adv_fallback_map[ak] = anm

    rows = conn.execute(
        """
        SELECT id, jc_no, reg_no, frame_no, customer_name, mobile, mobile_1, model, job_card_date, inflow_date,
               delivery_date, veh_in_time, veh_out_time, jc_closed_time, job_completed_at,
               has_s604, COALESCE(has_s904, 0) AS has_s904, has_s605, sheet_type,
               service_type, advisor_name, technician_name, branch, resolved_branch, jc_status
        FROM service_vehicles
        WHERE (COALESCE(has_s604, 0) = 1 OR COALESCE(has_s904, 0) = 1 OR COALESCE(has_s605, 0) = 1 OR sheet_type IN ('S604', 'S904', 'S605'))
          AND COALESCE(is_pdi, 0) = 0
          AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%pending%'
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%online%'
        ORDER BY job_card_date DESC, id DESC
        """
    ).fetchall()

    entries = []
    rr_stk = 0
    for sr in rows:
        sheet_tp = str(sr["sheet_type"] or "").strip().upper()
        has_jc_src = bool(sr["has_s604"] or sheet_tp == "S604")
        jc_iso = normalize_date_iso(sr["job_card_date"] or sr["inflow_date"])
        if not jc_iso or jc_iso < STOCK_CUTOFF_DATE or jc_iso > r_end:
            continue

        del_iso, is_delivered = _resolve_sv_delivery_status(sr)
        if not has_jc_src:
            if not (include_s605_only_deliveries and is_delivered and r_start <= del_iso <= r_end):
                continue

        raw_adv = re.sub(r"\s+", " ", str(sr["advisor_name"] or "").strip())
        if not raw_adv:
            rk_s = clean_vehicle_id(sr["reg_no"]).lower()
            fk_s = clean_vehicle_id(sr["frame_no"]).lower()
            raw_adv = re.sub(r"\s+", " ", str(sv_adv_fallback_map.get(rk_s) or sv_adv_fallback_map.get(fk_s) or "").strip())

        eff_br = resolve_branch_by_jc_or_staff(
            conn, sr["jc_no"], "advisor", raw_adv, jc_iso,
            fallback_branch=sr["resolved_branch"] or sr["branch"] or "",
        ) or _def_br_stk
        if br_filter_norm and eff_br.lower() != br_filter_norm.lower():
            continue
        if st_filter_low and (not raw_adv or st_filter_low not in raw_adv.lower()):
            continue

        fuel = _classify_fuel_type(sr["model"])
        if ff_norm in ("ICE", "EV") and fuel != ff_norm:
            continue

        target_adv = ""
        if raw_adv:
            low_adv = raw_adv.lower()
            alnum_adv = re.sub(r"[^a-z0-9]+", "", low_adv)
            canon_raw = adv_canon_map.get(low_adv) or (adv_canon_map.get(alnum_adv) if alnum_adv else None) or raw_adv
            target_adv = active_adv_low.get(canon_raw.lower())
            if not target_adv and active_adv_names:
                target_adv = active_adv_names[rr_stk % len(active_adv_names)]
                rr_stk += 1
            target_adv = target_adv or canon_raw or raw_adv
        adv_stock_key = target_adv or "Unassigned"

        was_open_at_start = (jc_iso < r_start) and ((not is_delivered) or (del_iso >= r_start))
        is_inflow_in_rng = (r_start <= jc_iso <= r_end)
        is_del_in_rng = bool(is_delivered and r_start <= del_iso <= r_end)
        is_closing_open = has_jc_src and ((not is_delivered) or (del_iso > r_end))

        entries.append({
            "sv_id": sr["id"],
            "jc_no": str(sr["jc_no"] or "").strip(),
            "reg_no": str(sr["reg_no"] or "").strip(),
            "frame_no": str(sr["frame_no"] or "").strip(),
            "customer_name": str(sr["customer_name"] or "").strip(),
            "mobile": str(sr["mobile_1"] or sr["mobile"] or "").strip(),
            "model": str(sr["model"] or "").strip(),
            "service_type": str(sr["service_type"] or "").strip(),
            "jc_status": str(sr["jc_status"] or "").strip(),
            "veh_in_time": str(sr["veh_in_time"] or "").strip(),
            "veh_out_time": str(sr["veh_out_time"] or "").strip(),
            "jc_closed_time": str(sr["jc_closed_time"] or "").strip(),
            "job_completed_at": str(sr["job_completed_at"] or "").strip(),
            "technician_name": str(sr["technician_name"] or "").strip(),
            "has_s605": bool(sr["has_s605"] or sheet_tp == "S605"),
            "sheet_type": sheet_tp,
            "fuel": fuel,
            "job_type": _workshop_job_bucket(sr["service_type"], fuel_type=fuel),
            "raw_adv": raw_adv,
            "adv_stock_key": adv_stock_key,
            "eff_br": eff_br,
            "jc_iso": jc_iso,
            "del_iso": del_iso,
            "is_delivered": is_delivered,
            "has_jc_src": has_jc_src,
            "was_open_at_start": was_open_at_start,
            "is_inflow_in_rng": is_inflow_in_rng,
            "is_del_in_rng": is_del_in_rng,
            "is_closing_open": is_closing_open,
        })
    return entries, r_start, r_end


def _compute_workshop_stock_data(conn, fuel_filter="All", branch_filter="", from_date="", to_date=""):
    ff_norm = str(fuel_filter or "All").strip().upper()

    ice_types = ["Free Service", "Paid Service", "Running Repair / Rework", "PSF", "Accident Work"]
    ev_types = ["Paid Service", "Running Repair / Rework", "PSF", "Accident Work"]
    cols = [
        "open_1d", "open_2d", "open_3d", "open_gt3d", "open_total",
        "today_in",
        "del_today", "del_1d", "del_2d", "del_3d", "del_gt3d", "del_total",
        "close_today", "close_1d", "close_2d", "close_3d", "close_gt3d", "close_total",
    ]

    def _blank_row(fuel, jt, is_sub=False, is_grand=False):
        r = {"fuel": fuel, "job_type": jt, "is_sub": is_sub, "is_subtotal": is_sub, "is_grand": is_grand}
        for c in cols:
            r[c] = 0
        return r

    grid = {}
    for jt in ice_types:
        grid[("ICE", jt)] = _blank_row("ICE", jt)
    for jt in ev_types:
        grid[("EV", jt)] = _blank_row("EV", jt)

    detail_items = []
    entries, _, ref_end = _iter_canonical_stock_entries(
        conn,
        ref_start=from_date,
        ref_end=to_date,
        branch_filter=branch_filter,
        fuel_filter=fuel_filter,
        include_s605_only_deliveries=True,
    )
    ref_end_dt = parse_date_obj(ref_end) or datetime.now().date()

    for e in entries:
        jc_iso = e["jc_iso"]
        del_iso = e["del_iso"]
        is_delivered = e["is_delivered"]
        fuel = e["fuel"]
        jt = e["job_type"]

        jc_dt = parse_date_obj(jc_iso) or ref_end_dt
        del_dt = parse_date_obj(del_iso) if del_iso else None
        age_days = max(0, (ref_end_dt - jc_dt).days)
        turn_days = max(0, (del_dt - jc_dt).days) if del_dt else 0

        buckets = []
        row_obj = grid[(fuel, jt)]
        if e["was_open_at_start"]:
            ob = "open_1d" if age_days == 1 else ("open_2d" if age_days == 2 else ("open_3d" if age_days == 3 else "open_gt3d"))
            row_obj[ob] += 1
            row_obj["open_total"] += 1
            buckets.extend([ob, "open_total"])
        if e["is_inflow_in_rng"]:
            row_obj["today_in"] += 1
            buckets.append("today_in")
        if e["is_del_in_rng"]:
            db_k = "del_today" if turn_days == 0 else ("del_1d" if turn_days == 1 else ("del_2d" if turn_days == 2 else ("del_3d" if turn_days == 3 else "del_gt3d")))
            row_obj[db_k] += 1
            row_obj["del_total"] += 1
            buckets.extend([db_k, "del_total"])
        if e["is_closing_open"]:
            cb_k = "close_today" if age_days == 0 else ("close_1d" if age_days == 1 else ("close_2d" if age_days == 2 else ("close_3d" if age_days == 3 else "close_gt3d")))
            row_obj[cb_k] += 1
            row_obj["close_total"] += 1
            buckets.extend([cb_k, "close_total"])

        if buckets:
            detail_items.append({
                "reg_no": e["reg_no"],
                "frame_no": e["frame_no"],
                "customer_name": e["customer_name"],
                "model": e["model"],
                "fuel": fuel,
                "job_type": jt,
                "advisor": e["adv_stock_key"],
                "branch": e["eff_br"],
                "jc_no": e["jc_no"],
                "jc_date": jc_iso,
                "delivery_date": del_iso if is_delivered else "",
                "jc_status": e["jc_status"],
                "aging_days": age_days,
                "buckets": buckets,
            })

    out_rows = []
    grand = _blank_row("ALL", "Grand Total (ICE + EV)", is_grand=True)
    for f_grp, jt_list in (("ICE", ice_types), ("EV", ev_types)):
        if ff_norm in ("ICE", "EV") and f_grp != ff_norm:
            continue
        sub = _blank_row(f_grp, f"{f_grp} Total", is_sub=True)
        for jt in jt_list:
            r = grid[(f_grp, jt)]
            out_rows.append(r)
            for c in cols:
                sub[c] += r[c]
                grand[c] += r[c]
        out_rows.append(sub)
    if ff_norm not in ("ICE", "EV"):
        out_rows.append(grand)
    return out_rows, detail_items, ref_end


@followup_bp.route("/api/reports/workshop_stock/export", methods=["GET"])
def api_workshop_stock_export():
    fuel = str(request.args.get("fuel") or "ALL").strip().upper()
    job_type = str(request.args.get("job_type") or "ALL").strip()
    bucket = str(request.args.get("bucket") or "close_total").strip()
    branch_filter = str(request.args.get("branch") or "").strip()
    from_date = str(request.args.get("from_date") or "").strip()
    to_date = str(request.args.get("to_date") or "").strip()
    init_db()
    with db_session() as conn:
        _, items, today_iso = _compute_workshop_stock_data(
            conn, fuel_filter="All", branch_filter=branch_filter, from_date=from_date, to_date=to_date,
        )
    matched = []
    for it in items:
        if fuel not in ("", "ALL") and it["fuel"] != fuel:
            continue
        if job_type not in ("", "ALL") and "total" not in job_type.lower() and it["job_type"] != job_type:
            continue
        if bucket and bucket not in it["buckets"]:
            continue
        matched.append(it)

    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Regn No", "Frame No", "Customer Name", "Model", "Fuel (ICE/EV)", "Job Type", "Advisor", "Branch", "JC No", "In Date (JC Date)", "Delivery Date", "Aging Days"])
    for it in matched:
        w.writerow([it["reg_no"], it["frame_no"], it["customer_name"], it["model"], it["fuel"], it["job_type"], it["advisor"], it["branch"], it["jc_no"], it["jc_date"], it["delivery_date"], it["aging_days"]])
    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(
        csv_bytes,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=workshop_stock_{today_iso}_{bucket}.csv"},
    )


@followup_bp.route("/api/reports/workshop_6_core", methods=["GET"])
def api_workshop_6_core():
    from_date = normalize_date_iso(str(request.args.get("from_date") or "").strip())
    to_date = normalize_date_iso(str(request.args.get("to_date") or "").strip())
    branch_filter = str(request.args.get("branch") or "").strip()
    fuel_filter = str(request.args.get("fuel") or "All").strip()
    advisors_param = str(request.args.get("advisors") or "").strip()
    sel_advisors = {a.strip().lower() for a in advisors_param.split(",") if a.strip()} if advisors_param else set()
    br_filter_norm = normalize_branch_label(branch_filter) if branch_filter else ""

    init_db()
    with db_session() as conn:
        # Canonical advisor map
        adv_cmap = {}
        for mr in conn.execute("SELECT name, dms_aliases FROM advisors ORDER BY id ASC").fetchall():
            cn = str(mr["name"] or "").strip()
            if not cn:
                continue
            adv_cmap[cn.lower()] = cn
            for al in str(mr["dms_aliases"] or "").split(","):
                if al.strip():
                    adv_cmap[al.strip().lower()] = cn

        def _c_adv(raw_nm):
            s = re.sub(r"\s+", " ", str(raw_nm or "").strip())
            if not s or s.lower() == "unassigned":
                return "Unassigned"
            return adv_cmap.setdefault(s.lower(), s)

        # Report 1: As-on Live Workshop Stock
        r1_rows, _, r1_as_on = _compute_workshop_stock_data(
            conn, fuel_filter=fuel_filter, branch_filter=branch_filter, from_date=from_date, to_date=to_date,
        )

        # Report 2, 3, 5, 6 from S605
        slots = [f"{h:02d}:00-{h+1:02d}:00" for h in range(8, 20)]
        r2_adv = {}
        r3_grid = {}
        r5_adv = {}
        r6_buckets = {}
        all_adv_names = set()

        s605_rows = conn.execute(
            """
            SELECT jc_no, job_card_date, delivery_date, veh_in_time, veh_out_time, jc_closed_time,
                   service_type, model, advisor_name, branch, resolved_branch,
                   invoiced_parts, invoiced_labour, total_bill,
                   parts_discount, labour_disc, header_disc, is_amc, is_pdi
            FROM service_vehicles
            WHERE (COALESCE(has_s605, 0) = 1 OR sheet_type = 'S605')
              AND COALESCE(is_pdi, 0) = 0
              AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
            """
        ).fetchall()

        for r in s605_rows:
            jc_iso = normalize_date_iso(r["job_card_date"])
            del_iso = normalize_date_iso(r["jc_closed_time"] or r["delivery_date"] or r["veh_out_time"]) or jc_iso
            eff_br = resolve_branch_by_jc_or_staff(conn, r["jc_no"], "advisor", r["advisor_name"], jc_iso, fallback_branch=r["resolved_branch"] or r["branch"] or "") or "Rathinam Nagar"
            if br_filter_norm and eff_br.lower() != br_filter_norm.lower():
                continue
            adv = _c_adv(r["advisor_name"])
            all_adv_names.add(adv)
            fuel = _classify_fuel_type(r["model"])
            jt = _workshop_job_bucket(r["service_type"], fuel_type=fuel)

            # Report 2: Hourly S605 In (veh_in_time) & Delivered (veh_out_time)
            vin_dt = _parse_any_dt_safe(r["veh_in_time"])
            vout_dt = _parse_any_dt_safe(r["veh_out_time"])
            in_d_iso = vin_dt.strftime("%Y-%m-%d") if vin_dt else jc_iso
            out_d_iso = vout_dt.strftime("%Y-%m-%d") if vout_dt else del_iso
            if vin_dt and 8 <= vin_dt.hour < 20 and (not from_date or in_d_iso >= from_date) and (not to_date or in_d_iso <= to_date):
                sl = f"{vin_dt.hour:02d}:00-{vin_dt.hour+1:02d}:00"
                ra = r2_adv.setdefault(adv, {"advisor": adv, "in_slots": {s: 0 for s in slots}, "del_slots": {s: 0 for s in slots}, "in_total": 0, "del_total": 0})
                ra["in_slots"][sl] += 1
                ra["in_total"] += 1
            if vout_dt and 8 <= vout_dt.hour < 20 and (not from_date or out_d_iso >= from_date) and (not to_date or out_d_iso <= to_date):
                sl = f"{vout_dt.hour:02d}:00-{vout_dt.hour+1:02d}:00"
                ra = r2_adv.setdefault(adv, {"advisor": adv, "in_slots": {s: 0 for s in slots}, "del_slots": {s: 0 for s in slots}, "in_total": 0, "del_total": 0})
                ra["del_slots"][sl] += 1
                ra["del_total"] += 1

            # Reports 3, 5, 6: STRICTLY Delivery Date based!
            if not del_iso:
                continue
            if from_date and del_iso < from_date:
                continue
            if to_date and del_iso > to_date:
                continue

            parts = float(r["invoiced_parts"] or 0)
            labour = float(r["invoiced_labour"] or 0)
            tot = float(r["total_bill"] or (parts + labour))
            pdisc = float(r["parts_discount"] or 0)
            ldisc = float(r["labour_disc"] or 0)
            hdisc = float(r["header_disc"] or 0)
            is_amc_yes = str(r["is_amc"] or "").strip().lower() == "yes"

            # Report 3: Labor & Spares (Delivery Date Based, ICE & EV)
            r3_e = r3_grid.setdefault((fuel, jt), {"fuel": fuel, "job_type": jt, "count": 0, "labour": 0.0, "spares": 0.0, "total": 0.0})
            r3_e["count"] += 1
            r3_e["labour"] = round(r3_e["labour"] + labour, 2)
            r3_e["spares"] = round(r3_e["spares"] + parts, 2)
            r3_e["total"] = round(r3_e["total"] + tot, 2)

            # Report 5: Advisor-wise Revenue (ICE & EV)
            if not sel_advisors or adv.lower() in sel_advisors:
                a5 = r5_adv.setdefault(adv, {
                    "advisor": adv,
                    "ICE": {"count": 0, "labour": 0.0, "spares": 0.0, "total": 0.0},
                    "EV": {"count": 0, "labour": 0.0, "spares": 0.0, "total": 0.0},
                    "total": {"count": 0, "labour": 0.0, "spares": 0.0, "total": 0.0},
                })
                for k in (fuel, "total"):
                    a5[k]["count"] += 1
                    a5[k]["labour"] = round(a5[k]["labour"] + labour, 2)
                    a5[k]["spares"] = round(a5[k]["spares"] + parts, 2)
                    a5[k]["total"] = round(a5[k]["total"] + tot, 2)

            # Report 6: Discount Report (Free Service, Paid Service, AMC, Non-AMC)
            d_keys = []
            if jt == "Free Service":
                d_keys.append("Free Service")
            elif jt == "Paid Service":
                d_keys.append("Paid Service")
            d_keys.append("AMC" if is_amc_yes else "Non-AMC")
            for dk in d_keys:
                b6 = r6_buckets.setdefault(dk, {"category": dk, "count": 0, "labour_disc": 0.0, "spares_disc": 0.0, "header_disc": 0.0, "total_disc": 0.0})
                b6["count"] += 1
                b6["labour_disc"] = round(b6["labour_disc"] + ldisc, 2)
                b6["spares_disc"] = round(b6["spares_disc"] + pdisc, 2)
                b6["header_disc"] = round(b6["header_disc"] + hdisc, 2)
                b6["total_disc"] = round(b6["total_disc"] + ldisc + pdisc + hdisc, 2)

        # Report 4: Same-Day Delivery (S604 + S605 Combined, ICE & EV)
        r4_adv = {}
        r4_fuel = {
            "ICE": {"fuel": "ICE", "inflow": 0, "same_day": 0, "not_delivered": 0},
            "EV": {"fuel": "EV", "inflow": 0, "same_day": 0, "not_delivered": 0},
        }
        s604_rows = conn.execute(
            """
            SELECT jc_no, inflow_date, job_card_date, delivery_date, veh_in_time, veh_out_time, jc_closed_time,
                   model, advisor_name, branch, resolved_branch, has_s605, service_type, is_pdi, jc_status
            FROM service_vehicles
            WHERE (COALESCE(has_s604, 0) = 1 OR sheet_type = 'S604')
              AND COALESCE(is_pdi, 0) = 0
              AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
              AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
            """
        ).fetchall()
        for r in s604_rows:
            d_iso = normalize_date_iso(r["inflow_date"] or r["job_card_date"])
            if from_date and d_iso and d_iso < from_date:
                continue
            if to_date and d_iso and d_iso > to_date:
                continue
            eff_br = resolve_branch_by_jc_or_staff(conn, r["jc_no"], "advisor", r["advisor_name"], d_iso, fallback_branch=r["resolved_branch"] or r["branch"] or "") or "Rathinam Nagar"
            if br_filter_norm and eff_br.lower() != br_filter_norm.lower():
                continue
            adv = _c_adv(r["advisor_name"])
            fuel = _classify_fuel_type(r["model"])
            jc_d = normalize_date_iso(r["job_card_date"] or r["inflow_date"])
            del_d = normalize_date_iso(r["jc_closed_time"] or r["delivery_date"] or r["veh_out_time"])
            vin_d = _parse_any_dt_safe(r["veh_in_time"])
            vout_d = _parse_any_dt_safe(r["jc_closed_time"]) or _parse_any_dt_safe(r["veh_out_time"])
            is_sd = bool(r["has_s605"]) and ((vin_d and vout_d and vin_d.date() == vout_d.date()) or (jc_d and del_d and del_d == jc_d))

            r4_fuel[fuel]["inflow"] += 1
            if is_sd:
                r4_fuel[fuel]["same_day"] += 1
            else:
                r4_fuel[fuel]["not_delivered"] += 1

            a4 = r4_adv.setdefault(adv, {"advisor": adv, "ice_in": 0, "ice_sd": 0, "ev_in": 0, "ev_sd": 0, "total_in": 0, "total_sd": 0})
            if fuel == "EV":
                a4["ev_in"] += 1
                a4["ev_sd"] += (1 if is_sd else 0)
            else:
                a4["ice_in"] += 1
                a4["ice_sd"] += (1 if is_sd else 0)
            a4["total_in"] += 1
            a4["total_sd"] += (1 if is_sd else 0)

        zb_s30 = _scan_zero_billing_and_short30(conn, from_date=from_date, to_date=to_date, branch_filter=branch_filter)

    r2_bot_in = {s: sum(x["in_slots"][s] for x in r2_adv.values()) for s in slots}
    r2_bot_del = {s: sum(x["del_slots"][s] for x in r2_adv.values()) for s in slots}
    r3_order = [("ICE", "Free Service"), ("ICE", "Paid Service"), ("ICE", "Running Repair / Rework"), ("ICE", "PSF"), ("ICE", "Accident Work"),
                ("EV", "Paid Service"), ("EV", "Running Repair / Rework"), ("EV", "PSF"), ("EV", "Accident Work")]
    r3_rows = [r3_grid.get(k, {"fuel": k[0], "job_type": k[1], "count": 0, "labour": 0.0, "spares": 0.0, "total": 0.0}) for k in r3_order]
    r6_order = ["Free Service", "Paid Service", "AMC", "Non-AMC"]
    r6_rows = [r6_buckets.get(k, {"category": k, "count": 0, "labour_disc": 0.0, "spares_disc": 0.0, "header_disc": 0.0, "total_disc": 0.0}) for k in r6_order]

    return jsonify({
        "status": "success",
        "report1_stock": {"as_on": r1_as_on, "rows": r1_rows},
        "report2_hourly": {
            "slots": slots,
            "rows": sorted(r2_adv.values(), key=lambda x: (-x["in_total"], x["advisor"].lower())),
            "bottom_in": r2_bot_in,
            "bottom_del": r2_bot_del,
            "grand_in": sum(r2_bot_in.values()),
            "grand_del": sum(r2_bot_del.values()),
        },
        "report3_labor_spares": {"rows": r3_rows},
        "report4_same_day": {
            "fuel_summary": [
                {**r4_fuel["ICE"], "pct": round(r4_fuel["ICE"]["same_day"] * 100.0 / r4_fuel["ICE"]["inflow"], 1) if r4_fuel["ICE"]["inflow"] else 0.0},
                {**r4_fuel["EV"], "pct": round(r4_fuel["EV"]["same_day"] * 100.0 / r4_fuel["EV"]["inflow"], 1) if r4_fuel["EV"]["inflow"] else 0.0},
            ],
            "by_advisor": sorted(r4_adv.values(), key=lambda x: (-x["total_in"], x["advisor"].lower())),
        },
        "report5_advisor_revenue": {
            "advisors_list": sorted(all_adv_names),
            "rows": sorted(r5_adv.values(), key=lambda x: (-x["total"]["total"], x["advisor"].lower())),
        },
        "report6_discount": {"rows": r6_rows},
        "report7_zero_billing": zb_s30["zero_billing"],
        "report8_short_30m": zb_s30["short_30m"],
    })


def _scan_zero_billing_and_short30(conn, from_date="", to_date="", branch_filter="", batch_ids=None):
    br_filter_norm = normalize_branch_label(branch_filter) if branch_filter else ""
    where_extra = ""
    params = []
    if batch_ids:
        ph = ",".join("?" for _ in batch_ids)
        where_extra = f" AND upload_batch_id IN ({ph})"
        params.extend([str(b) for b in batch_ids])

    rows = conn.execute(
        f"""
        SELECT jc_no, reg_no, frame_no, customer_name, model, job_card_date, delivery_date,
               veh_in_time, veh_out_time, jc_closed_time, service_type, advisor_name,
               branch, resolved_branch, invoiced_parts, invoiced_labour, is_amc
        FROM service_vehicles
        WHERE (COALESCE(has_s605, 0) = 1 OR sheet_type = 'S605')
          AND COALESCE(is_pdi, 0) = 0
          AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
          {where_extra}
        """,
        params,
    ).fetchall()

    zb_by_dt = {}
    s30_by_dt = {}
    zb_items = []
    s30_items = []

    for r in rows:
        jt_raw = str(r["service_type"] or "").strip()
        jt = _workshop_job_bucket(jt_raw, fuel_type=_classify_fuel_type(r["model"]))
        # Exclude Running Repair / Rework and PSF as required
        if jt not in ("Free Service", "Paid Service", "Accident Work"):
            continue
        jc_iso = normalize_date_iso(r["job_card_date"])
        del_iso = normalize_date_iso(r["jc_closed_time"] or r["delivery_date"] or r["veh_out_time"]) or jc_iso
        if not del_iso:
            continue
        if from_date and del_iso < from_date:
            continue
        if to_date and del_iso > to_date:
            continue
        eff_br = resolve_branch_by_jc_or_staff(conn, r["jc_no"], "advisor", r["advisor_name"], jc_iso, fallback_branch=r["resolved_branch"] or r["branch"] or "") or "Rathinam Nagar"
        if br_filter_norm and eff_br.lower() != br_filter_norm.lower():
            continue

        parts = float(r["invoiced_parts"] or 0.0)
        labour = float(r["invoiced_labour"] or 0.0)
        is_amc_yes = str(r["is_amc"] or "").strip().lower() == "yes"
        amc_lbl = "AMC" if is_amc_yes else "Non-AMC"
        adv = str(r["advisor_name"] or "").strip() or "Unassigned"

        # 1. Zero Billing checks
        zb_tags = []
        if jt == "Free Service" and parts == 0:
            zb_tags.extend(["free_parts_zero", "total_zero"])
        elif jt == "Accident Work" and (parts == 0 or labour == 0):
            zb_tags.extend(["acc_zero", "total_zero"])
        elif jt == "Paid Service" and (parts == 0 or labour == 0):
            zb_tags.extend(["paid_total", "total_zero"])
            if is_amc_yes:
                if labour == 0:
                    zb_tags.append("paid_amc_labour_zero")
                if parts == 0:
                    zb_tags.append("paid_amc_parts_zero")
            else:
                if labour == 0:
                    zb_tags.append("paid_non_amc_labour_zero")
                if parts == 0:
                    zb_tags.append("paid_non_amc_parts_zero")
            if parts == 0 and labour == 0:
                zb_tags.append("paid_both_zero")

        if zb_tags:
            zrow = zb_by_dt.setdefault(del_iso, {
                "date": del_iso, "free_parts_zero": 0,
                "paid_amc_labour_zero": 0, "paid_non_amc_labour_zero": 0,
                "paid_amc_parts_zero": 0, "paid_non_amc_parts_zero": 0,
                "paid_both_zero": 0, "paid_total": 0,
                "acc_zero": 0, "total_zero": 0,
            })
            for tg in zb_tags:
                zrow[tg] += 1
            zb_items.append({
                "date": del_iso, "jc_no": r["jc_no"] or "", "reg_no": r["reg_no"] or "",
                "customer_name": r["customer_name"] or "", "model": r["model"] or "",
                "job_type": jt, "amc": amc_lbl, "advisor": adv, "branch": eff_br,
                "in_time": r["veh_in_time"] or "", "out_time": r["veh_out_time"] or r["jc_closed_time"] or "",
                "duration_mins": "", "parts": parts, "labour": labour,
                "reason": ", ".join(zb_tags), "tags": zb_tags,
            })

        # 2. Short-Time Delivery <= 30 Minutes checks (require explicit HH:MM time on both IN & OUT/CLOSED)
        vin_dt = _parse_dt_with_time(r["veh_in_time"])
        vout_dt = _parse_dt_with_time(r["jc_closed_time"]) or _parse_dt_with_time(r["veh_out_time"])
        if vin_dt and vout_dt:
            mins = round((vout_dt - vin_dt).total_seconds() / 60.0, 1)
            if 0.0 <= mins <= 30.0:
                s_tag = "free_30m" if jt == "Free Service" else ("paid_30m" if jt == "Paid Service" else "acc_30m")
                srow = s30_by_dt.setdefault(del_iso, {
                    "date": del_iso, "free_30m": 0, "paid_30m": 0, "acc_30m": 0, "total_30m": 0,
                })
                srow[s_tag] += 1
                srow["total_30m"] += 1
                s30_items.append({
                    "date": del_iso, "jc_no": r["jc_no"] or "", "reg_no": r["reg_no"] or "",
                    "customer_name": r["customer_name"] or "", "model": r["model"] or "",
                    "job_type": jt, "amc": amc_lbl, "advisor": adv, "branch": eff_br,
                    "in_time": r["veh_in_time"] or "", "out_time": r["veh_out_time"] or r["jc_closed_time"] or "",
                    "duration_mins": mins, "parts": parts, "labour": labour,
                    "reason": f"Delivered in {mins} mins (<=30m)", "tags": [s_tag, "total_30m"],
                })

    zb_list = sorted(zb_by_dt.values(), key=lambda x: x["date"], reverse=True)
    s30_list = sorted(s30_by_dt.values(), key=lambda x: x["date"], reverse=True)
    zb_tot = {k: sum(x[k] for x in zb_list) for k in (
        "free_parts_zero", "paid_amc_labour_zero", "paid_non_amc_labour_zero",
        "paid_amc_parts_zero", "paid_non_amc_parts_zero", "paid_both_zero", "paid_total", "acc_zero", "total_zero"
    )}
    s30_tot = {k: sum(x[k] for x in s30_list) for k in ("free_30m", "paid_30m", "acc_30m", "total_30m")}
    return {
        "zero_billing": {"rows": zb_list, "totals": zb_tot, "items": zb_items},
        "short_30m": {"rows": s30_list, "totals": s30_tot, "items": s30_items},
    }


@followup_bp.route("/api/reports/zero_short_export", methods=["GET"])
def api_zero_short_export():
    kind = str(request.args.get("kind") or "zero_billing").strip().lower()
    tag = str(request.args.get("tag") or "total_zero").strip()
    dt = normalize_date_iso(str(request.args.get("date") or "").strip())
    from_date = normalize_date_iso(str(request.args.get("from_date") or "").strip())
    to_date = normalize_date_iso(str(request.args.get("to_date") or "").strip())
    branch_filter = str(request.args.get("branch") or "").strip()
    fmt = str(request.args.get("format") or "json").strip().lower()

    if dt:
        from_date = dt
        to_date = dt
    init_db()
    with db_session() as conn:
        res = _scan_zero_billing_and_short30(conn, from_date=from_date, to_date=to_date, branch_filter=branch_filter)
    items = (res["short_30m"]["items"] if kind == "short_30m" else res["zero_billing"]["items"])
    matched = [it for it in items if not tag or tag in ("ALL", "") or tag in it["tags"]]

    if fmt == "csv":
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Delivery Date", "JC No", "Regn No", "Customer Name", "Model", "Job Type", "AMC", "Advisor", "Branch", "In Time", "Out / Closed Time", "Duration (Mins)", "Parts Bill", "Labour Bill", "Detail"])
        for it in matched:
            w.writerow([it["date"], it["jc_no"], it["reg_no"], it["customer_name"], it["model"], it["job_type"], it["amc"], it["advisor"], it["branch"], it["in_time"], it["out_time"], it["duration_mins"], it["parts"], it["labour"], it["reason"]])
        csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
        return Response(
            csv_bytes,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={kind}_{tag}_{dt or 'all'}.csv"},
        )
    return jsonify({"status": "success", "count": len(matched), "rows": matched})


def _parse_dms_verify_file(file_storage):
    import csv
    import io
    import os
    import pandas as pd
    fname = str(file_storage.filename or "").strip()
    ext = os.path.splitext(fname)[1].lower()
    raw_bytes = file_storage.read()
    rows_out = []
    if ext in (".txt", ".tsv", ".csv"):
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        hdr_idx = 0
        delim = "\t" if "\t" in (lines[min(2, len(lines)-1)] if lines else "") else ","
        for i, ln in enumerate(lines[:15]):
            low = ln.lower()
            if ("jc no" in low or "job card no" in low) and ("regn" in low or "frame" in low):
                hdr_idx = i
                delim = "\t" if "\t" in ln else ","
                break
        reader = csv.DictReader(lines[hdr_idx:], delimiter=delim)
        df = pd.DataFrame(list(reader))
    else:
        import tempfile
        from upload import read_excel_dynamic_header
        ext = os.path.splitext(fname)[1] or ".xls"
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tf:
                tf.write(raw_bytes)
                tmp_path = tf.name
            df = read_excel_dynamic_header(tmp_path)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    norm_cols = {re.sub(r"[^a-z0-9]+", "", str(c or "").strip().lower()): c for c in df.columns}
    def _col(*cands):
        for ca in cands:
            k = re.sub(r"[^a-z0-9]+", "", ca.lower())
            if k in norm_cols:
                return norm_cols[k]
        return None

    c_jc = _col("Jc No", "Job Card No")
    c_reg = _col("RegnNo", "Regn No", "Reg No")
    c_jcdt = _col("Jc Date", "Job Card Date")
    c_jctype = _col("Jc Type", "Job Type")
    c_jcstat = _col("Jc Status")
    c_model = _col("Vehicle Model", "Model")
    c_cust = _col("Customer Name", "Customer")

    for _, r in df.iterrows():
        def _g(c):
            if not c or pd.isna(r[c]):
                return ""
            s = str(r[c]).strip()
            return "" if s.lower() in {"nan", "nat", "none"} else s
        jc_no = _g(c_jc).split(".")[0].strip()
        reg_no = clean_vehicle_id(_g(c_reg))
        jtype = _g(c_jctype)
        jstat = _g(c_jcstat)
        if not jc_no and not reg_no:
            continue
        if "pdi" in jtype.lower() or "cancel" in jstat.lower():
            continue
        rows_out.append({
            "jc_no": jc_no,
            "reg_no": reg_no,
            "jc_date": normalize_date_iso(_g(c_jcdt)) or _g(c_jcdt),
            "jc_type": jtype,
            "jc_status": jstat,
            "model": _g(c_model),
            "customer": _g(c_cust),
            "source_file": fname,
        })
    return rows_out


@followup_bp.route("/api/reports/dms_stock_verify", methods=["POST"])
def api_dms_stock_verify():
    """Read-only comparison of uploaded DMS Opening/Closing stock file(s) against Portal DB."""
    files = request.files.getlist("files[]")
    if not files or not files[0].filename:
        files = request.files.getlist("file")
    if not files or not files[0].filename:
        return jsonify({"status": "error", "message": "Please select at least one DMS file (.xlsx / .xls / .csv / .txt)!"}), 400

    target_date = normalize_date_iso(str(request.form.get("target_date") or "").strip()) or datetime.now().strftime("%Y-%m-%d")
    mode = str(request.form.get("mode") or "opening").strip().lower()
    branch_filter = str(request.form.get("branch") or "").strip()
    br_filter_norm = normalize_branch_label(branch_filter) if branch_filter else ""

    dms_rows = []
    for f in files:
        if f and f.filename:
            dms_rows.extend(_parse_dms_verify_file(f))

    dms_by_jc = {}
    for dr in dms_rows:
        key = dr["jc_no"] or dr["reg_no"]
        if br_filter_norm:
            jc_br = resolve_branch_from_jc_no(dr["jc_no"])
            if jc_br and jc_br.lower() != br_filter_norm.lower():
                continue
        dms_by_jc[key] = dr

    init_db()
    with db_session() as conn:
        all_sv = conn.execute(
            """
            SELECT id, jc_no, reg_no, frame_no, customer_name, model, job_card_date, inflow_date,
                   delivery_date, veh_out_time, jc_closed_time, jc_status, service_type,
                   advisor_name, branch, resolved_branch, has_s604, has_s605, is_pdi
            FROM service_vehicles
            WHERE COALESCE(is_pdi, 0) = 0
              AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
              AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
            ORDER BY id DESC
            """
        ).fetchall()

        sv_by_jc = {}
        for sr in all_sv:
            jc_no = str(sr["jc_no"] or "").strip().split(".")[0]
            reg_no = clean_vehicle_id(sr["reg_no"])
            key = jc_no or reg_no
            if key and key not in sv_by_jc:
                sv_by_jc[key] = sr

        canon_entries, _, _ = _iter_canonical_stock_entries(
            conn,
            ref_start=target_date,
            ref_end=target_date,
            branch_filter=branch_filter,
            include_s605_only_deliveries=False,
        )
        portal_stock = {}
        for e in canon_entries:
            in_target = e["is_closing_open"] if mode == "closing" else e["was_open_at_start"]
            if not in_target:
                continue
            jc_clean = str(e["jc_no"] or "").split(".")[0].strip()
            key = jc_clean or clean_vehicle_id(e["reg_no"])
            portal_stock[key] = {
                "sv_id": e["sv_id"],
                "jc_no": jc_clean or e["jc_no"],
                "reg_no": clean_vehicle_id(e["reg_no"]),
                "jc_date": e["jc_iso"],
                "jc_status": e["jc_status"],
                "jc_closed_time": e.get("jc_closed_time") or "",
                "delivery_date": e.get("del_iso") or "",
                "has_s605": bool(e.get("has_s605")),
                "service_type": e["service_type"],
                "model": e["model"],
                "customer": e["customer_name"],
                "advisor": e["adv_stock_key"],
                "branch": e["eff_br"],
            }

    matched = [k for k in dms_by_jc if k in portal_stock]
    extra_in_portal = []
    for k, pv in portal_stock.items():
        if k not in dms_by_jc:
            jc_st_l = str(pv["jc_status"] or "").strip().lower()
            jc_br_true = resolve_branch_from_jc_no(pv["jc_no"])
            if jc_br_true and pv["branch"] and jc_br_true.lower() != str(pv["branch"]).strip().lower():
                diag_code = "wrong_branch"
                reason = f"Branch Mismatch: Portal shows '{pv['branch']}', JC belongs to '{jc_br_true}'"
                suggested_action = "fix_branch"
            elif "reopen" in jc_st_l and pv["has_s605"]:
                diag_code = "reopened_with_s605"
                reason = "Has S605 Invoice, but JC Status is Reopened"
                suggested_action = "mark_closed_before_target" if mode == "opening" else "mark_closed_on_target"
            elif jc_st_l in ("closed", "jc closed", "job card closed"):
                diag_code = "closed_missing_time"
                reason = "S604 Closed without jc_closed_time / S605"
                suggested_action = "mark_closed_before_target" if mode == "opening" else "mark_closed_on_target"
            else:
                diag_code = "not_in_dms_open"
                reason = (
                    "Open in Portal, missing from DMS Opening Stock (Closed/Cancelled before today without S605)"
                    if mode == "opening"
                    else "Open in Portal, missing from DMS Closing Stock (Billed/Cancelled today without S605)"
                )
                suggested_action = "mark_closed_before_target" if mode == "opening" else "mark_closed_on_target"
            extra_in_portal.append({
                **pv,
                "diag_code": diag_code,
                "reason": reason,
                "suggested_action": suggested_action,
                "target_branch": jc_br_true or pv["branch"],
            })

    missing_in_portal = []
    for k, dv in dms_by_jc.items():
        if k not in portal_stock:
            sr = sv_by_jc.get(k)
            if not sr:
                reason = "Not in Portal DB (Upload S604)"
            elif sr["has_s605"]:
                reason = f"Marked Delivered in DB (S605 Delivery Date: {sr['delivery_date'] or '-'}) — Check if Bill Cancelled/Reopened in DMS"
            else:
                reason = f"In DB under different branch/date ({sr['resolved_branch']} | {sr['job_card_date']})"
            missing_in_portal.append({**dv, "reason": reason})

    return jsonify({
        "status": "success",
        "target_date": target_date,
        "mode": mode,
        "branch": br_filter_norm or "All Branches",
        "dms_count": len(dms_by_jc),
        "portal_count": len(portal_stock),
        "exact_match_count": len(matched),
        "extra_in_portal": extra_in_portal,
        "missing_in_portal": missing_in_portal,
    })


@followup_bp.route("/api/reports/dms_stock_reconcile", methods=["POST"])
def api_dms_stock_reconcile():
    """Safe, audit-logged reconciliation of Portal Stock mismatches found by DMS Stock Verify."""
    data = request.get_json() or {}
    role = str(session.get("user_role") or data.get("role") or "").strip().lower()
    actor = str(session.get("user_name") or data.get("actor_name") or "Admin").strip()
    if role not in ("super_admin", "admin", "uploader"):
        return jsonify({"status": "error", "message": "Only Admin / Super Admin / Uploader can reconcile stock!"}), 403

    target_date = normalize_date_iso(str(data.get("target_date") or "").strip()) or datetime.now().strftime("%Y-%m-%d")
    mode = str(data.get("mode") or "opening").strip().lower()
    items = data.get("items") or []
    if not isinstance(items, list) or not items:
        return jsonify({"status": "error", "message": "No items selected to reconcile!"}), 400

    target_dt = parse_date_obj(target_date) or datetime.now().date()
    pre_target_iso = (target_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    branch_filter = str(data.get("branch") or "").strip()

    init_db()
    updated_items = []
    portal_open_after = None
    portal_close_after = None
    with db_session() as conn:
        for it in items:
            if not isinstance(it, dict):
                continue
            sv_id = it.get("sv_id")
            jc_no = str(it.get("jc_no") or "").strip()
            action_type = str(it.get("action_type") or ("mark_closed_before_target" if mode == "opening" else "mark_closed_on_target")).strip()
            target_branch = normalize_branch_label(it.get("target_branch") or "")

            sr = None
            if sv_id:
                sr = conn.execute("SELECT * FROM service_vehicles WHERE id = ?", (int(sv_id),)).fetchone()
            if not sr and jc_no:
                sr = conn.execute("SELECT * FROM service_vehicles WHERE TRIM(COALESCE(jc_no, '')) = ? ORDER BY id DESC LIMIT 1", (jc_no,)).fetchone()
            if not sr:
                continue

            jc_iso = normalize_date_iso(sr["job_card_date"] or sr["inflow_date"]) or pre_target_iso
            real_closed_iso = normalize_date_iso(sr["jc_closed_time"]) or normalize_date_iso(sr["veh_out_time"]) or normalize_date_iso(sr["delivery_date"])

            # Update ALL matching service_vehicles rows (handles duplicate S604/S904/S605 rows or '.0' suffix)
            jc_clean_sr = str(sr["jc_no"] or "").split(".")[0].strip()
            reg_clean_sr = clean_vehicle_id(sr["reg_no"]).upper()
            match_ids = {sr["id"]}
            if jc_clean_sr:
                if reg_clean_sr:
                    for mr in conn.execute(
                        "SELECT id FROM service_vehicles WHERE REPLACE(TRIM(COALESCE(jc_no, '')), '.0', '') = ? AND REPLACE(UPPER(COALESCE(reg_no, '')), ' ', '') = ?",
                        (jc_clean_sr, reg_clean_sr),
                    ).fetchall():
                        match_ids.add(mr["id"])
                if jc_iso:
                    for mr in conn.execute(
                        "SELECT id FROM service_vehicles WHERE REPLACE(TRIM(COALESCE(jc_no, '')), '.0', '') = ? AND substr(COALESCE(job_card_date, inflow_date, ''), 1, 10) = ?",
                        (jc_clean_sr, jc_iso),
                    ).fetchall():
                        match_ids.add(mr["id"])
            if reg_clean_sr and jc_iso:
                for mr in conn.execute(
                    "SELECT id FROM service_vehicles WHERE REPLACE(UPPER(COALESCE(reg_no, '')), ' ', '') = ? AND substr(COALESCE(job_card_date, inflow_date, ''), 1, 10) = ?",
                    (reg_clean_sr, jc_iso),
                ).fetchall():
                    match_ids.add(mr["id"])
            id_ph = ",".join("?" for _ in match_ids)
            id_list = sorted(match_ids)

            if action_type == "fix_branch":
                new_br = target_branch or resolve_branch_from_jc_no(sr["jc_no"])
                if new_br:
                    conn.execute(
                        f"UPDATE service_vehicles SET branch = ?, resolved_branch = ? WHERE id IN ({id_ph})",
                        [new_br, new_br] + id_list,
                    )
                    updated_items.append(f"{sr['jc_no'] or sr['reg_no']} -> Branch: {new_br} ({len(id_list)} row)")
            elif action_type == "mark_cancelled":
                conn.execute(
                    f"UPDATE service_vehicles SET jc_status = 'Cancelled' WHERE id IN ({id_ph})",
                    id_list,
                )
                updated_items.append(f"{sr['jc_no'] or sr['reg_no']} -> Cancelled ({len(id_list)} row)")
            else:
                # Never blindly put today on Opening Stock extra rows: preserve real closed date or use pre-target date
                if action_type == "mark_closed_before_target":
                    use_del_iso = real_closed_iso if (real_closed_iso and real_closed_iso < target_date and real_closed_iso >= jc_iso) else max(jc_iso, pre_target_iso)
                    if use_del_iso >= target_date:
                        use_del_iso = jc_iso if jc_iso < target_date else pre_target_iso
                else:
                    use_del_iso = real_closed_iso if (real_closed_iso and real_closed_iso <= target_date and real_closed_iso >= jc_iso) else max(jc_iso, target_date)

                conn.execute(
                    f"""
                    UPDATE service_vehicles
                    SET jc_status = 'Closed',
                        jc_closed_time = CASE WHEN TRIM(COALESCE(jc_closed_time, '')) = '' THEN ? ELSE jc_closed_time END,
                        delivery_date = ?,
                        has_s605 = 1
                    WHERE id IN ({id_ph})
                    """,
                    [use_del_iso, use_del_iso] + id_list,
                )
                updated_items.append(f"{sr['jc_no'] or sr['reg_no']} -> Closed ({use_del_iso}, {len(id_list)} row)")

        if updated_items:
            log_sync_event(
                conn,
                action_type="dms_stock_reconcile",
                summary=f"DMS Stock Reconcile ({mode} | {target_date}) by {actor}: {len(updated_items)} record(s)",
                details={"mode": mode, "target_date": target_date, "actor": actor, "items": updated_items},
            )

        canon_after, _, _ = _iter_canonical_stock_entries(
            conn,
            ref_start=target_date,
            ref_end=target_date,
            branch_filter=branch_filter,
            include_s605_only_deliveries=False,
        )
        portal_open_after = sum(1 for e in canon_after if e["was_open_at_start"])
        portal_close_after = sum(1 for e in canon_after if e["is_closing_open"])

    return jsonify({
        "status": "success",
        "reconciled_count": len(updated_items),
        "updated_items": updated_items,
        "portal_opening_count": portal_open_after,
        "portal_closing_count": portal_close_after,
        "message": f"Reconciled {len(updated_items)} record(s)! Updated Portal Stock ({branch_filter or 'All'}): Opening={portal_open_after}, Closing={portal_close_after}",
    })


@followup_bp.route("/api/pickup_drop/allocate_dropping", methods=["POST"])
def api_pd_allocate_dropping():
    """
    CCE 1-click Dropping Allocation & Drop OTP Generation:
    - Requires Pickup to be Done / OTP Verified first.
    - First preference: assigns the morning Pickup Technician(s) if free in the dropping slot.
    - Otherwise picks a free technician/pair from Today's P&D Manpower pool (same branch, non-overlapping slot).
    - Generates Drop OTP & returns Customer Delivery OTP + Drop Tech Duty messages.
    """
    data = request.get_json() or {}
    row_index = data.get("row_index")
    new_drop_time = str(data.get("new_drop_time") or "").strip()
    reason = str(data.get("reason") or "").strip()
    actor_name = str(session.get("user_name") or data.get("actor_name") or "CCE").strip()
    actor_role = str(session.get("user_role") or data.get("actor_role") or "cce").strip().lower()
    if not row_index:
        return jsonify({"status": "error", "message": "row_index is required!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    today_iso = datetime.now().strftime("%Y-%m-%d")
    with db_session() as conn:
        cust_row = get_customer_by_ref(conn, row_index)
        if not cust_row:
            return jsonify({"status": "error", "message": "Customer not found!"}), 404
        pd_row = get_existing_pickup_row(conn, cust_row)
        if not pd_row:
            return jsonify({"status": "error", "message": "Pickup & Drop record not found!"}), 404

        p_st_l = str(pd_row["pickup_status"] or "").strip().lower()
        p_otp_l = str(pd_row["pickup_otp_status"] or "").strip().lower()
        if not (p_otp_l == "verified" or any(tok in p_st_l for tok in ("done", "picked", "complet", "jc opened"))):
            return jsonify({"status": "error", "message": "முதலில் Pickup முடிந்த பிறகே Dropping Allocate & OTP உருவாக்க முடியும்!"}), 400

        eff_br = normalize_branch_label(pd_row["branch"] or cust_row["branch"] or "Rathinam Nagar") or "Rathinam Nagar"
        eff_drop_req = new_drop_time or str(pd_row["drop_req_time"] or "").strip() or f"{today_iso} 05:00 PM"
        d_dt_iso, d_slot_12 = extract_date_and_slot_12h(eff_drop_req)
        d_dt_iso = d_dt_iso or today_iso

        # Build busy technician set at the same branch + drop date + drop slot
        busy_set = set()
        for otr in conn.execute(
            """
            SELECT id, branch, pickup_req_time, drop_req_time, pickup_status, drop_status,
                   allocated_technician, allocated_drop_person
            FROM pickup_drop
            WHERE id != ?
              AND (SUBSTR(COALESCE(pickup_req_time, ''), 1, 10) = ? OR SUBSTR(COALESCE(drop_req_time, ''), 1, 10) = ?)
            """,
            (pd_row["id"], d_dt_iso, d_dt_iso),
        ).fetchall():
            obr = normalize_branch_label(otr["branch"] or "")
            if obr and obr.lower() != eff_br.lower():
                continue
            p_d, p_s = extract_date_and_slot_12h(otr["pickup_req_time"])
            d_d, d_s = extract_date_and_slot_12h(otr["drop_req_time"])
            ost_p = str(otr["pickup_status"] or "").lower()
            ost_d = str(otr["drop_status"] or "").lower()
            if p_d == d_dt_iso and (not d_slot_12 or p_s == d_slot_12) and not any(t in ost_p for t in ("done", "picked", "cancel", "drop")):
                for nm in str(otr["allocated_technician"] or "").replace("(Bus)", "").split(","):
                    if nm.strip():
                        busy_set.add(nm.strip().lower())
            if d_d == d_dt_iso and (not d_slot_12 or d_s == d_slot_12) and not any(t in ost_d for t in ("done", "deliver", "complet", "cancel", "closed")):
                for nm in str(otr["allocated_drop_person"] or "").replace("(Bus)", "").split(","):
                    if nm.strip():
                        busy_set.add(nm.strip().lower())

        # Also check daily exclusions
        excl_rows = conn.execute("SELECT staff_name FROM pd_daily_exclusions WHERE target_date = ?", (d_dt_iso,)).fetchall()
        for er in excl_rows:
            if er["staff_name"]:
                busy_set.add(str(er["staff_name"]).strip().lower())

        # Manual-Only mode: NEVER auto-assign random drop staff!
        can_assign_drop = actor_role.replace(" ", "_") in ("admin", "super_admin", "superadmin", "uploader")
        manual_drop = str(data.get("allocated_drop_person") or "").strip()
        if not manual_drop and data.get("drop_staff_1"):
            ds1 = str(data.get("drop_staff_1") or "").strip()
            ds2 = str(data.get("drop_staff_2") or "").strip()
            manual_drop = f"{ds1}, {ds2}" if (ds2 and ds2.lower() != ds1.lower()) else ds1
        existing_drop_tech = str(pd_row["allocated_drop_person"] or "").strip()
        chosen_drop_tech = manual_drop if (can_assign_drop and manual_drop) else existing_drop_tech

        drop_otp = str(pd_row["drop_otp"] or "").strip() or generate_4digit_otp()
        upd = {
            "drop_otp": drop_otp,
            "drop_otp_status": "Generated",
            "drop_req_time": eff_drop_req,
            "drop_commitment_time": format_commitment_window(eff_drop_req),
        }
        if can_assign_drop and manual_drop:
            upd["allocated_drop_person"] = chosen_drop_tech
        if reason:
            old_dl = str(pd_row["delay_reason"] or "").strip()
            upd["delay_reason"] = f"{old_dl} | {reason}".strip(" |") if old_dl else reason

        _, saved_pd = sync_pickup_drop_row(conn, cust_row, upd, allow_external_geo=False)
        cust_dict_pd = customer_row_to_sheet_dict(cust_row)
        deliv_msgs = compose_pickup_otp_messages(saved_pd, cust_row=cust_dict_pd)
        drop_sig = build_pd_duty_sig(saved_pd, cust_row["id"], cust_branch=eff_br)
        drop_duty_url = f"/tech_duty/{cust_row['id']}?stage=drop&s={drop_sig}"
        tech_contacts = extract_tech_contacts(conn, saved_pd.get("allocated_technician", ""), chosen_drop_tech)
        drop_tech_mob = tech_contacts["drop"][0]["mobile"] if tech_contacts["drop"] else ""

        log_followup_transition(
            conn,
            cust_row,
            action_type="allocate_dropping_and_otp",
            actor_name=actor_name,
            actor_role=actor_role,
            updates_applied=upd,
            notes=f"Dropping Allocated to {chosen_drop_tech or 'Pending'} | Drop OTP Generated ({eff_drop_req})",
        )

    return jsonify({
        "status": "success",
        "allocated_drop_person": chosen_drop_tech,
        "drop_tech_mobile": drop_tech_mob,
        "drop_otp": drop_otp,
        "drop_req_time": eff_drop_req,
        "drop_commitment_time": saved_pd.get("drop_commitment_time", ""),
        "drop_duty_url": drop_duty_url,
        "customer_delivery_message": deliv_msgs.get("customer_delivery_message", ""),
        "dropping_person_message": (deliv_msgs.get("dropping_person_message", "") + f"\n• Drop Duty & OTP Link: {drop_duty_url}").strip(),
        "message": f"Dropping Allocated ({chosen_drop_tech or 'Assigned'}) & Drop OTP: {drop_otp} Generated!",
    })


@followup_bp.route("/api/followup/recalculate_low_km", methods=["POST"])
def api_recalculate_low_km():
    """Calculate actual km/day and reschedule follow-up date when customer reports low odometer KM."""
    data = request.get_json(silent=True) or {}
    cid = data.get("customer_id")
    cur_km = data.get("current_km")
    apply_resched = bool(data.get("apply_reschedule"))
    actor_name = str(data.get("actor_name") or "CCE").strip()
    if not cid:
        return jsonify({"status": "error", "message": "customer_id is required"}), 400
    from service_schedule import calculate_low_km_reschedule_date
    with db_session() as conn:
        row = conn.execute("SELECT * FROM customers WHERE id = ?", (int(cid),)).fetchone()
        if not row:
            return jsonify({"status": "error", "message": "Customer not found"}), 404
        r = dict(row)
        calc = calculate_low_km_reschedule_date(
            current_km=cur_km,
            last_km=r.get("last_service_km") or 0,
            last_dt_str=r.get("last_service_date") or r.get("actual_service_date") or "",
            sale_dt_str=r.get("sale_date") or "",
            raw_model=r.get("model") or "",
            current_due_date_str=r.get("service_due_date") or "",
        )
        if calc.get("status") != "success":
            return jsonify(calc), 400
        if apply_resched:
            new_due = calc["new_due_date"]
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cb_dt = f"{new_due}T09:00"
            note = f"[Low KM Reschedule: Current {calc['current_km']} km | Ran {calc['ran_km']} km (~{calc['km_per_day']} km/day) -> Next Due: {new_due}]"
            old_rem = str(r.get("remarks") or "").strip()
            new_rem = f"{old_rem} | {note}" if old_rem else note
            new_st = f"Call Back ({cb_dt})"
            conn.execute(
                """
                UPDATE customers
                SET service_due_date = ?, current_status = ?, cb1_date = ?, cb1_status = 'Low KM Reschedule',
                    remarks = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_due, new_st, cb_dt, new_rem, now_str, int(cid)),
            )
            log_followup_transition(
                conn, r,
                action_type="low_km_reschedule",
                actor_name=actor_name,
                actor_role="cce",
                updates_applied={"service_due_date": new_due, "current_status": new_st},
                to_stage_override=new_st,
                notes=note,
            )
            calc["applied"] = True
            calc["message"] = f"Follow-up rescheduled to {new_due} (Current {calc['current_km']} km, ~{calc['km_per_day']} km/day)!"
        return jsonify(calc)


@followup_bp.route("/api/pickup_drop/convert_to_walkin", methods=["POST"])
def api_pd_convert_to_walkin():
    """Cancel Pickup & Drop ONLY while continuing the SAME vehicle as a Self Walk-in Appointment under the SAME CCE owner."""
    data = request.get_json(silent=True) or {}
    row_index = data.get("row_index") or data.get("customer_id")
    new_appt_date = str(data.get("appointment_date") or "").strip()
    new_appt_time = str(data.get("appointment_time") or "").strip()
    reason = str(data.get("reason") or "Customer Will Bring Vehicle Directly").strip()
    extra_note = str(data.get("remarks") or "").strip()
    if not row_index:
        return jsonify({"status": "error", "message": "row_index is required!"}), 400
    actor = str(session.get("user_name") or data.get("actor_name") or "Staff").strip()
    actor_role = str(session.get("user_role") or data.get("actor_role") or "cce").strip()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    init_db()
    with db_session() as conn:
        cust_row = get_customer_by_ref(conn, row_index)
        if not cust_row:
            return jsonify({"status": "error", "message": "Customer record not found!"}), 404
        pd_row = get_existing_pickup_row(conn, cust_row)
        if not pd_row:
            return jsonify({"status": "error", "message": "No active Pickup & Drop record found for this vehicle."}), 404
        p_st_l = str(pd_row["pickup_status"] or "").strip().lower()
        p_otp_l = str(pd_row["pickup_otp_status"] or "").strip().lower()
        d_st_l = str(pd_row["drop_status"] or "").strip().lower()
        d_no_otp_l = int(pd_row["drop_closed_without_otp"] or 0) if "drop_closed_without_otp" in pd_row.keys() else 0
        if d_no_otp_l == 1 or any(tok in d_st_l for tok in ("closed", "delivered", "done", "completed")):
            return jsonify({"status": "error", "message": "Cannot convert: இந்த வாகனத்தின் Delivery / Drop ஏற்கனவே முடிந்துவிட்டது!"}), 400
        if any(tok in p_st_l for tok in ("done", "picked", "complet", "deliver")) or p_otp_l == "verified":
            return jsonify({"status": "error", "message": "Cannot convert: Vehicle is already Picked Up / OTP Verified!"}), 400

        eff_appt = ""
        if new_appt_date:
            eff_appt = f"{new_appt_date} {new_appt_time}".strip()
            ok_bd, err_bd = validate_not_backdated(eff_appt, "Appointment Date")
            if not ok_bd:
                return jsonify({"status": "error", "message": err_bd}), 400
        else:
            eff_appt = str(cust_row["appointment_date"] or pd_row["pickup_req_time"] or "").strip()

        released_staff = str(pd_row["allocated_technician"] or pd_row["allocated_drop_person"] or "").strip()
        import secrets as _sec_wi
        conn.execute(
            """
            UPDATE pickup_drop
            SET allocated_technician = '',
                allocated_drop_person = '',
                duty_card_shared_at = '',
                duty_card_shared_by = '',
                drop_duty_card_shared_at = '',
                drop_duty_card_shared_by = '',
                pickup_status = 'Cancelled (Walk-in Appt)',
                drop_status = CASE WHEN LOWER(COALESCE(type_of_request,'')) = 'pickup only' THEN '' ELSE 'Cancelled (Walk-in Appt)' END,
                booking_confirmation_status = 'Cancelled',
                duty_link_token = ?,
                pickup_otp = '',
                pickup_otp_status = '',
                drop_otp = '',
                drop_otp_status = '',
                delay_reason = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (_sec_wi.token_hex(6), f"Converted to Walk-in: {reason}", now_str, pd_row["id"]),
        )
        old_rem = str(cust_row["remarks"] or "").strip()
        conv_note = (
            f"[{now_str}] P&D Cancelled Only -> Self Walk-in Appointment ({eff_appt or 'Same Date'})"
            f" | Reason: {reason}"
            + (f" | {extra_note}" if extra_note else "")
            + (f" | Released Tech: {released_staff}" if released_staff else "")
        )
        final_rem = f"{old_rem} | {conv_note}".strip(" |")
        # IMPORTANT: Do NOT include words 'cancel' or 'dropped' in current_status so classifyCustomerSection keeps it in Appointment Fixed!
        new_st = f"Appointment Fixed ({eff_appt}) - Self Walk-in" if eff_appt else "Appointment Fixed (Self Walk-in)"
        conn.execute(
            """
            UPDATE customers
            SET current_status = ?,
                contacted_status = 'Appointment Fixed',
                appointment_date = ?,
                appointment_status = 'Pending',
                remarks = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (new_st, eff_appt, final_rem, now_str, cust_row["id"]),
        )
        log_followup_transition(
            conn,
            cust_row,
            action_type="pd_converted_to_walkin",
            actor_name=actor,
            actor_role=actor_role,
            updates_applied={"current_status": new_st, "appointment_date": eff_appt, "released_technician": released_staff},
            to_stage_override="Appointment Fixed",
            notes=conv_note,
        )
    return jsonify({
        "status": "success",
        "current_status": new_st,
        "appointment_date": eff_appt,
        "released_technician": released_staff,
        "cce_name": str(cust_row["cce_name"] or ""),
        "message": f"P&D மட்டும் கேன்சல் செய்யப்பட்டு, அதே CCE ({cust_row['cce_name'] or '-'}) பெயரில் Self Walk-in Appointment ஆக மாற்றப்பட்டது ({eff_appt or 'Same Date'})!",
    })


@followup_bp.route("/api/followup/low_km_hold", methods=["POST"])
def api_followup_low_km_hold():
    """Hold a Low KM / Idle vehicle for 1, 2, or 3 months (30/60/90d) without polluting Call Back rounds; auto-returns on due date."""
    data = request.get_json(silent=True) or {}
    cid = data.get("customer_id") or data.get("row_index")
    try:
        hold_months = int(data.get("hold_months") or 1)
    except Exception:
        hold_months = 1
    if hold_months not in (1, 2, 3):
        return jsonify({"status": "error", "message": "Choose 1, 2, or 3 Months only."}), 400
    reason = str(data.get("reason") or "Low KM / Vehicle Idle (No KM Given)").strip()
    remarks = str(data.get("remarks") or "").strip()
    actor = str(session.get("user_name") or data.get("actor_name") or "CCE").strip()
    actor_role = str(session.get("user_role") or data.get("actor_role") or "cce").strip()
    if not cid:
        return jsonify({"status": "error", "message": "customer_id is required"}), 400

    init_db()
    hold_days = hold_months * 30
    target_dt = datetime.now().date() + timedelta(days=hold_days)
    if target_dt.weekday() == 6:
        target_dt += timedelta(days=1)
    hold_until = target_dt.isoformat()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as conn:
        cust_row = get_customer_by_ref(conn, cid)
        if not cust_row:
            return jsonify({"status": "error", "message": "Customer not found"}), 404
        ok_mut, err_mut = check_card_mutable(cust_row)
        if not ok_mut:
            return jsonify({"status": "error", "message": err_mut}), 400
        old_rem = str(cust_row["remarks"] or "").strip()
        note = f"[Low KM Hold: +{hold_months}M ({hold_days}d) -> {hold_until} | {reason}]" + (f" {remarks}" if remarks else "")
        new_rem = f"{old_rem} | {note}".strip(" |")
        new_st = f"Low KM Hold (Until {hold_until}) - {hold_months}M"
        conn.execute(
            """
            UPDATE customers
            SET service_due_date = ?,
                current_status = ?,
                f1_date = COALESCE(NULLIF(TRIM(f1_date), ''), ?),
                f1_status = COALESCE(NULLIF(TRIM(f1_status), ''), 'Contacted'),
                contacted_status = 'Low KM Hold',
                remarks = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (hold_until, new_st, now_str, new_rem, now_str, cust_row["id"]),
        )
        log_followup_transition(
            conn,
            cust_row,
            action_type="low_km_hold",
            actor_name=actor,
            actor_role=actor_role,
            updates_applied={"service_due_date": hold_until, "current_status": new_st, "hold_months": hold_months},
            to_stage_override="Low KM Hold",
            notes=note,
        )
    return jsonify({
        "status": "success",
        "hold_until": hold_until,
        "hold_months": hold_months,
        "current_status": new_st,
        "message": f"Low KM Hold (+{hold_months} Month) சேமிக்கப்பட்டது! {hold_until} அன்று தானாகவே Follow-up-க்குத் திரும்ப வரும்.",
    })


@followup_bp.route("/api/workshop/book_appointment", methods=["POST"])
def api_workshop_book_appointment():
    """
    Advisor / Admin / Uploader Next-Day Overflow Workshop Appointment:
    - Handles ALL 6 vehicle states (Active Appt, Not Started, In Follow-up/CB, Dropped, Service Done/SV-only, New Customer).
    - NEVER assigns the appointment to the Advisor — keeps existing active CCE or auto Round-Robin assigns an active CCE.
    - Tags appointment_through = 'Workshop Appointment' + records Advisor name & timestamp in remarks/logs.
    """
    sess_role = str(session.get("user_role") or "").strip().lower().replace(" ", "_")
    if str(session.get("access_mode") or "").strip().lower() == "view_only":
        return jsonify({"status": "error", "message": "View-only access cannot book appointments."}), 403
    if sess_role not in ("advisor", "admin", "super_admin", "superadmin", "uploader"):
        return jsonify({"status": "error", "message": "Only Advisor, Admin, Super Admin, or Uploader can book Workshop Overflow Appointments."}), 403

    data = request.get_json(silent=True) or {}
    cid_in = data.get("customer_id") or data.get("row_index")
    branch_val = str(data.get("branch") or "").strip()
    appt_date = str(data.get("appointment_date") or "").strip()
    appt_time = str(data.get("appointment_time") or "").strip()
    remarks_in = str(data.get("remarks") or "").strip()
    confirm_resched = bool(data.get("confirm_reschedule"))
    actor_name = str(session.get("user_name") or data.get("actor_name") or sess_role.upper()).strip()

    if not appt_date:
        return jsonify({"status": "error", "message": "Appointment Date (நாளை / அடுத்த தேதி) கட்டாயம்!"}), 400
    appt_iso = normalize_date_iso(appt_date) or appt_date[:10]
    today_iso = datetime.now().strftime("%Y-%m-%d")
    if appt_iso <= today_iso:
        return jsonify({"status": "error", "message": "Workshop Overflow Appointment இன்றைய தேதிக்குப் போட முடியாது! நாளை அல்லது அடுத்த தேதியைத் தேர்ந்தெடுக்கவும்."}), 400
    appt_full = f"{appt_iso} {appt_time}".strip()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    init_db()
    with db_session() as conn:
        from db import get_dealer_branding
        _binfo = get_dealer_branding(conn)
        _eff_brs = [str(b.get("name") or "").strip() for b in (_binfo.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
        eff_branch = normalize_branch_label(branch_val or (_eff_brs[0] if _eff_brs else "Rathinam Nagar")) or "Rathinam Nagar"

        def _is_active_cce(nm):
            if not nm:
                return False
            return bool(conn.execute(
                "SELECT 1 FROM cces WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) AND COALESCE(is_left, 0) = 0 LIMIT 1",
                (nm,),
            ).fetchone())

        def _pick_rr_cce(svc_t="Paid Service"):
            rr = pick_next_cce_round_robin(conn, branch=eff_branch, service_type=svc_t)
            if rr:
                return rr["name"], rr.get("mobile", "")
            any_c = conn.execute("SELECT name, COALESCE(NULLIF(TRIM(official_mobile),''), mobile) AS mob FROM cces WHERE COALESCE(is_left,0)=0 ORDER BY id ASC LIMIT 1").fetchone()
            return (str(any_c["name"]).strip(), clean_mobile_str(any_c["mob"])) if any_c else ("", "")

        adv_note = f"[{now_str}] Workshop Appt ({eff_branch}) created by {sess_role.title()} {actor_name} -> {appt_full}" + (f" | {remarks_in}" if remarks_in else "")

        cust_row = None
        if cid_in and str(cid_in).isdigit() and int(cid_in) > 0:
            cust_row = conn.execute("SELECT * FROM customers WHERE id = ?", (int(cid_in),)).fetchone()

        # State 1..5: Existing customer row found
        if cust_row:
            cur_st_l = str(cust_row["current_status"] or "").strip().lower()
            is_closed_sd = "service done" in cur_st_l
            is_active_appt = (
                not is_closed_sd
                and "dropped" not in cur_st_l
                and "cancel" not in cur_st_l
                and ("appointment" in cur_st_l or "reschedule" in cur_st_l or "re-entry" in cur_st_l)
            )
            orig_cce = str(cust_row["cce_name"] or "").strip()

            # State 1: Already has Active Appointment -> block duplicate unless Advisor explicitly confirms reschedule!
            if is_active_appt:
                if not confirm_resched:
                    return jsonify({
                        "status": "duplicate_active",
                        "require_confirm": True,
                        "customer_id": cust_row["id"],
                        "existing_cce": orig_cce or "Unassigned",
                        "existing_date": str(cust_row["appointment_date"] or cust_row["resched_1_date"] or "-"),
                        "existing_status": str(cust_row["current_status"] or ""),
                        "message": f"இந்த வண்டிக்கு ஏற்கனவே CCE '{orig_cce or '-'}' பெயரில் Active Appointment ({cust_row['appointment_date'] or '-'}) உள்ளது! அதே CCE பெயரில் நாளைக்கு Reschedule செய்யலாமா?",
                    }), 409
                old_rem = str(cust_row["remarks"] or "").strip()
                new_rem = f"{old_rem} | {adv_note} (Moved existing Appt)".strip(" |")
                new_st = f"1st Reschedule ({appt_full}) - Workshop Appt" if not str(cust_row["resched_1_date"] or "").strip() else f"2nd Reschedule ({appt_full}) - Workshop Appt"
                r_col = "resched_1_date" if not str(cust_row["resched_1_date"] or "").strip() else "resched_2_date"
                conn.execute(
                    f"UPDATE customers SET appointment_date = ?, {r_col} = ?, current_status = ?, remarks = ?, updated_at = ? WHERE id = ?",
                    (appt_full, appt_full, new_st, new_rem, now_str, cust_row["id"]),
                )
                log_followup_transition(
                    conn, cust_row, action_type="workshop_appointment",
                    actor_name=actor_name, actor_role=sess_role,
                    updates_applied={"appointment_date": appt_full, "current_status": new_st},
                    to_stage_override="Appointment Fixed", notes=adv_note,
                )
                return jsonify({
                    "status": "success", "customer_id": cust_row["id"], "cce_name": orig_cce,
                    "state": "rescheduled_existing",
                    "message": f"ஏற்கனவே இருந்த Appointment (CCE: {orig_cce}) {appt_full}-க்கு மாற்றப்பட்டது!",
                })

            # State 5: Previous cycle is Service Done -> create a fresh customer record with Round-Robin CCE!
            if is_closed_sd:
                reg_v = str(cust_row["reg_no"] or "").strip()
                frm_v = str(cust_row["frame_no"] or "").strip()
                name_v = str(cust_row["customer_name"] or "").strip()
                mob_v = str(cust_row["mobile_1"] or "").strip()
                mod_v = str(cust_row["model"] or "").strip()
                svc_v = str(cust_row["service_type"] or "Paid Service").strip()
                rr_cce, rr_mob = _pick_rr_cce(svc_v)
                new_st = f"Appointment Fixed ({appt_full}) - Workshop Appointment"
                cur_n = conn.execute(
                    """
                    INSERT INTO customers (reg_no, frame_no, customer_name, mobile_1, model, branch, service_type,
                        cce_name, cce_mobile, f1_date, f1_status, contacted_status,
                        first_appointment_date, first_appt_created_at, appointment_calling_date,
                        appointment_date, appointment_through, appointment_status,
                        current_status, source, remarks, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Contacted', 'Appointment Fixed', ?, ?, ?, ?, 'Workshop Appointment', 'Pending', ?, 'Workshop Appointment', ?, ?, ?)
                    """,
                    (reg_v, frm_v, name_v, mob_v, mod_v, eff_branch, svc_v, rr_cce, rr_mob, now_str, appt_full, now_str, now_str, appt_full, new_st, adv_note, now_str, now_str),
                )
                new_cid = cur_n.lastrowid
                return jsonify({
                    "status": "success", "customer_id": new_cid, "cce_name": rr_cce,
                    "state": "new_cycle_after_sd",
                    "message": f"புதிய Workshop Appointment ({appt_full}) CCE '{rr_cce}' பெயரில் பதிவு செய்யப்பட்டது (Created by {actor_name})!",
                })

            # State 2, 3, 4: Not Started / In Follow-up / Call Back / Not Reachable / Dropped -> KEEP active CCE (else Round-Robin)!
            final_cce = orig_cce if _is_active_cce(orig_cce) else ""
            final_mob = str(cust_row["cce_mobile"] or "").strip()
            if not final_cce:
                final_cce, final_mob = _pick_rr_cce(str(cust_row["service_type"] or "Paid Service"))
            old_rem = str(cust_row["remarks"] or "").strip()
            new_rem = f"{old_rem} | {adv_note}".strip(" |")
            new_st = f"Appointment Fixed ({appt_full}) - Workshop Appointment"
            conn.execute(
                """
                UPDATE customers
                SET branch = ?, cce_name = ?, cce_mobile = ?,
                    contacted_status = 'Appointment Fixed',
                    appointment_date = ?,
                    first_appointment_date = COALESCE(NULLIF(TRIM(first_appointment_date), ''), ?),
                    first_appt_created_at = COALESCE(NULLIF(TRIM(first_appt_created_at), ''), ?),
                    appointment_calling_date = COALESCE(NULLIF(TRIM(appointment_calling_date), ''), ?),
                    appointment_through = 'Workshop Appointment',
                    appointment_status = 'Pending',
                    dropped_reason = '',
                    f1_date = COALESCE(NULLIF(TRIM(f1_date), ''), ?),
                    f1_status = COALESCE(NULLIF(TRIM(f1_status), ''), 'Contacted'),
                    current_status = ?,
                    remarks = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (eff_branch, final_cce, final_mob, appt_full, appt_full, now_str, now_str, now_str, new_st, new_rem, now_str, cust_row["id"]),
            )
            log_followup_transition(
                conn, cust_row, action_type="workshop_appointment",
                actor_name=actor_name, actor_role=sess_role,
                updates_applied={"appointment_date": appt_full, "appointment_through": "Workshop Appointment", "cce_name": final_cce},
                to_stage_override="Appointment Fixed", notes=adv_note,
            )
            return jsonify({
                "status": "success", "customer_id": cust_row["id"], "cce_name": final_cce,
                "state": "converted_existing",
                "message": f"Workshop Appointment ({appt_full}) CCE '{final_cce}' பெயரில் பதிவு செய்யப்பட்டது (Created by {actor_name})!",
            })

        # State 6: Brand New Customer (or service_vehicles-only record)
        reg_v = clean_vehicle_id(data.get("reg_no") or "").upper()
        frm_v = clean_vehicle_id(data.get("frame_no") or "").upper()
        name_v = str(data.get("customer_name") or "").strip()
        mob_v = clean_mobile_str(data.get("mobile") or "")
        mod_v = str(data.get("model") or "TVS").strip()
        if not (reg_v or frm_v) or not mob_v:
            return jsonify({"status": "error", "message": "புதிய வண்டிக்கு Regn No / Frame No மற்றும் 10-digit Mobile கட்டாயம்!"}), 400
        rr_cce, rr_mob = _pick_rr_cce("Paid Service")
        new_st = f"Appointment Fixed ({appt_full}) - Workshop Appointment"
        cur_new = conn.execute(
            """
            INSERT INTO customers (reg_no, frame_no, customer_name, mobile_1, model, branch, service_type,
                cce_name, cce_mobile, f1_date, f1_status, contacted_status,
                first_appointment_date, first_appt_created_at, appointment_calling_date,
                appointment_date, appointment_through, appointment_status,
                current_status, source, remarks, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'Paid Service', ?, ?, ?, 'Contacted', 'Appointment Fixed', ?, ?, ?, ?, 'Workshop Appointment', 'Pending', ?, 'Workshop Appointment', ?, ?, ?)
            """,
            (reg_v, frm_v, name_v or "Walk-in Customer", mob_v, mod_v, eff_branch, rr_cce, rr_mob, now_str, appt_full, now_str, now_str, appt_full, new_st, adv_note, now_str, now_str),
        )
        new_id = cur_new.lastrowid
        new_row = conn.execute("SELECT * FROM customers WHERE id = ?", (new_id,)).fetchone()
        log_followup_transition(
            conn, new_row, action_type="workshop_appointment",
            actor_name=actor_name, actor_role=sess_role,
            updates_applied={"appointment_date": appt_full, "appointment_through": "Workshop Appointment", "cce_name": rr_cce},
            to_stage_override="Appointment Fixed", notes=adv_note,
        )
        return jsonify({
            "status": "success", "customer_id": new_id, "cce_name": rr_cce,
            "state": "created_new",
            "message": f"புதிய Workshop Appointment ({appt_full}) CCE '{rr_cce}' பெயரில் பதிவு செய்யப்பட்டது (Created by {actor_name})!",
        })


@followup_bp.route("/api/followup/inbound_lookup", methods=["GET"])
def api_inbound_lookup():
    """Search any non-terminal vehicle across all CCEs for inbound customer appointment booking."""
    q = str(request.args.get("q") or "").strip()
    if len(q) < 3:
        return jsonify({"status": "error", "message": "Enter at least 3 characters (Reg No / Frame No / Mobile)."}), 400
    q_clean = clean_vehicle_id(q).upper()
    q_digits = re.sub(r"\D", "", q)
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT id, reg_no, frame_no, customer_name, model, branch, cce_name,
                   mobile_1, mobile_2, mobile_3, mobile_4, service_type, service_due_date, current_status, dropped_reason
            FROM customers
            WHERE LOWER(COALESCE(current_status, '')) NOT LIKE '%service done%'
              AND LOWER(COALESCE(current_status, '')) NOT LIKE '%blacklisted%'
              AND LOWER(COALESCE(current_status, '')) NOT LIKE '%vehicle sold%'
              AND LOWER(COALESCE(current_status, '')) NOT LIKE '%skipped%'
              AND (
                  REPLACE(UPPER(COALESCE(reg_no, '')), ' ', '') LIKE ?
                  OR REPLACE(UPPER(COALESCE(frame_no, '')), ' ', '') LIKE ?
                  OR (? != '' AND (mobile_1 LIKE ? OR mobile_2 LIKE ? OR mobile_3 LIKE ? OR mobile_4 LIKE ?))
              )
            ORDER BY id DESC LIMIT 15
            """,
            (f"%{q_clean}%", f"%{q_clean}%", q_digits, f"%{q_digits}%", f"%{q_digits}%", f"%{q_digits}%", f"%{q_digits}%"),
        ).fetchall()
        out = []
        seen_veh_keys = set()
        # Fetch full matches & prioritize active/booked rows ahead of untouched duplicates
        row_dicts = [dict(r) for r in rows]
        row_dicts.sort(key=lambda d: (
            1 if ("appointment" in str(d.get("current_status") or "").lower() or "reschedule" in str(d.get("current_status") or "").lower()) else 0,
            1 if str(d.get("current_status") or "").strip() else 0,
            -int(d["id"]),
        ), reverse=True)
        for d in row_dicts:
            vk = clean_vehicle_id(d.get("reg_no")).upper() or clean_vehicle_id(d.get("frame_no")).upper()
            if vk and vk in seen_veh_keys:
                continue
            if vk:
                seen_veh_keys.add(vk)
            st_low = str(d.get("current_status") or "").lower()
            has_appt = ("appointment" in st_low) or ("reschedule" in st_low) or ("re-entry" in st_low)
            sib = None if has_appt else find_sibling_customer_with_active_appointment(
                conn, d.get("reg_no", ""), d.get("frame_no", ""), exclude_customer_id=d["id"]
            )
            if sib:
                has_appt = True
                block_msg = f"Already has Appointment under {sib.get('cce_name') or 'CCE'} (#{sib['id']} - {sib.get('current_status')})"
            else:
                block_msg = f"Already has Appointment under {d.get('cce_name') or 'CCE'}" if has_appt else ""
            d["all_mobiles"] = extract_customer_mobiles(d)
            d["can_book"] = not has_appt
            d["block_reason"] = block_msg
            d["is_dropped_recovery"] = bool(("dropped" in st_low or "pending audit" in st_low) and not has_appt)
            d["dropped_reason"] = str(d.get("dropped_reason") or "").strip()
            out.append(d)

        # Fallback: also surface Service Done / Skipped customers and service_vehicles-only records
        # so CCEs see real Frame / Model / Last Service info and can book via New Enquiry instead of "No vehicle found".
        if len(out) < 15:
            _today_inb = datetime.now().date()
            _sv_inb_rows = conn.execute(
                """
                SELECT id, reg_no, frame_no, customer_name, model, branch, resolved_branch,
                       mobile, mobile_1, mobile_2, service_type, job_card_date, advisor_name
                FROM service_vehicles
                WHERE (
                    REPLACE(UPPER(COALESCE(reg_no, '')), ' ', '') LIKE ?
                    OR REPLACE(UPPER(COALESCE(frame_no, '')), ' ', '') LIKE ?
                    OR (? != '' AND (mobile LIKE ? OR mobile_1 LIKE ? OR mobile_2 LIKE ?))
                )
                ORDER BY job_card_date DESC, id DESC LIMIT 15
                """,
                (f"%{q_clean}%", f"%{q_clean}%", q_digits, f"%{q_digits}%", f"%{q_digits}%", f"%{q_digits}%"),
            ).fetchall()
            for svr in _sv_inb_rows:
                sv_d = dict(svr)
                sv_vk = clean_vehicle_id(sv_d.get("reg_no")).upper() or clean_vehicle_id(sv_d.get("frame_no")).upper()
                if not sv_vk or sv_vk in seen_veh_keys:
                    continue
                seen_veh_keys.add(sv_vk)
                _sv_mod = str(sv_d.get("model") or "").strip()
                _sv_frm = str(sv_d.get("frame_no") or "").strip()
                if _sv_frm and not _sv_mod:
                    _vs_m = conn.execute(
                        "SELECT model_family, model_color FROM vehicle_sales WHERE UPPER(TRIM(frame_no)) = ? LIMIT 1",
                        (clean_vehicle_id(_sv_frm).upper(),),
                    ).fetchone()
                    if _vs_m:
                        _sv_mod = str(_vs_m["model_family"] or _vs_m["model_color"] or "").strip()
                _sv_jc = normalize_date_iso(sv_d.get("job_card_date")) or str(sv_d.get("job_card_date") or "").strip()
                _sv_jc_dt = parse_date_obj(_sv_jc)
                _sv_days = max(0, (_today_inb - _sv_jc_dt).days) if _sv_jc_dt else None
                _sv_mobs = [m for m in [clean_mobile_str(sv_d.get("mobile_1")), clean_mobile_str(sv_d.get("mobile_2")), clean_mobile_str(sv_d.get("mobile"))] if m]
                _sv_mobs_uniq = list(dict.fromkeys(_sv_mobs))
                _hist_note = f"Workshop History Only (Active Follow-up பட்டியலில் இல்லை)"
                if _sv_jc:
                    _hist_note += f" • Last Service: {_sv_jc}" + (f" ({_sv_days}d ago)" if _sv_days is not None else "")
                out.append({
                    "id": 0,
                    "reg_no": str(sv_d.get("reg_no") or "").strip(),
                    "frame_no": _sv_frm,
                    "customer_name": str(sv_d.get("customer_name") or "").strip() or "N/A",
                    "model": _sv_mod,
                    "branch": str(sv_d.get("resolved_branch") or sv_d.get("branch") or "").strip(),
                    "cce_name": "Without Follow-up",
                    "service_type": str(sv_d.get("service_type") or "Paid Service").strip(),
                    "current_status": "Workshop History Only",
                    "all_mobiles": _sv_mobs_uniq,
                    "last_service_date": _sv_jc,
                    "days_since_last": _sv_days,
                    "advisor_name": str(sv_d.get("advisor_name") or "").strip(),
                    "can_book": False,
                    "is_history_only": True,
                    "suggest_new_enquiry": True,
                    "block_reason": _hist_note,
                })
                if len(out) >= 15:
                    break
        if len(out) < 15:
            _term_rows = conn.execute(
                """
                SELECT id, reg_no, frame_no, customer_name, model, branch, cce_name,
                       mobile_1, mobile_2, mobile_3, mobile_4, service_type, last_service_date, current_status
                FROM customers
                WHERE (
                    LOWER(COALESCE(current_status, '')) LIKE '%service done%'
                    OR LOWER(COALESCE(current_status, '')) LIKE '%skipped%'
                )
                  AND (
                    REPLACE(UPPER(COALESCE(reg_no, '')), ' ', '') LIKE ?
                    OR REPLACE(UPPER(COALESCE(frame_no, '')), ' ', '') LIKE ?
                    OR (? != '' AND (mobile_1 LIKE ? OR mobile_2 LIKE ? OR mobile_3 LIKE ? OR mobile_4 LIKE ?))
                )
                ORDER BY id DESC LIMIT 10
                """,
                (f"%{q_clean}%", f"%{q_clean}%", q_digits, f"%{q_digits}%", f"%{q_digits}%", f"%{q_digits}%", f"%{q_digits}%"),
            ).fetchall()
            for tr in _term_rows:
                td = dict(tr)
                tvk = clean_vehicle_id(td.get("reg_no")).upper() or clean_vehicle_id(td.get("frame_no")).upper()
                if not tvk or tvk in seen_veh_keys:
                    continue
                seen_veh_keys.add(tvk)
                td["all_mobiles"] = extract_customer_mobiles(td)
                td["can_book"] = False
                td["is_history_only"] = True
                td["suggest_new_enquiry"] = True
                td["block_reason"] = f"Status: {td.get('current_status') or 'Service Done'} • Last Service: {td.get('last_service_date') or '-'}"
                out.append(td)
                if len(out) >= 15:
                    break
    return jsonify({"status": "success", "data": out})


@followup_bp.route("/api/followup/inbound_book_appointment", methods=["POST"])
def api_inbound_book_appointment():
    """Allow a 2nd CCE to book an appointment (with optional Pickup & Drop) on an inbound customer call and transfer ownership."""
    data = request.get_json(silent=True) or {}
    cid = data.get("customer_id")
    appt_dt = str(data.get("appointment_date") or "").strip()
    booking_cce = str(data.get("booking_cce_name") or "").strip()
    remarks = str(data.get("remarks") or "").strip()
    branch_in = str(data.get("branch") or "").strip()
    pickup_required = str(data.get("pickup_required") or "No").strip()
    is_pd = pickup_required.lower() in ("yes", "true", "1", "ஆம்")
    type_of_request = str(data.get("type_of_request") or "Pickup & Drop").strip()
    is_p_only = type_of_request.lower() == "pickup only"
    vehicle_condition = str(data.get("vehicle_condition") or "Running Condition").strip()
    pickup_date = str(data.get("pickup_date") or "").strip()
    pickup_time = str(data.get("pickup_time") or "").strip()
    drop_date = "" if is_p_only else str(data.get("drop_date") or "").strip()
    drop_time = "" if is_p_only else str(data.get("drop_time") or "").strip()
    pickup_location = str(data.get("pickup_location") or "").strip()
    dropping_location = "" if is_p_only else (str(data.get("dropping_location") or "").strip() or pickup_location)
    confirmed_pickup_phone = clean_mobile_str(data.get("confirmed_pickup_phone") or "")

    p_req_time = f"{pickup_date} {pickup_time}".strip() if (is_pd and pickup_date and pickup_time) else ""
    d_req_time = f"{drop_date} {drop_time}".strip() if (is_pd and not is_p_only and drop_date and drop_time) else ""
    final_appt_dt = (p_req_time or appt_dt) if is_pd else appt_dt

    if not cid or not final_appt_dt:
        return jsonify({"status": "error", "message": "customer_id and appointment_date are required."}), 400
    if is_pd and (not pickup_date or not pickup_time):
        return jsonify({"status": "error", "message": "Pickup Date & Time Slot are required for Pickup!"}), 400
    if is_pd and not is_p_only and (not drop_date or not drop_time):
        return jsonify({"status": "error", "message": "Dropping Date & Time Slot are required for Pickup & Drop!"}), 400
    if is_pd and not is_valid_location_link(pickup_location):
        return jsonify({"status": "error", "message": "முதலில் Pickup Location (Map / Link) தேர்வு செய்யவும்!"}), 400

    ok_bd, err_bd = validate_not_backdated(final_appt_dt, "Appointment Date")
    if not ok_bd:
        return jsonify({"status": "error", "message": err_bd}), 400
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as conn, pd_slot_transaction(conn):
        row = conn.execute("SELECT * FROM customers WHERE id = ?", (int(cid),)).fetchone()
        if not row:
            return jsonify({"status": "error", "message": "Customer not found"}), 404
        r = dict(row)
        from db import get_dealer_branding
        _inb_brand = get_dealer_branding(conn)
        _inb_eff = [str(b.get("name") or "").strip() for b in (_inb_brand.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
        _inb_default_br = _inb_eff[0] if _inb_eff else "Rathinam Nagar"
        eff_br = normalize_branch_label(branch_in or r.get("branch") or _inb_default_br) or _inb_default_br
        if is_pd:
            ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                conn,
                branch=eff_br,
                pickup_date=pickup_date,
                pickup_time=pickup_time,
                drop_date=drop_date,
                drop_time=drop_time,
                pickup_required=True,
                type_of_request=type_of_request,
                exclude_customer_id=int(cid),
            )
            if not ok_sch:
                return jsonify({"status": "error", "message": err_sch}), code_sch
        else:
            a_d_i, a_s_i = extract_date_and_slot_12h(final_appt_dt)
            if a_d_i and a_s_i:
                ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                    conn, branch=eff_br, appt_date=a_d_i, appt_time=a_s_i,
                    pickup_required=False, exclude_customer_id=int(cid),
                )
                if not ok_sch:
                    return jsonify({"status": "error", "message": err_sch}), code_sch

        st_low = str(r.get("current_status") or "").lower()
        if "service done" in st_low:
            return jsonify({"status": "error", "message": "இந்த வாகனம் ஏற்கனவே சர்வீஸ் முடிந்துள்ளது (Service Done). புதிய அப்பாயின்ட்மென்ட் பதிவு செய்ய முடியாது!"}), 400
        from db import find_recent_service_jc_for_customer, get_dealer_model_hold_days
        _hold_d_inb = get_dealer_model_hold_days(r.get("model") or "", conn=conn)
        _cutoff_inb = (datetime.now().date() - timedelta(days=_hold_d_inb)).isoformat()
        _recent_jc = find_recent_service_jc_for_customer(conn, r, min_date_iso=_cutoff_inb)
        _confirmed_recent = bool(data.get("confirm_recent_service"))
        if _recent_jc and not _confirmed_recent:
            _next_due_est = ""
            try:
                _rj_d = parse_date_obj(_recent_jc["jc_date"])
                if _rj_d:
                    _next_due_est = (_rj_d + timedelta(days=_hold_d_inb)).isoformat()
            except Exception:
                pass
            return jsonify({
                "status": "confirm_required",
                "require_confirm": True,
                "recent_jc": _recent_jc,
                "hold_days": _hold_d_inb,
                "next_due_date": _next_due_est,
                "message": (
                    f"⚠️ இந்த வண்டி {_recent_jc['jc_date']} அன்று ({_recent_jc['service_type']} — JC #{_recent_jc['jc_no']}, "
                    f"KM: {_recent_jc.get('km') or '-'}) சர்வீஸ் பார்த்துள்ளது ({_hold_d_inb}-நாள் வரம்பிற்குள் உள்ளது).\n\n"
                    f"இது High-KM / Rework / Valid Early Visit-ஆ என ஒருமுறை உறுதிப்படுத்தவும்.\n"
                    f"OK = அப்பாயின்ட்மென்ட் பதியவும் | Cancel = நிறுத்திவிட்டு அடுத்த Due Date ({_next_due_est or '-'}) அன்று ஃபாலோ-அப் வரட்டும்."
                ),
            }), 409
        if _recent_jc and _confirmed_recent:
            remarks_note_extra = f"[Confirmed Early Visit after {_recent_jc['service_type']} {_recent_jc['jc_date']} JC #{_recent_jc['jc_no']}]"
            remarks = f"{remarks} | {remarks_note_extra}".strip(" |") if remarks else remarks_note_extra
        if "appointment" in st_low or "reschedule" in st_low or "re-entry" in st_low:
            return jsonify({"status": "error", "message": f"Appointment already exists under {r.get('cce_name')}!"}), 400
        sib = find_sibling_customer_with_active_appointment(conn, r.get("reg_no", ""), r.get("frame_no", ""), exclude_customer_id=int(cid))
        if sib:
            return jsonify({"status": "error", "message": f"Appointment already exists for this vehicle on #{sib['id']} under {sib.get('cce_name') or 'CCE'}!"}), 400
        actor_role_inb = str(session.get("user_role") or data.get("actor_role") or "cce").strip().lower().replace(" ", "_")
        actor_name_inb = str(session.get("user_name") or booking_cce or "").strip()
        old_cce = str(r.get("cce_name") or "").strip()
        is_dropped_recovery = ("dropped" in st_low) or ("pending audit" in st_low)
        fu_already_started = has_followup_started(r)

        canon_target = booking_cce
        target_mob = str(r.get("cce_mobile") or "").strip()
        if actor_role_inb in ("admin", "uploader"):
            old_active = False
            if old_cce:
                old_row_c = conn.execute(
                    "SELECT name, COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS mob FROM cces WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) AND COALESCE(is_left, 0) = 0 LIMIT 1",
                    (old_cce,),
                ).fetchone()
                if old_row_c:
                    old_active = True
                    old_active_mob = clean_mobile_str(old_row_c["mob"])
                    old_active_name = str(old_row_c["name"]).strip()
            if old_active and fu_already_started and not is_dropped_recovery:
                canon_target = old_active_name
                target_mob = old_active_mob
            else:
                rr_inb = pick_next_cce_round_robin(conn, branch=eff_br, service_type=str(r.get("service_type") or ""))
                if not rr_inb:
                    return jsonify({"status": "error", "message": "No active CCE available for Round-Robin assignment!"}), 400
                canon_target = rr_inb["name"]
                target_mob = rr_inb["mobile"]
        elif actor_role_inb != "cce":
            if not booking_cce:
                rr_inb = pick_next_cce_round_robin(conn, branch=eff_br, service_type=str(r.get("service_type") or ""))
                if not rr_inb:
                    return jsonify({"status": "error", "message": "No active CCE available for assignment!"}), 400
                canon_target = rr_inb["name"]
                target_mob = rr_inb["mobile"]
            else:
                cce_r = conn.execute(
                    "SELECT name, COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS mob FROM cces WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) AND COALESCE(is_left, 0) = 0 LIMIT 1",
                    (booking_cce,),
                ).fetchone()
                if not cce_r:
                    return jsonify({
                        "status": "error",
                        "message": "Super Admin உள்நுழைந்திருக்கும்போது எந்த CCE பெயரில் Appointment பதிய வேண்டும் என்பதை Dropdown-ல் தேர்ந்தெடுக்கவும்!",
                    }), 400
                canon_target = str(cce_r["name"]).strip()
                target_mob = clean_mobile_str(cce_r["mob"])
        elif not booking_cce:
            return jsonify({"status": "error", "message": "booking_cce_name is required."}), 400

        is_cross_cce = bool(old_cce and old_cce.lower() != canon_target.lower())
        direct_admin_assign = (actor_role_inb in ("super_admin", "admin", "uploader")) and is_cross_cce
        auto_transferred = bool((is_cross_cce and (not fu_already_started or is_dropped_recovery)) or direct_admin_assign or (not old_cce and canon_target))

        if auto_transferred and actor_role_inb == "cce":
            cce_r = conn.execute(
                "SELECT name, COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS mob FROM cces WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) LIMIT 1",
                (booking_cce,),
            ).fetchone()
            if cce_r:
                canon_target = str(cce_r["name"]).strip()
                target_mob = clean_mobile_str(cce_r["mob"])

        if auto_transferred:
            note = f"Auto-Transferred via Inbound Call: {old_cce or 'Unassigned'} -> {canon_target}" + (f" (by {actor_name_inb})" if actor_role_inb != "cce" else (" (Recovered from Dropped)" if is_dropped_recovery else " (Follow-up not started)"))
        elif is_cross_cce:
            note = f"Inbound Appt by {canon_target} (Pending Super Admin Transfer Approval from {old_cce})"
        else:
            note = f"Booked on Inbound Call" + (f" (by {actor_name_inb})" if actor_role_inb != "cce" else "")
        if is_dropped_recovery:
            note = f"{note} [Recovered from Dropped/Audit]"
        old_rem = str(r.get("remarks") or "").strip()
        final_rem = f"{old_rem} | {note}" + (f" ({remarks})" if remarks else "") if old_rem else (note + (f" ({remarks})" if remarks else ""))
        new_st = f"Appointment Fixed ({'P&D: ' if is_pd else ''}{final_appt_dt}) - Inbound Call"
        if auto_transferred:
            conn.execute(
                """
                UPDATE customers
                SET cce_name = ?, cce_mobile = ?, branch = ?,
                    cce_transfer_note = ?,
                    dropped_reason = CASE WHEN ? = 1 THEN '' ELSE dropped_reason END,
                    contacted_status = 'Appointment Fixed', appointment_date = ?,
                    first_appointment_date = COALESCE(NULLIF(TRIM(first_appointment_date), ''), ?),
                    first_appt_created_at = COALESCE(NULLIF(TRIM(first_appt_created_at), ''), ?),
                    appointment_calling_date = COALESCE(NULLIF(TRIM(appointment_calling_date), ''), ?),
                    appointment_through = 'Inbound Call', appointment_status = 'Pending',
                    current_status = ?, f1_status = COALESCE(NULLIF(TRIM(f1_status), ''), 'Contacted'),
                    f1_date = COALESCE(NULLIF(TRIM(f1_date), ''), ?),
                    remarks = ?, updated_at = ?
                WHERE id = ?
                """,
                (canon_target, target_mob, eff_br, note, 1 if is_dropped_recovery else 0, final_appt_dt, final_appt_dt, now_str, now_str, new_st, now_str, final_rem, now_str, int(cid)),
            )
            veh_lbl = r.get("reg_no") or r.get("frame_no") or f"#{cid}"
            info_msg = f"Vehicle {veh_lbl} was moved from {old_cce} to {canon_target} via Inbound Call (previous follow-up not started)."
            for recip in {old_cce, "Admin", "Super Admin", "Uploader"}:
                if recip:
                    create_cce_overtake_alert(
                        conn, recip, "inbound_auto_transfer", cust_row=r,
                        title="ℹ️ Inbound Auto-Transfer", message=info_msg,
                        payload={"from_cce": old_cce, "to_cce": canon_target, "appt_dt": final_appt_dt},
                    )
        else:
            conn.execute(
                """
                UPDATE customers
                SET branch = ?, cce_transfer_note = ?,
                    dropped_reason = CASE WHEN ? = 1 THEN '' ELSE dropped_reason END,
                    contacted_status = 'Appointment Fixed', appointment_date = ?,
                    first_appointment_date = COALESCE(NULLIF(TRIM(first_appointment_date), ''), ?),
                    first_appt_created_at = COALESCE(NULLIF(TRIM(first_appt_created_at), ''), ?),
                    appointment_calling_date = COALESCE(NULLIF(TRIM(appointment_calling_date), ''), ?),
                    appointment_through = 'Inbound Call', appointment_status = 'Pending',
                    current_status = ?, f1_status = COALESCE(NULLIF(TRIM(f1_status), ''), 'Contacted'),
                    f1_date = COALESCE(NULLIF(TRIM(f1_date), ''), ?),
                    remarks = ?, updated_at = ?
                WHERE id = ?
                """,
                (eff_br, note, 1 if is_dropped_recovery else 0, final_appt_dt, final_appt_dt, now_str, now_str, new_st, now_str, final_rem, now_str, int(cid)),
            )
            if is_cross_cce:
                conn.execute(
                    """
                    INSERT INTO transfer_requests (customer_id, from_cce, to_cce, reason, requested_by, status)
                    VALUES (?, ?, ?, ?, ?, 'pending')
                    """,
                    (int(cid), old_cce, booking_cce, f"Inbound Appointment booked for {final_appt_dt}" + (f" ({remarks})" if remarks else ""), booking_cce),
                )
        if is_pd:
            updated_cust_inb = conn.execute("SELECT * FROM customers WHERE id = ?", (int(cid),)).fetchone()
            p_otp_i = generate_4digit_otp()
            d_otp_i = generate_4digit_otp() if not is_p_only else ""
            sync_pickup_drop_row(conn, updated_cust_inb, {
                "created_at": now_str,
                "source": f"Inbound Call ({booking_cce})",
                "branch": eff_br,
                "vehicle_condition": vehicle_condition,
                "type_of_request": type_of_request,
                "pickup_req_time": p_req_time,
                "drop_req_time": d_req_time,
                "pickup_commitment_time": format_commitment_window(p_req_time),
                "drop_commitment_time": format_commitment_window(d_req_time) if d_req_time else "",
                "pickup_location": pickup_location,
                "dropping_location": dropping_location,
                "confirmed_pickup_phone": confirmed_pickup_phone,
                "booking_confirmation_status": "Confirmed",
                "pickup_otp": p_otp_i,
                "drop_otp": d_otp_i,
                "pickup_otp_status": "Generated" if p_otp_i else "",
                "drop_otp_status": "Generated" if d_otp_i else "",
                "allocated_technician": "",
                "pickup_status": "Pending",
                "drop_status": "Pending",
                "allow_revised": "Yes",
            }, allow_external_geo=True)
            try:
                _saved_pd_inb = get_existing_pickup_row(conn, updated_cust_inb)
                _inb_deliv_msgs = compose_pickup_otp_messages(_saved_pd_inb, cust_row=dict(updated_cust_inb), otp_code=p_otp_i) if _saved_pd_inb else {}
            except Exception:
                _inb_deliv_msgs = {}
        else:
            p_otp_i = ""
            d_otp_i = ""
            _inb_deliv_msgs = {}
        if auto_transferred and is_cross_cce:
            _reassign_active_cycle_logs_on_transfer(conn, int(cid), old_cce, canon_target)
        log_cust_inb = dict(r)
        log_cust_inb["cce_name"] = canon_target if auto_transferred else (old_cce or canon_target)
        log_followup_transition(
            conn, log_cust_inb,
            action_type="inbound_appointment_book",
            actor_name=actor_name_inb or canon_target,
            actor_role=actor_role_inb or "cce",
            updates_applied={"appointment_date": final_appt_dt, "current_status": new_st, "cce_name": canon_target if auto_transferred else old_cce},
            to_stage_override="Appointment Fixed",
            notes=note,
        )
    final_assigned_inb = canon_target if auto_transferred else (old_cce or canon_target)
    rec_tag = " [Recovered from Dropped/Audit]" if is_dropped_recovery else ""
    msg_out = (
        f"{'P&D ' if is_pd else ''}Appointment booked for {final_appt_dt}{rec_tag} | Allotted CCE: {final_assigned_inb}"
        + (f" (Auto-Transferred from {old_cce})" if (auto_transferred and old_cce and old_cce.lower() != canon_target.lower()) else "")
        if auto_transferred
        else (
            f"{'P&D ' if is_pd else ''}Appointment booked for {final_appt_dt}{rec_tag}! Transfer request from {old_cce} to {canon_target} sent to Super Admin for approval."
            if is_cross_cce
            else f"{'P&D ' if is_pd else ''}Appointment booked for {final_appt_dt}{rec_tag} | Allotted CCE: {final_assigned_inb}"
        )
    )
    return jsonify({
        "status": "success",
        "message": msg_out,
        "assigned_cce": final_assigned_inb,
        "is_dropped_recovery": is_dropped_recovery,
        "auto_transferred": auto_transferred,
        "transfer_requested": bool(is_cross_cce and not auto_transferred),
        "pickup_created": is_pd,
        "pickup_otp": p_otp_i,
        "drop_otp": d_otp_i,
        "customer_name": str(r.get("customer_name") or "").strip(),
        "customer_mobile": str(confirmed_pickup_phone or r.get("mobile_1") or "").strip(),
        "customer_message": _inb_deliv_msgs.get("customer_message", ""),
        "advisor_message": _inb_deliv_msgs.get("advisor_message", ""),
        "customer_delivery_message": _inb_deliv_msgs.get("customer_delivery_message", ""),
        "dropping_person_message": _inb_deliv_msgs.get("dropping_person_message", ""),
    })


@followup_bp.route("/api/followup/cherry_pick_audit", methods=["GET", "POST"])
def api_cherry_pick_audit():
    """Log or fetch CCE cherry-picking block attempts (trying Not Started while Call Back / Due Follow-up is pending)."""
    init_db()
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        cce_name = str(data.get("cce_name") or "").strip()
        attempted_reg = str(data.get("attempted_reg") or "").strip()
        pending_count = int(data.get("pending_count") or 0)
        pending_sample = str(data.get("pending_sample") or "").strip()
        cid = int(data.get("customer_id") or 0)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        today_iso = now_str[:10]
        with db_session() as conn:
            cp_msg = f"Blocked opening {attempted_reg or 'New Card'} while {pending_count} Call Back / Due Follow-up(s) pending (e.g. {pending_sample})"
            conn.execute(
                """
                INSERT INTO followup_activity_logs (
                    customer_id, cce_name, actor_name, actor_role, action_type,
                    from_stage, to_stage, event_timestamp, event_date, remarks
                ) VALUES (?, ?, ?, 'cce', 'cherry_pick_blocked', 'Follow-up Not Started', 'Pending Call Back Required', ?, ?, ?)
                """,
                (
                    cid or None, cce_name, cce_name, now_str, today_iso,
                    cp_msg,
                ),
            )
            log_misuse_event(
                conn=conn,
                actor_name=cce_name,
                actor_role="cce",
                action_endpoint="/api/followup/cherry_pick_audit",
                misuse_category="Cherry-Pick Attempt Blocked",
                customer_id=cid or None,
                reg_no=attempted_reg,
                details=cp_msg,
                was_blocked=1,
            )
        return jsonify({"status": "success"})

    date_f = normalize_date_iso(str(request.args.get("date") or "").strip()) or datetime.now().strftime("%Y-%m-%d")
    sess_role_cp = str(session.get("user_role") or "").strip().lower()
    if sess_role_cp not in ("admin", "super_admin"):
        return jsonify({"status": "error", "message": "Admin / Super Admin only"}), 403
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT cce_name, event_timestamp, remarks
            FROM followup_activity_logs
            WHERE action_type = 'cherry_pick_blocked' AND event_date = ?
            ORDER BY id DESC LIMIT 100
            """,
            (date_f,),
        ).fetchall()
    return jsonify({"status": "success", "date": date_f, "data": [dict(r) for r in rows]})


def _infer_complaint_responsibility(explicit_val, complaint_text):
    ev = str(explicit_val or "").strip()
    if ev in ("Advisor", "Technician", "Both"):
        return ev
    low_ct = str(complaint_text or "").lower()
    if any(k in low_ct for k in ("billing", "bill", "amount", "behavior", "behaviour", "delivery", "delay", "advisor", "estimate", "promise", "overcharge", "rude")):
        return "Advisor"
    return "Technician"


@followup_bp.route("/api/advisor/psf_ranking", methods=["GET"])
def api_advisor_psf_ranking():
    """
    Comprehensive Daily Service Advisor Ranking (unified with canonical Stock & Delivery engine):
    - Same-Day Delivery % = Same-Day Delivered / Today Inflow (NEVER artificially 100% by ignoring pending inflows!)
    - Counts ALL Today Delivered vehicles (both Same-Day Inflow & Yesterday/Carryover Stock Cleared Today)
    - Standing Stock Penalty: Open Stock (-1/veh) & Job Completed Undelivered (-3/veh)
    - Returns daily ranking + as_on_date_top2 (1st of month to target_date)
    """
    import math
    target_date = normalize_date_iso(str(request.args.get("date") or "").strip()) or today_ist_date().strftime("%Y-%m-%d")
    month_start = f"{target_date[:7]}-01"
    scope = str(request.args.get("scope") or "daily").strip().lower()
    init_db()
    now_dt = datetime.now()
    with db_session() as conn:
        adv_canon_map, adv_info_map = _build_staff_canon_map(conn, "advisors")
        sv_bill_by_id = {}
        for br_r in conn.execute("SELECT id, invoiced_labour, invoiced_parts FROM service_vehicles").fetchall():
            sv_bill_by_id[int(br_r["id"])] = (float(br_r["invoiced_labour"] or 0.0), float(br_r["invoiced_parts"] or 0.0))

        psf_all_rows = conn.execute(
            """
            SELECT advisor_name, status, created_at, updated_at,
                   COALESCE(NULLIF(TRIM(delivery_date), ''), NULLIF(TRIM(psf_date), ''), TRIM(jc_date), '') AS eff_dt
            FROM psf_cards
            WHERE COALESCE(NULLIF(TRIM(delivery_date), ''), NULLIF(TRIM(psf_date), ''), TRIM(jc_date), '') != ''
            """
        ).fetchall()

        cce_comp_all = conn.execute(
            """
            SELECT prev_service_advisor, customer_complaints, complaint_responsibility,
                   complaint_status, advisor_calling_status, current_status, complaint_datetime, updated_at
            FROM customers
            WHERE TRIM(COALESCE(customer_complaints, '')) != ''
            """
        ).fetchall()

        def _compute_adv_board(start_d, end_d):
            board = {}
            for k_low, ainfo in adv_info_map.items():
                board[k_low] = {
                    "advisor_name": ainfo["name"],
                    "mobile": ainfo["mobile"],
                    "branch": ainfo["branch"],
                    "opening_stock": 0,
                    "today_inflow": 0,
                    "old_stock_cleared": 0,
                    "total_del": 0,
                    "closing_stock": 0,
                    "job_completed_undelivered": 0,
                    "stock_minus_pts": 0.0,
                    "free_jc_count": 0,
                    "paid_jc_count": 0,
                    "accident_jc_count": 0,
                    "labour_amt": 0.0,
                    "parts_amt": 0.0,
                    "same_day_del": 0,
                    "same_day_pct": 0.0,
                    "psf_satisfied_cnt": 0,
                    "dissat_cnt": 0,
                    "dissat_pct": 0.0,
                    "closed_1d": 0,
                    "closed_2d": 0,
                    "closed_3d": 0,
                    "closed_72h": 0,
                    "sla_72h_pct": 100.0,
                    "psf_over3d_days": 0,
                    "cce_dissat_recovered": 0,
                    "cce_dissat_pending": 0,
                    "cce_dissat_unfollowed": 0,
                    "plus_pts": 0.0,
                    "minus_pts": 0.0,
                    "score": 0.0,
                    "gap_to_first": 0.0,
                    "rank": 0,
                }

            entries, _, _ = _iter_canonical_stock_entries(
                conn, ref_start=start_d, ref_end=end_d, include_s605_only_deliveries=True
            )
            ref_dt_rank = parse_date_obj(end_d) or datetime.now().date()
            for e in entries:
                adv = e["adv_stock_key"]
                if not adv or adv.lower() == "unassigned":
                    continue
                k_low = adv.lower()
                ent = board.get(k_low)
                if not ent:
                    ent = {
                        "advisor_name": adv, "mobile": "", "branch": e["eff_br"],
                        "opening_stock": 0, "today_inflow": 0, "old_stock_cleared": 0,
                        "total_del": 0, "closing_stock": 0, "overdue_stock_cnt": 0,
                        "grace_stock_cnt": 0, "job_completed_undelivered": 0,
                        "stock_minus_pts": 0.0, "free_jc_count": 0, "paid_jc_count": 0,
                        "accident_jc_count": 0, "labour_amt": 0.0, "parts_amt": 0.0,
                        "same_day_del": 0, "same_day_pct": 0.0, "psf_satisfied_cnt": 0,
                        "dissat_cnt": 0, "dissat_pct": 0.0, "closed_1d": 0, "closed_2d": 0,
                        "closed_3d": 0, "closed_72h": 0, "sla_72h_pct": 100.0,
                        "psf_over3d_days": 0, "cce_dissat_recovered": 0, "cce_dissat_pending": 0,
                        "cce_dissat_unfollowed": 0, "plus_pts": 0.0, "minus_pts": 0.0,
                        "score": 0.0, "gap_to_first": 0.0, "rank": 0,
                    }
                    board[k_low] = ent

                if e["was_open_at_start"]:
                    ent["opening_stock"] += 1
                if e["is_inflow_in_rng"]:
                    ent["today_inflow"] += 1
                if e["is_del_in_rng"]:
                    ent["total_del"] += 1
                    if e["is_inflow_in_rng"] and e["del_iso"] == e["jc_iso"]:
                        ent["same_day_del"] += 1
                    else:
                        ent["old_stock_cleared"] += 1
                    svc_low = str(e["service_type"] or "").lower()
                    if "accident" in svc_low or "acc" in svc_low or "body" in svc_low or "insurance" in svc_low:
                        ent["accident_jc_count"] += 1
                    elif "free" in svc_low:
                        ent["free_jc_count"] += 1
                    elif "paid" in svc_low:
                        ent["paid_jc_count"] += 1
                    lab_v, prt_v = sv_bill_by_id.get(int(e["sv_id"]), (0.0, 0.0))
                    ent["labour_amt"] += lab_v
                    ent["parts_amt"] += prt_v
                if e["is_closing_open"]:
                    ent["closing_stock"] += 1
                    pen = _evaluate_advisor_open_stock_penalty(e, ref_dt_rank)
                    if pen["is_job_completed"]:
                        ent["job_completed_undelivered"] += 1
                    if pen["is_penalty_due"]:
                        ent["overdue_stock_cnt"] = ent.get("overdue_stock_cnt", 0) + 1
                    else:
                        ent["grace_stock_cnt"] = ent.get("grace_stock_cnt", 0) + 1
                    ent["stock_minus_pts"] = round(ent["stock_minus_pts"] + pen["penalty_pts"], 1)

            for pr in psf_all_rows:
                edt = normalize_date_iso(pr["eff_dt"])
                if not edt or not (start_d <= edt <= end_d):
                    continue
                adv = _canon_staff_name(pr["advisor_name"], adv_canon_map, fallback="")
                if not adv or adv.lower() not in board:
                    continue
                ent = board[adv.lower()]
                ent["dissat_cnt"] += 1
                st_low = str(pr["status"] or "").lower()
                is_closed = st_low.startswith("closed")
                c_dt = parse_dt_flexible(pr["created_at"]) or now_dt
                u_dt = parse_dt_flexible(pr["updated_at"]) or now_dt
                hrs = max(0.0, ((u_dt if is_closed else now_dt) - c_dt).total_seconds() / 3600.0)
                if is_closed:
                    if hrs <= 24.0:
                        ent["closed_1d"] += 1
                        ent["closed_72h"] += 1
                    elif hrs <= 48.0:
                        ent["closed_2d"] += 1
                        ent["closed_72h"] += 1
                    elif hrs <= 72.0:
                        ent["closed_3d"] += 1
                        ent["closed_72h"] += 1
                    else:
                        ent["psf_over3d_days"] += max(1, math.ceil((hrs - 72.0) / 24.0))
                elif hrs > 72.0:
                    ent["psf_over3d_days"] += max(1, math.ceil((hrs - 72.0) / 24.0))

            for cr in cce_comp_all:
                cdt = normalize_date_iso(cr["complaint_datetime"] or cr["updated_at"])
                if not cdt or not (start_d <= cdt <= end_d):
                    continue
                adv = _canon_staff_name(cr["prev_service_advisor"], adv_canon_map, fallback="")
                if not adv or adv.lower() not in board:
                    continue
                resp = _infer_complaint_responsibility(cr["complaint_responsibility"], cr["customer_complaints"])
                if resp not in ("Advisor", "Both"):
                    continue
                ent = board[adv.lower()]
                cur_l = str(cr["current_status"] or "").lower()
                cs_l = str(cr["complaint_status"] or "").lower()
                adv_call_l = str(cr["advisor_calling_status"] or "").strip().lower()
                if "service done" in cur_l or "appointment fixed" in cur_l or cs_l == "satisfied" or "closed" in cs_l or "resolved" in cs_l:
                    ent["cce_dissat_recovered"] += 1
                elif not adv_call_l and cs_l in ("", "open"):
                    ent["cce_dissat_unfollowed"] += 1
                else:
                    ent["cce_dissat_pending"] += 1

            items = list(board.values())
            for x in items:
                x["labour_amt"] = round(x["labour_amt"], 0)
                x["parts_amt"] = round(x["parts_amt"], 0)
                x["weighted_rev"] = round((x["labour_amt"] * 0.70) + (x["parts_amt"] * 0.30), 0)
                x["same_day_pct"] = round((x["same_day_del"] / x["today_inflow"]) * 100.0, 1) if x["today_inflow"] > 0 else 0.0
                x["dissat_pct"] = round((x["dissat_cnt"] / x["total_del"]) * 100.0, 1) if x["total_del"] > 0 else 0.0
                x["sla_72h_pct"] = round((x["closed_72h"] / x["dissat_cnt"]) * 100.0, 1) if x["dissat_cnt"] > 0 else 100.0
                x["psf_satisfied_cnt"] = max(0, x["total_del"] - x["dissat_cnt"])
                x["raw_jc_pts"] = (x["free_jc_count"] * 2.0) + (x["paid_jc_count"] * 3.0) + (x["accident_jc_count"] * 4.0) + (max(0, x["total_del"] - x["free_jc_count"] - x["paid_jc_count"] - x["accident_jc_count"]) * 1.5)
                x["raw_psf_pts"] = (x["psf_satisfied_cnt"] * 1.0) + (x["closed_1d"] * 6.0) + (x["closed_2d"] * 4.0) + (x["closed_3d"] * 2.0)

            max_jc_pts = max([x["raw_jc_pts"] for x in items] or [1.0]) or 1.0
            max_w_rev = max([x["weighted_rev"] for x in items] or [1.0]) or 1.0
            max_psf_pts = max([x["raw_psf_pts"] for x in items] or [1.0]) or 1.0
            max_recov = max([x["cce_dissat_recovered"] for x in items] or [1]) or 1

            for x in items:
                minus_pts = (
                    x["stock_minus_pts"]
                    + (x["dissat_cnt"] * 5.0)
                    + (x["psf_over3d_days"] * 5.0)
                    + (x["cce_dissat_pending"] * 5.0)
                    + (x["cce_dissat_unfollowed"] * 8.0)
                )
                has_activity = (x["total_del"] > 0 or x["raw_jc_pts"] > 0 or x["today_inflow"] > 0)
                if not has_activity:
                    x["plus_pts"] = 0.0
                    x["minus_pts"] = round(minus_pts, 1)
                    x["score"] = 0.0
                    continue
                p_jc = (x["raw_jc_pts"] / float(max_jc_pts)) * 25.0
                p_rev = (x["weighted_rev"] / float(max_w_rev)) * 25.0
                p_sd = (x["same_day_pct"] / 100.0) * 20.0
                p_psf = (x["raw_psf_pts"] / float(max_psf_pts)) * 20.0
                p_recov = (x["cce_dissat_recovered"] / float(max_recov)) * 10.0 if x["cce_dissat_recovered"] > 0 else (10.0 if (x["cce_dissat_pending"] == 0 and x["cce_dissat_unfollowed"] == 0) else 0.0)
                plus_pts = p_jc + p_rev + p_sd + p_psf + p_recov
                x["plus_pts"] = round(plus_pts, 1)
                x["minus_pts"] = round(minus_pts, 1)
                x["score"] = round(min(100.0, max(0.0, plus_pts - minus_pts)), 1)

            items.sort(key=lambda r: (-r["score"], r["job_completed_undelivered"], r["closing_stock"], -r["same_day_pct"], -r["total_del"]))
            top_score = items[0]["score"] if items else 0.0
            for idx, x in enumerate(items, 1):
                x["rank"] = idx
                x["gap_to_first"] = round(max(0.0, top_score - x["score"]), 1)
            return items

        main_start = month_start if scope == "month" else target_date
        items = _compute_adv_board(main_start, target_date)
        as_on_items = items if scope == "month" else _compute_adv_board(month_start, target_date)

    return jsonify({
        "status": "success",
        "scope": scope,
        "month_start": main_start,
        "target_date": target_date,
        "formula": "Delivered(25) + Rev(25) + SameDay/Inflow%(20) + PSF_Sat&SLA(20) + CCE_Recov(10) - OpenStock(-1/v) - JobCompletedPending(-3/v) - PSF_Dissat(-5) - >3d_Late(-5/d) - CCE_Pend(-5/-8)",
        "ranking": items,
        "as_on_date_top2": as_on_items[:2],
        "today_winner": items[0] if (items and items[0]["score"] > 0) else (items[0] if items else None),
    })


@followup_bp.route("/api/technician/ranking", methods=["GET"])
def api_technician_ranking():
    """
    Daily Technician Productivity & Quality Ranking:
    - Counts DELIVERED / COMPLETED services on target_date (del_iso in [start_d, end_d]), including yesterday JCs completed & delivered today!
    - Accident (+4), Paid (+3), Free (+2), Other (+1), Labour 70% / Spares 30%, PSF Satisfied.
    - Deductions: PSF Dissatisfied (-5), CCE Tech-tagged Dissatisfied (-5; Advisor complaints excluded).
    """
    target_date = normalize_date_iso(str(request.args.get("date") or "").strip()) or today_ist_date().strftime("%Y-%m-%d")
    month_start = f"{target_date[:7]}-01"
    scope = str(request.args.get("scope") or "daily").strip().lower()
    init_db()
    with db_session() as conn:
        tech_canon_map, tech_info_map = _build_staff_canon_map(conn, "technicians")
        sv_all = conn.execute(
            """
            SELECT technician_name, branch, resolved_branch, service_type,
                   job_card_date, delivery_date, jc_closed_time, veh_out_time,
                   invoiced_labour, invoiced_parts, has_s605, sheet_type, jc_status, is_pdi
            FROM service_vehicles
            WHERE COALESCE(is_pdi, 0) = 0
              AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
              AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
            """
        ).fetchall()

        psf_all_t = conn.execute(
            """
            SELECT technician_name,
                   COALESCE(NULLIF(TRIM(delivery_date), ''), NULLIF(TRIM(psf_date), ''), TRIM(jc_date), '') AS eff_dt
            FROM psf_cards
            WHERE COALESCE(NULLIF(TRIM(delivery_date), ''), NULLIF(TRIM(psf_date), ''), TRIM(jc_date), '') != ''
            """
        ).fetchall()

        cce_comp_t = conn.execute(
            """
            SELECT prev_service_technician, customer_complaints, complaint_responsibility, complaint_datetime, updated_at
            FROM customers
            WHERE TRIM(COALESCE(customer_complaints, '')) != ''
            """
        ).fetchall()

        def _compute_tech_board(start_d, end_d):
            board = {}
            for k_low, tinfo in tech_info_map.items():
                board[k_low] = {
                    "technician_name": tinfo["name"],
                    "mobile": tinfo["mobile"],
                    "branch": tinfo["branch"],
                    "free_jc_count": 0,
                    "paid_jc_count": 0,
                    "accident_jc_count": 0,
                    "total_service_count": 0,
                    "labour_amt": 0.0,
                    "parts_amt": 0.0,
                    "psf_satisfied_cnt": 0,
                    "psf_dissat_cnt": 0,
                    "cce_tech_dissat_cnt": 0,
                    "plus_pts": 0.0,
                    "minus_pts": 0.0,
                    "score": 0.0,
                    "gap_to_first": 0.0,
                    "rank": 0,
                }

            for sr in sv_all:
                del_iso, is_del_rank = _resolve_sv_delivery_status(sr)
                if not is_del_rank or not del_iso or not (start_d <= del_iso <= end_d):
                    continue
                tn = _canon_staff_name(sr["technician_name"], tech_canon_map, fallback="")
                if not tn:
                    continue
                ent = board.get(tn.lower())
                if not ent:
                    ent = {
                        "technician_name": tn, "mobile": "", "branch": str(sr["resolved_branch"] or sr["branch"] or ""),
                        "free_jc_count": 0, "paid_jc_count": 0, "accident_jc_count": 0,
                        "total_service_count": 0, "labour_amt": 0.0, "parts_amt": 0.0,
                        "psf_satisfied_cnt": 0, "psf_dissat_cnt": 0, "cce_tech_dissat_cnt": 0,
                        "plus_pts": 0.0, "minus_pts": 0.0, "score": 0.0, "gap_to_first": 0.0, "rank": 0,
                    }
                    board[tn.lower()] = ent
                svc_low = str(sr["service_type"] or "").lower()
                if "free" in svc_low:
                    ent["free_jc_count"] += 1
                elif "accident" in svc_low or "acc" in svc_low or "body" in svc_low or "insurance" in svc_low:
                    ent["accident_jc_count"] += 1
                elif "paid" in svc_low:
                    ent["paid_jc_count"] += 1
                ent["total_service_count"] += 1
                ent["psf_satisfied_cnt"] += 1
                ent["labour_amt"] += float(sr["invoiced_labour"] or 0.0)
                ent["parts_amt"] += float(sr["invoiced_parts"] or 0.0)

            for pr in psf_all_t:
                edt = normalize_date_iso(pr["eff_dt"])
                if not edt or not (start_d <= edt <= end_d):
                    continue
                tn = _canon_staff_name(pr["technician_name"], tech_canon_map, fallback="")
                if tn and tn.lower() in board:
                    board[tn.lower()]["psf_dissat_cnt"] += 1

            for cr in cce_comp_t:
                cdt = normalize_date_iso(cr["complaint_datetime"] or cr["updated_at"])
                if not cdt or not (start_d <= cdt <= end_d):
                    continue
                tn = _canon_staff_name(cr["prev_service_technician"], tech_canon_map, fallback="")
                if not tn or tn.lower() not in board:
                    continue
                resp = _infer_complaint_responsibility(cr["complaint_responsibility"], cr["customer_complaints"])
                if resp in ("Technician", "Both"):
                    board[tn.lower()]["cce_tech_dissat_cnt"] += 1

            items = list(board.values())
            for x in items:
                x["labour_amt"] = round(x["labour_amt"], 0)
                x["parts_amt"] = round(x["parts_amt"], 0)
                x["weighted_rev"] = round((x["labour_amt"] * 0.70) + (x["parts_amt"] * 0.30), 0)
                x["psf_satisfied_cnt"] = max(0, x["psf_satisfied_cnt"] - x["psf_dissat_cnt"])
                other_svc = max(0, x["total_service_count"] - x["free_jc_count"] - x["paid_jc_count"] - x["accident_jc_count"])
                x["raw_svc_pts"] = (
                    (x["free_jc_count"] * 2.0)
                    + (x["paid_jc_count"] * 3.0)
                    + (x["accident_jc_count"] * 4.0)
                    + (other_svc * 1.5)
                    + (x["total_service_count"] * 1.0)
                )

            max_svc_pts = max([x["raw_svc_pts"] for x in items] or [1.0]) or 1.0
            max_w_rev = max([x["weighted_rev"] for x in items] or [1.0]) or 1.0
            max_psf_sat = max([x["psf_satisfied_cnt"] for x in items] or [1]) or 1

            for x in items:
                minus_pts = (x["psf_dissat_cnt"] * 5.0) + (x["cce_tech_dissat_cnt"] * 5.0)
                if x["total_service_count"] == 0:
                    x["plus_pts"] = 0.0
                    x["minus_pts"] = round(minus_pts, 1)
                    x["score"] = 0.0
                    continue
                p_svc = (x["raw_svc_pts"] / float(max_svc_pts)) * 35.0
                p_rev = (x["weighted_rev"] / float(max_w_rev)) * 35.0
                p_psf = (x["psf_satisfied_cnt"] / float(max_psf_sat)) * 30.0
                plus_pts = p_svc + p_rev + p_psf
                x["plus_pts"] = round(plus_pts, 1)
                x["minus_pts"] = round(minus_pts, 1)
                x["score"] = round(min(100.0, max(0.0, plus_pts - minus_pts)), 1)

            items.sort(key=lambda r: (-r["score"], -r["total_service_count"], r["psf_dissat_cnt"]))
            top_score = items[0]["score"] if items else 0.0
            for idx, x in enumerate(items, 1):
                x["rank"] = idx
                x["gap_to_first"] = round(max(0.0, top_score - x["score"]), 1)
            return items

        main_start = month_start if scope == "month" else target_date
        items = _compute_tech_board(main_start, target_date)
        as_on_items = items if scope == "month" else _compute_tech_board(month_start, target_date)

    return jsonify({
        "status": "success",
        "scope": scope,
        "month_start": main_start,
        "target_date": target_date,
        "ranking": items,
        "as_on_date_top2": as_on_items[:2],
        "today_winner": items[0] if (items and items[0]["score"] > 0) else (items[0] if items else None),
    })


@followup_bp.route("/api/cce/overtake_alerts", methods=["GET"])
def api_get_cce_overtake_alerts():
    """Return pending mandatory overtake alerts (Online Booking, Pickup OTP Taken, Service Done after Follow-up) for a CCE."""
    cce_name = str(request.args.get("cce_name") or "").strip()
    role = str(request.args.get("role") or "").strip().lower()
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_name = str(session.get("user_name") or "").strip()
    if sess_role:
        if sess_role != "cce":
            return jsonify({"status": "success", "alerts": []})
        role = sess_role
        if sess_name:
            cce_name = sess_name
    if role != "cce" or not cce_name:
        return jsonify({"status": "success", "alerts": []})
    init_db()
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT id, cce_name, alert_type, customer_id, reg_no, customer_name, mobile,
                   title, message, payload_json, status, created_at
            FROM cce_overtake_alerts
            WHERE LOWER(TRIM(cce_name)) = LOWER(TRIM(?))
              AND status = 'pending'
            ORDER BY id ASC
            LIMIT 10
            """,
            (cce_name,),
        ).fetchall()
        alerts = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.get("payload_json") or "{}")
            except Exception:
                d["payload"] = {}
            alerts.append(d)
    return jsonify({"status": "success", "alerts": alerts})


@followup_bp.route("/api/cce/overtake_alerts/ack", methods=["POST"])
def api_ack_cce_overtake_alert():
    """Acknowledge a CCE overtake alert after CCE confirms / checks & updates."""
    data = request.get_json(silent=True) or {}
    alert_id = data.get("alert_id")
    ack_by = str(data.get("ack_by") or "CCE").strip()
    if not alert_id:
        return jsonify({"status": "error", "message": "alert_id required"}), 400
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    init_db()
    with db_session() as conn:
        conn.execute(
            """
            UPDATE cce_overtake_alerts
            SET status = 'acknowledged', ack_at = ?, ack_by = ?
            WHERE id = ?
            """,
            (now_str, ack_by, int(alert_id)),
        )
    return jsonify({"status": "success"})



@followup_bp.route("/api/portal/alerts_and_warnings", methods=["GET"])
def api_portal_alerts_and_warnings():
    """Return role-specific live warnings, Advisor Stock/Job-Completed delivery alerts, 10AM S604 alerts, uploader feedback, and P1 acks."""
    role = str(request.args.get("role") or "").strip().lower()
    user_name = str(request.args.get("user_name") or "").strip()
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_name = str(session.get("user_name") or "").strip()
    if sess_role:
        role = sess_role
        if sess_name:
            user_name = sess_name
    now_dt = datetime.now()
    today_iso = now_dt.strftime("%Y-%m-%d")
    res = {
        "status": "success",
        "cce_followup_warning": "",
        "advisor_psf_warning": "",
        "advisor_psf_count": 0,
        "advisor_psf_items": [],
        "advisor_stock_warning": "",
        "advisor_stock_count": 0,
        "advisor_job_completed_count": 0,
        "advisor_stock_minus_pts": 0.0,
        "advisor_stock_items": [],
        "s604_hourly_alert": "",
        "uploader_upload_feedback": "",
        "priority_ack_items": [],
    }
    init_db()
    with db_session() as conn:
        # 1. 10:00 AM+ hourly S604 check
        if now_dt.hour >= 10:
            last_s604 = conn.execute(
                "SELECT uploaded_at FROM upload_batches WHERE LOWER(COALESCE(batch_type, '')) LIKE '%s604%' OR LOWER(COALESCE(filename, '')) LIKE '%s604%' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            s604_recent = False
            if last_s604 and last_s604["uploaded_at"]:
                try:
                    up_dt = datetime.strptime(str(last_s604["uploaded_at"])[:19], "%Y-%m-%d %H:%M:%S")
                    if (now_dt - up_dt).total_seconds() <= 3600:
                        s604_recent = True
                except Exception:
                    pass
            if role == "cce" and not s604_recent:
                res["s604_hourly_alert"] = "காலை 10 மணிக்கு மேல் 1 மணி நேரத்திற்குள் S604 அப்லோடு ஆகவில்லை — வேதாவிடம் S604 அப்லோடு செய்யச் சொல்லவும்."
            if role == "uploader":
                next_hr = (now_dt + timedelta(hours=1)).strftime("%I:00 %p")
                if s604_recent:
                    res["uploader_upload_feedback"] = "சிறப்பு! குறித்த நேரத்திற்குள் (1 மணி நேரத்திற்குள்) அப்லோடு செய்துவிட்டீர்கள்."
                else:
                    res["uploader_upload_feedback"] = f"தாமதமாக அப்லோடு செய்யப்பட்டுள்ளது — அடுத்த அப்லோடு நேரத்திற்குள் ({next_hr}) சரியாக அப்லோடு செய்யவும்."

        # 2. CCE pending follow-up timing warning
        if role == "cce" and user_name:
            cce_cmap, _ = _build_staff_canon_map(conn, "cces")
            ov_map = _count_cce_overdue_pending_map(conn, today_iso, cce_cmap)
            cn_key = _canon_staff_name(user_name, cce_cmap, fallback=user_name).lower()
            due_cnt = ov_map.get(cn_key, 0)
            if due_cnt > 0:
                res["cce_followup_warning"] = f"ஃபாலோ-அப் நேரம் முடியப் போகிறது! உங்களுக்கு {due_cnt} வண்டிகள் நிலுவையில் உள்ளன — குறித்த நேரத்திற்குள் ஃபாலோ-அப் செய்யவில்லை என்றால் மதிப்பெண் குறையும்."

        # 3. Advisor PSF / Dissatisfied & Morning Open Stock / Job Completed Undelivered warning
        if role == "advisor" and user_name:
            adv_cmap_w, _ = _build_staff_canon_map(conn, "advisors")
            adv_user_canon = _canon_staff_name(user_name, adv_cmap_w, fallback=user_name).lower()
            psf_open_rows = conn.execute(
                """
                SELECT id, reg_no, frame_no, customer_name, complaint_text, psf_date, status, advisor_name
                FROM psf_cards
                WHERE LOWER(COALESCE(status, 'pending')) NOT LIKE 'closed%'
                  AND LOWER(COALESCE(status, 'pending')) NOT LIKE '%resolved%'
                  AND LOWER(COALESCE(status, 'pending')) NOT LIKE '%complet%'
                ORDER BY id DESC
                """
            ).fetchall()
            adv_psf_items = []
            for pr_w in psf_open_rows:
                pr_adv_c = _canon_staff_name(pr_w["advisor_name"], adv_cmap_w, fallback=str(pr_w["advisor_name"] or "").strip()).lower()
                if pr_adv_c == adv_user_canon:
                    adv_psf_items.append({
                        "id": pr_w["id"],
                        "reg_no": str(pr_w["reg_no"] or pr_w["frame_no"] or "-").strip(),
                        "customer_name": str(pr_w["customer_name"] or "Customer").strip(),
                        "complaint_text": str(pr_w["complaint_text"] or "PSF Complaint").strip(),
                        "psf_date": str(pr_w["psf_date"] or "").strip(),
                        "status": str(pr_w["status"] or "Open").strip(),
                    })
            res["advisor_psf_count"] = len(adv_psf_items)
            res["advisor_psf_items"] = adv_psf_items[:25]
            if adv_psf_items:
                res["advisor_psf_warning"] = f"உங்கள் பெயரில் {len(adv_psf_items)} PSF Complaint கார்டு(கள்) நிலுவையில் உள்ளன! வாடிக்கையாளரிடம் விரைவாகப் பேசி வாகனத்தை ஒர்க்ஷாப்பிற்கு வரவழைத்து புகாரைச் சரிசெய்து கொடுக்கவும். தவறும் பட்சத்தில் உங்கள் இன்சென்டிவ் குறையும்."

            stk_data = _get_advisor_pending_delivery_data(conn, today_iso, advisor_filter=user_name)
            res["advisor_stock_count"] = stk_data["open_stock_count"]
            res["advisor_job_completed_count"] = stk_data["job_completed_count"]
            res["advisor_overdue_stock_count"] = stk_data["overdue_stock_count"]
            res["advisor_grace_stock_count"] = stk_data["grace_stock_count"]
            res["advisor_stock_minus_pts"] = stk_data["stock_minus_pts"]
            res["advisor_stock_items"] = stk_data["open_stock_items"]
            if stk_data["open_stock_count"] > 0:
                if stk_data["stock_minus_pts"] > 0:
                    res["advisor_stock_warning"] = (
                        f"உங்கள் கணக்கில் {stk_data['open_stock_count']} வண்டிகள் ஸ்டாக் உள்ளன "
                        f"(இதில் {stk_data['overdue_stock_count']} வண்டிகள் காலக்கெடு தாண்டியவை & {stk_data['job_completed_count']} Job Completed முடிந்தவை)! "
                        f"உடனே டெலிவரி கொடுக்கவில்லை என்றால் Ranking-ல் -{stk_data['stock_minus_pts']} மைனஸ் பாயிண்ட் ஆகும்."
                    )
                else:
                    res["advisor_stock_warning"] = (
                        f"உங்கள் கணக்கில் {stk_data['open_stock_count']} வண்டிகள் Open Stock-ல் உள்ளன "
                        f"(இதில் {stk_data['job_completed_count']} Job Completed முடிந்தவை). தற்போது காலக்கெடுவுக்குள் உள்ளதால் 0 மைனஸ்; விரைந்து டெலிவரி கொடுக்கவும்."
                    )

        # 4. Priority Acknowledge items for Uploader & Admin (CCE Change Request / 1st Free Service Drop)
        if role in ("uploader", "admin", "super_admin"):
            try:
                conn.execute("ALTER TABLE customers ADD COLUMN priority_ack_done INTEGER DEFAULT 0")
            except Exception:
                pass
            p_rows = conn.execute(
                """
                SELECT id, reg_no, customer_name, cce_name, current_status, updated_at
                FROM customers
                WHERE (LOWER(COALESCE(current_status, '')) LIKE '%cce change%'
                       OR LOWER(COALESCE(current_status, '')) LIKE '%1st free service drop%'
                       OR LOWER(COALESCE(current_status, '')) LIKE '%first free service drop%'
                       OR id IN (SELECT customer_id FROM transfer_requests WHERE LOWER(COALESCE(status, 'pending')) = 'pending'))
                  AND COALESCE(priority_ack_done, 0) = 0
                ORDER BY updated_at DESC LIMIT 20
                """
            ).fetchall()
            res["priority_ack_items"] = [dict(r) for r in p_rows]

    return jsonify(res)


@followup_bp.route("/api/advisor/pending_delivery_stock", methods=["GET"])
def api_advisor_pending_delivery_stock():
    """Return Advisor's Job Completed (ready for delivery) and all Open Stock vehicles."""
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_user = str(session.get("user_name") or "").strip()
    target_date = normalize_date_iso(str(request.args.get("date") or "").strip()) or today_ist_date().strftime("%Y-%m-%d")
    advisor_filter = sess_user if (sess_role == "advisor" and sess_user) else str(request.args.get("advisor") or "").strip()
    init_db()
    with db_session() as conn:
        adv_cmap, _ = _build_staff_canon_map(conn, "advisors")
        adv_names = sorted({v for v in adv_cmap.values()})
        data = _get_advisor_pending_delivery_data(conn, target_date, advisor_filter=advisor_filter)
    return jsonify({"status": "success", "advisors": adv_names, **data})


@followup_bp.route("/api/reports/cce_appt_effectiveness", methods=["GET"])
def api_reports_cce_appt_effectiveness():
    """CCE Exact-Date & Reschedule-Date Appointment Conversion Effectiveness Report."""
    from_date = normalize_date_iso(str(request.args.get("from_date") or "").strip())
    to_date = normalize_date_iso(str(request.args.get("to_date") or "").strip())
    staff_filter = str(request.args.get("staff_name") or "").strip().lower()
    branch_filter = normalize_branch_label(str(request.args.get("branch") or "").strip()) if request.args.get("branch") else ""
    today_iso = datetime.now().strftime("%Y-%m-%d")
    if not from_date and not to_date:
        from_date = f"{today_iso[:7]}-01"
        to_date = today_iso

    init_db()
    with db_session() as conn:
        cce_cmap, cce_info = _build_staff_canon_map(conn, "cces")
        by_cce = {}
        for k_low, ci in cce_info.items():
            by_cce[ci["name"]] = {
                "cce_name": ci["name"],
                "branch": ci["branch"],
                "scheduled_due": 0,
                "exact_first_arrived": 0,
                "exact_resched_arrived": 0,
                "exact_total": 0,
                "shifted_arrived": 0,
                "followup_only_arrived": 0,
                "missed_past_due": 0,
                "exact_hit_pct": 0.0,
                "overall_conv_pct": 0.0,
                "weighted_score": 0.0,
            }

        cust_rows = conn.execute(
            """
            SELECT id, reg_no, customer_name, mobile_1, model, branch, cce_name,
                   current_status, f1_date, appointment_date, first_appointment_date,
                   resched_1_date, resched_2_date, reentry_due_date, actual_service_date
            FROM customers
            """
        ).fetchall()

        detail_rows = []
        for cr in cust_rows:
            br_c = normalize_branch_label(cr["branch"] or "") if cr["branch"] else ""
            if branch_filter and br_c.lower() != branch_filter.lower():
                continue
            cn = _canon_staff_name(cr["cce_name"], cce_cmap, fallback="")
            if not cn or cn.lower() in ("unassigned", "system", "cce"):
                continue
            if staff_filter and staff_filter not in cn.lower():
                continue

            row_stat = by_cce.setdefault(cn, {
                "cce_name": cn, "branch": br_c,
                "scheduled_due": 0, "exact_first_arrived": 0, "exact_resched_arrived": 0,
                "exact_total": 0, "shifted_arrived": 0, "followup_only_arrived": 0,
                "missed_past_due": 0, "exact_hit_pct": 0.0, "overall_conv_pct": 0.0, "weighted_score": 0.0,
            })

            conv_kind, target_d, act_d = _classify_cce_service_conversion(cr)
            rs2_d = normalize_date_iso(cr["resched_2_date"])
            rs1_d = normalize_date_iso(cr["resched_1_date"])
            re_d = normalize_date_iso(cr["reentry_due_date"])
            curr_d = normalize_date_iso(cr["appointment_date"])
            first_d = normalize_date_iso(cr["first_appointment_date"])
            sched_d = rs2_d or rs1_d or re_d or curr_d or first_d

            sched_in_rng = bool(sched_d and (not from_date or sched_d >= from_date) and (not to_date or sched_d <= to_date))
            act_in_rng = bool(act_d and (not from_date or act_d >= from_date) and (not to_date or act_d <= to_date))

            if sched_in_rng:
                row_stat["scheduled_due"] += 1
                if not conv_kind and sched_d <= today_iso:
                    st_low = str(cr["current_status"] or "").lower()
                    if "service done" not in st_low:
                        row_stat["missed_past_due"] += 1
                        detail_rows.append({
                            "reg_no": cr["reg_no"] or "",
                            "customer_name": cr["customer_name"] or "",
                            "cce_name": cn,
                            "branch": br_c,
                            "scheduled_date": sched_d,
                            "actual_date": "-",
                            "match_type": "Missed / Not Arrived",
                            "status": cr["current_status"] or "",
                        })

            if conv_kind and (sched_in_rng or act_in_rng):
                lbl = "Follow-up Only (No Appt)"
                if conv_kind == "exact_first":
                    row_stat["exact_first_arrived"] += 1
                    row_stat["exact_total"] += 1
                    lbl = "Exact Appt Date"
                elif conv_kind == "exact_resched":
                    row_stat["exact_resched_arrived"] += 1
                    row_stat["exact_total"] += 1
                    lbl = "Exact Reschedule Date"
                elif conv_kind == "shifted_appt":
                    row_stat["shifted_arrived"] += 1
                    lbl = "Shifted Date (Early/Late)"
                else:
                    row_stat["followup_only_arrived"] += 1
                detail_rows.append({
                    "reg_no": cr["reg_no"] or "",
                    "customer_name": cr["customer_name"] or "",
                    "cce_name": cn,
                    "branch": br_c,
                    "scheduled_date": sched_d or "-",
                    "actual_date": act_d,
                    "match_type": lbl,
                    "status": cr["current_status"] or "",
                })

        rows_out = []
        for s in by_cce.values():
            sd_cnt = s["scheduled_due"]
            s["exact_hit_pct"] = round((s["exact_total"] * 100.0 / sd_cnt), 1) if sd_cnt else 0.0
            s["overall_conv_pct"] = round(((s["exact_total"] + s["shifted_arrived"]) * 100.0 / sd_cnt), 1) if sd_cnt else 0.0
            s["weighted_score"] = round(
                (s["exact_total"] * 3.0) + (s["shifted_arrived"] * 1.5) + (s["followup_only_arrived"] * 1.0), 1
            )
            if sd_cnt > 0 or s["exact_total"] > 0 or s["shifted_arrived"] > 0 or s["followup_only_arrived"] > 0:
                rows_out.append(s)

        rows_out.sort(key=lambda r: (-r["exact_hit_pct"], -r["exact_total"], -r["weighted_score"], r["cce_name"].lower()))
        detail_rows.sort(key=lambda d: (d["match_type"], d["scheduled_date"] or d["actual_date"]), reverse=False)

    return jsonify({
        "status": "success",
        "from_date": from_date,
        "to_date": to_date,
        "rows": rows_out,
        "details": detail_rows[:300],
    })


_CCE_HOURLY_TRACKED_ACTIONS = {
    "followup_round_1",
    "followup_round_2",
    "followup_round_3",
    "callback_update",
    "reschedule",
    "appointment_not_contactable",
    "appointment_dropped",
    "appointment_done_awaiting_s604",
    "service_done",
    "low_km_reschedule",
    "inbound_existing_appointment",
    "inbound_appointment_book",
    "new_inbound_enquiry",
    "new_enquiry",
    "first_msg_sent",
}


def _classify_cce_hourly_log(row_dict):
    """Classify a followup_activity_logs row into New Fresh vs Old Started/Pending sub-buckets."""
    act = str(row_dict.get("action_type") or "").strip().lower()
    if act not in _CCE_HOURLY_TRACKED_ACTIONS:
        return None
    from_low = str(row_dict.get("from_stage") or "").strip().lower()
    to_low = str(row_dict.get("to_stage") or "").strip().lower()
    f_low = str(row_dict.get("followup_status") or "").strip().lower()
    c_low = str(row_dict.get("contacted_status") or "").strip().lower()

    is_new = (
        from_low in ("follow-up not started", "new enquiry", "")
        or act in ("new_inbound_enquiry", "new_enquiry", "first_msg_sent")
    )
    if is_new:
        bucket = "new"
        sub = "new_fu"
        sub_label = "New: Fresh 1st Msg" if act == "first_msg_sent" else (
            "New: Enquiry" if act in ("new_inbound_enquiry", "new_enquiry") else "New: Fresh 1st Call"
        )
    else:
        bucket = "old"
        if act == "callback_update" or "call back" in from_low or "callback" in from_low:
            sub = "old_callback"
            sub_label = "Old: Call Back"
        elif act in ("followup_round_2", "followup_round_3") or "in follow-up" in from_low:
            sub = "old_in_followup"
            sub_label = "Old: Round 2/3 FU"
        else:
            sub = "old_appt_resched"
            sub_label = "Old: Appt / Resched"

    is_appt_fixed = bool(
        "appointment fixed" in to_low
        or "appointment fixed" in c_low
        or act in ("reschedule", "inbound_appointment_book", "inbound_existing_appointment")
        or (act in ("new_inbound_enquiry", "new_enquiry") and "appointment" in to_low)
    )
    is_connected = bool(
        f_low == "contacted"
        or act in (
            "callback_update", "reschedule", "inbound_appointment_book",
            "inbound_existing_appointment", "new_inbound_enquiry", "new_enquiry",
            "low_km_reschedule", "appointment_done_awaiting_s604", "first_msg_sent",
        )
    )
    return {
        "bucket": bucket,
        "sub": sub,
        "sub_label": sub_label,
        "is_appt_fixed": is_appt_fixed,
        "is_connected": is_connected,
    }


def _hour_slot_meta(hr):
    """Map integer hour (0-23) to standardized 1-hour slot key and readable label."""
    def _fmt12_hr(h_val):
        h24 = h_val % 24
        ap = "AM" if h24 < 12 else "PM"
        h12 = h24 % 12 or 12
        return f"{h12}:00 {ap}"

    def _fmt_short(h_val):
        h24 = h_val % 24
        h_nxt = (h24 + 1) % 24
        ap_s = "AM" if h_nxt < 12 or h_nxt == 0 else "PM"
        if h24 < 12 and h_nxt >= 12:
            return f"{h24 % 12 or 12} AM-{h_nxt % 12 or 12} PM"
        return f"{h24 % 12 or 12}-{h_nxt % 12 or 12} {ap_s}"

    return {
        "hour": hr,
        "key": f"{hr:02d}-{(hr + 1):02d}",
        "short_label": _fmt_short(hr),
        "full_label": f"{_fmt12_hr(hr)} to {_fmt12_hr(hr + 1)}",
    }


@followup_bp.route("/api/reports/cce_hourly_work", methods=["GET"])
def api_reports_cce_hourly_work():
    """Return Hour-by-Hour (09:00-10:00 ... 19:00-20:00) CCE Old Pending vs New Fresh activity."""
    from_date = normalize_date_iso(str(request.args.get("from_date") or "").strip())
    to_date = normalize_date_iso(str(request.args.get("to_date") or "").strip())
    staff_filter = str(request.args.get("staff_name") or "").strip().lower()
    branch_filter = normalize_branch_label(str(request.args.get("branch") or "").strip()) if request.args.get("branch") else ""
    today_iso = datetime.now().strftime("%Y-%m-%d")
    if not from_date and not to_date:
        from_date = today_iso
        to_date = today_iso
    elif from_date and not to_date:
        to_date = from_date
    elif to_date and not from_date:
        from_date = to_date

    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_name = str(session.get("user_name") or "").strip()
    if sess_role == "cce" and sess_name:
        staff_filter = sess_name.lower()

    init_db()
    with db_session() as conn:
        cce_cmap, cce_info = _build_staff_canon_map(conn, "cces")
        rows = conn.execute(
            """
            SELECT l.id, l.customer_id, l.cce_name, l.actor_name, l.actor_role, l.action_type,
                   l.from_stage, l.to_stage, l.followup_status, l.contacted_status,
                   l.event_timestamp, l.event_date, l.remarks,
                   c.reg_no, c.frame_no, c.customer_name, c.mobile_1, c.service_type, c.branch AS cust_branch
            FROM followup_activity_logs l
            LEFT JOIN customers c ON c.id = l.customer_id
            WHERE l.event_date >= ? AND l.event_date <= ?
            ORDER BY l.event_timestamp ASC, l.id ASC
            """,
            (from_date, to_date),
        ).fetchall()

        active_hours = set(range(9, 20))  # Always include 09:00 to 20:00 (9-10 AM ... 7-8 PM)
        cce_stats = {}

        def _empty_slot_cell():
            return {
                "old_callback": 0, "old_in_followup": 0, "old_appt_resched": 0,
                "old": 0, "new": 0, "total": 0, "appt_fixed": 0, "connected": 0, "blocked_skips": 0,
            }

        def _ensure_cce_entry(cname, cbr):
            if cname not in cce_stats:
                cce_stats[cname] = {
                    "cce_name": cname,
                    "branch": cbr,
                    "old_callback": 0,
                    "old_in_followup": 0,
                    "old_appt_resched": 0,
                    "old_total": 0,
                    "new_total": 0,
                    "total_actions": 0,
                    "appt_fixed": 0,
                    "connected": 0,
                    "blocked_skips": 0,
                    "by_slot": {},
                }
            return cce_stats[cname]

        for k_low, ci in cce_info.items():
            ci_br = normalize_branch_label(ci.get("branch") or "") if ci.get("branch") else ""
            if branch_filter and ci_br and ci_br.lower() != branch_filter.lower():
                continue
            if staff_filter and staff_filter not in ci["name"].lower():
                continue
            _ensure_cce_entry(ci["name"], ci_br)

        slot_details = []
        for lr in rows:
            d = dict(lr)
            act_low = str(d.get("action_type") or "").strip().lower()
            role_low = str(d.get("actor_role") or "").strip().lower()
            if role_low == "system":
                continue

            raw_actor = str(d.get("actor_name") or "").strip()
            raw_cce = str(d.get("cce_name") or "").strip()
            # Prefer canonical CCE matching actor first (handles cross/temp cover), else assigned cce
            cn = ""
            if raw_actor and raw_actor.lower() in cce_cmap:
                cn = cce_cmap[raw_actor.lower()]
            elif raw_cce and raw_cce.lower() in cce_cmap:
                cn = cce_cmap[raw_cce.lower()]
            else:
                cn = _canon_staff_name(raw_actor or raw_cce, cce_cmap, fallback="")
            if not cn or cn.lower() in ("system", "unassigned", "online customer"):
                continue

            cce_br = normalize_branch_label((cce_info.get(cn.lower()) or {}).get("branch") or d.get("cust_branch") or "")
            if branch_filter and cce_br.lower() != branch_filter.lower():
                continue
            if staff_filter and staff_filter not in cn.lower():
                continue

            ev_dt = _parse_any_dt_safe(d.get("event_timestamp"))
            if not ev_dt:
                continue
            hr = ev_dt.hour
            active_hours.add(hr)
            s_meta = _hour_slot_meta(hr)
            skey = s_meta["key"]

            entry = _ensure_cce_entry(cn, cce_br)
            cell = entry["by_slot"].setdefault(skey, _empty_slot_cell())

            if act_low == "cherry_pick_blocked":
                entry["blocked_skips"] += 1
                cell["blocked_skips"] += 1
                continue

            cls = _classify_cce_hourly_log(d)
            if not cls:
                continue

            entry["total_actions"] += 1
            cell["total"] += 1
            if cls["bucket"] == "new":
                entry["new_total"] += 1
                cell["new"] += 1
            else:
                entry["old_total"] += 1
                cell["old"] += 1
                sub_k = cls["sub"]
                entry[sub_k] += 1
                cell[sub_k] += 1

            if cls["is_appt_fixed"]:
                entry["appt_fixed"] += 1
                cell["appt_fixed"] += 1
            if cls["is_connected"]:
                entry["connected"] += 1
                cell["connected"] += 1

            slot_details.append({
                "log_id": d.get("id"),
                "event_date": d.get("event_date") or ev_dt.strftime("%Y-%m-%d"),
                "event_timestamp": ev_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "time_display": ev_dt.strftime("%I:%M %p").lstrip("0"),
                "slot_key": skey,
                "slot_label": s_meta["full_label"],
                "cce_name": cn,
                "branch": cce_br,
                "customer_id": d.get("customer_id"),
                "reg_no": str(d.get("reg_no") or d.get("frame_no") or "-").strip(),
                "customer_name": str(d.get("customer_name") or "-").strip(),
                "mobile": str(d.get("mobile_1") or "-").strip(),
                "service_type": str(d.get("service_type") or "-").strip(),
                "work_bucket": "New" if cls["bucket"] == "new" else "Old",
                "work_sub": cls["sub"],
                "work_sub_label": cls["sub_label"],
                "action_type": str(d.get("action_type") or ""),
                "from_stage": str(d.get("from_stage") or ""),
                "to_stage": str(d.get("to_stage") or ""),
                "followup_status": str(d.get("followup_status") or ""),
                "contacted_status": str(d.get("contacted_status") or ""),
                "is_appt_fixed": cls["is_appt_fixed"],
                "remarks": str(d.get("remarks") or "").strip(),
            })

        ordered_slots = [_hour_slot_meta(h) for h in sorted(active_hours)]
        cce_rows_out = sorted(cce_stats.values(), key=lambda x: (-x["total_actions"], x["cce_name"]))

        # Ensure every CCE has every active slot populated for clean table rendering
        slot_team_totals = {}
        for sm in ordered_slots:
            sk = sm["key"]
            tot_c = _empty_slot_cell()
            tot_c.update({"slot_key": sk, "short_label": sm["short_label"], "full_label": sm["full_label"]})
            for ce in cce_rows_out:
                c_cell = ce["by_slot"].setdefault(sk, _empty_slot_cell())
                for k_num in ("old_callback", "old_in_followup", "old_appt_resched", "old", "new", "total", "appt_fixed", "connected", "blocked_skips"):
                    tot_c[k_num] += c_cell[k_num]
            slot_team_totals[sk] = tot_c

        grand = {
            "old_callback": sum(c["old_callback"] for c in cce_rows_out),
            "old_in_followup": sum(c["old_in_followup"] for c in cce_rows_out),
            "old_appt_resched": sum(c["old_appt_resched"] for c in cce_rows_out),
            "old_total": sum(c["old_total"] for c in cce_rows_out),
            "new_total": sum(c["new_total"] for c in cce_rows_out),
            "total_actions": sum(c["total_actions"] for c in cce_rows_out),
            "appt_fixed": sum(c["appt_fixed"] for c in cce_rows_out),
            "connected": sum(c["connected"] for c in cce_rows_out),
            "blocked_skips": sum(c["blocked_skips"] for c in cce_rows_out),
        }

        return jsonify({
            "status": "success",
            "from_date": from_date,
            "to_date": to_date,
            "slots": ordered_slots,
            "cce_rows": cce_rows_out,
            "slot_totals": slot_team_totals,
            "grand_totals": grand,
            "details": slot_details[:1500],
        })


@followup_bp.route("/api/portal/ack_priority_alert", methods=["POST"])
def api_ack_priority_alert():
    """Acknowledge a First-Priority CCE Change Request or 1st Free Service Drop alert."""
    data = request.get_json(silent=True) or {}
    cid = data.get("customer_id")
    if not cid:
        return jsonify({"status": "error", "message": "customer_id required"}), 400
    init_db()
    with db_session() as conn:
        try:
            conn.execute("ALTER TABLE customers ADD COLUMN priority_ack_done INTEGER DEFAULT 0")
        except Exception:
            pass
        conn.execute("UPDATE customers SET priority_ack_done = 1 WHERE id = ?", (int(cid),))
    return jsonify({"status": "success"})


@followup_bp.route("/api/admin/fix_service_details_and_saranya", methods=["POST"])
def api_fix_service_details_and_saranya():
    """Run portal-wide cleanup: backfill service details, clear false follow-ups, reverse unverified Service Done."""
    init_db()
    with db_session() as conn:
        res = run_auto_portal_cleanup(conn)
    return jsonify({
        "status": "success",
        "duplicates_merged": res.get("duplicates_merged", 0),
        "updated_service_details": res["updated_service_details"],
        "cleared_saranya_cards": res["cleared_false_followups"],
        "reversed_awaiting_s604": res["reversed_awaiting_s604"],
        "reversed_manual_service_done": res["reversed_manual_service_done"],
    })



def _free_step_from_label(svc_text):
    """Map Free Service label text to step number 1..5, or None if not Free Service."""
    s = str(svc_text or "").strip().lower()
    if "free" not in s:
        return None
    if any(t in s for t in ("first", "1st", "free 1", "fs1")):
        return 1
    if any(t in s for t in ("second", "2nd", "free 2", "fs2")):
        return 2
    if any(t in s for t in ("third", "3rd", "free 3", "fs3")):
        return 3
    if any(t in s for t in ("fourth", "4th", "free 4", "fs4")):
        return 4
    if any(t in s for t in ("fifth", "5th", "free 5", "fs5")):
        return 5
    return None


@followup_bp.route("/api/reports/free_service_due_vs_done", methods=["GET"])
def api_reports_free_service_due_vs_done():
    """
    Clean 3-Origin Free Service Due vs Done (Own Sale + Sub-Dealer + Other Dealer + EV 6M/12M/18M/24M)
    for ANY selected month (Apr to current). S604 job_card_date based Done; vehicle_sales based Due.
    """
    from service_schedule import get_model_schedule

    raw_month = str(request.args.get("month") or "").strip()
    from_dt_arg = str(request.args.get("from_date") or "").strip()
    if not raw_month and len(from_dt_arg) >= 7:
        raw_month = from_dt_arg[:7]
    if not re.match(r"^\d{4}-\d{2}$", raw_month):
        raw_month = datetime.now().strftime("%Y-%m")
    branch_filter = str(request.args.get("branch") or "").strip()
    br_low = branch_filter.lower()

    step_names = {1: "1st Free", 2: "2nd Free", 3: "3rd Free", 4: "4th Free", 5: "5th Free"}
    init_db()
    with db_session() as conn:
        from db import get_dealer_default_branch
        _, _has_brs_fs1 = get_dealer_default_branch(conn)
        if not _has_brs_fs1:
            br_low = ""
        sales_rows = conn.execute(
            """
            SELECT frame_no, invoice_date, model_color, model_family,
                   customer_name, phone, mobile, is_ad, sub_dealer_name
            FROM vehicle_sales
            WHERE TRIM(COALESCE(invoice_date, '')) != ''
            """
        ).fetchall()

        all_sale_frames = {}
        own_due_buckets = {i: [] for i in range(1, 6)}
        sub_due_buckets = {i: [] for i in range(1, 6)}
        ev_due_buckets = {m: [] for m in (6, 12, 18, 24)}

        for sr in sales_rows:
            fno = clean_vehicle_id(sr["frame_no"])
            if not fno:
                continue
            sale_dt = parse_date_obj(sr["invoice_date"])
            if not sale_dt:
                continue
            sub_nm = str(sr["sub_dealer_name"] or "").strip()
            is_sub = bool(int(sr["is_ad"] or 0) == 1 or sub_nm != "")
            model_txt = str(sr["model_family"] or sr["model_color"] or "").strip()
            mob_txt = clean_mobile_str(sr["mobile"]) or clean_mobile_str(sr["phone"])
            sale_iso = sale_dt.strftime("%Y-%m-%d")

            all_sale_frames[fno] = {
                "frame_no": fno, "sale_date": sale_iso, "sale_dt": sale_dt, "model": model_txt,
                "customer_name": str(sr["customer_name"] or "").strip(), "mobile": mob_txt,
                "is_sub_dealer": is_sub, "sub_dealer_name": sub_nm,
            }

            _, m_sched = get_model_schedule(model_txt)
            is_ev_m = bool(m_sched.get("is_ev")) or any(t in model_txt.lower() for t in ("iqube", "i-qube", "orbiter"))
            if is_ev_m:
                if sale_iso >= "2025-01-01" and not is_sub:
                    for m_cnt in (6, 12, 18, 24):
                        due_dt = sale_dt + timedelta(days=m_cnt * 30)
                        if due_dt.strftime("%Y-%m") == raw_month:
                            ev_due_buckets[m_cnt].append({
                                "frame_no": fno, "reg_no": "", "customer_name": str(sr["customer_name"] or "").strip(),
                                "mobile": mob_txt, "model": model_txt, "sale_date": sale_iso,
                                "due_date": due_dt.strftime("%Y-%m-%d"), "due_dt": due_dt,
                                "origin": "Own Sale (EV)", "service_type": f"EV {m_cnt}M Periodic",
                            })
                continue

            for step_days, _cutoff_km, svc_lbl in (m_sched.get("free_steps") or []):
                st_idx = _free_step_from_label(svc_lbl)
                if not st_idx:
                    continue
                due_dt = sale_dt + timedelta(days=int(step_days))
                if due_dt.strftime("%Y-%m") == raw_month:
                    rec = {
                        "frame_no": fno, "reg_no": "", "customer_name": str(sr["customer_name"] or "").strip(),
                        "mobile": mob_txt, "model": model_txt, "sale_date": sale_iso,
                        "due_date": due_dt.strftime("%Y-%m-%d"), "service_type": step_names[st_idx],
                        "origin": f"Sub-Dealer ({sub_nm or 'AD'})" if is_sub else "Own Sale",
                    }
                    if is_sub:
                        sub_due_buckets[st_idx].append(rec)
                    else:
                        own_due_buckets[st_idx].append(rec)

        # Load S604 service_vehicles (Free + EV Periodic)
        sv_rows = conn.execute(
            """
            SELECT reg_no, frame_no, customer_name, mobile, mobile_1, model,
                   job_card_date, service_type, jc_no, jc_status, branch, resolved_branch,
                   is_pdi, sale_date
            FROM service_vehicles
            WHERE LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
              AND COALESCE(is_pdi, 0) = 0
              AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
              AND TRIM(COALESCE(job_card_date, '')) != ''
            ORDER BY job_card_date ASC, id ASC
            """
        ).fetchall()

        sv_by_frame_step = {}
        sv_ev_by_frame = {}
        other_prior_by_frame = {}

        for sv in sv_rows:
            jc_dt = parse_date_obj(sv["job_card_date"])
            if not jc_dt:
                continue
            sv_br = str(sv["resolved_branch"] or sv["branch"] or "").strip()
            if br_low and br_low not in sv_br.lower():
                continue
            fno = clean_vehicle_id(sv["frame_no"])
            rno = clean_vehicle_id(sv["reg_no"])
            if not fno:
                continue
            jc_iso = jc_dt.strftime("%Y-%m-%d")
            sv_item = {
                "frame_no": fno, "reg_no": rno, "jc_no": str(sv["jc_no"] or "").strip(),
                "jc_date": jc_iso, "jc_dt": jc_dt, "jc_month": jc_dt.strftime("%Y-%m"),
                "customer_name": str(sv["customer_name"] or "").strip(),
                "mobile": clean_mobile_str(sv["mobile_1"]) or clean_mobile_str(sv["mobile"]),
                "model": str(sv["model"] or "").strip(), "branch": sv_br,
                "service_type": str(sv["service_type"] or "").strip(),
                "sale_date": normalize_date_iso(sv["sale_date"]) or "",
            }
            if any(t in sv_item["model"].lower() for t in ("iqube", "i-qube", "orbiter")):
                sv_ev_by_frame.setdefault(fno, []).append(sv_item)
            st_idx = _free_step_from_label(sv["service_type"])
            if st_idx:
                if (fno, st_idx) not in sv_by_frame_step:
                    sv_by_frame_step[(fno, st_idx)] = sv_item
                if fno not in all_sale_frames:
                    prev_rec = other_prior_by_frame.get(fno)
                    if not prev_rec or st_idx > prev_rec["step_idx"]:
                        other_prior_by_frame[fno] = {"step_idx": st_idx, "sv": sv_item}

        # Other Dealer Next Free Service Due (based on prior Free Service at our workshop)
        other_due_buckets = {i: [] for i in range(1, 6)}
        step_gap_days = {1: 60, 2: 120, 3: 185, 4: 180, 5: 180}
        for fno, p_info in other_prior_by_frame.items():
            nxt_step = p_info["step_idx"] + 1
            if nxt_step > 5:
                continue
            sv_p = p_info["sv"]
            _, m_sched = get_model_schedule(sv_p["model"])
            steps_len = len(m_sched.get("free_steps") or [])
            if nxt_step > steps_len:
                continue
            due_dt = sv_p["jc_dt"] + timedelta(days=step_gap_days.get(nxt_step, 120))
            if due_dt.strftime("%Y-%m") == raw_month:
                other_due_buckets[nxt_step].append({
                    "frame_no": fno, "reg_no": sv_p["reg_no"],
                    "customer_name": sv_p["customer_name"], "mobile": sv_p["mobile"],
                    "model": sv_p["model"], "sale_date": sv_p["sale_date"] or "-",
                    "due_date": due_dt.strftime("%Y-%m-%d"),
                    "service_type": step_names[nxt_step], "origin": "Other Dealer (Prev Svc)",
                })

        lists = {}
        def _add_list(k, item):
            lists.setdefault(k, []).append(item)

        def _eval_bucket(bucket_list, st_idx, origin_key):
            done_c = pend_c = 0
            for rec in bucket_list:
                sv = sv_by_frame_step.get((rec["frame_no"], st_idx))
                det = {
                    "frame_no": rec["frame_no"], "reg_no": sv["reg_no"] if sv else rec.get("reg_no", ""),
                    "customer_name": rec["customer_name"] or (sv["customer_name"] if sv else ""),
                    "mobile": rec["mobile"] or (sv["mobile"] if sv else ""),
                    "model": rec["model"] or (sv["model"] if sv else ""),
                    "sale_date": rec["sale_date"], "due_date": rec["due_date"],
                    "jc_date": sv["jc_date"] if sv else "-", "jc_no": sv["jc_no"] if sv else "-",
                    "branch": sv["branch"] if sv else "-", "origin": rec["origin"],
                    "status": "Done" if sv else "Pending / Skipped",
                }
                _add_list(f"{origin_key}_{st_idx}_due", det)
                _add_list(f"{origin_key}_all_due", det)
                _add_list(f"tot_{st_idx}_due", det)
                _add_list("tot_all_due", det)
                if sv:
                    done_c += 1
                    _add_list(f"{origin_key}_{st_idx}_done", det)
                    _add_list(f"{origin_key}_all_done", det)
                    _add_list(f"tot_{st_idx}_done", det)
                    _add_list("tot_all_done", det)
                else:
                    pend_c += 1
                    _add_list(f"{origin_key}_{st_idx}_pend", det)
                    _add_list(f"{origin_key}_all_pend", det)
                    _add_list(f"tot_{st_idx}_pend", det)
                    _add_list("tot_all_pend", det)
            return len(bucket_list), done_c, pend_c

        rows = []
        tot = {k: 0 for k in ("own_due", "own_done", "own_pend", "sub_due", "sub_done", "sub_pend", "oth_due", "oth_done", "oth_pend", "tot_due", "tot_done", "tot_pend")}
        for st_idx in range(1, 6):
            o_d, o_dn, o_p = _eval_bucket(own_due_buckets[st_idx], st_idx, "own")
            s_d, s_dn, s_p = _eval_bucket(sub_due_buckets[st_idx], st_idx, "sub")
            t_d, t_dn, t_p = _eval_bucket(other_due_buckets[st_idx], st_idx, "oth")
            all_d, all_dn, all_p = o_d + s_d + t_d, o_dn + s_dn + t_dn, o_p + s_p + t_p
            rows.append({
                "step_idx": st_idx, "service_type": step_names[st_idx],
                "own_due": o_d, "own_done": o_dn, "own_pend": o_p,
                "sub_due": s_d, "sub_done": s_dn, "sub_pend": s_p,
                "oth_due": t_d, "oth_done": t_dn, "oth_pend": t_p,
                "tot_due": all_d, "tot_done": all_dn, "tot_pend": all_p,
                "done_pct": round((all_dn * 100.0 / all_d), 1) if all_d > 0 else 0.0,
            })
            for k, v in (("own_due", o_d), ("own_done", o_dn), ("own_pend", o_p),
                         ("sub_due", s_d), ("sub_done", s_dn), ("sub_pend", s_p),
                         ("oth_due", t_d), ("oth_done", t_dn), ("oth_pend", t_p),
                         ("tot_due", all_d), ("tot_done", all_dn), ("tot_pend", all_p)):
                tot[k] += v
        tot["done_pct"] = round((tot["tot_done"] * 100.0 / tot["tot_due"]), 1) if tot["tot_due"] > 0 else 0.0

        # EV 6M / 12M / 18M / 24M rows
        ev_rows = []
        ev_tot = {"due": 0, "done": 0, "pend": 0}
        for m_cnt in (6, 12, 18, 24):
            e_d = e_dn = e_p = 0
            for rec in ev_due_buckets[m_cnt]:
                sv_list = sv_ev_by_frame.get(rec["frame_no"], [])
                matched_ev = next((sv for sv in sv_list if abs((sv["jc_dt"] - rec["due_dt"]).days) <= 45), None)
                det = {
                    "frame_no": rec["frame_no"], "reg_no": matched_ev["reg_no"] if matched_ev else "",
                    "customer_name": rec["customer_name"], "mobile": rec["mobile"],
                    "model": rec["model"], "sale_date": rec["sale_date"], "due_date": rec["due_date"],
                    "jc_date": matched_ev["jc_date"] if matched_ev else "-", "jc_no": matched_ev["jc_no"] if matched_ev else "-",
                    "branch": matched_ev["branch"] if matched_ev else "-", "origin": "Own Sale (EV 6M)",
                    "status": "Done" if matched_ev else "Pending / Skipped",
                }
                _add_list(f"ev_{m_cnt}_due", det); _add_list("ev_all_due", det)
                e_d += 1
                if matched_ev:
                    e_dn += 1; _add_list(f"ev_{m_cnt}_done", det); _add_list("ev_all_done", det)
                else:
                    e_p += 1; _add_list(f"ev_{m_cnt}_pend", det); _add_list("ev_all_pend", det)
            ev_rows.append({"months": m_cnt, "label": f"EV {m_cnt} Months", "due": e_d, "done": e_dn, "pend": e_p, "done_pct": round((e_dn * 100.0 / e_d), 1) if e_d > 0 else 0.0})
            ev_tot["due"] += e_d; ev_tot["done"] += e_dn; ev_tot["pend"] += e_p
        ev_tot["done_pct"] = round((ev_tot["done"] * 100.0 / ev_tot["due"]), 1) if ev_tot["due"] > 0 else 0.0

    return jsonify({
        "status": "success", "month": raw_month, "branch": branch_filter or "All Branches",
        "rows": rows, "total": tot, "ev_rows": ev_rows, "ev_total": ev_tot, "lists": lists,
    })


@followup_bp.route("/api/reports/free_service_simple_summary", methods=["GET"])
def api_reports_free_service_simple_summary():
    """Separate zero-confusion report: This Month Own-Sale Due vs Total S604 Free Services Done."""
    from service_schedule import get_model_schedule

    raw_month = str(request.args.get("month") or "").strip()
    from_dt_arg = str(request.args.get("from_date") or "").strip()
    if not raw_month and len(from_dt_arg) >= 7:
        raw_month = from_dt_arg[:7]
    if not re.match(r"^\d{4}-\d{2}$", raw_month):
        raw_month = datetime.now().strftime("%Y-%m")
    branch_filter = str(request.args.get("branch") or "").strip()
    br_low = branch_filter.lower()
    step_names = {1: "1st Free", 2: "2nd Free", 3: "3rd Free", 4: "4th Free", 5: "5th Free"}

    init_db()
    with db_session() as conn:
        from db import get_dealer_default_branch
        _, _has_brs_fs2 = get_dealer_default_branch(conn)
        if not _has_brs_fs2:
            br_low = ""
        due_map = {i: [] for i in range(1, 6)}
        for sr in conn.execute("SELECT frame_no, invoice_date, model_color, model_family, customer_name, phone, mobile, is_ad, sub_dealer_name FROM vehicle_sales WHERE TRIM(COALESCE(invoice_date, '')) != ''").fetchall():
            if int(sr["is_ad"] or 0) == 1 or str(sr["sub_dealer_name"] or "").strip() != "":
                continue
            fno = clean_vehicle_id(sr["frame_no"])
            sdt = parse_date_obj(sr["invoice_date"])
            if not fno or not sdt:
                continue
            m_txt = str(sr["model_family"] or sr["model_color"] or "").strip()
            _, m_sched = get_model_schedule(m_txt)
            for sd_days, _, lbl in (m_sched.get("free_steps") or []):
                st_idx = _free_step_from_label(lbl)
                if not st_idx:
                    continue
                ddt = sdt + timedelta(days=int(sd_days))
                if ddt.strftime("%Y-%m") == raw_month:
                    due_map[st_idx].append({
                        "frame_no": fno, "reg_no": "", "customer_name": str(sr["customer_name"] or ""),
                        "mobile": clean_mobile_str(sr["mobile"]) or clean_mobile_str(sr["phone"]),
                        "model": m_txt, "sale_date": sdt.strftime("%Y-%m-%d"), "due_date": ddt.strftime("%Y-%m-%d"),
                        "jc_date": "-", "jc_no": "-", "branch": "-", "origin": "Own Sale", "status": "Due",
                    })

        done_map = {i: [] for i in range(1, 6)}
        seen_d = set()
        for sv in conn.execute("SELECT reg_no, frame_no, customer_name, mobile, mobile_1, model, job_card_date, service_type, jc_no, jc_status, branch, resolved_branch, is_pdi FROM service_vehicles WHERE LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%' AND COALESCE(is_pdi, 0) = 0 AND LOWER(COALESCE(service_type, '')) LIKE '%free%'").fetchall():
            st_idx = _free_step_from_label(sv["service_type"])
            jc_dt = parse_date_obj(sv["job_card_date"])
            if not st_idx or not jc_dt or jc_dt.strftime("%Y-%m") != raw_month:
                continue
            sv_br = str(sv["resolved_branch"] or sv["branch"] or "").strip()
            if br_low and br_low not in sv_br.lower():
                continue
            fno = clean_vehicle_id(sv["frame_no"]) or clean_vehicle_id(sv["reg_no"])
            if not fno or (fno, st_idx) in seen_d:
                continue
            seen_d.add((fno, st_idx))
            done_map[st_idx].append({
                "frame_no": clean_vehicle_id(sv["frame_no"]), "reg_no": clean_vehicle_id(sv["reg_no"]),
                "customer_name": str(sv["customer_name"] or ""), "mobile": clean_mobile_str(sv["mobile_1"]) or clean_mobile_str(sv["mobile"]),
                "model": str(sv["model"] or ""), "sale_date": "-", "due_date": "-",
                "jc_date": jc_dt.strftime("%Y-%m-%d"), "jc_no": str(sv["jc_no"] or ""),
                "branch": sv_br, "origin": "S604 Free Done", "status": step_names[st_idx],
            })

        lists = {}
        rows = []
        tot_due = tot_done = 0
        for i in range(1, 6):
            d_cnt, dn_cnt = len(due_map[i]), len(done_map[i])
            lists[f"s_due_{i}"] = due_map[i]; lists.setdefault("s_due_all", []).extend(due_map[i])
            lists[f"s_done_{i}"] = done_map[i]; lists.setdefault("s_done_all", []).extend(done_map[i])
            rows.append({"step_idx": i, "service_type": step_names[i], "due": d_cnt, "done": dn_cnt, "pct": round((dn_cnt * 100.0 / d_cnt), 1) if d_cnt > 0 else 0.0})
            tot_due += d_cnt; tot_done += dn_cnt

    return jsonify({
        "status": "success", "month": raw_month, "branch": branch_filter or "All Branches",
        "rows": rows, "total": {"due": tot_due, "done": tot_done, "pct": round((tot_done * 100.0 / tot_due), 1) if tot_due > 0 else 0.0},
        "lists": lists,
    })


def _shift_year_month(y, m, delta_months):
    tot = (y * 12 + (m - 1)) + delta_months
    return tot // 12, (tot % 12) + 1


def _compute_psf_refollowup_window(batch_param, ref_dt=None):
    """
    Return (batch_key, window_start_iso, window_end_iso, open_date_iso, cutoff_date_iso, label)
    Rules:
      - 1st–15th service/delivery (same month M) -> opens 25th of SAME month M (before HO calls 1st–15th of M+1)
      - 16th–30/31st service/delivery (month M) -> opens 10th of NEXT month M+1 (before HO calls 16th–31st of M+1)
      - Active working list cutoff -> 5th of the month AFTER open_date (keeps historical reports)
    """
    d = ref_dt or datetime.now().date()
    b = str(batch_param or "auto").strip().lower()

    # Support explicit historical YYYY-MM-10 / YYYY-MM-25 keys
    m_exp = re.match(r"^(\d{4})-(\d{2})-(10|25)$", b)
    if m_exp:
        oy, om, oday = int(m_exp.group(1)), int(m_exp.group(2)), int(m_exp.group(3))
        b = "25th" if oday == 25 else "10th"
        open_d = datetime(oy, om, oday).date()
    else:
        y, m = d.year, d.month
        if b in ("auto", ""):
            if d.day <= 5:
                # 1st..5th of month: previous month's 25th batch is still within the 5th cutoff
                oy, om = _shift_year_month(y, m, -1)
                b = "25th"
                open_d = datetime(oy, om, 25).date()
            elif d.day >= 25:
                oy, om = y, m
                b = "25th"
                open_d = datetime(oy, om, 25).date()
            else:
                oy, om = y, m
                b = "10th"
                open_d = datetime(oy, om, 10).date()
        elif b == "25th":
            oy, om = (y, m) if d.day >= 6 else _shift_year_month(y, m, -1)
            open_d = datetime(oy, om, 25).date()
        else:
            oy, om = y, m
            b = "10th"
            open_d = datetime(oy, om, 10).date()

    if b == "25th":
        # 25th Batch: Same month 1st..15th service/delivery (HO calls 1st..15th of next month)
        start_d = datetime(open_d.year, open_d.month, 1).date()
        end_d = datetime(open_d.year, open_d.month, 15).date()
        lbl = f"25th Batch ({start_d.strftime('%d-%b-%Y')} to {end_d.strftime('%d-%b-%Y')} → Opens {open_d.strftime('%d-%b-%Y')})"
    else:
        # 10th Batch: Previous month 16th..end service/delivery (HO calls 16th..end of current month)
        sy, sm = _shift_year_month(open_d.year, open_d.month, -1)
        start_d = datetime(sy, sm, 16).date()
        end_d = datetime(open_d.year, open_d.month, 1).date() - timedelta(days=1)
        lbl = f"10th Batch ({start_d.strftime('%d-%b-%Y')} to {end_d.strftime('%d-%b-%Y')} → Opens {open_d.strftime('%d-%b-%Y')})"

    cy, cm = _shift_year_month(open_d.year, open_d.month, 1)
    cutoff_d = datetime(cy, cm, 5).date()
    return (f"{open_d.year:04d}-{open_d.month:02d}-{open_d.day:02d}", start_d.isoformat(), end_d.isoformat(), open_d.isoformat(), cutoff_d.isoformat(), lbl)


def _classify_psf_refollowup_card_state(log_r, psf_done_flag, del_dt, open_dt, today_d):
    """
    Determine canonical (refollowup_status, queue_bucket, is_pending, is_satisfied_done, is_dissat)
    for a PSF Re-follow-up vehicle:
      - Unstarted before open_dt OR unstarted first-time follow-up within 10d of delivery -> NOT Pending ('scheduled')
      - 'Completed (Full Mark Assured)' -> removed immediately from active working list ('completed_satisfied')
      - 'Dissatisfied Resolved' -> ('completed_dissat')
      - 'Re-Follow-up Dissatisfied (Pending)' -> ('dissat_pending', is_pending=True, is_dissat=True)
      - 'Call Back' / 'Not Contacted (...)' -> ('callback', is_pending=True)
      - Untouched & due -> ('Pending (Fresh)', 'fresh', is_pending=True)
    """
    raw_st = str((log_r or {}).get("status") or "").strip()
    call_st = str((log_r or {}).get("call_status") or "").strip()
    nps_val = str((log_r or {}).get("nps_assurance") or "").strip()

    if raw_st:
        st_l = raw_st.lower()
        if "dissatisfied resolved" in st_l or ("resolved" in st_l and "dissat" in st_l):
            return raw_st, "completed_dissat", False, False, True
        if "dissat" in st_l or "dissat" in nps_val.lower():
            return "Re-Follow-up Dissatisfied (Pending)", "dissat_pending", True, False, True
        if "completed" in st_l or "full mark" in st_l:
            return raw_st, "completed_satisfied", False, True, False
        if "not contacted" in st_l or "call back" in st_l or "callback" in st_l or call_st.lower() in ("switch off", "not reachable", "ringing not response", "cut the call", "call back"):
            return raw_st, "callback", True, False, False

    if today_d < open_dt:
        return f"Scheduled (Opens {open_dt.strftime('%d-%b')})", "scheduled", False, False, False
    if not psf_done_flag and del_dt and (today_d - del_dt).days < 10:
        return "First-Time Follow-up Pending (Wait)", "scheduled", False, False, False
    return "Pending (Fresh)", "fresh", True, False, False


def _build_psf_refollowup_payload(conn, advisor_filter="", batch_param="auto", include_history=False, ref_dt=None):
    today_d = ref_dt or datetime.now().date()
    batch_key, w_start, w_end, open_iso, cutoff_iso, batch_label = _compute_psf_refollowup_window(batch_param, ref_dt=today_d)
    open_dt = parse_date_obj(open_iso) or today_d
    cutoff_dt = parse_date_obj(cutoff_iso) or today_d
    is_expired_after_5th = bool(today_d > cutoff_dt)

    age_years = ensure_psf_refollowup_table(conn)
    cutoff_sale_dt = today_d - timedelta(days=age_years * 365)
    sv_det_reg, sv_det_frame = build_sv_latest_details_map(conn)

    psf_by_key = {}
    for pr in conn.execute("SELECT reg_no, frame_no, psf_date, rating, status, complaint_text, admin_approval_status, advisor_name, technician_name FROM psf_cards ORDER BY id DESC").fetchall():
        for k in (clean_vehicle_id(pr["reg_no"]).lower(), clean_vehicle_id(pr["frame_no"]).lower()):
            if k and k not in psf_by_key:
                psf_by_key[k] = dict(pr)

    logs_by_sv = {int(r["sv_id"]): dict(r) for r in conn.execute("SELECT * FROM psf_refollowup_logs WHERE batch_key = ?", (batch_key,)).fetchall()}
    cust_mobs_re = {}
    cust_meta_re = {}
    for cmr in conn.execute("SELECT reg_no, frame_no, mobile_1, mobile_2, mobile_3, mobile_4, prev_service_advisor, prev_service_technician, psf_rating FROM customers ORDER BY id DESC").fetchall():
        ml = [clean_mobile_str(cmr[mc]) for mc in ("mobile_1", "mobile_2", "mobile_3", "mobile_4") if clean_mobile_str(cmr[mc])]
        d_cm = dict(cmr)
        for vk in (clean_vehicle_id(cmr["reg_no"]).lower(), clean_vehicle_id(cmr["frame_no"]).lower()):
            if not vk:
                continue
            if ml:
                cust_mobs_re.setdefault(vk, []).extend(ml)
            if vk not in cust_meta_re:
                cust_meta_re[vk] = d_cm

    adv_cmap_re, _ = _build_staff_canon_map(conn, "advisors")
    adv_filter_canon = _canon_staff_name(advisor_filter, adv_cmap_re, fallback=advisor_filter).lower() if advisor_filter else ""
    adv_names_re = {
        str(ar["name"] or "").strip()
        for ar in conn.execute("SELECT name FROM advisors ORDER BY name ASC").fetchall()
        if str(ar["name"] or "").strip()
    }

    sv_rows = conn.execute(
        """
        SELECT id, reg_no, frame_no, model, customer_name, mobile, mobile_1, mobile_2,
               branch, resolved_branch, advisor_name, technician_name, job_card_date,
               delivery_date, jc_closed_time, veh_out_time, service_type, sale_date,
               psf_status, psf_rating, psf_date, is_pdi, jc_status
        FROM service_vehicles
        WHERE COALESCE(is_pdi, 0) = 0
          AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
        ORDER BY id DESC
        """
    ).fetchall()

    all_cards = []
    seen_veh = set()
    for sv in sv_rows:
        del_raw = str(sv["delivery_date"] or sv["jc_closed_time"] or sv["veh_out_time"] or "").strip()
        del_dt = parse_date_obj(del_raw)
        if not del_dt:
            continue
        del_iso = del_dt.strftime("%Y-%m-%d")
        if not (w_start <= del_iso <= w_end):
            continue
        s_dt = parse_date_obj(sv["sale_date"])
        if s_dt and s_dt < cutoff_sale_dt:
            continue
        rk = clean_vehicle_id(sv["reg_no"]).lower()
        fk = clean_vehicle_id(sv["frame_no"]).lower()
        vkey = rk or fk
        if not vkey or vkey in seen_veh:
            continue
        seen_veh.add(vkey)

        p_info = (psf_by_key.get(rk) if rk else None) or (psf_by_key.get(fk) if fk else None)
        sv_det = (sv_det_reg.get(rk) if rk else None) or (sv_det_frame.get(fk) if fk else None) or {}
        cm_re = (cust_meta_re.get(rk) if rk else None) or (cust_meta_re.get(fk) if fk else None) or {}

        raw_adv_nm = (
            str(sv["advisor_name"] or "").strip()
            or str((p_info or {}).get("advisor_name") or "").strip()
            or str(sv_det.get("prev_service_advisor") or "").strip()
            or str(cm_re.get("prev_service_advisor") or "").strip()
        )
        adv_nm = _canon_staff_name(raw_adv_nm, adv_cmap_re, fallback=raw_adv_nm)
        if adv_nm:
            adv_names_re.add(adv_nm)
        if adv_filter_canon and adv_nm.lower() != adv_filter_canon:
            continue

        tech_nm = (
            str(sv["technician_name"] or "").strip()
            or str((p_info or {}).get("technician_name") or "").strip()
            or str(sv_det.get("prev_service_technician") or "").strip()
            or str(cm_re.get("prev_service_technician") or "").strip()
        )

        psf_done_flag = bool(p_info or str(sv["psf_status"] or "").strip() or str(sv["psf_date"] or "").strip())
        psf_st_lbl = (str(sv["psf_status"] or "").strip() or ("S702 Complaint" if p_info else ("Done" if psf_done_flag else "Not Done")))
        psf_rating_val = str((p_info.get("rating") if p_info else "") or sv["psf_rating"] or cm_re.get("psf_rating") or "").strip()
        psf_date_val = str((p_info.get("psf_date") if p_info else "") or sv["psf_date"] or "").strip()
        comp_resolved = True
        if p_info:
            p_st_low = str(p_info.get("status") or "").strip().lower()
            if not (p_st_low.startswith("closed") or "resolved" in p_st_low or "complet" in p_st_low):
                comp_resolved = False

        log_r = logs_by_sv.get(int(sv["id"])) or {}
        ref_status, q_bucket, is_pending, is_sat_done, is_re_dissat = _classify_psf_refollowup_card_state(
            log_r, psf_done_flag, del_dt, open_dt, today_d
        )

        sv_mobs = [clean_mobile_str(sv["mobile_1"]), clean_mobile_str(sv["mobile"]), clean_mobile_str(sv["mobile_2"])] + (cust_mobs_re.get(rk, []) if rk else []) + (cust_mobs_re.get(fk, []) if fk else [])
        all_mobs_re = list(dict.fromkeys([m for m in sv_mobs if m]))
        all_cards.append({
            "sv_id": sv["id"],
            "reg_no": str(sv["reg_no"] or "").strip(),
            "frame_no": str(sv["frame_no"] or "").strip(),
            "customer_name": str(sv["customer_name"] or "").strip(),
            "mobile": all_mobs_re[0] if all_mobs_re else "",
            "all_mobiles": all_mobs_re,
            "model": str(sv["model"] or "").strip(),
            "branch": str(sv["resolved_branch"] or sv["branch"] or "").strip(),
            "advisor_name": adv_nm,
            "technician_name": tech_nm,
            "service_type": str(sv["service_type"] or "").strip(),
            "delivery_date": del_iso,
            "sale_date": s_dt.strftime("%Y-%m-%d") if s_dt else "-",
            "psf_done": psf_done_flag,
            "psf_status": psf_st_lbl,
            "psf_rating": psf_rating_val or "-",
            "psf_date": psf_date_val or "-",
            "complaint_resolved": comp_resolved,
            "s702_complaint": bool(p_info),
            "batch_key": batch_key,
            "open_date": open_iso,
            "cutoff_date": cutoff_iso,
            "refollowup_status": ref_status,
            "queue_bucket": q_bucket,
            "is_pending": is_pending,
            "is_satisfied_done": is_sat_done,
            "is_refollowup_dissatisfied": is_re_dissat,
            "call_status": log_r.get("call_status") or "",
            "nps_assurance": log_r.get("nps_assurance") or "",
            "resolution_action": log_r.get("resolution_action") or "",
            "self_checked": bool(log_r.get("self_checked")),
            "attempts": int(log_r.get("attempts") or 0),
            "remarks": log_r.get("remarks") or "",
        })

    # Active working list rules:
    # 1) After 5th of next month -> clear old pending/dissatisfied rows from active list (preserving history in reports)
    # 2) Remove Satisfied (Full Mark Assured) customers immediately from active working list
    if include_history:
        out_cards = all_cards
    elif is_expired_after_5th:
        out_cards = []
    else:
        out_cards = [c for c in all_cards if c["queue_bucket"] not in ("completed_satisfied", "completed_dissat")]

    summary = {
        "due": len(all_cards),
        "fresh": sum(1 for c in out_cards if c["queue_bucket"] == "fresh"),
        "callback": sum(1 for c in out_cards if c["queue_bucket"] == "callback"),
        "dissat_pending": sum(1 for c in out_cards if c["queue_bucket"] == "dissat_pending"),
        "scheduled": sum(1 for c in out_cards if c["queue_bucket"] == "scheduled"),
        "full_mark": sum(1 for c in all_cards if c["queue_bucket"] == "completed_satisfied"),
        "dissat_resolved": sum(1 for c in all_cards if c["queue_bucket"] == "completed_dissat"),
        "pending": sum(1 for c in out_cards if c["is_pending"]),
    }

    return {
        "status": "success",
        "batch_key": batch_key,
        "batch_label": batch_label,
        "open_date": open_iso,
        "cutoff_date": cutoff_iso,
        "is_expired_after_5th": is_expired_after_5th,
        "is_before_open": bool(today_d < open_dt),
        "age_limit_years": age_years,
        "advisors": sorted(adv_names_re),
        "summary": summary,
        "cards": out_cards,
    }


@followup_bp.route("/api/advisor/psf_refollowup_cards", methods=["GET"])
def api_advisor_psf_refollowup_cards():
    """Return Advisor-only delivered vehicles for 10th / 25th Head Office NPS PSF Re-Follow-up."""
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_user = str(session.get("user_name") or "").strip()
    advisor_filter = sess_user if (sess_role == "advisor" and sess_user) else str(request.args.get("advisor") or "").strip()
    batch_param = str(request.args.get("batch") or "auto").strip()
    include_hist = str(request.args.get("include_history") or "").strip() in ("1", "true", "yes")
    init_db()
    with db_session() as conn:
        payload = _build_psf_refollowup_payload(
            conn,
            advisor_filter=advisor_filter,
            batch_param=batch_param,
            include_history=include_hist,
        )
    return jsonify(payload)


@followup_bp.route("/api/advisor/psf_refollowup_update", methods=["POST"])
def api_advisor_psf_refollowup_update():
    """Save Advisor PSF Re-Follow-up call status, NPS full-mark assurance & Re-Follow-up Dissatisfied tracking."""
    data = request.get_json(silent=True) or {}
    sv_id = data.get("sv_id")
    batch_key = str(data.get("batch_key") or "").strip()
    call_status = str(data.get("call_status") or "").strip()
    nps_assurance = str(data.get("nps_assurance") or "").strip()
    resolution_action = str(data.get("resolution_action") or "").strip()
    self_checked = bool(data.get("self_checked", False))
    remarks = str(data.get("remarks") or "").strip()
    cb_date = str(data.get("callback_date") or "").strip()

    if not sv_id or not batch_key or not call_status:
        return jsonify({"status": "error", "message": "sv_id, batch_key and call_status are required."}), 400
    if "wrong" in call_status.lower():
        return jsonify({"status": "error", "message": "Wrong Number option is not allowed in PSF Re-Follow-up."}), 400

    final_status = "Pending (Fresh)"
    if call_status.lower() == "contacted":
        nps_low = nps_assurance.lower()
        if "dissat" not in nps_low and ("full mark" in nps_low or bool(re.search(r"\bsatisfied\b", nps_low))):
            final_status = "Completed (Full Mark Assured)"
        else:
            if resolution_action and self_checked:
                final_status = "Dissatisfied Resolved"
            else:
                if not remarks and not resolution_action:
                    return jsonify({"status": "error", "message": "Dissatisfied கஸ்டமருக்கு புகார் விவரம் (Remarks) அல்லது Action தேர்வு செய்யவும்!"}), 400
                final_status = "Re-Follow-up Dissatisfied (Pending)"
    elif call_status.lower() in ("call back", "callback"):
        final_status = f"Call Back ({cb_date})" if cb_date else "Call Back"
        if cb_date and cb_date not in remarks:
            remarks = f"[Callback: {cb_date}] {remarks}".strip()
    else:
        final_status = f"Not Contacted ({call_status})"

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    init_db()
    with db_session() as conn:
        ensure_psf_refollowup_table(conn)
        sv = conn.execute("SELECT * FROM service_vehicles WHERE id = ?", (int(sv_id),)).fetchone()
        if not sv:
            return jsonify({"status": "error", "message": "Service record not found."}), 404
        existing = conn.execute("SELECT id, attempts FROM psf_refollowup_logs WHERE sv_id = ? AND batch_key = ?", (int(sv_id), batch_key)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE psf_refollowup_logs
                SET call_status = ?, nps_assurance = ?, resolution_action = ?, self_checked = ?,
                    remarks = ?, status = ?, attempts = ?, updated_at = ?
                WHERE id = ?
                """,
                (call_status, nps_assurance, resolution_action, 1 if self_checked else 0, remarks, final_status, int(existing["attempts"] or 0) + 1, now_str, existing["id"]),
            )
        else:
            conn.execute(
                """
                INSERT INTO psf_refollowup_logs (
                    sv_id, reg_no, frame_no, customer_name, mobile, model, branch,
                    advisor_name, technician_name, delivery_date, batch_key,
                    call_status, nps_assurance, resolution_action, self_checked, remarks, status, attempts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    int(sv_id), str(sv["reg_no"] or ""), str(sv["frame_no"] or ""), str(sv["customer_name"] or ""),
                    clean_mobile_str(sv["mobile_1"]) or clean_mobile_str(sv["mobile"]), str(sv["model"] or ""),
                    str(sv["resolved_branch"] or sv["branch"] or ""), str(sv["advisor_name"] or ""),
                    str(sv["technician_name"] or ""), str(sv["delivery_date"] or sv["jc_closed_time"] or ""),
                    batch_key, call_status, nps_assurance, resolution_action, 1 if self_checked else 0,
                    remarks, final_status, now_str,
                ),
            )
    return jsonify({"status": "success", "final_status": final_status})


def _get_cce_visible_cards_limit(conn):
    """Return per-dealership max visible pending cards for CCE (0 = Unlimited)."""
    try:
        from db import get_active_dealer_code
        dc = get_active_dealer_code()
        row = conn.execute(
            "SELECT setting_value FROM portal_settings WHERE setting_key = ?",
            (f"cce_visible_cards_limit_{dc}",),
        ).fetchone()
        if row and str(row["setting_value"] or "").strip().isdigit():
            val = int(str(row["setting_value"]).strip())
            return max(0, min(50, val))
    except Exception:
        pass
    return 0


@followup_bp.route("/api/admin/cce_visible_cards_setting", methods=["GET", "POST"])
def api_admin_cce_visible_cards_setting():
    """Get or update how many pending cards a CCE can see at one time (0 = Unlimited)."""
    from db import get_active_dealer_code
    init_db()
    with db_session() as conn:
        dc = get_active_dealer_code()
        s_key = f"cce_visible_cards_limit_{dc}"
        if request.method == "POST":
            sess_role = str(session.get("user_role") or "").strip().lower()
            if sess_role != "super_admin":
                return jsonify({"status": "error", "message": "Super Admin access required!"}), 403
            data = request.get_json(silent=True) or {}
            try:
                lim = max(0, min(50, int(data.get("limit") if data.get("limit") is not None else 0)))
            except Exception:
                lim = 0
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """
                INSERT INTO portal_settings (setting_key, setting_value, updated_by, updated_at)
                VALUES (?, ?, 'super_admin', ?)
                ON CONFLICT(setting_key) DO UPDATE SET
                    setting_value = excluded.setting_value,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (s_key, str(lim), now_str),
            )
            lbl = "Unlimited" if lim == 0 else f"{lim} card(s)"
            return jsonify({"status": "success", "limit": lim, "message": f"CCE Visible Cards Limit set to {lbl}!"})
        return jsonify({"status": "success", "limit": _get_cce_visible_cards_limit(conn)})


@followup_bp.route("/api/admin/psf_refollowup_settings", methods=["GET", "POST"])
def api_admin_psf_refollowup_settings():
    """Get or update PSF Re-Follow-up Vehicle Age Limit (Years from Date of Sale)."""
    init_db()
    with db_session() as conn:
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            try:
                yrs = max(1, min(15, int(data.get("age_limit_years") or 5)))
            except Exception:
                yrs = 5
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "INSERT OR REPLACE INTO portal_settings (setting_key, setting_value, updated_at) VALUES ('psf_refollowup_age_limit_years', ?, ?)",
                (str(yrs), now_str),
            )
            return jsonify({"status": "success", "age_limit_years": yrs})
        age_yrs = ensure_psf_refollowup_table(conn)
        return jsonify({"status": "success", "age_limit_years": age_yrs})


@followup_bp.route("/api/reports/psf_refollowup", methods=["GET"])
def api_reports_psf_refollowup():
    """Advisor-wise PSF Re-Follow-up (10th / 25th NPS Batch) summary report with clickable drilldown lists (strictly separate from S702 PSF)."""
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_user = str(session.get("user_name") or "").strip()
    advisor_filter = sess_user if (sess_role == "advisor" and sess_user) else str(request.args.get("advisor") or "").strip()
    batch_param = str(request.args.get("batch") or "auto").strip()
    init_db()
    with db_session() as conn:
        d = _build_psf_refollowup_payload(
            conn,
            advisor_filter=advisor_filter,
            batch_param=batch_param,
            include_history=True,
        )
    cards = d.get("cards") or []
    by_adv = {}
    for c in cards:
        adv = c["advisor_name"] or "Unassigned"
        ent = by_adv.setdefault(adv, {
            "advisor": adv,
            "due": 0,
            "total": 0,
            "contacted": 0,
            "full_mark": 0,
            "dissatisfied": 0,
            "dissat_pending": 0,
            "dissat_resolved": 0,
            "not_contacted": 0,
            "pending": 0,
            "scheduled": 0,
        })
        ent["due"] += 1
        ent["total"] += 1
        qb = c.get("queue_bucket") or "fresh"
        if qb == "completed_satisfied":
            ent["contacted"] += 1
            ent["full_mark"] += 1
        elif qb == "completed_dissat":
            ent["contacted"] += 1
            ent["dissatisfied"] += 1
            ent["dissat_resolved"] += 1
        elif qb == "dissat_pending":
            ent["contacted"] += 1
            ent["dissatisfied"] += 1
            ent["dissat_pending"] += 1
            ent["pending"] += 1
        elif qb == "callback":
            ent["not_contacted"] += 1
            ent["pending"] += 1
        elif qb == "scheduled":
            ent["scheduled"] += 1
        else:
            ent["pending"] += 1
    return jsonify({
        "status": "success",
        "batch_key": d.get("batch_key"),
        "batch_label": d.get("batch_label"),
        "open_date": d.get("open_date"),
        "cutoff_date": d.get("cutoff_date"),
        "rows": sorted(by_adv.values(), key=lambda x: (-x["due"], x["advisor"])),
        "cards": cards,
    })


@followup_bp.route("/api/super_admin/misuse_logs", methods=["GET"])
def api_super_admin_misuse_logs():
    """Super Admin ONLY: Consolidated Misuse Audit Log (blocked attempts, active scan, reversals, security tampers)."""
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_name = str(session.get("user_name") or "").strip()
    req_role = str(request.args.get("role") or request.headers.get("X-User-Role") or "").strip().lower()
    if sess_role != "super_admin":
        log_security_tamper(
            sess_name or str(request.args.get("user_name") or "Unknown"),
            sess_role or req_role or "unauthenticated",
            "super_admin",
            "/api/super_admin/misuse_logs",
            request.remote_addr or "",
            "Unauthorized attempt to view Super Admin Misuse Log",
        )
        return jsonify({"status": "error", "message": "Super Admin access required!"}), 403

    init_db()
    with db_session() as conn:
        live_scan = audit_and_reverse_same_day_misuse(conn, apply_fix=False)
        blocked_rows = conn.execute(
            """
            SELECT id, event_timestamp, event_date, actor_name, actor_role, action_endpoint,
                   misuse_category, customer_id, reg_no, customer_name, details, was_blocked
            FROM misuse_audit_logs
            ORDER BY id DESC
            LIMIT 300
            """
        ).fetchall()
        blocked_logs = [dict(r) for r in blocked_rows]

        seen_cp = {
            (str(b.get("actor_name") or "").lower(), str(b.get("event_timestamp") or ""))
            for b in blocked_logs
            if b.get("misuse_category") == "Cherry-Pick Attempt Blocked"
        }
        cp_rows = conn.execute(
            """
            SELECT l.id, l.event_timestamp, l.event_date, COALESCE(NULLIF(TRIM(l.actor_name), ''), l.cce_name) AS actor_name,
                   l.actor_role, l.customer_id, l.remarks,
                   COALESCE(c.reg_no, c.frame_no, '') AS reg_no,
                   COALESCE(c.customer_name, '') AS customer_name
            FROM followup_activity_logs l
            LEFT JOIN customers c ON c.id = l.customer_id
            WHERE LOWER(COALESCE(l.action_type, '')) = 'cherry_pick_blocked'
            ORDER BY l.id DESC
            LIMIT 100
            """
        ).fetchall()
        for cp in cp_rows:
            k = (str(cp["actor_name"] or "").lower(), str(cp["event_timestamp"] or ""))
            if k in seen_cp:
                continue
            blocked_logs.append({
                "id": f"cp_{cp['id']}",
                "event_timestamp": str(cp["event_timestamp"] or ""),
                "event_date": str(cp["event_date"] or ""),
                "actor_name": str(cp["actor_name"] or "CCE"),
                "actor_role": str(cp["actor_role"] or "cce"),
                "action_endpoint": "/api/followup/cherry_pick_audit",
                "misuse_category": "Cherry-Pick Attempt Blocked",
                "customer_id": cp["customer_id"],
                "reg_no": str(cp["reg_no"] or ""),
                "customer_name": str(cp["customer_name"] or ""),
                "details": str(cp["remarks"] or ""),
                "was_blocked": 1,
            })

        blocked_logs.sort(key=lambda x: str(x.get("event_timestamp") or ""), reverse=True)

        rev_rows = conn.execute(
            """
            SELECT l.id, l.customer_id, l.cce_name, l.actor_name, l.actor_role,
                   l.from_stage, l.to_stage, l.event_timestamp, l.event_date, l.remarks,
                   COALESCE(c.reg_no, c.frame_no, '') AS reg_no,
                   COALESCE(c.customer_name, '') AS customer_name
            FROM followup_activity_logs l
            LEFT JOIN customers c ON c.id = l.customer_id
            WHERE LOWER(COALESCE(l.action_type, '')) = 'misuse_reversal'
            ORDER BY l.id DESC
            LIMIT 300
            """
        ).fetchall()
        reversed_logs = [dict(r) for r in rev_rows]

        sec_rows = conn.execute(
            """
            SELECT id, user_name, actual_role, attempted_role, endpoint, ip_address, details, created_at
            FROM security_audit_logs
            ORDER BY id DESC
            LIMIT 150
            """
        ).fetchall()
        security_tamper_logs = [dict(r) for r in sec_rows]

    staff_map = {}

    def _bump(name, role_lbl, field):
        nm = str(name or "").strip() or "Unknown"
        key = nm.lower()
        ent = staff_map.setdefault(key, {
            "staff_name": nm,
            "role": str(role_lbl or "").strip() or "-",
            "active_unfixed": 0,
            "blocked_attempts": 0,
            "reversed_history": 0,
            "security_tampers": 0,
            "total": 0,
        })
        if ent["role"] == "-" and role_lbl:
            ent["role"] = str(role_lbl).strip()
        ent[field] += 1
        ent["total"] += 1

    for it in (live_scan.get("items") or []):
        _bump(it.get("cce_name") or "Unassigned", "cce", "active_unfixed")
    for b in blocked_logs:
        _bump(b.get("actor_name") or "Unknown", b.get("actor_role") or "-", "blocked_attempts")
    for rv in reversed_logs:
        _bump(rv.get("cce_name") or rv.get("actor_name") or "Unassigned", "cce", "reversed_history")
    for s in security_tamper_logs:
        _bump(s.get("user_name") or "Unknown", s.get("actual_role") or "-", "security_tampers")

    staff_summary = sorted(staff_map.values(), key=lambda x: (-x["total"], x["staff_name"].lower()))
    return jsonify({
        "status": "success",
        "live_scan": live_scan,
        "blocked_logs": blocked_logs,
        "reversed_logs": reversed_logs,
        "security_tamper_logs": security_tamper_logs,
        "staff_summary": staff_summary,
    })


@followup_bp.route("/api/telemetry/card_open", methods=["POST"])
def api_telemetry_card_open():
    data = request.get_json(silent=True) or {}
    cid = data.get("customer_id")
    if not cid:
        return jsonify({"status": "error", "message": "customer_id is required"}), 400
    uname = str(session.get("user_name") or data.get("user_name") or "").strip()
    lid = str(session.get("login_id") or data.get("login_id") or "").strip()
    urole = str(session.get("user_role") or data.get("user_role") or "").strip().lower()
    page_type = str(data.get("page_type") or "followup").strip()[:40]
    dev = detect_request_device_type(request, data.get("device_hint"))
    init_db()
    with db_session() as conn:
        cust = get_customer_by_ref(conn, cid)
        real_cid = cust["id"] if cust else cid
        oid = record_card_open_event(
            conn,
            real_cid,
            user_name=uname,
            login_id=lid,
            user_role=urole,
            page_type=page_type,
            device_type=dev,
        )
    return jsonify({"status": "success", "open_event_id": oid, "device_type": dev})


@followup_bp.route("/api/telemetry/call_click", methods=["POST"])
def api_telemetry_call_click():
    data = request.get_json(silent=True)
    if data is None and request.data:
        try:
            data = json.loads(request.data.decode("utf-8"))
        except Exception:
            data = {}
    data = data or {}
    uname = str(session.get("user_name") or data.get("user_name") or "").strip()
    lid = str(session.get("login_id") or data.get("login_id") or "").strip()
    urole = str(session.get("user_role") or data.get("user_role") or "").strip().lower()
    cid_raw = data.get("customer_id")
    reg_no = str(data.get("reg_no") or "").strip()
    phone = str(data.get("phone_number") or "").strip()
    page_type = str(data.get("page_type") or "").strip()[:40]
    source_btn = str(data.get("source_btn") or "tel").strip()[:60]
    dev = detect_request_device_type(request, data.get("device_hint"))
    init_db()
    with db_session() as conn:
        real_cid = None
        if cid_raw not in (None, "", 0, "0"):
            cust = get_customer_by_ref(conn, cid_raw)
            if cust:
                real_cid = cust["id"]
                if not reg_no:
                    reg_no = str(cust["reg_no"] or cust["frame_no"] or "").strip()
            else:
                try:
                    real_cid = int(cid_raw)
                except Exception:
                    real_cid = None
        click_id = record_call_button_click(
            conn,
            user_name=uname,
            login_id=lid,
            user_role=urole,
            customer_id=real_cid,
            reg_no=reg_no,
            phone_number=phone,
            device_type=dev,
            page_type=page_type,
            source_btn=source_btn,
        )
    return jsonify({"status": "success", "click_id": click_id, "device_type": dev})


@followup_bp.route("/api/telemetry/call_click_handoff", methods=["POST"])
def api_telemetry_call_click_handoff():
    data = request.get_json(silent=True)
    if data is None and request.data:
        try:
            data = json.loads(request.data.decode("utf-8"))
        except Exception:
            data = {}
    data = data or {}
    click_id = data.get("click_id")
    if not click_id:
        return jsonify({"status": "ok"})
    try:
        secs = max(0.0, float(data.get("handoff_secs") or 0.0))
    except Exception:
        secs = 0.0
    init_db()
    with db_session() as conn:
        conn.execute(
            "UPDATE call_button_clicks SET dialer_handoff = 1, handoff_secs = ? WHERE id = ?",
            (round(secs, 1), int(click_id)),
        )
    return jsonify({"status": "success"})


@followup_bp.route("/api/reports/cce_call_discipline", methods=["GET"])
def api_reports_cce_call_discipline():
    """
    CCE Call Discipline, Timing & Original vs Duplicate/Suspicious Report:
    - Tracks Mobile App Call clicks vs System (Desktop) Call clicks vs Manual Phone Dialing
    - Separates Original Calls vs Suspicious Rapid Entries (<10s / <15s Gap) vs Duplicate Same-Day Repeats
    - Includes Hourly breakdown (9 AM - 8 PM), Blocked Rapid Misuse Attempts, and Vehicle drill-down list.
    """
    from_date = normalize_date_iso(request.args.get("from_date", ""))
    to_date = normalize_date_iso(request.args.get("to_date", ""))
    staff_filter = str(request.args.get("staff_name") or "").strip()
    branch_filter = normalize_branch_label(request.args.get("branch", ""))

    today_iso = datetime.now().strftime("%Y-%m-%d")
    if not from_date:
        from_date = today_iso
    if not to_date:
        to_date = today_iso
    if to_date < from_date:
        from_date, to_date = to_date, from_date

    init_db()
    with db_session() as conn:
        cce_canon_map, cce_branch_map = _build_staff_canon_map(conn, "cces")

        first_clk = conn.execute("SELECT MIN(clicked_at) AS m FROM call_button_clicks").fetchone()
        first_opn = conn.execute("SELECT MIN(opened_at) AS m FROM card_open_events").fetchone()
        tracking_candidates = [str(r["m"]).strip() for r in (first_clk, first_opn) if r and r["m"]]
        tracking_since = min(tracking_candidates) if tracking_candidates else ""

        log_rows = conn.execute(
            """
            SELECT l.id, l.customer_id, l.cce_name, l.actor_name, l.actor_role,
                   l.action_type, l.from_stage, l.to_stage, l.followup_status,
                   l.contacted_status, l.event_timestamp, l.event_date,
                   l.remarks, l.details_json,
                   c.reg_no, c.frame_no, c.customer_name,
                   COALESCE(NULLIF(TRIM(c.mobile_1), ''), COALESCE(c.mobile_2, '')) AS mobile,
                   c.branch
            FROM followup_activity_logs l
            LEFT JOIN customers c ON c.id = l.customer_id
            WHERE l.event_date >= ? AND l.event_date <= ?
              AND l.action_type IN ('followup_round_1','followup_round_2','followup_round_3','callback_update','reschedule','appointment_not_contactable','appointment_dropped')
            ORDER BY l.event_timestamp ASC, l.id ASC
            """,
            (from_date, to_date),
        ).fetchall()

        click_rows = conn.execute(
            """
            SELECT id, user_name, login_id, user_role, customer_id, reg_no, phone_number,
                   device_type, page_type, source_btn, dialer_handoff, handoff_secs,
                   clicked_at, click_date
            FROM call_button_clicks
            WHERE click_date >= ? AND click_date <= ?
            ORDER BY clicked_at DESC, id DESC
            """,
            (from_date, to_date),
        ).fetchall()

        misuse_rows = conn.execute(
            """
            SELECT id, event_timestamp, event_date, actor_name, misuse_category, customer_id, reg_no, details
            FROM misuse_audit_logs
            WHERE event_date >= ? AND event_date <= ?
              AND was_blocked = 1
            ORDER BY id DESC
            """,
            (from_date, to_date),
        ).fetchall()

    def _new_bucket(name, branch=""):
        return {
            "cce_name": name,
            "branch": branch,
            "total_entries": 0,
            "app_dial_mobile": 0,
            "app_dial_desktop": 0,
            "manual_dial": 0,
            "legacy_entries": 0,
            "raw_mobile_clicks": 0,
            "raw_desktop_clicks": 0,
            "dialer_handoffs": 0,
            "original_count": 0,
            "suspicious_rapid_count": 0,
            "duplicate_repeat_count": 0,
            "blocked_rapid_count": 0,
            "non_contactable_count": 0,
            "_open_secs_list": [],
            "_call_secs_list": [],
            "_gap_secs_list": [],
        }

    cce_stats = {}
    hourly_map = {}

    def _get_cce(raw_nm, raw_br=""):
        cn = _canon_staff_name(raw_nm, cce_canon_map, fallback=str(raw_nm or "").strip() or "Unassigned")
        key = cn.lower()
        br = normalize_branch_label(raw_br) or cce_branch_map.get(key, "")
        if key not in cce_stats:
            cce_stats[key] = _new_bucket(cn, br)
        elif not cce_stats[key]["branch"] and br:
            cce_stats[key]["branch"] = br
        return cce_stats[key]

    for _, canonical_nm in cce_canon_map.items():
        if canonical_nm and canonical_nm.lower() not in cce_stats:
            cce_stats[canonical_nm.lower()] = _new_bucket(canonical_nm, cce_branch_map.get(canonical_nm.lower(), ""))

    if staff_filter:
        sf_low = _canon_staff_name(staff_filter, cce_canon_map, fallback=staff_filter).lower()
    else:
        sf_low = ""

    def _passes_filter(cn, br):
        if sf_low and cn.lower() != sf_low:
            return False
        if branch_filter and normalize_branch_label(br) != branch_filter:
            return False
        return True

    raw_click_logs = []
    for ck in click_rows:
        cn = _canon_staff_name(ck["user_name"], cce_canon_map, fallback=str(ck["user_name"] or "").strip() or "Unassigned")
        br = cce_branch_map.get(cn.lower(), "")
        if not _passes_filter(cn, br):
            continue
        ent = _get_cce(cn, br)
        dev = str(ck["device_type"] or "Desktop").strip()
        if dev.lower() == "mobile":
            ent["raw_mobile_clicks"] += 1
            if int(ck["dialer_handoff"] or 0) == 1:
                ent["dialer_handoffs"] += 1
        else:
            ent["raw_desktop_clicks"] += 1
        if len(raw_click_logs) < 300:
            raw_click_logs.append({
                "clicked_at": ck["clicked_at"],
                "cce_name": cn,
                "device_type": dev,
                "dialer_handoff": bool(ck["dialer_handoff"]),
                "handoff_secs": ck["handoff_secs"] or 0,
                "reg_no": ck["reg_no"] or "",
                "phone_number": ck["phone_number"] or "",
                "page_type": ck["page_type"] or "",
                "customer_id": ck["customer_id"],
            })

    last_ts_by_cce = {}
    seen_cust_day = {}
    detail_rows = []

    for r in log_rows:
        raw_actor = str(r["actor_name"] or r["cce_name"] or "").strip()
        cn = _canon_staff_name(raw_actor, cce_canon_map, fallback=raw_actor or "Unassigned")
        br = normalize_branch_label(r["branch"]) or cce_branch_map.get(cn.lower(), "")
        if not _passes_filter(cn, br):
            continue

        ev_ts = str(r["event_timestamp"] or "").strip()
        ev_dt = parse_dt_flexible(ev_ts)
        ev_date = str(r["event_date"] or "").strip()
        cid = r["customer_id"]

        details = {}
        if r["details_json"]:
            try:
                parsed = json.loads(r["details_json"])
                if isinstance(parsed, dict):
                    details = parsed
            except Exception:
                details = {}

        has_telemetry = bool(details.get("call_mode")) or (bool(tracking_since) and ev_ts >= tracking_since)
        call_mode = str(details.get("call_mode") or ("manual_dial" if has_telemetry else "legacy"))
        open_secs = details.get("open_to_save_secs")
        call_secs = details.get("call_to_save_secs")
        gap_secs = details.get("inter_card_gap_secs")

        prev_info = last_ts_by_cce.get(cn.lower())
        if gap_secs is None and ev_dt and prev_info and prev_info[0] == ev_date and prev_info[2] != cid:
            gap_secs = max(0.0, round((ev_dt - prev_info[1]).total_seconds(), 1))
        if ev_dt:
            last_ts_by_cce[cn.lower()] = (ev_date, ev_dt, cid)

        cd_key = (cn.lower(), ev_date, cid)
        prev_same_day = seen_cust_day.get(cd_key, 0)
        seen_cust_day[cd_key] = prev_same_day + 1

        f_stat = str(r["followup_status"] or "").strip()
        c_stat = str(r["contacted_status"] or "").strip()
        stat_text = f_stat if not c_stat else f"{f_stat} ({c_stat})"
        st_low = stat_text.lower()
        is_nc = any(tok in st_low for tok in ("switch off", "not reachable", "not contactable", "rnr", "ringing", "cut the call", "incoming call cut"))

        val_status = str(details.get("validity_status") or "").strip()
        val_reason = str(details.get("validity_reason") or "").strip()
        if not val_status:
            if prev_same_day >= 1:
                val_status = "Duplicate / Repeat"
                val_reason = f"Same-day repeat entry (#{prev_same_day + 1})"
            elif gap_secs is not None and gap_secs < 12.0:
                val_status = "Suspicious / Rapid"
                val_reason = f"Gap {int(gap_secs)}s between cards"
            elif not has_telemetry:
                val_status = "Legacy (Before Timer)"
                val_reason = "Recorded before timer tracking enabled"
            else:
                val_status = "Original (Manual Dial)"
                val_reason = f"Manual Dial (Gap {int(gap_secs) if gap_secs is not None else '-'}s)"

        is_dup = "duplicate" in val_status.lower()
        is_susp = "suspicious" in val_status.lower() or "rapid" in val_status.lower()
        is_orig = val_status.lower().startswith("original")

        ent = _get_cce(cn, br)
        ent["total_entries"] += 1
        if call_mode == "mobile_app_call":
            ent["app_dial_mobile"] += 1
        elif call_mode == "desktop_app_call":
            ent["app_dial_desktop"] += 1
        elif call_mode == "manual_dial":
            ent["manual_dial"] += 1
        else:
            ent["legacy_entries"] += 1

        if is_nc:
            ent["non_contactable_count"] += 1
        if is_dup:
            ent["duplicate_repeat_count"] += 1
        elif is_susp:
            ent["suspicious_rapid_count"] += 1
        elif is_orig:
            ent["original_count"] += 1

        if open_secs is not None:
            ent["_open_secs_list"].append(float(open_secs))
        if call_secs is not None:
            ent["_call_secs_list"].append(float(call_secs))
        if gap_secs is not None:
            ent["_gap_secs_list"].append(float(gap_secs))

        hr = ev_dt.hour if ev_dt else 0
        slot_meta = _hour_slot_meta(hr)
        h_key = (slot_meta["key"], cn.lower())
        if h_key not in hourly_map:
            hourly_map[h_key] = {
                "slot_key": slot_meta["key"],
                "slot_label": slot_meta.get("label") or slot_meta["short_label"],
                "cce_name": cn,
                "total_entries": 0,
                "app_dial_mobile": 0,
                "app_dial_desktop": 0,
                "manual_dial": 0,
                "original_count": 0,
                "suspicious_rapid_count": 0,
                "duplicate_repeat_count": 0,
                "_secs": [],
            }
        hm = hourly_map[h_key]
        hm["total_entries"] += 1
        if call_mode == "mobile_app_call":
            hm["app_dial_mobile"] += 1
        elif call_mode == "desktop_app_call":
            hm["app_dial_desktop"] += 1
        elif call_mode == "manual_dial":
            hm["manual_dial"] += 1
        if is_dup:
            hm["duplicate_repeat_count"] += 1
        elif is_susp:
            hm["suspicious_rapid_count"] += 1
        elif is_orig:
            hm["original_count"] += 1
        if call_secs is not None:
            hm["_secs"].append(float(call_secs))
        elif open_secs is not None:
            hm["_secs"].append(float(open_secs))

        detail_rows.append({
            "event_timestamp": ev_ts,
            "event_date": ev_date,
            "cce_name": cn,
            "customer_id": cid,
            "reg_no": str(r["reg_no"] or r["frame_no"] or "-").strip(),
            "customer_name": str(r["customer_name"] or "").strip(),
            "mobile": str(r["mobile"] or "").strip(),
            "action_type": str(r["action_type"] or "").strip(),
            "status_text": stat_text or str(r["to_stage"] or ""),
            "call_mode": call_mode,
            "dialer_handoff": bool(details.get("dialer_handoff")),
            "open_to_save_secs": open_secs,
            "call_to_save_secs": call_secs,
            "inter_card_gap_secs": gap_secs,
            "validity_status": val_status,
            "validity_reason": val_reason,
            "is_non_contactable": is_nc,
        })

    for mr in misuse_rows:
        cn = _canon_staff_name(mr["actor_name"], cce_canon_map, fallback=str(mr["actor_name"] or "").strip() or "Unassigned")
        br = cce_branch_map.get(cn.lower(), "")
        if not _passes_filter(cn, br):
            continue
        ent = _get_cce(cn, br)
        cat_low = str(mr["misuse_category"] or "").lower()
        if any(k in cat_low for k in ("rapid", "same-day", "before-due", "duplicate", "non-contactable")):
            ent["blocked_rapid_count"] += 1

    def _avg(lst):
        return round(sum(lst) / len(lst), 1) if lst else None

    cce_rows_out = []
    global_tot = {
        "total_entries": 0,
        "app_dial_mobile": 0,
        "app_dial_desktop": 0,
        "manual_dial": 0,
        "legacy_entries": 0,
        "raw_mobile_clicks": 0,
        "raw_desktop_clicks": 0,
        "dialer_handoffs": 0,
        "original_count": 0,
        "suspicious_rapid_count": 0,
        "duplicate_repeat_count": 0,
        "blocked_rapid_count": 0,
        "non_contactable_count": 0,
    }
    for _, r in sorted(cce_stats.items(), key=lambda kv: (-kv[1]["total_entries"], kv[1]["cce_name"].lower())):
        if not _passes_filter(r["cce_name"], r["branch"]):
            continue
        tot = r["total_entries"]
        if tot == 0 and r["raw_mobile_clicks"] == 0 and r["raw_desktop_clicks"] == 0 and r["blocked_rapid_count"] == 0 and staff_filter:
            continue
        row_out = {k2: v2 for k2, v2 in r.items() if not k2.startswith("_")}
        row_out["avg_open_secs"] = _avg(r["_open_secs_list"])
        row_out["avg_call_secs"] = _avg(r["_call_secs_list"])
        row_out["avg_gap_secs"] = _avg(r["_gap_secs_list"])
        row_out["original_pct"] = round((r["original_count"] * 100.0) / tot, 1) if tot else 0.0
        row_out["non_contactable_pct"] = round((r["non_contactable_count"] * 100.0) / tot, 1) if tot else 0.0
        row_out["mobile_app_pct"] = round((r["app_dial_mobile"] * 100.0) / tot, 1) if tot else 0.0
        cce_rows_out.append(row_out)
        for gk in global_tot:
            global_tot[gk] += row_out.get(gk, 0)

    hourly_out = []
    for _, h in sorted(hourly_map.items(), key=lambda kv: (kv[0][0], kv[1]["cce_name"].lower())):
        ho = {k2: v2 for k2, v2 in h.items() if not k2.startswith("_")}
        ho["avg_secs"] = _avg(h["_secs"])
        hourly_out.append(ho)

    detail_rows.sort(key=lambda x: x["event_timestamp"], reverse=True)
    return jsonify({
        "status": "success",
        "from_date": from_date,
        "to_date": to_date,
        "tracking_since": tracking_since,
        "global_totals": global_tot,
        "cce_rows": cce_rows_out,
        "hourly_rows": hourly_out,
        "details": detail_rows[:400],
        "click_logs": raw_click_logs,
    })


@followup_bp.route("/api/locations/search", methods=["GET"])
def api_locations_search():
    """Search local saved villages/locations (Theni / Tenkasi / Staff Villages + place_cache)."""
    q = re.sub(r"\s+", " ", str(request.args.get("q") or "").strip())
    if not q or len(q) < 2:
        return jsonify({"status": "success", "results": []})
    init_db()
    ql = q.lower()
    like_sub = f"%{ql}%"
    like_pfx = f"{ql}%"
    results = []
    seen = set()
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT name, district, state, lat, lng, full_address, source
            FROM saved_locations
            WHERE LOWER(name) LIKE ? OR LOWER(district) LIKE ? OR LOWER(full_address) LIKE ?
            ORDER BY CASE WHEN LOWER(name) LIKE ? THEN 0 ELSE 1 END, LENGTH(name) ASC, name ASC
            LIMIT 12
            """,
            (like_sub, like_sub, like_sub, like_pfx),
        ).fetchall()
        for r in rows:
            key = (round(float(r["lat"]), 4), round(float(r["lng"]), 4))
            seen.add(key)
            label = r["full_address"] or f"{r['name']}, {r['district']}, {r['state']}"
            results.append({
                "name": r["name"],
                "district": r["district"],
                "state": r["state"],
                "lat": float(r["lat"]),
                "lng": float(r["lng"]),
                "label": label,
                "source": "local",
            })
        if len(results) < 10:
            pc_rows = conn.execute(
                """
                SELECT coord_key, place_name
                FROM place_cache
                WHERE LOWER(place_name) LIKE ?
                ORDER BY updated_at DESC
                LIMIT 8
                """,
                (like_sub,),
            ).fetchall()
            for pr in pc_rows:
                parts = str(pr["coord_key"] or "").split(",")
                if len(parts) != 2:
                    continue
                try:
                    lat_v, lng_v = float(parts[0]), float(parts[1])
                except ValueError:
                    continue
                key = (round(lat_v, 4), round(lng_v, 4))
                if key in seen:
                    continue
                seen.add(key)
                results.append({
                    "name": pr["place_name"],
                    "district": "Local Cache",
                    "state": "Tamil Nadu",
                    "lat": lat_v,
                    "lng": lng_v,
                    "label": pr["place_name"],
                    "source": "local",
                })
    return jsonify({"status": "success", "results": results[:10]})


@followup_bp.route("/api/locations/save", methods=["POST"])
def api_locations_save():
    """Save a custom Pin-on-Map or manual lat/lng village/location into saved_locations."""
    data = request.get_json(silent=True) or {}
    name = re.sub(r"\s+", " ", str(data.get("name") or "").strip())
    district = re.sub(r"\s+", " ", str(data.get("district") or "Theni").strip()) or "Theni"
    full_addr = re.sub(r"\s+", " ", str(data.get("full_address") or "").strip())
    try:
        lat = float(data.get("lat"))
        lng = float(data.get("lng"))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Valid lat and lng are required."}), 400
    if not name:
        return jsonify({"status": "error", "message": "Village / Place name is required."}), 400
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return jsonify({"status": "error", "message": "Coordinates out of range."}), 400
    if not full_addr:
        full_addr = f"{name}, {district}, Tamil Nadu"

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO saved_locations (name, district, state, lat, lng, full_address, source, created_at)
            VALUES (?, ?, 'Tamil Nadu', ?, ?, ?, 'staff_pin', ?)
            ON CONFLICT(name, district) DO UPDATE SET
                lat = excluded.lat,
                lng = excluded.lng,
                full_address = excluded.full_address,
                source = 'staff_pin',
                created_at = excluded.created_at
            """,
            (name, district, round(lat, 6), round(lng, 6), full_addr, now_str),
        )
        coord_key = f"{lat:.4f},{lng:.4f}"
        conn.execute(
            """
            INSERT INTO place_cache (coord_key, place_name, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(coord_key) DO UPDATE SET place_name = excluded.place_name, updated_at = excluded.updated_at
            """,
            (coord_key, name, now_str),
        )
    return jsonify({
        "status": "success",
        "location": {
            "name": name,
            "district": district,
            "state": "Tamil Nadu",
            "lat": round(lat, 6),
            "lng": round(lng, 6),
            "label": full_addr,
            "source": "local",
        },
    })


@followup_bp.route("/api/advisor/set_pd_category", methods=["POST"])
def api_advisor_set_pd_category():
    """Update an Advisor's Pickup & Drop vehicle category (EV Only / ICE Only / Both)."""
    data = request.get_json(silent=True) or {}
    adv_name = str(data.get("advisor_name") or "").strip()
    pd_cat = str(data.get("pd_category") or "Both").strip()
    if pd_cat not in ("EV Only", "ICE Only", "Both"):
        pd_cat = "Both"
    if not adv_name:
        return jsonify({"status": "error", "message": "advisor_name is required"}), 400
    init_db()
    with db_session() as conn:
        conn.execute(
            "UPDATE advisors SET pd_category = ? WHERE LOWER(TRIM(name)) = LOWER(TRIM(?))",
            (pd_cat, adv_name),
        )
    return jsonify({"status": "success", "advisor_name": adv_name, "pd_category": pd_cat})


@followup_bp.route("/api/cce/unallocated_pickup_alert", methods=["GET"])
def api_cce_unallocated_pickup_alert():
    """
    Check Today's presentee/allotment status and 6:00 PM Tomorrow check.
    If the logged-in CCE has taken/logged a Pickup & Drop that has NOT been allocated yet,
    return an immediate override alert specifically for that CCE.
    """
    sess_role = str(session.get("user_role") or "").strip().lower()
    cce_name = str(session.get("user_name") or request.args.get("cce_name") or "").strip()
    if sess_role and sess_role != "cce":
        return jsonify({"status": "success", "show_alert": False})
    if not cce_name:
        return jsonify({"status": "success", "show_alert": False})

    now_dt = datetime.now()
    today_iso = now_dt.strftime("%Y-%m-%d")
    tom_iso = skip_sunday_date(now_dt.date() + timedelta(days=1)).strftime("%Y-%m-%d")
    is_after_6pm = now_dt.hour >= 18

    init_db()
    with db_session() as conn:
        today_mp_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM allocation_selections WHERE scope_key LIKE ? AND TRIM(COALESCE(selected_names, '')) != ''",
            (f"pd_manpower:%:{today_iso}",),
        ).fetchone()["c"]
        tom_mp_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM allocation_selections WHERE scope_key LIKE ? AND TRIM(COALESCE(selected_names, '')) != ''",
            (f"pd_manpower:%:{tom_iso}",),
        ).fetchone()["c"]

        sv_alert_reg, sv_alert_frame = _build_sv_pd_jc_maps(conn)
        rows = conn.execute(
            """
            SELECT pd.id, pd.reg_no, pd.frame_no, pd.customer_name, pd.model, pd.branch,
                   pd.pickup_req_time, pd.created_at, pd.pickup_status, pd.allocated_technician, pd.source,
                   COALESCE(c.cce_name, '') AS cust_cce,
                   COALESCE(c.current_status, '') AS cust_status
            FROM pickup_drop pd
            LEFT JOIN customers c ON c.id = pd.customer_id
            WHERE LOWER(COALESCE(pd.pickup_status, 'pending')) IN ('', 'pending', 'scheduled', 'revised scheduled')
              AND LOWER(COALESCE(pd.booking_confirmation_status, '')) != 'cancelled'
              AND LOWER(TRIM(COALESCE(NULLIF(TRIM(c.temp_assigned_cce), ''), c.cce_name, ''))) = LOWER(TRIM(?))
            ORDER BY pd.id DESC
            """,
            (cce_name,),
        ).fetchall()

        unalloc_items = []
        for r in rows:
            if "service done" in str(r["cust_status"] or "").lower():
                continue
            if _match_sv_for_pd(sv_alert_reg, sv_alert_frame, r["reg_no"], r["frame_no"], r["pickup_req_time"] or r["created_at"]):
                continue
            p_date, p_slot = extract_date_and_slot_12h(r["pickup_req_time"])
            has_tech = bool(str(r["allocated_technician"] or "").strip())
            if p_date == today_iso and (not has_tech or today_mp_cnt == 0):
                unalloc_items.append({
                    "when": f"Today ({today_iso} {p_slot})".strip(),
                    "reg_no": r["reg_no"] or r["frame_no"] or "-",
                    "customer_name": r["customer_name"] or "-",
                    "branch": r["branch"] or "-",
                })
            elif is_after_6pm and p_date == tom_iso and (not has_tech or tom_mp_cnt == 0):
                unalloc_items.append({
                    "when": f"Tomorrow ({tom_iso} {p_slot}) [6 PM Check]".strip(),
                    "reg_no": r["reg_no"] or r["frame_no"] or "-",
                    "customer_name": r["customer_name"] or "-",
                    "branch": r["branch"] or "-",
                })

        if not unalloc_items:
            return jsonify({"status": "success", "show_alert": False})

        admin_rows = conn.execute(
            "SELECT name, COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS mob FROM admins ORDER BY id ASC"
        ).fetchall()
        msg_txt = "Pickup/Drop allotment has not been allocated yet. Immediately inform the Admin and get it allocated."
        admin_contacts = [
            {
                "name": a["name"],
                "mobile": clean_mobile_str(a["mob"]),
                "wa_url": f"https://wa.me/91{clean_mobile_str(a['mob'])[-10:]}?text={quote(msg_txt + ' — ' + cce_name)}",
            }
            for a in admin_rows
            if clean_mobile_str(a["mob"])
        ]

        return jsonify({
            "status": "success",
            "show_alert": True,
            "message": msg_txt,
            "count": len(unalloc_items),
            "items": unalloc_items[:10],
            "admin_contacts": admin_contacts,
        })


@followup_bp.route("/api/pickup_drop/day_cards", methods=["GET"])
def api_pd_day_cards():
    """Return P&D cards for a given date (Today/Tomorrow) sorted by time slot with separate Pickup & Drop allocation/dispatch fields."""
    target_date = normalize_date_iso(str(request.args.get("date") or "").strip()) or today_ist_date().strftime("%Y-%m-%d")
    branch_f = normalize_branch_label(str(request.args.get("branch") or "").strip())
    sess_role_dc = str(session.get("user_role") or request.args.get("role") or "").strip().lower()
    sess_name_dc = str(session.get("user_name") or request.args.get("cce_name") or "").strip().lower()
    init_db()
    with db_session() as conn:
        if sess_role_dc == "cce" and sess_name_dc:
            rows = conn.execute(
                """
                SELECT pd.id, pd.customer_id, pd.reg_no, pd.frame_no, pd.customer_name, pd.model, pd.branch,
                       pd.mobile_1, pd.mobile_2, pd.mobile_3, pd.mobile_4, pd.confirmed_pickup_phone,
                       pd.address, pd.landmark, pd.total_pd_charge, pd.duty_link_token,
                       pd.type_of_request, pd.pickup_req_time, pd.drop_req_time,
                       pd.pickup_commitment_time, pd.drop_commitment_time,
                       pd.pickup_status, pd.drop_status, pd.pickup_otp_status, pd.drop_otp_status,
                       pd.drop_closed_without_otp,
                       pd.allocated_technician, pd.allocated_drop_person, pd.allocated_advisor,
                       pd.pickup_location, pd.dropping_location, pd.pickup_place_name, pd.drop_place_name,
                       pd.pickup_km, pd.drop_km, pd.pd_mode,
                       pd.duty_card_shared_at, pd.duty_card_shared_by,
                       pd.drop_duty_card_shared_at, pd.drop_duty_card_shared_by,
                       pd.source, pd.revised_created_through
                FROM pickup_drop pd
                LEFT JOIN customers c ON c.id = pd.customer_id
                WHERE (SUBSTR(COALESCE(pd.pickup_req_time, ''), 1, 10) = ?
                   OR SUBSTR(COALESCE(pd.drop_req_time, ''), 1, 10) = ?)
                  AND (LOWER(TRIM(COALESCE(c.cce_name, ''))) = ?
                   OR LOWER(TRIM(COALESCE(c.temp_assigned_cce, ''))) = ?
                   OR LOWER(COALESCE(pd.source, '')) LIKE ?)
                ORDER BY pd.id ASC
                """,
                (target_date, target_date, sess_name_dc, sess_name_dc, f"%({sess_name_dc})%"),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, customer_id, reg_no, frame_no, customer_name, model, branch,
                       mobile_1, mobile_2, mobile_3, mobile_4, confirmed_pickup_phone,
                       address, landmark, total_pd_charge, duty_link_token,
                       type_of_request, pickup_req_time, drop_req_time,
                       pickup_commitment_time, drop_commitment_time,
                       pickup_status, drop_status, pickup_otp_status, drop_otp_status,
                       drop_closed_without_otp,
                       allocated_technician, allocated_drop_person, allocated_advisor,
                       pickup_location, dropping_location, pickup_place_name, drop_place_name,
                       pickup_km, drop_km, pd_mode,
                       duty_card_shared_at, duty_card_shared_by,
                       drop_duty_card_shared_at, drop_duty_card_shared_by,
                       source, revised_created_through
                FROM pickup_drop
                WHERE SUBSTR(COALESCE(pickup_req_time, ''), 1, 10) = ?
                   OR SUBSTR(COALESCE(drop_req_time, ''), 1, 10) = ?
                ORDER BY id ASC
                """,
                (target_date, target_date),
            ).fetchall()
        min_staff_req, max_conc = _compute_pd_min_staff_required(conn, target_date, branch_f)
        cards = []
        for r in rows:
            br = normalize_branch_label(r["branch"] or "")
            if branch_f and br and br.lower() != branch_f.lower():
                continue
            rk = r.keys()
            p_st_l = str(r["pickup_status"] or "").strip().lower()
            p_otp_l = str(r["pickup_otp_status"] or "").strip().lower()
            d_st_l = str(r["drop_status"] or "").strip().lower()
            d_otp_l = str(r["drop_otp_status"] or "").strip().lower()
            is_p_only = "pickup only" in str(r["type_of_request"] or "").lower()
            d_closed_no_otp = bool(int(r["drop_closed_without_otp"] or 0)) if "drop_closed_without_otp" in rk else False
            is_locked = any(tok in p_st_l for tok in ("done", "picked", "complet", "deliver", "cancel")) or p_otp_l == "verified"
            is_drop_locked = is_p_only or d_closed_no_otp or any(tok in d_st_l for tok in ("done", "deliver", "complet", "cancel", "closed")) or d_otp_l == "verified"
            tech_parts = [x.strip() for x in str(r["allocated_technician"] or "").replace("(Bus)", "").split(",") if x.strip()]
            drop_parts = [x.strip() for x in str(r["allocated_drop_person"] or "").replace("(Bus)", "").split(",") if x.strip()]
            raw_src = str(r["revised_created_through"] or r["source"] or "").strip()
            src_low = raw_src.lower()
            if "online" in src_low or "customer" in src_low or "web" in src_low:
                bk_src = "Online Booking (Customer)"
            elif raw_src:
                bk_src = f"CCE Booking ({raw_src})"
            else:
                bk_src = "CCE Booking"
            raw_p_place = str(r["pickup_place_name"] or "").strip()
            if not raw_p_place or raw_p_place == "-" or re.fullmatch(r"[\d.\s,-]+", raw_p_place):
                raw_p_place = get_place_display_for_location(r["pickup_location"], allow_external=False)
                if not raw_p_place or re.fullmatch(r"[\d.\s,-]+", raw_p_place):
                    raw_p_place = "Map Location" if str(r["pickup_location"] or "").strip() else "-"
            raw_d_place = str(r["drop_place_name"] or "").strip() if "drop_place_name" in rk else ""
            if not is_p_only and (not raw_d_place or raw_d_place == "-" or re.fullmatch(r"[\d.\s,-]+", raw_d_place)):
                raw_d_place = get_place_display_for_location(r["dropping_location"] if "dropping_location" in rk else "", allow_external=False)
                if not raw_d_place or re.fullmatch(r"[\d.\s,-]+", raw_d_place):
                    raw_d_place = raw_p_place
            p_dt_iso, _ = extract_date_and_slot_12h(r["pickup_req_time"])
            d_dt_iso, _ = extract_date_and_slot_12h(r["drop_req_time"])
            p_shared_at = str(r["duty_card_shared_at"] or "").strip() if "duty_card_shared_at" in rk else ""
            p_shared_by = str(r["duty_card_shared_by"] or "").strip() if "duty_card_shared_by" in rk else ""
            d_shared_at = str(r["drop_duty_card_shared_at"] or "").strip() if "drop_duty_card_shared_at" in rk else ""
            d_shared_by = str(r["drop_duty_card_shared_by"] or "").strip() if "drop_duty_card_shared_by" in rk else ""
            p_state = "completed" if is_locked else ("dispatched" if p_shared_at else ("allocated" if tech_parts else "waiting"))
            d_state = "completed" if is_drop_locked else ("dispatched" if d_shared_at else ("allocated" if drop_parts else "waiting"))
            tc_bundle = extract_tech_contacts(conn, r["allocated_technician"] or "", r["allocated_drop_person"] or "")
            cid_val = r["customer_id"]
            d_sig = build_pd_duty_sig(dict(r), cid_val, cust_branch=br) if cid_val else ""
            mobs_list = [clean_mobile_str(r[mk]) for mk in ("confirmed_pickup_phone", "mobile_1", "mobile_2", "mobile_3", "mobile_4") if mk in rk and clean_mobile_str(r[mk])]
            dedup_mobs = list(dict.fromkeys(mobs_list))
            cards.append({
                "pd_id": r["id"],
                "customer_id": cid_val,
                "reg_no": r["reg_no"] or r["frame_no"] or "-",
                "customer_name": r["customer_name"] or "-",
                "mobile": dedup_mobs[0] if dedup_mobs else "",
                "mobiles": dedup_mobs,
                "address": str(r["address"] or "").strip() if "address" in rk else "",
                "landmark": str(r["landmark"] or "").strip() if "landmark" in rk else "",
                "total_pd_charge": round_charge_clean(r["total_pd_charge"] or 0) if "total_pd_charge" in rk else 0,
                "model": r["model"] or "-",
                "branch": br or "-",
                "type_of_request": str(r["type_of_request"] or "Pickup & Drop").strip(),
                "is_pickup_only": is_p_only,
                "pickup_req_time": r["pickup_req_time"] or "-",
                "drop_req_time": "" if is_p_only else (r["drop_req_time"] or "-"),
                "pickup_date": p_dt_iso or normalize_date_iso(r["pickup_req_time"]),
                "drop_date": "" if is_p_only else (d_dt_iso or normalize_date_iso(r["drop_req_time"])),
                "pickup_mins": _parse_hhmm_minutes(r["pickup_req_time"]),
                "drop_mins": None if is_p_only else _parse_hhmm_minutes(r["drop_req_time"]),
                "pickup_commitment": str(r["pickup_commitment_time"] or "").strip() if "pickup_commitment_time" in rk else "",
                "drop_commitment": "" if is_p_only else (str(r["drop_commitment_time"] or "").strip() if "drop_commitment_time" in rk else ""),
                "pickup_location": str(r["pickup_location"] or "").strip(),
                "dropping_location": "" if is_p_only else (str(r["dropping_location"] or "").strip() if "dropping_location" in rk else ""),
                "pickup_place_name": raw_p_place,
                "drop_place_name": "" if is_p_only else raw_d_place,
                "pickup_km": round_km_half_up(r["pickup_km"] or 0),
                "drop_km": 0 if is_p_only else round_km_half_up(r["drop_km"] or 0 if "drop_km" in rk else 0),
                "pickup_status": r["pickup_status"] or "Pending",
                "drop_status": "N/A" if is_p_only else (r["drop_status"] or "Pending"),
                "pickup_dispatch_state": p_state,
                "drop_dispatch_state": d_state,
                "duty_card_shared_at": p_shared_at,
                "duty_card_shared_by": p_shared_by,
                "drop_duty_card_shared_at": d_shared_at,
                "drop_duty_card_shared_by": d_shared_by,
                "pickup_duty_url": f"/tech_duty/{cid_val}?stage=pickup&s={d_sig}" if cid_val else "",
                "drop_duty_url": f"/tech_duty/{cid_val}?stage=drop&s={d_sig}" if (cid_val and not is_p_only) else "",
                "pd_mode": r["pd_mode"] or "pair",
                "slot1": tech_parts[0] if len(tech_parts) >= 1 else "",
                "slot2": tech_parts[1] if len(tech_parts) >= 2 else "",
                "drop_slot1": drop_parts[0] if len(drop_parts) >= 1 else "",
                "drop_slot2": drop_parts[1] if len(drop_parts) >= 2 else "",
                "allocated_technician": r["allocated_technician"] or "",
                "allocated_drop_person": "" if is_p_only else (r["allocated_drop_person"] or ""),
                "tech_contacts": tc_bundle["pickup"],
                "drop_tech_contacts": tc_bundle["drop"],
                "allocated_advisor": r["allocated_advisor"] or "-",
                "booking_source": bk_src,
                "raw_source": raw_src,
                "is_locked": is_locked,
                "is_drop_locked": is_drop_locked,
                "has_pickup_today": (p_dt_iso or normalize_date_iso(r["pickup_req_time"])) == target_date,
                "has_drop_today": (not is_p_only) and ((d_dt_iso or normalize_date_iso(r["drop_req_time"])) == target_date),
            })
        cards.sort(key=lambda c: (
            c["pickup_mins"] if (c["has_pickup_today"] and c["pickup_mins"] is not None) else 9999,
            c["drop_mins"] if (c["has_drop_today"] and c["drop_mins"] is not None) else 9999,
            c["pd_id"],
        ))
    return jsonify({
        "status": "success",
        "date": target_date,
        "cards": cards,
        "min_staff_required": min_staff_req,
        "max_concurrent_trips": max_conc,
    })


@followup_bp.route("/api/pickup_drop/admin_update_dual_staff", methods=["POST"])
def api_pd_admin_update_dual_staff():
    """
    Manual-Only Card-Level Dual Staff Edit (Admin / Super Admin / Uploader):
    - Supports stage='pickup' (default) or stage='drop'.
    - NO auto-swap / rebalancing (never silently alters other cards!).
    - Strict 60-minute cooldown per staff member across ALL open Pickup & Drop trips on same date & branch.
    - Blocks duplicate staff in both slots & strict branch isolation.
    - Logs changes into sync_logs audit log.
    """
    data = request.get_json(silent=True) or {}
    role = str(session.get("user_role") or data.get("role") or "").strip().lower().replace(" ", "_")
    if str(session.get("access_mode") or "").strip().lower() == "view_only":
        return jsonify({"status": "error", "message": "View-only access cannot update card staff!"}), 403
    if role not in ("super_admin", "superadmin", "admin", "uploader"):
        return jsonify({"status": "error", "message": "Only Admin, Super Admin, or Uploader can edit card staff!"}), 403

    pd_id = data.get("pd_id")
    stage = str(data.get("stage") or "pickup").strip().lower()
    if stage not in ("pickup", "drop"):
        stage = "pickup"
    staff_1 = str(data.get("staff_1") or "").strip()
    staff_2 = str(data.get("staff_2") or "").strip()
    actor = str(session.get("user_name") or data.get("actor_name") or "Admin").strip()
    if not pd_id or not staff_1:
        return jsonify({"status": "error", "message": "pd_id and Staff 1 are required!"}), 400
    if staff_2 and staff_1.lower() == staff_2.lower():
        return jsonify({"status": "error", "message": "Same person cannot be selected in both slots of the same card!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as conn:
        target_row = conn.execute("SELECT * FROM pickup_drop WHERE id = ?", (int(pd_id),)).fetchone()
        if not target_row:
            return jsonify({"status": "error", "message": "Pickup & Drop card not found!"}), 404

        if stage == "drop":
            if "pickup only" in str(target_row["type_of_request"] or "").lower():
                return jsonify({"status": "error", "message": "Pickup Only request-க்கு Dropping Allocation இல்லை!"}), 400
            d_st_l = str(target_row["drop_status"] or "").strip().lower()
            d_otp_l = str(target_row["drop_otp_status"] or "").strip().lower()
            if any(tok in d_st_l for tok in ("done", "deliver", "complet", "cancel", "closed")) or d_otp_l == "verified":
                return jsonify({"status": "error", "message": "Cannot edit a Completed / Delivered / Cancelled Drop card!"}), 400
            target_time_raw = str(target_row["drop_req_time"] or "").strip()
            old_raw = str(target_row["allocated_drop_person"] or "")
        else:
            p_st_l = str(target_row["pickup_status"] or "").strip().lower()
            p_otp_l = str(target_row["pickup_otp_status"] or "").strip().lower()
            if any(tok in p_st_l for tok in ("done", "picked", "complet", "deliver", "cancel")) or p_otp_l == "verified":
                return jsonify({"status": "error", "message": "Cannot edit a Completed / Picked / Delivered / Cancelled Pickup card!"}), 400
            target_time_raw = str(target_row["pickup_req_time"] or "").strip()
            old_raw = str(target_row["allocated_technician"] or "")

        target_date = normalize_date_iso(target_time_raw) or datetime.now().strftime("%Y-%m-%d")
        target_mins = _parse_hhmm_minutes(target_time_raw)
        br_norm = normalize_branch_label(target_row["branch"] or "")
        old_parts = [x.strip() for x in old_raw.replace("(Bus)", "").split(",") if x.strip()]
        new_parts = [staff_1] + ([staff_2] if staff_2 else [])

        tech_rows_all = conn.execute("SELECT name, branch, status FROM technicians WHERE LOWER(COALESCE(status,'Active'))='active' ORDER BY id ASC").fetchall()
        tech_br_map = {str(t["name"] or "").strip().lower(): normalize_branch_label(t["branch"] or "") for t in tech_rows_all}
        if br_norm:
            for sp in new_parts:
                sbr = tech_br_map.get(sp.lower(), "")
                if sbr and sbr.lower() != br_norm.lower():
                    return jsonify({
                        "status": "error",
                        "message": f"Strict Branch Rule: '{sp}' belongs to {sbr} and cannot be assigned to {br_norm}!",
                    }), 400

        # Strict 60-minute cooldown across ALL open Pickup & Drop trips on same date & branch (NO auto-swap!)
        if target_mins is not None:
            new_low = {n.lower(): n for n in new_parts}
            other_rows = conn.execute(
                """
                SELECT id, reg_no, branch, type_of_request,
                       pickup_req_time, drop_req_time,
                       pickup_status, drop_status, pickup_otp_status, drop_otp_status,
                       allocated_technician, allocated_drop_person
                FROM pickup_drop
                WHERE SUBSTR(COALESCE(pickup_req_time, ''), 1, 10) = ?
                   OR SUBSTR(COALESCE(drop_req_time, ''), 1, 10) = ?
                """,
                (target_date, target_date),
            ).fetchall()
            for otr in other_rows:
                otr_br = normalize_branch_label(otr["branch"] or "")
                if br_norm and otr_br and otr_br.lower() != br_norm.lower():
                    continue
                is_same_card = (int(otr["id"]) == int(pd_id))
                if not (is_same_card and stage == "pickup"):
                    op_st = str(otr["pickup_status"] or "").strip().lower()
                    op_otp = str(otr["pickup_otp_status"] or "").strip().lower()
                    op_d, _ = extract_date_and_slot_12h(otr["pickup_req_time"])
                    op_m = _parse_hhmm_minutes(otr["pickup_req_time"])
                    if op_d == target_date and op_m is not None and not any(t in op_st for t in ("done", "picked", "complet", "deliver", "cancel")) and op_otp != "verified":
                        if abs(op_m - target_mins) < 60:
                            op_parts = [x.strip().lower() for x in str(otr["allocated_technician"] or "").replace("(Bus)", "").split(",") if x.strip()]
                            for nm_l in op_parts:
                                if nm_l in new_low:
                                    return jsonify({
                                        "status": "error",
                                        "message": f"60-Minute Cooldown: '{new_low[nm_l]}' ஏற்கனவே {otr['reg_no']} Pickup ({otr['pickup_req_time']}) வண்டியில் உள்ளார்! குறைந்தது 1 மணி நேரம் கழித்து மட்டுமே நியமிக்க முடியும்.",
                                    }), 409
                if not (is_same_card and stage == "drop") and "pickup only" not in str(otr["type_of_request"] or "").lower():
                    od_st = str(otr["drop_status"] or "").strip().lower()
                    od_otp = str(otr["drop_otp_status"] or "").strip().lower()
                    od_d, _ = extract_date_and_slot_12h(otr["drop_req_time"])
                    od_m = _parse_hhmm_minutes(otr["drop_req_time"])
                    if od_d == target_date and od_m is not None and not any(t in od_st for t in ("done", "deliver", "complet", "cancel", "closed")) and od_otp != "verified":
                        if abs(od_m - target_mins) < 60:
                            od_parts = [x.strip().lower() for x in str(otr["allocated_drop_person"] or "").replace("(Bus)", "").split(",") if x.strip()]
                            for nm_l in od_parts:
                                if nm_l in new_low:
                                    return jsonify({
                                        "status": "error",
                                        "message": f"60-Minute Cooldown: '{new_low[nm_l]}' ஏற்கனவே {otr['reg_no']} Drop ({otr['drop_req_time']}) வண்டியில் உள்ளார்! குறைந்தது 1 மணி நேரம் கழித்து மட்டுமே நியமிக்க முடியும்.",
                                    }), 409

        new_label = ", ".join(new_parts)
        new_mode = "pair" if len(new_parts) == 2 else "single"
        if stage == "drop":
            conn.execute(
                "UPDATE pickup_drop SET allocated_drop_person = ?, updated_at = ? WHERE id = ?",
                (new_label, now_str, int(pd_id)),
            )
        else:
            conn.execute(
                "UPDATE pickup_drop SET allocated_technician = ?, pd_mode = ?, updated_at = ? WHERE id = ?",
                (new_label, new_mode, now_str, int(pd_id)),
            )
        st_lbl = "Drop" if stage == "drop" else "Pickup"
        summary = f"{actor} updated {st_lbl} Card #{pd_id} ({target_row['reg_no']}): '{', '.join(old_parts)}' -> '{new_label}' (Manual-Only)"
        conn.execute(
            "INSERT INTO sync_logs (action_type, status, summary, details_json, created_at) VALUES ('pd_dual_staff_edit', 'success', ?, ?, ?)",
            (summary, json.dumps({"pd_id": pd_id, "stage": stage, "old": old_parts, "new": new_parts}), now_str),
        )
    return jsonify({
        "status": "success",
        "stage": stage,
        "allocated_label": new_label,
        "message": summary,
        "swaps": [],
    })


@followup_bp.route("/api/user/my_permissions", methods=["GET"])
def api_user_my_permissions():
    """Return effective feature permissions for the current user (custom overrides merged over role defaults)."""
    role = str(session.get("user_role") or request.args.get("role") or "").strip().lower().replace(" ", "_")
    uname = str(session.get("user_name") or request.args.get("user_name") or "").strip()
    lid = str(session.get("login_id") or "").strip()
    init_db()
    with db_session() as conn:
        perms, is_custom = get_effective_user_permissions(conn, role, uname)
        if not is_custom and lid and lid.lower() != uname.lower():
            perms_lid, is_custom_lid = get_effective_user_permissions(conn, role, lid)
            if is_custom_lid:
                perms, is_custom = perms_lid, True
    return jsonify({"status": "success", "role": role, "user_name": uname, "permissions": perms, "is_custom": is_custom})


@followup_bp.route("/api/admin/user_permissions/users", methods=["GET"])
def api_admin_user_permissions_users():
    """Super Admin only: list active individual user names for a given role."""
    req_role = str(session.get("user_role") or request.args.get("caller_role") or "").strip().lower().replace(" ", "_")
    if req_role not in ("super_admin", "superadmin"):
        return jsonify({"status": "error", "message": "Only Super Admin can manage User Access Permissions!"}), 403
    target_role = str(request.args.get("role") or "cce").strip().lower().replace(" ", "_")
    init_db()
    names = []
    with db_session() as conn:
        if target_role == "cce":
            rows = conn.execute("SELECT name, branch FROM cces WHERE COALESCE(is_left, 0) = 0 ORDER BY name ASC").fetchall()
            names = [{"name": str(r["name"]).strip(), "branch": str(r["branch"] or "").strip()} for r in rows if str(r["name"] or "").strip()]
        elif target_role == "advisor":
            rows = conn.execute("SELECT name, branch FROM advisors WHERE LOWER(COALESCE(status,'Active'))='active' ORDER BY name ASC").fetchall()
            names = [{"name": str(r["name"]).strip(), "branch": str(r["branch"] or "").strip()} for r in rows if str(r["name"] or "").strip()]
        elif target_role == "admin":
            rows = conn.execute("SELECT name FROM admins ORDER BY name ASC").fetchall()
            names = [{"name": str(r["name"]).strip(), "branch": "All"} for r in rows if str(r["name"] or "").strip()]
        elif target_role == "uploader":
            rows = conn.execute("SELECT name FROM uploaders ORDER BY name ASC").fetchall()
            names = [{"name": str(r["name"]).strip(), "branch": "All"} for r in rows if str(r["name"] or "").strip()]
    return jsonify({"status": "success", "role": target_role, "users": names})


@followup_bp.route("/api/admin/user_permissions", methods=["GET", "POST"])
def api_admin_user_permissions():
    """Super Admin only: get or save per-user feature permission checkboxes."""
    data = request.get_json(silent=True) or {}
    caller_role = str(session.get("user_role") or data.get("caller_role") or request.args.get("caller_role") or "").strip().lower().replace(" ", "_")
    if caller_role not in ("super_admin", "superadmin"):
        return jsonify({"status": "error", "message": "Only Super Admin can manage User Access Permissions!"}), 403

    init_db()
    if request.method == "GET":
        t_role = str(request.args.get("role") or "cce").strip().lower().replace(" ", "_")
        t_name = str(request.args.get("user_name") or "").strip()
        if not t_name:
            return jsonify({"status": "error", "message": "user_name is required"}), 400
        with db_session() as conn:
            perms, is_custom = get_effective_user_permissions(conn, t_role, t_name)
        return jsonify({"status": "success", "role": t_role, "user_name": t_name, "permissions": perms, "is_custom": is_custom})

    t_role = str(data.get("role") or "").strip().lower().replace(" ", "_")
    t_name = str(data.get("user_name") or "").strip()
    perms_in = data.get("permissions") or {}
    reset_default = bool(data.get("reset_to_default", False))
    actor = str(session.get("user_name") or data.get("actor_name") or "Super Admin").strip()
    if not t_role or not t_name:
        return jsonify({"status": "error", "message": "role and user_name are required"}), 400

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as conn:
        if reset_default:
            conn.execute(
                "DELETE FROM user_feature_permissions WHERE LOWER(TRIM(user_role)) = ? AND LOWER(TRIM(user_name)) = ?",
                (t_role, t_name.lower()),
            )
            eff, _ = get_effective_user_permissions(conn, t_role, t_name)
            return jsonify({"status": "success", "message": f"Reset {t_name} ({t_role}) to role defaults.", "permissions": eff, "is_custom": False})

        clean_perms = {}
        allowed_keys = set(ROLE_DEFAULT_FEATURE_PERMS.get(t_role, ROLE_DEFAULT_FEATURE_PERMS["cce"]).keys())
        for k in allowed_keys:
            if k in perms_in:
                clean_perms[k] = bool(perms_in[k])
        conn.execute(
            """
            INSERT INTO user_feature_permissions (user_role, user_name, permissions_json, updated_by, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_role, user_name) DO UPDATE SET
                permissions_json = excluded.permissions_json,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (t_role, t_name, json.dumps(clean_perms), actor, now_str),
        )
        eff, is_cust = get_effective_user_permissions(conn, t_role, t_name)
        conn.execute(
            "INSERT INTO sync_logs (action_type, status, summary, details_json, created_at) VALUES ('user_perm_update', 'success', ?, ?, ?)",
            (f"Super Admin ({actor}) updated permissions for {t_name} ({t_role})", json.dumps(eff), now_str),
        )
    return jsonify({"status": "success", "message": f"Saved custom permissions for {t_name} ({t_role}).", "permissions": eff, "is_custom": is_cust})


@followup_bp.route("/user_access", methods=["GET"])
def user_access_permissions_page():
    """Super Admin dedicated User Access & Feature Permissions Matrix page."""
    sess_role = str(session.get("user_role") or "").strip().lower().replace(" ", "_")
    if sess_role == "superadmin":
        sess_role = "super_admin"
    if sess_role != "super_admin":
        return (
            "<div style='font-family:Segoe UI,sans-serif;max-width:520px;margin:70px auto;padding:24px;border:1px solid #fecaca;background:#fff1f2;color:#991b1b;border-radius:12px;text-align:center;'>"
            "<h2 style='margin:0 0 8px 0;'>Access Restricted</h2>"
            "<p style='margin:0 0 16px 0;'>User Access &amp; Permissions Matrix is available to Super Admin only.</p>"
            "<a href='/followup_dashboard' style='display:inline-block;padding:8px 16px;background:#1e3a8a;color:#fff;border-radius:6px;text-decoration:none;font-weight:700;'>Back to Portal</a>"
            "</div>"
        ), 403
    return render_template("user_access.html")


@followup_bp.route("/api/pickup_drop/cancel_defer", methods=["POST"])
def api_pickup_drop_cancel_defer():
    """
    Morning Confirmed Pickup & Drop Cancel / Defer Flow:
    - Captures reason & rescheduled follow-up date.
    - Blocks if vehicle already Picked Up / Done / Completed / OTP Verified (never marks as Completed).
    - Releases assigned Technician/Pair slots on pickup_drop so they are free for other vehicles.
    - Moves customer cleanly back into Call Back / Follow-up Queue with rescheduled follow-up date.
    """
    data = request.get_json(silent=True) or {}
    row_index = data.get("row_index")
    pd_id = data.get("pd_id")
    reason = str(data.get("reason") or "").strip() or "Customer Deferred / Not Ready Today"
    next_fu_raw = str(data.get("next_followup_date") or "").strip()
    remarks = str(data.get("remarks") or "").strip()
    actor = str(session.get("user_name") or data.get("actor_name") or "Staff").strip()
    actor_role = str(session.get("user_role") or data.get("role") or "staff").strip()

    if not row_index and not pd_id:
        return jsonify({"status": "error", "message": "row_index or pd_id is required!"}), 400

    init_db()
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    if next_fu_raw:
        ok_bd, err_bd = validate_not_backdated(next_fu_raw, "Next Follow-up Date")
        if not ok_bd:
            return jsonify({"status": "error", "message": err_bd}), 400
        cb_dt_str = next_fu_raw
    else:
        nxt_d = skip_sunday_date(now_dt.date() + timedelta(days=1))
        cb_dt_str = f"{nxt_d.strftime('%Y-%m-%d')} 10:00 AM"

    with db_session() as conn:
        cust_row = get_customer_by_ref(conn, row_index) if row_index else None
        pd_row = (
            conn.execute("SELECT * FROM pickup_drop WHERE id = ?", (int(pd_id),)).fetchone()
            if pd_id
            else (get_existing_pickup_row(conn, cust_row) if cust_row else None)
        )
        if not cust_row and pd_row and pd_row["customer_id"]:
            cust_row = conn.execute("SELECT * FROM customers WHERE id = ?", (pd_row["customer_id"],)).fetchone()
        if not cust_row and not pd_row:
            return jsonify({"status": "error", "message": "Customer / P&D record not found!"}), 404

        if cust_row and ("service done" in str(cust_row["current_status"] or "").lower()):
            return jsonify({
                "status": "error",
                "message": "Cannot Cancel/Defer: இந்த வாகனம் ஏற்கனவே Service Done ஆகிவிட்டது!",
            }), 400

        released_staff = ""
        if pd_row:
            p_st_l = str(pd_row["pickup_status"] or "").strip().lower()
            p_otp_l = str(pd_row["pickup_otp_status"] or "").strip().lower()
            d_st_l = str(pd_row["drop_status"] or "").strip().lower()
            d_no_otp_l = int(pd_row["drop_closed_without_otp"] or 0) if "drop_closed_without_otp" in pd_row.keys() else 0
            if d_no_otp_l == 1 or any(tok in d_st_l for tok in ("closed", "delivered", "done", "completed")):
                return jsonify({
                    "status": "error",
                    "message": "Cannot Cancel/Defer: இந்த வாகனத்தின் Delivery / Drop ஏற்கனவே முடிந்துவிட்டது (Self-Pickup / Closed)!",
                }), 400
            if any(tok in p_st_l for tok in ("done", "picked", "complet", "deliver")) or p_otp_l == "verified":
                return jsonify({"status": "error", "message": "Cannot Cancel/Defer: Vehicle is already Picked Up / Completed / OTP Verified!"}), 400
            released_staff = str(pd_row["allocated_technician"] or pd_row["allocated_drop_person"] or "").strip()
            import secrets as _sec_can
            conn.execute(
                """
                UPDATE pickup_drop
                SET allocated_technician = '',
                    allocated_drop_person = '',
                    duty_card_shared_at = '',
                    duty_card_shared_by = '',
                    drop_duty_card_shared_at = '',
                    drop_duty_card_shared_by = '',
                    pickup_status = 'Cancelled / Deferred',
                    drop_status = CASE WHEN LOWER(COALESCE(type_of_request,'')) = 'pickup only' THEN '' ELSE 'Cancelled / Deferred' END,
                    booking_confirmation_status = 'Cancelled',
                    duty_link_token = ?,
                    pickup_otp = '',
                    pickup_otp_status = '',
                    drop_otp = '',
                    drop_otp_status = '',
                    delay_reason = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (_sec_can.token_hex(6), reason, now_str, pd_row["id"]),
            )

        new_cust_status = f"1st Call Back ({cb_dt_str}) - P&D Deferred"
        if cust_row:
            old_rem = str(cust_row["remarks"] or "").strip()
            defer_note = f"[{now_str}] P&D Cancelled/Deferred ({reason})" + (f" | {remarks}" if remarks else "") + (f" | Released Tech: {released_staff}" if released_staff else "")
            final_rem = f"{old_rem} | {defer_note}".strip(" |")

            has_cb1 = bool(str(cust_row["cb1_date"] or "").strip())
            has_cb2 = bool(str(cust_row["cb2_date"] or "").strip())
            cb_col = "cb3_date" if (has_cb1 and has_cb2) else ("cb2_date" if has_cb1 else "cb1_date")
            cb_st_col = "cb3_status" if (has_cb1 and has_cb2) else ("cb2_status" if has_cb1 else "cb1_status")
            if cb_col == "cb2_date":
                new_cust_status = f"2nd Call Back ({cb_dt_str}) - P&D Deferred"
            elif cb_col == "cb3_date":
                new_cust_status = f"3rd Call Back ({cb_dt_str}) - P&D Deferred"

            conn.execute(
                f"""
                UPDATE customers
                SET current_status = ?,
                    contacted_status = 'Call Back',
                    f1_status = COALESCE(NULLIF(TRIM(f1_status), ''), 'Contacted'),
                    f1_date = COALESCE(NULLIF(TRIM(f1_date), ''), ?),
                    appointment_date = '',
                    appointment_status = 'Cancelled',
                    {cb_col} = ?,
                    {cb_st_col} = '',
                    dropped_reason = '',
                    remarks = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_cust_status, now_str, cb_dt_str, final_rem, now_str, cust_row["id"]),
            )
            log_followup_transition(
                conn,
                cust_row,
                action_type="pd_cancel_defer",
                actor_name=actor,
                actor_role=actor_role,
                updates_applied={"current_status": new_cust_status, cb_col: cb_dt_str, "released_technician": released_staff},
                to_stage_override="Call Back",
                notes=defer_note,
            )

        conn.execute(
            "INSERT INTO sync_logs (action_type, status, summary, details_json, created_at) VALUES ('pd_cancel_defer', 'success', ?, ?, ?)",
            (
                f"P&D Cancelled/Deferred ({reason}) | Released: {released_staff or 'None'} | Next Call Back: {cb_dt_str}",
                json.dumps({"pd_id": pd_row["id"] if pd_row else None, "customer_id": cust_row["id"] if cust_row else None, "released": released_staff, "next_followup": cb_dt_str}),
                now_str,
            ),
        )

    return jsonify({
        "status": "success",
        "message": f"Pickup Cancelled/Deferred. Released slot ({released_staff or 'None'}) & moved to Call Back ({cb_dt_str}).",
        "released_technician": released_staff,
        "new_status": new_cust_status,
        "next_followup_date": cb_dt_str,
    })


@followup_bp.route("/api/pickup_drop/close_dropping_no_otp", methods=["POST"])
def api_pd_close_dropping_no_otp():
    """
    Close Dropping without requiring Dropping OTP for Invoiced / Delivered vehicles (e.g. Self-Pickup):
    - Validates vehicle is Invoiced/Delivered (customers Service Done / actual_service_date, S605/JC Closed, or Admin override).
    - Releases assigned drop technician/pair slot so it is free for other vehicles.
    - Records closed_without_otp=1, close_reason, closed_by, closed_at in pickup_drop, followup_activity_logs, and sync_logs.
    """
    data = request.get_json(silent=True) or {}
    row_index = data.get("row_index")
    pd_id = data.get("pd_id")
    reason_sel = str(data.get("reason") or "").strip()
    note = str(data.get("note") or "").strip()
    close_reason = (f"{reason_sel}: {note}".strip(": ") if note and (not reason_sel or "other" in reason_sel.lower()) else (reason_sel or note or "Customer Self-Pickup (Direct Delivery)"))
    actor = str(session.get("user_name") or data.get("actor_name") or "Staff").strip()
    actor_role = str(session.get("user_role") or data.get("role") or "staff").strip()

    if not row_index and not pd_id:
        return jsonify({"status": "error", "message": "row_index or pd_id is required!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as conn:
        cust_row = get_customer_by_ref(conn, row_index) if row_index else None
        pd_row = (
            conn.execute("SELECT * FROM pickup_drop WHERE id = ?", (int(pd_id),)).fetchone()
            if pd_id
            else (get_existing_pickup_row(conn, cust_row) if cust_row else None)
        )
        if not pd_row:
            return jsonify({"status": "error", "message": "Pickup & Drop record not found!"}), 404
        if not cust_row and pd_row["customer_id"]:
            cust_row = conn.execute("SELECT * FROM customers WHERE id = ?", (pd_row["customer_id"],)).fetchone()

        is_invoiced_delivered = bool(
            cust_row and (
                "service done" in str(cust_row["current_status"] or "").lower()
                or str(cust_row["actual_service_date"] or "").strip()
            )
        )
        if not is_invoiced_delivered:
            rk = clean_vehicle_id(pd_row["reg_no"]).lower()
            fk = clean_vehicle_id(pd_row["frame_no"]).lower()
            p_iso = normalize_date_iso(pd_row["pickup_req_time"]) or normalize_date_iso(pd_row["created_at"]) or ""
            sv_hit = conn.execute(
                """
                SELECT id FROM service_vehicles
                WHERE (COALESCE(has_s605, 0) = 1 OR LOWER(COALESCE(jc_status, '')) LIKE '%closed%')
                  AND ((? != '' AND REPLACE(REPLACE(LOWER(COALESCE(reg_no,'')),' ',''),'-','') = ?)
                    OR (? != '' AND REPLACE(REPLACE(LOWER(COALESCE(frame_no,'')),' ',''),'-','') = ?))
                  AND (? = '' OR SUBSTR(COALESCE(job_card_date, ''), 1, 10) >= ?)
                LIMIT 1
                """,
                (rk, rk, fk, fk, p_iso, p_iso),
            ).fetchone()
            is_invoiced_delivered = bool(sv_hit)

        is_admin_role = actor_role.lower().replace(" ", "_") in ("admin", "super_admin", "superadmin", "uploader")
        if not is_invoiced_delivered and not (bool(data.get("allow_invoiced_override")) and is_admin_role):
            return jsonify({
                "status": "error",
                "message": "Vehicle is not marked Invoiced / Delivered yet. Use Cancel/Defer if pickup was cancelled before service.",
            }), 400

        released_drop = str(pd_row["allocated_drop_person"] or "").strip()
        conn.execute(
            """
            UPDATE pickup_drop
            SET allocated_drop_person = '',
                drop_status = 'Closed (No OTP - Direct Delivery)',
                drop_otp = '',
                drop_otp_status = 'Closed (No OTP)',
                drop_closed_without_otp = 1,
                drop_close_reason = ?,
                drop_closed_by = ?,
                drop_closed_at = ?,
                actual_drop_time = CASE WHEN TRIM(COALESCE(actual_drop_time,''))='' THEN ? ELSE actual_drop_time END,
                delay_reason = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (close_reason, actor, now_str, now_str, close_reason, now_str, pd_row["id"]),
        )

        audit_payload = {
            "pd_id": pd_row["id"],
            "customer_id": cust_row["id"] if cust_row else None,
            "closed_without_otp": True,
            "close_reason": close_reason,
            "closed_by": actor,
            "closed_at": now_str,
            "released_drop_person": released_drop,
        }
        if cust_row:
            # Close the customer card to Service Done and close any open Call Back / Follow-up slots so it NEVER traps a CCE!
            if "service done" not in str(cust_row["current_status"] or "").lower():
                conn.execute(
                    """
                    UPDATE customers
                    SET current_status = 'Service Done',
                        actual_service_date = CASE WHEN TRIM(COALESCE(actual_service_date, '')) = '' THEN ? ELSE actual_service_date END,
                        appointment_status = CASE WHEN TRIM(COALESCE(appointment_date, '')) != '' THEN 'Service Done' ELSE appointment_status END,
                        cb1_status = CASE WHEN TRIM(COALESCE(cb1_date, '')) != '' AND LOWER(COALESCE(cb1_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Closed (Service Done)' ELSE cb1_status END,
                        cb2_status = CASE WHEN TRIM(COALESCE(cb2_date, '')) != '' AND LOWER(COALESCE(cb2_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Closed (Service Done)' ELSE cb2_status END,
                        cb3_status = CASE WHEN TRIM(COALESCE(cb3_date, '')) != '' AND LOWER(COALESCE(cb3_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Closed (Service Done)' ELSE cb3_status END,
                        f2_status = CASE WHEN TRIM(COALESCE(f2_due, '')) != '' AND LOWER(COALESCE(f2_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Closed (Service Done)' ELSE f2_status END,
                        f3_status = CASE WHEN TRIM(COALESCE(f3_due, '')) != '' AND LOWER(COALESCE(f3_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Closed (Service Done)' ELSE f3_status END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now_str[:10], now_str, cust_row["id"]),
                )
                audit_payload["customer_status_updated"] = "Service Done"
            log_followup_transition(
                conn,
                cust_row,
                action_type="pd_close_dropping_no_otp",
                actor_name=actor,
                actor_role=actor_role,
                updates_applied=audit_payload,
                notes=f"Dropping Closed Without OTP ({close_reason}) | Released Drop Slot: {released_drop or 'None'}",
            )
        conn.execute(
            "INSERT INTO sync_logs (action_type, status, summary, details_json, created_at) VALUES ('pd_close_dropping_no_otp', 'success', ?, ?, ?)",
            (f"Dropping Closed Without OTP (#{pd_row['id']} {pd_row['reg_no']}): {close_reason} by {actor}", json.dumps(audit_payload), now_str),
        )

    return jsonify({
        "status": "success",
        "message": f"Dropping closed without OTP ({close_reason}). Released drop slot ({released_drop or 'None'}).",
        "audit": audit_payload,
    })


@followup_bp.route("/api/pickup_drop/cleanup_stuck_dropping", methods=["POST"])
def api_pd_cleanup_stuck_dropping():
    """Admin/Super Admin safe cleanup: close historical Waiting for Dropping rows that are already Invoiced/Delivered."""
    role = str(session.get("user_role") or (request.get_json(silent=True) or {}).get("role") or "").strip().lower().replace(" ", "_")
    actor = str(session.get("user_name") or (request.get_json(silent=True) or {}).get("actor_name") or "Admin").strip()
    if role not in ("admin", "super_admin", "superadmin", "uploader"):
        return jsonify({"status": "error", "message": "Only Admin / Super Admin / Uploader can run stuck dropping cleanup!"}), 403

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cleaned_ids = []
    with db_session() as conn:
        stuck_rows = conn.execute(
            """
            SELECT pd.id, pd.reg_no, pd.customer_id, pd.allocated_drop_person, pd.drop_status,
                   c.current_status, c.actual_service_date
            FROM pickup_drop pd
            LEFT JOIN customers c ON c.id = pd.customer_id
            WHERE LOWER(COALESCE(pd.type_of_request, 'pickup & drop')) != 'pickup only'
              AND COALESCE(pd.drop_closed_without_otp, 0) = 0
              AND LOWER(COALESCE(pd.drop_status, 'pending')) NOT LIKE '%done%'
              AND LOWER(COALESCE(pd.drop_status, 'pending')) NOT LIKE '%delivered%'
              AND LOWER(COALESCE(pd.drop_status, 'pending')) NOT LIKE '%closed%'
              AND LOWER(COALESCE(pd.drop_status, 'pending')) NOT LIKE '%cancel%'
              AND (LOWER(COALESCE(c.current_status, '')) LIKE '%service done%' OR TRIM(COALESCE(c.actual_service_date, '')) != '')
            """
        ).fetchall()
        for r in stuck_rows:
            conn.execute(
                """
                UPDATE pickup_drop
                SET allocated_drop_person = '',
                    drop_status = 'Closed (No OTP - Historical Cleanup)',
                    drop_otp_status = 'Closed (No OTP)',
                    drop_closed_without_otp = 1,
                    drop_close_reason = 'Auto-Closed Historical Invoiced/Delivered Vehicle',
                    drop_closed_by = ?,
                    drop_closed_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (actor, now_str, now_str, r["id"]),
            )
            cleaned_ids.append(r["id"])
        if cleaned_ids:
            conn.execute(
                "INSERT INTO sync_logs (action_type, status, summary, details_json, created_at) VALUES ('pd_cleanup_stuck_dropping', 'success', ?, ?, ?)",
                (f"Cleaned {len(cleaned_ids)} historical stuck Waiting for Dropping invoiced/delivered card(s)", json.dumps({"cleaned_ids": cleaned_ids, "by": actor}), now_str),
            )
    return jsonify({"status": "success", "cleaned_count": len(cleaned_ids), "cleaned_ids": cleaned_ids})


@followup_bp.route("/api/admin/branch_isolation_audit", methods=["GET"])
def api_admin_branch_isolation_audit():
    """Safe read-only audit reporting any cross-branch P&D Advisor, P&D Technician, or PSF CCE mismatches."""
    role = str(session.get("user_role") or request.args.get("role") or "").strip().lower().replace(" ", "_")
    if role not in ("admin", "super_admin", "superadmin"):
        return jsonify({"status": "error", "message": "Only Admin / Super Admin can view branch audit!"}), 403
    init_db()
    today_iso = datetime.now().strftime("%Y-%m-%d")
    mismatches = []
    with db_session() as conn:
        adv_map = {str(r["name"] or "").strip().lower(): normalize_branch_label(r["branch"] or "") for r in conn.execute("SELECT name, branch FROM advisors").fetchall()}
        tech_map = {str(r["name"] or "").strip().lower(): normalize_branch_label(r["branch"] or "") for r in conn.execute("SELECT name, branch FROM technicians").fetchall()}
        cce_map = {str(r["name"] or "").strip().lower(): normalize_branch_label(r["branch"] or "") for r in conn.execute("SELECT name, branch FROM cces").fetchall()}
        for pr in conn.execute("SELECT id, reg_no, customer_name, branch, allocated_advisor, allocated_technician, pickup_req_time, created_at FROM pickup_drop ORDER BY id DESC").fetchall():
            pbr = normalize_branch_label(pr["branch"] or "")
            if not pbr:
                continue
            is_today = (today_iso in str(pr["pickup_req_time"] or "")) or (today_iso in str(pr["created_at"] or ""))
            adv = str(pr["allocated_advisor"] or "").strip()
            if adv and adv_map.get(adv.lower()) and adv_map.get(adv.lower()).lower() != pbr.lower():
                mismatches.append({"type": "pd_advisor", "pd_id": pr["id"], "reg_no": pr["reg_no"], "vehicle_branch": pbr, "staff_name": adv, "staff_branch": adv_map.get(adv.lower()), "is_today": is_today})
            for tnm in [x.strip() for x in str(pr["allocated_technician"] or "").replace("(Bus)", "").split(",") if x.strip()]:
                tbr = tech_map.get(tnm.lower(), "")
                if tbr and tbr.lower() != pbr.lower():
                    mismatches.append({"type": "pd_technician", "pd_id": pr["id"], "reg_no": pr["reg_no"], "vehicle_branch": pbr, "staff_name": tnm, "staff_branch": tbr, "is_today": is_today})
        for pf in conn.execute("SELECT id, reg_no, branch, assigned_cce, created_at FROM psf_cards WHERE TRIM(COALESCE(assigned_cce,'')) != ''").fetchall():
            pbr = normalize_branch_label(pf["branch"] or "")
            cce = str(pf["assigned_cce"] or "").strip()
            cbr = cce_map.get(cce.lower(), "")
            if pbr and cbr and cbr.lower() != pbr.lower():
                mismatches.append({"type": "psf_cce", "psf_id": pf["id"], "reg_no": pf["reg_no"], "vehicle_branch": pbr, "staff_name": cce, "staff_branch": cbr, "is_today": today_iso in str(pf["created_at"] or "")})
    return jsonify({"status": "success", "count": len(mismatches), "today_count": sum(1 for m in mismatches if m["is_today"]), "mismatches": mismatches})


@followup_bp.route("/api/amc/master", methods=["GET"])
def api_get_amc_master():
    """Return Model-wise AMC Service Master rules (cutoff months, within/above services)."""
    init_db()
    with db_session() as conn:
        rows = get_amc_service_master_list(conn)
    return jsonify({"status": "success", "data": rows})


@followup_bp.route("/api/amc/master/save", methods=["POST"])
def api_save_amc_master():
    """Create or update a Model-wise AMC Service Master rule (Admin / Super Admin only)."""
    role = str(session.get("user_role") or "").strip().lower().replace(" ", "_")
    if role not in ("admin", "super_admin", "superadmin"):
        return jsonify({"status": "error", "message": "Only Admin / Super Admin can update AMC Master!"}), 403
    data = request.get_json() or {}
    model_name = str(data.get("model_name") or "").strip()
    if not model_name:
        return jsonify({"status": "error", "message": "Model பெயரைத் தேர்ந்தெடுக்கவும்!"}), 400
    try:
        cutoff_months = int(data.get("cutoff_months") or 7)
        within_srv = int(data.get("within_cutoff_services") or 2)
        above_srv = int(data.get("above_cutoff_services") or 3)
    except Exception:
        return jsonify({"status": "error", "message": "மாதம் மற்றும் சர்வீஸ் எண்ணிக்கை சரியான எண்ணாக இருக்க வேண்டும்!"}), 400
    actor_name = str(session.get("user_name") or data.get("actor_name") or "Admin").strip()
    init_db()
    with db_session() as conn:
        saved = upsert_amc_service_master(conn, model_name, cutoff_months, within_srv, above_srv, actor_name=actor_name)
    return jsonify({"status": "success", "message": f"{model_name} AMC Master சேமிக்கப்பட்டது!", "data": saved})


_S604_RECONCILE_CACHE = {}


@followup_bp.route("/api/followup/reminders", methods=["GET"])
def api_followup_reminders():
    """Return live CCE/Admin/Uploader action reminders & auto-reconcile yesterday's Awaiting S604 cards (strict 1-day window)."""
    import time as _t
    from db import count_pending_free_service_audit, get_active_dealer_code, reconcile_awaiting_s604_now
    init_db()
    now_dt = datetime.now()
    today_iso = now_dt.date().isoformat()
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_name = str(session.get("user_name") or "").strip()
    is_cce = sess_role == "cce"
    is_sun_today = is_sunday_date(today_iso)
    dc = get_active_dealer_code()
    rec_res = {"auto_closed": 0, "auto_reversed": 0, "reversed_regs": []}
    pending_audit_cnt = 0

    with db_session() as conn:
        # 1. Auto-run strict 1-day Awaiting S604 reconciliation automatically (cached 60s per dealer)
        _now_ts = _t.monotonic()
        _last_ts = _S604_RECONCILE_CACHE.get(dc, 0.0)
        if (_now_ts - _last_ts) >= 60.0:
            rec_res = reconcile_awaiting_s604_now(conn)
            _S604_RECONCILE_CACHE[dc] = _now_ts
        if sess_role in ("uploader", "admin", "super_admin"):
            pending_audit_cnt = count_pending_free_service_audit(conn)
        # 2. Fetch 3h+ missed appointments (skip Sundays, Awaiting S604, already picked-up P&D drops, & closed)
        # Strict per-CCE scoping including temp_assigned_cce leave cover
        picked_pd_cids = set()
        picked_pd_regs = set()
        for pkr in conn.execute(
            """
            SELECT customer_id, reg_no, frame_no, pickup_status, pickup_otp_status, drop_status, type_of_request
            FROM pickup_drop
            WHERE LOWER(COALESCE(booking_confirmation_status, '')) != 'cancelled'
            """
        ).fetchall():
            pk_st = str(pkr["pickup_status"] or "").strip().lower()
            pk_otp = str(pkr["pickup_otp_status"] or "").strip().lower()
            if (
                pk_otp == "verified"
                or "done" in pk_st
                or "picked" in pk_st
                or "complet" in pk_st
                or "jc opened" in pk_st
                or "cancel" in pk_st
            ):
                if pkr["customer_id"] is not None:
                    picked_pd_cids.add(pkr["customer_id"])
                for k_pk in (clean_vehicle_id(pkr["reg_no"]).upper(), clean_vehicle_id(pkr["frame_no"]).upper()):
                    if k_pk:
                        picked_pd_regs.add(k_pk)

        sql_ap = """
            SELECT id, reg_no, frame_no, customer_name, cce_name, temp_assigned_cce, branch, appointment_date,
                   resched_1_date, resched_2_date, reentry_due_date, actual_service_date, last_service_date,
                   current_status, remarks
            FROM customers
            WHERE (LOWER(COALESCE(current_status, '')) LIKE '%appointment%'
                   OR LOWER(COALESCE(current_status, '')) LIKE '%reschedul%'
                   OR LOWER(COALESCE(current_status, '')) LIKE '%re-entry%')
              AND LOWER(COALESCE(current_status, '')) NOT LIKE '%service done%'
              AND LOWER(COALESCE(current_status, '')) NOT LIKE '%awaiting s604%'
              AND LOWER(COALESCE(current_status, '')) NOT LIKE '%dropped%'
              AND LOWER(COALESCE(current_status, '')) NOT LIKE '%cancel%'
        """
        params_ap = []
        if is_cce and sess_name:
            sql_ap += " AND LOWER(TRIM(COALESCE(NULLIF(TRIM(temp_assigned_cce), ''), cce_name, ''))) = LOWER(TRIM(?))"
            params_ap.append(sess_name)
        missed_3h = []
        reversed_s604_notes = []
        # STRICT CCE SCOPING: Action reminders for specific vehicles (reversed_s604, missed_3h, overdue_drops)
        # go ONLY to the assigned CCE (temp_assigned_cce / cce_name) — never spammed to other CCEs,
        # advisors, uploaders, view-only users, or admins.
        if is_cce and sess_name:
            re_rows = conn.execute(sql_ap, params_ap).fetchall()
            rev_cids = [r["id"] for r in re_rows]
            # Check followup_activity_logs for any re-follow-up / reschedule / status update done today after reversal
            handled_today_cids = set()
            if rev_cids:
                for i_chunk in range(0, len(rev_cids), 200):
                    ch = rev_cids[i_chunk:i_chunk + 200]
                    ph = ",".join("?" for _ in ch)
                    for lr in conn.execute(
                        f"""
                        SELECT customer_id, action_type, remarks
                        FROM followup_activity_logs
                        WHERE customer_id IN ({ph})
                          AND event_date >= ?
                          AND LOWER(COALESCE(action_type, '')) IN (
                              'reschedule', 'appointment_reschedule', 'same_day_time_change',
                              'callback_update', 'calling_update', 'appointment_update',
                              'appointment_dropped', 'super_admin_status_override', 'appointment_done'
                          )
                        """,
                        ch + [today_iso],
                    ).fetchall():
                        if "auto-reversed" not in str(lr["remarks"] or "").lower() and "s604-ல் வரவில்லை" not in str(lr["remarks"] or ""):
                            handled_today_cids.add(lr["customer_id"])
            for r in re_rows:
                eff_cce = str(r["temp_assigned_cce"] or "").strip() or str(r["cce_name"] or "").strip()
                ad_raw = str(r["resched_2_date"] or r["resched_1_date"] or r["reentry_due_date"] or r["appointment_date"] or "").strip()
                ad_dt = parse_dt_flexible(ad_raw)
                ad_iso = ad_dt.date().isoformat() if ad_dt else (normalize_date_iso(ad_raw) or "")
                rem_s = str(r["remarks"] or "")
                if "S604-ல் வரவில்லை" in rem_s and today_iso in rem_s:
                    # Hide alert once the vehicle has ALREADY been re-followed-up / rescheduled!
                    idx_rev = rem_s.rfind("S604-ல் வரவில்லை")
                    tail_after_rev = rem_s[idx_rev:]
                    close_br = tail_after_rev.find("]")
                    after_marker = tail_after_rev[close_br + 1:].strip() if close_br >= 0 else ""
                    already_rehandled = (
                        (r["id"] in handled_today_cids)
                        or (bool(ad_iso) and ad_iso >= today_iso)
                        or any(k in after_marker.lower() for k in ("resched:", "re-follow", "call back", "appointment", "dropped", "service done"))
                    )
                    if not already_rehandled:
                        reversed_s604_notes.append({
                            "id": r["id"],
                            "reg_no": str(r["reg_no"] or "").strip(),
                            "customer_name": str(r["customer_name"] or "").strip(),
                            "cce_name": eff_cce,
                            "status": str(r["current_status"] or "").strip(),
                        })
                # Already picked-up P&D vehicles awaiting Drop OTP are NOT missed appointments
                rk_ap = clean_vehicle_id(r["reg_no"]).upper()
                fk_ap = clean_vehicle_id(r["frame_no"]).upper()
                if (r["id"] in picked_pd_cids) or (rk_ap and rk_ap in picked_pd_regs) or (fk_ap and fk_ap in picked_pd_regs):
                    continue
                if not ad_dt:
                    continue
                # Skip if already serviced on or after the appointment date (e.g. TN60AQ3444 serviced 24 Dec)
                act_iso_ap = normalize_date_iso(r["actual_service_date"] or "") or normalize_date_iso(r["last_service_date"] or "") or ""
                if act_iso_ap and act_iso_ap >= ad_dt.date().isoformat():
                    continue
                if is_sunday_date(ad_dt.date().isoformat()):
                    continue
                if (now_dt - ad_dt).total_seconds() >= 3 * 3600:
                    missed_3h.append({
                        "id": r["id"],
                        "reg_no": str(r["reg_no"] or "").strip(),
                        "customer_name": str(r["customer_name"] or "").strip(),
                        "cce_name": eff_cce,
                        "appointment_date": ad_raw,
                        "hours_overdue": round((now_dt - ad_dt).total_seconds() / 3600.0, 1),
                        "current_status": str(r["current_status"] or "").strip(),
                    })

        # 3. Past-due Dropping pending (Drop OTP not completed) — STRICTLY scoped to logged-in CCE
        overdue_drops = []
        if is_cce and sess_name:
            pd_sql = """
                SELECT pd.id, pd.customer_id, pd.reg_no, pd.customer_name, pd.branch, pd.drop_req_time,
                       pd.drop_status, pd.pickup_status, pd.type_of_request, pd.source,
                       COALESCE(NULLIF(TRIM(c.temp_assigned_cce), ''), c.cce_name, '') AS effective_cce
                FROM pickup_drop pd
                LEFT JOIN customers c ON c.id = pd.customer_id
                WHERE COALESCE(pd.booking_confirmation_status, '') != 'Cancelled'
                  AND LOWER(COALESCE(pd.type_of_request, 'pickup & drop')) != 'pickup only'
                  AND LOWER(COALESCE(pd.pickup_status, '')) LIKE '%done%'
                  AND LOWER(COALESCE(pd.drop_status, '')) NOT IN ('done', 'completed', 'delivered', 'cancelled', 'dropped / cancelled')
            """
            sess_name_low = sess_name.strip().lower()
            for pr in conn.execute(pd_sql).fetchall():
                eff_pd_cce = str(pr["effective_cce"] or "").strip()
                if not eff_pd_cce:
                    m_src_cce = re.search(r"\(([^)]+)\)", str(pr["source"] or ""))
                    if m_src_cce:
                        eff_pd_cce = m_src_cce.group(1).strip()
                if eff_pd_cce.lower() != sess_name_low:
                    continue
                d_iso = normalize_date_iso(pr["drop_req_time"] or "") or ""
                if d_iso and d_iso < today_iso:
                    overdue_drops.append({
                        "pd_id": pr["id"],
                        "customer_id": pr["customer_id"],
                        "reg_no": str(pr["reg_no"] or "").strip(),
                        "customer_name": str(pr["customer_name"] or "").strip(),
                        "cce_name": eff_pd_cce,
                        "branch": str(pr["branch"] or "").strip(),
                        "drop_req_time": str(pr["drop_req_time"] or "").strip(),
                    })
    return jsonify({
        "status": "success",
        "is_sunday_today": is_sun_today,
        "auto_closed_s604": rec_res["auto_closed"],
        "auto_reversed_s604": rec_res["auto_reversed"],
        "sunday_callbacks_shifted": rec_res.get("sunday_callbacks_shifted", 0),
        "pending_audit_count": pending_audit_cnt,
        "missed_3h": missed_3h,
        "reversed_s604": reversed_s604_notes,
        "overdue_drops": overdue_drops,
    })


@followup_bp.route("/api/followup/duplicate_vehicles_audit", methods=["GET", "POST"])
def api_duplicate_vehicles_audit():
    """
    Find ALL vehicles (by reg_no or frame_no) that currently have 2+ open/active customer cards
    (e.g. TN60AH8678 appearing twice under Appointment Fixed), and optionally safely merge/close
    the duplicate sibling card(s) keeping the P&D-linked (or newest appointment) row.
    """
    sess_role = str(session.get("user_role") or "").strip().lower()
    if sess_role not in ("admin", "super_admin"):
        return jsonify({"status": "error", "message": "Admin / Super Admin only"}), 403
    is_vo = str(session.get("access_mode") or "").strip().lower() == "view_only"
    auto_clean = (
        not is_vo
        and str(request.args.get("auto_clean") or (request.get_json(silent=True) or {}).get("auto_clean") or "").strip().lower()
        in ("1", "true", "yes")
    )
    actor = str(session.get("user_name") or "Admin").strip()
    init_db()
    closed_toks = ("service done", "dropped", "cancelled", "cancel", "blacklisted", "merged duplicate", "deferred - within 90 days", "skipped")
    groups = []
    merged_total = 0

    with db_session() as conn:
        pd_cids = {
            int(r["customer_id"])
            for r in conn.execute("SELECT DISTINCT customer_id FROM pickup_drop WHERE customer_id IS NOT NULL").fetchall()
        }
        rows = conn.execute(
            """
            SELECT id, reg_no, frame_no, customer_name, cce_name, branch, source,
                   current_status, appointment_date, resched_1_date, resched_2_date, updated_at
            FROM customers
            ORDER BY id ASC
            """
        ).fetchall()
        by_vk = {}
        for r in rows:
            st_l = str(r["current_status"] or "").strip().lower()
            if any(tok in st_l for tok in closed_toks):
                continue
            vk = clean_vehicle_id(r["reg_no"]).upper() or clean_vehicle_id(r["frame_no"]).upper()
            if not vk:
                continue
            by_vk.setdefault(vk, []).append(dict(r))

        for vk, items in sorted(by_vk.items()):
            if len(items) < 2:
                continue
            # Rank: P&D-linked row first, then active appointment row, then newest updated_at/id
            items.sort(key=lambda d: (
                1 if int(d["id"]) in pd_cids else 0,
                1 if any(t in str(d.get("current_status") or "").lower() for t in ("appointment", "reschedule", "re-entry")) else 0,
                str(d.get("updated_at") or ""),
                int(d["id"]),
            ), reverse=True)
            keep = items[0]
            dups = items[1:]
            closed_here = 0
            if auto_clean:
                closed_here = _close_duplicate_active_siblings(
                    conn, keep["id"], keep.get("reg_no", ""), keep.get("frame_no", ""),
                    actor=actor, reason="Duplicate Vehicle Audit Auto-Clean",
                )
                merged_total += closed_here
            groups.append({
                "vehicle_key": vk,
                "customer_name": keep.get("customer_name") or "",
                "keep_id": keep["id"],
                "keep_cce": keep.get("cce_name") or "",
                "keep_status": keep.get("current_status") or "",
                "keep_has_pd": int(keep["id"]) in pd_cids,
                "duplicates": [
                    {
                        "id": d["id"],
                        "cce_name": d.get("cce_name") or "",
                        "status": d.get("current_status") or "",
                        "source": d.get("source") or "",
                        "has_pd": int(d["id"]) in pd_cids,
                    }
                    for d in dups
                ],
                "closed_count": closed_here,
            })

    fmt = str(request.args.get("format") or "json").strip().lower()
    if fmt == "html":
        rows_html = "".join(
            f"<tr><td><b>{g['vehicle_key']}</b><br><small>{g['customer_name']}</small></td>"
            f"<td style='background:#dcfce7;'>#{g['keep_id']} | <b>{g['keep_cce']}</b><br>{g['keep_status']} {'<b>[P&D]</b>' if g['keep_has_pd'] else ''}</td>"
            f"<td style='background:#fee2e2;'>" + "<br>".join(
                f"#{d['id']} | <b>{d['cce_name']}</b> | {d['status']} ({d['source']}) {'<b>[HAS P&D]</b>' if d['has_pd'] else ''}"
                for d in g["duplicates"]
            ) + f"</td><td>{g['closed_count']}</td></tr>"
            for g in groups
        ) or "<tr><td colspan='4' style='text-align:center; padding:18px; color:#15803d; font-weight:700;'>✅ No duplicate active vehicle cards found!</td></tr>"
        clean_btn = "" if is_vo or not groups else "<a href='?format=html&auto_clean=1' onclick=\"return confirm('P&D இல்லாத பழைய duplicate கார்டுகளை மட்டும் Merged Duplicate (Closed) என மூடவா? (எந்த Row-உம் Delete ஆகாது)');\" style='display:inline-block;margin:8px 0;background:#15803d;color:#fff;padding:8px 14px;border-radius:6px;text-decoration:none;font-weight:700;'>🧹 Safely Close Duplicate Sibling Cards</a>"
        return (
            "<!doctype html><html><head><meta charset='utf-8'><title>Duplicate Active Vehicles Audit</title>"
            "<style>body{font-family:sans-serif;padding:16px;background:#f8fafc;}table{width:100%;border-collapse:collapse;font-size:12px;background:#fff;}th,td{border:1px solid #cbd5e1;padding:7px;vertical-align:top;}th{background:#1e3a8a;color:#fff;}</style></head><body>"
            f"<h2>Duplicate Active Vehicle Cards Audit</h2>"
            f"<p>Duplicate Vehicles Found: <b>{len(groups)}</b> | Merged/Closed Now: <b>{merged_total}</b></p>"
            f"{clean_btn}"
            "<table><thead><tr><th>Vehicle / Customer</th><th>KEEP (Master / P&amp;D)</th><th>Duplicate Sibling(s)</th><th>Closed</th></tr></thead>"
            f"<tbody>{rows_html}</tbody></table></body></html>"
        )
    return jsonify({
        "status": "success",
        "duplicate_vehicle_count": len(groups),
        "merged_closed_count": merged_total,
        "groups": groups,
    })


@followup_bp.route("/api/pickup_drop/mark_dispatched", methods=["POST"])
def api_pd_mark_dispatched():
    """Mark (or undo) a Pickup or Drop card as Tech Dispatched (Admin / Super Admin / Uploader only)."""
    if str(session.get("access_mode") or "").strip().lower() == "view_only":
        return jsonify({"status": "error", "message": "View-only access cannot update dispatch status."}), 403
    sess_role = str(session.get("user_role") or "").strip().lower().replace(" ", "_")
    if sess_role not in ("admin", "super_admin", "superadmin", "uploader"):
        return jsonify({"status": "error", "message": "Only Admin, Super Admin, or Uploader can mark dispatched!"}), 403
    data = request.get_json(silent=True) or {}
    cid = data.get("customer_id") or data.get("row_index")
    undo = bool(data.get("undo"))
    stage = str(data.get("stage") or "pickup").strip().lower()
    if stage not in ("pickup", "drop"):
        stage = "pickup"
    if not cid:
        return jsonify({"status": "error", "message": "Missing customer_id"}), 400
    init_db()
    actor = str(session.get("user_name") or data.get("actor_name") or sess_role.upper()).strip()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as conn:
        cust_row = conn.execute("SELECT * FROM customers WHERE id = ?", (int(cid),)).fetchone()
        if not cust_row:
            return jsonify({"status": "error", "message": "Customer not found"}), 404
        sess_dc = str(session.get("dealer_code") or "").strip().upper()
        cust_dc = str(cust_row["dealer_code"] or "").strip().upper() if "dealer_code" in cust_row.keys() else ""
        if sess_dc and cust_dc and cust_dc != sess_dc:
            return jsonify({"status": "error", "message": "Customer belongs to a different dealership."}), 403
        pd_row = get_existing_pickup_row(conn, cust_row)
        if not pd_row:
            return jsonify({"status": "error", "message": "Pickup & Drop record not found"}), 404
        col_at = "drop_duty_card_shared_at" if stage == "drop" else "duty_card_shared_at"
        col_by = "drop_duty_card_shared_by" if stage == "drop" else "duty_card_shared_by"
        if undo:
            conn.execute(
                f"UPDATE pickup_drop SET {col_at} = '', {col_by} = '', updated_at = ? WHERE id = ?",
                (now_str, pd_row["id"]),
            )
            return jsonify({
                "status": "success",
                "stage": stage,
                col_at: "",
                col_by: "",
                "duty_card_shared_at": "" if stage == "pickup" else (pd_row["duty_card_shared_at"] or ""),
                "duty_card_shared_by": "" if stage == "pickup" else (pd_row["duty_card_shared_by"] or ""),
                "drop_duty_card_shared_at": "" if stage == "drop" else (pd_row["drop_duty_card_shared_at"] or ""),
                "drop_duty_card_shared_by": "" if stage == "drop" else (pd_row["drop_duty_card_shared_by"] or ""),
            })
        conn.execute(
            f"UPDATE pickup_drop SET {col_at} = ?, {col_by} = ?, updated_at = ? WHERE id = ?",
            (now_str, actor, now_str, pd_row["id"]),
        )
        return jsonify({
            "status": "success",
            "stage": stage,
            col_at: now_str,
            col_by: actor,
            "duty_card_shared_at": now_str if stage == "pickup" else (pd_row["duty_card_shared_at"] or ""),
            "duty_card_shared_by": actor if stage == "pickup" else (pd_row["duty_card_shared_by"] or ""),
            "drop_duty_card_shared_at": now_str if stage == "drop" else (pd_row["drop_duty_card_shared_at"] or ""),
            "drop_duty_card_shared_by": actor if stage == "drop" else (pd_row["drop_duty_card_shared_by"] or ""),
        })


@followup_bp.route("/api/followup/overdue_appt_audit", methods=["GET", "POST"])
def api_followup_overdue_appt_audit():
    """Return all currently Overdue / Missed appointments with S604/Running-Repair diagnosis and optional auto-clean."""
    from db import classify_service_vehicle_entry
    init_db()
    today_iso = datetime.now().date().isoformat()
    auto_clean = str(request.args.get("auto_clean") or (request.get_json(silent=True) or {}).get("auto_clean") or "").strip().lower() in ("1", "true", "yes")
    is_vo = str(session.get("access_mode") or "").strip().lower() == "view_only"
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_name = str(session.get("user_name") or "").strip()
    if (request.method == "POST" or auto_clean) and sess_role not in ("admin", "super_admin"):
        return jsonify({"status": "error", "message": "Admin / Super Admin only for Auto-Heal!"}), 403
    if str(request.args.get("format") or "").strip().lower() == "html" and sess_role not in ("admin", "super_admin"):
        return jsonify({"status": "error", "message": "Admin / Super Admin only for Overdue S604 Audit!"}), 403
    cleaned_count = 0
    with db_session() as conn:
        audit_sql = """
            SELECT id, reg_no, frame_no, customer_name, mobile_1, model, branch,
                   cce_name, appointment_date, current_status, remarks, source,
                   last_service_date, actual_service_date, service_due_date, f1_date,
                   resched_1_date, resched_2_date, reentry_due_date, service_type
            FROM customers
            WHERE (LOWER(COALESCE(current_status, '')) LIKE '%appointment%'
                   OR LOWER(COALESCE(current_status, '')) LIKE '%reschedul%'
                   OR LOWER(COALESCE(current_status, '')) LIKE '%re-entry%'
                   OR LOWER(COALESCE(current_status, '')) LIKE '%awaiting s604%')
              AND LOWER(COALESCE(current_status, '')) NOT LIKE '%service done%'
              AND LOWER(COALESCE(current_status, '')) NOT LIKE '%dropped%'
              AND LOWER(COALESCE(current_status, '')) NOT LIKE '%cancel%'
        """
        audit_params = []
        if sess_role == "cce" and sess_name:
            audit_sql += " AND LOWER(TRIM(COALESCE(NULLIF(TRIM(temp_assigned_cce), ''), cce_name, ''))) = LOWER(TRIM(?))"
            audit_params.append(sess_name)
        audit_sql += " ORDER BY appointment_date ASC, id ASC"
        rows = conn.execute(audit_sql, audit_params).fetchall()
        rks = sorted({clean_vehicle_id(r["reg_no"]).upper() for r in rows if clean_vehicle_id(r["reg_no"])})
        fks = sorted({clean_vehicle_id(r["frame_no"]).upper() for r in rows if clean_vehicle_id(r["frame_no"])})
        sv_map = {}
        for idx_k in range(0, len(rks), 200):
            ch = rks[idx_k:idx_k + 200]
            ph = ",".join("?" for _ in ch)
            for svr in conn.execute(
                f"SELECT reg_no, frame_no, jc_no, job_card_date, service_type, jc_status FROM service_vehicles "
                f"WHERE COALESCE(is_pdi, 0) = 0 AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%' "
                f"AND REPLACE(UPPER(TRIM(COALESCE(reg_no, ''))), ' ', '') IN ({ph}) ORDER BY job_card_date DESC",
                ch,
            ).fetchall():
                k = clean_vehicle_id(svr["reg_no"]).upper()
                if k:
                    sv_map.setdefault(k, []).append(dict(svr))
        for idx_k in range(0, len(fks), 200):
            ch = fks[idx_k:idx_k + 200]
            ph = ",".join("?" for _ in ch)
            for svr in conn.execute(
                f"SELECT reg_no, frame_no, jc_no, job_card_date, service_type, jc_status FROM service_vehicles "
                f"WHERE COALESCE(is_pdi, 0) = 0 AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%' "
                f"AND REPLACE(UPPER(TRIM(COALESCE(frame_no, ''))), ' ', '') IN ({ph}) ORDER BY job_card_date DESC",
                ch,
            ).fetchall():
                k = clean_vehicle_id(svr["frame_no"]).upper()
                if k:
                    sv_map.setdefault(k, []).append(dict(svr))

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        overdue = []
        by_date = {}
        sunday_cnt = 0
        diag_counts = {}
        for r in rows:
            ad_iso = normalize_date_iso(r["resched_2_date"] or r["resched_1_date"] or r["reentry_due_date"] or r["appointment_date"] or "") or ""
            st_low = str(r["current_status"] or "").lower()
            is_await = "awaiting s604" in st_low
            if ad_iso and ad_iso >= today_iso and not is_await:
                continue
            is_sun = is_sunday_date(ad_iso) if ad_iso else False
            if is_sun:
                sunday_cnt += 1
            rk = clean_vehicle_id(r["reg_no"]).upper()
            fk = clean_vehicle_id(r["frame_no"]).upper()
            sv_hits = (sv_map.get(rk, []) if rk else []) + (sv_map.get(fk, []) if fk else [])
            sv_hits = sorted({(h.get("jc_no"), h.get("job_card_date")): h for h in sv_hits}.values(), key=lambda x: str(x.get("job_card_date") or ""), reverse=True)
            lat_sv = sv_hits[0] if sv_hits else {}
            lat_jc_iso = normalize_date_iso(lat_sv.get("job_card_date") or "") or ""
            lat_jc_cls = classify_service_vehicle_entry(lat_sv.get("service_type") or "") if lat_sv else {}
            lat_is_real = bool(lat_jc_cls.get("affects_last_service"))
            f1_iso = normalize_date_iso(r["f1_date"] or "") or ""
            lsd_iso = normalize_date_iso(r["last_service_date"] or "") or ""
            sdd_iso = normalize_date_iso(r["service_due_date"] or "") or ""

            # Determine exact diagnosis
            diag = "Missed / No S604 Found"
            can_heal_st = ""
            if lat_jc_iso and lat_is_real and (not sdd_iso or lat_jc_iso >= (parse_date_obj(sdd_iso) - timedelta(days=90)).isoformat()):
                if (not f1_iso) or (lat_jc_iso < f1_iso) or (ad_iso and lat_jc_iso < ad_iso and (not f1_iso or lat_jc_iso <= f1_iso)):
                    diag = "Service Done BEFORE Follow-up/Appt -> Move to Service Done Without Follow-up"
                    can_heal_st = "Service Done Without Follow-up"
                elif is_await or (ad_iso and lat_jc_iso <= ad_iso):
                    diag = "Early / Matching S604 Stuck in Awaiting/Overdue -> Move to Service Done"
                    can_heal_st = "Service Done"
            elif lat_jc_iso and not lat_is_real and ((not f1_iso or lat_jc_iso >= f1_iso) or (not ad_iso or lat_jc_iso >= ad_iso)):
                diag = f"Only {lat_jc_cls.get('label') or lat_sv.get('service_type')} Found (Paid/Free Service Still Pending)"
            elif is_await:
                diag = "Awaiting S604 (No Free/Paid JC in DB yet)"
            elif is_sun:
                diag = "Sunday Appointment Overdue"

            if auto_clean and can_heal_st and not is_vo and str(session.get("user_role") or "").lower() in ("super_admin", "admin"):
                _u = {
                    "current_status": can_heal_st,
                    "actual_service_date": lat_jc_iso,
                    "last_service_date": lat_jc_iso,
                    "last_service_type": lat_jc_cls.get("label") or str(lat_sv.get("service_type") or ""),
                    "updated_at": now_str,
                }
                if can_heal_st == "Service Done Without Follow-up":
                    for _bk in (
                        "f1_date", "f1_status", "f2_due", "f2_actual", "f2_status",
                        "f3_due", "f3_actual", "f3_status", "cb1_date", "cb1_actual", "cb1_status",
                        "cb2_date", "cb2_actual", "cb2_status", "cb3_date", "cb3_actual", "cb3_status",
                        "appointment_date", "appointment_through", "appointment_status",
                        "resched_1_date", "resched_1_status", "resched_2_date",
                        "reentry_due_date", "reentry_status",
                    ):
                        _u[_bk] = ""
                else:
                    _u["appointment_status"] = "Service Done"
                conn.execute(
                    f"UPDATE customers SET {', '.join(k + ' = ?' for k in _u.keys())} WHERE id = ?",
                    list(_u.values()) + [r["id"]],
                )
                cleaned_count += 1
                diag = f"AUTO-HEALED -> {can_heal_st}"

            diag_counts[diag] = diag_counts.get(diag, 0) + 1
            dkey = f"{ad_iso or 'No Date'}{' (SUNDAY)' if is_sun else ''}"
            by_date[dkey] = by_date.get(dkey, 0) + 1
            overdue.append({
                "id": r["id"],
                "reg_no": str(r["reg_no"] or "").strip(),
                "customer_name": str(r["customer_name"] or "").strip(),
                "mobile": str(r["mobile_1"] or "").strip(),
                "branch": str(r["branch"] or "").strip(),
                "cce_name": str(r["cce_name"] or "").strip(),
                "service_type": str(r["service_type"] or "").strip(),
                "service_due_date": sdd_iso,
                "f1_date": f1_iso,
                "last_service_date": lsd_iso,
                "appointment_date": ad_iso,
                "is_sunday": is_sun,
                "current_status": str(r["current_status"] or "").strip(),
                "latest_jc_no": str(lat_sv.get("jc_no") or "").strip(),
                "latest_jc_date": lat_jc_iso,
                "latest_jc_type": str(lat_jc_cls.get("label") or lat_sv.get("service_type") or "").strip(),
                "diagnosis": diag,
                "source": str(r["source"] or "").strip(),
                "remarks": str(r["remarks"] or "").strip(),
            })
    fmt = str(request.args.get("format") or "json").strip().lower()
    if fmt == "html":
        tr_html = "".join(
            f"<tr style='background:{'#dcfce7' if 'AUTO-HEALED' in x['diagnosis'] else ('#fee2e2' if 'Service Done' in x['diagnosis'] else ('#fef3c7' if x['is_sunday'] else '#fff'))};'>"
            f"<td>{x['reg_no']}<br><small>{x['customer_name']}</small></td>"
            f"<td>{x['cce_name']}<br><small>{x['branch']}</small></td>"
            f"<td>{x['service_type']}<br><small>Due: {x['service_due_date'] or '-'}</small></td>"
            f"<td>{x['f1_date'] or '-'}</td>"
            f"<td><b>{x['appointment_date'] or '-'}</b>{' (SUN)' if x['is_sunday'] else ''}</td>"
            f"<td>{x['last_service_date'] or '-'}</td>"
            f"<td>{x['latest_jc_no'] or '-'}<br><small>{x['latest_jc_date'] or '-'} ({x['latest_jc_type'] or '-'})</small></td>"
            f"<td>{x['current_status']}</td>"
            f"<td><b>{x['diagnosis']}</b></td></tr>"
            for x in overdue
        ) or "<tr><td colspan='9' style='text-align:center; padding:16px;'>Overdue / Missed Appointments ஏதும் இல்லை.</td></tr>"
        diag_html = "<br>".join(f"• <b>{k}</b>: {v}" for k, v in sorted(diag_counts.items(), key=lambda i: -i[1]))
        clean_btn = "" if is_vo else "<a href='?format=html&auto_clean=1' onclick=\"return confirm('S604 உள்ள Stuck/Overdue கார்டுகளை மட்டும் Auto-Heal செய்யவா?');\" style='display:inline-block;margin:8px 0;background:#15803d;color:#fff;padding:7px 14px;border-radius:6px;text-decoration:none;font-weight:700;'>🧹 Auto-Heal Stuck S604 Cards Now</a>"
        return (
            "<!doctype html><html><head><meta charset='utf-8'><title>Overdue / Missed Appointments Audit</title>"
            "<style>body{font-family:sans-serif;padding:16px;background:#f8fafc;}table{width:100%;border-collapse:collapse;font-size:11.5px;background:#fff;}th,td{border:1px solid #cbd5e1;padding:6px;vertical-align:top;}th{background:#b45309;color:#fff;}</style></head><body>"
            f"<h2>Overdue / Missed &amp; Awaiting S604 Audit (Before {today_iso})</h2>"
            f"<p>Total: <b>{len(overdue)}</b> | Sunday: <b>{sunday_cnt}</b> | Auto-Healed: <b>{cleaned_count}</b><br>{diag_html or '-'}</p>"
            f"{clean_btn}"
            "<table><thead><tr><th>Reg / Customer</th><th>CCE / Branch</th><th>Type / Due</th><th>F1 Start</th><th>Appt Date</th><th>Last Svc</th><th>Latest S604 JC</th><th>Current Status</th><th>Diagnosis</th></tr></thead>"
            f"<tbody>{tr_html}</tbody></table></body></html>"
        )
    return jsonify({"status": "success", "total": len(overdue), "sunday_count": sunday_cnt, "auto_healed": cleaned_count, "by_date": by_date, "diagnosis_counts": diag_counts, "rows": overdue})


@followup_bp.route("/api/amc/expired_discount_audit", methods=["GET"])
def api_amc_expired_discount_audit():
    """Verify TVS vehicles that received AMC/discounts after valid_till expiry or on 4th+ paid visit."""
    role = str(session.get("user_role") or "").strip().lower().replace(" ", "_")
    if role not in ("admin", "super_admin", "superadmin"):
        return jsonify({"status": "error", "message": "Only Admin / Super Admin can view AMC Expired Discount Audit!"}), 403
    fmt = str(request.args.get("format") or "json").strip().lower()
    init_db()
    with db_session() as conn:
        amc_rows = conn.execute(
            """
            SELECT frame_no, customer_name, contact_no, model_desc, amc_description,
                   amc_invoice_no, amc_invoice_date, valid_from, valid_till,
                   entitled_services, dms_availed, paid_availed_since_amc, branch
            FROM amc_contracts
            WHERE TRIM(COALESCE(frame_no, '')) != ''
            ORDER BY valid_till ASC
            """
        ).fetchall()
        amc_by_frame = {}
        for r in amc_rows:
            fn = clean_vehicle_id(r["frame_no"]).upper()
            if not fn:
                continue
            prev = amc_by_frame.get(fn)
            vt = normalize_date_iso(r["valid_till"]) or ""
            if not prev or vt >= prev["valid_till"]:
                amc_by_frame[fn] = {
                    "frame_no": fn,
                    "customer_name": str(r["customer_name"] or "").strip(),
                    "contact_no": str(r["contact_no"] or "").strip(),
                    "model_desc": str(r["model_desc"] or "").strip(),
                    "amc_description": str(r["amc_description"] or "").strip(),
                    "amc_invoice_no": str(r["amc_invoice_no"] or "").strip(),
                    "amc_invoice_date": normalize_date_iso(r["amc_invoice_date"]) or "",
                    "valid_from": normalize_date_iso(r["valid_from"]) or normalize_date_iso(r["amc_invoice_date"]) or "",
                    "valid_till": vt,
                    "entitled_services": int(r["entitled_services"] or 0),
                    "branch": str(r["branch"] or "").strip(),
                }

        frames = list(amc_by_frame.keys())
        visits_by_frame = {}
        for i in range(0, len(frames), 400):
            chunk = frames[i:i + 400]
            ph = ",".join("?" for _ in chunk)
            sv_rows = conn.execute(
                f"""
                SELECT reg_no, frame_no, jc_no, job_card_date, delivery_date, service_type,
                       advisor_name, branch, is_amc, invoiced_parts, invoiced_labour,
                       parts_discount, labour_disc, header_disc, total_bill
                FROM service_vehicles
                WHERE COALESCE(is_pdi, 0) = 0
                  AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
                  AND UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) IN ({ph})
                ORDER BY job_card_date ASC, id ASC
                """,
                chunk,
            ).fetchall()
            for sv in sv_rows:
                fn = clean_vehicle_id(sv["frame_no"]).upper()
                if fn:
                    visits_by_frame.setdefault(fn, []).append(dict(sv))

    today_iso = datetime.now().date().isoformat()
    total_amc = len(amc_by_frame)
    expired_amc_count = sum(1 for a in amc_by_frame.values() if a["valid_till"] and a["valid_till"] < today_iso)
    flagged = []
    for fn, a in amc_by_frame.items():
        vf = a["valid_from"] or a["amc_invoice_date"]
        vt = a["valid_till"]
        ent = a["entitled_services"] or 3
        vlist = visits_by_frame.get(fn) or []
        paid_idx = 0
        for sv in vlist:
            vdt = normalize_date_iso(sv.get("delivery_date") or sv.get("job_card_date") or "") or ""
            if not vdt or (vf and vdt < vf):
                continue
            st_low = str(sv.get("service_type") or "").lower()
            is_paid_like = ("free" not in st_low) and ("pdi" not in st_low)
            if is_paid_like:
                paid_idx += 1
            is_after_expiry = bool(vt and vdt > vt)
            is_over_quota = bool(paid_idx > ent)
            if not (is_after_expiry or is_over_quota):
                continue
            p_disc = round(float(sv.get("parts_discount") or 0), 2)
            l_disc = round(float(sv.get("labour_disc") or 0), 2)
            h_disc = round(float(sv.get("header_disc") or 0), 2)
            tot_disc = round(p_disc + l_disc + h_disc, 2)
            is_amc_flag = str(sv.get("is_amc") or "").strip()
            has_disc = tot_disc > 0 or is_amc_flag.lower() in ("yes", "y", "1", "true")
            reasons = []
            if is_after_expiry:
                reasons.append("After Valid Till")
            if is_over_quota:
                reasons.append(f"Visit #{paid_idx} (> {ent})")
            flagged.append({
                "reg_no": str(sv.get("reg_no") or "").strip(),
                "frame_no": fn,
                "customer_name": a["customer_name"],
                "contact_no": a["contact_no"],
                "model": a["model_desc"],
                "amc_description": a["amc_description"],
                "valid_from": vf,
                "valid_till": vt,
                "entitled_services": ent,
                "paid_visit_no": paid_idx,
                "visit_date": vdt,
                "jc_no": str(sv.get("jc_no") or "").strip(),
                "service_type": str(sv.get("service_type") or "").strip(),
                "advisor_name": str(sv.get("advisor_name") or "").strip(),
                "branch": str(sv.get("branch") or a["branch"] or "").strip(),
                "is_amc_flag": is_amc_flag,
                "parts_discount": p_disc,
                "labour_disc": l_disc,
                "header_disc": h_disc,
                "total_discount": tot_disc,
                "total_bill": round(float(sv.get("total_bill") or 0), 2),
                "has_discount_or_amc_flag": has_disc,
                "reason": " + ".join(reasons),
            })

    from db import get_active_dealer_code
    with_disc_only = [x for x in flagged if x["has_discount_or_amc_flag"]]
    summary = {
        "dealer_code": get_active_dealer_code(),
        "total_amc_contracts": total_amc,
        "expired_amc_contracts": expired_amc_count,
        "total_after_expiry_or_4th_plus_visits": len(flagged),
        "discount_or_amc_flagged_count": len(with_disc_only),
        "total_discount_amount": round(sum(x["total_discount"] for x in with_disc_only), 2),
    }

    if fmt == "csv":
        import csv as _csv
        import io as _io
        from flask import Response
        buf = _io.StringIO()
        cols = [
            "reg_no", "frame_no", "customer_name", "contact_no", "model",
            "amc_description", "valid_from", "valid_till", "entitled_services",
            "paid_visit_no", "visit_date", "jc_no", "service_type", "advisor_name",
            "branch", "is_amc_flag", "parts_discount", "labour_disc", "header_disc",
            "total_discount", "total_bill", "has_discount_or_amc_flag", "reason",
        ]
        w = _csv.DictWriter(buf, fieldnames=cols)
        w.writeheader()
        for row in flagged:
            w.writerow(row)
        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename=amc_expired_discount_audit_{summary['dealer_code']}.csv"},
        )

    if fmt == "html":
        rows_html = "".join(
            f"<tr style='background:{'#fef2f2' if r['total_discount'] > 0 else '#fff'};'>"
            f"<td>{r['reg_no']}</td><td>{r['frame_no']}</td><td>{r['customer_name']}</td>"
            f"<td>{r['valid_from']}</td><td><b>{r['valid_till']}</b></td>"
            f"<td style='text-align:center;'>{r['paid_visit_no']} / {r['entitled_services']}</td>"
            f"<td>{r['visit_date']}</td><td>{r['jc_no']}</td><td>{r['advisor_name']}</td>"
            f"<td>{r['is_amc_flag'] or '-'}</td>"
            f"<td style='text-align:right;'>₹{r['parts_discount']:.2f}</td>"
            f"<td style='text-align:right;'>₹{r['labour_disc']:.2f}</td>"
            f"<td style='text-align:right;'>₹{r['header_disc']:.2f}</td>"
            f"<td style='text-align:right;'><b>₹{r['total_discount']:.2f}</b></td>"
            f"<td>{r['reason']}</td></tr>"
            for r in flagged
        ) or "<tr><td colspan='15' style='text-align:center; padding:16px;'>AMC முடிந்த பிறகு அல்லது 4வது+ சர்வீஸில் எந்த வண்டியும் கண்டறியப்படவில்லை.</td></tr>"
        html = (
            "<!doctype html><html><head><meta charset='utf-8'><title>AMC Expired Discount Audit</title>"
            "<style>body{font-family:sans-serif;padding:16px;background:#f8fafc;}table{width:100%;border-collapse:collapse;font-size:12px;background:#fff;}th,td{border:1px solid #cbd5e1;padding:6px;}th{background:#0f766e;color:#fff;position:sticky;top:0;}</style></head><body>"
            f"<h2>AMC Expired / 4th+ Visit Discount Audit ({summary['dealer_code']})</h2>"
            f"<p>Total AMC Contracts: <b>{summary['total_amc_contracts']}</b> | Expired (Valid Till &lt; Today): <b>{summary['expired_amc_contracts']}</b> | "
            f"After-Expiry / 4th+ Visits: <b>{summary['total_after_expiry_or_4th_plus_visits']}</b> | "
            f"With Discount / AMC Flag: <b>{summary['discount_or_amc_flagged_count']}</b> | "
            f"Total Discount: <b>₹{summary['total_discount_amount']:.2f}</b> &nbsp; "
            "<a href='?format=csv' style='background:#1d4ed8;color:#fff;padding:6px 12px;text-decoration:none;border-radius:6px;'>⬇ Download Excel CSV</a></p>"
            "<table><thead><tr><th>Reg No</th><th>Frame No</th><th>Customer</th><th>Valid From</th><th>Valid Till</th><th>Visit# / Entitled</th><th>Visit Date</th><th>JC No</th><th>Advisor</th><th>is_amc</th><th>Parts Disc</th><th>Labour Disc</th><th>Header Disc</th><th>Total Disc</th><th>Reason</th></tr></thead>"
            f"<tbody>{rows_html}</tbody></table></body></html>"
        )
        return html

    return jsonify({"status": "success", "summary": summary, "discount_flagged": with_disc_only, "all_rows": flagged})


@followup_bp.route("/api/reports/cce_same_day_appt_jc_audit", methods=["GET"])
def api_reports_cce_same_day_appt_jc_audit():
    """
    Special Audit Report:
    Detects vehicles where a CCE created an Appointment on Day D (even booked for tomorrow/future)
    and the vehicle's Job Card / Service Done happened on the SAME Day D, along with exact time gap.
    """
    role = str(session.get("user_role") or "").strip().lower().replace(" ", "_")
    if role not in ("admin", "super_admin", "superadmin"):
        return jsonify({"status": "error", "message": "Only Admin / Super Admin can view this audit report!"}), 403
    today_s = today_ist_date().strftime("%Y-%m-%d")
    from_date = normalize_date_iso(str(request.args.get("from_date") or "").strip()) or today_s
    to_date = normalize_date_iso(str(request.args.get("to_date") or "").strip()) or today_s
    staff_filt = str(request.args.get("staff_name") or "").strip().lower()
    branch_filt = normalize_branch_label(str(request.args.get("branch") or "").strip())

    init_db()
    with db_session() as conn:
        logs = conn.execute(
            """
            SELECT fal.customer_id, fal.cce_name, fal.to_stage, fal.appointment_date,
                   fal.event_timestamp, fal.event_date, fal.action_type,
                   c.customer_name, c.reg_no, c.frame_no, c.model, c.service_type,
                   c.branch, c.current_status, c.actual_service_date, c.appointment_date AS cust_appt_date
            FROM followup_activity_logs fal
            JOIN customers c ON c.id = fal.customer_id
            WHERE fal.event_date >= ? AND fal.event_date <= ?
              AND (LOWER(COALESCE(fal.to_stage, '')) LIKE '%appointment%' OR TRIM(COALESCE(fal.appointment_date, '')) != '')
              AND LOWER(COALESCE(fal.actor_role, '')) NOT IN ('system', 'super_admin')
              AND LOWER(COALESCE(fal.action_type, '')) NOT IN ('service_done_sync', 'super_admin_status_override', 'hold_90d_auto_sync')
            ORDER BY fal.event_timestamp ASC, fal.id ASC
            """,
            (from_date, to_date),
        ).fetchall()

        first_appt_by_cust_day = {}
        for r in logs:
            cid = r["customer_id"]
            ev_d = str(r["event_date"] or "").strip()
            act_l = str(r["action_type"] or "").strip().lower()
            if not cid or not ev_d or "resched" in act_l:
                continue
            key = (cid, ev_d)
            if key not in first_appt_by_cust_day:
                first_appt_by_cust_day[key] = dict(r)

        # Verify true FIRST-EVER appointment creation date per customer (exclude earlier-day appts rescheduled today)
        true_first_date_by_cid = {}
        cand_cids = sorted({cid for cid, _ in first_appt_by_cust_day.keys()})
        for i in range(0, len(cand_cids), 250):
            chunk = cand_cids[i:i + 250]
            ph = ",".join("?" for _ in chunk)
            for fr in conn.execute(
                f"""
                SELECT customer_id, MIN(event_date) AS first_ev_date
                FROM followup_activity_logs
                WHERE customer_id IN ({ph})
                  AND (LOWER(COALESCE(to_stage, '')) LIKE '%appointment%' OR TRIM(COALESCE(appointment_date, '')) != '')
                  AND LOWER(COALESCE(actor_role, '')) NOT IN ('system', 'super_admin')
                  AND LOWER(COALESCE(action_type, '')) NOT IN ('service_done_sync', 'super_admin_status_override', 'hold_90d_auto_sync')
                  AND LOWER(COALESCE(action_type, '')) NOT LIKE '%resched%'
                GROUP BY customer_id
                """,
                chunk,
            ).fetchall():
                true_first_date_by_cid[fr["customer_id"]] = str(fr["first_ev_date"] or "").strip()

        first_appt_by_cust_day = {
            (cid, ev_d): info
            for (cid, ev_d), info in first_appt_by_cust_day.items()
            if true_first_date_by_cid.get(cid, ev_d) == ev_d
        }

        sv_by_key = {}
        if first_appt_by_cust_day:
            for svr in conn.execute(
                """
                SELECT reg_no, frame_no, jc_no, job_card_date, veh_in_time, advisor_name, resolved_branch, branch, jc_status
                FROM service_vehicles
                WHERE job_card_date >= ? AND job_card_date <= ?
                  AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
                ORDER BY job_card_date DESC, id DESC
                """,
                (from_date, to_date),
            ).fetchall():
                jc_iso = normalize_date_iso(svr["job_card_date"])
                if not jc_iso:
                    continue
                for vk in (clean_vehicle_id(svr["reg_no"]).lower(), clean_vehicle_id(svr["frame_no"]).lower()):
                    if vk:
                        sv_by_key.setdefault((vk, jc_iso), []).append(dict(svr))

        details = []
        cce_summary = {}
        for (cid, ev_d), info in first_appt_by_cust_day.items():
            cce_nm = str(info.get("cce_name") or "").strip() or "Unassigned"
            br_nm = normalize_branch_label(info.get("branch") or "") or str(info.get("branch") or "").strip()
            if staff_filt and cce_nm.lower() != staff_filt:
                continue
            rk = clean_vehicle_id(info.get("reg_no")).lower()
            fk = clean_vehicle_id(info.get("frame_no")).lower()
            sv_matches = (sv_by_key.get((rk, ev_d), []) if rk else []) or (sv_by_key.get((fk, ev_d), []) if fk else [])
            sv_pick = sv_matches[0] if sv_matches else None

            act_sd_iso = normalize_date_iso(info.get("actual_service_date"))
            is_same_day_jc = bool(sv_pick) or (act_sd_iso == ev_d and "service done" in str(info.get("current_status") or "").lower())
            if not is_same_day_jc:
                continue

            eff_br = normalize_branch_label((sv_pick or {}).get("resolved_branch") or (sv_pick or {}).get("branch") or br_nm) or br_nm
            if branch_filt and eff_br.lower() != branch_filt.lower():
                continue

            appt_ts_raw = str(info.get("event_timestamp") or ev_d).strip()
            appt_dt = parse_dt_flexible(appt_ts_raw)
            jc_raw_dt = str((sv_pick or {}).get("veh_in_time") or (sv_pick or {}).get("job_card_date") or act_sd_iso or ev_d).strip()
            has_exact_jc_time = ":" in jc_raw_dt
            jc_dt = parse_dt_flexible(jc_raw_dt) if has_exact_jc_time else None

            diff_mins = None
            diff_label = "Same Date (No JC Time)"
            risk_level = "same_day"
            if appt_dt and jc_dt:
                diff_mins = int(round((jc_dt - appt_dt).total_seconds() / 60.0))
                if diff_mins < 0:
                    diff_label = f"⚠️ {abs(diff_mins)}m BEFORE Appt (JC First)"
                    risk_level = "jc_before_appt"
                elif diff_mins <= 60:
                    diff_label = f"🚨 +{diff_mins} mins after Appt"
                    risk_level = "within_60m"
                else:
                    diff_label = f"+{diff_mins // 60}h {diff_mins % 60}m"

            booked_raw = str(info.get("appointment_date") or info.get("cust_appt_date") or "").strip()
            booked_iso = normalize_date_iso(booked_raw)
            is_future_booked = bool(booked_iso and booked_iso > ev_d)

            details.append({
                "customer_id": cid,
                "cce_name": cce_nm,
                "branch": eff_br,
                "reg_no": info.get("reg_no") or info.get("frame_no") or "-",
                "customer_name": info.get("customer_name") or "-",
                "model": info.get("model") or "-",
                "service_type": info.get("service_type") or "-",
                "appt_created_date": ev_d,
                "appt_created_time": appt_dt.strftime("%d-%m-%Y %I:%M %p") if appt_dt else appt_ts_raw,
                "booked_appt_date": booked_raw or "-",
                "is_future_booked": is_future_booked,
                "jc_no": (sv_pick or {}).get("jc_no") or "-",
                "jc_time": jc_dt.strftime("%d-%m-%Y %I:%M %p") if (jc_dt and (jc_dt.hour or jc_dt.minute)) else jc_raw_dt,
                "advisor_name": (sv_pick or {}).get("advisor_name") or "-",
                "diff_mins": diff_mins,
                "diff_label": diff_label,
                "risk_level": risk_level,
            })

            s_ent = cce_summary.setdefault(cce_nm, {
                "cce_name": cce_nm,
                "total_same_day": 0,
                "future_booked_arrived_today": 0,
                "jc_before_appt": 0,
                "appt_before_jc": 0,
                "within_60m": 0,
            })
            s_ent["total_same_day"] += 1
            if is_future_booked:
                s_ent["future_booked_arrived_today"] += 1
            if risk_level == "jc_before_appt":
                s_ent["jc_before_appt"] += 1
            else:
                if diff_mins is not None and diff_mins >= 0:
                    s_ent["appt_before_jc"] += 1
                if risk_level == "within_60m":
                    s_ent["within_60m"] += 1

    details.sort(key=lambda x: (x["diff_mins"] if x["diff_mins"] is not None else 999999, x["cce_name"]))
    summary_rows = sorted(cce_summary.values(), key=lambda x: (-x["total_same_day"], x["cce_name"]))
    return jsonify({
        "status": "success",
        "from_date": from_date,
        "to_date": to_date,
        "total": len(details),
        "summary": summary_rows,
        "details": details,
    })






