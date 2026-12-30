import gzip
import hashlib
import os
import re
import secrets
import threading
import time
from datetime import timedelta

# The portal works in India time (8 AM / 8 PM security codes, "today" lists, timestamps).
# Cloud servers run on UTC, so pin the process clock to IST before anything reads it.
os.environ["TZ"] = os.environ.get("TVS_TZ", "IST-5:30")  # POSIX form: needs no zoneinfo files; India has no DST
if hasattr(time, "tzset"):
    time.tzset()

from flask import Flask, g, jsonify, redirect, render_template, request, session
from werkzeug.middleware.proxy_fix import ProxyFix

from paths import writable_dir
from security import customer_link_sig, role_rank, verify_customer_link_sig
from upload import upload_bp
from master import master_bp
from followup import followup_bp
from allocation import allocation_bp
from calling import calling_bp
from callback import callback_bp
from login import login_bp
from complaint import complaint_bp
from pickup_drop import pickup_drop_bp
from technician_otp import tech_otp_bp
from md_dashboard import md_dashboard_bp
from call_register_audit import call_register_audit_bp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, static_folder=os.path.join(BASE_DIR, 'public', 'static'), static_url_path='/static')
if os.environ.get("TRUST_PROXY", "").strip() == "1":
    # Behind exactly one reverse proxy / tunnel: trust its X-Forwarded-* headers.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

UPLOAD_FOLDER = writable_dir('uploads')
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = int(os.environ.get('MAX_UPLOAD_MB', '64')) * 1024 * 1024
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 3600


def _load_or_create_secret_key():
    env_k = os.environ.get('SECRET_KEY', '').strip()
    if env_k:
        return env_k
    if os.environ.get('VERCEL'):
        raise RuntimeError('SECRET_KEY environment variable must be set on Vercel')
    sql_dir = os.path.join(BASE_DIR, 'sql_data')
    os.makedirs(sql_dir, exist_ok=True)
    key_path = os.path.join(sql_dir, '.secret_key')
    if os.path.isfile(key_path):
        try:
            with open(key_path, 'r', encoding='utf-8') as f:
                k = f.read().strip()
            if len(k) >= 32:
                return k
        except OSError:
            pass
    new_k = secrets.token_hex(32)
    try:
        with open(key_path, 'w', encoding='utf-8') as f:
            f.write(new_k)
    except OSError:
        pass
    return new_k


app.config['SECRET_KEY'] = _load_or_create_secret_key()
app.jinja_env.globals['link_sig'] = customer_link_sig


def _compute_bp_asset_ver():
    bp_path = os.path.join(BASE_DIR, 'public', 'static', 'broadcast_popup.js')
    try:
        with open(bp_path, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()[:10]
    except OSError:
        return '1'


_BP_ASSET_VER = _compute_bp_asset_ver()


@app.context_processor
def inject_static_versions():
    from db import USE_POSTGRES, get_all_dealerships, get_dealer_branding, init_db, is_dealer_allowed, parse_allowed_dealers
    sess_role = str(session.get('user_role') or '').lower()
    is_vo = str(session.get('access_mode') or 'editable').strip().lower() == 'view_only'
    allowed_dlrs = parse_allowed_dealers(session.get('allowed_dealers'))
    try:
        if not USE_POSTGRES:
            init_db()
        active_dlr = get_dealer_branding()
        if sess_role in ('super_admin', 'admin'):
            all_d = get_all_dealerships(active_only=True)
            dlr_list = [d for d in all_d if is_dealer_allowed(d.get('dealer_code'), allowed_dlrs)]
            if sess_role == 'admin' and len(dlr_list) <= 1 and 'ALL' not in allowed_dlrs:
                dlr_list = dlr_list
        else:
            dlr_list = []
    except Exception:
        active_dlr = {
            'dealer_code': 'SMM', 'showroom_name': 'Shri Murugesan Motor LLP',
            'location_name': 'Theni', 'display_name': 'Shri Murugesan Motor LLP - Theni',
            'company_name_tamil': 'ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி', 'address': 'Theni',
            'official_phone': '9976260177', 'branches': [],
            'sunday_working_mode': 'half_day', 'sunday_appt_start': '09:00',
            'sunday_appt_end': '12:00', 'sunday_workshop_end': '14:00',
            'sunday_pd_allowed': 0,
        }
        dlr_list = []
    return {
        'bp_ver': _BP_ASSET_VER,
        'active_dealer': active_dlr,
        'all_dealerships': dlr_list,
        'is_view_only': is_vo,
        'allowed_dealers': allowed_dlrs,
    }
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('SESSION_COOKIE_SECURE', '').strip() == '1'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=int(os.environ.get('SESSION_HOURS', '14')))

