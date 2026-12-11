import argparse
import json
import os
import time
from datetime import datetime

import gspread
from google.oauth2.service_account import Credentials

from db import (
    BASE_DIR,
    DB_PATH,
    classify_service_vehicle_entry,
    clean_mobile_str,
    clean_vehicle_id,
    db_session,
    format_date_iso,
    init_db,
    log_sync_event,
    normalize_header_key,
    parse_date_obj,
)

SHEET_ID = os.environ.get("TVS_SHEET_ID", "1cdURmJfnRwUaSQLAQR7agSpLB2FLWgg_DPP4tWY8p6E")
CREDENTIALS_FILE = os.environ.get("TVS_CREDENTIALS_FILE", os.path.join(BASE_DIR, "credentials.json"))


def get_spreadsheet():
    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=scope)
    client = gspread.authorize(creds)
    return client.open_by_key(SHEET_ID)


def read_sheet_values_safe(sh, title):
    """Read all rows from a Google Sheet tab with 429 quota retry; return [] if missing."""
    for attempt in range(4):
        try:
            ws = sh.worksheet(title)
            rows = ws.get_all_values()
            time.sleep(0.4)
            return rows
        except gspread.exceptions.WorksheetNotFound:
            print(f"[SKIP] Worksheet '{title}' not found in Google Sheet.")
            return []
        except Exception as exc:
            if "429" in str(exc) and attempt < 3:
                wait_sec = 15 * (attempt + 1)
                print(f"[RETRY] 429 quota hit reading '{title}', waiting {wait_sec}s...")
                time.sleep(wait_sec)
            else:
                raise
    return []


def build_row_accessor(header):
    """Create a fast flexible column lookup helper for a sheet header."""
    norm_cols = [(idx, h.strip(), normalize_header_key(h)) for idx, h in enumerate(header)]

    def extract(row_vals, candidate_names, consumed_indices=None, default=""):
        for cname in candidate_names:
            target = normalize_header_key(cname)
            for idx, _, nh in norm_cols:
                if nh == target:
                    if consumed_indices is not None:
                        consumed_indices.add(idx)
                    val = str(row_vals[idx]).strip() if idx < len(row_vals) else ""
                    if val and val.lower() not in {"nan", "nat", "none"}:
                        return val
        for cname in candidate_names:
            target = normalize_header_key(cname)
            if len(target) >= 5:
                for idx, _, nh in norm_cols:
                    if target in nh:
                        if consumed_indices is not None:
                            consumed_indices.add(idx)
                        val = str(row_vals[idx]).strip() if idx < len(row_vals) else ""
                        if val and val.lower() not in {"nan", "nat", "none"}:
                            return val
        return default

    return extract, norm_cols


def to_float(val, default=0.0):
    try:
        s = str(val or "").strip()
        if not s or s.lower() in {"nan", "none", "n/a"}:
            return default
        return float(s)
    except (TypeError, ValueError):
        return default


def to_int_or_none(val):
    try:
        s = str(val or "").strip().split(".")[0]
        return int(s) if s else None
    except (TypeError, ValueError):
        return None


def collect_extra_json(header, row_vals, consumed_indices):
    extra = {}
    for idx, raw_h in enumerate(header):
        if idx in consumed_indices:
            continue
        h_clean = str(raw_h or "").strip()
        val = str(row_vals[idx]).strip() if idx < len(row_vals) else ""
        if h_clean and val and val.lower() not in {"nan", "nat", "none"}:
            extra[h_clean] = val
    return json.dumps(extra, ensure_ascii=False) if extra else ""


