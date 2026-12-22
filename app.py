"""Local multi-client web dashboard server for LedgerLens (Transaction Cleaner & Party Reconciliation)."""

from __future__ import annotations

import argparse
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
from socketserver import ThreadingMixIn
import sys
import threading
import urllib.parse
import uuid
import webbrowser
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from bottle import Bottle, HTTPResponse, request, response, static_file

if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    BASE_DIR = Path(sys._MEIPASS)
    APP_ROOT = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
    APP_ROOT = BASE_DIR.parent

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from cleaner.aggregator import (
    annotate_cts_pairs,
    build_audit_alerts,
    build_cash_summary,
    build_kpis,
    build_monthly_summary,
    build_party_tallies,
    build_self_and_other,
    build_yearly_comparison,
    describe_filter,
    detect_contra_pairs,
    filter_transactions,
    find_contra_pairs,
    find_self_transfer_candidates,
    get_filter_options,
    serialize_txn,
)
from cleaner.classifier import (
    ENTITY_GROUP_LABELS,
    STARTER_CATEGORY_PRESETS,
    CleanedTransaction,
    _is_home_branch,
    classify_transaction,
    get_category_definitions,
    get_category_labels,
    get_party_tally_groups,
    make_category_code,
)
from cleaner.dedup import analyze_overlaps_and_deduplicate
from cleaner.normalizer import (
    apply_saved_aliases_for_new_statement,
    apply_workspace_rules,
    auto_merge_for_new_statement,
    auto_merge_suggestions,
    cluster_and_apply_merges,
    find_merge_suggestions,
    reconcile_statement_transactions,
    resolve_alias,
    update_suggestions_after_merge,
)
from exporter.csv_export import export_csv_dataset
from parsers.models import (
    ParsedStatement,
    PasswordRequiredError,
    RawTransaction,
    ReconciliationReport,
    StatementMetadata,
    make_account_label,
)
from parsers.ocr_engine import file_sha256, release_ocr_engine, set_ocr_progress_callback
from version import get_version
from workspace.backup import export_backup, import_backup, inspect_backup
from workspace.client_manager import ClientManager
from workspace.store import WorkspaceStore
from workspace.vault import PasswordVault


def parse_any_statement(*args, **kwargs):
    from parsers.router import parse_any_statement as _impl

    return _impl(*args, **kwargs)


def unlock_pdf_password(*args, **kwargs):
    from parsers.router import unlock_pdf_password as _impl

    return _impl(*args, **kwargs)


def inspect_tabular_headers(*args, **kwargs):
    from parsers.tabular import inspect_tabular_headers as _impl

    return _impl(*args, **kwargs)


def export_full_workbook(*args, **kwargs):
    from exporter.excel_export import export_full_workbook as _impl

    return _impl(*args, **kwargs)


def export_party_workbook(*args, **kwargs):
    from exporter.excel_export import export_party_workbook as _impl

    return _impl(*args, **kwargs)


def export_full_pdf(*args, **kwargs):
    from exporter.pdf_export import export_full_pdf as _impl

    return _impl(*args, **kwargs)


def export_party_pdf(*args, **kwargs):
    from exporter.pdf_export import export_party_pdf as _impl

    return _impl(*args, **kwargs)

STATIC_DIR = BASE_DIR / "static"


class _ThreadedWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _FastWSGIHandler(WSGIRequestHandler):
    disable_nagle_algorithm = True

    def log_message(self, format: str, *args: object) -> None:
        return


