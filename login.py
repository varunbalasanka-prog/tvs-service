from datetime import datetime
import json
import os
import re
from flask import Blueprint, g, jsonify, render_template, request, session
import secrets
from werkzeug.utils import secure_filename

from security import (
    hash_password,
    is_password_hashed,
    login_limiter,
    role_rank,
    verify_password,
)

from db import (
    DEFAULT_DEALER_CODE,
    super_admin_row_by_login,
    SUPER_ADMIN_WHATSAPP,
    db_session,
    get_all_dealerships,
    get_booking_link_expiry_days,
    get_dealer_branding,
    get_or_rotate_security_code,
    get_role_permissions_matrix,
    init_db,
    is_dealer_allowed,
    normalize_dealer_code,
    parse_allowed_dealers,
    parse_permissions_list,
    raw_db_session,
    set_portal_setting,
)

login_bp = Blueprint("login", __name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
from paths import media_dir

PHOTO_UPLOAD_DIR = media_dir("user_photos")

DEFAULT_SA_NAME = "Super Admin"
DEFAULT_SA_ID = "superadmin"
# No hard-coded default password any more: a new DB gets a random/env password (see db.py).

ROLE_TABLE_MAP = {
    "super_admin": "super_admin",
    "admin": "admins",
    "uploader": "uploaders",
    "cce": "cces",
    "user": "cces",
    "advisor": "advisors",
    "technician": "technicians",
}


def get_super_admin_profile():
    """Fetch Super Admin record from SQLite (creating default row if missing)."""
    init_db()
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM super_admin ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if not row:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """
                INSERT INTO super_admin (name, login_id, password, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (DEFAULT_SA_NAME, DEFAULT_SA_ID, hash_password(secrets.token_urlsafe(16)), now_str),
            )
            row = conn.execute(
                "SELECT * FROM super_admin ORDER BY id ASC LIMIT 1"
            ).fetchone()

        return {
            "name": str(row["name"] or DEFAULT_SA_NAME).strip(),
            "login_id": str(row["login_id"] or DEFAULT_SA_ID).strip(),
            "password": str(row["password"] or "").strip(),
            "personal_mobile": str(row["personal_mobile"] or SUPER_ADMIN_WHATSAPP).strip() or SUPER_ADMIN_WHATSAPP,
            "address": str(row["address"] or "").strip(),
            "dob": str(row["dob"] or "").strip(),
            "email": str(row["email"] or "").strip(),
            "marital_status": str(row["marital_status"] or "").strip(),
            "photo_url": str(row["photo_url"] or "").strip(),
            "updated_at": str(row["updated_at"] or "").strip(),
        }


def overwrite_super_admin_profile(name, login_id, password):
    """Overwrite Super Admin profile credentials in SQLite."""
    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    clean_name = str(name or "").strip() or DEFAULT_SA_NAME
    clean_id = str(login_id or "").strip() or DEFAULT_SA_ID
    clean_pass = hash_password(password)
    if not clean_pass:
        raise ValueError("Password is required")

    with db_session() as conn:
        # Edit the logged-in super admin's own record; fall back to the first one only outside a request.
        try:
            sess_login = session.get("login_id")
        except RuntimeError:
            sess_login = None
        row = super_admin_row_by_login(conn, sess_login) if sess_login else conn.execute(
            "SELECT id FROM super_admin ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if row is None and sess_login:
            raise ValueError("Your Super Admin account was not found. Please log in again.")
        if row:
            conn.execute(
                """
                UPDATE super_admin
                SET name = ?, login_id = ?, password = ?, updated_at = ?
                WHERE id = ?
                """,
                (clean_name, clean_id, clean_pass, now_str, row["id"]),
            )
        else:
            conn.execute(
                """
                INSERT INTO super_admin (name, login_id, password, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (clean_name, clean_id, clean_pass, now_str),
            )


def _find_user_row(conn, table_name, identifier, login_id=""):
    """Locate user row in SQLite master table by login_id or name (case-insensitive)."""
    keys = [str(k or "").strip() for k in (login_id, identifier) if str(k or "").strip()]
    if not keys:
        return None
    for k in keys:
        k_low = k.lower()
        row = conn.execute(
            f"SELECT * FROM {table_name} WHERE LOWER(TRIM(login_id)) = ? OR LOWER(TRIM(name)) = ? LIMIT 1",
            (k_low, k_low),
        ).fetchone()
        if row:
            return row
    return None


def get_user_profile_record(role, identifier, login_id=""):
    """Fetch profile metadata for any user role from SQLite."""
    role_low = str(role or "").strip().lower()
    if role_low == "super_admin":
        init_db()
        with db_session() as conn:
            # Look up the account that was asked for; otherwise the logged-in super admin's own record.
            row = _find_user_row(conn, "super_admin", identifier, login_id)
            if not row and session.get("login_id"):
                row = super_admin_row_by_login(conn, session.get("login_id"))
            if not row:
                row = conn.execute("SELECT * FROM super_admin ORDER BY id ASC LIMIT 1").fetchone()
            if row:
                return {
                    "role": role,
                    "user_key": identifier or row["name"],
                    "name": str(row["name"] or DEFAULT_SA_NAME).strip(),
                    "login_id": str(row["login_id"] or DEFAULT_SA_ID).strip(),
                    "personal_mobile": str(row["personal_mobile"] or SUPER_ADMIN_WHATSAPP).strip() or SUPER_ADMIN_WHATSAPP,
                    "category": str(row["category"] or "Owner").strip(),
                    "permissions": parse_permissions_list(row["permissions_json"]) or ["all"],
                    "address": str(row["address"] or "").strip(),
                    "dob": str(row["dob"] or "").strip(),
                    "email": str(row["email"] or "").strip(),
                    "marital_status": str(row["marital_status"] or "").strip(),
                    "photo_url": str(row["photo_url"] or "").strip(),
                }
        sa = get_super_admin_profile()
        return {
            "role": role,
            "user_key": identifier or sa["name"],
            "name": sa["name"],
            "login_id": sa["login_id"],
            "personal_mobile": sa.get("personal_mobile", ""),
            "category": "Owner",
            "permissions": ["all"],
            "address": sa.get("address", ""),
            "dob": sa.get("dob", ""),
            "email": sa.get("email", ""),
            "marital_status": sa.get("marital_status", ""),
            "photo_url": sa.get("photo_url", ""),
        }

    table_name = ROLE_TABLE_MAP.get(role_low)
    if table_name:
        init_db()
        with db_session() as conn:
            row = _find_user_row(conn, table_name, identifier, login_id)
            if row:
                perms = []
                if table_name == "admins" and "permissions_json" in row.keys():
                    perms = parse_permissions_list(row["permissions_json"])
                return {
                    "role": role,
                    "user_key": identifier or row["name"],
                    "name": str(row["name"] or identifier).strip(),
                    "login_id": str(row["login_id"] or login_id or row["name"]).strip(),
                    "personal_mobile": str(row["personal_mobile"] or row["mobile"] or "").strip(),
                    "permissions": perms,
                    "address": str(row["address"] or "").strip(),
                    "dob": str(row["dob"] or "").strip(),
                    "email": str(row["email"] or "").strip(),
                    "marital_status": str(row["marital_status"] or "").strip(),
                    "photo_url": str(row["photo_url"] or "").strip(),
                }

    return {
        "role": role,
        "user_key": identifier,
        "name": identifier,
        "login_id": login_id or identifier,
        "personal_mobile": "",
        "address": "",
        "dob": "",
        "email": "",
        "marital_status": "",
        "photo_url": "",
    }


def upsert_user_profile_record(
    role,
    identifier,
    name="",
    personal_mobile="",
    address="",
    dob="",
    email="",
    marital_status="",
    photo_url=None,
    login_id="",
):
    """Persist user profile edits directly into SQLite master table."""
    init_db()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    role_low = str(role or "").strip().lower()
    table_name = ROLE_TABLE_MAP.get(role_low)
    if not table_name:
        raise ValueError("Unsupported role for profile update!")

    with db_session() as conn:
        if table_name == "super_admin":
            row = super_admin_row_by_login(conn, session.get("login_id")) if session.get("login_id") else None
            if row is None:
                row = conn.execute("SELECT * FROM super_admin ORDER BY id ASC LIMIT 1").fetchone()
            if not row:
                conn.execute(
                    """
                    INSERT INTO super_admin (name, login_id, password, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (DEFAULT_SA_NAME, DEFAULT_SA_ID, hash_password(secrets.token_urlsafe(16)), now_str),
                )
                row = conn.execute("SELECT * FROM super_admin ORDER BY id ASC LIMIT 1").fetchone()
        else:
            row = _find_user_row(conn, table_name, identifier, login_id)
            if not row:
                raise ValueError(f"User '{identifier or login_id}' not found in {table_name}!")

        final_name = str(name or "").strip() or str(row["name"] or identifier).strip()
        final_photo = photo_url if photo_url is not None else str(row["photo_url"] or "").strip()

        conn.execute(
            f"""
            UPDATE {table_name}
            SET name = ?,
                personal_mobile = ?,
                address = ?,
                dob = ?,
                email = ?,
                marital_status = ?,
                photo_url = ?,
                profile_updated_at = ?
            WHERE id = ?
            """,
            (
                final_name,
                str(personal_mobile or "").strip(),
                str(address or "").strip(),
                str(dob or "").strip(),
                str(email or "").strip(),
                str(marital_status or "").strip(),
                final_photo,
                now_str,
                row["id"],
            ),
        )

    return {
        "role": role,
        "user_key": final_name,
        "name": final_name,
        "personal_mobile": personal_mobile,
        "address": address,
        "dob": dob,
        "email": email,
        "marital_status": marital_status,
        "photo_url": final_photo,
        "updated_at": now_str,
    }


def save_user_photo_file(role, user_key, file_storage):
    """Store uploaded user avatar photo inside static/user_photos."""
    if not file_storage or not file_storage.filename:
        return None
    os.makedirs(PHOTO_UPLOAD_DIR, exist_ok=True)
    orig_name = secure_filename(file_storage.filename)
    ext = os.path.splitext(orig_name)[1].lower() or ".jpg"
    if ext not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        ext = ".jpg"

    safe_role = re.sub(r"[^a-zA-Z0-9_-]", "_", str(role or "user").lower())
    safe_key = re.sub(r"[^a-zA-Z0-9_-]", "_", str(user_key or "profile").lower())[:30]
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    fname = f"{safe_role}_{safe_key}_{ts}{ext}"
    fpath = os.path.join(PHOTO_UPLOAD_DIR, fname)
    file_storage.save(fpath)
    return f"/static/user_photos/{fname}"


def _is_pw_hashed(pw_val):
    return is_password_hashed(pw_val)


def _verify_and_upgrade_password(conn, table_name, row_id, stored_pw, entered_pw):
    """Verify hashed or legacy plaintext password; auto-upgrade plaintext to hash on match."""
    if not verify_password(stored_pw, entered_pw):
        return False
    if not is_password_hashed(stored_pw):
        try:
            conn.execute(f"UPDATE {table_name} SET password = ? WHERE id = ?", (hash_password(entered_pw), row_id))
        except Exception:
            pass
    return True


def verify_user_login(username, password, dealer_code=""):
    """Authenticate a user across all 5 portal roles strictly within the selected dealer_code (Super Admin can access any)."""
    init_db()
    uname_low = str(username or "").strip().lower()
    pass_str = str(password or "").strip()
    target_dc = normalize_dealer_code(dealer_code) if dealer_code else DEFAULT_DEALER_CODE
    g.active_dealer_code = target_dc

    # 1. Super Admin (global across dealerships)
    with raw_db_session() as rconn:
        for row in rconn.execute("SELECT * FROM super_admin ORDER BY id ASC").fetchall():
            sa_name = str(row["name"] or DEFAULT_SA_NAME).strip()
            sa_id = str(row["login_id"] or DEFAULT_SA_ID).strip()
            sa_pw = str(row["password"] or "").strip()
            if uname_low in {sa_id.lower(), sa_name.lower()} and _verify_and_upgrade_password(rconn, "super_admin", row["id"], sa_pw, pass_str):
                _sa_keys = row.keys() if hasattr(row, "keys") else []
                _sa_mode = str(row["access_mode"] or "editable").strip().lower() if "access_mode" in _sa_keys else "editable"
                _sa_allowed = parse_allowed_dealers(row["allowed_dealers_json"] if "allowed_dealers_json" in _sa_keys else '["ALL"]')
                _sa_dc = target_dc if is_dealer_allowed(target_dc, _sa_allowed) else _sa_allowed[0]
                return {
                    "role": "super_admin",
                    "name": sa_name,
                    "login_id": sa_id,
                    "dealer_code": _sa_dc,
                    "category": str(row["category"] or "Owner").strip(),
                    "official_mobile": str(row["official_mobile"] or "").strip(),
                    "permissions": parse_permissions_list(row["permissions_json"]) or ["all"],
                    "access_mode": "view_only" if _sa_mode == "view_only" else "editable",
                    "allowed_dealers": _sa_allowed,
                    "role_permissions": {"all": True},
                    "redirect_url": "/md_dashboard" if _sa_mode == "view_only" else "/dashboard",
                }

    # 2..5 Role users strictly scoped to target_dc via TenantScopedConnection
    with db_session() as conn:
        role_matrix = get_role_permissions_matrix(conn)

        # 2. Admin
        for row in conn.execute("SELECT id, name, login_id, password, permissions_json, official_mobile, mobile, access_mode, allowed_dealers_json FROM admins").fetchall():
            a_name = str(row["name"] or "").strip()
            a_id = str(row["login_id"] or a_name).strip()
            a_pass = str(row["password"] or "").strip()
            if (uname_low == a_id.lower() or (a_name and uname_low == a_name.lower())) and _verify_and_upgrade_password(conn, "admins", row["id"], a_pass, pass_str):
                _a_keys = row.keys() if hasattr(row, "keys") else []
                _a_mode = str(row["access_mode"] or "editable").strip().lower() if "access_mode" in _a_keys else "editable"
                _a_allowed = parse_allowed_dealers(row["allowed_dealers_json"] if "allowed_dealers_json" in _a_keys else '["ALL"]')
                if not is_dealer_allowed(target_dc, _a_allowed):
                    continue
                return {
                    "role": "admin",
                    "name": a_name or a_id,
                    "login_id": a_id,
                    "dealer_code": target_dc,
                    "official_mobile": str(row["official_mobile"] or row["mobile"] or "").strip(),
                    "permissions": parse_permissions_list(row["permissions_json"]),
                    "access_mode": "view_only" if _a_mode == "view_only" else "editable",
                    "allowed_dealers": _a_allowed,
                    "role_permissions": role_matrix.get("admin", {}),
                    "redirect_url": "/followup_dashboard",
                }

        # 2b. Cross-location Admin / MD fallback: allow login from ANY dealer dropdown
        # ONLY if the admin account explicitly has 'ALL' or target_dc in allowed_dealers_json.
        with raw_db_session() as rconn_adm:
            for row in rconn_adm.execute(
                "SELECT id, dealer_code, name, login_id, password, permissions_json, official_mobile, mobile, access_mode, allowed_dealers_json FROM admins"
            ).fetchall():
                _rk = row.keys() if hasattr(row, "keys") else []
                _row_dc = str(row["dealer_code"] or "").strip().upper() if "dealer_code" in _rk else ""
                if _row_dc == target_dc:
                    continue
                _a_allowed = parse_allowed_dealers(row["allowed_dealers_json"] if "allowed_dealers_json" in _rk else '["ALL"]')
                if not is_dealer_allowed(target_dc, _a_allowed):
                    continue
                a_name = str(row["name"] or "").strip()
                a_id = str(row["login_id"] or a_name).strip()
                a_pass = str(row["password"] or "").strip()
                if (uname_low == a_id.lower() or (a_name and uname_low == a_name.lower())) and _verify_and_upgrade_password(rconn_adm, "admins", row["id"], a_pass, pass_str):
                    _a_mode = str(row["access_mode"] or "editable").strip().lower() if "access_mode" in _rk else "editable"
                    return {
                        "role": "admin",
                        "name": a_name or a_id,
                        "login_id": a_id,
                        "dealer_code": target_dc,
                        "official_mobile": str(row["official_mobile"] or row["mobile"] or "").strip(),
                        "permissions": parse_permissions_list(row["permissions_json"]),
                        "access_mode": "view_only" if _a_mode == "view_only" else "editable",
                        "allowed_dealers": _a_allowed,
                        "role_permissions": role_matrix.get("admin", {}),
                        "redirect_url": "/md_dashboard" if _a_mode == "view_only" else "/followup_dashboard",
                    }

        # 3. Uploader
        for row in conn.execute(
            "SELECT id, name, login_id, password, official_mobile, mobile, allow_followup_dashboard, cce_scope_json FROM uploaders"
        ).fetchall():
            u_name = str(row["name"] or "").strip()
            u_id = str(row["login_id"] or u_name).strip()
            u_pass = str(row["password"] or "").strip()
            if (uname_low == u_id.lower() or (u_name and uname_low == u_name.lower())) and _verify_and_upgrade_password(conn, "uploaders", row["id"], u_pass, pass_str):
                try:
                    cce_scope = json.loads(row["cce_scope_json"] or "[]")
                except Exception:
                    cce_scope = []
                allow_fu = bool(row["allow_followup_dashboard"]) or bool(role_matrix.get("uploader", {}).get("followup_dashboard", False))
                return {
                    "role": "uploader",
                    "name": u_name or u_id,
                    "login_id": u_id,
                    "official_mobile": str(row["official_mobile"] or row["mobile"] or "").strip(),
                    "allow_followup_dashboard": allow_fu,
                    "cce_scope": cce_scope,
                    "role_permissions": role_matrix.get("uploader", {}),
                    "redirect_url": "/dashboard",
                }

        # 4. CCE (Customer Care Executive)
        for row in conn.execute("SELECT id, name, login_id, password, official_mobile, mobile FROM cces WHERE COALESCE(is_left, 0) = 0").fetchall():
            c_name = str(row["name"] or "").strip()
            c_id = str(row["login_id"] or c_name).strip()
            c_pass = str(row["password"] or "").strip()
            if (uname_low == c_id.lower() or (c_name and uname_low == c_name.lower())) and _verify_and_upgrade_password(conn, "cces", row["id"], c_pass, pass_str):
                return {
                    "role": "cce",
                    "name": c_name or c_id,
                    "login_id": c_id,
                    "official_mobile": str(row["official_mobile"] or row["mobile"] or "").strip(),
                    "role_permissions": role_matrix.get("cce", {}),
                    "redirect_url": "/followup_dashboard",
                }

        # 5. Service Advisor
        for row in conn.execute("SELECT id, name, login_id, password, official_mobile, mobile FROM advisors WHERE LOWER(COALESCE(status, 'Active')) != 'inactive'").fetchall():
            adv_name = str(row["name"] or "").strip()
            adv_id = str(row["login_id"] or adv_name).strip()
            adv_pass = str(row["password"] or "").strip()
            if (uname_low == adv_id.lower() or (adv_name and uname_low == adv_name.lower())) and _verify_and_upgrade_password(conn, "advisors", row["id"], adv_pass, pass_str):
                return {
                    "role": "advisor",
                    "name": adv_name or adv_id,
                    "login_id": adv_id,
                    "official_mobile": str(row["official_mobile"] or row["mobile"] or "").strip(),
                    "role_permissions": role_matrix.get("advisor", {}),
                    "redirect_url": "/followup_dashboard",
                }

    return None


@login_bp.route("/login")
def login_page():
    try:
        from app import get_authenticated_home_redirect

        redir = get_authenticated_home_redirect()
        if redir is not None:
            return redir
    except Exception:
        pass
    from db import USE_POSTGRES
    if not USE_POSTGRES:
        init_db()
    dealerships = get_all_dealerships(active_only=True)
    return render_template("login.html", dealerships=dealerships)


@login_bp.route("/api/dealerships/public", methods=["GET"])
def api_public_dealerships():
    from db import USE_POSTGRES
    if not USE_POSTGRES:
        init_db()
    dlrs = get_all_dealerships(active_only=True)
    return jsonify({
        "status": "success",
        "dealerships": [
            {
                "dealer_code": d["dealer_code"],
                "showroom_name": d["showroom_name"],
                "location_name": d["location_name"],
                "display_name": d["display_name"],
            }
            for d in dlrs
        ],
    })


@login_bp.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json() or {}
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", "")).strip()
    security_code = str(data.get("security_code", "")).strip()
    dealer_code = normalize_dealer_code(data.get("dealer_code") or DEFAULT_DEALER_CODE)

    if not username or not password:
        return jsonify({"status": "error", "message": "Login ID and Password are required!"}), 400

    client_ip = str(request.remote_addr or "")
    rl_keys = (f"ip:{client_ip}", f"user:{dealer_code}:{username.lower()}")
    if any(login_limiter.is_blocked(k) for k in rl_keys):
        return jsonify({"status": "error", "message": "Too many failed attempts. Please wait 15 minutes and try again."}), 429

    g.active_dealer_code = dealer_code
    user = verify_user_login(username, password, dealer_code=dealer_code)
    if not user:
        for k in rl_keys:
            login_limiter.hit(k)
    if user:
        prof = get_user_profile_record(user["role"], user["name"], user["login_id"])
        now_dt = datetime.now()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        today_iso = now_dt.strftime("%Y-%m-%d")
        ua_low = str(request.headers.get("User-Agent") or "").lower()
        device_type = "Mobile" if any(k in ua_low for k in ("mobile", "android", "iphone", "ipad")) else "Desktop"
        ip_addr = str(request.remote_addr or "").strip()

        init_db()
        with db_session() as conn:
            code_info = get_or_rotate_security_code(conn)
            if user["role"] != "super_admin":
                if not security_code or not secrets.compare_digest(security_code, str(code_info["code_value"] or "")):
                    for k in rl_keys:
                        login_limiter.hit(k)
                    return jsonify({
                        "status": "error",
                        "require_security_code": True,
                        "message": "Invalid or Expired Today Security Code! Please get the active 8AM/8PM code from Super Admin.",
                    }), 401

            session_id = None
            try:
                # Enforce max 1 Desktop + 1 Mobile concurrent session per user
                conn.execute(
                    """
                    UPDATE login_sessions
                    SET logout_time = ?,
                        force_logged_out = 1,
                        force_logout_reason = ?
                    WHERE LOWER(TRIM(login_id)) = LOWER(TRIM(?))
                      AND LOWER(TRIM(user_role)) = LOWER(TRIM(?))
                      AND LOWER(COALESCE(device_type, 'Desktop')) = LOWER(?)
                      AND TRIM(COALESCE(logout_time, '')) = ''
                      AND COALESCE(force_logged_out, 0) = 0
                    """,
                    (
                        now_str,
                        f"Logged in from another {device_type} device",
                        user["login_id"],
                        user["role"],
                        device_type,
                    ),
                )
                cur = conn.execute(
                    """
                    INSERT INTO login_sessions (
                        user_role, user_name, login_id, session_date, login_time, last_seen_at,
                        duration_minutes, code_version, device_type, ip_address, force_logged_out
                    ) VALUES (?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, 0)
                    """,
                    (
                        user["role"],
                        prof.get("name") or user["name"],
                        user["login_id"],
                        today_iso,
                        now_str,
                        now_str,
                        code_info["code_version"],
                        device_type,
                        ip_addr,
                    ),
                )
                session_id = cur.lastrowid
            except Exception:
                session_id = None

        for k in rl_keys:
            login_limiter.reset(k)
        session.clear()
        session.permanent = True
        session["dealer_code"] = dealer_code
        session["user_role"] = user["role"]
        session["user_name"] = prof.get("name") or user["name"]
        session["login_id"] = user["login_id"]
        session["allow_followup_dashboard"] = bool(user.get("allow_followup_dashboard"))
        session["access_mode"] = str(user.get("access_mode") or "editable").strip().lower()
        session["allowed_dealers"] = parse_allowed_dealers(user.get("allowed_dealers") or ["ALL"])
        session["session_id"] = session_id
        dlr_brand = get_dealer_branding(dealer_code=dealer_code)

        return jsonify({
            "status": "success",
            "dealer_code": dealer_code,
            "dealer_display_name": dlr_brand.get("display_name") or dealer_code,
            "dealer_branding": dlr_brand,
            "role": user["role"],
            "name": prof.get("name") or user["name"],
            "login_id": user["login_id"],
            "category": user.get("category", ""),
            "permissions": user.get("permissions") or prof.get("permissions") or [],
            "access_mode": session["access_mode"],
            "allowed_dealers": session["allowed_dealers"],
            "allow_followup_dashboard": bool(user.get("allow_followup_dashboard")),
            "cce_scope": user.get("cce_scope", []),
            "session_id": session_id,
            "code_version": code_info["code_version"],
            "next_rotation_at": code_info["next_rotation_at"],
            "today_security_code": code_info["code_value"] if user["role"] == "super_admin" else "",
            "whatsapp_number": SUPER_ADMIN_WHATSAPP if user["role"] == "super_admin" else (prof.get("personal_mobile") or ""),
            "photo_url": prof.get("photo_url", ""),
            "personal_mobile": prof.get("personal_mobile", ""),
            "address": prof.get("address", ""),
            "dob": prof.get("dob", ""),
            "email": prof.get("email", ""),
            "marital_status": prof.get("marital_status", ""),
            "redirect_url": user["redirect_url"],
        })

    return jsonify({"status": "error", "message": "Invalid Login ID or Password!"}), 401


@login_bp.route("/api/logout", methods=["POST"])
def api_logout():
    session_id = session.get("session_id")
    user_name = str(session.get("user_name") or "").strip()
    user_role = str(session.get("user_role") or "").strip().lower()
    session.clear()
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    init_db()
    try:
        with db_session() as conn:
            row = None
            if session_id:
                row = conn.execute("SELECT * FROM login_sessions WHERE id = ?", (session_id,)).fetchone()
            elif user_name:
                row = conn.execute(
                    """
                    SELECT * FROM login_sessions
                    WHERE LOWER(TRIM(user_name)) = LOWER(?) AND TRIM(COALESCE(logout_time, '')) = ''
                      AND (? = '' OR LOWER(user_role) = ?)
                    ORDER BY id DESC LIMIT 1
                    """,
                    (user_name, user_role, user_role),
                ).fetchone()

            if row:
                login_dt = None
                try:
                    login_dt = datetime.strptime(str(row["login_time"]), "%Y-%m-%d %H:%M:%S")
                except Exception:
                    login_dt = None
                dur_mins = max(0.0, round((now_dt - login_dt).total_seconds() / 60.0, 1)) if login_dt else 0.0
                conn.execute(
                    """
                    UPDATE login_sessions
                    SET logout_time = ?, last_seen_at = ?, duration_minutes = ?
                    WHERE id = ?
                    """,
                    (now_str, now_str, dur_mins, row["id"]),
                )
        return jsonify({"status": "success", "logout_time": now_str})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@login_bp.route("/api/session/heartbeat", methods=["POST"])
def api_session_heartbeat():
    data = request.get_json(silent=True) or {}
    session_id = session.get("session_id") or None
    user_role = str(session.get("user_role") or "").strip().lower()
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    try:
        init_db()
        with db_session() as conn:
            code_info = get_or_rotate_security_code(conn)
            if not session_id:
                return jsonify({"status": "ok", "session_expired": False, "code_version": code_info["code_version"]})

            row = conn.execute(
                "SELECT id, user_role, login_time, logout_time, code_version, force_logged_out, force_logout_reason, COALESCE(idle_minutes, 0) AS idle_minutes FROM login_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if not row:
                return jsonify({"status": "ok", "session_expired": False})

            r_role = str(row["user_role"] or user_role).strip().lower()
            is_forced = int(row["force_logged_out"] or 0) == 1
            has_logged_out = bool(str(row["logout_time"] or "").strip())
            code_mismatch = (r_role != "super_admin") and (int(row["code_version"] or 0) != int(code_info["code_version"]))

            if is_forced or has_logged_out or code_mismatch:
                reason = str(row["force_logout_reason"] or "").strip()
                if not reason:
                    reason = "Security Code Rotated (8:00 AM / 8:00 PM or Super Admin Force Rotate)" if code_mismatch else "Session Ended"
                if not has_logged_out:
                    conn.execute(
                        "UPDATE login_sessions SET logout_time = ?, force_logged_out = 1, force_logout_reason = ? WHERE id = ?",
                        (now_str, reason, session_id),
                    )
                session.clear()
                return jsonify({"status": "expired", "session_expired": True, "reason": reason})

            try:
                login_dt = datetime.strptime(str(row["login_time"]), "%Y-%m-%d %H:%M:%S")
                dur_mins = max(0.0, round((now_dt - login_dt).total_seconds() / 60.0, 1))
            except Exception:
                dur_mins = 0.0
            is_idle = bool(data.get("is_idle"))
            try:
                idle_delta_min = max(0.0, min(5.0, float(data.get("idle_delta_sec") or 0.0) / 60.0)) if is_idle else 0.0
            except Exception:
                idle_delta_min = 0.0
            prev_idle = float(row["idle_minutes"] or 0.0)
            new_idle = round(min(dur_mins, prev_idle + idle_delta_min), 1)
            new_active = round(max(0.0, dur_mins - new_idle), 1)
            conn.execute(
                "UPDATE login_sessions SET last_seen_at = ?, duration_minutes = ?, idle_minutes = ?, active_minutes = ? WHERE id = ?",
                (now_str, dur_mins, new_idle, new_active, session_id),
            )
            return jsonify({"status": "ok", "session_expired": False, "code_version": code_info["code_version"], "idle_minutes": new_idle, "active_minutes": new_active})
    except Exception:
        return jsonify({"status": "ok", "session_expired": False})


@login_bp.route("/api/admin/security_code", methods=["GET"])
def api_admin_get_security_code():
    role = str(session.get("user_role") or "").strip().lower()
    if role not in ("super_admin", "admin"):
        return jsonify({"status": "error", "message": "Admin / Super Admin access required!"}), 403
    init_db()
    with db_session() as conn:
        code_info = get_or_rotate_security_code(conn)
        exp_days = get_booking_link_expiry_days(conn)
        today_iso = datetime.now().strftime("%Y-%m-%d")
        active_rows = conn.execute(
            """
            SELECT id, user_role, user_name, login_id, login_time, last_seen_at,
                   duration_minutes, COALESCE(idle_minutes, 0) AS idle_minutes,
                   COALESCE(active_minutes, 0) AS active_minutes,
                   code_version, device_type, ip_address
            FROM login_sessions
            WHERE session_date = ?
              AND TRIM(COALESCE(logout_time, '')) = ''
              AND COALESCE(force_logged_out, 0) = 0
            ORDER BY id DESC
            LIMIT 100
            """,
            (today_iso,),
        ).fetchall()
        return jsonify({
            "status": "success",
            "code_info": code_info if role == "super_admin" else {"slot_key": code_info["slot_key"], "next_rotation_at": code_info["next_rotation_at"]},
            "booking_link_expiry_days": exp_days,
            "active_sessions": [dict(r) for r in active_rows],
        })


@login_bp.route("/api/admin/security_code/rotate", methods=["POST"])
def api_admin_rotate_security_code():
    role = str(session.get("user_role") or "").strip().lower()
    actor = str(session.get("user_name") or "Super Admin").strip()
    if role != "super_admin":
        return jsonify({"status": "error", "message": "Only Super Admin can rotate Security Code!"}), 403
    init_db()
    with db_session() as conn:
        code_info = get_or_rotate_security_code(conn, force_rotate=True, actor=actor)
    return jsonify({"status": "success", "code_info": code_info, "message": f"New Security Code {code_info['code_value']} activated! All active staff sessions will Save & Exit."})


@login_bp.route("/api/admin/session/force_logout", methods=["POST"])
def api_admin_force_logout_session():
    data = request.get_json(silent=True) or {}
    role = str(session.get("user_role") or "").strip().lower()
    sid = data.get("session_id")
    if role != "super_admin":
        return jsonify({"status": "error", "message": "Only Super Admin can force logout sessions!"}), 403
    if not sid:
        return jsonify({"status": "error", "message": "session_id required"}), 400
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    init_db()
    with db_session() as conn:
        conn.execute(
            """
            UPDATE login_sessions
            SET logout_time = ?, force_logged_out = 1, force_logout_reason = 'Logged out by Super Admin'
            WHERE id = ?
            """,
            (now_str, int(sid)),
        )
    return jsonify({"status": "success", "message": "User session terminated."})


@login_bp.route("/api/admin/booking_link_settings", methods=["POST"])
def api_admin_booking_link_settings():
    data = request.get_json(silent=True) or {}
    role = str(session.get("user_role") or "").strip().lower()
    actor = str(session.get("user_name") or role).strip()
    if role not in ("super_admin", "admin"):
        return jsonify({"status": "error", "message": "Admin / Super Admin access required!"}), 403
    try:
        days = max(1, min(90, int(data.get("booking_link_expiry_days") or 7)))
    except Exception:
        days = 7
    init_db()
    with db_session() as conn:
        set_portal_setting(conn, "booking_link_expiry_days", str(days), actor=actor)
    return jsonify({"status": "success", "booking_link_expiry_days": days, "message": f"Online Booking Link expiry updated to {days} days."})


@login_bp.route("/api/admin/login_sessions_report", methods=["GET"])
def api_login_sessions_report():
    """Super Admin daily login/logout & usage duration report (403 for all other roles)."""
    role = str(session.get("user_role") or "").strip().lower()
    if role != "super_admin":
        return jsonify({"status": "error", "message": "Super Admin access required!"}), 403

    target_date = str(request.args.get("date") or "").strip()
    date_mode = str(request.args.get("date_mode") or "today").strip().lower()
    if date_mode == "today" and not target_date:
        target_date = datetime.now().strftime("%Y-%m-%d")

    init_db()
    try:
        now_dt = datetime.now()
        with db_session() as conn:
            if date_mode == "all":
                rows = conn.execute("SELECT * FROM login_sessions ORDER BY id DESC LIMIT 300").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM login_sessions WHERE session_date = ? ORDER BY id DESC LIMIT 300",
                    (target_date,),
                ).fetchall()

            sessions = []
            user_totals = {}
            for r in rows:
                d = dict(r)
                l_in = str(d.get("login_time") or "")
                l_out = str(d.get("logout_time") or "").strip()
                last_seen = str(d.get("last_seen_at") or "").strip()
                dur = float(d.get("duration_minutes") or 0.0)
                if not l_out and l_in:
                    try:
                        st_dt = datetime.strptime(l_in, "%Y-%m-%d %H:%M:%S")
                        ref_dt = datetime.strptime(last_seen, "%Y-%m-%d %H:%M:%S") if last_seen else now_dt
                        if d.get("session_date") == now_dt.strftime("%Y-%m-%d"):
                            ref_dt = max(ref_dt, now_dt)
                        dur = max(dur, round((ref_dt - st_dt).total_seconds() / 60.0, 1))
                    except Exception:
                        pass
                d["duration_minutes"] = round(dur, 1)
                hrs = int(dur // 60)
                mins = int(round(dur % 60))
                d["duration_label"] = f"{hrs}h {mins}m" if hrs > 0 else f"{mins}m"
                d["status"] = "Checked Out" if l_out else "Active / Logged In"
                sessions.append(d)

                u_key = f"{d['user_role']}::{d['user_name'] or d['login_id']}"
                if u_key not in user_totals:
                    user_totals[u_key] = {
                        "user_role": d["user_role"],
                        "user_name": d["user_name"] or d["login_id"],
                        "session_count": 0,
                        "first_login": l_in,
                        "last_logout": l_out or "Active",
                        "total_minutes": 0.0,
                        "idle_minutes": 0.0,
                        "active_minutes": 0.0,
                    }
                ut = user_totals[u_key]
                ut["session_count"] += 1
                ut["total_minutes"] += dur
                idle_m = float(d.get("idle_minutes") or 0.0)
                act_m = max(0.0, dur - idle_m)
                ut["idle_minutes"] += idle_m
                ut["active_minutes"] += act_m
                if l_in and l_in < ut["first_login"]:
                    ut["first_login"] = l_in

            summary_list = []
            for ut in user_totals.values():
                tm = round(ut["total_minutes"], 1)
                im = round(ut["idle_minutes"], 1)
                am = round(max(0.0, tm - im), 1)
                hrs = int(tm // 60)
                mins = int(round(tm % 60))
                ut["total_minutes"] = tm
                ut["idle_minutes"] = im
                ut["active_minutes"] = am
                ut["total_duration_label"] = f"{hrs}h {mins}m" if hrs > 0 else f"{mins}m"
                ut["idle_duration_label"] = f"{int(im // 60)}h {int(round(im % 60))}m" if im >= 60 else f"{int(round(im))}m"
                ut["active_duration_label"] = f"{int(am // 60)}h {int(round(am % 60))}m" if am >= 60 else f"{int(round(am))}m"
                summary_list.append(ut)

        return jsonify({
            "status": "success",
            "date": target_date if date_mode != "all" else "ALL",
            "sessions": sessions,
            "user_summary": sorted(summary_list, key=lambda x: (-x["total_minutes"], x["user_name"].lower())),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


def _session_identity():
    return (
        str(session.get("user_role") or "").strip().lower(),
        str(session.get("user_name") or "").strip(),
        str(session.get("login_id") or "").strip(),
    )


def _is_self(sess_name, sess_login, role, user_key, login_id):
    sess_role = str(session.get("user_role") or "").strip().lower()
    req_role = str(role or "").strip().lower()
    if req_role in ("user",):
        req_role = "cce"
    if sess_role in ("user",):
        sess_role = "cce"
    if req_role and req_role != sess_role:
        return False
    keys = {k.lower() for k in (user_key, login_id) if k}
    if not keys:
        return sess_role == "super_admin" and req_role == "super_admin"
    return bool(keys & {k.lower() for k in (sess_name, sess_login) if k})


@login_bp.route("/api/user/profile/get", methods=["GET"])
def get_user_profile_api():
    role = str(request.args.get("role", "user")).strip()
    user_key = str(request.args.get("user_key", "")).strip()
    login_id = str(request.args.get("login_id", "")).strip()
    if not user_key and role.lower() != "super_admin":
        return jsonify({"status": "error", "message": "User identifier missing!"}), 400
    sess_role, sess_name, sess_login = _session_identity()
    if not _is_self(sess_name, sess_login, role, user_key, login_id) and role_rank(sess_role) < role_rank("admin"):
        return jsonify({"status": "error", "message": "You can only view your own profile."}), 403
    prof = dict(get_user_profile_record(role, user_key, login_id) or {})
    prof.pop("password", None)
    return jsonify({"status": "success", "data": prof})


@login_bp.route("/api/user/profile/save", methods=["POST"])
def save_user_profile_api():
    role = str(request.form.get("role", "user")).strip()
    user_key = str(request.form.get("user_key", "")).strip()
    login_id = str(request.form.get("login_id", "")).strip()
    name = str(request.form.get("name", "")).strip()
    personal_mobile = str(request.form.get("personal_mobile", "")).strip()
    address = str(request.form.get("address", "")).strip()
    dob = str(request.form.get("dob", "")).strip()
    email = str(request.form.get("email", "")).strip()
    marital_status = str(request.form.get("marital_status", "")).strip()
    photo_file = request.files.get("photo")

    if not user_key and role.lower() != "super_admin":
        return jsonify({"status": "error", "message": "User identifier missing!"}), 400
    sess_role, sess_name, sess_login = _session_identity()
    is_self = _is_self(sess_name, sess_login, role, user_key, login_id)
    if not is_self:
        if role_rank(sess_role) < role_rank("admin") or role_rank(role) > role_rank(sess_role):
            return jsonify({"status": "error", "message": "You can only edit your own profile."}), 403

    try:
        new_photo_url = None
        if photo_file and photo_file.filename:
            new_photo_url = save_user_photo_file(role, user_key or "superadmin", photo_file)

        saved = upsert_user_profile_record(
            role=role,
            identifier=user_key,
            name=name or user_key,
            personal_mobile=personal_mobile,
            address=address,
            dob=dob,
            email=email,
            marital_status=marital_status,
            photo_url=new_photo_url,
            login_id=login_id,
        )
        if isinstance(saved, dict):
            saved = {k: v for k, v in saved.items() if k != "password"}

        return jsonify({
            "status": "success",
            "message": "Profile updated successfully!",
            "data": saved,
        })
    except ValueError as ve:
        return jsonify({"status": "error", "message": str(ve)}), 404
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@login_bp.route("/api/user/change_own_password", methods=["POST"])
def change_own_password():
    """Change the password of the *logged-in* user only. The current password is mandatory."""
    data = request.get_json() or {}
    role, sess_name, sess_login = _session_identity()
    old_password = str(data.get("old_password", "")).strip()
    new_password = str(data.get("new_password", "")).strip()
    new_login_id = str(data.get("login_id", "")).strip()

    if not role or not new_password or not old_password:
        return jsonify({"status": "error", "message": "Current Password and New Password are required!"}), 400
    if len(new_password) < 6:
        return jsonify({"status": "error", "message": "New password must be at least 6 characters."}), 400

    try:
        table_name = ROLE_TABLE_MAP.get(role)
        if not table_name:
            return jsonify({"status": "error", "message": "Invalid role!"}), 400

        init_db()
        with db_session() as conn:
            row = _find_user_row(conn, table_name, sess_name, sess_login)
            if not row:
                return jsonify({"status": "error", "message": "User not found!"}), 404
            if not verify_password(row["password"], old_password):
                return jsonify({"status": "error", "message": "Current password is incorrect!"}), 400
            if role == "super_admin" and new_login_id:
                conn.execute(
                    f"UPDATE {table_name} SET password = ?, login_id = ?, updated_at = ? WHERE id = ?",
                    (hash_password(new_password), new_login_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), row["id"]),
                )
                session["login_id"] = new_login_id
            else:
                conn.execute(
                    f"UPDATE {table_name} SET password = ? WHERE id = ?",
                    (hash_password(new_password), row["id"]),
                )
        return jsonify({"status": "success", "message": f"Password updated for '{row['name']}'!"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@login_bp.route("/api/super_admin/get", methods=["GET"])
def get_super_admin():
    try:
        sa = get_super_admin_profile()
        # Several super admins can exist: answer with the logged-in one, not simply the first row.
        if session.get("login_id"):
            with db_session() as conn:
                me = super_admin_row_by_login(conn, session.get("login_id"))
            if me:
                sa = {"name": str(me["name"] or "").strip(), "login_id": str(me["login_id"] or "").strip(),
                      "personal_mobile": str(me["personal_mobile"] or "").strip()}
        return jsonify({
            "status": "success",
            "data": {
                "name": sa["name"],
                "login_id": sa["login_id"],
                "password": "",
                "whatsapp_number": sa.get("personal_mobile") or SUPER_ADMIN_WHATSAPP,
            },
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@login_bp.route("/api/super_admin/update", methods=["POST"])
def update_super_admin():
    data = request.get_json() or {}
    name = str(data.get("name", "")).strip()
    login_id = str(data.get("login_id", "")).strip()
    password = str(data.get("password", "")).strip()

    if not name or not login_id:
        return jsonify({"status": "error", "message": "Name and Login ID are required!"}), 400

    try:
        if password:
            overwrite_super_admin_profile(name, login_id, password)
        else:
            init_db()
            with db_session() as conn:
                row = super_admin_row_by_login(conn, session.get("login_id"))
                if row:
                    conn.execute(
                        "UPDATE super_admin SET name = ?, login_id = ?, updated_at = ? WHERE id = ?",
                        (name, login_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), row["id"]),
                    )
        session["login_id"] = login_id
        return jsonify({
            "status": "success",
            "message": "Super Admin profile & password updated successfully!",
            "data": {"name": name, "login_id": login_id},
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
