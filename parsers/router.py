"""Unified statement router with automatic password vault unlocking and bank detection."""

from __future__ import annotations

from pathlib import Path
import re

from .common import open_pypdf_reader
from .detect_utils import extract_pdf_header_footer, extract_pypdf_header_footer
from .federal_pdf import is_federal_pdf, parse_federal_pdf
from .generic_pdf import parse_generic_pdf
from .hdfc_idfc_pdf import is_hdfc_pdf, is_idfc_pdf, parse_hdfc_pdf, parse_idfc_pdf
from .icici_pdf import is_icici_pdf, parse_icici_pdf
from .models import ParsedStatement, PasswordRequiredError
from .ocr_engine import ocr_pdf_pages
from .sbi_pdf import is_sbi_pdf, parse_sbi_pdf
from .sib_pdf import is_sib_pdf, parse_sib_pdf
from .tabular import parse_tabular_file


def unlock_pdf_password(
    pdf_path: str | Path,
    explicit_password: str = "",
    vault_passwords: list[str] | None = None,
) -> str:
    """Verify PDF can be opened, trying '', explicit_password, then vault_passwords. Returns working password."""
    path = Path(pdf_path)
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if not reader.is_encrypted:
        return ""

    candidates: list[str] = []
    if explicit_password:
        candidates.append(explicit_password)
    candidates.append("")
    for pw in (vault_passwords or []):
        if pw and pw not in candidates:
            candidates.append(pw)

    for cand in candidates:
        try:
            # Re-open fresh PdfReader on each attempt to avoid pypdf internal state issues
            r_try = PdfReader(str(path))
            if r_try.decrypt(cand):
                return cand
        except Exception:
            continue

    raise PasswordRequiredError(path.name, "PDF is password-protected. Please enter its password.")


def _classify_bank_from_page1_text(hdr_txt: str, ftr_txt: str, tbl_hdr_txt: str, full_p1_txt: str) -> str:
    hdr_u = (hdr_txt or "").upper()
    hf_u = f"{hdr_txt}\n{ftr_txt}".upper()
    tbl_u = (tbl_hdr_txt or "").upper()
    full_u = (full_p1_txt or "").upper()
    comb_u = f"{hf_u}\n{tbl_u}"

    if "SOUTH INDIAN BANK" in hf_u or "SOUTHINDIANBANK" in hf_u or "SIBL0" in hf_u:
        return "sib"
    if (
        "FEDERAL BANK" in hf_u
        or "FEDERALBANK.CO.IN" in hf_u
        or "THE FEDERAL BANK" in hf_u
        or "FDRL0" in hf_u
    ):
        return "federal"
    if (
        "STATEMENT OF ACCOUNT FOR THE PERIOD FROM" in hdr_u
        and "A/C NO" in hdr_u
        and "PAGE TOTAL" in full_u
    ):
        return "sib"
    if (
        "STATE BANK OF INDIA" in hf_u
        or "SBIN0" in hf_u
        or "SBI.CO.IN" in hf_u
        or "SBIYA" in hdr_u
        or "SBIY2" in hdr_u
    ):
        return "sbi"
    if (
        "HDFC BANK" in hf_u
        or "HDFC0" in hf_u
        or ("NARRATION" in tbl_u and "WITHDRAWAL AMT" in tbl_u)
    ):
        return "hdfc"
    if "IDFC FIRST" in hf_u or bool(re.search(r"\bIDFB0[A-Z0-9]{6}\b", hf_u)):
        return "idfc"
    if (
        "ICICI BANK" in comb_u
        or bool(re.search(r"\bICIC0[A-Z0-9]{6}\b", comb_u))
        or ("ICICI" in comb_u and any(k in comb_u for k in ("BALANCE(INR)", "WITHDRAWALS", "DEPOSITS", "ACCOUNT NUMBER", "STATEMENT OF")))
    ):
        return "icici"
    return ""


