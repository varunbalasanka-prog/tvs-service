import csv
import difflib
import io
import json
import os
import uuid

from paths import writable_dir
import re
from datetime import datetime, timedelta

import pandas as pd
from flask import Blueprint, Response, jsonify, request
from werkzeug.utils import secure_filename

from db import (
    PSF_COMPLAINT_CUTOFF_DATE,
    get_psf_cutoff_date,
    SERVICE_HOLD_WINDOW_DAYS,
    apply_dms_wrong_number_auto_heal,
    build_sv_latest_date_map,
    classify_blacklist_reason,
    classify_service_vehicle_entry,
    clean_mobile_str,
    clean_vehicle_id,
    cleanup_duplicate_customers,
    db_session,
    format_date_iso,
    format_exact_service_type,
    get_service_category,
    has_followup_started,
    init_db,
    invalidate_sv_caches,
    is_blocked_customer_dict,
    is_on_or_after_psf_cutoff,
    log_followup_transition,
    log_sync_event,
    normalize_branch_label,
    normalize_header_key,
    parse_date_obj,
    pick_matching_cces,
    refresh_amc_usage_and_sync_customers,
    repair_corrupted_not_started_statuses,
    resolve_amc_entitled_services,
    resolve_branch_by_jc_or_staff,
    resolve_staff_branch,
    restore_active_stage_from_fields,
    sync_existing_90d_holds,
)
from service_schedule import (
    classify_branch_by_address,
    compute_vehicle_service_plan,
    normalize_model_family,
)

upload_bp = Blueprint("upload_bp", __name__)
UPLOAD_FOLDER = writable_dir("uploads")


def _unique_upload_path(original_name):
    """Per-request unique temp path, so concurrent uploads never overwrite or delete each other's files.
    secure_filename() strips non-ASCII (e.g. Tamil) names to '', so keep only the extension in that case."""
    safe = secure_filename(original_name or "")
    if not safe:
        safe = "upload" + os.path.splitext(str(original_name or ""))[1][:10]
    return os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}_{safe}")

SERVICE_WINDOW_DAYS = 90
RETURN_WINDOW_DAYS = 30
THREE_MONTHS_SOURCE_LABEL = "3 Months Completed"
THIRTY_DAYS_RETURN_SOURCE_LABEL = "30D Not Follow-up Return"

HEADER_HINTS = [
    "regn", "reg no", "registration", "frame", "chassis", "chasis",
    "customer name", "customer", "mobile", "phone", "mob",
    "jc date", "job card date", "service date", "due date", "sale date",
    "jc type", "service type", "model", "branch", "km", "kms", "source",
]

CLOSED_OR_DONE_STATUS_TOKENS = (
    "service done",
    "service skipped",
    "dropped",
    "cancel",
    "blacklisted",
    "vehicle sold",
)


def is_cancelled_status(raw_status):
    return "cancel" in str(raw_status or "").strip().lower()


def clean_source_name(filename_str, excel_source_val=""):
    derived_source = re.sub(r"\.(xlsx|xls|csv)$", "", str(filename_str or ""), flags=re.IGNORECASE)
    derived_source = re.sub(r"^\d+[-_]?", "", derived_source)
    derived_source = derived_source.replace("_", " ").replace("-", " ")
    derived_source = re.sub(
        r"(customer'?s?\s*thumb|thumb|customers?\s*dump|service\s*vehicle|vehicle\s*upload)",
        "",
        derived_source,
        flags=re.IGNORECASE,
    )
    derived_source = " ".join(derived_source.split()).title()

    if excel_source_val and str(excel_source_val).strip().lower() not in {"nan", "nat", "none"}:
        clean_exc_src = re.sub(
            r"(customer'?s?\s*thumb|thumb|customers?\s*dump)",
            "",
            str(excel_source_val).strip(),
            flags=re.IGNORECASE,
        )
        cleaned = " ".join(clean_exc_src.split()).title()
        if cleaned:
            return cleaned
    return derived_source or "Service Follow-up"


def parse_free_ordinal(raw_val):
    s = re.sub(r"\s+", " ", str(raw_val or "").strip().lower())
    if re.search(r"\b(1st|first)\b", s):
        return 1
    if re.search(r"\b(2nd|second)\b", s):
        return 2
    if re.search(r"\b(3rd|third)\b", s):
        return 3
    if re.search(r"\b(4th|fourth)\b", s):
        return 4
    if re.search(r"\b(5th|fifth)\b", s):
        return 5
    return 0


def _score_header_row(row_vals):
    non_empty = [v for v in row_vals if v and v.lower() not in {"nan", "nat", "none"}]
    if len(non_empty) < 2:
        return -1
    score = 0
    for cell_txt in non_empty:
        c_clean = re.sub(r"[^a-z0-9]+", " ", cell_txt.lower()).strip()
        for hint in HEADER_HINTS:
            if hint in c_clean:
                score += 2
                break
        else:
            if re.search(r"[a-zA-Z]{2,}", cell_txt) and not re.match(r"^\d+([.,]\d+)?$", cell_txt):
                score += 1
    return score


def _apply_dynamic_header(raw_df, max_scan_rows=20):
    if raw_df is None or raw_df.empty:
        return pd.DataFrame()

    best_row_idx = 0
    best_score = -1
    scan_limit = min(len(raw_df), max_scan_rows)

    for r_idx in range(scan_limit):
        row_vals = [str(v if pd.notna(v) else "").strip() for v in raw_df.iloc[r_idx].tolist()]
        score = _score_header_row(row_vals)
        if score > best_score:
            best_score = score
            best_row_idx = r_idx

    raw_headers = raw_df.iloc[best_row_idx].tolist()
    clean_cols = []
    seen_cols = {}
    for col_i, h_val in enumerate(raw_headers):
        h_str = str(h_val if pd.notna(h_val) else "").strip()
        if not h_str or h_str.lower() in {"nan", "nat", "none"}:
            h_str = f"Col_{col_i}"
        count = seen_cols.get(h_str, 0) + 1
        seen_cols[h_str] = count
        clean_cols.append(h_str if count == 1 else f"{h_str}_{count}")

    data_df = raw_df.iloc[best_row_idx + 1:].copy()
    data_df.columns = clean_cols
    data_df = data_df.dropna(how="all").reset_index(drop=True)
    return data_df


def _parse_spreadsheetml_xml(file_path, max_scan_rows=20):
    """Parse Excel 2003 XML SpreadsheetML (<Workbook><Worksheet><Table><Row><Cell><Data>)."""
    try:
        import defusedxml.ElementTree as ET  # safe against entity-expansion attacks
    except ImportError:
        import xml.etree.ElementTree as ET
    tree = ET.parse(file_path)
    root = tree.getroot()
    rows_data = []
    for elem in root.iter():
        if elem.tag.endswith("}Row") or elem.tag == "Row":
            row_vals = []
            col_idx = 0
            for cell in elem:
                if not (cell.tag.endswith("}Cell") or cell.tag == "Cell"):
                    continue
                idx_attr = None
                for k, v in cell.attrib.items():
                    if k.endswith("}Index") or k == "Index":
                        idx_attr = int(v)
                        break
                if idx_attr is not None:
                    while col_idx < idx_attr - 1:
                        row_vals.append("")
                        col_idx += 1
                val = ""
                for child in cell:
                    if child.tag.endswith("}Data") or child.tag == "Data":
                        val = "".join(child.itertext()).strip()
                        break
                row_vals.append(val)
                col_idx += 1
            if any(row_vals):
                rows_data.append(row_vals)
    if not rows_data:
        return pd.DataFrame()
    max_cols = max(len(r) for r in rows_data)
    padded = [r + [""] * (max_cols - len(r)) for r in rows_data]
    return _apply_dynamic_header(pd.DataFrame(padded), max_scan_rows=max_scan_rows)


def read_excel_dynamic_header(file_path, max_scan_rows=20):
    """
    Universal spreadsheet reader supporting .xlsx, .xls, .xlsm, .xlsb, .csv, .tsv,
    XML SpreadsheetML, HTML tables, and extensionless/misnamed DMS exports
    without requiring manual 'Save As'.
    """
    ext = os.path.splitext(file_path)[1].lower()
    with open(file_path, "rb") as f_hdr:
        head_bytes = f_hdr.read(1024)
    head_low = head_bytes.lstrip().lower()

    def _try_excel_engine(eng):
        with pd.ExcelFile(file_path, engine=eng) as xls:
            for s_name in xls.sheet_names:
                raw_df = pd.read_excel(xls, sheet_name=s_name, header=None)
                if raw_df is not None and not raw_df.empty and raw_df.shape[1] >= 2:
                    parsed = _apply_dynamic_header(raw_df, max_scan_rows=max_scan_rows)
                    if not parsed.empty:
                        return parsed
        return pd.DataFrame()

    def _try_delimited():
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin1", "utf-16"):
            try:
                with open(file_path, "r", encoding=enc, errors="strict") as f_txt:
                    text = f_txt.read()
            except Exception:
                continue
            for sep in ("\t", ",", ";", "|"):
                try:
                    rows_raw = [r for r in csv.reader(io.StringIO(text), delimiter=sep) if any(str(c).strip() for c in r)]
                    if not rows_raw:
                        continue
                    max_c = max(len(r) for r in rows_raw)
                    if max_c < 3:
                        continue
                    padded = [r + [""] * (max_c - len(r)) for r in rows_raw]
                    parsed = _apply_dynamic_header(pd.DataFrame(padded), max_scan_rows=max_scan_rows)
                    if not parsed.empty:
                        return parsed
                except Exception:
                    continue
        return pd.DataFrame()

    def _try_html():
        try:
            tables = pd.read_html(file_path, flavor="lxml")
            for tbl in tables:
                if tbl is not None and not tbl.empty and tbl.shape[1] >= 3:
                    all_rows = [list(tbl.columns)] + tbl.astype(str).values.tolist()
                    parsed = _apply_dynamic_header(pd.DataFrame(all_rows), max_scan_rows=max_scan_rows)
                    if not parsed.empty:
                        return parsed
        except Exception:
            pass
        return pd.DataFrame()

    # 1. Explicit CSV / TSV fast path
    if ext in {".csv", ".tsv"}:
        df_res = _try_delimited()
        if not df_res.empty:
            return df_res

    # 2. Content-sniffed HTML / XML SpreadsheetML (often saved as .xls by DMS)
    if head_low.startswith(b"<html") or head_low.startswith(b"<!doctype") or b"<table" in head_low:
        df_res = _try_html()
        if not df_res.empty:
            return df_res

    if head_low.startswith(b"<?xml") or b"<workbook" in head_low:
        try:
            df_res = _parse_spreadsheetml_xml(file_path, max_scan_rows=max_scan_rows)
            if not df_res.empty:
                return df_res
        except Exception:
            pass

    # 3. Try Excel binary/zip engines based on signature & extension
    engines = []
    if ext == ".xlsb":
        engines = ["pyxlsb", "openpyxl", "xlrd"]
    elif head_bytes.startswith(b"PK\x03\x04"):
        engines = ["openpyxl", "pyxlsb", "xlrd"]
    elif head_bytes.startswith(b"\xd0\xcf\x11\xe0"):
        engines = ["xlrd", "openpyxl", "pyxlsb"]
    else:
        engines = ["openpyxl", "xlrd", "pyxlsb"]

    for eng in engines:
        try:
            df_res = _try_excel_engine(eng)
            if not df_res.empty:
                return df_res
        except Exception:
            continue

    # 4. Final fallbacks: HTML -> XML -> Delimited (CSV/TSV)
    df_res = _try_html()
    if not df_res.empty:
        return df_res
    try:
        df_res = _parse_spreadsheetml_xml(file_path, max_scan_rows=max_scan_rows)
        if not df_res.empty:
            return df_res
    except Exception:
        pass
    df_res = _try_delimited()
    if not df_res.empty:
        return df_res

    raise ValueError(f"Unsupported or unreadable spreadsheet format: {os.path.basename(file_path)}")


def _find_df_col(df, possible_names):
    for p in possible_names:
        clean_p = re.sub(r"[^a-z0-9]+", " ", str(p).strip().lower()).strip()
        for col in df.columns:
            clean_col = re.sub(r"[^a-z0-9]+", " ", str(col).strip().lower()).strip()
            if clean_p and clean_col == clean_p:
                return col
    for p in possible_names:
        clean_p = re.sub(r"[^a-z0-9]+", " ", str(p).strip().lower()).strip()
        for col in df.columns:
            clean_col = re.sub(r"[^a-z0-9]+", " ", str(col).strip().lower()).strip()
            if clean_p and clean_p in clean_col:
                return col
    return None


def _find_reg_col(df):
    for col in df.columns:
        clean = re.sub(r"[^a-z0-9]+", "", str(col).strip().lower())
        if clean.startswith("reg") and "date" not in clean and "branch" not in clean:
            return col
    return None


def _find_frame_col(df):
    for col in df.columns:
        clean = re.sub(r"[^a-z0-9]+", "", str(col).strip().lower())
        if "frame" in clean or "chassis" in clean or "chasis" in clean:
            return col
    return None


def _is_blank(val):
    s = str(val or "").strip().lower()
    return s in {"", "nan", "nat", "none", "n/a", "0"}


def _has_appointment_created(cust_row):
    for col in ("appointment_date", "appointment_through", "reentry_due_date", "resched_1_date"):
        val = str(cust_row[col] or "").strip()
        if val and val.lower() not in {"-", "nan", "nat", "none", "n/a", "null", "no", "0"}:
            return True
    return False


def _load_cce_list(conn):
    rows = conn.execute(
        "SELECT name, branch, followup_type, COALESCE(NULLIF(official_mobile, ''), mobile) AS mobile FROM cces WHERE COALESCE(is_left, 0) = 0 ORDER BY id ASC"
    ).fetchall()
    return [
        {
            "name": str(r["name"] or "").strip(),
            "branch": str(r["branch"] or "").strip(),
            "type": str(r["followup_type"] or "").strip(),
            "mobile": str(r["mobile"] or "").strip(),
        }
        for r in rows
        if str(r["name"] or "").strip()
    ]


def _build_latest_service_branch_map(conn, target_keys=None):
    """Map normalized reg_no / frame_no -> true resolved branch of the vehicle's latest (MAX date) non-PDI service."""
    cols = "reg_no, frame_no, jc_no, job_card_date, advisor_name, resolved_branch, branch, is_pdi, jc_status"
    if target_keys is not None:
        norm_keys = sorted({str(k).strip().lower() for k in target_keys if str(k).strip()})
        if not norm_keys:
            return {}
        rows = []
        for idx_k in range(0, len(norm_keys), 250):
            chunk = norm_keys[idx_k:idx_k + 250]
            ph = ",".join("?" for _ in chunk)
            rows.extend(
                conn.execute(
                    f"""
                    SELECT {cols}
                    FROM service_vehicles
                    WHERE COALESCE(is_pdi, 0) = 0
                      AND (REPLACE(LOWER(COALESCE(reg_no, '')), ' ', '') IN ({ph})
                           OR REPLACE(LOWER(COALESCE(frame_no, '')), ' ', '') IN ({ph}))
                    ORDER BY job_card_date DESC, id DESC
                    """,
                    chunk + chunk,
                ).fetchall()
            )
    else:
        rows = conn.execute(
            f"""
            SELECT {cols}
            FROM service_vehicles
            WHERE COALESCE(is_pdi, 0) = 0
            ORDER BY job_card_date DESC, id DESC
            """
        ).fetchall()
    br_map = {}
    for rv in rows:
        if "cancel" in str(rv["jc_status"] or "").lower():
            continue
        jc_iso = format_date_iso(parse_date_obj(rv["job_card_date"])) or str(rv["job_card_date"] or "").strip()
        eff_br = resolve_branch_by_jc_or_staff(
            conn, rv["jc_no"], "advisor", rv["advisor_name"], jc_iso,
            fallback_branch=rv["resolved_branch"] or rv["branch"] or "",
        )
        eff_br = normalize_branch_label(eff_br)
        if not eff_br:
            continue
        for k in (clean_vehicle_id(rv["reg_no"]).lower(), clean_vehicle_id(rv["frame_no"]).lower()):
            if k and k not in br_map:
                br_map[k] = eff_br
    return br_map


def backfill_latest_service_branch_and_reroute_unstarted(conn, target_keys=None):
    """
    After historical S605/S604 uploads:
    1. Re-resolve service_vehicles.resolved_branch using Advisor tenure on job_card_date.
    2. For NOT-STARTED customers (no follow-up call activity), update branch to their latest
       service branch and re-route cce_name if currently assigned to a different branch's CCE.
       Already-started follow-up rows are untouched.
    When `target_keys` is provided, scopes both scans/updates strictly to those vehicles.
    """
    norm_keys = sorted({str(k).strip().lower() for k in target_keys if str(k).strip()}) if target_keys is not None else None
    if norm_keys is not None and not norm_keys:
        return {"sv_branch_synced": 0, "unstarted_rerouted": 0}

    sv_cols = "id, reg_no, frame_no, jc_no, job_card_date, veh_in_time, advisor_name, branch, resolved_branch, is_pdi, jc_status"
    if norm_keys is not None:
        sv_rows = []
        for idx_k in range(0, len(norm_keys), 250):
            chunk = norm_keys[idx_k:idx_k + 250]
            ph = ",".join("?" for _ in chunk)
            sv_rows.extend(
                conn.execute(
                    f"""
                    SELECT {sv_cols} FROM service_vehicles
                    WHERE REPLACE(REPLACE(LOWER(COALESCE(reg_no, '')), ' ', ''), '-', '') IN ({ph})
                       OR REPLACE(REPLACE(LOWER(COALESCE(frame_no, '')), ' ', ''), '-', '') IN ({ph})
                    ORDER BY job_card_date DESC, id DESC
                    """,
                    chunk + chunk,
                ).fetchall()
            )
    else:
        sv_rows = conn.execute(
            f"SELECT {sv_cols} FROM service_vehicles ORDER BY job_card_date DESC, id DESC"
        ).fetchall()

    sv_upd_params = []
    latest_br_map = {}
    for sr in sv_rows:
        adv_s = str(sr["advisor_name"] or "").strip()
        jcn_s = str(sr["jc_no"] or "").strip()
        jc_iso = format_date_iso(parse_date_obj(sr["job_card_date"])) or str(sr["job_card_date"] or "").strip()
        dt_ref = format_date_iso(parse_date_obj(sr["veh_in_time"])) or jc_iso
        cur_res_br = str(sr["resolved_branch"] or "")
        new_br = cur_res_br
        if adv_s or jcn_s:
            cand_br = resolve_branch_by_jc_or_staff(conn, sr["jc_no"], "advisor", sr["advisor_name"], dt_ref, fallback_branch=sr["branch"])
            if cand_br and cand_br != cur_res_br:
                sv_upd_params.append((cand_br, sr["id"]))
                new_br = cand_br
        if not int(sr["is_pdi"] or 0) and "cancel" not in str(sr["jc_status"] or "").lower():
            eff_br = normalize_branch_label(
                resolve_branch_by_jc_or_staff(
                    conn, sr["jc_no"], "advisor", sr["advisor_name"], jc_iso,
                    fallback_branch=new_br or sr["branch"] or "",
                )
            )
            if eff_br:
                for k in (clean_vehicle_id(sr["reg_no"]).lower(), clean_vehicle_id(sr["frame_no"]).lower()):
                    if k and k not in latest_br_map:
                        latest_br_map[k] = eff_br

    if sv_upd_params:
        conn.executemany("UPDATE service_vehicles SET resolved_branch = ? WHERE id = ?", sv_upd_params)

    cce_list = _load_cce_list(conn)
    cce_branch_lookup = {c["name"].strip().lower(): normalize_branch_label(c["branch"]) for c in cce_list}

    c_cols = """
        id, reg_no, frame_no, branch, address, source, cce_name, cce_mobile, service_type,
        current_status, contacted_status, f1_date, f1_status, f2_actual, f2_status, f3_actual, f3_status,
        cb1_actual, cb1_status, cb2_actual, cb2_status, cb3_actual, cb3_status,
        appointment_date, appointment_through, resched_1_date, resched_2_date, reentry_due_date
    """
    if norm_keys is not None:
        cust_rows = []
        for idx_k in range(0, len(norm_keys), 250):
            chunk = norm_keys[idx_k:idx_k + 250]
            ph = ",".join("?" for _ in chunk)
            cust_rows.extend(
                conn.execute(
                    f"""
                    SELECT {c_cols} FROM customers
                    WHERE LOWER(TRIM(COALESCE(current_status, ''))) IN ('', 'pending', 'not started', 'follow-up not started')
                      AND (REPLACE(LOWER(COALESCE(reg_no, '')), ' ', '') IN ({ph})
                           OR REPLACE(LOWER(COALESCE(frame_no, '')), ' ', '') IN ({ph}))
                    ORDER BY id ASC
                    """,
                    chunk + chunk,
                ).fetchall()
            )
    else:
        cust_rows = conn.execute(
            f"""
            SELECT {c_cols} FROM customers
            WHERE LOWER(TRIM(COALESCE(current_status, ''))) IN ('', 'pending', 'not started', 'follow-up not started')
            ORDER BY id ASC
            """
        ).fetchall()

    cust_upd_params = []
    rr_idx = 0
    from db import DEFAULT_DEALER_CODE, get_active_dealer_code, get_dealer_branding
    _rec_dc = get_active_dealer_code()
    if _rec_dc != DEFAULT_DEALER_CODE:
        _rec_brand = get_dealer_branding(conn)
        _rec_def_br = ((_rec_brand.get("effective_branches") or [{}])[0].get("name")) or _rec_brand.get("location_name") or _rec_dc
        if not _rec_brand.get("has_branches") and _rec_def_br:
            conn.execute(
                "UPDATE customers SET branch = ? WHERE TRIM(COALESCE(branch, '')) = ''",
                (_rec_def_br,),
            )
        return 0
    for cr in cust_rows:
        if has_followup_started(cr):
            continue
        rk = clean_vehicle_id(cr["reg_no"]).lower()
        fk = clean_vehicle_id(cr["frame_no"]).lower()
        sv_br = latest_br_map.get(rk) or latest_br_map.get(fk)
        raw_br_norm = normalize_branch_label(cr["branch"])
        if raw_br_norm not in ("Rathinam Nagar", "Palanichettipatti"):
            raw_br_norm = ""
        src_low = str(cr["source"] or "").strip().lower()
        if sv_br:
            inferred_br = sv_br
        elif "v301" in src_low:
            inferred_br = classify_branch_by_address(cr["address"] or "")
        elif raw_br_norm:
            inferred_br = raw_br_norm
        else:
            inferred_br = classify_branch_by_address(cr["address"] or "") if str(cr["address"] or "").strip() else "Rathinam Nagar"
        cur_cce = str(cr["cce_name"] or "").strip()
        cur_cce_br = cce_branch_lookup.get(cur_cce.lower(), "")
        if cur_cce_br == inferred_br and normalize_branch_label(cr["branch"]) == inferred_br:
            continue
        new_cce, new_mob = cur_cce, str(cr["cce_mobile"] or "")
        if cce_list and (not cur_cce or cur_cce.lower() == "unassigned" or (cur_cce_br and cur_cce_br.lower() != inferred_br.lower()) or not cur_cce_br):
            new_cce, new_mob = _pick_cce_for_type(cce_list, cr["service_type"] or "Paid Service", rr_idx, branch=inferred_br)
            rr_idx += 1
        cust_upd_params.append((inferred_br, new_cce, new_mob, cr["id"]))

    if cust_upd_params:
        conn.executemany("UPDATE customers SET branch = ?, cce_name = ?, cce_mobile = ? WHERE id = ?", cust_upd_params)
    return {"sv_branch_synced": len(sv_upd_params), "unstarted_rerouted": len(cust_upd_params)}


def _pick_cce_for_type(cce_list, service_type, index_counter, branch=""):
    if not cce_list:
        return "Unassigned", ""
    matching = pick_matching_cces(cce_list, service_type, branch=branch) or list(cce_list)
    if not matching:
        return "Unassigned", ""
    chosen = matching[index_counter % len(matching)]
    return chosen["name"], chosen["mobile"]


def _pick_cce_excluding_recent(conn, cce_list, service_type, index_counter, reg_no="", frame_no="", ref_date=None, branch="", preloaded_rows=None):
    """
    Pick an eligible CCE for `service_type` (and `branch` when specified), avoiding repeating
    the exact same CCE who already received/alerted this vehicle within the last 135 days.
    """
    if not cce_list:
        return "Unassigned", ""
    matching = pick_matching_cces(cce_list, service_type, branch=branch)
    today_d = ref_date or datetime.now().date()
    rk = clean_vehicle_id(reg_no)
    fk = clean_vehicle_id(frame_no)
    recent_cces = set()
    if rk or fk:
        if preloaded_rows is not None:
            rows = preloaded_rows
        else:
            rows = conn.execute(
                """
                SELECT cce_name, prior_alert_cce, actual_service_date, last_service_date, uploaded_at
                FROM customers
                WHERE (TRIM(?) != '' AND UPPER(REPLACE(COALESCE(reg_no, ''), ' ', '')) = ?)
                   OR (TRIM(?) != '' AND UPPER(REPLACE(COALESCE(frame_no, ''), ' ', '')) = ?)
                """,
                (rk, rk, fk, fk),
            ).fetchall()
        for r in rows:
            ref_dt = parse_date_obj(r.get("actual_service_date") if isinstance(r, dict) else r["actual_service_date"]) or parse_date_obj(r.get("last_service_date") if isinstance(r, dict) else r["last_service_date"]) or parse_date_obj(r.get("uploaded_at") if isinstance(r, dict) else r["uploaded_at"])
            if ref_dt and 0 <= (today_d - ref_dt).days <= 135:
                for col_v in ((r.get("cce_name") if isinstance(r, dict) else r["cce_name"]), (r.get("prior_alert_cce") if isinstance(r, dict) else r["prior_alert_cce"])):
                    nm = str(col_v or "").strip().lower()
                    if nm and nm not in {"unassigned", "deferred (within 90d)"}:
                        recent_cces.add(nm)
    filtered = [c for c in matching if c["name"].strip().lower() not in recent_cces]
    pool = filtered if filtered else (matching or list(cce_list))
    if not pool:
        return "Unassigned", ""
    chosen = pool[index_counter % len(pool)]
    return chosen["name"], chosen["mobile"]


