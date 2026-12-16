"""Local multi-client web dashboard server for Transaction Cleaner & Party Reconciliation."""

from __future__ import annotations

import argparse
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import sys
import threading
import urllib.parse
import webbrowser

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
    get_filter_options,
    serialize_txn,
)
from cleaner.classifier import CleanedTransaction, classify_transaction
from cleaner.normalizer import (
    apply_workspace_rules,
    find_merge_suggestions,
    load_workspace_state,
    resolve_alias,
    save_workspace_state,
)
from exporter.csv_export import export_csv_dataset
from exporter.excel_export import export_full_workbook, export_party_workbook
from exporter.pdf_export import export_full_pdf, export_party_pdf
from parsers.models import ParsedStatement, PasswordRequiredError
from parsers.ocr_engine import file_sha256, release_ocr_engine
from parsers.router import parse_any_statement, unlock_pdf_password
from parsers.tabular import inspect_tabular_headers
from workspace.client_manager import ClientManager
from workspace.store import WorkspaceStore
from workspace.vault import PasswordVault

STATIC_DIR = BASE_DIR / "static"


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


class ActiveWorkspace:
    """Thread-safe active client workspace backed by ClientManager, WorkspaceStore, and PasswordVault."""

    def __init__(self, client_manager: ClientManager) -> None:
        self.cm = client_manager
        self.lock = threading.Lock()
        self.client_id: str = ""
        self.profile: dict = {}
        self.state: dict = {}
        self.state_file: Path | None = None
        self.uploads_dir: Path | None = None
        self.vault: PasswordVault | None = None
        self.store: WorkspaceStore | None = None
        self.statements: list[ParsedStatement] = []
        self.load_errors: list[str] = []
        self.locked_files: list[str] = []
        self._cleaned_cache: list[CleanedTransaction] | None = None
        self._suggestions_cache: list[dict] | None = None
        self._filter_options_cache: dict | None = None
        self.load_active_client()

    def invalidate_cache(self) -> None:
        self._cleaned_cache = None
        self._suggestions_cache = None
        self._filter_options_cache = None

    def load_active_client(self) -> None:
        cid = self.cm.get_active_client_id()
        self.client_id = cid
        self.invalidate_cache()
        if not cid:
            self.profile = {}
            self.state = {"home_branch": "SHILLONG", "aliases": {}, "txn_overrides": {}, "party_remarks": {}, "dismissed_suggestions": []}
            self.state_file = None
            self.uploads_dir = None
            self.vault = None
            self.store = None
            self.statements = []
            self.load_errors = []
            self.locked_files = []
            return

        _, uploads_dir, state_path, vault_path = self.cm.get_client_paths(cid)
        self.profile = self.cm.get_profile(cid)
        self.uploads_dir = uploads_dir
        self.state_file = state_path
        self.state = load_workspace_state(state_path)
        if not self.state.get("home_branch") and self.profile.get("default_home_branch"):
            self.state["home_branch"] = self.profile["default_home_branch"]
        self.vault = PasswordVault(vault_path)
        self.store = WorkspaceStore(self.cm.get_client_db_path(cid))
        self.reload_statements()

    def reload_statements(self) -> None:
        if not self.client_id or self.uploads_dir is None:
            self.statements = []
            self.invalidate_cache()
            return

        statements: list[ParsedStatement] = []
        errors: list[str] = []
        locked: list[str] = []
        seen_paths: set[Path] = set()
        seen_names: set[str] = set()
        vault_passwords = self.vault.get_passwords() if self.vault else []
        default_home = self.state.get("home_branch") or self.profile.get("default_home_branch") or "SHILLONG"
        used_ocr = False

        def _ingest_folder(folder: Path, readonly: bool) -> None:
            nonlocal used_ocr
            if not folder.exists():
                return
            for p in sorted(folder.iterdir()):
                if not p.is_file():
                    continue
                if p.suffix.lower() not in (".pdf", ".csv", ".xlsx", ".xlsm"):
                    continue
                if p.name.startswith("~$") or p.name.startswith("_inspect_") or p.name.startswith("_tmp_"):
                    continue
                rp = p.resolve()
                if rp in seen_paths:
                    continue
                seen_paths.add(rp)
                seen_names.add(p.name)
                try:
                    tmap = (self.state.get("tabular_mappings") or {}).get(p.name)
                    mhash = _mapping_hash(tmap)
                    st = p.stat()
                    if self.store is not None:
                        cached = self.store.get_statement_if_fresh(
                            p.name, st.st_size, st.st_mtime_ns, mhash, readonly
                        )
                        if cached is not None:
                            statements.append(cached)
                            continue
                    parsed, _ = parse_any_statement(
                        p,
                        vault_passwords=vault_passwords,
                        ocr_cache_dir=self.cm.ocr_cache_dir,
                        tabular_mapping=tmap,
                        default_home_branch=default_home,
                        is_readonly=readonly,
                    )
                    if parsed.metadata.is_ocr:
                        used_ocr = True
                    if self.store is not None:
                        self.store.upsert_statement(
                            parsed, file_sha256(p), st.st_size, st.st_mtime_ns, mhash
                        )
                    statements.append(parsed)
                except PasswordRequiredError:
                    locked.append(p.name)
                    errors.append(f"{p.name}: Password protected — unlock in Rules & Import")
                except Exception as exc:
                    errors.append(f"{p.name}: {exc}")

        for fld in (self.profile.get("linked_folders") or []):
            _ingest_folder(Path(fld), readonly=True)
        _ingest_folder(self.uploads_dir, readonly=False)

        if self.store is not None:
            self.store.prune_missing(seen_names)
        if used_ocr:
            release_ocr_engine()

        self.statements = statements
        self.load_errors = errors
        self.locked_files = locked
        self.invalidate_cache()

    def upsert_loaded_statement(self, parsed: ParsedStatement, file_sha: str, mapping_hash: str) -> None:
        src = parsed.metadata.source_file
        if self.store is not None:
            p = Path(parsed.metadata.file_path)
            if p.exists():
                st = p.stat()
                self.store.upsert_statement(parsed, file_sha, st.st_size, st.st_mtime_ns, mapping_hash)
        self.statements = [s for s in self.statements if s.metadata.source_file != src] + [parsed]
        self.locked_files = [fn for fn in self.locked_files if fn != src]
        self.load_errors = [err for err in self.load_errors if not err.startswith(f"{src}: ")]
        self.invalidate_cache()

    def remove_loaded_statement(self, source_file: str) -> None:
        if self.store is not None:
            self.store.delete_statement(source_file)
        self.statements = [s for s in self.statements if s.metadata.source_file != source_file]
        self.locked_files = [fn for fn in self.locked_files if fn != source_file]
        self.load_errors = [err for err in self.load_errors if not err.startswith(f"{source_file}: ")]
        self.invalidate_cache()

    def get_included_statements(self) -> list[ParsedStatement]:
        excluded = set(self.state.get("excluded_files") or [])
        return [st for st in self.statements if st.metadata.source_file not in excluded]

    def get_cleaned_transactions(self) -> list[CleanedTransaction]:
        if self._cleaned_cache is not None:
            return self._cleaned_cache
        included_stmts = self.get_included_statements()
        if not included_stmts:
            self._cleaned_cache = []
            return self._cleaned_cache
        default_home = (self.state.get("home_branch") or self.profile.get("default_home_branch") or "SHILLONG").upper()
        acct_homes = self.profile.get("account_home_branches") or {}
        holder_aliases = list(self.profile.get("holder_aliases") or [])
        for st in included_stmts:
            if st.metadata.account_holder and st.metadata.account_holder.upper() not in holder_aliases:
                holder_aliases.append(st.metadata.account_holder.upper())
        known_accounts = {st.metadata.account_no for st in included_stmts if st.metadata.account_no}

        cleaned: list[CleanedTransaction] = []
        for st in included_stmts:
            st_home = acct_homes.get(st.metadata.account_no) or st.metadata.home_branch or default_home
            for raw in st.transactions:
                cleaned.append(
                    classify_transaction(
                        raw,
                        home_branch=st_home,
                        account_holder=holder_aliases,
                        known_accounts=known_accounts,
                    )
                )

        annotate_cts_pairs(cleaned)
        detect_contra_pairs(cleaned)
        apply_workspace_rules(cleaned, self.state, account_home_branches=acct_homes)
        cleaned.sort(key=lambda x: (x.date, x.source_file, x.page_no, x.row_idx))
        self._cleaned_cache = cleaned
        return cleaned

    def get_merge_suggestions(self) -> list[dict]:
        if self._suggestions_cache is None:
            self._suggestions_cache = find_merge_suggestions(self.get_cleaned_transactions(), self.state)
        return self._suggestions_cache

    def get_filter_options_cached(self) -> dict:
        if self._filter_options_cache is None:
            self._filter_options_cache = get_filter_options(self.get_cleaned_transactions())
        return self._filter_options_cache

    def save_state(self) -> None:
        if self.state_file is not None:
            save_workspace_state(self.state_file, self.state)
        self.invalidate_cache()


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
        "account_type": (q.get("account_type") or "").strip(),
        "search": (q.get("search") or "").strip(),
    }


