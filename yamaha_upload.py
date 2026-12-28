"""Isolated Yamaha (Yasotha Motors) Smart Upload parsers & DB sync."""

import json
import os
import re
import threading
import uuid
import zipfile
from datetime import datetime

import openpyxl
import pandas as pd
from flask import jsonify

from db import (
    clean_vehicle_id,
    db_session,
    get_active_dealer_code,
    get_yamaha_service_due,
    init_db,
    clean_mobile_str as normalize_mobile_number,
    parse_date_obj,
    resolve_yamaha_bay_branch,
    resolve_yamaha_model_name,
)


def _to_iso_date(val):
    dt = parse_date_obj(val)
    return dt.strftime("%Y-%m-%d") if dt else ""


def _extract_datetime_or_date(raw_val):
    """Return (iso_date, display_dt_str) keeping HH:MM only if time is present in raw_val."""
    s = str(raw_val or "").strip()
    if not s or s.lower() in ("nan", "nat", "none", "null"):
        return "", ""
    iso_d = _to_iso_date(s)
    if not iso_d:
        return "", ""
    m_time = re.search(r"\b(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)\b", s, flags=re.IGNORECASE)
    if m_time:
        t_part = m_time.group(1).strip()
        if t_part not in ("00:00", "00:00:00"):
            return iso_d, f"{iso_d} {t_part}"
    return iso_d, iso_d


def _safe_float(val):
    try:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return 0.0
        s = str(val).replace(",", "").strip()
        if not s or s.lower() in ("nan", "none", "null"):
            return 0.0
        return round(float(s), 2)
    except Exception:
        return 0.0


def _canon_staff_upper(val):
    s = " ".join(str(val or "").strip().split())
    if not s or s.lower() in ("nan", "none", "null"):
        return ""
    return s.upper()


def _detect_yamaha_file(fpath):
    """Return (file_type, info_dict) or (None, {'error': reason})."""
    try:
        xl = pd.ExcelFile(fpath)
    except Exception as e:
        return None, {"error": f"Unable to read Excel file: {e}"}

    sheets = [str(s).strip() for s in xl.sheet_names]
    sheets_low = {s.lower(): s for s in sheets}

    # Cross-brand guard: reject TVS DMS files
    try:
        df_peek = pd.read_excel(fpath, sheet_name=sheets[0], nrows=12, header=None, dtype=str)
        flat_txt = " | ".join(
            str(v).strip().lower()
            for row in df_peek.values.tolist()
            for v in row
            if pd.notna(v) and str(v).strip()
        )
        if any(k in flat_txt for k in ("tvs motor", "s604", "s605", "s408", "s702", "s904", "v301", "job card no & date", "frame no.")):
            if "yasotha" not in flat_txt and "yamaha" not in flat_txt and "jc/14840" not in flat_txt:
                return None, {"error": "TVS DMS file cannot be uploaded to a Yamaha dealership!"}
    except Exception:
        pass

    if "invoices" in sheets_low and "customer details" in sheets_low:
        return "YMH_SALE_2026", {"sheets_low": sheets_low}

    df0 = pd.read_excel(fpath, sheet_name=sheets[0], nrows=5, dtype=str)
    cols_low = {str(c).strip().lower(): str(c) for c in df0.columns}

    if "invoice no" in cols_low and "job card no" in cols_low and "item type" in cols_low and "mechanic name" in cols_low:
        return "YMH_DELIVERY_DETAILS", {"sheet": sheets[0]}

    if "job card no" in cols_low and "mechanic name" in cols_low and "supervisor name" in cols_low and "job card status" in cols_low:
        return "YMH_JCR117", {"sheet": sheets[0]}

    if "job card no" in cols_low and "job card date" in cols_low and "supervisor name" in cols_low and "status" in cols_low:
        return "YMH_JC_REPORT", {"sheet": sheets[0]}

    if "amc no" in cols_low and "amc expiry date" in cols_low and "chassis no" in cols_low:
        return "YMH_AMC", {"sheet": sheets[0]}

    if "invoice no" in cols_low and "first customer rating" in cols_low and "whatsapp mobile number" in cols_low:
        return "YMH_NPS", {"sheet": sheets[0]}

    if "chassis no" in cols_low and "retail from" in cols_low and "retail to" in cols_low:
        return "YMH_SALE_2024_2025", {"sheet": sheets[0], "has_header": True}

    # Check headerless 2025 RTR24 sales file (30 cols, col 0 starts with ME1, col 5 in Main/YBC)
    if len(df0.columns) >= 27:
        first_col = str(df0.columns[0] or "").strip().upper()
        col5_val = str(df0.columns[5] or "").strip() if len(df0.columns) > 5 else ""
        if first_col.startswith("ME1") or col5_val in ("Main", "YBC"):
            return "YMH_SALE_2024_2025", {"sheet": sheets[0], "has_header": False}

    return None, {"error": "Unrecognized Yamaha Excel format!"}


def _ensure_yamaha_staff(conn, advisor_names, tech_names, branch="Theni"):
    """Auto-insert missing Yamaha Supervisors (as Advisors) and Mechanics (as Technicians)."""
    existing_adv = {
        str(r["name"] or "").strip().upper()
        for r in conn.execute("SELECT name FROM advisors").fetchall()
        if str(r["name"] or "").strip()
    }
    for adv in sorted(advisor_names):
        if adv and adv not in existing_adv:
            conn.execute(
                "INSERT INTO advisors (name, branch, mobile, official_mobile, login_id, password, status) VALUES (?, ?, '', '', ?, '', 'Active')",
                (adv, branch, adv),
            )
            existing_adv.add(adv)

    existing_tech = {
        str(r["name"] or "").strip().upper()
        for r in conn.execute("SELECT name FROM technicians").fetchall()
        if str(r["name"] or "").strip()
    }
    for tech in sorted(tech_names):
        if tech and tech not in existing_tech:
            conn.execute(
                "INSERT INTO technicians (name, branch, mobile, login_id, password, status) VALUES (?, ?, '', ?, '', 'Active')",
                (tech, branch, tech),
            )
            existing_tech.add(tech)


