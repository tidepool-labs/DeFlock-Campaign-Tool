"""T12s: the real orchestrator with the real stage adapters, run after run. Synthetic fixtures only.

A synthetic records project goes through ``run_orchestrator`` and the ``run_stages`` adapters
as the daily run does. The stage plan's on_fail policy comes from the committed TEST template,
and nothing runs on the stub backend. Three plain runs, then one each with a duplicate receipt,
a portal link that answers HTTP 404, a damaged PDF and an unreadable SYNC-STATUS.json. The whole
set runs a second time where new files inherit group bits. These tests need the native parsers
(pypdf/openpyxl). Without them they skip with UNSUPPORTED_RUNTIME, and the records-run workflow
fails on any skip.

No Docker, network, mailbox, TEST copy or live data is used.
"""
import contextlib
import hashlib
import io
import json
import os
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from campaign_tool.records import mail_adoption, native_extract, run_orchestrator, run_report
from campaign_tool.records.intake import eml_export, mail_delta
from campaign_tool.records.portal.engine import Response, fetch_queue
from campaign_tool.records.portal.store import Queue
from campaign_tool.records.run import Pipeline
from tests.records import t12_stage_shim as shim
from tests.records.test_native_extract import scanned_pdf
from tests.runner.helpers import tiny_pdf

REPO = Path(__file__).resolve().parents[2]
SHIM = REPO / "tests" / "records" / "t12_stage_shim.py"
TEMPLATE = REPO / "deploy" / "records-runtime" / "targets" / "test-container.json.in"
HAVE_PARSERS = not native_extract.missing_parsers()


def blob(mail_root, data):
    sha = hashlib.sha256(data).hexdigest()
    rel = Path("objects") / sha[:2] / sha
    eml_export._ensure_private(mail_root / rel, data)
    return {"path": str(rel), "sha256": sha, "bytes": len(data)}


def write_receipt(mail_root, uid, *, body, attachments=(), rfc822=False):
    """A legacy-shape export receipt (same shape as the adoption regression fixtures)."""
    msg = EmailMessage()
    msg["From"] = "records@t12.example.invalid"
    msg["To"] = "organizer@t12.example.invalid"
    msg["Subject"] = f"T12 synthetic message {uid}"
    msg["Message-ID"] = f"<t12-{uid}@t12.example.invalid>"
    msg.set_content(body)
    for filename, payload in attachments:
        msg.add_attachment(payload, maintype="application", subtype="pdf", filename=filename)
    if rfc822:
        inner = EmailMessage()
        inner["Subject"] = "forwarded"
        inner.set_content("synthetic forwarded message")
        msg.add_attachment(inner)
    for index, part in enumerate(msg.walk()):
        if part.is_multipart():
            part.set_boundary(f"t12-{uid}-boundary-{index}")
    raw = msg.as_bytes(policy=SMTP)
    attached = []
    for index, part in enumerate(msg.walk()):
        if part.get_filename():
            item = blob(mail_root, part.get_payload(decode=True))
            item.update(part=index, filename=mail_delta.safe_filename(part.get_filename()),
                        original_filename=part.get_filename(), content_type=part.get_content_type())
            attached.append(item)
    receipt = {"complete": True, "account_id": "t12-synthetic-account", "folder": "T12",
               "uidvalidity": 900, "uid": uid, "bytes": len(raw), "internaldate": "2026-01-02T03:04:05Z",
               "original_eml": blob(mail_root, raw), "attachments": attached}
    key = hashlib.sha256(json.dumps([receipt[k] for k in ("account_id", "folder", "uidvalidity", "uid")])
                         .encode()).hexdigest()
    eml_export._ensure_private(mail_root / "receipts" / f"{key}.json",
                               (json.dumps(receipt, sort_keys=True) + "\n").encode())


def write_private(path, data):
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def make_project(base):
    """mail-history (4 receipts), an initialized processing-v1, portal-queue-v1, config, marker."""
    project = base / ".t11i-sandbox-synthetic" / "records-project"
    project.mkdir(parents=True, mode=0o700)
    mail = project / "mail-history"
    (mail / "receipts").mkdir(parents=True, mode=0o700)
    write_receipt(mail, 31, body="Synthetic production letter with the policy attached.\n",
                  attachments=[("policy.pdf", tiny_pdf())])
    write_receipt(mail, 32, body=f"Your records are ready: https://{shim.PORTAL_HOST}/documents/t12-42\n")
    write_receipt(mail, 33, body="Synthetic scanned page attached.\n", attachments=[("scan.pdf", scanned_pdf())])
    write_receipt(mail, 34, body="Synthetic forward.\n", rfc822=True)  # coded gap: unsupported_rfc822_part
    write_private(mail / "SYNC-STATUS.json", b'{"status": "ok"}\n')
    Pipeline(project / "processing-v1")
    Queue(str(project / "portal-queue-v1")).close()
    write_private(project / ".t4-adoption-config-v1.json", json.dumps(
        {"schema": mail_adoption.CONFIG_SCHEMA, "source": "mail-history", "adoption": "enabled",
         "disable_marker_sha256": None}).encode())
    write_private(project / ".t12-sandbox-v1", b'{"sandbox_marker_version":1}\n')
    return project


