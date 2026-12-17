"""Tests for CA statement exclude/include toggle, duplicate upload detection, client edit/delete, and audit alerts."""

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

ROOT_DIR = Path(__file__).resolve().parents[2]


class TestCaControlsAndAuditAlerts(unittest.TestCase):
    @unittest.skipUnless((ROOT_DIR / "SIB" / "SIB 22-23.pdf").exists(), "Requires local SIB sample PDF outside repo")
    def test_toggle_exclude_duplicate_upload_client_edit_delete_and_audit_alerts(self):
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            try:
                # 1. Create Client A & upload SIB 22-23.pdf
                req = urllib.request.Request(
                    f"{base}/api/clients",
                    data=json.dumps({"name": "CA Audit Firm Client", "pan": "ABCDE1234F", "default_home_branch": "SHILLONG"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as r:
                    c_data = json.loads(r.read().decode())
                    cid = c_data["profile"]["id"]

                def upload_file(fname, raw_bytes):
                    boundary = "----BoundaryTestCA123"
                    body = (
                        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{fname}\"\r\n"
                        f"Content-Type: application/pdf\r\n\r\n".encode()
                        + raw_bytes
                        + f"\r\n--{boundary}--\r\n".encode()
                    )
                    rq = urllib.request.Request(
                        f"{base}/api/upload",
                        data=body,
                        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                        method="POST",
                    )
                    return urllib.request.urlopen(rq)

                sib22 = (ROOT_DIR / "SIB" / "SIB 22-23.pdf").read_bytes()
                with upload_file("SIB 22-23.pdf", sib22) as r:
                    self.assertEqual(r.status, 200)

                # 2. Uploading same content under a different name must trigger 409 duplicate
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    upload_file("copy_of_sib.pdf", sib22)
                self.assertEqual(ctx.exception.code, 409)

                # 3. Check audit_alerts on SIB 22-23 (has 5L and 3.5L cash deposits >= 2L + unexplained large parties >= 1L)
                with urllib.request.urlopen(f"{base}/api/state?scope=all") as r:
                    st = json.loads(r.read().decode())
                self.assertEqual(st["kpis"]["txn_count"], 30)
                self.assertGreaterEqual(len(st["audit_alerts"]["sec_269st"]), 2)
                self.assertGreaterEqual(len(st["audit_alerts"]["missing_remarks"]), 1)

                # 4. Exclude SIB 22-23.pdf via /api/files/toggle -> 0 txns, still visible as is_excluded=True
                t_req = urllib.request.Request(
                    f"{base}/api/files/toggle",
                    data=json.dumps({"file_name": "SIB 22-23.pdf", "excluded": True}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(t_req) as r:
                    self.assertEqual(r.status, 200)
                with urllib.request.urlopen(f"{base}/api/state?scope=all") as r:
                    st2 = json.loads(r.read().decode())
                self.assertEqual(st2["kpis"]["txn_count"], 0)
                self.assertEqual(st2["excluded_statement_count"], 1)
                self.assertTrue(st2["statements"][0]["is_excluded"])

                # Re-include -> restores 30 txns
                t_req2 = urllib.request.Request(
                    f"{base}/api/files/toggle",
                    data=json.dumps({"file_name": "SIB 22-23.pdf", "excluded": False}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(t_req2) as r:
                    self.assertEqual(r.status, 200)
                with urllib.request.urlopen(f"{base}/api/state?scope=all") as r:
                    st3 = json.loads(r.read().decode())
                self.assertEqual(st3["kpis"]["txn_count"], 30)

                # 5. Update client profile via PUT /api/clients/<cid>
                u_req = urllib.request.Request(
                    f"{base}/api/clients/{cid}",
                    data=json.dumps({"name": "CA Renamed Client", "gstin": "17ABCDE1234F1Z5"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="PUT",
                )
                with urllib.request.urlopen(u_req) as r:
                    u_data = json.loads(r.read().decode())
                    self.assertEqual(u_data["profile"]["name"], "CA Renamed Client")
                    self.assertEqual(u_data["profile"]["gstin"], "17ABCDE1234F1Z5")

                # 6. Delete client via DELETE /api/clients/<cid>
                d_req = urllib.request.Request(f"{base}/api/clients/{cid}", method="DELETE")
                with urllib.request.urlopen(d_req) as r:
                    self.assertEqual(r.status, 200)
                with urllib.request.urlopen(f"{base}/api/clients") as r:
                    c_after = json.loads(r.read().decode())
                    self.assertTrue(c_after["needs_onboarding"])
                    self.assertEqual(c_after["clients"], [])
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
