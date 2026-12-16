"""Single-source semantic version management and PyInstaller VSVersionInfo generator."""

from __future__ import annotations

from pathlib import Path
import re
import sys


def _version_file_path() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass_ver = Path(sys._MEIPASS) / "VERSION"
        if meipass_ver.exists():
            return meipass_ver
    return Path(__file__).resolve().parent / "VERSION"


def parse_semver(version_str: str) -> tuple[int, int, int]:
    """Parse 'MAJOR.MINOR.PATCH' into a 3-tuple of ints."""
    m = re.match(r"^\s*(\d+)\.(\d+)\.(\d+)", str(version_str or ""))
    if not m:
        raise ValueError(f"Invalid semantic version: {version_str!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def get_version(version_file: Path | None = None) -> str:
    """Return the current application version string (e.g., '1.0.0')."""
    vf = version_file or _version_file_path()
    try:
        raw = vf.read_text(encoding="utf-8").strip()
        maj, min_, pat = parse_semver(raw)
        return f"{maj}.{min_}.{pat}"
    except Exception:
        return "1.0.0"


def bump_version(part: str = "patch", version_file: Path | None = None) -> tuple[str, str]:
    """Increment VERSION atomically ('patch', 'minor', or 'major') and return (old, new)."""
    vf = version_file or (Path(__file__).resolve().parent / "VERSION")
    old_ver = get_version(vf)
    maj, min_, pat = parse_semver(old_ver)

    kind = (part or "patch").strip().lower()
    if kind == "major":
        maj, min_, pat = maj + 1, 0, 0
    elif kind == "minor":
        min_, pat = min_ + 1, 0
    elif kind == "patch":
        pat += 1
    else:
        raise ValueError(f"Unsupported bump kind: {part!r} (use 'patch', 'minor', or 'major')")

    new_ver = f"{maj}.{min_}.{pat}"
    tmp = vf.with_suffix(".tmp")
    tmp.write_text(new_ver + "\n", encoding="utf-8")
    tmp.replace(vf)
    return old_ver, new_ver


def write_pyinstaller_version_file(version_str: str, out_path: Path) -> Path:
    """Generate a Windows VSVersionInfo spec file for PyInstaller --version-file."""
    maj, min_, pat = parse_semver(version_str)
    ver_tuple = f"({maj}, {min_}, {pat}, 0)"
    ver_dots = f"{maj}.{min_}.{pat}.0"
    content = f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={ver_tuple},
    prodvers={ver_tuple},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo(
      [
        StringTable(
          u'040904B0',
          [
            StringStruct(u'CompanyName', u'LedgerLens'),
            StringStruct(u'FileDescription', u'LedgerLens - Offline Bank Statement Cleaner & Reconciliation'),
            StringStruct(u'FileVersion', u'{ver_dots}'),
            StringStruct(u'InternalName', u'LedgerLens'),
            StringStruct(u'LegalCopyright', u'LedgerLens Offline Desktop'),
            StringStruct(u'OriginalFilename', u'LedgerLens.exe'),
            StringStruct(u'ProductName', u'LedgerLens'),
            StringStruct(u'ProductVersion', u'{ver_dots}')
          ]
        )
      ]
    ),
    VarFileInfo([VarStruct(u'Translation', [1033, 1200])])
  ]
)
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    return out_path
