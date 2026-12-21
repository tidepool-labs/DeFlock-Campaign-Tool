"""Bounded extraction routes and page accounting around the existing intake worker."""
import argparse
import hashlib
import importlib.metadata
import inspect
import io
import json
import os
import re
import signal
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

# The isolated child runs this file from its own output directory. Import
# the project alongside the script independently of the caller's directory.
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from campaign_tool.records.intake import folder
from campaign_tool.records import workbook_rows
from campaign_tool.records.extract import ocr as page_ocr
from campaign_tool.records.extract import vision as page_vision

VERSION = 'format-routes-1'
SUPPORTED = {'pdf','eml','csv','tsv','docx','xlsx','zip','txt','md','json','jsonl','xml','html','htm','log','rst','yaml','yml'}
IMAGES = {'png','jpg','jpeg','gif','tif','tiff','webp','bmp'}
# Pillow decoders tried for an image original, whatever its declared extension.
# The JPEG opener also returns MPO, the multi-picture variant cameras write; MPO
# has no opener of its own. Every other plugin (EPS, FPX, PSD, PPM and so on)
# refuses the file as unidentified.
IMAGE_FORMATS = ('PNG','JPEG','GIF','TIFF','WEBP','BMP')
MAX_UNITS = 100000
MAX_UNIT_BYTES = 64*1024*1024
OCR_METHOD = page_ocr.VERSION
OCR_TEXT_STATES = {'ocr_text_unreviewed','visual_check_queued'}
VISION_METHOD = page_vision.VERSION
VISION_TEXT_STATE = page_vision.TEXT_STATE

def route(form, role='original'):
    form=str(form).lower()
    if role in {'inline_branding','signature_image','duplicate_delivery'}:
        return {'route':'low-value-proposed','owner':'catalog','review_required':True}
    if form in IMAGES:
        return {'route':'image-direct-review','owner':'visual-review','review_required':True}
    if form == 'msg':
        return {'route':'decoder:msg','owner':'runtime','review_required':True}
    if form in SUPPORTED:
        return {'route':'extract:'+form,'owner':'runner','review_required':True}
    return {'route':'decoder-needed:'+form,'owner':'runtime','review_required':True}

def inventory(rows):
    if len(rows)>100000:raise ValueError('inventory bound')
    return [dict(original_sha256=r['sha256'],format=r.get('format','unknown'),**route(r.get('format','unknown'),r.get('role','original'))) for r in rows if r.get('extraction_status')!='complete']

def _version(name):
    try:return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:return 'unavailable'

def _private_directory(root):
    root=Path(root)
    if root.resolve()!=root or not root.is_dir():raise ValueError('output root must be a real directory')
    mode=root.stat()
    if mode.st_uid!=os.getuid() or stat.S_IMODE(mode.st_mode)&0o077:raise ValueError('private output root required')
    return root

def _capture(source, expected):
    with folder.secure_open(source) as stream:
        before=os.fstat(stream.fileno())
        if before.st_size>folder.LIMITS['source_bytes']:raise ValueError('source_size_limit')
        raw=stream.read(folder.LIMITS['source_bytes']+1);after=os.fstat(stream.fileno())
    if (before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_size,after.st_mtime_ns,after.st_ctime_ns):raise ValueError('source_changed')
    if hashlib.sha256(raw).hexdigest()!=expected:raise ValueError('source_hash_mismatch')
    return raw

def _receipt_bytes(value):
    return (json.dumps(value,sort_keys=True,ensure_ascii=True)+'\n').encode()


def _write(path, value):
    data=_receipt_bytes(value)
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'wb') as stream:stream.write(data)
    return hashlib.sha256(data).hexdigest()

def _image(source,raw):
    from PIL import Image
    Image.MAX_IMAGE_PIXELS=40000000
    units=[];total_pixels=0
    with Image.open(io.BytesIO(raw),formats=IMAGE_FORMATS) as image:
        frames=getattr(image,'n_frames',1);form=image.format
        if frames>1000:raise ValueError('image_resource_limit')
        for frame in range(frames):
            image.seek(frame);width,height=image.size
            total_pixels+=width*height
            if width*height>40000000 or total_pixels>160000000:raise ValueError('image_resource_limit')
            image.load()
            units.append({'kind':'image','locator':{'image':1,'frame':frame+1},'text':'','data':{'width':width,'height':height,'frames':frames,'format':form,'visual_review':'not_done'}})
    return units, 'pillow', _version('Pillow')

def image_pdf_wrapper(raw):
    """Deterministic single-frame D-E artifact; never a canonical child original."""
    from PIL import Image
    Image.MAX_IMAGE_PIXELS=40000000
    with Image.open(io.BytesIO(raw),formats=IMAGE_FORMATS) as image:
        if getattr(image,'n_frames',1)!=1:raise ValueError('image_multiframe_awaiting_ocr')
        if image.width*image.height>40000000:raise ValueError('image_resource_limit')
        image.load()
        with image.convert('RGB') as rgb:
            out=io.BytesIO()
            rgb.save(out,'PDF',resolution=72.0,title='image',author=None,
                     creationDate=time.gmtime(0),modDate=time.gmtime(0))
    pdf=out.getvalue()
    return pdf,{'schema':'image-pdf-wrapper-v1','parent_sha256':hashlib.sha256(raw).hexdigest(),
                'derived_sha256':hashlib.sha256(pdf).hexdigest(),'method':'pillow-pdf',
                'pillow_version':_version('Pillow'),'frame':1}


def _output_limits(form):
    """Use the decoder's tighter member limits for images and MSG."""
    limits = dict(folder.LIMITS, output_bytes=MAX_UNIT_BYTES)
    if form in IMAGES:
        limits["members"] = 0
    elif form == "msg":
        limits["members"] = min(100, limits["members"])
        limits["expanded_bytes"] = min(512 * 1024**2, limits["expanded_bytes"])
    return limits


