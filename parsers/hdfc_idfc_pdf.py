"""Parsers for HDFC Bank and IDFC FIRST Bank PDF statements using pdfplumber."""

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

DATE_RE = re.compile(r"^(\d{2}[/-]\d{2}[/-]\d{2,4}|\d{2}\s+[A-Za-z]{3}\s+\d{4})$")
_NUM_RE = re.compile(r"^-?[\d,]+\.\d{2}(?:\s*(?:Cr|Dr))?$", re.IGNORECASE)


def _parse_date(s: str):
    s = s.strip()
    for fmt in ("%d/%m/%y", "%d/%m/%Y", "%d-%m-%Y", "%d-%m-%y", "%d %b %Y", "%d %b %y", "%d-%b-%Y", "%d-%b-%y", "%Y-%m-%d"):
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
    open_pypdf_reader(pdf_path, password=password)


def is_hdfc_pdf(pdf_path: str | Path, password: str = "") -> bool:
    _check_pdf_unlocked(pdf_path, password)
    try:
        hdr_txt, ftr_txt, tbl_hdr_txt = extract_pdf_header_footer(pdf_path, password=password)
        hf_upper = f"{hdr_txt}\n{ftr_txt}".upper()
        tbl_upper = tbl_hdr_txt.upper()
        return (
            "HDFC BANK" in hf_upper
            or "HDFC0" in hf_upper
            or ("NARRATION" in tbl_upper and "WITHDRAWAL AMT" in tbl_upper)
        )
    except Exception:
        return False


_OTHER_BANK_HEADERS_IDFC = (
    "HDFC BANK",
    "ICICI BANK",
    "FEDERAL BANK",
    "STATE BANK OF INDIA",
    "SOUTH INDIAN BANK",
    "AXIS BANK",
    "KOTAK MAHINDRA",
)


def is_idfc_pdf(
    pdf_path: str | Path,
    password: str = "",
    ocr_cache_dir: str | Path | None = None,
) -> bool:
    _check_pdf_unlocked(pdf_path, password)
    try:
        hdr_txt, ftr_txt, _ = extract_pdf_header_footer(pdf_path, password=password)
        hdr_upper = hdr_txt.upper()
        for other in _OTHER_BANK_HEADERS_IDFC:
            if other in hdr_upper:
                return False
        hf_upper = f"{hdr_txt}\n{ftr_txt}".upper()
        if "IDFC FIRST" in hf_upper or bool(re.search(r"\bIDFB0[A-Z0-9]{6}\b", hf_upper)):
            return True
        with pdfplumber.open(str(pdf_path), password=password or None) as pdf:
            if not pdf.pages:
                return False
            p0_words = pdf.pages[0].extract_words(keep_blank_chars=False) or []
            pdf.pages[0].flush_cache()
            if len(p0_words) >= 15:
                return False
    except Exception:
        return False

    try:
        pages, _ = ocr_pdf_pages(pdf_path, password=password, cache_dir=ocr_cache_dir, scale=2.5, max_pages=2)
        for pg in pages:
            h = float(pg.get("height") or 842.0)
            hdr_boxes = [b for b in pg["boxes"] if b["y"] <= h * 0.45]
            ftr_boxes = [b for b in pg["boxes"] if b["y"] >= h * 0.85]
            hdr_u = " ".join(b["text"] for b in hdr_boxes).upper()
            for other in _OTHER_BANK_HEADERS_IDFC:
                if other in hdr_u:
                    return False
            hf_u = hdr_u + "\n" + " ".join(b["text"] for b in ftr_boxes).upper()
            if "IDFC FIRST" in hf_u or bool(re.search(r"\bIDFB0[A-Z0-9]{6}\b", hf_u)):
                return True
            tbl_u = " ".join(b["text"] for b in pg["boxes"] if h * 0.10 <= b["y"] <= h * 0.60).upper()
            tbl_compact = re.sub(r"\s+", "", tbl_u)
            if (
                "DATEANDVALUEDATE" in tbl_compact
                and "TRANSACTIONDETAILS" in tbl_compact
                and "DEBIT" in tbl_compact
                and "CREDIT" in tbl_compact
            ):
                return True
    except Exception:
        return False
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


def _join_lines(parts: list[str]) -> str:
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


def _extract_hdfc_metadata(
    page1,
    pdf_path: Path,
    page_count: int,
    is_readonly: bool,
    default_home_branch: str,
    is_ocr: bool = False,
) -> StatementMetadata:
    w = float(page1.width)
    h = float(page1.height)
    header_bottom = min(235.0, h * 0.35)
    try:
        ts = page1.find_tables() or []
        if ts and 120.0 <= float(ts[0].bbox[1]) <= h * 0.45:
            header_bottom = float(ts[0].bbox[1])
    except Exception:
        pass

    left_txt = page1.crop((0, 0, w * 0.50, header_bottom)).extract_text(layout=True) or ""
    right_txt = page1.crop((w * 0.50, 0, w, header_bottom)).extract_text(layout=True) or ""
    full_p1 = page1.extract_text() or ""
    up1 = full_p1.upper()

    acct_no = ""
    for pat, target in (
        (r"(?:ACCOUNT\s*(?:NO|NUMBER)|A/?C\s*(?:NO|NUMBER))\s*[:\-]?\s*([0-9]{6,20})", right_txt),
        (r"^\s*NO\s*[:\-]\s*([0-9]{6,20})", right_txt),
        (r"(?:ACCOUNT\s*(?:NO|NUMBER)|A/?C\s*(?:NO|NUMBER))\s*[:\-]?\s*([0-9]{6,20})", up1),
        (r"STATE\s+ACCOUNT\s+BRANCH\s+[A-Z0-9]+\s*:\s*([0-9]{6,20})", up1),
    ):
        m = re.search(pat, target, re.IGNORECASE | re.MULTILINE)
        if m:
            acct_no = m.group(1).strip()
            break

    ifsc = ""
    m_ifsc = re.search(r"IFSC\s*(?:CODE)?\s*[:\-]?\s*([A-Z]{4}0[A-Z0-9]{6})", right_txt + "\n" + up1, re.IGNORECASE)
    if m_ifsc:
        ifsc = m_ifsc.group(1).upper()

    home_branch = default_home_branch.upper()
    m_br = re.search(r"BRANCH\s*[:\-]\s*([^\n]+)", right_txt, re.IGNORECASE)
    if m_br:
        cand = re.sub(r"\s{2,}", " ", m_br.group(1)).strip().upper()
        if cand:
            home_branch = cand[:40]
    else:
        m_br2 = re.search(r"(?:ACCOUNT\s+)?BRANCH\s*[:\-]\s*([A-Z0-9 ,.\-]+)", up1)
        if m_br2:
            home_branch = m_br2.group(1).split("\n")[0].strip()[:40]

    acct_type = "UNKNOWN"
    m_at = re.search(r"ACCOUNT\s*TYPE\s*[:\-]\s*([^\n]+)", right_txt, re.IGNORECASE)
    if m_at:
        acct_type = _detect_acct_type(m_at.group(1).upper())
    if acct_type == "UNKNOWN":
        acct_type = _detect_acct_type(up1)
    if acct_type == "UNKNOWN" and re.search(r"OD\s*LIMIT\s*[:\-]?\s*[1-9]", right_txt, re.IGNORECASE):
        acct_type = "OD"

    holder = ""
    for line in left_txt.splitlines():
        s = re.sub(r"\s{2,}", " ", line).strip()
        su = s.upper()
        if (
            not s
            or su.startswith("PAGENO")
            or su.startswith("PAGE NO")
            or su.startswith("FROM")
            or "HDFC BANK" in su
        ):
            continue
        holder = s
        break

    period_from, period_to = "", ""
    m_per = re.search(
        r"FROM\s*:\s*(\d{2}[/-]\d{2}[/-]\d{4})\s+TO\s*:\s*(\d{2}[/-]\d{2}[/-]\d{4})",
        left_txt + "\n" + up1,
        re.IGNORECASE,
    )
    if m_per:
        d_f = _parse_date(m_per.group(1))
        d_t = _parse_date(m_per.group(2))
        period_from = d_f.strftime("%d-%m-%Y") if d_f else m_per.group(1)
        period_to = d_t.strftime("%d-%m-%Y") if d_t else m_per.group(2)

    acct_label = make_account_label("HDFC Bank", acct_type, acct_no, pdf_path.name)
    return StatementMetadata(
        source_file=pdf_path.name,
        file_path=str(pdf_path),
        bank_name="HDFC Bank",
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
        parser_used="hdfc_pdf_ocr" if is_ocr else "hdfc_pdf",
        is_ocr=is_ocr,
    )


