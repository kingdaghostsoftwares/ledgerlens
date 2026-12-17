"""Tests verifying real mathematically balanced anonymized PDFs & CSVs parse end-to-end with zero PII leaks."""

from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest

from pypdf import PdfReader

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anonymize_statement import anonymize_file, scale_amount_str
from parsers.router import parse_any_statement

ROOT_DIR = Path(__file__).resolve().parents[2]
SIB_DIR = ROOT_DIR / "SIB"
SBI_DIR = ROOT_DIR / "SBI"


class TestStatementAnonymizer(unittest.TestCase):
    @unittest.skipUnless((SIB_DIR / "SIB 22-23.pdf").exists(), "Requires local SIB sample PDF outside repo")
    def test_sib_anonymized_pdf_parses_verified_with_zero_pii(self):
        with tempfile.TemporaryDirectory() as td:
            out_pdf = Path(td) / "sib_anon.pdf"
            dest, audit = anonymize_file(SIB_DIR / "SIB 22-23.pdf", out_path=out_pdf, scale_factor=3, write_blueprint_txt=True)
            self.assertTrue(dest.exists())
            self.assertGreater(audit["unique_tokens_scrubbed"], 5)

            # 1. Check extracted PDF text has ZERO real PII or original totals
            r = PdfReader(str(dest))
            self.assertEqual(len(r.pages), 2)
            full_txt = "\n".join((p.extract_text() or "") for p in r.pages).upper()
            forbidden = [
                "BRYAN", "KINGSLEY", "KHONGDEIT", "MILDRED", "KYNTON", "MASSAR",
                "TEILANG", "PDE", "DAISAMMA", "CHACKO", "EUGINIA", "MAYQUEEN",
                "SHILLONG", "MAWLAI", "EAST KHASI", "MEGHALAYA", "CANTONMENT",
                "BRYANKHONGDEIT", "GMAIL.COM", "SIBL0000578", "0578073000000503",
                "A53678370", "793022", "793002", "1020026", "1020028", "1020029",
                "3,802,287.34", "3,985,500.00", "20,00,000.00", "13,25,000.00",
                "1,83,212.66", "218617697408",
            ]
            for secret in forbidden:
                self.assertNotIn(secret, full_txt, f"Sensitive data leaked in PDF: {secret}")

            # 2. Pass the anonymized PDF right back into our production SIB parser!
            parsed, _ = parse_any_statement(dest)
            rep = parsed.reconciliation
            self.assertTrue(rep.is_verified, f"Anonymized SIB PDF failed verification: {rep.balance_errors}")
            self.assertEqual(rep.txn_count, 30)
            self.assertEqual(rep.computed_withdrawals, Decimal("3802287.34") * 3)
            self.assertEqual(rep.computed_deposits, Decimal("3985500.00") * 3)
            self.assertEqual(rep.closing_balance, Decimal("183212.66") * 3)

    @unittest.skipUnless((SBI_DIR / "SBI 25-26 Current.pdf").exists(), "Requires local SBI sample PDF outside repo")
    def test_sbi_current_anonymized_pdf_parses_verified_with_zero_pii(self):
        with tempfile.TemporaryDirectory() as td:
            out_pdf = Path(td) / "sbi_cur_anon.pdf"
            dest, _ = anonymize_file(SBI_DIR / "SBI 25-26 Current.pdf", out_path=out_pdf, scale_factor=3)
            self.assertTrue(dest.exists())

            r = PdfReader(str(dest))
            self.assertEqual(len(r.pages), 2)
            full_txt = "\n".join((p.extract_text() or "") for p in r.pages).upper()
            forbidden = [
                "BRYAN", "KINGSLEY", "KHONGDEIT", "LAITUMKHRAH", "LAITHUMKRAH",
                "LUMMOURIE", "MAWLAI", "41569130992", "86387863229", "32438237902",
                "30007286200566", "6909004907", "SBIN0002081", "SBI.02081@SBI.CO.IN",
                "10,700.71", "10,172.71", "749.00", "221.00", "649.00",
            ]
            for secret in forbidden:
                self.assertNotIn(secret, full_txt, f"Sensitive data leaked in PDF: {secret}")

            # Pass the anonymized SBI PDF straight back into our production SBI parser!
            parsed, _ = parse_any_statement(dest)
            rep = parsed.reconciliation
            self.assertTrue(rep.is_verified, f"Anonymized SBI PDF failed verification: {rep.balance_errors}")
            self.assertEqual(rep.txn_count, 5)
            self.assertEqual(rep.computed_withdrawals, Decimal("749.00") * 3)
            self.assertEqual(rep.computed_deposits, Decimal("221.00") * 3)
            self.assertEqual(rep.closing_balance, Decimal("10172.71") * 3)

    def test_tabular_csv_anonymized_parses_verified_and_wrapped_crore_scaling(self):
        # Verify wrapped-crore Indian formatting scaling: 6,00,00,000.00 x 3 = 18,00,00,000.00
        self.assertEqual(scale_amount_str("6,00,00,000.00", 3), "18,00,00,000.00")

        with tempfile.TemporaryDirectory() as td:
            csv_in = Path(td) / "hdfc.csv"
            csv_in.write_text(
                "Date,Narration,Withdrawal,Deposit,Balance\n"
                "05-04-2025,RTGS/HDFCR520250405998877/RAVI SHARMA TRADERS,0,500000.00,500000.00\n"
                "06-04-2025,BY CASH BR:BANDRA WEST,0,25000.00,525000.00\n",
                encoding="utf-8",
            )
            out_csv = Path(td) / "hdfc_anon.csv"
            dest, _ = anonymize_file(csv_in, out_path=out_csv, scale_factor=4)
            txt = dest.read_text(encoding="utf-8")
            self.assertNotIn("RAVI", txt)
            self.assertNotIn("SHARMA", txt)
            self.assertNotIn("BANDRA", txt)
            self.assertNotIn("500000.00", txt)

            parsed, _ = parse_any_statement(dest)
            self.assertTrue(parsed.reconciliation.is_verified)
            self.assertEqual(parsed.reconciliation.computed_deposits, Decimal("525000.00") * 4)
            self.assertEqual(parsed.reconciliation.closing_balance, Decimal("525000.00") * 4)


if __name__ == "__main__":
    unittest.main()
