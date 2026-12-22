"""Regression tests for Wave 1 and Wave 2 fixes (exports, workspace/security, anonymizer, parsers, Option A)."""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from wsgiref.simple_server import make_server

import openpyxl

import anonymize_statement as anon
import app as app_mod
from cleaner.classifier import classify_transaction
from exporter.csv_export import _safe_ascii_name, _sanitize_csv_cell, export_csv_dataset
from exporter.excel_export import _sanitize_excel_value, export_full_workbook
from exporter.pdf_export import export_full_pdf
from parsers.common import detect_account_type
from parsers.models import RawTransaction
from parsers.router import _classify_bank_from_page1_text
from parsers.tabular import _suggest_mapping, parse_tabular_file
from workspace.backup import _relink_restored_statements, export_backup, import_backup
from workspace.client_manager import ClientManager, validate_client_id
from workspace.vault import PasswordVault


def _make_sample_txns() -> list:
    raws = [
        RawTransaction(
            txn_id="t1",
            date=date(2025, 4, 2),
            particulars="NEFT/CR/1001/=SUM(A1:A2) & <VENDOR> ↔ ALPHA\x0cCORP " + ("X" * 240),
            chq_no="",
            withdrawal=Decimal("0.00"),
            deposit=Decimal("10000.00"),
            balance=Decimal("10000.00"),
            balance_type="Cr",
            page_no=1,
            row_idx=1,
            source_file="s1.csv",
            bank_name="HDFC Bank",
            account_no="111122223333",
            account_type="CURRENT",
            account_label="HDFC Current (..3333)",
        ),
        RawTransaction(
            txn_id="t2",
            date=date(2025, 4, 5),
            particulars="BY CASH BR: SHILLONG",
            chq_no="",
            withdrawal=Decimal("0.00"),
            deposit=Decimal("5000.00"),
            balance=Decimal("15000.00"),
            balance_type="Cr",
            page_no=1,
            row_idx=2,
            source_file="s1.csv",
            bank_name="HDFC Bank",
            account_no="111122223333",
            account_type="CURRENT",
            account_label="HDFC Current (..3333)",
        ),
        RawTransaction(
            txn_id="t3",
            date=date(2025, 4, 10),
            particulars="NEFT/DR/1002/ALPHA CORP",
            chq_no="",
            withdrawal=Decimal("2500.00"),
            deposit=Decimal("0.00"),
            balance=Decimal("12500.00"),
            balance_type="Cr",
            page_no=1,
            row_idx=3,
            source_file="s1.csv",
            bank_name="HDFC Bank",
            account_no="111122223333",
            account_type="CURRENT",
            account_label="HDFC Current (..3333)",
        ),
    ]
    cleaned = [classify_transaction(r, home_branch="SHILLONG") for r in raws]
    cleaned[0].party_name = "ALPHA CORP"
    cleaned[0].entity_group = "THIRD_PARTY"
    cleaned[2].party_name = "ALPHA CORP"
    cleaned[2].entity_group = "CUSTOM_VENDORS"
    return cleaned


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"error": body}


