"""Synthetic tests for the rescued records understanding package.

Every fixture below is invented for these tests: the agency, request numbers,
policy text and hashes do not describe any real record, person or source.
"""
import hashlib
from pathlib import Path
import unittest

from campaign_tool.records import grounded_evidence, retained_units
from campaign_tool.records.understanding import evidence

REPO = Path(__file__).resolve().parents[2]

PAGE_ONE = (
    "Public records request R-0001\n"
    "Agency: Example Agency\n"
    "Date: 2030-01-15\n"
    "Policy 100.1 requires retention of audit log entries for 30 days."
)
PAGE_TWO = '{"retention_days": 30, "system": "synthetic"}'


def digest(data):
    return hashlib.sha256(data).hexdigest()


ORIGINAL = digest(b"synthetic original document for understanding tests")


def native_receipt():
    return {
        "schema": "format-extraction-v1",
        "original_sha256": ORIGINAL,
        "original_changed": False,
        "status": "complete",
        "parser": "synthetic",
        "parser_version": "0",
        "route": {"format": "pdf"},
        "pages": [{"page_no": 1, "status": "ok"}, {"page_no": 2, "status": "ok"}],
        "units": [
            {"kind": "text", "locator": {"page": 1}, "text": PAGE_ONE, "data": {}},
            {"kind": "text", "locator": {"page": 2}, "text": PAGE_TWO, "data": {}},
        ],
    }


def make_bundle():
    raw = evidence.canonical(native_receipt())
    return evidence.normalize_receipt(native_receipt(), ORIGINAL, digest(raw))


class EvidenceTests(unittest.TestCase):
    def test_receipt_normalizes_to_pinned_bundle(self):
        bundle = make_bundle()
        self.assertEqual(len(bundle["units"]), 2)
        self.assertIs(evidence.validate_bundle(bundle), bundle)
        context = bundle["source_context"][ORIGINAL]
        self.assertFalse(context["review_acceptance"])
        self.assertFalse(context["semantic_acceptance"])

    def test_tampered_bundle_is_rejected(self):
        bundle = make_bundle()
        bundle["units"][0]["text"] = "altered"
        with self.assertRaisesRegex(ValueError, "bundle_snapshot_mismatch"):
            evidence.validate_bundle(bundle)

    def test_receipt_binding_mismatch_is_rejected(self):
        receipt = dict(native_receipt(), original_changed=True)
        with self.assertRaisesRegex(ValueError, "native_receipt_binding"):
            evidence.normalize_receipt(receipt, ORIGINAL, "c" * 64)

    def test_duplicate_json_keys_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate_json_key"):
            evidence.decode(b'{"a":1,"a":2}')

    def test_quote_citation_and_claim_round_trip(self):
        bundle = make_bundle()
        unit = next(u for u in bundle["units"] if u["locator"] == {"page": 1})
        cite = evidence.cite_text(unit, "audit log entries for 30 days")
        self.assertEqual(cite["quote"], "audit log entries for 30 days")
        checked = evidence.validate_citation(cite, bundle)
        self.assertEqual(checked["semantic_assessment"], "NOT_ASSESSED")
        self.assertFalse(checked["review_acceptance"])
        made = evidence.claim(bundle, "Retention is 30 days.", [cite])
        self.assertEqual(evidence.validate_claim(made, bundle)["semantic_assessment"], "NOT_ASSESSED")
        with self.assertRaisesRegex(ValueError, "quote_not_in_source"):
            evidence.cite_text(unit, "not present in the synthetic text")


class GroundedEvidenceTests(unittest.TestCase):
    def test_json_pointer_support_is_exact(self):
        bundle = make_bundle()
        unit = next(u for u in bundle["units"] if u["locator"] == {"page": 2})
        support = grounded_evidence.pointer_support(unit, "/retention_days")
        self.assertEqual(support["quote"], "30")
        self.assertEqual(grounded_evidence.validate_support(support, bundle)["structural_support"],
                         "verified_exact_retained_bytes")
        forged = dict(support, quote="31")
        with self.assertRaisesRegex(ValueError, "evidence_token_or_quote_mismatch"):
            grounded_evidence.validate_support(forged, bundle)


class RetainedUnitsTests(unittest.TestCase):
    def test_strict_json_and_path_guards(self):
        with self.assertRaises(retained_units.RetainedUnitError) as caught:
            retained_units._json('{"k":1,"k":2}')
        self.assertEqual(caught.exception.code, "duplicate_json_key")
        with self.assertRaises(retained_units.RetainedUnitError) as caught:
            retained_units._path("relative/path")
        self.assertEqual(caught.exception.code, "path_invalid")
        with self.assertRaises(retained_units.RetainedUnitError) as caught:
            retained_units._outside_git(str(REPO / "campaign_tool"))
        self.assertEqual(caught.exception.code, "path_inside_git")


if __name__ == "__main__":
    unittest.main()