def _extract_hdfc_summary_from_words(words: list[dict]) -> dict:
    """Parse HDFC Page-N STATEMENT SUMMARY block (Opening Bal, Dr/Cr counts, Debits, Credits, Closing Bal)."""
    summary_y: float | None = None
    for w in words:
        wu = w["text"].upper()
        if "STATEMENTSUMMARY" in wu:
            summary_y = w["top"]
            break
    if summary_y is None:
        # Check combined adjacent words for "STATEMENT SUMMARY"
        sorted_w = sorted(words, key=lambda z: (round(z["top"] / 4.0), z["x0"]))
        for i in range(len(sorted_w) - 1):
            if sorted_w[i]["text"].upper() == "STATEMENT" and sorted_w[i + 1]["text"].upper().startswith("SUMMARY"):
                summary_y = sorted_w[i]["top"]
                break
    if summary_y is None:
        for w in words:
            if w["text"].upper() == "SUMMARY" and w["top"] > 200:
                summary_y = w["top"]
                break
    if summary_y is None:
        return {}

    sub = [w for w in words if summary_y < w["top"] < summary_y + 45]
    sub.sort(key=lambda w: (w["top"], w["x0"]))
    val_words = [w for w in sub if w["top"] > summary_y + 15]
    val_words.sort(key=lambda w: w["x0"])

    amts = [w["text"] for w in val_words if _NUM_RE.match(w["text"].strip())]
    ints = [int(w["text"]) for w in val_words if w["text"].strip().isdigit()]
    if len(amts) < 4 and len(ints) < 2:
        return {}
    out: dict = {"summary_y": summary_y}
    if len(amts) >= 4:
        out["brought_forward"] = _parse_bal(amts[0])[0]
        out["expected_withdrawals"] = _to_dec(amts[1])
        out["expected_deposits"] = _to_dec(amts[2])
        out["expected_closing_balance"] = _parse_bal(amts[3])[0]
    if len(ints) >= 2:
        out["dr_count"] = ints[0]
        out["cr_count"] = ints[1]
    return out


def _detect_hdfc_col_bounds(page1, p1_words: list[dict]) -> tuple[list[tuple[float, float]], dict[str, int], float]:
    """Detect column X bounds and column-role mapping for HDFC PDFs."""
    col_bounds: list[tuple[float, float]] = []
    header_bot_y = 245.0
    try:
        ts = page1.find_tables() or []
        if ts and len(ts[0].columns) >= 5:
            col_bounds = [(float(c.bbox[0]), float(c.bbox[2])) for c in ts[0].columns]
            tbl_top = float(ts[0].bbox[1])
            cand_words = sorted(
                [w for w in p1_words if tbl_top - 3 <= w["top"] <= tbl_top + 25],
                key=lambda z: (z["top"], z["x0"]),
            )
            hdr_lines: list[list[dict]] = []
            for cw in cand_words:
                if not hdr_lines or abs(cw["top"] - hdr_lines[-1][0]["top"]) > 4.0:
                    hdr_lines.append([cw])
                else:
                    hdr_lines[-1].append(cw)
            for hline in hdr_lines:
                joined_h = " ".join(x["text"].lower() for x in hline)
                if "date" in joined_h and any(k in joined_h for k in ("narration", "particular", "balance", "withdrawal")):
                    header_bot_y = max(w["bottom"] for w in hline) + 1.0
                    break
    except Exception:
        col_bounds = []

    if not col_bounds:
        # Fallback for borderless or OCR HDFC statements: locate header line words
        lines: list[list[dict]] = []
        for w in sorted(p1_words, key=lambda z: (round(z["top"] / 4.0), z["x0"])):
            if not lines or abs(w["top"] - lines[-1][0]["top"]) > 5.0:
                lines.append([w])
            else:
                lines[-1].append(w)
        for ln in lines:
            joined = " ".join(w["text"].lower() for w in ln)
            if "date" in joined and ("narration" in joined or "particular" in joined) and "balance" in joined:
                header_bot_y = max(w["bottom"] for w in ln) + 1.0
                # Default HDFC A4/638pt column boundaries when vertical rulings aren't present
                pw = float(page1.width)
                col_bounds = [
                    (0.0, pw * 0.106),
                    (pw * 0.106, pw * 0.400),
                    (pw * 0.400, pw * 0.560),
                    (pw * 0.560, pw * 0.622),
                    (pw * 0.622, pw * 0.744),
                    (pw * 0.744, pw * 0.866),
                    (pw * 0.866, pw),
                ]
                break

    col_map: dict[str, int] = {}
    if col_bounds:
        hdr_band = [w for w in p1_words if (header_bot_y - 24.0) <= w["top"] <= header_bot_y]
        for ci, (x0, x1) in enumerate(col_bounds):
            txt = " ".join(
                w["text"].lower()
                for w in hdr_band
                if x0 <= ((w["x0"] + w["x1"]) / 2.0) < x1
            )
            if "date" in txt and "value" not in txt and "date" not in col_map:
                col_map["date"] = ci
            elif any(k in txt for k in ("narration", "particular", "description")):
                col_map["narr"] = ci
            elif any(k in txt for k in ("chq", "cheque", "ref")):
                col_map["chq"] = ci
            elif "value" in txt:
                col_map["val_dt"] = ci
            elif any(k in txt for k in ("withdrawal", "debit")):
                col_map["wd"] = ci
            elif any(k in txt for k in ("deposit", "credit")):
                col_map["dep"] = ci
            elif "balance" in txt:
                col_map["bal"] = ci

        if "date" not in col_map and len(col_bounds) == 7:
            col_map = {"date": 0, "narr": 1, "chq": 2, "val_dt": 3, "wd": 4, "dep": 5, "bal": 6}

    return col_bounds, col_map, header_bot_y


def _populate_hdfc_metadata_from_ocr_boxes(metadata: StatementMetadata, boxes: list[dict], pdf_path: Path) -> None:
    if not boxes:
        return
    top_boxes = [b for b in boxes if b["y"] < 340.0]
    lines = [" ".join(b["text"] for b in ln) for ln in _group_ocr_lines(top_boxes, y_tol=5.0)]
    txt = "\n".join(lines)
    up = txt.upper()
    changed = False
    if not metadata.account_no:
        m_ac = re.search(r"(?:ACCOUNT\s*(?:NO|NUMBER)|A/?C\s*(?:NO|NUMBER))\s*[:\-]?\s*([0-9]{6,20})", up)
        if m_ac:
            metadata.account_no = m_ac.group(1).strip()
            changed = True
    if not metadata.ifsc:
        m_ifsc = re.search(r"\b(HDFC0[A-Z0-9]{6})\b", up)
        if m_ifsc:
            metadata.ifsc = m_ifsc.group(1).upper()
            changed = True
    if metadata.account_type == "UNKNOWN":
        m_at = re.search(r"ACCOUNT\s*TYPE\s*[:\-]\s*([^\n]+)", txt, re.IGNORECASE)
        cand = _detect_acct_type(m_at.group(1).upper() if m_at else up)
        if cand != "UNKNOWN":
            metadata.account_type = cand
            changed = True
    if not metadata.period_from or not metadata.period_to:
        m_per = re.search(
            r"FROM\s*[:\-]?\s*(\d{2}[/-]\d{2}[/-]\d{4})\s+TO\s*[:\-]?\s*(\d{2}[/-]\d{2}[/-]\d{4})",
            up,
        )
        if m_per:
            d_f = _parse_date(m_per.group(1))
            d_t = _parse_date(m_per.group(2))
            metadata.period_from = d_f.strftime("%d-%m-%Y") if d_f else m_per.group(1)
            metadata.period_to = d_t.strftime("%d-%m-%Y") if d_t else m_per.group(2)
    m_br = re.search(r"(?:ACCOUNT\s+)?BRANCH\s*[:\-]\s*([^\n]+)", txt, re.IGNORECASE)
    if m_br and metadata.home_branch in ("", "SHILLONG"):
        cand_br = re.sub(r"\s{2,}", " ", m_br.group(1)).strip().upper()
        if cand_br:
            metadata.home_branch = cand_br[:40]
    if changed:
        metadata.account_label = make_account_label("HDFC Bank", metadata.account_type, metadata.account_no, pdf_path.name)