def promote_due_90d_customers(conn=None, skip_repair=False):
    """
    Promote rows in `Deferred - Within 90 Days` whose effective Last Service Date / Local Service Date
    and `deferred_until` have completed the required hold window (180d for EV, 90d for ICE) into a fresh
    follow-up cycle, while NEVER wiping existing Follow-up/Call Back/Appointment history or stealing CCE ownership.
    Runs `repair_corrupted_not_started_statuses` unless `skip_repair=True`.
    """
    def _run(c):
        if not skip_repair:
            repair_corrupted_not_started_statuses(c)
        today = datetime.now().date()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cce_list = _load_cce_list(c)
        cce_type_by_name = {cc["name"].strip().lower(): cc["type"].strip().lower() for cc in cce_list}
        sv_latest = build_sv_latest_date_map(c)
        rows = c.execute(
            """
            SELECT id, reg_no, frame_no, model, service_type, service_due_date, last_service_date, actual_service_date,
                   local_service_date, deferred_until, branch, remarks, current_status, contacted_status, updated_at,
                   f1_date, f1_status, f2_due, f2_actual, f2_status, f3_due, f3_actual, f3_status,
                   cb1_date, cb1_actual, cb1_status, cb2_date, cb2_actual, cb2_status, cb3_date, cb3_actual, cb3_status,
                   appointment_date, appointment_through, appointment_status,
                   resched_1_date, resched_1_status, resched_2_date, reentry_due_date, reentry_status,
                   dropped_reason, blacklist_status, complaint_status, excluded_90d_reason,
                   cce_name, prior_alert_cce
            FROM customers
            WHERE LOWER(TRIM(COALESCE(current_status, ''))) = 'deferred - within 90 days'
            """
        ).fetchall()
        due_candidates = []
        for r in rows:
            rd = dict(r)
            last_dt = parse_date_obj(r["last_service_date"]) or parse_date_obj(r["actual_service_date"])
            loc_dt = parse_date_obj(rd.get("local_service_date"))
            sv_dt = sv_latest.get(clean_vehicle_id(r["reg_no"]).lower()) or sv_latest.get(clean_vehicle_id(r["frame_no"]).lower())
            eff_dt = max([d for d in (last_dt, sv_dt, loc_dt) if d], default=None)
            def_dt = parse_date_obj(r["deferred_until"])
            due_dt_r = parse_date_obj(r["service_due_date"])
            is_ev_m = any(tok in str(r["model"] or "").lower() for tok in ("iqube", "i-qube", "orbiter"))
            req_hold_days = 180 if is_ev_m else SERVICE_WINDOW_DAYS

            # If this row ALREADY had an active Appt / Reschedule / Call Back / 2nd-3rd Follow-up, restore it directly!
            restored_st, extra_upd = restore_active_stage_from_fields(rd, today_d=today, ignore_completed_local=True)
            if restored_st and not restored_st.lower().startswith("contacted:"):
                upd = dict(extra_upd)
                upd["current_status"] = restored_st
                upd["deferred_until"] = ""
                upd["excluded_90d_reason"] = ""
                if restored_st.lower() == "service done without follow-up":
                    for _bk in (
                        "f1_date", "f1_status", "f2_due", "f2_actual", "f2_status",
                        "f3_due", "f3_actual", "f3_status", "cb1_date", "cb1_actual", "cb1_status",
                        "cb2_date", "cb2_actual", "cb2_status", "cb3_date", "cb3_actual", "cb3_status",
                        "appointment_date", "appointment_through", "appointment_status",
                        "resched_1_date", "resched_1_status", "resched_2_date",
                        "reentry_due_date", "reentry_status", "contacted_status",
                    ):
                        upd[_bk] = ""
                elif "service done" not in restored_st.lower() and cce_list:
                    old_cce_p = str(rd.get("cce_name") or "").strip()
                    cur_ft_p = cce_type_by_name.get(old_cce_p.lower(), "")
                    st_low_p = str(rd.get("service_type") or "").strip().lower()
                    is_paid_p = "paid" in st_low_p
                    is_free_p = ("free" in st_low_p) or ("periodic" in st_low_p)
                    free_only_p = ("free" in cur_ft_p) and ("paid" not in cur_ft_p) and ("both" not in cur_ft_p) and ("all" not in cur_ft_p)
                    paid_only_p = ("paid" in cur_ft_p) and ("free" not in cur_ft_p) and ("both" not in cur_ft_p) and ("all" not in cur_ft_p)
                    if not old_cce_p or old_cce_p.lower() in {"unassigned", "deferred (within 90d)"} or (cur_ft_p and ((is_paid_p and free_only_p) or (is_free_p and paid_only_p))):
                        matching_p = pick_matching_cces(cce_list, rd.get("service_type") or "Paid Service", branch=str(rd.get("branch") or ""))
                        if matching_p:
                            chosen_p = matching_p[r["id"] % len(matching_p)]
                            upd["cce_name"] = chosen_p["name"]
                            upd["cce_mobile"] = chosen_p["mobile"]
                set_sql = ", ".join(f"{k} = ?" for k in upd.keys())
                c.execute(
                    f"UPDATE customers SET {set_sql}, updated_at = ? WHERE id = ?",
                    list(upd.values()) + [now_str, r["id"]],
                )
                continue

            km_early_due = False
            if due_dt_r and eff_dt and due_dt_r > eff_dt and not loc_dt:
                km_trig_d = (due_dt_r - timedelta(days=7)) if "free" in str(r["service_type"] or "").lower() else due_dt_r
                if today >= km_trig_d:
                    km_early_due = True

            # Respect explicit future deferred_until (especially Local Service future dates & EV 180d holds)
            if not km_early_due and def_dt and today < def_dt:
                continue
            # Never promote early if effective service date (or local service date) is still within hold window
            if not km_early_due and eff_dt and (today - eff_dt).days < req_hold_days:
                continue
            is_due = bool(km_early_due or (eff_dt and (today - eff_dt).days >= req_hold_days) or (not eff_dt and def_dt and today >= def_dt))
            if not is_due:
                continue
            due_candidates.append(rd)

        if not due_candidates:
            return {"promoted_count": 0}

        # Batch-load recent CCE ownership (135d) for all due candidates instead of N+1 queries inside loop
        recent_cces_by_key = {}
        due_rks = sorted({clean_vehicle_id(d.get("reg_no")).upper() for d in due_candidates if clean_vehicle_id(d.get("reg_no"))})
        due_fks = sorted({clean_vehicle_id(d.get("frame_no")).upper() for d in due_candidates if clean_vehicle_id(d.get("frame_no"))})
        hist_rows = []
        for idx_r in range(0, len(due_rks), 250):
            ch_r = due_rks[idx_r:idx_r + 250]
            ph_r = ",".join("?" for _ in ch_r)
            hist_rows.extend(
                c.execute(
                    f"""
                    SELECT reg_no, frame_no, cce_name, prior_alert_cce, actual_service_date, last_service_date, uploaded_at
                    FROM customers
                    WHERE REPLACE(UPPER(COALESCE(reg_no, '')), ' ', '') IN ({ph_r})
                    """,
                    ch_r,
                ).fetchall()
            )
        for idx_f in range(0, len(due_fks), 250):
            ch_f = due_fks[idx_f:idx_f + 250]
            ph_f = ",".join("?" for _ in ch_f)
            hist_rows.extend(
                c.execute(
                    f"""
                    SELECT reg_no, frame_no, cce_name, prior_alert_cce, actual_service_date, last_service_date, uploaded_at
                    FROM customers
                    WHERE REPLACE(UPPER(COALESCE(frame_no, '')), ' ', '') IN ({ph_f})
                    """,
                    ch_f,
                ).fetchall()
            )
        for hr in hist_rows:
            ref_dt = parse_date_obj(hr["actual_service_date"]) or parse_date_obj(hr["last_service_date"]) or parse_date_obj(hr["uploaded_at"])
            if not ref_dt or not (0 <= (today - ref_dt).days <= 135):
                continue
            names = set()
            for col_v in (hr["cce_name"], hr["prior_alert_cce"]):
                nm = str(col_v or "").strip().lower()
                if nm and nm not in {"unassigned", "deferred (within 90d)"}:
                    names.add(nm)
            if names:
                for kv in (clean_vehicle_id(hr["reg_no"]).lower(), clean_vehicle_id(hr["frame_no"]).lower()):
                    if kv:
                        recent_cces_by_key.setdefault(kv, set()).update(names)

        promo_upd_params = []
        for promoted_idx, rd in enumerate(due_candidates):
            rk_l = clean_vehicle_id(rd.get("reg_no")).lower()
            fk_l = clean_vehicle_id(rd.get("frame_no")).lower()
            rec_set = (recent_cces_by_key.get(rk_l, set()) if rk_l else set()) | (recent_cces_by_key.get(fk_l, set()) if fk_l else set())
            if cce_list:
                matching = pick_matching_cces(cce_list, rd.get("service_type") or "Paid Service", branch=str(rd.get("branch") or "")) or list(cce_list)
                filtered = [cc for cc in matching if cc["name"].strip().lower() not in rec_set]
                pool = filtered if filtered else matching
                if pool:
                    chosen = pool[promoted_idx % len(pool)]
                    cce_nm, cce_mob = chosen["name"], chosen["mobile"]
                else:
                    cce_nm, cce_mob = "Unassigned", ""
            else:
                cce_nm, cce_mob = "Unassigned", ""

            old_rem = str(rd.get("remarks") or "").strip()
            new_rem = old_rem
            if str(rd.get("f1_status") or "").strip() or str(rd.get("contacted_status") or "").strip():
                arch_tag = f"[Prior Cycle Promoted {today.isoformat()}: {rd.get('contacted_status') or rd.get('f1_status') or ''}]"
                if arch_tag not in new_rem:
                    new_rem = f"{old_rem} | {arch_tag}".strip(" |")
            promo_upd_params.append((new_rem, cce_nm, cce_mob, now_str, now_str, rd["id"]))

        if promo_upd_params:
            c.executemany(
                """
                UPDATE customers
                SET current_status = '',
                    deferred_until = '',
                    excluded_90d_reason = '',
                    f1_date = '', f1_status = '',
                    f2_due = '', f2_actual = '', f2_status = '',
                    f3_due = '', f3_actual = '', f3_status = '',
                    contacted_status = '', local_service_date = '',
                    remarks = ?,
                    cce_name = ?,
                    cce_mobile = ?,
                    uploaded_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                promo_upd_params,
            )
        return {"promoted_count": len(promo_upd_params)}

    if conn is not None:
        return _run(conn)
    with db_session() as own_c:
        return _run(own_c)


def sync_service_vehicles_to_followup(conn=None, target_keys=None, skip_full_cleanup=False):
    """
    Sync completed Free Service and Paid Service entries from `service_vehicles`
    against `customers` within ±90 days using the latest Job Card date.
    PSF, Rework, Running Repair, Accident Work, and PDI never trigger immediate Service Done.
    When `target_keys` is provided, only inspects matching vehicles/customers for fast uploads.
    """
    def _run(c):
        sv_cols = (
            "id, reg_no, frame_no, customer_name, mobile, mobile_1, mobile_2, "
            "customer_mobile_1, customer_mobile_2, customer_mobile_3, customer_mobile_4, "
            "job_card_date, service_type, km, uploaded_at, branch, resolved_branch, "
            "advisor_name, technician_name, jc_status, is_pdi, sheet_type, sale_date"
        )
        norm_keys = sorted({str(k).strip().lower() for k in (target_keys or ()) if str(k).strip()}) if target_keys is not None else None
        if norm_keys is not None:
            if not norm_keys:
                return {
                    "matched_count": 0,
                    "checked_count": 0,
                    "breakdown": {"service_done": 0, "sd_without_appt": 0, "sd_without_fu": 0, "wrong_no_fixed": 0, "blacklist_serviced": 0},
                    "hold_90d_synced": 0,
                }
            sv_rows = []
            for idx_k in range(0, len(norm_keys), 250):
                chunk = norm_keys[idx_k:idx_k + 250]
                ph = ",".join("?" for _ in chunk)
                sv_rows.extend(
                    c.execute(
                        f"""
                        SELECT {sv_cols}
                        FROM service_vehicles
                        WHERE REPLACE(LOWER(COALESCE(reg_no, '')), ' ', '') IN ({ph})
                           OR REPLACE(LOWER(COALESCE(frame_no, '')), ' ', '') IN ({ph})
                        ORDER BY job_card_date DESC, id DESC
                        """,
                        chunk + chunk,
                    ).fetchall()
                )
        else:
            sv_rows = c.execute(
                f"""
                SELECT {sv_cols}
                FROM service_vehicles
                ORDER BY job_card_date DESC, id DESC
                """
            ).fetchall()

        service_entries = []
        for rv in sv_rows:
            if rv["is_pdi"] or "pdi" in str(rv["service_type"] or "").lower():
                continue
            if is_cancelled_status(rv["jc_status"]):
                continue
            cls_info = classify_service_vehicle_entry(rv["service_type"])
            if cls_info is None or not cls_info["is_service_done"]:
                continue

            jc_date = parse_date_obj(rv["job_card_date"])
            if not jc_date:
                continue
            up_date = parse_date_obj(rv["uploaded_at"]) or datetime.now().date()

            mobs = {
                m
                for m in (
                    clean_mobile_str(rv["mobile"]),
                    clean_mobile_str(rv["mobile_1"]),
                    clean_mobile_str(rv["mobile_2"]),
                    clean_mobile_str(rv["customer_mobile_1"]),
                    clean_mobile_str(rv["customer_mobile_2"]),
                    clean_mobile_str(rv["customer_mobile_3"]),
                    clean_mobile_str(rv["customer_mobile_4"]),
                )
                if m
            }
            preferred_mob = (
                clean_mobile_str(rv["customer_mobile_1"])
                or clean_mobile_str(rv["mobile_1"])
                or clean_mobile_str(rv["mobile"])
                or clean_mobile_str(rv["mobile_2"])
            )
            nm_key = re.sub(r"[^a-z0-9]+", "", str(rv["customer_name"] or "").strip().lower())
            sv_branch = normalize_branch_label(rv["resolved_branch"] or rv["branch"] or "")
            service_entries.append({
                "reg": clean_vehicle_id(rv["reg_no"]),
                "frame": clean_vehicle_id(rv["frame_no"]),
                "name": nm_key if len(nm_key) >= 3 else "",
                "mobs": mobs,
                "m1_preferred": preferred_mob,
                "svc_label": cls_info["label"],
                "affects_last_service": cls_info["affects_last_service"],
                "jc_date": jc_date,
                "jc_iso": format_date_iso(jc_date),
                "km": str(rv["km"] or "").split(".")[0].strip(),
                "ref_date": up_date,
                "resolved_branch": sv_branch,
                "advisor_name": str(rv["advisor_name"] or "").strip(),
                "technician_name": str(rv["technician_name"] or "").strip(),
                "sheet_type": str(rv["sheet_type"] or "").strip(),
                "sale_date": format_date_iso(parse_date_obj(rv["sale_date"])) or str(rv["sale_date"] or "").strip(),
            })

        if not service_entries:
            return {
                "matched_count": 0,
                "checked_count": 0,
                "breakdown": {"service_done": 0, "sd_without_appt": 0, "sd_without_fu": 0, "wrong_no_fixed": 0, "blacklist_serviced": 0},
            }

        sv_by_reg = {}
        sv_by_frame = {}
        sv_by_mob = {}
        for sv in service_entries:
            if sv["reg"]:
                sv_by_reg.setdefault(sv["reg"], []).append(sv)
            if sv["frame"]:
                sv_by_frame.setdefault(sv["frame"], []).append(sv)
            for m in sv["mobs"]:
                sv_by_mob.setdefault(m, []).append(sv)

        cust_cols = (
            "id, reg_no, frame_no, customer_name, mobile_1, mobile_2, mobile_3, mobile_4, "
            "uploaded_at, service_due_date, created_at, current_status, actual_service_date, "
            "last_service_type, last_service_date, last_service_km, sale_date, cce_name, branch, "
            "f1_date, f1_status, f2_actual, f2_status, f3_actual, f3_status, "
            "cb1_actual, cb1_status, cb2_actual, cb2_status, cb3_actual, cb3_status, "
            "contacted_status, blacklist_status, dropped_reason, remarks, "
            "appointment_date, appointment_through, reentry_due_date, resched_1_date, "
            "updated_at"
        )
        if norm_keys is not None:
            cust_by_id = {}
            for idx_k in range(0, len(norm_keys), 250):
                chunk = norm_keys[idx_k:idx_k + 250]
                ph = ",".join("?" for _ in chunk)
                for cr in c.execute(
                    f"""
                    SELECT {cust_cols}
                    FROM customers
                    WHERE REPLACE(REPLACE(LOWER(COALESCE(reg_no, '')), ' ', ''), '-', '') IN ({ph})
                       OR REPLACE(REPLACE(LOWER(COALESCE(frame_no, '')), ' ', ''), '-', '') IN ({ph})
                    """,
                    chunk + chunk,
                ).fetchall():
                    cust_by_id[cr["id"]] = cr
            mob_keys = sorted(sv_by_mob.keys())
            for idx_m in range(0, len(mob_keys), 250):
                mchunk = mob_keys[idx_m:idx_m + 250]
                phm = ",".join("?" for _ in mchunk)
                for cr in c.execute(
                    f"SELECT {cust_cols} FROM customers WHERE mobile_1 IN ({phm})",
                    mchunk,
                ).fetchall():
                    cust_by_id[cr["id"]] = cr
            cust_rows = list(cust_by_id.values())
        else:
            cust_rows = c.execute(f"SELECT {cust_cols} FROM customers").fetchall()

        matched_count = 0
        breakdown = {
            "service_done": 0,
            "sd_without_appt": 0,
            "sd_without_fu": 0,
            "wrong_no_fixed": 0,
            "wrong_no_dms_healed": 0,
            "blacklist_serviced": 0,
        }
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        for crow in cust_rows:
            cur_st_low = str(crow["current_status"] or "").strip().lower()
            if "service skipped" in cur_st_low:
                continue
            is_deferred_90d = (cur_st_low == "deferred - within 90 days")

            combined_blk = " ".join([
                cur_st_low,
                str(crow["blacklist_status"] or "").strip().lower(),
                str(crow["contacted_status"] or "").strip().lower(),
                str(crow["dropped_reason"] or "").strip().lower(),
            ])
            is_wrong_no_row = "wrong number" in combined_blk or "wrong no" in combined_blk
            is_blacklisted_row = bool(str(crow["blacklist_status"] or "").strip()) or any(
                tok in cur_st_low for tok in ("blacklisted", "vehicle sold", "permanently out", "not available", "shifting", "theft")
            )

            c_reg = clean_vehicle_id(crow["reg_no"])
            c_frm = clean_vehicle_id(crow["frame_no"])
            c_nm = re.sub(r"[^a-z0-9]+", "", str(crow["customer_name"] or "").strip().lower())
            if len(c_nm) < 3:
                c_nm = ""
            c_mobs = {
                m
                for m in (
                    clean_mobile_str(crow["mobile_1"]),
                    clean_mobile_str(crow["mobile_2"]),
                    clean_mobile_str(crow["mobile_3"]),
                    clean_mobile_str(crow["mobile_4"]),
                )
                if m
            }
            if not c_reg and not c_frm and not c_mobs:
                continue

            c_anchor = (
                parse_date_obj(crow["service_due_date"])
                or parse_date_obj(crow["uploaded_at"])
                or parse_date_obj(crow["created_at"])
            )

            candidates = []
            if c_reg and c_reg in sv_by_reg:
                candidates.extend(sv_by_reg[c_reg])
            if c_frm and c_frm in sv_by_frame:
                candidates.extend(sv_by_frame[c_frm])
            c_sale_dt = parse_date_obj(crow["sale_date"])
            if not candidates and (not c_reg and not c_frm) and c_mobs and not is_wrong_no_row:
                for cm in c_mobs:
                    if cm in sv_by_mob:
                        for sv in sv_by_mob[cm]:
                            if c_frm and sv["frame"] and c_frm != sv["frame"]:
                                continue
                            if c_reg and sv["reg"] and c_reg != sv["reg"]:
                                continue
                            if c_sale_dt and sv["jc_date"] < c_sale_dt:
                                continue
                            if not c_nm or not sv["name"] or c_nm == sv["name"] or (c_mobs & sv["mobs"]):
                                candidates.append(sv)

            if not candidates:
                continue

            # Deduplicate by object id and sort strictly by job_card_date DESC (latest visit first)
            uniq_cands = {}
            for sv_c in candidates:
                uniq_cands[id(sv_c)] = sv_c
            candidates = sorted(uniq_cands.values(), key=lambda x: x["jc_date"], reverse=True)

            # Refresh customers.last_service_date if S605/S604 has a newer completed date & backfill sale_date
            latest_sv_entry = candidates[0]
            prev_cust_lsd = parse_date_obj(crow["last_service_date"])
            if (
                latest_sv_entry["affects_last_service"]
                and (not c_sale_dt or latest_sv_entry["jc_date"] >= c_sale_dt)
                and (not prev_cust_lsd or latest_sv_entry["jc_date"] > prev_cust_lsd)
            ):
                c.execute(
                    "UPDATE customers SET last_service_date = ?, last_service_type = CASE WHEN TRIM(?) != '' THEN ? ELSE last_service_type END, updated_at = ? WHERE id = ?",
                    (latest_sv_entry["jc_iso"], latest_sv_entry["svc_label"], latest_sv_entry["svc_label"], now_str, crow["id"]),
                )
            if not str(crow["sale_date"] or "").strip():
                sv_sale_dt = next((sv.get("sale_date") for sv in candidates if sv.get("sale_date")), "")
                if sv_sale_dt:
                    c.execute("UPDATE customers SET sale_date = ? WHERE id = ?", (sv_sale_dt, crow["id"]))

            # Pick the latest within cycle (>= anchor - 90 days; allow overdue visits >90 days after due date)
            bl_action_dt = parse_date_obj(crow["f1_date"]) or parse_date_obj(crow["updated_at"])
            c_up_dt = parse_date_obj(crow["uploaded_at"]) or parse_date_obj(crow["created_at"])
            f1_dt_only = parse_date_obj(crow["f1_date"])
            matched_entry = None
            appt_dt_only = parse_date_obj(crow["appointment_date"])
            has_appt = _has_appointment_created(crow)
            fu_started = has_followup_started(crow)
            is_awaiting_s604 = "awaiting s604" in cur_st_low
            awaiting_dt = None
            if is_awaiting_s604:
                _m_aw = re.search(r"(\d{4}-\d{2}-\d{2})", str(crow["current_status"] or ""))
                awaiting_dt = parse_date_obj(_m_aw.group(1)) if _m_aw else parse_date_obj(crow["updated_at"])
            for sv in candidates:
                # Never match a JC dated before vehicle sale date
                if c_sale_dt and sv["jc_date"] < c_sale_dt:
                    continue
                # Early arrival / Appointment-after-service fix:
                # When a Free/Paid Service JC (affects_last_service) exists near/after follow-up or awaiting date,
                # do NOT skip just because jc_date < service_due_date (c_anchor) or jc_date < appt_dt_only!
                # Running Repair / PSF / Rework / Accident (affects_last_service=False) must NOT falsely close a Paid/Free Service appt.
                is_real_service = bool(sv.get("affects_last_service"))
                if has_appt and not is_real_service:
                    if appt_dt_only and sv["jc_date"] < appt_dt_only:
                        continue
                    if c_anchor and sv["jc_date"] < c_anchor:
                        continue
                if has_appt and is_real_service and not is_awaiting_s604:
                    # Only treat a JC before appt_dt_only as closing if it's in the current cycle (>= prev_cust_lsd or >= due - 90d)
                    if appt_dt_only and sv["jc_date"] < appt_dt_only:
                        if prev_cust_lsd and sv["jc_date"] <= prev_cust_lsd:
                            continue
                        if c_anchor and (c_anchor - sv["jc_date"]).days > SERVICE_WINDOW_DAYS:
                            continue
                if is_awaiting_s604 and is_real_service and awaiting_dt and abs((awaiting_dt - sv["jc_date"]).days) <= 10:
                    matched_entry = sv
                    break
                is_post_due_or_fu = bool(
                    (c_anchor and sv["jc_date"] >= c_anchor)
                    or (c_up_dt and sv["jc_date"] >= c_up_dt)
                    or (f1_dt_only and sv["jc_date"] >= f1_dt_only)
                    or (appt_dt_only and sv["jc_date"] <= appt_dt_only and (not prev_cust_lsd or sv["jc_date"] > prev_cust_lsd) and is_real_service)
                )
                if prev_cust_lsd and sv["jc_date"] <= prev_cust_lsd and not (is_awaiting_s604 and is_real_service and awaiting_dt and abs((awaiting_dt - sv["jc_date"]).days) <= 10):
                    fu_started_early = has_followup_started(crow)
                    if is_deferred_90d or not ((is_post_due_or_fu or fu_started_early) and _is_blank(crow["actual_service_date"])):
                        continue
                if is_blacklisted_row and bl_action_dt and sv["jc_date"] < bl_action_dt:
                    continue
                anchor_date = c_anchor or sv["ref_date"]
                delta_days = (sv["jc_date"] - anchor_date).days
                if delta_days >= -SERVICE_WINDOW_DAYS or (is_awaiting_s604 and is_real_service):
                    matched_entry = sv
                    break

            if not matched_entry:
                continue

            if is_deferred_90d:
                prev_lsd_d = parse_date_obj(crow["last_service_date"])
                if not prev_lsd_d or matched_entry["jc_date"] > prev_lsd_d:
                    new_def_until = format_date_iso(matched_entry["jc_date"] + timedelta(days=SERVICE_WINDOW_DAYS))
                    c.execute(
                        """
                        UPDATE customers
                        SET last_service_date = ?, last_service_type = ?, last_service_km = ?,
                            deferred_until = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (matched_entry["jc_iso"], matched_entry["svc_label"], matched_entry["km"], new_def_until, now_str, crow["id"]),
                    )
                continue

            _came_before_fu = (not fu_started) or bool(f1_dt_only and matched_entry["jc_date"] < f1_dt_only)
            _appt_created_after_service = bool(has_appt and appt_dt_only and matched_entry["jc_date"] < appt_dt_only and _came_before_fu)
            serviced_before_fu = ((not has_appt) and _came_before_fu) or _appt_created_after_service
            c_br_norm = normalize_branch_label(crow["branch"] or "")
            sv_br_norm = normalize_branch_label(matched_entry.get("resolved_branch") or "")
            is_cross_branch = bool(c_br_norm and sv_br_norm and c_br_norm.lower() != sv_br_norm.lower())
            cross_note = ""
            if serviced_before_fu:
                target_status = "Service Done Without Follow-up"
                breakdown["sd_without_fu"] += 1
            elif has_appt:
                target_status = f"Service Done (Serviced at {sv_br_norm})" if is_cross_branch else "Service Done"
                breakdown["service_done"] += 1
            else:
                target_status = "Service Done Without Appointment"
                breakdown["sd_without_appt"] += 1
            if is_cross_branch:
                cross_note = f"Assigned: {c_br_norm} -> Serviced at: {sv_br_norm}"

            existing_st = str(crow["current_status"] or "").strip()
            existing_act_dt = str(crow["actual_service_date"] or "").strip()
            existing_l_tp = str(crow["last_service_type"] or "").strip()
            existing_l_dt = str(crow["last_service_date"] or "").strip()
            existing_m1 = str(crow["mobile_1"] or "").strip()
            existing_bl = str(crow["blacklist_status"] or "").strip()
            existing_drp = str(crow["dropped_reason"] or "").strip()
            existing_rem = str(crow["remarks"] or "").strip()
            existing_cs = str(crow["contacted_status"] or "").strip()

            new_l_tp = matched_entry["svc_label"] if matched_entry["affects_last_service"] else existing_l_tp
            new_l_dt = (
                matched_entry["jc_iso"]
                if (matched_entry["affects_last_service"] or not existing_l_dt)
                else existing_l_dt
            )
            new_l_km = (
                matched_entry["km"]
                if (matched_entry["affects_last_service"] and matched_entry["km"])
                else str(crow["last_service_km"] or "").strip()
            )

            new_m1 = existing_m1
            new_m2 = str(crow["mobile_2"] or "").strip()
            new_m3 = str(crow["mobile_3"] or "").strip()
            new_m4 = str(crow["mobile_4"] or "").strip()
            new_bl = existing_bl
            new_drp = existing_drp
            new_cs = existing_cs
            rem_notes = []

            dms_heal = apply_dms_wrong_number_auto_heal(
                c,
                reg_no=crow["reg_no"],
                frame_no=crow["frame_no"],
                customer_id=crow["id"],
                incoming_mobiles=list(matched_entry.get("mobs") or []),
                existing_mobiles=[existing_m1, new_m2, new_m3, new_m4],
                source="DMS Service Sync",
                actor_name="System Sync",
            )
            if dms_heal.get("healed"):
                fin_h = dms_heal.get("final_mobiles") or []
                if fin_h:
                    new_m1 = fin_h[0]
                    new_m2 = fin_h[1] if len(fin_h) > 1 else new_m2
                    new_m3 = fin_h[2] if len(fin_h) > 2 else new_m3
                    new_m4 = fin_h[3] if len(fin_h) > 3 else new_m4
                rem_notes.append(
                    f"[DMS Wrong No Blocked & Auto-Healed ({matched_entry['jc_iso']}): Blocked {', '.join(dms_heal.get('wrong_detected_in_dms') or [])} | Kept {new_m1 or 'Verified'}]"
                )
                breakdown["wrong_no_dms_healed"] += 1

            if is_wrong_no_row:
                sv_mob = matched_entry.get("m1_preferred") or ""
                blocked_dms_set = set(dms_heal.get("wrong_detected_in_dms") or [])
                if sv_mob and sv_mob not in blocked_dms_set and sv_mob != clean_mobile_str(existing_m1):
                    new_m1 = sv_mob
                    rem_notes.append(f"[Wrong No Auto-Updated: {existing_m1 or 'N/A'} -> {sv_mob} on {matched_entry['jc_iso']}]")
                new_bl = ""
                if "wrong number" in existing_cs.lower() or "wrong no" in existing_cs.lower():
                    new_cs = "Contacted - Wrong No Updated"
                if "wrong number" in existing_drp.lower() or "wrong no" in existing_drp.lower():
                    new_drp = ""
                breakdown["wrong_no_fixed"] += 1

            if is_blacklisted_row or is_wrong_no_row:
                old_mobs_list = sorted({m for m in (clean_mobile_str(crow["mobile_1"]), clean_mobile_str(crow["mobile_2"]), clean_mobile_str(crow["mobile_3"]), clean_mobile_str(crow["mobile_4"])) if m})
                new_mobs_list = sorted(matched_entry.get("mobs") or set())
                old_set = set(old_mobs_list)
                new_set = set(new_mobs_list)
                match_tp = "Same Mobile" if (old_set and (old_set & new_set)) else "New Mobile"
                bl_reason = str(crow["blacklist_status"] or crow["dropped_reason"] or crow["contacted_status"] or crow["current_status"] or "Blacklisted").strip()
                bl_by = str(crow["cce_name"] or "").strip()
                bl_at = str(crow["updated_at"] or "").strip()
                dup_audit = c.execute(
                    "SELECT id FROM blacklisted_reentry_audit WHERE customer_id = ? AND service_date = ? LIMIT 1",
                    (crow["id"], matched_entry["jc_iso"]),
                ).fetchone()
                if not dup_audit:
                    ver_status = "Pending Verification" if match_tp == "Same Mobile" else "Mobile Updated & Unblacklisted"
                    c.execute(
                        """
                        INSERT INTO blacklisted_reentry_audit (
                            customer_id, reg_no, frame_no, customer_name, blacklist_reason,
                            blacklisted_by, blacklisted_at, old_mobiles, new_mobiles, match_type,
                            new_advisor, new_branch, service_date, source_sheet, verification_status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            crow["id"], crow["reg_no"] or "", crow["frame_no"] or "", crow["customer_name"] or "",
                            bl_reason, bl_by, bl_at,
                            ", ".join(old_mobs_list), ", ".join(new_mobs_list), match_tp,
                            matched_entry.get("advisor_name") or "", sv_br_norm or "",
                            matched_entry["jc_iso"], matched_entry.get("sheet_type") or "Service Data",
                            ver_status, now_str,
                        ),
                    )

            if is_blacklisted_row:
                new_bl = ""
                if any(tok in existing_drp.lower() for tok in ("sold", "out of station", "shift", "theft", "not available", "blacklist")):
                    rem_notes.append(f"[Prior Dropped Reason: {existing_drp}]")
                    new_drp = ""
                if any(tok in existing_cs.lower() for tok in ("sold", "out of station", "shift", "theft", "not available", "blacklist")):
                    new_cs = "Serviced After Blacklist"
                rem_notes.append(f"[Blacklist Cleared on Service Done: {matched_entry['jc_iso']}]")
                breakdown["blacklist_serviced"] += 1

            new_rem = existing_rem
            for nt in rem_notes:
                if nt not in new_rem:
                    new_rem = f"{new_rem} | {nt}" if new_rem and new_rem.lower() != "nan" else nt

            if (
                existing_st != target_status
                or existing_act_dt != matched_entry["jc_iso"]
                or existing_l_tp != new_l_tp
                or existing_l_dt != new_l_dt
                or existing_m1 != new_m1
                or new_m2 != str(crow["mobile_2"] or "").strip()
                or new_m3 != str(crow["mobile_3"] or "").strip()
                or new_m4 != str(crow["mobile_4"] or "").strip()
                or existing_bl != new_bl
                or existing_drp != new_drp
                or existing_cs != new_cs
                or existing_rem != new_rem
            ):
                upd_map = {
                    "current_status": target_status,
                    "actual_service_date": matched_entry["jc_iso"],
                    "last_service_type": new_l_tp,
                    "last_service_date": new_l_dt,
                    "last_service_km": new_l_km,
                    "mobile_1": new_m1,
                    "mobile_2": new_m2,
                    "mobile_3": new_m3,
                    "mobile_4": new_m4,
                    "blacklist_status": new_bl,
                    "dropped_reason": new_drp,
                    "contacted_status": new_cs,
                    "remarks": new_rem,
                    "cross_branch_note": cross_note,
                }
                blank_fu_sql = ""
                if serviced_before_fu:
                    if not is_wrong_no_row and not is_blacklisted_row:
                        new_cs = ""
                        upd_map["contacted_status"] = ""
                    blank_fu_sql = """
                        , f1_date = '', f1_status = ''
                        , f2_due = '', f2_actual = '', f2_status = ''
                        , f3_due = '', f3_actual = '', f3_status = ''
                        , cb1_date = '', cb1_actual = '', cb1_status = ''
                        , cb2_date = '', cb2_actual = '', cb2_status = ''
                        , cb3_date = '', cb3_actual = '', cb3_status = ''
                        , appointment_date = '', appointment_through = '', appointment_status = ''
                        , resched_1_date = '', resched_1_status = ''
                        , resched_2_date = ''
                        , reentry_due_date = '', reentry_status = ''
                    """
                    for _bk in (
                        "f1_date", "f1_status", "f2_due", "f2_actual", "f2_status",
                        "f3_due", "f3_actual", "f3_status", "cb1_date", "cb1_actual", "cb1_status",
                        "cb2_date", "cb2_actual", "cb2_status", "cb3_date", "cb3_actual", "cb3_status",
                        "appointment_date", "appointment_through", "appointment_status",
                        "resched_1_date", "resched_1_status", "resched_2_date",
                        "reentry_due_date", "reentry_status",
                    ):
                        upd_map[_bk] = ""
                c.execute(
                    f"""
                    UPDATE customers
                    SET current_status = ?,
                        actual_service_date = ?,
                        last_service_type = ?,
                        last_service_date = ?,
                        last_service_km = ?,
                        mobile_1 = ?,
                        mobile_2 = ?,
                        mobile_3 = ?,
                        mobile_4 = ?,
                        blacklist_status = ?,
                        dropped_reason = ?,
                        contacted_status = ?,
                        remarks = ?,
                        cross_branch_note = ?,
                        updated_at = ?
                        {blank_fu_sql}
                    WHERE id = ?
                    """,
                    (
                        target_status,
                        matched_entry["jc_iso"],
                        new_l_tp,
                        new_l_dt,
                        new_l_km,
                        new_m1,
                        new_m2,
                        new_m3,
                        new_m4,
                        new_bl,
                        new_drp,
                        new_cs,
                        new_rem,
                        cross_note,
                        now_str,
                        crow["id"],
                    ),
                )
                if "service done" in target_status.lower():
                    c.execute(
                        """
                        UPDATE pickup_drop
                        SET pickup_status = CASE
                                WHEN LOWER(COALESCE(pickup_status, '')) NOT LIKE '%done%'
                                 AND LOWER(COALESCE(pickup_status, '')) NOT LIKE '%picked%'
                                 AND LOWER(COALESCE(pickup_status, '')) NOT LIKE '%complet%'
                                THEN 'Completed (Serviced)'
                                ELSE pickup_status
                            END,
                            advisor_assigned_status = 'Invoiced / Delivered',
                            updated_at = ?
                        WHERE customer_id = ?
                          AND LOWER(COALESCE(pickup_status, '')) NOT LIKE '%cancel%'
                        """,
                        (now_str, crow["id"]),
                    )
                if existing_st != target_status or is_wrong_no_row or is_blacklisted_row:
                    log_followup_transition(
                        c,
                        crow,
                        action_type="service_done_sync",
                        actor_name="System Sync",
                        actor_role="system",
                        updates_applied=upd_map,
                        notes=" | ".join(rem_notes) if rem_notes else f"Auto-matched Job Card Date {matched_entry['jc_iso']} ({matched_entry['svc_label']})",
                    )
                    if target_status == "Service Done With Follow-up":
                        from db import create_cce_overtake_alert
                        create_cce_overtake_alert(
                            c,
                            crow["cce_name"],
                            "service_done",
                            cust_row=crow,
                            title="🎉 Service Done (Follow-up Completed)!",
                            message=f"{crow['customer_name'] or ''} ({crow['reg_no'] or crow['frame_no'] or ''}) Follow-up செய்த பிறகு சர்வீஸ்க்கு வந்து Service Done ஆகிவிட்டது ({matched_entry['jc_iso']} - {matched_entry['svc_label']}).",
                            payload={"jc_date": matched_entry["jc_iso"], "svc_label": matched_entry["svc_label"]},
                        )
                from db import invalidate_customer_booking_links
                invalidate_customer_booking_links(c, crow["id"], reason="service_done")
            matched_count += 1

        pd_sync_res = sync_pickup_drop_from_service_vehicles(c, target_keys=norm_keys or None)
        from db import run_auto_portal_cleanup
        run_auto_portal_cleanup(c, skip_full_backfill=skip_full_cleanup)
        hold_res = sync_existing_90d_holds(conn=c, target_keys=norm_keys)
        log_sync_event(
            c,
            action_type="sync_service_done",
            summary=f"Checked {len(service_entries)} Free/Paid service entries; matched {matched_count} customer rows; P&D cleared {pd_sync_res.get('cleared_count', 0)}; held {hold_res.get('held_count', 0)} (<90D)",
            details={"checked_count": len(service_entries), "matched_count": matched_count, "pd_sync": pd_sync_res, "breakdown": breakdown, "hold_90d_synced": hold_res.get("held_count", 0)},
        )
        return {"matched_count": matched_count, "checked_count": len(service_entries), "pd_sync": pd_sync_res, "breakdown": breakdown, "hold_90d_synced": hold_res.get("held_count", 0)}

    if conn is not None:
        return _run(conn)
    with db_session() as own_conn:
        return _run(own_conn)


def sync_pickup_drop_from_service_vehicles(conn, target_keys=None):
    """
    Ensure Waiting for Pickup / Pending Job Card / Waiting for Dropping clear automatically
    whenever a matching Job Card (S604/S904) or Delivery/Invoice (S605) or Service Done arrives —
    even when Pickup OTP was skipped or Running Repair/Rework/Accident wasn't synced via customers.
    """
    pd_rows = conn.execute(
        """
        SELECT pd.id, pd.customer_id, pd.reg_no, pd.frame_no, pd.pickup_req_time, pd.created_at,
               pd.pickup_status, pd.drop_status, pd.actual_pickup_time, pd.advisor_assigned_status,
               pd.allocated_advisor, pd.type_of_request, pd.booking_confirmation_status,
               COALESCE(c.current_status, '') AS cust_status,
               COALESCE(c.actual_service_date, '') AS cust_act_svc_date
        FROM pickup_drop pd
        LEFT JOIN customers c ON c.id = pd.customer_id
        WHERE LOWER(COALESCE(pd.booking_confirmation_status, '')) != 'cancelled'
          AND LOWER(COALESCE(pd.pickup_status, '')) NOT LIKE '%cancel%'
        """
    ).fetchall()
    if not pd_rows:
        return {"cleared_count": 0, "jc_opened_count": 0, "serviced_count": 0}

    norm_target = {str(k).strip().lower() for k in (target_keys or ()) if str(k or "").strip()}
    adv_alias_map = {}
    for ar in conn.execute("SELECT name, dms_aliases FROM advisors ORDER BY id ASC").fetchall():
        cn = str(ar["name"] or "").strip()
        if not cn:
            continue
        adv_alias_map[cn.lower()] = cn
        for al in re.split(r"[,;/|\n]+", str(ar["dms_aliases"] or "")):
            a_l = al.strip().lower()
            if a_l:
                adv_alias_map.setdefault(a_l, cn)

    def _canon_adv_pd(raw_nm):
        s = re.sub(r"\s+", " ", str(raw_nm or "").strip())
        if not s:
            return ""
        return adv_alias_map.get(s.lower(), s)

    sv_by_reg = {}
    sv_by_frame = {}
    sv_rows = conn.execute(
        """
        SELECT reg_no, frame_no, jc_no, job_card_date, inflow_date, delivery_date,
               jc_closed_time, veh_in_time, veh_out_time, jc_status, sheet_type,
               advisor_name,
               COALESCE(has_s604, 0) AS has_s604,
               COALESCE(has_s904, 0) AS has_s904,
               COALESCE(has_s605, 0) AS has_s605
        FROM service_vehicles
        WHERE COALESCE(is_pdi, 0) = 0
          AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%pending%'
          AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%online%'
        ORDER BY COALESCE(has_s605, 0) DESC, job_card_date DESC, id DESC
        """
    ).fetchall()
    for sr in sv_rows:
        rk = clean_vehicle_id(sr["reg_no"]).lower()
        fk = clean_vehicle_id(sr["frame_no"]).lower()
        jc_d = parse_date_obj(sr["job_card_date"] or sr["inflow_date"])
        if not jc_d:
            continue
        stp = str(sr["sheet_type"] or "").strip().upper()
        has_605 = bool(sr["has_s605"] or stp == "S605")
        has_jc = bool(sr["has_s604"] or sr["has_s904"] or has_605 or stp in ("S604", "S904", "S605"))
        if not has_jc:
            continue
        item = {
            "jc_date": jc_d,
            "jc_iso": format_date_iso(jc_d),
            "jc_no": str(sr["jc_no"] or "").strip(),
            "has_605": has_605,
            "veh_in": str(sr["veh_in_time"] or "").strip(),
            "advisor_name": _canon_adv_pd(sr["advisor_name"]),
            "del_iso": format_date_iso(parse_date_obj(sr["delivery_date"] or sr["jc_closed_time"] or sr["veh_out_time"])) or format_date_iso(jc_d),
        }
        if rk:
            sv_by_reg.setdefault(rk, []).append(item)
        if fk:
            sv_by_frame.setdefault(fk, []).append(item)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    jc_opened_cnt = 0
    serviced_cnt = 0

    for pr in pd_rows:
        rk = clean_vehicle_id(pr["reg_no"]).lower()
        fk = clean_vehicle_id(pr["frame_no"]).lower()
        if norm_target and (rk not in norm_target) and (fk not in norm_target):
            continue

        p_st_low = str(pr["pickup_status"] or "").strip().lower()
        d_st_low = str(pr["drop_status"] or "").strip().lower()
        adv_st_low = str(pr["advisor_assigned_status"] or "").strip().lower()
        is_p_only = str(pr["type_of_request"] or "").strip().lower() == "pickup only"

        p_done_already = any(tok in p_st_low for tok in ("done", "picked", "complet", "jc opened"))
        d_done_already = is_p_only or any(tok in d_st_low for tok in ("done", "deliver", "complet", "closed"))

        pd_anchor = (
            parse_date_obj(pr["pickup_req_time"])
            or parse_date_obj(pr["created_at"])
        )
        cust_sd = "service done" in str(pr["cust_status"] or "").lower()
        cust_sd_dt = parse_date_obj(pr["cust_act_svc_date"])

        cands = (sv_by_reg.get(rk, []) if rk else []) + (sv_by_frame.get(fk, []) if fk else [])
        matched_sv = None
        for c_sv in cands:
            if pd_anchor and (c_sv["jc_date"] - pd_anchor).days < -2:
                continue
            if matched_sv is None or (c_sv["has_605"] and not matched_sv["has_605"]) or c_sv["jc_date"] > matched_sv["jc_date"]:
                matched_sv = c_sv

        dms_adv = str((matched_sv or {}).get("advisor_name") or "").strip()
        cur_pd_adv = str(pr["allocated_advisor"] or "").strip()
        adv_needs_override = bool(dms_adv and _canon_adv_pd(cur_pd_adv).lower() != dms_adv.lower())
        if p_done_already and d_done_already and "pending" not in adv_st_low and not adv_needs_override:
            continue

        is_invoiced = bool(
            (matched_sv and matched_sv["has_605"])
            or (cust_sd and (not pd_anchor or not cust_sd_dt or (cust_sd_dt - pd_anchor).days >= -2))
        )
        has_open_jc = bool(matched_sv)

        new_p_st = pr["pickup_status"]
        new_d_st = pr["drop_status"]
        new_adv_st = pr["advisor_assigned_status"]
        new_alloc_adv = dms_adv if adv_needs_override else cur_pd_adv
        new_act_p = str(pr["actual_pickup_time"] or "").strip()
        changed = adv_needs_override

        if is_invoiced:
            if not p_done_already:
                new_p_st = "Completed (Serviced)"
                changed = True
            if adv_st_low in ("", "pending", "pending job card", "job card opened"):
                new_adv_st = "Invoiced / Delivered"
                changed = True
            if not new_act_p:
                new_act_p = (matched_sv.get("veh_in") if matched_sv else "") or (matched_sv.get("jc_iso") if matched_sv else "") or now_str
            if changed:
                serviced_cnt += 1
        elif has_open_jc:
            if not p_done_already:
                new_p_st = "Done (JC Opened - No OTP)"
                changed = True
            if adv_st_low in ("", "pending", "pending job card"):
                new_adv_st = "Job Card Opened"
                changed = True
            if not new_act_p:
                new_act_p = matched_sv.get("veh_in") or matched_sv.get("jc_iso") or now_str
            if changed:
                jc_opened_cnt += 1

        if changed:
            conn.execute(
                """
                UPDATE pickup_drop
                SET pickup_status = ?,
                    drop_status = ?,
                    advisor_assigned_status = ?,
                    allocated_advisor = ?,
                    actual_pickup_time = CASE WHEN TRIM(COALESCE(actual_pickup_time, '')) = '' THEN ? ELSE actual_pickup_time END,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_p_st, new_d_st, new_adv_st, new_alloc_adv, new_act_p, now_str, pr["id"]),
            )

    return {"cleared_count": jc_opened_cnt + serviced_cnt, "jc_opened_count": jc_opened_cnt, "serviced_count": serviced_cnt}


