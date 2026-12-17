"""Tests for IDFC FIRST Bank PDF, CSV, and XLSX parsers, metadata extraction, and 3-layer math audit."""

from __future__ import annotations

import csv
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest

import openpyxl
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.platypus import Table, TableStyle

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cleaner.classifier import classify_transaction
from parsers.federal_pdf import is_federal_pdf
from parsers.hdfc_idfc_pdf import is_hdfc_pdf, is_idfc_pdf
from parsers.icici_pdf import is_icici_pdf
from parsers.router import parse_any_statement
from parsers.sbi_pdf import is_sbi_pdf
from parsers.sib_pdf import is_sib_pdf
from parsers.tabular import inspect_tabular_headers


def _build_synthetic_idfc_pdf(out_path: Path) -> Path:
    """Create a 3-page IDFC FIRST Bank PDF matching the bank's bordered Summary + Table + Legend format."""
    c = canvas.Canvas(str(out_path), pagesize=A4)
    w, h = A4

    def _draw_top(page_no: int, full_meta: bool) -> None:
        c.setFont("Helvetica-Bold", 10)
        c.drawString(24, h - 32, "STATEMENT OF ACCOUNT")
        c.drawRightString(w - 24, h - 32, "IDFC FIRST Bank")
        c.setFont("Helvetica", 8)
        c.drawString(24, h - 46, "CUSTOMER ID       : 9999999999")
        c.drawString(24, h - 58, "ACCOUNT NO        : 99999999999")
        c.drawString(24, h - 70, "STATEMENT PERIOD  : 2024-04-01 TO 2025-03-31")
        if full_meta:
            c.drawString(24, h - 94, "CUSTOMER NAME     : RIVERBANK TRADERS        ACCOUNT BRANCH : Shillong Branch")
            c.drawString(300, h - 108, "IFSC           : IDFB0080123")
            c.drawString(300, h - 122, "ACCOUNT TYPE   : Savings Regular 10k")
        c.drawRightString(w - 24, 24, f"Page {page_no} of 3")

    _draw_top(1, full_meta=True)
    sum_tbl = Table(
        [
            ["Opening Balance", "Total Debit", "Total Credit", "Closing Balance"],
            ["10,000.00", "21,000.00", "90,618.00", "79,618.00"],
        ],
        colWidths=[135, 135, 135, 135],
    )
    sum_tbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.7, colors.black), ("FONTSIZE", (0, 0), (-1, -1), 8)]))
    sum_tbl.wrapOn(c, w, h)
    sum_tbl.drawOn(c, 24, h - 175)

    p1_tbl = Table(
        [
            ["Transaction\nDate", "Value Date", "Particulars", "Cheque\nNo", "Debit", "Credit", "Balance"],
            ["", "", "Opening Balance", "", "", "", "10,000.00"],
            ["03-Apr-2024", "03-Apr-2024", "IMPS-RIB/DR/1001/ALPHA SUPPLIERS", "", "6,000.00", "", "4,000.00"],
            ["24-Apr-2024", "24-Apr-2024", "IMPS-MOB/CR/2002/BETA ENTERPRISES", "", "", "90,000.00", "94,000.00"],
        ],
        colWidths=[64, 64, 180, 46, 62, 62, 62],
    )
    p1_tbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.7, colors.black), ("FONTSIZE", (0, 0), (-1, -1), 7.5)]))
    p1_tbl.wrapOn(c, w, h)
    p1_tbl.drawOn(c, 24, h - 300)
    c.showPage()

    # Page 2: continuation rows
    _draw_top(2, full_meta=False)
    p2_tbl = Table(
        [
            ["Transaction\nDate", "Value Date", "Particulars", "Cheque\nNo", "Debit", "Credit", "Balance"],
            ["30-Apr-2024", "30-Apr-2024", "MONTHLY SAVINGS INTEREST\nCREDIT", "", "", "618.00", "94,618.00"],
            ["16-May-2024", "16-May-2024", "POS-RETAIL/VENDOR XYZ", "", "15,000.00", "", "79,618.00"],
        ],
        colWidths=[64, 64, 180, 46, 62, 62, 62],
    )
    p2_tbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.7, colors.black), ("FONTSIZE", (0, 0), (-1, -1), 7.5)]))
    p2_tbl.wrapOn(c, w, h)
    p2_tbl.drawOn(c, 24, h - 220)
    c.showPage()

    # Page 3: 2-column abbreviations table (must be skipped cleanly)
    c.setFont("Helvetica", 8)
    c.drawString(24, h - 40, "COMMONLY USED ABBREVIATIONS")
    abbr_tbl = Table(
        [
            ["ATM", "Automated Teller Machine"],
            ["CR", "Credit"],
            ["DR", "Debit"],
            ["IDFC", "IDFC FIRST Bank Limited"],
        ],
        colWidths=[100, 440],
    )
    abbr_tbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.7, colors.black), ("FONTSIZE", (0, 0), (-1, -1), 8)]))
    abbr_tbl.wrapOn(c, w, h)
    abbr_tbl.drawOn(c, 24, h - 140)
    c.drawRightString(w - 24, 24, "Page 3 of 3")
    c.save()
    return out_path