def _upload_csv(base: str, filename: str, csv_bytes: bytes, mapping: dict) -> tuple[int, dict]:
    boundary = "----LLWave12Boundary"
    body = b"".join(
        [
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
            b"Content-Type: text/csv\r\n\r\n",
            csv_bytes,
            b"\r\n",
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="mapping"\r\n\r\n',
            json.dumps(mapping).encode("utf-8"),
            b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
    )
    req = urllib.request.Request(
        f"{base}/api/upload",
        data=body,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestWave1Wave2Fixes(unittest.TestCase):
    def test_exports_sanitization_formulas_labels_and_pdf(self) -> None:
        txns = _make_sample_txns()
        state = {
            "home_branch": "SHILLONG",
            "categories": {
                "THIRD_PARTY": {"label": "Third Party", "include_in_party_tally": True},
                "CUSTOM_VENDORS": {"label": "Vendors", "include_in_party_tally": True},
                "CASH_HOME_BRANCH": {"label": "Cash Home", "include_in_party_tally": False},
            },
        }
        client_profile = {"name": "Sample & <Client> ↔ Test", "pan": "", "gstin": "", "default_home_branch": "SHILLONG"}

        # PDF export handles XML special chars, Unicode arrow, and long narration
        pdf_bytes = export_full_pdf(
            filtered_txns=txns,
            all_txns=txns,
            statements=[],
            state=state,
            client_profile=client_profile,
            filter_desc="FY 2025-26",
            balance_txns=txns,
        )
        self.assertTrue(pdf_bytes.startswith(b"%PDF"))

        # Excel sanitization strips control chars and prefixes formulas only when allow_formula=False
        self.assertEqual(_sanitize_excel_value("=SUM(A1:A2)"), "'=SUM(A1:A2)")
        self.assertEqual(_sanitize_excel_value("=SUM(A1:A2)", allow_formula=True), "=SUM(A1:A2)")
        self.assertNotIn("\x0c", _sanitize_excel_value("abc\x0cdef"))

        xlsx_bytes = export_full_workbook(
            filtered_txns=txns,
            all_txns=txns,
            statements=[],
            state=state,
            filter_desc="FY 2025-26",
            balance_txns=txns,
        )
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
        try:
            # Verify formula cells are preserved on totals and control char stripped from narration
            all_vals = [cell.value for ws in wb.worksheets for row in ws.iter_rows() for cell in row if cell.value is not None]
            self.assertTrue(any(isinstance(v, str) and v.startswith("=SUM(") for v in all_vals))
            self.assertTrue(all("\x0c" not in v for v in all_vals if isinstance(v, str)))
            self.assertTrue(any(v == "Vendors" for v in all_vals))
            # Sheet 5 Cash Analysis share_pct is numeric ratio formatted as 0.0%
            cash_ws = wb["Cash_Deposits"]
            pct_cells = [c for row in cash_ws.iter_rows() for c in row if c.number_format == "0.0%"]
            self.assertTrue(pct_cells)
            self.assertTrue(all(isinstance(c.value, (int, float)) for c in pct_cells))
        finally:
            wb.close()

        # CSV formula injection neutralization, ASCII filename, and multi-category party_detail
        self.assertEqual(_sanitize_csv_cell("=HYPERLINK('http://x')"), "'=HYPERLINK('http://x')")
        self.assertEqual(_safe_ascii_name("A/B ↔ C"), "A_B_C")
        fname, data_bytes = export_csv_dataset(
            "party_detail",
            txns,
            txns,
            state,
            party_name="ALPHA CORP",
            balance_txns=txns,
        )
        self.assertTrue(fname.isascii())
        rows = list(csv.reader(io.StringIO(data_bytes.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 3)  # header + 2 rows across THIRD_PARTY and CUSTOM_VENDORS

    def test_security_client_manager_vault_and_backup_relink(self) -> None:
        with self.assertRaises(ValueError):
            validate_client_id("../escape")
        with self.assertRaises(ValueError):
            validate_client_id("bad/id")
        self.assertEqual(validate_client_id("client_1-ok"), "client_1-ok")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "data"
            cm = ClientManager(data_root=root, clean_start=True)
            with self.assertRaises(ValueError):
                cm.create_client(name="   ")

            # Leftover folder causes suffix ID allocation
            leftover = root / "clients" / "dup_client"
            leftover.mkdir(parents=True, exist_ok=True)
            p = cm.create_client(name="Dup Client")
            self.assertNotEqual(p["id"], "dup_client")
            self.assertTrue(p["id"].startswith("dup_client"))

            # Undecryptable/corrupt vault returns [] cleanly
            vault_path = Path(td) / "vault.enc"
            vault_path.write_bytes(b"not-valid-encrypted-data")
            v = PasswordVault(vault_path)
            self.assertEqual(v.get_passwords(), [])

            # Backup relink updates metadata_json and clears skipped_parse_cache
            db_path = Path(td) / "client.db"
            uploads = Path(td) / "uploads"
            uploads.mkdir()
            (uploads / "stmt.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            conn = sqlite3.connect(str(db_path))
            with conn:
                conn.execute(
                    "CREATE TABLE statements ("
                    "source_file TEXT PRIMARY KEY, file_path TEXT, file_size INTEGER, "
                    "file_mtime_ns INTEGER, is_readonly INTEGER, mapping_hash TEXT, metadata_json TEXT)"
                )
                conn.execute(
                    "CREATE TABLE skipped_parse_cache (source_file TEXT PRIMARY KEY, reason TEXT)"
                )
                conn.execute(
                    "INSERT INTO statements VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        "stmt.csv",
                        "/old/path/stmt.csv",
                        0,
                        0,
                        1,
                        "HASH123",
                        json.dumps({"file_path": "/old/path/stmt.csv", "source_file": "stmt.csv"}),
                    ),
                )
                conn.execute("INSERT INTO skipped_parse_cache VALUES ('stmt.csv', 'locked')")
            conn.close()

            _relink_restored_statements(db_path, uploads)
            conn = sqlite3.connect(str(db_path))
            row = conn.execute("SELECT file_path, metadata_json FROM statements WHERE source_file='stmt.csv'").fetchone()
            skipped = conn.execute("SELECT COUNT(*) FROM skipped_parse_cache").fetchone()[0]
            conn.close()
            self.assertEqual(row[0], str(uploads / "stmt.csv"))
            self.assertEqual(json.loads(row[1])["file_path"], str(uploads / "stmt.csv"))
            self.assertEqual(skipped, 0)

            # overwrite_client rejects nonexistent target
            _, zip_bytes = export_backup(cm, scope="client", client_id=p["id"], include_vault=False)
            with self.assertRaises(ValueError):
                import_backup(zip_bytes, cm, mode="overwrite_client", target_client_id="missing_client")

    def test_anonymizer_header_zero_unicode_and_dates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "sample.csv"
            dst = Path(td) / "anon.csv"
            src.write_text(
                "Date,Narration,Withdrawal,Deposit,Balance,Secret Client Header\n"
                "2025-04-01,Payment 15 Apr 2025 αβγ,0,5000.00,5000.00,John Doe\n",
                encoding="utf-8",
            )
            anon.anonymize_tabular(src, dst, scale_factor=2, day_offset=5)
            rows = list(csv.reader(io.StringIO(dst.read_text(encoding="utf-8-sig"))))
            self.assertEqual(rows[0][:5], ["Date", "Narration", "Withdrawal", "Deposit", "Balance"])
            self.assertNotIn("Secret", rows[0][5])
            self.assertEqual(rows[1][0], "2025-04-06")
            self.assertIn("20 Apr 2025", rows[1][1])
            self.assertNotIn("α", rows[1][1])
            self.assertEqual(rows[1][2], "0.00")
            self.assertEqual(rows[1][3], "10000.00")

    def test_parsers_mapping_router_account_type_and_tabular_cd(self) -> None:
        # Exact-first & no duplicate reuse ("Posting Ref Date" only partially matches "date"; exact "Date" wins)
        mapped = _suggest_mapping(["Posting Ref Date", "Date", "Narration", "Credit", "Debit", "Balance"])
        self.assertEqual(mapped["date"], 1)
        self.assertEqual(mapped["deposit"], 3)
        self.assertEqual(mapped["withdrawal"], 4)
        self.assertEqual(len({v for v in mapped.values() if v is not None}), sum(1 for v in mapped.values() if v is not None))

        # Account types
        self.assertEqual(detect_account_type("SME CURRENT ACCOUNT"), "CURRENT")
        self.assertEqual(detect_account_type("TERM LOAN A/C"), "LOAN")
        self.assertEqual(detect_account_type("CASH CREDIT"), "CC")
        self.assertEqual(detect_account_type("OVERDRAFT FACILITY"), "OD")

        # Router classifier
        self.assertEqual(_classify_bank_from_page1_text("SOUTH INDIAN BANK", "", "", ""), "sib")
        self.assertEqual(_classify_bank_from_page1_text("THE FEDERAL BANK LTD", "", "", ""), "federal")
        self.assertEqual(_classify_bank_from_page1_text("HDFC BANK LIMITED", "", "", ""), "hdfc")
        self.assertEqual(_classify_bank_from_page1_text("IDFC FIRST BANK", "", "", ""), "idfc")

        # Tabular explicit header_row_index + C/D dr_cr + bare-number date rejection
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cd.csv"
            p.write_text(
                "Statement Banner\n"
                "Date,Particulars,Amount,Dr/Cr,Balance\n"
                "01-04-2025,DEPOSIT ONE,1000.00,C,1000.00\n"
                "02-04-2025,WITHDRAW ONE,250.00,D,750.00\n"
                "12345,NOT A DATE,50.00,D,700.00\n",
                encoding="utf-8",
            )
            parsed = parse_tabular_file(p, header_row_index=1)
            self.assertEqual(len(parsed.transactions), 2)
            self.assertEqual(parsed.transactions[0].deposit, Decimal("1000.00"))
            self.assertEqual(parsed.transactions[1].withdrawal, Decimal("250.00"))
            self.assertTrue(parsed.reconciliation.is_verified)

    def test_option_a_saved_alias_applied_on_new_import_on_and_off(self) -> None:
        csv_map = {
            "header_row_index": 0,
            "column_map": {"date": 0, "particulars": 1, "withdrawal": 2, "deposit": 3, "balance": 4},
            "bank_name": "HDFC Bank",
            "account_no": "900010002000",
            "account_type": "CURRENT",
        }
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            try:
                _http_json(f"{base}/api/clients", "POST", {"name": "Option A Client"})
                # Statement 1 creates ACME TRADERS and a low-similarity manual alias ACME TRADERS -> OMEGA CORP (<90%)
                csv1 = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2025,NEFT/CR/1001/ACME TRADERS,,1000.00,1000.00\n"
                    "02-04-2025,NEFT/CR/1002/OMEGA CORP,,2000.00,3000.00\n"
                ).encode("utf-8")
                _upload_csv(base, "s1.csv", csv1, csv_map)
                _, cat_res = _http_json(f"{base}/api/categories", "POST", {"label": "Suppliers"})
                sup_code = cat_res["category"]["code"]
                _http_json(f"{base}/api/party/category", "POST", {"parties": ["OMEGA CORP"], "category_code": sup_code})
                _http_json(f"{base}/api/rules/merge", "POST", {"sources": ["ACME TRADERS"], "canonical": "OMEGA CORP"})

                # Import Statement 2 with auto_merge_on_import ON
                csv2 = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "05-04-2025,NEFT/CR/2001/ACME TRADERS,,500.00,3500.00\n"
                ).encode("utf-8")
                st2, _ = _upload_csv(base, "s2_on.csv", csv2, csv_map)
                self.assertEqual(st2, 200)

                # Turn auto_merge_on_import OFF and import Statement 3
                _http_json(f"{base}/api/settings/auto-merge", "POST", {"enabled": False})
                csv3 = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "06-04-2025,NEFT/CR/3001/ACME TRADERS,,600.00,4100.00\n"
                ).encode("utf-8")
                st3, _ = _upload_csv(base, "s3_off.csv", csv3, csv_map)
                self.assertEqual(st3, 200)
                self.assertEqual(ws.store.get_statement_auto_merged_at("s3_off.csv"), "SKIPPED")

                _, tx_res = _http_json(f"{base}/api/transactions?scope=all&page=1&page_size=50")
                by_src = {t["source_file"]: t for t in tx_res["items"] if t["source_file"] in ("s2_on.csv", "s3_off.csv")}
                self.assertEqual(by_src["s2_on.csv"]["party_name"], "OMEGA CORP")
                self.assertEqual(by_src["s2_on.csv"]["entity_group"], "THIRD_PARTY")
                self.assertEqual(by_src["s3_off.csv"]["party_name"], "OMEGA CORP")
                self.assertEqual(by_src["s3_off.csv"]["entity_group"], "THIRD_PARTY")

                # Existing s1 rows remain in Suppliers category untouched
                s1_rows = [t for t in tx_res["items"] if t["source_file"] == "s1.csv"]
                self.assertTrue(all(r["entity_group"] == sup_code for r in s1_rows))
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
