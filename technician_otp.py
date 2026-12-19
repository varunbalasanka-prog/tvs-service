from datetime import datetime
from flask import Blueprint, jsonify, render_template, request, session

from security import otp_limiter, verify_customer_link_sig

from db import (
    create_cce_overtake_alert,
    customer_row_to_sheet_dict,
    db_session,
    extract_customer_mobiles,
    get_customer_by_ref,
    get_existing_pickup_row,
    init_db,
    log_followup_transition,
    normalize_branch_label,
    pick_next_advisor_round_robin,
)

tech_otp_bp = Blueprint("tech_otp_bp", __name__)


def _load_context(conn, ref_id):
    """Fetch customer and associated pickup_drop row by id or sheet_row_index."""
    cust_row = get_customer_by_ref(conn, ref_id)
    if not cust_row:
        return None
    cust_dict = customer_row_to_sheet_dict(cust_row)
    mobiles = extract_customer_mobiles(cust_dict)
    pd_row = get_existing_pickup_row(conn, cust_row)
    return {
        "cust_row": cust_row,
        "cust_dict": cust_dict,
        "pd_row": pd_row,
        "cust_name": cust_dict.get("Customer Name") or "Customer",
        "vehicle_no": cust_dict.get("Regn. No") or cust_dict.get("Frame Number") or "-",
        "model": cust_dict.get("Model") or "-",
        "phone_no": ", ".join(mobiles) if mobiles else "-",
    }


@tech_otp_bp.route("/tech_otp/<int:row_index>")
def tech_otp_page(row_index):
    try:
        init_db()
        with db_session() as conn:
            ctx = _load_context(conn, row_index)
            if not ctx:
                return f"Customer record not found for ID {row_index}", 404
            pd_row = ctx["pd_row"]
            otp_status = str(pd_row["pickup_otp_status"] or "").strip().lower() if pd_row else ""
            already_verified = otp_status == "verified"
            return render_template(
                "technician_otp.html",
                row_index=ctx["cust_row"]["id"],
                customer_name=ctx["cust_name"],
                vehicle_no=ctx["vehicle_no"],
                model=ctx["model"],
                phone_no=ctx["phone_no"],
                already_verified=already_verified,
            )
    except Exception as e:
        return f"Unable to load Technician OTP page: {e}", 500


@tech_otp_bp.route("/api/technician_otp/verify", methods=["POST"])
def verify_technician_otp():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    entered_otp = str(data.get("otp", "")).strip()

    if not row_index or not entered_otp:
        return jsonify({"status": "error", "message": "Please enter OTP!"}), 400
    if not session.get("user_role") and not verify_customer_link_sig(row_index, data.get("link_sig")):
        return jsonify({"status": "error", "message": "This OTP link is invalid. Please ask for a new link."}), 403
    rl_key = f"otp:{row_index}"
    if otp_limiter.is_blocked(rl_key):
        return jsonify({"status": "error", "message": "Too many wrong OTP attempts. Please wait 15 minutes."}), 429

    init_db()
    try:
        with db_session() as conn:
            ctx = _load_context(conn, row_index)
            if not ctx or not ctx["pd_row"]:
                return jsonify({"status": "error", "message": "Pickup record not found!"}), 404

            cust_row = ctx["cust_row"]
            pd_row = ctx["pd_row"]
            saved_otp = str(pd_row["pickup_otp"] or "").strip()
            if not saved_otp or entered_otp != saved_otp:
                otp_limiter.hit(rl_key)
                return jsonify({"status": "error", "message": "Invalid OTP! Please check with customer."}), 400

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            existing_adv = str(pd_row["allocated_advisor"] or "").strip()
            adv_name = existing_adv
            adv_mob = ""
            if not adv_name:
                branch_name = normalize_branch_label(pd_row["branch"] or cust_row["branch"] or "Rathinam Nagar") or "Rathinam Nagar"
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

        return jsonify({
            "status": "success",
            "message": "OTP Successful",
            "allocated_advisor": adv_name,
            "advisor_mobile": adv_mob,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
