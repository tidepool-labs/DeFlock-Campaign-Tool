"""GET /drafts: the read-only draft history over the existing queue reader (synthetic rows only)."""
import re
import threading
import unittest
from html import unescape
from unittest import mock
from urllib.parse import urlencode

from campaign_tool.records import admin_panel as ap, approval_queue as aq, console_page_drafts as drafts
from campaign_tool.records import ask_gate, ask_ledger, console_oversight, console_page_approve
from campaign_tool.records.console_home import PLAIN_KINDS
from tests.records.test_admin_panel import AS_OF, Http
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_model import RUN
from tests.records.test_console_snapshot import Panel, RUN3, RUN4

PRIVATE = "SECRET-BODY actor-x reason-y signature-z"


def setUpModule():
    # The fixtures are dated 2026. Pin "this year" to 2027 so every expected time keeps its year whatever the clock
    # says; DraftTimes below sets the year the fixtures are in.
    patcher = mock.patch.object(drafts, "_this_year", return_value=2027)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class Source:
    """Stands in for the queue reader of either mode: queue_rows() returns rows or raises."""
    snapshot = False

    def __init__(self, rows=None, error=None):
        self.rows, self.error = rows, error

    def queue_rows(self):
        if self.error:
            raise self.error
        return self.rows

    def ask_history(self):
        return None


class Handler:
    def __init__(self, path, source):
        self.path, self.options, self.sent = path, {"project": "unused", "source": source}, None

    def _send(self, status, body):
        self.sent = (status, body)

    def _fail(self, status, *_):
        self.sent = (status, "")


def get(source, path="/drafts"):
    handler = Handler(path, source)
    assert drafts.serve(handler) is True and handler.sent is not None
    return handler.sent


def synthetic():
    """One row per state and one per queue kind (plus an unmapped one); distinct change times, one in summer (PDT)."""
    kinds = sorted(drafts.KINDS) + ["unmapped-kind"]
    rows = []
    for n, kind in enumerate(kinds):
        rows.append({"id": "%064x" % n, "item_id": "i%d" % n, "kind": kind, "status": drafts.STATES[n % 5],
                     "agency_id": ("alpha-pd", "beta-sheriff")[n % 2], "request_id": "req-%d" % n, "revision": n,
                     "created_at": "2026-01-01T00:00:%02dZ" % n, "updated_at": "2026-01-02T10:00:%02dZ" % n,
                     "body": PRIVATE, "evidence": {"why": PRIVATE}, "actor": PRIVATE, "reason": PRIVATE,
                     "approval_evidence": {"signature_sha256": PRIVATE}, "pending_apply": PRIVATE, "edit_pending": True})
    rows[0]["updated_at"], rows[0]["created_at"] = "2026-07-01T19:30:00Z", "2026-06-30T07:05:00Z"
    return rows


def table(page):
    """[state code, what, agency, state in words, last changed, written, link] for each listed draft, open or folded.
    "Written X" (written and last changed at the same time) reads as X twice; "Date not known" as "not known" twice."""
    out = []
    for block in re.findall(r'<ul class="drafts">(.*?)</ul>', page, re.S):
        for state, href, head, sub, word, when in re.findall(
                r'<li data-state="([^"]*)"><a href="([^"]*)">(.*?)</a><span>(?:([^<]*?) · )?([^·<]*)</span><span>(.*?)</span></li>',
                block):
            # the agency is the link and the kind sits with the state; a message to match has no agency line when
            # its agency is not known (AGE-3184 12-16) and reads as its kind
            message = drafts._what(drafts.draft_templates.MESSAGE_LINK)
            if unescape(head) in (message, "A message to match"):
                what, name = message, sub or "Agency not known yet"
            else:
                # a plain letter's line is its state alone (AGE-3184 census 12-16): its kind reads as "Letter"
                what, name = sub or drafts._what(aq.CORRESPONDENCE), head
            both = re.fullmatch(r"Last changed (.*?) · written (.*)", when)
            changed, made = both.groups() if both else (("not known",) * 2 if when == "Date not known"
                                                        else (when.removeprefix("Written "),) * 2)
            out.append([unescape(c) for c in (state, what, name, word, changed, made, href)])
    return out


def requests(page):
    """Request references of the listed drafts, in list order, from the Technical details box."""
    return [unescape(r) for r in re.findall(r"<li>[^<]*: request ([^<]*), version \d+</li>", page)]


ONE = ("A records update checks it before it goes to your Drafts folder. It may be there already, so look in Drafts "
       "before you make another copy.")


