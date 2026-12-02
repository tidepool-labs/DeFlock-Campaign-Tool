"""S7a: the same current line can be visible to the console without tying a request."""
import json
from pathlib import Path
import tempfile
import unittest

from campaign_tool.records import console_export, run_stages
from campaign_tool.records.outcomes import received_items, unmatched
from tests.records import test_outcome_received_items as fixtures

SHA, OTHER = "a" * 64, "b" * 64
MODEL = "model:example/fixture-job"


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)

    def test_export_keeps_actor_and_time_of_the_winning_line(self):
        # A stale or dropped actor mislabels a manual replacement as automatic.
        unmatched.append_link(self.project, SHA, "alpha", "req-a", MODEL)
        before = console_export._message_links(self.project)[SHA]
        self.assertEqual(before["actor"], MODEL)
        self.assertRegex(before["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertTrue(unmatched.is_model_line(before))
        unmatched.append_link(self.project, SHA, "alpha", "req-b", "operator", supersedes=before["line_sha256"])
        after = console_export._message_links(self.project)[SHA]
        self.assertEqual(after["actor"], "operator")
        self.assertFalse(unmatched.is_model_line(after))
        self.assertNotEqual(after["line_sha256"], before["line_sha256"])

    def test_none_is_exported_but_not_a_request_tie(self):
        # A sentinel must not be looked up as a request ID, but still has a fingerprint.
        unmatched.append_link(self.project, SHA, "alpha", "not_a_response", MODEL)
        unmatched.append_link(self.project, OTHER, "alpha", "req-b", "operator")
        link = console_export._message_links(self.project)[SHA]
        self.assertEqual(link["request_id"], "not_a_response")
        self.assertEqual(len(link["line_sha256"]), 64)
        self.assertTrue(unmatched.is_model_line(link))
        self.assertFalse(unmatched.is_tie(link))
        self.assertEqual(unmatched.read_links(self.project), ({OTHER: ("alpha", "req-b")}, 0))

    def test_undo_shadows_an_older_tie_without_losing_its_new_fingerprint(self):
        # Filtering before picking the winner would resurrect the undone tie.
        unmatched.append_link(self.project, SHA, "alpha", "req-a", MODEL)
        before = unmatched.link_fingerprints(self.project)[SHA]["line_sha256"]
        unmatched.append_link(self.project, SHA, "unmatched", "unmatched", "undo:console", supersedes=before)
        self.assertEqual(unmatched.read_links(self.project), ({}, 0))
        after = unmatched.link_fingerprints(self.project)[SHA]
        self.assertEqual(after["request_id"], "unmatched")
        self.assertFalse(unmatched.is_model_line(after))
        self.assertNotEqual(after["line_sha256"], before)

    def test_nonstring_metadata_is_none_not_a_dropped_tie(self):
        # Legacy/malformed display metadata must not hide an otherwise valid tie.
        row = {"schema": unmatched.LINK_SCHEMA, "message_sha256": SHA, "agency_id": "alpha",
               "request_id": "req-a", "actor": [MODEL], "at": 42}
        (self.project / unmatched.LINKS_NAME).write_text(json.dumps(row) + "\n")
        result = unmatched.link_fingerprints(self.project)[SHA]
        self.assertIsNone(result["actor"])
        self.assertIsNone(result["at"])
        self.assertEqual(unmatched.read_links(self.project), ({SHA: ("alpha", "req-a")}, 0))


class ReceivedProjectionTests(unittest.TestCase):
    setUp = fixtures.ReceivedItemsTests.setUp
    private, document, enroll, tree = (fixtures.ReceivedItemsTests.private, fixtures.ReceivedItemsTests.document,
                                       fixtures.ReceivedItemsTests.enroll, fixtures.ReceivedItemsTests.tree)

    def test_collect_does_not_report_missing_request_for_none(self):
        # Exercise the reader/collector boundary rather than assuming that a filtered map fixes the symptom.
        sha, _ = self.document(["Synthetic correspondence."], "other")
        unmatched.append_link(self.project, sha, "other", "not_a_response", MODEL)
        links, _ = unmatched.read_links(self.project)
        with run_stages.snapshot_ro(self.database) as con:
            report = received_items.collect(con, self.processing, None, run_id="test-run", links=links)
        item = next(item for item in report["items"] if item["original_sha256"] == sha)
        self.assertIsNone(item["request_id"])
        self.assertNotIn("message_link_request_missing", report["diagnostics"])
