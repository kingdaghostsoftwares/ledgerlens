"""PyInstaller build script to package LedgerLens into a standalone offline Windows app."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import PyInstaller.__main__

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from version import get_version, write_pyinstaller_version_file


def build(onefile: bool = False) -> Path:
    ver = get_version()
    ico_path = BASE_DIR / "assets" / "ledgerlens.ico"
    ver_file = write_pyinstaller_version_file(ver, BASE_DIR / "build_version_info.txt")

    sep = os.pathsep
    args = [
        str(BASE_DIR / "desktop_app.py"),
        "--name=LedgerLens",
        "--onefile" if onefile else "--onedir",
        "--windowed",
        "--noconfirm",
        "--clean",
        f"--distpath={BASE_DIR / 'dist'}",
        f"--workpath={BASE_DIR / 'build'}",
        f"--specpath={BASE_DIR}",
        f"--version-file={ver_file}",
        f"--add-data={BASE_DIR / 'static'}{sep}static",
        f"--add-data={BASE_DIR / 'VERSION'}{sep}.",
        f"--add-data={BASE_DIR / 'assets'}{sep}assets",
        "--hidden-import=bottle",
        "--hidden-import=sqlite3",
        "--hidden-import=openpyxl",
        "--hidden-import=reportlab",
        "--hidden-import=pdfplumber",
        "--hidden-import=pypdf",
        "--hidden-import=pypdfium2",
        "--hidden-import=pypdfium2_raw",
        "--hidden-import=rapidocr_onnxruntime",
        "--hidden-import=rapidfuzz",
        "--hidden-import=cryptography",
        "--hidden-import=cryptography.fernet",
        "--hidden-import=dateutil",
        "--hidden-import=dateutil.parser",
        "--hidden-import=PIL",
        "--hidden-import=numpy",
        "--hidden-import=cv2",
        "--hidden-import=webview",
        "--hidden-import=pythonnet",
        "--hidden-import=clr_loader",
        "--hidden-import=parsers.common",
        "--hidden-import=parsers.router",
        "--hidden-import=parsers.sib_pdf",
        "--hidden-import=parsers.sbi_pdf",
        "--hidden-import=parsers.federal_pdf",
        "--hidden-import=parsers.hdfc_idfc_pdf",
        "--hidden-import=parsers.icici_pdf",
        "--hidden-import=parsers.generic_pdf",
        "--hidden-import=parsers.tabular",
        "--hidden-import=exporter.excel_export",
        "--hidden-import=exporter.pdf_export",
        "--hidden-import=exporter.csv_export",
        "--collect-all=rapidocr_onnxruntime",
        "--collect-all=onnxruntime",
        "--collect-all=pypdfium2",
        "--collect-all=pypdfium2_raw",
        "--collect-all=webview",
        "--collect-all=pythonnet",
        "--collect-all=clr_loader",
        "--exclude-module=torch",
        "--exclude-module=transformers",
        "--exclude-module=scipy",
        "--exclude-module=skimage",
        "--exclude-module=numba",
        "--exclude-module=llvmlite",
        "--exclude-module=sympy",
        "--exclude-module=matplotlib",
        "--exclude-module=IPython",
        "--exclude-module=ipykernel",
        "--exclude-module=jupyter_core",
        "--exclude-module=jupyter_client",
        "--exclude-module=tornado",
        "--exclude-module=zmq",
        "--exclude-module=networkx",
        "--exclude-module=rembg",
        "--exclude-module=huggingface_hub",
        "--exclude-module=accelerate",
        "--exclude-module=peft",
        "--exclude-module=safetensors",
        "--exclude-module=tokenizers",
        "--exclude-module=tree_sitter",
        "--exclude-module=tkinter",
        "--exclude-module=PyQt5",
        "--exclude-module=PyQt6",
        "--exclude-module=PySide2",
        "--exclude-module=PySide6",
        "--exclude-module=wx",
        "--exclude-module=gi",
    ]
    if ico_path.exists():
        args.insert(3, f"--icon={ico_path}")

    PyInstaller.__main__.run(args)
    out_exe = (BASE_DIR / "dist" / "LedgerLens.exe") if onefile else (BASE_DIR / "dist" / "LedgerLens" / "LedgerLens.exe")
    print(f"Standalone build complete (v{ver}): {out_exe}")
    return out_exe


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build LedgerLens desktop executable")
    parser.add_argument("--onefile", action="store_true", help="Bundle as a single-file exe instead of --onedir")
    ns = parser.parse_args()
    build(onefile=ns.onefile)
