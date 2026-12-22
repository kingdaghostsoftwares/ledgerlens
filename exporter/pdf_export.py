"""Audit-ready PDF report generator for Full Reconciliation and Single-Party Audit Statements."""

from __future__ import annotations

from datetime import datetime
import io
import os
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from cleaner.aggregator import (
    build_cash_summary,
    build_kpis,
    build_monthly_summary,
    build_party_tallies,
    build_yearly_comparison,
)
from cleaner.classifier import CleanedTransaction
from parsers.models import ParsedStatement

NAVY = colors.HexColor("#1B365D")
SUB_NAVY = colors.HexColor("#2B4C7E")
ZEBRA = colors.HexColor("#F5F8FC")
TOTAL_BG = colors.HexColor("#E8EEF5")
BORDER_CLR = colors.HexColor("#CBD5E1")
GREEN_BG = colors.HexColor("#DCFCE7")
GREEN_FG = colors.HexColor("#166534")
BLUE_BG = colors.HexColor("#DBEAFE")
BLUE_FG = colors.HexColor("#1E40AF")
AMBER_BG = colors.HexColor("#FEF3C7")
AMBER_FG = colors.HexColor("#92400E")

_FONT_REG = "Helvetica"
_FONT_BOLD = "Helvetica-Bold"
_RUPEE_SYM = "Rs. "
_FONTS_INITIALIZED = False

_WINANSI_REPLACEMENTS = (
    ("₹", "Rs. "),
    ("≥", ">="),
    ("≤", "<="),
    ("↔", "<->"),
    ("∞", "inf"),
    ("—", "-"),
    ("–", "-"),
    ("•", "*"),
    ("→", "->"),
    ("←", "<-"),
    ("“", '"'),
    ("”", '"'),
    ("‘", "'"),
    ("’", "'"),
)


def _init_fonts() -> None:
    global _FONT_REG, _FONT_BOLD, _RUPEE_SYM, _FONTS_INITIALIZED
    if _FONTS_INITIALIZED:
        return
    _FONTS_INITIALIZED = True
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    candidates = [
        ("SegoeUI", "SegoeUI-Bold", win_fonts / "segoeui.ttf", win_fonts / "segoeuib.ttf"),
        ("DejaVuSans", "DejaVuSans-Bold", Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
        ("LiberationSans", "LiberationSans-Bold", Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"), Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf")),
        ("NotoSans", "NotoSans-Bold", Path("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"), Path("/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf")),
        ("ArialUnicode", "ArialUnicode-Bold", Path("/Library/Fonts/Arial Unicode.ttf"), Path("/Library/Fonts/Arial Unicode.ttf")),
        ("ArialUnicode", "ArialUnicode-Bold", Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"), Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf")),
    ]
    for fam_reg, fam_bold, reg_cand, bold_cand in candidates:
        if reg_cand.exists() and bold_cand.exists():
            try:
                pdfmetrics.registerFont(TTFont(fam_reg, str(reg_cand)))
                if fam_bold != fam_reg:
                    pdfmetrics.registerFont(TTFont(fam_bold, str(bold_cand)))
                pdfmetrics.registerFontFamily(
                    fam_reg,
                    normal=fam_reg,
                    bold=fam_bold,
                    italic=fam_reg,
                    boldItalic=fam_bold,
                )
                _FONT_REG = fam_reg
                _FONT_BOLD = fam_bold
                _RUPEE_SYM = "₹"
                return
            except Exception:
                continue


def _sanitize_pdf_text(val: object) -> str:
    txt = "" if val is None else str(val)
    if _FONT_REG == "Helvetica":
        for src, dst in _WINANSI_REPLACEMENTS:
            if src in txt:
                txt = txt.replace(src, dst)
        txt = txt.encode("latin-1", errors="replace").decode("latin-1")
    return txt


def _xml_esc(val: object) -> str:
    return _xml_escape(_sanitize_pdf_text(val))