def migrate_super_admin(conn, rows):
    if len(rows) <= 1:
        return 0
    header = rows[0]
    extract, _ = build_row_accessor(header)
    count = 0
    for rv in rows[1:]:
        if not any(str(c).strip() for c in rv):
            continue
        name = extract(rv, ["Name", "Super Admin Name"], default="Super Admin")
        login_id = extract(rv, ["Login ID", "ID"], default="superadmin")
        password = extract(rv, ["Password"], default="sup")
        updated_at = extract(rv, ["Updated At"])
        personal_mobile = clean_mobile_str(extract(rv, ["Personal Mobile"]))
        address = extract(rv, ["Address"])
        dob = extract(rv, ["Date of Birth", "DOB"])
        email = extract(rv, ["Email ID", "Email"])
        marital_status = extract(rv, ["Marital Status"])
        photo_url = extract(rv, ["Photo URL"])
        profile_updated_at = extract(rv, ["Profile Updated At"])

        conn.execute("DELETE FROM super_admin")
        conn.execute(
            """
            INSERT INTO super_admin (
                name, login_id, password, personal_mobile, address, dob,
                email, marital_status, photo_url, profile_updated_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name, login_id, password, personal_mobile, address, dob,
                email, marital_status, photo_url, profile_updated_at, updated_at,
            ),
        )
        count += 1
        break
    return count


def migrate_staff_table(conn, rows, table_name, name_cols, has_branch=False, has_followup_type=False, has_designation=False, has_status=False):
    if len(rows) <= 1:
        return 0
    header = rows[0]
    extract, _ = build_row_accessor(header)
    count = 0

    for rv in rows[1:]:
        if not any(str(c).strip() for c in rv):
            continue
        name = extract(rv, name_cols)
        if not name:
            continue
        login_id = extract(rv, ["Login ID", "Admin ID", "Uploader ID", "ID"], default=name)
        password = extract(rv, ["Password"], default=(name[:3] if table_name != "admins" else ""))
        mobile = clean_mobile_str(extract(rv, ["Mobile Number", "Mobile", "Phone"]))
        personal_mobile = clean_mobile_str(extract(rv, ["Personal Mobile"]))
        address = extract(rv, ["Address"])
        dob = extract(rv, ["Date of Birth", "DOB"])
        email = extract(rv, ["Email ID", "Email"])
        marital_status = extract(rv, ["Marital Status"])
        photo_url = extract(rv, ["Photo URL"])
        profile_updated_at = extract(rv, ["Profile Updated At"])

        branch = extract(rv, ["Branch"]) if has_branch else ""
        followup_type = extract(rv, ["Followup Type", "Type"], default="Paid Service") if has_followup_type else ""
        designation = extract(rv, ["Designation"], default="Technician") if has_designation else ""
        status = extract(rv, ["Status", "Leave Status", "Availability"], default="Active") if has_status else ""

        if table_name == "admins":
            conn.execute(
                """
                INSERT INTO admins (
                    name, mobile, login_id, password, personal_mobile, address,
                    dob, email, marital_status, photo_url, profile_updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(login_id) DO UPDATE SET
                    name=excluded.name, mobile=excluded.mobile, password=excluded.password,
                    personal_mobile=excluded.personal_mobile, address=excluded.address,
                    dob=excluded.dob, email=excluded.email, marital_status=excluded.marital_status,
                    photo_url=excluded.photo_url, profile_updated_at=excluded.profile_updated_at
                """,
                (name, mobile, login_id, password, personal_mobile, address, dob, email, marital_status, photo_url, profile_updated_at),
            )
        elif table_name == "uploaders":
            conn.execute(
                """
                INSERT INTO uploaders (
                    name, mobile, login_id, password, personal_mobile, address,
                    dob, email, marital_status, photo_url, profile_updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    mobile=excluded.mobile, login_id=excluded.login_id, password=excluded.password,
                    personal_mobile=excluded.personal_mobile, address=excluded.address,
                    dob=excluded.dob, email=excluded.email, marital_status=excluded.marital_status,
                    photo_url=excluded.photo_url, profile_updated_at=excluded.profile_updated_at
                """,
                (name, mobile, login_id, password, personal_mobile, address, dob, email, marital_status, photo_url, profile_updated_at),
            )
        elif table_name == "cces":
            conn.execute(
                """
                INSERT INTO cces (
                    name, branch, followup_type, mobile, login_id, password, personal_mobile,
                    address, dob, email, marital_status, photo_url, profile_updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    branch=excluded.branch, followup_type=excluded.followup_type, mobile=excluded.mobile,
                    login_id=excluded.login_id, password=excluded.password,
                    personal_mobile=excluded.personal_mobile, address=excluded.address,
                    dob=excluded.dob, email=excluded.email, marital_status=excluded.marital_status,
                    photo_url=excluded.photo_url, profile_updated_at=excluded.profile_updated_at
                """,
                (name, branch, followup_type, mobile, login_id, password, personal_mobile, address, dob, email, marital_status, photo_url, profile_updated_at),
            )
        elif table_name == "advisors":
            conn.execute(
                """
                INSERT INTO advisors (
                    name, branch, mobile, login_id, password, status, personal_mobile,
                    address, dob, email, marital_status, photo_url, profile_updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    branch=excluded.branch, mobile=excluded.mobile, login_id=excluded.login_id,
                    password=excluded.password, status=excluded.status,
                    personal_mobile=excluded.personal_mobile, address=excluded.address,
                    dob=excluded.dob, email=excluded.email, marital_status=excluded.marital_status,
                    photo_url=excluded.photo_url, profile_updated_at=excluded.profile_updated_at
                """,
                (name, branch, mobile, login_id, password, status, personal_mobile, address, dob, email, marital_status, photo_url, profile_updated_at),
            )
        elif table_name == "technicians":
            conn.execute(
                """
                INSERT INTO technicians (
                    name, branch, designation, mobile, login_id, password, status, personal_mobile,
                    address, dob, email, marital_status, photo_url, profile_updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    branch=excluded.branch, designation=excluded.designation, mobile=excluded.mobile,
                    login_id=excluded.login_id, password=excluded.password, status=excluded.status,
                    personal_mobile=excluded.personal_mobile, address=excluded.address,
                    dob=excluded.dob, email=excluded.email, marital_status=excluded.marital_status,
                    photo_url=excluded.photo_url, profile_updated_at=excluded.profile_updated_at
                """,
                (name, branch, designation, mobile, login_id, password, status, personal_mobile, address, dob, email, marital_status, photo_url, profile_updated_at),
            )
        count += 1
    return count


def migrate_pd_charge_slabs(conn, rows):
    if len(rows) <= 1:
        return 0
    header = rows[0]
    extract, _ = build_row_accessor(header)
    count = 0
    for rv in rows[1:]:
        if not any(str(c).strip() for c in rv):
            continue
        cond = extract(rv, ["Vehicle Condition", "Condition"])
        if not cond:
            continue
        norm_cond = "Not in Running Condition" if "not" in cond.lower() else "Running Condition"
        base_max_km = to_float(extract(rv, ["Base Max KM", "0 To KM", "Base KM"]), 5.0)
        base_charge = to_float(extract(rv, ["Base Charge", "Fixed Charge", "0 To KM Charge"]), 0.0)
        mid_max_km = to_float(extract(rv, ["Mid Max KM", "Above To KM", "Slab 2 Max KM"]), 15.0)
        mid_per_km = to_float(extract(rv, ["Mid Per KM", "Above Slab Per KM", "Slab 2 Per KM"]), 10.0)
        high_per_km = to_float(extract(rv, ["High Per KM", "Extra Per KM", "Above Slab Charge"]), 15.0)

        conn.execute(
            """
            INSERT INTO pd_charge_slabs (
                vehicle_condition, base_max_km, base_charge, mid_max_km, mid_per_km, high_per_km
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(vehicle_condition) DO UPDATE SET
                base_max_km=excluded.base_max_km, base_charge=excluded.base_charge,
                mid_max_km=excluded.mid_max_km, mid_per_km=excluded.mid_per_km,
                high_per_km=excluded.high_per_km
            """,
            (norm_cond, base_max_km, base_charge, mid_max_km, mid_per_km, high_per_km),
        )
        count += 1
    return count


def migrate_allocation_selections(conn, rows):
    if len(rows) <= 1:
        return 0
    header = rows[0]
    extract, _ = build_row_accessor(header)
    count = 0
    for rv in rows[1:]:
        if not any(str(c).strip() for c in rv):
            continue
        scope_key = extract(rv, ["Scope Key"])
        if not scope_key:
            continue
        list_type = extract(rv, ["List Type"])
        branch = extract(rv, ["Branch"])
        selected_names = extract(rv, ["Selected Names"])
        updated_at = extract(rv, ["Updated At"])
        conn.execute(
            """
            INSERT INTO allocation_selections (scope_key, list_type, branch, selected_names, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(scope_key) DO UPDATE SET
                list_type=excluded.list_type, branch=excluded.branch,
                selected_names=excluded.selected_names, updated_at=excluded.updated_at
            """,
            (scope_key.lower(), list_type, branch, selected_names, updated_at),
        )
        count += 1
    return count


def _norm_date_or_raw(raw_val):
    parsed = parse_date_obj(raw_val)
    return format_date_iso(parsed) if parsed else str(raw_val or "").strip()


def migrate_customers(conn, rows):
    if len(rows) <= 1:
        return 0, {}
    header = rows[0]
    extract, _ = build_row_accessor(header)
    count = 0
    lookup = {"by_reg": {}, "by_frame": {}, "by_name": {}, "by_sheet_row": {}}

    for r_idx in range(1, len(rows)):
        rv = rows[r_idx]
        if not any(str(c).strip() for c in rv):
            continue
        sheet_row_index = r_idx + 1
        consumed = set()

        s_no = to_int_or_none(extract(rv, ["S.No", "SNo"], consumed))
        uploaded_at = extract(rv, ["Uploding Date", "Uploading Date", "Upload Date", "Uploaded Date & Time", "Created Date"], consumed)
        customer_name = extract(rv, ["Customer Name", "Name"], consumed)
        address = extract(rv, ["Address"], consumed)
        landmark = extract(rv, ["Near By Land Mark", "Landmark"], consumed)
        mobile_1 = clean_mobile_str(extract(rv, ["Mobile Number 1", "Mobile Number1", "Mobile No 1", "Mobile 1"], consumed))
        mobile_2 = clean_mobile_str(extract(rv, ["Mobile Number 2", "Mobile No 2", "Mobile 2"], consumed))
        mobile_3 = clean_mobile_str(extract(rv, ["Mobile Number 3", "Mobile No 3", "Mobile 3"], consumed))
        mobile_4 = clean_mobile_str(extract(rv, ["Mobile Number 4", "Mobile No 4", "Mobile 4"], consumed))
        reg_no = clean_vehicle_id(extract(rv, ["Regn. No", "regn_no", "Registration No"], consumed))
        frame_no = clean_vehicle_id(extract(rv, ["Frame Number", "frame_number", "Chassis No"], consumed))
        if reg_no and reg_no == frame_no:
            reg_no = ""

        model = extract(rv, ["Model", "Vehicle Model"], consumed)
        sale_date = _norm_date_or_raw(extract(rv, ["Date oF Sale", "Sale Date", "Date of Sale"], consumed))
        service_type = extract(rv, ["Service Type", "service_type"], consumed, default="Paid Service")
        amc_joining_date = _norm_date_or_raw(extract(rv, ["AMC Joining Date", "AMC Invoice Date"], consumed))
        amc_valid_till = _norm_date_or_raw(extract(rv, ["AMC Valid Till", "Valid Till"], consumed))
        amc_availed = extract(rv, ["AMC Availed", "No of Service Availed"], consumed)
        amc_pending = extract(rv, ["AMC Pending", "No of Service Pending"], consumed)
        service_due_date = _norm_date_or_raw(extract(rv, ["Service Due Date"], consumed))
        last_service_location = extract(rv, ["Last Service Location"], consumed)
        last_service_date = _norm_date_or_raw(extract(rv, ["Last Service Date", "Job Card Date"], consumed))
        last_service_type = extract(rv, ["Last Service Type"], consumed)
        last_service_km = extract(rv, ["Last Service KM", "KM"], consumed)
        source = extract(rv, ["Follow-up Source", "Followup Source", "Source"], consumed)
        cce_name = extract(rv, ["CCE Name", "CCE"], consumed)
        cce_mobile = clean_mobile_str(extract(rv, ["CCE Mobile", "CCE Phone"], consumed))
        branch = extract(rv, ["Branch", "Allocated Branch"], consumed)

        f1_date = extract(rv, ["1st Follow-up Date"], consumed)
        f1_status = extract(rv, ["1st Follow-up Status"], consumed)
        f2_due = extract(rv, ["2nd Follow-up Due"], consumed)
        f2_actual = extract(rv, ["2nd Follow-up Actual"], consumed)
        f2_status = extract(rv, ["2nd Follow-up Status"], consumed)
        f3_due = extract(rv, ["3rd Follow-up Due"], consumed)
        f3_actual = extract(rv, ["3rd Follow-up Actual"], consumed)
        f3_status = extract(rv, ["3rd Follow-up Status"], consumed)

        contacted_status = extract(rv, ["Contacted Status"], consumed)
        out_of_station_type = extract(rv, ["Out of Station Type"], consumed)
        other_dealer_service_status = extract(rv, ["Other Dealer Service Status"], consumed)
        blacklist_status = extract(rv, ["Blacklist Status", "Blacklisted Status"], consumed)
        dropped_reason = extract(rv, ["Dropped Reason"], consumed)

        cb1_date = extract(rv, ["1st Call Back Date"], consumed)
        cb1_actual = extract(rv, ["1st Call Back Actual"], consumed)
        cb1_status = extract(rv, ["1st Call Back Status"], consumed)
        cb2_date = extract(rv, ["2nd Call Back Date"], consumed)
        cb2_actual = extract(rv, ["2nd Call Back Actual"], consumed)
        cb2_status = extract(rv, ["2nd Call Back Status"], consumed)
        cb3_date = extract(rv, ["3rd Call Back Date"], consumed)
        cb3_actual = extract(rv, ["3rd Call Back Actual"], consumed)
        cb3_status = extract(rv, ["3rd Call Back Status"], consumed)

        appointment_date = extract(rv, ["Appointment Date"], consumed)
        appointment_through = extract(rv, ["Appointment Creation Through"], consumed)
        appointment_status = extract(rv, ["Appointment Status"], consumed)
        appointment_not_done_reason = extract(rv, ["Appointment Not Done Reason"], consumed)
        appointment_calling_date = extract(rv, ["Appointment Status Calling Date", "Appointment Calling Date"], consumed)

        resched_1_date = extract(rv, ["1st Reschedule Date"], consumed)
        resched_1_status = extract(rv, ["1st Reschedule Status"], consumed)
        resched_1_not_done_reason = extract(rv, ["1st Reschedule Not Done Reason"], consumed)
        resched_1_calling_date = extract(rv, ["1st Reschedule Calling Date"], consumed)
        resched_2_date = extract(rv, ["2nd Reschedule Date"], consumed)

        reentry_creation_date = extract(rv, ["Re Entry Appointment Creation Date", "Re-entry Appointment Creation Date"], consumed)
        reentry_creation_through = extract(rv, ["Re Entry Appointment Creation Through", "Re-entry Appointment Creation Through"], consumed)
        reentry_due_date = extract(rv, ["Re Entry Appointment Due Date", "Re-entry Appointment Due Date"], consumed)
        reentry_status = extract(rv, ["Re Entry Appointment Status", "Re-entry Appointment Status"], consumed)

        actual_service_date = _norm_date_or_raw(extract(rv, ["Actual Service Date", "Service Done Date"], consumed))
        current_status = extract(rv, ["Current Status"], consumed)
        remarks = extract(rv, ["Remarks"], consumed)

        prev_service_advisor = extract(rv, ["Previous Service Advisor"], consumed)
        prev_service_technician = extract(rv, ["Previous Service Technician"], consumed)
        complaint_datetime = extract(rv, ["Customer Complaint Date & Time", "Complaint Date"], consumed)
        customer_complaints = extract(rv, ["Customer Complaints"], consumed)
        complaint_status = extract(rv, ["Customer Complaint Status"], consumed)
        advisor_calling_datetime = extract(rv, ["Advisor Calling Date Time"], consumed)
        advisor_calling_status = extract(rv, ["Advisor Calling Status"], consumed)
        advisor_retry_1_datetime = extract(rv, ["Advisor 1st Retry Date & Time"], consumed)
        advisor_retry_1_status = extract(rv, ["Advisor 1st Retry Status"], consumed)
        advisor_retry_2_datetime = extract(rv, ["Advisor 2nd Retry Date & Time"], consumed)
        advisor_retry_2_status = extract(rv, ["Advisor 2nd Retry Status"], consumed)
        advisor_retry_3_datetime = extract(rv, ["Advisor 3rd Retry Date & Time"], consumed)
        advisor_retry_3_status = extract(rv, ["Advisor 3rd Retry Status"], consumed)
        advisor_action_taken = extract(rv, ["Advisor Action Taken"], consumed)
        dissatisfied_reason = extract(rv, ["Dissatisfied Reason"], consumed)
        advisor_remarks = extract(rv, ["Advisor Remarks"], consumed)

        extra_json = collect_extra_json(header, rv, consumed)

        existing = conn.execute(
            "SELECT id FROM customers WHERE sheet_row_index = ?",
            (sheet_row_index,),
        ).fetchone()

        if existing:
            cust_id = existing["id"]
        else:
            cur = conn.execute(
                """
                INSERT INTO customers (
                    s_no, sheet_row_index, uploaded_at, customer_name, address, landmark,
                    mobile_1, mobile_2, mobile_3, mobile_4, reg_no, model, frame_no, sale_date,
                    service_type, amc_joining_date, amc_valid_till, amc_availed, amc_pending,
                    service_due_date, last_service_location, last_service_date, last_service_type,
                    last_service_km, source, cce_name, cce_mobile, branch,
                    f1_date, f1_status, f2_due, f2_actual, f2_status, f3_due, f3_actual, f3_status,
                    contacted_status, out_of_station_type, other_dealer_service_status,
                    blacklist_status, dropped_reason,
                    cb1_date, cb1_actual, cb1_status, cb2_date, cb2_actual, cb2_status,
                    cb3_date, cb3_actual, cb3_status,
                    appointment_date, appointment_through, appointment_status,
                    appointment_not_done_reason, appointment_calling_date,
                    resched_1_date, resched_1_status, resched_1_not_done_reason,
                    resched_1_calling_date, resched_2_date,
                    reentry_creation_date, reentry_creation_through, reentry_due_date, reentry_status,
                    actual_service_date, current_status, remarks,
                    prev_service_advisor, prev_service_technician, complaint_datetime,
                    customer_complaints, complaint_status,
                    advisor_calling_datetime, advisor_calling_status,
                    advisor_retry_1_datetime, advisor_retry_1_status,
                    advisor_retry_2_datetime, advisor_retry_2_status,
                    advisor_retry_3_datetime, advisor_retry_3_status,
                    advisor_action_taken, dissatisfied_reason, advisor_remarks,
                    extra_json
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    s_no, sheet_row_index, uploaded_at, customer_name, address, landmark,
                    mobile_1, mobile_2, mobile_3, mobile_4, reg_no, model, frame_no, sale_date,
                    service_type, amc_joining_date, amc_valid_till, amc_availed, amc_pending,
                    service_due_date, last_service_location, last_service_date, last_service_type,
                    last_service_km, source, cce_name, cce_mobile, branch,
                    f1_date, f1_status, f2_due, f2_actual, f2_status, f3_due, f3_actual, f3_status,
                    contacted_status, out_of_station_type, other_dealer_service_status,
                    blacklist_status, dropped_reason,
                    cb1_date, cb1_actual, cb1_status, cb2_date, cb2_actual, cb2_status,
                    cb3_date, cb3_actual, cb3_status,
                    appointment_date, appointment_through, appointment_status,
                    appointment_not_done_reason, appointment_calling_date,
                    resched_1_date, resched_1_status, resched_1_not_done_reason,
                    resched_1_calling_date, resched_2_date,
                    reentry_creation_date, reentry_creation_through, reentry_due_date, reentry_status,
                    actual_service_date, current_status, remarks,
                    prev_service_advisor, prev_service_technician, complaint_datetime,
                    customer_complaints, complaint_status,
                    advisor_calling_datetime, advisor_calling_status,
                    advisor_retry_1_datetime, advisor_retry_1_status,
                    advisor_retry_2_datetime, advisor_retry_2_status,
                    advisor_retry_3_datetime, advisor_retry_3_status,
                    advisor_action_taken, dissatisfied_reason, advisor_remarks,
                    extra_json,
                ),
            )
            cust_id = cur.lastrowid
            count += 1

        lookup["by_sheet_row"][sheet_row_index] = cust_id
        if reg_no:
            lookup["by_reg"][reg_no.lower()] = cust_id
        if frame_no:
            lookup["by_frame"][frame_no.lower()] = cust_id
        if customer_name:
            lookup["by_name"][customer_name.strip().lower()] = cust_id

    return count, lookup


def migrate_service_vehicles(conn, rows):
    if len(rows) <= 1:
        return 0, 0
    raw_header = rows[0]
    header = [h for h in raw_header if str(h).strip()] or raw_header[:14]
    extract, _ = build_row_accessor(header)
    inserted = 0
    skipped_pdi_or_dup = 0

    for rv in rows[1:]:
        if not any(str(c).strip() for c in rv):
            continue
        first_idx = next((i for i, c in enumerate(rv) if str(c).strip()), None)
        if first_idx is not None and first_idx >= max(1, len(header) - 1):
            rv = rv[first_idx : first_idx + len(header)]

        consumed = set()
        s_no = to_int_or_none(extract(rv, ["S.No", "SNo"], consumed))
        uploaded_at = extract(rv, ["Uploaded Date & Time", "Upload Date"], consumed)
        reg_no = clean_vehicle_id(extract(rv, ["Regn. No", "Registration No"], consumed))
        frame_no = clean_vehicle_id(extract(rv, ["Frame Number", "Frame No"], consumed))
        if reg_no and reg_no == frame_no:
            reg_no = ""

        model = extract(rv, ["Model", "Vehicle Model"], consumed)
        customer_name = extract(rv, ["Customer Name", "Name"], consumed)
        mobile = clean_mobile_str(extract(rv, ["Mobile Number", "Phone"], consumed))
        mobile_1 = clean_mobile_str(extract(rv, ["Mobile Number 1", "Mobile No 1"], consumed)) or mobile
        mobile_2 = clean_mobile_str(extract(rv, ["Mobile Number 2", "Mobile No 2"], consumed))
        branch = extract(rv, ["Branch"], consumed)
        jc_raw = extract(rv, ["Job Card Date", "Service Date"], consumed)
        jc_date = _norm_date_or_raw(jc_raw)
        raw_stype = extract(rv, ["Service Type", "Jc Type"], consumed)
        km = extract(rv, ["KM", "Odometer"], consumed).split(".")[0]
        source = extract(rv, ["Source", "Followup Source"], consumed)

        cls_info = classify_service_vehicle_entry(raw_stype)
        if cls_info is None:
            skipped_pdi_or_dup += 1
            continue

        veh_id = reg_no or frame_no or mobile_1 or mobile
        if not veh_id:
            skipped_pdi_or_dup += 1
            continue

        svc_label = cls_info["label"]
        svc_category = cls_info["category"]
        dedup_key = f"{veh_id}|{jc_date.lower()}|{svc_label.lower()}|{mobile}|{mobile_1}|{mobile_2}"
        extra_json = collect_extra_json(header, rv, consumed)

        cur = conn.execute(
            """
            INSERT OR IGNORE INTO service_vehicles (
                s_no, uploaded_at, reg_no, frame_no, model, customer_name,
                mobile, mobile_1, mobile_2, branch, job_card_date,
                service_type, service_category, km, source, dedup_key, extra_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                s_no, uploaded_at, reg_no, frame_no, model, customer_name,
                mobile, mobile_1, mobile_2, branch, jc_date,
                svc_label, svc_category, km, source, dedup_key, extra_json,
            ),
        )
        if cur.rowcount > 0:
            inserted += 1
        else:
            skipped_pdi_or_dup += 1

    return inserted, skipped_pdi_or_dup


def migrate_pickup_drop(conn, rows, cust_lookup):
    if len(rows) <= 1:
        return 0
    header = rows[0]
    extract, _ = build_row_accessor(header)
    count = 0

    for r_idx in range(1, len(rows)):
        rv = rows[r_idx]
        if not any(str(c).strip() for c in rv):
            continue
        sheet_row_index = r_idx + 1
        consumed = set()

        created_at = extract(rv, ["Created Date & Time", "Entry Date", "Created Date"], consumed)
        reg_no = clean_vehicle_id(extract(rv, ["Regn. No", "Registration No"], consumed))
        frame_no = clean_vehicle_id(extract(rv, ["Frame Number", "Frame No"], consumed))
        model = extract(rv, ["Model"], consumed)
        customer_name = extract(rv, ["Customer Name"], consumed)
        address = extract(rv, ["Address"], consumed)
        landmark = extract(rv, ["Near By Land Mark", "Landmark"], consumed)
        mobile_1 = clean_mobile_str(extract(rv, ["Mobile Number 1", "Mobile 1", "Mobile Number"], consumed))
        mobile_2 = clean_mobile_str(extract(rv, ["Mobile Number 2", "Mobile 2"], consumed))
        mobile_3 = clean_mobile_str(extract(rv, ["Mobile Number 3", "Mobile 3"], consumed))
        source = extract(rv, ["Request Create Through", "Source"], consumed)
        branch = extract(rv, ["Branch", "Allocated Branch"], consumed)
        vehicle_condition = extract(rv, ["Vehicle Condition"], consumed, default="Running Condition")
        type_of_request = extract(rv, ["Type Of Request"], consumed, default="Pickup & Drop")
        pickup_location = extract(rv, ["Pickup Location"], consumed)
        dropping_location = extract(rv, ["Dropping Location"], consumed)
        pickup_req_time = extract(rv, ["Pickup Requested Time", "Pickup Request Date & Time", "Pickup Date & Time"], consumed)
        drop_req_time = extract(rv, ["Dropping Requested Time", "Dropping Request Date & Time", "Drop Date & Time"], consumed)
        pickup_commitment_time = extract(rv, ["Pickup Commitment Time", "Pickup Commitment Date & Time"], consumed)
        drop_commitment_time = extract(rv, ["Dropping Commitment Time", "Dropping Commitment Date & Time"], consumed)
        pickup_status = extract(rv, ["Pickup Status"], consumed, default="Pending")
        drop_status = extract(rv, ["Dropping Status"], consumed, default="Pending")
        allocated_technician = extract(rv, ["Allocated Technician", "Allocated Person"], consumed)
        allow_revised = extract(rv, ["Allow Revised Pickup & Drop"], consumed, default="Yes")

        pickup_km = to_float(extract(rv, ["Pickup KM"], consumed), 0.0)
        drop_km = to_float(extract(rv, ["Drop KM"], consumed), 0.0)
        pickup_charge = to_float(extract(rv, ["Pickup Charge"], consumed), 0.0)
        drop_charge = to_float(extract(rv, ["Drop Charge"], consumed), 0.0)
        total_pd_charge = to_float(extract(rv, ["Total PD Charge"], consumed), 0.0)
        revised_charge = extract(rv, ["Revised Charge"], consumed)
        booking_confirmation_status = extract(rv, ["Booking Confirmation Status"], consumed, default="Pending")

        pickup_otp = extract(rv, ["Pickup OTP"], consumed)
        drop_otp = extract(rv, ["Dropping OTP"], consumed)
        pickup_otp_status = extract(rv, ["Pickup OTP Status"], consumed)
        drop_otp_status = extract(rv, ["Dropping OTP Status"], consumed)
        pickup_verified_time = extract(rv, ["Pickup Verified Time"], consumed)
        actual_pickup_time = extract(rv, ["Actual Pickup Time"], consumed)
        actual_drop_time = extract(rv, ["Actual Dropping Time"], consumed)

        allocated_advisor = extract(rv, ["Allocated Advisor", "Assigned Advisor"], consumed)
        advisor_assigned_status = extract(rv, ["Advisor Assigned Status"], consumed)
        advisor_assigned_time = extract(rv, ["Advisor Assigned Time"], consumed)

        resched_1_pickup_date = extract(rv, ["1st Reschedule Pickup Date"], consumed)
        resched_1_pickup_commitment = extract(rv, ["1st Reschedule Pickup Commitment Date"], consumed)
        resched_1_pickup_status = extract(rv, ["1st Reschedule Pickup Status"], consumed)
        resched_2_pickup_date = extract(rv, ["2nd Reschedule Pickup Date"], consumed)
        resched_2_pickup_commitment = extract(rv, ["2nd Reschedule Pickup Commitment Date"], consumed)
        resched_2_pickup_status = extract(rv, ["2nd Reschedule Pickup Status"], consumed)

        revised_created_through = extract(rv, ["Revised Request Created Through"], consumed)
        revised_request_type = extract(rv, ["Revised Request Type"], consumed)
        revised_created_time = extract(rv, ["Revised Request Created Time", "Revised Pickup Entry Date"], consumed)
        revised_pickup_req_date = extract(rv, ["Revised Pickup Request Date"], consumed)
        revised_pickup_commitment_date = extract(rv, ["Revised Pickup Commitment Date", "Revised Pickup Commitment Date & Time"], consumed)
        revised_pickup_status = extract(rv, ["Revised Pickup Status"], consumed)

        extra_json = collect_extra_json(header, rv, consumed)

        cust_id = None
        if reg_no:
            cust_id = cust_lookup["by_reg"].get(reg_no.lower()) or cust_lookup["by_frame"].get(reg_no.lower())
        if not cust_id and frame_no:
            cust_id = cust_lookup["by_frame"].get(frame_no.lower()) or cust_lookup["by_reg"].get(frame_no.lower())
        if not cust_id and customer_name:
            cust_id = cust_lookup["by_name"].get(customer_name.strip().lower())

        existing = conn.execute(
            "SELECT id FROM pickup_drop WHERE sheet_row_index = ?",
            (sheet_row_index,),
        ).fetchone()
        if existing:
            continue

        conn.execute(
            """
            INSERT INTO pickup_drop (
                customer_id, sheet_row_index, created_at, reg_no, frame_no, model, customer_name,
                address, landmark, mobile_1, mobile_2, mobile_3, source, branch,
                vehicle_condition, type_of_request, pickup_location, dropping_location,
                pickup_req_time, drop_req_time, pickup_commitment_time, drop_commitment_time,
                pickup_status, drop_status, allocated_technician, allow_revised,
                pickup_km, drop_km, pickup_charge, drop_charge, total_pd_charge, revised_charge,
                booking_confirmation_status, pickup_otp, drop_otp, pickup_otp_status, drop_otp_status,
                pickup_verified_time, actual_pickup_time, actual_drop_time,
                allocated_advisor, advisor_assigned_status, advisor_assigned_time,
                resched_1_pickup_date, resched_1_pickup_commitment, resched_1_pickup_status,
                resched_2_pickup_date, resched_2_pickup_commitment, resched_2_pickup_status,
                revised_created_through, revised_request_type, revised_created_time,
                revised_pickup_req_date, revised_pickup_commitment_date, revised_pickup_status,
                extra_json
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                cust_id, sheet_row_index, created_at, reg_no, frame_no, model, customer_name,
                address, landmark, mobile_1, mobile_2, mobile_3, source, branch,
                vehicle_condition, type_of_request, pickup_location, dropping_location,
                pickup_req_time, drop_req_time, pickup_commitment_time, drop_commitment_time,
                pickup_status, drop_status, allocated_technician, allow_revised,
                pickup_km, drop_km, pickup_charge, drop_charge, total_pd_charge, revised_charge,
                booking_confirmation_status, pickup_otp, drop_otp, pickup_otp_status, drop_otp_status,
                pickup_verified_time, actual_pickup_time, actual_drop_time,
                allocated_advisor, advisor_assigned_status, advisor_assigned_time,
                resched_1_pickup_date, resched_1_pickup_commitment, resched_1_pickup_status,
                resched_2_pickup_date, resched_2_pickup_commitment, resched_2_pickup_status,
                revised_created_through, revised_request_type, revised_created_time,
                revised_pickup_req_date, revised_pickup_commitment_date, revised_pickup_status,
                extra_json,
            ),
        )
        count += 1
    return count


def reset_all_tables(conn):
    for tbl in [
        "pickup_drop",
        "service_vehicles",
        "customers",
        "allocation_selections",
        "pd_charge_slabs",
        "technicians",
        "advisors",
        "cces",
        "uploaders",
        "admins",
        "super_admin",
    ]:
        conn.execute(f"DELETE FROM {tbl}")


def run_migration(reset=False):
    init_db()
    print(f"Target SQLite DB: {DB_PATH}")
    sh = get_spreadsheet()

    sheet_names = [
        "Super_Admin_Details",
        "Admin_Master",
        "Uploader_Master",
        "CCE_List",
        "Advisor_List",
        "Technician_List",
        "PD_Charge_Master",
        "Allocation_Selection_List",
        "Customer_List",
        "Service_Vehicles",
        "Pickup_Drop_List",
    ]
    sheet_data = {name: read_sheet_values_safe(sh, name) for name in sheet_names}

    stats = {}
    with db_session() as conn:
        if reset:
            print("[RESET] Clearing existing SQLite tables before re-importing...")
            reset_all_tables(conn)

        stats["super_admin"] = migrate_super_admin(conn, sheet_data["Super_Admin_Details"])
        stats["admins"] = migrate_staff_table(conn, sheet_data["Admin_Master"], "admins", ["Admin Name", "Name"])
        stats["uploaders"] = migrate_staff_table(conn, sheet_data["Uploader_Master"], "uploaders", ["Uploader Name", "Name"])
        stats["cces"] = migrate_staff_table(conn, sheet_data["CCE_List"], "cces", ["CCE Name", "Name"], has_branch=True, has_followup_type=True)
        stats["advisors"] = migrate_staff_table(conn, sheet_data["Advisor_List"], "advisors", ["Advisor Name", "Name"], has_branch=True, has_status=True)
        stats["technicians"] = migrate_staff_table(conn, sheet_data["Technician_List"], "technicians", ["Technician Name", "Name"], has_branch=True, has_designation=True, has_status=True)
        stats["pd_charge_slabs"] = migrate_pd_charge_slabs(conn, sheet_data["PD_Charge_Master"])
        stats["allocation_selections"] = migrate_allocation_selections(conn, sheet_data["Allocation_Selection_List"])

        cust_count, cust_lookup = migrate_customers(conn, sheet_data["Customer_List"])
        stats["customers"] = cust_count

        sv_added, sv_skipped = migrate_service_vehicles(conn, sheet_data["Service_Vehicles"])
        stats["service_vehicles_added"] = sv_added
        stats["service_vehicles_skipped_pdi_or_dup"] = sv_skipped

        stats["pickup_drop"] = migrate_pickup_drop(conn, sheet_data["Pickup_Drop_List"], cust_lookup)

        log_sync_event(
            conn,
            action_type="google_sheets_migration",
            summary="Migrated data from Google Sheets to SQLite",
            status="success",
            details=stats,
        )

    print("\n=== Migration Summary ===")
    for k, v in stats.items():
        print(f"  {k}: {v}")
    print(f"Completed at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migrate TVS Followup data from Google Sheets to SQLite.")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Clear existing SQLite tables before migrating from Google Sheets.",
    )
    args = parser.parse_args()
    run_migration(reset=args.reset)
