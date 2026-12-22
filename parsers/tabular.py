"""Generic CSV and Excel (.xlsx) bank statement importer with auto column detection."""

from __future__ import annotations

import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from .common import detect_account_type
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
    if re.fullmatch(r"[\d.,+-]+", s):
        return None
    try:
        from dateutil import parser as date_parser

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
        import openpyxl

        wb = openpyxl.load_workbook(file_path, data_only=True, read_only=True)
        try:
            ws = wb.active
            return [[cell for cell in row] for row in ws.iter_rows(values_only=True)]
        finally:
            wb.close()
    raise ValueError(f"Unsupported tabular format: {ext}")


def _suggest_mapping(headers: list[str]) -> dict[str, int | None]:
    mapping: dict[str, int | None] = {k: None for k in HEADER_SYNONYMS}
    normed = [_norm_header(h) for h in headers]
    used_cols: set[int] = set()
    # Pass 1: exact matches across all fields before fuzzy/word-boundary fallback
    for field, synonyms in HEADER_SYNONYMS.items():
        for idx, h in enumerate(normed):
            if idx in used_cols:
                continue
            if h in synonyms:
                mapping[field] = idx
                used_cols.add(idx)
                break
    # Pass 2: word-boundary matches across remaining unmapped fields
    for field, synonyms in HEADER_SYNONYMS.items():
        if mapping[field] is not None:
            continue
        for idx, h in enumerate(normed):
            if idx in used_cols or not h:
                continue
            if any(re.search(rf"\b{re.escape(syn)}\b", h) for syn in synonyms):
                mapping[field] = idx
                used_cols.add(idx)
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


def _detect_acct_type_str(text: str) -> str:
    return detect_account_type(str(text or ""))


def _extract_idfc_tabular_info(
    grid: list[list[object]],
    header_idx: int,
    default_home_branch: str,
) -> dict | None:
    """Detect IDFC FIRST Bank CSV/XLSX statements and extract metadata + 3-layer summary."""
    meta_rows = grid[: max(0, header_idx)]
    top_lines = [" ".join(str(c or "").strip() for c in r if str(c or "").strip()) for r in meta_rows]
    top_upper = "\n".join(top_lines).upper()

    known_keys = {
        "CUSTOMER ID",
        "ACCOUNT NUMBER",
        "ACCOUNT NO",
        "STATEMENT PERIOD",
        "CUSTOMER NAME",
        "ACCOUNT BRANCH",
        "IFSC",
        "IFSC CODE",
        "ACCOUNT TYPE",
        "CKYC ID",
    }
    kv: dict[str, str] = {}
    for row in meta_rows:
        for ci, cell in enumerate(row):
            k_raw = str(cell or "").strip().rstrip(":").strip().upper()
            if k_raw in known_keys and k_raw not in kv:
                val = next(
                    (
                        str(row[j] or "").strip()
                        for j in range(ci + 1, min(ci + 3, len(row)))
                        if str(row[j] or "").strip()
                    ),
                    "",
                )
                if val:
                    kv[k_raw] = val

    summary_map: dict[str, str] = {}
    has_summary_row = False
    for ri, row in enumerate(meta_rows):
        cells_l = [re.sub(r"\s+", " ", str(c or "").strip().lower()) for c in row]
        joined = " ".join(cells_l)
        if "opening balance" in joined and ("total debit" in joined or "total credit" in joined or "closing balance" in joined):
            has_summary_row = True
            val_row = meta_rows[ri + 1] if ri + 1 < len(meta_rows) else []
            for ci, h in enumerate(cells_l):
                if ci >= len(val_row):
                    continue
                v = str(val_row[ci] or "").strip()
                if not v:
                    continue
                if "opening balance" in h:
                    summary_map["opening"] = v
                elif "total debit" in h:
                    summary_map["total_debit"] = v
                elif "total credit" in h:
                    summary_map["total_credit"] = v
                elif "closing balance" in h:
                    summary_map["closing"] = v
            break

    ifsc = kv.get("IFSC", kv.get("IFSC CODE", "")).upper()
    if not ifsc:
        m_if = re.search(r"\b(IDFB0[A-Z0-9]{6})\b", top_upper)
        if m_if:
            ifsc = m_if.group(1)

    is_idfc = (
        ifsc.startswith("IDFB0")
        or "IDFC" in top_upper
        or ("STATEMENT OF ACCOUNT" in top_upper and "CKYC ID" in kv and has_summary_row)
    )
    if not is_idfc:
        return None

    acct_no = re.sub(r"\D", "", kv.get("ACCOUNT NUMBER", kv.get("ACCOUNT NO", "")))
    acct_type = _detect_acct_type_str(kv.get("ACCOUNT TYPE", ""))
    if acct_type == "UNKNOWN":
        acct_type = _detect_acct_type_str(top_upper)

    raw_br = kv.get("ACCOUNT BRANCH", "")
    home_branch = re.sub(r"\bBRANCH\b", "", raw_br, flags=re.IGNORECASE).strip(" .,-:").upper()
    if not home_branch:
        home_branch = default_home_branch.upper()

    account_holder = kv.get("CUSTOMER NAME", "")[:80]

    period_from = ""
    period_to = ""
    per_raw = kv.get("STATEMENT PERIOD", "")
    m_per = re.search(r"([0-9A-Za-z\-/ ]+?)\s+TO\s+([0-9A-Za-z\-/ ]+)", per_raw, re.IGNORECASE)
    if m_per:
        p1_s = m_per.group(1).strip()
        p2_s = m_per.group(2).strip()
        d1 = _parse_date(p1_s)
        d2 = _parse_date(p2_s)
        period_from = d1.strftime("%d-%m-%Y") if d1 else p1_s
        period_to = d2.strftime("%d-%m-%Y") if d2 else p2_s

    bf_val = _parse_balance(summary_map["opening"])[0] if "opening" in summary_map else None
    exp_w = abs(_parse_decimal(summary_map["total_debit"])) if "total_debit" in summary_map else None
    exp_d = abs(_parse_decimal(summary_map["total_credit"])) if "total_credit" in summary_map else None
    exp_close = _parse_balance(summary_map["closing"])[0] if "closing" in summary_map else None

    exp_dr_count: int | None = None
    exp_cr_count: int | None = None
    for row in grid[header_idx + 1 :]:
        row_strs = [str(c or "").strip() for c in row]
        for ci, s in enumerate(row_strs[:2]):
            sl = s.lower()
            if sl == "total":
                nums = [
                    c for c in row_strs[ci + 1 :]
                    if re.fullmatch(r"-?[\d,]+(?:\.\d+)?(?:\s*(?:Cr|Dr))?", c, re.IGNORECASE)
                ]
                if len(nums) >= 2:
                    if exp_w is None:
                        exp_w = abs(_parse_decimal(nums[0]))
                    if exp_d is None:
                        exp_d = abs(_parse_decimal(nums[1]))
            elif "total number of debits" in sl:
                num_s = next((c for c in row_strs[ci + 1 :] if c), "")
                try:
                    exp_dr_count = int(float(num_s.replace(",", "")))
                except ValueError:
                    pass
            elif "total number of credits" in sl:
                num_s = next((c for c in row_strs[ci + 1 :] if c), "")
                try:
                    exp_cr_count = int(float(num_s.replace(",", "")))
                except ValueError:
                    pass

    return {
        "bank_name": "IDFC FIRST Bank",
        "account_no": acct_no,
        "account_holder": account_holder,
        "ifsc": ifsc,
        "home_branch": home_branch,
        "account_type": acct_type,
        "period_from": period_from,
        "period_to": period_to,
        "brought_forward": bf_val,
        "expected_withdrawals": exp_w,
        "expected_deposits": exp_d,
        "expected_closing_balance": exp_close,
        "expected_dr_count": exp_dr_count,
        "expected_cr_count": exp_cr_count,
    }


