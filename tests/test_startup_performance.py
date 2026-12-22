"""Tests for desktop startup optimizations: fast port binding, lazy imports, deferred loading, and auto-merge skip."""

from __future__ import annotations

import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.request
from wsgiref.simple_server import make_server

BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import app as app_mod
import desktop_app


class TestStartupPerformance(unittest.TestCase):
    """Verify startup bottlenecks remain eliminated without breaking API behavior."""

    def test_find_free_port_fast_and_handles_occupied_port(self) -> None:
        # Hold an ephemeral port busy to force fallback on an occupied preferred port
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen(1)
            busy_port = occupied.getsockname()[1]

            t0 = time.perf_counter()
            chosen = desktop_app._find_free_port(preferred=busy_port)
            elapsed = time.perf_counter() - t0
            self.assertNotEqual(chosen, busy_port)
            self.assertGreater(chosen, 0)
            self.assertLess(elapsed, 0.5)

        # Now probe a freshly freed unused port: must return immediately (< 0.5s), never 2s connect timeout
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]
        t1 = time.perf_counter()
        chosen_free = desktop_app._find_free_port(preferred=free_port)
        elapsed_free = time.perf_counter() - t1
        self.assertEqual(chosen_free, free_port)
        self.assertLess(elapsed_free, 0.5)

    def test_importing_app_does_not_eagerly_load_heavy_libraries(self) -> None:
        heavy_mods = [
            "openpyxl",
            "reportlab",
            "pdfplumber",
            "pypdf",
            "pypdfium2",
            "cv2",
            "onnxruntime",
            "rapidocr_onnxruntime",
        ]
        script = (
            "import json, sys; "
            f"sys.path.insert(0, {str(BASE_DIR)!r}); "
            "import app; "
            f"loaded = [m for m in {heavy_mods!r} if m in sys.modules]; "
            "print(json.dumps(loaded))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
        )
        loaded = json.loads(proc.stdout.strip())
        self.assertEqual(loaded, [], f"Heavy modules eagerly loaded at import time: {loaded}")

    def test_defer_load_leaves_workspace_unloaded_until_api_request(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            ws_seed = app_mod.create_workspace(data_dir=data_dir, clean_start=True)
            ws_seed.cm.create_client(name="Deferred Check", default_home_branch="SHILLONG")

            ws = app_mod.create_workspace(data_dir=data_dir, clean_start=True, defer_load=True)
            self.assertFalse(ws._loaded)
            self.assertEqual(ws.client_id, "")

            bottle_app = app_mod.create_app(ws)
            srv = make_server("127.0.0.1", 0, bottle_app)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            try:
                # Static shell route renders before workspace load is triggered
                with urllib.request.urlopen(base + "/", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                self.assertFalse(ws._loaded)

                # First /api/* call transparently ensures workspace load
                with urllib.request.urlopen(base + "/api/clients", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(ws._loaded)
                self.assertEqual(len(payload["clients"]), 1)
                self.assertEqual(ws.profile.get("name"), "Deferred Check")
            finally:
                srv.shutdown()

    def test_reload_statements_skips_auto_merge_when_cached_signature_matches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            ws = app_mod.create_workspace(data_dir=data_dir, clean_start=True)
            prof = ws.cm.create_client(name="AutoMerge Skip Co", default_home_branch="SHILLONG")
            ws.load_active_client()
            _, uploads_dir, _, _ = ws.cm.get_client_paths(prof["id"])

            csv_a = uploads_dir / "stmt_a.csv"
            csv_a.write_text(
                "Date,Particulars,Withdrawal,Deposit,Balance\n"
                "01-04-2025,NEFT/CR/1001/ALPHA TRADERS,,5000.00,5000.00\n"
                "02-04-2025,NEFT/DR/1002/ALPHA TRADER,1000.00,,4000.00\n",
                encoding="utf-8",
            )

            # First reload parses freshly -> runs run_auto_merge_for_new_statement once for stmt_a.csv
            with patch.object(ws, "run_auto_merge_for_new_statement", wraps=ws.run_auto_merge_for_new_statement) as spy1:
                ws.reload_statements()
                self.assertEqual(spy1.call_count, 1)
                spy1.assert_called_once_with("stmt_a.csv")
            self.assertTrue(ws.store.get_statement_auto_merged_at("stmt_a.csv"))

            # Second reload with identical cached statement -> does NOT run auto-merge
            with patch.object(ws, "run_auto_merge_for_new_statement", wraps=ws.run_auto_merge_for_new_statement) as spy2:
                ws.reload_statements()
                self.assertEqual(spy2.call_count, 0)

            # Adding another file -> runs auto-merge ONLY for stmt_b.csv
            csv_b = uploads_dir / "stmt_b.csv"
            csv_b.write_text(
                "Date,Particulars,Withdrawal,Deposit,Balance\n"
                "03-04-2025,NEFT/CR/1003/BETA SUPPLIERS,,2000.00,6000.00\n",
                encoding="utf-8",
            )
            with patch.object(ws, "run_auto_merge_for_new_statement", wraps=ws.run_auto_merge_for_new_statement) as spy3:
                ws.reload_statements()
                self.assertEqual(spy3.call_count, 1)
                spy3.assert_called_once_with("stmt_b.csv")

            # Changing dedup flag MUST NOT re-run auto-merge
            ws.state["deduplicate_overlaps"] = False
            with patch.object(ws, "run_auto_merge_for_new_statement", wraps=ws.run_auto_merge_for_new_statement) as spy4:
                ws.reload_statements()
                self.assertEqual(spy4.call_count, 0)


if __name__ == "__main__":
    unittest.main()
