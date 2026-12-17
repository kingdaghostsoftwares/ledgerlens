"""Alias normalization, dynamic reconciliation overrides, and RapidFuzz duplicate suggestion engine."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
from rapidfuzz import fuzz, process

from parsers.models import PageCheck, ParsedStatement, ReconciliationReport
from .classifier import CleanedTransaction, _is_home_branch

DEFAULT_STATE = {
    "home_branch": "SHILLONG",
    "aliases": {},
    "txn_overrides": {},
    "party_remarks": {},
    "dismissed_suggestions": [],
    "excluded_files": [],
    "tabular_mappings": {},
    "statement_opening_overrides": {},
    "deduplicate_overlaps": True,
}

_BF_ERR_RE = re.compile(r"from\s+Brought\s+Forward\s+(-?[\d.]+)", re.IGNORECASE)


def load_workspace_state(state_path: str | Path) -> dict:
    """Load persisted rules/remarks JSON or return clean defaults."""
    path = Path(state_path)
    if not path.exists():
        return {
            "home_branch": "SHILLONG",
            "aliases": {},
            "txn_overrides": {},
            "party_remarks": {},
            "dismissed_suggestions": [],
            "excluded_files": [],
            "tabular_mappings": {},
            "statement_opening_overrides": {},
            "deduplicate_overlaps": True,
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        merged = {**DEFAULT_STATE, **data}
        merged["aliases"] = dict(merged.get("aliases") or {})
        merged["txn_overrides"] = dict(merged.get("txn_overrides") or {})
        merged["party_remarks"] = dict(merged.get("party_remarks") or {})
        merged["dismissed_suggestions"] = list(merged.get("dismissed_suggestions") or [])
        merged["excluded_files"] = list(merged.get("excluded_files") or [])
        merged["tabular_mappings"] = dict(merged.get("tabular_mappings") or {})
        merged["statement_opening_overrides"] = dict(merged.get("statement_opening_overrides") or {})
        merged["deduplicate_overlaps"] = bool(merged.get("deduplicate_overlaps", True))
        return merged
    except Exception:
        return dict(DEFAULT_STATE)


def save_workspace_state(state_path: str | Path, state: dict) -> None:
    """Persist workspace state atomically."""
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def resolve_alias(name: str, aliases: dict[str, str]) -> str:
    """Follow alias chain up to 10 hops to canonical name."""
    cur = name
    seen = set()
    for _ in range(10):
        nxt = aliases.get(cur)
        if not nxt or nxt in seen:
            break
        seen.add(cur)
        cur = nxt
    return cur


def _parse_dec_safe(val: object) -> Decimal | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def _resolve_opening_balance(statement: ParsedStatement, state: dict) -> Decimal | None:
    """Determine Row 1 opening/brought-forward balance from user override, parser report, or legacy error text."""
    opening_ovs = state.get("statement_opening_overrides") or {}
    ov_val = _parse_dec_safe(opening_ovs.get(statement.metadata.source_file))
    if ov_val is not None:
        return ov_val
    if statement.reconciliation.brought_forward is not None:
        return statement.reconciliation.brought_forward
    for err in statement.reconciliation.balance_errors or ():
        m = _BF_ERR_RE.search(err)
        if m:
            parsed = _parse_dec_safe(m.group(1))
            if parsed is not None:
                return parsed
    return None


def reconcile_statement_transactions(
    statement: ParsedStatement,
    stmt_cleaned: list[CleanedTransaction],
    state: dict,
    preserve_order: bool = False,
) -> ReconciliationReport:
    """Apply numeric transaction overrides, auto-calculate edited balances, and re-verify a statement."""
    if not preserve_order:
        stmt_cleaned.sort(key=lambda t: (t.page_no, t.row_idx))
    overrides = state.get("txn_overrides") or {}
    opening_ovs = state.get("statement_opening_overrides") or {}
    src_file = statement.metadata.source_file
    manual_by_id = {
        m["txn_id"]: m
        for m in (state.get("manual_transactions") or [])
        if m.get("source_file") == src_file and m.get("txn_id")
    }
    opening_bal = _resolve_opening_balance(statement, state)
    has_opening_ov = src_file in opening_ovs and _parse_dec_safe(opening_ovs.get(src_file)) is not None

    balance_errors: list[str] = []
    cascading = False
    any_edited = has_opening_ov or bool(manual_by_id)

    for idx, t in enumerate(stmt_cleaned):
        t.stmt_seq = idx + 1
        t.original_withdrawal = t.withdrawal
        t.original_deposit = t.deposit
        t.original_balance = t.balance
        t.is_first_row_in_statement = idx == 0
        t.has_balance_mismatch = False
        t.expected_balance = None
        t.mismatch_note = ""

        if idx == 0:
            if opening_bal is not None:
                t.prev_balance = opening_bal
            elif t.original_balance is not None:
                t.prev_balance = (t.original_balance - t.original_deposit + t.original_withdrawal).quantize(
                    Decimal("0.01")
                )
            else:
                t.prev_balance = None
        else:
            t.prev_balance = stmt_cleaned[idx - 1].balance

        m_entry = manual_by_id.get(t.txn_id) if t.is_manual_row else None
        if t.is_manual_row:
            t.is_manually_edited = True
            any_edited = True
            if m_entry and m_entry.get("cascade_balance"):
                cascading = True

        ov = overrides.get(t.txn_id)
        numeric_edited = False
        if ov:
            t.is_manually_edited = True
            any_edited = True
            ov_type = str(ov.get("txn_type") or "").strip().upper()
            ov_amt = _parse_dec_safe(ov.get("amount"))
            if ov_type in ("WITHDRAWAL", "DEPOSIT") and ov_amt is not None and ov_amt >= Decimal("0.00"):
                if ov_type == "DEPOSIT":
                    t.deposit = ov_amt
                    t.withdrawal = Decimal("0.00")
                else:
                    t.withdrawal = ov_amt
                    t.deposit = Decimal("0.00")
                numeric_edited = True
            if ov.get("cascade_balance"):
                cascading = True

        manual_recalc = bool(t.is_manual_row and (t.balance is None or (m_entry and m_entry.get("recalc_balance"))))
        should_recalc = (
            numeric_edited
            or manual_recalc
            or bool(ov and ov.get("recalc_balance"))
            or cascading
            or (idx == 0 and has_opening_ov)
        )
        if should_recalc:
            base = t.prev_balance if t.prev_balance is not None else Decimal("0.00")
            t.balance = (base + t.deposit - t.withdrawal).quantize(Decimal("0.01"))
            t.balance_type = "Dr" if t.balance < Decimal("0.00") else "Cr"

        if idx == 0:
            if opening_bal is not None and t.balance is not None:
                exp0 = (opening_bal + t.deposit - t.withdrawal).quantize(Decimal("0.01"))
                if exp0 != t.balance:
                    t.has_balance_mismatch = True
                    t.expected_balance = exp0
                    t.mismatch_note = (
                        f"Row 1 ({t.date}): expected {exp0:.2f} from Brought Forward {opening_bal:.2f}, found {t.balance:.2f}"
                    )
                    balance_errors.append(t.mismatch_note)
        else:
            prev_b = stmt_cleaned[idx - 1].balance
            if prev_b is not None and t.balance is not None:
                exp = (prev_b + t.deposit - t.withdrawal).quantize(Decimal("0.01"))
                if exp != t.balance:
                    t.has_balance_mismatch = True
                    t.expected_balance = exp
                    t.mismatch_note = (
                        f"Page {t.page_no} Row {t.row_idx} ({t.date}): expected {exp:.2f}, found {t.balance:.2f}"
                    )
                    balance_errors.append(t.mismatch_note)

    tot_w = sum((t.withdrawal for t in stmt_cleaned), Decimal("0.00"))
    tot_d = sum((t.deposit for t in stmt_cleaned), Decimal("0.00"))
    closing = stmt_cleaned[-1].balance if stmt_cleaned else None

    orig_rep = statement.reconciliation
    by_page: dict[int, list[CleanedTransaction]] = defaultdict(list)
    for t in stmt_cleaned:
        by_page[t.page_no].append(t)

    new_page_checks: list[PageCheck] = []
    for pc in orig_rep.page_checks:
        if pc.note == "Statement Page Total":
            cw = tot_w
            cd = tot_d
            cb = closing
        else:
            p_rows = by_page.get(pc.page_no, [])
            cw = sum((r.withdrawal for r in p_rows), Decimal("0.00"))
            cd = sum((r.deposit for r in p_rows), Decimal("0.00"))
            cb = p_rows[-1].balance if p_rows else None
        ok = (
            (pc.expected_w is None or cw == pc.expected_w)
            and (pc.expected_d is None or cd == pc.expected_d)
            and (pc.expected_closing_balance is None or cb == pc.expected_closing_balance)
        )
        new_page_checks.append(
            PageCheck(
                page_no=pc.page_no,
                computed_w=cw,
                expected_w=pc.expected_w,
                computed_d=cd,
                expected_d=pc.expected_d,
                closing_balance=cb,
                expected_closing_balance=pc.expected_closing_balance,
                ok=ok,
                note=pc.note,
            )
        )

    is_verified = (
        len(stmt_cleaned) > 0
        and len(balance_errors) == 0
        and all(pc.ok for pc in new_page_checks)
        and (orig_rep.expected_withdrawals is None or tot_w == orig_rep.expected_withdrawals)
        and (orig_rep.expected_deposits is None or tot_d == orig_rep.expected_deposits)
        and (orig_rep.expected_closing_balance is None or closing == orig_rep.expected_closing_balance)
    )
    ver_mode = orig_rep.verification_mode
    if any_edited and "Human-Edited" not in ver_mode:
        ver_mode = f"{ver_mode} (Human-Edited)"

    return ReconciliationReport(
        source_file=orig_rep.source_file,
        txn_count=len(stmt_cleaned),
        computed_withdrawals=tot_w,
        expected_withdrawals=orig_rep.expected_withdrawals,
        computed_deposits=tot_d,
        expected_deposits=orig_rep.expected_deposits,
        closing_balance=closing,
        expected_closing_balance=orig_rep.expected_closing_balance,
        page_checks=new_page_checks,
        balance_errors=balance_errors,
        is_verified=is_verified,
        verification_mode=ver_mode,
        brought_forward=opening_bal,
    )


def apply_workspace_rules(
    txns: list[CleanedTransaction],
    state: dict,
    account_home_branches: dict[str, str] | None = None,
) -> list[CleanedTransaction]:
    """Apply per-account Home Branch setting, alias merges, and per-transaction overrides."""
    default_home = (state.get("home_branch") or "SHILLONG").strip().upper()
    acct_branches = {str(k): str(v).strip().upper() for k, v in (account_home_branches or {}).items()}
    aliases = state.get("aliases") or {}
    overrides = state.get("txn_overrides") or {}

    for t in txns:
        # Dynamic re-evaluation of Home vs Other Branch for cash deposits (per account if configured)
        if t.channel == "CASH DEPOSIT" and t.cash_branch:
            eff_home = acct_branches.get(t.account_no, default_home)
            if _is_home_branch(t.cash_branch, eff_home):
                t.entity_group = "CASH_HOME_BRANCH"
                t.cash_scope = "HOME_BRANCH"
            else:
                t.entity_group = "CASH_OTHER_BRANCH"
                t.cash_scope = "OTHER_BRANCH"

        # Apply alias mapping
        t.party_name = resolve_alias(t.raw_party, aliases)

        # Apply per-transaction override if any
        ov = overrides.get(t.txn_id)
        if ov:
            t.is_manually_edited = True
            if ov.get("particulars"):
                t.particulars = str(ov["particulars"]).strip()
            if ov.get("party_name"):
                t.party_name = resolve_alias(str(ov["party_name"]).strip().upper(), aliases)
            if ov.get("entity_group"):
                t.entity_group = str(ov["entity_group"]).strip()
            if "remark" in ov:
                t.remark = str(ov["remark"] or "")

    return txns


def _strip_alnum(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


_HONORIFIC_PREFIX_RE = re.compile(r"^(?:M/S|MS|MR|MRS|SHRI|SMT|DR)\.?\s+", re.IGNORECASE)
_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:PRIVATE\s+LIMITED|PVT\.?\s*LTD\.?|LIMITED|LTD\.?|LLP|COMPANY|CO\.?|ENTERPRISES|ENTERPRISE|CORPORATION|CORP\.?)\b",
    re.IGNORECASE,
)


def _core_party_key(name: str) -> tuple[str, bool]:
    """Return (alnum_core_name, had_legal_suffix) after stripping titles & legal entity suffixes."""
    s = re.sub(r"\s+", " ", name.upper()).strip()
    s = _HONORIFIC_PREFIX_RE.sub("", s).strip()
    s_no_suf = _LEGAL_SUFFIX_RE.sub(" ", s)
    had_suffix = s_no_suf != s
    return _strip_alnum(s_no_suf), had_suffix


def _is_multiword_prefix_match(a: str, b: str, sa: str, sb: str) -> bool:
    if min(len(sa), len(sb)) < 8:
        return False
    shorter = a if len(sa) <= len(sb) else b
    if len(shorter.split()) < 2:
        return False
    return sa.startswith(sb) or sb.startswith(sa)


def _score_name_pair(
    a: str,
    b: str,
    sa: str,
    sb: str,
    pre_ratio: int | None = None,
    core_a: tuple[str, bool] | None = None,
    core_b: tuple[str, bool] | None = None,
) -> tuple[int, str]:
    if sa == sb:
        return 100, "Exact match ignoring spaces"
    if min(len(sa), len(sb)) >= 10 and (sa.startswith(sb) or sb.startswith(sa)):
        return 95, "Truncated name prefix match"
    ca, has_suf_a = core_a if core_a is not None else _core_party_key(a)
    cb, has_suf_b = core_b if core_b is not None else _core_party_key(b)
    if ca and ca == cb and (len(ca) >= 6 or (len(ca) >= 4 and has_suf_a and has_suf_b)):
        return 96, "Same business name (suffix/title normalized)"
    if _is_multiword_prefix_match(a, b, sa, sb):
        return 93, "Same party name with branch/location suffix"
    # Fast length-ratio pre-filter: token_sort_ratio cannot reach 84% if lengths differ by > ~28%
    if pre_ratio is None:
        la, lb = len(a), len(b)
        if la and lb and (min(la, lb) / max(la, lb)) < 0.72:
            return 0, ""
    ratio = int(pre_ratio if pre_ratio is not None else fuzz.token_sort_ratio(a, b, score_cutoff=84))
    if ratio >= 84:
        return ratio, f"Similar spelling ({ratio}%)"
    return 0, ""


def find_merge_suggestions(
    txns: list[CleanedTransaction],
    state: dict,
    max_suggestions: int = 100,
    min_score: int = 84,
    max_score: int = 100,
) -> list[dict]:
    """Suggest likely duplicate counterparty names for merging, filtered to [min_score, max_score]."""
    dismissed = {tuple(sorted(pair)) for pair in (state.get("dismissed_suggestions") or [])}
    suggestions: list[dict] = []

    for group in ("THIRD_PARTY", "SELF_OWN"):
        counts: dict[str, int] = {}
        for t in txns:
            if t.entity_group == group and t.party_name:
                counts[t.party_name] = counts.get(t.party_name, 0) + 1
        names = sorted(counts.keys())
        n = len(names)
        if n < 2:
            continue

        stripped = [_strip_alnum(name) for name in names]
        cores = [_core_party_key(name) for name in names]

        if n <= 250:
            mat = process.cdist(names, names, scorer=fuzz.token_sort_ratio, score_cutoff=84)
            candidate_pairs: list[tuple[int, int, int | None]] = []
            for i in range(n):
                sa = stripped[i]
                if not sa:
                    continue
                ca, has_suf_a = cores[i]
                row_scores = mat[i]
                for j in range(i + 1, n):
                    sb = stripped[j]
                    if not sb:
                        continue
                    sc = int(row_scores[j])
                    cb, has_suf_b = cores[j]
                    same_core = bool(ca and ca == cb and (len(ca) >= 6 or (len(ca) >= 4 and has_suf_a and has_suf_b)))
                    if (
                        sc >= 84
                        or sa == sb
                        or same_core
                        or (min(len(sa), len(sb)) >= 10 and (sa.startswith(sb) or sb.startswith(sa)))
                        or _is_multiword_prefix_match(names[i], names[j], sa, sb)
                    ):
                        candidate_pairs.append((i, j, sc if sc >= 84 else None))
        else:
            buckets: dict[str, list[int]] = defaultdict(list)
            for idx, name in enumerate(names):
                s = stripped[idx]
                if not s:
                    continue
                buckets[f"E:{s}"].append(idx)
                ck, _ = cores[idx]
                if len(ck) >= 4:
                    buckets[f"C:{ck}"].append(idx)
                if len(s) >= 6:
                    buckets[f"P:{s[:6]}"].append(idx)
                for tok in name.upper().split():
                    tok_clean = re.sub(r"[^A-Z0-9]", "", tok)
                    if len(tok_clean) >= 3:
                        buckets[f"T:{tok_clean[:3]}"].append(idx)

            seen_pairs: set[tuple[int, int]] = set()
            candidate_pairs = []
            for grp_idxs in buckets.values():
                if len(grp_idxs) < 2 or len(grp_idxs) > 80:
                    if len(grp_idxs) > 80:
                        by_s: dict[str, list[int]] = defaultdict(list)
                        for idx in grp_idxs:
                            by_s[stripped[idx]].append(idx)
                        for sub in by_s.values():
                            for k1 in range(len(sub)):
                                for k2 in range(k1 + 1, len(sub)):
                                    p = (sub[k1], sub[k2]) if sub[k1] < sub[k2] else (sub[k2], sub[k1])
                                    if p not in seen_pairs:
                                        seen_pairs.add(p)
                                        candidate_pairs.append((p[0], p[1], None))
                    continue
                for k1 in range(len(grp_idxs)):
                    for k2 in range(k1 + 1, len(grp_idxs)):
                        p = (grp_idxs[k1], grp_idxs[k2]) if grp_idxs[k1] < grp_idxs[k2] else (grp_idxs[k2], grp_idxs[k1])
                        if p not in seen_pairs:
                            seen_pairs.add(p)
                            candidate_pairs.append((p[0], p[1], None))

        for i, j, pre_sc in candidate_pairs:
            a, b = names[i], names[j]
            pair_key = tuple(sorted((a, b)))
            if pair_key in dismissed:
                continue
            sa, sb = stripped[i], stripped[j]
            if not sa or not sb:
                continue
            score, reason = _score_name_pair(a, b, sa, sb, pre_sc, cores[i], cores[j])
            if min_score <= score <= max_score:
                if len(a) > len(b) or (len(a) == len(b) and counts.get(a, 0) >= counts.get(b, 0)):
                    suggested_canonical = a
                else:
                    suggested_canonical = b
                suggestions.append(
                    {
                        "a": a,
                        "b": b,
                        "score": score,
                        "reason": reason,
                        "entity_group": group,
                        "suggested_canonical": suggested_canonical,
                        "count_a": counts.get(a, 0),
                        "count_b": counts.get(b, 0),
                    }
                )

    suggestions.sort(key=lambda s: (-s["score"], s["a"]))
    return suggestions[:max_suggestions] if max_suggestions > 0 else suggestions


def cluster_and_apply_merges(
    pairs: list[tuple[str, str]],
    counts: dict[str, int],
    aliases: dict[str, str],
) -> dict[str, str]:
    """Transitively cluster (a, b) pairs via Union-Find and flatten into `aliases`. Returns changed mappings."""
    if not pairs:
        return {}

    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: str, y: str) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    for a, b in pairs:
        if a and b and a != b:
            union(a, b)

    components: dict[str, list[str]] = defaultdict(list)
    for node in list(parent.keys()):
        components[find(node)].append(node)

    changed: dict[str, str] = {}
    merged_to_canonical: dict[str, str] = {}
    for members in components.values():
        if len(members) < 2:
            continue
        canonical = max(members, key=lambda m: (counts.get(m, 0), len(m), m))
        for m in members:
            merged_to_canonical[m] = canonical
            if m != canonical:
                aliases[m] = canonical
                changed[m] = canonical

    # Flatten any existing alias chains pointing into merged members
    for k, v in list(aliases.items()):
        if v in merged_to_canonical and aliases[k] != merged_to_canonical[v]:
            new_c = merged_to_canonical[v]
            aliases[k] = new_c
            changed[k] = new_c

    for m in set(merged_to_canonical.values()):
        aliases.pop(m, None)
        changed.pop(m, None)

    for k in list(aliases.keys()):
        if resolve_alias(k, aliases) == k:
            aliases.pop(k, None)
            changed.pop(k, None)

    return changed


def auto_merge_suggestions(
    txns: list[CleanedTransaction],
    state: dict,
    min_score: int = 90,
) -> dict[str, str]:
    """Automatically merge all non-dismissed pairs with score >= min_score across all parties."""
    sugs = find_merge_suggestions(txns, state, max_suggestions=0, min_score=min_score, max_score=100)
    if not sugs:
        return {}

    aliases = state.setdefault("aliases", {})
    all_changed: dict[str, str] = {}
    for group in ("THIRD_PARTY", "SELF_OWN"):
        grp_sugs = [s for s in sugs if s["entity_group"] == group]
        if not grp_sugs:
            continue
        counts: dict[str, int] = {}
        for t in txns:
            if t.entity_group == group and t.party_name:
                counts[t.party_name] = counts.get(t.party_name, 0) + 1
        pairs = [(s["a"], s["b"]) for s in grp_sugs]
        changed = cluster_and_apply_merges(pairs, counts, aliases)
        all_changed.update(changed)

    return all_changed


def update_suggestions_after_merge(
    existing: list[dict] | None,
    txns: list[CleanedTransaction],
    state: dict,
    sources: list[str],
    canonical: str,
    max_suggestions: int = 100,
    min_score: int = 84,
    max_score: int = 89,
) -> list[dict] | None:
    """Incrementally update cached suggestions in O(N) after merging `sources` -> `canonical`."""
    if existing is None:
        return None

    removed_names = {s.strip().upper() for s in sources if s.strip()}
    can_up = canonical.strip().upper()
    affected = removed_names | {can_up}
    dismissed = {tuple(sorted(pair)) for pair in (state.get("dismissed_suggestions") or [])}

    kept = [s for s in existing if s["a"] not in affected and s["b"] not in affected]

    for group in ("THIRD_PARTY", "SELF_OWN"):
        counts: dict[str, int] = {}
        for t in txns:
            if t.entity_group == group and t.party_name:
                counts[t.party_name] = counts.get(t.party_name, 0) + 1
        if can_up not in counts or len(counts) < 2:
            continue
        s_can = _strip_alnum(can_up)
        if not s_can:
            continue
        can_count = counts[can_up]
        for other, other_count in counts.items():
            if other == can_up:
                continue
            pair_key = tuple(sorted((can_up, other)))
            if pair_key in dismissed:
                continue
            s_other = _strip_alnum(other)
            if not s_other:
                continue
            score, reason = _score_name_pair(can_up, other, s_can, s_other)
            if min_score <= score <= max_score:
                a_name, b_name = (can_up, other) if can_up <= other else (other, can_up)
                ca, cb = (can_count, other_count) if a_name == can_up else (other_count, can_count)
                if len(a_name) > len(b_name) or (len(a_name) == len(b_name) and ca >= cb):
                    sug_can = a_name
                else:
                    sug_can = b_name
                kept.append(
                    {
                        "a": a_name,
                        "b": b_name,
                        "score": score,
                        "reason": reason,
                        "entity_group": group,
                        "suggested_canonical": sug_can,
                        "count_a": ca,
                        "count_b": cb,
                    }
                )

    kept.sort(key=lambda s: (-s["score"], s["a"]))
    return kept[:max_suggestions] if max_suggestions > 0 else kept
