"""Shared parsing, normalization, and reconciliation helpers for all bank parsers."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from pypdf import PdfReader

from .models import PasswordRequiredError, RawTransaction


def open_pypdf_reader(pdf_path: str | Path, password: str = "") -> PdfReader:
    """Open a PDF with pypdf and decrypt when encrypted; raise PasswordRequiredError on failure."""
    path = Path(pdf_path)
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        candidates: list[str] = []
        if password:
            candidates.append(password)
        candidates.append("")
        for cand in candidates:
            try:
                if reader.decrypt(cand):
                    return reader
            except Exception:
                continue
        raise PasswordRequiredError(path.name, "PDF is password-protected. Please enter its password.")
    return reader


def parse_decimal_safe(raw: str | Decimal | int | float | None) -> Decimal | None:
    """Parse a formatted currency string into a 2dp Decimal, returning None if invalid/blank."""
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw.quantize(Decimal("0.01"))
    if isinstance(raw, (int, float)):
        return Decimal(str(raw)).quantize(Decimal("0.01"))
    s = str(raw).strip()
    if not s or s in ("-", "--", "—", "NA", "N/A"):
        return None
    s = re.sub(r"(?:INR|Rs\.?|₹)", "", s, flags=re.IGNORECASE)
    s = s.replace(",", "").replace(" ", "").strip()
    s = re.sub(r"(Cr|Dr|\.|CR|DR)$", "", s).strip()
    if not s:
        return None
    try:
        return Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def parse_balance_safe(raw: str | None) -> tuple[Decimal | None, str]:
    """Parse a balance token into (signed_decimal, 'Cr'|'Dr')."""
    if not raw:
        return None, "Cr"
    s = str(raw).strip()
    if not s:
        return None, "Cr"
    up = s.upper()
    is_dr = up.endswith("DR") or " DR" in up or s.startswith("-")
    val = parse_decimal_safe(s)
    if val is None:
        return None, "Cr"
    if is_dr:
        return -abs(val), "Dr"
    return val, "Cr"


def group_words_into_lines(words: list[dict], y_tol: float = 3.0) -> list[list[dict]]:
    """Group pdfplumber word dicts into visual lines, sorted top-to-bottom and left-to-right."""
    if not words:
        return []
    ordered = sorted(words, key=lambda w: (float(w.get("top", w.get("y", 0.0))), float(w.get("x0", w.get("x", 0.0)))))
    lines: list[list[dict]] = []
    for wd in ordered:
        wy = float(wd.get("top", wd.get("y", 0.0)))
        if not lines or abs(wy - float(lines[-1][0].get("top", lines[-1][0].get("y", 0.0)))) > y_tol:
            lines.append([wd])
        else:
            lines[-1].append(wd)
    for ln in lines:
        ln.sort(key=lambda w: float(w.get("x0", w.get("x", 0.0))))
    return lines


def detect_account_type(text: str) -> str:
    """Detect normalized account type without falsely matching 'CURRENT BALANCE'."""
    up = (text or "").upper()
    if re.search(r"\b(?:OVERDRAFT|SME\s+OD|CASH\s+CREDIT|CC/OD|OD\s+A/C|OD\s+ACCOUNT)\b", up):
        return "OD" if "OVERDRAFT" in up or "OD" in up else "CC"
    if re.search(r"\b(?:LOAN\s+ACCOUNT|TERM\s+LOAN|HOME\s+LOAN|AUTO\s+LOAN|PERSONAL\s+LOAN|LOAN\s+A/C)\b", up):
        return "LOAN"
    if re.search(r"\b(?:SAVING(?:S)?(?:\s+ACCOUNT|\s+A/C|\s+REGULAR|\s+PLUS|\s+BANK)?|SB\s+A/C|SB\s+ACCOUNT)\b", up):
        return "SAVINGS"
    cleaned = re.sub(r"\bCURRENT\s+(?:BALANCE|BAL|DATE|LIMIT|OUTSTANDING|STATUS)\b", "", up)
    if re.search(r"\b(?:SME\s+CURRENT|CURRENT\s+ACCOUNT|CURRENT\s+A/C|CA\s+ACCOUNT|CURRENT\s+DEPOSIT|\bCURRENT\b)\b", cleaned):
        return "CURRENT"
    return "UNKNOWN"


def reconcile_rows(
    rows: list[RawTransaction],
    brought_forward: Decimal | None = None,
    expected_withdrawals: Decimal | None = None,
    expected_deposits: Decimal | None = None,
    expected_closing_balance: Decimal | None = None,
) -> tuple[Decimal, Decimal, Decimal | None, list[str]]:
    """Run row-by-row balance continuity and summary total checks across parsed transactions."""
    bal_errors: list[str] = []
    if brought_forward is not None and rows and rows[0].balance is not None:
        exp0 = brought_forward + rows[0].deposit - rows[0].withdrawal
        if exp0 != rows[0].balance:
            bal_errors.append(
                f"Page {rows[0].page_no} Row {rows[0].row_idx} ({rows[0].date}): "
                f"expected {exp0} from Opening Balance {brought_forward}, found {rows[0].balance}"
            )
    for i in range(1, len(rows)):
        prev, cur = rows[i - 1], rows[i]
        if prev.balance is not None and cur.balance is not None:
            exp = prev.balance + cur.deposit - cur.withdrawal
            if exp != cur.balance:
                bal_errors.append(
                    f"Page {cur.page_no} Row {cur.row_idx} ({cur.date}): expected {exp}, found {cur.balance}"
                )

    tot_w = sum((t.withdrawal for t in rows), Decimal("0.00"))
    tot_d = sum((t.deposit for t in rows), Decimal("0.00"))
    closing = rows[-1].balance if rows else None

    if expected_withdrawals is not None and tot_w != expected_withdrawals:
        bal_errors.append(f"Total Withdrawal mismatch: computed {tot_w}, expected {expected_withdrawals}")
    if expected_deposits is not None and tot_d != expected_deposits:
        bal_errors.append(f"Total Deposit mismatch: computed {tot_d}, expected {expected_deposits}")
    if expected_closing_balance is not None and closing != expected_closing_balance:
        bal_errors.append(f"Closing Balance mismatch: computed {closing}, expected {expected_closing_balance}")

    return tot_w, tot_d, closing, bal_errors
