"""Transaction classifier: extracts channel, clean counterparty, cash branch, account metadata, and entity group."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re

from parsers.models import RawTransaction

ENTITY_GROUP_LABELS = {
    "THIRD_PARTY": "Third Party",
    "SELF_OWN": "Self / Own Account",
    "CASH_HOME_BRANCH": "Cash Deposit (Home Branch)",
    "CASH_OTHER_BRANCH": "Cash Deposit (Other Branch)",
    "BANK_CHARGES": "Bank Charges & Fees",
    "ATM_POS": "ATM / POS Card",
    "EXPORT_BILLS": "Export / Bill Realization",
    "CTS_REVERSAL": "CTS Cheque / Reversal",
    "INTEREST_INCOME": "Interest Credit",
}

DEFAULT_CATEGORY_COLORS = {
    "THIRD_PARTY": "#2563eb",
    "SELF_OWN": "#7c3aed",
    "CASH_HOME_BRANCH": "#0f766e",
    "CASH_OTHER_BRANCH": "#d97706",
    "BANK_CHARGES": "#dc2626",
    "ATM_POS": "#ea580c",
    "EXPORT_BILLS": "#0284c7",
    "CTS_REVERSAL": "#64748b",
    "INTEREST_INCOME": "#16a34a",
}

STARTER_CATEGORY_PRESETS = [
    {"label": "Family", "color": "#ec4899"},
    {"label": "Friends", "color": "#8b5cf6"},
    {"label": "Business", "color": "#059669"},
    {"label": "Fixed Deposit (FD)", "color": "#0284c7"},
    {"label": "Recurring Deposit (RD)", "color": "#0891b2"},
    {"label": "Salary / Income", "color": "#16a34a"},
    {"label": "Loans & EMI", "color": "#dc2626"},
    {"label": "Investments", "color": "#ca8a04"},
    {"label": "Personal", "color": "#64748b"},
]


def make_category_code(label: str, existing_codes: set[str] | None = None) -> str:
    """Create a unique uppercase slug code from a user-provided category label."""
    base = re.sub(r"[^A-Z0-9]+", "_", str(label or "").upper()).strip("_")
    if not base:
        base = "CUSTOM_CAT"
    base = base[:36]
    used = {c.upper() for c in (existing_codes or set())}
    if base not in used:
        return base
    i = 2
    while f"{base}_{i}" in used:
        i += 1
    return f"{base}_{i}"


def _safe_int(val: object, default: int) -> int:
    try:
        return int(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def get_category_definitions(state: dict | None = None) -> list[dict]:
    """Return ordered list of built-in and custom category dicts merged with user edits.

    All categories default to include_in_party_tally=True per workspace preference.
    """
    saved = (state or {}).get("categories") or {}
    items: list[dict] = []
    seen: set[str] = set()

    for idx, (code, default_label) in enumerate(ENTITY_GROUP_LABELS.items()):
        ov = saved.get(code) if isinstance(saved, dict) else None
        if isinstance(ov, dict):
            items.append(
                {
                    "code": code,
                    "label": str(ov.get("label") or default_label).strip() or default_label,
                    "default_label": default_label,
                    "color": str(ov.get("color") or DEFAULT_CATEGORY_COLORS.get(code, "#475569")),
                    "is_builtin": True,
                    "include_in_party_tally": bool(ov.get("include_in_party_tally", True)),
                    "sort_order": _safe_int(ov.get("sort_order"), idx * 10),
                }
            )
        else:
            items.append(
                {
                    "code": code,
                    "label": default_label,
                    "default_label": default_label,
                    "color": DEFAULT_CATEGORY_COLORS.get(code, "#475569"),
                    "is_builtin": True,
                    "include_in_party_tally": True,
                    "sort_order": idx * 10,
                }
            )
        seen.add(code)

    if isinstance(saved, dict):
        custom_idx = 0
        for code, entry in saved.items():
            c_up = str(code).strip().upper()
            if not c_up or c_up in seen or not isinstance(entry, dict):
                continue
            custom_idx += 1
            items.append(
                {
                    "code": c_up,
                    "label": str(entry.get("label") or c_up).strip() or c_up,
                    "default_label": str(entry.get("label") or c_up).strip() or c_up,
                    "color": str(entry.get("color") or "#4f46e5"),
                    "is_builtin": False,
                    "include_in_party_tally": bool(entry.get("include_in_party_tally", True)),
                    "sort_order": _safe_int(entry.get("sort_order"), 100 + custom_idx * 10),
                }
            )
            seen.add(c_up)

    items.sort(key=lambda x: (x["sort_order"], 0 if x["is_builtin"] else 1, x["label"].upper()))
    return items


def get_category_labels(state: dict | None = None) -> dict[str, str]:
    """Return {category_code: display_label} including renamed built-ins and custom categories."""
    return {c["code"]: c["label"] for c in get_category_definitions(state)}


def get_party_tally_groups(state: dict | None = None) -> set[str]:
    """Return set of category codes currently enabled for display in Party Tally & Yearly Comparison."""
    return {c["code"] for c in get_category_definitions(state) if c.get("include_in_party_tally", True)}


@dataclass
class CleanedTransaction:
    """Normalized, classified, and enriched bank transaction."""

    txn_id: str
    date: date
    fy: str
    month_key: str
    month_label: str
    source_file: str
    page_no: int
    row_idx: int
    particulars: str
    chq_no: str
    withdrawal: Decimal
    deposit: Decimal
    balance: Decimal | None
    balance_type: str
    channel: str
    entity_group: str
    raw_party: str
    party_name: str
    sub_tag: str
    reference_no: str
    cash_branch: str
    cash_scope: str
    is_cash_handling_charge: bool = False
    cts_pair_id: str = ""
    remark: str = ""
    bank_name: str = ""
    account_no: str = ""
    account_type: str = "UNKNOWN"
    account_label: str = ""
    is_contra: bool = False
    contra_match_id: str = ""
    has_balance_mismatch: bool = False
    expected_balance: Decimal | None = None
    prev_balance: Decimal | None = None
    mismatch_note: str = ""
    is_manually_edited: bool = False
    original_withdrawal: Decimal | None = None
    original_deposit: Decimal | None = None
    original_balance: Decimal | None = None
    is_first_row_in_statement: bool = False
    is_duplicate: bool = False
    duplicate_of_file: str = ""
    duplicate_of_txn_id: str = ""
    original_particulars: str = ""
    is_manual_row: bool = False
    stmt_seq: int = 0
    is_frozen: bool = False
    category_locked: bool = False
    party_locked: bool = False
    contra_pair_label: str = ""


def compute_fy(d: date) -> str:
    """Return Indian Financial Year string (Apr-Mar), e.g. 'FY 2022-23'."""
    start_year = d.year if d.month >= 4 else d.year - 1
    end_short = str((start_year + 1) % 100).zfill(2)
    return f"FY {start_year}-{end_short}"


def _clean_spaces(text: str | None) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _is_holder_name(name: str | None, holder_aliases: list[str] | str | None) -> bool:
    """Return True if name matches or is a safe word-boundary prefix of any client holder alias."""
    norm_name = re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9\s]", "", str(name or "").upper())).strip()
    if not norm_name:
        return False
    aliases = [holder_aliases] if isinstance(holder_aliases, str) else list(holder_aliases or [])
    for alias in aliases:
        norm_holder = re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9\s]", "", str(alias or "").upper())).strip()
        if not norm_holder:
            continue
        if norm_name == norm_holder:
            return True
        shorter, longer = (norm_name, norm_holder) if len(norm_name) <= len(norm_holder) else (norm_holder, norm_name)
        if len(shorter) >= 7 and longer.startswith(shorter):
            # Allow long truncated names (>=12 chars) or word-boundary matches
            if len(shorter) >= 12 or len(longer) == len(shorter) or longer[len(shorter)] == " ":
                return True
    return False


def _is_home_branch(branch: str | None, home_branch: str | None) -> bool:
    b = re.sub(r"[^A-Z0-9]", "", str(branch or "").upper())
    h = re.sub(r"[^A-Z0-9]", "", str(home_branch or "").upper())
    if not h:
        return False
    return b == h or h in b


def _is_ref_or_code_token(token: str) -> bool:
    u = token.upper().strip()
    if re.match(r"^[A-Z]{4}0[A-Z0-9]{6}$", u):
        return True
    if u in (
        "CR", "DR", "INWARD", "OUTWARD", "INW", "OUT", "NA",
        "NEFT", "RTGS", "IMPS", "SIBL", "HDFC", "ICIC", "SBIN",
        "FDRL", "IFO", "P2A", "P2M",
        "TO", "FROM", "BY", "TRF", "TFR", "TRANSFER", "RETURN",
    ):
        return True
    digit_count = sum(1 for ch in u if ch.isdigit())
    if digit_count >= 4:
        return True
    return False


def _extract_rtgs_neft_party(rest: str) -> tuple[str, str]:
    """Extract counterparty and reference from RTGS/NEFT narration variants."""
    cleaned = _clean_spaces(rest)
    for sep in ("/", ":", "*"):
        if sep in cleaned:
            parts = [p.strip() for p in cleaned.split(sep) if p.strip()]
            if not parts:
                continue
            candidates = [p for p in parts if not _is_ref_or_code_token(p)]
            ref = next((p for p in parts if sum(1 for c in p if c.isdigit()) >= 6), "")
            party = candidates[0] if candidates else parts[-1]
            return party.upper(), ref
    if "-" in cleaned and not cleaned.startswith("-"):
        parts = [p.strip() for p in cleaned.split("-") if p.strip()]
        if parts:
            candidates = [p for p in parts if not _is_ref_or_code_token(p)]
            ref = next((p for p in parts if sum(1 for c in p if c.isdigit()) >= 6), "")
            party = candidates[0] if candidates else parts[-1]
            return party.upper(), ref
    return cleaned.upper(), ""


def _strip_sbi_trailing_branch(text: str) -> str:
    """Remove trailing SBI branch stamp like '0098328162092 AT 09154 MAWLAI MAWDATBAKI'."""
    cleaned = re.sub(r"\b\d{10,16}\s*AT\s*\d{4,5}\s+[A-Z0-9 ()\-]+$", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bAT\s+\d{4,5}\s+[A-Z0-9 ()\-]+$", "", cleaned, flags=re.IGNORECASE)
    return _clean_spaces(cleaned)


def _matches_known_account(acct_fragment: str, known_accounts: set[str]) -> str:
    """Return matching full/masked account string if fragment matches client's own accounts."""
    digits = re.sub(r"\D", "", acct_fragment)
    if not digits:
        return ""
    for ka in known_accounts:
        kd = re.sub(r"\D", "", ka)
        if not kd:
            continue
        if digits == kd or (len(digits) >= 4 and kd.endswith(digits)) or (len(kd) >= 4 and digits.endswith(kd)):
            return ka
    return ""


