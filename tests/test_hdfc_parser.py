"""Tests for HDFC Bank PDF parser (single-box multi-line column format, row-bordered tables, cross-page wraps, and 3-layer summary verification)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.platypus import SimpleDocTemplate, Spacer, Table, TableStyle

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cleaner.classifier import classify_transaction
from parsers.federal_pdf import is_federal_pdf
from parsers.hdfc_idfc_pdf import is_hdfc_pdf, is_idfc_pdf
from parsers.router import parse_any_statement
from parsers.sbi_pdf import is_sbi_pdf
from parsers.sib_pdf import is_sib_pdf

UPLOADED_HDFC_PDF = (
    Path(__file__).resolve().parent / "fixtures" / "hdfc_current_anonymized.pdf"
)


def _build_hdfc_single_box_pdf(out_path: Path) -> Path:
    """Create a synthetic 2-page HDFC Bank PDF with vertical column lines only (no horizontal row lines)."""
    c = canvas.Canvas(str(out_path), pagesize=(638, 842))

    def _draw_header(page_no: int) -> None:
        c.setFont("Helvetica-Bold", 11)
        c.drawString(34, 800, "HDFC BANK")
        c.setFont("Helvetica", 8)
        c.drawString(292, 820, f"Page No .: {page_no}")
        c.drawString(34, 750, "M/S ALPHA TRADERS")
        c.drawString(34, 738, "MG ROAD, SHILLONG")
        c.drawString(369, 785, "Branch : SHILLONG MAIN")
        c.drawString(340, 735, "Account No : 50200012345678")
        c.drawString(340, 720, "RTGS/NEFT IFSC : HDFC0000123 MICR : 793240002")
        c.drawString(340, 706, "Account Type : CURRENT ACCOUNT")
        c.drawString(34, 625, "From : 01/04/2025   To : 31/03/2026")
        c.drawString(340, 625, "Statement of account")

    def _draw_box_grid(top_y: float, bot_y: float, with_header: bool) -> None:
        xs = [28.0, 68.0, 255.0, 357.0, 397.0, 475.0, 553.0, 631.0]
        c.rect(xs[0], bot_y, xs[-1] - xs[0], top_y - bot_y)
        for x in xs[1:-1]:
            c.line(x, bot_y, x, top_y)
        if with_header:
            c.line(xs[0], top_y - 16, xs[-1], top_y - 16)
            c.setFont("Helvetica-Bold", 7.5)
            c.drawString(36, top_y - 12, "Date")
            c.drawString(140, top_y - 12, "Narration")
            c.drawString(282, top_y - 12, "Chq./Ref.No.")
            c.drawString(361, top_y - 12, "Value Dt")
            c.drawString(405, top_y - 12, "Withdrawal Amt.")
            c.drawString(483, top_y - 12, "Deposit Amt.")
            c.drawString(562, top_y - 12, "Closing Balance")

    # Page 1
    _draw_header(1)
    _draw_box_grid(612, 80, True)
    c.setFont("Helvetica", 7.5)
    # Row 1
    c.drawString(34, 582, "01/04/25")
    c.drawString(72, 582, "NEFT CR-SBIN0001234-CLIENT ONE")
    c.drawString(288, 582, "000012345678")
    c.drawString(362, 582, "01/04/25")
    c.drawRightString(548, 582, "100,000.00")
    c.drawRightString(626, 582, "100,000.00")
    # Row 2 (wraps to page 2!)
    c.drawString(34, 560, "05/04/25")
    c.drawString(72, 560, "RTGS DR-SIBL0000578-SUPPLIER A")
    c.drawString(288, 560, "998877665544")
    c.drawString(362, 560, "05/04/25")
    c.drawRightString(470, 560, "150,000.00")
    c.drawRightString(626, 560, "-50,000.00")
    c.showPage()

    # Page 2 (no repeated header, continuation line at top, plus row 3 & STATEMENT SUMMARY)
    _draw_header(2)
    _draw_box_grid(612, 95, False)
    c.setFont("Helvetica", 7.5)
    c.drawString(72, 598, "PRIVATE LIMITED")  # continuation of page 1 row 2
    # Row 3
    c.drawString(34, 575, "10/04/25")
    c.drawString(72, 575, "CASH DEPOSIT-SHILLONG")
    c.drawString(288, 575, "1122334455")
    c.drawString(362, 575, "10/04/25")
    c.drawRightString(548, 575, "75,000.00")
    c.drawRightString(626, 575, "25,000.00")

    # STATEMENT SUMMARY inside bottom of page 2
    c.setFont("Helvetica-Bold", 8)
    c.drawString(68, 130, "STATEMENT SUMMARY :-")
    c.setFont("Helvetica", 7.5)
    c.drawString(132, 118, "Opening Balance")
    c.drawString(290, 118, "Dr Count")
    c.drawString(361, 118, "Cr Count")
    c.drawString(425, 118, "Debits")
    c.drawString(501, 118, "Credits")
    c.drawString(572, 118, "Closing Bal")
    c.drawString(154, 106, "0.00")
    c.drawString(302, 106, "1")
    c.drawString(373, 106, "2")
    c.drawString(410, 106, "150,000.00")
    c.drawString(490, 106, "175,000.00")
    c.drawString(565, 106, "25,000.00")
    c.showPage()
    c.save()
    return out_path


def _build_hdfc_row_bordered_pdf(out_path: Path) -> Path:
    """Create a synthetic row-bordered HDFC table PDF."""
    doc = SimpleDocTemplate(str(out_path), pagesize=A4, leftMargin=24, rightMargin=24, topMargin=24, bottomMargin=24)
    hdr = Table(
        [
            ["HDFC BANK LTD", "Branch : LAITUMKHRAH"],
            ["IFSC : HDFC0000999", "Account No : 50100088776655"],
            ["Account Type : SAVINGS ACCOUNT", ""],
        ],
        colWidths=[260, 260],
    )
    tbl = Table(
        [
            ["Date", "Narration", "Chq./Ref.No.", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"],
            ["01/04/25", "UPI/CR/111/ALPHA", "111", "", "10,000.00", "10,000.00"],
            ["02/04/25", "IMPS/DR/222/BETA", "222", "2,500.00", "", "7,500.00"],
        ],
        colWidths=[55, 185, 60, 75, 75, 80],
    )
    tbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.grey), ("FONTSIZE", (0, 0), (-1, -1), 8)]))
    doc.build([hdr, Spacer(1, 10), tbl])
    return out_path


class TestHdfcPdfParser(unittest.TestCase):
    def test_uploaded_anonymized_hdfc_pdf(self):
        if not UPLOADED_HDFC_PDF.exists():
            self.skipTest("Uploaded HDFC PDF not present")

        self.assertTrue(is_hdfc_pdf(UPLOADED_HDFC_PDF))
        self.assertFalse(is_sib_pdf(UPLOADED_HDFC_PDF))
        self.assertFalse(is_sbi_pdf(UPLOADED_HDFC_PDF))
        self.assertFalse(is_federal_pdf(UPLOADED_HDFC_PDF))
        self.assertFalse(is_idfc_pdf(UPLOADED_HDFC_PDF))

        parsed, _ = parse_any_statement(UPLOADED_HDFC_PDF)
        meta = parsed.metadata
        rep = parsed.reconciliation

        self.assertEqual(meta.parser_used, "hdfc_pdf")
        self.assertEqual(meta.bank_name, "HDFC Bank")
        self.assertEqual(meta.account_no, "99999999999999")
        self.assertEqual(meta.ifsc, "HDFC0XXXXXX")
        self.assertEqual(meta.period_from, "19-03-2023")
        self.assertEqual(meta.period_to, "18-03-2024")

        self.assertTrue(rep.is_verified, f"Balance errors: {rep.balance_errors}")
        self.assertEqual(rep.txn_count, 157)
        self.assertEqual(rep.computed_withdrawals, Decimal("481421452.80"))
        self.assertEqual(rep.expected_withdrawals, Decimal("481421452.80"))
        self.assertEqual(rep.computed_deposits, Decimal("601567263.06"))
        self.assertEqual(rep.expected_deposits, Decimal("601567263.06"))
        self.assertEqual(rep.closing_balance, Decimal("120145810.26"))
        self.assertEqual(rep.expected_closing_balance, Decimal("120145810.26"))
        self.assertEqual(rep.brought_forward, Decimal("0.00"))

        # Verify page 6 -> page 7 wrapped CASH DEPOSIT narration was stitched cleanly
        p6_last = [t for t in parsed.transactions if t.page_no == 6][-1]
        self.assertIn("CASH DEPOSIT", p6_last.particulars.upper())
        self.assertEqual(classify_transaction(p6_last).channel, "CASH DEPOSIT")

    def test_synthetic_hdfc_single_box_multiline_with_cross_page_wrap_and_summary(self):
        with tempfile.TemporaryDirectory() as td:
            pdf_path = _build_hdfc_single_box_pdf(Path(td) / "hdfc_single_box.pdf")
            self.assertTrue(is_hdfc_pdf(pdf_path))
            self.assertFalse(is_sib_pdf(pdf_path))
            self.assertFalse(is_sbi_pdf(pdf_path))

            parsed, _ = parse_any_statement(pdf_path)
            self.assertEqual(parsed.metadata.parser_used, "hdfc_pdf")
            self.assertEqual(parsed.metadata.account_no, "50200012345678")
            self.assertEqual(parsed.metadata.account_type, "CURRENT")
            self.assertEqual(parsed.metadata.home_branch, "SHILLONG MAIN")
            self.assertEqual(parsed.metadata.period_from, "01-04-2025")
            self.assertEqual(parsed.metadata.period_to, "31-03-2026")
            self.assertTrue(parsed.reconciliation.is_verified, parsed.reconciliation.balance_errors)
            self.assertEqual(parsed.reconciliation.txn_count, 3)
            self.assertEqual(parsed.transactions[1].balance, Decimal("-50000.00"))
            self.assertIn("PRIVATE LIMITED", parsed.transactions[1].particulars)
            self.assertEqual(parsed.reconciliation.closing_balance, Decimal("25000.00"))

    def test_synthetic_hdfc_row_bordered_table(self):
        with tempfile.TemporaryDirectory() as td:
            pdf_path = _build_hdfc_row_bordered_pdf(Path(td) / "hdfc_bordered.pdf")
            self.assertTrue(is_hdfc_pdf(pdf_path))
            parsed, _ = parse_any_statement(pdf_path)
            self.assertEqual(parsed.metadata.parser_used, "hdfc_pdf")
            self.assertEqual(parsed.metadata.account_no, "50100088776655")
            self.assertEqual(parsed.metadata.account_type, "SAVINGS")
            self.assertTrue(parsed.reconciliation.is_verified, parsed.reconciliation.balance_errors)
            self.assertEqual(parsed.reconciliation.txn_count, 2)
            self.assertEqual(parsed.reconciliation.closing_balance, Decimal("7500.00"))


if __name__ == "__main__":
    unittest.main()
