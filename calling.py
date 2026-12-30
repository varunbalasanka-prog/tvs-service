from datetime import datetime, timedelta
import re
from flask import Blueprint, jsonify, render_template, request, session

from db import (
    ALL_TIME_SLOTS,
    BRANCH_LOCATIONS,
    apply_wrong_numbers_from_followup,
    auto_pick_technician_pair,
    build_normalized_phone_list,
    calculate_distance_charge,
    clean_mobile_str,
    clean_vehicle_id,
    compute_earliest_drop_dt,
    compute_next_working_day_10am,
    create_cce_overtake_alert,
    customer_row_to_sheet_dict,
    db_session,
    detect_request_device_type,
    evaluate_call_timing_and_classify,
    extract_customer_mobiles,
    extract_date_and_slot_12h,
    find_sibling_customer_with_active_appointment,
    format_commitment_window,
    format_date_iso,
    format_time_12h,
    generate_4digit_otp,
    get_booked_slots_for_date,
    get_cce_mobile_mapping,
    get_dynamic_super_admin_whatsapp,
    get_customer_by_ref,
    get_pd_charge_config,
    get_phone_statuses_and_wrong_registry,
    record_card_open_event,
    record_per_number_call_status,
    haversine_km,
    init_db,
    is_sunday_date,
    is_valid_location_link,
    issue_customer_booking_link,
    log_followup_transition,
    normalize_date_iso,
    parse_date_obj,
    parse_dt_flexible,
    pd_slot_transaction,
    reject_with_misuse_log,
    validate_customer_booking_link,
    validate_pd_schedule_slots,
    round_charge_clean,
    round_km_half_up,
    sanitize_4digit_otp,
    skip_sunday_date,
    sync_mobile_across_all_tables,
    sync_pickup_drop_row,
    unblock_wrong_number_entry,
    validate_future_horizon,
    validate_not_backdated,
    check_card_mutable,
    check_cce_card_ownership,
)

calling_bp = Blueprint("calling_bp", __name__)


@calling_bp.route("/api/pickup_drop/calculate_charge", methods=["POST"])
def api_calculate_pd_charge():
    data = request.get_json() or {}
    from db import get_dealer_branch_locations
    locs_map = get_dealer_branch_locations()
    first_br_info = next(iter(locs_map.values()), BRANCH_LOCATIONS["Rathinam Nagar"])
    branch = str(data.get("branch") or first_br_info.get("name") or "Rathinam Nagar").strip()
    vehicle_condition = str(data.get("vehicle_condition", "Running Condition")).strip()
    type_of_request = str(data.get("type_of_request", "Pickup & Drop")).strip()
    same_as_pickup = bool(data.get("same_as_pickup", True))

    p_lat = data.get("pickup_lat")
    p_lng = data.get("pickup_lng")
    d_lat = data.get("drop_lat")
    d_lng = data.get("drop_lng")

    br_info = locs_map.get(branch, first_br_info)
    br_lat, br_lng = br_info["lat"], br_info["lng"]

    init_db()
    cfg = get_pd_charge_config()

    pickup_km = 0
    drop_km = 0
    pickup_charge = 0
    drop_charge = 0

    if p_lat not in (None, "") and p_lng not in (None, ""):
        raw_p_km = haversine_km(br_lat, br_lng, float(p_lat), float(p_lng))
        pickup_km = round_km_half_up(raw_p_km)
        if type_of_request in ["Pickup Only", "Pickup & Drop"]:
            pickup_charge = calculate_distance_charge(pickup_km, vehicle_condition, cfg)

    if type_of_request == "Pickup & Drop":
        if same_as_pickup:
            drop_km = pickup_km
            drop_charge = calculate_distance_charge(drop_km, "Running Condition", cfg)
        elif d_lat not in (None, "") and d_lng not in (None, ""):
            raw_d_km = haversine_km(br_lat, br_lng, float(d_lat), float(d_lng))
            drop_km = round_km_half_up(raw_d_km)
            drop_charge = calculate_distance_charge(drop_km, "Running Condition", cfg)
        elif pickup_km > 0:
            drop_km = pickup_km
            drop_charge = calculate_distance_charge(drop_km, "Running Condition", cfg)
    elif type_of_request == "Drop Only":
        if d_lat not in (None, "") and d_lng not in (None, ""):
            raw_d_km = haversine_km(br_lat, br_lng, float(d_lat), float(d_lng))
            drop_km = round_km_half_up(raw_d_km)
            drop_charge = calculate_distance_charge(drop_km, "Running Condition", cfg)
        elif p_lat not in (None, "") and p_lng not in (None, ""):
            drop_km = pickup_km
            drop_charge = calculate_distance_charge(drop_km, "Running Condition", cfg)

    total_charge = round_charge_clean(pickup_charge + drop_charge)
    return jsonify({
        "status": "success",
        "branch": branch,
        "pickup_km": pickup_km,
        "drop_km": drop_km,
        "pickup_charge": pickup_charge,
        "drop_charge": drop_charge,
        "total_charge": total_charge,
    })