class DraftHistory(unittest.TestCase):
    def test_shared_request_keeps_recipient_after_approval_without_rewriting_the_filing(self):
        envelope = {"to": "works@example.test"}
        row = dict(synthetic()[0], status="approved", kind=aq.CORRESPONDENCE, evidence={"envelope": envelope},
                   created_at=None)
        source = Source([row])
        choice = {"agency": "public-works", "envelope": ask_ledger.digest(envelope)}
        source.ask_history = lambda: {"custodians": {row["id"]: choice},
                                      "agencies": {"public-works": {"name": "Public Works"}}}
        source.send_results = lambda: []
        source.mail_drafts = lambda: [dict(queue_id=row["id"], revision=row["revision"], state="placed")]
        for target, label in ((envelope, "Public Works"), ({"to": "changed@example.test"}, "Unconfirmed office")):
            row["evidence"]["envelope"] = target
            status, page = get(source)
            self.assertEqual((status, table(page)[0][2]), (200, label))
            handler = Handler("/approve?done=" + row["id"], source)
            handler.options["run_id"] = None
            console_page_approve.serve(handler)
            self.assertIn("In your mail Drafts ✓ " + label, handler.sent[1])
            for view in (page, handler.sent[1]):
                self.assertNotIn("example.test", view)
                self.assertNotIn("alpha-pd", view)
        row["evidence"]["envelope"] = envelope
        self.assertEqual(get(source, "/drafts?agency=public-works")[0], 200)
        row["status"] = "pending"
        model = {"queue": console_oversight._load_queue("unused", source), "now": None}
        self.assertEqual(console_oversight.pending_approvals(model), [])
        model["queue"]["ready_mail"] = {row["id"]}  # downstream rendering of a cleared split-office reply
        self.assertEqual(console_oversight.pending_approvals(model)[0]["agency"], "Public Works")
        self.assertEqual(row["agency_id"], "alpha-pd")

    def test_drafts_history_includes_terminal_rows_without_private_fields(self):
        # Contract: every row the reader returns is listed, newest change first, metadata only. A pending-only
        # cut, a guessed "sent" label, a raw kind code or a leaked body/actor/signature fails here.
        rows = synthetic()
        status, page = get(Source(rows))
        self.assertEqual(status, 200)
        listed = table(page)
        self.assertEqual(len(listed), len(rows))
        self.assertEqual({r[0] for r in listed}, set(drafts.STATES))
        self.assertEqual(listed[0], ["pending", PLAIN_KINDS.get(rows[0]["kind"], rows[0]["kind"]), "Alpha pd", "Not decided",
                                     "Jul 1, 2026, 12:30 PM", "Jun 30, 2026, 12:05 AM", "/review?id=" + rows[0]["id"]])
        # AGE-3184 census 12-16: 19 open rows were links reading just "Letter". The agency is the link; the kind
        # sits with the state under it.
        self.assertIn('<a href="/review?id=%s">Alpha pd</a><span>%s · Not decided</span>' % (
            rows[0]["id"], PLAIN_KINDS.get(rows[0]["kind"], rows[0]["kind"])), page)
        # Newest change first: row 0 (July), then the January rows from the latest second down.
        self.assertEqual([r[6] for r in listed], ["/review?id=" + r["id"] for r in [rows[0]] + rows[:0:-1]])
        self.assertEqual(listed[1][4], "Jan 2, 2026, 2:00 AM")  # 10:00 UTC in winter is 2:00 am Pacific
        self.assertEqual(requests(page), [r["request_id"] for r in [rows[0]] + rows[:0:-1]])
        for row, shown in zip([rows[0]] + rows[:0:-1], listed):
            self.assertEqual(shown[1], drafts._what(row["kind"]))
            self.assertNotIn(row["kind"], shown[1])  # never the raw code, even for a kind without a plain name
            self.assertIn('href="/review?id=%s"' % row["id"], page)
        self.assertIn("All %d: " % len(rows), page)
        for state in drafts.STATES:
            self.assertIn(">%s %d</a>" % (drafts.STATE_WORDS[state], sum(r["status"] == state for r in rows)), page)
        for text in (PRIVATE, "SECRET", "<form", "<button", "/approvals/", "/send"):
            self.assertNotIn(text, page)
        self.assertIn("/review?id=a%2Fb%20c", get(Source([{**rows[0], "id": "a/b c"}]))[1])  # the id is encoded
        status, page = get(Source([{**rows[0], "updated_at": "bad"}, {**rows[1], "id": "0" * 63 + "9"}]))
        self.assertEqual([r[4] for r in table(page)], ["Jan 2, 2026, 2:00 AM", "not known"])  # unknown time sorts last
        # Contract: a reader-accepted timestamp outside Pacific range (year 0001) shows "not known", never a 500.
        status, page = get(Source([{**rows[0], "created_at": "0001-01-01T00:00:00Z", "updated_at": "0001-01-01T00:00:00Z"}]))
        self.assertEqual((status, table(page)[0][4:6]), (200, ["not known", "not known"]))

    def test_drafts_page_speaks_plain_words_with_one_main_button(self):
        # Contract (AGE-3184, G 12-12): outside Technical details the page shows no raw state, kind code, request
        # reference, version number or time zone code, and its one button lists the drafts not decided yet.
        # Bug caught: the old table printed "pending", "message_link", "req-0", "Revision" and "PST" to G.
        rows = synthetic()
        # #2568 review: a pending draft that is not a letter (here a suggested follow-up) is never counted as a letter;
        # no letter here passes the letter check, so every pending letter is on hold, as Home says.
        pending = sum(r["status"] == "pending" and r["kind"] in ask_gate.MAIL for r in rows)
        others = sum(r["status"] == "pending" and r["kind"] not in ask_gate.MAIL | {drafts.draft_templates.MESSAGE_LINK}
                     for r in rows)
        self.assertEqual((pending, others), (3, 1))
        for path in ("/drafts", "/drafts?state=pending", "/drafts?kind=message_link", "/drafts?agency=beta-sheriff&state=sent"):
            with self.subTest(path=path):
                status, page = get(Source(rows), path)
                self.assertEqual((status, banned_words(page)), (200, []))
                self.assertNotIn("req-", visible_text(page))
                self.assertNotIn("PST", visible_text(page))
                self.assertIn("<h2>%d letters on hold</h2><p>None is ready to approve yet. Open one to see why. Also 1 "
                              "other draft not decided yet.</p>" % pending, page)
                self.assertEqual(page.count('class="task-primary"'), 0 if path == "/drafts?state=pending" else 1)
        self.assertIn('<a class="task-primary" href="/drafts?state=pending">Show the ones not decided</a>', get(Source(rows))[1])
        sent_beta = sum(r["status"] == "sent" and r["agency_id"] == "beta-sheriff" for r in rows)
        self.assertIn("Showing %d: Sent, Beta sheriff. " % sent_beta, get(Source(rows), "/drafts?agency=beta-sheriff&state=sent")[1])
        decided = [dict(r, status="approved") for r in rows]
        self.assertIn("<h2>Every draft is decided</h2>", get(Source(decided))[1])
        self.assertNotIn('class="task-primary"', get(Source(decided))[1])
        for source in (Source([]), Source(error=OSError("x"))):
            self.assertEqual(banned_words(get(source)[1]), [])

    def test_the_box_counts_letters_apart_from_messages_to_match(self):
        # AGE-3184 census 12-16 (main, throwaway copy, GET only): the box read "60 drafts not decided yet" while Home
        # said 2 letters need a decision and 4 are on hold; 54 of the 60 were messages to match. Contract: letters
        # not decided lead the heading; messages to match are a second sentence; with only messages they are the
        # heading; singulars read right; decided drafts are not counted; the button is unchanged. Fails if the two
        # are added together again, a message is counted as a letter, or a decided draft is counted.
        link = drafts.draft_templates.MESSAGE_LINK
        letter = next(r for r in synthetic() if r["kind"] == "correspondence-draft")

        def make(n, kind, status="pending"):
            return [dict(letter, id="%064x" % (900 + k + (50 if kind == link else 0) + (20 if status != "pending" else 0)),
                         kind=kind, status=status) for k in range(n)]

        cases = (
            (make(6, letter["kind"]) + make(54, link) + make(3, link, "approved"),
             "<h2>6 letters not decided yet</h2><p>Open each one to read it and decide. Also 54 messages to match to "
             "a request.</p>"),
            (make(1, letter["kind"]) + make(1, link), "<h2>1 letter not decided yet</h2><p>Open each one to read it "
                                                      "and decide. Also 1 message to match to a request.</p>"),
            (make(2, letter["kind"]) + make(2, letter["kind"], "approved"),
             "<h2>2 letters not decided yet</h2><p>Open each one to read it and decide.</p>"),
            (make(3, link) + make(4, letter["kind"], "rejected"),
             "<h2>3 messages to match to a request</h2><p>Open each one to read it and decide.</p>"),
        )
        for rows, box in cases:
            with self.subTest(box=box[:40]), mock.patch.object(ask_gate, "eligible", return_value=True):
                page = get(Source(rows))[1]
                self.assertIn('<section class="task">%s<a class="task-primary" href="/drafts?state=pending">' % box, page)
                self.assertNotIn("drafts not decided", page)
                self.assertEqual(banned_words(page), [])

    def test_the_box_says_letters_on_hold_as_home_does(self):
        # AGE-3184 census of main 12-17 (throwaway copy, GET only): Home said "Nothing needs your decision" and
        # listed 5 letters on hold, while this box said "5 letters not decided yet. Open each one to read it and
        # decide." Contract: a pending letter the letter check does not offer for approval (the same held_mail list
        # Home names) counts as on hold; all on hold reads as such; some on hold says how many of each; a message to
        # match, a decided letter or a letter G already approved here (not yet used by a records update; live 12-14
        # two were counted on hold) never counts as on hold or ready; the button is unchanged. Fails if the box
        # ignores the hold, counts any of those, or Home's On hold count differs from the box's.
        link = drafts.draft_templates.MESSAGE_LINK
        letter = next(r for r in synthetic() if r["kind"] == "correspondence-draft")

        def make(n, kind, status="pending", base=900, **extra):
            return [dict(letter, id="%064x" % (base + k), kind=kind, status=status, **extra) for k in range(n)]

        saved = make(1, letter["kind"], base=970, pending_apply="pending apply: approve")
        cases = (  # rows, ids the letter check offers, letters on hold, box
            (make(5, letter["kind"]), set(), 5,
             "<h2>5 letters on hold</h2><p>None is ready to approve yet. Open one to see why.</p>"),
            (make(1, letter["kind"]) + make(3, link, base=950), set(), 1,
             "<h2>1 letter on hold</h2><p>None is ready to approve yet. Open one to see why. Also 3 messages to "
             "match to a request.</p>"),
            (make(5, letter["kind"]) + make(2, letter["kind"], "approved", base=980), {"%064x" % 900, "%064x" % 901}, 3,
             "<h2>5 letters not decided yet</h2><p>2 are ready for you. 3 are on hold. Open each one to read it and "
             "decide.</p>"),
            (make(2, letter["kind"]) + make(1, letter["kind"], "rejected", base=980), {"%064x" % 900}, 1,
             "<h2>2 letters not decided yet</h2><p>1 is ready for you. 1 is on hold. Open each one to read it and "
             "decide.</p>"),
            (make(3, letter["kind"]) + saved, set(), 3,
             "<h2>3 letters on hold</h2><p>None is ready to approve yet. Open one to see why. You approved 1 more. "
             "%s</p>" % ONE),
            (make(3, letter["kind"]) + saved, {"%064x" % 900}, 2,
             "<h2>3 letters not decided yet</h2><p>1 is ready for you. 2 are on hold. Open each one to read it and "
             "decide. You approved 1 more. %s</p>" % ONE),
            # AGE-3184 live 12-18 08:1x: a letter G approved here is not undecided; alone it heads the box.
            (saved + make(2, link, base=950), set(), 0,
             "<h2>1 letter you approved</h2><p>%s Also 2 messages to match to a request.</p>" % ONE),
        )
        for rows, ready, held, box in cases:
            with self.subTest(box=box[:40], ready=len(ready)), mock.patch.object(
                    ask_gate, "eligible", side_effect=lambda _data, row, ready=ready: row["id"] in ready):
                page = get(Source(rows))[1]
                self.assertIn('<section class="task">%s<a class="task-primary" href="/drafts?state=pending">' % box, page)
                self.assertEqual(banned_words(page), [])
                # The approved letter's own line says so, never "Not decided" (live 12-18 08:1x).
                self.assertEqual(page.count(">%s<" % drafts.SAVED_WORDS), int(saved[0] in rows))
                # Home's held list reads the same queue state: its count is this box's on-hold count.
                state = console_oversight._load_queue("unused", Source(rows))
                approvals = [r for r in rows if console_page_approve._awaiting(r) and r["id"] in state["ready_mail"]]
                note = console_page_approve.held_note(rows, approvals, state["held_mail"])
                if not held:
                    self.assertEqual(note, "")
                    continue
                self.assertEqual(re.search(r"(\d+) drafts?\b", note).group(1), str(held))

    def test_the_box_says_which_letters_on_hold_need_nothing_as_home_does(self):
        # AGE-3184 census of main af90c9b8 (12-17, throwaway copy, GET only): the box read "1 is ready for you. 4 are
        # on hold. Open each one to read it and decide.", though later letters had replaced 3 of the 4 (their rows
        # read "Replaced by a later letter"; Home: "Later letters replaced 3 drafts, so there is nothing to do").
        # Contract: beside other letters on hold, replaced letters still count as on hold, as Home counts them; the box
        # says how many need nothing and never asks G to decide them; when later letters replaced every letter on
        # hold, neither page counts them on hold (census of main 23a63583, 12-18); with none replaced the words are
        # unchanged (test above). Fails if the box asks G to decide a replaced letter, or its on-hold or replaced
        # count differs from Home's held note.
        from campaign_tool.records import console_page_asks
        letter = next(r for r in synthetic() if r["kind"] == "correspondence-draft")

        def make(n, base=900, **extra):
            return [dict(letter, id="%064x" % (base + k), status="pending", **extra) for k in range(n)]

        def ids(*nums):
            return {"%064x" % n for n in nums}

        saved = make(1, base=970, pending_apply="pending apply: approve")
        cases = (  # rows, ids the letter check offers, ids a later letter replaced, letters on hold, box
            (make(5), ids(900), ids(901, 902, 903), 4,
             "<h2>5 letters not decided yet</h2><p>1 is ready for you. 4 are on hold. Later letters replaced 3 of "
             "them, so there is nothing to do with those.</p>"),
            (make(2), ids(900), ids(901), 1,
             "<h2>2 letters not decided yet</h2><p>1 is ready for you. A later letter replaced the other one, so "
             "there is nothing to do.</p>"),
            (make(4), ids(900), ids(901, 902, 903), 3,
             "<h2>4 letters not decided yet</h2><p>1 is ready for you. Later letters replaced the other 3, so "
             "there is nothing to do.</p>"),
            (make(3), set(), ids(900, 901), 3,
             "<h2>3 letters on hold</h2><p>Later letters replaced 2 of them, so there is nothing to do with those. "
             "None is ready to approve yet. Open one to see why.</p>"),
            (make(2), set(), ids(900, 901), 2,
             "<h2>No letters to decide</h2><p>Later letters replaced both, so there is nothing to do.</p>"),
            (make(3) + saved, set(), ids(902), 3,
             "<h2>3 letters on hold</h2><p>Later letters replaced 1 of them, so there is nothing to do with that one. "
             "None is ready to approve yet. Open one to see why. You approved 1 more. A records update checks it "
             "before it goes to your Drafts folder. It may be there already, so look in Drafts before you make "
             "another copy.</p>"),
        )
        for rows, ready, gone, held, box in cases:
            for order in (1, -1):
                listed = rows[::order]
                with self.subTest(box=box[:60], order=order), \
                        mock.patch.object(ask_gate, "eligible", side_effect=lambda _d, row, ready=ready: row["id"] in ready), \
                        mock.patch.object(console_page_asks, "replaced", side_effect=lambda _d, row, gone=gone: row["id"] in gone):
                    page = get(Source(listed))[1]
                    self.assertIn('<section class="task">%s<a class="task-primary" href="/drafts?state=pending">' % box,
                                  page)
                    self.assertNotIn("read it and decide", page)
                    self.assertEqual(banned_words(page), [])
                    # Home's held note reads the same queue state: same on-hold count, same replaced letters.
                    state = console_oversight._load_queue("unused", Source(listed))
                    approvals = [r for r in listed if console_page_approve._awaiting(r) and r["id"] in state["ready_mail"]]
                    note = console_page_approve.held_note(listed, approvals, state["held_mail"])
                    if held == len(gone):  # all replaced: one line, the same count, never "on hold" on either page
                        self.assertIn(console_page_approve.REPLACED_ONLY, note)
                        self.assertNotIn("on hold", note + box)
                        self.assertEqual(note.count("/review?id="), held)
                    else:
                        self.assertEqual(re.search(r"(\d+) drafts? (are|is) on hold", note).group(1), str(held))
                    self.assertEqual(sorted(i for i, why in state["held_mail"].items()
                                            if why == console_page_asks.REPLACED), sorted(gone))

    def test_a_replaced_letter_reads_as_replaced_as_home_says(self):
        # AGE-3184 census of main 12-17 (throwaway copy, GET only): Home listed two Santa Maria letters under On hold as
        # "A later letter replaced this draft. Nothing to do.", while this list called both "Not decided", as if G
        # still had to decide them. Contract: a pending letter whose held reason (the same held_mail Home lists) is
        # the replaced one reads "Replaced by a later letter"; an ordinary held letter, a ready letter and a decided
        # one keep their words; two replaced letters written together never join a held one; the box and Home's On
        # hold count are unchanged (both still count it). Fails if the row says "Not decided" where Home says
        # "Nothing to do", or a letter Home does not call replaced reads as replaced.
        from campaign_tool.records import console_page_asks
        letter = next(r for r in synthetic() if r["kind"] == "correspondence-draft")
        same = {"created_at": "2026-03-01T10:00:00Z", "updated_at": "2026-03-01T10:00:00Z"}
        ids = ["%064x" % n for n in range(900, 905)]  # replaced x2, held, ready, approved
        rows = [dict(letter, id=i, status="approved" if n == 4 else "pending", **same) for n, i in enumerate(ids)]
        gone, ready = set(ids[:2]), {ids[3]}
        for order in (1, -1):
            with self.subTest(order=order), \
                    mock.patch.object(ask_gate, "eligible", side_effect=lambda _d, row: row["id"] in ready), \
                    mock.patch.object(console_page_asks, "replaced", side_effect=lambda _d, row: row["id"] in gone):
                listed = rows[::order]
                page = get(Source(listed))[1]
                rows_said = re.findall(r'<li data-state="([^"]*)">(?:<a [^>]*>|<strong>)([^<]*)</(?:a|strong)>'
                                       r'<span>([^<]*)</span>', page)
                # listed by id at one time: the two replaced (one row), the held + ready (one row), the approved
                self.assertEqual([(s, w) for s, _, w in rows_said], [
                    ("pending", "Replaced by a later letter"), ("pending", "Not decided"), ("approved", "Approved")])
                self.assertEqual([h.endswith(", 2 drafts") for _, h, _ in rows_said], [True, True, False])
                self.assertEqual(page.count("Replaced by a later letter"), 1)
                self.assertIn("<h2>4 letters not decided yet</h2><p>1 is ready for you. 3 are on hold.", page)
                self.assertEqual(banned_words(page), [])
                # Home names the same two with the replaced reason and counts all three held, as the box does.
                state = console_oversight._load_queue("unused", Source(listed))
                self.assertEqual(sorted(i for i, why in state["held_mail"].items()
                                        if why == console_page_asks.REPLACED), sorted(gone))
                approvals = [r for r in listed if console_page_approve._awaiting(r) and r["id"] in state["ready_mail"]]
                note = console_page_approve.held_note(listed, approvals, state["held_mail"])
                self.assertIn("2 drafts. For each: %s" % console_page_asks.REPLACED, note)
                self.assertEqual(re.search(r"(\d+) drafts?\b", note).group(1), "3")

    def test_a_draft_that_is_not_a_letter_never_counts_as_a_letter(self):
        # #2568 review at 7f738858: with one letter on hold and one pending social post, the box said "2 letters not
        # decided yet. 1 is ready for you. 1 is on hold", though Home and Approve offered no letter. Contract: only
        # letters the letter check offers (ready_mail, what Approve opens) count as ready; a social post, site update,
        # follow-up check or review copy is "other draft", never a letter, never ready, never on hold. Fails if the
        # box's ready count differs from the letters Approve opens, or Home's on-hold count differs from the box's.
        link = drafts.draft_templates.MESSAGE_LINK
        letter = next(r for r in synthetic() if r["kind"] == "correspondence-draft")

        def make(n, kind, base):
            return [dict(letter, id="%064x" % (base + k), kind=kind, status="pending") for k in range(n)]

        for other in drafts.draft_templates.NEXT_STEP_KINDS + drafts.draft_templates.REVIEW_COPY_KINDS:
            cases = (  # rows, ids the letter check offers, letters ready, letters on hold, box
                (make(1, letter["kind"], 900) + make(1, other, 960), set(), 0, 1,
                 "<h2>1 letter on hold</h2><p>None is ready to approve yet. Open one to see why. Also 1 other draft "
                 "not decided yet.</p>"),
                (make(2, letter["kind"], 900) + make(1, other, 960), {"%064x" % 900}, 1, 1,
                 "<h2>2 letters not decided yet</h2><p>1 is ready for you. 1 is on hold. Open each one to read it "
                 "and decide. Also 1 other draft not decided yet.</p>"),
                (make(1, letter["kind"], 900) + make(2, link, 950) + make(2, other, 960), {"%064x" % 900}, 1, 0,
                 "<h2>1 letter not decided yet</h2><p>Open each one to read it and decide. Also 2 messages to match "
                 "to a request and 2 other drafts not decided yet.</p>"),
                (make(1, link, 950) + make(1, other, 960), set(), 0, 0,
                 "<h2>1 message to match to a request</h2><p>Open each one to read it and decide. Also 1 other draft "
                 "not decided yet.</p>"),
                (make(2, other, 960), set(), 0, 0,
                 "<h2>2 drafts not decided yet</h2><p>Open each one to read it and decide.</p>"),
            )
            for (rows, ready, ready_n, held, box), order in ((case, order) for case in cases for order in (1, -1)):
                rows = rows[::order]  # the other draft listed after and before the letters
                with self.subTest(kind=other, box=box[:40], order=order), mock.patch.object(
                        ask_gate, "eligible", side_effect=lambda _data, row, ready=ready: row["id"] in ready):
                    page = get(Source(rows))[1]
                    self.assertIn('<section class="task">%s<a class="task-primary" href="/drafts?state=pending">' % box,
                                  page)
                    self.assertEqual(banned_words(page), [])
                    state = console_oversight._load_queue("unused", Source(rows))
                    self.assertEqual(len(console_oversight.approvable_ids({"queue": state})), ready_n)
                    approvals = [r for r in rows if console_page_approve._awaiting(r) and r["id"] in state["ready_mail"]]
                    note = console_page_approve.held_note(rows, approvals, state["held_mail"])
                    self.assertEqual(int(re.search(r"(\d+) drafts?\b", note).group(1)) if note else 0, held)

    def test_filters_intersect_and_unknown_or_duplicate_values_are_refused(self):
        # Contract: one each of state/agency/kind, intersecting; anything else is a 400, not an empty list.
        rows = synthetic()
        source = Source(rows)
        want = [r for r in rows if r["status"] == "approved" and r["agency_id"] == "beta-sheriff"]
        self.assertTrue(want)
        page = get(source, "/drafts?state=approved&agency=beta-sheriff")[1]
        self.assertEqual(set(requests(page)), {r["request_id"] for r in want})
        kind = want[0]["kind"]
        self.assertEqual(requests(get(source, "/drafts?kind=" + kind)[1]), [want[0]["request_id"]])
        self.assertEqual(len(table(get(source, "/drafts?state=sent")[1])), sum(r["status"] == "sent" for r in rows))
        self.assertIn("No drafts match this filter.", get(source, "/drafts?state=pending&kind=" + kind)[1])
        self.assertIn("All %d" % len(rows), get(source, "/drafts?state=pending&kind=" + kind)[1])  # counts ignore filters
        for bad in ("state=done", "state=", "agency=nobody", "kind=unknown-kind", "state=sent&state=sent", "agency=alpha-pd&agency=alpha-pd",
                    "kind=" + kind + "&kind=" + kind, "page=2", "STATE=sent"):
            with self.subTest(bad=bad):
                self.assertEqual(get(source, "/drafts?" + bad)[0], 400)
        blank = Source([{**rows[0], "agency_id": "", "kind": ""}])  # blank filters are refused even if a row's field is blank
        for bad in ("agency=", "kind="):
            self.assertEqual(get(blank, "/drafts?" + bad)[0], 400)

    def test_filter_links_preserve_the_other_selections(self):
        # Follow the rendered URLs, not hand-built follow-up queries: dropping any filter admits a near miss.
        rows = synthetic()
        reply = next(r for r in rows if r["kind"] == "fee-reply")
        agency = "alpha & beta"
        rows.extend({**reply, "id": "%064x" % n, "request_id": request, "status": state, "agency_id": office, "kind": kind}
                    for n, (request, state, office, kind) in enumerate((
                        ("fee-pending", "pending", agency, "fee-reply"),
                        ("fee-approved", "approved", agency, "fee-reply"),
                        ("other-agency-pending", "pending", "beta-sheriff", "fee-reply"),
                        ("other-agency-approved", "approved", "beta-sheriff", "fee-reply"),
                        ("first-pending", "pending", agency, "first-request"),
                        ("first-approved", "approved", agency, "first-request")), start=len(rows)))
        source = Source(rows)

        def links(page):
            return {label: unescape(href) for href, label in re.findall(r'<a href="(/drafts[^"]*)">([^<]+)</a>', page)}

        _, page = get(source)
        # Labels distinguish draft purposes; without a selection, links must not emit blank query parameters.
        self.assertIn("Show one kind of letter</summary>", page)
        self.assertEqual(links(page)["Reply about fees"], "/drafts?kind=fee-reply")
        self.assertEqual(links(page)["First request"], "/drafts?kind=first-request")

        _, page = get(source, "/drafts?" + urlencode({"agency": agency, "state": "approved", "kind": "first-request"}))
        status, page = get(source, links(page)["Reply about fees"])
        self.assertEqual((status, requests(page)), (200, ["fee-approved"]))
        pending_count = sum(r["status"] == "pending" for r in rows)
        status, page = get(source, links(page)[f"Not decided {pending_count}"])
        self.assertEqual((status, requests(page)), (200, ["fee-pending"]))
        # Reset must clear all three dimensions rather than returning another filtered view.
        status, reset = get(source, links(page)["Show all"])
        self.assertEqual((status, table(reset)), (200, table(get(source)[1])))

    def test_kind_filter_links_have_distinct_labels(self):
        # Contract: a phone user picks a kind by its visible words, so no two kind links may share a label.
        # Bug caught: appeal-denial and followup-playbook both read "Reply to a refusal" via PLAIN_KINDS.
        _, page = get(Source(synthetic()))
        block = page.split("Show one kind of letter</summary>")[1].split("</p>")[0]
        found = [(unescape(label), unescape(href)) for href, label in re.findall(r'<a href="([^"]+)">([^<]+)</a>', block)]
        labels = [label for label, _ in found]
        self.assertEqual(len(labels), len(set(labels)), labels)
        by_label = dict(found)
        self.assertEqual(by_label["Reply to a refusal (appeal)"], "/drafts?kind=appeal-denial")
        self.assertEqual(by_label["Reply to a refusal (automatic follow-up)"], "/drafts?kind=followup-playbook")

    def test_kind_links_only_open_lists_with_drafts(self):
        # AGE-3184 census 12-16: "Show one kind of letter" offered all 16 kinds the console knows; "Reply to a refusal
        # (appeal)" opened "Showing 0". Contract: a kind is offered only if a draft of that kind matches the other
        # chosen filters, and the box shows only when there is another kind to switch to. Believable bugs: dropping a
        # kind that has drafts, counting drafts outside the chosen office or state, or losing the way back from a
        # chosen kind.
        reply = next(r for r in synthetic() if r["kind"] == "fee-reply")
        rows = [{**reply, "id": "%064x" % n, "request_id": request, "status": state, "agency_id": office, "kind": kind}
                for n, (request, state, office, kind) in enumerate((
                    ("fee-pending", "pending", "alpha-pd", "fee-reply"),
                    ("first-approved", "approved", "alpha-pd", "first-request"),
                    ("other-appeal", "approved", "beta-sheriff", "appeal-denial")), start=1)]
        source = Source(rows)

        def offered(path):
            status, page = get(source, path)
            self.assertEqual(status, 200)
            if "Show one kind of letter</summary>" not in page:
                return None
            block = page.split("Show one kind of letter</summary>")[1].split("</p>")[0]
            return sorted(unescape(label) for label in re.findall(r'<a href="[^"]+">([^<]+)</a>', block))

        fees, first, appeal = "Reply about fees", "First request", "Reply to a refusal (appeal)"
        self.assertEqual(offered("/drafts"), sorted([fees, first, appeal]))
        self.assertNotIn("Reply to a refusal (automatic follow-up)", get(source)[1])  # a known kind with no drafts
        self.assertEqual(offered("/drafts?agency=alpha-pd"), sorted([fees, first]))  # the other office's kind is not
        self.assertIsNone(offered("/drafts?agency=alpha-pd&state=approved"))  # one kind left: nothing to choose
        self.assertEqual(offered("/drafts?agency=alpha-pd&kind=fee-reply"), sorted([fees, first]))  # a way to switch
        self.assertIsNone(offered("/drafts?agency=alpha-pd&state=pending&kind=fee-reply"))  # no other kind here

    def test_unavailable_queue_is_said_never_shown_as_no_drafts(self):
        # Contract: a reader or shape fault shows the existing unavailable sentence; only a good empty fold says none.
        for source, code in ((Source(error=aq.ApprovalQueueError("DRAFTQ")), "queue_invalid"),
                             (Source(error=aq.ApprovalQueueError("console_model_missing")), "console_model_missing"),
                             (Source(error=OSError("x")), "queue_io"), (Source({"rows": []}), "queue_invalid"),
                             (Source([dict(synthetic()[0], revision="0")]), "queue_invalid"), (Source(["row"]), "queue_invalid")):
            with self.subTest(code=code, source=vars(source)):
                status, page = get(source)
                self.assertEqual(status, 200)
                self.assertIn("Drafts: unavailable.", page)
                self.assertIn("The draft list could not be read. This does not mean there are none.", page)
                self.assertIn(drafts.esc(drafts.console_layout.reason(code)), page)
                for text in ("No drafts", "<table", "All ", 'href="/drafts?'):
                    self.assertNotIn(text, page)
        self.assertEqual(get(Source(error=aq.ApprovalQueueError("DRAFTQ")), "/drafts?agency=x")[0], 200)
        self.assertEqual(get(Source(error=OSError("x")), "/drafts?state=bogus")[0], 400)
        empty = Source([])
        _, page = get(empty)
        # A known kind with zero rows still gives the genuine empty-queue result, not a refusal. The empty list offers
        # no kind links (AGE-3184: each would open an empty list), so the known kind's URL is opened directly.
        self.assertNotIn("Show one kind of letter", page)
        status, filtered = get(empty, "/drafts?kind=fee-reply")
        self.assertEqual(status, 200)
        for page in (page, filtered):
            self.assertIn("<h2>No drafts yet</h2>", page)


