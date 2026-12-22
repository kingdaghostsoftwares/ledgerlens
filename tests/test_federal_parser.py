"""Tests for Federal Bank PDF parser, cross-bank detector hardening, classifier rules, and 0-txn cache heal."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import unittest

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_workspace
from cleaner.classifier import classify_transaction
from parsers.federal_pdf import is_federal_pdf, parse_federal_pdf
from parsers.hdfc_idfc_pdf import is_hdfc_pdf, is_idfc_pdf
from parsers.models import ParsedStatement, RawTransaction, ReconciliationReport, StatementMetadata
from parsers.router import parse_any_statement
from parsers.sbi_pdf import is_sbi_pdf
from parsers.sib_pdf import is_sib_pdf
from workspace.client_manager import ClientManager
from workspace.store import WorkspaceStore

UPLOADED_FEDERAL_PDF = (
    Path(__file__).resolve().parent / "fixtures" / "federal_sa_anonymized.pdf"
)
DATA_DIR = Path(__file__).resolve().parents[1] / "data"


def _build_federal_pdf(
    out_path: Path,
    *,
    acct_holder: str = "ALPHA TRADERS",
    branch_name: str = "SHILLONG",
    branch_id: str = "1234",
    acct_no: str = "12345678901234",
    acct_type: str = "Savings Account",
    ifsc: str = "FDRL0001234",
    period_str: str = "01-04-2025 to 31-03-2026",
    opening_bal: tuple[str, str] = ("0.00", "CR"),
    rows_pages: list[list[list[str]]],
    grand_total: tuple[str, str] | None = None,
) -> Path:
    """Create a Federal Bank-formatted multi-page PDF using reportlab."""
    styles = getSampleStyleSheet()
    normal = styles["Normal"]
    normal.fontSize = 8
    normal.leading = 10

    def _on_page(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.drawRightString(560, 28, f"Page {doc.page}")
        canvas.drawString(28, 16, f"THE FEDERAL BANK LTD. BRANCH:{branch_name}, INDIA, PH:0484-1234567")
        canvas.restoreState()

    doc = SimpleDocTemplate(
        str(out_path),
        pagesize=A4,
        leftMargin=24,
        rightMargin=24,
        topMargin=24,
        bottomMargin=44,
    )

    hdr_data = [
        [f"Name : {acct_holder}", f"Branch Name : {branch_name}"],
        [f"Address : MG ROAD, {branch_name}", f"Branch Sol ID : {branch_id}"],
        [f"Type Of Account : {acct_type}", f"Account Number : {acct_no}"],
        [f"IFSC : {ifsc}", "Currency : INR"],
    ]
    hdr_tbl = Table(hdr_data, colWidths=[270, 270])
    hdr_tbl.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))

    col_headers = [
        "Date",
        "Value Date",
        "Particulars",
        "Tran Type",
        "Tran Id",
        "Cheque\nDetails",
        "Withdrawals",
        "Deposits",
        "Balance",
        "Balance\nType\n(Cr/Dr)",
    ]
    col_widths = [48, 48, 152, 34, 46, 36, 52, 52, 54, 25]

    story = [
        hdr_tbl,
        Spacer(1, 6),
        Paragraph(f"<b>Statement of Account for the period {period_str}</b>", normal),
        Spacer(1, 6),
    ]

    for p_idx, page_rows in enumerate(rows_pages):
        tbl_rows = [col_headers]
        if p_idx == 0:
            tbl_rows.append(["", "", "Opening Balance", "", "", "", "", "", opening_bal[0], opening_bal[1]])
        for r in page_rows:
            tbl_rows.append(r)
        if p_idx == len(rows_pages) - 1 and grand_total is not None:
            tbl_rows.append(["", "", "GRAND TOTAL", "", "", "", grand_total[0], grand_total[1], "", ""])

        tbl = Table(tbl_rows, colWidths=col_widths, repeatRows=1)
        tbl.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                    ("FONTSIZE", (0, 0), (-1, -1), 7),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ]
            )
        )
        story.append(tbl)
        if p_idx < len(rows_pages) - 1:
            story.append(PageBreak())

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return out_path


def _build_synthetic_sib_pdf(out_path: Path) -> Path:
    """Create a minimal SIB-header PDF mentioning SIBL0000578 in the header."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(out_path), pagesize=A4)
    w, h = A4
    c.setFont("Helvetica", 9)
    c.drawString(30, h - 40, "SOUTH INDIAN BANK")
    c.drawString(320, h - 40, "IFSC: SIBL0000578")
    c.drawString(30, h - 60, "A/C NO : 0578073000000503")
    c.drawString(30, h - 80, "STATEMENT OF ACCOUNT FOR THE PERIOD FROM 01-04-2024 TO 31-03-2025")
    c.drawString(30, h - 120, "DATE        PARTICULARS                     WITHDRAWALS      DEPOSITS      BALANCE")
    c.drawString(30, 40, "Page Total : 0.00 0.00 0.00Cr")
    c.save()
    return out_path


