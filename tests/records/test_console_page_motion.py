"""The Oversight page (/motion, AGE-6489), on synthetic requests built by the real timeline producer.

Contract: for one run the page says what the Agencies page says (how many requests, how many past due, who each one
waits on), and says it about the right request. Believable bugs: totals agree while two requests carry each other's
colour, stage or dates (the swap test); a request with no dates gets a guessed one or vanishes; a stage this page does
not know drops out of the count; an old "Review the draft" step asks G again after he decided; an unreadable request
list reads as zero requests.
"""
import re
import tempfile
import unittest
from collections import Counter
from datetime import date, datetime, timezone
from html import unescape
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_board as cb, console_page_motion as motion
from campaign_tool.records.outcomes import mail_views, timeline as tl
from tests.records.test_console_board import RUN, TODAY, clock, put, row
from tests.records.test_console_copy import banned_words, served, shouted_words, visible_text
from tests.records.test_console_journal import Journal
from tests.records.test_console_model import RUN as LIVE_RUN

QUEUE = {"state": "ok", "rows": [], "ready_mail": ()}
NO_CLOCK = {"state": "unknown", "basis": None, "base_due": None, "extended_due": None, "due": None}
CHIP = re.compile(r'<a class="chip (\w+)" href="([^"]+)" title="([^"]+)">(.*?)<small>(.*?)</small>', re.S)


def sent(agency, request, day, kind="send_request"):
    return {"idempotency_key": agency + request + day, "kind": kind, "agency_id": agency, "request_id": request,
            "sent_at": day + "T18:00:00Z", "state": "sent", "message_id": "<m@example.test>"}


def note(agency, request, kind, day, n, **extra):
    return {"event_id": "e%d" % n, "agency_id": agency, "request_id": request, "type": kind, "date": day,
            "actor": "op", **extra}


def requests():
    late = clock(state="past_due_reminder", due="2026-10-20")
    return [row("ash", "R-1", late, action="follow up"), row("ash", "R-2"),
            row("birch", "R-3", clock(due="2026-11-12"), action="follow up"),
            row("cedar", "R-4", clock(**NO_CLOCK)),
            row("dogwood", "R-5", clock(basis="submission_proxy", due="2026-11-18")),
            row("elm", "R-6", clock(state="determined", determination_at="2026-10-30"), action="record answer"),
            row("fir", "R-7", clock(due="2026-11-30")),
            row("gum", "R-8", clock(state="determined"), status="closed")]


OUTBOX = [sent("ash", "R-1", "2026-10-10"), sent("ash", "R-2", "2026-10-30"), sent("birch", "R-3", "2026-11-02"),
          sent("fir", "R-7", "2026-10-01"), sent("fir", "R-7", "2026-10-25", "send_followup")]
MANUAL = [note("ash", "R-2", "acknowledged", "2026-11-01", 1),
          note("ash", "R-2", "promised date", "2026-11-01", 2, new_date="2026-11-14"),
          note("fir", "R-7", "production", "2026-11-04", 3, summary="<b>3 files</b>"),
          note("birch", "R-3", "call", "2026-11-03", 4, summary="Asked for time")]
DRAFTS = [{"id": "d1", "agency_id": "dogwood", "request_id": "R-5", "kind": "reply-extension", "status": "pending",
           "created_at": "2026-11-02T00:00:00Z"}]


class Page(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)

    def write(self, register=None, outbox=OUTBOX, manual=MANUAL, drafts=DRAFTS, change=None, items=()):
        doc = tl.build_timeline({"as_of": TODAY.isoformat(), "requests": register or requests()},
                                {"items": list(items)}, drafts, outbox, manual, run_id=RUN)
        if change:
            change(doc["requests"])
        put(self.project / "run-outputs" / RUN / "outcomes/timeline.json", doc)
        return doc

    def page(self, today=TODAY, queue=QUEUE, **kw):
        self.write(**kw)
        return motion.render(cb.load(self.project, RUN), today, queue)

    def chips(self, page):
        """{request name: (column, who it waits on, next step, second line)} as the page shows them."""
        found = {}
        for column, body in re.findall(r'<section class="stage" id="stage-([\w-]+)">(.*?)</section>', page, re.S):
            shown = CHIP.findall(body)
            self.assertIn(" <span>%d</span></h3>" % len(shown), body)  # the column's own count is its chips
            for who, _href, step, name, line in shown:
                key = visible_text(name).strip()
                self.assertNotIn(key, found)
                found[key] = (column, who, unescape(step), visible_text(line).strip())
        return found


    def days(self, page):
        """[(day heading, what it holds)] of the next-days strip, in page order."""
        section = page.split('id="next-days"')[1].split("</section>")[0]
        return [(visible_text(day), visible_text(body).strip()) for day, body in re.findall(
            r"<li[^>]*><strong>([^<]+)</strong>(.*?)(?=<li[^>]*><strong>|</ol>)", section, re.S)]