def _parse_hdfc_via_coordinates(
    pdf_path: Path,
    password: str,
    metadata: StatementMetadata,
    ocr_cache_dir: str | Path | None = None,
) -> tuple[list[RawTransaction], dict]:
    """Coordinate-aware parser for HDFC single-box multi-line column PDFs and scanned HDFC PDFs."""
    all_rows: list[RawTransaction] = []
    summary: dict = {}

    with pdfplumber.open(str(pdf_path), password=password or None) as pdf:
        if not pdf.pages:
            return [], {}
        p1 = pdf.pages[0]
        p1_words = p1.extract_words(keep_blank_chars=False, x_tolerance=1.5) or []

        used_ocr = False
        ocr_pages: list[dict] = []
        if len(p1_words) < 10:
            ocr_pages, _ = ocr_pdf_pages(pdf_path, password=password, cache_dir=ocr_cache_dir, scale=3.0)
            used_ocr = True
            metadata.is_ocr = True
            metadata.parser_used = "hdfc_pdf_ocr"
            if ocr_pages:
                _populate_hdfc_metadata_from_ocr_boxes(metadata, ocr_pages[0]["boxes"], pdf_path)
            p1_words = [
                {"x0": b["x"], "x1": b["x2"], "top": b["y"], "bottom": b["y2"], "text": b["text"]}
                for b in (ocr_pages[0]["boxes"] if ocr_pages else [])
            ]

        col_bounds, col_map, p1_hdr_bot = _detect_hdfc_col_bounds(p1, p1_words)
        if not col_bounds or "date" not in col_map or "narr" not in col_map or "bal" not in col_map:
            return [], {}

        date_ci = col_map["date"]
        narr_ci = col_map["narr"]
        chq_ci = col_map.get("chq")
        wd_ci = col_map.get("wd")
        dep_ci = col_map.get("dep")
        bal_ci = col_map["bal"]

        row_counter = 0
        for pno, page in enumerate(pdf.pages, start=1):
            if used_ocr:
                pg_boxes = ocr_pages[pno - 1]["boxes"] if pno - 1 < len(ocr_pages) else []
                words = [
                    {"x0": b["x"], "x1": b["x2"], "top": b["y"], "bottom": b["y2"], "text": b["text"]}
                    for b in pg_boxes
                ]
            else:
                words = p1_words if pno == 1 else (page.extract_words(keep_blank_chars=False, x_tolerance=1.5) or [])

            ts = page.find_tables() or []
            top_y = float(ts[0].bbox[1]) if ts else (225.0 if pno == 1 else 40.0)
            bot_y = float(ts[0].bbox[3]) if ts else (float(page.height) - 55.0)
            if pno == 1:
                top_y = max(top_y, p1_hdr_bot)

            # Check if a repeated column header appears inside the table on continuation pages
            for w in words:
                if top_y <= w["top"] <= top_y + 22.0 and w["text"].lower() == "narration":
                    top_y = max(top_y, w["bottom"] + 1.0)

            pg_sum = _extract_hdfc_summary_from_words(words)
            if pg_sum:
                summary.update(pg_sum)
                bot_y = min(bot_y, float(pg_sum["summary_y"]) - 2.0)

            tbl_words = [w for w in words if top_y <= w["top"] < bot_y]
            anchors = sorted(
                [
                    w
                    for w in tbl_words
                    if col_bounds[date_ci][0] <= ((w["x0"] + w["x1"]) / 2.0) < col_bounds[date_ci][1]
                    and DATE_RE.match(w["text"].strip())
                ],
                key=lambda w: w["top"],
            )

            # Stitch wrapped narration lines at the top of continuation pages onto previous page's last txn
            if pno > 1 and anchors and all_rows:
                pre_narr_words = [
                    w
                    for w in tbl_words
                    if w["top"] < anchors[0]["top"] - 4.0
                    and col_bounds[narr_ci][0] <= ((w["x0"] + w["x1"]) / 2.0) < col_bounds[narr_ci][1]
                ]
                if pre_narr_words:
                    pre_lines: list[list[dict]] = []
                    for w in sorted(pre_narr_words, key=lambda z: (z["top"], z["x0"])):
                        if not pre_lines or abs(w["top"] - pre_lines[-1][0]["top"]) > 4.0:
                            pre_lines.append([w])
                        else:
                            pre_lines[-1].append(w)
                    extra_parts = [
                        " ".join(x["text"] for x in ln)
                        for ln in pre_lines
                        if not any(
                            k in " ".join(x["text"] for x in ln).upper()
                            for k in ("GENERATED ON", "GENERATED BY", "COMPUTER GENERATED", "NARRATION")
                        )
                    ]
                    if extra_parts:
                        prev_row = all_rows[-1]
                        prev_row.particulars = _join_lines([prev_row.particulars] + extra_parts)
                        prev_row.txn_id = RawTransaction.make_id(
                            prev_row.source_file,
                            prev_row.page_no,
                            prev_row.row_idx,
                            prev_row.date,
                            prev_row.withdrawal,
                            prev_row.deposit,
                            prev_row.balance,
                            prev_row.particulars,
                        )

            for idx, anc in enumerate(anchors):
                txn_date = _parse_date(anc["text"])
                if txn_date is None:
                    continue
                y_lo = anc["top"] - 4.0
                y_hi = (anchors[idx + 1]["top"] - 4.0) if idx + 1 < len(anchors) else bot_y
                rw = sorted([w for w in tbl_words if y_lo <= w["top"] < y_hi], key=lambda w: (w["top"], w["x0"]))

                # Group narration column words into visual lines
                narr_words = [
                    w for w in rw if col_bounds[narr_ci][0] <= ((w["x0"] + w["x1"]) / 2.0) < col_bounds[narr_ci][1]
                ]
                narr_lines: list[list[dict]] = []
                for nw in narr_words:
                    if not narr_lines or abs(nw["top"] - narr_lines[-1][0]["top"]) > 4.0:
                        narr_lines.append([nw])
                    else:
                        narr_lines[-1].append(nw)
                particulars = _join_lines([" ".join(x["text"] for x in ln) for ln in narr_lines]) or "TRANSACTION"

                chq_no = ""
                if chq_ci is not None:
                    chq_parts = []
                    for cw in rw:
                        cx = (cw["x0"] + cw["x1"]) / 2.0
                        if col_bounds[chq_ci][0] <= cx < col_bounds[chq_ci][1]:
                            tok = cw["text"].strip()
                            if cw["x1"] > col_bounds[chq_ci][1] - 1.5:
                                tok = re.sub(r"\d{2}/\d{2}/\d{2,4}$", "", tok)
                            if tok and tok not in ("-", "--"):
                                chq_parts.append(tok)
                    chq_no = "".join(chq_parts)

                wd_str = (
                    "".join(
                        w["text"]
                        for w in rw
                        if wd_ci is not None and col_bounds[wd_ci][0] <= ((w["x0"] + w["x1"]) / 2.0) < col_bounds[wd_ci][1]
                    )
                    if wd_ci is not None
                    else ""
                )
                dep_str = (
                    "".join(
                        w["text"]
                        for w in rw
                        if dep_ci is not None and col_bounds[dep_ci][0] <= ((w["x0"] + w["x1"]) / 2.0) < col_bounds[dep_ci][1]
                    )
                    if dep_ci is not None
                    else ""
                )
                bal_str = "".join(
                    w["text"]
                    for w in rw
                    if col_bounds[bal_ci][0] <= ((w["x0"] + w["x1"]) / 2.0) < col_bounds[bal_ci][1]
                )

                wd = _to_dec(wd_str)
                dep = _to_dec(dep_str)
                bal, btype = _parse_bal(bal_str)

                row_counter += 1
                all_rows.append(
                    RawTransaction(
                        txn_id=RawTransaction.make_id(
                            pdf_path.name, pno, row_counter, txn_date, wd, dep, bal, particulars
                        ),
                        date=txn_date,
                        particulars=particulars,
                        chq_no=chq_no,
                        withdrawal=wd,
                        deposit=dep,
                        balance=bal,
                        balance_type=btype,
                        page_no=pno,
                        row_idx=row_counter,
                        source_file=pdf_path.name,
                        bank_name=metadata.bank_name,
                        account_no=metadata.account_no,
                        account_type=metadata.account_type,
                        account_label=metadata.account_label,
                    )
                )

            page.flush_cache()

    return all_rows, summary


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
        if not pdf.pages:
            raise ValueError("Empty PDF")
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
                        if "date" in col_map and "particulars" in col_map:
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


