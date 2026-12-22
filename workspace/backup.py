"""Portable workspace backup (.zip) export, inspect, and atomic restore with overwrite support."""

from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import tempfile
import uuid
import zipfile

from cryptography.fernet import Fernet, InvalidToken

from version import get_version
from workspace.client_manager import ClientManager, _slugify, validate_client_id
from workspace.store import SCHEMA_VERSION, WorkspaceStore
from workspace.vault import PasswordVault

BACKUP_FORMAT = "ledgerlens_backup"
BACKUP_FORMAT_VERSION = 1
_PBKDF2_ITERATIONS = 200_000
_MIN_PBKDF2_ITERATIONS = 1_000
_MAX_PBKDF2_ITERATIONS = 1_000_000
_STATEMENT_EXTS = {".pdf", ".csv", ".xlsx", ".xlsm"}
_MAX_ARCHIVE_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB safety limit


def _derive_fernet_key(passphrase: str, salt: bytes, iterations: int = _PBKDF2_ITERATIONS) -> bytes:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        passphrase.encode("utf-8"),
        salt,
        iterations,
        dklen=32,
    )
    return base64.urlsafe_b64encode(dk)


def _encrypt_vault_entries(entries: list[dict], passphrase: str) -> bytes:
    if not passphrase:
        raise ValueError("Passphrase is required to encrypt the password vault")
    salt = os.urandom(16)
    fernet = Fernet(_derive_fernet_key(passphrase, salt, _PBKDF2_ITERATIONS))
    payload = json.dumps(entries, ensure_ascii=False).encode("utf-8")
    token = fernet.encrypt(payload).decode("ascii")
    envelope = {
        "version": 1,
        "kdf": "pbkdf2_sha256",
        "iterations": _PBKDF2_ITERATIONS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "cipher": token,
    }
    return json.dumps(envelope, indent=2).encode("utf-8")


def _decrypt_vault_entries(raw: bytes, passphrase: str) -> list[dict]:
    if not passphrase:
        raise ValueError("Backup passphrase is required to restore saved PDF passwords")
    try:
        envelope = json.loads(raw.decode("utf-8"))
        salt = base64.b64decode(envelope["salt"])
        iterations = int(envelope.get("iterations") or _PBKDF2_ITERATIONS)
        if not (_MIN_PBKDF2_ITERATIONS <= iterations <= _MAX_PBKDF2_ITERATIONS):
            raise ValueError(f"Unsupported PBKDF2 iteration count: {iterations}")
        token = envelope["cipher"].encode("ascii")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Portable password vault data is invalid or corrupted") from exc
    try:
        fernet = Fernet(_derive_fernet_key(passphrase, salt, iterations))
        plaintext = fernet.decrypt(token).decode("utf-8")
        entries = json.loads(plaintext)
    except (InvalidToken, Exception) as exc:
        raise ValueError("Incorrect backup passphrase") from exc
    if not isinstance(entries, list):
        raise ValueError("Portable password vault entries are malformed")
    return [e for e in entries if isinstance(e, dict) and e.get("password")]


def _safe_zip_member(name: str) -> PurePosixPath:
    """Validate a zip archive member path and reject traversal/absolute paths."""
    if not name or "\x00" in name:
        raise ValueError(f"Invalid archive member path: {name!r}")
    norm = name.replace("\\", "/")
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
        raise ValueError(f"Unsafe absolute path in backup archive: {name!r}")
    pp = PurePosixPath(norm)
    if any(part == ".." for part in pp.parts):
        raise ValueError(f"Unsafe path traversal in backup archive: {name!r}")
    return pp


def _validate_zip_members(zf: zipfile.ZipFile) -> None:
    total_size = 0
    for info in zf.infolist():
        _safe_zip_member(info.filename)
        total_size += max(0, info.file_size)
        if total_size > _MAX_ARCHIVE_UNCOMPRESSED_BYTES:
            raise ValueError("Backup archive exceeds maximum allowed uncompressed size")


