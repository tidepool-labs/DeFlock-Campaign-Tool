"""Local records dashboard: six sources, read-only loads, loopback forms that only touch the approval queue."""
import hashlib
import json
import os
import re
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from tests.records.reviewed_mail import reviewed_mail
import unittest
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from campaign_tool.records import admin_panel as ap
from campaign_tool.records import approval_queue as aq
from campaign_tool.records import mail_drafts as md
from campaign_tool.records import mail_send as ms
from campaign_tool.records.ledger import store
from tests.approval_signing import Signer
from tests.records.test_console_copy import visible_text

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "examples" / "run-report" / "records-run-report-v1.synthetic.json"
RUN = "run_20260101T060000Z_0a1b2c3d"
AS_OF = "2026-11-05"
EML, ATT, DOC = "e" * 64, "a" * 64, "d" * 64
HDR_MARK = "HEADER-MARK-x9"
EVIDENCE = {"findings": [], "deadlines": []}


def sha(n):
    return f"{n:064x}"


class Ids(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids, self.tags, self.attrs, self.forms = set(), [], [], []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        for k, v in attrs:
            self.attrs.append(k)
            if k == "id":
                self.ids.add(v)
        if tag == "form":
            self.forms.append(dict(attrs))


def parse(html):
    p = Ids()
    p.feed(html)
    return p


class Base(unittest.TestCase):
    def setUp(self):
        os.umask(0o077)
        self.tmp = tempfile.TemporaryDirectory(prefix="panel-")
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "project"
        reviewed_mail(self, self.tmp.name)
        self.project.mkdir(mode=0o700)
        self.ledger = self.project / "processing-v1" / "ledger.sqlite"
        self.queue = self.project / "approvals" / "queue.jsonl"
        self.outputs = self.project / "run-outputs" / RUN / "outcomes"

    def build_ledger(self):
        store.initialize(self.ledger)
        with store.ledger(self.ledger) as con:
            con.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("r1", "stage-runner", "2026-11-05T07:00:00+00:00", "2026-11-05T07:05:00+00:00", "t", None,
                         None, None, "completed", "{}"))
            for digest, mime, size, seen in ((EML, "message/rfc822", 10, "2026-11-02T18:59:00Z"),
                                             (ATT, "application/pdf", 20, "2026-11-02T18:59:01Z"),
                                             (DOC, "application/pdf", 30, "2026-11-03T00:00:00Z")):
                con.execute("INSERT INTO originals(sha256,bytes,mime_detected,first_seen_at,role,scope,"
                            "preservation_status,provenance_json) VALUES(?,?,?,?,?,?,?,?)",
                            (digest, size, mime, seen, "agency_original", "in_scope", "verified",
                             json.dumps({"note": HDR_MARK})))
            con.execute("INSERT INTO occurrences VALUES('o1',?,'mail','m',NULL,NULL,'t','{}')", (EML,))
            con.execute("INSERT INTO occurrences VALUES('o2',?,'attachment','/home/x/private-name.pdf','o1',NULL,'t','{}')",
                        (ATT,))
            con.execute("INSERT INTO mail_messages VALUES('msg-1','acct','INBOX',1,1,?,?,?,?,'x')",
                        ("<id@x>", EML, json.dumps({"fields": [["Subject", HDR_MARK]]}), "2026-11-02T18:59:00Z"))
            for digest, stage, status, reason in ((ATT, "extract", "blocked", "EXTRACT_ERROR"),
                                                  (ATT, "preserve", "pending", None),
                                                  (DOC, "extract", "blocked", "AWAITING_OCR")):
                con.execute("INSERT INTO stage_state(original_sha256,stage,status,receipt_sha256,owner,updated_at,"
                            "run_id,reason) VALUES(?,?,?,NULL,'t','2026-11-05T07:00:00Z','r1',?)",
                            (digest, stage, status, reason))
            con.commit()

    def write(self, path, doc):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def received(self, items=None):
        item = {"item_id": sha(1), "agency_id": "caltrans", "request_id": "req-1", "kind": "extension",
                "findings": [{"finding_id": sha(9), "rating": "gap", "rule_ref": {"citation": "Gov. Code 7922.535"},
                              "policy_ref": None, "page": 2, "quote": "Camera logs are not enclosed."}],
                "deadlines": [{"date": "2026-11-30", "page": 1, "quote": "We will reply by November 30."},
                              {"date": "2026-11-01", "page": 1, "quote": "Earlier date."}]}
        doc = {"schema": "records-received-item-v1", "run_id": RUN, "items": items or [item], "diagnostics": []}
        return self.write(self.outputs / "received-items.json", doc)

    def report(self):
        return self.write(self.project / "report.json", json.loads(EXAMPLE.read_text(encoding="utf-8")))

    def draft(self, n=1, body="Please extend.\n</textarea><script>alert(1)</script> \"q\" javascript:x"):
        return aq.add_draft(self.project, item_id=sha(n), kind="reply-extension", agency_id="caltrans",
                            request_id="req-1", body=body, evidence=EVIDENCE, source_run_id=RUN)

    def full(self):
        self.build_ledger()
        self.received()
        self.report()
        return self.draft()

    def load(self, **kw):
        kw.setdefault("as_of", AS_OF)
        kw.setdefault("system", False)
        kw.setdefault("run_report_path", self.project / "report.json")
        return ap.load_dashboard(self.project, RUN, **kw)


def journal(project):
    path = project / "approvals" / "queue.jsonl"
    return path.read_bytes() if path.exists() else b""


def tree_state(project):
    out = {}
    for p in sorted(project.rglob("*")):
        if p.is_file() and p.suffix != ".sqlite":
            out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