def parse_hdfc_pdf(
    pdf_path: str | Path,
    password: str = "",
    is_readonly: bool = False,
    default_home_branch: str = "SHILLONG",
    ocr_cache_dir: str | Path | None = None,
) -> ParsedStatement:
    path = Path(pdf_path)
    _check_pdf_unlocked(path, password)

    is_multiline_box_pdf = False
    with pdfplumber.open(str(path), password=password or None) as pdf:
        if not pdf.pages:
            raise ValueError("Empty HDFC PDF")
        metadata = _extract_hdfc_metadata(
            pdf.pages[0],
            path,
            page_count=len(pdf.pages),
            is_readonly=is_readonly,
            default_home_branch=default_home_branch,
        )
        for pg in pdf.pages:
            for tbl in (pg.extract_tables() or []):
                for row in tbl:
                    if row and row[0]:
                        date_lines = [ln.strip() for ln in str(row[0]).splitlines() if DATE_RE.match(ln.strip())]
                        if len(date_lines) >= 2:
                            is_multiline_box_pdf = True
                            break
                if is_multiline_box_pdf:
                    break
            pg.flush_cache()
            if is_multiline_box_pdf:
                break

    # 1. Try row-bordered pdfplumber table parsing first (unless single-box multi-line column PDF detected)
    if not is_multiline_box_pdf:
        parsed_tbl = _parse_with_pdfplumber_tables(path, "HDFC Bank", "hdfc_pdf", password, is_readonly, default_home_branch)
        if parsed_tbl.transactions:
            if metadata.account_no and not parsed_tbl.metadata.account_no:
                parsed_tbl.metadata = metadata
                for t in parsed_tbl.transactions:
                    t.account_no = metadata.account_no
                    t.account_type = metadata.account_type
                    t.account_label = metadata.account_label
            return parsed_tbl

    # 2. Coordinate-based HDFC single-box multi-line column parser (with OCR fallback)
    rows, summary = _parse_hdfc_via_coordinates(path, password, metadata, ocr_cache_dir=ocr_cache_dir)
    if rows:
        if not metadata.period_from:
            metadata.period_from = min(t.date for t in rows).strftime("%d-%m-%Y")
        if not metadata.period_to:
            metadata.period_to = max(t.date for t in rows).strftime("%d-%m-%Y")

    bal_errors: list[str] = []
    bf = summary.get("brought_forward")
    if bf is not None and rows and rows[0].balance is not None:
        exp0 = bf + rows[0].deposit - rows[0].withdrawal
        if exp0 != rows[0].balance:
            bal_errors.append(
                f"Page {rows[0].page_no} Row {rows[0].row_idx} ({rows[0].date}): "
                f"expected {exp0} from Opening Balance {bf}, found {rows[0].balance}"
            )

    for i in range(1, len(rows)):
        prev, cur = rows[i - 1], rows[i]
        if prev.balance is not None and cur.balance is not None:
            exp = prev.balance + cur.deposit - cur.withdrawal
            if exp != cur.balance:
                bal_errors.append(f"Page {cur.page_no} Row {cur.row_idx} ({cur.date}): expected {exp}, found {cur.balance}")

    tot_w = sum((t.withdrawal for t in rows), Decimal("0.00"))
    tot_d = sum((t.deposit for t in rows), Decimal("0.00"))
    closing = rows[-1].balance if rows else None

    exp_w = summary.get("expected_withdrawals")
    exp_d = summary.get("expected_deposits")
    exp_bal = summary.get("expected_closing_balance")
    exp_dr_c = summary.get("dr_count")
    exp_cr_c = summary.get("cr_count")
    dr_count = sum(1 for r in rows if r.withdrawal > 0)
    cr_count = sum(1 for r in rows if r.deposit > 0)
    if exp_w is not None and tot_w != exp_w:
        bal_errors.append(f"Total Withdrawal mismatch: computed {tot_w}, expected {exp_w}")
    if exp_d is not None and tot_d != exp_d:
        bal_errors.append(f"Total Deposit mismatch: computed {tot_d}, expected {exp_d}")
    if exp_bal is not None and closing != exp_bal:
        bal_errors.append(f"Closing Balance mismatch: computed {closing}, expected {exp_bal}")
    if exp_dr_c is not None and dr_count != exp_dr_c:
        bal_errors.append(f"Debit count mismatch: computed {dr_count}, expected {exp_dr_c}")
    if exp_cr_c is not None and cr_count != exp_cr_c:
        bal_errors.append(f"Credit count mismatch: computed {cr_count}, expected {exp_cr_c}")

    is_verified = (
        len(rows) > 0
        and len(bal_errors) == 0
        and (exp_w is None or tot_w == exp_w)
        and (exp_d is None or tot_d == exp_d)
        and (exp_bal is None or closing == exp_bal)
        and (exp_dr_c is None or dr_count == exp_dr_c)
        and (exp_cr_c is None or cr_count == exp_cr_c)
    )
    ver_mode = (
        "HDFC 3-Layer (Opening Bal + Running Bal + Summary)" + (" [OCR]" if metadata.is_ocr else "")
        if summary
        else "Running Balance Check (HDFC Bank)"
    )
    rep = ReconciliationReport(
        source_file=path.name,
        txn_count=len(rows),
        computed_withdrawals=tot_w,
        expected_withdrawals=exp_w,
        computed_deposits=tot_d,
        expected_deposits=exp_d,
        closing_balance=closing,
        expected_closing_balance=exp_bal,
        page_checks=[],
        balance_errors=bal_errors,
        is_verified=is_verified,
        verification_mode=ver_mode,
        brought_forward=bf,
        expected_dr_count=exp_dr_c,
        expected_cr_count=exp_cr_c,
    )
    return ParsedStatement(metadata=metadata, transactions=rows, reconciliation=rep)


def _extract_idfc_metadata(
    page0,
    pdf_path: Path,
    page_count: int,
    is_readonly: bool,
    default_home_branch: str,
) -> tuple[StatementMetadata, dict[str, Decimal | None]]:
    """Extract IDFC FIRST Bank account metadata and Page-1 summary box totals."""
    txt_layout = page0.extract_text(layout=True) or ""
    txt_plain = page0.extract_text() or ""
    up = f"{txt_plain}\n{txt_layout}".upper()

    acct_no = ""
    for pat in (
        r"ACCOUNT\s*(?:NO|NUMBER)\s*[:\-]?\s*([0-9]{6,20})",
        r"A/C\s*(?:NO|NUMBER)?\s*[:\-]?\s*([0-9]{6,20})",
    ):
        m = re.search(pat, up)
        if m:
            acct_no = m.group(1)
            break

    ifsc = ""
    m_ifsc = re.search(r"\b(IDFB0[A-Z0-9]{6})\b", up)
    if m_ifsc:
        ifsc = m_ifsc.group(1)

    acct_type = "UNKNOWN"
    m_type = re.search(r"ACCOUNT\s*TYPE\s*[:\-]\s*([A-Z0-9 ]+)", up)
    if m_type:
        acct_type = _detect_acct_type(m_type.group(1))
    if acct_type == "UNKNOWN":
        acct_type = _detect_acct_type(up)

    home_branch = default_home_branch.upper()
    m_br = re.search(r"ACCOUNT\s*BRANCH\s*[:\-]\s*([^\n]+)", txt_layout, re.IGNORECASE)
    if not m_br:
        m_br = re.search(r"ACCOUNT\s*BRANCH\s*[:\-]\s*([^\n]+)", txt_plain, re.IGNORECASE)
    if m_br:
        cand_br = re.split(r"\s{2,}", m_br.group(1).strip())[0].strip()
        cand_br = re.sub(r"\bBRANCH\b", "", cand_br, flags=re.IGNORECASE).strip(" .,-:")
        if cand_br:
            home_branch = cand_br.upper()[:40]

    account_holder = ""
    m_holder = re.search(r"CUSTOMER\s*NAME\s*[:\-]\s*([^\n]+)", txt_layout, re.IGNORECASE)
    if m_holder:
        cand_h = re.split(r"ACCOUNT\s*BRANCH|\s{3,}", m_holder.group(1).strip(), maxsplit=1)[0].strip()
        if cand_h and not re.fullmatch(r"[\d\s\-]+", cand_h):
            account_holder = cand_h[:80]

    period_from = ""
    period_to = ""
    m_per = re.search(
        r"STATEMENT\s*PERIOD\s*[:\-]\s*([0-9A-Za-z\-/ ]+?)\s+TO\s+([0-9A-Za-z\-/ ]+)",
        up,
    )
    if m_per:
        p1_s = m_per.group(1).strip()
        p2_s = m_per.group(2).strip()
        d1 = _parse_date(p1_s)
        d2 = _parse_date(p2_s)
        period_from = d1.strftime("%d-%m-%Y") if d1 else p1_s
        period_to = d2.strftime("%d-%m-%Y") if d2 else p2_s

    summary: dict[str, Decimal | None] = {
        "brought_forward": None,
        "expected_withdrawals": None,
        "expected_deposits": None,
        "expected_closing_balance": None,
    }
    for tbl in page0.extract_tables() or []:
        if not tbl or len(tbl) < 2:
            continue
        hdr_cells = [re.sub(r"\s+", " ", str(c or "").strip().lower()) for c in tbl[0]]
        joined_hdr = " ".join(hdr_cells)
        if "opening balance" in joined_hdr and "total debit" in joined_hdr:
            val_cells = [re.sub(r"\s+", " ", str(c or "").strip()) for c in tbl[1]]
            for ci, h in enumerate(hdr_cells):
                if ci >= len(val_cells):
                    continue
                v = val_cells[ci]
                if not v:
                    continue
                if "opening balance" in h:
                    summary["brought_forward"], _ = _parse_bal(v)
                elif "total debit" in h:
                    summary["expected_withdrawals"] = _to_dec(v)
                elif "total credit" in h:
                    summary["expected_deposits"] = _to_dec(v)
                elif "closing balance" in h:
                    summary["expected_closing_balance"], _ = _parse_bal(v)
            break

    if summary["brought_forward"] is None and summary["expected_withdrawals"] is None:
        m_sum = re.search(
            r"Opening\s+Balance\s+Total\s+Debit\s+Total\s+Credit\s+Closing\s+Balance\s+"
            r"(-?[\d,]+\.\d{2}(?:\s*(?:Cr|Dr))?)\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2}(?:\s*(?:Cr|Dr))?)",
            txt_plain,
            re.IGNORECASE,
        )
        if m_sum:
            summary["brought_forward"], _ = _parse_bal(m_sum.group(1))
            summary["expected_withdrawals"] = _to_dec(m_sum.group(2))
            summary["expected_deposits"] = _to_dec(m_sum.group(3))
            summary["expected_closing_balance"], _ = _parse_bal(m_sum.group(4))

    acct_label = make_account_label("IDFC FIRST Bank", acct_type, acct_no, pdf_path.name)
    meta = StatementMetadata(
        source_file=pdf_path.name,
        file_path=str(pdf_path),
        bank_name="IDFC FIRST Bank",
        account_no=acct_no,
        account_holder=account_holder,
        ifsc=ifsc,
        home_branch=home_branch,
        period_from=period_from,
        period_to=period_to,
        page_count=page_count,
        is_readonly=is_readonly,
        account_type=acct_type,
        account_label=acct_label,
        parser_used="idfc_pdf",
        is_ocr=False,
    )
    return meta, summary


