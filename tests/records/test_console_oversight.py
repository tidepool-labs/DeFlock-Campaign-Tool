"""Screens E (oversight) and F (public updates), on synthetic run outputs (two invented agencies)."""
import http.client
import json
import re
import tempfile
import threading
import unittest
import urllib.parse
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_oversight as co
from campaign_tool.records import public_updates as pu
from tests.records import test_console_board as tcb
from tests.records import test_pipeline_health as tph
from tests.records.export_console import console_for
from tests.records.test_console_copy import banned_words, visible_text

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
T0 = int(NOW.timestamp())


def candidate(agency="ex", text_date="2026-11-04"):
    timeline = {"schema": "records-timeline-v1", "requests": [{
        "agency_key": agency, "agency": "Example PD", "request_id": "r1", "issues": [],
        "events": [{"type": "sent", "date": text_date, "source": {"kind": "outbox_receipt", "message_id": "<m@x>"}}]}]}
    return pu.generate(timeline, today="2026-11-05")[0][0]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name) / "project"
        self.project.mkdir()
        tcb.build(self.project)
        self.target = Path(tmp.name) / "runtime" / "t"
        (self.target / "reports").mkdir(parents=True)
        for finished, name in ((NOW - timedelta(hours=2), "recent"), (NOW - timedelta(hours=40), "old")):
            data = tph.report_for(finished, seq=1 if name == "old" else 2)
            extract = next(s for s in data["stages"] if s["name"] == "extract")
            extract["counts"] = {"input": 5, "output": 4, "failed": 0, "skipped": 1}
            extract["outcomes"] = [{"code": "PRESERVE_PENDING", "count": 2}, {"code": "EXTRACT_OK", "count": 3}]
            (self.target / "reports" / (data["run_id"] + ".json")).write_text(json.dumps(data))
            if name == "recent":
                (self.target / "run-report.json").write_text(json.dumps(data))
        self.report = str(self.target / "run-report.json")

    def model(self, **kw):
        return co.load(self.project, tcb.RUN, self.report, now=NOW)

    def put_lines(self, *cands, hold=False, post=False):
        pu.init(self.project)
        pu.propose(self.project, list(cands), now=T0)
        return [c["id"] for c in cands]


