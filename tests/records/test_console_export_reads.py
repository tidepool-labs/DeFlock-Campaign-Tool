"""The console serves a copy of the project (an export). A page that looks for a file the copy never holds takes
"missing" for an answer. The guard opens every page and names each such look, with the line of code that asked."""
import builtins
import difflib
import html
import io
import json
import os
import re
import sqlite3
import traceback
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import approval_queue as aq, console_export, console_home, console_snapshot, denial_log
from campaign_tool.records.extraction_ledger import ExtractionLedgerAdapter
from campaign_tool.records.ledger import store
from campaign_tool.records.outcomes import received_items
from tests.records import test_console_board as board, test_console_comparison as comparison, test_console_facts as facts
from tests.records import test_outcome_factsheets as _fs
from tests.records.test_console_board import put
from tests.records.test_console_calendar import with_settings
from tests.records.test_console_copy import visible_text
from tests.records.test_console_journal import Journal, holding_line
from tests.records.test_console_model import SEND_ROW
from tests.records.test_console_run import make as make_report

# By hand, for test_console_routes too: it holds the console's own table against this list.
GET_PATHS = (
    "/", "/board", "/agency", "/approve", "/review", "/findings", "/findings/review", "/drafts", "/next-steps",
    "/timeline", "/calendar", "/calendar.ics", "/asks", "/changes", "/decisions", "/documents", "/document", "/page",
    "/ocr-review", "/facts", "/comparison", "/packets", "/public-updates", "/site-prs", "/oversight", "/settings",
    "/holds", "/health", "/runs", "/run", "/coverage", "/automation", "/jobs", "/golive", "/stages", "/redactions",
    "/manual-event", "/phone-approve.js", "/motion")
CODE = str(Path(console_export.__file__).resolve().parents[1]) + os.sep
RUNS = RUN, RUN2, RUN3, RUN4 = ["run_202611%dT150000Z_ab12cd34" % day for day in range(10, 14)]
CAMPAIGN = {"schema_version": 1, "campaign_id": "cedar-civic", "display_name": "Cedar Civic", "law_package": "us-xx",
            "timezone": "UTC"}
SAME = 4  # pages of one kind (the same path and field names) that are opened: enough for each kind of row


class Watch:
    """While on, every name below root that is looked up, with the campaign_tool lines that asked."""
    CALLS = ((os, "open"), (os, "stat"), (os, "lstat"), (os, "scandir"), (os, "listdir"), (builtins, "open"),
             (io, "open"), (sqlite3, "connect"))

    def __init__(self, root):
        self.root, self.seen, self.page = str(root), {}, None

    def __enter__(self):
        self.patches = [mock.patch.object(owner, name, self._wrap(getattr(owner, name))) for owner, name in self.CALLS]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *_):
        for patch in reversed(self.patches):
            patch.stop()

    def _wrap(self, real):
        def call(path=".", *args, **kwargs):
            self._note(path, kwargs.get("dir_fd"))
            return real(path, *args, **kwargs)
        return call

    def _note(self, path, dir_fd):
        if isinstance(path, int):  # an open descriptor: its name was noted when it was opened
            return
        name = os.fsdecode(path)
        if name.startswith("file:"):
            name = urllib.parse.unquote(name[5:].partition("?")[0])
        if dir_fd is not None:
            name = os.path.join(os.readlink("/proc/self/fd/%d" % dir_fd), name)
        name = os.path.normpath(name)
        if self.page is None or not (name + os.sep).startswith(self.root + os.sep):
            return
        lines = [(f.filename[len(CODE):], f.lineno) for f in traceback.extract_stack() if f.filename.startswith(CODE)]
        self.seen.setdefault((name, tuple("%s:%d" % line for line in lines[-6:])), set()).add(self.page)


