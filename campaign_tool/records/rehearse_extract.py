"""Stage 5 rehearsal: save one synthetic message, extract its text, and show the OCR wait.

The real ``Pipeline.ingest_inbox`` saves stdlib-built mail and the real ``run_stages`` extract stage reads it. No OCR
runs; network connects, mail tools and OCR tools are refused and counted while the stages run.
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import socket
import stat
import struct
import subprocess
import zlib
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from . import e2e_proof, native_extract, run_stages

STAGES = ("5",)
TITLE = "Save mail and extract its text"
STEP_NAMES = ("save_mail", "extract_text", "ocr_wait_is_explicit", "no_sends")
PHRASE = "Synthetic records response letter"
PDF_NAME = "response.pdf"
_RUNS = ("run_20260302T100000Z_aaaaaaaa", "run_20260302T100100Z_bbbbbbbb")
_OCR_TOOLS = ("pdftoppm", "tesseract")
_MAILERS = ("sendmail", "mail", "mailx", "msmtp", "ssmtp")


class _Failed(Exception):
    """A rehearsal check failed; the argument is its fixed UPPER_SNAKE code."""


def _pdf():
    stream = f"BT /F1 12 Tf 72 720 Td ({PHRASE}) Tj ET".encode("ascii")
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
               b"/Resources << /Font << /F1 5 0 R >> >> >>",
               b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    table = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return bytes(out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, table))


def _png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes((x * 31 + y * 7) % 256 for x in range(8)) for y in range(8))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def _mail(number, name, kind, data):
    message = EmailMessage()
    message["From"], message["To"] = "records@agency.example.invalid", "requests@campaign.example.invalid"
    message["Subject"], message["Date"] = "Synthetic records response", "Mon, 02 Mar 2026 10:00:00 +0000"
    message["Message-ID"] = f"<stage5-{number}@agency.example.invalid>"
    message.set_content("Synthetic cover note.")
    message.add_attachment(data, maintype=kind[0], subtype=kind[1], filename=name)
    message.set_boundary("stage5-boundary")  # fixed bytes, so repeat runs save the same hashes
    return bytes(message)


@contextlib.contextmanager
def _watch():
    """Refuse and count network connects, mail tools and OCR tools while the real stages run."""
    seen, popen = {"sent": [], "ocr": []}, subprocess.Popen

    class Watched(popen):
        def __init__(self, args, *rest, **options):
            words = os.fsdecode(args if isinstance(args, (str, bytes, os.PathLike)) else args[0]).split()
            name = Path(words[0]).name if words else ""
            seen["ocr" if name in _OCR_TOOLS else "sent"].extend([name] if name in _OCR_TOOLS + _MAILERS else [])
            super().__init__(args, *rest, **options)

    def blocked(*args, **options):
        seen["sent"].append("connect")
        raise OSError("blocked by the stage 5 rehearsal")

    with contextlib.ExitStack() as stack:
        for name in ("connect", "connect_ex"):
            stack.enter_context(mock.patch.object(socket.socket, name, blocked))
        stack.enter_context(mock.patch.object(subprocess, "Popen", Watched))
        yield seen


class _Rehearsal:
    def __init__(self, root, watch):
        self.root, self.project, self._watch = root, root / "project", watch
        self.processing, self.sha = self.project / "processing-v1", {}

    def _write(self, path, data):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=False)
        path.write_bytes(data)
        return path

    def _save(self, inbox, raw):
        """Save one message through the real pipeline; return its report entry."""
        from .run import Pipeline
        self._write(inbox / "00.eml", raw)
        report = Pipeline(self.processing).ingest_inbox(inbox)
        entries = report.get("preserved") or []
        if report.get("failures") or len(entries) != 1 or entries[0]["eml_sha256"] != hashlib.sha256(raw).hexdigest():
            raise _Failed("SAVE_MAIL_FAILED")
        return entries[0]

    def _extract(self, number):
        """Run the extract stage the way e2e_proof does; return its result line and per-document outcomes."""
        run_id, out = _RUNS[number], io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_stages.main(["extract", "--project", str(self.project), "--timeout", "120",
                                    "--run-id", run_id, "--require-sandbox"])
        lines = out.getvalue().strip().splitlines()
        line = json.loads(lines[0]) if len(lines) == 1 else {}
        if code != 0 or line.get("status") not in ("ok", "warn"):
            raise _Failed("EXTRACT_STAGE_FAILED")
        listing = self.processing / "runs" / f"extract-{native_extract.safe_run_name(run_id)}.json"
        documents = json.loads(listing.read_bytes())["documents"]
        result = self._write(self.root / f"stage-result-{number + 1}.json",
                             (json.dumps(line, sort_keys=True) + "\n").encode())
        return line, {d["original_sha256"]: d["outcome"] for d in documents}, [result, listing]

    def _extraction(self, sha):
        """The real extraction record (units, text file) for one original, or None."""
        for record in sorted(self.processing.glob("extract/*/extraction.json")):
            data = json.loads(record.read_bytes())
            if data.get("original_sha256") == sha:
                return record, data
        return None

    def save_mail(self):
        pdf = _pdf()
        raw = _mail(1, PDF_NAME, ("application", "pdf"), pdf)
        self.sha["pdf"] = hashlib.sha256(pdf).hexdigest()
        entry = self._save(self.root / "inbox", raw)
        saved = self.processing / "mail" / entry["eml_sha256"]
        files = sorted(saved.glob("*-" + PDF_NAME))
        if (len(files) != 1 or hashlib.sha256(files[0].read_bytes()).hexdigest() != self.sha["pdf"]
                or (saved / "message.eml").read_bytes() != raw or self.sha["pdf"] not in entry["documents"]):
            raise _Failed("SAVE_MAIL_FAILED")
        return [files[0], saved / "message.eml"]

    def extract_text(self):
        if native_extract.missing_parsers():
            raise _Failed("PARSER_MISSING")  # never a pass or a skip
        line, outcomes, outputs = self._extract(0)
        unfinished = {row["code"] for row in line.get("outcomes") or []}.intersection(e2e_proof.EXTRACT_UNFINISHED)
        if unfinished:
            raise _Failed("PARSER_MISSING" if "PARSER_MISSING" in unfinished else "EXTRACT_UNFINISHED")
        found = self._extraction(self.sha["pdf"])
        text = found[0].parent / "derived" / "text.txt" if found else Path(os.devnull)
        if (outcomes.get(self.sha["pdf"]) != native_extract.EXTRACTED or not found or not found[1].get("units")
                or PHRASE not in text.read_text(encoding="utf-8")):
            raise _Failed("PDF_NOT_EXTRACTED")
        return [*outputs, text]

    def ocr_wait_is_explicit(self):
        png = _png()
        self.sha["png"] = hashlib.sha256(png).hexdigest()
        self._save(self.root / "scan-inbox", _mail(2, "scan.png", ("image", "png"), png))
        line, outcomes, outputs = self._extract(1)
        if self._watch["ocr"]:
            raise _Failed("OCR_ATTEMPTED")
        held = self.processing / "runs" / f"extract-failures-{native_extract.safe_run_name(_RUNS[1])}.json"
        rows = [(d["original_sha256"], d["outcome"], d["disposition"]) for d in json.loads(held.read_bytes())["documents"]]
        extracted = sum(outcome == native_extract.EXTRACTED for outcome in outcomes.values())
        if (outcomes.get(self.sha["png"]) != native_extract.AWAITING_OCR
                or rows != [(self.sha["png"], native_extract.AWAITING_OCR, "hold")]
                or line["counts"]["output"] != extracted or self._extraction(self.sha["png"])):
            raise _Failed("OCR_WAIT_NOT_EXPLICIT")
        return [*outputs, held]

    def no_sends(self):
        attempts = {name + "_attempts": len(found) for name, found in self._watch.items()}
        if attempts["sent_attempts"]:
            raise _Failed("SEND_ATTEMPTED")
        return [self._write(self.root / "no-sends.json", (json.dumps(attempts, sort_keys=True) + "\n").encode())]


def _sandbox_root(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid()
            or any(path.iterdir())):
        raise ValueError("sandbox must be an empty owner-only directory")
    return path.resolve(strict=True)


def run(sandbox):
    """Run the ordered offline rehearsal in a caller-owned empty 0700 sandbox."""
    root = _sandbox_root(sandbox)
    result = {"stages": list(STAGES), "steps": [], "manual_steps": [], "codes": []}
    with _watch() as watch:
        rehearsal = _Rehearsal(root, watch)
        for directory in (root, rehearsal.project):
            directory.mkdir(mode=0o700, exist_ok=True)
            rehearsal._write(directory / run_stages.SANDBOX_MARKER, b"stage 5 rehearsal sandbox\n")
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