class DraftHistoryServed(Panel):
    """The same queue through a real pinned export and through the live reader."""

    def setUp(self):
        super().setUp()
        for n, kind in enumerate(("first-request", "appeal-denial", "fee-reply", "next-social-post"), start=3):
            aq.add_draft(self.live, item_id="%064x" % n, kind=kind, agency_id="beta-sheriff", request_id="req-%d" % n,
                         body="Please %d." % n, evidence={"source": "test"}, source_run_id=RUN)
        rejected = next(r for r in aq.load_queue(self.live) if r["kind"] == "appeal-denial")
        aq.reject(self.live, rejected["id"], "operator-1", "no")

    def live_get(self, path):
        server = ap.build_server(self.live, RUN, actor="operator-1", as_of=AS_OF, system=False)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join(5), server.server_close()))
        return Http(server.server_address[1]).send("GET", path, headers={"Content-Length": None, "Content-Type": None})

    def test_drafts_export_and_live_match_and_unavailable_is_not_empty(self):
        # Contract: export mode and live mode show the same rows from the same queue (no hosted live fallback);
        # a missing export queue is unavailable, not an empty list.
        self.make_export()
        self.up()
        for query in ("", "?state=pending", "?kind=fee-reply", "?agency=caltrans&state=approved"):
            status, _, live = self.live_get("/drafts" + query)
            self.assertEqual(status, 200)
            exported = self.get("/drafts" + query)
            # the export's footer line (run and export names) may sit inside the section's last Technical details fold
            cut = lambda page: re.sub(r'<footer class="muted">.*?</footer>', "",
                                      re.search(r'<section id="drafts">.*?</section>', page, re.S)[0], flags=re.S)
            self.assertEqual(cut(exported), cut(live), query)
        rows = table(self.get("/drafts"))
        self.assertEqual(sorted(r[0] for r in rows), sorted(r["status"] for r in aq.load_queue(self.live)))
        self.assertEqual({r[0] for r in rows}, {"pending", "approved", "rejected"})
        self.make_export(RUN3, self.drop_queue)
        page = self.get("/drafts")
        self.assertIn("This copy of the console does not have this. Ask the team to check it. Code: console_model_missing.",
                      page)  # the words for G, the code only in Technical details
        self.assertNotIn("No drafts", page)
        self.get("/drafts?state=bogus", 400)
        self.make_export(RUN4, self.foreign_queue)
        self.assertIn("console_model_mismatch", self.get("/drafts"))


