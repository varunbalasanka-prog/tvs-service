from datetime import datetime
from flask import Blueprint, jsonify, render_template, request, session

from security import otp_limiter, verify_customer_link_sig

from db import (
    build_normalized_phone_list,
    build_pd_duty_sig,
    create_cce_overtake_alert,
    customer_row_to_sheet_dict,
    db_session,
    extract_customer_mobiles,
    format_commitment_window,
    get_advisor_mobile_mapping,
    get_customer_by_ref,
    get_existing_pickup_row,
    get_place_display_for_location,
    init_db,
    log_followup_transition,
    normalize_branch_label,
    pick_next_advisor_round_robin,
    round_charge_clean,
    verify_pd_duty_link,
)

tech_otp_bp = Blueprint("tech_otp_bp", __name__)


def _load_context(conn, ref_id):
    """Fetch customer and associated pickup_drop row by id or sheet_row_index."""
    cust_row = get_customer_by_ref(conn, ref_id)
    if not cust_row:
        return None
    cust_dict = customer_row_to_sheet_dict(cust_row)
    pd_row = get_existing_pickup_row(conn, cust_row)
    phone_bundle = build_normalized_phone_list(conn, cust_row=cust_row, pd_row=pd_row)
    mobiles = phone_bundle.get("active_mobiles") or extract_customer_mobiles(cust_dict)

    pr = dict(pd_row) if pd_row else {}
    req_t = str(pr.get("type_of_request") or pr.get("revised_request_type") or "Pickup & Drop").strip()
    is_p_only = req_t.lower() == "pickup only"
    p_loc = str(pr.get("pickup_location") or "").strip()
    d_loc = "" if is_p_only else str(pr.get("dropping_location") or p_loc or "").strip()
    p_place = str(pr.get("pickup_place_name") or "").strip() or (
        get_place_display_for_location(p_loc, allow_external=False) if p_loc else ""
    )
    d_place = "" if is_p_only else (
        str(pr.get("drop_place_name") or "").strip()
        or (get_place_display_for_location(d_loc, allow_external=False) if d_loc else p_place)
    )
    p_req = str(pr.get("pickup_req_time") or pr.get("revised_pickup_req_date") or "").strip()
    d_req = str(pr.get("drop_req_time") or "").strip()
    p_comm = str(pr.get("pickup_commitment_time") or "").strip() or (format_commitment_window(p_req) if p_req else "")
    d_comm = "" if is_p_only else (str(pr.get("drop_commitment_time") or "").strip() or (format_commitment_window(d_req) if d_req else ""))
    p_chg = round_charge_clean(pr.get("pickup_charge") or 0)
    d_chg = 0 if is_p_only else round_charge_clean(pr.get("drop_charge") or 0)
    tot_chg = round_charge_clean(pr.get("total_pd_charge") or (p_chg + d_chg))

    return {
        "cust_row": cust_row,
        "cust_dict": cust_dict,
        "pd_row": pd_row,
        "cust_name": cust_dict.get("Customer Name") or "Customer",
        "vehicle_no": cust_dict.get("Regn. No") or cust_dict.get("Frame Number") or "-",
        "model": cust_dict.get("Model") or "-",
        "phone_no": ", ".join(mobiles) if mobiles else "-",
        "mobiles": mobiles,
        "phone_details": phone_bundle.get("phone_details") or [],
        "branch": str(pr.get("branch") or cust_dict.get("Branch") or "").strip() or "-",
        "address": str(pr.get("address") or cust_dict.get("Address") or "").strip() or "-",
        "landmark": str(pr.get("landmark") or cust_dict.get("Near By Land Mark") or "").strip() or "-",
        "allocated_person": str(pr.get("allocated_technician") or "").strip() or "Assigned",
        "allocated_drop_person": str(pr.get("allocated_drop_person") or "").strip(),
        "pd_mode": str(pr.get("pd_mode") or "pair").strip().lower(),
        "type_of_request": req_t,
        "is_pickup_only": is_p_only,
        "pickup_place": p_place or "-",
        "drop_place": d_place or "-",
        "pickup_map_url": p_loc,
        "drop_map_url": d_loc,
        "pickup_commitment": p_comm or p_req or "-",
        "drop_commitment": d_comm or d_req or "-",
        "pickup_charge": p_chg,
        "drop_charge": d_chg,
        "total_charge": tot_chg,
        "confirmed_pickup_phone": phone_bundle.get("confirmed_pickup_phone") or "",
        "drop_closed_without_otp": bool(int(pr.get("drop_closed_without_otp") or 0)),
        "drop_close_reason": str(pr.get("drop_close_reason") or "").strip(),
    }