def inspect_tabular_headers(file_path: str | Path) -> dict:
    """Inspect a CSV or XLSX file and suggest column mappings plus preview rows."""
    path = Path(file_path)
    grid = _load_raw_grid(path)
    header_idx, headers, suggested = _find_header_row(grid)
    idfc_info = _extract_idfc_tabular_info(grid, header_idx, "SHILLONG")
    auto_detected = bool(
        idfc_info
        and suggested.get("date") is not None
        and suggested.get("particulars") is not None
        and suggested.get("withdrawal") is not None
        and suggested.get("deposit") is not None
        and suggested.get("balance") is not None
    )
    detected_metadata = (
        {
            "bank_name": idfc_info["bank_name"],
            "account_no": idfc_info["account_no"],
            "account_type": idfc_info["account_type"],
            "ifsc": idfc_info["ifsc"],
            "home_branch": idfc_info["home_branch"],
            "account_holder": idfc_info["account_holder"],
        }
        if idfc_info
        else {}
    )
    preview = []
    for row in grid[header_idx + 1 : header_idx + 6]:
        preview.append([str(c or "") for c in row])
    return {
        "file_name": path.name,
        "header_row_index": header_idx,
        "headers": headers,
        "suggested_mapping": suggested,
        "preview_rows": preview,
        "auto_detected": auto_detected,
        "detected_metadata": detected_metadata,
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
    idfc_info = _extract_idfc_tabular_info(grid, h_idx, home_branch)
    if idfc_info:
        if not bank_name or bank_name in ("Imported Bank Statement", "Imported Statement"):
            bank_name = idfc_info["bank_name"]
        if not account_no:
            account_no = idfc_info["account_no"]
        if account_type in ("", "UNKNOWN") and idfc_info["account_type"] != "UNKNOWN":
            account_type = idfc_info["account_type"]
        if idfc_info["home_branch"]:
            home_branch = idfc_info["home_branch"]

    if h_idx < len(grid):
        headers = [str(c or "").strip() for c in grid[h_idx]]
    if column_map is not None:
        cmap = column_map
    elif header_row_index is not None and header_row_index != auto_idx:
        cmap = _suggest_mapping(headers)
    else:
        cmap = auto_map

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
    acct_label = make_account_label(bank_name, account_type, account_no, path.name)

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
            raw_amt_s = str(row[amt_col] or "").strip().upper()
            drcr = str(row[drcr_col] or "").strip().upper() if drcr_col is not None and drcr_col < len(row) else ""
            if drcr in ("CR", "C", "CREDIT", "DEP", "DEPOSIT"):
                deposit = abs(amt_raw)
            elif drcr in ("DR", "D", "DEBIT", "WD", "WITHDRAWAL"):
                withdrawal = abs(amt_raw)
            elif raw_amt_s.endswith("CR"):
                deposit = abs(amt_raw)
            elif raw_amt_s.endswith("DR"):
                withdrawal = abs(amt_raw)
            elif amt_raw > 0:
                deposit = abs(amt_raw)
            else:
                withdrawal = abs(amt_raw)

        bal_val: Decimal | None = None
        bal_type = "Cr"
        if bal_col is not None and bal_col < len(row):
            bal_val, bal_type = _parse_balance(row[bal_col])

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

    # Running balance + 3-layer checks
    balance_errors: list[str] = []
    has_balance = any(t.balance is not None for t in transactions)
    bf = idfc_info["brought_forward"] if idfc_info else None
    if bf is not None and transactions and transactions[0].balance is not None:
        exp0 = bf + transactions[0].deposit - transactions[0].withdrawal
        if exp0 != transactions[0].balance:
            balance_errors.append(
                f"Row {transactions[0].row_idx} ({transactions[0].date}): "
                f"expected {exp0} from Opening Balance {bf}, found {transactions[0].balance}"
            )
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
    closing = transactions[-1].balance if transactions else None
    exp_w = idfc_info["expected_withdrawals"] if idfc_info else None
    exp_d = idfc_info["expected_deposits"] if idfc_info else None
    exp_bal = idfc_info["expected_closing_balance"] if idfc_info else None
    exp_dr_c = idfc_info["expected_dr_count"] if idfc_info else None
    exp_cr_c = idfc_info["expected_cr_count"] if idfc_info else None
    if exp_w is not None and total_w != exp_w:
        balance_errors.append(f"Total Debit mismatch: computed {total_w}, expected {exp_w}")
    if exp_d is not None and total_d != exp_d:
        balance_errors.append(f"Total Credit mismatch: computed {total_d}, expected {exp_d}")
    if exp_bal is not None and closing != exp_bal:
        balance_errors.append(f"Closing Balance mismatch: computed {closing}, expected {exp_bal}")
    if exp_dr_c is not None:
        dr_cnt = sum(1 for t in transactions if t.withdrawal > 0)
        if dr_cnt != exp_dr_c:
            balance_errors.append(f"Debit count mismatch: computed {dr_cnt}, expected {exp_dr_c}")
    if exp_cr_c is not None:
        cr_cnt = sum(1 for t in transactions if t.deposit > 0)
        if cr_cnt != exp_cr_c:
            balance_errors.append(f"Credit count mismatch: computed {cr_cnt}, expected {exp_cr_c}")

    period_from = min((t.date for t in transactions), default=None)
    period_to = max((t.date for t in transactions), default=None)
    p_from_str = (idfc_info["period_from"] if idfc_info and idfc_info["period_from"] else "") or (
        period_from.strftime("%d-%m-%Y") if period_from else ""
    )
    p_to_str = (idfc_info["period_to"] if idfc_info and idfc_info["period_to"] else "") or (
        period_to.strftime("%d-%m-%Y") if period_to else ""
    )

    meta = StatementMetadata(
        source_file=path.name,
        file_path=str(path),
        bank_name=bank_name,
        account_no=account_no,
        account_holder=idfc_info["account_holder"] if idfc_info else "",
        ifsc=idfc_info["ifsc"] if idfc_info else "",
        home_branch=home_branch.upper(),
        period_from=p_from_str,
        period_to=p_to_str,
        page_count=1,
        is_readonly=is_readonly,
        account_type=account_type,
        account_label=make_account_label(bank_name, account_type, account_no, path.name),
        parser_used="idfc_tabular" if idfc_info else "tabular",
        is_ocr=False,
    )
    ver_mode = (
        "IDFC 3-Layer (Opening Bal + Running Bal + Summary)"
        if idfc_info
        else ("Running Balance Check (Tabular)" if has_balance else "Tabular Row Sum (No Balance Column)")
    )
    report = ReconciliationReport(
        source_file=path.name,
        txn_count=len(transactions),
        computed_withdrawals=total_w,
        expected_withdrawals=exp_w,
        computed_deposits=total_d,
        expected_deposits=exp_d,
        closing_balance=closing,
        expected_closing_balance=exp_bal,
        page_checks=[],
        balance_errors=balance_errors,
        is_verified=len(transactions) > 0 and len(balance_errors) == 0,
        verification_mode=ver_mode,
        brought_forward=bf,
        expected_dr_count=exp_dr_c,
        expected_cr_count=exp_cr_c,
    )
    return ParsedStatement(metadata=meta, transactions=transactions, reconciliation=report)