class ScreenE(Base):
    def test_now_stuck_and_needs_g_sections_from_real_shapes(self):
        m = self.model()
        self.assertEqual(len(m["runs"]["runs"]), 1)  # the 40 h old run is outside the 24 h window
        run = m["runs"]["runs"][0]
        self.assertEqual((run["items_in"], run["items_processed"], run["preserve_pending"]), (5, 4, 2))
        self.assertEqual([r["request_id"] for r in co.overdue_requests(m)], ["R-1"])
        self.assertEqual([x["host"] for x in co.expiring_links(m)], ["files.example.test"])
        page = co.render_oversight(m)
        for text in ("<h1>What needs attention</h1>", "<h2>1 request is past due</h2>", "<summary>Past due</summary>",
                     "has not answered in time. You sent the request on Sep 20, 2026.",
                     "<summary>1 request waiting on you</summary>",
                     "<summary>2 requests stuck on our side for 3 days or more</summary>", "nothing new for 35 days.",
                     "<summary>1 download link expires within 14 days</summary>",
                     "files.example.test (Alpha pd): the download link expires Nov 12, in 7 days.",
                     "The newest finished Nov 5, 2:00 AM and worked.", "2 documents are on hold.",
                     "Automatic posting is off. No update is waiting to post.",
                     "<p>No letters wait for your approval.</p>"):
            self.assertIn(text, page)
        self.assertEqual(page.count('class="task-primary"'), 1)  # one main button: the past-due requests
        self.assertIn('class="task-primary" href="/board?filter=overdue"', page)
        self.assertEqual(banned_words(page), [])  # run ids, stage and reason codes only under Technical details
        self.assertIn("run_20261105T095900Z_00000002", page.split('<details class="tech">', 1)[1])
        self.assertNotIn("<form", page)
        self.assertNotIn("0 updates", page)

    def test_a_site_with_no_agency_is_its_host_and_the_list_says_so_once(self):
        """AGE-3184 census 12-16: '<records portal site>: no agency recorded' on all 6 portal rows. A site
        with no agency is just its host; one sentence under the list says how many are not linked (all, or N of
        them); a linked site keeps its agency name; nothing is said when every site is linked. Same for the
        expiring-links list. Fails if 'no agency recorded' comes back on a row or the note repeats per row."""
        m = self.model()
        links = m["links"]["doc"]["links"]
        linked = next(x for x in links if x.get("host") == "files.example.test")
        bare = [dict(linked, host=h, agency_ids=[]) for h in ("a.example.test", "b.example.test")]

        def rendered(rows):
            with mock.patch.dict(m["links"]["doc"], {"links": rows}):
                page = co.render_oversight(m)
            self.assertNotIn("no agency recorded", page)
            self.assertEqual(banned_words(page), [])
            return page

        page = rendered([linked] + bare)
        portals = page.split("portals with download links", 1)[1].split("</details>", 1)[0]
        self.assertIn("<li>files.example.test (Alpha pd)</li>", portals)
        self.assertIn("<li>a.example.test</li><li>b.example.test</li>", portals)
        self.assertIn("<p>No agency is linked to 2 of these sites yet.</p>", portals)
        expiring = page.split("download links expire within", 1)[1].split("</details>", 1)[0]
        self.assertIn("a.example.test: the download link expires", expiring)
        self.assertIn("files.example.test (Alpha pd): the download link expires", expiring)
        self.assertEqual(expiring.count("No agency is linked"), 1)
        self.assertEqual(page.count("No agency is linked"), 2)  # once per list, never per row
        page = rendered(bare + [linked])  # the other order: same note, linked site still named
        self.assertEqual(page.count("<p>No agency is linked to 2 of these sites yet.</p>"), 2)
        self.assertIn("<li>files.example.test (Alpha pd)</li>", page)

        page = rendered(bare)
        self.assertEqual(page.count("<p>No agency is linked to these sites yet.</p>"), 2)
        page = rendered(bare[:1])
        self.assertEqual(page.count("<p>No agency is linked to this site yet.</p>"), 2)
        self.assertNotIn("No agency is linked", rendered([linked]))

    def test_a_step_several_requests_share_is_said_once(self):
        """Live 12-15: 'Next: The team checks the request, agency and dates.' on 10 of 17 stuck rows and 'Send the
        approved letter from your own email.' on 5 of 6 rows waiting on G. Each step is now said once, then the
        agencies under it, in order; a step only one request has keeps its single line."""
        m = self.model()

        def row(key, days, action, owner="coordinator"):
            return {"agency": key.title(), "agency_key": key, "request_id": "R-" + key, "idle_days": days,
                    "action": action, "owner": owner, "stage": "x"}
        check, send = "check request and dates", "send the approved follow-up"
        stuck = [row("alpha", 40, check), row("beta", 30, send), row("gamma", 20, check), row("delta", 9, check)]
        waits = [dict(row(k, 0, a), owner="G") for k, a in (("beta", send), ("gamma", send), ("alpha", "draft"))]
        with mock.patch.object(co, "stuck_requests", return_value=stuck), \
                mock.patch.object(co, "g_decisions", return_value=waits), \
                mock.patch.object(co.cb, "STEP_WORDS", {check: "The team checks the request."}):
            page = co.render_oversight(m)
        stuck_fold = page.split("stuck on our side", 1)[1].split("</details>", 1)[0]
        self.assertEqual(stuck_fold.count("The team checks the request."), 1)
        self.assertLess(stuck_fold.index("Alpha"), stuck_fold.index("Gamma"))
        self.assertLess(stuck_fold.index("Gamma"), stuck_fold.index("Delta"))
        self.assertIn("Delta</a>: nothing new for 9 days.</li>", stuck_fold)
        self.assertIn("Beta</a>: nothing new for 30 days. Next: Send the approved letter from your own email.",
                      stuck_fold)  # a step only one request has keeps its one line
        self.assertIn("4 requests stuck on our side", page)  # the count is still requests, not steps
        wait_fold = page.split("requests waiting on you", 1)[1].split("</details>", 1)[0]
        self.assertEqual(wait_fold.count("Send the approved letter from your own email."), 1)
        self.assertIn("Gamma</a></li>", wait_fold)
        self.assertIn("Alpha</a>: Open the agency to see the next step.", wait_fold)
        self.assertIn("<summary>3 requests waiting on you</summary>", page)
        self.assertEqual(banned_words(page.split('<details class="tech">', 1)[0]), [])

    def test_a_past_due_row_names_the_agency_once_as_its_link(self):
        """Live 12-15: 'Morro Bay has not answered in time. Open Morro Bay' on all 7 rows. The name in the sentence
        is now the link; a sentence that does not hold the name keeps the old 'Open ...' link."""
        page = co.render_oversight(self.model())
        late = page.split("<summary>Past due</summary>", 1)[1].split("</details>", 1)[0]
        self.assertEqual(late.count("ALPHA-PD"), 1, late)
        self.assertIn('<a href="/agency?agency=alpha-pd&amp;request=R-1#request-1">ALPHA-PD (request 1)</a> has not '
                      'answered in time.', late)
        self.assertNotIn(">Open ", late)
        with mock.patch.object(co.cb, "_late_text", return_value="A date has passed."):
            page = co.render_oversight(self.model())
        self.assertIn('A date has passed. <a href="/agency?agency=alpha-pd&amp;request=R-1#request-1">Open ALPHA-PD '
                      '(request 1)</a>', page)

    def test_an_agency_with_several_requests_says_which_one(self):
        """Census 12-16: 'Morro Bay Police Department: nothing new for 131 days.' then '... 103 days.' in one list,
        and one agency twice under Requests waiting on you. Each row of an agency with several requests names the
        request by its number on the agency page and opens it there; an agency's only request gets no number."""
        m = self.model()  # synthetic: alpha-pd has requests R-1 and R-2; the beta sheriff has R-3 (closed) and R-4
        page = co.render_oversight(m)
        stuck = page.split("stuck on our side", 1)[1].split("</details>", 1)[0]
        self.assertIn('<a href="/agency?agency=alpha-pd&amp;request=R-1#request-1">ALPHA-PD (request 1)</a>', stuck)
        self.assertIn('<a href="/agency?agency=alpha-pd&amp;request=R-2#request-2">ALPHA-PD (request 2)</a>', stuck)
        wait = page.split("waiting on you</summary>", 1)[1].split("</details>", 1)[0]
        self.assertIn(">ALPHA-PD (request 2)</a>", wait)
        self.assertEqual(banned_words(page.split('<details class="tech">', 1)[0]), [])
        # An agency with one request (or an unreadable request list) keeps the bare name and link.
        with mock.patch.object(co.cb, "agency_view", side_effect=lambda model, agency: [
                {"request_id": "R-1", "ledger_request_id": "L-R-1"}]):
            page = co.render_oversight(m)
        self.assertNotIn("(request ", page)
        self.assertIn('<a href="/agency?agency=alpha-pd">ALPHA-PD</a>', page)
        m["timeline"] = dict(m["timeline"], state="unavailable")
        self.assertNotIn("(request ", co.render_oversight(m))

    def test_stuck_means_ours_open_and_idle_over_72_hours(self):
        stuck = {s["request_id"]: s for s in co.stuck_requests(self.model())}
        self.assertIn("R-1", stuck)  # ball in our court, last dated event weeks old
        self.assertNotIn("R-3", stuck)  # closed
        later = co.load(self.project, tcb.RUN, self.report, now=datetime(2026, 9, 21, 12, 0, tzinfo=timezone.utc))
        self.assertNotIn("R-1", {s["request_id"] for s in co.stuck_requests(later)})  # not yet idle 72 h

    def test_pending_approvals_by_age(self):
        row = {"id": "a" * 64, "kind": "followup-missing-records", "agency_id": "alpha-pd", "request_id": "R-2",
               "status": "pending", "created_at": "2026-11-03T12:00:00Z"}
        rows = [row, dict(row, id="b" * 64, created_at="2026-11-05T09:00:00Z"), dict(row, id="c" * 64, status="approved")]
        with mock.patch.object(co.approval_queue, "load_queue", return_value=rows):
            m = self.model()
        self.assertEqual(co.pending_approvals(m), [])  # neither reply has evidence
        m["queue"]["ready_mail"] = {r["id"] for r in rows}
        got = co.pending_approvals(m)
        self.assertEqual([(p["id"][0], p["age_hours"]) for p in got], [("a", 48), ("b", 3)])

    def test_each_source_fails_alone_and_is_named(self):
        (self.target / "run-report.json").write_text("{not json")
        (self.project / "run-outputs" / tcb.RUN / "outcomes" / "release-links.json").unlink()
        m = self.model()
        self.assertEqual(m["links"]["state"], "unavailable")
        self.assertEqual(m["timeline"]["state"], "ok")
        self.assertEqual(m["health"]["state"], "ok")  # health reports the bad report itself
        page = co.render_oversight(m)
        self.assertIn("Some information could not be loaded: release links.", page)
        self.assertIn("Download links that expire within 14 days: not known", page)
        self.assertIn("links: unavailable (", page)  # the code stays under Technical details
        self.assertIn("R-1", page)
        no_report = co.load(self.project, tcb.RUN, None, now=NOW)
        self.assertEqual(no_report["runs"]["code"], "run_report_not_configured")
        page = co.render_oversight(no_report)
        self.assertIn("Updates: not known. The update history could not be read.", page)
        self.assertIn("Documents on hold: not known.", page)
        self.assertEqual(banned_words(page), [])

    def test_unread_approval_list_is_not_known_never_nothing_needs_you(self):
        """The failure a happy fixture hides: an unreadable approval list must not read as 0 letters or as nothing
        to do. With the timeline gone too, the task box says the page may be incomplete."""
        with mock.patch.object(co, "_load_queue", return_value={"state": "unavailable", "code": "queue_io"}):
            (self.project / "run-outputs" / tcb.RUN / "outcomes" / "timeline.json").unlink()
            page = co.render_oversight(self.model())
        self.assertIn("Letters to approve: not known", page)
        self.assertNotIn("Letters to approve: 0", page)
        self.assertNotIn("No letters wait for your approval.", page)
        self.assertIn("Nothing found, but some information could not be loaded, so this may be incomplete.", page)
        self.assertNotIn("Nothing is late or waiting for you.", page)
        # RETURN #2326: the heading itself must not read as an all-clear when a list that may hold work is unread
        self.assertIn('<section class="task"><h2>Could not check everything</h2>', page)
        self.assertNotIn("Nothing needs you", page)
        self.assertIn("could not be loaded: the request timeline, the approval list.", page)  # both named
        self.assertEqual(banned_words(page), [])
        self.assertNotIn('class="task-primary"', page)

    def test_either_unread_list_withholds_the_all_clear_heading(self):
        """RETURN #2326: with nothing known to do, the heading reads "Nothing needs you" only when both lists that
        hold G's work (the approval list and the request timeline) were read."""
        for gone in ("approval", "timeline"):
            with self.subTest(unread=gone), mock.patch.object(co, "overdue_requests", return_value=[]), \
                    mock.patch.object(co, "g_decisions", return_value=[]):
                m = self.model()
                m["queue" if gone == "approval" else "timeline"] = {"state": "unavailable", "code": "x"}
                page = co.render_oversight(m)
                self.assertIn("<h2>Could not check everything</h2>", page)
                self.assertNotIn("Nothing needs you", page)
        with mock.patch.object(co, "overdue_requests", return_value=[]), \
                mock.patch.object(co, "g_decisions", return_value=[]):
            self.assertIn("<h2>Nothing needs you</h2><p>Nothing is late or waiting for you.</p>",
                          co.render_oversight(self.model()))  # both lists read and empty: the real all-clear

    def test_letters_link_to_approve_with_plain_wait_and_unknown_age(self):
        row = {"id": "a" * 64, "kind": "followup-missing-records", "agency_id": "alpha-pd", "request_id": "R-2",
               "status": "pending", "created_at": "2026-11-03T12:00:00Z"}
        rows = [row, dict(row, id="b" * 64, created_at=None, kind="unknown-kind"),
                dict(row, id="c" * 64, created_at=None, kind="reminder-no-response")]
        with mock.patch.object(co.approval_queue, "load_queue", return_value=rows):
            m = self.model()
        m["queue"]["ready_mail"] = {r["id"] for r in rows}
        page = co.render_oversight(m)
        self.assertIn("<h2>2 letters wait for your approval</h2>", page)
        self.assertIn('class="task-primary" href="/approve">Approve letters</a>', page)
        self.assertEqual(page.count('class="task-primary"'), 1)
        self.assertIn('<a href="/approve?id=%s">alpha-pd</a>: ask for missing records, waiting 2 days.' % ("a" * 64), page)
        self.assertIn('<a href="/approve?id=%s">alpha-pd</a>: ' % ("c" * 64), page)
        self.assertIn("waiting time not known.", page)
        # RETURN #2326: a pending item that is not a letter is counted, never linked to a page that cannot open it
        self.assertNotIn("/approve?id=%s" % ("b" * 64), page)
        self.assertIn("1 other draft is also waiting, but not ready to approve here yet.", page)
        self.assertEqual(banned_words(page), [])

    def test_a_plain_letter_to_approve_does_not_repeat_letter(self):
        # AGE-3184 census 12-16: "Letters to approve" listed "<office>: letter, waiting 4 days." A plain letter says
        # only how long it has waited; another kind keeps its name, in either order.
        letter = {"id": "a" * 64, "kind": co.approval_queue.CORRESPONDENCE, "agency_id": "alpha-pd", "request_id": "R-2",
                  "status": "pending", "created_at": "2026-11-03T12:00:00Z"}
        other = dict(letter, id="c" * 64, kind="followup-missing-records")
        for rows in ([letter, other], [other, letter]):
            with self.subTest(first=rows[0]["kind"]), \
                    mock.patch.object(co.approval_queue, "load_queue", return_value=rows):
                m = self.model()
                m["queue"]["ready_mail"] = {r["id"] for r in rows}
                page = co.render_oversight(m)
                self.assertIn('<a href="/approve?id=%s">alpha-pd</a>: waiting 2 days.</li>' % ("a" * 64), page)
                self.assertIn('<a href="/approve?id=%s">alpha-pd</a>: ask for missing records, waiting 2 days.' % (
                    "c" * 64), page)
                self.assertNotIn(": letter,", page)
                self.assertEqual(banned_words(page), [])

    def test_each_count_is_said_once_first_and_never_as_zero(self):
        """Census 12-16: '2 letters wait for your approval' over 'Letters to approve: 2', 'Requests waiting on you: 6'
        with the count last, and 'Download links that expire within 14 days: 0'. The list the task box counts has
        no second count; the other headings put the count first; an empty list is one sentence, never 0. A list
        that could not be read still says not known."""
        row = {"id": "a" * 64, "kind": "followup-missing-records", "agency_id": "alpha-pd", "request_id": "R-2",
               "status": "pending", "created_at": "2026-11-03T12:00:00Z"}
        rows = [row, dict(row, id="b" * 64, kind="unknown-kind")]
        with mock.patch.object(co.approval_queue, "load_queue", return_value=rows):
            m = self.model()
        m["queue"]["ready_mail"] = {r["id"] for r in rows}
        page = co.render_oversight(m)  # the letters lead the task box; past due is now just another list
        self.assertIn("<h2>1 letter waits for your approval</h2>", page)
        self.assertIn("<summary>Letters to approve</summary>", page)
        self.assertIn("<summary>1 request past due</summary>", page)
        self.assertNotIn("<summary>Past due</summary>", page)
        self.assertIsNone(re.search(r"<summary>[^<]*: \d+</summary>", page), page)
        with mock.patch.object(co, "expiring_links", return_value=[]):
            m["queue"]["ready_mail"] = {"b" * 64}  # no letter the Approve page opens; one other draft waits
            page = co.render_oversight(m)
        self.assertIn("<summary>Past due</summary>", page)  # the task box now counts the past-due requests
        self.assertIn("<p>No letters wait for your approval.</p><p>1 other draft is also waiting, but not ready to "
                      "approve here yet. <a href=\"/drafts?state=pending\">", page)
        self.assertIn("<p>No download link expires soon.</p>", page)
        for gone in ("Letters to approve", "Download links that expire"):
            self.assertNotIn(gone, page)
        self.assertIsNone(re.search(r"\b0 (letters|download links|requests)\b|: 0\b", page), page)
        m["links"] = {"state": "unavailable", "code": "x"}
        self.assertIn("<summary>Download links that expire within 14 days: not known</summary>", co.render_oversight(m))
        self.assertEqual(banned_words(page), [])

    def test_messages_to_match_are_not_called_drafts(self):
        """Census 12-16: '54 other drafts are also waiting, but not ready to approve here yet.' All 54 were messages
        to match to a request. They are named so, with a link to only them; another pending item keeps the drafts
        sentence; neither is linked to the Approve page."""
        row = {"id": "a" * 64, "kind": "message_link", "agency_id": "alpha-pd", "request_id": "R-2",
               "status": "pending", "created_at": "2026-11-03T12:00:00Z"}
        for rows, other in (([row, dict(row, id="b" * 64)], False),
                            ([dict(row, id="c" * 64, kind="unknown-kind"), row], True)):
            with self.subTest(other=other), mock.patch.object(co.approval_queue, "load_queue", return_value=rows):
                m = self.model()
                m["queue"]["ready_mail"] = {r["id"] for r in rows}
                page = co.render_oversight(m)
                n = 1 if other else 2
                self.assertIn("<p>No letters wait for your approval.</p><p>%d message%s to match to a request. "
                              '<a href="/drafts?kind=message_link&amp;state=pending">See the messages to match</a></p>'
                              % (n, "" if n == 1 else "s"), page)
                self.assertEqual("other draft" in page, other)
                if other:
                    self.assertIn("1 other draft is also waiting, but not ready to approve here yet.", page)
                self.assertNotIn("/approve?id=", page)
                self.assertEqual(banned_words(page), [])

    def test_missing_timeline_degrades_without_error(self):
        (self.project / "run-outputs" / tcb.RUN / "outcomes" / "timeline.json").unlink()
        page = co.render_oversight(self.model())
        self.assertIn("Some information could not be loaded: the request timeline.", page)
        self.assertIn("Past due: not known", page)
        self.assertIn("Not known: the request timeline could not be read.", page)
        self.assertNotIn("Nothing is past due.", page)

    def test_escaping(self):
        m = self.model()
        m["links"]["doc"]["links"][0]["host"] = "<script>x</script>"
        page = co.render_oversight(m)
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)