class SameAsTheAgenciesPage(Page):
    def test_the_same_run_gives_the_same_counts_on_both_pages(self):
        self.write()
        paths = ["/motion", "/board"] + ["/board?filter=" + k for k in ("overdue", "waiting", "ours", "closed")]
        pages = {path: text for path, (status, text) in served(self.project, paths).items() if status == 200}
        self.assertEqual(sorted(pages), sorted(paths))
        listed = {path: text.count('<section aria-label="') for path, text in pages.items() if path != "/motion"}
        (total, late), = re.findall(r"(\d+) requests · (\d+) past due", pages["/board"])
        page = pages["/motion"]
        kpis = [int(n) for n in re.findall(r"<strong>(\d+)</strong>", page.split('<div class="kpis">')[1])[:5]]
        opened, overdue, agency, team, you = kpis
        self.assertEqual((opened + listed["/board?filter=closed"], overdue), (int(total), int(late)))
        self.assertEqual((overdue, agency, team + you),
                         tuple(listed["/board?filter=" + k] for k in ("overdue", "waiting", "ours")))
        self.assertEqual(kpis, [7, 1, 2, 4, 1])  # a fixture with a zero in it would prove nothing
        chips = self.chips(page)
        self.assertEqual(len(chips), opened)
        self.assertEqual(Counter(who for _, who, _, _ in chips.values()), {"agency": agency, "team": team, "you": you})
        ring = page.split('id="waiting-on"')[1].split("</section>")[0]
        for count, words in ((agency, "waiting on agencies"), (team, "waiting on our team"), (you, "waiting on you")):
            self.assertIn("%d %s" % (count, words), visible_text(ring))
        self.assertIn("1 closed request is not shown.", page)
        self.assertNotIn("GUM", page.split('id="latest"')[0])

    def test_swapping_two_requests_keeps_every_total_and_moves_only_those_two(self):
        # Totals cannot see two requests that carry each other's facts, so each chip is checked against its own request.
        def swap(rows):
            a, b = (next(r for r in rows if r["request_id"] == ref) for ref in ("R-2", "R-3"))
            for key in ("stage", "clocks", "overdue_marks", "next_action", "events", "extension_chain"):
                a[key], b[key] = b[key], a[key]

        before, after = self.page(), self.page(change=swap)
        totals = [re.findall(r"<strong>([^<]+)</strong>", p.split('<div class="kpis">')[1])[:5] for p in (before, after)]
        self.assertEqual(totals[0], totals[1])
        columns = [re.findall(r"<h3>([^<]+) <span>(\d+)</span></h3>", p) for p in (before, after)]
        self.assertEqual(columns[0], columns[1])
        one, two = self.chips(before), self.chips(after)
        ash, birch = "ASH · request 2", "BIRCH"
        self.assertEqual(one[ash], ("acknowledged", "agency", "Next: Wait for their answer.",
                                    "sent Oct 30 · answer due Nov 9 · they gave Nov 14"))
        self.assertEqual(one[birch], ("asked", "team", "Next: The team writes a follow-up for you to review.",
                                      "sent Nov 2 · answer due Nov 12"))
        self.assertEqual((two[ash], two[birch]), (one[birch], one[ash]))
        self.assertEqual({k: v for k, v in two.items() if k not in (ash, birch)},
                         {k: v for k, v in one.items() if k not in (ash, birch)})
        gave = "\u25c6 Date they gave us: "
        self.assertEqual([dict(self.days(p))["Sat, Nov 14"] for p in (before, after)], [gave + ash, gave + birch])


