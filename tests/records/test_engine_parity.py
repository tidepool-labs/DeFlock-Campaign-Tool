"""The whole records run on one small synthetic project, twice, compared with a stored result.

A change that is meant to keep behaviour leaves tests/records/engine_parity.txt as it is. A change that is meant to alter
the result writes it again and shows the difference in the same pull request:

    python3 -B -m tests.records.test_engine_parity --write

Values that differ from run to run are masked by field name (VARIES, "table field" where only that table's varies), never
by what they look like. A new time or id in the output therefore fails the test until somebody names it here. Hashes are cut
to eight characters: enough to see a change, and the secret scan does not take them for keys. No network, mailbox, model or
OCR tool is used.
"""
import base64
import contextlib
import difflib
from email import message_from_bytes, policy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

from campaign_tool.records import mail_adoption, run_orchestrator, run_stages
from campaign_tool.records.portal.https_transport import StdlibHTTPS
from campaign_tool.records.run import Pipeline
from tests.records import test_export_bridge
from tests.records.ocr_stage_fixtures import _pdf, _stream, native_text_pdf
from tests.records.test_mail_adoption import write_private
from tests.test_records_portal import HOST, FakeTransport, response
from tests.test_records_run_stages import synthetic_approval

STORED = Path(__file__).with_name("engine_parity.txt")
RUNS = ("run_20260105T120000Z_00000001", "run_20260106T120000Z_00000002")
STAGES = "campaign_tool.records.run_stages"
PORTAL_FETCH = {"apply": True, "max_items": 5, "max_bytes_total": 256 * 1024 * 1024}
LEDGER = ("originals", "occurrences", "receipts", "stage_state", "alerts")
VARIES = frozenset((
    # the clock
    "acquired_at", "as_of", "created_at_tz", "duration_seconds", "fetched_at", "finished_at", "first_seen", "first_seen_at", "last_seen",
    "received_at", "received_date", "updated_at",
    # random ids, and hashes of content that holds one of these or the clock
    "run_id", "receipt_sha256", "receipts extract", "receipts locators", "receipts path", "receipts preserve", "receipts sha256",
    "comparison_sha256", "received_items_sha256", "register_sha256", "gap-proposals.json", "received-items.json"))
TEXT = native_text_pdf(["Synthetic ALPR policy", "Images are kept for 30 days."])
SCAN = _pdf([b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
             b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 40 40] /Resources << /XObject << /Im0 5 0 R >> >> /Contents 4 0 R >>",
             _stream(b"", b"q 40 0 0 40 0 0 cm /Im0 Do Q"),
             _stream(b"/Type /XObject /Subtype /Image /Width 8 /Height 8 /ColorSpace /DeviceGray /BitsPerComponent 8", bytes(range(64)))])
DAMAGED = b"%PDF-1.4\nSynthetic damaged document\n%%EOF\n"


def mail(number, html, files):
    """One message as bytes, written by hand so that no Python version folds or encodes it differently."""
    parts = ['Content-Type: multipart/alternative; boundary="body"\r\n\r\n--body\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n'
             "Synthetic reply %d.\r\n--body\r\nContent-Type: text/html; charset=utf-8\r\n\r\n%s\r\n--body--\r\n" % (number, html)]
    parts += ['Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\nContent-Disposition: attachment; filename="%s"\r\n\r\n%s\r\n'
              % (name, base64.b64encode(data).decode()) for name, data in files]
    head = ("From: records@agency.example.invalid\r\nTo: organizer@campaign.example.invalid\r\nSubject: Synthetic reply %d\r\n"
            "Date: Fri, 02 Jan 2026 03:04:0%d +0000\r\nMessage-ID: <parity-%d@agency.example.invalid>\r\nMIME-Version: 1.0\r\n"
            "Content-Type: multipart/mixed; boundary=\"parity\"\r\n\r\n" % (number, number, number))
    return (head + "".join("--parity\r\n" + part for part in parts) + "--parity--\r\n").encode()


class Project:
    """A records project as the engine finds it: saved mail, an empty ledger and an adoption setting."""

    def __init__(self, base):
        self.base = Path(base).resolve()
        self.root = self.base / "project"
        self.root.mkdir(mode=0o700)
        self.processing = Pipeline(self.root / "processing-v1").root.path
        (self.root / "portal-queue-v1").mkdir(mode=0o700)
        self.export = self.root / "mail-history"
        self.export.mkdir(mode=0o700)
        write_private(self.export / "SYNC-STATUS.json", b'{"status": "ok"}')
        self.adoption = self.base / "adoption.json"
        write_private(self.adoption, json.dumps({"schema": mail_adoption.CONFIG_SCHEMA, "source": "mail-history",
                                                 "adoption": "enabled", "disable_marker_sha256": None}).encode())

    def receive(self, number, html, files):
        raw = mail(number, html, files)
        message = message_from_bytes(raw, policy=policy.default)
        with mock.patch.object(test_export_bridge, "synthetic_message", lambda *_: (message, raw)):
            test_export_bridge.legacy_export(self.export, uid=number)

    def run(self, run_id):
        """One run through the orchestrator. The stages are the real ones, called in this process so that the portal
        gets a synthetic permission and a synthetic answer; adoption and extraction start their own children."""
        def stage(name, *extra, on_fail="stop"):
            return {"name": name, "timeout_seconds": 120, "on_fail": on_fail,
                    "argv": [sys.executable, "-B", "-m", STAGES, name, "--project", str(self.root), "--timeout", "110",
                             "--run-id", "{run_id}", *extra]}
        config = run_orchestrator.validate_target_config({
            "target_config_version": 1, "target": "PARITY", "mode": "live", "portal": {"fetch": PORTAL_FETCH}, "stages": [
                stage("sync"), stage("delta"), stage("adoption", "--config", str(self.adoption), on_fail="continue"),
                stage("portal", "--approval-file", "/synthetic", "--portal-egress-file", "/synthetic", on_fail="continue"),
                stage("extract", "--catalog-new-adoptions"), stage("digest_gates"), stage("outputs")]})

        def in_process(argv, timeout, schema, work_dir, env):
            out = io.StringIO()
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
                run_stages.main(argv[argv.index(STAGES) + 1:])
            line = run_orchestrator.parse_stage_result(out.getvalue().encode(), schema)
            assert line is not None, out.getvalue()
            return line["status"], dict(line["counts"]), line.get("error_code"), line, 0.0
        egress = mock.Mock(allows=lambda host, now: host == HOST)
        transport = FakeTransport(response(native_text_pdf(["Synthetic portal document"])))
        report = self.base / (run_id + ".json")
        with mock.patch.object(run_orchestrator, "run_stage", in_process), \
                mock.patch("campaign_tool.records.portal.policy.load_approval", synthetic_approval), \
                mock.patch("campaign_tool.records.portal.download.load_approval", synthetic_approval), \
                mock.patch("campaign_tool.records.portal.download.load_egress", lambda path: egress), \
                mock.patch.object(StdlibHTTPS, "open", lambda _, url, *, timeout: transport.open(url, timeout=timeout)):
            code = run_orchestrator.execute(config, run_id, "test", "2026-01-05T12:00:00Z", time.time() + 900, report, self.base)
        return code, json.loads(report.read_text(encoding="utf-8"))


