"""The daily rating, on wording taken from real GeM bids (audit of 22 Dec 2026)."""
import unittest
from datetime import date

import offline  # noqa: F401 - first

from gembot import cards, parse_static, rules

FIRM = {"id": "A", "name": "AK Enterprises", "mse": True, "dpiit_startup": False, "role_for_goods": "reseller", "no_upfront_money": True,
        "udyam_activity": "manufacturing", "udyam_nic_editable": True, "nic_codes": [], "past_govt_orders": [], "avg_turnover_3y_inr": 3_000_000,
        "oem_authorisations": [], "licences": [], "fits": ["goods_supply", "installation", "services"], "gem_profile_complete": False}


def bid(*lines, title="Custom Bid for Services - Annual upkeep"):
    page = f"Bid Number: GEM/2026/B/8000001 Dated: 01-12-2026 Bid End Date/Time 30-12-2026 15:00:00 / Item Category {title} / " + " / ".join(lines)
    facts = parse_static.parse([page, "Terms and conditions of the contract. " * 20])
    return facts, rules.rate(facts, {"source": "gem", "category": "", "title": title, "doc_url": "", "listing_end_date": None}, FIRM, date(2026, 12, 1))


class Relaxation(unittest.TestCase):
    def test_every_wording_gem_uses(self):
        for text, exp, turnover in (
                ("MSE Relaxation for Years of Experience and Turnover No", "No", "No"),
                ("MSE Relaxation for Years Of Experience and Turnover Yes | Complete", "Complete", "Complete"),
                ("MSE Relaxation for Years Of Experience and Turnover Yes | Partial", "Partial", "Partial"),
                ("MSE Relaxation for Years Of Experience Yes | Complete / MSE Relaxation for Turnover Yes | Partial", "Complete", "Partial"),
                ("MSE Relaxation for Turnover Yes | Complete", None, "Complete")):
            f = parse_static._relaxations([text])
            self.assertEqual((f.get("mse_relax_experience", {}).get("value"), f.get("mse_relax_turnover", {}).get("value")), (exp, turnover), text)
        self.assertEqual(parse_static._relaxations(["MSE Relaxation for Turnover Yes | Complete"])["mse_relax"]["value"],
                         "experience not stated, turnover Complete")
        self.assertEqual(cards.yn("experience Complete, turnover Partial"), "🟡 experience Complete, turnover Partial")

    def test_experience_relaxed_for_an_mse_is_no_blocker(self):
        demand = "Years of Past Experience Required for same/similar service 3 Year (s)"
        self.assertEqual(bid(demand, "MSE Relaxation for Years of Experience and Turnover No")[1]["rating"], "RED")
        self.assertNotEqual(bid(demand, "MSE Relaxation for Years Of Experience Yes | Complete")[1]["rating"], "RED")
        partly = bid(demand, "MSE Relaxation for Years Of Experience Yes | Partial")[1]
        self.assertEqual((partly["rating"], partly["actions"][0][:41]), ("AMBER", "Past experience only partly relaxed for M"))
        startup_only = bid(demand, "MSE Relaxation for Years of Experience and Turnover No", "Startup Relaxation for Years Of Experience Yes | Complete")
        self.assertEqual(startup_only[1]["rating"], "RED")  # the firm is no startup

    def test_turnover_partly_relaxed_is_a_check_not_a_blocker(self):
        demand = "Minimum Average Annual Turnover of the bidder (For the last 3 Financial Years) 48.06 Lakh (s)"
        self.assertIn("no MSE relaxation", bid(demand, "MSE Relaxation for Turnover No")[1]["blockers"][0])
        self.assertIn("partly relaxed", bid(demand, "MSE Relaxation for Turnover Yes | Partial")[1]["actions"][0])
        self.assertEqual(bid(demand, "MSE Relaxation for Turnover Yes | Complete")[1]["blockers"], [])
        self.assertEqual(bid("Minimum Average Annual Turnover of the bidder (For the last 3 Financial Years) 107.72 Lakh (s)",
                             "MSE Relaxation for Years Of Experience Yes | Complete")[1]["rating"], "RED")  # turnover itself not relaxed


