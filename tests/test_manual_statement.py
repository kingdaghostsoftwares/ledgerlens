"""Tests for creating, editing, persisting, reconciling, exporting, and deleting manual statements."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from wsgiref.simple_server import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_mod


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestManualStatementBuilder(unittest.TestCase):
    def test_create_persist_reload_update_rename_and_delete_manual_statement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            prof = ws.cm.create_client("Apex Client", default_home_branch="SHILLONG")
            ws.cm.set_active_client(prof["id"])
            ws.load_active_client()

            bottle_app = app_mod.create_app(ws)
            httpd = make_server("127.0.0.1", 0, bottle_app)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                payload = {
                    "statement_name": "IDFC Manual 25-26",
                    "start_date": "2025-04-01",
                    "end_date": "2026-03-31",
                    "account_no": "10012345678",
                    "account_holder": "RIVERBANK TRADERS",
                    "bank_name": "IDFC FIRST Bank",
                    "branch": "SHILLONG",
                    "account_type": "SAVINGS",
                    "opening_balance": "10000.00",
                    "balance_mode": "standard",
                    "rows": [
                        {
                            "date": "2025-04-05",
                            "particulars": "NEFT/1001/ALPHA SUPPLIERS",
                            "withdrawal": "2500.00",
                            "deposit": "",
                            "balance_overridden": False,
                        },
                        {
                            "date": "2025-04-10",
                            "particulars": "BY CASH BR:SHILLONG",
                            "withdrawal": "",
                            "deposit": "5000.00",
                            "balance_overridden": False,
                        },
                        {
                            "date": "2025-04-15",
                            "particulars": "MONTHLY SAVINGS INTEREST CREDIT",
                            "withdrawal": "",
                            "deposit": "150.00",
                            "balance_overridden": False,
                        },
                        {
                            "date": "2025-04-20",
                            "particulars": "IMPS/2002/RIVERBANK TRADERS",
                            "withdrawal": "1000.00",
                            "deposit": "",
                            "balance_overridden": False,
                        },
                    ],
                }
                status, res = _http_json(f"{base}/api/statement/manual?include_state=1", "POST", payload)
                self.assertEqual(status, 200)
                self.assertTrue(res["ok"])
                st = res["state"]
                self.assertEqual(len(st["statements"]), 1)
                stmt = st["statements"][0]
                self.assertTrue(stmt["is_manual"])
                self.assertTrue(stmt["is_verified"])
                self.assertEqual(stmt["source_file"], "IDFC Manual 25-26")
                self.assertEqual(stmt["bank_name"], "IDFC FIRST Bank")
                self.assertEqual(stmt["account_no"], "10012345678")
                self.assertEqual(stmt["account_holder"], "RIVERBANK TRADERS")
                self.assertEqual(stmt["home_branch"], "SHILLONG")
                self.assertEqual(stmt["period_from"], "01-04-2025")
                self.assertEqual(stmt["period_to"], "31-03-2026")
                self.assertAlmostEqual(stmt["brought_forward"], 10000.0)
                self.assertAlmostEqual(stmt["closing_balance"], 11650.0)
                self.assertAlmostEqual(stmt["computed_withdrawals"], 3500.0)
                self.assertAlmostEqual(stmt["computed_deposits"], 5150.0)

                # Verify classification & analytics ran automatically
                self.assertEqual(st["transaction_total"], 4)
                self.assertAlmostEqual(st["cash_summary"]["home_total"], 5000.0)
                parties = {p["party_name"]: p for p in st["party_tallies"]}
                self.assertIn("ALPHA SUPPLIERS", parties)
                self.assertEqual(parties["ALPHA SUPPLIERS"]["entity_group"], "THIRD_PARTY")

                # Verify SQLite persistence survives a fresh workspace reload (no disk file needed)
                ws_reloaded = app_mod.create_workspace(data_dir=td, clean_start=False)
                self.assertEqual(len(ws_reloaded.statements), 1)
                self.assertEqual(ws_reloaded.statements[0].metadata.source_file, "IDFC Manual 25-26")
                self.assertEqual(len(ws_reloaded.statements[0].transactions), 4)

                # Verify GET manual statement endpoint returns editable payload
                enc_name = urllib.parse.quote("IDFC Manual 25-26")
                st_get, got = _http_json(f"{base}/api/statement/manual/{enc_name}")
                self.assertEqual(st_get, 200)
                self.assertEqual(got["statement"]["statement_name"], "IDFC Manual 25-26")
                self.assertEqual(len(got["statement"]["rows"]), 4)
                self.assertEqual(got["statement"]["rows"][3]["balance"], "11650.00")

                # Update + rename + override Row 2 balance (should flag mismatch & cascade Row 3-4)
                payload["statement_name"] = "IDFC Renamed 25-26"
                payload["rows"][1]["balance_overridden"] = True
                payload["rows"][1]["balance"] = "13000.00"
                st_put, upd = _http_json(f"{base}/api/statement/manual/{enc_name}?include_state=1", "PUT", payload)
                self.assertEqual(st_put, 200)
                upd_stmt = upd["state"]["statements"][0]
                self.assertEqual(upd_stmt["source_file"], "IDFC Renamed 25-26")
                self.assertFalse(upd_stmt["is_verified"])
                self.assertEqual(len(upd_stmt["balance_errors"]), 1)
                self.assertAlmostEqual(upd_stmt["closing_balance"], 12150.0)

                # Exports work seamlessly on manual statements
                with urllib.request.urlopen(f"{base}/api/export/excel", timeout=30) as eresp:
                    self.assertEqual(eresp.status, 200)
                    self.assertGreater(len(eresp.read()), 2000)

                # Delete via standard DELETE /api/files/<name>
                enc_new = urllib.parse.quote("IDFC Renamed 25-26")
                st_del, dres = _http_json(f"{base}/api/files/{enc_new}", "DELETE")
                self.assertEqual(st_del, 200)
                self.assertTrue(dres["ok"])
                self.assertEqual(len(ws.statements), 0)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_manual_statement_liability_positive_and_duplicate_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            prof = ws.cm.create_client("Beta Traders", default_home_branch="SHILLONG")
            ws.cm.set_active_client(prof["id"])
            ws.load_active_client()

            bottle_app = app_mod.create_app(ws)
            httpd = make_server("127.0.0.1", 0, bottle_app)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                payload = {
                    "statement_name": "OD Manual",
                    "account_no": "99887766",
                    "account_holder": "Beta Traders",
                    "bank_name": "HDFC Bank",
                    "branch": "SHILLONG",
                    "account_type": "OD",
                    "opening_balance": "50000.00",
                    "balance_mode": "liability_positive",
                    "rows": [
                        {"date": "2025-05-01", "particulars": "NEFT/VENDOR A", "withdrawal": "10000.00", "deposit": ""},
                        {"date": "2025-05-02", "particulars": "BY TRANSFER", "withdrawal": "", "deposit": "15000.00"},
                    ],
                }
                status, res = _http_json(f"{base}/api/statement/manual?include_state=1", "POST", payload)
                self.assertEqual(status, 200)
                stmt = res["state"]["statements"][0]
                self.assertEqual(stmt["account_type"], "OD")
                self.assertEqual(stmt["balance_mode"], "liability_positive")
                self.assertTrue(stmt["is_verified"])
                self.assertAlmostEqual(stmt["closing_balance"], -45000.0)

                dup_status, _ = _http_json(f"{base}/api/statement/manual", "POST", payload)
                self.assertEqual(dup_status, 409)
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