class WhoALetterLeavesItWith(Page):
    """After a letter the timeline gives every request to the coordinator. A step that only waits is the agency's, on
    every console page; a step with work in it stays the team's. Requests come from the real mail producer, because a
    hand-written owner is what hid this: the live list held no request waiting on an agency (12-21)."""
    # filing kind -> (agency, who it waits on); "followup" is a letter sent after the request's own day
    LETTERS = {"auto_reply": ("alder", "agency"), "submission": ("aspen", "agency"),
               "acknowledgement": ("beech", "agency"), "sent": ("cherry", "agency"), "followup": ("hazel", "agency"),
               "status": ("larch", "team"), "deflection": ("maple", "team"), "records": ("oak", "team"),
               "reply": ("pine", "team")}

    @staticmethod
    def letter(agency, kind, day="2026-11-03"):
        return {"item_id": "m-" + agency, "kind": "other", "received_at": day + "T18:00:00Z", "agency_id": agency,
                "request_id": "R-" + agency, "filing": {
                    "kind": "sent" if kind == "followup" else kind, "at": day + "T18:00:00Z", "basis": "thread",
                    "agency_id": agency, "request_id": "R-" + agency, "draft_id": "x-" + agency, "revision": 1}}

    def mailed(self, clocks=None, **kw):
        self.write(register=[row(agency, "R-" + agency, (clocks or {}).get(kind),
                                 submitted_at="2026-10-01" if kind == "followup" else None)
                             for kind, (agency, _) in self.LETTERS.items()],
                   items=[self.letter(agency, kind) for kind, (agency, _) in self.LETTERS.items()],
                   outbox=[], manual=[], **{"drafts": [], **kw})

    def test_each_mail_step_is_on_the_same_side_on_every_page(self):
        self.assertEqual(set(self.LETTERS), set(mail_views.STEPS))  # a new step must be given a side here
        self.mailed()
        pages = {path: text for path, (_, text) in served(self.project, [
            "/motion", "/board?filter=waiting", "/board?filter=ours", "/agency?agency=hazel", "/"]).items()}
        chips = self.chips(pages["/motion"])
        for kind, (agency, who) in self.LETTERS.items():
            with self.subTest(kind=kind):
                self.assertEqual(chips[agency.upper()][1:3], (who, "Next: " + mail_views.STEPS[kind]))
                listed = [f for f in ("waiting", "ours") if ">%s<" % agency.upper() in pages["/board?filter=" + f]]
                self.assertEqual(listed, ["waiting" if who == "agency" else "ours"])
        self.assertIn("<h2>Waiting for the agency</h2>", pages["/agency?agency=hazel"])
        waiting = pages["/"].split('<section id="waiting">')[1].split("</section>")[0]
        self.assertEqual({a for a, _ in self.LETTERS.values() if ">%s<" % a.upper() in waiting},
                         {a for a, who in self.LETTERS.values() if who == "agency"})

    def test_a_draft_for_g_and_a_late_reply_keep_their_own_side(self):
        late = clock(state="past_due_reminder", due="2026-10-20")
        self.mailed(clocks={"followup": late}, drafts=[{
            "id": "d1", "agency_id": "cherry", "request_id": "R-cherry", "kind": "reply-extension",
            "status": "pending", "created_at": "2026-11-04T00:00:00Z"}])
        chips = self.chips(motion.render(cb.load(self.project, RUN), TODAY, QUEUE))
        self.assertEqual(chips["CHERRY"][1], "you")
        hazel = chips["\u26a0\ufe0e HAZEL"]  # still theirs to answer, and marked late
        self.assertEqual(hazel[1], "agency")
        self.assertIn("past due since Oct 20", hazel[3])

    def test_one_agency_with_a_waiting_and_a_working_request_keeps_both_sides_in_either_order(self):
        def two(first, second):
            items = [dict(self.letter("hazel", kind), item_id="m-" + ref, request_id=ref) for ref, kind in (first, second)]
            for item in items:
                item["filing"].update(request_id=item["request_id"], draft_id="x-" + item["request_id"])
            self.write(register=[row("hazel", ref) for ref, _ in (first, second)], items=items, outbox=[], manual=[],
                       drafts=[])
            pages = {p: text for p, (_, text) in served(self.project, ["/motion", "/agency?agency=hazel"]).items()}
            self.assertIn("<h2>Next for the team</h2>", pages["/agency?agency=hazel"])  # the work is not hidden
            return [who for _, who, _, _ in sorted(self.chips(pages["/motion"]).values(), key=lambda c: c[2])]

        waits, works = ("R-1", "acknowledgement"), ("R-2", "reply")
        self.assertEqual(two(waits, works), ["team", "agency"])  # "Check what ..." sorts before "Watch for ..."
        self.assertEqual(two(works, waits), ["team", "agency"])

    def test_an_answered_request_waiting_on_a_follow_up_has_no_answer_date_ahead_or_missed(self):
        for due in ("2026-10-20", "2026-11-20"):
            with self.subTest(due=due):
                self.mailed(clocks={"followup": clock(state="determined", due=due, determination_at="2026-10-15")})
                pages = {p: text for p, (_, text) in served(self.project, ["/motion", "/board", "/"]).items()}
                self.assertEqual(self.chips(pages["/motion"])["HAZEL"][1], "agency")
                line = visible_text(pages["/board"].split("<summary>HAZEL<span>")[1].split("</span>")[0])
                self.assertTrue(line.endswith("· Waiting for them"), line)
                item, = [i for i in pages["/"].split('<section id="waiting">')[1].split("</section>")[0].split("<li>")
                         if ">HAZEL<" in i]
                self.assertIn("They answered before; waiting for their next reply", item)
                self.assertNotIn("due", visible_text(item).casefold())
                self.assertEqual(banned_words(item), [])