def tables(project):
    """{table: rows} of the evidence ledger, JSON columns as data."""
    with contextlib.closing(sqlite3.connect((project.processing / "ledger.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: [{key: decoded(row[key]) for key in row.keys()} for row in db.execute('SELECT * FROM "%s"' % name)] for name in names}


def decoded(value):
    """JSON text as data, so that its fields can be masked by name."""
    if isinstance(value, str) and value[:1] in ("{", "["):
        with contextlib.suppress(ValueError):
            return json.loads(value)
    return value


def outputs(project):
    """{name: content} of the files a person or the console reads."""
    folder = project.root / "run-outputs"
    found = {path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8") for path in folder.rglob("*") if path.is_file()}
    return {name: json.loads(text) if name.endswith(".json") else text for name, text in found.items()}


def lines(project, found):
    """Sorted text lines of (label, value). A field in VARIES shows its name only; its value is also masked inside other text."""
    seen = set()

    def masked(value, table, key=None):
        if (key in VARIES or "%s %s" % (table, key) in VARIES) and value is not None and value not in RUNS:
            if isinstance(value, str) and len(value) > 7:
                seen.add(value)
            return "<%s>" % key
        if isinstance(value, dict):
            return {name: masked(item, table, name) for name, item in value.items()}
        return [masked(item, table) for item in value] if isinstance(value, list) else value

    def pieces(label, value):
        """A long document as several short lines, so that a difference can be read."""
        if isinstance(value, (dict, list)) and not label.startswith("ledger ") and len(json.dumps(value)) > 300:
            for key, item in value.items() if isinstance(value, dict) else enumerate(value):
                yield from pieces("%s %s" % (label, key), item)
        else:
            yield label, value
    shown = [piece for label, value in found for piece in pieces(label, masked(value, label.removeprefix("ledger ")))]

    def plain(text):
        for value in sorted(seen, key=len, reverse=True):
            text = text.replace(value, "<varies>")
        return re.sub(r"\b([0-9a-f]{8})[0-9a-f]{24,}\b", r"\1", text.replace(str(project.base), "<base>"))
    return sorted("%s %s" % (plain(label), "sha256 " + hashlib.sha256(plain(value).encode()).hexdigest()[:8] if label.endswith(".md")
                             else plain(json.dumps(value, sort_keys=True, ensure_ascii=False))) for label, value in shown)


def result():
    """Two runs: first two messages arrive, then one more. Returns the text that is stored."""
    link = '<a href="https://%s/documents/%d/download?token=synthetic-only">document</a>'
    found = []
    with tempfile.TemporaryDirectory() as directory:
        project = Project(directory)
        project.receive(1, link % (HOST, 42), [("policy.pdf", TEXT), ("damaged.pdf", DAMAGED)])
        project.receive(2, link % ("unlisted.example.test", 7), [("scan.pdf", SCAN), ("policy again.pdf", TEXT)])
        for number, run_id in enumerate(RUNS, 1):
            if number == 2:
                project.receive(3, "<p>Nothing to fetch.</p>", [])
            code, report = project.run(run_id)
            ledger = tables(project)
            found += [("run %d exit code" % number, code), ("run %d report" % number, report),
                      ("run %d rows" % number, {name: len(rows) for name, rows in ledger.items()})]
        found += [("ledger " + name, row) for name in LEDGER for row in ledger[name]]
        found += [("output " + name, content) for name, content in outputs(project).items()]
        return "\n".join(lines(project, found)) + "\n"


class EngineParityTests(unittest.TestCase):
    def test_two_runs_give_the_stored_result(self):
        stored, now = STORED.read_text(encoding="utf-8").splitlines(), result().splitlines()
        difference = [line for line in difflib.unified_diff(stored, now, "stored", "now", lineterm="", n=0) if not line.startswith("@@")]
        if difference:
            self.fail("the run gives another result than the stored one (see the module text)\n" + "\n".join(difference))


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        STORED.write_text(result(), encoding="utf-8")
    else:
        unittest.main()