def _fmt_inr(val: float | None) -> str:
    if val is None:
        return "-" if _FONT_REG == "Helvetica" else "—"
    num = float(val)
    abs_v = abs(num)
    # Indian comma formatting (e.g. 38,02,287.34)
    s = f"{abs_v:.2f}"
    whole, dec = s.split(".")
    if len(whole) > 3:
        last3 = whole[-3:]
        rest = whole[:-3]
        groups = []
        while len(rest) > 2:
            groups.insert(0, rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.insert(0, rest)
        whole_fmt = ",".join(groups) + "," + last3
    else:
        whole_fmt = whole
    prefix = "-" + _RUPEE_SYM if num < 0 else _RUPEE_SYM
    return f"{prefix}{whole_fmt}.{dec}"


def _fmt_bal_inr(val: float | None, bal_type: str | None = None) -> str:
    if val is None:
        return "-" if _FONT_REG == "Helvetica" else "—"
    num = float(val)
    if abs(num) < 0.005:
        return _fmt_inr(0.0)
    bt = (bal_type or ("Dr" if num < 0 else "Cr")).strip().upper()
    tag = "DR" if bt == "DR" else "CR"
    return f"{_fmt_inr(abs(num))} {tag}"


def _styles():
    _init_fonts()
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle("T", parent=base["Normal"], fontName=_FONT_BOLD, fontSize=15, textColor=NAVY, spaceAfter=3),
        "sub": ParagraphStyle("S", parent=base["Normal"], fontName=_FONT_REG, fontSize=8.5, textColor=colors.HexColor("#475569"), spaceAfter=8),
        "sec": ParagraphStyle("H", parent=base["Normal"], fontName=_FONT_BOLD, fontSize=10.5, textColor=NAVY, spaceBefore=8, spaceAfter=4),
        "th": ParagraphStyle("TH", parent=base["Normal"], fontName=_FONT_BOLD, fontSize=7.8, textColor=colors.white),
        "td": ParagraphStyle("TD", parent=base["Normal"], fontName=_FONT_REG, fontSize=7.5, textColor=colors.HexColor("#0F172A")),
        "td_r": ParagraphStyle("TDR", parent=base["Normal"], fontName=_FONT_REG, fontSize=7.5, textColor=colors.HexColor("#0F172A"), alignment=2),
        "td_b": ParagraphStyle("TDB", parent=base["Normal"], fontName=_FONT_BOLD, fontSize=7.5, textColor=colors.HexColor("#0F172A")),
        "td_br": ParagraphStyle("TDBR", parent=base["Normal"], fontName=_FONT_BOLD, fontSize=7.5, textColor=colors.HexColor("#0F172A"), alignment=2),
    }


def _make_table(
    headers: list[str],
    rows: list[list],
    col_widths: list[float],
    right_cols: set[int],
    has_total_row: bool = False,
    st=None,
    font_size: float | None = None,
) -> Table:
    st = st or _styles()
    if font_size is not None:
        th_st = ParagraphStyle("TH_S", parent=st["th"], fontSize=font_size, leading=font_size + 1.5)
        td_st = ParagraphStyle("TD_S", parent=st["td"], fontSize=font_size, leading=font_size + 1.5)
        td_r_st = ParagraphStyle("TDR_S", parent=st["td_r"], fontSize=font_size, leading=font_size + 1.5)
        td_b_st = ParagraphStyle("TDB_S", parent=st["td_b"], fontSize=font_size, leading=font_size + 1.5)
        td_br_st = ParagraphStyle("TDBR_S", parent=st["td_br"], fontSize=font_size, leading=font_size + 1.5)
    else:
        th_st, td_st, td_r_st, td_b_st, td_br_st = st["th"], st["td"], st["td_r"], st["td_b"], st["td_br"]
    data = [[Paragraph(_xml_esc(h), th_st) for h in headers]]
    for r_i, row in enumerate(rows):
        is_tot = has_total_row and r_i == len(rows) - 1
        formatted = []
        for c_i, val in enumerate(row):
            if is_tot:
                style = td_br_st if c_i in right_cols else td_b_st
            else:
                style = td_r_st if c_i in right_cols else td_st
            formatted.append(Paragraph(_xml_esc(val), style))
        data.append(formatted)

    tbl = Table(data, colWidths=col_widths, repeatRows=1, splitInRow=1)
    cmds = [
        ("BACKGROUND", (0, 0), (-1, 0), NAVY),
        ("GRID", (0, 0), (-1, -1), 0.4, BORDER_CLR),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 4 if (font_size and font_size < 7) else 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4 if (font_size and font_size < 7) else 5),
    ]
    for r_i in range(1, len(data)):
        if has_total_row and r_i == len(data) - 1:
            cmds.append(("BACKGROUND", (0, r_i), (-1, r_i), TOTAL_BG))
        elif r_i % 2 == 0:
            cmds.append(("BACKGROUND", (0, r_i), (-1, r_i), ZEBRA))
    tbl.setStyle(TableStyle(cmds))
    return tbl


