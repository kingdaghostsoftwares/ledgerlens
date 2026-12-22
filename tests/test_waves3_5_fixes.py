"""Regression tests for Waves 3, 4, and 5 fixes (store, API, normalizer, classifier, dedup, aggregator, CLI/packaging)."""

from __future__ import annotations

import contextlib
from datetime import date
from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock
from wsgiref.simple_server import make_server

import app as app_mod
from cleaner.aggregator import (
    annotate_cts_pairs,
    build_audit_alerts,
    build_monthly_summary,
    filter_transactions,
    find_contra_pairs,
)
from cleaner.classifier import (
    _extract_rtgs_neft_party,
    _is_holder_name,
    classify_transaction,
    get_category_definitions,
)
from cleaner.dedup import analyze_overlaps_and_deduplicate
from cleaner.normalizer import (
    apply_saved_aliases_for_new_statement,
    cluster_and_apply_merges,
    reconcile_statement_transactions,
    resolve_alias,
)
import cli as cli_mod
from parsers.models import ParsedStatement, RawTransaction, ReconciliationReport, StatementMetadata
from workspace.store import WorkspaceStore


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


def _upload_multipart(
    base: str,
    filename: str,
    content: bytes,
    mapping: dict | None = None,
    content_type: str = "application/octet-stream",
) -> tuple[int, dict]:
    boundary = "----LLWaves35Boundary"
    parts: list[bytes] = []
    if mapping is not None:
        parts.extend(
            [
                f"--{boundary}\r\n".encode("utf-8"),
                b'Content-Disposition: form-data; name="mapping"\r\n\r\n',
                json.dumps(mapping).encode("utf-8"),
                b"\r\n",
            ]
        )
    parts.extend(
        [
            f"--{boundary}\r\n".encode("utf-8"),
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode("utf-8"),
            f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"),
            content,
            b"\r\n",
            f"--{boundary}--\r\n".encode("utf-8"),
        ]
    )
    body = b"".join(parts)
    req = urllib.request.Request(
        f"{base}/api/upload",
        data=body,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"error": raw}


def _make_raw(
    txn_id: str,
    d: date,
    particulars: str,
    wd: str = "0.00",
    dep: str = "0.00",
    bal: str | None = "1000.00",
    source_file: str = "s1.csv",
    bank_name: str = "State Bank of India",
    account_no: str = "000123456789",
    account_type: str = "CURRENT",
    account_label: str = "SBI Current (..6789)",
    row_idx: int = 1,
    page_no: int = 1,
) -> RawTransaction:
    return RawTransaction(
        txn_id=txn_id,
        date=d,
        particulars=particulars,
        chq_no="",
        withdrawal=Decimal(wd),
        deposit=Decimal(dep),
        balance=None if bal is None else Decimal(bal),
        balance_type="Cr",
        page_no=page_no,
        row_idx=row_idx,
        source_file=source_file,
        bank_name=bank_name,
        account_no=account_no,
        account_type=account_type,
        account_label=account_label,
    )


def _make_stmt(
    source_file: str,
    bank_name: str,
    account_no: str,
    rows: list[RawTransaction],
    period_from: str = "01-04-2025",
    period_to: str = "30-04-2025",
    is_verified: bool = True,
    closing_balance: Decimal | None = Decimal("1000.00"),
) -> ParsedStatement:
    meta = StatementMetadata(
        source_file=source_file,
        file_path=f"/tmp/{source_file}",
        bank_name=bank_name,
        account_no=account_no,
        account_holder="TEST HOLDER",
        ifsc="SBIN0000001",
        home_branch="SHILLONG",
        period_from=period_from,
        period_to=period_to,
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
        closing_balance=closing_balance,
        expected_closing_balance=None,
        page_checks=[],
        balance_errors=[],
        is_verified=is_verified,
        verification_mode="synthetic",
        brought_forward=None,
    )
    return ParsedStatement(metadata=meta, transactions=rows, reconciliation=rep)


