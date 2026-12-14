from datetime import datetime
from flask import Blueprint, jsonify, render_template, request

from db import (
    check_cce_card_ownership,
    compute_deadline_2h_str,
    customer_row_to_sheet_dict,
    db_session,
    extract_customer_mobiles,
    get_cce_mobile_mapping,
    get_customer_by_ref,
    init_db,
    log_followup_transition,
    parse_dt_flexible,
    reject_with_misuse_log,
    validate_future_horizon,
    validate_not_backdated,
)

complaint_bp = Blueprint("complaint_bp", __name__)


@complaint_bp.route("/complaint/<int:row_index>")
def complaint_page(row_index):
    init_db()
    with db_session() as conn:
        cust_row = get_customer_by_ref(conn, row_index)
        if not cust_row:
            return f"Customer record not found for ID {row_index}", 404

        cce_mob_map = get_cce_mobile_mapping(conn)
        cust = customer_row_to_sheet_dict(cust_row, cce_mobile_map=cce_mob_map)
        mobiles = extract_customer_mobiles(cust)

        adv_rows = conn.execute("SELECT name, mobile, branch FROM advisors ORDER BY id ASC").fetchall()
        advisors = [
            {"name": str(r["name"] or ""), "mobile": str(r["mobile"] or ""), "branch": str(r["branch"] or "")}
            for r in adv_rows
            if str(r["name"] or "").strip()
        ]

        tech_rows = conn.execute("SELECT name, mobile, branch FROM technicians ORDER BY id ASC").fetchall()
        technicians = [
            {"name": str(r["name"] or ""), "mobile": str(r["mobile"] or ""), "branch": str(r["branch"] or "")}
            for r in tech_rows
            if str(r["name"] or "").strip()
        ]

        adm_rows = conn.execute("SELECT name, mobile FROM admins ORDER BY id ASC").fetchall()
        admins = [
            {"name": str(r["name"] or ""), "mobile": str(r["mobile"] or "")}
            for r in adm_rows
            if str(r["name"] or "").strip()
        ]

        cce_name = str(cust.get("CCE Name") or "").strip()
        cce_mobile = str(cust.get("CCE Mobile") or cce_mob_map.get(cce_name.lower(), "") or "").strip()

        st_low_c = str(cust.get("Current Status") or "").lower()
        has_existing_complaint = bool(
            str(cust.get("Customer Complaints") or "").strip()
            or "dissatisfied" in st_low_c
            or "complaint" in st_low_c
        )
        if has_existing_complaint:
            if not str(cust.get("Customer Complaints") or "").strip():
                cust["Customer Complaints"] = (
                    str(cust.get("Dissatisfied Reason") or "").strip()
                    or str(cust.get("Remarks") or "").strip()
                    or "Dissatisfied (Marked by CCE)"
                )
            if not str(cust.get("Customer Complaint Date & Time") or "").strip():
                cust["Customer Complaint Date & Time"] = (
                    str(cust_row["f1_date"] or "").strip()
                    or str(cust_row["updated_at"] or "").strip()
                )

    now_dt = datetime.now()
    deadline_str = compute_deadline_2h_str(now_dt)
    return render_template(
        "complaint.html",
        row_index=cust_row["id"],
        cust=cust,
        has_existing_complaint=has_existing_complaint,
        mobiles=mobiles,
        advisors=advisors,
        technicians=technicians,
        admins=admins,
        cce_name=cce_name,
        cce_mobile=cce_mobile,
        now_str=now_dt.strftime("%d-%m-%Y %I:%M %p"),
        deadline_str=deadline_str,
    )


