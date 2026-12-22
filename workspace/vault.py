"""Encrypted local password vault using Windows DPAPI + Fernet (never stores plaintext)."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
import uuid

from cryptography.fernet import Fernet


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _dpapi_protect(raw: bytes) -> bytes:
    """Encrypt bytes using the current Windows user's DPAPI credentials."""
    if os.name != "nt":
        raise RuntimeError("DPAPI only available on Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_buf = (ctypes.c_byte * len(raw)).from_buffer_copy(raw)
    blob_in = _DATA_BLOB(len(raw), in_buf)
    blob_out = _DATA_BLOB()

    if not crypt32.CryptProtectData(ctypes.byref(blob_in), "LedgerLensVault", None, None, None, 0x01, ctypes.byref(blob_out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _dpapi_unprotect(enc: bytes) -> bytes:
    """Decrypt DPAPI-protected bytes for the current Windows user."""
    if os.name != "nt":
        raise RuntimeError("DPAPI only available on Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_buf = (ctypes.c_byte * len(enc)).from_buffer_copy(enc)
    blob_in = _DATA_BLOB(len(enc), in_buf)
    blob_out = _DATA_BLOB()

    if not crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0x01, ctypes.byref(blob_out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _get_machine_username() -> str:
    try:
        return os.getlogin()
    except Exception:
        pass
    try:
        import getpass

        return getpass.getuser()
    except Exception:
        pass
    return os.environ.get("USER") or os.environ.get("USERNAME") or "user"


def _fallback_machine_key(salt: bytes) -> bytes:
    seed = f"{_get_machine_username()}:{uuid.getnode()}".encode("utf-8")
    dk = hashlib.pbkdf2_hmac("sha256", seed, salt, 200_000, dklen=32)
    return base64.urlsafe_b64encode(dk)


class PasswordVault:
    """Per-client encrypted PDF password store (`vault.enc`)."""

    def __init__(self, vault_path: str | Path) -> None:
        self.vault_path = Path(vault_path)

    def _load_raw(self) -> dict:
        if not self.vault_path.exists():
            return {"version": 1, "protection": "", "wrapped_key": "", "salt": "", "entries": []}
        try:
            data = json.loads(self.vault_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("vault.enc root is not an object")
            return data
        except Exception:
            try:
                bak = self.vault_path.with_name(f"{self.vault_path.name}.corrupt.bak")
                if not bak.exists():
                    shutil.copy2(self.vault_path, bak)
            except OSError:
                pass
            return {"version": 1, "protection": "", "wrapped_key": "", "salt": "", "entries": []}

    def _get_or_create_fernet(self, data: dict) -> tuple[Fernet, dict]:
        if data.get("wrapped_key"):
            raw_wrapped = base64.b64decode(data["wrapped_key"])
            if data.get("protection") == "dpapi":
                fkey = _dpapi_unprotect(raw_wrapped)
            else:
                salt = base64.b64decode(data["salt"])
                fkey = Fernet(_fallback_machine_key(salt)).decrypt(raw_wrapped)
            return Fernet(fkey), data

        fkey = Fernet.generate_key()
        try:
            wrapped = _dpapi_protect(fkey)
            data["protection"] = "dpapi"
            data["wrapped_key"] = base64.b64encode(wrapped).decode("ascii")
            data["salt"] = ""
        except Exception:
            salt = os.urandom(16)
            wrapped = Fernet(_fallback_machine_key(salt)).encrypt(fkey)
            data["protection"] = "pbkdf2_machine"
            data["wrapped_key"] = base64.b64encode(wrapped).decode("ascii")
            data["salt"] = base64.b64encode(salt).decode("ascii")
        return Fernet(fkey), data

    def _save_raw(self, data: dict) -> None:
        self.vault_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.vault_path.with_name(f"{self.vault_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        payload = json.dumps(data, indent=2)
        try:
            tmp.write_text(payload, encoding="utf-8")
            if os.name == "posix":
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
            for attempt in range(5):
                try:
                    os.replace(tmp, self.vault_path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.05)
            if os.name == "posix":
                try:
                    os.chmod(self.vault_path, 0o600)
                except OSError:
                    pass
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def list_entries(self) -> list[dict]:
        """Return metadata (id, label, saved_at) ONLY — never returns plaintext passwords."""
        data = self._load_raw()
        return [
            {
                "id": e.get("id", ""),
                "label": e.get("label", ""),
                "saved_at": e.get("saved_at", ""),
            }
            for e in (data.get("entries") or [])
        ]

    def get_passwords(self) -> list[str]:
        """Decrypt and return saved passwords in memory for unlocking PDFs."""
        data = self._load_raw()
        entries = data.get("entries") or []
        if not entries:
            return []
        try:
            fernet, _ = self._get_or_create_fernet(data)
        except Exception:
            return []
        out: list[str] = []
        for e in entries:
            try:
                pw = fernet.decrypt(e["cipher"].encode("ascii")).decode("utf-8")
                if pw and pw not in out:
                    out.append(pw)
            except Exception:
                continue
        return out

    def export_entries(self) -> list[dict]:
        """Decrypt and return [{label, saved_at, password}] in memory for portable backup."""
        data = self._load_raw()
        entries = data.get("entries") or []
        if not entries:
            return []
        try:
            fernet, _ = self._get_or_create_fernet(data)
        except Exception:
            return []
        out: list[dict] = []
        for e in entries:
            try:
                pw = fernet.decrypt(e["cipher"].encode("ascii")).decode("utf-8")
                if pw:
                    out.append(
                        {
                            "label": str(e.get("label") or "PDF Password"),
                            "saved_at": str(e.get("saved_at") or ""),
                            "password": pw,
                        }
                    )
            except Exception:
                continue
        return out

    def save_password(self, label: str, password: str, saved_at: str | None = None) -> dict:
        """Encrypt and persist a PDF password under the given label."""
        if not password:
            raise ValueError("Password cannot be empty")
        data = self._load_raw()
        fernet, data = self._get_or_create_fernet(data)
        entries = list(data.get("entries") or [])

        clean_label = str(label or "").strip()
        # Deduplicate identical password if already stored
        for e in entries:
            try:
                existing = fernet.decrypt(e["cipher"].encode("ascii")).decode("utf-8")
                if existing == password:
                    if clean_label:
                        existing_tokens = [tok.strip() for tok in str(e.get("label") or "").split(",") if tok.strip()]
                        if clean_label not in existing_tokens:
                            existing_tokens.append(clean_label)
                            e["label"] = ", ".join(existing_tokens)
                            data["entries"] = entries
                            self._save_raw(data)
                    return {"id": e["id"], "label": e["label"], "saved_at": e["saved_at"]}
            except Exception:
                continue

        entry_id = uuid.uuid4().hex[:10]
        cipher = fernet.encrypt(password.encode("utf-8")).decode("ascii")
        ts_str = saved_at or datetime.now().strftime("%Y-%m-%d %H:%M")
        rec = {"id": entry_id, "label": clean_label or "PDF Password", "saved_at": ts_str, "cipher": cipher}
        entries.append(rec)
        data["entries"] = entries
        self._save_raw(data)
        return {"id": rec["id"], "label": rec["label"], "saved_at": rec["saved_at"]}

    def delete_entry(self, entry_id: str) -> None:
        data = self._load_raw()
        data["entries"] = [e for e in (data.get("entries") or []) if e.get("id") != entry_id]
        self._save_raw(data)

    def clear_all(self) -> None:
        if self.vault_path.exists():
            self.vault_path.unlink()