def _msg(source,raw,root):
    from campaign_tool.records.intake import mail_wire
    limits = _output_limits("msg")
    plan=mail_wire.prepare(raw,"msg",max_total_bytes=limits["expanded_bytes"],
                           max_parts=min(1000,folder.LIMITS["members"]),
                           max_captures=limits["members"],max_depth=min(32,folder.LIMITS["depth"]))
    mail_wire.store(plan,root)
    mail_wire.store_native(plan,root)
    children=[{"sha":hashlib.sha256(c.payload).hexdigest(),"bytes":len(c.payload),
               "name":c.metadata.get("original_filename") or "attachment.bin",
               "locator":{"part":c.part,"wire_schema":mail_wire.SCHEMA},
               "relation":c.metadata["relation"],"parent_sha":c.parent_sha256,
               "format":c.metadata.get("format") or folder.fmt(c.metadata.get("original_filename") or "",c.payload[:16384],c.payload)}
              for c in plan.captures]
    return list(mail_wire.project_units(plan)),"extract-msg",_version("extract-msg"),children

def page_manifest(units, expected_pages=None, parser='unknown', parser_version='unknown', ocr_receipts=None):
    """Page rows for coverage accounting.

    ``ocr_receipts`` optionally maps page number -> verified per-page OCR receipt summary
    (receipt_id, receipt_sha256, status, blocked_reason, confidence, method_version).
    Such pages keep ``needs_visual_review`` and never count as ``ok``; the denominator is
    unchanged because receipts only annotate rows that already exist.
    """
    rows=[];seen=set()
    for unit in units:
        loc=unit.get('locator',{});page=loc.get('page')
        if page is None:continue
        if type(page)is not int or page<1 or page in seen:raise ValueError('invalid_or_duplicate_page_locator')
        seen.add(page);data=unit.get('data',{});text=unit.get('text','')
        blocked=bool(data.get('error'));needs=bool(data.get('ocr_needed')) or not str(text).strip()
        rows.append({'page_no':page,'method':parser,'method_version':parser_version,
                     'derivative_sha256':hashlib.sha256(str(text).encode()).hexdigest(),
                     'confidence':None,'needs_visual_review':True,
                     'status':'blocked' if blocked else 'partial' if needs else 'ok',
                     'reason':'page_error' if blocked else 'ocr_needed_or_blank' if needs else None})
    if expected_pages is not None:
        if type(expected_pages)is not int or expected_pages<0 or expected_pages>100000:raise ValueError('page_bound')
        if any(p>expected_pages for p in seen):raise ValueError('page_outside_denominator')
        for page in range(1,expected_pages+1):
            if page not in seen:rows.append({'page_no':page,'method':parser,'method_version':parser_version,'derivative_sha256':None,'confidence':None,'needs_visual_review':True,'status':'blocked','reason':'page_not_extracted'})
    rows=sorted(rows,key=lambda x:x['page_no'])
    if ocr_receipts:
        by_page={row['page_no']:row for row in rows}
        for page,receipt in sorted(ocr_receipts.items()):
            row=by_page.get(page)
            if row is None:raise ValueError('ocr_receipt_page_outside_denominator')
            state=receipt['status']
            row.update(method=OCR_METHOD,method_version=receipt['method_version'],needs_visual_review=True,
                       confidence=receipt['confidence'] if state in OCR_TEXT_STATES else None,
                       ocr_receipt_id=receipt['receipt_id'],ocr_receipt_sha256=receipt['receipt_sha256'],
                       engine='tesseract')
            if state in OCR_TEXT_STATES:row.update(status='partial',reason='ocr_visual_review_required')
            elif state=='blocked':row.update(status='blocked',reason=receipt['blocked_reason'])
            else:row.update(status='partial',reason='ocr_skipped_machine_text')
            vision=receipt.get('vision')
            if vision is not None:
                # engine names whose text (or disposition) the page carries: tesseract or the vision engine.
                row.update(vision_receipt_id=vision['receipt_id'],vision_receipt_sha256=vision['receipt_sha256'],
                           vision_status=vision['status'])
                if vision['status']==VISION_TEXT_STATE:
                    row.update(method=VISION_METHOD,method_version=vision['engine']+'/'+vision['model'],
                               confidence=None,engine=vision['engine'],status='partial',reason='ocr_visual_review_required')
                elif state not in OCR_TEXT_STATES:
                    row.update(engine=vision['engine'],status='blocked',reason=vision['blocked_reason'])
    return rows

def ocr_unit(page, receipt_id, receipt_sha256, text):
    """The unit carrying one page's OCR text; the text is the receipt's sidecar.txt."""
    return {'kind':'pdf_page','locator':{'page':page},'text':text,
            'data':{'method':OCR_METHOD,'engine':'tesseract','ocr_receipt_id':receipt_id,'ocr_receipt_sha256':receipt_sha256,'visual_review':'not_done'}}

def text_unit(page, summary, text):
    """The OCR text unit of one page: vision text when the fallback produced it, else Tesseract text."""
    vision=summary.get('vision')
    if vision is not None and vision['status']==VISION_TEXT_STATE:
        return {'kind':'pdf_page','locator':{'page':page},'text':text,
                'data':{'method':VISION_METHOD,'engine':vision['engine'],'ocr_receipt_id':summary['receipt_id'],
                        'ocr_receipt_sha256':summary['receipt_sha256'],'vision_receipt_id':vision['receipt_id'],
                        'vision_receipt_sha256':vision['receipt_sha256'],'visual_review':'not_done'}}
    return ocr_unit(page,summary['receipt_id'],summary['receipt_sha256'],text)