class PageText:
    """Stands in for received_items._current_units. In a copy it gives no text, only a code; at_hand: the project's text."""
    OUTSIDE = "payload_outside_project_evidence"

    def __init__(self, processing):
        self.real, self.processing = received_items._current_units, processing
        self.at_hand, self.page, self.refused = False, None, {}

    def __call__(self, db, processing, *args, **kwargs):
        got = self.real(db, self.processing if self.at_hand else processing, *args, **kwargs)
        if self.OUTSIDE in got[1]:
            lines = [(f.filename[len(CODE):], f.lineno) for f in traceback.extract_stack() if f.filename.startswith(CODE)]
            self.refused.setdefault(self.page, set()).add(" > ".join("%s:%d" % line for line in lines[-4:]))
        return got


def false_statements(copy, full):
    """[(what the copy says, what the page says with the text at hand)] where the two differ and the copy does not say
    "not known here" or "not available here". Leaving words out is fine when the copy says so elsewhere on the page."""
    once = re.compile(r"(?:(?:issued|expires|nonce): |DTSTAMP:)\S+").fullmatch  # new on every look: a phone's proof, a calendar's stamp
    full, copy = ([t for t in (" ".join(html.unescape(t).split()) for t in re.split(r"<[^>]*>|\n", page)) if t and not once(t)]
                  for page in (full, copy))
    open_about = re.compile(r"\bnot (?:known|available) here\b", re.I).search
    said, out = any(map(open_about, set(copy) - set(full))), []
    for kind, a, b, c, d in difflib.SequenceMatcher(None, full, copy, autojunk=False).get_opcodes():
        for piece in [] if kind == "equal" else copy[c:d] or [""]:
            words = iter(" ".join(full[a:b]).split())
            if not open_about(piece) and not (said and all(word in words for word in piece.split())):
                out.append((piece, " / ".join(full[a:b])))
    return out


