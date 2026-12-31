from functools import lru_cache
import json
import math
import os
import random
import re
import secrets
import sqlite3
import threading
import weakref
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen

from security import customer_link_sig

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IST_TZ = timezone(timedelta(hours=5, minutes=30))


def now_ist():
    """Return current naive datetime in IST (UTC+05:30), safe on UTC serverless hosts."""
    return datetime.now(IST_TZ).replace(tzinfo=None)


def now_ist_str():
    """Return current IST timestamp formatted as YYYY-MM-DD HH:MM:SS."""
    return now_ist().strftime("%Y-%m-%d %H:%M:%S")


def today_ist_date():
    """Return today's date in IST."""
    return now_ist().date()


def _load_dotenv(path):
    """Minimal .env loader (KEY=VALUE lines); real environment variables take precedence."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


_load_dotenv(os.path.join(BASE_DIR, ".env"))

SQL_DATA_DIR = os.path.join(BASE_DIR, "sql_data")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))
DB_PATH = DATABASE_URL if USE_POSTGRES else os.environ.get("TVS_DB_PATH", os.path.join(SQL_DATA_DIR, "tvs_followup.db"))
SUPER_ADMIN_WHATSAPP = "9842610910"

DEFAULT_PD_SLABS = [
    {
        "vehicle_condition": "Running Condition",
        "base_max_km": 5.0,
        "base_charge": 0.0,
        "mid_max_km": 15.0,
        "mid_per_km": 10.0,
        "high_per_km": 15.0,
    },
    {
        "vehicle_condition": "Not in Running Condition",
        "base_max_km": 5.0,
        "base_charge": 150.0,
        "mid_max_km": 15.0,
        "mid_per_km": 15.0,
        "high_per_km": 20.0,
    },
]

NON_IMMEDIATE_SERVICE_TYPES = {
    "psf",
    "rework",
    "re-work",
    "re work",
    "running repair",
    "running rep",
    "r repair",
    "r/repair",
    "r-repair",
    "r.repair",
    "accident work",
}

BLOCKED_STATUS_TOKENS = (
    "blacklisted",
    "wrong number",
    "wrong no",
    "vehicle sold",
    "permanently out",
    "out of station",
    "not available",
    "shifted",
    "theft",
    "stolen",
)


def ensure_sql_data_dir():
    """Ensure the sql_data directory exists."""
    if USE_POSTGRES:
        return
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)


def get_connection():
    """Supabase/Postgres connection when DATABASE_URL is set, else a configured SQLite connection."""
    if USE_POSTGRES:
        from pg_compat import get_pg_connection

        return get_pg_connection(DATABASE_URL, max_size=int(os.environ.get("DB_POOL_SIZE", "4" if os.environ.get("VERCEL") else "6")))
    ensure_sql_data_dir()
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA cache_size=-64000;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=10000;")
    return conn


DEFAULT_DEALER_CODE = "SMM"

TENANT_TABLES = frozenset({
    "admins", "uploaders", "cces", "advisors", "technicians",
    "pd_charge_slabs", "allocation_selections", "customers",
    "service_vehicles", "pickup_drop", "saved_locations",
    "sync_logs", "followup_activity_logs", "upload_batches",
    "login_sessions", "error_reports", "portal_messages",
    "call_button_clicks", "card_open_events", "dismissed_notifications",
    "user_feature_permissions", "pd_staff_leaves", "staff_branch_history",
    "blacklisted_reentry_audit", "psf_cards", "pd_daily_exclusions",
    "upload_rejected_records", "portal_broadcasts", "portal_broadcast_acks",
    "portal_guide_acks", "technician_match_queue", "vehicle_sales",
    "transfer_requests", "service_schedule_master", "security_audit_logs",
    "message_templates", "vehicle_free_service_overrides", "portal_settings",
    "booking_links", "cce_overtake_alerts", "misuse_audit_logs",
    "customer_phone_statuses", "wrong_numbers_registry", "phone_audit_history",
    "amc_service_master", "amc_contracts", "psf_refollowup_logs", "psf_activity_logs",
    "call_register_audits",
})

_TENANT_BYPASS_LOCAL = threading.local()


def normalize_dealer_code(raw_dc):
    dc = re.sub(r"[^A-Za-z0-9_-]+", "", str(raw_dc or "").strip()).upper()
    return dc[:24] if dc else DEFAULT_DEALER_CODE


def get_active_dealer_code():
    """Resolve active dealership code for the current request/context."""
    if getattr(_TENANT_BYPASS_LOCAL, "bypass", False):
        return "__RAW__"
    try:
        from flask import g, has_request_context, session
        if has_request_context():
            g_dc = getattr(g, "active_dealer_code", "")
            if g_dc:
                return normalize_dealer_code(g_dc)
            s_dc = session.get("dealer_code")
            if s_dc:
                return normalize_dealer_code(s_dc)
    except Exception:
        pass
    return DEFAULT_DEALER_CODE


@contextmanager
def raw_db_session():
    """Unscoped transactional DB session for global tables (dealerships, super_admin, init_db)."""
    prev = getattr(_TENANT_BYPASS_LOCAL, "bypass", False)
    _TENANT_BYPASS_LOCAL.bypass = True
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _TENANT_BYPASS_LOCAL.bypass = prev
        conn.close()


def _scope_sql_with_dealer_code(sql, dealer_code):
    """Automatically enforce dealer_code isolation on tenant tables when not already scoped."""
    if not dealer_code or dealer_code == "__RAW__":
        return sql
    s = str(sql or "").strip()
    if not s:
        return sql
    low = s.lower()
    if "dealer_code" in low or "pragma " in low or low.startswith(("create ", "alter ", "drop ", "begin", "commit", "rollback")):
        return sql

    # 1) INSERT INTO <table> (...) VALUES (...)
    m_ins = re.match(r"^(INSERT(?:\s+OR\s+\w+)?\s+INTO\s+)([a-zA-Z_][a-zA-Z0-9_]*)(\s*\(([^)]+)\)\s*VALUES\s*\()", s, flags=re.I | re.S)
    if m_ins:
        tbl = m_ins.group(2).lower()
        if tbl in TENANT_TABLES:
            cols_part = m_ins.group(4)
            if "dealer_code" not in cols_part.lower():
                prefix = m_ins.group(1) + m_ins.group(2) + f" ({cols_part}, dealer_code) VALUES ("
                rest = s[m_ins.end():]
                # Find matching closing paren of first VALUES (...) — handles single-row VALUES (...)
                depth = 1
                in_sq = False
                end_idx = -1
                for i, ch in enumerate(rest):
                    if ch == "'" and (i == 0 or rest[i - 1] != "\\"):
                        in_sq = not in_sq
                    elif not in_sq:
                        if ch == "(":
                            depth += 1
                        elif ch == ")":
                            depth -= 1
                            if depth == 0:
                                end_idx = i
                                break
                if end_idx != -1:
                    return f"{prefix}{rest[:end_idx]}, '{dealer_code}'{rest[end_idx:]}"
        return sql

    # 2) UPDATE <table> SET ... [WHERE ...]
    m_upd = re.match(r"^UPDATE\s+([a-zA-Z_][a-zA-Z0-9_]*)\s+SET\s+", s, flags=re.I)
    if m_upd:
        tbl = m_upd.group(1).lower()
        if tbl in TENANT_TABLES:
            if re.search(r"\bWHERE\b", s, flags=re.I):
                return re.sub(r"\bWHERE\b", f"WHERE {tbl}.dealer_code = '{dealer_code}' AND (", s, count=1, flags=re.I) + ")" if False else re.sub(
                    r"\bWHERE\b(.*?)(\bORDER\s+BY\b|\bLIMIT\b|;|$)",
                    lambda m: f"WHERE dealer_code = '{dealer_code}' AND ({m.group(1).strip()}) {m.group(2)}",
                    s, count=1, flags=re.I | re.S,
                )
            m_tail = re.search(r"(\bORDER\s+BY\b|\bLIMIT\b|;|$)", s, flags=re.I)
            pos = m_tail.start() if m_tail else len(s)
            return f"{s[:pos]} WHERE dealer_code = '{dealer_code}' {s[pos:]}"
        return sql

    # 3) DELETE FROM <table> [WHERE ...]
    m_del = re.match(r"^DELETE\s+FROM\s+([a-zA-Z_][a-zA-Z0-9_]*)\b", s, flags=re.I)
    if m_del:
        tbl = m_del.group(1).lower()
        if tbl in TENANT_TABLES:
            if re.search(r"\bWHERE\b", s, flags=re.I):
                return re.sub(
                    r"\bWHERE\b(.*?)(\bORDER\s+BY\b|\bLIMIT\b|;|$)",
                    lambda m: f"WHERE dealer_code = '{dealer_code}' AND ({m.group(1).strip()}) {m.group(2)}",
                    s, count=1, flags=re.I | re.S,
                )
            m_tail = re.search(r"(\bORDER\s+BY\b|\bLIMIT\b|;|$)", s, flags=re.I)
            pos = m_tail.start() if m_tail else len(s)
            return f"{s[:pos]} WHERE dealer_code = '{dealer_code}' {s[pos:]}"
        return sql

    # 4) SELECT ... FROM <table> [alias] (supports both single-table and JOIN queries)
    if low.startswith("select ") and " union " not in low:
        m_from = re.search(r"\bFROM\s+([a-zA-Z_][a-zA-Z0-9_]*)(?:\s+(?:AS\s+)?([a-zA-Z_][a-zA-Z0-9_]*))?\b", s, flags=re.I)
        if m_from:
            tbl = m_from.group(1).lower()
            alias = m_from.group(2)
            if alias and alias.upper() in {"WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "INNER", "LEFT", "RIGHT", "CROSS", "JOIN", "ON"}:
                alias = None
            col_ref = f"{alias}.dealer_code" if alias else "dealer_code"
            if tbl in TENANT_TABLES:
                if re.search(r"\bWHERE\b", s, flags=re.I):
                    return re.sub(
                        r"\bWHERE\b(.*?)(\bGROUP\s+BY\b|\bHAVING\b|\bORDER\s+BY\b|\bLIMIT\b|;|$)",
                        lambda m: f"WHERE {col_ref} = '{dealer_code}' AND ({m.group(1).strip()}) {m.group(2)}",
                        s, count=1, flags=re.I | re.S,
                    )
                m_tail = re.search(r"(\bGROUP\s+BY\b|\bHAVING\b|\bORDER\s+BY\b|\bLIMIT\b|;|$)", s, flags=re.I)
                pos = m_tail.start() if m_tail else len(s)
                return f"{s[:pos]} WHERE {col_ref} = '{dealer_code}' {s[pos:]}"
    return sql


class TenantScopedConnection:
    """Thin proxy around SQLite/Postgres connections enforcing dealer_code isolation."""

    def __init__(self, raw_conn, dealer_code):
        self._conn = raw_conn
        self._dc = dealer_code

    def execute(self, sql, params=()):
        scoped_sql = _scope_sql_with_dealer_code(sql, self._dc)
        return self._conn.execute(scoped_sql, params) if params != () else self._conn.execute(scoped_sql)

    def executemany(self, sql, seq_of_params):
        scoped_sql = _scope_sql_with_dealer_code(sql, self._dc)
        return self._conn.executemany(scoped_sql, seq_of_params)

    def executescript(self, sql_script):
        return self._conn.executescript(sql_script)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


@contextmanager
def db_session():
    """Transactional context manager for SQLite/Postgres operations with automatic dealer_code isolation."""
    raw_conn = get_connection()
    dc = get_active_dealer_code()
    conn = raw_conn if dc == "__RAW__" else TenantScopedConnection(raw_conn, dc)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def normalize_header_key(h):
    """Normalize a column header to lowercase alphanumeric for flexible matching."""
    return re.sub(r"[^a-z0-9]+", "", str(h or "").strip().lower())


@lru_cache(maxsize=16384)
def _clean_vehicle_id_str(s):
    s = s.strip()
    if not s or s.lower() in {"nan", "nat", "none", "null", "0", "n/a"}:
        return ""
    if re.match(r"^\d+\.0$", s):
        s = s[:-2]
    return re.sub(r"\s+", "", s).upper()


def clean_vehicle_id(raw_val):
    """Normalize registration or frame numbers by stripping spaces and uppercasing."""
    if raw_val is None:
        return ""
    if isinstance(raw_val, str):
        return _clean_vehicle_id_str(raw_val)
    return _clean_vehicle_id_str(str(raw_val))


def clean_mobile_str(raw_val):
    """Extract a normalized 10-digit (or >=5-digit) mobile string cleanly handling +91 / 0 / multi-number strings."""
    if raw_val is None:
        return ""
    s = str(raw_val).strip()
    if not s or s.lower() in {"nan", "nat", "none", "null", "0", "n/a"}:
        return ""
    if re.match(r"^\d+\.0$", s):
        s = s[:-2]
    # If separators present, normalize first phone segment cleanly instead of concatenating multiple phones
    if any(sep in s for sep in (",", "/", ";", "|", "\n")):
        for part in re.split(r"[,/;|\n]+", s):
            c_part = clean_mobile_str(part)
            if c_part:
                return c_part
        return ""
    digits = re.sub(r"\D+", "", s)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    elif len(digits) > 12:
        # Handle concatenated digits cleanly: return first valid 10-digit token
        if digits.startswith("91") and len(digits) >= 12:
            return digits[2:12]
        return digits[:10]
    return digits if len(digits) >= 5 else ""


_MONTH_NAME_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


@lru_cache(maxsize=16384)
def _parse_date_obj_str(s):
    s = s.strip()
    if not s or s.lower() in {"nan", "nat", "none", "n/a", "null", "0"}:
        return None

    if re.match(r"^\d{5}(\.\d+)?$", s):
        try:
            num = float(s)
            if 20000 <= num <= 70000:
                return (datetime(1899, 12, 30) + timedelta(days=int(num))).date()
        except Exception:
            pass

    # 1) YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD (with optional ISO timestamp/text)
    m_iso = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m_iso:
        try:
            return datetime(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))).date()
        except ValueError:
            pass

    # 2) DD-MMM-YYYY / DD MMM YYYY / DD/MMM/YY / timestamps (e.g. 28-Nov-2026 14:30:00)
    m_dmy_mon = re.search(
        r"\b(\d{1,2})[-/\s,.]+([A-Za-z]{3,9})[-/\s,.]+(\d{2,4})\b", s
    )
    if m_dmy_mon:
        mon = _MONTH_NAME_MAP.get(m_dmy_mon.group(2).lower())
        if mon:
            day_i = int(m_dmy_mon.group(1))
            yr_i = int(m_dmy_mon.group(3))
            if yr_i < 100:
                yr_i += 2000 if yr_i <= 69 else 1900
            try:
                return datetime(yr_i, mon, day_i).date()
            except ValueError:
                pass

    # 3) MMM DD, YYYY or YYYY-MMM-DD
    m_mdy_mon = re.search(
        r"\b([A-Za-z]{3,9})[-/\s,.]+(\d{1,2})[-/\s,.]+(\d{2,4})\b", s
    )
    if m_mdy_mon:
        mon = _MONTH_NAME_MAP.get(m_mdy_mon.group(1).lower())
        if mon:
            day_i = int(m_mdy_mon.group(2))
            yr_i = int(m_mdy_mon.group(3))
            if yr_i < 100:
                yr_i += 2000 if yr_i <= 69 else 1900
            try:
                return datetime(yr_i, mon, day_i).date()
            except ValueError:
                pass

    m_ym_mon = re.search(r"\b(\d{4})[-/\s,.]+([A-Za-z]{3,9})[-/\s,.]+(\d{1,2})\b", s)
    if m_ym_mon:
        mon = _MONTH_NAME_MAP.get(m_ym_mon.group(2).lower())
        if mon:
            try:
                return datetime(int(m_ym_mon.group(1)), mon, int(m_ym_mon.group(3))).date()
            except ValueError:
                pass

    # 4) DD/MM/YYYY, DD-MM-YYYY, DD.MM.YYYY (with optional US MM/DD/YYYY fallback if 2nd > 12)
    m_dmy = re.search(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})", s)
    if m_dmy:
        p1, p2, yr_i = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
        if yr_i < 100:
            yr_i += 2000 if yr_i <= 69 else 1900
        try:
            return datetime(yr_i, p2, p1).date()
        except ValueError:
            if p1 <= 12 and p2 > 12:
                try:
                    return datetime(yr_i, p1, p2).date()
                except ValueError:
                    pass

    return None


def parse_date_obj(raw_val):
    """Parse dates across ISO, DD/MM/YYYY, DD-MMM-YYYY, MM/DD/YYYY, timestamps, text, and Excel serials."""
    if raw_val is None:
        return None
    if isinstance(raw_val, datetime):
        return raw_val.date()
    if isinstance(raw_val, date):
        return raw_val
    if isinstance(raw_val, (int, float)):
        try:
            num = float(raw_val)
            if 20000 <= num <= 70000:
                return (datetime(1899, 12, 30) + timedelta(days=int(num))).date()
        except Exception:
            pass
        return None
    if isinstance(raw_val, str):
        return _parse_date_obj_str(raw_val)
    return _parse_date_obj_str(str(raw_val))


def format_date_iso(d_obj):
    """Format a date/datetime as YYYY-MM-DD, or empty string if None."""
    if not d_obj:
        return ""
    return d_obj.strftime("%Y-%m-%d")


def format_exact_service_type(raw_val, filename_str=""):
    """Normalize service type labels such as First..Fifth Free Service or Paid Service."""
    raw_clean = re.sub(r"\s+", " ", str(raw_val or "").strip().lower())
    f_clean = re.sub(r"\s+", " ", str(filename_str or "").strip().lower())

    # If the cell explicitly states Paid Service (without 'free'), trust Paid Service first
    if raw_clean and "paid" in raw_clean and "free" not in raw_clean:
        return "Paid Service"

    source_for_ordinal = raw_clean if raw_clean else f_clean
    if "free" in raw_clean and not re.search(r"\b(1st|first|2nd|second|3rd|third|4th|fourth|5th|fifth)\b", raw_clean):
        source_for_ordinal = f"{raw_clean} {f_clean}".strip()

    if "free" in raw_clean or (not raw_clean and "free" in f_clean and "paid" not in f_clean):
        if re.search(r"\b(1st|first)\b", source_for_ordinal):
            return "First Free Service"
        if re.search(r"\b(2nd|second)\b", source_for_ordinal):
            return "Second Free Service"
        if re.search(r"\b(3rd|third)\b", source_for_ordinal):
            return "Third Free Service"
        if re.search(r"\b(4th|fourth)\b", source_for_ordinal):
            return "Fourth Free Service"
        if re.search(r"\b(5th|fifth)\b", source_for_ordinal):
            return "Fifth Free Service"
        return "Free Service"

    if not raw_clean and re.search(r"\b(1st|first|2nd|second|3rd|third|4th|fourth|5th|fifth)\b.*\bfree\b", f_clean):
        if re.search(r"\b(1st|first)\b", f_clean):
            return "First Free Service"
        if re.search(r"\b(2nd|second)\b", f_clean):
            return "Second Free Service"
        if re.search(r"\b(3rd|third)\b", f_clean):
            return "Third Free Service"
        if re.search(r"\b(4th|fourth)\b", f_clean):
            return "Fourth Free Service"
        if re.search(r"\b(5th|fifth)\b", f_clean):
            return "Fifth Free Service"

    return "Paid Service"


def get_service_category(service_type):
    """Map exact service types (First..Fifth Free Service, Paid Service) to 'Free Service' or 'Paid Service'."""
    st = str(service_type or "").strip().lower()
    if "free" in st and "paid" not in st:
        return "Free Service"
    return "Paid Service"


def pick_matching_cces(cce_list, service_type, branch=""):
    """
    Match CCEs to a customer's canonical service category ('Free Service' vs 'Paid Service')
    and optionally filter by branch (routing Branch inflow to Branch-allocated CCEs).
    Never falls back to Paid-only CCEs for Free Service if any Free Service/All CCE exists.
    """
    if not cce_list:
        return []
    target_cat = get_service_category(service_type).lower()
    matched = []
    for c in cce_list:
        ct = str(c.get("type") or c.get("followup_type") or "").strip().lower()
        if ct in {"all", "both", "all service", "all services"}:
            matched.append(c)
        elif target_cat == "free service" and "free" in ct and "paid" not in ct:
            matched.append(c)
        elif target_cat == "paid service" and ("paid" in ct or not ct):
            matched.append(c)
    cat_pool = matched if matched else list(cce_list)
    br_norm = normalize_branch_label(branch) if branch else ""
    if br_norm:
        br_low = br_norm.lower()
        br_cat = [
            c for c in cat_pool
            if normalize_branch_label(c.get("branch") or "").lower() == br_low
            or str(c.get("branch") or "").strip().lower() in {"all", "both"}
        ]
        if br_cat:
            return br_cat
        br_any = [
            c for c in cce_list
            if normalize_branch_label(c.get("branch") or "").lower() == br_low
            or str(c.get("branch") or "").strip().lower() in {"all", "both"}
        ]
        if br_any:
            return br_any
    return cat_pool if cat_pool else list(cce_list)


def pick_next_cce_round_robin(conn, branch="", service_type="", exclude_names=None):
    """
    Pick the next active CCE in strict persistent Round-Robin order for (branch, service_category).
    Stores the rotation pointer in portal_settings so distribution stays even across requests & restarts.
    """
    cce_rows = conn.execute(
        """
        SELECT name, branch, followup_type,
               COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS eff_mob
        FROM cces
        WHERE COALESCE(is_left, 0) = 0
        ORDER BY id ASC
        """
    ).fetchall()
    excl = {str(x or "").strip().lower() for x in (exclude_names or []) if str(x or "").strip()}
    cce_list = [
        {
            "name": str(r["name"] or "").strip(),
            "branch": normalize_branch_label(r["branch"] or ""),
            "type": str(r["followup_type"] or "").strip(),
            "mobile": clean_mobile_str(r["eff_mob"] or ""),
        }
        for r in cce_rows
        if str(r["name"] or "").strip() and str(r["name"] or "").strip().lower() not in excl
    ]
    if not cce_list:
        return None
    pool = pick_matching_cces(cce_list, service_type, branch=branch)
    if not pool:
        pool = cce_list
    br_key = (normalize_branch_label(branch) or "all").lower().replace(" ", "_")
    cat_key = get_service_category(service_type).lower().replace(" ", "_")
    setting_key = f"inbound_rr_last_cce::{br_key}::{cat_key}"
    row = conn.execute(
        "SELECT setting_value FROM portal_settings WHERE setting_key = ?",
        (setting_key,),
    ).fetchone()
    last_name = str(row["setting_value"] or "").strip().lower() if row else ""
    next_idx = 0
    if last_name:
        for idx, c in enumerate(pool):
            if c["name"].lower() == last_name:
                next_idx = (idx + 1) % len(pool)
                break
    chosen = pool[next_idx]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        INSERT INTO portal_settings (setting_key, setting_value, updated_by, updated_at)
        VALUES (?, ?, 'round_robin', ?)
        ON CONFLICT(setting_key) DO UPDATE SET
            setting_value = excluded.setting_value,
            updated_by = excluded.updated_by,
            updated_at = excluded.updated_at
        """,
        (setting_key, chosen["name"], now_str),
    )
    return chosen


def compute_service_gap_info(last_service_date_str, ref_date=None):
    """
    Compute days and Month-wise Service Gap bucket ('0m', '1m', '2m', '3m', '4m', '5m+', or 'none')
    from a vehicle's Last Service Date.
    """
    d_obj = parse_date_obj(last_service_date_str)
    if not d_obj:
        return {"days": None, "months": None, "bucket": "none", "label": "No Prev Date"}
    today_d = ref_date or datetime.now().date()
    days = (today_d - d_obj).days
    if days < 0:
        return {"days": days, "months": 0, "bucket": "0m", "label": "< 1 Month"}
    months = days // 30
    if months < 1:
        return {"days": days, "months": 0, "bucket": "0m", "label": "< 1 Month"}
    if months == 1:
        return {"days": days, "months": 1, "bucket": "1m", "label": "1 Month"}
    if months == 2:
        return {"days": days, "months": 2, "bucket": "2m", "label": "2 Months"}
    if months == 3:
        return {"days": days, "months": 3, "bucket": "3m", "label": "3 Months"}
    if months == 4:
        return {"days": days, "months": 4, "bucket": "4m", "label": "4 Months"}
    return {"days": days, "months": months, "bucket": "5m+", "label": "5+ Months"}


def classify_service_vehicle_entry(raw_jc_type, filename_str=""):
    """
    Classify a Service_Vehicles row according to business rules:
    - PDI -> None (exclude completely)
    - PSF, Rework, Running Repair, Accident Work -> stored in Service_Vehicles,
      do NOT trigger immediate Service Done follow-up sync, and after 90 days
      with no newer service get pulled into customers as 'Paid Service'.
    - Free Service / Paid Service -> trigger immediate Service Done sync and
      90-day pull under their category ('Free Service' or 'Paid Service').
    """
    raw_s = re.sub(r"\s+", " ", str(raw_jc_type or "").strip())
    t_low = raw_s.lower()
    f_low = str(filename_str or "").strip().lower()

    if "pdi" in t_low:
        return None

    if "running repair" in t_low or re.search(r"\b(running\s*rep\w*|r[\s/.\-]*repair)\b", t_low):
        return {
            "label": "Running Repair",
            "is_service_done": False,
            "affects_last_service": False,
            "category": "Paid Service",
        }
    if "psf" in t_low:
        return {
            "label": "PSF",
            "is_service_done": False,
            "affects_last_service": False,
            "category": "Paid Service",
        }
    if "accident" in t_low:
        lbl = "Accident Work" if ("work" in t_low or t_low == "accident") else raw_s.title()
        return {
            "label": lbl,
            "is_service_done": False,
            "affects_last_service": False,
            "category": "Paid Service",
        }
    if "rework" in t_low or "re-work" in t_low or "re work" in t_low:
        return {
            "label": "Rework",
            "is_service_done": False,
            "affects_last_service": False,
            "category": "Paid Service",
        }

    if "paid" in t_low or "free" in t_low:
        exact_lbl = format_exact_service_type(raw_jc_type, filename_str)
        cat = "Free Service" if "free" in exact_lbl.lower() else "Paid Service"
        return {
            "label": exact_lbl,
            "is_service_done": True,
            "affects_last_service": True,
            "category": cat,
        }

    if not t_low:
        if "free" in f_low and "paid" not in f_low:
            exact_lbl = format_exact_service_type("", filename_str)
            return {
                "label": exact_lbl,
                "is_service_done": True,
                "affects_last_service": True,
                "category": "Free Service",
            }
        if "paid" in f_low:
            return {
                "label": "Paid Service",
                "is_service_done": True,
                "affects_last_service": True,
                "category": "Paid Service",
            }

    return {
        "label": raw_s.title() if raw_s else "Paid Service",
        "is_service_done": False,
        "affects_last_service": False,
        "category": "Paid Service",
    }


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS super_admin (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT 'Super Admin',
    login_id TEXT NOT NULL UNIQUE,
    password TEXT NOT NULL DEFAULT '',
    personal_mobile TEXT DEFAULT '',
    address TEXT DEFAULT '',
    dob TEXT DEFAULT '',
    email TEXT DEFAULT '',
    marital_status TEXT DEFAULT '',
    photo_url TEXT DEFAULT '',
    profile_updated_at TEXT DEFAULT '',
    access_mode TEXT DEFAULT 'editable',
    allowed_dealers_json TEXT DEFAULT '["ALL"]',
    updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS admins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    mobile TEXT DEFAULT '',
    login_id TEXT NOT NULL UNIQUE,
    password TEXT NOT NULL DEFAULT '',
    personal_mobile TEXT DEFAULT '',
    address TEXT DEFAULT '',
    dob TEXT DEFAULT '',
    email TEXT DEFAULT '',
    marital_status TEXT DEFAULT '',
    photo_url TEXT DEFAULT '',
    profile_updated_at TEXT DEFAULT '',
    access_mode TEXT DEFAULT 'editable',
    allowed_dealers_json TEXT DEFAULT '["ALL"]'
);

CREATE TABLE IF NOT EXISTS uploaders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    mobile TEXT DEFAULT '',
    login_id TEXT DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    personal_mobile TEXT DEFAULT '',
    address TEXT DEFAULT '',
    dob TEXT DEFAULT '',
    email TEXT DEFAULT '',
    marital_status TEXT DEFAULT '',
    photo_url TEXT DEFAULT '',
    profile_updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    branch TEXT DEFAULT '',
    followup_type TEXT DEFAULT 'Paid Service',
    mobile TEXT DEFAULT '',
    login_id TEXT DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    personal_mobile TEXT DEFAULT '',
    address TEXT DEFAULT '',
    dob TEXT DEFAULT '',
    email TEXT DEFAULT '',
    marital_status TEXT DEFAULT '',
    photo_url TEXT DEFAULT '',
    profile_updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS advisors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    branch TEXT DEFAULT '',
    mobile TEXT DEFAULT '',
    login_id TEXT DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    status TEXT DEFAULT 'Active',
    personal_mobile TEXT DEFAULT '',
    address TEXT DEFAULT '',
    dob TEXT DEFAULT '',
    email TEXT DEFAULT '',
    marital_status TEXT DEFAULT '',
    photo_url TEXT DEFAULT '',
    profile_updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS technicians (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    branch TEXT DEFAULT '',
    designation TEXT DEFAULT 'Technician',
    mobile TEXT DEFAULT '',
    login_id TEXT DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    status TEXT DEFAULT 'Active',
    personal_mobile TEXT DEFAULT '',
    address TEXT DEFAULT '',
    dob TEXT DEFAULT '',
    email TEXT DEFAULT '',
    marital_status TEXT DEFAULT '',
    photo_url TEXT DEFAULT '',
    profile_updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pd_charge_slabs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_condition TEXT NOT NULL,
    base_max_km REAL NOT NULL DEFAULT 5.0,
    base_charge REAL NOT NULL DEFAULT 0.0,
    mid_max_km REAL NOT NULL DEFAULT 15.0,
    mid_per_km REAL NOT NULL DEFAULT 10.0,
    high_per_km REAL NOT NULL DEFAULT 15.0,
    dealer_code TEXT NOT NULL DEFAULT 'SMM',
    UNIQUE(dealer_code, vehicle_condition)
);

CREATE TABLE IF NOT EXISTS allocation_selections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_key TEXT NOT NULL UNIQUE,
    list_type TEXT NOT NULL DEFAULT '',
    branch TEXT DEFAULT '',
    selected_names TEXT DEFAULT '',
    updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    s_no INTEGER,
    sheet_row_index INTEGER,
    parent_customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
    uploaded_at TEXT DEFAULT '',
    customer_name TEXT DEFAULT '',
    address TEXT DEFAULT '',
    landmark TEXT DEFAULT '',
    mobile_1 TEXT DEFAULT '',
    mobile_2 TEXT DEFAULT '',
    mobile_3 TEXT DEFAULT '',
    mobile_4 TEXT DEFAULT '',
    reg_no TEXT DEFAULT '',
    model TEXT DEFAULT '',
    frame_no TEXT DEFAULT '',
    sale_date TEXT DEFAULT '',
    service_type TEXT DEFAULT 'Paid Service',
    amc_joining_date TEXT DEFAULT '',
    amc_valid_till TEXT DEFAULT '',
    amc_availed TEXT DEFAULT '',
    amc_pending TEXT DEFAULT '',
    service_due_date TEXT DEFAULT '',
    last_service_location TEXT DEFAULT '',
    last_service_date TEXT DEFAULT '',
    last_service_type TEXT DEFAULT '',
    last_service_km TEXT DEFAULT '',
    source TEXT DEFAULT '',
    cce_name TEXT DEFAULT '',
    cce_mobile TEXT DEFAULT '',
    branch TEXT DEFAULT '',

    f1_date TEXT DEFAULT '',
    f1_status TEXT DEFAULT '',
    f2_due TEXT DEFAULT '',
    f2_actual TEXT DEFAULT '',
    f2_status TEXT DEFAULT '',
    f3_due TEXT DEFAULT '',
    f3_actual TEXT DEFAULT '',
    f3_status TEXT DEFAULT '',

    contacted_status TEXT DEFAULT '',
    out_of_station_type TEXT DEFAULT '',
    other_dealer_service_status TEXT DEFAULT '',
    blacklist_status TEXT DEFAULT '',
    dropped_reason TEXT DEFAULT '',

    cb1_date TEXT DEFAULT '',
    cb1_actual TEXT DEFAULT '',
    cb1_status TEXT DEFAULT '',
    cb2_date TEXT DEFAULT '',
    cb2_actual TEXT DEFAULT '',
    cb2_status TEXT DEFAULT '',
    cb3_date TEXT DEFAULT '',
    cb3_actual TEXT DEFAULT '',
    cb3_status TEXT DEFAULT '',

    appointment_date TEXT DEFAULT '',
    appointment_through TEXT DEFAULT '',
    appointment_status TEXT DEFAULT '',
    appointment_not_done_reason TEXT DEFAULT '',
    appointment_calling_date TEXT DEFAULT '',

    resched_1_date TEXT DEFAULT '',
    resched_1_status TEXT DEFAULT '',
    resched_1_not_done_reason TEXT DEFAULT '',
    resched_1_calling_date TEXT DEFAULT '',
    resched_2_date TEXT DEFAULT '',

    reentry_creation_date TEXT DEFAULT '',
    reentry_creation_through TEXT DEFAULT '',
    reentry_due_date TEXT DEFAULT '',
    reentry_status TEXT DEFAULT '',

    actual_service_date TEXT DEFAULT '',
    current_status TEXT DEFAULT '',
    remarks TEXT DEFAULT '',

    prev_service_advisor TEXT DEFAULT '',
    prev_service_technician TEXT DEFAULT '',
    complaint_datetime TEXT DEFAULT '',
    customer_complaints TEXT DEFAULT '',
    complaint_status TEXT DEFAULT '',
    advisor_calling_datetime TEXT DEFAULT '',
    advisor_calling_status TEXT DEFAULT '',
    advisor_retry_1_datetime TEXT DEFAULT '',
    advisor_retry_1_status TEXT DEFAULT '',
    advisor_retry_2_datetime TEXT DEFAULT '',
    advisor_retry_2_status TEXT DEFAULT '',
    advisor_retry_3_datetime TEXT DEFAULT '',
    advisor_retry_3_status TEXT DEFAULT '',
    advisor_action_taken TEXT DEFAULT '',
    dissatisfied_reason TEXT DEFAULT '',
    advisor_remarks TEXT DEFAULT '',

    previous_history_json TEXT DEFAULT '',
    extra_json TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_customers_reg_no ON customers(reg_no);
CREATE INDEX IF NOT EXISTS idx_customers_frame_no ON customers(frame_no);
CREATE INDEX IF NOT EXISTS idx_customers_cce_name ON customers(cce_name);
CREATE INDEX IF NOT EXISTS idx_customers_current_status ON customers(current_status);
CREATE INDEX IF NOT EXISTS idx_customers_source ON customers(source);
CREATE INDEX IF NOT EXISTS idx_customers_sheet_row ON customers(sheet_row_index);
CREATE INDEX IF NOT EXISTS idx_customers_mobile_1 ON customers(mobile_1);

CREATE TABLE IF NOT EXISTS service_vehicles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    s_no INTEGER,
    uploaded_at TEXT DEFAULT '',
    reg_no TEXT DEFAULT '',
    frame_no TEXT DEFAULT '',
    model TEXT DEFAULT '',
    customer_name TEXT DEFAULT '',
    mobile TEXT DEFAULT '',
    mobile_1 TEXT DEFAULT '',
    mobile_2 TEXT DEFAULT '',
    branch TEXT DEFAULT '',
    job_card_date TEXT DEFAULT '',
    service_type TEXT DEFAULT '',
    service_category TEXT DEFAULT 'Paid Service',
    km TEXT DEFAULT '',
    source TEXT DEFAULT '',
    dedup_key TEXT NOT NULL UNIQUE,
    extra_json TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_sv_reg_no ON service_vehicles(reg_no);
CREATE INDEX IF NOT EXISTS idx_sv_frame_no ON service_vehicles(frame_no);
CREATE INDEX IF NOT EXISTS idx_sv_jc_date ON service_vehicles(job_card_date);
CREATE INDEX IF NOT EXISTS idx_sv_mobile ON service_vehicles(mobile);
CREATE INDEX IF NOT EXISTS idx_sv_mobile_1 ON service_vehicles(mobile_1);

CREATE TABLE IF NOT EXISTS pickup_drop (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
    sheet_row_index INTEGER,
    created_at TEXT DEFAULT '',
    reg_no TEXT DEFAULT '',
    frame_no TEXT DEFAULT '',
    model TEXT DEFAULT '',
    customer_name TEXT DEFAULT '',
    address TEXT DEFAULT '',
    landmark TEXT DEFAULT '',
    mobile_1 TEXT DEFAULT '',
    mobile_2 TEXT DEFAULT '',
    mobile_3 TEXT DEFAULT '',
    mobile_4 TEXT DEFAULT '',
    confirmed_pickup_phone TEXT DEFAULT '',
    duty_link_token TEXT DEFAULT '',
    duty_card_shared_at TEXT DEFAULT '',
    duty_card_shared_by TEXT DEFAULT '',
    drop_duty_card_shared_at TEXT DEFAULT '',
    drop_duty_card_shared_by TEXT DEFAULT '',
    duty_card_share_targets_json TEXT DEFAULT '',
    pickup_otp_msg_sent INTEGER DEFAULT 0,
    pickup_otp_msg_sent_at TEXT DEFAULT '',
    pickup_otp_msg_sent_by TEXT DEFAULT '',
    drop_otp_msg_sent INTEGER DEFAULT 0,
    drop_otp_msg_sent_at TEXT DEFAULT '',
    drop_otp_msg_sent_by TEXT DEFAULT '',
    source TEXT DEFAULT '',
    branch TEXT DEFAULT '',
    vehicle_condition TEXT DEFAULT 'Running Condition',
    type_of_request TEXT DEFAULT 'Pickup & Drop',
    pickup_location TEXT DEFAULT '',
    dropping_location TEXT DEFAULT '',
    pickup_place_name TEXT DEFAULT '',
    drop_place_name TEXT DEFAULT '',
    pickup_req_time TEXT DEFAULT '',
    drop_req_time TEXT DEFAULT '',
    pickup_commitment_time TEXT DEFAULT '',
    drop_commitment_time TEXT DEFAULT '',
    pickup_status TEXT DEFAULT 'Pending',
    drop_status TEXT DEFAULT 'Pending',
    allocated_technician TEXT DEFAULT '',
    allow_revised TEXT DEFAULT 'Yes',
    pickup_km REAL DEFAULT 0,
    drop_km REAL DEFAULT 0,
    pickup_charge REAL DEFAULT 0,
    drop_charge REAL DEFAULT 0,
    total_pd_charge REAL DEFAULT 0,
    revised_charge TEXT DEFAULT '',
    booking_confirmation_status TEXT DEFAULT 'Pending',
    pickup_otp TEXT DEFAULT '',
    drop_otp TEXT DEFAULT '',
    pickup_otp_status TEXT DEFAULT '',
    drop_otp_status TEXT DEFAULT '',
    pickup_verified_time TEXT DEFAULT '',
    actual_pickup_time TEXT DEFAULT '',
    actual_drop_time TEXT DEFAULT '',
    allocated_advisor TEXT DEFAULT '',
    advisor_assigned_status TEXT DEFAULT '',
    advisor_assigned_time TEXT DEFAULT '',
    resched_1_pickup_date TEXT DEFAULT '',
    resched_1_pickup_commitment TEXT DEFAULT '',
    resched_1_pickup_status TEXT DEFAULT '',
    resched_2_pickup_date TEXT DEFAULT '',
    resched_2_pickup_commitment TEXT DEFAULT '',
    resched_2_pickup_status TEXT DEFAULT '',
    revised_created_through TEXT DEFAULT '',
    revised_request_type TEXT DEFAULT '',
    revised_created_time TEXT DEFAULT '',
    revised_pickup_req_date TEXT DEFAULT '',
    revised_pickup_commitment_date TEXT DEFAULT '',
    revised_pickup_status TEXT DEFAULT '',
    delay_reason TEXT DEFAULT '',
    extra_json TEXT DEFAULT '',
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_pd_customer_id ON pickup_drop(customer_id);
CREATE INDEX IF NOT EXISTS idx_pd_reg_no ON pickup_drop(reg_no);
CREATE INDEX IF NOT EXISTS idx_pd_frame_no ON pickup_drop(frame_no);
CREATE INDEX IF NOT EXISTS idx_pd_branch ON pickup_drop(branch);

CREATE TABLE IF NOT EXISTS place_cache (
    coord_key TEXT PRIMARY KEY,
    place_name TEXT NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS saved_locations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    district TEXT DEFAULT 'Theni',
    state TEXT DEFAULT 'Tamil Nadu',
    lat REAL NOT NULL,
    lng REAL NOT NULL,
    full_address TEXT DEFAULT '',
    source TEXT DEFAULT 'local_seed',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(name, district)
);
CREATE INDEX IF NOT EXISTS idx_saved_loc_name ON saved_locations(name);

CREATE TABLE IF NOT EXISTS sync_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'success',
    summary TEXT DEFAULT '',
    details_json TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS followup_activity_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER REFERENCES customers(id) ON DELETE CASCADE,
    cce_name TEXT DEFAULT '',
    actor_name TEXT DEFAULT '',
    actor_role TEXT DEFAULT '',
    action_type TEXT DEFAULT '',
    from_stage TEXT DEFAULT '',
    to_stage TEXT DEFAULT '',
    followup_status TEXT DEFAULT '',
    contacted_status TEXT DEFAULT '',
    appointment_date TEXT DEFAULT '',
    event_timestamp TEXT NOT NULL,
    event_date TEXT NOT NULL,
    assigned_date TEXT DEFAULT '',
    remarks TEXT DEFAULT '',
    details_json TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_fal_event_date ON followup_activity_logs(event_date);
CREATE INDEX IF NOT EXISTS idx_fal_cce_name ON followup_activity_logs(cce_name);
CREATE INDEX IF NOT EXISTS idx_fal_customer_id ON followup_activity_logs(customer_id);
CREATE INDEX IF NOT EXISTS idx_fal_to_stage ON followup_activity_logs(to_stage);

CREATE TABLE IF NOT EXISTS upload_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_type TEXT NOT NULL,
    filename TEXT NOT NULL,
    uploaded_by TEXT DEFAULT '',
    uploader_role TEXT DEFAULT '',
    uploaded_at TEXT NOT NULL,
    total_input_rows INTEGER DEFAULT 0,
    added_count INTEGER DEFAULT 0,
    skipped_dup INTEGER DEFAULT 0,
    blocked_skipped INTEGER DEFAULT 0,
    excluded_count INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    rolled_back_at TEXT DEFAULT '',
    rolled_back_by TEXT DEFAULT '',
    details_json TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS login_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_role TEXT NOT NULL,
    user_name TEXT DEFAULT '',
    login_id TEXT DEFAULT '',
    session_date TEXT NOT NULL,
    login_time TEXT NOT NULL,
    logout_time TEXT DEFAULT '',
    last_seen_at TEXT DEFAULT '',
    duration_minutes REAL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS idx_ls_session_date ON login_sessions(session_date);
CREATE INDEX IF NOT EXISTS idx_ls_user_role ON login_sessions(user_role);

CREATE TABLE IF NOT EXISTS call_register_audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT DEFAULT '',
    uploaded_by TEXT DEFAULT '',
    uploaded_at TEXT NOT NULL,
    showroom_filter TEXT DEFAULT '',
    dates_json TEXT DEFAULT '[]',
    total_calls INTEGER DEFAULT 0,
    total_entries INTEGER DEFAULT 0,
    verified_count INTEGER DEFAULT 0,
    short_call_count INTEGER DEFAULT 0,
    mismatch_count INTEGER DEFAULT 0,
    no_call_count INTEGER DEFAULT 0,
    data_na_count INTEGER DEFAULT 0,
    summary_json TEXT DEFAULT '{}',
    details_json TEXT DEFAULT '[]',
    unmapped_agents_json TEXT DEFAULT '[]',
    dealer_code TEXT DEFAULT 'SMM'
);

CREATE INDEX IF NOT EXISTS idx_cra_uploaded_at ON call_register_audits(uploaded_at);

CREATE TABLE IF NOT EXISTS error_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reporter_name TEXT DEFAULT '',
    reporter_role TEXT DEFAULT '',
    page_context TEXT DEFAULT '',
    description TEXT DEFAULT '',
    audio_path TEXT DEFAULT '',
    status TEXT DEFAULT 'Open',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS portal_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_name TEXT NOT NULL,
    sender_role TEXT DEFAULT 'cce',
    recipient_name TEXT NOT NULL,
    customer_id INTEGER,
    vehicle_no TEXT DEFAULT '',
    message_type TEXT DEFAULT 'general',
    message_text TEXT NOT NULL,
    is_read INTEGER DEFAULT 0,
    deleted_by_recipient INTEGER DEFAULT 0,
    deleted_by_sender INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pm_recipient ON portal_messages(recipient_name);
CREATE INDEX IF NOT EXISTS idx_pm_sender ON portal_messages(sender_name);

CREATE TABLE IF NOT EXISTS call_button_clicks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_name TEXT DEFAULT '',
    login_id TEXT DEFAULT '',
    user_role TEXT DEFAULT '',
    customer_id INTEGER,
    reg_no TEXT DEFAULT '',
    phone_number TEXT DEFAULT '',
    device_type TEXT DEFAULT 'Desktop',
    page_type TEXT DEFAULT '',
    source_btn TEXT DEFAULT '',
    dialer_handoff INTEGER DEFAULT 0,
    handoff_secs REAL DEFAULT 0.0,
    clicked_at TEXT NOT NULL,
    click_date TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cbc_click_date ON call_button_clicks(click_date);
CREATE INDEX IF NOT EXISTS idx_cbc_user_name ON call_button_clicks(user_name);
CREATE INDEX IF NOT EXISTS idx_cbc_customer_id ON call_button_clicks(customer_id);

CREATE TABLE IF NOT EXISTS card_open_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_name TEXT DEFAULT '',
    login_id TEXT DEFAULT '',
    user_role TEXT DEFAULT '',
    customer_id INTEGER NOT NULL,
    page_type TEXT DEFAULT '',
    device_type TEXT DEFAULT 'Desktop',
    opened_at TEXT NOT NULL,
    open_date TEXT NOT NULL,
    closed_at TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_coe_cust_date ON card_open_events(customer_id, open_date);
CREATE INDEX IF NOT EXISTS idx_coe_user_date ON card_open_events(user_name, open_date);

CREATE TABLE IF NOT EXISTS dismissed_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key TEXT NOT NULL,
    notif_key TEXT NOT NULL,
    dismissed_at TEXT NOT NULL,
    UNIQUE(user_key, notif_key)
);

CREATE TABLE IF NOT EXISTS user_feature_permissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_role TEXT NOT NULL,
    user_name TEXT NOT NULL,
    permissions_json TEXT DEFAULT '{}',
    updated_by TEXT DEFAULT '',
    updated_at TEXT DEFAULT '',
    UNIQUE(user_role, user_name)
);

CREATE TABLE IF NOT EXISTS pd_staff_leaves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    staff_name TEXT NOT NULL,
    leave_date TEXT NOT NULL,
    leave_slot TEXT DEFAULT 'full_day',
    branch TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    created_by TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(staff_name, leave_date)
);

CREATE INDEX IF NOT EXISTS idx_pd_leaves_date ON pd_staff_leaves(leave_date);

CREATE TABLE IF NOT EXISTS staff_branch_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    staff_role TEXT NOT NULL,
    staff_name TEXT NOT NULL,
    branch TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_sbh_role_name ON staff_branch_history(staff_role, staff_name);
CREATE INDEX IF NOT EXISTS idx_sbh_eff_from ON staff_branch_history(effective_from);

CREATE TABLE IF NOT EXISTS role_permissions_matrix (
    role_name TEXT PRIMARY KEY,
    permissions_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS blacklisted_reentry_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER,
    reg_no TEXT DEFAULT '',
    frame_no TEXT DEFAULT '',
    customer_name TEXT DEFAULT '',
    blacklist_reason TEXT DEFAULT '',
    blacklisted_by TEXT DEFAULT '',
    blacklisted_at TEXT DEFAULT '',
    old_mobiles TEXT DEFAULT '',
    new_mobiles TEXT DEFAULT '',
    match_type TEXT DEFAULT '',
    new_advisor TEXT DEFAULT '',
    new_branch TEXT DEFAULT '',
    service_date TEXT DEFAULT '',
    source_sheet TEXT DEFAULT '',
    verification_status TEXT DEFAULT 'Pending Verification',
    explanation_note TEXT DEFAULT '',
    resolved_by TEXT DEFAULT '',
    resolved_at TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_bra_status ON blacklisted_reentry_audit(verification_status);
CREATE INDEX IF NOT EXISTS idx_bra_reg ON blacklisted_reentry_audit(reg_no);

CREATE TABLE IF NOT EXISTS psf_cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER,
    reg_no TEXT NOT NULL,
    frame_no TEXT DEFAULT '',
    customer_name TEXT DEFAULT '',
    mobile TEXT DEFAULT '',
    model TEXT DEFAULT '',
    jc_date TEXT DEFAULT '',
    psf_date TEXT DEFAULT '',
    advisor_name TEXT DEFAULT '',
    technician_name TEXT DEFAULT '',
    branch TEXT DEFAULT '',
    rating TEXT DEFAULT '',
    complaint_text TEXT DEFAULT '',
    parts_amount REAL DEFAULT 0,
    labour_amount REAL DEFAULT 0,
    total_amount REAL DEFAULT 0,
    status TEXT DEFAULT 'Open',
    source TEXT DEFAULT 'S702',
    dedup_key TEXT UNIQUE,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_psf_advisor ON psf_cards(advisor_name);
CREATE INDEX IF NOT EXISTS idx_psf_status ON psf_cards(status);
CREATE INDEX IF NOT EXISTS idx_psf_reg ON psf_cards(reg_no);

CREATE TABLE IF NOT EXISTS psf_activity_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    psf_card_id INTEGER NOT NULL,
    action_type TEXT DEFAULT '',
    status_after TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    remarks TEXT DEFAULT '',
    scheduled_date TEXT DEFAULT '',
    actor_name TEXT DEFAULT '',
    actor_role TEXT DEFAULT '',
    created_at TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_psf_act_card ON psf_activity_logs(psf_card_id);

CREATE TABLE IF NOT EXISTS pd_daily_exclusions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    staff_name TEXT NOT NULL,
    target_date TEXT NOT NULL,
    branch TEXT DEFAULT '',
    removed_at TEXT DEFAULT '',
    replaced_by TEXT DEFAULT '',
    replace_after_time TEXT DEFAULT '',
    UNIQUE(staff_name, target_date)
);

CREATE TABLE IF NOT EXISTS upload_rejected_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL DEFAULT '',
    sheet_type TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    reg_no TEXT DEFAULT '',
    frame_no TEXT DEFAULT '',
    customer_name TEXT DEFAULT '',
    jc_no TEXT DEFAULT '',
    jc_date TEXT DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_upload_rejected_batch ON upload_rejected_records(batch_id);
CREATE INDEX IF NOT EXISTS idx_upload_rejected_created ON upload_rejected_records(created_at);

CREATE TABLE IF NOT EXISTS portal_broadcasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message TEXT NOT NULL,
    sender_name TEXT NOT NULL DEFAULT 'Super Admin',
    is_active INTEGER DEFAULT 1,
    created_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS portal_broadcast_acks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    broadcast_id INTEGER NOT NULL,
    user_key TEXT NOT NULL,
    acked_at TEXT DEFAULT (datetime('now', 'localtime')),
    UNIQUE(broadcast_id, user_key)
);

CREATE TABLE IF NOT EXISTS portal_guide_acks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key TEXT NOT NULL,
    guide_version TEXT NOT NULL,
    acked_at TEXT DEFAULT (datetime('now', 'localtime')),
    UNIQUE(user_key, guide_version)
);
CREATE INDEX IF NOT EXISTS idx_guide_acks_user_ver ON portal_guide_acks(user_key, guide_version);

CREATE TABLE IF NOT EXISTS technician_match_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incoming_name TEXT NOT NULL,
    candidate_name TEXT NOT NULL,
    similarity REAL DEFAULT 0.0,
    source_file TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    resolved_action TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    UNIQUE(incoming_name, candidate_name)
);

CREATE TABLE IF NOT EXISTS vehicle_sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    frame_no TEXT NOT NULL,
    engine_no TEXT DEFAULT '',
    invoice_no TEXT DEFAULT '',
    invoice_date TEXT DEFAULT '',
    model_color TEXT DEFAULT '',
    model_family TEXT DEFAULT '',
    customer_name TEXT DEFAULT '',
    phone TEXT DEFAULT '',
    mobile TEXT DEFAULT '',
    address TEXT DEFAULT '',
    ref_customer TEXT DEFAULT '',
    is_ad INTEGER DEFAULT 0,
    sub_dealer_name TEXT DEFAULT '',
    mfd_plant TEXT DEFAULT '',
    upload_batch_id INTEGER DEFAULT NULL,
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_vehicle_sales_frame ON vehicle_sales(frame_no);
CREATE INDEX IF NOT EXISTS idx_vehicle_sales_ad ON vehicle_sales(is_ad);

CREATE TABLE IF NOT EXISTS transfer_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL,
    from_cce TEXT DEFAULT '',
    to_cce TEXT NOT NULL,
    reason TEXT DEFAULT '',
    requested_by TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    reviewed_by TEXT DEFAULT '',
    reviewed_at TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS service_schedule_master (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_keyword TEXT NOT NULL UNIQUE,
    model_family TEXT NOT NULL,
    category TEXT DEFAULT 'motorcycle',
    is_ev INTEGER DEFAULT 0,
    paid_days INTEGER DEFAULT 120,
    paid_km INTEGER DEFAULT 6000,
    free_steps_json TEXT DEFAULT '[]',
    is_active INTEGER DEFAULT 1,
    updated_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS security_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_name TEXT DEFAULT '',
    actual_role TEXT DEFAULT '',
    attempted_role TEXT DEFAULT '',
    endpoint TEXT DEFAULT '',
    ip_address TEXT DEFAULT '',
    details TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS message_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_key TEXT NOT NULL,
    title TEXT NOT NULL,
    target_role TEXT DEFAULT 'Customer',
    trigger_stage TEXT DEFAULT '',
    body TEXT NOT NULL,
    is_active INTEGER DEFAULT 1,
    is_builtin INTEGER DEFAULT 0,
    updated_by TEXT DEFAULT '',
    updated_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS vehicle_free_service_overrides (
    frame_no TEXT PRIMARY KEY,
    reg_no TEXT DEFAULT '',
    model TEXT DEFAULT '',
    max_free_ord INTEGER DEFAULT 3,
    service_type TEXT DEFAULT '',
    service_due_date TEXT DEFAULT '',
    source_file TEXT DEFAULT '',
    updated_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS security_code_state (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slot_key TEXT UNIQUE NOT NULL,
    code_value TEXT NOT NULL,
    code_version INTEGER NOT NULL DEFAULT 1,
    rotated_by TEXT DEFAULT 'auto_schedule',
    next_rotation_at TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS dealerships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dealer_code TEXT NOT NULL UNIQUE,
    showroom_name TEXT NOT NULL DEFAULT '',
    location_name TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    company_name_tamil TEXT DEFAULT '',
    address TEXT DEFAULT '',
    official_phone TEXT DEFAULT '',
    branches_json TEXT DEFAULT '[]',
    psf_cutoff_date TEXT DEFAULT '2026-12-01',
    brand TEXT DEFAULT 'TVS',
    sunday_working_mode TEXT DEFAULT 'half_day',
    sunday_appt_start TEXT DEFAULT '09:00',
    sunday_appt_end TEXT DEFAULT '12:00',
    sunday_workshop_end TEXT DEFAULT '14:00',
    sunday_pd_allowed INTEGER DEFAULT 0,
    policy_json TEXT DEFAULT '{}',
    status TEXT DEFAULT 'Active',
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS portal_settings (
    setting_key TEXT PRIMARY KEY,
    setting_value TEXT NOT NULL,
    updated_by TEXT DEFAULT '',
    updated_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS booking_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL,
    token TEXT UNIQUE NOT NULL,
    expiry_at TEXT NOT NULL,
    is_active INTEGER DEFAULT 1,
    invalidated_reason TEXT DEFAULT '',
    created_by TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_bl_customer ON booking_links(customer_id, is_active);
CREATE INDEX IF NOT EXISTS idx_bl_token ON booking_links(token);

CREATE TABLE IF NOT EXISTS cce_overtake_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cce_name TEXT NOT NULL,
    alert_type TEXT NOT NULL,
    customer_id INTEGER DEFAULT NULL,
    reg_no TEXT DEFAULT '',
    customer_name TEXT DEFAULT '',
    mobile TEXT DEFAULT '',
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    payload_json TEXT DEFAULT '{}',
    status TEXT DEFAULT 'pending',
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    ack_at TEXT DEFAULT '',
    ack_by TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_coa_cce_status ON cce_overtake_alerts(cce_name, status);

CREATE TABLE IF NOT EXISTS misuse_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_timestamp TEXT NOT NULL,
    event_date TEXT NOT NULL,
    actor_name TEXT DEFAULT '',
    actor_role TEXT DEFAULT '',
    action_endpoint TEXT DEFAULT '',
    misuse_category TEXT DEFAULT '',
    customer_id INTEGER DEFAULT NULL,
    reg_no TEXT DEFAULT '',
    customer_name TEXT DEFAULT '',
    details TEXT DEFAULT '',
    was_blocked INTEGER DEFAULT 1,
    created_at TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_misuse_event_date ON misuse_audit_logs(event_date, actor_name);

CREATE TABLE IF NOT EXISTS customer_phone_statuses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER REFERENCES customers(id) ON DELETE CASCADE,
    reg_no TEXT DEFAULT '',
    frame_no TEXT DEFAULT '',
    phone_normalized TEXT NOT NULL,
    raw_phone TEXT DEFAULT '',
    slot_label TEXT DEFAULT '',
    call_status TEXT DEFAULT '',
    is_wrong_number INTEGER DEFAULT 0,
    is_verified_right INTEGER DEFAULT 0,
    is_new_dms_number INTEGER DEFAULT 0,
    notes TEXT DEFAULT '',
    updated_by TEXT DEFAULT '',
    updated_at TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    UNIQUE(customer_id, phone_normalized)
);
CREATE INDEX IF NOT EXISTS idx_cps_cust ON customer_phone_statuses(customer_id);
CREATE INDEX IF NOT EXISTS idx_cps_reg ON customer_phone_statuses(reg_no);
CREATE INDEX IF NOT EXISTS idx_cps_frame ON customer_phone_statuses(frame_no);
CREATE INDEX IF NOT EXISTS idx_cps_phone ON customer_phone_statuses(phone_normalized);

CREATE TABLE IF NOT EXISTS wrong_numbers_registry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
    reg_no TEXT DEFAULT '',
    frame_no TEXT DEFAULT '',
    wrong_phone TEXT NOT NULL,
    verified_right_phone TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    flagged_by TEXT DEFAULT '',
    flagged_at TEXT DEFAULT '',
    source TEXT DEFAULT 'CCE Call',
    is_active INTEGER DEFAULT 1,
    last_seen_dms_at TEXT DEFAULT '',
    dms_block_count INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_wnr_wrong_phone ON wrong_numbers_registry(wrong_phone, is_active);
CREATE INDEX IF NOT EXISTS idx_wnr_cust ON wrong_numbers_registry(customer_id, is_active);
CREATE INDEX IF NOT EXISTS idx_wnr_reg ON wrong_numbers_registry(reg_no, is_active);
CREATE INDEX IF NOT EXISTS idx_wnr_frame ON wrong_numbers_registry(frame_no, is_active);

CREATE TABLE IF NOT EXISTS phone_audit_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER DEFAULT NULL,
    reg_no TEXT DEFAULT '',
    frame_no TEXT DEFAULT '',
    action_type TEXT NOT NULL,
    old_phone TEXT DEFAULT '',
    new_phone TEXT DEFAULT '',
    call_status TEXT DEFAULT '',
    actor_name TEXT DEFAULT '',
    actor_role TEXT DEFAULT '',
    source TEXT DEFAULT '',
    details_json TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_pah_cust ON phone_audit_history(customer_id, id);
CREATE INDEX IF NOT EXISTS idx_pah_reg ON phone_audit_history(reg_no);
CREATE INDEX IF NOT EXISTS idx_pah_frame ON phone_audit_history(frame_no);
"""


def haversine_km(lat1, lng1, lat2, lng2):
    """Compute great-circle distance in kilometers between two lat/lng pairs."""
    r = 6371.0
    p1 = math.radians(float(lat1))
    p2 = math.radians(float(lat2))
    dp = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lng2) - float(lng1))
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def extract_coords_from_location(loc_str):
    """Extract (lat, lng) floats from a Google Maps URL or raw 'lat,lng' string."""
    s = str(loc_str or "").strip()
    if not s:
        return None
    m = re.search(r"(-?\d{1,3}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)", s)
    if not m:
        return None
    try:
        return (float(m.group(1)), float(m.group(2)))
    except Exception:
        return None


def parse_permissions_list(raw_val):
    """Parse JSON list or CSV of permission keys into a clean list of strings."""
    if isinstance(raw_val, list):
        return [str(x).strip() for x in raw_val if str(x).strip()]
    s = str(raw_val or "").strip()
    if not s:
        return []
    if s.startswith("["):
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                return [str(x).strip() for x in arr if str(x).strip()]
        except Exception:
            pass
    return [x.strip() for x in s.split(",") if x.strip()]


def super_admin_row_by_login(conn, login_id):
    """The super_admin row for a login ID (case-insensitive), or None."""
    key = str(login_id or "").strip().lower()
    if not key:
        return None
    return conn.execute("SELECT * FROM super_admin WHERE LOWER(TRIM(login_id)) = ? LIMIT 1", (key,)).fetchone()


def is_owner_row(row):
    """True when a super_admin row is marked as the portal owner."""
    try:
        return bool(row) and "is_owner" in row.keys() and int(row["is_owner"] or 0) == 1
    except (TypeError, ValueError):
        return False


_INIT_DB_LOCK = threading.Lock()
_INIT_DB_DONE = {"path": None}

# Safe idempotent composite (dealer_code, ...) indexes for multi-dealer speed
_PERF_COMPOSITE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_customers_dc_status ON customers(dealer_code, current_status)",
    "CREATE INDEX IF NOT EXISTS idx_customers_dc_cce ON customers(dealer_code, cce_name)",
    "CREATE INDEX IF NOT EXISTS idx_customers_dc_reg ON customers(dealer_code, reg_no)",
    "CREATE INDEX IF NOT EXISTS idx_customers_dc_frame ON customers(dealer_code, frame_no)",
    "CREATE INDEX IF NOT EXISTS idx_fal_dc_evdate ON followup_activity_logs(dealer_code, event_date)",
    "CREATE INDEX IF NOT EXISTS idx_fal_dc_cust ON followup_activity_logs(dealer_code, customer_id)",
    "CREATE INDEX IF NOT EXISTS idx_sv_dc_jcdate ON service_vehicles(dealer_code, job_card_date)",
    "CREATE INDEX IF NOT EXISTS idx_sv_dc_reg ON service_vehicles(dealer_code, reg_no)",
    "CREATE INDEX IF NOT EXISTS idx_sv_dc_frame ON service_vehicles(dealer_code, frame_no)",
    "CREATE INDEX IF NOT EXISTS idx_pd_dc_cust ON pickup_drop(dealer_code, customer_id)",
    "CREATE INDEX IF NOT EXISTS idx_pd_dc_reg ON pickup_drop(dealer_code, reg_no)",
)


def init_db(force=False):
    """Create/migrate schema once per process (it used to run on almost every request)."""
    if not force and _INIT_DB_DONE["path"] == DB_PATH:
        return
    with _INIT_DB_LOCK:
        if not force and _INIT_DB_DONE["path"] == DB_PATH:
            return
        ran_full = _init_db_impl()
        if not USE_POSTGRES or ran_full:
            _hash_plaintext_passwords()
        _INIT_DB_DONE["path"] = DB_PATH


def _hash_plaintext_passwords():
    """One-time migration: replace any plaintext staff passwords with salted hashes."""
    from security import hash_password, is_password_hashed

    with db_session() as conn:
        for tbl in ("super_admin", "admins", "uploaders", "cces", "advisors", "technicians"):
            try:
                rows = conn.execute(f"SELECT id, password FROM {tbl}").fetchall()
            except sqlite3.Error:
                continue
            for r in rows:
                pw = str(r["password"] or "").strip()
                if pw and not is_password_hashed(pw):
                    conn.execute(f"UPDATE {tbl} SET password = ? WHERE id = ?", (hash_password(pw), r["id"]))


def _init_db_impl():
    """Create SQLite tables, indexes, and seed default PD charge slabs if empty."""
    ensure_sql_data_dir()
    with raw_db_session() as conn:
        if USE_POSTGRES:
            # Fast-path: check base schema & new columns in ONE single round-trip with NO lock!
            try:
                _row_chk = conn.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM information_schema.columns
                         WHERE table_name = 'dealerships' AND column_name IN ('psf_cutoff_date', 'brand', 'sunday_working_mode', 'policy_json')) AS dlr_ok,
                        (SELECT COUNT(*) FROM information_schema.columns
                         WHERE table_name = 'admins' AND column_name IN ('access_mode', 'allowed_dealers_json')) AS adm_ok,
                        (SELECT COUNT(*) FROM information_schema.columns
                         WHERE table_name = 'service_vehicles' AND column_name IN ('service_bay', 'spares_net')) AS sv_ok,
                        (SELECT COUNT(*) FROM information_schema.columns
                         WHERE table_name = 'pickup_drop' AND column_name IN ('drop_duty_card_shared_at', 'drop_duty_card_shared_by')) AS pd_drop_ok,
                        (SELECT COUNT(*) FROM pg_indexes
                         WHERE indexname IN ('uq_psf_cards_dealer_dedup', 'idx_amc_adv')) AS idx_ok,
                        (SELECT COUNT(*) FROM information_schema.tables
                         WHERE table_name = 'call_register_audits') AS cra_ok,
                        (SELECT COUNT(*) FROM information_schema.tables
                         WHERE table_name = 'psf_activity_logs') AS psf_act_ok,
                        (SELECT COUNT(*) FROM pg_indexes
                         WHERE indexname IN ('idx_customers_dc_status', 'idx_fal_dc_evdate', 'idx_sv_dc_jcdate', 'idx_pd_dc_cust')) AS perf_idx_ok
                    """
                ).fetchone()
                _dlr_ok = int(_row_chk["dlr_ok"] or 0)
                _adm_ok = int(_row_chk["adm_ok"] or 0)
                _sv_ok = int(_row_chk["sv_ok"] or 0)
                _pd_drop_ok = int(_row_chk["pd_drop_ok"] or 0)
                _idx_ok = int(_row_chk["idx_ok"] or 0)
                _cra_ok = int(_row_chk["cra_ok"] or 0)
                _psf_act_ok = int(_row_chk["psf_act_ok"] or 0)
                _perf_idx_ok = int(_row_chk["perf_idx_ok"] or 0)
                _base_pg_ready = (_dlr_ok >= 1 and _idx_ok >= 2)
                _new_cols_ok = (_dlr_ok >= 4 and _adm_ok >= 2 and _sv_ok >= 2 and _pd_drop_ok >= 2 and _cra_ok >= 1 and _psf_act_ok >= 1 and _perf_idx_ok >= 4)
                if _base_pg_ready and _new_cols_ok:
                    try:
                        _hyg_lk = conn.execute("SELECT pg_try_advisory_xact_lock(?) AS ok", (7219049,)).fetchone()
                        if _hyg_lk and _hyg_lk["ok"]:
                            run_safe_db_hygiene(conn)
                    except Exception:
                        pass
                    return False
                if _base_pg_ready:
                    try:
                        _mig_lk = conn.execute("SELECT pg_try_advisory_xact_lock(?) AS ok", (7219041,)).fetchone()
                        if not (_mig_lk and _mig_lk["ok"]):
                            return False
                        try:
                            conn.execute("SET LOCAL lock_timeout = '2000'")
                        except Exception:
                            pass
                        for _ddl in (
                            "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS brand TEXT DEFAULT 'TVS'",
                            "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS sunday_working_mode TEXT DEFAULT 'half_day'",
                            "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS sunday_appt_start TEXT DEFAULT '09:00'",
                            "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS sunday_appt_end TEXT DEFAULT '12:00'",
                            "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS sunday_workshop_end TEXT DEFAULT '14:00'",
                            "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS sunday_pd_allowed INTEGER DEFAULT 0",
                            "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS policy_json TEXT DEFAULT '{}'",
                            "ALTER TABLE admins ADD COLUMN IF NOT EXISTS access_mode TEXT DEFAULT 'editable'",
                            "ALTER TABLE admins ADD COLUMN IF NOT EXISTS allowed_dealers_json TEXT DEFAULT '[\"ALL\"]'",
                            "ALTER TABLE super_admin ADD COLUMN IF NOT EXISTS access_mode TEXT DEFAULT 'editable'",
                            "ALTER TABLE super_admin ADD COLUMN IF NOT EXISTS allowed_dealers_json TEXT DEFAULT '[\"ALL\"]'",
                            "ALTER TABLE service_vehicles ADD COLUMN IF NOT EXISTS service_bay TEXT DEFAULT ''",
                            "ALTER TABLE service_vehicles ADD COLUMN IF NOT EXISTS spares_taxable REAL DEFAULT 0",
                            "ALTER TABLE service_vehicles ADD COLUMN IF NOT EXISTS spares_net REAL DEFAULT 0",
                            "ALTER TABLE service_vehicles ADD COLUMN IF NOT EXISTS labour_taxable REAL DEFAULT 0",
                            "ALTER TABLE service_vehicles ADD COLUMN IF NOT EXISTS labour_net REAL DEFAULT 0",
                            "ALTER TABLE service_vehicles ADD COLUMN IF NOT EXISTS bill_items_json TEXT DEFAULT ''",
                            "ALTER TABLE service_vehicles ADD COLUMN IF NOT EXISTS invoice_no TEXT DEFAULT ''",
                            "ALTER TABLE service_vehicles ADD COLUMN IF NOT EXISTS invoice_date TEXT DEFAULT ''",
                            "ALTER TABLE pickup_drop ADD COLUMN IF NOT EXISTS drop_duty_card_shared_at TEXT DEFAULT ''",
                            "ALTER TABLE pickup_drop ADD COLUMN IF NOT EXISTS drop_duty_card_shared_by TEXT DEFAULT ''",
                            "CREATE TABLE IF NOT EXISTS psf_activity_logs (id BIGSERIAL PRIMARY KEY, dealer_code TEXT DEFAULT 'SMM', psf_card_id BIGINT NOT NULL, action_type TEXT DEFAULT '', status_after TEXT DEFAULT '', reason TEXT DEFAULT '', remarks TEXT DEFAULT '', scheduled_date TEXT DEFAULT '', actor_name TEXT DEFAULT '', actor_role TEXT DEFAULT '', created_at TEXT DEFAULT '')",
                            "CREATE INDEX IF NOT EXISTS idx_psf_act_card ON psf_activity_logs(psf_card_id)",
                        ):
                            conn.execute(_ddl)
                        conn.execute(
                            "UPDATE dealerships SET brand = 'Yamaha' WHERE (brand IS NULL OR TRIM(brand) = '' OR brand = 'TVS') AND (UPPER(dealer_code) LIKE '%YASOTHA%' OR UPPER(dealer_code) LIKE '%YAMAHA%' OR UPPER(dealer_code) LIKE '%_YMH')"
                        )
                        for _p_idx_sql in _PERF_COMPOSITE_INDEXES:
                            try:
                                conn.execute(_p_idx_sql)
                            except Exception:
                                pass
                        try:
                            run_safe_db_hygiene(conn)
                        except Exception:
                            pass
                    except Exception:
                        pass
                    return False
            except Exception:
                pass
            conn.execute("SELECT pg_advisory_xact_lock(?)", (7219041,))
        conn.executescript(SCHEMA_SQL)

        pd_cols = {r["name"] for r in conn.execute("PRAGMA table_info(pickup_drop)").fetchall()}
        if "delay_reason" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN delay_reason TEXT DEFAULT ''")
        if "allocated_drop_person" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN allocated_drop_person TEXT DEFAULT ''")
        if "pd_mode" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN pd_mode TEXT DEFAULT 'pair'")
        if "drop_closed_without_otp" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN drop_closed_without_otp INTEGER DEFAULT 0")
        if "drop_close_reason" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN drop_close_reason TEXT DEFAULT ''")
        if "drop_closed_by" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN drop_closed_by TEXT DEFAULT ''")
        if "drop_closed_at" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN drop_closed_at TEXT DEFAULT ''")
        if "mobile_4" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN mobile_4 TEXT DEFAULT ''")
        if "duty_card_shared_at" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN duty_card_shared_at TEXT DEFAULT ''")
        if "duty_card_shared_by" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN duty_card_shared_by TEXT DEFAULT ''")
        if "drop_duty_card_shared_at" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN drop_duty_card_shared_at TEXT DEFAULT ''")
        if "drop_duty_card_shared_by" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN drop_duty_card_shared_by TEXT DEFAULT ''")
        if "duty_card_share_targets_json" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN duty_card_share_targets_json TEXT DEFAULT ''")
        if "confirmed_pickup_phone" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN confirmed_pickup_phone TEXT DEFAULT ''")
        if "duty_link_token" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN duty_link_token TEXT DEFAULT ''")
        if "pickup_otp_msg_sent" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN pickup_otp_msg_sent INTEGER DEFAULT 0")
        if "pickup_otp_msg_sent_at" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN pickup_otp_msg_sent_at TEXT DEFAULT ''")
        if "pickup_otp_msg_sent_by" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN pickup_otp_msg_sent_by TEXT DEFAULT ''")
        if "drop_otp_msg_sent" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN drop_otp_msg_sent INTEGER DEFAULT 0")
        if "drop_otp_msg_sent_at" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN drop_otp_msg_sent_at TEXT DEFAULT ''")
        if "drop_otp_msg_sent_by" not in pd_cols:
            conn.execute("ALTER TABLE pickup_drop ADD COLUMN drop_otp_msg_sent_by TEXT DEFAULT ''")
        try:
            cps_cols = {r["name"] for r in conn.execute("PRAGMA table_info(customer_phone_statuses)").fetchall()}
            if cps_cols and "is_new_dms_number" not in cps_cols:
                conn.execute("ALTER TABLE customer_phone_statuses ADD COLUMN is_new_dms_number INTEGER DEFAULT 0")
        except Exception:
            pass

        ls_cols = {r["name"] for r in conn.execute("PRAGMA table_info(login_sessions)").fetchall()}
        for col_name, col_def in [
            ("code_version", "INTEGER DEFAULT 0"),
            ("device_type", "TEXT DEFAULT 'Desktop'"),
            ("ip_address", "TEXT DEFAULT ''"),
            ("force_logged_out", "INTEGER DEFAULT 0"),
            ("force_logout_reason", "TEXT DEFAULT ''"),
            ("idle_minutes", "REAL DEFAULT 0.0"),
            ("active_minutes", "REAL DEFAULT 0.0"),
        ]:
            if col_name not in ls_cols:
                conn.execute(f"ALTER TABLE login_sessions ADD COLUMN {col_name} {col_def}")

        cust_cols = {r["name"] for r in conn.execute("PRAGMA table_info(customers)").fetchall()}
        for col_name, col_def in [
            ("upload_batch_id", "INTEGER DEFAULT NULL"),
            ("deferred_until", "TEXT DEFAULT ''"),
            ("excluded_90d_reason", "TEXT DEFAULT ''"),
            ("prior_alert_cce", "TEXT DEFAULT ''"),
            ("local_service_date", "TEXT DEFAULT ''"),
            ("not_interested_reason", "TEXT DEFAULT ''"),
            ("psf_source", "TEXT DEFAULT ''"),
            ("psf_rating", "TEXT DEFAULT ''"),
            ("psf_date", "TEXT DEFAULT ''"),
            ("psf_advisor", "TEXT DEFAULT ''"),
            ("psf_technician", "TEXT DEFAULT ''"),
            ("psf_branch", "TEXT DEFAULT ''"),
            ("cross_branch_note", "TEXT DEFAULT ''"),
            ("cce_transfer_note", "TEXT DEFAULT ''"),
            ("temp_assigned_cce", "TEXT DEFAULT ''"),
            ("temp_cce_from", "TEXT DEFAULT ''"),
            ("temp_cce_to", "TEXT DEFAULT ''"),
            ("temp_leave_reason", "TEXT DEFAULT ''"),
            ("first_msg_sent_date", "TEXT DEFAULT ''"),
            ("first_msg_channel", "TEXT DEFAULT ''"),
            ("first_msg_sent_by", "TEXT DEFAULT ''"),
            ("first_appt_created_at", "TEXT DEFAULT ''"),
            ("first_appointment_date", "TEXT DEFAULT ''"),
            ("resched_2_calling_date", "TEXT DEFAULT ''"),
            ("complaint_responsibility", "TEXT DEFAULT ''"),
        ]:
            if col_name not in cust_cols:
                conn.execute(f"ALTER TABLE customers ADD COLUMN {col_name} {col_def}")
        psf_cols = {r["name"] for r in conn.execute("PRAGMA table_info(psf_cards)").fetchall()}
        if "complaint_responsibility" not in psf_cols:
            conn.execute("ALTER TABLE psf_cards ADD COLUMN complaint_responsibility TEXT DEFAULT ''")
        conn.execute(
            """
            UPDATE customers
            SET first_appointment_date = appointment_date,
                first_appt_created_at = COALESCE(NULLIF(TRIM(first_appt_created_at), ''), NULLIF(TRIM(appointment_calling_date), ''), NULLIF(TRIM(f1_date), ''), updated_at, '')
            WHERE TRIM(COALESCE(first_appointment_date, '')) = '' AND TRIM(COALESCE(appointment_date, '')) != ''
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_customers_upload_batch ON customers(upload_batch_id)")

        sa_cols = {r["name"] for r in conn.execute("PRAGMA table_info(super_admin)").fetchall()}
        if "category" not in sa_cols:
            conn.execute("ALTER TABLE super_admin ADD COLUMN category TEXT DEFAULT 'Owner'")
        if "permissions_json" not in sa_cols:
            conn.execute("ALTER TABLE super_admin ADD COLUMN permissions_json TEXT DEFAULT '[\"all\"]'")
        if "official_mobile" not in sa_cols:
            conn.execute("ALTER TABLE super_admin ADD COLUMN official_mobile TEXT DEFAULT ''")
        if "dealer_code" not in sa_cols:
            conn.execute("ALTER TABLE super_admin ADD COLUMN dealer_code TEXT DEFAULT 'ALL'")

        # Multi-Dealership / Multi-Location Isolation: ensure dealer_code column + indexes across ALL tenant tables
        for _t_tbl in sorted(TENANT_TABLES):
            try:
                _t_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({_t_tbl})").fetchall()}
                if _t_cols and "dealer_code" not in _t_cols:
                    conn.execute(f"ALTER TABLE {_t_tbl} ADD COLUMN dealer_code TEXT NOT NULL DEFAULT 'SMM'")
            except Exception:
                pass
        for _idx_tbl in ("customers", "service_vehicles", "pickup_drop", "vehicle_sales", "amc_contracts", "followup_activity_logs", "cces", "advisors", "technicians", "upload_batches"):
            try:
                conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{_idx_tbl}_dealer_code ON {_idx_tbl}(dealer_code)")
            except Exception:
                pass
        for _p_idx_sql in _PERF_COMPOSITE_INDEXES:
            try:
                conn.execute(_p_idx_sql)
            except Exception:
                pass

        # Seed default Shri Murugesan Motor LLP (SMM) dealership if dealerships table is empty
        d_cnt_row = conn.execute("SELECT COUNT(*) AS c FROM dealerships").fetchone()
        if not d_cnt_row or int(d_cnt_row["c"] or 0) == 0:
            import json as _json_dlr
            smm_branches = _json_dlr.dumps([
                {"name": "Rathinam Nagar", "lat": 10.038379, "lng": 77.486997, "radius_km": 8.0, "aliases": ["RN", "Rathinam Nagar", "Theni"]},
                {"name": "Palanichettipatti", "lat": 9.996576, "lng": 77.464349, "radius_km": 6.0, "aliases": ["PCP", "Palanichettipatti", "Pallichettipatti"]},
            ])
            conn.execute(
                """
                INSERT INTO dealerships (dealer_code, showroom_name, location_name, display_name, company_name_tamil, address, official_phone, branches_json, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Active')
                """,
                (
                    "SMM",
                    "Shri Murugesan Motor LLP",
                    "Theni",
                    "Shri Murugesan Motor LLP - Theni",
                    "ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி",
                    "Theni (Rathinam Nagar & Palanichettipatti)",
                    "9976260177",
                    smm_branches,
                ),
            )
        else:
            try:
                import json as _json_dlr_mig
                _smm_row = conn.execute("SELECT branches_json FROM dealerships WHERE dealer_code = 'SMM'").fetchone()
                if _smm_row:
                    _raw_b = _smm_row["branches_json"] if isinstance(_smm_row, dict) or hasattr(_smm_row, "keys") else _smm_row[0]
                    _b_list = _json_dlr_mig.loads(_raw_b or "[]")
                    if any(abs(float(x.get("lat", 0)) - 10.0156) < 1e-4 for x in _b_list if isinstance(x, dict)):
                        _smm_fixed = _json_dlr_mig.dumps([
                            {"name": "Rathinam Nagar", "lat": 10.038379, "lng": 77.486997, "radius_km": 8.0, "aliases": ["RN", "Rathinam Nagar", "Theni"]},
                            {"name": "Palanichettipatti", "lat": 9.996576, "lng": 77.464349, "radius_km": 6.0, "aliases": ["PCP", "Palanichettipatti", "Pallichettipatti"]},
                        ])
                        conn.execute("UPDATE dealerships SET branches_json = ? WHERE dealer_code = 'SMM'", (_smm_fixed,))
            except Exception:
                pass
        if "is_owner" not in sa_cols:
            # Owner accounts can only be edited by themselves and can never be removed through the portal.
            conn.execute("ALTER TABLE super_admin ADD COLUMN is_owner INTEGER DEFAULT 0")

        adm_cols = {r["name"] for r in conn.execute("PRAGMA table_info(admins)").fetchall()}
        if "permissions_json" not in adm_cols:
            conn.execute("ALTER TABLE admins ADD COLUMN permissions_json TEXT DEFAULT '[]'")
        if "official_mobile" not in adm_cols:
            conn.execute("ALTER TABLE admins ADD COLUMN official_mobile TEXT DEFAULT ''")

        for tbl_staff in ("cces", "advisors", "uploaders"):
            t_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl_staff})").fetchall()}
            if "official_mobile" not in t_cols:
                conn.execute(f"ALTER TABLE {tbl_staff} ADD COLUMN official_mobile TEXT DEFAULT ''")
            conn.execute(
                f"UPDATE {tbl_staff} SET official_mobile = mobile WHERE TRIM(COALESCE(official_mobile, '')) = '' AND TRIM(COALESCE(mobile, '')) != ''"
            )
        for tbl_dms in ("advisors", "technicians"):
            d_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl_dms})").fetchall()}
            if "dms_aliases" not in d_cols:
                conn.execute(f"ALTER TABLE {tbl_dms} ADD COLUMN dms_aliases TEXT DEFAULT ''")
            if tbl_dms == "advisors" and "pd_category" not in d_cols:
                conn.execute("ALTER TABLE advisors ADD COLUMN pd_category TEXT DEFAULT 'Both'")
        cce_cols = {r["name"] for r in conn.execute("PRAGMA table_info(cces)").fetchall()}
        if "is_left" not in cce_cols:
            conn.execute("ALTER TABLE cces ADD COLUMN is_left INTEGER DEFAULT 0")
        conn.execute(
            "UPDATE admins SET official_mobile = mobile WHERE TRIM(COALESCE(official_mobile, '')) = '' AND TRIM(COALESCE(mobile, '')) != ''"
        )

        upl_cols = {r["name"] for r in conn.execute("PRAGMA table_info(uploaders)").fetchall()}
        if "allow_followup_dashboard" not in upl_cols:
            conn.execute("ALTER TABLE uploaders ADD COLUMN allow_followup_dashboard INTEGER DEFAULT 0")
        if "cce_scope_json" not in upl_cols:
            conn.execute("ALTER TABLE uploaders ADD COLUMN cce_scope_json TEXT DEFAULT '[]'")

        pm_cols = {r["name"] for r in conn.execute("PRAGMA table_info(portal_messages)").fetchall()}
        if "recipient_role" not in pm_cols:
            conn.execute("ALTER TABLE portal_messages ADD COLUMN recipient_role TEXT DEFAULT 'cce'")

        sv_cols = {r["name"] for r in conn.execute("PRAGMA table_info(service_vehicles)").fetchall()}
        for col_name, col_def in [
            ("upload_batch_id", "INTEGER DEFAULT NULL"),
            ("jc_no", "TEXT DEFAULT ''"),
            ("jc_status", "TEXT DEFAULT ''"),
            ("jc_closed_time", "TEXT DEFAULT ''"),
            ("veh_in_time", "TEXT DEFAULT ''"),
            ("veh_out_time", "TEXT DEFAULT ''"),
            ("delivery_date", "TEXT DEFAULT ''"),
            ("has_s904", "INTEGER DEFAULT 0"),
            ("sale_date", "TEXT DEFAULT ''"),
            ("advisor_name", "TEXT DEFAULT ''"),
            ("technician_name", "TEXT DEFAULT ''"),
            ("service_mode", "TEXT DEFAULT ''"),
            ("convenience_mode", "TEXT DEFAULT ''"),
            ("invoiced_parts", "REAL DEFAULT 0"),
            ("invoiced_labour", "REAL DEFAULT 0"),
            ("total_bill", "REAL DEFAULT 0"),
            ("parts_discount", "REAL DEFAULT 0"),
            ("labour_disc", "REAL DEFAULT 0"),
            ("header_disc", "REAL DEFAULT 0"),
            ("is_amc", "TEXT DEFAULT ''"),
            ("psf_rating", "TEXT DEFAULT ''"),
            ("psf_status", "TEXT DEFAULT ''"),
            ("psf_date", "TEXT DEFAULT ''"),
            ("psf_remarks", "TEXT DEFAULT ''"),
            ("appoint_date", "TEXT DEFAULT ''"),
            ("appointment_no", "TEXT DEFAULT ''"),
            ("customer_mobile_1", "TEXT DEFAULT ''"),
            ("customer_mobile_2", "TEXT DEFAULT ''"),
            ("customer_mobile_3", "TEXT DEFAULT ''"),
            ("customer_mobile_4", "TEXT DEFAULT ''"),
            ("resolved_branch", "TEXT DEFAULT ''"),
            ("sheet_type", "TEXT DEFAULT ''"),
            ("inflow_date", "TEXT DEFAULT ''"),
            ("is_pdi", "INTEGER DEFAULT 0"),
            ("has_s604", "INTEGER DEFAULT 0"),
            ("has_s605", "INTEGER DEFAULT 0"),
            ("job_completed_at", "TEXT DEFAULT ''"),
            ("spares_taxable", "REAL DEFAULT 0"),
            ("spares_net", "REAL DEFAULT 0"),
            ("labour_taxable", "REAL DEFAULT 0"),
            ("labour_net", "REAL DEFAULT 0"),
            ("bill_items_json", "TEXT DEFAULT ''"),
            ("invoice_no", "TEXT DEFAULT ''"),
            ("invoice_date", "TEXT DEFAULT ''"),
            ("service_bay", "TEXT DEFAULT ''"),
        ]:
            if col_name not in sv_cols:
                conn.execute(f"ALTER TABLE service_vehicles ADD COLUMN {col_name} {col_def}")
        conn.execute("UPDATE service_vehicles SET has_s604 = 1 WHERE sheet_type = 'S604' AND COALESCE(has_s604, 0) = 0")
        conn.execute("UPDATE service_vehicles SET has_s605 = 1 WHERE sheet_type = 'S605' AND COALESCE(has_s605, 0) = 0")
        # Heal S904-only rows that previously stored Technician JC End Time in jc_closed_time (false delivery)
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
        # Normalize abbreviated Running Repair labels ('R Repair', 'R/Repair', etc.) so they never fall into Paid Service
        conn.execute(
            """
            UPDATE service_vehicles
            SET service_type = 'Running Repair',
                service_category = 'Paid Service'
            WHERE LOWER(TRIM(COALESCE(service_type, ''))) IN ('r repair', 'r/repair', 'r-repair', 'r.repair', 'rrepair', 'r / repair', 'running rep')
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sv_upload_batch ON service_vehicles(upload_batch_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sv_sheet_type ON service_vehicles(sheet_type)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sv_inflow_date ON service_vehicles(inflow_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sv_jc_date ON service_vehicles(job_card_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sv_jc_no ON service_vehicles(jc_no)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sv_frame_no ON service_vehicles(frame_no)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sv_reg_no ON service_vehicles(reg_no)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cust_frame_no ON customers(frame_no)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cust_reg_no ON customers(reg_no)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cust_cce_name ON customers(cce_name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cust_cce_nocase ON customers(cce_name COLLATE NOCASE)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cust_status_nocase ON customers(current_status COLLATE NOCASE)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sv_jc_closed ON service_vehicles(has_s604, has_s605, job_card_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fal_date_cce ON followup_activity_logs(event_date, cce_name COLLATE NOCASE)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_customers_status_cce ON customers(current_status, cce_name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sv_jc_date_id ON service_vehicles(job_card_date, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_customers_actual_svc_dt ON customers(actual_service_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pd_cust_status ON pickup_drop(customer_id, pickup_status, drop_status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cust_parent_id ON customers(parent_customer_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_psf_customer_id ON psf_cards(customer_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pm_customer_id ON portal_messages(customer_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bra_customer_id ON blacklisted_reentry_audit(customer_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tr_customer_id ON transfer_requests(customer_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_coa_customer_id ON cce_overtake_alerts(customer_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mal_customer_id ON misuse_audit_logs(customer_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cust_status_br_cce ON customers(current_status, branch, cce_name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sv_jc_date_br ON service_vehicles(job_card_date, branch)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_psf_status_adv ON psf_cards(status, advisor_name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fal_event_cust ON followup_activity_logs(event_date, customer_id, action_type)")

        # Seed default Service Schedule Master (insert any missing model_keyword)
        default_scheds = [
            ("XL100", "TVS XL100", "moped", 0, 90, 3000, [[30, 750, "First Free Service"], [90, 3000, "Second Free Service"], [180, 6000, "Third Free Service"]]),
            ("ZEST", "TVS Zest 110", "scooter", 0, 120, 6000, [[60, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
            ("JUPITER 125", "TVS Jupiter 125", "scooter", 0, 120, 6000, [[60, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
            ("JUPITER", "TVS Jupiter 110", "scooter", 0, 120, 6000, [[60, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
            ("NTORQ 150", "TVS Ntorq 150", "scooter", 0, 120, 6000, [[60, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
            ("NTORQ", "TVS Ntorq 125", "scooter", 0, 120, 6000, [[60, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
            ("SPORT", "TVS Sport", "motorcycle", 0, 120, 3000, [[30, 750, "First Free Service"], [90, 3000, "Second Free Service"], [180, 6000, "Third Free Service"], [270, 9000, "Fourth Free Service"], [365, 12000, "Fifth Free Service"]]),
            ("STAR CITY", "TVS Star City+", "motorcycle", 0, 120, 3000, [[30, 750, "First Free Service"], [90, 3000, "Second Free Service"], [180, 6000, "Third Free Service"], [270, 9000, "Fourth Free Service"], [365, 12000, "Fifth Free Service"]]),
            ("RADEON", "TVS Radeon", "motorcycle", 0, 120, 6000, [[30, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
            ("APACHE", "TVS Apache", "motorcycle", 0, 120, 6000, [[30, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
            ("RAIDER", "TVS Raider", "motorcycle", 0, 120, 6000, [[30, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
            ("RONIN", "TVS Ronin", "motorcycle", 0, 120, 6000, [[30, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
            ("IQUBE", "TVS iQube", "ev", 1, 120, 4000, []),
            ("ORBITER", "TVS Orbiter", "ev", 1, 120, 4000, []),
            ("MOTORCYCLE_DEFAULT", "TVS Motorcycle", "motorcycle", 0, 120, 6000, [[30, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
        ]
        for kw, fam, cat, ev, pdays, pkm, steps in default_scheds:
            if not conn.execute("SELECT id FROM service_schedule_master WHERE model_keyword = ?", (kw,)).fetchone():
                conn.execute(
                    "INSERT INTO service_schedule_master (model_keyword, model_family, category, is_ev, paid_days, paid_km, free_steps_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (kw, fam, cat, ev, pdays, pkm, json.dumps(steps)),
                )
        # Sync existing DB rows to the new rule: only Sport & Star City+ have 5 Free Services; EV has 0; others have 3
        for kw_upd, pd_upd, pk_upd, st_upd in [
            ("ZEST", 120, 6000, [[60, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
            ("RADEON", 120, 6000, [[30, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
            ("APACHE", 120, 6000, [[30, 750, "First Free Service"], [180, 6000, "Second Free Service"], [365, 12000, "Third Free Service"]]),
        ]:
            conn.execute(
                "UPDATE service_schedule_master SET paid_days = ?, paid_km = ?, free_steps_json = ? WHERE UPPER(model_keyword) = ?",
                (pd_upd, pk_upd, json.dumps(st_upd), kw_upd),
            )
        conn.execute("UPDATE service_schedule_master SET free_steps_json = '[]' WHERE is_ev = 1 OR UPPER(model_keyword) IN ('IQUBE', 'ORBITER')")

        # Seed default Built-in Message Templates (insert any missing template_key)
        if True:
            builtin_tpls = [
                (
                    "1st_free_petrol",
                    "1st Free Service 7-Day Reminder (Petrol)",
                    "Customer",
                    "1st_free_petrol",
                    "வணக்கம் {customer_name} அவர்களே,\n\nமுருகேசன் மோட்டார் எல்எல்பி சார்பாகத் தாங்கள் எங்களிடம் {model} வாகனம் வாங்கியதற்கு மனமார்ந்த நன்றி!\n\nதங்களது {model} வாகனத்தின் இன்ஜின் நீண்ட காலம் சிறப்பாகவும், நல்ல மைலேஜுடனும் இயங்க முதல் சர்வீஸ் மிகவும் முக்கியம். இதில் இன்ஜின் ஆயில் மாற்றுவதால் வாகனத்தின் பெர்ஃபார்மன்ஸ் சிறப்பாக இருக்கும்.\n\n• சர்வீஸ் பார்க்க வேண்டிய கடைசி தேதி: {due_date}\n• கிலோமீட்டர் வரம்பு: {cutoff_km} km-க்குள்\n\nகிலோமீட்டர் அல்லது மாதம் — இவற்றில் எது முதலில் வருகிறதோ அதற்குள் சர்வீஸுக்கு வர வேண்டும். குறிப்பிட்ட கிலோமீட்டர் அல்லது மாதம் கடந்துவிட்டால், முதல் இலவச சர்வீஸை (Free Service) என்ட்ரி செய்ய இயலாது என்பதைத் தாழ்மையுடன் தெரிவித்துக் கொள்கிறோம்.\n\nசர்வீஸுக்கு வருவதற்கு முன்பே கீழ்க்கண்ட லிங்க் மூலமாகவோ அல்லது எங்களது மொபைல் நம்பருக்குத் தொடர்பு கொண்டோ அப்பாயின்மென்ட் புக்கிங் செய்து கொண்டு வாகனத்தைக் கொண்டு வரவும்:\n{appointment_link}\n\nநன்றி!\n{cce_name} ({cce_mobile})\nமுருகேசன் மோட்டார் எல்எல்பி — TVS அங்கீகரிக்கப்பட்ட சர்வீஸ் மையம்",
                ),
                (
                    "1st_free_ev",
                    "1st Periodic Service 7-Day Reminder (EV)",
                    "Customer",
                    "1st_free_ev",
                    "வணக்கம் {customer_name} அவர்களே,\n\nமுருகேசன் மோட்டார் எல்எல்பி சார்பாகத் தாங்கள் எங்களிடம் {model} வாகனம் வாங்கியதற்கு மனமார்ந்த நன்றி!\n\nதங்களது {model} வாகனத்தின் பேட்டரி மற்றும் எலெக்ட்ரிக் பாகங்கள் நீண்ட காலம் சிறப்பாகவும், நல்ல ரேஞ்சுடனும் இயங்க முதல் சர்வீஸ் மிகவும் முக்கியம்.\n\n• சர்வீஸ் பார்க்க வேண்டிய கடைசி தேதி: {due_date}\n• கிலோமீட்டர் வரம்பு: {cutoff_km} km-க்குள்\n\nசர்வீஸுக்கு வருவதற்கு முன்பே கீழ்க்கண்ட லிங்க் மூலமாகவோ அல்லது எங்களது மொபைல் நம்பருக்குத் தொடர்பு கொண்டோ அப்பாயின்மென்ட் புக்கிங் செய்து கொண்டு வாகனத்தைக் கொண்டு வரவும்:\n{appointment_link}\n\nநன்றி!\n{cce_name} ({cce_mobile})\nமுருகேசன் மோட்டார் எல்எல்பி — TVS அங்கீகரிக்கப்பட்ட சர்வீஸ் மையம்",
                ),
                (
                    "appt_confirmed",
                    "Appointment Confirmed (Customer)",
                    "Customer",
                    "appt_confirmed",
                    "வணக்கம் {customer_name} அவர்களே, உங்கள் {model} ({vehicle_no}) வாகனத்திற்கான சர்வீஸ் அப்பாயின்மென்ட் {appointment_date} {appointment_time}-க்கு {branch} கிளையில் உறுதி செய்யப்பட்டுள்ளது. நன்றி! - {cce_name} ({cce_mobile})",
                ),
                (
                    "appt_rescheduled",
                    "Appointment Rescheduled (Customer)",
                    "Customer",
                    "appt_rescheduled",
                    "வணக்கம் {customer_name} அவர்களே, உங்கள் {model} ({vehicle_no}) வாகனத்திற்கான சர்வீஸ் அப்பாயின்மென்ட் {appointment_date} {appointment_time}-க்கு மாற்றப்பட்டுள்ளது. நன்றி! - {cce_name} ({cce_mobile})",
                ),
                (
                    "in_followup_not_contactable",
                    "In Follow-up / 1st Follow-up Not Contactable",
                    "Customer",
                    "in_followup_not_contactable",
                    "வணக்கம் {customer_name} அவர்களே, தங்களது {model} ({vehicle_no}) வாகனத்திற்கான சர்வீஸ் நினைவூட்டலுக்காக {cce_name} ({cce_mobile}) தொடர்பு கொள்ள முயற்சித்தோம். தயவுசெய்து சர்வீஸ் அப்பாயின்ட்மென்ட் பதிவு செய்ய எங்களைத் தொடர்பு கொள்ளவும் அல்லது கீழ்க்கண்ட லிங்க் மூலம் புக்கிங் செய்யவும்:\n{appointment_link}\n\nநன்றி, ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி.",
                ),
                (
                    "appt_rescheduled_final",
                    "Appointment Rescheduled (2nd / Final Reschedule)",
                    "Customer",
                    "appt_rescheduled_final",
                    "அன்பார்ந்த {customer_name} அவர்களே, தங்களது வாகனம் {model} {vehicle_no} வாகனத்திற்கான சர்வீஸ் அப்பாயின்ட்மென்ட் {due_date} தேதியிலிருந்து தாங்கள் கேட்டுக்கொண்டபடி {appointment_date} {appointment_time} தேதிக்கு மாற்றப்பட்டுள்ளது. இதற்குப் பிறகு தங்களது சர்வீஸ் அப்பாயின்ட்மென்ட்டை மேலும் நீட்டிக்க முடியாது என்பதை வருத்தத்துடன் தெரிவித்துக் கொள்கிறோம். வேறு ஏதேனும் தகவல் தேவைப்பட்டால் {cce_mobile} இந்த எண்ணைத் தொடர்பு கொள்ளவும்.\n\nநன்றி, ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி.",
                ),
                (
                    "appt_not_contactable_1st",
                    "Appointment Not Contactable (1st Reschedule)",
                    "Customer",
                    "appt_not_contactable_1st",
                    "அன்பார்ந்த {customer_name} அவர்களே, தங்களது வாகனம் {model} {vehicle_no} சர்வீஸிற்காக {due_date} அன்று வருவீர்கள் என அப்பாயின்ட்மென்ட் செய்யப்பட்டிருந்தது. ஆனால் தாங்கள் குறிப்பிட்டபடி சர்வீஸிற்கு வரவில்லை. தாங்கள் தொடர்புகொள்ள இயலாத காரணத்தினால், தங்களது வாகனத்திற்கான சர்வீஸ் அப்பாயின்ட்மென்ட் {appointment_date} தேதிக்கு மாற்றி அமைக்கப்பட்டுள்ளது. வேறு ஏதேனும் தகவல் தேவைப்பட்டால் {cce_mobile} இந்த எண்ணைத் தொடர்பு கொள்ளவும்.\n\nநன்றி, ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி.",
                ),
                (
                    "appt_not_contactable_2nd",
                    "Appointment Not Contactable (2nd / Final Reschedule)",
                    "Customer",
                    "appt_not_contactable_2nd",
                    "அன்பார்ந்த {customer_name} அவர்களே, தங்களது வாகனம் {model} {vehicle_no} சர்வீஸிற்காக {due_date} அன்று வருவீர்கள் என அப்பாயின்ட்மென்ட் செய்யப்பட்டிருந்தது. ஆனால் தாங்கள் குறிப்பிட்டபடி சர்வீஸிற்கு வரவில்லை. தாங்கள் தொடர்புகொள்ள இயலாத காரணத்தினால், தங்களது வாகனத்திற்கான சர்வீஸ் அப்பாயின்ட்மென்ட் {appointment_date} தேதிக்கு மாற்றி அமைக்கப்பட்டுள்ளது. இதற்குப் பிறகு தங்களது சர்வீஸ் அப்பாயின்ட்மென்ட்டை மேலும் நீட்டிக்க முடியாது என்பதை வருத்தத்துடன் தெரிவித்துக் கொள்கிறோம். வேறு ஏதேனும் தகவல் தேவைப்பட்டால் {cce_mobile} இந்த எண்ணைத் தொடர்பு கொள்ளவும்.\n\nநன்றி, ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி.",
                ),
                (
                    "appt_dropped_cancelled",
                    "Appointment Dropped / Cancelled",
                    "Customer",
                    "appt_dropped_cancelled",
                    "அன்பார்ந்த {customer_name} அவர்களே, தங்களது வாகனம் {model} {vehicle_no} வாகனத்திற்கான சர்வீஸ் அப்பாயின்ட்மென்ட் {due_date} தேதியில் செய்யப்பட்டிருந்தது. தாங்கள் வர முடியாத காரணத்தினால் தங்களது அப்பாயின்ட்மென்ட்டை மேலும் நீட்டிக்க முடியாது என்பதை வருத்தத்துடன் தெரிவித்துக் கொள்கிறோம். தாங்கள் சர்வீஸுக்கு வருவதற்கு முன் {cce_mobile} இந்த எண்ணைத் தொடர்பு கொள்ளவும் அல்லது கீழே உள்ள லிங்கை பயன்படுத்தி தாங்கள் விரும்பிய தேதியில் சர்வீஸ் புக்கிங் செய்து கொள்ளவும்:\n{appointment_link}\n\nநன்றி, ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி.",
                ),
                (
                    "appt_max_resched_drop",
                    "2nd Reschedule Max Limit Drop",
                    "Customer",
                    "appt_max_resched_drop",
                    "அன்பார்ந்த {customer_name} அவர்களே, தங்களது வாகனம் {model} {vehicle_no} வாகனத்திற்கான சர்வீஸ் அப்பாயின்ட்மென்ட் {due_date} என மாற்றப்பட்டிருந்தது. இதற்குப் பிறகு தங்களது சர்வீஸ் அப்பாயின்ட்மென்ட்டை மேலும் நீட்டிக்க முடியாது என்பதை வருத்தத்துடன் தெரிவித்துக் கொள்கிறோம். தாங்கள் சர்வீஸுக்கு வருவதற்கு முன் {cce_mobile} இந்த எண்ணைத் தொடர்பு கொள்ளவும் அல்லது கீழே உள்ள லிங்கை பயன்படுத்தி தாங்கள் விரும்பிய தேதியில் சர்வீஸ் புக்கிங் செய்து கொள்ளவும்:\n{appointment_link}\n\nநன்றி, ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி.",
                ),
                (
                    "pd_otp_confirmed",
                    "Pickup & Drop Confirmed + OTP (Customer)",
                    "Customer",
                    "pd_otp_confirmed",
                    "அன்பார்ந்த {customer_name} அவர்களே, தங்களது வாகனம் {model} {vehicle_no} சர்வீஸிற்கான பிக்கப் & டிராப் புக்கிங் {branch} கிளையில் உறுதி செய்யப்பட்டது. மேலும் விவரங்களுக்கு {cce_mobile} எண்ணைத் தொடர்பு கொள்ளவும்.\n\nநன்றி, ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி.",
                ),
                (
                    "pd_pickup_advisor",
                    "Pickup OTP Verified Alert (Advisor)",
                    "Advisor",
                    "pd_pickup_advisor",
                    "அன்பார்ந்த {advisor_name} அவர்களே,\nவாகனம் {model} ({vehicle_no}) பிக்கப் செய்யப்பட்டு OTP உறுதி செய்யப்பட்டது.\nஇந்த வாகனம் Job Card உருவாக்க உங்கள் பெயரில் ஒதுக்கப்பட்டுள்ளது (Customer: {customer_name}, கிளை: {branch}).\nவாகனம் ஷோரூமிற்கு வந்தவுடன் உடனடியாக Job Card உருவாக்கவும்.\n\n- ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி.",
                ),
                (
                    "pd_pickup_customer",
                    "Pickup OTP Verified Confirmation (Customer)",
                    "Customer",
                    "pd_pickup_customer",
                    "அன்பார்ந்த {customer_name} அவர்களே,\nதங்களது வாகனம் {model} {vehicle_no} பிக்கப் செய்யப்பட்டு OTP உறுதி செய்யப்பட்டது.\nவாகனம் ஷோரூமிற்கு வந்தவுடன் எங்களது சர்வீஸ் அட்வைசர் {advisor_name} தங்களைத் தொடர்பு கொள்வார்.\n\nநன்றி, ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி.",
                ),
                (
                    "staff_s605_alert",
                    "S605 Zero Billing & <=30m Alert (Staff)",
                    "Admin / Super Admin",
                    "staff_s605_alert",
                    "S605 Upload Alert: Zero Billing & <=30m Delivery summary for {branch} on {due_date}.",
                ),
                (
                    "psf_not_contactable",
                    "PSF Complaint Not Contactable (Customer)",
                    "Customer",
                    "psf_not_contactable",
                    "வணக்கம் {customer_name} அவர்களே, தங்களது {model} ({vehicle_no}) வாகனத்தின் சர்வீஸ் குறித்த தங்களது கருத்தைத் தொடர்ந்து பேச எங்களது சர்வீஸ் அட்வைசர் {advisor_name} தொடர்பு கொள்ள முயற்சித்தோம். தயவுசெய்து மீண்டும் சர்வீஸ் மையத்தைத் தொடர்பு கொள்ளவும் அல்லது கீழ்க்கண்ட லிங்க் மூலம் முன்பதிவு செய்யவும்:\n{appointment_link}\n\nநன்றி, ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி.",
                ),
                (
                    "psf_callback_freepd",
                    "PSF Call Back / Free Pickup & Drop Link (Customer)",
                    "Customer",
                    "psf_callback_freepd",
                    "வணக்கம் {customer_name} அவர்களே, தங்களது {model} ({vehicle_no}) வாகனத்தின் சர்வீஸ் புகாரைச் சரிசெய்ய எங்கள் சர்வீஸ் மையத்தில் இலவச பிக்கப் & டிராப் (Free of Cost) வசதி உள்ளது. தாங்கள் விரும்பும் தேதி & நேரத்தைத் தேர்வு செய்ய:\n{appointment_link}\n\nநன்றி, {advisor_name} — ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி.",
                ),
                (
                    "psf_appt_confirmed",
                    "PSF Appointment Confirmed (Customer)",
                    "Customer",
                    "psf_appt_confirmed",
                    "வணக்கம் {customer_name} அவர்களே, தங்களது {model} ({vehicle_no}) வாகனத்தின் புகார் சரிசெய்ய {appointment_date} அன்று {branch} கிளையில் PSF அப்பாயின்ட்மென்ட் உறுதி செய்யப்பட்டுள்ளது. நன்றி! - {advisor_name}",
                ),
                (
                    "psf_tech_complaint",
                    "PSF Complaint Alert (Technician - No Phone No)",
                    "Technician",
                    "psf_tech_complaint",
                    "வணக்கம் {technician_name},\nகடந்த {due_date} அன்று தாங்கள் சர்வீஸ் செய்த {vehicle_no} ({model}) வாகனத்திற்கு வாடிக்கையாளர் {customer_name} PSF புகார் தெரிவித்துள்ளார்.\n• புகார்: {complaint_text}\n• Advisor {advisor_name} ஃபாலோ-அப் செய்து வருகிறார்.\nவண்டி வந்தவுடன் இப்புகாரை முழுமையாகச் சரிசெய்து கொடுக்குமாறு கேட்டுக்கொள்கிறோம்.",
                ),
                (
                    "psf_tech_appt",
                    "PSF Appointment Confirmed Alert (Technician - No Phone No)",
                    "Technician",
                    "psf_tech_appt",
                    "வணக்கம் {technician_name},\nPSF புகார் சரிசெய்ய {vehicle_no} ({model}) வாகனம் {appointment_date} அன்று {branch} கிளைக்கு வருகிறது.\n• சரிசெய்ய வேண்டிய புகார்: {complaint_text}\n• Advisor: {advisor_name}\nதயவுசெய்து முன்னுரிமை கொடுத்து முழுமையாகச் சரிசெய்து கொடுக்கவும்.",
                ),
            ]
            for tkey, title, trole, tstage, body in builtin_tpls:
                if not conn.execute("SELECT id FROM message_templates WHERE template_key = ?", (tkey,)).fetchone():
                    conn.execute(
                        "INSERT INTO message_templates (template_key, title, target_role, trigger_stage, body, is_active, is_builtin, updated_by) VALUES (?, ?, ?, ?, ?, 1, 1, 'System')",
                        (tkey, title, trole, tstage, body),
                    )

        psf_cols = {r["name"] for r in conn.execute("PRAGMA table_info(psf_cards)").fetchall()}
        for pcol, pdef in [
            ("original_advisor", "TEXT DEFAULT ''"),
            ("is_relieved_advisor", "INTEGER DEFAULT 0"),
            ("delivery_date", "TEXT DEFAULT ''"),
            ("psf_appointment_date", "TEXT DEFAULT ''"),
            ("callback_date", "TEXT DEFAULT ''"),
            ("not_contacted_count", "INTEGER DEFAULT 0"),
            ("not_contacted_reason", "TEXT DEFAULT ''"),
            ("first_followup_at", "TEXT DEFAULT ''"),
            ("last_followup_at", "TEXT DEFAULT ''"),
            ("rework_jc_no", "TEXT DEFAULT ''"),
            ("rework_jc_date", "TEXT DEFAULT ''"),
            ("rework_jc_closed_at", "TEXT DEFAULT ''"),
            ("closure_reason", "TEXT DEFAULT ''"),
            ("closure_remarks", "TEXT DEFAULT ''"),
            ("admin_approval_status", "TEXT DEFAULT ''"),
            ("admin_approved_by", "TEXT DEFAULT ''"),
            ("is_repeat_complaint", "INTEGER DEFAULT 0"),
            ("pd_required", "TEXT DEFAULT 'No'"),
            ("pd_id", "INTEGER DEFAULT NULL"),
            ("assigned_cce", "TEXT DEFAULT ''"),
            ("sla_deadline_at", "TEXT DEFAULT ''"),
            ("remarks", "TEXT DEFAULT ''"),
        ]:
            if pcol not in psf_cols:
                conn.execute(f"ALTER TABLE psf_cards ADD COLUMN {pcol} {pdef}")
        if "delivery_date" in psf_cols or "delivery_date" in {r["name"] for r in conn.execute("PRAGMA table_info(psf_cards)").fetchall()}:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_psf_del_date ON psf_cards(delivery_date, status)")
        pb_cols = {r[1] for r in conn.execute("PRAGMA table_info(portal_broadcasts)").fetchall()}
        if "target_roles" not in pb_cols:
            conn.execute("ALTER TABLE portal_broadcasts ADD COLUMN target_roles TEXT DEFAULT 'all'")

        seed_default_role_permissions_matrix(conn)

        # Ensure dealerships has psf_cutoff_date and brand columns
        try:
            if USE_POSTGRES:
                has_psf_cut = conn.execute(
                    "SELECT 1 FROM information_schema.columns WHERE table_name = 'dealerships' AND column_name = 'psf_cutoff_date'"
                ).fetchone()
                has_brand_col = conn.execute(
                    "SELECT 1 FROM information_schema.columns WHERE table_name = 'dealerships' AND column_name = 'brand'"
                ).fetchone()
            else:
                dlr_cols = {r["name"] for r in conn.execute("PRAGMA table_info(dealerships)").fetchall()}
                has_psf_cut = "psf_cutoff_date" in dlr_cols
                has_brand_col = "brand" in dlr_cols
            if not has_psf_cut:
                conn.execute("ALTER TABLE dealerships ADD COLUMN psf_cutoff_date TEXT DEFAULT '2026-12-01'")
            if not has_brand_col:
                conn.execute("ALTER TABLE dealerships ADD COLUMN brand TEXT DEFAULT 'TVS'")
            for _sc, _sdef in (
                ("sunday_working_mode", "TEXT DEFAULT 'half_day'"),
                ("sunday_appt_start", "TEXT DEFAULT '09:00'"),
                ("sunday_appt_end", "TEXT DEFAULT '12:00'"),
                ("sunday_workshop_end", "TEXT DEFAULT '14:00'"),
                ("sunday_pd_allowed", "INTEGER DEFAULT 0"),
                ("policy_json", "TEXT DEFAULT '{}'"),
            ):
                if USE_POSTGRES:
                    conn.execute(f"ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS {_sc} {_sdef}")
                elif _sc not in dlr_cols:
                    conn.execute(f"ALTER TABLE dealerships ADD COLUMN {_sc} {_sdef}")
            for _atbl in ("admins", "super_admin"):
                _acols = set() if USE_POSTGRES else {r["name"] for r in conn.execute(f"PRAGMA table_info({_atbl})").fetchall()}
                for _ac, _adef in (
                    ("access_mode", "TEXT DEFAULT 'editable'"),
                    ("allowed_dealers_json", "TEXT DEFAULT '[\"ALL\"]'"),
                ):
                    if USE_POSTGRES:
                        conn.execute(f"ALTER TABLE {_atbl} ADD COLUMN IF NOT EXISTS {_ac} {_adef}")
                    elif _ac not in _acols:
                        conn.execute(f"ALTER TABLE {_atbl} ADD COLUMN {_ac} {_adef}")
            conn.execute(
                "UPDATE dealerships SET brand = 'Yamaha' WHERE (brand IS NULL OR TRIM(brand) = '' OR brand = 'TVS') AND (UPPER(dealer_code) LIKE '%YASOTHA%' OR UPPER(dealer_code) LIKE '%YAMAHA%' OR UPPER(dealer_code) LIKE '%_YMH')"
            )
        except Exception:
            pass

        # Ensure pd_charge_slabs uniqueness is per (dealer_code, vehicle_condition), not global vehicle_condition
        try:
            if USE_POSTGRES:
                for _tbl, _con in (
                    ("pd_charge_slabs", "pd_charge_slabs_vehicle_condition_key"),
                    ("service_vehicles", "service_vehicles_dedup_key_key"),
                    ("psf_cards", "psf_cards_dedup_key_key"),
                    ("vehicle_sales", "vehicle_sales_frame_no_key"),
                    ("advisors", "advisors_name_key"),
                    ("technicians", "technicians_name_key"),
                    ("cces", "cces_name_key"),
                    ("admins", "admins_login_id_key"),
                    ("uploaders", "uploaders_name_key"),
                    ("service_schedule_master", "service_schedule_master_model_keyword_key"),
                    ("allocation_selections", "allocation_selections_scope_key_key"),
                ):
                    if conn.execute("SELECT 1 FROM pg_constraint WHERE conname = ?", (_con,)).fetchone():
                        conn.execute(f"ALTER TABLE {_tbl} DROP CONSTRAINT IF EXISTS {_con}")
                for _idx_name, _idx_sql in (
                    ("uq_pd_charge_slabs_dealer_cond", "CREATE UNIQUE INDEX IF NOT EXISTS uq_pd_charge_slabs_dealer_cond ON pd_charge_slabs (dealer_code, vehicle_condition)"),
                    ("uq_service_vehicles_dealer_dedup", "CREATE UNIQUE INDEX IF NOT EXISTS uq_service_vehicles_dealer_dedup ON service_vehicles (dealer_code, dedup_key)"),
                    ("uq_psf_cards_dealer_dedup", "CREATE UNIQUE INDEX IF NOT EXISTS uq_psf_cards_dealer_dedup ON psf_cards (dealer_code, dedup_key)"),
                    ("uq_vehicle_sales_dealer_frame", "CREATE UNIQUE INDEX IF NOT EXISTS uq_vehicle_sales_dealer_frame ON vehicle_sales (dealer_code, frame_no)"),
                    ("uq_advisors_dealer_name", "CREATE UNIQUE INDEX IF NOT EXISTS uq_advisors_dealer_name ON advisors (dealer_code, name)"),
                    ("uq_technicians_dealer_name", "CREATE UNIQUE INDEX IF NOT EXISTS uq_technicians_dealer_name ON technicians (dealer_code, name)"),
                    ("uq_cces_dealer_name", "CREATE UNIQUE INDEX IF NOT EXISTS uq_cces_dealer_name ON cces (dealer_code, name)"),
                    ("uq_admins_dealer_login", "CREATE UNIQUE INDEX IF NOT EXISTS uq_admins_dealer_login ON admins (dealer_code, login_id)"),
                    ("uq_uploaders_dealer_name", "CREATE UNIQUE INDEX IF NOT EXISTS uq_uploaders_dealer_name ON uploaders (dealer_code, name)"),
                    ("uq_sched_master_dealer_kw", "CREATE UNIQUE INDEX IF NOT EXISTS uq_sched_master_dealer_kw ON service_schedule_master (dealer_code, model_keyword)"),
                    ("uq_alloc_sel_dealer_scope", "CREATE UNIQUE INDEX IF NOT EXISTS uq_alloc_sel_dealer_scope ON allocation_selections (dealer_code, scope_key)"),
                ):
                    if not conn.execute("SELECT 1 FROM pg_indexes WHERE indexname = ?", (_idx_name,)).fetchone():
                        conn.execute(_idx_sql)
            else:
                _pd_cols = {r[1] for r in conn.execute("PRAGMA table_info(pd_charge_slabs)").fetchall()}
                if "dealer_code" not in _pd_cols:
                    conn.execute("ALTER TABLE pd_charge_slabs ADD COLUMN dealer_code TEXT NOT NULL DEFAULT 'SMM'")
                _pd_ddl_row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='pd_charge_slabs'").fetchone()
                _pd_ddl = (_pd_ddl_row["sql"] if hasattr(_pd_ddl_row, "keys") else _pd_ddl_row[0]) if _pd_ddl_row else ""
                if "vehicle_condition TEXT NOT NULL UNIQUE" in (_pd_ddl or ""):
                    conn.execute(
                        """
                        CREATE TABLE pd_charge_slabs_new (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            vehicle_condition TEXT NOT NULL,
                            base_max_km REAL NOT NULL DEFAULT 5.0,
                            base_charge REAL NOT NULL DEFAULT 0.0,
                            mid_max_km REAL NOT NULL DEFAULT 15.0,
                            mid_per_km REAL NOT NULL DEFAULT 10.0,
                            high_per_km REAL NOT NULL DEFAULT 15.0,
                            dealer_code TEXT NOT NULL DEFAULT 'SMM',
                            UNIQUE(dealer_code, vehicle_condition)
                        )
                        """
                    )
                    conn.execute(
                        """
                        INSERT INTO pd_charge_slabs_new (id, vehicle_condition, base_max_km, base_charge, mid_max_km, mid_per_km, high_per_km, dealer_code)
                        SELECT id, vehicle_condition, base_max_km, base_charge, mid_max_km, mid_per_km, high_per_km, COALESCE(NULLIF(TRIM(dealer_code), ''), 'SMM')
                        FROM pd_charge_slabs
                        """
                    )
                    conn.execute("DROP TABLE pd_charge_slabs")
                    conn.execute("ALTER TABLE pd_charge_slabs_new RENAME TO pd_charge_slabs")
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_pd_charge_slabs_dealer_cond ON pd_charge_slabs (dealer_code, vehicle_condition)")
        except Exception:
            pass

        cur = conn.execute("SELECT COUNT(*) AS cnt FROM pd_charge_slabs")
        if cur.fetchone()["cnt"] == 0:
            for slab in DEFAULT_PD_SLABS:
                conn.execute(
                    """
                    INSERT INTO pd_charge_slabs (
                        vehicle_condition, base_max_km, base_charge,
                        mid_max_km, mid_per_km, high_per_km
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        slab["vehicle_condition"],
                        slab["base_max_km"],
                        slab["base_charge"],
                        slab["mid_max_km"],
                        slab["mid_per_km"],
                        slab["high_per_km"],
                    ),
                )

        cur_sa = conn.execute("SELECT COUNT(*) AS cnt FROM super_admin")
        if cur_sa.fetchone()["cnt"] == 0:
            conn.execute(
                """
                INSERT INTO super_admin (name, login_id, password, personal_mobile, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                ("Super Admin", "superadmin", _initial_super_admin_password(), SUPER_ADMIN_WHATSAPP, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
        else:
            conn.execute(
                "UPDATE super_admin SET personal_mobile = ? WHERE TRIM(COALESCE(personal_mobile, '')) = ''",
                (SUPER_ADMIN_WHATSAPP,),
            )

        _seed_default_saved_locations(conn)
        try:
            conn.execute(
                """
                UPDATE followup_activity_logs
                SET cce_name = (
                    SELECT c.cce_name FROM customers c WHERE c.id = followup_activity_logs.customer_id
                )
                WHERE customer_id IS NOT NULL
                  AND TRIM(COALESCE(cce_name, '')) != ''
                  AND LOWER(TRIM(cce_name)) NOT IN (SELECT LOWER(TRIM(name)) FROM cces WHERE TRIM(COALESCE(name, '')) != '')
                  AND EXISTS (
                      SELECT 1 FROM customers c
                      WHERE c.id = followup_activity_logs.customer_id
                        AND LOWER(TRIM(COALESCE(c.cce_name, ''))) IN (SELECT LOWER(TRIM(name)) FROM cces WHERE TRIM(COALESCE(name, '')) != '')
                  )
                """
            )
        except Exception:
            pass
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS amc_service_master (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    model_name TEXT UNIQUE NOT NULL,
                    cutoff_months INTEGER NOT NULL DEFAULT 7,
                    within_cutoff_services INTEGER NOT NULL DEFAULT 3,
                    above_cutoff_services INTEGER NOT NULL DEFAULT 3,
                    updated_by TEXT DEFAULT '',
                    updated_at TEXT DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS amc_contracts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    frame_no TEXT NOT NULL,
                    amc_invoice_no TEXT NOT NULL,
                    amc_invoice_date TEXT DEFAULT '',
                    customer_name TEXT DEFAULT '',
                    cust_address TEXT DEFAULT '',
                    contact_no TEXT DEFAULT '',
                    model_desc TEXT DEFAULT '',
                    model_rule TEXT DEFAULT '',
                    amc_description TEXT DEFAULT '',
                    basic_amt REAL DEFAULT 0,
                    tax_value REAL DEFAULT 0,
                    amc_tot_amt REAL DEFAULT 0,
                    sold_in TEXT DEFAULT '',
                    valid_from TEXT DEFAULT '',
                    valid_till TEXT DEFAULT '',
                    amc_status TEXT DEFAULT 'Open',
                    branch TEXT DEFAULT '',
                    advisor_name TEXT DEFAULT '',
                    sale_date TEXT DEFAULT '',
                    cutoff_months INTEGER DEFAULT 7,
                    entitled_services INTEGER DEFAULT 3,
                    dms_availed INTEGER DEFAULT 0,
                    paid_availed_since_amc INTEGER DEFAULT 0,
                    remaining_services INTEGER DEFAULT 0,
                    wash_applicable INTEGER DEFAULT 0,
                    wash_availed INTEGER DEFAULT 0,
                    pd_applicable INTEGER DEFAULT 0,
                    pd_availed INTEGER DEFAULT 0,
                    batch_id INTEGER,
                    created_at TEXT DEFAULT '',
                    updated_at TEXT DEFAULT '',
                    UNIQUE(frame_no, amc_invoice_no)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_amc_frame ON amc_contracts(frame_no)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_amc_inv_date ON amc_contracts(amc_invoice_date)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_amc_adv ON amc_contracts(advisor_name)")
            _seed_default_amc_master(conn)
        except Exception:
            pass
        try:
            run_safe_db_hygiene(conn)
        except Exception:
            pass
        try:
            reb_row = conn.execute(
                "SELECT setting_value FROM portal_settings WHERE setting_key = 'pcp_rn_unstarted_rebalanced_v1'"
            ).fetchone()
            if not reb_row:
                from upload import backfill_latest_service_branch_and_reroute_unstarted
                backfill_latest_service_branch_and_reroute_unstarted(conn)
                conn.execute(
                    """
                    INSERT INTO portal_settings (setting_key, setting_value, updated_at)
                    VALUES ('pcp_rn_unstarted_rebalanced_v1', '1', ?)
                    ON CONFLICT(setting_key) DO UPDATE SET setting_value = excluded.setting_value, updated_at = excluded.updated_at
                    """,
                    (now_ist_str(),),
                )
        except Exception:
            pass


DEFAULT_SAVED_VILLAGES = [
    # Theni & Palanichettipatti / Rathinam Nagar local villages
    ("Rathinam Nagar (Showroom)", "Theni", 10.0104, 77.4768, "Rathinam Nagar, Theni, Tamil Nadu 625531"),
    ("Palanichettipatti (Showroom)", "Theni", 9.9885, 77.4568, "Palanichettipatti, Theni, Tamil Nadu 625531"),
    ("Kodangipatti", "Theni", 9.9562, 77.4342, "Kodangipatti, Theni, Tamil Nadu 625531"),
    ("Veerapandi", "Theni", 9.9695, 77.4394, "Veerapandi, Theni, Tamil Nadu 625534"),
    ("Koduvilarpatti", "Theni", 9.9852, 77.4285, "Koduvilarpatti, Theni, Tamil Nadu 625534"),
    ("Upparpatti", "Theni", 9.9615, 77.4210, "Upparpatti, Theni, Tamil Nadu 625534"),
    ("Boothipuram", "Theni", 10.0080, 77.4260, "Boothipuram, Theni, Tamil Nadu 625531"),
    ("Kunnur", "Theni", 9.9720, 77.4980, "Kunnur, Theni, Tamil Nadu 625531"),
    ("Govindanagaram", "Theni", 9.9785, 77.4720, "Govindanagaram, Theni, Tamil Nadu 625531"),
    ("Unjampatti", "Theni", 10.0040, 77.5030, "Unjampatti, Theni, Tamil Nadu 625531"),
    ("Aranmanaipudur", "Theni", 10.0165, 77.4680, "Aranmanaipudur, Theni, Tamil Nadu 625531"),
    ("Ammatchiapuram", "Theni", 9.9920, 77.5230, "Ammatchiapuram, Theni, Tamil Nadu 625531"),
    ("Bommayagoundanpatti", "Theni", 10.0320, 77.4650, "Bommayagoundanpatti, Theni, Tamil Nadu 625531"),
    ("Annanji", "Theni", 10.0385, 77.4790, "Annanji, Theni, Tamil Nadu 625531"),
    ("Thappugundu", "Theni", 9.9460, 77.4520, "Thappugundu, Theni, Tamil Nadu 625534"),
    ("Poosanampatti", "Theni", 9.9510, 77.4680, "Poosanampatti, Theni, Tamil Nadu 625534"),
    ("Vazhaiyathupatti", "Theni", 9.9680, 77.4790, "Vazhaiyathupatti, Theni, Tamil Nadu 625531"),
    ("Adhipatti", "Theni", 9.9420, 77.4850, "Adhipatti, Theni, Tamil Nadu 625531"),
    ("Theni Allinagaram", "Theni", 10.0104, 77.4768, "Allinagaram, Theni, Tamil Nadu 625531"),
    ("Bodinayakanur", "Theni", 10.0107, 77.3490, "Bodinayakanur, Theni, Tamil Nadu 625513"),
    ("Periyakulam", "Theni", 10.1235, 77.5471, "Periyakulam, Theni, Tamil Nadu 625601"),
    ("Chinnamanur", "Theni", 9.8378, 77.3822, "Chinnamanur, Theni, Tamil Nadu 625515"),
    ("Uthamapalayam", "Theni", 9.8068, 77.3292, "Uthamapalayam, Theni, Tamil Nadu 625533"),
    ("Cumbum", "Theni", 9.7367, 77.2836, "Cumbum, Theni, Tamil Nadu 625516"),
    ("Andipatti", "Theni", 10.0020, 77.6195, "Andipatti, Theni, Tamil Nadu 625512"),
    ("Vaigai Dam", "Theni", 10.0545, 77.5890, "Vaigai Dam, Theni, Tamil Nadu 625562"),
    ("Devadanapatti", "Theni", 10.1636, 77.6425, "Devadanapatti, Theni, Tamil Nadu 625602"),
    # Tenkasi & surrounding towns/villages
    ("Tenkasi", "Tenkasi", 8.9594, 77.3161, "Tenkasi, Tamil Nadu 627811"),
    ("Courtallam", "Tenkasi", 8.9341, 77.2775, "Courtallam, Tenkasi, Tamil Nadu 627802"),
    ("Shencottai", "Tenkasi", 8.9756, 77.2478, "Shencottai, Tenkasi, Tamil Nadu 627809"),
    ("Kadayanallur", "Tenkasi", 9.0762, 77.3484, "Kadayanallur, Tenkasi, Tamil Nadu 627751"),
    ("Sankarankovil", "Tenkasi", 9.1726, 77.5370, "Sankarankovil, Tenkasi, Tamil Nadu 627756"),
    ("Puliyangudi", "Tenkasi", 9.1765, 77.3962, "Puliyangudi, Tenkasi, Tamil Nadu 627855"),
    ("Alangulam", "Tenkasi", 8.8705, 77.4981, "Alangulam, Tenkasi, Tamil Nadu 627851"),
    ("Pavoorchatram", "Tenkasi", 8.9056, 77.3879, "Pavoorchatram, Tenkasi, Tamil Nadu 627808"),
    ("Surandai", "Tenkasi", 8.9788, 77.4192, "Surandai, Tenkasi, Tamil Nadu 627859"),
    ("Kuthukalvalasai", "Tenkasi", 8.9522, 77.2950, "Kuthukalvalasai, Tenkasi, Tamil Nadu 627803"),
]


def _seed_default_saved_locations(conn):
    """Ensure saved_locations has local Theni / Tenkasi / Staff villages seeded."""
    for name, dist, lat, lng, addr in DEFAULT_SAVED_VILLAGES:
        conn.execute(
            """
            INSERT OR IGNORE INTO saved_locations (name, district, state, lat, lng, full_address, source)
            VALUES (?, ?, 'Tamil Nadu', ?, ?, ?, 'local_seed')
            """,
            (name, dist, lat, lng, addr),
        )


def _initial_super_admin_password():
    """Password for a brand-new database: from TVS_INITIAL_SUPERADMIN_PASSWORD, else random (printed once)."""
    from security import hash_password

    pw = os.environ.get("TVS_INITIAL_SUPERADMIN_PASSWORD", "").strip()
    if not pw:
        pw = secrets.token_urlsafe(12)
        print(f"[TVS] New database: initial Super Admin login 'superadmin' / password '{pw}' (change it after first login)")
    return hash_password(pw)


def validate_not_backdated(raw_dt_str, label="Date"):
    """Return (True, '') if empty or today/future; (False, error_msg) if strictly before today."""
    s = str(raw_dt_str or "").strip()
    if not s:
        return True, ""
    parsed_date = parse_date_obj(s[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", s) else s)
    if parsed_date is None:
        dt = parse_dt_flexible(s)
        parsed_date = dt.date() if dt else None
    if parsed_date is None:
        return True, ""
    today = datetime.now().date()
    if parsed_date < today:
        return False, f"{label} cannot be a past date ({parsed_date.strftime('%Y-%m-%d')})! Please select Today or a Future date."
    return True, ""


def validate_future_horizon(raw_dt_str, label="Date", max_days=30):
    """Return (True, '') if within max_days from today; (False, error_msg) if pushed absurdly far."""
    s = str(raw_dt_str or "").strip()
    if not s:
        return True, ""
    parsed_date = parse_date_obj(s[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", s) else s)
    if parsed_date is None:
        dt = parse_dt_flexible(s)
        parsed_date = dt.date() if dt else None
    if parsed_date is None:
        return True, ""
    today = datetime.now().date()
    if (parsed_date - today).days > int(max_days):
        return (
            False,
            f"{label} ({parsed_date.strftime('%Y-%m-%d')}) அதிகபட்சமாக {int(max_days)} நாட்களுக்குள் மட்டுமே இருக்க வேண்டும்!",
        )
    return True, ""


TERMINAL_CARD_STATUS_TOKENS = (
    "service done",
    "deferred - within 90 days",
    "blacklisted",
    "dropped -",
    "appointment dropped",
    "customer not interested",
    "pending audit",
    "pending admin audit",
    "complaint dropped",
)

CLOSED_OR_DONE_STATUS_TOKENS = (
    "service done",
    "service skipped",
    "dropped",
    "cancel",
    "blacklisted",
    "vehicle sold",
)


def check_card_mutable(cust_row):
    """Block staff overwrites on already finalized / terminal customer cards."""
    if not cust_row:
        return False, "Customer not found!"
    st = str(cust_row["current_status"] or "").strip()
    st_low = st.lower()
    if any(tok in st_low for tok in TERMINAL_CARD_STATUS_TOKENS):
        return False, f"இந்த கார்டு ஏற்கனவே '{st}' நிலையில் க்ளோஸ் ஆகிவிட்டது! மீண்டும் மாற்ற முடியாது (Super Admin மட்டுமே மாற்ற முடியும்)."
    return True, ""


def check_cce_card_ownership(cust_row):
    """If logged-in user is a CCE, ensure they only modify customers assigned to them."""
    if not cust_row:
        return False, "Customer not found!"
    try:
        from flask import has_request_context, session

        if not has_request_context():
            return True, ""
        role = str(session.get("user_role") or "").strip().lower()
        uname = str(session.get("user_name") or "").strip().lower()
        if role != "cce" or not uname:
            return True, ""
        c_cce = str(cust_row["cce_name"] or "").strip().lower()
        t_cce = str(cust_row["temp_assigned_cce"] or "").strip().lower() if "temp_assigned_cce" in cust_row.keys() else ""
        if uname not in (c_cce, t_cce):
            owner = str(cust_row["cce_name"] or "Unassigned").strip()
            return False, f"இந்த வாடிக்கையாளர் வேறு CCE ({owner})-க்கு ஒதுக்கப்பட்டுள்ளார்! உங்கள் கார்டை மட்டுமே மாற்ற முடியும்."
    except Exception:
        return True, ""
    return True, ""


def compute_next_working_day_10am(now_dt=None):
    """Return next non-Sunday day formatted as 'YYYY-MM-DD 10:00'."""
    base = (now_dt or datetime.now()).date() + timedelta(days=1)
    nxt_date = skip_sunday_date(base)
    return f"{nxt_date.strftime('%Y-%m-%d')} 10:00"


def log_sync_event(conn, action_type, summary, status="success", details=None):
    """Record a migration, upload, or sync audit entry."""
    conn.execute(
        """
        INSERT INTO sync_logs (action_type, status, summary, details_json, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            action_type,
            status,
            summary,
            json.dumps(details or {}, ensure_ascii=False),
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )


def get_cached_place(coord_key):
    """Look up a reverse-geocoded place label from SQLite cache."""
    if not coord_key:
        return None
    with db_session() as conn:
        row = conn.execute(
            "SELECT place_name FROM place_cache WHERE coord_key = ?",
            (coord_key,),
        ).fetchone()
        return row["place_name"] if row else None


def save_cached_place(coord_key, place_name):
    """Persist a reverse-geocoded place label into SQLite cache."""
    if not coord_key or not place_name:
        return
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO place_cache (coord_key, place_name, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(coord_key) DO UPDATE SET
                place_name = excluded.place_name,
                updated_at = excluded.updated_at
            """,
            (coord_key, place_name, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )


def is_blocked_customer_dict(row_dict):
    """Return True if a customer dict contains Blacklisted, Wrong Number, or Vehicle Sold."""
    for k, v in (row_dict or {}).items():
        vl = str(v or "").strip().lower()
        if not vl:
            continue
        if any(tok in vl for tok in BLOCKED_STATUS_TOKENS):
            return True
    return False


# ==============================================================================
# Shared Domain Constants & Helpers (Locations, Slabs, Scheduling, Customer Map)
# ==============================================================================

BRANCH_LOCATIONS = {
    "Rathinam Nagar": {
        "name": "Rathinam Nagar (Main Showroom)",
        "maps_link": "https://goo.gl/maps/ZAG4BBywhDhNkeR49?g_st=ac",
        "lat": 10.038379,
        "lng": 77.486997,
    },
    "Palanichettipatti": {
        "name": "Palanichettipatti Branch",
        "maps_link": "https://maps.app.goo.gl/Bfnq59AJ6hxp7h4q8?g_st=aw",
        "lat": 9.996576,
        "lng": 77.464349,
    },
}

DEFAULT_PD_CHARGE_CONFIG = {
    s["vehicle_condition"]: dict(s) for s in DEFAULT_PD_SLABS
}

MASTER_TVS_MODELS = [
    "XL 100",
    "Scooty Pep+",
    "Scooty Zest",
    "Jupiter 110",
    "Jupiter 125",
    "Ntorq 125",
    "Raider",
    "Ronin",
    "Apache RTR 160",
    "Apache RTR 180",
    "Apache RTR 200",
    "Apache RR 310",
    "Radeon",
    "Sport",
    "Star City+",
    "iQube",
    "Orbiter",
    "Victor",
    "Wego",
    "Phoenix",
    "Streak",
    "Max4R",
    "Jive",
    "Heavy Duty / Super XL",
    "Other TVS Model",
]

DEFAULT_AMC_WITHIN_7M_BY_MODEL = {
    "XL 100": 3,
    "Scooty Pep+": 3,
    "Scooty Zest": 3,
    "Jupiter 110": 2,
    "Jupiter 125": 2,
    "Ntorq 125": 3,
    "Raider": 2,
    "Ronin": 2,
    "Apache RTR 160": 3,
    "Apache RTR 180": 3,
    "Apache RTR 200": 3,
    "Apache RR 310": 3,
    "Radeon": 3,
    "Sport": 3,
    "Star City+": 3,
    "iQube": 2,
    "Orbiter": 2,
    "Victor": 3,
    "Wego": 3,
    "Heavy Duty / Super XL": 3,
}


def _seed_default_amc_master(conn):
    """Seed default Model-wise AMC Service Master (7-month cutoff; within-7m from Excel; >7m = 3 services)."""
    ts = now_ist_str()
    for m_name in MASTER_TVS_MODELS:
        w_cnt = int(DEFAULT_AMC_WITHIN_7M_BY_MODEL.get(m_name, 3))
        conn.execute(
            """
            INSERT OR IGNORE INTO amc_service_master (
                model_name, cutoff_months, within_cutoff_services, above_cutoff_services, updated_by, updated_at
            ) VALUES (?, 7, ?, 3, 'System Default', ?)
            """,
            (m_name, w_cnt, ts),
        )


def get_amc_service_master_list(conn):
    """Return all configured Model-wise AMC Service Master rules."""
    _seed_default_amc_master(conn)
    rows = conn.execute(
        """
        SELECT id, model_name, cutoff_months, within_cutoff_services, above_cutoff_services, updated_by, updated_at
        FROM amc_service_master
        ORDER BY model_name ASC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def upsert_amc_service_master(conn, model_name, cutoff_months, within_services, above_services, actor_name=""):
    """Create or update a Model-wise AMC Service Master rule."""
    m_clean = str(model_name or "").strip()
    if not m_clean:
        return None
    cm = max(1, min(60, int(cutoff_months)))
    ws = max(1, min(12, int(within_services)))
    abs_v = max(1, min(12, int(above_services)))
    ts = now_ist_str()
    conn.execute(
        """
        INSERT INTO amc_service_master (
            model_name, cutoff_months, within_cutoff_services, above_cutoff_services, updated_by, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(model_name) DO UPDATE SET
            cutoff_months = excluded.cutoff_months,
            within_cutoff_services = excluded.within_cutoff_services,
            above_cutoff_services = excluded.above_cutoff_services,
            updated_by = excluded.updated_by,
            updated_at = excluded.updated_at
        """,
        (m_clean, cm, ws, abs_v, str(actor_name or "Admin").strip(), ts),
    )
    row = conn.execute(
        "SELECT id, model_name, cutoff_months, within_cutoff_services, above_cutoff_services, updated_by, updated_at FROM amc_service_master WHERE model_name = ?",
        (m_clean,),
    ).fetchone()
    return dict(row) if row else None


def resolve_amc_entitled_services(conn, model_str, sale_date_str, amc_date_str):
    """Determine entitled AMC service count from amc_service_master based on vehicle age at AMC joining."""
    rows = get_amc_service_master_list(conn)
    m_low = str(model_str or "").strip().lower()
    matched = None
    for r in rows:
        if r["model_name"].lower() == m_low:
            matched = r
            break
    if not matched and m_low:
        for r in rows:
            if r["model_name"].lower() in m_low:
                matched = r
                break
    if not matched:
        matched = {"model_name": model_str or "Default", "cutoff_months": 7, "within_cutoff_services": 3, "above_cutoff_services": 3}

    s_dt = parse_date_obj(sale_date_str)
    a_dt = parse_date_obj(amc_date_str)
    if s_dt and a_dt and a_dt >= s_dt:
        age_months = (a_dt.year - s_dt.year) * 12 + (a_dt.month - s_dt.month) - (1 if a_dt.day < s_dt.day else 0)
        is_within = age_months <= int(matched["cutoff_months"] or 7)
    else:
        age_months = None
        is_within = True
    entitled = int(matched["within_cutoff_services"] if is_within else matched["above_cutoff_services"])
    return {
        "model_rule": matched["model_name"],
        "cutoff_months": int(matched["cutoff_months"] or 7),
        "age_months": age_months,
        "tier": "within_cutoff" if is_within else "above_cutoff",
        "entitled_services": entitled,
    }


def refresh_amc_usage_and_sync_customers(conn, target_frames=None):
    """
    Recompute Paid Services availed on/after amc_invoice_date from service_vehicles,
    update amc_contracts.remaining_services, and sync amc_* summary columns on customers
    without altering follow-up status, CCE assignment, or 90d/120d deferrals.
    """
    frames_clean = sorted({clean_vehicle_id(f).upper() for f in (target_frames or []) if clean_vehicle_id(f)})
    if target_frames is not None and not frames_clean:
        return {"updated_contracts": 0, "updated_customers": 0}

    if frames_clean:
        amc_rows = []
        for i in range(0, len(frames_clean), 250):
            chunk = frames_clean[i:i + 250]
            ph = ",".join("?" for _ in chunk)
            amc_rows.extend(
                conn.execute(
                    f"SELECT * FROM amc_contracts WHERE UPPER(REPLACE(COALESCE(frame_no,''), ' ', '')) IN ({ph}) ORDER BY amc_invoice_date DESC, id DESC",
                    chunk,
                ).fetchall()
            )
    else:
        amc_rows = conn.execute("SELECT * FROM amc_contracts ORDER BY amc_invoice_date DESC, id DESC").fetchall()

    if not amc_rows:
        return {"updated_contracts": 0, "updated_customers": 0}

    all_frames = sorted({clean_vehicle_id(r["frame_no"]).upper() for r in amc_rows if clean_vehicle_id(r["frame_no"])})
    paid_dates_by_frame = {}
    for i in range(0, len(all_frames), 250):
        chunk = all_frames[i:i + 250]
        ph = ",".join("?" for _ in chunk)
        for svr in conn.execute(
            f"""
            SELECT frame_no, job_card_date, service_type, jc_status, is_pdi
            FROM service_vehicles
            WHERE UPPER(REPLACE(COALESCE(frame_no,''), ' ', '')) IN ({ph})
              AND COALESCE(is_pdi, 0) = 0
              AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
            """,
            chunk,
        ).fetchall():
            jt_low = str(svr['service_type'] or '').lower()
            if "paid" not in jt_low:
                continue
            if any(tok in jt_low for tok in ("running", "accident", "psf", "free")):
                continue
            fk = clean_vehicle_id(svr["frame_no"]).upper()
            jd = normalize_date_iso(svr["job_card_date"])
            if fk and jd:
                paid_dates_by_frame.setdefault(fk, set()).add(jd)

    ts = now_ist_str()
    today_iso = ts[:10]
    upd_contracts = []
    latest_by_frame = {}
    for r in amc_rows:
        fk = clean_vehicle_id(r["frame_no"]).upper()
        inv_d = normalize_date_iso(r["amc_invoice_date"]) or normalize_date_iso(r["valid_from"]) or ""
        v_till = normalize_date_iso(r["valid_till"]) or ""
        st_low = str(r["amc_status"] or "").strip().lower()
        is_expired_or_closed = bool(
            (v_till and v_till < today_iso)
            or any(tok in st_low for tok in ("expir", "cancel", "clos"))
        )
        paid_cnt = sum(
            1 for jd in paid_dates_by_frame.get(fk, set())
            if (not inv_d or jd >= inv_d) and (not v_till or jd <= v_till)
        )
        availed = max(paid_cnt, int(r["dms_availed"] or 0))
        ent = int(r["entitled_services"] or 3)
        rem = 0 if is_expired_or_closed else max(0, ent - availed)
        upd_contracts.append((availed, rem, ts, r["id"]))
        if fk not in latest_by_frame:
            latest_by_frame[fk] = (inv_d, v_till, str(availed), str(rem))

    if upd_contracts:
        conn.executemany(
            "UPDATE amc_contracts SET paid_availed_since_amc = ?, remaining_services = ?, updated_at = ? WHERE id = ?",
            upd_contracts,
        )

    upd_cust = 0
    for i in range(0, len(all_frames), 250):
        chunk = all_frames[i:i + 250]
        ph = ",".join("?" for _ in chunk)
        c_rows = conn.execute(
            f"SELECT id, frame_no FROM customers WHERE UPPER(REPLACE(COALESCE(frame_no,''), ' ', '')) IN ({ph})",
            chunk,
        ).fetchall()
        c_params = []
        for cr in c_rows:
            fk = clean_vehicle_id(cr["frame_no"]).upper()
            if fk in latest_by_frame:
                j_d, v_t, av_s, rem_s = latest_by_frame[fk]
                c_params.append((j_d, v_t, av_s, rem_s, ts, cr["id"]))
        if c_params:
            conn.executemany(
                "UPDATE customers SET amc_joining_date = ?, amc_valid_till = ?, amc_availed = ?, amc_pending = ?, updated_at = ? WHERE id = ?",
                c_params,
            )
            upd_cust += len(c_params)

        conn.executemany(
            "UPDATE service_vehicles SET is_amc = 'Yes' WHERE UPPER(REPLACE(COALESCE(frame_no,''), ' ', '')) = ? AND TRIM(COALESCE(is_amc, '')) = ''",
            [(fk,) for fk in chunk],
        )

    return {"updated_contracts": len(upd_contracts), "updated_customers": upd_cust}


def normalize_master_vehicle_model(raw_model):
    """Map raw TVS variant/color/BSVI strings cleanly to a canonical base TVS Master Model."""
    s = re.sub(r"\s+", " ", str(raw_model or "").strip().lower())
    if not s or s in {"nan", "n/a", "none", "null"}:
        return ""
    rules = [
        ("rr 310", "Apache RR 310"), ("rr310", "Apache RR 310"), ("rr series", "Apache RR 310"),
        ("rtr 200", "Apache RTR 200"), ("rtr200", "Apache RTR 200"), ("200 4v", "Apache RTR 200"),
        ("rtr 180", "Apache RTR 180"), ("rtr180", "Apache RTR 180"),
        ("rtr 160", "Apache RTR 160"), ("rtr160", "Apache RTR 160"), ("160 4v", "Apache RTR 160"), ("160 2v", "Apache RTR 160"), ("apache", "Apache RTR 160"),
        ("jupiter 125", "Jupiter 125"), ("jupiter125", "Jupiter 125"),
        ("jupiter", "Jupiter 110"),
        ("ntorq", "Ntorq 125"), ("n torq", "Ntorq 125"),
        ("raider", "Raider"),
        ("ronin", "Ronin"),
        ("zest", "Scooty Zest"),
        ("pep", "Scooty Pep+"), ("scooty", "Scooty Pep+"),
        ("xl 100", "XL 100"), ("xl100", "XL 100"), ("xl super", "Heavy Duty / Super XL"), ("super xl", "Heavy Duty / Super XL"), ("heavy duty", "Heavy Duty / Super XL"), ("moped", "XL 100"),
        ("radeon", "Radeon"),
        ("star city", "Star City+"), ("starcity", "Star City+"), ("city+", "Star City+"),
        ("sport", "Sport"),
        ("iqube", "iQube"), ("i-qube", "iQube"),
        ("orbiter", "Orbiter"),
        ("victor", "Victor"),
        ("wego", "Wego"),
        ("phoenix", "Phoenix"),
        ("streak", "Streak"),
        ("max4r", "Max4R"), ("max 4r", "Max4R"),
        ("jive", "Jive"),
    ]
    for tok, canon in rules:
        if tok in s:
            return canon
    if "xl" in s:
        return "XL 100"
    for m in MASTER_TVS_MODELS:
        if m.lower() == s:
            return m
    return str(raw_model or "").strip()


def compute_vehicle_age_info(sale_date_str, ref_date=None):
    """Compute Vehicle Age category ('within_1y', '1y', '2y', '3y', '4y', '5y', 'above_5y', 'unknown') from Sale Date."""
    d_obj = parse_date_obj(sale_date_str)
    if not d_obj:
        return {"days": None, "years": None, "bucket": "unknown", "label": "No Sale Date"}
    today_d = ref_date or datetime.now().date()
    days = max(0, (today_d - d_obj).days)
    if days < 365:
        return {"days": days, "years": 0, "bucket": "within_1y", "label": "Within 1 Year"}
    yrs = days // 365
    if yrs == 1:
        return {"days": days, "years": 1, "bucket": "1y", "label": "1 Year"}
    if yrs == 2:
        return {"days": days, "years": 2, "bucket": "2y", "label": "2 Years"}
    if yrs == 3:
        return {"days": days, "years": 3, "bucket": "3y", "label": "3 Years"}
    if yrs == 4:
        return {"days": days, "years": 4, "bucket": "4y", "label": "4 Years"}
    if yrs == 5:
        return {"days": days, "years": 5, "bucket": "5y", "label": "5 Years"}
    return {"days": days, "years": yrs, "bucket": "above_5y", "label": "Above 5 Years"}


ALL_TIME_SLOTS = [
    "08:00 AM", "08:30 AM", "09:00 AM", "09:30 AM", "10:00 AM", "10:30 AM",
    "11:00 AM", "11:30 AM", "12:00 PM", "12:30 PM", "01:00 PM",
    "01:30 PM", "02:00 PM", "02:30 PM", "03:00 PM", "03:30 PM",
    "04:00 PM", "04:30 PM", "05:00 PM", "05:30 PM", "06:00 PM",
    "06:30 PM", "07:00 PM",
]


def round_km_half_up(km_val):
    """Round KM using half-up rule to nearest integer (or 0 if invalid)."""
    try:
        val = float(km_val or 0.0)
        if val <= 0:
            return 0
        return int(math.floor(val + 0.5))
    except Exception:
        return 0


def round_charge_clean(charge_val):
    """Round currency charge cleanly to nearest integer."""
    try:
        val = float(charge_val or 0.0)
        if val <= 0:
            return 0
        return int(math.floor(val + 0.5))
    except Exception:
        return 0


def is_valid_location_link(loc_str):
    """Return True if a location string contains coordinates or a map URL."""
    s = str(loc_str or "").strip()
    if not s or s.lower() in {"nan", "none", "null", "n/a", "-"}:
        return False
    if extract_lat_lng_from_link(s, allow_network=False) is not None:
        return True
    low = s.lower()
    return ("http://" in low or "https://" in low or "maps" in low or "goo.gl" in low)


def _is_google_short_maps_url(url_str):
    """Only allow https links whose host really is a Google short-maps domain (prevents SSRF)."""
    try:
        u = urlparse(str(url_str or "").strip())
    except Exception:
        return False
    host = (u.hostname or "").lower()
    if u.scheme != "https":
        return False
    return host == "maps.app.goo.gl" or (host == "goo.gl" and (u.path or "").startswith("/maps"))


def extract_lat_lng_from_link(url_str, allow_network=False):
    """Extract (lat, lng) from Google Maps links or coordinate strings."""
    s = str(url_str or "").strip()
    if not s:
        return None

    # Direct "lat, lng"
    m_direct = re.match(r"^\s*(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)\s*$", s)
    if m_direct:
        try:
            lat, lng = float(m_direct.group(1)), float(m_direct.group(2))
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                return (lat, lng)
        except Exception:
            pass

    # Standard Google Maps URL patterns
    patterns = [
        r"@(-?\d{1,2}\.\d+),(-?\d{1,3}\.\d+)",
        r"!3d(-?\d{1,2}\.\d+)!4d(-?\d{1,3}\.\d+)",
        r"[?&](?:q|query|ll|center|destination|origin)=(-?\d{1,2}\.\d+),(-?\d{1,3}\.\d+)",
        r"/search/(-?\d{1,2}\.\d+),(-?\d{1,3}\.\d+)",
    ]
    for pat in patterns:
        m = re.search(pat, s)
        if m:
            try:
                lat, lng = float(m.group(1)), float(m.group(2))
                if -90 <= lat <= 90 and -180 <= lng <= 180:
                    return (lat, lng)
            except Exception:
                continue

    # Optional short URL redirect resolution only when explicitly allowed
    if allow_network and _is_google_short_maps_url(s):
        try:
            req = Request(s, headers={"User-Agent": "TVS-Followup-Portal/2.0"})
            with urlopen(req, timeout=3) as resp:
                final_url = resp.geturl()
            if final_url and final_url != s:
                return extract_lat_lng_from_link(final_url, allow_network=False)
        except Exception:
            pass

    return None


def get_place_display_for_location(loc_str, allow_external=False):
    """
    Resolve a location link/coordinates into a readable place name using SQLite place_cache.
    When allow_external=False (e.g. dashboard listing), NEVER makes external HTTP calls.
    """
    s = str(loc_str or "").strip()
    if not s:
        return ""
    coords = extract_lat_lng_from_link(s, allow_network=allow_external)
    if not coords:
        return ""

    lat, lng = coords
    coord_key = f"{round(lat, 4):.4f},{round(lng, 4):.4f}"
    cached = get_cached_place(coord_key)
    if cached:
        return cached

    if not allow_external:
        return f"{lat:.4f}, {lng:.4f}"

    try:
        url = (
            "https://nominatim.openstreetmap.org/reverse"
            f"?format=jsonv2&lat={lat:.6f}&lon={lng:.6f}&zoom=14&addressdetails=1"
        )
        req = Request(url, headers={"User-Agent": "TVS-Followup-Portal/2.0 (internal)"})
        with urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        addr = data.get("address") or {}
        parts = []
        for k in ("suburb", "neighbourhood", "village", "town", "city_district", "city", "county"):
            v = str(addr.get(k) or "").strip()
            if v and v not in parts:
                parts.append(v)
            if len(parts) >= 2:
                break
        label = ", ".join(parts) if parts else str(data.get("display_name") or "").split(",")[0].strip()
        if label:
            save_cached_place(coord_key, label)
            return label
    except Exception:
        pass

    return f"{lat:.4f}, {lng:.4f}"


def get_pd_charge_config(conn=None):
    """Return P&D distance charge slab dictionary keyed by vehicle_condition."""
    cfg = {k: dict(v) for k, v in DEFAULT_PD_CHARGE_CONFIG.items()}

    def _load(c):
        rows = c.execute(
            "SELECT vehicle_condition, base_max_km, base_charge, mid_max_km, mid_per_km, high_per_km "
            "FROM pd_charge_slabs"
        ).fetchall()
        for r in rows:
            cond = str(r["vehicle_condition"] or "").strip()
            if cond:
                cfg[cond] = {
                    "vehicle_condition": cond,
                    "base_max_km": float(r["base_max_km"] or 0.0),
                    "base_charge": float(r["base_charge"] or 0.0),
                    "mid_max_km": float(r["mid_max_km"] or 0.0),
                    "mid_per_km": float(r["mid_per_km"] or 0.0),
                    "high_per_km": float(r["high_per_km"] or 0.0),
                }

    if conn is not None:
        _load(conn)
    else:
        with db_session() as c:
            _load(c)
    return cfg


def calculate_distance_charge(km, vehicle_condition="Running Condition", config=None):
    """Calculate single-leg P&D fee based on KM and configured charge slabs."""
    cfg = config if config is not None else DEFAULT_PD_CHARGE_CONFIG
    cond_key = str(vehicle_condition or "Running Condition").strip()
    if cond_key not in cfg:
        cond_key = (
            "Not in Running Condition"
            if "not" in cond_key.lower() and "running" in cond_key.lower()
            else "Running Condition"
        )
    slab = cfg.get(cond_key) or DEFAULT_PD_CHARGE_CONFIG["Running Condition"]
    try:
        dist = float(km or 0.0)
    except Exception:
        dist = 0.0
    if dist <= 0:
        return round_charge_clean(slab.get("base_charge", 0.0)) if dist == 0 and "not" in cond_key.lower() else 0

    base_max = float(slab.get("base_max_km", 5.0))
    base_chg = float(slab.get("base_charge", 0.0))
    mid_max = float(slab.get("mid_max_km", 15.0))
    mid_rate = float(slab.get("mid_per_km", 10.0))
    high_rate = float(slab.get("high_per_km", 15.0))

    if dist <= base_max:
        total = base_chg
    elif dist <= mid_max:
        total = base_chg + (dist - base_max) * mid_rate
    else:
        total = base_chg + max(0.0, mid_max - base_max) * mid_rate + (dist - mid_max) * high_rate
    return round_charge_clean(total)


def parse_dt_flexible(dt_str):
    """Parse flexible date+time strings into datetime or None."""
    s = str(dt_str or "").strip()
    if not s or s.lower() in {"nan", "none", "null", "n/a", "-"}:
        return None
    s = re.sub(r"\s+", " ", s.replace("T", " "))
    formats = (
        "%Y-%m-%d %I:%M:%S %p",
        "%Y-%m-%d %I:%M %p",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d-%m-%Y %I:%M:%S %p",
        "%d-%m-%Y %I:%M %p",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%d/%m/%Y %I:%M %p",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d-%b-%Y %I:%M %p",
        "%d-%b-%Y %H:%M:%S",
        "%d-%b-%Y %H:%M",
        "%d %b %Y %I:%M %p",
        "%d %b %Y %H:%M:%S",
        "%d %b %Y %H:%M",
        "%d %B %Y %I:%M %p",
        "%d %B %Y %H:%M",
        "%Y-%m-%d",
        "%d-%m-%Y",
        "%d/%m/%Y",
    )
    for fmt in formats:
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            continue
    d = parse_date_obj(s)
    if d:
        return datetime(d.year, d.month, d.day, 9, 0)
    return None


def format_time_12h(dt_obj):
    """Format a datetime object as 'YYYY-MM-DD HH:MM AM/PM'."""
    if not dt_obj:
        return ""
    if isinstance(dt_obj, str):
        parsed = parse_dt_flexible(dt_obj)
        if not parsed:
            return dt_obj
        dt_obj = parsed
    return dt_obj.strftime("%Y-%m-%d %I:%M %p")


PSF_COMPLAINT_CUTOFF_DATE = "2026-12-01"
STOCK_CUTOFF_DATE = "2026-04-01"


@lru_cache(maxsize=16384)
def _normalize_date_iso_str(s):
    d = _parse_date_obj_str(s)
    if d:
        return d.strftime("%Y-%m-%d")
    dt = parse_dt_flexible(s)
    return dt.strftime("%Y-%m-%d") if dt else ""


def normalize_date_iso(dt_str):
    """Return YYYY-MM-DD from any supported date or datetime string."""
    if dt_str is None:
        return ""
    if isinstance(dt_str, str):
        return _normalize_date_iso_str(dt_str)
    d = parse_date_obj(dt_str)
    if d:
        return d.strftime("%Y-%m-%d")
    dt = parse_dt_flexible(dt_str)
    return dt.strftime("%Y-%m-%d") if dt else ""


_PSF_CUTOFF_CACHE = {}


def get_psf_cutoff_date(conn=None, dealer_code=None):
    """Return effective PSF complaint cutoff YYYY-MM-DD for the active or requested dealership (cached 60s)."""
    import time as _t
    dc = normalize_dealer_code(dealer_code or get_active_dealer_code())
    now_ts = _t.monotonic()
    if conn is None:
        ent = _PSF_CUTOFF_CACHE.get(dc)
        if ent and (now_ts - ent[1]) < 60.0:
            return ent[0]

    def _run(c):
        try:
            row = c.execute(
                "SELECT psf_cutoff_date FROM dealerships WHERE UPPER(TRIM(dealer_code)) = ?",
                (dc,),
            ).fetchone()
            if row:
                val = normalize_date_iso(row["psf_cutoff_date"])
                if val:
                    return val
        except Exception:
            pass
        return PSF_COMPLAINT_CUTOFF_DATE

    if conn is not None:
        res = _run(conn)
    else:
        with raw_db_session() as own_c:
            res = _run(own_c)
    _PSF_CUTOFF_CACHE[dc] = (res, now_ts)
    return res


def is_on_or_after_psf_cutoff(psf_date_str="", jc_date_str="", cutoff_date=None):
    """Return True only when the effective PSF/JC date is >= active dealership's PSF cutoff date."""
    eff = normalize_date_iso(psf_date_str) or normalize_date_iso(jc_date_str)
    cut = normalize_date_iso(cutoff_date) if cutoff_date else get_psf_cutoff_date()
    cut = cut or PSF_COMPLAINT_CUTOFF_DATE
    return bool(eff and eff >= cut)


def extract_date_and_slot_12h(dt_str):
    """Extract ('YYYY-MM-DD', 'HH:MM AM/PM') from a requested datetime or commitment window string."""
    cleaned = re.sub(r"\s*-\s*\d{1,2}:\d{2}(?:\s*(?:AM|PM))?\s*$", "", str(dt_str or "").strip(), flags=re.I)
    dt = parse_dt_flexible(cleaned)
    if not dt:
        return ("", "")
    return (dt.strftime("%Y-%m-%d"), dt.strftime("%I:%M %p"))


def format_commitment_window(req_dt_str, minutes=60):
    """Format a commitment window around requested datetime (e.g. '2026-04-10 10:00 AM - 11:00 AM')."""
    dt = parse_dt_flexible(req_dt_str)
    if not dt:
        return str(req_dt_str or "").strip()
    end_dt = dt + timedelta(minutes=int(minutes or 60))
    return f"{dt.strftime('%Y-%m-%d %I:%M %p')} - {end_dt.strftime('%I:%M %p')}"


def skip_sunday_date(d_obj):
    """If date falls on Sunday, advance to Monday."""
    if not d_obj:
        return d_obj
    if isinstance(d_obj, datetime):
        if d_obj.weekday() == 6:
            return d_obj + timedelta(days=1)
        return d_obj
    if d_obj.weekday() == 6:
        return d_obj + timedelta(days=1)
    return d_obj


def compute_earliest_drop_dt(pickup_dt_obj, service_type=""):
    """Compute earliest realistic vehicle drop datetime after pickup."""
    if not pickup_dt_obj:
        return None
    if isinstance(pickup_dt_obj, str):
        pickup_dt_obj = parse_dt_flexible(pickup_dt_obj)
    if not pickup_dt_obj:
        return None
    hours = 4
    st_low = str(service_type or "").lower()
    if "accident" in st_low or "major" in st_low:
        hours = 24
    drop_dt = pickup_dt_obj + timedelta(hours=hours)
    if drop_dt.hour >= 18:
        next_day = skip_sunday_date((drop_dt + timedelta(days=1)).date())
        drop_dt = datetime(next_day.year, next_day.month, next_day.day, 10, 0)
    elif drop_dt.weekday() == 6:
        drop_dt = skip_sunday_date(drop_dt)
    return drop_dt


def generate_4digit_otp():
    """Generate a random 4-digit OTP string."""
    return str(random.randint(1000, 9999))


def sanitize_4digit_otp(val):
    """Extract a 4-digit numeric OTP string if valid, else empty string."""
    digits = re.sub(r"\D+", "", str(val or "").strip())
    return digits[:4] if len(digits) >= 4 else ""


def parse_previous_history(raw_json):
    """Safely parse 30D return previous_history_json into Python object."""
    s = str(raw_json or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        return None


def get_dynamic_super_admin_whatsapp(conn):
    """Fetch Super Admin / Admin WhatsApp number dynamically from DB (no hardcoding)."""
    row = conn.execute(
        "SELECT COALESCE(NULLIF(TRIM(official_mobile), ''), NULLIF(TRIM(personal_mobile), ''), '') AS mob FROM super_admin ORDER BY id ASC LIMIT 1"
    ).fetchone()
    if row and clean_mobile_str(row["mob"]):
        return clean_mobile_str(row["mob"])
    adm = conn.execute(
        "SELECT COALESCE(NULLIF(TRIM(official_mobile), ''), NULLIF(TRIM(mobile), ''), '') AS mob FROM admins ORDER BY id ASC LIMIT 1"
    ).fetchone()
    if adm and clean_mobile_str(adm["mob"]):
        return clean_mobile_str(adm["mob"])
    return ""


def get_cce_mobile_mapping(conn):
    """Return lowercase CCE name -> Official mobile dict."""
    rows = conn.execute("SELECT name, COALESCE(NULLIF(official_mobile, ''), mobile) AS eff_mob FROM cces").fetchall()
    mapping = {}
    for r in rows:
        name = str(r["name"] or "").strip()
        mob = str(r["eff_mob"] or "").strip()
        if name:
            mapping[name.lower()] = mob
            mapping[name] = mob
    return mapping


def get_advisor_mobile_mapping(conn):
    """Return lowercase Advisor name -> Official mobile dict."""
    rows = conn.execute("SELECT name, COALESCE(NULLIF(official_mobile, ''), mobile) AS eff_mob FROM advisors").fetchall()
    mapping = {}
    for r in rows:
        name = str(r["name"] or "").strip()
        mob = str(r["eff_mob"] or "").strip()
        if name:
            mapping[name.lower()] = mob
            mapping[name] = mob
    return mapping


def get_tech_mobile_lookup(conn):
    """Return lowercase Technician name -> row dict."""
    rows = conn.execute(
        "SELECT name, branch, designation, mobile, status FROM technicians"
    ).fetchall()
    lookup = {}
    for r in rows:
        name = str(r["name"] or "").strip()
        if name:
            lookup[name.lower()] = dict(r)
            lookup[name] = dict(r)
    return lookup


def get_customer_by_ref(conn, ref_id):
    """Look up a customer by SQLite id first, falling back to sheet_row_index."""
    if ref_id is None or str(ref_id).strip() == "":
        return None
    try:
        rid = int(ref_id)
    except Exception:
        return None
    row = conn.execute("SELECT * FROM customers WHERE id = ?", (rid,)).fetchone()
    if row:
        return row
    return conn.execute(
        "SELECT * FROM customers WHERE sheet_row_index = ? ORDER BY id DESC LIMIT 1",
        (rid,),
    ).fetchone()


CUSTOMER_DB_TO_SHEET_MAP = {
    "s_no": "S.No",
    "uploaded_at": "Date",
    "customer_name": "Customer Name",
    "address": "Address",
    "landmark": "Near By Land Mark",
    "mobile_1": "Mobile 1",
    "mobile_2": "Mobile 2",
    "mobile_3": "Mobile 3",
    "mobile_4": "Mobile 4",
    "reg_no": "Regn. No",
    "model": "Model",
    "frame_no": "Frame Number",
    "sale_date": "Sale Date",
    "service_type": "Service Type",
    "amc_joining_date": "AMC Joining Date",
    "amc_valid_till": "AMC Valid Till",
    "amc_availed": "AMC Availed",
    "amc_pending": "AMC Pending",
    "service_due_date": "Service Due Date",
    "last_service_location": "Last Service Location",
    "last_service_date": "Last Service Date",
    "last_service_type": "Last Service Type",
    "last_service_km": "Last Service KM",
    "source": "Follow-up Source",
    "cce_name": "CCE Name",
    "cce_mobile": "CCE Mobile",
    "branch": "Branch",
    "f1_date": "1st Follow-up Date",
    "f1_status": "1st Follow-up Status",
    "f2_due": "2nd Follow-up Due",
    "f2_actual": "2nd Follow-up Actual",
    "f2_status": "2nd Follow-up Status",
    "f3_due": "3rd Follow-up Due",
    "f3_actual": "3rd Follow-up Actual",
    "f3_status": "3rd Follow-up Status",
    "contacted_status": "Contacted Status",
    "out_of_station_type": "Out of Station Type",
    "other_dealer_service_status": "Other Dealer Service Status",
    "blacklist_status": "Blacklist Status",
    "dropped_reason": "Dropped Reason",
    "cb1_date": "1st Call Back Date",
    "cb1_actual": "1st Call Back Actual",
    "cb1_status": "1st Call Back Status",
    "cb2_date": "2nd Call Back Date",
    "cb2_actual": "2nd Call Back Actual",
    "cb2_status": "2nd Call Back Status",
    "cb3_date": "3rd Call Back Date",
    "cb3_actual": "3rd Call Back Actual",
    "cb3_status": "3rd Call Back Status",
    "appointment_date": "Appointment Date",
    "appointment_through": "Appointment Creation Through",
    "appointment_status": "Appointment Status",
    "appointment_not_done_reason": "Appointment Not Done Reason",
    "appointment_calling_date": "Appointment Calling Date",
    "resched_1_date": "1st Reschedule Date",
    "resched_1_status": "1st Reschedule Status",
    "resched_1_not_done_reason": "1st Reschedule Not Done Reason",
    "resched_1_calling_date": "1st Reschedule Calling Date",
    "resched_2_date": "2nd Reschedule Date",
    "reentry_creation_date": "Re Entry Appointment Creation Date",
    "reentry_creation_through": "Re Entry Appointment Creation Through",
    "reentry_due_date": "Re Entry Appointment Date",
    "reentry_status": "Re Entry Appointment Status",
    "actual_service_date": "Actual Service Date",
    "current_status": "Current Status",
    "remarks": "Remarks",
    "prev_service_advisor": "Previous Service Advisor",
    "prev_service_technician": "Previous Service Technician",
    "complaint_datetime": "Customer Complaint Date & Time",
    "customer_complaints": "Customer Complaints",
    "complaint_status": "Customer Complaint Status",
    "advisor_calling_datetime": "Advisor Calling Date Time",
    "advisor_calling_status": "Advisor Calling Status",
    "advisor_retry_1_datetime": "Advisor 1st Retry Date & Time",
    "advisor_retry_1_status": "Advisor 1st Retry Status",
    "advisor_retry_2_datetime": "Advisor 2nd Retry Date & Time",
    "advisor_retry_2_status": "Advisor 2nd Retry Status",
    "advisor_retry_3_datetime": "Advisor 3rd Retry Date & Time",
    "advisor_retry_3_status": "Advisor 3rd Retry Status",
    "advisor_action_taken": "Advisor Action Taken",
    "dissatisfied_reason": "Dissatisfied Reason",
    "advisor_remarks": "Advisor Remarks",
}


def customer_row_to_sheet_dict(row, cce_mobile_map=None):
    """Convert a SQLite customers row into Title-Case sheet-compatible dictionary."""
    if row is None:
        return {}
    rdict = dict(row)
    out = {}
    if rdict.get("extra_json"):
        try:
            extra = json.loads(rdict["extra_json"])
            if isinstance(extra, dict):
                out.update(extra)
        except Exception:
            pass

    for db_col, sheet_col in CUSTOMER_DB_TO_SHEET_MAP.items():
        val = rdict.get(db_col)
        out[sheet_col] = "" if val is None else str(val)

    # Resolve CCE mobile if missing
    if not out.get("CCE Mobile") and out.get("CCE Name") and cce_mobile_map:
        out["CCE Mobile"] = cce_mobile_map.get(out["CCE Name"].strip().lower(), "")

    out["id"] = rdict.get("id")
    out["row_index"] = rdict.get("id")
    out["link_sig"] = customer_link_sig(rdict.get("id"))
    out["sheet_row_index"] = rdict.get("sheet_row_index") or ""
    out["parent_customer_id"] = rdict.get("parent_customer_id")
    out["previous_history_json"] = rdict.get("previous_history_json") or ""
    out["previous_history"] = parse_previous_history(rdict.get("previous_history_json"))
    out["CCE Follow-up History"] = out.get("Remarks", "")
    return out


def extract_customer_mobiles(cust_dict):
    """Return deduplicated list of clean mobile numbers for a customer."""
    seen = set()
    mobiles = []
    for k in ("Mobile 1", "Mobile 2", "Mobile 3", "Mobile 4", "mobile_1", "mobile_2", "mobile_3", "mobile_4"):
        raw = str((cust_dict or {}).get(k) or "").strip()
        if not raw:
            continue
        for ph in _parse_phone_tokens_from_val(raw):
            if ph not in seen:
                seen.add(ph)
                mobiles.append(ph)
    return mobiles


def _parse_phone_tokens_from_val(raw_val):
    raw = str(raw_val or "").strip()
    if not raw or raw.lower() in ("n/a", "none", "null", "nan", "-"):
        return []
    out = []
    seen = set()
    parts = [p.strip() for p in re.split(r"[,/;|\n]+", raw) if p.strip()]
    for part in parts:
        found = re.findall(r"\d{10,12}", part)
        if found:
            for token in found:
                c = clean_mobile_str(token)
                if c and c not in seen:
                    seen.add(c)
                    out.append(c)
        else:
            c = clean_mobile_str(part)
            if c and c not in seen:
                seen.add(c)
                out.append(c)
    return out


def extract_tech_contacts(conn, alloc_tech_str, alloc_drop_str="", tech_lookup=None):
    """Resolve Single or Pair technician names into [{name, raw_name, mobile, role, slot}] dicts."""
    t_lookup = tech_lookup if tech_lookup is not None else get_tech_mobile_lookup(conn)

    def _resolve_list(raw_str, slot_prefix):
        txt = str(raw_str or "").strip()
        if not txt:
            return []
        parts = [p.strip() for p in re.split(r"[,/&]+", txt) if p.strip()]
        contacts = []
        seen_names = set()
        for idx, raw_part in enumerate(parts):
            clean_nm = re.sub(r"\([^)]*\)", "", raw_part).strip()
            if not clean_nm:
                continue
            kl = clean_nm.lower()
            if kl in seen_names:
                continue
            seen_names.add(kl)
            t_info = t_lookup.get(kl) or t_lookup.get(clean_nm) or {}
            t_mob = clean_mobile_str(t_info.get("mobile") or "")
            contacts.append({
                "slot": f"{slot_prefix} {idx + 1}",
                "name": t_info.get("name") or clean_nm,
                "raw_name": raw_part,
                "mobile": t_mob,
                "designation": str(t_info.get("designation") or "").strip(),
            })
        return contacts

    return {
        "pickup": _resolve_list(alloc_tech_str, "Pickup Tech"),
        "drop": _resolve_list(alloc_drop_str, "Drop Tech"),
    }


def _scope_vehicle_predicates(customer_id=None, reg_no="", frame_no="", alias=""):
    """Build strict customer/vehicle SQL predicate (never global phone block across unrelated customers)."""
    pfx = f"{alias}." if alias else ""
    clauses = []
    params = []
    if customer_id:
        try:
            cid_i = int(customer_id)
            if cid_i > 0:
                clauses.append(f"{pfx}customer_id = ?")
                params.append(cid_i)
        except Exception:
            pass
    rk = clean_vehicle_id(reg_no).upper()
    fk = clean_vehicle_id(frame_no).upper()
    if rk:
        clauses.append(f"UPPER(REPLACE(COALESCE({pfx}reg_no, ''), ' ', '')) = ?")
        params.append(rk)
    if fk:
        clauses.append(f"UPPER(REPLACE(COALESCE({pfx}frame_no, ''), ' ', '')) = ?")
        params.append(fk)
    return clauses, params


def get_phone_statuses_and_wrong_registry(conn, customer_id=None, reg_no="", frame_no=""):
    """Fetch per-number call statuses, scoped active wrong_numbers_registry, verified_right_phone & audit history."""
    out = {
        "status_by_phone": {},
        "wrong_phones": set(),
        "wrong_records": [],
        "verified_right_phone": "",
        "audit_history": [],
    }
    if conn is None:
        return out
    clauses, params = _scope_vehicle_predicates(customer_id=customer_id, reg_no=reg_no, frame_no=frame_no)
    if not clauses:
        return out
    where_sql = " OR ".join(clauses)

    try:
        st_rows = conn.execute(
            f"SELECT * FROM customer_phone_statuses WHERE {where_sql} ORDER BY is_verified_right DESC, id DESC",
            params,
        ).fetchall()
        for r in st_rows:
            ph = clean_mobile_str(r["phone_normalized"])
            if not ph:
                continue
            rec = dict(r)
            if ph not in out["status_by_phone"]:
                out["status_by_phone"][ph] = rec
            if int(r["is_verified_right"] or 0) == 1 and not out["verified_right_phone"]:
                out["verified_right_phone"] = ph
            if int(r["is_wrong_number"] or 0) == 1:
                out["wrong_phones"].add(ph)
    except Exception:
        pass

    try:
        wn_rows = conn.execute(
            f"SELECT * FROM wrong_numbers_registry WHERE is_active = 1 AND ({where_sql}) ORDER BY id DESC",
            params,
        ).fetchall()
        for r in wn_rows:
            wp = clean_mobile_str(r["wrong_phone"])
            vr = clean_mobile_str(r["verified_right_phone"])
            if wp:
                out["wrong_phones"].add(wp)
            out["wrong_records"].append(dict(r))
            if vr and not out["verified_right_phone"]:
                out["verified_right_phone"] = vr
    except Exception:
        pass

    try:
        ah_rows = conn.execute(
            f"SELECT * FROM phone_audit_history WHERE {where_sql} ORDER BY id DESC LIMIT 40",
            params,
        ).fetchall()
        out["audit_history"] = [dict(r) for r in ah_rows]
    except Exception:
        pass

    return out


def build_normalized_phone_list(
    conn=None,
    cust_row=None,
    pd_row=None,
    sv_row=None,
    customer_id=None,
    reg_no="",
    frame_no="",
    extra_phones=None,
):
    """
    Collect and normalize all customer mobile numbers across customers, pickup_drop, service_vehicles,
    and phone status/wrong-number registry without breaking single-number legacy rows.
    """
    cid = customer_id
    r_no = str(reg_no or "").strip()
    f_no = str(frame_no or "").strip()

    raw_sources = []
    if cust_row is not None:
        cdict = dict(cust_row) if not isinstance(cust_row, dict) else cust_row
        cid = cid or cdict.get("id") or cdict.get("row_index")
        r_no = r_no or str(cdict.get("reg_no") or cdict.get("Regn. No") or "").strip()
        f_no = f_no or str(cdict.get("frame_no") or cdict.get("Frame Number") or "").strip()
        for k in ("mobile_1", "mobile_2", "mobile_3", "mobile_4", "Mobile 1", "Mobile 2", "Mobile 3", "Mobile 4"):
            raw_sources.append((k, cdict.get(k)))
        ej = cdict.get("extra_json")
        if ej:
            try:
                ed = json.loads(ej) if isinstance(ej, str) else (ej if isinstance(ej, dict) else {})
                if isinstance(ed, dict):
                    raw_sources.append(("verified_right_mobile", ed.get("verified_right_mobile")))
                    if isinstance(ed.get("alt_phones"), list):
                        for ap in ed.get("alt_phones"):
                            raw_sources.append(("alt_phones", ap))
            except Exception:
                pass

    if pd_row is not None:
        pdict = dict(pd_row) if not isinstance(pd_row, dict) else pd_row
        cid = cid or pdict.get("customer_id")
        r_no = r_no or str(pdict.get("reg_no") or "").strip()
        f_no = f_no or str(pdict.get("frame_no") or "").strip()
        for k in ("mobile_1", "mobile_2", "mobile_3", "mobile_4"):
            raw_sources.append((k, pdict.get(k)))

    if sv_row is not None:
        sdict = dict(sv_row) if not isinstance(sv_row, dict) else sv_row
        r_no = r_no or str(sdict.get("reg_no") or "").strip()
        f_no = f_no or str(sdict.get("frame_no") or "").strip()
        for k in ("customer_mobile_1", "customer_mobile_2", "customer_mobile_3", "customer_mobile_4", "mobile", "mobile_1", "mobile_2"):
            raw_sources.append((k, sdict.get(k)))

    if extra_phones:
        for ep in extra_phones:
            raw_sources.append(("extra", ep))

    reg_state = get_phone_statuses_and_wrong_registry(conn, customer_id=cid, reg_no=r_no, frame_no=f_no)
    vr_phone = reg_state.get("verified_right_phone") or ""
    wrong_set = set(reg_state.get("wrong_phones") or set())
    st_map = reg_state.get("status_by_phone") or {}
    conf_pickup_ph = ""
    if pd_row is not None:
        pd_d = dict(pd_row) if not isinstance(pd_row, dict) else pd_row
        conf_pickup_ph = clean_mobile_str(pd_d.get("confirmed_pickup_phone") or "")
        if conf_pickup_ph and conf_pickup_ph in wrong_set:
            conf_pickup_ph = ""

    ordered_phones = []
    seen = set()
    if conf_pickup_ph:
        seen.add(conf_pickup_ph)
        ordered_phones.append(conf_pickup_ph)
    if vr_phone and vr_phone not in seen:
        seen.add(vr_phone)
        ordered_phones.append(vr_phone)

    for _src_k, val in raw_sources:
        for ph in _parse_phone_tokens_from_val(val):
            if ph not in seen:
                seen.add(ph)
                ordered_phones.append(ph)

    for ph in st_map.keys():
        if ph and ph not in seen:
            seen.add(ph)
            ordered_phones.append(ph)

    active_mobiles = []
    blocked_wrong_phones = []
    phone_details = []
    valid_idx = 0
    for ph in ordered_phones:
        st_rec = st_map.get(ph) or {}
        is_wrong = ph in wrong_set or int(st_rec.get("is_wrong_number") or 0) == 1
        is_verified = (ph == vr_phone) or int(st_rec.get("is_verified_right") or 0) == 1
        is_conf_pickup = (not is_wrong) and bool(conf_pickup_ph and ph == conf_pickup_ph)
        is_new_num = (not is_wrong) and int(st_rec.get("is_new_dms_number") or 0) == 1
        call_st = str(st_rec.get("call_status") or ("Wrong Number" if is_wrong else ("Verified" if is_verified else ""))).strip()
        if is_wrong:
            blocked_wrong_phones.append(ph)
            lbl = "Wrong Number (Blocked)"
        else:
            valid_idx += 1
            if is_conf_pickup:
                lbl = "Confirmed Contact"
            elif is_verified:
                lbl = "Verified Right"
            elif is_new_num:
                lbl = "New Number"
            elif valid_idx == 1:
                lbl = "Primary"
            else:
                lbl = f"Alt {valid_idx - 1}"
            active_mobiles.append(ph)
        phone_details.append({
            "phone": ph,
            "label": lbl,
            "call_status": call_st,
            "is_wrong_number": is_wrong,
            "is_verified_right": is_verified,
            "is_confirmed_pickup": is_conf_pickup,
            "is_new_number": is_new_num,
            "notes": str(st_rec.get("notes") or "").strip(),
            "updated_by": str(st_rec.get("updated_by") or "").strip(),
            "updated_at": str(st_rec.get("updated_at") or "").strip(),
        })

    return {
        "active_mobiles": active_mobiles,
        "all_seen_mobiles": ordered_phones,
        "blocked_wrong_phones": blocked_wrong_phones,
        "verified_right_phone": vr_phone,
        "confirmed_pickup_phone": conf_pickup_ph,
        "phone_details": phone_details,
        "wrong_records": reg_state.get("wrong_records") or [],
        "audit_history": reg_state.get("audit_history") or [],
    }


def sync_mobile_across_all_tables(conn, cust_row, m1, m2, m3, m4, now_str, old_mobile=""):
    """Sync updated mobile_1..4 across customers, pickup_drop, open psf_cards, and matching service_vehicles."""
    cid = cust_row["id"]
    conn.execute(
        "UPDATE customers SET mobile_1 = ?, mobile_2 = ?, mobile_3 = ?, mobile_4 = ?, updated_at = ? WHERE id = ?",
        (m1, m2, m3, m4, now_str, cid),
    )
    conn.execute(
        "UPDATE pickup_drop SET mobile_1 = ?, mobile_2 = ?, mobile_3 = ?, mobile_4 = ?, updated_at = ? WHERE customer_id = ?",
        (m1, m2, m3, m4, now_str, cid),
    )
    rk = clean_vehicle_id(cust_row["reg_no"]).upper() if "reg_no" in cust_row.keys() else ""
    fk = clean_vehicle_id(cust_row["frame_no"]).upper() if "frame_no" in cust_row.keys() else ""
    old_cln = clean_mobile_str(old_mobile)
    if m1:
        if rk or fk:
            conn.execute(
                """
                UPDATE psf_cards
                SET mobile = ?, updated_at = ?
                WHERE customer_id = ?
                   OR (
                       LOWER(COALESCE(status, 'pending')) NOT LIKE 'closed%'
                       AND (
                           (? != '' AND UPPER(REPLACE(COALESCE(reg_no, ''), ' ', '')) = ?)
                           OR (? != '' AND UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) = ?)
                       )
                   )
                """,
                (m1, now_str, cid, rk, rk, fk, fk),
            )
            if old_cln:
                conn.execute(
                    """
                    UPDATE service_vehicles
                    SET mobile = ?
                    WHERE (
                        (? != '' AND UPPER(REPLACE(COALESCE(reg_no, ''), ' ', '')) = ?)
                        OR (? != '' AND UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) = ?)
                    )
                    AND (
                        TRIM(COALESCE(mobile, '')) = ''
                        OR REPLACE(REPLACE(REPLACE(COALESCE(mobile, ''), '+91', ''), ' ', ''), '-', '') LIKE ?
                    )
                    """,
                    (m1, rk, rk, fk, fk, f"%{old_cln}"),
                )
            else:
                conn.execute(
                    """
                    UPDATE service_vehicles
                    SET mobile = ?
                    WHERE (
                        (? != '' AND UPPER(REPLACE(COALESCE(reg_no, ''), ' ', '')) = ?)
                        OR (? != '' AND UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) = ?)
                    )
                    AND TRIM(COALESCE(mobile, '')) = ''
                    """,
                    (m1, rk, rk, fk, fk),
                )
        else:
            conn.execute(
                "UPDATE psf_cards SET mobile = ?, updated_at = ? WHERE customer_id = ?",
                (m1, now_str, cid),
            )


def _sync_customer_and_pd_mobiles(conn, cust_row, new_active_mobiles, now_str):
    """Write normalized mobile_1..4 cleanly to customers, pickup_drop, psf_cards, and service_vehicles."""
    m1 = new_active_mobiles[0] if len(new_active_mobiles) > 0 else ""
    m2 = new_active_mobiles[1] if len(new_active_mobiles) > 1 else ""
    m3 = new_active_mobiles[2] if len(new_active_mobiles) > 2 else ""
    m4 = new_active_mobiles[3] if len(new_active_mobiles) > 3 else ""
    sync_mobile_across_all_tables(conn, cust_row, m1, m2, m3, m4, now_str)


def run_safe_db_hygiene(conn, force=False):
    """
    Throttled (every 6h) safe database & temp-upload cleanup.
    Cleans only disposable/expired operational logs & orphaned temp upload files (>1h).
    Never touches customers, service_vehicles, vehicle_sales, pickup_drop, psf_cards,
    followup_activity_logs, security_audit_logs, misuse_audit_logs, or error_reports.
    """
    import time as _t
    now_dt = datetime.now()
    if not force:
        row = conn.execute("SELECT setting_value FROM portal_settings WHERE setting_key = 'last_safe_hygiene_at'").fetchone()
        if row and row["setting_value"]:
            try:
                prev_dt = datetime.strptime(str(row["setting_value"])[:19], "%Y-%m-%d %H:%M:%S")
                if (now_dt - prev_dt).total_seconds() < 6 * 3600:
                    return {"skipped": True}
            except Exception:
                pass

    cutoff_45d = (now_dt - timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")
    cutoff_45d_iso = (now_dt - timedelta(days=45)).strftime("%Y-%m-%d")
    cutoff_30d = (now_dt - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    cutoff_30d_iso = (now_dt - timedelta(days=30)).strftime("%Y-%m-%d")
    cutoff_14d = (now_dt - timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")

    def _safe_del(sql_stmt, params):
        try:
            return int(conn.execute(sql_stmt, params).rowcount or 0)
        except Exception:
            return 0

    del_rej = _safe_del(
        "DELETE FROM upload_rejected_records WHERE TRIM(COALESCE(created_at, '')) != '' AND created_at < ?",
        (cutoff_45d,),
    )
    del_sync = _safe_del(
        "DELETE FROM sync_logs WHERE TRIM(COALESCE(created_at, '')) != '' AND created_at < ?",
        (cutoff_45d,),
    )
    del_sessions = _safe_del(
        "DELETE FROM login_sessions WHERE TRIM(COALESCE(session_date, '')) != '' AND session_date < ?",
        (cutoff_30d_iso,),
    )
    del_dismissed = _safe_del(
        "DELETE FROM dismissed_notifications WHERE TRIM(COALESCE(dismissed_at, '')) != '' AND dismissed_at < ?",
        (cutoff_30d,),
    )
    del_overtake = _safe_del(
        "DELETE FROM cce_overtake_alerts WHERE LOWER(COALESCE(status, '')) != 'pending' AND TRIM(COALESCE(ack_at, '')) != '' AND ack_at < ?",
        (cutoff_14d,),
    )
    del_card_ev = _safe_del(
        "DELETE FROM card_open_events WHERE TRIM(COALESCE(open_date, '')) != '' AND open_date < ?",
        (cutoff_45d_iso,),
    )
    del_call_clk = _safe_del(
        "DELETE FROM call_button_clicks WHERE TRIM(COALESCE(click_date, '')) != '' AND click_date < ?",
        (cutoff_45d_iso,),
    )

    removed_files = 0
    try:
        up_dir = writable_dir("uploads")
        if os.path.isdir(up_dir):
            cutoff_ts = _t.time() - 3600
            for fn in os.listdir(up_dir):
                fp = os.path.join(up_dir, fn)
                if os.path.isfile(fp) and os.path.getmtime(fp) < cutoff_ts:
                    try:
                        os.remove(fp)
                        removed_files += 1
                    except Exception:
                        pass
    except Exception:
        pass

    try:
        if not USE_POSTGRES:
            conn.execute("PRAGMA optimize;")
    except Exception:
        pass

    conn.execute(
        """
        INSERT INTO portal_settings (setting_key, setting_value, updated_at)
        VALUES ('last_safe_hygiene_at', ?, ?)
        ON CONFLICT(setting_key) DO UPDATE SET setting_value = excluded.setting_value, updated_at = excluded.updated_at
        """,
        (now_dt.strftime("%Y-%m-%d %H:%M:%S"), now_dt.strftime("%Y-%m-%d %H:%M:%S")),
    )
    return {
        "deleted_rejected_logs": del_rej,
        "deleted_sync_logs": del_sync,
        "deleted_login_sessions": del_sessions,
        "deleted_dismissed_notifications": del_dismissed,
        "deleted_overtake_alerts": del_overtake,
        "deleted_card_open_events": del_card_ev,
        "deleted_call_button_clicks": del_call_clk,
        "removed_temp_files": removed_files,
    }


def record_per_number_call_status(
    conn,
    cust_row,
    phone_raw,
    call_status,
    actor_name="",
    actor_role="",
    notes="",
    verified_right_phone="",
    source="Calling Pipeline",
):
    """
    Record per-phone call status (Connected, Wrong Number, Not Reachable, Switched Off, RNR, Valid)
    and optional Verified Right Number replacement with full registry & audit history.
    """
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cid = cust_row["id"]
    reg_no = str(cust_row["reg_no"] or "").strip()
    frame_no = str(cust_row["frame_no"] or "").strip()
    ph = clean_mobile_str(phone_raw)
    vr = clean_mobile_str(verified_right_phone)
    st_clean = str(call_status or "").strip() or "Connected"
    st_low = st_clean.lower()
    is_wrong = 1 if ("wrong number" in st_low or "wrong no" in st_low) else 0

    if not ph:
        return {"ok": False, "message": "Valid 10-digit phone number is required."}

    # If verified_right_phone matches the same number being tagged as Wrong Number, reject
    if is_wrong and vr and vr == ph:
        return {"ok": False, "message": "Verified Right Number cannot be the same as the Wrong Number."}

    is_ver_same = 1 if (not is_wrong and st_low in ("connected", "verified", "verified right")) else 0
    conn.execute(
        """
        INSERT INTO customer_phone_statuses
            (customer_id, reg_no, frame_no, phone_normalized, raw_phone, slot_label,
             call_status, is_wrong_number, is_verified_right, notes, updated_by, updated_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(customer_id, phone_normalized) DO UPDATE SET
            reg_no = COALESCE(NULLIF(excluded.reg_no, ''), customer_phone_statuses.reg_no),
            frame_no = COALESCE(NULLIF(excluded.frame_no, ''), customer_phone_statuses.frame_no),
            call_status = excluded.call_status,
            is_wrong_number = excluded.is_wrong_number,
            is_verified_right = CASE
                WHEN excluded.is_wrong_number = 1 THEN 0
                WHEN customer_phone_statuses.is_verified_right > excluded.is_verified_right THEN customer_phone_statuses.is_verified_right
                ELSE excluded.is_verified_right
            END,
            notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE customer_phone_statuses.notes END,
            updated_by = excluded.updated_by,
            updated_at = excluded.updated_at
        """,
        (cid, reg_no, frame_no, ph, str(phone_raw or ph).strip(), "", st_clean, is_wrong, is_ver_same, notes, actor_name, now_str, now_str),
    )

    if is_wrong:
        existing_wn = conn.execute(
            """
            SELECT id FROM wrong_numbers_registry
            WHERE is_active = 1 AND wrong_phone = ?
              AND (customer_id = ?
                   OR (? != '' AND UPPER(REPLACE(COALESCE(reg_no,''),' ','')) = ?)
                   OR (? != '' AND UPPER(REPLACE(COALESCE(frame_no,''),' ','')) = ?))
            ORDER BY id DESC LIMIT 1
            """,
            (ph, cid, clean_vehicle_id(reg_no), clean_vehicle_id(reg_no).upper(), clean_vehicle_id(frame_no), clean_vehicle_id(frame_no).upper()),
        ).fetchone()
        if existing_wn:
            conn.execute(
                """
                UPDATE wrong_numbers_registry
                SET verified_right_phone = COALESCE(NULLIF(?, ''), verified_right_phone),
                    reason = COALESCE(NULLIF(?, ''), reason),
                    flagged_by = COALESCE(NULLIF(?, ''), flagged_by),
                    flagged_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (vr, notes or "Tagged Wrong Number", actor_name, now_str, now_str, existing_wn["id"]),
            )
        else:
            conn.execute(
                """
                INSERT INTO wrong_numbers_registry
                    (customer_id, reg_no, frame_no, wrong_phone, verified_right_phone, reason,
                     flagged_by, flagged_at, source, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (cid, reg_no, frame_no, ph, vr, notes or "Tagged Wrong Number", actor_name, now_str, source, now_str, now_str),
            )
    else:
        # Clear active wrong flag if staff tagged this same number as valid/connected
        conn.execute(
            "UPDATE wrong_numbers_registry SET is_active = 0, updated_at = ? WHERE wrong_phone = ? AND is_active = 1 AND (customer_id = ? OR (? != '' AND UPPER(REPLACE(COALESCE(reg_no,''),' ','')) = ?))",
            (now_str, ph, cid, clean_vehicle_id(reg_no), clean_vehicle_id(reg_no).upper()),
        )

    conn.execute(
        """
        INSERT INTO phone_audit_history
            (customer_id, reg_no, frame_no, action_type, old_phone, new_phone, call_status, actor_name, actor_role, source, details_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cid, reg_no, frame_no, "TAG_CALL_STATUS", ph, vr or "", st_clean,
            actor_name, actor_role, source, json.dumps({"notes": notes}), now_str,
        ),
    )

    # Handle Verified Right Number promotion & wrong-number removal from mobile_1..4
    if vr:
        conn.execute(
            """
            INSERT INTO customer_phone_statuses
                (customer_id, reg_no, frame_no, phone_normalized, raw_phone, slot_label,
                 call_status, is_wrong_number, is_verified_right, notes, updated_by, updated_at, created_at)
            VALUES (?, ?, ?, ?, ?, 'Verified Right', 'Verified Right', 0, 1, ?, ?, ?, ?)
            ON CONFLICT(customer_id, phone_normalized) DO UPDATE SET
                call_status = 'Verified Right',
                is_wrong_number = 0,
                is_verified_right = 1,
                notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE customer_phone_statuses.notes END,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (cid, reg_no, frame_no, vr, vr, notes or "Verified Right Number", actor_name, now_str, now_str),
        )
        conn.execute(
            "UPDATE wrong_numbers_registry SET verified_right_phone = ?, updated_at = ? WHERE is_active = 1 AND (customer_id = ? OR (? != '' AND UPPER(REPLACE(COALESCE(reg_no,''),' ','')) = ?) OR (? != '' AND UPPER(REPLACE(COALESCE(frame_no,''),' ','')) = ?))",
            (vr, now_str, cid, clean_vehicle_id(reg_no), clean_vehicle_id(reg_no).upper(), clean_vehicle_id(frame_no), clean_vehicle_id(frame_no).upper()),
        )
        conn.execute(
            """
            INSERT INTO phone_audit_history
                (customer_id, reg_no, frame_no, action_type, old_phone, new_phone, call_status, actor_name, actor_role, source, details_json, created_at)
            VALUES (?, ?, ?, 'SET_VERIFIED_RIGHT', ?, ?, 'Verified Right', ?, ?, ?, ?, ?)
            """,
            (cid, reg_no, frame_no, ph, vr, actor_name, actor_role, source, json.dumps({"notes": notes}), now_str),
        )

    # Rebuild normalized active list cleanly and sync customers + pickup_drop
    fresh_cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone()
    extra_p = [vr] if vr else []
    norm_res = build_normalized_phone_list(conn, cust_row=fresh_cust, extra_phones=extra_p)
    active_list = norm_res["active_mobiles"]

    if active_list:
        _sync_customer_and_pd_mobiles(conn, fresh_cust, active_list, now_str)
        # If customer had Wrong Number status but now has valid remaining/verified number, restore active follow-up
        comb_blk = f"{fresh_cust['current_status'] or ''} {fresh_cust['blacklist_status'] or ''} {fresh_cust['dropped_reason'] or ''}".lower()
        if ("wrong number" in comb_blk or "wrong no" in comb_blk) and vr:
            old_rem = str(fresh_cust["remarks"] or "").strip()
            note_tag = f"[Wrong No Fixed ({now_str}): {ph} -> Verified {vr} by {actor_name or 'Staff'}]"
            new_rem = f"{old_rem} | {note_tag}".strip(" |") if note_tag not in old_rem else old_rem
            conn.execute(
                """
                UPDATE customers
                SET blacklist_status = '', dropped_reason = '', current_status = '',
                    contacted_status = '', f1_status = '', remarks = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_rem, now_str, cid),
            )
    else:
        # All numbers are wrong — keep mobile_1 cleared or unchanged only as record? Keep last seen in mobile_4? Better: keep existing mobile_1 only if no remaining active, while marking wrong_numbers_registry
        pass

    norm_res["ok"] = True
    norm_res["all_numbers_wrong"] = len(active_list) == 0 and len(norm_res["blocked_wrong_phones"]) > 0
    norm_res["remaining_valid_count"] = len(active_list)
    return norm_res


def unblock_wrong_number_entry(conn, customer_id=None, reg_no="", frame_no="", phone_raw="", actor_name="", actor_role="", notes=""):
    """Safely undo/unblock an accidentally flagged Wrong Number with audit trail."""
    ph = clean_mobile_str(phone_raw)
    if not ph:
        return {"ok": False, "message": "Valid phone number is required."}
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    clauses, params = _scope_vehicle_predicates(customer_id=customer_id, reg_no=reg_no, frame_no=frame_no)
    if not clauses:
        return {"ok": False, "message": "Customer or Vehicle key is required."}
    where_sql = " OR ".join(clauses)
    conn.execute(
        f"UPDATE wrong_numbers_registry SET is_active = 0, updated_at = ? WHERE wrong_phone = ? AND is_active = 1 AND ({where_sql})",
        [now_str, ph] + params,
    )
    if customer_id:
        conn.execute(
            "UPDATE customer_phone_statuses SET is_wrong_number = 0, call_status = 'Valid', updated_by = ?, updated_at = ? WHERE customer_id = ? AND phone_normalized = ?",
            (actor_name, now_str, int(customer_id), ph),
        )
    conn.execute(
        """
        INSERT INTO phone_audit_history
            (customer_id, reg_no, frame_no, action_type, old_phone, new_phone, call_status, actor_name, actor_role, source, details_json, created_at)
        VALUES (?, ?, ?, 'UNBLOCKED', ?, ?, 'Valid', ?, ?, 'Manual Undo', ?, ?)
        """,
        (customer_id, reg_no, frame_no, ph, ph, actor_name, actor_role, json.dumps({"notes": notes}), now_str),
    )
    if customer_id:
        cust = conn.execute("SELECT * FROM customers WHERE id = ?", (int(customer_id),)).fetchone()
        if cust:
            norm_res = build_normalized_phone_list(conn, cust_row=cust, extra_phones=[ph])
            if norm_res["active_mobiles"]:
                _sync_customer_and_pd_mobiles(conn, cust, norm_res["active_mobiles"], now_str)
    return {"ok": True}


def apply_dms_wrong_number_auto_heal(
    conn,
    reg_no="",
    frame_no="",
    customer_id=None,
    incoming_mobiles=None,
    existing_mobiles=None,
    source="DMS Upload",
    actor_name="System",
):
    """
    Detect if a DMS re-import brings back any flagged Wrong Number for the same customer/vehicle.
    Blocks/excludes the wrong number, keeps or restores Verified Right Number as primary (mobile_1),
    tracks untested new DMS numbers as alternates, updates dms_block_count, and writes phone_audit_history.
    """
    inc_clean = []
    seen_inc = set()
    for m in (incoming_mobiles or []):
        for ph in _parse_phone_tokens_from_val(m):
            if ph not in seen_inc:
                seen_inc.add(ph)
                inc_clean.append(ph)

    ex_clean = []
    seen_ex = set()
    for m in (existing_mobiles or []):
        for ph in _parse_phone_tokens_from_val(m):
            if ph not in seen_ex:
                seen_ex.add(ph)
                ex_clean.append(ph)

    reg_state = get_phone_statuses_and_wrong_registry(conn, customer_id=customer_id, reg_no=reg_no, frame_no=frame_no)
    wrong_set = set(reg_state.get("wrong_phones") or set())
    vr_phone = clean_mobile_str(reg_state.get("verified_right_phone") or "")

    # If no active wrong numbers on this customer/vehicle, return incoming cleanly with existing alternates preserved
    if not wrong_set:
        combined = []
        s_c = set()
        for ph in (([vr_phone] if vr_phone else []) + inc_clean + ex_clean):
            if ph and ph not in s_c:
                s_c.add(ph)
                combined.append(ph)
        ex_s0 = set(ex_clean)
        new_dms_0 = [ph for ph in inc_clean if ex_s0 and ph not in ex_s0 and ph != vr_phone]
        if new_dms_0 and customer_id:
            now_s0 = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for nph in new_dms_0:
                conn.execute(
                    """
                    INSERT INTO customer_phone_statuses
                        (customer_id, reg_no, frame_no, phone_normalized, raw_phone, slot_label,
                         call_status, is_wrong_number, is_verified_right, is_new_dms_number, notes, updated_by, updated_at, created_at)
                    VALUES (?, ?, ?, ?, ?, 'New Number', 'New Number', 0, 0, 1, 'New number from DMS upload', ?, ?, ?)
                    ON CONFLICT(customer_id, phone_normalized) DO UPDATE SET
                        is_new_dms_number = CASE WHEN customer_phone_statuses.is_wrong_number = 0 AND customer_phone_statuses.is_verified_right = 0 THEN 1 ELSE customer_phone_statuses.is_new_dms_number END,
                        updated_at = excluded.updated_at
                    """,
                    (customer_id, reg_no, frame_no, nph, nph, actor_name, now_s0, now_s0),
                )
        return {
            "healed": False,
            "wrong_detected_in_dms": [],
            "verified_right_phone": vr_phone,
            "new_untested_dms": new_dms_0,
            "final_mobiles": combined[:4],
        }

    blocked_hits = [ph for ph in inc_clean if ph in wrong_set]
    inc_valid = [ph for ph in inc_clean if ph not in wrong_set]
    ex_valid = [ph for ph in ex_clean if ph not in wrong_set]

    # Pick verified right phone from registry, else from customer's existing valid numbers
    if not vr_phone and ex_valid:
        vr_phone = ex_valid[0]

    final_list = []
    seen_f = set()
    for ph in (([vr_phone] if vr_phone else []) + ex_valid + inc_valid):
        if ph and ph not in wrong_set and ph not in seen_f:
            seen_f.add(ph)
            final_list.append(ph)

    ex_set = set(ex_clean)
    new_untested = [ph for ph in inc_valid if ph not in ex_set and ph != vr_phone]

    if new_untested and customer_id:
        now_s_n = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for nph in new_untested:
            conn.execute(
                """
                INSERT INTO customer_phone_statuses
                    (customer_id, reg_no, frame_no, phone_normalized, raw_phone, slot_label,
                     call_status, is_wrong_number, is_verified_right, is_new_dms_number, notes, updated_by, updated_at, created_at)
                VALUES (?, ?, ?, ?, ?, 'New Number', 'New Number', 0, 0, 1, 'New number from DMS upload', ?, ?, ?)
                ON CONFLICT(customer_id, phone_normalized) DO UPDATE SET
                    is_new_dms_number = CASE WHEN customer_phone_statuses.is_wrong_number = 0 AND customer_phone_statuses.is_verified_right = 0 THEN 1 ELSE customer_phone_statuses.is_new_dms_number END,
                    updated_at = excluded.updated_at
                """,
                (customer_id, reg_no, frame_no, nph, nph, actor_name, now_s_n, now_s_n),
            )

    if blocked_hits:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        clauses, params = _scope_vehicle_predicates(customer_id=customer_id, reg_no=reg_no, frame_no=frame_no)
        where_sql = " OR ".join(clauses)
        for bh in blocked_hits:
            if where_sql:
                conn.execute(
                    f"""
                    UPDATE wrong_numbers_registry
                    SET last_seen_dms_at = ?,
                        dms_block_count = COALESCE(dms_block_count, 0) + 1,
                        verified_right_phone = COALESCE(NULLIF(?, ''), verified_right_phone),
                        updated_at = ?
                    WHERE is_active = 1 AND wrong_phone = ? AND ({where_sql})
                    """,
                    [now_str, vr_phone, now_str, bh] + params,
                )
        conn.execute(
            """
            INSERT INTO phone_audit_history
                (customer_id, reg_no, frame_no, action_type, old_phone, new_phone, call_status, actor_name, actor_role, source, details_json, created_at)
            VALUES (?, ?, ?, 'DMS_REIMPORT_HEALED', ?, ?, 'Blocked Wrong Number', ?, 'system', ?, ?, ?)
            """,
            (
                customer_id, reg_no, frame_no,
                ", ".join(blocked_hits), vr_phone or (final_list[0] if final_list else ""),
                actor_name, source,
                json.dumps({"blocked_dms_phones": blocked_hits, "new_untested_dms": new_untested, "kept_mobiles": final_list[:4]}),
                now_str,
            ),
        )

    return {
        "healed": bool(blocked_hits),
        "wrong_detected_in_dms": blocked_hits,
        "verified_right_phone": vr_phone,
        "new_untested_dms": new_untested,
        "final_mobiles": final_list[:4],
    }


def apply_wrong_numbers_from_followup(
    conn,
    cust_row,
    wrong_phones_input=None,
    actor_name="",
    actor_role="",
    notes="",
    source="Follow-up",
):
    """
    Flag 1 or more selected phone numbers as Wrong Number from single Calling/Callback status flow.
    - Single-number customer -> blocks that number & returns all_numbers_wrong=True (moves to Wrong Number List).
    - Multi-number customer -> hides ONLY checked wrong numbers; if >=1 valid number remains, returns all_numbers_wrong=False.
    """
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cid = cust_row["id"]
    reg_no = str(cust_row["reg_no"] or "").strip()
    frame_no = str(cust_row["frame_no"] or "").strip()

    bundle_before = build_normalized_phone_list(conn, cust_row=cust_row)
    active_before = bundle_before.get("active_mobiles") or []

    target_wrongs = []
    seen_tw = set()
    for raw_p in (wrong_phones_input or []):
        for ph in _parse_phone_tokens_from_val(raw_p):
            if ph not in seen_tw:
                seen_tw.add(ph)
                target_wrongs.append(ph)

    if not target_wrongs:
        if len(active_before) == 1:
            target_wrongs = [active_before[0]]
        elif len(active_before) > 1:
            return {
                "ok": False,
                "message": "வாடிக்கையாளருக்கு ஒன்றுக்கு மேற்பட்ட எண்கள் உள்ளன — எவை Wrong Number என Checkbox-ல் தேர்வு செய்யவும்.",
            }

    for wp in target_wrongs:
        conn.execute(
            """
            INSERT INTO customer_phone_statuses
                (customer_id, reg_no, frame_no, phone_normalized, raw_phone, slot_label,
                 call_status, is_wrong_number, is_verified_right, is_new_dms_number, notes, updated_by, updated_at, created_at)
            VALUES (?, ?, ?, ?, ?, 'Wrong Number', 'Wrong Number', 1, 0, 0, ?, ?, ?, ?)
            ON CONFLICT(customer_id, phone_normalized) DO UPDATE SET
                call_status = 'Wrong Number',
                is_wrong_number = 1,
                is_verified_right = 0,
                is_new_dms_number = 0,
                notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE customer_phone_statuses.notes END,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (cid, reg_no, frame_no, wp, wp, notes or "Tagged Wrong Number", actor_name, now_str, now_str),
        )
        existing_wn = conn.execute(
            """
            SELECT id FROM wrong_numbers_registry
            WHERE is_active = 1 AND wrong_phone = ?
              AND (customer_id = ?
                   OR (? != '' AND UPPER(REPLACE(COALESCE(reg_no,''),' ','')) = ?)
                   OR (? != '' AND UPPER(REPLACE(COALESCE(frame_no,''),' ','')) = ?))
            ORDER BY id DESC LIMIT 1
            """,
            (wp, cid, clean_vehicle_id(reg_no), clean_vehicle_id(reg_no).upper(), clean_vehicle_id(frame_no), clean_vehicle_id(frame_no).upper()),
        ).fetchone()
        if existing_wn:
            conn.execute(
                "UPDATE wrong_numbers_registry SET reason = COALESCE(NULLIF(?, ''), reason), flagged_by = ?, flagged_at = ?, updated_at = ? WHERE id = ?",
                (notes or "Tagged Wrong Number", actor_name, now_str, now_str, existing_wn["id"]),
            )
        else:
            conn.execute(
                """
                INSERT INTO wrong_numbers_registry
                    (customer_id, reg_no, frame_no, wrong_phone, verified_right_phone, reason,
                     flagged_by, flagged_at, source, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, 1, ?, ?)
                """,
                (cid, reg_no, frame_no, wp, notes or "Tagged Wrong Number", actor_name, now_str, source, now_str, now_str),
            )
        conn.execute(
            """
            INSERT INTO phone_audit_history
                (customer_id, reg_no, frame_no, action_type, old_phone, new_phone, call_status, actor_name, actor_role, source, details_json, created_at)
            VALUES (?, ?, ?, 'TAG_CALL_STATUS', ?, '', 'Wrong Number', ?, ?, ?, ?, ?)
            """,
            (cid, reg_no, frame_no, wp, actor_name, actor_role, source, json.dumps({"notes": notes}), now_str),
        )

    fresh_cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone()
    bundle_after = build_normalized_phone_list(conn, cust_row=fresh_cust)
    remaining_active = bundle_after.get("active_mobiles") or []

    if remaining_active:
        _sync_customer_and_pd_mobiles(conn, fresh_cust, remaining_active, now_str)

    all_wrong = len(remaining_active) == 0
    return {
        "ok": True,
        "blocked_now": target_wrongs,
        "remaining_active_mobiles": remaining_active,
        "all_numbers_wrong": all_wrong,
        "phone_details": bundle_after.get("phone_details") or [],
        "blocked_wrong_phones": bundle_after.get("blocked_wrong_phones") or [],
    }


def get_existing_pickup_row(conn, cust_row):
    """Find the most recent pickup_drop row associated with a customer record."""
    if cust_row is None:
        return None
    cid = cust_row["id"]
    row = conn.execute(
        "SELECT * FROM pickup_drop WHERE customer_id = ? ORDER BY id DESC LIMIT 1",
        (cid,),
    ).fetchone()
    if row:
        return row

    s_idx = cust_row["sheet_row_index"] if "sheet_row_index" in cust_row.keys() else None
    if s_idx:
        row = conn.execute(
            "SELECT * FROM pickup_drop WHERE sheet_row_index = ? AND (customer_id IS NULL OR customer_id = ?) ORDER BY id DESC LIMIT 1",
            (s_idx, cid),
        ).fetchone()
        if row:
            return row

    reg = clean_vehicle_id(cust_row["reg_no"])
    frame = clean_vehicle_id(cust_row["frame_no"])
    if reg:
        row = conn.execute(
            "SELECT * FROM pickup_drop WHERE UPPER(REPLACE(reg_no, ' ', '')) = ? AND (customer_id IS NULL OR customer_id = ?) ORDER BY id DESC LIMIT 1",
            (reg, cid),
        ).fetchone()
        if row:
            return row
    if frame:
        row = conn.execute(
            "SELECT * FROM pickup_drop WHERE UPPER(REPLACE(frame_no, ' ', '')) = ? AND (customer_id IS NULL OR customer_id = ?) ORDER BY id DESC LIMIT 1",
            (frame, cid),
        ).fetchone()
        if row:
            return row
    return None


_PD_SLOT_LOCK = threading.RLock()


@contextmanager
def pd_slot_transaction(conn):
    """Unified thread + DB lock preventing double-booking across concurrent P&D/service slot saves."""
    with _PD_SLOT_LOCK:
        if USE_POSTGRES:
            try:
                conn.execute("SELECT pg_advisory_xact_lock(984261091)")
            except Exception:
                pass
        yield


def is_sunday_date(d_val):
    """Return True if the given date string/object falls on Sunday."""
    d_obj = parse_date_obj(d_val)
    return bool(d_obj and d_obj.weekday() == 6)


def _hhmm_to_minutes(hhmm_str, fallback=0):
    s = str(hhmm_str or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})(?:\s*([AP]M))?", s, re.I)
    if not m:
        return fallback
    hh, mm = int(m.group(1)), int(m.group(2))
    ap = (m.group(3) or "").upper()
    if ap == "PM" and hh < 12:
        hh += 12
    elif ap == "AM" and hh == 12:
        hh = 0
    return hh * 60 + mm


def get_dealer_sunday_policy(conn=None, dealer_code=None):
    """Return active dealership's Sunday policy from Dealership Master (cached)."""
    b = get_dealer_branding(conn=conn, dealer_code=dealer_code)
    mode = str(b.get("sunday_working_mode") or "half_day").strip().lower()
    if mode not in ("closed", "half_day", "full_day"):
        mode = "half_day"
    return {
        "mode": mode,
        "appt_start": str(b.get("sunday_appt_start") or "09:00").strip()[:5],
        "appt_end": str(b.get("sunday_appt_end") or "12:00").strip()[:5],
        "workshop_end": str(b.get("sunday_workshop_end") or "14:00").strip()[:5],
        "pd_allowed": bool(int(b.get("sunday_pd_allowed") or 0)),
    }


def _slot_start_minutes(slot_label):
    part = str(slot_label or "").split("-")[0].strip()
    return _hhmm_to_minutes(part, fallback=-1)


def filter_sunday_slots(all_slots, policy, for_pd=False):
    """Filter slot labels for Sunday according to the dealership's Sunday policy."""
    mode = policy.get("mode", "half_day")
    if mode == "closed":
        return []
    if for_pd and not policy.get("pd_allowed"):
        return []
    if mode == "full_day":
        return list(all_slots)
    s_min = _hhmm_to_minutes(policy.get("appt_start") or "09:00", 540)
    e_min = _hhmm_to_minutes(policy.get("appt_end") or "12:00", 720)
    out = []
    for sl in all_slots:
        sm = _slot_start_minutes(sl)
        if sm < 0 or (s_min <= sm < e_min):
            out.append(sl)
    return out


def sunday_policy_message(policy, for_pd=False):
    """Return clear Tamil+English Sunday policy message for the active dealership."""
    mode = policy.get("mode", "half_day")
    st = policy.get("appt_start") or "09:00"
    en = policy.get("appt_end") or "12:00"
    we = policy.get("workshop_end") or "14:00"
    if mode == "closed":
        return "ஞாயிற்றுக்கிழமைகளில் ஒர்க்ஷாப் விடுமுறை — சர்வீஸ் அப்பாயின்ட்மென்ட் மற்றும் பிக்கப் & டிராப் வசதி கிடையாது (Sundays Closed)."
    if for_pd and not policy.get("pd_allowed"):
        return f"ஞாயிற்றுக்கிழமைகளில் பிக்கப் & டிராப் வசதி கிடையாது; சர்வீஸ் அப்பாயின்ட்மென்ட் மட்டும் ({st} – {en}, ஒர்க்ஷாப் {we} வரை) உண்டு."
    if mode == "half_day":
        return f"ஞாயிற்றுக்கிழமை சர்வீஸ் அப்பாயின்ட்மென்ட் காலை {st} முதல் {en} வரை மட்டுமே (ஒர்க்ஷாப் {we} வரை திறந்திருக்கும்)."
    return ""


def validate_pd_schedule_slots(
    conn,
    branch,
    pickup_date="",
    pickup_time="",
    drop_date="",
    drop_time="",
    appt_date="",
    appt_time="",
    pickup_required=True,
    type_of_request="Pickup & Drop",
    exclude_customer_id=None,
    max_days=30,
    allow_same_day_pd=False,
):
    """
    Single Shared Scheduling Validator used by ALL Pickup & Drop and Appointment entry points:
      1) Global Sunday Block (Pickup, Drop, and P&D appointments)
      2) Not-backdated + Future-horizon check
      3) Drop >= earliest drop time (compute_earliest_drop_dt)
      4) Unified Time-Slot Lock conflict check across all active bookings for same branch + date
    Returns (ok: bool, err_msg: str, status_code: int).
    """
    req_t = str(type_of_request or "Pickup & Drop").strip()
    is_p_only = req_t.lower() == "pickup only"
    is_d_only = req_t.lower() == "drop only"
    is_pd = bool(pickup_required)

    # 1) Dynamic Per-Dealership Sunday Policy & Showroom Policy (from Dealership Master)
    dlr_pol = get_dealer_policy(conn=conn)
    if is_pd and not dlr_pol.get("pd_service_available", True):
        return False, "இந்த ஷோரூமில் பிக்கப் & டிராப் (Pickup & Drop) வசதி இல்லை. சர்வீஸ் அப்பாயின்ட்மென்ட் மட்டும் பதிவு செய்யவும்.", 400
    if is_pd and not allow_same_day_pd and dlr_pol.get("same_day_pd_allowed", False):
        allow_same_day_pd = True
    sun_pol = get_dealer_sunday_policy(conn=conn)
    sun_mode = sun_pol["mode"]
    sun_pd_ok = sun_pol["pd_allowed"]
    sun_s_min = _hhmm_to_minutes(sun_pol["appt_start"], 540)
    sun_e_min = _hhmm_to_minutes(sun_pol["appt_end"], 720)

    if is_pd:
        if (not is_d_only and pickup_date and is_sunday_date(pickup_date)) or (not is_p_only and drop_date and is_sunday_date(drop_date)) or (is_d_only and appt_date and is_sunday_date(appt_date)):
            if sun_mode == "closed" or not sun_pd_ok:
                return False, sunday_policy_message(sun_pol, for_pd=True), 400
            if sun_mode == "half_day":
                for _sd, _st in ((pickup_date, pickup_time), (drop_date, drop_time)):
                    if _sd and is_sunday_date(_sd) and _st:
                        sm = _slot_start_minutes(_st)
                        if sm >= 0 and not (sun_s_min <= sm < sun_e_min):
                            return False, sunday_policy_message(sun_pol, for_pd=False), 400
    if appt_date and is_sunday_date(appt_date):
        if sun_mode == "closed":
            return False, sunday_policy_message(sun_pol, for_pd=False), 400
        if sun_mode == "half_day" and appt_time:
            sm = _slot_start_minutes(appt_time)
            if sm >= 0 and not (sun_s_min <= sm < sun_e_min):
                return False, sunday_policy_message(sun_pol, for_pd=False), 400

    # 2) Date range validation
    date_checks = []
    if is_pd:
        if not is_d_only and pickup_date:
            date_checks.append((pickup_date, "Pickup Date", max_days))
        if not is_p_only and drop_date:
            date_checks.append((drop_date, "Dropping Date", max_days + 5))
    if appt_date:
        date_checks.append((appt_date, "Appointment Date", max_days))

    for d_val, d_lbl, md in date_checks:
        ok_bd, err_bd = validate_not_backdated(d_val, d_lbl)
        if not ok_bd:
            return False, err_bd, 400
        ok_fh, err_fh = validate_future_horizon(d_val, d_lbl, max_days=md)
        if not ok_fh:
            return False, err_fh, 400

    # 2b) Same-day Pickup & Drop block (Pickup & Drop requires tomorrow or later unless explicit same_day_time_change)
    if is_pd and not allow_same_day_pd:
        today_pd_obj = today_ist_date()
        if not is_d_only and pickup_date:
            p_chk = parse_date_obj(pickup_date)
            if p_chk and p_chk <= today_pd_obj:
                return False, "Pickup & Drop-க்கு அதே நாள் (Same-Day) கமிட்மென்ட் கிடையாது. நாளை அல்லது அதற்குப் பிந்தைய தேதியைத் தேர்ந்தெடுக்கவும்!", 400
        if not is_p_only and drop_date:
            d_chk = parse_date_obj(drop_date)
            if d_chk and d_chk <= today_pd_obj:
                return False, "Pickup & Drop-க்கு அதே நாள் (Same-Day) டிராப்பிங் கமிட்மென்ட் கிடையாது. நாளை அல்லது அதற்குப் பிந்தைய தேதியைத் தேர்ந்தெடுக்கவும்!", 400

    # 3) Drop >= earliest drop check
    if is_pd and not is_p_only and not is_d_only and pickup_date and pickup_time and drop_date and drop_time:
        p_dt_obj = parse_dt_flexible(f"{pickup_date} {pickup_time}")
        d_dt_obj = parse_dt_flexible(f"{drop_date} {drop_time}")
        earliest_drop = compute_earliest_drop_dt(p_dt_obj)
        if p_dt_obj and d_dt_obj and earliest_drop and d_dt_obj < earliest_drop:
            return (
                False,
                f"டிராப்பிங் தேதி/நேரம் குறைந்தபட்சம் {earliest_drop.strftime('%d-%m-%Y')} {format_time_12h(earliest_drop)} அல்லது அதற்குப் பிறகு இருக்க வேண்டும்.",
                400,
            )

    # 4) Unified Slot Lock availability check — strictly for Pickup & Drop ONLY (walk-in/regular appointments allow multiple vehicles per slot)
    eff_br = normalize_branch_label(branch) or str(branch or "").strip()
    if is_pd:
        if not is_d_only and pickup_date and pickup_time:
            _, p_slot_norm = extract_date_and_slot_12h(f"2026-01-01 {pickup_time}")
            p_chk_slot = p_slot_norm or str(pickup_time).strip()
            booked_p = get_booked_slots_for_date(conn, pickup_date, eff_br, exclude_customer_id=exclude_customer_id)
            if p_chk_slot in booked_p:
                return False, f"{eff_br} ({pickup_date} - {p_chk_slot}) Pickup slot is already booked!", 409
        if not is_p_only and drop_date and drop_time:
            _, d_slot_norm = extract_date_and_slot_12h(f"2026-01-01 {drop_time}")
            d_chk_slot = d_slot_norm or str(drop_time).strip()
            booked_d = get_booked_slots_for_date(conn, drop_date, eff_br, exclude_customer_id=exclude_customer_id)
            if d_chk_slot in booked_d:
                return False, f"{eff_br} ({drop_date} - {d_chk_slot}) Dropping slot is already booked!", 409

    return True, "", 200


def get_booked_slots_for_date(conn, target_date, branch_filter="", exclude_customer_id=None):
    """
    Return booked time slot strings ('HH:MM AM/PM') for a target YYYY-MM-DD date & branch
    across ALL active Pickup & Drop bookings (sorted in ALL_TIME_SLOTS order).

    Only checks each active row's CURRENT effective pickup slot and active drop slot so that
    superseded reschedule dates (e.g. old resched_1 / revised dates) and closed self-pickup
    drops never phantom-block free slots.
    """
    iso = normalize_date_iso(target_date)
    if not iso:
        return []
    br_norm = _norm_pd_branch(branch_filter)
    sql = """
        SELECT customer_id, branch, pickup_req_time, drop_req_time,
               resched_1_pickup_date, resched_2_pickup_date, revised_pickup_req_date,
               pickup_status, drop_status, type_of_request,
               COALESCE(drop_closed_without_otp, 0) AS drop_closed_without_otp
        FROM pickup_drop
        WHERE COALESCE(booking_confirmation_status, '') != 'Cancelled'
          AND LOWER(COALESCE(pickup_status, '')) NOT IN ('dropped / cancelled', 'cancelled')
          AND LOWER(COALESCE(pickup_status, '')) NOT LIKE '%deferred%'
    """
    rows = conn.execute(sql).fetchall()
    booked_set = set()
    for r in rows:
        if exclude_customer_id is not None and r["customer_id"] == exclude_customer_id:
            continue
        if br_norm and _norm_pd_branch(r["branch"]) != br_norm:
            continue
        # Active pickup slot: prefer pickup_req_time (always updated on reschedule);
        # fall back to latest reschedule/revised value only if pickup_req_time is blank.
        active_p_val = ""
        for col in ("pickup_req_time", "resched_2_pickup_date", "resched_1_pickup_date", "revised_pickup_req_date"):
            v = str(r[col] or "").strip()
            if v:
                active_p_val = v
                break
        if active_p_val:
            d_str, slot_str = extract_date_and_slot_12h(active_p_val)
            if d_str == iso and slot_str:
                booked_set.add(slot_str)

        # Active drop slot: skip if Pickup Only, cancelled/deferred, or closed without OTP.
        req_t_l = str(r["type_of_request"] or "Pickup & Drop").strip().lower()
        ds_l = str(r["drop_status"] or "").strip().lower()
        drop_closed_no_otp = bool(int(r["drop_closed_without_otp"] or 0))
        if (
            req_t_l != "pickup only"
            and not drop_closed_no_otp
            and ds_l not in ("dropped / cancelled", "cancelled")
            and "deferred" not in ds_l
            and "closed" not in ds_l
        ):
            d_val = str(r["drop_req_time"] or "").strip()
            if d_val:
                d_str, slot_str = extract_date_and_slot_12h(d_val)
                if d_str == iso and slot_str:
                    booked_set.add(slot_str)

    order_map = {s: idx for idx, s in enumerate(ALL_TIME_SLOTS)}
    return sorted(booked_set, key=lambda s: (order_map.get(s, 999), s))


def sync_pickup_drop_row(conn, cust_row, updates, pd_charge_config=None, allow_external_geo=True):
    """
    Insert or update a customer's pickup_drop row cleanly in SQLite,
    computing distance KM/charges and resolving cached place names.
    Returns (pd_id, dict(pd_row)).
    """
    existing = get_existing_pickup_row(conn, cust_row)
    cfg = pd_charge_config if pd_charge_config is not None else get_pd_charge_config(conn)

    branch = str(updates.get("branch") or (existing["branch"] if existing else "") or cust_row["branch"] or "").strip()
    cond = str(updates.get("vehicle_condition") or (existing["vehicle_condition"] if existing else "Running Condition") or "Running Condition").strip()
    p_loc = str(updates.get("pickup_location") if "pickup_location" in updates else (existing["pickup_location"] if existing else "") or "").strip()
    d_loc = str(updates.get("dropping_location") if "dropping_location" in updates else (existing["dropping_location"] if existing else "") or "").strip()

    p_place = str(updates.get("pickup_place_name") or (existing["pickup_place_name"] if existing else "") or "").strip()
    d_place = str(updates.get("drop_place_name") or (existing["drop_place_name"] if existing else "") or "").strip()
    if p_loc and not p_place:
        p_place = get_place_display_for_location(p_loc, allow_external=allow_external_geo)
    if d_loc and not d_place:
        d_place = get_place_display_for_location(d_loc, allow_external=allow_external_geo)

    dlr_brs = get_dealer_branch_locations()
    first_br = next(iter(dlr_brs.values()), BRANCH_LOCATIONS["Rathinam Nagar"])
    br_info = dlr_brs.get(branch) or next((v for k, v in dlr_brs.items() if k.lower() == str(branch or "").strip().lower()), first_br)
    b_lat, b_lng = br_info["lat"], br_info["lng"]

    p_km = updates.get("pickup_km")
    if p_km is None and p_loc:
        c = extract_lat_lng_from_link(p_loc, allow_network=allow_external_geo)
        if c:
            p_km = round_km_half_up(haversine_km(b_lat, b_lng, c[0], c[1]))
    if p_km is None:
        p_km = float(existing["pickup_km"] or 0.0) if existing else 0.0

    d_km = updates.get("drop_km")
    if d_km is None and d_loc:
        c = extract_lat_lng_from_link(d_loc, allow_network=allow_external_geo)
        if c:
            d_km = round_km_half_up(haversine_km(b_lat, b_lng, c[0], c[1]))
    if d_km is None:
        d_km = float(existing["drop_km"] or 0.0) if existing else 0.0

    p_chg = updates.get("pickup_charge")
    if p_chg is None:
        p_chg = calculate_distance_charge(p_km, cond, cfg) if p_loc else (float(existing["pickup_charge"] or 0.0) if existing else 0.0)
    d_chg = updates.get("drop_charge")
    if d_chg is None:
        d_chg = calculate_distance_charge(d_km, cond, cfg) if d_loc else (float(existing["drop_charge"] or 0.0) if existing else 0.0)

    total_chg = updates.get("total_pd_charge")
    if total_chg is None:
        total_chg = round_charge_clean(float(p_chg or 0) + float(d_chg or 0))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    existing_cid = existing["customer_id"] if (existing and "customer_id" in existing.keys()) else None
    # Preserve existing owner customer_id so saving on a sibling duplicate row NEVER hijacks another CCE's P&D!
    safe_cid = existing_cid if (existing_cid and not updates.get("force_relink")) else cust_row["id"]
    fields = {
        "customer_id": safe_cid,
        "sheet_row_index": cust_row["sheet_row_index"],
        "reg_no": cust_row["reg_no"],
        "frame_no": cust_row["frame_no"],
        "model": cust_row["model"],
        "customer_name": cust_row["customer_name"],
        "address": cust_row["address"],
        "landmark": cust_row["landmark"],
        "mobile_1": cust_row["mobile_1"],
        "mobile_2": cust_row["mobile_2"],
        "mobile_3": cust_row["mobile_3"],
        "mobile_4": cust_row["mobile_4"] if "mobile_4" in cust_row.keys() else "",
        "source": cust_row["source"],
        "branch": branch,
        "vehicle_condition": cond,
        "type_of_request": updates.get("type_of_request", existing["type_of_request"] if existing else "Pickup & Drop"),
        "pickup_location": p_loc,
        "dropping_location": d_loc,
        "pickup_place_name": p_place,
        "drop_place_name": d_place,
        "pickup_km": float(p_km or 0.0),
        "drop_km": float(d_km or 0.0),
        "pickup_charge": float(p_chg or 0.0),
        "drop_charge": float(d_chg or 0.0),
        "total_pd_charge": float(total_chg or 0.0),
        "updated_at": now_str,
    }

    passthrough_cols = (
        "pickup_req_time", "drop_req_time", "pickup_commitment_time", "drop_commitment_time",
        "pickup_status", "drop_status", "allocated_technician", "allow_revised",
        "revised_charge", "booking_confirmation_status", "pickup_otp", "drop_otp",
        "pickup_otp_status", "drop_otp_status", "pickup_verified_time",
        "actual_pickup_time", "actual_drop_time", "allocated_advisor",
        "advisor_assigned_status", "advisor_assigned_time",
        "resched_1_pickup_date", "resched_1_pickup_commitment", "resched_1_pickup_status",
        "resched_2_pickup_date", "resched_2_pickup_commitment", "resched_2_pickup_status",
        "revised_created_through", "revised_request_type", "revised_created_time",
        "revised_pickup_req_date", "revised_pickup_commitment_date", "revised_pickup_status",
        "delay_reason", "mobile_4", "confirmed_pickup_phone", "duty_link_token",
        "duty_card_shared_at", "duty_card_shared_by", "drop_duty_card_shared_at", "drop_duty_card_shared_by", "duty_card_share_targets_json",
        "pickup_otp_msg_sent", "pickup_otp_msg_sent_at", "pickup_otp_msg_sent_by",
        "drop_otp_msg_sent", "drop_otp_msg_sent_at", "drop_otp_msg_sent_by",
    )
    for col in passthrough_cols:
        if col in updates:
            fields[col] = updates[col]

    if fields.get("confirmed_pickup_phone"):
        fields["confirmed_pickup_phone"] = clean_mobile_str(fields["confirmed_pickup_phone"])

    import secrets as _sec
    if existing:
        ex_tok = str(existing["duty_link_token"] or "").strip() if "duty_link_token" in existing.keys() else ""
        ex_tech = str(existing["allocated_technician"] or "").strip()
        ex_dt = normalize_date_iso(existing["pickup_req_time"])
        ex_br = normalize_branch_label(existing["branch"] or "")
        new_tech = str(fields.get("allocated_technician") or ex_tech).strip()
        new_dt = normalize_date_iso(fields.get("pickup_req_time") or existing["pickup_req_time"])
        new_br = normalize_branch_label(fields.get("branch") or ex_br)
        superseded = bool(
            ex_tok and (
                updates.get("rotate_duty_link")
                or (updates.get("allocated_technician") and new_tech != ex_tech)
                or (updates.get("pickup_req_time") and ex_dt and new_dt and new_dt != ex_dt)
                or (updates.get("branch") and ex_br and new_br and new_br != ex_br)
            )
        )
        if superseded or not ex_tok:
            fields["duty_link_token"] = _sec.token_hex(6)
    elif not fields.get("duty_link_token"):
        fields["duty_link_token"] = _sec.token_hex(6)

    if existing:
        set_clause = ", ".join(f"{k} = ?" for k in fields.keys())
        conn.execute(
            f"UPDATE pickup_drop SET {set_clause} WHERE id = ?",
            list(fields.values()) + [existing["id"]],
        )
        pd_id = existing["id"]
    else:
        fields["created_at"] = updates.get("created_at") or now_str
        cols = ", ".join(fields.keys())
        qs = ", ".join("?" for _ in fields)
        cur = conn.execute(
            f"INSERT INTO pickup_drop ({cols}) VALUES ({qs})",
            list(fields.values()),
        )
        pd_id = cur.lastrowid

    saved = conn.execute("SELECT * FROM pickup_drop WHERE id = ?", (pd_id,)).fetchone()
    return pd_id, dict(saved)


def build_pd_duty_sig(pd_row_or_dict, cust_id, cust_branch=""):
    """Compute scoped Duty Card HMAC signature for pickup_drop row."""
    from security import duty_card_link_sig
    if pd_row_or_dict is None:
        return duty_card_link_sig(cust_id)
    pr = dict(pd_row_or_dict) if not isinstance(pd_row_or_dict, dict) else pd_row_or_dict
    tok = str(pr.get("duty_link_token") or "").strip()
    br = normalize_branch_label(pr.get("branch") or cust_branch or "")
    dt_raw = pr.get("revised_pickup_req_date") or pr.get("pickup_req_time") or ""
    dt = normalize_date_iso(dt_raw)
    return duty_card_link_sig(cust_id, duty_token=tok, branch=br, duty_date=dt)


def verify_pd_duty_link(conn, ref_id, sig):
    """
    Validate scoped Duty Card link (?s=...) supporting re-sharing/multi-open across pair/reopen,
    while rejecting cancelled/deferred cards or rotated tokens from superseded allotments.
    """
    cust_row = get_customer_by_ref(conn, ref_id)
    if not cust_row:
        return False, "Customer record not found."
    pd_row = get_existing_pickup_row(conn, cust_row)
    if pd_row:
        conf_st = str(pd_row["booking_confirmation_status"] or "").strip().lower()
        p_st = str(pd_row["pickup_status"] or "").strip().lower()
        if conf_st == "cancelled" or p_st in ("cancelled", "dropped / cancelled"):
            return False, "This Pickup & Drop Duty Card was cancelled or deferred."
    expected = build_pd_duty_sig(pd_row, cust_row["id"], cust_branch=cust_row["branch"])
    got = str(sig or "").strip()
    from security import hmac as _hmac
    if not expected or not got or not _hmac.compare_digest(expected, got):
        return False, "This Duty Card link is invalid or superseded by a new allotment."
    return True, ""


def get_saved_selection_list(conn, list_type, branch=""):
    """Load saved advisor/technician selection list strictly scoped by normalized branch."""
    b_norm = normalize_branch_label(branch) if branch else ""
    b_key = b_norm or str(branch or "").strip() or "ALL"
    scope_key = f"{list_type}::{b_key}"
    row = conn.execute(
        "SELECT selected_names FROM allocation_selections WHERE scope_key = ?",
        (scope_key,),
    ).fetchone()
    if not row and b_key == "ALL":
        row = conn.execute(
            "SELECT selected_names FROM allocation_selections WHERE scope_key = ?",
            (f"{list_type}::ALL",),
        ).fetchone()
    if not row or not row["selected_names"]:
        return []
    raw = row["selected_names"].strip()
    if raw.startswith("["):
        try:
            vals = json.loads(raw)
            return [str(v).strip() for v in vals if str(v).strip()]
        except Exception:
            pass
    return [p.strip() for p in raw.split(",") if p.strip()]


def save_selection_list(conn, list_type, branch, names):
    """Persist advisor/technician selection list into allocation_selections."""
    b_key = str(branch or "").strip() or "ALL"
    scope_key = f"{list_type}::{b_key}"
    clean_names = [str(n).strip() for n in (names or []) if str(n).strip()]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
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
        (scope_key, list_type, b_key, json.dumps(clean_names, ensure_ascii=False), now_str),
    )


ROLE_DEFAULT_FEATURE_PERMS = {
    "super_admin": {
        "md_live_screen": True,
        "master_uploading": True,
        "staff_entry": True,
        "audit_queue": True,
        "logs_view": True,
        "reports": True,
        "pd_admin": True,
        "transfer_requests": True,
        "self_check": True,
        "status_override": True,
    },
    "admin": {
        "md_live_screen": False,
        "master_uploading": False,
        "staff_entry": False,
        "audit_queue": True,
        "logs_view": False,
        "reports": True,
        "pd_admin": True,
        "transfer_requests": False,
        "self_check": True,
        "status_override": False,
    },
    "uploader": {
        "md_live_screen": False,
        "master_uploading": True,
        "staff_entry": False,
        "audit_queue": True,
        "logs_view": False,
        "reports": True,
        "pd_admin": False,
        "transfer_requests": False,
        "self_check": True,
        "status_override": False,
    },
    "cce": {
        "md_live_screen": False,
        "master_uploading": False,
        "staff_entry": False,
        "audit_queue": False,
        "logs_view": False,
        "reports": False,
        "pd_admin": False,
        "transfer_requests": False,
        "self_check": False,
        "status_override": False,
    },
    "advisor": {
        "md_live_screen": False,
        "master_uploading": False,
        "staff_entry": False,
        "audit_queue": False,
        "logs_view": False,
        "reports": False,
        "pd_admin": False,
        "transfer_requests": False,
        "self_check": False,
        "status_override": False,
    },
    "technician": {
        "md_live_screen": False,
        "master_uploading": False,
        "staff_entry": False,
        "audit_queue": False,
        "logs_view": False,
        "reports": False,
        "pd_admin": False,
        "transfer_requests": False,
        "self_check": False,
        "status_override": False,
    },
}


def get_effective_user_permissions(conn, role, user_name):
    """Return effective feature permission dict for a specific (role, user_name), falling back to role defaults."""
    r_low = str(role or "").strip().lower().replace(" ", "_")
    if r_low == "superadmin":
        r_low = "super_admin"
    u_low = str(user_name or "").strip().lower()
    base = dict(ROLE_DEFAULT_FEATURE_PERMS.get(r_low, ROLE_DEFAULT_FEATURE_PERMS["cce"]))
    is_custom = False
    if r_low and u_low:
        row = conn.execute(
            "SELECT permissions_json FROM user_feature_permissions WHERE LOWER(TRIM(user_role)) = ? AND LOWER(TRIM(user_name)) = ? LIMIT 1",
            (r_low, u_low),
        ).fetchone()
        if row and row["permissions_json"]:
            try:
                ov = json.loads(row["permissions_json"])
                if isinstance(ov, dict):
                    for k, v in ov.items():
                        if k in base:
                            base[k] = bool(v)
                    is_custom = True
            except Exception:
                pass
    return base, is_custom


def user_has_feature_perm(conn, role, user_name, perm_key):
    """Check if specific user has feature permission (custom override or role default)."""
    perms, _ = get_effective_user_permissions(conn, role, user_name)
    return bool(perms.get(perm_key, False))


def _norm_pd_branch(br):
    b = str(br or "").strip().lower()
    if not b or b == "all":
        return ""
    if "rathinam" in b or b in ("rn", "theni - rn"):
        return "rathinam nagar"
    if "palani" in b or "palli" in b or b in ("ps", "pc", "theni - ps"):
        return "palanichettipatti"
    return b


def auto_pick_technician_pair(conn, branch="", exclude_names=None, busy_counts=None):
    """Pick up to 2 technicians strictly within the same branch, balanced by current workload."""
    excl = {str(x).strip().lower() for x in (exclude_names or []) if str(x).strip()}
    br_target = _norm_pd_branch(branch)
    selected = get_saved_selection_list(conn, "technician", branch)
    if not selected:
        selected = get_saved_selection_list(conn, "pickup_tech", branch)
    sel_low = {str(x).strip().lower() for x in (selected or []) if str(x).strip()}

    rows = conn.execute(
        "SELECT name, branch, status FROM technicians ORDER BY id ASC"
    ).fetchall()
    candidates = []
    for r in rows:
        name = str(r["name"] or "").strip()
        if not name or name.lower() in excl:
            continue
        if str(r["status"] or "Active").strip().lower() in {"inactive", "absent", "leave", "off"}:
            continue
        r_br = _norm_pd_branch(r["branch"])
        if br_target and r_br != br_target:
            continue
        if sel_low and name.lower() not in sel_low:
            continue
        candidates.append(name)

    if len(candidates) < 2 and sel_low:
        for r in rows:
            name = str(r["name"] or "").strip()
            if not name or name in candidates or name.lower() in excl:
                continue
            if str(r["status"] or "Active").strip().lower() in {"inactive", "absent", "leave", "off"}:
                continue
            r_br = _norm_pd_branch(r["branch"])
            if br_target and r_br != br_target:
                continue
            candidates.append(name)

    counts = dict(busy_counts or {})
    candidates.sort(key=lambda n: (counts.get(n.lower(), 0), n.lower()))
    return candidates[:2]


def _is_ev_model_name(model_str):
    m = str(model_str or "").strip().lower()
    return any(tok in m for tok in ("iqube", "i-qube", "orbiter", "ev ")) or m == "ev"


def _advisor_eligible_for_vehicle(pd_cat_val, is_ev_veh):
    cat = str(pd_cat_val or "Both").strip().lower()
    if "ev" in cat and "ice" not in cat and "both" not in cat:
        return bool(is_ev_veh)
    if "ice" in cat and "ev" not in cat and "both" not in cat:
        return not bool(is_ev_veh)
    return True


def pick_next_advisor_round_robin(conn, branch="", model_str=""):
    """Pick the next active service advisor strictly in the same branch with EV/ICE/Both eligibility."""
    br_target = _norm_pd_branch(branch)
    selected = get_saved_selection_list(conn, "advisor", branch)
    sel_low = {str(x).strip().lower() for x in (selected or []) if str(x).strip()}
    is_ev_veh = _is_ev_model_name(model_str)
    rows = conn.execute(
        "SELECT name, branch, COALESCE(NULLIF(official_mobile, ''), mobile) AS eff_mob, status, COALESCE(pd_category, 'Both') AS pd_category FROM advisors ORDER BY id ASC"
    ).fetchall()

    pool = []
    for r in rows:
        name = str(r["name"] or "").strip()
        if not name:
            continue
        if str(r["status"] or "Active").strip().lower() in {"inactive", "absent", "leave", "off"}:
            continue
        r_br = _norm_pd_branch(r["branch"])
        if br_target and r_br != br_target:
            continue
        if sel_low and name.lower() not in sel_low:
            continue
        if model_str and not _advisor_eligible_for_vehicle(r["pd_category"], is_ev_veh):
            continue
        pool.append({"name": name, "mobile": clean_mobile_str(r["eff_mob"])})

    if not pool and model_str:
        for r in rows:
            name = str(r["name"] or "").strip()
            if not name or str(r["status"] or "Active").strip().lower() in {"inactive", "absent", "leave", "off"}:
                continue
            r_br = _norm_pd_branch(r["branch"])
            if br_target and r_br != br_target:
                continue
            if sel_low and name.lower() not in sel_low:
                continue
            pool.append({"name": name, "mobile": clean_mobile_str(r["eff_mob"])})

    if not pool:
        for r in rows:
            name = str(r["name"] or "").strip()
            if not name or str(r["status"] or "Active").strip().lower() in {"inactive", "absent", "leave", "off"}:
                continue
            r_br = _norm_pd_branch(r["branch"])
            if br_target and r_br != br_target:
                continue
            pool.append({"name": name, "mobile": clean_mobile_str(r["eff_mob"])})

    if not pool:
        return ("", "")

    # Balance by total assignments in pickup_drop
    assign_rows = conn.execute(
        "SELECT allocated_advisor, COUNT(*) AS cnt FROM pickup_drop "
        "WHERE COALESCE(allocated_advisor, '') != '' GROUP BY allocated_advisor"
    ).fetchall()
    cnt_map = {str(r["allocated_advisor"]).strip().lower(): r["cnt"] for r in assign_rows}
    pool.sort(key=lambda a: (cnt_map.get(a["name"].lower(), 0), a["name"].lower()))
    chosen = pool[0]
    return (chosen["name"], chosen["mobile"])


def compose_pickup_otp_messages(pd_row, cust_row=None, otp_code="", tech_names="", tech_mobile=""):
    """Build WhatsApp / SMS ready confirmation & OTP messages for P&D."""
    p_d = dict(pd_row) if pd_row is not None else {}
    c_d = dict(cust_row) if cust_row is not None else {}
    cname = str(p_d.get("customer_name") or c_d.get("customer_name") or c_d.get("Customer Name") or "Customer").strip()
    reg = str(p_d.get("reg_no") or c_d.get("reg_no") or c_d.get("Regn. No.") or "").strip()
    model = str(p_d.get("model") or c_d.get("model") or c_d.get("Vehicle Model") or "").strip()
    br_info = get_dealer_branding(dealer_code=get_active_dealer_code())
    comp_disp = br_info.get("display_name") or br_info.get("showroom_name") or "Shri Murugesan Motor LLP"
    branch = str(p_d.get("branch") or c_d.get("branch") or c_d.get("Branch") or comp_disp).strip()
    p_time = str(p_d.get("pickup_commitment_time") or p_d.get("pickup_req_time") or "").strip()
    d_time = str(p_d.get("drop_commitment_time") or p_d.get("drop_req_time") or "").strip()
    d_loc = str(p_d.get("dropping_location") or p_d.get("pickup_location") or "").strip()
    d_place = str(p_d.get("drop_place_name") or p_d.get("pickup_place_name") or "").strip()
    total_chg = p_d.get("total_pd_charge") or 0
    otp = str(otp_code or p_d.get("pickup_otp") or "").strip()
    drop_otp = str(p_d.get("drop_otp") or "").strip()
    tech = str(tech_names or p_d.get("allocated_technician") or "Assigned Technician").strip()
    drop_tech = str(p_d.get("allocated_drop_person") or tech).strip()

    cust_msg = (
        f"அன்பார்ந்த {cname}, {comp_disp} ({branch})-இல் தங்களது {model} ({reg}) வாகன சர்வீஸ் பிக்கப் பதிவு செய்யப்பட்டுள்ளது"
        f"{' (' + p_time + ')' if p_time else ''}. Technician: {tech}"
        f"{' (' + tech_mobile + ')' if tech_mobile else ''}. "
        f"Pickup & Drop Charge: Rs.{int(float(total_chg or 0))}. "
        f"{'Pickup OTP: ' + otp + ' — வாகனம் ஒப்படைக்கும்போது டெக்னீஷியனிடம் தெரிவிக்கவும்.' if otp else ''}"
    ).strip()
    tech_msg = (
        f"Pickup Duty - {cname} ({reg}, {model}) | Branch: {branch} | Time: {p_time or 'Scheduled'}"
    ).strip()
    delivery_cust_msg = (
        f"அன்பார்ந்த {cname} அவர்களே, {comp_disp} ({branch})-இல் தங்களது வாகனம் {model} ({reg}) சர்வீஸ் முடிந்து டெலிவரிக்குக் (Delivery) கொண்டு வரப்படுகிறது"
        f"{' (' + d_time + ')' if d_time else ''}. Dropping Staff: {drop_tech}. "
        f"{'Delivery OTP: ' + drop_otp + ' — வாகனத்தைப் பெறும்போது டெலிவரி நபரிடம் தவறாமல் இந்த OTP-ஐத் தெரிவிக்கவும்.' if drop_otp else 'வாகனத்தைப் பெறும்போது Delivery OTP-ஐத் தெரிவிக்கவும்.'}"
    ).strip()
    drop_person_msg = (
        f"DROPPING DUTY ALERT\n• Staff: {drop_tech}\n• Customer: {cname}\n• Vehicle: {model} ({reg})\n• Drop Time: {d_time or 'Scheduled'}\n• Drop Area: {d_place or 'See Map'}\n• Drop Location: {d_loc or 'See Sheet'}"
    ).strip()
    return {
        "customer_message": cust_msg,
        "technician_message": tech_msg,
        "customer_delivery_message": delivery_cust_msg,
        "dropping_person_message": drop_person_msg,
    }


NOT_CONTACTABLE_TOKENS = (
    "not contactable",
    "not picked",
    "no response",
    "not reachable",
    "switch off",
    "switched off",
    "busy",
    "ringing",
    "call disconnected",
)


def is_not_contactable_token(raw_val):
    """Return True if a follow-up / call status indicates customer was not contactable."""
    s = str(raw_val or "").strip().lower()
    if not s:
        return False
    return any(tok in s for tok in NOT_CONTACTABLE_TOKENS)


def has_followup_started(cust_dict_or_row):
    """Return True if a CCE / booking has actually started follow-up on this customer record."""
    if not cust_dict_or_row:
        return False
    r = dict(cust_dict_or_row) if not isinstance(cust_dict_or_row, dict) else cust_dict_or_row

    def _clean(val):
        s = str(val or "").strip()
        return "" if s.lower() in {"nan", "nat", "none", "n/a", "null", "0"} else s

    for k in (
        "f1_date", "f1_status",
        "f2_actual", "f2_status",
        "f3_actual", "f3_status",
        "cb1_actual", "cb1_status",
        "cb2_actual", "cb2_status",
        "cb3_actual", "cb3_status",
        "contacted_status",
        "appointment_date", "appointment_through",
        "resched_1_date", "resched_2_date", "reentry_due_date",
    ):
        if _clean(r.get(k)) or _clean(r.get(CUSTOMER_DB_TO_SHEET_MAP.get(k, ""))):
            return True

    st = _clean(r.get("current_status") or r.get("Current Status")).lower()
    if st and st not in {
        "pending",
        "not started",
        "follow-up not started",
        "service done without follow-up",
        "deferred - within 90 days",
        "hold_90d",
        "90 days hold",
    } and not st.startswith("service done") and not st.startswith("deferred"):
        return True
    return False


def classify_blacklist_reason(cust_dict_or_row):
    """Classify a blacklisted / dropped customer row into a human-readable reason category."""
    if not cust_dict_or_row:
        return "Other Blacklisted"
    r = dict(cust_dict_or_row) if not isinstance(cust_dict_or_row, dict) else cust_dict_or_row
    combined = " | ".join([
        str(r.get("blacklist_status") or r.get("Blacklist Status") or ""),
        str(r.get("current_status") or r.get("Current Status") or ""),
        str(r.get("contacted_status") or r.get("Contacted Status") or ""),
        str(r.get("out_of_station_type") or r.get("Out of Station Type") or ""),
        str(r.get("dropped_reason") or r.get("Dropped Reason") or ""),
        str(r.get("f1_status") or r.get("1st Follow-up Status") or ""),
        str(r.get("f2_status") or r.get("2nd Follow-up Status") or ""),
        str(r.get("f3_status") or r.get("3rd Follow-up Status") or ""),
    ]).lower()

    if "vehicle sold" in combined or "விற்பனை" in combined or "sold" in combined:
        return "Vehicle Sold"
    if "wrong number" in combined or "wrong no" in combined or "invalid number" in combined or "தவறான" in combined:
        return "Wrong Number"
    if "out of station" in combined or "permanently out" in combined or "வெளியூர்" in combined:
        return "Out of Station"
    if "theft" in combined or "stolen" in combined or "missing" in combined or "திருட்டு" in combined:
        return "Vehicle Theft / Missing"
    if "shift" in combined or "transfer" in combined or "relocat" in combined or "இடமாற்றம்" in combined:
        return "Customer Shifted / Transfer"
    if "not available" in combined or "expired" in combined or "no response" in combined:
        return "Customer Not Available"
    return "Other Blacklisted"


def estimate_pd_trip_minutes(km_one_way):
    """Estimate round-trip (up & down) travel + handover minutes for a pickup/drop trip."""
    try:
        km = max(0.0, float(km_one_way or 0.0))
    except Exception:
        km = 0.0
    if km <= 0.0:
        return 20
    return max(20, int(round(2.0 * km * 2.4 + 15.0)))


def _parse_any_datetime(dt_str):
    s = str(dt_str or "").strip()
    if not s:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %I:%M %p",
        "%d-%m-%Y %I:%M %p",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%d/%m/%Y %I:%M %p",
        "%d/%m/%Y %H:%M",
        "%Y-%m-%d",
        "%d-%m-%Y",
    ):
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            pass
    d_iso, slot = extract_date_and_slot_12h(s)
    if d_iso:
        if slot:
            try:
                return datetime.strptime(f"{d_iso} {slot}", "%Y-%m-%d %I:%M %p")
            except Exception:
                pass
        try:
            return datetime.strptime(f"{d_iso} 09:00", "%Y-%m-%d %H:%M")
        except Exception:
            pass
    return None


def predict_next_available_slot(start_dt_str, km_one_way):
    """Return (round_trip_minutes, next_iso_str, next_display_12h) from a scheduled pickup start time."""
    mins = estimate_pd_trip_minutes(km_one_way)
    dt = _parse_any_datetime(start_dt_str)
    if not dt:
        return mins, "", ""
    nxt = dt + timedelta(minutes=mins)
    return mins, nxt.strftime("%Y-%m-%d %H:%M"), nxt.strftime("%d-%m-%Y %I:%M %p")


def derive_customer_stage(cust_dict_or_row):
    """Classify a customer row into a canonical business pipeline stage."""
    if not cust_dict_or_row:
        return "Follow-up Not Started"
    r = dict(cust_dict_or_row) if not isinstance(cust_dict_or_row, dict) else cust_dict_or_row
    st = str(r.get("current_status") or r.get("Current Status") or "").strip().lower()
    f1 = str(r.get("f1_status") or r.get("1st Follow-up Status") or "").strip().lower()
    f2 = str(r.get("f2_status") or r.get("2nd Follow-up Status") or "").strip().lower()
    f3 = str(r.get("f3_status") or r.get("3rd Follow-up Status") or "").strip().lower()
    cs = str(r.get("contacted_status") or r.get("Contacted Status") or "").strip().lower()
    appt = str(r.get("appointment_date") or r.get("Appointment Date") or "").strip()
    bl = str(r.get("blacklist_status") or r.get("Blacklist Status") or "").strip().lower()

    if bl or any(tok in st for tok in ("blacklisted", "wrong number", "vehicle sold", "permanently out", "not available", "shifting")):
        return "Blacklisted"
    if "service done" in st:
        if "without follow-up" in st or "without followup" in st:
            return "Service Done Without Follow-up"
        if "without appointment" in st:
            return "Service Done Without Appointment" if has_followup_started(r) else "Service Done Without Follow-up"
        if appt or str(r.get("appointment_through") or r.get("Appointment Creation Through") or "").strip():
            return "Service Done"
        return "Service Done Without Appointment" if has_followup_started(r) else "Service Done Without Follow-up"
    if "service skipped" in st:
        return "Service Skipped"
    if "dropped" in st or "cancel" in st or "complaint closed" in st:
        return "Dropped"
    if "appointment fixed" in st or "reschedule" in st:
        return "Appointment Fixed"
    if "call back" in st or "callback" in st:
        return "Call Back"
    if "dissatisfied" in st or "complaint" in st:
        return "Dissatisfied"
    if "re entry" in st or "re-entry" in st or "reentry" in st:
        return "Re-entry Appointment"
    if "p&d" in st or "pickup" in st or "otp verified" in st:
        return "Pickup & Drop"
    if "appointment fixed" in st or "reschedule" in st or "appointment" in cs:
        return "Appointment Fixed"
    if "call back" in st or "callback" in st or "call back" in cs:
        return "Call Back"
    if st and "not started" not in st:
        return "In Follow-up"
    if f1 or f2 or f3 or cs:
        return "In Follow-up"
    return "Follow-up Not Started"


def log_followup_transition(
    conn,
    cust_row_before,
    action_type,
    actor_name="",
    actor_role="",
    updates_applied=None,
    from_stage_override=None,
    to_stage_override=None,
    notes="",
    details=None,
):
    """Record a stage transition and CCE activity event inside followup_activity_logs."""
    if not cust_row_before:
        return
    before_dict = dict(cust_row_before)
    after_dict = dict(before_dict)
    if updates_applied:
        after_dict.update(updates_applied)

    from_stage = from_stage_override or derive_customer_stage(before_dict)
    to_stage = to_stage_override or derive_customer_stage(after_dict)
    now_dt = datetime.now()
    now_ts = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    today_iso = now_dt.strftime("%Y-%m-%d")

    cce_name = str(after_dict.get("cce_name") or before_dict.get("cce_name") or "").strip()
    assigned_raw = str(after_dict.get("uploaded_at") or after_dict.get("created_at") or "").strip()
    assigned_date = assigned_raw[:10] if len(assigned_raw) >= 10 else ""

    f_status = str(
        (updates_applied or {}).get("f1_status")
        or (updates_applied or {}).get("f2_status")
        or (updates_applied or {}).get("f3_status")
        or (updates_applied or {}).get("cb1_status")
        or (updates_applied or {}).get("cb2_status")
        or (updates_applied or {}).get("cb3_status")
        or after_dict.get("f1_status")
        or ""
    ).strip()
    c_status = str((updates_applied or {}).get("contacted_status") or after_dict.get("contacted_status") or "").strip()
    appt_dt = str((updates_applied or {}).get("appointment_date") or after_dict.get("appointment_date") or "").strip()

    conn.execute(
        """
        INSERT INTO followup_activity_logs (
            customer_id, cce_name, actor_name, actor_role, action_type,
            from_stage, to_stage, followup_status, contacted_status, appointment_date,
            event_timestamp, event_date, assigned_date, remarks, details_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            before_dict.get("id"),
            cce_name,
            str(actor_name or cce_name or "").strip(),
            str(actor_role or "").strip(),
            str(action_type or "").strip(),
            from_stage,
            to_stage,
            f_status,
            c_status,
            appt_dt,
            now_ts,
            today_iso,
            assigned_date,
            str(notes or "").strip(),
            json.dumps(details or {}, ensure_ascii=False),
        ),
    )


SERVICE_HOLD_WINDOW_DAYS = 90


_SV_MAP_CACHE = {"key": None, "ts": 0.0, "map": None}
_SV_MAP_LOCK = threading.Lock()
_SV_MAP_MAX_AGE = 120.0

_SV_DET_CACHE = {"key": None, "ts": 0.0, "by_reg": None, "by_frame": None}
_SV_DET_LOCK = threading.Lock()


def invalidate_sv_caches():
    """Clear cached service_vehicles lookup maps after uploads or edits."""
    with _SV_MAP_LOCK:
        _SV_MAP_CACHE.update(key=None, ts=0.0, map=None)
    with _SV_DET_LOCK:
        _SV_DET_CACHE.update(key=None, ts=0.0, by_reg=None, by_frame=None)


def _sv_light_fingerprint(conn):
    return tuple(conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(MAX(uploaded_at), '') FROM service_vehicles"
    ).fetchone())


def build_sv_latest_date_map(conn):
    """Cached wrapper: rebuild only when service_vehicles changes (or after 2 min)."""
    import time as _time

    fp = _sv_light_fingerprint(conn)
    key = (DB_PATH, get_active_dealer_code(), fp)
    now = _time.time()
    with _SV_MAP_LOCK:
        if _SV_MAP_CACHE["key"] == key and now - _SV_MAP_CACHE["ts"] < _SV_MAP_MAX_AGE:
            return dict(_SV_MAP_CACHE["map"])
    fresh = _build_sv_latest_date_map_uncached(conn)
    with _SV_MAP_LOCK:
        _SV_MAP_CACHE.update(key=key, ts=now, map=fresh)
    return dict(fresh)


def _build_sv_latest_date_map_uncached(conn):
    """Map normalized reg_no / frame_no -> latest completed Job Card date from service_vehicles (excluding PDI/Cancelled)."""
    rows = conn.execute(
        "SELECT reg_no, frame_no, job_card_date, service_type, jc_status, is_pdi FROM service_vehicles"
    ).fetchall()
    latest = {}
    for rv in rows:
        if rv["is_pdi"]:
            continue
        st_low = re.sub(r"\s+", " ", str(rv["service_type"] or "").strip().lower())
        if "pdi" in st_low:
            continue
        jc_st_low = str(rv["jc_status"] or "").strip().lower()
        if "cancel" in jc_st_low:
            continue
        if any(tok in st_low for tok in NON_IMMEDIATE_SERVICE_TYPES):
            continue
        jc_dt = parse_date_obj(rv["job_card_date"])
        if not jc_dt:
            continue
        for key in (clean_vehicle_id(rv["reg_no"]).lower(), clean_vehicle_id(rv["frame_no"]).lower()):
            if not key:
                continue
            prev = latest.get(key)
            if prev is None or jc_dt > prev:
                latest[key] = jc_dt
    return latest


def get_effective_last_service_date(cust_row, sv_latest_map=None):
    """Return the latest valid service date across customers columns (incl. local_service_date) and service_vehicles."""
    if not cust_row:
        return None
    d = dict(cust_row) if not isinstance(cust_row, dict) else cust_row
    candidates = []
    for col in (
        "last_service_date", "Last Service Date",
        "actual_service_date", "Actual Service Date",
        "local_service_date", "Local Service Date",
    ):
        dt = parse_date_obj(d.get(col))
        if dt:
            candidates.append(dt)
    if sv_latest_map:
        for col in ("reg_no", "Regn. No.", "frame_no", "Frame No"):
            key = clean_vehicle_id(d.get(col)).lower()
            if key and key in sv_latest_map:
                candidates.append(sv_latest_map[key])
    return max(candidates) if candidates else None


def is_customer_within_90d_hold(cust_row, sv_latest_map=None, today_date=None, has_active_pd=False):
    """
    Determine whether an active / not-started customer record must be held (< 90 days since Last Service Date).
    Preserves terminal records and confirmed live Appointments / Pickup & Drop bookings.
    Returns (should_hold: bool, eff_last_dt: date|None, hold_until_dt: date|None).
    """
    if not cust_row:
        return (False, None, None)
    d = dict(cust_row) if not isinstance(cust_row, dict) else cust_row
    st_low = str(d.get("current_status") or d.get("Current Status") or "").strip().lower()
    if st_low == "deferred - within 90 days":
        eff_dt = get_effective_last_service_date(d, sv_latest_map=sv_latest_map)
        hold_until = (eff_dt + timedelta(days=SERVICE_HOLD_WINDOW_DAYS)) if eff_dt else parse_date_obj(d.get("deferred_until"))
        return (True, eff_dt, hold_until)

    if has_active_pd:
        return (False, None, None)

    terminal_or_booked = (
        "service done",
        "blacklisted",
        "vehicle sold",
        "dropped",
        "cancel",
        "skipped",
        "dissatisfied",
        "permanently out",
        "appointment fixed",
        "re entry",
        "re-entry",
        "reschedule",
        "call back",
        "callback",
        "in follow-up",
        "follow-up due",
        "2nd follow-up",
        "3rd follow-up",
        "ringing",
        "rnr",
        "not reachable",
        "switch off",
        "cut the call",
        "incoming call cut",
        "contacted",
        "awaiting s604",
        "not done",
        "not contactable",
        "not interested",
    )
    if any(tok in st_low for tok in terminal_or_booked):
        return (False, None, None)
    if has_followup_started(d):
        return (False, None, None)
    if str(d.get("appointment_date") or "").strip() and "appointment" in st_low:
        return (False, None, None)

    today_d = today_date or datetime.now().date()
    eff_dt = get_effective_last_service_date(d, sv_latest_map=sv_latest_map)
    if not eff_dt:
        return (False, None, None)
    hold_days = SERVICE_HOLD_WINDOW_DAYS
    try:
        hold_days = get_dealer_model_hold_days(d.get("model") or d.get("Model") or "")
    except Exception:
        hold_days = 120
    days_since = (today_d - eff_dt).days
    due_d = parse_date_obj(d.get("service_due_date") or d.get("Service Due Date"))
    svc_low_h = str(d.get("service_type") or d.get("Service Type") or "").lower()
    if "free" in svc_low_h and due_d and due_d > eff_dt:
        km_trig = due_d - timedelta(days=7)
        if today_d >= km_trig:
            return (False, eff_dt, None)
    if 0 <= days_since < hold_days:
        return (True, eff_dt, eff_dt + timedelta(days=hold_days))
    return (False, eff_dt, None)


def sync_existing_90d_holds(conn=None, target_keys=None):
    """
    Non-destructively re-evaluate existing customers against the 90-day
    Last Service Date (plus service_vehicles Job Card dates) and place < 90 day records
    into `Deferred - Within 90 Days` (3-Month Hold) without deleting any row.
    When `target_keys` is provided, only evaluates customers matching those normalized reg/frame keys.
    """
    def _run(c):
        if target_keys is not None and len(target_keys) == 0:
            return {"held_count": 0, "checked_count": 0}
        today = datetime.now().date()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sv_latest = build_sv_latest_date_map(c)

        pd_cid_set = set()
        pd_reg_set = set()
        if target_keys is not None:
            keys_list = sorted({str(k).strip().lower() for k in target_keys if str(k).strip()})
            pd_rows = []
            for idx_k in range(0, len(keys_list), 250):
                chunk = keys_list[idx_k:idx_k + 250]
                ph = ",".join("?" for _ in chunk)
                pd_rows.extend(
                    c.execute(
                        f"""
                        SELECT customer_id, reg_no, frame_no FROM pickup_drop
                        WHERE REPLACE(LOWER(COALESCE(reg_no, '')), ' ', '') IN ({ph})
                           OR REPLACE(LOWER(COALESCE(frame_no, '')), ' ', '') IN ({ph})
                        """,
                        chunk + chunk,
                    ).fetchall()
                )
        else:
            pd_rows = c.execute("SELECT customer_id, reg_no, frame_no FROM pickup_drop").fetchall()
        for pr in pd_rows:
            if pr["customer_id"]:
                pd_cid_set.add(pr["customer_id"])
            for k in (clean_vehicle_id(pr["reg_no"]).lower(), clean_vehicle_id(pr["frame_no"]).lower()):
                if k:
                    pd_reg_set.add(k)

        cust_hold_cols = (
            "id, reg_no, frame_no, model, service_type, service_due_date, current_status, "
            "last_service_date, actual_service_date, local_service_date, appointment_date, "
            "contacted_status, f1_date, f1_status, f2_due, f2_actual, f2_status, "
            "f3_due, f3_actual, f3_status, cb1_date, cb1_actual, cb1_status, "
            "cb2_date, cb2_actual, cb2_status, cb3_date, cb3_actual, cb3_status, "
            "resched_1_date, resched_1_status, resched_2_date, reentry_due_date, reentry_status, "
            "dropped_reason, blacklist_status, complaint_status, cce_name, prior_alert_cce, "
            "deferred_until, excluded_90d_reason, uploaded_at"
        )
        if target_keys is not None:
            rows = []
            for idx_k in range(0, len(keys_list), 250):
                chunk = keys_list[idx_k:idx_k + 250]
                ph = ",".join("?" for _ in chunk)
                rows.extend(
                    c.execute(
                        f"""
                        SELECT {cust_hold_cols} FROM customers
                        WHERE LOWER(TRIM(COALESCE(current_status, ''))) != 'deferred - within 90 days'
                          AND (
                              REPLACE(LOWER(COALESCE(reg_no, '')), ' ', '') IN ({ph})
                              OR REPLACE(LOWER(COALESCE(frame_no, '')), ' ', '') IN ({ph})
                          )
                        ORDER BY id ASC
                        """,
                        chunk + chunk,
                    ).fetchall()
                )
        else:
            rows = c.execute(f"SELECT {cust_hold_cols} FROM customers WHERE LOWER(TRIM(COALESCE(current_status, ''))) != 'deferred - within 90 days' ORDER BY id ASC").fetchall()
        held_count = 0
        for r in rows:
            st_low = str(r["current_status"] or "").strip().lower()
            if st_low == "deferred - within 90 days":
                continue
            has_pd = (r["id"] in pd_cid_set) or (
                clean_vehicle_id(r["reg_no"]).lower() in pd_reg_set
            ) or (
                clean_vehicle_id(r["frame_no"]).lower() in pd_reg_set
            )
            should_hold, eff_dt, hold_until = is_customer_within_90d_hold(
                r, sv_latest_map=sv_latest, today_date=today, has_active_pd=has_pd
            )
            if not should_hold or not eff_dt or not hold_until:
                continue

            cur_lsd = parse_date_obj(r["last_service_date"])
            new_lsd_str = r["last_service_date"]
            if not cur_lsd or eff_dt > cur_lsd:
                new_lsd_str = format_date_iso(eff_dt)

            def_iso = format_date_iso(hold_until)
            reason_str = "Within 90 Days (3-Month Hold)"
            prior_cce = str(r["cce_name"] or "").strip()
            c.execute(
                """
                UPDATE customers
                SET current_status = 'Deferred - Within 90 Days',
                    deferred_until = ?,
                    excluded_90d_reason = ?,
                    last_service_date = ?,
                    prior_alert_cce = CASE WHEN COALESCE(TRIM(prior_alert_cce), '') = '' THEN ? ELSE prior_alert_cce END,
                    updated_at = ?
                WHERE id = ?
                """,
                (def_iso, reason_str, new_lsd_str, prior_cce, now_str, r["id"]),
            )
            log_followup_transition(
                c, r,
                action_type="hold_90d_auto_sync",
                actor_name="Auto 90D Rule",
                actor_role="system",
                updates_applied={
                    "current_status": "Deferred - Within 90 Days",
                    "deferred_until": def_iso,
                    "last_service_date": new_lsd_str,
                },
                to_stage_override="Deferred - Within 90 Days",
                notes=f"Placed in 3-Month Hold until {def_iso} (Last Service: {format_date_iso(eff_dt)})",
            )
            held_count += 1

        if held_count > 0:
            log_sync_event(
                c,
                action_type="sync_90d_hold",
                summary=f"Placed {held_count} existing record(s) into 3-Month Hold (<90 days since Last Service Date)",
                details={"held_count": held_count, "checked_count": len(rows)},
            )
        return {"held_count": held_count, "checked_count": len(rows)}

    if conn is not None:
        return _run(conn)
    with db_session() as own_c:
        return _run(own_c)


# ==============================================================================
# Role Access Matrix, Branch History, Official Mobile & Deadline Helpers
# ==============================================================================

DEFAULT_ROLE_PERMISSIONS_MATRIX = {
    "cce": {
        "followup_dashboard": True,
        "add_new_enquiry": True,
        "online_booking": True,
        "callback_update": True,
        "complaint_create": True,
        "cce_ticker": True,
        "pd_command_window": True,
        "messages_alerts": True,
        "view_history": True,
        "view_revenue": False,
    },
    "advisor": {
        "followup_dashboard": True,
        "psf_cards": True,
        "complaint_resolve": True,
        "pd_advisor_assign": True,
        "technician_whatsapp": True,
        "view_history": True,
        "messages_alerts": True,
        "md_advisor_view": True,
    },
    "admin": {
        "followup_dashboard": True,
        "master_dashboard": True,
        "smart_upload": True,
        "reports_all": True,
        "view_revenue": True,
        "cce_ticker": True,
        "blacklist_audit": True,
        "branch_mapping": True,
        "pd_command_window": True,
        "md_dashboard_view": True,
        "md_workshop_stock": True,
        "md_hourly_avg": True,
        "md_complaints": True,
        "md_cce_appt": True,
        "md_revenue_labour": True,
    },
    "technician": {
        "pd_dashboard": True,
        "pickup_otp_verify": True,
        "drop_otp_verify": True,
        "breakdown_support": True,
        "messages_alerts": True,
    },
    "assistant_technician": {
        "pd_dashboard": True,
        "pickup_otp_verify": True,
        "drop_otp_verify": True,
        "messages_alerts": True,
    },
    "breakdown": {
        "pd_dashboard": True,
        "breakdown_support": True,
        "pickup_otp_verify": True,
        "messages_alerts": True,
    },
    "pickup_drop": {
        "pd_dashboard": True,
        "pickup_otp_verify": True,
        "drop_otp_verify": True,
        "messages_alerts": True,
    },
    "uploader": {
        "smart_upload": True,
        "followup_upload": True,
        "followup_dashboard": False,
    },
}


def seed_default_role_permissions_matrix(conn):
    """Ensure every portal role has a default row in role_permissions_matrix (preserving existing overrides)."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    existing = {
        r["role_name"]: r["permissions_json"]
        for r in conn.execute("SELECT role_name, permissions_json FROM role_permissions_matrix").fetchall()
    }
    for role_name, defaults in DEFAULT_ROLE_PERMISSIONS_MATRIX.items():
        if role_name not in existing:
            conn.execute(
                "INSERT INTO role_permissions_matrix (role_name, permissions_json, updated_at) VALUES (?, ?, ?)",
                (role_name, json.dumps(defaults), now_str),
            )
        else:
            try:
                cur_map = json.loads(existing[role_name] or "{}")
            except Exception:
                cur_map = {}
            changed = False
            for k, v in defaults.items():
                if k not in cur_map:
                    cur_map[k] = v
                    changed = True
            if changed:
                conn.execute(
                    "UPDATE role_permissions_matrix SET permissions_json = ?, updated_at = ? WHERE role_name = ?",
                    (json.dumps(cur_map), now_str, role_name),
                )


def get_role_permissions_matrix(conn=None):
    """Return dict mapping role_name -> permission boolean dict."""
    def _run(c):
        seed_default_role_permissions_matrix(c)
        rows = c.execute("SELECT role_name, permissions_json FROM role_permissions_matrix").fetchall()
        out = {}
        for r in rows:
            try:
                out[r["role_name"]] = json.loads(r["permissions_json"] or "{}")
            except Exception:
                out[r["role_name"]] = dict(DEFAULT_ROLE_PERMISSIONS_MATRIX.get(r["role_name"], {}))
        return out

    if conn is not None:
        return _run(conn)
    with db_session() as own_c:
        return _run(own_c)


def save_role_permissions_matrix(role_name, perms_dict, conn=None):
    """Persist permission toggles for a role into role_permissions_matrix."""
    rn = str(role_name or "").strip().lower()
    if rn not in DEFAULT_ROLE_PERMISSIONS_MATRIX:
        raise ValueError(f"Unsupported role '{role_name}'")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    clean_perms = {str(k): bool(v) for k, v in (perms_dict or {}).items()}

    def _run(c):
        c.execute(
            """
            INSERT INTO role_permissions_matrix (role_name, permissions_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(role_name) DO UPDATE SET
                permissions_json = excluded.permissions_json,
                updated_at = excluded.updated_at
            """,
            (rn, json.dumps(clean_perms), now_str),
        )
        return clean_perms

    if conn is not None:
        return _run(conn)
    with db_session() as own_c:
        return _run(own_c)


def normalize_branch_label(raw_branch):
    """Canonicalize branch names to Rathinam Nagar / Palanichettipatti for SMM; preserve custom dealer branches."""
    s = str(raw_branch or "").strip()
    low = s.lower()
    if not low:
        return ""
    if get_active_dealer_code() == DEFAULT_DEALER_CODE:
        if "palani" in low or "palli" in low or "pc patti" in low or "pcpatti" in low or low in ("ps", "pc", "theni - ps"):
            return "Palanichettipatti"
        if "rathinam" in low or low in ("theni", "rn", "theni - rn") or "main" in low or "shri murugesan" in low or "smm" in low:
            return "Rathinam Nagar"
    return s


def get_dealer_default_branch(conn=None):
    """Return (default_branch_name, has_branches) for the active dealership."""
    brand = get_dealer_branding(conn=conn)
    eff = [str(b.get("name") or "").strip() for b in (brand.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
    return (eff[0] if eff else "Rathinam Nagar"), bool(brand.get("has_branches"))


def resolve_branch_from_jc_no(jc_no):
    """Identify branch directly from DMS Job Card Number series for SMM (3xxx -> Palanichettipatti, >=10000 -> Rathinam Nagar)."""
    if get_active_dealer_code() != DEFAULT_DEALER_CODE:
        return ""
    s = str(jc_no or "").strip().split(".")[0].strip()
    if s.isdigit():
        num = int(s)
        if 1000 <= num <= 9999:
            return "Palanichettipatti"
        if num >= 10000:
            return "Rathinam Nagar"
    return ""


def resolve_branch_by_jc_or_staff(conn, jc_no, staff_role, staff_name, target_date_str="", fallback_branch=""):
    """Prefer JC number series for branch identification; fall back to staff tenure / branch if JC number is absent."""
    jc_br = resolve_branch_from_jc_no(jc_no)
    if jc_br:
        return jc_br
    return resolve_staff_branch(conn, staff_role, staff_name, target_date_str, fallback_branch=fallback_branch)


YAMAHA_MODEL_CODE_MAP = {
    "BGPK": "FASCINO DRUM STD NEW", "DG59": "FASCINO DRUM STD NEW",
    "BGPL": "FASCINO DISC DLX NEW", "DG58": "FASCINO DISC DLX NEW",
    "BGPJ": "FASCINO DISC SPL TFT NEW", "DG57": "FASCINO DISC SPL TFT NEW",
    "BKXE": "RAY ZR DRUM", "BKXP": "RAY ZR DRUM",
    "BKXD": "RAY ZR DISC STD/DLX", "BKXN": "RAY ZR DISC STD/DLX",
    "BKXF": "RAYZR SR WHITE/BLACK", "BKXR": "RAYZR SR WHITE/BLACK",
    "BKXM": "RAYZR SR TFT BLACK/MAT TITAN",
    "BLV7": "AEROX", "BLV8": "AEROX S",
    "D734": "FZ-FI", "D704": "FZ-FI",
    "D735": "FZ RAVE", "D705": "FZ RAVE",
    "D001": "FZ BLUE FLEX",
    "BJEC": "FZS V4 STD NEW", "BXP3": "FZS V4 STD NEW",
    "BST3": "FZS V4 DLX HYBRID",
    "D531": "FZX STD NEW", "D521": "FZX DLX HYBRID",
    "DD41": "XSR 155-RED", "DD42": "XSR 155-SILVER",
    "DD43": "XSR 155-GREEN/BLACK", "DD44": "XSR 155 BLUE",
    "DM44": "R15 S", "BOT5": "R15 S",
    "DM45": "R15V4 STD", "DM4A": "R15V4 STD",
    "DM4B": "R15 V4 MONSTER MOTO GP",
    "DM46": "R15 QSS V4", "D6K1": "R15 QSS V4",
    "DM43": "R15 M SILVER TB", "DM49": "R15 M SILVER TB",
    "BPDT": "R15M SILVER W/D GRAPHICS",
    "BTA1": "R2 STD BLACK/GREY-RED", "D921": "R2M QSS SILVER",
    "BXU5": "MT15 STD", "BXUD": "MT15 STD",
    "BXUB": "MT15 MONSTER MOTO GP",
    "BXU3": "MT15 DLX NEW TFT", "BXUC": "MT15 DLX NEW TFT",
}


YAMAHA_DEFAULT_SCHEDULES = [
    ("FASCINO", "Yamaha Fascino", "scooter", 0, 120, 3000, [[30, 1000, "First Free Service"], [150, 4000, "Second Free Service"], [270, 7000, "Third Free Service"], [390, 10000, "Fourth Free Service"]]),
    ("RAY ZR", "Yamaha Ray ZR", "scooter", 0, 120, 3000, [[30, 1000, "First Free Service"], [150, 4000, "Second Free Service"], [270, 7000, "Third Free Service"], [390, 10000, "Fourth Free Service"]]),
    ("AEROX", "Yamaha Aerox", "scooter", 0, 120, 3000, [[30, 1000, "First Free Service"], [150, 4000, "Second Free Service"], [270, 7000, "Third Free Service"], [390, 10000, "Fourth Free Service"]]),
    ("FZS", "Yamaha FZS", "motorcycle", 0, 120, 3000, [[30, 1000, "First Free Service"], [150, 4000, "Second Free Service"], [270, 7000, "Third Free Service"], [390, 10000, "Fourth Free Service"]]),
    ("FZX", "Yamaha FZX", "motorcycle", 0, 120, 3000, [[30, 1000, "First Free Service"], [150, 4000, "Second Free Service"], [270, 7000, "Third Free Service"], [390, 10000, "Fourth Free Service"]]),
    ("FAZER", "Yamaha Fazer", "motorcycle", 0, 120, 3000, [[30, 1000, "First Free Service"], [150, 4000, "Second Free Service"], [270, 7000, "Third Free Service"], [390, 10000, "Fourth Free Service"]]),
    ("FZ", "Yamaha FZ", "motorcycle", 0, 120, 3000, [[30, 1000, "First Free Service"], [150, 4000, "Second Free Service"], [270, 7000, "Third Free Service"], [390, 10000, "Fourth Free Service"]]),
    ("R15", "Yamaha R15", "motorcycle", 0, 120, 4000, [[30, 1000, "First Free Service"], [150, 5000, "Second Free Service"], [270, 9000, "Third Free Service"], [390, 13000, "Fourth Free Service"]]),
    ("MT15", "Yamaha MT-15", "motorcycle", 0, 120, 4000, [[30, 1000, "First Free Service"], [150, 5000, "Second Free Service"], [270, 9000, "Third Free Service"], [390, 13000, "Fourth Free Service"]]),
    ("XSR", "Yamaha XSR 155", "motorcycle", 0, 120, 4000, [[30, 1000, "First Free Service"], [150, 5000, "Second Free Service"], [270, 9000, "Third Free Service"], [390, 13000, "Fourth Free Service"]]),
    ("R2", "Yamaha R2", "motorcycle", 0, 120, 4000, [[30, 1000, "First Free Service"], [150, 5000, "Second Free Service"], [270, 9000, "Third Free Service"], [390, 13000, "Fourth Free Service"]]),
    ("YAMAHA_DEFAULT", "Yamaha Standard", "motorcycle", 0, 120, 3000, [[30, 1000, "First Free Service"], [150, 4000, "Second Free Service"], [270, 7000, "Third Free Service"], [390, 10000, "Fourth Free Service"]]),
]


def seed_yamaha_schedules(dealer_code=None):
    """Ensure Yamaha model schedules exist in service_schedule_master for the given Yamaha dealer_code."""
    dc = normalize_dealer_code(dealer_code or get_active_dealer_code())
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with raw_db_session() as rconn:
        # Remove leaked TVS-only default schedules from this Yamaha dealership if untouched
        tvs_kws = (
            "XL100", "ZEST", "JUPITER", "JUPITER 125", "NTORQ", "NTORQ 150",
            "SPORT", "STAR CITY", "RADEON", "APACHE", "RAIDER", "RONIN",
            "IQUBE", "ORBITER", "MOTORCYCLE_DEFAULT",
        )
        placeholders = ",".join("?" for _ in tvs_kws)
        rconn.execute(
            f"DELETE FROM service_schedule_master WHERE dealer_code = ? AND UPPER(model_keyword) IN ({placeholders})",
            (dc, *tvs_kws),
        )
        existing = {
            str(r["model_keyword"] or "").strip().upper()
            for r in rconn.execute("SELECT model_keyword FROM service_schedule_master WHERE dealer_code = ?", (dc,)).fetchall()
        }
        for kw, fam, cat, ev, pdays, pkm, steps in YAMAHA_DEFAULT_SCHEDULES:
            if kw.upper() not in existing:
                rconn.execute(
                    """
                    INSERT INTO service_schedule_master (model_keyword, model_family, category, is_ev, paid_days, paid_km, free_steps_json, updated_at, dealer_code)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (kw, fam, cat, ev, pdays, pkm, json.dumps(steps), now_str, dc),
                )


_YAMAHA_DEALER_CACHE = {}


def invalidate_yamaha_dealer_cache():
    _YAMAHA_DEALER_CACHE.clear()


def is_yamaha_dealer(dealer_code=None):
    """Return True when the active (or given) dealership has brand='Yamaha' (cached 60s to avoid nested pool calls)."""
    import time as _t
    dc = normalize_dealer_code(dealer_code or get_active_dealer_code())
    now_ts = _t.monotonic()
    ent = _YAMAHA_DEALER_CACHE.get(dc)
    if ent and (now_ts - ent[1]) < 60.0:
        return ent[0]
    res = ("YASOTHA" in dc) or ("YAMAHA" in dc) or dc.endswith("_YMH")
    try:
        with raw_db_session() as rconn:
            row = rconn.execute(
                "SELECT brand FROM dealerships WHERE UPPER(TRIM(dealer_code)) = ? LIMIT 1",
                (dc,),
            ).fetchone()
            if row:
                b = str(row["brand"] or "").strip().lower()
                if b == "yamaha":
                    res = True
                elif b == "tvs":
                    res = False
    except Exception:
        pass
    _YAMAHA_DEALER_CACHE[dc] = (res, now_ts)
    return res


def resolve_yamaha_model_name(raw_code, fallback_name=""):
    """Map Yamaha DMS 4-6 char model code (e.g. BGPF00, BKX500) to human-readable model name."""
    fb = str(fallback_name or "").strip()
    if fb:
        return fb
    c = str(raw_code or "").strip().upper()
    if not c:
        return ""
    if c in YAMAHA_MODEL_CODE_MAP:
        return YAMAHA_MODEL_CODE_MAP[c]
    if len(c) >= 4 and c[:4] in YAMAHA_MODEL_CODE_MAP:
        return YAMAHA_MODEL_CODE_MAP[c[:4]]
    if c.startswith(("BGP", "DG5")):
        return "YAMAHA FASCINO"
    if c.startswith("BKX"):
        return "YAMAHA RAY ZR"
    if c.startswith("BLV"):
        return "YAMAHA AEROX"
    if c.startswith(("BFJ", "BFH", "D73", "D70", "D00", "BJE", "BXP", "BST")):
        return "YAMAHA FZ"
    if c.startswith(("D53", "D52")):
        return "YAMAHA FZX"
    if c.startswith("DD4"):
        return "YAMAHA XSR 155"
    if c.startswith(("DM4", "BPD", "BPL", "BOT")):
        return "YAMAHA R15"
    if c.startswith("BXU"):
        return "YAMAHA MT15"
    if c.startswith(("BTA", "D92")):
        return "YAMAHA R2"
    return c


def get_yamaha_service_due(sale_date_str, last_service_date_str="", last_service_no=None, model_name=""):
    """Compute (next_service_label, next_due_iso) dynamically from Schedule Master (service_schedule_master)."""
    from datetime import timedelta as _td
    from service_schedule import get_model_schedule
    _, sched = get_model_schedule(model_name or "YAMAHA_DEFAULT")
    paid_days = int(sched.get("paid_days") or 120)
    free_steps = list(sched.get("free_steps") or [])
    if not free_steps:
        free_steps = [(30, 1000, "First Free Service"), (150, 4000, "Second Free Service"), (270, 7000, "Third Free Service"), (390, 10000, "Fourth Free Service")]

    sale_dt = parse_date_obj(sale_date_str)
    last_dt = parse_date_obj(last_service_date_str)
    srv_num = 0
    try:
        s_clean = "".join(ch for ch in str(last_service_no or "") if ch.isdigit())
        if s_clean:
            srv_num = int(s_clean)
    except Exception:
        srv_num = 0

    if last_dt:
        if 1 <= srv_num < len(free_steps) and sale_dt:
            next_idx = srv_num
            fs_days, _, fs_lbl = free_steps[next_idx]
            due_dt = max(sale_dt + _td(days=int(fs_days)), last_dt + _td(days=max(30, paid_days - 30)))
            return (fs_lbl or f"Free Service {next_idx + 1}", due_dt.strftime("%Y-%m-%d"))
        return ("Paid Service", (last_dt + _td(days=paid_days)).strftime("%Y-%m-%d"))

    if sale_dt:
        today = datetime.now().date()
        age = (today - sale_dt).days
        for fs_days, _, fs_lbl in free_steps:
            if age <= int(fs_days) + 30:
                return (fs_lbl, (sale_dt + _td(days=int(fs_days))).strftime("%Y-%m-%d"))
        last_fs_days = int(free_steps[-1][0]) if free_steps else 390
        return ("Paid Service", (sale_dt + _td(days=last_fs_days + paid_days)).strftime("%Y-%m-%d"))
    return ("Paid Service", "")


def resolve_yamaha_bay_branch(conn, service_bay, target_date_str="", fallback_branch="Theni"):
    """Resolve Yamaha branch (e.g. BAY5 -> Palanichettipatti from 2027-01-01) using staff_branch_history ('service_bay')."""
    bay = str(service_bay or "").strip().upper()
    if not bay or bay in ("NAN", "NONE", "NULL"):
        return fallback_branch
    tgt = normalize_date_iso(target_date_str) or ""
    rows = conn.execute(
        """
        SELECT branch, effective_from, effective_to
        FROM staff_branch_history
        WHERE LOWER(TRIM(staff_role)) = 'service_bay'
          AND UPPER(TRIM(staff_name)) = ?
        ORDER BY effective_from DESC, id DESC
        """,
        (bay,),
    ).fetchall()
    for r in rows:
        br = str(r["branch"] or "").strip()
        eff_from = normalize_date_iso(r["effective_from"]) or str(r["effective_from"] or "").strip()
        eff_to = normalize_date_iso(r["effective_to"]) or str(r["effective_to"] or "").strip()
        if not br:
            continue
        if tgt:
            if eff_from and tgt < eff_from:
                continue
            if eff_to and tgt > eff_to:
                continue
        return br
    return fallback_branch


def reapply_yamaha_bay_branch_rules(conn, fallback_branch="Theni"):
    """Re-apply Yamaha Service Bay -> Branch rules to existing service_vehicles rows."""
    rows = conn.execute(
        """
        SELECT id, service_bay, job_card_date, delivery_date, branch, resolved_branch
        FROM service_vehicles
        WHERE TRIM(COALESCE(service_bay, '')) != ''
        """
    ).fetchall()
    upd = []
    for r in rows:
        dt_ref = str(r["delivery_date"] or r["job_card_date"] or "").strip()
        new_br = resolve_yamaha_bay_branch(conn, r["service_bay"], dt_ref, fallback_branch=fallback_branch)
        if new_br != str(r["branch"] or "") or new_br != str(r["resolved_branch"] or ""):
            upd.append((new_br, new_br, r["id"]))
    if upd:
        conn.executemany("UPDATE service_vehicles SET branch = ?, resolved_branch = ? WHERE id = ?", upd)
    return {"sv_updated": len(upd)}


_STAFF_BRANCH_GLOBAL = {"key": None, "ts": 0.0, "data": None}
_STAFF_BRANCH_LOCK = threading.Lock()


def _staff_branch_lookup(conn):
    """Load staff_branch_history + advisor/technician branches with a 60s TTL cache.

    During bulk uploads, service_vehicles/customers writes do not modify staff tables,
    so caching with a short TTL avoids 3,000+ redundant queries per Excel file."""
    import time as _time

    now = _time.monotonic()
    _sb_key = (DB_PATH, get_active_dealer_code())
    with _STAFF_BRANCH_LOCK:
        if (
            _STAFF_BRANCH_GLOBAL["key"] == _sb_key
            and _STAFF_BRANCH_GLOBAL["data"] is not None
            and (now - _STAFF_BRANCH_GLOBAL["ts"]) < 60.0
        ):
            return _STAFF_BRANCH_GLOBAL["data"]
    history = {}
    for r in conn.execute(
        "SELECT staff_role, staff_name, branch, effective_from, effective_to FROM staff_branch_history "
        "ORDER BY effective_from DESC, id DESC"
    ).fetchall():
        key = (str(r["staff_role"] or "").strip().lower(), str(r["staff_name"] or "").strip().lower())
        history.setdefault(key, []).append(r)
    masters = {}
    for role, tbl in (("advisor", "advisors"), ("technician", "technicians")):
        mp = {}
        for r in conn.execute(f"SELECT name, branch FROM {tbl} ORDER BY id ASC").fetchall():
            k = str(r["name"] or "").strip().lower()
            if k and k not in mp:  # first match wins, same as the old LIMIT 1 query
                mp[k] = r["branch"]
        masters[role] = mp
    data = {"history": history, **masters}
    with _STAFF_BRANCH_LOCK:
        _STAFF_BRANCH_GLOBAL.update(key=_sb_key, ts=now, data=data)
    return data


def resolve_staff_branch(conn, staff_role, staff_name, target_date_str="", fallback_branch=""):
    """
    Resolve an Advisor or Technician's branch on a specific date using staff_branch_history
    (effective_from / effective_to) first, falling back to their master table branch.
    """
    s_role = str(staff_role or "").strip().lower()
    s_name = str(staff_name or "").strip()
    if not s_name:
        return normalize_branch_label(fallback_branch)

    dt_obj = parse_date_obj(target_date_str) or datetime.now().date()
    dt_iso = dt_obj.strftime("%Y-%m-%d")

    lookup = _staff_branch_lookup(conn)
    rows = lookup["history"].get((s_role, s_name.lower()), [])

    for r in rows:
        ef_from = format_date_iso(parse_date_obj(r["effective_from"])) or str(r["effective_from"] or "").strip()
        ef_to = format_date_iso(parse_date_obj(r["effective_to"])) or str(r["effective_to"] or "").strip()
        if ef_from and dt_iso < ef_from:
            continue
        if ef_to and dt_iso > ef_to:
            continue
        br = normalize_branch_label(r["branch"])
        if br:
            return br

    if s_role in ("advisor", "technician"):
        m_branch = lookup[s_role].get(s_name.lower())
        if m_branch:
            return normalize_branch_label(m_branch)

    return normalize_branch_label(fallback_branch)


def compute_deadline_2h_str(now_dt=None):
    """Return Present Time + 2 Hours formatted as 'DD-MM-YYYY HH:MM AM/PM'."""
    base = now_dt or datetime.now()
    dl = base + timedelta(hours=2)
    return dl.strftime("%d-%m-%Y %I:%M %p")


def get_staff_official_mobile(row, role_name=""):
    """
    Return Official Number for Advisor/CCE/Admin/Uploader/SuperAdmin;
    Technicians are never split and always use `mobile`.
    """
    if not row:
        return ""
    r = dict(row) if not isinstance(row, dict) else row
    rl = str(role_name or "").strip().lower()
    if "tech" in rl or "breakdown" in rl or "pickup" in rl:
        return str(r.get("mobile") or "").strip()
    return str(r.get("official_mobile") or r.get("mobile") or "").strip()


def auto_revert_expired_temp_cce(conn, today_iso=""):
    """Auto-revert temporary CCE leave assignments whose leave end date has passed."""
    t_iso = str(today_iso or "").strip() or datetime.now().strftime("%Y-%m-%d")
    cur = conn.execute(
        """
        UPDATE customers
        SET temp_assigned_cce = '',
            temp_cce_from = '',
            temp_cce_to = '',
            temp_leave_reason = ''
        WHERE TRIM(COALESCE(temp_assigned_cce, '')) != ''
          AND TRIM(COALESCE(temp_cce_to, '')) != ''
          AND temp_cce_to < ?
        """,
        (t_iso,),
    )
    return int(cur.rowcount or 0)


def cleanup_duplicate_customers(conn):
    """
    Merge and remove duplicate rows in `customers` (linked via Union-Find across
    normalized `reg_no` and `frame_no`).
    Prioritizes active Appointments / Reschedules / Re-entry (by progression depth),
    then Dissatisfied, Call Back, In Follow-up, real Service Done / Terminal, and
    never lets an untouched/auto-deferred row override real work or lose child records.
    Also deduplicates redundant open `pickup_drop` rows linked to the survivor.
    """
    has_reg_dup = conn.execute(
        """
        SELECT 1 FROM customers
        WHERE LOWER(TRIM(COALESCE(reg_no, ''))) NOT IN ('', '0', 'nan', 'nat', 'none', 'null', 'n/a')
        GROUP BY REPLACE(UPPER(TRIM(reg_no)), ' ', '')
        HAVING COUNT(*) > 1
        LIMIT 1
        """
    ).fetchone()
    has_frame_dup = False if has_reg_dup else conn.execute(
        """
        SELECT 1 FROM customers
        WHERE LOWER(TRIM(COALESCE(frame_no, ''))) NOT IN ('', '0', 'nan', 'nat', 'none', 'null', 'n/a')
        GROUP BY REPLACE(UPPER(TRIM(frame_no)), ' ', '')
        HAVING COUNT(*) > 1
        LIMIT 1
        """
    ).fetchone()
    if not has_reg_dup and not has_frame_dup:
        return {"groups_cleaned": 0, "rows_deleted": 0}

    rows = [
        dict(r) for r in conn.execute(
            """
            SELECT id, frame_no, reg_no, model, customer_name, address, landmark,
                   mobile_1, mobile_2, mobile_3, mobile_4, sale_date,
                   last_service_date, last_service_type, last_service_km,
                   service_due_date, branch, prev_service_advisor, prev_service_technician,
                   amc_joining_date, amc_valid_till, amc_availed, amc_pending,
                   current_status, contacted_status, first_msg_sent_date, cce_name, remarks,
                   f1_date, f1_status, f2_actual, f2_status, f3_actual, f3_status,
                   cb1_date, cb1_actual, cb1_status, cb2_date, cb2_actual, cb2_status, cb3_date, cb3_actual, cb3_status,
                   appointment_date, appointment_through, resched_1_date, resched_2_date, reentry_due_date,
                   advisor_calling_status, advisor_retry_1_status, advisor_retry_2_status, complaint_status
            FROM customers
            ORDER BY id ASC
            """
        ).fetchall()
    ]
    if not rows:
        return {"groups_cleaned": 0, "rows_deleted": 0}

    log_cids = {
        int(r["customer_id"])
        for r in conn.execute("SELECT DISTINCT customer_id FROM followup_activity_logs WHERE customer_id IS NOT NULL").fetchall()
    }
    pd_cids = {
        int(r["customer_id"])
        for r in conn.execute("SELECT DISTINCT customer_id FROM pickup_drop WHERE customer_id IS NOT NULL").fetchall()
    }

    parent = list(range(len(rows)))

    def _find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a, b):
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    rk_first = {}
    fk_first = {}
    for idx, r in enumerate(rows):
        rk = clean_vehicle_id(r.get("reg_no")).lower()
        fk = clean_vehicle_id(r.get("frame_no")).lower()
        if rk:
            if rk in rk_first:
                _union(rk_first[rk], idx)
            else:
                rk_first[rk] = idx
        if fk:
            if fk in fk_first:
                _union(fk_first[fk], idx)
            else:
                fk_first[fk] = idx

    groups = {}
    for idx, r in enumerate(rows):
        groups.setdefault(_find(idx), []).append(r)

    merge_cols = [
        "frame_no", "reg_no", "model", "customer_name", "address", "landmark",
        "mobile_1", "mobile_2", "mobile_3", "mobile_4", "sale_date",
        "last_service_date", "last_service_type", "last_service_km",
        "service_due_date", "branch", "prev_service_advisor", "prev_service_technician",
        "amc_joining_date", "amc_valid_till", "amc_availed", "amc_pending",
    ]
    child_fk_tables = (
        "followup_activity_logs",
        "pickup_drop",
        "psf_cards",
        "portal_messages",
        "call_button_clicks",
        "card_open_events",
        "blacklisted_reentry_audit",
        "transfer_requests",
        "booking_links",
        "cce_overtake_alerts",
        "misuse_audit_logs",
    )
    groups_cleaned = 0
    rows_deleted = 0

    def _score(it):
        cid = int(it["id"])
        st = str(it.get("current_status") or "").strip().lower()
        fu = 1 if (has_followup_started(it) or str(it.get("first_msg_sent_date") or "").strip()) else 0
        has_ref = 1 if (cid in log_cids or cid in pd_cids) else 0
        is_blank = st in {"", "pending", "not started", "follow-up not started", "deferred - within 90 days"}
        is_term = any(tok in st for tok in CLOSED_OR_DONE_STATUS_TOKENS)
        if is_blank and not fu:
            tier, depth = 0, 0
        elif not is_term and ("appointment" in st or "reschedule" in st or "re-entry" in st or "re entry" in st):
            depth = sum(1 for k in ("appointment_date", "resched_1_date", "resched_2_date", "reentry_due_date") if str(it.get(k) or "").strip())
            tier = 5
        elif not is_term and ("dissatisfied" in st or "complaint" in st):
            depth = sum(1 for k in ("advisor_calling_status", "advisor_retry_1_status", "advisor_retry_2_status", "complaint_status") if str(it.get(k) or "").strip())
            tier = 4
        elif not is_term and (fu or not is_blank):
            depth = sum(1 for k in ("cb3_date", "cb2_date", "cb1_date", "f3_actual", "f2_actual", "f1_date") if str(it.get(k) or "").strip())
            tier = 3
        elif "service done" in st and ("without" not in st):
            depth = sum(1 for k in ("appointment_date", "resched_1_date", "resched_2_date", "f1_date") if str(it.get(k) or "").strip())
            tier = 2
        elif "service done" in st or "blacklisted" in st or "dropped" in st or "skipped" in st:
            depth = 1
            tier = 1
        else:
            depth = 0
            tier = 0
        return (tier, depth, fu, has_ref, -cid)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    repoint_pairs = []
    delete_ids = []
    survivor_ids = []
    for _, items in groups.items():
        if len(items) < 2:
            continue

        items_sorted = sorted(items, key=_score, reverse=True)
        primary = items_sorted[0]
        dups = items_sorted[1:]

        updates = {}
        for col in merge_cols:
            if not str(primary.get(col) or "").strip():
                for d in dups:
                    dv = str(d.get(col) or "").strip()
                    if dv:
                        updates[col] = dv
                        primary[col] = dv
                        break

        best_lsd = parse_date_obj(primary.get("last_service_date"))
        for d in dups:
            dl = parse_date_obj(d.get("last_service_date"))
            if dl and (not best_lsd or dl > best_lsd):
                best_lsd = dl
                updates["last_service_date"] = dl.strftime("%Y-%m-%d")

        merged_notes = []
        for d in dups:
            dst = str(d.get("current_status") or "").strip()
            dcce = str(d.get("cce_name") or "").strip()
            drem = str(d.get("remarks") or "").strip()
            if dst or drem:
                snippet = f"[Merged dup #{d['id']} ({dst or 'Not Started'}, CCE: {dcce or '-'})"
                if drem and drem.lower() != "nan":
                    snippet += f": {drem[:140]}"
                snippet += "]"
                if snippet not in str(primary.get("remarks") or ""):
                    merged_notes.append(snippet)
        if merged_notes:
            old_p_rem = str(primary.get("remarks") or "").strip()
            comb = f"{old_p_rem} | {' | '.join(merged_notes)}".strip(" |") if old_p_rem and old_p_rem.lower() != "nan" else " | ".join(merged_notes)
            updates["remarks"] = comb[:3500]
            updates["updated_at"] = now_str

        if updates:
            set_sql = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(f"UPDATE customers SET {set_sql} WHERE id = ?", list(updates.values()) + [primary["id"]])

        dup_ids = [int(d["id"]) for d in dups]
        for did in dup_ids:
            repoint_pairs.append((primary["id"], did))
            delete_ids.append((did,))
            rows_deleted += 1

        survivor_ids.append(int(primary["id"]))
        groups_cleaned += 1

    if repoint_pairs:
        conn.executemany(
            "UPDATE customers SET parent_customer_id = ? WHERE parent_customer_id = ?",
            repoint_pairs,
        )
        for tbl in child_fk_tables:
            conn.executemany(f"UPDATE {tbl} SET customer_id = ? WHERE customer_id = ?", repoint_pairs)
        conn.executemany("DELETE FROM customers WHERE id = ?", delete_ids)

    # Keep at most 1 open/active pickup_drop row per survivor (avoid orphaned duplicate P&D cards)
    if survivor_ids:
        pd_by_surv = {}
        for idx_s in range(0, len(survivor_ids), 250):
            chunk_s = survivor_ids[idx_s:idx_s + 250]
            ph_s = ",".join("?" for _ in chunk_s)
            for pr in conn.execute(
                f"""
                SELECT id, customer_id, pickup_status, drop_status, allocated_technician,
                       booking_confirmation_status, pickup_otp_status
                FROM pickup_drop
                WHERE customer_id IN ({ph_s})
                ORDER BY id ASC
                """,
                chunk_s,
            ).fetchall():
                pd_by_surv.setdefault(int(pr["customer_id"]), []).append(dict(pr))
        pd_del_ids = []
        for sid in survivor_ids:
            pd_linked = pd_by_surv.get(sid, [])
            open_pds = [
                x for x in pd_linked
                if not any(tok in (str(x.get("pickup_status") or "") + " " + str(x.get("drop_status") or "")).lower() for tok in ("drop", "cancel", "delivered", "completed"))
            ]
            if len(open_pds) > 1:
                def _pd_rank(px):
                    alloc = 1 if str(px.get("allocated_technician") or "").strip() else 0
                    conf = 1 if str(px.get("booking_confirmation_status") or "").strip().lower() == "confirmed" else 0
                    otp_v = 1 if str(px.get("pickup_otp_status") or "").strip().lower() == "verified" else 0
                    return (otp_v, alloc, conf, int(px["id"]))
                keep_pd = max(open_pds, key=_pd_rank)
                for extra_pd in open_pds:
                    if int(extra_pd["id"]) != int(keep_pd["id"]):
                        pd_del_ids.append((extra_pd["id"],))
        if pd_del_ids:
            conn.executemany("DELETE FROM pickup_drop WHERE id = ?", pd_del_ids)

    return {"groups_cleaned": groups_cleaned, "rows_deleted": rows_deleted}


def find_sibling_customer_with_active_appointment(conn, reg_no="", frame_no="", exclude_customer_id=None):
    """
    Return the first OTHER customer row matching `reg_no` or `frame_no` that already holds an
    active (non-terminal) Appointment / Reschedule / Re-entry, preventing double bookings.
    """
    rk = clean_vehicle_id(reg_no).upper()
    fk = clean_vehicle_id(frame_no).upper()
    if not rk and not fk:
        return None
    excl = int(exclude_customer_id) if exclude_customer_id not in (None, "", 0, "0") else -1
    rows = conn.execute(
        """
        SELECT id, reg_no, frame_no, customer_name, cce_name, current_status, appointment_date, resched_1_date, resched_2_date
        FROM customers
        WHERE id != ?
          AND (
              (? != '' AND REPLACE(UPPER(TRIM(COALESCE(reg_no, ''))), ' ', '') = ?)
              OR (? != '' AND REPLACE(UPPER(TRIM(COALESCE(frame_no, ''))), ' ', '') = ?)
          )
        ORDER BY id ASC
        """,
        (excl, rk, rk, fk, fk),
    ).fetchall()
    for r in rows:
        st_l = str(r["current_status"] or "").strip().lower()
        if any(tok in st_l for tok in CLOSED_OR_DONE_STATUS_TOKENS):
            continue
        if ("appointment" in st_l or "reschedule" in st_l or "re-entry" in st_l or "re entry" in st_l or
                str(r["appointment_date"] or "").strip() or str(r["resched_1_date"] or "").strip() or str(r["resched_2_date"] or "").strip()):
            return dict(r)
    return None


def repair_overridden_stale_reschedule_fields(conn):
    """
    Clear leftover resched_1_*/resched_2_*/reentry_* fields when Super Admin Status Override
    or recovery reset `current_status` back to `Appointment Fixed (...)` or `Call Back`.
    """
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """
        SELECT id, current_status, resched_1_date, resched_2_date, reentry_due_date, cb1_date
        FROM customers
        WHERE (
            TRIM(COALESCE(resched_1_date, '')) != ''
            OR TRIM(COALESCE(resched_2_date, '')) != ''
            OR TRIM(COALESCE(reentry_due_date, '')) != ''
        )
        AND (
            LOWER(TRIM(COALESCE(current_status, ''))) LIKE 'appointment fixed%'
            OR LOWER(TRIM(COALESCE(current_status, ''))) LIKE '%call back%'
        )
        AND LOWER(COALESCE(current_status, '')) NOT LIKE '%reschedule%'
        AND LOWER(COALESCE(current_status, '')) NOT LIKE '%re-entry%'
        AND LOWER(COALESCE(current_status, '')) NOT LIKE '%re entry%'
        """
    ).fetchall()
    upd_params = [(now_str, r["id"]) for r in rows]
    if upd_params:
        conn.executemany(
            """
            UPDATE customers
            SET resched_1_date = '',
                resched_1_status = '',
                resched_1_not_done_reason = '',
                resched_1_calling_date = '',
                resched_2_date = '',
                resched_2_calling_date = '',
                reentry_creation_date = '',
                reentry_creation_through = '',
                reentry_due_date = '',
                reentry_status = '',
                appointment_not_done_reason = '',
                updated_at = ?
            WHERE id = ?
            """,
            upd_params,
        )
    return len(upd_params)


_ONE_TIME_DEDUP_DONE = False


def ensure_one_time_dup_cleanup(conn):
    """Run one-time dedup + heal + override repair under non-blocking PG advisory lock."""
    global _ONE_TIME_DEDUP_DONE
    if _ONE_TIME_DEDUP_DONE:
        return False
    if USE_POSTGRES:
        try:
            got = conn.execute("SELECT pg_try_advisory_xact_lock(88421002)").fetchone()
            if not got or not got[0]:
                return False
        except Exception:
            pass
    marker_key = "dedup_uf_v2"
    if get_portal_setting(conn, marker_key, "") == "1":
        _ONE_TIME_DEDUP_DONE = True
        return False
    cleanup_duplicate_customers(conn)
    repair_corrupted_not_started_statuses(conn)
    repair_overridden_stale_reschedule_fields(conn)
    set_portal_setting(conn, marker_key, "1", actor="system_auto_dedup")
    _ONE_TIME_DEDUP_DONE = True
    return True


def reapply_branch_tenure_for_staff(conn, staff_role, staff_name):
    """
    Re-resolve `resolved_branch` on service_vehicles (S604/S605) and `branch` on active
    customers for an Advisor/Technician after their branch tenure history is updated.
    """
    s_role = str(staff_role or "").strip().lower()
    s_name = str(staff_name or "").strip()
    if not s_name or s_role not in {"advisor", "technician"}:
        return {"sv_updated": 0, "cust_updated": 0}
    col = "advisor_name" if s_role == "advisor" else "technician_name"
    sv_rows = conn.execute(
        f"SELECT id, job_card_date, veh_in_time, branch, resolved_branch FROM service_vehicles WHERE LOWER(TRIM({col})) = ?",
        (s_name.lower(),),
    ).fetchall()
    sv_upd = 0
    for sr in sv_rows:
        dt_ref = format_date_iso(parse_date_obj(sr["veh_in_time"])) or format_date_iso(parse_date_obj(sr["job_card_date"]))
        new_br = resolve_staff_branch(conn, s_role, s_name, dt_ref, fallback_branch=sr["branch"])
        if new_br and new_br != (sr["resolved_branch"] or ""):
            conn.execute("UPDATE service_vehicles SET resolved_branch = ? WHERE id = ?", (new_br, sr["id"]))
            sv_upd += 1

    cust_upd = 0
    if s_role == "advisor":
        c_rows = conn.execute(
            "SELECT id, last_service_date, actual_service_date, branch FROM customers WHERE LOWER(TRIM(prev_service_advisor)) = ? AND LOWER(COALESCE(current_status,'')) NOT LIKE '%service done%'",
            (s_name.lower(),),
        ).fetchall()
        for cr in c_rows:
            dt_ref = format_date_iso(parse_date_obj(cr["actual_service_date"])) or format_date_iso(parse_date_obj(cr["last_service_date"]))
            new_br = resolve_staff_branch(conn, "advisor", s_name, dt_ref, fallback_branch=cr["branch"])
            if new_br and new_br != (cr["branch"] or ""):
                conn.execute("UPDATE customers SET branch = ? WHERE id = ?", (new_br, cr["id"]))
                cust_upd += 1
    return {"sv_updated": sv_upd, "cust_updated": cust_upd}


def log_security_tamper(user_name, actual_role, attempted_role, endpoint, ip_address="", details=""):
    """Log role/data tamper attempt and raise immediate Super Admin alert broadcast."""
    try:
        with db_session() as conn:
            conn.execute(
                """
                INSERT INTO security_audit_logs (user_name, actual_role, attempted_role, endpoint, ip_address, details)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(user_name or "Unknown").strip(),
                    str(actual_role or "").strip(),
                    str(attempted_role or "").strip(),
                    str(endpoint or "").strip(),
                    str(ip_address or "").strip(),
                    str(details or "").strip(),
                ),
            )
            alert_txt = (
                f"🚨 SECURITY TAMPER ALERT: User '{user_name or 'Unknown'}' "
                f"(Actual Role: {actual_role or 'unknown'}) attempted unauthorized '{attempted_role}' "
                f"access on {endpoint}. IP: {ip_address or '-'}"
            )
            conn.execute(
                "INSERT INTO portal_broadcasts (message, sender_name, is_active, target_roles) VALUES (?, 'Security Tamper Alert', 1, 'super_admin')",
                (alert_txt,),
            )
    except Exception:
        pass


def log_misuse_event(
    conn=None,
    actor_name="",
    actor_role="",
    action_endpoint="",
    misuse_category="",
    cust_row=None,
    customer_id=None,
    reg_no="",
    customer_name="",
    details="",
    was_blocked=1,
):
    """Persist blocked or detected staff misuse attempts into misuse_audit_logs for Super Admin oversight."""
    try:
        from flask import has_request_context, request, session

        eff_actor = str(actor_name or "").strip()
        eff_role = str(actor_role or "").strip().lower()
        eff_ep = str(action_endpoint or "").strip()
        if has_request_context():
            if not eff_actor:
                eff_actor = str(session.get("user_name") or "").strip()
            if not eff_role:
                eff_role = str(session.get("user_role") or "").strip().lower()
            if not eff_ep:
                eff_ep = str(request.path or "").strip()

        cid = customer_id
        r_no = str(reg_no or "").strip()
        c_nm = str(customer_name or "").strip()
        if cust_row is not None:
            rdict = dict(cust_row) if not isinstance(cust_row, dict) else cust_row
            if cid is None and rdict.get("id") is not None:
                cid = int(rdict.get("id"))
            if not r_no:
                r_no = str(rdict.get("reg_no") or rdict.get("frame_no") or "").strip()
            if not c_nm:
                c_nm = str(rdict.get("customer_name") or "").strip()
            if not eff_actor:
                eff_actor = str(rdict.get("temp_assigned_cce") or rdict.get("cce_name") or "").strip()

        now_dt = datetime.now()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        today_iso = now_dt.strftime("%Y-%m-%d")
        params = (
            now_str,
            today_iso,
            eff_actor or "Unknown",
            eff_role or "unknown",
            eff_ep,
            str(misuse_category or "Validation Block").strip(),
            int(cid) if cid is not None else None,
            r_no,
            c_nm,
            str(details or "").strip(),
            1 if was_blocked else 0,
        )
        sql = """
            INSERT INTO misuse_audit_logs (
                event_timestamp, event_date, actor_name, actor_role, action_endpoint,
                misuse_category, customer_id, reg_no, customer_name, details, was_blocked
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        if conn is not None:
            conn.execute(sql, params)
        else:
            with db_session() as own_conn:
                own_conn.execute(sql, params)
    except Exception:
        pass


def reject_with_misuse_log(message, category, status_code=400, conn=None, cust_row=None, customer_id=None, endpoint=""):
    """Record a blocked misuse attempt into misuse_audit_logs and return a Flask JSON error response."""
    from flask import jsonify

    log_misuse_event(
        conn=conn,
        action_endpoint=endpoint,
        misuse_category=category,
        cust_row=cust_row,
        customer_id=customer_id,
        details=message,
        was_blocked=1,
    )
    return jsonify({"status": "error", "message": message}), status_code


def detect_request_device_type(req=None, client_hint=""):
    """Return 'Mobile' or 'Desktop' using request User-Agent and optional client hint."""
    hint = str(client_hint or "").strip().lower()
    ua_low = str((req.headers.get("User-Agent") if req else "") or "").lower()
    if any(k in ua_low for k in ("mobile", "android", "iphone", "ipad", "ipod")):
        return "Mobile"
    if hint == "mobile":
        return "Mobile"
    return "Desktop"


def record_card_open_event(
    conn,
    customer_id,
    user_name="",
    login_id="",
    user_role="",
    page_type="",
    device_type="Desktop",
):
    """Record when a staff user opens a customer card for server-side timing verification."""
    if not customer_id:
        return None
    now_dt = datetime.now()
    cur = conn.execute(
        """
        INSERT INTO card_open_events (
            user_name, login_id, user_role, customer_id, page_type, device_type, opened_at, open_date
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(user_name or "").strip(),
            str(login_id or "").strip(),
            str(user_role or "").strip().lower(),
            int(customer_id),
            str(page_type or "").strip(),
            str(device_type or "Desktop").strip(),
            now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            now_dt.strftime("%Y-%m-%d"),
        ),
    )
    return cur.lastrowid


def record_call_button_click(
    conn,
    user_name="",
    login_id="",
    user_role="",
    customer_id=None,
    reg_no="",
    phone_number="",
    device_type="Desktop",
    page_type="",
    source_btn="",
    dialer_handoff=0,
    handoff_secs=0.0,
):
    """Persist an in-app tel: Call button click event (Mobile vs Desktop)."""
    now_dt = datetime.now()
    cur = conn.execute(
        """
        INSERT INTO call_button_clicks (
            user_name, login_id, user_role, customer_id, reg_no, phone_number,
            device_type, page_type, source_btn, dialer_handoff, handoff_secs,
            clicked_at, click_date
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(user_name or "").strip(),
            str(login_id or "").strip(),
            str(user_role or "").strip().lower(),
            int(customer_id) if customer_id not in (None, "", 0, "0") else None,
            str(reg_no or "").strip(),
            str(phone_number or "").strip(),
            str(device_type or "Desktop").strip(),
            str(page_type or "").strip(),
            str(source_btn or "").strip(),
            1 if dialer_handoff else 0,
            float(handoff_secs or 0.0),
            now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            now_dt.strftime("%Y-%m-%d"),
        ),
    )
    return cur.lastrowid


_TRACKED_CCE_CALL_ACTIONS_SQL = (
    "('followup_round_1','followup_round_2','followup_round_3','callback_update',"
    "'reschedule','appointment_not_contactable','appointment_dropped')"
)


def evaluate_call_timing_and_classify(
    conn,
    customer_id,
    actor_name="",
    status_label="",
    is_non_contactable=False,
    open_event_id=None,
    now_dt=None,
):
    """
    Evaluate card open-to-save duration, app Call click (Mobile vs Desktop vs Manual Dial),
    inter-card gap, and Original vs Suspicious/Duplicate classification.
    Returns (blocked_msg_or_None, metrics_dict).
    """
    now_dt = now_dt or datetime.now()
    today_iso = now_dt.strftime("%Y-%m-%d")
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    actor_clean = str(actor_name or "").strip()

    open_row = None
    if open_event_id:
        open_row = conn.execute(
            "SELECT id, opened_at, device_type FROM card_open_events WHERE id = ? AND customer_id = ?",
            (int(open_event_id), int(customer_id)),
        ).fetchone()
    if not open_row:
        open_row = conn.execute(
            """
            SELECT id, opened_at, device_type FROM card_open_events
            WHERE customer_id = ? AND open_date = ?
              AND (? = '' OR LOWER(TRIM(user_name)) = LOWER(?))
            ORDER BY id DESC LIMIT 1
            """,
            (int(customer_id), today_iso, actor_clean, actor_clean),
        ).fetchone()

    open_to_save_secs = None
    if open_row and open_row["opened_at"]:
        odt = parse_dt_flexible(open_row["opened_at"])
        if odt:
            open_to_save_secs = max(0.0, round((now_dt - odt).total_seconds(), 1))

    app_clicks = conn.execute(
        """
        SELECT id, clicked_at, device_type, dialer_handoff, handoff_secs, phone_number
        FROM call_button_clicks
        WHERE customer_id = ? AND click_date = ?
          AND (? = '' OR LOWER(TRIM(user_name)) = LOWER(?))
        ORDER BY id DESC
        """,
        (int(customer_id), today_iso, actor_clean, actor_clean),
    ).fetchall()

    app_call_device = ""
    call_mode = "manual_dial"
    call_to_save_secs = None
    dialer_handoff = False
    if app_clicks:
        latest = app_clicks[0]
        app_call_device = str(latest["device_type"] or "Desktop").strip()
        call_mode = "mobile_app_call" if app_call_device.lower() == "mobile" else "desktop_app_call"
        cdt = parse_dt_flexible(latest["clicked_at"])
        if cdt:
            call_to_save_secs = max(0.0, round((now_dt - cdt).total_seconds(), 1))
        dialer_handoff = any(int(r["dialer_handoff"] or 0) == 1 for r in app_clicks)

    prev_other_row = None
    if actor_clean:
        prev_other_row = conn.execute(
            f"""
            SELECT event_timestamp FROM followup_activity_logs
            WHERE event_date = ?
              AND LOWER(TRIM(COALESCE(actor_name, cce_name, ''))) = LOWER(?)
              AND COALESCE(customer_id, 0) != ?
              AND action_type IN {_TRACKED_CCE_CALL_ACTIONS_SQL}
            ORDER BY id DESC LIMIT 1
            """,
            (today_iso, actor_clean, int(customer_id)),
        ).fetchone()

    inter_card_gap_secs = None
    if prev_other_row and prev_other_row["event_timestamp"]:
        pdt = parse_dt_flexible(prev_other_row["event_timestamp"])
        if pdt:
            inter_card_gap_secs = max(0.0, round((now_dt - pdt).total_seconds(), 1))

    repeat_row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt FROM followup_activity_logs
        WHERE event_date = ? AND customer_id = ?
          AND (? = '' OR LOWER(TRIM(COALESCE(actor_name, cce_name, ''))) = LOWER(?))
          AND action_type IN {_TRACKED_CCE_CALL_ACTIONS_SQL}
        """,
        (today_iso, int(customer_id), actor_clean, actor_clean),
    ).fetchone()
    same_day_repeat_count = int((repeat_row["cnt"] if repeat_row else 0) or 0)

    blocked_msg = None
    if is_non_contactable:
        if call_to_save_secs is not None and call_to_save_secs < 8.0:
            blocked_msg = (
                f"⏱️ Call பட்டன் அழுத்தி {int(call_to_save_secs)} விநாடியே ஆகிறது! "
                f"'{status_label or 'Not Contactable'}' பதிவு செய்ய குறைந்தபட்சம் 8 விநாடிகள் கால் முயற்சி செய்யவும்."
            )
        elif (
            call_mode == "manual_dial"
            and open_to_save_secs is not None
            and open_to_save_secs < 8.0
            and inter_card_gap_secs is not None
            and inter_card_gap_secs < 15.0
        ):
            blocked_msg = (
                f"⏱️ அடுத்தடுத்த கார்டுகளை மிக வேகமாக ({int(inter_card_gap_secs)}s இடைவெளியில்) "
                f"'{status_label or 'Not Contactable'}' போட முடியாது! குறைந்தபட்சம் 15 விநாடிகள் கழித்துப் பதியவும்."
            )

    if blocked_msg is None and open_row:
        try:
            conn.execute("UPDATE card_open_events SET closed_at = ? WHERE id = ?", (now_str, open_row["id"]))
        except Exception:
            pass

    if same_day_repeat_count >= 1:
        validity_status = "Duplicate / Repeat"
        validity_reason = f"Same-day repeat entry (#{same_day_repeat_count + 1})"
    elif (
        (call_to_save_secs is not None and call_to_save_secs < 10.0 and is_non_contactable)
        or (open_to_save_secs is not None and open_to_save_secs < 10.0 and inter_card_gap_secs is not None and inter_card_gap_secs < 15.0)
        or (inter_card_gap_secs is not None and inter_card_gap_secs < 12.0)
    ):
        validity_status = "Suspicious / Rapid"
        reasons = []
        if call_to_save_secs is not None and call_to_save_secs < 10.0:
            reasons.append(f"App Call->Save {int(call_to_save_secs)}s")
        if open_to_save_secs is not None and open_to_save_secs < 10.0:
            reasons.append(f"Open->Save {int(open_to_save_secs)}s")
        if inter_card_gap_secs is not None and inter_card_gap_secs < 15.0:
            reasons.append(f"Gap {int(inter_card_gap_secs)}s")
        validity_reason = " | ".join(reasons) or "Rapid entry"
    elif call_mode == "mobile_app_call":
        validity_status = "Original (Mobile App Call)"
        validity_reason = f"Mobile App Call ({int(call_to_save_secs or open_to_save_secs or 0)}s)"
    elif call_mode == "desktop_app_call":
        validity_status = "Original (System Call)"
        validity_reason = f"System Call Click ({int(call_to_save_secs or open_to_save_secs or 0)}s)"
    else:
        validity_status = "Original (Manual Dial)"
        validity_reason = (
            f"Manual Dial (Gap {int(inter_card_gap_secs) if inter_card_gap_secs is not None else '-'}s, "
            f"Open {int(open_to_save_secs) if open_to_save_secs is not None else '-'}s)"
        )

    metrics = {
        "call_mode": call_mode,
        "app_call_device": app_call_device,
        "app_call_count_today": len(app_clicks),
        "dialer_handoff": dialer_handoff,
        "open_to_save_secs": open_to_save_secs,
        "call_to_save_secs": call_to_save_secs,
        "inter_card_gap_secs": inter_card_gap_secs,
        "same_day_repeat_count": same_day_repeat_count,
        "validity_status": validity_status,
        "validity_reason": validity_reason,
    }
    return blocked_msg, metrics


def backup_database(dest_path):
    """Consistent online backup (safe while the app is writing; plain file copy is not in WAL mode)."""
    if USE_POSTGRES:
        return  # Supabase takes care of database backups
    tmp_path = dest_path + ".tmp"
    src = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        dst = sqlite3.connect(tmp_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    os.replace(tmp_path, dest_path)


def run_storage_cleanup(uploads_days=30, logs_days=90, backup_keep=7):
    """
    Auto-erase old temporary uploads (>30d), prune temporary logs (>90d),
    and rotate daily SQLite backups (keep last 7) for balasanga.in server health.
    Never deletes customers, service_vehicles, or vehicle_sales data.
    """
    import time

    from paths import writable_dir

    base_dir = os.path.dirname(os.path.abspath(__file__))
    uploads_dir = writable_dir("uploads")
    backups_dir = os.path.join(base_dir, "sql_data", "backups")
    if not USE_POSTGRES:
        os.makedirs(backups_dir, exist_ok=True)

    now_ts = time.time()
    deleted_uploads = 0
    if os.path.isdir(uploads_dir):
        cutoff_u = now_ts - (uploads_days * 86400)
        for fn in os.listdir(uploads_dir):
            fp = os.path.join(uploads_dir, fn)
            if os.path.isfile(fp) and os.path.getmtime(fp) < cutoff_u:
                try:
                    os.remove(fp)
                    deleted_uploads += 1
                except Exception:
                    pass

    cutoff_dt = (datetime.now() - timedelta(days=logs_days)).strftime("%Y-%m-%d %H:%M:%S")
    pruned_logs = 0
    with db_session() as conn:
        for tbl, col in (
            ("login_sessions", "created_at"),
            ("dismissed_notifications", "dismissed_at"),
            ("sync_logs", "created_at"),
            ("upload_rejected_records", "created_at"),
        ):
            try:
                cur = conn.execute(f"DELETE FROM {tbl} WHERE {col} != '' AND {col} < ?", (cutoff_dt,))
                pruned_logs += int(cur.rowcount or 0)
            except Exception:
                pass

    # Create today's backup and rotate old backups keeping last `backup_keep`
    today_tag = datetime.now().strftime("%Y-%m-%d")
    backup_file = os.path.join(backups_dir, f"tvs_followup_{today_tag}.db")
    if os.path.isfile(DB_PATH) and not os.path.isfile(backup_file):
        try:
            backup_database(backup_file)
        except Exception:
            pass

    deleted_backups = 0
    bfiles = sorted(
        [os.path.join(backups_dir, f) for f in (os.listdir(backups_dir) if os.path.isdir(backups_dir) else []) if f.endswith(".db")],
        key=lambda p: os.path.getmtime(p),
        reverse=True,
    )
    for old_b in bfiles[backup_keep:]:
        try:
            os.remove(old_b)
            deleted_backups += 1
        except Exception:
            pass

    return {
        "deleted_uploads": deleted_uploads,
        "pruned_logs": pruned_logs,
        "deleted_backups": deleted_backups,
        "backups_kept": min(len(bfiles), backup_keep),
    }


# ============================================================
# SECURITY CODE (8AM / 8PM), BOOKING LINKS & CCE OVERTAKE ALERTS
# ============================================================
def get_current_schedule_slot(now_dt=None):
    """Return (slot_key, next_rotation_str) for 08:00 AM and 08:00 PM daily rotation."""
    dt = now_dt or datetime.now()
    if dt.hour < 8:
        slot_date = (dt - timedelta(days=1)).strftime("%Y-%m-%d")
        slot_key = f"{slot_date}_PM"
        next_rot = dt.replace(hour=8, minute=0, second=0, microsecond=0)
    elif dt.hour < 20:
        slot_key = f"{dt.strftime('%Y-%m-%d')}_AM"
        next_rot = dt.replace(hour=20, minute=0, second=0, microsecond=0)
    else:
        slot_key = f"{dt.strftime('%Y-%m-%d')}_PM"
        next_rot = (dt + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
    return slot_key, next_rot.strftime("%Y-%m-%d %H:%M:%S")


def get_or_rotate_security_code(conn, force_rotate=False, actor="auto_schedule"):
    """Fetch active 8AM/8PM security code; auto-rotate on slot change or immediately on force_rotate."""
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    slot_key, next_rot_str = get_current_schedule_slot(now_dt)

    row = conn.execute(
        "SELECT * FROM security_code_state WHERE slot_key = ? LIMIT 1",
        (slot_key,),
    ).fetchone()

    if row and not force_rotate:
        return {
            "slot_key": row["slot_key"],
            "code_value": str(row["code_value"]),
            "code_version": int(row["code_version"] or 1),
            "rotated_by": str(row["rotated_by"] or "auto_schedule"),
            "next_rotation_at": str(row["next_rotation_at"] or next_rot_str),
            "created_at": str(row["created_at"] or now_str),
        }

    max_v_row = conn.execute("SELECT COALESCE(MAX(code_version), 0) AS mv FROM security_code_state").fetchone()
    next_version = int((max_v_row["mv"] if max_v_row else 0) or 0) + 1
    new_code = f"{secrets.randbelow(900000) + 100000}"

    if row:
        conn.execute(
            """
            UPDATE security_code_state
            SET code_value = ?, code_version = ?, rotated_by = ?, next_rotation_at = ?, created_at = ?
            WHERE slot_key = ?
            """,
            (new_code, next_version, actor or "super_admin", next_rot_str, now_str, slot_key),
        )
    else:
        conn.execute(
            """
            INSERT INTO security_code_state (slot_key, code_value, code_version, rotated_by, next_rotation_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (slot_key, new_code, next_version, actor or "auto_schedule", next_rot_str, now_str),
        )

    return {
        "slot_key": slot_key,
        "code_value": new_code,
        "code_version": next_version,
        "rotated_by": actor or ("super_admin" if force_rotate else "auto_schedule"),
        "next_rotation_at": next_rot_str,
        "created_at": now_str,
    }


def get_portal_setting(conn, key, default=""):
    row = conn.execute("SELECT setting_value FROM portal_settings WHERE setting_key = ?", (key,)).fetchone()
    return str(row["setting_value"]) if row else str(default)


def set_portal_setting(conn, key, value, actor=""):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        INSERT INTO portal_settings (setting_key, setting_value, updated_by, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(setting_key) DO UPDATE SET
            setting_value = excluded.setting_value,
            updated_by = excluded.updated_by,
            updated_at = excluded.updated_at
        """,
        (key, str(value), str(actor or ""), now_str),
    )


def get_booking_link_expiry_days(conn):
    try:
        pol = get_dealer_policy(conn=conn)
        if pol.get("booking_link_expiry_days"):
            return max(1, min(90, int(pol["booking_link_expiry_days"])))
    except Exception:
        pass
    try:
        d = int(get_portal_setting(conn, "booking_link_expiry_days", "7"))
        return max(1, min(90, d))
    except Exception:
        return 7


def issue_customer_booking_link(conn, customer_id, created_by="", base_url=""):
    """Issue a new tokenized booking link (invalidating all older active links for this customer)."""
    cid = int(customer_id)
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    days = get_booking_link_expiry_days(conn)
    exp_str = (now_dt + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    token = secrets.token_urlsafe(12)

    conn.execute(
        """
        UPDATE booking_links
        SET is_active = 0, invalidated_reason = 'superseded'
        WHERE customer_id = ? AND is_active = 1
        """,
        (cid,),
    )
    conn.execute(
        """
        INSERT INTO booking_links (customer_id, token, expiry_at, is_active, created_by, created_at)
        VALUES (?, ?, ?, 1, ?, ?)
        """,
        (cid, token, exp_str, str(created_by or ""), now_str),
    )
    rel_path = f"/booking/{cid}?t={token}"
    full_url = f"{base_url.rstrip('/')}{rel_path}" if base_url else rel_path
    return {"token": token, "expiry_at": exp_str, "expiry_days": days, "path": rel_path, "url": full_url}


def invalidate_customer_booking_links(conn, customer_id, reason="closed_or_service_done"):
    """Expire/invalidate all active booking links when follow-up/appointment closes or completes service."""
    if not customer_id:
        return
    conn.execute(
        """
        UPDATE booking_links
        SET is_active = 0, invalidated_reason = ?
        WHERE customer_id = ? AND is_active = 1
        """,
        (str(reason or "closed_or_service_done"), int(customer_id)),
    )


def validate_customer_booking_link(conn, cust_row, token=""):
    """
    Validate customer online booking link (no OTP required).
    Returns (True, "") if valid, else (False, "இந்த லிங்க் காலாவதியாகிவிட்டது").
    """
    expired_msg = "இந்த லிங்க் காலாவதியாகிவிட்டது"
    if not cust_row:
        return False, expired_msg
    st_low = str(cust_row["current_status"] or "").strip().lower()
    if any(k in st_low for k in ("service done", "dropped", "blacklisted", "closed")):
        return False, expired_msg

    cid = int(cust_row["id"])
    tok = str(token or "").strip()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if tok:
        link_row = conn.execute(
            "SELECT * FROM booking_links WHERE token = ? AND customer_id = ? LIMIT 1",
            (tok, cid),
        ).fetchone()
        if not link_row or int(link_row["is_active"] or 0) != 1:
            return False, expired_msg
        if str(link_row["expiry_at"] or "") < now_str:
            conn.execute(
                "UPDATE booking_links SET is_active = 0, invalidated_reason = 'expired' WHERE id = ?",
                (link_row["id"],),
            )
            return False, expired_msg
        return True, ""

    # Legacy link without token: reject if closed/invalidated or superseded by a newer token
    latest = conn.execute(
        "SELECT is_active, expiry_at, invalidated_reason FROM booking_links WHERE customer_id = ? ORDER BY id DESC LIMIT 1",
        (cid,),
    ).fetchone()
    if latest:
        if int(latest["is_active"] or 0) != 1 or str(latest["expiry_at"] or "") < now_str:
            return False, expired_msg
        # A newer tokenized link exists; old untokenized link is superseded
        return False, expired_msg
    return True, ""


def create_cce_overtake_alert(conn, cce_name, alert_type, cust_row=None, title="", message="", payload=None):
    """Queue a mandatory full-screen overtake alert for the assigned CCE."""
    cn = str(cce_name or "").strip()
    if not cn or cn.lower() in ("unassigned", "na", "n/a"):
        return None
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cid = int(cust_row["id"]) if cust_row and "id" in cust_row.keys() else None
    reg_no = str((cust_row["reg_no"] or cust_row["frame_no"] or "") if cust_row else "").strip()
    cust_name = str((cust_row["customer_name"] or "") if cust_row else "").strip()
    mobile = str((cust_row["mobile_1"] or cust_row["mobile_2"] or "") if cust_row else "").strip()
    cur = conn.execute(
        """
        INSERT INTO cce_overtake_alerts (
            cce_name, alert_type, customer_id, reg_no, customer_name, mobile,
            title, message, payload_json, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """,
        (
            cn,
            str(alert_type or "info"),
            cid,
            reg_no,
            cust_name,
            mobile,
            str(title or "Alert"),
            str(message or ""),
            json.dumps(payload or {}, ensure_ascii=False),
            now_str,
        ),
    )
    return cur.lastrowid


def build_sv_latest_details_map(conn):
    """Build reg/frame maps of latest service_vehicles details (cached 120s by light fingerprint)."""
    import time as _time

    fp = _sv_light_fingerprint(conn)
    key = (DB_PATH, get_active_dealer_code(), fp)
    now = _time.time()
    with _SV_DET_LOCK:
        if _SV_DET_CACHE["key"] == key and now - _SV_DET_CACHE["ts"] < _SV_MAP_MAX_AGE:
            return dict(_SV_DET_CACHE["by_reg"]), dict(_SV_DET_CACHE["by_frame"])

    by_reg = {}
    by_frame = {}
    rows = conn.execute(
        """
        SELECT reg_no, frame_no, job_card_date, service_type, km, advisor_name, technician_name
        FROM service_vehicles
        WHERE LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
          AND COALESCE(is_pdi, 0) = 0
          AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
        ORDER BY job_card_date DESC, id DESC
        """
    ).fetchall()
    for sr in rows:
        reg_k = clean_vehicle_id(sr["reg_no"]).lower()
        frm_k = clean_vehicle_id(sr["frame_no"]).lower()
        if not reg_k and not frm_k:
            continue
        dt_val = normalize_date_iso(sr["job_card_date"]) or str(sr["job_card_date"] or "").strip()
        tp_val = str(sr["service_type"] or "").strip()
        km_val = str(sr["km"] or "").split(".")[0].strip()
        adv_val = str(sr["advisor_name"] or "").strip()
        tech_val = str(sr["technician_name"] or "").strip()
        for target_map, k in ((by_reg, reg_k), (by_frame, frm_k)):
            if not k:
                continue
            cur = target_map.get(k)
            if not cur:
                target_map[k] = {
                    "last_service_date": dt_val,
                    "last_service_type": tp_val,
                    "last_service_km": km_val,
                    "prev_service_advisor": adv_val,
                    "prev_service_technician": tech_val,
                }
            else:
                if not cur["last_service_date"] and dt_val:
                    cur["last_service_date"] = dt_val
                if not cur["last_service_type"] and tp_val:
                    cur["last_service_type"] = tp_val
                if not cur["last_service_km"] and km_val:
                    cur["last_service_km"] = km_val
                if not cur["prev_service_advisor"] and adv_val:
                    cur["prev_service_advisor"] = adv_val
                if not cur["prev_service_technician"] and tech_val:
                    cur["prev_service_technician"] = tech_val
    with _SV_DET_LOCK:
        _SV_DET_CACHE.update(key=key, ts=now, by_reg=by_reg, by_frame=by_frame)
    return dict(by_reg), dict(by_frame)


def backfill_missing_customer_service_details(conn):
    """Fill missing customers.last_service_date/type/km & prev_service_advisor/technician from service_vehicles."""
    by_reg, by_frame = build_sv_latest_details_map(conn)
    if not by_reg and not by_frame:
        return 0
    rows = conn.execute(
        """
        SELECT id, reg_no, frame_no, last_service_date, last_service_type, last_service_km,
               prev_service_advisor, prev_service_technician
        FROM customers
        """
    ).fetchall()
    updated = 0
    for r in rows:
        rk = clean_vehicle_id(r["reg_no"]).lower()
        fk = clean_vehicle_id(r["frame_no"]).lower()
        sv = (by_reg.get(rk) if rk else None) or (by_frame.get(fk) if fk else None)
        if not sv:
            continue
        cur_dt = str(r["last_service_date"] or "").strip()
        cur_tp = str(r["last_service_type"] or "").strip()
        cur_km = str(r["last_service_km"] or "").strip()
        cur_adv = str(r["prev_service_advisor"] or "").strip()
        cur_tech = str(r["prev_service_technician"] or "").strip()

        new_dt = sv["last_service_date"] if (not cur_dt or cur_dt.upper() == "N/A") and sv["last_service_date"] else cur_dt
        new_tp = sv["last_service_type"] if (not cur_tp or cur_tp.upper() == "N/A") and sv["last_service_type"] else cur_tp
        new_km = sv["last_service_km"] if (not cur_km or cur_km.upper() == "N/A") and sv["last_service_km"] else cur_km
        new_adv = sv["prev_service_advisor"] if (not cur_adv or cur_adv.upper() == "N/A") and sv["prev_service_advisor"] else cur_adv
        new_tech = sv["prev_service_technician"] if (not cur_tech or cur_tech.upper() == "N/A") and sv["prev_service_technician"] else cur_tech

        if (new_dt, new_tp, new_km, new_adv, new_tech) != (cur_dt, cur_tp, cur_km, cur_adv, cur_tech):
            conn.execute(
                """
                UPDATE customers
                SET last_service_date = ?, last_service_type = ?, last_service_km = ?,
                    prev_service_advisor = ?, prev_service_technician = ?
                WHERE id = ?
                """,
                (new_dt, new_tp, new_km, new_adv, new_tech, r["id"]),
            )
            updated += 1
    return updated


def _restore_previous_followup_status(row_dict):
    """Determine the exact previous follow-up status before manual Service Done / Awaiting S604."""
    r2 = str(row_dict.get("resched_2_date") or "").strip()
    if r2:
        return f"2nd Reschedule ({r2})"
    r1 = str(row_dict.get("resched_1_date") or "").strip()
    if r1:
        return f"1st Reschedule ({r1})"
    re_dt = str(row_dict.get("reentry_due_date") or "").strip()
    if re_dt:
        return f"Re Entry Appointment Fixed ({re_dt})"
    appt_dt = str(row_dict.get("appointment_date") or "").strip()
    if appt_dt:
        return f"Appointment Fixed ({appt_dt})"
    cb3 = str(row_dict.get("cb3_date") or "").strip()
    if cb3 and not str(row_dict.get("cb3_actual") or "").strip():
        return f"3rd Call Back ({cb3})"
    cb2 = str(row_dict.get("cb2_date") or "").strip()
    if cb2 and not str(row_dict.get("cb2_actual") or "").strip():
        return f"2nd Call Back ({cb2})"
    cb1 = str(row_dict.get("cb1_date") or "").strip()
    if cb1 and not str(row_dict.get("cb1_actual") or "").strip():
        return f"1st Call Back ({cb1})"
    return "Follow-up Not Started"


def restore_active_stage_from_fields(row_dict, today_d=None, ignore_completed_local=False):
    """
    Reconstruct the true pipeline status (and missing helper columns) from concrete follow-up,
    callback, appointment, reschedule, complaint, or service columns on a customer row whose
    `current_status` was accidentally cleared or wrongly placed in 90D Hold.
    Returns (restored_status_or_None, extra_updates_dict).
    """
    r = dict(row_dict or {})
    today_d = today_d or datetime.now().date()
    extra = {}

    bl_st = str(r.get("blacklist_status") or "").strip()
    if bl_st:
        return bl_st, extra

    act_sd = str(r.get("actual_service_date") or "").strip()
    if act_sd:
        if str(r.get("appointment_date") or "").strip() or str(r.get("appointment_through") or "").strip():
            return "Service Done", extra
        if has_followup_started(r):
            return "Service Done Without Appointment", extra
        return "Service Done Without Follow-up", extra

    drp = str(r.get("dropped_reason") or "").strip()
    if drp:
        dl = drp.lower()
        if dl.startswith("dropped") or dl.startswith("customer not interested") or dl.startswith("blacklisted"):
            return drp, extra
        return f"Dropped - {drp}", extra

    comp_st = str(r.get("complaint_status") or "").strip()
    cs_raw = str(r.get("contacted_status") or "").strip()
    cs_low = cs_raw.lower()
    if comp_st and comp_st.lower() != "satisfied":
        return "Dissatisfied - Pending Advisor Action", extra

    re_dt = str(r.get("reentry_due_date") or "").strip()
    if re_dt:
        re_st = str(r.get("reentry_status") or "").strip().lower()
        if "drop" in re_st or "cancel" in re_st:
            return "Appointment Dropped / Cancelled", extra
        return f"Re Entry Appointment Fixed ({re_dt})", extra

    r2 = str(r.get("resched_2_date") or "").strip()
    if r2:
        return f"2nd Reschedule ({r2})", extra

    r1 = str(r.get("resched_1_date") or "").strip()
    r1_st = str(r.get("resched_1_status") or "").strip().lower()
    if r1 and "drop" not in r1_st and "cancel" not in r1_st:
        return f"1st Reschedule ({r1})", extra

    appt_dt = str(r.get("appointment_date") or "").strip()
    appt_st = str(r.get("appointment_status") or "").strip().lower()
    if appt_dt and "drop" not in appt_st and "cancel" not in appt_st:
        if "awaiting" in appt_st or appt_st == "done":
            return f"Appointment Done - Awaiting S604 ({format_date_iso(parse_date_obj(r.get('updated_at')) or today_d)})", extra
        return f"Appointment Fixed ({appt_dt})", extra

    cb3 = str(r.get("cb3_date") or "").strip()
    if cb3 and not str(r.get("cb3_actual") or "").strip():
        return f"3rd Call Back ({cb3})", extra
    cb2 = str(r.get("cb2_date") or "").strip()
    if cb2 and not str(r.get("cb2_actual") or "").strip():
        return f"2nd Call Back ({cb2})", extra
    cb1 = str(r.get("cb1_date") or "").strip()
    if cb1 and not str(r.get("cb1_actual") or "").strip():
        return f"1st Call Back ({cb1})", extra

    f3_due = str(r.get("f3_due") or "").strip()
    f2_st = str(r.get("f2_status") or "").strip()
    f1_st = str(r.get("f1_status") or "").strip()
    if f3_due and not str(r.get("f3_actual") or "").strip():
        return f"3rd Follow-up Due ({f3_due}) - {f2_st or f1_st or 'Pending'}", extra

    f2_due = str(r.get("f2_due") or "").strip()
    if f2_due and not str(r.get("f2_actual") or "").strip():
        return f"2nd Follow-up Due ({f2_due}) - {f1_st or 'Pending'}", extra

    loc_raw = str(r.get("local_service_date") or "").strip()
    loc_dt = parse_date_obj(loc_raw)
    if loc_dt and not ignore_completed_local:
        hold_until = loc_dt + timedelta(days=SERVICE_HOLD_WINDOW_DAYS)
        if today_d < hold_until:
            extra["deferred_until"] = format_date_iso(hold_until)
            extra["excluded_90d_reason"] = "Local Service (90D Auto Return)"
            return "Deferred - Within 90 Days", extra

    if cs_low in ("local service", "other dealer service"):
        if ignore_completed_local:
            return None, extra
        ref_d = loc_dt or parse_date_obj(r.get("last_service_date"))
        if ref_d:
            hold_until = ref_d + timedelta(days=SERVICE_HOLD_WINDOW_DAYS)
            if today_d < hold_until:
                extra["deferred_until"] = format_date_iso(hold_until)
                extra["excluded_90d_reason"] = f"{cs_raw} (90D Auto Return)"
                return "Deferred - Within 90 Days", extra
        return None, extra

    if f1_st.lower() == "contacted":
        if cs_raw:
            return f"Contacted: {cs_raw}", extra
        return "Contacted: Pending Action", extra

    if f2_st and f2_st.lower() != "contacted" and not str(r.get("f2_actual") or "").strip():
        base_dt = parse_dt_flexible(r.get("f1_date")) or datetime.now()
        new_f3 = compute_next_working_day_10am(base_dt)
        extra["f3_due"] = new_f3
        return f"3rd Follow-up Due ({new_f3}) - {f2_st}", extra

    if f1_st and f1_st.lower() != "contacted":
        base_dt = parse_dt_flexible(r.get("f1_date")) or datetime.now()
        new_f2 = compute_next_working_day_10am(base_dt)
        extra["f2_due"] = new_f2
        return f"2nd Follow-up Due ({new_f2}) - {f1_st}", extra

    return None, extra


def repair_corrupted_not_started_statuses(conn):
    """
    Auto-heal any customers row whose `current_status` was cleared/reset to Not Started (or wrongly
    held in `Deferred - Within 90 Days`) despite already having active Follow-up, Call Back,
    Appointment, Reschedule, or Local Service state. Also restores original active CCE ownership
    from `followup_activity_logs` when `promote_due_90d_customers` reassigned `cce_name`.
    """
    today_d = datetime.now().date()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 1. Rows sitting in Not Started with existing follow-up / appt / callback / service data
    heal_cols = """
        id, cce_name, cce_mobile, model, current_status, contacted_status, updated_at,
        f1_date, f1_status, f2_due, f2_actual, f2_status, f3_due, f3_actual, f3_status,
        cb1_date, cb1_actual, cb1_status, cb2_date, cb2_actual, cb2_status, cb3_date, cb3_actual, cb3_status,
        appointment_date, appointment_through, appointment_status,
        resched_1_date, resched_1_status, resched_2_date, reentry_due_date, reentry_status,
        dropped_reason, blacklist_status, actual_service_date, local_service_date, last_service_date,
        complaint_status, excluded_90d_reason, prior_alert_cce, deferred_until
    """
    bad_ns_rows = conn.execute(
        f"""
        SELECT {heal_cols} FROM customers
        WHERE LOWER(TRIM(COALESCE(current_status, ''))) IN ('', 'follow-up not started')
          AND (
              TRIM(COALESCE(f1_date, '')) != '' OR TRIM(COALESCE(f1_status, '')) != ''
              OR TRIM(COALESCE(f2_due, '')) != '' OR TRIM(COALESCE(f2_status, '')) != ''
              OR TRIM(COALESCE(f3_due, '')) != '' OR TRIM(COALESCE(f3_status, '')) != ''
              OR TRIM(COALESCE(cb1_date, '')) != '' OR TRIM(COALESCE(cb2_date, '')) != '' OR TRIM(COALESCE(cb3_date, '')) != ''
              OR TRIM(COALESCE(appointment_date, '')) != '' OR TRIM(COALESCE(resched_1_date, '')) != ''
              OR TRIM(COALESCE(resched_2_date, '')) != '' OR TRIM(COALESCE(reentry_due_date, '')) != ''
              OR TRIM(COALESCE(contacted_status, '')) != '' OR TRIM(COALESCE(blacklist_status, '')) != ''
              OR TRIM(COALESCE(dropped_reason, '')) != '' OR TRIM(COALESCE(actual_service_date, '')) != ''
              OR TRIM(COALESCE(local_service_date, '')) != ''
          )
        """
    ).fetchall()

    # 2. Active Appt / Reschedule / Call Back / 2nd-3rd Follow-up rows wrongly trapped inside Deferred - Within 90 Days
    trapped_def_rows = conn.execute(
        f"""
        SELECT {heal_cols} FROM customers
        WHERE LOWER(TRIM(COALESCE(current_status, ''))) = 'deferred - within 90 days'
          AND LOWER(COALESCE(excluded_90d_reason, '')) NOT LIKE '%local service%'
          AND LOWER(COALESCE(excluded_90d_reason, '')) NOT LIKE '%other dealer%'
          AND (
              TRIM(COALESCE(appointment_date, '')) != '' OR TRIM(COALESCE(resched_1_date, '')) != ''
              OR TRIM(COALESCE(resched_2_date, '')) != '' OR TRIM(COALESCE(reentry_due_date, '')) != ''
              OR TRIM(COALESCE(cb1_date, '')) != '' OR TRIM(COALESCE(cb2_date, '')) != '' OR TRIM(COALESCE(cb3_date, '')) != ''
              OR TRIM(COALESCE(f2_due, '')) != '' OR TRIM(COALESCE(f3_due, '')) != ''
          )
        """
    ).fetchall()

    if not bad_ns_rows and not trapped_def_rows:
        return {"repaired_not_started": 0, "repaired_deferred_active": 0}

    canon_cce_names = {}
    for cr in conn.execute("SELECT name, COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS mob FROM cces").fetchall():
        nm = str(cr["name"] or "").strip()
        if nm:
            canon_cce_names[nm.lower()] = (nm, clean_mobile_str(cr["mob"]))

    all_ids = sorted({int(r["id"]) for r in bad_ns_rows} | {int(r["id"]) for r in trapped_def_rows})
    log_owner_by_cid = {}
    for idx_i in range(0, len(all_ids), 250):
        chunk_ids = all_ids[idx_i:idx_i + 250]
        ph = ",".join("?" for _ in chunk_ids)
        for lr in conn.execute(
            f"""
            SELECT customer_id, cce_name, actor_name, action_type, to_stage
            FROM followup_activity_logs
            WHERE customer_id IN ({ph})
              AND action_type IN (
                  'followup_round_1','followup_round_2','followup_round_3',
                  'callback_update','reschedule','appointment_not_contactable',
                  'appointment_dropped','cce_transfer'
              )
            ORDER BY id DESC
            """,
            chunk_ids,
        ).fetchall():
            cid_l = lr["customer_id"]
            if cid_l not in log_owner_by_cid:
                log_owner_by_cid[cid_l] = lr

    def _apply_heal_update(rd_row, restored_status, extra_map):
        upd = dict(extra_map or {})
        upd["current_status"] = restored_status
        if restored_status != "Deferred - Within 90 Days":
            upd["deferred_until"] = ""
            upd["excluded_90d_reason"] = ""
        lrow = log_owner_by_cid.get(rd_row["id"])
        if lrow:
            orig_cce_raw = str(lrow["cce_name"] or "").strip()
            prior_cce_raw = str(rd_row.get("prior_alert_cce") or "").strip()
            target_cce_cand = orig_cce_raw or prior_cce_raw
            if target_cce_cand and target_cce_cand.lower() in canon_cce_names:
                c_nm, c_mob = canon_cce_names[target_cce_cand.lower()]
                if c_nm.lower() != str(rd_row.get("cce_name") or "").strip().lower():
                    upd["cce_name"] = c_nm
                    if c_mob:
                        upd["cce_mobile"] = c_mob
        set_sql = ", ".join(f"{k} = ?" for k in upd.keys())
        conn.execute(
            f"UPDATE customers SET {set_sql}, updated_at = ? WHERE id = ?",
            list(upd.values()) + [now_str, rd_row["id"]],
        )

    repaired_ns = 0
    for r in bad_ns_rows:
        rd = dict(r)
        restored_st, extra_upd = restore_active_stage_from_fields(rd, today_d=today_d, ignore_completed_local=False)
        if not restored_st:
            lrow = log_owner_by_cid.get(rd["id"])
            if not lrow:
                continue
            to_st = str(lrow["to_stage"] or "").strip()
            if to_st.lower() in ("", "follow-up not started", "deferred - within 90 days"):
                continue
            if str(rd.get("contacted_status") or "").strip().lower() in ("local service", "other dealer service"):
                continue
            restored_st = to_st
        _apply_heal_update(rd, restored_st, extra_upd)
        repaired_ns += 1

    repaired_def = 0
    for dr in trapped_def_rows:
        rd = dict(dr)
        if str(rd.get("contacted_status") or "").strip().lower() in ("local service", "other dealer service"):
            continue
        restored_st, extra_upd = restore_active_stage_from_fields(rd, today_d=today_d, ignore_completed_local=True)
        if not restored_st or restored_st == "Deferred - Within 90 Days":
            continue
        _apply_heal_update(rd, restored_st, extra_upd)
        repaired_def += 1

    return {"repaired_not_started": repaired_ns, "repaired_deferred_active": repaired_def}


def shift_date_str_off_sunday(date_str):
    """If date_str (YYYY-MM-DD or YYYY-MM-DD HH:MM [AM/PM]) falls on a Sunday, shift to Monday preserving time."""
    raw = str(date_str or "").strip()
    if not raw:
        return raw
    d_obj = parse_date_obj(raw)
    if not d_obj or d_obj.weekday() != 6:
        return raw
    mon_iso = (d_obj + timedelta(days=1)).strftime("%Y-%m-%d")
    m_iso = re.match(r"^\d{4}-\d{2}-\d{2}(.*)$", raw)
    if m_iso:
        return f"{mon_iso}{m_iso.group(1)}"
    m_dmy = re.match(r"^\d{1,2}[-/]\d{1,2}[-/]\d{4}(.*)$", raw)
    if m_dmy:
        return f"{mon_iso}{m_dmy.group(1)}"
    return mon_iso


def auto_shift_sunday_callbacks_to_monday(conn):
    """Shift any open Call Back date (cb1/cb2/cb3) that landed on a Sunday forward to Monday."""
    rows = conn.execute(
        """
        SELECT id, cb1_date, cb1_actual, cb2_date, cb2_actual, cb3_date, cb3_actual, current_status
        FROM customers
        WHERE (LOWER(COALESCE(current_status, '')) LIKE '%call back%'
               OR LOWER(COALESCE(current_status, '')) LIKE '%callback%')
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%service done%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%dropped%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%cancel%'
        """
    ).fetchall()
    shifted = 0
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for r in rows:
        upds = {}
        new_st = str(r["current_status"] or "")
        for dc, ac in (("cb1_date", "cb1_actual"), ("cb2_date", "cb2_actual"), ("cb3_date", "cb3_actual")):
            if str(r[ac] or "").strip():
                continue
            val = str(r[dc] or "").strip()
            if not val:
                continue
            sh = shift_date_str_off_sunday(val)
            if sh != val:
                upds[dc] = sh
                if val in new_st:
                    new_st = new_st.replace(val, sh)
        if upds:
            upds["current_status"] = new_st
            upds["updated_at"] = now_str
            set_sql = ", ".join(f"{k} = ?" for k in upds.keys())
            conn.execute(f"UPDATE customers SET {set_sql} WHERE id = ?", list(upds.values()) + [r["id"]])
            shifted += 1
    return shifted


def count_pending_free_service_audit(conn):
    """Return count of pending 1st Free Service Dropping Audit cards."""
    try:
        r = conn.execute(
            "SELECT COUNT(*) AS cnt FROM customers WHERE LOWER(COALESCE(current_status, '')) LIKE 'pending%audit%'"
        ).fetchone()
        return int((r["cnt"] if hasattr(r, "keys") else r[0]) or 0)
    except Exception:
        return 0


def reconcile_awaiting_s604_now(conn):
    """
    Fast, strict 1-day reconciliation for 'Appointment Done - Awaiting S604' cards:
    - If a real non-PDI Free/Paid Service JC (affects_last_service) exists within 1 day of marked_dt
      (or after f1_date), immediately close as 'Service Done' (or 'Service Done Without Follow-up').
    - Otherwise, if marked_dt < today (next morning!), immediately auto-reverse back to previous
      Appointment stage and append a clear CCE reminder note in remarks.
    Returns dict {auto_closed, auto_reversed, reversed_regs}.
    """
    rev_cols = """
        id, reg_no, frame_no, model, service_due_date, current_status, updated_at, actual_service_date,
        resched_2_date, resched_1_date, reentry_due_date, appointment_date,
        cb3_date, cb3_actual, cb2_date, cb2_actual, cb1_date, cb1_actual, f1_date, remarks
    """
    awaiting_rows = conn.execute(
        f"""
        SELECT {rev_cols} FROM customers
        WHERE (LOWER(COALESCE(current_status, '')) LIKE '%awaiting s604%'
               OR LOWER(COALESCE(current_status, '')) LIKE '%appointment fixed%'
               OR LOWER(COALESCE(current_status, '')) LIKE '%reschedule%'
               OR LOWER(COALESCE(current_status, '')) LIKE '%re-entry%'
               OR LOWER(COALESCE(current_status, '')) LIKE '%re entry%'
               OR LOWER(COALESCE(current_status, '')) LIKE '%call back%'
               OR LOWER(COALESCE(current_status, '')) LIKE '%callback%'
               OR LOWER(COALESCE(current_status, '')) LIKE '%in follow-up%')
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%service done%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%dropped%'
          AND LOWER(COALESCE(current_status, '')) NOT LIKE '%cancel%'
        """
    ).fetchall()
    sun_cb_shifted = auto_shift_sunday_callbacks_to_monday(conn)
    if not awaiting_rows:
        return {"auto_closed": 0, "auto_reversed": 0, "reversed_regs": [], "sunday_callbacks_shifted": sun_cb_shifted}

    sv_by_key = {}
    target_rks = sorted({clean_vehicle_id(r["reg_no"]).upper() for r in awaiting_rows if clean_vehicle_id(r["reg_no"])})
    target_fks = sorted({clean_vehicle_id(r["frame_no"]).upper() for r in awaiting_rows if clean_vehicle_id(r["frame_no"])})
    for idx_r in range(0, len(target_rks), 200):
        ch_r = target_rks[idx_r:idx_r + 200]
        ph_r = ",".join("?" for _ in ch_r)
        for svr in conn.execute(
            f"SELECT reg_no, frame_no, job_card_date, service_type FROM service_vehicles "
            f"WHERE COALESCE(is_pdi, 0) = 0 AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%' "
            f"AND TRIM(COALESCE(job_card_date, '')) != '' "
            f"AND REPLACE(UPPER(TRIM(COALESCE(reg_no, ''))), ' ', '') IN ({ph_r})",
            ch_r,
        ).fetchall():
            jc_d = parse_date_obj(svr["job_card_date"])
            cls_i = classify_service_vehicle_entry(svr["service_type"])
            if jc_d and cls_i.get("affects_last_service"):
                ent = (jc_d, cls_i.get("label") or str(svr["service_type"] or ""))
                for k in (clean_vehicle_id(svr["reg_no"]).lower(), clean_vehicle_id(svr["frame_no"]).lower()):
                    if k:
                        sv_by_key.setdefault(k, []).append(ent)
    for idx_f in range(0, len(target_fks), 200):
        ch_f = target_fks[idx_f:idx_f + 200]
        ph_f = ",".join("?" for _ in ch_f)
        for svr in conn.execute(
            f"SELECT reg_no, frame_no, job_card_date, service_type FROM service_vehicles "
            f"WHERE COALESCE(is_pdi, 0) = 0 AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%' "
            f"AND TRIM(COALESCE(job_card_date, '')) != '' "
            f"AND REPLACE(UPPER(TRIM(COALESCE(frame_no, ''))), ' ', '') IN ({ph_f})",
            ch_f,
        ).fetchall():
            jc_d = parse_date_obj(svr["job_card_date"])
            cls_i = classify_service_vehicle_entry(svr["service_type"])
            if jc_d and cls_i.get("affects_last_service"):
                ent = (jc_d, cls_i.get("label") or str(svr["service_type"] or ""))
                for k in (clean_vehicle_id(svr["reg_no"]).lower(), clean_vehicle_id(svr["frame_no"]).lower()):
                    if k:
                        sv_by_key.setdefault(k, []).append(ent)

    today_d = datetime.now().date()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    auto_closed = 0
    auto_reversed = 0
    reversed_regs = []

    active_pd_cids = set()
    closed_pd_cids = set()
    try:
        for _pr in conn.execute(
            """
            SELECT customer_id, drop_status, drop_closed_without_otp, booking_confirmation_status, type_of_request
            FROM pickup_drop
            WHERE customer_id IS NOT NULL
            """
        ).fetchall():
            cid_p = int(_pr["customer_id"])
            ds_l = str(_pr["drop_status"] or "").strip().lower()
            bcs_l = str(_pr["booking_confirmation_status"] or "").strip().lower()
            tor_l = str(_pr["type_of_request"] or "pickup & drop").strip().lower()
            is_no_otp_closed = bool(int(_pr["drop_closed_without_otp"] or 0)) or ("closed" in ds_l)
            is_drop_done = is_no_otp_closed or ds_l in ("done", "completed", "delivered", "cancelled", "dropped / cancelled", "cancelled / deferred")
            if is_no_otp_closed:
                closed_pd_cids.add(cid_p)
            if bcs_l != "cancelled" and tor_l != "pickup only" and not is_drop_done:
                active_pd_cids.add(cid_p)
    except Exception:
        pass

    for ar in awaiting_rows:
        rd = dict(ar)
        st_low_ar = str(rd.get("current_status") or "").lower()
        is_await_row = "awaiting s604" in st_low_ar
        is_cb_or_fu_row = ("call back" in st_low_ar) or ("callback" in st_low_ar) or ("in follow-up" in st_low_ar)
        is_pd_deferred_row = "p&d deferred" in st_low_ar
        cid_ar = int(rd.get("id") or 0)
        # Never wipe an active Pickup & Drop card whose Dropping OTP is still pending!
        if not is_await_row and cid_ar in active_pd_cids:
            continue
        m = re.search(r"(\d{4}-\d{2}-\d{2})", str(rd.get("current_status") or ""))
        marked_dt = parse_date_obj(m.group(1)) if m else parse_date_obj(rd.get("updated_at"))
        f1_dt = parse_date_obj(rd.get("f1_date"))
        due_dt_chk = parse_date_obj(rd.get("service_due_date"))
        rk = clean_vehicle_id(rd.get("reg_no")).lower()
        fk = clean_vehicle_id(rd.get("frame_no")).lower()
        hits = (sv_by_key.get(rk, []) if rk else []) + (sv_by_key.get(fk, []) if fk else [])
        # Strict 1-day match around marked_dt OR real Free/Paid Service JC on/after f1_date
        # OR (for closed-without-OTP / P&D Deferred self-delivery rows like TN60AQ3404) real JC after service_due_date
        matched = None
        if hits:
            near_hits = [
                h for h in hits
                if (is_await_row and marked_dt and abs((h[0] - marked_dt).days) <= 1)
                or (f1_dt and f1_dt <= h[0] <= today_d)
                or ((cid_ar in closed_pd_cids or is_pd_deferred_row) and h[0] <= today_d and ((due_dt_chk and h[0] >= due_dt_chk) or (today_d - h[0]).days <= 30))
                or (not is_await_row and not is_cb_or_fu_row and marked_dt and abs((h[0] - marked_dt).days) <= 1 and h[0] <= today_d)
            ]
            if near_hits:
                matched = sorted(near_hits, key=lambda x: x[0], reverse=True)[0]
        if matched:
            jc_d, jc_lbl = matched
            jc_iso = format_date_iso(jc_d)
            came_before_fu = ((not f1_dt) or (jc_d < f1_dt)) and (cid_ar not in closed_pd_cids) and (not is_pd_deferred_row)
            tgt_st = "Service Done Without Follow-up" if came_before_fu else "Service Done"
            if came_before_fu:
                conn.execute(
                    """
                    UPDATE customers
                    SET current_status = ?, actual_service_date = ?, last_service_date = ?, last_service_type = ?,
                        f1_date = '', f1_status = '', f2_due = '', f2_actual = '', f2_status = '',
                        f3_due = '', f3_actual = '', f3_status = '', cb1_date = '', cb1_actual = '', cb1_status = '',
                        cb2_date = '', cb2_actual = '', cb2_status = '', cb3_date = '', cb3_actual = '', cb3_status = '',
                        appointment_date = '', appointment_through = '', appointment_status = '',
                        resched_1_date = '', resched_1_status = '', resched_2_date = '',
                        reentry_due_date = '', reentry_status = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (tgt_st, jc_iso, jc_iso, jc_lbl, now_str, rd["id"]),
                )
            else:
                conn.execute(
                    """
                    UPDATE customers
                    SET current_status = ?, actual_service_date = ?, last_service_date = ?, last_service_type = ?,
                        appointment_status = CASE WHEN TRIM(COALESCE(appointment_date, '')) != '' THEN 'Service Done' ELSE appointment_status END,
                        cb1_status = CASE WHEN TRIM(COALESCE(cb1_date, '')) != '' AND LOWER(COALESCE(cb1_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Closed (Service Done)' ELSE cb1_status END,
                        cb2_status = CASE WHEN TRIM(COALESCE(cb2_date, '')) != '' AND LOWER(COALESCE(cb2_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Closed (Service Done)' ELSE cb2_status END,
                        cb3_status = CASE WHEN TRIM(COALESCE(cb3_date, '')) != '' AND LOWER(COALESCE(cb3_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Closed (Service Done)' ELSE cb3_status END,
                        f2_status = CASE WHEN TRIM(COALESCE(f2_due, '')) != '' AND LOWER(COALESCE(f2_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Closed (Service Done)' ELSE f2_status END,
                        f3_status = CASE WHEN TRIM(COALESCE(f3_due, '')) != '' AND LOWER(COALESCE(f3_status, '')) IN ('', 'pending', 'open', 'due') THEN 'Closed (Service Done)' ELSE f3_status END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (tgt_st, jc_iso, jc_iso, jc_lbl, now_str, rd["id"]),
                )
            auto_closed += 1
        elif is_await_row and marked_dt and marked_dt < today_d:
            # Check if this vehicle was ONLY serviced before marked_dt and next service is still months away (wrong early appt / rework!)
            due_dt_ar = parse_date_obj(rd.get("service_due_date"))
            if due_dt_ar and (due_dt_ar - today_d).days > 30 and hits:
                # Wrong early appointment (e.g. 2nd Free done in Dec, 3rd Free due 3-4 months later!) -> Cancel & return to hold!
                conn.execute(
                    """
                    UPDATE customers
                    SET current_status = 'Deferred - Within 90 Days',
                        appointment_date = '', appointment_through = '', appointment_status = '',
                        resched_1_date = '', resched_1_status = '', resched_2_date = '',
                        reentry_due_date = '', reentry_status = '',
                        remarks = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        (f"{str(rd.get('remarks') or '').strip()} | [தவறான முன்கூட்டிய அப்பாயின்ட்மென்ட்: Next Due {format_date_iso(due_dt_ar)} — Auto-Cancelled & Held]").strip(" |"),
                        now_str, rd["id"],
                    ),
                )
                auto_reversed += 1
                reversed_regs.append(str(rd.get("reg_no") or "").strip())
                continue
            prev_st = _restore_previous_followup_status(rd)
            old_rem = str(rd.get("remarks") or "").strip()
            rev_note = f"[S604-ல் வரவில்லை — {today_d.isoformat()} Auto-Reversed: நேத்து Appointment Done போட்டிருந்தீர்கள், வண்டி சர்வீஸ்க்கு வரவில்லை! உடனே Re-Follow-up செய்து ஷெட்யூல் செய்யவும்.]"
            new_rem = rev_note if not old_rem else (f"{old_rem} | {rev_note}" if rev_note not in old_rem else old_rem)
            conn.execute(
                """
                UPDATE customers
                SET current_status = ?, remarks = ?,
                    appointment_status = CASE WHEN TRIM(COALESCE(appointment_date, '')) != '' THEN 'Pending' ELSE appointment_status END,
                    resched_1_status = CASE WHEN TRIM(COALESCE(resched_1_date, '')) != '' THEN 'Pending' ELSE resched_1_status END,
                    reentry_status = CASE WHEN TRIM(COALESCE(reentry_due_date, '')) != '' THEN 'Pending' ELSE reentry_status END,
                    updated_at = ?
                WHERE id = ?
                """,
                (prev_st, new_rem, now_str, rd["id"]),
            )
            auto_reversed += 1
            reversed_regs.append(str(rd.get("reg_no") or "").strip())

    return {"auto_closed": auto_closed, "auto_reversed": auto_reversed, "reversed_regs": reversed_regs, "sunday_callbacks_shifted": sun_cb_shifted}


def run_auto_portal_cleanup(conn, skip_full_backfill=False):
    """
    Automatic portal-wide cleanup (runs on every S604/S605 upload & Self Check):
    1. When `skip_full_backfill=False` (Self Check / Admin manual cleanup): dedup customers,
       repair override/corrupted statuses, backfill missing service details, and update EV schedule.
    2. When `skip_full_backfill=True` (fast Smart Upload): skip heavy full-table repairs & scans
       and only verify the tiny set of awaiting-S604 / manual-service-done rows + EV <180d holds.
    """
    if skip_full_backfill:
        dup_res = {"groups_cleaned": 0, "rows_deleted": 0}
        repaired_override_cnt = 0
        updated_sv = 0
        cleared_false = 0
    else:
        dup_res = cleanup_duplicate_customers(conn)
        repaired_override_cnt = repair_overridden_stale_reschedule_fields(conn)
        updated_sv = backfill_missing_customer_service_details(conn)
        # 2. Heal any corrupted Not-Started / wrongly-deferred cards (never destructively wipe history!)
        heal_res = repair_corrupted_not_started_statuses(conn)
        cleared_false = int(heal_res.get("repaired_not_started", 0)) + int(heal_res.get("repaired_deferred_active", 0))

    rev_cols = """
        id, reg_no, frame_no, current_status, updated_at, actual_service_date,
        resched_2_date, resched_1_date, reentry_due_date, appointment_date,
        cb3_date, cb3_actual, cb2_date, cb2_actual, cb1_date, cb1_actual, f1_date, remarks
    """
    awaiting_rows = conn.execute(
        f"""
        SELECT {rev_cols} FROM customers
        WHERE LOWER(COALESCE(current_status, '')) LIKE '%awaiting s604%'
        """
    ).fetchall()
    manual_sd_rows = conn.execute(
        f"""
        SELECT {rev_cols} FROM customers
        WHERE LOWER(COALESCE(current_status, '')) LIKE '%service done%'
          AND id IN (SELECT DISTINCT customer_id FROM followup_activity_logs WHERE action_type = 'service_done' AND customer_id IS NOT NULL)
        """
    ).fetchall()

    # Only query service_vehicles for the specific vehicle keys present in awaiting/manual_sd rows
    sv_dates_by_key = {}
    if awaiting_rows or manual_sd_rows:
        target_rks = sorted({clean_vehicle_id(r["reg_no"]).upper() for r in (list(awaiting_rows) + list(manual_sd_rows)) if clean_vehicle_id(r["reg_no"])})
        target_fks = sorted({clean_vehicle_id(r["frame_no"]).upper() for r in (list(awaiting_rows) + list(manual_sd_rows)) if clean_vehicle_id(r["frame_no"])})
        for idx_r in range(0, len(target_rks), 200):
            ch_r = target_rks[idx_r:idx_r + 200]
            ph_r = ",".join("?" for _ in ch_r)
            for svr in conn.execute(
                f"""
                SELECT reg_no, frame_no, job_card_date FROM service_vehicles
                WHERE LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
                  AND COALESCE(is_pdi, 0) = 0
                  AND TRIM(COALESCE(job_card_date, '')) != ''
                  AND REPLACE(UPPER(TRIM(COALESCE(reg_no, ''))), ' ', '') IN ({ph_r})
                """,
                ch_r,
            ).fetchall():
                jc_d = parse_date_obj(svr["job_card_date"])
                if jc_d:
                    for k in (clean_vehicle_id(svr["reg_no"]).lower(), clean_vehicle_id(svr["frame_no"]).lower()):
                        if k:
                            sv_dates_by_key.setdefault(k, []).append(jc_d)
        for idx_f in range(0, len(target_fks), 200):
            ch_f = target_fks[idx_f:idx_f + 200]
            ph_f = ",".join("?" for _ in ch_f)
            for svr in conn.execute(
                f"""
                SELECT reg_no, frame_no, job_card_date FROM service_vehicles
                WHERE LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
                  AND COALESCE(is_pdi, 0) = 0
                  AND TRIM(COALESCE(job_card_date, '')) != ''
                  AND REPLACE(UPPER(TRIM(COALESCE(frame_no, ''))), ' ', '') IN ({ph_f})
                """,
                ch_f,
            ).fetchall():
                jc_d = parse_date_obj(svr["job_card_date"])
                if jc_d:
                    for k in (clean_vehicle_id(svr["reg_no"]).lower(), clean_vehicle_id(svr["frame_no"]).lower()):
                        if k:
                            sv_dates_by_key.setdefault(k, []).append(jc_d)

    def _has_sv_near(row_d, target_dt):
        if not target_dt:
            return False
        rk = clean_vehicle_id(row_d.get("reg_no")).lower()
        fk = clean_vehicle_id(row_d.get("frame_no")).lower()
        dates = (sv_dates_by_key.get(rk, []) if rk else []) + (sv_dates_by_key.get(fk, []) if fk else [])
        return any(abs((target_dt - d).days) <= 7 for d in dates)

    today_d = datetime.now().date()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    reversed_awaiting = 0
    reversed_manual_sd = 0

    # 3. Strict 1-day auto-reconcile for 'Appointment Done - Awaiting S604' (auto-close or next-morning reverse)
    _rec_s604 = reconcile_awaiting_s604_now(conn)
    reversed_awaiting = int(_rec_s604.get("auto_reversed") or 0)

    # 4. Auto-reverse old manual CCE 'service_done' rows with no S604/S605 match
    manual_sd_upd_params = []
    for mr in manual_sd_rows:
        rd = dict(mr)
        act_dt = parse_date_obj(rd.get("actual_service_date")) or parse_date_obj(rd.get("updated_at"))
        if not act_dt or not _has_sv_near(rd, act_dt):
            prev_st = _restore_previous_followup_status(rd)
            manual_sd_upd_params.append((prev_st, now_str, rd["id"]))
    if manual_sd_upd_params:
        conn.executemany(
            """
            UPDATE customers
            SET current_status = ?,
                actual_service_date = '',
                appointment_status = CASE WHEN TRIM(COALESCE(appointment_date, '')) != '' THEN 'Pending' ELSE appointment_status END,
                resched_1_status = CASE WHEN TRIM(COALESCE(resched_1_date, '')) != '' THEN 'Pending' ELSE resched_1_status END,
                reentry_status = CASE WHEN TRIM(COALESCE(reentry_due_date, '')) != '' THEN 'Pending' ELSE reentry_status END,
                updated_at = ?
            WHERE id = ?
            """,
            manual_sd_upd_params,
        )
        reversed_manual_sd = len(manual_sd_upd_params)

    reversed_ev_6m = 0
    # 5. Hold untouched EV (< 180 days from sale/last service) cards only — never overwrite active Follow-up / Appt / Call Back cards
    ev_rows = conn.execute(
        """
        SELECT id, last_service_date, sale_date, current_status, contacted_status,
               f1_date, f1_status, f2_actual, f2_status, f3_actual, f3_status,
               cb1_actual, cb1_status, cb2_actual, cb2_status, cb3_actual, cb3_status,
               appointment_date, appointment_through, resched_1_date, resched_2_date, reentry_due_date
        FROM customers
        WHERE (LOWER(COALESCE(model, '')) LIKE '%iqube%'
               OR LOWER(COALESCE(model, '')) LIKE '%i-qube%'
               OR LOWER(COALESCE(model, '')) LIKE '%orbiter%')
          AND LOWER(TRIM(COALESCE(current_status, ''))) IN ('', 'follow-up not started')
        """
    ).fetchall()
    ev_upd_params = []
    for er in ev_rows:
        if has_followup_started(er):
            continue
        eff_ev = parse_date_obj(er["last_service_date"]) or parse_date_obj(er["sale_date"])
        if eff_ev and 0 <= (today_d - eff_ev).days < 180:
            hold_until_ev = (eff_ev + timedelta(days=180)).strftime("%Y-%m-%d")
            ev_upd_params.append((hold_until_ev, now_str, er["id"]))
    if ev_upd_params:
        conn.executemany(
            """
            UPDATE customers
            SET current_status = 'Deferred - Within 90 Days',
                deferred_until = ?,
                excluded_90d_reason = 'EV 6-Month (180d) Schedule Hold',
                updated_at = ?
            WHERE id = ?
            """,
            ev_upd_params,
        )
        reversed_ev_6m = len(ev_upd_params)

    # Ensure EV schedule master uses 180 days (full check only)
    if not skip_full_backfill:
        try:
            conn.execute(
                """
                UPDATE service_schedule_master
                SET paid_days = 180
                WHERE LOWER(COALESCE(model_name, '')) IN ('tvs iqube', 'tvs orbiter') AND COALESCE(paid_days, 0) < 180
                """
            )
        except Exception:
            pass

    return {
        "duplicates_merged": int(dup_res.get("rows_deleted", 0)),
        "repaired_override_fields": repaired_override_cnt,
        "updated_service_details": updated_sv,
        "cleared_false_followups": cleared_false,
        "reversed_awaiting_s604": reversed_awaiting,
        "reversed_manual_service_done": reversed_manual_sd,
        "reversed_ev_6m": reversed_ev_6m,
    }


def log_psf_activity(conn, psf_card_id, action_type, status_after="", reason="", remarks="", scheduled_date="", actor_name="", actor_role="", created_at=""):
    """Append a chronological Advisor/Admin follow-up attempt record for a PSF card."""
    ts = str(created_at or "").strip() or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS psf_activity_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            psf_card_id INTEGER NOT NULL,
            action_type TEXT DEFAULT '',
            status_after TEXT DEFAULT '',
            reason TEXT DEFAULT '',
            remarks TEXT DEFAULT '',
            scheduled_date TEXT DEFAULT '',
            actor_name TEXT DEFAULT '',
            actor_role TEXT DEFAULT '',
            created_at TEXT DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        INSERT INTO psf_activity_logs
            (psf_card_id, action_type, status_after, reason, remarks, scheduled_date, actor_name, actor_role, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(psf_card_id),
            str(action_type or "").strip(),
            str(status_after or "").strip(),
            str(reason or "").strip(),
            str(remarks or "").strip(),
            str(scheduled_date or "").strip(),
            str(actor_name or "").strip(),
            str(actor_role or "").strip(),
            ts,
        ),
    )


def ensure_psf_refollowup_table(conn):
    """Create psf_refollowup_logs table if missing and return current age limit years (default 5)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS psf_refollowup_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sv_id INTEGER NOT NULL UNIQUE,
            reg_no TEXT DEFAULT '',
            frame_no TEXT DEFAULT '',
            customer_name TEXT DEFAULT '',
            mobile TEXT DEFAULT '',
            model TEXT DEFAULT '',
            branch TEXT DEFAULT '',
            advisor_name TEXT DEFAULT '',
            technician_name TEXT DEFAULT '',
            delivery_date TEXT DEFAULT '',
            batch_key TEXT DEFAULT '',
            call_status TEXT DEFAULT '',
            nps_assurance TEXT DEFAULT '',
            resolution_action TEXT DEFAULT '',
            self_checked INTEGER DEFAULT 0,
            remarks TEXT DEFAULT '',
            status TEXT DEFAULT 'Pending',
            attempts INTEGER DEFAULT 0,
            updated_at TEXT DEFAULT ''
        )
        """
    )
    row = conn.execute(
        "SELECT setting_value FROM portal_settings WHERE setting_key = 'psf_refollowup_age_limit_years'"
    ).fetchone()
    try:
        age_lim = int(str(row["setting_value"]).strip()) if row and row["setting_value"] else 5
    except Exception:
        age_lim = 5
    return max(1, min(15, age_lim))


def audit_and_reverse_same_day_misuse(conn, apply_fix=False):
    """Detect (and optionally reverse to previous stage) same-day / before-due Follow-up,
    Call Back, and Reschedule rapid-close misuse records without altering completed/90D records."""
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    nc_toks = ("not reachable", "switch off", "ringing not response", "not contactable", "cut the call")
    cb_bad_toks = nc_toks + ("dropped", "cancelled")

    rows = conn.execute("SELECT * FROM customers ORDER BY id ASC").fetchall()
    items = []
    counts = {"fu_misuse": 0, "cb_misuse": 0, "resched_misuse": 0, "far_future_misuse": 0, "skipped_already_done": 0}
    by_cce = {}
    reversed_count = 0

    for cr in rows:
        r = dict(cr)
        st = str(r.get("current_status") or "").strip()
        st_low = st.lower()

        f1_d = normalize_date_iso(r.get("f1_date"))
        f2_d = normalize_date_iso(r.get("f2_actual"))
        f3_d = normalize_date_iso(r.get("f3_actual"))
        f2_due_d = normalize_date_iso(r.get("f2_due"))
        f3_due_d = normalize_date_iso(r.get("f3_due"))
        f1_st_l = str(r.get("f1_status") or "").strip().lower()
        f2_st_l = str(r.get("f2_status") or "").strip().lower()
        f3_st_l = str(r.get("f3_status") or "").strip().lower()

        cb1_d = normalize_date_iso(r.get("cb1_actual"))
        cb2_d = normalize_date_iso(r.get("cb2_actual"))
        cb3_d = normalize_date_iso(r.get("cb3_actual"))
        cb2_due_d = normalize_date_iso(r.get("cb2_date"))
        cb3_due_d = normalize_date_iso(r.get("cb3_date"))
        cb2_st_l = str(r.get("cb2_status") or "").strip().lower()
        cb3_st_l = str(r.get("cb3_status") or "").strip().lower()

        r1_cd = normalize_date_iso(r.get("resched_1_calling_date"))
        r2_cd = normalize_date_iso(r.get("resched_2_calling_date"))

        f1_contacted_then_dropped = bool(f1_st_l == "contacted" and "dropped" in st_low and (f2_d or f3_d))
        f3_bad = bool(f3_d and any(t in f3_st_l for t in nc_toks) and ((f2_d and f3_d == f2_d) or (f3_due_d and f3_d < f3_due_d)))
        f2_bad = bool(f2_d and any(t in f2_st_l for t in nc_toks) and ((f1_d and f2_d == f1_d) or (f2_due_d and f2_d < f2_due_d)))

        cb3_bad = bool(
            cb3_d
            and ("appointment fixed" not in cb3_st_l)
            and ((cb2_d and cb3_d == cb2_d) or (cb3_due_d and cb3_d < cb3_due_d))
        )
        cb2_dt = parse_dt_flexible(r.get("cb2_actual"))
        cb1_dt = parse_dt_flexible(r.get("cb1_actual"))
        cb_rapid_dup = bool(cb1_dt and cb2_dt and abs((cb2_dt - cb1_dt).total_seconds()) < 120 and ("appointment fixed" not in cb2_st_l))
        cb2_bad = bool(
            cb2_d
            and ("appointment fixed" not in cb2_st_l)
            and (
                (cb1_d and cb2_d == cb1_d and (any(t in cb2_st_l for t in cb_bad_toks) or cb_rapid_dup or "dropped" in st_low))
                or (cb2_due_d and cb2_d < cb2_due_d and any(t in cb2_st_l for t in cb_bad_toks))
            )
        )

        resched_bad = bool(
            r1_cd
            and r2_cd
            and r1_cd == r2_cd
            and (not cb1_d or r1_cd >= cb1_d)
        )

        # Check absurd far-future (>45 days) open Call Back / Reschedule dates hiding cards
        far_future_col = ""
        far_future_dt = ""
        far_future_days = 0
        if ("call back" in st_low or "reschedule" in st_low) and ("dropped" not in st_low):
            ref_d = parse_date_obj(r.get("updated_at")) or now_dt.date()
            for fcol in ("cb3_date", "cb2_date", "cb1_date", "resched_2_date", "resched_1_date"):
                fval = str(r.get(fcol) or "").strip()
                fdt = parse_date_obj(fval)
                if fdt and (fdt - ref_d).days > 45:
                    far_future_col = fcol
                    far_future_dt = fval
                    far_future_days = (fdt - ref_d).days
                    break

        if not (f1_contacted_then_dropped or f3_bad or f2_bad or cb3_bad or cb2_bad or resched_bad or far_future_col):
            continue

        if ("service done" in st_low) or (st_low == "deferred - within 90 days") or ("appointment fixed" in st_low):
            counts["skipped_already_done"] += 1
            continue

        updates = {}
        misuse_types = []
        details = []
        reversed_to = ""

        if f1_contacted_then_dropped or f2_bad or f3_bad:
            counts["fu_misuse"] += 1
            misuse_types.append("Follow-up Same-Day / Before-Due")
            if f1_contacted_then_dropped:
                details.append(f"F1 was Contacted ({r.get('f1_date')}) but overwritten with non-contactable F2/F3 -> Dropped")
                updates.update({
                    "f2_due": "",
                    "f2_actual": "",
                    "f2_status": "",
                    "f3_due": "",
                    "f3_actual": "",
                    "f3_status": "",
                    "dropped_reason": "",
                    "current_status": f"Contacted: {r.get('contacted_status') or 'Pending Action'}",
                })
            elif f2_bad and (f3_d and not f3_bad):
                details.append(f"F1 ({r.get('f1_date')}) -> F2 ({r.get('f2_actual')} {r.get('f2_status')}) same day; demoted F3 -> F2")
                f3_dt_obj = parse_dt_flexible(r.get("f3_actual")) or now_dt
                new_f3_due = compute_next_working_day_10am(f3_dt_obj)
                updates.update({
                    "f2_actual": str(r.get("f3_actual") or "").strip(),
                    "f2_status": str(r.get("f3_status") or "").strip(),
                    "f3_due": new_f3_due,
                    "f3_actual": "",
                    "f3_status": "",
                    "dropped_reason": "",
                    "current_status": f"3rd Follow-up Due ({new_f3_due}) - {r.get('f3_status')}",
                })
            elif f2_bad and not f3_d:
                details.append(f"F1 ({r.get('f1_date')}) -> F2 ({r.get('f2_actual')} {r.get('f2_status')}) same day")
                f1_dt_obj = parse_dt_flexible(r.get("f1_date")) or now_dt
                f2_due_val = str(r.get("f2_due") or "").strip() or compute_next_working_day_10am(f1_dt_obj)
                updates.update({
                    "f2_due": f2_due_val,
                    "f2_actual": "",
                    "f2_status": "",
                    "dropped_reason": "",
                    "current_status": f"2nd Follow-up Due ({f2_due_val}) - {r.get('f1_status') or 'Pending'}",
                })
            elif f2_bad and f3_bad:
                details.append(f"F1 ({r.get('f1_date')}) -> F2 ({r.get('f2_actual')}) -> F3 ({r.get('f3_actual')}) prematurely dropped")
                f1_dt_obj = parse_dt_flexible(r.get("f1_date")) or now_dt
                f2_due_val = str(r.get("f2_due") or "").strip() or compute_next_working_day_10am(f1_dt_obj)
                updates.update({
                    "f2_due": f2_due_val,
                    "f2_actual": "",
                    "f2_status": "",
                    "f3_due": "",
                    "f3_actual": "",
                    "f3_status": "",
                    "dropped_reason": "",
                    "current_status": f"2nd Follow-up Due ({f2_due_val}) - {r.get('f1_status') or 'Pending'}",
                })
            else:
                details.append(f"F2 ({r.get('f2_actual')} {r.get('f2_status')}) -> F3 ({r.get('f3_actual')} {r.get('f3_status')}) [F3 Due was {r.get('f3_due') or '-'}]")
                f2_dt_obj = parse_dt_flexible(r.get("f2_actual")) or now_dt
                f3_due_val = str(r.get("f3_due") or "").strip()
                if not f3_due_val or (f2_d and normalize_date_iso(f3_due_val) <= f2_d):
                    f3_due_val = compute_next_working_day_10am(f2_dt_obj)
                updates.update({
                    "f3_due": f3_due_val,
                    "f3_actual": "",
                    "f3_status": "",
                    "dropped_reason": "",
                    "current_status": f"3rd Follow-up Due ({f3_due_val}) - {r.get('f2_status') or 'Pending'}",
                })
            reversed_to = updates["current_status"]

        elif cb2_bad or cb3_bad:
            counts["cb_misuse"] += 1
            misuse_types.append("Call Back Same-Day / Before-Due")
            if cb2_bad and (cb3_bad or not cb3_d or "dropped" in st_low):
                details.append(f"CB1 ({r.get('cb1_actual')}) -> CB2 ({r.get('cb2_actual')} {r.get('cb2_status')}) -> CB3 ({r.get('cb3_actual')} {r.get('cb3_status')})")
                cb2_due_val = str(r.get("cb2_date") or "").strip() or compute_next_working_day_10am(parse_dt_flexible(r.get("cb1_actual")) or now_dt)
                updates.update({
                    "cb2_date": cb2_due_val,
                    "cb2_actual": "",
                    "cb2_status": "",
                    "cb3_date": "",
                    "cb3_actual": "",
                    "cb3_status": "",
                    "dropped_reason": "",
                    "current_status": f"2nd Call Back ({cb2_due_val})",
                })
            else:
                details.append(f"CB2 ({r.get('cb2_actual')} {r.get('cb2_status')}) -> CB3 ({r.get('cb3_actual')} {r.get('cb3_status')})")
                cb3_due_val = str(r.get("cb3_date") or "").strip() or compute_next_working_day_10am(parse_dt_flexible(r.get("cb2_actual")) or now_dt)
                updates.update({
                    "cb3_date": cb3_due_val,
                    "cb3_actual": "",
                    "cb3_status": "",
                    "dropped_reason": "",
                    "current_status": f"3rd Call Back ({cb3_due_val})",
                })
            reversed_to = updates["current_status"]

        elif resched_bad:
            counts["resched_misuse"] += 1
            misuse_types.append("Reschedule 1 & 2 Same Day")
            details.append(f"R1 ({r.get('resched_1_calling_date')}) -> R2 ({r.get('resched_2_calling_date')})")
            r1_dt_show = str(r.get("resched_1_date") or "").strip()
            updates.update({
                "resched_2_calling_date": "",
                "resched_2_date": "",
                "resched_1_status": "Pending",
                "resched_1_not_done_reason": "",
                "dropped_reason": str(r.get("dropped_reason") or ""),
                "current_status": f"1st Reschedule ({r1_dt_show})",
            })
            reversed_to = updates["current_status"]

        elif far_future_col:
            counts["far_future_misuse"] += 1
            misuse_types.append(f"Far-Future Date (>{far_future_days}d)")
            details.append(f"{far_future_col} set to {far_future_dt} ({far_future_days} days ahead)")
            nxt_10 = compute_next_working_day_10am(now_dt)
            updates[far_future_col] = nxt_10
            if far_future_col == "cb1_date":
                updates["current_status"] = f"1st Call Back ({nxt_10})"
            elif far_future_col == "cb2_date":
                updates["current_status"] = f"2nd Call Back ({nxt_10})"
            elif far_future_col == "cb3_date":
                updates["current_status"] = f"3rd Call Back ({nxt_10})"
            elif far_future_col == "resched_1_date":
                updates["current_status"] = f"1st Reschedule ({nxt_10})"
            else:
                updates["current_status"] = f"2nd Reschedule ({nxt_10})"
            reversed_to = updates["current_status"]

        if apply_fix and updates:
            updates["updated_at"] = now_str
            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(
                f"UPDATE customers SET {set_sql} WHERE id = ?",
                list(updates.values()) + [r["id"]],
            )
            log_followup_transition(
                conn,
                cr,
                action_type="misuse_reversal",
                actor_name="System Audit",
                actor_role="admin",
                updates_applied=updates,
                notes=f"Reversed {', '.join(misuse_types)}: {' | '.join(details)}",
            )
            reversed_count += 1

        cce_nm = str(r.get("cce_name") or "Unassigned").strip() or "Unassigned"
        ent = by_cce.setdefault(cce_nm, {"cce_name": cce_nm, "total": 0, "fu_misuse": 0, "cb_misuse": 0, "resched_misuse": 0, "far_future_misuse": 0, "vehicles": []})
        ent["total"] += 1
        if f1_contacted_then_dropped or f2_bad or f3_bad:
            ent["fu_misuse"] += 1
        elif cb2_bad or cb3_bad:
            ent["cb_misuse"] += 1
        elif resched_bad:
            ent["resched_misuse"] += 1
        elif far_future_col:
            ent["far_future_misuse"] = ent.get("far_future_misuse", 0) + 1
        if r.get("reg_no"):
            ent["vehicles"].append(str(r.get("reg_no")))

        items.append({
            "id": r["id"],
            "reg_no": r.get("reg_no") or "-",
            "frame_no": r.get("frame_no") or "-",
            "customer_name": r.get("customer_name") or "-",
            "cce_name": cce_nm,
            "current_status": st or "-",
            "misuse_type": ", ".join(misuse_types),
            "detail": " | ".join(details),
            "reversed_to": reversed_to,
        })

    by_cce_list = sorted(by_cce.values(), key=lambda x: (-x["total"], x["cce_name"].lower()))
    return {
        "total_misused_active": len(items),
        "counts": counts,
        "by_cce": by_cce_list,
        "reversed_count": reversed_count,
        "items": items,
    }


_ALL_DEALERS_CACHE = {}
_BRANDING_CACHE = {}


def parse_allowed_dealers(raw):
    if raw is None:
        return ["ALL"]
    if isinstance(raw, list):
        vals = [str(x or "").strip().upper() for x in raw if str(x or "").strip()]
    else:
        s = str(raw or "").strip()
        if not s:
            return ["ALL"]
        if s.startswith("["):
            try:
                arr = json.loads(s)
                vals = [str(x or "").strip().upper() for x in arr if str(x or "").strip()]
            except Exception:
                vals = []
        else:
            vals = [x.strip().upper() for x in s.split(",") if x.strip()]
    if not vals or "ALL" in vals:
        return ["ALL"]
    return sorted(set(vals))


def is_dealer_allowed(dealer_code, allowed_dealers):
    allowed = parse_allowed_dealers(allowed_dealers)
    if "ALL" in allowed:
        return True
    return normalize_dealer_code(dealer_code) in set(allowed)


DEFAULT_DEALER_POLICY = {
    "weekday_open": "08:00",
    "weekday_close": "20:00",
    "pd_service_available": True,
    "same_day_pd_allowed": False,
    "pd_min_lead_hours": 4,
    "has_multiple_branches": True,
    "moped_hold_days": 90,
    "other_hold_days": 120,
    "free_service_alert_days": 7,
    "default_cce_card_limit": 2,
    "booking_link_expiry_days": 7,
    "psf_sla_hours": 72,
    "owner_whatsapp": SUPER_ADMIN_WHATSAPP,
    "amc_cutoff_months": 7,
}


def parse_dealer_policy_json(raw_json):
    pol = dict(DEFAULT_DEALER_POLICY)
    try:
        parsed = json.loads(raw_json) if isinstance(raw_json, str) else (raw_json if isinstance(raw_json, dict) else {})
    except Exception:
        parsed = {}
    if isinstance(parsed, dict):
        for k, v in parsed.items():
            if v is None or v == "":
                continue
            pol[k] = v
    for bk in ("pd_service_available", "same_day_pd_allowed", "has_multiple_branches"):
        val = pol.get(bk)
        if isinstance(val, str):
            pol[bk] = val.strip().lower() in ("1", "true", "yes")
        else:
            pol[bk] = bool(val)
    for ik, mn, mx in (
        ("pd_min_lead_hours", 1, 48),
        ("moped_hold_days", 15, 365),
        ("other_hold_days", 15, 365),
        ("free_service_alert_days", 1, 45),
        ("default_cce_card_limit", 1, 50),
        ("booking_link_expiry_days", 1, 90),
        ("psf_sla_hours", 12, 336),
        ("amc_cutoff_months", 1, 24),
    ):
        try:
            pol[ik] = max(mn, min(mx, int(pol.get(ik) or DEFAULT_DEALER_POLICY[ik])))
        except Exception:
            pol[ik] = DEFAULT_DEALER_POLICY[ik]
    return pol


def get_dealer_policy(conn=None, dealer_code=None):
    b = get_dealer_branding(conn=conn, dealer_code=dealer_code)
    return parse_dealer_policy_json(b.get("policy") or b.get("policy_json") or "{}")


def get_dealer_model_hold_days(model_name, conn=None, dealer_code=None):
    """Return per-dealership hold days: Moped -> moped_hold_days (default 90), Motorcycle/Scooter/EV -> other_hold_days (default 120)."""
    pol = get_dealer_policy(conn=conn, dealer_code=dealer_code)
    mlow = str(model_name or "").strip().lower()
    is_moped = any(k in mlow for k in ("xl100", "xl 100", "xl-100", "moped", "heavy duty", "super xl"))
    if not is_moped:
        try:
            from service_schedule import get_model_schedule
            _, ms = get_model_schedule(model_name or "")
            if str(ms.get("category") or "").strip().lower() == "moped":
                is_moped = True
        except Exception:
            pass
    return int(pol.get("moped_hold_days") or 90) if is_moped else int(pol.get("other_hold_days") or 120)


def find_recent_service_jc_for_customer(conn, cust_row, min_date_iso=""):
    """Check if customer already has a non-PDI, non-cancelled Free/Paid Service JC in service_vehicles."""
    if not cust_row:
        return None
    d = dict(cust_row) if not isinstance(cust_row, dict) else cust_row
    rk = clean_vehicle_id(d.get("reg_no")).upper()
    fk = clean_vehicle_id(d.get("frame_no")).upper()
    if not rk and not fk:
        return None
    rows = conn.execute(
        """
        SELECT jc_no, job_card_date, service_type, jc_status, advisor_name, branch, resolved_branch, km
        FROM service_vehicles
        WHERE COALESCE(is_pdi, 0) = 0
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
          AND ((? != '' AND REPLACE(UPPER(TRIM(COALESCE(reg_no, ''))), ' ', '') = ?)
            OR (? != '' AND REPLACE(UPPER(TRIM(COALESCE(frame_no, ''))), ' ', '') = ?))
        ORDER BY job_card_date DESC, id DESC
        LIMIT 15
        """,
        (rk, rk, fk, fk),
    ).fetchall()
    min_dt = parse_date_obj(min_date_iso) if min_date_iso else None
    for svr in rows:
        jd = parse_date_obj(svr["job_card_date"])
        if not jd:
            continue
        if min_dt and jd < min_dt:
            continue
        cls_i = classify_service_vehicle_entry(svr["service_type"])
        if cls_i.get("affects_last_service"):
            return {
                "jc_no": str(svr["jc_no"] or "").strip(),
                "jc_date": format_date_iso(jd),
                "service_type": cls_i.get("label") or str(svr["service_type"] or "").strip(),
                "jc_status": str(svr["jc_status"] or "").strip(),
                "advisor_name": str(svr["advisor_name"] or "").strip(),
                "branch": str(svr["resolved_branch"] or svr["branch"] or "").strip(),
                "km": str(svr["km"] or "").strip(),
            }
    return None


def invalidate_dealership_caches():
    _ALL_DEALERS_CACHE.clear()
    _BRANDING_CACHE.clear()
    _YAMAHA_DEALER_CACHE.clear()
    _PSF_CUTOFF_CACHE.clear()


def get_all_dealerships(conn=None, active_only=True):
    """Return all configured dealerships from global dealerships table (cached 60s)."""
    import time as _t
    ckey = bool(active_only)
    now_ts = _t.monotonic()
    if conn is None:
        ent = _ALL_DEALERS_CACHE.get(ckey)
        if ent and (now_ts - ent[1]) < 60.0:
            return ent[0]

    def _run(c):
        sql = "SELECT * FROM dealerships"
        if active_only:
            sql += " WHERE LOWER(COALESCE(status, 'Active')) = 'active'"
        sql += " ORDER BY id ASC"
        out = []
        for r in c.execute(sql).fetchall():
            d = dict(r)
            try:
                d["branches"] = json.loads(d.get("branches_json") or "[]")
            except Exception:
                d["branches"] = []
            d["psf_cutoff_date"] = normalize_date_iso(d.get("psf_cutoff_date")) or PSF_COMPLAINT_CUTOFF_DATE
            _sm = str(d.get("sunday_working_mode") or "half_day").strip().lower()
            d["sunday_working_mode"] = _sm if _sm in ("closed", "half_day", "full_day") else "half_day"
            d["sunday_appt_start"] = str(d.get("sunday_appt_start") or "09:00").strip()[:5]
            d["sunday_appt_end"] = str(d.get("sunday_appt_end") or "12:00").strip()[:5]
            d["sunday_workshop_end"] = str(d.get("sunday_workshop_end") or "14:00").strip()[:5]
            d["sunday_pd_allowed"] = 1 if int(d.get("sunday_pd_allowed") or 0) else 0
            d["policy"] = parse_dealer_policy_json(d.get("policy_json") or "{}")
            d["policy_configured"] = bool(str(d.get("policy_json") or "").strip() not in ("", "{}"))
            out.append(d)
        return out

    if conn is not None:
        res = _run(conn)
    else:
        with raw_db_session() as own_c:
            res = _run(own_c)
    _ALL_DEALERS_CACHE[ckey] = (res, now_ts)
    return res


def get_dealer_branch_locations(conn=None, dealer_code=None):
    """Return {branch_name: {name, lat, lng, maps_link}} for the active or requested dealership."""
    brand = get_dealer_branding(conn=conn, dealer_code=dealer_code)
    out = {}
    for b in (brand.get("branches") or []):
        if isinstance(b, dict) and b.get("name"):
            nm = str(b["name"]).strip()
            lat = float(b.get("lat") or 0)
            lng = float(b.get("lng") or 0)
            if (lat == 0.0 and lng == 0.0) and nm in BRANCH_LOCATIONS:
                lat = BRANCH_LOCATIONS[nm]["lat"]
                lng = BRANCH_LOCATIONS[nm]["lng"]
            out[nm] = {
                "name": nm,
                "lat": lat,
                "lng": lng,
                "maps_link": str(b.get("maps_link") or "").strip(),
            }
    if not out:
        if str(brand.get("dealer_code") or "").strip().upper() == DEFAULT_DEALER_CODE:
            return dict(BRANCH_LOCATIONS)
        fallback_nm = str(brand.get("location_name") or brand.get("showroom_name") or brand.get("dealer_code") or "Main Showroom").strip()
        return {fallback_nm: {"name": fallback_nm, "lat": 0.0, "lng": 0.0, "maps_link": ""}}
    return out


def get_dealer_branding(conn=None, dealer_code=None):
    """Return branding, address, and branch metadata for the active or requested dealer_code (cached 60s)."""
    import time as _t
    dc = normalize_dealer_code(dealer_code or get_active_dealer_code())
    now_ts = _t.monotonic()
    if conn is None:
        ent = _BRANDING_CACHE.get(dc)
        if ent and (now_ts - ent[1]) < 60.0:
            return ent[0]

    def _run(c):
        row = c.execute("SELECT * FROM dealerships WHERE UPPER(TRIM(dealer_code)) = ?", (dc,)).fetchone()
        if not row and dc != DEFAULT_DEALER_CODE:
            row = c.execute("SELECT * FROM dealerships WHERE UPPER(TRIM(dealer_code)) = ?", (DEFAULT_DEALER_CODE,)).fetchone()
        if not row:
            return {
                "dealer_code": dc,
                "showroom_name": "Shri Murugesan Motor LLP",
                "location_name": "Theni",
                "display_name": "Shri Murugesan Motor LLP - Theni",
                "company_name_tamil": "ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி, தேனி",
                "address": "Theni",
                "official_phone": "9976260177",
                "branches": [
                    {"name": "Rathinam Nagar", "lat": 10.038379, "lng": 77.486997, "radius_km": 8.0},
                    {"name": "Palanichettipatti", "lat": 9.996576, "lng": 77.464349, "radius_km": 6.0},
                ],
                "psf_cutoff_date": PSF_COMPLAINT_CUTOFF_DATE,
                "sunday_working_mode": "half_day",
                "sunday_appt_start": "09:00",
                "sunday_appt_end": "12:00",
                "sunday_workshop_end": "14:00",
                "sunday_pd_allowed": 0,
                "policy": dict(DEFAULT_DEALER_POLICY),
                "policy_configured": False,
                "status": "Active",
            }
        d = dict(row)
        d["psf_cutoff_date"] = normalize_date_iso(d.get("psf_cutoff_date")) or PSF_COMPLAINT_CUTOFF_DATE
        _sm = str(d.get("sunday_working_mode") or "half_day").strip().lower()
        d["sunday_working_mode"] = _sm if _sm in ("closed", "half_day", "full_day") else "half_day"
        d["sunday_appt_start"] = str(d.get("sunday_appt_start") or "09:00").strip()[:5]
        d["sunday_appt_end"] = str(d.get("sunday_appt_end") or "12:00").strip()[:5]
        d["sunday_workshop_end"] = str(d.get("sunday_workshop_end") or "14:00").strip()[:5]
        d["sunday_pd_allowed"] = 1 if int(d.get("sunday_pd_allowed") or 0) else 0
        d["policy"] = parse_dealer_policy_json(d.get("policy_json") or "{}")
        d["policy_configured"] = bool(str(d.get("policy_json") or "").strip() not in ("", "{}"))
        try:
            raw_b = json.loads(d.get("branches_json") or "[]")
        except Exception:
            raw_b = []
        valid_b = [b for b in raw_b if isinstance(b, dict) and str(b.get("name") or "").strip()]
        d["branches"] = valid_b
        d["has_branches"] = len(valid_b) > 1
        if valid_b:
            d["effective_branches"] = valid_b
        else:
            _def_nm = str(d.get("location_name") or d.get("showroom_name") or dc).strip()
            d["effective_branches"] = [{
                "name": _def_nm,
                "branch_type": "Main Showroom",
                "is_main": True,
                "address": str(d.get("address") or "").strip(),
                "lat": 0.0,
                "lng": 0.0,
                "radius_km": 8.0,
            }]
        if not d.get("display_name"):
            sn = str(d.get("showroom_name") or "").strip()
            ln = str(d.get("location_name") or "").strip()
            d["display_name"] = f"{sn} - {ln}" if (sn and ln) else (sn or ln or dc)
        return d

    if conn is not None:
        res = _run(conn)
    else:
        with raw_db_session() as own_c:
            res = _run(own_c)
    _BRANDING_CACHE[dc] = (res, now_ts)
    return res


if __name__ == "__main__":
    init_db()
    print("Initialized database: " + ("Supabase Postgres" if USE_POSTGRES else DB_PATH))