class DraftHistoryShort(unittest.TestCase):
    """AGE-3184 live census 12-15 01:50 (GET only): /drafts listed all 342 drafts open (7,900 visible words), each with
    "Last changed X · written X" twice over when nothing changed, and unmatched messages under the agency "Unmatched".
    Fails if more than OPEN rows show before the fold, a row is lost or reordered, the same time is said twice, or the
    placeholder agency reaches the page."""

    def rows(self, n):
        return [dict(synthetic()[1], id="%064x" % (100 + k), request_id="req-%d" % k,
                     updated_at="2026-02-%02dT10:00:00Z" % (1 + k), created_at="2026-02-%02dT10:00:00Z" % (1 + k))
                for k in range(n)]

    def test_only_the_newest_drafts_are_open_and_the_rest_fold_under_one_line(self):
        rows = self.rows(drafts.OPEN + 5)
        status, page = get(Source(rows))
        self.assertEqual(status, 200)
        listed = table(page)
        self.assertEqual(len(listed), drafts.OPEN + 5)  # every draft is still on the page, newest first
        self.assertEqual([r[6] for r in listed], ["/review?id=" + r["id"] for r in rows[::-1]])
        before, fold, after = page.partition('<details class="drafts-more"><summary>Show the other 5 drafts</summary>')
        self.assertTrue(fold)
        self.assertEqual(len(table(before)), drafts.OPEN)
        self.assertEqual(len(table(after.split("</details>")[0])), 5)
        self.assertNotIn('<details class="drafts-more"', get(Source(rows[:drafts.OPEN]))[1])  # nothing to fold
        self.assertIn("Show the other 1 draft</summary>", get(Source(rows[:drafts.OPEN + 1]))[1])
        self.assertEqual(banned_words(page), [])

    def test_a_time_is_said_once_and_an_unmatched_message_has_no_agency_code(self):
        same, moved = self.rows(2)
        moved["updated_at"] = "2026-02-05T18:30:00Z"
        unmatched = dict(same, id="%064x" % 7, kind=drafts.draft_templates.MESSAGE_LINK, agency_id="unmatched")
        page = get(Source([same, moved, unmatched]))[1]
        shown = visible_text(page)
        self.assertIn("Written Feb 1, 2026, 2:00 AM", shown)
        self.assertNotIn("Last changed Feb 1", shown)
        self.assertIn("Last changed Feb 5, 2026, 10:30 AM · written Feb 2, 2026, 2:00 AM", shown)
        self.assertIn("Match a message to its request Approved", shown)  # AGE-3184 12-16: no "Agency not known yet"
        self.assertNotIn("Agency not known yet", shown)
        self.assertNotIn("Unmatched", shown)
        unknown = get(Source([dict(same, created_at=None, updated_at=None)]))[1]
        self.assertIn("<span>Date not known</span>", unknown)
        self.assertNotIn("Written not known", unknown)

    def test_a_time_this_year_reads_like_every_other_page(self):
        # AGE-3184 census 12-16: every row read "Written Dec 15, 2026, 11:57 am" under "Last updated Dec 15, 8:30 PM".
        # Contract: a time in this (Pacific) year reads "Feb 5, 10:30 AM"; one from another year keeps its year, in
        # either position of the "Last changed · written" line; never a lower-case am/pm. Fails on the old format.
        same, moved = self.rows(2)
        moved["updated_at"] = "2026-02-05T18:30:00Z"
        old = dict(same, id="%064x" % 9, created_at="2025-12-31T20:00:00Z", updated_at="2026-01-03T05:00:00Z")
        with mock.patch.object(drafts, "_this_year", return_value=2026):
            page = get(Source([same, moved, old]))[1]
        shown = visible_text(page)
        self.assertIn("Written Feb 1, 2:00 AM", shown)
        self.assertIn("Last changed Feb 5, 10:30 AM · written Feb 2, 2:00 AM", shown)
        self.assertIn("Last changed Jan 2, 9:00 PM · written Dec 31, 2025, 12:00 PM", shown)  # the old draft
        self.assertNotIn(", 2026", shown)
        self.assertIsNone(re.search(r"\d (am|pm)\b", shown))
        self.assertEqual([r[4] for r in table(page)], ["Feb 5, 10:30 AM", "Feb 1, 2:00 AM", "Jan 2, 9:00 PM"])
        self.assertEqual(banned_words(page), [])

    def test_a_state_with_no_drafts_is_left_out_of_the_counts(self):
        # AGE-3184 live 12-15: "All 357: Not decided 59 · Approved 201 · Rejected 97 · Replaced by a newer draft 0 ·
        # Sent 0" linked to two empty lists. Only states with drafts are counted; nearest allowed: every non-zero
        # state keeps its count and link, and the total stays.
        rows = [r for r in synthetic() if r["status"] in ("pending", "approved")]
        page = get(Source(rows))[1]
        line = re.search(r"<p>All \d+: (.*?)</p>", page).group(1)
        self.assertIn("All %d: " % len(rows), page)
        for state in ("pending", "approved"):
            self.assertIn(">%s %d</a>" % (drafts.STATE_WORDS[state], sum(r["status"] == state for r in rows)), line)
        for state in ("rejected", "superseded", "sent"):
            self.assertNotIn(drafts.STATE_WORDS[state], visible_text(line))
            self.assertNotIn("state=%s" % state, line)
        self.assertNotIn(" 0</a>", page)

    def test_a_turned_down_draft_reads_as_the_button_g_pressed(self):
        # AGE-3184 census 12-15 22:00: the letter page's button is "Turn down" and What happened says "Draft turned
        # down", but Draft history said "Rejected" (97 rows and the count link). Fails if "Rejected" comes back.
        rows = [r for r in synthetic() if r["status"] == "rejected"]
        self.assertTrue(rows)
        shown = visible_text(get(Source(rows))[1])
        self.assertIn("Turned down %d" % len(rows), shown)
        self.assertNotIn("Rejected", shown)

    def test_a_plain_letter_row_does_not_repeat_letter(self):
        # AGE-3184 census 12-16: 19 of the 20 open rows read "<agency> / Letter · Not decided" under "Every letter
        # written for an agency". Contract: a plain letter's line is its state alone, alone or as a group of drafts;
        # any other kind keeps its name beside the state, in either order. Nearest allowed: the reply row below.
        letter = dict(synthetic()[0], kind=aq.CORRESPONDENCE, status="pending", agency_id="alpha-pd",
                      created_at="2026-02-01T10:00:00Z", updated_at="2026-02-01T10:00:00Z")
        reply = dict(letter, id="%064x" % 90, kind="reply-extension", agency_id="beta-sheriff")
        for rows in ([letter, reply], [reply, letter]):
            with self.subTest(first=rows[0]["kind"]):
                page = get(Source(rows))[1]
                listed = page.split('<ul class="drafts">')[1].split("</ul>")[0]
                self.assertIn('<a href="/review?id=%s">Alpha pd</a><span>Not decided</span>' % letter["id"], listed)
                self.assertIn('<a href="/review?id=%s">Beta sheriff</a><span>%s · Not decided</span>' % (
                    reply["id"], drafts._what("reply-extension")), listed)
                self.assertNotIn("Letter ·", visible_text(listed))
                self.assertEqual(banned_words(page), [])
        twins = [dict(letter, id="%064x" % (91 + k), request_id="req-t%d" % k) for k in range(2)]
        group = get(Source(twins))[1]
        self.assertIn("<strong>Alpha pd, 2 drafts</strong><span>Not decided</span>", group)
        tech = get(Source([letter]))[1].split('<details class="tech">')[1]
        self.assertIn("<li>Letter, Alpha pd: request", tech)  # Technical details still name the kind

    def test_drafts_that_read_the_same_are_one_row_with_each_draft_linked(self):
        # AGE-3184 live census 12-15: 18 of the 20 open rows read "Match a message to its request · Agency not known
        # yet · Not decided", five written the same minute. Contract: neighbours that read exactly the same (what,
        # agency, state, a known time) are one row saying how many, with each draft linked in list order; the fold
        # still counts drafts; a draft that differs in any shown word, or has no known time, keeps its own row.
        # Fails if a draft loses its link, two different rows join, undated drafts join, or the fold miscounts.
        base = dict(synthetic()[1], kind=drafts.draft_templates.MESSAGE_LINK, agency_id="unmatched", status="pending",
                    created_at="2026-02-01T10:00:00Z", updated_at="2026-02-01T10:00:00Z")
        same = [dict(base, id="%064x" % (200 + k), request_id="req-s%d" % k) for k in range(5)]
        newer = dict(base, id="%064x" % 300, updated_at="2026-02-03T10:00:00Z", created_at="2026-02-03T10:00:00Z")
        approved = dict(base, id="%064x" % 199, status="approved")  # same minute, other state: sorts first by id
        undated = [dict(base, id="%064x" % (400 + k), created_at=None, updated_at=None) for k in range(2)]
        # Listed under the kind filter: without it, the not-decided ones are one "messages to match" row (below).
        page = get(Source(same + [newer, approved] + undated), "/drafts?kind=" + drafts.draft_templates.MESSAGE_LINK)[1]
        items = re.findall(r'<li data-state="[^"]*">(.*?)</li>', page.split('<details class="tech">')[0])
        heads = [visible_text(re.match(r"<(?:a|strong)[^>]*>.*?</(?:a|strong)>", i)[0]).strip() for i in items]
        what = "Match a message to its request"
        waiting = "A message to match"  # AGE-3184 census 12-16: messages, not "drafts"; no "Agency not known yet"
        self.assertEqual(heads, [waiting, what, "5 messages to match", waiting, waiting])
        group = items[2]
        self.assertEqual(re.findall(r'<a href="([^"]*)">Message (\d)</a>', group),
                         [("/review?id=" + r["id"], str(n)) for n, r in enumerate(same, 1)])
        self.assertIn("<span>Not decided</span><span>Written Feb 1, 2026, 2:00 AM</span>", group)
        self.assertIn("<span>Approved</span>", items[1])  # same minute, other state: its own row
        self.assertNotIn("Agency not known yet", visible_text(page))
        self.assertNotIn("Draft 1", page)
        # A known agency stays on the line under it; decided messages in a row count messages too.
        known = [dict(r, agency_id="beta-sheriff", status="approved") for r in same[:2]]
        named = get(Source(known), "/drafts?kind=" + drafts.draft_templates.MESSAGE_LINK)[1]
        self.assertIn("<strong>%s, 2 messages</strong><span>Beta sheriff · Approved</span>" % what, named)
        for row in [newer, approved] + undated:  # every other draft keeps its own linked row
            self.assertEqual(page.split('<details class="tech">')[0].count('href="/review?id=%s"' % row["id"]), 1)
        self.assertEqual(len(requests(page)), 9)  # Technical details still list every draft
        self.assertEqual(banned_words(page), [])
        # The fold counts drafts, not rows, in both orders: a group past the fold, then a group before it.
        distinct = [dict(synthetic()[1], id="%064x" % (500 + k), updated_at="2026-03-%02dT10:00:00Z" % (1 + k),
                         created_at="2026-03-%02dT10:00:00Z" % (1 + k)) for k in range(drafts.OPEN)]
        late = get(Source(distinct + same))[1]  # the five same drafts are older: one folded row of 5
        self.assertIn("Show the other 5 drafts</summary>", late)
        early = get(Source(distinct[1:] + [dict(r, updated_at="2026-04-01T10:00:00Z", created_at="2026-04-01T10:00:00Z")
                                            for r in same] + distinct[:1]))[1]
        self.assertIn("Show the other 1 draft</summary>", early)  # the group is one open row; one draft folds

    def test_messages_still_to_match_are_one_row_that_lists_just_them(self):
        # AGE-3184 census 12-16 (main, throwaway copy, GET only): 13 of the first 20 rows on /drafts were "Match a
        # message to its request · Agency not known yet · Not decided", so the letters came below them. Contract:
        # without a kind filter, two or more not-decided messages are one row, where the newest of them sits,
        # saying how many and linking to just those; decided ones, letters and a lone message keep their own rows;
        # the fold and Technical details still count every draft. Fails if a message is lost from the count, a
        # letter moves, a decided message joins, or the kind filter stops listing each message.
        link = drafts.draft_templates.MESSAGE_LINK
        letter = synthetic()[1]
        self.assertNotEqual(letter["kind"], link)

        def at(base, k, **extra):
            day = "2026-05-%02dT10:00:00Z" % k
            return dict(base, id="%064x" % (600 + k), request_id="req-m%d" % k, created_at=day, updated_at=day,
                        **extra)

        message = dict(letter, kind=link, agency_id="unmatched", status="pending")
        rows = [at(letter, 1), at(message, 2), at(letter, 3), at(message, 4), at(message, 5, status="approved"),
                at(message, 6), at(letter, 7)]
        page = get(Source(rows))[1]
        main = page.split('<details class="tech">')[0]
        items = re.findall(r'<li data-state="([^"]*)">(.*?)</li>', main)
        heads = [visible_text(re.match(r"<(?:a|strong)[^>]*>.*?</(?:a|strong)>", i)[0]).strip() for _, i in items]
        what = "Beta sheriff"  # a letter's row leads with its agency (census 12-16), not "Letter"
        self.assertEqual(heads, [what, "3 messages to match to a request", "Match a message to its request", what,
                                 what])  # newest first: day 7, the group at day 6, the decided day-5 message, ...
        self.assertIn('<a href="/drafts?kind=%s&amp;state=pending">3 messages to match to a request</a>'
                      "<span>Not decided · newest May 6, 2026, 3:00 AM</span>" % link, items[1][1])
        self.assertIn("<span>Approved</span>", items[2][1])  # decided: its kind's words, no "Agency not known yet"
        self.assertNotIn("Agency not known yet", visible_text(main))
        for row in rows:  # each message waiting is reached through the row's link, not listed here
            self.assertEqual(main.count('href="/review?id=%s"' % row["id"]), 0 if row["kind"] == link and
                             row["status"] == "pending" else 1)
        self.assertEqual(len(requests(page)), len(rows))  # Technical details still list every draft
        self.assertEqual(banned_words(page), [])
        listed = get(Source(rows), "/drafts?kind=%s&state=pending" % link)[1]  # the row's link lists each one
        for row in rows[1], rows[3], rows[5]:
            self.assertIn('href="/review?id=%s">A message to match</a><span>Not decided</span>' % row["id"], listed)
        self.assertNotIn("Agency not known yet", visible_text(listed))
        self.assertNotIn("messages to match to a request</a>", listed)
        # The main button's list (not decided) has the same row; an agency filter stays on the row's link.
        self.assertIn(">3 messages to match to a request</a>", get(Source(rows), "/drafts?state=pending")[1])
        self.assertIn('href="/drafts?kind=%s&amp;state=pending&amp;agency=unmatched">3 messages' % link,
                      get(Source(rows), "/drafts?agency=unmatched")[1])
        lone = get(Source(rows[:2]))[1]  # one message waiting keeps its own row
        self.assertIn('href="/review?id=%s"' % rows[1]["id"], lone)
        self.assertNotIn("messages to match", lone)
        # The fold counts the row's drafts, in both orders: the row past the fold, then before it.
        letters = [at(letter, 10 + k) for k in range(drafts.OPEN)]
        old = [at(message, 1 + k) for k in range(3)]
        self.assertIn("Show the other 3 drafts</summary>", get(Source(letters + old))[1])
        new = [dict(r, created_at="2026-06-01T10:00:00Z", updated_at="2026-06-01T10:00:00Z") for r in old]
        early = get(Source(letters + new))[1]
        self.assertIn("Show the other 1 draft</summary>", early)
        self.assertLess(early.index("3 messages to match"), early.index("Show the other"))

    def test_messages_decided_together_are_one_row_whenever_each_was_written(self):
        # AGE-3184 census 12-16 (main 3bd23d07, throwaway copy, GET only): Draft history listed 67 rows "Match a message
        # to its request · Approved · Last changed Dec 9, 12:26 PM", one approval, split because they were written at
        # two times (Nov 19, Dec 8) in turn. Contract: decided messages next to each other with the same state, agency
        # and known decision time are one row, each message linked, saying they were written at different times;
        # a letter, a not-decided message, another state, another agency or an unknown time never joins.
        # Fails if a message loses its link, one message's written time is shown as all of theirs, or a letter joins.
        link = drafts.draft_templates.MESSAGE_LINK
        letter = synthetic()[1]
        decided = "2026-05-20T10:00:00Z"

        def msg(k, written, **extra):
            base = dict(letter, kind=link, agency_id="unmatched", status="approved", id="%064x" % (700 + k),
                        request_id="req-d%d" % k, created_at=written, updated_at=decided)
            return dict(base, **extra)

        early, late = "2026-05-01T10:00:00Z", "2026-05-08T10:00:00Z"
        together = [msg(k, early if k % 2 else late) for k in range(1, 7)]  # written in turn, decided together
        for order in (together, together[::-1]):
            with self.subTest(first=order[0]["created_at"]):
                page = get(Source(order), "/drafts?kind=" + link)[1]
                main = page.split('<details class="tech">')[0]
                items = re.findall(r'<li data-state="[^"]*">(.*?)</li>', main)
                self.assertEqual(len(items), 1)
                self.assertIn("<strong>Match a message to its request, 6 messages</strong><span>Approved</span>"
                              "<span>Last changed May 20, 2026, 3:00 AM · written at different times</span>", items[0])
                self.assertEqual(sorted(re.findall(r'<a href="/review\?id=([^"]*)">Message \d</a>', items[0])),
                                 sorted(r["id"] for r in order))
                self.assertNotIn("written May", items[0])  # no one message's written time stands for all
                self.assertEqual(len(requests(page)), 6)  # Technical details still list every message
                self.assertEqual(banned_words(page), [])
        # Same written time too: the old line, unchanged
        same = [msg(k, early) for k in range(1, 4)]
        self.assertIn("<span>Last changed May 20, 2026, 3:00 AM · written May 1, 2026, 3:00 AM</span>",
                      get(Source(same), "/drafts?kind=" + link)[1])
        # Never joins: another state, another agency, an unknown decision time, a letter decided the same minute,
        # messages still to match (listed under the kind filter each on its own row)
        others = [msg(10, early, status="rejected"), msg(11, late, agency_id="beta-sheriff"),
                  msg(12, early, updated_at=None, created_at=None), msg(13, late, updated_at=None, created_at=None),
                  dict(letter, id="%064x" % 714, status="approved", created_at=early, updated_at=decided),
                  msg(15, early, status="pending"), msg(16, late, status="pending")]
        page = get(Source(together + others), "/drafts?kind=" + link)[1]
        main = page.split('<details class="tech">')[0]
        self.assertIn(", 6 messages</strong>", main)
        for row in others:
            if row["kind"] == link:
                self.assertEqual(main.count('href="/review?id=%s">' % row["id"]), 1, row["id"])
        self.assertEqual(main.count("messages</strong>"), 1)
        everything = get(Source(together + others))[1]
        self.assertIn(", 6 messages</strong>", everything)
        self.assertIn('href="/review?id=%s"' % others[4]["id"], everything.split('<details class="tech">')[0])
        self.assertEqual(len(requests(everything)), len(together + others))

    def test_agencies_that_read_the_same_never_share_a_row(self):
        # #2558 RETURN e5b12629: rows joined by shown name, so "alpha-pd" and "alpha_pd" (both "Alpha pd"), or a
        # not-yet-matched message and an office whose key reads "Agency not known yet", became one row under the
        # first one's agency. Contract: rows join only within one agency; each keeps its own agency line and link.
        # Fails if two agencies with the same shown name join, for decided messages (different written times, one
        # decision minute) or for letters written the same minute.
        link = drafts.draft_templates.MESSAGE_LINK
        letter = synthetic()[1]
        decided, early, late = "2026-05-20T10:00:00Z", "2026-05-01T10:00:00Z", "2026-05-08T10:00:00Z"

        def row(k, agency, written, **extra):
            return dict(letter, kind=link, agency_id=agency, status="approved", id="%064x" % (800 + k),
                        request_id="req-s%d" % k, created_at=written, updated_at=decided, **extra)

        pairs = {"same shown name": [row(1, "alpha-pd", early), row(2, "alpha_pd", late)],
                 "unmatched and a look-alike office": [row(3, "unmatched", early),
                                                       row(4, "agency-not-known-yet", late)]}
        for label, pair in pairs.items():
            for order in (pair, pair[::-1]):
                with self.subTest(label, first=order[0]["agency_id"]):
                    page = get(Source(order), "/drafts?kind=" + link)[1]
                    main = page.split('<main')[1].split('<details class="tech">')[0]
                    items = re.findall(r'<li data-state="[^"]*">(.*?)</li>', main)
                    self.assertEqual(len(items), 2, items)
                    self.assertNotIn("messages</strong>", main)
                    for r in order:
                        self.assertEqual(main.count('href="/review?id=%s">' % r["id"]), 1)
        shown = get(Source(pairs["unmatched and a look-alike office"]), "/drafts?kind=" + link)[1]
        self.assertEqual(shown.split('<details class="tech">')[0].count("Agency not known yet · Approved"), 1)
        # Letters written the same minute for two agencies that read the same: two rows, not "2 drafts"
        twins = [dict(letter, agency_id=a, id="%064x" % (810 + k), status="approved", created_at=early,
                      updated_at=early) for k, a in enumerate(("alpha-pd", "alpha_pd"))]
        for order in (twins, twins[::-1]):
            main = get(Source(order))[1].split('<main')[1].split('<details class="tech">')[0]
            self.assertNotIn("drafts</strong>", main)
            for r in order:
                self.assertEqual(main.count('href="/review?id=%s">' % r["id"]), 1)