class Wave3StoreAndApiTests(unittest.TestCase):
    def _start_server(self, data_dir: Path):
        ws = app_mod.create_workspace(data_dir=data_dir, clean_start=True, require_client_pick=False)
        bottle_app = app_mod.create_app(ws)
        srv = make_server("127.0.0.1", 0, bottle_app, server_class=app_mod._ThreadedWSGIServer, handler_class=app_mod._FastWSGIHandler)
        port = srv.server_port
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        return ws, srv, f"http://127.0.0.1:{port}"

    def test_store_delete_builtin_noop_and_remark_only_override_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "workspace.db"
            store = WorkspaceStore(db_path)
            st = _make_stmt(
                "s1.csv",
                "HDFC Bank",
                "1234567890",
                [_make_raw("t_rem", date(2025, 4, 2), "NEFT/CR/1/ALPHA CORP", dep="500.00", bal="500.00", bank_name="HDFC Bank")],
            )
            store.upsert_statement(st, "sha1", 0, 0, "m1")
            store.set_txn_override("t_rem", {"party_name": "", "entity_group": "", "remark": "keep remark only"})
            store.upsert_category("THIRD_PARTY", "Third Party", "#2563eb", is_builtin=True, include_in_party_tally=True, sort_order=0)
            store.delete_category("THIRD_PARTY", reassign_to="SELF_OWN")

            loaded = store.load_workspace_state()
            self.assertIn("THIRD_PARTY", loaded["categories"])
            # Bulk updates must NOT promote remark-only overrides into category/party overrides
            store.update_txn_category_bulk(["t_rem"], "SELF_OWN", lock=True)
            store.update_txn_party_bulk(["t_rem"], "NEW PARTY", new_category=None, lock_party=True)
            ov = store.load_workspace_state()["txn_overrides"]["t_rem"]
            self.assertEqual(ov["entity_group"], "")
            self.assertEqual(ov["party_name"], "")
            self.assertEqual(ov["remark"], "keep remark only")

    def test_api_upload_unlock_delete_categories_overrides_and_client_home_branch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws, srv, base = self._start_server(Path(td) / "data")
            try:
                st, res = _http_json(
                    f"{base}/api/clients",
                    "POST",
                    {"name": "Wave3 Client", "default_home_branch": "SHILLONG"},
                )
                self.assertEqual(st, 200)
                cid = res["profile"]["id"]

                # Upload valid CSV
                valid_csv = (
                    "Date,Description,Debit,Credit,Balance\n"
                    "01-04-2025,NEFT/CR/1001/ACME LTD,,1000.00,1000.00\n"
                ).encode("utf-8")
                mapping = {"date": "Date", "particulars": "Description", "withdrawal": "Debit", "deposit": "Credit", "balance": "Balance"}
                st, res = _upload_multipart(base, "stmt.csv", valid_csv, mapping=mapping, content_type="text/csv")
                self.assertEqual(st, 200, res)
                orig_bytes = (ws.uploads_dir / "stmt.csv").read_bytes()

                # Corrupt upload with same name must NOT clobber existing file on disk
                bad_csv = b"not a valid csv\n"
                st, res = _upload_multipart(base, "stmt.csv", bad_csv, mapping=mapping, content_type="text/csv")
                self.assertEqual(st, 400, res)
                self.assertEqual((ws.uploads_dir / "stmt.csv").read_bytes(), orig_bytes)

                # DELETE /api/files/%2e%2e returns 400
                st, _ = _http_json(f"{base}/api/files/%2e%2e", "DELETE")
                self.assertEqual(st, 400)

                # Create category: reject bad hex color (400) and duplicate label (409)
                st, _ = _http_json(f"{base}/api/categories", "POST", {"label": "Suppliers", "color": "not-a-color"})
                self.assertEqual(st, 400)
                st, cat_res = _http_json(f"{base}/api/categories", "POST", {"label": "Suppliers", "color": "#112233"})
                self.assertEqual(st, 200, cat_res)
                cat_code = cat_res["category"]["code"]
                st, _ = _http_json(f"{base}/api/categories", "POST", {"label": "suppliers", "color": "#445566"})
                self.assertEqual(st, 409)

                # Deleting custom category with bogus reassign_to returns 400
                st, _ = _http_json(f"{base}/api/categories/{cat_code}?reassign_to=BOGUS_CAT", "DELETE")
                self.assertEqual(st, 400)

                # api_txn_override: unknown txn_id -> 404; unknown entity_group -> 400; clearing sticky flags works
                st, _ = _http_json(f"{base}/api/transaction/override", "POST", {"txn_id": "nonexistent_id", "remark": "x"})
                self.assertEqual(st, 404)

                txn_id = ws.statements[0].transactions[0].txn_id
                st, _ = _http_json(f"{base}/api/transaction/override", "POST", {"txn_id": txn_id, "entity_group": "NO_SUCH_GROUP"})
                self.assertEqual(st, 400)
                st, _ = _http_json(
                    f"{base}/api/transaction/override",
                    "POST",
                    {"txn_id": txn_id, "recalc_balance": True, "cascade_balance": True},
                )
                self.assertEqual(st, 200)
                self.assertTrue(ws.state["txn_overrides"][txn_id].get("recalc_balance"))
                self.assertTrue(ws.state["txn_overrides"][txn_id].get("cascade_balance"))
                st, _ = _http_json(
                    f"{base}/api/transaction/override",
                    "POST",
                    {"txn_id": txn_id, "recalc_balance": False, "cascade_balance": False},
                )
                self.assertEqual(st, 200)
                self.assertFalse(ws.state["txn_overrides"][txn_id].get("recalc_balance", False))
                self.assertFalse(ws.state["txn_overrides"][txn_id].get("cascade_balance", False))

                # PUT /api/clients/<id> syncs default_home_branch to settings.home_branch
                st, _ = _http_json(f"{base}/api/clients/{cid}", "PUT", {"default_home_branch": "GUWAHATI"})
                self.assertEqual(st, 200)
                self.assertEqual(ws.state["home_branch"], "GUWAHATI")
                self.assertEqual(ws.store.load_workspace_state()["home_branch"], "GUWAHATI")

                # api_unlock_existing with save_password=False unlocks and loads without saving to vault
                locked_pdf = ws.uploads_dir / "locked_doc.pdf"
                locked_pdf.write_bytes(b"%PDF-1.4 dummy")
                ws.locked_files.append("locked_doc.pdf")
                fake_parsed = _make_stmt(
                    "locked_doc.pdf",
                    "HDFC Bank",
                    "999900001111",
                    [_make_raw("lk1", date(2025, 4, 3), "NEFT/CR/99/BETA CORP", dep="200.00", bal="200.00", source_file="locked_doc.pdf", bank_name="HDFC Bank", account_no="999900001111")],
                )
                with mock.patch.object(app_mod, "parse_any_statement", return_value=(fake_parsed, "secret")):
                    st, res = _http_json(
                        f"{base}/api/files/unlock",
                        "POST",
                        {"file_name": "locked_doc.pdf", "password": "secret", "save_password": False},
                    )
                self.assertEqual(st, 200, res)
                self.assertNotIn("locked_doc.pdf", ws.locked_files)
                self.assertTrue(any(s.metadata.source_file == "locked_doc.pdf" for s in ws.statements))
                self.assertEqual(ws.vault.get_passwords(), [])

                # Manual statement rename preserves frozen assignments & remaps overrides
                st, res = _http_json(
                    f"{base}/api/statement/manual",
                    "POST",
                    {
                        "statement_name": "ManualOld",
                        "bank_name": "Test Bank",
                        "account_no": "55556666",
                        "opening_balance": "0",
                        "rows": [{"date": "2025-04-04", "particulars": "NEFT/CR/1/GAMMA LTD", "deposit": "300"}],
                    },
                )
                self.assertEqual(st, 200, res)
                old_tid = next(s for s in ws.statements if s.metadata.source_file == "ManualOld").transactions[0].txn_id
                st, _ = _http_json(
                    f"{base}/api/transaction/override",
                    "POST",
                    {"txn_id": old_tid, "party_name": "GAMMA CANONICAL", "entity_group": cat_code, "remark": "keep me"},
                )
                self.assertEqual(st, 200)
                st, res = _http_json(
                    f"{base}/api/statement/manual/ManualOld",
                    "PUT",
                    {
                        "statement_name": "ManualNew",
                        "bank_name": "Test Bank",
                        "account_no": "55556666",
                        "opening_balance": "0",
                        "rows": [{"date": "2025-04-04", "particulars": "NEFT/CR/1/GAMMA LTD", "deposit": "300"}],
                    },
                )
                self.assertEqual(st, 200, res)
                renamed_st = next(s for s in ws.statements if s.metadata.source_file == "ManualNew")
                r0 = renamed_st.transactions[0]
                self.assertEqual(r0.assigned_party, "GAMMA CANONICAL")
                self.assertEqual(r0.assigned_category, cat_code)
                self.assertEqual(ws.state["txn_overrides"][r0.txn_id]["remark"], "keep me")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_duplicate_filename_across_linked_folders_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = root / "folder1"
            f2 = root / "folder2"
            f1.mkdir()
            f2.mkdir()
            (f1 / "dup.csv").write_text("Date,Desc,Amount\n01-04-2025,A,10\n", encoding="utf-8")
            (f2 / "dup.csv").write_text("Date,Desc,Amount\n02-04-2025,B,20\n", encoding="utf-8")
            ws = app_mod.create_workspace(data_dir=root / "data", clean_start=True, require_client_pick=False)
            ws.cm.create_client(name="DupTest", linked_folders=[str(f1), str(f2)])
            ws.load_active_client(force_reload=True)
            self.assertTrue(any("Skipped duplicate filename" in e for e in ws.load_errors), ws.load_errors)


