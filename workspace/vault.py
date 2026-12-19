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
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    in_buf = (ctypes.c_byte * len(raw)).from_buffer_copy(raw)
    blob_in = _DATA_BLOB(len(raw), in_buf)
    blob_out = _DATA_BLOB()

    if not crypt32.CryptProtectData(ctypes.byref(blob_in), "TxnCleanerVault", None, None, None, 0x01, ctypes.byref(blob_out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(enc: bytes) -> bytes:
    """Decrypt DPAPI-protected bytes for the current Windows user."""
    if os.name != "nt":
        raise RuntimeError("DPAPI only available on Windows")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    in_buf = (ctypes.c_byte * len(enc)).from_buffer_copy(enc)
    blob_in = _DATA_BLOB(len(enc), in_buf)
    blob_out = _DATA_BLOB()

    if not crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0x01, ctypes.byref(blob_out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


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
            return json.loads(self.vault_path.read_text(encoding="utf-8"))
        except Exception:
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
        tmp = self.vault_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.vault_path)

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
        fernet, _ = self._get_or_create_fernet(data)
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
        fernet, _ = self._get_or_create_fernet(data)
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

    def save_password(self, label: str, password: str) -> dict:
        """Encrypt and persist a PDF password under the given label."""
        if not password:
            raise ValueError("Password cannot be empty")
        data = self._load_raw()
        fernet, data = self._get_or_create_fernet(data)
        entries = list(data.get("entries") or [])

        # Deduplicate identical password if already stored
        for e in entries:
            try:
                existing = fernet.decrypt(e["cipher"].encode("ascii")).decode("utf-8")
                if existing == password:
                    if label and label not in e.get("label", ""):
                        e["label"] = f"{e['label']}, {label}".strip(", ")
                        data["entries"] = entries
                        self._save_raw(data)
                    return {"id": e["id"], "label": e["label"], "saved_at": e["saved_at"]}
            except Exception:
                continue

        entry_id = uuid.uuid4().hex[:10]
        cipher = fernet.encrypt(password.encode("utf-8")).decode("ascii")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        rec = {"id": entry_id, "label": label or "PDF Password", "saved_at": now_str, "cipher": cipher}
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
