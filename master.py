import json
from datetime import datetime
import os
import re
from urllib.parse import quote
from flask import Blueprint, jsonify, request, session

from security import hash_password
from werkzeug.utils import secure_filename

from db import (
    is_owner_row,
    super_admin_row_by_login,
    DEFAULT_PD_SLABS,
    DEFAULT_ROLE_PERMISSIONS_MATRIX,
    PSF_COMPLAINT_CUTOFF_DATE,
    get_psf_cutoff_date,
    SUPER_ADMIN_WHATSAPP,
    auto_revert_expired_temp_cce,
    db_session,
    get_role_permissions_matrix,
    get_active_dealer_code,
    has_followup_started,
    init_db,
    log_followup_transition,
    log_security_tamper,
    log_sync_event,
    normalize_branch_label,
    normalize_date_iso,
    parse_permissions_list,
    reapply_branch_tenure_for_staff,
    run_storage_cleanup,
    save_role_permissions_matrix,
)

master_bp = Blueprint("master", __name__)


def _to_float(val, default_val=0.0):
    try:
        if val is None or str(val).strip() == "":
            return float(default_val)
        return float(val)
    except Exception:
        return float(default_val)


# ==========================================
# CCE MANAGEMENT ROUTES
# ==========================================

@master_bp.route("/api/cce/save", methods=["POST"])
def save_cce_master():
    data = request.get_json() or {}
    original_name = str(data.get("original_name", "")).strip()
    name = str(data.get("name", "")).strip()
    branch = str(data.get("branch", "")).strip()
    followup_type = str(data.get("followup_type", "")).strip() or "Paid Service"
    mobile = str(data.get("official_mobile") or data.get("mobile") or "").strip()
    login_id = str(data.get("login_id", "")).strip() or name
    password = hash_password(str(data.get("password", "")).strip())
    status_raw = str(data.get("status") or "Active").strip().lower()
    is_left_val = 1 if status_raw in ("inactive", "left", "1", "true") else 0

    if not name or (is_left_val == 0 and not mobile):
        return jsonify({"status": "error", "message": "CCE Name and Official Mobile Number are required!"}), 400

    init_db()
    target_lookup = (original_name or name).lower()
    try:
        with db_session() as conn:
            existing = conn.execute(
                "SELECT id, name, branch FROM cces WHERE LOWER(TRIM(name)) = ? LIMIT 1",
                (target_lookup,),
            ).fetchone()

            if existing:
                old_cce_nm = str(existing["name"] or original_name or "").strip()
                old_br = str(existing["branch"] or "").strip()
                if not branch and old_br:
                    branch = old_br
                conn.execute(
                    """
                    UPDATE cces
                    SET name = ?, branch = ?, followup_type = ?, mobile = ?, official_mobile = ?, login_id = ?, password = COALESCE(NULLIF(?, ''), password), is_left = ?
                    WHERE id = ?
                    """,
                    (name, branch, followup_type, mobile, mobile, login_id, password, is_left_val, existing["id"]),
                )
                renamed_cnt = 0
                if old_cce_nm and old_cce_nm.lower() != name.lower():
                    for sql_u, args_u in (
                        ("UPDATE customers SET cce_name = ?, cce_mobile = ? WHERE LOWER(TRIM(COALESCE(cce_name,''))) = ?", (name, mobile, old_cce_nm.lower())),
                        ("UPDATE customers SET prior_alert_cce = ? WHERE LOWER(TRIM(COALESCE(prior_alert_cce,''))) = ?", (name, old_cce_nm.lower())),
                        ("UPDATE customers SET temp_assigned_cce = ? WHERE LOWER(TRIM(COALESCE(temp_assigned_cce,''))) = ?", (name, old_cce_nm.lower())),
                        ("UPDATE followup_activity_logs SET cce_name = ? WHERE LOWER(TRIM(COALESCE(cce_name,''))) = ?", (name, old_cce_nm.lower())),
                    ):
                        renamed_cnt += int(conn.execute(sql_u, args_u).rowcount or 0)
                msg = f"CCE '{name}' updated successfully!" + (f" (Synced {renamed_cnt} record(s) from '{old_cce_nm}')" if renamed_cnt else "")
            else:
                conn.execute(
                    """
                    INSERT INTO cces (name, branch, followup_type, mobile, official_mobile, login_id, password, is_left)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (name, branch, followup_type, mobile, mobile, login_id, password or hash_password(name[:3] if name else ""), is_left_val),
                )
                msg = f"CCE '{name}' added successfully!"
        return jsonify({"status": "success", "message": msg})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/cce/get", methods=["GET"])
def get_cce_master():
    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM cces ORDER BY id ASC").fetchall()
            records = [
                {
                    "CCE Name": str(r["name"] or ""),
                    "Branch": str(r["branch"] or ""),
                    "Followup Type": str(r["followup_type"] or ""),
                    "Mobile Number": str(r["official_mobile"] or r["mobile"] or ""),
                    "Official Number": str(r["official_mobile"] or r["mobile"] or ""),
                    "Personal Number": str(r["personal_mobile"] or ""),
                    "Login ID": str(r["login_id"] or r["name"] or ""),
                    "Password": "",
                    "Status": "Inactive" if int(r["is_left"] or 0) == 1 else "Active",
                    "is_left": bool(int(r["is_left"] or 0)),
                }
                for r in rows
            ]
        return jsonify({"status": "success", "data": records})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/cce/delete", methods=["POST"])
def delete_cce_master():
    data = request.get_json() or {}
    name = str(data.get("name", "")).strip()
    if not name:
        return jsonify({"status": "error", "message": "CCE Name is required for deletion!"}), 400

    init_db()
    try:
        with db_session() as conn:
            existing = conn.execute(
                "SELECT id, name FROM cces WHERE LOWER(TRIM(name)) = ? LIMIT 1",
                (name.lower(),),
            ).fetchone()
            if not existing:
                return jsonify({"status": "error", "message": "CCE not found in CCE Master!"}), 404

            conn.execute("DELETE FROM cces WHERE id = ?", (existing["id"],))

            # Re-allocate untouched customers of this deleted CCE to active branch CCEs (or Unassigned if none)
            from db import pick_matching_cces
            active_cces = [
                {
                    "name": str(r["name"] or "").strip(),
                    "type": str(r["followup_type"] or ""),
                    "branch": str(r["branch"] or ""),
                    "mobile": str(r["official_mobile"] or r["mobile"] or ""),
                }
                for r in conn.execute("SELECT name, branch, followup_type, official_mobile, mobile FROM cces WHERE COALESCE(is_left, 0) = 0 ORDER BY id ASC").fetchall()
                if str(r["name"] or "").strip()
            ]
            untouched_rows = conn.execute(
                """
                SELECT id, service_type, branch
                FROM customers
                WHERE LOWER(TRIM(COALESCE(cce_name, ''))) = ?
                  AND LOWER(TRIM(COALESCE(f1_status, ''))) IN ('', 'pending')
                  AND LOWER(TRIM(COALESCE(current_status, ''))) IN ('', 'not started')
                  AND TRIM(COALESCE(appointment_date, '')) = ''
                  AND TRIM(COALESCE(contacted_status, '')) = ''
                ORDER BY id ASC
                """,
                (name.lower(),),
            ).fetchall()
            reallocated_count = 0
            for idx_u, ur in enumerate(untouched_rows):
                if active_cces:
                    pool = pick_matching_cces(active_cces, ur["service_type"] or "Paid Service", branch=ur["branch"] or "")
                    tgt = pool[idx_u % len(pool)]
                    conn.execute(
                        "UPDATE customers SET cce_name = ?, cce_mobile = ?, cce_transfer_note = ? WHERE id = ?",
                        (tgt["name"], tgt["mobile"], f"Re-allocated from deleted {existing['name']}", ur["id"]),
                    )
                else:
                    conn.execute("UPDATE customers SET cce_name = 'Unassigned', cce_mobile = '' WHERE id = ?", (ur["id"],))
                reallocated_count += 1

        return jsonify({
            "status": "success",
            "message": f"CCE '{name}' deleted! {reallocated_count} untouched customer(s) re-allocated (completed work preserved).",
            "unassigned_count": reallocated_count,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==========================================
# SERVICE ADVISOR MANAGEMENT ROUTES
# ==========================================

def _relink_staff_after_master_save(conn, staff_role, canonical_name, dms_aliases="", old_name=""):
    """
    When an Advisor or Technician's spelling/name/DMS aliases are saved in Master,
    automatically re-map S604/S605 (service_vehicles), S702 (psf_cards), and customers
    back to the canonical Advisor/Technician name with zero manual sync needed.
    """
    cn = str(canonical_name or "").strip()
    if not cn:
        return 0
    tokens_raw = [cn]
    if old_name and str(old_name).strip():
        tokens_raw.append(str(old_name).strip())
    for al in str(dms_aliases or "").split(","):
        if al.strip():
            tokens_raw.append(al.strip())
    exact_lows = {t.lower() for t in tokens_raw if t}
    norm_tokens = {re.sub(r"[^a-z0-9]+", "", t.lower()) for t in tokens_raw if re.sub(r"[^a-z0-9]+", "", t.lower())}

    def _matches(val):
        s = str(val or "").strip()
        if not s:
            return False
        if s.lower() in exact_lows:
            return True
        sn = re.sub(r"[^a-z0-9]+", "", s.lower())
        return bool(sn and sn in norm_tokens)

    relinked = 0
    if staff_role == "advisor":
        for r in conn.execute("SELECT id, original_advisor, advisor_name, is_relieved_advisor FROM psf_cards").fetchall():
            if _matches(r["advisor_name"]) or _matches(r["original_advisor"]):
                if str(r["advisor_name"] or "").strip() != cn or r["is_relieved_advisor"]:
                    conn.execute("UPDATE psf_cards SET advisor_name = ?, is_relieved_advisor = 0 WHERE id = ?", (cn, r["id"]))
                    relinked += 1
        for r in conn.execute("SELECT id, advisor_name FROM service_vehicles WHERE TRIM(COALESCE(advisor_name, '')) != ''").fetchall():
            if _matches(r["advisor_name"]) and str(r["advisor_name"] or "").strip() != cn:
                conn.execute("UPDATE service_vehicles SET advisor_name = ? WHERE id = ?", (cn, r["id"]))
                relinked += 1
        for r in conn.execute("SELECT id, prev_service_advisor, psf_advisor FROM customers WHERE TRIM(COALESCE(prev_service_advisor, '')) != '' OR TRIM(COALESCE(psf_advisor, '')) != ''").fetchall():
            upd_p = cn if _matches(r["prev_service_advisor"]) and str(r["prev_service_advisor"] or "").strip() != cn else None
            upd_psf = cn if _matches(r["psf_advisor"]) and str(r["psf_advisor"] or "").strip() != cn else None
            if upd_p or upd_psf:
                conn.execute(
                    "UPDATE customers SET prev_service_advisor = COALESCE(?, prev_service_advisor), psf_advisor = COALESCE(?, psf_advisor) WHERE id = ?",
                    (upd_p, upd_psf, r["id"]),
                )
                relinked += 1
    elif staff_role == "technician":
        for r in conn.execute("SELECT id, technician_name FROM service_vehicles WHERE TRIM(COALESCE(technician_name, '')) != ''").fetchall():
            if _matches(r["technician_name"]) and str(r["technician_name"] or "").strip() != cn:
                conn.execute("UPDATE service_vehicles SET technician_name = ? WHERE id = ?", (cn, r["id"]))
                relinked += 1
        for r in conn.execute("SELECT id, technician_name FROM psf_cards WHERE TRIM(COALESCE(technician_name, '')) != ''").fetchall():
            if _matches(r["technician_name"]) and str(r["technician_name"] or "").strip() != cn:
                conn.execute("UPDATE psf_cards SET technician_name = ? WHERE id = ?", (cn, r["id"]))
                relinked += 1
        for r in conn.execute("SELECT id, prev_service_technician, psf_technician FROM customers WHERE TRIM(COALESCE(prev_service_technician, '')) != '' OR TRIM(COALESCE(psf_technician, '')) != ''").fetchall():
            upd_p = cn if _matches(r["prev_service_technician"]) and str(r["prev_service_technician"] or "").strip() != cn else None
            upd_psf = cn if _matches(r["psf_technician"]) and str(r["psf_technician"] or "").strip() != cn else None
            if upd_p or upd_psf:
                conn.execute(
                    "UPDATE customers SET prev_service_technician = COALESCE(?, prev_service_technician), psf_technician = COALESCE(?, psf_technician) WHERE id = ?",
                    (upd_p, upd_psf, r["id"]),
                )
                relinked += 1
    return relinked


@master_bp.route("/api/advisor/save", methods=["POST"])
def save_advisor_master():
    data = request.get_json() or {}
    original_name = str(data.get("original_name", "")).strip()
    name = str(data.get("name", "")).strip()
    branch = str(data.get("branch", "")).strip()
    mobile = str(data.get("official_mobile") or data.get("mobile") or "").strip()
    login_id = str(data.get("login_id", "")).strip() or name
    password = hash_password(str(data.get("password", "")).strip())
    eff_from = str(data.get("branch_effective_from") or "").strip()
    eff_to = str(data.get("branch_effective_to") or "").strip()
    dms_aliases = str(data.get("dms_aliases") or "").strip()
    pd_category = str(data.get("pd_category") or "Both").strip() or "Both"
    if pd_category not in ("EV Only", "ICE Only", "Both"):
        pd_category = "Both"
    status_val = "Inactive" if str(data.get("status") or "Active").strip().lower() == "inactive" else "Active"

    if not name or (status_val != "Inactive" and not mobile):
        return jsonify({"status": "error", "message": "Advisor Name and Official Mobile Number are required!"}), 400

    init_db()
    target_lookup = (original_name or name).lower()
    try:
        with db_session() as conn:
            existing = conn.execute(
                "SELECT id, branch FROM advisors WHERE LOWER(TRIM(name)) = ? LIMIT 1",
                (target_lookup,),
            ).fetchone()
            if existing:
                old_br = str(existing["branch"] or "").strip()
                if not branch and old_br:
                    branch = old_br
                conn.execute(
                    """
                    UPDATE advisors
                    SET name = ?, branch = ?, mobile = ?, official_mobile = ?, login_id = ?, password = COALESCE(NULLIF(?, ''), password), dms_aliases = ?, pd_category = ?, status = ?
                    WHERE id = ?
                    """,
                    (name, branch, mobile, mobile, login_id, password, dms_aliases, pd_category, status_val, existing["id"]),
                )
                if branch and (eff_from or normalize_branch_label(old_br) != normalize_branch_label(branch)):
                    use_from = eff_from or datetime.now().strftime("%Y-%m-%d")
                    conn.execute(
                        """
                        INSERT INTO staff_branch_history (staff_role, staff_name, branch, effective_from, effective_to, notes, created_at)
                        VALUES ('advisor', ?, ?, ?, ?, 'Updated in Service Advisor Master', ?)
                        """,
                        (name, normalize_branch_label(branch), use_from, eff_to, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                    )
                relinked_cnt = _relink_staff_after_master_save(conn, "advisor", name, dms_aliases=dms_aliases, old_name=original_name)
                reapp = reapply_branch_tenure_for_staff(conn, "advisor", name)
                msg = f"Service Advisor '{name}' updated successfully!" + (f" (Auto re-mapped {relinked_cnt} DMS/history record(s))" if relinked_cnt else "") + (f" (Synced {reapp['sv_updated']} service & {reapp['cust_updated']} follow-up branch)" if (reapp.get('sv_updated') or reapp.get('cust_updated')) else "")
            else:
                conn.execute(
                    """
                    INSERT INTO advisors (name, branch, mobile, official_mobile, login_id, password, dms_aliases, pd_category, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (name, branch, mobile, mobile, login_id, password or hash_password(name[:3] if name else ""), dms_aliases, pd_category, status_val),
                )
                if branch:
                    use_from = eff_from or datetime.now().strftime("%Y-%m-%d")
                    conn.execute(
                        """
                        INSERT INTO staff_branch_history (staff_role, staff_name, branch, effective_from, effective_to, notes, created_at)
                        VALUES ('advisor', ?, ?, ?, ?, 'Created in Service Advisor Master', ?)
                        """,
                        (name, normalize_branch_label(branch), use_from, eff_to, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                    )
                relinked_cnt = _relink_staff_after_master_save(conn, "advisor", name, dms_aliases=dms_aliases, old_name=original_name)
                msg = f"Service Advisor '{name}' added successfully!" + (f" (Auto re-mapped {relinked_cnt} DMS/history record(s))" if relinked_cnt else "")
        return jsonify({"status": "success", "message": msg})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/advisor/get", methods=["GET"])
def get_advisor_master():
    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM advisors ORDER BY id ASC").fetchall()
            records = [
                {
                    "Advisor Name": str(r["name"] or ""),
                    "Branch": str(r["branch"] or ""),
                    "Mobile Number": str(r["official_mobile"] or r["mobile"] or ""),
                    "Official Number": str(r["official_mobile"] or r["mobile"] or ""),
                    "Personal Number": str(r["personal_mobile"] or ""),
                    "Login ID": str(r["login_id"] or r["name"] or ""),
                    "Password": "",
                    "Status": str(r["status"] or "Active"),
                    "P&D Category": str(r["pd_category"] or "Both") if "pd_category" in r.keys() else "Both",
                }
                for r in rows
            ]
        return jsonify({"status": "success", "data": records})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/advisor/delete", methods=["POST"])
def delete_advisor_master():
    data = request.get_json() or {}
    name = str(data.get("name", "")).strip()
    if not name:
        return jsonify({"status": "error", "message": "Advisor Name is required for deletion!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cur = conn.execute(
                "DELETE FROM advisors WHERE LOWER(TRIM(name)) = ?",
                (name.lower(),),
            )
            if cur.rowcount > 0:
                return jsonify({"status": "success", "message": f"Advisor '{name}' deleted successfully!"})
        return jsonify({"status": "error", "message": "Advisor not found!"}), 404
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==========================================
# ADMIN USER MANAGEMENT ROUTES
# ==========================================

@master_bp.route("/api/admin_user/save", methods=["POST"])
def save_admin_user():
    data = request.get_json() or {}
    original_login = str(data.get("original_login_id", "")).strip()
    name = str(data.get("name", "")).strip()
    mobile = str(data.get("mobile", "")).strip()
    login_id = str(data.get("login_id", "")).strip()
    password = hash_password(str(data.get("password", "")).strip())
    perms_list = parse_permissions_list(data.get("permissions", []))
    perms_json = json.dumps(perms_list)
    access_mode = "view_only" if str(data.get("access_mode") or "").strip().lower() == "view_only" else "editable"
    from db import parse_allowed_dealers
    allowed_dealers = parse_allowed_dealers(data.get("allowed_dealers"))
    allowed_dealers_json = json.dumps(allowed_dealers)

    if not name or not mobile or not login_id:
        return jsonify({"status": "error", "message": "Admin Name, Mobile, Login ID, and Password are required!"}), 400

    init_db()
    lookup_key = (original_login or login_id).lower()
    try:
        with db_session() as conn:
            existing = conn.execute(
                "SELECT id FROM admins WHERE LOWER(TRIM(login_id)) = ? OR LOWER(TRIM(name)) = ? LIMIT 1",
                (lookup_key, name.lower()),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE admins
                    SET name = ?, mobile = ?, login_id = ?, password = COALESCE(NULLIF(?, ''), password),
                        permissions_json = ?, access_mode = ?, allowed_dealers_json = ?
                    WHERE id = ?
                    """,
                    (name, mobile, login_id, password, perms_json, access_mode, allowed_dealers_json, existing["id"]),
                )
                msg = f"Admin '{name}' updated successfully! ({'View Only' if access_mode == 'view_only' else 'Editable'})"
            else:
                if not password:
                    return jsonify({"status": "error", "message": "Password is required for a new account!"}), 400
                conn.execute(
                    """
                    INSERT INTO admins (name, mobile, login_id, password, permissions_json, access_mode, allowed_dealers_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (name, mobile, login_id, password, perms_json, access_mode, allowed_dealers_json),
                )
                msg = f"Admin '{name}' added successfully! ({'View Only' if access_mode == 'view_only' else 'Editable'})"
        return jsonify({"status": "success", "message": msg})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/admin_user/get", methods=["GET"])
def get_admin_users():
    init_db()
    try:
        from db import parse_allowed_dealers
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM admins ORDER BY id ASC").fetchall()
            records = [
                {
                    "Admin Name": str(r["name"] or ""),
                    "Mobile Number": str(r["mobile"] or ""),
                    "Login ID": str(r["login_id"] or ""),
                    "Password": "",
                    "permissions": parse_permissions_list(r["permissions_json"]) if "permissions_json" in r.keys() else [],
                    "access_mode": str(r["access_mode"] or "editable").strip().lower() if "access_mode" in r.keys() else "editable",
                    "allowed_dealers": parse_allowed_dealers(r["allowed_dealers_json"]) if "allowed_dealers_json" in r.keys() else ["ALL"],
                }
                for r in rows
            ]
        return jsonify({"status": "success", "data": records})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==========================================
# DYNAMIC SUPER ADMIN CREATION & MANAGEMENT (SUPER ADMIN ONLY)
# ==========================================

def _owner_edit_denied(conn, target_row):
    """Only the owner may change the owner account. Returns an error response or None."""
    if not is_owner_row(target_row):
        return None
    me = super_admin_row_by_login(conn, session.get("login_id"))
    if me and me["id"] == target_row["id"]:
        return None
    return jsonify({"status": "error", "message": "Only the owner can change the owner account."}), 403


def _owner_delete_denied(target_row):
    if is_owner_row(target_row):
        return jsonify({"status": "error", "message": "The owner account cannot be removed."}), 403
    return None


@master_bp.route("/api/super_admin_users/get", methods=["GET"])
def get_super_admin_users():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM super_admin ORDER BY id ASC").fetchall()
            records = [
                {
                    "id": r["id"],
                    "name": str(r["name"] or ""),
                    "mobile": str(r["personal_mobile"] or SUPER_ADMIN_WHATSAPP),
                    "login_id": str(r["login_id"] or ""),
                    "password": "",
                    "category": str(r["category"] or "Owner") if "category" in r.keys() else "Owner",
                    "is_owner": is_owner_row(r),
                }
                for r in rows
            ]
        return jsonify({"status": "success", "data": records})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/super_admin_users/save", methods=["POST"])
def save_super_admin_user():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    data = request.get_json() or {}
    original_login = str(data.get("original_login_id") or "").strip()
    name = str(data.get("name") or "").strip()
    mobile = str(data.get("mobile") or data.get("whatsapp_number") or "").strip()
    login_id = str(data.get("login_id") or "").strip()
    password = hash_password(str(data.get("password") or "").strip())
    category = str(data.get("category") or "Partner / Management").strip()

    if not name or not mobile or not login_id:
        return jsonify({"status": "error", "message": "Name, Mobile/WhatsApp, Login ID, and Password are required!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lookup_key = (original_login or login_id).lower()
    try:
        with db_session() as conn:
            existing = conn.execute(
                "SELECT id FROM super_admin WHERE LOWER(TRIM(login_id)) = ? OR LOWER(TRIM(name)) = ? LIMIT 1",
                (lookup_key, name.lower()),
            ).fetchone()
            if existing:
                denied = _owner_edit_denied(conn, conn.execute("SELECT * FROM super_admin WHERE id = ?", (existing["id"],)).fetchone())
                if denied:
                    return denied
                conn.execute(
                    """
                    UPDATE super_admin
                    SET name = ?, personal_mobile = ?, login_id = ?, password = COALESCE(NULLIF(?, ''), password), category = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (name, mobile, login_id, password, category, now_str, existing["id"]),
                )
                msg = f"Super Admin '{name}' updated successfully!"
            else:
                if not password:
                    return jsonify({"status": "error", "message": "Password is required for a new account!"}), 400
                conn.execute(
                    """
                    INSERT INTO super_admin (name, personal_mobile, login_id, password, category, permissions_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, '["all"]', ?)
                    """,
                    (name, mobile, login_id, password, category, now_str),
                )
                msg = f"New Super Admin '{name}' added successfully!"
        return jsonify({"status": "success", "message": msg})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/super_admin_users/delete", methods=["POST"])
def delete_super_admin_user():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    data = request.get_json() or {}
    login_id = str(data.get("login_id") or "").strip()
    if not login_id:
        return jsonify({"status": "error", "message": "Login ID required!"}), 400
    init_db()
    try:
        with db_session() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM super_admin").fetchone()[0]
            if cnt <= 1:
                return jsonify({"status": "error", "message": "Cannot delete the last remaining Super Admin!"}), 400
            denied = _owner_delete_denied(super_admin_row_by_login(conn, login_id))
            if denied:
                return denied
            cur = conn.execute("DELETE FROM super_admin WHERE LOWER(TRIM(login_id)) = LOWER(?)", (login_id,))
            if cur.rowcount > 0:
                return jsonify({"status": "success", "message": f"Super Admin '{login_id}' deleted!"})
        return jsonify({"status": "error", "message": "Super Admin not found!"}), 404
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/admin_user/delete", methods=["POST"])
def delete_admin_user():
    data = request.get_json() or {}
    login_id = str(data.get("login_id", "")).strip()
    name = str(data.get("name", "")).strip()
    if not login_id and not name:
        return jsonify({"status": "error", "message": "Admin Login ID or Name is required!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cur = conn.execute(
                "DELETE FROM admins WHERE (TRIM(?) != '' AND LOWER(TRIM(login_id)) = LOWER(TRIM(?))) "
                "OR (TRIM(?) != '' AND LOWER(TRIM(name)) = LOWER(TRIM(?)))",
                (login_id, login_id, name, name),
            )
            if cur.rowcount > 0:
                return jsonify({"status": "success", "message": "Admin user deleted successfully!"})
        return jsonify({"status": "error", "message": "Admin user not found!"}), 404
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==========================================
# UPLOADER USER MANAGEMENT ROUTES
# ==========================================

@master_bp.route("/api/uploader_user/save", methods=["POST"])
def save_uploader_user():
    data = request.get_json() or {}
    original_name = str(data.get("original_name", "")).strip()
    name = str(data.get("name", "")).strip()
    mobile = str(data.get("official_mobile") or data.get("mobile") or "").strip()
    login_id = str(data.get("login_id", "")).strip() or name
    password = hash_password(str(data.get("password", "")).strip())
    allow_followup_dashboard = 1 if data.get("allow_followup_dashboard") else 0
    cce_scope_raw = data.get("cce_scope") or []
    if isinstance(cce_scope_raw, str):
        cce_scope_list = [x.strip() for x in cce_scope_raw.split(",") if x.strip()]
    elif isinstance(cce_scope_raw, list):
        cce_scope_list = [str(x).strip() for x in cce_scope_raw if str(x).strip()]
    else:
        cce_scope_list = []

    if not name or not mobile:
        return jsonify({"status": "error", "message": "Uploader Name and Official Mobile Number are required!"}), 400

    init_db()
    target_lookup = (original_name or name).lower()
    try:
        with db_session() as conn:
            existing = conn.execute(
                "SELECT id FROM uploaders WHERE LOWER(TRIM(name)) = ? LIMIT 1",
                (target_lookup,),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE uploaders
                    SET name = ?, mobile = ?, official_mobile = ?, login_id = ?, password = COALESCE(NULLIF(?, ''), password),
                        allow_followup_dashboard = ?, cce_scope_json = ?
                    WHERE id = ?
                    """,
                    (
                        name, mobile, mobile, login_id, password,
                        allow_followup_dashboard, json.dumps(cce_scope_list), existing["id"],
                    ),
                )
                msg = f"Uploader '{name}' updated successfully!"
            else:
                conn.execute(
                    """
                    INSERT INTO uploaders (name, mobile, official_mobile, login_id, password, allow_followup_dashboard, cce_scope_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (name, mobile, mobile, login_id, password or hash_password(name[:3] if name else ""), allow_followup_dashboard, json.dumps(cce_scope_list)),
                )
                msg = f"Uploader '{name}' added successfully!"
        return jsonify({"status": "success", "message": msg})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/uploader_user/get", methods=["GET"])
def get_uploader_users():
    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM uploaders ORDER BY id ASC").fetchall()
            records = []
            for r in rows:
                try:
                    scope_arr = json.loads(r["cce_scope_json"] or "[]")
                except Exception:
                    scope_arr = []
                records.append({
                    "Uploader Name": str(r["name"] or ""),
                    "Mobile Number": str(r["official_mobile"] or r["mobile"] or ""),
                    "Official Number": str(r["official_mobile"] or r["mobile"] or ""),
                    "Personal Number": str(r["personal_mobile"] or ""),
                    "Login ID": str(r["login_id"] or r["name"] or ""),
                    "Password": "",
                    "allow_followup_dashboard": bool(r["allow_followup_dashboard"]),
                    "cce_scope": scope_arr,
                })
        return jsonify({"status": "success", "data": records})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/uploader_user/delete", methods=["POST"])
def delete_uploader_user():
    data = request.get_json() or {}
    name = str(data.get("name", "")).strip()
    if not name:
        return jsonify({"status": "error", "message": "Uploader Name is required for deletion!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cur = conn.execute(
                "DELETE FROM uploaders WHERE LOWER(TRIM(name)) = ?",
                (name.lower(),),
            )
            if cur.rowcount > 0:
                return jsonify({"status": "success", "message": f"Uploader '{name}' deleted successfully!"})
        return jsonify({"status": "error", "message": "Uploader not found!"}), 404
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==========================================
# TECHNICIAN MANAGEMENT ROUTES
# ==========================================

@master_bp.route("/api/technician/save", methods=["POST"])
def save_technician_master():
    data = request.get_json() or {}
    original_name = str(data.get("original_name", "")).strip()
    name = str(data.get("name", "")).strip()
    branch = str(data.get("branch", "")).strip()
    designation = str(data.get("designation", "")).strip() or "Technician"
    mobile = str(data.get("mobile", "")).strip()
    login_id = str(data.get("login_id", "")).strip() or name
    password = hash_password(str(data.get("password", "")).strip())
    eff_from = str(data.get("branch_effective_from") or "").strip()
    eff_to = str(data.get("branch_effective_to") or "").strip()
    dms_aliases = str(data.get("dms_aliases") or "").strip()
    pd_category = str(data.get("pd_category") or "Both").strip() or "Both"
    if pd_category not in ("EV Only", "ICE Only", "Both"):
        pd_category = "Both"
    raw_status = str(data.get("status") or "Active").strip().lower()
    status = "Inactive" if raw_status == "inactive" else "Active"

    if not name or (status != "Inactive" and not mobile):
        err_msg = "Technician Name is required!" if status == "Inactive" else "Technician Name and Mobile Number are required!"
        return jsonify({"status": "error", "message": err_msg}), 400

    init_db()
    target_lookup = (original_name or name).lower()
    try:
        with db_session() as conn:
            from db import get_dealer_branding
            _tb_brand = get_dealer_branding(conn)
            _tb_eff = [str(b.get("name") or "").strip() for b in (_tb_brand.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
            _tb_def_br = _tb_eff[0] if (not _tb_brand.get("has_branches") and _tb_eff) else ""
            existing = conn.execute(
                "SELECT id, branch FROM technicians WHERE LOWER(TRIM(name)) = ? LIMIT 1",
                (target_lookup,),
            ).fetchone()
            if existing:
                old_br = str(existing["branch"] or "").strip()
                eff_branch = branch or old_br or _tb_def_br
                conn.execute(
                    """
                    UPDATE technicians
                    SET name = ?, branch = ?, designation = ?, mobile = ?, login_id = ?, password = COALESCE(NULLIF(?, ''), password), status = ?, dms_aliases = ?
                    WHERE id = ?
                    """,
                    (name, eff_branch, designation, mobile, login_id, password, status, dms_aliases, existing["id"]),
                )
                if eff_branch and (eff_from or normalize_branch_label(old_br) != normalize_branch_label(eff_branch)):
                    use_from = eff_from or datetime.now().strftime("%Y-%m-%d")
                    conn.execute(
                        """
                        INSERT INTO staff_branch_history (staff_role, staff_name, branch, effective_from, effective_to, notes, created_at)
                        VALUES ('technician', ?, ?, ?, ?, 'Updated in Technician Master', ?)
                        """,
                        (name, normalize_branch_label(eff_branch), use_from, eff_to, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                    )
                relinked_cnt = _relink_staff_after_master_save(conn, "technician", name, dms_aliases=dms_aliases, old_name=original_name)
                msg = f"Technician '{name}' updated successfully!" + (f" (Auto re-mapped {relinked_cnt} DMS/history record(s))" if relinked_cnt else "")
            else:
                eff_branch = branch or _tb_def_br
                conn.execute(
                    """
                    INSERT INTO technicians (name, branch, designation, mobile, login_id, password, status, dms_aliases)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (name, eff_branch, designation, mobile, login_id, password or hash_password(name[:3] if name else ""), status, dms_aliases),
                )
                if eff_branch:
                    use_from = eff_from or datetime.now().strftime("%Y-%m-%d")
                    conn.execute(
                        """
                        INSERT INTO staff_branch_history (staff_role, staff_name, branch, effective_from, effective_to, notes, created_at)
                        VALUES ('technician', ?, ?, ?, ?, 'Created in Technician Master', ?)
                        """,
                        (name, normalize_branch_label(eff_branch), use_from, eff_to, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                    )
                relinked_cnt = _relink_staff_after_master_save(conn, "technician", name, dms_aliases=dms_aliases, old_name=original_name)
                msg = f"Technician '{name}' added successfully!" + (f" (Auto re-mapped {relinked_cnt} DMS/history record(s))" if relinked_cnt else "")
        return jsonify({"status": "success", "message": msg})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/technician/get", methods=["GET"])
def get_technicians_master():
    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM technicians ORDER BY id ASC").fetchall()
            records = [
                {
                    "Technician Name": str(r["name"] or ""),
                    "Branch": str(r["branch"] or ""),
                    "Designation": str(r["designation"] or "Technician"),
                    "Mobile Number": str(r["mobile"] or ""),
                    "Login ID": str(r["login_id"] or r["name"] or ""),
                    "Password": "",
                    "Status": str(r["status"] or "Active"),
                    "P&D Category": str(r["pd_category"] or "Both") if "pd_category" in r.keys() else "Both",
                }
                for r in rows
            ]
        return jsonify({"status": "success", "data": records})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/technician/delete", methods=["POST"])
def delete_technician_master():
    data = request.get_json() or {}
    name = str(data.get("name", "")).strip()
    if not name:
        return jsonify({"status": "error", "message": "Technician Name is required!"}), 400

    init_db()
    try:
        with db_session() as conn:
            cur = conn.execute(
                "DELETE FROM technicians WHERE LOWER(TRIM(name)) = ?",
                (name.lower(),),
            )
            if cur.rowcount > 0:
                return jsonify({"status": "success", "message": f"Technician '{name}' deleted successfully!"})
        return jsonify({"status": "error", "message": "Technician not found!"}), 404
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==========================================
# PD CHARGE MASTER ROUTES
# ==========================================

@master_bp.route("/api/pd_charge/get", methods=["GET"])
def get_pd_charge_slabs():
    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM pd_charge_slabs ORDER BY id ASC").fetchall()
            out = [
                {
                    "Vehicle Condition": str(r["vehicle_condition"] or ""),
                    "Base Max KM": r["base_max_km"],
                    "Base Charge": r["base_charge"],
                    "Mid Max KM": r["mid_max_km"],
                    "Mid Per KM": r["mid_per_km"],
                    "High Per KM": r["high_per_km"],
                }
                for r in rows
            ]
        if not out:
            out = [
                {
                    "Vehicle Condition": s["vehicle_condition"],
                    "Base Max KM": s["base_max_km"],
                    "Base Charge": s["base_charge"],
                    "Mid Max KM": s["mid_max_km"],
                    "Mid Per KM": s["mid_per_km"],
                    "High Per KM": s["high_per_km"],
                }
                for s in DEFAULT_PD_SLABS
            ]
        return jsonify({"status": "success", "data": out})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/pd_charge/save", methods=["POST"])
def save_pd_charge_slabs():
    data = request.get_json() or {}
    slabs = data.get("slabs", [])
    if not slabs:
        return jsonify({"status": "error", "message": "Slab configuration is required!"}), 400

    init_db()
    try:
        with db_session() as conn:
            for s in slabs:
                cond = str(s.get("Vehicle Condition", "")).strip()
                if not cond:
                    continue
                b_max = _to_float(s.get("Base Max KM", 5), 5.0)
                b_chg = _to_float(s.get("Base Charge", 0), 0.0)
                m_max = _to_float(s.get("Mid Max KM", 15), 15.0)
                m_per = _to_float(s.get("Mid Per KM", 10), 10.0)
                h_per = _to_float(s.get("High Per KM", 15), 15.0)

                conn.execute(
                    """
                    INSERT INTO pd_charge_slabs (
                        vehicle_condition, base_max_km, base_charge, mid_max_km, mid_per_km, high_per_km
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(vehicle_condition) DO UPDATE SET
                        base_max_km = excluded.base_max_km,
                        base_charge = excluded.base_charge,
                        mid_max_km = excluded.mid_max_km,
                        mid_per_km = excluded.mid_per_km,
                        high_per_km = excluded.high_per_km
                    """,
                    (cond, b_max, b_chg, m_max, m_per, h_per),
                )
        return jsonify({"status": "success", "message": "PD Charge Master saved successfully!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==========================================
# PASSWORD RESET ROUTE (SUPER ADMIN ONLY)
# ==========================================

@master_bp.route("/api/user/reset_password", methods=["POST"])
def reset_any_user_password():
    data = request.get_json() or {}
    role_type = str(data.get("role_type", "")).strip().lower()
    target_user = str(data.get("target_user", "")).strip()
    new_password = str(data.get("new_password", "")).strip()

    if not role_type or not target_user or not new_password:
        return jsonify({"status": "error", "message": "Role, User, and New Password are required!"}), 400

    table_map = {
        "cce": "cces",
        "advisor": "advisors",
        "admin": "admins",
        "uploader": "uploaders",
        "technician": "technicians",
    }
    table_name = table_map.get(role_type)
    if not table_name:
        return jsonify({"status": "error", "message": "Invalid user role selected!"}), 400

    init_db()
    t_low = target_user.lower()
    try:
        with db_session() as conn:
            row = conn.execute(
                f"SELECT id, name, login_id FROM {table_name} WHERE LOWER(TRIM(login_id)) = ? OR LOWER(TRIM(name)) = ? LIMIT 1",
                (t_low, t_low),
            ).fetchone()
            if not row:
                return jsonify({"status": "error", "message": f"User '{target_user}' not found!"}), 404

            conn.execute(
                f"UPDATE {table_name} SET password = ? WHERE id = ?",
                (hash_password(new_password), row["id"]),
            )
            display_name = row["name"] or row["login_id"] or target_user
        return jsonify({
            "status": "success",
            "message": f"Password reset successfully for '{display_name}'!",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==========================================
# SUPER ADMIN DATABASE VIEWER & TEST CLEANUP
# ==========================================

ADMIN_DB_TABLE_CONFIG = {
    "customers": {
        "columns": [
            "id", "customer_name", "reg_no", "frame_no", "mobile_1",
            "service_type", "source", "cce_name", "branch", "current_status", "uploaded_at",
        ],
        "search_cols": ["customer_name", "reg_no", "frame_no", "mobile_1", "mobile_2", "source", "cce_name", "current_status"],
        "source_col": "source",
        "date_col": "uploaded_at",
    },
    "service_vehicles": {
        "columns": [
            "id", "customer_name", "reg_no", "frame_no", "mobile_1",
            "service_type", "service_category", "job_card_date", "branch", "source", "uploaded_at",
        ],
        "search_cols": ["customer_name", "reg_no", "frame_no", "mobile", "mobile_1", "service_type", "source", "branch"],
        "source_col": "source",
        "date_col": "uploaded_at",
    },
    "pickup_drop": {
        "columns": [
            "id", "customer_id", "customer_name", "reg_no", "branch",
            "type_of_request", "booking_confirmation_status", "pickup_status",
            "pickup_otp", "allocated_technician", "allocated_advisor", "created_at",
        ],
        "search_cols": ["customer_name", "reg_no", "frame_no", "mobile_1", "branch", "source", "allocated_technician", "allocated_advisor"],
        "source_col": "source",
        "date_col": "created_at",
    },
    "sync_logs": {
        "columns": ["id", "action_type", "status", "summary", "created_at"],
        "search_cols": ["action_type", "status", "summary", "details_json"],
        "source_col": None,
        "date_col": "created_at",
    },
}


def _check_super_admin_role():
    """Verify request originates from Super Admin role and detect/log role tampering."""
    body = request.get_json(silent=True) or {}
    role = str(
        request.args.get("role")
        or body.get("role")
        or request.headers.get("X-User-Role")
        or ""
    ).strip().lower()
    sess_role = str(session.get("user_role") or "").strip().lower()
    sess_user = str(session.get("user_name") or body.get("actor_name") or "").strip()
    if not role and sess_role == "super_admin":
        role = "super_admin"
    if sess_role and sess_role != "super_admin":
        log_security_tamper(
            sess_user, sess_role, role or "super_admin", request.path,
            ip_address=request.remote_addr or "",
            details=f"Session role '{sess_role}' attempted Super Admin action.",
        )
        return False, (jsonify({"status": "error", "message": "Unauthorized! Security Tamper Alert sent to Super Admin."}), 403)
    if role != "super_admin":
        if role:
            log_security_tamper(
                sess_user, role, "super_admin", request.path,
                ip_address=request.remote_addr or "",
                details=f"Role '{role}' attempted Super Admin endpoint.",
            )
        return False, (jsonify({"status": "error", "message": "Super Admin access required!"}), 403)
    return True, None


def _get_table_counts(conn):
    counts = {}
    for tbl in ADMIN_DB_TABLE_CONFIG:
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}").fetchone()
        counts[tbl] = int(row["cnt"]) if row else 0
    return counts


@master_bp.route("/api/admin/db/stats", methods=["GET"])
def admin_db_stats():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp

    init_db()
    try:
        with db_session() as conn:
            counts = _get_table_counts(conn)
            cur_ym = datetime.now().strftime("%Y-%m")
            _active_dc = get_active_dealer_code()
            m_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM (
                    SELECT UPPER(TRIM(COALESCE(NULLIF(TRIM(reg_no), ''), frame_no))) AS veh_key
                    FROM customers
                    WHERE dealer_code = ?
                      AND (TRIM(COALESCE(reg_no, '')) != '' OR TRIM(COALESCE(frame_no, '')) != '')
                    UNION
                    SELECT UPPER(TRIM(COALESCE(NULLIF(TRIM(reg_no), ''), frame_no))) AS veh_key
                    FROM service_vehicles
                    WHERE dealer_code = ?
                      AND (TRIM(COALESCE(reg_no, '')) != '' OR TRIM(COALESCE(frame_no, '')) != '')
                ) _m_uni
                """,
                (_active_dc, _active_dc),
            ).fetchone()
            live_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM customers
                WHERE TRIM(COALESCE(deferred_until, '')) = ''
                  AND LOWER(COALESCE(current_status, '')) NOT LIKE '%90 day%'
                  AND LOWER(COALESCE(current_status, '')) NOT LIKE '%service done%'
                  AND LOWER(COALESCE(current_status, '')) NOT LIKE '%dropped%'
                  AND LOWER(COALESCE(current_status, '')) NOT LIKE '%skipped%'
                """
            ).fetchone()
            month_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM customers
                WHERE TRIM(COALESCE(deferred_until, '')) = ''
                  AND LOWER(COALESCE(current_status, '')) NOT LIKE '%90 day%'
                  AND (
                      SUBSTR(COALESCE(NULLIF(TRIM(uploaded_at), ''), created_at, ''), 1, 7) = ?
                      OR SUBSTR(COALESCE(service_due_date, ''), 1, 7) = ?
                  )
                """,
                (cur_ym, cur_ym),
            ).fetchone()
            counts["total_customer_master"] = int(m_row["cnt"] or 0) if m_row else 0
            counts["active_live_followup"] = int(live_row["cnt"] or 0) if live_row else 0
            counts["this_month_allocated"] = int(month_row["cnt"] or 0) if month_row else 0
            counts["current_month"] = cur_ym
            cust_batches = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT COALESCE(NULLIF(TRIM(source), ''), '(Empty)') AS source,
                           SUBSTR(COALESCE(uploaded_at, ''), 1, 10) AS upload_date,
                           COUNT(*) AS cnt,
                           MAX(id) AS max_id
                    FROM customers
                    GROUP BY source, upload_date
                    ORDER BY max_id DESC
                    LIMIT 30
                    """
                ).fetchall()
            ]
            sv_batches = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT COALESCE(NULLIF(TRIM(source), ''), '(Empty)') AS source,
                           SUBSTR(COALESCE(uploaded_at, ''), 1, 10) AS upload_date,
                           COUNT(*) AS cnt,
                           MAX(id) AS max_id
                    FROM service_vehicles
                    GROUP BY source, upload_date
                    ORDER BY max_id DESC
                    LIMIT 30
                    """
                ).fetchall()
            ]
        return jsonify({
            "status": "success",
            "counts": counts,
            "customer_batches": cust_batches,
            "service_vehicle_batches": sv_batches,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/admin/db/browse", methods=["GET"])
def admin_db_browse():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp

    table = str(request.args.get("table", "customers")).strip().lower()
    if table not in ADMIN_DB_TABLE_CONFIG:
        return jsonify({"status": "error", "message": "Invalid table selected!"}), 400

    q = str(request.args.get("q", "")).strip()
    source_filter = str(request.args.get("source", "")).strip()
    raw_limit = str(request.args.get("limit", "100")).strip().lower()
    if raw_limit == "all":
        limit = 20000
    else:
        try:
            limit = max(1, min(20000, int(raw_limit)))
        except Exception:
            limit = 100
    try:
        offset = max(0, int(request.args.get("offset", 0)))
    except Exception:
        offset = 0

    cfg = ADMIN_DB_TABLE_CONFIG[table]
    cols = cfg["columns"]
    where_parts = []
    params = []

    if source_filter and cfg["source_col"]:
        if source_filter == "__EMPTY__":
            where_parts.append(f"TRIM(COALESCE({cfg['source_col']}, '')) = ''")
        else:
            where_parts.append(f"TRIM(COALESCE({cfg['source_col']}, '')) = ?")
            params.append(source_filter)

    if q:
        q_like = f"%{q}%"
        or_clauses = [f"LOWER(COALESCE(CAST({c} AS TEXT), '')) LIKE LOWER(?)" for c in cfg["search_cols"]]
        q_params = [q_like] * len(cfg["search_cols"])
        if q.isdigit():
            or_clauses.append("id = ?")
            q_params.append(int(q))
        where_parts.append("(" + " OR ".join(or_clauses) + ")")
        params.extend(q_params)

    where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
    sel_cols = ", ".join(cols)

    init_db()
    try:
        with db_session() as conn:
            counts = _get_table_counts(conn)
            total_row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table} {where_sql}", params).fetchone()
            total_count = int(total_row["cnt"]) if total_row else 0

            data_rows = conn.execute(
                f"SELECT {sel_cols} FROM {table} {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
            rows = [{c: ("" if r[c] is None else str(r[c])) for c in cols} for r in data_rows]

            sources = []
            if cfg["source_col"]:
                s_rows = conn.execute(
                    f"SELECT DISTINCT TRIM(COALESCE({cfg['source_col']}, '')) AS s FROM {table} ORDER BY s ASC"
                ).fetchall()
                sources = [r["s"] for r in s_rows if r["s"]]

        return jsonify({
            "status": "success",
            "table": table,
            "columns": cols,
            "rows": rows,
            "total_count": total_count,
            "limit": limit,
            "offset": offset,
            "sources": sources,
            "counts": counts,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/admin/db/delete_records", methods=["POST"])
def admin_db_delete_records():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp

    data = request.get_json() or {}
    table = str(data.get("table", "")).strip().lower()
    raw_ids = data.get("ids", [])
    if table not in ADMIN_DB_TABLE_CONFIG:
        return jsonify({"status": "error", "message": "Invalid table selected!"}), 400
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"status": "error", "message": "Select at least one record ID to delete!"}), 400

    clean_ids = []
    for val in raw_ids[:500]:
        try:
            clean_ids.append(int(val))
        except Exception:
            continue
    if not clean_ids:
        return jsonify({"status": "error", "message": "No valid numeric IDs provided!"}), 400

    init_db()
    try:
        placeholders = ", ".join("?" for _ in clean_ids)
        with db_session() as conn:
            cur = conn.execute(f"DELETE FROM {table} WHERE id IN ({placeholders})", clean_ids)
            deleted = cur.rowcount
            if table != "sync_logs":
                log_sync_event(
                    conn,
                    "admin_delete_records",
                    f"Super Admin deleted {deleted} record(s) from {table}",
                    details={"table": table, "ids": clean_ids[:50], "deleted_count": deleted},
                )
        return jsonify({
            "status": "success",
            "deleted_count": deleted,
            "message": f"Deleted {deleted} record(s) from '{table}' safely!",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/admin/db/cleanup_batch", methods=["POST"])
def admin_db_cleanup_batch():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp

    data = request.get_json() or {}
    table = str(data.get("table", "")).strip().lower()
    source_val = str(data.get("source", "")).strip()
    uploaded_date = str(data.get("uploaded_date", "")).strip()
    min_id_raw = data.get("min_id", "")

    if table not in ADMIN_DB_TABLE_CONFIG:
        return jsonify({"status": "error", "message": "Invalid table selected!"}), 400

    cfg = ADMIN_DB_TABLE_CONFIG[table]
    where_parts = []
    params = []

    if source_val:
        if not cfg["source_col"]:
            return jsonify({"status": "error", "message": f"Table '{table}' does not have a source column!"}), 400
        where_parts.append(f"TRIM(COALESCE({cfg['source_col']}, '')) = ?")
        params.append(source_val)

    if uploaded_date:
        where_parts.append(f"SUBSTR(COALESCE({cfg['date_col']}, ''), 1, 10) = ?")
        params.append(uploaded_date[:10])

    if str(min_id_raw).strip():
        try:
            where_parts.append("id >= ?")
            params.append(int(min_id_raw))
        except Exception:
            return jsonify({"status": "error", "message": "Invalid Min ID!"}), 400

    if not where_parts:
        return jsonify({
            "status": "error",
            "message": "Provide at least Source or Upload Date (or Min ID) for safe batch cleanup!",
        }), 400

    init_db()
    where_sql = " AND ".join(where_parts)
    try:
        with db_session() as conn:
            cur = conn.execute(f"DELETE FROM {table} WHERE {where_sql}", params)
            deleted = cur.rowcount
            log_sync_event(
                conn,
                "admin_batch_cleanup",
                f"Super Admin batch cleanup deleted {deleted} row(s) from {table}",
                details={"table": table, "source": source_val, "uploaded_date": uploaded_date, "deleted_count": deleted},
            )
        return jsonify({
            "status": "success",
            "deleted_count": deleted,
            "message": f"Batch cleanup removed {deleted} record(s) from '{table}'!",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==========================================
# SUPER ADMIN UPLOAD HISTORY & FILE-WISE ROLLBACK
# ==========================================

@master_bp.route("/api/admin/upload_history", methods=["GET"])
def admin_upload_history():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp

    init_db()
    try:
        with db_session() as conn:
            batches = conn.execute(
                "SELECT * FROM upload_batches ORDER BY id DESC LIMIT 100"
            ).fetchall()
            out = []
            for b in batches:
                d = dict(b)
                tbl = "customers" if d["batch_type"] == "followup" else "service_vehicles"
                cnt_row = conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM {tbl} WHERE upload_batch_id = ?",
                    (d["id"],),
                ).fetchone()
                d["live_rows_count"] = int(cnt_row["cnt"]) if cnt_row else 0
                out.append(d)
        return jsonify({"status": "success", "batches": out})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/admin/upload_rollback", methods=["POST"])
def admin_upload_rollback():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp

    data = request.get_json() or {}
    batch_id = data.get("batch_id")
    rolled_by = str(data.get("actor_name") or "Super Admin").strip()
    if not batch_id:
        return jsonify({"status": "error", "message": "batch_id is required!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as conn:
            batch = conn.execute("SELECT * FROM upload_batches WHERE id = ?", (batch_id,)).fetchone()
            if not batch:
                return jsonify({"status": "error", "message": "Upload batch not found!"}), 404

            b_type = batch["batch_type"]
            tbl = "customers" if b_type == "followup" else "service_vehicles"
            if tbl == "customers":
                conn.execute(
                    "DELETE FROM pickup_drop WHERE customer_id IN (SELECT id FROM customers WHERE upload_batch_id = ?)",
                    (batch_id,),
                )
            cur = conn.execute(f"DELETE FROM {tbl} WHERE upload_batch_id = ?", (batch_id,))
            deleted = cur.rowcount

            conn.execute(
                """
                UPDATE upload_batches
                SET status = 'rolled_back', rolled_back_at = ?, rolled_back_by = ?
                WHERE id = ?
                """,
                (now_str, rolled_by, batch_id),
            )
            log_sync_event(
                conn,
                action_type="upload_rollback",
                summary=f"Super Admin rolled back file '{batch['filename']}' ({b_type}): removed {deleted} rows",
                details={"batch_id": batch_id, "filename": batch["filename"], "batch_type": b_type, "deleted_count": deleted},
            )
        return jsonify({
            "status": "success",
            "deleted_count": deleted,
            "message": f"Rolled back '{batch['filename']}' cleanly! Removed {deleted} record(s) from {tbl}.",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==========================================
# PORTAL ERROR REPORT (TEXT + AUDIO -> WHATSAPP SUPER ADMIN) & CLEANUP
# ==========================================

from paths import media_dir  # noqa: E402

ERROR_AUDIO_DIR = media_dir("error_audio")


@master_bp.route("/api/error_report/submit", methods=["POST"])
def submit_error_report():
    init_db()
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    _json_body = request.get_json(silent=True) or {}
    reporter_name = str(request.form.get("reporter_name") or _json_body.get("reporter_name") or "").strip()
    reporter_role = str(request.form.get("reporter_role") or _json_body.get("reporter_role") or "").strip()
    page_context = str(request.form.get("page_context") or _json_body.get("page_context") or "").strip()
    description = str(request.form.get("description") or _json_body.get("description") or "").strip()

    audio_file = request.files.get("audio")
    audio_rel_path = ""
    if audio_file and audio_file.filename:
        os.makedirs(ERROR_AUDIO_DIR, exist_ok=True)
        orig = secure_filename(audio_file.filename)
        ext = os.path.splitext(orig)[1].lower() or ".webm"
        if ext not in {".webm", ".ogg", ".mp3", ".wav", ".m4a", ".mp4"}:
            ext = ".webm"
        safe_who = re.sub(r"[^a-zA-Z0-9_-]", "_", (reporter_name or reporter_role or "user").lower())[:24]
        fname = f"err_{safe_who}_{now_dt.strftime('%Y%m%d_%H%M%S_%f')}{ext}"
        fpath = os.path.join(ERROR_AUDIO_DIR, fname)
        audio_file.save(fpath)
        audio_rel_path = f"/static/error_audio/{fname}"

    if not description and not audio_rel_path:
        return jsonify({"status": "error", "message": "Enter error details or record a voice note!"}), 400

    try:
        with db_session() as conn:
            cur = conn.execute(
                """
                INSERT INTO error_reports (reporter_name, reporter_role, page_context, description, audio_path, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'Open', ?)
                """,
                (reporter_name or "User", reporter_role or "user", page_context or "Portal", description, audio_rel_path, now_str),
            )
            rep_id = cur.lastrowid

            sa_row = conn.execute("SELECT personal_mobile FROM super_admin ORDER BY id ASC LIMIT 1").fetchone()
            sa_mob = (str(sa_row["personal_mobile"] or "").strip() if sa_row else "") or SUPER_ADMIN_WHATSAPP

        base_url = request.host_url.rstrip("/")
        audio_full_url = f"{base_url}{audio_rel_path}" if audio_rel_path else ""
        wa_lines = [
            f"🐞 PORTAL ERROR REPORT #{rep_id}",
            f"• Reported By: {reporter_name or 'User'} ({reporter_role or '-'})",
            f"• Screen: {page_context or 'Portal'}",
            f"• Details: {description or '(Voice Note Attached)'}",
        ]
        if audio_full_url:
            wa_lines.append(f"• 🎙️ Audio Note Link: {audio_full_url}")
        wa_lines.append(f"• Time: {now_str}")
        wa_url = f"https://wa.me/91{re.sub(r'\\D+', '', sa_mob)[-10:]}?text={quote(chr(10).join(wa_lines))}"

        return jsonify({
            "status": "success",
            "report_id": rep_id,
            "audio_url": audio_rel_path,
            "whatsapp_number": sa_mob,
            "whatsapp_url": wa_url,
            "message": f"Error Report #{rep_id} saved! Opening WhatsApp to Super Admin ({sa_mob}).",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/error_report/list", methods=["GET"])
def list_error_reports():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp

    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM error_reports ORDER BY id DESC LIMIT 100").fetchall()
            data = [dict(r) for r in rows]
        return jsonify({"status": "success", "reports": data})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/error_report/delete", methods=["POST"])
def delete_error_reports():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp

    data = request.get_json() or {}
    rep_id = data.get("id")
    clear_all = bool(data.get("clear_all", False))

    init_db()
    deleted_audio = 0
    try:
        with db_session() as conn:
            if clear_all:
                rows = conn.execute("SELECT audio_path FROM error_reports").fetchall()
                conn.execute("DELETE FROM error_reports")
                deleted_cnt = len(rows)
            elif rep_id:
                rows = conn.execute("SELECT audio_path FROM error_reports WHERE id = ?", (rep_id,)).fetchall()
                cur = conn.execute("DELETE FROM error_reports WHERE id = ?", (rep_id,))
                deleted_cnt = cur.rowcount
            else:
                return jsonify({"status": "error", "message": "Provide id or clear_all=True!"}), 400

            for r in rows:
                ap = str(r["audio_path"] or "").strip()
                if ap.startswith("/static/error_audio/"):
                    fpath = os.path.join(ERROR_AUDIO_DIR, os.path.basename(ap))
                    if os.path.exists(fpath):
                        try:
                            os.remove(fpath)
                            deleted_audio += 1
                        except Exception:
                            pass

        return jsonify({
            "status": "success",
            "deleted_count": deleted_cnt,
            "deleted_audio_files": deleted_audio,
            "message": f"Cleared {deleted_cnt} error report(s) and {deleted_audio} audio file(s)!",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# ==========================================
# BULK FILE ERASE, ROLE ACCESS MATRIX, DYNAMIC SUPER ADMIN & BRANCH HISTORY
# ==========================================

@master_bp.route("/api/admin/upload_bulk_rollback", methods=["POST"])
def admin_upload_bulk_rollback():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp

    data = request.get_json() or {}
    batch_ids = [int(x) for x in (data.get("batch_ids") or []) if str(x).strip().isdigit()]
    rolled_by = str(data.get("actor_name") or "Super Admin").strip()
    if not batch_ids:
        return jsonify({"status": "error", "message": "Select at least one uploaded file/batch!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total_deleted = 0
    rolled_files = []
    try:
        with db_session() as conn:
            for bid in batch_ids:
                batch = conn.execute("SELECT * FROM upload_batches WHERE id = ?", (bid,)).fetchone()
                if not batch:
                    continue
                b_type = str(batch["batch_type"] or "").lower()
                if b_type == "followup":
                    conn.execute(
                        "DELETE FROM pickup_drop WHERE customer_id IN (SELECT id FROM customers WHERE upload_batch_id = ?)",
                        (bid,),
                    )
                    cur = conn.execute("DELETE FROM customers WHERE upload_batch_id = ?", (bid,))
                    total_deleted += cur.rowcount
                elif b_type in {"s702", "psf"}:
                    cur = conn.execute("DELETE FROM psf_cards WHERE source = 'S702' AND created_at >= ?", (batch["uploaded_at"],))
                    total_deleted += cur.rowcount
                else:
                    cur = conn.execute("DELETE FROM service_vehicles WHERE upload_batch_id = ?", (bid,))
                    total_deleted += cur.rowcount
                conn.execute(
                    "UPDATE upload_batches SET status = 'rolled_back', rolled_back_at = ?, rolled_back_by = ? WHERE id = ?",
                    (now_str, rolled_by, bid),
                )
                rolled_files.append(str(batch["filename"] or f"Batch#{bid}"))
            log_sync_event(
                conn,
                action_type="upload_bulk_rollback",
                summary=f"Bulk erased {len(rolled_files)} batch(es), removed {total_deleted} row(s)",
                details={"batch_ids": batch_ids, "files": rolled_files, "deleted_count": total_deleted},
            )
        return jsonify({
            "status": "success",
            "deleted_count": total_deleted,
            "files_count": len(rolled_files),
            "message": f"Bulk Erase complete: removed {total_deleted} record(s) across {len(rolled_files)} file(s).",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/admin/role_matrix", methods=["GET", "POST"])
def api_admin_role_matrix():
    init_db()
    if request.method == "GET":
        try:
            with db_session() as conn:
                matrix = get_role_permissions_matrix(conn)
            return jsonify({
                "status": "success",
                "matrix": matrix,
                "defaults": DEFAULT_ROLE_PERMISSIONS_MATRIX,
            })
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500

    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp

    data = request.get_json() or {}
    role_name = str(data.get("role_name") or "").strip().lower()
    perms = data.get("permissions") or {}
    matrix_bulk = data.get("matrix")
    try:
        with db_session() as conn:
            if isinstance(matrix_bulk, dict):
                for rn, pmap in matrix_bulk.items():
                    if str(rn).strip().lower() in DEFAULT_ROLE_PERMISSIONS_MATRIX and isinstance(pmap, dict):
                        save_role_permissions_matrix(rn, pmap, conn=conn)
            elif role_name:
                save_role_permissions_matrix(role_name, perms, conn=conn)
            else:
                return jsonify({"status": "error", "message": "Provide role_name+permissions or matrix!"}), 400
            updated = get_role_permissions_matrix(conn)
        return jsonify({"status": "success", "matrix": updated, "message": "Role Access Matrix saved!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/super_admin/list", methods=["GET"])
def list_super_admins():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    init_db()
    try:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM super_admin ORDER BY id ASC").fetchall()
            out = [
                {
                    "id": r["id"],
                    "name": str(r["name"] or ""),
                    "login_id": str(r["login_id"] or ""),
                    "password": "",
                    "official_mobile": str(r["official_mobile"] or r["personal_mobile"] or ""),
                    "personal_mobile": str(r["personal_mobile"] or ""),
                    "category": str(r["category"] or "Owner"),
                    "is_owner": is_owner_row(r),
                    "updated_at": str(r["updated_at"] or ""),
                }
                for r in rows
            ]
        return jsonify({"status": "success", "data": out})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/super_admin/create", methods=["POST"])
def create_super_admin():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    data = request.get_json() or {}
    name = str(data.get("name") or "").strip()
    login_id = str(data.get("login_id") or "").strip()
    password = hash_password(str(data.get("password") or "").strip())
    official_mobile = str(data.get("official_mobile") or data.get("mobile") or "").strip()
    category = str(data.get("category") or "Owner").strip()
    if not name or not login_id:
        return jsonify({"status": "error", "message": "Name, Login ID, and Password are required!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as conn:
            dup = conn.execute(
                "SELECT * FROM super_admin WHERE LOWER(TRIM(login_id)) = ? LIMIT 1",
                (login_id.lower(),),
            ).fetchone()
            if dup:
                denied = _owner_edit_denied(conn, dup)
                if denied:
                    return denied
                conn.execute(
                    """
                    UPDATE super_admin
                    SET name = ?, password = COALESCE(NULLIF(?, ''), password), official_mobile = ?, category = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (name, password, official_mobile, category, now_str, dup["id"]),
                )
                msg = f"Super Admin '{name}' updated!"
            else:
                if not password:
                    return jsonify({"status": "error", "message": "Password is required for a new account!"}), 400
                conn.execute(
                    """
                    INSERT INTO super_admin (name, login_id, password, official_mobile, category, permissions_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, '["all"]', ?)
                    """,
                    (name, login_id, password, official_mobile, category, now_str),
                )
                msg = f"Super Admin '{name}' created!"
        return jsonify({"status": "success", "message": msg})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/super_admin/delete", methods=["POST"])
def delete_super_admin():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    data = request.get_json() or {}
    sa_id = data.get("id")
    if not sa_id:
        return jsonify({"status": "error", "message": "id is required!"}), 400
    init_db()
    try:
        with db_session() as conn:
            cnt = conn.execute("SELECT COUNT(*) AS cnt FROM super_admin").fetchone()["cnt"]
            if cnt <= 1:
                return jsonify({"status": "error", "message": "Cannot delete the last remaining Super Admin!"}), 400
            denied = _owner_delete_denied(conn.execute("SELECT * FROM super_admin WHERE id = ?", (sa_id,)).fetchone())
            if denied:
                return denied
            conn.execute("DELETE FROM super_admin WHERE id = ?", (sa_id,))
        return jsonify({"status": "success", "message": "Super Admin removed!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/staff_branch_history/get", methods=["GET"])
def get_staff_branch_history():
    from db import is_yamaha_dealer
    init_db()
    staff_role = str(request.args.get("staff_role") or "").strip().lower()
    staff_name = str(request.args.get("staff_name") or "").strip()
    try:
        with db_session() as conn:
            sql = "SELECT * FROM staff_branch_history WHERE 1=1"
            params = []
            if staff_role:
                sql += " AND LOWER(TRIM(staff_role)) = ?"
                params.append(staff_role)
            else:
                sql += " AND LOWER(TRIM(COALESCE(staff_role, ''))) != 'service_bay'"
            if staff_name:
                sql += " AND LOWER(TRIM(staff_name)) = ?"
                params.append(staff_name.lower())
            sql += " ORDER BY effective_from DESC, id DESC"
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        return jsonify({"status": "success", "data": rows, "is_yamaha": is_yamaha_dealer()})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/staff_branch_history/save", methods=["POST"])
def save_staff_branch_history():
    data = request.get_json() or {}
    rec_id = data.get("id")
    staff_role = str(data.get("staff_role") or "advisor").strip().lower()
    staff_name = str(data.get("staff_name") or "").strip()
    branch = normalize_branch_label(data.get("branch") or "")
    effective_from = str(data.get("effective_from") or "").strip()
    effective_to = str(data.get("effective_to") or "").strip()
    notes = str(data.get("notes") or "").strip()

    if not staff_name or not branch or not effective_from:
        return jsonify({"status": "error", "message": "Staff Name, Branch, and Effective From date are required!"}), 400

    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_session() as conn:
            if rec_id:
                conn.execute(
                    """
                    UPDATE staff_branch_history
                    SET staff_role = ?, staff_name = ?, branch = ?, effective_from = ?, effective_to = ?, notes = ?
                    WHERE id = ?
                    """,
                    (staff_role, staff_name, branch, effective_from, effective_to, notes, rec_id),
                )
                msg = f"Updated branch assignment for {staff_name}."
            else:
                conn.execute(
                    """
                    INSERT INTO staff_branch_history (staff_role, staff_name, branch, effective_from, effective_to, notes, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (staff_role, staff_name, branch, effective_from, effective_to, notes, now_str),
                )
                msg = f"Saved branch assignment: {staff_name} -> {branch} (from {effective_from})."
            if staff_role == "service_bay":
                from db import reapply_yamaha_bay_branch_rules
                reapp = reapply_yamaha_bay_branch_rules(conn)
                if reapp.get("sv_updated"):
                    msg += f" Updated {reapp['sv_updated']} existing service record(s)."
            else:
                reapp = reapply_branch_tenure_for_staff(conn, staff_role, staff_name)
                if reapp.get("sv_updated") or reapp.get("cust_updated"):
                    msg += f" Synced {reapp['sv_updated']} service record(s) & {reapp['cust_updated']} active follow-up(s)."
        return jsonify({"status": "success", "message": msg})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/staff_branch_history/delete", methods=["POST"])
def delete_staff_branch_history():
    data = request.get_json() or {}
    rec_id = data.get("id")
    if not rec_id:
        return jsonify({"status": "error", "message": "id is required!"}), 400
    init_db()
    try:
        with db_session() as conn:
            row = conn.execute("SELECT staff_role FROM staff_branch_history WHERE id = ?", (rec_id,)).fetchone()
            conn.execute("DELETE FROM staff_branch_history WHERE id = ?", (rec_id,))
            if row and str(row["staff_role"] or "").strip().lower() == "service_bay":
                from db import reapply_yamaha_bay_branch_rules
                reapply_yamaha_bay_branch_rules(conn)
        return jsonify({"status": "success", "message": "Branch history entry deleted!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/admin/upload_audit_summary", methods=["GET"])
def admin_upload_audit_summary():
    """Super Admin Today Upload Status & DB Counts Audit."""
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    target_date = str(request.args.get("date") or datetime.now().strftime("%Y-%m-%d")).strip()
    init_db()
    try:
        with db_session() as conn:
            today_batches = conn.execute(
                "SELECT * FROM upload_batches WHERE SUBSTR(uploaded_at, 1, 10) = ? AND status = 'active' ORDER BY id DESC",
                (target_date,),
            ).fetchall()
            files_today = [dict(b) for b in today_batches]
            dup_skipped_today = sum(int(b["skipped_dup"] or 0) + int(b["blocked_skipped"] or 0) for b in today_batches)
            added_today = sum(int(b["added_count"] or 0) for b in today_batches)
            excluded_today = sum(int(b["excluded_count"] or 0) for b in today_batches)

            s604_cnt = conn.execute("SELECT COUNT(*) AS c FROM service_vehicles WHERE COALESCE(has_s604, 0) = 1 OR sheet_type = 'S604'").fetchone()["c"]
            s605_cnt = conn.execute("SELECT COUNT(*) AS c FROM service_vehicles WHERE COALESCE(has_s605, 0) = 1 OR sheet_type = 'S605'").fetchone()["c"]
            psf_cutoff = get_psf_cutoff_date(conn=conn)
            s702_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM psf_cards WHERE COALESCE(NULLIF(TRIM(psf_date), ''), TRIM(jc_date), '') >= ?",
                (psf_cutoff,),
            ).fetchone()["c"]
            cust_cnt = conn.execute("SELECT COUNT(*) AS c FROM customers").fetchone()["c"]
            total_sv = conn.execute("SELECT COUNT(*) AS c FROM service_vehicles").fetchone()["c"]

        return jsonify({
            "status": "success",
            "date": target_date,
            "files_today_count": len(files_today),
            "files_today": files_today,
            "added_today": added_today,
            "dup_skipped_today": dup_skipped_today,
            "excluded_today": excluded_today,
            "db_counts": {
                "s604": s604_cnt,
                "s605": s605_cnt,
                "s702_psf_cards": s702_cnt,
                "service_vehicles_total": total_sv,
                "customers_total": cust_cnt,
            },
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/admin/held_without_followup_audit", methods=["GET"])
def api_held_without_followup_audit():
    """Analyze all 'Service Done Without Follow-up' rows and explain why any overdue vehicle is still held."""
    from db import (
        CLOSED_OR_DONE_STATUS_TOKENS,
        clean_vehicle_id,
        get_active_dealer_code,
        is_blocked_customer_dict,
        normalize_date_iso,
        parse_date_obj,
    )
    from service_schedule import get_model_schedule
    init_db()
    try:
        today = datetime.now().date()
        with db_session() as conn:
            cust_rows = conn.execute(
                """
                SELECT id, reg_no, frame_no, customer_name, model, sale_date,
                       actual_service_date, last_service_date, service_due_date,
                       current_status, blacklist_status, dropped_reason, contacted_status
                FROM customers
                ORDER BY id DESC
                """
            ).fetchall()

            open_keys = set()
            blocked_keys = set()
            sd_no_fu_rows = []
            for r in cust_rows:
                rk = clean_vehicle_id(r["reg_no"]).lower()
                fk = clean_vehicle_id(r["frame_no"]).lower()
                keys = [k for k in (rk, fk) if k]
                st_low = str(r["current_status"] or "").strip().lower()
                if is_blocked_customer_dict({
                    "current_status": r["current_status"],
                    "blacklist_status": r["blacklist_status"],
                    "dropped_reason": r["dropped_reason"],
                    "contacted_status": r["contacted_status"],
                }):
                    blocked_keys.update(keys)
                    continue
                if not any(tok in st_low for tok in CLOSED_OR_DONE_STATUS_TOKENS):
                    open_keys.update(keys)
                if "without follow-up" in st_low or "without followup" in st_low:
                    sd_no_fu_rows.append(dict(r))

            sv_latest = {}
            for sv in conn.execute(
                "SELECT reg_no, frame_no, job_card_date, service_type, is_pdi, jc_status FROM service_vehicles WHERE COALESCE(is_pdi, 0) = 0"
            ).fetchall():
                if "cancel" in str(sv["jc_status"] or "").lower():
                    continue
                jd = parse_date_obj(sv["job_card_date"])
                if not jd:
                    continue
                for k in (clean_vehicle_id(sv["reg_no"]).lower(), clean_vehicle_id(sv["frame_no"]).lower()):
                    if k and (k not in sv_latest or jd > sv_latest[k]):
                        sv_latest[k] = jd

        seen_veh = set()
        counts = {
            "total_rows": len(sd_no_fu_rows),
            "already_in_open_followup": 0,
            "blocked": 0,
            "eligible_now_90d_120d": 0,
            "within_90d_120d_window": 0,
            "no_service_date": 0,
        }
        eligible_samples = []
        for r in sd_no_fu_rows:
            rk = clean_vehicle_id(r["reg_no"]).lower()
            fk = clean_vehicle_id(r["frame_no"]).lower()
            vk = rk or fk
            if not vk or vk in seen_veh:
                continue
            seen_veh.add(vk)
            keys = [k for k in (rk, fk) if k]
            if any(k in open_keys for k in keys):
                counts["already_in_open_followup"] += 1
                continue
            if any(k in blocked_keys for k in keys):
                counts["blocked"] += 1
                continue
            _, sched = get_model_schedule(r.get("model") or "")
            thresh = int(sched.get("paid_days") or 120)
            ref_d = (
                max((sv_latest[k] for k in keys if k in sv_latest), default=None)
                or parse_date_obj(r.get("actual_service_date"))
                or parse_date_obj(r.get("last_service_date"))
            )
            if not ref_d:
                counts["no_service_date"] += 1
                continue
            age = (today - ref_d).days
            if age >= thresh:
                counts["eligible_now_90d_120d"] += 1
                if len(eligible_samples) < 30:
                    eligible_samples.append({
                        "reg_no": r.get("reg_no") or r.get("frame_no") or "-",
                        "customer": r.get("customer_name") or "-",
                        "model": r.get("model") or "-",
                        "last_service": ref_d.isoformat(),
                        "days_ago": age,
                        "threshold": thresh,
                    })
            else:
                counts["within_90d_120d_window"] += 1

        return jsonify({
            "status": "success",
            "dealer_code": get_active_dealer_code(),
            "unique_vehicles": len(seen_veh),
            "counts": counts,
            "eligible_samples": eligible_samples,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@master_bp.route("/api/admin/upload_date_coverage", methods=["GET"])
def api_upload_date_coverage():
    """Analyze uploaded S604/S605 dates in service_vehicles and report missing months & missing working days."""
    import calendar
    from db import get_active_dealer_code, normalize_date_iso
    init_db()
    try:
        today_dt = datetime.now().date()
        today_iso = today_dt.strftime("%Y-%m-%d")
        with db_session() as conn:
            rows = conn.execute(
                """
                SELECT job_card_date, delivery_date, sheet_type,
                       COALESCE(has_s604, 0) AS has_s604,
                       COALESCE(has_s605, 0) AS has_s605
                FROM service_vehicles
                WHERE LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
                  AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
                """
            ).fetchall()

        s604_dates = {}
        s605_dates = {}
        all_valid_dates = []
        for r in rows:
            jc_d = normalize_date_iso(r["job_card_date"])
            del_d = normalize_date_iso(r["delivery_date"]) or jc_d
            st = str(r["sheet_type"] or "").strip().upper()
            is_604 = int(r["has_s604"] or 0) == 1 or st == "S604"
            is_605 = int(r["has_s605"] or 0) == 1 or st == "S605"
            if is_604 and jc_d and "1970" not in jc_d and jc_d <= today_iso:
                s604_dates[jc_d] = s604_dates.get(jc_d, 0) + 1
                all_valid_dates.append(jc_d)
            if is_605 and del_d and "1970" not in del_d and del_d <= today_iso:
                s605_dates[del_d] = s605_dates.get(del_d, 0) + 1
                all_valid_dates.append(del_d)

        if not all_valid_dates:
            return jsonify({
                "status": "success",
                "dealer_code": get_active_dealer_code(),
                "has_data": False,
                "message": "No S604 / S605 records found yet for this location.",
                "months": [],
                "missing_s604_months": [],
                "missing_s605_months": [],
            })

        min_iso = min(all_valid_dates)
        start_y, start_m = int(min_iso[:4]), int(min_iso[5:7])
        end_y, end_m = today_dt.year, today_dt.month

        months_out = []
        missing_604_months = []
        missing_605_months = []
        y, m = start_y, start_m
        while (y, m) <= (end_y, end_m):
            ym = f"{y:04d}-{m:02d}"
            last_day = calendar.monthrange(y, m)[1]
            if (y, m) == (end_y, end_m):
                last_day = min(last_day, today_dt.day)

            m_604_cnt = 0
            m_605_cnt = 0
            miss_604_days = []
            miss_605_days = []
            for d_num in range(1, last_day + 1):
                dt_obj = datetime(y, m, d_num).date()
                d_iso = dt_obj.strftime("%Y-%m-%d")
                c4 = s604_dates.get(d_iso, 0)
                c5 = s605_dates.get(d_iso, 0)
                m_604_cnt += c4
                m_605_cnt += c5
                # Skip Sundays (weekday() == 6) when flagging missing working dates
                if dt_obj.weekday() != 6:
                    if c4 == 0:
                        miss_604_days.append(f"{d_num:02d}")
                    if c5 == 0:
                        miss_605_days.append(f"{d_num:02d}")

            if m_604_cnt == 0:
                missing_604_months.append(ym)
            if m_605_cnt == 0:
                missing_605_months.append(ym)

            months_out.append({
                "month": ym,
                "s604_count": m_604_cnt,
                "s605_count": m_605_cnt,
                "missing_s604_days": miss_604_days,
                "missing_s605_days": miss_605_days,
            })
            m += 1
            if m > 12:
                m = 1
                y += 1

        months_out.reverse()
        return jsonify({
            "status": "success",
            "dealer_code": get_active_dealer_code(),
            "has_data": True,
            "min_date": min_iso,
            "max_date": max(all_valid_dates),
            "total_s604": sum(s604_dates.values()),
            "total_s605": sum(s605_dates.values()),
            "missing_s604_months": missing_604_months,
            "missing_s605_months": missing_605_months,
            "months": months_out,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@master_bp.route("/api/admin/unmapped_dms_names", methods=["GET"])
def api_unmapped_dms_names():
    """Return Advisor & Technician names from S604/S605/S702 that don't match Master or dms_aliases."""
    init_db()
    try:
        with db_session() as conn:
            def _known_norms(table):
                norms = set()
                for row in conn.execute(f"SELECT name, COALESCE(dms_aliases, '') AS dms_aliases FROM {table}").fetchall():
                    for tok in [row["name"]] + str(row["dms_aliases"] or "").split(","):
                        n = re.sub(r"[^a-z0-9]+", "", str(tok or "").strip().lower())
                        if n:
                            norms.add(n)
                return norms

            adv_known = _known_norms("advisors")
            tech_known = _known_norms("technicians")

            unmapped_adv = {}
            for r in conn.execute(
                "SELECT advisor_name AS nm, COUNT(*) AS cnt FROM service_vehicles WHERE TRIM(COALESCE(advisor_name, '')) != '' GROUP BY advisor_name"
            ).fetchall():
                nm = str(r["nm"] or "").strip()
                if re.sub(r"[^a-z0-9]+", "", nm.lower()) not in adv_known:
                    unmapped_adv[nm] = unmapped_adv.get(nm, 0) + int(r["cnt"] or 0)
            psf_cutoff = get_psf_cutoff_date(conn=conn)
            for r in conn.execute(
                "SELECT advisor_name AS nm, COUNT(*) AS cnt FROM psf_cards WHERE TRIM(COALESCE(advisor_name, '')) != '' AND COALESCE(NULLIF(TRIM(psf_date), ''), TRIM(jc_date), '') >= ? GROUP BY advisor_name",
                (psf_cutoff,),
            ).fetchall():
                nm = str(r["nm"] or "").strip()
                if re.sub(r"[^a-z0-9]+", "", nm.lower()) not in adv_known:
                    unmapped_adv[nm] = unmapped_adv.get(nm, 0) + int(r["cnt"] or 0)

            unmapped_tech = {}
            for r in conn.execute(
                "SELECT technician_name AS nm, COUNT(*) AS cnt FROM service_vehicles WHERE TRIM(COALESCE(technician_name, '')) != '' GROUP BY technician_name"
            ).fetchall():
                nm = str(r["nm"] or "").strip()
                if re.sub(r"[^a-z0-9]+", "", nm.lower()) not in tech_known:
                    unmapped_tech[nm] = unmapped_tech.get(nm, 0) + int(r["cnt"] or 0)

            return jsonify({
                "status": "success",
                "unmapped_advisors": [{"name": k, "count": v} for k, v in sorted(unmapped_adv.items(), key=lambda x: -x[1])],
                "unmapped_technicians": [{"name": k, "count": v} for k, v in sorted(unmapped_tech.items(), key=lambda x: -x[1])],
            })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@master_bp.route("/api/admin/add_unmapped_dms_staff", methods=["POST"])
def api_add_unmapped_dms_staff():
    """Create new Advisor or Technician Master entries directly from Unmapped DMS names."""
    from db import get_dealer_branding
    from security import hash_password

    data = request.get_json(silent=True) or {}
    staff_role = str(data.get("staff_role") or "").strip().lower()
    raw_names = data.get("names")
    if isinstance(raw_names, str):
        names_list = [raw_names]
    elif isinstance(raw_names, list):
        names_list = [str(x or "").strip() for x in raw_names]
    else:
        single = str(data.get("name") or "").strip()
        names_list = [single] if single else []

    names_list = [ " ".join(n.split()) for n in names_list if n and n.lower() not in ("nan", "n/a", "none") ]
    if staff_role not in ("advisor", "technician") or not names_list:
        return jsonify({"status": "error", "message": "staff_role and at least one name are required."}), 400

    init_db()
    tbl = "advisors" if staff_role == "advisor" else "technicians"
    added_names = []
    skipped_names = []
    try:
        with db_session() as conn:
            brand = get_dealer_branding(conn)
            eff_brs = [str(b.get("name") or "").strip() for b in (brand.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
            def_branch = eff_brs[0] if eff_brs else "Main Showroom"
            existing_norms = set()
            for r in conn.execute(f"SELECT name FROM {tbl}").fetchall():
                nm = str(r["name"] or "").strip()
                if nm:
                    existing_norms.add(nm.lower())
                    existing_norms.add(re.sub(r"[^a-z0-9]+", "", nm.lower()))

            for nm in names_list:
                nm_norm = re.sub(r"[^a-z0-9]+", "", nm.lower())
                if nm.lower() in existing_norms or (nm_norm and nm_norm in existing_norms):
                    skipped_names.append(nm)
                    continue
                pw_plain = re.sub(r"[^a-z0-9]", "", nm.lower())[:3] or "123"
                pw_hash = hash_password(pw_plain)
                if tbl == "advisors":
                    conn.execute(
                        "INSERT INTO advisors (name, branch, mobile, official_mobile, login_id, password, status, pd_category) VALUES (?, ?, '', '', ?, ?, 'Active', 'Both')",
                        (nm, def_branch, nm, pw_hash),
                    )
                else:
                    conn.execute(
                        "INSERT INTO technicians (name, branch, designation, mobile, login_id, password, status) VALUES (?, ?, 'Technician', '', ?, ?, 'Active')",
                        (nm, def_branch, nm, pw_hash),
                    )
                existing_norms.add(nm.lower())
                if nm_norm:
                    existing_norms.add(nm_norm)
                added_names.append(nm)

        return jsonify({
            "status": "success",
            "added_count": len(added_names),
            "skipped_count": len(skipped_names),
            "added_names": added_names,
            "message": f"Added {len(added_names)} {staff_role}(s) to Master ({len(skipped_names)} already existed).",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/admin/map_dms_alias", methods=["POST"])
def api_map_dms_alias():
    """Add a DMS alias to an Advisor or Technician and auto re-map all existing records."""
    data = request.get_json() or {}
    staff_role = str(data.get("staff_role", "")).strip().lower()
    canonical_name = str(data.get("canonical_name", "")).strip()
    dms_alias = str(data.get("dms_alias", "")).strip()
    if staff_role not in ("advisor", "technician") or not canonical_name or not dms_alias:
        return jsonify({"status": "error", "message": "staff_role, canonical_name and dms_alias are required!"}), 400
    tbl = "advisors" if staff_role == "advisor" else "technicians"
    init_db()
    try:
        with db_session() as conn:
            row = conn.execute(f"SELECT id, name, COALESCE(dms_aliases, '') AS dms_aliases FROM {tbl} WHERE LOWER(TRIM(name)) = ? LIMIT 1", (canonical_name.lower(),)).fetchone()
            if not row:
                return jsonify({"status": "error", "message": f"{staff_role.title()} '{canonical_name}' not found!"}), 404
            existing = [x.strip() for x in str(row["dms_aliases"] or "").split(",") if x.strip()]
            if dms_alias.lower() not in {x.lower() for x in existing}:
                existing.append(dms_alias)
            new_aliases = ", ".join(existing)
            conn.execute(f"UPDATE {tbl} SET dms_aliases = ? WHERE id = ?", (new_aliases, row["id"]))
            relinked = _relink_staff_after_master_save(conn, staff_role, row["name"], dms_aliases=new_aliases)
        return jsonify({"status": "success", "relinked_count": relinked, "message": f"Mapped '{dms_alias}' -> '{row['name']}' ({relinked} records updated)."})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



def _classify_cce_shuffle_stage(cust_row):
    """Classify an open customer row into: Not Started / In-Follow-up / Call Back / Appointment / Closed."""
    cur = str(cust_row["current_status"] or "").strip().lower()
    appt_st = str(cust_row["appointment_status"] or "").strip().lower()
    if any(k in cur for k in ("service done", "dropped", "cancelled", "not interested", "vehicle sold", "permanent", "blacklisted")) or appt_st == "service done":
        return "Closed"
    if str(cust_row["appointment_date"] or "").strip() or "appointment" in cur or "resched" in cur or "re-entry" in cur:
        return "Appointment"
    if "call back" in cur or str(cust_row["cb1_date"] or cust_row["cb2_date"] or cust_row["cb3_date"] or "").strip():
        return "Call Back"
    if has_followup_started(cust_row):
        return "In-Follow-up"
    return "Not Started"


def _row_due_iso_for_shuffle(cust_row):
    """Extract earliest relevant due date ISO for temporary leave range filtering."""
    for col in ("reentry_due_date", "resched_2_date", "resched_1_date", "appointment_date", "cb3_date", "cb2_date", "cb1_date", "f3_due", "f2_due", "service_due_date"):
        val = str(cust_row[col] or "").strip()
        if val:
            iso = normalize_date_iso(val)
            if iso:
                return iso
    return ""


@master_bp.route("/api/cce/reshuffle_sources", methods=["GET"])
def api_cce_reshuffle_sources():
    """Return active CCEs plus any orphan/deleted CCE names & Unassigned present in customers."""
    init_db()
    try:
        with db_session() as conn:
            master_names = [str(r["name"] or "").strip() for r in conn.execute("SELECT name FROM cces ORDER BY id ASC").fetchall() if str(r["name"] or "").strip()]
            seen_low = {n.lower() for n in master_names}
            extras = []
            for r in conn.execute("SELECT DISTINCT TRIM(COALESCE(cce_name, '')) AS cn FROM customers ORDER BY cn ASC").fetchall():
                cn = str(r["cn"] or "").strip()
                if cn and cn.lower() not in seen_low:
                    seen_low.add(cn.lower())
                    extras.append(cn)
        return jsonify({"status": "success", "master_cces": master_names, "orphan_cces": extras})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@master_bp.route("/api/cce/reshuffle", methods=["POST"])
def api_cce_reshuffle():
    """
    Point 7:
    - mode='permanent' (CCE Left): mark CCE as is_left=1, distribute ALL open cards
      equally per-stage across target_cces, overwrite cce_name, set cce_transfer_note='Transfer from <old>'.
    - mode='temporary' (1-day / multi-day / date range leave): filter by selected stages & date range,
      distribute equally per-stage across target_cces via temp_assigned_cce/temp_cce_from/temp_cce_to.
      Auto-reverts when today > temp_cce_to.
    """
    data = request.get_json() or {}
    mode = str(data.get("mode", "temporary")).strip().lower()
    source_cce = str(data.get("source_cce", "")).strip()
    target_cces = [str(x).strip() for x in (data.get("target_cces") or []) if str(x).strip() and str(x).strip().lower() != source_cce.lower()]
    stages = [str(x).strip() for x in (data.get("stages") or []) if str(x).strip()]
    from_date = normalize_date_iso(str(data.get("from_date") or "").strip()) or datetime.now().strftime("%Y-%m-%d")
    to_date = normalize_date_iso(str(data.get("to_date") or "").strip()) or from_date
    reason = str(data.get("reason") or "").strip()
    actor_name = str(data.get("actor_name") or "Admin").strip()

    if not source_cce:
        return jsonify({"status": "error", "message": "Source CCE is required!"}), 400
    if mode not in ("permanent", "temporary"):
        return jsonify({"status": "error", "message": "Invalid shuffle mode!"}), 400

    init_db()
    try:
        with db_session() as conn:
            auto_revert_expired_temp_cce(conn)
            if not target_cces:
                active_rows = conn.execute(
                    "SELECT name FROM cces WHERE COALESCE(is_left, 0) = 0 AND LOWER(TRIM(name)) != ? ORDER BY name",
                    (source_cce.lower(),),
                ).fetchall()
                target_cces = [str(r["name"]).strip() for r in active_rows if str(r["name"]).strip()]
            if not target_cces:
                return jsonify({"status": "error", "message": "No active target CCEs available to receive cards!"}), 400

            if mode == "permanent":
                allowed_stages = {"Not Started", "In-Follow-up", "Call Back", "Appointment"}
                conn.execute("UPDATE cces SET is_left = 1 WHERE LOWER(TRIM(name)) = ?", (source_cce.lower(),))
            else:
                if not stages:
                    return jsonify({"status": "error", "message": "Temporary Shuffle-க்கு குறைந்தது ஒரு Stage-ஐயாவது தேர்ந்தெடுக்கவும்!"}), 400
                allowed_stages = set(stages)
                if to_date < from_date:
                    return jsonify({"status": "error", "message": "To Date must be on or after From Date!"}), 400

            rows = conn.execute(
                "SELECT * FROM customers WHERE LOWER(TRIM(cce_name)) = ? ORDER BY id ASC",
                (source_cce.lower(),),
            ).fetchall()

            stage_buckets = {st: [] for st in ("Not Started", "In-Follow-up", "Call Back", "Appointment", "Closed")}
            for r in rows:
                st = _classify_cce_shuffle_stage(r)
                if st not in allowed_stages or st not in stage_buckets:
                    continue
                if mode == "temporary" and st != "Closed":
                    due_iso = _row_due_iso_for_shuffle(r)
                    if due_iso and due_iso > to_date:
                        continue
                stage_buckets[st].append(r)

            total_moved = 0
            per_target_counts = {t: 0 for t in target_cces}
            stage_summary = {}
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            n_targets = len(target_cces)

            for st, bucket in stage_buckets.items():
                if not bucket:
                    continue
                stage_summary[st] = len(bucket)
                for idx, cust_row in enumerate(bucket):
                    target_cce = target_cces[idx % n_targets]
                    per_target_counts[target_cce] += 1
                    total_moved += 1
                    if mode == "permanent":
                        note = f"Transfer from {source_cce}"
                        upd = {
                            "cce_name": target_cce,
                            "cce_transfer_note": note,
                            "temp_assigned_cce": "",
                            "temp_cce_from": "",
                            "temp_cce_to": "",
                            "temp_leave_reason": "",
                            "updated_at": now_str,
                        }
                        conn.execute(
                            """
                            UPDATE customers
                            SET cce_name = ?, cce_transfer_note = ?, temp_assigned_cce = '', temp_cce_from = '', temp_cce_to = '', temp_leave_reason = '', updated_at = ?
                            WHERE id = ?
                            """,
                            (target_cce, note, now_str, cust_row["id"]),
                        )
                        log_followup_transition(
                            conn,
                            cust_row,
                            action_type="cce_permanent_shuffle",
                            actor_name=actor_name,
                            actor_role="admin",
                            updates_applied=upd,
                            notes=f"Permanent CCE Left Shuffle: {source_cce} -> {target_cce} ({st})",
                        )
                    else:
                        upd = {
                            "temp_assigned_cce": target_cce,
                            "temp_cce_from": from_date,
                            "temp_cce_to": to_date,
                            "temp_leave_reason": reason or f"{source_cce} on leave ({from_date} to {to_date})",
                            "updated_at": now_str,
                        }
                        conn.execute(
                            """
                            UPDATE customers
                            SET temp_assigned_cce = ?, temp_cce_from = ?, temp_cce_to = ?, temp_leave_reason = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (target_cce, from_date, to_date, upd["temp_leave_reason"], now_str, cust_row["id"]),
                        )
                        log_followup_transition(
                            conn,
                            cust_row,
                            action_type="cce_temporary_leave_shuffle",
                            actor_name=actor_name,
                            actor_role="admin",
                            updates_applied=upd,
                            notes=f"Temp Leave Shuffle ({from_date}..{to_date}): {source_cce} -> {target_cce} ({st})",
                        )

        return jsonify({
            "status": "success",
            "mode": mode,
            "source_cce": source_cce,
            "total_moved": total_moved,
            "stage_summary": stage_summary,
            "per_target_counts": per_target_counts,
            "from_date": from_date if mode == "temporary" else "",
            "to_date": to_date if mode == "temporary" else "",
            "message": (
                f"Permanent Shuffle: {total_moved} open card(s) of '{source_cce}' equally distributed across {len(target_cces)} CCE(s)."
                if mode == "permanent"
                else f"Temporary Leave Shuffle ({from_date} to {to_date}): {total_moved} card(s) equally assigned; auto-reverts after {to_date}."
            ),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@master_bp.route("/api/broadcast/send", methods=["POST"])
def api_broadcast_send():
    data = request.get_json() or {}
    role = str(data.get("role") or request.headers.get("X-User-Role") or "").strip().lower()
    if role != "super_admin":
        return jsonify({"status": "error", "message": "Only Super Admin can send portal broadcasts!"}), 403
    msg = str(data.get("message") or "").strip()
    sender_name = str(data.get("sender_name") or "Super Admin").strip() or "Super Admin"
    if not msg:
        return jsonify({"status": "error", "message": "Broadcast message cannot be empty!"}), 400
    init_db()
    with db_session() as conn:
        cur = conn.execute(
            "INSERT INTO portal_broadcasts (message, sender_name, is_active) VALUES (?, ?, 1)",
            (msg, sender_name),
        )
        bid = cur.lastrowid
    return jsonify({"status": "success", "broadcast_id": bid, "message": "Broadcast sent to all logged-in portal users!"})


@master_bp.route("/api/broadcast/pending", methods=["GET"])
def api_broadcast_pending():
    user_key = str(request.args.get("user_key") or "").strip().lower()
    if not user_key:
        return jsonify({"status": "success", "broadcast": None})
    u_role, _, u_ident = user_key.partition(":")
    u_role, u_ident = u_role.strip().lower(), u_ident.strip().lower()
    init_db()
    with db_session() as conn:
        # Announcements sent before a person's first ever login are history, not news: skip them,
        # so a newly created account doesn't have to click through the whole backlog.
        first_login = conn.execute(
            """
            SELECT MIN(login_time) FROM login_sessions
            WHERE LOWER(TRIM(user_role)) = ?
              AND (LOWER(TRIM(login_id)) = ? OR LOWER(TRIM(user_name)) = ?)
            """,
            (u_role, u_ident, u_ident),
        ).fetchone()[0]
        first_login = str(first_login or "").strip()
        rows = conn.execute(
            """
            SELECT b.id, b.message, b.sender_name, b.created_at, COALESCE(NULLIF(TRIM(b.target_roles), ''), 'all') AS target_roles
            FROM portal_broadcasts b
            WHERE b.is_active = 1
              AND (? = '' OR COALESCE(b.created_at, '') >= ?)
              AND NOT EXISTS (
                  SELECT 1 FROM portal_broadcast_acks a
                  WHERE a.broadcast_id = b.id AND a.user_key = ?
              )
            ORDER BY b.id DESC
            LIMIT 10
            """,
            (first_login, first_login, user_key),
        ).fetchall()
    matched = None
    for row in rows:
        tr = str(row["target_roles"] or "all").strip().lower()
        if tr == "all" or u_role in [x.strip() for x in tr.split(",") if x.strip()]:
            matched = dict(row)
            break
    return jsonify({"status": "success", "broadcast": matched})


@master_bp.route("/api/broadcast/ack", methods=["POST"])
def api_broadcast_ack():
    data = request.get_json() or {}
    bid = data.get("broadcast_id")
    user_key = str(data.get("user_key") or "").strip().lower()
    if not bid or not user_key:
        return jsonify({"status": "error", "message": "broadcast_id and user_key are required"}), 400
    init_db()
    with db_session() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO portal_broadcast_acks (broadcast_id, user_key) VALUES (?, ?)",
            (int(bid), user_key),
        )
    return jsonify({"status": "success"})


@master_bp.route("/api/technician/pending_matches", methods=["GET"])
def api_technician_pending_matches():
    init_db()
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT id, incoming_name, candidate_name, similarity, source_file, created_at
            FROM technician_match_queue
            WHERE status = 'pending'
            ORDER BY similarity DESC, id DESC
            """
        ).fetchall()
    return jsonify({"status": "success", "matches": [dict(r) for r in rows]})


@master_bp.route("/api/technician/resolve_match", methods=["POST"])
def api_technician_resolve_match():
    data = request.get_json() or {}
    match_id = data.get("match_id")
    action = str(data.get("action") or "").strip().lower()
    if not match_id or action not in ("merge", "separate"):
        return jsonify({"status": "error", "message": "match_id and action ('merge' or 'separate') required!"}), 400
    init_db()
    with db_session() as conn:
        row = conn.execute("SELECT * FROM technician_match_queue WHERE id = ?", (int(match_id),)).fetchone()
        if not row:
            return jsonify({"status": "error", "message": "Match item not found!"}), 404
        inc_nm = str(row["incoming_name"] or "").strip()
        cand_nm = str(row["candidate_name"] or "").strip()
        if action == "merge":
            trow = conn.execute(
                "SELECT id, dms_aliases FROM technicians WHERE LOWER(TRIM(name)) = LOWER(?) LIMIT 1",
                (cand_nm,),
            ).fetchone()
            if trow:
                aliases = [a.strip() for a in str(trow["dms_aliases"] or "").split(",") if a.strip()]
                if inc_nm.lower() not in [a.lower() for a in aliases]:
                    aliases.append(inc_nm)
                conn.execute("UPDATE technicians SET dms_aliases = ? WHERE id = ?", (", ".join(aliases), trow["id"]))
            conn.execute(
                "UPDATE technicians SET status = 'Inactive' WHERE LOWER(TRIM(name)) = LOWER(?) AND LOWER(TRIM(name)) != LOWER(?)",
                (inc_nm, cand_nm),
            )
        conn.execute(
            "UPDATE technician_match_queue SET status = 'resolved', resolved_action = ? WHERE id = ?",
            (action, int(match_id)),
        )
    return jsonify({
        "status": "success",
        "message": f"Marked '{inc_nm}' as {'Same Person -> ' + cand_nm if action == 'merge' else 'Different Person (Separate)'}.",
    })


# ==========================================
# SERVICE SCHEDULE MASTER (NO-CODE UI)
# ==========================================

@master_bp.route("/api/service_schedule_master/get", methods=["GET"])
def api_get_service_schedule_master():
    from db import is_yamaha_dealer, seed_yamaha_schedules
    init_db()
    if is_yamaha_dealer():
        seed_yamaha_schedules()
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM service_schedule_master ORDER BY is_ev ASC, id ASC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            norm_steps = []
            try:
                raw_steps = json.loads(d.get("free_steps_json") or "[]")
            except Exception:
                raw_steps = []
            for st in raw_steps:
                if isinstance(st, (list, tuple)) and len(st) >= 3:
                    norm_steps.append({"days": int(st[0] or 0), "km": int(st[1] or 0), "service_no": str(st[2] or "")})
                elif isinstance(st, dict):
                    norm_steps.append({
                        "days": int(st.get("days") or 0),
                        "km": int(st.get("km") or 0),
                        "service_no": str(st.get("service_no") or st.get("label") or ""),
                    })
            d["free_steps"] = [] if d.get("is_ev") else norm_steps
            out.append(d)
    return jsonify({"status": "success", "data": out})


@master_bp.route("/api/service_schedule_master/save", methods=["POST"])
def api_save_service_schedule_master():
    data = request.get_json(silent=True) or {}
    sid = data.get("id")
    kw = str(data.get("model_keyword") or "").strip().upper()
    fam = str(data.get("model_family") or "").strip()
    cat = str(data.get("category") or "motorcycle").strip().lower()
    is_ev = 1 if (data.get("is_ev") or cat == "ev") else 0
    paid_days = int(data.get("paid_days") or (90 if cat == "moped" else 120))
    paid_km = int(data.get("paid_km") or 6000)
    raw_steps = [] if is_ev else (data.get("free_steps") or [])
    free_steps = []
    for st in raw_steps:
        if isinstance(st, dict) and str(st.get("service_no") or "").strip():
            free_steps.append([int(st.get("days") or 0), int(st.get("km") or 0), str(st.get("service_no")).strip()])
        elif isinstance(st, (list, tuple)) and len(st) >= 3:
            free_steps.append([int(st[0] or 0), int(st[1] or 0), str(st[2]).strip()])
    if not kw or not fam:
        return jsonify({"status": "error", "message": "Model Keyword and Model Family are required!"}), 400
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    init_db()
    with db_session() as conn:
        if sid:
            conn.execute(
                """
                UPDATE service_schedule_master
                SET model_keyword=?, model_family=?, category=?, is_ev=?, paid_days=?, paid_km=?, free_steps_json=?, updated_at=?
                WHERE id=?
                """,
                (kw, fam, cat, is_ev, paid_days, paid_km, json.dumps(free_steps), now_str, int(sid)),
            )
        else:
            conn.execute(
                """
                INSERT INTO service_schedule_master (model_keyword, model_family, category, is_ev, paid_days, paid_km, free_steps_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(model_keyword) DO UPDATE SET
                    model_family=excluded.model_family, category=excluded.category, is_ev=excluded.is_ev,
                    paid_days=excluded.paid_days, paid_km=excluded.paid_km, free_steps_json=excluded.free_steps_json,
                    is_active=1, updated_at=excluded.updated_at
                """,
                (kw, fam, cat, is_ev, paid_days, paid_km, json.dumps(free_steps), now_str),
            )
    try:
        from service_schedule import invalidate_schedule_caches
        invalidate_schedule_caches()
    except Exception:
        pass
    # Auto-recalculate pending/follow-up customers' service_due_date for this model so Schedule Master edits apply immediately
    synced_due = 0
    try:
        from datetime import timedelta as _td
        from db import parse_date_obj
        with db_session() as conn:
            custs = conn.execute(
                """
                SELECT id, model, sale_date, actual_service_date, last_service_date, service_type, current_status
                FROM customers
                WHERE UPPER(COALESCE(model, '')) LIKE ?
                  AND LOWER(COALESCE(current_status, '')) NOT LIKE '%appointment%'
                  AND LOWER(COALESCE(current_status, '')) NOT LIKE '%dropped%'
                """,
                (f"%{kw}%",) if kw not in ("YAMAHA_DEFAULT", "MOTORCYCLE_DEFAULT") else ("%",),
            ).fetchall()
            upd = []
            for cr in custs:
                last_dt = parse_date_obj(cr["actual_service_date"] or cr["last_service_date"] or "")
                sale_dt = parse_date_obj(cr["sale_date"] or "")
                st_low = str(cr["service_type"] or "").lower()
                new_due = ""
                if "free" in st_low and free_steps and sale_dt:
                    for idx_fs, st in enumerate(free_steps, 1):
                        if str(idx_fs) in st_low or str(st[2]).lower() in st_low:
                            new_due = (sale_dt + _td(days=int(st[0]))).strftime("%Y-%m-%d")
                            break
                if not new_due and last_dt:
                    new_due = (last_dt + _td(days=paid_days)).strftime("%Y-%m-%d")
                if new_due:
                    upd.append((new_due, cr["id"]))
            if upd:
                conn.executemany("UPDATE customers SET service_due_date = ? WHERE id = ?", upd)
                synced_due = len(upd)
    except Exception:
        pass
    extra = f" Auto-updated {synced_due} customer due date(s)." if synced_due else ""
    return jsonify({"status": "success", "message": f"Service Schedule saved for '{fam}'!{extra}"})


@master_bp.route("/api/service_schedule_master/delete", methods=["POST"])
def api_delete_service_schedule_master():
    data = request.get_json(silent=True) or {}
    sid = data.get("id")
    if not sid:
        return jsonify({"status": "error", "message": "id is required"}), 400
    with db_session() as conn:
        conn.execute("DELETE FROM service_schedule_master WHERE id = ?", (int(sid),))
    try:
        from service_schedule import invalidate_schedule_caches
        invalidate_schedule_caches()
    except Exception:
        pass
    return jsonify({"status": "success", "message": "Schedule deleted!"})


# ==========================================
# SUPER ADMIN SMS / WHATSAPP TEMPLATE MANAGER
# ==========================================

TEMPLATE_PLACEHOLDERS = [
    "customer_name", "reg_no", "vehicle_no", "model", "due_date", "cutoff_km",
    "cce_name", "cce_mobile", "appointment_date", "appointment_time", "appointment_link", "branch",
]


@master_bp.route("/api/templates/active_map", methods=["GET"])
def api_get_active_templates_map():
    """Return active SMS/WhatsApp templates keyed by trigger_stage for portal rendering."""
    init_db()
    with db_session() as conn:
        rows = conn.execute(
            "SELECT trigger_stage, body FROM message_templates WHERE is_active = 1 ORDER BY id DESC"
        ).fetchall()
        tmap = {}
        for r in rows:
            st = str(r["trigger_stage"] or "").strip()
            if st and st not in tmap:
                tmap[st] = r["body"] or ""
    return jsonify({"status": "success", "templates": tmap})


@master_bp.route("/api/templates/get", methods=["GET"])
def api_get_templates():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    init_db()
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM message_templates ORDER BY trigger_stage ASC, is_active DESC, id DESC").fetchall()
    return jsonify({"status": "success", "data": [dict(r) for r in rows], "placeholders": TEMPLATE_PLACEHOLDERS})


@master_bp.route("/api/templates/save", methods=["POST"])
def api_save_template():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    data = request.get_json(silent=True) or {}
    tid = data.get("id")
    title = str(data.get("title") or "").strip()
    target_role = str(data.get("target_role") or "Customer").strip()
    trigger_stage = str(data.get("trigger_stage") or "1st_free_petrol").strip()
    body = str(data.get("body") or "").strip()
    use_this = bool(data.get("use_this_template", True))
    actor = str(data.get("actor_name") or "Super Admin").strip()
    if not title or not body:
        return jsonify({"status": "error", "message": "Title and Message Body are required!"}), 400
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tkey = f"{trigger_stage}_{int(datetime.now().timestamp())}"
    init_db()
    with db_session() as conn:
        if use_this:
            conn.execute(
                "UPDATE message_templates SET is_active = 0 WHERE trigger_stage = ? AND LOWER(target_role) = LOWER(?)",
                (trigger_stage, target_role),
            )
        if tid:
            conn.execute(
                """
                UPDATE message_templates
                SET title=?, target_role=?, trigger_stage=?, body=?, is_active=?, updated_by=?, updated_at=?
                WHERE id=?
                """,
                (title, target_role, trigger_stage, body, 1 if use_this else 0, actor, now_str, int(tid)),
            )
        else:
            conn.execute(
                """
                INSERT INTO message_templates (template_key, title, target_role, trigger_stage, body, is_active, is_builtin, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (tkey, title, target_role, trigger_stage, body, 1 if use_this else 0, actor, now_str),
            )
    return jsonify({"status": "success", "message": f"Template '{title}' saved" + (" & activated immediately!" if use_this else "!")})


@master_bp.route("/api/templates/delete", methods=["POST"])
def api_delete_template():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    data = request.get_json(silent=True) or {}
    tid = data.get("id")
    if not tid:
        return jsonify({"status": "error", "message": "id is required"}), 400
    with db_session() as conn:
        conn.execute("DELETE FROM message_templates WHERE id = ?", (int(tid),))
    return jsonify({"status": "success", "message": "Template removed!"})


# ==========================================
# SECURITY TAMPER AUDIT & STORAGE CLEANUP
# ==========================================

@master_bp.route("/api/security_audit_logs", methods=["GET"])
def api_get_security_audit_logs():
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    init_db()
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM security_audit_logs ORDER BY id DESC LIMIT 200").fetchall()
    return jsonify({"status": "success", "data": [dict(r) for r in rows]})


@master_bp.route("/api/admin/storage_cleanup", methods=["POST"])
def api_admin_storage_cleanup():
    data = request.get_json(silent=True) or {}
    u_days = int(data.get("uploads_days") or 30)
    l_days = int(data.get("logs_days") or 90)
    b_keep = int(data.get("backup_keep") or 7)
    res = run_storage_cleanup(uploads_days=u_days, logs_days=l_days, backup_keep=b_keep)
    return jsonify({
        "status": "success",
        **res,
        "message": (
            f"Storage Cleanup Complete: Deleted {res['deleted_uploads']} old upload file(s), "
            f"pruned {res['pruned_logs']} old log(s), kept {res['backups_kept']} backup(s)."
        ),
    })


# ==========================================
# MULTI-DEALERSHIP / LOCATION MASTER (SUPER ADMIN)
# ==========================================

@master_bp.route("/api/master/dealerships", methods=["GET", "POST"])
def api_master_dealerships():
    from flask import g, session
    from db import (
        DEFAULT_DEALER_CODE,
        get_active_dealer_code,
        get_all_dealerships,
        get_dealer_branding,
        normalize_dealer_code,
        raw_db_session,
    )
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp

    init_db()
    if request.method == "GET":
        return jsonify({
            "status": "success",
            "active_dealer_code": get_active_dealer_code(),
            "dealerships": get_all_dealerships(active_only=False),
        })

    data = request.get_json(silent=True) or {}
    raw_dc = str(data.get("dealer_code") or "").strip()
    if not raw_dc:
        return jsonify({"status": "error", "message": "Dealership Code (e.g. BLSK_VNR) is required!"}), 400
    dc = normalize_dealer_code(raw_dc)
    showroom_name = str(data.get("showroom_name") or "").strip()
    location_name = str(data.get("location_name") or "").strip()
    if not showroom_name or not location_name:
        return jsonify({"status": "error", "message": "Showroom Name and Location Name are both required!"}), 400
    display_name = str(data.get("display_name") or f"{showroom_name} - {location_name}").strip()
    company_tamil = str(data.get("company_name_tamil") or display_name).strip()
    address = str(data.get("address") or location_name).strip()
    official_phone = str(data.get("official_phone") or "").strip()
    from db import normalize_date_iso, seed_yamaha_schedules
    psf_cutoff_date = normalize_date_iso(data.get("psf_cutoff_date")) or PSF_COMPLAINT_CUTOFF_DATE
    brand = "Yamaha" if str(data.get("brand") or "").strip().lower() == "yamaha" else "TVS"
    sunday_working_mode = str(data.get("sunday_working_mode") or "").strip().lower()
    if sunday_working_mode not in ("closed", "half_day", "full_day"):
        return jsonify({"status": "error", "message": "Sunday Working? (Closed / Half Day / Full Day) கட்டாயம் தேர்ந்தெடுக்கவும்!"}), 400
    sunday_appt_start = str(data.get("sunday_appt_start") or "09:00").strip()[:5]
    sunday_appt_end = str(data.get("sunday_appt_end") or "12:00").strip()[:5]
    sunday_workshop_end = str(data.get("sunday_workshop_end") or "14:00").strip()[:5]
    if "sunday_pd_allowed" not in data or str(data.get("sunday_pd_allowed")).strip() == "":
        return jsonify({"status": "error", "message": "Sunday Pickup & Drop Allowed? (Yes / No) கட்டாயம் தேர்ந்தெடுக்கவும்!"}), 400
    sunday_pd_allowed = 1 if str(data.get("sunday_pd_allowed")).strip().lower() in ("1", "true", "yes") else 0
    if sunday_working_mode == "closed":
        sunday_pd_allowed = 0
    from db import parse_dealer_policy_json
    raw_policy = data.get("policy")
    is_new_check_json = json.dumps(raw_policy) if isinstance(raw_policy, dict) else "{}"
    policy_clean = parse_dealer_policy_json(is_new_check_json)
    policy_json_str = json.dumps(policy_clean)
    status = str(data.get("status") or "Active").strip() or "Active"
    raw_branches = data.get("branches")
    if isinstance(raw_branches, str):
        branch_names = [b.strip() for b in raw_branches.split(",") if b.strip()]
        branches_list = [{"name": bn, "lat": 0.0, "lng": 0.0, "radius_km": 8.0, "aliases": [bn]} for bn in branch_names]
    elif isinstance(raw_branches, list):
        branches_list = raw_branches
    else:
        branches_list = [{"name": location_name, "lat": 0.0, "lng": 0.0, "radius_km": 8.0, "aliases": [location_name]}]

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with raw_db_session() as rconn:
        existing = rconn.execute(
            "SELECT id, company_name_tamil, official_phone, showroom_name FROM dealerships WHERE UPPER(TRIM(dealer_code)) = ?",
            (dc,),
        ).fetchone()
        if existing:
            old_tamil = str(existing["company_name_tamil"] or "").strip()
            old_phone = str(existing["official_phone"] or "").strip()
            old_showroom = str(existing["showroom_name"] or "").strip()
            rconn.execute(
                """
                UPDATE dealerships
                SET showroom_name = ?, location_name = ?, display_name = ?,
                    company_name_tamil = ?, address = ?, official_phone = ?,
                    branches_json = ?, psf_cutoff_date = ?, brand = ?,
                    sunday_working_mode = ?, sunday_appt_start = ?, sunday_appt_end = ?,
                    sunday_workshop_end = ?, sunday_pd_allowed = ?, policy_json = ?, status = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    showroom_name, location_name, display_name,
                    company_tamil, address, official_phone,
                    json.dumps(branches_list), psf_cutoff_date, brand,
                    sunday_working_mode, sunday_appt_start, sunday_appt_end,
                    sunday_workshop_end, sunday_pd_allowed, policy_json_str, status, now_str, existing["id"],
                ),
            )
            # Propagate updated Tamil company name / official phone / showroom name into this dealership's message templates
            if (old_tamil and company_tamil and old_tamil != company_tamil) or (old_phone and official_phone and old_phone != official_phone) or (old_showroom and showroom_name and old_showroom != showroom_name):
                for tpl in rconn.execute("SELECT id, body FROM message_templates WHERE dealer_code = ?", (dc,)).fetchall():
                    b_txt = str(tpl["body"] or "")
                    new_txt = b_txt
                    if old_tamil and company_tamil and old_tamil != company_tamil:
                        new_txt = new_txt.replace(old_tamil, company_tamil)
                    if old_phone and official_phone and old_phone != official_phone:
                        new_txt = new_txt.replace(old_phone, official_phone)
                    if old_showroom and showroom_name and old_showroom != showroom_name:
                        new_txt = new_txt.replace(old_showroom, showroom_name)
                    if new_txt != b_txt:
                        rconn.execute("UPDATE message_templates SET body = ?, updated_at = ? WHERE id = ?", (new_txt, now_str, tpl["id"]))
            msg = f"Updated Dealership '{display_name}' ({dc}) & synced message templates!"
        else:
            rconn.execute(
                """
                INSERT INTO dealerships (
                    dealer_code, showroom_name, location_name, display_name,
                    company_name_tamil, address, official_phone, branches_json, psf_cutoff_date, brand,
                    sunday_working_mode, sunday_appt_start, sunday_appt_end, sunday_workshop_end, sunday_pd_allowed,
                    policy_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dc, showroom_name, location_name, display_name,
                    company_tamil, address, official_phone, json.dumps(branches_list), psf_cutoff_date, brand,
                    sunday_working_mode, sunday_appt_start, sunday_appt_end, sunday_workshop_end, sunday_pd_allowed,
                    policy_json_str, status, now_str, now_str,
                ),
            )
            # Seed clean message_templates & default pd_charge_slabs for this new dealership
            from db import DEFAULT_PD_SLABS
            for tpl in rconn.execute(
                "SELECT template_key, title, target_role, trigger_stage, body, is_active, is_builtin FROM message_templates WHERE dealer_code = ?",
                (DEFAULT_DEALER_CODE,),
            ).fetchall():
                txt = str(tpl["body"] or "").replace("ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி", company_tamil).replace("முருகேசன் மோட்டார் எல்எல்பி", company_tamil)
                new_tkey = f"{dc}__{tpl['template_key']}"
                rconn.execute(
                    """
                    INSERT INTO message_templates (template_key, title, target_role, trigger_stage, body, is_active, is_builtin, updated_by, updated_at, dealer_code)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'System', ?, ?)
                    """,
                    (new_tkey, tpl["title"], tpl["target_role"], tpl["trigger_stage"], txt, tpl["is_active"], tpl["is_builtin"], now_str, dc),
                )
            for slab in DEFAULT_PD_SLABS:
                rconn.execute(
                    """
                    INSERT INTO pd_charge_slabs (vehicle_condition, base_max_km, base_charge, mid_max_km, mid_per_km, high_per_km, dealer_code)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        slab["vehicle_condition"], slab["base_max_km"], slab["base_charge"],
                        slab["mid_max_km"], slab["mid_per_km"], slab["high_per_km"], dc,
                    ),
                )
            msg = f"Created Dealership '{display_name}' ({dc}) [{brand}] with isolated DB scope, templates & P&D charge slabs!"

    if brand == "Yamaha":
        seed_yamaha_schedules(dc)
    from db import invalidate_dealership_caches
    invalidate_dealership_caches()
    return jsonify({"status": "success", "message": msg, "dealership": get_dealer_branding(dealer_code=dc)})


@master_bp.route("/api/master/switch_dealership", methods=["POST"])
def api_master_switch_dealership():
    from flask import g, session
    from db import get_dealer_branding, is_dealer_allowed, normalize_dealer_code, parse_allowed_dealers, raw_db_session
    sess_role = str(session.get("user_role") or "").strip().lower()
    allowed_dlrs = parse_allowed_dealers(session.get("allowed_dealers"))
    if sess_role not in ("super_admin", "admin"):
        return jsonify({"status": "error", "message": "Only Admin / Super Admin can switch dealerships."}), 403
    data = request.get_json(silent=True) or {}
    dc = normalize_dealer_code(data.get("dealer_code") or "")
    if not is_dealer_allowed(dc, allowed_dlrs):
        return jsonify({"status": "error", "message": f"Access denied for location '{dc}'."}), 403
    init_db()
    with raw_db_session() as rconn:
        row = rconn.execute("SELECT dealer_code FROM dealerships WHERE UPPER(TRIM(dealer_code)) = ?", (dc,)).fetchone()
        if not row:
            return jsonify({"status": "error", "message": f"Dealership '{dc}' not found!"}), 404
    session["dealer_code"] = dc
    g.active_dealer_code = dc
    brand = get_dealer_branding(dealer_code=dc)
    return jsonify({
        "status": "success",
        "dealer_code": dc,
        "dealer_branding": brand,
        "message": f"Switched active dealership to {brand.get('display_name') or dc}!",
    })


@master_bp.route("/api/master/dealerships/delete", methods=["POST"])
def api_master_delete_dealership():
    from db import DEFAULT_DEALER_CODE, get_active_dealer_code, normalize_dealer_code, raw_db_session
    ok, err_resp = _check_super_admin_role()
    if not ok:
        return err_resp
    data = request.get_json(silent=True) or {}
    dc = normalize_dealer_code(data.get("dealer_code") or "")
    if not dc:
        return jsonify({"status": "error", "message": "Dealer Code is required!"}), 400
    if dc == DEFAULT_DEALER_CODE:
        return jsonify({"status": "error", "message": "Default dealership cannot be deleted!"}), 400
    if dc == get_active_dealer_code():
        return jsonify({"status": "error", "message": "Cannot delete currently active dealership! Switch to another location first."}), 400

    init_db()
    with raw_db_session() as rconn:
        row = rconn.execute("SELECT id, dealer_code, display_name FROM dealerships WHERE UPPER(TRIM(dealer_code)) = ?", (dc,)).fetchone()
        if not row:
            return jsonify({"status": "error", "message": f"Dealership '{dc}' not found!"}), 404
        for tbl in ("customers", "service_vehicles", "vehicle_sales"):
            cnt = int((rconn.execute(f"SELECT COUNT(*) AS c FROM {tbl} WHERE dealer_code = ?", (dc,)).fetchone() or {"c": 0})["c"] or 0)
            if cnt > 0:
                return jsonify({"status": "error", "message": f"Cannot delete '{dc}': it already has {cnt} records in {tbl}."}), 400
        for child_tbl in ("message_templates", "pd_charge_slabs", "cces", "advisors", "technicians", "admins", "uploaders"):
            try:
                rconn.execute(f"DELETE FROM {child_tbl} WHERE dealer_code = ?", (dc,))
            except Exception:
                pass
        rconn.execute("DELETE FROM dealerships WHERE UPPER(TRIM(dealer_code)) = ?", (dc,))
    from db import invalidate_dealership_caches
    invalidate_dealership_caches()
    return jsonify({"status": "success", "message": f"Deleted empty dealership '{dc}'!"})
