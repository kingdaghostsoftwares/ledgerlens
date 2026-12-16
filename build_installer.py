"""One-command version-incrementing build + self-test + Inno Setup 6 installer generator."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from build_exe import build as build_pyinstaller
from scripts.build_icon import build_icons
from version import bump_version, get_version


def find_iscc() -> Path | None:
    candidates = [
        shutil.which("ISCC"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"),
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            return Path(cand)
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Build versioned LedgerLens Windows Installer")
    parser.add_argument(
        "--bump",
        choices=["patch", "minor", "major", "none"],
        default="patch",
        help="Version segment to increment automatically (default: patch)",
    )
    parser.add_argument("--skip-self-test", action="store_true", help="Skip headless self-test before packaging installer")
    args = parser.parse_args()

    if args.bump != "none":
        old_v, new_v = bump_version(args.bump)
        print(f"[1/5] Bumped VERSION: {old_v} -> {new_v}")
    else:
        new_v = get_version()
        print(f"[1/5] Keeping VERSION: {new_v}")

    svg_path = BASE_DIR / "assets" / "ledgerlens_icon.svg"
    ico_path = BASE_DIR / "assets" / "ledgerlens.ico"
    if not ico_path.exists() or (svg_path.exists() and svg_path.stat().st_mtime > ico_path.stat().st_mtime):
        print("[2/5] Regenerating transparent vector icon (.png + .ico)...")
        build_icons()
    else:
        print(f"[2/5] Using existing icon: {ico_path}")

    print(f"[3/5] Building LedgerLens v{new_v} with PyInstaller (--onedir)...")
    exe_path = build_pyinstaller(onefile=False)
    if not exe_path.exists():
        print(f"ERROR: Expected executable not found: {exe_path}", file=sys.stderr)
        return 1

    if not args.skip_self_test:
        print("[4/5] Running frozen app headless --self-test...")
        with tempfile.TemporaryDirectory() as td:
            out_json = Path(td) / "self_test.json"
            data_dir = Path(td) / "clean_data"
            res = subprocess.run(
                [str(exe_path), "--clean-start", "--data-dir", str(data_dir), "--self-test", "--self-test-out", str(out_json)],
                capture_output=True,
                text=True,
                timeout=90,
            )
            if not out_json.exists():
                print(f"ERROR: Self-test did not write output (exit={res.returncode}): {res.stderr}", file=sys.stderr)
                return 1
            report = json.loads(out_json.read_text(encoding="utf-8"))
            if res.returncode != 0 or not report.get("ok"):
                print(f"ERROR: Self-test failed:\n{json.dumps(report, indent=2)}", file=sys.stderr)
                return 1
            print("Self-test PASSED:", json.dumps(report["checks"]))
    else:
        print("[4/5] Skipped --self-test as requested.")

    iscc = find_iscc()
    if iscc is None:
        print("ERROR: Inno Setup 6 (ISCC.exe) not found.", file=sys.stderr)
        return 1

    iss_path = BASE_DIR / "installer" / "ledgerlens.iss"
    print(f"[5/5] Compiling Windows installer with {iscc}...")
    res = subprocess.run(
        [str(iscc), f"/DAppVersion={new_v}", str(iss_path)],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
        timeout=300,
    )
    if res.returncode != 0:
        print(res.stdout)
        print(res.stderr, file=sys.stderr)
        return res.returncode

    installer_exe = BASE_DIR / "installer_out" / f"LedgerLens_Setup_v{new_v}.exe"
    if not installer_exe.exists():
        print(f"ERROR: Expected installer not found at {installer_exe}", file=sys.stderr)
        return 1
    size_mb = installer_exe.stat().st_size / (1024 * 1024)
    print(f"\nSUCCESS: Created {installer_exe} ({size_mb:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