class ScreenF(Base):
    def test_lines_by_state_and_switch_state(self):
        ids = self.put_lines(candidate(), candidate("ex2", "2026-11-03"))
        pu.retract(self.project, ids[1], "g", now=T0)
        m = self.model()
        self.assertEqual(m["public"]["switch"], "OFF")
        self.assertEqual([r["id"] for r in co.lines_in(m, "proposed")], [ids[0]])
        self.assertEqual([r["id"] for r in co.lines_in(m, "retracted")], [ids[1]])
        page = co.render_public(m, "tok")
        self.assertIn("We sent a public records request to Example PD.", page)
        self.assertIn(">Stop this update</button>", page)

    def test_killed_and_posted_undo_form(self):
        ids = self.put_lines(candidate())
        with mock.patch.object(pu, "_switch_state", return_value="ON"):
            pu.advance(self.project, now=T0)
            pu.advance(self.project, now=T0 + pu.HOLD_SECONDS + 1)
        m = self.model()
        self.assertEqual([r["id"] for r in co.lines_in(m, "posted")], [ids[0]])
        self.assertIn('value="%s"' % ids[0], co.render_public(m, "tok"))
        self.assertIn(">Take it down</button>", co.render_public(m, "tok"))
        pu.kill(self.project, "g", now=T0 + 10)
        self.assertEqual(self.model()["public"]["switch"], "KILLED")

    def test_missing_journal_is_empty_not_an_error_and_corrupt_journal_is_named(self):
        m = self.model()
        self.assertEqual((m["public"]["state"], m["public"]["lines"]), ("ok", []))
        self.assertFalse((self.project / pu.LOCK).exists())  # reading creates nothing
        (self.project / pu.JOURNAL).write_text("garbage\n")
        m = self.model()
        self.assertEqual(m["public"]["state"], "unavailable")
        page = co.render_public(m, "tok")
        self.assertIn("Some information could not be loaded: public updates.", page)
        self.assertIn("<h2>The public updates could not be read</h2><p>This does not mean there are none.", page)
        self.assertNotIn("Nothing needs you", page)  # an unreadable journal never reads as nothing waiting
        self.assertNotIn("<form", page)
        self.assertIn("Public updates journal: unavailable (journal_invalid)", page)  # the code, folded
        self.assertEqual(banned_words(page), [])

    def test_unread_packets_with_an_empty_journal_never_read_as_nothing_waiting(self):
        # RETURN #2336: a packet read failure became None and the task box said "Nothing needs you" while
        # packets could be waiting for G; the warning only came at the end of the page.
        def unreadable(now):
            raise co.public_packets.PacketError("fixture-packets-error")
        m = self.model()
        m["source"] = mock.Mock(packets_pending=unreadable)
        page = co.render_public(m, "tok")
        self.assertIn("<h2>The update packets could not be read</h2><p>Some may be waiting for your signature.", page)
        self.assertIn('class="task-primary" href="/packets">Open update packets</a>', page)
        self.assertNotIn("Nothing needs you", page)
        self.assertNotIn("No update is waiting to post", page)
        self.assertEqual(page.count("could not be read"), 1)  # AGE-3184: said once, in the box (no second line)
        self.assertEqual(banned_words(page), [])
        m["source"] = mock.Mock(packets_pending=lambda now: [])
        self.assertIn("<h2>Nothing needs you</h2><p>No update is waiting to post.</p>", co.render_public(m, "tok"))

    def test_a_signed_packet_does_not_wait_for_a_signature(self):
        # AGE-3184 live census 12-15: Public updates said "1 update packet waits for your signature" while the
        # packets page said "Nothing to sign. You signed 1 update." The packet reader lists signed packets too.
        # Fails if a signed packet, or one whose decision is saved, is counted as waiting. Nearest allowed: a
        # proposed packet, and one whose saved decision was refused, still wait (in either order), and the box says
        # so once.
        def packet(ident, status, note=None):
            row = {"id": ident, "status": status, "kind": "site_update", "agency_key": "alpha", "title": "t", "age_hours": 5}
            return row | ({"pending_apply": note} if note else {})

        m = self.model()
        signed, saved = packet("p1", "approved"), packet("p2", "proposed", "saved for the next update")
        m["source"] = mock.Mock(packets_pending=lambda now: [signed, saved])
        page = co.render_public(m, "tok")
        self.assertIn("<h2>Nothing needs you</h2><p>No update is waiting to post.</p>", page)
        self.assertNotIn("for your signature", page)
        waiting = [packet("p3", "proposed"), packet("p4", "proposed", "not applied: stale revision")]
        for rows in ([signed] + waiting, waiting[::-1] + [signed]):
            m["source"] = mock.Mock(packets_pending=lambda now, rows=rows: rows)
            page = co.render_public(m, "tok")
            self.assertIn("<h2>2 update packets wait for your signature</h2>", page)
            self.assertEqual(page.count("for your signature"), 1)
            self.assertIn("<h2>Waiting to post: 0</h2><p>No update is waiting.</p>", page)  # box is about packets
            self.assertEqual(banned_words(page), [])

    def section(self, page, anchor):
        return page.split('id="%s">' % anchor, 1)[1].split("</section>\n", 1)[0].split("</details>\n", 1)[0]

    def test_public_page_in_plain_words_with_one_main_button_per_state(self):
        # Believable bug: the page printed line ids, revisions, UTC times, "Auto-post switch: OFF", journal
        # notes and packet ids to G. Each state below must read in plain words, codes only in folded boxes,
        # one main button that goes to the most urgent lines, and the same form fields as before.
        a, b, c = candidate(), candidate("ex2", "2026-11-03"), candidate("ex3", "2026-11-02")
        ids = self.put_lines(a, b, c)
        page = co.render_public(self.model(), "tok")
        self.assertIn("<h2>3 updates wait to post</h2>", page)
        self.assertIn('class="task-primary" href="#line-1">Read the updates</a>', page)
        self.assertIn("<h2>Waiting to post: 3</h2>", page)
        # Census 12-16: "Posted: 0" and "Stopped or taken down: 0" were boxes that opened only to say so. Nothing
        # posted is one line (nothing is on the site); nothing stopped is not said; no heading shows a 0.
        self.assertIn('<p id="posted">No update has posted.</p>', page)
        self.assertNotIn("topped or taken down", page)
        self.assertIsNone(re.search(r"<summary>[^<]*: 0</summary>", page))
        self.assertIn('<p role="status">Automatic posting is off.</p>', page)
        self.assertEqual(page.count('action="/public-updates/approve-line"'), 3)
        self.assertEqual(page.count('action="/public-updates/retract"'), 3)
        self.assertEqual(page.count("<summary>Text to sign</summary>"), 3)
        # the signature box says "sign the words in Text to sign above": that box must come first
        self.assertLess(page.index("<summary>Text to sign</summary>"), page.index('name="signature"'))
        with mock.patch.object(pu, "_switch_state", return_value="ON"):
            pu.advance(self.project, now=T0)  # all three move to holding
        pu.retract(self.project, ids[2], "g", now=T0 + 5)
        with mock.patch.object(pu, "_switch_state", return_value="ON"):
            pu.advance(self.project, now=T0 + pu.HOLD_SECONDS + 1)  # the two left post
        m = self.model()
        self.assertEqual([len(co.lines_in(m, s)) for s in ("holding", "posted", "retracted")], [0, 2, 1])
        page = co.render_public(m, "tok")
        self.assertIn("<h2>Nothing needs you</h2><p>No update is waiting to post.</p>", page)
        self.assertNotIn('class="task-primary"', page)
        # Census 12-16: the box said "No update is waiting to post." and an empty "Waiting to post: 0" box below
        # said "No update is waiting." again. With nothing for G, the box says it once.
        self.assertNotIn("Waiting to post", page)
        self.assertEqual(visible_text(page).count("No update is waiting"), 1)
        self.assertIn("<summary>2 updates posted</summary>", page)
        self.assertIn("Posted Nov 5, 4:00 PM.", page)  # T0 + 12 h in Pacific time, not UTC
        self.assertIn("<summary>1 update stopped or taken down</summary>", page)
        self.assertIn("Stopped from this console.", self.section(page, "stopped"))
        self.assertEqual(page.count(">Take it down</button>"), 2)
        self.assertNotIn("approve-line", page)  # a posted or stopped line cannot be signed
        for text in (ids[0], "UTC", "Revision", "Auto-post", "Veto"):
            self.assertNotIn(text, page.split('<details class="tech">', 1)[0])
        self.assertEqual(banned_words(page), [])

    def test_lines_about_to_post_come_first_and_a_read_only_copy_has_no_form(self):
        ids = self.put_lines(candidate(), candidate("ex2", "2026-11-03"))
        with mock.patch.object(pu, "_switch_state", return_value="ON"):
            pu.advance(self.project, now=T0)
            m = self.model()
        page = co.render_public(m, "tok")
        self.assertIn("<h2>2 updates post soon</h2>", page)
        self.assertIn('class="task-primary" href="#line-1">Read the updates</a>', page)
        self.assertIn('<section class="line" id="line-1">', self.section(page, "posting-soon"))
        self.assertIn("Can post after Nov 5, 4:00 PM.", self.section(page, "posting-soon"))
        self.assertEqual(page.count('class="task-primary"'), 1)
        self.assertEqual(banned_words(page), [])
        read_only = co.render_public(m, None)
        self.assertNotIn("<form", read_only)
        self.assertIn("This is a read-only copy. Nothing can be changed here.", read_only)
        self.assertIn(pu.line_payload(self.project, ids[0]).decode(), read_only.replace("&#x27;", "'"))
        self.assertEqual(banned_words(read_only), [])
        # Automatic posting turned off again: the held lines no longer post by themselves, so they wait on G.
        page = co.render_public(self.model(), "tok")
        self.assertIn("<h2>2 updates wait to post</h2>", page)
        self.assertIn("<h2>On hold: 2</h2>", page)
        self.assertIn("On hold. It can post after Nov 5, 4:00 PM only if automatic posting is on, or if you sign it.",
                      page)
        self.assertNotIn("post soon", page)

    def test_a_signed_line_posts_soon_and_offers_no_second_signature(self):
        ids = self.put_lines(candidate(), candidate("ex2", "2026-11-03"))
        m = self.model()
        first = next(r for r in m["public"]["lines"] if r["id"] == ids[0])
        first.update(signed_revision=first["revision"], signed_by="owner@example.invalid")
        page = co.render_public(m, "tok")
        self.assertIn("<h2>1 update posts soon</h2>", page)
        place = [r["id"] for r in co.lines_in(m, "proposed")].index(ids[0]) + 1
        self.assertIn('class="task-primary" href="#line-%d"' % place, page)  # the button opens the signed line
        self.assertIn("Signed by owner@example.invalid for this exact text.", page)
        self.assertEqual(page.count('action="/public-updates/approve-line"'), 1)  # only the unsigned line
        # AGE-3184: a signed update may still be stopped or turned down, so it can post at a later records update,
        # never "posts at the next records update"; the unsigned line keeps its own sentence.
        self.assertEqual(page.count("for this exact text. A later records update can post it, even with automatic "
                                    "posting off.</p>"), 1)
        self.assertNotIn("next records update", page)
        self.assertIn("Not posted. It posts only if automatic posting is on, or if you sign it.", page)
        self.assertEqual(banned_words(page), [])

    def test_switch_buttons_only_make_things_safer_and_match_the_state(self):
        self.put_lines(candidate())
        m = self.model()
        for switch, off, stop in (("OFF", 0, 1), ("ON", 1, 1), ("KILLED", 0, 0), ("unavailable", 1, 1)):
            with self.subTest(switch=switch):
                m["public"]["switch"] = switch
                box = self.section(co.render_public(m, "tok"), "switch")
                self.assertEqual(box.count('action="/public-updates/off"'), off)
                self.assertEqual(box.count('action="/public-updates/kill"'), stop)
                self.assertNotIn("/public-updates/on", box)
        page = co.render_public(m, "tok")
        self.assertLess(page.index('id="waiting"'), page.index('id="switch"'))  # the lines first, the switch after

    def test_refused_lines_and_saved_choices_read_in_plain_words(self):
        ids = self.put_lines(candidate())
        m = self.model()
        m["public"]["lines"][0]["pending_apply"] = "pending apply: retract"
        m["public"]["pending_apply"] = "not applied: switch_stale"
        m["public"]["lines"].append(dict(m["public"]["lines"][0], id="f" * 16, state="refused", refusal="cap_day"))
        m["public"]["alerts"] = [{"code": "cap_day", "agency_key": "ex", "at": T0}]
        page = co.render_public(m, "tok")
        self.assertIn("Your choice is saved but not used yet. A later records update may use it or turn "
                      "it down.", page)
        self.assertNotIn("takes effect", page)  # the next update can still refuse it
        self.assertIn("Your last choice here could not be used. Technical details say why.", page)
        self.assertIn("<summary>1 update was not allowed</summary>", page)
        self.assertIn("Today’s limit of 10 updates was reached.", page)
        for code in ("pending apply: retract", "not applied: switch_stale", "cap_day", ids[0]):
            self.assertIn(code, page)  # kept for debugging, folded
        self.assertEqual(banned_words(page), [])

    def test_unfinished_last_line_is_ignored(self):
        self.put_lines(candidate())
        with open(self.project / pu.JOURNAL, "ab") as f:
            f.write(b'{"schema": "records-public-')
        self.assertEqual(len(self.model()["public"]["lines"]), 1)