def _serialize_statement(
    st: ParsedStatement,
    acct_homes: dict[str, str] | None = None,
    excluded_files: set[str] | None = None,
) -> dict:
    m = st.metadata
    r = st.reconciliation
    eff_home = (acct_homes or {}).get(m.account_no) or m.home_branch
    return {
        "source_file": m.source_file,
        "bank_name": m.bank_name,
        "account_no": m.account_no,
        "account_type": m.account_type,
        "account_label": m.account_label,
        "account_holder": m.account_holder,
        "ifsc": m.ifsc,
        "home_branch": eff_home,
        "detected_home_branch": m.home_branch,
        "period_from": m.period_from,
        "period_to": m.period_to,
        "page_count": m.page_count,
        "is_readonly": m.is_readonly,
        "is_excluded": m.source_file in (excluded_files or set()),
        "parser_used": m.parser_used,
        "is_ocr": m.is_ocr,
        "txn_count": r.txn_count,
        "computed_withdrawals": float(r.computed_withdrawals),
        "expected_withdrawals": float(r.expected_withdrawals) if r.expected_withdrawals is not None else None,
        "computed_deposits": float(r.computed_deposits),
        "expected_deposits": float(r.expected_deposits) if r.expected_deposits is not None else None,
        "closing_balance": float(r.closing_balance) if r.closing_balance is not None else None,
        "expected_closing_balance": float(r.expected_closing_balance) if r.expected_closing_balance is not None else None,
        "is_verified": r.is_verified,
        "verification_mode": r.verification_mode,
        "balance_errors": r.balance_errors,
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
    raw = str(getattr(upload, "raw_filename", None) or upload.filename or "statement").replace("\\", "/")
    name = Path(raw).name.strip()
    return "".join(c if c not in '<>:"/\\|?*' else "_" for c in name) or "statement"


def create_app(ws: ActiveWorkspace) -> Bottle:
    app = Bottle()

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
                    "active_profile": ws.profile,
                    "needs_onboarding": len(clients) == 0,
                },
                ensure_ascii=False,
            )

    @app.post("/api/clients")
    def api_create_client():
        data = request.json or {}
        name = str(data.get("name") or "").strip()
        if not name:
            return HTTPResponse(status=400, body=json.dumps({"error": "Client name is required"}))
        aliases_raw = data.get("holder_aliases") or []
        if isinstance(aliases_raw, str):
            aliases = [a.strip() for a in aliases_raw.split(",") if a.strip()]
        else:
            aliases = list(aliases_raw)
        linked_raw = data.get("linked_folders") or []
        if isinstance(linked_raw, str):
            linked = [x.strip() for x in linked_raw.split(";") if x.strip()]
        else:
            linked = list(linked_raw)
        with ws.lock:
            profile = ws.cm.create_client(
                name=name,
                pan=str(data.get("pan") or ""),
                gstin=str(data.get("gstin") or ""),
                holder_aliases=aliases,
                default_home_branch=str(data.get("default_home_branch") or "SHILLONG"),
                linked_folders=linked,
            )
            ws.load_active_client()
            response.content_type = "application/json; charset=utf-8"
            return json.dumps({"ok": True, "profile": profile}, ensure_ascii=False)

    @app.post("/api/clients/select")
    def api_select_client():
        data = request.json or {}
        cid = str(data.get("client_id") or "").strip()
        with ws.lock:
            ws.cm.set_active_client(cid)
            ws.load_active_client()
            return {"ok": True, "active_client_id": ws.client_id}

    @app.put("/api/clients/<client_id>")
    def api_update_client(client_id):
        data = request.json or {}
        updates = {}
        for k in ("name", "pan", "gstin", "default_home_branch"):
            if k in data:
                updates[k] = data[k]
        if "holder_aliases" in data:
            raw_al = data["holder_aliases"]
            updates["holder_aliases"] = (
                [a.strip() for a in raw_al.split(",") if a.strip()]
                if isinstance(raw_al, str)
                else list(raw_al or [])
            )
        with ws.lock:
            profile = ws.cm.update_client(client_id, updates)
            if client_id == ws.client_id:
                ws.load_active_client()
            response.content_type = "application/json; charset=utf-8"
            return json.dumps({"ok": True, "profile": profile}, ensure_ascii=False)

    @app.delete("/api/clients/<client_id>")
    def api_delete_client(client_id):
        with ws.lock:
            ws.cm.delete_client(client_id)
            ws.load_active_client()
            return {"ok": True, "active_client_id": ws.client_id}

    # --- State ---
    @app.get("/api/state")
    def api_state():
        with ws.lock:
            params = _extract_filter_params(request.query)
            all_txns = ws.get_cleaned_transactions()
            filtered_txns = filter_transactions(all_txns, **params)
            filter_desc = describe_filter(**params)
            home_branch = (ws.state.get("home_branch") or ws.profile.get("default_home_branch") or "SHILLONG").upper()
            party_remarks = ws.state.get("party_remarks") or {}
            acct_homes = ws.profile.get("account_home_branches") or {}

            party_tallies = build_party_tallies(
                filtered_txns, party_remarks, include_transactions=False, include_period_breakdowns=False
            )
            cash_summary = build_cash_summary(filtered_txns, home_branch, include_transactions=False)
            monthly_summary = build_monthly_summary(filtered_txns)
            yearly_comparison = build_yearly_comparison(all_txns, party_remarks, home_branch)
            self_other = build_self_and_other(filtered_txns, include_transactions=False)
            kpis = build_kpis(filtered_txns, party_tallies, cash_summary)
            suggestions = ws.get_merge_suggestions()
            excluded_set = set(ws.state.get("excluded_files") or [])
            stmts_json = [_serialize_statement(s, acct_homes, excluded_set) for s in ws.statements]
            included_stmts = [s for s in stmts_json if not s["is_excluded"]]
            all_tallies = party_tallies if len(filtered_txns) == len(all_txns) else build_party_tallies(
                all_txns, party_remarks, include_transactions=False, include_period_breakdowns=False
            )
            audit_alerts = build_audit_alerts(all_txns, all_tallies, stmts_json, ws.locked_files)

            payload = {
                "clients": ws.cm.list_clients(),
                "active_client_id": ws.client_id,
                "client_profile": ws.profile,
                "needs_onboarding": len(ws.cm.list_clients()) == 0,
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
                "kpis": kpis,
                "party_tallies": party_tallies,
                "cash_summary": cash_summary,
                "monthly_summary": monthly_summary,
                "yearly_comparison": yearly_comparison,
                "self_and_other": self_other,
                "transactions": [],
                "transaction_total": len(filtered_txns),
                "merge_suggestions": suggestions,
                "rules": ws.state,
            }
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(payload, ensure_ascii=False)

    @app.get("/api/transactions")
    def api_transactions():
        with ws.lock:
            params = _extract_filter_params(request.query)
            all_txns = ws.get_cleaned_transactions()
            rows = filter_transactions(all_txns, **params)

            groups_raw = (request.query.get("entity_groups") or "").strip()
            if groups_raw:
                allowed = {g.strip().upper() for g in groups_raw.split(",") if g.strip()}
                rows = [t for t in rows if t.entity_group in allowed]

            cash_scope = (request.query.get("cash_scope") or "").strip().upper()
            if cash_scope == "HOME_BRANCH":
                rows = [t for t in rows if t.entity_group == "CASH_HOME_BRANCH"]
            elif cash_scope == "OTHER_BRANCH":
                rows = [t for t in rows if t.entity_group == "CASH_OTHER_BRANCH"]
            elif cash_scope == "CHARGES":
                rows = [t for t in rows if t.is_cash_handling_charge]

            page_size = _clamp_int(request.query.get("page_size"), 100, 10, 500)
            total = len(rows)
            total_pages = max(1, math.ceil(total / page_size))
            page = _clamp_int(request.query.get("page"), 1, 1, total_pages)
            start = (page - 1) * page_size
            end = start + page_size

            response.content_type = "application/json; charset=utf-8"
            return json.dumps(
                {
                    "total": total,
                    "page": page,
                    "page_size": page_size,
                    "total_pages": total_pages,
                    "items": [serialize_txn(t) for t in rows[start:end]],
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
            filtered = filter_transactions(all_txns, **params)
            party_rows = [
                t for t in filtered
                if t.party_name == party and t.entity_group in ("THIRD_PARTY", "SELF_OWN")
            ]
            if not party_rows:
                return HTTPResponse(status=404, body=json.dumps({"error": "Party not found in active filter scope"}))

            party_remarks = ws.state.get("party_remarks") or {}
            summary = build_party_tallies(party_rows, party_remarks, include_transactions=False)[0]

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
                    item = serialize_txn(r)
                    item["running_party_net"] = float(running_net.quantize(Decimal("0.01")))
                    page_items.append(item)

            summary["total"] = total
            summary["page"] = page
            summary["page_size"] = page_size
            summary["total_pages"] = total_pages
            summary["transactions"] = page_items

            response.content_type = "application/json; charset=utf-8"
            return json.dumps(summary, ensure_ascii=False)

    # --- Upload, Password Prompt & Vault ---
    @app.post("/api/upload/inspect")
    def api_upload_inspect():
        if not ws.client_id or ws.uploads_dir is None:
            return HTTPResponse(status=400, body=json.dumps({"error": "Create a client profile first."}))
        upload = request.files.get("file")
        if not upload:
            return HTTPResponse(status=400, body=json.dumps({"error": "No file uploaded"}))
        safe_name = _safe_upload_name(upload)
        tmp_path = ws.uploads_dir / f"_inspect_{safe_name}"
        upload.save(str(tmp_path), overwrite=True)
        try:
            info = inspect_tabular_headers(tmp_path)
            response.content_type = "application/json; charset=utf-8"
            return json.dumps(info, ensure_ascii=False)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

    @app.post("/api/upload")
    def api_upload():
        if not ws.client_id or ws.uploads_dir is None:
            return HTTPResponse(status=400, body=json.dumps({"error": "Please create or select a client profile first."}))
        upload = request.files.get("file")
        if not upload:
            return HTTPResponse(status=400, body=json.dumps({"error": "No file uploaded"}))

        safe_name = _safe_upload_name(upload)
        ext = Path(safe_name).suffix.lower()
        if ext not in (".pdf", ".csv", ".xlsx", ".xlsm"):
            return HTTPResponse(status=400, body=json.dumps({"error": "Unsupported file type. Upload PDF, CSV, or XLSX."}))

        password = str(request.forms.get("password") or "")
        save_pw = str(request.forms.get("save_password") or "").lower() in ("true", "1", "yes")
        force_dup = str(request.forms.get("force") or "").lower() in ("true", "1", "yes")
        tmp_dest = ws.uploads_dir / f"_tmp_{safe_name}"
        upload.save(str(tmp_dest), overwrite=True)

        # Duplicate content check (SHA-256) against existing client statements
        new_sha = file_sha256(tmp_dest)
        if not force_dup:
            dup_file = None
            if ws.store is not None:
                dup_file = ws.store.find_duplicate_by_sha256(new_sha, exclude_source_file=safe_name)
            else:
                for existing in ws.statements:
                    ep = Path(existing.metadata.file_path)
                    if ep.exists() and existing.metadata.source_file != safe_name and file_sha256(ep) == new_sha:
                        dup_file = existing.metadata.source_file
                        break
            if dup_file:
                tmp_dest.unlink(missing_ok=True)
                response.content_type = "application/json; charset=utf-8"
                return HTTPResponse(
                    status=409,
                    body=json.dumps({
                        "duplicate": True,
                        "existing_file": dup_file,
                        "message": f"An identical statement is already loaded as '{dup_file}'.",
                    }),
                )

        dest = ws.uploads_dir / safe_name
        tmp_dest.replace(dest)

        mapping_raw = request.forms.get("mapping")
        if mapping_raw and ext in (".csv", ".xlsx", ".xlsm"):
            with ws.lock:
                ws.state.setdefault("tabular_mappings", {})[safe_name] = json.loads(mapping_raw)
                ws.save_state()

        with ws.lock:
            vault_pws = ws.vault.get_passwords() if ws.vault else []
            tmap = (ws.state.get("tabular_mappings") or {}).get(safe_name)
            mhash = _mapping_hash(tmap)
            default_home = ws.state.get("home_branch") or ws.profile.get("default_home_branch") or "SHILLONG"
            try:
                parsed, used_pw = parse_any_statement(
                    dest,
                    password=password,
                    vault_passwords=vault_pws,
                    ocr_cache_dir=ws.cm.ocr_cache_dir,
                    tabular_mapping=tmap,
                    default_home_branch=default_home,
                    is_readonly=False,
                )
            except PasswordRequiredError as exc:
                response.content_type = "application/json; charset=utf-8"
                return HTTPResponse(
                    status=423,
                    body=json.dumps({"password_required": True, "file_name": safe_name, "message": str(exc)}),
                )
            except Exception as exc:
                return HTTPResponse(status=400, body=json.dumps({"error": f"Failed to parse {safe_name}: {exc}"}))

            if save_pw and used_pw and ws.vault is not None:
                lbl = f"{parsed.metadata.account_label or safe_name}"
                ws.vault.save_password(lbl, used_pw)

            ws.upsert_loaded_statement(parsed, new_sha, mhash)
            if parsed.metadata.is_ocr:
                release_ocr_engine()
            acct_homes = ws.profile.get("account_home_branches") or {}
            response.content_type = "application/json; charset=utf-8"
            return json.dumps({"ok": True, "statement": _serialize_statement(parsed, acct_homes)}, ensure_ascii=False)

    @app.post("/api/files/unlock")
    def api_unlock_existing():
        data = request.json or {}
        fn = Path(str(data.get("file_name") or "")).name
        password = str(data.get("password") or "")
        save_pw = bool(data.get("save_password", True))
        if not fn or not password:
            return HTTPResponse(status=400, body=json.dumps({"error": "file_name and password required"}))

        with ws.lock:
            cand_paths = [Path(f) / fn for f in (ws.profile.get("linked_folders") or [])]
            if ws.uploads_dir:
                cand_paths.append(ws.uploads_dir / fn)
            target = next((p for p in cand_paths if p.exists()), None)
            if not target:
                return HTTPResponse(status=404, body=json.dumps({"error": f"File {fn} not found"}))
            try:
                used_pw = unlock_pdf_password(target, explicit_password=password)
                if save_pw and ws.vault is not None:
                    ws.vault.save_password(fn, used_pw or password)
                ws.reload_statements()
                return {"ok": True}
            except PasswordRequiredError as exc:
                return HTTPResponse(status=423, body=json.dumps({"password_required": True, "file_name": fn, "message": str(exc)}))

    @app.post("/api/files/toggle")
    def api_toggle_file():
        data = request.json or {}
        fn = Path(str(data.get("file_name") or "")).name
        excluded = bool(data.get("excluded", False))
        if not fn:
            return HTTPResponse(status=400, body=json.dumps({"error": "file_name required"}))
        with ws.lock:
            ex_list = list(ws.state.get("excluded_files") or [])
            if excluded and fn not in ex_list:
                ex_list.append(fn)
            elif not excluded:
                ex_list = [x for x in ex_list if x != fn]
            ws.state["excluded_files"] = ex_list
            ws.save_state()
        return {"ok": True, "excluded_files": ex_list}

    @app.delete("/api/files/<filename>")
    def api_delete_file(filename):
        if not ws.uploads_dir:
            return HTTPResponse(status=400, body=json.dumps({"error": "No active client"}))
        safe_name = Path(urllib.parse.unquote(filename)).name
        target = ws.uploads_dir / safe_name
        if not target.exists():
            return HTTPResponse(status=400, body=json.dumps({"error": "Only uploaded files in this client workspace can be removed."}))
        target.unlink()
        with ws.lock:
            (ws.state.get("tabular_mappings") or {}).pop(safe_name, None)
            ws.state["excluded_files"] = [x for x in (ws.state.get("excluded_files") or []) if x != safe_name]
            ws.save_state()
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
                ws.reload_statements()
            return {"ok": True}

    # --- Rules, Remarks, Settings ---
    @app.post("/api/rules/merge")
    def api_merge():
        data = request.json or {}
        sources = [str(s).strip().upper() for s in (data.get("sources") or []) if str(s).strip()]
        canonical = str(data.get("canonical") or "").strip().upper()
        if not sources or not canonical:
            return HTTPResponse(status=400, body=json.dumps({"error": "sources and canonical are required"}))
        with ws.lock:
            aliases = ws.state.setdefault("aliases", {})
            for src in sources:
                if src != canonical:
                    aliases[src] = canonical
            for k, v in list(aliases.items()):
                if v in sources and v != canonical:
                    aliases[k] = canonical
            aliases.pop(canonical, None)
            for k in list(aliases.keys()):
                if resolve_alias(k, aliases) == k:
                    aliases.pop(k, None)
            ws.save_state()
        return {"ok": True, "canonical": canonical}

    @app.delete("/api/rules/alias")
    def api_delete_alias():
        raw_name = (request.query.get("raw") or "").strip().upper()
        with ws.lock:
            (ws.state.get("aliases") or {}).pop(raw_name, None)
            ws.save_state()
        return {"ok": True}

    @app.post("/api/rules/dismiss-suggestion")
    def api_dismiss_suggestion():
        data = request.json or {}
        a = str(data.get("a") or "").strip().upper()
        b = str(data.get("b") or "").strip().upper()
        if a and b:
            with ws.lock:
                pair = sorted([a, b])
                dismissed = ws.state.setdefault("dismissed_suggestions", [])
                if pair not in dismissed:
                    dismissed.append(pair)
                ws.save_state()
        return {"ok": True}

    @app.post("/api/party/remark")
    def api_party_remark():
        data = request.json or {}
        party = str(data.get("party") or "").strip().upper()
        remark = str(data.get("remark") or "").strip()
        if not party:
            return HTTPResponse(status=400, body=json.dumps({"error": "party is required"}))
        with ws.lock:
            remarks = ws.state.setdefault("party_remarks", {})
            if remark:
                remarks[party] = remark
            else:
                remarks.pop(party, None)
            ws.save_state()
        return {"ok": True}

    @app.post("/api/transaction/override")
    def api_txn_override():
        data = request.json or {}
        txn_id = str(data.get("txn_id") or "").strip()
        party_name = str(data.get("party_name") or "").strip().upper()
        entity_group = str(data.get("entity_group") or "").strip()
        remark = str(data.get("remark") or "").strip()
        apply_all_raw = bool(data.get("apply_to_all_raw", False))
        raw_party = str(data.get("raw_party") or "").strip().upper()
        with ws.lock:
            if apply_all_raw and raw_party and party_name and raw_party != party_name:
                ws.state.setdefault("aliases", {})[raw_party] = party_name
            if txn_id:
                ws.state.setdefault("txn_overrides", {})[txn_id] = {
                    "party_name": party_name,
                    "entity_group": entity_group,
                    "remark": remark,
                }
            ws.save_state()
        return {"ok": True}

    @app.post("/api/settings/home-branch")
    def api_home_branch():
        data = request.json or {}
        branch = str(data.get("home_branch") or "").strip().upper()
        acct_no = str(data.get("account_no") or "").strip()
        if not branch:
            return HTTPResponse(status=400, body=json.dumps({"error": "home_branch is required"}))
        with ws.lock:
            if acct_no and ws.client_id:
                acct_map = dict(ws.profile.get("account_home_branches") or {})
                acct_map[acct_no] = branch
                ws.profile = ws.cm.update_client(ws.client_id, {"account_home_branches": acct_map})
                ws.invalidate_cache()
            else:
                ws.state["home_branch"] = branch
                ws.save_state()
                if ws.client_id:
                    ws.profile = ws.cm.update_client(ws.client_id, {"default_home_branch": branch})
        return {"ok": True, "home_branch": branch}

    # --- Exports (Excel, PDF, CSV) ---
    @app.get("/api/export/excel")
    def api_export_excel():
        with ws.lock:
            params = _extract_filter_params(request.query)
            all_txns = ws.get_cleaned_transactions()
            filtered = filter_transactions(all_txns, **params)
            filter_desc = describe_filter(**params)
            xlsx_bytes = export_full_workbook(
                filtered_txns=filtered,
                all_txns=all_txns,
                statements=ws.get_included_statements(),
                state=ws.state,
                filter_desc=filter_desc,
            )
        cname = "".join(c if c.isalnum() else "_" for c in (ws.profile.get("name") or "Cleaned"))[:30]
        response.content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        response.headers["Content-Disposition"] = f'attachment; filename="{cname}_Bank_Statements.xlsx"'
        return xlsx_bytes

    @app.get("/api/export/pdf")
    def api_export_pdf():
        with ws.lock:
            params = _extract_filter_params(request.query)
            all_txns = ws.get_cleaned_transactions()
            filtered = filter_transactions(all_txns, **params)
            filter_desc = describe_filter(**params)
            pdf_bytes = export_full_pdf(
                filtered_txns=filtered,
                all_txns=all_txns,
                statements=ws.get_included_statements(),
                state=ws.state,
                client_profile=ws.profile,
                filter_desc=filter_desc,
            )
        cname = "".join(c if c.isalnum() else "_" for c in (ws.profile.get("name") or "Client"))[:30]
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
            fname, csv_bytes = export_csv_dataset(
                dataset=dataset,
                filtered_txns=filtered,
                all_txns=all_txns,
                state=ws.state,
                party_name=party,
                group_by=group_by,
            )
        response.content_type = "text/csv; charset=utf-8"
        response.headers["Content-Disposition"] = f'attachment; filename="{fname}"'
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
            filter_desc = describe_filter(**params)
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
                response.headers["Content-Disposition"] = f'attachment; filename="{fname}"'
                return data_bytes

            tallies = build_party_tallies(filtered, ws.state.get("party_remarks") or {})
            match = next((p for p in tallies if p["party_name"] == party), None)
            if not match:
                return HTTPResponse(status=404, body="Party not found in active filter scope")
            safe_name = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in party)[:40]

            if fmt == "pdf":
                pdf_bytes = export_party_pdf(match, ws.profile, filter_desc=filter_desc, group_by=group_by)
                response.content_type = "application/pdf"
                response.headers["Content-Disposition"] = f'attachment; filename="{safe_name}_Statement.pdf"'
                return pdf_bytes

            xlsx_bytes = export_party_workbook(match, filter_desc=filter_desc, group_by=group_by)
            response.content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            response.headers["Content-Disposition"] = f'attachment; filename="{safe_name}_Statement.xlsx"'
            return xlsx_bytes

    return app


def create_workspace(
    data_dir: str | Path | None = None,
    seed_root_dir: str | Path | None = None,
    clean_start: bool = False,
) -> ActiveWorkspace:
    cm = ClientManager(data_root=data_dir, seed_root_dir=seed_root_dir, clean_start=clean_start)
    return ActiveWorkspace(cm)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run local Multi-Client Transaction Cleaner Web App")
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
    )
    app = create_app(ws)
    url = f"http://{args.host}:{args.port}"
    print(f"Active client: {ws.profile.get('name', '(Onboarding)')} | Statements: {len(ws.statements)} | {url}")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    app.run(host=args.host, port=args.port, quiet=False)


if __name__ == "__main__":
    main()
