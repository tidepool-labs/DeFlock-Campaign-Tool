"""Optional WP1 overlay tests. Point RECORDS_WP1_SOURCE_ROOT at trusted source.

No WP1 code or schema is copied into this branch. When the ledger is in tree
(campaign_tool/records/ledger/store.py exists) it is used directly; otherwise
an explicit overlay is required and its absence is an explicit skip.
"""
import importlib
import importlib.util
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from campaign_tool.records.portal import Queue,fetch_queue
from campaign_tool.records.portal.download import run_download
from campaign_tool.records.portal.ledger_adapter import WP1LedgerAdapter
from campaign_tool.records.portal.runner_bridge import PortalRunnerBridge
from campaign_tool.records.portal.notice import inventory_notice
from campaign_tool.records.portal.policy import PortalError
from tests.test_records_portal import HOST,URL,SOURCE,PDF,NOW,approval,FakeTransport,response


class WP1PortalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source=os.environ.get('RECORDS_WP1_SOURCE_ROOT')
        engine=Path(__file__).resolve().parents[1]
        in_tree=(engine/'campaign_tool'/'records'/'ledger'/'store.py').is_file()
        if source and in_tree:
            # In-tree mode: the checkout's ledger wins; an external overlay would be shadowed.
            if Path(source).resolve()!=engine:raise RuntimeError('WP1 is in tree; unset RECORDS_WP1_SOURCE_ROOT')
        elif source:
            import campaign_tool.records
            overlay=Path(source)/'campaign_tool'/'records'
            if not (overlay/'ledger'/'store.py').is_file():raise RuntimeError('invalid explicit WP1 overlay')
            campaign_tool.records.__path__.append(str(overlay))
        if importlib.util.find_spec('campaign_tool.records.ledger') is None:
            raise unittest.SkipTest('WP1 dependency unavailable; explicit source overlay required')
        cls.store=importlib.import_module('campaign_tool.records.ledger.store')

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.queue=Queue(self.root/'queue')
        inventory_notice(self.queue,body='<a href="'+URL+'">synthetic record</a>',request_id='26-001',source_sha256=SOURCE,known_hosts={HOST})
        self.database=self.root/'processing'/'ledger.sqlite'
        self.store.initialize(self.database)
        intake=self.database.parent/'intake'
        intake.mkdir(mode=0o700)
        self.adapter=WP1LedgerAdapter(queue=self.queue,database=self.database,cas_root=intake/'blobs')

    def tearDown(self):self.queue.close();self.temp.cleanup()

    def fetch(self,**kwargs):
        return fetch_queue(self.queue,apply=True,approval_loader=approval,egress=lambda u:True,
            transport=FakeTransport(response()),ledger=self.adapter,wall=lambda:NOW.timestamp(),**kwargs)

    def receipt(self):
        row=dict(self.queue.db.execute('SELECT * FROM portal_versions ORDER BY rowid LIMIT 1').fetchone())
        row.pop('ledger_state');row['provenance']=json.loads(row.pop('provenance_json'))
        return row,self.queue.objects/row['sha256']

    def download(self):
        policy=approval()
        return run_download(self.queue,self.database.parent,apply=True,
                            approval_loader=lambda:policy,
                            egress_loader=lambda:SimpleNamespace(allows=lambda *args:True),
                            transport=FakeTransport(response()))

    def assert_preserved(self, sha, scope):
        from campaign_tool.records.native_extract import pending_subjects
        receipt,_=self.receipt()
        with self.store.ledger(self.database,readonly=True) as con:
            original=self.store.effective_original(con,sha)
            self.assertEqual((original['role'],original['scope'],original['storage_path']),
                             ('original',scope,str(self.adapter.cas/sha)))
            states=con.execute('SELECT stage,status FROM stage_state WHERE original_sha256=?',(sha,))
            self.assertEqual(dict(states),{stage:'done' if stage=='preserve' else 'pending'
                                           for stage in self.store.STAGES})
            receipt_row=con.execute(
                "SELECT a.validator_id,a.test_only,p.payload "
                "FROM stage_validation_authority a JOIN stage_artifacts p ON p.sha256=a.receipt_sha256 "
                "JOIN stage_state s ON s.receipt_sha256=a.receipt_sha256 WHERE s.original_sha256=?",(sha,)).fetchone()
            self.assertTrue(receipt_row['validator_id'].startswith('portal-cas-preserver-v1:'))
            self.assertEqual(receipt_row['test_only'],0)
            packet=json.loads(receipt_row['payload'])
            self.assertEqual((packet['role'],packet['model_or_tool']),('preserver','portal-cas-preserver-v1'))
            evidence=json.loads(con.execute('SELECT payload FROM stage_artifacts WHERE sha256=?',
                                           (packet['content_sha256'],)).fetchone()[0])
            self.assertEqual(evidence['verification_receipt_sha256'],receipt['id'])
            self.assertEqual(evidence['occurrence_ids'],['portal:'+receipt['id']])
            self.assertEqual(evidence.get('resolution_sha256'),original.get('resolution_sha256'))
            self.assertEqual(pending_subjects(SimpleNamespace(_query=con.execute)),[(sha,True)])

    def test_new_portal_download_preserves_only_original(self):
        outcome=self.download()
        self.assertEqual(outcome['ledger_delivered'],1)
        self.assert_preserved(hashlib.sha256(PDF).hexdigest(),'unresolved')
        self.assertEqual(outcome['preserve_pending'],0)

    def test_preserve_refusals_keep_delivery_and_pending_stage(self):
        for problem in ('digest','size','missing_occurrence'):
            with self.subTest(problem=problem):
                self.tearDown();self.setUp()
                self.assertEqual(self.fetch()['ledger_delivered'],1)
                sha=hashlib.sha256(PDF).hexdigest()
                blob=self.adapter.cas/sha
                if problem=='missing_occurrence':
                    with self.store.ledger(self.database) as con, con:
                        con.execute('DELETE FROM occurrences WHERE original_sha256=?',(sha,))
                else:
                    blob.chmod(0o600)
                    blob.write_bytes(b'!'*len(PDF) if problem=='digest' else PDF+b'!')
                    blob.chmod(0o400)
                outcome=self.download()
                self.assertEqual((outcome['ledger_delivered'],outcome['ledger_pending'],outcome['preserve_pending']),
                                 (0,0,1))
                with self.store.ledger(self.database,readonly=True) as con:
                    self.assertEqual(con.execute("SELECT status,receipt_sha256 FROM stage_state "
                                                 "WHERE stage='preserve'").fetchone()[:],('pending',None))
                    self.assertEqual(con.execute('SELECT COUNT(*) FROM stage_validation_authority').fetchone()[0],0)
                self.assertEqual(self.count('portal_items'),1)
                if problem!='missing_occurrence':
                    blob.chmod(0o600);blob.write_bytes(PDF);blob.chmod(0o400)
                    self.assertEqual(self.download()['preserve_pending'],0)
                    self.assert_preserved(sha,'unresolved')

    def test_already_acknowledged_legacy_delivery_is_resolved_without_refetch(self):
        sha=self.declare(len(PDF))
        # Model the previous release: ack enrollment while leaving the declaration unresolved.
        with patch('campaign_tool.records.ledger.original_resolution.append_portal'):
            self.assertEqual(self.fetch()['ledger_delivered'],1)
        outcome=self.download()
        self.assertEqual((outcome['attempted'],outcome['ledger_delivered'],outcome['preserve_pending']),(0,0,0))
        self.assert_preserved(sha,'in_scope')
        self.assertEqual(self.count('original_resolutions'),1)
        self.assertEqual(self.count('occurrences'),1)

    def count(self,table):
        with self.store.ledger(self.database,readonly=True) as con:
            return con.execute('SELECT count(*) FROM '+table).fetchone()[0]

    def test_notice_bytes_ledger_pending_card_end_to_end(self):
        result=self.fetch()
        self.assertEqual(result['ledger_delivered'],1)
        self.assertEqual(self.count('originals'),1)
        self.assertEqual(self.count('occurrences'),1)
        self.assertEqual(self.count('portal_items'),1)
        self.assertEqual(self.count('runs'),1)
        counts=self.store.counts(self.database)
        self.assertEqual(counts['stage_slots_observed'],7)
        self.assertTrue(all(x['pending']==1 and x['done']==0 for x in counts['stages'].values()))
        cards=self.adapter.pending_card_inputs()
        self.assertEqual(len(cards),1)
        self.assertEqual(Path(cards[0]['storage_path']).read_bytes(),PDF)
        self.assertEqual(cards[0]['status'],'pending')

    def test_replay_does_not_duplicate(self):
        self.fetch();receipt,path=self.receipt()
        self.adapter.record_original(receipt,path)
        self.assertEqual(self.count('originals'),1)
        self.assertEqual(self.count('occurrences'),1)
        self.assertEqual(self.count('runs'),1)
        self.assertEqual(self.count('stage_events'),7)

    def test_crash_after_portal_bytes_retries_to_ledger(self):
        def crash(stage):raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):self.fetch(fault=crash)
        self.assertEqual(self.count('originals'),0)
        self.fetch()
        self.assertEqual(self.count('originals'),1)
        self.assertEqual(self.count('occurrences'),1)

    def test_crash_after_canonical_bytes_before_sql(self):
        def crash(stage):
            if stage=='after_canonical_bytes':raise RuntimeError('fixture crash')
        self.adapter.fault=crash;self.fetch()
        self.assertEqual(self.count('originals'),0)
        self.adapter.fault=None;self.fetch()
        self.assertEqual(self.count('originals'),1)
        self.assertEqual(self.queue.status()['ledger_pending'],0)

    def test_failure_before_commit_is_atomic(self):
        def crash(stage):
            if stage=='before_canonical_commit':raise RuntimeError('fixture crash')
        self.adapter.fault=crash;self.fetch()
        for table in ('originals','occurrences','portal_items','runs','stage_state'):
            self.assertEqual(self.count(table),0)
        self.adapter.fault=None;self.fetch()
        self.assertEqual(self.count('stage_state'),7)

    def test_crash_after_ledger_commit_before_outbox_ack(self):
        def crash(stage):
            if stage=='after_canonical_commit':raise RuntimeError('fixture crash')
        self.adapter.fault=crash;self.fetch()
        self.assertEqual(self.count('originals'),1)
        self.assertEqual(self.queue.status()['ledger_pending'],1)
        self.adapter.fault=None;self.fetch()
        self.assertEqual(self.count('occurrences'),1)
        self.assertEqual(self.queue.status()['ledger_pending'],0)

    def test_corrupt_canonical_cas_refuses_replay(self):
        self.fetch();receipt,path=self.receipt()
        canonical=self.adapter.cas/receipt['sha256'];canonical.chmod(0o600);canonical.write_bytes(b'corrupt')
        with self.assertRaises(PortalError):self.adapter.record_original(receipt,path)

    def test_corrupt_source_cas_refuses_replay(self):
        self.fetch();receipt,path=self.receipt();path.chmod(0o600);path.write_bytes(b'corrupt')
        with self.assertRaises(PortalError):self.adapter.record_original(receipt,path)

    def test_receipt_and_attempt_binding_rejects_mutation(self):
        self.fetch();receipt,path=self.receipt()
        self.queue.db.execute("UPDATE portal_attempts SET result='failed'");self.queue.db.commit()
        with self.assertRaisesRegex(PortalError,'portal_attempt_unbound'):self.adapter.record_original(receipt,path)

    def test_occurrence_mutation_rejected(self):
        self.fetch();receipt,path=self.receipt()
        with self.store.ledger(self.database) as con:
            con.execute("UPDATE occurrences SET source_ref='changed'");con.commit()
        with self.assertRaisesRegex(PortalError,'canonical_occurrence_changed'):self.adapter.record_original(receipt,path)

    def test_changed_bytes_versions_and_old_replay(self):
        self.fetch();old,path=self.receipt()
        self.queue.inventory(HOST,'26-001','42',URL+'-refresh',SOURCE,refresh=True,expected_generation=1)
        fetch_queue(self.queue,apply=True,approval_loader=approval,egress=lambda u:True,
            transport=FakeTransport(response(PDF+b' changed')),ledger=self.adapter,wall=lambda:NOW.timestamp()+1)
        self.assertEqual(self.count('originals'),2)
        self.assertEqual(self.count('occurrences'),2)
        self.assertEqual(self.count('stage_state'),14)
        self.adapter.record_original(old,path)
        with self.store.ledger(self.database,readonly=True) as con:
            self.assertNotEqual(con.execute('SELECT original_sha256 FROM portal_items').fetchone()[0],old['sha256'])

    def test_no_trusted_stage_adapter_no_promotion(self):
        self.fetch()
        with self.assertRaisesRegex(PortalError,'trusted_portal_stage_adapter_unconfigured'):
            self.adapter.validate_and_promote({},'synthetic-run')
        self.assertEqual(self.store.counts(self.database)['stages']['preserve']['done'],0)

    def test_same_bytes_two_items_keep_distinct_occurrences(self):
        self.fetch()
        self.queue.inventory(HOST,'26-002','43',URL.replace('42','43'),SOURCE)
        self.fetch()
        self.assertEqual(self.count('originals'),1)
        self.assertEqual(self.count('occurrences'),2)
        self.assertEqual(self.count('portal_items'),2)
        self.assertEqual(self.count('stage_state'),7)

    def test_old_replay_detects_corrupt_current_portal_pointer(self):
        self.fetch();old,path=self.receipt()
        self.queue.inventory(HOST,'26-001','42',URL+'-refresh',SOURCE,refresh=True,expected_generation=1)
        fetch_queue(self.queue,apply=True,approval_loader=approval,egress=lambda u:True,
            transport=FakeTransport(response(PDF+b' changed')),ledger=self.adapter,wall=lambda:NOW.timestamp()+1)
        with self.store.ledger(self.database) as con:
            con.execute('UPDATE portal_items SET original_sha256=?',(old['sha256'],));con.commit()
        with self.assertRaisesRegex(PortalError,'canonical_portal_version_changed'):
            self.adapter.record_original(old,path)

    def test_source_open_failure_closes_temporary_descriptor(self):
        import tempfile as temporary_files
        import hashlib
        allocated=[]
        actual=temporary_files.mkstemp
        def allocate(*args,**kwargs):
            fd,name=actual(*args,**kwargs);allocated.append(fd);return fd,name
        with patch('campaign_tool.records.portal.ledger_adapter.tempfile.mkstemp',side_effect=allocate):
            with self.assertRaises(FileNotFoundError):
                self.adapter._copy_cas(self.root/'absent-source',hashlib.sha256(PDF).hexdigest(),len(PDF))
        self.assertEqual(len(allocated),1)
        with self.assertRaises(OSError):os.fstat(allocated[0])
        self.assertEqual(list(self.adapter.cas.iterdir()),[])

    def test_runner_bridge_returns_pending_input(self):
        bridge=PortalRunnerBridge(queue=self.queue,ledger=self.adapter,approval_loader=approval,
            egress=lambda u:True,transport=FakeTransport(response()))
        outcome=bridge.run(apply=True)
        self.assertEqual(outcome['stage_promotions'],0)
        self.assertEqual(len(outcome['pending_card_inputs']),1)
        self.assertFalse(outcome['pipeline_complete'])

    def declare(self,size,*,role='unresolved',scope='unresolved',storage=None):
        """A prior declaration of the fixture document's SHA-256, like a legacy import row (no stored copy)."""
        sha=hashlib.sha256(PDF).hexdigest();stamp='2026-09-22T00:00:00+00:00'
        with self.store.ledger(self.database) as con:
            con.execute("INSERT INTO runs(run_id,kind,started_at,ended_at,engine_version,image_digest,config_sha256,coverage_cutoff,status,summary) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ('synthetic-legacy','legacy_import',stamp,stamp,'synthetic',None,None,None,'complete','{}'))
            con.execute("INSERT INTO originals(sha256,bytes,mime_detected,first_seen_at,role,scope,storage_path,preservation_status,legacy_format,provenance_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (sha,size,None,stamp,role,scope,storage,'receipt_validation_pending',None,'{}'))
            for stage in self.store.STAGES:
                con.execute("INSERT INTO stage_state(original_sha256,stage,status,receipt_sha256,owner,updated_at,run_id,reason) VALUES(?,?,?,?,?,?,?,?)",
                    (sha,stage,'pending',None,'synthetic',stamp,'synthetic-legacy','legacy'))
            con.commit()
        return sha

    def test_unresolved_declaration_of_same_bytes_delivers_without_rebinding(self):
        sha=self.declare(len(PDF))
        with self.store.ledger(self.database,readonly=True) as con:
            before=dict(con.execute('SELECT * FROM originals WHERE sha256=?',(sha,)).fetchone())
        result=self.download()
        self.assertEqual(result['ledger_delivered'],1)
        self.assertEqual(self.queue.status()['ledger_pending'],0)
        with self.store.ledger(self.database,readonly=True) as con:
            self.assertEqual(dict(con.execute('SELECT * FROM originals WHERE sha256=?',(sha,)).fetchone()),before)
            self.assertEqual(con.execute("SELECT count(*) FROM occurrences WHERE original_sha256=? AND kind='portal'",(sha,)).fetchone()[0],1)
            self.assertEqual(con.execute('SELECT original_sha256 FROM portal_items').fetchone()[0],sha)
        self.assertEqual(self.count('originals'),1)
        self.assertEqual(self.count('stage_state'),7)
        self.assertEqual((self.adapter.cas/sha).read_bytes(),PDF)
        self.assert_preserved(sha,'in_scope')
        self.assertEqual(self.count('original_resolutions'),1)
        receipt,path=self.receipt()
        before={table:self.count(table) for table in ('runs','occurrences','original_resolutions',
                                                      'stage_events','stage_transitions')}
        self.adapter.record_original(receipt,path)  # replay stays idempotent
        self.assertEqual(self.download()['ledger_delivered'],0)
        self.assertEqual({table:self.count(table) for table in before},before)

    def test_retry_drains_when_every_fetched_item_makes_a_new_version(self):
        from campaign_tool.records.portal import Limits
        def crash(stage):
            if stage=='before_canonical_commit':raise RuntimeError('fixture crash')
        self.adapter.fault=crash;self.fetch()
        self.adapter.fault=None
        self.assertEqual(self.queue.status()['ledger_pending'],1)
        self.queue.inventory(HOST,'26-002','43',URL.replace('42','43'),SOURCE)
        result=self.fetch(limits=Limits(max_items=1))
        self.assertEqual(result['received'],1)
        self.assertEqual(result['ledger_delivered'],2)
        self.assertEqual(self.queue.status()['ledger_pending'],0)
        self.assertEqual(self.count('occurrences'),2)

    def stored_elsewhere(self,data):
        """A 0400 copy kept by another preservation route (e.g. a retained legacy CAS), outside the portal CAS."""
        retained=self.root/'retained-cas'
        retained.mkdir(mode=0o700,exist_ok=True)
        path=retained/hashlib.sha256(PDF).hexdigest()
        path.write_bytes(data);path.chmod(0o400)
        return str(path)

    def test_same_bytes_stored_elsewhere_adds_only_the_portal_occurrence(self):
        sha=self.declare(len(PDF),role='original',scope='in_scope',storage=self.stored_elsewhere(PDF))
        with self.store.ledger(self.database,readonly=True) as con:
            before=dict(con.execute('SELECT * FROM originals WHERE sha256=?',(sha,)).fetchone())
            stages_before=con.execute('SELECT stage,status,owner,receipt_sha256 FROM stage_state ORDER BY stage').fetchall()
        outcome=self.download()
        self.assertEqual((outcome['ledger_delivered'],outcome['preserve_pending']),(1,0))
        self.assertEqual(self.queue.status()['ledger_pending'],0)
        with self.store.ledger(self.database,readonly=True) as con:
            self.assertEqual(dict(con.execute('SELECT * FROM originals WHERE sha256=?',(sha,)).fetchone()),before)
            self.assertEqual(self.store.effective_original(con,sha)['storage_path'],before['storage_path'])
            self.assertEqual(con.execute('SELECT stage,status,owner,receipt_sha256 FROM stage_state ORDER BY stage').fetchall(),
                             stages_before)  # its own preserve route keeps the stage; the portal owner never claims it
            self.assertEqual(con.execute("SELECT count(*) FROM occurrences WHERE original_sha256=? AND kind='portal'",(sha,)).fetchone()[0],1)
            self.assertEqual(con.execute('SELECT original_sha256 FROM portal_items').fetchone()[0],sha)
        self.assertEqual((self.count('originals'),self.count('stage_state')),(1,7))
        receipt,path=self.receipt()
        counts={table:self.count(table) for table in ('runs','occurrences','portal_items','stage_events')}
        self.adapter.record_original(receipt,path)  # replay stays idempotent
        self.assertEqual(self.download()['ledger_delivered'],0)
        self.assertEqual({table:self.count(table) for table in counts},counts)

    def test_other_prior_declarations_still_conflict(self):
        for size,role,scope,storage in ((len(PDF)+1,'unresolved','unresolved',None),
                                        (len(PDF),'original','in_scope','/elsewhere/blobs/x'),
                                        (len(PDF),'original','in_scope','elsewhere-other-bytes'),
                                        (len(PDF)+1,'original','in_scope','elsewhere-same-bytes'),
                                        (len(PDF),'unresolved','unresolved','elsewhere-same-bytes'),
                                        (len(PDF),'unresolved','unresolved','/elsewhere/blobs/x'),
                                        (len(PDF),'unresolved','unresolved','canonical-cas')):
            with self.subTest(size=size,role=role,storage=storage):
                self.tearDown();self.setUp()
                if storage=='canonical-cas':
                    storage=str(self.adapter.cas/hashlib.sha256(PDF).hexdigest())
                elif storage=='elsewhere-other-bytes':
                    storage=self.stored_elsewhere(b'!'*len(PDF))
                elif storage=='elsewhere-same-bytes':
                    storage=self.stored_elsewhere(PDF)
                self.declare(size,role=role,scope=scope,storage=storage)
                result=self.fetch()
                self.assertEqual(result['ledger_delivered'],0)
                self.assertEqual(self.queue.status()['ledger_pending'],1)
                reason=self.queue.db.execute('SELECT reason FROM portal_delivery_attempts').fetchone()[0]
                self.assertEqual(reason,'canonical_original_binding_conflict')
                self.assertEqual(self.count('occurrences'),0)


if __name__=='__main__':unittest.main()