def _mapping_hash(tmap: dict | None) -> str:
    if not tmap:
        return ""
    return hashlib.sha1(json.dumps(tmap, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _clamp_int(raw: object, default: int, lo: int, hi: int) -> int:
    try:
        val = int(str(raw))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def _parse_money_input(raw: object) -> Decimal | None:
    s = re.sub(r"[\s,₹]", "", str(raw or ""))
    if not s:
        return None
    try:
        return Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def _empty_state_dict(home_branch: str = "SHILLONG") -> dict:
    return {
        "home_branch": home_branch,
        "aliases": {},
        "txn_overrides": {},
        "party_remarks": {},
        "dismissed_suggestions": [],
        "excluded_files": [],
        "tabular_mappings": {},
        "statement_opening_overrides": {},
        "statement_modes": {},
        "deduplicate_overlaps": True,
        "auto_merge_on_import": True,
        "manual_transactions": [],
        "categories": {},
        "party_categories": {},
    }


_MAX_UPLOAD_BYTES = 100 * 1024 * 1024
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _json_error(status: int, message: str, **extra) -> HTTPResponse:
    payload = {"error": message, **extra}
    return HTTPResponse(
        status=status,
        body=json.dumps(payload, ensure_ascii=False),
        content_type="application/json; charset=utf-8",
    )


def _json_body() -> dict:
    """Safely parse request body as a JSON object dict; raises ValueError on invalid/non-dict JSON."""
    try:
        data = request.json
    except Exception as exc:
        raise ValueError("Invalid JSON request body") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("JSON request body must be an object")
    return data


_STATEMENT_EXTS = (".pdf", ".csv", ".xlsx", ".xlsm")


@dataclass
class _ClientSnapshot:
    """In-memory snapshot of a loaded client workspace for fast LRU switching."""

    client_id: str
    profile: dict
    state: dict
    state_file: Path | None
    uploads_dir: Path | None
    vault: PasswordVault | None
    store: WorkspaceStore | None
    statements: list[ParsedStatement]
    load_errors: list[str]
    locked_files: list[str]
    base_cleaned_cache: list[CleanedTransaction] | None
    cleaned_cache: list[CleanedTransaction] | None
    cleaned_all_cache: list[CleanedTransaction] | None
    effective_reconciliations: dict[str, ReconciliationReport]
    overlap_report: dict
    suggestions_cache: list[dict] | None
    filter_options_cache: dict | None
    folder_sig: tuple[tuple[str, int, int], ...]
    vault_sig: tuple[int, int]


def _compute_folder_sig(profile: dict, uploads_dir: Path | None) -> tuple[tuple[str, int, int], ...]:
    """Return sorted (filename, size, mtime_ns) tuples across linked folders and uploads."""
    entries: list[tuple[str, int, int]] = []
    seen_paths: set[Path] = set()
    folders: list[Path] = [Path(f) for f in (profile.get("linked_folders") or []) if f]
    if uploads_dir is not None:
        folders.append(uploads_dir)
    for folder in folders:
        if not folder.exists():
            continue
        try:
            for p in sorted(folder.iterdir()):
                if not p.is_file():
                    continue
                if p.suffix.lower() not in _STATEMENT_EXTS:
                    continue
                if p.name.startswith("~$") or p.name.startswith("_inspect_") or p.name.startswith("_tmp_"):
                    continue
                rp = p.resolve()
                if rp in seen_paths:
                    continue
                seen_paths.add(rp)
                st = p.stat()
                entries.append((p.name, st.st_size, st.st_mtime_ns))
        except OSError:
            continue
    return tuple(sorted(entries))


def _compute_vault_sig(vault: PasswordVault | None) -> tuple[int, int]:
    """Return lightweight (size, mtime_ns) fingerprint for a client's encrypted vault file."""
    if vault is None or not vault.vault_path.exists():
        return (0, 0)
    try:
        st = vault.vault_path.stat()
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return (0, 0)


class ActiveWorkspace:
    """Thread-safe active client workspace backed by ClientManager, WorkspaceStore (SQLite), and PasswordVault."""

    def __init__(
        self,
        client_manager: ClientManager,
        defer_load: bool = False,
        max_cached_clients: int = 2,
        require_client_pick: bool = False,
    ) -> None:
        self.cm = client_manager
        self.lock = threading.Lock()
        self._progress_lock = threading.Lock()
        self._import_jobs: dict[str, dict] = {}
        self.max_cached_clients = max(1, int(max_cached_clients))
        self._client_lru: OrderedDict[str, _ClientSnapshot] = OrderedDict()
        self.require_client_pick = bool(require_client_pick)
        self._pending_client_pick: bool = bool(require_client_pick and len(self.cm.list_clients()) >= 2)
        self.client_id: str = ""
        self.profile: dict = {}
        self.state: dict = _empty_state_dict()
        self.state_file: Path | None = None
        self.uploads_dir: Path | None = None
        self.vault: PasswordVault | None = None
        self.store: WorkspaceStore | None = None
        self.statements: list[ParsedStatement] = []
        self.load_errors: list[str] = []
        self.locked_files: list[str] = []
        self._base_cleaned_cache: list[CleanedTransaction] | None = None
        self._cleaned_cache: list[CleanedTransaction] | None = None
        self._cleaned_all_cache: list[CleanedTransaction] | None = None
        self._effective_reconciliations: dict[str, ReconciliationReport] = {}
        self._overlap_report: dict = {}
        self._suggestions_cache: list[dict] | None = None
        self._filter_options_cache: dict | None = None
        self._last_contra_matched_pairs: int = 0
        self._loaded: bool = False
        if self._pending_client_pick:
            self._loaded = True
        elif not defer_load:
            self.load_active_client()
            self._loaded = True

    def ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self.lock:
            if not self._loaded:
                if self.require_client_pick and len(self.cm.list_clients()) >= 2:
                    self._pending_client_pick = True
                    self._loaded = True
                    return
                self.load_active_client()
                self._loaded = True

    def set_import_progress(
        self,
        job_id: str,
        stage: str,
        detail: str,
        percent: int,
        file_name: str = "",
        done: bool = False,
        error: str = "",
    ) -> None:
        if not job_id:
            return
        with self._progress_lock:
            self._import_jobs[job_id] = {
                "job_id": job_id,
                "file_name": file_name,
                "stage": stage,
                "detail": detail,
                "percent": max(0, min(100, int(percent))),
                "done": done,
                "error": error,
            }
            if len(self._import_jobs) > 40:
                oldest = list(self._import_jobs.keys())[:-20]
                for k in oldest:
                    self._import_jobs.pop(k, None)

    def get_import_progress(self, job_id: str) -> dict | None:
        with self._progress_lock:
            item = self._import_jobs.get(job_id)
            return dict(item) if item is not None else None

    def invalidate_cache(self, full: bool = True) -> None:
        if full:
            self._base_cleaned_cache = None
            self._effective_reconciliations = {}
            self._overlap_report = {}
            self._filter_options_cache = None
        self._cleaned_cache = None
        self._cleaned_all_cache = None
        self._suggestions_cache = None

    def _save_current_snapshot(self) -> None:
        """Persist the active client's in-memory caches in the 2-client LRU."""
        if not self.client_id or self._pending_client_pick:
            return
        snap = _ClientSnapshot(
            client_id=self.client_id,
            profile=dict(self.profile),
            state=self.state,
            state_file=self.state_file,
            uploads_dir=self.uploads_dir,
            vault=self.vault,
            store=self.store,
            statements=self.statements,
            load_errors=list(self.load_errors),
            locked_files=list(self.locked_files),
            base_cleaned_cache=self._base_cleaned_cache,
            cleaned_cache=self._cleaned_cache,
            cleaned_all_cache=self._cleaned_all_cache,
            effective_reconciliations=self._effective_reconciliations,
            overlap_report=self._overlap_report,
            suggestions_cache=self._suggestions_cache,
            filter_options_cache=self._filter_options_cache,
            folder_sig=_compute_folder_sig(self.profile, self.uploads_dir),
            vault_sig=_compute_vault_sig(self.vault),
        )
        self._client_lru[self.client_id] = snap
        self._client_lru.move_to_end(self.client_id)
        while len(self._client_lru) > self.max_cached_clients:
            self._client_lru.popitem(last=False)

    def evict_client_cache(self, client_id: str | None = None) -> None:
        if client_id is None:
            self._client_lru.clear()
        else:
            self._client_lru.pop(client_id, None)

    def _clear_skipped_parse_entries(self, source_file: str | None = None, kinds: tuple[str, ...] = ()) -> None:
        if self.store is None:
            return
        raw = self.store.get_setting("skipped_parse_cache", "")
        if not raw:
            return
        try:
            data = json.loads(raw)
        except Exception:
            data = {}
        if not isinstance(data, dict) or not data:
            return
        changed = False
        if source_file is not None:
            if source_file in data:
                data.pop(source_file, None)
                changed = True
        elif kinds:
            for k in [fn for fn, entry in data.items() if isinstance(entry, dict) and entry.get("kind") in kinds]:
                data.pop(k, None)
                changed = True
        else:
            data = {}
            changed = True
        if changed:
            self.store.set_setting("skipped_parse_cache", json.dumps(data, ensure_ascii=False))

    def load_active_client(self, force_reload: bool = False) -> None:
        self._save_current_snapshot()
        cid = self.cm.get_active_client_id()
        if force_reload and cid:
            self._client_lru.pop(cid, None)
        self._pending_client_pick = False
        if not cid:
            self.client_id = ""
            self.invalidate_cache(full=True)
            self.load_errors = []
            self.locked_files = []
            self.profile = {}
            self.state = _empty_state_dict()
            self.state_file = None
            self.uploads_dir = None
            self.vault = None
            self.store = None
            self.statements = []
            self._loaded = True
            return

        if not force_reload and cid in self._client_lru:
            snap = self._client_lru[cid]
            cur_profile = self.cm.get_profile(cid)
            cur_folder_sig = _compute_folder_sig(cur_profile, snap.uploads_dir)
            cur_vault_sig = _compute_vault_sig(snap.vault)
            if (
                cur_profile == snap.profile
                and cur_folder_sig == snap.folder_sig
                and cur_vault_sig == snap.vault_sig
            ):
                self.client_id = snap.client_id
                self.profile = snap.profile
                self.state = snap.state
                self.state_file = snap.state_file
                self.uploads_dir = snap.uploads_dir
                self.vault = snap.vault
                self.store = snap.store
                self.statements = snap.statements
                self.load_errors = list(snap.load_errors)
                self.locked_files = list(snap.locked_files)
                self._base_cleaned_cache = snap.base_cleaned_cache
                self._cleaned_cache = snap.cleaned_cache
                self._cleaned_all_cache = snap.cleaned_all_cache
                self._effective_reconciliations = snap.effective_reconciliations
                self._overlap_report = snap.overlap_report
                self._suggestions_cache = snap.suggestions_cache
                self._filter_options_cache = snap.filter_options_cache
                self._client_lru.move_to_end(cid)
                self._loaded = True
                return
            self._client_lru.pop(cid, None)

        self.client_id = cid
        self.invalidate_cache(full=True)
        self.load_errors = []
        self.locked_files = []
        _, uploads_dir, state_path, vault_path = self.cm.get_client_paths(cid)
        self.profile = self.cm.get_profile(cid)
        self.uploads_dir = uploads_dir
        self.state_file = state_path
        self.vault = PasswordVault(vault_path)
        self.store = WorkspaceStore(self.cm.get_client_db_path(cid))
        self.store.migrate_from_json_if_needed(state_path)
        default_hb = self.profile.get("default_home_branch") or "SHILLONG"
        self.state = self.store.load_workspace_state(default_home_branch=default_hb)
        self.reload_statements()
        self._save_current_snapshot()
        self._loaded = True

    def reload_statements(self) -> None:
        if not self.client_id or self.uploads_dir is None:
            self.statements = []
            self.invalidate_cache(full=True)
            return

        statements: list[ParsedStatement] = []
        errors: list[str] = []
        locked: list[str] = []
        seen_paths: set[Path] = set()
        seen_names: set[str] = set()
        vault_passwords = self.vault.get_passwords() if self.vault else []
        vault_sig_str = f"{_compute_vault_sig(self.vault)}"
        parser_ver = get_version()
        default_home = self.state.get("home_branch") or self.profile.get("default_home_branch") or "SHILLONG"
        used_ocr = False
        parsed_any_fresh = False
        fresh_parsed_files: list[str] = []
        legacy_unfrozen_files: set[str] = set()
        file_fingerprints: list[tuple[str, int, int, str]] = []

        skipped_cache: dict[str, dict] = {}
        if self.store is not None:
            raw_skip = self.store.get_setting("skipped_parse_cache", "")
            if raw_skip:
                try:
                    loaded_skip = json.loads(raw_skip)
                    if isinstance(loaded_skip, dict):
                        skipped_cache = loaded_skip
                except Exception:
                    skipped_cache = {}
        orig_skipped_snapshot = json.dumps(skipped_cache, sort_keys=True, ensure_ascii=False)

        def _ingest_folder(folder: Path, readonly: bool) -> None:
            nonlocal used_ocr, parsed_any_fresh
            if not folder.exists():
                return
            for p in sorted(folder.iterdir()):
                if not p.is_file():
                    continue
                if p.suffix.lower() not in _STATEMENT_EXTS:
                    continue
                if p.name.startswith("~$") or p.name.startswith("_inspect_") or p.name.startswith("_tmp_"):
                    continue
                rp = p.resolve()
                if rp in seen_paths:
                    continue
                if p.name in seen_names:
                    errors.append(f"{p.name}: Skipped duplicate filename in '{folder}' (already loaded from another folder)")
                    continue
                seen_paths.add(rp)
                seen_names.add(p.name)
                try:
                    tmap = (self.state.get("tabular_mappings") or {}).get(p.name)
                    mhash = _mapping_hash(tmap)
                    st = p.stat()
                    skip_entry = skipped_cache.get(p.name) if isinstance(skipped_cache.get(p.name), dict) else None
                    base_match = (
                        skip_entry is not None
                        and skip_entry.get("size") == st.st_size
                        and skip_entry.get("mtime_ns") == st.st_mtime_ns
                        and skip_entry.get("mapping_hash") == mhash
                        and bool(skip_entry.get("readonly")) == bool(readonly)
                    )
                    if base_match:
                        kind = skip_entry.get("kind")
                        if kind == "locked" and skip_entry.get("vault_sig") == vault_sig_str:
                            locked.append(p.name)
                            errors.append(str(skip_entry.get("error") or f"{p.name}: Password protected — unlock in Rules & Import"))
                            continue
                        if kind == "error" and skip_entry.get("parser_ver") == parser_ver:
                            errors.append(str(skip_entry.get("error") or f"{p.name}: Parse failed"))
                            continue

                    if self.store is not None:
                        cached = self.store.get_statement_if_fresh(
                            p.name, st.st_size, st.st_mtime_ns, mhash, readonly
                        )
                        is_stale_generic_icici = (
                            cached is not None
                            and cached.metadata.parser_used in ("generic_pdf", "generic_pdf_ocr")
                            and "icici" in (cached.metadata.bank_name or "").lower()
                        )
                        already_checked_generic_icici = (
                            base_match
                            and skip_entry.get("kind") == "generic_icici"
                            and skip_entry.get("parser_ver") == parser_ver
                        )
                        already_empty = (
                            base_match
                            and skip_entry.get("kind") == "empty"
                            and skip_entry.get("parser_ver") == parser_ver
                        )
                        if cached is not None and (
                            (cached.reconciliation.txn_count > 0 and (not is_stale_generic_icici or already_checked_generic_icici))
                            or (cached.reconciliation.txn_count == 0 and already_empty)
                        ):
                            if any(not r.assigned_category or not r.assigned_party for r in cached.transactions):
                                legacy_unfrozen_files.add(cached.metadata.source_file)
                            statements.append(cached)
                            file_fingerprints.append((p.name, st.st_size, st.st_mtime_ns, mhash))
                            continue

                    parsed, _ = parse_any_statement(
                        p,
                        vault_passwords=vault_passwords,
                        ocr_cache_dir=self.cm.ocr_cache_dir,
                        tabular_mapping=tmap,
                        default_home_branch=default_home,
                        is_readonly=readonly,
                    )
                    parsed_any_fresh = True
                    if parsed.metadata.is_ocr:
                        used_ocr = True
                    self._freeze_statement_initial_assignments(parsed)
                    if self.store is not None:
                        self.store.upsert_statement(
                            parsed, file_sha256(p), st.st_size, st.st_mtime_ns, mhash, auto_merged_at=""
                        )
                    if parsed.reconciliation.txn_count > 0:
                        fresh_parsed_files.append(parsed.metadata.source_file)
                    if parsed.reconciliation.txn_count == 0:
                        skipped_cache[p.name] = {
                            "size": st.st_size,
                            "mtime_ns": st.st_mtime_ns,
                            "mapping_hash": mhash,
                            "readonly": bool(readonly),
                            "vault_sig": vault_sig_str,
                            "kind": "empty",
                            "error": "",
                            "parser_ver": parser_ver,
                        }
                    elif (
                        parsed.metadata.parser_used in ("generic_pdf", "generic_pdf_ocr")
                        and "icici" in (parsed.metadata.bank_name or "").lower()
                    ):
                        skipped_cache[p.name] = {
                            "size": st.st_size,
                            "mtime_ns": st.st_mtime_ns,
                            "mapping_hash": mhash,
                            "readonly": bool(readonly),
                            "vault_sig": vault_sig_str,
                            "kind": "generic_icici",
                            "error": "",
                            "parser_ver": parser_ver,
                        }
                    else:
                        skipped_cache.pop(p.name, None)
                    statements.append(parsed)
                    file_fingerprints.append((p.name, st.st_size, st.st_mtime_ns, mhash))
                except PasswordRequiredError:
                    msg = f"{p.name}: Password protected — unlock in Rules & Import"
                    locked.append(p.name)
                    errors.append(msg)
                    try:
                        st_err = p.stat()
                        skipped_cache[p.name] = {
                            "size": st_err.st_size,
                            "mtime_ns": st_err.st_mtime_ns,
                            "mapping_hash": _mapping_hash((self.state.get("tabular_mappings") or {}).get(p.name)),
                            "readonly": bool(readonly),
                            "vault_sig": vault_sig_str,
                            "kind": "locked",
                            "error": msg,
                            "parser_ver": parser_ver,
                        }
                    except OSError:
                        pass
                except Exception as exc:
                    msg = f"{p.name}: {exc}"
                    errors.append(msg)
                    try:
                        st_err = p.stat()
                        skipped_cache[p.name] = {
                            "size": st_err.st_size,
                            "mtime_ns": st_err.st_mtime_ns,
                            "mapping_hash": _mapping_hash((self.state.get("tabular_mappings") or {}).get(p.name)),
                            "readonly": bool(readonly),
                            "vault_sig": vault_sig_str,
                            "kind": "error",
                            "error": msg,
                            "parser_ver": parser_ver,
                        }
                    except OSError:
                        pass

        for fld in (self.profile.get("linked_folders") or []):
            _ingest_folder(Path(fld), readonly=True)
        _ingest_folder(self.uploads_dir, readonly=False)

        for stale_name in [k for k in list(skipped_cache.keys()) if k not in seen_names]:
            skipped_cache.pop(stale_name, None)

        if self.store is not None:
            new_skipped_snapshot = json.dumps(skipped_cache, sort_keys=True, ensure_ascii=False)
            if new_skipped_snapshot != orig_skipped_snapshot:
                self.store.set_setting("skipped_parse_cache", new_skipped_snapshot)
            self.store.prune_missing(seen_names)
            for manual_st in self.store.load_manual_statements():
                if manual_st.metadata.source_file not in seen_names:
                    if any(not r.assigned_category or not r.assigned_party for r in manual_st.transactions):
                        legacy_unfrozen_files.add(manual_st.metadata.source_file)
                    statements.append(manual_st)
                    file_fingerprints.append((manual_st.metadata.source_file, 0, 0, "MANUAL"))
        if used_ocr:
            release_ocr_engine()

        self.statements = statements
        self.load_errors = errors
        self.locked_files = locked
        self.invalidate_cache(full=True)

        # One-time safe migration freeze for any existing v4 statements (zero shifts on upgrade)
        if legacy_unfrozen_files:
            self._migrate_legacy_unfrozen_statements(legacy_unfrozen_files)

        # Strict boundary: auto-merge & contra promotion run ONLY for freshly parsed statements
        for src in fresh_parsed_files:
            if self.store is not None and self.store.get_statement_auto_merged_at(src):
                continue
            self.run_auto_merge_for_new_statement(src)
            self.promote_contra_for_new_statement(src)

        self._save_current_snapshot()

    def _get_holder_aliases(self) -> list[str]:
        holder_aliases = [str(a).strip().upper() for a in (self.profile.get("holder_aliases") or []) if str(a).strip()]
        for st in self.statements:
            ah = (st.metadata.account_holder or "").strip().upper()
            if ah and ah not in holder_aliases:
                holder_aliases.append(ah)
        return holder_aliases

    def _freeze_statement_initial_assignments(self, parsed: ParsedStatement) -> None:
        """Assign each row of a newly imported statement its single built-in parser category & raw party."""
        if not parsed.transactions:
            return
        default_home = (self.state.get("home_branch") or self.profile.get("default_home_branch") or "SHILLONG").upper()
        acct_homes = self.profile.get("account_home_branches") or {}
        eff_meta = self._effective_metadata(parsed)
        st_home = acct_homes.get(eff_meta.account_no) or eff_meta.home_branch or default_home
        holder_aliases = list(self.profile.get("holder_aliases") or [])
        if parsed.metadata.account_holder and parsed.metadata.account_holder.upper() not in holder_aliases:
            holder_aliases.append(parsed.metadata.account_holder.upper())
        known_accounts = {s.metadata.account_no for s in self.statements if s.metadata.account_no}
        if parsed.metadata.account_no:
            known_accounts.add(parsed.metadata.account_no)

        mode_cfg = (self.state.get("statement_modes") or {}).get(parsed.metadata.source_file) or {}
        swap_dr_cr = bool(mode_cfg.get("swap_dr_cr", False))

        stmt_cleaned: list[CleanedTransaction] = []
        raw_by_id: dict[str, RawTransaction] = {}
        for raw in sorted(parsed.transactions, key=lambda r: (r.page_no, r.row_idx)):
            raw_in = raw
            if swap_dr_cr or eff_meta.account_type != raw.account_type:
                raw_in = replace(
                    raw,
                    withdrawal=raw.deposit if swap_dr_cr else raw.withdrawal,
                    deposit=raw.withdrawal if swap_dr_cr else raw.deposit,
                    account_type=eff_meta.account_type,
                    account_label=eff_meta.account_label,
                )
            cleaned = classify_transaction(
                raw_in,
                home_branch=st_home,
                account_holder=holder_aliases,
                known_accounts=known_accounts,
            )
            stmt_cleaned.append(cleaned)
            raw_by_id[raw.txn_id] = raw

        annotate_cts_pairs(stmt_cleaned, mutate_entity_group=True)
        for c in stmt_cleaned:
            raw = raw_by_id.get(c.txn_id)
            if raw is not None:
                raw.assigned_category = str(c.entity_group or "THIRD_PARTY").strip().upper()
                raw.assigned_party = str(c.raw_party or "").strip().upper()
                raw.category_locked = False
                raw.party_locked = False

    def _migrate_legacy_unfrozen_statements(self, target_files: set[str]) -> None:
        """One-time snapshot of existing v4 effective (category, party) into SQLite so zero existing data shifts."""
        if not target_files:
            return
        default_home = (self.state.get("home_branch") or self.profile.get("default_home_branch") or "SHILLONG").upper()
        acct_homes = self.profile.get("account_home_branches") or {}
        holder_aliases = self._get_holder_aliases()
        known_accounts = {s.metadata.account_no for s in self.statements if s.metadata.account_no}
        txn_overrides = self.state.get("txn_overrides") or {}
        party_categories = self.state.get("party_categories") or {}
        stmt_modes = self.state.get("statement_modes") or {}

        all_cleaned: list[CleanedTransaction] = []
        raw_by_id: dict[str, RawTransaction] = {}
        for st in self.statements:
            eff_meta = self._effective_metadata(st)
            mode_cfg = stmt_modes.get(st.metadata.source_file) or {}
            swap_dr_cr = bool(mode_cfg.get("swap_dr_cr", False))
            st_home = acct_homes.get(eff_meta.account_no) or eff_meta.home_branch or default_home
            stmt_rows: list[CleanedTransaction] = []
            for raw in sorted(st.transactions, key=lambda r: (r.page_no, r.row_idx)):
                raw_by_id[raw.txn_id] = raw
                ov = txn_overrides.get(raw.txn_id)
                eff_part = str(ov.get("particulars") or "").strip() if ov else ""
                raw_in = raw
                if swap_dr_cr or eff_meta.account_type != raw.account_type:
                    raw_in = replace(
                        raw,
                        withdrawal=raw.deposit if swap_dr_cr else raw.withdrawal,
                        deposit=raw.withdrawal if swap_dr_cr else raw.deposit,
                        account_type=eff_meta.account_type,
                        account_label=eff_meta.account_label,
                    )
                if eff_part and eff_part != raw.particulars:
                    cleaned = classify_transaction(
                        replace(raw_in, particulars=eff_part),
                        home_branch=st_home,
                        account_holder=holder_aliases,
                        known_accounts=known_accounts,
                    )
                else:
                    cleaned = classify_transaction(
                        raw_in,
                        home_branch=st_home,
                        account_holder=holder_aliases,
                        known_accounts=known_accounts,
                    )
                cleaned.is_frozen = False
                stmt_rows.append(cleaned)
            annotate_cts_pairs(stmt_rows, mutate_entity_group=True)
            all_cleaned.extend(stmt_rows)

        detect_contra_pairs(all_cleaned, mutate_entity_group=True, max_days=1, holder_aliases=holder_aliases)
        apply_workspace_rules(all_cleaned, self.state, account_home_branches=acct_homes)

        freeze_rows: list[tuple[str, str, int, int, str]] = []
        for c in all_cleaned:
            if c.source_file not in target_files:
                continue
            raw = raw_by_id.get(c.txn_id)
            if raw is None:
                continue
            if raw.assigned_category and raw.assigned_party:
                continue
            cat = str(c.entity_group or "THIRD_PARTY").strip().upper()
            party = str(c.party_name or c.raw_party or "").strip().upper()
            ov = txn_overrides.get(c.txn_id) or {}
            c_lock = 1 if (ov.get("entity_group") or party in party_categories) else 0
            p_lock = 1 if ov.get("party_name") else 0
            raw.assigned_category = cat
            raw.assigned_party = party
            raw.category_locked = bool(c_lock)
            raw.party_locked = bool(p_lock)
            freeze_rows.append((cat, party, c_lock, p_lock, c.txn_id))

        if self.store is not None:
            if freeze_rows:
                self.store.freeze_raw_transaction_assignments(freeze_rows)
            for fn in target_files:
                if not self.store.get_statement_auto_merged_at(fn):
                    self.store.mark_statement_auto_merged(fn, "MIGRATED")
        self.invalidate_cache(full=True)

    def upsert_loaded_statement(self, parsed: ParsedStatement, file_sha: str, mapping_hash: str) -> int:
        src = parsed.metadata.source_file
        self._freeze_statement_initial_assignments(parsed)
        if self.store is not None:
            p = Path(parsed.metadata.file_path)
            if p.exists():
                st = p.stat()
                self.store.upsert_statement(parsed, file_sha, st.st_size, st.st_mtime_ns, mapping_hash, auto_merged_at="")
        self.statements = [s for s in self.statements if s.metadata.source_file != src] + [parsed]
        self.locked_files = [fn for fn in self.locked_files if fn != src]
        self.load_errors = [err for err in self.load_errors if not err.startswith(f"{src}: ")]
        self._clear_skipped_parse_entries(source_file=src)
        self.invalidate_cache(full=True)
        merged = self.run_auto_merge_for_new_statement(src)
        contra_pairs = self.promote_contra_for_new_statement(src)
        self._last_contra_matched_pairs = contra_pairs
        self._save_current_snapshot()
        return merged

    def _effective_metadata(self, st: ParsedStatement):
        modes = self.state.get("statement_modes") or {}
        cfg = modes.get(st.metadata.source_file) or {}
        acct_ov = str(cfg.get("account_type") or "").strip().upper()
        if acct_ov and acct_ov != st.metadata.account_type:
            lbl = make_account_label(
                st.metadata.bank_name, acct_ov, st.metadata.account_no, st.metadata.source_file
            )
            return replace(st.metadata, account_type=acct_ov, account_label=lbl)
        return st.metadata

    def remove_loaded_statement(self, source_file: str) -> None:
        if self.store is not None:
            self.store.delete_statement(source_file)
        (self.state.get("tabular_mappings") or {}).pop(source_file, None)
        (self.state.get("statement_opening_overrides") or {}).pop(source_file, None)
        stmt_modes = self.state.get("statement_modes") or {}
        if source_file in stmt_modes:
            stmt_modes.pop(source_file, None)
            if self.store is not None:
                self.store.set_setting("statement_modes", json.dumps(stmt_modes, ensure_ascii=False))
        self.state["excluded_files"] = [x for x in (self.state.get("excluded_files") or []) if x != source_file]
        self.state["manual_transactions"] = [
            m for m in (self.state.get("manual_transactions") or []) if m.get("source_file") != source_file
        ]
        self.statements = [s for s in self.statements if s.metadata.source_file != source_file]
        self.locked_files = [fn for fn in self.locked_files if fn != source_file]
        self.load_errors = [err for err in self.load_errors if not err.startswith(f"{source_file}: ")]
        self._clear_skipped_parse_entries(source_file=source_file)
        # Remove orphaned overrides from in-memory state as well
        kept_ids = {t.txn_id for st in self.statements for t in st.transactions}
        kept_ids.update(m["txn_id"] for m in (self.state.get("manual_transactions") or []) if m.get("txn_id"))
        ovs = self.state.get("txn_overrides") or {}
        for tid in list(ovs.keys()):
            if tid not in kept_ids:
                ovs.pop(tid, None)
        self.invalidate_cache(full=True)
        self._save_current_snapshot()

    def get_included_statements(self) -> list[ParsedStatement]:
        excluded = set(self.state.get("excluded_files") or [])
        return [st for st in self.statements if st.metadata.source_file not in excluded]

    def get_effective_statements(self) -> list[ParsedStatement]:
        """Return included ParsedStatements with dynamic post-edit ReconciliationReports attached."""
        self._ensure_base_cleaned()
        out: list[ParsedStatement] = []
        for st in self.get_included_statements():
            eff_rep = self._effective_reconciliations.get(st.metadata.source_file, st.reconciliation)
            eff_meta = self._effective_metadata(st)
            out.append(ParsedStatement(metadata=eff_meta, transactions=st.transactions, reconciliation=eff_rep))
        return out

    def _ensure_base_cleaned(self) -> list[CleanedTransaction]:
        if self._base_cleaned_cache is not None:
            return self._base_cleaned_cache

        all_stmts = self.statements
        included_stmts = self.get_included_statements()
        if not all_stmts:
            self._base_cleaned_cache = []
            self._effective_reconciliations = {}
            self._overlap_report = {}
            return self._base_cleaned_cache

        default_home = (self.state.get("home_branch") or self.profile.get("default_home_branch") or "SHILLONG").upper()
        acct_homes = self.profile.get("account_home_branches") or {}
        holder_aliases = list(self.profile.get("holder_aliases") or [])
        for st in included_stmts:
            if st.metadata.account_holder and st.metadata.account_holder.upper() not in holder_aliases:
                holder_aliases.append(st.metadata.account_holder.upper())
        known_accounts = {st.metadata.account_no for st in included_stmts if st.metadata.account_no}
        included_names = {st.metadata.source_file for st in included_stmts}

        eff_recs: dict[str, ReconciliationReport] = {}
        rows_by_file: dict[str, list[CleanedTransaction]] = {}
        cleaned_included: list[CleanedTransaction] = []
        txn_overrides = self.state.get("txn_overrides") or {}
        stmt_modes = self.state.get("statement_modes") or {}
        manual_by_file: dict[str, list[dict]] = {}
        for m_entry in (self.state.get("manual_transactions") or []):
            sf = str(m_entry.get("source_file") or "")
            if sf:
                manual_by_file.setdefault(sf, []).append(m_entry)

        for st in all_stmts:
            eff_meta = self._effective_metadata(st)
            mode_cfg = stmt_modes.get(st.metadata.source_file) or {}
            swap_dr_cr = bool(mode_cfg.get("swap_dr_cr", False))
            st_home = acct_homes.get(eff_meta.account_no) or eff_meta.home_branch or default_home
            stmt_rows: list[CleanedTransaction] = []
            for raw in sorted(st.transactions, key=lambda r: (r.page_no, r.row_idx)):
                ov = txn_overrides.get(raw.txn_id)
                eff_part = str(ov.get("particulars") or "").strip() if ov else ""
                raw_in = raw
                if swap_dr_cr or eff_meta.account_type != raw.account_type:
                    raw_in = replace(
                        raw,
                        withdrawal=raw.deposit if swap_dr_cr else raw.withdrawal,
                        deposit=raw.withdrawal if swap_dr_cr else raw.deposit,
                        account_type=eff_meta.account_type,
                        account_label=eff_meta.account_label,
                    )
                particulars_overridden = bool(eff_part and eff_part != raw.particulars)
                if particulars_overridden:
                    cleaned = classify_transaction(
                        replace(raw_in, particulars=eff_part),
                        home_branch=st_home,
                        account_holder=holder_aliases,
                        known_accounts=known_accounts,
                    )
                    cleaned.original_particulars = raw.particulars
                    cleaned.is_manually_edited = True
                else:
                    cleaned = classify_transaction(
                        raw_in,
                        home_branch=st_home,
                        account_holder=holder_aliases,
                        known_accounts=known_accounts,
                    )
                if raw.assigned_category:
                    use_frozen_cat = (not particulars_overridden) or bool(raw.category_locked) or bool(ov and ov.get("entity_group"))
                    use_frozen_party = (not particulars_overridden) or bool(raw.party_locked) or bool(ov and ov.get("party_name"))
                    if use_frozen_cat:
                        cleaned.entity_group = str(raw.assigned_category).strip().upper()
                    if use_frozen_party:
                        cleaned.party_name = str(raw.assigned_party or cleaned.raw_party).strip().upper()
                    cleaned.is_frozen = True
                    cleaned.category_locked = bool(raw.category_locked)
                    cleaned.party_locked = bool(raw.party_locked)
                    if cleaned.entity_group == "CASH_HOME_BRANCH":
                        cleaned.cash_scope = "HOME_BRANCH"
                    elif cleaned.entity_group == "CASH_OTHER_BRANCH":
                        cleaned.cash_scope = "OTHER_BRANCH"
                stmt_rows.append(cleaned)

            for m_entry in manual_by_file.get(st.metadata.source_file, []):
                try:
                    m_date = datetime.strptime(str(m_entry["date"]), "%Y-%m-%d").date()
                except Exception:
                    continue
                m_w = _parse_money_input(m_entry.get("withdrawal")) or Decimal("0.00")
                m_d = _parse_money_input(m_entry.get("deposit")) or Decimal("0.00")
                m_bal = _parse_money_input(m_entry.get("balance"))
                m_part = str(m_entry.get("particulars") or "").strip()
                m_tid = str(m_entry.get("txn_id") or "")
                if not m_part or not m_tid:
                    continue

                ins_after = str(m_entry.get("insert_after_txn_id") or "").strip()
                if ins_after == "__START__":
                    ins_idx = 0
                    m_page = stmt_rows[0].page_no if stmt_rows else 1
                elif ins_after == "__END__":
                    ins_idx = len(stmt_rows)
                    m_page = stmt_rows[-1].page_no if stmt_rows else 1
                elif ins_after:
                    match_pos = next((idx for idx, r in enumerate(stmt_rows) if r.txn_id == ins_after), None)
                    if match_pos is not None:
                        ins_idx = match_pos + 1
                        m_page = stmt_rows[match_pos].page_no
                    else:
                        last_le = max((idx for idx, r in enumerate(stmt_rows) if r.date <= m_date), default=-1)
                        ins_idx = last_le + 1
                        m_page = stmt_rows[last_le].page_no if last_le >= 0 else (stmt_rows[0].page_no if stmt_rows else 1)
                else:
                    last_le = max((idx for idx, r in enumerate(stmt_rows) if r.date <= m_date), default=-1)
                    ins_idx = last_le + 1
                    m_page = stmt_rows[last_le].page_no if last_le >= 0 else (stmt_rows[0].page_no if stmt_rows else 1)

                m_raw = RawTransaction(
                    txn_id=m_tid,
                    date=m_date,
                    particulars=m_part,
                    chq_no=str(m_entry.get("chq_no") or "").strip(),
                    withdrawal=m_w,
                    deposit=m_d,
                    balance=m_bal,
                    balance_type=str(m_entry.get("balance_type") or "Cr"),
                    page_no=m_page,
                    row_idx=0,
                    source_file=st.metadata.source_file,
                    bank_name=st.metadata.bank_name,
                    account_no=st.metadata.account_no,
                    account_type=eff_meta.account_type,
                    account_label=eff_meta.account_label,
                )
                ov_m = txn_overrides.get(m_tid)
                eff_m_part = str(ov_m.get("particulars") or "").strip() if ov_m else ""
                m_cleaned = classify_transaction(
                    replace(m_raw, particulars=eff_m_part) if (eff_m_part and eff_m_part != m_part) else m_raw,
                    home_branch=st_home,
                    account_holder=holder_aliases,
                    known_accounts=known_accounts,
                )
                m_cleaned.original_particulars = m_part
                m_cleaned.is_manual_row = True
                m_cleaned.is_manually_edited = True
                m_cleaned.is_frozen = True
                if m_entry.get("party_name"):
                    m_cleaned.raw_party = str(m_entry["party_name"]).strip().upper()
                    m_cleaned.party_name = m_cleaned.raw_party
                    m_cleaned.party_locked = True
                if m_entry.get("entity_group"):
                    m_cleaned.entity_group = str(m_entry["entity_group"]).strip().upper()
                    m_cleaned.category_locked = True
                if m_entry.get("remark"):
                    m_cleaned.remark = str(m_entry["remark"])
                stmt_rows.insert(ins_idx, m_cleaned)

            eff_rep = reconcile_statement_transactions(st, stmt_rows, self.state, preserve_order=True)
            eff_recs[st.metadata.source_file] = eff_rep
            if st.metadata.source_file in included_names:
                rows_by_file[st.metadata.source_file] = stmt_rows
                cleaned_included.extend(stmt_rows)

        dedup_enabled = bool(self.state.get("deduplicate_overlaps", True))
        self._overlap_report = analyze_overlaps_and_deduplicate(
            included_stmts, rows_by_file, eff_recs, deduplicate_enabled=dedup_enabled
        )

        active_only = [t for t in cleaned_included if not t.is_duplicate]
        annotate_cts_pairs(active_only, mutate_entity_group=False)
        cleaned_included.sort(key=lambda x: (x.date, x.source_file, x.stmt_seq, x.page_no, x.row_idx))
        self._effective_reconciliations = eff_recs
        self._base_cleaned_cache = cleaned_included
        return cleaned_included

    def get_cleaned_transactions(self, include_duplicates: bool = False) -> list[CleanedTransaction]:
        if include_duplicates and self._cleaned_all_cache is not None:
            return self._cleaned_all_cache
        if not include_duplicates and self._cleaned_cache is not None:
            return self._cleaned_cache

        base = self._ensure_base_cleaned()
        if not base:
            self._cleaned_all_cache = []
            self._cleaned_cache = []
            return self._cleaned_all_cache if include_duplicates else self._cleaned_cache

        acct_homes = self.profile.get("account_home_branches") or {}
        cloned = [replace(t) for t in base]
        apply_workspace_rules(cloned, self.state, account_home_branches=acct_homes)
        active_cloned = [t for t in cloned if not t.is_duplicate]
        detect_contra_pairs(
            active_cloned,
            mutate_entity_group=False,
            max_days=3,
            holder_aliases=self._get_holder_aliases(),
        )
        self._cleaned_all_cache = cloned
        self._cleaned_cache = active_cloned
        return self._cleaned_all_cache if include_duplicates else self._cleaned_cache

    def apply_alias_only_update(self, sources: list[str], canonical: str) -> None:
        """Fast O(N) in-place update on _cleaned_all_cache/_cleaned_cache + incremental O(N) suggestion refresh."""
        if self._cleaned_all_cache is None or self._cleaned_cache is None:
            self.get_cleaned_transactions()
        aliases = self.state.get("aliases") or {}
        overrides = self.state.get("txn_overrides") or {}
        manual_explicit_parties = {
            str(m["txn_id"]): str(m["party_name"]).strip().upper()
            for m in (self.state.get("manual_transactions") or [])
            if m.get("txn_id") and str(m.get("party_name") or "").strip()
        }
        src_set = {str(s).strip().upper() for s in sources if str(s).strip()}
        can_up = str(canonical or "").strip().upper()
        for t in self._cleaned_all_cache or ():
            if getattr(t, "is_frozen", False):
                if t.party_name in src_set and can_up:
                    t.party_name = can_up
                continue
            ov = overrides.get(t.txn_id)
            if ov and ov.get("party_name"):
                t.party_name = str(ov["party_name"]).strip().upper()
            elif t.is_manual_row and t.txn_id in manual_explicit_parties:
                t.party_name = manual_explicit_parties[t.txn_id]
            else:
                t.party_name = resolve_alias(t.raw_party, aliases)

        if self._suggestions_cache is not None:
            max_sc = 89 if bool(self.state.get("auto_merge_on_import", True)) else 100
            self._suggestions_cache = update_suggestions_after_merge(
                self._suggestions_cache,
                self._cleaned_cache or [],
                self.state,
                sources=sources,
                canonical=canonical,
                max_suggestions=100,
                min_score=84,
                max_score=max_sc,
            )

    def apply_explicit_merge_in_place(
        self,
        sources: list[str],
        canonical: str,
        target_ids: set[str],
        target_category: str | None = None,
    ) -> None:
        """Fast O(N) in-place update for explicit party merges across all cached transaction lists."""
        can_up = str(canonical or "").strip().upper()
        cat_up = str(target_category or "").strip().upper() if target_category else ""
        if not can_up or not target_ids:
            return
        for lst in (self._base_cleaned_cache, self._cleaned_all_cache, self._cleaned_cache):
            if not lst:
                continue
            for t in lst:
                if t.txn_id in target_ids:
                    t.party_name = can_up
                    t.party_locked = True
                    if cat_up:
                        t.entity_group = cat_up
                        t.category_locked = True
        if self._suggestions_cache is not None and self._cleaned_cache is not None:
            max_sc = 89 if bool(self.state.get("auto_merge_on_import", True)) else 100
            self._suggestions_cache = update_suggestions_after_merge(
                self._suggestions_cache,
                self._cleaned_cache,
                self.state,
                sources=sources,
                canonical=can_up,
                max_suggestions=100,
                min_score=84,
                max_score=max_sc,
            )

    def run_auto_merge_for_new_statement(self, source_file: str) -> int:
        """Apply saved manual aliases (Option A) and >=90% auto-merge STRICTLY ONCE on unlocked rows of a newly imported statement.

        Existing statements are read-only anchors and are NEVER modified. Categories are NEVER modified.
        """
        if not source_file:
            return 0
        if self.store is not None and self.store.get_statement_auto_merged_at(source_file):
            return 0

        auto_merge_enabled = bool(self.state.get("auto_merge_on_import", True))
        txns = self.get_cleaned_transactions()
        new_txns = [t for t in txns if t.source_file == source_file]
        existing_txns = [t for t in txns if t.source_file != source_file]
        if not new_txns:
            if self.store is not None:
                self.store.mark_statement_auto_merged(source_file, None if auto_merge_enabled else "SKIPPED")
            return 0

        alias_party_map = apply_saved_aliases_for_new_statement(new_txns, self.state)
        if alias_party_map:
            if self.store is not None:
                self.store.update_raw_txn_party_for_statement(source_file, alias_party_map)
            for st in self.statements:
                if st.metadata.source_file != source_file:
                    continue
                for raw in st.transactions:
                    if not raw.party_locked and raw.txn_id in alias_party_map:
                        raw.assigned_party = alias_party_map[raw.txn_id]
            for t in new_txns:
                if not getattr(t, "party_locked", False) and t.txn_id in alias_party_map:
                    t.party_name = alias_party_map[t.txn_id]

        if not auto_merge_enabled:
            if self.store is not None:
                self.store.mark_statement_auto_merged(source_file, "SKIPPED")
            if alias_party_map:
                self.invalidate_cache(full=True)
            return len(alias_party_map)

        txn_party_map, safe_aliases = auto_merge_for_new_statement(
            new_txns, existing_txns, self.state, min_score=90
        )

        if txn_party_map:
            if self.store is not None:
                self.store.update_raw_txn_party_for_statement(source_file, txn_party_map)
            for st in self.statements:
                if st.metadata.source_file != source_file:
                    continue
                for raw in st.transactions:
                    if not raw.party_locked and raw.txn_id in txn_party_map:
                        raw.assigned_party = txn_party_map[raw.txn_id]

        if safe_aliases:
            aliases = self.state.setdefault("aliases", {})
            for k, v in safe_aliases.items():
                if k and v and k != v:
                    aliases[k] = v
            if self.store is not None:
                self.store.upsert_aliases(safe_aliases)

        if self.store is not None:
            self.store.mark_statement_auto_merged(source_file)

        self.invalidate_cache(full=True)
        return len(safe_aliases) or len(txn_party_map) or len(alias_party_map)

    def promote_contra_for_new_statement(self, source_file: str) -> int:
        """Detect Contra self-transfer pairs involving a newly imported statement and promote unlocked legs."""
        if not source_file:
            return 0
        txns = self.get_cleaned_transactions()
        if not txns:
            return 0
        matches = find_contra_pairs(txns, max_days=3, holder_aliases=self._get_holder_aliases())
        new_matches = [
            (wd, cr, cid, pair_lbl)
            for wd, cr, cid, pair_lbl in matches
            if wd.source_file == source_file or cr.source_file == source_file
        ]
        if not new_matches:
            return 0

        raw_by_id = {r.txn_id: r for st in self.statements for r in st.transactions}
        ovs = self.state.get("txn_overrides") or {}
        promotions: list[tuple[str, str | None, str | None]] = []
        for wd, cr, _cid, pair_lbl in new_matches:
            pair_lbl_u = str(pair_lbl or "").strip().upper()
            for leg in (wd, cr):
                raw = raw_by_id.get(leg.txn_id)
                if raw is None:
                    continue
                ov = ovs.get(leg.txn_id) or {}
                cat_locked = bool(raw.category_locked or ov.get("entity_group"))
                party_locked = bool(raw.party_locked or ov.get("party_name"))
                new_cat = "SELF_OWN" if not cat_locked else None
                new_party = pair_lbl_u if not party_locked else None
                if new_cat or new_party:
                    if new_cat:
                        raw.assigned_category = new_cat
                    if new_party:
                        raw.assigned_party = new_party
                    promotions.append((leg.txn_id, new_cat, new_party))

        if promotions and self.store is not None:
            self.store.update_contra_promotions(promotions)
        self.invalidate_cache(full=True)
        return len(new_matches)

    def promote_all_existing_contra(self) -> dict:
        """Manually scan all loaded statements for Contra pairs and promote unlocked legs to SELF_OWN + unified label."""
        txns = self.get_cleaned_transactions()
        if not txns:
            return {"matched_pairs": 0, "updated_rows": 0, "skipped_locked_rows": 0}
        matches = find_contra_pairs(txns, max_days=3, holder_aliases=self._get_holder_aliases())
        if not matches:
            return {"matched_pairs": 0, "updated_rows": 0, "skipped_locked_rows": 0}

        raw_by_id = {r.txn_id: r for st in self.statements for r in st.transactions}
        ovs = self.state.get("txn_overrides") or {}
        promotions: list[tuple[str, str | None, str | None]] = []
        skipped_locked_rows = 0

        for wd, cr, _cid, pair_lbl in matches:
            pair_lbl_u = str(pair_lbl or "").strip().upper()
            for leg in (wd, cr):
                raw = raw_by_id.get(leg.txn_id)
                if raw is None:
                    continue
                ov = ovs.get(leg.txn_id) or {}
                cat_locked = bool(raw.category_locked or ov.get("entity_group"))
                party_locked = bool(raw.party_locked or ov.get("party_name"))
                needs_cat = str(raw.assigned_category or "").strip().upper() != "SELF_OWN"
                needs_party = str(raw.assigned_party or "").strip().upper() != pair_lbl_u
                new_cat = "SELF_OWN" if (needs_cat and not cat_locked) else None
                new_party = pair_lbl_u if (needs_party and not party_locked) else None
                if (needs_cat and cat_locked) or (needs_party and party_locked):
                    skipped_locked_rows += 1
                if new_cat or new_party:
                    if new_cat:
                        raw.assigned_category = new_cat
                    if new_party:
                        raw.assigned_party = new_party
                    promotions.append((leg.txn_id, new_cat, new_party))

        if promotions:
            if self.store is not None:
                self.store.update_contra_promotions(promotions)
            self.invalidate_cache(full=True)
        return {
            "matched_pairs": len(matches),
            "updated_rows": len(promotions),
            "skipped_locked_rows": skipped_locked_rows,
        }

    def run_auto_merge_90(self) -> int:
        """Legacy helper retained for manual/explicit callers only; never called automatically on reload."""
        txns = self.get_cleaned_transactions()
        if not txns:
            return 0
        prev_aliases = dict(self.state.get("aliases") or {})
        changed = auto_merge_suggestions(txns, self.state, min_score=90)
        if not changed:
            return 0
        new_aliases = self.state.get("aliases") or {}
        deleted_keys = [k for k in prev_aliases if k not in new_aliases]
        if self.store is not None:
            self.store.upsert_aliases(changed, delete_keys=deleted_keys)
        self.invalidate_cache(full=False)
        return len(changed)

    def get_merge_suggestions(self) -> list[dict]:
        """Return < 90% (84%..89%) suggestions when auto-merge is enabled, or 84%..100% when disabled."""
        if self._suggestions_cache is None:
            max_sc = 89 if bool(self.state.get("auto_merge_on_import", True)) else 100
            self._suggestions_cache = find_merge_suggestions(
                self.get_cleaned_transactions(),
                self.state,
                max_suggestions=100,
                min_score=84,
                max_score=max_sc,
            )
        return self._suggestions_cache

    def get_filter_options_cached(self) -> dict:
        if self._filter_options_cache is None:
            self._filter_options_cache = get_filter_options(self.get_cleaned_transactions(include_duplicates=True))
        return self._filter_options_cache


def _parse_csv_codes(raw: str | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in str(raw).split(","):
        code = part.strip().upper()
        if code and code not in seen:
            seen.add(code)
            out.append(code)
    return out


def _parse_csv_values(raw: str | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in str(raw).split(","):
        val = part.strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _extract_filter_params(q) -> dict:
    return {
        "scope": (q.get("scope") or "all").strip(),
        "fy": (q.get("fy") or "").strip(),
        "source_file": (q.get("file") or "").strip(),
        "month": (q.get("month") or "").strip(),
        "date_from": (q.get("date_from") or "").strip(),
        "date_to": (q.get("date_to") or "").strip(),
        "channel": (q.get("channel") or "").strip(),
        "bank": (q.get("bank") or "").strip(),
        "account_no": (q.get("account_no") or "").strip(),
        "account_keys": _parse_csv_values(q.get("account_keys")),
        "account_type": (q.get("account_type") or "").strip(),
        "search": (q.get("search") or "").strip(),
        "exclude_self": str(q.get("exclude_self") or "").strip().lower() in ("1", "true", "yes"),
        "party_mode": (q.get("party_mode") or "").strip().upper(),
        "include_categories": _parse_csv_codes(q.get("include_categories")),
        "exclude_categories": _parse_csv_codes(q.get("exclude_categories")),
        "amount_field": (q.get("amount_field") or "any").strip().lower(),
        "amount_op": (q.get("amount_op") or "").strip().lower(),
        "amount_val": (q.get("amount_val") or "").strip(),
        "amount_max": (q.get("amount_max") or "").strip(),
        "party_name": (q.get("party_name") or "").strip(),
    }


def _scope_only_params(params: dict) -> dict:
    """Return copy of filter params keeping time/bank/account/channel but stripping category/amount/self exclusions."""
    return {
        "scope": params.get("scope", "all"),
        "fy": params.get("fy", ""),
        "source_file": params.get("source_file", ""),
        "month": params.get("month", ""),
        "date_from": params.get("date_from", ""),
        "date_to": params.get("date_to", ""),
        "channel": params.get("channel", ""),
        "bank": params.get("bank", ""),
        "account_no": params.get("account_no", ""),
        "account_keys": params.get("account_keys", []),
        "account_type": params.get("account_type", ""),
        "search": "",
    }


def _non_date_filter_params(params: dict) -> dict:
    """Return filter params suitable for Yearly Comparison (keeps bank/acct/channel/category/amount/self, strips scope/fy/month)."""
    return {
        "scope": "all",
        "date_from": params.get("date_from", ""),
        "date_to": params.get("date_to", ""),
        "channel": params.get("channel", ""),
        "bank": params.get("bank", ""),
        "account_no": params.get("account_no", ""),
        "account_keys": params.get("account_keys", []),
        "account_type": params.get("account_type", ""),
        "search": params.get("search", ""),
        "exclude_self": params.get("exclude_self", False),
        "party_mode": params.get("party_mode", ""),
        "include_categories": params.get("include_categories", []),
        "exclude_categories": params.get("exclude_categories", []),
        "amount_field": params.get("amount_field", "any"),
        "amount_op": params.get("amount_op", ""),
        "amount_val": params.get("amount_val", ""),
        "amount_max": params.get("amount_max", ""),
        "party_name": params.get("party_name", ""),
    }


def _serialize_statement(
    st: ParsedStatement,
    acct_homes: dict[str, str] | None = None,
    excluded_files: set[str] | None = None,
    eff_rec: ReconciliationReport | None = None,
    overlap_info: dict | None = None,
    mode_cfg: dict | None = None,
    eff_meta=None,
) -> dict:
    m = eff_meta if eff_meta is not None else st.metadata
    r = eff_rec if eff_rec is not None else st.reconciliation
    eff_home = (acct_homes or {}).get(m.account_no) or m.home_branch
    is_excluded = m.source_file in (excluded_files or set())
    ov = (overlap_info or {}) if not is_excluded else {}
    mc = mode_cfg or {}
    return {
        "source_file": m.source_file,
        "bank_name": m.bank_name,
        "account_no": m.account_no,
        "account_type": m.account_type,
        "detected_account_type": st.metadata.account_type,
        "account_type_override": str(mc.get("account_type") or ""),
        "balance_mode": str(mc.get("balance_mode") or "auto"),
        "swap_dr_cr": bool(mc.get("swap_dr_cr", False)),
        "account_label": m.account_label,
        "account_holder": m.account_holder,
        "ifsc": m.ifsc,
        "home_branch": eff_home,
        "detected_home_branch": m.home_branch,
        "period_from": m.period_from,
        "period_to": m.period_to,
        "page_count": m.page_count,
        "is_readonly": m.is_readonly,
        "is_excluded": is_excluded,
        "parser_used": m.parser_used,
        "is_ocr": m.is_ocr,
        "is_manual": m.parser_used == "manual_entry",
        "txn_count": r.txn_count,
        "computed_withdrawals": float(r.computed_withdrawals),
        "expected_withdrawals": float(r.expected_withdrawals) if r.expected_withdrawals is not None else None,
        "computed_deposits": float(r.computed_deposits),
        "expected_deposits": float(r.expected_deposits) if r.expected_deposits is not None else None,
        "closing_balance": float(r.closing_balance) if r.closing_balance is not None else None,
        "expected_closing_balance": float(r.expected_closing_balance) if r.expected_closing_balance is not None else None,
        "brought_forward": float(r.brought_forward) if r.brought_forward is not None else None,
        "is_verified": r.is_verified,
        "verification_mode": r.verification_mode,
        "balance_errors": r.balance_errors,
        "has_overlap": bool(ov.get("has_overlap", False)),
        "is_fully_covered": bool(ov.get("is_fully_covered", False)),
        "covered_by_file": str(ov.get("covered_by_file") or ""),
        "suppressed_duplicate_count": int(ov.get("suppressed_duplicate_count", 0)),
        "matched_duplicate_count": int(ov.get("matched_duplicate_count", 0)),
        "overlaps": list(ov.get("overlaps") or []),
        "page_checks": [
            {
                "page_no": pc.page_no,
                "computed_w": float(pc.computed_w),
                "expected_w": float(pc.expected_w) if pc.expected_w is not None else None,
                "computed_d": float(pc.computed_d),
                "expected_d": float(pc.expected_d) if pc.expected_d is not None else None,
                "closing_balance": float(pc.closing_balance) if pc.closing_balance is not None else None,
                "expected_closing_balance": float(pc.expected_closing_balance) if pc.expected_closing_balance is not None else None,
                "ok": pc.ok,
            }
            for pc in r.page_checks
        ],
    }


def _safe_upload_name(upload) -> str:
    raw = str(getattr(upload, "raw_filename", None) or upload.filename or "").replace("\\", "/")
    name = Path(raw).name.strip()
    name = "".join(c for c in name if ord(c) >= 32)
    name = "".join(c if c not in '<>:"/\\|?*' else "_" for c in name).strip()
    if not name or name in (".", "..") or len(name) > 200:
        return ""
    if Path(name).stem.upper() in _WIN_RESERVED_NAMES:
        name = f"file_{name}"
    if name.startswith(("_tmp_", "_inspect_", "~$")):
        name = f"upload_{name}"
    return name


def _safe_statement_name(raw_name: str) -> str:
    raw = str(raw_name or "").replace("\\", "/").strip()
    if not raw:
        return ""
    name = Path(raw).name.strip()
    name = "".join(c for c in name if ord(c) >= 32)
    name = "".join(c if c not in '<>:"/\\|?*' else "_" for c in name).strip()
    if not name or name in (".", "..") or len(name) > 200:
        return ""
    if Path(name).stem.upper() in _WIN_RESERVED_NAMES:
        return ""
    return name


def _parse_iso_date_to_dmy(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date().strftime("%d-%m-%Y")
        except ValueError:
            continue
    return s


def _dmy_to_iso_date(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def _build_manual_parsed_statement(data: dict, default_home_branch: str) -> tuple[ParsedStatement, str]:
    source_file = _safe_statement_name(str(data.get("statement_name") or ""))
    if not source_file:
        raise ValueError("Statement name is required")

    acct_no = str(data.get("account_no") or "").strip()
    account_holder = str(data.get("account_holder") or "").strip()
    bank_name = str(data.get("bank_name") or "").strip() or "Manual Bank"
    home_branch = (str(data.get("branch") or "").strip() or default_home_branch or "SHILLONG").upper()
    ifsc = str(data.get("ifsc") or "").strip().upper()
    acct_type = str(data.get("account_type") or "SAVINGS").strip().upper()
    if acct_type not in ("SAVINGS", "CURRENT", "CC", "OD", "LOAN", "UNKNOWN"):
        acct_type = "SAVINGS"

    bal_mode = str(data.get("balance_mode") or "auto").strip().lower()
    if bal_mode not in ("auto", "standard", "liability_positive"):
        bal_mode = "auto"

    ob_raw = str(data.get("opening_balance") if data.get("opening_balance") is not None else "").strip()
    opening_bal: Decimal | None = None
    if ob_raw != "":
        opening_bal = _parse_money_input(ob_raw)
        if opening_bal is None:
            raise ValueError("Invalid Opening Balance")

    raw_rows = data.get("rows")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ValueError("Add at least one transaction row")

    acct_label = make_account_label(bank_name, acct_type, acct_no, source_file)
    txns: list[RawTransaction] = []
    running = opening_bal if opening_bal is not None else Decimal("0.00")
    balance_errors: list[str] = []
    liab_mode = bal_mode == "liability_positive"

    for idx, r in enumerate(raw_rows):
        if not isinstance(r, dict):
            raise ValueError(f"Row {idx + 1}: invalid row format")
        date_raw = str(r.get("date") or "").strip()
        particulars = str(r.get("particulars") or "").strip()
        if not date_raw:
            raise ValueError(f"Row {idx + 1}: Date is required")
        if not particulars:
            raise ValueError(f"Row {idx + 1}: Transaction Details / Particulars is required")
        try:
            txn_date = datetime.strptime(date_raw, "%Y-%m-%d").date()
        except ValueError:
            raise ValueError(f"Row {idx + 1}: Invalid Date '{date_raw}' (expected YYYY-MM-DD)")

        wd_raw = str(r.get("withdrawal") if r.get("withdrawal") is not None else "").strip()
        dep_raw = str(r.get("deposit") if r.get("deposit") is not None else "").strip()
        wd = _parse_money_input(wd_raw) if wd_raw != "" else Decimal("0.00")
        dep = _parse_money_input(dep_raw) if dep_raw != "" else Decimal("0.00")
        if wd is None or wd < Decimal("0.00"):
            raise ValueError(f"Row {idx + 1}: Invalid Debit/Withdrawal amount")
        if dep is None or dep < Decimal("0.00"):
            raise ValueError(f"Row {idx + 1}: Invalid Credit/Deposit amount")

        bal_overridden = bool(r.get("balance_overridden", False))
        bal_raw = str(r.get("balance") if r.get("balance") is not None else "").strip()
        expected = (running + wd - dep if liab_mode else running + dep - wd).quantize(Decimal("0.01"))
        if bal_overridden and bal_raw != "":
            bal = _parse_money_input(bal_raw)
            if bal is None:
                raise ValueError(f"Row {idx + 1}: Invalid Balance amount")
            if bal != expected:
                balance_errors.append(
                    f"Page 1 Row {idx + 1} ({txn_date}): expected {expected:.2f}, found {bal:.2f}"
                )
        else:
            bal = expected

        running = bal
        btype = "Dr" if (not liab_mode and bal < Decimal("0.00")) else "Cr"
        chq_no = str(r.get("chq_no") or "").strip()
        tid = RawTransaction.make_id(source_file, 1, idx + 1, txn_date, wd, dep, bal, particulars)
        txns.append(
            RawTransaction(
                txn_id=tid,
                date=txn_date,
                particulars=particulars,
                chq_no=chq_no,
                withdrawal=wd,
                deposit=dep,
                balance=bal,
                balance_type=btype,
                page_no=1,
                row_idx=idx + 1,
                source_file=source_file,
                bank_name=bank_name,
                account_no=acct_no,
                account_type=acct_type,
                account_label=acct_label,
            )
        )

    start_raw = str(data.get("start_date") or "").strip()
    end_raw = str(data.get("end_date") or "").strip()
    period_from = _parse_iso_date_to_dmy(start_raw) if start_raw else min(t.date for t in txns).strftime("%d-%m-%Y")
    period_to = _parse_iso_date_to_dmy(end_raw) if end_raw else max(t.date for t in txns).strftime("%d-%m-%Y")

    meta = StatementMetadata(
        source_file=source_file,
        file_path="",
        bank_name=bank_name,
        account_no=acct_no,
        account_holder=account_holder,
        ifsc=ifsc,
        home_branch=home_branch,
        period_from=period_from,
        period_to=period_to,
        page_count=1,
        is_readonly=False,
        account_type=acct_type,
        account_label=acct_label,
        parser_used="manual_entry",
        is_ocr=False,
    )
    tot_w = sum((t.withdrawal for t in txns), Decimal("0.00"))
    tot_d = sum((t.deposit for t in txns), Decimal("0.00"))
    closing = txns[-1].balance if txns else opening_bal
    rep = ReconciliationReport(
        source_file=source_file,
        txn_count=len(txns),
        computed_withdrawals=tot_w,
        expected_withdrawals=None,
        computed_deposits=tot_d,
        expected_deposits=None,
        closing_balance=closing,
        expected_closing_balance=None,
        page_checks=[],
        balance_errors=balance_errors,
        is_verified=len(txns) > 0 and len(balance_errors) == 0,
        verification_mode="Manual Entry + Running Balance",
        brought_forward=opening_bal,
    )
    return ParsedStatement(metadata=meta, transactions=txns, reconciliation=rep), bal_mode


def _manual_statement_to_payload(st: ParsedStatement, mode_cfg: dict | None = None) -> dict:
    m = st.metadata
    r = st.reconciliation
    mc = mode_cfg or {}
    bal_mode = str(mc.get("balance_mode") or "auto").strip().lower()
    liab_mode = bal_mode == "liability_positive"
    opening = r.brought_forward
    running = opening if opening is not None else Decimal("0.00")

    rows_out: list[dict] = []
    for t in sorted(st.transactions, key=lambda x: (x.page_no, x.row_idx)):
        expected = (running + t.withdrawal - t.deposit if liab_mode else running + t.deposit - t.withdrawal).quantize(
            Decimal("0.01")
        )
        is_overridden = t.balance is not None and t.balance != expected
        running = t.balance if t.balance is not None else expected
        rows_out.append(
            {
                "date": t.date.isoformat(),
                "particulars": t.particulars,
                "chq_no": t.chq_no,
                "withdrawal": f"{t.withdrawal:.2f}" if t.withdrawal > Decimal("0.00") else "",
                "deposit": f"{t.deposit:.2f}" if t.deposit > Decimal("0.00") else "",
                "balance": f"{t.balance:.2f}" if t.balance is not None else "",
                "balance_overridden": is_overridden,
            }
        )

    return {
        "statement_name": m.source_file,
        "start_date": _dmy_to_iso_date(m.period_from),
        "end_date": _dmy_to_iso_date(m.period_to),
        "account_no": m.account_no,
        "account_holder": m.account_holder,
        "bank_name": m.bank_name,
        "branch": m.home_branch,
        "ifsc": m.ifsc,
        "account_type": m.account_type,
        "opening_balance": f"{opening:.2f}" if opening is not None else "",
        "balance_mode": bal_mode,
        "rows": rows_out,
    }


def _build_state_payload(ws: ActiveWorkspace, params: dict) -> dict:
    clients_list = ws.cm.list_clients()
    if ws._pending_client_pick and clients_list:
        empty_cash = {
            "home_branch": "SHILLONG",
            "grand_total": 0.0,
            "total_count": 0,
            "home_total": 0.0,
            "home_count": 0,
            "other_total": 0.0,
            "other_count": 0,
            "cash_handling_charges_total": 0.0,
            "branch_summary": [],
        }
        empty_kpis = {
            "total_deposits": 0.0,
            "total_withdrawals": 0.0,
            "net_flow": 0.0,
            "txn_count": 0,
            "cash_home_total": 0.0,
            "cash_other_total": 0.0,
            "third_party_count": 0,
            "third_party_unbalanced_count": 0,
            "has_credit_accounts": False,
            "available_has_credit_accounts": False,
            "bank_accounts": {"account_count": 0, "txn_count": 0, "deposits": 0.0, "withdrawals": 0.0, "net": 0.0, "closing_balance": None, "closing_balance_type": "Cr"},
            "credit_accounts": {"account_count": 0, "txn_count": 0, "deposits": 0.0, "withdrawals": 0.0, "net": 0.0, "closing_balance": None, "closing_balance_type": "Dr"},
            "account_summaries": [],
            "available_account_summaries": [],
        }
        return {
            "app_version": get_version(),
            "clients": clients_list,
            "active_client_id": "",
            "suggested_client_id": ws.cm.get_active_client_id(),
            "pick_client_required": True,
            "client_profile": {},
            "needs_onboarding": False,
            "statements": [],
            "included_statement_count": 0,
            "excluded_statement_count": 0,
            "all_verified": False,
            "load_errors": [],
            "locked_files": [],
            "vault_entries": [],
            "audit_alerts": {"total_alerts": 0},
            "filter_options": {"fys": [], "files": [], "months": [], "banks": [], "account_types": [], "accounts": [], "channels": []},
            "active_filter": params,
            "filter_description": "Select a client workspace to begin",
            "categories": [],
            "starter_category_presets": STARTER_CATEGORY_PRESETS,
            "party_categories": {},
            "party_tally_groups": [],
            "kpis": empty_kpis,
            "party_tallies": [],
            "cash_summary": empty_cash,
            "monthly_summary": [],
            "yearly_comparison": {"fys": [], "party_rows": [], "cash_rows": []},
            "self_and_other": {
                "summary": [],
                "contra_reconciliation": {
                    "matched_pair_count": 0,
                    "matched_deposits": 0.0,
                    "matched_withdrawals": 0.0,
                    "matched_net": 0.0,
                    "unmatched_self_count": 0,
                    "unmatched_self_deposits": 0.0,
                    "unmatched_self_withdrawals": 0.0,
                    "unmatched_self_net": 0.0,
                    "pairs": [],
                },
            },
            "transactions": [],
            "transaction_total": 0,
            "scope_transaction_total": 0,
            "mismatch_total": 0,
            "edited_total": 0,
            "suppressed_duplicate_total": 0,
            "deduplicate_overlaps": True,
            "auto_merge_on_import": True,
            "overlap_summary": {"pair_count": 0, "suppressed_total": 0, "matched_total": 0},
            "merge_suggestions": [],
            "rules": _empty_state_dict(),
        }

    all_txns = ws.get_cleaned_transactions()
    all_with_dups = ws.get_cleaned_transactions(include_duplicates=True)
    scope_params = _scope_only_params(params)
    scope_txns = filter_transactions(all_txns, **scope_params)
    filtered_txns = filter_transactions(all_txns, **params)
    suppressed_duplicate_total = sum(1 for t in filter_transactions(all_with_dups, **params) if t.is_duplicate)

    cat_defs = get_category_definitions(ws.state)
    cat_labels = {c["code"]: c["label"] for c in cat_defs}
    tally_groups = {c["code"] for c in cat_defs if c.get("include_in_party_tally", True)}

    eff_exc = set(params.get("exclude_categories") or ())
    if params.get("exclude_self"):
        eff_exc.add("SELF_OWN")
    eff_inc = set(params.get("include_categories") or ())
    pm = (params.get("party_mode") or "").strip().upper()
    if pm and pm != "ALL":
        eff_inc = (eff_inc & {pm}) if eff_inc else {pm}

    filter_desc = describe_filter(**params, category_labels=cat_labels)
    home_branch = (ws.state.get("home_branch") or ws.profile.get("default_home_branch") or "SHILLONG").upper()
    party_remarks = ws.state.get("party_remarks") or {}
    acct_homes = ws.profile.get("account_home_branches") or {}

    # Live per-category statistics over scope_txns (before category/amount exclusions)
    cat_stats: dict[str, dict] = {}
    for t in scope_txns:
        st_b = cat_stats.setdefault(
            t.entity_group,
            {"count": 0, "deposits": Decimal("0.00"), "withdrawals": Decimal("0.00"), "parties": set()},
        )
        st_b["count"] += 1
        st_b["deposits"] += t.deposit
        st_b["withdrawals"] += t.withdrawal
        if t.party_name:
            st_b["parties"].add(t.party_name)

    categories_payload = []
    for c in cat_defs:
        code = c["code"]
        b = cat_stats.get(code)
        d_val = float(b["deposits"].quantize(Decimal("0.01"))) if b else 0.0
        w_val = float(b["withdrawals"].quantize(Decimal("0.01"))) if b else 0.0
        categories_payload.append(
            {
                **c,
                "txn_count": b["count"] if b else 0,
                "party_count": len(b["parties"]) if b else 0,
                "total_deposits": d_val,
                "total_withdrawals": w_val,
                "net": round(d_val - w_val, 2),
                "is_excluded": (code in eff_exc) or (bool(eff_inc) and code not in eff_inc),
                "is_included": code in eff_inc,
            }
        )

    party_tallies = build_party_tallies(
        filtered_txns,
        party_remarks,
        include_transactions=False,
        include_period_breakdowns=False,
        category_labels=cat_labels,
        party_tally_groups=tally_groups,
    )
    cash_summary = build_cash_summary(filtered_txns, home_branch, include_transactions=False)
    monthly_summary = build_monthly_summary(filtered_txns, balance_txns=scope_txns)
    yc_txns = filter_transactions(all_txns, **_non_date_filter_params(params))
    yearly_comparison = build_yearly_comparison(
        yc_txns,
        party_remarks,
        home_branch,
        category_labels=cat_labels,
        party_tally_groups=tally_groups,
    )
    self_other = build_self_and_other(
        scope_txns,
        include_transactions=False,
        category_labels=cat_labels,
        excluded_codes=eff_exc,
        included_codes=eff_inc,
    )
    kpis = build_kpis(
        filtered_txns,
        party_tallies,
        cash_summary,
        balance_txns=scope_txns,
        category_labels=cat_labels,
    )
    # Keep all scope accounts visible for clickable multi-select chips in the account split strip
    if params.get("account_keys") or params.get("account_no"):
        chip_scope = dict(scope_params)
        chip_scope["account_keys"] = []
        chip_scope["account_no"] = ""
        chip_txns = filter_transactions(all_txns, **chip_scope)
        chip_kpis = build_kpis(chip_txns, [], {"home_total": 0.0, "other_total": 0.0, "grand_total": 0.0}, category_labels=cat_labels)
        kpis["available_account_summaries"] = chip_kpis["account_summaries"]
        kpis["available_has_credit_accounts"] = chip_kpis["has_credit_accounts"]
    else:
        kpis["available_account_summaries"] = kpis["account_summaries"]
        kpis["available_has_credit_accounts"] = kpis["has_credit_accounts"]
    suggestions = ws.get_merge_suggestions()
    excluded_set = set(ws.state.get("excluded_files") or [])
    stmt_modes = ws.state.get("statement_modes") or {}
    ov_per_file = (ws._overlap_report or {}).get("per_file") or {}
    ov_pairs = (ws._overlap_report or {}).get("pairs") or []
    stmts_json = [
        _serialize_statement(
            s,
            acct_homes,
            excluded_set,
            eff_rec=ws._effective_reconciliations.get(s.metadata.source_file),
            overlap_info=ov_per_file.get(s.metadata.source_file),
            mode_cfg=stmt_modes.get(s.metadata.source_file),
            eff_meta=ws._effective_metadata(s),
        )
        for s in ws.statements
    ]
    included_stmts = [s for s in stmts_json if not s["is_excluded"]]
    all_tallies = (
        party_tallies
        if len(filtered_txns) == len(all_txns)
        else build_party_tallies(
            all_txns,
            party_remarks,
            include_transactions=False,
            include_period_breakdowns=False,
            category_labels=cat_labels,
            party_tally_groups=tally_groups,
        )
    )
    audit_alerts = build_audit_alerts(
        all_txns,
        all_tallies,
        stmts_json,
        ws.locked_files,
        overlap_pairs=ov_pairs,
        suppressed_duplicate_total=(ws._overlap_report or {}).get("suppressed_total", 0),
    )
    mismatch_total = sum(1 for t in filtered_txns if t.has_balance_mismatch)
    edited_total = sum(1 for t in filtered_txns if t.is_manually_edited)

    return {
        "app_version": get_version(),
        "clients": clients_list,
        "active_client_id": ws.client_id,
        "suggested_client_id": ws.client_id,
        "pick_client_required": False,
        "client_profile": ws.profile,
        "needs_onboarding": len(clients_list) == 0,
        "statements": stmts_json,
        "included_statement_count": len(included_stmts),
        "excluded_statement_count": len(stmts_json) - len(included_stmts),
        "all_verified": all(s["is_verified"] for s in included_stmts) if included_stmts else False,
        "load_errors": ws.load_errors,
        "locked_files": ws.locked_files,
        "vault_entries": ws.vault.list_entries() if ws.vault else [],
        "audit_alerts": audit_alerts,
        "filter_options": ws.get_filter_options_cached(),
        "active_filter": params,
        "filter_description": filter_desc,
        "categories": categories_payload,
        "starter_category_presets": STARTER_CATEGORY_PRESETS,
        "party_categories": ws.state.get("party_categories") or {},
        "party_tally_groups": sorted(tally_groups),
        "kpis": kpis,
        "party_tallies": party_tallies,
        "cash_summary": cash_summary,
        "monthly_summary": monthly_summary,
        "yearly_comparison": yearly_comparison,
        "self_and_other": self_other,
        "transactions": [],
        "transaction_total": len(filtered_txns),
        "scope_transaction_total": len(scope_txns),
        "mismatch_total": mismatch_total,
        "edited_total": edited_total,
        "suppressed_duplicate_total": suppressed_duplicate_total,
        "deduplicate_overlaps": bool(ws.state.get("deduplicate_overlaps", True)),
        "auto_merge_on_import": bool(ws.state.get("auto_merge_on_import", True)),
        "overlap_summary": {
            "pair_count": len(ov_pairs),
            "suppressed_total": (ws._overlap_report or {}).get("suppressed_total", 0),
            "matched_total": (ws._overlap_report or {}).get("matched_total", 0),
        },
        "merge_suggestions": suggestions,
        "rules": ws.state,
    }


def _wants_state() -> bool:
    return str(request.query.get("include_state") or "").strip().lower() in ("1", "true", "yes")


def _apply_safe_alias_mapping(ws: ActiveWorkspace, sources: list[str], canonical: str) -> None:
    """Map sources -> canonical while flattening alias chains and preventing cycles."""
    can_u = str(canonical or "").strip().upper()
    src_list = [str(s).strip().upper() for s in sources if str(s).strip() and str(s).strip().upper() != can_u]
    if not can_u or not src_list:
        return
    src_set = set(src_list)
    aliases = ws.state.setdefault("aliases", {})
    prev_keys = set(aliases.keys())
    updates: dict[str, str] = {}
    for src in src_list:
        aliases[src] = can_u
        updates[src] = can_u
    for k, v in list(aliases.items()):
        if v in src_set and k != can_u:
            aliases[k] = can_u
            updates[k] = can_u
    aliases.pop(can_u, None)
    for k in list(aliases.keys()):
        if resolve_alias(k, aliases) == k:
            aliases.pop(k, None)
    deleted = [k for k in prev_keys if k not in aliases]
    if ws.store is not None:
        ws.store.upsert_aliases(updates, delete_keys=deleted)


def _rename_override_parties(ws: ActiveWorkspace, old_names: list[str], new_name: str) -> None:
    """Update explicit txn_overrides and manual_transactions party_name entries on explicit merge/rename."""
    new_u = str(new_name or "").strip().upper()
    old_set = {str(n).strip().upper() for n in old_names if str(n).strip() and str(n).strip().upper() != new_u}
    if not new_u or not old_set:
        return
    for ov in (ws.state.get("txn_overrides") or {}).values():
        if str(ov.get("party_name") or "").strip().upper() in old_set:
            ov["party_name"] = new_u
    for m in (ws.state.get("manual_transactions") or []):
        if str(m.get("party_name") or "").strip().upper() in old_set:
            m["party_name"] = new_u
    if ws.store is not None:
        ws.store.rename_override_party_names(old_set, new_u)


def _dominant_party_category(ws: ActiveWorkspace, party_name: str) -> str | None:
    """Return existing category of party_name if that party already exists in current transactions."""
    p_u = str(party_name or "").strip().upper()
    if not p_u:
        return None
    counts: dict[str, int] = {}
    for t in ws.get_cleaned_transactions(include_duplicates=True):
        if str(t.party_name or "").strip().upper() == p_u and t.entity_group:
            cat = str(t.entity_group).strip().upper()
            counts[cat] = counts.get(cat, 0) + 1
    if not counts:
        return None
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def _explicit_update_party_and_category(
    ws: ActiveWorkspace,
    source_names: list[str],
    canonical: str,
    adopt_existing_category: bool = True,
    out_ids: set[str] | None = None,
) -> tuple[int, str | None]:
    """Explicitly move all transactions of source_names -> canonical (frozen in SQLite + memory).

    If adopt_existing_category is True and canonical already exists among current transactions,
    also adopts canonical's category onto the moved rows.
    """
    can_u = str(canonical or "").strip().upper()
    src_set = {str(s).strip().upper() for s in source_names if str(s).strip() and str(s).strip().upper() != can_u}
    if not can_u or not src_set:
        return 0, None

    target_cat = _dominant_party_category(ws, can_u) if adopt_existing_category else None
    all_txns = ws.get_cleaned_transactions(include_duplicates=True)
    target_ids = {t.txn_id for t in all_txns if str(t.party_name or "").strip().upper() in src_set}
    if out_ids is not None:
        out_ids.update(target_ids)
    if not target_ids:
        return 0, target_cat

    for st in ws.statements:
        for raw in st.transactions:
            if raw.txn_id in target_ids:
                raw.assigned_party = can_u
                raw.party_locked = True
                if target_cat:
                    raw.assigned_category = target_cat
                    raw.category_locked = True

    for m in (ws.state.get("manual_transactions") or []):
        if m.get("txn_id") in target_ids:
            m["party_name"] = can_u
            if target_cat:
                m["entity_group"] = target_cat

    ovs = ws.state.get("txn_overrides") or {}
    for tid in target_ids:
        ov = ovs.get(tid)
        if ov is not None:
            ov["party_name"] = can_u
            if target_cat:
                ov["entity_group"] = target_cat

    if ws.store is not None:
        ws.store.update_txn_party_bulk(
            target_ids,
            can_u,
            new_category=target_cat,
            lock_party=True,
            lock_category=bool(target_cat),
        )
    return len(target_ids), target_cat


def _explicit_update_party_category(
    ws: ActiveWorkspace,
    party_names: list[str],
    category_code: str,
) -> int:
    """Explicitly set frozen category_code on all transactions belonging to party_names."""
    p_set = {str(p).strip().upper() for p in party_names if str(p).strip()}
    cat_u = str(category_code or "").strip().upper()
    if not p_set or not cat_u:
        return 0

    all_txns = ws.get_cleaned_transactions(include_duplicates=True)
    target_ids = {t.txn_id for t in all_txns if str(t.party_name or "").strip().upper() in p_set}
    if not target_ids:
        return 0

    for st in ws.statements:
        for raw in st.transactions:
            if raw.txn_id in target_ids:
                raw.assigned_category = cat_u
                raw.category_locked = True

    for m in (ws.state.get("manual_transactions") or []):
        if m.get("txn_id") in target_ids:
            m["entity_group"] = cat_u

    ovs = ws.state.get("txn_overrides") or {}
    for tid in target_ids:
        ov = ovs.get(tid)
        if ov is not None:
            ov["entity_group"] = cat_u

    if ws.store is not None:
        ws.store.update_txn_category_bulk(target_ids, cat_u, lock=True)
    return len(target_ids)


def create_app(ws: ActiveWorkspace) -> Bottle:
    app = Bottle()

    @app.hook("before_request")
    def _ensure_ws_loaded():
        if request.path.startswith("/api/"):
            ws.ensure_loaded()

    @app.hook("after_request")
    def _no_cache_api():
        if request.path.startswith("/api/"):
            response.set_header("Cache-Control", "no-store, no-cache, must-revalidate")
            response.set_header("Pragma", "no-cache")

    @app.get("/")
    def index():
        return static_file("index.html", root=str(STATIC_DIR))

    @app.get("/static/<filepath:path>")
    def serve_static(filepath):
        return static_file(filepath, root=str(STATIC_DIR))

    # --- Client Management ---
    @app.get("/api/clients")
    def api_clients():
        with ws.lock:
            clients = ws.cm.list_clients()
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(
                {
                    "clients": clients,
                    "active_client_id": ws.client_id,
                    "suggested_client_id": ws.cm.get_active_client_id() if ws._pending_client_pick else ws.client_id,
                    "pick_client_required": bool(ws._pending_client_pick and len(clients) >= 2),
                    "active_profile": ws.profile,
                    "needs_onboarding": len(clients) == 0,
                },
                ensure_ascii=False,
            )

    @app.post("/api/clients")
    def api_create_client():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        name = str(data.get("name") or "").strip()
        if not name:
            return _json_error(400, "Client name is required")
        aliases_raw = data.get("holder_aliases") or []
        if isinstance(aliases_raw, str):
            aliases = [a.strip() for a in aliases_raw.split(",") if a.strip()]
        elif isinstance(aliases_raw, list):
            aliases = [str(a).strip() for a in aliases_raw if str(a).strip()]
        else:
            return _json_error(400, "holder_aliases must be a list or comma-separated string")
        linked_raw = data.get("linked_folders") or []
        if isinstance(linked_raw, str):
            linked = [x.strip() for x in linked_raw.split(";") if x.strip()]
        elif isinstance(linked_raw, list):
            linked = [str(x).strip() for x in linked_raw if str(x).strip()]
        else:
            return _json_error(400, "linked_folders must be a list or semicolon-separated string")
        with ws.lock:
            try:
                profile = ws.cm.create_client(
                    name=name,
                    pan=str(data.get("pan") or ""),
                    gstin=str(data.get("gstin") or ""),
                    holder_aliases=aliases,
                    default_home_branch=str(data.get("default_home_branch") or "SHILLONG"),
                    linked_folders=linked,
                )
            except (ValueError, TypeError) as exc:
                return _json_error(400, str(exc))
            ws.load_active_client()
            response.content_type = "application/json; charset=utf-8"
            return json.dumps({"ok": True, "profile": profile}, ensure_ascii=False)

    @app.post("/api/clients/select")
    def api_select_client():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        cid = str(data.get("client_id") or "").strip()
        if not cid:
            return _json_error(400, "client_id is required")
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            prev_cid = ws.client_id
            prev_pending = ws._pending_client_pick
            try:
                ws.cm.set_active_client(cid)
                ws.load_active_client()
            except ValueError as exc:
                return _json_error(404, str(exc))
            except Exception as exc:
                if prev_pending:
                    ws._pending_client_pick = True
                    ws.client_id = ""
                elif prev_cid and prev_cid != cid:
                    try:
                        ws.cm.set_active_client(prev_cid)
                        ws.load_active_client()
                    except Exception:
                        pass
                return _json_error(500, f"Failed to switch client: {exc}")
            res: dict = {"ok": True, "active_client_id": ws.client_id}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.put("/api/clients/<client_id>")
    def api_update_client(client_id):
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        updates = {}
        for k in ("name", "pan", "gstin", "default_home_branch"):
            if k in data:
                updates[k] = data[k]
        if "holder_aliases" in data:
            raw_al = data["holder_aliases"]
            if isinstance(raw_al, str):
                updates["holder_aliases"] = [a.strip() for a in raw_al.split(",") if a.strip()]
            elif isinstance(raw_al, list):
                updates["holder_aliases"] = [str(a).strip() for a in raw_al if str(a).strip()]
            else:
                return _json_error(400, "holder_aliases must be a list or comma-separated string")
        if "linked_folders" in data:
            raw_lf = data["linked_folders"]
            if isinstance(raw_lf, str):
                updates["linked_folders"] = [x.strip() for x in raw_lf.split(";") if x.strip()]
            elif isinstance(raw_lf, list):
                updates["linked_folders"] = [str(x).strip() for x in raw_lf if str(x).strip()]
            else:
                return _json_error(400, "linked_folders must be a list or semicolon-separated string")
        with ws.lock:
            try:
                profile = ws.cm.update_client(client_id, updates)
            except ValueError as exc:
                return _json_error(404, str(exc))
            except TypeError as exc:
                return _json_error(400, str(exc))
            if "default_home_branch" in updates:
                new_branch = str(profile.get("default_home_branch") or "").strip().upper()
                if new_branch:
                    try:
                        c_store = WorkspaceStore(ws.cm.get_client_db_path(client_id))
                        c_store.set_setting("home_branch", new_branch)
                    except Exception:
                        pass
                    if client_id == ws.client_id:
                        ws.state["home_branch"] = new_branch
            ws.evict_client_cache(client_id)
            if client_id == ws.client_id:
                ws.load_active_client(force_reload=True)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps({"ok": True, "profile": profile}, ensure_ascii=False)

    @app.delete("/api/clients/<client_id>")
    def api_delete_client(client_id):
        with ws.lock:
            try:
                ws.cm.delete_client(client_id)
            except ValueError as exc:
                return _json_error(404, str(exc))
            ws.evict_client_cache(client_id)
            if ws.client_id == client_id:
                ws.client_id = ""
            ws.load_active_client(force_reload=True)
            return {"ok": True, "active_client_id": ws.client_id}

    # --- State & Transactions ---
    @app.get("/api/state")
    def api_state():
        with ws.lock:
            params = _extract_filter_params(request.query)
            payload = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(payload, ensure_ascii=False)

    @app.get("/api/transactions")
    def api_transactions():
        with ws.lock:
            params = _extract_filter_params(request.query)
            groups_raw = (request.query.get("entity_groups") or "").strip()
            allowed_groups = {g.strip().upper() for g in groups_raw.split(",") if g.strip()} if groups_raw else set()
            cash_scope = (request.query.get("cash_scope") or "").strip().upper()
            cat_labels = get_category_labels(ws.state)
            sub_params = dict(params)
            if allowed_groups:
                # When Self & Charges tab explicitly asks for specific entity_groups, ignore exclude/include filters
                sub_params["exclude_self"] = False
                sub_params["exclude_categories"] = []
                sub_params["include_categories"] = []
                sub_params["party_mode"] = ""

            def _apply_sub_filters(txns_list):
                res = filter_transactions(txns_list, **sub_params)
                if allowed_groups:
                    res = [t for t in res if t.entity_group in allowed_groups]
                if cash_scope == "HOME_BRANCH":
                    res = [t for t in res if t.entity_group == "CASH_HOME_BRANCH"]
                elif cash_scope == "OTHER_BRANCH":
                    res = [t for t in res if t.entity_group == "CASH_OTHER_BRANCH"]
                elif cash_scope == "CHARGES":
                    res = [t for t in res if t.is_cash_handling_charge]
                return res

            all_active = ws.get_cleaned_transactions()
            party_counts: dict[str, int] = {}
            for t in all_active:
                if t.party_name:
                    party_counts[t.party_name] = party_counts.get(t.party_name, 0) + 1
            rows = _apply_sub_filters(all_active)
            dup_scoped_rows = _apply_sub_filters(ws.get_cleaned_transactions(include_duplicates=True))

            scope_total = len(rows)
            mismatch_count = sum(1 for t in rows if t.has_balance_mismatch)
            edited_count = sum(1 for t in rows if t.is_manually_edited)
            suppressed_duplicate_count = sum(1 for t in dup_scoped_rows if t.is_duplicate)

            mismatch_only = str(request.query.get("mismatch_only") or "").strip().lower() in ("1", "true", "yes")
            edited_only = str(request.query.get("edited_only") or "").strip().lower() in ("1", "true", "yes")
            duplicates_only = str(request.query.get("duplicates_only") or "").strip().lower() in ("1", "true", "yes")
            if duplicates_only:
                rows = [t for t in dup_scoped_rows if t.is_duplicate]
            elif mismatch_only:
                rows = [t for t in rows if t.has_balance_mismatch]
            elif edited_only:
                rows = [t for t in rows if t.is_manually_edited]

            tot_d = sum((t.deposit for t in rows), Decimal("0.00"))
            tot_w = sum((t.withdrawal for t in rows), Decimal("0.00"))

            page_size = _clamp_int(request.query.get("page_size"), 100, 10, 500)
            total = len(rows)
            total_pages = max(1, math.ceil(total / page_size))
            page = _clamp_int(request.query.get("page"), 1, 1, total_pages)
            start = (page - 1) * page_size
            end = start + page_size

            items_out = []
            for t in rows[start:end]:
                item = serialize_txn(t, category_labels=cat_labels)
                item["party_txn_count"] = party_counts.get(t.party_name, 1)
                items_out.append(item)

            response.content_type = "application/json; charset=utf-8"
            return json.dumps(
                {
                    "total": total,
                    "scope_total": scope_total,
                    "mismatch_count": mismatch_count,
                    "edited_count": edited_count,
                    "suppressed_duplicate_count": suppressed_duplicate_count,
                    "filtered_totals": {
                        "count": total,
                        "deposits": float(tot_d.quantize(Decimal("0.01"))),
                        "withdrawals": float(tot_w.quantize(Decimal("0.01"))),
                        "net": float((tot_d - tot_w).quantize(Decimal("0.01"))),
                    },
                    "page": page,
                    "page_size": page_size,
                    "total_pages": total_pages,
                    "items": items_out,
                },
                ensure_ascii=False,
            )

    @app.get("/api/party-detail")
    def api_party_detail():
        party = (request.query.get("party") or "").strip().upper()
        if not party:
            return HTTPResponse(status=400, body=json.dumps({"error": "party is required"}))
        with ws.lock:
            params = _extract_filter_params(request.query)
            all_txns = ws.get_cleaned_transactions()
            total_party_txns = sum(1 for t in all_txns if t.party_name == party)
            filtered = filter_transactions(all_txns, **params)
            cat_labels = get_category_labels(ws.state)
            tally_groups = get_party_tally_groups(ws.state)
            party_rows = [
                t for t in filtered
                if t.party_name == party and t.entity_group in tally_groups
            ]
            if not party_rows:
                # Fallback if viewing a party whose category was just toggled off from Party Tally
                party_rows = [t for t in filtered if t.party_name == party]
            if not party_rows:
                return HTTPResponse(status=404, body=json.dumps({"error": "Party not found in active filter scope"}))

            party_remarks = ws.state.get("party_remarks") or {}
            summary = build_party_tallies(
                party_rows,
                party_remarks,
                include_transactions=False,
                category_labels=cat_labels,
                party_tally_groups={t.entity_group for t in party_rows},
            )[0]

            page_size = _clamp_int(request.query.get("page_size"), 100, 10, 500)
            total = len(party_rows)
            total_pages = max(1, math.ceil(total / page_size))
            page = _clamp_int(request.query.get("page"), 1, 1, total_pages)
            start = (page - 1) * page_size
            end = start + page_size

            running_net = Decimal("0.00")
            page_items: list[dict] = []
            for idx, r in enumerate(party_rows):
                running_net += r.deposit - r.withdrawal
                if start <= idx < end:
                    item = serialize_txn(r, category_labels=cat_labels)
                    item["running_party_net"] = float(running_net.quantize(Decimal("0.01")))
                    item["party_txn_count"] = total_party_txns or total
                    page_items.append(item)

            summary["total"] = total
            summary["page"] = page
            summary["page_size"] = page_size
            summary["total_pages"] = total_pages
            summary["transactions"] = page_items

            response.content_type = "application/json; charset=utf-8"
            return json.dumps(summary, ensure_ascii=False)

    # --- Upload, Progress, Password Prompt & Vault ---
    @app.get("/api/upload/progress/<job_id>")
    def api_upload_progress(job_id):
        prog = ws.get_import_progress(job_id)
        response.content_type = "application/json; charset=utf-8"
        if prog is None:
            return json.dumps({"job_id": job_id, "stage": "starting", "detail": "Preparing upload...", "percent": 5, "done": False})
        return json.dumps(prog, ensure_ascii=False)

    @app.post("/api/upload/inspect")
    def api_upload_inspect():
        with ws.lock:
            if not ws.client_id or ws.uploads_dir is None:
                return _json_error(400, "Create a client profile first.")
            uploads_dir = ws.uploads_dir
        if (request.content_length or 0) > _MAX_UPLOAD_BYTES:
            return _json_error(413, "File exceeds maximum upload size (100 MB)")
        upload = request.files.get("file")
        if not upload:
            return _json_error(400, "No file uploaded")
        safe_name = _safe_upload_name(upload)
        ext = Path(safe_name).suffix.lower()
        if ext not in (".csv", ".xlsx", ".xlsm"):
            return _json_error(400, "Unsupported file type for header inspection. Upload CSV or XLSX.")
        tmp_path = uploads_dir / f"_inspect_{uuid.uuid4().hex}{ext}"
        upload.save(str(tmp_path), overwrite=True)
        try:
            if tmp_path.stat().st_size > _MAX_UPLOAD_BYTES:
                return _json_error(413, "File exceeds maximum upload size (100 MB)")
            info = inspect_tabular_headers(tmp_path)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(info, ensure_ascii=False)
        except Exception as exc:
            return _json_error(400, f"Failed to inspect {safe_name}: {exc}")
        finally:
            tmp_path.unlink(missing_ok=True)

    @app.post("/api/upload")
    def api_upload():
        with ws.lock:
            if not ws.client_id or ws.uploads_dir is None:
                return _json_error(400, "Please create or select a client profile first.")
            captured_client_id = ws.client_id
            uploads_dir = ws.uploads_dir
        if (request.content_length or 0) > _MAX_UPLOAD_BYTES:
            return _json_error(413, "File exceeds maximum upload size (100 MB)")
        upload = request.files.get("file")
        if not upload:
            return _json_error(400, "No file uploaded")

        safe_name = _safe_upload_name(upload)
        if not safe_name:
            return _json_error(400, "Invalid upload filename")
        ext = Path(safe_name).suffix.lower()
        if ext not in (".pdf", ".csv", ".xlsx", ".xlsm"):
            return _json_error(400, "Unsupported file type. Upload PDF, CSV, or XLSX.")

        mapping_raw = request.forms.get("mapping")
        parsed_map = None
        if mapping_raw and ext in (".csv", ".xlsx", ".xlsm"):
            try:
                parsed_map = json.loads(mapping_raw)
            except Exception as exc:
                return _json_error(400, f"Invalid column mapping JSON: {exc}")
            if not isinstance(parsed_map, dict):
                return _json_error(400, "Column mapping must be a JSON object")

        job_id = str(request.forms.get("job_id") or "").strip()
        password = str(request.forms.get("password") or "")
        save_pw = str(request.forms.get("save_password") or "").lower() in ("true", "1", "yes")
        force_dup = str(request.forms.get("force") or "").lower() in ("true", "1", "yes")

        ws.set_import_progress(job_id, "uploading", f"Receiving {safe_name}...", 10, file_name=safe_name)
        tmp_dir = uploads_dir / f"_tmp_{uuid.uuid4().hex}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_dest = tmp_dir / safe_name
        try:
            upload.save(str(tmp_dest), overwrite=True)
            if tmp_dest.stat().st_size > _MAX_UPLOAD_BYTES:
                ws.set_import_progress(job_id, "error", "File too large", 100, file_name=safe_name, done=True, error="File exceeds 100 MB")
                return _json_error(413, "File exceeds maximum upload size (100 MB)")

            ws.set_import_progress(job_id, "dedup", f"Checking for duplicate statement ({safe_name})...", 18, file_name=safe_name)
            new_sha = file_sha256(tmp_dest)
            if not force_dup:
                dup_file = None
                with ws.lock:
                    if ws.client_id != captured_client_id:
                        return _json_error(409, "Active client changed during upload. Please retry.")
                    if ws.store is not None:
                        dup_file = ws.store.find_duplicate_by_sha256(new_sha, exclude_source_file=safe_name)
                    else:
                        for existing in ws.statements:
                            ep = Path(existing.metadata.file_path)
                            if ep.exists() and existing.metadata.source_file != safe_name and file_sha256(ep) == new_sha:
                                dup_file = existing.metadata.source_file
                                break
                if dup_file:
                    ws.set_import_progress(job_id, "duplicate", f"Duplicate of {dup_file}", 100, file_name=safe_name, done=True)
                    return HTTPResponse(
                        status=409,
                        content_type="application/json; charset=utf-8",
                        body=json.dumps({
                            "duplicate": True,
                            "existing_file": dup_file,
                            "message": f"An identical statement is already loaded as '{dup_file}'.",
                        }, ensure_ascii=False),
                    )

            dest = uploads_dir / safe_name
            with ws.lock:
                if ws.client_id != captured_client_id:
                    return _json_error(409, "Active client changed during upload. Please retry.")
                vault_pws = ws.vault.get_passwords() if ws.vault else []
                tmap = parsed_map if parsed_map is not None else (ws.state.get("tabular_mappings") or {}).get(safe_name)
                mhash = _mapping_hash(tmap)
                default_home = ws.state.get("home_branch") or ws.profile.get("default_home_branch") or "SHILLONG"
                ocr_cache_dir = ws.cm.ocr_cache_dir

            ws.set_import_progress(job_id, "parsing", f"Detecting bank layout & parsing {safe_name}...", 32, file_name=safe_name)

            def _ocr_cb(done_pg: int, total_pg: int) -> None:
                pct = 35 + int(45 * done_pg / max(1, total_pg))
                ws.set_import_progress(
                    job_id,
                    "ocr",
                    f"Running offline OCR on {safe_name}: page {done_pg} of {total_pg}...",
                    pct,
                    file_name=safe_name,
                )

            with ws.lock:
                if ws.client_id != captured_client_id:
                    return _json_error(409, "Active client changed during upload. Please retry.")
                set_ocr_progress_callback(_ocr_cb if job_id else None)
                try:
                    parsed, used_pw = parse_any_statement(
                        tmp_dest,
                        password=password,
                        vault_passwords=vault_pws,
                        ocr_cache_dir=ocr_cache_dir,
                        tabular_mapping=tmap,
                        default_home_branch=default_home,
                        is_readonly=False,
                    )
                except PasswordRequiredError:
                    tmp_dest.replace(dest)
                    if safe_name not in ws.locked_files:
                        ws.locked_files.append(safe_name)
                    msg = (
                        f"Incorrect password for {safe_name}. Try again or skip this file."
                        if password
                        else f"{safe_name} is password-protected. Enter its password or skip it for now."
                    )
                    ws.set_import_progress(job_id, "locked", f"{safe_name} requires a password", 100, file_name=safe_name, done=True)
                    return HTTPResponse(
                        status=423,
                        content_type="application/json; charset=utf-8",
                        body=json.dumps({"password_required": True, "file_name": safe_name, "message": msg}, ensure_ascii=False),
                    )
                except Exception as exc:
                    ws.set_import_progress(job_id, "error", str(exc), 100, file_name=safe_name, done=True, error=str(exc))
                    return _json_error(400, f"Failed to parse {safe_name}: {exc}")
                finally:
                    set_ocr_progress_callback(None)

                tmp_dest.replace(dest)
                parsed.metadata.file_path = str(dest)
                if parsed_map is not None:
                    ws.state.setdefault("tabular_mappings", {})[safe_name] = parsed_map
                    if ws.store is not None:
                        ws.store.set_tabular_mapping(safe_name, parsed_map)

                if save_pw and used_pw and ws.vault is not None:
                    lbl = f"{parsed.metadata.account_label or safe_name}"
                    ws.vault.save_password(lbl, used_pw)

                ws.set_import_progress(
                    job_id,
                    "verifying",
                    f"Saving {parsed.reconciliation.txn_count} transactions to SQLite & running 3-layer math audit...",
                    86,
                    file_name=safe_name,
                )
                auto_merged = ws.upsert_loaded_statement(parsed, new_sha, mhash)
                if parsed.metadata.is_ocr:
                    release_ocr_engine()
                ws.set_import_progress(
                    job_id,
                    "done",
                    f"Imported {safe_name} ({parsed.reconciliation.txn_count} transactions)",
                    100,
                    file_name=safe_name,
                    done=True,
                )
                acct_homes = ws.profile.get("account_home_branches") or {}
                excluded_set = set(ws.state.get("excluded_files") or [])
                mode_cfg = (ws.state.get("statement_modes") or {}).get(parsed.metadata.source_file)
                eff_meta = ws._effective_metadata(parsed)
                eff_rec = ws._effective_reconciliations.get(parsed.metadata.source_file, parsed.reconciliation)
                ov_info = ((ws._overlap_report or {}).get("per_file") or {}).get(parsed.metadata.source_file)
                response.content_type = "application/json; charset=utf-8"
                return json.dumps(
                    {
                        "ok": True,
                        "auto_merged_count": auto_merged,
                        "contra_matched_pairs": ws._last_contra_matched_pairs,
                        "statement": _serialize_statement(
                            parsed,
                            acct_homes,
                            excluded_files=excluded_set,
                            eff_rec=eff_rec,
                            overlap_info=ov_info,
                            mode_cfg=mode_cfg,
                            eff_meta=eff_meta,
                        ),
                    },
                    ensure_ascii=False,
                )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @app.post("/api/files/unlock")
    def api_unlock_existing():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        fn = _safe_statement_name(str(data.get("file_name") or ""))
        password = str(data.get("password") or "")
        save_pw = bool(data.get("save_password", True))
        if not fn or not password:
            return _json_error(400, "file_name and password required")

        with ws.lock:
            cand_paths: list[tuple[Path, bool]] = [(Path(f) / fn, True) for f in (ws.profile.get("linked_folders") or []) if f]
            if ws.uploads_dir:
                cand_paths.append((ws.uploads_dir / fn, False))
            found = next(((p, ro) for p, ro in cand_paths if p.is_file()), None)
            if not found:
                return _json_error(404, f"File {fn} not found")
            target, is_readonly = found
            try:
                tmap = (ws.state.get("tabular_mappings") or {}).get(fn)
                mhash = _mapping_hash(tmap)
                default_home = ws.state.get("home_branch") or ws.profile.get("default_home_branch") or "SHILLONG"
                parsed, used_pw = parse_any_statement(
                    target,
                    password=password,
                    vault_passwords=ws.vault.get_passwords() if ws.vault else [],
                    ocr_cache_dir=ws.cm.ocr_cache_dir,
                    tabular_mapping=tmap,
                    default_home_branch=default_home,
                    is_readonly=is_readonly,
                )
                if save_pw and ws.vault is not None:
                    ws.vault.save_password(fn, used_pw or password)
                ws._clear_skipped_parse_entries(source_file=fn)
                ws.locked_files = [x for x in ws.locked_files if x != fn]
                ws.upsert_loaded_statement(parsed, file_sha256(target), mhash)
                if parsed.metadata.is_ocr:
                    release_ocr_engine()
                return {"ok": True}
            except PasswordRequiredError as exc:
                return HTTPResponse(
                    status=423,
                    content_type="application/json; charset=utf-8",
                    body=json.dumps({"password_required": True, "file_name": fn, "message": str(exc)}, ensure_ascii=False),
                )
            except Exception as exc:
                return _json_error(400, f"Failed to unlock {fn}: {exc}")

    @app.post("/api/files/toggle")
    def api_toggle_file():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        fn = _safe_statement_name(str(data.get("file_name") or ""))
        excluded = bool(data.get("excluded", False))
        if not fn:
            return _json_error(400, "file_name required")
        with ws.lock:
            ex_list = list(ws.state.get("excluded_files") or [])
            if excluded and fn not in ex_list:
                ex_list.append(fn)
            elif not excluded:
                ex_list = [x for x in ex_list if x != fn]
            ws.state["excluded_files"] = ex_list
            if ws.store is not None:
                ws.store.set_file_excluded(fn, excluded)
            ws.invalidate_cache(full=True)
        return {"ok": True, "excluded_files": ex_list}

    @app.delete("/api/files/<filename>")
    def api_delete_file(filename):
        raw_name = urllib.parse.unquote(filename)
        safe_name = _safe_statement_name(raw_name)
        if not safe_name:
            return _json_error(400, "Invalid filename")
        with ws.lock:
            if not ws.uploads_dir:
                return _json_error(400, "No active client")
            target = ws.uploads_dir / safe_name
            is_manual_stmt = any(
                s.metadata.source_file == safe_name and s.metadata.parser_used == "manual_entry"
                for s in ws.statements
            )
            if target.is_file() and target.resolve().parent == ws.uploads_dir.resolve():
                target.unlink()
            elif not is_manual_stmt:
                return _json_error(400, "Only uploaded files in this client workspace can be removed.")
            ws.remove_loaded_statement(safe_name)
        return {"ok": True}

    @app.get("/api/vault")
    def api_vault_list():
        with ws.lock:
            return {"entries": ws.vault.list_entries() if ws.vault else []}

    @app.delete("/api/vault/<entry_id>")
    def api_vault_delete(entry_id):
        with ws.lock:
            if ws.vault:
                ws.vault.delete_entry(entry_id)
                ws._clear_skipped_parse_entries(kinds=("locked",))
                ws.reload_statements()
            return {"ok": True}

    # --- Rules, Remarks, Overrides & Settings ---
    @app.post("/api/rules/merge")
    def api_merge():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        sources = [str(s).strip().upper() for s in (data.get("sources") or []) if str(s).strip()]
        canonical = str(data.get("canonical") or "").strip().upper()
        if not sources or not canonical:
            return _json_error(400, "sources and canonical are required")
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            moved_ids: set[str] = set()
            _, target_cat = _explicit_update_party_and_category(
                ws, sources, canonical, adopt_existing_category=True, out_ids=moved_ids
            )
            _apply_safe_alias_mapping(ws, sources, canonical)
            _rename_override_parties(ws, sources, canonical)
            # Carry over party remark if canonical doesn't already have one
            remarks = ws.state.setdefault("party_remarks", {})
            if canonical not in remarks:
                for src in sources:
                    if src != canonical and src in remarks and remarks[src]:
                        remarks[canonical] = remarks[src]
                        if ws.store is not None:
                            ws.store.set_party_remark(canonical, remarks[src])
                        break
            for src in sources:
                if src != canonical and src in remarks:
                    remarks.pop(src, None)
                    if ws.store is not None:
                        ws.store.set_party_remark(src, "")
            # Carry over party category metadata if canonical doesn't already have one, and prune old source keys
            pcats = ws.state.setdefault("party_categories", {})
            if canonical not in pcats:
                for src in sources:
                    if src != canonical and src in pcats:
                        pcats[canonical] = pcats[src]
                        if ws.store is not None:
                            ws.store.set_party_category(canonical, pcats[src])
                        break
            for src in sources:
                if src != canonical and src in pcats:
                    pcats.pop(src, None)
                    if ws.store is not None:
                        ws.store.set_party_category(src, "")
            if ws._base_cleaned_cache is not None and ws._cleaned_cache is not None:
                ws.apply_explicit_merge_in_place(sources, canonical, moved_ids, target_cat)
            else:
                ws.invalidate_cache(full=True)
            res: dict = {"ok": True, "canonical": canonical}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.post("/api/rules/merge-all")
    def api_merge_all():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        min_score = _clamp_int(data.get("min_score"), 84, 50, 100)
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            txns = ws.get_cleaned_transactions()
            sugs = find_merge_suggestions(txns, ws.state, max_suggestions=0, min_score=min_score, max_score=100)
            merged_count = 0
            if sugs:
                aliases = ws.state.setdefault("aliases", {})
                prev_keys = set(aliases.keys())
                all_changed: dict[str, str] = {}
                merge_groups = sorted(set(get_party_tally_groups(ws.state)) | {"THIRD_PARTY", "SELF_OWN"})
                for group in merge_groups:
                    grp_sugs = [s for s in sugs if s["entity_group"] == group]
                    if not grp_sugs:
                        continue
                    counts: dict[str, int] = {}
                    for t in txns:
                        if t.entity_group == group and t.party_name:
                            counts[t.party_name] = counts.get(t.party_name, 0) + 1
                    changed = cluster_and_apply_merges([(s["a"], s["b"]) for s in grp_sugs], counts, aliases)
                    all_changed.update(changed)
                deleted = [k for k in prev_keys if k not in aliases]
                if ws.store is not None and (all_changed or deleted):
                    ws.store.upsert_aliases(all_changed, delete_keys=deleted)

                by_canonical: dict[str, set[str]] = {}
                for src, can in all_changed.items():
                    if src and can and src != can:
                        by_canonical.setdefault(can, set()).add(src)
                for s in sugs:
                    for side in (s["a"], s["b"]):
                        resolved = resolve_alias(side, aliases) if side else ""
                        if side and resolved and resolved != side:
                            by_canonical.setdefault(resolved, set()).add(side)

                override_renamed = 0
                if by_canonical:
                    override_sources = {src for srcs in by_canonical.values() for src in srcs}
                    for ov in (ws.state.get("txn_overrides") or {}).values():
                        if str(ov.get("party_name") or "").strip().upper() in override_sources:
                            override_renamed += 1
                    for m in (ws.state.get("manual_transactions") or []):
                        if str(m.get("party_name") or "").strip().upper() in override_sources:
                            override_renamed += 1
                    for can, srcs in by_canonical.items():
                        _explicit_update_party_and_category(ws, sorted(srcs), can, adopt_existing_category=True)
                        _rename_override_parties(ws, sorted(srcs), can)

                merged_count = len(all_changed) or override_renamed
                ws.invalidate_cache(full=True)
                ws.get_cleaned_transactions()

            res: dict = {"ok": True, "merged_count": merged_count}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.post("/api/rules/pair-contra")
    def api_pair_contra():
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            summary = ws.promote_all_existing_contra()
            res: dict = {"ok": True, **summary}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.get("/api/self-transfers/candidates")
    def api_self_transfer_candidates():
        max_days = _clamp_int(request.query.get("max_days"), 3, 0, 15)
        include_amount_only = str(request.query.get("include_amount_only") or "1").strip().lower() not in ("0", "false", "no")
        only_unclassified = str(request.query.get("only_unclassified") or "0").strip().lower() in ("1", "true", "yes")
        respect_filter = str(request.query.get("respect_filter") or "0").strip().lower() in ("1", "true", "yes")
        search_q = str(request.query.get("search") or "").strip().lower()
        with ws.lock:
            all_txns = ws.get_cleaned_transactions()
            if respect_filter:
                params = _extract_filter_params(request.query)
                scope_txns = filter_transactions(all_txns, **params)
            else:
                scope_txns = all_txns
            cat_defs = get_category_definitions(ws.state)
            cat_labels = {c["code"]: c["label"] for c in cat_defs}
            result = find_self_transfer_candidates(
                scope_txns,
                max_days=max_days,
                holder_aliases=ws._get_holder_aliases(),
                include_amount_only=include_amount_only,
                category_labels=cat_labels,
            )
            pairs = result["pairs"]
            unmatched = result["unmatched_self"]
            if only_unclassified:
                pairs = [p for p in pairs if p["needs_review"]]
            if search_q:
                def _leg_matches(leg: dict) -> bool:
                    hay = " ".join([
                        str(leg.get("particulars") or ""),
                        str(leg.get("reference_no") or ""),
                        str(leg.get("party_name") or ""),
                        str(leg.get("raw_party") or ""),
                        str(leg.get("account_label") or ""),
                        str(leg.get("source_file") or ""),
                        str(leg.get("entity_group_label") or ""),
                        str(leg.get("date_display") or ""),
                        f"{leg.get('amount') or 0:.2f}",
                    ]).lower()
                    return search_q in hay

                pairs = [
                    p
                    for p in pairs
                    if _leg_matches(p["debit"])
                    or _leg_matches(p["credit"])
                    or search_q in str(p.get("match_detail") or "").lower()
                    or search_q in str(p.get("suggested_party_name") or "").lower()
                ]
                unmatched = [u for u in unmatched if _leg_matches(u)]

            payload = {
                "pairs": pairs,
                "unmatched_self": unmatched,
                "summary": result["summary"],
                "categories": cat_defs,
                "default_category": "SELF_OWN",
                "scope_mode": "filtered" if respect_filter else "all",
                "max_days": max_days,
                "include_amount_only": include_amount_only,
            }
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(payload, ensure_ascii=False)

    @app.post("/api/self-transfers/apply")
    def api_self_transfer_apply():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        items = data.get("items") or []
        single_updates = data.get("single_updates") or []
        if not isinstance(items, list) or not isinstance(single_updates, list):
            return _json_error(400, "items and single_updates must be lists")
        if not items and not single_updates:
            return _json_error(400, "No updates provided")

        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}

        with ws.lock:
            valid_codes = {c["code"] for c in get_category_definitions(ws.state)}
            raw_by_id = {r.txn_id: r for st in ws.statements for r in st.transactions}
            manual_list = ws.state.get("manual_transactions") or []
            manual_by_id = {m.get("txn_id"): m for m in manual_list if m.get("txn_id")}
            ovs = ws.state.setdefault("txn_overrides", {})

            # Validate all requested categories first before mutating state
            for entry in [*items, *single_updates]:
                if not isinstance(entry, dict):
                    return _json_error(400, "Invalid update entry")
                cat_u = str(entry.get("entity_group") or "").strip().upper()
                if cat_u and cat_u not in valid_codes:
                    return _json_error(400, f"Unknown category '{cat_u}'")

            updated_rows = 0
            skipped_locked_rows = 0
            applied_pairs = 0

            def _apply_one_leg(tid: str, party_u: str, cat_u: str, overwrite_locked: bool) -> bool:
                nonlocal updated_rows, skipped_locked_rows
                raw = raw_by_id.get(tid)
                man = manual_by_id.get(tid)
                if raw is None and man is None:
                    return False
                ov = ovs.get(tid)
                did_update = False

                if raw is not None:
                    cat_locked = bool(raw.category_locked or (ov and ov.get("entity_group")))
                    party_locked = bool(raw.party_locked or (ov and ov.get("party_name")))
                    can_cat = bool(cat_u) and (overwrite_locked or not cat_locked)
                    can_party = bool(party_u) and (overwrite_locked or not party_locked)
                    if (cat_u and not can_cat) or (party_u and not can_party):
                        skipped_locked_rows += 1
                    if can_cat:
                        raw.assigned_category = cat_u
                        raw.category_locked = True
                        if ws.store is not None:
                            ws.store.update_txn_category_bulk([tid], cat_u, lock=True)
                        did_update = True
                    if can_party:
                        raw.assigned_party = party_u
                        raw.party_locked = True
                        if ws.store is not None:
                            ws.store.update_txn_party_bulk([tid], party_u, new_category=None, lock_party=True)
                        did_update = True
                    if ov:
                        ov_changed = False
                        if can_cat and ov.get("entity_group"):
                            ov["entity_group"] = cat_u
                            ov_changed = True
                        if can_party and ov.get("party_name"):
                            ov["party_name"] = party_u
                            ov_changed = True
                        if ov_changed and ws.store is not None:
                            ws.store.set_txn_override(tid, ov)

                elif man is not None:
                    man_changed = False
                    if cat_u:
                        man["entity_group"] = cat_u
                        man_changed = True
                    if party_u:
                        man["party_name"] = party_u
                        man_changed = True
                    if man_changed:
                        if ws.store is not None:
                            ws.store.upsert_manual_transaction(man)
                        did_update = True

                if did_update:
                    updated_rows += 1
                return did_update

            for item in items:
                d_id = str(item.get("debit_txn_id") or "").strip()
                c_id = str(item.get("credit_txn_id") or "").strip()
                party_u = str(item.get("party_name") or "").strip().upper()
                cat_u = str(item.get("entity_group") or "SELF_OWN").strip().upper()
                ow_lock = bool(item.get("overwrite_locked", False))
                d_ok = _apply_one_leg(d_id, party_u, cat_u, ow_lock) if d_id else False
                c_ok = _apply_one_leg(c_id, party_u, cat_u, ow_lock) if c_id else False
                if d_ok or c_ok:
                    applied_pairs += 1

            for su in single_updates:
                tid = str(su.get("txn_id") or "").strip()
                party_u = str(su.get("party_name") or "").strip().upper()
                cat_u = str(su.get("entity_group") or "").strip().upper()
                ow_lock = bool(su.get("overwrite_locked", True))
                if tid:
                    _apply_one_leg(tid, party_u, cat_u, ow_lock)

            if updated_rows > 0:
                ws.invalidate_cache(full=True)

            res: dict = {
                "ok": True,
                "applied_pairs": applied_pairs,
                "updated_rows": updated_rows,
                "skipped_locked_rows": skipped_locked_rows,
            }
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.delete("/api/rules/alias")
    def api_delete_alias():
        raw_name = (request.query.get("raw") or "").strip().upper()
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            aliases = ws.state.get("aliases") or {}
            old_canonical = str(aliases.pop(raw_name, "") or "").strip().upper()
            if raw_name and old_canonical and raw_name != old_canonical:
                pair = sorted([raw_name, old_canonical])
                dismissed = ws.state.setdefault("dismissed_suggestions", [])
                if pair not in dismissed:
                    dismissed.append(pair)
                # Restore frozen raw & manual rows whose raw_party matches raw_name and were merged into old_canonical
                all_txns = ws.get_cleaned_transactions(include_duplicates=True)
                restore_ids = {
                    t.txn_id
                    for t in all_txns
                    if str(t.raw_party or "").strip().upper() == raw_name
                    and str(t.party_name or "").strip().upper() == old_canonical
                }
                if restore_ids:
                    for st in ws.statements:
                        for raw in st.transactions:
                            if raw.txn_id in restore_ids:
                                raw.assigned_party = raw_name
                                raw.party_locked = False
                    for m in (ws.state.get("manual_transactions") or []):
                        if m.get("txn_id") in restore_ids and str(m.get("party_name") or "").strip().upper() == old_canonical:
                            m["party_name"] = raw_name
                            if ws.store is not None:
                                ws.store.upsert_manual_transaction(m)
                    ovs = ws.state.get("txn_overrides") or {}
                    for tid in restore_ids:
                        if tid in ovs and str(ovs[tid].get("party_name") or "").strip().upper() == old_canonical:
                            ovs[tid]["party_name"] = raw_name
                    if ws.store is not None:
                        ws.store.update_txn_party_bulk(restore_ids, raw_name, new_category=None, lock_party=False)
            if ws.store is not None and raw_name:
                ws.store.delete_alias_and_dismiss(raw_name, old_canonical)
            ws.invalidate_cache(full=True)
            res: dict = {"ok": True}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.post("/api/rules/dismiss-suggestion")
    def api_dismiss_suggestion():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        a = str(data.get("a") or "").strip().upper()
        b = str(data.get("b") or "").strip().upper()
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            if a and b:
                pair = sorted([a, b])
                dismissed = ws.state.setdefault("dismissed_suggestions", [])
                if pair not in dismissed:
                    dismissed.append(pair)
                if ws.store is not None:
                    ws.store.add_dismissed_suggestion(a, b)
                if ws._suggestions_cache is not None:
                    ws._suggestions_cache = [
                        s for s in ws._suggestions_cache if sorted([s["a"], s["b"]]) != pair
                    ]
            res: dict = {"ok": True}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.post("/api/party/remark")
    def api_party_remark():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        party = str(data.get("party") or "").strip().upper()
        remark = str(data.get("remark") or "").strip()
        if not party:
            return _json_error(400, "party is required")
        with ws.lock:
            remarks = ws.state.setdefault("party_remarks", {})
            if remark:
                remarks[party] = remark
            else:
                remarks.pop(party, None)
            if ws.store is not None:
                ws.store.set_party_remark(party, remark)
        return {"ok": True}

    @app.post("/api/categories")
    def api_create_category():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        label = str(data.get("label") or "").strip()
        if not label:
            return _json_error(400, "Category name is required")
        color_raw = str(data.get("color") or "").strip()
        if color_raw and not _HEX_COLOR_RE.match(color_raw):
            return _json_error(400, "Color must be a 6-digit hex code like #4f46e5")
        color = color_raw or "#4f46e5"
        include_in_tally = bool(data.get("include_in_party_tally", True))
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            cats = ws.state.setdefault("categories", {})
            existing = {c["code"] for c in get_category_definitions(ws.state)}
            if ws.store is not None:
                existing.update(ws.store.get_all_referenced_category_codes())
            for val in (ws.state.get("party_categories") or {}).values():
                if val:
                    existing.add(str(val).strip().upper())
            for ov in (ws.state.get("txn_overrides") or {}).values():
                if ov.get("entity_group"):
                    existing.add(str(ov["entity_group"]).strip().upper())
            for m in (ws.state.get("manual_transactions") or []):
                if m.get("entity_group"):
                    existing.add(str(m["entity_group"]).strip().upper())
            for st in ws.statements:
                for raw in st.transactions:
                    if raw.assigned_category:
                        existing.add(str(raw.assigned_category).strip().upper())
            # Reject exact duplicate label
            for c in get_category_definitions(ws.state):
                if c["label"].strip().lower() == label.lower():
                    return _json_error(409, f"Category '{c['label']}' already exists")
            code = make_category_code(label, existing)
            sort_order = 100 + (len(cats) + 1) * 10
            cats[code] = {
                "code": code,
                "label": label,
                "color": color,
                "is_builtin": False,
                "include_in_party_tally": include_in_tally,
                "sort_order": sort_order,
            }
            if ws.store is not None:
                ws.store.upsert_category(
                    code=code,
                    label=label,
                    color=color,
                    is_builtin=False,
                    include_in_party_tally=include_in_tally,
                    sort_order=sort_order,
                )
            ws.invalidate_cache(full=False)
            res: dict = {"ok": True, "category": cats[code]}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.put("/api/categories/<code>")
    def api_update_category(code):
        code_u = str(code or "").strip().upper()
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            all_defs = {c["code"]: c for c in get_category_definitions(ws.state)}
            if code_u not in all_defs:
                return _json_error(404, f"Category '{code_u}' not found")
            cur = all_defs[code_u]
            new_label = str(data.get("label") if "label" in data else cur["label"]).strip()
            if not new_label:
                return _json_error(400, "Category name cannot be empty")
            for other_code, other_def in all_defs.items():
                if other_code != code_u and other_def["label"].strip().lower() == new_label.lower():
                    return _json_error(409, f"Category '{other_def['label']}' already exists")
            if "color" in data:
                color_raw = str(data.get("color") or "").strip()
                if color_raw and not _HEX_COLOR_RE.match(color_raw):
                    return _json_error(400, "Color must be a 6-digit hex code like #4f46e5")
                new_color = color_raw or cur["color"]
            else:
                new_color = cur["color"]
            new_tally = bool(data["include_in_party_tally"]) if "include_in_party_tally" in data else bool(cur["include_in_party_tally"])
            is_builtin = bool(cur["is_builtin"])
            sort_order = int(cur.get("sort_order", 100))

            cats = ws.state.setdefault("categories", {})
            cats[code_u] = {
                "code": code_u,
                "label": new_label,
                "color": new_color,
                "is_builtin": is_builtin,
                "include_in_party_tally": new_tally,
                "sort_order": sort_order,
            }
            if ws.store is not None:
                ws.store.upsert_category(
                    code=code_u,
                    label=new_label,
                    color=new_color,
                    is_builtin=is_builtin,
                    include_in_party_tally=new_tally,
                    sort_order=sort_order,
                )
            ws.invalidate_cache(full=False)
            res: dict = {"ok": True, "category": cats[code_u]}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.delete("/api/categories/<code>")
    def api_delete_category(code):
        code_u = str(code or "").strip().upper()
        reassign_to = str(request.query.get("reassign_to") or "THIRD_PARTY").strip().upper()
        if code_u in ENTITY_GROUP_LABELS:
            return _json_error(400, "Built-in categories cannot be deleted; you can rename them instead.")
        if reassign_to == code_u:
            reassign_to = "THIRD_PARTY"
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            cats = ws.state.get("categories") or {}
            if code_u not in cats:
                return _json_error(404, f"Custom category '{code_u}' not found")
            valid_codes = {c["code"] for c in get_category_definitions(ws.state)} - {code_u}
            if reassign_to not in valid_codes:
                return _json_error(400, f"Invalid reassign_to category '{reassign_to}'")
            cats.pop(code_u, None)

            # Reassign in-memory party_categories, txn_overrides, manual_transactions, and raw_transactions
            pcats = ws.state.get("party_categories") or {}
            for p_name, p_cat in list(pcats.items()):
                if str(p_cat).strip().upper() == code_u:
                    pcats[p_name] = reassign_to
            for ov in (ws.state.get("txn_overrides") or {}).values():
                if str(ov.get("entity_group") or "").strip().upper() == code_u:
                    ov["entity_group"] = reassign_to
            for m in (ws.state.get("manual_transactions") or []):
                if str(m.get("entity_group") or "").strip().upper() == code_u:
                    m["entity_group"] = reassign_to
            for st in ws.statements:
                for raw in st.transactions:
                    if str(raw.assigned_category or "").strip().upper() == code_u:
                        raw.assigned_category = reassign_to

            if ws.store is not None:
                ws.store.delete_category(code_u, reassign_to=reassign_to)
            ws.invalidate_cache(full=True)
            res: dict = {"ok": True, "deleted": code_u, "reassign_to": reassign_to}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.post("/api/party/category")
    def api_party_category():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        parties_in = data.get("parties")
        if isinstance(parties_in, list):
            parties = [str(p).strip().upper() for p in parties_in if str(p).strip()]
        else:
            single = str(data.get("party") or "").strip().upper()
            parties = [single] if single else []
        if not parties:
            return _json_error(400, "party or parties is required")
        category_code = str(data.get("category_code") or "").strip().upper()
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            valid_codes = {c["code"] for c in get_category_definitions(ws.state)}
            if category_code and category_code not in valid_codes:
                return _json_error(400, f"Unknown category '{category_code}'")
            pcats = ws.state.setdefault("party_categories", {})
            prev_map = {
                p: (_dominant_party_category(ws, p) or pcats.get(p, ""))
                for p in parties
            }
            if category_code:
                _explicit_update_party_category(ws, parties, category_code)
            for p in parties:
                if category_code:
                    pcats[p] = category_code
                else:
                    pcats.pop(p, None)
            if ws.store is not None:
                ws.store.bulk_set_party_categories(parties, category_code)
            ws.invalidate_cache(full=True)
            res: dict = {"ok": True, "parties": parties, "category_code": category_code, "previous": prev_map}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.post("/api/party/rename")
    def api_party_rename():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        old_name = str(data.get("old_name") or "").strip().upper()
        new_name = str(data.get("new_name") or "").strip().upper()
        if not old_name or not new_name:
            return _json_error(400, "old_name and new_name are required")
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            if old_name != new_name:
                _explicit_update_party_and_category(ws, [old_name], new_name, adopt_existing_category=True)
                _apply_safe_alias_mapping(ws, [old_name], new_name)
                _rename_override_parties(ws, [old_name], new_name)

                # Carry over remark and remove stale old_name remark
                remarks = ws.state.setdefault("party_remarks", {})
                if old_name in remarks:
                    old_rem = remarks.pop(old_name)
                    if new_name not in remarks and old_rem:
                        remarks[new_name] = old_rem
                        if ws.store is not None:
                            ws.store.set_party_remark(new_name, old_rem)
                    if ws.store is not None:
                        ws.store.set_party_remark(old_name, "")

                # Carry over category metadata if canonical doesn't have one and always delete old_name
                pcats = ws.state.setdefault("party_categories", {})
                if old_name in pcats:
                    old_cat = pcats.pop(old_name)
                    if new_name not in pcats:
                        pcats[new_name] = old_cat
                    if ws.store is not None:
                        ws.store.rename_party_category_key(old_name, new_name)

                ws.invalidate_cache(full=True)
            res: dict = {"ok": True, "old_name": old_name, "new_name": new_name}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.post("/api/transaction/override")
    def api_txn_override():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        txn_id = str(data.get("txn_id") or "").strip()
        if not txn_id:
            return _json_error(400, "txn_id is required")

        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        is_reset = bool(data.get("reset", False))

        with ws.lock:
            all_txns = ws.get_cleaned_transactions(include_duplicates=True)
            target_txn = next((t for t in all_txns if t.txn_id == txn_id), None)
            manual_list = ws.state.setdefault("manual_transactions", [])
            manual_entry = next((m for m in manual_list if m.get("txn_id") == txn_id), None)
            if target_txn is None and manual_entry is None:
                return _json_error(404, f"Transaction '{txn_id}' not found")

            if is_reset:
                (ws.state.get("txn_overrides") or {}).pop(txn_id, None)
                if ws.store is not None:
                    ws.store.set_txn_override(txn_id, None)
                # Restore clean default classification for this single raw row
                default_home = (ws.state.get("home_branch") or ws.profile.get("default_home_branch") or "SHILLONG").upper()
                acct_homes = ws.profile.get("account_home_branches") or {}
                holder_aliases = ws._get_holder_aliases()
                known_accounts = {s.metadata.account_no for s in ws.statements if s.metadata.account_no}
                stmt_modes = ws.state.get("statement_modes") or {}
                for st in ws.statements:
                    eff_meta = ws._effective_metadata(st)
                    st_home = acct_homes.get(eff_meta.account_no) or eff_meta.home_branch or default_home
                    mode_cfg = stmt_modes.get(st.metadata.source_file) or {}
                    swap_dr_cr = bool(mode_cfg.get("swap_dr_cr", False))
                    for raw in st.transactions:
                        if raw.txn_id == txn_id:
                            raw_in = replace(
                                raw,
                                withdrawal=raw.deposit if swap_dr_cr else raw.withdrawal,
                                deposit=raw.withdrawal if swap_dr_cr else raw.deposit,
                                account_type=eff_meta.account_type,
                                account_label=eff_meta.account_label,
                            )
                            cleaned_def = classify_transaction(
                                raw_in,
                                home_branch=st_home,
                                account_holder=holder_aliases,
                                known_accounts=known_accounts,
                            )
                            raw.assigned_category = str(cleaned_def.entity_group or "THIRD_PARTY").strip().upper()
                            raw.assigned_party = str(cleaned_def.raw_party or "").strip().upper()
                            raw.category_locked = False
                            raw.party_locked = False
                            if ws.store is not None:
                                ws.store.freeze_raw_transaction_assignments(
                                    [(raw.assigned_category, raw.assigned_party, 0, 0, raw.txn_id)]
                                )
                            break
                if target_txn and target_txn.is_first_row_in_statement and bool(data.get("reset_opening", True)):
                    (ws.state.get("statement_opening_overrides") or {}).pop(target_txn.source_file, None)
                    if ws.store is not None:
                        ws.store.set_statement_opening_override(target_txn.source_file, None)
                ws.invalidate_cache(full=True)
                res: dict = {"ok": True, "reset": True}
                if include_state:
                    res["state"] = _build_state_payload(ws, params)
                response.content_type = "application/json; charset=utf-8"
                return json.dumps(res, ensure_ascii=False)

            has_party = "party_name" in data
            has_group = "entity_group" in data
            has_remark = "remark" in data
            party_name = str(data.get("party_name") or "").strip().upper()
            entity_group = str(data.get("entity_group") or "").strip().upper()
            if has_group and entity_group:
                valid_codes = {c["code"] for c in get_category_definitions(ws.state)}
                if entity_group not in valid_codes:
                    return _json_error(400, f"Unknown category '{entity_group}'")
            remark = str(data.get("remark") or "").strip()
            apply_all_raw = bool(data.get("apply_to_all_raw", False))
            raw_party = str(data.get("raw_party") or (target_txn.raw_party if target_txn else "")).strip().upper()

            txn_type = str(data.get("txn_type") or "").strip().upper()
            amount_raw = data.get("amount")
            has_recalc = "recalc_balance" in data
            has_cascade = "cascade_balance" in data
            recalc_balance = bool(data.get("recalc_balance", False))
            cascade_balance = bool(data.get("cascade_balance", False))

            def _apply_all_raw_sync(eff_party_val: str) -> None:
                if not (apply_all_raw and raw_party and eff_party_val and raw_party != eff_party_val):
                    return
                _apply_safe_alias_mapping(ws, [raw_party], eff_party_val)
                raw_match_ids = {
                    t.txn_id for t in all_txns if str(t.raw_party or "").strip().upper() == raw_party
                }
                if raw_match_ids:
                    for st in ws.statements:
                        for raw in st.transactions:
                            if raw.txn_id in raw_match_ids:
                                raw.assigned_party = eff_party_val
                                raw.party_locked = True
                    ovs_all = ws.state.get("txn_overrides") or {}
                    for tid in raw_match_ids:
                        if tid in ovs_all and str(ovs_all[tid].get("party_name") or "").strip():
                            ovs_all[tid]["party_name"] = eff_party_val
                    for m_row in manual_list:
                        if m_row.get("txn_id") in raw_match_ids:
                            m_row["party_name"] = eff_party_val
                            if ws.store is not None:
                                ws.store.upsert_manual_transaction(m_row)
                    if ws.store is not None:
                        ws.store.update_txn_party_bulk(raw_match_ids, eff_party_val, new_category=None, lock_party=True)

            # If editing a manually added row, update its manual_transactions record directly
            if manual_entry is not None:
                if "particulars" in data:
                    part_val = str(data.get("particulars") or "").strip()
                    if not part_val:
                        return _json_error(400, "particulars cannot be empty")
                    manual_entry["particulars"] = part_val
                if data.get("date"):
                    try:
                        d_parsed = datetime.strptime(str(data["date"]).strip(), "%Y-%m-%d").date()
                        manual_entry["date"] = d_parsed.isoformat()
                    except ValueError:
                        return _json_error(400, "Invalid date format (expected YYYY-MM-DD)")
                if "chq_no" in data:
                    manual_entry["chq_no"] = str(data.get("chq_no") or "").strip()
                has_amt_edit = bool(txn_type or (amount_raw is not None and str(amount_raw).strip() != ""))
                if has_amt_edit:
                    if txn_type not in ("WITHDRAWAL", "DEPOSIT"):
                        return _json_error(400, "txn_type must be WITHDRAWAL or DEPOSIT")
                    amt_dec = _parse_money_input(amount_raw)
                    if amt_dec is None or amt_dec < Decimal("0.00"):
                        return _json_error(400, "Invalid amount")
                    if txn_type == "DEPOSIT":
                        manual_entry["deposit"] = str(amt_dec)
                        manual_entry["withdrawal"] = "0.00"
                    else:
                        manual_entry["withdrawal"] = str(amt_dec)
                        manual_entry["deposit"] = "0.00"
                if has_party:
                    manual_entry["party_name"] = party_name
                if has_group:
                    manual_entry["entity_group"] = entity_group
                if has_remark:
                    manual_entry["remark"] = remark
                if has_recalc:
                    manual_entry["recalc_balance"] = recalc_balance
                elif has_amt_edit:
                    manual_entry["recalc_balance"] = True
                if has_cascade:
                    manual_entry["cascade_balance"] = cascade_balance
                _apply_all_raw_sync(str(manual_entry.get("party_name") or "").strip().upper())
                if ws.store is not None:
                    ws.store.upsert_manual_transaction(manual_entry)
                    ws.store.set_txn_override(txn_id, None)
                (ws.state.get("txn_overrides") or {}).pop(txn_id, None)
                ws.invalidate_cache(full=True)
                res = {"ok": True}
                if include_state:
                    res["state"] = _build_state_payload(ws, params)
                response.content_type = "application/json; charset=utf-8"
                return json.dumps(res, ensure_ascii=False)

            prev_ov = (ws.state.get("txn_overrides") or {}).get(txn_id) or {}
            ov_entry: dict = {
                "party_name": party_name if has_party else str(prev_ov.get("party_name") or "").strip().upper(),
                "entity_group": entity_group if has_group else str(prev_ov.get("entity_group") or "").strip().upper(),
                "remark": remark if has_remark else str(prev_ov.get("remark") or ""),
            }
            if "particulars" in data:
                part_val = str(data.get("particulars") or "").strip()
                orig_p = target_txn.original_particulars if target_txn else ""
                if part_val and part_val != orig_p:
                    ov_entry["particulars"] = part_val
            elif prev_ov.get("particulars"):
                ov_entry["particulars"] = prev_ov["particulars"]

            has_amt_edit = bool(txn_type or (amount_raw is not None and str(amount_raw).strip() != ""))
            if has_amt_edit:
                if txn_type not in ("WITHDRAWAL", "DEPOSIT"):
                    return _json_error(400, "txn_type must be WITHDRAWAL or DEPOSIT")
                amt_dec = _parse_money_input(amount_raw)
                if amt_dec is None or amt_dec < Decimal("0.00"):
                    return _json_error(400, "Invalid amount")
                ov_entry["txn_type"] = txn_type
                ov_entry["amount"] = str(amt_dec)
                ov_entry["recalc_balance"] = recalc_balance if has_recalc else True
                if has_cascade:
                    if cascade_balance:
                        ov_entry["cascade_balance"] = True
                elif prev_ov.get("cascade_balance"):
                    ov_entry["cascade_balance"] = True
            else:
                if prev_ov.get("txn_type"):
                    ov_entry["txn_type"] = prev_ov["txn_type"]
                if prev_ov.get("amount"):
                    ov_entry["amount"] = prev_ov["amount"]
                if has_recalc:
                    if recalc_balance:
                        ov_entry["recalc_balance"] = True
                elif prev_ov.get("recalc_balance"):
                    ov_entry["recalc_balance"] = True
                if has_cascade:
                    if cascade_balance:
                        ov_entry["cascade_balance"] = True
                elif prev_ov.get("cascade_balance"):
                    ov_entry["cascade_balance"] = True

            if "opening_balance" in data and target_txn and target_txn.is_first_row_in_statement:
                ob_raw = str(data.get("opening_balance") or "").strip()
                if ob_raw == "":
                    (ws.state.get("statement_opening_overrides") or {}).pop(target_txn.source_file, None)
                    if ws.store is not None:
                        ws.store.set_statement_opening_override(target_txn.source_file, None)
                else:
                    ob_dec = _parse_money_input(ob_raw)
                    if ob_dec is None:
                        return _json_error(400, "Invalid opening_balance")
                    ws.state.setdefault("statement_opening_overrides", {})[target_txn.source_file] = str(ob_dec)
                    if ws.store is not None:
                        ws.store.set_statement_opening_override(target_txn.source_file, str(ob_dec))

            _apply_all_raw_sync(ov_entry["party_name"])

            # Persist explicit frozen category / party onto raw_transactions as well
            if has_group and entity_group:
                for st in ws.statements:
                    for raw in st.transactions:
                        if raw.txn_id == txn_id:
                            raw.assigned_category = entity_group
                            raw.category_locked = True
                if ws.store is not None:
                    ws.store.update_txn_category_bulk([txn_id], entity_group, lock=True)
            if has_party and party_name:
                for st in ws.statements:
                    for raw in st.transactions:
                        if raw.txn_id == txn_id:
                            raw.assigned_party = party_name
                            raw.party_locked = True
                if ws.store is not None:
                    ws.store.update_txn_party_bulk([txn_id], party_name, new_category=None, lock_party=True)

            ws.state.setdefault("txn_overrides", {})[txn_id] = ov_entry
            if ws.store is not None:
                ws.store.set_txn_override(txn_id, ov_entry)
            ws.invalidate_cache(full=True)

            res = {"ok": True}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.get("/api/statement/rows")
    def api_statement_rows():
        fn = Path(str(request.query.get("file") or "")).name
        if not fn:
            return HTTPResponse(status=400, body=json.dumps({"error": "file is required"}))
        with ws.lock:
            all_txns = ws.get_cleaned_transactions(include_duplicates=True)
            rows = [t for t in all_txns if t.source_file == fn]
            rows.sort(key=lambda t: (t.stmt_seq, t.page_no, t.row_idx))
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(
                {
                    "source_file": fn,
                    "rows": [
                        {
                            "txn_id": t.txn_id,
                            "date": t.date.isoformat(),
                            "date_display": t.date.strftime("%d-%m-%Y"),
                            "page_no": t.page_no,
                            "row_idx": t.row_idx,
                            "stmt_seq": t.stmt_seq,
                            "particulars": t.particulars,
                            "withdrawal": float(t.withdrawal),
                            "deposit": float(t.deposit),
                            "balance": float(t.balance) if t.balance is not None else None,
                            "has_balance_mismatch": t.has_balance_mismatch,
                            "is_manual_row": t.is_manual_row,
                        }
                        for t in rows
                    ],
                },
                ensure_ascii=False,
            )

    @app.post("/api/transaction/add")
    def api_txn_add():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        source_file = _safe_statement_name(str(data.get("source_file") or ""))
        date_raw = str(data.get("date") or "").strip()
        particulars = str(data.get("particulars") or "").strip()
        txn_type = str(data.get("txn_type") or "").strip().upper()
        amount_raw = data.get("amount")
        if not source_file or not particulars or not date_raw:
            return _json_error(400, "source_file, date, and particulars are required")
        try:
            txn_date = datetime.strptime(date_raw, "%Y-%m-%d").date()
        except ValueError:
            return _json_error(400, "Invalid date format (expected YYYY-MM-DD)")
        if txn_type not in ("WITHDRAWAL", "DEPOSIT"):
            return _json_error(400, "txn_type must be WITHDRAWAL or DEPOSIT")
        amt_dec = _parse_money_input(amount_raw)
        if amt_dec is None or amt_dec < Decimal("0.00"):
            return _json_error(400, "Invalid amount")

        recalc_balance = bool(data.get("recalc_balance", True))
        bal_str: str | None = None
        bal_type = "Cr"
        if not recalc_balance:
            bal_dec = _parse_money_input(data.get("balance"))
            if bal_dec is None:
                return _json_error(400, "Valid balance is required when auto-calculate is off")
            bal_str = str(bal_dec)
            bal_type = "Dr" if bal_dec < Decimal("0.00") else "Cr"

        entity_group_u = str(data.get("entity_group") or "").strip().upper()
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}

        with ws.lock:
            if entity_group_u:
                valid_codes = {c["code"] for c in get_category_definitions(ws.state)}
                if entity_group_u not in valid_codes:
                    return _json_error(400, f"Unknown category '{entity_group_u}'")
            target_st = next((s for s in ws.statements if s.metadata.source_file == source_file), None)
            if target_st is None:
                return _json_error(404, f"Statement '{source_file}' not found")

            txn_id = f"manual_{uuid.uuid4().hex[:12]}"
            entry = {
                "txn_id": txn_id,
                "source_file": source_file,
                "date": txn_date.isoformat(),
                "particulars": particulars,
                "chq_no": str(data.get("chq_no") or "").strip(),
                "withdrawal": str(amt_dec) if txn_type == "WITHDRAWAL" else "0.00",
                "deposit": str(amt_dec) if txn_type == "DEPOSIT" else "0.00",
                "balance": bal_str,
                "balance_type": bal_type,
                "page_no": 1,
                "insert_after_txn_id": str(data.get("insert_after_txn_id") or "").strip(),
                "party_name": str(data.get("party_name") or "").strip().upper(),
                "entity_group": entity_group_u,
                "remark": str(data.get("remark") or "").strip(),
                "recalc_balance": recalc_balance,
                "cascade_balance": bool(data.get("cascade_balance", False)),
            }
            ws.state.setdefault("manual_transactions", []).append(entry)
            if ws.store is not None:
                ws.store.upsert_manual_transaction(entry)
            ws.invalidate_cache(full=True)

            res: dict = {"ok": True, "txn_id": txn_id}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.delete("/api/transaction/manual/<txn_id>")
    def api_txn_delete_manual(txn_id):
        tid = str(txn_id or "").strip()
        if not tid:
            return HTTPResponse(status=400, body=json.dumps({"error": "txn_id is required"}))
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            manual_list = ws.state.get("manual_transactions") or []
            if not any(m.get("txn_id") == tid for m in manual_list):
                return HTTPResponse(status=404, body=json.dumps({"error": f"Manual transaction '{tid}' not found"}))
            ws.state["manual_transactions"] = [m for m in manual_list if m.get("txn_id") != tid]
            (ws.state.get("txn_overrides") or {}).pop(tid, None)
            if ws.store is not None:
                ws.store.delete_manual_transaction(tid)
            ws.invalidate_cache(full=True)

            res: dict = {"ok": True, "deleted": tid}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.post("/api/settings/home-branch")
    def api_home_branch():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        branch = str(data.get("home_branch") or "").strip().upper()
        acct_no = str(data.get("account_no") or "").strip()
        if not branch:
            return _json_error(400, "home_branch is required")
        with ws.lock:
            if not ws.client_id:
                return _json_error(400, "No active client")
            if acct_no:
                acct_map = dict(ws.profile.get("account_home_branches") or {})
                acct_map[acct_no] = branch
                ws.profile = ws.cm.update_client(ws.client_id, {"account_home_branches": acct_map})
            else:
                ws.state["home_branch"] = branch
                if ws.store is not None:
                    ws.store.set_setting("home_branch", branch)
                ws.profile = ws.cm.update_client(ws.client_id, {"default_home_branch": branch})

            # Explicitly update unlocked Cash Deposit rows for affected account(s)
            default_home = (ws.state.get("home_branch") or ws.profile.get("default_home_branch") or "SHILLONG").upper()
            acct_homes = ws.profile.get("account_home_branches") or {}
            holder_aliases = ws._get_holder_aliases()
            known_accounts = {s.metadata.account_no for s in ws.statements if s.metadata.account_no}
            stmt_modes = ws.state.get("statement_modes") or {}
            txn_overrides = ws.state.get("txn_overrides") or {}
            updates: list[tuple[str, str]] = []
            for st in ws.statements:
                eff_meta = ws._effective_metadata(st)
                if acct_no and eff_meta.account_no != acct_no and st.metadata.account_no != acct_no:
                    continue
                eff_home = acct_homes.get(eff_meta.account_no) or default_home
                mode_cfg = stmt_modes.get(st.metadata.source_file) or {}
                swap_dr_cr = bool(mode_cfg.get("swap_dr_cr", False))
                for raw in st.transactions:
                    if raw.category_locked:
                        continue
                    cur_cat = str(raw.assigned_category or "").strip().upper()
                    if cur_cat not in ("CASH_HOME_BRANCH", "CASH_OTHER_BRANCH"):
                        continue
                    ov = txn_overrides.get(raw.txn_id) or {}
                    eff_part = str(ov.get("particulars") or "").strip()
                    raw_in = replace(
                        raw,
                        particulars=eff_part if (eff_part and eff_part != raw.particulars) else raw.particulars,
                        withdrawal=raw.deposit if swap_dr_cr else raw.withdrawal,
                        deposit=raw.withdrawal if swap_dr_cr else raw.deposit,
                        account_type=eff_meta.account_type,
                        account_label=eff_meta.account_label,
                    )
                    c = classify_transaction(
                        raw_in,
                        home_branch=eff_home,
                        account_holder=holder_aliases,
                        known_accounts=known_accounts,
                    )
                    if c.channel == "CASH DEPOSIT" and c.cash_branch:
                        new_cat = "CASH_HOME_BRANCH" if _is_home_branch(c.cash_branch, eff_home) else "CASH_OTHER_BRANCH"
                        if new_cat != cur_cat:
                            raw.assigned_category = new_cat
                            updates.append((raw.txn_id, new_cat))
            if updates and ws.store is not None:
                ws.store.update_cash_deposit_home_branch_categories(updates)
            ws.invalidate_cache(full=True)
        return {"ok": True, "home_branch": branch, "updated_cash_rows": len(updates)}

    @app.post("/api/settings/dedup")
    def api_toggle_dedup():
        data = request.json or {}
        enabled = bool(data.get("enabled", True))
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            ws.state["deduplicate_overlaps"] = enabled
            if ws.store is not None:
                ws.store.set_setting("deduplicate_overlaps", "1" if enabled else "0")
            ws.invalidate_cache(full=True)
            res: dict = {"ok": True, "deduplicate_overlaps": enabled}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.post("/api/settings/auto-merge")
    def api_toggle_auto_merge():
        data = request.json or {}
        enabled = bool(data.get("enabled", True))
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        with ws.lock:
            ws.state["auto_merge_on_import"] = enabled
            if ws.store is not None:
                ws.store.set_setting("auto_merge_on_import", "1" if enabled else "0")
            ws._suggestions_cache = None
            res: dict = {"ok": True, "auto_merge_on_import": enabled}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.post("/api/statement/mode")
    def api_statement_mode():
        data = request.json or {}
        source_file = Path(str(data.get("source_file") or "")).name
        if not source_file:
            return HTTPResponse(status=400, body=json.dumps({"error": "source_file is required"}))

        bal_mode = str(data.get("balance_mode") or "auto").strip().lower()
        if bal_mode not in ("auto", "standard", "liability_positive"):
            return HTTPResponse(status=400, body=json.dumps({"error": "Invalid balance_mode"}))

        acct_type = str(data.get("account_type") or "").strip().upper()
        if acct_type not in ("", "SAVINGS", "CURRENT", "CC", "OD", "LOAN"):
            return HTTPResponse(status=400, body=json.dumps({"error": "Invalid account_type"}))

        swap_dr_cr = bool(data.get("swap_dr_cr", False))
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}

        with ws.lock:
            if not any(s.metadata.source_file == source_file for s in ws.statements):
                return HTTPResponse(status=404, body=json.dumps({"error": f"Statement '{source_file}' not found"}))

            modes = dict(ws.state.get("statement_modes") or {})
            if bal_mode == "auto" and not swap_dr_cr and not acct_type:
                modes.pop(source_file, None)
            else:
                modes[source_file] = {
                    "balance_mode": bal_mode,
                    "swap_dr_cr": swap_dr_cr,
                    "account_type": acct_type,
                }
            ws.state["statement_modes"] = modes
            if ws.store is not None:
                ws.store.set_setting("statement_modes", json.dumps(modes, ensure_ascii=False))
            ws.invalidate_cache(full=True)

            res: dict = {"ok": True, "source_file": source_file, "mode": modes.get(source_file) or {"balance_mode": "auto", "swap_dr_cr": False, "account_type": ""}}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.get("/api/statement/manual/<source_file>")
    def api_get_manual_statement(source_file):
        safe_name = _safe_statement_name(urllib.parse.unquote(source_file))
        with ws.lock:
            st = next((s for s in ws.statements if s.metadata.source_file == safe_name), None)
            if st is None or st.metadata.parser_used != "manual_entry":
                return HTTPResponse(status=404, body=json.dumps({"error": f"Manual statement '{safe_name}' not found"}))
            mode_cfg = (ws.state.get("statement_modes") or {}).get(safe_name) or {}
            response.content_type = "application/json; charset=utf-8"
            return json.dumps({"ok": True, "statement": _manual_statement_to_payload(st, mode_cfg)}, ensure_ascii=False)

    @app.post("/api/statement/manual")
    def api_create_manual_statement():
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}

        with ws.lock:
            if not ws.client_id:
                return _json_error(400, "No active client")
            default_home = ws.state.get("home_branch") or ws.profile.get("default_home_branch") or "SHILLONG"
            try:
                parsed, bal_mode = _build_manual_parsed_statement(data, default_home)
            except ValueError as exc:
                return _json_error(400, str(exc))

            src = parsed.metadata.source_file
            if any(s.metadata.source_file == src for s in ws.statements):
                return _json_error(409, f"A statement named '{src}' already exists")

            modes = dict(ws.state.get("statement_modes") or {})
            if bal_mode != "auto":
                modes[src] = {"balance_mode": bal_mode, "swap_dr_cr": False, "account_type": ""}
                ws.state["statement_modes"] = modes
                if ws.store is not None:
                    ws.store.set_setting("statement_modes", json.dumps(modes, ensure_ascii=False))

            ws._freeze_statement_initial_assignments(parsed)
            if ws.store is not None:
                ws.store.upsert_statement(parsed, "MANUAL", 0, 0, "MANUAL", auto_merged_at="MANUAL")
            ws.statements.append(parsed)
            ws.invalidate_cache(full=True)

            res: dict = {"ok": True, "source_file": src}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    @app.put("/api/statement/manual/<source_file>")
    def api_update_manual_statement(source_file):
        old_name = _safe_statement_name(urllib.parse.unquote(source_file))
        try:
            data = _json_body()
        except ValueError as exc:
            return _json_error(400, str(exc))
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}

        with ws.lock:
            if not ws.client_id:
                return _json_error(400, "No active client")
            default_home = ws.state.get("home_branch") or ws.profile.get("default_home_branch") or "SHILLONG"
            try:
                parsed, bal_mode = _build_manual_parsed_statement(data, default_home)
            except ValueError as exc:
                return _json_error(400, str(exc))

            new_name = parsed.metadata.source_file
            existing = next((s for s in ws.statements if s.metadata.source_file == old_name), None)
            if existing is None or existing.metadata.parser_used != "manual_entry":
                return _json_error(404, f"Manual statement '{old_name}' not found")

            if new_name != old_name and any(s.metadata.source_file == new_name for s in ws.statements):
                return _json_error(409, f"A statement named '{new_name}' already exists")

            prev_assignments = {
                r.txn_id: (r.assigned_category, r.assigned_party, r.category_locked, r.party_locked)
                for r in existing.transactions
                if r.assigned_category or r.assigned_party
            }
            prev_by_row_idx = {
                r.row_idx: (r.txn_id, r.assigned_category, r.assigned_party, r.category_locked, r.party_locked)
                for r in existing.transactions
                if r.assigned_category or r.assigned_party
            }

            if new_name != old_name:
                if ws.store is not None:
                    ws.store.rename_statement(old_name, new_name)
                ws.state["excluded_files"] = [
                    new_name if x == old_name else x for x in (ws.state.get("excluded_files") or [])
                ]
                for m in (ws.state.get("manual_transactions") or []):
                    if m.get("source_file") == old_name:
                        m["source_file"] = new_name
                ob_ovs = ws.state.get("statement_opening_overrides") or {}
                if old_name in ob_ovs:
                    ob_ovs[new_name] = ob_ovs.pop(old_name)
                modes = dict(ws.state.get("statement_modes") or {})
                if old_name in modes:
                    modes[new_name] = modes.pop(old_name)
                    ws.state["statement_modes"] = modes

            # Clear stale statement_opening_overrides when user explicitly saves Opening Balance in the builder
            ob_ovs = ws.state.get("statement_opening_overrides") or {}
            if new_name in ob_ovs:
                ob_ovs.pop(new_name, None)
                if ws.store is not None:
                    ws.store.set_statement_opening_override(new_name, None)

            modes = dict(ws.state.get("statement_modes") or {})
            prev_cfg = modes.get(new_name) or {}
            if bal_mode == "auto" and not prev_cfg.get("swap_dr_cr") and not prev_cfg.get("account_type"):
                modes.pop(new_name, None)
            else:
                modes[new_name] = {
                    "balance_mode": bal_mode,
                    "swap_dr_cr": bool(prev_cfg.get("swap_dr_cr", False)),
                    "account_type": str(prev_cfg.get("account_type") or ""),
                }
            ws.state["statement_modes"] = modes
            ws._freeze_statement_initial_assignments(parsed)
            txn_ovs = ws.state.setdefault("txn_overrides", {})
            new_txn_ids = {r.txn_id for r in parsed.transactions}
            old_to_new_id: dict[str, str] = {}
            for raw in parsed.transactions:
                prev = prev_assignments.get(raw.txn_id)
                if prev is not None:
                    raw.assigned_category, raw.assigned_party, raw.category_locked, raw.party_locked = prev
                elif new_name != old_name:
                    by_idx = prev_by_row_idx.get(raw.row_idx)
                    if by_idx is not None:
                        old_tid, p_cat, p_party, p_cl, p_pl = by_idx
                        raw.assigned_category, raw.assigned_party, raw.category_locked, raw.party_locked = (
                            p_cat,
                            p_party,
                            p_cl,
                            p_pl,
                        )
                        if old_tid != raw.txn_id:
                            old_to_new_id[old_tid] = raw.txn_id

            if new_name != old_name:
                old_ids = {r.txn_id for r in existing.transactions}
                for old_tid, new_tid in old_to_new_id.items():
                    if old_tid in txn_ovs:
                        ov = txn_ovs.pop(old_tid)
                        if new_tid not in txn_ovs:
                            txn_ovs[new_tid] = ov
                            if ws.store is not None:
                                ws.store.set_txn_override(new_tid, ov)
                        if ws.store is not None:
                            ws.store.set_txn_override(old_tid, None)
                for old_tid in old_ids - new_txn_ids:
                    if old_tid in txn_ovs:
                        txn_ovs.pop(old_tid, None)
                        if ws.store is not None:
                            ws.store.set_txn_override(old_tid, None)

            if ws.store is not None:
                ws.store.set_setting("statement_modes", json.dumps(modes, ensure_ascii=False))
                ws.store.upsert_statement(parsed, "MANUAL", 0, 0, "MANUAL", auto_merged_at="MANUAL")

            ws.statements = [
                s for s in ws.statements if s.metadata.source_file not in (old_name, new_name)
            ] + [parsed]
            ws.invalidate_cache(full=True)

            res: dict = {"ok": True, "source_file": new_name}
            if include_state:
                res["state"] = _build_state_payload(ws, params)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(res, ensure_ascii=False)

    # --- Exports (Excel, PDF, CSV) ---
    def _safe_ascii_filename_part(text: str, fallback: str = "Report", max_len: int = 36) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(text or "")).strip("._-")[:max_len]
        return cleaned or fallback

    def _export_balance_scope_txns(all_txns, params: dict):
        scope_params = {
            **params,
            "party_mode": "ALL",
            "search": "",
            "exclude_self": False,
            "exclude_categories": [],
            "include_categories": [],
            "amount_op": "",
            "amount_val": "",
            "amount_max": "",
            "party_name": "",
        }
        return filter_transactions(all_txns, **scope_params)

    @app.get("/api/export/excel")
    def api_export_excel():
        with ws.lock:
            params = _extract_filter_params(request.query)
            all_txns = ws.get_cleaned_transactions()
            filtered = filter_transactions(all_txns, **params)
            scope_txns = _export_balance_scope_txns(all_txns, params)
            yc_all = filter_transactions(all_txns, **_non_date_filter_params(params))
            cat_labels = get_category_labels(ws.state)
            filter_desc = describe_filter(**params, category_labels=cat_labels)
            xlsx_bytes = export_full_workbook(
                filtered_txns=filtered,
                all_txns=yc_all,
                statements=ws.get_effective_statements(),
                state=ws.state,
                filter_desc=filter_desc,
                balance_txns=scope_txns,
            )
        cname = _safe_ascii_filename_part(ws.profile.get("name") or "Cleaned", "Cleaned", 30)
        response.content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        response.headers["Content-Disposition"] = f'attachment; filename="{cname}_Bank_Statements.xlsx"'
        return xlsx_bytes

    @app.get("/api/export/pdf")
    def api_export_pdf():
        with ws.lock:
            params = _extract_filter_params(request.query)
            all_txns = ws.get_cleaned_transactions()
            filtered = filter_transactions(all_txns, **params)
            scope_txns = _export_balance_scope_txns(all_txns, params)
            yc_all = filter_transactions(all_txns, **_non_date_filter_params(params))
            cat_labels = get_category_labels(ws.state)
            filter_desc = describe_filter(**params, category_labels=cat_labels)
            pdf_bytes = export_full_pdf(
                filtered_txns=filtered,
                all_txns=yc_all,
                statements=ws.get_effective_statements(),
                state=ws.state,
                client_profile=ws.profile,
                filter_desc=filter_desc,
                balance_txns=scope_txns,
            )
        cname = _safe_ascii_filename_part(ws.profile.get("name") or "Client", "Report", 30)
        response.content_type = "application/pdf"
        response.headers["Content-Disposition"] = f'attachment; filename="{cname}_Reconciliation_Report.pdf"'
        return pdf_bytes

    @app.get("/api/export/csv")
    def api_export_csv():
        dataset = (request.query.get("dataset") or "ledger").strip()
        party = (request.query.get("party") or "").strip().upper()
        group_by = (request.query.get("group_by") or "none").strip()
        with ws.lock:
            params = _extract_filter_params(request.query)
            all_txns = ws.get_cleaned_transactions()
            filtered = filter_transactions(all_txns, **params)
            scope_txns = _export_balance_scope_txns(all_txns, params)
            yc_all = filter_transactions(all_txns, **_non_date_filter_params(params))
            fname, csv_bytes = export_csv_dataset(
                dataset=dataset,
                filtered_txns=filtered,
                all_txns=yc_all,
                state=ws.state,
                party_name=party,
                group_by=group_by,
                balance_txns=scope_txns,
            )
        response.content_type = "text/csv; charset=utf-8"
        response.headers["Content-Disposition"] = f'attachment; filename="{_safe_ascii_filename_part(fname, "export.csv", 60)}"'
        return csv_bytes

    @app.get("/api/export/party")
    def api_export_party():
        party = (request.query.get("party") or "").strip().upper()
        fmt = (request.query.get("format") or "xlsx").strip().lower()
        group_by = (request.query.get("group_by") or "none").strip().lower()
        with ws.lock:
            params = _extract_filter_params(request.query)
            all_txns = ws.get_cleaned_transactions()
            filtered = filter_transactions(all_txns, **params)
            cat_labels = get_category_labels(ws.state)
            tally_groups = get_party_tally_groups(ws.state)
            filter_desc = describe_filter(**params, category_labels=cat_labels)
            if fmt == "csv":
                fname, data_bytes = export_csv_dataset(
                    dataset="party_detail",
                    filtered_txns=filtered,
                    all_txns=all_txns,
                    state=ws.state,
                    party_name=party,
                    group_by=group_by,
                )
                response.content_type = "text/csv; charset=utf-8"
                response.headers["Content-Disposition"] = f'attachment; filename="{_safe_ascii_filename_part(fname, "party.csv", 60)}"'
                return data_bytes

            party_rows = [
                t for t in filtered
                if t.party_name.strip().upper() == party and t.entity_group in tally_groups
            ]
            if not party_rows:
                party_rows = [t for t in filtered if t.party_name.strip().upper() == party]
            if not party_rows:
                return HTTPResponse(status=404, body="Party not found in active filter scope")
            match = build_party_tallies(
                party_rows,
                ws.state.get("party_remarks") or {},
                include_transactions=True,
                include_period_breakdowns=True,
                category_labels=cat_labels,
                party_tally_groups={t.entity_group for t in party_rows},
            )[0]
            safe_name = _safe_ascii_filename_part(party, "Party", 40)

            if fmt == "pdf":
                pdf_bytes = export_party_pdf(match, ws.profile, filter_desc=filter_desc, group_by=group_by)
                response.content_type = "application/pdf"
                response.headers["Content-Disposition"] = f'attachment; filename="{safe_name}_Statement.pdf"'
                return pdf_bytes

            xlsx_bytes = export_party_workbook(match, filter_desc=filter_desc, group_by=group_by)
            response.content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            response.headers["Content-Disposition"] = f'attachment; filename="{safe_name}_Statement.xlsx"'
            return xlsx_bytes

    # --- Portable Backup & Restore (Overwrite) ---
    @app.post("/api/backup/export")
    def api_backup_export():
        data = request.json or {}
        scope = str(data.get("scope") or "all").strip().lower()
        client_id = str(data.get("client_id") or "").strip()
        include_vault = bool(data.get("include_vault"))
        passphrase = str(data.get("passphrase") or "")
        bundle_linked = data.get("bundle_linked_folders")
        if bundle_linked is None:
            bundle_linked = True
        else:
            bundle_linked = bool(bundle_linked)

        with ws.lock:
            try:
                fname, zip_bytes = export_backup(
                    ws.cm,
                    scope=scope,
                    client_id=client_id or ws.client_id,
                    include_vault=include_vault,
                    passphrase=passphrase,
                    bundle_linked_folders=bundle_linked,
                )
            except ValueError as exc:
                return HTTPResponse(
                    status=400,
                    content_type="application/json; charset=utf-8",
                    body=json.dumps({"error": str(exc)}, ensure_ascii=False),
                )
            except Exception as exc:
                return HTTPResponse(
                    status=500,
                    content_type="application/json; charset=utf-8",
                    body=json.dumps({"error": f"Failed to export backup: {exc}"}, ensure_ascii=False),
                )
        response.content_type = "application/zip"
        response.headers["Content-Disposition"] = f'attachment; filename="{fname}"'
        return zip_bytes

    @app.post("/api/backup/inspect")
    def api_backup_inspect():
        upload = request.files.get("file")
        if upload is None:
            return _json_error(400, "No backup .zip file uploaded")
        if (request.content_length or 0) > _MAX_UPLOAD_BYTES:
            return _json_error(413, "Backup file exceeds maximum upload size (100 MB)")
        zip_bytes = upload.file.read(_MAX_UPLOAD_BYTES + 1)
        if len(zip_bytes) > _MAX_UPLOAD_BYTES:
            return _json_error(413, "Backup file exceeds maximum upload size (100 MB)")
        with ws.lock:
            try:
                info = inspect_backup(zip_bytes, ws.cm)
            except Exception as exc:
                return _json_error(400, str(exc))
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(info, ensure_ascii=False)

    @app.post("/api/backup/import")
    def api_backup_import():
        upload = request.files.get("file")
        if upload is None:
            return _json_error(400, "No backup .zip file uploaded")
        if (request.content_length or 0) > _MAX_UPLOAD_BYTES:
            return _json_error(413, "Backup file exceeds maximum upload size (100 MB)")
        mode = str(request.forms.get("mode") or "overwrite_matching").strip().lower()
        target_client_id = str(request.forms.get("target_client_id") or "").strip()
        passphrase = str(request.forms.get("passphrase") or "")
        skip_vault = str(request.forms.get("skip_vault") or "").strip().lower() in ("1", "true", "yes")
        include_state = _wants_state()
        params = _extract_filter_params(request.query) if include_state else {}
        zip_bytes = upload.file.read(_MAX_UPLOAD_BYTES + 1)
        if len(zip_bytes) > _MAX_UPLOAD_BYTES:
            return _json_error(413, "Backup file exceeds maximum upload size (100 MB)")

        with ws.lock:
            try:
                result = import_backup(
                    zip_bytes,
                    ws.cm,
                    mode=mode,
                    target_client_id=target_client_id,
                    passphrase=passphrase,
                    skip_vault=skip_vault,
                )
                ws.evict_client_cache()
                ws.client_id = ""
                ws.load_active_client(force_reload=True)
                result["active_client_id"] = ws.client_id
                if include_state:
                    result["state"] = _build_state_payload(ws, params)
            except ValueError as exc:
                return _json_error(400, str(exc))
            except Exception as exc:
                return _json_error(500, f"Failed to restore backup: {exc}")
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(result, ensure_ascii=False)

    return app


