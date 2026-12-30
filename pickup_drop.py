from datetime import datetime, timedelta
from flask import Blueprint, jsonify, render_template, request, session
from security import otp_limiter

from db import (
    ALL_TIME_SLOTS,
    BRANCH_LOCATIONS,
    get_dealer_branch_locations,
    build_normalized_phone_list,
    build_pd_duty_sig,
    clean_mobile_str,
    compose_pickup_otp_messages,
    compute_earliest_drop_dt,
    customer_row_to_sheet_dict,
    db_session,
    extract_customer_mobiles,
    extract_date_and_slot_12h,
    extract_tech_contacts,
    format_commitment_window,
    format_time_12h,
    generate_4digit_otp,
    get_advisor_mobile_mapping,
    get_booked_slots_for_date,
    get_customer_by_ref,
    get_existing_pickup_row,
    get_pd_charge_config,
    get_place_display_for_location,
    get_tech_mobile_lookup,
    init_db,
    is_sunday_date,
    is_valid_location_link,
    log_followup_transition,
    normalize_branch_label,
    now_ist_str,
    parse_dt_flexible,
    pd_slot_transaction,
    pick_next_advisor_round_robin,
    reject_with_misuse_log,
    round_charge_clean,
    round_km_half_up,
    sync_pickup_drop_row,
    validate_future_horizon,
    validate_not_backdated,
    validate_pd_schedule_slots,
)
from security import customer_link_sig

pickup_drop_bp = Blueprint("pickup_drop_bp", __name__)


def _fmt_pd_msg_dt(raw_val):
    s = str(raw_val or "").strip()
    if not s:
        return ""
    import re as _re
    if _re.search(r"\b(AM|PM)\b", s, _re.IGNORECASE):
        return _re.sub(r"^(\d{4})-(\d{2})-(\d{2})", r"\3-\2-\1", s)
    dt = parse_dt_flexible(s)
    if dt:
        return dt.strftime("%d-%m-%Y %I:%M %p")
    return s


def _compose_pd_messages(pd_row, cust_dict, adv_name="", adv_mob="", tech_name="", branch_name=""):
    """Build both advisor and customer WhatsApp/SMS ready messages."""
    c_nm = cust_dict.get("Customer Name") or "Customer"
    v_no = cust_dict.get("Regn. No") or cust_dict.get("Frame Number") or ""
    m_nm = cust_dict.get("Model") or "Vehicle"
    mobs = extract_customer_mobiles(cust_dict)
    c_mob = mobs[0] if mobs else ""
    pr = pd_row or {}
    req_t = str(pr.get("type_of_request") or pr.get("revised_request_type") or "Pickup & Drop").strip().lower()
    is_p_only = req_t == "pickup only"
    p_dt_disp = _fmt_pd_msg_dt(
        pr.get("pickup_verified_time")
        or pr.get("actual_pickup_time")
        or pr.get("pickup_commitment_time")
        or pr.get("pickup_req_time")
    )
    d_dt_disp = "" if is_p_only else _fmt_pd_msg_dt(
        pr.get("drop_commitment_time") or pr.get("drop_req_time")
    )
    msgs = compose_pickup_otp_messages(
        pd_row,
        otp_code=pr.get("pickup_otp", ""),
        tech_names=tech_name or pr.get("allocated_technician", ""),
    )
    adv_dt_lines = ""
    if p_dt_disp:
        adv_dt_lines += f"\n• Pickup நேரம்: {p_dt_disp}"
    if d_dt_disp:
        adv_dt_lines += f"\n• டெலிவரி (Delivery) நேரம்: {d_dt_disp}"
    adv_msg = (
        f"ADVISOR PICKUP ALERT\n"
        f"• வாடிக்கையாளர்: {c_nm}\n"
        f"• வண்டி எண்: {v_no}\n"
        f"• மாடல்: {m_nm}\n"
        f"• மொபைல்: {c_mob}\n"
        f"• கிளை: {branch_name} | Technician: {tech_name or 'Assigned'}"
        f"{adv_dt_lines}\n\n"
        f"இந்த வண்டி Pickup செய்யப்பட்டு OTP உறுதி செய்யப்பட்டுவிட்டது. ஷோரூமுக்கு வந்தவுடன் வாடிக்கையாளரைத் தொடர்பு கொண்டு Job Card உருவாக்கவும்."
    ).strip()
    cust_dt_lines = ""
    if p_dt_disp:
        cust_dt_lines += f"\n• Pickup நேரம்: {p_dt_disp}"
    if d_dt_disp:
        cust_dt_lines += f"\n• டெலிவரி (Delivery) நேரம்: {d_dt_disp}"
    from db import get_dealer_branding
    _comp_ta = get_dealer_branding().get("company_name_tamil") or "ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி."
    cust_msg = (
        f"வணக்கம் {c_nm}, தங்களது {m_nm} ({v_no}) வாகனம் சர்வீஸுக்காக Pickup செய்யப்பட்டு OTP உறுதி செய்யப்பட்டுவிட்டது."
        f"{cust_dt_lines}\n"
        f"வாகனம் {branch_name} ஷோரூமுக்கு வந்தவுடன் எங்களது சர்வீஸ் அட்வைசர் {adv_name or 'Service Advisor'}"
        f"{' (' + adv_mob + ')' if adv_mob else ''} உங்களை விரைவில் தொடர்பு கொள்வார்.\n\n"
        f"நன்றி,\n{_comp_ta}"
    ).strip()
    return adv_msg or msgs["technician_message"], cust_msg or msgs["customer_message"]


@pickup_drop_bp.route("/pickup_drop/<int:row_index>")
def pickup_drop_page(row_index):
    return render_template("pickup_drop.html", row_index=row_index)