def _normalize_ocr_digits(s: str) -> str:
    return s.replace("O", "0").replace("o", "0")


def _parse_idfc_date_prefix(text: str):
    """Extract a leading transaction date from an IDFC OCR cell (handles merged date+time/value-date)."""
    s = (text or "").strip()
    if not s:
        return None
    for pat, fix_o in (
        (r"^([0-9Oo]{2}[/-][0-9Oo]{2}[/-][0-9Oo]{2})(?=[0-9Oo]{2}:)", True),
        (r"^([0-9Oo]{2}[/-][0-9Oo]{2}[/-][0-9Oo]{4})(?=[\s/A-Za-z]|$)", True),
        (r"^([0-9Oo]{2}[/-][0-9Oo]{2}[/-][0-9Oo]{2})(?=[\s/A-Za-z]|$)", True),
        (r"^([0-9Oo]{2}[-\s][A-Za-z]{3}[-\s][0-9Oo]{2,4})(?=[\s/]|$)", False),
    ):
        m = re.match(pat, s)
        if m:
            cand = _normalize_ocr_digits(m.group(1)) if fix_o else m.group(1)
            dt = _parse_date(cand)
            if dt is not None:
                return dt
    return None


def _strip_idfc_date_prefix(text: str) -> str:
    """Strip leading Date/Time/Value-Date prefixes when OCR merges them into Particulars."""
    s = (text or "").strip()
    # Handle cases where leading box started mid-time like ":30 20/07/25 LOUNGE/..." or ":46 16/07/25 ..."
    s = re.sub(r"^\s*:\s*\d{2}\s*", "", s)
    # Strip up to two leading date tokens plus optional HH:MM(:SS)
    for _ in range(2):
        m = re.match(
            r"^\s*(?:[0-9Oo]{2}[/-][0-9Oo]{2}[/-][0-9Oo]{2,4}(?:\s*[0-9Oo]{2}:[0-9Oo]{2}(?::[0-9Oo]{2})?)?|"
            r"[0-9Oo]{2}[-\s][A-Za-z]{3}[-\s][0-9Oo]{2,4})\s*",
            s,
        )
        if m:
            s = s[m.end() :]
        else:
            break
    return s.strip()


def _clean_ocr_amt_str(text: str) -> str:
    raw = str(text or "").strip()
    s = re.sub(r"[\s:;.,]+$", "", raw)
    # Strip stray OCR noise after Cr/Dr or after a standalone amount
    m_cr = re.match(r"^(-?[\d,.]+\.\d{2})\s*(Cr|Dr)\b", raw, re.IGNORECASE)
    if m_cr:
        s = f"{m_cr.group(1)}{m_cr.group(2)}"
    else:
        m_num = re.match(r"^(-?[\d,.]+\.\d{2})(?:\s*[:;.,]+|\s+[A-Za-z_]\S*)?$", raw)
        if m_num:
            s = m_num.group(1)
    s = re.sub(r"(?<=\d)\.(?=\d{3}(?:,\d{3})*\.\d{2})", ",", s)
    return s


def _group_ocr_lines(boxes: list[dict], y_tol: float = 5.0) -> list[list[dict]]:
    sorted_b = sorted(boxes, key=lambda b: (round(b["y"] / 4.0), b["x"]))
    lines: list[list[dict]] = []
    for b in sorted_b:
        if not lines or abs(b["y"] - lines[-1][0]["y"]) > y_tol:
            lines.append([b])
        else:
            lines[-1].append(b)
    for ln in lines:
        ln.sort(key=lambda b: b["x"])
    return lines


def _extract_idfc_ocr_metadata_and_summary(
    p1_boxes: list[dict],
    pdf_path: Path,
    page_count: int,
    is_readonly: bool,
    default_home_branch: str,
) -> tuple[StatementMetadata, dict[str, Decimal | None]]:
    top_boxes = [b for b in p1_boxes if b["y"] < 445.0]
    lines = _group_ocr_lines(top_boxes, y_tol=5.0)
    plain_lines = [" ".join(b["text"] for b in ln) for ln in lines]
    txt_plain = "\n".join(plain_lines)
    up = txt_plain.upper()

    acct_no = ""
    for pat in (
        r"ACCOUNT\s*(?:NO|NUMBER)\s*[:\-]?\s*([0-9]{6,20})",
        r"A/C\s*(?:NO|NUMBER)?\s*[:\-]?\s*([0-9]{6,20})",
    ):
        m = re.search(pat, up)
        if m:
            acct_no = m.group(1)
            break

    ifsc = ""
    m_ifsc = re.search(r"\b(IDFB0[A-Z0-9]{6})\b", up)
    if m_ifsc:
        ifsc = m_ifsc.group(1)

    acct_type = "UNKNOWN"
    m_type = re.search(r"ACCOUNT\s*TYPE\s*[:\-]\s*([A-Z0-9 ]+)", up)
    if m_type:
        acct_type = _detect_acct_type(m_type.group(1))
    if acct_type == "UNKNOWN":
        acct_type = _detect_acct_type(up)

    home_branch = default_home_branch.upper()
    m_br = re.search(r"ACCOUNT\s*BRANCH\s*[:\-]\s*([^\n]+)", txt_plain, re.IGNORECASE)
    if m_br:
        cand_br = re.sub(r"\bBRANCH\b", "", m_br.group(1), flags=re.IGNORECASE).strip(" .,-:")
        if cand_br:
            home_branch = cand_br.upper()[:40]

    account_holder = ""
    m_holder = re.search(r"CUSTOMER\s*NAME\s*[:\-]\s*([^\n]+)", txt_plain, re.IGNORECASE)
    if m_holder:
        cand_h = re.split(r"ACCOUNT\s*BRANCH|\s{3,}", m_holder.group(1).strip(), maxsplit=1)[0].strip()
        if cand_h and not re.fullmatch(r"[\d\s\-]+", cand_h):
            account_holder = cand_h[:80]

    period_from = ""
    period_to = ""
    m_per = re.search(
        r"STATEMENT\s*(?:PERIOD|FOR)\s*[:\-]?\s*([0-9A-Za-z\-/ ]+?)\s+TO\s+([0-9A-Za-z\-/ ]+)",
        up,
    )
    if m_per:
        p1_s = m_per.group(1).strip()
        p2_s = m_per.group(2).strip()
        d1 = _parse_date(p1_s)
        d2 = _parse_date(p2_s)
        period_from = d1.strftime("%d-%m-%Y") if d1 else p1_s
        period_to = d2.strftime("%d-%m-%Y") if d2 else p2_s

    summary: dict[str, Decimal | None] = {
        "brought_forward": None,
        "expected_withdrawals": None,
        "expected_deposits": None,
        "expected_closing_balance": None,
    }
    for ln in lines:
        joined = " ".join(b["text"].lower() for b in ln)
        joined_compact = re.sub(r"\s+", "", joined)
        if "openingbalance" in joined_compact and ("totaldebit" in joined_compact or "totalcredit" in joined_compact):
            hdr_y2 = max(b["y2"] for b in ln)
            role_cx: list[tuple[str, float]] = []
            for b in ln:
                bl = b["text"].lower()
                cx = (b["x"] + b["x2"]) / 2.0
                if "opening" in bl:
                    role_cx.append(("bf", cx))
                elif "debit" in bl:
                    role_cx.append(("wd", cx))
                elif "credit" in bl:
                    role_cx.append(("dep", cx))
                elif "closing" in bl:
                    role_cx.append(("cb", cx))
            if not any(r == "cb" for r, _ in role_cx):
                wd_dep_xs = [cx for r, cx in role_cx if r in ("wd", "dep")]
                min_cb_x = max(wd_dep_xs) if wd_dep_xs else -1.0
                bal_cands = [
                    (b, (b["x"] + b["x2"]) / 2.0)
                    for b in ln
                    if "balance" in b["text"].lower()
                    and "opening" not in b["text"].lower()
                    and ((b["x"] + b["x2"]) / 2.0) > min_cb_x
                ]
                if bal_cands:
                    role_cx.append(("cb", max(bal_cands, key=lambda item: item[1])[1]))
            val_boxes = [b for b in p1_boxes if (hdr_y2 - 2.0) <= b["y"] <= (hdr_y2 + 28.0)]
            for vb in val_boxes:
                cleaned = _clean_ocr_amt_str(vb["text"])
                if not _NUM_RE.match(cleaned) or not role_cx:
                    continue
                if not re.search(r"(?:Cr|Dr)$", cleaned, re.IGNORECASE):
                    for adj in val_boxes:
                        at = adj["text"].strip().upper()
                        if at in ("CR", "DR") and abs(adj["y"] - vb["y"]) <= 5.0 and (vb["x2"] - 2.0) <= adj["x"] <= (vb["x2"] + 24.0):
                            cleaned = f"{cleaned}{at}"
                            break
                vcx = (vb["x"] + vb["x2"]) / 2.0
                nearest = min(role_cx, key=lambda rc: abs(rc[1] - vcx))[0]
                if nearest == "bf":
                    summary["brought_forward"], _ = _parse_bal(cleaned)
                elif nearest == "wd":
                    summary["expected_withdrawals"] = _to_dec(cleaned)
                elif nearest == "dep":
                    summary["expected_deposits"] = _to_dec(cleaned)
                elif nearest == "cb":
                    summary["expected_closing_balance"], _ = _parse_bal(cleaned)
            break

    acct_label = make_account_label("IDFC FIRST Bank", acct_type, acct_no, pdf_path.name)
    meta = StatementMetadata(
        source_file=pdf_path.name,
        file_path=str(pdf_path),
        bank_name="IDFC FIRST Bank",
        account_no=acct_no,
        account_holder=account_holder,
        ifsc=ifsc,
        home_branch=home_branch,
        period_from=period_from,
        period_to=period_to,
        page_count=page_count,
        is_readonly=is_readonly,
        account_type=acct_type,
        account_label=acct_label,
        parser_used="idfc_pdf_ocr",
        is_ocr=True,
    )
    return meta, summary


