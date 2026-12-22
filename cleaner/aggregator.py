"""Aggregation, flexible time/scope filtering, yearly comparison, monthly summary, and cash branch splits."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

import re
from .classifier import CleanedTransaction, ENTITY_GROUP_LABELS, _is_holder_name


def _d2f(val: Decimal | None) -> float | None:
    if val is None:
        return None
    return float(val.quantize(Decimal("0.01")))


def _contra_account_key(t: CleanedTransaction) -> str:
    acct = re.sub(r"\s+", "", str(t.account_no or "")).upper()
    if acct:
        return f"ACCT:{acct}"
    return f"SRC:{(t.bank_name or '').strip().upper()}|{(t.account_label or '').strip().upper()}|{(t.source_file or '').strip().upper()}"


def _bank_short_token(bank_name: str) -> str:
    b = (bank_name or "").upper()
    for key, short in (
        ("STATE BANK", "SBI"),
        ("SBI", "SBI"),
        ("SOUTH INDIAN", "SIB"),
        ("SIB", "SIB"),
        ("HDFC", "HDFC"),
        ("ICICI", "ICICI"),
        ("IDFC", "IDFC"),
        ("FEDERAL", "FEDERAL"),
        ("AXIS", "AXIS"),
        ("KOTAK", "KOTAK"),
        ("PUNJAB NATIONAL", "PNB"),
        ("BANK OF BARODA", "BOB"),
        ("CANARA", "CANARA"),
        ("UNION BANK", "UNION"),
    ):
        if key in b:
            return short
    return b.split()[0] if b.split() else ""


def _acct_display_short(t: CleanedTransaction) -> str:
    lbl = (t.account_label or "").strip()
    if lbl:
        return lbl
    if t.bank_name and t.account_no:
        return f"{t.bank_name} (..{t.account_no[-4:]})"
    return t.bank_name or t.account_no or t.source_file or "A/C"


def _clean_ref_token(ref: str) -> str:
    s = re.sub(r"[^A-Z0-9]", "", str(ref or "").upper())
    return s if len(s) >= 6 else ""


def _contra_pair_label(wd: CleanedTransaction, cr: CleanedTransaction) -> str:
    a_lbl, b_lbl = sorted([_acct_display_short(wd), _acct_display_short(cr)])
    return f"SELF TRANSFER ({a_lbl} ↔ {b_lbl})"


def find_contra_pairs(
    txns: list[CleanedTransaction],
    max_days: int = 3,
    holder_aliases: list[str] | None = None,
) -> list[tuple[CleanedTransaction, CleanedTransaction, str, str]]:
    """Find inter-account self-transfer pairs of equal amount across distinct accounts within ±max_days.

    Returns list of (withdrawal_txn, deposit_txn, contra_match_id, pair_label).
    """
    holders = [str(h).strip().upper() for h in (holder_aliases or []) if str(h).strip()]
    debits = [t for t in txns if t.withdrawal > 0 and not t.is_duplicate]
    credits_by_amt: dict[Decimal, list[CleanedTransaction]] = defaultdict(list)
    for t in txns:
        if t.deposit > 0 and not t.is_duplicate:
            credits_by_amt[t.deposit].append(t)

    # Sort debits deterministically by date, amount, account
    debits.sort(key=lambda x: (x.date, x.source_file, x.page_no, x.row_idx))
    used_credit_ids: set[str] = set()
    matches: list[tuple[CleanedTransaction, CleanedTransaction, str, str]] = []
    pair_num = 0

    for wd in debits:
        wd_key = _contra_account_key(wd)
        wd_last4 = re.sub(r"\D", "", wd.account_no or "")[-4:]
        wd_ref = _clean_ref_token(wd.reference_no)
        wd_part_u = (wd.particulars or "").upper()
        wd_self = wd.entity_group == "SELF_OWN" or wd.is_contra
        wd_holder = bool(holders) and (
            _is_holder_name(wd.party_name or "", holders) or _is_holder_name(wd.raw_party or "", holders)
        )
        wd_bank_tok = _bank_short_token(wd.bank_name)

        candidates: list[tuple[tuple[int, int, int, int, int], CleanedTransaction]] = []
        for cr in credits_by_amt.get(wd.withdrawal, ()):
            if cr.txn_id in used_credit_ids:
                continue
            cr_key = _contra_account_key(cr)
            if cr_key == wd_key:
                continue
            day_diff = abs((cr.date - wd.date).days)
            if day_diff > max_days:
                continue

            cr_last4 = re.sub(r"\D", "", cr.account_no or "")[-4:]
            cr_ref = _clean_ref_token(cr.reference_no)
            cr_part_u = (cr.particulars or "").upper()
            cr_self = cr.entity_group == "SELF_OWN" or cr.is_contra
            cr_holder = bool(holders) and (
                _is_holder_name(cr.party_name or "", holders) or _is_holder_name(cr.raw_party or "", holders)
            )
            cr_bank_tok = _bank_short_token(cr.bank_name)

            same_ref = bool(wd_ref and cr_ref and wd_ref == cr_ref)
            acct_mention = bool(
                (len(cr_last4) == 4 and cr_last4 in wd_part_u)
                or (len(wd_last4) == 4 and wd_last4 in cr_part_u)
            )
            both_self = wd_self and cr_self
            both_holder = wd_holder and cr_holder
            one_self_plus_hint = (
                (wd_self and (cr_holder or (wd_bank_tok and wd_bank_tok in cr_part_u) or "SELF" in cr_part_u or "OWN" in cr_part_u))
                or (cr_self and (wd_holder or (cr_bank_tok and cr_bank_tok in wd_part_u) or "SELF" in wd_part_u or "OWN" in wd_part_u))
            )

            if not (same_ref or acct_mention or both_self or both_holder or one_self_plus_hint):
                continue

            # Lower tuple is better match
            score_rank = (
                0 if same_ref else 1,
                0 if acct_mention else 1,
                0 if both_self else 1,
                day_diff,
                0 if (both_holder or one_self_plus_hint) else 1,
            )
            candidates.append((score_rank, cr))

        if not candidates:
            continue
        candidates.sort(key=lambda item: (item[0], item[1].date, item[1].source_file, item[1].page_no, item[1].row_idx))
        best_match = candidates[0][1]
        pair_num += 1
        cid = f"CONTRA-{pair_num:03d}"
        pair_lbl = _contra_pair_label(wd, best_match)
        used_credit_ids.add(best_match.txn_id)
        matches.append((wd, best_match, cid, pair_lbl))

    return matches


def detect_contra_pairs(
    txns: list[CleanedTransaction],
    mutate_entity_group: bool = True,
    max_days: int = 3,
    holder_aliases: list[str] | None = None,
) -> list[CleanedTransaction]:
    """Match inter-account transfers of equal amount across distinct accounts and annotate contra metadata."""
    matches = find_contra_pairs(txns, max_days=max_days, holder_aliases=holder_aliases)
    for wd, cr, cid, pair_lbl in matches:
        for item in (wd, cr):
            item.is_contra = True
            item.contra_match_id = cid
            item.contra_pair_label = pair_lbl
            if mutate_entity_group and not getattr(item, "category_locked", False):
                item.entity_group = "SELF_OWN"
    return txns


def annotate_cts_pairs(
    txns: list[CleanedTransaction],
    mutate_entity_group: bool = True,
) -> list[CleanedTransaction]:
    """Link same-day credit + bounce debit pairs sharing CTS instrument number & amount."""
    by_key: dict[tuple[str, str, Decimal], list[CleanedTransaction]] = defaultdict(list)
    for t in txns:
        if t.channel == "CTS CLEARING" and t.reference_no:
            amt = t.deposit if t.deposit > 0 else t.withdrawal
            by_key[(t.date.isoformat(), t.reference_no, amt)].append(t)

    for (d_str, inst, amt), group in by_key.items():
        has_dep = any(x.deposit > 0 for x in group)
        has_wd = any(x.withdrawal > 0 for x in group)
        if has_dep and has_wd:
            pair_id = f"CTS-{inst}-{d_str}"
            for x in group:
                x.cts_pair_id = pair_id
                if mutate_entity_group and not getattr(x, "category_locked", False):
                    x.entity_group = "CTS_REVERSAL"
    return txns


def _parse_dec_filter(val: object) -> Decimal | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", "")
    if not s:
        return None
    try:
        return Decimal(s)
    except Exception:
        return None


def _matches_amount_op(val: Decimal, op: str, target: Decimal | None, max_val: Decimal | None) -> bool:
    if op == "eq" and target is not None:
        return val == target
    if op == "gte" and target is not None:
        return val >= target
    if op == "lte" and target is not None:
        return val <= target
    if op == "gt" and target is not None:
        return val > target
    if op == "lt" and target is not None:
        return val < target
    if op == "between":
        if target is not None and val < target:
            return False
        if max_val is not None and val > max_val:
            return False
        return target is not None or max_val is not None
    return True


def txn_account_key(t: CleanedTransaction) -> str:
    """Stable account key matching accounts even when account_no is blank."""
    return t.account_no or t.account_label or t.source_file


def filter_transactions(
    txns: list[CleanedTransaction],
    scope: str = "all",
    fy: str = "",
    source_file: str = "",
    month: str = "",
    date_from: str = "",
    date_to: str = "",
    channel: str = "",
    entity_group: str = "",
    bank: str = "",
    account_no: str = "",
    account_keys: set[str] | list[str] | tuple[str, ...] | None = None,
    account_type: str = "",
    search: str = "",
    exclude_self: bool = False,
    party_mode: str = "",
    include_categories: set[str] | list[str] | tuple[str, ...] | None = None,
    exclude_categories: set[str] | list[str] | tuple[str, ...] | None = None,
    amount_field: str = "any",
    amount_op: str = "",
    amount_val: object = "",
    amount_max: object = "",
    party_name: str = "",
) -> list[CleanedTransaction]:
    """Filter transactions by time/scope, inline date range, bank, account(s), channel, categories, amount, and search."""
    d_from: date | None = None
    d_to: date | None = None
    if date_from:
        try:
            d_from = datetime.strptime(date_from, "%Y-%m-%d").date()
        except ValueError:
            d_from = None
    if date_to:
        try:
            d_to = datetime.strptime(date_to, "%Y-%m-%d").date()
        except ValueError:
            d_to = None

    acct_keys_set = {str(k).strip() for k in (account_keys or ()) if str(k).strip()}
    inc_cats = {str(c).strip().upper() for c in (include_categories or ()) if str(c).strip()}
    exc_cats = {str(c).strip().upper() for c in (exclude_categories or ()) if str(c).strip()}
    if exclude_self:
        exc_cats.add("SELF_OWN")

    pm = (party_mode or "").strip().upper()
    if pm and pm not in ("ALL", ""):
        inc_cats = (inc_cats & {pm}) if inc_cats else {pm}

    af = (amount_field or "any").strip().lower()
    aop = (amount_op or "").strip().lower()
    aval = _parse_dec_filter(amount_val)
    amax = _parse_dec_filter(amount_max)
    has_amt_filter = bool(aop) and (
        (aop == "between" and (aval is not None or amax is not None))
        or (aop != "between" and aval is not None)
    )

    p_q = (party_name or "").strip().lower()
    q = search.strip().lower()
    out: list[CleanedTransaction] = []
    for t in txns:
        if scope == "fy" and fy and t.fy != fy:
            continue
        elif scope == "file" and source_file and t.source_file != source_file:
            continue
        elif scope == "month" and month and t.month_key != month:
            continue

        if d_from and t.date < d_from:
            continue
        if d_to and t.date > d_to:
            continue

        if bank and t.bank_name != bank:
            continue
        if acct_keys_set and txn_account_key(t) not in acct_keys_set:
            continue
        if account_no and t.account_no != account_no:
            continue
        if account_type and t.account_type != account_type:
            continue
        if channel and t.channel != channel:
            continue
        if entity_group and t.entity_group != entity_group:
            continue
        if inc_cats and t.entity_group not in inc_cats:
            continue
        if exc_cats and t.entity_group in exc_cats:
            continue

        if has_amt_filter:
            if af == "withdrawal":
                if t.withdrawal <= Decimal("0.00") or not _matches_amount_op(t.withdrawal, aop, aval, amax):
                    continue
            elif af == "deposit":
                if t.deposit <= Decimal("0.00") or not _matches_amount_op(t.deposit, aop, aval, amax):
                    continue
            else:
                ok_w = t.withdrawal > Decimal("0.00") and _matches_amount_op(t.withdrawal, aop, aval, amax)
                ok_d = t.deposit > Decimal("0.00") and _matches_amount_op(t.deposit, aop, aval, amax)
                if not (ok_w or ok_d):
                    continue

        if p_q and p_q not in (t.party_name or "").lower() and p_q not in (t.raw_party or "").lower():
            continue

        if q:
            hay = f"{t.party_name} {t.raw_party} {t.particulars} {t.channel} {t.chq_no} {t.reference_no} {t.cash_branch} {t.remark} {t.account_label}".lower()
            if q not in hay:
                continue
        out.append(t)

    out.sort(key=lambda x: (x.date, x.source_file, x.page_no, x.row_idx))
    return out


_AMOUNT_OP_LABELS = {
    "eq": "=",
    "gte": "≥",
    "lte": "≤",
    "gt": ">",
    "lt": "<",
    "between": "between",
}


def describe_filter(
    scope: str = "all",
    fy: str = "",
    source_file: str = "",
    month: str = "",
    date_from: str = "",
    date_to: str = "",
    channel: str = "",
    bank: str = "",
    account_no: str = "",
    account_keys: set[str] | list[str] | tuple[str, ...] | None = None,
    account_type: str = "",
    search: str = "",
    exclude_self: bool = False,
    party_mode: str = "",
    include_categories: set[str] | list[str] | tuple[str, ...] | None = None,
    exclude_categories: set[str] | list[str] | tuple[str, ...] | None = None,
    amount_field: str = "any",
    amount_op: str = "",
    amount_val: object = "",
    amount_max: object = "",
    party_name: str = "",
    category_labels: dict[str, str] | None = None,
) -> str:
    """Return a human-readable label for the active filter scope."""
    labels = category_labels or ENTITY_GROUP_LABELS
    parts = []
    if scope == "fy" and fy:
        parts.append(f"Financial Year: {fy}")
    elif scope == "file" and source_file:
        parts.append(f"Statement: {source_file}")
    elif scope == "month" and month:
        try:
            lbl = datetime.strptime(month + "-01", "%Y-%m-%d").strftime("%b %Y")
        except ValueError:
            lbl = month
        parts.append(f"Month: {lbl}")
    else:
        parts.append("All Years Combined")

    if date_from or date_to:
        parts.append(f"Dates: {date_from or '...'} to {date_to or '...'}")

    if bank:
        parts.append(f"Bank: {bank}")
    if account_type:
        parts.append(f"Type: {account_type}")
    acct_list = [str(k).strip() for k in (account_keys or ()) if str(k).strip()]
    if acct_list:
        parts.append(f"Accounts: {len(acct_list)} selected")
    elif account_no:
        parts.append(f"A/C: ..{account_no[-4:]}")
    if channel:
        parts.append(f"Channel: {channel}")

    pm = (party_mode or "").strip().upper()
    if pm and pm != "ALL":
        parts.append(f"Category: {labels.get(pm, pm)}")

    inc_cats = [str(c).strip().upper() for c in (include_categories or ()) if str(c).strip()]
    if inc_cats:
        parts.append("Incl: " + ", ".join(labels.get(c, c) for c in inc_cats))

    exc_cats = [str(c).strip().upper() for c in (exclude_categories or ()) if str(c).strip()]
    if exclude_self and "SELF_OWN" not in exc_cats:
        exc_cats.insert(0, "SELF_OWN")
    if exc_cats:
        parts.append("Excl: " + ", ".join(labels.get(c, c) for c in exc_cats))

    aop = (amount_op or "").strip().lower()
    aval = _parse_dec_filter(amount_val)
    amax = _parse_dec_filter(amount_max)
    if aop and ((aop == "between" and (aval is not None or amax is not None)) or (aop != "between" and aval is not None)):
        f_lbl = {"withdrawal": "Withdrawal", "deposit": "Deposit"}.get((amount_field or "any").lower(), "Amount")
        if aop == "between":
            parts.append(f"{f_lbl}: {aval if aval is not None else 0}–{amax if amax is not None else '∞'}")
        else:
            parts.append(f"{f_lbl} {_AMOUNT_OP_LABELS.get(aop, aop)} ₹{aval}")

    if party_name:
        parts.append(f"Party: '{party_name}'")
    if search:
        parts.append(f"Search: '{search}'")
    return " | ".join(parts)


def get_filter_options(txns: list[CleanedTransaction]) -> dict:
    """Return available Financial Years, Statement Files, Months, Channels, Banks, Accounts, and min/max dates."""
    fys = sorted({t.fy for t in txns})
    files = sorted({t.source_file for t in txns})
    channels = sorted({t.channel for t in txns})
    banks = sorted({t.bank_name for t in txns if t.bank_name})
    account_types = sorted({t.account_type for t in txns if t.account_type and t.account_type != "UNKNOWN"})

    acct_map: dict[str, dict] = {}
    for t in txns:
        akey = txn_account_key(t)
        if akey and akey not in acct_map:
            acct_map[akey] = {
                "account_key": akey,
                "account_no": t.account_no,
                "account_label": t.account_label or t.account_no or t.source_file,
                "bank_name": t.bank_name,
                "account_type": t.account_type,
            }

    months_map = {t.month_key: (t.month_label, t.fy) for t in txns}
    months = [
        {"key": k, "label": months_map[k][0], "fy": months_map[k][1]}
        for k in sorted(months_map.keys())
    ]
    dates = [t.date for t in txns]
    return {
        "fys": fys,
        "files": files,
        "months": months,
        "channels": channels,
        "banks": banks,
        "account_types": account_types,
        "accounts": sorted(acct_map.values(), key=lambda a: a["account_label"]),
        "min_date": min(dates).isoformat() if dates else "",
        "max_date": max(dates).isoformat() if dates else "",
    }


def _tally_status(net: Decimal) -> str:
    if net == Decimal("0.00"):
        return "Tallied"
    return "Net Received" if net > Decimal("0.00") else "Net Paid"


def serialize_txn(t: CleanedTransaction, category_labels: dict[str, str] | None = None) -> dict:
    labels = category_labels or ENTITY_GROUP_LABELS
    return {
        "txn_id": t.txn_id,
        "date": t.date.isoformat(),
        "date_display": t.date.strftime("%d-%m-%Y"),
        "fy": t.fy,
        "month_key": t.month_key,
        "month_label": t.month_label,
        "source_file": t.source_file,
        "page_no": t.page_no,
        "row_idx": t.row_idx,
        "particulars": t.particulars,
        "chq_no": t.chq_no,
        "withdrawal": _d2f(t.withdrawal),
        "deposit": _d2f(t.deposit),
        "balance": _d2f(t.balance),
        "balance_type": t.balance_type,
        "channel": t.channel,
        "entity_group": t.entity_group,
        "entity_group_label": labels.get(t.entity_group, t.entity_group),
        "raw_party": t.raw_party,
        "party_name": t.party_name,
        "sub_tag": t.sub_tag,
        "reference_no": t.reference_no,
        "cash_branch": t.cash_branch,
        "cash_scope": t.cash_scope,
        "is_cash_handling_charge": t.is_cash_handling_charge,
        "cts_pair_id": t.cts_pair_id,
        "remark": t.remark,
        "bank_name": t.bank_name,
        "account_no": t.account_no,
        "account_type": t.account_type,
        "account_label": t.account_label,
        "is_contra": t.is_contra,
        "contra_match_id": t.contra_match_id,
        "contra_pair_label": getattr(t, "contra_pair_label", ""),
        "category_locked": bool(getattr(t, "category_locked", False)),
        "party_locked": bool(getattr(t, "party_locked", False)),
        "has_balance_mismatch": t.has_balance_mismatch,
        "expected_balance": _d2f(t.expected_balance),
        "prev_balance": _d2f(t.prev_balance),
        "mismatch_note": t.mismatch_note,
        "is_manually_edited": t.is_manually_edited,
        "original_withdrawal": _d2f(t.original_withdrawal),
        "original_deposit": _d2f(t.original_deposit),
        "original_balance": _d2f(t.original_balance),
        "is_first_row_in_statement": t.is_first_row_in_statement,
        "is_duplicate": t.is_duplicate,
        "duplicate_of_file": t.duplicate_of_file,
        "duplicate_of_txn_id": t.duplicate_of_txn_id,
        "original_particulars": t.original_particulars or t.particulars,
        "is_manual_row": t.is_manual_row,
        "stmt_seq": t.stmt_seq,
        "txn_type": "DEPOSIT" if (t.deposit > 0 and t.withdrawal == 0) else "WITHDRAWAL",
    }


def _default_tally_group_match(entity_group: str, allowed_groups: set[str] | None) -> bool:
    if allowed_groups is not None:
        return entity_group in allowed_groups
    return entity_group in ("THIRD_PARTY", "SELF_OWN") or entity_group not in ENTITY_GROUP_LABELS


def build_party_tallies(
    txns: list[CleanedTransaction],
    party_remarks: dict[str, str] | None = None,
    include_transactions: bool = True,
    include_period_breakdowns: bool = True,
    category_labels: dict[str, str] | None = None,
    party_tally_groups: set[str] | None = None,
) -> list[dict]:
    """Aggregate Deposits, Withdrawals, Net Difference, Channel/Monthly/Yearly breakdowns per Party."""
    remarks = party_remarks or {}
    labels = category_labels or ENTITY_GROUP_LABELS
    grouped: dict[tuple[str, str], list[CleanedTransaction]] = defaultdict(list)

    for t in txns:
        if _default_tally_group_match(t.entity_group, party_tally_groups):
            grouped[(t.party_name, t.entity_group)].append(t)

    tallies: list[dict] = []
    for (party_name, group), rows in grouped.items():
        rows.sort(key=lambda x: (x.date, x.source_file, x.page_no, x.row_idx))
        tot_d = sum((r.deposit for r in rows), Decimal("0.00"))
        tot_w = sum((r.withdrawal for r in rows), Decimal("0.00"))
        net = tot_d - tot_w

        ch_map: dict[str, dict] = {}
        mo_map: dict[str, dict] = {}
        yr_map: dict[str, dict] = {}

        running_net = Decimal("0.00")
        ledger = []
        for r in rows:
            if include_transactions:
                running_net += r.deposit - r.withdrawal
                item = serialize_txn(r, category_labels=labels)
                item["running_party_net"] = _d2f(running_net)
                ledger.append(item)

            # Channel breakdown
            c_entry = ch_map.setdefault(
                r.channel, {"channel": r.channel, "deposits": Decimal("0.00"), "withdrawals": Decimal("0.00"), "count": 0}
            )
            c_entry["deposits"] += r.deposit
            c_entry["withdrawals"] += r.withdrawal
            c_entry["count"] += 1

            # Month-wise breakdown
            if include_period_breakdowns:
                m_entry = mo_map.setdefault(
                    r.month_key,
                    {
                        "month_key": r.month_key,
                        "month_label": r.month_label,
                        "fy": r.fy,
                        "deposits": Decimal("0.00"),
                        "withdrawals": Decimal("0.00"),
                        "count": 0,
                    },
                )
                m_entry["deposits"] += r.deposit
                m_entry["withdrawals"] += r.withdrawal
                m_entry["count"] += 1

                # Year-wise breakdown
                y_entry = yr_map.setdefault(
                    r.fy, {"fy": r.fy, "deposits": Decimal("0.00"), "withdrawals": Decimal("0.00"), "count": 0}
                )
                y_entry["deposits"] += r.deposit
                y_entry["withdrawals"] += r.withdrawal
                y_entry["count"] += 1

        channels_list = [
            {
                "channel": v["channel"],
                "deposits": _d2f(v["deposits"]),
                "withdrawals": _d2f(v["withdrawals"]),
                "net": _d2f(v["deposits"] - v["withdrawals"]),
                "count": v["count"],
            }
            for v in sorted(ch_map.values(), key=lambda x: -(x["deposits"] + x["withdrawals"]))
        ]
        monthly_list = (
            [
                {
                    "month_key": v["month_key"],
                    "month_label": v["month_label"],
                    "fy": v["fy"],
                    "deposits": _d2f(v["deposits"]),
                    "withdrawals": _d2f(v["withdrawals"]),
                    "net": _d2f(v["deposits"] - v["withdrawals"]),
                    "count": v["count"],
                }
                for k, v in sorted(mo_map.items())
            ]
            if include_period_breakdowns
            else []
        )
        yearly_list = (
            [
                {
                    "fy": v["fy"],
                    "deposits": _d2f(v["deposits"]),
                    "withdrawals": _d2f(v["withdrawals"]),
                    "net": _d2f(v["deposits"] - v["withdrawals"]),
                    "count": v["count"],
                }
                for k, v in sorted(yr_map.items())
            ]
            if include_period_breakdowns
            else []
        )

        tallies.append(
            {
                "party_name": party_name,
                "entity_group": group,
                "entity_group_label": labels.get(group, group),
                "total_deposits": _d2f(tot_d),
                "total_withdrawals": _d2f(tot_w),
                "net_difference": _d2f(net),
                "abs_net_difference": _d2f(abs(net)),
                "status": _tally_status(net),
                "txn_count": len(rows),
                "deposit_count": sum(1 for r in rows if r.deposit > 0),
                "withdrawal_count": sum(1 for r in rows if r.withdrawal > 0),
                "channels": [c["channel"] for c in channels_list],
                "channel_breakdown": channels_list,
                "monthly_breakdown": monthly_list,
                "yearly_breakdown": yearly_list,
                "first_date": rows[0].date.isoformat(),
                "last_date": rows[-1].date.isoformat(),
                "remark": remarks.get(party_name, ""),
                "transactions": ledger,
            }
        )

    tallies.sort(key=lambda x: -(x["total_deposits"] + x["total_withdrawals"]))
    return tallies


def build_cash_summary(
    txns: list[CleanedTransaction],
    home_branch: str,
    include_transactions: bool = True,
) -> dict:
    """Segregate Cash Deposits into Home Branch vs Other Branches + Cash Handling Charges."""
    home_rows = [t for t in txns if t.entity_group == "CASH_HOME_BRANCH"]
    other_rows = [t for t in txns if t.entity_group == "CASH_OTHER_BRANCH"]
    charges = [t for t in txns if t.is_cash_handling_charge]

    home_total = sum((t.deposit for t in home_rows), Decimal("0.00"))
    other_total = sum((t.deposit for t in other_rows), Decimal("0.00"))
    grand_total = home_total + other_total
    charges_total = sum((t.withdrawal for t in charges), Decimal("0.00"))

    by_branch: dict[tuple[str, str, str], list[CleanedTransaction]] = defaultdict(list)
    for t in home_rows + other_rows:
        acct_key = t.account_no or t.account_label or t.bank_name or t.source_file
        by_branch[(t.cash_scope, t.cash_branch or home_branch, acct_key)].append(t)

    branch_summary = []
    for (scope_lbl, br_name, _acct_key), rows in sorted(
        by_branch.items(), key=lambda kv: (0 if kv[0][0] == "HOME_BRANCH" else 1, -sum(x.deposit for x in kv[1]))
    ):
        sub = sum((r.deposit for r in rows), Decimal("0.00"))
        pct = float((sub / grand_total * Decimal("100")).quantize(Decimal("0.1"))) if grand_total > 0 else 0.0
        acct_label = (
            next((r.account_label for r in rows if r.account_label), "")
            or next((r.bank_name for r in rows if r.bank_name), "")
            or next((r.source_file for r in rows if r.source_file), "")
        )
        bank_name = next((r.bank_name for r in rows if r.bank_name), "")
        account_no = next((r.account_no for r in rows if r.account_no), "")
        source_files = sorted({r.source_file for r in rows if r.source_file})
        fys = sorted({r.fy for r in rows if r.fy})
        branch_summary.append(
            {
                "cash_scope": scope_lbl,
                "cash_scope_label": "Home Branch" if scope_lbl == "HOME_BRANCH" else "Other Branch",
                "branch": br_name,
                "account_label": acct_label,
                "bank_name": bank_name,
                "account_no": account_no,
                "source_files": source_files,
                "fys": fys,
                "count": len(rows),
                "total_deposit": _d2f(sub),
                "share_pct": pct,
            }
        )

    return {
        "home_branch": home_branch.upper(),
        "home_total": _d2f(home_total),
        "home_count": len(home_rows),
        "other_total": _d2f(other_total),
        "other_count": len(other_rows),
        "grand_total": _d2f(grand_total),
        "total_count": len(home_rows) + len(other_rows),
        "cash_handling_charges_total": _d2f(charges_total),
        "branch_summary": branch_summary,
        "home_transactions": [serialize_txn(t) for t in home_rows] if include_transactions else [],
        "other_transactions": [serialize_txn(t) for t in other_rows] if include_transactions else [],
        "charge_transactions": [serialize_txn(t) for t in charges] if include_transactions else [],
    }


def build_monthly_summary(
    txns: list[CleanedTransaction],
    balance_txns: list[CleanedTransaction] | None = None,
) -> list[dict]:
    """Compute month-by-month Deposits, Withdrawals, Net Flow, Cash Deposits, and Month-End Balance."""
    by_month: dict[str, list[CleanedTransaction]] = defaultdict(list)
    for t in txns:
        by_month[t.month_key].append(t)

    bal_by_month: dict[str, list[CleanedTransaction]] = defaultdict(list)
    for t in (balance_txns if balance_txns is not None else txns):
        bal_by_month[t.month_key].append(t)

    rows: list[dict] = []
    for m_key in sorted(by_month.keys()):
        m_txns = sorted(by_month[m_key], key=lambda x: (x.date, x.source_file, x.page_no, x.row_idx))
        tot_d = sum((t.deposit for t in m_txns), Decimal("0.00"))
        tot_w = sum((t.withdrawal for t in m_txns), Decimal("0.00"))
        cash_home = sum((t.deposit for t in m_txns if t.entity_group == "CASH_HOME_BRANCH"), Decimal("0.00"))
        cash_other = sum((t.deposit for t in m_txns if t.entity_group == "CASH_OTHER_BRANCH"), Decimal("0.00"))
        last = m_txns[-1]
        bal_candidates = sorted(bal_by_month.get(m_key, m_txns), key=lambda x: (x.date, x.source_file, x.page_no, x.row_idx))
        last_bal_txn = next((r for r in reversed(bal_candidates) if r.balance is not None), last)
        rows.append(
            {
                "month_key": m_key,
                "month_label": last.month_label,
                "fy": last.fy,
                "txn_count": len(m_txns),
                "total_deposits": _d2f(tot_d),
                "total_withdrawals": _d2f(tot_w),
                "net_flow": _d2f(tot_d - tot_w),
                "cash_home_deposits": _d2f(cash_home),
                "cash_other_deposits": _d2f(cash_other),
                "cash_total_deposits": _d2f(cash_home + cash_other),
                "month_end_balance": _d2f(last_bal_txn.balance),
                "month_end_balance_type": last_bal_txn.balance_type,
            }
        )
    return rows


def build_yearly_comparison(
    all_txns: list[CleanedTransaction],
    party_remarks: dict[str, str] | None = None,
    home_branch: str = "SHILLONG",
    category_labels: dict[str, str] | None = None,
    party_tally_groups: set[str] | None = None,
) -> dict:
    """Build side-by-side Financial Year comparison matrices for Parties and Cash Deposits."""
    remarks = party_remarks or {}
    labels = category_labels or ENTITY_GROUP_LABELS
    fys = sorted({t.fy for t in all_txns})

    # 1. Party Side-by-Side Matrix (all enabled party tally categories)
    party_buckets: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
    for t in all_txns:
        if not _default_tally_group_match(t.entity_group, party_tally_groups):
            continue
        key = (t.party_name, t.entity_group)
        fy_b = party_buckets[key].setdefault(
            t.fy, {"deposits": Decimal("0.00"), "withdrawals": Decimal("0.00"), "count": 0}
        )
        fy_b["deposits"] += t.deposit
        fy_b["withdrawals"] += t.withdrawal
        fy_b["count"] += 1

    party_rows: list[dict] = []
    for (party_name, group), fy_map in party_buckets.items():
        tot_d = Decimal("0.00")
        tot_w = Decimal("0.00")
        tot_c = 0
        by_fy = {}
        for fy in fys:
            b = fy_map.get(fy, {"deposits": Decimal("0.00"), "withdrawals": Decimal("0.00"), "count": 0})
            d, w, c = b["deposits"], b["withdrawals"], b["count"]
            tot_d += d
            tot_w += w
            tot_c += c
            by_fy[fy] = {
                "deposits": _d2f(d),
                "withdrawals": _d2f(w),
                "net": _d2f(d - w),
                "count": c,
            }
        net_all = tot_d - tot_w
        party_rows.append(
            {
                "party_name": party_name,
                "entity_group": group,
                "entity_group_label": labels.get(group, group),
                "by_fy": by_fy,
                "combined": {
                    "deposits": _d2f(tot_d),
                    "withdrawals": _d2f(tot_w),
                    "net": _d2f(net_all),
                    "count": tot_c,
                },
                "status": _tally_status(net_all),
                "remark": remarks.get(party_name, ""),
                "_sort_vol": tot_d + tot_w,
            }
        )
    party_rows.sort(key=lambda r: -r["_sort_vol"])
    for r in party_rows:
        r.pop("_sort_vol", None)

    # 2. Cash Deposit Side-by-Side Matrix (Home vs each Other Branch vs Total)
    cash_txns = [t for t in all_txns if t.channel == "CASH DEPOSIT"]
    home_by_fy = {fy: Decimal("0.00") for fy in fys}
    other_by_fy = {fy: Decimal("0.00") for fy in fys}
    branch_by_fy: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(lambda: {fy: Decimal("0.00") for fy in fys})

    for t in cash_txns:
        if t.entity_group == "CASH_HOME_BRANCH":
            home_by_fy[t.fy] += t.deposit
            branch_by_fy[("HOME_BRANCH", t.cash_branch or home_branch)][t.fy] += t.deposit
        else:
            other_by_fy[t.fy] += t.deposit
            branch_by_fy[("OTHER_BRANCH", t.cash_branch or "OTHER")][t.fy] += t.deposit

    def _cash_row(label: str, scope_tag: str, fy_vals: dict[str, Decimal]) -> dict:
        tot = sum(fy_vals.values(), Decimal("0.00"))
        return {
            "label": label,
            "scope": scope_tag,
            "by_fy": {fy: _d2f(fy_vals[fy]) for fy in fys},
            "combined": _d2f(tot),
        }

    cash_rows = [
        _cash_row(f"Home Branch Total ({home_branch.upper()})", "HOME_SUMMARY", home_by_fy),
        _cash_row("Other Branches Total", "OTHER_SUMMARY", other_by_fy),
    ]
    for (sc, br), vals in sorted(branch_by_fy.items(), key=lambda kv: (0 if kv[0][0] == "HOME_BRANCH" else 1, kv[0][1])):
        cash_rows.append(_cash_row(f"Branch: {br}", sc, vals))
    grand_by_fy = {fy: home_by_fy[fy] + other_by_fy[fy] for fy in fys}
    cash_rows.append(_cash_row("Grand Total Cash Deposits", "GRAND_TOTAL", grand_by_fy))

    return {
        "fys": fys,
        "party_rows": party_rows,
        "cash_rows": cash_rows,
    }


def build_self_and_other(
    txns: list[CleanedTransaction],
    include_transactions: bool = True,
    category_labels: dict[str, str] | None = None,
    excluded_codes: set[str] | None = None,
    included_codes: set[str] | None = None,
) -> dict:
    """Summarize non-third-party and custom categories (Self/Own, Custom, Bank Charges, Interest, Export Bills, ATM/POS, CTS)."""
    labels = category_labels or ENTITY_GROUP_LABELS
    exc_set = {c.upper() for c in (excluded_codes or set())}
    inc_set = {c.upper() for c in (included_codes or set())}
    base_groups = ["SELF_OWN", "BANK_CHARGES", "INTEREST_INCOME", "EXPORT_BILLS", "ATM_POS", "CTS_REVERSAL"]
    custom_groups = [c for c in labels.keys() if c not in ENTITY_GROUP_LABELS]
    groups = base_groups + custom_groups

    summary = []
    buckets: dict[str, list[dict]] = {}
    for g in groups:
        rows = [t for t in txns if t.entity_group == g]
        d = sum((r.deposit for r in rows), Decimal("0.00"))
        w = sum((r.withdrawal for r in rows), Decimal("0.00"))
        is_excluded = (g in exc_set) or (bool(inc_set) and g not in inc_set)
        summary.append(
            {
                "entity_group": g,
                "label": labels.get(g, g),
                "count": len(rows),
                "deposits": _d2f(d),
                "withdrawals": _d2f(w),
                "net": _d2f(d - w),
                "is_custom": g not in ENTITY_GROUP_LABELS,
                "is_excluded": is_excluded,
            }
        )
        if include_transactions:
            buckets[g] = [serialize_txn(r, category_labels=labels) for r in rows]

    # Build Contra self-transfer reconciliation (matched pairs cancelling to ₹0.00 vs unmatched Self/Own)
    by_contra: dict[str, list[CleanedTransaction]] = defaultdict(list)
    for t in txns:
        if t.contra_match_id:
            by_contra[t.contra_match_id].append(t)

    matched_txn_ids: set[str] = set()
    matched_d = Decimal("0.00")
    matched_w = Decimal("0.00")
    pairs_out: list[dict] = []
    for cid, grp in sorted(by_contra.items()):
        has_d = any(x.deposit > 0 for x in grp)
        has_w = any(x.withdrawal > 0 for x in grp)
        if not (has_d and has_w):
            continue
        wd = next((x for x in grp if x.withdrawal > 0), grp[0])
        cr = next((x for x in grp if x.deposit > 0), grp[-1])
        for x in grp:
            matched_txn_ids.add(x.txn_id)
            matched_d += x.deposit
            matched_w += x.withdrawal
        pairs_out.append(
            {
                "contra_match_id": cid,
                "label": getattr(wd, "contra_pair_label", "") or getattr(cr, "contra_pair_label", "") or _contra_pair_label(wd, cr),
                "date": wd.date.strftime("%d-%m-%Y"),
                "date_iso": wd.date.isoformat(),
                "amount": _d2f(wd.withdrawal),
                "from_account": _acct_display_short(wd),
                "to_account": _acct_display_short(cr),
            }
        )
    pairs_out.sort(key=lambda p: (p["date_iso"], p["contra_match_id"]), reverse=True)

    unmatched_self = [
        t for t in txns if t.entity_group == "SELF_OWN" and t.txn_id not in matched_txn_ids
    ]
    un_d = sum((r.deposit for r in unmatched_self), Decimal("0.00"))
    un_w = sum((r.withdrawal for r in unmatched_self), Decimal("0.00"))

    contra_reconciliation = {
        "matched_pair_count": len(pairs_out),
        "matched_deposits": _d2f(matched_d),
        "matched_withdrawals": _d2f(matched_w),
        "matched_net": _d2f(matched_d - matched_w),
        "unmatched_self_count": len(unmatched_self),
        "unmatched_self_deposits": _d2f(un_d),
        "unmatched_self_withdrawals": _d2f(un_w),
        "unmatched_self_net": _d2f(un_d - un_w),
        "pairs": pairs_out[:50],
    }

    return {"summary": summary, "buckets": buckets, "contra_reconciliation": contra_reconciliation}


CREDIT_ACCOUNT_TYPES = {"CC", "OD", "LOAN"}


def build_kpis(
    txns: list[CleanedTransaction],
    party_tallies: list[dict],
    cash_summary: dict,
    balance_txns: list[CleanedTransaction] | None = None,
    category_labels: dict[str, str] | None = None,
) -> dict:
    """Build top-level KPIs, Bank vs CC/OD/Loan split, and entity-group / channel reconciliation totals."""
    labels = category_labels or ENTITY_GROUP_LABELS
    tot_d = sum((t.deposit for t in txns), Decimal("0.00"))
    tot_w = sum((t.withdrawal for t in txns), Decimal("0.00"))
    third_parties = [p for p in party_tallies if p["entity_group"] == "THIRD_PARTY"]
    unbalanced = [p for p in third_parties if p["status"] != "Tallied"]

    bal_src = balance_txns if balance_txns is not None else txns
    acct_buckets: dict[str, list[CleanedTransaction]] = defaultdict(list)
    for t in txns:
        akey = t.account_no or t.account_label or t.source_file
        acct_buckets[akey].append(t)

    bal_acct_buckets: dict[str, list[CleanedTransaction]] = defaultdict(list)
    for t in bal_src:
        akey = t.account_no or t.account_label or t.source_file
        bal_acct_buckets[akey].append(t)

    all_acct_keys = set(acct_buckets.keys()) | set(bal_acct_buckets.keys())
    account_summaries: list[dict] = []
    for akey in all_acct_keys:
        rows = acct_buckets.get(akey, [])
        bal_rows = bal_acct_buckets.get(akey, rows)
        rows_sorted = sorted(rows, key=lambda x: (x.date, x.source_file, x.stmt_seq, x.page_no, x.row_idx))
        bal_sorted = sorted(bal_rows, key=lambda x: (x.date, x.source_file, x.stmt_seq, x.page_no, x.row_idx))
        ref_rows = rows_sorted or bal_sorted
        ad = sum((r.deposit for r in rows_sorted), Decimal("0.00"))
        aw = sum((r.withdrawal for r in rows_sorted), Decimal("0.00"))
        atype = next((r.account_type for r in ref_rows if r.account_type and r.account_type != "UNKNOWN"), "UNKNOWN")
        alabel = next((r.account_label for r in ref_rows if r.account_label), "") or akey
        is_credit = atype.upper() in CREDIT_ACCOUNT_TYPES
        last_with_bal = next((r for r in reversed(bal_sorted) if r.balance is not None), None)
        cbal = last_with_bal.balance if last_with_bal is not None else None
        cbtype = (
            ("Dr" if cbal < Decimal("0.00") else "Cr")
            if cbal is not None
            else (last_with_bal.balance_type if last_with_bal is not None else "Cr")
        )
        account_summaries.append(
            {
                "account_key": akey,
                "account_no": next((r.account_no for r in ref_rows if r.account_no), ""),
                "account_label": alabel,
                "account_type": atype,
                "is_credit_facility": is_credit,
                "count": len(rows_sorted),
                "deposits": _d2f(ad),
                "withdrawals": _d2f(aw),
                "net": _d2f(ad - aw),
                "closing_balance": _d2f(cbal),
                "closing_balance_type": cbtype,
            }
        )
    account_summaries.sort(key=lambda a: (1 if a["is_credit_facility"] else 0, a["account_label"]))

    def _summarize_group(is_credit: bool) -> dict:
        grp_accts = [a for a in account_summaries if a["is_credit_facility"] is is_credit]
        grp_txns = [t for t in txns if (t.account_type.upper() in CREDIT_ACCOUNT_TYPES) is is_credit]
        gd = sum((r.deposit for r in grp_txns), Decimal("0.00"))
        gw = sum((r.withdrawal for r in grp_txns), Decimal("0.00"))
        bals = [Decimal(str(a["closing_balance"])) for a in grp_accts if a["closing_balance"] is not None]
        gbal = sum(bals, Decimal("0.00")) if bals else None
        return {
            "account_count": len(grp_accts),
            "txn_count": len(grp_txns),
            "deposits": _d2f(gd),
            "withdrawals": _d2f(gw),
            "net": _d2f(gd - gw),
            "closing_balance": _d2f(gbal),
            "closing_balance_type": ("Dr" if gbal < Decimal("0.00") else "Cr") if gbal is not None else "Cr",
        }

    bank_accounts = _summarize_group(False)
    credit_accounts = _summarize_group(True)

    entity_breakdown = []
    present_codes = list(labels.keys())
    for t in txns:
        if t.entity_group not in present_codes:
            present_codes.append(t.entity_group)
    for code in present_codes:
        rows = [t for t in txns if t.entity_group == code]
        if not rows:
            continue
        ed = sum((r.deposit for r in rows), Decimal("0.00"))
        ew = sum((r.withdrawal for r in rows), Decimal("0.00"))
        entity_breakdown.append(
            {
                "code": code,
                "label": labels.get(code, code),
                "count": len(rows),
                "deposits": _d2f(ed),
                "withdrawals": _d2f(ew),
                "net": _d2f(ed - ew),
            }
        )

    channel_map: dict[str, dict] = {}
    for t in txns:
        c = channel_map.setdefault(
            t.channel, {"channel": t.channel, "count": 0, "deposits": Decimal("0.00"), "withdrawals": Decimal("0.00")}
        )
        c["count"] += 1
        c["deposits"] += t.deposit
        c["withdrawals"] += t.withdrawal
    channel_breakdown = [
        {
            "channel": v["channel"],
            "count": v["count"],
            "deposits": _d2f(v["deposits"]),
            "withdrawals": _d2f(v["withdrawals"]),
            "net": _d2f(v["deposits"] - v["withdrawals"]),
        }
        for v in sorted(channel_map.values(), key=lambda x: -(x["deposits"] + x["withdrawals"]))
    ]

    return {
        "txn_count": len(txns),
        "total_deposits": _d2f(tot_d),
        "total_withdrawals": _d2f(tot_w),
        "net_flow": _d2f(tot_d - tot_w),
        "has_bank_accounts": bank_accounts["txn_count"] > 0,
        "has_credit_accounts": credit_accounts["txn_count"] > 0,
        "bank_accounts": bank_accounts,
        "credit_accounts": credit_accounts,
        "account_summaries": account_summaries,
        "cash_home_total": cash_summary["home_total"],
        "cash_other_total": cash_summary["other_total"],
        "cash_grand_total": cash_summary["grand_total"],
        "third_party_count": len(third_parties),
        "third_party_unbalanced_count": len(unbalanced),
        "entity_breakdown": entity_breakdown,
        "channel_breakdown": channel_breakdown,
    }


def build_audit_alerts(
    txns: list[CleanedTransaction],
    party_tallies: list[dict],
    statements_meta: list[dict],
    locked_files: list[str] | None = None,
    overlap_pairs: list[dict] | None = None,
    suppressed_duplicate_total: int = 0,
) -> dict:
    """Compute CA audit-readiness alerts: Sec 269ST cash >= 2L, SFT annual cash, large missing remarks, unverified/locked files, and overlapping statements."""
    # 1. Section 269ST single cash deposits >= Rs 2,00,000
    sec_269st = []
    for t in txns:
        if t.channel == "CASH DEPOSIT" and t.deposit >= Decimal("200000.00"):
            sec_269st.append(
                {
                    "date": t.date.strftime("%d-%m-%Y"),
                    "account_label": t.account_label or t.source_file,
                    "branch": t.cash_branch or "HOME",
                    "scope": t.cash_scope,
                    "amount": _d2f(t.deposit),
                }
            )

    # 2. SFT / Form 61A annual cash deposit thresholds (Savings >= 10L, Current/CC/OD >= 50L)
    fy_acct_cash: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for t in txns:
        if t.channel == "CASH DEPOSIT" and t.deposit > 0:
            atype = t.account_type if t.account_type != "UNKNOWN" else "CURRENT"
            fy_acct_cash[(t.fy, atype)] += t.deposit

    sft_cash = []
    for (fy, atype), tot in sorted(fy_acct_cash.items()):
        limit = Decimal("1000000.00") if atype == "SAVINGS" else Decimal("5000000.00")
        if tot >= limit:
            sft_cash.append(
                {
                    "fy": fy,
                    "account_type": atype,
                    "total_cash": _d2f(tot),
                    "threshold": _d2f(limit),
                }
            )

    # 3. Large third-party net differences (>= Rs 1,00,000) without a written reason/remark
    missing_remarks = [
        {
            "party_name": p["party_name"],
            "net_difference": p["net_difference"],
            "abs_net": p["abs_net_difference"],
            "status": p["status"],
        }
        for p in party_tallies
        if p["entity_group"] == "THIRD_PARTY"
        and p["abs_net_difference"] >= 100000.0
        and not (p.get("remark") or "").strip()
    ]

    # 4. Unverified (non-excluded) or password-locked statements
    unverified_or_locked = []
    for s in statements_meta:
        if not s.get("is_excluded") and not s.get("is_verified"):
            unverified_or_locked.append({"file_name": s["source_file"], "issue": "Verification mismatch"})
    for lf in (locked_files or []):
        unverified_or_locked.append({"file_name": lf, "issue": "Password locked"})

    overlapping_statements = list(overlap_pairs or [])

    total = (
        len(sec_269st)
        + len(sft_cash)
        + len(missing_remarks)
        + len(unverified_or_locked)
        + len(overlapping_statements)
    )
    return {
        "total_alerts": total,
        "sec_269st": sec_269st,
        "sft_cash": sft_cash,
        "missing_remarks": missing_remarks,
        "unverified_or_locked": unverified_or_locked,
        "overlapping_statements": overlapping_statements,
        "suppressed_duplicate_total": int(suppressed_duplicate_total),
    }
