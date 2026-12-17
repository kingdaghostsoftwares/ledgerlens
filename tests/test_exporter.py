"""Tests for 7-sheet Excel export, single-party export, CSV export, and tabular CSV/XLSX import."""

import csv
import io
from pathlib import Path
import sys
import tempfile
import unittest

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cleaner.aggregator import annotate_cts_pairs, build_party_tallies
from cleaner.classifier import classify_transaction
from cleaner.normalizer import DEFAULT_STATE, apply_workspace_rules
from exporter.csv_export import export_csv_dataset
from exporter.excel_export import export_full_workbook, export_party_workbook
from parsers.sib_pdf import parse_sib_pdf
from parsers.tabular import inspect_tabular_headers, parse_tabular_file

SIB_DIR = Path(__file__).resolve().parents[2] / "SIB"


class TestExporterAndTabular(unittest.TestCase):
    @unittest.skipUnless(
        (SIB_DIR / "SIB 22-23.pdf").exists() and (SIB_DIR / "SIB 23-24.pdf").exists(),
        "Requires local SIB sample PDFs outside repo",
    )
    def test_full_7_sheet_excel_and_party_exports(self):
        statements = [
            parse_sib_pdf(SIB_DIR / "SIB 22-23.pdf", is_readonly=True),
            parse_sib_pdf(SIB_DIR / "SIB 23-24.pdf", is_readonly=True),
        ]
        txns = []
        for st in statements:
            for raw in st.transactions:
                txns.append(classify_transaction(raw, home_branch="SHILLONG", account_holder="BRYAN KINGSLEY KHONGDEIT"))
        annotate_cts_pairs(txns)
        state = dict(DEFAULT_STATE)
        state["party_remarks"] = {"TEILANG PDE": "Business advance & repayment"}
        apply_workspace_rules(txns, state)
        txns.sort(key=lambda x: (x.date, x.source_file, x.page_no, x.row_idx))

        xlsx_bytes = export_full_workbook(
            filtered_txns=txns,
            all_txns=txns,
            statements=statements,
            state=state,
            filter_desc="All Years Combined",
        )
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
        self.assertEqual(
            wb.sheetnames,
            [
                "Executive_Summary",
                "Party_Tally",
                "Yearly_Comparison",
                "Monthly_Summary",
                "Cash_Deposits",
                "Self_Charges_Other",
                "Cleaned_Master_Ledger",
            ],
        )
        ws_ledger = wb["Cleaned_Master_Ledger"]
        # 130 transactions starting row 5 -> rows 5..134 + total row 135
        self.assertEqual(ws_ledger["K135"].value, "=SUM(K5:K134)")
        self.assertEqual(ws_ledger["L135"].value, "=SUM(L5:L134)")

        tallies = build_party_tallies(txns, state["party_remarks"])
        teilang = next(p for p in tallies if p["party_name"] == "TEILANG PDE")
        p_bytes = export_party_workbook(teilang, "All Years Combined", group_by="month")
        p_wb = openpyxl.load_workbook(io.BytesIO(p_bytes), data_only=False)
        self.assertEqual(p_wb.sheetnames, ["Party_Summary", "Party_Ledger"])

        fname, csv_bytes = export_csv_dataset("party_tally", txns, txns, state)
        self.assertEqual(fname, "Party_Tally.csv")
        rows = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
        self.assertEqual(rows[0][0], "Party Name")
        self.assertGreater(len(rows), 5)

    def test_generic_csv_and_xlsx_tabular_import(self):
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "other_bank.csv"
            csv_path.write_text(
                "Txn Date,Narration,Chq No,Withdrawal,Deposit,Balance\n"
                "01-04-2024,RTGS/UTR99887766/USER A,,0,5000000.00,5000000.00\n"
                "02-04-2024,UPI/HDFC/RRN-123456789012/USER A/Test,,0,20000.00,5020000.00\n"
                "03-04-2024,NEFT:USER A,,1000000.00,0,4020000.00\n"
                "04-04-2024,BY CASH BR:MUMBAI,,0,50000.00,4070000.00\n",
                encoding="utf-8",
            )
            info = inspect_tabular_headers(csv_path)
            self.assertEqual(info["suggested_mapping"]["date"], 0)
            parsed = parse_tabular_file(csv_path, home_branch="SHILLONG")
            self.assertTrue(parsed.reconciliation.is_verified)
            self.assertEqual(parsed.reconciliation.txn_count, 4)

            cleaned = [classify_transaction(r, home_branch="SHILLONG") for r in parsed.transactions]
            tallies = build_party_tallies(cleaned)
            user_a = next(p for p in tallies if p["party_name"] == "USER A")
            self.assertEqual(user_a["total_deposits"], 5020000.00)
            self.assertEqual(user_a["total_withdrawals"], 1000000.00)
            self.assertEqual(user_a["net_difference"], 4020000.00)
            self.assertEqual(cleaned[3].entity_group, "CASH_OTHER_BRANCH")


if __name__ == "__main__":
    unittest.main()
