"""100% offline statement anonymizer using true PDF redaction (PyMuPDF) to preserve original visual layout."""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import getpass
import io
from pathlib import Path
import re
import sys

import openpyxl
from PIL import Image
import pymupdf
from pypdf import PdfReader

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from parsers.ocr_engine import ocr_pdf_pages

BANKING_WHITELIST_WORDS = {
    "A", "C", "ACCOUNT", "AC", "A/C", "AVG", "BALANCE", "BAL", "BANK", "BRANCH", "BROUGHT", "BY",
    "CARD", "CASH", "CC", "CHQ", "CHEQUE", "CIF", "CKYCR", "CLEAR", "CLEARED", "CLOSING", "CODE",
    "COMPUTER", "CR", "CREDIT", "CREDITS", "CURRENCY", "CURRENT", "CUSTOMER", "DATE",
    "DEBIT", "DEBITS", "DEP", "DEPOSIT", "DEPOSITS", "DESCRIPTION", "DETAILS", "DO", "DR",
    "DRAWING", "DT", "EMAIL", "FEE", "FEES", "FOR", "FORWARD", "FROM", "GENERAL", "GENERATED",
    "GRAND", "ID", "IFSC", "IN", "INCLUDED", "INCLUDING", "INDIA", "INDIVIDUALS", "INITIAL",
    "INR", "INTEREST", "IS", "ISSUANCE", "LAST", "LIEN", "LIMIT", "MAIL", "MICR", "MOD",
    "MODE", "MONTHLY", "NAME", "NARRATION", "NO", "NOMINEE", "NOT", "NUMBER", "OD", "OF",
    "ON", "OPEN", "OPENING", "OPR", "OR", "OTHER", "OVERDRAFT", "PAGE", "PARTICULARS",
    "PAYMENT", "PERIOD", "PH", "PHONE", "PIN", "POST", "POWER", "PRODUCT", "PROPRIETOR",
    "PUBLIC", "RATE", "REF", "REGULAR", "REQUIRE", "REQUIRED", "SB", "SAVING", "SAVINGS",
    "SIGNATURE", "STATEMENT", "STATUS", "SUMMARY", "SYSTEM", "THIS", "TO", "TOTAL",
    "TRANSACTION", "TXN", "TYPE", "UNCLEARED", "VALUE", "VISIT", "WDL", "WELCOME",
    "WITHDRAWAL", "WITHDRAWALS", "BALANCEPARTICULARS", "COUNT", "AT", "AND", "AS",
    "SOUTH", "INDIAN", "STATE", "HDFC", "IDFC", "FIRST", "ICICI", "AXIS", "KOTAK",
    "CANARA", "PNB", "FEDERAL", "INDUSIND", "YES", "BANDHAN", "BARODA", "UNION",
    "SBI", "SIB", "SBIN", "SIBL", "UTIB", "ICIC", "IDFB", "FDRL", "HDFC0", "SBIN0", "SIBL0", "ICIC0", "IDFB0", "FDRL0",
    "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "SEPT", "OCT", "NOV", "DEC",
    "RTGS", "NEFT", "IMPS", "UPI", "MOB", "RRN", "BR", "CDM", "TFR", "SELF", "OWN",
    "ATM", "POS", "SHOPPING", "SI", "CMP", "MANDATE", "INB", "GST", "SMS", "CHG",
    "CHARGE", "CHARGES", "COMMISSION", "DD", "TT", "ISSUED", "BILL", "REALIZE", "CTS",
    "INST", "CENTRLTN", "O/W", "SUCH", "REASONS", "CONNECTIVITY", "FAILURE",
    "HANDLING", "CONSOLIDATED", "KEEPING", "ATMCARD", "AMC", "FAIL", "PMSBY", "RENEWAL",
    "PFN", "CLAIM", "FAMILY", "FRIENDS", "TRANSFER", "QTLY", "FIELD", "TRIP",
    "NA", "P2A", "P2M", "LTD", "LIMITED", "PVT", "CARE", "TOLL", "FREE", "TIME",
    "US", "WWW", "COM", "ORG", "THE", "ANY", "DOES", "YOUR", "OR", "NEVER", "ASKS",
    "PLEASE", "SHARE", "OTP", "PASSWORD", "USERNAME", "MOBILE", "MEDIUM", "VIA",
    "US", "CALL", "OPERATED", "ATTORNEY", "HOLDER", "REVIEW", "EXTRA", "AVAILABLE",
    "UNCLEAR", "DRAWING", "NOMINEE", "CKYC", "OPENED", "STATUS", "ADVANCED",
}

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
IFSC_RE = re.compile(r"\b([A-Z]{4})0[A-Z0-9]{6}\b", re.IGNORECASE)
DATE_ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
DATE_SLASH_RE = re.compile(r"\b(\d{2})/(\d{2})/(\d{2,4})\b")
DATE_DASH_RE = re.compile(r"\b(\d{2})-(\d{2})-(\d{2,4})\b")
DATE_MON_RE = re.compile(r"\b(\d{1,2})([\s\-/])(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\2(\d{2,4})\b", re.IGNORECASE)
AMT_RE = re.compile(r"(?<![A-Za-z0-9])(INR\s*|Rs\.?\s*|₹\s*)?([\d,]+\.\d{2})(\s*(?:Cr|Dr))?", re.IGNORECASE)
SBI_REF_RE = re.compile(r"\b(SBIY[A-Z0-9]{8,}|CMP\d{8,}|SBISB\d{8,})\b", re.IGNORECASE)
ALNUM_ID_RE = re.compile(r"\b(?=[A-Za-z0-9]*\d{4,})[A-Za-z0-9]{6,}\b")
DIGIT_RUN_RE = re.compile(r"\d{4,}")
TIME_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}\b")


