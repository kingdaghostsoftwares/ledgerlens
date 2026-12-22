"""Dedicated, coordinate-aware, 3-layer verified parser for ICICI Bank PDF statements."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

import pdfplumber
from pypdf import PdfReader

from .common import detect_account_type, open_pypdf_reader
from .detect_utils import extract_pdf_header_footer
from .models import (
    PageCheck,
    ParsedStatement,
    PasswordRequiredError,
    RawTransaction,
    ReconciliationReport,
    StatementMetadata,
    make_account_label,
)
from .ocr_engine import ocr_pdf_pages

_OTHER_BANK_HEADERS = (
    "FEDERAL BANK",
    "HDFC BANK",
    "STATE BANK OF INDIA",
    "SOUTH INDIAN BANK",
    "IDFC FIRST",
    "AXIS BANK",
    "KOTAK MAHINDRA",
)

_NUM_RE = re.compile(r"^-?[\d,]+\.\d{2}$")
_DATE_FORMATS = (
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d-%m-%y",
    "%d/%m/%y",
    "%d-%b-%Y",
    "%d-%b-%y",
    "%d %b %Y",
    "%d %b %y",
    "%Y-%m-%d",
)
_OPENING_BF_RE = re.compile(r"\b(?:B/F|BROUGHT\s+FORWARD|CARRIED\s+FORWARD|OPENING\s+BALANCE)\b", re.IGNORECASE)


@dataclass
class _IciciPageTotal:
    page_no: int
    withdrawals: Decimal | None
    deposits: Decimal | None
    balance: Decimal | None


def _parse_date(text: str) -> date | None:
    s = (text or "").strip().rstrip(",")
    if not s or len(s) < 6 or len(s) > 15:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _to_dec(text: str) -> Decimal:
    cleaned = re.sub(r"\s+", "", str(text or ""))
    cleaned = re.sub(r"(?:Cr|Dr)$", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace(",", "").replace("₹", "").replace("INR", "")
    cleaned = re.sub(r"[^\d.\-]", "", cleaned)
    if not cleaned or cleaned in ("-", ".", "-."):
        return Decimal("0.00")
    try:
        return Decimal(cleaned).quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal("0.00")


def _parse_signed_balance(text: str) -> tuple[Decimal | None, str]:
    raw = str(text or "").strip()
    if not raw:
        return None, "Cr"
    up = raw.upper()
    has_dr = bool(re.search(r"\bDR\b", up)) or up.endswith("DR")
    num_match = re.search(r"(-?[\d,]+\.\d{2})", raw)
    if not num_match:
        return None, "Cr"
    val = _to_dec(num_match.group(1))
    if val == Decimal("0.00"):
        return Decimal("0.00"), "Cr"
    if has_dr or val < 0:
        return -abs(val), "Dr"
    return abs(val), "Cr"


def _open_icici_reader(pdf_path: Path, password: str) -> PdfReader:
    return open_pypdf_reader(pdf_path, password=password)


def is_icici_pdf(pdf_path: str | Path, password: str = "") -> bool:
    """Return True iff page-1 header/footer identifies this PDF as an ICICI Bank statement."""
    try:
        hdr, ftr, tbl_hdr = extract_pdf_header_footer(pdf_path, password=password)
        hdr_u = hdr.upper()
        for other in _OTHER_BANK_HEADERS:
            if other in hdr_u:
                return False
        combined = f"{hdr}\n{ftr}\n{tbl_hdr}".upper()
        if "ICICI BANK" in combined:
            return True
        if re.search(r"\bICIC0[A-Z0-9]{6}\b", combined):
            return True
        if "ICICI" in combined and any(
            k in combined for k in ("BALANCE(INR)", "WITHDRAWALS", "DEPOSITS", "ACCOUNT NUMBER", "STATEMENT OF")
        ):
            return True
        return False
    except PasswordRequiredError:
        raise
    except Exception:
        return False


def _extract_icici_metadata(header_text: str, default_home_branch: str) -> dict[str, object]:
    lines = [ln.strip() for ln in header_text.splitlines() if ln.strip()]
    joined = "\n".join(lines)
    up = joined.upper()

    acct_no = ""
    m_ac = re.search(r"ACCOUNT\s*NUMBER\s*[:\-]?\s*([0-9]{6,20})", up)
    if m_ac:
        acct_no = m_ac.group(1)
    if not acct_no:
        m_row = re.search(
            r"\b(?:CURRENT|SAVINGS|SAVING|OD|OVERDRAFT|CASH\s*CREDIT|CC)\s+([0-9]{6,20})\b",
            up,
        )
        if m_row:
            acct_no = m_row.group(1)

    m_type = re.search(
        r"\bIN\s+(CURRENT|SAVINGS|SAVING|OVERDRAFT|OD|CASH\s*CREDIT|CC|LOAN)\s+ACCOUNT\b",
        up,
    )
    type_hint = m_type.group(1) if m_type else re.sub(r"\bCURRENT\s+BALANCE\b", "", up)
    acct_type = detect_account_type(type_hint)

    ifsc = ""
    m_ifsc = re.search(r"\b(ICIC0[A-Z0-9]{6})\b", up)
    if m_ifsc:
        ifsc = m_ifsc.group(1)

    period_from = ""
    period_to = ""
    m_per = re.search(
        r"FOR\s+THE\s+PERIOD\s+(\d{2}[-/]\d{2}[-/]\d{2,4})\s+TO\s+(\d{2}[-/]\d{2}[-/]\d{2,4})",
        up,
    )
    if m_per:
        period_from = m_per.group(1).replace("/", "-")
        period_to = m_per.group(2).replace("/", "-")

    account_holder = ""
    for idx, ln in enumerate(lines):
        if "YOUR DETAILS" in ln.upper():
            for nxt in lines[idx + 1 : idx + 5]:
                cand = re.sub(r"\s{2,}.*$", "", nxt).strip()
                if cand and not re.fullmatch(r"[\d?\-\s]+", cand):
                    account_holder = cand
                    break
            break

    summary_closing: Decimal | None = None
    m_tot = re.search(r"\bTOTAL\s+(-?[\d,]+\.\d{2}(?:\s*(?:Cr|Dr))?)", joined, re.IGNORECASE)
    if m_tot:
        summary_closing, _ = _parse_signed_balance(m_tot.group(1))
    if summary_closing is None:
        m_bal_row = re.search(
            r"\b(?:CURRENT|SAVINGS|SAVING|OD|OVERDRAFT|CC)\s+[0-9]{6,20}\s+(-?[\d,]+\.\d{2}\s*(?:Cr|Dr))",
            joined,
            re.IGNORECASE,
        )
        if m_bal_row:
            summary_closing, _ = _parse_signed_balance(m_bal_row.group(1))

    return {
        "account_no": acct_no,
        "account_type": acct_type,
        "ifsc": ifsc,
        "period_from": period_from,
        "period_to": period_to,
        "account_holder": account_holder,
        "home_branch": default_home_branch.upper(),
        "summary_closing": summary_closing,
    }


def _cluster_vertical_edges(edges: list[dict], hdr_top: float, footer_y: float) -> list[float]:
    """Collect deduplicated frequent vertical grid X coordinates inside the table."""
    counts: list[tuple[float, int]] = []
    for e in edges:
        if e.get("orientation") != "v":
            continue
        if float(e.get("bottom", 0.0)) < hdr_top + 10.0 or float(e.get("top", 0.0)) > footer_y:
            continue
        x = float(e["x0"])
        matched = False
        for idx, (cx, cnt) in enumerate(counts):
            if abs(cx - x) <= 1.5:
                counts[idx] = ((cx * cnt + x) / (cnt + 1), cnt + 1)
                matched = True
                break
        if not matched:
            counts.append((x, 1))
    xs = sorted(round(cx, 2) for cx, cnt in counts if cnt >= 2)
    return xs


def _detect_footer_y(page, words: list[dict], min_y: float) -> float:
    h = float(page.height)
    footer_y = h - 15.0

    for r in getattr(page, "rects", ()) or ():
        r_top = float(r.get("top", 0.0))
        r_h = float(r.get("height", 0.0))
        if (
            float(r.get("width", 0.0)) > 450.0
            and r_top > max(min_y + 20.0, h * 0.72)
            and (r_h <= 4.0 or r_top > h * 0.85)
        ):
            footer_y = min(footer_y, r_top - 2.0)

    # Also detect disclaimer text lines near bottom of page (or in OCR mode)
    sorted_ws = sorted(words, key=lambda w: (w["y"], w["x"]))
    lines: list[list[dict]] = []
    for w in sorted_ws:
        if w["y"] <= max(min_y + 15.0, h * 0.55):
            continue
        if not lines or abs(w["y"] - lines[-1][0]["y"]) > 4.0:
            lines.append([w])
        else:
            lines[-1].append(w)
    for line in lines:
        txt = " ".join(w["text"].lower() for w in line)
        if any(
            k in txt
            for k in (
                "this is a system-generated",
                "this is a computer",
                "does not require any signature",
                "registered office",
                "legends for transactions",
            )
        ):
            footer_y = min(footer_y, min(w["y"] for w in line) - 2.0)
            break

    return footer_y


def _detect_icici_columns(
    words: list[dict],
    edges: list[dict],
    page_width: float,
    footer_y: float,
) -> tuple[float, float, dict[str, tuple[float, float]]] | None:
    """Locate transaction table header line and column (x_lo, x_hi) bounds."""
    words_sorted = sorted(words, key=lambda w: (w["y"], w["x"]))
    lines: list[list[dict]] = []
    for w in words_sorted:
        if not lines or abs(w["y"] - lines[-1][0]["y"]) > 4.5:
            lines.append([w])
        else:
            lines[-1].append(w)

    hdr_idx = -1
    for idx, line in enumerate(lines):
        joined = " ".join(w["text"].lower() for w in line)
        if "date" not in joined:
            continue
        hits = sum(
            1
            for k in ("particular", "remark", "description", "withdrawal", "debit", "deposit", "credit", "balance")
            if k in joined
        )
        if hits >= 2:
            hdr_idx = idx
            break
    if hdr_idx < 0:
        return None

    hdr_line = lines[hdr_idx]
    hdr_top = min(w["y"] for w in hdr_line)
    hdr_bot = max(w["y2"] for w in hdr_line)
    # Include wrapped second header row (e.g., two-line sweep column titles) without overlapping row 1
    if hdr_idx + 1 < len(lines):
        nxt_line = lines[hdr_idx + 1]
        nxt_top = min(w["y"] for w in nxt_line)
        nxt_first = nxt_line[0]["text"].strip()
        if nxt_top <= hdr_top + 13.0 and _parse_date(nxt_first) is None:
            hdr_bot = max(hdr_bot, max(w["y2"] for w in nxt_line))

    col_centers: dict[str, float] = {}
    all_hdr_xs: list[float] = []
    sorted_hdr = sorted(hdr_line, key=lambda z: z["x"])
    for wi, w in enumerate(sorted_hdr):
        wl = w["text"].lower()
        cx = (w["x"] + w["x2"]) / 2.0
        all_hdr_xs.append(cx)
        prev_w = sorted_hdr[wi - 1] if wi > 0 else None
        is_value_date = (
            prev_w is not None
            and prev_w["text"].lower() == "value"
            and (w["x"] - prev_w["x2"]) <= 15.0
        )
        if "date" in wl and "value" not in wl and not is_value_date and "date" not in col_centers:
            col_centers["date"] = cx
        elif any(k in wl for k in ("particular", "remark", "description", "narration")):
            col_centers.setdefault("particulars", cx)
        elif any(k in wl for k in ("chq", "cheque", "ref")):
            col_centers.setdefault("chq_no", cx)
        elif any(k in wl for k in ("withdrawal", "debit")) or wl in ("dr", "dr."):
            col_centers.setdefault("withdrawals", cx)
        elif any(k in wl for k in ("deposit", "credit")) or wl in ("cr", "cr."):
            col_centers.setdefault("deposits", cx)
        elif "balance" in wl:
            col_centers["balance"] = cx

    if "date" not in col_centers or "balance" not in col_centers:
        return None
    if "withdrawals" not in col_centers and "deposits" not in col_centers:
        return None

    # Snap column bounds to vertical table border edges when available
    v_edges = _cluster_vertical_edges(edges, hdr_top, footer_y)
    sorted_all = sorted(set(all_hdr_xs))
    bounds: dict[str, tuple[float, float]] = {}
    for role, cx in col_centers.items():
        left_edges = [e for e in v_edges if e < cx]
        right_edges = [e for e in v_edges if e > cx]
        if left_edges and right_edges:
            bounds[role] = (left_edges[-1], right_edges[0])
        else:
            pos = sorted_all.index(cx)
            x_lo = 0.0 if pos == 0 else (sorted_all[pos - 1] + cx) / 2.0
            x_hi = page_width if pos == len(sorted_all) - 1 else (cx + sorted_all[pos + 1]) / 2.0
            bounds[role] = (x_lo, x_hi)

    if "particulars" not in bounds:
        d_hi = bounds["date"][1]
        right_xs = [b[0] for k, b in bounds.items() if k != "date" and b[0] > d_hi]
        if not right_xs:
            return None
        bounds["particulars"] = (d_hi, min(right_xs))

    return hdr_top, hdr_bot, bounds


def _find_page_total(
    words: list[dict],
    cols: dict[str, tuple[float, float]],
    hdr_bot: float,
    footer_y: float,
    page_no: int,
) -> tuple[float | None, _IciciPageTotal | None]:
    """Detect 'Page Total:' row and extract its Withdrawals, Deposits, and Balance."""
    candidates = [w for w in words if hdr_bot < w["y"] < footer_y]
    lines: list[list[dict]] = []
    for w in sorted(candidates, key=lambda z: (z["y"], z["x"])):
        if not lines or abs(w["y"] - lines[-1][0]["y"]) > 4.5:
            lines.append([w])
        else:
            lines[-1].append(w)

    for line in lines:
        line.sort(key=lambda z: z["x"])
        joined = " ".join(w["text"].lower() for w in line).strip()
        if re.match(r"^(?:page\s+total|total\s*:)", joined):
            y_ref = min(w["y"] for w in line)
            row_words = [w for w in candidates if y_ref - 3.5 <= ((w["y"] + w["y2"]) / 2.0) <= y_ref + 12.0]
            wd_val: Decimal | None = None
            dep_val: Decimal | None = None
            bal_val: Decimal | None = None

            if "withdrawals" in cols:
                w_lo, w_hi = cols["withdrawals"]
                w_txt = " ".join(w["text"] for w in row_words if w_lo <= (w["x"] + w["x2"]) / 2.0 <= w_hi)
                if re.search(r"\d+\.\d{2}", w_txt):
                    wd_val = _to_dec(w_txt)
            if "deposits" in cols:
                d_lo, d_hi = cols["deposits"]
                d_txt = " ".join(w["text"] for w in row_words if d_lo <= (w["x"] + w["x2"]) / 2.0 <= d_hi)
                if re.search(r"\d+\.\d{2}", d_txt):
                    dep_val = _to_dec(d_txt)
            if "balance" in cols:
                b_lo, b_hi = cols["balance"]
                b_txt = " ".join(
                    w["text"]
                    for w in sorted(row_words, key=lambda z: z["x"])
                    if b_lo <= (w["x"] + w["x2"]) / 2.0 <= b_hi
                )
                bal_val, _ = _parse_signed_balance(b_txt)

            return y_ref, _IciciPageTotal(page_no=page_no, withdrawals=wd_val, deposits=dep_val, balance=bal_val)

    return None, None


def _reconcile_icici(
    transactions: list[RawTransaction],
    brought_forward: Decimal | None,
    page_totals: list[_IciciPageTotal],
    summary_closing: Decimal | None,
) -> ReconciliationReport:
    balance_errors: list[str] = []
    if transactions:
        first = transactions[0]
        if brought_forward is not None and first.balance is not None:
            exp0 = brought_forward + first.deposit - first.withdrawal
            if exp0 != first.balance:
                balance_errors.append(
                    f"Row {first.row_idx} ({first.date}): expected {exp0} from B/F {brought_forward}, found {first.balance}"
                )
        for i in range(1, len(transactions)):
            prev, cur = transactions[i - 1], transactions[i]
            if prev.balance is not None and cur.balance is not None:
                exp = prev.balance + cur.deposit - cur.withdrawal
                if exp != cur.balance:
                    balance_errors.append(
                        f"Row {cur.row_idx} ({cur.date}): expected {exp}, found {cur.balance}"
                    )

    comp_w = sum((t.withdrawal for t in transactions), Decimal("0.00"))
    comp_d = sum((t.deposit for t in transactions), Decimal("0.00"))
    closing_bal = transactions[-1].balance if transactions else None

    exp_w: Decimal | None = None
    exp_d: Decimal | None = None
    exp_closing: Decimal | None = None
    page_checks: list[PageCheck] = []

    if page_totals:
        last_pt = page_totals[-1]
        is_monotonic_cum = (
            len(page_totals) >= 2
            and all(
                (pt.withdrawals is not None and prev.withdrawals is not None and pt.withdrawals >= prev.withdrawals)
                and (pt.deposits is not None and prev.deposits is not None and pt.deposits >= prev.deposits)
                for prev, pt in zip(page_totals, page_totals[1:])
            )
            and (
                (last_pt.withdrawals is not None and last_pt.withdrawals >= comp_w * Decimal("0.8"))
                or (last_pt.deposits is not None and last_pt.deposits >= comp_d * Decimal("0.8"))
            )
            and (
                sum((pt.withdrawals or Decimal("0.00")) for pt in page_totals) > comp_w
                or sum((pt.deposits or Decimal("0.00")) for pt in page_totals) > comp_d
            )
        )
        is_cumulative = (
            len(page_totals) == 1
            or (last_pt.withdrawals == comp_w and last_pt.deposits == comp_d)
            or is_monotonic_cum
        )
        if is_cumulative:
            exp_w = last_pt.withdrawals
            exp_d = last_pt.deposits
            exp_closing = last_pt.balance
            page_checks.append(
                PageCheck(
                    page_no=last_pt.page_no,
                    computed_w=comp_w,
                    expected_w=exp_w,
                    computed_d=comp_d,
                    expected_d=exp_d,
                    closing_balance=closing_bal,
                    expected_closing_balance=exp_closing,
                    ok=(
                        (exp_w is None or comp_w == exp_w)
                        and (exp_d is None or comp_d == exp_d)
                        and (exp_closing is None or closing_bal == exp_closing)
                    ),
                    note="Statement Page Total",
                )
            )
        else:
            txns_by_page: dict[int, list[RawTransaction]] = {}
            for t in transactions:
                txns_by_page.setdefault(t.page_no, []).append(t)
            if len(page_totals) == len(txns_by_page) and all(
                pt.withdrawals is not None and pt.deposits is not None for pt in page_totals
            ):
                exp_w = sum((pt.withdrawals or Decimal("0.00")) for pt in page_totals)
                exp_d = sum((pt.deposits or Decimal("0.00")) for pt in page_totals)
            exp_closing = last_pt.balance
            for pt in page_totals:
                ptx = txns_by_page.get(pt.page_no, [])
                pw = sum((t.withdrawal for t in ptx), Decimal("0.00"))
                pd = sum((t.deposit for t in ptx), Decimal("0.00"))
                p_close = ptx[-1].balance if ptx else None
                page_checks.append(
                    PageCheck(
                        page_no=pt.page_no,
                        computed_w=pw,
                        expected_w=pt.withdrawals,
                        computed_d=pd,
                        expected_d=pt.deposits,
                        closing_balance=p_close,
                        expected_closing_balance=pt.balance,
                        ok=(
                            (pt.withdrawals is None or pw == pt.withdrawals)
                            and (pt.deposits is None or pd == pt.deposits)
                            and (pt.balance is None or p_close == pt.balance)
                        ),
                    )
                )

    if exp_closing is None and summary_closing is not None:
        exp_closing = summary_closing

    w_ok = exp_w is None or comp_w == exp_w
    d_ok = exp_d is None or comp_d == exp_d
    c_ok = exp_closing is None or closing_bal == exp_closing
    if not w_ok:
        balance_errors.append(f"Total withdrawals mismatch: computed {comp_w}, expected {exp_w}")
    if not d_ok:
        balance_errors.append(f"Total deposits mismatch: computed {comp_d}, expected {exp_d}")
    if not c_ok:
        balance_errors.append(f"Closing balance mismatch: computed {closing_bal}, expected {exp_closing}")

    has_totals_or_summary = exp_w is not None or exp_d is not None or exp_closing is not None
    mode = (
        "ICICI 3-Layer (Opening B/F + Running Bal + Totals)"
        if has_totals_or_summary
        else "ICICI Running Balance Check"
    )
    return ReconciliationReport(
        source_file="",
        txn_count=len(transactions),
        computed_withdrawals=comp_w,
        expected_withdrawals=exp_w,
        computed_deposits=comp_d,
        expected_deposits=exp_d,
        closing_balance=closing_bal,
        expected_closing_balance=exp_closing,
        brought_forward=brought_forward,
        page_checks=page_checks,
        balance_errors=balance_errors,
        is_verified=len(transactions) > 0 and len(balance_errors) == 0 and all(pc.ok for pc in page_checks),
        verification_mode=mode,
    )


def parse_icici_pdf(
    pdf_path: str | Path,
    password: str = "",
    ocr_cache_dir: str | Path | None = None,
    is_readonly: bool = False,
    default_home_branch: str = "SHILLONG",
) -> ParsedStatement:
    """Parse ICICI Bank PDF statements using column-border coordinates & 3-layer math audit."""
    path = Path(pdf_path)
    _open_icici_reader(path, password)

    pages_words: list[list[dict]] = []
    pages_edges: list[list[dict]] = []
    pages_dims: list[tuple[float, float]] = []
    pages_pages = []
    p1_header_text = ""

    with pdfplumber.open(str(path), password=password or None) as pdf:
        page_count = len(pdf.pages)
        for idx, p in enumerate(pdf.pages):
            words = p.extract_words(keep_blank_chars=False, x_tolerance=1.5) or []
            norm_words = [
                {"x": float(w["x0"]), "x2": float(w["x1"]), "y": float(w["top"]), "y2": float(w["bottom"]), "text": w["text"]}
                for w in words
            ]
            edges = [
                {
                    "orientation": e.get("orientation"),
                    "x0": float(e.get("x0", 0.0)),
                    "top": float(e.get("top", 0.0)),
                    "bottom": float(e.get("bottom", 0.0)),
                    "width": float(e.get("width", 0.0)),
                }
                for e in (p.edges or ())
            ]
            rects = [
                {
                    "top": float(r.get("top", 0.0)),
                    "width": float(r.get("width", 0.0)),
                    "height": float(r.get("height", 0.0)),
                }
                for r in (p.rects or ())
            ]
            pages_words.append(norm_words)
            pages_edges.append(edges)
            pages_dims.append((float(p.width), float(p.height)))
            pages_pages.append(rects)
            if idx == 0:
                hdr_h, _, _ = extract_pdf_header_footer(path, password=password)
                p1_header_text = hdr_h or (p.extract_text() or "")
            p.flush_cache()

    used_ocr = False
    if sum(len(pw) for pw in pages_words) < 10:
        ocr_pages, _ = ocr_pdf_pages(path, password=password, cache_dir=ocr_cache_dir, scale=3.0)
        used_ocr = True
        pages_words = [pg["boxes"] for pg in ocr_pages]
        pages_edges = [[] for _ in ocr_pages]
        pages_dims = [(float(pg.get("width", 612.0)), float(pg.get("height", 792.0))) for pg in ocr_pages]
        pages_pages = [[] for _ in ocr_pages]
        if ocr_pages:
            sorted_p1 = sorted(ocr_pages[0]["boxes"], key=lambda b: (round(b["y"] / 5.0), b["x"]))
            p1_header_text = "\n".join(b["text"] for b in sorted_p1[:120])

    meta_info = _extract_icici_metadata(p1_header_text, default_home_branch)
    acct_no = str(meta_info["account_no"])
    acct_type = str(meta_info["account_type"])
    acct_label = make_account_label("ICICI Bank", acct_type, acct_no, path.name)

    transactions: list[RawTransaction] = []
    page_totals: list[_IciciPageTotal] = []
    brought_forward: Decimal | None = None
    last_cols: dict[str, tuple[float, float]] | None = None
    row_counter = 0

    class _FakePage:
        def __init__(self, height: float, rects: list[dict]) -> None:
            self.height = height
            self.rects = rects

    for page_no, words in enumerate(pages_words, start=1):
        if not words:
            continue
        pw_width, pw_height = pages_dims[page_no - 1]
        edges = pages_edges[page_no - 1]
        rects = pages_pages[page_no - 1]
        fake_page = _FakePage(pw_height, rects)

        # Preliminary footer estimate (refined once hdr_bot is known)
        prelim_footer = _detect_footer_y(fake_page, words, min_y=60.0)
        col_det = _detect_icici_columns(words, edges, pw_width, prelim_footer)
        if col_det is not None:
            _, hdr_bot, cols = col_det
            last_cols = cols
        elif last_cols is not None:
            hdr_bot = 0.0
            cols = last_cols
        else:
            continue

        footer_y = _detect_footer_y(fake_page, words, min_y=hdr_bot)
        pt_y, pt_obj = _find_page_total(words, cols, hdr_bot, footer_y, page_no)
        if pt_obj is not None:
            page_totals.append(pt_obj)
        stop_y = (pt_y - 3.5) if pt_y is not None else (footer_y - 2.0)

        date_lo, date_hi = cols["date"]
        part_lo, part_hi = cols["particulars"]
        chq_bounds = cols.get("chq_no")
        wd_bounds = cols.get("withdrawals")
        dep_bounds = cols.get("deposits")
        bal_lo, bal_hi = cols["balance"]

        # Date anchors strictly inside the Date column between hdr_bot and stop_y
        date_anchors: list[tuple[float, date]] = []
        for w in words:
            if not (hdr_bot < w["y"] < stop_y):
                continue
            cx = (w["x"] + w["x2"]) / 2.0
            if (date_lo - 3.0) <= cx <= (date_hi + 3.0):
                dt = _parse_date(w["text"])
                if dt is not None:
                    date_anchors.append((w["y"], dt))
        date_anchors.sort(key=lambda item: item[0])

        if not date_anchors:
            continue

        table_words = [w for w in words if hdr_bot - 1.0 <= ((w["y"] + w["y2"]) / 2.0) <= stop_y]

        for di, (y_i, txn_date) in enumerate(date_anchors):
            band_lo = max(hdr_bot, y_i - 3.5)
            band_hi = min(stop_y, date_anchors[di + 1][0] - 3.5) if di + 1 < len(date_anchors) else stop_y

            row_ws = [
                w
                for w in table_words
                if band_lo <= ((w["y"] + w["y2"]) / 2.0) < band_hi
            ]
            row_ws.sort(key=lambda z: (round(z["y"] / 3.0), z["x"]))

            part_tokens: list[str] = []
            chq_tokens: list[str] = []
            wd_tokens: list[str] = []
            dep_tokens: list[str] = []
            bal_tokens: list[str] = []
            other_amt_tokens: list[str] = []

            for w in row_ws:
                x0 = w["x"]
                cx = (w["x"] + w["x2"]) / 2.0
                if (date_lo - 3.0) <= cx <= (date_hi + 3.0) and _parse_date(w["text"]) is not None:
                    continue
                if (part_lo - 2.0) <= x0 < part_hi:
                    part_tokens.append(w["text"])
                elif chq_bounds and chq_bounds[0] <= x0 and cx <= chq_bounds[1]:
                    chq_tokens.append(w["text"])
                elif wd_bounds and wd_bounds[0] <= cx <= wd_bounds[1]:
                    wd_tokens.append(w["text"])
                elif dep_bounds and dep_bounds[0] <= cx <= dep_bounds[1]:
                    dep_tokens.append(w["text"])
                elif bal_lo <= cx <= (bal_hi + 3.0):
                    bal_tokens.append(w["text"])
                elif part_hi <= x0 < bal_lo and _NUM_RE.match(w["text"].strip()):
                    other_amt_tokens.append(w["text"])

            particulars = re.sub(r"\s+", " ", " ".join(part_tokens)).strip()
            chq_no = " ".join(chq_tokens).strip()
            wd = _to_dec(" ".join(wd_tokens)) if wd_tokens else Decimal("0.00")
            dep = _to_dec(" ".join(dep_tokens)) if dep_tokens else Decimal("0.00")
            bal, btype = _parse_signed_balance(" ".join(bal_tokens))

            # Fallback for non-zero sweep amounts sitting between Deposits and Balance columns
            if wd == Decimal("0.00") and dep == Decimal("0.00") and other_amt_tokens and bal is not None:
                non_zero = [_to_dec(tok) for tok in other_amt_tokens if _to_dec(tok) > Decimal("0.00")]
                prev_bal = transactions[-1].balance if transactions else brought_forward
                if non_zero and prev_bal is not None:
                    cand_amt = non_zero[0]
                    if prev_bal + cand_amt == bal:
                        dep = cand_amt
                    elif prev_bal - cand_amt == bal:
                        wd = cand_amt

            # Opening Brought Forward / B/F row (no withdrawal/deposit, only opening balance)
            if wd == Decimal("0.00") and dep == Decimal("0.00") and bal is not None:
                if not transactions and brought_forward is None:
                    brought_forward = bal
                    continue
                if _OPENING_BF_RE.search(particulars) or particulars.upper() in ("B/F", "B F"):
                    continue
                continue

            if not particulars and wd == Decimal("0.00") and dep == Decimal("0.00"):
                continue

            row_counter += 1
            transactions.append(
                RawTransaction(
                    txn_id=RawTransaction.make_id(
                        path.name, page_no, row_counter, txn_date, wd, dep, bal, particulars
                    ),
                    date=txn_date,
                    particulars=particulars or "ICICI Transaction",
                    chq_no=chq_no,
                    withdrawal=wd,
                    deposit=dep,
                    balance=bal,
                    balance_type=btype,
                    page_no=page_no,
                    row_idx=row_counter,
                    source_file=path.name,
                    bank_name="ICICI Bank",
                    account_no=acct_no,
                    account_type=acct_type,
                    account_label=acct_label,
                )
            )

    p_from = str(meta_info["period_from"]) or (min(t.date for t in transactions).strftime("%d-%m-%Y") if transactions else "")
    p_to = str(meta_info["period_to"]) or (max(t.date for t in transactions).strftime("%d-%m-%Y") if transactions else "")

    report = _reconcile_icici(
        transactions=transactions,
        brought_forward=brought_forward,
        page_totals=page_totals,
        summary_closing=meta_info["summary_closing"],  # type: ignore[arg-type]
    )
    report.source_file = path.name

    meta = StatementMetadata(
        source_file=path.name,
        file_path=str(path),
        bank_name="ICICI Bank",
        account_no=acct_no,
        account_holder=str(meta_info["account_holder"]),
        ifsc=str(meta_info["ifsc"]),
        home_branch=str(meta_info["home_branch"]),
        period_from=p_from,
        period_to=p_to,
        page_count=page_count,
        is_readonly=is_readonly,
        account_type=acct_type,
        account_label=acct_label,
        parser_used="icici_pdf_ocr" if used_ocr else "icici_pdf",
        is_ocr=used_ocr,
    )
    return ParsedStatement(metadata=meta, transactions=transactions, reconciliation=report)