def _add_page_footer(canvas, doc):
    _init_fonts()
    canvas.saveState()
    canvas.setFont(_FONT_REG, 7.5)
    canvas.setFillColor(colors.HexColor("#64748B"))
    sep = "*" if _FONT_REG == "Helvetica" else "•"
    canvas.drawString(12 * mm, 8 * mm, f"Generated locally (Offline) {sep} {datetime.now().strftime('%d-%m-%Y %H:%M')}")
    canvas.drawRightString(doc.pagesize[0] - 12 * mm, 8 * mm, f"Page {doc.page}")
    canvas.restoreState()


def export_full_pdf(
    filtered_txns: list[CleanedTransaction],
    all_txns: list[CleanedTransaction],
    statements: list[ParsedStatement],
    state: dict,
    client_profile: dict,
    filter_desc: str,
    out_path: str | Path | None = None,
    balance_txns: list[CleanedTransaction] | None = None,
) -> bytes:
    """Generate a comprehensive Landscape A4 Reconciliation PDF Report."""
    st = _styles()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=12 * mm,
        bottomMargin=15 * mm,
    )
    avail_w = landscape(A4)[0] - 24 * mm

    bal_scope = balance_txns if balance_txns is not None else filtered_txns
    home_branch = (state.get("home_branch") or client_profile.get("default_home_branch") or "SHILLONG").upper()
    party_remarks = state.get("party_remarks") or {}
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
    kpis = build_kpis(filtered_txns, party_tallies, cash_summary, balance_txns=bal_scope, category_labels=cat_labels)

    client_name = client_profile.get("name") or "Client Workspace"
    meta_parts = [f"Client: {client_name}"]
    if client_profile.get("pan"):
        meta_parts.append(f"PAN: {client_profile['pan']}")
    if client_profile.get("gstin"):
        meta_parts.append(f"GSTIN: {client_profile['gstin']}")
    meta_parts.append(f"Scope: {filter_desc}")

    story = [
        Paragraph(_xml_esc("Bank Statement Cleaning & Party Reconciliation Report"), st["title"]),
        Paragraph(_xml_esc(" | ".join(meta_parts)), st["sub"]),
    ]

    # 1. Statement Mathematical Verification
    story.append(Paragraph(_xml_esc("1. Loaded Statements & 3-Layer Mathematical Verification"), st["sec"]))
    stmt_rows = []
    for s in statements:
        m, r = s.metadata, s.reconciliation
        stmt_rows.append([
            m.source_file,
            m.account_label or m.bank_name,
            f"{m.period_from} to {m.period_to}".strip(" to"),
            r.txn_count,
            _fmt_inr(float(r.computed_withdrawals)),
            _fmt_inr(float(r.computed_deposits)),
            _fmt_bal_inr(float(r.closing_balance)) if r.closing_balance is not None else "—",
            "VERIFIED" if r.is_verified else "CHECK",
        ])
    story.append(
        _make_table(
            ["File", "Account", "Period", "Txns", "Withdrawals", "Deposits", "Closing Bal", "Status"],
            stmt_rows or [["No statements loaded", "", "", "", "", "", "", ""]],
            [avail_w * w for w in (0.17, 0.16, 0.16, 0.06, 0.13, 0.13, 0.12, 0.07)],
            {3, 4, 5, 6},
            st=st,
        )
    )
    story.append(Spacer(1, 6))

    if kpis.get("has_credit_accounts"):
        ba = kpis["bank_accounts"]
        ca = kpis["credit_accounts"]
        split_rows = [
            [
                "Bank Accounts (Savings / Current)",
                ba["account_count"],
                ba["txn_count"],
                _fmt_inr(ba["deposits"]),
                _fmt_inr(ba["withdrawals"]),
                _fmt_inr(ba["net"]),
                _fmt_bal_inr(ba["closing_balance"], ba["closing_balance_type"]),
            ],
            [
                "Credit Facilities (CC / OD / Loan)",
                ca["account_count"],
                ca["txn_count"],
                _fmt_inr(ca["deposits"]),
                _fmt_inr(ca["withdrawals"]),
                _fmt_inr(ca["net"]),
                _fmt_bal_inr(ca["closing_balance"], ca["closing_balance_type"]),
            ],
        ]
        story.append(Paragraph("1b. Account-Type Separation (Bank Accounts vs. Credit Facilities)", st["sec"]))
        story.append(
            _make_table(
                ["Facility Group", "Accounts", "Txns", "Credits / In", "Debits / Out", "Net Flow", "Closing Bal"],
                split_rows,
                [avail_w * w for w in (0.26, 0.08, 0.07, 0.15, 0.15, 0.14, 0.15)],
                {1, 2, 3, 4, 5, 6},
                st=st,
            )
        )
        story.append(Spacer(1, 6))

    # 2. Category Breakdown
    story.append(Paragraph(_xml_esc(f"2. Executive Category Breakdown ({filter_desc})"), st["sec"]))
    cat_rows = [
        [eb["label"], eb["count"], _fmt_inr(eb["deposits"]), _fmt_inr(eb["withdrawals"]), _fmt_inr(eb["net"])]
        for eb in kpis["entity_breakdown"]
    ]
    cat_rows.append([
        "GRAND TOTAL (Filtered Scope)",
        kpis["txn_count"],
        _fmt_inr(kpis["total_deposits"]),
        _fmt_inr(kpis["total_withdrawals"]),
        _fmt_inr(kpis["net_flow"]),
    ])
    story.append(
        _make_table(
            ["Category", "Txns", "Deposits (In)", "Withdrawals (Out)", "Net Flow"],
            cat_rows,
            [avail_w * w for w in (0.36, 0.10, 0.18, 0.18, 0.18)],
            {1, 2, 3, 4},
            has_total_row=True,
            st=st,
        )
    )

    # 3. Party Tally (All Filtered Categories)
    story.append(Spacer(1, 8))
    story.append(Paragraph("3. Party Tally &amp; Reconciliation Summary", st["sec"]))
    p_rows = []
    for p in party_tallies:
        ch_str = ", ".join(f"{c['channel']}({c['count']})" for c in p["channel_breakdown"])
        p_rows.append([
            p["party_name"],
            p["entity_group_label"],
            _fmt_inr(p["total_deposits"]),
            _fmt_inr(p["total_withdrawals"]),
            _fmt_inr(p["net_difference"]),
            p["status"],
            p["txn_count"],
            ch_str,
            p["remark"] or "",
        ])
    if party_tallies:
        tot_in = sum(p["total_deposits"] for p in party_tallies)
        tot_out = sum(p["total_withdrawals"] for p in party_tallies)
        p_rows.append([
            f"TOTAL ({len(party_tallies)} Parties)",
            "",
            _fmt_inr(tot_in),
            _fmt_inr(tot_out),
            _fmt_inr(tot_in - tot_out),
            "",
            sum(p["txn_count"] for p in party_tallies),
            "",
            "",
        ])
    story.append(
        _make_table(
            ["Party Name", "Category", "Deposits (In)", "Withdrawals (Out)", "Net Diff", "Status", "Txns", "Channels", "Reason / Remarks"],
            p_rows or [["No matching party transactions in active scope.", "", "", "", "", "", "", "", ""]],
            [avail_w * w for w in (0.16, 0.11, 0.10, 0.10, 0.10, 0.08, 0.05, 0.14, 0.16)],
            {2, 3, 4, 6},
            has_total_row=bool(party_tallies),
            st=st,
        )
    )

    # 4. Cash Deposit Segregation
    story.append(Spacer(1, 8))
    story.append(Paragraph(f"4. Cash Deposit Segregation (Home vs. Other Branches)", st["sec"]))
    cash_rows = []
    for b in cash_summary["branch_summary"]:
        acct_info = b.get("account_label") or b.get("bank_name") or ""
        if b.get("source_files"):
            files_str = ", ".join(b["source_files"])
            acct_info = f"{acct_info} ({files_str})" if acct_info and files_str != acct_info else files_str
        cash_rows.append([b["cash_scope_label"], b["branch"], acct_info, b["count"], _fmt_inr(b["total_deposit"]), f"{b['share_pct']}%"])
    if cash_rows:
        cash_rows.append(["TOTAL CASH DEPOSITS", "", "", cash_summary["total_count"], _fmt_inr(cash_summary["grand_total"]), "100.0%"])
    story.append(
        _make_table(
            ["Scope", "Branch Name", "Account / Statement", "Count", "Total Cash Deposited", "Share %"],
            cash_rows or [["No cash deposits in active scope.", "", "", "", "", ""]],
            [avail_w * w for w in (0.16, 0.20, 0.28, 0.08, 0.18, 0.10)],
            {3, 4, 5},
            has_total_row=bool(cash_summary["branch_summary"]),
            st=st,
        )
    )

    # 5. Monthly Summary
    if monthly_rows:
        story.append(PageBreak())
        story.append(Paragraph("5. Month-by-Month Summary", st["sec"]))
        m_tbl_rows = [
            [
                m["month_label"],
                m["fy"],
                m["txn_count"],
                _fmt_inr(m["total_deposits"]),
                _fmt_inr(m["total_withdrawals"]),
                _fmt_inr(m["net_flow"]),
                _fmt_inr(m["cash_home_deposits"]),
                _fmt_inr(m["cash_other_deposits"]),
                _fmt_bal_inr(m["month_end_balance"], m.get("month_end_balance_type")),
            ]
            for m in monthly_rows
        ]
        m_tbl_rows.append([
            "TOTAL",
            "",
            sum(m["txn_count"] for m in monthly_rows),
            _fmt_inr(sum(m["total_deposits"] for m in monthly_rows)),
            _fmt_inr(sum(m["total_withdrawals"] for m in monthly_rows)),
            _fmt_inr(sum(m["net_flow"] for m in monthly_rows)),
            _fmt_inr(sum(m["cash_home_deposits"] for m in monthly_rows)),
            _fmt_inr(sum(m["cash_other_deposits"] for m in monthly_rows)),
            "—",
        ])
        story.append(
            _make_table(
                ["Month", "FY", "Txns", "Deposits", "Withdrawals", "Net Flow", "Home Cash", "Other Cash", "Month-End Bal"],
                m_tbl_rows,
                [avail_w * w for w in (0.10, 0.10, 0.06, 0.13, 0.13, 0.12, 0.12, 0.12, 0.12)],
                {2, 3, 4, 5, 6, 7, 8},
                has_total_row=True,
                st=st,
            )
        )

    # 6. Yearly Cash Comparison
    fys = yearly_comp["fys"]
    if fys:
        story.append(Spacer(1, 8))
        story.append(Paragraph(_xml_esc("6. Yearly Side-by-Side Cash Deposits (All Years)"), st["sec"]))
        yc_h = ["Branch / Scope"] + [f"{fy}" for fy in fys] + ["All-Years Cash"]
        yc_r = [[cr["label"]] + [_fmt_inr(cr["by_fy"].get(fy, 0.0)) for fy in fys] + [_fmt_inr(cr["combined"])] for cr in yearly_comp["cash_rows"]]
        n_num = len(fys) + 1
        label_frac = 0.35 if len(fys) <= 3 else (0.24 if len(fys) <= 6 else 0.18)
        w_each = (1.0 - label_frac) / n_num
        yc_fs = None if len(fys) <= 3 else (6.5 if len(fys) <= 6 else 5.5)
        story.append(
            _make_table(
                yc_h,
                yc_r,
                [avail_w * label_frac] + [avail_w * w_each] * n_num,
                set(range(1, 1 + n_num)),
                has_total_row=True,
                st=st,
                font_size=yc_fs,
            )
        )

    doc.build(story, onFirstPage=_add_page_footer, onLaterPages=_add_page_footer)
    raw = buf.getvalue()
    if out_path is not None:
        Path(out_path).write_bytes(raw)
    return raw


