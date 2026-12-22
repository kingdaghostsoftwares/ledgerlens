"""Same-account statement overlap detection and safe occurrence-counted transaction deduplication."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
import re

from parsers.models import ParsedStatement, ReconciliationReport
from .classifier import CleanedTransaction

_DATE_FORMATS = ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d-%m-%y", "%d/%m/%y", "%d %b %Y", "%d-%b-%Y")


def _norm_bank(bank_name: str) -> str:
    b = re.sub(r"\s+", " ", str(bank_name or "").strip().upper())
    for key, canon in (
        ("STATE BANK OF INDIA", "SBI"),
        ("STATE BANK", "SBI"),
        ("SBI", "SBI"),
        ("SOUTH INDIAN BANK", "SIB"),
        ("SOUTH INDIAN", "SIB"),
        ("SIB", "SIB"),
        ("HDFC", "HDFC"),
        ("ICICI", "ICICI"),
        ("IDFC", "IDFC"),
        ("FEDERAL", "FEDERAL"),
    ):
        if key in b:
            return canon
    return b


def _norm_acct(account_no: str) -> str:
    s = re.sub(r"[^A-Z0-9]", "", str(account_no or "").upper())
    if not s:
        return ""
    stripped = s.lstrip("0")
    return stripped or "0"


def _normalize_particulars(text: str) -> str:
    s = str(text or "").upper()
    s = re.sub(r"\s*([/:\-])\s*", r"\1", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _parse_date_str(s: str) -> date | None:
    cleaned = re.sub(r"\s+", " ", str(s or "").strip())
    if not cleaned:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _statement_date_range(st: ParsedStatement, rows: list[CleanedTransaction]) -> tuple[date, date] | None:
    p_from = _parse_date_str(st.metadata.period_from)
    p_to = _parse_date_str(st.metadata.period_to)
    if p_from and p_to and p_from > p_to:
        p_from, p_to = p_to, p_from

    txn_dates = [r.date for r in rows]
    min_txn = min(txn_dates) if txn_dates else None
    max_txn = max(txn_dates) if txn_dates else None

    if p_from and p_to and min_txn and max_txn:
        return min(p_from, min_txn), max(p_to, max_txn)
    if p_from and p_to:
        return p_from, p_to
    if min_txn and max_txn:
        return min_txn, max_txn
    return None


def _statement_rank_key(
    st: ParsedStatement,
    eff_rec: ReconciliationReport,
    start_d: date,
    end_d: date,
    row_count: int,
) -> tuple:
    """Deterministic priority key (smaller sorts first = higher winner priority)."""
    return (
        0 if eff_rec.is_verified else 1,
        1 if st.metadata.is_ocr else 0,
        -((end_d - start_d).days),
        -row_count,
        st.metadata.source_file,
    )


def _dedup_key(t: CleanedTransaction) -> tuple:
    bal_q = t.balance.quantize(Decimal("0.01")) if t.balance is not None else None
    return (
        _norm_acct(t.account_no),
        t.date.isoformat(),
        t.withdrawal.quantize(Decimal("0.01")),
        t.deposit.quantize(Decimal("0.01")),
        bal_q,
        _normalize_particulars(t.particulars),
    )


def analyze_overlaps_and_deduplicate(
    included_statements: list[ParsedStatement],
    rows_by_file: dict[str, list[CleanedTransaction]],
    effective_recs: dict[str, ReconciliationReport],
    deduplicate_enabled: bool = True,
) -> dict:
    """Detect same-account overlaps across included statements and safely suppress duplicate rows."""
    for rows in rows_by_file.values():
        for t in rows:
            t.is_duplicate = False
            t.duplicate_of_file = ""
            t.duplicate_of_txn_id = ""

    per_file: dict[str, dict] = {}
    for st in included_statements:
        fn = st.metadata.source_file
        per_file[fn] = {
            "has_overlap": False,
            "is_fully_covered": False,
            "covered_by_file": "",
            "suppressed_duplicate_count": 0,
            "matched_duplicate_count": 0,
            "overlaps": [],
        }

    # Group included statements by (normalized bank, normalized account_no)
    acct_groups: dict[tuple[str, str], list[tuple[ParsedStatement, date, date, list[CleanedTransaction]]]] = defaultdict(list)
    for st in included_statements:
        acct_norm = _norm_acct(st.metadata.account_no)
        if not acct_norm:
            continue
        rows = rows_by_file.get(st.metadata.source_file, [])
        drange = _statement_date_range(st, rows)
        if drange is None:
            continue
        bank_norm = _norm_bank(st.metadata.bank_name)
        acct_groups[(bank_norm, acct_norm)].append((st, drange[0], drange[1], rows))

    pairs_summary: list[dict] = []
    suppressed_total = 0
    matched_total = 0

    for (_bank_norm, _acct_norm), entries in acct_groups.items():
        if len(entries) < 2:
            continue

        # Sort highest priority winner first
        entries.sort(
            key=lambda item: _statement_rank_key(
                item[0],
                effective_recs.get(item[0].metadata.source_file, item[0].reconciliation),
                item[1],
                item[2],
                len(item[3]),
            )
        )

        # Track rows matched as duplicates across higher-priority files (even when dedup toggle is off)
        virtually_suppressed_ids: set[str] = set()
        pair_windows: dict[tuple[str, str], tuple[date, date]] = {}
        pair_matched_counts: dict[tuple[str, str], int] = defaultdict(int)
        pair_meta_list: list[tuple[int, int, date, date, bool, bool]] = []

        n = len(entries)
        for i in range(n):
            st_hi, start_hi, end_hi, _rows_hi = entries[i]
            hi_name = st_hi.metadata.source_file
            for j in range(i + 1, n):
                st_lo, start_lo, end_lo, _rows_lo = entries[j]
                lo_name = st_lo.metadata.source_file
                ov_start = max(start_hi, start_lo)
                ov_end = min(end_hi, end_lo)
                if ov_start > ov_end:
                    continue

                pair_windows[(hi_name, lo_name)] = (ov_start, ov_end)
                # Higher-ranked statement (winner) is never marked covered by a lower-ranked one.
                lo_covered_by_hi = start_hi <= start_lo and end_hi >= end_lo
                hi_covered_by_lo = False
                pair_meta_list.append((i, j, ov_start, ov_end, lo_covered_by_hi, hi_covered_by_lo))

        if not pair_meta_list:
            continue

        # Occurrence-counted matching for each lower-ranked statement against overlapping higher-ranked ones
        for j in range(1, n):
            st_lo, _start_lo, _end_lo, rows_lo = entries[j]
            lo_name = st_lo.metadata.source_file

            overlapping_his = [
                (i, entries[i][0].metadata.source_file, entries[i][3], pair_windows[(entries[i][0].metadata.source_file, lo_name)])
                for i in range(j)
                if (entries[i][0].metadata.source_file, lo_name) in pair_windows
            ]
            if not overlapping_his:
                continue

            # Build per-S_lo candidate pool from active (non-suppressed) rows of overlapping higher-priority files
            pool: dict[tuple, list[tuple[str, date, date, CleanedTransaction]]] = defaultdict(list)
            for _i, hi_name, rows_hi, (ov_start, ov_end) in overlapping_his:
                for h in sorted(rows_hi, key=lambda r: (r.page_no, r.row_idx)):
                    if h.txn_id in virtually_suppressed_ids:
                        continue
                    if ov_start <= h.date <= ov_end:
                        pool[_dedup_key(h)].append((hi_name, ov_start, ov_end, h))

            used_winner_indices: dict[tuple, set[int]] = defaultdict(set)

            for t in sorted(rows_lo, key=lambda r: (r.page_no, r.row_idx)):
                if not any(ov_s <= t.date <= ov_e for _, _, _, (ov_s, ov_e) in overlapping_his):
                    continue
                k = _dedup_key(t)
                cands = pool.get(k)
                if not cands:
                    continue
                used_set = used_winner_indices[k]
                matched_idx: int | None = None
                matched_hi_name = ""
                matched_winner: CleanedTransaction | None = None
                for ci, (hi_name, ov_s, ov_e, h) in enumerate(cands):
                    if ci in used_set:
                        continue
                    if ov_s <= t.date <= ov_e:
                        matched_idx = ci
                        matched_hi_name = hi_name
                        matched_winner = h
                        break
                if matched_idx is not None and matched_winner is not None:
                    used_set.add(matched_idx)
                    virtually_suppressed_ids.add(t.txn_id)
                    pair_matched_counts[(matched_hi_name, lo_name)] += 1
                    per_file[lo_name]["matched_duplicate_count"] += 1
                    matched_total += 1
                    if deduplicate_enabled:
                        t.is_duplicate = True
                        t.duplicate_of_file = matched_hi_name
                        t.duplicate_of_txn_id = matched_winner.txn_id
                        per_file[lo_name]["suppressed_duplicate_count"] += 1
                        suppressed_total += 1

        # Assemble per_file overlap entries & pair audit alerts
        for i, j, ov_start, ov_end, lo_covered_by_hi, hi_covered_by_lo in pair_meta_list:
            st_hi, _s_hi, _e_hi, rows_hi = entries[i]
            st_lo, _s_lo, _e_lo, rows_lo = entries[j]
            hi_name = st_hi.metadata.source_file
            lo_name = st_lo.metadata.source_file

            matched_cnt = pair_matched_counts.get((hi_name, lo_name), 0)
            suppressed_cnt = matched_cnt if deduplicate_enabled else 0
            ov_from_disp = ov_start.strftime("%d-%m-%Y")
            ov_to_disp = ov_end.strftime("%d-%m-%Y")
            ov_from_iso = ov_start.isoformat()
            ov_to_iso = ov_end.isoformat()

            hi_rows_in_win = sum(1 for r in rows_hi if ov_start <= r.date <= ov_end)
            lo_rows_in_win = sum(1 for r in rows_lo if ov_start <= r.date <= ov_end)

            per_file[hi_name]["has_overlap"] = True
            per_file[lo_name]["has_overlap"] = True

            lo_fully_matched = lo_covered_by_hi and (lo_rows_in_win == 0 or matched_cnt == lo_rows_in_win)
            if lo_fully_matched:
                lo_type = "full_covered"
                hi_type = "covers_other"
                per_file[lo_name]["is_fully_covered"] = True
                if not per_file[lo_name]["covered_by_file"]:
                    per_file[lo_name]["covered_by_file"] = hi_name
                pair_type = "full"
                covered_file = lo_name
            else:
                lo_type = "partial"
                hi_type = "partial"
                pair_type = "partial"
                covered_file = ""

            per_file[lo_name]["overlaps"].append(
                {
                    "other_file": hi_name,
                    "overlap_from": ov_from_disp,
                    "overlap_to": ov_to_disp,
                    "overlap_from_iso": ov_from_iso,
                    "overlap_to_iso": ov_to_iso,
                    "overlap_type": lo_type,
                    "is_fully_covered": lo_fully_matched,
                    "covers_other": hi_covered_by_lo,
                    "duplicate_rows_suppressed": suppressed_cnt,
                    "duplicate_rows_in_other": 0,
                    "matched_rows_count": matched_cnt,
                    "overlapping_rows_count": lo_rows_in_win,
                }
            )
            per_file[hi_name]["overlaps"].append(
                {
                    "other_file": lo_name,
                    "overlap_from": ov_from_disp,
                    "overlap_to": ov_to_disp,
                    "overlap_from_iso": ov_from_iso,
                    "overlap_to_iso": ov_to_iso,
                    "overlap_type": hi_type,
                    "is_fully_covered": hi_covered_by_lo,
                    "covers_other": lo_fully_matched,
                    "duplicate_rows_suppressed": 0,
                    "duplicate_rows_in_other": suppressed_cnt,
                    "matched_rows_count": matched_cnt,
                    "overlapping_rows_count": hi_rows_in_win,
                }
            )

            pairs_summary.append(
                {
                    "file_a": hi_name,
                    "file_b": lo_name,
                    "account_no": st_hi.metadata.account_no,
                    "account_label": st_hi.metadata.account_label or st_hi.metadata.bank_name,
                    "overlap_from": ov_from_disp,
                    "overlap_to": ov_to_disp,
                    "overlap_type": pair_type,
                    "covered_file": covered_file,
                    "suppressed_count": suppressed_cnt,
                    "matched_count": matched_cnt,
                    "dedup_enabled": bool(deduplicate_enabled),
                }
            )

    return {
        "per_file": per_file,
        "pairs": pairs_summary,
        "suppressed_total": suppressed_total,
        "matched_total": matched_total,
        "dedup_enabled": bool(deduplicate_enabled),
    }
