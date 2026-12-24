"""FA53: a second save of saved mail needs a whole declaration of every item; it refuses and never repairs.

Synthetic-only. Until AGE-8420 this asked the importer for intake.sqlite; the declarations are the ledger's rows now.
"""
from contextlib import closing
import sqlite3
import unittest

from campaign_tool.records.intake import folder
from tests.records import test_mail_delta as fixtures

REFUSAL = "canonical_occurrence_conflict"


class ReplayPreservationTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.MailDeltaTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.shas = {"original": fixtures.sha(self.fx.eml), "attachment": fixtures.sha(self.fx.attachment)}
        self.assertFalse(self.fx._import())

    def change(self, count, *statement):
        with closing(sqlite3.connect(self.fx.step.database)) as con, con:
            guards = con.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='originals'").fetchall()
            for name, _ in guards:
                con.execute('DROP TRIGGER "%s"' % name)
            self.assertEqual(con.execute(*statement).rowcount, count)
            for _, sql in guards:
                con.execute(sql)

    def test_a1_first_save_declares_every_item_and_exact_replay_changes_nothing(self):
        declared = dict((digest, (path, size)) for digest, path, size in self.fx.rows("SELECT sha256,storage_path,bytes FROM originals"))
        self.assertEqual(set(declared), set(self.shas.values()))
        for digest, (path, size) in declared.items():
            self.assertEqual(path, str(self.fx.out / "blobs" / digest))
            self.assertEqual(folder.verify_blob(digest, self.fx.out)["bytes"], size)
        before = self.fx.state()
        self.assertTrue(self.fx._import())
        self.assertEqual(self.fx.state(), before)

    def missing(self, *names):
        """Every other condition of a replay holds: the files are whole."""
        self.change(len(names), "DELETE FROM occurrences WHERE original_sha256 IN (%s)" % ",".join("?" * len(names)), [self.shas[name] for name in names])
        for digest in self.shas.values():
            folder.verify_blob(digest, self.fx.out)
        self.fx.assert_refused(REFUSAL)

    def test_a2_missing_original_declaration_refused(self):
        self.missing("original")

    def test_a2_missing_attachment_declaration_refused(self):
        self.missing("attachment")

    def test_a2_missing_multiple_declarations_refused(self):
        self.missing("original", "attachment")

    def test_a2_missing_original_row_refused(self):
        self.change(1, "DELETE FROM originals WHERE sha256=?", (self.shas["attachment"],))
        self.fx.assert_refused(REFUSAL)

    def test_a2_wrong_size_declaration_refused(self):
        self.change(1, "UPDATE originals SET bytes=bytes+1 WHERE sha256=?", (self.shas["attachment"],))
        self.fx.assert_refused(REFUSAL)


if __name__ == "__main__":
    unittest.main()