def _detect_bank_single_pass(path: Path, password: str, ocr_cache_dir: str | Path | None = None) -> str:
    """Detect bank in one Page-1 text probe (or one Page-1 OCR probe for scanned/image-only PDFs)."""
    try:
        reader = open_pypdf_reader(path, password=password)
        if not reader.pages:
            return ""
        p0 = reader.pages[0]
        p0_txt = p0.extract_text() or ""
        if p0_txt.strip():
            hdr, ftr, tbl = extract_pypdf_header_footer(p0)
            bank = _classify_bank_from_page1_text(hdr, ftr, tbl, p0_txt)
            if bank:
                return bank
            # Double-check with pdfplumber crop on Page 1 for rotated/complex layouts
            try:
                hdr2, ftr2, tbl2 = extract_pdf_header_footer(path, password=password)
                bank2 = _classify_bank_from_page1_text(hdr2, ftr2, tbl2, p0_txt)
                if bank2:
                    return bank2
            except Exception:
                pass
            return ""
    except PasswordRequiredError:
        raise
    except Exception:
        pass

    # Scanned / vector-outlined Page 1: single cached OCR probe for all 6 banks
    try:
        ocr_pages, _ = ocr_pdf_pages(path, password=password, cache_dir=ocr_cache_dir, scale=3.0, max_pages=1)
        if ocr_pages:
            boxes = ocr_pages[0].get("boxes") or []
            ph = float(ocr_pages[0].get("height") or 842.0)
            hdr_ocr = " ".join(b.get("text", "") for b in boxes if float(b.get("y", 0.0)) < ph * 0.45)
            ftr_ocr = " ".join(b.get("text", "") for b in boxes if float(b.get("y", 0.0)) >= ph * 0.85)
            full_ocr = " ".join(b.get("text", "") for b in boxes)
            return _classify_bank_from_page1_text(hdr_ocr, ftr_ocr, "", full_ocr)
    except Exception:
        pass
    return ""


def parse_any_statement(
    file_path: str | Path,
    password: str = "",
    vault_passwords: list[str] | None = None,
    ocr_cache_dir: str | Path | None = None,
    tabular_mapping: dict | None = None,
    default_home_branch: str = "SHILLONG",
    is_readonly: bool = False,
) -> tuple[ParsedStatement, str]:
    """Parse any PDF, CSV, or XLSX bank statement. Returns (ParsedStatement, password_used)."""
    path = Path(file_path)
    ext = path.suffix.lower()

    if ext in (".csv", ".xlsx", ".xlsm"):
        cmap = tabular_mapping.get("column_map") if tabular_mapping else None
        h_idx = tabular_mapping.get("header_row_index") if tabular_mapping else None
        bank = (tabular_mapping.get("bank_name") if tabular_mapping else None) or "Imported Statement"
        acct_no = (tabular_mapping.get("account_no") if tabular_mapping else None) or ""
        acct_type = (tabular_mapping.get("account_type") if tabular_mapping else None) or "UNKNOWN"
        parsed = parse_tabular_file(
            path,
            column_map=cmap,
            header_row_index=h_idx,
            home_branch=default_home_branch,
            bank_name=bank,
            account_no=acct_no,
            account_type=acct_type,
            is_readonly=is_readonly,
        )
        return parsed, ""

    if ext != ".pdf":
        raise ValueError(f"Unsupported statement format: {ext}")

    used_pw = unlock_pdf_password(path, explicit_password=password, vault_passwords=vault_passwords)
    detected = _detect_bank_single_pass(path, password=used_pw, ocr_cache_dir=ocr_cache_dir)

    if detected == "sib":
        return parse_sib_pdf(path, is_readonly=is_readonly, password=used_pw), used_pw
    if detected == "federal":
        return (
            parse_federal_pdf(
                path,
                password=used_pw,
                ocr_cache_dir=ocr_cache_dir,
                is_readonly=is_readonly,
                default_home_branch=default_home_branch,
            ),
            used_pw,
        )
    if detected == "sbi":
        return parse_sbi_pdf(path, password=used_pw, ocr_cache_dir=ocr_cache_dir, is_readonly=is_readonly), used_pw
    if detected == "hdfc":
        return (
            parse_hdfc_pdf(
                path,
                password=used_pw,
                is_readonly=is_readonly,
                default_home_branch=default_home_branch,
                ocr_cache_dir=ocr_cache_dir,
            ),
            used_pw,
        )
    if detected == "idfc":
        return (
            parse_idfc_pdf(
                path,
                password=used_pw,
                is_readonly=is_readonly,
                default_home_branch=default_home_branch,
                ocr_cache_dir=ocr_cache_dir,
            ),
            used_pw,
        )
    if detected == "icici":
        return (
            parse_icici_pdf(
                path,
                password=used_pw,
                ocr_cache_dir=ocr_cache_dir,
                is_readonly=is_readonly,
                default_home_branch=default_home_branch,
            ),
            used_pw,
        )

    return (
        parse_generic_pdf(
            path,
            password=used_pw,
            ocr_cache_dir=ocr_cache_dir,
            is_readonly=is_readonly,
            default_home_branch=default_home_branch,
        ),
        used_pw,
    )