@pickup_drop_bp.route("/api/pickup_drop/details", methods=["GET"])
def get_pickup_drop_details():
    row_index = request.args.get("row_index")
    if not row_index:
        return jsonify({"status": "error", "message": "Invalid row index!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer record not found!"}), 404

            cust_dict = customer_row_to_sheet_dict(cust_row)
            tech_lookup = get_tech_mobile_lookup(conn)
            adv_mob_map = get_advisor_mobile_mapping(conn)
            pd_row = get_existing_pickup_row(conn, cust_row)
            phone_bundle = build_normalized_phone_list(conn, cust_row=cust_row, pd_row=pd_row)
            mobiles = phone_bundle.get("active_mobiles") or extract_customer_mobiles(cust_dict)
            duty_sig = build_pd_duty_sig(pd_row, cust_row["id"], cust_branch=cust_row["branch"])

            cust_name = cust_dict.get("Customer Name") or ""
            reg_no = cust_dict.get("Regn. No") or ""
            frame_no = cust_dict.get("Frame Number") or ""
            model = cust_dict.get("Model") or ""
            addr_val = cust_dict.get("Address") or ""
            land_val = cust_dict.get("Near By Land Mark") or ""
            branch_val = cust_dict.get("Branch") or ""
            appt_date_val = cust_dict.get("Appointment Date") or ""
            appt_through_val = cust_dict.get("Appointment Creation Through") or ""
            cur_status_val = cust_dict.get("Current Status") or ""
            remarks_val = cust_dict.get("Remarks") or ""

            if pd_row:
                pr = dict(pd_row)
                p_req = str(pr.get("pickup_req_time") or pr.get("revised_pickup_req_date") or "").strip()
                d_req = str(pr.get("drop_req_time") or "").strip()
                p_comm_raw = str(pr.get("pickup_commitment_time") or pr.get("revised_pickup_commitment_date") or "").strip()
                d_comm_raw = str(pr.get("drop_commitment_time") or "").strip()

                raw_src = str(pr.get("revised_created_through") or pr.get("source") or appt_through_val or (
                    "Online" if "online" in cur_status_val.lower() else "CCE"
                )).strip()
                conf_st = str(pr.get("booking_confirmation_status") or (
                    "Confirmed" if "cce" in raw_src.lower() else "Pending"
                )).strip()
                req_t_val = str(pr.get("type_of_request") or pr.get("revised_request_type") or "Pickup & Drop").strip()
                is_p_only = req_t_val.lower() == "pickup only"

                p_comm = format_commitment_window(p_comm_raw or p_req) if (conf_st.lower() == "confirmed" or "cce" in raw_src.lower()) else ""
                d_comm = "" if is_p_only else (format_commitment_window(d_comm_raw or d_req) if (conf_st.lower() == "confirmed" or "cce" in raw_src.lower()) else "")

                alloc_tech_str = str(pr.get("allocated_technician") or "").strip()
                alloc_drop_str = str(pr.get("allocated_drop_person") or "").strip()
                tech_contacts_bundle = extract_tech_contacts(conn, alloc_tech_str, alloc_drop_str, tech_lookup=tech_lookup)
                first_tech_mob = (tech_contacts_bundle["pickup"][0]["mobile"] if tech_contacts_bundle["pickup"] else "")
                raw_share_targets = []
                if pr.get("duty_card_share_targets_json"):
                    try:
                        import json as _json
                        raw_share_targets = _json.loads(pr["duty_card_share_targets_json"])
                    except Exception:
                        raw_share_targets = []

                alloc_adv_str = str(pr.get("allocated_advisor") or "").strip()
                adv_mob = adv_mob_map.get(alloc_adv_str.lower(), "") if alloc_adv_str else ""

                raw_p_loc = str(pr.get("pickup_location") or "").strip()
                raw_d_loc = str(pr.get("dropping_location") or "").strip()

                p_place = str(pr.get("pickup_place_name") or "").strip()
                if not p_place and raw_p_loc:
                    p_place = get_place_display_for_location(raw_p_loc, allow_external=True)
                    if p_place:
                        conn.execute("UPDATE pickup_drop SET pickup_place_name = ? WHERE id = ?", (p_place, pr["id"]))

                d_place = ""
                if not is_p_only:
                    d_place = str(pr.get("drop_place_name") or "").strip()
                    if not d_place and (raw_d_loc or raw_p_loc):
                        d_place = get_place_display_for_location(raw_d_loc or raw_p_loc, allow_external=True)
                        if d_place:
                            conn.execute("UPDATE pickup_drop SET drop_place_name = ? WHERE id = ?", (d_place, pr["id"]))

                pd_info = {
                    "pd_row_index": pr["id"],
                    "branch": branch_val or str(pr.get("branch") or ""),
                    "type_of_request": req_t_val,
                    "vehicle_condition": str(pr.get("vehicle_condition") or "Running Condition"),
                    "source": raw_src,
                    "booking_confirmation_status": conf_st,
                    "pickup_location": raw_p_loc,
                    "dropping_location": raw_d_loc,
                    "pickup_place_name": p_place or "இடம் தேர்வு செய்யப்படவில்லை",
                    "drop_place_name": d_place if not is_p_only else "",
                    "pickup_req": p_req,
                    "drop_req": "" if is_p_only else d_req,
                    "pickup_commitment": p_comm,
                    "drop_commitment": d_comm,
                    "pickup_status": str(pr.get("pickup_status") or "Pending"),
                    "drop_status": "N/A" if is_p_only else str(pr.get("drop_status") or "Pending"),
                    "allocated_person": alloc_tech_str,
                    "allocated_drop_person": alloc_drop_str,
                    "pd_mode": str(pr.get("pd_mode") or "pair").strip().lower(),
                    "first_tech_mobile": first_tech_mob,
                    "tech_contacts": tech_contacts_bundle["pickup"],
                    "drop_tech_contacts": tech_contacts_bundle["drop"],
                    "duty_card_shared_at": str(pr.get("duty_card_shared_at") or "").strip(),
                    "duty_card_shared_by": str(pr.get("duty_card_shared_by") or "").strip(),
                    "drop_duty_card_shared_at": str(pr.get("drop_duty_card_shared_at") or "").strip(),
                    "drop_duty_card_shared_by": str(pr.get("drop_duty_card_shared_by") or "").strip(),
                    "duty_card_share_targets": raw_share_targets,
                    "allocated_advisor": alloc_adv_str,
                    "advisor_mobile": adv_mob,
                    "advisor_status": str(pr.get("advisor_assigned_status") or ""),
                    "allow_revised": str(pr.get("allow_revised") or "Yes"),
                    "pickup_otp": str(pr.get("pickup_otp") or ""),
                    "drop_otp": "" if is_p_only else str(pr.get("drop_otp") or ""),
                    "pickup_otp_status": str(pr.get("pickup_otp_status") or ""),
                    "drop_otp_status": str(pr.get("drop_otp_status") or ""),
                    "pickup_otp_msg_sent": bool(int(pr.get("pickup_otp_msg_sent") or 0)),
                    "pickup_otp_msg_sent_at": str(pr.get("pickup_otp_msg_sent_at") or ""),
                    "pickup_otp_msg_sent_by": str(pr.get("pickup_otp_msg_sent_by") or ""),
                    "drop_otp_msg_sent": bool(int(pr.get("drop_otp_msg_sent") or 0)),
                    "drop_otp_msg_sent_at": str(pr.get("drop_otp_msg_sent_at") or ""),
                    "drop_otp_msg_sent_by": str(pr.get("drop_otp_msg_sent_by") or ""),
                    "pickup_km": str(round_km_half_up(pr.get("pickup_km") or 0)),
                    "drop_km": str(round_km_half_up(pr.get("drop_km") or 0)),
                    "pickup_charge": str(round_charge_clean(pr.get("pickup_charge") or 0)),
                    "drop_charge": str(round_charge_clean(pr.get("drop_charge") or 0)),
                    "total_pd_charge": str(round_charge_clean(pr.get("total_pd_charge") or 0)),
                    "revised_charge": str(pr.get("revised_charge") or ""),
                    "delay_reason": str(pr.get("delay_reason") or ""),
                    "address": str(pr.get("address") or addr_val),
                    "landmark": str(pr.get("landmark") or land_val),
                    "advisor_message": "",
                    "customer_message": "",
                }
                p_otp_ok = str(pr.get("pickup_otp_status") or "").strip().lower() == "verified"
                p_st_ok = str(pr.get("pickup_status") or "").strip().lower() in ("done", "picked up")
                if p_otp_ok or p_st_ok:
                    from db import get_dealer_branding
                    _pd_def_br = ((get_dealer_branding(conn).get("effective_branches") or [{}])[0].get("name")) or "Rathinam Nagar"
                    br_msg = normalize_branch_label(pd_info["branch"] or _pd_def_br) or _pd_def_br
                    a_msg_g, c_msg_g = _compose_pd_messages(
                        pr,
                        cust_dict,
                        adv_name=alloc_adv_str,
                        adv_mob=adv_mob,
                        tech_name=alloc_tech_str,
                        branch_name=br_msg,
                    )
                    pd_info["advisor_message"] = a_msg_g
                    pd_info["customer_message"] = c_msg_g
            else:
                raw_src = appt_through_val or ("Online" if "online" in cur_status_val.lower() else "CCE")
                conf_st = "Confirmed" if "cce" in raw_src.lower() else "Pending"
                pd_info = {
                    "pd_row_index": None,
                    "branch": branch_val,
                    "type_of_request": "Pickup & Drop",
                    "vehicle_condition": "Running Condition",
                    "source": raw_src,
                    "booking_confirmation_status": conf_st,
                    "pickup_location": "",
                    "dropping_location": "",
                    "pickup_place_name": "இடம் தேர்வு செய்யப்படவில்லை",
                    "drop_place_name": "இடம் தேர்வு செய்யப்படவில்லை",
                    "pickup_req": appt_date_val,
                    "drop_req": "",
                    "pickup_commitment": format_commitment_window(appt_date_val) if conf_st == "Confirmed" else "",
                    "drop_commitment": "",
                    "pickup_status": "Pending",
                    "drop_status": "Pending",
                    "allocated_person": "",
                    "allocated_drop_person": "",
                    "pd_mode": "pair",
                    "first_tech_mobile": "",
                    "tech_contacts": [],
                    "drop_tech_contacts": [],
                    "duty_card_shared_at": "",
                    "duty_card_shared_by": "",
                    "drop_duty_card_shared_at": "",
                    "drop_duty_card_shared_by": "",
                    "duty_card_share_targets": [],
                    "allocated_advisor": "",
                    "advisor_mobile": "",
                    "advisor_status": "",
                    "allow_revised": "Yes",
                    "pickup_otp": "",
                    "drop_otp": "",
                    "pickup_otp_status": "",
                    "drop_otp_status": "",
                    "pickup_otp_msg_sent": False,
                    "pickup_otp_msg_sent_at": "",
                    "pickup_otp_msg_sent_by": "",
                    "drop_otp_msg_sent": False,
                    "drop_otp_msg_sent_at": "",
                    "drop_otp_msg_sent_by": "",
                    "pickup_km": "0",
                    "drop_km": "0",
                    "pickup_charge": "0",
                    "drop_charge": "0",
                    "total_pd_charge": "0",
                    "revised_charge": "",
                    "delay_reason": "",
                    "address": addr_val,
                    "landmark": land_val,
                }

        return jsonify({
            "status": "success",
            "data": {
                "row_index": cust_row["id"],
                "link_sig": customer_link_sig(cust_row["id"]),
                "duty_sig": duty_sig,
                "duty_card_url": f"/tech_duty/{cust_row['id']}?stage=pickup&s={duty_sig}",
                "pickup_duty_url": f"/tech_duty/{cust_row['id']}?stage=pickup&s={duty_sig}",
                "drop_duty_url": f"/tech_duty/{cust_row['id']}?stage=drop&s={duty_sig}",
                "confirmed_pickup_phone": phone_bundle.get("confirmed_pickup_phone") or "",
                "customer_name": cust_name or "N/A",
                "mobiles": mobiles,
                "phone_details": phone_bundle.get("phone_details") or [],
                "blocked_wrong_phones": phone_bundle.get("blocked_wrong_phones") or [],
                "verified_right_phone": phone_bundle.get("verified_right_phone") or "",
                "mobile": mobiles[0] if mobiles else "N/A",
                "model": model or "N/A",
                "reg_no": reg_no,
                "frame_no": frame_no,
                "vehicle_id": reg_no or frame_no or "N/A",
                "appointment_date": appt_date_val,
                "current_status": cur_status_val,
                "remarks": remarks_val,
                "branch_locations": get_dealer_branch_locations(),
                **pd_info,
            },
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@pickup_drop_bp.route("/api/pickup_drop/update", methods=["POST"])
def update_pickup_drop_record():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    branch_val = str(data.get("branch", "")).strip()
    allocated_person = str(data.get("allocated_person", "")).strip()
    allocated_drop_person = str(data.get("allocated_drop_person", "")).strip()
    pd_mode = str(data.get("pd_mode", "")).strip().lower()
    travel_mode = str(data.get("travel_mode", "")).strip()
    pickup_status = str(data.get("pickup_status", "")).strip()
    drop_status = str(data.get("drop_status", "")).strip()
    allow_revised = str(data.get("allow_revised_pickup_drop", "")).strip()
    reschedule_dt = str(data.get("reschedule_dt", "")).strip()
    reschedule_slot = str(data.get("reschedule_slot", "")).strip()
    remarks = str(data.get("remarks", "")).strip()
    delay_reason = str(data.get("delay_reason", "")).strip()
    otp_action = str(data.get("otp_action", "")).strip().lower()
    entered_otp = str(data.get("entered_otp", "")).strip()
    revised_charge = str(data.get("revised_charge", "")).strip()
    pickup_location = str(data.get("pickup_location", "")).strip()
    dropping_location = str(data.get("dropping_location", "")).strip()
    vehicle_condition = str(data.get("vehicle_condition", "")).strip()
    type_of_request = str(data.get("type_of_request", "")).strip()
    confirmed_pickup_phone = clean_mobile_str(data.get("confirmed_pickup_phone", ""))
    confirm_booking_flag = bool(data.get("confirm_booking", False))

    if not row_index:
        return jsonify({"status": "error", "message": "Invalid row index!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer record not found!"}), 404

            now_str = now_ist_str()
            final_alloc_str = allocated_person
            if travel_mode == "Bus" and allocated_person and "Bus" not in allocated_person:
                final_alloc_str = f"{allocated_person} (Bus)"

            cust_updates = {"updated_at": now_str}
            if branch_val:
                cust_updates["branch"] = branch_val
            if remarks:
                existing_rem = str(cust_row["remarks"] or "").strip()
                cust_updates["remarks"] = (
                    f"{existing_rem} | {remarks}"
                    if existing_rem and existing_rem.lower() != "nan"
                    else remarks
                )

            full_resched_str = ""
            resched_stage = ""
            if reschedule_dt:
                ok_bd, err_bd = validate_not_backdated(reschedule_dt, "Reschedule Date")
                if not ok_bd:
                    return reject_with_misuse_log(err_bd, "Backdated Entry Blocked", conn=conn, cust_row=cust_row)
                ok_fh, err_fh = validate_future_horizon(reschedule_dt, "Reschedule Date", max_days=30)
                if not ok_fh:
                    return reject_with_misuse_log(err_fh, "Far-Future Date Blocked", conn=conn, cust_row=cust_row)
                full_resched_str = f"{reschedule_dt} {reschedule_slot}".strip()
                has_r1 = bool(str(cust_row["resched_1_date"] or "").strip())
                cust_updates["appointment_date"] = full_resched_str
                if not has_r1:
                    resched_stage = "1st"
                    cust_updates["appointment_status"] = "Not Done"
                    cust_updates["appointment_calling_date"] = now_str
                    cust_updates["resched_1_date"] = full_resched_str
                    cust_updates["resched_1_status"] = "Pending"
                    cust_updates["current_status"] = f"1st Reschedule (P&D: {full_resched_str})"
                else:
                    resched_stage = "2nd"
                    cust_updates["resched_1_status"] = "Not Done"
                    cust_updates["resched_1_calling_date"] = now_str
                    cust_updates["resched_2_date"] = full_resched_str
                    cust_updates["current_status"] = f"2nd Reschedule (P&D: {full_resched_str})"
            elif any(k in (pickup_status + " " + drop_status).lower() for k in ["drop", "cancel"]):
                cust_updates["current_status"] = "Appointment Dropped / Cancelled"

            out_p_otp = ""
            out_d_otp = ""
            out_p_km = 0
            out_d_km = 0
            out_p_chg = 0
            out_d_chg = 0
            out_tot_chg = 0
            out_p_comm = ""
            out_d_comm = ""
            out_conf_status = ""
            out_adv_name = ""
            out_adv_mob = ""
            out_adv_msg = ""
            out_cust_msg = ""
            otp_verified_flag = False

            adv_mob_map = get_advisor_mobile_mapping(conn)
            pd_row = get_existing_pickup_row(conn, cust_row)
            cfg = get_pd_charge_config(conn)

            if pd_row or confirm_booking_flag or otp_action or pickup_location or dropping_location or final_alloc_str:
                from db import get_dealer_branding
                _pd_def_br2 = ((get_dealer_branding(conn).get("effective_branches") or [{}])[0].get("name")) or "Rathinam Nagar"
                active_br = normalize_branch_label(
                    branch_val or (pd_row["branch"] if pd_row else "") or str(cust_row["branch"] or _pd_def_br2).strip() or _pd_def_br2
                ) or _pd_def_br2
                # Strict branch validation for manual technician/drop person updates
                if final_alloc_str or allocated_drop_person:
                    t_rows = conn.execute("SELECT name, branch FROM technicians").fetchall()
                    t_br_map = {str(t["name"] or "").strip().lower(): normalize_branch_label(t["branch"] or "") for t in t_rows}
                    for raw_fld in (final_alloc_str, allocated_drop_person):
                        for nm in [x.strip() for x in str(raw_fld or "").replace("(Bus)", "").split(",") if x.strip()]:
                            nm_br = t_br_map.get(nm.lower(), "")
                            if nm_br and nm_br.lower() != active_br.lower():
                                return jsonify({
                                    "status": "error",
                                    "message": f"Strict Branch Rule: '{nm}' ({nm_br}) cannot be assigned to {active_br} vehicle!",
                                }), 400
                active_req_type = type_of_request or (pd_row["type_of_request"] if pd_row else "") or "Pickup & Drop"
                is_p_only = active_req_type.strip().lower() == "pickup only"

                active_p_loc = pickup_location or (pd_row["pickup_location"] if pd_row else "") or ""
                active_d_loc = dropping_location or (pd_row["dropping_location"] if pd_row else "") or (active_p_loc if not is_p_only else "")

                if confirm_booking_flag:
                    if not is_valid_location_link(active_p_loc):
                        return jsonify({"status": "error", "message": "முதலில் Choose Location (Map) மூலம் Pickup Location தேர்வு செய்யவும்."}), 400
                    if not is_p_only and not is_valid_location_link(active_d_loc):
                        return jsonify({"status": "error", "message": "முதலில் Choose Location (Map) மூலம் Dropping Location தேர்வு செய்யவும்."}), 400

                pd_updates = {"branch": active_br, "type_of_request": active_req_type}
                if confirmed_pickup_phone:
                    pd_updates["confirmed_pickup_phone"] = confirmed_pickup_phone
                if vehicle_condition:
                    pd_updates["vehicle_condition"] = vehicle_condition
                if final_alloc_str:
                    pd_updates["allocated_technician"] = final_alloc_str
                if allocated_drop_person:
                    pd_updates["allocated_drop_person"] = allocated_drop_person
                if pd_mode in ("single", "pair"):
                    pd_updates["pd_mode"] = pd_mode
                if allow_revised:
                    pd_updates["allow_revised"] = allow_revised
                sess_role_pd = str(session.get("user_role") or "").strip().lower()
                if (pickup_status.lower() in ("done", "completed") or drop_status.lower() in ("done", "completed")) and not otp_action and sess_role_pd not in ("super_admin", "admin"):
                    return reject_with_misuse_log("OTP சரிபார்ப்பு இல்லாமல் Pickup/Drop Status-ஐ Done என மாற்ற முடியாது!", "P&D Delivery Without OTP Blocked", status_code=403, conn=conn, cust_row=cust_row)
                if pickup_status:
                    pd_updates["pickup_status"] = pickup_status
                if drop_status:
                    pd_updates["drop_status"] = drop_status
                if revised_charge:
                    pd_updates["revised_charge"] = revised_charge
                if "delay_reason" in data or delay_reason:
                    pd_updates["delay_reason"] = delay_reason
                if active_p_loc:
                    pd_updates["pickup_location"] = active_p_loc
                if active_d_loc and not is_p_only:
                    pd_updates["dropping_location"] = active_d_loc

                if full_resched_str:
                    ex_req_t = str((pd_row["type_of_request"] if pd_row else "") or "Pickup & Drop").strip()
                    d_resched_dt = str(data.get("drop_reschedule_date") or "").strip()
                    d_resched_slot = str(data.get("drop_reschedule_slot") or "").strip()
                    d_full_str = ""
                    auto_shifted_drop = False
                    if ex_req_t.lower() != "pickup only":
                        if d_resched_dt and d_resched_slot:
                            d_full_str = f"{d_resched_dt} {d_resched_slot}".strip()
                        else:
                            old_dd, old_ds = extract_date_and_slot_12h(str((pd_row["drop_req_time"] if pd_row else "") or ""))
                            p_dt_obj = parse_dt_flexible(full_resched_str)
                            old_d_obj = parse_dt_flexible(f"{old_dd} {old_ds}") if (old_dd and old_ds) else None
                            if old_d_obj and p_dt_obj and old_d_obj >= (p_dt_obj + timedelta(hours=3)):
                                d_resched_dt, d_resched_slot = old_dd, old_ds
                            elif p_dt_obj:
                                shifted_d = compute_earliest_drop_dt(p_dt_obj)
                                d_resched_dt = shifted_d.strftime("%Y-%m-%d")
                                d_resched_slot = shifted_d.strftime("%I:%M %p")
                                if d_resched_slot not in ALL_TIME_SLOTS:
                                    d_resched_slot = ALL_TIME_SLOTS[-1] if shifted_d.hour >= 19 else ALL_TIME_SLOTS[0]
                                d_full_str = f"{d_resched_dt} {d_resched_slot}"
                                auto_shifted_drop = True
                    with pd_slot_transaction(conn):
                        ok_sch, err_sch, code_sch = validate_pd_schedule_slots(
                            conn,
                            branch=active_br,
                            pickup_date=reschedule_dt,
                            pickup_time=reschedule_slot,
                            drop_date=d_resched_dt,
                            drop_time=d_resched_slot,
                            pickup_required=True,
                            type_of_request=ex_req_t,
                            exclude_customer_id=cust_row["id"],
                        )
                        if not ok_sch and auto_shifted_drop and "Dropping slot" in str(err_sch):
                            booked_d_set = set(get_booked_slots_for_date(conn, d_resched_dt, active_br, exclude_customer_id=cust_row["id"]))
                            cand_slots = [s for s in ALL_TIME_SLOTS if s not in booked_d_set and (d_resched_slot not in ALL_TIME_SLOTS or ALL_TIME_SLOTS.index(s) >= ALL_TIME_SLOTS.index(d_resched_slot))]
                            if cand_slots:
                                d_resched_slot = cand_slots[0]
                                d_full_str = f"{d_resched_dt} {d_resched_slot}"
                                ok_sch = True
                        if not ok_sch:
                            return jsonify({"status": "error", "message": err_sch}), code_sch
                        p_comm = format_commitment_window(full_resched_str)
                        if pd_row and str(pd_row["resched_1_pickup_date"] or "").strip():
                            pd_updates["resched_2_pickup_date"] = full_resched_str
                            pd_updates["resched_2_pickup_commitment"] = p_comm
                            pd_updates["resched_2_pickup_status"] = "Pending"
                        else:
                            pd_updates["resched_1_pickup_date"] = full_resched_str
                            pd_updates["resched_1_pickup_commitment"] = p_comm
                            pd_updates["resched_1_pickup_status"] = "Pending"
                        pd_updates["pickup_req_time"] = full_resched_str
                        pd_updates["pickup_commitment_time"] = p_comm
                        if d_full_str:
                            pd_updates["drop_req_time"] = d_full_str
                            pd_updates["drop_commitment_time"] = format_commitment_window(d_full_str)
                        conn.execute(
                            "UPDATE customers SET appointment_date = ? WHERE id = ?",
                            (full_resched_str, cust_row["id"]),
                        )
                        pd_id, pd_saved = sync_pickup_drop_row(conn, cust_row, pd_updates, pd_charge_config=cfg, allow_external_geo=False)
                else:
                    # Sync locations / charges first
                    pd_id, pd_saved = sync_pickup_drop_row(conn, cust_row, pd_updates, pd_charge_config=cfg, allow_external_geo=False)

                out_p_km = round_km_half_up(pd_saved.get("pickup_km") or 0)
                out_d_km = round_km_half_up(pd_saved.get("drop_km") or 0)
                out_p_chg = round_charge_clean(pd_saved.get("pickup_charge") or 0)
                out_d_chg = round_charge_clean(pd_saved.get("drop_charge") or 0)
                out_tot_chg = round_charge_clean(pd_saved.get("total_pd_charge") or 0)
                out_p_otp = str(pd_saved.get("pickup_otp") or "").strip()
                out_d_otp = str(pd_saved.get("drop_otp") or "").strip()
                out_conf_status = str(pd_saved.get("booking_confirmation_status") or "Pending").strip()
                out_p_comm = str(pd_saved.get("pickup_commitment_time") or "").strip()
                out_d_comm = str(pd_saved.get("drop_commitment_time") or "").strip()

                post_updates = {}
                if confirm_booking_flag:
                    if not out_p_otp:
                        out_p_otp = generate_4digit_otp()
                        post_updates["pickup_otp"] = out_p_otp
                        post_updates["pickup_otp_status"] = "Generated"
                    out_conf_status = "Confirmed"
                    post_updates["booking_confirmation_status"] = "Confirmed"
                    if not out_p_comm and pd_saved.get("pickup_req_time"):
                        out_p_comm = format_commitment_window(pd_saved.get("pickup_req_time"))
                        post_updates["pickup_commitment_time"] = out_p_comm
                    if not is_p_only and not out_d_comm and pd_saved.get("drop_req_time"):
                        out_d_comm = format_commitment_window(pd_saved.get("drop_req_time"))
                        post_updates["drop_commitment_time"] = out_d_comm

                if otp_action == "generate_pickup":
                    out_p_otp = generate_4digit_otp()
                    post_updates["pickup_otp"] = out_p_otp
                    post_updates["pickup_otp_status"] = "Generated"
                elif otp_action == "verify_pickup":
                    eff_tech_chk = str(final_alloc_str or pd_saved.get("allocated_technician") or "").strip()
                    if not eff_tech_chk:
                        return jsonify({"status": "error", "message": "முதலில் Pickup Technician-ஐ Allocate செய்த பிறகே Pickup OTP சரிபார்க்க முடியும்!"}), 400
                    rl_key_p = f"pd_pickup_otp:{row_index}"
                    if otp_limiter.is_blocked(rl_key_p):
                        return reject_with_misuse_log("Too many wrong Pickup OTP attempts! Wait 15 minutes.", "P&D OTP Brute-Force Rate Limit", status_code=429, conn=conn, cust_row=cust_row)
                    if not entered_otp or not out_p_otp or entered_otp != out_p_otp:
                        otp_limiter.hit(rl_key_p)
                        return reject_with_misuse_log("Invalid Pickup OTP! Please check and try again.", "Invalid P&D OTP Attempt", conn=conn, cust_row=cust_row)
                    otp_limiter.reset(rl_key_p)
                    otp_verified_flag = True
                    post_updates["pickup_otp_status"] = "Verified"
                    post_updates["pickup_verified_time"] = now_str
                    post_updates["pickup_status"] = "Done"
                    if not pd_saved.get("actual_pickup_time"):
                        post_updates["actual_pickup_time"] = now_str

                    existing_adv = str(pd_saved.get("allocated_advisor") or "").strip()
                    if existing_adv:
                        adv_br_row = conn.execute(
                            "SELECT branch FROM advisors WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) LIMIT 1",
                            (existing_adv,),
                        ).fetchone()
                        existing_adv_br = normalize_branch_label(adv_br_row["branch"] or "") if adv_br_row else ""
                        if existing_adv_br and existing_adv_br.lower() != active_br.lower():
                            existing_adv = ""
                    if existing_adv:
                        out_adv_name = existing_adv
                        out_adv_mob = adv_mob_map.get(existing_adv.lower(), "")
                    else:
                        model_pd = str(pd_saved.get("model") or cust_row["model"] or "").strip()
                        out_adv_name, out_adv_mob = pick_next_advisor_round_robin(conn, active_br, model_str=model_pd)
                        if out_adv_name:
                            post_updates["allocated_advisor"] = out_adv_name
                            post_updates["advisor_assigned_status"] = "Pending Job Card"
                            post_updates["advisor_assigned_time"] = now_str

                    cust_updates["current_status"] = f"OTP Verified - Waiting for Job Card ({out_adv_name or 'Pending'})"
                    cust_dict = customer_row_to_sheet_dict(cust_row)
                    tech_nm = final_alloc_str or str(pd_saved.get("allocated_technician") or "")
                    out_adv_msg, out_cust_msg = _compose_pd_messages(
                        pd_saved, cust_dict, adv_name=out_adv_name, adv_mob=out_adv_mob, tech_name=tech_nm, branch_name=active_br
                    )
                elif otp_action == "generate_drop":
                    out_d_otp = str(pd_saved.get("drop_otp") or "").strip() or generate_4digit_otp()
                    post_updates["drop_otp"] = out_d_otp
                    post_updates["drop_otp_status"] = "Generated"
                    cust_dict = customer_row_to_sheet_dict(cust_row)
                    merged_pd = dict(pd_saved)
                    merged_pd["drop_otp"] = out_d_otp
                    if allocated_drop_person:
                        merged_pd["allocated_drop_person"] = allocated_drop_person
                    deliv_msgs = compose_pickup_otp_messages(merged_pd, cust_dict)
                    drop_sig = build_pd_duty_sig(pd_saved, cust_row["id"], cust_branch=active_br)
                    out_adv_msg = (deliv_msgs.get("dropping_person_message", "") + f"\n• Drop Duty & OTP Link: /tech_duty/{cust_row['id']}?stage=drop&s={drop_sig}").strip()
                    out_cust_msg = deliv_msgs.get("customer_delivery_message", "")
                elif otp_action == "verify_drop":
                    if not is_p_only and active_req_type.strip().lower() != "drop only":
                        p_ver_chk = str(pd_saved.get("pickup_otp_status") or "").strip().lower()
                        p_st_chk = str(pd_saved.get("pickup_status") or "").strip().lower()
                        if p_ver_chk != "verified" and "done" not in p_st_chk and "complete" not in p_st_chk:
                            return reject_with_misuse_log("Pickup OTP சரிபார்க்கப்பட்ட பிறகே Dropping OTP சரிபார்க்க முடியும்!", "P&D Drop OTP Before Pickup Blocked", conn=conn, cust_row=cust_row)
                    rl_key_d = f"pd_drop_otp:{row_index}"
                    if otp_limiter.is_blocked(rl_key_d):
                        return reject_with_misuse_log("Too many wrong Dropping OTP attempts! Wait 15 minutes.", "P&D OTP Brute-Force Rate Limit", status_code=429, conn=conn, cust_row=cust_row)
                    if not entered_otp or not out_d_otp or entered_otp != out_d_otp:
                        otp_limiter.hit(rl_key_d)
                        return reject_with_misuse_log("Invalid Dropping OTP! Please check and try again.", "Invalid P&D OTP Attempt", conn=conn, cust_row=cust_row)
                    otp_limiter.reset(rl_key_d)
                    otp_verified_flag = True
                    post_updates["drop_otp_status"] = "Verified"
                    post_updates["actual_drop_time"] = now_str
                    post_updates["drop_status"] = "Done"

                if post_updates:
                    post_updates["updated_at"] = now_str
                    set_pd_sql = ", ".join(f"{k} = ?" for k in post_updates.keys())
                    conn.execute(
                        f"UPDATE pickup_drop SET {set_pd_sql} WHERE id = ?",
                        list(post_updates.values()) + [pd_id],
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
                    action_type=f"pd_{otp_action or 'update'}",
                    actor_role="admin_or_tech",
                    updates_applied=cust_updates,
                    notes=remarks or otp_action or "Pickup & Drop updated",
                )

        return jsonify({
            "status": "success",
            "message": "OTP Verified Successfully! Advisor assigned & messages ready." if otp_verified_flag else "Pickup & Drop details saved successfully!",
            "otp_verified": otp_verified_flag,
            "reschedule_stage": resched_stage,
            "booking_confirmation_status": out_conf_status,
            "allocated_advisor": out_adv_name,
            "advisor_mobile": out_adv_mob,
            "advisor_message": out_adv_msg,
            "customer_message": out_cust_msg,
            "customer_delivery_message": out_cust_msg if otp_action == "generate_drop" else "",
            "dropping_person_message": out_adv_msg if otp_action == "generate_drop" else "",
            "pickup_otp": out_p_otp,
            "drop_otp": out_d_otp,
            "pickup_km": out_p_km,
            "drop_km": out_d_km,
            "pickup_charge": out_p_chg,
            "drop_charge": out_d_chg,
            "total_charge": out_tot_chg,
            "pickup_commitment": out_p_comm,
            "drop_commitment": out_d_comm,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@pickup_drop_bp.route("/api/pickup_drop/log_duty_share", methods=["POST"])
def log_duty_card_whatsapp_share():
    """Log WhatsApp Duty Card share timestamp, actor, stage (pickup|drop), and target technician(s). Admin/Super Admin/Uploader only."""
    import json as _json
    data = request.get_json() or {}
    row_index = data.get("row_index")
    targets = data.get("targets") or []
    channel = str(data.get("channel") or "whatsapp").strip()
    stage = str(data.get("stage") or "pickup").strip().lower()
    if stage not in ("pickup", "drop"):
        stage = "pickup"
    sess_role = str(session.get("user_role") or data.get("actor_role") or "").strip().lower().replace(" ", "_")
    if str(session.get("access_mode") or "").strip().lower() == "view_only":
        return jsonify({"status": "error", "message": "View-only access cannot dispatch duty cards."}), 403
    if sess_role not in ("admin", "super_admin", "superadmin", "uploader"):
        return jsonify({"status": "error", "message": "Only Admin, Super Admin, or Uploader can send Technician duty links!"}), 403
    if not row_index:
        return jsonify({"status": "error", "message": "row_index is required!"}), 400

    actor_name = str(session.get("user_name") or data.get("actor_name") or "Staff").strip()
    actor_role = sess_role or "admin"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer record not found!"}), 404
            pd_row = get_existing_pickup_row(conn, cust_row)
            targets_clean = []
            if isinstance(targets, list):
                for t in targets:
                    if isinstance(t, dict):
                        targets_clean.append({
                            "name": str(t.get("name") or "").strip(),
                            "mobile": str(t.get("mobile") or "").strip(),
                            "slot": str(t.get("slot") or stage).strip(),
                            "stage": stage,
                            "channel": channel,
                            "shared_at": now_str,
                        })
            prev_targets = []
            if pd_row and pd_row["duty_card_share_targets_json"]:
                try:
                    prev_targets = _json.loads(pd_row["duty_card_share_targets_json"])
                    if not isinstance(prev_targets, list):
                        prev_targets = []
                except Exception:
                    prev_targets = []
            merged_targets = (prev_targets + targets_clean)[-20:]

            out_p_at = str(pd_row["duty_card_shared_at"] or "").strip() if (pd_row and "duty_card_shared_at" in pd_row.keys()) else ""
            out_p_by = str(pd_row["duty_card_shared_by"] or "").strip() if (pd_row and "duty_card_shared_by" in pd_row.keys()) else ""
            out_d_at = str(pd_row["drop_duty_card_shared_at"] or "").strip() if (pd_row and "drop_duty_card_shared_at" in pd_row.keys()) else ""
            out_d_by = str(pd_row["drop_duty_card_shared_by"] or "").strip() if (pd_row and "drop_duty_card_shared_by" in pd_row.keys()) else ""

            if pd_row:
                if stage == "drop":
                    conn.execute(
                        """
                        UPDATE pickup_drop
                        SET drop_duty_card_shared_at = ?,
                            drop_duty_card_shared_by = ?,
                            duty_card_share_targets_json = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now_str, actor_name, _json.dumps(merged_targets), now_str, pd_row["id"]),
                    )
                    out_d_at, out_d_by = now_str, actor_name
                else:
                    conn.execute(
                        """
                        UPDATE pickup_drop
                        SET duty_card_shared_at = ?,
                            duty_card_shared_by = ?,
                            duty_card_share_targets_json = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now_str, actor_name, _json.dumps(merged_targets), now_str, pd_row["id"]),
                    )
                    out_p_at, out_p_by = now_str, actor_name

            target_desc = ", ".join(
                f"{t.get('name') or 'Tech'}{(' (' + t.get('mobile') + ')') if t.get('mobile') else ''}"
                for t in targets_clean
            ) or "WhatsApp"
            stage_lbl = "Drop" if stage == "drop" else "Pickup"
            log_followup_transition(
                conn,
                cust_row,
                action_type="duty_card_whatsapp_share",
                actor_name=actor_name,
                actor_role=actor_role,
                updates_applied={("drop_duty_card_shared_at" if stage == "drop" else "duty_card_shared_at"): now_str, "stage": stage, "targets": targets_clean},
                notes=f"{stage_lbl} Duty Card shared via WhatsApp to {target_desc}",
            )

        return jsonify({
            "status": "success",
            "stage": stage,
            "duty_card_shared_at": out_p_at,
            "duty_card_shared_by": out_p_by,
            "drop_duty_card_shared_at": out_d_at,
            "drop_duty_card_shared_by": out_d_by,
            "duty_card_share_targets": merged_targets,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@pickup_drop_bp.route("/api/pickup_drop/otp_msg_status", methods=["POST"])
def update_pd_otp_msg_status():
    """Track one-time OTP message send status (mark_sent) or Super Admin/Admin unlock."""
    data = request.get_json() or {}
    row_index = data.get("row_index")
    stage = str(data.get("stage") or "pickup").strip().lower()
    action = str(data.get("action") or "mark_sent").strip().lower()
    if stage not in ("pickup", "drop"):
        return jsonify({"status": "error", "message": "Invalid stage!"}), 400
    if action not in ("mark_sent", "unlock"):
        return jsonify({"status": "error", "message": "Invalid action!"}), 400
    if not row_index:
        return jsonify({"status": "error", "message": "row_index is required!"}), 400

    actor_name = str(session.get("user_name") or data.get("actor_name") or "Staff").strip()
    actor_role = str(session.get("user_role") or data.get("actor_role") or "staff").strip().lower()
    if action == "unlock" and actor_role not in ("super_admin", "admin"):
        return jsonify({"status": "error", "message": "Only Super Admin / Admin can unlock OTP resend!"}), 403

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sent_col = f"{stage}_otp_msg_sent"
    at_col = f"{stage}_otp_msg_sent_at"
    by_col = f"{stage}_otp_msg_sent_by"

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer record not found!"}), 404
            pd_row = get_existing_pickup_row(conn, cust_row)
            if not pd_row:
                return jsonify({"status": "error", "message": "Pickup & Drop record not found!"}), 404

            if action == "mark_sent":
                conn.execute(
                    f"""
                    UPDATE pickup_drop
                    SET {sent_col} = 1,
                        {at_col} = ?,
                        {by_col} = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now_str, actor_name, now_str, pd_row["id"]),
                )
            else:
                conn.execute(
                    f"""
                    UPDATE pickup_drop
                    SET {sent_col} = 0,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now_str, pd_row["id"]),
                )

            log_followup_transition(
                conn,
                cust_row,
                action_type=f"{stage}_otp_msg_{action}",
                actor_name=actor_name,
                actor_role=actor_role,
                updates_applied={sent_col: 1 if action == "mark_sent" else 0},
                notes=f"{stage.title()} OTP message {action.replace('_', ' ')} by {actor_name}",
            )

        return jsonify({
            "status": "success",
            "stage": stage,
            "action": action,
            "msg_sent": (action == "mark_sent"),
            "sent_at": now_str if action == "mark_sent" else "",
            "sent_by": actor_name if action == "mark_sent" else "",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
