"""Tests for the Self/Own Transfer Finder & Review Modal (scanner + API routes)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from wsgiref.simple_server import make_server

import app as app_mod
from cleaner.aggregator import find_contra_pairs, find_self_transfer_candidates
from cleaner.classifier import classify_transaction
from parsers.models import ParsedStatement, RawTransaction, ReconciliationReport, StatementMetadata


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


def _make_raw(
    txn_id: str,
    d: date,
    particulars: str,
    wd: str = "0.00",
    dep: str = "0.00",
    bal: str = "10000.00",
    source_file: str = "sbi.csv",
    bank_name: str = "State Bank of India",
    account_no: str = "111122223333",
    account_label: str = "SBI Current (..3333)",
    ref: str = "",
    row_idx: int = 1,
) -> RawTransaction:
    return RawTransaction(
        txn_id=txn_id,
        date=d,
        particulars=particulars,
        chq_no=ref,
        withdrawal=Decimal(wd),
        deposit=Decimal(dep),
        balance=Decimal(bal),
        balance_type="Cr",
        page_no=1,
        row_idx=row_idx,
        source_file=source_file,
        bank_name=bank_name,
        account_no=account_no,
        account_type="CURRENT",
        account_label=account_label,
    )


def _make_stmt(source_file: str, bank_name: str, account_no: str, rows: list[RawTransaction]) -> ParsedStatement:
    meta = StatementMetadata(
        source_file=source_file,
        file_path=f"/tmp/{source_file}",
        bank_name=bank_name,
        account_no=account_no,
        account_holder="TEST HOLDER",
        ifsc="SBIN0000001",
        home_branch="SHILLONG",
        period_from="01-04-2025",
        period_to="30-04-2025",
        page_count=1,
        is_readonly=False,
        account_type="CURRENT",
        account_label=f"{bank_name} (..{account_no[-4:]})",
        parser_used="csv",
        is_ocr=False,
    )
    rep = ReconciliationReport(
        source_file=source_file,
        txn_count=len(rows),
        computed_withdrawals=sum((r.withdrawal for r in rows), Decimal("0.00")),
        expected_withdrawals=None,
        computed_deposits=sum((r.deposit for r in rows), Decimal("0.00")),
        expected_deposits=None,
        closing_balance=rows[-1].balance if rows else Decimal("0.00"),
        expected_closing_balance=None,
        page_checks=[],
        balance_errors=[],
        is_verified=True,
        verification_mode="synthetic",
        brought_forward=None,
    )
    return ParsedStatement(metadata=meta, transactions=rows, reconciliation=rep)


class TestSelfTransferModal(unittest.TestCase):
    def test_sbi_utr_extraction_and_amount_date_only_fallback(self) -> None:
        # Sparse SBI debit with UTR only in particulars, HDFC credit with same UTR
        wd_utr = classify_transaction(
            _make_raw(
                "w_utr",
                date(2025, 4, 5),
                "TO TRANSFER UTR NO: SBINH25095123456",
                wd="75000.00",
                source_file="sbi.csv",
                bank_name="State Bank of India",
                account_no="111100001111",
                account_label="SBI Current (..1111)",
            )
        )
        wd_utr.reference_no = ""  # simulate missing extracted ref
        wd_utr.entity_group = "THIRD_PARTY"
        cr_utr = classify_transaction(
            _make_raw(
                "c_utr",
                date(2025, 4, 6),
                "NEFT CR-SBINH25095123456-UNKNOWN SENDER",
                dep="75000.00",
                source_file="hdfc.csv",
                bank_name="HDFC Bank",
                account_no="222200002222",
                account_label="HDFC Savings (..2222)",
            )
        )
        cr_utr.entity_group = "THIRD_PARTY"

        # Sparse amount+date only pair (no UTR, no name, no account hint)
        wd_amt = classify_transaction(
            _make_raw(
                "w_amt",
                date(2025, 4, 10),
                "WDL TFR MISC",
                wd="12345.00",
                source_file="sbi.csv",
                bank_name="State Bank of India",
                account_no="111100001111",
                account_label="SBI Current (..1111)",
                row_idx=2,
            )
        )
        cr_amt = classify_transaction(
            _make_raw(
                "c_amt",
                date(2025, 4, 11),
                "CREDIT ENTRY",
                dep="12345.00",
                source_file="hdfc.csv",
                bank_name="HDFC Bank",
                account_no="222200002222",
                account_label="HDFC Savings (..2222)",
                row_idx=2,
            )
        )

        # Conservative auto-pairing must NOT return the amount+date-only pair
        auto_pairs = find_contra_pairs([wd_utr, cr_utr, wd_amt, cr_amt], max_days=3)
        self.assertEqual(auto_pairs, [])

        # Candidate scanner returns exact_utr (high) AND amount_date_only (low)
        res = find_self_transfer_candidates(
            [wd_utr, cr_utr, wd_amt, cr_amt],
            max_days=3,
            include_amount_only=True,
        )
        self.assertEqual(res["summary"]["total_pairs"], 2)
        by_reason = {p["match_reason"]: p for p in res["pairs"]}
        self.assertIn("exact_utr", by_reason)
        self.assertEqual(by_reason["exact_utr"]["confidence"], "high")
        self.assertIn("SBINH25095123456", by_reason["exact_utr"]["match_detail"])
        self.assertTrue(by_reason["exact_utr"]["needs_review"])
        self.assertIn("amount_date_only", by_reason)
        self.assertEqual(by_reason["amount_date_only"]["confidence"], "low")

        # Turning off include_amount_only drops tier 5
        res_strict = find_self_transfer_candidates(
            [wd_utr, cr_utr, wd_amt, cr_amt],
            max_days=3,
            include_amount_only=False,
        )
        self.assertEqual(res_strict["summary"]["total_pairs"], 1)
        self.assertEqual(res_strict["pairs"][0]["match_reason"], "exact_utr")

    def test_api_candidates_search_filters_apply_and_lock_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=Path(td) / "data", clean_start=True, require_client_pick=False)
            bottle_app = app_mod.create_app(ws)
            srv = make_server(
                "127.0.0.1",
                0,
                bottle_app,
                server_class=app_mod._ThreadedWSGIServer,
                handler_class=app_mod._FastWSGIHandler,
            )
            port = srv.server_port
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            base = f"http://127.0.0.1:{port}"
            try:
                st, res = _http_json(f"{base}/api/clients", "POST", {"name": "SelfTransferTest"})
                self.assertEqual(st, 200)

                r_wd = _make_raw(
                    "st_wd1",
                    date(2025, 4, 8),
                    "TO TRANSFER UTR NO: SBINR25098765432",
                    wd="50000.00",
                    bal="50000.00",
                    source_file="sbi.csv",
                    bank_name="State Bank of India",
                    account_no="111100001111",
                    account_label="SBI (..1111)",
                )
                r_cr = _make_raw(
                    "st_cr1",
                    date(2025, 4, 8),
                    "BY NEFT SBINR25098765432",
                    dep="50000.00",
                    bal="50000.00",
                    source_file="hdfc.csv",
                    bank_name="HDFC Bank",
                    account_no="222200002222",
                    account_label="HDFC (..2222)",
                )
                r_un = _make_raw(
                    "st_un1",
                    date(2025, 4, 15),
                    "SELF DEPOSIT",
                    dep="9000.00",
                    bal="59000.00",
                    source_file="hdfc.csv",
                    bank_name="HDFC Bank",
                    account_no="222200002222",
                    account_label="HDFC (..2222)",
                    row_idx=2,
                )
                r_un.assigned_category = "SELF_OWN"
                r_un.assigned_party = "OWN A/C"

                with ws.lock:
                    ws.upsert_loaded_statement(_make_stmt("sbi.csv", "State Bank of India", "111100001111", [r_wd]), "sha_sbi", "m1")
                    ws.upsert_loaded_statement(_make_stmt("hdfc.csv", "HDFC Bank", "222200002222", [r_cr, r_un]), "sha_hdfc", "m1")

                # Classify unmatched single leg explicitly as SELF_OWN via API
                st, _ = _http_json(
                    f"{base}/api/self-transfers/apply",
                    "POST",
                    {"single_updates": [{"txn_id": "st_un1", "party_name": "OWN A/C", "entity_group": "SELF_OWN"}]},
                )
                self.assertEqual(st, 200)

                # Fetch candidates
                st, cand = _http_json(f"{base}/api/self-transfers/candidates?only_unclassified=1&search=SBINR25098765432")
                self.assertEqual(st, 200)
                self.assertEqual(len(cand["pairs"]), 1)
                pair = cand["pairs"][0]
                self.assertEqual(pair["match_reason"], "exact_utr")
                self.assertTrue(pair["suggested_party_name"].startswith("SELF TRANSFER ("))
                self.assertEqual(len(cand["unmatched_self"]), 0)  # filtered out by search

                # Invalid category rejected
                st, _ = _http_json(
                    f"{base}/api/self-transfers/apply",
                    "POST",
                    {
                        "items": [
                            {
                                "debit_txn_id": "st_wd1",
                                "credit_txn_id": "st_cr1",
                                "party_name": pair["suggested_party_name"],
                                "entity_group": "INVALID_CAT",
                            }
                        ]
                    },
                )
                self.assertEqual(st, 400)

                # Apply pair validly and verify both legs locked & unified
                custom_party = "SELF TRANSFER (SBI ..1111 ↔ HDFC ..2222)"
                st, app_res = _http_json(
                    f"{base}/api/self-transfers/apply?include_state=1",
                    "POST",
                    {
                        "items": [
                            {
                                "debit_txn_id": "st_wd1",
                                "credit_txn_id": "st_cr1",
                                "party_name": custom_party,
                                "entity_group": "SELF_OWN",
                                "overwrite_locked": False,
                            }
                        ]
                    },
                )
                self.assertEqual(st, 200, app_res)
                self.assertEqual(app_res["updated_rows"], 2)
                self.assertEqual(app_res["applied_pairs"], 1)

                # Re-running with overwrite_locked=False skips locked legs
                st, skip_res = _http_json(
                    f"{base}/api/self-transfers/apply",
                    "POST",
                    {
                        "items": [
                            {
                                "debit_txn_id": "st_wd1",
                                "credit_txn_id": "st_cr1",
                                "party_name": "OTHER LABEL",
                                "entity_group": "THIRD_PARTY",
                                "overwrite_locked": False,
                            }
                        ]
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(skip_res["updated_rows"], 0)
                self.assertEqual(skip_res["skipped_locked_rows"], 2)

                # Re-running with overwrite_locked=True updates them
                st, ow_res = _http_json(
                    f"{base}/api/self-transfers/apply",
                    "POST",
                    {
                        "items": [
                            {
                                "debit_txn_id": "st_wd1",
                                "credit_txn_id": "st_cr1",
                                "party_name": pair["suggested_party_name"],
                                "entity_group": "SELF_OWN",
                                "overwrite_locked": True,
                            }
                        ]
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(ow_res["updated_rows"], 2)

                # Needs review filter now returns 0 pairs
                st, after = _http_json(f"{base}/api/self-transfers/candidates?only_unclassified=1")
                self.assertEqual(st, 200)
                self.assertEqual(len(after["pairs"]), 0)
                self.assertEqual(len(after["unmatched_self"]), 1)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
