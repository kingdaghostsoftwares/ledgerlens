"""Tests for multi-client switching reliability, rollback safety, no-store headers, and index retry."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from wsgiref.simple_server import make_server

BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import app as app_mod
from workspace.client_manager import ClientManager


class TestClientSwitching(unittest.TestCase):
    """Verify repeated client switching, atomic state payloads, rollback, and no-cache headers."""

    def _start_server(self, ws):
        bottle_app = app_mod.create_app(ws)
        srv = make_server(
            "127.0.0.1",
            0,
            bottle_app,
            server_class=app_mod._ThreadedWSGIServer,
            handler_class=app_mod._FastWSGIHandler,
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        return srv, f"http://127.0.0.1:{srv.server_port}"

    def _req_json(self, url: str, method: str = "GET", body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, dict(resp.headers), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            exc.close()
            return exc.code, dict(exc.headers), json.loads(raw)

    def test_repeated_select_with_include_state_and_no_store_headers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            ws = app_mod.create_workspace(data_dir=data_dir, clean_start=True)
            p1 = ws.cm.create_client(name="Alpha Co")
            p2 = ws.cm.create_client(name="Beta Traders")
            p3 = ws.cm.create_client(name="Gamma Exports")

            _, u2, _, _ = ws.cm.get_client_paths(p2["id"])
            _, u3, _, _ = ws.cm.get_client_paths(p3["id"])
            shutil.copy2(BASE_DIR / "tests" / "fixtures" / "federal_sa_anonymized.pdf", u2 / "federal_sa_anonymized.pdf")
            shutil.copy2(BASE_DIR / "tests" / "fixtures" / "hdfc_current_anonymized.pdf", u3 / "hdfc_current_anonymized.pdf")
            ws.load_active_client()

            srv, base = self._start_server(ws)
            try:
                expected_stmts = {p1["id"]: 0, p2["id"]: 1, p3["id"]: 1}
                for _ in range(4):
                    for cid in (p1["id"], p2["id"], p3["id"], p2["id"], p1["id"]):
                        st, hdrs, out = self._req_json(
                            f"{base}/api/clients/select?scope=all&include_state=1",
                            method="POST",
                            body={"client_id": cid},
                        )
                        self.assertEqual(st, 200)
                        self.assertIn("no-store", hdrs.get("Cache-Control", "").lower())
                        self.assertTrue(out["ok"])
                        self.assertEqual(out["active_client_id"], cid)
                        self.assertEqual(out["state"]["active_client_id"], cid)
                        self.assertEqual(len(out["state"]["statements"]), expected_stmts[cid])

                        st2, hdrs2, state_out = self._req_json(f"{base}/api/state?scope=all")
                        self.assertEqual(st2, 200)
                        self.assertIn("no-store", hdrs2.get("Cache-Control", "").lower())
                        self.assertEqual(state_out["active_client_id"], cid)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_select_invalid_and_load_failure_rolls_back_active_client(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            ws = app_mod.create_workspace(data_dir=data_dir, clean_start=True)
            p1 = ws.cm.create_client(name="First Client")
            p2 = ws.cm.create_client(name="Second Client")
            ws.cm.set_active_client(p1["id"])
            ws.load_active_client()

            srv, base = self._start_server(ws)
            try:
                st_empty, _, err_empty = self._req_json(
                    f"{base}/api/clients/select",
                    method="POST",
                    body={"client_id": ""},
                )
                self.assertEqual(st_empty, 400)
                self.assertIn("error", err_empty)
                self.assertEqual(ws.client_id, p1["id"])

                st_missing, _, err_missing = self._req_json(
                    f"{base}/api/clients/select",
                    method="POST",
                    body={"client_id": "nonexistent_client"},
                )
                self.assertEqual(st_missing, 404)
                self.assertIn("error", err_missing)
                self.assertEqual(ws.client_id, p1["id"])

                orig_load = ws.load_active_client

                def _fail_on_second():
                    if ws.cm.get_active_client_id() == p2["id"]:
                        raise RuntimeError("simulated sqlite lock")
                    return orig_load()

                with patch.object(ws, "load_active_client", side_effect=_fail_on_second):
                    st_fail, _, err_fail = self._req_json(
                        f"{base}/api/clients/select?include_state=1",
                        method="POST",
                        body={"client_id": p2["id"]},
                    )
                    self.assertEqual(st_fail, 500)
                    self.assertIn("Failed to switch client", err_fail["error"])

                self.assertEqual(ws.cm.get_active_client_id(), p1["id"])
                self.assertEqual(ws.client_id, p1["id"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_save_index_retries_transient_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cm = ClientManager(data_root=Path(td) / "data", clean_start=True)
            p1 = cm.create_client(name="Client One")
            p2 = cm.create_client(name="Client Two")

            orig_replace = Path.replace
            attempts = {"n": 0}

            def _flaky_replace(self_path: Path, target: Path):
                if self_path.name.endswith(".tmp") and attempts["n"] < 2:
                    attempts["n"] += 1
                    raise PermissionError("transient lock")
                return orig_replace(self_path, target)

            with patch.object(Path, "replace", _flaky_replace):
                cm.set_active_client(p1["id"])

            self.assertEqual(attempts["n"], 2)
            self.assertEqual(cm.get_active_client_id(), p1["id"])
            cm.set_active_client(p2["id"])
            self.assertEqual(cm.get_active_client_id(), p2["id"])


if __name__ == "__main__":
    unittest.main()