def _snapshot_sqlite_db(src_db: Path, dst_db: Path) -> None:
    """Take an atomic, lock-safe SQLite snapshot via sqlite3.Connection.backup()."""
    if not src_db.exists():
        return
    src_conn = sqlite3.connect(str(src_db), timeout=30.0)
    dst_conn = sqlite3.connect(str(dst_db), timeout=30.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()


def _collect_linked_statement_files(db_path: Path, profile: dict, existing_names: set[str]) -> list[Path]:
    """Find readable statement files referenced in DB or linked_folders that are outside uploads/."""
    found: dict[str, Path] = {}
    if db_path.exists():
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        try:
            rows = conn.execute(
                "SELECT source_file, file_path FROM statements WHERE mapping_hash != 'MANUAL'"
            ).fetchall()
            for source_file, file_path in rows:
                name = str(source_file or "").strip()
                if not name or name in existing_names or name in found:
                    continue
                p = Path(str(file_path or ""))
                if p.is_file():
                    found[name] = p
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    for fld in profile.get("linked_folders") or []:
        folder = Path(str(fld or ""))
        if not folder.is_dir():
            continue
        try:
            for p in sorted(folder.iterdir()):
                if not p.is_file():
                    continue
                if p.suffix.lower() not in _STATEMENT_EXTS:
                    continue
                if p.name.startswith("~$") or p.name.startswith("_inspect_") or p.name.startswith("_tmp_"):
                    continue
                if p.name in existing_names or p.name in found:
                    continue
                found[p.name] = p
        except OSError:
            continue

    return [found[k] for k in sorted(found.keys())]


def _count_db_statements(db_path: Path) -> int:
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        row = conn.execute("SELECT COUNT(*) FROM statements").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def _safe_filename_part(text: str) -> str:
    cleaned = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in (text or "").strip())
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    return cleaned.strip("_")[:40] or "Client"


def export_backup(
    cm: ClientManager,
    scope: str = "all",
    client_id: str = "",
    include_vault: bool = False,
    passphrase: str = "",
    bundle_linked_folders: bool = True,
) -> tuple[str, bytes]:
    """Create a portable .zip backup of all clients or a single client."""
    clean_scope = (scope or "all").strip().lower()
    if clean_scope not in ("all", "client"):
        raise ValueError("scope must be 'all' or 'client'")

    all_clients = cm.list_clients()
    if not all_clients:
        raise ValueError("No clients available to export")

    if clean_scope == "client":
        target_id = (client_id or cm.get_active_client_id() or "").strip()
        selected = [c for c in all_clients if c["id"] == target_id]
        if not selected:
            raise ValueError(f"Client '{target_id}' not found")
    else:
        selected = list(all_clients)

    if include_vault and not passphrase:
        raise ValueError("A backup passphrase is required when including the saved PDF password vault")

    buf = io.BytesIO()
    manifest_clients: list[dict] = []
    any_vault_included = False
    exported_at = datetime.now().isoformat(timespec="seconds")

    with tempfile.TemporaryDirectory(prefix="ll_export_") as tmpdir:
        tmp_root = Path(tmpdir)
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for entry in selected:
                cid = entry["id"]
                p_path, uploads_dir, state_path, vault_path = cm.get_client_paths(cid)
                db_path = cm.get_client_db_path(cid)
                profile = cm.get_profile(cid) or {
                    "id": cid,
                    "name": entry.get("name", cid),
                    "pan": entry.get("pan", ""),
                    "gstin": entry.get("gstin", ""),
                    "holder_aliases": [entry.get("name", cid).upper()],
                    "default_home_branch": "SHILLONG",
                    "account_home_branches": {},
                    "linked_folders": [],
                    "created_at": entry.get("created_at", ""),
                }

                # Snapshot SQLite DB atomically (or bundle legacy workspace_state.json if DB absent)
                snap_db = tmp_root / f"{cid}.workspace.db"
                stmt_count = 0
                if db_path.exists():
                    _snapshot_sqlite_db(db_path, snap_db)
                    stmt_count = _count_db_statements(snap_db)
                    zf.write(snap_db, arcname=f"clients/{cid}/workspace.db")
                elif state_path.exists():
                    zf.write(state_path, arcname=f"clients/{cid}/workspace_state.json")

                # Bundle uploaded files
                file_count = 0
                bundled_names: set[str] = set()
                if uploads_dir.exists():
                    for f in sorted(uploads_dir.iterdir()):
                        if not f.is_file():
                            continue
                        if f.name.startswith("~$") or f.name.startswith("_inspect_") or f.name.startswith("_tmp_"):
                            continue
                        zf.write(f, arcname=f"clients/{cid}/uploads/{f.name}")
                        bundled_names.add(f.name)
                        file_count += 1

                # Bundle readable statement files from external linked_folders
                archived_profile = dict(profile)
                if bundle_linked_folders:
                    linked_files = _collect_linked_statement_files(snap_db if snap_db.exists() else db_path, profile, bundled_names)
                    for lf in linked_files:
                        zf.write(lf, arcname=f"clients/{cid}/uploads/{lf.name}")
                        bundled_names.add(lf.name)
                        file_count += 1
                    archived_profile["linked_folders"] = []

                zf.writestr(
                    f"clients/{cid}/client_profile.json",
                    json.dumps(archived_profile, indent=2, ensure_ascii=False).encode("utf-8"),
                )

                # Optionally re-encrypt saved PDF password vault with user passphrase
                client_has_vault = False
                if include_vault and vault_path.exists():
                    vault = PasswordVault(vault_path)
                    v_entries = vault.export_entries()
                    if v_entries:
                        enc_bytes = _encrypt_vault_entries(v_entries, passphrase)
                        zf.writestr(f"clients/{cid}/vault_portable.enc", enc_bytes)
                        client_has_vault = True
                        any_vault_included = True

                manifest_clients.append(
                    {
                        "id": cid,
                        "name": archived_profile.get("name", cid),
                        "pan": archived_profile.get("pan", ""),
                        "gstin": archived_profile.get("gstin", ""),
                        "statement_count": stmt_count,
                        "file_count": file_count,
                        "has_vault": client_has_vault,
                    }
                )

            manifest = {
                "format": BACKUP_FORMAT,
                "format_version": BACKUP_FORMAT_VERSION,
                "app_version": get_version(),
                "schema_version": SCHEMA_VERSION,
                "exported_at": exported_at,
                "scope": clean_scope,
                "bundled_linked_folders": bool(bundle_linked_folders),
                "has_vault": any_vault_included,
                "active_client_id": selected[0]["id"] if clean_scope == "client" else cm.get_active_client_id(),
                "clients": manifest_clients,
            }
            zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8"))

    date_tag = datetime.now().strftime("%Y-%m-%d")
    if clean_scope == "client":
        cname = _safe_filename_part(manifest_clients[0]["name"])
        fname = f"LedgerLens_Backup_{cname}_{date_tag}.zip"
    else:
        fname = f"LedgerLens_Backup_All_Clients_{date_tag}.zip"
    return fname, buf.getvalue()


