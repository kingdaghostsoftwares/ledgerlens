"""Tests for Schema v5 strict category immutability, new-statement-only auto-merge, Home Branch updates, and Contra cancellation."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from wsgiref.simple_server import make_server

import app as app_mod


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
            parsed = json.loads(body)
        except Exception:
            parsed = {"error": body}
        return exc.code, parsed


def _upload_csv(base: str, filename: str, csv_bytes: bytes, mapping: dict) -> tuple[int, dict]:
    boundary = "----LLBoundary7MA4YWxkTrZu0gW"
    parts = [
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
    body = b"".join(parts)
    req = urllib.request.Request(
        f"{base}/api/upload",
        data=body,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body_txt = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body_txt)
        except Exception:
            return exc.code, {"error": body_txt}


def _csv_mapping(bank_name: str, account_no: str, account_type: str = "CURRENT") -> dict:
    return {
        "header_row_index": 0,
        "column_map": {"date": 0, "particulars": 1, "withdrawal": 2, "deposit": 3, "balance": 4},
        "bank_name": bank_name,
        "account_no": account_no,
        "account_type": account_type,
    }


class TestCategoryImmutabilityAndAutoMerge(unittest.TestCase):
    def _start_server(self, td: str):
        ws = app_mod.create_workspace(data_dir=td, clean_start=True)
        srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        return ws, srv, f"http://127.0.0.1:{srv.server_port}"

    def _get_txns_by_id(self, base: str) -> dict[str, dict]:
        _, res = _http_json(f"{base}/api/transactions?scope=all&page=1&page_size=250")
        return {t["txn_id"]: t for t in res["items"]}

    def test_new_category_always_starts_empty_even_with_stale_db_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws, srv, base = self._start_server(td)
            try:
                _http_json(f"{base}/api/clients", "POST", {"name": "Cat Zero Client"})
                csv1 = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,NEFT/CR/100001/ALPHA TRADERS,,5000.00,5000.00\n"
                    "02-04-2024,NEFT/CR/100002/BETA SUPPLIERS,,3000.00,8000.00\n"
                ).encode("utf-8")
                st, _ = _upload_csv(base, "s1.csv", csv1, _csv_mapping("HDFC Bank", "111122223333"))
                self.assertEqual(st, 200)

                # Inject stale orphaned reference to "FAMILY" in party_categories & txn_overrides
                conn = sqlite3.connect(str(ws.store.db_path))
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO party_categories(party_name, category_code, updated_at) VALUES ('ALPHA TRADERS', 'FAMILY', '2024-04-01')"
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO txn_overrides(txn_id, party_name, entity_group, remark, updated_at) VALUES ('stale_tid', 'GHOST', 'FAMILY', '', '2024-04-01')"
                    )
                conn.close()

                # Creating "Family" MUST avoid colliding with stale code 'FAMILY' and start with 0 txns
                st, cat_res = _http_json(f"{base}/api/categories?include_state=1", "POST", {"label": "Family"})
                self.assertEqual(st, 200)
                self.assertNotEqual(cat_res["category"]["code"], "FAMILY")
                new_code = cat_res["category"]["code"]
                fam_meta = next(c for c in cat_res["state"]["categories"] if c["code"] == new_code)
                self.assertEqual(fam_meta["txn_count"], 0)
            finally:
                srv.shutdown()

    def test_existing_statements_never_shift_and_new_import_starts_builtin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws, srv, base = self._start_server(td)
            try:
                _http_json(f"{base}/api/clients", "POST", {"name": "Immutability Client"})
                csv1 = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,NEFT/CR/100001/RAHUL SHARMA,,5000.00,5000.00\n"
                    "02-04-2024,NEFT/CR/100002/SHARMA ENTERPRISES,,10000.00,15000.00\n"
                ).encode("utf-8")
                st, _ = _upload_csv(base, "old.csv", csv1, _csv_mapping("HDFC Bank", "100020003000"))
                self.assertEqual(st, 200)

                _, cat_res = _http_json(f"{base}/api/categories", "POST", {"label": "Family"})
                fam_code = cat_res["category"]["code"]

                # Explicitly categorize RAHUL SHARMA -> Family and rename SHARMA ENTERPRISES -> SHARMA CORP
                _http_json(f"{base}/api/party/category", "POST", {"parties": ["RAHUL SHARMA"], "category_code": fam_code})
                _http_json(f"{base}/api/party/rename", "POST", {"old_name": "SHARMA ENTERPRISES", "new_name": "SHARMA CORP"})

                before = self._get_txns_by_id(base)
                rahul_old_id = next(tid for tid, t in before.items() if t["party_name"] == "RAHUL SHARMA")
                sharma_old_id = next(tid for tid, t in before.items() if t["party_name"] == "SHARMA CORP")
                self.assertEqual(before[rahul_old_id]["entity_group"], fam_code)
                self.assertEqual(before[sharma_old_id]["entity_group"], "THIRD_PARTY")

                # Trigger unrelated actions: new category, dedup toggle, exclude/include toggle, manual txn add
                _http_json(f"{base}/api/categories", "POST", {"label": "Friends"})
                _http_json(f"{base}/api/settings/dedup", "POST", {"enabled": False})
                _http_json(f"{base}/api/settings/dedup", "POST", {"enabled": True})
                _http_json(f"{base}/api/files/toggle", "POST", {"file_name": "old.csv", "excluded": True})
                _http_json(f"{base}/api/files/toggle", "POST", {"file_name": "old.csv", "excluded": False})
                _http_json(
                    f"{base}/api/transaction/add",
                    "POST",
                    {
                        "source_file": "old.csv",
                        "date": "2024-04-03",
                        "particulars": "NEFT/CR/100003/RAHUL SHARMA",
                        "txn_type": "DEPOSIT",
                        "amount": "100.00",
                    },
                )

                # Upload 2nd statement containing RAHUL SHARMA (must start in built-in THIRD_PARTY!)
                # AND SHARMA CORP variant ("SHARMA CORPS" >=90% to anchor? No, test exact read-only anchor with
                # "SHARMA CORP PVT LTD" vs "SHARMA CORP" -> 96% suffix normalized!)
                # AND intra-new-statement duplicate pair ("NOVA BUILDERS PVT LTD" / "NOVABUILDERSPVTLTD")
                csv2 = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "10-04-2024,NEFT/CR/200001/RAHUL SHARMA,,2500.00,2500.00\n"
                    "11-04-2024,NEFT/CR/200002/SHARMA CORP PVT LTD,,4000.00,6500.00\n"
                    "12-04-2024,NEFT/CR/200003/NOVA BUILDERS PVT LTD,,1000.00,7500.00\n"
                    "13-04-2024,NEFT/CR/200004/NOVABUILDERSPVTLTD,,1000.00,8500.00\n"
                ).encode("utf-8")
                st2, up2 = _upload_csv(base, "new.csv", csv2, _csv_mapping("HDFC Bank", "100020003000"))
                self.assertEqual(st2, 200)
                self.assertGreaterEqual(up2["auto_merged_count"], 1)

                after = self._get_txns_by_id(base)
                # Existing rows MUST be untouched
                self.assertEqual(after[rahul_old_id]["entity_group"], fam_code)
                self.assertEqual(after[rahul_old_id]["party_name"], "RAHUL SHARMA")
                self.assertEqual(after[sharma_old_id]["entity_group"], "THIRD_PARTY")
                self.assertEqual(after[sharma_old_id]["party_name"], "SHARMA CORP")

                # New statement's RAHUL SHARMA row MUST start in default built-in THIRD_PARTY (NOT auto-Family)
                rahul_new = next(t for t in after.values() if t["source_file"] == "new.csv" and "RAHUL SHARMA" in t["particulars"])
                self.assertEqual(rahul_new["entity_group"], "THIRD_PARTY")

                # New statement's SHARMA CORP PVT LTD snapped onto existing read-only anchor SHARMA CORP
                sharma_new = next(t for t in after.values() if t["source_file"] == "new.csv" and "SHARMA CORP PVT LTD" in t["particulars"])
                self.assertEqual(sharma_new["party_name"], "SHARMA CORP")

                # Intra-new-statement >=90% pair merged together
                nova_rows = [t for t in after.values() if t["source_file"] == "new.csv" and "NOVA" in t["particulars"]]
                self.assertEqual(len({r["party_name"] for r in nova_rows}), 1)

                # Reloading from disk preserves everything identically
                ws2 = app_mod.create_workspace(data_dir=td, clean_start=True)
                re_map = {t.txn_id: t for t in ws2.get_cleaned_transactions()}
                self.assertEqual(re_map[rahul_old_id].entity_group, fam_code)
                self.assertEqual(re_map[rahul_new["txn_id"]].entity_group, "THIRD_PARTY")
                self.assertEqual(re_map[sharma_new["txn_id"]].party_name, "SHARMA CORP")
            finally:
                srv.shutdown()

    def test_auto_merge_on_import_toggle_off(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws, srv, base = self._start_server(td)
            try:
                _http_json(f"{base}/api/clients", "POST", {"name": "ToggleOff Client"})
                st_tog, tog = _http_json(f"{base}/api/settings/auto-merge", "POST", {"enabled": False})
                self.assertEqual(st_tog, 200)
                self.assertFalse(tog["auto_merge_on_import"])

                csv1 = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,NEFT/CR/100001/GLOBAL BUILDERS PVT LTD,,100.00,100.00\n"
                    "02-04-2024,NEFT/CR/100002/GLOBALBUILDERSPVTLTD,,100.00,200.00\n"
                ).encode("utf-8")
                st, up = _upload_csv(base, "no_merge.csv", csv1, _csv_mapping("HDFC Bank", "555566667777"))
                self.assertEqual(st, 200)
                self.assertEqual(up["auto_merged_count"], 0)
                self.assertEqual(ws.store.get_statement_auto_merged_at("no_merge.csv"), "SKIPPED")

                # Because auto-merge is OFF, the >=90% suggestion is surfaced for manual review
                _, state_res = _http_json(f"{base}/api/state?scope=all")
                self.assertFalse(state_res["auto_merge_on_import"])
                self.assertTrue(any(s["score"] >= 90 for s in state_res["merge_suggestions"]))
            finally:
                srv.shutdown()

    def test_explicit_merge_adopts_target_category_and_rename_separates_party(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, srv, base = self._start_server(td)
            try:
                _http_json(f"{base}/api/clients", "POST", {"name": "Merge Cat Client"})
                csv1 = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,NEFT/CR/100001/PARTY ALPHA,,500.00,500.00\n"
                    "02-04-2024,NEFT/CR/100002/PARTY BETA,,600.00,1100.00\n"
                    "03-04-2024,NEFT/CR/100003/RAHUL,,200.00,1300.00\n"
                    "04-04-2024,NEFT/CR/100004/RAHUL,,300.00,1600.00\n"
                ).encode("utf-8")
                _upload_csv(base, "m.csv", csv1, _csv_mapping("HDFC Bank", "999900001111"))

                _, fam = _http_json(f"{base}/api/categories", "POST", {"label": "Family"})
                _, biz = _http_json(f"{base}/api/categories", "POST", {"label": "Business"})
                fam_code = fam["category"]["code"]
                biz_code = biz["category"]["code"]

                _http_json(f"{base}/api/party/category", "POST", {"parties": ["PARTY BETA"], "category_code": fam_code})
                _http_json(f"{base}/api/party/category", "POST", {"parties": ["PARTY ALPHA"], "category_code": biz_code})

                # Merge PARTY ALPHA -> PARTY BETA (existing in Family): ALPHA must adopt Family
                _http_json(f"{base}/api/rules/merge", "POST", {"sources": ["PARTY ALPHA"], "canonical": "PARTY BETA"})
                after_merge = self._get_txns_by_id(base)
                alpha_row = next(t for t in after_merge.values() if "PARTY ALPHA" in t["particulars"])
                self.assertEqual(alpha_row["party_name"], "PARTY BETA")
                self.assertEqual(alpha_row["entity_group"], fam_code)

                # Rename PARTY BETA -> BRAND NEW NAME: must keep Family category
                _http_json(f"{base}/api/party/rename", "POST", {"old_name": "PARTY BETA", "new_name": "BRAND NEW NAME"})
                after_ren = self._get_txns_by_id(base)
                self.assertTrue(
                    all(t["entity_group"] == fam_code for t in after_ren.values() if t["party_name"] == "BRAND NEW NAME")
                )

                # Split one RAHUL transaction into RAHUL-1 with Business category without affecting the other RAHUL row
                rahul_rows = [t for t in after_ren.values() if t["party_name"] == "RAHUL"]
                self.assertEqual(len(rahul_rows), 2)
                _http_json(
                    f"{base}/api/transaction/override",
                    "POST",
                    {"txn_id": rahul_rows[0]["txn_id"], "party_name": "RAHUL-1", "entity_group": biz_code},
                )
                after_split = self._get_txns_by_id(base)
                self.assertEqual(after_split[rahul_rows[0]["txn_id"]]["party_name"], "RAHUL-1")
                self.assertEqual(after_split[rahul_rows[0]["txn_id"]]["entity_group"], biz_code)
                self.assertEqual(after_split[rahul_rows[1]["txn_id"]]["party_name"], "RAHUL")
                self.assertEqual(after_split[rahul_rows[1]["txn_id"]]["entity_group"], "THIRD_PARTY")
            finally:
                srv.shutdown()

    def test_explicit_home_branch_change_updates_only_unlocked_cash_deposits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, srv, base = self._start_server(td)
            try:
                _http_json(
                    f"{base}/api/clients",
                    "POST",
                    {"name": "Branch Client", "default_home_branch": "SHILLONG"},
                )
                csv1 = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,BY CASH BR: SHILLONG,,5000.00,5000.00\n"
                    "02-04-2024,BY CASH BR: GUWAHATI,,7000.00,12000.00\n"
                    "03-04-2024,BY CASH BR: SHILLONG,,2000.00,14000.00\n"
                ).encode("utf-8")
                _upload_csv(base, "cash.csv", csv1, _csv_mapping("SIB", "222233334444"))

                txns = self._get_txns_by_id(base)
                locked_row = [t for t in txns.values() if "SHILLONG" in t["particulars"]][-1]
                _, cust = _http_json(f"{base}/api/categories", "POST", {"label": "Petty Cash"})
                petty_code = cust["category"]["code"]
                _http_json(
                    f"{base}/api/transaction/override",
                    "POST",
                    {"txn_id": locked_row["txn_id"], "entity_group": petty_code},
                )

                # Switch Home Branch SHILLONG -> GUWAHATI
                st, res = _http_json(f"{base}/api/settings/home-branch", "POST", {"home_branch": "GUWAHATI"})
                self.assertEqual(st, 200)
                self.assertEqual(res["updated_cash_rows"], 2)

                after = self._get_txns_by_id(base)
                guw_row = next(t for t in after.values() if "GUWAHATI" in t["particulars"])
                shl_unlocked = next(
                    t for t in after.values() if "SHILLONG" in t["particulars"] and t["txn_id"] != locked_row["txn_id"]
                )
                self.assertEqual(guw_row["entity_group"], "CASH_HOME_BRANCH")
                self.assertEqual(shl_unlocked["entity_group"], "CASH_OTHER_BRANCH")
                # Manually moved row MUST stay untouched
                self.assertEqual(after[locked_row["txn_id"]]["entity_group"], petty_code)
            finally:
                srv.shutdown()

    def test_contra_matching_cancels_to_zero_and_respects_locked_categories(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, srv, base = self._start_server(td)
            try:
                _http_json(
                    f"{base}/api/clients",
                    "POST",
                    {"name": "Contra Test", "holder_aliases": ["JOHN DOE"]},
                )
                # Statement 1: SBI Savings — ₹50,000 withdrawal on 01-04-2024 (2 days before HDFC credit!)
                csv_sbi = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,NEFT/DR/UTR99887766/JOHN DOE/HDFC,50000.00,,100000.00\n"
                    "05-04-2024,NEFT/DR/UTR11223344/JOHN DOE/FD,10000.00,,90000.00\n"
                ).encode("utf-8")
                _upload_csv(base, "sbi.csv", csv_sbi, _csv_mapping("State Bank of India", "111100002222", "SAVINGS"))

                # Statement 2: HDFC Current — matching ₹50,000 deposit on 03-04-2024 (2-day gap)
                csv_hdfc = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "03-04-2024,NEFT/CR/UTR99887766/JOHN DOE/SBI,,50000.00,150000.00\n"
                ).encode("utf-8")
                st2, up2 = _upload_csv(base, "hdfc.csv", csv_hdfc, _csv_mapping("HDFC Bank", "333300004444", "CURRENT"))
                self.assertEqual(st2, 200)
                self.assertEqual(up2["contra_matched_pairs"], 1)

                _, state_res = _http_json(f"{base}/api/state?scope=all")
                cr = state_res["self_and_other"]["contra_reconciliation"]
                self.assertEqual(cr["matched_pair_count"], 1)
                self.assertEqual(cr["matched_deposits"], 50000.0)
                self.assertEqual(cr["matched_withdrawals"], 50000.0)
                self.assertEqual(cr["matched_net"], 0.0)
                self.assertEqual(cr["unmatched_self_count"], 1)
                self.assertEqual(cr["unmatched_self_withdrawals"], 10000.0)

                # In Party Tally, the matched Contra pair shares ONE unified party name and cancels to ₹0.00 (Tallied)
                contra_party = next(p for p in state_res["party_tallies"] if p["party_name"].startswith("SELF TRANSFER ("))
                self.assertEqual(contra_party["entity_group"], "SELF_OWN")
                self.assertEqual(contra_party["total_deposits"], 50000.0)
                self.assertEqual(contra_party["total_withdrawals"], 50000.0)
                self.assertEqual(contra_party["net_difference"], 0.0)
                self.assertEqual(contra_party["status"], "Tallied")

                # Verify locked category on an older statement is NEVER overwritten by a later matching upload
                _, biz = _http_json(f"{base}/api/categories", "POST", {"label": "Capital"})
                cap_code = biz["category"]["code"]
                csv_a = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "10-04-2024,NEFT/DR/UTR55566677/JOHN DOE,7000.00,,83000.00\n"
                ).encode("utf-8")
                _upload_csv(base, "acct_a.csv", csv_a, _csv_mapping("ICICI Bank", "555500006666"))
                txns_a = self._get_txns_by_id(base)
                row_a = next(t for t in txns_a.values() if t["source_file"] == "acct_a.csv")
                _http_json(
                    f"{base}/api/transaction/override",
                    "POST",
                    {"txn_id": row_a["txn_id"], "entity_group": cap_code},
                )
                csv_b = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "11-04-2024,NEFT/CR/UTR55566677/JOHN DOE,,7000.00,7000.00\n"
                ).encode("utf-8")
                _upload_csv(base, "acct_b.csv", csv_b, _csv_mapping("Federal Bank", "777700008888"))
                after = self._get_txns_by_id(base)
                self.assertEqual(after[row_a["txn_id"]]["entity_group"], cap_code)
            finally:
                srv.shutdown()

    def test_manual_pair_existing_contra_endpoint_unifies_unlocked_and_skips_locked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws, srv, base = self._start_server(td)
            try:
                _http_json(
                    f"{base}/api/clients",
                    "POST",
                    {"name": "Manual Contra Pair", "holder_aliases": ["JOHN DOE"]},
                )
                csv_sbi = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,NEFT/DR/UTR99887766/JOHN DOE/HDFC,50000.00,,100000.00\n"
                ).encode("utf-8")
                csv_hdfc = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "02-04-2024,NEFT/CR/UTR99887766/JOHN DOE/SBI,,50000.00,150000.00\n"
                ).encode("utf-8")
                csv_icici = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "06-04-2024,NEFT/DR/UTR55566677/JOHN DOE,7000.00,,93000.00\n"
                ).encode("utf-8")
                csv_fed = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "07-04-2024,NEFT/CR/UTR55566677/JOHN DOE,,7000.00,157000.00\n"
                ).encode("utf-8")
                _upload_csv(base, "sbi.csv", csv_sbi, _csv_mapping("State Bank of India", "111100002222", "SAVINGS"))
                _upload_csv(base, "hdfc.csv", csv_hdfc, _csv_mapping("HDFC Bank", "333300004444", "CURRENT"))
                _upload_csv(base, "icici.csv", csv_icici, _csv_mapping("ICICI Bank", "555500006666", "CURRENT"))
                _upload_csv(base, "fed.csv", csv_fed, _csv_mapping("Federal Bank", "777700008888", "SAVINGS"))

                # Simulate pre-existing legacy rows that were NOT yet unified under SELF TRANSFER (...)
                txns = self._get_txns_by_id(base)
                sbi_50k = next(t for t in txns.values() if t["source_file"] == "sbi.csv" and t["withdrawal"] == 50000.0)
                hdfc_50k = next(t for t in txns.values() if t["source_file"] == "hdfc.csv" and t["deposit"] == 50000.0)
                icici_7k = next(t for t in txns.values() if t["source_file"] == "icici.csv" and t["withdrawal"] == 7000.0)
                fed_7k = next(t for t in txns.values() if t["source_file"] == "fed.csv" and t["deposit"] == 7000.0)

                conn = sqlite3.connect(str(ws.store.db_path))
                with conn:
                    conn.execute(
                        "UPDATE raw_transactions SET assigned_category='THIRD_PARTY', assigned_party='OWN A/C (HDFC ..4444)', category_locked=0, party_locked=0 WHERE txn_id=?",
                        (sbi_50k["txn_id"],),
                    )
                    conn.execute(
                        "UPDATE raw_transactions SET assigned_category='THIRD_PARTY', assigned_party='OWN A/C (SBI ..2222)', category_locked=0, party_locked=0 WHERE txn_id=?",
                        (hdfc_50k["txn_id"],),
                    )
                    conn.execute(
                        "UPDATE raw_transactions SET assigned_category='THIRD_PARTY', assigned_party='LOCKED LEG', category_locked=1, party_locked=1 WHERE txn_id=?",
                        (icici_7k["txn_id"],),
                    )
                    conn.execute(
                        "UPDATE raw_transactions SET assigned_category='THIRD_PARTY', assigned_party='OWN A/C (ICICI ..6666)', category_locked=0, party_locked=0 WHERE txn_id=?",
                        (fed_7k["txn_id"],),
                    )
                conn.close()

                # Reloading workspace must NOT auto-mutate existing rows
                ws.load_active_client(force_reload=True)
                before = self._get_txns_by_id(base)
                self.assertEqual(before[sbi_50k["txn_id"]]["party_name"], "OWN A/C (HDFC ..4444)")
                self.assertEqual(before[hdfc_50k["txn_id"]]["party_name"], "OWN A/C (SBI ..2222)")
                self.assertEqual(before[icici_7k["txn_id"]]["party_name"], "LOCKED LEG")

                # Trigger manual Auto-Pair Existing Contra Transfers
                st, res = _http_json(f"{base}/api/rules/pair-contra?scope=all&include_state=1", "POST")
                self.assertEqual(st, 200)
                self.assertTrue(res["ok"])
                self.assertEqual(res["matched_pairs"], 2)
                self.assertEqual(res["updated_rows"], 3)  # sbi_50k, hdfc_50k, fed_7k
                self.assertEqual(res["skipped_locked_rows"], 1)  # icici_7k

                after = self._get_txns_by_id(base)
                self.assertEqual(after[sbi_50k["txn_id"]]["entity_group"], "SELF_OWN")
                self.assertEqual(after[hdfc_50k["txn_id"]]["entity_group"], "SELF_OWN")
                self.assertEqual(after[sbi_50k["txn_id"]]["party_name"], after[hdfc_50k["txn_id"]]["party_name"])
                self.assertTrue(after[sbi_50k["txn_id"]]["party_name"].startswith("SELF TRANSFER ("))
                # Locked leg untouched
                self.assertEqual(after[icici_7k["txn_id"]]["entity_group"], "THIRD_PARTY")
                self.assertEqual(after[icici_7k["txn_id"]]["party_name"], "LOCKED LEG")
                # Party tally cancels the unlocked SBI↔HDFC pair to ₹0.00
                pair_tally = next(
                    p for p in res["state"]["party_tallies"]
                    if p["party_name"] == after[sbi_50k["txn_id"]]["party_name"]
                )
                self.assertEqual(pair_tally["total_deposits"], 50000.0)
                self.assertEqual(pair_tally["total_withdrawals"], 50000.0)
                self.assertEqual(pair_tally["net_difference"], 0.0)
                self.assertEqual(pair_tally["status"], "Tallied")

                # Running a second time is idempotent
                st2, res2 = _http_json(f"{base}/api/rules/pair-contra", "POST")
                self.assertEqual(st2, 200)
                self.assertEqual(res2["updated_rows"], 0)
                self.assertEqual(res2["skipped_locked_rows"], 1)
            finally:
                srv.shutdown()

    def test_transactions_api_includes_party_txn_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, srv, base = self._start_server(td)
            try:
                _http_json(f"{base}/api/clients", "POST", {"name": "Count Client"})
                csv1 = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2024,NEFT/CR/100001/RAHUL,,500.00,500.00\n"
                    "02-04-2024,NEFT/CR/100002/RAHUL,,600.00,1100.00\n"
                    "03-04-2024,NEFT/CR/100003/SOLO VENDOR,,700.00,1800.00\n"
                ).encode("utf-8")
                _upload_csv(base, "counts.csv", csv1, _csv_mapping("HDFC Bank", "444455556666"))

                txns = self._get_txns_by_id(base)
                rahul_rows = [t for t in txns.values() if t["party_name"] == "RAHUL"]
                solo_row = next(t for t in txns.values() if t["party_name"] == "SOLO VENDOR")
                self.assertEqual(len(rahul_rows), 2)
                self.assertTrue(all(r["party_txn_count"] == 2 for r in rahul_rows))
                self.assertEqual(solo_row["party_txn_count"], 1)

                _, detail = _http_json(f"{base}/api/party-detail?scope=all&party=RAHUL")
                self.assertTrue(all(r["party_txn_count"] == 2 for r in detail["transactions"]))

                # Rename & recategorize one RAHUL row to RAHUL-1 -> leaves other RAHUL row untouched and updates counts to 1
                _, cat = _http_json(f"{base}/api/categories", "POST", {"label": "Business"})
                biz_code = cat["category"]["code"]
                _http_json(
                    f"{base}/api/transaction/override",
                    "POST",
                    {"txn_id": rahul_rows[0]["txn_id"], "party_name": "RAHUL-1", "entity_group": biz_code},
                )
                after = self._get_txns_by_id(base)
                self.assertEqual(after[rahul_rows[0]["txn_id"]]["party_name"], "RAHUL-1")
                self.assertEqual(after[rahul_rows[0]["txn_id"]]["entity_group"], biz_code)
                self.assertEqual(after[rahul_rows[0]["txn_id"]]["party_txn_count"], 1)
                self.assertEqual(after[rahul_rows[1]["txn_id"]]["party_name"], "RAHUL")
                self.assertEqual(after[rahul_rows[1]["txn_id"]]["entity_group"], "THIRD_PARTY")
                self.assertEqual(after[rahul_rows[1]["txn_id"]]["party_txn_count"], 1)
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
