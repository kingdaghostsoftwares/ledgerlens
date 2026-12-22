"""Strict per-client workspace isolation, onboarding state, and profile management."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
import uuid

_CLIENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def validate_client_id(client_id: str) -> str:
    """Validate client_id to prevent path traversal or invalid directory names."""
    cid = str(client_id or "").strip()
    if not _CLIENT_ID_RE.match(cid):
        raise ValueError(f"Invalid client ID: {client_id!r}")
    return cid


def resolve_data_root(explicit_data_dir: str | Path | None = None) -> Path:
    """Resolve persistent app data directory (AppData\\LedgerLens when frozen, local data/ in dev)."""
    if explicit_data_dir is not None:
        return Path(explicit_data_dir)
    if getattr(sys, "frozen", False):
        base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
        target = base / "LedgerLens"
        legacy = base / "TxnCleaner"
        if not target.exists() and legacy.exists():
            try:
                shutil.copytree(legacy, target)
            except Exception:
                pass
        return target
    return Path(__file__).resolve().parents[1] / "data"


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug[:40] or "client"


def _atomic_write_json(target: Path, data: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    try:
        tmp.write_text(payload, encoding="utf-8")
        for attempt in range(5):
            try:
                tmp.replace(target)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


class ClientManager:
    """Manages isolated client folders, profiles, uploads, rules, and vaults."""

    def __init__(
        self,
        data_root: str | Path | None = None,
        seed_root_dir: str | Path | None = None,
        clean_start: bool = False,
    ) -> None:
        self.data_root = resolve_data_root(data_root)
        self.clients_dir = self.data_root / "clients"
        self.ocr_cache_dir = self.data_root / "ocr_cache"
        self.index_path = self.data_root / "clients_index.json"

        self.data_root.mkdir(parents=True, exist_ok=True)
        self.clients_dir.mkdir(parents=True, exist_ok=True)
        self.ocr_cache_dir.mkdir(parents=True, exist_ok=True)

        if not self.index_path.exists():
            if not clean_start and seed_root_dir is not None:
                self._bootstrap_seed_client(Path(seed_root_dir))
            else:
                self._save_index({"active_client_id": "", "clients": []})

    def _load_index(self) -> dict:
        if not self.index_path.exists():
            return {"active_client_id": "", "clients": []}
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("clients_index.json root is not an object")
            return {
                "active_client_id": str(data.get("active_client_id") or ""),
                "clients": list(data.get("clients") or []),
            }
        except Exception:
            try:
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                bak = self.index_path.with_name(f"{self.index_path.name}.corrupt.{ts}.bak")
                if not bak.exists():
                    shutil.copy2(self.index_path, bak)
            except OSError:
                pass
            return {"active_client_id": "", "clients": []}

    def _save_index(self, data: dict) -> None:
        _atomic_write_json(self.index_path, data)

    def _bootstrap_seed_client(self, root_dir: Path) -> None:
        """Auto-create default client from existing bank folders in dev workspace (migration-safe)."""
        linked_folders: list[str] = []
        if root_dir.exists():
            try:
                children = sorted(root_dir.iterdir())
            except OSError:
                children = []
            for child in children:
                if not child.is_dir():
                    continue
                app_dir_name = Path(__file__).resolve().parents[1].name.lower()
                if child.name.lower() in (app_dir_name, "txn_cleaner", "ledgerlens", ".git", "__pycache__", "dist", "build"):
                    continue
                try:
                    has_stmt = any(
                        f.is_file() and f.suffix.lower() in (".pdf", ".csv", ".xlsx", ".xlsm")
                        for f in child.iterdir()
                    )
                except OSError:
                    has_stmt = False
                if has_stmt:
                    linked_folders.append(str(child))

        if not linked_folders:
            self._save_index({"active_client_id": "", "clients": []})
            return

        self._save_index({"active_client_id": "", "clients": []})
        profile = self.create_client(
            name="Default Workspace",
            pan="",
            gstin="",
            holder_aliases=[],
            default_home_branch="SHILLONG",
            linked_folders=linked_folders,
        )
        cid = profile["id"]
        _, uploads_dir, state_path, _ = self.get_client_paths(cid)

        # Migrate legacy single-user state & uploads if present
        legacy_state = self.data_root / "workspace_state.json"
        if legacy_state.exists() and not state_path.exists():
            shutil.copy2(legacy_state, state_path)
        legacy_uploads = self.data_root / "uploads"
        if legacy_uploads.exists():
            for f in legacy_uploads.iterdir():
                if f.is_file():
                    shutil.copy2(f, uploads_dir / f.name)

    def list_clients(self) -> list[dict]:
        idx = self._load_index()
        return idx["clients"]

    def get_active_client_id(self) -> str:
        idx = self._load_index()
        active = idx.get("active_client_id", "")
        ids = {c["id"] for c in idx["clients"]}
        if active in ids:
            return active
        if idx["clients"]:
            first_id = idx["clients"][0]["id"]
            idx["active_client_id"] = first_id
            self._save_index(idx)
            return first_id
        return ""

    def set_active_client(self, client_id: str) -> dict:
        cid = validate_client_id(client_id)
        idx = self._load_index()
        match = next((c for c in idx["clients"] if c["id"] == cid), None)
        if not match:
            raise ValueError(f"Client '{cid}' not found")
        idx["active_client_id"] = cid
        self._save_index(idx)
        return self.get_profile(cid)

    def get_client_paths(self, client_id: str, create_dirs: bool = True) -> tuple[Path, Path, Path, Path]:
        cid = validate_client_id(client_id)
        cdir = self.clients_dir / cid
        uploads_dir = cdir / "uploads"
        if create_dirs:
            uploads_dir.mkdir(parents=True, exist_ok=True)
        return (
            cdir / "client_profile.json",
            uploads_dir,
            cdir / "workspace_state.json",
            cdir / "vault.enc",
        )

    def get_client_db_path(self, client_id: str) -> Path:
        cid = validate_client_id(client_id)
        cdir = self.clients_dir / cid
        cdir.mkdir(parents=True, exist_ok=True)
        return cdir / "workspace.db"

    def get_profile(self, client_id: str) -> dict:
        if not client_id:
            return {}
        cid = validate_client_id(client_id)
        p_path, _, _, _ = self.get_client_paths(cid, create_dirs=False)
        if not p_path.exists():
            return {}
        try:
            return json.loads(p_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def save_profile(self, profile: dict) -> dict:
        cid = validate_client_id(profile["id"])
        p_path, _, _, _ = self.get_client_paths(cid, create_dirs=True)
        _atomic_write_json(p_path, profile)

        idx = self._load_index()
        updated = False
        for entry in idx["clients"]:
            if entry["id"] == cid:
                entry["name"] = profile["name"]
                entry["pan"] = profile.get("pan", "")
                entry["gstin"] = profile.get("gstin", "")
                updated = True
        if updated:
            self._save_index(idx)
        return profile

    def create_client(
        self,
        name: str,
        pan: str = "",
        gstin: str = "",
        holder_aliases: list[str] | None = None,
        default_home_branch: str = "SHILLONG",
        linked_folders: list[str] | None = None,
    ) -> dict:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Client name is required")

        idx = self._load_index()
        existing_ids = {c["id"] for c in idx["clients"]}
        base_slug = _slugify(clean_name)
        cid = base_slug
        n = 2
        while cid in existing_ids or (self.clients_dir / cid).exists():
            cid = f"{base_slug}_{n}"
            n += 1

        if holder_aliases is None:
            aliases = [clean_name.upper()]
        else:
            aliases = [a.strip().upper() for a in holder_aliases if a and a.strip()]
            if clean_name.upper() not in aliases and holder_aliases:
                aliases.insert(0, clean_name.upper())

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        profile = {
            "id": cid,
            "name": clean_name,
            "pan": pan.strip().upper(),
            "gstin": gstin.strip().upper(),
            "holder_aliases": aliases,
            "default_home_branch": (default_home_branch or "SHILLONG").strip().upper(),
            "account_home_branches": {},
            "linked_folders": list(linked_folders or []),
            "created_at": now_str,
        }
        # Write profile first so index never points at an uninitialized client folder
        p_path, _, _, _ = self.get_client_paths(cid, create_dirs=True)
        _atomic_write_json(p_path, profile)
        idx["clients"].append(
            {
                "id": cid,
                "name": clean_name,
                "pan": profile["pan"],
                "gstin": profile["gstin"],
                "created_at": now_str,
            }
        )
        idx["active_client_id"] = cid
        self._save_index(idx)
        return profile

    def update_client(self, client_id: str, updates: dict) -> dict:
        cid = validate_client_id(client_id)
        profile = self.get_profile(cid)
        if not profile:
            raise ValueError(f"Client '{cid}' not found")
        for key in ("name", "pan", "gstin", "default_home_branch"):
            if key in updates and updates[key] is not None:
                val = str(updates[key]).strip()
                if key == "name" and not val:
                    raise ValueError("Client name cannot be empty")
                if key == "default_home_branch" and not val:
                    raise ValueError("Default home branch cannot be empty")
                profile[key] = val.upper() if key in ("pan", "gstin", "default_home_branch") else val
        if "holder_aliases" in updates and isinstance(updates["holder_aliases"], list):
            profile["holder_aliases"] = [str(a).strip().upper() for a in updates["holder_aliases"] if str(a).strip()]
        if "account_home_branches" in updates and isinstance(updates["account_home_branches"], dict):
            profile["account_home_branches"] = {
                str(k): str(v).strip().upper() for k, v in updates["account_home_branches"].items() if str(v).strip()
            }
        if "linked_folders" in updates and isinstance(updates["linked_folders"], list):
            profile["linked_folders"] = [str(x).strip() for x in updates["linked_folders"] if str(x).strip()]
        return self.save_profile(profile)

    def delete_client(self, client_id: str) -> None:
        cid = validate_client_id(client_id)
        idx = self._load_index()
        idx["clients"] = [c for c in idx["clients"] if c["id"] != cid]
        if idx["active_client_id"] == cid:
            idx["active_client_id"] = idx["clients"][0]["id"] if idx["clients"] else ""
        self._save_index(idx)
        cdir = self.clients_dir / cid
        if cdir.exists():
            shutil.rmtree(cdir, ignore_errors=True)