def inspect_backup(zip_bytes: bytes, cm: ClientManager) -> dict:
    """Validate a backup archive and preview which local clients would be overwritten."""
    if not zip_bytes:
        raise ValueError("Backup file is empty")
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r")
    except zipfile.BadZipFile as exc:
        raise ValueError("Uploaded file is not a valid .zip backup archive") from exc

    with zf:
        _validate_zip_members(zf)
        try:
            manifest_raw = zf.read("manifest.json")
        except KeyError as exc:
            raise ValueError("Missing manifest.json — this is not a valid LedgerLens backup") from exc
        try:
            manifest = json.loads(manifest_raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError("Invalid manifest.json in backup archive") from exc

        if manifest.get("format") != BACKUP_FORMAT:
            raise ValueError("Unrecognized backup format (expected LedgerLens backup)")
        fmt_ver = int(manifest.get("format_version") or 0)
        if fmt_ver > BACKUP_FORMAT_VERSION or fmt_ver < 1:
            raise ValueError(f"Unsupported backup format version: {fmt_ver}")
        schema_ver = int(manifest.get("schema_version") or 0)
        if schema_ver > SCHEMA_VERSION:
            raise ValueError(
                f"This backup was created with a newer database schema (v{schema_ver} > v{SCHEMA_VERSION}). "
                "Please update LedgerLens before restoring."
            )

        clients = manifest.get("clients")
        if not isinstance(clients, list) or not clients:
            raise ValueError("Backup archive contains no clients")

        existing_map = {c["id"]: c for c in cm.list_clients()}
        will_overwrite: list[str] = []
        new_ids: list[str] = []
        seen_manifest_ids: set[str] = set()
        enriched_clients: list[dict] = []
        for c in clients:
            raw_cid = str(c.get("id") or "").strip()
            if not raw_cid:
                continue
            cid = validate_client_id(raw_cid)
            if cid in seen_manifest_ids:
                raise ValueError(f"Duplicate client ID in backup manifest: {cid}")
            seen_manifest_ids.add(cid)
            is_existing = cid in existing_map
            if is_existing:
                will_overwrite.append(cid)
            else:
                new_ids.append(cid)
            enriched_clients.append(
                {
                    "id": cid,
                    "name": str(c.get("name") or cid),
                    "pan": str(c.get("pan") or ""),
                    "gstin": str(c.get("gstin") or ""),
                    "statement_count": int(c.get("statement_count") or 0),
                    "file_count": int(c.get("file_count") or 0),
                    "has_vault": bool(c.get("has_vault")),
                    "will_overwrite": is_existing,
                    "existing_name": existing_map[cid]["name"] if is_existing else "",
                }
            )

        if not enriched_clients:
            raise ValueError("Backup archive contains no valid clients")

        return {
            "ok": True,
            "format_version": fmt_ver,
            "app_version": str(manifest.get("app_version") or ""),
            "schema_version": schema_ver,
            "exported_at": str(manifest.get("exported_at") or ""),
            "scope": str(manifest.get("scope") or "all"),
            "has_vault": bool(manifest.get("has_vault")),
            "clients": enriched_clients,
            "will_overwrite_ids": will_overwrite,
            "new_ids": new_ids,
            "existing_client_count": len(existing_map),
            "unrelated_local_ids": [cid for cid in existing_map if cid not in set(will_overwrite)],
        }


def _relink_restored_statements(db_path: Path, uploads_dir: Path) -> None:
    """Update cached statement file_path, metadata_json, file_size, and file_mtime_ns to match extracted uploads/."""
    if not db_path.exists():
        return
    # Ensure additive schema migrations run first if backup is from an older schema version
    WorkspaceStore(db_path)

    file_stats: dict[str, tuple[str, int, int]] = {}
    if uploads_dir.exists():
        for f in uploads_dir.iterdir():
            if not f.is_file():
                continue
            st = f.stat()
            file_stats[f.name] = (str(f), st.st_size, st.st_mtime_ns)

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        rows = conn.execute(
            "SELECT source_file, metadata_json FROM statements WHERE mapping_hash != 'MANUAL'"
        ).fetchall()
        updates = []
        for source_file, meta_json in rows:
            if source_file in file_stats:
                fp, fsz, fmt = file_stats[source_file]
                new_meta_json = meta_json
                if meta_json:
                    try:
                        meta_obj = json.loads(meta_json)
                        if isinstance(meta_obj, dict):
                            meta_obj["file_path"] = fp
                            meta_obj["is_readonly"] = False
                            new_meta_json = json.dumps(meta_obj, ensure_ascii=False)
                    except Exception:
                        pass
                updates.append((fp, fsz, fmt, 0, new_meta_json, source_file))
        with conn:
            if updates:
                conn.executemany(
                    """
                    UPDATE statements
                    SET file_path = ?, file_size = ?, file_mtime_ns = ?, is_readonly = ?, metadata_json = ?
                    WHERE source_file = ?
                    """,
                    updates,
                )
            try:
                conn.execute("DELETE FROM skipped_parse_cache")
            except sqlite3.Error:
                pass
    finally:
        conn.close()


def _extract_client_folder(zf: zipfile.ZipFile, src_cid: str, dest_dir: Path, byte_budget: list[int] | None = None) -> None:
    prefix = f"clients/{src_cid}/"
    dest_dir.mkdir(parents=True, exist_ok=True)
    for info in zf.infolist():
        if info.is_dir():
            continue
        norm = info.filename.replace("\\", "/")
        if not norm.startswith(prefix):
            continue
        rel = norm[len(prefix):]
        rel_pp = _safe_zip_member(rel)
        if not rel_pp.parts:
            continue
        # Never extract legacy machine-bound vault.enc from backup; only vault_portable.enc is used
        if rel_pp.as_posix() == "vault.enc":
            continue
        target = dest_dir.joinpath(*rel_pp.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info, "r") as src, target.open("wb") as dst:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                if byte_budget is not None:
                    byte_budget[0] += len(chunk)
                    if byte_budget[0] > _MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                        raise ValueError("Backup archive exceeded maximum allowed uncompressed size during extraction")
                dst.write(chunk)


def _unique_client_id(base_name: str, existing_ids: set[str]) -> str:
    base_slug = _slugify(base_name)
    cid = base_slug
    n = 2
    while cid in existing_ids:
        cid = f"{base_slug}_{n}"
        n += 1
    return cid


def import_backup(
    zip_bytes: bytes,
    cm: ClientManager,
    mode: str = "overwrite_matching",
    target_client_id: str = "",
    passphrase: str = "",
    skip_vault: bool = False,
) -> dict:
    """Restore a backup archive onto this system using staged extraction and atomic swap.

    Modes:
    - overwrite_matching (default): overwrite matching client IDs, keep unrelated local clients.
    - overwrite_all: replace entire workspace with the backup's clients.
    - overwrite_client: restore a single-client backup over target_client_id.
    - create_new: import a single-client backup as a brand-new client ID.
    """
    clean_mode = (mode or "overwrite_matching").strip().lower()
    if clean_mode not in ("overwrite_matching", "overwrite_all", "overwrite_client", "create_new"):
        raise ValueError(f"Unsupported import mode: {clean_mode}")

    preview = inspect_backup(zip_bytes, cm)
    manifest_clients = preview["clients"]

    if clean_mode in ("overwrite_client", "create_new") and len(manifest_clients) != 1:
        raise ValueError("Selected mode requires a single-client backup archive")

    target_cid = ""
    if clean_mode == "overwrite_client":
        target_cid = (target_client_id or "").strip()
        if not target_cid:
            target_cid = manifest_clients[0]["id"]
        target_cid = validate_client_id(target_cid)
        existing_ids_check = {c["id"] for c in cm.list_clients()}
        if target_cid not in existing_ids_check:
            raise ValueError(f"Target client '{target_cid}' does not exist")

    stage_root = cm.data_root / f".restore_tmp_{uuid.uuid4().hex[:10]}"
    stage_root.mkdir(parents=True, exist_ok=True)
    backup_swaps: list[tuple[Path, Path | None]] = []  # (live_dir, bak_dir_or_None)

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r") as zf:
            _validate_zip_members(zf)
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            byte_budget = [0]

            # Pre-validate and decrypt all portable vaults BEFORE touching any live data
            decrypted_vaults: dict[str, list[dict]] = {}
            vault_restored = False
            if preview["has_vault"] and not skip_vault:
                for c in manifest_clients:
                    src_cid = c["id"]
                    member = f"clients/{src_cid}/vault_portable.enc"
                    try:
                        raw_vault = zf.read(member)
                    except KeyError:
                        continue
                    decrypted_vaults[src_cid] = _decrypt_vault_entries(raw_vault, passphrase)

            # Determine source -> destination client ID mapping
            existing_index = cm._load_index()
            existing_clients = list(existing_index["clients"])
            existing_ids = {c["id"] for c in existing_clients}
            reserved_ids = set(existing_ids)

            plan: list[tuple[str, str, dict]] = []  # (src_cid, dst_cid, meta)
            for c in manifest_clients:
                src_cid = c["id"]
                if clean_mode == "create_new":
                    dst_cid = _unique_client_id(c["name"] or src_cid, reserved_ids)
                    reserved_ids.add(dst_cid)
                elif clean_mode == "overwrite_client":
                    dst_cid = target_cid
                else:
                    dst_cid = src_cid
                plan.append((src_cid, dst_cid, c))

            # Stage and prepare each client folder
            staged_dirs: list[tuple[str, str, Path, dict]] = []
            for src_cid, dst_cid, cmeta in plan:
                sdir = stage_root / dst_cid
                _extract_client_folder(zf, src_cid, sdir, byte_budget=byte_budget)
                uploads_dir = sdir / "uploads"
                uploads_dir.mkdir(parents=True, exist_ok=True)

                # Remove portable encrypted file from final client dir
                portable_path = sdir / "vault_portable.enc"
                if portable_path.exists():
                    portable_path.unlink()

                # Load/update client_profile.json
                p_path = sdir / "client_profile.json"
                if p_path.exists():
                    profile = json.loads(p_path.read_text(encoding="utf-8"))
                else:
                    profile = {
                        "id": dst_cid,
                        "name": cmeta["name"],
                        "pan": cmeta.get("pan", ""),
                        "gstin": cmeta.get("gstin", ""),
                        "holder_aliases": [cmeta["name"].upper()],
                        "default_home_branch": "SHILLONG",
                        "account_home_branches": {},
                        "linked_folders": [],
                        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    }
                profile["id"] = dst_cid
                if manifest.get("bundled_linked_folders", True):
                    profile["linked_folders"] = []
                p_path.write_text(json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8")

                # Re-encrypt decrypted vault entries for THIS machine (preserving saved_at)
                if src_cid in decrypted_vaults:
                    target_vault = PasswordVault(sdir / "vault.enc")
                    target_vault.clear_all()
                    for ve in decrypted_vaults[src_cid]:
                        target_vault.save_password(
                            str(ve.get("label") or "PDF Password"),
                            str(ve["password"]),
                            saved_at=str(ve.get("saved_at") or "") or None,
                        )
                    vault_restored = True

                staged_dirs.append((src_cid, dst_cid, sdir, profile))

        # Swap staged folders into live clients/ directory with rollback on error
        overwritten_clients: list[str] = []
        imported_clients: list[str] = []
        bak_root = cm.data_root / f".restore_bak_{uuid.uuid4().hex[:10]}"
        bak_root.mkdir(parents=True, exist_ok=True)

        try:
            moved_existing: set[str] = set()
            if clean_mode == "overwrite_all":
                for existing in existing_clients:
                    ex_id = existing["id"]
                    live_dir = cm.clients_dir / ex_id
                    if live_dir.exists():
                        bak_dir = bak_root / ex_id
                        shutil.move(str(live_dir), str(bak_dir))
                        backup_swaps.append((live_dir, bak_dir))
                        moved_existing.add(ex_id)
                        if ex_id in {dst for _, dst, _, _ in staged_dirs}:
                            overwritten_clients.append(ex_id)

            for src_cid, dst_cid, sdir, profile in staged_dirs:
                live_dir = cm.clients_dir / dst_cid
                if clean_mode != "overwrite_all" and live_dir.exists():
                    bak_dir = bak_root / dst_cid
                    shutil.move(str(live_dir), str(bak_dir))
                    backup_swaps.append((live_dir, bak_dir))
                    overwritten_clients.append(dst_cid)
                elif dst_cid not in moved_existing:
                    backup_swaps.append((live_dir, None))

                if live_dir.exists():
                    shutil.rmtree(live_dir)
                shutil.move(str(sdir), str(live_dir))
                # Relink DB file_path/metadata_json/mtime/size to final live uploads/ path
                _relink_restored_statements(live_dir / "workspace.db", live_dir / "uploads")
                imported_clients.append(dst_cid)

            # Rebuild clients_index.json
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            new_entries_by_id: dict[str, dict] = {}
            for _, dst_cid, _, profile in staged_dirs:
                new_entries_by_id[dst_cid] = {
                    "id": dst_cid,
                    "name": profile.get("name", dst_cid),
                    "pan": profile.get("pan", ""),
                    "gstin": profile.get("gstin", ""),
                    "created_at": profile.get("created_at") or now_str,
                }

            kept_clients: list[str] = []
            if clean_mode == "overwrite_all":
                final_clients = list(new_entries_by_id.values())
            else:
                final_clients = []
                seen_ids: set[str] = set()
                for c in existing_clients:
                    cid = c["id"]
                    if cid in new_entries_by_id:
                        final_clients.append(new_entries_by_id[cid])
                        seen_ids.add(cid)
                    else:
                        final_clients.append(c)
                        kept_clients.append(cid)
                        seen_ids.add(cid)
                for cid, entry in new_entries_by_id.items():
                    if cid not in seen_ids:
                        final_clients.append(entry)

            preferred_active = imported_clients[0] if imported_clients else ""
            if clean_mode == "overwrite_all":
                manifest_active = str(manifest.get("active_client_id") or "")
                if manifest_active in {c["id"] for c in final_clients}:
                    preferred_active = manifest_active

            cm._save_index({"active_client_id": preferred_active, "clients": final_clients})
        except Exception:
            # Roll back swapped directories on any failure (never nest bak_dir inside live_dir)
            for live_dir, bak_dir in reversed(backup_swaps):
                if live_dir.exists():
                    shutil.rmtree(live_dir, ignore_errors=True)
                if bak_dir is not None and bak_dir.exists() and not live_dir.exists():
                    try:
                        shutil.move(str(bak_dir), str(live_dir))
                    except OSError:
                        pass
            raise
        finally:
            if bak_root.exists():
                shutil.rmtree(bak_root, ignore_errors=True)

        return {
            "ok": True,
            "mode": clean_mode,
            "imported_clients": imported_clients,
            "overwritten_clients": overwritten_clients,
            "kept_clients": kept_clients,
            "active_client_id": cm.get_active_client_id(),
            "vault_restored": vault_restored,
            "vault_skipped": bool(preview["has_vault"] and skip_vault),
        }
    finally:
        if stage_root.exists():
            shutil.rmtree(stage_root, ignore_errors=True)
