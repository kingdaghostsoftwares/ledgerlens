"""Unit and HTTP API tests for same-account overlap detection and safe cross-statement deduplication."""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.request
from wsgiref.simple_server import make_server

import openpyxl
from pypdf import PdfReader

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_mod
from cleaner.classifier import classify_transaction
from cleaner.dedup import analyze_overlaps_and_deduplicate
from parsers.models import ParsedStatement, RawTransaction, ReconciliationReport, StatementMetadata
from workspace.store import WorkspaceStore


def _make_statement(
    source_file: str,
    rows_spec: list[tuple[date, str, str, str, str | None]],
    *,
    bank_name: str = "Federal Bank",
    account_no: str = "11223344556677",
    account_type: str = "SAVINGS",
    period_from: str = "",
    period_to: str = "",
    is_verified: bool = True,
    is_ocr: bool = False,
    brought_forward: Decimal | None = None,
) -> ParsedStatement:
    txns: list[RawTransaction] = []
    tot_w = Decimal("0.00")
    tot_d = Decimal("0.00")
    for idx, (dt, part, w_s, d_s, b_s) in enumerate(rows_spec, start=1):
        w = Decimal(w_s)
        dep = Decimal(d_s)
        bal = Decimal(b_s) if b_s is not None else None
        tot_w += w
        tot_d += dep
        txns.append(
            RawTransaction(
                txn_id=RawTransaction.make_id(source_file, 1, idx, dt, w, dep, bal, part),
                date=dt,
                particulars=part,
                chq_no="",
                withdrawal=w,
                deposit=dep,
                balance=bal,
                balance_type="Cr",
                page_no=1,
                row_idx=idx,
                source_file=source_file,
                bank_name=bank_name,
                account_no=account_no,
                account_type=account_type,
                account_label=f"{bank_name} {account_type} (..{account_no[-4:]})",
            )
        )
    meta = StatementMetadata(
        source_file=source_file,
        file_path=source_file,
        bank_name=bank_name,
        account_no=account_no,
        account_holder="TEST HOLDER",
        ifsc="FDRL0001234",
        home_branch="SHILLONG",
        period_from=period_from or (min(t.date for t in txns).strftime("%d-%m-%Y") if txns else ""),
        period_to=period_to or (max(t.date for t in txns).strftime("%d-%m-%Y") if txns else ""),
        page_count=1,
        account_type=account_type,
        parser_used="federal_pdf",
        is_ocr=is_ocr,
    )
    rep = ReconciliationReport(
        source_file=source_file,
        txn_count=len(txns),
        computed_withdrawals=tot_w,
        expected_withdrawals=tot_w if is_verified else None,
        computed_deposits=tot_d,
        expected_deposits=tot_d if is_verified else None,
        closing_balance=txns[-1].balance if txns else None,
        expected_closing_balance=txns[-1].balance if txns and is_verified else None,
        balance_errors=[] if is_verified else ["Synthetic unverified"],
        is_verified=is_verified,
        brought_forward=brought_forward,
    )
    return ParsedStatement(metadata=meta, transactions=txns, reconciliation=rep)


