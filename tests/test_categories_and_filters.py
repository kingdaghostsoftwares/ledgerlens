"""Tests for custom categories, party category rules, inline date range, amount filters, and synced header KPIs."""

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from wsgiref.simple_server import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_mod


class TestCategoriesAndFilters(unittest.TestCase):
    def _post_json(self, url: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def _put_json(self, url: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def _delete_json(self, url: str) -> tuple[int, dict]:
        req = urllib.request.Request(url, method="DELETE")
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def _get_json(self, url: str) -> dict:
        with urllib.request.urlopen(url) as r:
            return json.loads(r.read().decode("utf-8"))

    def test_categories_crud_party_precedence_filters_and_header_kpis(self):
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            try:
                # 1. Create client
                _, c_res = self._post_json(
                    f"{base}/api/clients",
                    {"name": "Filter Test Client", "holder_aliases": ["TEST HOLDER"], "default_home_branch": "SHILLONG"},
                )
                self.assertTrue(c_res["ok"])

                # 2. Seed a manual statement with Business, Family, Own Account, FD, and Bank Charges
                stmt_payload = {
                    "statement_name": "synthetic_24_25",
                    "bank_name": "Test Bank",
                    "account_no": "111122223333",
                    "account_type": "CURRENT",
                    "account_holder": "TEST HOLDER",
                    "opening_balance": "100000.00",
                    "rows": [
                        {"date": "2024-04-10", "particulars": "NEFT/CR/ACME CORP", "deposit": "50000.00", "withdrawal": "0.00"},
                        {"date": "2024-04-12", "particulars": "NEFT/DR/VENDOR ONE", "deposit": "0.00", "withdrawal": "20000.00"},
                        {"date": "2024-05-01", "particulars": "IMPS/OWN ACCOUNT TRANSFER", "deposit": "0.00", "withdrawal": "15000.00"},
                        {"date": "2024-05-05", "particulars": "UPI/MOM FAMILY", "deposit": "0.00", "withdrawal": "5000.00"},
                        {"date": "2024-05-10", "particulars": "NEFT/CR/MOM FAMILY", "deposit": "12000.00", "withdrawal": "0.00"},
                        {"date": "2024-06-01", "particulars": "SMS CHARGES", "deposit": "0.00", "withdrawal": "500.00"},
                        {"date": "2024-06-15", "particulars": "NEFT/DR/FD DEPOSIT", "deposit": "0.00", "withdrawal": "30000.00"},
                    ],
                }
                code, s_res = self._post_json(f"{base}/api/statement/manual", stmt_payload)
                self.assertEqual(code, 200)
                self.assertTrue(s_res["ok"])

                # Baseline state: ALL categories default to include_in_party_tally=True
                st = self._get_json(f"{base}/api/state?scope=all")
                self.assertTrue(all(c["include_in_party_tally"] for c in st["categories"]))
                self.assertEqual(st["kpis"]["total_deposits"], 62000.0)
                self.assertEqual(st["kpis"]["total_withdrawals"], 70500.0)
                self.assertEqual(st["kpis"]["txn_count"], 7)

                # Closing balance: 100000 + 62000 - 70500 = 91500.0
                self.assertEqual(st["kpis"]["account_summaries"][0]["closing_balance"], 91500.0)

                # 3. Create custom categories: Family & Fixed Deposit (FD)
                _, cat_fam = self._post_json(f"{base}/api/categories?include_state=1", {"label": "Family", "color": "#ec4899"})
                fam_code = cat_fam["category"]["code"]
                self.assertEqual(fam_code, "FAMILY")

                _, cat_fd = self._post_json(f"{base}/api/categories?include_state=1", {"label": "Fixed Deposit (FD)", "color": "#0284c7"})
                fd_code = cat_fd["category"]["code"]

                # Duplicate category label rejected with 409
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self._post_json(f"{base}/api/categories", {"label": "family"})
                self.assertEqual(ctx.exception.code, 409)

                # Rename built-in THIRD_PARTY -> "Business"
                _, ren_res = self._put_json(f"{base}/api/categories/THIRD_PARTY?include_state=1", {"label": "Business"})
                self.assertEqual(ren_res["category"]["label"], "Business")

                # Built-in cannot be deleted
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self._delete_json(f"{base}/api/categories/THIRD_PARTY")
                self.assertEqual(ctx.exception.code, 400)

                # 4. Find actual party names and assign categories at party level
                txns_res = self._get_json(f"{base}/api/transactions?scope=all")
                self.assertEqual(txns_res["filtered_totals"]["deposits"], 62000.0)
                self.assertEqual(txns_res["filtered_totals"]["withdrawals"], 70500.0)

                mom_txn = next(t for t in txns_res["items"] if "MOM FAMILY" in t["particulars"])
                fd_txn = next(t for t in txns_res["items"] if "FD DEPOSIT" in t["particulars"])
                own_txn = next(t for t in txns_res["items"] if "OWN ACCOUNT" in t["particulars"])

                # Assign MOM -> Family (both txns should move)
                self._post_json(
                    f"{base}/api/party/category?include_state=1",
                    {"parties": [mom_txn["party_name"]], "category_code": fam_code},
                )
                # Assign FD -> Fixed Deposit (FD)
                self._post_json(
                    f"{base}/api/party/category?include_state=1",
                    {"parties": [fd_txn["party_name"]], "category_code": fd_code},
                )
                # Make sure OWN ACCOUNT txn is SELF_OWN (even if parser differed)
                self._post_json(
                    f"{base}/api/transaction/override?include_state=1",
                    {"txn_id": own_txn["txn_id"], "party_name": own_txn["party_name"], "entity_group": "SELF_OWN"},
                )

                # 5. Test header KPI sync for party_mode toggles!
                st_fam = self._get_json(f"{base}/api/state?scope=all&party_mode={fam_code}")
                self.assertEqual(st_fam["kpis"]["txn_count"], 2)
                self.assertEqual(st_fam["kpis"]["total_deposits"], 12000.0)
                self.assertEqual(st_fam["kpis"]["total_withdrawals"], 5000.0)
                # Closing balance MUST remain actual latest account balance!
                self.assertEqual(st_fam["kpis"]["account_summaries"][0]["closing_balance"], 91500.0)

                st_self = self._get_json(f"{base}/api/state?scope=all&party_mode=SELF_OWN")
                self.assertEqual(st_self["kpis"]["txn_count"], 1)
                self.assertEqual(st_self["kpis"]["total_withdrawals"], 15000.0)

                # 6. Exclude Self + Family + FD + Bank Charges -> only Business remains!
                st_biz = self._get_json(
                    f"{base}/api/state?scope=all&exclude_self=1&exclude_categories={fam_code},{fd_code},BANK_CHARGES"
                )
                self.assertEqual(st_biz["kpis"]["total_deposits"], 50000.0)
                self.assertEqual(st_biz["kpis"]["total_withdrawals"], 20000.0)
                self.assertEqual(st_biz["kpis"]["txn_count"], 2)
                # Self & Charges overview still reports SELF_OWN with is_excluded=True
                self_card = next(s for s in st_biz["self_and_other"]["summary"] if s["entity_group"] == "SELF_OWN")
                self.assertTrue(self_card["is_excluded"])
                self.assertEqual(self_card["withdrawals"], 15000.0)

                # /api/transactions?entity_groups=... still returns excluded SELF_OWN rows for Self & Charges tab
                so_txns = self._get_json(f"{base}/api/transactions?scope=all&exclude_self=1&entity_groups=SELF_OWN")
                self.assertEqual(so_txns["total"], 1)

                # 7. Single-txn override takes precedence over party_categories!
                self._post_json(
                    f"{base}/api/transaction/override?include_state=1",
                    {"txn_id": mom_txn["txn_id"], "party_name": mom_txn["party_name"], "entity_group": "THIRD_PARTY"},
                )
                st_fam_after_ov = self._get_json(f"{base}/api/state?scope=all&party_mode={fam_code}")
                self.assertEqual(st_fam_after_ov["kpis"]["txn_count"], 1)

                # 8. Inline date range works even when scope=all
                st_apr = self._get_json(f"{base}/api/state?scope=all&date_from=2024-04-01&date_to=2024-04-30")
                self.assertEqual(st_apr["kpis"]["total_deposits"], 50000.0)
                self.assertEqual(st_apr["kpis"]["total_withdrawals"], 20000.0)

                # 9. Amount filters: eq, gte, lte, between
                st_eq = self._get_json(f"{base}/api/state?scope=all&amount_field=withdrawal&amount_op=eq&amount_val=20000")
                self.assertEqual(st_eq["kpis"]["txn_count"], 1)
                self.assertEqual(st_eq["kpis"]["total_withdrawals"], 20000.0)

                st_gte = self._get_json(f"{base}/api/state?scope=all&amount_field=deposit&amount_op=gte&amount_val=12000")
                self.assertEqual(st_gte["kpis"]["txn_count"], 2)
                self.assertEqual(st_gte["kpis"]["total_deposits"], 62000.0)

                st_lte = self._get_json(f"{base}/api/state?scope=all&amount_field=withdrawal&amount_op=lte&amount_val=5000")
                self.assertEqual(st_lte["kpis"]["txn_count"], 2)
                self.assertEqual(st_lte["kpis"]["total_withdrawals"], 5500.0)

                st_btw = self._get_json(f"{base}/api/state?scope=all&amount_field=any&amount_op=between&amount_val=10000&amount_max=25000")
                # 12000 dep, 15000 wd, 20000 wd
                self.assertEqual(st_btw["kpis"]["txn_count"], 3)

                # 10. Toggle include_in_party_tally off for FD category
                self._put_json(f"{base}/api/categories/{fd_code}", {"include_in_party_tally": False})
                st_no_fd_tally = self._get_json(f"{base}/api/state?scope=all")
                self.assertFalse(any(p["entity_group"] == fd_code for p in st_no_fd_tally["party_tallies"]))

                # 11. Rename party carries over its category rule
                self._post_json(
                    f"{base}/api/party/rename",
                    {"old_name": fd_txn["party_name"], "new_name": "FIXED DEPOSIT ACCOUNT"},
                )
                st_ren = self._get_json(f"{base}/api/state?scope=all&party_mode={fd_code}")
                self.assertEqual(st_ren["kpis"]["txn_count"], 1)

                # 12. Delete custom category reassigns parties & overrides back to THIRD_PARTY ("Business")
                self._delete_json(f"{base}/api/categories/{fam_code}?reassign_to=THIRD_PARTY")
                st_del = self._get_json(f"{base}/api/state?scope=all")
                self.assertFalse(any(c["code"] == fam_code for c in st_del["categories"]))

                # 13. CSV export includes renamed category label "Business"
                with urllib.request.urlopen(f"{base}/api/export/csv?dataset=party_tally&scope=all") as r:
                    csv_text = r.read().decode("utf-8-sig")
                self.assertIn("Business", csv_text)
                self.assertIn("Category", csv_text)

                # 14. Excel & PDF exports work cleanly with custom categories and filters
                with urllib.request.urlopen(f"{base}/api/export/excel?scope=all&exclude_self=1") as r:
                    self.assertGreater(len(r.read()), 1000)
                with urllib.request.urlopen(f"{base}/api/export/pdf?scope=all&exclude_self=1") as r:
                    self.assertTrue(r.read().startswith(b"%PDF"))

            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
