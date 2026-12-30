from datetime import datetime, timedelta
from flask import Blueprint, jsonify, render_template, request, session

from db import (
    BRANCH_LOCATIONS,
    apply_wrong_numbers_from_followup,
    auto_pick_technician_pair,
    build_normalized_phone_list,
    clean_mobile_str,
    compute_earliest_drop_dt,
    compute_next_working_day_10am,
    customer_row_to_sheet_dict,
    db_session,
    detect_request_device_type,
    evaluate_call_timing_and_classify,
    extract_customer_mobiles,
    extract_date_and_slot_12h,
    find_sibling_customer_with_active_appointment,
    format_commitment_window,
    format_time_12h,
    generate_4digit_otp,
    get_booked_slots_for_date,
    get_cce_mobile_mapping,
    get_dynamic_super_admin_whatsapp,
    get_customer_by_ref,
    get_pd_charge_config,
    init_db,
    is_sunday_date,
    is_valid_location_link,
    log_followup_transition,
    normalize_date_iso,
    parse_dt_flexible,
    pd_slot_transaction,
    record_card_open_event,
    sanitize_4digit_otp,
    sync_pickup_drop_row,
    validate_future_horizon,
    validate_not_backdated,
    validate_pd_schedule_slots,
    check_card_mutable,
    check_cce_card_ownership,
    reject_with_misuse_log,
)

callback_bp = Blueprint("callback_bp", __name__)


@callback_bp.route("/callback/<int:row_index>")
def callback_page(row_index):
    return render_template("callback.html", row_index=row_index)


@callback_bp.route("/api/callback/get_customer_details", methods=["GET"])
def get_callback_customer_details():
    row_index = request.args.get("row_index")
    if not row_index:
        return jsonify({"status": "error", "message": "Invalid row index!"}), 400

    init_db()
    try:
        with db_session() as conn, pd_slot_transaction(conn):
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404

            cce_mob_map = get_cce_mobile_mapping(conn)
            cust_data = customer_row_to_sheet_dict(cust_row, cce_mobile_map=cce_mob_map)
            phone_bundle = build_normalized_phone_list(conn, cust_row=cust_row)
            cust_data["extracted_mobiles"] = phone_bundle["active_mobiles"] or extract_customer_mobiles(cust_data)
            cust_data["phone_details"] = phone_bundle["phone_details"]
            cust_data["blocked_wrong_phones"] = phone_bundle["blocked_wrong_phones"]
            cust_data["verified_right_phone"] = phone_bundle["verified_right_phone"]
            cust_data["phone_audit_history"] = phone_bundle["audit_history"]
            cust_data["branch_locations"] = BRANCH_LOCATIONS
            cust_data["pd_charge_config"] = get_pd_charge_config(conn)

            # Resolve customer's registered CCE Mobile
            cce_name = str(cust_data.get("CCE Name") or "").strip()
            cce_mob = str(cust_data.get("CCE Mobile") or "").strip()
            if not cce_mob and cce_name:
                cce_mob = cce_mob_map.get(cce_name.lower(), "")
            cust_data["CCE Mobile"] = cce_mob or get_dynamic_super_admin_whatsapp(conn)
            cust_data["open_event_id"] = record_card_open_event(
                conn,
                cust_row["id"],
                user_name=str(session.get("user_name") or cce_name or "").strip(),
                login_id=str(session.get("login_id") or "").strip(),
                user_role=str(session.get("user_role") or "cce").strip().lower(),
                page_type="callback",
                device_type=detect_request_device_type(request),
            )

        return jsonify({"status": "success", "data": cust_data})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@callback_bp.route("/api/callback/save_status", methods=["POST"])
