"""Formatted multi-sheet Excel (.xlsx) workbook generator using openpyxl."""

from __future__ import annotations

from decimal import Decimal
import io
from pathlib import Path
import re

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from cleaner.aggregator import (
    build_cash_summary,
    build_kpis,
    build_monthly_summary,
    build_party_tallies,
    build_self_and_other,
    build_yearly_comparison,
    serialize_txn,
)
from cleaner.classifier import CleanedTransaction
from parsers.models import ParsedStatement

INR_FMT = '₹ #,##0.00;[Red]-₹ #,##0.00;₹ 0.00'
INR_BAL_FMT = '₹ #,##0.00" Cr";[Red]₹ #,##0.00" Dr";₹ 0.00'
_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_excel_value(val, allow_formula: bool = False):
    if isinstance(val, str):
        cleaned = _ILLEGAL_XML_RE.sub("", val)
        if allow_formula and cleaned.startswith("="):
            return cleaned
        if cleaned and cleaned[0] in _FORMULA_PREFIXES:
            return "'" + cleaned
        return cleaned
    return val
HEADER_FILL = PatternFill("solid", fgColor="1B365D")
SUBHEADER_FILL = PatternFill("solid", fgColor="2B4C7E")
ZEBRA_FILL = PatternFill("solid", fgColor="F5F8FC")
TOTAL_FILL = PatternFill("solid", fgColor="E8EEF5")
GREEN_FILL = PatternFill("solid", fgColor="DCFCE7")
BLUE_FILL = PatternFill("solid", fgColor="DBEAFE")
AMBER_FILL = PatternFill("solid", fgColor="FEF3C7")
RED_FILL = PatternFill("solid", fgColor="FEE2E2")

FONT_TITLE = Font(name="Calibri", size=14, bold=True, color="1B365D")
FONT_SUBTITLE = Font(name="Calibri", size=10, italic=True, color="475569")
FONT_SECTION = Font(name="Calibri", size=11, bold=True, color="1B365D")
FONT_HEADER = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
FONT_BODY = Font(name="Calibri", size=10, color="0F172A")
FONT_BOLD = Font(name="Calibri", size=10, bold=True, color="0F172A")
FONT_GREEN = Font(name="Calibri", size=10, bold=True, color="166534")
FONT_BLUE = Font(name="Calibri", size=10, bold=True, color="1E40AF")
FONT_AMBER = Font(name="Calibri", size=10, bold=True, color="92400E")
FONT_RED = Font(name="Calibri", size=10, bold=True, color="991B1B")

THIN_BORDER = Border(
    left=Side(style="thin", color="CBD5E1"),
    right=Side(style="thin", color="CBD5E1"),
    top=Side(style="thin", color="CBD5E1"),
    bottom=Side(style="thin", color="CBD5E1"),
)
TOTAL_BORDER = Border(
    top=Side(style="thin", color="1B365D"),
    bottom=Side(style="double", color="1B365D"),
    left=Side(style="thin", color="CBD5E1"),
    right=Side(style="thin", color="CBD5E1"),
)


def _style_header_row(ws, row_idx: int, headers: list[str], fill=HEADER_FILL) -> None:
    ws.row_dimensions[row_idx].height = 24
    for col_idx, text in enumerate(headers, start=1):
        cell = ws.cell(row=row_idx, column=col_idx, value=_sanitize_excel_value(text))
        cell.font = FONT_HEADER
        cell.fill = fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = THIN_BORDER


def _style_data_row(ws, row_idx: int, values: list, money_cols: set[int], zebra: bool = False, allow_formula: bool = False) -> None:
    for col_idx, val in enumerate(values, start=1):
        is_intentional_formula = allow_formula and isinstance(val, str) and val.startswith("=")
        cell = ws.cell(row=row_idx, column=col_idx, value=_sanitize_excel_value(val, allow_formula=is_intentional_formula))
        cell.font = FONT_BODY
        cell.border = THIN_BORDER
        if zebra:
            cell.fill = ZEBRA_FILL
        if col_idx in money_cols and isinstance(val, (int, float, Decimal)):
            cell.number_format = INR_FMT
            cell.alignment = Alignment(horizontal="right", vertical="center")
        elif col_idx in money_cols and is_intentional_formula:
            cell.number_format = INR_FMT
            cell.alignment = Alignment(horizontal="right", vertical="center")
        else:
            cell.alignment = Alignment(vertical="center")


def _style_total_row(ws, row_idx: int, values: list, money_cols: set[int], allow_formula: bool = True) -> None:
    ws.row_dimensions[row_idx].height = 22
    for col_idx, val in enumerate(values, start=1):
        is_intentional_formula = allow_formula and isinstance(val, str) and val.startswith("=")
        cell = ws.cell(row=row_idx, column=col_idx, value=_sanitize_excel_value(val, allow_formula=is_intentional_formula))
        cell.font = FONT_BOLD
        cell.fill = TOTAL_FILL
        cell.border = TOTAL_BORDER
        if col_idx in money_cols:
            cell.number_format = INR_FMT
            cell.alignment = Alignment(horizontal="right", vertical="center")
        else:
            cell.alignment = Alignment(vertical="center")