def stage_plan(project):
    """The committed TEST plan's names, timeouts and on_fail policy; argv = real adapter, locally."""
    template = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    extra = {"adoption": ["--config", str(project / ".t4-adoption-config-v1.json")],
             "portal": ["--approval-file", "/synthetic/approval.json"],
             "extract": ["--max-documents", "200", "--document-timeout", "120"]}
    stages = []
    for entry in template["stages"]:
        name = entry["name"]
        argv = [sys.executable, "-B", str(SHIM), name, "--project", str(project),
                "--timeout", str(entry["timeout_seconds"] - 10), "--run-id", "{run_id}", *extra.get(name, ())]
        stages.append({"name": name, "argv": argv, "timeout_seconds": entry["timeout_seconds"],
                       "on_fail": entry["on_fail"]})
    return run_orchestrator.validate_target_config(
        {"target_config_version": 1, "target": "TEST", "mode": "test", "stages": stages})


class NotFound:
    """No network: every link answers HTTP 404."""

    def open(self, url, *, timeout):
        return Response(status=404, headers={"Content-Type": "application/pdf"}, chunks=(b"%PDF-1.7\n",))


def fetch_not_found(project):
    """The one portal link of the project is fetched and answers 404."""
    queue = Queue(str(project / "portal-queue-v1"))
    try:
        return fetch_queue(queue, apply=True, approval_loader=shim.synthetic_approval, egress=lambda url: True,
                           transport=NotFound())
    finally:
        queue.close()


class BlockedPortalItemTests(unittest.TestCase):
    def test_a_blocked_item_is_reported_with_its_404_or_as_fetch_blocked(self):
        os.umask(0o077)
        temp = tempfile.TemporaryDirectory(prefix="t12s-")
        self.addCleanup(temp.cleanup)
        project = make_project(Path(temp.name))
        config = str(project / ".t4-adoption-config-v1.json")

        def stage(name, *extra):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                shim.main([name, "--project", str(project), "--timeout", "60", *extra])
            return json.loads(out.getvalue())

        def portal():
            result = stage("portal", "--approval-file", "/a.json")
            needs = {item["code"]: (item["severity"], item["count"]) for item in result["needs_g"]
                     if item["code"] in ("PORTAL_HTTP_404", "PORTAL_FETCH_BLOCKED")}
            return result["status"], result["error_code"], result["counts"]["failed"], needs

        stage("adoption", "--config", config)
        self.assertEqual(portal(), ("ok", None, 0, {}))
        self.assertEqual(fetch_not_found(project)["blocked"], 1)
        self.assertEqual(portal(), ("warn", "PORTAL_HTTP_404", 1, {"PORTAL_HTTP_404": ("action", 1)}))
        self.assertEqual(fetch_not_found(project)["attempted"], 0)  # a blocked item is not tried again
        con = sqlite3.connect(project / "portal-queue-v1" / "portal.sqlite")
        with con:
            con.execute("UPDATE portal_attempts SET evidence_json='[]'")
        con.close()
        self.assertEqual(portal(), ("warn", "PORTAL_FETCH_BLOCKED", 1, {"PORTAL_FETCH_BLOCKED": ("action", 1)}))


