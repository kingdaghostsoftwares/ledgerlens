"""Per-client SQLite store for parsed statements and raw transactions."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from parsers.models import (
    PageCheck,
    ParsedStatement,
    RawTransaction,
    ReconciliationReport,
    StatementMetadata,
)

SCHEMA_VERSION = 1


def _dec_to_str(val: Decimal | None) -> str | None:
    return None if val is None else str(val)


def _str_to_dec(val: str | None) -> Decimal | None:
    return None if val is None else Decimal(val)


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
            """
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            with conn:
                has_meta = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
                ).fetchone()
                if has_meta:
                    row = conn.execute(
                        "SELECT value FROM meta WHERE key='schema_version'"
                    ).fetchone()
                    if row is not None and int(row["value"]) == SCHEMA_VERSION:
                        return
                conn.executescript(
                    """
                    DROP TABLE IF EXISTS raw_transactions;
                    DROP TABLE IF EXISTS statements;
                    DROP TABLE IF EXISTS meta;
                    """
                )
                self._create_tables(conn)
        finally:
            conn.close()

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
                SELECT file_size, file_mtime_ns, mapping_hash, is_readonly, metadata_json, reconciliation_json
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
        now_str = datetime.now().isoformat(timespec="seconds")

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
                conn.execute("DELETE FROM statements WHERE source_file = ?", (source_file,))
        finally:
            conn.close()

    def prune_missing(self, valid_source_files: set[str]) -> None:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT source_file FROM statements").fetchall()
            to_delete = [r["source_file"] for r in rows if r["source_file"] not in valid_source_files]
            if to_delete:
                with conn:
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
