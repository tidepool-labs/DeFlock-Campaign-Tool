"""Synthetic proposal persistence checks; no extraction or independent review claims."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from campaign_tool.records import publish
from campaign_tool.records.ledger import store
from campaign_tool.records.run import Pipeline, root_lock, sha
from tests.records.preaccepted_publication import record_proposal


class ProposalProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="proposal-provenance-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.pipeline = Pipeline(self.base / "root")
        self.root = self.pipeline.root
        self.subject = sha(b"synthetic provenance fixture")
        self.proposal_id = "prop_" + self.subject[:16]
        self.public = self.root.sub("proposals/public") / (self.proposal_id + ".md")
        self.private = self.root.sub("proposals/private") / (self.proposal_id + ".manifest.json")
        with store.ledger(self.root.ledger) as con:
            con.execute("INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (self.subject, 28, "text/plain", "2000-01-01T00:00:00Z", "record", "in_scope",
                         "synthetic", "preserved", None, "{}"))
            con.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("fixture", "synthetic", "2000-01-01T00:00:00Z", None, "fixture", None,
                         None, None, "completed", "{}"))
            con.commit()
        self.content, self.states = self.revision(1)
        self.record(self.content, self.states)

    def revision(self, number, *, public_markdown="# Synthetic record\n"):
        states = {}
        with store.ledger(self.root.ledger) as con:
            for stage in store.STAGES:
                receipt = sha((stage + ":" + str(number)).encode())
                con.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (receipt, stage, self.subject, "fixture", "synthetic", "pass", "{}", "[]",
                             "Synthetic persistence fixture only", "fixture", "[]", "2000-01-01T00:00:00Z",
                             None, "synthetic"))
                if number == 1:
                    con.execute("INSERT INTO stage_state VALUES(?,?,?,?,?,?,?,?)",
                                (self.subject, stage, "done", receipt, "fixture", "2000-01-01T00:00:00Z",
                                 "fixture", None))
                elif stage != "preserve":
                    con.execute("UPDATE stage_state SET receipt_sha256=? WHERE original_sha256=? AND stage=?",
                                (receipt, self.subject, stage))
                states[stage] = {"status": "done", "receipt_sha256": receipt}
            con.commit()
        return public_markdown, states

    def record(self, content, states):
        with root_lock(self.root.path):
            return record_proposal(self.pipeline, self.subject, content, states)

    def proposal(self):
        with store.ledger(self.root.ledger, readonly=True) as con:
            return dict(con.execute("SELECT * FROM proposals WHERE id=?", (self.proposal_id,)).fetchone())

    def approve(self):
        return publish.approve(self.root.path, self.proposal_id, owner_id="synthetic-owner")

    def test_an_approval_holds_for_one_revision_only(self):
        self.assertFalse(self.approve()["reused"])
        self.assertTrue(self.approve()["reused"])
        for number, public in ((2, "# Synthetic record\n"), (3, "# Corrected synthetic record\n")):
            with self.subTest(revision=number):
                self.record(*self.revision(number, public_markdown=public))
                with self.assertRaisesRegex(publish.PublishError, "owner_approval_required"):
                    publish.publish(self.root.path, self.proposal_id, staging=self.base / "staging")
                self.assertFalse(self.approve()["reused"])

    def test_a_rejected_proposal_is_never_published(self):
        self.approve()
        publish.approve(self.root.path, self.proposal_id, owner_id="synthetic-owner", reject=True)
        self.assertEqual(self.proposal()["owner_approval"], "rejected")
        with self.assertRaisesRegex(publish.PublishError, "owner_approval_required"):
            publish.publish(self.root.path, self.proposal_id, staging=self.base / "staging")

    def test_saved_revisions_are_immutable(self):
        self.record(*self.revision(2))
        with store.ledger(self.root.ledger) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM proposal_revisions").fetchone()[0], 2)
            con.execute("PRAGMA recursive_triggers=OFF")
            for sql in ("UPDATE proposal_revisions SET manifest_content=x'00'", "DELETE FROM proposal_revisions",
                        "INSERT OR REPLACE INTO proposal_revisions SELECT * FROM proposal_revisions"):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "proposal revision is immutable"):
                    con.execute(sql)

    def test_unchanged_text_republication_has_new_provenance_authority(self):
        self.approve()
        staging = self.base / "staging"
        first = publish.publish(self.root.path, self.proposal_id, staging=staging)
        content, states = self.revision(2)
        self.record(content, states)
        self.assertFalse(self.approve()["reused"])
        second = publish.publish(self.root.path, self.proposal_id, staging=staging)
        self.assertEqual(first["content_sha256"], second["content_sha256"])
        self.assertNotEqual(first["publication_id"], second["publication_id"])
        self.assertNotEqual(first["version"], second["version"])
        self.assertFalse(second["reused"])
        self.assertEqual((second["action"], second["previous_version"]), ("correct", first["version"]))
        manifest = json.loads((staging / "releases" / second["version"] / "manifest.json").read_bytes())
        self.assertEqual(manifest["authority"], {
            "approved_content_sha256": sha(content.encode()),
            "manifest_sha256": sha(self.private.read_bytes()),
            "privacy_receipt_sha256": states["privacy"]["receipt_sha256"],
            "independent_receipt_sha256": states["review"]["receipt_sha256"],
        })
        replay = publish.publish(self.root.path, self.proposal_id, staging=staging)
        self.assertTrue(replay["reused"])
        self.assertEqual(replay["version"], second["version"])


if __name__ == "__main__":
    unittest.main()
