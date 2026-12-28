from datetime import datetime

import pandas as pd
from flask import Blueprint, jsonify

from db import db_session, get_service_category, init_db, log_sync_event, normalize_branch_label, pick_matching_cces

allocation_bp = Blueprint("allocation_bp", __name__)

CLOSED_OR_DONE_TOKENS = (
    "service done",
    "service done without appointment",
    "service done without follow-up",
    "service skipped",
    "blacklisted",
    "vehicle sold",
    "dropped",
    "cancel",
)


def _is_started_or_closed(row):
    """Return True if follow-up has already started or the customer record is closed."""
    status_fields = (
        row["current_status"],
        row["f1_status"],
        row["f2_status"],
        row["f3_status"],
        row["contacted_status"],
        row["cb1_status"],
        row["cb2_status"],
        row["cb3_status"],
        row["appointment_date"],
        row["blacklist_status"],
    )
    for raw_val in status_fields:
        s = str(raw_val or "").strip().lower()
        if not s or s in {"nan", "0", "none", "n/a", "follow-up not started"}:
            continue
        if any(tok in s for tok in CLOSED_OR_DONE_TOKENS):
            return True
        return True
    return False


@allocation_bp.route("/api/allocate_cce", methods=["POST"])
def allocate_cce_data():
    try:
        init_db()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        with db_session() as conn:
            cce_rows = conn.execute(
                "SELECT name, branch, followup_type, COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS eff_mob FROM cces WHERE COALESCE(is_left, 0) = 0 ORDER BY id ASC"
            ).fetchall()
            cce_list = [
                {
                    "name": str(r["name"] or "").strip(),
                    "branch": normalize_branch_label(r["branch"] or ""),
                    "type": str(r["followup_type"] or "").strip(),
                    "mobile": str(r["eff_mob"] or "").strip(),
                }
                for r in cce_rows
                if str(r["name"] or "").strip()
            ]
            if not cce_list:
                return jsonify({"status": "error", "message": "No valid CCE names found in CCE Master!"}), 400

            cust_rows = conn.execute(
                """
                SELECT id, branch, service_type, sale_date, amc_pending, current_status,
                       f1_status, f2_status, f3_status, contacted_status,
                       cb1_status, cb2_status, cb3_status, appointment_date, blacklist_status
                FROM customers
                ORDER BY id ASC
                """
            ).fetchall()

            if not cust_rows:
                return jsonify({"status": "success", "message": "No customer records found to allocate."})

            rows_to_allocate = []
            for r in cust_rows:
                if _is_started_or_closed(r):
                    continue
                serv_type = str(r["service_type"] or "").strip() or "Paid Service"
                serv_cat = get_service_category(serv_type)
                amc_pend_raw = str(r["amc_pending"] or "0").strip()
                try:
                    amc_pend_num = int(float(amc_pend_raw)) if amc_pend_raw else 0
                except ValueError:
                    amc_pend_num = 0
                rows_to_allocate.append({
                    "id": r["id"],
                    "branch": normalize_branch_label(r["branch"] or ""),
                    "service_type": serv_type,
                    "service_category": serv_cat,
                    "sale_date": str(r["sale_date"] or "").strip(),
                    "amc_pending": amc_pend_num,
                })

            if not rows_to_allocate:
                return jsonify({
                    "status": "success",
                    "message": "All customer records have already started or completed/closed. No records to re-allocate.",
                })

            df_alloc = pd.DataFrame(rows_to_allocate)
            df_alloc = df_alloc.sort_values(
                by=["service_category", "service_type", "amc_pending", "id"],
                ascending=[True, True, False, True],
                na_position="last",
            )

            updates = []
            category_counts = {"Free Service": 0, "Paid Service": 0}
            for (cust_br, serv_cat), group in df_alloc.groupby(["branch", "service_category"], sort=False):
                matching_cces = pick_matching_cces(cce_list, serv_cat, branch=cust_br)
                if not matching_cces and not cust_br:
                    matching_cces = pick_matching_cces(cce_list, serv_cat)
                if not matching_cces:
                    continue
                num_cces = len(matching_cces)
                for i, (_, item) in enumerate(group.iterrows()):
                    chosen = matching_cces[i % num_cces]
                    updates.append((chosen["name"], chosen["mobile"], now_str, int(item["id"])))
                    category_counts[serv_cat] = category_counts.get(serv_cat, 0) + 1

            conn.executemany(
                "UPDATE customers SET cce_name = ?, cce_mobile = ?, updated_at = ? WHERE id = ?",
                updates,
            )

            log_sync_event(
                conn,
                action_type="allocate_cce",
                summary=(
                    f"Re-allocated {len(updates)} unstarted customer records "
                    f"(Free Service: {category_counts['Free Service']}, Paid Service: {category_counts['Paid Service']})"
                ),
                details={"allocated_count": len(updates), "category_counts": category_counts},
            )

        return jsonify({
            "status": "success",
            "allocated_count": len(updates),
            "category_counts": category_counts,
            "message": (
                f"Successfully re-allocated {len(updates)} unstarted record(s)! "
                f"(Free Service: {category_counts['Free Service']}, Paid Service: {category_counts['Paid Service']})"
            ),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@allocation_bp.route("/api/allocation/summary", methods=["GET"])
def get_allocation_summary():
    """Return per-CCE Free Service vs Paid Service allocation verification summary."""
    try:
        init_db()
        with db_session() as conn:
            cce_rows = conn.execute(
                "SELECT name, followup_type, mobile, branch FROM cces ORDER BY id ASC"
            ).fetchall()
            stats_by_cce = {}
            cce_type_map = {}
            for r in cce_rows:
                nm = str(r["name"] or "").strip()
                if not nm:
                    continue
                ft = str(r["followup_type"] or "Paid Service").strip() or "Paid Service"
                cce_type_map[nm.lower()] = ft
                stats_by_cce[nm] = {
                    "name": nm,
                    "followup_type": ft,
                    "mobile": str(r["mobile"] or "").strip(),
                    "branch": str(r["branch"] or "").strip(),
                    "free_unstarted": 0,
                    "paid_unstarted": 0,
                    "free_active_or_done": 0,
                    "paid_active_or_done": 0,
                    "total_assigned": 0,
                    "misallocated": 0,
                }

            cust_rows = conn.execute(
                """
                SELECT service_type, cce_name, current_status, f1_status, f2_status, f3_status,
                       contacted_status, cb1_status, cb2_status, cb3_status, appointment_date, blacklist_status
                FROM customers
                """
            ).fetchall()

            totals = {
                "total_customers": len(cust_rows),
                "unstarted_free": 0,
                "unstarted_paid": 0,
                "started_or_done": 0,
                "unassigned": 0,
                "misallocated_count": 0,
                "foreign_cce_count": 0,
                "foreign_cce_rows": 0,
            }

            known_cce_keys = set(cce_type_map.keys())
            foreign_cce_names = set()
            for cr in cust_rows:
                cce_nm = str(cr["cce_name"] or "").strip()
                serv_cat = get_service_category(cr["service_type"])
                is_started = _is_started_or_closed(cr)

                if not cce_nm:
                    totals["unassigned"] += 1
                    continue

                if cce_nm.lower() not in known_cce_keys:
                    totals["foreign_cce_rows"] += 1
                    foreign_cce_names.add(cce_nm)

                if cce_nm not in stats_by_cce:
                    stats_by_cce[cce_nm] = {
                        "name": cce_nm,
                        "followup_type": cce_type_map.get(cce_nm.lower(), "Unknown"),
                        "is_foreign": cce_nm.lower() not in known_cce_keys,
                        "mobile": "",
                        "branch": "",
                        "free_unstarted": 0,
                        "paid_unstarted": 0,
                        "free_active_or_done": 0,
                        "paid_active_or_done": 0,
                        "total_assigned": 0,
                        "misallocated": 0,
                    }

                rec = stats_by_cce[cce_nm]
                rec["total_assigned"] += 1
                if is_started:
                    totals["started_or_done"] += 1
                    if serv_cat == "Free Service":
                        rec["free_active_or_done"] += 1
                    else:
                        rec["paid_active_or_done"] += 1
                else:
                    if serv_cat == "Free Service":
                        rec["free_unstarted"] += 1
                        totals["unstarted_free"] += 1
                        if "paid" in rec["followup_type"].lower() and "free" not in rec["followup_type"].lower() and "both" not in rec["followup_type"].lower() and "all" not in rec["followup_type"].lower():
                            rec["misallocated"] += 1
                            totals["misallocated_count"] += 1
                    else:
                        rec["paid_unstarted"] += 1
                        totals["unstarted_paid"] += 1
                        if "free" in rec["followup_type"].lower() and "paid" not in rec["followup_type"].lower() and "both" not in rec["followup_type"].lower() and "all" not in rec["followup_type"].lower():
                            rec["misallocated"] += 1
                            totals["misallocated_count"] += 1

        totals["foreign_cce_count"] = len(foreign_cce_names)
        return jsonify({
            "status": "success",
            "totals": totals,
            "foreign_cce_names": sorted(foreign_cce_names),
            "cce_breakdown": list(stats_by_cce.values()),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@allocation_bp.route("/api/allocation/fix_unknown_cces", methods=["POST"])
def fix_unknown_cross_dealer_cces():
    """Clear or reassign customers in the active dealership pointing to Unknown / other-dealer CCE names."""
    try:
        init_db()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with db_session() as conn:
            cce_rows = conn.execute(
                "SELECT name, branch, followup_type, COALESCE(NULLIF(TRIM(official_mobile), ''), mobile) AS eff_mob FROM cces WHERE COALESCE(is_left, 0) = 0 ORDER BY id ASC"
            ).fetchall()
            all_master_names = {
                str(r["name"] or "").strip().lower()
                for r in conn.execute("SELECT name FROM cces").fetchall()
                if str(r["name"] or "").strip()
            }
            active_cces = [
                {
                    "name": str(r["name"] or "").strip(),
                    "branch": normalize_branch_label(r["branch"] or ""),
                    "type": str(r["followup_type"] or "").strip(),
                    "mobile": str(r["eff_mob"] or "").strip(),
                }
                for r in cce_rows
                if str(r["name"] or "").strip()
            ]
            cust_rows = conn.execute(
                "SELECT id, branch, service_type, cce_name FROM customers WHERE TRIM(COALESCE(cce_name, '')) != ''"
            ).fetchall()
            reassigned = 0
            cleared = 0
            fixed_names = set()
            upd_params = []
            for idx, r in enumerate(cust_rows):
                cn = str(r["cce_name"] or "").strip()
                if cn.lower() in all_master_names:
                    continue
                fixed_names.add(cn)
                serv_cat = get_service_category(r["service_type"] or "Paid Service")
                # Only auto-reassign if THIS dealership actually has a matching active CCE for this exact category!
                matching = [
                    c for c in active_cces
                    if (
                        c["type"].strip().lower() in ("all", "both", "all service", "all services")
                        or (serv_cat == "Free Service" and "free" in c["type"].lower() and "paid" not in c["type"].lower())
                        or (serv_cat == "Paid Service" and ("paid" in c["type"].lower() or not c["type"].strip()))
                    )
                ]
                if matching:
                    chosen = matching[idx % len(matching)]
                    upd_params.append((chosen["name"], chosen["mobile"], now_str, r["id"]))
                    reassigned += 1
                else:
                    upd_params.append(("", "", now_str, r["id"]))
                    cleared += 1
            if upd_params:
                conn.executemany(
                    "UPDATE customers SET cce_name = ?, cce_mobile = ?, updated_at = ? WHERE id = ?",
                    upd_params,
                )
                log_sync_event(
                    conn,
                    action_type="fix_unknown_cces",
                    summary=f"Fixed {len(upd_params)} Unknown/cross-dealer CCE row(s): reassigned={reassigned}, cleared={cleared}",
                    details={"fixed_names": sorted(fixed_names), "reassigned": reassigned, "cleared": cleared},
                )
        return jsonify({
            "status": "success",
            "fixed_total": len(upd_params),
            "reassigned": reassigned,
            "cleared": cleared,
            "fixed_names": sorted(fixed_names),
            "message": f"✅ {len(upd_params)} Unknown / Cross-dealer CCE வண்டிகள் சரிசெய்யப்பட்டன! (Reassigned: {reassigned}, Cleared/Unassigned: {cleared})",
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