class CopyReads(Journal):
    """One project with every optional file, exported and served the way the installed console is."""

    private, document, enroll = (_fs.FactSheetsTests.private, _fs.FactSheetsTests.document, _fs.FactSheetsTests.enroll)

    def setUp(self):
        super().setUp()
        self.project, processing, self.serial = self.live, self.live / "processing-v1", 0
        self.database, self.evidence = processing / "ledger.sqlite", processing / "artifacts" / "evidence"
        self.evidence.parent.mkdir(mode=0o700)
        self.adapter = ExtractionLedgerAdapter(database=self.database, evidence_root=self.evidence)
        with store.ledger(self.database) as con:
            con.execute("INSERT INTO runs VALUES('fixture','fixture','2041-01-01',NULL,'fixture',NULL,NULL,NULL,'fixture','{}')")
            con.execute("INSERT INTO agencies VALUES('alpha-pd','Alpha PD',NULL,NULL)")
            con.commit()
        self.refusal, _ = self.document(["We deny this request under Gov. Code section 9999."], "alpha-pd")
        for run in RUNS:
            self.run_outputs(run)
        for name, text in (("agency-retention.csv", "agency\n"), ("agency-aliases.tsv", "agency_key\talias\n"),
                           ("agency-roster.tsv", "agency_key\tagency\nalpha-pd\tAlpha PD\n"),
                           ("campaign.json", json.dumps(CAMPAIGN)),
                           ("followup-settings.json", json.dumps({"schema": "records-followup-settings-v1",
                                                                   "default": {"autonomy": "draft"}, "agencies": {}}))):
            (self.live / name).write_text(text)
            os.chmod(self.live / name, 0o600)
        for number, kind, evidence in ((3, "appeal-denial", {"item_id": "i-1"}), (4, "correspondence-draft", {}),
                                       (5, "message_link", {"candidates": [{"request_id": "R-1", "agency_id": "alpha-pd"}]})):
            aq.add_draft(self.live, item_id=str(number) * 64, kind=kind, agency_id="alpha-pd", request_id="L-R-1",
                         body="Please reconsider.", evidence=evidence, source_run_id=RUN)
        drafts = aq.load_queue(self.live)
        self.reply_id = next(r["id"] for r in drafts if r["kind"] == "appeal-denial")
        self.report = self.tmp / "runtime" / "synthetic" / "run-report.json"
        self.pages = ("/page?doc=%s&p=2" % ("a" * 12), "/run?id=" + RUN, *("/review?id=" + r["id"] for r in drafts))
        self.analysis = self.tmp / "analysis"
        self.analysis.mkdir(mode=0o700)

    def run_outputs(self, run):
        out = self.live / "run-outputs" / run
        register = {"schema": "records-request-register-v1", "as_of": "2026-11-05",
                    "requests": [board.row("alpha-pd", "R-1", board.clock(state="past_due_reminder", due="2026-10-20"),
                                           action="follow up"),
                                 board.row("alpha-pd", "R-2", request_date="2026-10-30")]}
        build_timeline = board.tl.build_timeline

        def build_for_register(_register, *args, **kwargs):
            return build_timeline(register, *args, **kwargs)

        # The timeline and register must describe the same fictional snapshot.
        with mock.patch.object(board, "RUN", run), mock.patch.object(board.tl, "build_timeline", build_for_register):
            board.build(self.live)
        answers = json.loads((out / "outcomes/response-items.json").read_text())
        answers["requests"][0]["ledger_request_id"] = "L-R-1"
        for number, ask in enumerate(answers["requests"][0]["asks"], 1):
            ask["ask_id"] = "ask-%d" % number
        answers["requests"][0]["asks"][0].update(rating="withheld", evidence=[
            {"item_id": "i-1", "page": 1, "quote": "Withheld under Government Code section 9999."}])
        answers["requests"][0]["asks"][1]["evidence"] = []
        put(out / "outcomes/response-items.json", answers)
        put(out / "outcomes/received-items.json", {"schema": "records-received-item-v1", "run_id": run, "items": [
            {"item_id": "i-%d" % n, "agency_id": "alpha-pd", "request_id": "R-%d" % n, "received_at": "2026-10-01T00:00:00Z",
             "kind": "denial", "original_sha256": sha, "extraction_status": "current", "findings": []}
            for n, sha in ((1, "a" * 64), (2, self.refusal))]})
        timeline = json.loads((out / "outcomes/timeline.json").read_text())  # request 2 was refused as a whole
        next(r for r in timeline["requests"] if r["request_id"] == "R-2")["events"].append(
            {"type": "denial", "date": "2026-10-28", "summary": "", "source": {"kind": "received_item", "item_id": "i-2"}})
        put(out / "outcomes/timeline.json", timeline)
        put(out / "outcomes/gap-proposals.json", {"schema": "records-gap-proposals-v1", "run_id": run, "agencies": []})
        put(out / "CURRENT-REQUEST-REGISTER.json", register)
        put(out / "agency-factsheets.json", facts.doc(run))
        put(out / "comparison.json", comparison.doc(run=run))
        put(out / "text-state.json", {"schema": "records-text-state-v1", "run_id": run, "records": []})

    def fill(self, dest):
        """What the export writes for a scanned page, a quoted page and a public line, without the documents behind them."""
        run = json.loads((dest / "EXPORT.json").read_text())["run_id"]
        holding_line(dest)
        for name, doc in (("ocr-pages.json", {
                "truncated": False, "counts": {"pending": 1, "confirmed": 0, "rejected": 0}, "rows": [
                    {"id": "a" * 64 + "-1", "original_sha256": "a" * 64, "page_no": 1, "confidence": 50, "bucket": "hold",
                     "derivative_sha256": "b" * 64, "state": "pending", "text": "Page", "text_code": None, "text_truncated": False}]}),
                          ("cited-pages.json", {"run_id": run, "pages": [], "not_exported": [
                              {"original_sha256": "a" * 64, "page": 2, "reason": "page_count"}]})):
            path = dest / "console-model" / name
            head = {k: v for k, v in json.loads(path.read_text()).items() if k in ("schema", "source_project_id")}
            path.write_text(json.dumps({**head, "state": "ok", **doc}))

    def make_export(self, run=RUN, mutate=None):
        """As after a records update: the run's report first, then the copy of that run."""
        report = {**make_report(RUNS.index(run), "ok"), "run_id": run}
        put(self.report, report)
        put(self.report.parent / "reports" / (run + ".json"), report)
        made = datetime.now(timezone.utc) + timedelta(minutes=RUNS.index(run))  # What changed needs the order of two copies
        with mock.patch.object(console_export, "datetime", mock.Mock(wraps=datetime, now=lambda zone: made)):
            return super().make_export(run, mutate)

    def up(self, **kw):
        super().up(run_report_path=str(self.report), analysis_root=str(self.analysis), **kw)


