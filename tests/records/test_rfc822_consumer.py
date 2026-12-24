"""Mail in mail, from the export to the ledger: parents, exact bytes, refusals and a second save. Synthetic only."""
import contextlib
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from campaign_tool.records.intake import folder, mail_delta, eml_export, imap_intake
from campaign_tool.records.intake import rfc822_adapter as adapter
from campaign_tool.records.ledger import store
from campaign_tool.records.original_store import code_fingerprint, load_item
from tests.records.mail_fixture import open_store
from tests.records.test_rfc822_integration import eml, rfc, multi


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class RFC822ConsumerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / 'mail'
        self.root.mkdir(mode=0o700)
        self.step = open_store(self.root, self.base / 'records')
        self.out = self.step.output

    def exported(self, raw=None, uid=5):
        raw = self.nested() if raw is None else raw
        return eml_export.export_message(raw,mail_root=self.root,account='synthetic',
                                         mailbox='INBOX',uidvalidity=1,uid=uid)

    def nested(self):
        leaf=multi([eml(),b'Content-Type: application/pdf\r\nContent-Disposition: attachment; filename=synthetic.pdf\r\n\r\n%PDF-1.4\r\nsynthetic'],boundary=b'leaf')
        return multi([eml(),rfc(b'Subject: synthetic middle\r\n'+multi([eml(),rfc(b'Subject: synthetic leaf\r\n'+leaf)],boundary=b'middle'),named=True)])

    def import_file(self,path):
        """Save the message of this receipt; True if it was saved before."""
        return self.step.save(load_item(path))

    def rows(self,sql,*values):
        with store.ledger(self.step.database,readonly=True) as con:
            return [tuple(row) for row in con.execute(sql,values)]

    def parents(self):
        """(original, original of the parent) of every occurrence."""
        return self.rows('SELECT o.original_sha256,p.original_sha256 FROM occurrences o '
                         'LEFT JOIN occurrences p ON p.id=o.parent_occurrence_id')

    def pristine(self):
        for table in ('originals','occurrences','mail_messages'):
            self.assertEqual(self.rows('SELECT count(*) FROM '+table),[(0,)])
        self.assertEqual(list((self.out/'blobs').iterdir()),[])

    def test_scalar_line_endings_keep_legacy_export_import_and_replay_identity(self):
        for uid, eol in enumerate((b"\r\n", b"\n"), 10):
            with self.subTest(eol=eol):
                payload = eol.join((b"line one", b"line two", b""))
                attachment = eol.join((b"Content-Type: text/plain",
                    b"Content-Disposition: attachment; filename=synthetic.txt",
                    b"Content-Transfer-Encoding: 7bit", b"", payload))
                raw = multi([eml(eol=eol), attachment], eol=eol)
                path = self.exported(raw, uid=uid)
                receipt = json.loads(path.read_text())
                self.assertNotIn("schema", receipt)
                self.assertNotIn("scalar_payload_policy", receipt)
                item, = receipt["attachments"]
                expected = payload.replace(b"\r\n", b"\n")
                self.assertEqual((self.root / item["path"]).read_bytes(), expected)
                self.assertEqual(item["sha256"], digest(expected))
                self.import_file(path)
                self.assertEqual((self.out / "blobs" / digest(expected)).read_bytes(), expected)
                self.assertTrue(self.import_file(path))
                second = self.exported(raw, uid=uid + 100)
                self.import_file(second)
                self.assertEqual(json.loads(second.read_text())["attachments"], receipt["attachments"])

    def test_legacy_original_later_forwarded_preserves_both_scalar_derivations(self):
        payload = b"line one\r\nline two\r\n"
        attachment = (b"Content-Type: text/plain\r\n"
            b"Content-Disposition: attachment; filename=synthetic.txt\r\n"
            b"Content-Transfer-Encoding: 7bit\r\n\r\n" + payload)
        original = b"Subject: synthetic prior original\r\n" + multi([eml(), attachment], boundary=b"prior")
        self.import_file(self.exported(original, uid=1))
        decoded = digest(payload.replace(b"\r\n", b"\n"))
        self.assertIn((decoded, digest(original)), self.parents())
        forwarded = self.exported(multi([eml(), rfc(original)]), uid=2)
        self.import_file(forwarded)
        self.assertEqual({child for child, parent in self.parents() if parent == digest(original)}, {digest(payload), decoded})
        self.assertTrue(self.import_file(forwarded))
        self.assertEqual((self.out / "blobs" / digest(payload)).read_bytes(), payload)

    def test_folder_inventory_keeps_an_exact_wire_edge_that_it_cannot_see(self):
        """The mail importer of older engines left both kinds of edge in intake.sqlite; the folder command still reads them."""
        parent = digest(b"parent")
        edges = (("a", {"mime": "1.2"}), ("b", {"mime": "1.2", "wire_schema": adapter.SCHEMA}),
                 ("c", {"mime": "1.2", "part": "mime:1.2", "wire_schema": "mail-wire-receipt-v2"}))
        with contextlib.closing(sqlite3.connect(self.out / "intake.sqlite")) as db:
            db.row_factory = sqlite3.Row
            db.executemany("INSERT INTO docs(sha,bytes,format,first_seen) VALUES(?,1,'txt','now')", [(parent,), *((sha,) for sha, _ in edges)])
            db.executemany("INSERT INTO edges VALUES(?,?,?,'synthetic.txt')", [(parent, folder.js(locator), sha) for sha, locator in edges])

            def left(children, excluded):
                folder.reconcile_edges(db, parent, {"children_inventory_complete": True, "children": children},
                                       {"excluded_path_fragments": excluded}, "synthetic")
                return ([row[0] for row in db.execute("SELECT child FROM edges ORDER BY child")],
                        db.execute("SELECT count(*) FROM edge_history").fetchone()[0])
            self.assertEqual(left([{"locator": {"mime": "1.2"}, "sha": "a", "name": "synthetic.txt"}], []), (["a", "b", "c"], 0))
            self.assertEqual(left([], []), (["b", "c"], 1))
            # Explicit exclusions still retire both kinds while preserving edge history.
            self.assertEqual(left([], ["synthetic.txt"]), ([], 3))

    def test_nested_exact_bytes_immediate_parents_formats_and_replay(self):
        path=self.exported();receipt=json.loads(path.read_text())
        self.assertEqual(receipt['schema'],adapter.SCHEMA)
        plan=mail_delta.wire_intake_plan(self.nested())
        self.assertFalse(self.import_file(path))
        self.assertCountEqual(self.parents(),[(digest(self.nested()),None),*((capture.sha256,capture.parent_sha256) for capture in plan.captures)])
        for capture in plan.captures:
            self.assertEqual((self.out/'blobs'/capture.sha256).read_bytes(),capture.payload)
            if capture.kind=='eml':
                self.assertEqual(self.rows('SELECT mime_detected FROM originals WHERE sha256=?',capture.sha256),[('message/rfc822',)])
        self.assertTrue(self.import_file(path))
        forms=eml_export.attachment_forms(path)
        for capture in plan.captures:
            if capture.kind=='eml':self.assertEqual(forms[capture.sha256],'eml')

    def test_same_bytes_distinct_occurrences_and_receipt_order(self):
        raw=multi([eml(),rfc(eml()),rfc(eml())])
        path=self.exported(raw);receipt=json.loads(path.read_text())
        receipt['attachments'].reverse();path.write_text(json.dumps(receipt))
        self.assertFalse(self.import_file(path))
        self.assertEqual(len(self.parents()),3)
        self.assertFalse(self.import_file(self.exported(raw,uid=6)))
        self.assertEqual(len(self.parents()),6)
        self.assertEqual(self.rows('SELECT count(*) FROM originals'),[(2,)])

    def test_parent_membership_budget_and_kind_tampering_reject_before_transaction(self):
        path=self.exported();original=json.loads(path.read_text())
        for mutate in [lambda r:r['attachments'][0].update(parent_sha256='0'*64),
                       lambda r:r['attachments'].pop(),
                       lambda r:r['budget'].update(total_bytes=1),
                       lambda r:r['attachments'][0].update(kind='mime')]:
            receipt=json.loads(json.dumps(original));mutate(receipt);path.write_text(json.dumps(receipt))
            with self.assertRaises((mail_delta.Rejected,adapter.RFC822AdapterError)):
                self.import_file(path)
            self.pristine()

    def test_changed_capture_rejects_and_rolls_back_staging(self):
        path=self.exported();receipt=json.loads(path.read_text())
        capture=self.root/receipt['attachments'][0]['path'];capture.write_bytes(capture.read_bytes()[:-1]+b'!')
        with self.assertRaisesRegex(mail_delta.Rejected,'^source_hash_mismatch$'):self.import_file(path)
        self.pristine()

    def test_sealing_failure_removes_only_new_blobs_and_keeps_baseline(self):
        path=self.exported();seal=mail_delta.seal_tracked;calls=0
        def fail_after_one(*args):
            nonlocal calls
            calls+=1
            if calls==2:raise OSError('synthetic disk failure')
            return seal(*args)
        with patch.object(mail_delta,'seal_tracked',side_effect=fail_after_one):
            with self.assertRaises(mail_delta.Rejected):self.import_file(path)
        self.pristine()
        self.assertFalse(self.import_file(path))
        self.assertEqual(len(self.parents()),4)

    def test_nested_body_ambiguity_is_not_laundered_and_export_has_no_partial_receipt(self):
        raw=multi([eml(),rfc(b'Subject: synthetic inner\r\n'+multi([eml(),eml(b'unmarked record')],boundary=b'inner'))])
        with self.assertRaises(mail_delta.Rejected) as caught:self.exported(raw)
        self.assertEqual(caught.exception.args,('ambiguous_inline_body_part',))
        self.assertEqual(list(self.root.rglob('*')),[])

    def test_global_capture_budget_is_enforced_before_files_are_written(self):
        from campaign_tool.records.intake.rfc822_inventory import RFC822InventoryError
        raw=multi([eml()]+[rfc(eml()) for _ in range(101)])
        with self.assertRaises(RFC822InventoryError) as caught:self.exported(raw)
        self.assertEqual(caught.exception.args,('rfc822_capture_limit',))
        self.assertEqual(list(self.root.rglob('*')),[])

    def test_typed_inventory_codes_are_safe_for_imap_checkpoint_errors(self):
        self.assertEqual(imap_intake._failure_code(adapter.RFC822AdapterError('rfc822_missing_receipt')),'rfc822_missing_receipt')
        self.assertEqual(imap_intake._failure_code(ValueError('rfc822_missing_receipt')),'fetch_or_preserve_failed')