class ReadTests(Base):
    def test_all_six_sources_and_run_provenance(self):
        self.full()
        html = ap.render_dashboard(self.load())
        self.assertEqual({"mail", "documents", "stages", "findings", "deadlines", "drafts"} - parse(html).ids, set())
        for needle in ("msg-1", "EXTRACT_ERROR", "AWAITING_OCR", "Camera logs are not enclosed.", "caltrans",
                       "GATE_REVIEW_REQUIRED", "Campaign deadlines not configured", "2026-11-30", RUN,
                       "reply-extension draft"):
            self.assertIn(needle, html)
        # one message, one attachment, three originals: counts are not conflated
        self.assertIn("Messages in ledger: 1", html)
        self.assertIn("Documents in ledger: 3", html)
        self.assertIn("<td>1</td>", html)
        for leaked in (HDR_MARK, "private-name.pdf", "/home/x"):
            self.assertNotIn(leaked, html)
        self.assertNotIn("<form", html)
        self.assertIn("Static snapshot — decisions unavailable", html)

    def test_reads_never_mutate(self):
        self.full()
        before = tree_state(self.project)
        with closing(sqlite3.connect(self.ledger)) as con:
            dump = "\n".join(con.iterdump())
        with mock.patch.object(aq, "approve", side_effect=AssertionError), \
                mock.patch.object(aq, "add_draft", side_effect=AssertionError), \
                mock.patch.object(subprocess, "run", side_effect=AssertionError), \
                mock.patch.object(socket.socket, "connect", side_effect=AssertionError):
            for _ in range(2):
                ap.render_dashboard(self.load())
        with closing(sqlite3.connect(self.ledger)) as con:
            self.assertEqual("\n".join(con.iterdump()), dump)
        self.assertEqual(tree_state(self.project), before)
        missing = Path(self.tmp.name) / "nowhere"
        model = ap.load_dashboard(missing, RUN, as_of=AS_OF, system=False)
        self.assertEqual(model["ledger"]["code"], "ledger_missing")
        self.assertFalse(missing.exists())

    def test_partial_sources_fail_independently(self):
        self.full()
        self.report().write_text("{truncated", encoding="utf-8")
        model = self.load()
        self.assertEqual(model["report"]["code"], "report_invalid_json")
        self.assertEqual(model["ledger"]["state"], "ok")
        self.assertEqual(len(model["queue"]["drafts"]), 1)
        # a mismatched run report is stale, not healthy
        doc = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        doc["run_id"] = "run_20260102T060000Z_0a1b2c3d"
        self.write(self.project / "report.json", doc)
        self.assertEqual(self.load()["report"]["code"], "report_run_mismatch")
        # corrupt queue disables actions but keeps the rest visible
        self.queue.write_bytes(b"{not json}\n")
        html = ap.render_dashboard(self.load(), csrf_token="t")
        self.assertIn("queue_invalid", html)
        self.assertNotIn("<form", html)
        self.assertIn("msg-1", html)
        # DF2222-02: a denied queue write is its own admitted code, not coerced to a format fault, and has its sentence
        with mock.patch.object(ap.console_snapshot.LiveSource, "queue_rows", side_effect=aq.ApprovalQueueError("queue_unwritable")):
            denied = self.load()
        self.assertEqual(denied["queue"], {"state": "unavailable", "code": "queue_unwritable"})
        self.assertNotIn("<form", ap.render_dashboard(denied, csrf_token="t"))
        self.assertEqual(ap.console_layout.unavailable_note("Suggested drafts", "queue_unwritable"),
                         "Suggested drafts: unavailable. The list of drafts could not be saved. Ask the team to "
                         "check it.")
        # AGE-3184 RETURN at a963a4c3: the failed writer may be the records runner and the store is the private
        # list of drafts, not the mail Drafts folder, so the words name neither a folder nor an access change.
        unwritable = ap.console_layout.reason("queue_unwritable").lower()
        for wrong in ("folder", "access", "console cannot", "records system"):
            self.assertNotIn(wrong, unwritable)
        self.assertNotEqual(unwritable, ap.console_layout.reason("queue_io").lower())  # saving, not reading
        # bad inputs per source
        target = self.outputs / "received-items.json"
        for bad in ('{"a":1,"a":2}', '{"schema":"records-received-item-v1","items":[NaN]}', '"\\ud800"'):
            target.write_text(bad, encoding="utf-8")
            self.assertEqual(self.load()["received"]["code"], "received_invalid_json", bad)
        target.write_bytes(b"\xff\xfe")
        self.assertEqual(self.load()["received"]["code"], "received_invalid_json")
        target.write_bytes(b" " * (ap.MAX_JSON + 1))
        self.assertEqual(self.load()["received"]["code"], "received_oversize")
        target.unlink()
        os.mkfifo(target)
        self.assertEqual(self.load()["received"]["code"], "received_unsafe_path")
        target.unlink()
        real = self.write(self.project / "real.json", {})
        target.symlink_to(real)
        self.assertEqual(self.load()["received"]["code"], "received_unsafe_path")
        self.assertEqual(self.load(run_report_path=self.project / "absent.json")["report"]["code"], "report_missing")
        # ledger schema failure
        self.ledger.write_bytes(b"not sqlite")
        self.assertEqual(self.load()["ledger"]["state"], "unavailable")
        self.assertEqual(len(self.load()["queue"]["state"]), len("unavailable"))

    def test_unreadable_directories_are_per_source_diagnostics(self):
        self.full()
        locked = self.project / "run-outputs"
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o700)
        model = self.load()
        self.assertEqual(model["received"]["code"], "received_unreadable")
        self.assertFalse(model["run_outputs_present"])
        self.assertEqual(model["ledger"]["state"], "ok")

    def test_missing_run_is_unavailable_not_empty(self):
        self.build_ledger()
        html = ap.render_dashboard(self.load(run_report_path=None))
        self.assertIn("run_outputs_missing", html)
        self.assertIn("received_missing", html)
        self.assertIn("Run report: not configured", html)

    def test_deadlines_use_existing_semantics(self):
        self.full()
        due = {"as_of": AS_OF, "law_package_status": "missing", "past_due": 1, "note": "KITNOTE no law package.",
               "open": [{"agency_id": "a2", "request": "r2", "due": "2026-12-01", "days": 26, "state": "upcoming"},
                        {"agency_id": "a1", "request": "r1", "due": "2026-11-01", "days": -4, "state": "past_due"},
                        {"agency_id": "a3", "request": "r3", "due": None, "days": None, "state": "no_law_package"}],
               "stated_passed": [{"agency_id": "a4", "request": "r4", "stated": "2026-10-01", "days": 35,
                                  "state": "stated_date_passed"}]}
        with mock.patch("campaign_tool.kit_track.due", return_value=due) as fake:
            model = self.load(kit_root=self.project)
        self.assertEqual(fake.call_args.kwargs["as_of"], AS_OF)
        html = ap.render_dashboard(model)
        self.assertIn("KITNOTE no law package.", html)
        self.assertLess(html.index(">a1<"), html.index(">a2<"))  # overdue first, undated last
        self.assertGreater(html.index(">a3<"), html.index(">a2<"))
        self.assertIn("a4", html)
        # a stated production date that has passed shows its date and a negative (overdue) day count, ahead of upcoming rows
        self.assertIn("2026-10-01", html)
        self.assertIn('<span class="overdue">-35</span>', html)
        self.assertNotIn(">35<", html)
        self.assertLess(html.index(">a4<"), html.index(">a2<"))
        self.assertNotIn("Campaign deadlines not configured", html)
        self.assertNotIn("legal clock is paused", html)
        # dates stated in received mail: passed first, never a legal deadline
        self.assertLess(html.index("Earlier date."), html.index("We will reply by November 30."))
        with mock.patch("campaign_tool.kit_track.due", side_effect=ValueError("secret path /x")):
            html = ap.render_dashboard(self.load(kit_root=self.project))
        self.assertIn("kit_unreadable", html)
        self.assertNotIn("/x", html)

    def test_untrusted_plaintext_and_accessibility(self):
        self.full()
        self.write(self.outputs / "received-items.json", {
            "schema": "records-received-item-v1", "run_id": RUN, "diagnostics": [],
            "items": [{"item_id": sha(1), "agency_id": "<script>a</script>", "request_id": "r", "kind": "x",
                       "findings": [{"rating": "gap", "page": 1,
                                     "quote": '<img src="https://evil.invalid/x"> javascript:alert(1)'}]}]})
        html = ap.render_dashboard(self.load(), csrf_token="tok")
        p = parse(html)
        self.assertNotIn("script", p.tags)
        self.assertNotIn("img", p.tags)
        self.assertFalse([a for a in p.attrs if a.startswith("on")])
        self.assertEqual(len(p.forms), 2)
        self.assertIn("&lt;/textarea&gt;&lt;script&gt;", html)
        self.assertEqual(html.count("</textarea>"), 2)  # signature + edit only; draft text stays inert
        self.assertIn("focus-visible", html)
        self.assertIn('aria-label="Dashboard sections"', html)
        self.assertEqual({i.split("-")[0] for i in p.ids if "-" in i}, {"rej", "ed"})