def _idfc_tabular_rows() -> list[list[object]]:
    return [
        ["STATEMENT OF ACCOUNT", "", "", "", "", "", ""],
        ["CUSTOMER ID", "9999999999", "", "", "", "", ""],
        ["ACCOUNT NUMBER", "99999999999", "", "", "", "", ""],
        ["STATEMENT PERIOD", "01-Apr-2024 TO 31-Mar-2025", "", "", "", "", ""],
        ["", "", "", "", "", "", ""],
        ["CUSTOMER NAME", "RIVERBANK TRADERS", "", "", "ACCOUNT BRANCH", "Shillong Branch", ""],
        ["CKYC ID", "**********9999", "", "", "IFSC", "IDFB0080123", ""],
        ["", "", "", "", "ACCOUNT TYPE", "Savings Regular 10k", ""],
        ["", "", "", "", "CURRENCY", "INR", ""],
        ["", "", "", "", "", "", ""],
        ["Opening Balance", "Total Debit", "Total Credit", "Closing Balance", "", "", ""],
        ["52177.32", "16000.00", "25037.00", "61214.32", "", "", ""],
        ["", "", "", "", "", "", ""],
        ["Transaction Date", "Value Date", "Particulars", "Cheque No.", "Debit", "Credit", "Balance"],
        ["02-Apr-2024", "02-Apr-2024", "POS-SHOP/VENDOR ONE/09:00:00", "", "7000.00", "", "45177.32"],
        ["30-Apr-2024", "30-Apr-2024", "MONTHLY SAVINGS INTEREST CREDIT", "", "", "37.00", "45214.32"],
        ["21-May-2024", "21-May-2024", "IMPS/112233/SENDER A/SIBL0001/REF", "", "", "25000.00", "70214.32"],
        ["22-May-2024", "22-May-2024", "UPI/DR/445566/ALPHA STORES", "", "9000.00", "", "61214.32"],
        ["", "", "", "", "", "", ""],
        ["", "Total", "", "", "16000.00", "25037.00", ""],
        ["", "Total number of Debits", "2.0", "", "", "", ""],
        ["", "Total number of Credits", "2.0", "", "", "", ""],
        ["", "", "End of the Statement", "", "", "", ""],
    ]


