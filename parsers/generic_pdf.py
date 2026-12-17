"""Universal table-aware PDF parser (with automatic offline OCR fallback) for other Indian banks."""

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
from .ocr_engine import ocr_pdf_pages

DATE_TOKEN_RE = re.compile(r"^(\d{2}[/-]\d{2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{2}\s+[A-Za-z]{3}\s+\d{2,4})$")
_DATE_PREFIX_RE = re.compile(
    r"^(\d{2}[/-]\d{2}[/-]\d{2})(?=\d{2}:)"
    r"|^(\d{2}[/-]\d{2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{2}\s+[A-Za-z]{3}\s+\d{2,4})(?=[\s/]|$)"
)
NUM_TOKEN_RE = re.compile(r"^-?[\d,]+\.\d{2}(?:\s*(?:Cr|Dr))?$", re.IGNORECASE)


def _parse_date(s: str):
    s = s.strip()
    for fmt in ("%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d-%m-%y", "%Y-%m-%d", "%d %b %Y", "%d %b %y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _parse_leading_date(s: str):
    t = (s or "").strip()
    dt = _parse_date(t)
    if dt is not None:
        return dt
    m = _DATE_PREFIX_RE.match(t)
    if m:
        cand = next((g for g in m.groups() if g), "")
        if cand:
            return _parse_date(cand)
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


def _detect_bank_and_type(
    text_upper: str,
    filename: str,
    header_footer_upper: str = "",
) -> tuple[str, str]:
    bank_rules = [
        ("IDFC FIRST", "IDFC FIRST Bank"),
        ("ICICI", "ICICI Bank"),
        ("AXIS BANK", "Axis Bank"),
        ("KOTAK", "Kotak Mahindra Bank"),
        ("CANARA", "Canara Bank"),
        ("PUNJAB NATIONAL", "Punjab National Bank"),
        ("FEDERAL BANK", "Federal Bank"),
        ("INDUSIND", "IndusInd Bank"),
        ("YES BANK", "Yes Bank"),
        ("BANDHAN", "Bandhan Bank"),
        ("BANK OF BARODA", "Bank of Baroda"),
        ("UNION BANK", "Union Bank"),
        ("HDFC BANK", "HDFC Bank"),
        ("IDFC", "IDFC FIRST Bank"),
        ("HDFC", "HDFC Bank"),
        ("STATE BANK OF INDIA", "State Bank of India"),
        ("SOUTH INDIAN", "South Indian Bank"),
    ]
    bank = "Imported PDF Bank"
    for target in (header_footer_upper, text_upper):
        if not target:
            continue
        for kw, name in bank_rules:
            if kw in target:
                bank = name
                break
        if bank != "Imported PDF Bank":
            break

    acct_type = "UNKNOWN"
    if "CASH CREDIT" in text_upper or "CC A/C" in text_upper:
        acct_type = "CC"
    elif "OVERDRAFT" in text_upper or "OD A/C" in text_upper:
        acct_type = "OD"
    elif "CURRENT" in text_upper:
        acct_type = "CURRENT"
    elif "SAVING" in text_upper:
        acct_type = "SAVINGS"
    return bank, acct_type


def parse_generic_pdf(
    pdf_path: str | Path,
    password: str = "",
    ocr_cache_dir: str | Path | None = None,
    is_readonly: bool = False,
    default_home_branch: str = "SHILLONG",
) -> ParsedStatement:
    """Parse any bank statement PDF using pdfplumber tables/words with automatic OCR fallback."""
    path = Path(pdf_path)
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        ok = False
        for cand in ([password] if password else []) + [""]:
            try:
                if reader.decrypt(cand):
                    ok = True
                    break
            except Exception:
                continue
        if not ok:
            raise PasswordRequiredError(path.name, "Incorrect or missing PDF password")

    # Gather words from pdfplumber; if none exist, fall back to offline OCR
    pages_words: list[list[dict]] = []
    full_texts: list[str] = []
    page_heights: list[float] = []
    with pdfplumber.open(str(path), password=password or None) as pdf:
        page_count = len(pdf.pages)
        for p in pdf.pages:
            t = p.extract_text() or ""
            full_texts.append(t)
            page_heights.append(float(p.height or 842.0))
            words = p.extract_words(keep_blank_chars=False) or []
            pages_words.append(
                [
                    {"x": w["x0"], "x2": w["x1"], "y": w["top"], "y2": w["bottom"], "text": w["text"]}
                    for w in words
                ]
            )
            p.flush_cache()

    used_ocr = False
    if sum(len(pw) for pw in pages_words) < 10:
        ocr_pages, _ = ocr_pdf_pages(path, password=password, cache_dir=ocr_cache_dir, scale=3.0)
        used_ocr = True
        pages_words = [pg["boxes"] for pg in ocr_pages]
        page_heights = [float(pg.get("height") or 842.0) for pg in ocr_pages]
        full_texts = [" ".join(b["text"] for b in pg["boxes"]) for pg in ocr_pages]

    combined_upper = "\n".join(full_texts[:2]).upper()
    hf_parts: list[str] = []
    for p_words, ph in zip(pages_words[:2], page_heights[:2]):
        hf_parts.append(
            " ".join(w["text"] for w in p_words if w["y"] <= ph * 0.35 or w["y"] >= ph * 0.85)
        )
    header_footer_upper = "\n".join(hf_parts).upper()

    bank_name, acct_type = _detect_bank_and_type(combined_upper, path.name, header_footer_upper=header_footer_upper)
    acct_no = ""
    m_ac = re.search(r"A/?C\s*(?:NO|NUMBER)?\s*[:\-]?\s*([0-9]{6,20})", combined_upper)
    if m_ac:
        acct_no = m_ac.group(1)
    ifsc = ""
    m_ifsc = re.search(r"IFSC\s*(?:CODE)?\s*[:\-]?\s*([A-Z]{4}0[A-Z0-9]{6})", header_footer_upper or combined_upper)
    if not m_ifsc and header_footer_upper:
        m_ifsc = re.search(r"([A-Z]{4}0[A-Z0-9]{6})", header_footer_upper)
    if not m_ifsc:
        m_ifsc = re.search(r"([A-Z]{4}0[A-Z0-9]{6})", combined_upper)
    if m_ifsc:
        ifsc = m_ifsc.group(1)

    acct_label = make_account_label(bank_name, acct_type, acct_no, path.name)

    transactions: list[RawTransaction] = []
    row_counter = 0

    for page_no, words in enumerate(pages_words, start=1):
        if not words:
            continue
        # Detect header y and column centers for Date, Particulars, Debit/Withdrawal, Credit/Deposit, Balance
        words_sorted = sorted(words, key=lambda w: (round(w["y"] / 4.0), w["x"]))
        # Group into horizontal lines
        lines: list[list[dict]] = []
        for w in words_sorted:
            if not lines or abs(w["y"] - lines[-1][0]["y"]) > 5.0:
                lines.append([w])
            else:
                lines[-1].append(w)

        col_wd_x: float | None = None
        col_dep_x: float | None = None
        col_bal_x: float | None = None
        header_y = -1.0

        for line in lines:
            joined = " ".join(w["text"].lower() for w in line)
            if "date" in joined and any(k in joined for k in ("debit", "withdrawal", "credit", "deposit", "balance")):
                header_y = max(w["y2"] for w in line)
                for w in line:
                    wl = w["text"].lower()
                    cx = (w["x"] + w["x2"]) / 2.0
                    if any(k in wl for k in ("debit", "withdrawal")) or wl in ("dr", "dr."):
                        col_wd_x = cx
                    elif any(k in wl for k in ("credit", "deposit")) or wl in ("cr", "cr."):
                        col_dep_x = cx
                    elif "balance" in wl:
                        col_bal_x = cx
                break

        # Anchor transactions on date tokens at x < 140 below header_y
        date_lines = []
        for li, line in enumerate(lines):
            if line[0]["y"] <= header_y:
                continue
            first = line[0]["text"].strip()
            if line[0]["x"] < 140:
                dt = _parse_leading_date(first)
                if dt is not None:
                    date_lines.append((li, dt))

        for di, (li, txn_date) in enumerate(date_lines):
            end_li = date_lines[di + 1][0] if di + 1 < len(date_lines) else len(lines)
            chunk = [w for line in lines[li:end_li] for w in line]
            # Extract numeric tokens at right side
            num_toks = [w for w in chunk if NUM_TOKEN_RE.match(w["text"].strip()) and w["x"] > 260]
            num_toks.sort(key=lambda w: w["x"])

            part_words = [
                w["text"]
                for w in chunk
                if w not in num_toks and not DATE_TOKEN_RE.match(w["text"].strip())
            ]
            particulars = re.sub(r"\s+", " ", " ".join(part_words)).strip()
            if not particulars or not num_toks:
                continue

            bal: Decimal | None = None
            btype = "Cr"
            wd = Decimal("0.00")
            dep = Decimal("0.00")

            if len(num_toks) >= 2:
                bal_tok = num_toks[-1]
                bal_str = bal_tok["text"].strip()
                suffix_word = None
                for w in chunk:
                    if w is bal_tok:
                        continue
                    wt = w["text"].strip()
                    if wt.upper() in ("DR", "CR") and abs(w["y"] - bal_tok["y"]) <= 4.5 and w["x"] > bal_tok["x2"] - 2.0:
                        bal_str = f"{bal_str} {wt}"
                        suffix_word = w
                        break
                if suffix_word is not None:
                    part_words = [
                        w["text"]
                        for w in chunk
                        if w not in num_toks and w is not suffix_word and not DATE_TOKEN_RE.match(w["text"].strip())
                    ]
                    particulars = re.sub(r"\s+", " ", " ".join(part_words)).strip()
                bal, btype = _parse_bal(bal_str)
                amt_tok = num_toks[-2]
                amt = _to_dec(amt_tok["text"])
                prev_bal = transactions[-1].balance if transactions else None
                if prev_bal is not None and bal is not None:
                    if prev_bal + amt == bal:
                        dep = amt
                    elif prev_bal - amt == bal:
                        wd = amt
                    elif col_wd_x and col_dep_x:
                        cx = (amt_tok["x"] + amt_tok["x2"]) / 2.0
                        if abs(cx - col_dep_x) < abs(cx - col_wd_x):
                            dep = amt
                        else:
                            wd = amt
                elif col_wd_x and col_dep_x:
                    cx = (amt_tok["x"] + amt_tok["x2"]) / 2.0
                    if abs(cx - col_dep_x) < abs(cx - col_wd_x):
                        dep = amt
                    else:
                        wd = amt
                else:
                    wd = amt
            else:
                # Single numeric token -> could be amount or balance; skip ambiguous
                continue

            row_counter += 1
            transactions.append(
                RawTransaction(
                    txn_id=RawTransaction.make_id(path.name, page_no, row_counter, txn_date, wd, dep, bal, particulars),
                    date=txn_date,
                    particulars=particulars,
                    chq_no="",
                    withdrawal=wd,
                    deposit=dep,
                    balance=bal,
                    balance_type=btype,
                    page_no=page_no,
                    row_idx=row_counter,
                    source_file=path.name,
                    bank_name=bank_name,
                    account_no=acct_no,
                    account_type=acct_type,
                    account_label=acct_label,
                )
            )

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
        source_file=path.name,
        file_path=str(path),
        bank_name=bank_name,
        account_no=acct_no,
        account_holder="",
        ifsc=ifsc,
        home_branch=default_home_branch.upper(),
        period_from=period_from.strftime("%d-%m-%Y") if period_from else "",
        period_to=period_to.strftime("%d-%m-%Y") if period_to else "",
        page_count=page_count,
        is_readonly=is_readonly,
        account_type=acct_type,
        account_label=acct_label,
        parser_used="generic_pdf_ocr" if used_ocr else "generic_pdf",
        is_ocr=used_ocr,
    )
    rep = ReconciliationReport(
        source_file=path.name,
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
        verification_mode="Universal PDF + Running Balance" + (" (OCR)" if used_ocr else ""),
    )
    return ParsedStatement(metadata=meta, transactions=transactions, reconciliation=rep)