def save_callback_status():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    cb_status = str(data.get("callback_status", "")).strip()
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

    if not row_index or not cb_status:
        return jsonify({"status": "error", "message": "Missing required fields!"}), 400

    is_cb_same_day_tc = (str(data.get("action_mode") or "").strip().lower() == "same_day_time_change") or (cb_status == "Same-Day Time Change")
    if cb_status == "Appointment Fixed":
        if not selected_branch:
            return jsonify({"status": "error", "message": "Please select Branch!"}), 400
        if pickup_required in ["Yes", "ஆம்"]:
            if type_of_request in ["Pickup Only", "Pickup & Drop"]:
                if not pickup_date or not pickup_time:
                    return jsonify({"status": "error", "message": "Please select Pickup Date and Slot!"}), 400
                if not is_valid_location_link(pickup_location):
                    return reject_with_misuse_log("முதலில் Choose Location (Map) மூலம் Pickup Location தேர்வு செய்யவும்.", "Missing Map Location Link Blocked", customer_id=row_index)
            if type_of_request in ["Drop Only", "Pickup & Drop"]:
                if not drop_date or not drop_time:
                    return jsonify({"status": "error", "message": "Please select Dropping Date and Slot!"}), 400
                if not is_valid_location_link(dropping_location or pickup_location):
                    return reject_with_misuse_log("முதலில் Choose Location (Map) மூலம் Dropping Location தேர்வு செய்யவும்.", "Missing Map Location Link Blocked", customer_id=row_index)
            if type_of_request == "Drop Only" and not sub_date:
                return jsonify({"status": "error", "message": "Please select Appointment Date & Time!"}), 400
        else:
            if not sub_date:
                return jsonify({"status": "error", "message": "Please select Appointment Date & Time!"}), 400
    elif cb_status == "Call Back" and not sub_date:
        return jsonify({"status": "error", "message": "Please select Next Call Back Date & Time!"}), 400
    elif is_cb_same_day_tc and not sub_date:
        return jsonify({"status": "error", "message": "Please select a new Time Slot for Today!"}), 400
    for chk_val, chk_lbl in ((sub_date, "Appointment / Call Back Date"), (pickup_date, "Pickup Date"), (drop_date, "Dropping Date")):
        if chk_val:
            ok_bd, err_bd = validate_not_backdated(chk_val, chk_lbl)
            if not ok_bd:
                return reject_with_misuse_log(err_bd, "Backdated Entry Blocked", customer_id=row_index)
            max_cb_days = 45 if "out of station" in cb_status.lower() else 30
            ok_fh, err_fh = validate_future_horizon(chk_val, chk_lbl, max_days=max_cb_days)
            if not ok_fh:
                return reject_with_misuse_log(err_fh, "Far-Future Date Blocked", customer_id=row_index)
    if cb_status == "Local Service" and str(data.get("next_service_willing") or "Yes").strip().lower() == "no" and len(remarks) < 3:
        return reject_with_misuse_log("Remarks / Reason details are compulsory when Customer is Not Interested!", "Empty Mandatory Remarks Blocked", customer_id=row_index)
    if cb_status in ("Wrong Number", "Vehicle Sold", "Customer Not Available", "Shifting to") and len(remarks) < 3:
        return reject_with_misuse_log(f"Remarks / Reason details are compulsory for {cb_status}!", "Empty Mandatory Remarks Blocked", customer_id=row_index)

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
            if cb_status == "Appointment Fixed":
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
            cur_st_cb_l = str(cust_row["current_status"] or "").strip().lower()
            if not (str(cust_row["cb1_date"] or "").strip() or "call back" in cur_st_cb_l or "out of station" in cur_st_cb_l):
                return reject_with_misuse_log(f"இந்த கார்டு Call Back நிலையில் இல்லை ({cust_row['current_status'] or 'Follow-up Not Started'})!", "Invalid Stage Call Back Blocked", conn=conn, cust_row=cust_row)

            now_dt = datetime.now()
            today_iso = now_dt.strftime("%Y-%m-%d")
            cce_name = str(cust_row["cce_name"] or "").strip() or "CCE"
            actor_actual = str(session.get("user_name") or cce_name or "").strip()
            actual_calling_time = now_dt.strftime("%Y-%m-%d %H:%M:%S")

            non_contact_cb_only = cb_status in (
                "Not Contactable", "Not Reachable", "Switch Off", "Ringing Not Response", "Cut the Call"
            )
            blocked_tm, timing_meta = evaluate_call_timing_and_classify(
                conn,
                cust_row["id"],
                actor_name=actor_actual,
                status_label=cb_status,
                is_non_contactable=non_contact_cb_only,
                open_event_id=data.get("open_event_id"),
                now_dt=now_dt,
            )
            if blocked_tm:
                return reject_with_misuse_log(blocked_tm, "Rapid Non-Contactable Blocked", conn=conn, cust_row=cust_row)

            cb1_status = str(cust_row["cb1_status"] or "").strip()
            cb2_status = str(cust_row["cb2_status"] or "").strip()
            active_cb = 1 if (not cb1_status or cb1_status.lower() == "nan") else (2 if (not cb2_status or cb2_status.lower() == "nan") else 3)

            if active_cb in (2, 3):
                prev_cb_str = str(cust_row["cb2_actual"] if active_cb == 3 else cust_row["cb1_actual"] or "").strip()
                prev_cb_stat = str(cb2_status if active_cb == 3 else cb1_status).strip()
                prev_cb_iso = normalize_date_iso(prev_cb_str)
                prev_cb_dt = parse_dt_flexible(prev_cb_str)
                if prev_cb_stat.lower() == "appointment fixed":
                    return reject_with_misuse_log(
                        f"Appointment already fixed in Call Back #{active_cb - 1}! Cannot log Call Back #{active_cb}.",
                        "Post-Appt Call Back Blocked",
                        conn=conn,
                        cust_row=cust_row,
                    )
                if prev_cb_dt and abs((now_dt - prev_cb_dt).total_seconds()) < 120:
                    return reject_with_misuse_log(
                        "Duplicate / rapid save blocked! Please wait at least 2 minutes before updating Call Back.",
                        "Rapid Duplicate Call Back (<2m) Blocked",
                        conn=conn,
                        cust_row=cust_row,
                    )
                _prev_cb_unreach = any(
                    tok in prev_cb_stat.lower()
                    for tok in ("not contactable", "not reachable", "switch off", "ringing not response", "cut the call")
                )
                _allow_same_day_callback_reply = bool(
                    _prev_cb_unreach
                    and cb_status in ("Appointment Fixed", "Vehicle Given for Service", "Call Back", "Dissatisfied")
                )
                if (not is_cb_same_day_tc) and cb_status != "Appointment Fixed" and (not _allow_same_day_callback_reply) and prev_cb_iso and prev_cb_iso == today_iso:
                    return reject_with_misuse_log(
                        f"ஒரே நாளில் Call Back #{active_cb - 1} மற்றும் Call Back #{active_cb}-ஐ '{cb_status}' செய்ய முடியாது! அடுத்த Call Back தேதியில் முயற்சிக்கவும்.",
                        "Same-Day Call Back Blocked",
                        conn=conn,
                        cust_row=cust_row,
                    )
                if _allow_same_day_callback_reply and prev_cb_iso and prev_cb_iso == today_iso and cb_status in ("Call Back", "Dissatisfied"):
                    remarks = f"{remarks} | [Customer Called Back]".strip(" |") if remarks else "[Customer Called Back]"

            non_contact_or_drop_cb = cb_status in (
                "Not Contactable", "Not Reachable", "Switch Off", "Ringing Not Response", "Cut the Call", "Dropped / Cancelled"
            )
            if non_contact_or_drop_cb:
                cb_due_col = "cb1_date" if active_cb == 1 else ("cb2_date" if active_cb == 2 else "cb3_date")
                cb_due_iso = normalize_date_iso(cust_row[cb_due_col])
                if cb_due_iso and today_iso < cb_due_iso:
                    return reject_with_misuse_log(
                        f"Call Back #{active_cb} தேதி ({cb_due_iso}) இன்னும் வரவில்லை! அந்தத் தேதியிலோ அதற்குப் பிறகோ மட்டுமே '{cb_status}' பதிய முடியும்.",
                        "Before-Due Call Back Blocked",
                        conn=conn,
                        cust_row=cust_row,
                    )

            generated_p_otp = ""
            generated_d_otp = ""
            assigned_tech = ""

            updates = {}
            if selected_branch:
                updates["branch"] = selected_branch
            if custom_address:
                updates["address"] = custom_address
            if custom_landmark:
                updates["landmark"] = custom_landmark

            if is_cb_same_day_tc:
                target_cb_iso = normalize_date_iso(sub_date)
                if not target_cb_iso or target_cb_iso != today_iso:
                    return jsonify({"status": "error", "message": "Same-Day Time Change-க்கு இன்றைய தேதி மட்டுமே அனுமதிக்கப்படும்!"}), 400
                t_cb_dt = parse_dt_flexible(sub_date)
                if not t_cb_dt or t_cb_dt <= now_dt:
                    return jsonify({"status": "error", "message": "கடந்த நேரத்தைத் தேர்ந்தெடுக்க முடியாது! வரவிருக்கும் நேரத்தைத் தேர்ந்தெடுக்கவும்."}), 400
                tc_cnt_cb = conn.execute(
                    "SELECT COUNT(*) FROM followup_activity_logs WHERE customer_id = ? AND action_type = 'same_day_time_change' AND event_date = ?",
                    (cust_row["id"], today_iso),
                ).fetchone()[0]
                if tc_cnt_cb >= 2:
                    return reject_with_misuse_log(
                        "ஒரே நாளில் 2 முறைக்கு மேல் Time Change செய்ய முடியாது! மாற்றம் தேவைப்பட்டால் Call Back / Reschedule செய்யவும்.",
                        "Excess Same-Day Time Change Blocked",
                        conn=conn,
                        cust_row=cust_row,
                    )
                updates["blacklist_status"] = ""
                if active_cb == 1:
                    updates["cb1_date"] = sub_date
                elif active_cb == 2:
                    updates["cb2_date"] = sub_date
                else:
                    updates["cb3_date"] = sub_date
                updates["current_status"] = f"Call Back #{active_cb} (Time Changed: {sub_date})"
            elif cb_status == "Vehicle Given for Service":
                if not data.get("vehicle_given_confirmed"):
                    return jsonify({"status": "error", "message": "வண்டி சர்வீஸ்க்கு வந்துவிட்டதா என்பதை உறுதிப்படுத்தவும் (Confirm before saving)!"}), 400
                from db import find_recent_service_jc_for_customer
                updates["blacklist_status"] = ""
                updates["contacted_status"] = "Vehicle Given for Service"
                if not cb1_status or cb1_status.lower() == "nan":
                    updates["cb1_actual"] = actual_calling_time
                    updates["cb1_status"] = cb_status
                elif not cb2_status or cb2_status.lower() == "nan":
                    updates["cb2_actual"] = actual_calling_time
                    updates["cb2_status"] = cb_status
                else:
                    updates["cb3_actual"] = actual_calling_time
                    updates["cb3_status"] = cb_status
                _f1_iso_cb = normalize_date_iso(cust_row["f1_date"] or "")
                _lsd_iso_cb = normalize_date_iso(cust_row["last_service_date"] or "")
                _sv_hit_cb = find_recent_service_jc_for_customer(conn, cust_row, min_date_iso=_lsd_iso_cb or _f1_iso_cb or "")
                if _sv_hit_cb:
                    _jc_dt_cb = _sv_hit_cb["jc_date"]
                    updates["current_status"] = "Service Done"
                    updates["actual_service_date"] = _jc_dt_cb
                    updates["last_service_date"] = _jc_dt_cb
                    updates["last_service_type"] = _sv_hit_cb["service_type"]
                    remarks = f"{remarks} | [Auto-verified JC #{_sv_hit_cb['jc_no']} ({_jc_dt_cb})]".strip(" |")
                else:
                    updates["current_status"] = f"Appointment Done - Awaiting S604 ({today_iso})"
                    remarks = f"{remarks} | [Vehicle Given for Service - Awaiting S604]".strip(" |")
            elif cb_status == "Wrong Number":
                wn_res = apply_wrong_numbers_from_followup(
                    conn,
                    cust_row,
                    wrong_phones_input=data.get("wrong_phones"),
                    actor_name=actor_actual,
                    actor_role=str(session.get("user_role") or "cce").strip(),
                    notes=remarks,
                    source="Callback Pipeline",
                )
                if not wn_res.get("ok"):
                    return jsonify({"status": "error", "message": wn_res.get("message") or "Select wrong number(s)."}), 400
                if wn_res.get("all_numbers_wrong"):
                    lbl = "Blacklisted - Wrong Number"
                    updates["blacklist_status"] = lbl
                    updates["dropped_reason"] = lbl
                    updates["current_status"] = lbl
                    if not cb1_status or cb1_status.lower() == "nan":
                        updates["cb1_actual"] = actual_calling_time
                        updates["cb1_status"] = cb_status
                    elif not cb2_status or cb2_status.lower() == "nan":
                        updates["cb2_actual"] = actual_calling_time
                        updates["cb2_status"] = cb_status
                    else:
                        updates["cb3_actual"] = actual_calling_time
                        updates["cb3_status"] = cb_status
                else:
                    updates["blacklist_status"] = ""
                    blocked_txt = ", ".join(wn_res.get("blocked_now") or [])
                    rem_txt = ", ".join(wn_res.get("remaining_active_mobiles") or [])
                    partial_note = f"[Wrong Number(s) Hidden: {blocked_txt} | Active Valid: {rem_txt}]"
                    remarks = f"{remarks} | {partial_note}".strip(" |") if remarks else partial_note
            elif cb_status in ("Vehicle Sold", "Customer Not Available", "Shifting to"):
                lbl_map = {
                    "Vehicle Sold": "Blacklisted - Vehicle Sold",
                    "Customer Not Available": "Blacklisted - Customer Not Available",
                    "Shifting to": "Blacklisted - Shifting to",
                }
                lbl = lbl_map[cb_status]
                updates["blacklist_status"] = lbl
                updates["dropped_reason"] = lbl
                updates["current_status"] = lbl
                if not cb1_status or cb1_status.lower() == "nan":
                    updates["cb1_actual"] = actual_calling_time
                    updates["cb1_status"] = cb_status
                elif not cb2_status or cb2_status.lower() == "nan":
                    updates["cb2_actual"] = actual_calling_time
                    updates["cb2_status"] = cb_status
                else:
                    updates["cb3_actual"] = actual_calling_time
                    updates["cb3_status"] = cb_status
            elif cb_status == "Appointment Fixed":
                updates["blacklist_status"] = ""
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
                    if type_of_request in ["Pickup Only", "Pickup & Drop"]:
                        pickup_req_time = f"{pickup_date} {pickup_time}".strip()
                        pickup_commitment = format_commitment_window(pickup_req_time)
                        if not final_appt_dt:
                            final_appt_dt = pickup_req_time
                    if type_of_request in ["Drop Only", "Pickup & Drop"]:
                        drop_req_time = f"{drop_date} {drop_time}".strip()
                        drop_commitment = format_commitment_window(drop_req_time)
                        if not final_appt_dt:
                            final_appt_dt = drop_req_time

                    updates["current_status"] = f"Appointment Fixed (P&D: {final_appt_dt})"
                    if type_of_request in ["Pickup Only", "Pickup & Drop"]:
                        generated_p_otp = client_pickup_otp or generate_4digit_otp()
                    if type_of_request in ["Drop Only", "Pickup & Drop"]:
                        generated_d_otp = client_drop_otp or generate_4digit_otp()
                else:
                    a_d_cb, a_s_cb = extract_date_and_slot_12h(sub_date)
                    ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                        conn,
                        branch=selected_branch,
                        appt_date=a_d_cb,
                        appt_time=a_s_cb,
                        pickup_required=False,
                        exclude_customer_id=cust_row["id"],
                    )
                    if not ok_sch:
                        return jsonify({"status": "error", "message": err_sch}), code_sch
                    updates["current_status"] = f"Appointment Fixed ({final_appt_dt})"

                updates["appointment_date"] = final_appt_dt
                updates["appointment_through"] = "CCE"
                updates["appointment_status"] = "Pending"
                updates["contacted_status"] = "Appointment Fixed"

                if not cb1_status or cb1_status.lower() == "nan":
                    updates["cb1_actual"] = actual_calling_time
                    updates["cb1_status"] = cb_status
                elif not cb2_status or cb2_status.lower() == "nan":
                    updates["cb2_actual"] = actual_calling_time
                    updates["cb2_status"] = cb_status
                else:
                    updates["cb3_actual"] = actual_calling_time
                    updates["cb3_status"] = cb_status
            else:
                updates["blacklist_status"] = ""
                if not cb1_status or cb1_status.lower() == "nan":
                    updates["cb1_actual"] = actual_calling_time
                    updates["cb1_status"] = cb_status
                    if cb_status == "Call Back":
                        from db import shift_date_str_off_sunday
                        sub_date = shift_date_str_off_sunday(sub_date)
                        updates["current_status"] = f"2nd Call Back ({sub_date})"
                        updates["cb2_date"] = sub_date
                    elif cb_status in ("Not Contactable", "Not Reachable", "Switch Off", "Ringing Not Response"):
                        next_day_10 = compute_next_working_day_10am()
                        updates["current_status"] = f"2nd Call Back ({next_day_10})"
                        updates["cb2_date"] = next_day_10
                    elif cb_status == "Dropped / Cancelled":
                        return jsonify({"status": "error", "message": "1st Call Back cannot be Dropped / Cancelled! Choose Reschedule, Not Contactable, or Complaint."}), 400
                    elif cb_status == "Other Dealer Service":
                        willing = str(data.get("next_service_willing") or "Yes").strip().lower()
                        ods_raw = str(data.get("other_dealer_service_date") or sub_date or "").strip()
                        if willing == "no":
                            if not remarks:
                                return jsonify({"status": "error", "message": "Remarks / Reason details are compulsory for Other Dealer Service (Not Returning - Blacklisted)!"}), 400
                            lbl = "Blacklisted - Other Dealer Service (Not Returning)"
                            updates["other_dealer_service_status"] = "Other Dealer Service - Not Returning"
                            updates["blacklist_status"] = lbl
                            updates["dropped_reason"] = lbl
                            svc_l_cb = str(cust_row["service_type"] or "").lower()
                            is_1st_f_cb = ("first" in svc_l_cb or "1st" in svc_l_cb) and ("free" in svc_l_cb or "periodic" in svc_l_cb)
                            updates["current_status"] = f"Pending Audit (Other Dealer: {ods_raw or 'N/A'})" if is_1st_f_cb else lbl
                        else:
                            if ods_raw and ods_raw != str(cust_row["last_service_date"] or "").strip():
                                updates["last_service_date"] = ods_raw
                            updates["other_dealer_service_status"] = "Other Dealer Service"
                            svc_l_cb = str(cust_row["service_type"] or "").lower()
                            is_1st_f_cb = ("first" in svc_l_cb or "1st" in svc_l_cb) and ("free" in svc_l_cb or "periodic" in svc_l_cb)
                            if is_1st_f_cb:
                                updates["dropped_reason"] = f"Other Dealer Service ({ods_raw or 'N/A'})"
                                updates["current_status"] = f"Pending Audit (Other Dealer: {ods_raw or 'N/A'})"
                            else:
                                updates["current_status"] = f"Other Dealer Service ({ods_raw})" if ods_raw else "Other Dealer Service"
                    elif cb_status == "Local Service":
                        willing = str(data.get("next_service_willing") or "Yes").strip().lower()
                        loc_raw = str(data.get("local_service_date") or sub_date or "").strip()
                        if willing == "no":
                            updates["not_interested_reason"] = "Customer Not Interested in Service"
                            updates["dropped_reason"] = "Customer Not Interested in Service"
                            updates["current_status"] = "Customer Not Interested in Service"
                        else:
                            if loc_raw:
                                updates["local_service_date"] = loc_raw
                            updates["current_status"] = f"Local Service ({loc_raw})" if loc_raw else "Local Service"
                elif not cb2_status or cb2_status.lower() == "nan":
                    updates["cb2_actual"] = actual_calling_time
                    updates["cb2_status"] = cb_status
                    if cb_status == "Call Back":
                        from db import shift_date_str_off_sunday
                        sub_date = shift_date_str_off_sunday(sub_date)
                        updates["current_status"] = f"3rd Call Back ({sub_date})"
                        updates["cb3_date"] = sub_date
                    elif cb_status in ("Not Contactable", "Not Reachable", "Switch Off", "Ringing Not Response"):
                        next_day_10 = compute_next_working_day_10am()
                        updates["current_status"] = f"3rd Call Back ({next_day_10})"
                        updates["cb3_date"] = next_day_10
                    elif cb_status == "Dropped / Cancelled":
                        dr_reason = str(data.get("dropped_reason") or "").strip()
                        if not dr_reason:
                            return jsonify({"status": "error", "message": "Please select a Dropped / Cancelled Reason!"}), 400
                        updates["current_status"] = "Appointment Dropped / Cancelled"
                        updates["dropped_reason"] = dr_reason
                else:
                    if cb_status in ("Call Back", "Not Contactable", "Not Reachable", "Switch Off", "Ringing Not Response"):
                        return jsonify({"status": "error", "message": "3rd Call Back cannot be rescheduled! Choose Appointment Fixed, Dropped / Cancelled (with Reason), or Customer Complaint."}), 400
                    if cb_status == "Dropped / Cancelled":
                        dr_reason = str(data.get("dropped_reason") or "").strip()
                        if not dr_reason:
                            return jsonify({"status": "error", "message": "Please select a Dropped / Cancelled Reason!"}), 400
                        updates["dropped_reason"] = dr_reason
                    else:
                        updates["dropped_reason"] = f"3rd Call Back {cb_status}"
                    updates["cb3_actual"] = actual_calling_time
                    updates["cb3_status"] = cb_status
                    updates["current_status"] = "Appointment Dropped / Cancelled"

            if remarks:
                existing_rem = str(cust_row["remarks"] or "").strip()
                updates["remarks"] = (
                    f"{existing_rem}, {remarks}"
                    if existing_rem and existing_rem.lower() != "nan"
                    else remarks
                )

            updates["updated_at"] = actual_calling_time
            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
            _log_details = dict(timing_meta or {})
            if cb_status == "Call Back" and sub_date:
                _log_details["target_cb_date"] = normalize_date_iso(sub_date) or str(sub_date)[:10]
            _cb_act_type = "same_day_time_change" if is_cb_same_day_tc else ("vehicle_given_awaiting_s604" if cb_status == "Vehicle Given for Service" else "callback_update")
            log_followup_transition(
                conn,
                cust_row,
                action_type=_cb_act_type,
                actor_name=actor_actual,
                actor_role="cce",
                updates_applied=updates,
                notes=remarks or cb_status,
                details=_log_details,
            )

            # Refresh customer row before creating pickup_drop row (no inbuilt/pre-allocated staff)
            if cb_status == "Appointment Fixed" and pickup_required in ["Yes", "ஆம்"]:
                updated_cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cust_row["id"],)).fetchone()
                assigned_tech = ""

                def _opt_num(val):
                    try:
                        return float(val) if val not in (None, "") else None
                    except Exception:
                        return None

                pd_updates = {
                    "created_at": actual_calling_time,
                    "source": f"Through CCE ({cce_name})",
                    "branch": selected_branch,
                    "vehicle_condition": vehicle_condition,
                    "type_of_request": type_of_request,
                    "pickup_req_time": pickup_req_time,
                    "drop_req_time": drop_req_time,
                    "pickup_commitment_time": pickup_commitment,
                    "drop_commitment_time": drop_commitment,
                    "pickup_location": pickup_location,
                    "dropping_location": dropping_location if type_of_request == "Pickup & Drop" else (dropping_location if type_of_request == "Drop Only" else ""),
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
                sync_pickup_drop_row(conn, updated_cust, pd_updates, allow_external_geo=False)

        return jsonify({
            "status": "success",
            "message": "Call Back status saved successfully!",
            "pickup_otp": generated_p_otp,
            "drop_otp": generated_d_otp,
            "allocated_technician": assigned_tech,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
