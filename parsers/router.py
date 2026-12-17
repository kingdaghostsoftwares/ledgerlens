"""Unified statement router with automatic password vault unlocking and bank detection."""

from __future__ import annotations

from pathlib import Path
from pypdf import PdfReader

from .federal_pdf import is_federal_pdf, parse_federal_pdf
from .generic_pdf import parse_generic_pdf
from .hdfc_idfc_pdf import is_hdfc_pdf, is_idfc_pdf, parse_hdfc_pdf, parse_idfc_pdf
from .icici_pdf import is_icici_pdf, parse_icici_pdf
from .models import ParsedStatement, PasswordRequiredError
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
        bank = tabular_mapping.get("bank_name", "Imported Statement") if tabular_mapping else "Imported Statement"
        acct_no = tabular_mapping.get("account_no", "") if tabular_mapping else ""
        acct_type = tabular_mapping.get("account_type", "UNKNOWN") if tabular_mapping else "UNKNOWN"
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

    if is_sib_pdf(path, password=used_pw):
        return parse_sib_pdf(path, is_readonly=is_readonly, password=used_pw), used_pw
    if is_federal_pdf(path, password=used_pw):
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
    if is_sbi_pdf(path, password=used_pw, ocr_cache_dir=ocr_cache_dir):
        return parse_sbi_pdf(path, password=used_pw, ocr_cache_dir=ocr_cache_dir, is_readonly=is_readonly), used_pw
    if is_hdfc_pdf(path, password=used_pw):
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
    if is_idfc_pdf(path, password=used_pw, ocr_cache_dir=ocr_cache_dir):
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
    if is_icici_pdf(path, password=used_pw):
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