@tech_otp_bp.route("/tech_otp/<int:row_index>")
@tech_otp_bp.route("/tech_duty/<int:row_index>")
def tech_otp_page(row_index):
    try:
        init_db()
        is_duty_view = request.path.startswith("/tech_duty/")
        stage = str(request.args.get("stage") or "pickup").strip().lower()
        if stage not in ("pickup", "drop"):
            stage = "pickup"
        with db_session() as conn:
            ctx = _load_context(conn, row_index)
            if not ctx:
                return f"Customer record not found for ID {row_index}", 404
            pd_row = ctx["pd_row"]
            p_otp_st = str(pd_row["pickup_otp_status"] or "").strip().lower() if pd_row else ""
            d_otp_st = str(pd_row["drop_otp_status"] or "").strip().lower() if pd_row else ""
            p_st_l = str(pd_row["pickup_status"] or "").strip().lower() if pd_row else ""
            pickup_already_verified = (p_otp_st == "verified") or ("done" in p_st_l or "complete" in p_st_l or "picked" in p_st_l)
            drop_already_verified = (d_otp_st == "verified")
            already_verified = drop_already_verified if stage == "drop" else (p_otp_st == "verified")
            adv_name_pg = str(pd_row["allocated_advisor"] or "").strip() if pd_row else ""
            adv_mob_pg = ""
            adv_msg_pg = ""
            cust_msg_pg = ""
            if pd_row and stage == "pickup" and pickup_already_verified:
                from pickup_drop import _compose_pd_messages
                adv_mob_map = get_advisor_mobile_mapping(conn)
                adv_mob_pg = adv_mob_map.get(adv_name_pg.lower(), "") if adv_name_pg else ""
                cust_dict_pg = customer_row_to_sheet_dict(ctx["cust_row"])
                br_pg = normalize_branch_label(pd_row["branch"] or ctx["branch"] or "Rathinam Nagar") or "Rathinam Nagar"
                adv_msg_pg, cust_msg_pg = _compose_pd_messages(
                    dict(pd_row),
                    cust_dict_pg,
                    adv_name=adv_name_pg,
                    adv_mob=adv_mob_pg,
                    tech_name=str(pd_row["allocated_technician"] or ""),
                    branch_name=br_pg,
                )
            return render_template(
                "technician_otp.html",
                row_index=ctx["cust_row"]["id"],
                customer_name=ctx["cust_name"],
                vehicle_no=ctx["vehicle_no"],
                model=ctx["model"],
                phone_no=ctx["phone_no"],
                mobiles=ctx["mobiles"],
                phone_details=ctx["phone_details"],
                branch=ctx["branch"],
                address=ctx["address"],
                landmark=ctx["landmark"],
                allocated_person=ctx["allocated_person"],
                allocated_drop_person=ctx["allocated_drop_person"],
                pd_mode=ctx["pd_mode"],
                type_of_request=ctx["type_of_request"],
                is_pickup_only=ctx["is_pickup_only"],
                pickup_place=ctx["pickup_place"],
                drop_place=ctx["drop_place"],
                pickup_map_url=ctx["pickup_map_url"],
                drop_map_url=ctx["drop_map_url"],
                pickup_commitment=ctx["pickup_commitment"],
                drop_commitment=ctx["drop_commitment"],
                pickup_charge=ctx["pickup_charge"],
                drop_charge=ctx["drop_charge"],
                total_charge=ctx["total_charge"],
                is_duty_view=is_duty_view,
                stage=stage,
                confirmed_pickup_phone=ctx["confirmed_pickup_phone"],
                already_verified=already_verified,
                pickup_already_verified=pickup_already_verified,
                drop_already_verified=drop_already_verified,
                drop_closed_without_otp=ctx["drop_closed_without_otp"],
                drop_close_reason=ctx["drop_close_reason"],
                allocated_advisor=adv_name_pg,
                advisor_mobile=adv_mob_pg,
                advisor_message=adv_msg_pg,
                customer_message=cust_msg_pg,
                customer_mobile=(ctx["confirmed_pickup_phone"] or ctx["phone_no"] or ""),
            )
    except Exception as e:
        return f"Unable to load Technician Duty Card / OTP page: {e}", 500


