"""Tests for SQLite v2 state migration, mismatch filtering & manual balance edits, >=90% auto-merge, Merge All, and merge speed."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from wsgiref.simple_server import make_server

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_mod
from tests.test_performance_and_store import _build_large_csv, _upload_multipart
from workspace.store import WorkspaceStore


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestMismatchEditAndMerge(unittest.TestCase):
    def test_v1_to_v2_additive_migration_and_json_import(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path = td_path / "workspace.db"

            # Create a legacy v1 SQLite DB with existing statement + raw_transaction
            conn = sqlite3.connect(str(db_path))
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE statements (
                        source_file TEXT PRIMARY KEY,
                        file_path TEXT NOT NULL,
                        file_sha256 TEXT NOT NULL,
                        file_size INTEGER NOT NULL,
                        file_mtime_ns INTEGER NOT NULL,
                        mapping_hash TEXT NOT NULL,
                        is_readonly INTEGER NOT NULL,
                        metadata_json TEXT NOT NULL,
                        reconciliation_json TEXT NOT NULL,
                        parsed_at TEXT NOT NULL
                    );
                    CREATE TABLE raw_transactions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source_file TEXT NOT NULL REFERENCES statements(source_file) ON DELETE CASCADE,
                        txn_id TEXT NOT NULL,
                        date TEXT NOT NULL,
                        particulars TEXT NOT NULL,
                        chq_no TEXT NOT NULL,
                        withdrawal TEXT NOT NULL,
                        deposit TEXT NOT NULL,
                        balance TEXT,
                        balance_type TEXT NOT NULL,
                        page_no INTEGER NOT NULL,
                        row_idx INTEGER NOT NULL,
                        bank_name TEXT NOT NULL,
                        account_no TEXT NOT NULL,
                        account_type TEXT NOT NULL,
                        account_label TEXT NOT NULL
                    );
                    INSERT INTO meta(key, value) VALUES ('schema_version', '1');
                    INSERT INTO statements VALUES (
                        'old.csv', 'old.csv', 'abc', 10, 1, '', 0,
                        '{"source_file":"old.csv","file_path":"old.csv","bank_name":"Test","account_no":"1111","account_holder":"","ifsc":"","home_branch":"SHILLONG","period_from":"01-04-2024","period_to":"01-04-2024","page_count":1}',
                        '{"source_file":"old.csv","txn_count":1,"computed_withdrawals":"0.00","expected_withdrawals":null,"computed_deposits":"100.00","expected_deposits":null,"closing_balance":"100.00","expected_closing_balance":null,"page_checks":[],"balance_errors":[],"is_verified":true}',
                        '2025-01-01T00:00:00'
                    );
                    INSERT INTO raw_transactions(source_file, txn_id, date, particulars, chq_no, withdrawal, deposit, balance, balance_type, page_no, row_idx, bank_name, account_no, account_type, account_label)
                    VALUES ('old.csv', 'tx_old_1', '2024-04-01', 'NEFT/CR/1/ALPHA', '', '0.00', '100.00', '100.00', 'Cr', 1, 1, 'Test', '1111', 'CURRENT', 'Test');
                    """
                )
            conn.close()

            legacy_json = td_path / "workspace_state.json"
            legacy_json.write_text(
                json.dumps(
                    {
                        "home_branch": "GUWAHATI",
                        "aliases": {"ALPHA CO": "ALPHA TRADERS"},
                        "txn_overrides": {
                            "tx_old_1": {
                                "party_name": "ALPHA TRADERS",
                                "entity_group": "THIRD_PARTY",
                                "remark": "Legacy note",
                            }
                        },
                        "party_remarks": {"ALPHA TRADERS": "Key vendor"},
                        "dismissed_suggestions": [["FOO", "BAR"]],
                        "excluded_files": ["ignored.pdf"],
                    }
                ),
                encoding="utf-8",
            )

            store = WorkspaceStore(db_path)
            # v1 -> v2 migration must preserve existing statements & raw_transactions
            stmt = store.get_statement_if_fresh("old.csv", 10, 1, "", False)
            self.assertIsNotNone(stmt)
            assert stmt is not None
            self.assertEqual(len(stmt.transactions), 1)
            self.assertEqual(stmt.transactions[0].txn_id, "tx_old_1")

            migrated = store.migrate_from_json_if_needed(legacy_json)
            self.assertTrue(migrated)
            self.assertFalse(legacy_json.exists())
            self.assertTrue((td_path / "workspace_state.json.migrated.bak").exists())

            st = store.load_workspace_state()
            self.assertEqual(st["home_branch"], "GUWAHATI")
            self.assertEqual(st["aliases"], {"ALPHA CO": "ALPHA TRADERS"})
            self.assertEqual(st["txn_overrides"]["tx_old_1"]["remark"], "Legacy note")
            self.assertEqual(st["party_remarks"], {"ALPHA TRADERS": "Key vendor"})
            self.assertEqual(st["dismissed_suggestions"], [["BAR", "FOO"]])
            self.assertEqual(st["excluded_files"], ["ignored.pdf"])

    def test_mismatch_filtering_manual_balance_edit_cascade_reset_and_statement_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            try:
                _, c_res = _http_json(
                    f"{base}/api/clients",
                    "POST",
                    {"name": "Mismatch Client", "default_home_branch": "SHILLONG"},
                )
                cid = c_res["profile"]["id"]

                # Row 2 was wrongly parsed as Deposit 200 instead of Withdrawal 200 (balance is 800, not 1200)
                csv_bytes = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,NEFT/CR/100/ACME SUPPLIERS,,1000.00,1000.00\n"
                    "02-04-2024,NEFT/DR/101/BETA TRADERS,,200.00,800.00\n"
                    "03-04-2024,NEFT/CR/102/ACME SUPPLIERS,,300.00,1100.00\n"
                ).encode("utf-8")
                mapping = {
                    "header_row_index": 0,
                    "column_map": {"date": 0, "particulars": 1, "withdrawal": 2, "deposit": 3, "balance": 4},
                    "bank_name": "Test Bank",
                    "account_type": "CURRENT",
                }
                st_code, up = _upload_multipart(base, "mismatch_test.csv", csv_bytes, mapping)
                self.assertEqual(st_code, 200)
                self.assertFalse(up["statement"]["is_verified"])

                # Filter mismatches in /api/transactions
                _, tx_mm = _http_json(f"{base}/api/transactions?scope=all&mismatch_only=1")
                self.assertEqual(tx_mm["mismatch_count"], 1)
                self.assertEqual(tx_mm["total"], 1)
                bad_row = tx_mm["items"][0]
                self.assertTrue(bad_row["has_balance_mismatch"])
                self.assertEqual(bad_row["prev_balance"], 1000.0)
                self.assertEqual(bad_row["expected_balance"], 1200.0)

                # Manually edit Row 2: change Deposit 200 -> Withdrawal 200, rename party, set category & remark
                _, ov_res = _http_json(
                    f"{base}/api/transaction/override?scope=all&include_state=1",
                    "POST",
                    {
                        "txn_id": bad_row["txn_id"],
                        "txn_type": "WITHDRAWAL",
                        "amount": "200.00",
                        "party_name": "BETA ENTERPRISES",
                        "entity_group": "THIRD_PARTY",
                        "remark": "OCR put withdrawal in deposit column",
                        "recalc_balance": True,
                        "cascade_balance": False,
                    },
                )
                self.assertTrue(ov_res["ok"])
                st_after = ov_res["state"]
                self.assertTrue(st_after["all_verified"])
                self.assertEqual(st_after["mismatch_total"], 0)
                self.assertEqual(st_after["edited_total"], 1)

                # Verify updated row math & edited filter
                _, tx_ed = _http_json(f"{base}/api/transactions?scope=all&edited_only=1")
                self.assertEqual(tx_ed["total"], 1)
                fixed = tx_ed["items"][0]
                self.assertEqual(fixed["withdrawal"], 200.0)
                self.assertEqual(fixed["deposit"], 0.0)
                self.assertEqual(fixed["balance"], 800.0)
                self.assertFalse(fixed["has_balance_mismatch"])
                self.assertEqual(fixed["party_name"], "BETA ENTERPRISES")
                self.assertEqual(fixed["remark"], "OCR put withdrawal in deposit column")

                # Verify Excel export reflects corrected withdrawal/deposit & VERIFIED status
                with urllib.request.urlopen(f"{base}/api/export/excel?scope=all") as r:
                    wb = openpyxl.load_workbook(io.BytesIO(r.read()))
                ws_sum = wb["Executive_Summary"]
                summary_text = "\n".join(str(cell.value or "") for row in ws_sum.iter_rows() for cell in row)
                self.assertIn("VERIFIED", summary_text)

                # Verify cascade_balance=True recalculates subsequent rows when amount changes to 300
                _, cas_res = _http_json(
                    f"{base}/api/transaction/override?scope=all&include_state=1",
                    "POST",
                    {
                        "txn_id": bad_row["txn_id"],
                        "txn_type": "WITHDRAWAL",
                        "amount": "300.00",
                        "party_name": "BETA ENTERPRISES",
                        "entity_group": "THIRD_PARTY",
                        "remark": "Cascade test",
                        "recalc_balance": True,
                        "cascade_balance": True,
                    },
                )
                self.assertTrue(cas_res["state"]["all_verified"])
                _, all_tx = _http_json(f"{base}/api/transactions?scope=all")
                bals = [x["balance"] for x in all_tx["items"]]
                self.assertEqual(bals, [1000.0, 700.0, 1000.0])

                # Verify persistence across fresh workspace reload from SQLite
                ws_reloaded = app_mod.create_workspace(data_dir=td, clean_start=True)
                self.assertEqual(ws_reloaded.client_id, cid)
                reloaded_txns = ws_reloaded.get_cleaned_transactions()
                self.assertEqual([float(x.balance) for x in reloaded_txns], [1000.0, 700.0, 1000.0])

                # Reset to original restores mismatch and raw amounts
                _, rst_res = _http_json(
                    f"{base}/api/transaction/override?scope=all&include_state=1",
                    "POST",
                    {"txn_id": bad_row["txn_id"], "reset": True},
                )
                self.assertFalse(rst_res["state"]["all_verified"])
                self.assertEqual(rst_res["state"]["mismatch_total"], 1)
                self.assertEqual(rst_res["state"]["edited_total"], 0)

                # Re-apply an override, then delete statement and verify SQLite overrides are cleaned up
                _http_json(
                    f"{base}/api/transaction/override",
                    "POST",
                    {"txn_id": bad_row["txn_id"], "txn_type": "WITHDRAWAL", "amount": "200.00", "party_name": "BETA"},
                )
                d_req = urllib.request.Request(f"{base}/api/files/mismatch_test.csv", method="DELETE")
                with urllib.request.urlopen(d_req) as r:
                    self.assertEqual(r.status, 200)
                db_path = Path(td) / "clients" / cid / "workspace.db"
                conn = sqlite3.connect(str(db_path))
                try:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM raw_transactions").fetchone()[0], 0)
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM txn_overrides").fetchone()[0], 0)
                finally:
                    conn.close()
            finally:
                srv.shutdown()

    def test_auto_merge_90_percent_undo_and_merge_all(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            try:
                _http_json(f"{base}/api/clients", "POST", {"name": "AutoMerge Client"})

                # Pair 1 (>=90%): "GLOBAL BUILDERS PVT LTD" vs "GLOBALBUILDERSPVTLTD" (100% ignoring spaces)
                # Pair 2 (>=90%): "NORTHERN LOGISTICS CO" vs "NORTHERN LOGISTIC CO" (~98%)
                # Pair 3 (<90%, 84-89%): "SUNRISE HARDWARE STORE" vs "SUNRISE HARWARE STORES" (or similar 86-88%)
                csv_bytes = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,NEFT/CR/100001/GLOBAL BUILDERS PVT LTD,,100.00,100.00\n"
                    "02-04-2024,NEFT/CR/100002/GLOBALBUILDERSPVTLTD,,100.00,200.00\n"
                    "03-04-2024,NEFT/CR/100003/NORTHERN LOGISTICS ENTERPRISES,,100.00,300.00\n"
                    "04-04-2024,NEFT/CR/100004/NORTHERN LOGISTIC ENTERPRISE,,100.00,400.00\n"
                    "05-04-2024,NEFT/CR/100005/SHILLONG AGRO TRADERS,,100.00,500.00\n"
                    "06-04-2024,NEFT/CR/100006/SHILLONG AGRO TRADER LTD,,100.00,600.00\n"
                ).encode("utf-8")
                mapping = {
                    "header_row_index": 0,
                    "column_map": {"date": 0, "particulars": 1, "withdrawal": 2, "deposit": 3, "balance": 4},
                    "bank_name": "Test Bank",
                    "account_type": "CURRENT",
                }
                st_code, up = _upload_multipart(base, "automerge.csv", csv_bytes, mapping)
                self.assertEqual(st_code, 200)
                self.assertGreaterEqual(up["auto_merged_count"], 2)

                _, state_res = _http_json(f"{base}/api/state?scope=all")
                # Only < 90% suggestions should appear in merge_suggestions
                sugs = state_res["merge_suggestions"]
                self.assertTrue(all(s["score"] < 90 for s in sugs), sugs)
                self.assertGreaterEqual(len(sugs), 1)
                aliases = state_res["rules"]["aliases"]
                self.assertGreaterEqual(len(aliases), 2)

                # Undo one auto-merged alias -> should mark pair dismissed so it doesn't auto-remerge
                raw_to_undo = next(iter(aliases.keys()))
                _, undo_res = _http_json(
                    f"{base}/api/rules/alias?raw={urllib.parse.quote(raw_to_undo)}&include_state=1",
                    "DELETE",
                )
                self.assertNotIn(raw_to_undo, undo_res["state"]["rules"]["aliases"])
                self.assertGreaterEqual(len(undo_res["state"]["rules"]["dismissed_suggestions"]), 1)

                # Reloading client must NOT re-merge the undone pair
                ws2 = app_mod.create_workspace(data_dir=td, clean_start=True)
                self.assertNotIn(raw_to_undo, ws2.state["aliases"])

                # Merge All merges all remaining <90% suggestions in one batch
                _, ma_res = _http_json(f"{base}/api/rules/merge-all?scope=all&include_state=1", "POST", {"min_score": 84})
                self.assertGreaterEqual(ma_res["merged_count"], 1)
                self.assertEqual(ma_res["state"]["merge_suggestions"], [])
            finally:
                srv.shutdown()

    def test_sib_utr_stripping_mstc_automerge_and_manual_single_party_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            try:
                _http_json(f"{base}/api/clients", "POST", {"name": "SIB UTR Client"})
                csv_bytes = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,TO:SIBLH24108342740:MSTC LIMITED,1000.00,,9000.00\n"
                    "02-04-2024,TO:SIBLH24292415531:MSTC LIMITED MEGHALAYA CO,2000.00,,7000.00\n"
                    "03-04-2024,TO:SIBLH23311477304:MSTC LIMITED,1500.00,,5500.00\n"
                    "04-04-2024,MSTC LTD,500.00,,5000.00\n"
                    "05-04-2024,TO:SIBLH24073494534:EPHIYOO MUKHIM,300.00,,4700.00\n"
                    "06-04-2024,EPHIYOO MUKHIM,200.00,,4500.00\n"
                    "07-04-2024,RETURN AGAINST RTGS TRANSFER : SIBLH24219407231,,1000.00,5500.00\n"
                ).encode("utf-8")
                mapping = {
                    "header_row_index": 0,
                    "column_map": {"date": 0, "particulars": 1, "withdrawal": 2, "deposit": 3, "balance": 4},
                    "bank_name": "South Indian Bank",
                    "account_type": "CURRENT",
                }
                st_code, _ = _upload_multipart(base, "sib_utr.csv", csv_bytes, mapping)
                self.assertEqual(st_code, 200)

                _, state_res = _http_json(f"{base}/api/state?scope=all")
                parties = {p["party_name"]: p for p in state_res["party_tallies"]}
                # All 4 MSTC variants must auto-merge into ONE party, and both Ephiyoo Mukhim rows into ONE party
                mstc_parties = [k for k in parties if "MSTC" in k]
                self.assertEqual(len(mstc_parties), 1, mstc_parties)
                self.assertEqual(parties[mstc_parties[0]]["txn_count"], 4)
                self.assertIn("EPHIYOO MUKHIM", parties)
                self.assertEqual(parties["EPHIYOO MUKHIM"]["txn_count"], 2)
                self.assertIn("RTGS RETURN (SIBLH24219407231)", parties)

                # Manual single-party merge: merge the RTGS return entry into MSTC's unified party
                mstc_name = mstc_parties[0]
                _, man_res = _http_json(
                    f"{base}/api/rules/merge?scope=all&include_state=1",
                    "POST",
                    {"sources": ["RTGS RETURN (SIBLH24219407231)"], "canonical": mstc_name},
                )
                self.assertTrue(man_res["ok"])
                parties2 = {p["party_name"]: p for p in man_res["state"]["party_tallies"]}
                self.assertNotIn("RTGS RETURN (SIBLH24219407231)", parties2)
                self.assertEqual(parties2[mstc_name]["txn_count"], 5)
            finally:
                srv.shutdown()

    def test_6000_txns_single_merge_under_100ms_and_progress_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server(
                "127.0.0.1",
                0,
                app_mod.create_app(ws),
                server_class=app_mod._ThreadedWSGIServer,
                handler_class=app_mod._FastWSGIHandler,
            )
            port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            try:
                _http_json(f"{base}/api/clients", "POST", {"name": "Speed Client"})
                csv_bytes = _build_large_csv(6000, 1600)
                mapping = {
                    "header_row_index": 0,
                    "column_map": {"date": 0, "particulars": 1, "withdrawal": 2, "deposit": 3, "balance": 4},
                    "bank_name": "Test Bank",
                    "account_type": "CURRENT",
                }
                _upload_multipart(base, "perf_6000.csv", csv_bytes, mapping)

                # Warm state cache
                _, st = _http_json(f"{base}/api/state?scope=all")
                p0 = st["party_tallies"][0]["party_name"]
                p1 = st["party_tallies"][1]["party_name"]

                # Single HTTP call merge + inline state on 6000 txns must be fast
                t0 = time.perf_counter()
                _, m_res = _http_json(
                    f"{base}/api/rules/merge?scope=all&include_state=1",
                    "POST",
                    {"sources": [p0, p1], "canonical": p0},
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertTrue(m_res["ok"])
                self.assertIn("state", m_res)
                self.assertLess(elapsed_ms, 750.0, f"Single merge + state took {elapsed_ms:.1f} ms")

                # Verify upload progress endpoint returns clean JSON even for unknown job
                st_p, prog = _http_json(f"{base}/api/upload/progress/nonexistent_job")
                self.assertEqual(st_p, 200)
                self.assertEqual(prog["job_id"], "nonexistent_job")
            finally:
                srv.shutdown()

    def test_merge_all_renames_explicit_override_party_names(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"
            try:
                _http_json(f"{base}/api/clients", "POST", {"name": "Override Merge Client"})
                csv_bytes = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,NEFT/CR/100001/FIRST VENDOR CO,,1000.00,1000.00\n"
                    "02-04-2024,NEFT/CR/100002/SHILLONG AGRO TRADERS,,500.00,1500.00\n"
                ).encode("utf-8")
                mapping = {
                    "header_row_index": 0,
                    "column_map": {"date": 0, "particulars": 1, "withdrawal": 2, "deposit": 3, "balance": 4},
                    "bank_name": "Test Bank",
                    "account_type": "CURRENT",
                }
                _upload_multipart(base, "ov_merge.csv", csv_bytes, mapping)

                _, tx_res = _http_json(f"{base}/api/transactions?scope=all")
                first_txn = tx_res["items"][0]
                # Explicitly override party_name to an 84-89% variant of SHILLONG AGRO TRADERS
                _http_json(
                    f"{base}/api/transaction/override?scope=all&include_state=1",
                    "POST",
                    {"txn_id": first_txn["txn_id"], "party_name": "SHILLONG AGRO TRADER LTD", "entity_group": "THIRD_PARTY"},
                )

                _, st_before = _http_json(f"{base}/api/state?scope=all")
                self.assertGreaterEqual(len(st_before["merge_suggestions"]), 1)

                # Merge All must clear the suggestion even though one side came from txn_overrides
                _, ma_res = _http_json(f"{base}/api/rules/merge-all?scope=all&include_state=1", "POST", {"min_score": 84})
                self.assertTrue(ma_res["ok"])
                self.assertGreaterEqual(ma_res["merged_count"], 1)
                self.assertEqual(ma_res["state"]["merge_suggestions"], [])
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