@unittest.skipUnless(HAVE_PARSERS, "UNSUPPORTED_RUNTIME: pypdf/openpyxl not in this interpreter")
class RealAdapterHarnessTests(unittest.TestCase):
    """Three plain runs and four with a fault through the real orchestrator + run_stages adapters."""

    group_inheriting = False  # see RealAdapterHarnessUnderDefaultAclTests

    @classmethod
    def setUpClass(cls):
        os.umask(0o077)
        cls.temp = tempfile.TemporaryDirectory(prefix="t12s-e2e-")
        base = Path(cls.temp.name)
        if cls.group_inheriting:
            cls.inheritance = inherit_group_bits(base)
        cls.project = make_project(base)
        cls.work = base / "work"
        cls.work.mkdir(mode=0o700)
        cls.config = stage_plan(cls.project)
        cls.env = dict(os.environ, PYTHONPATH=str(REPO))
        cls.runs = []
        for _ in range(3):
            cls.run_once()
        mail = cls.project / "mail-history"
        first = sorted((mail / "receipts").glob("*.json"))[0]
        duplicate = mail / "receipts" / f"zz-duplicate-{first.name}"
        shutil.copy2(first, duplicate)
        cls.run_once()
        duplicate.rename(cls.project / f".t12-removed-{duplicate.name}")
        fetch_not_found(cls.project)
        cls.run_once()
        write_receipt(mail, 35, body="Synthetic damaged attachment.\n",
                      attachments=[("damaged.pdf", b"%PDF-1.7\n" + bytes(range(256)) * 4)])
        cls.run_once()
        write_private(mail / "SYNC-STATUS.json", b"{not json\n")
        cls.run_once()

    @classmethod
    def tearDownClass(cls):
        os.umask(0o077)
        cls.temp.cleanup()

    @classmethod
    def run_once(cls):
        number = len(cls.runs) + 1
        report_path = cls.work / f"report-{number}.json"
        code = run_orchestrator.execute(cls.config, f"run_20261019T12{number:04d}Z_0123abcd", "test",
                                        run_orchestrator.utc_now(), time.time() + 1800, report_path, cls.work,
                                        env=cls.env)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        con = sqlite3.connect((cls.project / "processing-v1" / "ledger.sqlite").as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            ledger = tuple(con.execute(q).fetchall() for q in ("SELECT count(*) FROM mail_messages", "PRAGMA quick_check",
                                                               "PRAGMA foreign_key_check"))
        finally:
            con.close()
        cls.runs.append({"exit": code, "report": report, "ledger": ledger,
                         "stages": {stage["name"]: stage for stage in report["stages"]}})

    def test_every_stage_of_every_run_shows_exactly_what_happened(self):
        ok, gaps = ("ok", None), ("warn", "ADOPTION_CODED_GAPS")
        gone, damaged = ("warn", "PORTAL_HTTP_404"), ("warn", "EXTRACT_DOCUMENT_FAILURES")
        gate = tuple(self.runs[0]["stages"]["digest_gates"][key] for key in ("status", "error_code"))
        self.assertIn(gate, (ok, ("warn", "GATE_REVIEW_REQUIRED")))
        expected = [
            (0, ok, ok, gaps, ok, ok, gate, ok),
            (0, ok, ok, gaps, ok, ok, gate, ok),
            (0, ok, ok, gaps, ok, ok, gate, ok),
            # Adoption writes nothing when an identity comes twice; its on_fail is "continue", the exit names it.
            (12, ok, ("warn", "DELTA_BLOCKING_CONFLICTS"), ("fail", "ADOPTION_BLOCKED"), ok, ok, gate, ok),
            (0, ok, ok, gaps, gone, ok, gate, ok),
            (0, ok, ok, gaps, gone, damaged, gate, ok),  # a coded document is no stage failure
            (0, ("warn", "SYNC_STATUS_UNREADABLE"), ok, gaps, gone, damaged, gate, ok),
        ]
        names = [stage["name"] for stage in self.config["stages"]]
        self.assertEqual([(run["exit"], *((run["stages"][n]["status"], run["stages"][n]["error_code"]) for n in names))
                          for run in self.runs], expected)
        for run in self.runs:
            run_report.validate_run_report(run["report"])
        on_fail = {stage["name"]: stage["on_fail"] for stage in self.config["stages"]}
        self.assertEqual([on_fail[n] for n in ("adoption", "portal", "extract")], ["continue", "continue", "stop"])

    def test_adoption_is_counted_whole_and_never_repeated(self):
        counts = lambda name: [tuple(run["stages"][name]["counts"][k] for k in ("input", "output", "failed", "skipped"))
                               for run in self.runs]
        # 4 receipts, 1 of them a coded gap; the duplicate is no fifth one, the damaged PDF is.
        self.assertEqual(counts("adoption"), [(4, 3, 0, 1), (4, 0, 0, 4), (4, 0, 0, 4), (4, 0, 0, 4), (4, 0, 0, 4),
                                              (5, 1, 0, 4), (5, 0, 0, 5)])
        self.assertEqual([c[1] for c in counts("delta")], [3, 0, 0, 0, 0, 1, 0])
        self.assertEqual([run["report"]["new_data"]["documents"] for run in self.runs], [3, 0, 0, 0, 0, 1, 0])
        self.assertEqual([run["ledger"] for run in self.runs],
                         [([(n,)], [("ok",)], []) for n in (3, 3, 3, 3, 3, 4, 4)])
        needs = [{(n["code"], n["severity"], n["count"]) for n in run["report"]["needs_g"] if n["stage"] == "adoption"}
                 for run in self.runs]
        gap, spared = ("ADOPTION_CODED_GAPS", "info", 1), ("ADOPT_BACKUP_SKIPPED", "info", 1)  # no backup when nothing is new
        self.assertEqual(needs, [{gap}, {gap, spared}, {gap, spared}, {gap, spared, ("ADOPTION_RECEIPT_GAPS", "blocking", 1)},
                                 {gap, spared}, {gap}, {gap, spared}])

    def test_every_pending_document_has_one_outcome(self):
        # 3 messages and the born-digital PDF are extracted; the scan waits for OCR in every run.
        outcomes = [{o["code"]: o["count"] for o in run["stages"]["extract"]["outcomes"]} for run in self.runs]
        self.assertEqual(outcomes, [{"EXTRACTED": 4, "AWAITING_OCR": 1}] + [{"AWAITING_OCR": 1}] * 4
                         + [{"EXTRACTED": 1, "CORRUPT_DOCUMENT": 1, "AWAITING_OCR": 1},
                            {"CORRUPT_DOCUMENT": 1, "AWAITING_OCR": 1}])
        for run, codes in zip(self.runs, outcomes):
            counts = run["stages"]["extract"]["counts"]
            self.assertEqual((counts["input"], counts["failed"]), (sum(codes.values()), codes.get("CORRUPT_DOCUMENT", 0)))
            needs = {n["code"]: n["count"] for n in run["report"]["needs_g"] if n["stage"] == "extract"}
            self.assertEqual(needs, {"AWAITING_OCR": 1, **({"EXTRACT_CORRUPT_DOCUMENT": 1} if "CORRUPT_DOCUMENT" in codes else {})})
        self.assertGreater(self.runs[0]["report"]["new_data"]["extracted_units"], 0)

    def test_reports_hold_numbers_and_codes_only(self):
        text = json.dumps([run["report"] for run in self.runs])
        for needle in (self.temp.name, shim.PORTAL_HOST, "t12.example.invalid", "policy.pdf"):
            self.assertNotIn(needle, text)


def inherit_group_bits(base):
    """Make new files under ``base`` keep the group bits they are created with, umask or not.

    That is the rootless Flock host-work (T13 receipt attempt 1, cause 4): its default ACL
    (``default:user:<container coder>:rwx``, ``default:mask::rwx``) makes the kernel ignore
    the process umask, so ``open(..., "w")`` gives 0660 even under ``umask 077``. Uses a
    real default ACL when ``setfacl`` works here; otherwise umask 007, which gives new
    files the same mode bits. Returns which one is in force.
    """
    setfacl = shutil.which("setfacl")
    if setfacl:
        proc = subprocess.run([setfacl, "-d", "-m", f"u:{os.geteuid()}:rwx,g::---,m::rwx,o::---", str(base)],
                              capture_output=True)
        if proc.returncode == 0:
            probe = base / ".acl-probe"
            with open(probe, "w"):  # requested 0666; the umask (077 here) must not apply
                pass
            inherited = os.stat(probe).st_mode & 0o070 == 0o060
            probe.unlink()
            if inherited:
                return "default_acl"
            subprocess.run([setfacl, "-k", str(base)], capture_output=True)
    os.umask(0o007)
    return "umask_007"


class RealAdapterHarnessUnderDefaultAclTests(RealAdapterHarnessTests):
    """The same real-adapter runs where new files inherit group bits (``inherit_group_bits``).

    The owner-only checks (extraction artifacts) stay strict. The engine has to create its
    private files 0600 and its private directories 0700 explicitly instead of relying on the
    umask, or a run fails as it did on the swapped runtime.
    """
    group_inheriting = True

    def test_group_bits_really_are_inherited(self):
        self.assertIn(self.inheritance, ("default_acl", "umask_007"))
        probe = self.project.parent / ".mode-probe"
        with open(probe, "w"):
            pass
        self.addCleanup(probe.unlink)
        self.assertEqual(os.stat(probe).st_mode & 0o070, 0o060)

    def test_extraction_artifacts_are_owner_only(self):
        extract = self.project / "processing-v1" / "extract"
        artifacts = [p for p in extract.rglob("*") if p.is_file() and not p.is_symlink()]
        self.assertTrue(any(p.name == "digest.json" for p in artifacts))
        loose = sorted(str(p.relative_to(extract)) for p in artifacts if p.stat().st_mode & 0o077)
        self.assertEqual(loose, [])


if __name__ == "__main__":
    unittest.main()
