"""Fictional OCR closure/replay; injected OCR tools remain explicitly synthetic."""
import json
import shutil
import sys
import unittest
from unittest.mock import patch
from campaign_tool.records import extraction_ledger as enrollment
from campaign_tool.records import extraction_validation as validation
from campaign_tool.records import ocr_closure
from tests.records import test_extraction_validation as fixtures


@unittest.skipUnless(sys.platform.startswith('linux'), 'native extraction isolation requires Linux')
class ClosedOCRTests(unittest.TestCase):
    def setUp(self):
        fixtures.ExtractionValidationTests.setUpClass()
        self.h = fixtures.ExtractionValidationTests('runTest')
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        source, receipt, result, root = self.h.ocr_bundle()
        self.h.source, self.h.subject = source, result['original_sha256']
        self.entry = result['ocr_receipts'][0]
        self.root = root
        self.h.enrolled = self.h.adapter.enroll(original_path=source, receipt_path=receipt,
                                               receipt_sha256=result['receipt_sha256'])
        self.h.install()
        with self.h.store.ledger(self.h.database, readonly=True) as con:
            self.manifest = json.loads(con.execute('SELECT manifest_json FROM extraction_adapter_imports').fetchone()[0])
        self.artifacts = {name: enrollment.read_file(ref['path'], validation.MAX_ACCEPT_EVIDENCE)
                          for name, ref in self.manifest['artifacts'].items()}

    def load(self, artifacts=None, subject=None, page=None):
        return ocr_closure.load_cas_page(self.artifacts if artifacts is None else artifacts,
            subject or self.h.subject, self.entry['page'] if page is None else page,
            self.entry['receipt_id'])

    def test_six_asset_closure_and_verifier_code_are_bound(self):
        keys = {'ocr_receipt:' + self.entry['receipt_id']} | {
            'ocr_asset:' + self.entry['receipt_id'] + ':' + name for name in ocr_closure.NAMES}
        self.assertTrue(keys <= set(self.artifacts))
        self.assertEqual(self.manifest['ocr_closure_version'], ocr_closure.VERSION)
        self.assertEqual(self.load()['receipt_sha256'], self.entry['receipt_sha256'])
        self.assertTrue({'ocr_closure','ocr_verifier'} <= set(validation.code_identity()))

    def test_acceptance_evidence_and_test_only_replay_survive_original_ocr_tree_removal(self):
        shutil.rmtree(self.root)
        self.h.runner()
        content, original, coverage = self.h.validator.evidence(self.h.enrolled['import_id'])
        self.assertTrue(json.loads(content)['ocr']['visual_review_pending'])
        self.h.test_runner.set_content(self.h.subject, 'extract', content, author_id='fixture', tier='A')
        claim = self.h.test_runner.claim(self.h.subject, 'extract')
        packet = validation.encoded(self.h.packet('extract',content,coverage))
        first = self.h.test_runner.promote(self.h.subject,'extract',packet,claim_id=claim['claim_id'])
        self.assertTrue(first['test_only'])
        self.assertTrue(self.h.test_runner.promote(self.h.subject,'extract',packet)['reused'])
        self.assertEqual(self.h.stages.counts(self.h.database)['verified_seven_stage_complete'],0)

    def test_acceptance_reads_aggregate_evidence_beyond_the_single_file_bound(self):
        # Scanned PDFs carry about 1.3-1.7 MiB of OCR assets per page: live, a 75-page scan enrolled 123 MiB of artifacts.
        # The aggregate budget is enrollment's (what enrolled can be accepted), not the 64 MiB single-file bound.
        self.assertEqual(validation.MAX_ACCEPT_ARTIFACTS, enrollment.MAX_TOTAL)
        # Live: a released 204-page scanned access log totals about 483 MiB (page images and page PDFs).
        self.assertGreater(validation.MAX_ACCEPT_ARTIFACTS, 483 * 1024 * 1024)
        total = sum(len(raw) for raw in self.artifacts.values())
        with patch.object(validation, 'MAX_ACCEPT_ARTIFACTS', total):
            content, original, coverage = self.h.validator.evidence(self.h.enrolled['import_id'])
        self.assertEqual(original['sha256'], self.h.subject)
        with patch.object(validation, 'MAX_ACCEPT_ARTIFACTS', total - 1):
            with self.assertRaisesRegex(ValueError, 'invalid_evidence_size'):
                self.h.validator.evidence(self.h.enrolled['import_id'])

    def test_version_mismatch_is_held_without_rewriting_history(self):
        # A metadata revision cannot silently reuse an older import identity.
        with self.h.store.ledger(self.h.database, readonly=True) as con:
            prior = list(con.execute("SELECT id FROM extraction_adapter_imports"))
        with patch.object(enrollment, 'VERSION', 'extraction-ledger-v1'):
            with self.assertRaisesRegex(ValueError, 'manifest_binding'):
                self.h.validator.evidence(self.h.enrolled['import_id'])
        self.assertEqual(len(prior), 1)

    def test_each_missing_or_changed_asset_refuses(self):
        keys = [name for name in self.artifacts if name.startswith(('ocr_receipt:','ocr_asset:'))]
        self.assertEqual(len(keys),6)
        for name in keys:
            for mode in ('missing','changed'):
                with self.subTest(name=name,mode=mode):
                    copy = dict(self.artifacts)
                    if mode == 'missing': del copy[name]
                    else: copy[name] += b'fictional corruption'
                    with self.assertRaises((ValueError,OSError)):
                        self.load(copy)

    def test_source_page_and_unknown_namespace_refuse(self):
        with self.assertRaises(ValueError): self.load(subject='a'*64)
        with self.assertRaises(ValueError): self.load(page=1)
        self.assertFalse(ocr_closure.artifact_name('ocr_asset:'+'a'*64+':../receipt.json'))
        self.assertFalse(ocr_closure.artifact_name('ocr_asset:'+'a'*64+':original.pdf'))

    def test_each_refusal_keeps_its_word_and_its_place(self):
        rid, subject, page = self.entry['receipt_id'], self.h.subject, self.entry['page']
        receipt, manifest = 'ocr_receipt:' + rid, 'ocr_asset:' + rid + ':manifest.json'
        good = ocr_closure.closure_artifacts(self.root, subject, page, rid)
        png = 'ocr_asset:' + rid + ':page.png'
        absent = {key: raw for key, raw in good.items() if key != png}
        total = sum(map(len, good.values()))
        # (word, artifacts, subject, page, receipt id): the later ones also carry a fault that is checked after theirs.
        cases = [('invalid_hash', good, 'x', 0, rid), ('ocr_closure_page_invalid', good, subject, 0, 'x'),
                 ('ocr_closure_page_invalid', good, subject, True, rid), ('invalid_hash', list(good), subject, page, 'x'),
                 ('ocr_closure_incomplete', list(good), subject, page, rid),
                 ('ocr_closure_incomplete', {**absent, receipt: b'{'}, subject, page, rid),
                 ('ocr_closure_resource_bound', {**good, png: 'text', receipt: b'{'}, subject, page, rid),
                 ('invalid_json', {**good, receipt: b'{'}, 'a' * 64, page, rid),
                 ('invalid_json', {**good, manifest: b'{'}, 'a' * 64, page, rid),
                 ('ocr_closure_source_mismatch', {**good, png: b'changed'}, 'a' * 64, page, rid),
                 ('existing_ocr_artifact_mismatch', {**good, png: b'changed'}, subject, page, rid)]
        for word, artifacts, *place in cases:
            with self.subTest(word=word, place=place), self.assertRaisesRegex(ValueError, '^' + word + '$'):
                ocr_closure.load_cas_page(artifacts, *place)
        for name, limit in (('MAX_FILE', max(map(len, good.values()))), ('MAX_TOTAL', total)):
            with patch.object(ocr_closure, name, limit):
                self.load(good)
            with patch.object(ocr_closure, name, limit - 1), \
                    self.assertRaisesRegex(ValueError, '^ocr_closure_resource_bound$'):
                self.load(good)
        with patch.object(ocr_closure, 'MAX_TOTAL', total - 1), \
                self.assertRaisesRegex(ValueError, '^ocr_closure_resource_bound$'):
            ocr_closure.closure_artifacts(self.root, subject, page, rid)
        with self.assertRaisesRegex(ValueError, '^ocr_closure_page_invalid$'):
            ocr_closure.closure_artifacts(self.root, subject, 0, rid)
        extra = self.root / subject / f'page-{page:06d}' / rid / 'notes.txt'
        extra.write_text('unexpected')
        with self.assertRaisesRegex(ValueError, '^ocr_closure_source_asset_set$'):
            ocr_closure.closure_artifacts(self.root, subject, page, rid)

    def test_duplicate_or_nonfinite_json_and_limits_refuse(self):
        for body in (b'{"identity":{},"identity":{}}', b'{"identity":NaN}'):
            copy = dict(self.artifacts);copy['ocr_receipt:'+self.entry['receipt_id']]=body
            with self.assertRaises(ValueError):self.load(copy)
        with patch.object(ocr_closure,'MAX_FILE',1), self.assertRaises(ValueError):self.load()
        with patch.object(ocr_closure,'MAX_TOTAL',1), self.assertRaises(ValueError):self.load()
