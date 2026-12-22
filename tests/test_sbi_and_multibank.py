"""Tests for SBI (text + OCR), inter-account contra detection, encrypted PDF vault, multi-client isolation, CC/OD, and PDF export."""

import io
from pathlib import Path
import sys
import tempfile
import unittest

from pypdf import PdfReader, PdfWriter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_workspace
from cleaner.aggregator import build_party_tallies, detect_contra_pairs, filter_transactions
from cleaner.classifier import classify_transaction
from exporter.pdf_export import export_full_pdf, export_party_pdf
from parsers.models import PasswordRequiredError
from parsers.router import parse_any_statement
from parsers.tabular import parse_tabular_file
from workspace.client_manager import ClientManager
from workspace.vault import PasswordVault

ROOT_DIR = Path(__file__).resolve().parents[2]
SBI_DIR = ROOT_DIR / "SBI"
SIB_DIR = ROOT_DIR / "SIB"


class TestSbiMultiBankAndVault(unittest.TestCase):
    @unittest.skipUnless(
        (SBI_DIR / "SBI 25-26 Current.pdf").exists() and (SBI_DIR / "SBI 26-27 Savings.pdf").exists(),
        "Requires local SBI sample PDFs outside repo",
    )
    def test_sbi_current_text_and_savings_ocr(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "ocr_cache"
            # 1. SBI Current (selectable text)
            p_cur, _ = parse_any_statement(SBI_DIR / "SBI 25-26 Current.pdf", ocr_cache_dir=cache)
            self.assertTrue(p_cur.reconciliation.is_verified, p_cur.reconciliation.balance_errors)
            self.assertEqual(p_cur.reconciliation.txn_count, 5)
            self.assertEqual(float(p_cur.reconciliation.computed_withdrawals), 749.00)
            self.assertEqual(float(p_cur.reconciliation.computed_deposits), 221.00)
            self.assertEqual(float(p_cur.reconciliation.closing_balance), 10172.71)
            self.assertEqual(p_cur.metadata.account_type, "CURRENT")
            self.assertEqual(p_cur.metadata.home_branch, "LAITUMKHRAH")

            # 2. SBI Savings (vector-outlined OCR)
            p_sav, _ = parse_any_statement(SBI_DIR / "SBI 26-27 Savings.pdf", ocr_cache_dir=cache)
            self.assertTrue(p_sav.reconciliation.is_verified, p_sav.reconciliation.balance_errors)
            self.assertEqual(p_sav.reconciliation.txn_count, 60)
            self.assertEqual(float(p_sav.reconciliation.computed_withdrawals), 269986.40)
            self.assertEqual(float(p_sav.reconciliation.computed_deposits), 268340.00)
            self.assertEqual(float(p_sav.reconciliation.closing_balance), 8203.36)
            self.assertEqual(p_sav.metadata.account_type, "SAVINGS")
            self.assertEqual(p_sav.metadata.home_branch, "MAWLAI")
            self.assertTrue(p_sav.metadata.is_ocr)

            # Verify OCR cache file was written and second pass is cached
            self.assertTrue(any(cache.iterdir()))

            # 3. Inter-account Contra matching across SBI Current & SBI Savings
            known = {p_cur.metadata.account_no, p_sav.metadata.account_no}
            cleaned = []
            for st in (p_cur, p_sav):
                for raw in st.transactions:
                    cleaned.append(
                        classify_transaction(
                            raw,
                            home_branch=st.metadata.home_branch,
                            account_holder=["BRYAN KINGSLEY KHONGDEIT", "BRYAN KI"],
                            known_accounts=known,
                        )
                    )
            detect_contra_pairs(cleaned)
            contras = [t for t in cleaned if t.contra_match_id]
            self.assertEqual(len(contras), 8)  # 4 pairs x 2 sides (100, 111, 100, 10)
            self.assertTrue(all(t.entity_group == "SELF_OWN" and t.is_contra for t in contras))

            # Filter by account_type and account_no
            sav_only = filter_transactions(cleaned, account_type="SAVINGS")
            self.assertEqual(len(sav_only), 60)
            cur_only = filter_transactions(cleaned, account_no="41569130992")
            self.assertEqual(len(cur_only), 5)

    @unittest.skipUnless((SIB_DIR / "SIB 22-23.pdf").exists(), "Requires local SIB sample PDF outside repo")
    def test_encrypted_pdf_and_dpapi_vault(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src_pdf = SIB_DIR / "SIB 22-23.pdf"
            enc_pdf = td_p / "locked_sib.pdf"

            reader = PdfReader(str(src_pdf))
            writer = PdfWriter()
            for p in reader.pages:
                writer.add_page(p)
            secret = "Sample@2026#Secret"
            writer.encrypt(secret)
            with enc_pdf.open("wb") as fh:
                writer.write(fh)

            # Without password -> PasswordRequiredError
            with self.assertRaises(PasswordRequiredError):
                parse_any_statement(enc_pdf)

            # Save into encrypted vault and verify no plaintext appears on disk
            vault_path = td_p / "vault.enc"
            vault = PasswordVault(vault_path)
            vault.save_password("SIB Statement", secret)
            raw_vault_text = vault_path.read_text(encoding="utf-8")
            self.assertNotIn(secret, raw_vault_text)
            self.assertEqual(len(vault.list_entries()), 1)

            # Re-open vault from disk and unlock automatically
            vault2 = PasswordVault(vault_path)
            parsed, used_pw = parse_any_statement(enc_pdf, vault_passwords=vault2.get_passwords())
            self.assertEqual(used_pw, secret)
            self.assertTrue(parsed.reconciliation.is_verified)
            self.assertEqual(parsed.reconciliation.txn_count, 30)

    def test_multi_client_isolation_onboarding_and_cc_od_pdf_export(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. Clean start -> 0 clients (onboarding required)
            ws = create_workspace(data_dir=td, clean_start=True)
            self.assertEqual(ws.cm.list_clients(), [])
            self.assertEqual(ws.client_id, "")

            # 2. Create Client A and Client B with completely isolated books
            prof_a = ws.cm.create_client("Alpha Traders", pan="AAAAA1111A", default_home_branch="MUMBAI")
            prof_b = ws.cm.create_client("Beta Enterprises", pan="BBBBB2222B", default_home_branch="DELHI")
            self.assertNotEqual(prof_a["id"], prof_b["id"])

            # Put a CC/OD statement with negative Dr balances in Beta Enterprises
            _, uploads_b, _, _ = ws.cm.get_client_paths(prof_b["id"])
            cc_csv = uploads_b / "hdfc_cc.csv"
            cc_csv.write_text(
                "Date,Particulars,Chq No,Withdrawal,Deposit,Balance\n"
                "01-04-2025,RTGS/UTR11223344/SUPPLIER X,,50000.00,0,50000.00Dr\n"
                "02-04-2025,NEFT:CUSTOMER Y,,0,20000.00,30000.00Dr\n",
                encoding="utf-8",
            )
            ws.cm.set_active_client(prof_b["id"])
            ws.load_active_client()
            self.assertEqual(len(ws.statements), 1)
            self.assertTrue(ws.statements[0].reconciliation.is_verified)
            self.assertEqual(float(ws.statements[0].reconciliation.closing_balance), -30000.00)

            # Switch to Alpha Traders -> must see 0 statements (strict isolation)
            ws.cm.set_active_client(prof_a["id"])
            ws.load_active_client()
            self.assertEqual(len(ws.statements), 0)

            # Switch back to Beta and export Full PDF & Single-Party PDF
            ws.cm.set_active_client(prof_b["id"])
            ws.load_active_client()
            txns_b = ws.get_cleaned_transactions()
            pdf_bytes = export_full_pdf(
                filtered_txns=txns_b,
                all_txns=txns_b,
                statements=ws.statements,
                state=ws.state,
                client_profile=ws.profile,
                filter_desc="All Years Combined",
            )
            pdf_reader = PdfReader(io.BytesIO(pdf_bytes))
            self.assertGreaterEqual(len(pdf_reader.pages), 1)
            full_pdf_txt = "\n".join(p.extract_text() or "" for p in pdf_reader.pages)
            self.assertIn("Beta Enterprises", full_pdf_txt)
            self.assertIn("SUPPLIER X", full_pdf_txt)

            tallies_b = build_party_tallies(txns_b)
            sup_x = next(p for p in tallies_b if p["party_name"] == "SUPPLIER X")
            p_pdf_bytes = export_party_pdf(sup_x, ws.profile, "All Years Combined", group_by="month")
            p_reader = PdfReader(io.BytesIO(p_pdf_bytes))
            self.assertIn("SUPPLIER X", (p_reader.pages[0].extract_text() or ""))

    def test_sbi_corporate_sme_od_wrapped_crores_and_hyphen_dates(self):
        uploads_dir = Path(__file__).resolve().parents[1] / "data" / "clients" / "james" / "uploads"
        stmt_4493 = uploads_dir / "statement-44934692731.pdf"
        stmt_4485 = uploads_dir / "statement-44853864203 (4).pdf"
        if not (stmt_4493.exists() and stmt_4485.exists()):
            self.skipTest("User-uploaded SBI Corporate statements not present")

        p1, _ = parse_any_statement(stmt_4485)
        self.assertTrue(p1.reconciliation.is_verified, p1.reconciliation.balance_errors)
        self.assertEqual(p1.reconciliation.txn_count, 122)
        self.assertEqual(p1.metadata.account_type, "CURRENT")

        p2, _ = parse_any_statement(stmt_4493)
        self.assertTrue(p2.reconciliation.is_verified, p2.reconciliation.balance_errors)
        self.assertEqual(p2.reconciliation.txn_count, 216)
        self.assertEqual(p2.metadata.account_type, "OD")
        self.assertEqual(float(p2.reconciliation.closing_balance), -64214412.00)


if __name__ == "__main__":
    unittest.main()