_PUBLIC_API_PATHS = {
    '/api/login',
    '/api/logout',
    '/api/dealerships/public',
    '/api/session/heartbeat',
    '/api/technician_otp/verify',
    '/api/pickup_drop/calculate_charge',
    '/api/pickup_drop/booked_slots',
    '/api/locations/search',
}

# Pages only staff may open (they show customer data).
_STAFF_PAGE_PREFIXES = ('/dashboard', '/user_access', '/guide', '/followup_dashboard', '/calling/', '/callback/', '/complaint/', '/pickup_drop/')
# Customer / technician facing pages: need a signed link (?s=...) unless a staff member is logged in.
_SIGNED_PAGE_RE = re.compile(r'^/(revised_booking|tech_otp|tech_duty|booking)/(\d+)/?$')

# Minimum role per API path (exact path or prefix ending in '/'). Checked in order; first match wins.
_ROUTE_MIN_ROLE = [
    ('/api/super_admin/', 'super_admin'),
    ('/api/super_admin_users/', 'super_admin'),
    ('/api/admin/user_permissions', 'super_admin'),
    ('/user_access', 'super_admin'),
    ('/api/admin_user/save', 'super_admin'),
    ('/api/admin_user/delete', 'super_admin'),
    ('/api/admin/self_check/', 'uploader'),
    ('/api/admin/', 'admin'),
    ('/api/admin_user/', 'admin'),
    ('/api/user/reset_password', 'admin'),
    ('/api/uploader_user/', 'admin'),
    ('/api/cce/save', 'admin'),
    ('/api/cce/delete', 'admin'),
    ('/api/cce/reshuffle', 'admin'),
    ('/api/cce/reshuffle_sources', 'admin'),
    ('/api/advisor/save', 'admin'),
    ('/api/advisor/delete', 'admin'),
    ('/api/technician/save', 'admin'),
    ('/api/technician/delete', 'admin'),
    ('/api/technician/resolve_match', 'admin'),
    ('/api/technician/pending_matches', 'admin'),
    ('/api/pd_charge/save', 'admin'),
    ('/api/service_schedule_master/save', 'admin'),
    ('/api/service_schedule_master/delete', 'admin'),
    ('/api/amc/master/save', 'admin'),
    ('/api/staff_branch_history/save', 'admin'),
    ('/api/staff_branch_history/delete', 'admin'),
    ('/api/templates/save', 'admin'),
    ('/api/templates/delete', 'admin'),
    ('/api/broadcast/send', 'admin'),
    ('/api/error_report/delete', 'admin'),
    ('/api/error_report/list', 'admin'),
    ('/api/security_audit_logs', 'admin'),
    ('/api/call_register_audit/', 'admin'),
    ('/call_register_audit', 'admin'),
    ('/api/upload_excel', 'uploader'),
    ('/api/upload_smart', 'uploader'),
    ('/api/upload_service_vehicles', 'uploader'),
    ('/api/upload/', 'uploader'),
    ('/api/allocate_cce', 'uploader'),
    ('/api/allocation/summary', 'uploader'),
    ('/api/sync_service_done', 'uploader'),
    ('/api/followup/sync_30d_return', 'uploader'),
    ('/api/followup/sync_3m_due', 'uploader'),
]

# Request fields in which the browser states "who I am". They may never claim more than the session.
_ROLE_CLAIM_FIELDS = ('role', 'user_role', 'actor_role', 'uploader_role', 'reporter_role', 'requester_role')