def classify_transaction(
    raw: RawTransaction,
    home_branch: str = "SHILLONG",
    account_holder: str | list[str] = "",
    known_accounts: set[str] | None = None,
) -> CleanedTransaction:
    """Classify a RawTransaction into channel, entity_group, party, contra flag, and cash branch."""
    home_branch = str(home_branch or "SHILLONG")
    p = _clean_spaces(raw.particulars)
    up = p.upper()
    fy = compute_fy(raw.date)
    month_key = raw.date.strftime("%Y-%m")
    month_label = raw.date.strftime("%b %Y")

    raw_holders = [account_holder] if isinstance(account_holder, str) else list(account_holder or [])
    holder_aliases = [str(h).strip() for h in raw_holders if str(h or "").strip()]
    known_accts = {str(a).strip() for a in (known_accounts or set()) if str(a or "").strip()}

    channel = "BANK TRANSFER"
    entity_group = "THIRD_PARTY"
    raw_party = up
    sub_tag = ""
    reference_no = raw.chq_no or ""
    cash_branch = ""
    cash_scope = ""
    is_cash_handling = False
    is_contra = False

    # Strip SBI outer wrapper ("WDL TFR " / "DEP TFR ") into body for inner inspection
    sbi_body = ""
    m_sbi_wrap = re.match(r"^(?:WDL|DEP)\s+TFR\s+(.+)$", p, re.IGNORECASE)
    if m_sbi_wrap:
        sbi_body = _strip_sbi_trailing_branch(m_sbi_wrap.group(1))
    sbi_up = sbi_body.upper()

    # 1. Cash Deposits (SIB, SBI, HDFC, IDFC, generic)
    m_cash_br = re.match(r"^BY CASH\s+BR\s*:\s*(.+)$", p, re.IGNORECASE)
    if m_cash_br:
        channel = "CASH DEPOSIT"
        cash_branch = _clean_spaces(m_cash_br.group(1)).upper()
        if _is_home_branch(cash_branch, home_branch):
            entity_group = "CASH_HOME_BRANCH"
            cash_scope = "HOME_BRANCH"
        else:
            entity_group = "CASH_OTHER_BRANCH"
            cash_scope = "OTHER_BRANCH"
        raw_party = f"CASH DEPOSIT ({cash_branch})"
    elif re.match(r"^(?:BY\s+CASH\s*:|CASH\s*DEP|CDM\s*DEP|CASH\s+DEPOSIT|BY\s+CASH\b)", p, re.IGNORECASE):
        channel = "CASH DEPOSIT"
        m_br_hint = re.search(r"(?:BR\s*:|BRANCH\s*:|AT\s+|-\s*)([A-Z0-9 ,.-]+)$", up)
        if m_br_hint and "INITIAL" not in up:
            cash_branch = _clean_spaces(m_br_hint.group(1))
        else:
            cash_branch = f"{home_branch.upper()} (INITIAL DEPOSIT)" if "INITIAL" in up else home_branch.upper()
        if _is_home_branch(cash_branch, home_branch):
            entity_group = "CASH_HOME_BRANCH"
            cash_scope = "HOME_BRANCH"
        else:
            entity_group = "CASH_OTHER_BRANCH"
            cash_scope = "OTHER_BRANCH"
        raw_party = f"CASH DEPOSIT ({cash_branch})"

    # 2. Interest Credit & Loan/OD Debit Interest
    elif "INTEREST CREDIT" in up or "INT.PD" in up or up.startswith("CREDIT INTEREST"):
        channel = "INTEREST"
        entity_group = "INTEREST_INCOME"
        raw_party = "BANK INTEREST CREDIT"
    elif up.startswith("INT:"):
        channel = "INTEREST"
        if raw.deposit > Decimal("0.00") and raw.withdrawal == Decimal("0.00"):
            entity_group = "INTEREST_INCOME"
            raw_party = "BANK INTEREST CREDIT"
        else:
            entity_group = "BANK_CHARGES"
            raw_party = "LOAN / OD INTEREST CHARGED"
    elif up in ("TO INTEREST", "INTEREST DEBIT", "INTEREST CHARGED") or up.startswith("TO INTEREST"):
        channel = "INTEREST"
        entity_group = "BANK_CHARGES"
        raw_party = "LOAN / OD INTEREST CHARGED"

    # 3. Cash Handling & Bank Charges / DD / SBI Fees
    elif "CASH HANDLING CHARGE" in up:
        channel = "BANK CHARGES"
        entity_group = "BANK_CHARGES"
        raw_party = "CASH HANDLING CHARGE"
        is_cash_handling = True
        sub_tag = "Cash Handling"
    elif any(
        k in up
        for k in (
            "ATM CARD ISSUANCE CHG",
            "GST FOR ATM CARD",
            "SMS CHARGES",
            "CONSOLIDATED CHARGE DEBIT",
            "COMMISSION ON DD",
            "DD/CC ISSUED",
            "SERVICE CHARGE",
            "MIN BAL",
            "AC KEEPING FEES",
            "ATMCARD AMC",
            "MANDATE FAIL CHRG",
            "PMSBY RENEWAL",
            "COMM ON LOAN PROCESSING",
            "CERSAI CHARGES",
            "FUNDS INSUFFIC",
            "DEBIT CARD AMC",
        )
        or ("CREDIT CARD" in up and "FEE" in up)
    ):
        channel = "BANK CHARGES"
        entity_group = "BANK_CHARGES"
        if "COMMISSION ON DD" in up:
            raw_party = "DD/TT COMMISSION"
        elif "DD/CC ISSUED" in up:
            raw_party = "DD/CC ISSUED CHARGES"
        elif "CONSOLIDATED CHARGE" in up:
            raw_party = "CONSOLIDATED BANK CHARGES"
        elif "AC KEEPING FEES" in up:
            raw_party = "A/C KEEPING FEES"
        elif "ATMCARD AMC" in up or "DEBIT CARD AMC" in up:
            raw_party = "ATM / DEBIT CARD AMC"
        elif "CREDIT CARD" in up and "FEE" in up:
            raw_party = "CREDIT CARD FEE"
        elif "MANDATE FAIL CHRG" in up:
            raw_party = "MANDATE FAIL CHARGE"
        elif "PMSBY RENEWAL" in up:
            raw_party = "PMSBY INSURANCE RENEWAL"
        elif "COMM ON LOAN PROCESSING" in up:
            raw_party = "LOAN PROCESSING COMMISSION"
        elif "CERSAI CHARGES" in up:
            raw_party = "CERSAI CHARGES"
        elif "FUNDS INSUFFIC" in up:
            raw_party = "CHEQUE BOUNCE / INSUFFICIENT FUNDS CHG"
        else:
            raw_party = "ATM / SMS / BANK CHARGES"

    # 4. Export / Foreign Bill Realization
    elif re.match(r"^BILL ID\s*:\s*\[([^\]]+)\]\s*:\s*REALIZE", p, re.IGNORECASE):
        m_bill = re.match(r"^BILL ID\s*:\s*\[([^\]]+)\]\s*:\s*(.+)$", p, re.IGNORECASE)
        bill_id = m_bill.group(1).strip().upper()
        channel = "BILL REALIZATION"
        entity_group = "EXPORT_BILLS"
        reference_no = bill_id
        raw_party = f"BILL REALIZATION ({bill_id})"

    # 5. CTS Cheque Clearing / Bounces
    elif re.match(r"^(\d{5,8})\s*:\s*(?:SOUTH O/W|CTS-)", p, re.IGNORECASE) or re.match(
        r"^INST\s+(\d{5,8})\s*:\s*(.+)$", p, re.IGNORECASE
    ):
        channel = "CTS CLEARING"
        entity_group = "CTS_REVERSAL"
        m1 = re.match(r"^(\d{5,8})\s*:\s*(.+)$", p)
        m2 = re.match(r"^INST\s+(\d{5,8})\s*:\s*(.+)$", p, re.IGNORECASE)
        inst = (m1 or m2).group(1)
        desc = (m1 or m2).group(2).strip().upper()
        reference_no = inst
        sub_tag = desc
        raw_party = f"CTS CHEQUE #{inst}"

    # 6. ATM & POS Shopping (SIB + SBI "ATM WDL ATM CASH ...")
    elif up.startswith("ATM WITHDRAWAL") or up.startswith("ATM WDL"):
        channel = "ATM"
        entity_group = "ATM_POS"
        raw_party = "ATM WITHDRAWAL"
        m_rrn = re.search(r"(?:RRN-|ATM CASH\s+)(\d+)", up)
        if m_rrn:
            reference_no = m_rrn.group(1)
        sub_tag = p.split(":", 1)[1].strip() if ":" in p else p
    elif up.startswith("SHOPPING:"):
        channel = "POS/CARD"
        entity_group = "ATM_POS"
        rest = p.split(":", 1)[1].strip()
        m_rrn = re.search(r"RRN-(\d+)", rest, re.IGNORECASE)
        if m_rrn:
            reference_no = m_rrn.group(1)
        merchant = re.sub(r"/RRN-\d+.*$", "", rest, flags=re.IGNORECASE).strip()
        raw_party = merchant.upper() or "POS SHOPPING"
    elif up.startswith("POS/"):
        channel = "POS/CARD"
        entity_group = "ATM_POS"
        parts = [seg.strip() for seg in p.split("/") if seg.strip()]
        rrn_cand = next((s for s in parts[1:] if re.match(r"^\d{6,}$", s)), "")
        if rrn_cand:
            reference_no = rrn_cand
        merch_parts = [
            s
            for s in parts[1:]
            if s != rrn_cand and not re.match(r"^\d{1,2}:\d{2}(?::\d{2})?$", s)
        ]
        merchant = re.sub(r"\\.*$", "", merch_parts[0]).strip() if merch_parts else ""
        raw_party = merchant.upper() or "POS SHOPPING"

    # 7. SBI NACH / CMP Mandate / INB / PFN / SBIY Transfer / SBI IMPS / SBI UPI
    elif up.startswith("DEBIT CMP MANDATE DEBIT"):
        channel = "NACH / MANDATE"
        entity_group = "THIRD_PARTY"
        rest = re.sub(r"^DEBIT\s+CMP\s+MANDATE\s+DEBIT\s+", "", p, flags=re.IGNORECASE)
        rest = re.sub(r"\s*-\s*SI$", "", rest, flags=re.IGNORECASE).strip()
        raw_party = rest.upper() or "NACH MANDATE"
        sub_tag = "Mandate SI"

    elif sbi_body and sbi_up.startswith("CMP "):
        channel = "NACH / MANDATE"
        entity_group = "THIRD_PARTY"
        m_cmp = re.search(r"\bOF\s+([A-Z0-9 &.\-]+?)$", sbi_up)
        raw_party = m_cmp.group(1).strip() if m_cmp else sbi_up

    elif sbi_body and sbi_up.startswith("INB "):
        channel = "INTERNET BANKING"
        m_acct = re.search(r"(\d{9,16})\s+OF\s+(?:SHRI|SMT|MR|MS|MRS)?\.?\s*(.+)$", sbi_up)
        if m_acct:
            target_acct = m_acct.group(1)
            target_name = _clean_spaces(m_acct.group(2))
            if _matches_known_account(target_acct, known_accts) or _is_holder_name(target_name, holder_aliases):
                entity_group = "SELF_OWN"
                is_contra = True
                raw_party = f"OWN A/C (SBI ..{target_acct[-4:]})"
            else:
                entity_group = "THIRD_PARTY"
                raw_party = target_name
        else:
            entity_group = "THIRD_PARTY"
            raw_party = _clean_spaces(sbi_body[4:]).upper()

    elif sbi_body and sbi_up.startswith("PFN "):
        channel = "NEFT / PF CLAIM"
        entity_group = "THIRD_PARTY"
        raw_party = "PF CLAIM PAYMENT"
        m_cmp = re.match(r"PFN\s+([A-Z0-9]+)", sbi_up)
        if m_cmp:
            reference_no = m_cmp.group(1)

    elif (sbi_body and re.match(r"^(NEFT|RTGS)\*", sbi_up)) or re.match(r"^(NEFT|RTGS)\*", up):
        star_body = sbi_body or p
        parts = [seg.strip() for seg in star_body.split("*")]
        channel = (parts[0] or "NEFT").upper()
        reference_no = re.sub(r"\s+", "", parts[2]) if len(parts) > 2 else ""
        party_cand = _clean_spaces(parts[3]).upper() if len(parts) > 3 and parts[3] else (sbi_up or up)
        raw_party = party_cand
        if len(parts) > 4 and parts[4]:
            sub_tag = _clean_spaces(parts[4])
        if _is_holder_name(raw_party, holder_aliases):
            entity_group = "SELF_OWN"
            is_contra = True

    elif up.startswith("REMT THRU CHQ RTGS") or (sbi_body and (sbi_up.startswith("RTGS") or "RTGS UTR NO" in sbi_up)):
        channel = "RTGS"
        m_utr = re.search(r"UTR\s*NO\s*[:\s]*([A-Z0-9]+)", up)
        if m_utr:
            reference_no = m_utr.group(1)
        m_acct = re.search(r"(\d{9,16})\s+OF\s+(?:SHRI|SMT|MR|MS|MRS)?\.?\s*(.+)$", sbi_up or up)
        if m_acct:
            target_acct = m_acct.group(1)
            target_name = _clean_spaces(m_acct.group(2))
            if _matches_known_account(target_acct, known_accts) or _is_holder_name(target_name, holder_aliases):
                entity_group = "SELF_OWN"
                is_contra = True
                raw_party = f"OWN A/C (SBI ..{target_acct[-4:]})"
            else:
                raw_party = target_name
        else:
            cleaned_rtgs = re.sub(r"RTGS\s*(?:UTR\s*NO\s*[:\s]*)?[A-Z0-9]{12,}", "", sbi_up or up).strip()
            cleaned_rtgs = re.sub(r"^REMT\s+THRU\s+CHQ\s*", "", cleaned_rtgs).strip()
            raw_party = _clean_spaces(cleaned_rtgs) or f"RTGS ({reference_no or 'TRANSFER'})"
            if _is_holder_name(raw_party, holder_aliases):
                entity_group = "SELF_OWN"
                is_contra = True

    elif (
        up.startswith("CAS CHQ XFER")
        or up.startswith("CHQ TRFR")
        or up.startswith("DIRECT DR")
        or (
            sbi_body
            and (
                sbi_up.startswith("SBIY")
                or "TRANSFER TO FA" in sbi_up
                or re.search(r"\b\d{9,16}\s+OF\s+", sbi_up)
            )
        )
    ):
        body_norm = _strip_sbi_trailing_branch(sbi_body or p)
        body_up = body_norm.upper()
        channel = "CHEQUE TRANSFER" if ("CHQ" in body_up or "CHQ" in up) else "SBI TRANSFER"
        m_ref = re.match(r"^(SBI[A-Z0-9]+)", body_up)
        if m_ref:
            reference_no = m_ref.group(1)
        if "OD UTILISATION" in body_up:
            sub_tag = "OD Utilisation"
        elif "FUND TRF" in body_up:
            sub_tag = "Fund Transfer"
        m_acct = re.search(r"(\d{9,16})\s+OF\s+(?:SHRI|SMT|MR|MS|MRS)?\.?\s*(.+)$", body_up)
        if m_acct:
            target_acct = m_acct.group(1)
            target_name = _clean_spaces(m_acct.group(2))
            matched_acct = _matches_known_account(target_acct, known_accts)
            if matched_acct or _is_holder_name(target_name, holder_aliases):
                entity_group = "SELF_OWN"
                is_contra = True
                raw_party = f"OWN A/C (SBI ..{target_acct[-4:]})"
            else:
                entity_group = "THIRD_PARTY"
                raw_party = target_name
        else:
            raw_party = body_up

    elif sbi_body and sbi_up.startswith("IMPS/"):
        channel = "IMPS"
        parts = [seg.strip() for seg in sbi_body.split("/") if seg.strip()]
        reference_no = parts[1] if len(parts) > 1 and parts[1].isdigit() else ""
        # Format: IMPS/<RRN>/<BANK>-XX<LAST3>-<NAME>/<REMARK> or IMPS/<RRN>/<BANK> <NAME>/<REMARK>
        mid = parts[2] if len(parts) > 2 else ""
        sub_tag = parts[3] if len(parts) > 3 else ""
        m_masked = re.match(r"^([A-Z0-9]+)[-\s]+XX?(\d{3,4})[-\s]+(.+)$", mid, re.IGNORECASE)
        if m_masked:
            bank_tag = m_masked.group(1).upper()
            last_digits = m_masked.group(2)
            name_part = _clean_spaces(m_masked.group(3)).upper()
            if _is_holder_name(name_part, holder_aliases) or _matches_known_account(last_digits, known_accts):
                entity_group = "SELF_OWN"
                is_contra = True
                norm_bank = "HDFC" if bank_tag in ("RE1", "HDFC") else ("SIB" if bank_tag in ("SIB", "SIBL") else bank_tag)
                raw_party = f"OWN A/C ({norm_bank} ..{last_digits})"
            else:
                entity_group = "THIRD_PARTY"
                raw_party = name_part
        else:
            raw_party = mid.upper() or sbi_up
            if _is_holder_name(raw_party, holder_aliases):
                entity_group = "SELF_OWN"
                is_contra = True

    elif sbi_body and sbi_up.startswith("UPI/"):
        channel = "UPI"
        parts = [seg.strip() for seg in sbi_body.split("/") if seg.strip()]
        # SBI UPI format: UPI/DR|CR/<RRN>/<PARTY>/<BANK>/<VPA>/<REMARK>
        reference_no = next((s for s in parts if re.match(r"^\d{10,}$", s)), "")
        candidates = [
            s
            for s in parts[1:]
            if s != reference_no and s.upper() not in ("DR", "CR", "UPI", "NA")
        ]
        raw_party = _clean_spaces(candidates[0]).upper() if candidates else sbi_up
        sub_tag = _clean_spaces(candidates[2] if len(candidates) > 2 else (candidates[1] if len(candidates) > 1 else ""))
        if _is_holder_name(raw_party, holder_aliases):
            entity_group = "SELF_OWN"
            is_contra = True
            raw_party = f"OWN A/C (UPI - {holder_aliases[0]})" if holder_aliases else raw_party

    # 8. Standing Instruction / Own Deposit
    elif up.startswith("SI CREDIT TO"):
        channel = "STANDING INSTRUCTION"
        entity_group = "SELF_OWN"
        acct = up.replace("SI CREDIT TO", "").strip()
        reference_no = acct
        raw_party = f"SI CREDIT A/C {acct}"
    elif re.match(r"^TO DEPOSIT\s*-\s*(.+)$", p, re.IGNORECASE):
        m_dep = re.match(r"^TO DEPOSIT\s*-\s*(.+)$", p, re.IGNORECASE)
        holder = _clean_spaces(m_dep.group(1)).upper()
        channel = "BANK TRANSFER"
        if _is_holder_name(holder, holder_aliases):
            entity_group = "SELF_OWN"
            raw_party = holder_aliases[0].upper() if holder_aliases else holder
        else:
            entity_group = "THIRD_PARTY"
            raw_party = holder
        sub_tag = "To Deposit"

    # 9. RTGS & NEFT (SIB / HDFC / IDFC / Generic)
    elif re.match(r"^RTGS[:/\-\s]+(.+)$", p, re.IGNORECASE):
        m_rtgs = re.match(r"^RTGS[:/\-\s]+(.+)$", p, re.IGNORECASE)
        channel = "RTGS"
        party, ref = _extract_rtgs_neft_party(m_rtgs.group(1))
        raw_party = party
        if ref:
            reference_no = ref
        if _is_holder_name(raw_party, holder_aliases):
            entity_group = "SELF_OWN"
            is_contra = True

    elif re.match(r"^NEFT[:/\-\s]+(.+)$", p, re.IGNORECASE):
        m_neft = re.match(r"^NEFT[:/\-\s]+(.+)$", p, re.IGNORECASE)
        channel = "NEFT"
        party, ref = _extract_rtgs_neft_party(m_neft.group(1))
        raw_party = party
        if ref:
            reference_no = ref
        if _is_holder_name(raw_party, holder_aliases):
            entity_group = "SELF_OWN"
            is_contra = True

    # 10. UPI (SIB / HDFC / IDFC / Generic)
    elif up.startswith("UPI/") or up.startswith("UPI-"):
        channel = "UPI"
        m_upi = re.match(r"^UPI/([^/]+)/RRN-(\d+)/([^/]+)(?:/(.*))?$", p, re.IGNORECASE)
        if m_upi:
            reference_no = m_upi.group(2)
            raw_party = _clean_spaces(m_upi.group(3)).upper()
            sub_tag = _clean_spaces(m_upi.group(4) or "")
        else:
            sep = "/" if up.startswith("UPI/") else "-"
            parts = [seg.strip() for seg in p.split(sep) if seg.strip()]
            rrn_cand = next((s for s in parts if re.match(r"^(?:RRN-)?\d{8,}$", s, re.IGNORECASE)), "")
            reference_no = rrn_cand.replace("RRN-", "").replace("rrn-", "")
            name_cands = [
                s
                for s in parts[1:]
                if s != rrn_cand
                and s.upper() not in ("DR", "CR", "P2A", "P2M", "UPI", "NA")
                and not re.match(r"^[A-Z]{4}$", s.upper())
            ]
            raw_party = _clean_spaces(name_cands[0]).upper() if name_cands else up
            sub_tag = _clean_spaces(name_cands[1]) if len(name_cands) > 1 else ""
        if _is_holder_name(raw_party, holder_aliases):
            entity_group = "SELF_OWN"
            raw_party = holder_aliases[0].upper() if holder_aliases else raw_party

    # 11. IMPS (SIB / Federal / HDFC / Generic)
    elif (
        up.startswith("IMPS/")
        or up.startswith("IMPS-")
        or re.match(r"^(?:FT|MB)\s+IMPS[/-]", up)
    ):
        channel = "IMPS"
        imps_body = re.sub(r"^(?:FT|MB)\s+", "", p, flags=re.IGNORECASE)
        m_imps = re.match(r"^IMPS/([^/]+)/(\d+)/([^/]+)(?:/([^/]+))?(?:/.*)?$", imps_body, re.IGNORECASE)
        if m_imps:
            reference_no = m_imps.group(2)
            cand3 = _clean_spaces(m_imps.group(3)).upper()
            cand4 = _clean_spaces(m_imps.group(4) or "").upper()
            if _is_ref_or_code_token(cand3) and cand4:
                raw_party = cand4
                sub_tag = cand3
            else:
                raw_party = cand3
                sub_tag = cand4
        else:
            sep = "/" if imps_body.upper().startswith("IMPS/") else "-"
            parts = [seg.strip() for seg in imps_body.split(sep) if seg.strip()]
            rrn_cand = next((s for s in parts if re.match(r"^\d{8,}$", s)), "")
            reference_no = rrn_cand
            name_cands = [
                s
                for s in parts[1:]
                if s != rrn_cand
                and s.upper() not in ("NA", "IMPS", "MOBLTA")
                and not _is_ref_or_code_token(s)
            ]
            raw_party = _clean_spaces(name_cands[0]).upper() if name_cands else imps_body.upper()
        if _is_holder_name(raw_party, holder_aliases):
            entity_group = "SELF_OWN"
            raw_party = holder_aliases[0].upper() if holder_aliases else raw_party

    # 12. Mobile Banking (MOB/...)
    elif up.startswith("MOB/"):
        m_mob_rrn = re.match(r"^MOB/RRN-(\d+)/(.+?)(?:/(IMPS|NEFT|RTGS|UPI|IM))?$", p, re.IGNORECASE)
        if m_mob_rrn:
            reference_no = m_mob_rrn.group(1)
            middle = _clean_spaces(m_mob_rrn.group(2))
            sub_chan = (m_mob_rrn.group(3) or "").upper()
            if sub_chan == "IM":
                sub_chan = "IMPS"
            channel = f"MOB ({sub_chan})" if sub_chan else "MOB"
            if middle.upper() == "OWN ACCOUNT":
                entity_group = "SELF_OWN"
                raw_party = "OWN ACCOUNT (IMPS)"
            else:
                m_pref = re.match(r"^(Field trip|Fees payment)\s+(.+)$", middle, re.IGNORECASE)
                if m_pref:
                    sub_tag = m_pref.group(1).title()
                    raw_party = _clean_spaces(m_pref.group(2)).upper()
                else:
                    raw_party = middle.upper()
                if _is_holder_name(raw_party, holder_aliases):
                    entity_group = "SELF_OWN"
                    raw_party = holder_aliases[0].upper() if holder_aliases else raw_party
        else:
            m_mob_tag = re.match(r"^MOB/([^/]+)/(.+)$", p, re.IGNORECASE)
            if m_mob_tag:
                channel = "MOB"
                sub_tag = _clean_spaces(m_mob_tag.group(1))
                raw_party = _clean_spaces(m_mob_tag.group(2)).upper()
                if _is_holder_name(raw_party, holder_aliases):
                    entity_group = "SELF_OWN"
                    raw_party = holder_aliases[0].upper() if holder_aliases else raw_party
            else:
                channel = "MOB"
                raw_party = up

    # 12b. Return / Reversal RTGS / NEFT / IMPS narrations (e.g. RETURN AGAINST RTGS TRANSFER : SIBLH24219407231)
    elif re.match(r"^RETURN\s+AGAINST\s+(RTGS|NEFT|IMPS)\s+TRANSFER\s*[:/\-\s]+([A-Z0-9]+)(.*)$", p, re.IGNORECASE):
        m_ret = re.match(r"^RETURN\s+AGAINST\s+(RTGS|NEFT|IMPS)\s+TRANSFER\s*[:/\-\s]+([A-Z0-9]+)(.*)$", p, re.IGNORECASE)
        channel = m_ret.group(1).upper()
        reference_no = m_ret.group(2).upper()
        sub_tag = "Return / Reversal"
        trail = _clean_spaces(m_ret.group(3).lstrip(":/- ")).upper()
        if trail and not _is_ref_or_code_token(trail):
            raw_party = trail
        else:
            raw_party = f"{channel} RETURN ({reference_no})"

    # 12c. Colon-delimited bank UTR prefixes (e.g. TO:SIBLH24108342740:MSTC LIMITED)
    elif re.match(r"^(?:TO|FROM|BY)\s*:\s*([A-Z0-9]{6,})\s*:\s*(.+)$", p, re.IGNORECASE) and (
        sum(1 for ch in re.match(r"^(?:TO|FROM|BY)\s*:\s*([A-Z0-9]{6,})\s*:\s*(.+)$", p, re.IGNORECASE).group(1) if ch.isdigit()) >= 4
    ):
        m_utr = re.match(r"^(?:TO|FROM|BY)\s*:\s*([A-Z0-9]{6,})\s*:\s*(.+)$", p, re.IGNORECASE)
        utr = m_utr.group(1).upper()
        party_part = _clean_spaces(m_utr.group(2)).upper()
        reference_no = utr
        channel = "RTGS" if ("RTGS" in utr or utr.startswith("SIBLH")) else ("NEFT" if "NEFT" in utr else "BANK TRANSFER")
        raw_party = party_part
        if _is_holder_name(raw_party, holder_aliases):
            entity_group = "SELF_OWN"
            is_contra = True
            raw_party = holder_aliases[0].upper() if holder_aliases else raw_party

    # 12d. Leading TO:/FROM:/BY: wrapper without UTR (e.g. TO:EPHIYOO MUKHIM)
    elif re.match(r"^(?:TO|FROM|BY)\s*:\s*([^:]+)$", p, re.IGNORECASE):
        m_wrap = re.match(r"^(?:TO|FROM|BY)\s*:\s*([^:]+)$", p, re.IGNORECASE)
        channel = "CHEQUE" if raw.chq_no else "BANK TRANSFER"
        raw_party = _clean_spaces(m_wrap.group(1)).upper()
        if _is_holder_name(raw_party, holder_aliases):
            entity_group = "SELF_OWN"
            is_contra = True
            raw_party = holder_aliases[0].upper() if holder_aliases else raw_party
    elif up.startswith("TFR:"):
        channel = "CHEQUE" if raw.chq_no else "BANK TRANSFER"
        raw_party = _clean_spaces(p.split(":", 1)[1]).upper() or up
        if _is_holder_name(raw_party, holder_aliases):
            entity_group = "SELF_OWN"
            is_contra = True
            raw_party = holder_aliases[0].upper() if holder_aliases else raw_party

    # 13. SELF Cheque & Plain Counterparty Names
    elif up == "SELF":
        channel = "CHEQUE" if raw.chq_no else "BANK TRANSFER"
        entity_group = "SELF_OWN"
        raw_party = "SELF (CHEQUE)"
    else:
        channel = "CHEQUE" if raw.chq_no else "BANK TRANSFER"
        raw_party = up
        if _is_holder_name(raw_party, holder_aliases):
            entity_group = "SELF_OWN"
            raw_party = holder_aliases[0].upper() if holder_aliases else raw_party

    return CleanedTransaction(
        txn_id=raw.txn_id,
        date=raw.date,
        fy=fy,
        month_key=month_key,
        month_label=month_label,
        source_file=raw.source_file,
        page_no=raw.page_no,
        row_idx=raw.row_idx,
        particulars=p,
        chq_no=raw.chq_no,
        withdrawal=raw.withdrawal,
        deposit=raw.deposit,
        balance=raw.balance,
        balance_type=raw.balance_type,
        channel=channel,
        entity_group=entity_group,
        raw_party=raw_party,
        party_name=raw_party,
        sub_tag=sub_tag,
        reference_no=reference_no,
        cash_branch=cash_branch,
        cash_scope=cash_scope,
        is_cash_handling_charge=is_cash_handling,
        bank_name=raw.bank_name,
        account_no=raw.account_no,
        account_type=raw.account_type,
        account_label=raw.account_label,
        is_contra=is_contra,
        original_particulars=raw.particulars,
    )
