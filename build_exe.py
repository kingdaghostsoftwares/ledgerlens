"""PyInstaller build script to package TxnCleaner into a standalone offline Windows app."""

from pathlib import Path
import PyInstaller.__main__

BASE_DIR = Path(__file__).resolve().parent


def build() -> None:
    args = [
        str(BASE_DIR / "desktop_app.py"),
        "--name=TxnCleaner",
        "--onefile",
        "--windowed",
        "--noconfirm",
        "--clean",
        f"--distpath={BASE_DIR / 'dist'}",
        f"--workpath={BASE_DIR / 'build'}",
        f"--specpath={BASE_DIR}",
        f"--add-data={BASE_DIR / 'static'};static",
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
    PyInstaller.__main__.run(args)
    print(f"Standalone build complete: {BASE_DIR / 'dist' / 'TxnCleaner.exe'}")


if __name__ == "__main__":
    build()
