"""Coordinate-based South Indian Bank (SIB) PDF statement parser with 3-layer math verification."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
import re
from pypdf import PdfReader

from .common import detect_account_type, open_pypdf_reader
from .detect_utils import extract_pypdf_header_footer
from .models import (
    PageCheck,
    ParsedStatement,
    PasswordRequiredError,
    RawTransaction,
    ReconciliationReport,
    StatementMetadata,
    make_account_label,
)

DATE_RE = re.compile(r"^\d{2}-\d{2}-\d{2}$")
AMT_BAL_RE = re.compile(r"([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s*(Cr|Dr)\s*$", re.IGNORECASE)
TOTAL_LINE_RE = re.compile(
    r"^(Page Total|Grand Total)\s*:\s*([\d,]+\.\d{2})\s*([\d,]+\.\d{2})\s*([\d,]+\.\d{2})\s*(Cr|Dr)",
    re.IGNORECASE,
)


def _to_decimal(num_str: str) -> Decimal:
    return Decimal(num_str.replace(",", "").strip())


def _signed_balance(val: Decimal, bal_type: str) -> Decimal:
    return -val if bal_type.lower() == "dr" else val


def _join_particulars(lines: list[str]) -> str:
    """Join wrapped narration lines without breaking slash or hyphen-joined tokens."""
    if not lines:
        return ""
    acc = lines[0].strip()
    for nxt in lines[1:]:
        nxt_clean = nxt.strip()
        if not nxt_clean:
            continue
        if acc.endswith("/") or (acc.endswith("-") and not acc.endswith(" -")):
            acc += nxt_clean
        else:
            acc += " " + nxt_clean
    return re.sub(r"\s{2,}", " ", acc).strip()


def _open_sib_reader(pdf_path: str | Path, password: str = "") -> PdfReader:
    return open_pypdf_reader(pdf_path, password=password)


def is_sib_pdf(pdf_path: str | Path, password: str = "") -> bool:
    """Return True if the PDF looks like a South Indian Bank account statement."""
    try:
        reader = _open_sib_reader(pdf_path, password=password)
        if not reader.pages:
            return False
        p0 = reader.pages[0]
        hdr_txt, ftr_txt, _ = extract_pypdf_header_footer(p0)
        hf_upper = f"{hdr_txt}\n{ftr_txt}".upper()
        if "FEDERAL BANK" in hf_upper or "FDRL0" in hf_upper:
            return False
        if "SOUTH INDIAN BANK" in hf_upper or "SOUTHINDIANBANK" in hf_upper or "SIBL0" in hf_upper:
            return True
        full_upper = (p0.extract_text() or "").upper()
        hdr_upper = hdr_txt.upper()
        return (
            "STATEMENT OF ACCOUNT FOR THE PERIOD FROM" in hdr_upper
            and "A/C NO" in hdr_upper
            and "PAGE TOTAL" in full_upper
        )
    except PasswordRequiredError:
        raise
    except Exception:
        return False


def _extract_metadata(
    reader: PdfReader,
    pdf_path: Path,
    is_readonly: bool,
    default_home_branch: str = "SHILLONG",
) -> StatementMetadata:
    p0 = reader.pages[0]
    tokens: list[tuple[float, float, str]] = []

    def visitor(text, cm, tm, fontDict, fontSize):
        t = text.strip()
        if not t:
            return
        x = cm[0] * tm[4] + cm[4]
        y = cm[3] * tm[5] + cm[5]
        if y >= 550:
            tokens.append((y, x, t))

    p0.extract_text(visitor_text=visitor)
    tokens.sort(key=lambda item: (-item[0], item[1]))

    layout_top = p0.extract_text(extraction_mode="layout") or ""
    ifsc = ""
    m_ifsc = re.search(r"IFSC\s*:\s*([A-Z0-9]+)", layout_top, re.IGNORECASE)
    if m_ifsc:
        ifsc = m_ifsc.group(1).upper()

    acct_no = ""
    m_acct = re.search(r"A/C\s*NO\s*:\s*([0-9]+)", layout_top, re.IGNORECASE)
    if m_acct:
        acct_no = m_acct.group(1)

    acct_type = "UNKNOWN"
    m_type = re.search(r"TYPE\s*:\s*([A-Z ]+)", layout_top, re.IGNORECASE)
    if m_type:
        acct_type = detect_account_type(m_type.group(1))

    period_from = ""
    period_to = ""
    m_period = re.search(
        r"FOR THE PERIOD FROM\s+(\d{2}-\d{2}-\d{4})\s+TO\s+(\d{2}-\d{2}-\d{4})",
        layout_top,
        re.IGNORECASE,
    )
    if m_period:
        period_from, period_to = m_period.group(1), m_period.group(2)

    # Left address block (x < 250, y between 590 and 720): first line is primary account holder.
    left_lines = [t for y, x, t in tokens if x < 250 and 590 <= y <= 720]
    account_holder = left_lines[0].strip() if left_lines else ""

    # Right branch address block (x > 250, y > 690):
    # Lines are typically: IFSC:..., Street address, City (Home Branch), District, State, Country, PIN, Ph
    right_addr = [
        t
        for y, x, t in tokens
        if x > 250
        and y > 680
        and not any(k in t.upper() for k in ("IFSC", "SIBL0", "DATE:", "CUSTOMER ID", "TYPE :", "A/C NO", "MODE OF", "CURRENCY"))
    ]
    home_branch = (default_home_branch or "SHILLONG").upper()
    if len(right_addr) >= 2:
        # Usually line 0 is street address, line 1 is city/branch (e.g., SHILLONG)
        for cand in right_addr[1:]:
            up = cand.strip().upper()
            if up and not up.isdigit() and up not in ("INDIA", "PH:0") and not up.startswith("PH:"):
                home_branch = up
                break

    acct_label = make_account_label("South Indian Bank", acct_type, acct_no, pdf_path.name)
    return StatementMetadata(
        source_file=pdf_path.name,
        file_path=str(pdf_path),
        bank_name="South Indian Bank",
        account_no=acct_no,
        account_holder=account_holder,
        ifsc=ifsc,
        home_branch=home_branch,
        period_from=period_from,
        period_to=period_to,
        page_count=len(reader.pages),
        is_readonly=is_readonly,
        account_type=acct_type,
        account_label=acct_label,
        parser_used="sib_pdf",
        is_ocr=False,
    )


def _find_layout_column_bounds(layout_text: str) -> tuple[int, int, dict[int, tuple[int, int]]]:
    """Find character column positions of WITHDRAWALS and DEPOSITS and map row lines."""
    lines = layout_text.splitlines()
    wd_end = 115
    dep_end = 148
    row_amount_cols: dict[int, tuple[int, int]] = {}
    date_line_indices: list[int] = []

    for idx, line in enumerate(lines):
        if "WITHDRAWALS" in line and "DEPOSITS" in line:
            wd_end = line.index("WITHDRAWALS") + len("WITHDRAWALS")
            dep_end = line.index("DEPOSITS") + len("DEPOSITS")
        if re.match(r"^\s*\d{2}-\d{2}-\d{2}\s+", line):
            date_line_indices.append(idx)
            m = re.search(r"([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s*(Cr|Dr)", line, re.IGNORECASE)
            if m:
                row_amount_cols[len(date_line_indices) - 1] = (m.end(1), wd_end)

    return wd_end, dep_end, row_amount_cols


def parse_sib_pdf(
    pdf_path: str | Path,
    is_readonly: bool = False,
    password: str = "",
    default_home_branch: str = "SHILLONG",
) -> ParsedStatement:
    """Parse a South Indian Bank PDF statement and verify running balances, Page Totals, and Grand Total."""
    path = Path(pdf_path)
    reader = _open_sib_reader(path, password=password)
    metadata = _extract_metadata(reader, path, is_readonly=is_readonly, default_home_branch=default_home_branch)

    all_rows: list[RawTransaction] = []
    page_checks: list[PageCheck] = []
    expected_grand_w: Decimal | None = None
    expected_grand_d: Decimal | None = None
    expected_grand_bal: Decimal | None = None

    for page_idx, page in enumerate(reader.pages, start=1):
        tokens: list[tuple[float, float, str]] = []

        def visitor(text, cm, tm, fontDict, fontSize):
            t = text.strip()
            if not t:
                return
            x = cm[0] * tm[4] + cm[4]
            y = cm[3] * tm[5] + cm[5]
            tokens.append((y, x, t))

        page.extract_text(visitor_text=visitor)
        tokens.sort(key=lambda item: (-item[0], item[1]))

        layout_text = page.extract_text(extraction_mode="layout") or ""
        wd_col_end, dep_col_end, layout_row_cols = _find_layout_column_bounds(layout_text)

        # Locate table header Y and Page Total / Grand Total Y
        header_y = 550.0
        header_found = False
        footer_y = 60.0
        expected_page_w: Decimal | None = None
        expected_page_d: Decimal | None = None
        expected_page_bal: Decimal | None = None

        for y, x, t in tokens:
            if not header_found and (("WITHDRAWALS" in t and "DEPOSITS" in t) or t.strip() == "WITHDRAWALS"):
                header_y = y
                header_found = True
            if t.startswith("Page Total") or t.startswith("Grand Total"):
                footer_y = max(footer_y, y)
            m_tot = TOTAL_LINE_RE.match(t)
            if m_tot:
                kind = m_tot.group(1).lower()
                w_val = _to_decimal(m_tot.group(2))
                d_val = _to_decimal(m_tot.group(3))
                b_val = _signed_balance(_to_decimal(m_tot.group(4)), m_tot.group(5))
                if kind == "page total":
                    expected_page_w, expected_page_d, expected_page_bal = w_val, d_val, b_val
                elif kind == "grand total":
                    expected_grand_w, expected_grand_d, expected_grand_bal = w_val, d_val, b_val

        # Fallback: parse Page Total / Grand Total from layout_text in case tokens were split across x
        for line in layout_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("Page Total"):
                nums = re.findall(r"([\d,]+\.\d{2})\s*(Cr|Dr)?", stripped, re.IGNORECASE)
                if len(nums) >= 3:
                    expected_page_w = _to_decimal(nums[0][0])
                    expected_page_d = _to_decimal(nums[1][0])
                    expected_page_bal = _signed_balance(_to_decimal(nums[2][0]), nums[2][1] or "Cr")
            elif stripped.startswith("Grand Total"):
                nums = re.findall(r"([\d,]+\.\d{2})\s*(Cr|Dr)?", stripped, re.IGNORECASE)
                if len(nums) >= 3:
                    expected_grand_w = _to_decimal(nums[0][0])
                    expected_grand_d = _to_decimal(nums[1][0])
                    expected_grand_bal = _signed_balance(_to_decimal(nums[2][0]), nums[2][1] or "Cr")

        # Filter tokens strictly inside the transaction table
        table_tokens = [
            (y, x, t)
            for y, x, t in tokens
            if (footer_y + 2.0) < y < (header_y - 3.0)
            and not t.startswith("Page Total")
            and not t.startswith("Grand Total")
            and not t.startswith("Visit us at")
            and not t.startswith("This is a system generated")
            and not re.match(r"^Page \d+ of \d+$", t)
        ]

        date_anchors = sorted(
            [(y, x, t) for y, x, t in table_tokens if x < 85 and DATE_RE.match(t)],
            key=lambda item: -item[0],
        )

        page_rows: list[RawTransaction] = []
        for idx, (dy, dx, date_str) in enumerate(date_anchors):
            upper_y = dy + 3.5
            lower_y = (date_anchors[idx + 1][0] + 3.5) if idx + 1 < len(date_anchors) else (footer_y + 2.0)

            row_tokens = [
                (y, x, t)
                for y, x, t in table_tokens
                if lower_y < y <= upper_y and not (x < 85 and DATE_RE.match(t))
            ]
            row_tokens.sort(key=lambda item: (-item[0], item[1]))

            particulars_parts: list[str] = []
            chq_no = ""
            amt_val: Decimal | None = None
            bal_val: Decimal | None = None
            bal_type = "Cr"
            is_deposit_guess: bool | None = None

            for ty, tx, tt in row_tokens:
                if 255 <= tx <= 325 and re.match(r"^\d+$", tt):
                    chq_no = tt
                    continue

                m_ab = AMT_BAL_RE.search(tt)
                if tx >= 325 and m_ab:
                    amt_val = _to_decimal(m_ab.group(1))
                    bal_val = _signed_balance(_to_decimal(m_ab.group(2)), m_ab.group(3))
                    bal_type = m_ab.group(3)
                    is_deposit_guess = tx >= 415
                    continue

                if tx >= 325 and tx < 500 and re.match(r"^[\d,]+\.\d{2}$", tt):
                    amt_val = _to_decimal(tt)
                    is_deposit_guess = tx >= 415
                    continue

                if tx >= 480:
                    m_b_only = re.match(r"^([\d,]+\.\d{2})(Cr|Dr)$", tt, re.IGNORECASE)
                    if m_b_only:
                        bal_val = _signed_balance(_to_decimal(m_b_only.group(1)), m_b_only.group(2))
                        bal_type = m_b_only.group(2)
                        continue

                if tx < 255:
                    if m_ab:
                        prefix = tt[: m_ab.start()].strip()
                        if prefix:
                            particulars_parts.append(prefix)
                        amt_val = _to_decimal(m_ab.group(1))
                        bal_val = _signed_balance(_to_decimal(m_ab.group(2)), m_ab.group(3))
                        bal_type = m_ab.group(3)
                        if idx in layout_row_cols:
                            amt_end_col, _ = layout_row_cols[idx]
                            is_deposit_guess = abs(amt_end_col - dep_col_end) < abs(amt_end_col - wd_col_end)
                    else:
                        particulars_parts.append(tt)

            if amt_val is None or bal_val is None:
                continue

            # Determine deposit vs withdrawal (prefer running balance cross-check if prior row exists)
            prev_bal = page_rows[-1].balance if page_rows else (all_rows[-1].balance if all_rows else None)
            if prev_bal is not None:
                if prev_bal + amt_val == bal_val:
                    is_deposit = True
                elif prev_bal - amt_val == bal_val:
                    is_deposit = False
                else:
                    is_deposit = bool(is_deposit_guess)
            else:
                is_deposit = bool(is_deposit_guess)

            withdrawal = Decimal("0.00") if is_deposit else amt_val
            deposit = amt_val if is_deposit else Decimal("0.00")
            try:
                txn_date = datetime.strptime(date_str, "%d-%m-%y").date()
            except ValueError:
                continue
            particulars = _join_particulars(particulars_parts)

            row = RawTransaction(
                txn_id=RawTransaction.make_id(
                    path.name, page_idx, len(all_rows) + len(page_rows) + 1, txn_date, withdrawal, deposit, bal_val, particulars
                ),
                date=txn_date,
                particulars=particulars,
                chq_no=chq_no,
                withdrawal=withdrawal,
                deposit=deposit,
                balance=bal_val,
                balance_type=bal_type,
                page_no=page_idx,
                row_idx=len(all_rows) + len(page_rows) + 1,
                source_file=path.name,
                bank_name=metadata.bank_name,
                account_no=metadata.account_no,
                account_type=metadata.account_type,
                account_label=metadata.account_label,
            )
            page_rows.append(row)

        comp_w = sum((r.withdrawal for r in page_rows), Decimal("0.00"))
        comp_d = sum((r.deposit for r in page_rows), Decimal("0.00"))
        close_b = page_rows[-1].balance if page_rows else None
        page_ok = (
            (expected_page_w is None or comp_w == expected_page_w)
            and (expected_page_d is None or comp_d == expected_page_d)
            and (expected_page_bal is None or close_b == expected_page_bal)
        )
        page_checks.append(
            PageCheck(
                page_no=page_idx,
                computed_w=comp_w,
                expected_w=expected_page_w,
                computed_d=comp_d,
                expected_d=expected_page_d,
                closing_balance=close_b,
                expected_closing_balance=expected_page_bal,
                ok=page_ok,
            )
        )
        all_rows.extend(page_rows)

    # Layer 1: Running balance verification across all rows
    balance_errors: list[str] = []
    for i in range(1, len(all_rows)):
        prev = all_rows[i - 1]
        cur = all_rows[i]
        if prev.balance is not None and cur.balance is not None:
            expected_cur = prev.balance + cur.deposit - cur.withdrawal
            if expected_cur != cur.balance:
                balance_errors.append(
                    f"Page {cur.page_no} Row {cur.row_idx} ({cur.date}): "
                    f"expected balance {expected_cur}, found {cur.balance}"
                )

    total_w = sum((r.withdrawal for r in all_rows), Decimal("0.00"))
    total_d = sum((r.deposit for r in all_rows), Decimal("0.00"))
    final_bal = all_rows[-1].balance if all_rows else None

    grand_w_ok = expected_grand_w is None or total_w == expected_grand_w
    grand_d_ok = expected_grand_d is None or total_d == expected_grand_d
    grand_b_ok = expected_grand_bal is None or final_bal == expected_grand_bal
    if not grand_w_ok:
        balance_errors.append(f"Grand Total withdrawal mismatch: computed {total_w}, expected {expected_grand_w}")
    if not grand_d_ok:
        balance_errors.append(f"Grand Total deposit mismatch: computed {total_d}, expected {expected_grand_d}")
    if not grand_b_ok:
        balance_errors.append(f"Grand Total closing balance mismatch: computed {final_bal}, expected {expected_grand_bal}")

    is_verified = (
        len(all_rows) > 0
        and len(balance_errors) == 0
        and all(pc.ok for pc in page_checks)
        and grand_w_ok
        and grand_d_ok
        and grand_b_ok
    )

    report = ReconciliationReport(
        source_file=path.name,
        txn_count=len(all_rows),
        computed_withdrawals=total_w,
        expected_withdrawals=expected_grand_w,
        computed_deposits=total_d,
        expected_deposits=expected_grand_d,
        closing_balance=final_bal,
        expected_closing_balance=expected_grand_bal,
        page_checks=page_checks,
        balance_errors=balance_errors,
        is_verified=is_verified,
    )
    return ParsedStatement(metadata=metadata, transactions=all_rows, reconciliation=report)