@calling_bp.route("/api/pickup_drop/booked_slots", methods=["GET"])
def api_booked_slots():
    target_date = request.args.get("date", "").strip()
    branch_filter = request.args.get("branch", "").strip()
    excl_raw = request.args.get("exclude_row_index", "").strip()
    excl_cid = int(excl_raw) if excl_raw.isdigit() else None
    for_pd = str(request.args.get("for_pd", "1")).strip().lower() not in ("0", "false", "no")
    if not target_date:
        return jsonify({"status": "error", "message": "Date is required!"}), 400

    init_db()
    try:
        from db import filter_sunday_slots, get_dealer_sunday_policy, sunday_policy_message
        is_sun = is_sunday_date(target_date)
        with db_session() as conn:
            if excl_cid:
                cust_ex = get_customer_by_ref(conn, excl_cid)
                excl_cid = cust_ex["id"] if cust_ex else excl_cid
            sun_pol = get_dealer_sunday_policy(conn=conn)
            # Only Pickup & Drop enforces exclusive 1-vehicle-per-slot lock; walk-in allows multiple vehicles.
            booked = get_booked_slots_for_date(conn, target_date, branch_filter, exclude_customer_id=excl_cid) if for_pd else []
            booked_set = set(booked)
            if is_sun:
                sun_allowed = filter_sunday_slots(ALL_TIME_SLOTS, sun_pol, for_pd=for_pd)
                avail = [s for s in sun_allowed if s not in booked_set]
                sun_blocked = (sun_pol["mode"] == "closed") or (for_pd and not sun_pol["pd_allowed"])
                sun_msg = sunday_policy_message(sun_pol, for_pd=for_pd)
            else:
                avail = [s for s in ALL_TIME_SLOTS if s not in booked_set]
                sun_blocked = False
                sun_msg = ""
        return jsonify({
            "status": "success",
            "date": normalize_date_iso(target_date),
            "branch": branch_filter,
            "for_pd": bool(for_pd),
            "is_sunday": is_sun,
            "sunday_blocked": bool(sun_blocked),
            "sunday_policy": sun_pol,
            "message": sun_msg,
            "booked_slots": booked,
            "booked_pickup_slots": booked,
            "booked_drop_slots": booked,
            "booked_count": len(booked),
            "available_count": len(avail),
            "available_slots": avail,
            "all_slots": ALL_TIME_SLOTS,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@calling_bp.route("/api/scheduling/validate_slot", methods=["POST"])
def api_scheduling_validate_slot():
    """Single shared endpoint to validate Sunday block & slot availability across all flows."""
    data = request.get_json(silent=True) or {}
    branch = str(data.get("branch") or "").strip()
    p_req = str(data.get("pickup_required") or "Yes").strip().lower() in ("yes", "true", "1", "ஆம்")
    req_type = str(data.get("type_of_request") or "Pickup & Drop").strip()
    p_date = str(data.get("pickup_date") or "").strip()
    p_time = str(data.get("pickup_time") or "").strip()
    d_date = str(data.get("drop_date") or "").strip()
    d_time = str(data.get("drop_time") or "").strip()
    a_date = str(data.get("appt_date") or "").strip()
    a_time = str(data.get("appt_time") or "").strip()
    excl_raw = str(data.get("exclude_row_index") or "").strip()
    excl_cid = int(excl_raw) if excl_raw.isdigit() else None
    init_db()
    with db_session() as conn:
        if excl_cid:
            cex = get_customer_by_ref(conn, excl_cid)
            excl_cid = cex["id"] if cex else excl_cid
        ok, msg, code = validate_pd_schedule_slots(
            conn,
            branch=branch,
            pickup_date=p_date,
            pickup_time=p_time,
            drop_date=d_date,
            drop_time=d_time,
            appt_date=a_date,
            appt_time=a_time,
            pickup_required=p_req,
            type_of_request=req_type,
            exclude_customer_id=excl_cid,
        )
    if not ok:
        return jsonify({"status": "error", "valid": False, "message": msg}), code
    return jsonify({"status": "success", "valid": True})


@calling_bp.route("/calling/<int:row_index>", methods=["GET"])
def calling_page(row_index):
    return render_template("calling.html", row_index=row_index)


@calling_bp.route("/booking/<int:row_index>", methods=["GET", "POST"])
def public_online_booking(row_index):
    init_db()
    token = str(request.args.get("t") or request.form.get("token") or "").strip()
    with db_session() as conn:
        cust_row = get_customer_by_ref(conn, row_index)
        is_valid, expired_msg = validate_customer_booking_link(conn, cust_row, token=token)
        if not is_valid:
            return (
                f"<!DOCTYPE html><html lang='ta'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1.0'>"
                f"<title>Link Expired</title></head><body style='font-family:sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;background:#f8fafc;margin:0;padding:20px;'>"
                f"<div style='background:#fff;border:1px solid #fecaca;border-top:5px solid #dc2626;border-radius:12px;max-width:420px;width:100%;padding:28px;text-align:center;box-shadow:0 10px 25px rgba(0,0,0,0.08);'>"
                f"<div style='font-size:40px;margin-bottom:10px;'>⏳</div>"
                f"<h2 style='color:#991b1b;margin:0 0 10px;font-size:20px;'>{expired_msg}</h2>"
                f"<p style='color:#475569;font-size:14px;margin:0;'>தயவுசெய்து எங்கள் சேவை மையத்தைத் தொடர்பு கொண்டு புதிய புக்கிங் லிங்க் பெறவும்.</p>"
                f"</div></body></html>",
                410,
            )

        cce_mob_map = get_cce_mobile_mapping(conn)
        cust_data = customer_row_to_sheet_dict(cust_row, cce_mobile_map=cce_mob_map)
        cce_name = str(cust_data.get("CCE Name") or "").strip()
        cce_mobile = str(cust_data.get("CCE Mobile") or cce_mob_map.get(cce_name.lower(), "") or get_dynamic_super_admin_whatsapp(conn)).strip()
        cust_data["CCE Mobile"] = cce_mobile

        mobiles = extract_customer_mobiles(cust_data)
        from db import get_dealer_sunday_policy
        _ob_sun = get_dealer_sunday_policy(conn=conn)
        _tom = (datetime.now() + timedelta(days=1)).date()
        min_date = (skip_sunday_date(_tom) if _ob_sun["mode"] == "closed" else _tom).strftime("%Y-%m-%d")

        appt_date_existing = str(cust_data.get("Appointment Date") or "").strip()
        cur_status_existing = str(cust_data.get("Current Status") or "").strip()

        if request.method == "GET" and appt_date_existing and "appointment fixed" in cur_status_existing.lower():
            existing_pd = conn.execute(
                "SELECT booking_confirmation_status, pickup_location FROM pickup_drop WHERE customer_id = ? ORDER BY id DESC LIMIT 1",
                (cust_row["id"],),
            ).fetchone()
            return render_template(
                "booking_success.html",
                already_booked=True,
                confirmed_date=appt_date_existing,
                cust=cust_data,
                cce_mobile=cce_mobile,
                is_pickup_drop=bool(existing_pd),
                location_selected=bool(existing_pd and str(existing_pd["pickup_location"] or "").strip()),
            )

        if request.method == "POST":
            # Prevent double-booking when a sibling duplicate row for the same vehicle already holds an active appointment!
            _sib_ob = find_sibling_customer_with_active_appointment(
                conn,
                cust_row["reg_no"],
                cust_row["frame_no"],
                exclude_customer_id=cust_row["id"],
            )
            if _sib_ob:
                _sib_dt = str(_sib_ob.get("appointment_date") or _sib_ob.get("resched_1_date") or "").strip()
                return render_template(
                    "online_booking.html",
                    cust=cust_data,
                    mobiles=mobiles,
                    cce_mobile=cce_mobile,
                    min_date=min_date,
                    error_msg=(
                        f"இந்த வாகனத்திற்கு ஏற்கனவே ஒரு சர்வீஸ் அப்பாயின்ட்மென்ட் பதிவு உள்ளது"
                        f"{(' (' + _sib_dt + ')') if _sib_dt else ''}. "
                        f"மாற்றம் தேவைப்பட்டால் {cce_mobile} எண்ணைத் தொடர்பு கொள்ளவும்."
                    ),
                )
            selected_branch = request.form.get("branch", "").strip()
            pickup_req = request.form.get("pickup_required", "இல்லை").strip()
            type_of_request = request.form.get("type_of_request", "").strip()
            vehicle_condition = request.form.get("vehicle_condition", "Running Condition").strip()
            new_mobile = request.form.get("new_mobile", "").strip()
            cust_address = request.form.get("customer_address", "").strip()
            landmark = request.form.get("landmark", "").strip()
            pickup_location = request.form.get("pickup_location", "").strip()
            drop_loc_mode = request.form.get("drop_location_mode", "same").strip()
            dropping_location = (
                pickup_location
                if drop_loc_mode == "same"
                else request.form.get("dropping_location", "").strip()
            )
            pickup_charge = request.form.get("pickup_charge", "").strip()
            drop_charge = request.form.get("drop_charge", "").strip()
            total_pd_charge = request.form.get("total_pd_charge", "").strip()
            pickup_km = request.form.get("pickup_km", "").strip()
            drop_km = request.form.get("drop_km", "").strip()
            loc_sel_raw = request.form.get("location_selected", "").strip()
            loc_selected = (loc_sel_raw == "1") or bool(pickup_location)

            from db import get_dealer_branding
            _ob_brand = get_dealer_branding(conn)
            _ob_valid_branches = [str(b.get("name") or "").strip() for b in (_ob_brand.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
            if not _ob_brand.get("has_branches") and _ob_valid_branches:
                if not selected_branch or selected_branch not in _ob_valid_branches:
                    selected_branch = _ob_valid_branches[0]
            elif _ob_valid_branches and selected_branch not in _ob_valid_branches:
                return render_template(
                    "online_booking.html",
                    cust=cust_data,
                    row_index=cust_row["id"],
                    cce_mobile=cce_mobile,
                    mobiles=mobiles,
                    min_date=min_date,
                    error_msg=f"கிளையைத் ({' / '.join(_ob_valid_branches)}) தேர்ந்தெடுக்கவும்.",
                )

            p_req_time = ""
            d_req_time = ""
            appt_datetime = ""

            with pd_slot_transaction(conn):
                if pickup_req == "ஆம்":
                    if not type_of_request:
                        type_of_request = "Pickup & Drop"

                    if type_of_request == "Pickup Only":
                        p_date = request.form.get("pickup_date")
                        p_time = request.form.get("pickup_time")
                        if not p_date or not p_time:
                            return render_template("online_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, error_msg="பிக்கப் தேதி மற்றும் நேரத்தைத் தேர்ந்தெடுக்கவும்.")
                        ok_sch, err_sch, _ = validate_pd_schedule_slots(
                            conn, branch=selected_branch, pickup_date=p_date, pickup_time=p_time,
                            pickup_required=True, type_of_request="Pickup Only", exclude_customer_id=cust_row["id"],
                        )
                        if not ok_sch:
                            return render_template("online_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, error_msg=err_sch)
                        p_req_time = f"{p_date} {p_time}"
                        appt_datetime = p_req_time
                    else:
                        type_of_request = "Pickup & Drop"
                        p_date = request.form.get("pickup_date")
                        p_time = request.form.get("pickup_time")
                        d_date = request.form.get("drop_date")
                        d_time = request.form.get("drop_time")
                        if not p_date or not p_time or not d_date or not d_time:
                            return render_template("online_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, error_msg="பிக்கப் மற்றும் டிராப்பிங் தேதி/நேரத்தைத் தேர்ந்தெடுக்கவும்.")
                        ok_sch, err_sch, _ = validate_pd_schedule_slots(
                            conn, branch=selected_branch, pickup_date=p_date, pickup_time=p_time,
                            drop_date=d_date, drop_time=d_time, pickup_required=True, type_of_request="Pickup & Drop",
                            exclude_customer_id=cust_row["id"],
                        )
                        if not ok_sch:
                            return render_template("online_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, error_msg=err_sch)
                        p_req_time = f"{p_date} {p_time}"
                        d_req_time = f"{d_date} {d_time}"
                        appt_datetime = p_req_time

                    if not loc_selected or not is_valid_location_link(pickup_location):
                        return render_template("online_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, error_msg="Choose Pickup Location (Map) மூலம் பிக்கப் இடத்தை தேர்வு செய்யவும்.")
                else:
                    a_date = request.form.get("appointment_date")
                    a_time = request.form.get("appointment_time")
                    if not a_date or not a_time:
                        return render_template("online_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, error_msg="சர்வீஸ் தேதி மற்றும் நேரத்தைத் தேர்ந்தெடுக்கவும்.")
                    ok_sch, err_sch, _ = validate_pd_schedule_slots(
                        conn, branch=selected_branch, appt_date=a_date, appt_time=a_time,
                        pickup_required=False, exclude_customer_id=cust_row["id"],
                    )
                    if not ok_sch:
                        return render_template("online_booking.html", cust=cust_data, row_index=cust_row["id"], cce_mobile=cce_mobile, mobiles=mobiles, min_date=min_date, error_msg=err_sch)
                    appt_datetime = f"{a_date} {a_time}"

            created_dt_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            updates = {
                "branch": selected_branch,
                "cb1_actual": created_dt_str,
                "cb1_status": "Contacted",
                "contacted_status": "Appointment Fixed",
                "appointment_date": appt_datetime,
                "appointment_through": "Online",
                "appointment_status": "Pending",
                "current_status": f"Appointment Fixed ({appt_datetime}) - Online",
                "updated_at": created_dt_str,
            }

            if new_mobile:
                c_new = clean_mobile_str(new_mobile)
                if c_new and c_new not in mobiles:
                    for col_name in ("mobile_2", "mobile_3", "mobile_4"):
                        if not str(cust_row[col_name] or "").strip():
                            updates[col_name] = c_new
                            break

            if cust_address:
                updates["address"] = cust_address
            if landmark:
                updates["landmark"] = landmark

            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
            if new_mobile and (was_wrong_no or update_mode == "wrong_number" or old_mobile):
                old_target_ph = old_mobile or str(cust_row["mobile_1"] or "").strip()
                if old_target_ph and clean_mobile_str(old_target_ph) != clean_mobile_str(new_mobile):
                    record_per_number_call_status(
                        conn,
                        cust_row,
                        old_target_ph,
                        "Wrong Number" if (was_wrong_no or update_mode == "wrong_number") else "Replaced",
                        actor_name=str(session.get("user_name") or "CCE / Staff").strip(),
                        actor_role=str(session.get("user_role") or "cce").strip(),
                        notes="Replaced via Mobile Update",
                        verified_right_phone=new_mobile,
                        source="Contact Update",
                    )

            log_followup_transition(
                conn,
                cust_row,
                action_type="online_booking",
                actor_name="Online Customer",
                actor_role="customer",
                updates_applied=updates,
                notes=f"Online booking ({selected_branch}, P&D={pickup_req})",
            )

            if pickup_req == "ஆம்":
                updated_cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cust_row["id"],)).fetchone()
                assigned_tech = ""

                def _opt_num(v):
                    try:
                        return float(v) if str(v or "").strip() != "" else None
                    except Exception:
                        return None

                pd_updates = {
                    "created_at": created_dt_str,
                    "source": "Online",
                    "branch": selected_branch,
                    "vehicle_condition": vehicle_condition,
                    "type_of_request": type_of_request or "Pickup & Drop",
                    "pickup_req_time": p_req_time,
                    "drop_req_time": d_req_time,
                    "pickup_commitment_time": "",
                    "drop_commitment_time": "",
                    "pickup_location": pickup_location,
                    "dropping_location": dropping_location if type_of_request == "Pickup & Drop" else "",
                    "pickup_place_name": request.form.get("pickup_place_name", "").strip(),
                    "drop_place_name": request.form.get("drop_place_name", "").strip(),
                    "pickup_km": _opt_num(pickup_km),
                    "drop_km": _opt_num(drop_km),
                    "pickup_charge": _opt_num(pickup_charge),
                    "drop_charge": _opt_num(drop_charge),
                    "total_pd_charge": _opt_num(total_pd_charge),
                    "booking_confirmation_status": "Pending",
                    "allocated_technician": assigned_tech,
                    "pickup_status": "Pending",
                    "drop_status": "Pending",
                    "allow_revised": "Yes",
                }
                sync_pickup_drop_row(conn, updated_cust, pd_updates, allow_external_geo=False)

            create_cce_overtake_alert(
                conn,
                cce_name,
                "online_booking",
                cust_row=cust_row,
                title="🚨 புதிய Online Booking வந்துள்ளது!",
                message=f"{cust_data.get('Customer Name') or 'Customer'} ({cust_data.get('Regn. No') or cust_data.get('Frame Number') or ''}) Online-ல் {'Pickup & Drop' if pickup_req == 'ஆம்' else 'Appointment'} புக் செய்துள்ளார்.\nBranch: {selected_branch} | Date: {appt_datetime}",
                payload={
                    "branch": selected_branch,
                    "appt_datetime": appt_datetime,
                    "is_pickup_drop": pickup_req == "ஆம்",
                    "pickup_location": pickup_location,
                },
            )

            return render_template(
                "booking_success.html",
                already_booked=False,
                confirmed_date=appt_datetime,
                cust=cust_data,
                cce_mobile=cce_mobile,
                is_pickup_drop=(pickup_req == "ஆம்"),
                location_selected=loc_selected,
            )

        return render_template(
            "online_booking.html",
            cust=cust_data,
            row_index=cust_row["id"],
            cce_mobile=cce_mobile,
            mobiles=mobiles,
            min_date=min_date,
            error_msg="",
        )


@calling_bp.route("/api/booking_link/issue", methods=["POST"])
def api_issue_booking_link():
    """Issue a new tokenized Customer Online Booking Link (invalidates older links for the customer)."""
    data = request.get_json(silent=True) or {}
    row_index = data.get("row_index")
    actor = str(data.get("actor_name") or "").strip()
    if not row_index:
        return jsonify({"status": "error", "message": "row_index required"}), 400
    init_db()
    with db_session() as conn:
        cust_row = get_customer_by_ref(conn, row_index)
        if not cust_row:
            return jsonify({"status": "error", "message": "Customer not found"}), 404
        info = issue_customer_booking_link(conn, cust_row["id"], created_by=actor, base_url=request.url_root)
    return jsonify({"status": "success", **info})


@calling_bp.route("/api/calling/get_customer_details", methods=["GET"])
def get_customer_details():
    row_index = request.args.get("row_index")
    if not row_index:
        return jsonify({"status": "error", "message": "Invalid row index!"}), 400

    init_db()
    try:
        with db_session() as conn, pd_slot_transaction(conn):
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer data not found!"}), 404

            cce_mob_map = get_cce_mobile_mapping(conn)
            cust_data = customer_row_to_sheet_dict(cust_row, cce_mobile_map=cce_mob_map)
            rk_sv = clean_vehicle_id(cust_row["reg_no"])
            fk_sv = clean_vehicle_id(cust_row["frame_no"])
            if rk_sv or fk_sv:
                sv_latest = conn.execute(
                    """
                    SELECT job_card_date, service_type, km, advisor_name, technician_name
                    FROM service_vehicles
                    WHERE LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
                      AND COALESCE(is_pdi, 0) = 0
                      AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
                      AND (
                          (? != '' AND UPPER(REPLACE(COALESCE(reg_no, ''), ' ', '')) = ?)
                          OR (? != '' AND UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) = ?)
                      )
                    ORDER BY job_card_date DESC, id DESC LIMIT 1
                    """,
                    (rk_sv, rk_sv, fk_sv, fk_sv),
                ).fetchone()
                if sv_latest:
                    if not str(cust_data.get("Last Service Date") or "").strip():
                        cust_data["Last Service Date"] = normalize_date_iso(sv_latest["job_card_date"]) or str(sv_latest["job_card_date"] or "").strip()
                    if not str(cust_data.get("Last Service Type") or "").strip():
                        cust_data["Last Service Type"] = str(sv_latest["service_type"] or "").strip()
                    if not str(cust_data.get("Last Service KM") or "").strip():
                        cust_data["Last Service KM"] = str(sv_latest["km"] or "").split(".")[0].strip()
                    if not str(cust_data.get("Previous Service Advisor") or "").strip():
                        cust_data["Previous Service Advisor"] = str(sv_latest["advisor_name"] or "").strip()
                    if not str(cust_data.get("Previous Service Technician") or "").strip():
                        cust_data["Previous Service Technician"] = str(sv_latest["technician_name"] or "").strip()
            cce_name = str(cust_data.get("CCE Name") or "").strip()
            cce_mob = str(cust_data.get("CCE Mobile") or cce_mob_map.get(cce_name.lower(), "") or get_dynamic_super_admin_whatsapp(conn)).strip()
            cust_data["CCE Mobile"] = cce_mob
            phone_bundle = build_normalized_phone_list(conn, cust_row=cust_row)
            cust_data["extracted_mobiles"] = phone_bundle["active_mobiles"] or extract_customer_mobiles(cust_data)
            cust_data["phone_details"] = phone_bundle["phone_details"]
            cust_data["blocked_wrong_phones"] = phone_bundle["blocked_wrong_phones"]
            cust_data["verified_right_phone"] = phone_bundle["verified_right_phone"]
            cust_data["phone_audit_history"] = phone_bundle["audit_history"]
            cust_data["branch_locations"] = BRANCH_LOCATIONS
            cust_data["pd_charge_config"] = get_pd_charge_config(conn)
            cust_data["open_event_id"] = record_card_open_event(
                conn,
                cust_row["id"],
                user_name=str(session.get("user_name") or cce_name or "").strip(),
                login_id=str(session.get("login_id") or "").strip(),
                user_role=str(session.get("user_role") or "cce").strip().lower(),
                page_type="calling",
                device_type=detect_request_device_type(request),
            )

        return jsonify({"status": "success", "data": cust_data})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@calling_bp.route("/api/calling/phone_details", methods=["GET"])
def api_get_calling_phone_details():
    """Return per-number call outcomes, blocked wrong numbers, and phone audit history."""
    row_index = request.args.get("row_index")
    if not row_index:
        return jsonify({"status": "error", "message": "row_index is required!"}), 400
    init_db()
    try:
        with db_session() as conn, pd_slot_transaction(conn):
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer record not found!"}), 404
            bundle = build_normalized_phone_list(conn, cust_row=cust_row)
            return jsonify({"status": "success", "data": bundle})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@calling_bp.route("/api/calling/tag_phone_status", methods=["POST"])
def api_tag_per_phone_status():
    """Tag call status on an individual phone number and optionally save Verified Right Number."""
    data = request.get_json() or {}
    row_index = data.get("row_index")
    phone_raw = str(data.get("phone") or "").strip()
    call_status = str(data.get("call_status") or "").strip()
    verified_right = str(data.get("verified_right_phone") or "").strip()
    notes = str(data.get("notes") or "").strip()
    if not row_index or not phone_raw or not call_status:
        return jsonify({"status": "error", "message": "row_index, phone, and call_status are required!"}), 400
    if verified_right and len(clean_mobile_str(verified_right)) < 10:
        return jsonify({"status": "error", "message": "Valid 10-digit Verified Right Number is required!"}), 400

    actor_name = str(session.get("user_name") or data.get("actor_name") or "Staff").strip()
    actor_role = str(session.get("user_role") or data.get("actor_role") or "cce").strip()

    init_db()
    try:
        with db_session() as conn, pd_slot_transaction(conn):
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer record not found!"}), 404
            res = record_per_number_call_status(
                conn,
                cust_row,
                phone_raw,
                call_status,
                actor_name=actor_name,
                actor_role=actor_role,
                notes=notes,
                verified_right_phone=verified_right,
                source=str(data.get("source") or "Calling Pipeline").strip(),
            )
            if not res.get("ok"):
                return jsonify({"status": "error", "message": res.get("message") or "Unable to save status"}), 400
            return jsonify({"status": "success", "data": res, "message": f"Phone {phone_raw} tagged as {call_status}."})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@calling_bp.route("/api/calling/mark_wrong_number", methods=["POST"])
def api_mark_wrong_number():
    """Mark a single customer phone as Wrong Number inline so CCE can continue on remaining valid number(s)."""
    data = request.get_json() or {}
    row_index = data.get("row_index")
    phone_raw = str(data.get("phone") or "").strip()
    source_lbl = str(data.get("source") or "Calling Pipeline").strip()
    if not row_index or not phone_raw:
        return jsonify({"status": "error", "message": "row_index and phone are required!"}), 400

    actor_name = str(session.get("user_name") or data.get("actor_name") or "Staff").strip()
    actor_role = str(session.get("user_role") or data.get("actor_role") or "cce").strip()

    init_db()
    try:
        with db_session() as conn, pd_slot_transaction(conn):
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer record not found!"}), 404
            wn_res = apply_wrong_numbers_from_followup(
                conn,
                cust_row,
                wrong_phones_input=[phone_raw],
                actor_name=actor_name,
                actor_role=actor_role,
                notes="Marked Wrong inline while continuing follow-up on alternate number",
                source=source_lbl,
            )
            if not wn_res.get("ok"):
                return jsonify({"status": "error", "message": wn_res.get("message") or "Unable to mark wrong number"}), 400
            moved_to_wrong_list = bool(wn_res.get("all_numbers_wrong"))
            if moved_to_wrong_list:
                lbl = "Blacklisted - Wrong Number"
                conn.execute(
                    "UPDATE customers SET blacklist_status = ?, dropped_reason = ?, current_status = ? WHERE id = ?",
                    (lbl, lbl, lbl, cust_row["id"]),
                )
            fresh_row = conn.execute("SELECT * FROM customers WHERE id = ?", (cust_row["id"],)).fetchone()
            bundle = build_normalized_phone_list(conn, cust_row=fresh_row)
            return jsonify({
                "status": "success",
                "moved_to_wrong_list": moved_to_wrong_list,
                "data": bundle,
                "message": (
                    f"{phone_raw} Wrong Number-ஆகப் பதிவானது. அனைத்து எண்களும் Wrong என்பதால் Wrong Number List-க்கு மாற்றப்பட்டது."
                    if moved_to_wrong_list
                    else f"{phone_raw} Wrong Number-ஆக மறைக்கப்பட்டது. மற்ற சரியான எண்ணில் Follow-up தொடரலாம்."
                ),
            })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@calling_bp.route("/api/calling/unblock_wrong_number", methods=["POST"])
def api_unblock_wrong_number():
    """Undo/unblock an accidentally flagged Wrong Number with audit trail."""
    data = request.get_json() or {}
    row_index = data.get("row_index")
    phone_raw = str(data.get("phone") or "").strip()
    notes = str(data.get("notes") or "").strip()
    if not row_index or not phone_raw:
        return jsonify({"status": "error", "message": "row_index and phone are required!"}), 400

    actor_name = str(session.get("user_name") or data.get("actor_name") or "Staff").strip()
    actor_role = str(session.get("user_role") or data.get("actor_role") or "cce").strip()

    init_db()
    try:
        with db_session() as conn, pd_slot_transaction(conn):
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer record not found!"}), 404
            res = unblock_wrong_number_entry(
                conn,
                customer_id=cust_row["id"],
                reg_no=cust_row["reg_no"],
                frame_no=cust_row["frame_no"],
                phone_raw=phone_raw,
                actor_name=actor_name,
                actor_role=actor_role,
                notes=notes or "Marked Valid / Unblocked",
            )
            if not res.get("ok"):
                return jsonify({"status": "error", "message": res.get("message") or "Unblock failed"}), 400
            bundle = build_normalized_phone_list(conn, cust_row=conn.execute("SELECT * FROM customers WHERE id = ?", (cust_row["id"],)).fetchone())
            return jsonify({"status": "success", "data": bundle, "message": f"Phone {phone_raw} unblocked and marked valid."})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@calling_bp.route("/api/calling/search_wrong_number", methods=["GET"])
def search_wrong_number_record():
    """Search ANY vehicle/customer record (Wrong Number or Active) by Regn No, Frame No, Mobile No, or Name."""
    q = str(request.args.get("q", "")).strip().lower()
    scope = str(request.args.get("scope", "all")).strip().lower()
    if not q:
        return jsonify({"status": "error", "message": "Enter registration number, frame number, mobile number, or customer name!"}), 400

    init_db()
    try:
        q_clean = re.sub(r"\s+", "", q)
        matches = []
        with db_session() as conn:
            if scope == "wrong_only":
                rows = conn.execute(
                    """
                    SELECT * FROM customers
                    WHERE LOWER(COALESCE(current_status, '')) LIKE '%wrong number%'
                       OR LOWER(COALESCE(blacklist_status, '')) LIKE '%wrong number%'
                       OR LOWER(COALESCE(dropped_reason, '')) LIKE '%wrong number%'
                    ORDER BY id DESC
                    """
                ).fetchall()
            else:
                if len(q_clean) >= 3:
                    _qp = f"%{q_clean}%"
                    _qt = f"%{q}%"
                    rows = conn.execute(
                        """
                        SELECT * FROM customers
                        WHERE LOWER(REPLACE(COALESCE(reg_no, ''), ' ', '')) LIKE ?
                           OR LOWER(REPLACE(COALESCE(frame_no, ''), ' ', '')) LIKE ?
                           OR LOWER(COALESCE(customer_name, '')) LIKE ?
                           OR COALESCE(mobile_1, '') LIKE ?
                           OR COALESCE(mobile_2, '') LIKE ?
                           OR COALESCE(mobile_3, '') LIKE ?
                           OR COALESCE(mobile_4, '') LIKE ?
                        ORDER BY id DESC
                        LIMIT 250
                        """,
                        (_qp, _qp, _qt, _qp, _qp, _qp, _qp),
                    ).fetchall()
                else:
                    rows = conn.execute("SELECT * FROM customers ORDER BY id DESC").fetchall()

            for r in rows:
                reg = str(r["reg_no"] or "").strip()
                frame = str(r["frame_no"] or "").strip()
                cname = str(r["customer_name"] or "").strip()
                m1 = str(r["mobile_1"] or "").strip()
                m2 = str(r["mobile_2"] or "").strip()
                m3 = str(r["mobile_3"] or "").strip()
                m4 = str(r["mobile_4"] or "").strip()
                hay = [
                    re.sub(r"\s+", "", reg.lower()),
                    re.sub(r"\s+", "", frame.lower()),
                    cname.lower(),
                    clean_mobile_str(m1),
                    clean_mobile_str(m2),
                    clean_mobile_str(m3),
                    clean_mobile_str(m4),
                ]
                if any(q_clean in h or (len(q) >= 3 and q in h) or (len(q_clean) >= 4 and h.endswith(q_clean)) for h in hay if h):
                    comb_blk = f"{r['current_status'] or ''} {r['blacklist_status'] or ''} {r['dropped_reason'] or ''}".lower()
                    is_wn = "wrong number" in comb_blk or "wrong no" in comb_blk
                    matches.append({
                        "row_index": r["id"],
                        "id": r["id"],
                        "customer_name": cname,
                        "reg_no": reg,
                        "frame_no": frame,
                        "model": r["model"] or "",
                        "address": str(r["address"] or "").strip(),
                        "landmark": str(r["landmark"] or "").strip(),
                        "mobile_1": m1,
                        "mobile_2": m2,
                        "mobile_3": m3,
                        "mobile_4": m4,
                        "cce_name": r["cce_name"] or "",
                        "branch": r["branch"] or "",
                        "current_status": r["current_status"] or "",
                        "is_wrong_number": is_wn,
                    })
                    if len(matches) >= 20:
                        break

        if matches:
            return jsonify({"status": "success", "data": matches[0], "matches": matches})
        return jsonify({"status": "error", "message": "No customer/vehicle record found matching your search!"}), 404
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@calling_bp.route("/api/calling/update_wrong_number_mobile", methods=["POST"])
@calling_bp.route("/api/calling/update_contact_or_address", methods=["POST"])
def update_wrong_number_mobile():
    """Update/overwrite customer Mobile Number (clears Wrong Number if present) and/or Change of Address."""
    data = request.get_json() or {}
    row_index = data.get("row_index")
    new_mobile = str(data.get("new_mobile", "")).strip()
    old_mobile = clean_mobile_str(data.get("old_mobile", ""))
    new_address = str(data.get("new_address", "")).strip()
    new_landmark = str(data.get("new_landmark", "")).strip()
    update_mode = str(data.get("update_mode", "")).strip().lower()

    if not row_index:
        return jsonify({"status": "error", "message": "Customer row_index is required!"}), 400
    if not new_mobile and not new_address and not new_landmark:
        return jsonify({"status": "error", "message": "Provide a New Mobile Number or New Address!"}), 400
    if new_mobile and len(clean_mobile_str(new_mobile)) < 10:
        return jsonify({"status": "error", "message": "Valid 10-digit new mobile number is required!"}), 400

    init_db()
    try:
        with db_session() as conn, pd_slot_transaction(conn):
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer record not found!"}), 404

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            existing_rem = str(cust_row["remarks"] or "").strip()
            notes_parts = []
            updates = {"updated_at": now_str}

            comb_blk = f"{cust_row['current_status'] or ''} {cust_row['blacklist_status'] or ''} {cust_row['dropped_reason'] or ''}".lower()
            was_wrong_no = "wrong number" in comb_blk or "wrong no" in comb_blk

            raw_old_m = str(data.get("old_mobile", "")).strip()
            is_add_new_mode = (update_mode == "add_new") or (raw_old_m == "__ADD_NEW__")
            old_val_disp = ""

            if new_mobile:
                clean_new_m = clean_mobile_str(new_mobile) or new_mobile
                cur_mobs = [
                    str(cust_row["mobile_1"] or "").strip(),
                    str(cust_row["mobile_2"] or "").strip(),
                    str(cust_row["mobile_3"] or "").strip(),
                    str(cust_row["mobile_4"] or "").strip(),
                ]
                cur_cln = [clean_mobile_str(x) for x in cur_mobs]
                if is_add_new_mode:
                    if clean_new_m in cur_cln:
                        return jsonify({"status": "error", "message": f"Mobile number {clean_new_m} is already saved on this vehicle!"}), 400
                    placed = False
                    for idx_m, m_col in enumerate(("mobile_1", "mobile_2", "mobile_3", "mobile_4")):
                        if not cur_cln[idx_m]:
                            updates[m_col] = clean_new_m
                            cur_mobs[idx_m] = clean_new_m
                            placed = True
                            break
                    if not placed:
                        return jsonify({"status": "error", "message": "All 4 mobile slots (Mob 1–4) are already filled! Choose Replace on an existing slot."}), 400
                    notes_parts.append(f"[New Alternate Mobile Added on {now_str}: {clean_new_m}]")
                else:
                    target_col = "mobile_1"
                    old_val_disp = str(cust_row["mobile_1"] or "").strip()
                    if old_mobile:
                        for m_col in ("mobile_1", "mobile_2", "mobile_3", "mobile_4"):
                            if clean_mobile_str(cust_row[m_col]) == old_mobile:
                                target_col = m_col
                                old_val_disp = str(cust_row[m_col] or "").strip()
                                break
                    updates[target_col] = clean_new_m
                    idx_t = ("mobile_1", "mobile_2", "mobile_3", "mobile_4").index(target_col)
                    cur_mobs[idx_t] = clean_new_m
                    if was_wrong_no or update_mode == "wrong_number":
                        updates["blacklist_status"] = ""
                        updates["dropped_reason"] = ""
                        updates["f1_status"] = ""
                        updates["contacted_status"] = ""
                        updates["current_status"] = ""
                        notes_parts.append(f"[Wrong No. Fixed on {now_str}: {old_val_disp or 'N/A'} -> {clean_new_m}]")
                    else:
                        notes_parts.append(f"[Mobile Updated on {now_str}: {old_val_disp or 'N/A'} -> {clean_new_m}]")
                updates["_synced_mobs"] = cur_mobs

            if new_address:
                old_addr = str(cust_row["address"] or "").strip()
                updates["address"] = new_address
                notes_parts.append(f"[Address Changed on {now_str}: {old_addr or 'N/A'} -> {new_address}]")
            if new_landmark:
                updates["landmark"] = new_landmark

            final_rem = " | ".join([p for p in [existing_rem] + notes_parts if p]).strip(" |")
            updates["remarks"] = final_rem

            synced_mobs = updates.pop("_synced_mobs", None)
            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
            if new_address or new_landmark:
                pd_upd = {}
                if new_address:
                    pd_upd["address"] = new_address
                if new_landmark:
                    pd_upd["landmark"] = new_landmark
                pd_set = ", ".join(f"{k} = ?" for k in pd_upd.keys())
                conn.execute(
                    f"UPDATE pickup_drop SET {pd_set}, updated_at = ? WHERE customer_id = ?",
                    list(pd_upd.values()) + [now_str, cust_row["id"]],
                )

            if new_mobile and is_add_new_mode:
                record_per_number_call_status(
                    conn,
                    cust_row,
                    new_mobile,
                    "Verified Right",
                    actor_name=str(session.get("user_name") or "CCE / Staff").strip(),
                    actor_role=str(session.get("user_role") or "cce").strip(),
                    notes="Added as New Alternate Mobile",
                    verified_right_phone=new_mobile,
                    source="Add Alternate Mobile",
                )
            elif new_mobile and (was_wrong_no or update_mode == "wrong_number" or old_mobile):
                old_target_ph = old_mobile or str(cust_row["mobile_1"] or "").strip()
                if old_target_ph and clean_mobile_str(old_target_ph) != clean_mobile_str(new_mobile):
                    record_per_number_call_status(
                        conn,
                        cust_row,
                        old_target_ph,
                        "Wrong Number" if (was_wrong_no or update_mode == "wrong_number") else "Replaced",
                        actor_name=str(session.get("user_name") or "CCE / Staff").strip(),
                        actor_role=str(session.get("user_role") or "cce").strip(),
                        notes="Replaced via Mobile Update",
                        verified_right_phone=new_mobile,
                        source="Contact Update",
                    )
            if synced_mobs:
                final_c_row = conn.execute("SELECT * FROM customers WHERE id = ?", (cust_row["id"],)).fetchone()
                if final_c_row:
                    sync_mobile_across_all_tables(
                        conn,
                        final_c_row,
                        str(final_c_row["mobile_1"] or "").strip(),
                        str(final_c_row["mobile_2"] or "").strip(),
                        str(final_c_row["mobile_3"] or "").strip(),
                        str(final_c_row["mobile_4"] or "").strip(),
                        now_str,
                        old_mobile=old_val_disp,
                    )

            log_followup_transition(
                conn,
                cust_row,
                action_type="mobile_or_address_update",
                actor_name="CCE / Staff",
                actor_role="cce",
                updates_applied=updates,
                notes=" ".join(notes_parts),
            )

        msg_done = (
            "New Alternate Mobile Number added & synced across portal!"
            if (new_mobile and is_add_new_mode)
            else (
                "Wrong Number fixed! Old number overwritten and customer returned to Active Follow-up."
                if (new_mobile and was_wrong_no)
                else ("Mobile Number & Address updated successfully!" if (new_mobile and new_address)
                      else ("Mobile Number updated (old overwritten)!" if new_mobile else "Customer Address updated (old overwritten)!"))
            )
        )
        return jsonify({
            "status": "success",
            "exited_wrong_number": bool(new_mobile and was_wrong_no),
            "message": msg_done,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@calling_bp.route("/api/calling/save_status", methods=["POST"])
def save_calling_status():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    f1_status = str(data.get("followup_status", "")).strip()
    contact_status = str(data.get("contact_status", "")).strip()
    oos_type = str(data.get("out_of_station_type", "")).strip()
    vehicle_sold_confirmed = bool(data.get("vehicle_sold_confirmed", False))
    sub_date = str(data.get("sub_date", "")).strip()
    remarks = str(data.get("remarks", "")).strip()

    selected_branch = str(data.get("branch", "")).strip()
    pickup_required = str(data.get("pickup_required", "No")).strip()
    type_of_request = str(data.get("type_of_request", "Pickup & Drop")).strip()
    vehicle_condition = str(data.get("vehicle_condition", "Running Condition")).strip()
    pickup_date = str(data.get("pickup_date", "")).strip()
    pickup_time = str(data.get("pickup_time", "")).strip()
    drop_date = str(data.get("drop_date", "")).strip()
    drop_time = str(data.get("drop_time", "")).strip()
    custom_address = str(data.get("customer_address", "")).strip()
    custom_landmark = str(data.get("landmark", "")).strip()
    pickup_location = str(data.get("pickup_location", "")).strip()
    dropping_location = str(data.get("dropping_location", "")).strip()
    pickup_charge = data.get("pickup_charge", None)
    drop_charge = data.get("drop_charge", None)
    total_pd_charge = data.get("total_pd_charge", None)
    pickup_km = data.get("pickup_km", None)
    drop_km = data.get("drop_km", None)
    confirmed_pickup_phone = clean_mobile_str(data.get("confirmed_pickup_phone", ""))
    client_pickup_otp = sanitize_4digit_otp(data.get("pickup_otp", ""))
    client_drop_otp = sanitize_4digit_otp(data.get("drop_otp", ""))

    if not row_index or not f1_status:
        return jsonify({"status": "error", "message": "Invalid row index or status!"}), 400

    norm_c_status = contact_status.lower()
    if f1_status == "Contacted":
        if not contact_status:
            return jsonify({"status": "error", "message": "Contact Status is required!"}), 400
        if "sold" in norm_c_status and not vehicle_sold_confirmed:
            return jsonify({"status": "error", "message": "Please confirm Vehicle Sold before saving!"}), 400
        if norm_c_status == "vehicle given for service" and not data.get("vehicle_given_confirmed"):
            return jsonify({"status": "error", "message": "வண்டி சர்வீஸ்க்கு வந்துவிட்டதா என்பதை உறுதிப்படுத்தவும் (Confirm before saving)!"}), 400
        if norm_c_status == "out of station":
            if oos_type not in ["Permanent", "Temporary"]:
                return jsonify({"status": "error", "message": "Please select Permanent or Temporary for Out of Station!"}), 400
            if oos_type == "Temporary" and not sub_date:
                return jsonify({"status": "error", "message": "1st Call Back Date & Time is required for Temporary Out of Station!"}), 400
            if oos_type == "Permanent" and not remarks:
                return reject_with_misuse_log("Remarks / Reason details are compulsory for Permanent Out of Station (Blacklisted)!", "Empty Mandatory Remarks Blocked", customer_id=row_index)
        if norm_c_status == "other dealer service" and str(data.get("next_service_willing") or "Yes").strip().lower() == "no" and not remarks:
            return reject_with_misuse_log("Remarks / Reason details are compulsory for Other Dealer Service (Not Returning - Blacklisted)!", "Empty Mandatory Remarks Blocked", customer_id=row_index)
        if ("not available" in norm_c_status or "shift" in norm_c_status) and not remarks:
            return reject_with_misuse_log(f"Remarks / Reason details are compulsory for {contact_status} (Blacklisted)!", "Empty Mandatory Remarks Blocked", customer_id=row_index)
        if norm_c_status == "call back" and not sub_date:
            return jsonify({"status": "error", "message": "1st Call Back Date & Time is required!"}), 400
        if sub_date:
            ok_bd, err_bd = validate_not_backdated(sub_date, "Appointment / Call Back Date")
            if not ok_bd:
                return reject_with_misuse_log(err_bd, "Backdated Entry Blocked", customer_id=row_index)
            max_h_days = 45 if norm_c_status == "out of station" else 30
            ok_fh, err_fh = validate_future_horizon(sub_date, "Appointment / Call Back Date", max_days=max_h_days)
            if not ok_fh:
                return reject_with_misuse_log(err_fh, "Far-Future Date Blocked", customer_id=row_index)
        if (norm_c_status in ("wrong number",) or "sold" in norm_c_status) and len(remarks) < 3:
            return reject_with_misuse_log(f"Remarks / Reason details are compulsory for {contact_status}!", "Empty Mandatory Remarks Blocked", customer_id=row_index)
        if norm_c_status == "local service" and str(data.get("next_service_willing") or "Yes").strip().lower() == "no" and len(remarks) < 3:
            return reject_with_misuse_log("Remarks / Reason details are compulsory when Customer is Not Interested!", "Empty Mandatory Remarks Blocked", customer_id=row_index)
        if norm_c_status == "appointment fixed":
            from db import get_dealer_branding
            _call_brand = get_dealer_branding()
            _call_valid_branches = [str(b.get("name") or "").strip() for b in (_call_brand.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
            if not _call_brand.get("has_branches") and _call_valid_branches:
                if not selected_branch or selected_branch not in _call_valid_branches:
                    selected_branch = _call_valid_branches[0]
            elif _call_valid_branches and selected_branch not in _call_valid_branches:
                return jsonify({"status": "error", "message": f"கிளையைத் ({' / '.join(_call_valid_branches)}) தேர்ந்தெடுக்கவும்."}), 400
            if pickup_required in ["Yes", "ஆம்"]:
                if not is_valid_location_link(pickup_location):
                    return reject_with_misuse_log("CCE புக்கிங்கில் Pickup Location Link கட்டாயம்! Map மூலம் தேர்வு செய்யவும்.", "Missing Map Location Link Blocked", customer_id=row_index)
                if type_of_request == "Pickup & Drop" and not is_valid_location_link(dropping_location):
                    return reject_with_misuse_log("CCE புக்கிங்கில் Dropping Location Link கட்டாயம்! Map மூலம் தேர்வு செய்யவும்.", "Missing Map Location Link Blocked", customer_id=row_index)
                if type_of_request in ["Pickup Only", "Pickup & Drop"] and (not pickup_date or not pickup_time):
                    return jsonify({"status": "error", "message": "Pickup Date & Time is required!"}), 400
                if pickup_date:
                    ok_bd, err_bd = validate_not_backdated(pickup_date, "Pickup Date")
                    if not ok_bd:
                        return reject_with_misuse_log(err_bd, "Backdated Entry Blocked", customer_id=row_index)
                    ok_fh, err_fh = validate_future_horizon(pickup_date, "Pickup Date", max_days=30)
                    if not ok_fh:
                        return reject_with_misuse_log(err_fh, "Far-Future Date Blocked", customer_id=row_index)
                if type_of_request in ["Drop Only", "Pickup & Drop"] and (not drop_date or not drop_time):
                    return jsonify({"status": "error", "message": "Dropping Date & Time is required!"}), 400
                if drop_date:
                    ok_bd, err_bd = validate_not_backdated(drop_date, "Dropping Date")
                    if not ok_bd:
                        return reject_with_misuse_log(err_bd, "Backdated Entry Blocked", customer_id=row_index)
                    ok_fh, err_fh = validate_future_horizon(drop_date, "Dropping Date", max_days=35)
                    if not ok_fh:
                        return reject_with_misuse_log(err_fh, "Far-Future Date Blocked", customer_id=row_index)
                    if type_of_request == "Pickup & Drop" and pickup_date and normalize_date_iso(drop_date) < normalize_date_iso(pickup_date):
                        return jsonify({"status": "error", "message": "Dropping Date, Pickup Date-க்கு முந்தைய தேதியாக இருக்கக் கூடாது!"}), 400
                if type_of_request == "Drop Only" and not sub_date:
                    return jsonify({"status": "error", "message": "Appointment Date & Time is required for Drop Only!"}), 400
            elif not sub_date:
                return jsonify({"status": "error", "message": "Appointment Date & Time is required!"}), 400

    init_db()
    try:
        with db_session() as conn, pd_slot_transaction(conn):
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404
            ok_own, err_own = check_cce_card_ownership(cust_row)
            if not ok_own:
                return reject_with_misuse_log(err_own, "Cross-CCE Ownership Blocked", status_code=403, conn=conn, cust_row=cust_row)
            ok_mut, err_mut = check_card_mutable(cust_row)
            if not ok_mut:
                return reject_with_misuse_log(err_mut, "Terminal Card Overwrite Blocked", status_code=400, conn=conn, cust_row=cust_row)
            if norm_c_status == "appointment fixed":
                sib_appt = find_sibling_customer_with_active_appointment(
                    conn, cust_row["reg_no"], cust_row["frame_no"], exclude_customer_id=cust_row["id"]
                )
                if sib_appt:
                    return reject_with_misuse_log(
                        f"இந்த வாகனத்திற்கு (#{sib_appt['id']}, {sib_appt.get('cce_name') or 'CCE'}) ஏற்கனவே Active Appointment உள்ளது! இரண்டாவது Appointment போட முடியாது.",
                        "Duplicate Vehicle Appointment Blocked",
                        conn=conn,
                        cust_row=cust_row,
                    )

            # Determine active follow-up round (1, 2, or 3)
            f1_date = str(cust_row["f1_date"] or "").strip()
            f1_stat = str(cust_row["f1_status"] or "").strip()
            f2_due = str(cust_row["f2_due"] or "").strip()
            f2_act = str(cust_row["f2_actual"] or "").strip()
            f2_stat = str(cust_row["f2_status"] or "").strip()
            f3_due = str(cust_row["f3_due"] or "").strip()
            f3_act = str(cust_row["f3_actual"] or "").strip()
            f3_stat = str(cust_row["f3_status"] or "").strip()

            if f2_act or f3_act or f3_due or f3_stat:
                active_round = 3
            elif f1_date or f1_stat or f2_due or f2_stat:
                active_round = 2
            else:
                active_round = 1

            now_dt = datetime.now()
            today_iso = now_dt.strftime("%Y-%m-%d")
            current_time_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            next_day_due_str = compute_next_working_day_10am(now_dt)
            cce_name = str(cust_row["cce_name"] or "").strip() or "CCE"
            actor_actual = str(session.get("user_name") or cce_name or "").strip()

            non_contact_fu = f1_status != "Contacted"
            blocked_tm, timing_meta = evaluate_call_timing_and_classify(
                conn,
                cust_row["id"],
                actor_name=actor_actual,
                status_label=f1_status if non_contact_fu else (contact_status or f1_status),
                is_non_contactable=non_contact_fu,
                open_event_id=data.get("open_event_id"),
                now_dt=now_dt,
            )
            if blocked_tm:
                return reject_with_misuse_log(blocked_tm, "Rapid Non-Contactable Blocked", conn=conn, cust_row=cust_row)

            if active_round in (2, 3):
                prev_actual_str = f2_act if active_round == 3 else f1_date
                prev_stat_str = f2_stat if active_round == 3 else f1_stat
                cur_due_str = f3_due if active_round == 3 else f2_due
                prev_actual_iso = normalize_date_iso(prev_actual_str)
                cur_due_iso = normalize_date_iso(cur_due_str)
                prev_dt = parse_dt_flexible(prev_actual_str)
                if prev_stat_str.lower() == "contacted":
                    can_convert_to_appt_or_cb = (
                        f1_status == "Contacted"
                        and contact_status in ("Appointment Fixed", "Call Back", "Dissatisfied", "Vehicle Given for Service")
                        and not str(cust_row["appointment_date"] or "").strip()
                        and not str(cust_row["cb1_date"] or "").strip()
                    )
                    if not can_convert_to_appt_or_cb:
                        return reject_with_misuse_log(
                            f"Follow-up Round {active_round - 1} already Contacted! Use Call Back / Reschedule instead of advancing Follow-up rounds.",
                            "Post-Contact Follow-up Overwrite Blocked",
                            conn=conn,
                            cust_row=cust_row,
                        )
                if prev_dt and abs((now_dt - prev_dt).total_seconds()) < 120:
                    return reject_with_misuse_log(
                        "Duplicate / rapid save blocked! Please wait at least 2 minutes before updating again.",
                        "Rapid Duplicate Follow-up (<2m) Blocked",
                        conn=conn,
                        cust_row=cust_row,
                    )
                if f1_status != "Contacted":
                    if prev_actual_iso and prev_actual_iso == today_iso:
                        return reject_with_misuse_log(
                            f"ஒரே நாளில் Follow-up Round {active_round - 1} மற்றும் Round {active_round}-ஐ '{f1_status}' போட்டு க்ளோஸ்/நகர்த்த முடியாது! அடுத்த நாள் ({cur_due_iso or 'நாளை'}) மட்டுமே முயற்சிக்க முடியும்.",
                            "Same-Day Follow-up Blocked",
                            conn=conn,
                            cust_row=cust_row,
                        )
                    if cur_due_iso and today_iso < cur_due_iso:
                        return reject_with_misuse_log(
                            f"Round {active_round} Follow-up தேதி ({cur_due_iso}) இன்னும் வரவில்லை! அந்தத் தேதியிலோ அதற்குப் பிறகோ மட்டுமே '{f1_status}' பதிய முடியும்.",
                            "Before-Due Follow-up Blocked",
                            conn=conn,
                            cust_row=cust_row,
                        )

            updates = {"updated_at": current_time_str}
            if active_round == 1:
                if not f1_date or f1_date.lower() == "nan":
                    updates["f1_date"] = current_time_str
                updates["f1_status"] = f1_status
            elif active_round == 2:
                updates["f2_actual"] = current_time_str
                updates["f2_status"] = f1_status
            else:
                updates["f3_actual"] = current_time_str
                updates["f3_status"] = f1_status

            generated_p_otp = ""
            generated_d_otp = ""
            assigned_tech = ""
            pd_payload = None

            if f1_status == "Contacted":
                updates["contacted_status"] = contact_status
                updates["blacklist_status"] = ""

                if norm_c_status == "appointment fixed":
                    final_appt_dt = sub_date
                    pickup_req_time = ""
                    drop_req_time = ""
                    pickup_commitment = ""
                    drop_commitment = ""

                    if pickup_required in ["Yes", "ஆம்"]:
                        ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                            conn,
                            branch=selected_branch,
                            pickup_date=pickup_date,
                            pickup_time=pickup_time,
                            drop_date=drop_date,
                            drop_time=drop_time,
                            appt_date=normalize_date_iso(sub_date),
                            pickup_required=True,
                            type_of_request=type_of_request,
                            exclude_customer_id=cust_row["id"],
                        )
                        if not ok_sch:
                            return jsonify({"status": "error", "message": err_sch}), code_sch
                        if type_of_request == "Pickup Only" and pickup_date and pickup_time:
                            pickup_req_time = f"{pickup_date} {pickup_time}"
                            pickup_commitment = format_commitment_window(pickup_req_time)
                            final_appt_dt = final_appt_dt or pickup_req_time
                        elif type_of_request == "Drop Only" and drop_date and drop_time:
                            drop_req_time = f"{drop_date} {drop_time}"
                            drop_commitment = format_commitment_window(drop_req_time)
                            final_appt_dt = final_appt_dt or drop_req_time
                        elif type_of_request == "Pickup & Drop" and pickup_date and pickup_time:
                            pickup_req_time = f"{pickup_date} {pickup_time}"
                            pickup_commitment = format_commitment_window(pickup_req_time)
                            final_appt_dt = final_appt_dt or pickup_req_time
                            if drop_date and drop_time:
                                drop_req_time = f"{drop_date} {drop_time}"
                                drop_commitment = format_commitment_window(drop_req_time)

                        if type_of_request in ["Pickup Only", "Pickup & Drop"]:
                            generated_p_otp = client_pickup_otp or generate_4digit_otp()
                        if type_of_request in ["Drop Only", "Pickup & Drop"]:
                            generated_d_otp = client_drop_otp or generate_4digit_otp()

                        updates["current_status"] = f"Appointment Fixed (P&D: {final_appt_dt})"
                    else:
                        a_d_c, a_s_c = extract_date_and_slot_12h(sub_date)
                        ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                            conn,
                            branch=selected_branch,
                            appt_date=a_d_c,
                            appt_time=a_s_c,
                            pickup_required=False,
                            exclude_customer_id=cust_row["id"],
                        )
                        if not ok_sch:
                            return jsonify({"status": "error", "message": err_sch}), code_sch
                        updates["current_status"] = f"Appointment Fixed ({final_appt_dt})"

                    if custom_address:
                        updates["address"] = custom_address
                    if custom_landmark:
                        updates["landmark"] = custom_landmark
                    updates["branch"] = selected_branch
                    updates["appointment_date"] = final_appt_dt
                    updates["appointment_through"] = f"Through CCE ({cce_name})"
                    updates["appointment_status"] = "Pending"

                    if pickup_required in ["Yes", "ஆம்"]:
                        assigned_tech = ""

                        def _opt_num(v):
                            try:
                                return float(v) if v not in (None, "") else None
                            except Exception:
                                return None

                        pd_payload = {
                            "created_at": current_time_str,
                            "source": f"Through CCE ({cce_name})",
                            "branch": selected_branch,
                            "vehicle_condition": vehicle_condition,
                            "type_of_request": type_of_request,
                            "pickup_req_time": pickup_req_time,
                            "drop_req_time": drop_req_time,
                            "pickup_commitment_time": pickup_commitment,
                            "drop_commitment_time": drop_commitment,
                            "pickup_location": pickup_location,
                            "dropping_location": dropping_location if type_of_request in ["Pickup & Drop", "Drop Only"] else "",
                            "pickup_km": _opt_num(pickup_km),
                            "drop_km": _opt_num(drop_km),
                            "pickup_charge": _opt_num(pickup_charge),
                            "drop_charge": _opt_num(drop_charge),
                            "total_pd_charge": _opt_num(total_pd_charge),
                            "confirmed_pickup_phone": confirmed_pickup_phone,
                            "booking_confirmation_status": "Confirmed",
                            "pickup_otp": generated_p_otp,
                            "drop_otp": generated_d_otp,
                            "pickup_otp_status": "Generated" if generated_p_otp else "",
                            "drop_otp_status": "Generated" if generated_d_otp else "",
                            "allocated_technician": assigned_tech,
                            "pickup_status": "Pending",
                            "drop_status": "Pending",
                            "allow_revised": "Yes",
                        }

                elif norm_c_status == "call back":
                    from db import shift_date_str_off_sunday
                    sub_date = shift_date_str_off_sunday(sub_date)
                    updates["cb1_date"] = sub_date
                    updates["current_status"] = f"1st Call Back ({sub_date})"
                elif norm_c_status in ["dissatisfied", "previous service complaint"]:
                    updates["current_status"] = "Dissatisfied - Complaint Pending"
                    if not str(cust_row["complaint_datetime"] or "").strip():
                        updates["complaint_datetime"] = now_str
                    if not str(cust_row["customer_complaints"] or "").strip():
                        updates["customer_complaints"] = remarks or "Dissatisfied"
                    if not str(cust_row["complaint_status"] or "").strip():
                        updates["complaint_status"] = "Dissatisfied - Pending Advisor Action"
                elif norm_c_status == "other dealer service":
                    willing = str(data.get("next_service_willing") or "Yes").strip().lower()
                    ods_raw = str(data.get("other_dealer_service_date") or sub_date or "").strip()
                    ods_dt = parse_date_obj(ods_raw)
                    ods_iso = format_date_iso(ods_dt) if ods_dt else ods_raw
                    if willing == "no":
                        lbl = "Blacklisted - Other Dealer Service (Not Returning)"
                        updates["other_dealer_service_status"] = "Other Dealer Service - Not Returning"
                        updates["blacklist_status"] = lbl
                        updates["dropped_reason"] = lbl
                        svc_l_c = str(cust_row["service_type"] or "").lower()
                        is_1st_f_c = ("first" in svc_l_c or "1st" in svc_l_c) and ("free" in svc_l_c or "periodic" in svc_l_c)
                        updates["current_status"] = f"Pending Audit (Other Dealer: {ods_iso or 'N/A'})" if is_1st_f_c else lbl
                        remarks = f"{remarks} | [Other Dealer Service -> Not Returning -> Blacklisted]".strip(" |")
                    else:
                        updates["other_dealer_service_status"] = "Other Dealer Service"
                        cur_lsd_iso = format_date_iso(parse_date_obj(cust_row["last_service_date"])) or str(cust_row["last_service_date"] or "").strip()
                        if ods_iso and ods_iso != cur_lsd_iso:
                            updates["last_service_date"] = ods_iso
                        svc_l_c = str(cust_row["service_type"] or "").lower()
                        is_1st_f_c = ("first" in svc_l_c or "1st" in svc_l_c) and ("free" in svc_l_c or "periodic" in svc_l_c)
                        if is_1st_f_c:
                            updates["dropped_reason"] = f"Other Dealer Service ({ods_iso or 'N/A'})"
                            updates["current_status"] = f"Pending Audit (Other Dealer: {ods_iso or 'N/A'})"
                        elif ods_dt and (datetime.now().date() - ods_dt).days < 90:
                            def_until = format_date_iso(ods_dt + timedelta(days=90))
                            updates["current_status"] = "Deferred - Within 90 Days"
                            updates["deferred_until"] = def_until
                            updates["excluded_90d_reason"] = "Other Dealer Service (90D Auto Return)"
                            updates["prior_alert_cce"] = str(cust_row["cce_name"] or "").strip()
                        else:
                            updates["current_status"] = f"Other Dealer Service ({ods_iso})" if ods_iso else "Other Dealer Service"
                        remarks = f"{remarks} | [Other Dealer Service -> Returning | Date: {ods_iso or 'N/A'}]".strip(" |")
                elif norm_c_status == "local service":
                    willing = str(data.get("next_service_willing") or "Yes").strip().lower()
                    loc_raw = str(data.get("local_service_date") or sub_date or "").strip()
                    loc_dt = parse_date_obj(loc_raw)
                    loc_iso = format_date_iso(loc_dt) if loc_dt else loc_raw
                    dealer_lsd = str(cust_row["last_service_date"] or "").strip() or "N/A"
                    if willing == "no":
                        updates["not_interested_reason"] = "Customer Not Interested in Service"
                        updates["dropped_reason"] = "Customer Not Interested in Service"
                        svc_l_c = str(cust_row["service_type"] or "").lower()
                        is_1st_f_c = ("first" in svc_l_c or "1st" in svc_l_c) and ("free" in svc_l_c or "periodic" in svc_l_c)
                        updates["current_status"] = "Pending Audit (Local Service - Not Interested)" if is_1st_f_c else "Customer Not Interested in Service"
                        remarks = f"{remarks} | [Local Service -> Not Interested in Company Service]".strip(" |")
                    else:
                        if loc_iso:
                            updates["local_service_date"] = loc_iso
                        if loc_dt and (datetime.now().date() - loc_dt).days < 90:
                            def_until = format_date_iso(loc_dt + timedelta(days=90))
                            updates["current_status"] = "Deferred - Within 90 Days"
                            updates["deferred_until"] = def_until
                            updates["excluded_90d_reason"] = "Local Service (90D Auto Return)"
                            updates["prior_alert_cce"] = str(cust_row["cce_name"] or "").strip()
                        else:
                            updates["current_status"] = f"Local Service ({loc_iso})" if loc_iso else "Local Service"
                        remarks = f"{remarks} | [Local Service: {loc_iso or 'N/A'} | Dealer Last Service: {dealer_lsd}]".strip(" |")
                elif norm_c_status == "out of station":
                    updates["out_of_station_type"] = oos_type
                    if oos_type == "Temporary":
                        from db import shift_date_str_off_sunday
                        sub_date = shift_date_str_off_sunday(sub_date)
                        updates["cb1_date"] = sub_date
                        updates["current_status"] = f"1st Call Back ({sub_date}) - Out of Station (Temporary)"
                    else:
                        lbl = "Blacklisted - Customer Permanently Out of Station"
                        updates["blacklist_status"] = lbl
                        updates["dropped_reason"] = lbl
                        svc_l_c = str(cust_row["service_type"] or "").lower()
                        is_1st_f_c = ("first" in svc_l_c or "1st" in svc_l_c) and ("free" in svc_l_c or "periodic" in svc_l_c)
                        updates["current_status"] = "Pending Audit (Out of Station Permanent)" if is_1st_f_c else lbl
                elif norm_c_status == "wrong number":
                    wn_res = apply_wrong_numbers_from_followup(
                        conn,
                        cust_row,
                        wrong_phones_input=data.get("wrong_phones"),
                        actor_name=actor_actual,
                        actor_role=str(session.get("user_role") or "cce").strip(),
                        notes=remarks,
                        source="Calling Pipeline",
                    )
                    if not wn_res.get("ok"):
                        return jsonify({"status": "error", "message": wn_res.get("message") or "Select wrong number(s)."}), 400
                    if wn_res.get("all_numbers_wrong"):
                        lbl = "Blacklisted - Wrong Number"
                        updates["blacklist_status"] = lbl
                        updates["dropped_reason"] = lbl
                        updates["current_status"] = lbl
                    else:
                        # Only checked wrong number(s) hidden; valid numbers remain -> keep customer active in follow-up!
                        for rk_clr in ("f1_status", "f2_actual", "f2_status", "f3_actual", "f3_status", "contacted_status", "blacklist_status", "dropped_reason"):
                            updates.pop(rk_clr, None)
                        updates["blacklist_status"] = ""
                        if active_round == 1:
                            updates.pop("f1_date", None)
                        blocked_txt = ", ".join(wn_res.get("blocked_now") or [])
                        rem_txt = ", ".join(wn_res.get("remaining_active_mobiles") or [])
                        partial_note = f"[Wrong Number(s) Hidden: {blocked_txt} | Active Valid: {rem_txt}]"
                        remarks = f"{remarks} | {partial_note}".strip(" |") if remarks else partial_note
                elif "not available" in norm_c_status:
                    lbl = "Blacklisted - Customer Not Available"
                    updates["blacklist_status"] = lbl
                    updates["dropped_reason"] = lbl
                    svc_l_c = str(cust_row["service_type"] or "").lower()
                    is_1st_f_c = ("first" in svc_l_c or "1st" in svc_l_c) and ("free" in svc_l_c or "periodic" in svc_l_c)
                    updates["current_status"] = "Pending Audit (Customer Not Available)" if is_1st_f_c else lbl
                elif "sold" in norm_c_status:
                    lbl = "Blacklisted - Vehicle Sold"
                    updates["blacklist_status"] = lbl
                    updates["dropped_reason"] = lbl
                    svc_l_c = str(cust_row["service_type"] or "").lower()
                    is_1st_f_c = ("first" in svc_l_c or "1st" in svc_l_c) and ("free" in svc_l_c or "periodic" in svc_l_c)
                    updates["current_status"] = "Pending Audit (Vehicle Sold)" if is_1st_f_c else lbl
                elif norm_c_status == "vehicle given for service":
                    from db import find_recent_service_jc_for_customer
                    updates["blacklist_status"] = ""
                    updates["contacted_status"] = "Vehicle Given for Service"
                    _f1_iso_c = normalize_date_iso(cust_row["f1_date"] or "")
                    _lsd_iso_c = normalize_date_iso(cust_row["last_service_date"] or "")
                    _min_chk_c = _lsd_iso_c or _f1_iso_c or ""
                    _sv_hit_c = find_recent_service_jc_for_customer(conn, cust_row, min_date_iso=_min_chk_c)
                    if _sv_hit_c:
                        _jc_dt_c = _sv_hit_c["jc_date"]
                        updates["current_status"] = "Service Done"
                        updates["actual_service_date"] = _jc_dt_c
                        updates["last_service_date"] = _jc_dt_c
                        updates["last_service_type"] = _sv_hit_c["service_type"]
                        remarks = f"{remarks} | [Auto-verified JC #{_sv_hit_c['jc_no']} ({_jc_dt_c})]".strip(" |")
                    else:
                        updates["current_status"] = f"Appointment Done - Awaiting S604 ({today_iso})"
                        remarks = f"{remarks} | [Vehicle Given for Service - Awaiting S604]".strip(" |")
                elif "shift" in norm_c_status:
                    lbl = "Blacklisted - Shifting to"
                    updates["blacklist_status"] = lbl
                    updates["dropped_reason"] = lbl
                    svc_l_c = str(cust_row["service_type"] or "").lower()
                    is_1st_f_c = ("first" in svc_l_c or "1st" in svc_l_c) and ("free" in svc_l_c or "periodic" in svc_l_c)
                    updates["current_status"] = "Pending Audit (Shifting)" if is_1st_f_c else lbl
                else:
                    updates["current_status"] = f"Contacted: {contact_status}"
            else:
                updates["contacted_status"] = ""
                updates["blacklist_status"] = ""
                # Non-contactable statuses (Not Reachable, Switch Off, RNR, Cut Call) always auto-sit on Next Day
                due_val = next_day_due_str
                if active_round == 1:
                    updates["f2_due"] = due_val
                    updates["current_status"] = f"2nd Follow-up Due ({due_val}) - {f1_status}"
                elif active_round == 2:
                    updates["f3_due"] = due_val
                    updates["current_status"] = f"3rd Follow-up Due ({due_val}) - {f1_status}"
                else:
                    updates["dropped_reason"] = f"3rd Follow-up {f1_status}"
                    svc_l_c = str(cust_row["service_type"] or "").lower()
                    is_1st_f_c = ("first" in svc_l_c or "1st" in svc_l_c) and ("free" in svc_l_c or "periodic" in svc_l_c)
                    updates["current_status"] = f"Pending Audit (3rd Follow-up {f1_status})" if is_1st_f_c else f"Dropped - {f1_status}"

            if remarks:
                existing_rem = str(cust_row["remarks"] or "").strip()
                updates["remarks"] = (
                    f"{existing_rem}, {remarks}"
                    if existing_rem and existing_rem.lower() != "nan"
                    else remarks
                )

            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )

            _c_action_type = "vehicle_given_awaiting_s604" if (f1_status == "Contacted" and norm_c_status == "vehicle given for service") else f"followup_round_{active_round}"
            log_followup_transition(
                conn,
                cust_row,
                action_type=_c_action_type,
                actor_name=actor_actual,
                actor_role="cce",
                updates_applied=updates,
                notes=remarks or f"Round {active_round}: {f1_status} / {contact_status}".strip(" /"),
                details=timing_meta,
            )

            if pd_payload:
                updated_cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cust_row["id"],)).fetchone()
                sync_pickup_drop_row(conn, updated_cust, pd_payload, allow_external_geo=False)

        return jsonify({
            "status": "success",
            "message": "Follow-up status saved successfully!",
            "pickup_otp": generated_p_otp,
            "drop_otp": generated_d_otp,
            "allocated_technician": assigned_tech,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