def _auto_fit_columns(ws, min_width: int = 12, max_width: int = 48) -> None:
    for col in ws.columns:
        col_letter = get_column_letter(col[0].column)
        longest = 0
        for cell in col:
            if cell.row <= 2:
                continue
            v = str(cell.value or "")
            if v.startswith("="):
                v = "₹ 99,99,99,999.99"
            longest = max(longest, len(v))
        ws.column_dimensions[col_letter].width = max(min_width, min(max_width, longest + 6))


def _style_status_cell(cell, status: str) -> None:
    if status == "Tallied" or status == "VERIFIED":
        cell.fill = GREEN_FILL
        cell.font = FONT_GREEN
    elif status == "Net Received":
        cell.fill = BLUE_FILL
        cell.font = FONT_BLUE
    elif status == "Net Paid":
        cell.fill = AMBER_FILL
        cell.font = FONT_AMBER
    elif "MISMATCH" in status.upper():
        cell.fill = RED_FILL
        cell.font = FONT_RED
    cell.alignment = Alignment(horizontal="center", vertical="center")


def export_full_workbook(
    filtered_txns: list[CleanedTransaction],
    all_txns: list[CleanedTransaction],
    statements: list[ParsedStatement],
    state: dict,
    filter_desc: str,
    out_path: str | Path | None = None,
    balance_txns: list[CleanedTransaction] | None = None,
) -> bytes:
    """Create a 7-sheet formatted Excel workbook and return bytes (also saves if out_path set)."""
    home_branch = (state.get("home_branch") or "SHILLONG").upper()
    party_remarks = state.get("party_remarks") or {}
    bal_scope = balance_txns if balance_txns is not None else filtered_txns

    from cleaner.classifier import get_category_labels, get_party_tally_groups
    cat_labels = get_category_labels(state)
    tally_groups = get_party_tally_groups(state)

    party_tallies = build_party_tallies(
        filtered_txns, party_remarks, category_labels=cat_labels, party_tally_groups=tally_groups
    )
    cash_summary = build_cash_summary(filtered_txns, home_branch)
    monthly_rows = build_monthly_summary(filtered_txns, balance_txns=bal_scope)
    yearly_comp = build_yearly_comparison(
        all_txns, party_remarks, home_branch, category_labels=cat_labels, party_tally_groups=tally_groups
    )
    self_other = build_self_and_other(filtered_txns, category_labels=cat_labels)
    kpis = build_kpis(filtered_txns, party_tallies, cash_summary, balance_txns=bal_scope, category_labels=cat_labels)

    wb = openpyxl.Workbook()

    # =========================================================================
    # SHEET 1: Executive_Summary
    # =========================================================================
    ws1 = wb.active
    ws1.title = "Executive_Summary"
    ws1.views.sheetView[0].showGridLines = True

    ws1["A1"] = "Bank Statement Cleaned Summary & Reconciliation"
    ws1["A1"].font = FONT_TITLE
    ws1["A2"] = f"Active Scope: {filter_desc} | Home Branch: {home_branch}"
    ws1["A2"].font = FONT_SUBTITLE

    # Section A: Statement Verification Table
    ws1["A4"] = "1. Statement Mathematical Verification (All Loaded Files)"
    ws1["A4"].font = FONT_SECTION
    _style_header_row(
        ws1,
        5,
        ["Statement File", "Bank", "Period", "Rows", "Computed Withdrawals", "Printed Withdrawals", "Computed Deposits", "Printed Deposits", "Closing Balance", "Status"],
    )
    r = 6
    for st in statements:
        rep = st.reconciliation
        m = st.metadata
        status = "VERIFIED" if rep.is_verified else "CHECK MISMATCH"
        _style_data_row(
            ws1,
            r,
            [
                m.source_file,
                m.bank_name,
                f"{m.period_from} to {m.period_to}".strip(" to"),
                rep.txn_count,
                float(rep.computed_withdrawals),
                float(rep.expected_withdrawals) if rep.expected_withdrawals is not None else "N/A",
                float(rep.computed_deposits),
                float(rep.expected_deposits) if rep.expected_deposits is not None else "N/A",
                float(rep.closing_balance) if rep.closing_balance is not None else "N/A",
                status,
            ],
            {5, 6, 7, 8, 9},
            zebra=(r % 2 == 1),
        )
        _style_status_cell(ws1.cell(row=r, column=10), status)
        if rep.closing_balance is not None:
            ws1.cell(row=r, column=9).number_format = INR_BAL_FMT
        r += 1

    if kpis.get("has_credit_accounts"):
        r += 1
        ws1.cell(row=r, column=1, value="1b. Account-Type Separation (Bank Accounts vs. CC / OD / Loan Credit Facilities)").font = FONT_SECTION
        r += 1
        _style_header_row(ws1, r, ["Facility Group", "Accounts", "Txns", "Credits / In", "Debits / Out", "Net Flow", "Closing Balance"])
        r += 1
        for grp_lbl, grp in [
            ("Bank Accounts (Savings / Current)", kpis["bank_accounts"]),
            ("Credit Facilities (CC / OD / Loan)", kpis["credit_accounts"]),
        ]:
            _style_data_row(
                ws1,
                r,
                [
                    grp_lbl,
                    grp["account_count"],
                    grp["txn_count"],
                    grp["deposits"],
                    grp["withdrawals"],
                    grp["net"],
                    grp["closing_balance"] if grp["closing_balance"] is not None else "N/A",
                ],
                {4, 5, 6, 7},
                zebra=(r % 2 == 1),
            )
            if grp["closing_balance"] is not None:
                ws1.cell(row=r, column=7).number_format = INR_BAL_FMT
            r += 1

    # Section B: Active Scope KPIs & Entity Group Breakdown
    r += 1
    ws1.cell(row=r, column=1, value=_sanitize_excel_value(f"2. Entity Category Breakdown ({filter_desc})")).font = FONT_SECTION
    r += 1
    _style_header_row(ws1, r, ["Category", "Txn Count", "Deposits (In)", "Withdrawals (Out)", "Net Flow"])
    r += 1
    ent_start = r
    for eb in kpis["entity_breakdown"]:
        _style_data_row(
            ws1,
            r,
            [eb["label"], eb["count"], eb["deposits"], eb["withdrawals"], f"=C{r}-D{r}"],
            {3, 4, 5},
            zebra=(r % 2 == 1),
            allow_formula=True,
        )
        r += 1
    if r > ent_start:
        _style_total_row(
            ws1,
            r,
            [
                "GRAND TOTAL (Filtered Scope)",
                f"=SUM(B{ent_start}:B{r-1})",
                f"=SUM(C{ent_start}:C{r-1})",
                f"=SUM(D{ent_start}:D{r-1})",
                f"=C{r}-D{r}",
            ],
            {3, 4, 5},
        )
        r += 1

    # Section C: Channel Breakdown
    r += 1
    ws1.cell(row=r, column=1, value=_sanitize_excel_value(f"3. Channel Breakdown ({filter_desc})")).font = FONT_SECTION
    r += 1
    _style_header_row(ws1, r, ["Channel", "Txn Count", "Deposits (In)", "Withdrawals (Out)", "Net Flow"])
    r += 1
    ch_start = r
    for cb in kpis["channel_breakdown"]:
        _style_data_row(
            ws1,
            r,
            [cb["channel"], cb["count"], cb["deposits"], cb["withdrawals"], f"=C{r}-D{r}"],
            {3, 4, 5},
            zebra=(r % 2 == 1),
            allow_formula=True,
        )
        r += 1
    if r > ch_start:
        _style_total_row(
            ws1,
            r,
            [
                "TOTAL",
                f"=SUM(B{ch_start}:B{r-1})",
                f"=SUM(C{ch_start}:C{r-1})",
                f"=SUM(D{ch_start}:D{r-1})",
                f"=C{r}-D{r}",
            ],
            {3, 4, 5},
        )
    _auto_fit_columns(ws1)

    # =========================================================================
    # SHEET 2: Party_Tally
    # =========================================================================
    ws2 = wb.create_sheet("Party_Tally")
    ws2["A1"] = "Party Tally & Reconciliation Summary"
    ws2["A1"].font = FONT_TITLE
    ws2["A2"] = _sanitize_excel_value(f"Scope: {filter_desc}")
    ws2["A2"].font = FONT_SUBTITLE

    headers_p = [
        "Party Name",
        "Category",
        "Deposits From Party (In)",
        "Withdrawals To Party (Out)",
        "Net Difference (In - Out)",
        "Tally Status",
        "Txn Count",
        "Channels Used",
        "First Date",
        "Last Date",
        "Reason / Remarks",
    ]
    _style_header_row(ws2, 4, headers_p)
    ws2.freeze_panes = "A5"
    r = 5
    for idx, p in enumerate(party_tallies):
        ch_str = ", ".join(f"{c['channel']} ({c['count']})" for c in p["channel_breakdown"])
        _style_data_row(
            ws2,
            r,
            [
                p["party_name"],
                p["entity_group_label"],
                p["total_deposits"],
                p["total_withdrawals"],
                f"=C{r}-D{r}",
                p["status"],
                p["txn_count"],
                ch_str,
                p["first_date"],
                p["last_date"],
                p["remark"],
            ],
            {3, 4, 5},
            zebra=(idx % 2 == 1),
            allow_formula=True,
        )
        _style_status_cell(ws2.cell(row=r, column=6), p["status"])
        r += 1
    if party_tallies:
        _style_total_row(
            ws2,
            r,
            [
                f"TOTAL ({len(party_tallies)} Parties)",
                "",
                f"=SUM(C5:C{r-1})",
                f"=SUM(D5:D{r-1})",
                f"=C{r}-D{r}",
                "",
                f"=SUM(G5:G{r-1})",
                "",
                "",
                "",
                "",
            ],
            {3, 4, 5},
        )
        ws2.auto_filter.ref = f"A4:K{r-1}"
    _auto_fit_columns(ws2)

    # =========================================================================
    # SHEET 3: Yearly_Comparison
    # =========================================================================
    ws3 = wb.create_sheet("Yearly_Comparison")
    ws3["A1"] = "All-Years Side-by-Side Comparison (Financial Years Apr-Mar)"
    ws3["A1"].font = FONT_TITLE
    ws3["A2"] = "Deposits (In), Withdrawals (Out), and Net Difference across every FY + Combined All-Years Total"
    ws3["A2"].font = FONT_SUBTITLE

    fys = yearly_comp["fys"]
    ws3["A4"] = "1. Party-Wise Yearly Comparison (All Parties)"
    ws3["A4"].font = FONT_SECTION

    yc_headers = ["Party Name", "Category"]
    for fy in fys:
        yc_headers.extend([f"{fy} Deposits", f"{fy} Withdrawals", f"{fy} Net"])
    yc_headers.extend(["All-Years Deposits", "All-Years Withdrawals", "All-Years Net", "Status", "Reason / Remarks"])
    _style_header_row(ws3, 5, yc_headers)
    ws3.freeze_panes = "C6"

    money_cols_yc = set(range(3, 3 + len(fys) * 3 + 3))
    r = 6
    for idx, pr in enumerate(yearly_comp["party_rows"]):
        row_vals: list = [pr["party_name"], pr["entity_group_label"]]
        dep_refs = []
        wd_refs = []
        for fy_i, fy in enumerate(fys):
            b = pr["by_fy"].get(fy, {"deposits": 0.0, "withdrawals": 0.0, "net": 0.0})
            c_dep = 3 + fy_i * 3
            c_wd = c_dep + 1
            dep_refs.append(f"{get_column_letter(c_dep)}{r}")
            wd_refs.append(f"{get_column_letter(c_wd)}{r}")
            row_vals.extend([b["deposits"], b["withdrawals"], f"={get_column_letter(c_dep)}{r}-{get_column_letter(c_wd)}{r}"])

        all_dep_col = 3 + len(fys) * 3
        all_wd_col = all_dep_col + 1
        dep_formula = "=" + "+".join(dep_refs) if dep_refs else 0.0
        wd_formula = "=" + "+".join(wd_refs) if wd_refs else 0.0
        net_formula = f"={get_column_letter(all_dep_col)}{r}-{get_column_letter(all_wd_col)}{r}"
        row_vals.extend([dep_formula, wd_formula, net_formula, pr["status"], pr["remark"]])

        _style_data_row(ws3, r, row_vals, money_cols_yc, zebra=(idx % 2 == 1), allow_formula=True)
        _style_status_cell(ws3.cell(row=r, column=all_dep_col + 3), pr["status"])
        r += 1

    if yearly_comp["party_rows"]:
        tot_vals: list = ["TOTAL (All Parties)", ""]
        for c_idx in range(3, 3 + len(fys) * 3 + 3):
            col_l = get_column_letter(c_idx)
            tot_vals.append(f"=SUM({col_l}6:{col_l}{r-1})")
        tot_vals.extend(["", ""])
        _style_total_row(ws3, r, tot_vals, money_cols_yc)
        r += 2
    else:
        r += 1

    # Cash Deposit Side-by-Side Comparison
    ws3.cell(row=r, column=1, value="2. Cash Deposits Yearly Comparison (Home Branch vs Other Branches)").font = FONT_SECTION
    r += 1
    cash_yc_headers = ["Branch / Cash Scope"] + [f"{fy} Cash Deposits" for fy in fys] + ["All-Years Combined Cash"]
    _style_header_row(ws3, r, cash_yc_headers, fill=SUBHEADER_FILL)
    r += 1
    cash_money_cols = set(range(2, 2 + len(fys) + 1))
    for idx, cr in enumerate(yearly_comp["cash_rows"]):
        vals = [cr["label"]] + [cr["by_fy"].get(fy, 0.0) for fy in fys]
        if fys:
            first_c = get_column_letter(2)
            last_c = get_column_letter(1 + len(fys))
            vals.append(f"=SUM({first_c}{r}:{last_c}{r})")
        else:
            vals.append(cr["combined"])
        if cr["scope"] in ("HOME_SUMMARY", "OTHER_SUMMARY", "GRAND_TOTAL"):
            _style_total_row(ws3, r, vals, cash_money_cols)
        else:
            _style_data_row(ws3, r, vals, cash_money_cols, zebra=(idx % 2 == 1), allow_formula=True)
        r += 1
    _auto_fit_columns(ws3)

    # =========================================================================
    # SHEET 4: Monthly_Summary
    # =========================================================================
    ws4 = wb.create_sheet("Monthly_Summary")
    ws4["A1"] = "Month-by-Month Transaction & Cash Deposit Summary"
    ws4["A1"].font = FONT_TITLE
    ws4["A2"] = _sanitize_excel_value(f"Scope: {filter_desc}")
    ws4["A2"].font = FONT_SUBTITLE

    m_headers = [
        "Month",
        "Financial Year",
        "Txn Count",
        "Total Deposits",
        "Total Withdrawals",
        "Net Flow",
        "Home Branch Cash",
        "Other Branch Cash",
        "Total Cash Deposits",
        "Month-End Balance",
    ]
    _style_header_row(ws4, 4, m_headers)
    ws4.freeze_panes = "A5"
    r = 5
    for idx, m in enumerate(monthly_rows):
        _style_data_row(
            ws4,
            r,
            [
                m["month_label"],
                m["fy"],
                m["txn_count"],
                m["total_deposits"],
                m["total_withdrawals"],
                f"=D{r}-E{r}",
                m["cash_home_deposits"],
                m["cash_other_deposits"],
                f"=G{r}+H{r}",
                m["month_end_balance"] if m["month_end_balance"] is not None else "",
            ],
            {4, 5, 6, 7, 8, 9, 10},
            zebra=(idx % 2 == 1),
            allow_formula=True,
        )
        if m["month_end_balance"] is not None:
            ws4.cell(row=r, column=10).number_format = INR_BAL_FMT
        r += 1
    if monthly_rows:
        _style_total_row(
            ws4,
            r,
            [
                "TOTAL",
                "",
                f"=SUM(C5:C{r-1})",
                f"=SUM(D5:D{r-1})",
                f"=SUM(E5:E{r-1})",
                f"=D{r}-E{r}",
                f"=SUM(G5:G{r-1})",
                f"=SUM(H5:H{r-1})",
                f"=G{r}+H{r}",
                "",
            ],
            {4, 5, 6, 7, 8, 9},
        )
        ws4.auto_filter.ref = f"A4:J{r-1}"
    _auto_fit_columns(ws4)

    # =========================================================================
    # SHEET 5: Cash_Deposits
    # =========================================================================
    ws5 = wb.create_sheet("Cash_Deposits")
    ws5["A1"] = _sanitize_excel_value(f"Cash Deposit Segregation — Home Branch ({home_branch}) vs Other Branches")
    ws5["A1"].font = FONT_TITLE
    ws5["A2"] = _sanitize_excel_value(f"Scope: {filter_desc}")
    ws5["A2"].font = FONT_SUBTITLE

    ws5["A4"] = "1. Branch-Wise Summary"
    ws5["A4"].font = FONT_SECTION
    _style_header_row(ws5, 5, ["Scope", "Branch Name", "Account / Statement", "Deposit Count", "Total Cash Deposited", "Share %"])
    r = 6
    for idx, b in enumerate(cash_summary["branch_summary"]):
        acct_info = b.get("account_label") or b.get("bank_name") or ""
        if b.get("source_files"):
            files_str = ", ".join(b["source_files"])
            acct_info = f"{acct_info} ({files_str})" if acct_info and files_str != acct_info else files_str
        share_ratio = float(b.get("share_pct") or 0.0) / 100.0
        _style_data_row(
            ws5,
            r,
            [b["cash_scope_label"], b["branch"], acct_info, b["count"], b["total_deposit"], share_ratio],
            {5},
            zebra=(idx % 2 == 1),
        )
        pct_cell = ws5.cell(row=r, column=6)
        pct_cell.number_format = "0.0%"
        pct_cell.alignment = Alignment(horizontal="right", vertical="center")
        r += 1
    if cash_summary["branch_summary"]:
        _style_total_row(
            ws5,
            r,
            ["TOTAL CASH DEPOSITS", "", "", f"=SUM(D6:D{r-1})", f"=SUM(E6:E{r-1})", 1.0],
            {5},
        )
        tot_pct = ws5.cell(row=r, column=6)
        tot_pct.number_format = "0.0%"
        tot_pct.alignment = Alignment(horizontal="right", vertical="center")
        r += 2
    else:
        r += 1

    def _write_cash_table(title: str, txns_list: list[dict], amount_field: str = "deposit") -> None:
        nonlocal r
        ws5.cell(row=r, column=1, value=_sanitize_excel_value(title)).font = FONT_SECTION
        r += 1
        _style_header_row(ws5, r, ["Date", "FY", "Statement", "Branch", "Amount", "Raw Particulars", "Remarks"], fill=SUBHEADER_FILL)
        r += 1
        start_r = r
        for idx, t in enumerate(txns_list):
            branch_val = t["cash_branch"] or (home_branch if t.get("cash_scope") == "CASH_HOME_BRANCH" else "")
            _style_data_row(
                ws5,
                r,
                [
                    t["date_display"],
                    t["fy"],
                    t["source_file"],
                    branch_val,
                    t[amount_field],
                    t["particulars"],
                    t["remark"],
                ],
                {5},
                zebra=(idx % 2 == 1),
            )
            r += 1
        if txns_list:
            _style_total_row(ws5, r, ["SUBTOTAL", "", "", f"{len(txns_list)} txns", f"=SUM(E{start_r}:E{r-1})", "", ""], {5})
            r += 2
        else:
            ws5.cell(row=r, column=1, value="No transactions in selected scope.").font = FONT_SUBTITLE
            r += 2

    _write_cash_table(f"2. Home Branch Cash Deposits ({home_branch})", cash_summary["home_transactions"], "deposit")
    _write_cash_table("3. Other Branch Cash Deposits", cash_summary["other_transactions"], "deposit")
    _write_cash_table("4. Linked Cash Handling Charges", cash_summary["charge_transactions"], "withdrawal")
    _auto_fit_columns(ws5)

    # =========================================================================
    # SHEET 6: Self_Charges_Other
    # =========================================================================
    ws6 = wb.create_sheet("Self_Charges_Other")
    ws6["A1"] = "Self / Own Account, Bank Charges, Export Bills, ATM & CTS Clearing"
    ws6["A1"].font = FONT_TITLE
    ws6["A2"] = _sanitize_excel_value(f"Scope: {filter_desc}")
    ws6["A2"].font = FONT_SUBTITLE

    ws6["A4"] = "1. Non-Third-Party Category Summary"
    ws6["A4"].font = FONT_SECTION
    _style_header_row(ws6, 5, ["Category", "Txn Count", "Deposits (In)", "Withdrawals (Out)", "Net Flow"])
    r = 6
    for idx, s in enumerate(self_other["summary"]):
        _style_data_row(
            ws6,
            r,
            [s["label"], s["count"], s["deposits"], s["withdrawals"], f"=C{r}-D{r}"],
            {3, 4, 5},
            zebra=(idx % 2 == 1),
            allow_formula=True,
        )
        r += 1
    r += 1

    ws6.cell(row=r, column=1, value="2. Self / Own Account Tally").font = FONT_SECTION
    r += 1
    _style_header_row(ws6, r, ["Party / Self Label", "Deposits (In)", "Withdrawals (Out)", "Net Difference", "Count", "Channels", "Remarks"], fill=SUBHEADER_FILL)
    r += 1
    self_parties = build_party_tallies(
        filtered_txns,
        party_remarks,
        include_transactions=False,
        include_period_breakdowns=False,
        category_labels=cat_labels,
        party_tally_groups={"SELF_OWN"},
    )
    self_start = r
    for idx, p in enumerate(self_parties):
        ch_str = ", ".join(f"{c['channel']} ({c['count']})" for c in p["channel_breakdown"])
        _style_data_row(
            ws6,
            r,
            [p["party_name"], p["total_deposits"], p["total_withdrawals"], f"=B{r}-C{r}", p["txn_count"], ch_str, p["remark"]],
            {2, 3, 4},
            zebra=(idx % 2 == 1),
            allow_formula=True,
        )
        r += 1
    if self_parties:
        _style_total_row(
            ws6,
            r,
            ["TOTAL (Self / Own Account)", f"=SUM(B{self_start}:B{r-1})", f"=SUM(C{self_start}:C{r-1})", f"=B{r}-C{r}", f"=SUM(E{self_start}:E{r-1})", "", ""],
            {2, 3, 4},
        )
        r += 2
    else:
        r += 1

    ws6.cell(row=r, column=1, value="3. Detailed Non-Third-Party Transactions").font = FONT_SECTION
    r += 1
    _style_header_row(ws6, r, ["Date", "FY", "Category", "Channel", "Party / Label", "Ref / Chq", "Withdrawal", "Deposit", "Raw Particulars"], fill=SUBHEADER_FILL)
    r += 1
    other_txns = [t for t in filtered_txns if t.entity_group != "THIRD_PARTY"]
    for idx, t in enumerate(other_txns):
        st = serialize_txn(t, category_labels=cat_labels)
        _style_data_row(
            ws6,
            r,
            [
                st["date_display"],
                st["fy"],
                st["entity_group_label"],
                st["channel"],
                st["party_name"],
                st["reference_no"] or st["chq_no"],
                st["withdrawal"] if st["withdrawal"] > 0 else None,
                st["deposit"] if st["deposit"] > 0 else None,
                st["particulars"],
            ],
            {7, 8},
            zebra=(idx % 2 == 1),
        )
        r += 1
    _auto_fit_columns(ws6)

    # =========================================================================
    # SHEET 7: Cleaned_Master_Ledger
    # =========================================================================
    ws7 = wb.create_sheet("Cleaned_Master_Ledger")
    ws7["A1"] = "Cleaned Master Transaction Ledger"
    ws7["A1"].font = FONT_TITLE
    ws7["A2"] = _sanitize_excel_value(f"Scope: {filter_desc} | Sorted Chronologically")
    ws7["A2"].font = FONT_SUBTITLE

    ledger_headers = [
        "Date",
        "FY",
        "Month",
        "Statement File",
        "Channel",
        "Category",
        "Clean Party Name",
        "Raw Party",
        "Sub-Tag",
        "Ref / Chq No",
        "Withdrawal",
        "Deposit",
        "Balance",
        "Cash Branch",
        "Cash Scope",
        "CTS Pair",
        "Raw Particulars",
        "Remarks",
    ]
    _style_header_row(ws7, 4, ledger_headers)
    ws7.freeze_panes = "A5"
    r = 5
    for idx, t in enumerate(filtered_txns):
        st = serialize_txn(t, category_labels=cat_labels)
        _style_data_row(
            ws7,
            r,
            [
                st["date_display"],
                st["fy"],
                st["month_label"],
                st["source_file"],
                st["channel"],
                st["entity_group_label"],
                st["party_name"],
                st["raw_party"],
                st["sub_tag"],
                st["reference_no"] or st["chq_no"],
                st["withdrawal"] if st["withdrawal"] > 0 else None,
                st["deposit"] if st["deposit"] > 0 else None,
                st["balance"],
                st["cash_branch"],
                st["cash_scope"],
                st["cts_pair_id"],
                st["particulars"],
                st["remark"],
            ],
            {11, 12, 13},
            zebra=(idx % 2 == 1),
        )
        if st["balance"] is not None:
            ws7.cell(row=r, column=13).number_format = INR_BAL_FMT
        r += 1
    if filtered_txns:
        _style_total_row(
            ws7,
            r,
            [
                "TOTAL",
                "",
                "",
                f"{len(filtered_txns)} txns",
                "",
                "",
                "",
                "",
                "",
                "",
                f"=SUM(K5:K{r-1})",
                f"=SUM(L5:L{r-1})",
                "",
                "",
                "",
                "",
                "",
                "",
            ],
            {11, 12},
        )
        ws7.auto_filter.ref = f"A4:R{r-1}"
    _auto_fit_columns(ws7)

    buf = io.BytesIO()
    wb.save(buf)
    raw_bytes = buf.getvalue()
    if out_path is not None:
        Path(out_path).write_bytes(raw_bytes)
    return raw_bytes