def _upsert_yamaha_sales_records(conn, records, subdealer_records=None):
    """Upsert direct showroom sales into vehicle_sales & customers; sync sub-dealer sale dates only for service-visited bikes."""
    added_vs = 0
    added_cust = 0
    updated_cust = 0

    existing_vs = {
        clean_vehicle_id(r["frame_no"]).upper(): r["id"]
        for r in conn.execute("SELECT id, frame_no FROM vehicle_sales WHERE TRIM(COALESCE(frame_no, '')) != ''").fetchall()
    }
    existing_cust = {}
    for r in conn.execute("SELECT id, reg_no, frame_no, sale_date, mobile_1 FROM customers").fetchall():
        fn = clean_vehicle_id(r["frame_no"]).upper()
        rn = clean_vehicle_id(r["reg_no"]).upper()
        if fn:
            existing_cust[fn] = dict(r)
        if rn:
            existing_cust[rn] = dict(r)

    for rec in records:
        fn = clean_vehicle_id(rec["frame_no"]).upper()
        rn = clean_vehicle_id(rec.get("reg_no") or "").upper()
        if not fn:
            continue
        sale_dt = rec.get("sale_date") or ""
        model = rec.get("model") or ""
        cname = rec.get("customer_name") or ""
        mob = rec.get("mobile") or ""
        inv_no = rec.get("invoice_no") or ""
        br = rec.get("branch") or "Theni"

        if fn not in existing_vs:
            conn.execute(
                """
                INSERT INTO vehicle_sales (frame_no, model_family, customer_name, phone, mobile, invoice_date, invoice_no)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (fn, model, cname, mob, mob, sale_dt, inv_no),
            )
            existing_vs[fn] = 1
            added_vs += 1

        cust = existing_cust.get(fn) or (existing_cust.get(rn) if rn else None)
        if cust:
            sets, params = [], []
            if sale_dt and not str(cust.get("sale_date") or "").strip():
                sets.append("sale_date = ?")
                params.append(sale_dt)
            if mob and not str(cust.get("mobile_1") or "").strip():
                sets.append("mobile_1 = ?")
                params.append(mob)
            if sets:
                params.append(cust["id"])
                conn.execute(f"UPDATE customers SET {', '.join(sets)} WHERE id = ?", params)
                updated_cust += 1
        else:
            srv_lbl, due_iso = get_yamaha_service_due(sale_dt, model_name=model)
            conn.execute(
                """
                INSERT INTO customers (
                    reg_no, frame_no, model, customer_name, mobile_1,
                    branch, sale_date, service_type, service_due_date, current_status, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Follow-up Not Started', 'YMH_SALE')
                """,
                (rn, fn, model, cname, mob, br, sale_dt, srv_lbl, due_iso),
            )
            added_cust += 1

    # Sync sale_date/model ONLY for sub-dealer bikes that actually visited Yasotha Motors for service
    sub_synced = 0
    for srec in (subdealer_records or []):
        fn = clean_vehicle_id(srec["frame_no"]).upper()
        if not fn:
            continue
        cust = existing_cust.get(fn)
        if cust and srec.get("sale_date") and not str(cust.get("sale_date") or "").strip():
            conn.execute(
                "UPDATE customers SET sale_date = ?, model = COALESCE(NULLIF(model, ''), ?) WHERE id = ?",
                (srec["sale_date"], srec.get("model") or "", cust["id"]),
            )
            sub_synced += 1

    return {"sales_added": added_vs, "customers_added": added_cust, "customers_updated": updated_cust, "subdealer_service_synced": sub_synced}


def _import_yamaha_sale_2026(conn, fpath, info):
    sh_map = info["sheets_low"]
    df_inv = pd.read_excel(fpath, sheet_name=sh_map["invoices"], dtype=str)
    df_cust = pd.read_excel(fpath, sheet_name=sh_map["customer details"], dtype=str)

    cust_by_inv = {}
    for _, cr in df_cust.iterrows():
        ino = str(cr.get("Invoice Number") or "").strip()
        if not ino:
            continue
        mob = normalize_mobile_number(cr.get("Mobile Number") or cr.get("Telephone Number") or "")
        cust_by_inv[ino] = {
            "mobile": mob,
            "name": str(cr.get("Customer Name") or "").strip(),
        }

    records = []
    for _, r in df_inv.iterrows():
        ino = str(r.get("Invoice Number") or "").strip()
        net_nm = str(r.get("Network Name") or "").strip().upper()
        if not ino or (net_nm and "YASOTHA" not in net_nm):
            continue
        fn = clean_vehicle_id(r.get("Chassis Number") or "").upper()
        if not fn:
            continue
        cinfo = cust_by_inv.get(ino, {})
        sale_dt = _to_iso_date(r.get("Retail Date") or r.get("Invoice Date") or "")
        model = resolve_yamaha_model_name(r.get("Model Code"), r.get("Model Name"))
        records.append({
            "frame_no": fn,
            "reg_no": "",
            "model": model,
            "customer_name": str(r.get("Customer Name") or cinfo.get("name") or "").strip(),
            "mobile": cinfo.get("mobile") or "",
            "sale_date": sale_dt,
            "invoice_no": ino,
            "branch": "Theni",
        })
    return _upsert_yamaha_sales_records(conn, records)


def _import_yamaha_sale_2024_2025(conn, fpath, info):
    if info.get("has_header"):
        df = pd.read_excel(fpath, sheet_name=info["sheet"], dtype=str)
    else:
        df = pd.read_excel(fpath, sheet_name=info["sheet"], header=None, dtype=str)
        col_names = [
            "Chassis No", "Actual Engine No", "Model", "Color", "Retail Date", "Retail From", "Retail To",
            "Institution Name", "Institution City", "Customer ID", "Customer Name", "Gender", "Inv. No", "Inv. Date",
            "DOB", "Age", "DOM", "Address 1", "Address 2", "Address 3", "City", "Mobile No", "STD Code",
            "Telephone No", "Email Address", "Registration No", "Owner Manual No", "Protection Plus Applied",
            "Protection Plus Number", "Institution Type",
        ]
        df.columns = col_names[: len(df.columns)]

    direct_records = []
    subdealer_records = []
    for _, r in df.iterrows():
        fn = clean_vehicle_id(r.get("Chassis No") or "").upper()
        if not fn:
            continue
        rf = str(r.get("Retail From") or "").strip().lower()
        rt = str(r.get("Retail To") or "").strip().lower()
        sale_dt = _to_iso_date(r.get("Retail Date") or r.get("Inv. Date") or "")
        model = resolve_yamaha_model_name(r.get("Model"), "")
        rec = {
            "frame_no": fn,
            "reg_no": clean_vehicle_id(r.get("Registration No") or "").upper(),
            "model": model,
            "customer_name": str(r.get("Customer Name") or "").strip(),
            "mobile": normalize_mobile_number(r.get("Mobile No") or r.get("Telephone No") or ""),
            "sale_date": sale_dt,
            "invoice_no": str(r.get("Inv. No") or "").strip(),
            "branch": "Theni",
        }
        if rf == "main" and rt in ("customer", "test ride", ""):
            direct_records.append(rec)
        else:
            subdealer_records.append(rec)
    return _upsert_yamaha_sales_records(conn, direct_records, subdealer_records=subdealer_records)


def _import_yamaha_jc_report(conn, fpath, info):
    df = pd.read_excel(fpath, sheet_name=info["sheet"], dtype=str)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    existing_sv = {
        str(r["dedup_key"]): dict(r)
        for r in conn.execute("SELECT id, dedup_key, delivery_date, technician_name, jc_status FROM service_vehicles WHERE dedup_key LIKE 'YMH_JC:%'").fetchall()
    }
    adv_set = set()
    ins_rows, upd_rows = [], []
    cust_updates = {}

    for _, r in df.iterrows():
        jc_no = str(r.get("Job Card No") or "").strip()
        if not jc_no:
            continue
        jc_iso = _to_iso_date(r.get("Job Card Date") or "")
        jc_time = str(r.get("Job Card Time") or "").strip()
        in_time = f"{jc_iso} {jc_time}".strip() if (jc_iso and jc_time and jc_time.lower() != "nan") else jc_iso

        raw_status = str(r.get("Status") or "").strip().lower()
        srv_type = str(r.get("Service Type") or "").strip()
        srv_no = str(r.get("Service No") or "").strip()
        is_pdi = 1 if ("pdi" in raw_status or srv_type.lower() == "pdi") else 0

        if "cancel" in raw_status:
            jc_status, has_604, has_605, del_iso = "Cancelled", 1, 0, ""
        elif "invoice" in raw_status or "closed" in raw_status:
            jc_status, has_604, has_605, del_iso = "Closed", 1, 1, jc_iso
        else:
            jc_status, has_604, has_605, del_iso = "Open", 1, 0, ""

        adv = _canon_staff_upper(r.get("Supervisor Name") or r.get("Service Advisor Name"))
        if adv:
            adv_set.add(adv)

        reg_no = clean_vehicle_id(r.get("Registration No") or "").upper()
        frame_no = clean_vehicle_id(r.get("Chassis No") or "").upper()
        model = resolve_yamaha_model_name(r.get("Model Code"), r.get("Model Name"))
        cname = str(r.get("Customer Name") or "").strip()
        mob = normalize_mobile_number(r.get("Customer Mobile No.") or "")
        km = str(r.get("Meter Reading") or "").replace(".0", "").strip()
        if km.lower() == "nan":
            km = ""

        dkey = f"YMH_JC:{jc_no}"
        prev = existing_sv.get(dkey)
        if prev:
            # Preserve richer delivery_date from Delivery Details if already present
            eff_del = prev.get("delivery_date") or del_iso
            upd_rows.append((
                reg_no, frame_no, model, cname, mob, mob, "Theni", "Theni",
                jc_no, jc_iso, jc_iso, in_time, eff_del, adv, srv_type, km,
                jc_status, is_pdi, has_604, max(has_605, 1 if eff_del else 0), prev["id"],
            ))
        else:
            ins_rows.append((
                now_str, reg_no, frame_no, model, cname, mob, mob, "Theni", "Theni",
                jc_no, jc_iso, jc_iso, in_time, del_iso, adv, srv_type, km,
                jc_status, is_pdi, has_604, has_605, "YMH_JC", dkey,
            ))

        if jc_status == "Closed" and not is_pdi and (frame_no or reg_no):
            vk = frame_no or reg_no
            prev_c = cust_updates.get(vk)
            if not prev_c or jc_iso >= prev_c["jc_iso"]:
                cust_updates[vk] = {
                    "reg_no": reg_no, "frame_no": frame_no, "model": model,
                    "customer_name": cname, "mobile": mob, "jc_iso": jc_iso,
                    "srv_type": srv_type, "srv_no": srv_no, "adv": adv,
                }

    if upd_rows:
        conn.executemany(
            """
            UPDATE service_vehicles
            SET reg_no=?, frame_no=?, model=?, customer_name=?, mobile=?, mobile_1=?,
                branch=?, resolved_branch=?, jc_no=?, job_card_date=?, inflow_date=?,
                veh_in_time=?, delivery_date=?, advisor_name=?, service_type=?, km=?,
                jc_status=?, is_pdi=?, has_s604=?, has_s605=?
            WHERE id=?
            """,
            upd_rows,
        )
    if ins_rows:
        conn.executemany(
            """
            INSERT INTO service_vehicles (
                uploaded_at, reg_no, frame_no, model, customer_name, mobile, mobile_1,
                branch, resolved_branch, jc_no, job_card_date, inflow_date, veh_in_time,
                delivery_date, advisor_name, service_type, km, jc_status, is_pdi,
                has_s604, has_s605, sheet_type, source, dedup_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'YMH_JC', ?, ?)
            """,
            [r[:-2] + (r[-2], r[-1]) for r in ins_rows],
        )

    _ensure_yamaha_staff(conn, adv_set, set())

    # Sync latest closed visit to customers table with Yamaha 4-FS + 120d PS rules
    cust_map = {}
    for cr in conn.execute("SELECT id, reg_no, frame_no, sale_date, actual_service_date, mobile_1 FROM customers").fetchall():
        fn = clean_vehicle_id(cr["frame_no"]).upper()
        rn = clean_vehicle_id(cr["reg_no"]).upper()
        if fn:
            cust_map[fn] = dict(cr)
        if rn:
            cust_map[rn] = dict(cr)

    for vk, info_c in cust_updates.items():
        c = cust_map.get(info_c["frame_no"]) or cust_map.get(info_c["reg_no"])
        if c:
            nxt_lbl, nxt_due = get_yamaha_service_due(c.get("sale_date") or "", info_c["jc_iso"], info_c["srv_no"], model_name=info_c["model"])
            if not str(c.get("actual_service_date") or "") or info_c["jc_iso"] >= str(c.get("actual_service_date") or ""):
                conn.execute(
                    """
                    UPDATE customers
                    SET reg_no = COALESCE(NULLIF(?, ''), reg_no),
                        mobile_1 = COALESCE(NULLIF(mobile_1, ''), ?),
                        last_service_date = ?,
                        last_service_type = ?,
                        actual_service_date = ?,
                        service_type = ?,
                        service_due_date = ?
                    WHERE id = ?
                    """,
                    (info_c["reg_no"], info_c["mobile"], info_c["jc_iso"], info_c["srv_type"], info_c["jc_iso"], nxt_lbl, nxt_due, c["id"]),
                )
        else:
            nxt_lbl, nxt_due = get_yamaha_service_due("", info_c["jc_iso"], info_c["srv_no"], model_name=info_c["model"])
            conn.execute(
                """
                INSERT INTO customers (
                    reg_no, frame_no, model, customer_name, mobile_1,
                    branch, last_service_date, last_service_type, actual_service_date,
                    service_type, service_due_date, current_status, source
                ) VALUES (?, ?, ?, ?, ?, 'Theni', ?, ?, ?, ?, ?, 'Service Done Without Follow-up', 'YMH_JC')
                """,
                (
                    info_c["reg_no"], info_c["frame_no"], info_c["model"], info_c["customer_name"],
                    info_c["mobile"], info_c["jc_iso"], info_c["srv_type"], info_c["jc_iso"], nxt_lbl, nxt_due,
                ),
            )

    return {"jc_inserted": len(ins_rows), "jc_updated": len(upd_rows), "customers_synced": len(cust_updates)}


def _import_yamaha_jcr117(conn, fpath, info):
    """Import Yamaha JCR117 Allocation + Closing Report (equivalent to TVS S904 + S605 summary)."""
    df = pd.read_excel(fpath, sheet_name=info["sheet"], dtype=str)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    existing_sv = {
        str(r["dedup_key"]): dict(r)
        for r in conn.execute(
            "SELECT id, dedup_key, delivery_date, jc_closed_time, spares_taxable, spares_net, labour_taxable, labour_net, bill_items_json FROM service_vehicles WHERE dedup_key LIKE 'YMH_JC:%'"
        ).fetchall()
    }
    adv_set, tech_set = set(), set()
    ins_rows, upd_rows = [], []
    cust_updates = {}

    for _, r in df.iterrows():
        jc_no = str(r.get("Job Card No") or "").strip()
        if not jc_no or jc_no.lower() == "nan":
            continue
        jc_iso = _to_iso_date(r.get("Job Card Date") or "")
        jc_time = str(r.get("Job Card Time") or "").strip()
        in_time = f"{jc_iso} {jc_time}".strip() if (jc_iso and jc_time and jc_time.lower() != "nan") else jc_iso

        raw_status = str(r.get("Job Card Status") or "").strip().lower()
        srv_type = str(r.get("Service Type") or "").strip()
        srv_no = str(r.get("Service No") or "").strip()
        is_pdi = 1 if ("pdi" in raw_status or srv_type.lower() == "pdi") else 0

        inv_no = str(r.get("Job Card Invoice No") or "").strip()
        if inv_no.lower() == "nan":
            inv_no = ""
        cls_iso = _to_iso_date(r.get("Job Card Invoice/ Closing Date") or "")
        cls_time = str(r.get("Job Card Invoice/ Closing Time") or "").strip()
        cls_dt_disp = f"{cls_iso} {cls_time}".strip() if (cls_iso and cls_time and cls_time.lower() != "nan") else cls_iso

        if "cancel" in raw_status:
            jc_status, has_604, has_605, del_iso = "Cancelled", 1, 0, ""
        elif "invoice" in raw_status or "closed" in raw_status:
            jc_status, has_604, has_605, del_iso = "Closed", 1, 1, (cls_iso or jc_iso)
        else:
            jc_status, has_604, has_605, del_iso = "Open", 1, 0, ""

        adv = _canon_staff_upper(r.get("Supervisor Name") or r.get("Service Advisor Name"))
        tech = _canon_staff_upper(r.get("Mechanic Name"))
        bay = str(r.get("Service Bay") or "").strip().upper()
        if bay in ("NAN", "NONE", "NULL"):
            bay = ""
        br = resolve_yamaha_bay_branch(conn, bay, del_iso or jc_iso, fallback_branch="Theni")
        if adv:
            adv_set.add(adv)
        if tech:
            tech_set.add(tech)

        reg_no = clean_vehicle_id(r.get("Registration No") or "").upper()
        frame_no = clean_vehicle_id(r.get("Chassis No") or "").upper()
        model = resolve_yamaha_model_name(r.get("Model Code"), r.get("Model Name"))
        cname = str(r.get("Customer Name") or "").strip()
        mob = normalize_mobile_number(r.get("Customer Mobile No.") or "")
        km = str(r.get("Meter Reading") or "").replace(".0", "").strip()
        if km.lower() == "nan":
            km = ""

        sp_net = _safe_float(r.get("Total Items Amount"))
        lb_net = _safe_float(r.get("Total Service Amount"))
        tot_bill = _safe_float(r.get("Invoice Value")) or round(sp_net + lb_net, 2)

        dkey = f"YMH_JC:{jc_no}"
        prev = existing_sv.get(dkey)
        if prev:
            eff_del = del_iso or prev.get("delivery_date") or ""
            eff_cls = cls_dt_disp or prev.get("jc_closed_time") or eff_del
            eff_sp_net = sp_net if sp_net > 0 else float(prev.get("spares_net") or 0)
            eff_lb_net = lb_net if lb_net > 0 else float(prev.get("labour_net") or 0)
            eff_tot = tot_bill if tot_bill > 0 else round(eff_sp_net + eff_lb_net, 2)
            upd_rows.append((
                reg_no, frame_no, model, cname, mob, mob, br, br, bay,
                jc_no, jc_iso, jc_iso, in_time, eff_del, eff_cls, eff_cls,
                inv_no, eff_del, adv, tech, srv_type, km,
                jc_status, is_pdi, has_604, max(has_605, 1 if eff_del else 0),
                eff_sp_net, eff_lb_net, eff_sp_net, eff_lb_net, eff_tot, prev["id"],
            ))
        else:
            ins_rows.append((
                now_str, reg_no, frame_no, model, cname, mob, mob, br, br, bay,
                jc_no, jc_iso, jc_iso, in_time, del_iso, cls_dt_disp, cls_dt_disp,
                inv_no, del_iso, adv, tech, srv_type, km,
                jc_status, is_pdi, has_604, has_605,
                sp_net, lb_net, sp_net, lb_net, tot_bill, "YMH_JCR117", dkey,
            ))

        if jc_status == "Closed" and not is_pdi and (frame_no or reg_no):
            vk = frame_no or reg_no
            prev_c = cust_updates.get(vk)
            if not prev_c or del_iso >= prev_c["jc_iso"]:
                cust_updates[vk] = {
                    "reg_no": reg_no, "frame_no": frame_no, "model": model,
                    "customer_name": cname, "mobile": mob, "jc_iso": del_iso or jc_iso,
                    "srv_type": srv_type, "srv_no": srv_no,
                }

    if upd_rows:
        conn.executemany(
            """
            UPDATE service_vehicles
            SET reg_no=?, frame_no=?, model=?, customer_name=?, mobile=?, mobile_1=?,
                branch=?, resolved_branch=?, service_bay=COALESCE(NULLIF(?, ''), service_bay),
                jc_no=?, job_card_date=?, inflow_date=?, veh_in_time=?,
                delivery_date=?, jc_closed_time=?, veh_out_time=?,
                invoice_no=COALESCE(NULLIF(?, ''), invoice_no),
                invoice_date=COALESCE(NULLIF(?, ''), invoice_date),
                advisor_name=COALESCE(NULLIF(?, ''), advisor_name),
                technician_name=COALESCE(NULLIF(?, ''), technician_name),
                service_type=?, km=COALESCE(NULLIF(?, ''), km),
                jc_status=?, is_pdi=?, has_s604=?, has_s605=?, has_s904=1,
                spares_net=?, labour_net=?, invoiced_parts=?, invoiced_labour=?, total_bill=?
            WHERE id=?
            """,
            upd_rows,
        )
    if ins_rows:
        conn.executemany(
            """
            INSERT INTO service_vehicles (
                uploaded_at, reg_no, frame_no, model, customer_name, mobile, mobile_1,
                branch, resolved_branch, service_bay, jc_no, job_card_date, inflow_date,
                veh_in_time, delivery_date, jc_closed_time, veh_out_time,
                invoice_no, invoice_date, advisor_name, technician_name, service_type, km,
                jc_status, is_pdi, has_s604, has_s605, has_s904,
                spares_net, labour_net, invoiced_parts, invoiced_labour, total_bill,
                sheet_type, source, dedup_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, 'YMH_JCR117', ?, ?)
            """,
            ins_rows,
        )

    _ensure_yamaha_staff(conn, adv_set, tech_set)

    cust_map = {}
    for cr in conn.execute("SELECT id, reg_no, frame_no, sale_date, actual_service_date, mobile_1 FROM customers").fetchall():
        fn = clean_vehicle_id(cr["frame_no"]).upper()
        rn = clean_vehicle_id(cr["reg_no"]).upper()
        if fn:
            cust_map[fn] = dict(cr)
        if rn:
            cust_map[rn] = dict(cr)

    for info_c in cust_updates.values():
        c = cust_map.get(info_c["frame_no"]) or cust_map.get(info_c["reg_no"])
        if c:
            nxt_lbl, nxt_due = get_yamaha_service_due(c.get("sale_date") or "", info_c["jc_iso"], info_c["srv_no"], model_name=info_c["model"])
            if not str(c.get("actual_service_date") or "") or info_c["jc_iso"] >= str(c.get("actual_service_date") or ""):
                conn.execute(
                    """
                    UPDATE customers
                    SET reg_no = COALESCE(NULLIF(?, ''), reg_no),
                        mobile_1 = COALESCE(NULLIF(mobile_1, ''), ?),
                        last_service_date = ?, last_service_type = ?, actual_service_date = ?,
                        service_type = ?, service_due_date = ?
                    WHERE id = ?
                    """,
                    (info_c["reg_no"], info_c["mobile"], info_c["jc_iso"], info_c["srv_type"], info_c["jc_iso"], nxt_lbl, nxt_due, c["id"]),
                )
        else:
            nxt_lbl, nxt_due = get_yamaha_service_due("", info_c["jc_iso"], info_c["srv_no"], model_name=info_c["model"])
            conn.execute(
                """
                INSERT INTO customers (
                    reg_no, frame_no, model, customer_name, mobile_1,
                    branch, last_service_date, last_service_type, actual_service_date,
                    service_type, service_due_date, current_status, source
                ) VALUES (?, ?, ?, ?, ?, 'Theni', ?, ?, ?, ?, ?, 'Service Done Without Follow-up', 'YMH_JCR117')
                """,
                (
                    info_c["reg_no"], info_c["frame_no"], info_c["model"], info_c["customer_name"],
                    info_c["mobile"], info_c["jc_iso"], info_c["srv_type"], info_c["jc_iso"], nxt_lbl, nxt_due,
                ),
            )

    return {
        "jcr117_inserted": len(ins_rows),
        "jcr117_updated": len(upd_rows),
        "advisors_synced": len(adv_set),
        "mechanics_synced": len(tech_set),
        "customers_synced": len(cust_updates),
    }


def _import_yamaha_delivery_details(conn, fpath, info):
    """Stream-parse large Yamaha Delivery Details Excel (read_only=True) & batch-write 1 row per JC."""
    wb = openpyxl.load_workbook(fpath, read_only=True, data_only=True)
    ws = wb[info["sheet"]] if info.get("sheet") in wb.sheetnames else wb.active
    rows_iter = ws.iter_rows(values_only=True)
    header_row = next(rows_iter, None)
    if not header_row:
        wb.close()
        return {"delivery_updated": 0, "delivery_inserted": 0, "mechanics_synced": 0}

    col_idx = {str(h).strip(): idx for idx, h in enumerate(header_row) if h is not None}
    def _g(row, col_name):
        idx = col_idx.get(col_name)
        return row[idx] if idx is not None and idx < len(row) else None

    grouped = {}
    for row in rows_iter:
        jc_s = str(_g(row, "Job Card No") or "").strip()
        if not jc_s:
            continue
        g = grouped.get(jc_s)
        if g is None:
            g = {
                "inv_no": str(_g(row, "Invoice No") or "").strip(),
                "inv_dt": _g(row, "Invoice Date"),
                "jc_dt": _g(row, "Job Card Date"),
                "adv": _canon_staff_upper(_g(row, "Supervisor Name")),
                "tech": _canon_staff_upper(_g(row, "Mechanic Name")),
                "bay": str(_g(row, "Service Bay") or "").strip().upper(),
                "reg_no": clean_vehicle_id(_g(row, "Registration No") or "").upper(),
                "frame_no": clean_vehicle_id(_g(row, "Chassis No") or "").upper(),
                "model_code": _g(row, "Model Code"),
                "model_name": _g(row, "Model Name"),
                "cname": str(_g(row, "Customer Name") or "").strip(),
                "mob": normalize_mobile_number(_g(row, "Party Mobile No") or ""),
                "srv_type": str(_g(row, "Service Type") or "").strip(),
                "km": str(_g(row, "Meter Reading") or "").replace(".0", "").strip(),
                "sp_tax": 0.0, "sp_net": 0.0, "lb_tax": 0.0, "lb_net": 0.0,
                "spares": [], "labour": [],
            }
            grouped[jc_s] = g
        itype = str(_g(row, "Item Type") or "").strip().upper()
        pname = str(_g(row, "Product Name") or _g(row, "Description") or "").strip()
        qty = _safe_float(_g(row, "Qty") or 1)
        tax_amt = _safe_float(_g(row, "Taxable Amt"))
        net_amt = _safe_float(_g(row, "Net Amt"))
        iss = str(_g(row, "Issue Type") or "").strip()
        entry = {"n": pname, "q": qty, "t": tax_amt, "g": net_amt, "i": iss}
        if itype == "ITEMS":
            g["sp_tax"] += tax_amt
            g["sp_net"] += net_amt
            g["spares"].append(entry)
        else:
            g["lb_tax"] += tax_amt
            g["lb_net"] += net_amt
            g["labour"].append(entry)
    wb.close()

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    existing_sv = {
        str(r["dedup_key"]): r["id"]
        for r in conn.execute("SELECT id, dedup_key FROM service_vehicles WHERE dedup_key LIKE 'YMH_JC:%'").fetchall()
    }
    adv_set, tech_set = set(), set()
    upd_rows, ins_rows = [], []

    for jc_s, g in grouped.items():
        inv_no = g["inv_no"]
        del_iso, del_dt_disp = _extract_datetime_or_date(g["inv_dt"])
        jc_iso = _to_iso_date(g["jc_dt"])
        adv = g["adv"]
        tech = g["tech"]
        bay = "" if g["bay"] in ("NAN", "NONE", "NULL") else g["bay"]
        br = resolve_yamaha_bay_branch(conn, bay, del_iso or jc_iso, fallback_branch="Theni")
        if adv:
            adv_set.add(adv)
        if tech:
            tech_set.add(tech)

        sp_tax, sp_net = round(g["sp_tax"], 2), round(g["sp_net"], 2)
        lb_tax, lb_net = round(g["lb_tax"], 2), round(g["lb_net"], 2)
        tot_bill = round(sp_net + lb_net, 2)
        bill_json = json.dumps({"spares": g["spares"], "labour": g["labour"]}, separators=(",", ":"))
        dkey = f"YMH_JC:{jc_s}"
        sv_id = existing_sv.get(dkey)
        if sv_id:
            upd_rows.append((
                del_iso, del_dt_disp, del_dt_disp, inv_no, del_iso, bay, br, br,
                adv or "", tech or "", sp_tax, sp_net, lb_tax, lb_net, sp_net, lb_net, tot_bill, bill_json, sv_id,
            ))
        else:
            model = resolve_yamaha_model_name(g["model_code"], g["model_name"])
            ins_rows.append((
                now_str, g["reg_no"], g["frame_no"], model, g["cname"], g["mob"], g["mob"], br, br, bay,
                jc_s, jc_iso, jc_iso, del_iso, del_dt_disp, del_dt_disp, inv_no, del_iso,
                adv, tech, g["srv_type"], g["km"], "Closed", 1, 1,
                sp_tax, sp_net, lb_tax, lb_net, sp_net, lb_net, tot_bill, bill_json, "YMH_DELIVERY", dkey,
            ))

    upd_sql = """
        UPDATE service_vehicles
        SET delivery_date = COALESCE(NULLIF(?, ''), delivery_date),
            jc_closed_time = ?,
            veh_out_time = ?,
            invoice_no = ?,
            invoice_date = ?,
            service_bay = COALESCE(NULLIF(?, ''), service_bay),
            branch = ?,
            resolved_branch = ?,
            advisor_name = COALESCE(NULLIF(?, ''), advisor_name),
            technician_name = COALESCE(NULLIF(?, ''), technician_name),
            jc_status = 'Closed',
            has_s605 = 1,
            spares_taxable = ?,
            spares_net = ?,
            labour_taxable = ?,
            labour_net = ?,
            invoiced_parts = ?,
            invoiced_labour = ?,
            total_bill = ?,
            bill_items_json = ?
        WHERE id = ?
    """
    ins_sql = """
        INSERT INTO service_vehicles (
            uploaded_at, reg_no, frame_no, model, customer_name, mobile, mobile_1,
            branch, resolved_branch, service_bay, jc_no, job_card_date, inflow_date, delivery_date,
            jc_closed_time, veh_out_time, invoice_no, invoice_date, advisor_name,
            technician_name, service_type, km, jc_status, has_s604, has_s605,
            spares_taxable, spares_net, labour_taxable, labour_net,
            invoiced_parts, invoiced_labour, total_bill, bill_items_json,
            sheet_type, source, dedup_key
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'YMH_JC', ?, ?)
    """
    for i in range(0, len(upd_rows), 500):
        conn.executemany(upd_sql, upd_rows[i:i + 500])
    for i in range(0, len(ins_rows), 500):
        conn.executemany(ins_sql, ins_rows[i:i + 500])

    _ensure_yamaha_staff(conn, adv_set, tech_set)
    return {"delivery_updated": len(upd_rows), "delivery_inserted": len(ins_rows), "mechanics_synced": len(tech_set)}


def _import_yamaha_amc(conn, fpath, info):
    df = pd.read_excel(fpath, sheet_name=info["sheet"], dtype=str)
    cust_by_frame = {
        clean_vehicle_id(r["frame_no"]).upper(): r["id"]
        for r in conn.execute("SELECT id, frame_no FROM customers WHERE TRIM(COALESCE(frame_no, '')) != ''").fetchall()
    }
    updated = 0
    for _, r in df.iterrows():
        fn = clean_vehicle_id(r.get("Chassis No") or "").upper()
        if not fn or fn not in cust_by_frame:
            continue
        sale_iso = _to_iso_date(r.get("AMC Sale Date") or r.get("AMC Validity From Date") or "")
        exp_iso = _to_iso_date(r.get("AMC Expiry Date") or "")
        mob = normalize_mobile_number(r.get("Owner Mobile No.") or "")
        conn.execute(
            """
            UPDATE customers
            SET amc_joining_date = COALESCE(NULLIF(?, ''), amc_joining_date),
                amc_valid_till = ?,
                amc_pending = '1',
                mobile_1 = COALESCE(NULLIF(mobile_1, ''), ?)
            WHERE id = ?
            """,
            (sale_iso, exp_iso, mob, cust_by_frame[fn]),
        )
        updated += 1
    return {"amc_updated": updated}


def _import_yamaha_nps(conn, fpath, info):
    df = pd.read_excel(fpath, sheet_name=info["sheet"], dtype=str)
    sv_by_inv = {
        str(r["invoice_no"]).strip().upper(): r["id"]
        for r in conn.execute("SELECT id, invoice_no FROM service_vehicles WHERE TRIM(COALESCE(invoice_no, '')) != ''").fetchall()
    }
    updated = 0
    for _, r in df.iterrows():
        ino = str(r.get("Invoice No") or "").strip().upper()
        sv_id = sv_by_inv.get(ino)
        if not sv_id:
            continue
        rating = str(r.get("Revised Customer Rating") or r.get("First Customer Rating") or "").strip()
        if rating.lower() in ("nan", "none"):
            rating = ""
        psf_dt = _to_iso_date(r.get("Latest Customer Response Time") or r.get("Invoice Date") or "")
        rem = str(r.get("Customer Remarks") or r.get("Dealer Followup Remarks") or "").strip()
        if rem.lower() in ("nan", "none"):
            rem = ""
        st = "Completed" if rating else str(r.get("Status") or "").strip()
        conn.execute(
            "UPDATE service_vehicles SET psf_rating = ?, psf_status = ?, psf_date = ?, psf_remarks = ? WHERE id = ?",
            (rating, st, psf_dt, rem, sv_id),
        )
        updated += 1
    return {"nps_updated": updated}


_YMH_UPLOAD_JOBS = {}
_YMH_JOBS_LOCK = threading.Lock()


def _expand_zip_paths(saved_items):
    """Extract .xlsx/.xls files if any uploaded file is a .zip archive."""
    out = []
    for fname_raw, fpath in saved_items:
        if fname_raw.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(fpath, "r") as zf:
                    for zinfo in zf.infolist():
                        if zinfo.is_dir():
                            continue
                        zname = os.path.basename(zinfo.filename)
                        if zname.lower().endswith((".xlsx", ".xls")):
                            ext_path = f"{fpath}__{uuid.uuid4().hex[:6]}_{zname}"
                            with zf.open(zinfo) as src, open(ext_path, "wb") as dst:
                                dst.write(src.read())
                            out.append((zname, ext_path))
            finally:
                try:
                    os.remove(fpath)
                except Exception:
                    pass
        else:
            out.append((fname_raw, fpath))
    return out


def _run_yamaha_files_sync(saved_items, dealer_code, job_id=None):
    from flask import g
    g.active_dealer_code = dealer_code
    per_file_results = []
    file_errors = []
    expanded = _expand_zip_paths(saved_items)
    for idx, (fname_raw, fpath) in enumerate(expanded, 1):
        if job_id:
            with _YMH_JOBS_LOCK:
                if job_id in _YMH_UPLOAD_JOBS:
                    _YMH_UPLOAD_JOBS[job_id]["progress"] = f"Processing {fname_raw} ({idx}/{len(expanded)})..."
        try:
            ftype, info = _detect_yamaha_file(fpath)
            if not ftype:
                file_errors.append(f"{fname_raw}: {info.get('error', 'Unrecognized format')}")
                continue

            with db_session() as conn:
                if ftype == "YMH_SALE_2026":
                    stats = _import_yamaha_sale_2026(conn, fpath, info)
                elif ftype == "YMH_SALE_2024_2025":
                    stats = _import_yamaha_sale_2024_2025(conn, fpath, info)
                elif ftype == "YMH_JC_REPORT":
                    stats = _import_yamaha_jc_report(conn, fpath, info)
                elif ftype == "YMH_JCR117":
                    stats = _import_yamaha_jcr117(conn, fpath, info)
                elif ftype == "YMH_DELIVERY_DETAILS":
                    stats = _import_yamaha_delivery_details(conn, fpath, info)
                elif ftype == "YMH_AMC":
                    stats = _import_yamaha_amc(conn, fpath, info)
                elif ftype == "YMH_NPS":
                    stats = _import_yamaha_nps(conn, fpath, info)
                else:
                    stats = {}

            per_file_results.append({"file": fname_raw, "type": ftype, "stats": stats})
        except Exception as e:
            file_errors.append(f"{fname_raw}: {e}")
        finally:
            try:
                if os.path.exists(fpath):
                    os.remove(fpath)
            except Exception:
                pass
    return per_file_results, file_errors


def get_yamaha_upload_job_status(job_id):
    with _YMH_JOBS_LOCK:
        job = dict(_YMH_UPLOAD_JOBS.get(job_id) or {})
    if not job:
        return jsonify({"status": "error", "message": "Upload job not found!"}), 404
    return jsonify(job)


def import_yamaha_delivery_batch(items):
    """Stateless batch importer for pre-grouped Yamaha Delivery Details JCs (Vercel 4.5MB safe)."""
    from db import is_yamaha_dealer
    init_db()
    if not is_yamaha_dealer():
        return jsonify({"status": "error", "message": "Yamaha Delivery batch is only for Yamaha dealerships!"}), 400
    if not isinstance(items, list) or not items:
        return jsonify({"status": "success", "delivery_updated": 0, "delivery_inserted": 0, "mechanics_synced": 0})

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as conn:
        dkeys = [f"YMH_JC:{str(it.get('jc_no') or '').strip()}" for it in items if str(it.get("jc_no") or "").strip()]
        existing_sv = {}
        for i in range(0, len(dkeys), 400):
            chunk_k = dkeys[i:i + 400]
            ph = ",".join("?" for _ in chunk_k)
            for r in conn.execute(f"SELECT id, dedup_key FROM service_vehicles WHERE dedup_key IN ({ph})", chunk_k).fetchall():
                existing_sv[str(r["dedup_key"])] = r["id"]

        adv_set, tech_set = set(), set()
        upd_rows, ins_rows = [], []

        for g in items:
            jc_s = str(g.get("jc_no") or "").strip()
            if not jc_s:
                continue
            inv_no = str(g.get("inv_no") or "").strip()
            del_iso, del_dt_disp = _extract_datetime_or_date(g.get("inv_dt"))
            jc_iso = _to_iso_date(g.get("jc_dt"))
            adv = _canon_staff_upper(g.get("adv"))
            tech = _canon_staff_upper(g.get("tech"))
            bay = str(g.get("bay") or "").strip().upper()
            if bay in ("NAN", "NONE", "NULL"):
                bay = ""
            br = resolve_yamaha_bay_branch(conn, bay, del_iso or jc_iso, fallback_branch="Theni")
            if adv:
                adv_set.add(adv)
            if tech:
                tech_set.add(tech)

            sp_tax = round(_safe_float(g.get("sp_tax")), 2)
            sp_net = round(_safe_float(g.get("sp_net")), 2)
            lb_tax = round(_safe_float(g.get("lb_tax")), 2)
            lb_net = round(_safe_float(g.get("lb_net")), 2)
            tot_bill = round(sp_net + lb_net, 2)
            bill_json = json.dumps(
                {"spares": g.get("spares") or [], "labour": g.get("labour") or []},
                separators=(",", ":"),
            )
            dkey = f"YMH_JC:{jc_s}"
            sv_id = existing_sv.get(dkey)
            if sv_id:
                upd_rows.append((
                    del_iso, del_dt_disp, del_dt_disp, inv_no, del_iso, bay, br, br,
                    adv or "", tech or "", sp_tax, sp_net, lb_tax, lb_net, sp_net, lb_net, tot_bill, bill_json, sv_id,
                ))
            else:
                reg_no = clean_vehicle_id(g.get("reg_no") or "").upper()
                frame_no = clean_vehicle_id(g.get("frame_no") or "").upper()
                model = resolve_yamaha_model_name(g.get("model_code"), g.get("model_name"))
                cname = str(g.get("cname") or "").strip()
                mob = normalize_mobile_number(g.get("mob") or "")
                srv_type = str(g.get("srv_type") or "").strip()
                km = str(g.get("km") or "").replace(".0", "").strip()
                ins_rows.append((
                    now_str, reg_no, frame_no, model, cname, mob, mob, br, br, bay,
                    jc_s, jc_iso, jc_iso, del_iso, del_dt_disp, del_dt_disp, inv_no, del_iso,
                    adv, tech, srv_type, km, "Closed", 1, 1,
                    sp_tax, sp_net, lb_tax, lb_net, sp_net, lb_net, tot_bill, bill_json, "YMH_DELIVERY", dkey,
                ))

        if upd_rows:
            conn.executemany(
                """
                UPDATE service_vehicles
                SET delivery_date = COALESCE(NULLIF(?, ''), delivery_date),
                    jc_closed_time = ?,
                    veh_out_time = ?,
                    invoice_no = ?,
                    invoice_date = ?,
                    service_bay = COALESCE(NULLIF(?, ''), service_bay),
                    branch = ?,
                    resolved_branch = ?,
                    advisor_name = COALESCE(NULLIF(?, ''), advisor_name),
                    technician_name = COALESCE(NULLIF(?, ''), technician_name),
                    jc_status = 'Closed',
                    has_s605 = 1,
                    spares_taxable = ?,
                    spares_net = ?,
                    labour_taxable = ?,
                    labour_net = ?,
                    invoiced_parts = ?,
                    invoiced_labour = ?,
                    total_bill = ?,
                    bill_items_json = ?
                WHERE id = ?
                """,
                upd_rows,
            )
        if ins_rows:
            conn.executemany(
                """
                INSERT INTO service_vehicles (
                    uploaded_at, reg_no, frame_no, model, customer_name, mobile, mobile_1,
                    branch, resolved_branch, service_bay, jc_no, job_card_date, inflow_date, delivery_date,
                    jc_closed_time, veh_out_time, invoice_no, invoice_date, advisor_name,
                    technician_name, service_type, km, jc_status, has_s604, has_s605,
                    spares_taxable, spares_net, labour_taxable, labour_net,
                    invoiced_parts, invoiced_labour, total_bill, bill_items_json,
                    sheet_type, source, dedup_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'YMH_JC', ?, ?)
                """,
                ins_rows,
            )
        _ensure_yamaha_staff(conn, adv_set, tech_set)
    return jsonify({
        "status": "success",
        "delivery_updated": len(upd_rows),
        "delivery_inserted": len(ins_rows),
        "mechanics_synced": len(tech_set),
    })


def _start_yamaha_bg_job(saved_items, dc):
    job_id = uuid.uuid4().hex[:12]
    with _YMH_JOBS_LOCK:
        _YMH_UPLOAD_JOBS[job_id] = {
            "status": "processing",
            "job_id": job_id,
            "progress": "Starting background import...",
        }

    def _bg_worker():
        from app import app
        with app.app_context():
            try:
                res_list, errs = _run_yamaha_files_sync(saved_items, dc, job_id=job_id)
                if not res_list and errs:
                    payload = {"status": "error", "message": "; ".join(errs), "errors": errs}
                else:
                    summary_parts = [f"{r['file']} ({r['type']}: {r['stats']})" for r in res_list]
                    msg = f"Yamaha Smart Upload ({dc}) completed: " + " | ".join(summary_parts)
                    if errs:
                        msg += " | Warnings: " + "; ".join(errs)
                    payload = {"status": "success", "message": msg, "results": res_list, "errors": errs}
            except Exception as exc:
                payload = {"status": "error", "message": str(exc)}
            with _YMH_JOBS_LOCK:
                _YMH_UPLOAD_JOBS[job_id] = payload

    threading.Thread(target=_bg_worker, daemon=True).start()
    return jsonify({
        "status": "processing",
        "job_id": job_id,
        "progress": "File uploaded! Processing in background...",
    }), 202


def handle_upload_smart_chunk():
    """Receive 4MB file chunks to bypass proxy HTTP 413 limits, then launch background import."""
    from flask import request
    from db import is_yamaha_dealer
    from upload import _unique_upload_path

    init_db()
    chunk_file = request.files.get("chunk")
    if not chunk_file:
        return jsonify({"status": "error", "message": "Missing chunk data"}), 400
    upload_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(request.form.get("upload_id") or ""))
    filename = os.path.basename(str(request.form.get("filename") or "upload.xlsx").strip())
    chunk_index = int(request.form.get("chunk_index") or 0)
    total_chunks = int(request.form.get("total_chunks") or 1)
    if not upload_id:
        return jsonify({"status": "error", "message": "Missing upload_id"}), 400

    base_tmp = _unique_upload_path(filename)
    tmp_dir = os.path.dirname(base_tmp)
    try:
        os.remove(base_tmp)
    except Exception:
        pass
    part_path = os.path.join(tmp_dir, f"chunk_{upload_id}.part")
    mode = "wb" if chunk_index == 0 else "ab"
    with open(part_path, mode) as out_f:
        out_f.write(chunk_file.read())

    if chunk_index < total_chunks - 1:
        return jsonify({"status": "chunk_ok", "chunk_index": chunk_index, "total_chunks": total_chunks})

    final_path = _unique_upload_path(filename)
    os.replace(part_path, final_path)

    if is_yamaha_dealer():
        return _start_yamaha_bg_job([(filename, final_path)], get_active_dealer_code())

    # Fallback if a TVS dealer ever uploads a >4MB file via chunking
    from werkzeug.datastructures import FileStorage
    with open(final_path, "rb") as fh:
        fs = FileStorage(stream=fh, filename=filename)
        from upload import _process_smart_service_files
        resp = _process_smart_service_files([fs])
    try:
        os.remove(final_path)
    except Exception:
        pass
    return resp


def process_yamaha_smart_files(files):
    """Process Yamaha DMS Excel/ZIP files (async background job for >3 MB files to avoid HTTP timeouts)."""
    init_db()
    from upload import _unique_upload_path

    dc = get_active_dealer_code()
    saved_items = []
    total_bytes = 0
    for f in files:
        fname_raw = f.filename
        fpath = _unique_upload_path(fname_raw)
        f.save(fpath)
        try:
            total_bytes += os.path.getsize(fpath)
        except Exception:
            pass
        saved_items.append((fname_raw, fpath))

    if total_bytes > 3 * 1024 * 1024:
        job_id = uuid.uuid4().hex[:12]
        with _YMH_JOBS_LOCK:
            _YMH_UPLOAD_JOBS[job_id] = {
                "status": "processing",
                "job_id": job_id,
                "progress": "Starting background import...",
            }

        def _bg_worker():
            from app import app
            with app.app_context():
                try:
                    res_list, errs = _run_yamaha_files_sync(saved_items, dc, job_id=job_id)
                    if not res_list and errs:
                        payload = {"status": "error", "message": "; ".join(errs), "errors": errs}
                    else:
                        summary_parts = [f"{r['file']} ({r['type']}: {r['stats']})" for r in res_list]
                        msg = f"Yamaha Smart Upload ({dc}) completed: " + " | ".join(summary_parts)
                        if errs:
                            msg += " | Warnings: " + "; ".join(errs)
                        payload = {"status": "success", "message": msg, "results": res_list, "errors": errs}
                except Exception as exc:
                    payload = {"status": "error", "message": str(exc)}
                with _YMH_JOBS_LOCK:
                    _YMH_UPLOAD_JOBS[job_id] = payload

        threading.Thread(target=_bg_worker, daemon=True).start()
        return jsonify({
            "status": "processing",
            "job_id": job_id,
            "progress": "File uploaded! Processing in background...",
        }), 202

    per_file_results, file_errors = _run_yamaha_files_sync(saved_items, dc)
    if not per_file_results and file_errors:
        return jsonify({"status": "error", "message": "; ".join(file_errors), "errors": file_errors}), 400

    summary_parts = [f"{r['file']} ({r['type']}: {r['stats']})" for r in per_file_results]
    msg = f"Yamaha Smart Upload ({dc}) completed: " + " | ".join(summary_parts)
    if file_errors:
        msg += " | Warnings: " + "; ".join(file_errors)
    return jsonify({"status": "success", "message": msg, "results": per_file_results, "errors": file_errors})
