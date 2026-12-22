"""Unified State Bank of India (SBI) PDF parser supporting Corporate/SME, YONO text, and vector/scanned OCR PDFs."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

import pdfplumber
from pypdf import PdfReader

from .common import open_pypdf_reader
from .detect_utils import extract_pypdf_header_footer
from .models import (
    ParsedStatement,
    PasswordRequiredError,
    RawTransaction,
    ReconciliationReport,
    StatementMetadata,
    make_account_label,
)
from .ocr_engine import ocr_pdf_pages


def _clean_ocr_date(s: str) -> str:
    s = re.sub(r"\s+", "", str(s or ""))
    s = s.replace("|", "/").replace("\\", "/").replace(".", "-")
    return s


def _parse_date(s: str):
    cleaned = _clean_ocr_date(s)
    if not cleaned:
        return None
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y", "%Y-%m-%d", "%d%b%Y", "%d-%b-%Y", "%d-%b-%y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _to_dec(s: str) -> Decimal:
    txt = re.sub(r"\s+", "", str(s or ""))
    if not txt or txt in ("-", "--", "—"):
        return Decimal("0.00")
    txt = txt.replace("O", "0").replace("o", "0")
    txt = re.sub(r"(Cr|Dr)$", "", txt, flags=re.IGNORECASE)
    parts = txt.replace(",", "").split(".")
    if len(parts) > 2:
        txt = "".join(parts[:-1]) + "." + parts[-1]
    else:
        txt = txt.replace(",", "")
    txt = re.sub(r"[^\d.\-]", "", txt)
    if not txt or txt in ("-", "."):
        return Decimal("0.00")
    try:
        return Decimal(txt).quantize(Decimal("0.01"))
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


def _open_unlocked_reader(pdf_path: str | Path, password: str = "") -> PdfReader:
    return open_pypdf_reader(pdf_path, password=password)


def _collect_text_boxes(reader: PdfReader) -> list[dict]:
    """Convert pypdf visitor tokens into unified top-down boxes matching OCR engine format."""
    pages_out = []
    for page_no, page in enumerate(reader.pages, start=1):
        w_pt = float(page.mediabox.width)
        h_pt = float(page.mediabox.height)
        boxes: list[dict] = []

        def visitor(text, cm, tm, fontDict, fontSize):
            t = text.strip()
            if not t:
                return
            x = float(cm[0] * tm[4] + cm[4])
            y_bot = float(cm[3] * tm[5] + cm[5])
            y_top = h_pt - y_bot
            boxes.append({"x": x, "x2": x + max(len(t) * 4.5, 6.0), "y": y_top, "y2": y_top + 8.0, "text": t, "conf": 1.0})

        page.extract_text(visitor_text=visitor)
        pages_out.append({"page_no": page_no, "width": w_pt, "height": h_pt, "boxes": boxes})
    return pages_out


def is_sbi_pdf(pdf_path: str | Path, password: str = "", ocr_cache_dir: str | Path | None = None) -> bool:
    """Return True if PDF is an SBI Account Statement (text-based OR vector-outlined/scanned)."""
    try:
        reader = _open_unlocked_reader(pdf_path, password=password)
        if not reader.pages:
            return False
        p0 = reader.pages[0]
        p0_txt = (p0.extract_text() or "").upper()
        if p0_txt.strip():
            hdr_txt, ftr_txt, _ = extract_pypdf_header_footer(p0)
            hdr_upper = hdr_txt.upper()
            hf_upper = f"{hdr_txt}\n{ftr_txt}".upper()
            return (
                "STATE BANK OF INDIA" in hf_upper
                or "SBIN0" in hf_upper
                or "SBI.CO.IN" in hf_upper
                or "SBIYA" in hdr_upper
                or "SBIY2" in hdr_upper
            )

        pages, _ = ocr_pdf_pages(pdf_path, password=password, cache_dir=ocr_cache_dir, scale=2.5, max_pages=1)
        if not pages:
            return False
        pg0 = pages[0]
        h = float(pg0.get("height") or 842.0)
        hf_boxes = [b for b in pg0["boxes"] if b["y"] <= h * 0.45 or b["y"] >= h * 0.86]
        joined = " ".join(b["text"] for b in hf_boxes).upper()
        return "STATE BANK OF INDIA" in joined or "SBIN0" in joined or ("VALUE DATE" in joined and "POST DATE" in joined)
    except PasswordRequiredError:
        raise
    except Exception:
        return False


def _detect_sbi_acct_type(prod: str) -> str:
    up = prod.upper()
    if "CASH CREDIT" in up or re.search(r"\bCC\b", up):
        return "CC"
    if "OVERDRAFT" in up or re.search(r"\bOD\b", up):
        return "OD"
    if "LOAN" in up:
        return "LOAN"
    if "CURRENT" in up or re.search(r"\bCA\b", up) or up.startswith("CA-"):
        return "CURRENT"
    if re.search(r"\bSB\b", up) or "SAVING" in up:
        return "SAVINGS"
    if "SME" in up:
        return "OD"
    return "UNKNOWN"


def _extract_sbi_metadata_from_boxes(
    page1_boxes: list[dict],
    pdf_path: Path,
    page_count: int,
    is_ocr: bool,
    is_readonly: bool,
    parser_used: str,
    default_home_branch: str = "SHILLONG",
) -> StatementMetadata:
    top_boxes = sorted([b for b in page1_boxes if b["y"] < 435], key=lambda b: (round(b["y"] / 5.0), b["x"]))
    lines: list[str] = []
    cur_y: float | None = None
    cur_parts: list[str] = []
    for b in top_boxes:
        if cur_y is None or abs(b["y"] - cur_y) > 7.0:
            if cur_parts:
                lines.append(" ".join(cur_parts))
            cur_y = b["y"]
            cur_parts = [b["text"]]
        else:
            cur_parts.append(b["text"])
    if cur_parts:
        lines.append(" ".join(cur_parts))

    top_text = "\n".join(lines)
    up_text = top_text.upper()

    acct_no = ""
    m_ac = re.search(r"ACCOUNT\s+(?:NUMBER|NO\.?)\s*[:\s]+([0-9]{6,20})", up_text)
    if m_ac:
        acct_no = m_ac.group(1)

    ifsc = ""
    m_ifsc = re.search(r"IFSC\s*(?:CODE)?\s*[:\s]+(SBIN[A-Z0-9]+)", up_text)
    if m_ifsc:
        ifsc = m_ifsc.group(1)

    branch_code = ""
    m_bc = re.search(r"BRANCH\s+CODE\s*[:\s]+([0-9]+)", up_text)
    if m_bc:
        branch_code = m_bc.group(1)

    home_branch = (default_home_branch or "SHILLONG").upper()
    m_bn = re.search(r"BRANCH\s+NAME\s*[:\s]+([A-Z0-9 .\-]+)", up_text)
    if m_bn:
        home_branch = m_bn.group(1).strip()
    else:
        # Corporate/SME header puts branch name right below STATE BANK OF INDIA (e.g., TRADERS BRANCH SHILLONG)
        right_lines = [b["text"].strip() for b in top_boxes if b["x"] > 290 and b["y"] < 140]
        for idx, rl in enumerate(right_lines):
            if "STATE BANK OF INDIA" in rl.upper() and idx + 1 < len(right_lines):
                cand = right_lines[idx + 1].strip().upper()
                if cand and not cand.startswith("DIST") and not cand.startswith("WELCOME"):
                    home_branch = cand
                    break

    acct_type = "UNKNOWN"
    m_prod = re.search(r"PRODUCT\s*[:\s]+([A-Z0-9 \-/_]+)", up_text)
    if m_prod:
        acct_type = _detect_sbi_acct_type(m_prod.group(1))

    holder = ""
    m_h2 = re.search(r"\b(?:SHRI|SMT|MR|MS|MRS)\.?\s+([A-Z ]{3,})", up_text)
    if m_h2:
        holder = m_h2.group(1).strip()
    if not holder:
        m_h = re.search(r"WELCOME\s*:?\s*(?!AS\s+ON)(?:SHRI|SMT|MR|MS|MRS)?\.?\s*([A-Z ]{3,})", up_text)
        if m_h:
            holder = m_h.group(1).strip()
    if not holder:
        # Corporate/SME left block: first uppercase name line below STATEMENT OF ACCOUNT (x < 280, y between 75 and 160)
        left_cands = [
            b["text"].strip()
            for b in top_boxes
            if b["x"] < 260 and 70 <= b["y"] <= 150
            and not any(k in b["text"].upper() for k in ("STATEMENT", "ACCOUNT SUMMARY", "SBI", "DATE OF", "TIME OF", "PIN CODE"))
        ]
        if left_cands:
            holder = left_cands[0].upper()

    p_from, p_to = "", ""
    m_per = re.search(r"STATEMENT\s+FROM\s*[:\s]+(\d{2}[/-]\d{2}[/-]\d{4})\s+TO\s+(\d{2}[/-]\d{2}[/-]\d{4})", up_text)
    if m_per:
        p_from, p_to = m_per.group(1), m_per.group(2)

    acct_label = make_account_label("State Bank of India", acct_type, acct_no, pdf_path.name)
    return StatementMetadata(
        source_file=pdf_path.name,
        file_path=str(pdf_path),
        bank_name="State Bank of India",
        account_no=acct_no,
        account_holder=holder,
        ifsc=ifsc,
        home_branch=home_branch,
        period_from=p_from,
        period_to=p_to,
        page_count=page_count,
        is_readonly=is_readonly,
        account_type=acct_type,
        account_label=acct_label,
        branch_code=branch_code,
        parser_used=parser_used,
        is_ocr=is_ocr,
    )


def _extract_summary_from_boxes(boxes: list[dict]) -> dict:
    """Parse SBI Statement Summary box (Brought Forward, Dr Count, Cr Count, Total Debits, Total Credits, Closing Balance)."""
    summary_y = None
    for b in boxes:
        if "STATEMENT SUMMARY" in b["text"].upper():
            summary_y = b["y"]
            break
    if summary_y is None:
        return {}

    sub = [b for b in boxes if summary_y < b["y"] < summary_y + 95]
    sub.sort(key=lambda b: (b["y"], b["x"]))
    bf_val: Decimal | None = None
    closing_val: Decimal | None = None
    dr_count: int | None = None
    cr_count: int | None = None
    tot_deb: Decimal | None = None
    tot_cred: Decimal | None = None

    val_boxes = [b for b in sub if b["y"] > summary_y + 35 and "PLEASE DO NOT" not in b["text"].upper()]
    val_boxes.sort(key=lambda b: b["x"])

    for b in val_boxes:
        t = b["text"].strip()
        x = b["x"]
        amt_matches = re.findall(r"-?[\d,]+\.\d{2}(?:\s*(?:CR|DR))?", t, re.IGNORECASE)
        if x < 145 and len(amt_matches) >= 3:
            bf_val, _ = _parse_bal(amt_matches[0])
            tot_deb = _to_dec(amt_matches[1])
            tot_cred = _to_dec(amt_matches[2])
        elif x < 145 and len(amt_matches) == 1:
            bf_val, _ = _parse_bal(amt_matches[0])
        elif x > 450 and len(amt_matches) >= 1:
            closing_val, _ = _parse_bal(amt_matches[-1])
        elif 140 <= x <= 250 and re.match(r"^[\d,]+(?:\s+[\d,]+)?$", t):
            nums = [int(z.replace(",", "")) for z in t.split()]
            if len(nums) == 2:
                dr_count, cr_count = nums[0], nums[1]
            elif len(nums) == 1:
                if x < 190:
                    dr_count = nums[0]
                else:
                    cr_count = nums[0]
        elif 240 <= x <= 450 and amt_matches:
            if len(amt_matches) >= 2:
                tot_deb = _to_dec(amt_matches[0])
                tot_cred = _to_dec(amt_matches[1])
            else:
                if x < 345:
                    tot_deb = _to_dec(amt_matches[0])
                else:
                    tot_cred = _to_dec(amt_matches[0])

    return {
        "summary_y": summary_y,
        "brought_forward": bf_val,
        "dr_count": dr_count,
        "cr_count": cr_count,
        "total_debits": tot_deb,
        "total_credits": tot_cred,
        "closing_balance": closing_val,
    }


def _join_sbi_details(parts: list[str]) -> str:
    if not parts:
        return ""
    acc = parts[0].strip()
    for nxt in parts[1:]:
        n = nxt.strip()
        if not n:
            continue
        if acc.endswith("/") or (acc.endswith("-") and not acc.endswith(" -")):
            acc += n
        else:
            acc += " " + n
    return re.sub(r"\s{2,}", " ", acc).strip()


def _parse_sbi_via_pdfplumber_tables(
    pdf_path: Path,
    password: str,
    metadata: StatementMetadata,
) -> tuple[list[RawTransaction], dict]:
    """Parse bordered SBI tables (Corporate/SME & YONO) via pdfplumber, keeping column map across pages."""
    all_rows: list[RawTransaction] = []
    summary: dict = {}
    last_col_map: dict[str, int] | None = None

    with pdfplumber.open(str(pdf_path), password=password or None) as pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            tables = page.extract_tables() or []
            for tbl in tables:
                if not tbl:
                    continue
                first_joined = " ".join(str(c or "") for c in tbl[0]).upper()

                # Check for YONO Statement Summary table
                if "STATEMENT SUMMARY" in first_joined and len(tbl) >= 3:
                    vals = [str(c or "").strip() for c in tbl[-1]]
                    if len(vals) >= 6:
                        summary["brought_forward"] = _parse_bal(vals[0])[0]
                        summary["bf_source"] = "summary"
                        if vals[1].isdigit():
                            summary["dr_count"] = int(vals[1])
                        if vals[2].isdigit():
                            summary["cr_count"] = int(vals[2])
                        summary["total_debits"] = _to_dec(vals[3])
                        summary["total_credits"] = _to_dec(vals[4])
                        summary["closing_balance"] = _parse_bal(vals[5])[0]
                    continue

                # Detect column mapping from header row or YONO 7-col layout
                col_map: dict[str, int] | None = None
                start_ri = 0
                for ri, row in enumerate(tbl[:3]):
                    cells = [re.sub(r"\s+", " ", str(c or "").strip().lower()) for c in row]
                    joined = " ".join(cells)
                    if "date" in joined and any(k in joined for k in ("description", "details", "particular")):
                        cm: dict[str, int] = {}
                        for ci, h in enumerate(cells):
                            if ("post" in h or "value" in h or "date" in h) and "date" not in cm:
                                cm["date"] = ci
                            elif "value date" in h:
                                cm["date"] = ci
                            elif any(k in h for k in ("description", "details", "particular", "narration")):
                                cm["particulars"] = ci
                            elif any(k in h for k in ("cheque", "chq", "ref")):
                                cm["chq"] = ci
                            elif "debit" in h or "withdrawal" in h:
                                cm["wd"] = ci
                            elif "credit" in h or "deposit" in h:
                                cm["dep"] = ci
                            elif "balance" in h:
                                cm["bal"] = ci
                        if "date" in cm and "particulars" in cm:
                            col_map = cm
                            last_col_map = cm
                            start_ri = ri + 1
                        break
                    # YONO table where purple header yields only ['', '', '', '', '', '', 'Balance']
                    if len(cells) == 7 and cells[6] == "balance" and not any(cells[:6]):
                        col_map = {"date": 0, "particulars": 2, "chq": 3, "wd": 4, "dep": 5, "bal": 6}
                        last_col_map = col_map
                        start_ri = ri + 1
                        break

                if col_map is None:
                    col_map = last_col_map
                if col_map is None:
                    continue

                for row in tbl[start_ri:]:
                    if not row or len(row) <= max(col_map.values()):
                        continue
                    part_raw = str(row[col_map["particulars"]] or "").strip()
                    part_lines = [ln.strip() for ln in part_raw.splitlines() if ln.strip()]
                    particulars = _join_sbi_details(part_lines)
                    part_up = particulars.upper()

                    if "BROUGHT FORWARD" in part_up or "OPENING BALANCE" in part_up:
                        if "bal" in col_map and str(row[col_map["bal"]] or "").strip():
                            bf_val, _ = _parse_bal(row[col_map["bal"]])
                            if bf_val is not None and summary.get("bf_source") != "summary":
                                summary["brought_forward"] = bf_val
                                summary["bf_source"] = "table_row"
                        continue

                    d_cell = str(row[col_map["date"]] or "").strip()
                    txn_date = _parse_date(d_cell)
                    if txn_date is None or not particulars:
                        continue

                    chq_raw = str(row[col_map["chq"]] or "").strip() if "chq" in col_map else ""
                    chq_no = "" if chq_raw in ("-", "--") else re.sub(r"\s+", " ", chq_raw)
                    wd = _to_dec(row[col_map["wd"]]) if "wd" in col_map else Decimal("0.00")
                    dep = _to_dec(row[col_map["dep"]]) if "dep" in col_map else Decimal("0.00")
                    bal, btype = _parse_bal(row[col_map["bal"]]) if "bal" in col_map else (None, "Cr")

                    row_idx = len(all_rows) + 1
                    all_rows.append(
                        RawTransaction(
                            txn_id=RawTransaction.make_id(
                                pdf_path.name, page_no, row_idx, txn_date, wd, dep, bal, particulars
                            ),
                            date=txn_date,
                            particulars=particulars,
                            chq_no=chq_no,
                            withdrawal=wd,
                            deposit=dep,
                            balance=bal,
                            balance_type=btype,
                            page_no=page_no,
                            row_idx=row_idx,
                            source_file=pdf_path.name,
                            bank_name=metadata.bank_name,
                            account_no=metadata.account_no,
                            account_type=metadata.account_type,
                            account_label=metadata.account_label,
                        )
                    )
            page.flush_cache()

    return all_rows, summary


def parse_sbi_pdf(
    pdf_path: str | Path,
    password: str = "",
    ocr_cache_dir: str | Path | None = None,
    is_readonly: bool = False,
    default_home_branch: str = "SHILLONG",
) -> ParsedStatement:
    """Parse SBI Account Statement PDF (Corporate/SME, YONO text, or vector/scanned OCR) with 3-layer verification."""
    path = Path(pdf_path)
    reader = _open_unlocked_reader(path, password=password)
    if not reader.pages:
        raise ValueError("Empty SBI PDF")
    p0_txt = (reader.pages[0].extract_text() or "").strip()

    if p0_txt:
        pages_data = _collect_text_boxes(reader)
        is_ocr = False
        metadata = _extract_sbi_metadata_from_boxes(
            pages_data[0]["boxes"],
            path,
            len(pages_data),
            is_ocr=False,
            is_readonly=is_readonly,
            parser_used="sbi_pdf_text",
            default_home_branch=default_home_branch,
        )
        all_rows, summary = _parse_sbi_via_pdfplumber_tables(path, password, metadata)
        for pg in reversed(pages_data[-2:]):
            box_sum = _extract_summary_from_boxes(pg["boxes"])
            if box_sum:
                for k, v in box_sum.items():
                    if v is not None and (k not in summary or summary.get(k) is None or (k == "brought_forward" and summary.get("bf_source") != "summary")):
                        summary[k] = v
                if box_sum.get("brought_forward") is not None:
                    summary["bf_source"] = "summary"
                break
    else:
        pages_data, _ = ocr_pdf_pages(path, password=password, cache_dir=ocr_cache_dir, scale=3.0)
        if not pages_data:
            raise ValueError("Empty SBI OCR output")
        is_ocr = True
        metadata = _extract_sbi_metadata_from_boxes(
            pages_data[0]["boxes"],
            path,
            len(pages_data),
            is_ocr=True,
            is_readonly=is_readonly,
            parser_used="sbi_pdf_ocr",
            default_home_branch=default_home_branch,
        )
        all_rows = []
        summary = {}
        for pg in reversed(pages_data[-2:]):
            box_sum = _extract_summary_from_boxes(pg["boxes"])
            if box_sum:
                summary = box_sum
                break

    # Coordinate-box fallback (used for all OCR PDFs AND any borderless text SBI PDFs)
    if not all_rows:
        for pg in pages_data:
            page_no = pg["page_no"]
            boxes = pg["boxes"]

            header_bottom_y = 0.0
            for b in boxes:
                tu = b["text"].upper()
                if tu in ("VALUE DATE", "POST DATE", "BALANCE", "DETAILS", "DESCRIPTION") and (page_no > 1 or b["y"] > 310):
                    header_bottom_y = max(header_bottom_y, b["y2"])
            if page_no == 1 and header_bottom_y == 0.0:
                for b in boxes:
                    if "STATEMENT FROM" in b["text"].upper():
                        header_bottom_y = b["y2"] + 25.0
                        break

            footer_top_y = pg["height"] - 50.0
            for b in boxes:
                tu = b["text"].upper()
                if "STATEMENT SUMMARY" in tu or "PLEASE DO NOT SHARE" in tu or tu.startswith("PAGE NO"):
                    footer_top_y = min(footer_top_y, b["y"] - 4.0)

            tbl_boxes = [b for b in boxes if header_bottom_y < b["y"] < footer_top_y]

            # Check for in-table BROUGHT FORWARD row
            for b in tbl_boxes:
                if "BROUGHT FORWARD" in b["text"].upper():
                    bf_cands = [x for x in tbl_boxes if abs(x["y"] - b["y"]) < 10 and x["x"] > 480]
                    if bf_cands and "brought_forward" not in summary:
                        summary["brought_forward"] = _parse_bal("".join(x["text"] for x in bf_cands))[0]

            date_anchors = []
            for b in tbl_boxes:
                if b["x"] < 98:
                    dt = _parse_date(b["text"])
                    if dt is not None:
                        date_anchors.append((b["y"], dt))
            date_anchors.sort(key=lambda item: item[0])

            for idx, (dy, txn_date) in enumerate(date_anchors):
                top_y = dy - 10.5
                bot_y = (date_anchors[idx + 1][0] - 10.5) if idx + 1 < len(date_anchors) else footer_top_y

                row_boxes = [b for b in tbl_boxes if top_y <= b["y"] < bot_y]
                row_boxes.sort(key=lambda b: (b["y"], b["x"]))

                details_boxes = [b for b in row_boxes if 150 <= b["x"] <= 292]
                ref_boxes = [b for b in row_boxes if 292 < b["x"] <= 343]
                deb_boxes = [b for b in row_boxes if 343 < b["x"] <= 410]
                cred_boxes = [b for b in row_boxes if 410 < b["x"] <= 485]
                bal_boxes = [b for b in row_boxes if b["x"] > 485]

                detail_lines: list[str] = []
                cur_ly: float | None = None
                cur_lp: list[str] = []
                for db in details_boxes:
                    if cur_ly is None or abs(db["y"] - cur_ly) > 4.5:
                        if cur_lp:
                            detail_lines.append(" ".join(cur_lp))
                        cur_ly = db["y"]
                        cur_lp = [db["text"]]
                    else:
                        cur_lp.append(db["text"])
                if cur_lp:
                    detail_lines.append(" ".join(cur_lp))

                particulars = _join_sbi_details(detail_lines)
                if not particulars:
                    continue

                chq_no = " ".join(b["text"] for b in ref_boxes if b["text"] not in ("-", "--")).strip()
                wd = _to_dec("".join(b["text"] for b in deb_boxes))
                dep = _to_dec("".join(b["text"] for b in cred_boxes))
                bal, btype = _parse_bal("".join(b["text"] for b in bal_boxes)) if bal_boxes else (None, "Cr")

                row_idx = len(all_rows) + 1
                all_rows.append(
                    RawTransaction(
                        txn_id=RawTransaction.make_id(path.name, page_no, row_idx, txn_date, wd, dep, bal, particulars),
                        date=txn_date,
                        particulars=particulars,
                        chq_no=chq_no,
                        withdrawal=wd,
                        deposit=dep,
                        balance=bal,
                        balance_type=btype,
                        page_no=page_no,
                        row_idx=row_idx,
                        source_file=path.name,
                        bank_name=metadata.bank_name,
                        account_no=metadata.account_no,
                        account_type=metadata.account_type,
                        account_label=metadata.account_label,
                    )
                )

    # 3-Layer Verification
    balance_errors: list[str] = []
    for i in range(1, len(all_rows)):
        prev, cur = all_rows[i - 1], all_rows[i]
        if prev.balance is not None and cur.balance is not None:
            exp = prev.balance + cur.deposit - cur.withdrawal
            if exp != cur.balance:
                balance_errors.append(
                    f"Page {cur.page_no} Row {cur.row_idx} ({cur.date}): expected {exp}, found {cur.balance}"
                )

    ver_mode = "SBI 3-Layer (Brought Forward + Running Bal + Summary)" + (" [OCR]" if is_ocr else "")
    bf = summary.get("brought_forward")
    eff_bf: Decimal | None = bf
    if bf is not None and all_rows and all_rows[0].balance is not None:
        exp0 = bf + all_rows[0].deposit - all_rows[0].withdrawal
        if exp0 != all_rows[0].balance:
            if (
                summary.get("bf_source") == "table_row"
                and bf == Decimal("0.00")
                and len(all_rows) >= 2
                and len(balance_errors) == 0
            ):
                ver_mode += " (Opening Bal inferred from Row 1)"
                eff_bf = None
            else:
                balance_errors.insert(
                    0,
                    f"Row 1 ({all_rows[0].date}): expected {exp0} from Brought Forward {bf}, found {all_rows[0].balance}",
                )

    tot_w = sum((r.withdrawal for r in all_rows), Decimal("0.00"))
    tot_d = sum((r.deposit for r in all_rows), Decimal("0.00"))
    dr_count = sum(1 for r in all_rows if r.withdrawal > 0)
    cr_count = sum(1 for r in all_rows if r.deposit > 0)
    closing = all_rows[-1].balance if all_rows else None

    exp_w = summary.get("total_debits")
    exp_d = summary.get("total_credits")
    exp_bal = summary.get("closing_balance")
    exp_dr_c = summary.get("dr_count")
    exp_cr_c = summary.get("cr_count")

    if exp_w is not None and tot_w != exp_w:
        balance_errors.append(f"Total Debit mismatch: computed {tot_w}, expected {exp_w}")
    if exp_d is not None and tot_d != exp_d:
        balance_errors.append(f"Total Credit mismatch: computed {tot_d}, expected {exp_d}")
    if exp_bal is not None and closing != exp_bal:
        balance_errors.append(f"Closing Balance mismatch: computed {closing}, expected {exp_bal}")
    if exp_dr_c is not None and dr_count != exp_dr_c:
        balance_errors.append(f"Debit count mismatch: computed {dr_count}, expected {exp_dr_c}")
    if exp_cr_c is not None and cr_count != exp_cr_c:
        balance_errors.append(f"Credit count mismatch: computed {cr_count}, expected {exp_cr_c}")

    is_verified = (
        len(all_rows) > 0
        and len(balance_errors) == 0
        and (exp_w is None or tot_w == exp_w)
        and (exp_d is None or tot_d == exp_d)
        and (exp_bal is None or closing == exp_bal)
        and (exp_dr_c is None or dr_count == exp_dr_c)
        and (exp_cr_c is None or cr_count == exp_cr_c)
    )

    rep = ReconciliationReport(
        source_file=path.name,
        txn_count=len(all_rows),
        computed_withdrawals=tot_w,
        expected_withdrawals=exp_w,
        computed_deposits=tot_d,
        expected_deposits=exp_d,
        closing_balance=closing,
        expected_closing_balance=exp_bal,
        page_checks=[],
        balance_errors=balance_errors,
        is_verified=is_verified,
        verification_mode=ver_mode,
        brought_forward=eff_bf,
        expected_dr_count=exp_dr_c,
        expected_cr_count=exp_cr_c,
    )
    return ParsedStatement(metadata=metadata, transactions=all_rows, reconciliation=rep)
