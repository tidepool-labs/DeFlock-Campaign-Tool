"""DF1822-16: UC/CSU campus police are seeded as kind campus_police, unverified. No network.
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


class SeedTests(unittest.TestCase):
    def test_checks_green_and_33_unverified_campus_entries(self):
        for script in ("tools/build_agency_seed.py", "tools/sync_campaign_resources.py"):
            args = [sys.executable, "-B", script] + (["--check"] if "build" in script else [])
            result = subprocess.run(args, cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, script + result.stdout + result.stderr)
        for path in (REPO_ROOT / "data" / "agencies" / "us-ca.json",
                     REPO_ROOT / "campaign_tool" / "_resources" / "data" / "agencies" / "us-ca.json"):
            seed = json.loads(path.read_text(encoding="utf-8"))
            entries = [a for county in seed["counties"] for a in county["agencies"] if a["kind"] == "campus_police"]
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


if __name__ == "__main__":
    unittest.main()