def every(change):
    """An export mutation that does the same to each file of the copy but its manifest."""
    def mutate(dest):
        for path in [p for p in sorted(dest.rglob("*")) if p.is_file() and p.name != console_export.MANIFEST]:
            change(path)
    return mutate


class Guard(CopyReads):
    def walk(self, watch, opened=lambda target, page: None):
        """Open every page, then up to SAME pages of each kind they link to. -> {path: statuses}"""
        queue = [*GET_PATHS, *self.pages]
        found, count, seen = {}, {}, set(queue)
        while queue:
            target = watch.page = queue.pop(0)
            status, page = self.request("GET", target)
            watch.page = None
            opened(target, page)
            found.setdefault(target.partition("?")[0], set()).add(status)
            for link in map(html.unescape, re.findall(r'href="(/[^"#]*)', page)):
                path, _, query = link.partition("?")
                kind = (path, tuple(sorted(urllib.parse.parse_qs(query))))
                if link not in seen and count.get(kind, 0) < SAME:
                    seen.add(link)
                    count[kind] = count.get(kind, 0) + 1
                    queue.append(link)
        return found

    def looked_for(self, name):
        """The name as the manifest would list it (this copy's own run as RUN); None outside the copies and the project."""
        path, exports = Path(name), self.root / "exports"
        if path.is_relative_to(self.live):
            return "the project itself: " + str(path.relative_to(self.live))
        if exports in path.parents:
            copy, *rest = path.relative_to(exports).parts
            return os.path.join("", *rest).replace("run-outputs/" + copy[17:], "run-outputs/RUN") or "."
        return None

    def held(self, healthy):
        """The names a page may look for: what this healthy copy lists or could list, and the folders of that."""
        held = {console_export.MANIFEST, *console_export.FILES}
        held.update(self.looked_for(healthy / rel) for rel in json.loads((healthy / console_export.MANIFEST).read_text())["files"])
        # SQLite keeps one database in up to four files; a reader looks for the other three before it opens the first.
        held.update(console_export.LEDGER + suffix for suffix in ("-wal", "-shm", "-journal"))
        held.update(str(folder) for name in list(held) for folder in Path(name).parents)
        return held

    def test_no_page_looks_for_a_file_the_copy_never_holds(self):
        self.make_export(RUN, self.fill)
        held = self.held(self.root / "exports" / self.make_export(RUN2, self.fill))
        self.up()
        problems = {}
        for state, run, change in (("healthy", RUN2, None), ("absent", RUN3, lambda path: path.unlink()),
                                   ("invalid", RUN4, lambda path: path.write_text("{not json"))):
            if change:
                self.make_export(run, every(change))
            with Watch(self.tmp) as watch:
                found = self.walk(watch)
            if state == "healthy":  # a page that refuses the request reads nothing, so it would prove nothing
                self.assertEqual({path for path, codes in found.items() if 200 not in codes}, set(), found)
            for (name, lines), pages in watch.seen.items():
                rel = self.looked_for(name)
                if rel is not None and rel not in held:
                    problems.setdefault((rel, lines), set()).update("%s (%s)" % (page, state) for page in pages)
        self.assertFalse(problems, "\n" + "\n".join("%s\n    asked by %s\n    on %s" % (
            rel, " > ".join(lines), ", ".join(sorted(pages))) for (rel, lines), pages in sorted(problems.items())))

    def test_no_page_takes_page_text_the_copy_does_not_hold_for_an_answer(self):
        """Every page that is refused a document's text is opened once more with the text at hand, and the two compared."""
        denial = next(e for e in denial_log.load(self.live, RUN)["entries"] if e["request_id"] == "R-2")
        aq.add_draft(self.live, item_id="6" * 64, kind="followup-playbook", agency_id="alpha-pd", request_id="R-2",
                     body="Please say which items you refuse.", source_run_id=RUN, evidence={
                         "pattern": "vague_answer", "asks_for": [1], "thread_item_id": "i-2", "vague_answer": {"entries": [
                             {"denial_id": denial["id"], "page": 1, "doc_sha256": self.refusal,
                              "quote": denial["agency_words"]["quote"]}]}})
        matched = next(e for e in denial_log.load(self.live, RUN)["entries"] if e["id"] == denial["id"])
        self.assertEqual(matched["reply"], "drafted")  # with the source text, the draft is verifiable
        self.make_export(RUN, self.fill)
        self.up()
        text, problems = PageText(self.live / "processing-v1"), []

        def opened(target, page):
            if target in text.refused:
                text.at_hand = True
                full = self.request("GET", target)[1]
                text.at_hand = False
                problems.extend("%s says %r; with the text: %r\n    asked by %s" % (
                    target, *pair, "\n        and ".join(sorted(text.refused[target]))) for pair in false_statements(page, full))
        with mock.patch.object(received_items, "_current_units", text):
            self.walk(text, opened)
        self.assertNotIn(None, text.refused)  # the second look did have the text
        self.assertLessEqual({"/", "/agency", "/documents", "/review"}, {t.partition("?")[0] for t in text.refused})
        if problems:
            self.fail("\n" + "\n".join(problems))


