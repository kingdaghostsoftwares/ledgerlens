"""Tests for SQLite WorkspaceStore, 6,000-transaction performance, pagination, and incremental uploads."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.parse
import urllib.request
from wsgiref.simple_server import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_mod
from parsers.models import (
    PageCheck,
    ParsedStatement,
    RawTransaction,
    ReconciliationReport,
    StatementMetadata,
)
from workspace.store import WorkspaceStore


def _build_large_csv(num_rows: int = 6000, num_parties: int = 1600) -> bytes:
    lines = ["Date,Particulars,Withdrawal,Deposit,Balance"]
    start_d = date(2024, 4, 1)
    bal = Decimal("1000000.00")
    for i in range(num_rows):
        d = start_d + timedelta(days=i // 20)
        party_idx = i % num_parties
        amt = Decimal(f"{(i % 97) + 10}.25")
        if i % 2 == 0:
            bal += amt
            w_s, d_s = "", f"{amt:.2f}"
            part = f"NEFT/CR/UTR{100000 + i}/PARTY_{party_idx:04d}_TRADERS"
        else:
            bal -= amt
            w_s, d_s = f"{amt:.2f}", ""
            part = f"IMPS/DR/{200000 + i}/PARTY_{party_idx:04d}_TRADERS"
        lines.append(f"{d.strftime('%d-%m-%Y')},{part},{w_s},{d_s},{bal:.2f}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _upload_multipart(base: str, fname: str, raw_bytes: bytes, mapping_obj: dict | None = None) -> tuple[int, dict]:
    boundary = "----BoundaryPerfTest789"
    parts: list[bytes] = [
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{fname}\"\r\n"
            f"Content-Type: text/csv\r\n\r\n"
        ).encode("utf-8")
        + raw_bytes
        + b"\r\n"
    ]
    if mapping_obj is not None:
        parts.append(
            (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"mapping\"\r\n\r\n"
                + json.dumps(mapping_obj)
                + "\r\n"
            ).encode("utf-8")
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    rq = urllib.request.Request(
        f"{base}/api/upload",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(rq, timeout=30) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestPerformanceAndStore(unittest.TestCase):
    def test_sqlite_store_roundtrip_6000_txns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "workspace.db"
            store = WorkspaceStore(db_path)

            meta = StatementMetadata(
                source_file="big_stmt.csv",
                file_path=str(Path(td) / "big_stmt.csv"),
                bank_name="Test Bank",
                account_no="1234567890",
                account_holder="TEST USER",
                ifsc="TEST0000001",
                home_branch="SHILLONG",
                period_from="01-04-2024",
                period_to="31-03-2025",
                page_count=1,
                is_readonly=False,
                account_type="CURRENT",
                parser_used="tabular",
            )
            txns: list[RawTransaction] = []
            tot_w = Decimal("0.00")
            tot_d = Decimal("0.00")
            bal = Decimal("10000.00")
            d0 = date(2024, 4, 1)
            for i in range(6000):
                d = d0 + timedelta(days=i // 20)
                amt = Decimal("125.50")
                w = amt if i % 2 else Decimal("0.00")
                dep = Decimal("0.00") if i % 2 else amt
                tot_w += w
                tot_d += dep
                bal = bal + dep - w
                txns.append(
                    RawTransaction(
                        txn_id=f"tx_{i:05d}",
                        date=d,
                        particulars=f"NEFT PARTY_{i % 500}",
                        chq_no="",
                        withdrawal=w,
                        deposit=dep,
                        balance=bal,
                        balance_type="Cr",
                        page_no=1,
                        row_idx=i + 1,
                        source_file="big_stmt.csv",
                        bank_name="Test Bank",
                        account_no="1234567890",
                        account_type="CURRENT",
                        account_label=meta.account_label,
                    )
                )

            rep = ReconciliationReport(
                source_file="big_stmt.csv",
                txn_count=6000,
                computed_withdrawals=tot_w,
                expected_withdrawals=tot_w,
                computed_deposits=tot_d,
                expected_deposits=tot_d,
                closing_balance=bal,
                expected_closing_balance=bal,
                page_checks=[PageCheck(1, tot_w, tot_w, tot_d, tot_d, bal, bal, True)],
                balance_errors=[],
                is_verified=True,
            )
            parsed = ParsedStatement(metadata=meta, transactions=txns, reconciliation=rep)
            store.upsert_statement(parsed, "deadbeef" * 8, 123456, 987654321, "mhash1")

            loaded = store.get_statement_if_fresh("big_stmt.csv", 123456, 987654321, "mhash1", False)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(len(loaded.transactions), 6000)
            self.assertEqual(loaded.reconciliation.computed_deposits, tot_d)
            self.assertEqual(loaded.reconciliation.computed_withdrawals, tot_w)
            self.assertEqual(loaded.transactions[-1].balance, bal)
            self.assertEqual(store.find_duplicate_by_sha256("deadbeef" * 8), "big_stmt.csv")
            self.assertIsNone(store.find_duplicate_by_sha256("deadbeef" * 8, exclude_source_file="big_stmt.csv"))

            store.prune_missing(set())
            self.assertIsNone(store.get_statement_if_fresh("big_stmt.csv", 123456, 987654321, "mhash1", False))

    def test_6000_txns_http_state_pagination_and_incremental_upload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            try:
                req = urllib.request.Request(
                    f"{base}/api/clients",
                    data=json.dumps({"name": "Large Scale Client", "default_home_branch": "SHILLONG"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as r:
                    cid = json.loads(r.read().decode("utf-8"))["profile"]["id"]

                csv_bytes = _build_large_csv(6000, 1600)
                mapping = {
                    "header_row_index": 0,
                    "column_map": {"date": 0, "particulars": 1, "withdrawal": 2, "deposit": 3, "balance": 4},
                    "bank_name": "Test Bank",
                    "account_type": "CURRENT",
                }
                status, up_res = _upload_multipart(base, "large_6000.csv", csv_bytes, mapping)
                self.assertEqual(status, 200)
                self.assertEqual(up_res["statement"]["txn_count"], 6000)

                # First /api/state populates cleaned cache; payload must be lean (< 1.5 MB)
                t0 = time.perf_counter()
                with urllib.request.urlopen(f"{base}/api/state?scope=all") as r:
                    raw_state = r.read()
                dt_first = time.perf_counter() - t0
                st = json.loads(raw_state.decode("utf-8"))
                self.assertEqual(st["kpis"]["txn_count"], 6000)
                self.assertEqual(st["transaction_total"], 6000)
                self.assertEqual(st["transactions"], [])
                self.assertLess(len(raw_state), 1_500_000)
                self.assertLess(dt_first, 3.0)

                # Cached /api/state call should be fast
                t1 = time.perf_counter()
                with urllib.request.urlopen(f"{base}/api/state?scope=all") as r:
                    _ = r.read()
                dt_cached = time.perf_counter() - t1
                self.assertLess(dt_cached, 1.0)

                # Paginated /api/transactions
                t2 = time.perf_counter()
                with urllib.request.urlopen(f"{base}/api/transactions?scope=all&page=1&page_size=100") as r:
                    pg = json.loads(r.read().decode("utf-8"))
                dt_page = time.perf_counter() - t2
                self.assertEqual(pg["total"], 6000)
                self.assertEqual(pg["total_pages"], 60)
                self.assertEqual(len(pg["items"]), 100)
                self.assertLess(dt_page, 0.5)

                # Paginated /api/party-detail
                first_party = st["party_tallies"][0]["party_name"]
                with urllib.request.urlopen(
                    f"{base}/api/party-detail?scope=all&party={urllib.parse.quote(first_party)}&page=1&page_size=50"
                ) as r:
                    pd = json.loads(r.read().decode("utf-8"))
                self.assertEqual(pd["party_name"], first_party)
                self.assertGreaterEqual(pd["total"], 1)
                self.assertIn("running_party_net", pd["transactions"][0])

                # Uploading a second small file must NOT re-parse large_6000.csv
                small_csv = (
                    "Date,Particulars,Withdrawal,Deposit,Balance\n"
                    "01-05-2024,NEFT/CR/999/SMALL PARTY,,500.00,500.00\n"
                ).encode("utf-8")
                with patch("app.parse_any_statement", wraps=app_mod.parse_any_statement) as spy_parse:
                    st2, _ = _upload_multipart(base, "small_extra.csv", small_csv, mapping)
                    self.assertEqual(st2, 200)
                    parsed_files = [Path(c.args[0]).name for c in spy_parse.call_args_list]
                    self.assertEqual(parsed_files, ["small_extra.csv"])

                # Reloading workspace from disk should read large_6000.csv & small_extra.csv from SQLite without parsing
                with patch("app.parse_any_statement", side_effect=AssertionError("Should read from SQLite cache")):
                    ws2 = app_mod.create_workspace(data_dir=td, clean_start=True)
                    self.assertEqual(sum(s.reconciliation.txn_count for s in ws2.statements), 6001)

                # Deleting client must remove workspace.db cleanly on Windows
                d_req = urllib.request.Request(f"{base}/api/clients/{cid}", method="DELETE")
                with urllib.request.urlopen(d_req) as r:
                    self.assertEqual(r.status, 200)
                self.assertFalse((Path(td) / "clients" / cid).exists())
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