class Wave4CleanerTests(unittest.TestCase):
    def test_option_a_does_not_revert_party_when_unrelated_alias_exists(self) -> None:
        raw = _make_raw("n1", date(2025, 4, 2), "NEFT/CR/100/ACME TRADING")
        t = classify_transaction(raw)
        t.raw_party = "ACME TRADING"
        t.party_name = "ACME CANONICAL"
        state = {"aliases": {"OTHER PARTY": "OTHER CANONICAL"}}
        updates = apply_saved_aliases_for_new_statement([t], state)
        self.assertEqual(updates, {})

    def test_cluster_and_apply_merges_breaks_two_cycle(self) -> None:
        aliases = {"A": "B", "B": "A", "C": "D"}
        cluster_and_apply_merges([("X", "Y")], {"X": 2, "Y": 1}, aliases)
        self.assertNotEqual(aliases.get("A"), "B")
        self.assertEqual(resolve_alias("A", aliases), "A")
        self.assertEqual(resolve_alias("B", aliases), "B")
        self.assertEqual(aliases.get("Y"), "X")

    def test_filter_transactions_disjoint_include_and_party_mode(self) -> None:
        t = classify_transaction(_make_raw("f1", date(2025, 4, 2), "NEFT/CR/100/ACME"))
        res = filter_transactions([t], include_categories=["SELF_OWN"], party_mode="THIRD_PARTY")
        self.assertEqual(res, [])

    def test_classifier_guards_and_upi_separator(self) -> None:
        self.assertEqual(_extract_rtgs_neft_party("NEFT: /"), ("NEFT:", ""))
        self.assertEqual(_extract_rtgs_neft_party("/"), ("/", ""))
        self.assertFalse(_is_holder_name("KUMAR", ["KUMAR ENTERPRISES"]))
        t_upi = classify_transaction(_make_raw("u1", date(2025, 4, 2), "UPI-M/S ACME TRADERS-123456789012-PAY"))
        self.assertEqual(t_upi.party_name, "M/S ACME TRADERS")
        defs = get_category_definitions({"categories": {"CUSTOM_A": {"label": "Custom A", "sort_order": "bad"}}})
        self.assertTrue(any(d["code"] == "CUSTOM_A" for d in defs))

    def test_contra_matching_guards_and_global_utr_priority(self) -> None:
        # "TOWN" / "GODOWN" must NOT match as "OWN"
        wd_bad = classify_transaction(
            _make_raw("w_bad", date(2025, 4, 2), "NEFT/DR/111111/GODOWN RENT", wd="500.00", account_no="111100001111")
        )
        wd_bad.entity_group = "SELF_OWN"
        cr_bad = classify_transaction(
            _make_raw("c_bad", date(2025, 4, 2), "NEFT/CR/222222/TOWN HALL", dep="500.00", account_no="222200002222", bank_name="HDFC Bank")
        )
        self.assertEqual(find_contra_pairs([wd_bad, cr_bad]), [])

        # Global assignment: UTR match between wd2 and cr1 beats weaker match between wd1 and cr1
        wd1 = classify_transaction(
            _make_raw("wd1", date(2025, 4, 1), "TO SELF TRANSFER", wd="1000.00", account_no="111111111111", row_idx=1)
        )
        wd1.entity_group = "SELF_OWN"
        wd2 = classify_transaction(
            _make_raw("wd2", date(2025, 4, 2), "NEFT/DR/UTR998877/OWN", wd="1000.00", account_no="111111111111", row_idx=2)
        )
        wd2.entity_group = "SELF_OWN"
        wd2.reference_no = "UTR998877"
        cr1 = classify_transaction(
            _make_raw("cr1", date(2025, 4, 2), "NEFT/CR/UTR998877/OWN", dep="1000.00", account_no="222222222222", bank_name="HDFC Bank", row_idx=1)
        )
        cr1.entity_group = "SELF_OWN"
        cr1.reference_no = "UTR998877"
        pairs = find_contra_pairs([wd1, wd2, cr1])
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][0].txn_id, "wd2")
        self.assertEqual(pairs[0][1].txn_id, "cr1")

    def test_dedup_bank_acct_normalization_and_winner_never_covered(self) -> None:
        r_hi = _make_raw("h1", date(2025, 4, 2), "NEFT/CR/1/X", dep="100.00", bal="100.00", source_file="sbi_full.pdf", bank_name="SBI", account_no="000123456789")
        r_lo = _make_raw("l1", date(2025, 4, 2), "NEFT/CR/1/X", dep="100.00", bal="100.00", source_file="sbi_sub.pdf", bank_name="State Bank of India", account_no="123456789")
        st_hi = _make_stmt("sbi_full.pdf", "SBI", "000123456789", [r_hi], period_from="01-04-2025", period_to="30-04-2025")
        st_lo = _make_stmt("sbi_sub.pdf", "State Bank of India", "123456789", [r_lo], period_from="01-04-2025", period_to="10-04-2025")
        rows_by_file = {
            "sbi_full.pdf": [classify_transaction(r_hi)],
            "sbi_sub.pdf": [classify_transaction(r_lo)],
        }
        rep = analyze_overlaps_and_deduplicate([st_hi, st_lo], rows_by_file, {"sbi_full.pdf": st_hi.reconciliation, "sbi_sub.pdf": st_lo.reconciliation})
        self.assertFalse(rep["per_file"]["sbi_full.pdf"]["is_fully_covered"])
        self.assertTrue(rep["per_file"]["sbi_sub.pdf"]["is_fully_covered"])
        self.assertTrue(rows_by_file["sbi_sub.pdf"][0].is_duplicate)

    def test_cts_isolated_by_account_and_multi_account_monthly_summary(self) -> None:
        c1 = classify_transaction(_make_raw("c1", date(2025, 4, 2), "123456 : CTS-CLR", dep="500.00", bal="1500.00", account_no="1111"))
        c2 = classify_transaction(_make_raw("c2", date(2025, 4, 2), "123456 : CTS-RET", wd="500.00", bal="2000.00", account_no="2222", bank_name="HDFC Bank"))
        annotate_cts_pairs([c1, c2])
        self.assertEqual(c1.cts_pair_id, "")
        self.assertEqual(c2.cts_pair_id, "")

        ms = build_monthly_summary([c1, c2])
        self.assertEqual(len(ms), 1)
        self.assertEqual(ms[0]["month_end_balance"], 3500.0)

        # SFT aggregates non-savings cash deposits together per FY
        s1 = classify_transaction(_make_raw("s1", date(2025, 4, 2), "BY CASH BR: SHILLONG", dep="3000000.00", account_type="CURRENT"))
        s2 = classify_transaction(_make_raw("s2", date(2025, 4, 3), "BY CASH BR: SHILLONG", dep="2500000.00", account_type="OD"))
        alerts = build_audit_alerts([s1, s2], [], [])
        self.assertEqual(len(alerts["sft_cash"]), 1)
        self.assertEqual(alerts["sft_cash"][0]["total_cash"], 5500000.0)