def _format_indian(val: Decimal) -> str:
    neg = val < 0
    s = f"{abs(val):.2f}"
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
        w_fmt = ",".join(groups) + "," + last3
    else:
        w_fmt = whole
    return ("-" if neg else "") + w_fmt + "." + dec


def scale_amount_str(num_str: str, factor: int) -> str:
    """Multiply a formatted currency string by an exact integer factor while preserving comma style."""
    clean = num_str.replace(",", "").strip()
    try:
        val = Decimal(clean)
    except InvalidOperation:
        return num_str
    if val == Decimal("0.00"):
        return num_str
    scaled = (val * Decimal(factor)).quantize(Decimal("0.01"))
    if re.search(r",\d{2},\d{3}\.", num_str):
        return _format_indian(scaled)
    if "," in num_str:
        return f"{scaled:,.2f}"
    return f"{scaled:.2f}"


def _shift_date_match(m: re.Match, sep: str, day_offset: int) -> str:
    d_str, m_str, y_str = m.group(1), m.group(2), m.group(3)
    fmt = f"%d{sep}%m{sep}%Y" if len(y_str) == 4 else f"%d{sep}%m{sep}%y"
    try:
        dt = datetime.strptime(f"{d_str}{sep}{m_str}{sep}{y_str}", fmt).date()
        return (dt + timedelta(days=day_offset)).strftime(fmt)
    except ValueError:
        return f"15{sep}05{sep}2025" if len(y_str) == 4 else f"15{sep}05{sep}25"


def _shift_iso_date_match(m: re.Match, day_offset: int) -> str:
    try:
        dt = datetime.strptime(m.group(0), "%Y-%m-%d").date()
        return (dt + timedelta(days=day_offset)).strftime("%Y-%m-%d")
    except ValueError:
        return "2025-05-15"


def _shift_mon_date_match(m: re.Match, day_offset: int) -> str:
    d_str, sep, mon_str, y_str = m.group(1), m.group(2), m.group(3), m.group(4)
    mon_norm = mon_str[:3].title()
    fmt = f"%d{sep}%b{sep}%Y" if len(y_str) == 4 else f"%d{sep}%b{sep}%y"
    try:
        dt = datetime.strptime(f"{d_str.zfill(2)}{sep}{mon_norm}{sep}{y_str}", fmt).date()
        return (dt + timedelta(days=day_offset)).strftime(fmt)
    except ValueError:
        return f"15{sep}May{sep}2025" if len(y_str) == 4 else f"15{sep}May{sep}25"


