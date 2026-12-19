"""Tests for portable workspace backup export, inspect, and restore (overwrite)."""

from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
import zipfile

from app import create_app, create_workspace
from parsers.models import ParsedStatement, RawTransaction, ReconciliationReport, StatementMetadata
from workspace.backup import export_backup, import_backup, inspect_backup
from workspace.client_manager import ClientManager
from workspace.store import WorkspaceStore
from workspace.vault import PasswordVault


def _make_dummy_statement(source_file: str, file_path: str, bank: str = "HDFC BANK", amount: str = "1000.00") -> ParsedStatement:
    from datetime import date
    from decimal import Decimal

    meta = StatementMetadata(
        source_file=source_file,
        file_path=file_path,
        bank_name=bank,
        account_no="1234567890",
        account_holder="ACME CORP",
        ifsc="HDFC0001234",
        home_branch="SHILLONG",
        period_from=date(2025, 4, 1).isoformat(),
        period_to=date(2025, 4, 30).isoformat(),
        page_count=1,
        is_readonly=False,
        account_type="Savings",
        parser_used="test",
    )
    txns = [
        RawTransaction(
            txn_id=f"tx_{source_file}_1",
            source_file=source_file,
            date=date(2025, 4, 10),
            particulars="NEFT-CLIENT A-INVOICE 1",
            chq_no="",
            withdrawal=Decimal("0.00"),
            deposit=Decimal(amount),
            balance=Decimal(amount),
            balance_type="Cr",
            page_no=1,
            row_idx=0,
            bank_name=bank,
            account_no="1234567890",
            account_type="Savings",
            account_label=meta.account_label,
        )
    ]
    rec = ReconciliationReport(
        source_file=source_file,
        txn_count=1,
        computed_withdrawals=Decimal("0.00"),
        expected_withdrawals=Decimal("0.00"),
        computed_deposits=Decimal(amount),
        expected_deposits=Decimal(amount),
        closing_balance=Decimal(amount),
        expected_closing_balance=Decimal(amount),
        is_verified=True,
        brought_forward=Decimal("0.00"),
    )
    return ParsedStatement(metadata=meta, transactions=txns, reconciliation=rec)


