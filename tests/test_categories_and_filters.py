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

    def test_multi_account_filter_and_excel_pdf_party_tally_categories(self):
        import io
        import openpyxl
        import urllib.parse

        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            try:
                self._post_json(f"{base}/api/clients", {"name": "Multi Account Client"})
                # Federal Current (..7083)
                self._post_json(
                    f"{base}/api/statement/manual",
                    {
                        "statement_name": "fed_cur",
                        "bank_name": "Federal",
                        "account_no": "10007083",
                        "account_type": "CURRENT",
                        "opening_balance": "0.00",
                        "rows": [{"date": "2025-04-10", "particulars": "NEFT/CR/FED PARTY", "deposit": "10000.00", "withdrawal": "0.00"}],
                    },
                )
                # HDFC (..8521)
                self._post_json(
                    f"{base}/api/statement/manual",
                    {
                        "statement_name": "hdfc_cur",
                        "bank_name": "HDFC",
                        "account_no": "20008521",
                        "account_type": "CURRENT",
                        "opening_balance": "0.00",
                        "rows": [{"date": "2025-04-12", "particulars": "NEFT/CR/HDFC PARTY", "deposit": "20000.00", "withdrawal": "0.00"}],
                    },
                )
                # Account with blank account_no (like ICICI Bank Current in screenshot)
                self._post_json(
                    f"{base}/api/statement/manual",
                    {
                        "statement_name": "icici_blank",
                        "bank_name": "ICICI",
                        "account_no": "",
                        "account_type": "CURRENT",
                        "opening_balance": "0.00",
                        "rows": [{"date": "2025-04-15", "particulars": "NEFT/CR/ICICI PARTY", "deposit": "50000.00", "withdrawal": "0.00"}],
                    },
                )

                # Create custom category "Family" and assign HDFC PARTY
                _, cat_res = self._post_json(f"{base}/api/categories", {"label": "Family", "color": "#ec4899"})
                fam_code = cat_res["category"]["code"]
                txns = self._get_json(f"{base}/api/transactions?scope=all")["items"]
                hdfc_t = next(t for t in txns if "HDFC PARTY" in t["particulars"])
                self._post_json(f"{base}/api/party/category", {"party": hdfc_t["party_name"], "category_code": fam_code})

                # Select ONLY Federal + HDFC -> total deposits = 30000, available_account_summaries still has all 3!
                qs = urllib.parse.urlencode({"scope": "all", "account_keys": "10007083,20008521"})
                st = self._get_json(f"{base}/api/state?{qs}")
                self.assertEqual(st["kpis"]["total_deposits"], 30000.0)
                self.assertEqual(st["kpis"]["txn_count"], 2)
                self.assertEqual(len(st["kpis"]["available_account_summaries"]), 3)
                self.assertEqual(len(st["filter_options"]["accounts"]), 3)

                # Blank account_no account is selectable via its account_key!
                blank_acct = next(a for a in st["kpis"]["available_account_summaries"] if not a["account_no"])
                qs_blank = urllib.parse.urlencode({"scope": "all", "account_keys": blank_acct["account_key"]})
                st_blank = self._get_json(f"{base}/api/state?{qs_blank}")
                self.assertEqual(st_blank["kpis"]["total_deposits"], 50000.0)

                # Excel Party_Tally includes custom category "Family" and Category column!
                with urllib.request.urlopen(f"{base}/api/export/excel?{qs}&party_mode={fam_code}") as r:
                    xlsx_bytes = r.read()
                wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
                ws_p = wb["Party_Tally"]
                self.assertEqual(ws_p["B4"].value, "Category")
                self.assertEqual(ws_p["B5"].value, "Family")
                self.assertEqual(ws_p["C5"].value, 20000.0)
                self.assertEqual(ws_p["C6"].value, "=SUM(C5:C5)")

                # PDF export filtered to custom category succeeds
                with urllib.request.urlopen(f"{base}/api/export/pdf?{qs}&party_mode={fam_code}") as r:
                    pdf_bytes = r.read()
                self.assertTrue(pdf_bytes.startswith(b"%PDF"))
                self.assertGreater(len(pdf_bytes), 1000)

            finally:
                srv.shutdown()
                srv.server_close()

    def test_txn_override_party_name_alias_precedence_and_partial_updates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_port}"
            try:
                _, cr = self._post_json(f"{base}/api/clients", {"name": "Override Alias Client"})
                cid = cr["profile"]["id"]
                self._post_json(
                    f"{base}/api/statement/manual",
                    {
                        "statement_name": "override_stmt",
                        "bank_name": "HDFC",
                        "account_no": "30001234",
                        "account_type": "CURRENT",
                        "opening_balance": "0.00",
                        "rows": [
                            {"date": "2025-04-01", "particulars": "NEFT/CR/OLD PARTY", "deposit": "1000.00", "withdrawal": "0.00"},
                            {"date": "2025-04-02", "particulars": "NEFT/CR/OLD PARTY", "deposit": "2000.00", "withdrawal": "0.00"},
                        ],
                    },
                )
                txns = self._get_json(f"{base}/api/transactions?scope=all")["items"]
                t1, t2 = txns[0], txns[1]
                orig_raw = t1["raw_party"]

                # 1. Edit t1 with apply_to_all_raw=True -> maps orig_raw -> MERGED TARGET (affects both rows)
                self._post_json(
                    f"{base}/api/transaction/override",
                    {
                        "txn_id": t1["txn_id"],
                        "raw_party": orig_raw,
                        "party_name": "MERGED TARGET",
                        "entity_group": "THIRD_PARTY",
                        "remark": "Batch alias",
                        "apply_to_all_raw": True,
                    },
                )
                txns_after_alias = self._get_json(f"{base}/api/transactions?scope=all")["items"]
                self.assertEqual([x["party_name"] for x in txns_after_alias], ["MERGED TARGET", "MERGED TARGET"])

                # 2. Split t1 back to orig_raw (which is an alias source key!) WITHOUT apply_to_all_raw.
                # Must stay orig_raw immediately AND after full SQLite reload!
                self._post_json(
                    f"{base}/api/transaction/override",
                    {
                        "txn_id": t1["txn_id"],
                        "party_name": orig_raw,
                        "entity_group": "THIRD_PARTY",
                        "remark": "Split single row",
                        "txn_type": "DEPOSIT",
                        "amount": "1500.00",
                        "recalc_balance": True,
                        "apply_to_all_raw": False,
                    },
                )
                txns_split = {x["txn_id"]: x for x in self._get_json(f"{base}/api/transactions?scope=all")["items"]}
                self.assertEqual(txns_split[t1["txn_id"]]["party_name"], orig_raw)
                self.assertEqual(txns_split[t1["txn_id"]]["deposit"], 1500.0)
                self.assertEqual(txns_split[t2["txn_id"]]["party_name"], "MERGED TARGET")

                # 3. Inline category-only update (omits party_name, remark, txn_type, amount) must preserve ALL other overrides!
                _, cat_res = self._post_json(f"{base}/api/categories", {"label": "Suppliers", "color": "#059669"})
                sup_code = cat_res["category"]["code"]
                self._post_json(
                    f"{base}/api/transaction/override",
                    {"txn_id": t1["txn_id"], "entity_group": sup_code},
                )
                txns_cat = {x["txn_id"]: x for x in self._get_json(f"{base}/api/transactions?scope=all")["items"]}
                self.assertEqual(txns_cat[t1["txn_id"]]["entity_group"], sup_code)
                self.assertEqual(txns_cat[t1["txn_id"]]["party_name"], orig_raw)
                self.assertEqual(txns_cat[t1["txn_id"]]["remark"], "Split single row")
                self.assertEqual(txns_cat[t1["txn_id"]]["deposit"], 1500.0)

                # 4. Reload from SQLite and verify t1 still has orig_raw and manual row override works too
                ws_reloaded = app_mod.create_workspace(data_dir=td, clean_start=True)
                self.assertEqual(ws_reloaded.client_id, cid)
                re_map = {x.txn_id: x for x in ws_reloaded.get_cleaned_transactions()}
                self.assertEqual(re_map[t1["txn_id"]].party_name, orig_raw)
                self.assertEqual(re_map[t1["txn_id"]].entity_group, sup_code)
                self.assertEqual(float(re_map[t1["txn_id"]].deposit), 1500.0)

                # 5. Add manual row whose explicit party_name equals alias source key orig_raw -> stays orig_raw
                _, m_res = self._post_json(
                    f"{base}/api/transaction/add",
                    {
                        "source_file": t1["source_file"],
                        "date": "2025-04-03",
                        "txn_type": "DEPOSIT",
                        "amount": "500.00",
                        "particulars": "NEFT/CR/MANUAL TEST",
                        "party_name": orig_raw,
                    },
                )
                m_id = m_res["txn_id"]
                txns_m = {x["txn_id"]: x for x in self._get_json(f"{base}/api/transactions?scope=all")["items"]}
                self.assertEqual(txns_m[m_id]["party_name"], orig_raw)

                # 6. apply_to_all_raw toggling back to orig_raw creates NO cycle in aliases
                self._post_json(
                    f"{base}/api/transaction/override",
                    {
                        "txn_id": t2["txn_id"],
                        "raw_party": "MERGED TARGET",
                        "party_name": orig_raw,
                        "apply_to_all_raw": True,
                    },
                )
                st_cyc = self._get_json(f"{base}/api/state?scope=all")
                aliases = st_cyc["rules"]["aliases"]
                for k, v in aliases.items():
                    self.assertNotEqual(aliases.get(v), k, f"Cycle detected: {k} <-> {v}")

                # 7. Explicit /api/party/rename updates overridden rows AND manual rows
                self._post_json(f"{base}/api/party/rename", {"old_name": orig_raw, "new_name": "RENAMED FINAL"})
                txns_ren = {x["txn_id"]: x for x in self._get_json(f"{base}/api/transactions?scope=all")["items"]}
                self.assertEqual(txns_ren[t1["txn_id"]]["party_name"], "RENAMED FINAL")
                self.assertEqual(txns_ren[m_id]["party_name"], "RENAMED FINAL")

                # 8. Explicit /api/rules/merge also syncs overridden rows
                self._post_json(f"{base}/api/rules/merge", {"sources": ["RENAMED FINAL"], "canonical": "MERGED FINAL"})
                txns_mrg = {x["txn_id"]: x for x in self._get_json(f"{base}/api/transactions?scope=all")["items"]}
                self.assertEqual(txns_mrg[t1["txn_id"]]["party_name"], "MERGED FINAL")
                self.assertEqual(txns_mrg[m_id]["party_name"], "MERGED FINAL")
                ws_re2 = app_mod.create_workspace(data_dir=td, clean_start=True)
                re2_map = {x.txn_id: x for x in ws_re2.get_cleaned_transactions()}
                self.assertEqual(re2_map[t1["txn_id"]].party_name, "MERGED FINAL")
                self.assertEqual(re2_map[m_id].party_name, "MERGED FINAL")
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
