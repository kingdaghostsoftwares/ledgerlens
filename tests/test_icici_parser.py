"""Tests for ICICI Bank PDF parser, Cr/Dr signed balances, column-order flexibility, and cache auto-upgrade."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_mod
from parsers.federal_pdf import is_federal_pdf
from parsers.hdfc_idfc_pdf import is_hdfc_pdf, is_idfc_pdf
from parsers.icici_pdf import is_icici_pdf
from parsers.models import ParsedStatement, RawTransaction, ReconciliationReport, StatementMetadata
from parsers.ocr_engine import file_sha256
from parsers.router import parse_any_statement
from parsers.sbi_pdf import is_sbi_pdf
from parsers.sib_pdf import is_sib_pdf

UPLOADED_ICICI_PDF = (
    Path(__file__).resolve().parent / "fixtures" / "icici_current_anonymized.pdf"
)


def _build_icici_deposits_first_pdf(out_path: Path) -> Path:
    """Create a synthetic 6-column ICICI Savings PDF with Deposits BEFORE Withdrawals."""
    c = canvas.Canvas(str(out_path), pagesize=A4)
    w, h = A4  # 595 x 842

    c.setFont("Helvetica-Bold", 12)
    c.drawString(30, h - 45, "ICICI Bank")
    c.setFont("Helvetica", 9)
    c.drawString(30, h - 65, "Your Details")
    c.drawString(30, h - 78, "RIVERFRONT ENTERPRISES")
    c.drawString(30, h - 102, "Statement of Savings account number: 012305009988 in INR For the period 01-04-2025 To 30-04-2025")
    c.drawString(30, h - 116, "IFSC Code: ICIC0000123")

    # Vertical column borders: Date | Particulars | Chq.No. | Deposits | Withdrawals | Balance(INR)
    xs = [24.0, 82.0, 275.0, 325.0, 405.0, 485.0, 575.0]
    top_y = h - 140
    bot_y = h - 320
    c.rect(xs[0], bot_y, xs[-1] - xs[0], top_y - bot_y)
    for x in xs[1:-1]:
        c.line(x, bot_y, x, top_y)
    c.line(xs[0], top_y - 18, xs[-1], top_y - 18)

    c.setFont("Helvetica-Bold", 8)
    c.drawString(36, top_y - 12, "Date")
    c.drawString(140, top_y - 12, "Particulars")
    c.drawString(283, top_y - 12, "Chq.No.")
    c.drawString(348, top_y - 12, "Deposits")
    c.drawString(420, top_y - 12, "Withdrawals")
    c.drawString(500, top_y - 12, "Balance(INR)")

    c.setFont("Helvetica", 8)
    rows = [
        ("01-04-2025", "B/F", "", "", "", "10,000.00 Cr"),
        ("02-04-2025", "NEFT/CR/1001/ALPHA CORP", "", "25,000.00", "", "35,000.00 Cr"),
        ("05-04-2025", "RTGS/DR/2002/BETA TRADERS", "412", "", "40,000.00", "5,000.00 Dr"),
        ("10-04-2025", "IMPS/CR/3003/GAMMA STORES", "", "15,000.00", "", "10,000.00 Cr"),
    ]
    y = top_y - 32
    for dt_s, part, chq, dep_s, wd_s, bal_s in rows:
        c.drawString(28, y, dt_s)
        c.drawString(86, y, part)
        if chq:
            c.drawString(290, y, chq)
        if dep_s:
            c.drawRightString(400, y, dep_s)
        if wd_s:
            c.drawRightString(480, y, wd_s)
        c.drawRightString(570, y, bal_s)
        y -= 18

    # Page Total row inside bottom of table
    c.line(xs[0], y + 10, xs[-1], y + 10)
    c.setFont("Helvetica-Bold", 8)
    c.drawString(140, y - 4, "Page Total:")
    c.drawRightString(400, y - 4, "40,000.00")
    c.drawRightString(480, y - 4, "40,000.00")
    c.drawRightString(570, y - 4, "10,000.00 Cr")

    c.setFont("Helvetica", 7)
    c.drawString(30, 50, "This is a system-generated statement. It does not require any signature.")
    c.save()
    return out_path


def _build_other_bank_with_icici_narration(out_path: Path) -> Path:
    """Create a synthetic non-ICICI statement mentioning ICIC0001234/ICICI inside a narration row."""
    c = canvas.Canvas(str(out_path), pagesize=A4)
    w, h = A4
    c.setFont("Helvetica-Bold", 11)
    c.drawString(30, h - 45, "NORTHSTAR COOPERATIVE BANK")
    c.setFont("Helvetica", 8)
    c.drawString(30, h - 65, "Account Statement")
    c.drawString(30, h - 100, "Date   Particulars   Debit   Credit   Balance")
    c.drawString(30, h - 120, "01/04/2025   IMPS/ICIC0001234/ICICI VENDOR   1000.00   9000.00 Cr")
    c.save()
    return out_path


class TestIciciPdfParser(unittest.TestCase):
    """Test suite for ICICI Bank PDF detection, parsing, signed balances, and cache upgrade."""

    def test_uploaded_anonymized_icici_pdf(self) -> None:
        self.assertTrue(UPLOADED_ICICI_PDF.exists(), f"Missing uploaded sample: {UPLOADED_ICICI_PDF}")
        self.assertTrue(is_icici_pdf(UPLOADED_ICICI_PDF))
        self.assertFalse(is_hdfc_pdf(UPLOADED_ICICI_PDF))
        self.assertFalse(is_idfc_pdf(UPLOADED_ICICI_PDF))
        self.assertFalse(is_federal_pdf(UPLOADED_ICICI_PDF))
        self.assertFalse(is_sbi_pdf(UPLOADED_ICICI_PDF))
        self.assertFalse(is_sib_pdf(UPLOADED_ICICI_PDF))

        parsed, _ = parse_any_statement(UPLOADED_ICICI_PDF)
        m = parsed.metadata
        r = parsed.reconciliation

        self.assertEqual(m.parser_used, "icici_pdf")
        self.assertEqual(m.bank_name, "ICICI Bank")
        self.assertEqual(m.account_no, "999999999999")
        self.assertEqual(m.account_type, "CURRENT")
        self.assertEqual(m.ifsc, "ICIC0XXXXXX")
        self.assertEqual(m.period_from, "19-03-2026")
        self.assertEqual(m.period_to, "03-12-2026")

        self.assertEqual(r.txn_count, 54)
        self.assertEqual(r.brought_forward, Decimal("1064750.97"))
        self.assertEqual(r.computed_withdrawals, Decimal("72139028.13"))
        self.assertEqual(r.expected_withdrawals, Decimal("72139028.13"))
        self.assertEqual(r.computed_deposits, Decimal("57532179.03"))
        self.assertEqual(r.expected_deposits, Decimal("57532179.03"))
        self.assertEqual(r.closing_balance, Decimal("-13542098.13"))
        self.assertEqual(r.expected_closing_balance, Decimal("-13542098.13"))
        self.assertEqual(r.balance_errors, [])
        self.assertTrue(r.is_verified)

        # Spot-check Cr -> Dr -> 0.00 -> Dr -> Cr -> Dr transitions and Chq.No. handling
        by_idx = {t.row_idx: t for t in parsed.transactions}
        # Row 3: Cr -> Dr crossing on 29-05-2026 (withdrawal 143,400.00 -> -92,289.03 Dr)
        self.assertEqual(by_idx[3].date, date(2026, 5, 29))
        self.assertEqual(by_idx[3].withdrawal, Decimal("143400.00"))
        self.assertEqual(by_idx[3].deposit, Decimal("0.00"))
        self.assertEqual(by_idx[3].balance, Decimal("-92289.03"))
        self.assertEqual(by_idx[3].balance_type, "Dr")

        # Row 6 & 7: 07-06-2026 Dr -> 0.00 (deposit) -> -118,101.03 Dr (withdrawal)
        self.assertEqual(by_idx[6].date, date(2026, 6, 7))
        self.assertEqual(by_idx[6].deposit, Decimal("118101.03"))
        self.assertEqual(by_idx[6].withdrawal, Decimal("0.00"))
        self.assertEqual(by_idx[6].balance, Decimal("0.00"))

        self.assertEqual(by_idx[7].date, date(2026, 6, 7))
        self.assertEqual(by_idx[7].withdrawal, Decimal("118101.03"))
        self.assertEqual(by_idx[7].deposit, Decimal("0.00"))
        self.assertEqual(by_idx[7].balance, Decimal("-118101.03"))
        self.assertEqual(by_idx[7].balance_type, "Dr")

        # Row 20: 18-06-2026 trailing '/' stays in particulars, chq_no stays empty
        self.assertEqual(by_idx[20].date, date(2026, 6, 18))
        self.assertEqual(by_idx[20].chq_no, "")
        self.assertIn("SBIN0XXXXXX/", by_idx[20].particulars)

        # Row 32 & 33: 29-09-2026 Dr -> +3,13,11,237.27 Cr -> -1,36,88,762.73 Dr with chq_no '290'
        self.assertEqual(by_idx[32].date, date(2026, 9, 29))
        self.assertEqual(by_idx[32].deposit, Decimal("45000000.00"))
        self.assertEqual(by_idx[32].balance, Decimal("31311237.27"))
        self.assertEqual(by_idx[32].balance_type, "Cr")

        self.assertEqual(by_idx[33].date, date(2026, 9, 29))
        self.assertEqual(by_idx[33].chq_no, "290")
        self.assertEqual(by_idx[33].withdrawal, Decimal("45000000.00"))
        self.assertEqual(by_idx[33].balance, Decimal("-13688762.73"))
        self.assertEqual(by_idx[33].balance_type, "Dr")

    def test_synthetic_icici_deposits_before_withdrawals_layout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdf_path = _build_icici_deposits_first_pdf(Path(td) / "icici_dep_first.pdf")
            self.assertTrue(is_icici_pdf(pdf_path))
            parsed, _ = parse_any_statement(pdf_path)

            self.assertEqual(parsed.metadata.parser_used, "icici_pdf")
            self.assertEqual(parsed.metadata.account_no, "012305009988")
            self.assertEqual(parsed.metadata.account_type, "SAVINGS")
            self.assertEqual(parsed.metadata.ifsc, "ICIC0000123")
            self.assertEqual(parsed.reconciliation.txn_count, 3)
            self.assertEqual(parsed.reconciliation.brought_forward, Decimal("10000.00"))
            self.assertEqual(parsed.reconciliation.computed_deposits, Decimal("40000.00"))
            self.assertEqual(parsed.reconciliation.computed_withdrawals, Decimal("40000.00"))
            self.assertEqual(parsed.reconciliation.closing_balance, Decimal("10000.00"))
            self.assertEqual(parsed.reconciliation.balance_errors, [])
            self.assertTrue(parsed.reconciliation.is_verified)

            t0, t1, t2 = parsed.transactions
            self.assertEqual(t0.deposit, Decimal("25000.00"))
            self.assertEqual(t0.withdrawal, Decimal("0.00"))
            self.assertEqual(t1.withdrawal, Decimal("40000.00"))
            self.assertEqual(t1.chq_no, "412")
            self.assertEqual(t1.balance, Decimal("-5000.00"))
            self.assertEqual(t2.deposit, Decimal("15000.00"))
            self.assertEqual(t2.balance, Decimal("10000.00"))

    def test_icici_detection_no_false_positive_on_other_bank_narration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdf_path = _build_other_bank_with_icici_narration(Path(td) / "other_bank.pdf")
            self.assertFalse(is_icici_pdf(pdf_path))

    def test_sqlite_cache_auto_upgrades_stale_generic_pdf_icici(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            ws = app_mod.create_workspace(data_dir=data_dir, clean_start=True)
            prof = ws.cm.create_client(name="ICICI Cache Upgrade", default_home_branch="SHILLONG")
            ws.load_active_client()
            _, uploads_dir, _, _ = ws.cm.get_client_paths(prof["id"])

            pdf_path = _build_icici_deposits_first_pdf(uploads_dir / "icici_stmt.pdf")
            st = pdf_path.stat()
            stale_meta = StatementMetadata(
                source_file=pdf_path.name,
                file_path=str(pdf_path),
                bank_name="ICICI Bank",
                account_no="",
                account_holder="",
                ifsc="ICIC0000123",
                home_branch="SHILLONG",
                period_from="01-04-2025",
                period_to="10-04-2025",
                page_count=1,
                is_readonly=False,
                account_type="SAVINGS",
                account_label="ICICI Bank SAVINGS",
                parser_used="generic_pdf",
                is_ocr=False,
            )
            stale_tx = RawTransaction(
                txn_id="stale1",
                date=date(2025, 4, 2),
                particulars="STALE GENERIC ROW",
                chq_no="",
                withdrawal=Decimal("25000.00"),
                deposit=Decimal("0.00"),
                balance=Decimal("35000.00"),
                balance_type="Cr",
                page_no=1,
                row_idx=1,
                source_file=pdf_path.name,
                bank_name="ICICI Bank",
                account_no="",
                account_type="SAVINGS",
                account_label="ICICI Bank SAVINGS",
            )
            stale_rep = ReconciliationReport(
                source_file=pdf_path.name,
                txn_count=1,
                computed_withdrawals=Decimal("25000.00"),
                expected_withdrawals=None,
                computed_deposits=Decimal("0.00"),
                expected_deposits=None,
                closing_balance=Decimal("35000.00"),
                expected_closing_balance=None,
                balance_errors=[],
                is_verified=False,
                verification_mode="Universal PDF + Running Balance",
            )
            ws.store.upsert_statement(
                ParsedStatement(metadata=stale_meta, transactions=[stale_tx], reconciliation=stale_rep),
                file_sha256(pdf_path),
                st.st_size,
                st.st_mtime_ns,
                "",
            )

            ws.reload_statements()
            self.assertEqual(len(ws.statements), 1)
            upgraded = ws.statements[0]
            self.assertEqual(upgraded.metadata.parser_used, "icici_pdf")
            self.assertEqual(upgraded.reconciliation.txn_count, 3)
            self.assertTrue(upgraded.reconciliation.is_verified)

    def test_multipage_icici_remains_verified_after_workspace_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=Path(td) / "data", clean_start=True)
            prof = ws.cm.create_client(name="ICICI Workspace Verify", default_home_branch="SHILLONG")
            ws.load_active_client()
            _, uploads_dir, _, _ = ws.cm.get_client_paths(prof["id"])
            shutil.copy2(UPLOADED_ICICI_PDF, uploads_dir / "icici_multi.pdf")

            ws.reload_statements()
            eff_stmts = ws.get_effective_statements()
            self.assertEqual(len(eff_stmts), 1)
            rep = eff_stmts[0].reconciliation
            self.assertEqual(rep.txn_count, 54)
            self.assertEqual(rep.balance_errors, [])
            self.assertTrue(all(pc.ok for pc in rep.page_checks), f"Failed page_checks: {rep.page_checks}")
            self.assertTrue(rep.is_verified)


if __name__ == "__main__":
    unittest.main()