class TestBackupRestore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ll_backup_test_"))
        self.src_dir = self.tmp / "src_data"
        self.dst_dir = self.tmp / "dst_data"
        self.linked_dir = self.tmp / "linked_folder"
        self.linked_dir.mkdir(parents=True, exist_ok=True)

        self.src_cm = ClientManager(data_root=self.src_dir, clean_start=True)
        self.dst_cm = ClientManager(data_root=self.dst_dir, clean_start=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_export_all_and_overwrite_matching_keeps_unrelated(self) -> None:
        # Source: Acme Corp + Beta Ltd
        acme = self.src_cm.create_client(name="Acme Corp", pan="AAAAA1111A")
        beta = self.src_cm.create_client(name="Beta Ltd", pan="BBBBB2222B")

        # Add state & uploaded file to Acme
        _, uploads_acme, _, _ = self.src_cm.get_client_paths(acme["id"])
        stmt_file = uploads_acme / "acme_stmt.csv"
        stmt_file.write_text("date,particulars,withdrawal,deposit,balance\n", encoding="utf-8")
        st = stmt_file.stat()
        store = WorkspaceStore(self.src_cm.get_client_db_path(acme["id"]))
        store.upsert_statement(
            _make_dummy_statement("acme_stmt.csv", str(stmt_file), amount="5000.00"),
            "sha_acme",
            st.st_size,
            st.st_mtime_ns,
            "hash1",
        )
        store.upsert_aliases({"ACME OLD": "ACME NEW"})
        store.set_party_remark("CLIENT A", "Verified invoice")

        # Target already has an older Acme Corp AND an unrelated Gamma Inc
        dst_acme = self.dst_cm.create_client(name="Acme Corp", pan="OLD0000A")
        gamma = self.dst_cm.create_client(name="Gamma Inc", pan="GGGGG3333G")
        dst_acme_store = WorkspaceStore(self.dst_cm.get_client_db_path(dst_acme["id"]))
        dst_acme_store.set_party_remark("CLIENT A", "OLD REMARK")

        # Export all from source
        fname, zip_bytes = export_backup(self.src_cm, scope="all")
        self.assertTrue(fname.endswith(".zip"))
        self.assertGreater(len(zip_bytes), 0)

        # Inspect on target
        preview = inspect_backup(zip_bytes, self.dst_cm)
        self.assertEqual(preview["will_overwrite_ids"], [acme["id"]])
        self.assertEqual(preview["new_ids"], [beta["id"]])
        self.assertEqual(preview["unrelated_local_ids"], [gamma["id"]])

        # Import with default mode (overwrite_matching)
        res = import_backup(zip_bytes, self.dst_cm, mode="overwrite_matching")
        self.assertTrue(res["ok"])
        self.assertEqual(res["overwritten_clients"], [acme["id"]])
        self.assertEqual(res["kept_clients"], [gamma["id"]])

        # Verify Gamma Inc is still present
        dst_ids = {c["id"] for c in self.dst_cm.list_clients()}
        self.assertEqual(dst_ids, {acme["id"], beta["id"], gamma["id"]})

        # Verify Acme Corp data was overwritten with source data
        restored_store = WorkspaceStore(self.dst_cm.get_client_db_path(acme["id"]))
        state = restored_store.load_workspace_state()
        self.assertEqual(state["aliases"]["ACME OLD"], "ACME NEW")
        self.assertEqual(state["party_remarks"]["CLIENT A"], "Verified invoice")
        self.assertEqual(self.dst_cm.get_profile(acme["id"])["pan"], "AAAAA1111A")

        # Verify uploaded file exists on target
        _, dst_uploads, _, _ = self.dst_cm.get_client_paths(acme["id"])
        self.assertTrue((dst_uploads / "acme_stmt.csv").exists())

    def test_overwrite_all_replaces_entire_workspace(self) -> None:
        acme = self.src_cm.create_client(name="Acme Corp")
        self.dst_cm.create_client(name="Unrelated Local")

        _, zip_bytes = export_backup(self.src_cm, scope="all")
        res = import_backup(zip_bytes, self.dst_cm, mode="overwrite_all")
        self.assertTrue(res["ok"])
        self.assertEqual([c["id"] for c in self.dst_cm.list_clients()], [acme["id"]])

    def test_linked_folder_statements_are_bundled_and_relinked(self) -> None:
        # Place statement file in external linked_folder
        linked_file = self.linked_dir / "external_stmt.csv"
        linked_file.write_text("date,particulars,withdrawal,deposit,balance\n", encoding="utf-8")
        st = linked_file.stat()

        c = self.src_cm.create_client(name="Linked Client", linked_folders=[str(self.linked_dir)])
        store = WorkspaceStore(self.src_cm.get_client_db_path(c["id"]))
        store.upsert_statement(
            _make_dummy_statement("external_stmt.csv", str(linked_file), amount="2500.00"),
            "sha_ext",
            st.st_size,
            st.st_mtime_ns,
            "hash_ext",
        )

        _, zip_bytes = export_backup(self.src_cm, scope="client", client_id=c["id"], bundle_linked_folders=True)

        # Delete the original external folder to simulate moving to another PC
        shutil.rmtree(self.linked_dir)

        res = import_backup(zip_bytes, self.dst_cm, mode="overwrite_matching")
        self.assertTrue(res["ok"])

        _, dst_uploads, _, _ = self.dst_cm.get_client_paths(c["id"])
        bundled = dst_uploads / "external_stmt.csv"
        self.assertTrue(bundled.exists())
        self.assertEqual(self.dst_cm.get_profile(c["id"])["linked_folders"], [])

        # Confirm DB statement was relinked to target uploads/ and matches mtime/size
        dst_store = WorkspaceStore(self.dst_cm.get_client_db_path(c["id"]))
        dst_st = bundled.stat()
        cached = dst_store.get_statement_if_fresh("external_stmt.csv", dst_st.st_size, dst_st.st_mtime_ns, "hash_ext", False)
        self.assertIsNotNone(cached)
        self.assertEqual(cached.reconciliation.txn_count, 1)

    def test_portable_vault_roundtrip_and_wrong_passphrase_safety(self) -> None:
        c = self.src_cm.create_client(name="Vault Client")
        _, _, _, src_vault_path = self.src_cm.get_client_paths(c["id"])
        PasswordVault(src_vault_path).save_password("HDFC Statement", "Secret#2026")

        # Existing client on destination with remark we must preserve if restore fails
        dc = self.dst_cm.create_client(name="Vault Client")
        dst_store = WorkspaceStore(self.dst_cm.get_client_db_path(dc["id"]))
        dst_store.set_party_remark("KEEP ME", "Do not lose on wrong password")

        _, zip_bytes = export_backup(
            self.src_cm,
            scope="client",
            client_id=c["id"],
            include_vault=True,
            passphrase="my-strong-passphrase",
        )

        # Wrong passphrase must fail without overwriting target data
        with self.assertRaises(ValueError):
            import_backup(zip_bytes, self.dst_cm, mode="overwrite_matching", passphrase="wrong-password")
        self.assertEqual(
            WorkspaceStore(self.dst_cm.get_client_db_path(dc["id"])).load_workspace_state()["party_remarks"].get("KEEP ME"),
            "Do not lose on wrong password",
        )

        # Right passphrase restores vault entries cleanly
        res = import_backup(zip_bytes, self.dst_cm, mode="overwrite_matching", passphrase="my-strong-passphrase")
        self.assertTrue(res["vault_restored"])
        _, _, _, dst_vault_path = self.dst_cm.get_client_paths(dc["id"])
        self.assertIn("Secret#2026", PasswordVault(dst_vault_path).get_passwords())

    def test_single_client_create_new_mode(self) -> None:
        c = self.src_cm.create_client(name="Alpha Co")
        self.dst_cm.create_client(name="Alpha Co")

        _, zip_bytes = export_backup(self.src_cm, scope="client", client_id=c["id"])
        res = import_backup(zip_bytes, self.dst_cm, mode="create_new")
        self.assertTrue(res["ok"])
        self.assertEqual(len(self.dst_cm.list_clients()), 2)
        self.assertNotEqual(res["imported_clients"][0], c["id"])

    def test_rejects_zip_slip_and_corrupt_archive(self) -> None:
        with self.assertRaises(ValueError):
            inspect_backup(b"not a zip file", self.dst_cm)

        evil_buf = io.BytesIO()
        with zipfile.ZipFile(evil_buf, "w") as zf:
            zf.writestr("../escape.txt", "pwned")
            zf.writestr(
                "manifest.json",
                json.dumps({"format": "ledgerlens_backup", "format_version": 1, "schema_version": 1, "clients": [{"id": "x"}]}),
            )
        with self.assertRaises(ValueError):
            inspect_backup(evil_buf.getvalue(), self.dst_cm)

    def test_api_export_inspect_import_roundtrip(self) -> None:
        from urllib.parse import urlencode

        src_ws = create_workspace(data_dir=self.src_dir, clean_start=True)
        src_app = create_app(src_ws)
        c = src_ws.cm.create_client(name="API Client")
        src_ws.load_active_client(force_reload=True)
        src_ws.store.set_party_remark("VENDOR X", "API Backup Test")

        # Call export handler via WSGI environ
        def _wsgi_call(app, method: str, path: str, body: bytes = b"", content_type: str = ""):
            status_holder = {}
            headers_holder = {}

            def start_response(status, headers, exc_info=None):
                status_holder["status"] = status
                headers_holder["headers"] = dict(headers)

            environ = {
                "REQUEST_METHOD": method,
                "PATH_INFO": path,
                "QUERY_STRING": "",
                "CONTENT_LENGTH": str(len(body)),
                "CONTENT_TYPE": content_type,
                "wsgi.input": io.BytesIO(body),
                "wsgi.errors": io.StringIO(),
                "wsgi.version": (1, 0),
                "wsgi.url_scheme": "http",
                "SERVER_NAME": "127.0.0.1",
                "SERVER_PORT": "8765",
            }
            chunks = b"".join(app(environ, start_response))
            return int(status_holder["status"].split()[0]), headers_holder["headers"], chunks

        def _multipart(file_bytes: bytes, filename: str, fields: dict[str, str]):
            boundary = "----LLTestBoundary7MA4YWxkTrZu0gW"
            parts = []
            for k, v in fields.items():
                parts.append(
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8")
                )
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
                f"Content-Type: application/zip\r\n\r\n".encode("utf-8")
                + file_bytes
                + b"\r\n"
            )
            parts.append(f"--{boundary}--\r\n".encode("utf-8"))
            return b"".join(parts), f"multipart/form-data; boundary={boundary}"

        code, headers, zip_bytes = _wsgi_call(
            src_app,
            "POST",
            "/api/backup/export",
            json.dumps({"scope": "all"}).encode("utf-8"),
            "application/json",
        )
        self.assertEqual(code, 200)
        self.assertIn("application/zip", headers.get("Content-Type", ""))

        dst_ws = create_workspace(data_dir=self.dst_dir, clean_start=True)
        dst_app = create_app(dst_ws)

        mp_body, mp_ct = _multipart(zip_bytes, "backup.zip", {})
        code, _, raw = _wsgi_call(dst_app, "POST", "/api/backup/inspect", mp_body, mp_ct)
        self.assertEqual(code, 200)
        info = json.loads(raw.decode("utf-8"))
        self.assertEqual(info["clients"][0]["id"], c["id"])

        mp_body2, mp_ct2 = _multipart(zip_bytes, "backup.zip", {"mode": "overwrite_matching"})
        code, _, raw = _wsgi_call(dst_app, "POST", "/api/backup/import", mp_body2, mp_ct2)
        self.assertEqual(code, 200)
        res = json.loads(raw.decode("utf-8"))
        self.assertTrue(res["ok"])
        self.assertEqual(dst_ws.state["party_remarks"].get("VENDOR X"), "API Backup Test")


if __name__ == "__main__":
    unittest.main()