def export_party_workbook(
    party_tally: dict,
    filter_desc: str,
    group_by: str = "none",
) -> bytes:
    """Create a 2-sheet reconciliation workbook for a single Party (with optional month/year grouping)."""
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Party_Summary"
    party_name = party_tally["party_name"]

    ws1["A1"] = _sanitize_excel_value(f"Party Audit Statement: {party_name}")
    ws1["A1"].font = FONT_TITLE
    ws1["A2"] = _sanitize_excel_value(f"Scope: {filter_desc} | Category: {party_tally['entity_group_label']}")
    ws1["A2"].font = FONT_SUBTITLE

    _style_header_row(ws1, 4, ["Metric", "Value"])
    summary_rows = [
        ("Deposits From Party (In)", party_tally["total_deposits"]),
        ("Withdrawals To Party (Out)", party_tally["total_withdrawals"]),
        ("Net Difference (In - Out)", "=B5-B6"),
        ("Tally Status", party_tally["status"]),
        ("Total Transactions", party_tally["txn_count"]),
        ("Date Range", f"{party_tally['first_date']} to {party_tally['last_date']}"),
        ("Reason / Remarks", party_tally["remark"]),
    ]
    for i, (k, v) in enumerate(summary_rows, start=5):
        _style_data_row(ws1, i, [k, v], {2} if i in (5, 6, 7) else set(), zebra=(i % 2 == 1), allow_formula=(i == 7))
    _style_status_cell(ws1["B8"], party_tally["status"])

    # Channel Breakdown
    r = 13
    ws1.cell(row=r, column=1, value="Channel Breakdown").font = FONT_SECTION
    r += 1
    _style_header_row(ws1, r, ["Channel", "Txn Count", "Deposits (In)", "Withdrawals (Out)", "Net Difference"], fill=SUBHEADER_FILL)
    r += 1
    for idx, ch in enumerate(party_tally["channel_breakdown"]):
        _style_data_row(ws1, r, [ch["channel"], ch["count"], ch["deposits"], ch["withdrawals"], f"=C{r}-D{r}"], {3, 4, 5}, zebra=(idx % 2 == 1), allow_formula=True)
        r += 1

    # Yearly Breakdown
    r += 1
    ws1.cell(row=r, column=1, value="Financial Year Breakdown").font = FONT_SECTION
    r += 1
    _style_header_row(ws1, r, ["Financial Year", "Txn Count", "Deposits (In)", "Withdrawals (Out)", "Net Difference"], fill=SUBHEADER_FILL)
    r += 1
    for idx, yb in enumerate(party_tally["yearly_breakdown"]):
        _style_data_row(ws1, r, [yb["fy"], yb["count"], yb["deposits"], yb["withdrawals"], f"=C{r}-D{r}"], {3, 4, 5}, zebra=(idx % 2 == 1), allow_formula=True)
        r += 1

    # Monthly Breakdown
    r += 1
    ws1.cell(row=r, column=1, value="Month-Wise Breakdown").font = FONT_SECTION
    r += 1
    _style_header_row(ws1, r, ["Month", "FY", "Txn Count", "Deposits (In)", "Withdrawals (Out)", "Net Difference"], fill=SUBHEADER_FILL)
    r += 1
    for idx, mb in enumerate(party_tally["monthly_breakdown"]):
        _style_data_row(ws1, r, [mb["month_label"], mb["fy"], mb["count"], mb["deposits"], mb["withdrawals"], f"=D{r}-E{r}"], {4, 5, 6}, zebra=(idx % 2 == 1), allow_formula=True)
        r += 1
    _auto_fit_columns(ws1)

    # Sheet 2: Party_Ledger (with optional Month or Year grouping subtotals)
    ws2 = wb.create_sheet("Party_Ledger")
    ws2["A1"] = _sanitize_excel_value(f"Transaction Ledger: {party_name}")
    ws2["A1"].font = FONT_TITLE
    ws2["A2"] = _sanitize_excel_value(f"Scope: {filter_desc} | Grouping: {group_by.title()}")
    ws2["A2"].font = FONT_SUBTITLE

    headers = ["Date", "FY", "Month", "Statement", "Channel", "Sub-Tag", "Ref / Chq No", "Deposit (In)", "Withdrawal (Out)", "Running Party Net", "Raw Particulars", "Remarks"]
    _style_header_row(ws2, 4, headers)
    ws2.freeze_panes = "A5"

    txns = party_tally["transactions"]
    r = 5

    def _write_group_rows(group_label: str | None, group_rows: list[dict]) -> None:
        nonlocal r
        start_r = r
        for idx, t in enumerate(group_rows):
            _style_data_row(
                ws2,
                r,
                [
                    t["date_display"],
                    t["fy"],
                    t["month_label"],
                    t["source_file"],
                    t["channel"],
                    t["sub_tag"],
                    t["reference_no"] or t["chq_no"],
                    t["deposit"] if t["deposit"] > 0 else None,
                    t["withdrawal"] if t["withdrawal"] > 0 else None,
                    t["running_party_net"],
                    t["particulars"],
                    t["remark"],
                ],
                {8, 9, 10},
                zebra=(idx % 2 == 1),
            )
            r += 1
        if group_label and group_rows:
            _style_total_row(
                ws2,
                r,
                [f"Subtotal: {group_label}", "", "", "", "", "", f"{len(group_rows)} txns", f"=SUM(H{start_r}:H{r-1})", f"=SUM(I{start_r}:I{r-1})", f"=H{r}-I{r}", "", ""],
                {8, 9, 10},
            )
            r += 1

    if group_by == "month":
        buckets: dict[str, list[dict]] = {}
        for t in txns:
            buckets.setdefault(t["month_label"], []).append(t)
        for lbl, grp in buckets.items():
            _write_group_rows(lbl, grp)
    elif group_by == "year":
        buckets_y: dict[str, list[dict]] = {}
        for t in txns:
            buckets_y.setdefault(t["fy"], []).append(t)
        for lbl, grp in buckets_y.items():
            _write_group_rows(lbl, grp)
    else:
        _write_group_rows(None, txns)

    if txns:
        tot_d = party_tally["total_deposits"]
        tot_w = party_tally["total_withdrawals"]
        _style_total_row(
            ws2,
            r,
            ["GRAND TOTAL", "", "", "", "", "", f"{len(txns)} txns", tot_d, tot_w, tot_d - tot_w, "", ""],
            {8, 9, 10},
        )
    _auto_fit_columns(ws2)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