class TrueStatuses(CopyReads):
    """The four statuses that took a file missing from the copy for an answer."""
    AGENCY = "/agency?agency=alpha-pd"

    def drop(self, name):
        return lambda dest: (dest / "console-model" / name).unlink()

    def test_a_refusal_shows_the_state_of_our_reply(self):
        self.make_export()
        self.up()
        page = self.get(self.AGENCY)
        self.assertIn('<td>Draft ready - <a href="/review?id=%s">Review</a></td>' % self.reply_id, page)
        self.assertEqual(page.count("<td>Not drafted</td>"), 1)  # the refusal of request 2: nobody answered it yet
        self.assertIn(">1 refusals with no reply drafted<", self.get("/"))
        # The letter names the request by its other reference, and this run has no register to tie the two.
        (self.live / "run-outputs" / RUN2 / "CURRENT-REQUEST-REGISTER.json").unlink()
        self.write_sends(json.dumps({**SEND_ROW, "queue_id": self.reply_id}).encode() + b"\n")
        self.make_export(RUN2)
        self.assertIn("<h2>Refusal being answered</h2>", self.get("/review?id=" + self.reply_id))
        self.assertIn("<td>Sent</td>", self.get(self.AGENCY))
        for run, name in ((RUN3, "queue.json"), (RUN4, "sends.json")):  # not known is said, never "Not drafted"
            self.make_export(run, self.drop(name))
            page = self.get(self.AGENCY)
            self.assertIn("We could not load their refusals.", page, name)
            self.assertNotIn("Not drafted", page, name)
            self.assertNotIn("with no reply drafted", self.get("/"), name)

    def test_reminder_settings_the_copy_does_not_hold_are_not_known_never_off(self):
        self.make_export()
        self.up()
        home, calendar = visible_text(self.get("/")), visible_text(self.get("/calendar"))
        for page in (home, calendar):
            self.assertNotIn("Reminders are off", page)
            self.assertIn("The reminder settings are not known here", page)
        self.assertIn("so planned reminders are not on this calendar", calendar)
        # What does not depend on the settings is still said.
        path = self.live / "run-outputs" / RUN2 / "CURRENT-REQUEST-REGISTER.json"
        register = json.loads(path.read_text())
        register["requests"][0]["answer_arrived"] = {"state": "arrived_unrecorded"}
        put(path, register)
        self.make_export(RUN2)
        self.assertIn("A reply arrived. Record it first.", visible_text(self.get("/")))

    def test_home_does_not_call_a_week_without_the_reminders_complete(self):
        """With the settings a reminder is due in the week; the copy cannot know. Home says so once, at the count."""
        self.make_export()
        now = datetime(2026, 11, 5, 12, tzinfo=timezone.utc)
        copy = console_snapshot.SnapshotSource(console_snapshot.Pinner(str(self.root)).pin())
        copied = console_home.load(copy.pin.path, RUN, str(self.report), now, source=copy)
        with with_settings(self.live):
            known = console_home.load(copy.pin.path, RUN, str(self.report), now, source=copy)
        due = [[e["kind"] for e in m["calendar"]["rows"]].count("followup_draft_due") for m in (known, copied)]
        self.assertGreater(due[0], 0)
        self.assertEqual(due[1], 0)
        words = "We do not know the reminder plans here, so "
        self.assertNotIn(words, visible_text(console_home.render_home(known, "")))
        for rows in (copied["calendar"]["rows"], []):
            copied["calendar"]["rows"] = rows
            page = visible_text(console_home.render_home(copied, ""))
            self.assertIn(words + "the 7-day count may be low.", page)
            self.assertEqual(page.count(words), 1)
            self.assertNotIn("nothing due in the next 7 days", page.lower())  # neither the first line nor the list
            self.assertIn("%d due in the next 7 days" % len(rows) if rows else "cannot tell what is due in the next 7 days", page)

    def test_settings_says_that_sending_is_not_set_up(self):
        self.make_export()
        self.up()
        page = self.get("/settings")
        self.assertNotIn("Emergency stop", page)
        self.assertNotIn("records mail-send", page)  # that command is gone
        self.assertNotIn("<dl></dl>", page)
        self.assertIn("Sending is not set up. Nothing can be sent from here.", page)
        self.assertIn("Send settings file: not given to the console.", page)

    def test_agencies_names_the_campaign_and_its_law_and_counts_days_in_its_time_zone(self):
        name = self.make_export()
        self.up()
        self.assertEqual(json.loads((self.root / "exports" / name / "campaign.json").read_text()), CAMPAIGN)
        for path in ("/board", self.AGENCY):
            page = self.get(path)
            self.assertIn("Campaign: Cedar Civic (cedar-civic).", page)
            self.assertIn("date arithmetic from the law package (us-xx)", page)
        self.assertIn("Oct 1, 2026 (the day we got it)", page)  # 00:00 UTC; the day before in the default time zone
        (self.live / "campaign.json").unlink()
        name = self.make_export(RUN2)
        self.assertFalse((self.root / "exports" / name / "campaign.json").exists())
        page = self.get("/board")
        self.assertNotIn("Campaign:", page)
        self.assertIn("(Gov. Code § 7922.535)", page)

    def test_campaign_settings_that_are_refused_are_not_known_and_take_no_page_down(self):
        # docs/RECORDS-CAMPAIGN-CONFIG.md allows other keys for the time zone; the names are refused then.
        (self.live / "campaign.json").write_text(json.dumps({**CAMPAIGN, "name": "Cedar"}))
        name = self.make_export()
        self.up()
        for path in ("/", "/board", self.AGENCY, "/approve", "/calendar", "/oversight", "/timeline", "/motion", "/documents"):
            self.get(path)
        page = self.get("/board")
        self.assertIn("The campaign settings could not be read, so the campaign&#x27;s name and law are not known.", page)
        self.assertNotIn("Cedar", page)
        summary = json.loads((self.root / "exports" / name / "console-model" / "campaign-summary.json").read_text())
        self.assertIsNotNone(summary["counts"]["drafts_waiting"])


if __name__ == "__main__":
    unittest.main()