def export_party_pdf(
    party_tally: dict,
    client_profile: dict,
    filter_desc: str,
    group_by: str = "none",
) -> bytes:
    """Generate a Single-Party Audit Statement PDF (supports detailed, monthly, or yearly grouping)."""
    st = _styles()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=12 * mm,
        bottomMargin=15 * mm,
    )
    avail_w = landscape(A4)[0] - 24 * mm

    party_name = party_tally["party_name"]
    client_name = client_profile.get("name") or "Client Workspace"
    dash = "-" if _FONT_REG == "Helvetica" else "—"
    story = [
        Paragraph(_xml_esc(f"Party Reconciliation Statement: {party_name}"), st["title"]),
        Paragraph(
            _xml_esc(f"Client: {client_name} | Category: {party_tally['entity_group_label']} | Scope: {filter_desc}"),
            st["sub"],
        ),
        _make_table(
            ["Deposits From Party (In)", "Withdrawals To Party (Out)", "Net Difference", "Status", "Transactions", "Reason / Remarks"],
            [[
                _fmt_inr(party_tally["total_deposits"]),
                _fmt_inr(party_tally["total_withdrawals"]),
                _fmt_inr(party_tally["net_difference"]),
                party_tally["status"],
                party_tally["txn_count"],
                party_tally["remark"] or dash,
            ]],
            [avail_w * w for w in (0.16, 0.16, 0.16, 0.11, 0.09, 0.32)],
            {0, 1, 2, 4},
            st=st,
        ),
        Spacer(1, 8),
    ]

    if group_by == "month":
        story.append(Paragraph("Month-Wise Breakdown", st["sec"]))
        rows = [
            [m["month_label"], m["fy"], m["count"], _fmt_inr(m["deposits"]), _fmt_inr(m["withdrawals"]), _fmt_inr(m["net"])]
            for m in party_tally["monthly_breakdown"]
        ]
        rows.append(["TOTAL", "", party_tally["txn_count"], _fmt_inr(party_tally["total_deposits"]), _fmt_inr(party_tally["total_withdrawals"]), _fmt_inr(party_tally["net_difference"])])
        story.append(_make_table(["Month", "FY", "Txns", "Deposits (In)", "Withdrawals (Out)", "Net"], rows, [avail_w * w for w in (0.18, 0.15, 0.10, 0.19, 0.19, 0.19)], {2, 3, 4, 5}, has_total_row=True, st=st))
    elif group_by == "year":
        story.append(Paragraph("Financial Year Breakdown", st["sec"]))
        rows = [
            [y["fy"], y["count"], _fmt_inr(y["deposits"]), _fmt_inr(y["withdrawals"]), _fmt_inr(y["net"])]
            for y in party_tally["yearly_breakdown"]
        ]
        rows.append(["TOTAL", party_tally["txn_count"], _fmt_inr(party_tally["total_deposits"]), _fmt_inr(party_tally["total_withdrawals"]), _fmt_inr(party_tally["net_difference"])])
        story.append(_make_table(["Financial Year", "Txns", "Deposits (In)", "Withdrawals (Out)", "Net"], rows, [avail_w * w for w in (0.24, 0.12, 0.22, 0.22, 0.20)], {1, 2, 3, 4}, has_total_row=True, st=st))
    else:
        story.append(Paragraph("Chronological Transaction Ledger", st["sec"]))
        rows = [
            [
                t["date_display"],
                t["account_label"] or t["source_file"],
                t["channel"],
                t["reference_no"] or t["chq_no"],
                _fmt_inr(t["deposit"]) if t["deposit"] > 0 else "",
                _fmt_inr(t["withdrawal"]) if t["withdrawal"] > 0 else "",
                _fmt_inr(t["running_party_net"]),
                t["particulars"],
            ]
            for t in party_tally["transactions"]
        ]
        rows.append([
            "TOTAL",
            "",
            "",
            f"{party_tally['txn_count']} txns",
            _fmt_inr(party_tally["total_deposits"]),
            _fmt_inr(party_tally["total_withdrawals"]),
            _fmt_inr(party_tally["net_difference"]),
            "",
        ])
        story.append(
            _make_table(
                ["Date", "Account", "Channel", "Ref / Chq", "Deposit (In)", "Withdrawal (Out)", "Party Net", "Particulars"],
                rows,
                [avail_w * w for w in (0.09, 0.13, 0.10, 0.11, 0.11, 0.11, 0.11, 0.24)],
                {4, 5, 6},
                has_total_row=True,
                st=st,
            )
        )

    doc.build(story, onFirstPage=_add_page_footer, onLaterPages=_add_page_footer)
    return buf.getvalue()