class Scrubber:
    """Deterministic scrubber that hides PII and scales amounts by an exact integer factor."""

    def __init__(self, scale_factor: int = 3, day_offset: int = -13) -> None:
        if scale_factor == 1 or scale_factor <= 0:
            raise ValueError("scale_factor must be a positive integer other than 1")
        self.scale_factor = scale_factor
        self.day_offset = day_offset
        self.word_map: dict[str, str] = {}
        self.word_counter = 0

    def _map_word(self, word: str) -> str:
        up = word.upper()
        if up in BANKING_WHITELIST_WORDS:
            return word
        if up not in self.word_map:
            self.word_counter += 1
            self.word_map[up] = f"W{self.word_counter:03d}"
        return self.word_map[up]

    def _scrub_amount(self, match: re.Match) -> str:
        prefix = match.group(1) or ""
        num_str = match.group(2)
        suffix = match.group(3) or ""
        return prefix + scale_amount_str(num_str, self.scale_factor) + suffix

    def scrub_line(self, text: str) -> str:
        if not text:
            return text
        placeholders: list[tuple[str, str]] = []

        def _stash(val: str) -> str:
            idx = len(placeholders)
            letters = ""
            n = idx
            for _ in range(5):
                letters = chr(65 + (n % 26)) + letters
                n //= 26
            key = f"ZPH{letters}Z"
            placeholders.append((key, val))
            return key

        s = EMAIL_RE.sub(lambda m: _stash("redacted@example.com"), text)
        s = IFSC_RE.sub(lambda m: _stash(f"{m.group(1).upper()}0XXXXXX"), s)
        s = TIME_RE.sub(lambda m: _stash("09:00:00"), s)
        s = DATE_ISO_RE.sub(lambda m: _stash(_shift_iso_date_match(m, self.day_offset)), s)
        s = DATE_MON_RE.sub(lambda m: _stash(_shift_mon_date_match(m, self.day_offset)), s)
        s = DATE_SLASH_RE.sub(lambda m: _stash(_shift_date_match(m, "/", self.day_offset)), s)
        s = DATE_DASH_RE.sub(lambda m: _stash(_shift_date_match(m, "-", self.day_offset)), s)
        s = AMT_RE.sub(lambda m: _stash(self._scrub_amount(m)), s)
        s = SBI_REF_RE.sub(lambda m: _stash(m.group(1)[:4].upper() + "9" * (len(m.group(1)) - 4)), s)
        s = ALNUM_ID_RE.sub(lambda m: _stash("9" * len(m.group(0))), s)
        s = DIGIT_RUN_RE.sub(lambda m: "9" * len(m.group(0)), s)

        def _rep_word(m: re.Match) -> str:
            tok = m.group(0)
            if tok.startswith("ZPH") and tok.endswith("Z"):
                return tok
            if tok.startswith("W") and tok[1:].isdigit():
                return tok
            return self._map_word(tok)

        s = re.sub(r"\b[A-Za-z][A-Za-z0-9]*\b", _rep_word, s)
        # Scrub non-ASCII Unicode word tokens (e.g., regional-language names) while keeping currency symbol ₹
        s = re.sub(r"[^\x00-\x7F₹\u2022\u2013\u2014\u2018\u2019\u201c\u201d\s,.:;/()\-]+", lambda m: self._map_word(m.group(0)), s)
        for key, val in placeholders:
            s = s.replace(key, val)
        return s


_OCR_DIGIT_TRANS = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "S": "5", "B": "8", "Z": "2"})


def _normalize_ocr_text_for_scrub(text: str) -> str:
    """Fix common RapidOCR formatting glitches on amounts and dates before scrubbing."""
    if not text:
        return text
    s = text
    # Separate merged DD/MM/YYHH:MM, HH:MMDD/MM/YY, and DD/MM/YY<Word>
    s = re.sub(r"(\d{2}[/-]\d{2}[/-]\d{2})(?=\d{2}:\d{2})", r"\1 ", s)
    s = re.sub(r"(\d{2}:\d{2})(?=\d{2}[/-]\d{2}[/-]\d{2,4})", r"\1 ", s)
    s = re.sub(r"(\d{2}[/-]\d{2}[/-]\d{2,4})(?=[A-Za-z])", r"\1 ", s)
    # Fix OCR comma-as-dot inside grouped amounts (e.g. 629.730.71Cr -> 629,730.71Cr, 1.23,456.78 -> 1,23,456.78)
    s = re.sub(
        r"(?<=\d)\.(?=(?:\d{2},)*\d{3}(?:,\d{3})*\.\d{2}(?:\s*(?:Cr|Dr))?(?:\s|[:;,.]|$))",
        ",",
        s,
        flags=re.IGNORECASE,
    )
    # Fix kerning-split decimals (e.g. "1,234 . 56" -> "1,234.56")
    s = re.sub(r"(\d)\s+\.\s+(\d{2})(?!\d)", r"\1.\2", s)

    # Repair minor OCR letter-as-digit confusions inside currency-shaped tokens (e.g. l0,000.00 -> 10,000.00)
    def _fix_amt_tok(m: re.Match) -> str:
        int_part, dec_part, suffix = m.group(1), m.group(2), m.group(3) or ""
        if not re.search(r"\d", int_part):
            return m.group(0)
        return int_part.translate(_OCR_DIGIT_TRANS) + dec_part + suffix

    s = re.sub(
        r"(?<![A-Za-z0-9.])([0-9OoIlSBZ,]{1,15})(\.\d{2})(\s*(?:Cr|Dr))?(?=\s|[:;,.]|$)",
        _fix_amt_tok,
        s,
        flags=re.IGNORECASE,
    )
    return s