class Server(Base):
    on_project = ("test_undo", "test_no_route", "test_controls")

    def setUp(self):
        super().setUp()
        self.server = console_for(self)(self.project, tcb.RUN, actor="tester", run_report_path=self.report, system=False)
        self.port = self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, origin=True, host=None):
        headers = {"Host": host or "127.0.0.1:%d" % self.port}
        if body is not None:
            headers.update({"Content-Type": "application/x-www-form-urlencoded", "Content-Length": str(len(body))})
        if origin:
            headers["Origin"] = "http://127.0.0.1:%d" % self.port
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as c:
            c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for k, v in headers.items():
                c.putheader(k, v)
            c.endheaders(body.encode() if body else None)
            r = c.getresponse()
            return r.status, r.read().decode()

    def post(self, path, **fields):
        fields.setdefault("csrf_token", self.server.csrf_token)
        return self.request("POST", path, urllib.parse.urlencode(fields))

    def test_pages_served(self):
        for path in ("/oversight", "/public-updates"):
            status, page = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertIn("noindex", page)
            self.assertEqual(banned_words(page), [])  # served pages in plain words too (AGE-3184)
        self.assertIn('href="/holds"', self.request("GET", "/oversight")[1])
        self.assertEqual(self.request("GET", "/oversight", host="evil.test")[0], 403)

    def test_undo_off_and_kill_work_and_refuse_bad_input(self):
        ids = self.put_lines(candidate())
        self.assertEqual(self.post("/public-updates/retract", id=ids[0], csrf_token="wrong")[0], 403)
        self.assertEqual(self.post("/public-updates/retract", id="zz")[0], 400)
        self.assertEqual(self.post("/public-updates/retract", id="0" * 16)[0], 409)  # unknown line
        self.assertEqual(self.request("POST", "/public-updates/off", "csrf_token=%s" % self.server.csrf_token, origin=False)[0], 403)
        self.assertEqual(self.post("/public-updates/off", extra="1")[0], 400)
        self.assertEqual(self.post("/public-updates/retract", id=ids[0])[0], 303)
        self.assertEqual(self.post("/public-updates/retract", id=ids[0])[0], 409)  # duplicate undo
        self.assertEqual(co.lines_in(self.model(), "retracted")[0]["retract_reason"], "undo")
        self.assertEqual(self.post("/public-updates/off")[0], 303)
        self.assertEqual(self.post("/public-updates/kill")[0], 303)
        self.assertEqual(self.model()["public"]["switch"], "KILLED")

    def test_no_route_can_turn_the_switch_on_or_approve(self):
        self.assertEqual(self.post("/public-updates/on")[0], 404)
        self.assertEqual(self.post("/public-updates/enable", signature="x")[0], 404)
        self.assertEqual(self.model()["public"]["switch"], "OFF")

    def test_controls_work_with_panel_actor_labels_the_journal_would_reject(self):
        self.server.actor = "Graham (operator)"
        ids = self.put_lines(candidate())
        self.assertEqual(self.post("/public-updates/retract", id=ids[0])[0], 303)
        self.assertEqual(co.lines_in(self.model(), "retracted")[0]["retract_reason"], "undo")
        self.assertEqual(self.post("/public-updates/off")[0], 303)
        self.assertEqual(self.post("/public-updates/kill")[0], 303)
        self.assertEqual(self.model()["public"]["switch"], "KILLED")


if __name__ == "__main__":
    unittest.main()