class TestFederalBankParser(unittest.TestCase):
    def test_uploaded_anonymized_federal_pdf(self):
        if not UPLOADED_FEDERAL_PDF.exists():
            self.skipTest("Uploaded Federal Bank sample PDF not present")

        self.assertTrue(is_federal_pdf(UPLOADED_FEDERAL_PDF))
        self.assertFalse(is_sib_pdf(UPLOADED_FEDERAL_PDF))
        self.assertFalse(is_sbi_pdf(UPLOADED_FEDERAL_PDF))
        self.assertFalse(is_hdfc_pdf(UPLOADED_FEDERAL_PDF))
        self.assertFalse(is_idfc_pdf(UPLOADED_FEDERAL_PDF))

        parsed, _ = parse_any_statement(UPLOADED_FEDERAL_PDF)
        meta = parsed.metadata
        rep = parsed.reconciliation

        self.assertEqual(meta.parser_used, "federal_pdf")
        self.assertEqual(meta.bank_name, "Federal Bank")
        self.assertEqual(meta.account_type, "SAVINGS")
        self.assertEqual(meta.account_no, "99999999999999")
        self.assertEqual(meta.ifsc, "FDRL0XXXXXX")
        self.assertEqual(meta.home_branch, "W003")
        self.assertEqual(meta.branch_code, "9999")
        self.assertEqual(meta.period_from, "12-04-2022")
        self.assertEqual(meta.period_to, "22-11-2026")

        self.assertTrue(rep.is_verified, f"Balance errors: {rep.balance_errors}")
        self.assertEqual(rep.balance_errors, [])
        self.assertEqual(rep.txn_count, 39)
        self.assertEqual(rep.computed_deposits, Decimal("186744831.00"))
        self.assertEqual(rep.expected_deposits, Decimal("186744831.00"))
        self.assertEqual(rep.computed_withdrawals, Decimal("186500262.00"))
        self.assertIsNone(rep.expected_withdrawals)
        self.assertEqual(rep.closing_balance, Decimal("244569.00"))
        self.assertEqual(rep.brought_forward, Decimal("0.00"))

    def test_synthetic_savings_with_other_bank_ifscs_in_narrations(self):
        with tempfile.TemporaryDirectory() as td:
            pdf_path = _build_federal_pdf(
                Path(td) / "fed_savings.pdf",
                rows_pages=[
                    [
                        ["05-04-2025", "05-04-2025", "FT IMPS/IFO/123456789012/SIBL0000578/\nRAVI TRADERS", "IMPS", "T1001", "", "", "50000.00", "50000.00", "CR"],
                        ["06-04-2025", "06-04-2025", "RTGS/HDFC BANK/HDFC0001234/SUPPLIER A", "RTGS", "T1002", "881122", "12500.00", "", "37500.00", "CR"],
                        ["07-04-2025", "07-04-2025", "NEFT/SBIN0001234/IDFC FIRST/VENDOR B", "NEFT", "T1003", "", "2500.00", "", "35000.00", "CR"],
                    ]
                ],
                grand_total=("15000.00", "50000.00"),
            )

            self.assertTrue(is_federal_pdf(pdf_path))
            self.assertFalse(is_sib_pdf(pdf_path))
            self.assertFalse(is_sbi_pdf(pdf_path))
            self.assertFalse(is_hdfc_pdf(pdf_path))
            self.assertFalse(is_idfc_pdf(pdf_path))

            parsed, _ = parse_any_statement(pdf_path)
            self.assertEqual(parsed.metadata.parser_used, "federal_pdf")
            self.assertEqual(parsed.metadata.account_type, "SAVINGS")
            self.assertEqual(parsed.metadata.account_label, "Federal Savings (..1234)")
            self.assertTrue(parsed.reconciliation.is_verified, parsed.reconciliation.balance_errors)
            self.assertEqual(parsed.reconciliation.txn_count, 3)
            self.assertEqual(parsed.reconciliation.expected_withdrawals, Decimal("15000.00"))
            self.assertEqual(parsed.reconciliation.expected_deposits, Decimal("50000.00"))
            self.assertEqual(parsed.reconciliation.closing_balance, Decimal("35000.00"))

    def test_synthetic_od_multipage_dr_and_cr_crossing_zero(self):
        with tempfile.TemporaryDirectory() as td:
            pdf_path = _build_federal_pdf(
                Path(td) / "fed_od.pdf",
                acct_type="Overdraft Account",
                acct_no="99887766554433",
                opening_bal=("50000.00", "DR"),
                rows_pages=[
                    [
                        ["01-04-2025", "01-04-2025", "TFR: CLIENT PAYMENT", "XFER", "T01", "", "", "20000.00", "30000.00", "DR"],
                        ["02-04-2025", "02-04-2025", "POS/112233445566/FUEL STATION/10:15", "POS", "T02", "", "5000.00", "", "35000.00", "DR"],
                    ],
                    [
                        ["03-04-2025", "03-04-2025", "MB IMPS/P2A/998877665544/SIBL0000578/APEX CORP", "IMPS", "T03", "", "", "55000.00", "20000.00", "CR"],
                        ["04-04-2025", "04-04-2025", "INT:01-04-2025 to 04-04-2025[998877]", "INT", "T04", "", "500.00", "", "19500.00", "CR"],
                    ],
                ],
                grand_total=("5500.00", "75000.00"),
            )

            parsed, _ = parse_any_statement(pdf_path)
            self.assertEqual(parsed.metadata.parser_used, "federal_pdf")
            self.assertEqual(parsed.metadata.account_type, "OD")
            self.assertEqual(parsed.metadata.account_label, "Federal OD (..4433)")
            self.assertTrue(parsed.reconciliation.is_verified, parsed.reconciliation.balance_errors)
            self.assertEqual(parsed.reconciliation.brought_forward, Decimal("-50000.00"))
            self.assertEqual(parsed.transactions[0].balance, Decimal("-30000.00"))
            self.assertEqual(parsed.transactions[1].balance, Decimal("-35000.00"))
            self.assertEqual(parsed.transactions[2].balance, Decimal("20000.00"))
            self.assertEqual(parsed.transactions[3].balance, Decimal("19500.00"))

    def test_federal_narration_classification(self):
        def _mk(part: str, w: str = "0.00", d: str = "0.00") -> RawTransaction:
            return RawTransaction(
                txn_id="f1",
                date=date(2025, 5, 10),
                particulars=part,
                chq_no="",
                withdrawal=Decimal(w),
                deposit=Decimal(d),
                balance=Decimal("1000.00"),
                balance_type="Cr",
                page_no=1,
                row_idx=1,
                source_file="fed.pdf",
                bank_name="Federal Bank",
                account_no="1234567890",
                account_type="SAVINGS",
            )

        ft_imps = classify_transaction(_mk("FT IMPS/IFO/999999999999/GLOBAL TRADERS/INV 10", d="30000.00"))
        self.assertEqual(ft_imps.channel, "IMPS")
        self.assertEqual(ft_imps.reference_no, "999999999999")
        self.assertEqual(ft_imps.raw_party, "GLOBAL TRADERS")

        mb_imps = classify_transaction(_mk("MB IMPS/P2A/888888888888/SIBL0000578/ANITA SHARMA", w="5000.00"))
        self.assertEqual(mb_imps.channel, "IMPS")
        self.assertEqual(mb_imps.reference_no, "888888888888")
        self.assertEqual(mb_imps.raw_party, "ANITA SHARMA")
        self.assertEqual(mb_imps.entity_group, "THIRD_PARTY")

        mb_self = classify_transaction(
            _mk("MB IMPS/P2A/888888888888/SIBL0000578/JOHN DOE", w="5000.00"),
            account_holder="JOHN DOE",
        )
        self.assertEqual(mb_self.entity_group, "SELF_OWN")

        pos = classify_transaction(_mk("POS/112233445566/CAFE COFFEE DAY\\SHILLONG/20:51", w="450.00"))
        self.assertEqual(pos.channel, "POS/CARD")
        self.assertEqual(pos.entity_group, "ATM_POS")
        self.assertEqual(pos.reference_no, "112233445566")
        self.assertEqual(pos.raw_party, "CAFE COFFEE DAY")

        int_cr = classify_transaction(_mk("INT:16-03-2025 to 28-06-2025[123456]", d="858.00"))
        self.assertEqual(int_cr.channel, "INTEREST")
        self.assertEqual(int_cr.entity_group, "INTEREST_INCOME")
        self.assertEqual(int_cr.raw_party, "BANK INTEREST CREDIT")

        int_dr = classify_transaction(_mk("INT:16-03-2025 to 28-06-2025[123456]", w="858.00"))
        self.assertEqual(int_dr.channel, "INTEREST")
        self.assertEqual(int_dr.entity_group, "BANK_CHARGES")

        amc = classify_transaction(_mk("1234/DEBIT CARD AMC/999999/GST", w="1062.00"))
        self.assertEqual(amc.channel, "BANK CHARGES")
        self.assertEqual(amc.entity_group, "BANK_CHARGES")

        tfr = classify_transaction(_mk("TFR: NEFT INWARD CLEARANCE", d="10000.00"))
        self.assertEqual(tfr.channel, "BANK TRANSFER")
        self.assertEqual(tfr.raw_party, "NEFT INWARD CLEARANCE")

    def test_cross_bank_regression_and_synthetic_sib(self):
        # 1. Existing SBI samples still detect and parse as SBI
        james_uploads = DATA_DIR / "clients" / "james" / "uploads"
        for fn in ("statement-44853864203 (4).pdf", "statement-44934692731.pdf"):
            p = james_uploads / fn
            if p.exists():
                self.assertTrue(is_sbi_pdf(p), f"{fn} should be detected as SBI")
                self.assertFalse(is_federal_pdf(p))
                self.assertFalse(is_sib_pdf(p))
                parsed, _ = parse_any_statement(p)
                self.assertIn("sbi_pdf", parsed.metadata.parser_used)
                self.assertTrue(parsed.reconciliation.is_verified)

        # 2. ICICI sample with SBIN0/HDFC0 inside rows must NOT hijack to other bank detectors
        icici_sample = DATA_DIR / "clients" / "test" / "uploads" / "Statement_DEC2026_792739589_ANONYMIZED.pdf"
        if icici_sample.exists():
            self.assertFalse(is_sib_pdf(icici_sample))
            self.assertFalse(is_sbi_pdf(icici_sample))
            self.assertFalse(is_hdfc_pdf(icici_sample))
            self.assertFalse(is_idfc_pdf(icici_sample))
            self.assertFalse(is_federal_pdf(icici_sample))

        # 3. Synthetic SIB PDF with SIBL0000578 in header triggers is_sib_pdf and NOT is_federal_pdf
        with tempfile.TemporaryDirectory() as td:
            sib_pdf = _build_synthetic_sib_pdf(Path(td) / "sib_hdr.pdf")
            self.assertTrue(is_sib_pdf(sib_pdf))
            self.assertFalse(is_federal_pdf(sib_pdf))

    def test_sqlite_zero_txn_cache_auto_heal_on_reload(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cm = ClientManager(td_path)
            prof = cm.create_client("Federal Client", default_home_branch="SHILLONG")
            cid = prof["id"]
            cm.set_active_client(cid)
            _, uploads_dir, _, _ = cm.get_client_paths(cid)

            pdf_path = _build_federal_pdf(
                uploads_dir / "fed_cached.pdf",
                rows_pages=[
                    [
                        ["01-04-2025", "01-04-2025", "TFR: INITIAL DEPOSIT", "XFER", "T01", "", "", "10000.00", "10000.00", "CR"],
                        ["02-04-2025", "02-04-2025", "FT IMPS/IFO/111122223333/ACME LTD/PAY", "IMPS", "T02", "", "2500.00", "", "7500.00", "CR"],
                    ]
                ],
                grand_total=("2500.00", "10000.00"),
            )
            st = pdf_path.stat()

            # Seed stale 0-transaction SIB parse in workspace.db matching size & mtime
            store = WorkspaceStore(cm.get_client_db_path(cid))
            stale_meta = StatementMetadata(
                source_file=pdf_path.name,
                file_path=str(pdf_path),
                bank_name="South Indian Bank",
                account_no="",
                account_holder="",
                ifsc="",
                home_branch="SHILLONG",
                period_from="",
                period_to="",
                page_count=1,
                is_readonly=False,
                account_type="UNKNOWN",
                parser_used="sib_pdf",
            )
            stale_rep = ReconciliationReport(
                source_file=pdf_path.name,
                txn_count=0,
                computed_withdrawals=Decimal("0.00"),
                expected_withdrawals=None,
                computed_deposits=Decimal("0.00"),
                expected_deposits=None,
                closing_balance=None,
                expected_closing_balance=None,
                is_verified=False,
            )
            store.upsert_statement(
                ParsedStatement(metadata=stale_meta, transactions=[], reconciliation=stale_rep),
                "dummysha",
                st.st_size,
                st.st_mtime_ns,
                "",
            )

            ws = create_workspace(data_dir=td_path, clean_start=True)
            self.assertEqual(len(ws.statements), 1)
            reloaded = ws.statements[0]
            self.assertEqual(reloaded.metadata.parser_used, "federal_pdf")
            self.assertEqual(reloaded.metadata.bank_name, "Federal Bank")
            self.assertEqual(reloaded.reconciliation.txn_count, 2)
            self.assertTrue(reloaded.reconciliation.is_verified)


if __name__ == "__main__":
    unittest.main()