class DraftSent(unittest.TestCase):
    def test_an_approved_letter_already_sent_says_so_as_its_own_page_does(self):
        # AGE-3184 live 12-18 13:2x: after G sent two approved letters from his mail, their rows here still read
        # "Approved" while each letter's own page opened "Already sent from your mail." Contract: an approved row reads
        # "Sent from your mail" / "Sent" exactly when console_review.delivery_context (the letter page's line) starts
        # "Already sent"; a copy only placed, an older revision's sent copy (same letter: also sent), a pending row and a
        # source with no or unreadable send history keep their words. Two sent letters written together never join an
        # approved one. Fails if a sent letter reads "Approved", or an unread history reads as sent.
        from campaign_tool.records import console_review, mail_drafts, mail_send
        letter = next(r for r in synthetic() if r["kind"] == "correspondence-draft")
        same = {"created_at": "2026-03-01T10:00:00Z", "updated_at": "2026-03-01T10:00:00Z"}
        ids = ["%064x" % n for n in range(950, 956)]  # mail x2, here, older revision mailed, placed only, pending
        rows = [dict(letter, id=i, revision=2, status="pending" if n == 5 else "approved", **same)
                for n, i in enumerate(ids)]
        mailed = {"folder": "Sent", "uid": 7, "at": "2026-03-01T11:00:00Z"}

        def place(i, revision=2, **extra):
            return {"queue_id": i, "revision": revision, "state": "placed", **extra}

        results = [{"queue_id": ids[2], "revision": 2, "state": "sent"}]
        placements = [place(ids[0], sent_from_mail=mailed), place(ids[1], sent_from_mail=mailed),
                      place(ids[3], revision=1, sent_from_mail=mailed), place(ids[4]),
                      place(ids[5], sent_from_mail=mailed)]

        def source(rows, results=results, placements=placements, error=None):
            out = Source(rows)
            out.send_results = lambda: results
            out.mail_drafts = (lambda: placements) if error is None else mock.Mock(side_effect=error)
            return out

        def said(page):
            return re.findall(r'<li data-state="([^"]*)">(?:<a [^>]*>|<strong>)([^<]*)</(?:a|strong)><span>([^<]*)</span>',
                              page)

        for order in (1, -1):
            with self.subTest(order=order):
                listed = rows[::order]
                page = get(source(listed))[1]
                got = [(s, w, h.endswith(", 2 drafts")) for s, h, w in said(page)]
                want = [("approved", "Sent from your mail", True), ("approved", "Sent", False),
                        ("approved", "Sent from your mail", False), ("approved", "Approved", False),
                        ("pending", "Not decided", False)]
                self.assertEqual(sorted(got), sorted(want))
                self.assertEqual(banned_words(page), [])
                # the count line says how many approved letters were already sent, as the rows do
                self.assertIn(">Approved 5</a> (4 already sent)</p>", page)
                # the same words as each letter's own page
                for row in listed:
                    text = console_review.delivery_context(source(listed), row)[1]
                    shown = drafts._mark_sent(drafts._project({"rows": [row]}), source(listed))[0].get("sent")
                    self.assertEqual(bool(shown) and row["status"] == "approved",
                                     text.startswith("Already sent") and row["status"] == "approved")
        # the five approved letters read the same and join one row; nothing reads as sent
        plain = [("approved", "Approved"), ("pending", "Not decided")]
        sends_unreadable = source(rows)
        sends_unreadable.send_results = mock.Mock(side_effect=mail_send.MailSendError("sends_invalid"))
        for label, src in (("no history", Source(rows)),
                           ("copies unreadable", source(rows, error=mail_drafts.MailDraftError("drafts_invalid"))),
                           ("copies unreadable on disk", source(rows, error=OSError("x"))),
                           ("sends unreadable", sends_unreadable),
                           ("sends not a list", source(rows, results=None)),
                           ("bad history row", source(rows, results=[{"queue_id": ids[2], "state": "sent"}]))):
            with self.subTest(label):
                status, page = get(src)
                self.assertEqual(status, 200)
                self.assertEqual([(s, w) for s, _, w in said(page)], plain)
                self.assertIn(">Approved 5</a></p>", page)
                self.assertNotIn("already sent", page)


if __name__ == "__main__":
    unittest.main()