def _upload_csv_via_http(base: str, fname: str, csv_text: str, mapping_obj: dict) -> dict:
    boundary = "----BoundaryOverlapTest123"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{fname}\"\r\n"
        f"Content-Type: text/csv\r\n\r\n{csv_text}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"mapping\"\r\n\r\n"
        f"{json.dumps(mapping_obj)}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    rq = urllib.request.Request(
        f"{base}/api/upload",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(rq, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


class TestOverlapAndDeduplication(unittest.TestCase):
    def test_full_subset_overlap_api_alerts_and_raw_store_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_port}"

            try:
                rq = urllib.request.Request(
                    f"{base}/api/clients",
                    data=json.dumps({"name": "Overlap Client", "default_home_branch": "SHILLONG"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(rq) as r:
                    cid = json.loads(r.read().decode("utf-8"))["profile"]["id"]

                # Statement A: 2023-04-01 to 2026-03-31 (superset)
                rows_superset = [
                    (date(2023, 5, 10), "NEFT/CR/1001/ALPHA CORP", "0.00", "100000.00", "100000.00"),
                    (date(2024, 6, 15), "IMPS/DR/1002/BETA TRADERS", "20000.00", "0.00", "80000.00"),
                    (date(2025, 5, 10), "BY CASH BR:SHILLONG", "0.00", "300000.00", "380000.00"),
                    (date(2025, 8, 20), "BY CASH BR:KOLKATA", "0.00", "800000.00", "1180000.00"),
                    (date(2025, 11, 5), "RTGS/UTR9988/GAMMA SUPPLIERS", "50000.00", "0.00", "1130000.00"),
                ]
                # Statement B: FY 2025-26 subset (2025-04-01 to 2026-03-31)
                rows_subset = [
                    (date(2025, 5, 10), "BY CASH BR:SHILLONG", "0.00", "300000.00", "380000.00"),
                    (date(2025, 8, 20), "BY CASH BR:KOLKATA", "0.00", "800000.00", "1180000.00"),
                    (date(2025, 11, 5), "RTGS/UTR9988/GAMMA SUPPLIERS", "50000.00", "0.00", "1130000.00"),
                ]

                st_full = _make_statement(
                    "full_2023_2026.pdf",
                    rows_superset,
                    period_from="01-04-2023",
                    period_to="31-03-2026",
                )
                st_sub = _make_statement(
                    "fy_25_26.pdf",
                    rows_subset,
                    period_from="01-04-2025",
                    period_to="31-03-2026",
                    brought_forward=Decimal("80000.00"),
                )

                # Save both directly into SQLite store & load workspace
                store = WorkspaceStore(ws.cm.get_client_db_path(cid))
                store.upsert_statement(st_full, "sha_full", 1000, 1000, "")
                store.upsert_statement(st_sub, "sha_sub", 1000, 1000, "")
                with ws.lock:
                    ws.statements = [st_full, st_sub]
                    ws.invalidate_cache(full=True)

                # Verify raw rows in SQLite were NEVER deleted
                loaded_sub = store.get_statement_if_fresh("fy_25_26.pdf", 1000, 1000, "", False)
                self.assertEqual(len(loaded_sub.transactions), 3)

                with urllib.request.urlopen(f"{base}/api/state?scope=all") as r:
                    st = json.loads(r.read().decode("utf-8"))

                # Both statements remain individually verified
                stmts_by_name = {s["source_file"]: s for s in st["statements"]}
                self.assertTrue(stmts_by_name["full_2023_2026.pdf"]["is_verified"])
                self.assertTrue(stmts_by_name["fy_25_26.pdf"]["is_verified"])
                self.assertTrue(stmts_by_name["fy_25_26.pdf"]["has_overlap"])
                self.assertTrue(stmts_by_name["fy_25_26.pdf"]["is_fully_covered"])
                self.assertEqual(stmts_by_name["fy_25_26.pdf"]["covered_by_file"], "full_2023_2026.pdf")
                self.assertEqual(stmts_by_name["fy_25_26.pdf"]["suppressed_duplicate_count"], 3)
                self.assertFalse(stmts_by_name["full_2023_2026.pdf"]["is_fully_covered"])

                # KPIs, Cash, Party, Yearly, SFT, 269ST count each transaction ONCE
                self.assertEqual(st["kpis"]["txn_count"], 5)
                self.assertEqual(st["kpis"]["total_deposits"], 1200000.00)
                self.assertEqual(st["kpis"]["total_withdrawals"], 70000.00)
                self.assertEqual(st["cash_summary"]["grand_total"], 1100000.00)
                self.assertEqual(st["suppressed_duplicate_total"], 3)

                # Sec 269ST (2 cash deposits >= 2L) & SFT (FY 25-26 cash = 11L >= 10L) must NOT double count
                aa = st["audit_alerts"]
                self.assertEqual(len(aa["sec_269st"]), 2)
                self.assertEqual(len(aa["sft_cash"]), 1)
                self.assertEqual(aa["sft_cash"][0]["total_cash"], 1100000.00)
                self.assertEqual(len(aa["overlapping_statements"]), 1)
                self.assertEqual(aa["overlapping_statements"][0]["covered_file"], "fy_25_26.pdf")

                # /api/transactions?duplicates_only=1 returns the 3 suppressed rows
                with urllib.request.urlopen(f"{base}/api/transactions?scope=all&duplicates_only=1") as r:
                    dups = json.loads(r.read().decode("utf-8"))
                self.assertEqual(dups["total"], 3)
                self.assertEqual(dups["suppressed_duplicate_count"], 3)
                self.assertTrue(all(it["is_duplicate"] and it["duplicate_of_file"] == "full_2023_2026.pdf" for it in dups["items"]))
            finally:
                srv.shutdown()

    def test_partial_midyear_overlap_preserves_full_year_without_gap(self):
        # Apr-Oct (7 months) + Aug-Mar (8 months): overlap is Aug-Oct
        st_apr_oct = _make_statement(
            "apr_oct.pdf",
            [
                (date(2025, 4, 15), "NEFT/CR/1/CUST A", "0.00", "10000.00", "10000.00"),
                (date(2025, 8, 10), "IMPS/DR/2/VEND B", "2000.00", "0.00", "8000.00"),
                (date(2025, 9, 20), "NEFT/CR/3/CUST C", "0.00", "5000.00", "13000.00"),
            ],
            period_from="01-04-2025",
            period_to="31-10-2025",
        )
        st_aug_mar = _make_statement(
            "aug_mar.pdf",
            [
                (date(2025, 8, 10), "IMPS / DR / 2 / VEND B", "2000.00", "0.00", "8000.00"),
                (date(2025, 9, 20), "NEFT/CR/3/CUST C", "0.00", "5000.00", "13000.00"),
                (date(2026, 2, 12), "RTGS/DR/4/VEND D", "3000.00", "0.00", "10000.00"),
            ],
            period_from="01-08-2025",
            period_to="31-03-2026",
            brought_forward=Decimal("10000.00"),
        )
        rows_by_file = {
            st.metadata.source_file: [classify_transaction(r) for r in st.transactions]
            for st in (st_apr_oct, st_aug_mar)
        }
        eff_recs = {st.metadata.source_file: st.reconciliation for st in (st_apr_oct, st_aug_mar)}
        rep = analyze_overlaps_and_deduplicate([st_apr_oct, st_aug_mar], rows_by_file, eff_recs, deduplicate_enabled=True)

        # aug_mar has wider span (Aug-Mar > Apr-Oct), so aug_mar is winner and apr_oct's Aug-Oct rows are suppressed
        self.assertEqual(rep["suppressed_total"], 2)
        self.assertFalse(rep["per_file"]["apr_oct.pdf"]["is_fully_covered"])
        self.assertFalse(rep["per_file"]["aug_mar.pdf"]["is_fully_covered"])
        self.assertEqual(rep["pairs"][0]["overlap_type"], "partial")
        self.assertEqual(rep["pairs"][0]["overlap_from"], "01-08-2025")
        self.assertEqual(rep["pairs"][0]["overlap_to"], "31-10-2025")

        active = [t for rows in rows_by_file.values() for t in rows if not t.is_duplicate]
        self.assertEqual(len(active), 4)
        self.assertEqual(sum(t.deposit for t in active), Decimal("15000.00"))
        self.assertEqual(sum(t.withdrawal for t in active), Decimal("5000.00"))

    def test_genuine_same_day_identical_amounts_preserved_and_different_accounts_isolated(self):
        # 1. Distinct running balances on same day -> both kept even in overlap
        st1 = _make_statement(
            "s1.pdf",
            [
                (date(2025, 5, 1), "UPI/DR/SAME PARTY", "1000.00", "0.00", "9000.00"),
                (date(2025, 5, 1), "UPI/DR/SAME PARTY", "1000.00", "0.00", "8000.00"),
            ],
            period_from="01-04-2025",
            period_to="31-03-2026",
        )
        st2 = _make_statement(
            "s2.pdf",
            [
                (date(2025, 5, 1), "UPI/DR/SAME PARTY", "1000.00", "0.00", "9000.00"),
                (date(2025, 5, 1), "UPI/DR/SAME PARTY", "1000.00", "0.00", "8000.00"),
            ],
            period_from="01-05-2025",
            period_to="31-05-2025",
        )
        rbf = {st.metadata.source_file: [classify_transaction(r) for r in st.transactions] for st in (st1, st2)}
        recs = {st.metadata.source_file: st.reconciliation for st in (st1, st2)}
        rep = analyze_overlaps_and_deduplicate([st1, st2], rbf, recs, True)
        self.assertEqual(rep["suppressed_total"], 2)
        active = [t for rows in rbf.values() for t in rows if not t.is_duplicate]
        self.assertEqual(len(active), 2)
        self.assertEqual(sum(t.withdrawal for t in active), Decimal("2000.00"))

        # 2. Same-day identical rows with balance=None and asymmetric counts (3 in loser vs 2 in winner) -> 3rd row kept!
        st_win = _make_statement(
            "win.pdf",
            [
                (date(2025, 6, 1), "ATM CASH", "500.00", "0.00", None),
                (date(2025, 6, 1), "ATM CASH", "500.00", "0.00", None),
            ],
            period_from="01-04-2025",
            period_to="31-03-2026",
        )
        st_lose = _make_statement(
            "lose.pdf",
            [
                (date(2025, 6, 1), "ATM CASH", "500.00", "0.00", None),
                (date(2025, 6, 1), "ATM CASH", "500.00", "0.00", None),
                (date(2025, 6, 1), "ATM CASH", "500.00", "0.00", None),
            ],
            period_from="01-06-2025",
            period_to="30-06-2025",
        )
        rbf2 = {st.metadata.source_file: [classify_transaction(r) for r in st.transactions] for st in (st_win, st_lose)}
        recs2 = {st.metadata.source_file: st.reconciliation for st in (st_win, st_lose)}
        rep2 = analyze_overlaps_and_deduplicate([st_win, st_lose], rbf2, recs2, True)
        self.assertEqual(rep2["suppressed_total"], 2)
        active2 = [t for rows in rbf2.values() for t in rows if not t.is_duplicate]
        self.assertEqual(len(active2), 3)

        # 3. Different account numbers with identical dates/amounts/particulars -> ZERO overlap
        st_other_acct = _make_statement(
            "other_acct.pdf",
            [
                (date(2025, 5, 1), "UPI/DR/SAME PARTY", "1000.00", "0.00", "9000.00"),
            ],
            account_no="99998888777766",
            period_from="01-04-2025",
            period_to="31-03-2026",
        )
        rbf3 = {st.metadata.source_file: [classify_transaction(r) for r in st.transactions] for st in (st1, st_other_acct)}
        recs3 = {st.metadata.source_file: st.reconciliation for st in (st1, st_other_acct)}
        rep3 = analyze_overlaps_and_deduplicate([st1, st_other_acct], rbf3, recs3, True)
        self.assertEqual(rep3["suppressed_total"], 0)
        self.assertEqual(rep3["pairs"], [])

    def test_winner_priority_verified_over_unverified_and_non_ocr_over_ocr(self):
        row = [(date(2025, 4, 5), "NEFT/CR/1/PARTY X", "0.00", "1000.00", "1000.00")]

        # Verified narrower beats unverified wider
        st_unv_wide = _make_statement("unv_wide.pdf", row, period_from="01-01-2024", period_to="31-12-2026", is_verified=False)
        st_ver_nar = _make_statement("ver_nar.pdf", row, period_from="01-04-2025", period_to="30-04-2025", is_verified=True)
        rbf1 = {st.metadata.source_file: [classify_transaction(r) for r in st.transactions] for st in (st_unv_wide, st_ver_nar)}
        recs1 = {st.metadata.source_file: st.reconciliation for st in (st_unv_wide, st_ver_nar)}
        rep1 = analyze_overlaps_and_deduplicate([st_unv_wide, st_ver_nar], rbf1, recs1, True)
        self.assertEqual(rep1["per_file"]["unv_wide.pdf"]["suppressed_duplicate_count"], 1)
        self.assertEqual(rep1["per_file"]["ver_nar.pdf"]["suppressed_duplicate_count"], 0)

        # Non-OCR narrower beats OCR wider (both verified)
        st_ocr_wide = _make_statement("ocr_wide.pdf", row, period_from="01-01-2024", period_to="31-12-2026", is_verified=True, is_ocr=True)
        st_txt_nar = _make_statement("txt_nar.pdf", row, period_from="01-04-2025", period_to="30-04-2025", is_verified=True, is_ocr=False)
        rbf2 = {st.metadata.source_file: [classify_transaction(r) for r in st.transactions] for st in (st_ocr_wide, st_txt_nar)}
        recs2 = {st.metadata.source_file: st.reconciliation for st in (st_ocr_wide, st_txt_nar)}
        rep2 = analyze_overlaps_and_deduplicate([st_ocr_wide, st_txt_nar], rbf2, recs2, True)
        self.assertEqual(rep2["per_file"]["ocr_wide.pdf"]["suppressed_duplicate_count"], 1)
        self.assertEqual(rep2["per_file"]["txt_nar.pdf"]["suppressed_duplicate_count"], 0)

    def test_dedup_toggle_persistence_exports_and_file_exclusion(self):
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_port}"

            try:
                rq = urllib.request.Request(
                    f"{base}/api/clients",
                    data=json.dumps({"name": "Export Dedup Client", "default_home_branch": "SHILLONG"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(rq) as r:
                    _ = json.loads(r.read().decode("utf-8"))

                csv_full = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-04-2025,NEFT/CR/100/PARTY ALPHA,,50000.00,50000.00\n"
                    "02-04-2025,IMPS/DR/200/PARTY BETA,10000.00,,40000.00\n"
                )
                csv_sub = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "02-04-2025,IMPS/DR/200/PARTY BETA,10000.00,,40000.00\n"
                )
                mapping = {
                    "header_row_index": 0,
                    "column_map": {"date": 0, "particulars": 1, "withdrawal": 2, "deposit": 3, "balance": 4},
                    "bank_name": "Federal Bank",
                    "account_no": "555566667777",
                    "account_type": "SAVINGS",
                }
                _upload_csv_via_http(base, "full.csv", csv_full, mapping)
                _upload_csv_via_http(base, "sub.csv", csv_sub, mapping)

                # 1. Default ON: deduplicated exports (CSV, Excel, PDF)
                with urllib.request.urlopen(f"{base}/api/export/csv?scope=all&dataset=ledger") as r:
                    rows_csv = list(csv.reader(io.StringIO(r.read().decode("utf-8-sig"))))
                self.assertEqual(len(rows_csv) - 1, 2)

                with urllib.request.urlopen(f"{base}/api/export/excel?scope=all") as r:
                    wb = openpyxl.load_workbook(io.BytesIO(r.read()), data_only=True)
                ledger_ws = wb["Cleaned_Master_Ledger"]
                self.assertEqual(ledger_ws["A7"].value, "TOTAL")
                self.assertEqual(ledger_ws["D7"].value, "2 txns")
                wb.close()

                with urllib.request.urlopen(f"{base}/api/export/pdf?scope=all") as r:
                    pdf_txt = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(r.read())).pages)
                self.assertIn("50,000.00", pdf_txt)
                self.assertIn("10,000.00", pdf_txt)

                # 2. Toggle OFF via API -> persists across workspace reload & exports reflect raw combined rows
                tog_req = urllib.request.Request(
                    f"{base}/api/settings/dedup?scope=all&include_state=1",
                    data=json.dumps({"enabled": False}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(tog_req) as r:
                    tog_out = json.loads(r.read().decode("utf-8"))
                self.assertFalse(tog_out["deduplicate_overlaps"])
                self.assertEqual(tog_out["state"]["kpis"]["txn_count"], 3)
                self.assertEqual(tog_out["state"]["kpis"]["total_withdrawals"], 20000.00)
                self.assertEqual(tog_out["state"]["suppressed_duplicate_total"], 0)

                with urllib.request.urlopen(f"{base}/api/export/csv?scope=all&dataset=ledger") as r:
                    rows_csv_off = list(csv.reader(io.StringIO(r.read().decode("utf-8-sig"))))
                self.assertEqual(len(rows_csv_off) - 1, 3)

                with urllib.request.urlopen(f"{base}/api/export/excel?scope=all") as r:
                    wb_off = openpyxl.load_workbook(io.BytesIO(r.read()), data_only=True)
                self.assertEqual(wb_off["Cleaned_Master_Ledger"]["D8"].value, "3 txns")
                wb_off.close()

                # Persistence check after reload
                ws_reloaded = app_mod.create_workspace(data_dir=td, clean_start=True)
                self.assertFalse(ws_reloaded.state["deduplicate_overlaps"])
                self.assertEqual(len(ws_reloaded.get_cleaned_transactions()), 3)

                # 3. Re-enable dedup
                tog_on_req = urllib.request.Request(
                    f"{base}/api/settings/dedup?scope=all&include_state=1",
                    data=json.dumps({"enabled": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(tog_on_req) as r:
                    tog_on = json.loads(r.read().decode("utf-8"))
                self.assertTrue(tog_on["deduplicate_overlaps"])
                self.assertEqual(tog_on["state"]["kpis"]["txn_count"], 2)
                self.assertEqual(tog_on["state"]["suppressed_duplicate_total"], 1)

                # 4. Exclude sub.csv -> clears overlap warning completely
                ex_req = urllib.request.Request(
                    f"{base}/api/files/toggle",
                    data=json.dumps({"file_name": "sub.csv", "excluded": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(ex_req) as r:
                    self.assertEqual(r.status, 200)

                with urllib.request.urlopen(f"{base}/api/state?scope=all") as r:
                    st_after = json.loads(r.read().decode("utf-8"))
                self.assertEqual(st_after["audit_alerts"]["overlapping_statements"], [])
                self.assertEqual(st_after["suppressed_duplicate_total"], 0)
                self.assertEqual(st_after["kpis"]["txn_count"], 2)
                self.assertEqual(st_after["kpis"]["total_withdrawals"], 10000.00)
                full_meta = next(s for s in st_after["statements"] if s["source_file"] == "full.csv")
                self.assertFalse(full_meta["has_overlap"])
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