@complaint_bp.route("/api/complaint/create", methods=["POST"])
def create_customer_complaint():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    if not row_index:
        return jsonify({"status": "error", "message": "Invalid row index!"}), 400

    advisor_name = str(data.get("previous_advisor", "")).strip()
    tech_name = str(data.get("previous_technician", "")).strip()
    complaint_text = str(data.get("customer_complaints", "")).strip()
    comp_resp = str(data.get("complaint_responsibility", "")).strip()
    if comp_resp not in ("Technician", "Advisor", "Both"):
        low_ct = complaint_text.lower()
        if any(k in low_ct for k in ("billing", "bill", "amount", "behavior", "behaviour", "delivery", "delay", "advisor", "estimate", "promise", "overcharge", "rude")):
            comp_resp = "Advisor"
        else:
            comp_resp = "Technician"

    if not advisor_name or not tech_name or not complaint_text:
        return jsonify({"status": "error", "message": "Advisor, Technician, and Customer Complaint are required!"}), 400

    last_service_date = str(data.get("last_service_date") or "").strip()
    last_service_km = str(data.get("last_service_km") or "").strip()

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404
            ok_own, err_own = check_cce_card_ownership(cust_row)
            if not ok_own:
                return reject_with_misuse_log(err_own, "Cross-CCE Ownership Blocked", status_code=403, conn=conn, cust_row=cust_row)

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            note = f"[{now_str}] Dissatisfied Complaint logged by CCE -> {complaint_text} (Prev Adv: {advisor_name}, Tech: {tech_name})"
            existing_rem = str(cust_row["remarks"] or "").strip()
            new_rem = f"{existing_rem}\n{note}".strip() if existing_rem else note

            conn.execute(
                """
                UPDATE customers
                SET last_service_date = COALESCE(NULLIF(?, ''), last_service_date),
                    last_service_km = COALESCE(NULLIF(?, ''), last_service_km),
                    prev_service_advisor = ?,
                    prev_service_technician = ?,
                    customer_complaints = ?,
                    complaint_responsibility = ?,
                    complaint_datetime = ?,
                    complaint_status = 'Open',
                    current_status = 'Dissatisfied - Pending Advisor Call',
                    remarks = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    last_service_date,
                    last_service_km,
                    advisor_name,
                    tech_name,
                    complaint_text,
                    comp_resp,
                    now_str,
                    new_rem,
                    now_str,
                    cust_row["id"],
                ),
            )
            log_followup_transition(
                conn,
                cust_row,
                action_type="complaint_create",
                actor_role="cce",
                updates_applied={"current_status": "Dissatisfied - Pending Advisor Call"},
                notes=complaint_text,
            )
        return jsonify({"status": "success", "message": "Complaint saved! Moved to Dissatisfied List."})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@complaint_bp.route("/api/complaint/advisor_update", methods=["POST"])
def advisor_update_complaint():
    data = request.get_json() or {}
    row_index = data.get("row_index")
    if not row_index:
        return jsonify({"status": "error", "message": "Invalid row index!"}), 400

    calling_status = str(data.get("advisor_calling_status", "")).strip()
    if not calling_status:
        return jsonify({"status": "error", "message": "Please select Advisor Calling Status!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404
            ok_own, err_own = check_cce_card_ownership(cust_row)
            if not ok_own:
                return reject_with_misuse_log(err_own, "Cross-CCE Ownership Blocked", status_code=403, conn=conn, cust_row=cust_row)

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            remarks_lines = [str(cust_row["remarks"] or "").strip()] if str(cust_row["remarks"] or "").strip() else []

            first_call = str(cust_row["advisor_calling_datetime"] or "").strip()
            r1 = str(cust_row["advisor_retry_1_datetime"] or "").strip()
            r2 = str(cust_row["advisor_retry_2_datetime"] or "").strip()
            if calling_status != "Contacted":
                last_adv_dt = parse_dt_flexible(r2 or r1 or first_call)
                if last_adv_dt and abs((datetime.now() - last_adv_dt).total_seconds()) < 60:
                    return reject_with_misuse_log("Duplicate / rapid Advisor retry blocked! Wait at least 1 minute.", "Rapid Advisor Retry (<1m) Blocked", conn=conn, cust_row=cust_row)

            updates = {}
            if not first_call:
                stage_label = "Advisor 1st Call"
                updates["advisor_calling_datetime"] = now_str
                updates["advisor_calling_status"] = calling_status
            elif not r1:
                stage_label = "Advisor 1st Retry"
                updates["advisor_retry_1_datetime"] = now_str
                updates["advisor_retry_1_status"] = calling_status
            elif not r2:
                stage_label = "Advisor 2nd Retry"
                updates["advisor_retry_2_datetime"] = now_str
                updates["advisor_retry_2_status"] = calling_status
            else:
                stage_label = "Advisor 3rd Retry"
                updates["advisor_retry_3_datetime"] = now_str
                updates["advisor_retry_3_status"] = calling_status

            remarks_lines.append(f"[{now_str}] {stage_label}: {calling_status} on {now_str}")

            if calling_status != "Contacted":
                updates["current_status"] = f"Dissatisfied - {stage_label}: {calling_status} ({now_str})"
                updates["remarks"] = "\n".join(remarks_lines)
                updates["updated_at"] = now_str
                set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
                conn.execute(
                    f"UPDATE customers SET {set_sql} WHERE id = ?",
                    list(updates.values()) + [cust_row["id"]],
                )
                log_followup_transition(
                    conn,
                    cust_row,
                    action_type="complaint_advisor_retry",
                    actor_role="advisor",
                    updates_applied=updates,
                    notes=f"{stage_label}: {calling_status}",
                )
                return jsonify({"status": "success", "message": f"{stage_label} status '{calling_status}' recorded!"})

            action_taken = str(data.get("advisor_action_taken", "")).strip()
            complaint_status = str(data.get("customer_complaint_status", "")).strip()
            if not action_taken or not complaint_status:
                return jsonify({"status": "error", "message": "Advisor Action Taken and Complaint Status are required!"}), 400

            updates["advisor_action_taken"] = action_taken
            updates["complaint_status"] = complaint_status
            remarks_lines.append(f"[{now_str}] Advisor Action Taken: {action_taken} (Status: {complaint_status})")

            if complaint_status == "Satisfied":
                next_action = str(data.get("next_followup_action", "")).strip()
                next_dt = str(data.get("next_followup_datetime", "")).strip()
                if not next_action or not next_dt:
                    return jsonify({"status": "error", "message": "Select Appointment Fixed or Call Back with Date & Time!"}), 400
                ok_bd, err_bd = validate_not_backdated(next_dt, "Follow-up / Appointment Date")
                if not ok_bd:
                    return reject_with_misuse_log(err_bd, "Backdated Entry Blocked", conn=conn, cust_row=cust_row)
                ok_fh, err_fh = validate_future_horizon(next_dt, "Follow-up / Appointment Date", max_days=30)
                if not ok_fh:
                    return reject_with_misuse_log(err_fh, "Far-Future Date Blocked", conn=conn, cust_row=cust_row)

                updates["contacted_status"] = "Call Back" if next_action == "Call Back" else "Appointment Fixed"
                if next_action == "Appointment Fixed":
                    updates["appointment_date"] = next_dt
                    updates["appointment_through"] = "Advisor Complaint Resolution"
                    updates["current_status"] = f"Appointment Fixed ({next_dt})"
                else:
                    updates["cb1_date"] = next_dt
                    updates["current_status"] = f"1st Call Back ({next_dt})"

                remarks_lines.append(f"[{now_str}] Complaint Resolved -> {next_action} ({next_dt})")
                updates["remarks"] = "\n".join(remarks_lines)
                updates["updated_at"] = now_str
                set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
                conn.execute(
                    f"UPDATE customers SET {set_sql} WHERE id = ?",
                    list(updates.values()) + [cust_row["id"]],
                )
                log_followup_transition(
                    conn,
                    cust_row,
                    action_type="complaint_satisfied",
                    actor_role="advisor",
                    updates_applied=updates,
                    notes=f"Complaint Satisfied -> {next_action} ({next_dt})",
                )
                return jsonify({"status": "success", "message": f"Customer Satisfied! Moved to {next_action}."})

            dissatisfied_reason = str(data.get("dissatisfied_reason", "")).strip()
            advisor_remarks = str(data.get("advisor_remarks", "")).strip()
            if not dissatisfied_reason:
                return jsonify({"status": "error", "message": "Please enter Dissatisfied Reason!"}), 400

            updates["dissatisfied_reason"] = dissatisfied_reason
            updates["advisor_remarks"] = advisor_remarks
            remarks_lines.append(f"[{now_str}] Escalated - Reason: {dissatisfied_reason}; Remarks: {advisor_remarks}")
            updates["current_status"] = f"Dissatisfied - Escalated ({now_str})"
            updates["remarks"] = "\n".join(remarks_lines)
            updates["updated_at"] = now_str

            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
            log_followup_transition(
                conn,
                cust_row,
                action_type="complaint_escalated",
                actor_role="advisor",
                updates_applied=updates,
                notes=f"Escalated: {dissatisfied_reason}",
            )
            return jsonify({"status": "success", "message": "Escalated to Admin View successfully!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@complaint_bp.route("/api/complaint/admin_resolve", methods=["POST"])
def admin_resolve_complaint():
    """Admin / Super Admin review & closure for escalated complaints."""
    data = request.get_json() or {}
    row_index = data.get("row_index")
    decision = str(data.get("decision") or "").strip().lower()
    admin_note = str(data.get("admin_note") or "").strip()
    actor_name = str(data.get("actor_name") or "Admin").strip()
    next_dt = str(data.get("next_followup_datetime") or "").strip()

    if not row_index or not decision:
        return jsonify({"status": "error", "message": "row_index and decision are required!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cust_row = get_customer_by_ref(conn, row_index)
            if not cust_row:
                return jsonify({"status": "error", "message": "Customer not found!"}), 404
            ok_own, err_own = check_cce_card_ownership(cust_row)
            if not ok_own:
                return reject_with_misuse_log(err_own, "Cross-CCE Ownership Blocked", status_code=403, conn=conn, cust_row=cust_row)

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            existing_rem = str(cust_row["remarks"] or "").strip()
            updates = {"updated_at": now_str}

            if decision == "appointment_fixed":
                if not next_dt:
                    return jsonify({"status": "error", "message": "Select Appointment Date & Time!"}), 400
                ok_bd, err_bd = validate_not_backdated(next_dt, "Appointment Date")
                if not ok_bd:
                    return reject_with_misuse_log(err_bd, "Backdated Entry Blocked", conn=conn, cust_row=cust_row)
                ok_fh, err_fh = validate_future_horizon(next_dt, "Appointment Date", max_days=30)
                if not ok_fh:
                    return reject_with_misuse_log(err_fh, "Far-Future Date Blocked", conn=conn, cust_row=cust_row)
                updates["complaint_status"] = "Resolved - Admin"
                updates["contacted_status"] = "Appointment Fixed"
                updates["appointment_date"] = next_dt
                updates["appointment_through"] = "Admin Complaint Resolution"
                updates["current_status"] = f"Appointment Fixed ({next_dt})"
                note_line = f"[{now_str}] Admin ({actor_name}) Resolved -> Appointment Fixed ({next_dt}) | {admin_note}"
            elif decision == "call_back":
                if not next_dt:
                    return jsonify({"status": "error", "message": "Select Call Back Date & Time!"}), 400
                ok_bd, err_bd = validate_not_backdated(next_dt, "Call Back Date")
                if not ok_bd:
                    return reject_with_misuse_log(err_bd, "Backdated Entry Blocked", conn=conn, cust_row=cust_row)
                ok_fh, err_fh = validate_future_horizon(next_dt, "Call Back Date", max_days=30)
                if not ok_fh:
                    return reject_with_misuse_log(err_fh, "Far-Future Date Blocked", conn=conn, cust_row=cust_row)
                updates["complaint_status"] = "Resolved - Admin (Call Back)"
                updates["contacted_status"] = "Call Back"
                updates["cb1_date"] = next_dt
                updates["current_status"] = f"1st Call Back ({next_dt})"
                note_line = f"[{now_str}] Admin ({actor_name}) Resolved -> Call Back ({next_dt}) | {admin_note}"
            elif decision == "dropped_not_visiting":
                updates["complaint_status"] = "Complaint Dropped - Customer Not Visiting"
                updates["dropped_reason"] = "Complaint Dropped - Customer Not Visiting"
                updates["current_status"] = "Complaint Dropped - Customer Not Visiting"
                note_line = f"[{now_str}] Admin ({actor_name}) Marked Dropped (Customer Not Visiting) | {admin_note}"
            else:
                return jsonify({"status": "error", "message": "Select Appointment Fixed, Call Back, or Dropped!"}), 400
                note_line = f"[{now_str}] Admin ({actor_name}) Closed Complaint | {admin_note}"

            updates["remarks"] = f"{existing_rem}\n{note_line}".strip() if existing_rem else note_line
            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [cust_row["id"]],
            )
            log_followup_transition(
                conn,
                cust_row,
                action_type="complaint_admin_resolve",
                actor_name=actor_name,
                actor_role="admin",
                updates_applied=updates,
                notes=note_line,
            )
        return jsonify({"status": "success", "message": f"Admin decision saved: {updates['current_status']}"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
