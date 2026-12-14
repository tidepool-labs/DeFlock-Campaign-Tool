"""Consumer-first migration: a typed row must neither starve legacy work nor be consumed by it."""
import copy
import hashlib
import io
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from campaign_tool.records import approval_queue as aq, console_apply as ap, console_journal as cj


def encode(entry):
    digest = hashlib.sha256(cj._canon(entry).encode()).hexdigest()
    return (cj._canon(dict(entry, entry_id=digest)) + '\n').encode()


class MixedJournal(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(); self.addCleanup(td.cleanup)
        p = Path(td.name).resolve(); self.root = str(p / 'project'); Path(self.root).mkdir(); self.stream = p / 'journal'
        item = aq.add_draft(self.root, item_id='fixture', kind='reply-extension', agency_id='fictional', request_id='test', body='fixture', evidence={}, source_run_id='test')
        self.legacy = dict(schema=cj.SCHEMA, at='2090-01-01T00:00:00Z', actor='fixture', route='test', action='reject', target_id=item['id'], revision_seen=0, value='fixture', source_project_id=aq._project_id(self.root), export_run_id='test', export_name='test')
        prov = {role: dict(model='m'+n, job_id='j'+n, execution_id='e'+n, fire_id='f'+n, verdicts_sha256=n*64) for n, role in [('1','proposer'),('2','checker')]}
        self.typed = dict(self.legacy, kind='message_link_model', action='message_link_model', actor='model:m1/j1', target_id='a'*64, value='NONE', provenance=prov)

    def invoke(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ap.main(['--project', self.root, '--from-journal', str(self.stream)])
        return code, [s.split(' ',3)[3] for s in out.getvalue().splitlines()], err.getvalue().strip()

    def replay(self, first):
        rows = [self.legacy,self.typed]; rows = rows[::-1] if first else rows
        raw = b''.join(map(encode,rows)); self.stream.write_bytes(raw)
        for legacy in ('APPLIED','ALREADY'):
            expected=[legacy,'MODEL_LINK_DEFERRED']; expected=expected[::-1] if first else expected
            self.assertEqual(self.invoke(), (0,expected,'')); self.assertEqual(self.stream.read_bytes(),raw)
            ident=cj.parse(encode(self.legacy))[0]['entry_id']; done,intents=ap.ledger(self.root)
            self.assertEqual(done,{ident:'APPLIED'}); self.assertFalse(set(intents)-{ident})
        self.assertEqual(aq.load_queue(self.root)[0]['status'],'rejected')

    def test_model_verdict_is_not_a_link_without_applied_receipt(self):
        # A proposal/dismissal must never be presented as an applied link or an owner approval.
        import json
        from types import SimpleNamespace
        from campaign_tool.records import console_page_decisions as page, console_export as ce
        directory = Path(self.root)
        pin = SimpleNamespace(path=directory, run_id='test', source_project_id=self.legacy['source_project_id'], exported_at='2090-01-02T00:00:00Z')
        for value, listed, receipt, expected in (
            ('LINK', False, None, page.WAITING), ('NONE', True, {'outcome':'APPLIED'}, page.APPLIED),
            ('LINK', True, {'outcome':'APPLIED'}, 'Matched automatically'),
            ('LINK', False, {'outcome':'APPLIED'}, page.UNAVAILABLE),
            ('LINK', True, {'outcome':'APPLIED','refusal':'APPLIED'}, page.UNAVAILABLE)):
            with self.subTest(value=value, listed=listed, receipt=receipt):
                raw = encode(dict(self.typed, value=value)); ident = json.loads(raw)['entry_id']
                (directory/cj.FILE).write_bytes(encode(self.legacy) + raw)
                (directory/ce.MANIFEST).write_text(json.dumps(dict(schema=ce.SCHEMA, run_id=pin.run_id, source_project_id=pin.source_project_id, exported_at=pin.exported_at, applied_journal_ids=[ident] if listed else [], apply_outcomes={ident:receipt} if receipt else {})))
                rendered=[]; page.serve(SimpleNamespace(pin=pin, server=SimpleNamespace(decisions_dir=directory), _send=lambda code,html:rendered.append((code,html))))
                self.assertEqual(rendered[0][0],200); html=rendered[0][1]
                self.assertIn('Reject draft',html); self.assertNotIn('Unknown action',html)
                words = page.MATCHED if expected == 'Matched automatically' else page.MODEL_WORDS[value]
                self.assertIn(f'<span class="what">{words}</span><span>Email</span><span class="outcome">{expected}</span>', html)
                # RETURN #2287: without its applied receipt a LINK reads as a suggestion, never as a match
                self.assertEqual(html.count(page.MATCHED), int(expected == 'Matched automatically'))
                self.assertIn(f'Model verdict: {value} (recorded actor/job: model:m1/j1)</p></details>', html)  # details only
                self.assertEqual(html.count('Matched automatically'), int(expected=='Matched automatically'))

    def test_typed_first(self): self.replay(True)
    def test_typed_last(self): self.replay(False)

    def test_invalid_complete_entry_after_legacy_prevents_any_apply(self):
        assert isinstance(self.typed['provenance'],dict)
        dup=copy.deepcopy(self.typed['provenance']); dup['checker']['fire_id']=dup['proposer']['fire_id']
        # A model action with its kind omitted must not fall through as a legacy row.
        without_kind = self.typed.copy()
        del without_kind['kind']
        changes = ({'actor':'fixture'}, {'revision_seen':True}, {'action':'reject'}, {'value':'HOLD'},
                   {'provenance':{}}, {'provenance':dup}, {'kind':'unknown'}, {'signature':'not-permitted'},
                   {'at':'not-a-timestamp'}, {'at':'2090-02-30T00:00:00Z'}, {'at':'0001-01-01T00:00:00Z'})
        for change in (*changes, None):
            with self.subTest(change=change):
                row = without_kind if change is None else dict(self.typed, **change)
                raw=encode(self.legacy)+encode(row); self.stream.write_bytes(raw)
                self.assertEqual(self.invoke(),(1,[],'decisions-apply: refused (journal_invalid)')); self.assertEqual(ap.ledger(self.root),({},{})); self.assertEqual(self.stream.read_bytes(),raw)
                self.assertEqual(aq.load_queue(self.root)[0]['status'],'pending')
