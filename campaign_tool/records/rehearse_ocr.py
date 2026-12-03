"""Stage 6 rehearsal: OCR one image-only page with the REAL local tools and bind its verified receipt.

A synthetic message carries a two-page PDF: page 1 has a text layer, page 2 is an image-only scan of fictional
text (rendered by the real pdftoppm). The real ``Pipeline.ingest_inbox`` saves it and the real ``run_stages``
extract stage runs with ``--ocr`` (tesseract/pdftoppm resolved by ``run.local_ocr_tools``). The receipt is then
re-verified from the evidence CAS with ``ocr_closure.load_cas_page``. Missing OCR tools fail the first step
(OCR_TOOLS_MISSING), never a skip; the stage-5 OCR wait (AWAITING_OCR) is NOT stage-6 evidence. Network connects and
mail tools are refused and counted while the stages run. Everything stays in a caller-owned 0700 sandbox.
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import socket
import sqlite3
import subprocess
import tempfile
import zlib
from pathlib import Path
from unittest import mock

from . import native_extract, ocr_closure, run_stages
from .rehearse_extract import _Failed, _mail, _sandbox_root

STAGES = ("6",)
TITLE = "OCR an image-only page and bind its receipt"
STEP_NAMES = ("tools_ready", "save_mail", "ocr_page_bound", "native_page_not_counted_as_ocr", "no_sends")
NATIVE = "Synthetic native page one"
SCANNED = "REHEARSAL SCAN SIX"  # fictional words tesseract must read back from the raster
PDF_NAME = "scan-response.pdf"
_RUN = "run_20260302T110000Z_cccccccc"
_MAILERS = ("sendmail", "mail", "mailx", "msmtp", "ssmtp")


def _pdf(objects):
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    table = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return bytes(out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, table))


def _stream(header, data):
    return b"<< " + header + b" /Length %d >>\nstream\n" % len(data) + data + b"\nendstream"


_FONT = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"


def _text_page(text, size):
    return _stream(b"", b"BT /F1 %d Tf 60 600 Td (%s) Tj ET" % (size, text.encode("ascii")))


def _native_pdf(text, size):
    return _pdf([b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                 b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> "
                 b"/Contents 4 0 R >>", _text_page(text, size), _FONT])


def _raster(pdftoppm, workdir):
    """Render the fictional words with the real pdftoppm; return (width, height, 8-bit gray bytes)."""
    source = workdir / "words.pdf"
    source.write_bytes(_native_pdf(SCANNED, 40))
    base = workdir / "raster"
    subprocess.run([pdftoppm, "-r", "150", "-gray", "-f", "1", "-l", "1", "-singlefile", str(source), str(base)],
                   check=True, timeout=60, capture_output=True)
    raw = Path(str(base) + ".pgm").read_bytes()
    fields, position = [], 0
    while len(fields) < 4:  # P5 width height maxval
        while raw[position:position + 1].isspace():
            position += 1
        start = position
        while not raw[position:position + 1].isspace():
            position += 1
        fields.append(raw[start:position])
    if fields[0] != b"P5" or fields[3] != b"255":
        raise _Failed("SCAN_RENDER_FAILED")
    width, height = int(fields[1]), int(fields[2])
    return width, height, raw[position + 1:position + 1 + width * height]


def _mixed_pdf(width, height, gray):
    """Page 1: text layer. Page 2: the same-size page drawn only from the grayscale image (no text layer)."""
    w_pt, h_pt = width * 72 / 150, height * 72 / 150
    return _pdf([b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>",
                 b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 8 0 R >> >> "
                 b"/Contents 4 0 R >>", _text_page(NATIVE, 18),
                 b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.2f %.2f] /Resources << /XObject << /Im0 7 0 R >> >> "
                 b"/Contents 6 0 R >>" % (w_pt, h_pt),
                 _stream(b"", b"q %.2f 0 0 %.2f 0 0 cm /Im0 Do Q" % (w_pt, h_pt)),
                 _stream(b"/Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceGray "
                         b"/BitsPerComponent 8 /Filter /FlateDecode" % (width, height), zlib.compress(gray)),
                 _FONT])


@contextlib.contextmanager
def _watch():
    """Refuse and count network connects and mail tools while the real stages run (OCR tools are allowed)."""
    seen, popen = {"sent": []}, subprocess.Popen

    class Watched(popen):
        def __init__(self, args, *rest, **options):
            words = os.fsdecode(args if isinstance(args, (str, bytes, os.PathLike)) else args[0]).split()
            name = Path(words[0]).name if words else ""
            if name in _MAILERS:
                seen["sent"].append(name)
                raise OSError("blocked by the stage 6 rehearsal")
            super().__init__(args, *rest, **options)

    def blocked(*args, **options):
        seen["sent"].append("connect")
        raise OSError("blocked by the stage 6 rehearsal")

    with contextlib.ExitStack() as stack:
        for name in ("connect", "connect_ex"):
            stack.enter_context(mock.patch.object(socket.socket, name, blocked))
        stack.enter_context(mock.patch.object(subprocess, "Popen", Watched))
        yield seen


class _Rehearsal:
    def __init__(self, root, watch):
        self.root, self.project, self._watch = root, root / "project", watch
        self.processing, self.sha, self.tools, self.bound = self.project / "processing-v1", {}, None, None

    def _write(self, path, data):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=False)
        path.write_bytes(data)
        return path

    def tools_ready(self):
        from .run import local_ocr_tools
        tools, signature = local_ocr_tools()
        if tools is None:
            raise _Failed("OCR_TOOLS_MISSING")  # never a pass or a skip
        self.tools = tools
        versions = {name: tools[name].get("version") for name in sorted(tools)}
        return [self._write(self.root / "ocr-tools.json",
                            (json.dumps({"signature": signature, "versions": versions}, sort_keys=True) + "\n").encode())]

    def save_mail(self):
        from .run import Pipeline
        with tempfile.TemporaryDirectory(dir=self.root) as scratch:
            pdf = _mixed_pdf(*_raster(self.tools["pdftoppm"]["path"], Path(scratch)))
        raw = _mail(6, PDF_NAME, ("application", "pdf"), pdf)
        self.sha["pdf"] = hashlib.sha256(pdf).hexdigest()
        self._write(self.root / "inbox" / "00.eml", raw)
        report = Pipeline(self.processing).ingest_inbox(self.root / "inbox")
        entries = report.get("preserved") or []
        if report.get("failures") or len(entries) != 1 or self.sha["pdf"] not in entries[0]["documents"]:
            raise _Failed("SAVE_MAIL_FAILED")
        saved = self.processing / "mail" / entries[0]["eml_sha256"]
        files = sorted(saved.glob("*-" + PDF_NAME))
        if len(files) != 1 or hashlib.sha256(files[0].read_bytes()).hexdigest() != self.sha["pdf"]:
            raise _Failed("SAVE_MAIL_FAILED")
        return [files[0], saved / "message.eml"]

    def ocr_page_bound(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            # The live plan's OCR shape (LIVE.json: --document-timeout 1200 --ocr-page-timeout 180), scaled down: a page
            # starts only when 2 x page timeout fits the document budget, so the default 120 s budget would never OCR.
            code = run_stages.main(["extract", "--project", str(self.project), "--timeout", "600", "--run-id", _RUN,
                                    "--require-sandbox", "--document-timeout", "300", "--ocr-page-timeout", "120",
                                    "--ocr"])
        lines = out.getvalue().strip().splitlines()
        line = json.loads(lines[0]) if len(lines) == 1 else {}
        if code != 0 or line.get("status") not in ("ok", "warn"):
            raise _Failed("EXTRACT_STAGE_FAILED")
        listing = self.processing / "runs" / f"extract-{native_extract.safe_run_name(_RUN)}.json"
        outcomes = {d["original_sha256"]: d["outcome"] for d in json.loads(listing.read_bytes())["documents"]}
        if outcomes.get(self.sha["pdf"]) != native_extract.EXTRACTED:
            raise _Failed("OCR_DOCUMENT_NOT_EXTRACTED")
        uri = "file:" + str(self.processing / "ledger.sqlite") + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as con:
            rows = con.execute("SELECT manifest_json FROM extraction_adapter_imports WHERE original_sha256=?",
                               (self.sha["pdf"],)).fetchall()
        if len(rows) != 1:
            raise _Failed("OCR_RECEIPT_UNBOUND")
        manifest = json.loads(rows[0][0])
        receipts = sorted(name.split(":", 1)[1] for name in manifest["artifacts"] if name.startswith("ocr_receipt:"))
        if manifest.get("ocr_closure_version") != ocr_closure.VERSION or not receipts:
            raise _Failed("OCR_RECEIPT_UNBOUND")
        evidence = self.processing / "artifacts" / "evidence"
        pages, texts = {}, []
        for receipt_id in receipts:
            artifacts = {}
            for name, ref in manifest["artifacts"].items():
                if name == "ocr_receipt:" + receipt_id or name.startswith("ocr_asset:" + receipt_id + ":"):
                    blob = (evidence / ref["sha256"]).read_bytes()
                    if hashlib.sha256(blob).hexdigest() != ref["sha256"]:
                        raise _Failed("OCR_RECEIPT_UNVERIFIED")
                    artifacts[name] = blob
            try:
                page = json.loads(artifacts["ocr_receipt:" + receipt_id])["locator"]["page"]
                loaded = ocr_closure.load_cas_page(artifacts, self.sha["pdf"], page, receipt_id,
                                                   scratch_root=str(self.root))
            except (ValueError, KeyError, TypeError, OSError):
                raise _Failed("OCR_RECEIPT_UNVERIFIED") from None
            pages[page] = receipt_id
            texts.append((loaded.get("sidecar") or b"").decode("utf-8", "replace"))
        words = " ".join(" ".join(texts).upper().split())
        if sorted(pages) != [2] or SCANNED not in words:
            raise _Failed("OCR_TEXT_NOT_READ")
        self.bound = {"manifest": manifest, "pages": pages}
        result = self._write(self.root / "ocr-bound.json", (json.dumps(
            {"run_id": _RUN, "original_sha256": self.sha["pdf"], "ocr_pages": sorted(pages),
             "receipt_ids": sorted(pages.values()), "line": line}, sort_keys=True) + "\n").encode())
        return [result, listing]

    def native_page_not_counted_as_ocr(self):
        if self.bound is None:
            raise _Failed("OCR_RECEIPT_UNBOUND")
        methods = {page["page_no"]: page["method"] for page in self.bound["manifest"]["pages"]}
        native = methods.get(1, "")
        if sorted(methods) != [1, 2] or native.startswith("local-ocr") or not methods[2].startswith("local-ocr"):
            raise _Failed("NATIVE_PAGE_COUNTED_AS_OCR")
        return [self._write(self.root / "page-methods.json",
                            (json.dumps({str(k): v for k, v in sorted(methods.items())}, sort_keys=True) + "\n").encode())]

    def no_sends(self):
        attempts = {"sent_attempts": len(self._watch["sent"])}
        if attempts["sent_attempts"]:
            raise _Failed("SEND_ATTEMPTED")
        return [self._write(self.root / "no-sends.json", (json.dumps(attempts, sort_keys=True) + "\n").encode())]


def run(sandbox):
    """Run the ordered rehearsal in a caller-owned empty 0700 sandbox."""
    root = _sandbox_root(sandbox)
    result = {"stages": list(STAGES), "steps": [], "manual_steps": [], "codes": []}
    with _watch() as watch:
        rehearsal = _Rehearsal(root, watch)
        for directory in (root, rehearsal.project):
            directory.mkdir(mode=0o700, exist_ok=True)
            rehearsal._write(directory / run_stages.SANDBOX_MARKER, b"stage 6 rehearsal sandbox\n")
        for name in STEP_NAMES:
            try:
                outputs = [{"path": path.relative_to(root).as_posix(), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                           for path in getattr(rehearsal, name)()]
                code = "OK"
            except _Failed as failed:
                outputs, code = [], failed.args[0]
            except Exception:  # noqa: BLE001 - a crash is a coded step failure, never a pass
                outputs, code = [], f"{name.upper()}_FAILED"
            result["steps"].append({"name": name, "code": code, "outputs": outputs})
            if code != "OK":
                result["codes"].append(code)
                break
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sandbox", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        args.sandbox.mkdir(mode=0o700, exist_ok=True)
        result = run(args.sandbox)
    except (OSError, ValueError):
        parser.error("--sandbox must name an absent or empty owner-only directory")
    print(json.dumps(result))
    return int(bool(result["manual_steps"] or any(step["code"] != "OK" for step in result["steps"])))


if __name__ == "__main__":
    raise SystemExit(main())