def _detect_idfc_ocr_columns(boxes: list[dict], pw: float, ph: float) -> tuple[float, dict[str, tuple[float, float]]] | None:
    """Detect IDFC OCR table header bottom Y and column X intervals for a single page."""
    lines = _group_ocr_lines([b for b in boxes if b["y"] < ph * 0.65], y_tol=6.0)
    for ln in lines:
        joined = " ".join(b["text"].lower() for b in ln)
        if "date" in joined and ("details" in joined or "particular" in joined) and "balance" in joined and (
            "debit" in joined or "credit" in joined
        ):
            hdr_top = min(b["y"] for b in ln)
            hdr_bot = max(b["y2"] for b in ln) + 2.0
            # Include wrapped sub-header word like "Time" directly under "Date and Value Date"
            for b in boxes:
                if hdr_top < b["y"] <= hdr_bot + 14.0 and b["x"] < pw * 0.25 and b["text"].strip().lower() == "time":
                    hdr_bot = max(hdr_bot, b["y2"] + 2.0)

            date_boxes = [b for b in ln if "date" in b["text"].lower()]
            part_boxes = [
                b for b in ln if any(k in b["text"].lower() for k in ("transaction", "details", "particular", "narration"))
            ]
            chq_boxes = [b for b in ln if any(k in b["text"].lower() for k in ("cheque", "chq"))]
            wd_boxes = [b for b in ln if any(k in b["text"].lower() for k in ("debit", "withdrawal"))]
            dep_boxes = [b for b in ln if any(k in b["text"].lower() for k in ("credit", "deposit"))]
            bal_boxes = [b for b in ln if "balance" in b["text"].lower()]

            if not date_boxes or not part_boxes or not bal_boxes:
                return None

            date_x2 = max(b["x2"] for b in date_boxes)
            part_x0 = min(b["x"] for b in part_boxes)
            details_x_min = min(date_x2 + 8.0, part_x0 - 15.0) if part_x0 > date_x2 + 15.0 else (date_x2 + 4.0)

            centers: list[tuple[str, float]] = [("particulars", sum(b["x"] + b["x2"] for b in part_boxes) / (2.0 * len(part_boxes)))]
            if chq_boxes:
                centers.append(("chq", sum(b["x"] + b["x2"] for b in chq_boxes) / (2.0 * len(chq_boxes))))
            if wd_boxes:
                centers.append(("wd", sum(b["x"] + b["x2"] for b in wd_boxes) / (2.0 * len(wd_boxes))))
            if dep_boxes:
                centers.append(("dep", sum(b["x"] + b["x2"] for b in dep_boxes) / (2.0 * len(dep_boxes))))
            centers.append(("bal", sum(b["x"] + b["x2"] for b in bal_boxes) / (2.0 * len(bal_boxes))))
            centers.sort(key=lambda c: c[1])

            cols: dict[str, tuple[float, float]] = {"date": (0.0, details_x_min)}
            prev_x = details_x_min
            for idx, (role, cx) in enumerate(centers):
                if idx + 1 < len(centers):
                    nxt_x = (cx + centers[idx + 1][1]) / 2.0
                else:
                    nxt_x = pw + 20.0
                cols[role] = (prev_x, nxt_x)
                prev_x = nxt_x
            return hdr_bot, cols
    return None


def _segment_idfc_ocr_rows(
    tbl_words: list[dict],
    date_anchors: list[tuple[float, object]],
    hdr_bot: float,
    stop_y: float,
) -> tuple[float, list[tuple[float, float]]]:
    """Segment table into vertical row bands around middle-aligned IDFC date anchors."""
    if not tbl_words:
        return hdr_bot, []

    intervals = sorted((w["y"], w["y2"]) for w in tbl_words)
    merged: list[list[float]] = []
    for y0, y1 in intervals:
        if not merged or y0 > merged[-1][1] + 0.5:
            merged.append([y0, y1])
        else:
            merged[-1][1] = max(merged[-1][1], y1)

    gaps: list[tuple[float, float]] = []
    for i in range(len(merged) - 1):
        g0, g1 = merged[i][1], merged[i + 1][0]
        if g1 > g0:
            gaps.append((g0, g1))

    # Top boundary of row 0: lowest real inter-row gap (>= 4.5pt) above anchor 0
    y0 = date_anchors[0][0]
    above_gaps = [g for g in gaps if g[1] <= y0 + 1.0 and (g[1] - g[0]) >= 4.5]
    top_0 = ((above_gaps[-1][0] + above_gaps[-1][1]) / 2.0) if above_gaps else hdr_bot

    # Bound each anchor strictly to its own contiguous visual block (isolates any missed-date orphan rows)
    bands: list[tuple[float, float]] = []
    for i, (ya, _) in enumerate(date_anchors):
        prev_y = date_anchors[i - 1][0] if i > 0 else hdr_bot
        next_y = date_anchors[i + 1][0] if i + 1 < len(date_anchors) else stop_y

        if i == 0:
            row_top = top_0
        else:
            up_gaps = [g for g in gaps if g[0] >= prev_y - 2.0 and g[1] <= ya + 1.0 and (g[1] - g[0]) >= 4.5]
            if up_gaps:
                row_top = (up_gaps[-1][0] + up_gaps[-1][1]) / 2.0
            else:
                cand = [g for g in gaps if g[0] >= prev_y - 2.0 and g[1] <= ya + 2.0]
                row_top = ((max(cand, key=lambda g: g[1] - g[0])[0] + max(cand, key=lambda g: g[1] - g[0])[1]) / 2.0) if cand else ((prev_y + ya) / 2.0)

        if i + 1 == len(date_anchors):
            dn_gaps = [g for g in gaps if g[0] >= ya - 1.0 and (g[1] - g[0]) >= 4.5]
            row_bot = ((dn_gaps[0][0] + dn_gaps[0][1]) / 2.0) if dn_gaps else stop_y
        else:
            dn_gaps = [g for g in gaps if g[0] >= ya - 1.0 and g[1] <= next_y + 2.0 and (g[1] - g[0]) >= 4.5]
            if dn_gaps:
                row_bot = (dn_gaps[0][0] + dn_gaps[0][1]) / 2.0
            else:
                cand = [g for g in gaps if g[0] >= ya - 2.0 and g[1] <= next_y + 2.0]
                best_c = max(cand, key=lambda g: g[1] - g[0]) if cand else None
                row_bot = ((best_c[0] + best_c[1]) / 2.0) if best_c else ((ya + next_y) / 2.0)

        bands.append((row_top, max(row_top + 1.0, row_bot)))

    return top_0, bands