class Facts(Page):
    def test_a_request_with_no_dates_says_so_and_no_other_request_does(self):
        page = self.page()
        chips = self.chips(page)
        self.assertEqual(chips["CEDAR"], ("not-sent", "team", "Next: The team works out when the answer is due.",
                                          "no dates on record yet"))
        self.assertEqual(sum("no dates on record yet" in c[3] for c in chips.values()), 1)
        # No send day is held for this one, but its answer date is: neither "no dates" nor a guessed send day.
        self.assertEqual(chips["DOGWOOD"][3], "answer due Nov 18")
        # Answered, with no send day held: the answer's own day is a date on record, so "no dates" would be false.
        self.assertEqual(chips["ELM"][3], "last news Oct 30")
        self.assertNotIn("CEDAR", page.split('id="next-days"')[1].split("</section>")[0])
        self.assertNotIn("None", visible_text(page))

    def test_each_stage_has_a_column_and_an_unknown_one_is_still_counted(self):
        def stage(name):
            def change(rows):
                rows[2]["stage"] = name
            return change

        expected = {"sent": "asked", "acknowledged": "acknowledged", "extended": "acknowledged",
                    "determined": "answered", "denied": "answered", "no_records": "answered", "produced": "records",
                    "analysed": "records", "follow_up_sent": "followed-up",
                    "not_started": "asked", "drafted": "asked",  # it has a send day, so it is never "Not sent"
                    "follow_up_drafted": "asked",  # written, not sent: it stays where its events put it
                    "a_later_stage": "unknown", None: "unknown"}
        self.assertEqual(set(tl.STAGES) - set(expected), set())
        for name, column in expected.items():
            with self.subTest(stage=name):
                page = self.page(change=stage(name))
                chips = self.chips(page)
                self.assertEqual((chips["BIRCH"][0], len(chips)), (column, 7))
                self.assertEqual("Stage not known" in page, column == "unknown")

    def test_the_next_days_start_today_and_hold_answer_dates_and_dates_they_gave(self):
        page = self.page()
        days = self.days(page)
        self.assertEqual((len(days), days[0][0], days[-1][0]), (14, "Thu, Nov 5 (today)", "Wed, Nov 18"))
        held = {day: what for day, what in days if what}
        self.assertEqual(held, {"Mon, Nov 9": "Due: ASH · request 2", "Thu, Nov 12": "Due: BIRCH",
                                "Sat, Nov 14": "\u25c6 Date they gave us: ASH · request 2",
                                "Wed, Nov 18": "Due: DOGWOOD"})
        self.assertIn("1 of the 3 answer dates above is an estimate", page)
        self.assertIn("We do not know when the answer is due for", self.page(outbox=OUTBOX + [
            sent("cedar", "R-4", "2026-11-01")]))

    def test_today_is_the_pacific_day(self):
        self.write()
        evening = datetime(2026, 11, 6, 2, 0, tzinfo=timezone.utc)  # Nov 5, 6 PM in California
        with mock.patch.object(motion, "datetime", wraps=datetime) as clock_now:
            clock_now.now.return_value = evening
            (status, page), = served(self.project, ["/motion"]).values()
        self.assertEqual(status, 200)
        self.assertEqual(self.days(page)[0][0], "Thu, Nov 5 (today)")

    def test_latest_movement_is_only_what_happened(self):
        later = MANUAL + [note("birch", "R-3", "call", "2026-11-04", 5, summary="Corrected", corrects="e4"),
                          note("birch", "R-3", "call", "2026-12-25", 6, summary="Not yet")]
        self.write(manual=later)
        found = motion.latest(cb.load(self.project, RUN), TODAY)
        self.assertEqual([r["day"] for r in found], sorted((r["day"] for r in found), reverse=True))
        self.assertLessEqual(max(r["day"] for r in found), TODAY)
        self.assertNotIn("draft", {r["kind"] for r in found})
        self.assertNotIn(date(2026, 11, 3), {r["day"] for r in found})  # the note that was corrected
        self.assertIn(date(2026, 11, 4), {r["day"] for r in found})

    def test_plain_words_and_record_text_is_escaped(self):
        rows = requests()
        rows[2]["agency"] = '<img src=x onerror="1">'
        page = self.page(register=rows)
        self.assertNotIn("<img", page)
        self.assertNotIn("<b>3 files", page)
        self.assertNotIn("<form", page)
        self.assertEqual(banned_words(page), [])
        self.assertEqual(shouted_words(page, names=tuple(r["agency"] for r in rows)), [])


