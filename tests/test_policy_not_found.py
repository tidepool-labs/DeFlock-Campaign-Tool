"""DF1125-02 slice 1: ``content agency-profile policy-not-found`` records that an organizer looked for a posted ALPR
usage policy and did not find one (``profile.policy_search``); the build validates it by field, never beside
``profile.alpr_policy``, and ``agencies.html`` / the agency page show one fixed sentence and a linked "not found" glance
cell. Slice 2: ``data/agencies.json`` carries it, ``doctor --stale-days`` / ``agency-profile list`` / ``recheck`` treat
it like the other dated records and ``content link-check`` cites ``searched_url``. Synthetic agencies in temporary
storage only; nothing is fetched.

Run from the repository root: python3 -B -m unittest tests.test_policy_not_found -v
"""
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from campaign_tool.content import ContentError, load_agencies  # noqa: E402

TODAY = date.today()
A, B = "ca-alpha-pd", "ca-beta-so"
POLICY = "https://example.invalid/alpha/policy-a.pdf"
SEARCHED = "https://example.invalid/beta/policies"
POLICY_IDS = ("authorized_purposes", "authorized_users_training", "security_monitoring", "sharing_restrictions",
              "custodian_title", "accuracy_correction", "retention_destruction")


def ago(days):
    return (TODAY - timedelta(days=days)).isoformat()


def agencies():
    """Alpha has a posted policy and a reading of it; beta has no policy record yet."""
    alpha = {"agency_id": A, "name": "Alpha Police Department (fictional)", "kind": "police", "profile": {
        "status": "Records requested",
        "alpr_policy": {"url": POLICY, "source_url": "https://example.invalid/alpha", "checked_on": ago(40)},
        "policy_check": {"checked_on": ago(30), "policy_url": POLICY,
                         "elements": {key: {"status": "unclear"} for key in POLICY_IDS}}}}
    beta = {"agency_id": B, "name": "Beta Sheriff (fictional)", "kind": "sheriff", "profile": {"status": "Listed"}}
    return [alpha, beta]


class LoaderTests(unittest.TestCase):
    def load(self, search, policy=False):
        document = agencies()
        profile = document[1]["profile"] if not policy else document[0]["profile"]
        profile["policy_search"] = search
        return load_agencies(document, "content/agencies.json", TODAY)

    def refused(self, search, needle, policy=False):
        with self.assertRaises(ContentError) as caught:
            self.load(search, policy)
        self.assertIn(needle, str(caught.exception))

    def test_valid_and_by_field_refusals(self):
        good = {"status": "not_found", "searched_url": SEARCHED, "checked_on": ago(3)}
        loaded = {a["agency_id"]: a for a in self.load(dict(good))}
        self.assertEqual(loaded[B]["policy_search"], good)
        self.assertIsNone(loaded[A]["policy_search"])
        self.refused(dict(good), "profile.policy_search: must not be recorded together with profile.alpr_policy",
                     policy=True)
        self.refused(dict(good, status="missing"), "profile.policy_search.status")
        self.refused(dict(good, extra=1), "unknown field(s) ['extra']")
        self.refused({"status": "not_found", "checked_on": ago(3)}, "needs status, searched_url and checked_on")
        self.refused(dict(good, searched_url="ftp://example.invalid/x"), "profile.policy_search.searched_url")
        self.refused(dict(good, checked_on=(TODAY + timedelta(days=1)).isoformat()), "profile.policy_search.checked_on")
        self.refused(dict(good, checked_on="2026-02-30"), "profile.policy_search.checked_on")
        self.refused("not_found", "profile.policy_search: expected an object")


if __name__ == "__main__":
    unittest.main()
