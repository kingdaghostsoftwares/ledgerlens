"""Parsers for HDFC Bank and IDFC FIRST Bank PDF statements using pdfplumber."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

import pdfplumber
from pypdf import PdfReader

from .models import (
    ParsedStatement,
    PasswordRequiredError,
    RawTransaction,
    ReconciliationReport,
    StatementMetadata,
    make_account_label,
)

DATE_RE = re.compile(r"^(\d{2}[/-]\d{2}[/-]\d{2,4}|\d{2}\s+[A-Za-z]{3}\s+\d{4})$")


def _parse_date(s: str):
    s = s.strip()
    for fmt in ("%d/%m/%y", "%d/%m/%Y", "%d-%m-%Y", "%d-%m-%y", "%d %b %Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _to_dec(s: str) -> Decimal:
    cleaned = re.sub(r"\s+", "", str(s or "")).replace(",", "")
    cleaned = re.sub(r"(Cr|Dr)$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[^\d.\-]", "", cleaned)
    if not cleaned or cleaned in ("-", "."):
        return Decimal("0.00")
    try:
        return Decimal(cleaned).quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal("0.00")


def _parse_bal(s: str) -> tuple[Decimal | None, str]:
    txt = re.sub(r"\s+", "", str(s or ""))
    if not txt:
        return None, "Cr"
    bal_type = "Dr" if txt.upper().endswith("DR") or txt.startswith("-") else "Cr"
    val = _to_dec(txt)
    if bal_type == "Dr" and val > 0:
        val = -val
    return val, bal_type


def _check_pdf_unlocked(pdf_path: str | Path, password: str = "") -> None:
    r = PdfReader(str(pdf_path))
    if r.is_encrypted:
        for cand in ([password] if password else []) + [""]:
            try:
                if r.decrypt(cand):
                    return
            except Exception:
                continue
        raise PasswordRequiredError(Path(pdf_path).name, "Incorrect or missing PDF password")


def is_hdfc_pdf(pdf_path: str | Path, password: str = "") -> bool:
    _check_pdf_unlocked(pdf_path, password)
    try:
        with pdfplumber.open(str(pdf_path), password=password or None) as pdf:
            if not pdf.pages:
                return False
            txt = (pdf.pages[0].extract_text() or "").upper()
            return "HDFC BANK" in txt or "HDFC0" in txt or ("NARRATION" in txt and "WITHDRAWAL AMT" in txt)
    except Exception:
        return False


def is_idfc_pdf(pdf_path: str | Path, password: str = "") -> bool:
    _check_pdf_unlocked(pdf_path, password)
    try:
        with pdfplumber.open(str(pdf_path), password=password or None) as pdf:
            if not pdf.pages:
                return False
            txt = (pdf.pages[0].extract_text() or "").upper()
            return "IDFC FIRST" in txt or "IDFB0" in txt
    except Exception:
        return False


def _detect_acct_type(text_upper: str) -> str:
    if "CASH CREDIT" in text_upper or "CC A/C" in text_upper or "CC ACCOUNT" in text_upper:
        return "CC"
    if "OVERDRAFT" in text_upper or "OD A/C" in text_upper:
        return "OD"
    if "CURRENT" in text_upper:
        return "CURRENT"
    if "SAVING" in text_upper or "SB " in text_upper:
        return "SAVINGS"
    return "UNKNOWN"


def _parse_with_pdfplumber_tables(
    pdf_path: Path,
    bank_name: str,
    parser_name: str,
    password: str,
    is_readonly: bool,
    default_home_branch: str,
) -> ParsedStatement:
    _check_pdf_unlocked(pdf_path, password)
    with pdfplumber.open(str(pdf_path), password=password or None) as pdf:
        full_p1 = pdf.pages[0].extract_text() or ""
        up1 = full_p1.upper()
        acct_no = ""
        for pat in [
            r"ACCOUNT\s*(?:NO|NUMBER)\s*[:\-]?\s*([0-9]{6,20})",
            r"A/C\s*(?:NO)?\s*[:\-]?\s*([0-9]{6,20})",
        ]:
            m = re.search(pat, up1)
            if m:
                acct_no = m.group(1)
                break

        ifsc = ""
        m_ifsc = re.search(r"IFSC\s*(?:CODE)?\s*[:\-]?\s*([A-Z]{4}0[A-Z0-9]{6})", up1)
        if m_ifsc:
            ifsc = m_ifsc.group(1)

        home_branch = default_home_branch.upper()
        m_br = re.search(r"(?:ACCOUNT\s+)?BRANCH\s*[:\-]\s*([A-Z0-9 ,.-]+)", up1)
        if m_br:
            home_branch = m_br.group(1).split("\n")[0].strip()[:40]

        acct_type = _detect_acct_type(up1)
        acct_label = make_account_label(bank_name, acct_type, acct_no, pdf_path.name)

        transactions: list[RawTransaction] = []
        row_counter = 0
        last_col_map: dict[str, int] | None = None

        for page_no, page in enumerate(pdf.pages, start=1):
            tables = page.extract_tables() or []
            for tbl in tables:
                if not tbl:
                    continue
                hdr_idx = -1
                col_map: dict[str, int] = {}
                for ri, row in enumerate(tbl[:5]):
                    cells = [re.sub(r"\s+", " ", str(c or "").strip().lower()) for c in row]
                    joined = " ".join(cells)
                    if "date" in joined and ("narration" in joined or "particular" in joined or "description" in joined or "details" in joined):
                        hdr_idx = ri
                        for ci, h in enumerate(cells):
                            if "date" in h and "value" not in h and "date" not in col_map:
                                col_map["date"] = ci
                            elif any(k in h for k in ("narration", "particular", "description", "details")):
                                col_map["particulars"] = ci
                            elif any(k in h for k in ("chq", "cheque", "ref")):
                                col_map["chq"] = ci
                            elif any(k in h for k in ("withdrawal", "debit")):
                                col_map["wd"] = ci
                            elif any(k in h for k in ("deposit", "credit")):
                                col_map["dep"] = ci
                            elif "balance" in h:
                                col_map["bal"] = ci
                        last_col_map = col_map
                        break
                if hdr_idx < 0:
                    if last_col_map is not None:
                        col_map = last_col_map
                        hdr_idx = -1
                    else:
                        continue
                if "date" not in col_map or "particulars" not in col_map:
                    continue

                for row in tbl[hdr_idx + 1 :]:
                    if not row or len(row) <= max(col_map.values()):
                        continue
                    d_str = str(row[col_map["date"]] or "").strip()
                    txn_date = _parse_date(d_str)
                    if txn_date is None:
                        continue
                    part = re.sub(r"\s+", " ", str(row[col_map["particulars"]] or "").strip())
                    if not part:
                        continue
                    chq = str(row[col_map["chq"]] or "").strip() if "chq" in col_map else ""
                    wd = _to_dec(row[col_map["wd"]]) if "wd" in col_map else Decimal("0.00")
                    dep = _to_dec(row[col_map["dep"]]) if "dep" in col_map else Decimal("0.00")
                    bal, btype = _parse_bal(row[col_map["bal"]]) if "bal" in col_map else (None, "Cr")
                    row_counter += 1
                    transactions.append(
                        RawTransaction(
                            txn_id=RawTransaction.make_id(pdf_path.name, page_no, row_counter, txn_date, wd, dep, bal, part),
                            date=txn_date,
                            particulars=part,
                            chq_no=chq,
                            withdrawal=wd,
                            deposit=dep,
                            balance=bal,
                            balance_type=btype,
                            page_no=page_no,
                            row_idx=row_counter,
                            source_file=pdf_path.name,
                            bank_name=bank_name,
                            account_no=acct_no,
                            account_type=acct_type,
                            account_label=acct_label,
                        )
                    )
            page.flush_cache()

        # Running balance verification
        bal_errors: list[str] = []
        for i in range(1, len(transactions)):
            prev, cur = transactions[i - 1], transactions[i]
            if prev.balance is not None and cur.balance is not None:
                exp = prev.balance + cur.deposit - cur.withdrawal
                if exp != cur.balance:
                    bal_errors.append(f"Row {cur.row_idx} ({cur.date}): expected {exp}, found {cur.balance}")

        tot_w = sum((t.withdrawal for t in transactions), Decimal("0.00"))
        tot_d = sum((t.deposit for t in transactions), Decimal("0.00"))
        period_from = min((t.date for t in transactions), default=None)
        period_to = max((t.date for t in transactions), default=None)

        meta = StatementMetadata(
            source_file=pdf_path.name,
            file_path=str(pdf_path),
            bank_name=bank_name,
            account_no=acct_no,
            account_holder="",
            ifsc=ifsc,
            home_branch=home_branch,
            period_from=period_from.strftime("%d-%m-%Y") if period_from else "",
            period_to=period_to.strftime("%d-%m-%Y") if period_to else "",
            page_count=len(pdf.pages),
            is_readonly=is_readonly,
            account_type=acct_type,
            account_label=acct_label,
            parser_used=parser_name,
            is_ocr=False,
        )
        rep = ReconciliationReport(
            source_file=pdf_path.name,
            txn_count=len(transactions),
            computed_withdrawals=tot_w,
            expected_withdrawals=None,
            computed_deposits=tot_d,
            expected_deposits=None,
            closing_balance=transactions[-1].balance if transactions else None,
            expected_closing_balance=None,
            page_checks=[],
            balance_errors=bal_errors,
            is_verified=len(transactions) > 0 and len(bal_errors) == 0,
            verification_mode=f"Running Balance Check ({bank_name})",
        )
        return ParsedStatement(metadata=meta, transactions=transactions, reconciliation=rep)


def parse_hdfc_pdf(pdf_path: str | Path, password: str = "", is_readonly: bool = False, default_home_branch: str = "SHILLONG") -> ParsedStatement:
    return _parse_with_pdfplumber_tables(Path(pdf_path), "HDFC Bank", "hdfc_pdf", password, is_readonly, default_home_branch)


def parse_idfc_pdf(pdf_path: str | Path, password: str = "", is_readonly: bool = False, default_home_branch: str = "SHILLONG") -> ParsedStatement:
    return _parse_with_pdfplumber_tables(Path(pdf_path), "IDFC FIRST Bank", "idfc_pdf", password, is_readonly, default_home_branch)
