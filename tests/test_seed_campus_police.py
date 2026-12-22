"""DF1822-16: UC/CSU campus police are seeded as kind campus_police and reach a kit only via --include.

Synthetic temporary campaigns only; no network; nothing is sent.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))
import build_agency_seed  # noqa: E402
from campaign_tool import discovery  # noqa: E402

BERKELEY = "University of California, Berkeley Police Department"
EAST_BAY = "California State University, East Bay University Police Department"


def campus(entries):
    return [a for a in entries if a["kind"] == "campus_police"]


class SeedTests(unittest.TestCase):
    def test_checks_green_and_33_unverified_campus_entries(self):
        for script in ("tools/build_agency_seed.py", "tools/sync_campaign_resources.py"):
            args = [sys.executable, "-B", script] + (["--check"] if "build" in script else [])
            result = subprocess.run(args, cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, script + result.stdout + result.stderr)
        for path in (REPO_ROOT / "data" / "agencies" / "us-ca.json",
                     REPO_ROOT / "campaign_tool" / "_resources" / "data" / "agencies" / "us-ca.json"):
            seed = json.loads(path.read_text(encoding="utf-8"))
            entries = [a for county in seed["counties"] for a in campus(county["agencies"])]
            self.assertEqual(len(entries), 33, path)
            self.assertEqual(len({a["agency_id"] for a in entries}), 33)
            for entry in entries:
                self.assertIs(entry["verified"], False)
                self.assertIsNone(entry["records_url"])
                self.assertIsNone(entry["records_email"])
                self.assertEqual(len(entry["sources"]), 1)
                self.assertIn("campus records office", entry["sources"][0]["title"])
        alameda = next(c for c in seed["counties"] if c["county_fips"] == "06001")
        kinds = [a["kind"] for a in alameda["agencies"]][:6]
        self.assertEqual(kinds, ["sheriff", "county_board", "district_attorney", "chp",
                                 "campus_police", "campus_police"])

    def test_check_tables_refuses_duplicate_campus_and_unknown_county(self):
        row = build_agency_seed.CAMPUSES[0]
        bad_tables = {"duplicate campus row": build_agency_seed.CAMPUSES + [row],
                      "06002 is not a county fips": [("06002",) + row[1:]]}
        for message, table in bad_tables.items():
            with self.subTest(message=message), mock.patch.object(build_agency_seed, "CAMPUSES", table):
                with self.assertRaisesRegex(ValueError, message):
                    build_agency_seed.check_tables()
        build_agency_seed.check_tables()


class DiscoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.seed = discovery.load_seed("us-ca")

    def names(self, query, include):
        location = discovery.locate(query, "CA", self.seed)
        return [a["name"] for a in discovery.agencies_for(location, self.seed, include)]

    def test_default_include_never_lists_campus_police(self):
        self.assertNotIn("campus_police", discovery.DEFAULT_INCLUDE)
        self.assertEqual(discovery.OPT_IN_KINDS, ("campus_police", "ccd_police", "school_police", "district_police", "fusion_center"))
        for query in ("Alameda County", "Berkeley", "Los Angeles County"):
            location = discovery.locate(query, "CA", self.seed)
            self.assertEqual(campus(discovery.agencies_for(location, self.seed)), [], query)

    def test_opt_in_county_city_and_county_without_campus(self):
        names = self.names("Alameda County", ("sheriff", "campus_police"))
        self.assertEqual(names, ["Alameda County Sheriff's Office", BERKELEY, EAST_BAY])
        city = discovery.agencies_for(discovery.locate("Berkeley", "CA", self.seed), self.seed,
                                      ("police", "city_council", "sheriff", "campus_police"))
        self.assertEqual([a["kind"] for a in city[:2]], ["police", "city_council"])
        self.assertTrue(all(a["jurisdiction_name"] == "City of Berkeley" for a in city[:2]))
        self.assertEqual([a["name"] for a in city[3:]], [BERKELEY, EAST_BAY])
        self.assertEqual(len(city), 5)
        self.assertEqual(self.names("Alpine County", ("campus_police",)), [])
        self.assertEqual(len(self.names("Los Angeles County", ("campus_police",))), 6)

    def test_unknown_kind_typo_names_allowed_kinds(self):
        location = discovery.locate("Alameda County", "CA", self.seed)
        for typo in ("campus", "Campus_Police", "campus-police"):
            with self.subTest(typo=typo), self.assertRaises(ValueError) as caught:
                discovery.agencies_for(location, self.seed, ("sheriff", typo))
            self.assertIn(f"Unknown agency kind(s) ['{typo}']", str(caught.exception))
            self.assertIn("'campus_police'", str(caught.exception))
            self.assertIn("'chp'", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