class Wave5CliAndPackagingTests(unittest.TestCase):
    def test_cli_handles_none_closing_balance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st = _make_stmt("empty_bal.csv", "SBI", "1234", [], closing_balance=None)
            fake_ws = mock.Mock()
            fake_ws.statements = [st]
            fake_ws.load_errors = []
            fake_ws.state = {}
            fake_ws.profile = {"name": "CLI Test"}
            fake_ws.get_cleaned_transactions.return_value = []
            out_xlsx = root / "nested" / "out.xlsx"
            buf = io.StringIO()
            with (
                mock.patch.object(cli_mod, "create_workspace", return_value=fake_ws),
                mock.patch.object(cli_mod, "export_full_workbook"),
                mock.patch("sys.argv", ["cli.py", "--clean-start", "--out", str(out_xlsx)]),
                contextlib.redirect_stdout(buf),
            ):
                rc = cli_mod.main()
            self.assertEqual(rc, 0)
            self.assertIn("Closing=N/A", buf.getvalue())
            self.assertTrue(out_xlsx.parent.exists())

    def test_build_exe_includes_parser_hidden_imports(self) -> None:
        import importlib
        import sys
        import types

        captured: list[str] = []
        fake_main = types.SimpleNamespace(run=lambda args: captured.extend(args))
        fake_pkg = types.ModuleType("PyInstaller")
        fake_pkg.__main__ = fake_main
        with mock.patch.dict(sys.modules, {"PyInstaller": fake_pkg, "PyInstaller.__main__": fake_main}):
            sys.modules.pop("build_exe", None)
            build_exe = importlib.import_module("build_exe")
            with mock.patch.object(build_exe, "write_pyinstaller_version_file", return_value=Path("/tmp/ver.txt")):
                build_exe.build(onefile=False)
        self.assertIn("--hidden-import=parsers.common", captured)
        self.assertIn("--hidden-import=parsers.router", captured)
        self.assertIn("--hidden-import=exporter.pdf_export", captured)


if __name__ == "__main__":
    unittest.main()
