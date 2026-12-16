"""Tests for semantic versioning, auto-incrementing, transparent vector icon, and /api/state app_version."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.request
from wsgiref.simple_server import make_server

from PIL import Image

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))

import app as app_mod
from version import bump_version, get_version, parse_semver, write_pyinstaller_version_file


class TestVersionAndIcon(unittest.TestCase):
    def test_semver_parse_and_bump_patch_minor_major(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vf = Path(td) / "VERSION"
            vf.write_text("1.2.3\n", encoding="utf-8")
            self.assertEqual(get_version(vf), "1.2.3")
            self.assertEqual(parse_semver("1.2.3"), (1, 2, 3))

            old_v, new_v = bump_version("patch", vf)
            self.assertEqual((old_v, new_v), ("1.2.3", "1.2.4"))
            self.assertEqual(get_version(vf), "1.2.4")

            old_v, new_v = bump_version("minor", vf)
            self.assertEqual((old_v, new_v), ("1.2.4", "1.3.0"))

            old_v, new_v = bump_version("major", vf)
            self.assertEqual((old_v, new_v), ("1.3.0", "2.0.0"))

            vinfo = write_pyinstaller_version_file(new_v, Path(td) / "ver.txt")
            txt = vinfo.read_text(encoding="utf-8")
            self.assertIn("2.0.0.0", txt)
            self.assertIn("LedgerLens.exe", txt)

    def test_transparent_vector_icon_and_multi_size_ico(self) -> None:
        svg_path = ROOT_DIR / "assets" / "ledgerlens_icon.svg"
        favicon_path = ROOT_DIR / "static" / "favicon.svg"
        png_path = ROOT_DIR / "assets" / "ledgerlens_256.png"
        ico_path = ROOT_DIR / "assets" / "ledgerlens.ico"

        self.assertTrue(svg_path.exists())
        self.assertTrue(favicon_path.exists())
        self.assertTrue(png_path.exists())
        self.assertTrue(ico_path.exists())

        svg_txt = svg_path.read_text(encoding="utf-8")
        # Must not contain a full-canvas background rect
        self.assertNotIn('width="256" height="256"', svg_txt.split(">", 1)[1])

        im = Image.open(png_path).convert("RGBA")
        self.assertEqual(im.size, (256, 256))
        for pt in [(0, 0), (255, 0), (0, 255), (255, 255)]:
            self.assertEqual(im.getpixel(pt)[3], 0, f"Corner {pt} is not transparent")

        ico = Image.open(ico_path)
        self.assertGreaterEqual(len(ico.info.get("sizes", ())), 5)

    def test_api_state_exposes_app_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = app_mod.create_workspace(data_dir=td, clean_start=True)
            srv = make_server("127.0.0.1", 0, app_mod.create_app(ws))
            port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state?scope=all", timeout=10) as r:
                    st = json.loads(r.read().decode("utf-8"))
                self.assertEqual(st["app_version"], get_version())
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