def _required_role(path):
    for prefix, role in _ROUTE_MIN_ROLE:
        if path == prefix or (prefix.endswith('/') and path.startswith(prefix)):
            return role
    return None


def _norm_role(r):
    r = str(r or '').strip().lower().replace(' ', '_')
    if r == 'superadmin':
        return 'super_admin'
    return 'cce' if r == 'user' else r


def _claimed_roles():
    claims = []
    hdr = request.headers.get('X-User-Role')
    if hdr:
        claims.append(hdr)
    for src in (request.args, request.form):
        for k in _ROLE_CLAIM_FIELDS:
            v = src.get(k)
            if v:
                claims.append(v)
    if request.is_json:
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            for k in _ROLE_CLAIM_FIELDS:
                v = body.get(k)
                if isinstance(v, str) and v:
                    claims.append(v)
    return [_norm_role(c) for c in claims if _norm_role(c) in _KNOWN_ROLES]


_KNOWN_ROLES = {'super_admin', 'admin', 'uploader', 'cce', 'advisor', 'technician'}


def _role_claim_allowed(sess_role, claimed):
    if role_rank(sess_role) >= role_rank('admin'):
        return role_rank(claimed) <= role_rank(sess_role)
    return claimed == sess_role


# --- server-side session revocation (force logout / security-code rotation) ---
_SESSION_CHECK_CACHE = {}
_SESSION_CHECK_LOCK = threading.Lock()
_SESSION_CHECK_TTL = 20.0