def merge_ocr_units(native_units, ocr_text_units):
    """Replace only the units of pages that received OCR text; every other unit is untouched.

    ``ocr_text_units`` maps page -> OCR unit. Pages without a native unit are appended in
    page order. Deterministic so enrollment can recompute it from bound artifacts.
    """
    merged=[];placed=set()
    for unit in native_units:
        page=unit.get('locator',{}).get('page') if isinstance(unit.get('locator'),dict) else None
        if type(page) is int and page in ocr_text_units:
            if page not in placed:merged.append(ocr_text_units[page]);placed.add(page)
            continue
        merged.append(unit)
    for page in sorted(set(ocr_text_units)-placed):merged.append(ocr_text_units[page])
    return merged

def ocr_summary(loaded):
    """Page-manifest view of a verified ``page_ocr.load_page_receipt`` result."""
    receipt=loaded['receipt']
    return {'receipt_id':receipt['receipt_id'],'receipt_sha256':loaded['receipt_sha256'],
            'status':receipt['status'],'blocked_reason':receipt['blocked_reason'],
            'confidence':receipt['confidence'],
            'method_version':receipt['tool_versions'].get('tesseract','unverified')}

def vision_summary(loaded):
    """Page-manifest view of a verified ``page_vision.load_vision_receipt`` result."""
    receipt=loaded['receipt']
    return {'receipt_id':receipt['receipt_id'],'receipt_sha256':loaded['receipt_sha256'],
            'status':receipt['status'],'blocked_reason':receipt['blocked_reason'],
            'engine':receipt['engine'],'model':receipt['model'],'base_receipt_id':receipt['base']['receipt_id']}

def page_text(summary, ocr_sidecar, vision_sidecar=None):
    """Text a page carries, or None: vision text supersedes Tesseract text only when produced."""
    vision=summary.get('vision')
    if vision is not None and vision['status']==VISION_TEXT_STATE:
        if vision_sidecar is None:raise ValueError('vision_receipt_text_missing')
        return vision_sidecar.decode('utf-8')
    if summary['status'] in OCR_TEXT_STATES:
        if ocr_sidecar is None:raise ValueError('ocr_receipt_text_missing')
        return ocr_sidecar.decode('utf-8')
    return None

def vision_entries(results):
    """Receipt entries for pages routed to the vision fallback (empty when none were)."""
    return [{'page':page,'receipt_id':r['summary']['vision']['receipt_id'],
             'receipt_sha256':r['summary']['vision']['receipt_sha256'],'status':r['summary']['vision']['status'],
             'engine':r['summary']['vision']['engine'],'base_receipt_id':r['summary']['receipt_id']}
            for page,r in sorted(results.items()) if r['summary'].get('vision') is not None]

def _child(source,sha,form,dest,root,wrap_image=False,*,limits=None,compact_xlsx=False):
    if form in IMAGES or form=='msg':
        raw=_capture(source,sha)
        if form in IMAGES:
            from PIL import Image
            try:units,parser,version=_image(source,raw);children=[]
            except (ValueError,Image.DecompressionBombError) as error:
                if str(error)=='image_resource_limit' or isinstance(error,Image.DecompressionBombError):
                    _write(dest/'failure.json',{'code':'image_resource_limit'})
                raise
        else:
            units,parser,version,children=_msg(source,raw,root)
        derived={}
        if form in IMAGES and wrap_image and len(units)==1:
            pdf,record=image_pdf_wrapper(raw)
            fd=os.open(root/'wrapped.pdf',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o400)
            with os.fdopen(fd,'wb') as stream:stream.write(pdf)
            units=[{'kind':'pdf_page','locator':{'page':1},'text':'','data':{'ocr_needed':True}}]
            parser='image-pdf-wrapper';derived={'derived':record}
        with folder.private_file(dest/'units.jsonl',exclusive=True) as stream:
            for unit in units:stream.write(json.dumps(unit,ensure_ascii=True,sort_keys=True)+'\n')
        issues=[{'code':'msg_attachment_bytes_not_preserved'}] if any(u['kind']=='msg_attachment' and not u['data']['bytes_preserved'] for u in units) else []
        metadata={'sha256':sha,'stage':'partial' if issues else 'complete','counts':{'units':len(units)},
                  'issues':issues,'children':children,'parser':parser,'parser_version':version,
                  'artifacts':{'units.jsonl':hashlib.sha256((dest/'units.jsonl').read_bytes()).hexdigest()},**derived}
        if limits is not None:
            metadata["effective_limits"] = limits
        if derived:
            metadata['stage']='partial'
            metadata['counts']['pages_expected']=1
            metadata['parser_components']={'Pillow':version}
        if form=='msg':
            metadata.update(parser='legacy-intake:msg',
                parser_components={'intake':folder.VERSION+'/'+folder.ENGINE_REVISION,
                                   'extract-msg':version,'olefile':_version('olefile')})
        _write(dest/'digest.json',metadata)
    else:
        options = {"native_xlsx": True, "compact_xlsx": compact_xlsx} if form == "xlsx" else {}
        folder.worker(Path(source),sha,form,dest,root,limits if limits is not None else dict(folder.LIMITS),0,**options)
        metadata=json.loads((dest/'digest.json').read_text())
        dependency={'pdf':'pypdf','xlsx':'openpyxl'}.get(form)
        metadata['parser_components']={'intake':folder.VERSION+'/'+folder.ENGINE_REVISION}
        if dependency:metadata['parser_components'][dependency]=_version(dependency)
        metadata['parser']='legacy-intake:'+form
        metadata['parser_version']=metadata['parser_components'].get(dependency,folder.VERSION+'/'+folder.ENGINE_REVISION)
        with folder.private_file(dest/'digest.json') as stream:
            stream.write(json.dumps(metadata,sort_keys=True,ensure_ascii=True)+'\n')

