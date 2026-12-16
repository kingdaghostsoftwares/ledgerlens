"""Generic CSV and Excel (.xlsx) bank statement importer with auto column detection."""

from __future__ import annotations

import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from dateutil import parser as date_parser
import openpyxl

from .models import (
    ParsedStatement,
    RawTransaction,
    ReconciliationReport,
    StatementMetadata,
    make_account_label,
)

HEADER_SYNONYMS = {
    "date": ["date", "txn date", "transaction date", "value date", "posting date", "tran date"],
    "particulars": ["particulars", "narration", "description", "details", "remarks", "transaction remarks", "particular"],
    "chq_no": ["chq no", "chq.no.", "cheque no", "ref no", "utr", "reference", "ref no./cheque no.", "chq/ref no"],
    "withdrawal": ["withdrawals", "withdrawal", "debit", "dr", "debit amount", "withdrawal amt", "withdrawal amt."],
    "deposit": ["deposits", "deposit", "credit", "cr", "credit amount", "deposit amt", "deposit amt."],
    "amount": ["amount", "txn amount", "transaction amount"],
    "dr_cr": ["dr/cr", "type", "cr/dr", "drcr", "transaction type"],
    "balance": ["balance", "closing balance", "running balance", "bal", "available balance"],
}


def _norm_header(val: object) -> str:
    return re.sub(r"[^a-z0-9/\s.]", "", str(val or "").strip().lower()).strip()


def _parse_decimal(val: object) -> Decimal:
    if val is None:
        return Decimal("0.00")
    if isinstance(val, (int, float, Decimal)):
        return Decimal(str(val)).quantize(Decimal("0.01"))
    s = str(val).strip()
    if not s or s in ("-", "--", "NA", "N/A"):
        return Decimal("0.00")
    s = re.sub(r"(Cr|Dr)$", "", s, flags=re.IGNORECASE).strip()
    s = s.replace(",", "").replace("₹", "").replace("INR", "").strip()
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal("0.00")


def _parse_balance(val: object) -> tuple[Decimal | None, str]:
    if val is None:
        return None, "Cr"
    s = str(val).strip()
    if not s:
        return None, "Cr"
    bal_type = "Dr" if s.lower().endswith("dr") or s.startswith("-") else "Cr"
    d = _parse_decimal(s)
    if bal_type == "Dr" and d > 0:
        d = -d
    return d, bal_type