@tech_otp_bp.route("/api/technician_otp/verify", methods=["POST"])
def verify_technician_otp():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    entered_otp = str(data.get("otp", "")).strip()
    stage = str(data.get("stage") or "pickup").strip().lower()
    if stage not in ("pickup", "drop"):
        stage = "pickup"

    if not row_index or not entered_otp:
        return jsonify({"status": "error", "message": "Please enter OTP!"}), 400
    rl_key = f"{'drop_' if stage == 'drop' else ''}otp:{row_index}"
    if otp_limiter.is_blocked(rl_key):
        return jsonify({"status": "error", "message": "Too many wrong OTP attempts. Please wait 15 minutes."}), 429

    init_db()
    try:
        with db_session() as conn:
            if not session.get("user_role"):
                ok_td, msg_td = verify_pd_duty_link(conn, row_index, data.get("link_sig"))
                if not ok_td and not verify_customer_link_sig(row_index, data.get("link_sig")):
                    return jsonify({"status": "error", "message": msg_td or "This OTP link is invalid or superseded."}), 403
            ctx = _load_context(conn, row_index)
            if not ctx or not ctx["pd_row"]:
                return jsonify({"status": "error", "message": "Pickup record not found!"}), 404

            cust_row = ctx["cust_row"]
            pd_row = ctx["pd_row"]
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            if stage == "drop":
                if str(pd_row["drop_otp_status"] or "").strip().lower() == "verified":
                    return jsonify({"status": "error", "message": "Dropping OTP already verified (locked)."}), 400
                if ctx["is_pickup_only"]:
                    return jsonify({"status": "error", "message": "Pickup Only வண்டிக்கு Drop OTP தேவையில்லை!"}), 400
                if ctx["drop_closed_without_otp"]:
                    return jsonify({"status": "error", "message": f"Self-Pickup / No-OTP ஆக ஏற்கனவே மூடப்பட்டுவிட்டது ({ctx['drop_close_reason'] or 'Closed'})."}), 400
                req_t_l = str(ctx["type_of_request"] or "").strip().lower()
                if req_t_l != "drop only":
                    p_otp_st = str(pd_row["pickup_otp_status"] or "").strip().lower()
                    p_st_l = str(pd_row["pickup_status"] or "").strip().lower()
                    if p_otp_st != "verified" and "done" not in p_st_l and "complete" not in p_st_l and "picked" not in p_st_l:
                        return jsonify({"status": "error", "message": "Pickup OTP சரிபார்க்கப்பட்ட பிறகே Dropping OTP சரிபார்க்க முடியும்!"}), 400
                saved_drop_otp = str(pd_row["drop_otp"] or "").strip()
                if not saved_drop_otp or entered_otp != saved_drop_otp:
                    otp_limiter.hit(rl_key)
                    return jsonify({"status": "error", "message": "Invalid Dropping OTP! Please check with customer."}), 400
                otp_limiter.reset(rl_key)
                conn.execute(
                    """
                    UPDATE pickup_drop
                    SET drop_otp_status = 'Verified',
                        actual_drop_time = COALESCE(NULLIF(actual_drop_time, ''), ?),
                        drop_status = 'Done',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now_str, now_str, pd_row["id"]),
                )
                log_followup_transition(
                    conn,
                    cust_row,
                    action_type="technician_drop_otp_verify",
                    actor_name=str(pd_row["allocated_drop_person"] or pd_row["allocated_technician"] or "Technician"),
                    actor_role="technician",
                    updates_applied={"drop_otp_status": "Verified", "drop_status": "Done"},
                    notes="Dropping OTP Verified via Technician Drop Link",
                )
                return jsonify({
                    "status": "success",
                    "stage": "drop",
                    "message": "Dropping OTP Verified Successfully!",
                })

            if str(pd_row["pickup_otp_status"] or "").strip().lower() == "verified":
                return jsonify({"status": "error", "message": "Pickup OTP already verified (locked)."}), 400
            if not str(pd_row["allocated_technician"] or "").strip():
                return jsonify({"status": "error", "message": "முதலில் Pickup Technician-ஐ Allocate செய்த பிறகே Pickup OTP சரிபார்க்க முடியும்!"}), 400
            saved_otp = str(pd_row["pickup_otp"] or "").strip()
            if not saved_otp or entered_otp != saved_otp:
                otp_limiter.hit(rl_key)
                return jsonify({"status": "error", "message": "Invalid OTP! Please check with customer."}), 400
            otp_limiter.reset(rl_key)
            existing_adv = str(pd_row["allocated_advisor"] or "").strip()
            adv_name = existing_adv
            adv_mob = ""
            branch_name = normalize_branch_label(pd_row["branch"] or cust_row["branch"] or "Rathinam Nagar") or "Rathinam Nagar"
            if adv_name:
                adv_mob = get_advisor_mobile_mapping(conn).get(adv_name.lower(), "")
            else:
                model_pd = str(pd_row["model"] or cust_row["model"] or "").strip()
                adv_name, adv_mob = pick_next_advisor_round_robin(conn, branch_name, model_str=model_pd)

            actual_pickup = str(pd_row["actual_pickup_time"] or "").strip() or now_str
            advisor_assigned_status = str(pd_row["advisor_assigned_status"] or "").strip() or (
                "Pending Job Card" if adv_name else ""
            )
            advisor_assigned_time = str(pd_row["advisor_assigned_time"] or "").strip() or (
                now_str if adv_name else ""
            )

            conn.execute(
                """
                UPDATE pickup_drop
                SET pickup_otp_status = 'Verified',
                    pickup_verified_time = ?,
                    actual_pickup_time = ?,
                    pickup_status = 'Done',
                    allocated_advisor = ?,
                    advisor_assigned_status = ?,
                    advisor_assigned_time = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    now_str,
                    actual_pickup,
                    adv_name,
                    advisor_assigned_status,
                    advisor_assigned_time,
                    now_str,
                    pd_row["id"],
                ),
            )

            new_st_str = f"OTP Verified - Waiting for Job Card ({adv_name or 'Pending'})"
            conn.execute(
                """
                UPDATE customers
                SET current_status = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_st_str,
                    now_str,
                    cust_row["id"],
                ),
            )
            log_followup_transition(
                conn,
                cust_row,
                action_type="technician_otp_verify",
                actor_name=str(pd_row["allocated_technician"] or "Technician"),
                actor_role="technician",
                updates_applied={"current_status": new_st_str},
                notes=f"OTP Verified, Advisor: {adv_name or 'Pending'}",
            )
            create_cce_overtake_alert(
                conn,
                cust_row["cce_name"],
                "pickup_otp_taken",
                cust_row=cust_row,
                title="🏍️ Technician Pickup OTP Verified!",
                message=f"{ctx['cust_name']} ({ctx['vehicle_no']}) வண்டிக்கு Technician OTP போட்டு Pickup எடுத்துவிட்டார்.\nAdvisor: {adv_name or 'Pending'} ({adv_mob or 'N/A'})\nஉடனே Customer & Advisor-க்கு Pickup Taken SMS/தகவலை அனுப்பி Confirm செய்யவும்.",
                payload={"advisor": adv_name, "advisor_mobile": adv_mob, "technician": str(pd_row["allocated_technician"] or "")},
            )

            from pickup_drop import _compose_pd_messages
            cust_dict_v = customer_row_to_sheet_dict(cust_row)
            pd_dict_v = dict(pd_row)
            pd_dict_v["pickup_verified_time"] = now_str
            pd_dict_v["actual_pickup_time"] = actual_pickup
            out_adv_msg, out_cust_msg = _compose_pd_messages(
                pd_dict_v,
                cust_dict_v,
                adv_name=adv_name,
                adv_mob=adv_mob,
                tech_name=str(pd_row["allocated_technician"] or ""),
                branch_name=branch_name,
            )

        return jsonify({
            "status": "success",
            "message": "OTP Successful",
            "allocated_advisor": adv_name,
            "advisor_mobile": adv_mob,
            "advisor_message": out_adv_msg,
            "customer_message": out_cust_msg,
            "customer_mobile": (ctx["confirmed_pickup_phone"] or ctx["phone_no"] or ""),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