class Http:
    """Raw HTTP so headers can be wrong on purpose."""

    def __init__(self, port):
        self.port = port

    def send(self, method, path, body=b"", headers=None, host=None, raw=None):
        h = {"Host": host or f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}",
             "Content-Type": "application/x-www-form-urlencoded", "Content-Length": str(len(body))}
        h.update(headers or {})
        lines = [f"{method} {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in h.items() if v is not None]
        data = raw if raw is not None else ("\r\n".join(lines) + "\r\n\r\n").encode() + body
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(data)
            s.shutdown(socket.SHUT_WR)
            out = b""
            while True:
                try:
                    chunk = s.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                out += chunk
        head, _, rest = out.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        return int(lines[0].split()[1]), {k.lower(): v for k, v in (l.split(": ", 1) for l in lines[1:])}, rest.decode()

    def post(self, path, fields, **kw):
        from urllib.parse import urlencode
        return self.send("POST", path, urlencode(fields).encode(), **kw)


class ServerCase(Base):
    def setUp(self):
        super().setUp()
        self.draft_row = self.full()
        self.signer = Signer()
        self.addCleanup(self.signer.close)
        trust = self.signer.trust()
        trust.__enter__()
        self.addCleanup(trust.__exit__, None, None, None)
        self.server = self.start()

    def start(self, **kw):
        server = ap.build_server(self.project, RUN, actor="operator-1", as_of=AS_OF, system=False,
                                 run_report_path=self.project / "report.json", **kw)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            thread.join(5)
            server.server_close()
        self.addCleanup(stop)
        self.http = Http(server.server_address[1]) if kw.get("replace", True) else self.http
        return server

    @property
    def tok(self):
        return self.server.csrf_token

    def row(self, ident=None):
        rows = {r["id"]: r for r in aq.load_queue(self.project)}
        return rows[ident or self.draft_row["id"]]

    def form_revision(self, ident=None, path="/dashboard"):
        """The expected_revision a real GET of ``path`` puts in this draft's one edit form (a captured page)."""
        ident = ident or self.draft_row["id"]
        status, _, page = self.http.send("GET", path, headers={"Content-Length": None, "Content-Type": None})
        self.assertEqual(status, 200)
        forms = [f for f in re.findall(r'<form method="post" action="/approvals/edit">.*?</form>', page, re.S)
                 if '<input type="hidden" name="id" value="%s">' % ident in f]
        self.assertEqual(len(forms), 1)
        values = re.findall(r'<input type="hidden" name="expected_revision" value="([^"]*)">', forms[0])
        self.assertEqual(len(values), 1)
        return values[0]


class LiveFormTests(ServerCase):
    def test_get_page_has_token_forms_and_security_headers(self):
        status, headers, body = self.http.send("GET", "/dashboard?action=approve&id=x", headers={"Content-Length": None,
                                                                                   "Content-Type": None})
        self.assertEqual(status, 200)
        self.assertIn(self.tok, body)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(headers["referrer-policy"], "same-origin")
        self.assertEqual(self.row()["status"], "pending")
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_decision_pages_preserve_same_origin_browser_posts(self):
        # no-referrer makes a browser's form POST send Origin: null, which must
        # remain refused. same-origin preserves our origin without cross-site referrers.
        for path in ("/", "/review?id=" + self.draft_row["id"]):
            with self.subTest(path=path):
                status, headers, _ = self.http.send("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(headers["referrer-policy"], "same-origin")

    def test_approve_reject_edit_persist_only_queue_decisions(self):
        other = self.draft(2, body="second draft")
        third = self.draft(3, body="third draft")
        ident = self.draft_row["id"]
        revision = self.form_revision(ident)  # the page a person loaded; reading it opens the ledger
        self.assertEqual(revision, "0")
        before = tree_state(self.project)
        # edit -> still pending, new body, configured actor; the form's captured revision is sent back
        status, headers, _ = self.http.post("/approvals/edit", {"csrf_token": self.tok, "id": ident,
                                                                 "body": "new text\r\nline 2", "expected_revision": revision})
        self.assertEqual((status, headers["location"]), (303, "/"))
        row = self.row()
        self.assertEqual((row["status"], row["body"], row["actor"]), ("pending", "new text\nline 2", "operator-1"))
        # approve with a real signature over the exact payload
        sig = self.signer.sign(aq.approval_payload(self.project, ident))
        self.assertEqual(self.http.post("/approvals/approve", {"body": self.row(ident)["body"], "expected_revision": str(self.row(ident)["revision"]), "csrf_token": self.tok, "id": ident,
                                                                "signature": sig})[0], 303)
        self.assertEqual(self.row()["status"], "approved")
        self.assertEqual(self.row()["approved_by"], self.signer.principal)
        # approved is terminal: reject conflicts, same signature replays without a new event
        size = len(journal(self.project))
        self.assertEqual(self.http.post("/approvals/reject", {"csrf_token": self.tok, "id": ident,
                                                               "reason": "late"})[0], 409)
        self.assertEqual(self.http.post("/approvals/approve", {"body": self.row(ident)["body"], "expected_revision": str(self.row(ident)["revision"]), "csrf_token": self.tok, "id": ident,
                                                                "signature": sig})[0], 303)
        self.assertEqual(len(journal(self.project)), size)
        # reject needs a reason and records the configured actor
        self.assertEqual(self.http.post("/approvals/reject", {"csrf_token": self.tok, "id": other["id"],
                                                               "reason": " "})[0], 400)
        self.assertEqual(self.row(other["id"])["status"], "pending")
        self.assertEqual(self.http.post("/approvals/reject", {"csrf_token": self.tok, "id": other["id"],
                                                               "reason": "not needed"})[0], 303)
        rejected = self.row(other["id"])
        self.assertEqual((rejected["status"], rejected["reason"], rejected["actor"]),
                         ("rejected", "not needed", "operator-1"))
        self.assertEqual(self.row(third["id"])["status"], "pending")
        # nothing but the journal changed
        after = tree_state(self.project)
        self.assertEqual({k for k in after if after[k] != before.get(k)}, {str(self.queue)})
        # the page shows the persisted state and the audit line
        page = self.http.send("GET", "/dashboard", headers={"Content-Length": None, "Content-Type": None})[2]
        self.assertIn("approved (revision", page)
        self.assertIn("last action by operator-1", page)

    def test_approval_refusals_never_append(self):
        ident = self.draft_row["id"]
        size = len(journal(self.project))
        # a typed name, an unsigned blob, a signature by an untrusted key, an unknown id
        stranger = Signer("stranger@example.invalid", trusted=False)
        self.addCleanup(stranger.close)
        bad = stranger.sign(aq.approval_payload(self.project, ident))
        for sig in ("G", "garbage", bad):
            self.assertEqual(self.http.post("/approvals/approve", {"body": self.row(ident)["body"], "expected_revision": str(self.row(ident)["revision"]), "csrf_token": self.tok, "id": ident,
                                                                    "signature": sig})[0], 403)
        self.assertEqual(self.http.post("/approvals/approve", {"body": self.draft_row["body"], "expected_revision": str(self.draft_row["revision"]), "csrf_token": self.tok, "id": sha(77),
                                                                "signature": bad})[0], 404)
        self.assertEqual(len(journal(self.project)), size)
        self.assertEqual(self.row()["status"], "pending")
        # upstream readback/write failure is a bounded 503 with nothing reflected
        with mock.patch.object(aq, "load_queue", side_effect=aq.ApprovalQueueError("queue_io")):
            status, _, body = self.http.post("/approvals/reject", {"csrf_token": self.tok, "id": ident,
                                                                    "reason": "SENTINEL-REASON"})
        self.assertEqual(status, 503)
        self.assertNotIn("SENTINEL-REASON", body)
        with mock.patch.object(aq, "edit", side_effect=aq.ApprovalQueueError("queue_io")):
            self.assertEqual(self.http.post("/approvals/edit", {"csrf_token": self.tok, "id": ident,
                                                                 "body": "x", "expected_revision": "0"})[0], 503)

    def test_local_only_csrf_and_host(self):
        ident = self.draft_row["id"]
        size = len(journal(self.project))
        good = {"csrf_token": self.tok, "id": ident, "reason": "r"}
        port = self.http.port
        cases = [
            dict(fields={**good, "csrf_token": "wrong"}),
            dict(fields={**good, "csrf_token": ""}),
            dict(fields=good, headers={"Origin": "http://evil.invalid"}),
            dict(fields=good, headers={"Origin": "null"}),
            dict(fields=good, headers={"Origin": None}),
            dict(fields=good, headers={"Origin": f"http://127.0.0.1:{port}.evil.invalid"}),
            dict(fields=good, host="evil.invalid"),
            dict(fields=good, host=f"127.0.0.1:{port}.evil.invalid"),
            dict(fields=good, host=f"localhost:{port}"),
            dict(fields=good, host=None, headers={"Host": None}),
        ]
        for case in cases:
            kw = {k: v for k, v in case.items() if k != "fields"}
            self.assertEqual(self.http.post("/approvals/reject", case["fields"], **kw)[0], 403, case)
        old = self.tok
        self.server.shutdown()
        other = ap.build_server(self.project, RUN, actor="op", system=False)
        self.addCleanup(other.server_close)
        self.assertNotEqual(old, other.csrf_token)
        self.assertEqual(len(journal(self.project)), size)
        self.assertEqual(self.row()["status"], "pending")

    def test_other_methods_and_paths_do_not_touch_storage(self):
        size = len(journal(self.project))
        for method in ("PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"):
            self.assertEqual(self.http.send(method, "/")[0], 405, method)
        self.assertEqual(self.http.send("GET", "/approvals/approve", headers={"Content-Length": None})[0], 404)
        self.assertEqual(self.http.send("GET", "/%2e%2e/etc/passwd", headers={"Content-Length": None})[0], 404)
        self.assertEqual(self.http.send("GET", "/", host="evil.invalid", headers={"Content-Length": None})[0], 403)
        self.assertEqual(self.http.post("/approvals/other", {"csrf_token": self.tok})[0], 404)
        self.assertEqual(self.http.post("/", {"csrf_token": self.tok})[0], 404)
        self.assertEqual(len(journal(self.project)), size)

    def test_strict_post_routes_and_bounds(self):
        ident = self.draft_row["id"]
        size = len(journal(self.project))
        t = self.tok
        base = f"csrf_token={t}&id={ident}&reason=why"
        cases = [
            (400, {"body": (base + "&reason=again").encode()}),                      # duplicate field
            (400, {"body": (base + "&actor=G").encode()}),                           # arbitrary actor field
            (400, {"body": (base + "&project=/tmp").encode()}),                      # arbitrary project field
            (400, {"body": f"csrf_token={t}&id={ident}".encode()}),                  # missing reason
            (400, {"body": f"csrf_token={t}&id={ident}&reason=%FF".encode()}),       # invalid UTF-8
            (400, {"body": f"csrf_token={t}&id={ident}&reason=a%00b".encode()}),     # NUL
            (400, {"body": f"csrf_token={t}&id=../x&reason=why".encode()}),          # invalid id
            (400, {"body": f"csrf_token={t}&id={ident}&reason=".encode()}),          # empty reason
            (415, {"body": base.encode(), "headers": {"Content-Type": "application/json"}}),
            (415, {"body": base.encode(), "headers": {"Content-Type": None}}),
            (411, {"body": base.encode(), "headers": {"Content-Length": None}}),
            (400, {"body": base.encode(), "headers": {"Content-Length": "abc"}}),
            (400, {"body": base.encode(), "headers": {"Content-Length": "-1"}}),
            (413, {"body": base.encode(), "headers": {"Content-Length": str(ap.MAX_BODY + 1)}}),
            (400, {"body": base.encode(), "headers": {"Transfer-Encoding": "chunked"}}),
            (400, {"body": base.encode(), "headers": {"Content-Length": str(len(base) + 5)}}),  # short body
        ]
        for want, kw in cases:
            self.assertEqual(self.http.send("POST", "/approvals/reject", **kw)[0], want, kw)
        # two Content-Length headers
        raw = (f"POST /approvals/reject HTTP/1.1\r\nHost: 127.0.0.1:{self.http.port}\r\n"
               f"Origin: http://127.0.0.1:{self.http.port}\r\nContent-Type: application/x-www-form-urlencoded\r\n"
               f"Content-Length: {len(base)}\r\nContent-Length: {len(base)}\r\n\r\n{base}").encode()
        self.assertEqual(self.http.send("POST", "/x", raw=raw)[0], 400)
        # a stalled body times out instead of blocking the single-threaded server
        with mock.patch.object(ap._Handler, "timeout", 0.3):
            stalled = self.http.send("POST", "/approvals/reject", headers={"Content-Length": "500"}, body=b"a=")
        self.assertIn(stalled[0], (400, 408))
        self.assertEqual(self.http.send("GET", "/", headers={"Content-Length": None})[0], 200)
        self.assertEqual(len(journal(self.project)), size)

    def test_logs_are_silent(self):
        with mock.patch.object(sys, "stderr") as err:
            self.http.send("GET", "/?secret=SENTINEL", headers={"Content-Length": None})
        err.write.assert_not_called()


class NextStepsPageTests(ServerCase):
    KINDS = (("next-social-post", "social"), ("next-site-update", "site"), ("next-followup-probe", "followup"))

    def setUp(self):
        super().setUp()
        self.steps = {}
        for n, (kind, _) in enumerate(self.KINDS, 10):
            evidence = {"wording": "template", "why": "WHY-" + kind,
                        "proposals": [{"proposal_id": sha(n), "item_id": sha(n + 50), "page": 3, "type": "policy_gap",
                                       "quote": "QUOTE <b>x</b>"}]}
            self.steps[kind] = aq.add_draft(self.project, item_id=sha(n), kind=kind, agency_id="caltrans",
                                            request_id="agency-wide", body="BODY-" + kind, evidence=evidence,
                                            source_run_id=RUN)

    def get(self, path="/next-steps"):
        return self.http.send("GET", path, headers={"Content-Length": None, "Content-Type": None})

    def post(self, route, ident, **fields):
        if route == "/approvals/approve":
            row = self.row(ident)
            fields = {"body": row["body"], "expected_revision": str(row["revision"]), **fields}
        return self.http.post(route, {"csrf_token": self.tok, "id": ident, **fields})

    def test_page_has_three_sections_and_forms_only_on_pending_rows(self):
        status, headers, html = self.get()
        self.assertEqual(status, 200)
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        self.assertEqual({"social", "site", "followup"} - parse(html).ids, set())
        for kind, _ in self.KINDS:
            self.assertIn("BODY-" + kind, html)
            self.assertIn("WHY-" + kind, html)
        self.assertIn("QUOTE &lt;b&gt;x&lt;/b&gt;", html)
        self.assertNotIn("BODY-reply-extension", html)
        self.assertIn("Written from a template.", html)
        self.assertIn("Approving records your decision on this draft only. Nothing is posted, published, edited or sent.", html)
        self.assertIn("all their requests", html)
        self.assertIn("<dt>Request</dt><dd>agency-wide</dd>", html)  # the raw value, under Technical details
        self.assertEqual(sum(1 for f in parse(html).forms if f["action"] == "/approvals/reject"), 3)
        self.assertEqual(sum(1 for f in parse(html).forms if f["action"] == "/approvals/approve"), 3)
        self.assertIn('href="/next-steps"', self.get("/dashboard")[2])
        before = journal(self.project)
        self.get()
        self.assertEqual(journal(self.project), before)  # GET never creates or changes drafts

    def test_approve_and_deny_return_to_the_page_and_change_status(self):
        social, followup = (self.steps[k]["id"] for k in ("next-social-post", "next-followup-probe"))
        sig = self.signer.sign(aq.approval_payload(self.project, social))
        status, headers, _ = self.post("/approvals/approve", social, signature=sig, **{"return": "/next-steps"})
        self.assertEqual((status, headers["location"]), (303, "/next-steps"))
        status, headers, _ = self.post("/approvals/reject", followup, reason="not now", **{"return": "/next-steps"})
        self.assertEqual((status, headers["location"]), (303, "/next-steps"))
        html = self.get()[2]
        self.assertIn("<dt>State</dt><dd>approved-to-publish</dd>", html)
        self.assertIn("<dt>State</dt><dd>denied</dd>", html)
        self.assertIn("<summary>Caltrans: approved to post</summary>", html)
        self.assertIn("<summary>Caltrans: turned down</summary>", html)
        self.assertIn("not now", html)
        self.assertIn("<dt>State</dt><dd>proposed</dd>", html)  # the site update is untouched
        self.assertIn("<h2>1 suggestion waits for you</h2>", html)
        self.assertEqual(sum(1 for f in parse(html).forms if f["action"] == "/approvals/reject"), 1)
        self.assertEqual(self.http.send("GET", "/", headers={"Content-Length": None, "Content-Type": None})[0], 200)
        # no return field keeps the old target
        other = self.steps["next-site-update"]["id"]
        self.assertEqual(self.post("/approvals/reject", other, reason="x")[1]["location"], "/")

    def test_refusals_never_append(self):
        ident = self.steps["next-site-update"]["id"]
        size = len(journal(self.project))
        self.assertEqual(self.post("/approvals/reject", ident, reason=" ", **{"return": "/next-steps"})[0], 400)
        for bad in ("/other", "//evil.invalid", "http://evil.invalid/", ""):
            self.assertEqual(self.post("/approvals/reject", ident, reason="r", **{"return": bad})[0], 400, bad)
        self.assertEqual(self.http.post("/approvals/reject", {"csrf_token": "wrong", "id": ident, "reason": "r",
                                                               "return": "/next-steps"})[0], 403)
        self.assertEqual(self.http.post("/approvals/reject", {"csrf_token": self.tok, "id": ident, "reason": "r",
                                                               "return": "/next-steps"}, host="evil.invalid")[0], 403)
        self.assertEqual(self.http.post("/approvals/reject", {"csrf_token": self.tok, "id": ident, "reason": "r",
                                                               "return": "/next-steps"},
                                        headers={"Origin": "http://evil.invalid"})[0], 403)
        self.assertEqual(len(journal(self.project)), size)
        self.assertEqual(self.http.send("POST", "/next-steps")[0], 404)

    def test_static_render_has_the_sections_and_no_forms_or_token(self):
        html = ap.render_dashboard(self.load())
        self.assertEqual({"social", "site", "followup"} - parse(html).ids, set())
        self.assertIn("BODY-next-site-update", html)
        self.assertNotIn("<form", html)
        self.assertNotIn("csrf", html)
        page = ap.render_next_steps(self.load())
        self.assertNotIn("<form", page)
        self.assertNotIn("csrf", page)
        self.assertIn("This is a read-only copy. Nothing can be changed here.", page)

    def test_next_steps_in_plain_words_with_one_main_button(self):
        # Contract (AGE-3184, G 12-12): /next-steps speaks plain words with one main button to the first suggestion
        # waiting for G; kinds, draft ids, request codes, record ids, the signing command and the exact text to sign
        # stay in folded boxes, and the text to sign comes before the signature box that refers to it.
        # Believable bug: the old page showed "caltrans, request: agency-wide", "Status: proposed",
        # "policy_gap on page 3, record <64 hex>" and "Approve (approved-to-publish only)".
        from tests.records.test_console_copy import banned_words
        html = self.get()[2]
        self.assertIn("<h1>Next steps</h1>", html)  # e2e_proof finds the page by this heading
        self.assertIn("<h2>3 suggestions wait for you</h2>", html)
        self.assertEqual(html.count('class="task-primary"'), 1)
        self.assertIn('class="task-primary" href="#step-1">Read the first one</a>', html)
        self.assertIn('id="step-1"', html)
        for text in ("<h2>Social media posts: 1 waiting</h2>", "<h2>Website updates: 1 waiting</h2>",
                     "<h2>Follow-up letters to agencies: 1 waiting</h2>", "<h3>Caltrans · all their requests</h3>",
                     "Waiting for you. Written from a template.", "<strong>Why we suggest it:</strong> WHY-",
                     "<li>Policy gap, page 3: <q>QUOTE &lt;b&gt;x&lt;/b&gt;</q></li>",
                     ">Approve</button>", ">Turn down</button>", "Why not? (required)"):
            self.assertIn(text, html)
        self.assertLess(html.index("<summary>Text to sign</summary>"), html.index('name="signature"'))
        self.assertNotIn("approved-to-publish only", html)
        # the fixture's own bodies and reasons (BODY-next-site-update, WHY-...) carry the kind code on purpose
        self.assertEqual([w for w in banned_words(html) if not w.startswith(("BODY-", "WHY-"))], [])
        unread = ap.render_next_steps({"queue": {"state": "unavailable", "code": "queue_io"}}, csrf_token="t")
        self.assertIn("<h2>The suggestions could not be read</h2>", unread)  # never "Nothing needs you"
        self.assertNotIn("Nothing needs you", unread)
        self.assertNotIn("0 waiting", unread)
        self.assertIn("Approval queue: unavailable (queue_io)", unread)  # the code, folded
        self.assertEqual(banned_words(unread), [])
        self.assertNotIn("Not known", visible_text(unread))  # the box says it once; no empty sections repeat it
        empty = ap.render_next_steps({"queue": {"state": "ok", "drafts": []}}, csrf_token="t")
        self.assertIn("<h2>Nothing needs you</h2>", empty)
        self.assertNotIn('class="task-primary"', empty)
        # AGE-3184 live 12-15: no "Social media posts: 0 waiting / No suggested posts." x3 under "Nothing needs you".
        self.assertNotIn('class="task-list"', empty)
        self.assertNotIn("0 waiting", empty)
        # AGE-3184 census 12-17: with no suggestion the page says what it is, not how approving works (nothing to
        # approve); the caveat stays wherever a suggestion is shown, waiting (above) or decided (below).
        self.assertIn('<p class="purpose">Posts, website updates and follow-up letters we suggest.</p>', empty)
        for page in (empty, unread):
            self.assertNotIn("Approving records", page)
            self.assertNotIn("Approve or turn down each one", page)
        self.assertIn(ap.NEXT_CAVEAT, html)
        self.assertNotIn("Approve or turn down each one", html)  # the box says "Read each one, then approve it ..."
        # Nearest allowed: a kind with only a decided suggestion keeps its section (0 waiting) and folded card;
        # the other kinds, with none, have no section.
        decided = [dict(d, status="rejected", reason="not now") for d in self.load()["queue"]["drafts"]
                   if d["kind"] == "next-social-post"][:1]
        self.assertEqual(len(decided), 1)
        page = ap.render_next_steps({"queue": {"state": "ok", "drafts": decided}}, csrf_token="t")
        self.assertIn("<h2>Social media posts: 0 waiting</h2>", page)
        self.assertEqual(page.count('class="task-list"'), 1)
        self.assertIn('<details class="fold">', page)
        self.assertIn(ap.NEXT_CAVEAT, page)  # a decided card can read "Approved to post": still say nothing is posted

    def test_a_saved_choice_on_a_suggestion_keeps_its_status_and_is_never_promised(self):
        # AGE-3184 (sibling of the #2372 RETURN): the next records update can defer or refuse a saved choice (a stale
        # revision), so the card never says it "takes effect"; the card's own status stays first.
        card = lambda note: ap._step_card({"kind": "next-followup-letter", "id": "d" * 64, "agency_id": "caltrans",
                                           "request_id": "agency-wide", "status": "pending",
                                           "body": "B", "evidence": {"wording": "template"}, "pending_apply": note},
                                          1, "approved-to-send", None)
        saved = card("pending apply: approve")
        self.assertNotIn("takes effect", saved)
        self.assertLess(saved.index("Waiting for you."), saved.index(
            '<p role="status">Your choice is saved but not used yet. A later records update may use it or '
            'turn it down.</p>'))
        refused = card("not applied: stale_revision")
        self.assertIn("Your last choice here could not be used. Technical details say why.", refused)
        self.assertNotIn("not used yet", refused)

    def test_who_approved_or_turned_down_a_suggestion_reads_as_the_address(self):
        # AGE-3184: a console sign-in is stored as "<email> via Access"; the card names the address only.
        card = lambda **row: ap._step_card({"kind": "next-followup-letter", "id": "d" * 64, "agency_id": "caltrans",
                                            "request_id": "agency-wide", "body": "B", "evidence": {}} | row,
                                           1, "approved-to-send", None)
        signed_in = ap.access_actor("owner@example.invalid")
        self.assertIn("<p>Approved by owner@example.invalid.</p>", card(status="approved", approved_by=signed_in))
        self.assertIn("<p>Turned down by owner@example.invalid.</p>", card(status="rejected", actor=signed_in))
        self.assertIn("<p>Turned down by Deflock owner agent.</p>", card(status="rejected", actor="deflock-owner-agent"))

    def test_a_waiting_suggestion_past_the_row_limit_is_shown_and_counted(self):
        # Contract: the count and the one button cover every waiting suggestion. Believable bug: the row limit cut
        # the queue (in id order) before waiting ones were put first, so a decided row could push a waiting one off
        # the page and the page said "0 waiting".
        extra = aq.add_draft(self.project, item_id=sha(40), kind="next-social-post", agency_id="caltrans",
                             request_id="agency-wide", body="BODY-second-social",
                             evidence={"wording": "template", "why": "WHY-second"}, source_run_id=RUN)
        social = [r for r in aq.load_queue(self.project) if r["kind"] == "next-social-post"]
        first, second = social  # queue (id) order
        aq.reject(self.project, first["id"], "G", "not now")
        waiting_body = second["body"]
        self.assertIn(extra["id"], (first["id"], second["id"]))
        with mock.patch.object(ap, "ROW_LIMIT", 1):
            html = self.get()[2]
        self.assertIn("<h2>Social media posts: 1 waiting</h2>", html)
        self.assertIn(waiting_body, html)
        self.assertIn("<h2>3 suggestions wait for you</h2>", html)
        self.assertIn("1 more not shown here.", html)
        self.assertNotIn(first["body"], html)  # the decided one is the one cut


class MailboxPanelTests(ServerCase):
    """The Mailbox cell and the optional post-approve placement hook (fake IMAP, nothing is sent)."""

    def setUp(self):
        super().setUp()
        private = Path(self.tmp.name) / "private"
        private.mkdir(mode=0o700)
        pw = private / "pw"
        pw.write_text("synthetic-secret\n")
        pw.chmod(0o600)
        self.cfg = private / "mail.json"
        self.cfg.write_text(json.dumps({"host": "imap.example.invalid", "user": "records@campaign.example",
                                        "password_file": str(pw), "folder": "Drafts"}))
        self.cfg.chmod(0o600)
        self.appended = []
        outer = self

        class Fake:
            def select(self, folder, readonly=False):
                return "OK", [b"1"]

            def uid(self, command, *args):
                return "OK", [b""]

            def append(self, folder, flags, date, raw):
                outer.appended.append((folder, flags, raw))
                return "OK", [b"done"]

            def logout(self):
                return "BYE", []
        real = md.place
        patch = mock.patch.object(md, "place", side_effect=lambda *a, **k: real(
            *a, factory=lambda config, password: Fake(), **k))
        self.place_mock = patch.start()
        self.addCleanup(patch.stop)

    def page(self, server):
        return Http(server.server_address[1]).send("GET", "/dashboard", headers={"Content-Length": None,
                                                                        "Content-Type": None})[2]

    def approve(self, server):
        ident = self.draft_row["id"]
        if getattr(self, "sig", None) is None:
            self.sig = self.signer.sign(aq.approval_payload(self.project, ident))
        sig = self.sig
        return Http(server.server_address[1]).post("/approvals/approve", {"body": self.row(ident)["body"], "expected_revision": str(self.row(ident)["revision"]), 
            "csrf_token": server.csrf_token, "id": ident, "signature": sig})

    def test_approve_places_one_draft_and_the_cell_shows_it(self):
        server = self.start(mail_drafts_config=str(self.cfg))
        self.assertNotIn("<dt>Mailbox</dt>", self.page(server))  # pending, nothing placed
        status, headers, _ = self.approve(server)
        self.assertEqual((status, headers["location"]), (303, "/"))
        self.assertEqual(self.row()["status"], "approved")
        self.assertEqual(len(self.appended), 1)
        self.assertEqual((self.appended[0][0], self.appended[0][1]), ('"Drafts"', "(\\Draft)"))
        page = self.page(server)
        self.assertIn("In Drafts (not threaded: thread_not_found)", page)
        self.assertIn("Draft only. Nothing has been sent.", page)
        self.assertIn(md.placements(self.project)[0]["fingerprint"], page)
        self.assertIn('href="mid:rec-', page)
        # replaying the same signature makes no second draft
        self.assertEqual(self.approve(server)[0], 303)
        self.assertEqual(len(self.appended), 1)

    def test_placement_failure_keeps_the_approval_and_is_shown(self):
        server = self.start(mail_drafts_config=str(self.cfg.parent / "missing.json"))
        self.assertEqual(self.approve(server)[0], 303)
        self.assertEqual(self.row()["status"], "approved")
        self.assertEqual(self.appended, [])
        self.assertIn("Placement failed: config_unavailable", self.page(server))

    def test_an_unconfirmed_placement_record_is_never_a_plain_success(self):
        """#2232 RETURN x5 (2): the Drafts APPEND ran and its journal row is committed, but the directory sync after
        the rename failed (journal_unsynced). The approve POST answers 503 "not yet confirmed", never a 303, and the
        row is not relabelled failed; a later approve replay adds no second draft."""
        from tests.records.test_correspondence_delegated import dir_sync_fails_after_rename
        server = self.start(mail_drafts_config=str(self.cfg))
        calls = []
        with dir_sync_fails_after_rename(calls, names=(md.JOURNAL,)):
            status, headers, page = self.approve(server)
        self.assertEqual((status, calls), (503, ["dir"]))
        self.assertNotIn("location", headers)
        self.assertIn("Approved. The copy in Drafts is not confirmed yet", page)
        self.assertIn("Nothing was sent.", page)
        self.assertEqual(self.row()["status"], "approved")
        self.assertEqual(len(self.appended), 1)
        self.assertEqual([p["state"] for p in md.placements(self.project)], ["placed"])
        self.assertEqual(self.approve(server)[0], 303)  # the disk confirms now: an ordinary replay
        self.assertEqual(len(self.appended), 1)

    def test_next_steps_approval_never_places_a_mail_draft(self):
        evidence = {"wording": "template", "why": "W", "proposals": []}
        step = aq.add_draft(self.project, item_id=sha(90), kind="next-social-post", agency_id="caltrans",
                            request_id="agency-wide", body="BODY-social", evidence=evidence, source_run_id=RUN)
        server = self.start(mail_drafts_config=str(self.cfg))
        sig = self.signer.sign(aq.approval_payload(self.project, step["id"]))
        status, _, _ = Http(server.server_address[1]).post("/approvals/approve", {"body": self.row(step["id"])["body"], "expected_revision": str(self.row(step["id"])["revision"]), 
            "csrf_token": server.csrf_token, "id": step["id"], "signature": sig})
        self.assertEqual(status, 303)
        self.place_mock.assert_not_called()
        self.assertEqual(self.appended, [])
        self.assertFalse((self.project / "approvals" / "mail-drafts.jsonl").exists())

    def test_without_the_flag_no_placement_is_attempted(self):
        server = self.start()
        self.assertEqual(self.approve(server)[0], 303)
        self.assertEqual(self.row()["status"], "approved")
        self.place_mock.assert_not_called()
        self.assertFalse((self.project / "approvals" / "mail-drafts.jsonl").exists())
        self.assertIn("Not placed yet", self.page(server))

    def test_cell_for_each_journal_state(self):
        ident = self.draft_row["id"]
        self.approve(self.start())
        base = {"schema": md.SCHEMA, "queue_id": ident, "at": "2026-11-05T00:00:00Z"}
        rev = self.row()["revision"]
        rows = [dict(base, revision=rev, state="placed", message_id="<rec-x@c.example>", folder="Drafts",
                     fingerprint="f" * 64, threaded=True, thread_reason=None),
                dict(base, revision=rev - 1, state="superseded", superseded_by=rev)]
        path = self.project / "approvals" / "mail-drafts.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        path.chmod(0o600)
        page = ap.render_dashboard(self.load())
        self.assertIn("In Drafts (threaded)", page)
        self.assertIn("superseded by revision %d" % rev, page)
        # an edited (pending) row says its earlier revision is in Drafts and that the new text is not placed
        aq.edit(self.project, ident, "op", "newer text")
        self.assertIn("is in Drafts; the edited text is not placed until it is approved",
                      ap.render_dashboard(self.load()))
        # a corrupt journal is a named, content-free diagnostic and does not hide the queue
        path.write_text("{bad")
        self.assertIn("journal_invalid", ap.render_dashboard(self.load()))


class StaticAndCliTests(Base):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", "panel", *args], cwd=REPO,
                              capture_output=True, text=True, timeout=120)

    def test_static_render_cli_no_socket_or_actions(self):
        self.full()
        out = Path(self.tmp.name) / "snap.html"
        args = ["--project", str(self.project), "--run-id", RUN, "--run-report", str(self.project / "report.json"),
                "--as-of", AS_OF, "--no-system", "--render", str(out)]
        done = self.run_cli(*args)
        self.assertEqual(done.returncode, 0, done.stderr)
        first = out.read_bytes()
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        html = first.decode()
        self.assertRegex(html, r'</header><div class="data-age"[^>]*>'
                         r'Live project data · Static snapshot rendered 16:00 PT, 2026-11-04</div>')
        self.assertEqual(html.count('class="data-age"'), 1)
        self.assertEqual({"mail", "documents", "stages", "findings", "deadlines", "drafts"} - parse(html).ids, set())
        self.assertNotIn("<form", html)
        self.assertNotIn("csrf", html)
        self.assertNotIn("<textarea", html)
        self.assertIn("Static snapshot — decisions unavailable", html)
        for bound in ("1", "168"):
            self.assertEqual(self.run_cli(*args, "--stale-hours", bound).returncode, 0)
        self.assertEqual(out.read_bytes(), first)  # deterministic with fixed inputs
        self.assertEqual([p.name for p in out.parent.iterdir() if p.name.startswith(".snap")], [])
        # refusals leave sources and any existing output untouched
        before = tree_state(self.project)
        link = Path(self.tmp.name) / "link.html"
        link.symlink_to(out)
        fifo = Path(self.tmp.name) / "fifo.html"
        os.mkfifo(fifo)
        for target in (link, fifo, self.queue, self.project / "report.json",
                       self.outputs / "received-items.json", self.ledger):
            bad = self.run_cli(*args[:-1], str(target))
            self.assertEqual(bad.returncode, 1, target)
        self.assertEqual(tree_state(self.project), before)
        self.assertEqual(out.read_bytes(), first)
        linked = Path(self.tmp.name) / "d"
        linked.symlink_to(self.tmp.name)
        self.assertEqual(self.run_cli(*args[:-1], str(linked / "x.html")).returncode, 1)

    def test_help_and_invalid_args_do_no_io(self):
        done = self.run_cli("--help")
        self.assertEqual(done.returncode, 0)
        self.assertIn("docs/RECORDS-ADMIN-PANEL.md", done.stdout)
        self.assertIn("--stale-hours", done.stdout)
        missing = Path(self.tmp.name) / "nope"
        for extra in (["--run-id", "../x"], ["--run-id", "."], ["--run-id", RUN, "--as-of", "2026-13-40"],
                      ["--run-id", RUN, "--port", "99999", "--actor", "me"], ["--run-id", RUN],
                      ["--run-id", RUN, "--actor", "bad\x07", "--port", "9"]):
            bad = self.run_cli("--project", str(missing), *extra)
            self.assertEqual(bad.returncode, 2, extra)
        self.assertFalse(missing.exists())
        out = Path(self.tmp.name) / "snap.html"
        for value in ("0", "169", "2.5"):
            bad = self.run_cli("--project", str(missing), "--run-id", RUN, "--no-system",
                               "--render", str(out), "--stale-hours", value)
            self.assertEqual(bad.returncode, 2, value)
            self.assertFalse(out.exists())

    def test_build_server_is_loopback_only(self):
        for kw in ({"port": -1}, {"port": 70000}, {"port": "80"}, {"actor": " "}, {"actor": "a\nb"}):
            args = {"actor": "me", "port": 0, **kw}
            with self.assertRaises(ap.PanelError):
                ap.build_server(self.project, RUN, **args)
        server = ap.build_server(self.project, RUN, actor="me")
        self.addCleanup(server.server_close)
        self.assertEqual(server.server_address[0], "127.0.0.1")
        with self.assertRaises(TypeError):
            ap.build_server(self.project, RUN, actor="me", host="0.0.0.0")
        with mock.patch.object(ap.http.server, "HTTPServer") as bind:
            for value in (0, 169, 2.5, "13", True):
                with self.assertRaisesRegex(ap.PanelError, "stale_hours_invalid"):
                    ap.build_server(self.project, RUN, actor="me", stale_hours=value)
            bind.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class SendPanelTests(ServerCase):
    """The Approve and send control and POST /send refusals. Nothing here reaches a mailbox or SMTP."""

    def setUp(self):
        super().setUp()
        ident = self.draft_row["id"]
        self.sig = self.signer.sign(aq.approval_payload(self.project, ident))
        aq.approve(self.project, ident, {"kind": "ssh", "signature": self.sig})
        rev = self.row()["revision"]
        path = self.project / "approvals" / "mail-drafts.jsonl"
        path.write_text(json.dumps({"schema": md.SCHEMA, "queue_id": ident, "revision": rev, "state": "placed",
                                    "message_id": "<rec-x@c.example>", "folder": "Drafts", "fingerprint": "f" * 64,
                                    "threaded": True, "thread_reason": None, "at": "2026-11-05T00:00:00Z"}) + "\n")
        path.chmod(0o600)
        private = Path(self.tmp.name) / "private"
        private.mkdir(mode=0o700)
        self.send = private / "send.json"
        self.send.write_text(json.dumps({
            "enabled": True, "smtp_host": "smtp.example.invalid", "smtp_user": "u", "smtp_password_file": "/nope",
            "imap_config": "/nope", "outbox_path": str(Path(self.tmp.name) / "outbox" / "outbox.sqlite")}))
        self.send.chmod(0o600)
        self.stop = self.project / "approvals" / "SEND-STOP"
        self.stop.write_text("")
        self.stop.chmod(0o600)

    def page(self, server):
        return Http(server.server_address[1]).send("GET", "/dashboard", headers={"Content-Length": None,
                                                                        "Content-Type": None})[2]

    def fields(self, server, **over):
        base = {"csrf_token": server.csrf_token, "id": self.draft_row["id"], "fingerprint": "f" * 64,
                "signature": "sig", "to": "", "confirm": ""}
        base.update(over)
        return base

    def test_button_is_disabled_with_the_reason_while_the_kill_file_exists(self):
        server = self.start(send_config=str(self.send))
        page = self.page(server)
        self.assertIn("<button type=\"button\" disabled>Approve and send</button>", page)
        self.assertIn(ms.REASONS["kill_switch"], page)
        self.assertNotIn('action="/send"', page)
        status, _, body = Http(server.server_address[1]).post("/send", self.fields(server))
        self.assertEqual(status, 409)
        self.assertIn("kill_switch", body)
        status, _, body = Http(server.server_address[1]).send("GET", "/send?id=" + self.draft_row["id"], headers={
            "Content-Length": None, "Content-Type": None})
        # AGE-3184: the send check says why in words; the code is only under Technical details.
        self.assertIn("Not sent. Sending is stopped by the emergency stop. Nothing has changed.", body)
        self.assertNotIn("kill_switch", visible_text(body))

    def test_button_appears_only_when_on_and_never_in_a_static_snapshot(self):
        self.stop.unlink()
        server = self.start(send_config=str(self.send))
        page = self.page(server)
        self.assertIn('<form method="get" action="/send">', page)
        self.assertEqual(page.count('action="/send"'), 1)  # one draft, one button; no send-all
        self.assertNotIn("Approve and send", ap.render_dashboard(self.load(send_config=str(self.send))))
        plain = self.start()
        self.assertNotIn("Approve and send", self.page(plain))

    def test_post_send_is_strict_and_needs_a_configured_console(self):
        server = self.start(send_config=str(self.send))
        http = Http(server.server_address[1])
        self.assertEqual(http.post("/send", self.fields(server, csrf_token="wrong"))[0], 403)
        short = self.fields(server)
        del short["confirm"]
        self.assertEqual(http.post("/send", short)[0], 400)
        self.assertEqual(http.post("/send", dict(self.fields(server), extra="1"))[0], 400)
        self.assertEqual(http.post("/send", self.fields(server, id="zz"))[0], 400)
        self.assertEqual(http.post("/send", self.fields(server), headers={"Origin": "http://evil.example"})[0], 403)
        plain = self.start()
        self.assertEqual(Http(plain.server_address[1]).post("/send", self.fields(plain))[0], 404)
        self.assertEqual(Http(plain.server_address[1]).send("GET", "/send?id=" + self.draft_row["id"], headers={
            "Content-Length": None, "Content-Type": None})[0], 404)
        # none of the strict refusals reached the send path, so nothing was logged
        self.assertFalse((self.project / "approvals" / "mail-send.jsonl").exists())