PARSER_PACKAGES = ("PIL", "pypdf", "openpyxl", "extract_msg", "olefile")


def parser_libraries():
    """PYTHONPATH directories that hold a parser package, in PYTHONPATH order.

    The isolated child (-I, environment TMPDIR only) ignores PYTHONPATH. A parser library the operator put on
    PYTHONPATH beside the engine (the records container's pylib-pillow) must reach the child explicitly, or the
    child decodes without it. Only absolute directories holding one of PARSER_PACKAGES are passed.
    """
    found = []
    for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep):
        if os.path.isabs(entry) and any(os.path.isdir(os.path.join(entry, name)) for name in PARSER_PACKAGES):
            path = os.path.realpath(entry)
            if path not in found:
                found.append(path)
    return found


def run_bounded(args, timeout, *, workdir):
    """Private diagnostics are discarded; timeout terminates the whole child group."""
    proc = subprocess.Popen(
        args, cwd=workdir, env={"TMPDIR": str(workdir)}, close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:os.killpg(proc.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        proc.wait()
        raise
    return proc

def _read_output(dest, expected_sha, form):
    """Use only the verified unit bytes, including for the page manifest."""
    limits = _output_limits(form)
    metadata = folder.read_worker_digest(dest, None, limits)
    if metadata == folder.failed_response(folder.OUTPUT_LIMIT):
        raise ValueError("metadata_byte_bound")
    if metadata["stage"] not in ("complete", "partial"):
        if metadata.get("sha256") != expected_sha:
            raise ValueError("invalid_parser_output")
        return dict(metadata, children=[], children_inventory_complete=False), [], []
    try:
        raw = folder.checked_worker_artifacts(
            dest.parent, dest, expected_sha, metadata, limits,
            has_text=form not in IMAGES and form != "msg",
        )
        units = []
        for line in io.BytesIO(raw):
            if len(units) >= MAX_UNITS:
                raise ValueError("unit_count_bound")
            unit = json.loads(line)
            if (not isinstance(unit, dict) or not isinstance(unit.get("locator"), dict)
                    or not isinstance(unit.get("data", {}), dict)):
                raise ValueError("invalid_unit")
            units.append(unit)
        count = metadata["counts"].get("units", 0)
        if type(count) is not int or count != len(units):
            raise ValueError("unit_count_mismatch")
        pages = page_manifest(units, metadata["counts"].get("pages_expected"),
                              metadata.get("parser", "unknown"), metadata.get("parser_version", "unknown"))
    except (KeyError, TypeError, RecursionError) as error:
        raise ValueError("invalid_parser_output") from error
    return metadata, units, pages


def _checked_wrapper(run, record, expected_sha):
    from campaign_tool.records.extraction_ledger import read_file

    if not isinstance(record, dict) or record.get("parent_sha256") != expected_sha:
        raise ValueError("image_wrapper_parent_mismatch")
    pdf = read_file(run / "wrapped.pdf", MAX_UNIT_BYTES)
    if hashlib.sha256(pdf).hexdigest() != record.get("derived_sha256"):
        raise ValueError("image_wrapper_derivation_mismatch")
    return pdf

def _page_result(ocr_root, pinned_sha, receipt, loaded, attempt_id, vision, vision_timeout, runner):
    """One page's result from its verified Tesseract receipt, running the vision fallback if eligible."""
    page=receipt['locator']['page']
    summary=ocr_summary(loaded)
    vision_sidecar=None
    if vision is not None and page_vision.needs_fallback(loaded['receipt']):
        published=page_vision.run_fallback(ocr_root,pinned_sha,page,receipt['receipt_id'],vision_adapter=vision,
                                           attempt_id=attempt_id,timeout=vision_timeout,runner=runner)
        seen=page_vision.load_vision_receipt(ocr_root,pinned_sha,page,published['receipt_id'])
        summary['vision']=vision_summary(seen)
        vision_sidecar=seen['sidecar']
    return {'summary':summary,'text':page_text(summary,loaded['sidecar'],vision_sidecar)}

def _ocr_pages(pinned_sha, intake_root, ocr_root, page_numbers, tools, tool_signature, attempt_id, *, timeout=180, runner=subprocess.run, vision=None, vision_timeout=None):
    """Per-page OCR (the only OCR path) for the given non-ok pages, without a document budget.

    Tesseract always runs first. With a vision adapter configured, a page whose Tesseract
    receipt is empty or low confidence (``page_vision.needs_fallback``) is sent to it once.
    ``timeout`` bounds each pdftoppm/tesseract child, ``vision_timeout`` (default ``timeout``)
    each vision child. Returns page -> {'summary': page-manifest receipt summary, 'text': page text or None}.
    """
    page_numbers=tuple(page_numbers)
    vision_timeout=timeout if vision_timeout is None else vision_timeout
    receipts=page_ocr.extract_image_only_pages(intake_root,pinned_sha,ocr_root,tool_signature=tool_signature,
        tools=tools,attempt_id=attempt_id,pages=page_numbers,timeout=timeout,runner=runner)
    if tuple(r['locator']['page'] for r in receipts)!=page_numbers:raise ValueError('ocr_receipt_page_mismatch')
    results={}
    for receipt in receipts:
        page=receipt['locator']['page']
        loaded=page_ocr.load_page_receipt(ocr_root,pinned_sha,page,receipt['receipt_id'])
        results[page]=_page_result(ocr_root,pinned_sha,receipt,loaded,attempt_id,vision,vision_timeout,runner)
    return results

# extract.ocr's receipt identity defaults (the routes never override them), read from its signature.
_OCR_DEFAULTS=inspect.signature(page_ocr.extract_image_only_pages).parameters
OCR_LANGUAGE=_OCR_DEFAULTS['language'].default
OCR_LOW_CONFIDENCE=_OCR_DEFAULTS['low_confidence'].default

def _ocr_receipt_published(ocr_root, pinned_sha, page, tool_signature, attempt_id):
    """True when a Tesseract receipt for this page's exact identity is already published.

    Such a page loads from disk and runs no child. The identity mirrors ``extract.ocr``
    (either fidelity-hold state; ``page_identity`` maps a legacy unresolved marker to its OCR
    successor). Should that identity ever change, this answers False and the
    page is charged its full allowance: conservative, never a shrunk timeout or an overrun.
    """
    page_dir=Path(ocr_root)/pinned_sha/f'page-{page:06d}'
    for held in (False,True):
        identity={'source_sha256':pinned_sha,'page':page,'version':page_ocr.VERSION,'tool_signature':tool_signature,
                  'attempt_id':attempt_id,'language':OCR_LANGUAGE,'low_confidence':OCR_LOW_CONFIDENCE,'fidelity_hold':held}
        identity=page_ocr.page_identity(page_dir,identity)
        if (page_dir/page_ocr._hash(page_ocr._json(identity))/'receipt.json').is_file():return True
    return False

def _vision_receipt_published(ocr_root, pinned_sha, page, loaded, vision, attempt_id):
    """True when the vision receipt bound to this Tesseract receipt is already published (``extract.vision`` identity)."""
    identity={'source_sha256':pinned_sha,'page':page,'version':page_vision.VERSION,
              'base_receipt_id':loaded['receipt']['receipt_id'],'base_receipt_sha256':loaded['receipt_sha256'],
              'engine':vision['engine'],'model':vision['model'],'adapter_signature':vision['signature'],'attempt_id':attempt_id}
    return (Path(ocr_root)/'vision'/pinned_sha/f'page-{page:06d}'/page_ocr._hash(page_ocr._json(identity))/'receipt.json').is_file()

def _ocr_pages_within_budget(pinned_sha, intake_root, ocr_root, page_numbers, tools, tool_signature, attempt_id, *, remaining, page_timeout, vision_timeout, runner=subprocess.run, vision=None):
    """Per-page OCR under a per-document wall-clock budget (``remaining()`` -> seconds left).

    Child timeouts are never shrunk to fit the budget: ``extract.ocr`` caches a blocked page
    receipt (e.g. ``local_ocr_timeout``) permanently, so a shortened child would turn a slow
    page into a lasting gap. Instead pages run one at a time, in order, and a page without a
    published receipt starts only when its full allowance fits the remaining budget:
    2 x ``page_timeout`` (pdftoppm + tesseract) plus ``vision_timeout`` with a vision adapter.
    A page whose Tesseract receipt is already published costs nothing; if it still needs an
    unpublished vision receipt it needs ``vision_timeout`` of budget.
    Returns ``(results, done, pending)``: ``done`` counts pages that received a new receipt in
    this call, ``pending`` lists the pages left without a result (empty when every page has one).
    """
    pages=tuple(page_numbers)
    allowance=2*page_timeout+(vision_timeout if vision is not None else 0)
    results={};done=0
    for index,page in enumerate(pages):
        published=_ocr_receipt_published(ocr_root,pinned_sha,page,tool_signature,attempt_id)
        if not published and remaining()<allowance:
            return results,done,list(pages[index:])
        receipts=page_ocr.extract_image_only_pages(intake_root,pinned_sha,ocr_root,tool_signature=tool_signature,
            tools=tools,attempt_id=attempt_id,pages=(page,),timeout=page_timeout,runner=runner)
        if tuple(r['locator']['page'] for r in receipts)!=(page,):raise ValueError('ocr_receipt_page_mismatch')
        receipt=receipts[0]
        loaded=page_ocr.load_page_receipt(ocr_root,pinned_sha,page,receipt['receipt_id'])
        new=not published
        if (published and vision is not None and page_vision.needs_fallback(loaded['receipt'])
                and not _vision_receipt_published(ocr_root,pinned_sha,page,loaded,vision,attempt_id)):
            if remaining()<vision_timeout:
                return results,done,list(pages[index:])
            new=True
        results[page]=_page_result(ocr_root,pinned_sha,receipt,loaded,attempt_id,vision,vision_timeout,runner)
        done+=new
    return results,done,[]

def apply_ocr(native_units, expected_pages, parser, parser_version, results):
    """Merge per-page OCR results onto native units/pages; native-text pages keep their units."""
    texts={page:text_unit(page,r['summary'],r['text']) for page,r in results.items() if r['text'] is not None}
    units=merge_ocr_units(native_units,texts)
    pages=page_manifest(units,expected_pages,parser,parser_version,ocr_receipts={page:r['summary'] for page,r in results.items()})
    receipts=[{'page':page,'receipt_id':r['summary']['receipt_id'],'receipt_sha256':r['summary']['receipt_sha256'],'status':r['summary']['status']} for page,r in sorted(results.items())]
    return units,pages,receipts

def _ocr_configuration(ocr_output_root, ocr_tools, tool_signature, vision=None):
    """None when OCR is not configured at all; otherwise a validated configuration."""
    if ocr_output_root is None and ocr_tools is None and tool_signature is None:
        if vision is not None:
            raise ValueError('ocr_configuration_incomplete: the vision fallback needs the Tesseract OCR configuration')
        return None
    if ocr_output_root is None or ocr_tools is None or tool_signature is None:
        raise ValueError('ocr_configuration_incomplete: ocr_output_root, ocr_tools and tool_signature are all required')
    root=Path(ocr_output_root)
    if not root.is_absolute():raise ValueError('ocr_configuration_invalid: ocr_output_root must be absolute')
    try:_private_directory(root)
    except (ValueError,OSError):raise ValueError('ocr_configuration_invalid: ocr_output_root must be an existing private directory') from None
    try:page_ocr._resolved_tools(ocr_tools)
    except ValueError as error:raise ValueError('ocr_configuration_invalid: '+str(error)) from None
    if not isinstance(tool_signature,str) or not re.fullmatch(r"[\w .+/-]{1,120}",tool_signature):
        raise ValueError('ocr_configuration_invalid: tool_signature must be an operator-pinned version label')
    if vision is not None:
        try:
            if not isinstance(vision,dict):raise ValueError('vision adapter must be a mapping')
            vision=page_vision.adapter(vision.get('argv'),vision.get('engine'),vision.get('model'),vision.get('signature'))
        except ValueError as error:raise ValueError('ocr_configuration_invalid: '+str(error)) from None
    return {'root':root,'tools':ocr_tools,'tool_signature':tool_signature,'vision':vision}

def extract(source,expected_sha,output_root,form=None,timeout=180,ocr_output_root=None,ocr_tools=None,tool_signature=None,ocr_attempt_id='initial',ocr_runner=subprocess.run,ocr_vision=None,*,document_budget=None,ocr_page_timeout=None,ocr_vision_timeout=None,clock=time.monotonic):
    """Parse one immutable input in a child process; never promote review stages.

    OCR runs only through ``extract.ocr`` per-page receipts, only for PDF pages that are
    not ``ok``; native-text pages keep their units and page rows unchanged. ``ocr_vision``
    optionally names a local vision adapter (``extract.vision.adapter``) that receives only
    pages Tesseract left empty or below the confidence threshold.

    ``timeout`` bounds the native parse child. ``ocr_page_timeout`` bounds each pdftoppm and
    tesseract child and ``ocr_vision_timeout`` each vision child (both default to ``timeout``).
    ``document_budget`` (seconds, measured with ``clock`` from the start of this call) is the
    per-document wall-clock budget: with it, OCR pages are admitted one at a time only when
    their full child allowance still fits (``_ocr_pages_within_budget``). When it runs out
    before every non-ok page has a receipt the result is ``blocked`` with an
    ``extraction_timeout`` issue carrying ``ocr_pages_done`` and ``ocr_pages_pending``; the
    page receipts already published stay in the OCR root and are reused by the next call.
    Without a budget (the default) every non-ok page is OCRed in one batch, as before.
    """
    started=clock()
    if type(timeout)is not int or not 1<=timeout<=600:raise ValueError('timeout bound')
    for value in (ocr_page_timeout,ocr_vision_timeout):
        if value is not None and (type(value)is not int or not 1<=value<=600):raise ValueError('ocr timeout bound')
    if document_budget is not None and (type(document_budget)is not int or not timeout<=document_budget<=86400):
        raise ValueError('document budget bound')
    ocr_config=_ocr_configuration(ocr_output_root,ocr_tools,tool_signature,ocr_vision)
    if not isinstance(ocr_attempt_id,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}",ocr_attempt_id):
        raise ValueError('ocr_configuration_invalid: ocr_attempt_id must be a safe label')
    root=_private_directory(output_root);raw=_capture(source,expected_sha)
    form=form or folder.fmt(str(source),raw[:16384],raw)
    run=Path(tempfile.mkdtemp(prefix='extract-',dir=root));os.chmod(run,0o700)
    dest=run/'derived';dest.mkdir(mode=0o700);(run/'blobs').mkdir(mode=0o700)
    pinned=run/'input';fd=os.open(pinned,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o400)
    with os.fdopen(fd,'wb') as stream:stream.write(raw)
    result={'schema':'format-extraction-v1','original_sha256':expected_sha,'route':route(form),'parser_adapter':VERSION,'status':'blocked','units':[],'pages':[],'issues':[],'review_status':'not_reviewed','original_changed':False,'run_path':str(run)}
    if form not in SUPPORTED|IMAGES|{'msg'}:
        result['issues']=[{'code':'decoder_needed','owner':'runtime'}]
    else:
        args = [
            sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
            "_worker", str(pinned), expected_sha, form, str(dest), str(run), "--timeout", str(timeout),
        ]
        for library in parser_libraries():args += ['--library', library]
        if form in IMAGES and ocr_config is not None:args.append('wrap-image')
        try:
            child=run_bounded(args, timeout, workdir=dest)
            output = _read_output(dest, expected_sha, form) if not child.returncode else None
            if form == "xlsx" and _workbook_retry_compact(child.returncode, output, result):
                # Do not extend the original parse deadline for the alternate representation.
                remaining = timeout - (clock() - started)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, timeout)
                child = run_bounded(args + ["--compact-xlsx"], remaining, workdir=dest)
                output = _read_output(dest, expected_sha, form) if not child.returncode else None
            if child.returncode:
                result['issues']=[{'code':'decoder_unavailable_or_failed','owner':'runtime','exit_code':child.returncode}]
                if form in IMAGES and (dest/'failure.json').is_file():
                    result['issues']=[{'code':'image_resource_limit','owner':'runtime'}]
                if form == "xlsx" and child.returncode == folder.OUTPUT_LIMIT_EXIT:
                    result['issues']=[{'code':workbook_rows.OUTPUT_BOUND,'owner':'runtime'}]
            elif output is not None:
                metadata, units, pages = output
                needs_wrapper = form in IMAGES and ocr_config is not None and len(units) == 1
                if needs_wrapper != ("derived" in metadata):
                    raise ValueError("image_wrapper_inventory_mismatch")
                wrapped = _checked_wrapper(run, metadata["derived"], expected_sha) if needs_wrapper else None
                result.update(status=metadata['stage'],units=units,pages=pages,issues=metadata.get('issues',[]),parser=metadata.get('parser','unknown'),parser_version=metadata.get('parser_version','unknown'),parser_components=metadata.get('parser_components',{}),children=metadata.get('children',[]))
                if wrapped is not None:
                    _run_image_ocr(result,run,metadata,wrapped,ocr_config,ocr_attempt_id,timeout,ocr_page_timeout,
                                   ocr_vision_timeout,document_budget,started,clock,ocr_runner)
                if form=='pdf' and any(p['status']!='ok' for p in pages):
                    result['status']='partial'
                    if ocr_config is None:
                        result['issues'].append({'code':'ocr_runtime_unconfigured','owner':'runtime'})
                    else:
                        limits={'page':timeout if ocr_page_timeout is None else ocr_page_timeout,
                                'vision':timeout if ocr_vision_timeout is None else ocr_vision_timeout,
                                'remaining':None if document_budget is None else (lambda:started+document_budget-clock())}
                        _run_page_ocr(result,run,raw,expected_sha,metadata,ocr_config,ocr_attempt_id,limits,ocr_runner)
        except subprocess.TimeoutExpired:
            result['status']='blocked';result['issues'].append({'code':'extraction_timeout','owner':'runtime'})
        except (ValueError,OSError,json.JSONDecodeError):
            result['status']='blocked';result['issues'].append({'code':'invalid_or_bounded_parser_output','owner':'runtime'})
    if form == "xlsx" and result['units'] and len(_receipt_bytes(result)) > workbook_rows.MAX_RECEIPT_BYTES:
        result.update(status='blocked', units=[], issues=[{'code':workbook_rows.OUTPUT_BOUND,'owner':'runtime'}])
    result['receipt_sha256']=_write(run/'extraction.json',result)
    return result


def _workbook_retry_compact(exit_code, output, result):
    if exit_code == folder.OUTPUT_LIMIT_EXIT:
        return True
    if not output:
        return False
    metadata, units, pages = output
    if not units or any(u['kind'] == workbook_rows.BLOCK for u in units):
        return False
    # Preserve every legacy representation that could pass enrollment, including on the exact byte boundary.
    from campaign_tool.records.extraction_ledger import MAX_UNIT
    legacy = dict(result, status=metadata['stage'], units=units, pages=pages, issues=metadata['issues'],
                  parser=metadata['parser'], parser_version=metadata['parser_version'],
                  parser_components=metadata['parser_components'], children=metadata['children'])
    return (any(len(folder.js(u)) + 1 > MAX_UNIT for u in units)
            or len(_receipt_bytes(legacy)) > workbook_rows.LEGACY_RECEIPT_BYTES)

def _run_image_ocr(result,run,metadata,pdf,config,attempt_id,timeout,page_timeout,vision_timeout,budget,started,clock,runner):
    from campaign_tool.records.extraction_ledger import store_blob,private_dir
    record=metadata['derived']
    intake=config['root']/'derived-pdf-v1';intake.mkdir(mode=0o700,exist_ok=True);private_dir(intake)
    blobs=intake/'blobs';blobs.mkdir(mode=0o700,exist_ok=True);private_dir(blobs)
    digest,_=store_blob(blobs,pdf)
    if digest!=record['derived_sha256']:raise ValueError('image_wrapper_derivation_mismatch')
    result.update(derived=record,route={'route':'extract:image-pdf-wrapper','owner':'runner','review_required':True})
    remaining=(lambda:float('inf')) if budget is None else (lambda:started+budget-clock())
    results,done,pending=_ocr_pages_within_budget(digest,intake,config['root'],[1],config['tools'],
        config['tool_signature'],attempt_id,remaining=remaining,page_timeout=page_timeout or timeout,
        vision_timeout=vision_timeout or timeout,runner=runner)
    result['status']='partial'
    if pending:
        result['status']='blocked'
        result['issues'].append({'code':'extraction_timeout','owner':'runtime','ocr_pages_done':done,'ocr_pages_pending':pending})
        return
    units,pages,receipts=apply_ocr(result['units'],1,result['parser'],result['parser_version'],results)
    output=run/'ocr-derived';output.mkdir(mode=0o700)
    with folder.private_file(output/'units.jsonl',exclusive=True) as stream:
        for unit in units:stream.write(json.dumps(unit,ensure_ascii=True,sort_keys=True)+'\n')
    _write(output/'digest.json',{**metadata,'ocr_receipts':receipts})
    result.update(units=units,pages=pages,ocr_receipts=receipts,ocr_output_root=str(config['root']),ocr_method=OCR_METHOD)
    result['issues'].append({'code':'ocr_visual_review_required','owner':'visual-review'})


def _run_page_ocr(result,run,raw,expected_sha,metadata,config,attempt_id,limits,runner):
    non_ok=[p['page_no'] for p in result['pages'] if p['status']!='ok']
    intake=run/'ocr-source';intake.mkdir(mode=0o700);(intake/'blobs').mkdir(mode=0o700)
    fd=os.open(intake/'blobs'/expected_sha,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o400)
    with os.fdopen(fd,'wb') as stream:stream.write(raw)
    pending=[];done=0
    try:
        if limits['remaining'] is None:
            results=_ocr_pages(expected_sha,intake,config['root'],non_ok,config['tools'],config['tool_signature'],attempt_id,
                               timeout=limits['page'],runner=runner,vision=config.get('vision'),vision_timeout=limits['vision'])
        else:
            results,done,pending=_ocr_pages_within_budget(expected_sha,intake,config['root'],non_ok,config['tools'],
                config['tool_signature'],attempt_id,remaining=limits['remaining'],page_timeout=limits['page'],
                vision_timeout=limits['vision'],runner=runner,vision=config.get('vision'))
    except Exception as error:  # bounded batch failure: native results stay partial
        result['issues'].append({'code':'ocr_failed','owner':'runtime','error_type':type(error).__name__})
        return
    if pending:
        # Document budget exhausted: nothing to enroll yet. Published page receipts are reused next call.
        result['status']='blocked'
        result['issues'].append({'code':'extraction_timeout','owner':'runtime','ocr_pages_done':done,'ocr_pages_pending':pending})
        return
    expected=metadata.get('counts',{}).get('pages_expected')
    units,pages,receipts=apply_ocr(result['units'],expected,result['parser'],result['parser_version'],results)
    visions=vision_entries(results)
    extra={'vision_receipts':visions} if visions else {}
    derived=run/'ocr-derived';derived.mkdir(mode=0o700)
    with folder.private_file(derived/'units.jsonl',exclusive=True) as stream:
        for unit in units:stream.write(json.dumps(unit,ensure_ascii=True,sort_keys=True)+'\n')
    _write(derived/'digest.json',{**metadata,'ocr_receipts':receipts,**extra})
    result['pre_ocr']={'status':result['status'],'unit_count':len(result['units']),'page_count':len(result['pages']),'issues':list(result['issues'])}
    result.update(units=units,pages=pages,status='partial',ocr_receipts=receipts,ocr_output_root=str(config['root']),ocr_method=OCR_METHOD,**extra)
    effective={p['page_no']:p for p in pages if p.get('ocr_receipt_id')}
    if any(p['reason']=='ocr_visual_review_required' for p in effective.values()):
        result['issues'].append({'code':'ocr_visual_review_required','owner':'visual-review'})
    blocked=[page for page,p in sorted(effective.items()) if p['status']=='blocked']
    if blocked:result['issues'].append({'code':'ocr_pages_blocked','owner':'runtime','pages':blocked})

def _worker(source, sha, form, dest, root, *options):
    """Apply the parent's timeout and the native file ceiling before decoding."""
    import resource

    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout", type=int, default=folder.LIMITS["seconds"])
    parser.add_argument("--library", action="append", default=[])
    parser.add_argument("--compact-xlsx", action="store_true")
    parser.add_argument("wrapper", nargs="?", choices=("wrap-image",))
    args = parser.parse_args(options)
    if not 1 <= args.timeout <= 600:
        raise ValueError("timeout bound")
    if not all(os.path.isabs(path) and os.path.isdir(path) for path in args.library):
        raise ValueError("parser library bound")
    # After the engine root and before site-packages, where PYTHONPATH would have put them.
    sys.path[1:1] = args.library
    os.umask(0o077)
    memory = folder.apply_resource_limit(resource.RLIMIT_AS, folder.LIMITS["memory_bytes"])
    # Native output files have a tighter ceiling than ordinary intake members.
    # The shared policy preserves this and any still lower inherited limits.
    folder.apply_resource_limit(resource.RLIMIT_FSIZE, MAX_UNIT_BYTES)
    limits = folder.parser_process_limits(
        form, dict(folder.LIMITS, seconds=args.timeout, memory_bytes=memory), apply=True,
    )
    try:
        # Keep the existing limit on each file; allow both verified projections to fit the total.
        _child(source, sha, form, Path(dest), Path(root), args.wrapper == "wrap-image", limits=limits,
               compact_xlsx=args.compact_xlsx)
    except folder.OutputLimitError:
        if form != "xlsx":
            raise
        raise SystemExit(folder.OUTPUT_LIMIT_EXIT) from None
    except OSError as error:
        import errno
        if form != "xlsx" or error.errno != errno.EFBIG:
            raise
        raise SystemExit(folder.OUTPUT_LIMIT_EXIT) from None


def main():
    if len(sys.argv)>1 and sys.argv[1]=='_worker':
        _worker(*sys.argv[2:])
        return
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source',required=True);p.add_argument('--sha256',required=True);p.add_argument('--output-root',required=True);p.add_argument('--format')
    p.add_argument('--ocr-output-root',help='private per-page OCR receipt root; enables OCR of non-ok PDF pages')
    p.add_argument('--ocr-tool-signature',help='operator-pinned OCR tool version label (required with --ocr-output-root)')
    p.add_argument('--ocr-attempt-id',default='initial')
    a=p.parse_args()
    tools=None
    if a.ocr_output_root or a.ocr_tool_signature:
        if not (a.ocr_output_root and a.ocr_tool_signature):p.error('--ocr-output-root and --ocr-tool-signature are required together')
        readiness=page_ocr.dependency_status()
        if not readiness['ready']:
            print(json.dumps({'status':'blocked','issues':[{'code':'ocr_runtime_unconfigured','owner':'runtime','missing':readiness['missing'],'version_unverified':readiness['version_unverified']}]}))
            raise SystemExit(2)
        tools=readiness['tools']
    r=extract(a.source,a.sha256,a.output_root,a.format,ocr_output_root=a.ocr_output_root,ocr_tools=tools,tool_signature=a.ocr_tool_signature,ocr_attempt_id=a.ocr_attempt_id)
    print(json.dumps(stdout_summary(r)))

PRIVATE_PATH_FIELDS = {'run_path','ocr_output_root'}
def stdout_summary(result):
    """Operator summary without units or absolute private paths; run_id is the run directory name under --output-root."""
    summary={k:v for k,v in result.items() if k not in {'units','children'}|PRIVATE_PATH_FIELDS}
    if result.get('run_path'):summary['run_id']=Path(result['run_path']).name
    return summary
if __name__=='__main__':main()
