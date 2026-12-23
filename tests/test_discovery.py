"""Offline tests for campaign_tool.discovery and the California agency seed.

No network. The seed is contributor knowledge with verified: false throughout;
these tests check structure and resolution, not that any contact is correct.
"""
import json
import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))
from campaign_tool import discovery, law  # noqa: E402
import build_agency_seed  # noqa: E402

SEED_PATH = REPO_ROOT / "data" / "agencies" / "us-ca.json"
AGENCY_ID = re.compile(r"^[a-z]{2}-[a-z0-9-]+$")


class SeedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.seed = discovery.load_seed("us-ca")

    def test_seed_validates_against_schema(self):
        schema = json.loads((REPO_ROOT / "schemas" / "agency-seed.schema.json").read_text())
        law.validate(self.seed, schema)
        self.assertEqual(self.seed["jurisdiction"], "us-ca")

    def test_seed_is_generated_from_the_script(self):
        build_agency_seed.check_tables()
        expected = build_agency_seed.render(build_agency_seed.build(build_agency_seed.load_overlay()))
        self.assertEqual(SEED_PATH.read_text(encoding="utf-8"), expected,
                         "run python3 tools/build_agency_seed.py")

    def test_all_58_counties_with_required_agencies(self):
        fips = sorted(c["county_fips"] for c in self.seed["counties"])
        self.assertEqual(fips, [f"06{n:03d}" for n in range(1, 116, 2)])
        for county in self.seed["counties"]:
            kinds = {a["kind"] for a in county["agencies"]}
            with self.subTest(county=county["name"]):
                self.assertTrue({"sheriff", "county_board", "district_attorney", "chp"} <= kinds)
                self.assertTrue(county["seat"])
                chp = [a for a in county["agencies"] if a["kind"] == "chp"]
                self.assertEqual(len(chp), 1)
                self.assertEqual(chp[0]["jurisdiction_name"], "California Highway Patrol")

    def test_fully_enumerated_counties_have_expected_city_counts(self):
        expected = {"San Luis Obispo": 7, "Santa Barbara": 8, "Monterey": 12, "Santa Cruz": 4,
                    "Ventura": 10, "Kern": 11, "Fresno": 15, "Sacramento": 7, "San Diego": 18,
                    "Alameda": 14, "Los Angeles": 88}
        cities = {c["name"]: {a["jurisdiction_name"] for a in c["agencies"] if a["kind"] == "city_council"} for c in self.seed["counties"]}
        self.assertEqual({name: len(cities[name]) for name in expected}, expected)

    def test_agency_ids_unique_and_well_formed(self):
        ids = [a["agency_id"] for c in self.seed["counties"] for a in c["agencies"]]
        self.assertEqual(len(ids), len(set(ids)))
        for agency_id in ids:
            self.assertRegex(agency_id, AGENCY_ID)
            self.assertTrue(agency_id.startswith("ca-"))

    def test_nothing_is_marked_verified_and_no_alpr_claims(self):
        for county in self.seed["counties"]:
            for agency in county["agencies"]:
                self.assertIs(agency["verified"], False, agency["agency_id"])
                self.assertIsNone(agency["flock_transparency_slug"])
                for source in agency["sources"]:
                    self.assertNotRegex(source["title"].lower(), r"\buses? alpr\b")

    def test_contract_cities_have_council_but_no_police_entry(self):
        by_name = {c["name"]: c for c in self.seed["counties"]}
        kinds = {a["jurisdiction_name"]: a["kind"] for a in by_name["Ventura"]["agencies"]
                 if a["kind"] == "police"}
        self.assertNotIn("City of Camarillo", kinds)
        self.assertIn("City of Oxnard", kinds)
        council = next(a for a in by_name["Ventura"]["agencies"]
                       if a["agency_id"] == "ca-camarillo-city-council")
        self.assertIn("contracts with county sheriff", council["sources"][0]["title"])


if __name__ == "__main__":
    unittest.main()
