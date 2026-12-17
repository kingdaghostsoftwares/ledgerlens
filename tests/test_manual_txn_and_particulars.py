"""Tests for manual missing-row insertion, particulars editing/reset, SQLite v3 migration, and exports."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from wsgiref.simple_server import make_server

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_mod
from workspace.store import SCHEMA_VERSION, WorkspaceStore


def _upload_csv(base: str, fname: str, csv_bytes: bytes) -> dict:
    boundary = "----BoundaryManualTxnTest"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{fname}"\r\n'
        f"Content-Type: text/csv\r\n\r\n"
    ).encode("utf-8") + csv_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        f"{base}/api/upload",
        data=body,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


class TestManualTxnAndParticulars(unittest.TestCase):
    """End-to-end API, SQLite persistence/migration, and export tests for Add Row & Edit Particulars."""

    def test_add_missing_row_heals_gap_and_persists_across_restart_and_reparse(self) -> None:
        # Row 2 (02-04-2025, Withdrawal 250 -> Bal 1250) was missed between Row 1 (1500) and Row 3 (1450 after +200 deposit).
        csv_data = (
            "Date,Particulars,Withdrawal,Deposit,Balance\n"
            "01-04-2025,NEFT/CR/1001/ALPHA TRADERS,,1500.00,1500.00\n"
            "03-04-2025,IMPS/CR/1003/BETA SUPPLIERS,,200.00,1450.00\n"
        ).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            bottle_app = app_mod.create_app(ws)
            srv = make_server("127.0.0.1", 0, bottle_app)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            try:
                _, cr = _http_json(
                    f"{base}/api/clients",
                    "POST",
                    {"name": "Manual Row Test", "default_home_branch": "SHILLONG"},
                )
                cid = cr["profile"]["id"]
                _upload_csv(base, "gap_stmt.csv", csv_data)

                _, st0 = _http_json(f"{base}/api/state?scope=all")
                self.assertFalse(st0["all_verified"])
                self.assertEqual(st0["mismatch_total"], 1)
                self.assertEqual(st0["statements"][0]["txn_count"], 2)

                _, rows_res = _http_json(f"{base}/api/statement/rows?file=" + urllib.parse.quote("gap_stmt.csv"))
                self.assertEqual(len(rows_res["rows"]), 2)
                row1_id = rows_res["rows"][0]["txn_id"]

                # Insert missing 250.00 withdrawal after Row 1
                _, add_res = _http_json(
                    f"{base}/api/transaction/add?scope=all&include_state=1",
                    "POST",
                    {
                        "source_file": "gap_stmt.csv",
                        "date": "2025-04-02",
                        "insert_after_txn_id": row1_id,
                        "txn_type": "WITHDRAWAL",
                        "amount": "250.00",
                        "particulars": "NEFT/DR/1002/GAMMA LOGISTICS",
                        "chq_no": "9981",
                        "recalc_balance": True,
                        "cascade_balance": False,
                        "remark": "Missing row inserted from PDF",
                    },
                )
                self.assertTrue(add_res["ok"])
                manual_id = add_res["txn_id"]
                st1 = add_res["state"]
                self.assertTrue(st1["all_verified"])
                self.assertEqual(st1["mismatch_total"], 0)
                self.assertEqual(st1["statements"][0]["txn_count"], 3)
                self.assertIn("Human-Edited", st1["statements"][0]["verification_mode"])
                self.assertEqual(st1["kpis"]["txn_count"], 3)
                self.assertAlmostEqual(st1["kpis"]["total_withdrawals"], 250.0)
                self.assertAlmostEqual(st1["kpis"]["total_deposits"], 1700.0)

                # Verify row order, auto-classified channel/party, and badges via /api/transactions
                _, tx_list = _http_json(f"{base}/api/transactions?scope=all")
                self.assertEqual(tx_list["total"], 3)
                items = tx_list["items"]
                self.assertEqual([x["balance"] for x in items], [1500.0, 1250.0, 1450.0])
                added_item = items[1]
                self.assertTrue(added_item["is_manual_row"])
                self.assertTrue(added_item["is_manually_edited"])
                self.assertEqual(added_item["channel"], "NEFT")
                self.assertEqual(added_item["party_name"], "GAMMA LOGISTICS")
                self.assertEqual(added_item["chq_no"], "9981")

                # Edit the manual row's particulars and amount -> cascade updates following row too
                _, ed_res = _http_json(
                    f"{base}/api/transaction/override?scope=all&include_state=1",
                    "POST",
                    {
                        "txn_id": manual_id,
                        "date": "2025-04-02",
                        "txn_type": "WITHDRAWAL",
                        "amount": "250.00",
                        "particulars": "RTGS/DR/1002/DELTA DISTRIBUTORS",
                        "chq_no": "9982",
                        "party_name": "",
                        "entity_group": "",
                        "remark": "Fixed manual narration",
                        "recalc_balance": True,
                        "cascade_balance": True,
                    },
                )
                self.assertTrue(ed_res["state"]["all_verified"])
                _, tx_after_ed = _http_json(f"{base}/api/transactions?scope=all")
                self.assertEqual(tx_after_ed["items"][1]["party_name"], "DELTA DISTRIBUTORS")
                self.assertEqual(tx_after_ed["items"][1]["channel"], "RTGS")
                self.assertEqual(tx_after_ed["items"][1]["chq_no"], "9982")

                # Verify Excel & CSV exports include the manual row
                with urllib.request.urlopen(f"{base}/api/export/csv?scope=all&dataset=ledger") as r:
                    csv_out = r.read().decode("utf-8-sig")
                self.assertIn("RTGS/DR/1002/DELTA DISTRIBUTORS", csv_out)
                self.assertIn("DELTA DISTRIBUTORS", csv_out)

                with urllib.request.urlopen(f"{base}/api/export/excel?scope=all") as r:
                    wb = openpyxl.load_workbook(io.BytesIO(r.read()))
                all_txt = "\n".join(str(c.value or "") for row in wb["Cleaned_Master_Ledger"].iter_rows() for c in row)
                self.assertIn("DELTA DISTRIBUTORS", all_txt)

                # Verify re-parsing/re-upserting statements in SQLite does NOT wipe manual_transactions!
                ws_re = app_mod.create_workspace(data_dir=td, clean_start=True)
                self.assertEqual(ws_re.client_id, cid)
                raw_st = ws_re.statements[0]
                _, uploads_dir, _, _ = ws_re.cm.get_client_paths(cid)
                csv_path = uploads_dir / "gap_stmt.csv"
                st_stat = csv_path.stat()
                ws_re.store.upsert_statement(raw_st, "dummysha", st_stat.st_size, st_stat.st_mtime_ns, "")
                ws_re.invalidate_cache(full=True)
                re_txns = ws_re.get_cleaned_transactions()
                self.assertEqual(len(re_txns), 3)
                self.assertTrue(any(t.is_manual_row and t.party_name == "DELTA DISTRIBUTORS" for t in re_txns))

                # Delete manual row via API -> reverts statement back to 2 rows and 1 mismatch
                _, del_res = _http_json(
                    f"{base}/api/transaction/manual/{urllib.parse.quote(manual_id)}?scope=all&include_state=1",
                    "DELETE",
                )
                self.assertTrue(del_res["ok"])
                self.assertEqual(del_res["state"]["statements"][0]["txn_count"], 2)
                self.assertFalse(del_res["state"]["all_verified"])
                self.assertEqual(del_res["state"]["mismatch_total"], 1)

                # Re-add manual row then delete statement -> manual_transactions table must also be cleaned up
                _http_json(
                    f"{base}/api/transaction/add",
                    "POST",
                    {
                        "source_file": "gap_stmt.csv",
                        "date": "2025-04-02",
                        "txn_type": "WITHDRAWAL",
                        "amount": "250.00",
                        "particulars": "TEMP MANUAL ROW",
                    },
                )
                req_del_file = urllib.request.Request(f"{base}/api/files/gap_stmt.csv", method="DELETE")
                with urllib.request.urlopen(req_del_file) as r:
                    self.assertEqual(r.status, 200)
                con = sqlite3.connect(str(Path(td) / "clients" / cid / "workspace.db"))
                man_cnt = con.execute("SELECT COUNT(*) FROM manual_transactions").fetchone()[0]
                con.close()
                self.assertEqual(man_cnt, 0)
            finally:
                srv.shutdown()

    def test_edit_parsed_particulars_reclassifies_exports_and_resets(self) -> None:
        csv_data = (
            "Date,Particulars,Withdrawal,Deposit,Balance\n"
            "05-04-2025,GARBLED OCR TEXT XYZ,5000.00,,5000.00\n"
        ).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            bottle_app = app_mod.create_app(ws)
            srv = make_server("127.0.0.1", 0, bottle_app)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            try:
                _http_json(f"{base}/api/clients", "POST", {"name": "Particulars Edit Co"})
                _upload_csv(base, "ocr_fix.csv", csv_data)

                _, tx0 = _http_json(f"{base}/api/transactions?scope=all")
                row = tx0["items"][0]
                self.assertEqual(row["particulars"], "GARBLED OCR TEXT XYZ")
                self.assertEqual(row["original_particulars"], "GARBLED OCR TEXT XYZ")

                # Fix garbled particulars with blank party/group -> auto-reclassifies from cleaned narration
                _, ov = _http_json(
                    f"{base}/api/transaction/override?scope=all&include_state=1",
                    "POST",
                    {
                        "txn_id": row["txn_id"],
                        "particulars": "NEFT/DR/555111/SUNRISE BUILDERS",
                        "party_name": "",
                        "entity_group": "",
                        "remark": "Corrected garbled OCR",
                        "txn_type": "WITHDRAWAL",
                        "amount": "5000.00",
                    },
                )
                self.assertTrue(ov["ok"])
                _, tx1 = _http_json(f"{base}/api/transactions?scope=all")
                fixed = tx1["items"][0]
                self.assertEqual(fixed["particulars"], "NEFT/DR/555111/SUNRISE BUILDERS")
                self.assertEqual(fixed["original_particulars"], "GARBLED OCR TEXT XYZ")
                self.assertEqual(fixed["party_name"], "SUNRISE BUILDERS")
                self.assertEqual(fixed["channel"], "NEFT")
                self.assertTrue(fixed["is_manually_edited"])

                # CSV export includes edited particulars
                with urllib.request.urlopen(f"{base}/api/export/csv?scope=all&dataset=ledger") as r:
                    csv_out = r.read().decode("utf-8-sig")
                self.assertIn("NEFT/DR/555111/SUNRISE BUILDERS", csv_out)

                # Reset to original restores original parsed text & classification
                _http_json(
                    f"{base}/api/transaction/override?scope=all&include_state=1",
                    "POST",
                    {"txn_id": row["txn_id"], "reset": True},
                )
                _, tx2 = _http_json(f"{base}/api/transactions?scope=all")
                restored = tx2["items"][0]
                self.assertEqual(restored["particulars"], "GARBLED OCR TEXT XYZ")
                self.assertFalse(restored["is_manually_edited"])
            finally:
                srv.shutdown()

    def test_v2_to_v3_sqlite_migration_preserves_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "workspace.db"
            con = sqlite3.connect(str(db_path))
            con.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO meta VALUES ('schema_version', '2');
                CREATE TABLE txn_overrides (
                    txn_id TEXT PRIMARY KEY,
                    party_name TEXT NOT NULL DEFAULT '',
                    entity_group TEXT NOT NULL DEFAULT '',
                    remark TEXT NOT NULL DEFAULT '',
                    txn_type TEXT NOT NULL DEFAULT '',
                    amount TEXT NOT NULL DEFAULT '',
                    recalc_balance INTEGER NOT NULL DEFAULT 0,
                    cascade_balance INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO txn_overrides VALUES ('tx_legacy', 'OLD PARTY', 'THIRD_PARTY', 'v2 note', '', '', 0, 0, '2026-01-01');
                """
            )
            con.commit()
            con.close()

            store = WorkspaceStore(db_path)
            st = store.load_workspace_state()
            self.assertIn("tx_legacy", st["txn_overrides"])
            self.assertEqual(st["txn_overrides"]["tx_legacy"]["party_name"], "OLD PARTY")
            self.assertEqual(st["manual_transactions"], [])

            con2 = sqlite3.connect(str(db_path))
            ver = int(con2.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0])
            cols = {r[1] for r in con2.execute("PRAGMA table_info(txn_overrides)").fetchall()}
            con2.close()
            self.assertEqual(ver, SCHEMA_VERSION)
            self.assertIn("particulars", cols)


if __name__ == "__main__":
    unittest.main()