def create_workspace(
    data_dir: str | Path | None = None,
    seed_root_dir: str | Path | None = None,
    clean_start: bool = False,
    defer_load: bool = False,
    max_cached_clients: int = 2,
    require_client_pick: bool = False,
) -> ActiveWorkspace:
    cm = ClientManager(data_root=data_dir, seed_root_dir=seed_root_dir, clean_start=clean_start)
    return ActiveWorkspace(
        cm,
        defer_load=defer_load,
        max_cached_clients=max_cached_clients,
        require_client_pick=require_client_pick,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run local LedgerLens Multi-Client Web App")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--seed-dir", default=str(APP_ROOT))
    parser.add_argument("--clean-start", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    ws = create_workspace(
        data_dir=args.data_dir,
        seed_root_dir=None if args.clean_start else args.seed_dir,
        clean_start=args.clean_start,
        max_cached_clients=2,
        require_client_pick=True,
    )
    bottle_app = create_app(ws)
    srv = make_server(
        args.host,
        args.port,
        bottle_app,
        server_class=_ThreadedWSGIServer,
        handler_class=_FastWSGIHandler,
    )
    url = f"http://{args.host}:{args.port}"
    active_lbl = "(Select Client)" if ws._pending_client_pick else ws.profile.get("name", "(Onboarding)")
    print(f"LedgerLens v{get_version()} | Active client: {active_lbl} | Statements: {len(ws.statements)} | {url}")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
