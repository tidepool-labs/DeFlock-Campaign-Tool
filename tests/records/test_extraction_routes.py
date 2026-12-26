"""Synthetic format, resource and page-coverage acceptance cases."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import zlib
from campaign_tool.records import extraction_routes as er
from tests.records import ocr_fixtures

class ExtractionRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.root.chmod(0o700)
    def tearDown(self):self.tmp.cleanup()
    def run_file(self,data,form,**kwargs):
        source=self.root/('input.'+form);source.write_bytes(data)
        out=self.root/'output';out.mkdir(mode=0o700,exist_ok=True)
        result=er.extract(source,hashlib.sha256(data).hexdigest(),out,form,timeout=20,**kwargs)
        self.assertEqual(source.read_bytes(),data)
        self.assertEqual(result['review_status'],'not_reviewed')
        return result

    def changed_output(self, data, form, change, **kwargs):
        launch = er.run_bounded

        def change_after_exit(args, timeout, *, workdir):
            child = launch(args, timeout, workdir=workdir)
            self.assertEqual(child.returncode, 0)
            change(workdir)
            return child

        with patch.object(er, "run_bounded", side_effect=change_after_exit):
            return self.run_file(data, form, **kwargs)

    def expect_rejected_output(self, data, form, change=None, **kwargs):
        if change is None:
            result = self.run_file(data, form, **kwargs)
        else:
            result = self.changed_output(data, form, change, **kwargs)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual([i["code"] for i in result["issues"]], ["invalid_or_bounded_parser_output"])
        for key in ("units", "pages", "children", "ocr_receipts", "derived"):
            self.assertFalse(result.get(key), key)
        receipt = json.loads((Path(result["run_path"]) / "extraction.json").read_text())
        self.assertEqual(receipt["status"], "blocked")
        self.assertEqual(receipt["units"], [])

    def test_rejects_changed_projections_and_mismatched_input(self):
        def change_projection(dest):
            path = dest / name
            original = path.read_bytes()
            self.assertIn(b"first", original)
            path.write_bytes(original.replace(b"first", b"other"))

        def change_metadata(dest):
            path = dest / "digest.json"
            digest = json.loads(path.read_bytes())
            digest.update(replacement)
            path.write_text(json.dumps(digest))

        for name in ("units.jsonl", "text.txt"):
            with self.subTest(name=name):
                self.expect_rejected_output(b"first line\n", "txt", change_projection)
        for replacement in ({"sha256": "0" * 64}, {"counts": {"units": 2}},
                            {"counts": {"units": True}}, {"artifacts": {}}):
            with self.subTest(field=list(replacement)):
                self.expect_rejected_output(b"first line\n", "txt", change_metadata)

    def test_uses_verified_units_without_reopening_the_file(self):
        check = er.folder.checked_artifact
        reads = []

        def observe(path, *args, **kwargs):
            content = check(path, *args, **kwargs)
            if path.name == "units.jsonl":
                reads.append(path)
                path.write_bytes(content.replace(b"first", b"other"))
            return content

        with patch.object(er.folder, "checked_artifact", side_effect=observe):
            result = self.run_file(b"first line\n", "txt")
        self.assertEqual(len(reads), 1)
        self.assertEqual(result["units"][0]["text"], "first line")
        self.assertEqual(json.loads(reads[0].read_bytes())["text"], "other line")
        empty = self.run_file(b"", "txt")
        self.assertEqual((empty["status"], empty["units"]), ("complete", []))

    def test_checks_the_member_before_returning_a_child(self):
        def change_member(dest):
            digest = json.loads((dest / "digest.json").read_bytes())
            member = dest.parent / "blobs" / digest["children"][0]["sha"]
            self.assertEqual(member.read_bytes(), b"first")
            member.chmod(0o600)
            member.write_bytes(b"other")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("note.txt", "first")
        self.expect_rejected_output(buf.getvalue(), "zip", change_member)

    def test_failed_decode_retains_the_issue_without_returning_early_units_or_children(self):
        def failed(dest):
            path = dest / "digest.json"
            digest = json.loads(path.read_bytes())
            self.assertEqual(len(digest["children"]), 1)
            digest.update(stage="failed", issues=[{"code": "extraction_error"}])
            path.write_text(json.dumps(digest))

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("note.txt", "synthetic first member")
        result = self.changed_output(buf.getvalue(), "zip", failed)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["issues"], [{"code": "extraction_error"}])
        self.assertEqual((result["units"], result["children"], result["pages"]), ([], [], []))

    def test_native_count_and_byte_limits_still_apply_before_results_are_accepted(self):
        with patch.object(er, "MAX_UNITS", 1):
            self.assertEqual(len(self.run_file(b"one\n", "txt")["units"]), 1)
            self.expect_rejected_output(b"one\ntwo\n", "txt")
        with patch.object(er, "MAX_UNIT_BYTES", 8192):
            self.assertEqual(self.run_file(b"one\n", "txt")["status"], "complete")
            self.expect_rejected_output(b"x" * 8192, "txt")

    def test_image_wrapper_is_checked_before_storage_or_ocr(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow optional parser unavailable")
        source = io.BytesIO()
        with Image.new("RGB", (4, 4)) as image:
            image.save(source, "PNG")
        ocr = self.root / "ocr"
        ocr.mkdir(mode=0o700)

        def change_wrapper(dest):
            path = dest / "digest.json"
            digest = json.loads(path.read_bytes())
            if key == "missing":
                del digest["derived"]
            elif key == "file":
                pdf = dest.parent / "wrapped.pdf"
                pdf.chmod(0o600)
                pdf.write_bytes(pdf.read_bytes()[:-1])
            else:
                digest["derived"][key] = "0" * 64
            path.write_text(json.dumps(digest))

        for key in ("parent_sha256", "derived_sha256", "missing", "file"):
            with self.subTest(key=key), patch.object(er, "_ocr_pages", return_value=({}, 0, [1])) as pages:
                self.expect_rejected_output(
                    source.getvalue(), "png", change_wrapper, ocr_output_root=ocr,
                    ocr_tools=ocr_fixtures.TOOLS, tool_signature="stub-v1",
                )
                pages.assert_not_called()
                self.assertEqual(list(ocr.iterdir()), [])
    def test_inventory_routes_every_unfinished_format(self):
        rows=[{'sha256':'fixture','format':f} for f in ('png','msg','pdf','weird')]
        self.assertEqual(len(er.inventory(rows)),4)
        self.assertTrue(er.route('weird')['route'].startswith('decoder-needed:'))
    def test_low_value_only_proposed(self):
        self.assertEqual(er.route('png','inline_branding')['route'],'low-value-proposed')
        self.assertTrue(er.route('png','inline_branding')['review_required'])
    def test_plain_text_real_worker(self):
        import resource
        kinds = (resource.RLIMIT_CPU, resource.RLIMIT_FSIZE, resource.RLIMIT_NOFILE, resource.RLIMIT_NPROC)
        parent = {kind: resource.getrlimit(kind) for kind in kinds}
        with patch.object(er.subprocess, "Popen", wraps=subprocess.Popen) as launch:
            r=self.run_file(b'first line\nsecond line\n','txt')
        self.assertEqual(r['status'],'complete');self.assertEqual(len(r['units']),2)
        self.assertEqual(r['units'][1]['locator'],{'line':2})
        metadata = json.loads((Path(r["run_path"]) / "derived/digest.json").read_text())
        limits = metadata["effective_limits"]
        self.assertEqual(limits["nproc"], 0)
        self.assertEqual(limits["seconds"], 20)
        self.assertEqual(limits["cpu_seconds"], er.folder.inherited_limit(resource.RLIMIT_CPU, 20))
        self.assertEqual(limits["open_files"], er.folder.inherited_limit(resource.RLIMIT_NOFILE, 1024))
        self.assertEqual(limits["file_bytes"], er.folder.inherited_limit(resource.RLIMIT_FSIZE, er.MAX_UNIT_BYTES))
        self.assertEqual({kind: resource.getrlimit(kind) for kind in kinds}, parent)
        self.assertEqual(launch.call_count, 1)
        command = launch.call_args.args[0]
        settings = launch.call_args.kwargs
        dest = Path(r["run_path"]) / "derived"
        self.assertIn("-I", command[:command.index("_worker")])
        self.assertEqual(settings["cwd"], dest)
        self.assertTrue(settings["env"] == {"TMPDIR": str(dest)})
        self.assertEqual(settings["stdin"], subprocess.DEVNULL)
        self.assertTrue(settings["close_fds"])

    def test_parser_library_on_pythonpath_reaches_the_isolated_worker(self):
        # The records container puts Pillow on PYTHONPATH (work/pylib-pillow), which -I ignores in the child.
        library = self.root / "pylib"
        (library / "PIL").mkdir(parents=True)
        other = self.root / "no-parser"
        other.mkdir()
        path = ":".join([str(other), "relative/PIL", str(library), str(library)])
        with patch.dict(er.os.environ, {"PYTHONPATH": path}), \
                patch.object(er.subprocess, "Popen", wraps=subprocess.Popen) as launch:
            r = self.run_file(b"one line\n", "txt")
        self.assertEqual(r["status"], "complete", r["issues"])
        command = launch.call_args.args[0]
        self.assertEqual(command[command.index("_worker") + 8:], ["--library", str(library.resolve())])
        self.assertEqual(launch.call_args.kwargs["env"], {"TMPDIR": str(Path(r["run_path"]) / "derived")})

    def test_worker_puts_the_library_before_site_packages_and_refuses_a_bad_one(self):
        library = self.root / "pylib"
        library.mkdir()
        seen = []
        saved = sys.path[:]
        try:
            with patch.object(er, "_child", side_effect=lambda *a, **k: seen.append(sys.path[:])), \
                    patch.object(er.os, "umask"), \
                    patch.object(er.folder, "apply_resource_limit", return_value=1 << 30), \
                    patch.object(er.folder, "parser_process_limits", return_value={}):
                er._worker("in", "0" * 64, "png", "dest", "root", "--timeout", "20", "--library", str(library))
                for bad in ("relative", str(self.root / "missing")):
                    with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "parser library bound"):
                        er._worker("in", "0" * 64, "png", "dest", "root", "--library", bad)
        finally:
            sys.path[:] = saved
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1], str(library))
        self.assertEqual(seen[0][0], saved[0])

    def test_module_cli_runs_the_decoder_and_keeps_text_in_the_private_result(self):
        data = b"synthetic sample for the command line\n"
        source = self.root / "document name.txt"
        source.write_bytes(data)
        output = self.root / "private output"
        output.mkdir(mode=0o700)
        result = subprocess.run(
            [sys.executable, "-B", "-m", "campaign_tool.records.extraction_routes",
             "--source", str(source), "--sha256", hashlib.sha256(data).hexdigest(),
             "--output-root", str(output), "--format", "txt"],
            cwd=Path(er.__file__).resolve().parents[2], capture_output=True, text=True,
            check=True, timeout=30,
        )
        status = json.loads(result.stdout)
        self.assertEqual(status["status"], "complete", status.get("issues"))
        self.assertEqual(status["review_status"], "not_reviewed")
        self.assertNotIn(data.decode().strip(), result.stdout)
        self.assertNotIn(str(self.root), result.stdout)
        unit = output / status["run_id"] / "derived" / "units.jsonl"
        self.assertEqual(json.loads(unit.read_text())["text"], data.decode().strip())
        self.assertEqual(source.read_bytes(), data)

    def test_native_decoder_does_not_start_if_process_limit_fails(self):
        import resource

        def apply(kind, pair):
            if kind == resource.RLIMIT_NPROC:
                self.assertEqual(pair, (0, 0))
                raise OSError("process limit unavailable")

        args = ["routes", "_worker", "input", "sha", "png", "derived", "run"]
        with (
            patch.object(er.sys, "argv", args),
            patch.object(resource, "setrlimit", side_effect=apply),
            patch.object(er.os, "umask"),
            patch.object(er, "_child") as decode,
        ):
            with self.assertRaisesRegex(OSError, "process limit unavailable"):
                er.main()
            decode.assert_not_called()

    def test_csv_empty_redacted_and_na_preserved(self):
        r=self.run_file(b'reason,value\n,1\n[redacted],2\nn/a,3\n','csv')
        self.assertEqual(r['status'],'complete')
        states=[u['data']['presence'][0] for u in r['units'] if u['kind']=='csv_row']
        self.assertEqual(states,['empty','redacted_marker','present'])
    def test_docx_reuses_container_parser(self):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,'w') as z:
            z.writestr('[Content_Types].xml','<Types/>')
            z.writestr('word/document.xml','<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Synthetic paragraph</w:t></w:r></w:p></w:body></w:document>')
        r=self.run_file(buf.getvalue(),'docx');self.assertEqual(r['units'][0]['text'],'Synthetic paragraph')
    def test_unsafe_archive_member_never_preserved(self):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,'w') as z:z.writestr('../escape.txt','synthetic')
        r=self.run_file(buf.getvalue(),'zip');self.assertEqual(r['status'],'partial')
        self.assertEqual(r['children'],[])
    def test_missing_decoder_is_explicit(self):
        r=self.run_file(b'synthetic unsupported','unknown');self.assertEqual(r['status'],'blocked')
        self.assertEqual(r['issues'][0]['code'],'decoder_needed')
    def test_bad_hash_refused(self):
        p=self.root/'a.txt';p.write_bytes(b'fixture')
        with self.assertRaisesRegex(ValueError,'hash'):er.extract(p,'0'*64,self.root,'txt')
    def test_symlink_source_refused(self):
        p=self.root/'a.txt';p.write_bytes(b'fixture');s=self.root/'alias';s.symlink_to(p)
        with self.assertRaises(OSError):er.extract(s,hashlib.sha256(b'fixture').hexdigest(),self.root,'txt')
    def test_output_requires_private_directory(self):
        p=self.root/'a.txt';p.write_bytes(b'fixture');self.root.chmod(0o755)
        with self.assertRaises(ValueError):er.extract(p,hashlib.sha256(b'fixture').hexdigest(),self.root,'txt')
    def test_mixed_pages_and_missing_page_explicit(self):
        units=[{'locator':{'page':1},'text':'text','data':{}},{'locator':{'page':2},'text':'','data':{'ocr_needed':True}}]
        pages=er.page_manifest(units,3,'fixture-parser','1')
        self.assertEqual([p['status'] for p in pages],['ok','partial','blocked'])
        self.assertTrue(all(p['confidence'] is None and p['needs_visual_review'] for p in pages))
    def test_duplicate_page_not_double_coverage(self):
        with self.assertRaises(ValueError):er.page_manifest([{'locator':{'page':1}},{'locator':{'page':1}}],1)
    def test_ocr_text_still_requires_visual_check(self):
        receipt={'receipt_id':'a'*64,'receipt_sha256':'b'*64,'status':'ocr_text_unreviewed','blocked_reason':None,'confidence':97.0,'method_version':'tesseract 0.0-test'}
        r=er.page_manifest([{'locator':{'page':1},'text':'uncertain','data':{}}],1,'fixture','1',ocr_receipts={1:receipt})
        self.assertEqual(r[0]['status'],'partial');self.assertEqual(r[0]['reason'],'ocr_visual_review_required')
        self.assertEqual(r[0]['confidence'],97.0);self.assertTrue(r[0]['needs_visual_review'])
        self.assertEqual((r[0]['method'],r[0]['ocr_receipt_id'],r[0]['ocr_receipt_sha256']),('local-ocr-3','a'*64,'b'*64))
        blocked=dict(receipt,status='blocked',blocked_reason='no_text_after_ocr',confidence=None)
        r=er.page_manifest([],2,'fixture','1',ocr_receipts={2:blocked})
        self.assertEqual([(p['status'],p['reason']) for p in r],[('blocked','page_not_extracted'),('blocked','no_text_after_ocr')])
        with self.assertRaisesRegex(ValueError,'outside_denominator'):er.page_manifest([],1,'fixture','1',ocr_receipts={2:blocked})
    def test_png_dimensions(self):
        if importlib.util.find_spec("PIL") is None:
            self.skipTest("Pillow optional parser unavailable")
        def chunk(t,d):return struct.pack('!I',len(d))+t+d+struct.pack('!I',zlib.crc32(t+d)&0xffffffff)
        raw=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('!2I5B',1,1,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(b'\x00\xff\xff\xff'))+chunk(b'IEND',b'')
        r=self.run_file(raw,'png');self.assertEqual(r['status'],'complete');self.assertEqual(r['units'][0]['data']['width'],1)
    def test_blank_pdf_has_page_state(self):
        try:from pypdf import PdfWriter
        except ImportError:self.skipTest('pypdf optional parser unavailable')
        w=PdfWriter();w.add_blank_page(width=72,height=72);buf=io.BytesIO();w.write(buf)
        r=self.run_file(buf.getvalue(),'pdf');self.assertEqual(r['status'],'partial')
        self.assertEqual(len(r['pages']),1);self.assertEqual(r['pages'][0]['reason'],'ocr_needed_or_blank')
        self.assertIn('ocr_runtime_unconfigured',[i['code'] for i in r['issues']])
    def test_worker_timeout_is_accounted(self):
        import subprocess
        with patch.object(er,'run_bounded',side_effect=subprocess.TimeoutExpired('fixture',1)):
            r=self.run_file(b'text','txt')
        self.assertEqual(r['status'],'blocked');self.assertEqual(r['issues'][0]['code'],'extraction_timeout')
    def test_invalid_timeout_rejected(self):
        with self.assertRaises(ValueError):er.extract('unused','unused',self.root,timeout=True)

    def test_msg_decoded_attachment_preserved_with_locator(self):
        from tests.records import native_msg_fixtures as native
        if not native.available():self.skipTest("optional native MSG parser unavailable")
        data=b"Subject: Synthetic fixture\r\nContent-Type: text/plain\r\n\r\nSynthetic attachment\r\n"
        raw=native.message(attachment=data)
        result = self.run_file(raw, "msg")
        self.assertEqual(result["status"], "complete", result["issues"])
        metadata = json.loads((Path(result["run_path"]) / "derived/digest.json").read_text())
        self.assertLessEqual(metadata["effective_limits"]["file_bytes"], er.MAX_UNIT_BYTES)
        self.assertEqual(metadata["effective_limits"]["nproc"], 0)
        units, children = result["units"], result["children"]
        self.assertEqual((Path(result["run_path"]) / "blobs" / children[0]["sha"]).read_bytes(), data)
        self.assertEqual(children[0]["parent_sha"],hashlib.sha256(raw).hexdigest())
        self.assertIn("part",children[0]["locator"])
        self.assertTrue(any(u["data"].get("bytes_preserved") for u in units))
    def test_embedded_msg_not_falsely_called_original_bytes(self):
        from tests.records import native_msg_fixtures as native
        if not native.available():self.skipTest("optional native MSG parser unavailable")
        raw=native.message(embedded=True)
        (self.root/"blobs").mkdir()
        units,_,_,children=er._msg("synthetic",raw,self.root)
        self.assertEqual(children,[])
        item=next(u for u in units if u["kind"]=="msg_embedded_item")
        self.assertFalse(item["data"]["received_standalone_original"])
        self.assertTrue(item["data"]["bytes_preserved"])
        self.assertTrue(list((self.root/"native-items").iterdir()))

    def test_timeout_kills_entire_worker_group(self):
        import subprocess,signal
        from unittest.mock import Mock
        from campaign_tool.records.stage_timeout import StageTimeout

        for error in (subprocess.TimeoutExpired('fixture',1), StageTimeout()):
            with self.subTest(error=type(error).__name__):
                proc=Mock(pid=12345);proc.wait.side_effect=[error,-9]
                with patch.object(er.subprocess,'Popen',return_value=proc) as launch,patch.object(er.os,'killpg') as kill:
                    with self.assertRaises(type(error)):er.run_bounded(['fixture'],1,workdir=self.root)
                self.assertTrue(launch.call_args.kwargs['start_new_session'])
                self.assertEqual(launch.call_args.kwargs['stdout'],subprocess.DEVNULL)
                self.assertEqual(launch.call_args.kwargs['stderr'],subprocess.DEVNULL)
                kill.assert_called_once_with(12345,signal.SIGKILL)
                self.assertEqual(proc.wait.call_count,2)


class PerPageOCRTests(unittest.TestCase):
    """WP4 OCR goes only through extract.ocr per-page receipts."""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.root.chmod(0o700)
        try:self.raw=ocr_fixtures.mixed_pdf()
        except ImportError:self.skipTest('pypdf optional parser unavailable')
        self.sha=hashlib.sha256(self.raw).hexdigest()
        self.intake=self.root/'intake';(self.intake/'blobs').mkdir(parents=True,mode=0o700)
        (self.intake/'blobs'/self.sha).write_bytes(self.raw)
        self.ocr_root=self.root/'ocr';self.ocr_root.mkdir(mode=0o700)
    def tearDown(self):self.tmp.cleanup()
    def ocr_pages(self,pages=(2,),runner=None,attempt='initial'):
        results,_,pending=er._ocr_pages(self.sha,self.intake,self.ocr_root,pages,ocr_fixtures.TOOLS,'stub-v1',attempt,page_timeout=10,vision_timeout=10,runner=runner or ocr_fixtures.FakeOCRRunner())
        self.assertEqual(pending,[])
        return results
    def native(self):
        return [{'kind':'pdf_page','locator':{'page':1},'text':'Synthetic native text','data':{'ocr_needed':False,'visual_review':'not_done'}},
                {'kind':'pdf_page','locator':{'page':2},'text':'','data':{'ocr_needed':True,'visual_review':'not_done'}}]
    def test_reextraction_preserves_page_provenance_and_visual_hold(self):
        results=self.ocr_pages()
        self.assertEqual(set(results),{2})
        summary=results[2]['summary'];self.assertEqual(summary['status'],'visual_check_queued')
        self.assertEqual(results[2]['text'],'synthetic OCR text\n')
        final=self.ocr_root/self.sha/'page-000002'/summary['receipt_id']
        self.assertEqual(summary['receipt_sha256'],hashlib.sha256((final/'receipt.json').read_bytes()).hexdigest())
        units,pages,receipts=er.apply_ocr(self.native(),2,'legacy-intake:pdf','6.10.0',results)
        self.assertEqual(units[0],self.native()[0])
        self.assertEqual(units[1]['locator'],{'page':2});self.assertEqual(units[1]['text'],(final/'sidecar.txt').read_text())
        self.assertEqual(units[1]['data']['ocr_receipt_id'],summary['receipt_id'])
        row=pages[1]
        self.assertEqual((row['page_no'],row['method'],row['status'],row['reason'],row['confidence']),(2,'local-ocr-3','partial','ocr_visual_review_required',42.0))
        self.assertEqual((row['ocr_receipt_id'],row['ocr_receipt_sha256']),(summary['receipt_id'],summary['receipt_sha256']))
        self.assertEqual(row['derivative_sha256'],hashlib.sha256((final/'sidecar.txt').read_bytes()).hexdigest())
        self.assertNotIn('source_derivative_sha256',row)
        self.assertTrue(row['needs_visual_review'])
        self.assertEqual(receipts,[{'page':2,'receipt_id':summary['receipt_id'],'receipt_sha256':summary['receipt_sha256'],'status':'visual_check_queued'}])
        self.assertEqual(pages[0],er.page_manifest(self.native(),2,'legacy-intake:pdf','6.10.0')[0])
    def test_changed_ocr_page_count_rejected(self):
        with self.assertRaisesRegex(ValueError,'page selector'):self.ocr_pages(pages=(3,))
        with patch.object(er.page_ocr,'extract_image_only_pages',return_value=[]):
            with self.assertRaisesRegex(ValueError,'ocr_receipt_page_mismatch'):self.ocr_pages()
        results=self.ocr_pages()
        with self.assertRaisesRegex(ValueError,'outside_denominator'):er.apply_ocr(self.native(),1,'p','1',results)
    def test_decoder_failure_remains_blocked(self):
        def missing(command,**kwargs):raise FileNotFoundError(command[0])
        results=self.ocr_pages(runner=missing)
        self.assertIsNone(results[2]['text'])
        self.assertEqual(results[2]['summary']['blocked_reason'],'local_ocr_dependency_or_output_missing')
        units,pages,receipts=er.apply_ocr(self.native(),2,'legacy-intake:pdf','6.10.0',results)
        self.assertEqual(units,self.native())
        self.assertEqual((pages[1]['status'],pages[1]['reason'],pages[1]['confidence']),('blocked','local_ocr_dependency_or_output_missing',None))
        self.assertEqual(receipts[0]['status'],'blocked')
    def test_low_confidence_text_only_from_text_receipts(self):
        results=self.ocr_pages(runner=ocr_fixtures.FakeOCRRunner(text=''))
        self.assertIsNone(results[2]['text']);self.assertEqual(results[2]['summary']['blocked_reason'],'no_text_after_ocr')
    def run_extract(self,runner,**kwargs):
        source=self.root/'input.pdf';source.write_bytes(self.raw)
        out=self.root/'output';out.mkdir(mode=0o700,exist_ok=True)
        return er.extract(source,self.sha,out,'pdf',timeout=30,ocr_output_root=str(self.ocr_root),ocr_tools=ocr_fixtures.TOOLS,tool_signature='stub-v1',ocr_runner=runner,**kwargs)
    def test_extract_runs_per_page_ocr_only_on_non_ok_pages(self):
        runner=ocr_fixtures.FakeOCRRunner(confidence='97')
        r=self.run_extract(runner)
        self.assertEqual(runner.calls,['pdftoppm','tesseract'])
        self.assertEqual(r['status'],'partial');self.assertEqual(r['review_status'],'not_reviewed')
        self.assertNotIn('ocr_derivative_sha256',r);self.assertNotIn('ocr_derivative_path',r)
        self.assertEqual([x['page'] for x in r['ocr_receipts']],[2])
        self.assertEqual(r['ocr_receipts'][0]['status'],'ocr_text_unreviewed')
        self.assertEqual([p['status'] for p in r['pages']],['ok','partial'])
        self.assertEqual(r['pages'][1]['reason'],'ocr_visual_review_required')
        self.assertEqual(r['pages'][1]['confidence'],97.0)
        self.assertIn('ocr_visual_review_required',[i['code'] for i in r['issues']])
        run=Path(r['run_path'])
        self.assertFalse((run/'ocr.pdf').exists())
        merged=[json.loads(line) for line in (run/'ocr-derived'/'units.jsonl').read_text().splitlines()]
        self.assertEqual(merged,r['units'])
        self.assertEqual(json.loads((run/'ocr-derived'/'digest.json').read_text())['ocr_receipts'],r['ocr_receipts'])
        self.assertEqual(json.loads((run/'extraction.json').read_text())['ocr_receipts'],r['ocr_receipts'])
        self.assertNotIn('ocr_output_root',er.stdout_summary(r))
    def test_native_text_pages_keep_original_units(self):
        r=self.run_extract(ocr_fixtures.FakeOCRRunner())
        run=Path(r['run_path'])
        native=[json.loads(line) for line in (run/'derived'/'units.jsonl').read_text().splitlines()]
        native_pages=er.page_manifest(native,2,r['parser'],r['parser_version'])
        self.assertEqual(native_pages[0]['status'],'ok')
        self.assertIn('Synthetic native text',native[0]['text'])
        self.assertEqual(r['units'][0],native[0])
        self.assertEqual(r['pages'][0],native_pages[0])
        self.assertNotIn('ocr_receipt_id',r['pages'][0])
        self.assertEqual(r['units'][1]['text'],'synthetic OCR text\n')
        self.assertEqual(r['units'][1]['data']['method'],'local-ocr-3')
        self.assertEqual(r['pre_ocr']['page_count'],len(r['pages']))
        self.assertEqual(len(r['pages']),2)
    def test_ocr_batch_failure_keeps_native_results(self):
        with patch.object(er.page_ocr,'extract_image_only_pages',side_effect=RuntimeError('synthetic')):
            r=self.run_extract(ocr_fixtures.FakeOCRRunner())
        self.assertEqual(r['status'],'partial');self.assertNotIn('ocr_receipts',r)
        self.assertIn('ocr_failed',[i['code'] for i in r['issues']])
        self.assertEqual([p['status'] for p in r['pages']],['ok','partial'])
    def test_ocr_misconfiguration_rejected_before_extraction(self):
        source=self.root/'input.pdf';source.write_bytes(self.raw)
        out=self.root/'output';out.mkdir(mode=0o700)
        cases=[dict(ocr_output_root=str(self.ocr_root)),
               dict(ocr_output_root='relative',ocr_tools=ocr_fixtures.TOOLS,tool_signature='stub-v1'),
               dict(ocr_output_root=str(self.ocr_root),ocr_tools={**ocr_fixtures.TOOLS,'tesseract':{'path':'tesseract','version':'x'}},tool_signature='stub-v1'),
               dict(ocr_output_root=str(self.ocr_root),ocr_tools=ocr_fixtures.TOOLS,tool_signature='bad\nlabel')]
        for kwargs in cases:
            with self.subTest(kwargs=sorted(kwargs)),self.assertRaisesRegex(ValueError,'ocr_configuration'):
                er.extract(source,self.sha,out,'pdf',timeout=30,**kwargs)
        self.ocr_root.chmod(0o755)
        with self.assertRaisesRegex(ValueError,'ocr_configuration_invalid'):
            er.extract(source,self.sha,out,'pdf',timeout=30,ocr_output_root=str(self.ocr_root),ocr_tools=ocr_fixtures.TOOLS,tool_signature='stub-v1')
        self.assertEqual(list(out.iterdir()),[])

class ReadOutputTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
    def tearDown(self):self.tmp.cleanup()
    def output(self,count=1):
        dest=self.root/'derived';dest.mkdir()
        (dest/'digest.json').write_text(json.dumps({'stage':'complete','counts':{'pages_expected':count},'parser':'fixture-pdf','parser_version':'1'}))
        (dest/'units.jsonl').write_text(json.dumps({'kind':'pdf_page','locator':{'page':1},'text':'synthetic text','data':{}})+'\n')
        return dest
    def test_parser_metadata_bound(self):
        dest=self.output()
        with patch.object(er,'MAX_UNIT_BYTES',1):
            with self.assertRaisesRegex(ValueError,'metadata_byte_bound'):er._read_output(dest, '0' * 64, 'pdf')
    def test_each_image_frame_has_a_locator(self):
        import sys,types
        class Image:
            MAX_IMAGE_PIXELS=None
            n_frames=3;format='TIFF';size=(2,3)
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def seek(self,frame):pass
            def load(self):pass
        image=Image()
        module=types.SimpleNamespace(Image=types.SimpleNamespace(open=lambda _,formats:image))
        with patch.dict(sys.modules,{'PIL':module}):units,_,_=er._image(None,b'fixture')
        self.assertEqual([x['locator']['frame'] for x in units],[1,2,3])
        self.assertTrue(all(x['data']['visual_review']=='not_done' for x in units))

class MainOutputTests(unittest.TestCase):
    def test_main_stdout_omits_absolute_private_paths(self):
        import contextlib,sys
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);root.chmod(0o700);data=b'synthetic line\n'
            source=root/'input.txt';source.write_bytes(data);out=root/'output';out.mkdir(mode=0o700)
            real=er.extract
            def extract(*args,**kwargs):
                result=real(*args,**kwargs)
                result['ocr_output_root']=result['run_path']+'/private-ocr'
                return result
            argv=['extraction_routes','--source',str(source),'--sha256',hashlib.sha256(data).hexdigest(),'--output-root',str(out),'--format','txt']
            stream=io.StringIO()
            with patch.object(sys,'argv',argv),patch.object(er,'extract',side_effect=extract),contextlib.redirect_stdout(stream):er.main()
            printed=stream.getvalue();summary=json.loads(printed)
            self.assertNotIn(tmp,printed)
            self.assertFalse({'run_path','ocr_output_root','units','children'}&set(summary))
            self.assertEqual(summary['status'],'complete')
            self.assertEqual([p.name for p in out.iterdir()],[summary['run_id']])