class TestIdfcParser(unittest.TestCase):
    """Test suite for IDFC FIRST Bank PDF, CSV, and XLSX native support."""

    def test_synthetic_idfc_pdf_3_layer_verified(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdf_path = _build_synthetic_idfc_pdf(Path(td) / "idfc_sample.pdf")
            self.assertTrue(is_idfc_pdf(pdf_path))
            self.assertFalse(is_hdfc_pdf(pdf_path))
            self.assertFalse(is_icici_pdf(pdf_path))
            self.assertFalse(is_federal_pdf(pdf_path))
            self.assertFalse(is_sbi_pdf(pdf_path))
            self.assertFalse(is_sib_pdf(pdf_path))

            parsed, _ = parse_any_statement(pdf_path)
            m = parsed.metadata
            r = parsed.reconciliation

            self.assertEqual(m.parser_used, "idfc_pdf")
            self.assertEqual(m.bank_name, "IDFC FIRST Bank")
            self.assertEqual(m.account_no, "99999999999")
            self.assertEqual(m.ifsc, "IDFB0080123")
            self.assertEqual(m.account_type, "SAVINGS")
            self.assertEqual(m.home_branch, "SHILLONG")
            self.assertEqual(m.account_holder, "RIVERBANK TRADERS")
            self.assertEqual(m.period_from, "01-04-2024")
            self.assertEqual(m.period_to, "31-03-2025")

            self.assertEqual(r.txn_count, 4)
            self.assertEqual(r.brought_forward, Decimal("10000.00"))
            self.assertEqual(r.computed_withdrawals, Decimal("21000.00"))
            self.assertEqual(r.expected_withdrawals, Decimal("21000.00"))
            self.assertEqual(r.computed_deposits, Decimal("90618.00"))
            self.assertEqual(r.expected_deposits, Decimal("90618.00"))
            self.assertEqual(r.closing_balance, Decimal("79618.00"))
            self.assertEqual(r.expected_closing_balance, Decimal("79618.00"))
            self.assertEqual(r.balance_errors, [])
            self.assertTrue(r.is_verified)

            int_tx = parsed.transactions[2]
            c_int = classify_transaction(int_tx, home_branch="SHILLONG")
            self.assertEqual(c_int.entity_group, "INTEREST_INCOME")
            self.assertEqual(c_int.channel, "INTEREST")

    def test_idfc_csv_and_xlsx_native_auto_detect_and_3_layer_verified(self) -> None:
        rows = _idfc_tabular_rows()
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "idfc_stmt.csv"
            with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
                csv.writer(fh).writerows(rows)

            xlsx_path = Path(td) / "idfc_stmt.xlsx"
            wb = openpyxl.Workbook()
            ws_xl = wb.active
            for r in rows:
                ws_xl.append(r)
            wb.save(xlsx_path)
            wb.close()

            for fpath in (csv_path, xlsx_path):
                info = inspect_tabular_headers(fpath)
                self.assertTrue(info["auto_detected"], f"auto_detected should be True for {fpath.name}")
                self.assertEqual(info["detected_metadata"]["bank_name"], "IDFC FIRST Bank")
                self.assertEqual(info["detected_metadata"]["account_no"], "99999999999")
                self.assertEqual(info["detected_metadata"]["account_type"], "SAVINGS")
                self.assertEqual(info["detected_metadata"]["ifsc"], "IDFB0080123")

                parsed, _ = parse_any_statement(fpath)
                m = parsed.metadata
                r = parsed.reconciliation
                self.assertEqual(m.parser_used, "idfc_tabular")
                self.assertEqual(m.bank_name, "IDFC FIRST Bank")
                self.assertEqual(m.account_no, "99999999999")
                self.assertEqual(m.account_type, "SAVINGS")
                self.assertEqual(m.ifsc, "IDFB0080123")
                self.assertEqual(m.home_branch, "SHILLONG")
                self.assertEqual(m.period_from, "01-04-2024")
                self.assertEqual(m.period_to, "31-03-2025")

                self.assertEqual(r.txn_count, 4)
                self.assertEqual(r.brought_forward, Decimal("52177.32"))
                self.assertEqual(r.computed_withdrawals, Decimal("16000.00"))
                self.assertEqual(r.expected_withdrawals, Decimal("16000.00"))
                self.assertEqual(r.computed_deposits, Decimal("25037.00"))
                self.assertEqual(r.expected_deposits, Decimal("25037.00"))
                self.assertEqual(r.closing_balance, Decimal("61214.32"))
                self.assertEqual(r.expected_closing_balance, Decimal("61214.32"))
                self.assertEqual(r.balance_errors, [])
                self.assertTrue(r.is_verified)

                c_int = classify_transaction(parsed.transactions[1], home_branch="SHILLONG")
                self.assertEqual(c_int.entity_group, "INTEREST_INCOME")

    def test_idfc_pdf_detection_no_false_positive_on_other_banks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdf_path = Path(td) / "hdfc_with_idfb_narration.pdf"
            c = canvas.Canvas(str(pdf_path), pagesize=A4)
            w, h = A4
            c.setFont("Helvetica-Bold", 11)
            c.drawString(30, h - 40, "HDFC BANK LIMITED")
            c.setFont("Helvetica", 8)
            c.drawString(30, h - 80, "Date   Narration   Withdrawal Amt.   Deposit Amt.   Closing Balance")
            c.drawString(30, h - 100, "01/04/25   NEFT/IDFB0001234/IDFC VENDOR   1000.00   0.00   9000.00")
            c.save()
            self.assertFalse(is_idfc_pdf(pdf_path))


if __name__ == "__main__":
    unittest.main()
