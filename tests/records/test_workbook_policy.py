"""Fictional workbook contracts; temporary synthetic helper is explicitly test-only."""
import copy
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from campaign_tool.records import extraction_ledger as enrollment
from campaign_tool.records import workbook_policy as policy
from campaign_tool.records import extraction_validation as validation
from campaign_tool.records.intake import folder


class WorkbookPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.root.chmod(0o700)
        self.inspection = {'contract':'plain-workbook-native-rows-v3','package_parts':1,
            'scope':'all_native_sheet_rows_only','gaps':[],'visual_review':False,'semantic_acceptance':False}
        self.accounting = {'schema':'workbook-native-accounting-v1','denominator':{
            'declared_sheets':1,'accounted_sheets':1,'serialized_rows':1,'serialized_cells':1,'formula_cells':0},
            'sheets':[{'name':'Synthetic','sheet_id':'1','part':'xl/worksheets/sheet1.xml','state':'visible',
                'serialized_rows':1,'serialized_cells':1,'explicit_blank_cells':0,'formula_cells':0}],
            'gaps':[],'coverage':'all_serialized_native_rows_and_cells','sparse_grid_blanks_materialized':False,
            'formula_execution':False,'visual_review':False,'semantic_acceptance':False}
        values = [{'cell':'A1','value':'Fictional value','type':'s'}]
        self.units = [{'kind':'workbook_sheet','locator':{'sheet':'Synthetic'},'text':'Synthetic','data':{'state':'visible'}},
            {'kind':'workbook_row','locator':{'sheet':'Synthetic','row':1},'text':folder.js(values),'data':{'cells':values}}]

    def raw(self, parts=None):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream,'w') as z:
            for name, value in (parts or {'xl/workbook.xml':b'<synthetic/>'}).items(): z.writestr(name,value)
        return stream.getvalue()

    def load(self):
        # Synthetic helper models the documented interface, never production approval.
        source = ('import json\nINSPECTION=json.loads('+repr(json.dumps(self.inspection))+')\nACCOUNTING=json.loads('
            +repr(json.dumps(self.accounting))+')\ndef inspect(package): return INSPECTION\ndef account(package): return ACCOUNTING\n').encode()
        path=self.root/'synthetic.py';path.write_bytes(source);path.chmod(0o400)
        self.pin=patch.object(policy,'COMPONENT_SHA256',enrollment.sha(source));self.pin.start();self.addCleanup(self.pin.stop)
        self.binding=policy.load_native_workbook_policy(path)
        return self.binding

    def test_plain_row_preserves_exact_text_and_structural_denominator(self):
        result=self.load().qualify(self.raw(),self.units)
        self.assertEqual(result['native_accounting']['denominator']['serialized_rows'],1)
        self.assertTrue(result['visual_review_pending']);self.assertFalse(result['semantic_acceptance'])
        changed=copy.deepcopy(self.units);changed[1]['text']=json.dumps(changed[1]['data']['cells'],separators=(',',':'))
        with self.assertRaisesRegex(ValueError,'row_text'):self.binding.qualify(self.raw(),changed)

    def test_compact_rows_refuse_a_missing_block_row_even_with_the_same_cell_count(self):
        self.accounting['denominator']['serialized_rows'] = 3
        self.accounting['sheets'][0]['serialized_rows'] = 3
        qualified = self.load()
        block = {'kind': 'workbook_row_block', 'locator': {'sheet': 'Synthetic', 'row_start': 1, 'row_end': 2},
                 'text': '[[1,"s","Fictional value"]]\n[]', 'data': {}}
        tail = dict(block, locator={'sheet': 'Synthetic', 'row_start': 3, 'row_end': 3}, text='[]')
        units = [self.units[0], block, tail]
        self.assertEqual(qualified.qualify(self.raw(), units)['native_accounting']['denominator']['serialized_rows'], 3)
        # Remove the empty row at the first block's end. Even a correctly framed prefix plus
        # a correctly framed tail with all valued cells cannot claim all the rows.
        gap = copy.deepcopy(units)
        gap[1]['locator']['row_end'] = 1
        gap[1]['text'] = gap[1]['text'].split('\n')[0]
        with self.assertRaisesRegex(ValueError, 'workbook_row_block_mismatch'):
            qualified.qualify(self.raw(), gap)
        with patch.object(policy.workbook_rows, 'MAX_ROWS', 2):
            with self.assertRaisesRegex(ValueError, 'workbook_row_bound'):
                qualified.qualify(self.raw(), units)

    def test_hidden_state_is_retained_with_review_hold(self):
        self.accounting['sheets'][0]['state']='hidden';self.units[0]['data']['state']='hidden'
        self.assertEqual(self.load().qualify(self.raw(),self.units)['native_accounting']['sheets'][0]['state'],'hidden')

    def test_empty_serialized_row_and_empty_sheet_have_exact_counts(self):
        self.accounting['denominator']['serialized_cells']=0;self.accounting['sheets'][0]['serialized_cells']=0
        self.units[1].update(text='[]',data={'cells':[]})
        self.assertEqual(self.load().qualify(self.raw(),self.units)['native_accounting']['denominator']['serialized_rows'],1)
        self.binding._module.ACCOUNTING['denominator']['serialized_rows']=0
        self.binding._module.ACCOUNTING['sheets'][0]['serialized_rows']=0
        self.assertEqual(self.binding.qualify(self.raw(),self.units[:1])['native_accounting']['denominator']['serialized_rows'],0)

    def test_formula_order_and_package_qualifier_holds_cannot_be_waived_by_accounting(self):
        self.load()
        for gap in ('workbook_worksheet_construct_unqualified','workbook_row_order_unqualified','workbook_package_part_unqualified'):
            self.binding._module.INSPECTION['gaps']=[gap]
            with self.assertRaisesRegex(ValueError,'qualification_hold'):self.binding.qualify(self.raw(),self.units)

    def test_accounting_holds_and_non_boolean_flags_refuse(self):
        self.load();self.binding._module.ACCOUNTING['gaps']=['workbook_external_sheet_unresolved']
        with self.assertRaisesRegex(ValueError,'accounting_unqualified'):self.binding.qualify(self.raw(),self.units)
        self.binding._module.ACCOUNTING['gaps']=[]
        for key in ('formula_execution','visual_review','semantic_acceptance'):
            self.binding._module.ACCOUNTING[key]=0
            with self.assertRaisesRegex(ValueError,'accounting_unqualified'):self.binding.qualify(self.raw(),self.units)
            self.binding._module.ACCOUNTING[key]=False

    def test_sparse_parser_placeholders_and_explicit_blanks_refuse(self):
        # Without the helper's grid extent a parser placeholder row still refuses.
        self.load();extra=copy.deepcopy(self.units);extra.append({'kind':'workbook_row','locator':{'sheet':'Synthetic','row':2},'text':'[]','data':{'cells':[]}})
        with self.assertRaisesRegex(ValueError,'denominator_mismatch'):self.binding.qualify(self.raw(),extra)
        # More explicit blanks than serialized cells is not a disposition.
        self.binding._module.ACCOUNTING['sheets'][0]['explicit_blank_cells']=2
        with self.assertRaisesRegex(ValueError,'blank_disposition_hold'):self.binding.qualify(self.raw(),self.units)

    def test_explicit_blank_cells_are_counted_not_read(self):
        # Excel writes styled empty cells (<c r="B1" s="1"/>): the helper counts them, the reader emits no value.
        for key in ('denominator','sheets'):
            target=self.accounting[key] if key=='denominator' else self.accounting[key][0]
            target['serialized_cells']=3
        self.accounting['sheets'][0]['explicit_blank_cells']=2
        result=self.load().qualify(self.raw(),self.units)
        self.assertEqual(result['native_accounting']['sheets'][0]['explicit_blank_cells'],2)
        # A reader value for a counted blank, or a missing valued cell, still mismatches.
        more=copy.deepcopy(self.units);values=more[1]['data']['cells']+[{'cell':'B1','value':'Fictional','type':'s'}]
        more[1].update(text=folder.js(values),data={'cells':values})
        with self.assertRaisesRegex(ValueError,'denominator_mismatch'):self.binding.qualify(self.raw(),more)
        self.binding._module.ACCOUNTING['sheets'][0]['explicit_blank_cells']=1
        with self.assertRaisesRegex(ValueError,'denominator_mismatch'):self.binding.qualify(self.raw(),self.units)

    def test_reader_placeholder_rows_reconcile_only_inside_a_contiguous_grid(self):
        # Fictional title in row 2, nothing serialized for row 1: the reader emits rows 1..2, row 1 empty.
        values=[{'cell':'A2','value':'Fictional title','type':'s'}]
        units=[self.units[0],{'kind':'workbook_row','locator':{'sheet':'Synthetic','row':1},'text':'[]','data':{'cells':[]}},
               {'kind':'workbook_row','locator':{'sheet':'Synthetic','row':2},'text':folder.js(values),'data':{'cells':values}}]
        self.accounting['sheets'][0]['grid_row_extent']=2
        self.assertEqual(self.load().qualify(self.raw(),units)['native_accounting']['denominator']['serialized_rows'],1)
        sheet=self.binding._module.ACCOUNTING['sheets'][0]
        # A row past the last serialized row, a gap in the row numbers, or a valued placeholder refuses.
        beyond=copy.deepcopy(units)+[{'kind':'workbook_row','locator':{'sheet':'Synthetic','row':3},'text':'[]','data':{'cells':[]}}]
        with self.assertRaisesRegex(ValueError,'denominator_mismatch'):self.binding.qualify(self.raw(),beyond)
        sheet['grid_row_extent']=3
        gap=copy.deepcopy(units);gap[2]['locator']['row']=3;gap[2]['data']['cells'][0]['cell']='A3'
        gap[2]['text']=folder.js(gap[2]['data']['cells'])
        with self.assertRaisesRegex(ValueError,'denominator_mismatch'):self.binding.qualify(self.raw(),gap)
        sheet['grid_row_extent']=2
        valued=copy.deepcopy(units);extra=[{'cell':'A1','value':'Fictional','type':'s'}]
        valued[1].update(text=folder.js(extra),data={'cells':extra})
        with self.assertRaisesRegex(ValueError,'denominator_mismatch'):self.binding.qualify(self.raw(),valued)
        sheet['grid_row_extent']='2'
        with self.assertRaisesRegex(ValueError,'denominator_mismatch'):self.binding.qualify(self.raw(),units)

    def test_formula_cells_still_hold_with_blank_dispositions(self):
        self.accounting['sheets'][0].update(formula_cells=1,explicit_blank_cells=0)
        self.load()
        with self.assertRaisesRegex(ValueError,'blank_disposition_hold|formula_hold'):self.binding.qualify(self.raw(),self.units)

    def test_zip_preflight_precedes_unbounded_helper_reads(self):
        self.load()
        for parts in ({'../outside.xml':b'<a/>'},{'xl/workbook.xml':b'<!DOCTYPE a><a/>'}):
            with self.assertRaises(ValueError):self.binding.qualify(self.raw(parts),self.units)
        with patch.object(policy,'MAX_TOTAL',1),self.assertRaises(ValueError):self.binding.qualify(self.raw(),self.units)
        with patch.object(policy,'MAX_PART',1),self.assertRaises(ValueError):self.binding.qualify(self.raw(),self.units)

    def test_component_bytes_permissions_and_caller_callbacks_refuse(self):
        self.load();self.binding._path.chmod(0o600)
        with self.assertRaisesRegex(ValueError,'not_readonly'):self.binding.qualify(self.raw(),self.units)
        self.binding._path.write_bytes(b'changed');self.binding._path.chmod(0o400)
        with self.assertRaisesRegex(ValueError,'component_changed'):self.binding.qualify(self.raw(),self.units)
        with self.assertRaisesRegex(ValueError,'trusted_workbook_policy'):validation._InstalledExtractionValidator(self.root/'db',self.root,self.root,object())
        with self.assertRaisesRegex(ValueError,'loader_required'):policy.NativeWorkbookPolicy(object(),self.root,None)


