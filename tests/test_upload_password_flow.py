"""Tests for multi-file PDF upload password-lock (423) tracking, skipping, deleting, and unlocking."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request
from wsgiref.simple_server import make_server

from pypdf import PdfReader, PdfWriter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_mod
from tests.test_federal_parser import _build_federal_pdf


def _upload_pdf_via_http(
    base: str,
    fname: str,
    pdf_bytes: bytes,
    password: str = "",
    save_password: bool = False,
) -> tuple[int, dict]:
    boundary = "----BoundaryPwUploadTest456"
    parts: list[bytes] = [
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{fname}\"\r\n"
            f"Content-Type: application/pdf\r\n\r\n"
        ).encode("utf-8")
        + pdf_bytes
        + b"\r\n"
    ]
    if password:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"password\"\r\n\r\n{password}\r\n".encode("utf-8")
        )
    if save_password:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"save_password\"\r\n\r\ntrue\r\n".encode("utf-8")
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    rq = urllib.request.Request(
        f"{base}/api/upload",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(rq, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestUploadPasswordFlow(unittest.TestCase):
    def test_locked_pdf_423_skip_unlock_and_delete_flow(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            plain_pdf = _build_federal_pdf(
                td_path / "plain.pdf",
                acct_no="998811223344",
                rows_pages=[
                    [
                        ["01-04-2025", "01-04-2025", "TFR: DEPOSIT ONE", "XFER", "T1", "", "", "5000.00", "5000.00", "CR"],
                    ]
                ],
                grand_total=("0.00", "5000.00"),
            )
            plain_bytes = plain_pdf.read_bytes()

            # Create two distinct encrypted PDFs with different passwords
            def _encrypt(src: Path, dest: Path, pw: str) -> bytes:
                r = PdfReader(str(src))
                w = PdfWriter()
                for pg in r.pages:
                    w.add_page(pg)
                w.encrypt(pw)
                with dest.open("wb") as fh:
                    w.write(fh)
                return dest.read_bytes()

            enc1_bytes = _encrypt(plain_pdf, td_path / "enc1.pdf", "AlphaPass#1")
            enc2_bytes = _encrypt(plain_pdf, td_path / "enc2.pdf", "BetaPass#2")

            ws = app_mod.create_workspace(data_dir=td_path / "data", clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_port}"

            try:
                rq = urllib.request.Request(
                    f"{base}/api/clients",
                    data=json.dumps({"name": "PW Flow Client", "default_home_branch": "SHILLONG"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(rq) as r:
                    _ = json.loads(r.read().decode("utf-8"))

                # 1. Uploading enc1 without password returns 423 and tracks it in locked_files
                st1, body1 = _upload_pdf_via_http(base, "locked_one.pdf", enc1_bytes)
                self.assertEqual(st1, 423)
                self.assertTrue(body1.get("password_required"))
                self.assertIn("locked_one.pdf", ws.locked_files)

                with urllib.request.urlopen(f"{base}/api/state?scope=all") as r:
                    state1 = json.loads(r.read().decode("utf-8"))
                self.assertIn("locked_one.pdf", state1["locked_files"])

                # 2. Submitting wrong password returns 423 with "Incorrect password" and keeps it locked
                st_bad, body_bad = _upload_pdf_via_http(base, "locked_one.pdf", enc1_bytes, password="WrongPassword")
                self.assertEqual(st_bad, 423)
                self.assertIn("Incorrect password", body_bad.get("message", ""))
                self.assertIn("locked_one.pdf", ws.locked_files)

                # 3. Skipping enc1 and uploading an unlocked PDF + enc2 succeeds/tracks cleanly
                st_plain, body_plain = _upload_pdf_via_http(base, "unlocked.pdf", plain_bytes)
                self.assertEqual(st_plain, 200)
                self.assertEqual(body_plain["statement"]["txn_count"], 1)

                st2, _ = _upload_pdf_via_http(base, "locked_two.pdf", enc2_bytes)
                self.assertEqual(st2, 423)
                self.assertEqual(set(ws.locked_files), {"locked_one.pdf", "locked_two.pdf"})

                # 4. Unlocking locked_two.pdf via /api/files/unlock parses it and removes it from locked_files
                unlock_req = urllib.request.Request(
                    f"{base}/api/files/unlock",
                    data=json.dumps({"file_name": "locked_two.pdf", "password": "BetaPass#2", "save_password": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(unlock_req) as r:
                    self.assertEqual(r.status, 200)
                self.assertEqual(ws.locked_files, ["locked_one.pdf"])
                self.assertTrue(any(s.metadata.source_file == "locked_two.pdf" for s in ws.statements))

                # 5. Deleting skipped locked_one.pdf removes it from disk and clears locked_files
                del_req = urllib.request.Request(
                    f"{base}/api/files/{urllib.parse.quote('locked_one.pdf')}",
                    method="DELETE",
                )
                with urllib.request.urlopen(del_req) as r:
                    self.assertEqual(r.status, 200)
                self.assertEqual(ws.locked_files, [])
                self.assertFalse((ws.uploads_dir / "locked_one.pdf").exists())
            finally:
                srv.shutdown()

    def test_headless_vault_fallback_when_os_getlogin_raises_oserror(self) -> None:
        from workspace.vault import PasswordVault

        with tempfile.TemporaryDirectory() as td:
            vpath = Path(td) / "vault.enc"
            with patch("workspace.vault._dpapi_protect", side_effect=RuntimeError("No DPAPI")), patch(
                "os.getlogin", side_effect=OSError(25, "Inappropriate ioctl for device")
            ):
                v1 = PasswordVault(vpath)
                v1.save_password("Headless Test", "Secret#123")
                v2 = PasswordVault(vpath)
                self.assertEqual(v2.get_passwords(), ["Secret#123"])


if __name__ == "__main__":
    unittest.main()
