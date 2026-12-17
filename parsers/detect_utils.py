"""Shared header/footer extraction helpers for bank detection without false positives from transaction rows."""

from __future__ import annotations

from pathlib import Path
import pdfplumber


_TABLE_HDR_KEYS = ("particular", "narration", "description", "details", "withdrawal", "debit", "balance")


def _find_table_header_y_from_lines(lines: list[tuple[float, str]]) -> float | None:
    """Return top-down Y of the first likely transaction table header line below y > 50."""
    for y_top, line_lower in lines:
        if y_top <= 50.0:
            continue
        if "date" in line_lower and any(k in line_lower for k in _TABLE_HDR_KEYS):
            return y_top
    return None


def extract_pdfplumber_header_footer(page) -> tuple[str, str, str]:
    """Extract (header_text, footer_text, table_header_text) from a pdfplumber page excluding table rows."""
    h = float(page.height)
    w = float(page.width)
    words = page.extract_words(keep_blank_chars=False) or []

    # Group words into top-down lines (tolerance ~4pt)
    words_sorted = sorted(words, key=lambda wd: (wd["top"], wd["x0"]))
    grouped: list[tuple[float, list[str]]] = []
    for wd in words_sorted:
        if not grouped or abs(wd["top"] - grouped[-1][0]) > 4.0:
            grouped.append((wd["top"], [wd["text"]]))
        else:
            grouped[-1][1].append(wd["text"])

    lines = [(y, " ".join(parts).lower()) for y, parts in grouped]
    table_hdr_y = _find_table_header_y_from_lines(lines)

    header_cutoff_y = min(table_hdr_y, h * 0.45) if table_hdr_y is not None else (h * 0.45)
    footer_start_y = h * 0.86

    header_text = ""
    if header_cutoff_y > 0:
        header_text = page.crop((0, 0, w, header_cutoff_y)).extract_text(layout=True) or ""

    footer_text = ""
    if footer_start_y < h:
        footer_text = page.crop((0, footer_start_y, w, h)).extract_text() or ""

    table_header_text = ""
    if table_hdr_y is not None:
        band_top = max(0.0, table_hdr_y - 4.0)
        band_bot = min(h, table_hdr_y + 18.0)
        table_header_text = page.crop((0, band_top, w, band_bot)).extract_text() or ""

    return header_text, footer_text, table_header_text


def extract_pdf_header_footer(pdf_path: str | Path, password: str = "") -> tuple[str, str, str]:
    """Open page 1 via pdfplumber and return (header_text, footer_text, table_header_text)."""
    with pdfplumber.open(str(pdf_path), password=password or None) as pdf:
        if not pdf.pages:
            return "", "", ""
        p0 = pdf.pages[0]
        res = extract_pdfplumber_header_footer(p0)
        p0.flush_cache()
        return res


def extract_pypdf_header_footer(page) -> tuple[str, str, str]:
    """Extract (header_text, footer_text, table_header_text) from a pypdf PageObject using visitor coordinates."""
    h_pt = float(page.mediabox.height)
    tokens: list[tuple[float, float, str]] = []

    def visitor(text, cm, tm, fontDict, fontSize):
        t = (text or "").strip()
        if not t:
            return
        x = float(cm[0] * tm[4] + cm[4])
        y_bot = float(cm[3] * tm[5] + cm[5])
        y_top = h_pt - y_bot
        tokens.append((y_top, x, t))

    page.extract_text(visitor_text=visitor)
    if not tokens:
        return "", "", ""

    tokens.sort(key=lambda item: (item[0], item[1]))
    grouped: list[tuple[float, list[str]]] = []
    for y_top, _x, t in tokens:
        if not grouped or abs(y_top - grouped[-1][0]) > 4.0:
            grouped.append((y_top, [t]))
        else:
            grouped[-1][1].append(t)

    lines = [(y, " ".join(parts).lower()) for y, parts in grouped]
    table_hdr_y = _find_table_header_y_from_lines(lines)
    # Also check SIB-style WITHDRAWALS + PARTICULARS/DEPOSITS header line if Date was on a different baseline
    if table_hdr_y is None:
        for y_top, line_lower in lines:
            if y_top > 50.0 and ("withdrawals" in line_lower or "particulars" in line_lower) and (
                "balance" in line_lower or "deposits" in line_lower
            ):
                table_hdr_y = y_top
                break

    header_cutoff_y = min(table_hdr_y, h_pt * 0.45) if table_hdr_y is not None else (h_pt * 0.45)
    footer_start_y = h_pt * 0.86

    header_lines = [" ".join(parts) for y, parts in grouped if y < header_cutoff_y]
    footer_lines = [" ".join(parts) for y, parts in grouped if y >= footer_start_y]
    table_hdr_lines: list[str] = []
    if table_hdr_y is not None:
        table_hdr_lines = [
            " ".join(parts)
            for y, parts in grouped
            if (table_hdr_y - 4.0) <= y <= (table_hdr_y + 18.0)
        ]

    return "\n".join(header_lines), "\n".join(footer_lines), "\n".join(table_hdr_lines)
