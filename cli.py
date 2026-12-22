"""Command-line batch cleaner and Excel/PDF/CSV exporter."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app import create_workspace
from cleaner.aggregator import describe_filter, filter_transactions
from exporter.csv_export import export_csv_dataset
from exporter.excel_export import export_full_workbook
from exporter.pdf_export import export_full_pdf


def main() -> int:
    parser = argparse.ArgumentParser(description="Clean bank statements and export Excel, PDF, and CSV.")
    parser.add_argument("--input", default=str(BASE_DIR.parent), help="Root folder containing bank folders or statements")
    parser.add_argument("--out", default=str(BASE_DIR.parent / "Cleaned_Bank_Statements.xlsx"), help="Output .xlsx path")
    parser.add_argument("--pdf-out", default="", help="Optional output .pdf reconciliation report path")
    parser.add_argument("--scope", default="all", choices=["all", "fy", "file", "month", "range"])
    parser.add_argument("--fy", default="")
    parser.add_argument("--file", default="")
    parser.add_argument("--month", default="")
    parser.add_argument("--from", dest="date_from", default="")
    parser.add_argument("--to", dest="date_to", default="")
    parser.add_argument("--bank", default="")
    parser.add_argument("--account-no", default="")
    parser.add_argument("--account-type", default="")
    parser.add_argument("--data-dir", default=None, help="Optional workspace data directory")
    parser.add_argument("--clean-start", action="store_true", help="Do not seed existing client data")
    parser.add_argument("--csv-dir", default="", help="Optional directory to also write CSV exports")
    args = parser.parse_args()

    ws = create_workspace(
        data_dir=args.data_dir,
        seed_root_dir=None if args.clean_start else args.input,
        clean_start=args.clean_start,
    )
    for st in ws.statements:
        r = st.reconciliation
        status = "100% VERIFIED" if r.is_verified else f"MISMATCH ({len(r.balance_errors)} errors)"
        closing_str = f"{r.closing_balance:,.2f}" if r.closing_balance is not None else "N/A"
        print(
            f"[{status}] {st.metadata.source_file} ({st.metadata.account_label}): {r.txn_count} txns | "
            f"Withdrawals={r.computed_withdrawals:,.2f} | Deposits={r.computed_deposits:,.2f} | "
            f"Closing={closing_str}"
        )
    for err in ws.load_errors:
        print(f"[WARNING] {err}")

    all_txns = ws.get_cleaned_transactions()
    filtered = filter_transactions(
        all_txns,
        scope=args.scope,
        fy=args.fy,
        source_file=args.file,
        month=args.month,
        date_from=args.date_from,
        date_to=args.date_to,
        bank=args.bank,
        account_no=args.account_no,
        account_type=args.account_type,
    )
    desc = describe_filter(
        scope=args.scope,
        fy=args.fy,
        source_file=args.file,
        month=args.month,
        date_from=args.date_from,
        date_to=args.date_to,
        bank=args.bank,
        account_no=args.account_no,
        account_type=args.account_type,
    )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    export_full_workbook(
        filtered_txns=filtered,
        all_txns=all_txns,
        statements=ws.statements,
        state=ws.state,
        filter_desc=desc,
        out_path=out_path,
    )
    print(f"Exported {len(filtered)} transactions ({desc}) -> {out_path}")

    if args.pdf_out:
        pdf_path = Path(args.pdf_out)
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        export_full_pdf(
            filtered_txns=filtered,
            all_txns=all_txns,
            statements=ws.statements,
            state=ws.state,
            client_profile=ws.profile,
            filter_desc=desc,
            out_path=pdf_path,
        )
        print(f"Exported PDF Reconciliation Report -> {pdf_path}")

    if args.csv_dir:
        cdir = Path(args.csv_dir)
        cdir.mkdir(parents=True, exist_ok=True)
        for ds in ("ledger", "party_tally", "cash_deposits", "monthly_summary", "yearly_comparison"):
            fname, raw = export_csv_dataset(ds, filtered, all_txns, ws.state)
            (cdir / fname).write_bytes(raw)
        print(f"Exported CSV datasets -> {cdir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
