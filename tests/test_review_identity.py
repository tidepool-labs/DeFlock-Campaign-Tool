"""review_blockers compares identities after casefold + whitespace collapse and
blocks (never raises) on malformed JSON-shaped findings or receipts. Synthetic only."""
import hashlib
import unittest
from datetime import date

from campaign_tool import review

ROLE_BLOCKERS = {"missing_factual_review", "missing_legal_review", "missing_privacy_review",
                 "need_two_independent_reviewers"}


def finding():
    return {
        "id": "synthetic-finding", "author": "synthetic-author",
        "classification": "documented_fact", "summary": "A synthetic policy was produced.",
        "sources": [{"sha256": hashlib.sha256(b"Synthetic policy only.\n").hexdigest(),
                     "locator": "page:1"}],
        "limitations": ["Synthetic fixture; not a real finding."], "counterevidence": [],
    }


def receipt(item, role, reviewer, decision="approve"):
    return {"content_sha256": review.content_hash(item), "decision": decision,
            "reviewer": reviewer, "role": role, "rationale": "Synthetic structural check only.",
            "reviewed_at": "2026-01-01T00:00:00+00:00"}


def receipts(item, a="synthetic-reviewer-a", b="synthetic-reviewer-b", c="synthetic-reviewer-a"):
    return [receipt(item, "factual", a), receipt(item, "legal", b), receipt(item, "privacy", c)]


class IdentityTests(unittest.TestCase):
    def test_golden_unchanged(self):
        item = finding()
        self.assertEqual(review.review_blockers(item, receipts(item)), [])

    def test_author_look_alike_never_counts(self):
        item = finding()
        for alias in (" Synthetic-Author ", "SYNTHETIC-AUTHOR", "synthetic-author\t", "Synthetic-author"):
            with self.subTest(alias=alias):
                blockers = review.review_blockers(item, receipts(item, a=alias))
                self.assertIn("missing_factual_review", blockers)
                self.assertNotIn("missing_legal_review", blockers)

    def test_author_internal_whitespace_collapsed(self):
        item = {**finding(), "author": "Synthetic  Author"}
        blockers = review.review_blockers(item, receipts(item, b=" synthetic\tauthor "))
        self.assertIn("missing_legal_review", blockers)

    def test_same_reviewer_two_spellings_is_one_reviewer(self):
        item = finding()
        for b in ("Reviewer-A", " reviewer-a ", "REVIEWER-A"):
            with self.subTest(b=b):
                blockers = review.review_blockers(item, receipts(item, a="reviewer-a", b=b, c="reviewer-a"))
                self.assertEqual(blockers, ["need_two_independent_reviewers"])

    def test_bad_identities_never_count(self):
        item = finding()
        for bad in ("", "   ", None, 42, ["x"], {"name": "x"}, True):
            with self.subTest(bad=bad):
                blockers = review.review_blockers(item, receipts(item, b=bad))
                self.assertIn("missing_legal_review", blockers)
                self.assertIn("need_two_independent_reviewers", blockers)
                missing = receipts(item)
                del missing[1]["reviewer"]
                self.assertIn("missing_legal_review", review.review_blockers(item, missing))

    def test_non_string_author_never_matches_reviewer(self):
        for author in (None, 42, ["synthetic-reviewer-a"]):
            with self.subTest(author=author):
                item = {**finding(), "author": author}
                self.assertEqual(review.review_blockers(item, receipts(item)), [])

    def test_challenge_from_other_spelling_still_wins(self):
        item = finding()
        rows = receipts(item) + [receipt(item, "legal", "SYNTHETIC-REVIEWER-B", "reject")]
        self.assertEqual(review.review_blockers(item, rows), ["unresolved_challenge"])
        rows[-1]["decision"] = "changes_requested"
        self.assertEqual(review.review_blockers(item, rows), ["unresolved_challenge"])
        stale = receipts(item) + [dict(rows[-1], content_sha256="0" * 64)]
        self.assertEqual(review.review_blockers(item, stale), [])


