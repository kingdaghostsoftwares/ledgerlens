"""Alias normalization, workspace state persistence, and RapidFuzz duplicate suggestion engine."""

from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
import re
from rapidfuzz import fuzz, process

from .classifier import CleanedTransaction, _is_home_branch

DEFAULT_STATE = {
    "home_branch": "SHILLONG",
    "aliases": {},
    "txn_overrides": {},
    "party_remarks": {},
    "dismissed_suggestions": [],
    "excluded_files": [],
}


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
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        merged = {**DEFAULT_STATE, **data}
        merged["aliases"] = dict(merged.get("aliases") or {})
        merged["txn_overrides"] = dict(merged.get("txn_overrides") or {})
        merged["party_remarks"] = dict(merged.get("party_remarks") or {})
        merged["dismissed_suggestions"] = list(merged.get("dismissed_suggestions") or [])
        merged["excluded_files"] = list(merged.get("excluded_files") or [])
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
            if ov.get("party_name"):
                t.party_name = resolve_alias(str(ov["party_name"]).strip().upper(), aliases)
            if ov.get("entity_group"):
                t.entity_group = str(ov["entity_group"]).strip()
            if "remark" in ov:
                t.remark = str(ov["remark"] or "")

    return txns


def _strip_alnum(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def _score_name_pair(a: str, b: str, sa: str, sb: str, pre_ratio: int | None = None) -> tuple[int, str]:
    if sa == sb:
        return 100, "Exact match ignoring spaces"
    if min(len(sa), len(sb)) >= 10 and (sa.startswith(sb) or sb.startswith(sa)):
        return 95, "Truncated name prefix match"
    ratio = int(pre_ratio if pre_ratio is not None else fuzz.token_sort_ratio(a, b, score_cutoff=84))
    if ratio >= 84:
        return ratio, f"Similar spelling ({ratio}%)"
    return 0, ""


def find_merge_suggestions(
    txns: list[CleanedTransaction],
    state: dict,
    max_suggestions: int = 100,
) -> list[dict]:
    """Suggest likely duplicate counterparty names for 1-click merging."""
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

        if n <= 250:
            mat = process.cdist(names, names, scorer=fuzz.token_sort_ratio, score_cutoff=84)
            candidate_pairs: list[tuple[int, int, int | None]] = []
            for i in range(n):
                sa = stripped[i]
                if not sa:
                    continue
                row_scores = mat[i]
                for j in range(i + 1, n):
                    sb = stripped[j]
                    if not sb:
                        continue
                    sc = int(row_scores[j])
                    if sc >= 84 or sa == sb or (min(len(sa), len(sb)) >= 10 and (sa.startswith(sb) or sb.startswith(sa))):
                        candidate_pairs.append((i, j, sc if sc >= 84 else None))
        else:
            buckets: dict[str, list[int]] = defaultdict(list)
            for idx, name in enumerate(names):
                s = stripped[idx]
                if not s:
                    continue
                buckets[f"E:{s}"].append(idx)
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
                        # Only compare exact stripped matches in oversized buckets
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
            score, reason = _score_name_pair(a, b, sa, sb, pre_sc)
            if score > 0:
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