def _login_session_is_valid(session_id, sess_role):
    if not session_id:
        return True
    now = time.time()
    with _SESSION_CHECK_LOCK:
        hit = _SESSION_CHECK_CACHE.get(session_id)
        if hit and now - hit[0] < _SESSION_CHECK_TTL:
            return hit[1]
    from db import db_session, get_or_rotate_security_code, init_db

    valid = True
    try:
        init_db()
        with db_session() as conn:
            row = conn.execute(
                "SELECT logout_time, force_logged_out, code_version FROM login_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is not None:
                if int(row['force_logged_out'] or 0) == 1 or str(row['logout_time'] or '').strip():
                    valid = False
                elif sess_role != 'super_admin':
                    code_info = get_or_rotate_security_code(conn)
                    if int(row['code_version'] or 0) != int(code_info['code_version']):
                        valid = False
    except Exception:
        valid = True  # fail open on DB hiccups; auth itself is still enforced by the session
    with _SESSION_CHECK_LOCK:
        if len(_SESSION_CHECK_CACHE) > 5000:
            _SESSION_CHECK_CACHE.clear()
        _SESSION_CHECK_CACHE[session_id] = (now, valid)
    return valid


def _log_tamper(sess_role, claimed):
    try:
        from db import log_security_tamper

        log_security_tamper(
            str(session.get('user_name') or ''),
            sess_role,
            claimed,
            request.path,
            ip_address=str(request.remote_addr or ''),
            details='Request claimed a role above the logged-in session',
        )
    except Exception:
        pass


_MARKUP_CHARS = re.compile(r'[<>"`]')


def _has_markup(values):
    return any(_MARKUP_CHARS.search(str(v or '')) for v in values)


@app.before_request
def enforce_access_policy():
    path = request.path or '/'
    sess_role = _norm_role(session.get('user_role'))

    if sess_role and path not in ('/api/login', '/api/logout'):
        if not _login_session_is_valid(session.get('session_id'), sess_role):
            session.clear()
            if path.startswith('/api/'):
                return jsonify({'status': 'error', 'session_expired': True,
                                'message': 'Your session has ended. Please login again.'}), 401
            return redirect('/')

    if not path.startswith('/api/'):
        if path.startswith(_STAFF_PAGE_PREFIXES) and not sess_role:
            return redirect('/')
        m = _SIGNED_PAGE_RE.match(path)
        if m and not sess_role:
            try:
                from db import normalize_dealer_code, raw_db_session
                with raw_db_session() as rconn:
                    cr_dc = rconn.execute("SELECT dealer_code FROM customers WHERE id = ?", (int(m.group(2)),)).fetchone()
                    if cr_dc and cr_dc["dealer_code"]:
                        g.active_dealer_code = normalize_dealer_code(cr_dc["dealer_code"])
            except Exception:
                pass
        if m and not sess_role:
            has_booking_token = m.group(1) == 'booking' and (request.args.get('t') or request.form.get('token'))
            if m.group(1) == 'tech_duty':
                from db import db_session, init_db, verify_pd_duty_link
                init_db()
                with db_session() as conn_td:
                    ok_td, msg_td = verify_pd_duty_link(conn_td, m.group(2), request.args.get('s'))
                if not ok_td:
                    return (msg_td or "This Duty Card link is invalid or has been cancelled/superseded.", 403)
            elif not has_booking_token and not verify_customer_link_sig(m.group(2), request.args.get('s')):
                return ("This link is invalid or has expired. Please contact the service centre for a new link.", 403)
        if m and request.method == 'POST' and _has_markup(request.form.values()):
            # Public form text is later shown inside staff pages (innerHTML) - block script injection.
            return ("Please remove the characters < > \" ` from the form and try again.", 400)
        return None

    if path in _PUBLIC_API_PATHS or path.startswith('/api/public/'):
        if not sess_role and request.is_json:
            body = request.get_json(silent=True)
            if isinstance(body, dict) and _has_markup(v for v in body.values() if isinstance(v, str)):
                return jsonify({'status': 'error', 'message': 'Invalid characters in request.'}), 400
        return None
    if not sess_role:
        return jsonify({'status': 'error', 'message': 'Authentication required. Please login.'}), 401

    # Strict server-side Read-Only (View-Only / MD) enforcement:
    # Allows ALL GET reads/exports + safe read-only POSTs + location switch + own password change.
    # Blocks EVERY mutating POST/PUT/PATCH/DELETE with 403.
    if str(session.get('access_mode') or '').strip().lower() == 'view_only' and request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        _vo_allow_exact = {
            '/api/login',
            '/api/logout',
            '/api/session/heartbeat',
            '/api/master/switch_dealership',
            '/api/user/change_own_password',
            '/api/pickup_drop/booked_slots',
            '/api/scheduling/validate_slot',
            '/api/dms_verify',
            '/api/followup/overdue_appt_audit',
            '/api/amc/expired_discount_audit',
            '/api/followup/search',
            '/api/followup/history',
        }
        _vo_allow_prefixes = (
            '/api/reports/',
            '/api/md_dashboard/',
        )
        _is_vo_ok = (
            path in _vo_allow_exact
            or path.endswith('/export')
            or any(path.startswith(px) for px in _vo_allow_prefixes)
        )
        if not _is_vo_ok:
            return jsonify({
                'status': 'error',
                'read_only': True,
                'message': '👁️ View-Only Account (Read-Only): பார்க்கவும், டவுன்லோட் செய்யவும், உங்கள் பாஸ்வேர்ட் மாற்றவும் மட்டுமே அனுமதி உண்டு — சேவ்/எடிட் செய்ய முடியாது!',
            }), 403

    need = _required_role(path)
    if path.startswith('/api/reports/') and path != '/api/reports/advisor_stock_details':
        try:
            from db import db_session, get_effective_user_permissions
            with db_session() as conn_r:
                sess_uname = str(session.get('user_name') or '').strip()
                sess_lid = str(session.get('login_id') or '').strip()
                eff_r, is_cust_r = get_effective_user_permissions(conn_r, sess_role, sess_uname)
                if not is_cust_r and sess_lid and sess_lid.lower() != sess_uname.lower():
                    eff_lid, is_cust_lid = get_effective_user_permissions(conn_r, sess_role, sess_lid)
                    if is_cust_lid:
                        eff_r, is_cust_r = eff_lid, True
                if is_cust_r:
                    if not eff_r.get('reports', False):
                        return jsonify({'status': 'error', 'message': 'Business Reports access is disabled for your user account.'}), 403
                elif sess_role == 'advisor':
                    return jsonify({'status': 'error', 'message': 'You do not have permission for Business Reports.'}), 403
        except Exception:
            if sess_role == 'advisor':
                return jsonify({'status': 'error', 'message': 'You do not have permission for Business Reports.'}), 403

    if need and role_rank(sess_role) < role_rank(need):
        perm_key = None
        if path in ('/api/upload_excel', '/api/upload_smart', '/api/upload_service_vehicles', '/api/allocate_cce', '/api/allocation/summary', '/api/sync_service_done') or path.startswith('/api/upload/'):
            perm_key = 'master_uploading'
        elif path.startswith('/api/admin/self_check/'):
            perm_key = 'self_check'
        elif path.startswith('/api/cce/') or path.startswith('/api/advisor/') or path.startswith('/api/technician/'):
            perm_key = 'staff_entry'
        elif path.startswith('/api/reports/'):
            perm_key = 'reports'
        allowed_override = False
        if perm_key:
            try:
                from db import db_session, user_has_feature_perm
                with db_session() as conn_p:
                    sess_uname = str(session.get('user_name') or '').strip()
                    sess_lid = str(session.get('login_id') or '').strip()
                    allowed_override = user_has_feature_perm(conn_p, sess_role, sess_uname, perm_key)
                    if not allowed_override and sess_lid and sess_lid.lower() != sess_uname.lower():
                        allowed_override = user_has_feature_perm(conn_p, sess_role, sess_lid, perm_key)
            except Exception:
                allowed_override = False
        if not allowed_override:
            return jsonify({'status': 'error', 'message': 'You do not have permission for this action.'}), 403

    for claimed in _claimed_roles():
        if not _role_claim_allowed(sess_role, claimed):
            _log_tamper(sess_role, claimed)
            return jsonify({'status': 'error', 'message': 'Role mismatch with your login session.'}), 403

    if path.endswith('/export') or path == '/api/reports/zero_short_export':
        has_rpt_perm = sess_role in ('super_admin', 'admin', 'uploader')
        if not has_rpt_perm:
            try:
                from db import db_session, get_effective_user_permissions
                with db_session() as conn_e:
                    sess_uname = str(session.get('user_name') or '').strip()
                    sess_lid = str(session.get('login_id') or '').strip()
                    eff_e, is_cust_e = get_effective_user_permissions(conn_e, sess_role, sess_uname)
                    if not is_cust_e and sess_lid and sess_lid.lower() != sess_uname.lower():
                        eff_e2, is_cust_e2 = get_effective_user_permissions(conn_e, sess_role, sess_lid)
                        if is_cust_e2:
                            eff_e, is_cust_e = eff_e2, True
                    has_rpt_perm = bool(is_cust_e and eff_e.get('reports', False))
            except Exception:
                has_rpt_perm = False
        if not has_rpt_perm:
            return jsonify({'status': 'error', 'message': 'Export restricted to authorized Reports users / Admin.'}), 403
    return None


@app.after_request
def security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    if request.path.startswith('/api/'):
        response.headers.setdefault('Cache-Control', 'no-store')
    return response


@app.after_request
def compress_response(response):
    if (
        response.status_code < 200
        or response.status_code >= 300
        or response.direct_passthrough
        or "Content-Encoding" in response.headers
        or "gzip" not in request.headers.get("Accept-Encoding", "").lower()
    ):
        return response
    ctype = (response.content_type or "").lower()
    if not any(t in ctype for t in ("application/json", "text/html", "text/css", "javascript")):
        return response
    raw = response.get_data()
    if len(raw) < 1024:
        return response
    gz = gzip.compress(raw, compresslevel=1)
    response.set_data(gz)
    response.headers["Content-Encoding"] = "gzip"
    response.headers["Content-Length"] = str(len(gz))
    response.headers["Vary"] = "Accept-Encoding"
    return response

# Showroom & Branch Locations (Rathinam Nagar Main Showroom & Palanichettipatti Branch)
app.config['SHOWROOM_LOCATIONS'] = {
    "Rathinam Nagar": {
        "name": "Rathinam Nagar (Main Showroom)",
        "maps_link": "https://goo.gl/maps/ZAG4BBywhDhNkeR49?g_st=ac",
        "lat": 10.038379,
        "lng": 77.486997
    },
    "Palanichettipatti": {
        "name": "Palanichettipatti Branch",
        "maps_link": "https://maps.app.goo.gl/Bfnq59AJ6hxp7h4q8?g_st=aw",
        "lat": 9.996576,
        "lng": 77.464349
    }
}

# Register Blueprints
app.register_blueprint(upload_bp)
app.register_blueprint(master_bp)
app.register_blueprint(followup_bp)
app.register_blueprint(allocation_bp)
app.register_blueprint(calling_bp)
app.register_blueprint(callback_bp)
app.register_blueprint(login_bp)
app.register_blueprint(complaint_bp)
app.register_blueprint(pickup_drop_bp)
app.register_blueprint(tech_otp_bp)
app.register_blueprint(md_dashboard_bp)
app.register_blueprint(call_register_audit_bp)


def get_authenticated_home_redirect():
    """Return dashboard redirect if the current Flask session is still active and valid."""
    sess_role = _norm_role(session.get('user_role'))
    if not sess_role:
        return None
    if not _login_session_is_valid(session.get('session_id'), sess_role):
        session.clear()
        return None
    if sess_role == 'super_admin':
        return redirect('/dashboard')
    if sess_role == 'uploader' and not session.get('allow_followup_dashboard'):
        return redirect('/dashboard')
    return redirect('/followup_dashboard')


@app.route('/api/public/ping_db')
def api_public_ping_db():
    import time as _t
    out = {'ok': False}
    t0 = _t.monotonic()
    try:
        from db import USE_POSTGRES, raw_db_session
        out['use_postgres'] = bool(USE_POSTGRES)
        with raw_db_session() as conn:
            t1 = _t.monotonic()
            out['connect_ms'] = round((t1 - t0) * 1000, 1)
            conn.execute('SELECT 1').fetchone()
            t2 = _t.monotonic()
            out['select1_ms'] = round((t2 - t1) * 1000, 1)
            dc = conn.execute('SELECT COUNT(*) AS c FROM dealerships').fetchone()
            out['dealerships_count'] = int(dc['c'] if dc else 0)
            t3 = _t.monotonic()
            out['dealerships_ms'] = round((t3 - t2) * 1000, 1)
            if USE_POSTGRES:
                try:
                    rows = conn.execute(
                        "SELECT COALESCE(state, 'unknown') AS st, COALESCE(wait_event_type, '') AS wt, COUNT(*) AS c "
                        "FROM pg_stat_activity WHERE datname = current_database() GROUP BY 1, 2"
                    ).fetchall()
                    out['pg_activity'] = [{'state': r['st'], 'wait': r['wt'], 'count': int(r['c'])} for r in rows]
                    act_rows = conn.execute(
                        "SELECT ROUND(EXTRACT(EPOCH FROM (now() - query_start))::numeric, 1) AS secs, "
                        "COALESCE(wait_event_type, '') AS wt, LEFT(REGEXP_REPLACE(query, '\\s+', ' ', 'g'), 140) AS q "
                        "FROM pg_stat_activity WHERE datname = current_database() AND state = 'active' "
                        "AND pid <> pg_backend_pid() ORDER BY query_start ASC LIMIT 8"
                    ).fetchall()
                    out['top_active'] = [{'secs': float(r['secs'] or 0), 'wait': r['wt'], 'q': r['q']} for r in act_rows]
                except Exception as _pe:
                    out['pg_activity_err'] = str(_pe)[:160]
                try:
                    cols = conn.execute(
                        "SELECT column_name FROM information_schema.columns WHERE table_name = 'service_vehicles' "
                        "AND column_name IN ('service_bay', 'spares_net', 'bill_items_json')"
                    ).fetchall()
                    out['sv_new_cols'] = [r['column_name'] for r in cols]
                except Exception as _ce:
                    out['sv_cols_err'] = str(_ce)[:160]
                try:
                    ym = conn.execute(
                        "SELECT dealer_code, COUNT(*) AS c FROM service_vehicles GROUP BY dealer_code"
                    ).fetchall()
                    out['sv_by_dealer'] = [{'dealer': r['dealer_code'], 'count': int(r['c'])} for r in ym]
                except Exception as _ye:
                    out['sv_dealer_err'] = str(_ye)[:160]
                staff_counts = {}
                for _stbl in ('cces', 'advisors', 'technicians', 'admins', 'uploaders'):
                    try:
                        _sr = conn.execute(f"SELECT dealer_code, COUNT(*) AS c FROM {_stbl} GROUP BY dealer_code ORDER BY dealer_code").fetchall()
                        staff_counts[_stbl] = [{'dealer': r['dealer_code'], 'count': int(r['c'])} for r in _sr]
                    except Exception as _se:
                        staff_counts[_stbl] = str(_se)[:80]
                out['staff_by_dealer'] = staff_counts
                try:
                    ov = conn.execute(
                        "SELECT COUNT(*) AS c FROM cces a JOIN cces b ON LOWER(TRIM(a.name)) = LOWER(TRIM(b.name)) "
                        "WHERE a.dealer_code = 'SMM' AND b.dealer_code = 'BMPL_SVKS'"
                    ).fetchone()
                    out['cce_smm_svks_overlap'] = int(ov['c'] if ov else 0)
                    ov_adv = conn.execute(
                        "SELECT COUNT(*) AS c FROM advisors a JOIN advisors b ON LOWER(TRIM(a.name)) = LOWER(TRIM(b.name)) "
                        "WHERE a.dealer_code = 'SMM' AND b.dealer_code = 'BMPL_SVKS'"
                    ).fetchone()
                    out['adv_smm_svks_overlap'] = int(ov_adv['c'] if ov_adv else 0)
                    ov_tech = conn.execute(
                        "SELECT COUNT(*) AS c FROM technicians a JOIN technicians b ON LOWER(TRIM(a.name)) = LOWER(TRIM(b.name)) "
                        "WHERE a.dealer_code = 'SMM' AND b.dealer_code = 'BMPL_SVKS'"
                    ).fetchone()
                    out['tech_smm_svks_overlap'] = int(ov_tech['c'] if ov_tech else 0)
                except Exception as _oe:
                    out['overlap_err'] = str(_oe)[:160]
        out['total_ms'] = round((_t.monotonic() - t0) * 1000, 1)
        out['ok'] = True
    except Exception as e:
        out['error'] = f'{type(e).__name__}: {str(e)[:400]}'
        out['total_ms'] = round((_t.monotonic() - t0) * 1000, 1)
    return jsonify(out)


@app.route('/')
def index():
    redir = get_authenticated_home_redirect()
    if redir is not None:
        return redir
    from db import USE_POSTGRES, init_db, get_all_dealerships
    if not USE_POSTGRES:
        init_db()
    dealerships = get_all_dealerships(active_only=True)
    return render_template('login.html', dealerships=dealerships)


@app.route('/dashboard')
def dashboard():
    sess_role = _norm_role(session.get('user_role'))
    sess_name = str(session.get('user_name') or '').strip()
    if sess_role not in ('super_admin', 'admin', 'uploader'):
        from db import db_session, user_has_feature_perm
        allowed = False
        try:
            with db_session() as conn:
                allowed = user_has_feature_perm(conn, sess_role, sess_name, 'master_uploading') or user_has_feature_perm(conn, sess_role, sess_name, 'staff_entry')
        except Exception:
            allowed = False
        if not allowed:
            return ("Access restricted. Contact Super Admin for Upload / Master Dashboard access.", 403)
    return render_template('dashboard.html')


if __name__ == '__main__':
    # Development server only. For production use:  python serve.py
    app.run(host='127.0.0.1', port=int(os.environ.get('PORT', '5000')), debug=(os.environ.get('FLASK_DEBUG') == '1'))