def _int_color_to_rgb(color_int: int) -> tuple[float, float, float]:
    r = ((color_int >> 16) & 0xFF) / 255.0
    g = ((color_int >> 8) & 0xFF) / 255.0
    b = (color_int & 0xFF) / 255.0
    return (r, g, b)


def _split_wrapped_decimal_segments(segments: list[dict], scrubber: Scrubber) -> None:
    """Handle wrapped decimal tokens like '6,00,00,000.0' on one line + '0' directly below it."""
    segments.sort(key=lambda s: (round(s["top"], 1), s["x0"]))
    i = 0
    while i < len(segments):
        cur = segments[i]
        txt = cur["text"].strip()
        if re.match(r"^[\d,]+\.\d$", txt):
            for j in range(i + 1, min(i + 12, len(segments))):
                nxt = segments[j]
                if 3.0 < (nxt["top"] - cur["top"]) < 18.0 and abs(nxt["x0"] - cur["x0"]) < 45.0:
                    if re.match(r"^\d$", nxt["text"].strip()):
                        full_num = txt + nxt["text"].strip()
                        scaled = scale_amount_str(full_num, scrubber.scale_factor)
                        cur["scrubbed"] = scaled[:-1]
                        nxt["scrubbed"] = scaled[-1]
                        break
        i += 1


def _extract_pymupdf_segments(page: pymupdf.Page, scrubber: Scrubber) -> list[dict]:
    """Extract spans from a selectable-text PyMuPDF page, keeping exact coordinates & colors."""
    d = page.get_text("dict")
    raw_spans: list[dict] = []
    for block in d.get("blocks", []):
        for line in block.get("lines", []):
            for sp in line.get("spans", []):
                txt = sp.get("text", "")
                if not txt.strip():
                    continue
                x0, y0, x1, y1 = sp["bbox"]
                ox, oy = sp["origin"]
                raw_spans.append(
                    {
                        "x0": float(x0),
                        "x1": float(x1),
                        "top": float(y0),
                        "bottom": float(y1),
                        "origin_y": float(oy),
                        "size": max(4.5, min(14.0, float(sp.get("size") or 8.0))),
                        "bold": bool(sp.get("flags", 0) & 16) or "bold" in str(sp.get("font") or "").lower(),
                        "color": _int_color_to_rgb(int(sp.get("color", 0))),
                        "text": txt.strip(),
                    }
                )

    raw_spans.sort(key=lambda s: (s["origin_y"], s["x0"]))
    lines: list[list[dict]] = []
    for sp in raw_spans:
        if not lines or abs(sp["origin_y"] - lines[-1][0]["origin_y"]) > 2.2:
            lines.append([sp])
        else:
            lines[-1].append(sp)

    segs: list[dict] = []
    for line in lines:
        line.sort(key=lambda s: s["x0"])
        merged: list[dict] = []
        for sp in line:
            if merged:
                prev = merged[-1]
                gap = sp["x0"] - prev["x1"]
                prev_is_amt = bool(re.search(r"[\d,]+\.\d{2}(?:\s*(?:Cr|Dr))?$", prev["text"], re.I))
                cur_is_amt = bool(re.match(r"^[\d,]+\.\d{2}(?:\s*(?:Cr|Dr))?$", sp["text"], re.I))
                # Merge only same-phrase spans with small horizontal gap; never merge separate column numbers
                if -1.5 <= gap <= 4.0 and not prev_is_amt and not cur_is_amt and prev["bold"] == sp["bold"]:
                    prev["text"] = prev["text"] + " " + sp["text"]
                    prev["x1"] = max(prev["x1"], sp["x1"])
                    prev["top"] = min(prev["top"], sp["top"])
                    prev["bottom"] = max(prev["bottom"], sp["bottom"])
                    continue
            merged.append(sp)
        segs.extend(merged)

    _split_wrapped_decimal_segments(segs, scrubber)
    for s in segs:
        if "scrubbed" not in s:
            s["scrubbed"] = scrubber.scrub_line(s["text"])
    return segs