class InstalledParserIdentityTests(unittest.TestCase):
    def test_msg_component_versions_survive_workbook_policy_composition(self):
        # Synthetic installed-metadata seams only; no mail acceptance claim.
        import types
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            distributions={};modules={}
            for name,package,version in [('extract-msg','extract_msg','synthetic-msg'),('olefile','olefile','synthetic-ole')]:
                path=root/package/'__init__.py';path.parent.mkdir();path.write_text('# fictional dependency\n')
                distributions[name]=types.SimpleNamespace(version=version,metadata={'Name':name},
                    files=[package+'/__init__.py'],read_text=lambda field:'Synthetic metadata',
                    locate_file=lambda item,root=root:root/item)
                modules[package]=types.SimpleNamespace(__file__=str(path))
            with patch.object(validation.importlib.metadata,'distribution',side_effect=distributions.__getitem__), \
                 patch.object(validation.importlib,'import_module',side_effect=modules.__getitem__):
                components,_=validation.installed_parser_identity('msg')
            self.assertEqual(components,{'intake':folder.VERSION+'/'+folder.ENGINE_REVISION,
                'extract-msg':'synthetic-msg','olefile':'synthetic-ole'})


@unittest.skipUnless(sys.platform.startswith('linux'),'native parser isolation requires Linux')
class WorkbookCompositionTests(unittest.TestCase):
    def test_actual_parser_enrollment_and_test_only_acceptance_require_opt_in(self):
        from openpyxl import Workbook
        from tests.records import test_extraction_validation as fixtures
        fixtures.ExtractionValidationTests.setUpClass()
        h=fixtures.ExtractionValidationTests('runTest');h.setUp();self.addCleanup(h.doCleanups)
        book=Workbook();book.active.title='Synthetic';book.active['A1']='Fictional value'
        stream=io.BytesIO();book.save(stream);raw=stream.getvalue()
        source=h.root/'original.xlsx';h.write(source,raw);h.source=source;h.subject=enrollment.sha(raw)
        with h.store.ledger(h.database) as con:
            con.execute('INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)',(h.subject,len(raw),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',None,'original','unresolved',str(source),'receipt_validation_pending',None,'{}'))
            con.execute('INSERT INTO occurrences VALUES(?,?,?,?,?,?,?,?)',('xlsx-source',h.subject,'local','fictional',None,None,'fixture','{}'))
            for stage in h.store.STAGES:con.execute('INSERT INTO stage_state VALUES(?,?,?,?,?,?,?,?)',(h.subject,stage,'pending',None,'fixture',h.store.now(),'intake',None))
            con.commit()
        out=h.root/'xlsx';out.mkdir(mode=0o700)
        result=fixtures.routes.extract(source,h.subject,out,'xlsx',timeout=20)
        h.enrolled=h.enroll(Path(result['run_path'])/'extraction.json');h.install()
        with self.assertRaisesRegex(ValueError,'extraction_incomplete'):h.validator.evidence(h.enrolled['import_id'])
        f=WorkbookPolicyTests('runTest');f.setUp();self.addCleanup(f.doCleanups)
        f.inspection['package_parts']=len(zipfile.ZipFile(io.BytesIO(raw)).infolist());qualified=f.load()
        adapter_id=validation.install_extraction_validator(database=h.database,evidence_root=h.adapter.evidence_root,original_root=h.root,native_workbook_policy=qualified)
        h.validator=h.stages._INSTALLED_VALIDATORS[adapter_id];h.runner()
        content,original,coverage=h.validator.evidence(h.enrolled['import_id'])
        self.assertEqual(coverage,{'denominator':{'kind':'rows','total':1},'covered':1,'scope':'all_rows'})
        self.assertTrue(json.loads(content)['workbook']['visual_review_pending'])
        h.test_runner.set_content(h.subject,'extract',content,author_id='fixture',tier='A')
        claim=h.test_runner.claim(h.subject,'extract')
        packet=validation.encoded(h.packet('extract',content,coverage))
        self.assertTrue(h.test_runner.promote(h.subject,'extract',packet,claim_id=claim['claim_id'])['test_only'])
        self.assertTrue(h.test_runner.promote(h.subject,'extract',packet)['reused'])
        self.assertEqual(h.stages.counts(h.database)['verified_seven_stage_complete'],0)

    def test_chartsheet_hold_cannot_use_native_workbook_exception(self):
        # A real parser receipt carries a located chartsheet gap beside the generic hold;
        # the single-generic-hold native workbook exception must not admit it.
        from openpyxl import Workbook
        from openpyxl.chart import BarChart
        from tests.records import test_extraction_validation as fixtures
        fixtures.ExtractionValidationTests.setUpClass()
        h=fixtures.ExtractionValidationTests('runTest');h.setUp();self.addCleanup(h.doCleanups)
        book=Workbook();book.active.title='Synthetic';book.active['A1']='Fictional value'
        book.create_chartsheet('Fictional chart').add_chart(BarChart())
        stream=io.BytesIO();book.save(stream);raw=stream.getvalue()
        source=h.root/'original.xlsx';h.write(source,raw);h.source=source;h.subject=enrollment.sha(raw)
        with h.store.ledger(h.database) as con:
            con.execute('INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)',(h.subject,len(raw),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',None,'original','unresolved',str(source),'receipt_validation_pending',None,'{}'))
            con.execute('INSERT INTO occurrences VALUES(?,?,?,?,?,?,?,?)',('xlsx-source',h.subject,'local','fictional',None,None,'fixture','{}'))
            for stage in h.store.STAGES:con.execute('INSERT INTO stage_state VALUES(?,?,?,?,?,?,?,?)',(h.subject,stage,'pending',None,'fixture',h.store.now(),'intake',None))
            con.commit()
        out=h.root/'xlsx';out.mkdir(mode=0o700)
        result=fixtures.routes.extract(source,h.subject,out,'xlsx',timeout=20)
        receipt=json.loads((Path(result['run_path'])/'extraction.json').read_text())
        self.assertEqual(sorted(i['code'] for i in receipt['issues']),
            ['workbook_cached_values_and_objects_not_reviewed','workbook_chartsheet_not_extracted'])
        h.enrolled=h.enroll(Path(result['run_path'])/'extraction.json');h.install()
        f=WorkbookPolicyTests('runTest');f.setUp();self.addCleanup(f.doCleanups)
        f.inspection['package_parts']=len(zipfile.ZipFile(io.BytesIO(raw)).infolist());qualified=f.load()
        adapter_id=validation.install_extraction_validator(database=h.database,evidence_root=h.adapter.evidence_root,original_root=h.root,native_workbook_policy=qualified)
        h.validator=h.stages._INSTALLED_VALIDATORS[adapter_id]
        with self.assertRaisesRegex(ValueError,'workbook_reader_hold_mismatch'):h.validator.evidence(h.enrolled['import_id'])
        h.runner()
        with self.assertRaisesRegex(ValueError,'workbook_reader_hold_mismatch'):h.validator.evidence(h.enrolled['import_id'])
        self.assertEqual(h.stages.counts(h.database)['verified_seven_stage_complete'],0)
        with h.store.ledger(h.database,readonly=True) as con:
            states=dict(con.execute("SELECT stage,status FROM stage_state WHERE original_sha256=?",(h.subject,)).fetchall())
        self.assertNotEqual(states.get('extract'),'done')