def _process_service_vehicle_files(files):
    init_db()
    now_dt_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    uploaded_by = str(request.form.get("uploaded_by") or request.form.get("user_name") or "").strip()
    uploader_role = str(request.form.get("uploader_role") or request.form.get("role") or "").strip()
    added_count = 0
    dup_skipped_count = 0
    excluded_count = 0
    files_processed = 0
    batch_ids = []
    unmatched_files = []
    file_errors = []

    with db_session() as conn:
        max_sno_row = conn.execute(
            "SELECT COALESCE(MAX(s_no), MAX(id), 0) AS mx FROM service_vehicles"
        ).fetchone()
        next_sno = int(max_sno_row["mx"] or 0) + 1

        existing_keys = {
            r["dedup_key"]
            for r in conn.execute("SELECT dedup_key FROM service_vehicles").fetchall()
        }

        for f in files:
            fname_raw = f.filename
            if not fname_raw:
                continue
            fpath = _unique_upload_path(fname_raw)
            f.save(fpath)
            cur_b = conn.execute(
                """
                INSERT INTO upload_batches (batch_type, filename, uploaded_by, uploader_role, uploaded_at)
                VALUES ('service_vehicles', ?, ?, ?, ?)
                """,
                (fname_raw, uploaded_by, uploader_role, now_dt_str),
            )
            batch_id = cur_b.lastrowid
            batch_ids.append(batch_id)
            f_added = 0
            f_dup = 0
            f_excl = 0

            try:
                df = read_excel_dynamic_header(fpath, max_scan_rows=20)
                if df is None or df.empty:
                    unmatched_files.append(fname_raw)
                    file_errors.append(f"{fname_raw}: Empty or unreadable worksheet")
                    continue

                reg_col = _find_reg_col(df)
                frame_col = _find_frame_col(df)
                model_col = _find_df_col(df, ["vehicle model", "model"])
                cust_col = _find_df_col(df, ["customer name", "customer_name", "customer", "name"])
                phone_col = _find_df_col(df, ["phone"])
                mob1_col = _find_df_col(df, ["mobile #1", "mobile no 1", "mobile number 1", "mobile1", "mob 1"])
                mob2_col = _find_df_col(df, ["mobile #2", "mobile no 2", "mobile number 2", "mobile2", "mob 2"])
                any_mob_col = _find_df_col(df, ["mobile", "mob", "cell"])
                br_col = _find_df_col(df, ["branch", "service branch", "location"])
                jc_col = _find_df_col(df, [
                    "jc date", "job card date", "jc close date", "job card close date",
                    "service date", "last service date", "invoice date", "bill date",
                    "actual service date", "transactiondate",
                ])
                stype_col = _find_df_col(df, ["jc type", "service type", "type of service"])
                status_col = _find_df_col(df, ["jc status", "status"])
                km_col = _find_df_col(df, ["km", "kms", "odometer", "service km"])
                src_col = _find_df_col(df, ["source", "followup source"])

                file_has_eligible_row = False
                for _, row in df.iterrows():
                    def g_val(c_name):
                        if c_name and c_name in df.columns and pd.notna(row[c_name]):
                            v = str(row[c_name]).strip()
                            if v.lower() not in {"nan", "nat", "none"}:
                                return v
                        return ""

                    if status_col and is_cancelled_status(g_val(status_col)):
                        excluded_count += 1
                        f_excl += 1
                        continue

                    cls_info = classify_service_vehicle_entry(g_val(stype_col), fname_raw)
                    if cls_info is None:
                        excluded_count += 1
                        f_excl += 1
                        continue

                    r_no = clean_vehicle_id(g_val(reg_col))
                    f_no = clean_vehicle_id(g_val(frame_col))
                    if r_no and r_no == f_no:
                        r_no = ""

                    ph_v = clean_mobile_str(g_val(phone_col))
                    m1_v = clean_mobile_str(g_val(mob1_col))
                    m2_v = clean_mobile_str(g_val(mob2_col))
                    m_any = clean_mobile_str(g_val(any_mob_col))

                    mob_main = ph_v or m1_v or m_any
                    mob_1 = m1_v or mob_main
                    mob_2 = m2_v

                    veh_id = r_no or f_no or mob_1 or mob_main
                    if not veh_id:
                        continue

                    file_has_eligible_row = True
                    jc_parsed = parse_date_obj(g_val(jc_col))
                    jc_str = format_date_iso(jc_parsed) if jc_parsed else g_val(jc_col)
                    model_v = g_val(model_col)
                    cust_v = g_val(cust_col) or "N/A"
                    br_v = g_val(br_col)
                    km_v = g_val(km_col).split(".")[0]
                    src_v = clean_source_name(fname_raw, g_val(src_col))
                    svc_label = cls_info["label"]
                    svc_cat = cls_info["category"]

                    dedup_sig = f"{veh_id}|{jc_str.lower()}|{svc_label.lower()}|{mob_main}|{mob_1}|{mob_2}"
                    if dedup_sig in existing_keys:
                        dup_skipped_count += 1
                        f_dup += 1
                        continue

                    existing_keys.add(dedup_sig)
                    conn.execute(
                        """
                        INSERT INTO service_vehicles (
                            s_no, uploaded_at, reg_no, frame_no, model, customer_name,
                            mobile, mobile_1, mobile_2, branch, job_card_date,
                            service_type, service_category, km, source, dedup_key, upload_batch_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            next_sno, now_dt_str, r_no, f_no, model_v, cust_v,
                            mob_main, mob_1, mob_2, br_v, jc_str,
                            svc_label, svc_cat, km_v, src_v, dedup_sig, batch_id,
                        ),
                    )
                    next_sno += 1
                    added_count += 1
                    f_added += 1

                conn.execute(
                    """
                    UPDATE upload_batches
                    SET total_input_rows = ?, added_count = ?, skipped_dup = ?, excluded_count = ?
                    WHERE id = ?
                    """,
                    (f_added + f_dup + f_excl, f_added, f_dup, f_excl, batch_id),
                )
                if not file_has_eligible_row:
                    unmatched_files.append(fname_raw)
                files_processed += 1
            except Exception as ex:
                unmatched_files.append(fname_raw)
                file_errors.append(f"{fname_raw}: {ex}")
            finally:
                if os.path.exists(fpath):
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass
        # (each file is removed in its own finally-block; never wipe the shared folder)

        sync_res = sync_service_vehicles_to_followup(conn=conn)
        log_sync_event(
            conn,
            action_type="upload_service_vehicles",
            summary=f"Processed {files_processed} file(s), added {added_count}, skipped {dup_skipped_count} dup, excluded {excluded_count}",
            details={
                "files_processed": files_processed,
                "added_count": added_count,
                "dup_skipped_count": dup_skipped_count,
                "excluded_count": excluded_count,
                "sync_matched": sync_res["matched_count"],
                "unmatched_files": unmatched_files,
                "file_errors": file_errors,
            },
        )

    unmatched_note = ""
    if unmatched_files:
        err_detail = f" ({'; '.join(file_errors)})" if file_errors else ""
        unmatched_note = f" | இந்த ஃபைலோட டேட்டா மேட்ச் ஆகல: {', '.join(unmatched_files)}{err_detail}"

    return jsonify({
        "status": "success",
        "unmatched_files": unmatched_files,
        "summary": {
            "files_processed": files_processed,
            "total_input_rows": added_count + dup_skipped_count + excluded_count,
            "added_count": added_count,
            "skipped_dup": dup_skipped_count,
            "excluded_count": excluded_count,
            "batch_ids": batch_ids,
            "sync_matched": sync_res["matched_count"],
            "sync_breakdown": sync_res.get("breakdown") or {},
        },
        "message": (
            f"Service Vehicles: Processed {files_processed} file(s). "
            f"Added {added_count} unique service vehicle(s) (excl. PDI/Cancelled), "
            f"skipped {dup_skipped_count} duplicate(s) & {excluded_count} excluded row(s). "
            f"Synced & updated {sync_res['matched_count']} Follow-up record(s) (±{SERVICE_WINDOW_DAYS} days).{unmatched_note}"
        ),
    })


def _is_row_closed_or_completed(row):
    st = str(row["current_status"] or "").strip().lower()
    return any(tok in st for tok in CLOSED_OR_DONE_STATUS_TOKENS)


def _find_duplicate_existing_row(existing_rows, incoming_stype, incoming_due_dt, incoming_last_dt):
    """
    Determine whether an incoming vehicle row duplicates an existing `customers` row.
    - If an existing row for the same reg_no / frame_no is STILL ACTIVE / UNCLOSED
      (not Service Done / Dropped / Service Skipped), ALWAYS treat as duplicate so
      S408 monthly due-date shifts (e.g. Nov -> Dec) never create a second active row.
    - If closed, still block duplicate re-upload when last_service_date has not advanced
      (or when service_type + due_date + last_date match).
    """
    in_st = str(incoming_stype or "").strip().lower()
    in_due = str(incoming_due_dt or "").strip()
    in_last = str(incoming_last_dt or "").strip()

    for ex in existing_rows:
        if not _is_row_closed_or_completed(ex):
            return ex

    for ex in existing_rows:
        ex_st = str(ex["service_type"] or "").strip().lower()
        ex_due = format_date_iso(parse_date_obj(ex["service_due_date"])) or str(ex["service_due_date"] or "").strip()
        ex_last = format_date_iso(parse_date_obj(ex["last_service_date"])) or str(ex["last_service_date"] or "").strip()
        ex_act = format_date_iso(parse_date_obj(ex.get("actual_service_date"))) or str(ex.get("actual_service_date") or "").strip()
        max_ex_svc = max([d for d in (ex_last, ex_act) if d], default="")

        if in_last and max_ex_svc and in_last <= max_ex_svc:
            return ex
        if ex_st == in_st:
            due_matches = (not in_due and not ex_due) or (in_due and ex_due and in_due == ex_due)
            last_matches = (not in_last and not ex_last) or (in_last and ex_last and in_last == ex_last)
            if due_matches and last_matches:
                return ex

    return None


def _process_uploaded_excel_files(files):
    init_db()
    upload_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    upload_date_obj = datetime.now().date()
    uploaded_by = str(request.form.get("uploaded_by") or request.form.get("user_name") or "").strip()
    uploader_role = str(request.form.get("uploader_role") or request.form.get("role") or "").strip()
    total_input_rows = 0
    total_added_count = 0
    deferred_90d_count = 0
    total_skipped_dup = 0
    total_enriched_count = 0
    total_blocked_skipped = 0
    wrong_no_dms_healed = 0
    blacklist_reason_counts = {}
    category_counts = {"Free Service": 0, "Paid Service": 0}
    processed_files_count = 0
    batch_ids = []
    unmatched_files = []
    file_errors = []

    with db_session() as conn:
        from db import USE_POSTGRES
        if USE_POSTGRES:
            try:
                conn.execute("SET LOCAL statement_timeout = '180000'")
            except Exception:
                pass
        cce_list = _load_cce_list(conn)
        max_sno_row = conn.execute(
            "SELECT COALESCE(MAX(s_no), MAX(id), 0) AS mx FROM customers"
        ).fetchone()
        start_sno = int(max_sno_row["mx"] or 0) + 1

        existing_all = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, reg_no, frame_no, service_type, service_due_date,
                       last_service_date, last_service_type, last_service_km,
                       mobile_1, mobile_2, address, current_status,
                       blacklist_status, dropped_reason, contacted_status,
                       out_of_station_type, f1_status, f2_status, f3_status,
                       cce_name, prior_alert_cce, actual_service_date, uploaded_at
                FROM customers
                """
            ).fetchall()
        ]

        rows_by_key = {}
        blocked_reason_by_key = {}
        for r in existing_all:
            rk = clean_vehicle_id(r["reg_no"]).lower()
            fk = clean_vehicle_id(r["frame_no"]).lower()
            if rk:
                rows_by_key.setdefault(rk, []).append(r)
            if fk:
                rows_by_key.setdefault(fk, []).append(r)
            if is_blocked_customer_dict({
                "current_status": r["current_status"],
                "blacklist_status": r["blacklist_status"],
                "dropped_reason": r["dropped_reason"],
                "contacted_status": r["contacted_status"],
            }):
                blk_reason = classify_blacklist_reason(r)
                if rk:
                    blocked_reason_by_key[rk] = blk_reason
                if fk:
                    blocked_reason_by_key[fk] = blk_reason

        for file in files:
            current_filename = file.filename
            if not current_filename:
                continue

            file_path = _unique_upload_path(current_filename)
            file.save(file_path)
            cur_fb = conn.execute(
                """
                INSERT INTO upload_batches (batch_type, filename, uploaded_by, uploader_role, uploaded_at)
                VALUES ('followup', ?, ?, ?, ?)
                """,
                (current_filename, uploaded_by, uploader_role, upload_date),
            )
            fu_batch_id = cur_fb.lastrowid
            batch_ids.append(fu_batch_id)
            f_in = 0
            f_add = 0
            f_dup = 0
            f_blk = 0

            try:
                df = read_excel_dynamic_header(file_path, max_scan_rows=20)
                if df is None or df.empty:
                    unmatched_files.append(current_filename)
                    file_errors.append(f"{current_filename}: Empty or unreadable worksheet")
                    continue

                def find_service_type_column():
                    for col in df.columns:
                        clean = re.sub(r"[^a-z0-9]+", " ", str(col).strip().lower()).strip()
                        if ("service type" in clean or "type of service" in clean or "due service" in clean) and "last" not in clean and "previous" not in clean:
                            return col
                    return None

                def find_last_service_type_column():
                    for col in df.columns:
                        clean = re.sub(r"[^a-z0-9]+", " ", str(col).strip().lower()).strip()
                        if ("service type" in clean or "type of service" in clean or "jc type" in clean) and ("last" in clean or "previous" in clean or "sch" in clean):
                            return col
                    return None

                c_name_col = _find_df_col(df, ["customer name", "customer_name", "customer", "name", "cus name"])
                addr1_col = _find_df_col(df, ["address line 1", "addr1", "address1"])
                addr2_col = _find_df_col(df, ["address line 2", "addr2", "address2"])
                addr3_col = _find_df_col(df, ["address line 3", "addr3", "address3"])
                city_col = _find_df_col(df, ["city"])
                area_col = _find_df_col(df, ["area"])
                addr_col = addr1_col or _find_df_col(df, ["address", "customer_address_line", "addr"])

                phone_col = _find_df_col(df, ["phone"])
                mob1_col = _find_df_col(df, ["mobile #1", "mobile no 1", "mobile number 1", "mobile1", "mob 1", "mobile"])
                mob2_col = _find_df_col(df, ["mobile #2", "mobile no 2", "mobile number 2", "mobile2", "mob 2"])
                mob3_col = _find_df_col(df, ["mobile #3", "mobile no 3", "mobile number 3", "mobile3", "mob 3"])
                mob4_col = _find_df_col(df, ["mobile #4", "mobile no 4", "mobile number 4", "mobile4", "mob 4"])
                all_mob_cols = [c for c in df.columns if any(m in str(c).lower() for m in ["mobile", "phone", "mob", "cell"])]

                reg_col = _find_reg_col(df)
                model_col = _find_df_col(df, ["vehicle model", "model"])
                frame_col = _find_frame_col(df)
                sale_date_col = _find_df_col(df, ["sale date", "date of sale", "dof sale"])

                service_type_col = find_service_type_column()
                service_due_col = _find_df_col(df, ["service due date", "service due", "due date"])

                last_loc_col = _find_df_col(df, ["last service location", "service location", "last_service_location"])
                last_date_col = _find_df_col(df, [
                    "last sch jc date", "last service date", "last jc date", "last job card date",
                    "job card date", "jc date", "last_service_date", "last_jc_date",
                    "service date", "last service details",
                ])
                last_type_col = find_last_service_type_column()
                last_km_col = _find_df_col(df, ["last sch jc kms", "last service km", "previous km", "km", "last_service_km"])
                source_col = _find_df_col(df, ["follow-up source", "followup source", "source", "followup_source"])
                branch_col = _find_df_col(df, ["branch", "allocated branch"])

                amc_joining_col = _find_df_col(df, [
                    "amc invoice date", "amc billing date", "amc joining date",
                    "amc join date", "amc date", "amc_invoice_date", "amc_joining_date",
                ])
                amc_valid_col = _find_df_col(df, ["amc valid till", "valid till", "valid_till", "amc valid", "amc_valid_till"])
                amc_availed_col = _find_df_col(df, ["no of service availed", "amc availed", "service availed", "availed", "no_of_service_availed", "amc_availed"])
                amc_pending_col = _find_df_col(df, ["no of service pending", "amc pending", "service pending", "pending", "no_of_service_pending", "amc_pending"])

                temp_parsed_rows = []
                batch_seen_idx = {}
                _rej_buf_s408 = []
                file_has_valid_row = False

                # Preload lookup tables once per file (avoids 30,000+ N+1 Postgres round-trips on 7k-row S408 files)
                _vs_by_frame = {}
                for _vsr in conn.execute("SELECT frame_no, invoice_date, model_color, is_ad FROM vehicle_sales").fetchall():
                    _vfk = clean_vehicle_id(_vsr["frame_no"]).upper()
                    if _vfk:
                        _vs_by_frame[_vfk] = (
                            str(_vsr["invoice_date"] or "").strip(),
                            str(_vsr["model_color"] or "").strip(),
                            int(_vsr["is_ad"] or 0),
                        )
                _sv_nonpdi_keys = set()
                _sv_hist_by_key = {}
                for _svr in conn.execute(
                    "SELECT reg_no, frame_no, job_card_date, service_type, km, jc_status FROM service_vehicles WHERE COALESCE(is_pdi, 0) = 0"
                ).fetchall():
                    _srk = clean_vehicle_id(_svr["reg_no"]).upper()
                    _sfk = clean_vehicle_id(_svr["frame_no"]).upper()
                    if _srk:
                        _sv_nonpdi_keys.add(_srk)
                    if _sfk:
                        _sv_nonpdi_keys.add(_sfk)
                    if "cancel" not in str(_svr["jc_status"] or "").lower():
                        _hitem = {"jc_date": _svr["job_card_date"], "service_type": _svr["service_type"], "km": _svr["km"]}
                        if _srk:
                            _sv_hist_by_key.setdefault(_srk, []).append(_hitem)
                        if _sfk and _sfk != _srk:
                            _sv_hist_by_key.setdefault(_sfk, []).append(_hitem)

                _wnr_hint_keys = set()
                for _wr in conn.execute("SELECT wrong_phone, reg_no, frame_no FROM wrong_numbers_registry WHERE is_active = 1").fetchall():
                    for _wk in (clean_mobile_str(_wr["wrong_phone"]), clean_vehicle_id(_wr["reg_no"]).upper(), clean_vehicle_id(_wr["frame_no"]).upper()):
                        if _wk:
                            _wnr_hint_keys.add(_wk)
                for _cpr in conn.execute("SELECT reg_no, frame_no, phone_normalized FROM customer_phone_statuses WHERE is_wrong_number = 1 OR is_verified_right = 1").fetchall():
                    for _wk in (clean_mobile_str(_cpr["phone_normalized"]), clean_vehicle_id(_cpr["reg_no"]).upper(), clean_vehicle_id(_cpr["frame_no"]).upper()):
                        if _wk:
                            _wnr_hint_keys.add(_wk)

                for _, row in df.iterrows():
                    def safe_get(col_name):
                        if col_name and col_name in df.columns and pd.notna(row[col_name]):
                            val = str(row[col_name]).strip()
                            if val.lower() not in {"nan", "nat", "none"}:
                                return val
                        return ""

                    reg_no = clean_vehicle_id(safe_get(reg_col))
                    frame_no = clean_vehicle_id(safe_get(frame_col))
                    if reg_no and reg_no == frame_no:
                        reg_no = ""

                    if not reg_no and not frame_no:
                        continue

                    file_has_valid_row = True
                    total_input_rows += 1
                    f_in += 1
                    reg_key = reg_no.lower()
                    frame_key = frame_no.lower()

                    blk_reason = (
                        blocked_reason_by_key.get(reg_key)
                        or blocked_reason_by_key.get(frame_key)
                    )
                    if blk_reason:
                        total_blocked_skipped += 1
                        f_blk += 1
                        blacklist_reason_counts[blk_reason] = blacklist_reason_counts.get(blk_reason, 0) + 1
                        _rej_buf_s408.append((
                            str(fu_batch_id or ""), "S408", str(current_filename or ""),
                            str(reg_no or ""), str(frame_no or ""), str(safe_get(c_name_col) or "N/A"), "", "",
                            f"Blocked ({blk_reason})",
                        ))
                        continue

                    _vs_hit_pre = _vs_by_frame.get(frame_no.upper()) if frame_no else None
                    _is_ad_restricted = bool(
                        _vs_hit_pre and _vs_hit_pre[2] == 1
                        and frame_no.upper() not in _sv_nonpdi_keys
                        and (not reg_no or reg_no.upper() not in _sv_nonpdi_keys)
                    )
                    if _is_ad_restricted:
                        total_blocked_skipped += 1
                        f_blk += 1
                        blacklist_reason_counts["AD Sub-Dealer (Not Serviced Yet)"] = (
                            blacklist_reason_counts.get("AD Sub-Dealer (Not Serviced Yet)", 0) + 1
                        )
                        _rej_buf_s408.append((
                            str(fu_batch_id or ""), "S408", str(current_filename or ""),
                            str(reg_no or ""), str(frame_no or ""), str(safe_get(c_name_col) or "N/A"), "", "",
                            "Restricted (Sub-Dealer AD Vehicle - 0 Service)",
                        ))
                        continue

                    cust_name = safe_get(c_name_col) or "N/A"
                    addr_parts = [
                        safe_get(addr1_col) if addr1_col else safe_get(addr_col),
                        safe_get(addr2_col),
                        safe_get(addr3_col),
                        safe_get(area_col),
                        safe_get(city_col),
                    ]
                    address = ", ".join(dict.fromkeys([p for p in addr_parts if p]))

                    extracted_mobiles = []
                    for mc in [mob1_col, mob2_col, mob3_col, mob4_col, phone_col]:
                        m_val = clean_mobile_str(safe_get(mc))
                        if m_val:
                            extracted_mobiles.append(m_val)
                    if not extracted_mobiles and all_mob_cols:
                        for col in all_mob_cols:
                            m_val = clean_mobile_str(safe_get(col))
                            if m_val:
                                extracted_mobiles.append(m_val)

                    unique_mobiles = list(dict.fromkeys(extracted_mobiles))
                    fin_m1 = unique_mobiles[0] if len(unique_mobiles) > 0 else ""
                    fin_m2 = unique_mobiles[1] if len(unique_mobiles) > 1 else ""
                    fin_m3 = unique_mobiles[2] if len(unique_mobiles) > 2 else ""
                    fin_m4 = unique_mobiles[3] if len(unique_mobiles) > 3 else ""

                    model = safe_get(model_col)
                    sale_date = format_date_iso(parse_date_obj(safe_get(sale_date_col))) if sale_date_col else ""
                    if not sale_date and frame_no:
                        vs_row = _vs_by_frame.get(frame_no.upper())
                        if vs_row:
                            sale_date = vs_row[0]
                            if not model and vs_row[1]:
                                model = vs_row[1]

                    raw_serv_type = safe_get(service_type_col)
                    service_type = format_exact_service_type(raw_serv_type, current_filename)
                    incoming_ord = parse_free_ordinal(raw_serv_type or service_type)

                    service_due_date = format_date_iso(parse_date_obj(safe_get(service_due_col))) if service_due_col else ""
                    last_loc = safe_get(last_loc_col)
                    last_dt_obj = parse_date_obj(safe_get(last_date_col)) if last_date_col else None
                    sale_dt_obj = parse_date_obj(sale_date) if sale_date else None
                    today_d_up = datetime.now().date()
                    if last_dt_obj and (last_dt_obj > today_d_up or (sale_dt_obj and last_dt_obj < sale_dt_obj)):
                        last_dt_obj = None
                    last_date = format_date_iso(last_dt_obj) if last_dt_obj else ""
                    last_type_cls = classify_service_vehicle_entry(safe_get(last_type_col)) if last_date else None
                    last_service_type_val = last_type_cls["label"] if (last_type_cls and last_type_cls["affects_last_service"]) else ""
                    last_km = safe_get(last_km_col).split(".")[0] if last_km_col else ""
                    branch_v = safe_get(branch_col)

                    # Never admit an already-expired Free Service (e.g. Sep/Oct 1st Free) from S408:
                    # advance to the currently valid Free/Paid stage using compute_vehicle_service_plan.
                    if incoming_ord in (1, 2, 3):
                        _eff_sale_s408 = sale_date
                        if not _eff_sale_s408 and service_due_date and service_due_date < today_d_up.isoformat():
                            try:
                                from service_schedule import get_model_schedule
                                _, _sch_s408 = get_model_schedule(model)
                                _steps_s408 = _sch_s408.get("free_steps") or []
                                if incoming_ord <= len(_steps_s408):
                                    _due_d_s408 = parse_date_obj(service_due_date)
                                    if _due_d_s408:
                                        _eff_sale_s408 = (_due_d_s408 - timedelta(days=int(_steps_s408[incoming_ord - 1][0]))).isoformat()
                            except Exception:
                                pass
                        if _eff_sale_s408:
                            _sv_hist_s408 = list(_sv_hist_by_key.get(frame_no.upper()) or _sv_hist_by_key.get(reg_no.upper()) or [])
                            _plan_408 = compute_vehicle_service_plan(
                                model, _eff_sale_s408, _sv_hist_s408, today_dt=today_d_up, frame_no=frame_no
                            )
                            _plan_ord = parse_free_ordinal(_plan_408.get("service_type") or "")
                            if ("paid" in str(_plan_408.get("service_type") or "").lower()) or (_plan_ord > incoming_ord):
                                service_type = _plan_408["service_type"]
                                service_due_date = _plan_408.get("service_due_date") or service_due_date
                                incoming_ord = _plan_ord

                    # If S408 explicitly specifies 4th/5th Free Service for a frame_no, record per-frame override & update open row
                    if incoming_ord in (4, 5) and frame_no:
                        conn.execute(
                            """
                            INSERT INTO vehicle_free_service_overrides
                                (frame_no, reg_no, model, max_free_ord, service_type, service_due_date, source_file, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(frame_no) DO UPDATE SET
                                reg_no = COALESCE(NULLIF(excluded.reg_no, ''), reg_no),
                                model = COALESCE(NULLIF(excluded.model, ''), model),
                                max_free_ord = CASE WHEN excluded.max_free_ord > max_free_ord THEN excluded.max_free_ord ELSE max_free_ord END,
                                service_type = excluded.service_type,
                                service_due_date = COALESCE(NULLIF(excluded.service_due_date, ''), service_due_date),
                                source_file = excluded.source_file,
                                updated_at = excluded.updated_at
                            """,
                            (frame_no.upper(), reg_no, model, incoming_ord, service_type, service_due_date, current_filename, upload_date),
                        )
                        try:
                            from service_schedule import invalidate_schedule_caches
                            invalidate_schedule_caches()
                        except Exception:
                            pass

                    matched_existing = []
                    seen_ids = set()
                    for k in (reg_key, frame_key):
                        if k:
                            for er in rows_by_key.get(k, []):
                                if er["id"] not in seen_ids:
                                    seen_ids.add(er["id"])
                                    matched_existing.append(er)

                    _needs_heal_s408 = bool(
                        matched_existing
                        or (reg_no and reg_no.upper() in _wnr_hint_keys)
                        or (frame_no and frame_no.upper() in _wnr_hint_keys)
                        or any(m in _wnr_hint_keys for m in unique_mobiles)
                    )
                    if _needs_heal_s408:
                        dms_heal_s408 = apply_dms_wrong_number_auto_heal(
                            conn,
                            reg_no=reg_no,
                            frame_no=frame_no,
                            customer_id=(matched_existing[0]["id"] if matched_existing else None),
                            incoming_mobiles=unique_mobiles,
                            existing_mobiles=[matched_existing[0].get("mobile_1"), matched_existing[0].get("mobile_2")] if matched_existing else [],
                            source=f"DMS S408 ({current_filename})",
                            actor_name=uploaded_by or "Uploader",
                        )
                        if dms_heal_s408.get("healed"):
                            wrong_no_dms_healed += 1
                        healed_list = dms_heal_s408.get("final_mobiles") or unique_mobiles
                    else:
                        healed_list = unique_mobiles
                    fin_m1 = healed_list[0] if len(healed_list) > 0 else ""
                    fin_m2 = healed_list[1] if len(healed_list) > 1 else ""
                    fin_m3 = healed_list[2] if len(healed_list) > 2 else ""
                    fin_m4 = healed_list[3] if len(healed_list) > 3 else ""

                    # Alternate & update the particular frame_no vehicle if S408 gives 4th/5th Free over Paid or lower Free
                    if incoming_ord in (4, 5):
                        for ex_row in matched_existing:
                            ex_st = str(ex_row.get("current_status") or "").strip().lower()
                            if any(tok in ex_st for tok in ("service done", "blacklisted", "vehicle sold", "dropped", "skipped")):
                                continue
                            ex_svc = str(ex_row.get("service_type") or "").strip()
                            ex_ord = parse_free_ordinal(ex_svc)
                            if "paid" in ex_svc.lower() or (ex_ord > 0 and ex_ord < incoming_ord):
                                conn.execute(
                                    "UPDATE customers SET service_type = ?, service_due_date = COALESCE(NULLIF(?, ''), service_due_date), updated_at = ? WHERE id = ?",
                                    (service_type, service_due_date, upload_date, ex_row["id"]),
                                )
                                ex_row["service_type"] = service_type
                                if service_due_date:
                                    ex_row["service_due_date"] = service_due_date

                    # Mark older open Free Services as Service Skipped when a higher Free Service ordinal arrives
                    if incoming_ord > 1:
                        for old_row in matched_existing:
                            old_st_v = str(old_row["current_status"] or "").strip().lower()
                            old_ord = parse_free_ordinal(old_row["service_type"])
                            if old_ord > 0 and old_ord < incoming_ord and "service done" not in old_st_v and "skipped" not in old_st_v:
                                conn.execute(
                                    "UPDATE customers SET current_status = ?, updated_at = ? WHERE id = ?",
                                    ("Service Skipped", upload_date, old_row["id"]),
                                )
                                old_row["current_status"] = "Service Skipped"

                    dup_row = _find_duplicate_existing_row(matched_existing, service_type, service_due_date, last_date)
                    if dup_row is not None:
                        total_skipped_dup += 1
                        f_dup += 1
                        _rej_buf_s408.append((
                            str(fu_batch_id or ""), "S408", str(current_filename or ""),
                            str(reg_no or ""), str(frame_no or ""), str(cust_name or ""), "", str(service_due_date or last_date or ""),
                            "Duplicate / Already Exists in Follow-up",
                        ))
                        updates = {}
                        for col_name, new_v in (
                            ("last_service_date", last_date),
                            ("last_service_type", last_service_type_val),
                            ("last_service_km", last_km),
                            ("service_due_date", service_due_date),
                            ("mobile_1", fin_m1),
                            ("mobile_2", fin_m2),
                            ("address", address),
                        ):
                            if new_v and _is_blank(dup_row.get(col_name)):
                                updates[col_name] = new_v
                                dup_row[col_name] = new_v
                        if updates and dup_row.get("id"):
                            set_clause = ", ".join(f"{k} = ?" for k in updates) + ", updated_at = ?"
                            params = list(updates.values()) + [upload_date, dup_row["id"]]
                            conn.execute(f"UPDATE customers SET {set_clause} WHERE id = ?", params)
                            total_enriched_count += len(updates)
                        continue

                    amc_joining = format_date_iso(parse_date_obj(safe_get(amc_joining_col))) if amc_joining_col else ""
                    amc_valid = format_date_iso(parse_date_obj(safe_get(amc_valid_col))) if amc_valid_col else ""
                    if amc_joining and amc_valid:
                        raw_availed = safe_get(amc_availed_col)
                        amc_availed = raw_availed.split(".")[0] if raw_availed else "0"
                        raw_pending = safe_get(amc_pending_col)
                        amc_pending = raw_pending.split(".")[0] if raw_pending else "0"
                    else:
                        amc_joining = ""
                        amc_valid = ""
                        amc_availed = ""
                        amc_pending = ""

                    source = clean_source_name(current_filename, safe_get(source_col))

                    # Intra-batch deduplication: prevent same vehicle appearing twice in same upload
                    batch_dup_idx = None
                    for bk in (reg_key, frame_key):
                        if bk and bk in batch_seen_idx:
                            batch_dup_idx = batch_seen_idx[bk]
                            break
                    if batch_dup_idx is not None:
                        prev_b = temp_parsed_rows[batch_dup_idx]
                        for mk, mv in (("fin_m1", fin_m1), ("fin_m2", fin_m2), ("address", address), ("last_date", last_date), ("service_due_date", service_due_date)):
                            if mv and not prev_b.get(mk):
                                prev_b[mk] = mv
                        total_skipped_dup += 1
                        f_dup += 1
                        _rej_buf_s408.append((
                            str(fu_batch_id or ""), "S408", str(current_filename or ""),
                            str(reg_no or ""), str(frame_no or ""), str(cust_name or ""), "", str(service_due_date or last_date or ""),
                            "Intra-batch Duplicate (Same Vehicle in Upload)",
                        ))
                        continue

                    new_b_idx = len(temp_parsed_rows)
                    if reg_key:
                        batch_seen_idx[reg_key] = new_b_idx
                    if frame_key:
                        batch_seen_idx[frame_key] = new_b_idx

                    temp_parsed_rows.append({
                        "cust_name": cust_name, "address": address,
                        "fin_m1": fin_m1, "fin_m2": fin_m2, "fin_m3": fin_m3, "fin_m4": fin_m4,
                        "reg_no": reg_no, "model": model, "frame_no": frame_no, "sale_date": sale_date,
                        "service_type": service_type, "amc_joining": amc_joining, "amc_valid": amc_valid,
                        "amc_availed": amc_availed, "amc_pending": amc_pending,
                        "service_due_date": service_due_date, "last_loc": last_loc, "last_date": last_date,
                        "last_service_type_val": last_service_type_val, "last_km": last_km,
                        "source": source, "branch": branch_v,
                    })

                if temp_parsed_rows:
                    df_temp = pd.DataFrame(temp_parsed_rows)
                    df_temp["serv_cat"] = df_temp["service_type"].apply(get_service_category)
                    df_temp = df_temp.sort_values(
                        by=["serv_cat", "service_type", "sale_date", "last_date", "amc_pending"],
                        ascending=[True, True, False, False, False],
                        na_position="last",
                    )

                    sv_latest_map = build_sv_latest_date_map(conn)
                    sv_latest_br_map = _build_latest_service_branch_map(conn)
                    sv_sale_map = {}
                    for svr in conn.execute("SELECT reg_no, frame_no, sale_date FROM service_vehicles WHERE TRIM(COALESCE(sale_date,'')) != '' ORDER BY job_card_date DESC, id DESC").fetchall():
                        sd_s = format_date_iso(parse_date_obj(svr["sale_date"])) or str(svr["sale_date"] or "").strip()
                        if sd_s:
                            for sk in (clean_vehicle_id(svr["reg_no"]).lower(), clean_vehicle_id(svr["frame_no"]).lower()):
                                if sk and sk not in sv_sale_map:
                                    sv_sale_map[sk] = sd_s
                    cat_counters = {"Free Service": 0, "Paid Service": 0}
                    f_def90 = 0
                    _cust_insert_params = []
                    for serv_cat, group in df_temp.groupby("serv_cat", sort=False):
                        for _, r in group.iterrows():
                            last_dt_obj = parse_date_obj(r["last_date"])
                            rk = clean_vehicle_id(r["reg_no"]).lower()
                            fk = clean_vehicle_id(r["frame_no"]).lower()
                            if not str(r.get("sale_date") or "").strip():
                                r["sale_date"] = sv_sale_map.get(rk) or sv_sale_map.get(fk) or ""
                            if not normalize_branch_label(r.get("branch", "")):
                                inferred_br = sv_latest_br_map.get(rk) or sv_latest_br_map.get(fk) or ""
                                if not inferred_br and r.get("last_loc"):
                                    loc_br = normalize_branch_label(r["last_loc"])
                                    if loc_br in ("Rathinam Nagar", "Palanichettipatti"):
                                        inferred_br = loc_br
                                r["branch"] = inferred_br
                            else:
                                r["branch"] = normalize_branch_label(r["branch"])
                            sv_dt = sv_latest_map.get(rk) or sv_latest_map.get(fk)
                            if sv_dt and (not last_dt_obj or sv_dt > last_dt_obj):
                                last_dt_obj = sv_dt
                                r["last_date"] = format_date_iso(sv_dt)
                            within_90d = bool(last_dt_obj and (upload_date_obj - last_dt_obj).days < SERVICE_WINDOW_DAYS)
                            if within_90d:
                                assigned_cce = ""
                                assigned_cce_mob = ""
                                init_cur_status = "Deferred - Within 90 Days"
                                def_until_iso = format_date_iso(last_dt_obj + timedelta(days=SERVICE_WINDOW_DAYS))
                                excl_reason = "Within 90 Days of Last Service"
                                deferred_90d_count += 1
                                f_def90 += 1
                            else:
                                idx_c = cat_counters.get(serv_cat, 0)
                                _pre_cce_rows = (rows_by_key.get(rk, []) + rows_by_key.get(fk, [])) if (rk or fk) else []
                                assigned_cce, assigned_cce_mob = _pick_cce_excluding_recent(
                                    conn, cce_list, serv_cat, idx_c,
                                    reg_no=r["reg_no"], frame_no=r["frame_no"], ref_date=upload_date_obj, branch=r.get("branch", ""),
                                    preloaded_rows=_pre_cce_rows,
                                )
                                cat_counters[serv_cat] = idx_c + 1
                                category_counts[serv_cat] = category_counts.get(serv_cat, 0) + 1
                                init_cur_status = ""
                                def_until_iso = ""
                                excl_reason = ""
                            _cust_insert_params.append((
                                start_sno, upload_date, r["cust_name"], r["address"],
                                r["fin_m1"], r["fin_m2"], r["fin_m3"], r["fin_m4"],
                                r["reg_no"], r["model"], r["frame_no"], r["sale_date"], r["service_type"],
                                r["amc_joining"], r["amc_valid"], r["amc_availed"], r["amc_pending"],
                                r["service_due_date"], r["last_loc"], r["last_date"],
                                r["last_service_type_val"], r["last_km"], r["source"],
                                assigned_cce, assigned_cce_mob, r["branch"], fu_batch_id,
                                init_cur_status, def_until_iso, excl_reason,
                                upload_date, upload_date,
                            ))
                            new_rec = {
                                "id": None,
                                "reg_no": r["reg_no"],
                                "frame_no": r["frame_no"],
                                "service_type": r["service_type"],
                                "service_due_date": r["service_due_date"],
                                "last_service_date": r["last_date"],
                                "last_service_type": r["last_service_type_val"],
                                "last_service_km": r["last_km"],
                                "mobile_1": r["fin_m1"],
                                "mobile_2": r["fin_m2"],
                                "address": r["address"],
                                "current_status": init_cur_status,
                                "cce_name": assigned_cce,
                                "prior_alert_cce": "",
                                "actual_service_date": "",
                                "uploaded_at": upload_date,
                            }
                            rk = r["reg_no"].lower()
                            fk = r["frame_no"].lower()
                            if rk:
                                rows_by_key.setdefault(rk, []).append(new_rec)
                            if fk:
                                rows_by_key.setdefault(fk, []).append(new_rec)

                            start_sno += 1
                            if not within_90d:
                                total_added_count += 1
                                f_add += 1

                    _ins_sql_cust = """
                        INSERT INTO customers (
                            s_no, uploaded_at, customer_name, address,
                            mobile_1, mobile_2, mobile_3, mobile_4,
                            reg_no, model, frame_no, sale_date, service_type,
                            amc_joining_date, amc_valid_till, amc_availed, amc_pending,
                            service_due_date, last_service_location, last_service_date,
                            last_service_type, last_service_km, source,
                            cce_name, cce_mobile, branch, upload_batch_id,
                            current_status, deferred_until, excluded_90d_reason,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """
                    for _ci in range(0, len(_cust_insert_params), 100):
                        conn.executemany(_ins_sql_cust, _cust_insert_params[_ci:_ci + 100])

                    _flush_rejected_records_batch(conn, _rej_buf_s408)
                    _rej_buf_s408.clear()

                    conn.execute(
                        "UPDATE upload_batches SET excluded_count = ? WHERE id = ?",
                        (f_def90, fu_batch_id),
                    )

                if _rej_buf_s408:
                    _flush_rejected_records_batch(conn, _rej_buf_s408)
                    _rej_buf_s408.clear()

                conn.execute(
                    """
                    UPDATE upload_batches
                    SET total_input_rows = ?, added_count = ?, skipped_dup = ?, blocked_skipped = ?
                    WHERE id = ?
                    """,
                    (f_in, f_add, f_dup, f_blk, fu_batch_id),
                )
                if not file_has_valid_row:
                    unmatched_files.append(current_filename)
                processed_files_count += 1
            except Exception as ex:
                unmatched_files.append(current_filename)
                file_errors.append(f"{current_filename}: {ex}")
            finally:
                if os.path.exists(file_path):
                    os.remove(file_path)

        sync_res = sync_service_vehicles_to_followup(conn=conn)
        log_sync_event(
            conn,
            action_type="upload_excel",
            summary=f"Processed {processed_files_count} file(s), input {total_input_rows}, added {total_added_count}, skipped {total_skipped_dup} dup, blocked {total_blocked_skipped}",
            details={
                "files_processed": processed_files_count,
                "total_input_rows": total_input_rows,
                "added_count": total_added_count,
                "skipped_dup": total_skipped_dup,
                "enriched_fields": total_enriched_count,
                "blocked_skipped": total_blocked_skipped,
                "wrong_no_dms_healed": wrong_no_dms_healed,
                "blacklist_reason_counts": blacklist_reason_counts,
                "category_counts": category_counts,
                "sync_matched": sync_res["matched_count"],
                "unmatched_files": unmatched_files,
                "file_errors": file_errors,
            },
        )

    unmatched_note = ""
    if unmatched_files:
        err_detail = f" ({'; '.join(file_errors)})" if file_errors else ""
        unmatched_note = f" | இந்த ஃபைலோட டேட்டா மேட்ச் ஆகல: {', '.join(unmatched_files)}{err_detail}"

    reason_parts = [f"{k}: {v}" for k, v in blacklist_reason_counts.items()]
    reason_text = f" ({', '.join(reason_parts)})" if reason_parts else ""

    rejected_count = 0
    if batch_ids:
        with db_session() as rconn:
            ph = ",".join("?" for _ in batch_ids)
            rrow = rconn.execute(
                f"SELECT COUNT(*) AS cnt FROM upload_rejected_records WHERE batch_id IN ({ph})",
                [str(b) for b in batch_ids],
            ).fetchone()
            rejected_count = int(rrow["cnt"] or 0) if rrow else 0

    return jsonify({
        "status": "success",
        "unmatched_files": unmatched_files,
        "summary": {
            "files_processed": processed_files_count,
            "total_input_rows": total_input_rows,
            "added_count": total_added_count,
            "deferred_90d_count": deferred_90d_count,
            "skipped_dup": total_skipped_dup,
            "enriched_fields": total_enriched_count,
            "blocked_skipped": total_blocked_skipped,
            "wrong_no_dms_healed": wrong_no_dms_healed,
            "rejected_count": rejected_count,
            "blacklist_reason_counts": blacklist_reason_counts,
            "category_counts": category_counts,
            "batch_ids": batch_ids,
            "sync_matched": sync_res["matched_count"],
            "sync_breakdown": sync_res.get("breakdown") or {},
        },
        "message": (
            f"Follow-up Upload: Processed {processed_files_count} file(s) | Total Input: {total_input_rows}. "
            f"Active Added: {total_added_count}, Within 90 Days Staged (Excluded): {deferred_90d_count}, "
            f"Duplicates Skipped: {total_skipped_dup} (filled {total_enriched_count} blank field(s)), "
            f"Blocked Blacklisted: {total_blocked_skipped}{reason_text}. "
            f"Synced {sync_res['matched_count']} Service Done record(s).{unmatched_note}"
        ),
    })