def _is_right_aligned_segment(seg: dict, page_width: float) -> bool:
    orig = seg["text"].strip()
    if re.search(r"[\d,]+\.\d{2}(?:\s*(?:Cr|Dr))?$", orig, re.I):
        return True
    if seg["x1"] > page_width * 0.82 and seg["x0"] > page_width * 0.45:
        return True
    return False


def _sample_bg_rgb(pix: pymupdf.Pixmap, x0: float, y0: float, x1: float, y1: float, scale: float) -> tuple[float, float, float]:
    """Sample median background RGB around box borders to blend OCR redaction boxes cleanly."""
    px0 = max(0, min(pix.width - 1, int(x0 * scale) - 1))
    py0 = max(0, min(pix.height - 1, int(y0 * scale) - 1))
    px1 = max(0, min(pix.width - 1, int(x1 * scale) + 1))
    py1 = max(0, min(pix.height - 1, int(y1 * scale) + 1))
    samples = []
    for xs in (px0, (px0 + px1) // 2, px1):
        samples.append(pix.pixel(xs, py0)[:3])
        samples.append(pix.pixel(xs, py1)[:3])
    samples.append(pix.pixel(px0, (py0 + py1) // 2)[:3])
    samples.append(pix.pixel(px1, (py0 + py1) // 2)[:3])
    rs = sorted(c[0] for c in samples)
    gs = sorted(c[1] for c in samples)
    bs = sorted(c[2] for c in samples)
    mid = len(samples) // 2
    return (rs[mid] / 255.0, gs[mid] / 255.0, bs[mid] / 255.0)


def _insert_fitted_segments(page: pymupdf.Page, segs: list[dict], pw: float) -> None:
    """Re-insert scrubbed text segments at original baselines with zero column collisions."""
    segs.sort(key=lambda s: (round(s["origin_y"], 1), s["x0"]))
    # Group by visual line for collision checks
    lines: list[list[dict]] = []
    for s in segs:
        if not lines or abs(s["origin_y"] - lines[-1][0]["origin_y"]) > 2.5:
            lines.append([s])
        else:
            lines[-1].append(s)

    for line in lines:
        line.sort(key=lambda s: s["x0"])
        for idx, seg in enumerate(line):
            if not seg.get("changed"):
                continue
            txt = seg["scrubbed"]
            if not txt:
                continue
            fn = "hebo" if seg["bold"] else "helv"
            fs = seg["size"]
            right_align = _is_right_aligned_segment(seg, pw)

            if right_align:
                left_limit = (line[idx - 1]["x1"] + 3.0) if idx > 0 else 4.0
                avail_w = max(12.0, seg["x1"] - left_limit)
                txt_w = pymupdf.get_text_length(txt, fontname=fn, fontsize=fs)
                if txt_w > avail_w and txt_w > 0:
                    fs = max(4.8, fs * (avail_w / txt_w))
                    txt_w = pymupdf.get_text_length(txt, fontname=fn, fontsize=fs)
                x_pos = max(left_limit, seg["x1"] - txt_w)
            else:
                right_limit = (line[idx + 1]["x0"] - 3.0) if idx + 1 < len(line) else (pw - 6.0)
                avail_w = max(14.0, right_limit - seg["x0"])
                txt_w = pymupdf.get_text_length(txt, fontname=fn, fontsize=fs)
                if txt_w > avail_w and txt_w > 0:
                    fs = max(4.8, fs * (avail_w / txt_w))
                x_pos = seg["x0"]

            page.insert_text(
                pymupdf.Point(x_pos, seg["origin_y"]),
                txt,
                fontname=fn,
                fontsize=fs,
                color=seg["color"],
            )


def _render_blueprint_txt(pages_data: list[dict], source_name: str, mode_lbl: str) -> str:
    lines = [
        "=== ANONYMIZED STATEMENT BLUEPRINT ===",
        f"Source File: {source_name}",
        f"Mode: {mode_lbl}",
        "",
    ]
    for pg in pages_data:
        lines.append(f"--- PAGE {pg['page_no']} (W={pg['width']}, H={pg['height']}) ---")
        for seg in pg["segments"]:
            lines.append(f"top={seg['top']:5.1f} x={seg['x0']:5.1f} | {seg['scrubbed']}")
    return "\n".join(lines)


def anonymize_pdf(
    pdf_path: Path,
    out_pdf_path: Path,
    password: str = "",
    scale_factor: int = 3,
    day_offset: int = -13,
    all_pages: bool = True,
    as_image_pdf: bool = False,
    blueprint_txt_path: Path | None = None,
) -> dict:
    # Verify password via PyPDF/PyMuPDF
    reader = PdfReader(str(pdf_path))
    if reader.is_encrypted:
        unlocked = False
        for cand in ([password] if password else []) + [""]:
            try:
                if reader.decrypt(cand):
                    unlocked = True
                    password = cand
                    break
            except Exception:
                continue
        if not unlocked:
            raise ValueError("PDF is encrypted; pass --password <pw> or enter it interactively.")

    doc = pymupdf.open(str(pdf_path))
    try:
        if doc.is_encrypted:
            if not doc.authenticate(password or ""):
                raise ValueError("Failed to authenticate encrypted PDF with PyMuPDF.")

        total_pages = len(doc)
        if all_pages or total_pages <= 3:
            page_indices = list(range(total_pages))
        else:
            page_indices = [0, 1, total_pages - 1]
            doc.select(page_indices)

        scrubber = Scrubber(scale_factor=scale_factor, day_offset=day_offset)
        has_text = any(doc[i].get_text("words") for i in range(len(doc)))

        pages_blueprint: list[dict] = []
        mode_lbl = "True Redaction (In-Place Visual Preserving)"

        if has_text:
            for pno, page in enumerate(doc, start=1):
                pw, ph = float(page.rect.width), float(page.rect.height)
                segs = _extract_pymupdf_segments(page, scrubber)

                # Remove all clickable links and form widgets that could leak PII
                for lnk in list(page.get_links() or []):
                    page.delete_link(lnk)
                for wdg in list(page.widgets() or []):
                    page.delete_widget(wdg)

                for seg in segs:
                    changed = seg["scrubbed"] != seg["text"]
                    seg["changed"] = changed
                    if changed:
                        rect = pymupdf.Rect(
                            seg["x0"] - 0.3,
                            seg["top"] + 0.3,
                            seg["x1"] + 0.3,
                            seg["bottom"] - 0.3,
                        )
                        page.add_redact_annot(rect, fill=False)

                page.apply_redactions(
                    images=pymupdf.PDF_REDACT_IMAGE_NONE,
                    graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                    text=pymupdf.PDF_REDACT_TEXT_REMOVE,
                )
                _insert_fitted_segments(page, segs, pw)
                pages_blueprint.append({"page_no": pno, "width": pw, "height": ph, "segments": segs})
        else:
            # Vector-outlined / scanned PDF path: OCR + true pixel redaction inside text boxes
            mode_lbl = "True Redaction OCR (Visual Preserving)"
            ocr_pages, _ = ocr_pdf_pages(pdf_path, password=password, scale=3.0)
            for idx, page in enumerate(doc):
                orig_pg_idx = page_indices[idx]
                ocr_pg = ocr_pages[orig_pg_idx]
                pw, ph = float(page.rect.width), float(page.rect.height)
                pix = page.get_pixmap(dpi=144)
                pix_scale = 144.0 / 72.0

                for lnk in list(page.get_links() or []):
                    page.delete_link(lnk)
                for wdg in list(page.widgets() or []):
                    page.delete_widget(wdg)

                segs = []
                for b in sorted(ocr_pg["boxes"], key=lambda z: (z["y"], z["x"])):
                    segs.append(
                        {
                            "x0": float(b["x"]),
                            "x1": float(b["x2"]),
                            "top": float(b["y"]),
                            "bottom": float(b["y2"]),
                            "origin_y": float(b["y2"]) - 1.5,
                            "size": max(5.5, min(11.0, (b["y2"] - b["y"]) * 0.85)),
                            "bold": False,
                            "color": (0.0, 0.0, 0.0),
                            "text": b["text"],
                        }
                    )
                _split_wrapped_decimal_segments(segs, scrubber)
                for s in segs:
                    if "scrubbed" not in s:
                        s["scrubbed"] = scrubber.scrub_line(_normalize_ocr_text_for_scrub(s["text"]))
                    s["changed"] = s["scrubbed"] != s["text"]
                    if s["changed"]:
                        bg = _sample_bg_rgb(pix, s["x0"], s["top"], s["x1"], s["bottom"], pix_scale)
                        rect = pymupdf.Rect(s["x0"], s["top"], s["x1"], s["bottom"])
                        page.add_redact_annot(rect, fill=bg)

                page.apply_redactions(
                    images=pymupdf.PDF_REDACT_IMAGE_PIXELS,
                    graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                    text=pymupdf.PDF_REDACT_TEXT_REMOVE,
                )
                _insert_fitted_segments(page, segs, pw)
                pages_blueprint.append({"page_no": idx + 1, "width": pw, "height": ph, "segments": segs})

        doc.set_metadata({})
        try:
            doc.del_xml_metadata()
        except Exception:
            pass
        out_pdf_path.parent.mkdir(parents=True, exist_ok=True)

        if not as_image_pdf:
            doc.save(str(out_pdf_path), garbage=4, deflate=True, clean=True)
        else:
            imgs: list[Image.Image] = []
            for page in doc:
                pix = page.get_pixmap(dpi=216)
                imgs.append(Image.frombytes("RGB", [pix.width, pix.height], pix.samples))
            if imgs:
                imgs[0].save(out_pdf_path, "PDF", resolution=216.0, save_all=True, append_images=imgs[1:])
    finally:
        doc.close()

    if blueprint_txt_path is not None:
        blueprint_txt_path.parent.mkdir(parents=True, exist_ok=True)
        blueprint_txt_path.write_text(_render_blueprint_txt(pages_blueprint, pdf_path.name, mode_lbl), encoding="utf-8")

    return {
        "mode": mode_lbl,
        "pages_exported": len(page_indices),
        "scale_factor": scale_factor,
        "day_offset": day_offset,
        "unique_tokens_scrubbed": len(scrubber.word_map),
        "as_image_pdf": as_image_pdf,
    }


_KNOWN_HEADER_LABELS = {
    "date", "txn date", "transaction date", "value date", "val date", "post date",
    "particulars", "narration", "description", "details", "transaction details",
    "remarks", "transaction remarks", "chq", "cheque", "chq no", "cheque no",
    "chq./ref.no.", "ref no", "reference", "reference no", "ref",
    "withdrawal", "withdrawals", "debit", "dr", "debit amount", "withdrawal amt.",
    "deposit", "deposits", "credit", "cr", "credit amount", "deposit amt.",
    "balance", "closing balance", "running balance", "available balance",
    "amount", "dr/cr", "cr/dr", "type", "txn type", "branch", "sl no", "sr no", "s.no",
}


def _scrub_tabular_cell(val: object, scrubber: Scrubber, is_amount_col: bool = False) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, (int, float, Decimal)):
        if is_amount_col:
            return scale_amount_str(f"{Decimal(str(val)):.2f}", scrubber.scale_factor)
        return scrubber.scrub_line(str(val))
    s = str(val)
    if is_amount_col and re.fullmatch(r"\s*[\d,]+(?:\.\d{1,2})?\s*(?:Cr|Dr)?\s*", s, re.IGNORECASE):
        m = re.fullmatch(r"\s*([\d,]+(?:\.\d{1,2})?)(\s*(?:Cr|Dr)?)\s*", s, re.IGNORECASE)
        if m:
            num_part, sfx = m.group(1), m.group(2) or ""
            if "." not in num_part:
                num_part = num_part + ".00"
            elif re.search(r"\.\d$", num_part):
                num_part = num_part + "0"
            return scale_amount_str(num_part, scrubber.scale_factor) + sfx
    return scrubber.scrub_line(s)


def anonymize_tabular(
    file_path: Path,
    out_csv_path: Path,
    scale_factor: int = 3,
    day_offset: int = -13,
) -> dict:
    scrubber = Scrubber(scale_factor=scale_factor, day_offset=day_offset)
    ext = file_path.suffix.lower()
    rows: list[list[object]] | None = None
    if ext == ".csv":
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                with file_path.open("r", encoding=enc, newline="") as fh:
                    rows = [r for r in csv.reader(fh)]
                break
            except UnicodeDecodeError:
                continue
        if rows is None:
            raise ValueError(f"Could not decode CSV file: {file_path.name}")
    elif ext in (".xlsx", ".xlsm"):
        wb = openpyxl.load_workbook(file_path, data_only=True, read_only=True)
        try:
            ws = wb.active
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
        finally:
            wb.close()
    else:
        raise ValueError(f"Unsupported extension: {ext}")

    amt_cols: set[int] = set()
    if rows:
        for ci, cell in enumerate(rows[0]):
            hdr = ("" if cell is None else str(cell)).strip().lower()
            if any(k in hdr for k in ("withdrawal", "deposit", "debit", "credit", "balance", "amount")) and hdr != "dr/cr" and hdr != "cr/dr":
                amt_cols.add(ci)

    out_csv_path.parent.mkdir(parents=True, exist_ok=True)
    with out_csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        for ri, row in enumerate(rows):
            if ri == 0:
                out_row = []
                for c in row:
                    s = "" if c is None else str(c)
                    if s.strip().lower() in _KNOWN_HEADER_LABELS:
                        out_row.append(s)
                    else:
                        out_row.append(scrubber.scrub_line(s))
                writer.writerow(out_row)
            else:
                writer.writerow([
                    _scrub_tabular_cell(c, scrubber, is_amount_col=(ci in amt_cols))
                    for ci, c in enumerate(row)
                ])

    return {
        "mode": "Tabular -> Anonymized CSV",
        "rows_exported": len(rows),
        "scale_factor": scale_factor,
        "unique_tokens_scrubbed": len(scrubber.word_map),
    }


def anonymize_file(
    input_path: str | Path,
    out_path: str | Path | None = None,
    password: str = "",
    scale_factor: int = 3,
    day_offset: int = -13,
    all_pages: bool = True,
    as_image_pdf: bool = False,
    write_blueprint_txt: bool = False,
) -> tuple[Path, dict]:
    path = Path(input_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path}")

    if path.suffix.lower() == ".pdf":
        dest = Path(out_path) if out_path else path.with_name(f"{path.stem}_ANONYMIZED.pdf")
        bp = dest.with_name(f"{dest.stem}_BLUEPRINT.txt") if write_blueprint_txt else None
        audit = anonymize_pdf(
            path,
            dest,
            password=password,
            scale_factor=scale_factor,
            day_offset=day_offset,
            all_pages=all_pages,
            as_image_pdf=as_image_pdf,
            blueprint_txt_path=bp,
        )
        return dest, audit

    dest = Path(out_path) if out_path else path.with_name(f"{path.stem}_ANONYMIZED.csv")
    audit = anonymize_tabular(path, dest, scale_factor=scale_factor, day_offset=day_offset)
    return dest, audit


def main() -> int:
    parser = argparse.ArgumentParser(description="Anonymize a bank statement into a real, mathematically balanced test PDF or CSV (100% offline).")
    parser.add_argument("input", help="Path to PDF, CSV, or XLSX bank statement")
    parser.add_argument("--out", default="", help="Output .pdf or .csv path")
    parser.add_argument("--password", default="", help="PDF password if encrypted")
    parser.add_argument("--scale-factor", type=int, default=3, help="Exact integer multiplier for amounts (default: 3)")
    parser.add_argument("--day-offset", type=int, default=-13, help="Days to shift transaction dates (default: -13)")
    parser.add_argument("--as-image-pdf", action="store_true", help="Render anonymized PDF as image-only pages (for testing OCR)")
    parser.add_argument("--blueprint-txt", action="store_true", help="Also write a coordinate .txt dump alongside the PDF")
    args = parser.parse_args()

    pw = args.password
    try:
        dest, audit = anonymize_file(
            args.input,
            out_path=args.out or None,
            password=pw,
            scale_factor=args.scale_factor,
            day_offset=args.day_offset,
            all_pages=True,
            as_image_pdf=args.as_image_pdf,
            write_blueprint_txt=args.blueprint_txt,
        )
    except ValueError as exc:
        if "encrypted" in str(exc).lower() and not pw:
            pw = getpass.getpass("PDF Password: ")
            dest, audit = anonymize_file(
                args.input,
                out_path=args.out or None,
                password=pw,
                scale_factor=args.scale_factor,
                day_offset=args.day_offset,
                all_pages=True,
                as_image_pdf=args.as_image_pdf,
                write_blueprint_txt=args.blueprint_txt,
            )
        else:
            raise
    print(f"Anonymized statement saved: {dest}")
    print(f"Audit: {audit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
