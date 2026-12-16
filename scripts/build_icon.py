"""Rasterize assets/ledgerlens_icon.svg with alpha transparency into PNG and multi-size Windows ICO."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parents[1]
SVG_PATH = ROOT_DIR / "assets" / "ledgerlens_icon.svg"
PNG_256_PATH = ROOT_DIR / "assets" / "ledgerlens_256.png"
ICO_PATH = ROOT_DIR / "assets" / "ledgerlens.ico"
FAVICON_PATH = ROOT_DIR / "static" / "favicon.svg"

ICO_SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]


def _find_chromium_browser() -> Path | None:
    candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            return Path(cand)
    return None


def _render_via_headless_browser(svg_path: Path, out_png: Path, size: int = 1024) -> bool:
    browser = _find_chromium_browser()
    if browser is None:
        return False

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        svg_copy = td_path / "icon.svg"
        shutil.copy2(svg_path, svg_copy)
        html_path = td_path / "render.html"
        html_path.write_text(
            (
                "<!doctype html><html><head><style>"
                "html,body{margin:0;padding:0;background:transparent;overflow:hidden;}"
                f"img{{display:block;width:{size}px;height:{size}px;}}"
                "</style></head><body><img src='icon.svg'/></body></html>"
            ),
            encoding="utf-8",
        )
        user_data_dir = td_path / "profile"
        cmd = [
            str(browser),
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--default-background-color=00000000",
            f"--user-data-dir={user_data_dir}",
            f"--window-size={size},{size}",
            "--hide-scrollbars",
            f"--screenshot={out_png}",
            html_path.as_uri(),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode != 0 or not out_png.exists():
            return False

    img = Image.open(out_png).convert("RGBA")
    w, h = img.size
    corners = [
        img.getpixel((0, 0))[3],
        img.getpixel((w - 1, 0))[3],
        img.getpixel((0, h - 1))[3],
        img.getpixel((w - 1, h - 1))[3],
    ]
    if any(a != 0 for a in corners):
        return False
    return True


def build_icons() -> None:
    if not SVG_PATH.exists():
        raise FileNotFoundError(f"Missing SVG icon: {SVG_PATH}")

    FAVICON_PATH.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SVG_PATH, FAVICON_PATH)

    with tempfile.TemporaryDirectory() as td:
        hi_res = Path(td) / "icon_1024.png"
        ok = _render_via_headless_browser(SVG_PATH, hi_res, size=1024)
        if not ok:
            raise RuntimeError("Headless Edge/Chrome SVG rasterization failed or lacked transparent alpha corners")
        img_hi = Image.open(hi_res).convert("RGBA")
        img_256 = img_hi.resize((256, 256), Image.Resampling.LANCZOS)
        img_256.save(PNG_256_PATH, format="PNG")
        img_hi.save(ICO_PATH, format="ICO", sizes=ICO_SIZES)

    print(f"Built {PNG_256_PATH} and {ICO_PATH} ({len(ICO_SIZES)} sizes) with transparent background.")


if __name__ == "__main__":
    build_icons()
