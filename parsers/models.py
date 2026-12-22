"""Data models for parsed bank statements and verification reports."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
import hashlib


class PasswordRequiredError(Exception):
    """Raised when a PDF is encrypted and requires a password from the user."""

    def __init__(self, file_name: str, reason: str = "Password required to open PDF") -> None:
        self.file_name = file_name
        self.reason = reason
        super().__init__(f"{file_name}: {reason}")


def make_account_label(bank_name: str, account_type: str, account_no: str, fallback_file: str = "") -> str:
    """Create a concise readable account label such as 'SBI Current (..0992)'."""
    bank_short = (
        (bank_name or "")
        .replace("South Indian Bank", "SIB")
        .replace("State Bank of India", "SBI")
        .replace("HDFC Bank", "HDFC")
        .replace("IDFC FIRST Bank", "IDFC")
        .replace("ICICI Bank", "ICICI")
        .replace("Federal Bank", "Federal")
        .replace("Axis Bank", "Axis")
        .replace("Kotak Mahindra Bank", "Kotak")
        .replace("Punjab National Bank", "PNB")
        .replace("Bank of Baroda", "BOB")
        .replace("Canara Bank", "Canara")
        .replace("Union Bank of India", "Union")
        .replace("IndusInd Bank", "IndusInd")
        .strip()
    )
    type_lbl = {
        "SAVINGS": "Savings",
        "CURRENT": "Current",
        "CC": "CC",
        "OD": "OD",
        "LOAN": "Loan",
    }.get((account_type or "").upper(), "")
    tail = f"(..{account_no[-4:]})" if account_no and len(account_no) >= 4 else (f"({account_no})" if account_no else "")
    parts = [p for p in (bank_short, type_lbl, tail) if p]
    return " ".join(parts) if parts else fallback_file


@dataclass
class StatementMetadata:
    """Header metadata extracted from a bank statement."""

    source_file: str
    file_path: str
    bank_name: str
    account_no: str
    account_holder: str
    ifsc: str
    home_branch: str
    period_from: str
    period_to: str
    page_count: int
    is_readonly: bool = False
    account_type: str = "UNKNOWN"
    account_label: str = ""
    branch_code: str = ""
    parser_used: str = ""
    is_ocr: bool = False

    def __post_init__(self) -> None:
        if not self.account_label:
            self.account_label = make_account_label(self.bank_name, self.account_type, self.account_no, self.source_file)


@dataclass
class RawTransaction:
    """A single uncleaned row extracted from a bank statement."""

    txn_id: str
    date: date
    particulars: str
    chq_no: str
    withdrawal: Decimal
    deposit: Decimal
    balance: Decimal | None
    balance_type: str
    page_no: int
    row_idx: int
    source_file: str
    bank_name: str = ""
    account_no: str = ""
    account_type: str = "UNKNOWN"
    account_label: str = ""
    assigned_category: str = ""
    assigned_party: str = ""
    category_locked: bool = False
    party_locked: bool = False

    @staticmethod
    def make_id(
        source_file: str,
        page_no: int,
        row_idx: int,
        txn_date: date,
        withdrawal: Decimal,
        deposit: Decimal,
        balance: Decimal | None,
        particulars: str,
    ) -> str:
        """Create a deterministic short SHA-1 identifier for a statement row."""
        bal_str = f"{balance:.2f}" if balance is not None else "NA"
        raw = (
            f"{source_file}|{page_no}|{row_idx}|{txn_date.isoformat()}|"
            f"{withdrawal:.2f}|{deposit:.2f}|{bal_str}|"
            f"{particulars[:40]}"
        )
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:14]


@dataclass
class PageCheck:
    """Verification check comparing parsed page sums against printed Page Total."""

    page_no: int
    computed_w: Decimal
    expected_w: Decimal | None
    computed_d: Decimal
    expected_d: Decimal | None
    closing_balance: Decimal | None
    expected_closing_balance: Decimal | None
    ok: bool
    note: str = ""


@dataclass
class ReconciliationReport:
    """Three-layer mathematical verification summary for a parsed statement."""

    source_file: str
    txn_count: int
    computed_withdrawals: Decimal
    expected_withdrawals: Decimal | None
    computed_deposits: Decimal
    expected_deposits: Decimal | None
    closing_balance: Decimal | None
    expected_closing_balance: Decimal | None
    page_checks: list[PageCheck] = field(default_factory=list)
    balance_errors: list[str] = field(default_factory=list)
    is_verified: bool = False
    verification_mode: str = "3-Layer (Row + Page + Grand Total)"
    brought_forward: Decimal | None = None
    expected_dr_count: int | None = None
    expected_cr_count: int | None = None


@dataclass
class ParsedStatement:
    """Complete parsed statement including metadata, rows, and verification report."""

    metadata: StatementMetadata
    transactions: list[RawTransaction]
    reconciliation: ReconciliationReport
