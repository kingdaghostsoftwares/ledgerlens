"""Federal Bank PDF statement parser (Savings, Current, OD/CC) with 3-layer verification and OCR fallback."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

import pdfplumber
from pypdf import PdfReader

from .common import open_pypdf_reader
from .detect_utils import extract_pdf_header_footer
from .models import (
    ParsedStatement,
    PasswordRequiredError,
    RawTransaction,
    ReconciliationReport,
    StatementMetadata,
    make_account_label,
)
from .ocr_engine import ocr_pdf_pages

_DATE_FORMATS = ("%d-%m-%Y", "%d/%m/%Y", "%d-%m-%y", "%d/%m/%y", "%d-%b-%Y", "%d %b %Y")
_DATE_TOKEN_RE = re.compile(r"^(\d{2}[/-]\d{2}[/-]\d{2,4}|\d{2}[-\s][A-Za-z]{3}[-\s]\d{4})$")
_NUM_TOKEN_RE = re.compile(r"^-?[\d,]+\.\d{2}(?:\s*(?:Cr|Dr))?$", re.IGNORECASE)
_EXACT_TWO_DEC_RE = re.compile(r"^[\d,]+\.\d{2}$")
_FEDERAL_STOP_LINE_RE = re.compile(
    r"^(?:GRAND\s+TOTAL|TOTAL\b|PAGE\s+\d+|THE\s+FEDERAL\s+BANK|FEDERAL\s+BANK\s+LTD|THIS\s+IS\s+A\s+(?:SYSTEM|COMPUTER))",
    re.IGNORECASE,
)


def _check_pdf_unlocked(pdf_path: str | Path, password: str = "") -> None:
    open_pypdf_reader(pdf_path, password=password)


def _parse_date(s: str):
    cleaned = re.sub(r"\s+", " ", str(s or "").strip())
    if not cleaned:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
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


def _parse_bal(bal_str: str, type_str: str = "") -> tuple[Decimal | None, str]:
    raw_bal = re.sub(r"\s+", "", str(bal_str or ""))
    raw_type = re.sub(r"\s+", "", str(type_str or "")).upper()
    if not raw_bal:
        return None, "Cr"

    if raw_type in ("DR", "D") or raw_bal.upper().endswith("DR") or raw_bal.startswith("-"):
        bal_type = "Dr"
    elif raw_type in ("CR", "C") or raw_bal.upper().endswith("CR"):
        bal_type = "Cr"
    else:
        bal_type = "Cr"

    val = _to_dec(raw_bal)
    if bal_type == "Dr" and val > Decimal("0.00"):
        val = -val
    elif bal_type == "Cr" and val < Decimal("0.00"):
        bal_type = "Dr"
    return val, bal_type


def _join_particulars(lines: list[str]) -> str:
    """Join wrapped narration lines without breaking slash- or hyphen-joined tokens."""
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


def _detect_federal_acct_type(raw_type: str) -> str:
    up = raw_type.upper()
    if "CASH CREDIT" in up or re.search(r"\bCC\b", up):
        return "CC"
    if "OVERDRAFT" in up or re.search(r"\bOD\b", up) or re.search(r"\bODE\b", up):
        return "OD"
    if "LOAN" in up:
        return "LOAN"
    if "CURRENT" in up or re.search(r"\bCA\b", up):
        return "CURRENT"
    if "SAVING" in up or re.search(r"\bSB\b", up):
        return "SAVINGS"
    return "UNKNOWN"


def is_federal_pdf(pdf_path: str | Path, password: str = "") -> bool:
    """Return True if page-1 header/footer identifies a Federal Bank statement."""
    _check_pdf_unlocked(pdf_path, password)
    try:
        hdr_txt, ftr_txt, _ = extract_pdf_header_footer(pdf_path, password=password)
        hf_upper = f"{hdr_txt}\n{ftr_txt}".upper()
        return (
            "FEDERAL BANK" in hf_upper
            or "FEDERALBANK.CO.IN" in hf_upper
            or "THE FEDERAL BANK" in hf_upper
            or "FDRL0" in hf_upper
        )
    except Exception:
        return False


def _extract_federal_metadata(
    page1,
    pdf_path: Path,
    page_count: int,
    is_readonly: bool,
    default_home_branch: str,
    is_ocr: bool = False,
    ocr_page1_boxes: list[dict] | None = None,
) -> StatementMetadata:
    w = float(page1.width)
    h = float(page1.height)

    header_bottom = min(315.0, h * 0.42)
    try:
        found_tables = page1.find_tables() or []
        if found_tables:
            tbl_top = float(found_tables[0].bbox[1])
            if 120.0 <= tbl_top <= h * 0.65:
                header_bottom = tbl_top
    except Exception:
        pass

    if is_ocr and ocr_page1_boxes:
        mid_x = w * 0.48
        left_lines: list[str] = []
        right_lines: list[str] = []
        full_lines: list[str] = []
        for side_boxes, target in (
            ([b for b in ocr_page1_boxes if b["y"] < header_bottom and b["x"] < mid_x], left_lines),
            ([b for b in ocr_page1_boxes if b["y"] < header_bottom and b["x"] >= mid_x], right_lines),
            ([b for b in ocr_page1_boxes if b["y"] < header_bottom], full_lines),
        ):
            side_boxes.sort(key=lambda b: (round(b["y"] / 5.0), b["x"]))
            cur_y: float | None = None
            parts: list[str] = []
            for b in side_boxes:
                if cur_y is None or abs(b["y"] - cur_y) > 6.0:
                    if parts:
                        target.append(" ".join(parts))
                    cur_y = b["y"]
                    parts = [b["text"]]
                else:
                    parts.append(b["text"])
            if parts:
                target.append(" ".join(parts))
        left_txt = "\n".join(left_lines)
        right_txt = "\n".join(right_lines)
        full_hdr = "\n".join(full_lines)
    else:
        mid_x = w * 0.48
        left_txt = page1.crop((0, 0, mid_x, header_bottom)).extract_text(layout=True) or ""
        right_txt = page1.crop((mid_x, 0, w, header_bottom)).extract_text(layout=True) or ""
        full_hdr = page1.crop((0, 0, w, header_bottom)).extract_text() or ""

    holder = ""
    m_name = re.search(r"NAME\s*[:\-]\s*([^\n]+)", left_txt, re.IGNORECASE)
    if m_name:
        holder = re.sub(r"\s{2,}", " ", m_name.group(1)).strip()

    acct_type = "UNKNOWN"
    m_type = re.search(r"TYPE\s+OF\s+ACCOUNT\s*[:\-]\s*([^\n]+)", left_txt, re.IGNORECASE)
    if m_type:
        acct_type = _detect_federal_acct_type(m_type.group(1))
    if acct_type == "UNKNOWN":
        acct_type = _detect_federal_acct_type(full_hdr)

    ifsc = ""
    m_ifsc = re.search(r"IFSC\s*[:\-]?\s*([A-Z]{4}0[A-Z0-9]{6})", left_txt, re.IGNORECASE)
    if not m_ifsc:
        m_ifsc = re.search(r"\b(FDRL0[A-Z0-9]{6})\b", full_hdr, re.IGNORECASE)
    if m_ifsc:
        ifsc = m_ifsc.group(1).upper()

    home_branch = default_home_branch.upper()
    m_br = re.search(r"BRANCH\s+NAME\s*[:\-]\s*([^\n]+)", right_txt, re.IGNORECASE)
    if m_br:
        br_val = re.sub(r"\s{2,}", " ", m_br.group(1)).strip().upper()
        if br_val:
            home_branch = br_val

    branch_code = ""
    m_bid = re.search(r"BRANCH\s+(?:[A-Z0-9]+\s+)?ID\s*[:\-]\s*([A-Z0-9]+)", right_txt, re.IGNORECASE)
    if m_bid:
        branch_code = m_bid.group(1).strip()

    acct_no = ""
    m_ac = re.search(
        r"(?:ACCOUNT\s*(?:NUMBER|NO\.?)|A/?C\s*(?:NUMBER|NO\.?))\s*[:\-]\s*([A-Z0-9]{6,20})",
        right_txt,
        re.IGNORECASE,
    )
    if not m_ac:
        m_ac = re.search(
            r"(?:ACCOUNT\s*(?:NUMBER|NO\.?)|A/?C\s*(?:NUMBER|NO\.?))\s*[:\-]\s*([A-Z0-9]{6,20})",
            full_hdr,
            re.IGNORECASE,
        )
    if m_ac:
        acct_no = m_ac.group(1).strip()

    period_from = ""
    period_to = ""
    m_per = re.search(
        r"STATEMENT\s+OF\s+ACCOUNT\s+FOR\s+THE\s+PERIOD\s+(\d{2}[/-]\d{2}[/-]\d{4})\s+TO\s+(\d{2}[/-]\d{2}[/-]\d{4})",
        full_hdr,
        re.IGNORECASE,
    )
    if m_per:
        period_from, period_to = m_per.group(1), m_per.group(2)

    acct_label = make_account_label("Federal Bank", acct_type, acct_no, pdf_path.name)
    return StatementMetadata(
        source_file=pdf_path.name,
        file_path=str(pdf_path),
        bank_name="Federal Bank",
        account_no=acct_no,
        account_holder=holder,
        ifsc=ifsc,
        home_branch=home_branch,
        period_from=period_from,
        period_to=period_to,
        page_count=page_count,
        is_readonly=is_readonly,
        account_type=acct_type,
        account_label=acct_label,
        branch_code=branch_code,
        parser_used="federal_pdf_ocr" if is_ocr else "federal_pdf",
        is_ocr=is_ocr,
    )


def _map_federal_columns(header_row: list) -> dict[str, int] | None:
    cells = [re.sub(r"\s+", " ", str(c or "").strip().lower()) for c in header_row]
    joined = " ".join(cells)
    if "date" not in joined or not any(k in joined for k in ("particular", "narration", "description")):
        return None

    col_map: dict[str, int] = {}
    for ci, h in enumerate(cells):
        if "date" in h and "value" not in h and "date" not in col_map:
            col_map["date"] = ci
        elif any(k in h for k in ("particular", "narration", "description")):
            col_map["particulars"] = ci
        elif "tran" in h and "id" not in h and "tran_type" not in col_map:
            col_map["tran_type"] = ci
        elif "cheque" in h or "chq" in h:
            col_map["chq"] = ci
        elif "withdrawal" in h or "debit" in h:
            col_map["wd"] = ci
        elif "deposit" in h or "credit" in h:
            col_map["dep"] = ci
        elif "cr/dr" in h or ("balance" in h and "type" in h):
            col_map["bal_type"] = ci
        elif "balance" in h:
            col_map["bal"] = ci

    if "date" not in col_map or "particulars" not in col_map:
        return None

    # Handle anonymized/non-standard Tran Type header between particulars and cheque/id columns
    if "tran_type" not in col_map and "chq" in col_map and (col_map["chq"] - col_map["particulars"]) >= 3:
        col_map["tran_type"] = col_map["particulars"] + 1
    return col_map


def _parse_via_words_or_ocr(
    pages_words: list[list[dict]],
    pdf_path: Path,
    metadata: StatementMetadata,
) -> tuple[list[RawTransaction], Decimal | None, Decimal | None, Decimal | None]:
    """Fallback parser using coordinate word lines (supports borderless or OCR Federal Bank PDFs)."""
    all_rows: list[RawTransaction] = []
    brought_forward: Decimal | None = None
    expected_w: Decimal | None = None
    expected_d: Decimal | None = None
    row_counter = 0
    col_wd_x: float | None = None
    col_dep_x: float | None = None

    for page_no, words in enumerate(pages_words, start=1):
        if not words:
            continue
        words_sorted = sorted(words, key=lambda w: (round(w["y"] / 4.0), w["x"]))
        lines: list[list[dict]] = []
        for w in words_sorted:
            if not lines or abs(w["y"] - lines[-1][0]["y"]) > 5.0:
                lines.append([w])
            else:
                lines[-1].append(w)

        header_y = -1.0
        for line in lines:
            joined = " ".join(w["text"].lower() for w in line)
            if "date" in joined and any(k in joined for k in ("withdrawal", "debit", "deposit", "credit", "balance")):
                header_y = max(w["y2"] for w in line)
                for w in line:
                    wl = w["text"].lower()
                    cx = (w["x"] + w["x2"]) / 2.0
                    if any(k in wl for k in ("withdrawal", "debit")):
                        col_wd_x = cx
                    elif any(k in wl for k in ("deposit", "credit")):
                        col_dep_x = cx
                break

        # Check Opening Balance / Grand Total lines
        for line in lines:
            joined = " ".join(w["text"] for w in line)
            up = joined.upper()
            if ("OPENING BALANCE" in up or "BROUGHT FORWARD" in up) and brought_forward is None:
                nums = [w["text"] for w in line if _NUM_TOKEN_RE.match(w["text"].strip())]
                btype = "DR" if "DR" in up.split()[-2:] else "CR"
                if nums:
                    brought_forward, _ = _parse_bal(nums[-1], btype)
            elif "GRAND TOTAL" in up:
                nums = [w["text"].strip() for w in line if re.match(r"^[\d,]+\.\d{1,2}$", w["text"].strip())]
                if len(nums) >= 2:
                    if _EXACT_TWO_DEC_RE.match(nums[0]):
                        expected_w = _to_dec(nums[0])
                    if _EXACT_TWO_DEC_RE.match(nums[1]):
                        expected_d = _to_dec(nums[1])

        date_lines: list[tuple[int, object]] = []
        for li, line in enumerate(lines):
            if line[0]["y"] <= header_y:
                continue
            first = line[0]["text"].strip()
            if line[0]["x"] < 120 and _DATE_TOKEN_RE.match(first):
                dt = _parse_date(first)
                if dt is not None:
                    date_lines.append((li, dt))

        for di, (li, txn_date) in enumerate(date_lines):
            end_li = date_lines[di + 1][0] if di + 1 < len(date_lines) else len(lines)
            # Stop before standalone GRAND TOTAL / TOTAL / PAGE / FEDERAL / footer lines
            clean_chunk: list[dict] = []
            for ln in lines[li:end_li]:
                ln_up = " ".join(w["text"] for w in ln).strip().upper()
                if _FEDERAL_STOP_LINE_RE.match(ln_up):
                    break
                clean_chunk.extend(ln)

            num_toks = [w for w in clean_chunk if _NUM_TOKEN_RE.match(w["text"].strip()) and w["x"] > 340]
            num_toks.sort(key=lambda w: w["x"])
            part_words = [
                w["text"]
                for w in clean_chunk
                if w not in num_toks
                and not _DATE_TOKEN_RE.match(w["text"].strip())
                and w["x"] < 340
                and w["text"].upper() not in ("CR", "DR")
            ]
            particulars = _join_particulars(part_words) or "TRANSACTION"
            if len(num_toks) < 2:
                continue

            btype_hint = ""
            if any(w["text"].upper() == "DR" and w["x"] > 500 for w in clean_chunk):
                btype_hint = "DR"
            elif any(w["text"].upper() == "CR" and w["x"] > 500 for w in clean_chunk):
                btype_hint = "CR"

            bal, btype = _parse_bal(num_toks[-1]["text"], btype_hint)
            wd = Decimal("0.00")
            dep = Decimal("0.00")
            amt_tok = num_toks[-2]
            if len(num_toks) >= 3:
                amt_cands = num_toks[:-1]
                non_zero = [t for t in amt_cands if _to_dec(t["text"]) > Decimal("0.00")]
                if non_zero:
                    amt_tok = non_zero[0]
            amt = _to_dec(amt_tok["text"])

            prev_bal = all_rows[-1].balance if all_rows else brought_forward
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

            row_counter += 1
            all_rows.append(
                RawTransaction(
                    txn_id=RawTransaction.make_id(
                        pdf_path.name, page_no, row_counter, txn_date, wd, dep, bal, particulars
                    ),
                    date=txn_date,
                    particulars=particulars,
                    chq_no="",
                    withdrawal=wd,
                    deposit=dep,
                    balance=bal,
                    balance_type=btype,
                    page_no=page_no,
                    row_idx=row_counter,
                    source_file=pdf_path.name,
                    bank_name=metadata.bank_name,
                    account_no=metadata.account_no,
                    account_type=metadata.account_type,
                    account_label=metadata.account_label,
                )
            )

    return all_rows, brought_forward, expected_w, expected_d


def parse_federal_pdf(
    pdf_path: str | Path,
    password: str = "",
    ocr_cache_dir: str | Path | None = None,
    is_readonly: bool = False,
    default_home_branch: str = "SHILLONG",
) -> ParsedStatement:
    """Parse a Federal Bank PDF statement (table extraction first, with OCR fallback) and verify balances."""
    path = Path(pdf_path)
    _check_pdf_unlocked(path, password)

    all_rows: list[RawTransaction] = []
    brought_forward: Decimal | None = None
    expected_w: Decimal | None = None
    expected_d: Decimal | None = None
    pages_words: list[list[dict]] = []
    used_ocr = False

    with pdfplumber.open(str(path), password=password or None) as pdf:
        page_count = len(pdf.pages)
        if not pdf.pages:
            raise ValueError("Empty Federal Bank PDF")

        p1 = pdf.pages[0]
        p1_words = p1.extract_words(keep_blank_chars=False) or []
        ocr_pages_data: list[dict] | None = None

        if len(p1_words) < 10:
            ocr_pages_data, _ = ocr_pdf_pages(path, password=password, cache_dir=ocr_cache_dir, scale=3.0)
            used_ocr = True
            pages_words = [pg["boxes"] for pg in ocr_pages_data]
            metadata = _extract_federal_metadata(
                p1,
                path,
                page_count,
                is_readonly=is_readonly,
                default_home_branch=default_home_branch,
                is_ocr=True,
                ocr_page1_boxes=ocr_pages_data[0]["boxes"] if ocr_pages_data else None,
            )
        else:
            metadata = _extract_federal_metadata(
                p1,
                path,
                page_count,
                is_readonly=is_readonly,
                default_home_branch=default_home_branch,
                is_ocr=False,
            )

        if not used_ocr:
            last_col_map: dict[str, int] | None = None
            row_counter = 0

            for page_no, page in enumerate(pdf.pages, start=1):
                tables = page.extract_tables() or []
                for tbl in tables:
                    if not tbl:
                        continue

                    hdr_idx = -1
                    col_map: dict[str, int] | None = None
                    for ri, row in enumerate(tbl[:5]):
                        mapped = _map_federal_columns(row)
                        if mapped is not None:
                            col_map = mapped
                            last_col_map = mapped
                            hdr_idx = ri
                            break

                    if col_map is None:
                        if last_col_map is not None:
                            col_map = last_col_map
                            hdr_idx = -1
                        else:
                            continue

                    for row in tbl[hdr_idx + 1 :]:
                        if not row or len(row) <= max(col_map.values()):
                            continue

                        d_raw = str(row[col_map["date"]] or "").strip()
                        part_raw = str(row[col_map["particulars"]] or "").strip()
                        part_lines = [ln.strip() for ln in part_raw.splitlines() if ln.strip()]
                        particulars = _join_particulars(part_lines)
                        part_up = particulars.upper()

                        # Opening Balance row (dated or undated)
                        if (
                            ("OPENING BALANCE" in part_up or "BROUGHT FORWARD" in part_up)
                            and (
                                not d_raw
                                or (
                                    (_to_dec(row[col_map["wd"]]) if "wd" in col_map else Decimal("0.00")) == Decimal("0.00")
                                    and (_to_dec(row[col_map["dep"]]) if "dep" in col_map else Decimal("0.00")) == Decimal("0.00")
                                )
                            )
                        ):
                            if "bal" in col_map:
                                b_cell = str(row[col_map["bal"]] or "").strip()
                                bt_cell = str(row[col_map["bal_type"]] or "").strip() if "bal_type" in col_map else ""
                                bf_val, _ = _parse_bal(b_cell, bt_cell)
                                if bf_val is not None:
                                    brought_forward = bf_val
                            continue

                        # Grand Total row (dated or undated)
                        if part_up in ("GRAND TOTAL", "TOTAL") or (not d_raw and "GRAND TOTAL" in part_up):
                            if "wd" in col_map:
                                wd_cell = re.sub(r"\s+", "", str(row[col_map["wd"]] or ""))
                                if _EXACT_TWO_DEC_RE.match(wd_cell):
                                    expected_w = _to_dec(wd_cell)
                            if "dep" in col_map:
                                dep_cell = re.sub(r"\s+", "", str(row[col_map["dep"]] or ""))
                                if _EXACT_TWO_DEC_RE.match(dep_cell):
                                    expected_d = _to_dec(dep_cell)
                            continue

                        txn_date = _parse_date(d_raw)
                        if txn_date is None:
                            continue

                        if not particulars and "tran_type" in col_map:
                            particulars = re.sub(r"\s+", " ", str(row[col_map["tran_type"]] or "")).strip()
                        if not particulars:
                            particulars = "TRANSACTION"

                        chq_raw = str(row[col_map["chq"]] or "").strip() if "chq" in col_map else ""
                        chq_no = "" if chq_raw in ("-", "--") else re.sub(r"\s+", " ", chq_raw)

                        wd = _to_dec(row[col_map["wd"]]) if "wd" in col_map else Decimal("0.00")
                        dep = _to_dec(row[col_map["dep"]]) if "dep" in col_map else Decimal("0.00")

                        if "bal" in col_map:
                            b_cell = str(row[col_map["bal"]] or "").strip()
                            bt_cell = str(row[col_map["bal_type"]] or "").strip() if "bal_type" in col_map else ""
                            bal, btype = _parse_bal(b_cell, bt_cell)
                        else:
                            bal, btype = (None, "Cr")

                        row_counter += 1
                        all_rows.append(
                            RawTransaction(
                                txn_id=RawTransaction.make_id(
                                    path.name, page_no, row_counter, txn_date, wd, dep, bal, particulars
                                ),
                                date=txn_date,
                                particulars=particulars,
                                chq_no=chq_no,
                                withdrawal=wd,
                                deposit=dep,
                                balance=bal,
                                balance_type=btype,
                                page_no=page_no,
                                row_idx=row_counter,
                                source_file=path.name,
                                bank_name=metadata.bank_name,
                                account_no=metadata.account_no,
                                account_type=metadata.account_type,
                                account_label=metadata.account_label,
                            )
                        )

                words = page.extract_words(keep_blank_chars=False) or []
                pages_words.append(
                    [
                        {"x": wd_item["x0"], "x2": wd_item["x1"], "y": wd_item["top"], "y2": wd_item["bottom"], "text": wd_item["text"]}
                        for wd_item in words
                    ]
                )
                page.flush_cache()

        # Fallback to coordinate words/OCR if extract_tables yielded 0 transactions
        if not all_rows:
            if not used_ocr and sum(len(pw) for pw in pages_words) < 10:
                ocr_pages_data, _ = ocr_pdf_pages(path, password=password, cache_dir=ocr_cache_dir, scale=3.0)
                used_ocr = True
                pages_words = [pg["boxes"] for pg in ocr_pages_data]
                metadata = _extract_federal_metadata(
                    p1,
                    path,
                    page_count,
                    is_readonly=is_readonly,
                    default_home_branch=default_home_branch,
                    is_ocr=True,
                    ocr_page1_boxes=ocr_pages_data[0]["boxes"] if ocr_pages_data else None,
                )
            all_rows, fb_bf, fb_ew, fb_ed = _parse_via_words_or_ocr(pages_words, path, metadata)
            if brought_forward is None:
                brought_forward = fb_bf
            if expected_w is None:
                expected_w = fb_ew
            if expected_d is None:
                expected_d = fb_ed

    if all_rows:
        if not metadata.period_from:
            metadata.period_from = min(t.date for t in all_rows).strftime("%d-%m-%Y")
        if not metadata.period_to:
            metadata.period_to = max(t.date for t in all_rows).strftime("%d-%m-%Y")

    # 3-Layer Verification
    balance_errors: list[str] = []
    if brought_forward is not None and all_rows and all_rows[0].balance is not None:
        exp0 = brought_forward + all_rows[0].deposit - all_rows[0].withdrawal
        if exp0 != all_rows[0].balance:
            balance_errors.append(
                f"Page {all_rows[0].page_no} Row {all_rows[0].row_idx} ({all_rows[0].date}): "
                f"expected {exp0} from Opening Balance {brought_forward}, found {all_rows[0].balance}"
            )

    for i in range(1, len(all_rows)):
        prev, cur = all_rows[i - 1], all_rows[i]
        if prev.balance is not None and cur.balance is not None:
            exp = prev.balance + cur.deposit - cur.withdrawal
            if exp != cur.balance:
                balance_errors.append(
                    f"Page {cur.page_no} Row {cur.row_idx} ({cur.date}): expected balance {exp}, found {cur.balance}"
                )

    tot_w = sum((r.withdrawal for r in all_rows), Decimal("0.00"))
    tot_d = sum((r.deposit for r in all_rows), Decimal("0.00"))
    closing = all_rows[-1].balance if all_rows else None

    grand_w_ok = expected_w is None or tot_w == expected_w
    grand_d_ok = expected_d is None or tot_d == expected_d
    if not grand_w_ok:
        balance_errors.append(f"Grand Total withdrawal mismatch: computed {tot_w}, expected {expected_w}")
    if not grand_d_ok:
        balance_errors.append(f"Grand Total deposit mismatch: computed {tot_d}, expected {expected_d}")
    is_verified = len(all_rows) > 0 and len(balance_errors) == 0 and grand_w_ok and grand_d_ok

    ver_mode = "Federal Bank 3-Layer (Opening Bal + Running Bal + Grand Total)" + (" [OCR]" if used_ocr else "")
    report = ReconciliationReport(
        source_file=path.name,
        txn_count=len(all_rows),
        computed_withdrawals=tot_w,
        expected_withdrawals=expected_w,
        computed_deposits=tot_d,
        expected_deposits=expected_d,
        closing_balance=closing,
        expected_closing_balance=None,
        page_checks=[],
        balance_errors=balance_errors,
        is_verified=is_verified,
        verification_mode=ver_mode,
        brought_forward=brought_forward,
    )
    return ParsedStatement(metadata=metadata, transactions=all_rows, reconciliation=report)
