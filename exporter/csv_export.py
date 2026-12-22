"""UTF-8 BOM CSV exporter for Excel-compatible downloads across all views."""

from __future__ import annotations

import csv
from decimal import Decimal
import io
import re

from cleaner.aggregator import (
    build_cash_summary,
    build_monthly_summary,
    build_party_tallies,
    build_yearly_comparison,
    serialize_txn,
)
from cleaner.classifier import CleanedTransaction, get_category_labels, get_party_tally_groups

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_csv_cell(val):
    if isinstance(val, (int, float, Decimal)) or val is None:
        return val
    s = str(val)
    if s and s[0] in _CSV_FORMULA_PREFIXES:
        return "'" + s
    return s


def _safe_ascii_name(raw: str, fallback: str = "Party") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw or "")).strip("_")[:40]
    return cleaned or fallback


def _rows_to_csv_bytes(headers: list[str], rows: list[list]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([_sanitize_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow([_sanitize_csv_cell(c) for c in row])
    return buf.getvalue().encode("utf-8-sig")


def export_csv_dataset(
    dataset: str,
    filtered_txns: list[CleanedTransaction],
    all_txns: list[CleanedTransaction],
    state: dict,
    party_name: str = "",
    group_by: str = "none",
    balance_txns: list[CleanedTransaction] | None = None,
) -> tuple[str, bytes]:
    """Export the requested dataset ('ledger', 'party_tally', 'cash_deposits', 'monthly_summary', 'yearly_comparison', 'party_detail') as UTF-8 BOM CSV."""
    home_branch = (state.get("home_branch") or "SHILLONG").upper()
    party_remarks = state.get("party_remarks") or {}
    cat_labels = get_category_labels(state)
    tally_groups = get_party_tally_groups(state)
    bal_scope = balance_txns if balance_txns is not None else filtered_txns

    if dataset == "party_tally":
        tallies = build_party_tallies(
            filtered_txns, party_remarks, category_labels=cat_labels, party_tally_groups=tally_groups
        )
        headers = [
            "Party Name", "Category", "Deposits From Party (In)", "Withdrawals To Party (Out)", "Net Difference",
            "Tally Status", "Txn Count", "Channels", "First Date", "Last Date", "Reason / Remarks",
        ]
        rows = [
            [
                p["party_name"], p["entity_group_label"], f"{p['total_deposits']:.2f}", f"{p['total_withdrawals']:.2f}",
                f"{p['net_difference']:.2f}", p["status"], p["txn_count"],
                ", ".join(f"{c['channel']} ({c['count']})" for c in p["channel_breakdown"]),
                p["first_date"], p["last_date"], p["remark"],
            ]
            for p in tallies
        ]
        return "Party_Tally.csv", _rows_to_csv_bytes(headers, rows)

    if dataset == "cash_deposits":
        cash = build_cash_summary(filtered_txns, home_branch)
        headers = ["Cash Scope", "Date", "FY", "Statement", "Branch", "Deposit Amount", "Raw Particulars", "Remarks"]
        rows = []
        for lbl, items in [("Home Branch", cash["home_transactions"]), ("Other Branch", cash["other_transactions"])]:
            for t in items:
                branch_val = t["cash_branch"] or (home_branch if t.get("cash_scope") == "CASH_HOME_BRANCH" else "")
                rows.append([
                    lbl, t["date_display"], t["fy"], t["source_file"],
                    branch_val, f"{t['deposit']:.2f}", t["particulars"], t["remark"],
                ])
        return "Cash_Deposits_Segregated.csv", _rows_to_csv_bytes(headers, rows)

    if dataset == "monthly_summary":
        monthly = build_monthly_summary(filtered_txns, balance_txns=bal_scope)
        headers = [
            "Month", "FY", "Txn Count", "Total Deposits", "Total Withdrawals",
            "Net Flow", "Home Branch Cash", "Other Branch Cash", "Total Cash", "Month-End Balance", "Balance Type",
        ]
        rows = [
            [
                m["month_label"], m["fy"], m["txn_count"], f"{m['total_deposits']:.2f}",
                f"{m['total_withdrawals']:.2f}", f"{m['net_flow']:.2f}", f"{m['cash_home_deposits']:.2f}",
                f"{m['cash_other_deposits']:.2f}", f"{m['cash_total_deposits']:.2f}",
                f"{m['month_end_balance']:.2f}" if m["month_end_balance"] is not None else "",
                (m.get("month_end_balance_type") or "") if m["month_end_balance"] is not None else "",
            ]
            for m in monthly
        ]
        return "Monthly_Summary.csv", _rows_to_csv_bytes(headers, rows)

    if dataset == "yearly_comparison":
        yc = build_yearly_comparison(
            all_txns, party_remarks, home_branch, category_labels=cat_labels, party_tally_groups=tally_groups
        )
        fys = yc["fys"]
        headers = ["Party Name", "Category"]
        for fy in fys:
            headers.extend([f"{fy} Deposits", f"{fy} Withdrawals", f"{fy} Net"])
        headers.extend(["All-Years Deposits", "All-Years Withdrawals", "All-Years Net", "Status", "Reason / Remarks"])
        rows = []
        for pr in yc["party_rows"]:
            row = [pr["party_name"], pr["entity_group_label"]]
            for fy in fys:
                b = pr["by_fy"].get(fy, {"deposits": 0.0, "withdrawals": 0.0, "net": 0.0})
                row.extend([f"{b['deposits']:.2f}", f"{b['withdrawals']:.2f}", f"{b['net']:.2f}"])
            c = pr["combined"]
            row.extend([f"{c['deposits']:.2f}", f"{c['withdrawals']:.2f}", f"{c['net']:.2f}", pr["status"], pr["remark"]])
            rows.append(row)
        return "Yearly_Comparison.csv", _rows_to_csv_bytes(headers, rows)

    if dataset == "party_detail":
        party_key = str(party_name or "").strip().upper()
        party_rows = [
            t for t in filtered_txns
            if t.party_name.strip().upper() == party_key and t.entity_group in tally_groups
        ]
        if not party_rows:
            party_rows = [t for t in filtered_txns if t.party_name.strip().upper() == party_key]
        if not party_rows:
            return "Party_Empty.csv", _rows_to_csv_bytes(["Message"], [["Party not found in active filter scope."]])
        matched_tallies = build_party_tallies(
            party_rows,
            party_remarks,
            include_transactions=True,
            include_period_breakdowns=True,
            category_labels=cat_labels,
            party_tally_groups={t.entity_group for t in party_rows},
        )
        safe_name = _safe_ascii_name(party_key, "Party")
        if len(matched_tallies) == 1:
            match = matched_tallies[0]
            tx_list = match["transactions"]
            monthly_list = match["monthly_breakdown"]
            yearly_list = match["yearly_breakdown"]
        else:
            tx_list = sorted(
                (t for m in matched_tallies for t in m["transactions"]),
                key=lambda x: (x.get("date", ""), x.get("source_file", ""), x.get("row_idx", 0)),
            )
            running_net = 0.0
            for tx in tx_list:
                running_net = round(running_net + float(tx["deposit"]) - float(tx["withdrawal"]), 2)
                tx["running_party_net"] = running_net
            m_map: dict[tuple[str, str, str], dict] = {}
            y_map: dict[str, dict] = {}
            for m in matched_tallies:
                for mb in m["monthly_breakdown"]:
                    key = (mb.get("month_key", mb["month_label"]), mb["month_label"], mb["fy"])
                    bucket = m_map.setdefault(
                        key,
                        {"month_label": mb["month_label"], "fy": mb["fy"], "count": 0, "deposits": 0.0, "withdrawals": 0.0, "net": 0.0},
                    )
                    bucket["count"] += int(mb["count"])
                    bucket["deposits"] = round(bucket["deposits"] + float(mb["deposits"]), 2)
                    bucket["withdrawals"] = round(bucket["withdrawals"] + float(mb["withdrawals"]), 2)
                    bucket["net"] = round(bucket["deposits"] - bucket["withdrawals"], 2)
                for yb in m["yearly_breakdown"]:
                    bucket = y_map.setdefault(
                        yb["fy"],
                        {"fy": yb["fy"], "count": 0, "deposits": 0.0, "withdrawals": 0.0, "net": 0.0},
                    )
                    bucket["count"] += int(yb["count"])
                    bucket["deposits"] = round(bucket["deposits"] + float(yb["deposits"]), 2)
                    bucket["withdrawals"] = round(bucket["withdrawals"] + float(yb["withdrawals"]), 2)
                    bucket["net"] = round(bucket["deposits"] - bucket["withdrawals"], 2)
            monthly_list = [m_map[k] for k in sorted(m_map)]
            yearly_list = [y_map[k] for k in sorted(y_map)]

        if group_by == "month":
            headers = ["Month", "FY", "Txn Count", "Deposits (In)", "Withdrawals (Out)", "Net Difference"]
            rows = [
                [m["month_label"], m["fy"], m["count"], f"{m['deposits']:.2f}", f"{m['withdrawals']:.2f}", f"{m['net']:.2f}"]
                for m in monthly_list
            ]
            return f"{safe_name}_Monthly.csv", _rows_to_csv_bytes(headers, rows)
        if group_by == "year":
            headers = ["Financial Year", "Txn Count", "Deposits (In)", "Withdrawals (Out)", "Net Difference"]
            rows = [
                [y["fy"], y["count"], f"{y['deposits']:.2f}", f"{y['withdrawals']:.2f}", f"{y['net']:.2f}"]
                for y in yearly_list
            ]
            return f"{safe_name}_Yearly.csv", _rows_to_csv_bytes(headers, rows)

        headers = ["Date", "FY", "Month", "Statement", "Channel", "Sub-Tag", "Ref / Chq", "Deposit (In)", "Withdrawal (Out)", "Running Party Net", "Raw Particulars", "Remarks"]
        rows = [
            [
                t["date_display"], t["fy"], t["month_label"], t["source_file"], t["channel"],
                t["sub_tag"], t["reference_no"] or t["chq_no"], f"{t['deposit']:.2f}",
                f"{t['withdrawal']:.2f}", f"{t['running_party_net']:.2f}", t["particulars"], t["remark"],
            ]
            for t in tx_list
        ]
        return f"{safe_name}_Ledger.csv", _rows_to_csv_bytes(headers, rows)

    # Default: Master Ledger
    headers = [
        "Date", "FY", "Month", "Statement File", "Channel", "Category", "Clean Party Name",
        "Raw Party", "Sub-Tag", "Ref / Chq No", "Withdrawal", "Deposit", "Balance",
        "Cash Branch", "Cash Scope", "CTS Pair", "Raw Particulars", "Remarks",
    ]
    rows = []
    for t in filtered_txns:
        st = serialize_txn(t, category_labels=cat_labels)
        rows.append([
            st["date_display"], st["fy"], st["month_label"], st["source_file"], st["channel"],
            st["entity_group_label"], st["party_name"], st["raw_party"], st["sub_tag"],
            st["reference_no"] or st["chq_no"], f"{st['withdrawal']:.2f}", f"{st['deposit']:.2f}",
            f"{st['balance']:.2f}" if st["balance"] is not None else "", st["cash_branch"],
            st["cash_scope"], st["cts_pair_id"], st["particulars"], st["remark"],
        ])
    return "Cleaned_Master_Ledger.csv", _rows_to_csv_bytes(headers, rows)