class MalformedInputTests(unittest.TestCase):
    def test_receipts_not_a_list(self):
        item = finding()
        for bad in (None, "approve", {"reviewer": "x"}, 7):
            with self.subTest(bad=bad):
                self.assertEqual(set(review.review_blockers(item, bad)), ROLE_BLOCKERS | {"invalid_receipts"})

    def test_non_dict_receipts_blocked_others_evaluated(self):
        item = finding()
        blockers = review.review_blockers(item, ["approve", {}] + receipts(item))
        self.assertEqual(blockers, ["invalid_receipt"])
        blockers = review.review_blockers(item, [None, 3, ["x"], receipts(item)[0]])
        self.assertEqual(set(blockers), {"invalid_receipt", "missing_legal_review",
                                         "missing_privacy_review", "need_two_independent_reviewers"})

    def test_unhashable_receipt_fields_do_not_raise(self):
        item = finding()
        rows = receipts(item)
        rows[0]["role"] = ["factual"]
        rows[1]["decision"] = ["reject"]
        self.assertEqual(set(review.review_blockers(item, rows)),
                         {"missing_factual_review", "missing_legal_review",
                          "need_two_independent_reviewers"})

    def test_finding_not_a_dict(self):
        for bad in ([], None, "finding", 3, [finding()]):
            with self.subTest(bad=bad):
                self.assertEqual(review.review_blockers(bad, []), ["invalid_finding"])
                self.assertEqual(review.review_blockers(bad, None), ["invalid_finding"])

    def test_unhashable_finding(self):
        base = finding()
        good = receipts(base)
        for key, value in (("summary", float("nan")), ("limitations", [float("inf")]),
                           ("counterevidence", [float("-inf")]), ("extra", {1, 2}), ("extra", b"x")):
            with self.subTest(key=key, value=value):
                item = {**base, key: value}
                rows = good + [dict(good[0], decision="reject")]
                blockers = review.review_blockers(item, rows)
                self.assertIn("unhashable_finding", blockers)
                self.assertLessEqual(ROLE_BLOCKERS, set(blockers))
                self.assertNotIn("unresolved_challenge", blockers)

    def test_unhashable_classification_does_not_raise(self):
        for bad in (["documented_fact"], {"a": 1}, None, 5):
            with self.subTest(bad=bad):
                item = {**finding(), "classification": bad}
                self.assertEqual(review.review_blockers(item, receipts(item)), ["unknown_classification"])


class RetiredRoleGateTests(unittest.TestCase):
    """DF1109B-14: an approval in a retired role counts only when reviewed strictly before 00:00:00Z of that day."""

    def roster(self, retired=None):
        b = {"name": "synthetic-reviewer-b", "roles": ["legal"], "added_on": "2026-01-01"}
        return {"reviewers": [{"name": "synthetic-reviewer-a", "roles": ["factual", "privacy"],
                               "added_on": "2026-01-01"}, {**b, **({"retired_on": retired} if retired else {})}]}

    def blockers(self, reviewed_at, roster):
        item = finding()
        found = receipts(item)
        found[1]["reviewed_at"] = reviewed_at
        return review.review_blockers(item, found, None, roster)

    def test_retirement_midnight_boundary_offsets_and_bad_timestamps(self):
        roster = self.roster({"legal": "2026-03-04"})
        for counted in ("2026-03-03T23:59:59Z", "2026-03-03T23:59:59+00:00", "2026-03-04T01:59:59+02:00",
                        "2026-01-01T00:00:00+00:00"):
            with self.subTest(counted=counted):
                self.assertEqual(self.blockers(counted, roster), [])
        for refused in ("2026-03-04T00:00:00Z", "2026-03-03T19:00:00-05:00", "2026-03-04T02:00:00+02:00",
                        "2026-03-03T23:59:59", "2026-03-03", "not a time", 20260303, ["2026-03-03T00:00:00Z"],
                        "0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-23:59", "2026-03-03T00:00:00Z" + " " * 64):
            with self.subTest(refused=refused):
                self.assertEqual(self.blockers(refused, roster), ["missing_legal_review", "need_two_independent_reviewers"])
        legacy = self.roster()  # no cutoff: legacy timestamp admission, even for a naive time
        self.assertEqual(self.blockers("2026-03-03T23:59:59", legacy), [])
        self.assertEqual(self.blockers("2026-03-03T23:59:59", None), [])
        self.assertEqual(self.blockers("2026-03-03T23:59:59", {"reviewers": []}), [])

    def test_role_cutoff_changes_person_count_not_other_roles(self):
        item = finding()
        both = [receipt(item, "factual", "synthetic-reviewer-a"), receipt(item, "legal", " Synthetic-Reviewer-B "),
                receipt(item, "privacy", "synthetic-reviewer-b")]
        roster = {"reviewers": [{"name": "synthetic-reviewer-a", "roles": ["factual"], "added_on": "2025-01-01"},
                                {"name": "synthetic-reviewer-b", "roles": ["legal", "privacy"], "added_on": "2025-01-01",
                                 "retired_on": {"privacy": "2025-12-31"}}]}
        self.assertEqual(review.review_blockers(item, both, None, roster), ["missing_privacy_review"])
        roster["reviewers"][1]["retired_on"] = {"legal": "2025-12-31", "privacy": "2025-12-31"}
        self.assertEqual(review.review_blockers(item, both, None, roster),
                         ["missing_legal_review", "missing_privacy_review", "need_two_independent_reviewers"])
        roster["reviewers"][1]["retired_on"] = {"legal": "2026-01-02", "privacy": "2026-01-02"}
        self.assertEqual(review.review_blockers(item, both, None, roster), [])
        for role in ("factual", "privacy"):  # a retired role is checked against its own cutoff only
            self.assertTrue(review.role_active_on(roster["reviewers"][1], role, date(2026, 1, 2)) is (role == "factual"))


if __name__ == "__main__":
    unittest.main()