class Signals(unittest.TestCase):
    def has(self, key, text):
        return bool(parse_static._common([text]).get(key))

    def test_works_means_building_work(self):
        for text in ("Material of Conductor Aluminium Construction of the conductor Stranded and shaped",
                     "MSME Meerut used in the construction of the suitcase with trolley cases",
                     "ALL CIVIL WORKS TO BE ANY FOR INSTALLATION OF AIR CONDITIONER", "Including Civil work at site Onsite warranty",
                     "constructions, maintenance, replacements, add-ons, renovation or remodeling of all existing infrastructure",
                     "Construction Of Shade For 125 KVA 3 phase D.G. Set"):
            self.assertFalse(self.has("works_signals", text), text)
        for text in ("LumpSum Based - Construction of 3Nos of Sheds at Golf Ground Park", "the bidder's bidding capacity shall be",
                     "Construction of boundary wall at the campus", "renovation of the office building"):
            self.assertTrue(self.has("works_signals", text), text)

    def test_licence_means_a_licensed_trade(self):
        for text in ("cancel/reject or scrap the tender without assigning any reason", "All debris, scrap materials, waste",
                     "Fast aid Kit containing emergency medicines and bandages", "Consultancy cost of medicines and treatment charges",
                     "insurance from an insurance company approved by IRDAI", "daily engagement including supply of diesel by the contractor"):
            self.assertFalse(self.has("licence_signals", text), text)
        for text in ("self-declaration of valid Drug License, product certification", "Sale of ferrous scrap lying at the depot",
                     "Ayurvedic Classical Medicines - Arishta", "Insurance companies regulated by IRDA for Group Term Insurance",
                     "Supply of HSD to the plant"):
            self.assertTrue(self.has("licence_signals", text), text)

    def test_make_and_model_is_no_brand(self):
        facts, _ = bid("the bidder shall clearly indicate the offered Make and Model against each item")
        self.assertNotIn("make", facts)
        facts, _ = bid("Class 2 Local Supplier respectively) Make yonex Model as-02 /Technical Specifications")
        self.assertEqual(facts["make"]["value"], "yonex")


class Tenders(unittest.TestCase):
    def test_a_single_tender_names_the_whole_firm(self):
        facts, a = bid("Single Tender Applicable Yes Reason The sources of supply are definite. List of Seller Organization for participation "
                       "M/S SHIVAM ENTERPRISES & ENGINEERING WORK 1. Purchase preference")
        self.assertEqual(a["blockers"], ["Single tender: only M/S SHIVAM ENTERPRISES & ENGINEERING WORK may bid"])

    def test_a_single_tender_naming_a_firm_like_ours_is_a_check(self):
        _, a = bid("Single Tender Applicable Yes Reason x. List of Seller Organization for participation M/S A. K. ENTERPRISES 1. Preference")
        self.assertEqual((a["rating"], a["actions"][0]), ("AMBER", "Single tender for M/S A. K. ENTERPRISES: check that this is your firm"))

    def test_green_exists_and_the_gem_profile_is_said_once(self):
        _, a = bid("Document required from seller PAN", "MSE Relaxation for Years Of Experience and Turnover Yes | Complete",
                   "Buyer Specification Document Download", "EMD Amount 0", title="Office Chair")
        self.assertEqual((a["rating"], a["actions"]), ("GREEN", []))
        self.assertIn("Specs are in a separate buyer document - open it on GeM before quoting", a["reasons"])
        self.assertEqual(rules.firm_todo([FIRM, dict(FIRM, id="B")]), ["AK Enterprises: finish the GeM profile (Beneficial Ownership) once - GeM bids need it"])
        self.assertIn("📌 AK Enterprises", cards.header([], date(2026, 12, 22), [], 3, todo=rules.firm_todo([FIRM])))


if __name__ == "__main__":
    unittest.main()