def _parse_idfc_via_ocr(
    path: Path,
    password: str,
    is_readonly: bool,
    default_home_branch: str,
    ocr_cache_dir: str | Path | None,
) -> ParsedStatement:
    """Parse scanned / image-only IDFC FIRST Bank PDF statements using offline RapidOCR."""
    ocr_pages, _ = ocr_pdf_pages(path, password=password, cache_dir=ocr_cache_dir, scale=3.0)
    if not ocr_pages:
        raise ValueError("Empty IDFC OCR output")

    metadata, summary = _extract_idfc_ocr_metadata_and_summary(
        ocr_pages[0]["boxes"],
        path,
        page_count=len(ocr_pages),
        is_readonly=is_readonly,
        default_home_branch=default_home_branch,
    )

    rows: list[RawTransaction] = []
    row_counter = 0
    last_cols: dict[str, tuple[float, float]] | None = None

    for page_no, pg in enumerate(ocr_pages, start=1):
        boxes = pg.get("boxes") or []
        if not boxes:
            continue
        pw = float(pg.get("width") or 595.0)
        ph = float(pg.get("height") or 842.0)
        col_det = _detect_idfc_ocr_columns(boxes, pw, ph)
        if col_det is not None:
            hdr_bot, cols = col_det
            last_cols = cols
        elif last_cols is not None and page_no > 1:
            hdr_bot = 0.0
            cols = last_cols
        else:
            continue

        ftr_ys = [
            b["y"]
            for b in boxes
            if b["y"] > ph * 0.85
            and any(k in b["text"].lower() for k in ("idfc first", "registered office", "page "))
        ]
        stop_y = (min(ftr_ys) - 3.0) if ftr_ys else (ph - 45.0)

        tbl_words = [b for b in boxes if hdr_bot <= ((b["y"] + b["y2"]) / 2.0) < stop_y]
        if not tbl_words:
            continue

        # Capture "Opening Balance" brought-forward row if present before transactions
        details_lo, details_hi = cols["particulars"]
        bal_lo, bal_hi = cols["bal"]
        for ln in _group_ocr_lines([w for w in tbl_words if w["y"] < hdr_bot + 45.0], y_tol=5.0):
            ln_txt = " ".join(w["text"].lower() for w in ln)
            if "openingbalance" in re.sub(r"\s+", "", ln_txt):
                for w in ln:
                    cx = (w["x"] + w["x2"]) / 2.0
                    if bal_lo <= cx < bal_hi:
                        cleaned = _clean_ocr_amt_str(w["text"])
                        if _NUM_RE.match(cleaned) and summary["brought_forward"] is None:
                            summary["brought_forward"], _ = _parse_bal(cleaned)
                tbl_words = [w for w in tbl_words if w not in ln]
                break

        # Collect leftmost Transaction Date anchors in the Date column (group by line Y, then pick min X)
        date_cands: list[tuple[float, float, object]] = []
        for w in tbl_words:
            if w["x"] < details_lo - 10.0:
                dt = _parse_idfc_date_prefix(w["text"])
                if dt is not None:
                    date_cands.append((w["y"], w["x"], dt))
        date_cands.sort(key=lambda item: item[0])

        date_clusters: list[list[tuple[float, float, object]]] = []
        for cand in date_cands:
            if not date_clusters or abs(cand[0] - date_clusters[-1][0][0]) > 6.5:
                date_clusters.append([cand])
            else:
                date_clusters[-1].append(cand)
        date_anchors: list[tuple[float, object]] = []
        for cl in date_clusters:
            leftmost = min(cl, key=lambda item: item[1])
            date_anchors.append((leftmost[0], leftmost[2]))

        if not date_anchors:
            continue

        top_0, bands = _segment_idfc_ocr_rows(tbl_words, date_anchors, hdr_bot, stop_y)

        # Stitch continuation Particulars lines at top of page > 1 onto previous page's last transaction
        if page_no > 1 and rows and top_0 > hdr_bot + 2.0:
            pre_words = [
                w
                for w in tbl_words
                if w["y2"] <= top_0 + 1.0 and details_lo <= ((w["x"] + w["x2"]) / 2.0) < details_hi
            ]
            if pre_words:
                pre_lines = [" ".join(x["text"] for x in ln) for ln in _group_ocr_lines(pre_words, y_tol=4.5)]
                prev_row = rows[-1]
                prev_row.particulars = _join_lines([prev_row.particulars] + pre_lines)
                prev_row.txn_id = RawTransaction.make_id(
                    prev_row.source_file,
                    prev_row.page_no,
                    prev_row.row_idx,
                    prev_row.date,
                    prev_row.withdrawal,
                    prev_row.deposit,
                    prev_row.balance,
                    prev_row.particulars,
                )

        chq_bounds = cols.get("chq")
        wd_bounds = cols.get("wd")
        dep_bounds = cols.get("dep")

        for idx, ((y_anchor, txn_date), (band_lo, band_hi)) in enumerate(zip(date_anchors, bands)):
            rw = [w for w in tbl_words if band_lo <= ((w["y"] + w["y2"]) / 2.0) < band_hi]
            if not rw:
                continue

            # If an adjacent row's date was missed by OCR so 2 balances sit in one band, keep only words near y_anchor
            bal_cands = sorted(
                [w for w in rw if bal_lo <= ((w["x"] + w["x2"]) / 2.0) < bal_hi and _NUM_RE.match(_clean_ocr_amt_str(w["text"]))],
                key=lambda w: abs(w["y"] - y_anchor),
            )
            if len(bal_cands) >= 2 and abs(bal_cands[0]["y"] - bal_cands[1]["y"]) > 12.0:
                chosen_bal_y = bal_cands[0]["y"]
                other_bal_y = bal_cands[1]["y"]
                cut_y = (chosen_bal_y + other_bal_y) / 2.0
                if other_bal_y < chosen_bal_y:
                    rw = [w for w in rw if ((w["y"] + w["y2"]) / 2.0) >= cut_y]
                else:
                    rw = [w for w in rw if ((w["y"] + w["y2"]) / 2.0) < cut_y]

            part_words: list[dict] = []
            chq_parts: list[str] = []
            wd_vals: list[str] = []
            dep_vals: list[str] = []
            bal_vals: list[str] = []
            bal_type_hint = ""

            for w in sorted(rw, key=lambda z: (round(z["y"] / 4.0), z["x"])):
                cx = (w["x"] + w["x2"]) / 2.0
                # Handle wide boxes that merged Date/Value-Date + first Particulars words
                if w["x"] < details_lo and w["x2"] > details_lo + 8.0 and cx < details_hi:
                    stripped = _strip_idfc_date_prefix(w["text"])
                    if stripped:
                        part_words.append({**w, "text": stripped})
                elif details_lo <= cx < details_hi:
                    part_words.append(w)
                elif chq_bounds and chq_bounds[0] <= cx < chq_bounds[1]:
                    tok = w["text"].strip()
                    if tok and tok not in ("-", "--"):
                        chq_parts.append(tok)
                elif wd_bounds and wd_bounds[0] <= cx < wd_bounds[1]:
                    cleaned = _clean_ocr_amt_str(w["text"])
                    if _NUM_RE.match(cleaned):
                        wd_vals.append(cleaned)
                elif dep_bounds and dep_bounds[0] <= cx < dep_bounds[1]:
                    cleaned = _clean_ocr_amt_str(w["text"])
                    if _NUM_RE.match(cleaned):
                        dep_vals.append(cleaned)
                elif bal_lo <= cx < bal_hi:
                    tok_up = w["text"].strip().upper()
                    if tok_up in ("CR", "DR"):
                        bal_type_hint = tok_up
                    else:
                        cleaned = _clean_ocr_amt_str(w["text"])
                        if _NUM_RE.match(cleaned):
                            bal_vals.append(cleaned)

            part_lines = [" ".join(x["text"] for x in ln) for ln in _group_ocr_lines(part_words, y_tol=4.5)]
            particulars = _join_lines(part_lines) or "TRANSACTION"
            chq_no = "".join(chq_parts)
            wd = _to_dec(wd_vals[0]) if wd_vals else Decimal("0.00")
            dep = _to_dec(dep_vals[0]) if dep_vals else Decimal("0.00")
            bal_raw = bal_vals[0] if bal_vals else ""
            if bal_raw and bal_type_hint and not re.search(r"(?:Cr|Dr)$", bal_raw, re.IGNORECASE):
                bal_raw = f"{bal_raw}{bal_type_hint}"
            bal, btype = _parse_bal(bal_raw) if bal_raw else (None, "Cr")

            row_counter += 1
            rows.append(
                RawTransaction(
                    txn_id=RawTransaction.make_id(path.name, page_no, row_counter, txn_date, wd, dep, bal, particulars),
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

    if not rows:
        return ParsedStatement(
            metadata=metadata,
            transactions=[],
            reconciliation=ReconciliationReport(
                source_file=path.name,
                txn_count=0,
                computed_withdrawals=Decimal("0.00"),
                expected_withdrawals=summary.get("expected_withdrawals"),
                computed_deposits=Decimal("0.00"),
                expected_deposits=summary.get("expected_deposits"),
                closing_balance=None,
                expected_closing_balance=summary.get("expected_closing_balance"),
                page_checks=[],
                balance_errors=["No transactions found in scanned IDFC PDF"],
                is_verified=False,
                verification_mode="IDFC 3-Layer [OCR]",
                brought_forward=summary.get("brought_forward"),
            ),
        )

    if not metadata.period_from:
        metadata.period_from = min(t.date for t in rows).strftime("%d-%m-%Y")
    if not metadata.period_to:
        metadata.period_to = max(t.date for t in rows).strftime("%d-%m-%Y")

    bal_errors: list[str] = []
    bf = summary.get("brought_forward")
    if bf is not None and rows[0].balance is not None:
        exp0 = bf + rows[0].deposit - rows[0].withdrawal
        if exp0 != rows[0].balance:
            bal_errors.append(
                f"Page {rows[0].page_no} Row {rows[0].row_idx} ({rows[0].date}): "
                f"expected {exp0} from Opening Balance {bf}, found {rows[0].balance}"
            )
    for i in range(1, len(rows)):
        prev, cur = rows[i - 1], rows[i]
        if prev.balance is not None and cur.balance is not None:
            exp = prev.balance + cur.deposit - cur.withdrawal
            if exp != cur.balance:
                bal_errors.append(f"Page {cur.page_no} Row {cur.row_idx} ({cur.date}): expected {exp}, found {cur.balance}")

    tot_w = sum((t.withdrawal for t in rows), Decimal("0.00"))
    tot_d = sum((t.deposit for t in rows), Decimal("0.00"))
    closing = rows[-1].balance
    exp_w = summary.get("expected_withdrawals")
    exp_d = summary.get("expected_deposits")
    exp_bal = summary.get("expected_closing_balance")
    if exp_w is not None and tot_w != exp_w:
        bal_errors.append(f"Total Debit mismatch: computed {tot_w}, expected {exp_w}")
    if exp_d is not None and tot_d != exp_d:
        bal_errors.append(f"Total Credit mismatch: computed {tot_d}, expected {exp_d}")
    if exp_bal is not None and closing != exp_bal:
        bal_errors.append(f"Closing Balance mismatch: computed {closing}, expected {exp_bal}")

    has_summary = any(v is not None for v in (bf, exp_w, exp_d, exp_bal))
    rep = ReconciliationReport(
        source_file=path.name,
        txn_count=len(rows),
        computed_withdrawals=tot_w,
        expected_withdrawals=exp_w,
        computed_deposits=tot_d,
        expected_deposits=exp_d,
        closing_balance=closing,
        expected_closing_balance=exp_bal,
        page_checks=[],
        balance_errors=bal_errors,
        is_verified=len(rows) > 0 and len(bal_errors) == 0,
        verification_mode=(
            "IDFC 3-Layer (Opening Bal + Running Bal + Summary) [OCR]"
            if has_summary
            else "Running Balance Check (IDFC FIRST Bank) [OCR]"
        ),
        brought_forward=bf,
    )
    return ParsedStatement(metadata=metadata, transactions=rows, reconciliation=rep)


def parse_idfc_pdf(
    pdf_path: str | Path,
    password: str = "",
    is_readonly: bool = False,
    default_home_branch: str = "SHILLONG",
    ocr_cache_dir: str | Path | None = None,
) -> ParsedStatement:
    path = Path(pdf_path)
    _check_pdf_unlocked(path, password)

    rows: list[RawTransaction] = []
    summary: dict[str, Decimal | None] = {
        "brought_forward": None,
        "expected_withdrawals": None,
        "expected_deposits": None,
        "expected_closing_balance": None,
    }
    row_counter = 0
    last_col_map: dict[str, int] | None = None

    with pdfplumber.open(str(path), password=password or None) as pdf:
        if not pdf.pages:
            raise ValueError("Empty IDFC PDF")
        p0_words = pdf.pages[0].extract_words(keep_blank_chars=False) or []
        if len(p0_words) < 15:
            pdf.pages[0].flush_cache()
            return _parse_idfc_via_ocr(path, password, is_readonly, default_home_branch, ocr_cache_dir)
        metadata, summary = _extract_idfc_metadata(
            pdf.pages[0],
            path,
            page_count=len(pdf.pages),
            is_readonly=is_readonly,
            default_home_branch=default_home_branch,
        )

        for page_no, page in enumerate(pdf.pages, start=1):
            tables = page.extract_tables() or []
            for tbl in tables:
                if not tbl or not tbl[0] or len(tbl[0]) < 5:
                    continue
                first_row_joined = " ".join(re.sub(r"\s+", " ", str(c or "").strip().lower()) for c in tbl[0])
                if "opening balance" in first_row_joined and "total debit" in first_row_joined:
                    continue

                hdr_idx = -1
                col_map: dict[str, int] = {}
                for ri, row in enumerate(tbl[:4]):
                    cells = [re.sub(r"\s+", " ", str(c or "").strip().lower()) for c in row]
                    joined = " ".join(cells)
                    if "date" in joined and any(
                        k in joined for k in ("particular", "narration", "description", "debit", "credit", "balance")
                    ):
                        hdr_idx = ri
                        for ci, h in enumerate(cells):
                            if "date" in h and "value" not in h and "date" not in col_map:
                                col_map["date"] = ci
                            elif any(k in h for k in ("particular", "narration", "description", "details")):
                                col_map.setdefault("particulars", ci)
                            elif any(k in h for k in ("chq", "cheque", "ref")):
                                col_map.setdefault("chq", ci)
                            elif any(k in h for k in ("debit", "withdrawal")):
                                col_map.setdefault("wd", ci)
                            elif any(k in h for k in ("credit", "deposit")):
                                col_map.setdefault("dep", ci)
                            elif "balance" in h:
                                col_map.setdefault("bal", ci)
                        if "date" not in col_map:
                            for ci, h in enumerate(cells):
                                if "date" in h:
                                    col_map["date"] = ci
                                    break
                        last_col_map = col_map
                        break

                if hdr_idx < 0:
                    if last_col_map is not None and len(tbl[0]) > max(last_col_map.values()):
                        col_map = last_col_map
                        hdr_idx = -1
                    else:
                        continue
                if "date" not in col_map or "particulars" not in col_map:
                    continue

                for row in tbl[hdr_idx + 1 :]:
                    if not row or len(row) <= max(col_map.values()):
                        continue
                    d_str = re.sub(r"\s+", " ", str(row[col_map["date"]] or "").strip())
                    part = re.sub(r"\s+", " ", str(row[col_map["particulars"]] or "").strip())
                    txn_date = _parse_date(d_str)
                    if txn_date is None:
                        if "opening balance" in part.lower() and "bal" in col_map:
                            bf_bal, _ = _parse_bal(row[col_map["bal"]])
                            if summary["brought_forward"] is None and bf_bal is not None:
                                summary["brought_forward"] = bf_bal
                        continue
                    if not part:
                        continue

                    chq = re.sub(r"\s+", " ", str(row[col_map["chq"]] or "").strip()) if "chq" in col_map else ""
                    wd = _to_dec(row[col_map["wd"]]) if "wd" in col_map else Decimal("0.00")
                    dep = _to_dec(row[col_map["dep"]]) if "dep" in col_map else Decimal("0.00")
                    bal, btype = _parse_bal(row[col_map["bal"]]) if "bal" in col_map else (None, "Cr")

                    row_counter += 1
                    rows.append(
                        RawTransaction(
                            txn_id=RawTransaction.make_id(path.name, page_no, row_counter, txn_date, wd, dep, bal, part),
                            date=txn_date,
                            particulars=part,
                            chq_no=chq,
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
            page.flush_cache()

    if not rows:
        return _parse_with_pdfplumber_tables(path, "IDFC FIRST Bank", "idfc_pdf", password, is_readonly, default_home_branch)

    if not metadata.period_from:
        metadata.period_from = min(t.date for t in rows).strftime("%d-%m-%Y")
    if not metadata.period_to:
        metadata.period_to = max(t.date for t in rows).strftime("%d-%m-%Y")

    bal_errors: list[str] = []
    bf = summary.get("brought_forward")
    if bf is not None and rows and rows[0].balance is not None:
        exp0 = bf + rows[0].deposit - rows[0].withdrawal
        if exp0 != rows[0].balance:
            bal_errors.append(
                f"Page {rows[0].page_no} Row {rows[0].row_idx} ({rows[0].date}): "
                f"expected {exp0} from Opening Balance {bf}, found {rows[0].balance}"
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

    exp_w = summary.get("expected_withdrawals")
    exp_d = summary.get("expected_deposits")
    exp_bal = summary.get("expected_closing_balance")
    if exp_w is not None and tot_w != exp_w:
        bal_errors.append(f"Total Debit mismatch: computed {tot_w}, expected {exp_w}")
    if exp_d is not None and tot_d != exp_d:
        bal_errors.append(f"Total Credit mismatch: computed {tot_d}, expected {exp_d}")
    if exp_bal is not None and closing != exp_bal:
        bal_errors.append(f"Closing Balance mismatch: computed {closing}, expected {exp_bal}")

    has_summary = any(v is not None for v in (bf, exp_w, exp_d, exp_bal))
    rep = ReconciliationReport(
        source_file=path.name,
        txn_count=len(rows),
        computed_withdrawals=tot_w,
        expected_withdrawals=exp_w,
        computed_deposits=tot_d,
        expected_deposits=exp_d,
        closing_balance=closing,
        expected_closing_balance=exp_bal,
        page_checks=[],
        balance_errors=bal_errors,
        is_verified=len(rows) > 0 and len(bal_errors) == 0,
        verification_mode="IDFC 3-Layer (Opening Bal + Running Bal + Summary)" if has_summary else "Running Balance Check (IDFC FIRST Bank)",
        brought_forward=bf,
    )
    return ParsedStatement(metadata=metadata, transactions=rows, reconciliation=rep)
