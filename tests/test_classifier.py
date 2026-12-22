"""Tests for multi-channel classification, cash branch segregation, and total integrity."""

from datetime import date
from decimal import Decimal
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cleaner.aggregator import annotate_cts_pairs, build_cash_summary, build_party_tallies
from cleaner.classifier import classify_transaction
from parsers.models import RawTransaction
from parsers.sib_pdf import parse_sib_pdf

SIB_DIR = Path(__file__).resolve().parents[2] / "SIB"


def _mk_raw(particulars: str, withdrawal: str = "0.00", deposit: str = "0.00", chq_no: str = "", d: date = date(2023, 5, 20)) -> RawTransaction:
    w, dep = Decimal(withdrawal), Decimal(deposit)
    return RawTransaction(
        txn_id="t1",
        date=d,
        particulars=particulars,
        chq_no=chq_no,
        withdrawal=w,
        deposit=dep,
        balance=Decimal("1000.00"),
        balance_type="Cr",
        page_no=1,
        row_idx=1,
        source_file="synthetic.pdf",
    )


class TestClassifier(unittest.TestCase):
    def test_multi_channel_and_rtgs_upi_neft_imps(self):
        rtgs = classify_transaction(_mk_raw("RTGS/HDFCR52023052012345678/USER A TRADERS", deposit="5000000.00"))
        self.assertEqual(rtgs.channel, "RTGS")
        self.assertEqual(rtgs.raw_party, "USER A TRADERS")
        self.assertEqual(rtgs.entity_group, "THIRD_PARTY")

        upi = classify_transaction(_mk_raw("UPI/UTIB/RRN-314157888609/SHEKH EMAMUL HAQUE/Payment f", deposit="50000.00"))
        self.assertEqual(upi.channel, "UPI")
        self.assertEqual(upi.raw_party, "SHEKH EMAMUL HAQUE")

        neft = classify_transaction(_mk_raw("NEFT:MAHMUDUL HASSAN", deposit="190000.00"))
        self.assertEqual(neft.channel, "NEFT")
        self.assertEqual(neft.raw_party, "MAHMUDUL HASSAN")

        imps = classify_transaction(_mk_raw("IMPS/ICIC/314017200066/K G N GARMENTS/client", deposit="170000.00"))
        self.assertEqual(imps.channel, "IMPS")
        self.assertEqual(imps.raw_party, "K G N GARMENTS")

        mob_f = classify_transaction(_mk_raw("MOB/Family/TEILANG PDE", withdrawal="500000.00"))
        mob_b = classify_transaction(_mk_raw("MOB/Bill Payment/TEILANG PDE", withdrawal="129500.00"))
        mob_p = classify_transaction(_mk_raw("MOB/payment/TEILANG PDE", deposit="100000.00"))
        chq_t = classify_transaction(_mk_raw("TEILANG PDE", withdrawal="1325000.00", chq_no="1020029"))
        self.assertEqual({mob_f.raw_party, mob_b.raw_party, mob_p.raw_party, chq_t.raw_party}, {"TEILANG PDE"})

        sbi_neft = classify_transaction(
            _mk_raw("DEP TFR NEFT*INDB0000006*INDBH05054 116697*MSTC LIMITED ME 0099509044300 AT 18628 TRADERS BRANCH SHILLONG", deposit="9987200.00")
        )
        self.assertEqual(sbi_neft.channel, "NEFT")
        self.assertEqual(sbi_neft.raw_party, "MSTC LIMITED ME")

        sbi_chq = classify_transaction(
            _mk_raw("CAS CHQ XFER WD CHEQUE TRANSFER TO 0037580961683 OF SWASTIK EARTHMOVERS AT 18628 TRADERS BRANCH SHILLONG", withdrawal="500000.00")
        )
        self.assertEqual(sbi_chq.channel, "CHEQUE TRANSFER")
        self.assertEqual(sbi_chq.raw_party, "SWASTIK EARTHMOVERS")

        sib_m1 = classify_transaction(_mk_raw("TO:SIBLH24108342740:MSTC LIMITED", withdrawal="100000.00"))
        sib_m2 = classify_transaction(_mk_raw("TO:SIBLH24292415531:MSTC LIMITED MEGHALAYA CO", withdrawal="200000.00"))
        sib_m3 = classify_transaction(_mk_raw("TO:SIBLH23311477304:MSTC LIMITED", withdrawal="150000.00"))
        self.assertEqual(sib_m1.raw_party, "MSTC LIMITED")
        self.assertEqual(sib_m2.raw_party, "MSTC LIMITED MEGHALAYA CO")
        self.assertEqual(sib_m3.raw_party, "MSTC LIMITED")
        self.assertEqual(sib_m1.reference_no, "SIBLH24108342740")

        sib_ep1 = classify_transaction(_mk_raw("TO:SIBLH24073494534:EPHIYOO MUKHIM", withdrawal="50000.00"))
        sib_ep2 = classify_transaction(_mk_raw("EPHIYOO MUKHIM", withdrawal="50000.00"))
        self.assertEqual(sib_ep1.raw_party, "EPHIYOO MUKHIM")
        self.assertEqual(sib_ep2.raw_party, "EPHIYOO MUKHIM")

        sib_ken = classify_transaction(_mk_raw("TO:SIBLH24143316823:KENNY KHARKONGOR", withdrawal="25000.00"))
        self.assertEqual(sib_ken.raw_party, "KENNY KHARKONGOR")

        sib_ret = classify_transaction(_mk_raw("RETURN AGAINST RTGS TRANSFER : SIBLH24219407231", deposit="100000.00"))
        self.assertEqual(sib_ret.channel, "RTGS")
        self.assertEqual(sib_ret.reference_no, "SIBLH24219407231")
        self.assertEqual(sib_ret.raw_party, "RTGS RETURN (SIBLH24219407231)")

    def test_cash_branch_segregation(self):
        home1 = classify_transaction(_mk_raw("BY CASH BR:SHILLONG", deposit="500000.00"), home_branch="SHILLONG")
        home2 = classify_transaction(_mk_raw("BY CASH:Initial payment on 13-06-2022", deposit="10500.00"), home_branch="SHILLONG")
        other1 = classify_transaction(_mk_raw("BY CASH BR:SALT LAKE, KOLKATA", deposit="800000.00"), home_branch="SHILLONG")
        other2 = classify_transaction(_mk_raw("BY CASH BR:KANKURGACHI, KOLKATA", deposit="292000.00"), home_branch="SHILLONG")

        self.assertEqual(home1.entity_group, "CASH_HOME_BRANCH")
        self.assertEqual(home2.entity_group, "CASH_HOME_BRANCH")
        self.assertEqual(other1.entity_group, "CASH_OTHER_BRANCH")
        self.assertEqual(other2.entity_group, "CASH_OTHER_BRANCH")

        cs = build_cash_summary([home1, home2, other1, other2], "SHILLONG")
        self.assertEqual(cs["home_total"], 510500.00)
        self.assertEqual(cs["other_total"], 1092000.00)
        self.assertEqual(cs["grand_total"], 1602500.00)

    def test_cash_branch_summary_includes_account_statement_and_fy(self):
        r1 = _mk_raw("BY CASH BR:SHILLONG", deposit="100000.00", d=date(2024, 6, 15))
        r1.source_file = "hdfc_24_25.pdf"
        r1.bank_name = "HDFC Bank"
        r1.account_no = "000111222333"
        r1.account_label = "HDFC Savings (..2333)"

        r2 = _mk_raw("BY CASH BR:SHILLONG", deposit="250000.00", d=date(2024, 8, 10))
        r2.source_file = "sbi_24_25.pdf"
        r2.bank_name = "State Bank of India"
        r2.account_no = "999888777666"
        r2.account_label = "SBI Current (..7666)"

        c1 = classify_transaction(r1, home_branch="SHILLONG")
        c2 = classify_transaction(r2, home_branch="SHILLONG")
        cs = build_cash_summary([c1, c2], "SHILLONG")

        self.assertEqual(cs["grand_total"], 350000.00)
        self.assertEqual(len(cs["branch_summary"]), 2)
        by_acct = {b["account_label"]: b for b in cs["branch_summary"]}
        self.assertEqual(by_acct["HDFC Savings (..2333)"]["source_files"], ["hdfc_24_25.pdf"])
        self.assertEqual(by_acct["HDFC Savings (..2333)"]["fys"], ["FY 2024-25"])
        self.assertEqual(by_acct["HDFC Savings (..2333)"]["total_deposit"], 100000.00)
        self.assertEqual(by_acct["SBI Current (..7666)"]["source_files"], ["sbi_24_25.pdf"])
        self.assertEqual(by_acct["SBI Current (..7666)"]["fys"], ["FY 2024-25"])
        self.assertEqual(by_acct["SBI Current (..7666)"]["total_deposit"], 250000.00)

    @unittest.skipUnless(
        (SIB_DIR / "SIB 22-23.pdf").exists() and (SIB_DIR / "SIB 23-24.pdf").exists(),
        "Requires local SIB sample PDFs outside repo",
    )
    def test_full_statements_sum_integrity_and_teilang_tally(self):
        all_cleaned = []
        for fn in ("SIB 22-23.pdf", "SIB 23-24.pdf"):
            parsed = parse_sib_pdf(SIB_DIR / fn)
            for raw in parsed.transactions:
                all_cleaned.append(classify_transaction(raw, home_branch="SHILLONG", account_holder="BRYAN KINGSLEY KHONGDEIT"))
        annotate_cts_pairs(all_cleaned)

        tot_d = sum((t.deposit for t in all_cleaned), Decimal("0.00"))
        tot_w = sum((t.withdrawal for t in all_cleaned), Decimal("0.00"))
        self.assertEqual(tot_d, Decimal("3985500.00") + Decimal("5768325.42"))
        self.assertEqual(tot_w, Decimal("3802287.34") + Decimal("5331936.69"))

        tallies = build_party_tallies(all_cleaned)
        teilang = next(p for p in tallies if p["party_name"] == "TEILANG PDE")
        self.assertEqual(teilang["total_deposits"], 3100000.00)
        self.assertEqual(teilang["total_withdrawals"], 4742500.00)
        self.assertEqual(teilang["net_difference"], -1642500.00)
        self.assertGreaterEqual(len(teilang["channel_breakdown"]), 3)


if __name__ == "__main__":
    unittest.main()
