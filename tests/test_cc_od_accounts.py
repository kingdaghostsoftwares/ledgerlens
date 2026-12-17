"""Tests for CC/OD/Loan account separation, unified Party Tally, DR/CR balance exports, and statement_modes."""

from __future__ import annotations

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
from cleaner.aggregator import build_cash_summary, build_kpis, build_party_tallies
from exporter.excel_export import export_full_workbook
from exporter.pdf_export import export_full_pdf


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestCcOdAndLoanAccounts(unittest.TestCase):
    def test_bank_vs_credit_kpi_split_preserves_unified_party_tally_and_exports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            prof = ws.cm.create_client("Apex Logistics", default_home_branch="SHILLONG")
            _, uploads_dir, _, _ = ws.cm.get_client_paths(prof["id"])

            # Bank Current Account: receives 1,00,000 from PARTY ALPHA, pays 40,000 to PARTY BETA
            (uploads_dir / "bank_current.csv").write_text(
                "Date,Particulars,Chq No,Withdrawal,Deposit,Balance\n"
                "01-04-2025,NEFT/CR/1001/PARTY ALPHA,,0.00,100000.00,100000.00Cr\n"
                "02-04-2025,RTGS/UTR2001/PARTY BETA,,40000.00,0.00,60000.00Cr\n",
                encoding="utf-8",
            )
            # CC Account (with DR balances): pays 60,000 to PARTY ALPHA, receives 25,000 from PARTY BETA
            (uploads_dir / "cc_facility.csv").write_text(
                "Date,Particulars,Chq No,Withdrawal,Deposit,Balance\n"
                "03-04-2025,RTGS/UTR3001/PARTY ALPHA,,60000.00,0.00,60000.00Dr\n"
                "04-04-2025,NEFT/CR/4001/PARTY BETA,,0.00,25000.00,35000.00Dr\n",
                encoding="utf-8",
            )
            ws.cm.set_active_client(prof["id"])
            ws.load_active_client()

            # Tag statements explicitly so bank_current is CURRENT and cc_facility is CC
            ws.state["statement_modes"] = {
                "bank_current.csv": {"account_type": "CURRENT", "balance_mode": "auto", "swap_dr_cr": False},
                "cc_facility.csv": {"account_type": "CC", "balance_mode": "auto", "swap_dr_cr": False},
            }
            ws.invalidate_cache(full=True)

            txns = ws.get_cleaned_transactions()
            tallies = build_party_tallies(txns)
            cash = build_cash_summary(txns, "SHILLONG")
            kpis = build_kpis(txns, tallies, cash)

            self.assertTrue(kpis["has_bank_accounts"])
            self.assertTrue(kpis["has_credit_accounts"])
            self.assertEqual(kpis["bank_accounts"]["deposits"], 100000.00)
            self.assertEqual(kpis["bank_accounts"]["withdrawals"], 40000.00)
            self.assertEqual(kpis["bank_accounts"]["closing_balance"], 60000.00)
            self.assertEqual(kpis["bank_accounts"]["closing_balance_type"], "Cr")

            self.assertEqual(kpis["credit_accounts"]["deposits"], 25000.00)
            self.assertEqual(kpis["credit_accounts"]["withdrawals"], 60000.00)
            self.assertEqual(kpis["credit_accounts"]["closing_balance"], -35000.00)
            self.assertEqual(kpis["credit_accounts"]["closing_balance_type"], "Dr")

            # Party Tally combines BOTH Current + CC so transfers across accounts tally properly
            by_party = {p["party_name"]: p for p in tallies}
            self.assertEqual(by_party["PARTY ALPHA"]["total_deposits"], 100000.00)
            self.assertEqual(by_party["PARTY ALPHA"]["total_withdrawals"], 60000.00)
            self.assertEqual(by_party["PARTY ALPHA"]["net_difference"], 40000.00)
            self.assertEqual(by_party["PARTY BETA"]["total_deposits"], 25000.00)
            self.assertEqual(by_party["PARTY BETA"]["total_withdrawals"], 40000.00)
            self.assertEqual(by_party["PARTY BETA"]["net_difference"], -15000.00)

            # PDF & Excel exports include Bank vs Credit separation and DR/CR balance formatting
            eff_stmts = ws.get_effective_statements()
            pdf_bytes = export_full_pdf(txns, txns, eff_stmts, ws.state, ws.profile, "All Years Combined")
            pdf_txt = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf_bytes)).pages)
            self.assertIn("Account-Type Separation", pdf_txt)
            self.assertIn("35,000.00 DR", pdf_txt)
            self.assertIn("60,000.00 CR", pdf_txt)

            xlsx_bytes = export_full_workbook(txns, txns, eff_stmts, ws.state, "All Years Combined")
            wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
            ws1 = wb["Executive_Summary"]
            exec_vals = [ws1.cell(row=r, column=1).value for r in range(1, ws1.max_row + 1)]
            self.assertTrue(any("Account-Type Separation" in str(v or "") for v in exec_vals))
            self.assertIn("Dr", wb["Cleaned_Master_Ledger"]["M5"].number_format)

    def test_statement_mode_api_auto_liability_sign_swap_drcr_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            prof = ws.cm.create_client("Loan Client", default_home_branch="SHILLONG")
            _, uploads_dir, _, _ = ws.cm.get_client_paths(prof["id"])

            # Positive-only Loan/CC CSV (no DR suffix): Debit 5,00,000 -> bal 5,00,000; Credit 2,00,000 -> bal 3,00,000
            (uploads_dir / "cc_positive.csv").write_text(
                "Date,Particulars,Chq No,Withdrawal,Deposit,Balance\n"
                "01-04-2025,RTGS/UTR1111/VENDOR ONE,,500000.00,0.00,500000.00\n"
                "02-04-2025,NEFT/CR/2222/CLIENT TWO,,0.00,200000.00,300000.00\n"
                "03-04-2025,IMPS/DR/3333/VENDOR ONE,,50000.00,0.00,350000.00\n",
                encoding="utf-8",
            )
            # Statement with inverted Debit/Credit columns
            (uploads_dir / "swapped.csv").write_text(
                "Date,Particulars,Chq No,Withdrawal,Deposit,Balance\n"
                "05-04-2025,NEFT/CR/4444/CLIENT TWO,,10000.00,0.00,10000.00Cr\n"
                "06-04-2025,RTGS/UTR5555/VENDOR ONE,,0.00,4000.00,6000.00Cr\n",
                encoding="utf-8",
            )
            ws.cm.set_active_client(prof["id"])
            ws.load_active_client()

            app = app_mod.create_app(ws)
            httpd = make_server("127.0.0.1", 0, app)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # Before tagging as CC, cc_positive fails standard balance check
                _, st0 = _http_json(f"{base}/api/state?scope=all")
                cc_s0 = next(s for s in st0["statements"] if s["source_file"] == "cc_positive.csv")
                self.assertFalse(cc_s0["is_verified"])

                # Set cc_positive.csv to CC (Auto balance sign detects positive-outstanding loan format)
                code, res1 = _http_json(
                    f"{base}/api/statement/mode?scope=all&include_state=1",
                    method="POST",
                    payload={
                        "source_file": "cc_positive.csv",
                        "account_type": "CC",
                        "balance_mode": "auto",
                        "swap_dr_cr": False,
                    },
                )
                self.assertEqual(code, 200)
                cc_s1 = next(s for s in res1["state"]["statements"] if s["source_file"] == "cc_positive.csv")
                self.assertTrue(cc_s1["is_verified"], cc_s1["balance_errors"])
                self.assertEqual(cc_s1["account_type"], "CC")
                self.assertEqual(cc_s1["closing_balance"], -350000.00)
                self.assertTrue(res1["state"]["kpis"]["has_credit_accounts"])

                # Enable Swap Debit <-> Credit on swapped.csv
                code2, res2 = _http_json(
                    f"{base}/api/statement/mode?scope=all&include_state=1",
                    method="POST",
                    payload={
                        "source_file": "swapped.csv",
                        "account_type": "CURRENT",
                        "balance_mode": "standard",
                        "swap_dr_cr": True,
                    },
                )
                self.assertEqual(code2, 200)
                sw_s = next(s for s in res2["state"]["statements"] if s["source_file"] == "swapped.csv")
                self.assertTrue(sw_s["is_verified"], sw_s["balance_errors"])
                self.assertEqual(sw_s["computed_deposits"], 10000.00)
                self.assertEqual(sw_s["computed_withdrawals"], 4000.00)
            finally:
                httpd.shutdown()
                httpd.server_close()

            # Reload from SQLite in a fresh workspace instance and verify persistence
            ws2 = app_mod.create_workspace(data_dir=td, clean_start=False)
            ws2.cm.set_active_client(prof["id"])
            ws2.load_active_client()
            eff2 = {s.metadata.source_file: s for s in ws2.get_effective_statements()}
            self.assertEqual(eff2["cc_positive.csv"].metadata.account_type, "CC")
            self.assertTrue(eff2["cc_positive.csv"].reconciliation.is_verified)
            self.assertEqual(float(eff2["cc_positive.csv"].reconciliation.closing_balance), -350000.00)
            self.assertTrue(eff2["swapped.csv"].reconciliation.is_verified)
            self.assertEqual(float(eff2["swapped.csv"].reconciliation.computed_deposits), 10000.00)


if __name__ == "__main__":
    unittest.main()
