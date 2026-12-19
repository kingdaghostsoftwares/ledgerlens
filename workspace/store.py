"""Per-client SQLite store for parsed statements, immutable raw transactions, and user workspace state."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from typing import Iterable

from parsers.models import (
    PageCheck,
    ParsedStatement,
    RawTransaction,
    ReconciliationReport,
    StatementMetadata,
)

SCHEMA_VERSION = 4


def _dec_to_str(val: Decimal | None) -> str | None:
    return None if val is None else str(val)


def _str_to_dec(val: str | None) -> Decimal | None:
    return None if val is None else Decimal(val)


def _now_str() -> str:
    return datetime.now().isoformat(timespec="seconds")


class WorkspaceStore:
    """Short-lived SQLite store per client (`workspace.db`), safe for Windows file deletion."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA temp_store = MEMORY")
        return conn

    def _create_tables(self, conn: sqlite3.Connection) -> None:
        """Create all core statement tables and per-client user state tables additively."""
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS statements (
                source_file TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                file_sha256 TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                file_mtime_ns INTEGER NOT NULL,
                mapping_hash TEXT NOT NULL,
                is_readonly INTEGER NOT NULL,
                metadata_json TEXT NOT NULL,
                reconciliation_json TEXT NOT NULL,
                parsed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS raw_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_file TEXT NOT NULL REFERENCES statements(source_file) ON DELETE CASCADE,
                txn_id TEXT NOT NULL,
                date TEXT NOT NULL,
                particulars TEXT NOT NULL,
                chq_no TEXT NOT NULL,
                withdrawal TEXT NOT NULL,
                deposit TEXT NOT NULL,
                balance TEXT,
                balance_type TEXT NOT NULL,
                page_no INTEGER NOT NULL,
                row_idx INTEGER NOT NULL,
                bank_name TEXT NOT NULL,
                account_no TEXT NOT NULL,
                account_type TEXT NOT NULL,
                account_label TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_raw_txns_source ON raw_transactions(source_file);
            CREATE INDEX IF NOT EXISTS idx_raw_txns_id ON raw_transactions(txn_id);

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS aliases (
                raw_name TEXT PRIMARY KEY,
                canonical_name TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS txn_overrides (
                txn_id TEXT PRIMARY KEY,
                party_name TEXT NOT NULL DEFAULT '',
                entity_group TEXT NOT NULL DEFAULT '',
                remark TEXT NOT NULL DEFAULT '',
                txn_type TEXT NOT NULL DEFAULT '',
                amount TEXT NOT NULL DEFAULT '',
                recalc_balance INTEGER NOT NULL DEFAULT 0,
                cascade_balance INTEGER NOT NULL DEFAULT 0,
                particulars TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS manual_transactions (
                txn_id TEXT PRIMARY KEY,
                source_file TEXT NOT NULL,
                date TEXT NOT NULL,
                particulars TEXT NOT NULL,
                chq_no TEXT NOT NULL DEFAULT '',
                withdrawal TEXT NOT NULL DEFAULT '0.00',
                deposit TEXT NOT NULL DEFAULT '0.00',
                balance TEXT,
                balance_type TEXT NOT NULL DEFAULT 'Cr',
                page_no INTEGER NOT NULL DEFAULT 1,
                insert_after_txn_id TEXT NOT NULL DEFAULT '',
                party_name TEXT NOT NULL DEFAULT '',
                entity_group TEXT NOT NULL DEFAULT '',
                remark TEXT NOT NULL DEFAULT '',
                recalc_balance INTEGER NOT NULL DEFAULT 1,
                cascade_balance INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_manual_txns_source ON manual_transactions(source_file);
            CREATE TABLE IF NOT EXISTS party_remarks (
                party_name TEXT PRIMARY KEY,
                remark TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS dismissed_suggestions (
                party_a TEXT NOT NULL,
                party_b TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (party_a, party_b)
            );
            CREATE TABLE IF NOT EXISTS excluded_files (
                source_file TEXT PRIMARY KEY,
                excluded_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tabular_mappings (
                source_file TEXT PRIMARY KEY,
                mapping_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS statement_opening_overrides (
                source_file TEXT PRIMARY KEY,
                opening_balance TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS categories (
                code TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                color TEXT NOT NULL DEFAULT '',
                is_builtin INTEGER NOT NULL DEFAULT 0,
                include_in_party_tally INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 100,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS party_categories (
                party_name TEXT PRIMARY KEY,
                category_code TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )

    def _init_schema(self) -> None:
        """Apply additive-only migrations without ever dropping existing tables."""
        conn = self._connect()
        try:
            with conn:
                self._create_tables(conn)
                row = conn.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()
                cur_ver = int(row["value"]) if row is not None else 0
                if cur_ver < 2:
                    existing_cols = {
                        r["name"]
                        for r in conn.execute("PRAGMA table_info(txn_overrides)").fetchall()
                    }
                    for col_name, col_def in (
                        ("txn_type", "TEXT NOT NULL DEFAULT ''"),
                        ("amount", "TEXT NOT NULL DEFAULT ''"),
                        ("recalc_balance", "INTEGER NOT NULL DEFAULT 0"),
                        ("cascade_balance", "INTEGER NOT NULL DEFAULT 0"),
                    ):
                        if col_name not in existing_cols:
                            conn.execute(f"ALTER TABLE txn_overrides ADD COLUMN {col_name} {col_def}")
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                        (str(SCHEMA_VERSION),),
                    )
                if cur_ver < 3:
                    existing_cols = {
                        r["name"]
                        for r in conn.execute("PRAGMA table_info(txn_overrides)").fetchall()
                    }
                    if "particulars" not in existing_cols:
                        conn.execute("ALTER TABLE txn_overrides ADD COLUMN particulars TEXT NOT NULL DEFAULT ''")
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                        (str(SCHEMA_VERSION),),
                    )
                if cur_ver < 4:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                        (str(SCHEMA_VERSION),),
                    )
        finally:
            conn.close()

    def _hydrate_statement_row(self, conn: sqlite3.Connection, row: sqlite3.Row) -> ParsedStatement:
        source_file = row["source_file"]
        meta_dict = json.loads(row["metadata_json"])
        metadata = StatementMetadata(**meta_dict)

        rec_dict = json.loads(row["reconciliation_json"])
        page_checks = [
            PageCheck(
                page_no=pc["page_no"],
                computed_w=Decimal(pc["computed_w"]),
                expected_w=_str_to_dec(pc["expected_w"]),
                computed_d=Decimal(pc["computed_d"]),
                expected_d=_str_to_dec(pc["expected_d"]),
                closing_balance=_str_to_dec(pc["closing_balance"]),
                expected_closing_balance=_str_to_dec(pc["expected_closing_balance"]),
                ok=bool(pc["ok"]),
                note=pc.get("note", ""),
            )
            for pc in rec_dict.get("page_checks", [])
        ]
        reconciliation = ReconciliationReport(
            source_file=rec_dict["source_file"],
            txn_count=rec_dict["txn_count"],
            computed_withdrawals=Decimal(rec_dict["computed_withdrawals"]),
            expected_withdrawals=_str_to_dec(rec_dict["expected_withdrawals"]),
            computed_deposits=Decimal(rec_dict["computed_deposits"]),
            expected_deposits=_str_to_dec(rec_dict["expected_deposits"]),
            closing_balance=_str_to_dec(rec_dict["closing_balance"]),
            expected_closing_balance=_str_to_dec(rec_dict["expected_closing_balance"]),
            page_checks=page_checks,
            balance_errors=list(rec_dict.get("balance_errors", [])),
            is_verified=bool(rec_dict["is_verified"]),
            verification_mode=rec_dict.get("verification_mode", "3-Layer (Row + Page + Grand Total)"),
            brought_forward=_str_to_dec(rec_dict.get("brought_forward")),
        )

        txn_rows = conn.execute(
            """
            SELECT txn_id, date, particulars, chq_no, withdrawal, deposit, balance,
                   balance_type, page_no, row_idx, source_file, bank_name,
                   account_no, account_type, account_label
            FROM raw_transactions
            WHERE source_file = ?
            ORDER BY id ASC
            """,
            (source_file,),
        ).fetchall()

        transactions = [
            RawTransaction(
                txn_id=r["txn_id"],
                date=date.fromisoformat(r["date"]),
                particulars=r["particulars"],
                chq_no=r["chq_no"],
                withdrawal=Decimal(r["withdrawal"]),
                deposit=Decimal(r["deposit"]),
                balance=_str_to_dec(r["balance"]),
                balance_type=r["balance_type"],
                page_no=r["page_no"],
                row_idx=r["row_idx"],
                source_file=r["source_file"],
                bank_name=r["bank_name"],
                account_no=r["account_no"],
                account_type=r["account_type"],
                account_label=r["account_label"],
            )
            for r in txn_rows
        ]
        return ParsedStatement(metadata=metadata, transactions=transactions, reconciliation=reconciliation)

    def get_statement_if_fresh(
        self,
        source_file: str,
        file_size: int,
        file_mtime_ns: int,
        mapping_hash: str,
        is_readonly: bool,
    ) -> ParsedStatement | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT source_file, file_size, file_mtime_ns, mapping_hash, is_readonly, metadata_json, reconciliation_json
                FROM statements
                WHERE source_file = ?
                """,
                (source_file,),
            ).fetchone()
            if row is None:
                return None
            if (
                row["file_size"] != file_size
                or row["file_mtime_ns"] != file_mtime_ns
                or row["mapping_hash"] != mapping_hash
                or bool(row["is_readonly"]) != bool(is_readonly)
            ):
                return None
            return self._hydrate_statement_row(conn, row)
        finally:
            conn.close()

    def load_manual_statements(self) -> list[ParsedStatement]:
        """Load all manually created statements stored directly in SQLite."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT source_file, file_size, file_mtime_ns, mapping_hash, is_readonly, metadata_json, reconciliation_json
                FROM statements
                WHERE mapping_hash = 'MANUAL'
                ORDER BY parsed_at ASC, source_file ASC
                """
            ).fetchall()
            return [self._hydrate_statement_row(conn, row) for row in rows]
        finally:
            conn.close()

    def upsert_statement(
        self,
        parsed: ParsedStatement,
        file_sha256: str,
        file_size: int,
        file_mtime_ns: int,
        mapping_hash: str,
    ) -> None:
        m = parsed.metadata
        r = parsed.reconciliation
        meta_json = json.dumps(asdict(m), ensure_ascii=False)
        rec_payload = {
            "source_file": r.source_file,
            "txn_count": r.txn_count,
            "computed_withdrawals": str(r.computed_withdrawals),
            "expected_withdrawals": _dec_to_str(r.expected_withdrawals),
            "computed_deposits": str(r.computed_deposits),
            "expected_deposits": _dec_to_str(r.expected_deposits),
            "closing_balance": _dec_to_str(r.closing_balance),
            "expected_closing_balance": _dec_to_str(r.expected_closing_balance),
            "brought_forward": _dec_to_str(r.brought_forward),
            "page_checks": [
                {
                    "page_no": pc.page_no,
                    "computed_w": str(pc.computed_w),
                    "expected_w": _dec_to_str(pc.expected_w),
                    "computed_d": str(pc.computed_d),
                    "expected_d": _dec_to_str(pc.expected_d),
                    "closing_balance": _dec_to_str(pc.closing_balance),
                    "expected_closing_balance": _dec_to_str(pc.expected_closing_balance),
                    "ok": pc.ok,
                    "note": pc.note,
                }
                for pc in r.page_checks
            ],
            "balance_errors": list(r.balance_errors),
            "is_verified": r.is_verified,
            "verification_mode": r.verification_mode,
        }
        rec_json = json.dumps(rec_payload, ensure_ascii=False)
        now_str = _now_str()

        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM raw_transactions WHERE source_file = ?", (m.source_file,))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO statements (
                        source_file, file_path, file_sha256, file_size, file_mtime_ns,
                        mapping_hash, is_readonly, metadata_json, reconciliation_json, parsed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        m.source_file,
                        m.file_path,
                        file_sha256,
                        file_size,
                        file_mtime_ns,
                        mapping_hash,
                        1 if m.is_readonly else 0,
                        meta_json,
                        rec_json,
                        now_str,
                    ),
                )
                conn.executemany(
                    """
                    INSERT INTO raw_transactions (
                        source_file, txn_id, date, particulars, chq_no, withdrawal, deposit,
                        balance, balance_type, page_no, row_idx, bank_name, account_no,
                        account_type, account_label
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            t.source_file,
                            t.txn_id,
                            t.date.isoformat(),
                            t.particulars,
                            t.chq_no,
                            str(t.withdrawal),
                            str(t.deposit),
                            _dec_to_str(t.balance),
                            t.balance_type,
                            t.page_no,
                            t.row_idx,
                            t.bank_name,
                            t.account_no,
                            t.account_type,
                            t.account_label,
                        )
                        for t in parsed.transactions
                    ],
                )
        finally:
            conn.close()

    def delete_statement(self, source_file: str) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    DELETE FROM txn_overrides
                    WHERE txn_id IN (SELECT txn_id FROM raw_transactions WHERE source_file = ?)
                       OR txn_id IN (SELECT txn_id FROM manual_transactions WHERE source_file = ?)
                    """,
                    (source_file, source_file),
                )
                conn.execute("DELETE FROM manual_transactions WHERE source_file = ?", (source_file,))
                conn.execute("DELETE FROM statement_opening_overrides WHERE source_file = ?", (source_file,))
                conn.execute("DELETE FROM excluded_files WHERE source_file = ?", (source_file,))
                conn.execute("DELETE FROM tabular_mappings WHERE source_file = ?", (source_file,))
                conn.execute("DELETE FROM statements WHERE source_file = ?", (source_file,))
        finally:
            conn.close()

    def rename_statement(self, old_source_file: str, new_source_file: str) -> None:
        """Rename a statement's source_file across all SQLite tables while preserving FK integrity."""
        if not old_source_file or not new_source_file or old_source_file == new_source_file:
            return
        conn = self._connect()
        try:
            with conn:
                old_row = conn.execute(
                    """
                    SELECT file_path, file_sha256, file_size, file_mtime_ns, mapping_hash,
                           is_readonly, metadata_json, reconciliation_json, parsed_at
                    FROM statements WHERE source_file = ?
                    """,
                    (old_source_file,),
                ).fetchone()
                if old_row is None:
                    return
                conn.execute(
                    """
                    INSERT OR REPLACE INTO statements (
                        source_file, file_path, file_sha256, file_size, file_mtime_ns,
                        mapping_hash, is_readonly, metadata_json, reconciliation_json, parsed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_source_file,
                        old_row["file_path"],
                        old_row["file_sha256"],
                        old_row["file_size"],
                        old_row["file_mtime_ns"],
                        old_row["mapping_hash"],
                        old_row["is_readonly"],
                        old_row["metadata_json"],
                        old_row["reconciliation_json"],
                        old_row["parsed_at"],
                    ),
                )
                conn.execute(
                    "UPDATE raw_transactions SET source_file = ? WHERE source_file = ?",
                    (new_source_file, old_source_file),
                )
                conn.execute(
                    "UPDATE manual_transactions SET source_file = ? WHERE source_file = ?",
                    (new_source_file, old_source_file),
                )
                conn.execute(
                    "UPDATE statement_opening_overrides SET source_file = ? WHERE source_file = ?",
                    (new_source_file, old_source_file),
                )
                conn.execute(
                    "UPDATE excluded_files SET source_file = ? WHERE source_file = ?",
                    (new_source_file, old_source_file),
                )
                conn.execute(
                    "UPDATE tabular_mappings SET source_file = ? WHERE source_file = ?",
                    (new_source_file, old_source_file),
                )
                conn.execute("DELETE FROM statements WHERE source_file = ?", (old_source_file,))
        finally:
            conn.close()

    def prune_missing(self, valid_source_files: set[str]) -> None:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT source_file FROM statements WHERE mapping_hash != 'MANUAL'").fetchall()
            to_delete = [r["source_file"] for r in rows if r["source_file"] not in valid_source_files]
            if to_delete:
                with conn:
                    conn.executemany(
                        """
                        DELETE FROM txn_overrides
                        WHERE txn_id IN (SELECT txn_id FROM manual_transactions WHERE source_file = ?)
                        """,
                        [(fn,) for fn in to_delete],
                    )
                    conn.executemany("DELETE FROM manual_transactions WHERE source_file = ?", [(fn,) for fn in to_delete])
                    conn.executemany("DELETE FROM statements WHERE source_file = ?", [(fn,) for fn in to_delete])
        finally:
            conn.close()

    def find_duplicate_by_sha256(self, sha: str, exclude_source_file: str = "") -> str | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT source_file FROM statements
                WHERE file_sha256 = ? AND source_file != ?
                LIMIT 1
                """,
                (sha, exclude_source_file),
            ).fetchone()
            return row["source_file"] if row is not None else None
        finally:
            conn.close()

    # --- Per-client Workspace State in SQLite ---

    def migrate_from_json_if_needed(self, json_path: Path | None) -> bool:
        """One-time atomic import of legacy workspace_state.json into SQLite tables."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM settings WHERE key = 'json_state_migrated'").fetchone()
            if row is not None and row["value"] == "1":
                return False

            if json_path is None or not json_path.exists():
                with conn:
                    conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('json_state_migrated', '1')")
                return False

            data = json.loads(json_path.read_text(encoding="utf-8"))
            now_str = _now_str()
            with conn:
                hb = str(data.get("home_branch") or "").strip().upper()
                if hb:
                    conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('home_branch', ?)", (hb,))
                if "deduplicate_overlaps" in data:
                    dedup_val = "1" if bool(data.get("deduplicate_overlaps")) else "0"
                    conn.execute(
                        "INSERT OR REPLACE INTO settings(key, value) VALUES ('deduplicate_overlaps', ?)",
                        (dedup_val,),
                    )

                aliases = data.get("aliases") or {}
                if isinstance(aliases, dict) and aliases:
                    conn.executemany(
                        "INSERT OR REPLACE INTO aliases(raw_name, canonical_name, updated_at) VALUES (?, ?, ?)",
                        [
                            (str(k).strip().upper(), str(v).strip().upper(), now_str)
                            for k, v in aliases.items()
                            if str(k).strip() and str(v).strip()
                        ],
                    )

                overrides = data.get("txn_overrides") or {}
                if isinstance(overrides, dict) and overrides:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO txn_overrides(
                            txn_id, party_name, entity_group, remark, txn_type, amount,
                            recalc_balance, cascade_balance, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                str(tid).strip(),
                                str(ov.get("party_name") or "").strip().upper(),
                                str(ov.get("entity_group") or "").strip(),
                                str(ov.get("remark") or ""),
                                str(ov.get("txn_type") or "").strip().upper(),
                                str(ov.get("amount") or "").strip(),
                                1 if ov.get("recalc_balance") else 0,
                                1 if ov.get("cascade_balance") else 0,
                                now_str,
                            )
                            for tid, ov in overrides.items()
                            if str(tid).strip() and isinstance(ov, dict)
                        ],
                    )

                remarks = data.get("party_remarks") or {}
                if isinstance(remarks, dict) and remarks:
                    conn.executemany(
                        "INSERT OR REPLACE INTO party_remarks(party_name, remark, updated_at) VALUES (?, ?, ?)",
                        [
                            (str(p).strip().upper(), str(rem or ""), now_str)
                            for p, rem in remarks.items()
                            if str(p).strip() and str(rem or "").strip()
                        ],
                    )

                dismissed = data.get("dismissed_suggestions") or []
                if isinstance(dismissed, list) and dismissed:
                    pairs = []
                    for item in dismissed:
                        if isinstance(item, (list, tuple)) and len(item) >= 2:
                            a = str(item[0]).strip().upper()
                            b = str(item[1]).strip().upper()
                            if a and b:
                                pa, pb = (a, b) if a <= b else (b, a)
                                pairs.append((pa, pb, now_str))
                    if pairs:
                        conn.executemany(
                            "INSERT OR IGNORE INTO dismissed_suggestions(party_a, party_b, created_at) VALUES (?, ?, ?)",
                            pairs,
                        )

                excluded = data.get("excluded_files") or []
                if isinstance(excluded, list) and excluded:
                    conn.executemany(
                        "INSERT OR IGNORE INTO excluded_files(source_file, excluded_at) VALUES (?, ?)",
                        [(str(fn), now_str) for fn in excluded if str(fn).strip()],
                    )

                tmaps = data.get("tabular_mappings") or {}
                if isinstance(tmaps, dict) and tmaps:
                    conn.executemany(
                        "INSERT OR REPLACE INTO tabular_mappings(source_file, mapping_json, updated_at) VALUES (?, ?, ?)",
                        [
                            (str(fn), json.dumps(mp, ensure_ascii=False), now_str)
                            for fn, mp in tmaps.items()
                            if str(fn).strip() and isinstance(mp, dict)
                        ],
                    )

                opening_ovs = data.get("statement_opening_overrides") or {}
                if isinstance(opening_ovs, dict) and opening_ovs:
                    conn.executemany(
                        "INSERT OR REPLACE INTO statement_opening_overrides(source_file, opening_balance, updated_at) VALUES (?, ?, ?)",
                        [
                            (str(fn), str(val).strip(), now_str)
                            for fn, val in opening_ovs.items()
                            if str(fn).strip() and str(val).strip()
                        ],
                    )

                conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('json_state_migrated', '1')")

            bak_path = json_path.with_name(json_path.name + ".migrated.bak")
            try:
                json_path.replace(bak_path)
            except OSError:
                pass
            return True
        except Exception:
            return False
        finally:
            conn.close()

    def load_workspace_state(self, default_home_branch: str = "SHILLONG") -> dict:
        """Load full per-client rules, overrides, remarks, and settings from SQLite."""
        conn = self._connect()
        try:
            settings_rows = conn.execute("SELECT key, value FROM settings").fetchall()
            settings_map = {r["key"]: r["value"] for r in settings_rows}

            aliases = {
                r["raw_name"]: r["canonical_name"]
                for r in conn.execute("SELECT raw_name, canonical_name FROM aliases ORDER BY raw_name").fetchall()
            }

            txn_overrides: dict[str, dict] = {}
            for r in conn.execute(
                """
                SELECT txn_id, party_name, entity_group, remark, txn_type, amount, recalc_balance, cascade_balance, particulars
                FROM txn_overrides
                """
            ).fetchall():
                ov: dict = {
                    "party_name": r["party_name"],
                    "entity_group": r["entity_group"],
                    "remark": r["remark"],
                }
                if r["txn_type"]:
                    ov["txn_type"] = r["txn_type"]
                if r["amount"]:
                    ov["amount"] = r["amount"]
                if r["recalc_balance"]:
                    ov["recalc_balance"] = True
                if r["cascade_balance"]:
                    ov["cascade_balance"] = True
                if r["particulars"]:
                    ov["particulars"] = r["particulars"]
                txn_overrides[r["txn_id"]] = ov

            manual_transactions = [
                {
                    "txn_id": r["txn_id"],
                    "source_file": r["source_file"],
                    "date": r["date"],
                    "particulars": r["particulars"],
                    "chq_no": r["chq_no"],
                    "withdrawal": r["withdrawal"],
                    "deposit": r["deposit"],
                    "balance": r["balance"],
                    "balance_type": r["balance_type"],
                    "page_no": int(r["page_no"]),
                    "insert_after_txn_id": r["insert_after_txn_id"],
                    "party_name": r["party_name"],
                    "entity_group": r["entity_group"],
                    "remark": r["remark"],
                    "recalc_balance": bool(r["recalc_balance"]),
                    "cascade_balance": bool(r["cascade_balance"]),
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in conn.execute(
                    """
                    SELECT txn_id, source_file, date, particulars, chq_no, withdrawal, deposit,
                           balance, balance_type, page_no, insert_after_txn_id, party_name,
                           entity_group, remark, recalc_balance, cascade_balance, created_at, updated_at
                    FROM manual_transactions
                    ORDER BY created_at ASC, rowid ASC
                    """
                ).fetchall()
            ]

            party_remarks = {
                r["party_name"]: r["remark"]
                for r in conn.execute("SELECT party_name, remark FROM party_remarks").fetchall()
            }

            dismissed_suggestions = [
                [r["party_a"], r["party_b"]]
                for r in conn.execute("SELECT party_a, party_b FROM dismissed_suggestions ORDER BY party_a, party_b").fetchall()
            ]

            excluded_files = [
                r["source_file"]
                for r in conn.execute("SELECT source_file FROM excluded_files ORDER BY source_file").fetchall()
            ]

            tabular_mappings: dict[str, dict] = {}
            for r in conn.execute("SELECT source_file, mapping_json FROM tabular_mappings").fetchall():
                try:
                    tabular_mappings[r["source_file"]] = json.loads(r["mapping_json"])
                except Exception:
                    pass

            statement_opening_overrides = {
                r["source_file"]: r["opening_balance"]
                for r in conn.execute("SELECT source_file, opening_balance FROM statement_opening_overrides").fetchall()
            }

            try:
                statement_modes = json.loads(settings_map.get("statement_modes") or "{}")
                if not isinstance(statement_modes, dict):
                    statement_modes = {}
            except Exception:
                statement_modes = {}

            categories: dict[str, dict] = {}
            for r in conn.execute(
                """
                SELECT code, label, color, is_builtin, include_in_party_tally, sort_order
                FROM categories
                ORDER BY sort_order ASC, label ASC
                """
            ).fetchall():
                categories[r["code"]] = {
                    "code": r["code"],
                    "label": r["label"],
                    "color": r["color"],
                    "is_builtin": bool(r["is_builtin"]),
                    "include_in_party_tally": bool(r["include_in_party_tally"]),
                    "sort_order": int(r["sort_order"]),
                }

            party_categories = {
                r["party_name"]: r["category_code"]
                for r in conn.execute("SELECT party_name, category_code FROM party_categories").fetchall()
            }

            return {
                "home_branch": (settings_map.get("home_branch") or default_home_branch or "SHILLONG").strip().upper(),
                "aliases": aliases,
                "txn_overrides": txn_overrides,
                "party_remarks": party_remarks,
                "dismissed_suggestions": dismissed_suggestions,
                "excluded_files": excluded_files,
                "tabular_mappings": tabular_mappings,
                "statement_opening_overrides": statement_opening_overrides,
                "statement_modes": statement_modes,
                "deduplicate_overlaps": settings_map.get("deduplicate_overlaps", "1") != "0",
                "manual_transactions": manual_transactions,
                "categories": categories,
                "party_categories": party_categories,
            }
        finally:
            conn.close()

    def get_setting(self, key: str, default: str = "") -> str:
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row is not None else default
        finally:
            conn.close()

    def set_setting(self, key: str, value: str) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (key, value))
        finally:
            conn.close()

    def upsert_aliases(self, updates: dict[str, str], delete_keys: Iterable[str] = ()) -> None:
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                del_list = [(k,) for k in delete_keys if k]
                if del_list:
                    conn.executemany("DELETE FROM aliases WHERE raw_name = ?", del_list)
                up_list = [(k, v, now_str) for k, v in updates.items() if k and v and k != v]
                if up_list:
                    conn.executemany(
                        "INSERT OR REPLACE INTO aliases(raw_name, canonical_name, updated_at) VALUES (?, ?, ?)",
                        up_list,
                    )
        finally:
            conn.close()

    def delete_alias_and_dismiss(self, raw_name: str, old_canonical: str = "") -> None:
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM aliases WHERE raw_name = ?", (raw_name,))
                if raw_name and old_canonical and raw_name != old_canonical:
                    pa, pb = (raw_name, old_canonical) if raw_name <= old_canonical else (old_canonical, raw_name)
                    conn.execute(
                        "INSERT OR IGNORE INTO dismissed_suggestions(party_a, party_b, created_at) VALUES (?, ?, ?)",
                        (pa, pb, now_str),
                    )
        finally:
            conn.close()

    def add_dismissed_suggestion(self, a: str, b: str) -> None:
        a_u, b_u = a.strip().upper(), b.strip().upper()
        if not a_u or not b_u:
            return
        pa, pb = (a_u, b_u) if a_u <= b_u else (b_u, a_u)
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO dismissed_suggestions(party_a, party_b, created_at) VALUES (?, ?, ?)",
                    (pa, pb, now_str),
                )
        finally:
            conn.close()

    def set_party_remark(self, party: str, remark: str) -> None:
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                if remark:
                    conn.execute(
                        "INSERT OR REPLACE INTO party_remarks(party_name, remark, updated_at) VALUES (?, ?, ?)",
                        (party, remark, now_str),
                    )
                else:
                    conn.execute("DELETE FROM party_remarks WHERE party_name = ?", (party,))
        finally:
            conn.close()

    def set_txn_override(self, txn_id: str, override: dict | None) -> None:
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                if override is None:
                    conn.execute("DELETE FROM txn_overrides WHERE txn_id = ?", (txn_id,))
                else:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO txn_overrides(
                            txn_id, party_name, entity_group, remark, txn_type, amount,
                            recalc_balance, cascade_balance, particulars, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            txn_id,
                            str(override.get("party_name") or "").strip().upper(),
                            str(override.get("entity_group") or "").strip(),
                            str(override.get("remark") or ""),
                            str(override.get("txn_type") or "").strip().upper(),
                            str(override.get("amount") or "").strip(),
                            1 if override.get("recalc_balance") else 0,
                            1 if override.get("cascade_balance") else 0,
                            str(override.get("particulars") or "").strip(),
                            now_str,
                        ),
                    )
        finally:
            conn.close()

    def upsert_manual_transaction(self, entry: dict) -> None:
        now_str = _now_str()
        created = str(entry.get("created_at") or now_str)
        bal = entry.get("balance")
        bal_str = None if bal in (None, "") else str(bal).strip()
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO manual_transactions(
                        txn_id, source_file, date, particulars, chq_no, withdrawal, deposit,
                        balance, balance_type, page_no, insert_after_txn_id, party_name,
                        entity_group, remark, recalc_balance, cascade_balance, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(entry["txn_id"]),
                        str(entry["source_file"]),
                        str(entry["date"]),
                        str(entry["particulars"]).strip(),
                        str(entry.get("chq_no") or "").strip(),
                        str(entry.get("withdrawal") or "0.00"),
                        str(entry.get("deposit") or "0.00"),
                        bal_str,
                        str(entry.get("balance_type") or "Cr"),
                        int(entry.get("page_no") or 1),
                        str(entry.get("insert_after_txn_id") or ""),
                        str(entry.get("party_name") or "").strip().upper(),
                        str(entry.get("entity_group") or "").strip(),
                        str(entry.get("remark") or "").strip(),
                        1 if entry.get("recalc_balance", True) else 0,
                        1 if entry.get("cascade_balance", False) else 0,
                        created,
                        now_str,
                    ),
                )
        finally:
            conn.close()

    def delete_manual_transaction(self, txn_id: str) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM txn_overrides WHERE txn_id = ?", (txn_id,))
                conn.execute("DELETE FROM manual_transactions WHERE txn_id = ?", (txn_id,))
        finally:
            conn.close()

    def set_statement_opening_override(self, source_file: str, opening_balance: str | None) -> None:
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                if opening_balance is None or not str(opening_balance).strip():
                    conn.execute("DELETE FROM statement_opening_overrides WHERE source_file = ?", (source_file,))
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO statement_opening_overrides(source_file, opening_balance, updated_at) VALUES (?, ?, ?)",
                        (source_file, str(opening_balance).strip(), now_str),
                    )
        finally:
            conn.close()

    def set_file_excluded(self, source_file: str, excluded: bool) -> None:
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                if excluded:
                    conn.execute(
                        "INSERT OR IGNORE INTO excluded_files(source_file, excluded_at) VALUES (?, ?)",
                        (source_file, now_str),
                    )
                else:
                    conn.execute("DELETE FROM excluded_files WHERE source_file = ?", (source_file,))
        finally:
            conn.close()

    def set_tabular_mapping(self, source_file: str, mapping: dict | None) -> None:
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                if mapping is None:
                    conn.execute("DELETE FROM tabular_mappings WHERE source_file = ?", (source_file,))
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO tabular_mappings(source_file, mapping_json, updated_at) VALUES (?, ?, ?)",
                        (source_file, json.dumps(mapping, ensure_ascii=False), now_str),
                    )
        finally:
            conn.close()

    def upsert_category(
        self,
        code: str,
        label: str,
        color: str = "",
        is_builtin: bool = False,
        include_in_party_tally: bool = True,
        sort_order: int = 100,
    ) -> None:
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO categories(
                        code, label, color, is_builtin, include_in_party_tally, sort_order, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        code.strip().upper(),
                        label.strip(),
                        color.strip(),
                        1 if is_builtin else 0,
                        1 if include_in_party_tally else 0,
                        int(sort_order),
                        now_str,
                    ),
                )
        finally:
            conn.close()

    def delete_category(self, code: str, reassign_to: str = "THIRD_PARTY") -> None:
        code_u = code.strip().upper()
        target_u = (reassign_to or "THIRD_PARTY").strip().upper()
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM categories WHERE code = ? AND is_builtin = 0", (code_u,))
                if target_u and target_u != code_u:
                    conn.execute(
                        "UPDATE party_categories SET category_code = ?, updated_at = ? WHERE category_code = ?",
                        (target_u, now_str, code_u),
                    )
                    conn.execute(
                        "UPDATE txn_overrides SET entity_group = ?, updated_at = ? WHERE entity_group = ?",
                        (target_u, now_str, code_u),
                    )
                    conn.execute(
                        "UPDATE manual_transactions SET entity_group = ?, updated_at = ? WHERE entity_group = ?",
                        (target_u, now_str, code_u),
                    )
                else:
                    conn.execute("DELETE FROM party_categories WHERE category_code = ?", (code_u,))
                    conn.execute(
                        "UPDATE txn_overrides SET entity_group = '', updated_at = ? WHERE entity_group = ?",
                        (now_str, code_u),
                    )
                    conn.execute(
                        "UPDATE manual_transactions SET entity_group = '', updated_at = ? WHERE entity_group = ?",
                        (now_str, code_u),
                    )
        finally:
            conn.close()

    def set_party_category(self, party_name: str, category_code: str) -> None:
        party_u = party_name.strip().upper()
        cat_u = category_code.strip().upper()
        if not party_u:
            return
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                if cat_u:
                    conn.execute(
                        "INSERT OR REPLACE INTO party_categories(party_name, category_code, updated_at) VALUES (?, ?, ?)",
                        (party_u, cat_u, now_str),
                    )
                else:
                    conn.execute("DELETE FROM party_categories WHERE party_name = ?", (party_u,))
        finally:
            conn.close()

    def bulk_set_party_categories(self, party_names: Iterable[str], category_code: str) -> None:
        cat_u = category_code.strip().upper()
        names = [str(p).strip().upper() for p in party_names if str(p).strip()]
        if not names:
            return
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                if cat_u:
                    conn.executemany(
                        "INSERT OR REPLACE INTO party_categories(party_name, category_code, updated_at) VALUES (?, ?, ?)",
                        [(n, cat_u, now_str) for n in names],
                    )
                else:
                    conn.executemany(
                        "DELETE FROM party_categories WHERE party_name = ?",
                        [(n,) for n in names],
                    )
        finally:
            conn.close()

    def rename_party_category_key(self, old_name: str, new_name: str) -> None:
        old_u = old_name.strip().upper()
        new_u = new_name.strip().upper()
        if not old_u or not new_u or old_u == new_u:
            return
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                row = conn.execute(
                    "SELECT category_code FROM party_categories WHERE party_name = ?",
                    (old_u,),
                ).fetchone()
                if row is not None:
                    existing_new = conn.execute(
                        "SELECT 1 FROM party_categories WHERE party_name = ?",
                        (new_u,),
                    ).fetchone()
                    if existing_new is None:
                        conn.execute(
                            "INSERT OR REPLACE INTO party_categories(party_name, category_code, updated_at) VALUES (?, ?, ?)",
                            (new_u, row["category_code"], now_str),
                        )
                    conn.execute("DELETE FROM party_categories WHERE party_name = ?", (old_u,))
        finally:
            conn.close()

    def rename_override_party_names(self, old_names: Iterable[str], new_name: str) -> int:
        new_u = str(new_name or "").strip().upper()
        old_list = sorted({str(n).strip().upper() for n in old_names if str(n).strip() and str(n).strip().upper() != new_u})
        if not old_list or not new_u:
            return 0
        placeholders = ",".join("?" for _ in old_list)
        now_str = _now_str()
        conn = self._connect()
        try:
            with conn:
                cur1 = conn.execute(
                    f"UPDATE txn_overrides SET party_name = ?, updated_at = ? WHERE party_name IN ({placeholders})",
                    [new_u, now_str, *old_list],
                )
                cur2 = conn.execute(
                    f"UPDATE manual_transactions SET party_name = ?, updated_at = ? WHERE party_name IN ({placeholders})",
                    [new_u, now_str, *old_list],
                )
                return (cur1.rowcount or 0) + (cur2.rowcount or 0)
        finally:
            conn.close()