def pull_serviced_vehicles_90d_to_followup(conn=None, skip_promote=False):
    """
    Pull vehicles from `service_vehicles` (all non-PDI types: Free Service, Paid Service,
    PSF, Rework, Running Repair, Accident Work) whose LATEST Job Card date is >= 90 days ago
    with no newer service after it, and insert into `customers` under `Paid Service`.
    """
    def _run(c):
        from db import USE_POSTGRES
        if USE_POSTGRES:
            try:
                c.execute("SET LOCAL statement_timeout = '180000'")
            except Exception:
                pass
        if not skip_promote:
            promote_due_90d_customers(conn=c, skip_repair=True)
        cce_list = _load_cce_list(c)
        sv_rows = c.execute(
            """
            SELECT reg_no, frame_no, model, customer_name, mobile, mobile_1, mobile_2,
                   branch, resolved_branch, advisor_name, job_card_date, service_type, km, sale_date,
                   COALESCE(is_pdi, 0) AS is_pdi
            FROM service_vehicles
            WHERE COALESCE(is_pdi, 0) = 0
            """
        ).fetchall()

        if not sv_rows:
            return {"added_count": 0}

        # Load V301 vehicle_sales lookup for sale_date / AD check
        vs_by_frame = {}
        for vsr in c.execute("SELECT frame_no, invoice_date, model_color, is_ad FROM vehicle_sales").fetchall():
            fk_vs = str(vsr["frame_no"] or "").strip().upper()
            if fk_vs:
                vs_by_frame[fk_vs] = dict(vsr)

        sv_history_by_veh = {}
        latest_sv_by_veh = {}
        latest_periodic_by_veh = {}
        for rv in sv_rows:
            if int(rv["is_pdi"] or 0) == 1:
                continue
            cls_info = classify_service_vehicle_entry(rv["service_type"])
            if cls_info is None:
                continue

            jc_d = parse_date_obj(rv["job_card_date"])
            if not jc_d:
                continue

            r_no = clean_vehicle_id(rv["reg_no"])
            f_no = clean_vehicle_id(rv["frame_no"])
            if r_no and r_no == f_no:
                r_no = ""
            veh_primary = (r_no or f_no).lower()
            if not veh_primary:
                continue

            sv_history_by_veh.setdefault(veh_primary, []).append({
                "jc_date": jc_d,
                "service_type": cls_info["label"],
                "km": str(rv["km"] or "").split(".")[0].strip(),
            })

            prev = latest_sv_by_veh.get(veh_primary)
            if not prev or jc_d > prev["jc_date"]:
                m_main = clean_mobile_str(rv["mobile"])
                m_1 = clean_mobile_str(rv["mobile_1"]) or m_main
                m_2 = clean_mobile_str(rv["mobile_2"])
                jc_iso_90 = format_date_iso(jc_d)
                eff_br_90 = resolve_staff_branch(
                    c, "advisor", rv["advisor_name"], jc_iso_90,
                    fallback_branch=rv["resolved_branch"] or rv["branch"] or "",
                )
                _sv_entry_90 = {
                    "jc_date": jc_d,
                    "jc_iso": jc_iso_90,
                    "r_no": r_no,
                    "f_no": f_no,
                    "model": str(rv["model"] or "").strip(),
                    "cust_name": str(rv["customer_name"] or "").strip() or "N/A",
                    "m1": m_1,
                    "m2": m_2,
                    "branch": eff_br_90,
                    "km": str(rv["km"] or "").split(".")[0].strip(),
                    "sale_date": format_date_iso(parse_date_obj(rv["sale_date"])) or str(rv["sale_date"] or "").strip(),
                    "svc_label": cls_info["label"],
                }
                latest_sv_by_veh[veh_primary] = _sv_entry_90
                if cls_info["affects_last_service"]:
                    prev_p = latest_periodic_by_veh.get(veh_primary)
                    if not prev_p or jc_d > prev_p["jc_date"]:
                        latest_periodic_by_veh[veh_primary] = _sv_entry_90
            elif cls_info["affects_last_service"]:
                prev_p = latest_periodic_by_veh.get(veh_primary)
                if not prev_p or jc_d > prev_p["jc_date"]:
                    m_main = clean_mobile_str(rv["mobile"])
                    m_1 = clean_mobile_str(rv["mobile_1"]) or m_main
                    m_2 = clean_mobile_str(rv["mobile_2"])
                    jc_iso_90 = format_date_iso(jc_d)
                    eff_br_90 = resolve_staff_branch(
                        c, "advisor", rv["advisor_name"], jc_iso_90,
                        fallback_branch=rv["resolved_branch"] or rv["branch"] or "",
                    )
                    latest_periodic_by_veh[veh_primary] = {
                        "jc_date": jc_d,
                        "jc_iso": jc_iso_90,
                        "r_no": r_no,
                        "f_no": f_no,
                        "model": str(rv["model"] or "").strip(),
                        "cust_name": str(rv["customer_name"] or "").strip() or "N/A",
                        "m1": m_1,
                        "m2": m_2,
                        "branch": eff_br_90,
                        "km": str(rv["km"] or "").split(".")[0].strip(),
                        "sale_date": format_date_iso(parse_date_obj(rv["sale_date"])) or str(rv["sale_date"] or "").strip(),
                        "svc_label": cls_info["label"],
                    }

        cust_rows = c.execute(
            """
            SELECT id, reg_no, frame_no, address, landmark, mobile_1, mobile_2, mobile_3, mobile_4,
                   sale_date, branch, last_service_date, last_service_type, actual_service_date, service_due_date,
                   appointment_date, source, current_status, blacklist_status, dropped_reason, contacted_status,
                   cce_name, prior_alert_cce, uploaded_at
            FROM customers
            ORDER BY id DESC
            """
        ).fetchall()

        today = datetime.now().date()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        blocked_keys = set()
        open_followup_keys = set()
        already_pulled_keys = {}
        latest_cust_info = {}
        recent_cces_by_key = {}

        for rv in cust_rows:
            rk = clean_vehicle_id(rv["reg_no"]).lower()
            fk = clean_vehicle_id(rv["frame_no"]).lower()
            keys = [k for k in (rk, fk) if k]
            if not keys:
                continue

            for k in keys:
                latest_cust_info.setdefault(k, rv)

            rec_ref_dt = (
                parse_date_obj(rv["actual_service_date"])
                or parse_date_obj(rv["last_service_date"])
                or parse_date_obj(rv["uploaded_at"])
            )
            if rec_ref_dt and 0 <= (today - rec_ref_dt).days <= 135:
                for col_v in (rv["cce_name"], rv["prior_alert_cce"]):
                    nm = str(col_v or "").strip().lower()
                    if nm and nm not in {"unassigned", "deferred (within 90d)"}:
                        for k in keys:
                            recent_cces_by_key.setdefault(k, set()).add(nm)

            if is_blocked_customer_dict({
                "current_status": rv["current_status"],
                "blacklist_status": rv["blacklist_status"],
                "dropped_reason": rv["dropped_reason"],
                "contacted_status": rv["contacted_status"],
            }):
                blocked_keys.update(keys)
                continue

            st_low = str(rv["current_status"] or "").strip().lower()
            if not any(tok in st_low for tok in CLOSED_OR_DONE_STATUS_TOKENS):
                open_followup_keys.update(keys)

            ref_dt = (
                parse_date_obj(rv["actual_service_date"])
                or parse_date_obj(rv["last_service_date"])
                or parse_date_obj(rv["appointment_date"])
            )
            if ref_dt:
                for k in keys:
                    if k not in already_pulled_keys or ref_dt > already_pulled_keys[k]:
                        already_pulled_keys[k] = ref_dt

        max_sno_row = c.execute("SELECT COALESCE(MAX(s_no), MAX(id), 0) AS mx FROM customers").fetchone()
        next_sno = int(max_sno_row["mx"] or 0) + 1
        added_count = 0

        # Ensure any existing 90D pulled rows missing last_service_date get their Actual Job Card Date mapped (batched)
        lsd_upd_params = []
        for crow in c.execute(
            """
            SELECT id, reg_no, frame_no, last_service_date, last_service_type, service_due_date
            FROM customers
            WHERE source = ? AND TRIM(COALESCE(last_service_date, '')) = ''
            """,
            (THREE_MONTHS_SOURCE_LABEL,),
        ).fetchall():
            ck = clean_vehicle_id(crow["reg_no"]).lower() or clean_vehicle_id(crow["frame_no"]).lower()
            sv_match = latest_sv_by_veh.get(ck)
            if sv_match and sv_match.get("jc_iso"):
                lsd_upd_params.append((
                    sv_match["jc_iso"],
                    sv_match["svc_label"],
                    format_date_iso(sv_match["jc_date"] + timedelta(days=SERVICE_WINDOW_DAYS)),
                    crow["id"],
                ))
        if lsd_upd_params:
            c.executemany(
                """
                UPDATE customers
                SET last_service_date = ?,
                    last_service_type = CASE WHEN TRIM(COALESCE(last_service_type, '')) = '' THEN ? ELSE last_service_type END,
                    service_due_date = CASE WHEN TRIM(COALESCE(service_due_date, '')) = '' THEN ? ELSE service_due_date END
                WHERE id = ?
                """,
                lsd_upd_params,
            )

        insert_90d_rows = []
        for veh_primary, raw_item in latest_sv_by_veh.items():
            # Always anchor Paid/Free follow-up clock on the latest periodic (Free/Paid) service,
            # NOT a later Running Repair / Rework / PSF visit.
            item = latest_periodic_by_veh.get(veh_primary) or raw_item
            rk = item["r_no"].lower()
            fk = item["f_no"].lower()
            keys = [k for k in (rk, fk) if k]

            if any(k in blocked_keys or k in open_followup_keys for k in keys):
                continue

            # Skip if a follow-up already recorded a service >= this job card date (excluding un-serviced older records)
            latest_cust_dt = None
            for k in keys:
                if k in already_pulled_keys:
                    if not latest_cust_dt or already_pulled_keys[k] > latest_cust_dt:
                        latest_cust_dt = already_pulled_keys[k]

            prev_cust = next((latest_cust_info[k] for k in keys if k in latest_cust_info), None)
            vs_match = vs_by_frame.get(item["f_no"].upper()) if item["f_no"] else None
            sale_date = (
                (str(vs_match["invoice_date"] or "").strip() if vs_match else "")
                or (str(prev_cust["sale_date"] or "").strip() if prev_cust else "")
                or str(item.get("sale_date") or "").strip()
            )
            eff_model = item["model"] or (str(vs_match["model_color"] or "").strip() if vs_match else "")
            is_prev_paid = bool(prev_cust and "paid" in str(prev_cust["last_service_type"] or "").lower())
            sv_hist_list = list(sv_history_by_veh.get(veh_primary, []))
            prev_lsd = parse_date_obj(prev_cust["last_service_date"]) if prev_cust else None
            if prev_lsd and prev_lsd > item["jc_date"]:
                sv_hist_list.append({
                    "jc_date": prev_lsd,
                    "service_type": str(prev_cust["last_service_type"] or "Paid Service").strip(),
                    "km": "",
                })
            plan = compute_vehicle_service_plan(
                eff_model, sale_date, sv_hist_list,
                today_dt=today, dms_paid_locked=is_prev_paid, frame_no=item["f_no"],
            )
            plan_due_dt = parse_date_obj(plan["service_due_date"]) or (item["jc_date"] + timedelta(days=120))
            next_svc_type = plan["service_type"]
            is_free_next = "free" in next_svc_type.lower() or "periodic" in next_svc_type.lower()
            trigger_dt = (plan_due_dt - timedelta(days=7)) if is_free_next else plan_due_dt
            if today < trigger_dt:
                continue
            # Avoid duplicate re-pull only if prev_cust was already created on/after trigger_dt for this cycle
            if prev_cust:
                _pc_up = parse_date_obj(prev_cust["uploaded_at"])
                _pc_act = parse_date_obj(prev_cust["actual_service_date"])
                if _pc_up and _pc_up >= trigger_dt and (not _pc_act or _pc_act >= trigger_dt):
                    continue

            if cce_list:
                matching = pick_matching_cces(cce_list, next_svc_type, branch=item.get("branch", "")) or list(cce_list)
                rec_set = (recent_cces_by_key.get(rk, set()) if rk else set()) | (recent_cces_by_key.get(fk, set()) if fk else set())
                filtered = [cc for cc in matching if cc["name"].strip().lower() not in rec_set]
                pool = filtered if filtered else matching
                if pool:
                    chosen = pool[added_count % len(pool)]
                    assigned_cce, assigned_cce_mob = chosen["name"], chosen["mobile"]
                else:
                    assigned_cce, assigned_cce_mob = "Unassigned", ""
            else:
                assigned_cce, assigned_cce_mob = "Unassigned", ""

            due_dt_iso = format_date_iso(plan_due_dt)

            address = str(prev_cust["address"] or "").strip() if prev_cust else ""
            landmark = str(prev_cust["landmark"] or "").strip() if prev_cust else ""
            branch_v = item["branch"] or (str(prev_cust["branch"] or "").strip() if prev_cust else "")
            m1 = item["m1"] or (clean_mobile_str(prev_cust["mobile_1"]) if prev_cust else "")
            m2 = item["m2"] or (clean_mobile_str(prev_cust["mobile_2"]) if prev_cust else "")
            m3 = clean_mobile_str(prev_cust["mobile_3"]) if prev_cust else ""
            m4 = clean_mobile_str(prev_cust["mobile_4"]) if prev_cust else ""

            insert_90d_rows.append((
                next_sno, now_str, item["cust_name"], address, landmark,
                m1, m2, m3, m4,
                item["r_no"], eff_model, item["f_no"], sale_date, next_svc_type,
                due_dt_iso, item["jc_iso"], item["svc_label"], item["km"],
                THREE_MONTHS_SOURCE_LABEL, assigned_cce, assigned_cce_mob, branch_v, now_str, now_str,
            ))
            next_sno += 1
            added_count += 1
            for k in keys:
                open_followup_keys.add(k)

        if insert_90d_rows:
            _sql_90d_ins = """
                INSERT INTO customers (
                    s_no, uploaded_at, customer_name, address, landmark,
                    mobile_1, mobile_2, mobile_3, mobile_4,
                    reg_no, model, frame_no, sale_date, service_type,
                    service_due_date, last_service_date, last_service_type, last_service_km,
                    source, cce_name, cce_mobile, branch, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
            for _i90 in range(0, len(insert_90d_rows), 100):
                c.executemany(_sql_90d_ins, insert_90d_rows[_i90:_i90 + 100])

        log_sync_event(
            c,
            action_type="sync_3m_due",
            summary=f"Pulled {added_count} 90-day serviced vehicles into Paid Service follow-up",
            details={"added_count": added_count},
        )
        return {"added_count": added_count}

    if conn is not None:
        return _run(conn)
    with db_session() as own_conn:
        return _run(own_conn)


def pull_30d_not_followup_return(conn=None, skip_promote=False):
    """
    Re-open non-blacklisted vehicles whose follow-up ended in contacted/dropped/not-contactable
    without service completion and whose latest follow-up date is >= 30 days old,
    carrying full previous history into `previous_history_json` and `parent_customer_id`.
    """
    def _run(c):
        from db import USE_POSTGRES
        if USE_POSTGRES:
            try:
                c.execute("SET LOCAL statement_timeout = '180000'")
            except Exception:
                pass
        if not skip_promote:
            promote_due_90d_customers(conn=c, skip_repair=True)
        cce_list = _load_cce_list(c)
        cust_rows = c.execute(
            """
            SELECT id, reg_no, frame_no, customer_name, address, landmark,
                   mobile_1, mobile_2, mobile_3, mobile_4, model, sale_date, service_type,
                   amc_joining_date, amc_valid_till, amc_availed, amc_pending,
                   last_service_location, last_service_date, last_service_type, last_service_km,
                   source, cce_name, branch, current_status, contacted_status, dropped_reason, blacklist_status,
                   f1_date, f1_status, f2_due, f2_actual, f2_status, f3_due, f3_actual, f3_status,
                   cb1_date, cb1_actual, cb1_status, cb2_date, cb2_actual, cb2_status, cb3_date, cb3_actual, cb3_status,
                   appointment_date, appointment_through, appointment_calling_date,
                   resched_1_date, resched_1_calling_date, resched_2_date,
                   reentry_creation_date, reentry_due_date, reentry_status,
                   complaint_datetime, customer_complaints, complaint_status, remarks
            FROM customers
            ORDER BY id ASC
            """
        ).fetchall()
        if not cust_rows:
            return {"added_count": 0}

        fu_date_cols = (
            "f1_date", "f2_actual", "f3_actual",
            "cb1_actual", "cb2_actual", "cb3_actual",
            "appointment_calling_date", "resched_1_calling_date",
            "resched_1_date", "resched_2_date", "reentry_creation_date",
            "complaint_datetime",
        )

        today = datetime.now().date()
        blocked_keys = set()
        active_keys = set()
        eligible_candidates = {}

        for rv in cust_rows:
            r_v = clean_vehicle_id(rv["reg_no"]).lower()
            f_v = clean_vehicle_id(rv["frame_no"]).lower()
            keys = [k for k in (r_v, f_v) if k]
            if not keys:
                continue

            if is_blocked_customer_dict({
                "current_status": rv["current_status"],
                "blacklist_status": rv["blacklist_status"],
                "dropped_reason": rv["dropped_reason"],
                "contacted_status": rv["contacted_status"],
            }):
                blocked_keys.update(keys)
                continue

            st_low = str(rv["current_status"] or "").strip().lower()
            if "service done" in st_low:
                active_keys.update(keys)
                continue

            # If the row is still actively open (not started / appointment fixed / in-followup), don't duplicate
            if not any(tok in st_low for tok in CLOSED_OR_DONE_STATUS_TOKENS):
                active_keys.update(keys)
                continue

            latest_fu_dt = None
            for col_name in fu_date_cols:
                pd_val = parse_date_obj(rv[col_name])
                if pd_val and (not latest_fu_dt or pd_val > latest_fu_dt):
                    latest_fu_dt = pd_val

            if latest_fu_dt and (today - latest_fu_dt).days < RETURN_WINDOW_DAYS:
                active_keys.update(keys)
                continue

            if latest_fu_dt and (today - latest_fu_dt).days >= RETURN_WINDOW_DAYS:
                veh_k = r_v or f_v
                prev = eligible_candidates.get(veh_k)
                if not prev or latest_fu_dt > prev["fu_date"]:
                    eligible_candidates[veh_k] = {
                        "fu_date": latest_fu_dt,
                        "rv": rv,
                        "rk": r_v,
                        "fk": f_v,
                    }

        final_candidates = [
            item for item in eligible_candidates.values()
            if not ((item["rk"] and (item["rk"] in blocked_keys or item["rk"] in active_keys))
                    or (item["fk"] and (item["fk"] in blocked_keys or item["fk"] in active_keys)))
        ]
        sv_latest_by_veh = {}
        if final_candidates:
            cand_keys = sorted({k for it in final_candidates for k in (it["rk"], it["fk"]) if k})
            for idx_k in range(0, len(cand_keys), 250):
                chunk = cand_keys[idx_k:idx_k + 250]
                ph = ",".join("?" for _ in chunk)
                for sv in c.execute(
                    f"""
                    SELECT reg_no, frame_no, job_card_date, service_type
                    FROM service_vehicles
                    WHERE REPLACE(REPLACE(LOWER(COALESCE(reg_no, '')), ' ', ''), '-', '') IN ({ph})
                       OR REPLACE(REPLACE(LOWER(COALESCE(frame_no, '')), ' ', ''), '-', '') IN ({ph})
                    """,
                    chunk + chunk,
                ).fetchall():
                    if classify_service_vehicle_entry(sv["service_type"]) is None:
                        continue
                    jc_d = parse_date_obj(sv["job_card_date"])
                    if not jc_d:
                        continue
                    for k in (clean_vehicle_id(sv["reg_no"]).lower(), clean_vehicle_id(sv["frame_no"]).lower()):
                        if k and (k not in sv_latest_by_veh or jc_d > sv_latest_by_veh[k]):
                            sv_latest_by_veh[k] = jc_d

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        max_sno_row = c.execute("SELECT COALESCE(MAX(s_no), MAX(id), 0) AS mx FROM customers").fetchone()
        next_sno = int(max_sno_row["mx"] or 0) + 1
        added_count = 0
        insert_30d_rows = []

        for item in final_candidates:
            rk = item["rk"]
            fk = item["fk"]
            if (rk and (rk in blocked_keys or rk in active_keys)) or (fk and (fk in blocked_keys or fk in active_keys)):
                continue
            keys = [k for k in (rk, fk) if k]
            if any(k in sv_latest_by_veh and sv_latest_by_veh[k] >= item["fu_date"] for k in keys):
                continue

            rv = item["rv"]
            stype_val = str(rv["service_type"] or "").strip() or "Paid Service"
            assigned_cce, assigned_cce_mob = _pick_cce_for_type(cce_list, stype_val, added_count, branch=str(rv["branch"] or ""))

            history_snapshot = {
                "previous_customer_id": rv["id"],
                "previous_source": rv["source"],
                "previous_cce": rv["cce_name"],
                "previous_current_status": rv["current_status"],
                "previous_contacted_status": rv["contacted_status"],
                "previous_dropped_reason": rv["dropped_reason"],
                "f1_date": rv["f1_date"],
                "f1_status": rv["f1_status"],
                "f2_due": rv["f2_due"],
                "f2_actual": rv["f2_actual"],
                "f2_status": rv["f2_status"],
                "f3_due": rv["f3_due"],
                "f3_actual": rv["f3_actual"],
                "f3_status": rv["f3_status"],
                "cb1_date": rv["cb1_date"],
                "cb1_actual": rv["cb1_actual"],
                "cb1_status": rv["cb1_status"],
                "cb2_date": rv["cb2_date"],
                "cb2_actual": rv["cb2_actual"],
                "cb2_status": rv["cb2_status"],
                "cb3_date": rv["cb3_date"],
                "cb3_actual": rv["cb3_actual"],
                "cb3_status": rv["cb3_status"],
                "appointment_date": rv["appointment_date"],
                "appointment_through": rv["appointment_through"],
                "resched_1_date": rv["resched_1_date"],
                "resched_2_date": rv["resched_2_date"],
                "reentry_due_date": rv["reentry_due_date"],
                "reentry_status": rv["reentry_status"],
                "customer_complaints": rv["customer_complaints"],
                "complaint_status": rv["complaint_status"],
                "remarks": rv["remarks"],
                "last_followup_date": format_date_iso(item["fu_date"]),
            }

            prev_rem = str(rv["remarks"] or "").strip()
            tag = f"[30D Return from #{rv['id']} ({rv['current_status'] or 'No Status'} on {format_date_iso(item['fu_date'])})]"
            merged_remarks = f"{prev_rem} | {tag}" if prev_rem else tag

            insert_30d_rows.append((
                next_sno, rv["id"], now_str, rv["customer_name"] or "N/A", rv["address"] or "", rv["landmark"] or "",
                rv["mobile_1"] or "", rv["mobile_2"] or "", rv["mobile_3"] or "", rv["mobile_4"] or "",
                rv["reg_no"] or "", rv["model"] or "", rv["frame_no"] or "", rv["sale_date"] or "", stype_val,
                rv["amc_joining_date"] or "", rv["amc_valid_till"] or "", rv["amc_availed"] or "", rv["amc_pending"] or "",
                rv["last_service_location"] or "", rv["last_service_date"] or "", rv["last_service_type"] or "", rv["last_service_km"] or "",
                THIRTY_DAYS_RETURN_SOURCE_LABEL, assigned_cce, assigned_cce_mob, rv["branch"] or "",
                merged_remarks, json.dumps(history_snapshot, ensure_ascii=False),
                now_str, now_str,
            ))
            next_sno += 1
            added_count += 1
            if rk:
                active_keys.add(rk)
            if fk:
                active_keys.add(fk)

        if insert_30d_rows:
            _sql_30d_ins = """
                INSERT INTO customers (
                    s_no, parent_customer_id, uploaded_at, customer_name, address, landmark,
                    mobile_1, mobile_2, mobile_3, mobile_4,
                    reg_no, model, frame_no, sale_date, service_type,
                    amc_joining_date, amc_valid_till, amc_availed, amc_pending,
                    last_service_location, last_service_date, last_service_type, last_service_km,
                    source, cce_name, cce_mobile, branch, remarks, previous_history_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
            for _i30 in range(0, len(insert_30d_rows), 100):
                c.executemany(_sql_30d_ins, insert_30d_rows[_i30:_i30 + 100])

        log_sync_event(
            c,
            action_type="sync_30d_return",
            summary=f"Re-opened {added_count} non-service vehicle(s) under {THIRTY_DAYS_RETURN_SOURCE_LABEL}",
            details={"added_count": added_count},
        )
        return {"added_count": added_count}

    if conn is not None:
        return _run(conn)
    with db_session() as own_conn:
        return _run(own_conn)


@upload_bp.route("/api/followup/sync_3m_due", methods=["POST"])
def api_sync_3m_due():
    try:
        res = pull_serviced_vehicles_90d_to_followup()
        return jsonify({
            "status": "success",
            "added_count": res["added_count"],
            "message": f"Pull Serviced Vehicles (90D) complete: Added {res['added_count']} vehicle(s) under '{THREE_MONTHS_SOURCE_LABEL}'.",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@upload_bp.route("/api/followup/sync_30d_return", methods=["POST"])
def api_sync_30d_return():
    try:
        res = pull_30d_not_followup_return()
        return jsonify({
            "status": "success",
            "added_count": res["added_count"],
            "message": f"Pull 30D Not Follow-up Return complete: Re-opened {res['added_count']} vehicle(s) under '{THIRTY_DAYS_RETURN_SOURCE_LABEL}'.",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


def _check_uploader_audit_lock():
    """Lock Uploader from uploading until all pending 1st Free Service Dropping Audit cards are resolved."""
    from flask import session
    sess_role = str(session.get("user_role") or "").strip().lower()
    if sess_role != "uploader":
        return None
    from db import count_pending_free_service_audit
    init_db()
    with db_session() as conn:
        pending_cnt = count_pending_free_service_audit(conn)
    if pending_cnt > 0:
        return jsonify({
            "status": "error",
            "audit_lock": True,
            "pending_audit_count": pending_cnt,
            "message": f"⚠️ 1st Free Service Dropping Audit-ல் {pending_cnt} வண்டிகள் Pending உள்ளன! முதலில் Follow-up Dashboard → 🔍 1st Free Dropping Audit சென்று அனைத்தையும் Approve / Reject செய்த பிறகே புதிய Upload செய்ய முடியும்.",
        }), 403
    return None


@upload_bp.route("/api/upload_excel", methods=["POST"])
def upload_excel():
    _lk = _check_uploader_audit_lock()
    if _lk:
        return _lk
    files = request.files.getlist("files[]")
    if not files or files[0].filename == "":
        files = request.files.getlist("file")

    if not files or files[0].filename == "":
        return jsonify({"status": "error", "message": "No files uploaded!"}), 400

    try:
        return _process_uploaded_excel_files(files)
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


def _to_float_clean(val):
    try:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return 0.0
        s = str(val).strip().replace(",", "")
        if not s or s.lower() in {"nan", "none", "nat", "-"}:
            return 0.0
        return float(s)
    except Exception:
        return 0.0


def _dedup_mobile_slots(*raw_vals):
    """Deduplicate mobile/phone values while preserving order and return up to 4 clean mobile strings."""
    seen = set()
    out = []
    for rv in raw_vals:
        m = clean_mobile_str(rv)
        if m and m not in seen:
            seen.add(m)
            out.append(m)
            if len(out) >= 4:
                break
    while len(out) < 4:
        out.append("")
    return out[0], out[1], out[2], out[3]


def _is_pdi_job(raw_type):
    low = re.sub(r"\s+", " ", str(raw_type or "").strip().lower())
    return "pdi" in low or "pre delivery" in low


def _has_open_customer_row(conn, reg_no="", frame_no=""):
    """Single Source of Truth guard: True if an unclosed row already exists in customers for reg_no or frame_no."""
    rk = clean_vehicle_id(reg_no).upper()
    fk = clean_vehicle_id(frame_no).upper()
    if not rk and not fk:
        return False
    rows = conn.execute(
        """
        SELECT current_status FROM customers
        WHERE (? != '' AND REPLACE(UPPER(TRIM(COALESCE(reg_no, ''))), ' ', '') = ?)
           OR (? != '' AND REPLACE(UPPER(TRIM(COALESCE(frame_no, ''))), ' ', '') = ?)
        """,
        (rk, rk, fk, fk),
    ).fetchall()
    for r in rows:
        st_low = str(r["current_status"] or "").strip().lower()
        if not any(tok in st_low for tok in CLOSED_OR_DONE_STATUS_TOKENS):
            return True
    return False


def deduplicate_open_customers(conn):
    """Merge & remove duplicate customer rows cleanly using Union-Find across reg_no + frame_no."""
    res = cleanup_duplicate_customers(conn)
    return int(res.get("rows_deleted", 0))


def _is_ad_restricted_vehicle(conn, frame_no, reg_no=""):
    """
    Rule #2 & #3:
    - If frame_no is in vehicle_sales with is_ad=1 AND has 0 non-PDI service_vehicles records -> Restrict (True).
    - If it has >= 1 non-PDI service_vehicles record (via S605) -> Allow (False).
    - If not in vehicle_sales -> Outside dealer -> Allow (False).
    """
    fk = clean_vehicle_id(frame_no).upper()
    rk = clean_vehicle_id(reg_no).upper()
    if not fk:
        return False
    vs_row = conn.execute(
        "SELECT is_ad FROM vehicle_sales WHERE UPPER(TRIM(frame_no)) = ?",
        (fk,),
    ).fetchone()
    if not vs_row or int(vs_row["is_ad"] or 0) == 0:
        return False
    sv_hit = conn.execute(
        """
        SELECT 1 FROM service_vehicles
        WHERE COALESCE(is_pdi, 0) = 0
          AND (UPPER(TRIM(frame_no)) = ? OR (? != '' AND UPPER(TRIM(reg_no)) = ?))
        LIMIT 1
        """,
        (fk, rk, rk),
    ).fetchone()
    return sv_hit is None


def sync_v301_ad_cleanup_and_own_pull(conn, now_dt_str=""):
    """
    1. Remove untouched AD vehicles (is_ad=1 with 0 non-PDI service_vehicles) from customers.
    2. Auto-pull V301 Own Sales (is_ad=0 with 0 non-PDI service_vehicles) into customers.
    3. Safely reschedule untouched ('Follow-up Not Started') open customers using Date of Sale + model schedule.
    """
    now_str = now_dt_str or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    today_dt = datetime.now().date()
    dedup_removed = deduplicate_open_customers(conn)

    # Non-PDI service history by frame_no & reg_no (+ DMS Paid Service Lock)
    sv_hist_by_frame = {}
    sv_hist_by_reg = {}
    sv_sale_by_frame = {}
    paid_locked_frames = set()
    paid_locked_regs = set()
    for rv in conn.execute(
        """
        SELECT frame_no, reg_no, job_card_date, service_type, km, sale_date, model
        FROM service_vehicles
        WHERE COALESCE(is_pdi, 0) = 0
        """
    ).fetchall():
        cls_info = classify_service_vehicle_entry(rv["service_type"])
        if cls_info is None:
            continue
        fk = clean_vehicle_id(rv["frame_no"]).upper()
        rk = clean_vehicle_id(rv["reg_no"]).upper()
        if "paid" in str(cls_info["label"] or "").lower() or "paid" in str(rv["service_type"] or "").lower():
            if fk:
                paid_locked_frames.add(fk)
            if rk:
                paid_locked_regs.add(rk)
        jc_d = parse_date_obj(rv["job_card_date"])
        if not jc_d:
            continue
        entry = {"jc_date": jc_d, "service_type": cls_info["label"], "km": str(rv["km"] or "").split(".")[0].strip()}
        if fk:
            sv_hist_by_frame.setdefault(fk, []).append(entry)
            if rv["sale_date"] and fk not in sv_sale_by_frame:
                sv_sale_by_frame[fk] = str(rv["sale_date"]).strip()
        if rk:
            sv_hist_by_reg.setdefault(rk, []).append(entry)

    vs_by_frame = {}
    for vsr in conn.execute("SELECT * FROM vehicle_sales").fetchall():
        fk = clean_vehicle_id(vsr["frame_no"]).upper()
        if fk:
            vs_by_frame[fk] = dict(vsr)

    # 1. AD Cleanup (only untouched rows)
    cce_list = _load_cce_list(conn)
    cce_type_by_name = {
        str(c.get("name") or "").strip().lower(): str(c.get("type") or c.get("followup_type") or "").strip().lower()
        for c in cce_list
    }
    ad_removed = 0
    rescheduled_count = 0
    reassigned_count = 0
    open_cust_frames = set()
    open_cust_regs = set()

    cust_rows = conn.execute("SELECT * FROM customers").fetchall()
    for cr in cust_rows:
        crd = dict(cr)
        fk = clean_vehicle_id(crd.get("frame_no")).upper()
        rk = clean_vehicle_id(crd.get("reg_no")).upper()
        st_low = str(crd.get("current_status") or "").strip().lower()
        is_closed = any(tok in st_low for tok in CLOSED_OR_DONE_STATUS_TOKENS)
        if not is_closed:
            if fk:
                open_cust_frames.add(fk)
            if rk:
                open_cust_regs.add(rk)

        if is_closed:
            continue

        started = has_followup_started(crd) or bool(str(crd.get("first_msg_sent_date") or "").strip())
        final_st = str(crd.get("service_type") or "").strip()

        if not started:
            has_sv = (fk in sv_hist_by_frame) or (rk in sv_hist_by_reg)
            vs_info = vs_by_frame.get(fk)
            if vs_info and int(vs_info.get("is_ad") or 0) == 1 and not has_sv:
                conn.execute("DELETE FROM customers WHERE id = ?", (crd["id"],))
                ad_removed += 1
                if fk:
                    open_cust_frames.discard(fk)
                continue

            # Safe Rollback / Reschedule for untouched rows
            eff_sale = (
                (str(vs_info["invoice_date"] or "").strip() if vs_info else "")
                or str(crd.get("sale_date") or "").strip()
                or sv_sale_by_frame.get(fk, "")
            )
            eff_model = str(crd.get("model") or "").strip() or (str(vs_info["model_color"] or "").strip() if vs_info else "")
            hist = list(sv_hist_by_frame.get(fk) or sv_hist_by_reg.get(rk) or [])
            crd_lsd = parse_date_obj(crd.get("last_service_date"))
            if crd_lsd:
                max_sv_dt = max((h["jc_date"] for h in hist), default=None)
                if not max_sv_dt or crd_lsd > max_sv_dt:
                    hist.append({
                        "jc_date": crd_lsd,
                        "service_type": str(crd.get("last_service_type") or "Paid Service").strip(),
                        "km": str(crd.get("last_service_km") or "").split(".")[0].strip(),
                    })
            is_dms_paid_src = ("paid" in str(crd.get("source") or "").lower()) and ("paid" in str(crd.get("service_type") or "").lower())
            is_last_paid = "paid" in str(crd.get("last_service_type") or "").lower()
            dms_paid_locked = (fk in paid_locked_frames) or (rk in paid_locked_regs) or is_dms_paid_src or is_last_paid
            if eff_sale or hist or dms_paid_locked:
                plan = compute_vehicle_service_plan(
                    eff_model, eff_sale, hist, today_dt=today_dt, dms_paid_locked=dms_paid_locked, frame_no=fk,
                )
                new_st = plan["service_type"]
                new_due = plan["service_due_date"]
                final_st = new_st
                if new_st != str(crd.get("service_type") or "").strip() or new_due != str(crd.get("service_due_date") or "").strip() or (eff_sale and eff_sale != str(crd.get("sale_date") or "").strip()):
                    conn.execute(
                        "UPDATE customers SET service_type = ?, service_due_date = ?, sale_date = ?, model = ?, updated_at = ? WHERE id = ?",
                        (new_st, new_due, eff_sale, eff_model, now_str, crd["id"]),
                    )
                    rescheduled_count += 1

        # Auto-Reassign open rows (started or untouched) if CCE's followup_type mismatches service_type (e.g. Free-only CCE holding Paid Service)
        old_cce = str(crd.get("cce_name") or "").strip()
        cur_ft = cce_type_by_name.get(old_cce.lower(), "")
        if cur_ft:
            st_low_f = final_st.lower()
            is_paid_row = "paid" in st_low_f
            is_free_row = ("free" in st_low_f) or ("periodic" in st_low_f)
            cce_free_only = ("free" in cur_ft) and ("paid" not in cur_ft) and ("both" not in cur_ft) and ("all" not in cur_ft)
            cce_paid_only = ("paid" in cur_ft) and ("free" not in cur_ft) and ("both" not in cur_ft) and ("all" not in cur_ft)
            if (is_paid_row and cce_free_only) or (is_free_row and cce_paid_only):
                new_cce, new_cce_mob = _pick_cce_excluding_recent(
                    conn, cce_list, final_st, reassigned_count,
                    reg_no=rk, frame_no=fk, ref_date=today_dt, branch=str(crd.get("branch") or "").strip(),
                )
                if new_cce and new_cce.lower() != old_cce.lower():
                    auto_note = f"[{now_str}] Auto-Reassigned: {old_cce} -> {new_cce} ({final_st})"
                    old_tn = str(crd.get("cce_transfer_note") or "").strip()
                    new_tn = f"{old_tn} ; {auto_note}".strip(" ;")
                    conn.execute(
                        "UPDATE customers SET cce_name = ?, cce_mobile = ?, cce_transfer_note = ?, updated_at = ? WHERE id = ?",
                        (new_cce, new_cce_mob, new_tn, now_str, crd["id"]),
                    )
                    reassigned_count += 1

    # 2. V301 Own Sales (0 Service) Auto-Pull
    own_pulled = 0
    max_sno_row = conn.execute("SELECT COALESCE(MAX(s_no), 0) AS mx FROM customers").fetchone()
    next_sno = int(max_sno_row["mx"] or 0) + 1

    for fk, vs_info in vs_by_frame.items():
        if int(vs_info.get("is_ad") or 0) != 0:
            continue
        if fk in sv_hist_by_frame or fk in open_cust_frames or _has_open_customer_row(conn, "", fk):
            continue
        sale_dt_str = str(vs_info.get("invoice_date") or "").strip()
        model_str = str(vs_info.get("model_color") or "").strip()
        plan = compute_vehicle_service_plan(model_str, sale_dt_str, [], today_dt=today_dt, frame_no=fk)
        branch_v = classify_branch_by_address(vs_info.get("address", ""))
        assigned_cce, assigned_cce_mob = _pick_cce_excluding_recent(
            conn, cce_list, plan["service_type"], own_pulled,
            reg_no="", frame_no=fk, ref_date=today_dt, branch=branch_v,
        )
        m1, m2, m3, m4 = _dedup_mobile_slots(vs_info.get("mobile"), vs_info.get("phone"))
        conn.execute(
            """
            INSERT INTO customers (
                s_no, uploaded_at, customer_name, address,
                mobile_1, mobile_2, mobile_3, mobile_4,
                reg_no, model, frame_no, sale_date, service_type,
                service_due_date, source, cce_name, cce_mobile, branch,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                next_sno, now_str, str(vs_info.get("customer_name") or "N/A").strip(),
                str(vs_info.get("address") or "").strip(),
                m1, m2, m3, m4,
                "", model_str, fk, sale_dt_str, plan["service_type"],
                plan["service_due_date"], "V301 Own Sales",
                assigned_cce, assigned_cce_mob, branch_v,
                now_str, now_str,
            ),
        )
        next_sno += 1
        own_pulled += 1
        open_cust_frames.add(fk)

    return {
        "dedup_removed": dedup_removed,
        "ad_removed": ad_removed,
        "own_pulled": own_pulled,
        "rescheduled_count": rescheduled_count,
        "reassigned_count": reassigned_count,
    }


def _process_v301_df(conn, df, filename_str, batch_id, now_dt_str):
    """Parse V301 Sales Listing Excel (Invoiced rows, skipping Cancelled) into vehicle_sales."""
    sl_col = _col_by_norms(df, "Sl No", "Sl.No", "S.No")
    inv_date_col = _col_by_norms(df, "Invoice Date", "Inv Date")
    inv_no_col = _col_by_norms(df, "Invoice No", "Inv No")
    model_col = _col_by_norms(df, "Model Color", "Model")
    frame_col = _col_by_norms(df, "Frame No.", "Frame No", "Chassis No")
    engine_col = _col_by_norms(df, "Engine No.", "Engine No")
    cust_col = _col_by_norms(df, "Customer", "Customer Name")
    phone_col = _col_by_norms(df, "Phone")
    mob_col = _col_by_norms(df, "Mobile")
    ref_col = _col_by_norms(df, "Ref Customer", "Ref. Customer")
    addr_col = _col_by_norms(df, "Customer Address", "Address")
    plant_col = _col_by_norms(df, "MFD Plant", "Plant")

    added = 0
    updated = 0
    cancelled_skipped = 0
    in_cancelled_section = False

    for _, row in df.iterrows():
        sl_raw = _cell_str(row, sl_col)
        row_cancel_probe = " ".join(_cell_str(row, c) for c in (sl_col, inv_date_col, inv_no_col, model_col) if c).lower()
        if "cancel" in row_cancel_probe and not re.match(r"^\d+(\.0+)?$", sl_raw):
            in_cancelled_section = True
            continue
        if in_cancelled_section:
            if re.match(r"^\d+(\.0+)?$", sl_raw):
                cancelled_skipped += 1
                _log_rejected_record(
                    conn, batch_id, "V301", filename_str,
                    "", clean_vehicle_id(_cell_str(row, frame_col)).upper(),
                    _cell_str(row, cust_col) or "N/A",
                    _cell_str(row, inv_no_col).split(".")[0],
                    format_date_iso(parse_date_obj(_cell_str(row, inv_date_col))),
                    "Cancelled Invoice Excluded (V301)",
                )
            continue
        if sl_col and not re.match(r"^\d+(\.0+)?$", sl_raw):
            continue

        frame_no = clean_vehicle_id(_cell_str(row, frame_col)).upper()
        if not frame_no:
            _log_rejected_record(
                conn, batch_id, "V301", filename_str,
                "", "", _cell_str(row, cust_col) or "N/A",
                _cell_str(row, inv_no_col).split(".")[0],
                format_date_iso(parse_date_obj(_cell_str(row, inv_date_col))),
                "Missing Frame No (V301)",
            )
            continue

        inv_date = format_date_iso(parse_date_obj(_cell_str(row, inv_date_col)))
        inv_no = _cell_str(row, inv_no_col).split(".")[0]
        model_color = _cell_str(row, model_col)
        model_family = normalize_model_family(model_color)
        engine_no = clean_vehicle_id(_cell_str(row, engine_col)).upper()
        cust_name = _cell_str(row, cust_col) or "N/A"
        phone = clean_mobile_str(_cell_str(row, phone_col))
        mobile = clean_mobile_str(_cell_str(row, mob_col))
        ref_cust = _cell_str(row, ref_col)
        is_ad = 1 if ref_cust else 0
        sub_dealer = ref_cust if is_ad else ""
        address = _cell_str(row, addr_col)
        plant = _cell_str(row, plant_col)

        existing = conn.execute(
            "SELECT id FROM vehicle_sales WHERE UPPER(TRIM(frame_no)) = ?",
            (frame_no,),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE vehicle_sales
                SET engine_no=?, invoice_no=?, invoice_date=?, model_color=?, model_family=?,
                    customer_name=?, phone=?, mobile=?, address=?, ref_customer=?,
                    is_ad=?, sub_dealer_name=?, mfd_plant=?, upload_batch_id=?, updated_at=?
                WHERE id=?
                """,
                (
                    engine_no, inv_no, inv_date, model_color, model_family,
                    cust_name, phone, mobile, address, ref_cust,
                    is_ad, sub_dealer, plant, batch_id, now_dt_str, existing["id"],
                ),
            )
            updated += 1
        else:
            conn.execute(
                """
                INSERT INTO vehicle_sales (
                    frame_no, engine_no, invoice_no, invoice_date, model_color, model_family,
                    customer_name, phone, mobile, address, ref_customer,
                    is_ad, sub_dealer_name, mfd_plant, upload_batch_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    frame_no, engine_no, inv_no, inv_date, model_color, model_family,
                    cust_name, phone, mobile, address, ref_cust,
                    is_ad, sub_dealer, plant, batch_id, now_dt_str, now_dt_str,
                ),
            )
            added += 1

    sync_res = sync_v301_ad_cleanup_and_own_pull(conn, now_dt_str)
    return {
        "added": added,
        "updated": updated,
        "cancelled_skipped": cancelled_skipped,
        **sync_res,
    }


def detect_service_sheet_type(df):
    """
    Auto-detect whether an uploaded Excel/CSV worksheet is V301, S604, S605, or S702
    from its normalized column headers. Returns 'V301', 'S604', 'S605', 'S702', or None.
    """
    if df is None or df.empty:
        return None
    norm_cols = {normalize_header_key(c) for c in df.columns}
    if "amcinvoiceno" in norm_cols and ("frameno" in norm_cols or "amcdescription" in norm_cols):
        return "S409"
    if "invoicedate" in norm_cols and "invoiceno" in norm_cols and (
        "refcustomer" in norm_cols or "modelcolor" in norm_cols
    ) and ("frameno" in norm_cols or "frameno." in norm_cols or any("frame" in c for c in norm_cols)):
        return "V301"
    if "problemmentionedbycustomer" in norm_cols or (
        "seradvisor" in norm_cols and "followupdate" in norm_cols and "jcdate" in norm_cols
    ):
        return "S702"
    if ("jobcardno" in norm_cols or "jcno" in norm_cols) and "jcstarttime" in norm_cols and (
        "serviceadvisor" in norm_cols or "technician" in norm_cols
    ):
        return "S904"
    if "jobcardno" in norm_cols and (
        "invoicedparts" in norm_cols
        or "vehintime" in norm_cols
        or "supervisor" in norm_cols
        or "invoicedlabour" in norm_cols
    ):
        return "S605"
    if "jcno" in norm_cols and "jctype" in norm_cols and (
        "jcclosedtime" in norm_cols or "transactiondate" in norm_cols or "jcdate" in norm_cols
    ):
        return "S604"
    return None


def _col_by_norms(df, *candidates):
    norm_map = {normalize_header_key(c): c for c in df.columns}
    for cand in candidates:
        nc = normalize_header_key(cand)
        if nc in norm_map:
            return norm_map[nc]
    return None


def _cell_str(row, col):
    if not col:
        return ""
    val = row[col]
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    s = str(val).strip()
    return "" if s.lower() in {"nan", "nat", "none"} else s


def _build_tech_lookup(conn):
    exact_map = {}
    alnum_map = {}
    for tr in conn.execute("SELECT name, dms_aliases FROM technicians ORDER BY id ASC").fetchall():
        canon = re.sub(r"\s+", " ", str(tr["name"] or "").strip())
        if not canon:
            continue
        exact_map[canon.lower()] = canon
        al = re.sub(r"[^a-z0-9]+", "", canon.lower())
        if al:
            alnum_map.setdefault(al, canon)
        for alias in str(tr["dms_aliases"] or "").split(","):
            als = re.sub(r"\s+", " ", alias.strip())
            if als:
                exact_map[als.lower()] = canon
                al_a = re.sub(r"[^a-z0-9]+", "", als.lower())
                if al_a:
                    alnum_map.setdefault(al_a, canon)
    return exact_map, alnum_map


def _resolve_or_insert_technician(conn, raw_tech, raw_branch, source_file, exact_map, alnum_map, allow_insert=True):
    cleaned = re.sub(r"\s+", " ", str(raw_tech or "").strip())
    if not cleaned:
        return ""
    low = cleaned.lower()
    if low in exact_map:
        return exact_map[low]
    al_in = re.sub(r"[^a-z0-9]+", "", low)
    if al_in and al_in in alnum_map:
        return alnum_map[al_in]
    # Fuzzy check against existing technicians
    best_cand = ""
    best_ratio = 0.0
    for al_k, cand_canon in alnum_map.items():
        if not al_in or not al_k:
            continue
        r = difflib.SequenceMatcher(None, al_in, al_k).ratio()
        if r >= 0.80 and r > best_ratio:
            best_ratio = r
            best_cand = cand_canon
    if best_cand:
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO technician_match_queue (incoming_name, candidate_name, similarity, source_file, status)
                VALUES (?, ?, ?, ?, 'pending')
                """,
                (cleaned, best_cand, round(best_ratio, 3), str(source_file or "")),
            )
        except Exception:
            pass
    if allow_insert:
        conn.execute(
            "INSERT INTO technicians (name, branch, designation, mobile, login_id, password, status) VALUES (?, ?, 'Additional Technician', '', ?, ?, 'Active')",
            (cleaned, normalize_branch_label(raw_branch), cleaned, cleaned[:3]),
        )
        exact_map[low] = cleaned
        if al_in:
            alnum_map.setdefault(al_in, cleaned)
    return cleaned


def _build_advisor_lookup(conn):
    exact_map = {}
    alnum_map = {}
    for ar in conn.execute("SELECT name, dms_aliases FROM advisors ORDER BY id ASC").fetchall():
        canon = re.sub(r"\s+", " ", str(ar["name"] or "").strip())
        if not canon:
            continue
        exact_map[canon.lower()] = canon
        al = re.sub(r"[^a-z0-9]+", "", canon.lower())
        if al:
            alnum_map.setdefault(al, canon)
        for alias in str(ar["dms_aliases"] or "").split(","):
            als = re.sub(r"\s+", " ", alias.strip())
            if als:
                exact_map[als.lower()] = canon
                al_a = re.sub(r"[^a-z0-9]+", "", als.lower())
                if al_a:
                    alnum_map.setdefault(al_a, canon)
    return exact_map, alnum_map


def _resolve_or_insert_advisor(conn, raw_adv, raw_branch, exact_map, alnum_map, default_branch="", allow_insert=True):
    cleaned = re.sub(r"\s+", " ", str(raw_adv or "").strip())
    if not cleaned or cleaned.lower() in {"nan", "nat", "none", "n/a", "-", "unassigned"}:
        return ""
    low = cleaned.lower()
    if low in exact_map:
        return exact_map[low]
    al_in = re.sub(r"[^a-z0-9]+", "", low)
    if al_in and al_in in alnum_map:
        return alnum_map[al_in]
    if allow_insert:
        try:
            from security import hash_password
            pw_plain = re.sub(r"[^a-z0-9]", "", low)[:3] or "123"
            pw_hash = hash_password(pw_plain)
            br_val = normalize_branch_label(raw_branch) or default_branch
            conn.execute(
                "INSERT INTO advisors (name, branch, mobile, official_mobile, login_id, password, status, pd_category) VALUES (?, ?, '', '', ?, ?, 'Active', 'Both')",
                (cleaned, br_val, cleaned, pw_hash),
            )
            exact_map[low] = cleaned
            if al_in:
                alnum_map.setdefault(al_in, cleaned)
        except Exception:
            pass
    return cleaned


def _log_rejected_record(conn, batch_id, sheet_type, source_file, reg_no, frame_no, customer_name, jc_no, jc_date, reason):
    try:
        conn.execute(
            """
            INSERT INTO upload_rejected_records (
                batch_id, sheet_type, source_file, reg_no, frame_no, customer_name, jc_no, jc_date, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(batch_id or ""),
                str(sheet_type or ""),
                str(source_file or ""),
                str(reg_no or ""),
                str(frame_no or ""),
                str(customer_name or ""),
                str(jc_no or ""),
                str(jc_date or ""),
                str(reason or "Skipped"),
            ),
        )
    except Exception:
        pass


def _flush_rejected_records_batch(conn, rows_tuples):
    if not rows_tuples:
        return
    try:
        _sql_rej = """
            INSERT INTO upload_rejected_records (
                batch_id, sheet_type, source_file, reg_no, frame_no, customer_name, jc_no, jc_date, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        for i in range(0, len(rows_tuples), 100):
            conn.executemany(_sql_rej, rows_tuples[i:i + 100])
    except Exception:
        pass


def _process_s604_df(conn, df, fname_raw, batch_id, now_dt_str, next_sno_ref):
    c_tx = _col_by_norms(df, "TransactionDate")
    c_jcdt = _col_by_norms(df, "Jc Date", "Job Card Date")
    c_jcno = _col_by_norms(df, "Jc No", "Job Card No")
    c_jctype = _col_by_norms(df, "Jc Type", "Job Type")
    c_jcstat = _col_by_norms(df, "Jc Status", "Status")
    c_closed = _col_by_norms(df, "Jc Closed Time", "Closed Time")
    c_model = _col_by_norms(df, "Vehicle Model", "Model")
    c_frame = _col_by_norms(df, "Frame No", "Chassis No")
    c_reg = _col_by_norms(df, "RegnNo", "Regn No", "Reg No", "Registration No")
    c_cust = _col_by_norms(df, "Customer Name")
    c_phone = _col_by_norms(df, "Phone")
    c_m1 = _col_by_norms(df, "Mobile #1")
    c_m2 = _col_by_norms(df, "Mobile #2")
    c_adv = _col_by_norms(df, "Supervisor", "Advisor", "Ser Advisor", "Service Advisor")
    c_br = _col_by_norms(df, "Branch Name", "Branch")

    existing_rows = conn.execute(
        "SELECT id, jc_no, reg_no, frame_no, mobile_1, job_card_date, has_s604, advisor_name FROM service_vehicles ORDER BY job_card_date DESC, id DESC"
    ).fetchall()
    by_jcno = {}
    by_veh_dt = {}
    sv_adv_fallback = {}
    for er in existing_rows:
        jcn = str(er["jc_no"] or "").strip()
        f_norm_er = clean_vehicle_id(er["frame_no"]).lower()
        if jcn and jcn not in by_jcno:
            by_jcno[jcn] = dict(er) if not isinstance(er, dict) else er
        vid = (clean_vehicle_id(er["reg_no"]) or clean_vehicle_id(er["frame_no"]) or clean_mobile_str(er["mobile_1"])).lower()
        jdt = format_date_iso(parse_date_obj(er["job_card_date"])) or str(er["job_card_date"] or "").strip()
        if vid and jdt and f"{vid}|{jdt}" not in by_veh_dt:
            by_veh_dt[f"{vid}|{jdt}"] = er
        anm = str(er["advisor_name"] or "").strip()
        if anm:
            for ak in (clean_vehicle_id(er["reg_no"]).lower(), clean_vehicle_id(er["frame_no"]).lower()):
                if ak and ak not in sv_adv_fallback:
                    sv_adv_fallback[ak] = anm

    adv_exact_map_604, adv_alnum_map_604 = _build_advisor_lookup(conn)
    from db import get_dealer_branding
    _b604 = get_dealer_branding(conn)
    _eff604 = [str(b.get("name") or "").strip() for b in (_b604.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
    _def_br_604 = _eff604[0] if _eff604 else ""

    rejected_batch = []
    cancel_jc_params = []
    dup_upd_params = []
    merge_upd_params = []
    insert_rows_604 = []
    added = dup = excl = merged = 0
    for _, row in df.iterrows():
        jtype_raw = _cell_str(row, c_jctype)
        jstat_raw = _cell_str(row, c_jcstat)
        r_no = clean_vehicle_id(_cell_str(row, c_reg))
        if r_no.upper() in ("NEW", "UNREG", "TEMP", "FORREG", "FORREGN", "NA", "NIL"):
            r_no = ""
        f_no = clean_vehicle_id(_cell_str(row, c_frame))
        if r_no and r_no == f_no:
            r_no = ""
        jc_no = _cell_str(row, c_jcno).split(".")[0]
        jc_d = parse_date_obj(_cell_str(row, c_jcdt) or _cell_str(row, c_tx))
        jc_iso = format_date_iso(jc_d) if jc_d else _cell_str(row, c_jcdt)
        cust_raw_604 = _cell_str(row, c_cust) or "N/A"
        if _is_pdi_job(jtype_raw) or is_cancelled_status(jstat_raw):
            excl += 1
            if is_cancelled_status(jstat_raw):
                jc_cl = jc_no.split(".")[0].strip() if jc_no else ""
                if jc_cl or (r_no and jc_iso):
                    cancel_jc_params.append((jc_cl, r_no, jc_iso[:10]))
            reason_604 = "PDI Job Excluded" if _is_pdi_job(jtype_raw) else f"Cancelled Job Card ({jstat_raw})"
            rejected_batch.append((str(batch_id or ""), "S604", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw_604 or ""), str(jc_no or ""), str(jc_iso or ""), reason_604))
            continue
        cls_info = classify_service_vehicle_entry(jtype_raw, fname_raw)
        if cls_info is None:
            excl += 1
            rejected_batch.append((str(batch_id or ""), "S604", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw_604 or ""), str(jc_no or ""), str(jc_iso or ""), f"Excluded Job Type ({jtype_raw or 'Unknown'})"))
            continue

        tx_d = parse_date_obj(_cell_str(row, c_tx)) or jc_d
        inflow_iso = format_date_iso(tx_d) if tx_d else jc_iso

        m1, m2, m3, m4 = _dedup_mobile_slots(_cell_str(row, c_m1), _cell_str(row, c_m2), _cell_str(row, c_phone))
        veh_id = r_no or f_no or m1
        if not veh_id:
            excl += 1
            rejected_batch.append((str(batch_id or ""), "S604", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw_604 or ""), str(jc_no or ""), str(jc_iso or ""), "Missing Reg/Frame/Mobile"))
            continue
        adv_name_604 = _resolve_or_insert_advisor(
            conn, _cell_str(row, c_adv), _cell_str(row, c_br),
            adv_exact_map_604, adv_alnum_map_604, default_branch=_def_br_604, allow_insert=True,
        )
        raw_br_604 = _cell_str(row, c_br)
        resolved_br_604 = resolve_branch_by_jc_or_staff(conn, jc_no, "advisor", adv_name_604, jc_iso, fallback_branch=raw_br_604 or _def_br_604)

        veh_dt_key = f"{veh_id.lower()}|{jc_iso}"
        existing_row = None
        if jc_no and jc_no.lower() not in ("0", "-", "na", "n/a") and jc_no in by_jcno:
            cand_jc = by_jcno[jc_no]
            cand_fn_604 = clean_vehicle_id(cand_jc.get("frame_no") if isinstance(cand_jc, dict) else cand_jc["frame_no"]).lower()
            cand_rn_604 = clean_vehicle_id(cand_jc.get("reg_no") if isinstance(cand_jc, dict) else cand_jc["reg_no"]).lower()
            fn_ok = (not f_no or not cand_fn_604 or f_no.lower() == cand_fn_604)
            rn_ok = (not r_no or not cand_rn_604 or r_no.lower() == cand_rn_604)
            if fn_ok and rn_ok:
                existing_row = cand_jc
        if not existing_row and veh_dt_key in by_veh_dt:
            cand_604 = by_veh_dt[veh_dt_key]
            cand_jcno = str((cand_604.get("jc_no") if isinstance(cand_604, dict) else cand_604["jc_no"]) or "").strip()
            if not jc_no or not cand_jcno or cand_jcno == jc_no:
                existing_row = cand_604
        if existing_row:
            jc_closed_604 = _cell_str(row, c_closed)
            jc_closed_iso_604 = format_date_iso(parse_date_obj(jc_closed_604)) if jc_closed_604 else ""
            is_closed_604_st = str(jstat_raw or "").strip().lower() in ("closed", "jc closed", "job card closed")
            jc_comp_val_604 = now_dt_str if "job completed" in str(jstat_raw or "").strip().lower() else ""
            del_604_val = jc_closed_iso_604 if is_closed_604_st else ""
            pidx = existing_row["pending_idx"] if isinstance(existing_row, dict) and "pending_idx" in existing_row else None
            if pidx is not None:
                # Duplicate row inside same S604 file: update pending insert tuple in-place
                pend = insert_rows_604[pidx]
                if adv_name_604:
                    pend[15] = adv_name_604
                if jtype_raw:
                    pend[18] = cls_info["label"]
                    pend[19] = cls_info["category"]
                if jstat_raw:
                    pend[24] = jstat_raw
                if jc_closed_604:
                    pend[25] = jc_closed_604
                if jc_comp_val_604 and not pend[27]:
                    pend[27] = jc_comp_val_604
                if del_604_val and (not pend[17] or pend[17] < del_604_val):
                    pend[17] = del_604_val
                elif jstat_raw and not is_closed_604_st:
                    pend[17] = ""
                dup += 1
                rejected_batch.append((str(batch_id or ""), "S604", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw_604 or ""), str(jc_no or ""), str(jc_iso or ""), "Duplicate S604 (Already Exists)"))
                continue
            if existing_row["has_s604"]:
                if jtype_raw or jstat_raw or jc_closed_604 or adv_name_604:
                    dup_upd_params.append((jstat_raw, jc_closed_604, del_604_val, del_604_val, del_604_val, jstat_raw, jc_comp_val_604, jc_comp_val_604, existing_row["id"], jtype_raw, cls_info["label"], cls_info["category"], adv_name_604))
                dup += 1
                rejected_batch.append((str(batch_id or ""), "S604", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw_604 or ""), str(jc_no or ""), str(jc_iso or ""), "Duplicate S604 (Already Exists)"))
                continue
            merge_upd_params.append((inflow_iso, jc_no, jstat_raw, jc_closed_604, del_604_val, del_604_val, adv_name_604, adv_name_604, resolved_br_604, jc_comp_val_604, jc_comp_val_604, jtype_raw, cls_info["label"], jtype_raw, cls_info["category"], existing_row["id"]))
            merged += 1
            if jc_no:
                by_jcno[jc_no] = {"id": existing_row["id"], "has_s604": 1, "jc_no": jc_no}
            by_veh_dt[veh_dt_key] = {"id": existing_row["id"], "has_s604": 1, "jc_no": jc_no}
            continue

        dedup_sig = f"jc|{jc_no or veh_id.lower()}|{jc_iso}"
        jc_closed_ins_604 = _cell_str(row, c_closed)
        jc_closed_ins_iso = format_date_iso(parse_date_obj(jc_closed_ins_604)) if jc_closed_ins_604 else ""
        del_ins_604 = jc_closed_ins_iso if str(jstat_raw or "").strip().lower() in ("closed", "jc closed", "job card closed") else ""
        jc_comp_ins_604 = now_dt_str if "job completed" in str(jstat_raw or "").strip().lower() else ""
        p_idx_new = len(insert_rows_604)
        insert_rows_604.append([
            next_sno_ref[0], now_dt_str, r_no, f_no, _cell_str(row, c_model), _cell_str(row, c_cust) or "N/A",
            m1, m1, m2, m1, m2, m3, m4,
            raw_br_604, resolved_br_604, adv_name_604, jc_iso, del_ins_604, cls_info["label"], cls_info["category"], f"S604 ({fname_raw})", dedup_sig, batch_id,
            jc_no, jstat_raw, jc_closed_ins_604, inflow_iso, jc_comp_ins_604,
        ])
        new_ref = {"pending_idx": p_idx_new, "has_s604": 1, "jc_no": jc_no}
        if jc_no and jc_no.lower() not in ("0", "-", "na", "n/a"):
            by_jcno[jc_no] = new_ref
        by_veh_dt[veh_dt_key] = new_ref
        next_sno_ref[0] += 1
        added += 1

    if cancel_jc_params:
        jc_cancel_only = [(p[0],) for p in cancel_jc_params if p[0]]
        reg_cancel_only = [(p[1], p[2]) for p in cancel_jc_params if p[1] and p[2]]
        if jc_cancel_only:
            conn.executemany(
                "UPDATE service_vehicles SET jc_status = 'Cancelled' WHERE REPLACE(TRIM(COALESCE(jc_no, '')), '.0', '') = ?",
                jc_cancel_only,
            )
        if reg_cancel_only:
            conn.executemany(
                "UPDATE service_vehicles SET jc_status = 'Cancelled' WHERE REPLACE(UPPER(COALESCE(reg_no, '')), ' ', '') = ? AND substr(COALESCE(job_card_date, inflow_date, ''), 1, 10) = ?",
                reg_cancel_only,
            )
    if merge_upd_params:
        conn.executemany(
            """
            UPDATE service_vehicles
            SET has_s604 = 1,
                inflow_date = COALESCE(NULLIF(inflow_date, ''), ?),
                jc_no = COALESCE(NULLIF(jc_no, ''), ?),
                jc_status = COALESCE(NULLIF(?, ''), jc_status),
                jc_closed_time = COALESCE(NULLIF(?, ''), jc_closed_time),
                delivery_date = CASE
                    WHEN ? != '' THEN ?
                    WHEN COALESCE(has_s605, 0) = 0 THEN ''
                    ELSE delivery_date
                END,
                advisor_name = CASE WHEN TRIM(COALESCE(?, '')) != '' AND COALESCE(has_s605, 0) = 0 THEN ? ELSE advisor_name END,
                resolved_branch = COALESCE(NULLIF(resolved_branch, ''), ?),
                job_completed_at = CASE WHEN TRIM(COALESCE(job_completed_at, '')) = '' AND ? != '' THEN ? ELSE job_completed_at END,
                service_type = CASE
                    WHEN TRIM(COALESCE(?, '')) != '' AND (COALESCE(has_s605, 0) = 0 OR LOWER(TRIM(COALESCE(service_type, ''))) IN ('', 'r repair', 'r/repair', 'r-repair', 'r.repair', 'rrepair', 'r / repair', 'running rep'))
                    THEN ? ELSE service_type
                END,
                service_category = CASE
                    WHEN TRIM(COALESCE(?, '')) != '' AND (COALESCE(has_s605, 0) = 0 OR LOWER(TRIM(COALESCE(service_type, ''))) IN ('', 'r repair', 'r/repair', 'r-repair', 'r.repair', 'rrepair', 'r / repair', 'running rep'))
                    THEN ? ELSE service_category
                END
            WHERE id = ?
            """,
            merge_upd_params,
        )
    if dup_upd_params:
        conn.executemany(
            """
            UPDATE service_vehicles
            SET jc_status = COALESCE(NULLIF(?, ''), jc_status),
                jc_closed_time = CASE
                    WHEN ? != '' THEN ?
                    WHEN COALESCE(has_s605, 0) = 0 AND LOWER(TRIM(COALESCE(?, ''))) NOT IN ('', 'closed', 'jc closed', 'job card closed') THEN ''
                    ELSE COALESCE(NULLIF(?, ''), jc_closed_time)
                END,
                delivery_date = CASE
                    WHEN ? != '' AND (TRIM(COALESCE(delivery_date, '')) = '' OR delivery_date < ?) THEN ?
                    WHEN COALESCE(has_s605, 0) = 0 AND LOWER(TRIM(COALESCE(?, ''))) NOT IN ('', 'closed', 'jc closed', 'job card closed') THEN ''
                    ELSE delivery_date
                END,
                job_completed_at = CASE WHEN TRIM(COALESCE(job_completed_at, '')) = '' AND ? != '' THEN ? ELSE job_completed_at END,
                service_type = CASE WHEN TRIM(COALESCE(?, '')) != '' AND COALESCE(has_s605, 0) = 0 THEN ? ELSE service_type END,
                service_category = CASE WHEN TRIM(COALESCE(?, '')) != '' AND COALESCE(has_s605, 0) = 0 THEN ? ELSE service_category END,
                advisor_name = CASE WHEN TRIM(COALESCE(?, '')) != '' AND COALESCE(has_s605, 0) = 0 THEN ? ELSE advisor_name END
            WHERE id = ?
            """,
            [(p[0], p[1], p[1], p[5], p[1], p[2], p[3], p[4], p[5], p[6], p[7], p[9], p[10], p[9], p[11], p[12], p[12], p[8]) for p in dup_upd_params],
        )
    if insert_rows_604:
        conn.executemany(
            """
            INSERT INTO service_vehicles (
                s_no, uploaded_at, reg_no, frame_no, model, customer_name,
                mobile, mobile_1, mobile_2, customer_mobile_1, customer_mobile_2, customer_mobile_3, customer_mobile_4,
                branch, resolved_branch, advisor_name, job_card_date, delivery_date, service_type, service_category, source, dedup_key, upload_batch_id,
                jc_no, jc_status, jc_closed_time, sheet_type, inflow_date, job_completed_at, is_pdi, has_s604, has_s605
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'S604', ?, ?, 0, 1, 0)
            """,
            [tuple(r) for r in insert_rows_604],
        )
    if rejected_batch:
        try:
            conn.executemany(
                """
                INSERT INTO upload_rejected_records (
                    batch_id, sheet_type, source_file, reg_no, frame_no, customer_name, jc_no, jc_date, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rejected_batch,
            )
        except Exception:
            pass
    return added, dup, excl, merged


def _process_s605_df(conn, df, fname_raw, batch_id, now_dt_str, next_sno_ref):
    c_jcno = _col_by_norms(df, "Job Card No")
    c_jcdt = _col_by_norms(df, "Job Card Date")
    c_cust = _col_by_norms(df, "Customer")
    c_cm1 = _col_by_norms(df, "Customer Mobile")
    c_cm2 = _col_by_norms(df, "Customer Mobile 2")
    c_cph = _col_by_norms(df, "Customer Phone")
    c_em1 = _col_by_norms(df, "End User Mobile")
    c_em2 = _col_by_norms(df, "End User Mobile 2")
    c_eph = _col_by_norms(df, "End User Phone")
    c_model = _col_by_norms(df, "Vehicle Model")
    c_frame = _col_by_norms(df, "Frame No")
    c_reg = _col_by_norms(df, "Regn No")
    c_jtype = _col_by_norms(df, "Job Type")
    c_jcstat = _col_by_norms(df, "Jc Status", "Status")
    c_km = _col_by_norms(df, "KM")
    c_smode = _col_by_norms(df, "Service Mode")
    c_cmode = _col_by_norms(df, "Convenience Mode")
    c_vin = _col_by_norms(df, "Veh In Time", "Job Card Time")
    c_vout = _col_by_norms(df, "Veh Out Time")
    c_closed_605 = _col_by_norms(df, "Closed Time", "Jc Closed Time", "Closing Date", "Jc Close Date")
    c_deldt = _col_by_norms(df, "Delivery Date", "Del Date", "Invoice Date", "Bill Date", "Inv Date", "Inv Dt", "Invoice Dt", "Bill Dt", "Closed Time", "Jc Closed Time", "Closing Date", "Jc Close Date")
    c_mech = _col_by_norms(df, "Mechanic", "Technician", "Technician Name", "Mech Name", "Tech Name")
    c_sup = _col_by_norms(df, "Supervisor", "Ser Advisor", "Service Advisor", "Advisor", "Advisor Name", "SA Name")
    c_saledt = _col_by_norms(df, "Sale Date")
    c_parts = _col_by_norms(df, "Invoiced Parts")
    c_pdisc = _col_by_norms(df, "Parts Discount")
    c_labour = _col_by_norms(df, "Invoiced Labour")
    c_ldisc = _col_by_norms(df, "Labour Disc")
    c_hdisc = _col_by_norms(df, "Header Disc")
    c_branch = _col_by_norms(df, "Branch Name")
    c_psf_dt = _col_by_norms(df, "PSF_DATE", "PSF Date", "Followup Date")
    c_rating = _col_by_norms(df, "Rating", "PSF Rating", "Customer Rating", "Score", "Rating Value", "Satisfaction Rating", "NPS Score")
    c_sat = _col_by_norms(df, "Satisfied_DisSatisfied", "Satisfied / Dissatisfied", "Satisfied DisSatisfied", "Satisfaction", "PSF Status")
    c_apptno = _col_by_norms(df, "APPOINTMENT_NO")
    c_apptdt = _col_by_norms(df, "APPOINT_DATE")
    c_rem = _col_by_norms(df, "REMARKS")
    c_amc = _col_by_norms(df, "IS AMC")

    existing_rows = conn.execute(
        "SELECT id, jc_no, reg_no, frame_no, mobile_1, job_card_date, jc_status, jc_closed_time FROM service_vehicles"
    ).fetchall()
    tech_exact_map, tech_alnum_map = _build_tech_lookup(conn)
    adv_exact_map_605, adv_alnum_map_605 = _build_advisor_lookup(conn)
    from db import get_dealer_branding
    _b605 = get_dealer_branding(conn)
    _eff605 = [str(b.get("name") or "").strip() for b in (_b605.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
    _def_br_605 = _eff605[0] if _eff605 else ""
    by_jcno = {}
    by_jc_frame = {}
    by_veh_dt = {}
    for er in existing_rows:
        jcn = str(er["jc_no"] or "").strip()
        fn_norm = clean_vehicle_id(er["frame_no"]).lower()
        jdt = format_date_iso(parse_date_obj(er["job_card_date"])) or str(er["job_card_date"] or "").strip()
        er_info = {
            "id": er["id"],
            "jc_no": jcn,
            "frame_no": fn_norm,
            "jc_date": jdt,
            "jc_status": str(er["jc_status"] or "").strip(),
            "jc_closed_time": str(er["jc_closed_time"] or "").strip(),
        }
        if jcn and fn_norm:
            by_jc_frame[(jcn, fn_norm)] = er_info
        if jcn:
            by_jcno[jcn] = er_info
        vid = (clean_vehicle_id(er["reg_no"]) or fn_norm or clean_mobile_str(er["mobile_1"])).lower()
        if vid and jdt:
            by_veh_dt[f"{vid}|{jdt}"] = er_info

    # Auto-detect single-day S605 Invoice/Delivery Date when Delivery Date column is absent/empty
    today_up_d = parse_date_obj(now_dt_str) or datetime.now().date()
    s605_vout_counts = {}
    s605_max_d = None
    for _, _r in df.iterrows():
        _jt = _cell_str(_r, c_jtype)
        if _is_pdi_job(_jt) or is_cancelled_status(_cell_str(_r, c_jcstat)):
            continue
        _vo_d = parse_date_obj(_cell_str(_r, c_closed_605) or _cell_str(_r, c_deldt) or _cell_str(_r, c_vout))
        _jc_d = parse_date_obj(_cell_str(_r, c_jcdt))
        for _cand_d in (_vo_d, _jc_d):
            if _cand_d and _cand_d <= today_up_d:
                if s605_max_d is None or _cand_d > s605_max_d:
                    s605_max_d = _cand_d
        if _vo_d and _vo_d <= today_up_d:
            s605_vout_counts[_vo_d] = s605_vout_counts.get(_vo_d, 0) + 1
    total_vout_cnt = sum(s605_vout_counts.values())
    s605_batch_del_d = None
    if s605_max_d and total_vout_cnt > 0:
        max_share = s605_vout_counts.get(s605_max_d, 0) / float(total_vout_cnt)
        # Single-day DMS S605 export (even with heavy yesterday carryover) has distinct dates <= 7 & modal/max share >= 25%
        if max_share >= 0.50 or (len(s605_vout_counts) <= 7 and max_share >= 0.25):
            s605_batch_del_d = s605_max_d

    added = updated = excl = 0
    adv_exact_map_904, adv_alnum_map_904 = _build_advisor_lookup(conn)
    from db import get_dealer_branding
    _b904 = get_dealer_branding(conn)
    _eff904 = [str(b.get("name") or "").strip() for b in (_b904.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
    _def_br_904 = _eff904[0] if _eff904 else "Rathinam Nagar"
    cancel_jc_params_605 = []
    rejected_batch_605 = []
    upd_params_605 = []
    insert_rows_605 = []
    for _, row in df.iterrows():
        jtype_raw = _cell_str(row, c_jtype)
        r_no = clean_vehicle_id(_cell_str(row, c_reg))
        if r_no.upper() in ("NEW", "UNREG", "TEMP", "FORREG", "FORREGN", "NA", "NIL"):
            r_no = ""
        f_no = clean_vehicle_id(_cell_str(row, c_frame))
        if r_no and r_no == f_no:
            r_no = ""
        jc_no = _cell_str(row, c_jcno).split(".")[0]
        jc_d = parse_date_obj(_cell_str(row, c_jcdt))
        jc_iso = format_date_iso(jc_d) if jc_d else _cell_str(row, c_jcdt)
        cust_raw_605 = _cell_str(row, c_cust) or "N/A"
        jstat_605 = _cell_str(row, c_jcstat)
        if _is_pdi_job(jtype_raw) or is_cancelled_status(jstat_605):
            excl += 1
            if is_cancelled_status(jstat_605) and jc_no:
                cancel_jc_params_605.append((jc_no,))
            r_lbl = "PDI Job Excluded" if _is_pdi_job(jtype_raw) else f"Cancelled Job Card ({jstat_605})"
            rejected_batch_605.append((str(batch_id or ""), "S605", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw_605 or ""), str(jc_no or ""), str(jc_iso or ""), r_lbl))
            continue
        cls_info = classify_service_vehicle_entry(jtype_raw, fname_raw)
        if cls_info is None:
            excl += 1
            rejected_batch_605.append((str(batch_id or ""), "S605", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw_605 or ""), str(jc_no or ""), str(jc_iso or ""), f"Excluded Job Type ({jtype_raw or 'Unknown'})"))
            continue

        m1, m2, m3, m4 = _dedup_mobile_slots(
            _cell_str(row, c_cm1), _cell_str(row, c_cm2), _cell_str(row, c_cph),
            _cell_str(row, c_em1), _cell_str(row, c_em2), _cell_str(row, c_eph),
        )
        veh_id = r_no or f_no or m1
        if not veh_id:
            excl += 1
            rejected_batch_605.append((str(batch_id or ""), "S605", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw_605 or ""), str(jc_no or ""), str(jc_iso or ""), "Missing Reg/Frame/Mobile"))
            continue

        adv_name = _resolve_or_insert_advisor(
            conn, _cell_str(row, c_sup), _cell_str(row, c_branch),
            adv_exact_map_605, adv_alnum_map_605, default_branch=_def_br_605, allow_insert=True,
        )
        tech_name = _resolve_or_insert_technician(
            conn, _cell_str(row, c_mech), _cell_str(row, c_branch), fname_raw,
            tech_exact_map, tech_alnum_map, allow_insert=True,
        )
        veh_in_str = _cell_str(row, c_vin)
        veh_out_str = _cell_str(row, c_vout)
        closed_605_str = _cell_str(row, c_closed_605) or _cell_str(row, c_deldt)
        explicit_del_d = parse_date_obj(closed_605_str)
        vout_d_row = parse_date_obj(veh_out_str)
        del_d = explicit_del_d or s605_batch_del_d or vout_d_row or parse_date_obj(now_dt_str) or jc_d
        delivery_iso = format_date_iso(del_d) if del_d else jc_iso
        eff_branch_dt = format_date_iso(parse_date_obj(veh_in_str)) or jc_iso
        raw_br = _cell_str(row, c_branch)
        resolved_br = (
            resolve_branch_by_jc_or_staff(conn, jc_no, "advisor", adv_name, eff_branch_dt, fallback_branch=raw_br)
            or resolve_staff_branch(conn, "technician", tech_name, eff_branch_dt, fallback_branch=raw_br)
            or normalize_branch_label(raw_br)
        )

        sale_d = parse_date_obj(_cell_str(row, c_saledt))
        sale_iso = format_date_iso(sale_d) if sale_d else _cell_str(row, c_saledt)
        psf_d = parse_date_obj(_cell_str(row, c_psf_dt))
        psf_iso = format_date_iso(psf_d) if psf_d else _cell_str(row, c_psf_dt)
        appt_d = parse_date_obj(_cell_str(row, c_apptdt))
        appt_iso = format_date_iso(appt_d) if appt_d else _cell_str(row, c_apptdt)

        parts_amt = round(_to_float_clean(_cell_str(row, c_parts)), 2)
        labour_amt = round(_to_float_clean(_cell_str(row, c_labour)), 2)
        total_amt = round(parts_amt + labour_amt, 2)
        pdisc = round(_to_float_clean(_cell_str(row, c_pdisc)), 2)
        ldisc = round(_to_float_clean(_cell_str(row, c_ldisc)), 2)
        hdisc = round(_to_float_clean(_cell_str(row, c_hdisc)), 2)
        km_v = _cell_str(row, c_km).split(".")[0]
        model_s = _cell_str(row, c_model)
        cust_s_upd = _cell_str(row, c_cust)
        smode_s = _cell_str(row, c_smode)
        cmode_s = _cell_str(row, c_cmode)
        amc_s = _cell_str(row, c_amc)
        rating_s = _cell_str(row, c_rating)
        sat_s = _cell_str(row, c_sat)
        rem_s = _cell_str(row, c_rem)
        apptno_s = _cell_str(row, c_apptno)

        veh_dt_key = f"{veh_id.lower()}|{jc_iso}"
        dedup_sig = f"jc|{jc_no or veh_id.lower()}|{jc_iso}"
        f_no_low = f_no.lower()
        matched_er = None
        if jc_no and f_no_low and (jc_no, f_no_low) in by_jc_frame:
            cand = by_jc_frame[(jc_no, f_no_low)]
            if not cand["jc_date"] or not delivery_iso or delivery_iso >= cand["jc_date"]:
                matched_er = cand
        elif jc_no and jc_no in by_jcno:
            cand = by_jcno[jc_no]
            if (not f_no_low or not cand["frame_no"] or f_no_low == cand["frame_no"]) and (
                not cand["jc_date"] or not delivery_iso or delivery_iso >= cand["jc_date"]
            ):
                matched_er = cand
        elif veh_dt_key in by_veh_dt:
            cand = by_veh_dt[veh_dt_key]
            cand_jcno = str(cand.get("jc_no") or "").strip()
            if (not jc_no or not cand_jcno or cand_jcno == jc_no) and (not cand["jc_date"] or not delivery_iso or delivery_iso >= cand["jc_date"]):
                matched_er = cand

        if matched_er and "pending_idx" in matched_er:
            pidx = matched_er["pending_idx"]
            pend = insert_rows_605[pidx]
            eff_s605_del_iso = delivery_iso or pend[16]
            pend[2] = r_no or pend[2]
            pend[3] = f_no or pend[3]
            pend[4] = model_s or pend[4]
            pend[5] = cust_s_upd or pend[5]
            pend[6], pend[7], pend[8] = m1, m1, m2
            pend[9], pend[10], pend[11], pend[12] = m1, m2, m3, m4
            pend[13], pend[14] = raw_br, resolved_br
            if not str(pend[15] or "").strip():
                pend[15] = jc_iso
            pend[16] = eff_s605_del_iso
            pend[17], pend[18], pend[19] = cls_info["label"], cls_info["category"], km_v
            pend[22] = batch_id
            if not str(pend[23] or "").strip():
                pend[23] = jc_no
            if not str(pend[24] or "").strip():
                pend[24] = veh_in_str
            pend[25], pend[26], pend[27], pend[28] = veh_out_str, sale_iso, adv_name, tech_name
            pend[29], pend[30], pend[31], pend[32], pend[33] = smode_s, cmode_s, parts_amt, labour_amt, total_amt
            pend[34], pend[35], pend[36], pend[37] = pdisc, ldisc, hdisc, amc_s
            pend[38], pend[39], pend[40], pend[41] = rating_s, sat_s, psf_iso, rem_s
            pend[42], pend[43] = appt_iso, apptno_s
            updated += 1
        elif matched_er and matched_er.get("id"):
            existing_sv_id = matched_er["id"]
            eff_s605_del_iso = delivery_iso
            if str(matched_er.get("jc_status") or "").strip().lower() in ("closed", "jc closed", "job card closed"):
                cl_iso_ex = format_date_iso(parse_date_obj(matched_er.get("jc_closed_time")))
                if cl_iso_ex and (not eff_s605_del_iso or cl_iso_ex > eff_s605_del_iso):
                    eff_s605_del_iso = cl_iso_ex
            upd_params_605.append((
                r_no, f_no, model_s, cust_s_upd,
                m1, m1, m2, m1, m2, m3, m4,
                raw_br, resolved_br, jc_iso, eff_s605_del_iso, cls_info["label"], cls_info["category"], km_v,
                veh_in_str, veh_out_str, sale_iso, adv_name, tech_name,
                smode_s, cmode_s, parts_amt, labour_amt, total_amt,
                pdisc, ldisc, hdisc, amc_s,
                rating_s, sat_s, psf_iso, rem_s,
                appt_iso, apptno_s, batch_id, jc_no, closed_605_str, jstat_605, existing_sv_id,
            ))
            upd_info = {
                "id": existing_sv_id,
                "jc_no": jc_no or matched_er.get("jc_no") or "",
                "frame_no": f_no_low,
                "jc_date": matched_er.get("jc_date") or jc_iso,
                "jc_status": jstat_605 or matched_er.get("jc_status") or "Closed",
                "jc_closed_time": closed_605_str or matched_er.get("jc_closed_time") or "",
            }
            if jc_no and f_no_low:
                by_jc_frame[(jc_no, f_no_low)] = upd_info
            if jc_no:
                by_jcno[jc_no] = upd_info
            by_veh_dt[veh_dt_key] = upd_info
            updated += 1
        else:
            p_idx_new = len(insert_rows_605)
            insert_rows_605.append([
                next_sno_ref[0], now_dt_str, r_no, f_no, model_s, cust_raw_605,
                m1, m1, m2, m1, m2, m3, m4,
                raw_br, resolved_br, jc_iso, delivery_iso, cls_info["label"], cls_info["category"], km_v, f"S605 ({fname_raw})", dedup_sig, batch_id,
                jc_no, veh_in_str, veh_out_str, sale_iso, adv_name, tech_name,
                smode_s, cmode_s, parts_amt, labour_amt, total_amt,
                pdisc, ldisc, hdisc, amc_s,
                rating_s, sat_s, psf_iso, rem_s, appt_iso, apptno_s, closed_605_str,
            ])
            new_info = {"pending_idx": p_idx_new, "jc_no": jc_no, "frame_no": f_no_low, "jc_date": jc_iso, "jc_status": jstat_605 or "Closed", "jc_closed_time": closed_605_str}
            if jc_no and f_no_low:
                by_jc_frame[(jc_no, f_no_low)] = new_info
            if jc_no:
                by_jcno[jc_no] = new_info
            by_veh_dt[veh_dt_key] = new_info
            next_sno_ref[0] += 1
            added += 1

    if cancel_jc_params_605:
        conn.executemany(
            "UPDATE service_vehicles SET jc_status = 'Cancelled' WHERE REPLACE(TRIM(COALESCE(jc_no, '')), '.0', '') = ?",
            [(p[0].split(".")[0].strip(),) for p in cancel_jc_params_605 if p and p[0]],
        )
    if upd_params_605:
        conn.executemany(
            """
            UPDATE service_vehicles
            SET reg_no = COALESCE(NULLIF(?, ''), reg_no),
                frame_no = COALESCE(NULLIF(?, ''), frame_no),
                model = COALESCE(NULLIF(?, ''), model),
                customer_name = COALESCE(NULLIF(?, ''), customer_name),
                mobile = ?, mobile_1 = ?, mobile_2 = ?,
                customer_mobile_1 = ?, customer_mobile_2 = ?, customer_mobile_3 = ?, customer_mobile_4 = ?,
                branch = ?, resolved_branch = ?,
                job_card_date = CASE WHEN TRIM(COALESCE(job_card_date, '')) = '' THEN ? ELSE job_card_date END,
                delivery_date = COALESCE(NULLIF(?, ''), delivery_date),
                service_type = ?, service_category = ?, km = ?,
                veh_in_time = CASE WHEN TRIM(COALESCE(veh_in_time, '')) = '' THEN ? ELSE veh_in_time END,
                veh_out_time = ?, sale_date = ?, advisor_name = COALESCE(NULLIF(?, ''), advisor_name), technician_name = ?,
                service_mode = ?, convenience_mode = ?, invoiced_parts = ?, invoiced_labour = ?, total_bill = ?,
                parts_discount = ?, labour_disc = ?, header_disc = ?, is_amc = ?,
                psf_rating = ?, psf_status = ?, psf_date = ?, psf_remarks = ?,
                appoint_date = ?, appointment_no = ?, upload_batch_id = ?,
                jc_no = COALESCE(NULLIF(jc_no, ''), ?),
                jc_closed_time = COALESCE(NULLIF(?, ''), jc_closed_time),
                jc_status = COALESCE(NULLIF(?, ''), CASE WHEN LOWER(TRIM(COALESCE(jc_status, ''))) IN ('', 'open', 'wip', 'allocated', 'unallocated', 'un allocated', 'job completed') THEN 'Closed' ELSE jc_status END),
                sheet_type = 'S605', has_s605 = 1
            WHERE id = ?
            """,
            upd_params_605,
        )
    if insert_rows_605:
        conn.executemany(
            """
            INSERT INTO service_vehicles (
                s_no, uploaded_at, reg_no, frame_no, model, customer_name,
                mobile, mobile_1, mobile_2, customer_mobile_1, customer_mobile_2, customer_mobile_3, customer_mobile_4,
                branch, resolved_branch, job_card_date, delivery_date, service_type, service_category, km, source, dedup_key, upload_batch_id,
                jc_no, veh_in_time, veh_out_time, sale_date, advisor_name, technician_name,
                service_mode, convenience_mode, invoiced_parts, invoiced_labour, total_bill,
                parts_discount, labour_disc, header_disc, is_amc,
                psf_rating, psf_status, psf_date, psf_remarks, appoint_date, appointment_no, jc_closed_time,
                sheet_type, is_pdi, has_s604, has_s605
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'S605', 0, 0, 1)
            """,
            [tuple(r) for r in insert_rows_605],
        )
    if rejected_batch_605:
        try:
            conn.executemany(
                """
                INSERT INTO upload_rejected_records (
                    batch_id, sheet_type, source_file, reg_no, frame_no, customer_name, jc_no, jc_date, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rejected_batch_605,
            )
        except Exception:
            pass
    return added, updated, excl


def _process_s904_df(conn, df, fname_raw, batch_id, now_dt_str, next_sno_ref):
    """
    Process S904 (ALLOCATION LIST) Excel/CSV:
    - Maps ONLY Advisor Name, Technician Name, and JC Start Time (as veh_in_time / inflow_date).
    - Never overwrites existing S605 final Advisor/Technician names or billing/km/sale fields.
    - Excludes Cancelled, Pending, Online, and PDI rows (marks existing jc_no Cancelled if cancelled).
    - Deduplicates across multiple same-day uploads by jc_no / (veh_id + jc_date).
    """
    c_jcno = _col_by_norms(df, "Job Card No", "Jc No")
    c_jcdt = _col_by_norms(df, "Job Card Date", "Jc Date")
    c_cust = _col_by_norms(df, "Customer", "Customer Name")
    c_phone = _col_by_norms(df, "Phone")
    c_mob = _col_by_norms(df, "Mobile", "Mobile #1")
    c_model = _col_by_norms(df, "Model", "Vehicle Model")
    c_frame = _col_by_norms(df, "Frame No", "Chassis No")
    c_reg = _col_by_norms(df, "RegnNo", "Regn No", "Reg No")
    c_jtype = _col_by_norms(df, "Job Type", "Jc Type")
    c_stat = _col_by_norms(df, "Status", "Jc Status")
    c_jstart = _col_by_norms(df, "JC Start Time", "Jc Start Time")
    c_jend = _col_by_norms(df, "JC End Time", "Jc End Time")
    c_adv = _col_by_norms(df, "Service Advisor", "Advisor", "Supervisor")
    c_tech = _col_by_norms(df, "Technician", "Mechanic")

    tech_exact_map, tech_alnum_map = _build_tech_lookup(conn)
    adv_exact_map_605, adv_alnum_map_605 = _build_advisor_lookup(conn)
    from db import get_dealer_branding
    _b605 = get_dealer_branding(conn)
    _eff605 = [str(b.get("name") or "").strip() for b in (_b605.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
    _def_br_605 = _eff605[0] if _eff605 else ""
    existing_rows = conn.execute(
        "SELECT id, jc_no, reg_no, frame_no, mobile_1, job_card_date, COALESCE(has_s605, 0) AS has_s605 FROM service_vehicles"
    ).fetchall()
    by_jcno = {}
    by_veh_dt = {}
    for er in existing_rows:
        jcn = str(er["jc_no"] or "").strip()
        er_info = {"id": er["id"], "jc_no": jcn, "has_s605": int(er["has_s605"] or 0)}
        if jcn:
            by_jcno[jcn] = er_info
        vid = (clean_vehicle_id(er["reg_no"]) or clean_vehicle_id(er["frame_no"]) or clean_mobile_str(er["mobile_1"])).lower()
        jdt = format_date_iso(parse_date_obj(er["job_card_date"])) or str(er["job_card_date"] or "").strip()
        if vid and jdt:
            by_veh_dt[f"{vid}|{jdt}"] = er_info

    added = updated = excl = 0
    adv_exact_map_904, adv_alnum_map_904 = _build_advisor_lookup(conn)
    from db import get_dealer_branding
    _b904 = get_dealer_branding(conn)
    _eff904 = [str(b.get("name") or "").strip() for b in (_b904.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
    _def_br_904 = _eff904[0] if _eff904 else "Rathinam Nagar"
    cancel_jc_params_904 = []
    rejected_batch_904 = []
    upd_s605_904 = []
    upd_open_904 = []
    insert_rows_904 = []
    for _, row in df.iterrows():
        jc_no = _cell_str(row, c_jcno).split(".")[0]
        jtype_raw = _cell_str(row, c_jtype)
        jstat_raw = _cell_str(row, c_stat)
        r_no = clean_vehicle_id(_cell_str(row, c_reg))
        if r_no.upper() in ("NEW", "UNREG", "TEMP", "FORREG", "FORREGN", "NA", "NIL"):
            r_no = ""
        f_no = clean_vehicle_id(_cell_str(row, c_frame))
        if r_no and r_no == f_no:
            r_no = ""
        cust_raw = _cell_str(row, c_cust) or "N/A"
        jc_start_str = _cell_str(row, c_jstart)
        jc_d = parse_date_obj(_cell_str(row, c_jcdt)) or parse_date_obj(jc_start_str)
        jc_iso = format_date_iso(jc_d) if jc_d else _cell_str(row, c_jcdt)

        jstat_low = jstat_raw.lower()
        jtype_low = jtype_raw.lower()
        if is_cancelled_status(jstat_raw):
            excl += 1
            if jc_no:
                cancel_jc_params_904.append((jc_no,))
            rejected_batch_904.append((str(batch_id or ""), "S904", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw or ""), str(jc_no or ""), str(jc_iso or ""), f"Cancelled Job Card ({jstat_raw})"))
            continue
        if _is_pdi_job(jtype_raw) or "pending" in jstat_low or "online" in jstat_low or "online" in jtype_low:
            excl += 1
            rejected_batch_904.append((str(batch_id or ""), "S904", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw or ""), str(jc_no or ""), str(jc_iso or ""), f"Excluded PDI/Pending/Online ({jstat_raw or jtype_raw})"))
            continue

        cls_info = classify_service_vehicle_entry(jtype_raw, fname_raw)
        if cls_info is None:
            excl += 1
            rejected_batch_904.append((str(batch_id or ""), "S904", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw or ""), str(jc_no or ""), str(jc_iso or ""), f"Excluded Job Type ({jtype_raw or 'Unknown'})"))
            continue

        m1, m2, m3, m4 = _dedup_mobile_slots(_cell_str(row, c_mob), _cell_str(row, c_phone))
        veh_id = r_no or f_no or m1
        if not veh_id:
            excl += 1
            rejected_batch_904.append((str(batch_id or ""), "S904", str(fname_raw or ""), str(r_no or ""), str(f_no or ""), str(cust_raw or ""), str(jc_no or ""), str(jc_iso or ""), "Missing Reg/Frame/Mobile"))
            continue

        adv_name = _resolve_or_insert_advisor(
            conn, _cell_str(row, c_adv), "",
            adv_exact_map_904, adv_alnum_map_904, default_branch=_def_br_904, allow_insert=True,
        )
        tech_name = _resolve_or_insert_technician(
            conn, _cell_str(row, c_tech), "", fname_raw,
            tech_exact_map, tech_alnum_map, allow_insert=True,
        )
        resolved_br = (
            resolve_branch_by_jc_or_staff(conn, jc_no, "advisor", adv_name, jc_iso, fallback_branch="")
            or resolve_staff_branch(conn, "technician", tech_name, jc_iso, fallback_branch="")
            or _def_br_904
        )
        inflow_iso = format_date_iso(parse_date_obj(jc_start_str)) or jc_iso

        veh_dt_key = f"{veh_id.lower()}|{jc_iso}"
        jc_end_str = _cell_str(row, c_jend)
        jc_comp_val_904 = jc_end_str or (now_dt_str if "job completed" in str(jstat_raw or "").strip().lower() else "")
        existing = by_jcno.get(jc_no) if jc_no else None
        if not existing and veh_dt_key in by_veh_dt:
            cand_904 = by_veh_dt[veh_dt_key]
            cand_jcno_904 = str(cand_904.get("jc_no") or "").strip()
            if not jc_no or not cand_jcno_904 or cand_jcno_904 == jc_no:
                existing = cand_904
        if existing:
            if "pending_idx" in existing:
                pend = insert_rows_904[existing["pending_idx"]]
                if jc_start_str:
                    pend[26] = jc_start_str
                if not str(pend[27] or "").strip():
                    pend[27] = inflow_iso
                if adv_name:
                    pend[15] = adv_name
                if tech_name:
                    pend[16] = tech_name
                if jstat_raw:
                    pend[24] = jstat_raw
                if not str(pend[14] or "").strip():
                    pend[14] = resolved_br
                if jc_comp_val_904 and not pend[28]:
                    pend[28] = jc_comp_val_904
            elif existing["has_s605"]:
                upd_s605_904.append((jc_start_str, inflow_iso, existing["id"]))
            else:
                upd_open_904.append((jc_start_str, inflow_iso, adv_name, adv_name, tech_name, jstat_raw, jstat_raw, resolved_br, jc_comp_val_904, jc_comp_val_904, existing["id"]))
            updated += 1
            continue

        dedup_sig = f"jc|{jc_no or veh_id.lower()}|{jc_iso}"
        p_idx_904 = len(insert_rows_904)
        insert_rows_904.append([
            next_sno_ref[0], now_dt_str, r_no, f_no, _cell_str(row, c_model), cust_raw,
            m1, m1, m2, m1, m2, m3, m4,
            resolved_br, resolved_br, adv_name, tech_name, jc_iso, cls_info["label"], cls_info["category"],
            f"S904 ({fname_raw})", dedup_sig, batch_id, jc_no, jstat_raw, "", jc_start_str,
            inflow_iso, jc_comp_val_904,
        ])
        new_ref = {"pending_idx": p_idx_904, "jc_no": jc_no, "has_s605": 0}
        if jc_no and jc_no.lower() not in ("0", "-", "na", "n/a"):
            by_jcno[jc_no] = new_ref
        by_veh_dt[veh_dt_key] = new_ref
        next_sno_ref[0] += 1
        added += 1

    if cancel_jc_params_904:
        conn.executemany("UPDATE service_vehicles SET jc_status = 'Cancelled' WHERE jc_no = ?", cancel_jc_params_904)
    if upd_s605_904:
        conn.executemany(
            """
            UPDATE service_vehicles
            SET has_s904 = 1,
                veh_in_time = CASE WHEN TRIM(COALESCE(veh_in_time, '')) = '' THEN ? ELSE veh_in_time END,
                inflow_date = CASE WHEN TRIM(COALESCE(inflow_date, '')) = '' THEN ? ELSE inflow_date END
            WHERE id = ?
            """,
            upd_s605_904,
        )
    if upd_open_904:
        conn.executemany(
            """
            UPDATE service_vehicles
            SET has_s904 = 1,
                veh_in_time = COALESCE(NULLIF(?, ''), veh_in_time),
                inflow_date = COALESCE(NULLIF(inflow_date, ''), ?),
                advisor_name = CASE WHEN TRIM(COALESCE(?, '')) != '' AND COALESCE(has_s605, 0) = 0 THEN ? ELSE advisor_name END,
                technician_name = COALESCE(NULLIF(?, ''), technician_name),
                jc_status = CASE
                    WHEN LOWER(TRIM(COALESCE(jc_status, ''))) IN ('closed', 'jc closed', 'job card closed') THEN jc_status
                    WHEN LOWER(TRIM(COALESCE(?, ''))) IN ('closed', 'jc closed', 'job card closed')
                        THEN CASE WHEN TRIM(COALESCE(jc_status, '')) = '' THEN 'Job Completed' ELSE jc_status END
                    ELSE COALESCE(NULLIF(?, ''), jc_status)
                END,
                resolved_branch = COALESCE(NULLIF(resolved_branch, ''), ?),
                job_completed_at = CASE WHEN TRIM(COALESCE(job_completed_at, '')) = '' AND ? != '' THEN ? ELSE job_completed_at END
            WHERE id = ?
            """,
            upd_open_904,
        )
    if insert_rows_904:
        conn.executemany(
            """
            INSERT INTO service_vehicles (
                s_no, uploaded_at, reg_no, frame_no, model, customer_name,
                mobile, mobile_1, mobile_2, customer_mobile_1, customer_mobile_2, customer_mobile_3, customer_mobile_4,
                branch, resolved_branch, advisor_name, technician_name, job_card_date, service_type, service_category,
                source, dedup_key, upload_batch_id, jc_no, jc_status, jc_closed_time, veh_in_time,
                sheet_type, inflow_date, job_completed_at, is_pdi, has_s604, has_s605, has_s904
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'S904', ?, ?, 0, 0, 0, 1)
            """,
            [tuple(r) for r in insert_rows_904],
        )
    if rejected_batch_904:
        try:
            conn.executemany(
                """
                INSERT INTO upload_rejected_records (
                    batch_id, sheet_type, source_file, reg_no, frame_no, customer_name, jc_no, jc_date, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rejected_batch_904,
            )
        except Exception:
            pass

    return added, updated, excl


def _process_s702_df(conn, df, fname_raw, batch_id, now_dt_str):
    """
    S702 Cumulative Dissatisfied PSF match (no raw sheet storage in service_vehicles).
    Ignores 'Appoint on', matches by Reg No against S605/customers, creates Advisor PSF Cards.
    """
    c_cust = _col_by_norms(df, "Customer", "Customer Name")
    c_mob = _col_by_norms(df, "Contact Number", "Mobile", "Customer Mobile", "Phone")
    c_jcdt = _col_by_norms(df, "JC Date", "Job Card Date")
    c_fudt = _col_by_norms(df, "Followup Date", "PSF Date", "PSF_DATE")
    c_reg = _col_by_norms(df, "Reg No", "Regn No", "RegnNo", "Registration No")
    c_adv = _col_by_norms(df, "Ser Advisor", "Service Advisor", "Advisor", "Advisor Name", "SA Name", "Supervisor")
    c_mech = _col_by_norms(df, "Mechanic", "Technician", "Technician Name", "Mech Name", "Tech Name")
    c_prob = _col_by_norms(df, "Problem mentioned by customer", "Problem", "Remarks", "Complaint")
    c_rating = _col_by_norms(df, "Rating", "PSF Rating", "Customer Rating", "Score", "Rating Value", "Satisfaction Rating", "NPS Score")

    existing_keys = {
        str(r["dedup_key"] or "")
        for r in conn.execute("SELECT dedup_key FROM psf_cards").fetchall()
    }
    active_advisors = [
        str(ar["name"] or "").strip()
        for ar in conn.execute("SELECT name FROM advisors ORDER BY id ASC").fetchall()
        if str(ar["name"] or "").strip()
    ]
    active_adv_set = {a.lower(): a for a in active_advisors}
    active_adv_norm = {re.sub(r"[^a-z0-9]+", "", a.lower()): a for a in active_advisors if re.sub(r"[^a-z0-9]+", "", a.lower())}
    tech_exact_map, tech_alnum_map = _build_tech_lookup(conn)
    adv_exact_map_605, adv_alnum_map_605 = _build_advisor_lookup(conn)
    from db import get_dealer_branding
    _b605 = get_dealer_branding(conn)
    _eff605 = [str(b.get("name") or "").strip() for b in (_b605.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
    _def_br_605 = _eff605[0] if _eff605 else ""

    sv_lookup = {}
    sv_exact_jc_lookup = {}
    for sv in conn.execute(
        "SELECT reg_no, frame_no, model, advisor_name, technician_name, resolved_branch, branch, invoiced_parts, invoiced_labour, total_bill, psf_rating, jc_closed_time, delivery_date, veh_out_time, job_card_date FROM service_vehicles WHERE COALESCE(is_pdi, 0) = 0 AND LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%' ORDER BY COALESCE(has_s605, 0) DESC, job_card_date DESC, id DESC"
    ).fetchall():
        rk = clean_vehicle_id(sv["reg_no"]).lower()
        fk_sv = clean_vehicle_id(sv["frame_no"]).lower()
        d_sv = dict(sv)
        for vkey_sv in (rk, fk_sv):
            if not vkey_sv:
                continue
            cur_sv = sv_lookup.get(vkey_sv)
            if not cur_sv:
                sv_lookup[vkey_sv] = dict(d_sv)
            else:
                for fld in ("advisor_name", "technician_name", "psf_rating", "model", "resolved_branch", "branch", "jc_closed_time", "delivery_date", "veh_out_time"):
                    if not str(cur_sv.get(fld) or "").strip() and str(d_sv.get(fld) or "").strip():
                        cur_sv[fld] = d_sv[fld]
            j_iso_sv = format_date_iso(parse_date_obj(sv["job_card_date"]))
            if j_iso_sv and (vkey_sv, j_iso_sv) not in sv_exact_jc_lookup:
                sv_exact_jc_lookup[(vkey_sv, j_iso_sv)] = dict(d_sv)
            elif j_iso_sv:
                ex_sv = sv_exact_jc_lookup[(vkey_sv, j_iso_sv)]
                for fld in ("advisor_name", "technician_name", "psf_rating", "model", "resolved_branch", "branch", "jc_closed_time", "delivery_date", "veh_out_time"):
                    if not str(ex_sv.get(fld) or "").strip() and str(d_sv.get(fld) or "").strip():
                        ex_sv[fld] = d_sv[fld]

    closed_psf_regs = {
        clean_vehicle_id(r["reg_no"]).lower()
        for r in conn.execute("SELECT reg_no FROM psf_cards WHERE LOWER(COALESCE(status, '')) LIKE 'closed%'").fetchall()
        if r["reg_no"]
    }

    cust_lookup = {}
    for cr in conn.execute("SELECT id, reg_no, frame_no, model, branch, prev_service_advisor, prev_service_technician, psf_rating FROM customers ORDER BY id DESC").fetchall():
        rk = clean_vehicle_id(cr["reg_no"]).lower()
        fk_cr = clean_vehicle_id(cr["frame_no"]).lower()
        for vkey_cr in (rk, fk_cr):
            if vkey_cr and vkey_cr not in cust_lookup:
                cust_lookup[vkey_cr] = dict(cr)

    psf_cutoff = get_psf_cutoff_date(conn=conn)
    added = dup = excl = relieved_split_count = 0
    relieved_advisors = set()
    rr_idx = 0
    for _, row in df.iterrows():
        r_no = clean_vehicle_id(_cell_str(row, c_reg))
        cust_raw_702 = _cell_str(row, c_cust) or "N/A"
        jc_iso = format_date_iso(parse_date_obj(_cell_str(row, c_jcdt))) or _cell_str(row, c_jcdt)
        fu_iso = format_date_iso(parse_date_obj(_cell_str(row, c_fudt))) or _cell_str(row, c_fudt)
        if not r_no:
            excl += 1
            _log_rejected_record(conn, batch_id, "S702", fname_raw, "", "", cust_raw_702, "", jc_iso, "Missing Reg No")
            continue
        sv_match = sv_exact_jc_lookup.get((r_no.lower(), jc_iso)) or sv_lookup.get(r_no.lower(), {})
        del_iso = format_date_iso(parse_date_obj(sv_match.get("jc_closed_time") or sv_match.get("delivery_date") or sv_match.get("veh_out_time"))) or jc_iso
        eff_del = del_iso or jc_iso
        if (eff_del and eff_del < psf_cutoff) or not is_on_or_after_psf_cutoff(fu_iso, eff_del, cutoff_date=psf_cutoff):
            excl += 1
            _log_rejected_record(conn, batch_id, "S702", fname_raw, r_no, "", cust_raw_702, "", eff_del or fu_iso, f"Pre-Cutoff Delivery (< {psf_cutoff})")
            continue
        prob = _cell_str(row, c_prob) or "Customer Dissatisfied (S702)"
        dedup_sig = f"s702|{r_no.lower()}|{eff_del or jc_iso}"
        if dedup_sig in existing_keys:
            dup += 1
            _log_rejected_record(conn, batch_id, "S702", fname_raw, r_no, "", cust_raw_702, "", eff_del or fu_iso, "Duplicate S702 PSF Card")
            continue
        existing_keys.add(dedup_sig)
        is_repeat = 1 if r_no.lower() in closed_psf_regs else 0
        sla_dl = (datetime.now() + timedelta(hours=72)).strftime("%Y-%m-%d %H:%M:%S")
        cust_match = cust_lookup.get(r_no.lower(), {})
        raw_adv_name = (
            _cell_str(row, c_adv)
            or str(sv_match.get("advisor_name") or "").strip()
            or str(cust_match.get("prev_service_advisor") or "").strip()
        )
        raw_adv_norm = re.sub(r"[^a-z0-9]+", "", raw_adv_name.lower())
        is_relieved = 0
        assigned_adv = raw_adv_name
        if raw_adv_name.lower() in active_adv_set:
            assigned_adv = active_adv_set[raw_adv_name.lower()]
        elif raw_adv_norm and raw_adv_norm in active_adv_norm:
            assigned_adv = active_adv_norm[raw_adv_norm]
        elif active_advisors:
            is_relieved = 1
            if raw_adv_name:
                relieved_advisors.add(raw_adv_name)
            assigned_adv = active_advisors[rr_idx % len(active_advisors)]
            rr_idx += 1
            relieved_split_count += 1

        raw_mech_name = (
            _cell_str(row, c_mech)
            or str(sv_match.get("technician_name") or "").strip()
            or str(cust_match.get("prev_service_technician") or "").strip()
        )
        tech_name = _resolve_or_insert_technician(
            conn, raw_mech_name,
            "", fname_raw, tech_exact_map, tech_alnum_map, allow_insert=True,
        )

        branch_v = (
            resolve_staff_branch(conn, "advisor", assigned_adv, jc_iso or fu_iso)
            or normalize_branch_label(sv_match.get("resolved_branch") or sv_match.get("branch") or cust_match.get("branch") or "")
        )
        rating_v = _cell_str(row, c_rating) or str(sv_match.get("psf_rating") or "").strip() or str(cust_match.get("psf_rating") or "").strip()
        parts_v = float(sv_match.get("invoiced_parts") or 0.0)
        labour_v = float(sv_match.get("invoiced_labour") or 0.0)
        total_v = float(sv_match.get("total_bill") or (parts_v + labour_v))

        conn.execute(
            """
            INSERT INTO psf_cards (
                customer_id, reg_no, frame_no, customer_name, mobile, model,
                jc_date, delivery_date, psf_date, advisor_name, original_advisor, is_relieved_advisor,
                technician_name, branch, rating, complaint_text, parts_amount, labour_amount, total_amount,
                is_repeat_complaint, sla_deadline_at,
                status, source, dedup_key, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Open', 'S702', ?, ?, ?)
            """,
            (
                cust_match.get("id"),
                r_no,
                str(sv_match.get("frame_no") or cust_match.get("frame_no") or ""),
                _cell_str(row, c_cust) or "N/A",
                clean_mobile_str(_cell_str(row, c_mob)),
                str(sv_match.get("model") or cust_match.get("model") or ""),
                jc_iso, eff_del, (fu_iso or eff_del), assigned_adv, raw_adv_name, is_relieved,
                tech_name, branch_v, rating_v, prob, parts_v, labour_v, total_v,
                is_repeat, sla_dl,
                dedup_sig, now_dt_str, now_dt_str,
            ),
        )
        if cust_match.get("id"):
            conn.execute(
                """
                UPDATE customers
                SET psf_source = 'S702', psf_rating = ?, psf_date = ?,
                    psf_advisor = ?, psf_technician = ?, psf_branch = ?,
                    customer_complaints = CASE WHEN TRIM(COALESCE(customer_complaints, '')) = '' THEN ? ELSE customer_complaints END,
                    updated_at = ?
                WHERE id = ?
                """,
                (rating_v, fu_iso, assigned_adv, tech_name, branch_v, prob, now_dt_str, cust_match["id"]),
            )
        added += 1
    return added, dup, excl, relieved_split_count, sorted(relieved_advisors)


def sync_psf_rework_jcs(conn):
    """Link newly opened/closed Rework or PSF Job Cards in service_vehicles to open psf_cards."""
    open_cards = conn.execute(
        "SELECT id, reg_no, frame_no, jc_date, delivery_date, psf_date, status, rework_jc_no FROM psf_cards WHERE LOWER(COALESCE(status, '')) NOT LIKE 'closed%'"
    ).fetchall()
    if not open_cards:
        return 0
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    psf_cutoff = get_psf_cutoff_date(conn=conn)
    updated = 0
    for card in open_cards:
        r_no = clean_vehicle_id(card["reg_no"]).upper()
        f_no = clean_vehicle_id(card["frame_no"]).upper()
        min_dt = format_date_iso(parse_date_obj(card["delivery_date"] or card["jc_date"])) or psf_cutoff
        sv = conn.execute(
            """
            SELECT jc_no, job_card_date, jc_closed_time, delivery_date, has_s605, service_type
            FROM service_vehicles
            WHERE LOWER(COALESCE(jc_status, '')) NOT LIKE '%cancel%'
              AND LOWER(COALESCE(service_type, '')) NOT LIKE '%pdi%'
              AND (
                  (? != '' AND REPLACE(UPPER(TRIM(reg_no)), ' ', '') = ?)
                  OR (? != '' AND UPPER(TRIM(frame_no)) = ?)
              )
              AND job_card_date > ?
            ORDER BY job_card_date DESC, id DESC LIMIT 1
            """,
            (r_no, r_no, f_no, f_no, min_dt),
        ).fetchone()
        if not sv:
            continue
        jc_no = str(sv["jc_no"] or "").strip()
        jc_dt = str(sv["job_card_date"] or "").strip()
        svc_lbl = str(sv["service_type"] or "PSF / Rework / RR").strip()
        closed_at = str(sv["jc_closed_time"] or sv["delivery_date"] or "").strip()
        is_closed_jc = bool(sv["has_s605"] or closed_at)
        new_st = f"Closed (PSF Done - JC #{jc_no})" if is_closed_jc else "Rework JC Opened"
        if str(card["rework_jc_no"] or "") != jc_no or (is_closed_jc and not str(card["status"] or "").lower().startswith("closed")):
            conn.execute(
                """
                UPDATE psf_cards
                SET rework_jc_no = ?, rework_jc_date = ?, rework_jc_closed_at = ?,
                    status = ?, closure_reason = CASE WHEN ? != '' THEN ? ELSE closure_reason END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    jc_no, jc_dt, closed_at if is_closed_jc else "", new_st,
                    (f"Auto-Closed: {svc_lbl} JC #{jc_no} Delivered" if is_closed_jc else ""),
                    (f"Auto-Closed: {svc_lbl} JC #{jc_no} Delivered" if is_closed_jc else ""),
                    now_str, card["id"],
                ),
            )
            updated += 1
    return updated


def _is_followup_sheet_df(df):
    if df is None or df.empty:
        return False
    norm_cols = {normalize_header_key(c) for c in df.columns}
    has_veh_or_mob = any(k in norm_cols for k in ("regno", "regnno", "registrationno", "frameno", "chassisno", "mobile1", "mobileno1", "mobile", "phone"))
    has_fu_hint = any(k in norm_cols for k in ("serviceduedate", "duedate", "nextserviceduedate", "servicetype", "saledate", "lastservicedate", "ccename", "source"))
    return has_veh_or_mob and has_fu_hint


def _check_cross_dealership_upload_guard(df, filename_str=""):
    """Block accidentally uploading one dealership's Excel into another dealership's isolated DB."""
    if df is None or df.empty:
        return True, ""
    try:
        from db import get_active_dealer_code, get_all_dealerships, raw_db_session
        cur_dc = get_active_dealer_code()
        with raw_db_session() as rconn:
            dlrs = get_all_dealerships(conn=rconn, active_only=False)
            if len(dlrs) <= 1:
                return True, ""
            dlr_labels = {}
            dlr_branches = {}
            for d in dlrs:
                dc = str(d.get("dealer_code") or "").strip().upper()
                dlr_labels[dc] = str(d.get("display_name") or d.get("location_name") or dc).strip()
                bset = set()
                for b in (d.get("branches") or []):
                    bn = str((b.get("name") if isinstance(b, dict) else b) or "").strip().lower()
                    if bn and len(bn) >= 4:
                        bset.add(bn)
                dlr_branches[dc] = bset

            cur_bset = dlr_branches.get(cur_dc, set())
            staff_by_dc = {}
            for tbl in ("advisors", "technicians"):
                for sr in rconn.execute(f"SELECT COALESCE(dealer_code, 'SMM') AS dc, name FROM {tbl}").fetchall():
                    dc = str(sr["dc"] or "SMM").strip().upper()
                    nm = re.sub(r"[^a-z0-9]+", "", str(sr["name"] or "").strip().lower())
                    if nm and len(nm) >= 3:
                        staff_by_dc.setdefault(dc, set()).add(nm)

        cur_staff = staff_by_dc.get(cur_dc, set())
        sample_df = df.head(120)

        # 1. Check Branch column against other dealerships' exclusive branch names
        c_br = _col_by_norms(sample_df, "Branch", "Allocated Branch", "Location")
        if c_br:
            br_vals = [str(v or "").strip().lower() for v in sample_df[c_br].dropna().tolist() if str(v or "").strip()]
            if br_vals:
                cur_br_hits = sum(1 for v in br_vals if any(cb in v for cb in cur_bset))
                if cur_br_hits == 0:
                    for odc, obset in dlr_branches.items():
                        if odc == cur_dc:
                            continue
                        excl_b = obset - cur_bset
                        if not excl_b:
                            continue
                        hits = sum(1 for v in br_vals if any(ob in v for ob in excl_b))
                        if hits >= 3 and hits >= len(br_vals) * 0.5:
                            return False, f"⚠️ Wrong Dealership File! Branch column in '{filename_str}' belongs to '{dlr_labels.get(odc, odc)}', not '{dlr_labels.get(cur_dc, cur_dc)}'."

        # 2. Check Advisor / Technician names against other dealerships' exclusive staff
        staff_norms_in_file = set()
        for cand_col in (
            _col_by_norms(sample_df, "Supervisor", "Service Advisor", "Advisor", "Ser Advisor", "SA"),
            _col_by_norms(sample_df, "Mechanic", "Technician", "Tech"),
        ):
            if cand_col:
                for v in sample_df[cand_col].dropna().tolist():
                    nm = re.sub(r"[^a-z0-9]+", "", str(v or "").strip().lower())
                    if nm and len(nm) >= 3 and nm not in {"nan", "none", "unassigned"}:
                        staff_norms_in_file.add(nm)

        if len(staff_norms_in_file) >= 3:
            cur_hits = len(staff_norms_in_file & cur_staff)
            if cur_hits == 0:
                best_dc, best_hits = None, 0
                for odc, ostaff in staff_by_dc.items():
                    if odc == cur_dc:
                        continue
                    excl_staff = ostaff - cur_staff
                    hits = len(staff_norms_in_file & excl_staff)
                    if hits > best_hits:
                        best_dc, best_hits = odc, hits
                if best_dc and best_hits >= 3 and best_hits >= len(staff_norms_in_file) * 0.5:
                    return False, f"⚠️ Wrong Dealership File! Staff names in '{filename_str}' match '{dlr_labels.get(best_dc, best_dc)}', not '{dlr_labels.get(cur_dc, cur_dc)}'."
    except Exception:
        pass
    return True, ""


def _process_smart_service_files(files):
    from db import is_yamaha_dealer
    if is_yamaha_dealer():
        from yamaha_upload import process_yamaha_smart_files
        return process_yamaha_smart_files(files)
    init_db()
    now_dt_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    actor_name = str(request.form.get("actor_name") or "Uploader").strip()
    actor_role = str(request.form.get("actor_role") or "uploader").strip()

    per_file_results = []
    unmatched_files = []
    file_errors = []
    batch_ids = []
    followup_routed_files = []
    totals = {"s604_added": 0, "s605_added": 0, "s605_updated": 0, "s702_added": 0, "followup_added": 0, "skipped_dup": 0, "excluded_pdi_cancel": 0}

    touched_keys = set()

    for f in files:
        fname_raw = f.filename
        fpath = _unique_upload_path(fname_raw)
        f.save(fpath)
        try:
            df = read_excel_dynamic_header(fpath, max_scan_rows=20)
            stype = detect_service_sheet_type(df)
            if not stype and _is_followup_sheet_df(df):
                try:
                    f.stream.seek(0)
                except Exception:
                    pass
                followup_routed_files.append(f)
                continue
            if not stype:
                unmatched_files.append(fname_raw)
                file_errors.append(f"{fname_raw}: Unrecognized sheet headers (expected S604, S605, S702, or Follow-up)")
                continue

            _ok_dlr, _err_dlr = _check_cross_dealership_upload_guard(df, fname_raw)
            if not _ok_dlr:
                unmatched_files.append(fname_raw)
                file_errors.append(_err_dlr)
                continue

            if df is not None and not df.empty:
                c_reg_tk = _find_reg_col(df)
                c_frm_tk = _find_frame_col(df)
                for col_tk in (c_reg_tk, c_frm_tk):
                    if col_tk and col_tk in df.columns:
                        for v_tk in df[col_tk].dropna().tolist():
                            k_tk = clean_vehicle_id(v_tk).lower()
                            if k_tk:
                                touched_keys.add(k_tk)

            import time as _time
            _file_batch_id = None
            _totals_snap = dict(totals)
            _pf_len_snap = len(per_file_results)
            for _attempt in range(5):
                try:
                    totals.clear()
                    totals.update(_totals_snap)
                    del per_file_results[_pf_len_snap:]
                    _file_batch_id = None
                    with db_session() as conn:
                        from db import USE_POSTGRES
                        if USE_POSTGRES:
                            try:
                                conn.execute("SET LOCAL statement_timeout = '180000'")
                            except Exception:
                                pass
                        max_sno_row = conn.execute("SELECT COALESCE(MAX(s_no), 0) AS mx FROM service_vehicles").fetchone()
                        next_sno_ref = [int(max_sno_row["mx"] or 0) + 1]
                        cur_batch = conn.execute(
                            """
                            INSERT INTO upload_batches (batch_type, filename, uploaded_by, uploader_role, uploaded_at, status)
                            VALUES (?, ?, ?, ?, ?, 'active')
                            """,
                            (stype.lower(), fname_raw, actor_name, actor_role, now_dt_str),
                        )
                        batch_id = cur_batch.lastrowid
                        _file_batch_id = batch_id

                        if stype == "S604":
                            added, dup, excl, merged = _process_s604_df(conn, df, fname_raw, batch_id, now_dt_str, next_sno_ref)
                            totals["s604_added"] += added
                            totals["s605_updated"] += merged
                            totals["skipped_dup"] += dup
                            totals["excluded_pdi_cancel"] += excl
                            tot_in = added + dup + excl + merged
                            conn.execute(
                                "UPDATE upload_batches SET total_input_rows = ?, added_count = ?, skipped_dup = ?, excluded_count = ? WHERE id = ?",
                                (tot_in, added + merged, dup, excl, batch_id),
                            )
                            per_file_results.append({"file": fname_raw, "type": "S604", "added": added, "merged": merged, "dup": dup, "excluded": excl})
                        elif stype == "S605":
                            added, upd, excl = _process_s605_df(conn, df, fname_raw, batch_id, now_dt_str, next_sno_ref)
                            totals["s605_added"] += added
                            totals["s605_updated"] += upd
                            totals["excluded_pdi_cancel"] += excl
                            tot_in = added + upd + excl
                            conn.execute(
                                "UPDATE upload_batches SET total_input_rows = ?, added_count = ?, skipped_dup = ?, excluded_count = ? WHERE id = ?",
                                (tot_in, added, upd, excl, batch_id),
                            )
                            per_file_results.append({"file": fname_raw, "type": "S605", "added": added, "updated": upd, "excluded": excl})
                            try:
                                refresh_amc_usage_and_sync_customers(conn, target_frames=touched_keys or None)
                            except Exception:
                                pass
                        elif stype == "S409":
                            s409_res = _process_s409_amc_df(conn, df, fname_raw, batch_id, now_dt_str)
                            totals["s409_added"] = totals.get("s409_added", 0) + s409_res["upserted"]
                            tot_in = s409_res["total"]
                            conn.execute(
                                "UPDATE upload_batches SET total_input_rows = ?, added_count = ?, skipped_dup = ?, excluded_count = ? WHERE id = ?",
                                (tot_in, s409_res["upserted"], s409_res["skipped"], 0, batch_id),
                            )
                            per_file_results.append({
                                "file": fname_raw, "type": "S409 (AMC)",
                                "added": s409_res["upserted"], "skipped": s409_res["skipped"],
                                "customers_synced": s409_res["customers_synced"],
                            })
                        elif stype == "S904":
                            added, upd, excl = _process_s904_df(conn, df, fname_raw, batch_id, now_dt_str, next_sno_ref)
                            totals["s904_added"] = totals.get("s904_added", 0) + added
                            totals["s904_updated"] = totals.get("s904_updated", 0) + upd
                            totals["excluded_pdi_cancel"] += excl
                            tot_in = added + upd + excl
                            conn.execute(
                                "UPDATE upload_batches SET total_input_rows = ?, added_count = ?, skipped_dup = ?, excluded_count = ? WHERE id = ?",
                                (tot_in, added, upd, excl, batch_id),
                            )
                            per_file_results.append({"file": fname_raw, "type": "S904", "added": added, "updated": upd, "excluded": excl})
                        elif stype == "V301":
                            v3_res = _process_v301_df(conn, df, fname_raw, batch_id, now_dt_str)
                            totals["v301_added"] = totals.get("v301_added", 0) + v3_res["added"]
                            totals["v301_updated"] = totals.get("v301_updated", 0) + v3_res["updated"]
                            totals["v301_own_pulled"] = totals.get("v301_own_pulled", 0) + v3_res["own_pulled"]
                            totals["v301_ad_removed"] = totals.get("v301_ad_removed", 0) + v3_res["ad_removed"]
                            totals["v301_rescheduled"] = totals.get("v301_rescheduled", 0) + v3_res["rescheduled_count"]
                            totals["excluded_pdi_cancel"] += v3_res["cancelled_skipped"]
                            tot_in = v3_res["added"] + v3_res["updated"] + v3_res["cancelled_skipped"]
                            conn.execute(
                                "UPDATE upload_batches SET total_input_rows = ?, added_count = ?, skipped_dup = ?, excluded_count = ? WHERE id = ?",
                                (tot_in, v3_res["added"] + v3_res["updated"], 0, v3_res["cancelled_skipped"], batch_id),
                            )
                            per_file_results.append({
                                "file": fname_raw, "type": "V301",
                                "added": v3_res["added"], "updated": v3_res["updated"],
                                "cancelled_skipped": v3_res["cancelled_skipped"],
                                "own_pulled": v3_res["own_pulled"],
                                "ad_removed": v3_res["ad_removed"],
                                "rescheduled": v3_res["rescheduled_count"],
                            })
                        elif stype == "S702":
                            added, dup, excl, rel_split, rel_advs = _process_s702_df(conn, df, fname_raw, batch_id, now_dt_str)
                            totals["s702_added"] += added
                            totals["skipped_dup"] += dup
                            totals["excluded_pdi_cancel"] += excl
                            totals["relieved_psf_split"] = totals.get("relieved_psf_split", 0) + rel_split
                            tot_in = added + dup + excl
                            conn.execute(
                                "UPDATE upload_batches SET total_input_rows = ?, added_count = ?, skipped_dup = ?, excluded_count = ? WHERE id = ?",
                                (tot_in, added, dup, excl, batch_id),
                            )
                            per_file_results.append({
                                "file": fname_raw, "type": "S702", "total_read": tot_in,
                                "psf_cards_added": added, "dup": dup, "excluded": excl,
                                "relieved_psf_split": rel_split, "relieved_advisors": rel_advs,
                            })
                    break
                except Exception as _db_ex:
                    if "deadlock detected" in str(_db_ex).lower() and _attempt < 4:
                        _time.sleep(0.5 * (_attempt + 1))
                        continue
                    raise
            if _file_batch_id is not None:
                batch_ids.append(_file_batch_id)
        except Exception as ex:
            unmatched_files.append(fname_raw)
            file_errors.append(f"{fname_raw}: {ex}")
        finally:
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass
    # (each file is removed in its own finally-block; never wipe the shared folder)

    with db_session() as conn:
        sync_res = sync_service_vehicles_to_followup(
            conn=conn,
            target_keys=touched_keys if touched_keys else None,
            skip_full_cleanup=True,
        )
        pd_sync_res = sync_pickup_drop_from_service_vehicles(conn, target_keys=touched_keys if touched_keys else None)
        if isinstance(sync_res, dict) and not sync_res.get("pd_sync"):
            sync_res["pd_sync"] = pd_sync_res
    has_service_completion_or_sales = any(
        pf.get("type") in ("S605", "V301", "S904") for pf in per_file_results
    )
    with db_session() as conn:
        sync_psf_rework_jcs(conn)
        backfill_res = backfill_latest_service_branch_and_reroute_unstarted(
            conn,
            target_keys=touched_keys if touched_keys else None,
        )
    invalidate_sv_caches()
    try:
        from followup import invalidate_analytics_cache
        invalidate_analytics_cache()
    except Exception:
        pass
    pull_90d_res = {"added_count": 0}
    pull_30d_res = {"added_count": 0}
    if has_service_completion_or_sales:
        with db_session() as conn:
            pull_90d_res = pull_serviced_vehicles_90d_to_followup(conn=conn)
        with db_session() as conn:
            pull_30d_res = pull_30d_not_followup_return(conn=conn, skip_promote=True)
    totals["pulled_90d"] = int((pull_90d_res or {}).get("added_count", 0))
    totals["pulled_30d"] = int((pull_30d_res or {}).get("added_count", 0))

    s605_alert = None
    with db_session() as conn:
        if any(pf.get("type") == "S605" for pf in per_file_results) and batch_ids:
            try:
                from followup import _scan_zero_billing_and_short30
                scan_res = _scan_zero_billing_and_short30(conn, batch_ids=batch_ids)
                zb_t = scan_res["zero_billing"]["totals"]
                s30_t = scan_res["short_30m"]["totals"]
                zb_cnt = int(zb_t.get("total_zero", 0))
                s30_cnt = int(s30_t.get("total_30m", 0))
                if zb_cnt > 0 or s30_cnt > 0:
                    alert_msg = (
                        f"S605 Upload Alert ({', '.join(pf['file'] for pf in per_file_results if pf.get('type') == 'S605')}):\n"
                        f"• Zero Billing: {zb_cnt} (Free Parts=0: {zb_t.get('free_parts_zero', 0)}, "
                        f"Paid AMC Lab=0: {zb_t.get('paid_amc_labour_zero', 0)}, Paid Non-AMC Lab=0: {zb_t.get('paid_non_amc_labour_zero', 0)}, "
                        f"Paid AMC Parts=0: {zb_t.get('paid_amc_parts_zero', 0)}, Paid Non-AMC Parts=0: {zb_t.get('paid_non_amc_parts_zero', 0)}, "
                        f"Accident: {zb_t.get('acc_zero', 0)})\n"
                        f"• Short-Time Delivery (<=30 mins): {s30_cnt} (Free: {s30_t.get('free_30m', 0)}, Paid: {s30_t.get('paid_30m', 0)}, Accident: {s30_t.get('acc_30m', 0)})"
                    )
                    conn.execute(
                        "INSERT INTO portal_broadcasts (message, sender_name, is_active, target_roles) VALUES (?, 'S605 Upload Alert', 1, 'admin,super_admin')",
                        (alert_msg,),
                    )
                    s605_alert = {"zero_billing_count": zb_cnt, "short_30m_count": s30_cnt, "message": alert_msg}
            except Exception:
                s605_alert = None

        log_sync_event(
            conn,
            action_type="upload_smart_service",
            summary=f"Smart Upload processed {len(per_file_results)} file(s): S604+{totals['s604_added']}, S605+{totals['s605_added']}/upd{totals['s605_updated']}, S702+{totals['s702_added']}, 90D+{totals['pulled_90d']}, 30D+{totals['pulled_30d']}",
            details={"per_file": per_file_results, "totals": totals, "sync": sync_res, "backfill": backfill_res, "pull_90d": pull_90d_res, "pull_30d": pull_30d_res, "errors": file_errors},
        )

    if followup_routed_files and not per_file_results and not unmatched_files:
        return _process_uploaded_excel_files(followup_routed_files)

    fu_msg_note = ""
    all_batch_ids = list(batch_ids)
    if followup_routed_files:
        fu_resp = _process_uploaded_excel_files(followup_routed_files)
        fu_json = fu_resp[0].get_json() if isinstance(fu_resp, tuple) else fu_resp.get_json()
        if fu_json and fu_json.get("summary"):
            totals["followup_added"] = fu_json["summary"].get("added_count", 0)
            for fb in fu_json["summary"].get("batch_ids") or []:
                all_batch_ids.append(fb)
        fu_msg_note = f" | Follow-up Sheet(s): {fu_json.get('message', 'Processed') if fu_json else 'Processed'}"

    if not per_file_results and unmatched_files:
        return jsonify({
            "status": "error",
            "unmatched_files": unmatched_files,
            "file_errors": file_errors,
            "message": f"Rejected unrecognized file(s): {'; '.join(file_errors)}",
        }), 400

    rejected_count = 0
    if all_batch_ids:
        with db_session() as rconn:
            ph = ",".join("?" for _ in all_batch_ids)
            rrow = rconn.execute(
                f"SELECT COUNT(*) AS cnt FROM upload_rejected_records WHERE batch_id IN ({ph})",
                [str(b) for b in all_batch_ids],
            ).fetchone()
            rejected_count = int(rrow["cnt"] or 0) if rrow else 0

    return jsonify({
        "status": "success",
        "per_file": per_file_results,
        "totals": totals,
        "batch_ids": all_batch_ids,
        "rejected_count": rejected_count,
        "s605_alert": locals().get("s605_alert"),
        "unmatched_files": unmatched_files,
        "sync_matched": sync_res["matched_count"],
        "message": (
            f"Smart Upload complete ({len(per_file_results)} service file(s)): "
            f"S604 Added={totals['s604_added']}, S605 Added={totals['s605_added']} (Updated={totals['s605_updated']}), "
            f"S702 PSF Cards={totals['s702_added']}, Duplicates={totals['skipped_dup']}, "
            f"PDI/Cancelled Ignored={totals['excluded_pdi_cancel']}, Synced Follow-ups={sync_res['matched_count']}."
            + fu_msg_note
            + (f" | Rejected: {', '.join(unmatched_files)}" if unmatched_files else "")
        ),
    })


def _parse_s409_date_iso(val, preferred_month=None):
    """Parse S409 AMC Excel date safely, correcting Excel DD-MM vs MM-DD swaps when day <= 12."""
    if val is None:
        return ""
    if isinstance(val, datetime):
        dt = val.date()
        if preferred_month and dt.month != preferred_month and dt.day == preferred_month and dt.month <= 12:
            try:
                return dt.replace(month=dt.day, day=dt.month).strftime("%Y-%m-%d")
            except Exception:
                pass
        return dt.strftime("%Y-%m-%d")
    s = str(val).strip()
    if not s or s.lower() in ("nan", "nat", "none"):
        return ""
    dt_obj = parse_date_obj(s)
    if not dt_obj:
        return ""
    if preferred_month and dt_obj.month != preferred_month and dt_obj.day == preferred_month and dt_obj.month <= 12:
        try:
            return dt_obj.replace(month=dt_obj.day, day=dt_obj.month).strftime("%Y-%m-%d")
        except Exception:
            pass
    return dt_obj.strftime("%Y-%m-%d")


def _process_s409_amc_df(conn, df, fname_raw, batch_id, now_dt_str):
    """Import S409 AMC Excel into amc_contracts, compute Master entitlements, and sync usage."""
    c_inv_no = _col_by_norms(df, "AMC_INVOICE_NO", "amc invoice no")
    c_inv_dt = _col_by_norms(df, "AMC_INVOICE_DATE", "amc invoice date")
    c_cust = _col_by_norms(df, "CUSTOMER_NAME", "customer name")
    c_addr = _col_by_norms(df, "CUST_ADDRESS", "customer address", "address")
    c_mob = _col_by_norms(df, "CONTACT_NO", "mobile", "phone")
    c_model = _col_by_norms(df, "MODEL_DESC", "model", "vehicle model")
    c_frame = _col_by_norms(df, "FRAME_NO", "frame no")
    c_desc = _col_by_norms(df, "AMC_DESCRIPTION", "amc description")
    c_basic = _col_by_norms(df, "BASIC_AMT", "basic amt")
    c_tax = _col_by_norms(df, "TAX_VALUE", "tax value")
    c_tot = _col_by_norms(df, "AMC_TOT_AMT", "amc tot amt", "total amt")
    c_sold = _col_by_norms(df, "SOLD_IN", "sold in")
    c_vfrom = _col_by_norms(df, "VALID_FROM", "valid from")
    c_vtill = _col_by_norms(df, "VALID_TILL", "valid till")
    c_st = _col_by_norms(df, "AMC_STATUS", "amc status")
    c_av = _col_by_norms(df, "NO_OF_SERVICE_AVAILED", "no of service availed")
    c_w_app = _col_by_norms(df, "NO_OF_WASH_FREE_APPLICABLE")
    c_w_av = _col_by_norms(df, "NO_OF_WASH_FREE_AVAILED")
    c_pd_app = _col_by_norms(df, "NO_OF_PICKUP_DROP_APPLICABLE")
    c_pd_av = _col_by_norms(df, "NO_OF_PICKUP_DROP_AVAILED")
    c_emp = _col_by_norms(df, "empName", "emp name", "advisor", "service advisor")

    pref_month = None
    if c_inv_dt:
        text_months = []
        for v in df[c_inv_dt].dropna().tolist():
            if isinstance(v, str) and "-" in v:
                d_tmp = parse_date_obj(v)
                if d_tmp and d_tmp.day > 12:
                    text_months.append(d_tmp.month)
        if text_months:
            pref_month = max(set(text_months), key=text_months.count)

    sale_by_frame = {}
    for svr in conn.execute("SELECT frame_no, sale_date FROM service_vehicles WHERE TRIM(COALESCE(sale_date,'')) != ''").fetchall():
        fk = clean_vehicle_id(svr["frame_no"]).upper()
        sd = format_date_iso(parse_date_obj(svr["sale_date"]))
        if fk and sd and fk not in sale_by_frame:
            sale_by_frame[fk] = sd
    for cr in conn.execute("SELECT frame_no, sale_date FROM customers WHERE TRIM(COALESCE(sale_date,'')) != ''").fetchall():
        fk = clean_vehicle_id(cr["frame_no"]).upper()
        sd = format_date_iso(parse_date_obj(cr["sale_date"]))
        if fk and sd and fk not in sale_by_frame:
            sale_by_frame[fk] = sd

    def _fnum(v):
        try:
            s = str(v or "").strip()
            return float(s) if s and s.lower() != "nan" else 0.0
        except Exception:
            return 0.0

    def _inum(v):
        try:
            return int(float(v)) if v is not None and str(v).strip().lower() not in ("", "nan") else 0
        except Exception:
            return 0

    from db import get_dealer_branding
    _s409_brand = get_dealer_branding(conn)
    _s409_eff = [str(b.get("name") or "").strip() for b in (_s409_brand.get("effective_branches") or []) if isinstance(b, dict) and b.get("name")]
    _s409_default_br = _s409_eff[0] if _s409_eff else "Rathinam Nagar"
    _s409_has_branches = bool(_s409_brand.get("has_branches"))
    _today_iso_409 = datetime.now().strftime("%Y-%m-%d")

    upserted = 0
    skipped = 0
    touched_frames = set()
    for _, row in df.iterrows():
        inv_no = str(row.get(c_inv_no) or "").strip().split(".")[0] if c_inv_no else ""
        frame_no = clean_vehicle_id(row.get(c_frame) or "").upper() if c_frame else ""
        if not inv_no or not frame_no:
            skipped += 1
            continue
        inv_dt = _parse_s409_date_iso(row.get(c_inv_dt), preferred_month=pref_month) if c_inv_dt else ""
        v_from = _parse_s409_date_iso(row.get(c_vfrom), preferred_month=pref_month) if c_vfrom else inv_dt
        v_till = _parse_s409_date_iso(row.get(c_vtill), preferred_month=pref_month) if c_vtill else ""
        adv_nm = " ".join(str(row.get(c_emp) or "").strip().split()) if c_emp else ""
        if adv_nm.lower() == "nan":
            adv_nm = ""
        br = ""
        if adv_nm:
            br = resolve_staff_branch(conn, "advisor", adv_nm, inv_dt, fallback_branch="")
        if not br and _s409_has_branches and inv_no.isdigit():
            inv_num = int(inv_no)
            if inv_num < 1000:
                br = "Palanichettipatti"
        br = normalize_branch_label(br) or _s409_default_br

        model_desc = str(row.get(c_model) or "").strip() if c_model else ""
        sale_dt = sale_by_frame.get(frame_no, "")
        ent_info = resolve_amc_entitled_services(conn, model_desc, sale_dt, inv_dt or v_from)
        dms_av = _inum(row.get(c_av)) if c_av else 0
        ent_cnt = int(ent_info["entitled_services"])
        _st_409 = str(row.get(c_st) or "Open").strip().lower() if c_st else "open"
        _is_exp_409 = bool((v_till and v_till < _today_iso_409) or any(tok in _st_409 for tok in ("expir", "cancel", "clos")))
        rem_cnt = 0 if _is_exp_409 else max(0, ent_cnt - dms_av)
        mob_clean = str(row.get(c_mob) or "").strip().split(".")[0] if c_mob else ""
        if mob_clean.lower() == "nan":
            mob_clean = ""

        conn.execute(
            """
            INSERT INTO amc_contracts (
                frame_no, amc_invoice_no, amc_invoice_date, customer_name, cust_address, contact_no,
                model_desc, model_rule, amc_description, basic_amt, tax_value, amc_tot_amt, sold_in,
                valid_from, valid_till, amc_status, branch, advisor_name, sale_date,
                cutoff_months, entitled_services, dms_availed, paid_availed_since_amc, remaining_services,
                wash_applicable, wash_availed, pd_applicable, pd_availed, batch_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(frame_no, amc_invoice_no) DO UPDATE SET
                amc_invoice_date = excluded.amc_invoice_date,
                customer_name = excluded.customer_name,
                contact_no = excluded.contact_no,
                model_desc = excluded.model_desc,
                model_rule = excluded.model_rule,
                amc_description = excluded.amc_description,
                basic_amt = excluded.basic_amt,
                tax_value = excluded.tax_value,
                amc_tot_amt = excluded.amc_tot_amt,
                valid_from = excluded.valid_from,
                valid_till = excluded.valid_till,
                amc_status = excluded.amc_status,
                branch = excluded.branch,
                advisor_name = excluded.advisor_name,
                sale_date = COALESCE(NULLIF(excluded.sale_date, ''), amc_contracts.sale_date),
                cutoff_months = excluded.cutoff_months,
                entitled_services = excluded.entitled_services,
                dms_availed = excluded.dms_availed,
                wash_applicable = excluded.wash_applicable,
                wash_availed = excluded.wash_availed,
                pd_applicable = excluded.pd_applicable,
                pd_availed = excluded.pd_availed,
                batch_id = excluded.batch_id,
                updated_at = excluded.updated_at
            """,
            (
                frame_no, inv_no, inv_dt,
                str(row.get(c_cust) or "").strip() if c_cust else "",
                str(row.get(c_addr) or "").strip() if c_addr else "",
                mob_clean, model_desc, ent_info["model_rule"],
                str(row.get(c_desc) or "").strip() if c_desc else "",
                _fnum(row.get(c_basic)) if c_basic else 0.0,
                _fnum(row.get(c_tax)) if c_tax else 0.0,
                _fnum(row.get(c_tot)) if c_tot else 0.0,
                str(row.get(c_sold) or "").strip() if c_sold else "",
                v_from, v_till,
                str(row.get(c_st) or "Open").strip() if c_st else "Open",
                br, adv_nm, sale_dt,
                int(ent_info["cutoff_months"]), ent_cnt, dms_av, dms_av, rem_cnt,
                _inum(row.get(c_w_app)) if c_w_app else 0,
                _inum(row.get(c_w_av)) if c_w_av else 0,
                _inum(row.get(c_pd_app)) if c_pd_app else 0,
                _inum(row.get(c_pd_av)) if c_pd_av else 0,
                batch_id, now_dt_str, now_dt_str,
            ),
        )
        touched_frames.add(frame_no)
        upserted += 1

    sync_res = refresh_amc_usage_and_sync_customers(conn, target_frames=touched_frames)
    rebal_cnt = _rebalance_not_started_amc_cces(conn)
    return {"total": len(df), "upserted": upserted, "skipped": skipped, "customers_synced": sync_res.get("updated_customers", 0), "amc_rebalanced": rebal_cnt}


def _rebalance_not_started_amc_cces(conn):
    """
    Silently rebalance Not-Started AMC-available (amc_pending > 0) customers evenly across
    their branch's eligible CCEs without writing any transfer notes or activity logs.
    Already-started follow-up cards are untouched.
    """
    cce_list = _load_cce_list(conn)
    if not cce_list:
        return 0
    rows = conn.execute(
        """
        SELECT id, branch, service_type, amc_pending, cce_name,
               current_status, contacted_status, f1_date, f1_status, f2_actual, f2_status, f3_actual, f3_status,
               cb1_actual, cb1_status, cb2_actual, cb2_status, cb3_actual, cb3_status,
               appointment_date, appointment_through, resched_1_date, resched_2_date, reentry_due_date
        FROM customers
        WHERE LOWER(TRIM(COALESCE(current_status, ''))) IN ('', 'pending', 'not started', 'follow-up not started')
          AND TRIM(COALESCE(amc_pending, '')) NOT IN ('', '0')
        ORDER BY id ASC
        """
    ).fetchall()
    rr_counters = {}
    upd_params = []
    for cr in rows:
        try:
            if int(float(cr["amc_pending"] or 0)) <= 0:
                continue
        except Exception:
            continue
        if has_followup_started(cr):
            continue
        br = normalize_branch_label(cr["branch"] or "") or "Rathinam Nagar"
        serv_cat = get_service_category(cr["service_type"] or "Paid Service")
        key = (br, serv_cat)
        idx = rr_counters.get(key, 0)
        new_cce, new_mob = _pick_cce_for_type(cce_list, serv_cat, idx, branch=br)
        rr_counters[key] = idx + 1
        if new_cce and new_cce.strip().lower() != str(cr["cce_name"] or "").strip().lower():
            upd_params.append((new_cce, new_mob, cr["id"]))
    if upd_params:
        conn.executemany("UPDATE customers SET cce_name = ?, cce_mobile = ? WHERE id = ?", upd_params)
    return len(upd_params)


@upload_bp.route("/api/upload_smart", methods=["POST"])
def upload_smart():
    _lk = _check_uploader_audit_lock()
    if _lk:
        return _lk
    files = request.files.getlist("files[]")
    if not files or files[0].filename == "":
        files = request.files.getlist("file")
    if not files or files[0].filename == "":
        return jsonify({"status": "error", "message": "No files uploaded!"}), 400
    try:
        return _process_smart_service_files(files)
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@upload_bp.route("/api/upload_smart/status/<job_id>", methods=["GET"])
def upload_smart_job_status(job_id):
    from yamaha_upload import get_yamaha_upload_job_status
    return get_yamaha_upload_job_status(job_id)


@upload_bp.route("/api/upload_smart/chunk", methods=["POST"])
def upload_smart_chunk():
    from yamaha_upload import handle_upload_smart_chunk
    try:
        return handle_upload_smart_chunk()
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@upload_bp.route("/api/yamaha/import_delivery_batch", methods=["POST"])
def api_yamaha_import_delivery_batch():
    from yamaha_upload import import_yamaha_delivery_batch
    data = request.get_json(silent=True) or {}
    try:
        return import_yamaha_delivery_batch(data.get("items") or [])
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@upload_bp.route("/api/upload_service_vehicles", methods=["POST"])
def upload_service_vehicles():
    _lk = _check_uploader_audit_lock()
    if _lk:
        return _lk
    files = request.files.getlist("files[]")
    if not files or files[0].filename == "":
        files = request.files.getlist("file")

    if not files or files[0].filename == "":
        return jsonify({"status": "error", "message": "No Service Vehicle files uploaded!"}), 400

    try:
        return _process_smart_service_files(files)
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@upload_bp.route("/api/followup/reschedule_untouched", methods=["POST"])
def api_reschedule_untouched():
    try:
        with db_session() as conn:
            res = sync_v301_ad_cleanup_and_own_pull(conn)
        return jsonify({
            "status": "success",
            **res,
            "message": (
                f"Sync complete: Own 0-Service Pulled={res['own_pulled']}, "
                f"AD Restricted Removed={res['ad_removed']}, "
                f"Untouched Rescheduled={res['rescheduled_count']}."
            ),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@upload_bp.route("/api/sync_service_done", methods=["POST"])
def api_sync_service_done():
    try:
        res = sync_service_vehicles_to_followup()
        with db_session() as pd_conn:
            pd_extra = sync_pickup_drop_from_service_vehicles(pd_conn)
        if isinstance(res, dict) and not res.get("pd_sync"):
            res["pd_sync"] = pd_extra
        return jsonify({
            "status": "success",
            "matched_count": res["matched_count"],
            "checked_count": res["checked_count"],
            "message": f"Service Done Checkup complete! Checked {res['checked_count']} service vehicle entry(ies) and updated {res['matched_count']} Follow-up record(s) (±{SERVICE_WINDOW_DAYS} days).",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


def _query_rejected_records(batch_id_param="", sheet_type="", limit=200):
    where_parts = []
    params = []
    bids = [b.strip() for b in str(batch_id_param or "").split(",") if b.strip()]
    if bids:
        ph = ",".join("?" for _ in bids)
        where_parts.append(f"batch_id IN ({ph})")
        params.extend(bids)
    if sheet_type:
        where_parts.append("UPPER(sheet_type) = ?")
        params.append(str(sheet_type).strip().upper())
    where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
    with db_session() as conn:
        tot_row = conn.execute(f"SELECT COUNT(*) AS cnt FROM upload_rejected_records {where_sql}", params).fetchone()
        total = int(tot_row["cnt"] or 0) if tot_row else 0
        lim_sql = f"LIMIT {int(limit)}" if limit and int(limit) > 0 else ""
        rows = conn.execute(
            f"""
            SELECT id, batch_id, sheet_type, source_file, reg_no, frame_no, customer_name, jc_no, jc_date, reason, created_at
            FROM upload_rejected_records
            {where_sql}
            ORDER BY id DESC
            {lim_sql}
            """,
            params,
        ).fetchall()
    return total, [dict(r) for r in rows]


@upload_bp.route("/api/upload/rejected_records", methods=["GET"])
def api_get_rejected_records():
    try:
        batch_id_param = request.args.get("batch_id", "").strip()
        sheet_type = request.args.get("sheet_type", "").strip()
        limit = request.args.get("limit", default=200, type=int) or 200
        total, records = _query_rejected_records(batch_id_param, sheet_type, limit=limit)
        return jsonify({"status": "success", "total": total, "records": records})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@upload_bp.route("/api/upload/rejected_records/export", methods=["GET"])
def api_export_rejected_records():
    try:
        batch_id_param = request.args.get("batch_id", "").strip()
        sheet_type = request.args.get("sheet_type", "").strip()
        _, records = _query_rejected_records(batch_id_param, sheet_type, limit=0)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "Batch ID", "Sheet Type", "Source File", "Regn No", "Frame No",
            "Customer Name", "JC No", "JC Date", "Reject / Skip Reason", "Logged At",
        ])
        for r in records:
            writer.writerow([
                r["batch_id"], r["sheet_type"], r["source_file"], r["reg_no"], r["frame_no"],
                r["customer_name"], r["jc_no"], r["jc_date"], r["reason"], r["created_at"],
            ])
        csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
        return Response(
            csv_bytes,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=rejected_upload_records.csv"},
        )
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
