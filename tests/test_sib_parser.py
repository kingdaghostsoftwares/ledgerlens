"""Tests for South Indian Bank PDF parser and 3-layer mathematical verification."""

from decimal import Decimal
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from parsers.sib_pdf import is_sib_pdf, parse_sib_pdf

SIB_DIR = Path(__file__).resolve().parents[2] / "SIB"
_HAS_SIB = (SIB_DIR / "SIB 22-23.pdf").exists() and (SIB_DIR / "SIB 23-24.pdf").exists()


@unittest.skipUnless(_HAS_SIB, "Requires local SIB sample PDFs outside repo")
class TestSibPdfParser(unittest.TestCase):
    def test_sib_22_23_verified(self):
        pdf = SIB_DIR / "SIB 22-23.pdf"
        self.assertTrue(is_sib_pdf(pdf))
        parsed = parse_sib_pdf(pdf, is_readonly=True)
        rep = parsed.reconciliation
        self.assertTrue(rep.is_verified, f"Balance errors: {rep.balance_errors}")
        self.assertEqual(rep.txn_count, 30)
        self.assertEqual(rep.computed_withdrawals, Decimal("3802287.34"))
        self.assertEqual(rep.computed_deposits, Decimal("3985500.00"))
        self.assertEqual(rep.closing_balance, Decimal("183212.66"))
        self.assertEqual(parsed.metadata.home_branch, "SHILLONG")
        self.assertEqual(parsed.metadata.ifsc, "SIBL0000578")
        self.assertTrue(all(pc.ok for pc in rep.page_checks))

    def test_sib_23_24_verified(self):
        pdf = SIB_DIR / "SIB 23-24.pdf"
        self.assertTrue(is_sib_pdf(pdf))
        parsed = parse_sib_pdf(pdf, is_readonly=True)
        rep = parsed.reconciliation
        self.assertTrue(rep.is_verified, f"Balance errors: {rep.balance_errors}")
        self.assertEqual(rep.txn_count, 100)
        self.assertEqual(rep.computed_withdrawals, Decimal("5331936.69"))
        self.assertEqual(rep.computed_deposits, Decimal("5768325.42"))
        self.assertEqual(rep.closing_balance, Decimal("619601.39"))
        self.assertTrue(all(pc.ok for pc in rep.page_checks))

    def test_cross_year_balance_continuity(self):
        p1 = parse_sib_pdf(SIB_DIR / "SIB 22-23.pdf")
        p2 = parse_sib_pdf(SIB_DIR / "SIB 23-24.pdf")
        first_23_24 = p2.transactions[0]
        expected_bal = p1.reconciliation.closing_balance + first_23_24.deposit - first_23_24.withdrawal
        self.assertEqual(expected_bal, first_23_24.balance)


if __name__ == "__main__":
    unittest.main()
