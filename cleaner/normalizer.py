"""Alias normalization, dynamic reconciliation overrides, and RapidFuzz duplicate suggestion engine."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
from rapidfuzz import fuzz, process

from parsers.models import PageCheck, ParsedStatement, ReconciliationReport
from .classifier import CleanedTransaction, _is_home_branch, get_party_tally_groups

DEFAULT_STATE = {
    "home_branch": "SHILLONG",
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
    "categories": {},
    "party_categories": {},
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
            "statement_modes": {},
            "deduplicate_overlaps": True,
            "auto_merge_on_import": True,
            "categories": {},
            "party_categories": {},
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
        merged["statement_modes"] = dict(merged.get("statement_modes") or {})
        merged["deduplicate_overlaps"] = bool(merged.get("deduplicate_overlaps", True))
        merged["auto_merge_on_import"] = bool(merged.get("auto_merge_on_import", True))
        merged["categories"] = dict(merged.get("categories") or {})
        merged["party_categories"] = dict(merged.get("party_categories") or {})
        return merged
    except Exception:
        import copy
        return copy.deepcopy(DEFAULT_STATE)


def save_workspace_state(state_path: str | Path, state: dict) -> None:
    """Persist workspace state atomically."""
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def resolve_alias(name: str, aliases: dict[str, str]) -> str:
    """Follow alias chain to canonical name with cycle protection."""
    cur = name
    visited: set[str] = set()
    while cur and cur not in visited:
        nxt = aliases.get(cur)
        if not nxt or nxt == cur:
            break
        visited.add(cur)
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


def _should_use_liability_sign(
    statement: ParsedStatement,
    stmt_cleaned: list[CleanedTransaction],
    balance_mode: str,
) -> bool:
    """Detect whether positive balances represent Loan/CC liability (Credits decrease, Debits increase)."""
    bm = (balance_mode or "auto").strip().lower()
    if bm == "liability_positive":
        return True
    if bm == "standard":
        return False

    # Auto mode: only apply for CC / OD / LOAN accounts when all parsed balances are non-negative (no Dr tag)
    # and the loan-liability formula (prev - dep + wd == bal) fits strictly better than standard (prev + dep - wd == bal).
    acct_type = (stmt_cleaned[0].account_type if stmt_cleaned else statement.metadata.account_type or "").upper()
    if acct_type not in ("CC", "OD", "LOAN"):
        return False
    non_manual = [t for t in stmt_cleaned if not t.is_manual_row and t.balance is not None]
    if len(non_manual) < 2:
        return False
    if any(
        t.balance < Decimal("0.00") or (t.balance_type or "").strip().upper() == "DR"
        for t in non_manual
        if t.balance is not None
    ):
        return False

    std_hits = 0
    liab_hits = 0
    pairs = 0
    for i in range(1, len(non_manual)):
        prev_b = non_manual[i - 1].balance
        cur = non_manual[i]
        if prev_b is None or cur.balance is None:
            continue
        pairs += 1
        if (prev_b + cur.deposit - cur.withdrawal).quantize(Decimal("0.01")) == cur.balance:
            std_hits += 1
        if (prev_b - cur.deposit + cur.withdrawal).quantize(Decimal("0.01")) == cur.balance:
            liab_hits += 1
    return pairs > 0 and liab_hits > std_hits and liab_hits * 5 >= pairs * 4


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
    stmt_modes = state.get("statement_modes") or {}
    src_file = statement.metadata.source_file
    mode_cfg = stmt_modes.get(src_file) or {}
    balance_mode = str(mode_cfg.get("balance_mode") or "auto").strip().lower()
    swap_dr_cr = bool(mode_cfg.get("swap_dr_cr", False))
    explicit_liab_mode = balance_mode == "liability_positive"

    manual_by_id = {
        m["txn_id"]: m
        for m in (state.get("manual_transactions") or [])
        if m.get("source_file") == src_file and m.get("txn_id")
    }
    opening_bal = _resolve_opening_balance(statement, state)
    has_opening_ov = src_file in opening_ovs and _parse_dec_safe(opening_ovs.get(src_file)) is not None

    use_liability_sign = _should_use_liability_sign(statement, stmt_cleaned, balance_mode)
    if use_liability_sign:
        for t in stmt_cleaned:
            if not t.is_manual_row and t.balance is not None and t.balance != Decimal("0.00"):
                if explicit_liab_mode:
                    t.balance = (-t.balance).quantize(Decimal("0.01"))
                    t.balance_type = "Dr" if t.balance < Decimal("0.00") else "Cr"
                elif t.balance > Decimal("0.00"):
                    t.balance = (-abs(t.balance)).quantize(Decimal("0.01"))
                    t.balance_type = "Dr"
        if not has_opening_ov and opening_bal is not None and opening_bal != Decimal("0.00"):
            if explicit_liab_mode:
                opening_bal = (-opening_bal).quantize(Decimal("0.01"))
            elif opening_bal > Decimal("0.00"):
                opening_bal = (-abs(opening_bal)).quantize(Decimal("0.01"))

    balance_errors: list[str] = []
    cascading = False
    any_edited = has_opening_ov or bool(manual_by_id)
    last_known_bal: Decimal | None = opening_bal
    pending_net_flow = Decimal("0.00")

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
        opening_recalc = bool(
            idx == 0
            and has_opening_ov
            and (
                t.balance is None
                or bool(ov and ov.get("recalc_balance"))
                or cascading
                or statement.metadata.parser_used in ("manual", "manual_entry")
            )
        )
        should_recalc = (
            numeric_edited
            or manual_recalc
            or bool(ov and ov.get("recalc_balance"))
            or cascading
            or opening_recalc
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
            if last_known_bal is not None and t.balance is not None:
                exp = (last_known_bal + pending_net_flow + t.deposit - t.withdrawal).quantize(Decimal("0.01"))
                if exp != t.balance:
                    t.has_balance_mismatch = True
                    t.expected_balance = exp
                    t.mismatch_note = (
                        f"Page {t.page_no} Row {t.row_idx} ({t.date}): expected {exp:.2f}, found {t.balance:.2f}"
                    )
                    balance_errors.append(t.mismatch_note)

        if t.balance is not None:
            last_known_bal = t.balance
            pending_net_flow = Decimal("0.00")
        elif last_known_bal is not None:
            pending_net_flow += t.deposit - t.withdrawal

    tot_w = sum((t.withdrawal for t in stmt_cleaned), Decimal("0.00"))
    tot_d = sum((t.deposit for t in stmt_cleaned), Decimal("0.00"))
    closing = stmt_cleaned[-1].balance if stmt_cleaned else None

    orig_rep = statement.reconciliation
    by_page: dict[int, list[CleanedTransaction]] = defaultdict(list)
    for t in stmt_cleaned:
        by_page[t.page_no].append(t)

    def _adj_bal(val: Decimal | None) -> Decimal | None:
        if val is None:
            return None
        if use_liability_sign and val != Decimal("0.00"):
            if explicit_liab_mode:
                return (-val).quantize(Decimal("0.01"))
            if val > Decimal("0.00"):
                return (-abs(val)).quantize(Decimal("0.01"))
        return val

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
        exp_pw = pc.expected_d if swap_dr_cr else pc.expected_w
        exp_pd = pc.expected_w if swap_dr_cr else pc.expected_d
        exp_pcb = _adj_bal(pc.expected_closing_balance)
        ok = (
            (exp_pw is None or cw == exp_pw)
            and (exp_pd is None or cd == exp_pd)
            and (exp_pcb is None or cb == exp_pcb)
        )
        new_page_checks.append(
            PageCheck(
                page_no=pc.page_no,
                computed_w=cw,
                expected_w=exp_pw,
                computed_d=cd,
                expected_d=exp_pd,
                closing_balance=cb,
                expected_closing_balance=exp_pcb,
                ok=ok,
                note=pc.note,
            )
        )

    exp_tot_w = orig_rep.expected_deposits if swap_dr_cr else orig_rep.expected_withdrawals
    exp_tot_d = orig_rep.expected_withdrawals if swap_dr_cr else orig_rep.expected_deposits
    exp_closing = _adj_bal(orig_rep.expected_closing_balance)

    is_verified = (
        len(stmt_cleaned) > 0
        and len(balance_errors) == 0
        and all(pc.ok for pc in new_page_checks)
        and (exp_tot_w is None or tot_w == exp_tot_w)
        and (exp_tot_d is None or tot_d == exp_tot_d)
        and (exp_closing is None or closing == exp_closing)
    )
    ver_mode = orig_rep.verification_mode
    if use_liability_sign and "CC/Loan Liability Sign" not in ver_mode:
        ver_mode = f"{ver_mode} [CC/Loan Liability Sign]"
    if swap_dr_cr and "Dr/Cr Swapped" not in ver_mode:
        ver_mode = f"{ver_mode} [Dr/Cr Swapped]"
    if any_edited and "Human-Edited" not in ver_mode:
        ver_mode = f"{ver_mode} (Human-Edited)"

    return ReconciliationReport(
        source_file=orig_rep.source_file,
        txn_count=len(stmt_cleaned),
        computed_withdrawals=tot_w,
        expected_withdrawals=exp_tot_w,
        computed_deposits=tot_d,
        expected_deposits=exp_tot_d,
        closing_balance=closing,
        expected_closing_balance=exp_closing,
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
    """Apply per-account Home Branch setting, alias merges, party category rules, and per-transaction overrides."""
    default_home = (state.get("home_branch") or "SHILLONG").strip().upper()
    acct_branches = {str(k): str(v).strip().upper() for k, v in (account_home_branches or {}).items()}
    aliases = state.get("aliases") or {}
    overrides = state.get("txn_overrides") or {}
    party_categories = state.get("party_categories") or {}

    manual_explicit_parties = {
        str(m["txn_id"]): str(m["party_name"]).strip().upper()
        for m in (state.get("manual_transactions") or [])
        if m.get("txn_id") and str(m.get("party_name") or "").strip()
    }

    def _sync_cash_scope(t: CleanedTransaction) -> None:
        if t.entity_group == "CASH_HOME_BRANCH":
            t.cash_scope = "HOME_BRANCH"
        elif t.entity_group == "CASH_OTHER_BRANCH":
            t.cash_scope = "OTHER_BRANCH"
        else:
            t.cash_scope = ""

    for t in txns:
        if getattr(t, "is_frozen", False):
            # Frozen rows keep their persisted (assigned_party, assigned_category).
            # Only explicit per-transaction overrides apply (never implicit party_categories/aliases/home_branch).
            ov = overrides.get(t.txn_id)
            if ov:
                t.is_manually_edited = True
                if ov.get("particulars"):
                    t.particulars = str(ov["particulars"]).strip()
                if ov.get("party_name"):
                    t.party_name = str(ov["party_name"]).strip().upper()
                if ov.get("entity_group"):
                    t.entity_group = str(ov["entity_group"]).strip().upper()
                    _sync_cash_scope(t)
                if "remark" in ov:
                    t.remark = str(ov["remark"] or "")
            continue

        # Dynamic re-evaluation of Home vs Other Branch for cash deposits (legacy/non-frozen rows)
        if t.channel == "CASH DEPOSIT" and t.cash_branch:
            eff_home = acct_branches.get(t.account_no) or default_home
            if _is_home_branch(t.cash_branch, eff_home):
                t.entity_group = "CASH_HOME_BRANCH"
                t.cash_scope = "HOME_BRANCH"
            else:
                t.entity_group = "CASH_OTHER_BRANCH"
                t.cash_scope = "OTHER_BRANCH"

        # Apply alias mapping (explicit manual-row party names stay verbatim)
        if t.is_manual_row and t.txn_id in manual_explicit_parties:
            t.party_name = manual_explicit_parties[t.txn_id]
        else:
            t.party_name = resolve_alias(t.raw_party, aliases)

        # Apply persistent party-level category rule (legacy/non-frozen rows)
        pcat = party_categories.get(t.party_name)
        if pcat:
            t.entity_group = str(pcat).strip().upper()
            _sync_cash_scope(t)

        # Apply per-transaction override if any (highest precedence — do NOT re-alias explicit edits)
        ov = overrides.get(t.txn_id)
        if ov:
            t.is_manually_edited = True
            if ov.get("particulars"):
                t.particulars = str(ov["particulars"]).strip()
            if ov.get("party_name"):
                t.party_name = str(ov["party_name"]).strip().upper()
            if ov.get("entity_group"):
                t.entity_group = str(ov["entity_group"]).strip().upper()
                _sync_cash_scope(t)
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
        la, lb = len(sa), len(sb)
        if la and lb and (min(la, lb) / max(la, lb)) < 0.72:
            return 0, ""
    ratio = int(pre_ratio if pre_ratio is not None else fuzz.token_sort_ratio(a, b, score_cutoff=84))
    if ratio >= 84:
        return ratio, f"Similar spelling ({ratio}%)"
    return 0, ""


def _norm_dismissed_set(raw_dismissed: list | None) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for pair in (raw_dismissed or []):
        if not pair or len(pair) < 2:
            continue
        a = str(pair[0] or "").strip().upper()
        b = str(pair[1] or "").strip().upper()
        if a and b:
            out.add((a, b) if a <= b else (b, a))
    return out


def find_merge_suggestions(
    txns: list[CleanedTransaction],
    state: dict,
    max_suggestions: int = 100,
    min_score: int = 84,
    max_score: int = 100,
) -> list[dict]:
    """Suggest likely duplicate counterparty names for merging, filtered to [min_score, max_score]."""
    dismissed = _norm_dismissed_set(state.get("dismissed_suggestions"))
    suggestions: list[dict] = []

    merge_groups = sorted(set(get_party_tally_groups(state)) | {"THIRD_PARTY", "SELF_OWN"})
    for group in merge_groups:
        counts: dict[str, int] = {}
        for t in txns:
            if t.entity_group == group and t.party_name:
                p_u = str(t.party_name).strip().upper()
                if p_u:
                    counts[p_u] = counts.get(p_u, 0) + 1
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

    # Remove self-loops / back-edges on canonicals first
    for m in set(merged_to_canonical.values()):
        aliases.pop(m, None)
        changed.pop(m, None)

    # Transitively flatten ALL existing alias chains and prune ALL edges participating in cycles (including 2-cycles)
    snapshot = dict(aliases)
    resolved_targets: dict[str, str] = {}
    cycle_keys: set[str] = set()
    for k in snapshot:
        path = [k]
        visited = {k}
        cur = snapshot.get(k, "")
        has_cycle = False
        while cur:
            if cur in visited:
                has_cycle = True
                cycle_start = path.index(cur)
                cycle_keys.update(path[cycle_start:])
                break
            nxt = (
                merged_to_canonical.get(cur)
                if cur in merged_to_canonical and cur != merged_to_canonical[cur]
                else snapshot.get(cur, "")
            )
            if not nxt or nxt == cur:
                break
            visited.add(cur)
            path.append(cur)
            cur = nxt
        if not has_cycle and cur and cur != k:
            resolved_targets[k] = cur
    for k in cycle_keys:
        aliases.pop(k, None)
        changed.pop(k, None)
    for k in list(aliases.keys()):
        if k in cycle_keys:
            continue
        target = resolved_targets.get(k, "")
        if not target or target == k:
            aliases.pop(k, None)
            changed.pop(k, None)
        elif aliases.get(k) != target:
            aliases[k] = target
            changed[k] = target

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
    merge_groups = sorted(set(get_party_tally_groups(state)) | {"THIRD_PARTY", "SELF_OWN"})
    for group in merge_groups:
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


def auto_merge_for_new_statement(
    new_txns: list[CleanedTransaction],
    existing_txns: list[CleanedTransaction],
    state: dict,
    min_score: int = 90,
) -> tuple[dict[str, str], dict[str, str]]:
    """Auto-merge ONLY unlocked rows from a newly imported statement (same category only).

    Pass 1: Snap new-statement party names onto existing party names as read-only anchors
            (new -> existing only; existing statements are NEVER modified).
    Pass 2: Cluster and merge >= min_score duplicates strictly among remaining new-statement names.

    Returns (txn_party_map, safe_aliases) where:
    - txn_party_map maps {txn_id: canonical_party_name} for affected rows in new_txns.
    - safe_aliases maps {raw_party: canonical_party_name} for Undo/Rules visibility,
      excluding any raw_party that exists as an active party in existing_txns.
    """
    if not new_txns:
        return {}, {}

    dismissed = _norm_dismissed_set(state.get("dismissed_suggestions"))
    existing_aliases = state.get("aliases") or {}
    overrides = state.get("txn_overrides") or {}
    merge_groups = sorted(set(get_party_tally_groups(state)) | {"THIRD_PARTY", "SELF_OWN"})

    existing_active_names: set[str] = {
        str(t.party_name or "").strip().upper()
        for t in existing_txns
        if str(t.party_name or "").strip()
    }

    txn_party_map: dict[str, str] = {}
    safe_aliases: dict[str, str] = {}

    for group in merge_groups:
        # Read-only anchor counts from existing statements in the SAME category
        anchor_counts: dict[str, int] = {}
        for t in existing_txns:
            if t.entity_group == group and t.party_name:
                p_u = str(t.party_name).strip().upper()
                if p_u:
                    anchor_counts[p_u] = anchor_counts.get(p_u, 0) + 1

        # Unlocked new-statement candidate rows in this category
        cand_rows = [
            t
            for t in new_txns
            if t.entity_group == group
            and t.party_name
            and not getattr(t, "party_locked", False)
            and t.txn_id not in overrides
        ]
        if not cand_rows:
            continue

        new_counts: dict[str, int] = {}
        for t in cand_rows:
            p_u = str(t.party_name).strip().upper()
            new_counts[p_u] = new_counts.get(p_u, 0) + 1

        # Pass 1: Snap new-statement names onto matching existing anchors (read-only)
        snapped: dict[str, str] = {}
        anchor_names = sorted(anchor_counts.keys())
        anchor_stripped = [_strip_alnum(n) for n in anchor_names]
        anchor_cores = [_core_party_key(n) for n in anchor_names]
        cand_new_names = [nm for nm in sorted(new_counts.keys()) if nm not in anchor_counts]

        if anchor_names and cand_new_names:
            use_cdist_p1 = len(cand_new_names) * len(anchor_names) <= 250_000
            p1_mat = (
                process.cdist(
                    cand_new_names,
                    anchor_names,
                    scorer=fuzz.token_sort_ratio,
                    score_cutoff=max(84, min_score),
                )
                if use_cdist_p1
                else None
            )
            for ni, nm in enumerate(cand_new_names):
                s_nm = _strip_alnum(nm)
                if not s_nm:
                    continue
                c_nm = _core_party_key(nm)
                best: tuple[int, int, int, str] | None = None
                for idx, anch in enumerate(anchor_names):
                    s_anch = anchor_stripped[idx]
                    if not s_anch:
                        continue
                    pre_sc = int(p1_mat[ni][idx]) if p1_mat is not None else None
                    if p1_mat is not None and pre_sc < max(84, min_score):
                        if (
                            s_nm != s_anch
                            and not (c_nm[0] and c_nm[0] == anchor_cores[idx][0])
                            and not (min(len(s_nm), len(s_anch)) >= 8 and (s_nm.startswith(s_anch) or s_anch.startswith(s_nm)))
                        ):
                            continue
                    if (nm, anch) in dismissed or (anch, nm) in dismissed:
                        continue
                    sc, _ = _score_name_pair(
                        nm,
                        anch,
                        s_nm,
                        s_anch,
                        pre_sc if (pre_sc is not None and pre_sc >= 84) else None,
                        c_nm,
                        anchor_cores[idx],
                    )
                    if sc >= min_score:
                        rank = (sc, anchor_counts[anch], len(anch), anch)
                        if best is None or rank > best:
                            best = rank
                if best is not None:
                    snapped[nm] = best[3]

        # Pass 2: Merge >= min_score duplicates strictly within the remaining new-statement names
        remaining_names = sorted(nm for nm in new_counts if nm not in snapped and nm not in anchor_counts)
        within_map: dict[str, str] = {}
        n = len(remaining_names)
        if n >= 2:
            stripped = [_strip_alnum(name) for name in remaining_names]
            cores = [_core_party_key(name) for name in remaining_names]
            pairs: list[tuple[str, str]] = []
            if n <= 250:
                mat = process.cdist(remaining_names, remaining_names, scorer=fuzz.token_sort_ratio, score_cutoff=max(84, min_score))
                for i in range(n):
                    sa = stripped[i]
                    if not sa:
                        continue
                    for j in range(i + 1, n):
                        sb = stripped[j]
                        if not sb:
                            continue
                        pre_sc = int(mat[i][j])
                        if pre_sc < max(84, min_score):
                            if (
                                sa != sb
                                and not (cores[i][0] and cores[i][0] == cores[j][0])
                                and not (min(len(sa), len(sb)) >= 8 and (sa.startswith(sb) or sb.startswith(sa)))
                            ):
                                continue
                        a, b = remaining_names[i], remaining_names[j]
                        if (a, b) in dismissed or (b, a) in dismissed:
                            continue
                        sc, _ = _score_name_pair(
                            a, b, sa, sb, pre_sc if pre_sc >= 84 else None, cores[i], cores[j]
                        )
                        if sc >= min_score:
                            pairs.append((a, b))
            else:
                buckets: dict[str, list[int]] = defaultdict(list)
                for idx, name in enumerate(remaining_names):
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
                        tc = re.sub(r"[^A-Z0-9]", "", tok)
                        if len(tc) >= 3:
                            buckets[f"T:{tc[:3]}"].append(idx)
                seen_pairs: set[tuple[int, int]] = set()
                for grp_idxs in buckets.values():
                    if len(grp_idxs) < 2:
                        continue
                    sub_groups = [grp_idxs]
                    if len(grp_idxs) > 80:
                        sub_b: dict[str, list[int]] = defaultdict(list)
                        for ix in grp_idxs:
                            sub_b[stripped[ix][:8] if len(stripped[ix]) >= 8 else stripped[ix]].append(ix)
                        sub_groups = [v for v in sub_b.values() if 2 <= len(v) <= 80]
                    for sg in sub_groups:
                        for k1 in range(len(sg)):
                            for k2 in range(k1 + 1, len(sg)):
                                p = (sg[k1], sg[k2]) if sg[k1] < sg[k2] else (sg[k2], sg[k1])
                                if p in seen_pairs:
                                    continue
                                seen_pairs.add(p)
                                a, b = remaining_names[p[0]], remaining_names[p[1]]
                                if (a, b) in dismissed or (b, a) in dismissed:
                                    continue
                                sc, _ = _score_name_pair(a, b, stripped[p[0]], stripped[p[1]], None, cores[p[0]], cores[p[1]])
                                if sc >= min_score:
                                    pairs.append((a, b))
            if pairs:
                temp_aliases: dict[str, str] = {}
                within_map = cluster_and_apply_merges(pairs, new_counts, temp_aliases)

        combined_map: dict[str, str] = {}
        combined_map.update(within_map)
        combined_map.update(snapped)

        if not combined_map:
            continue

        for t in cand_rows:
            p_u = str(t.party_name).strip().upper()
            target = combined_map.get(p_u)
            if target and target != p_u:
                txn_party_map[t.txn_id] = target

        for src, can in combined_map.items():
            if (
                src
                and can
                and src != can
                and src not in existing_active_names
                and resolve_alias(can, existing_aliases) != src
            ):
                safe_aliases[src] = can

    return txn_party_map, safe_aliases


def apply_saved_aliases_for_new_statement(
    new_txns: list[CleanedTransaction],
    state: dict,
) -> dict[str, str]:
    """Apply saved manual aliases ONLY to unlocked rows of a newly imported statement.

    Never modifies categories or existing statements. Returns {txn_id: canonical_party_name}.
    """
    if not new_txns:
        return {}
    raw_aliases = state.get("aliases") or {}
    if not raw_aliases:
        return {}
    norm_aliases: dict[str, str] = {}
    for k, v in raw_aliases.items():
        ku = str(k or "").strip().upper()
        vu = str(v or "").strip().upper()
        if ku and vu and ku != vu:
            norm_aliases[ku] = vu
    if not norm_aliases:
        return {}

    overrides = state.get("txn_overrides") or {}
    out: dict[str, str] = {}
    for t in new_txns:
        if getattr(t, "party_locked", False) or t.txn_id in overrides:
            continue
        cur = str(t.party_name or "").strip().upper()
        raw_p = str(getattr(t, "raw_party", "") or "").strip().upper()
        target = cur
        if cur:
            res_cur = resolve_alias(cur, norm_aliases)
            if res_cur and res_cur != cur:
                target = res_cur
        if target == cur and raw_p:
            res_raw = resolve_alias(raw_p, norm_aliases)
            if res_raw and res_raw != raw_p and res_raw != cur:
                target = res_raw
        if target and target != cur:
            out[t.txn_id] = target
    return out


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

    removed_names = {str(s).strip().upper() for s in sources if str(s).strip()}
    can_up = str(canonical or "").strip().upper()
    affected = removed_names | {can_up}
    dismissed = _norm_dismissed_set(state.get("dismissed_suggestions"))

    affected_by_group: dict[str, set[str]] = defaultdict(set)
    for t in txns:
        p_u = str(t.party_name or "").strip().upper()
        if p_u in affected:
            affected_by_group[t.entity_group].add(p_u)
    kept = [
        s
        for s in existing
        if not (
            (s["a"] in affected_by_group.get(s.get("entity_group", ""), set()) or s["a"] in removed_names)
            or (s["b"] in affected_by_group.get(s.get("entity_group", ""), set()) or s["b"] in removed_names)
        )
    ]

    merge_groups = sorted(set(get_party_tally_groups(state)) | {"THIRD_PARTY", "SELF_OWN"})
    for group in merge_groups:
        counts: dict[str, int] = {}
        for t in txns:
            if t.entity_group == group and t.party_name:
                p_u = str(t.party_name).strip().upper()
                if p_u:
                    counts[p_u] = counts.get(p_u, 0) + 1
        if can_up not in counts or len(counts) < 2:
            continue
        s_can = _strip_alnum(can_up)
        if not s_can:
            continue
        can_count = counts[can_up]
        for other, other_count in counts.items():
            if other == can_up:
                continue
            pair_key = (can_up, other) if can_up <= other else (other, can_up)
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