class Unread(Page):
    def test_an_unreadable_request_list_is_not_zero_requests(self):
        self.write()
        (self.project / "run-outputs" / RUN / "outcomes/timeline.json").write_text("{not json")
        page = motion.render(cb.load(self.project, RUN), TODAY, QUEUE)
        self.assertIn("We could not load the request list", page)
        for text in ('class="kpis"', 'class="stage"', 'id="to-dos"'):
            self.assertNotIn(text, page)

    def test_an_unreadable_draft_list_never_says_nothing_needs_you(self):
        closed = [r for r in requests() if r["request_id"] == "R-8"]
        self.assertIn("Nothing needs you.", self.page(register=closed))
        page = self.page(register=closed, queue={"state": "unavailable", "code": "queue_invalid"})
        self.assertNotIn("Nothing needs you.", page)
        self.assertIn("Letters to approve: not known.", page)
        self.assertIn("Every request is closed.", page)


class DecidedSinceTheUpdate(Journal):
    """The timeline is written by the records update; G decides afterwards. His old step must not ask him again."""

    def test_a_saved_approval_replaces_the_old_step(self):
        drafts = [{"id": self.pending_id, "agency_id": "caltrans", "request_id": "req-1", "kind": "reply-extension",
                   "status": "pending", "created_at": "2026-11-02T00:00:00Z"}]
        put(self.live / "run-outputs" / LIVE_RUN / "outcomes/timeline.json", tl.build_timeline(
            {"as_of": "2026-11-05", "requests": [row("caltrans", "req-1")]}, {"items": []}, drafts, [], [],
            run_id=LIVE_RUN))
        self.make_export()
        self.up()
        ask = "Review the draft: Reply to an extension."
        page = self.get("/motion")
        self.assertIn(ask, page)
        self.assertIn('<a href="/approve">1 letter to approve</a>', page)
        self.assertEqual(self.decide("/approvals/approve", id=self.pending_id, signature="sig")[0], 303)
        page = self.get("/motion")
        self.assertNotIn(ask, page)
        self.assertNotIn("letter to approve", page)
        self.assertIn(motion.DECIDED, page)
        self.assertIn("1</strong>waiting on you", page)  # the count stays the Agencies page's for this run

    def test_the_step_follows_this_draft_only(self):
        ask = "Review the draft: Reply to an extension."
        asked = {"next_action": "approve, edit or reject the pending reply-extension draft", "owner": "G",
                 "agency_key": "ash", "request_id": "R-2", "ledger_request_id": "L-R-2"}
        draft = {"id": "d1", "kind": "reply-extension", "agency_id": "ash", "request_id": "L-R-2", "status": "pending"}
        for change, ready, step in (
                ({}, {"d1"}, ask), ({}, set(), motion.HELD),  # held: Approve does not offer it, so neither does this page
                ({"status": "approved"}, set(), motion.DECIDED),
                ({"pending_apply": "pending apply: approve"}, set(), motion.DECIDED),
                ({"pending_apply": "pending apply: edit"}, {"d1"}, ask),
                ({"pending_apply": "not applied: STALE_REVISION"}, {"d1"}, ask),
                ({"status": "approved", "request_id": "R-9"}, set(), ask),  # another request's draft proves nothing
                ({"status": "approved", "agency_id": "elm"}, set(), ask),
                ({"status": "approved", "kind": "fee-reply"}, set(), ask)):
            with self.subTest(change=change, ready=ready):
                self.assertEqual(motion._step(asked, {"state": "ok", "rows": [{**draft, **change}]}, ready), step)
        self.assertEqual(motion._step(asked, {"state": "unavailable"}, set()), ask)
        held, approved = {**draft, "id": "d2"}, {**draft, "id": "d3", "status": "approved"}
        for rows, ready, step in (([held, draft], {"d1"}, ask), ([approved, held], set(), motion.HELD),
                                  ([approved, draft], {"d1"}, ask)):
            for order in (rows, rows[::-1]):  # one draft still on Approve is still G's, whatever is beside it
                self.assertEqual(motion._step(asked, {"state": "ok", "rows": order}, ready), step)


if __name__ == "__main__":
    unittest.main()
