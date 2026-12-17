"""Tests for fuzzy alias merging, workspace state persistence, filtering, monthly & yearly summaries."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cleaner.aggregator import (
    annotate_cts_pairs,
    build_monthly_summary,
    build_party_tallies,
    build_yearly_comparison,
    filter_transactions,
)
from cleaner.classifier import classify_transaction
from cleaner.normalizer import (
    apply_workspace_rules,
    find_merge_suggestions,
    load_workspace_state,
    save_workspace_state,
)
from parsers.sib_pdf import parse_sib_pdf

SIB_DIR = Path(__file__).resolve().parents[2] / "SIB"
_HAS_SIB = (SIB_DIR / "SIB 22-23.pdf").exists() and (SIB_DIR / "SIB 23-24.pdf").exists()


@unittest.skipUnless(_HAS_SIB, "Requires local SIB sample PDFs outside repo")
class TestNormalizerAndAggregations(unittest.TestCase):
    def setUp(self):
        self.txns = []
        for fn in ("SIB 22-23.pdf", "SIB 23-24.pdf"):
            parsed = parse_sib_pdf(SIB_DIR / fn)
            for raw in parsed.transactions:
                self.txns.append(classify_transaction(raw, home_branch="SHILLONG", account_holder="BRYAN KINGSLEY KHONGDEIT"))
        annotate_cts_pairs(self.txns)

    def test_fuzzy_suggestion_catches_kgn_garments_and_merge_persists(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            st = load_workspace_state(state_path)
            apply_workspace_rules(self.txns, st)
            sugs = find_merge_suggestions(self.txns, st)
            kgn = [s for s in sugs if {"KGNGARMENTS", "K G N GARMENTS"} == {s["a"], s["b"]}]
            self.assertEqual(len(kgn), 1)
            self.assertEqual(kgn[0]["score"], 100)

            st["aliases"]["KGNGARMENTS"] = "K G N GARMENTS"
            st["party_remarks"]["K G N GARMENTS"] = "Same garment supplier"
            save_workspace_state(state_path, st)

            reloaded = load_workspace_state(state_path)
            apply_workspace_rules(self.txns, reloaded)
            tallies = build_party_tallies(self.txns, reloaded["party_remarks"])
            kgn_tally = next(p for p in tallies if p["party_name"] == "K G N GARMENTS")
            self.assertEqual(kgn_tally["total_deposits"], 245000.00)  # 25k + 50k + 170k
            self.assertEqual(kgn_tally["remark"], "Same garment supplier")

    def test_five_scope_filters_monthly_and_yearly_comparison(self):
        apply_workspace_rules(self.txns, load_workspace_state(Path("nonexistent.json")))

        fy1 = filter_transactions(self.txns, scope="fy", fy="FY 2022-23")
        self.assertEqual(len(fy1), 30)

        f2 = filter_transactions(self.txns, scope="file", source_file="SIB 23-24.pdf")
        self.assertEqual(len(f2), 100)

        m_may = filter_transactions(self.txns, scope="month", month="2023-05")
        self.assertTrue(all(t.month_key == "2023-05" for t in m_may))
        self.assertGreater(len(m_may), 0)

        rng = filter_transactions(self.txns, scope="range", date_from="2023-12-01", date_to="2023-12-31")
        self.assertTrue(all("2023-12-01" <= t.date.isoformat() <= "2023-12-31" for t in rng))

        monthly = build_monthly_summary(self.txns)
        self.assertEqual(sum(m["txn_count"] for m in monthly), 130)

        yc = build_yearly_comparison(self.txns, {}, "SHILLONG")
        self.assertEqual(yc["fys"], ["FY 2022-23", "FY 2023-24"])
        grand_cash = next(r for r in yc["cash_rows"] if r["scope"] == "GRAND_TOTAL")
        self.assertAlmostEqual(
            grand_cash["by_fy"]["FY 2022-23"] + grand_cash["by_fy"]["FY 2023-24"],
            grand_cash["combined"],
            places=2,
        )


if __name__ == "__main__":
    unittest.main()