def _parse_date(val: object) -> date | None:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val or "").strip()
    if not s:
        return None
    for fmt in ("%d-%m-%y", "%d-%m-%Y", "%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d", "%d %b %Y", "%d-%b-%Y", "%d-%b-%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    try:
        return date_parser.parse(s, dayfirst=True).date()
    except Exception:
        return None


def _load_raw_grid(file_path: Path) -> list[list[object]]:
    ext = file_path.suffix.lower()
    if ext == ".csv":
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                with file_path.open("r", encoding=enc, newline="") as fh:
                    return [row for row in csv.reader(fh)]
            except UnicodeDecodeError:
                continue
        raise ValueError(f"Could not decode CSV file: {file_path.name}")
    if ext in (".xlsx", ".xlsm"):
        wb = openpyxl.load_workbook(file_path, data_only=True, read_only=True)
        ws = wb.active
        rows = [[cell for cell in row] for row in ws.iter_rows(values_only=True)]
        wb.close()
        return rows
    raise ValueError(f"Unsupported tabular format: {ext}")


def _suggest_mapping(headers: list[str]) -> dict[str, int | None]:
    mapping: dict[str, int | None] = {k: None for k in HEADER_SYNONYMS}
    normed = [_norm_header(h) for h in headers]
    for field, synonyms in HEADER_SYNONYMS.items():
        for idx, h in enumerate(normed):
            if h in synonyms:
                mapping[field] = idx
                break
        if mapping[field] is None:
            for idx, h in enumerate(normed):
                if any(syn in h for syn in synonyms):
                    mapping[field] = idx
                    break
    return mapping


def _find_header_row(grid: list[list[object]]) -> tuple[int, list[str], dict[str, int | None]]:
    best_idx = 0
    best_score = -1
    best_headers: list[str] = []
    best_map: dict[str, int | None] = {}

    for idx, row in enumerate(grid[:30]):
        headers = [str(c or "").strip() for c in row]
        if sum(1 for h in headers if h) < 3:
            continue
        m = _suggest_mapping(headers)
        score = sum(1 for v in m.values() if v is not None)
        if m.get("date") is not None and m.get("particulars") is not None:
            score += 3
        if score > best_score:
            best_score = score
            best_idx = idx
            best_headers = headers
            best_map = m

    return best_idx, best_headers, best_map


def inspect_tabular_headers(file_path: str | Path) -> dict:
    """Inspect a CSV or XLSX file and suggest column mappings plus preview rows."""
    path = Path(file_path)
    grid = _load_raw_grid(path)
    header_idx, headers, suggested = _find_header_row(grid)
    preview = []
    for row in grid[header_idx + 1 : header_idx + 6]:
        preview.append([str(c or "") for c in row])
    return {
        "file_name": path.name,
        "header_row_index": header_idx,
        "headers": headers,
        "suggested_mapping": suggested,
        "preview_rows": preview,
    }


def parse_tabular_file(
    file_path: str | Path,
    column_map: dict[str, int | None] | None = None,
    header_row_index: int | None = None,
    home_branch: str = "SHILLONG",
    bank_name: str = "Imported Bank Statement",
    account_no: str = "",
    account_type: str = "UNKNOWN",
    is_readonly: bool = False,
) -> ParsedStatement:
    """Parse a CSV or XLSX bank statement into a ParsedStatement with running balance checks."""
    path = Path(file_path)
    grid = _load_raw_grid(path)
    auto_idx, headers, auto_map = _find_header_row(grid)
    h_idx = header_row_index if header_row_index is not None else auto_idx
    if h_idx < len(grid):
        headers = [str(c or "").strip() for c in grid[h_idx]]
    cmap = column_map if column_map is not None else auto_map

    date_col = cmap.get("date")
    part_col = cmap.get("particulars")
    if date_col is None or part_col is None:
        raise ValueError(f"Could not detect Date and Particulars columns in {path.name}")

    chq_col = cmap.get("chq_no")
    wd_col = cmap.get("withdrawal")
    dep_col = cmap.get("deposit")
    amt_col = cmap.get("amount")
    drcr_col = cmap.get("dr_cr")
    bal_col = cmap.get("balance")

    transactions: list[RawTransaction] = []
    for r_i, row in enumerate(grid[h_idx + 1 :], start=1):
        if not row or len(row) <= max(date_col, part_col):
            continue
        txn_date = _parse_date(row[date_col])
        if txn_date is None:
            continue
        particulars = re.sub(r"\s{2,}", " ", str(row[part_col] or "").strip())
        if not particulars:
            continue

        chq_no = str(row[chq_col] or "").strip() if chq_col is not None and chq_col < len(row) else ""

        withdrawal = Decimal("0.00")
        deposit = Decimal("0.00")
        if wd_col is not None or dep_col is not None:
            if wd_col is not None and wd_col < len(row):
                withdrawal = abs(_parse_decimal(row[wd_col]))
            if dep_col is not None and dep_col < len(row):
                deposit = abs(_parse_decimal(row[dep_col]))
        elif amt_col is not None and amt_col < len(row):
            amt_raw = _parse_decimal(row[amt_col])
            drcr = str(row[drcr_col] or "").strip().upper() if drcr_col is not None and drcr_col < len(row) else ""
            if drcr in ("CR", "CREDIT", "DEP", "DEPOSIT") or (not drcr and amt_raw > 0):
                deposit = abs(amt_raw)
            else:
                withdrawal = abs(amt_raw)

        bal_val: Decimal | None = None
        bal_type = "Cr"
        if bal_col is not None and bal_col < len(row):
            bal_val, bal_type = _parse_balance(row[bal_col])

        acct_label = make_account_label(bank_name, account_type, account_no, path.name)
        transactions.append(
            RawTransaction(
                txn_id=RawTransaction.make_id(
                    path.name, 1, r_i, txn_date, withdrawal, deposit, bal_val, particulars
                ),
                date=txn_date,
                particulars=particulars,
                chq_no=chq_no,
                withdrawal=withdrawal,
                deposit=deposit,
                balance=bal_val,
                balance_type=bal_type,
                page_no=1,
                row_idx=r_i,
                source_file=path.name,
                bank_name=bank_name,
                account_no=account_no,
                account_type=account_type,
                account_label=acct_label,
            )
        )

    # Running balance check if balance column was provided
    balance_errors: list[str] = []
    has_balance = any(t.balance is not None for t in transactions)
    if has_balance:
        for i in range(1, len(transactions)):
            prev, cur = transactions[i - 1], transactions[i]
            if prev.balance is not None and cur.balance is not None:
                exp = prev.balance + cur.deposit - cur.withdrawal
                if exp != cur.balance:
                    balance_errors.append(
                        f"Row {cur.row_idx} ({cur.date}): expected balance {exp}, found {cur.balance}"
                    )

    total_w = sum((t.withdrawal for t in transactions), Decimal("0.00"))
    total_d = sum((t.deposit for t in transactions), Decimal("0.00"))
    period_from = min((t.date for t in transactions), default=None)
    period_to = max((t.date for t in transactions), default=None)

    meta = StatementMetadata(
        source_file=path.name,
        file_path=str(path),
        bank_name=bank_name,
        account_no=account_no,
        account_holder="",
        ifsc="",
        home_branch=home_branch.upper(),
        period_from=period_from.strftime("%d-%m-%Y") if period_from else "",
        period_to=period_to.strftime("%d-%m-%Y") if period_to else "",
        page_count=1,
        is_readonly=is_readonly,
        account_type=account_type,
        account_label=make_account_label(bank_name, account_type, account_no, path.name),
        parser_used="tabular",
        is_ocr=False,
    )
    report = ReconciliationReport(
        source_file=path.name,
        txn_count=len(transactions),
        computed_withdrawals=total_w,
        expected_withdrawals=None,
        computed_deposits=total_d,
        expected_deposits=None,
        closing_balance=transactions[-1].balance if transactions else None,
        expected_closing_balance=None,
        page_checks=[],
        balance_errors=balance_errors,
        is_verified=len(transactions) > 0 and len(balance_errors) == 0,
        verification_mode="Running Balance Check (Tabular)" if has_balance else "Tabular Row Sum (No Balance Column)",
    )
    return ParsedStatement(metadata=meta, transactions=transactions, reconciliation=report)