class RFC822CanonicalTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory(prefix='records-rfc822-')
        self.addCleanup(temporary.cleanup)
        self.base=Path(temporary.name)
        self.inbox=self.base/'inbox'
        self.inbox.mkdir(mode=0o700)

    def save(self):
        from campaign_tool.records.run import Pipeline
        self.pipeline=Pipeline(self.base/'root',account='synthetic-account')
        return self.pipeline.ingest_inbox(self.inbox)

    def test_saved_message_keeps_all_nested_parents_and_a_second_round_adds_nothing(self):
        raw=RFC822ConsumerTests().nested()
        (self.inbox/'nested.eml').write_bytes(raw)
        report=self.save()
        self.assertEqual((len(report['preserved']),report['failures']),(1,[]))
        rows=self.pipeline._query('SELECT id,original_sha256,parent_occurrence_id FROM occurrences')
        self.assertEqual(len(rows),4)
        parents={row['id']:row['original_sha256'] for row in rows}
        plan=mail_delta.wire_intake_plan(raw)
        for capture in plan.captures:
            matching=[r for r in rows if r['original_sha256']==capture.sha256]
            self.assertTrue(any(parents.get(r['parent_occurrence_id'])==capture.parent_sha256 for r in matching))
        self.assertEqual(len(self.pipeline._query("SELECT * FROM stage_state WHERE stage='preserve' AND status='done'")),4)
        again=self.save()
        self.assertEqual((again['preserved'],len(again['replayed'])),([],1))
        self.assertEqual(self.pipeline._query('SELECT id,original_sha256,parent_occurrence_id FROM occurrences'),rows)

    def test_wire_failure_does_not_stop_the_next_message(self):
        invalid=multi([eml(),b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n\r\nU3ludGhldGlj'])
        (self.inbox/'1-invalid.eml').write_bytes(invalid)
        (self.inbox/'2-nested.eml').write_bytes(RFC822ConsumerTests().nested())
        report=self.save()
        self.assertEqual([entry['file'] for entry in report['preserved']],['2-nested.eml'])
        self.assertEqual([(entry['file'],entry['error']) for entry in report['failures']],[('1-invalid.eml','RFC822InventoryError')])


class CodeFingerprintTests(unittest.TestCase):
    def test_fingerprint_changes_with_each_module_that_decides_what_is_saved(self):
        """A run row names the code that saved its mail."""
        from campaign_tool.records import original_store
        from campaign_tool.records.intake import mail_wire,native_msg,native_receipt,rfc822_inventory,wire_rfc822
        baseline=code_fingerprint('synthetic')
        self.assertEqual((baseline['image_digest'],baseline['image_verification']),('synthetic','caller_declared_not_host_verified'))
        with tempfile.TemporaryDirectory() as temporary:
            for module in (original_store,mail_delta,folder,adapter,rfc822_inventory,wire_rfc822,mail_wire,native_msg,native_receipt):
                with self.subTest(module.__name__):
                    path=Path(temporary)/Path(module.__file__).name
                    path.write_bytes(Path(module.__file__).read_bytes()+b'\n# synthetic source change\n')
                    with patch.object(module,'__file__',str(path)):
                        self.assertNotEqual(code_fingerprint('synthetic')['code_sha256'],baseline['code_sha256'])


if __name__=='__main__':unittest.main()
