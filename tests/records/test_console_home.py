"""Synthetic Home decisions: newest first, metadata-only packets, degradation and HTTP routing."""
import hashlib
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import approval_queue as aq, console_home as home, console_page_approve, mail_coverage, mail_send, public_packets as pp
from campaign_tool.records.console_layout import plain, unavailable_note
from campaign_tool.records import public_updates as pu, site_prs
from tests.records import test_admin_panel as panel
from tests.records.export_console import exported
from tests.records.test_console_board import build, put, RUN
from tests.records.test_console_copy import banned_words, served, visible_text
from tests.records import test_console_calendar as cal
from tests.records.test_console_run import make as make_report
from tests.records.test_console_snapshot import Panel, RUN2

NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
SECTION = re.compile(r'<section id="system">.*?</section>\n', re.S)
HOME_REST_SHA256 = "f3a16bd5724fe2dbc2b1675d5686d2e8940f2159b6197ac885ab85eca5a0f764"  # pragma: allowlist secret (synthetic Home detail; AGE-3184 plain words in every More detail section; "Not found in their reply"; Next steps say "Review the draft: Ask for missing records." not the followup-missing-records code; "since Oct 6" not "Oct 06"; waiting rows drop "Sent date not known" and say "Reminder status not known" once; the legal note is said once, under Agencies past due, not in Next 7 days, Waiting on agencies or Where each agency stands; Where each agency stands leaves out a step Next steps already says; Latest from each agency links each office's name, no "Full timeline" per line; Latest from each agency and Where each agency stands lines are class="named", nothing else)


def put_received(project):
    """The received-items source the complete fixture reads; Home counts waiting requests only when it is present."""
    put(project / "run-outputs" / RUN / "outcomes/received-items.json",
        {"schema": "records-received-item-v1", "run_id": RUN, "items": []})


def fixture(project):
    build(project)
    put_received(project)
    path = project / "run-outputs" / RUN / "outcomes/timeline.json"
    doc = json.loads(path.read_text())
    for request, days in zip(doc["requests"], (None, 30, None, None)):
        request["overdue_marks"] = [] if days is None else [{"kind": "statutory_date_passed", "label": "overdue",
            "date": (NOW - timedelta(days=days)).date().isoformat(), "basis": "recorded_receipt"}]
    put(path, doc)
    for n, (request, kind, hours) in enumerate((("R-1", "first-request", 2), ("R-2", "reply-extension", 50),
                                               ("R-9", "reminder-no-response", 200)), 1):
        with mock.patch.object(aq, "_now", return_value=(NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")):
            aq.add_draft(project, item_id=f"{n:064x}", kind=kind, agency_id="alpha-pd", request_id=request,
                         body="BODY-SENTINEL-1 person@example.invalid", evidence={"why": "Recorded request"}, source_run_id=RUN)
    events = []
    for n, state in enumerate(("proposed", "holding")):
        line = {"id": str(n) * 16, "agency_key": "alpha-pd", "template": "L1", "text": "LINE-TEXT-SENTINEL",
                "event": {"type": "sent", "date": "2026-11-04"}}
        events.append({"schema": pu.SCHEMA, "event": "line", "id": line["id"], "ts": NOW.timestamp() - 3600, "line": line})
        if state == "holding":
            events.append({"schema": pu.SCHEMA, "event": "hold", "id": line["id"], "hold_until": NOW.timestamp() + 21600})
    pu.init(project)  # its switch file: without one an export says the updates are not available
    (project / pu.JOURNAL).write_text("".join(json.dumps(e) + "\n" for e in events))
    packet = {"kind": "summary", "agency_key": "alpha-pd", "request_id": "R-1", "source": "fixture",
              "title": "Synthetic summary", "text": "PACKET-TEXT-SENTINEL-1", "documents": [{"sha256": "a" * 64,
              "date_received": "2026-10-20"}], "citations": []}
    pp.propose(project, packet, now=NOW.timestamp() - 13 * 86400)
    return packet


class Home(unittest.TestCase):
    def setUp(self):
        from tests.records.reviewed_mail import reviewed_mail
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        reviewed_mail(self, self.project)
        self.packet = fixture(self.project)

    def model(self, **kwargs):
        model = home.load(**exported(self, self.project, RUN, NOW), **kwargs)
        model["site_prs"] = site_prs.unavailable("site_prs_missing")  # no sidecar: Home says unavailable, never zero
        return model

    def test_newest_counts_links_metadata_and_privacy(self):
        model = self.model()
        rows = home.decision_rows(model, NOW.date())
        queue = [r for r in rows if r["source"] == "queue"]
        self.assertEqual([r["age_hours"] for r in queue], [2, 50, 200])
        self.assertEqual([r["overdue_days"] for r in queue], [None, 30, None])
        holding = next(r for r in rows if r["kind"] == "holding")
        self.assertLess(rows.index(holding), rows.index(queue[1]))
        self.assertLess(rows.index(holding), rows.index(queue[2]))
        for row in rows:
            self.assertTrue(all(row[k] not in (None, "") for k in ("agency", "what", "why", "age_hours", "link")))
        page = home.render_home(model, "unused")
        for text in ("Requests 1 · Follow-ups 2", "Public updates 2 · Packets 1", '<span class="overdue">Past due 30 days</span>',
                     "not a legal finding", "Website changes</a>: not known right now", "Not set up on this console: redactions to sign and findings to review.",
                     'id="standing"', 'id="outstanding"'):
            self.assertIn(text, page)
        # CSS at-rules are not recipient data; the visible document must stay metadata-only.
        visible = page.split('</head>', 1)[1]
        for text in ("BODY-SENTINEL-1", "person@example.invalid", "PACKET-TEXT-SENTINEL-1", "LINE-TEXT-SENTINEL", "@", "<form"):
            self.assertNotIn(text, visible)

    def test_letter_cards_do_not_repeat_letter_under_the_count(self):
        # AGE-3184 census 12-16: under "2 letters to approve", each card's first line read just "Letter". Contract:
        # when every card is a plain letter to approve, the cards leave the word out (agency, wait and button stay);
        # with any other kind of card beside them, every card keeps its kind. Two cards for the same agency still say
        # which is which.
        model = self.model()
        letters = [r for r in model["queue"]["rows"] if r["kind"] in ("first-request", "reply-extension")]
        for row in letters:
            row["kind"] = "correspondence-draft"
        others = [r for r in model["queue"]["rows"] if r not in letters]
        model["ready_mail"] = {r["id"] for r in letters}
        model["queue"]["held_mail"] = {}
        public, packets = model["public"]["lines"], model["packets"]["rows"]

        def cards(page):
            section = page.split('<ul class="decision-cards" role="list">')[1].split("</ul>")[0]
            return re.findall(r'<div id="decision-context-\d+">(.*?)</div><p>Waiting', section, re.S)

        model["queue"]["rows"], model["public"]["lines"], model["packets"]["rows"] = letters, [], []
        same = letters[1]["agency_id"], model["mail_offices"].get(letters[1]["id"])
        letters[1]["agency_id"] = "other-pd"  # two agencies: nothing to tell apart, so the card has no kind line
        if same[1]:
            model["mail_offices"][letters[1]["id"]] = ("other-pd", "Other Police Department", *same[1][2:])
        page = home.render_home(model, "unused")
        self.assertIn('<strong>2</strong> letters to approve', page)
        self.assertIn("Other Police Department", page)
        shown = cards(page)
        self.assertEqual(len(shown), 2)
        for card in shown:
            self.assertFalse(card.startswith("Letter"), card[:80])
            self.assertNotIn(">Letter<", card)
            self.assertFalse(card.startswith(("<br>", " ")), card[:80])
            self.assertNotIn("item 1 of", card.lower())
        self.assertEqual(page.count('">Review and approve</a>'), 2)
        letters[1]["agency_id"] = same[0]
        if same[1]:
            model["mail_offices"][letters[1]["id"]] = same[1]
        # Same agency twice: the cards still say which is which, now starting with the words.
        for row in letters:
            row["agency_id"], row["request_id"] = letters[0]["agency_id"], letters[0]["request_id"]
        twice = cards(home.render_home(model, "unused"))
        self.assertEqual(len(twice), 2)
        for n, card in enumerate(twice, 1):
            self.assertRegex(card, r"^(Request \d+, item|Item) %d of 2" % n)
        # Nearest allowed: a reminder or a public update beside them, and every card keeps its kind.
        model["queue"]["rows"], model["public"]["lines"], model["packets"]["rows"] = letters + others, public, packets
        mixed = cards(home.render_home(model, "unused"))
        self.assertTrue(any(c.startswith("Letter") for c in mixed), [c[:40] for c in mixed])

    def test_drafts_ready_to_decide_come_before_the_ones_on_hold(self):
        # AGE-3184 census 12-16: "4 drafts are on hold:" and four reasons stood between "2 drafts to review" and the
        # two letters G can approve. Fails if the held list comes back above the cards. Nearest allowed: with no
        # card the held list still shows, and the count line stays first.
        model = self.model()
        queue = [r for r in model["queue"]["rows"] if r["kind"] in ("first-request", "reply-extension")]
        held, ready = queue[0], queue[1]
        model["ready_mail"] = {ready["id"]}
        model["queue"]["held_mail"] = {r["id"]: "Some files still need to be checked."
                                       for r in model["queue"]["rows"] if r["id"] != ready["id"]}
        page = home.render_home(model, "unused")
        decide = page.split('<section id="decide">')[1].split('<details id="more">')[0]  # cards hold nested sections
        self.assertLess(decide.index('class="drafts-count"'), decide.index('class="decision-cards"'))
        self.assertLess(decide.index("/approve?id=" + ready["id"]), decide.index('class="held-letters"'))
        self.assertIn('/review?id=%s">' % held["id"], decide.split('class="held-letters"')[1])
        model["ready_mail"] = set()
        model["queue"]["held_mail"][ready["id"]] = "Some files still need to be checked."
        alone = home.render_home(model, "unused").split('<section id="decide">')[1].split('<details id="more">')[0]
        self.assertIn('class="held-letters"', alone)
        # AGE-3184: no letter to approve, so no "0 letters to approve" count above the held list.
        self.assertNotIn('class="drafts-count"', alone)

    def test_only_drafts_on_hold_are_headed_on_hold(self):
        # AGE-3184 census 12-16: Home read "Nothing needs your decision", then the heading "Needs you" over only drafts
        # on hold that wait on something else. Contract: when nothing needs a decision and the section shows only the
        # held list, its heading is "On hold" and the list's first line is the count alone, with no "No packets
        # pending" beside it. Nearest allowed: with one letter to approve, the heading stays "Needs you" and the held
        # list keeps "on hold" in its first line.
        model = self.model()
        letters = [r for r in model["queue"]["rows"] if r["kind"] in ("first-request", "reply-extension")]
        model["queue"]["rows"], model["public"]["lines"], model["packets"]["rows"] = letters, [], []
        model["ready_mail"] = set()
        model["queue"]["held_mail"] = {r["id"]: "Some files still need to be checked." for r in letters}

        def decide(page):
            return page.split('<section id="decide">')[1].split('<section id="home-overview">')[0]

        page = home.render_home(model, "unused")
        self.assertIn("Nothing needs your decision", page)
        section = decide(page)
        self.assertTrue(section.startswith("<h2>On hold</h2>"), section[:80])
        self.assertNotIn("Needs you", section)
        self.assertIn("<p>%d drafts:</p>" % len(letters), section)
        self.assertNotIn("on hold:", section)
        self.assertNotIn("No packets pending", section)
        for row in letters:
            self.assertIn('/review?id=%s"' % row["id"], section)
        # A source that could not be loaded: we cannot say nothing needs G, so the heading stays "Needs you".
        for source in ("timeline", "public"):
            with self.subTest(unloaded=source):
                saved = model[source]
                model[source] = {"state": "unavailable", "code": "fixture_unavailable"}
                try:
                    section = decide(home.render_home(model, "unused"))
                finally:
                    model[source] = saved
                self.assertTrue(section.startswith("<h2>Needs you</h2>"), section[:80])
                self.assertIn("on hold:", section)
        model["ready_mail"] = {letters[0]["id"]}
        del model["queue"]["held_mail"][letters[0]["id"]]
        section = decide(home.render_home(model, "unused"))
        self.assertTrue(section.startswith("<h2>Needs you</h2>"), section[:80])
        self.assertIn("<p>%d draft%s on hold:</p>" % (len(letters) - 1, " is" if len(letters) == 2 else "s are"),
                      section)

    def test_only_replaced_drafts_are_headed_older_drafts(self):
        # AGE-3184 census of main 23a63583 (12-18, throwaway copy, GET only): later letters had replaced every draft
        # that waited, yet Home counted them "on hold". Contract: with nothing to decide, the section is headed "Older
        # drafts" over the one line saying there is nothing to do; with a letter to approve it stays "Needs you" and
        # the line never says "on hold". Fails if "On hold" or a count of drafts on hold comes back.
        from campaign_tool.records.console_page_asks import REPLACED
        model = self.model()
        letters = [r for r in model["queue"]["rows"] if r["kind"] in ("first-request", "reply-extension")]
        model["queue"]["rows"], model["public"]["lines"], model["packets"]["rows"] = letters, [], []
        model["ready_mail"] = set()
        model["queue"]["held_mail"] = {r["id"]: REPLACED for r in letters}

        def decide(page):
            return page.split('<section id="decide">')[1].split('<section id="home-overview">')[0]

        section = decide(home.render_home(model, "unused"))
        self.assertTrue(section.startswith("<h2>Older drafts</h2>"), section[:80])
        self.assertIn("so there is nothing to do: ", section)
        self.assertNotIn("on hold", section.lower())
        self.assertNotIn("Needs you", section)
        for row in letters:
            self.assertIn('/review?id=%s"' % row["id"], section)
        # Nearest allowed: one letter ready to approve keeps "Needs you"; the rest are the one line.
        model["ready_mail"] = {letters[0]["id"]}
        del model["queue"]["held_mail"][letters[0]["id"]]
        section = decide(home.render_home(model, "unused"))
        self.assertTrue(section.startswith("<h2>Needs you</h2>"), section[:80])
        self.assertIn("so there is nothing to do: ", section)
        self.assertNotIn("on hold", section.lower())

    def test_letters_approved_here_are_named_until_a_records_update_uses_them(self):
        # AGE-3184 live 12-18 08:1x: G approved Santa Maria and Paso Robles at 08:10; the letter check then held both,
        # so no records update used the approvals. Home read "Nothing needs your decision" with only the On hold list,
        # Approve "Nothing to approve", and no page named the two letters: it looked as if they had vanished.
        # Contract: each letter G approved here (approve, edit and approve, phone) that no records update has used is
        # named by office with its link, under "Approved by you", with the letter check's reason when it
        # holds one; never counted as needing a decision or on hold. Nearest allowed results that stay out: a saved
        # edit or turn-down (still G's to decide), an approval that cannot be checked, a decided letter.
        model = self.model()
        letters = [r for r in model["queue"]["rows"] if r["kind"] in ("first-request", "reply-extension")][:2]
        held = letters[0]
        base = dict(held, status="pending")
        saved = [dict(base, id="d" * 64, agency_id="alpha-pd", pending_apply="pending apply: edit_click_approve"),
                 dict(base, id="e" * 64, agency_id="beta-so", pending_apply="pending apply: phone_approve")]
        out = [dict(base, id="f" * 64, pending_apply="pending apply: edit"),
               dict(base, id="1" * 64, pending_apply="pending apply: approve", approval_unverified="untrusted"),
               dict(base, id="2" * 64, status="approved", pending_apply="pending apply: approve")]
        model["queue"]["rows"], model["public"]["lines"], model["packets"]["rows"] = [held] + saved + out, [], []
        model["ready_mail"] = set()
        model["queue"]["held_mail"] = {held["id"]: "Some files still need to be checked.",
                                       out[0]["id"]: "Some files still need to be checked.",
                                       saved[0]["id"]: "1 message from this office still to check."}
        page = home.render_home(model, "unused")
        self.assertIn("Nothing needs your decision", page)
        box = page.split('<section class="approved-waiting" role="status">')[1].split("</section>")[0]
        self.assertTrue(box.startswith("<h2>Approved by you</h2><p>You approved 2 letters. A records update checks "
                                       "each one before it goes to your Drafts folder. Some may be there already, so "
                                       "look in Drafts before you make another copy.</p>"), box[:200])
        self.assertEqual(re.findall(r'<li><a href="/review\?id=([0-9a-f]+)">([^<]*)</a>([^<]*)</li>', box),
                         [("d" * 64, "Alpha pd", ": 1 message from this office still to check."),
                          ("e" * 64, "Beta so", "")])
        on_hold = page.split('class="held-letters"')[1].split("</section>")[0]
        self.assertNotIn("d" * 64, on_hold)
        self.assertIn("2 drafts", on_hold)  # the held letter and the saved edit, as before
        self.assertLess(page.index('class="approved-waiting"'), page.index('<section id="decide">'))
        self.assertEqual(banned_words(box), [])
        # One approval: one letter, said once.
        model["queue"]["rows"] = [held, saved[1]]
        one = home.render_home(model, "unused")
        self.assertIn("<p>You approved 1 letter. A records update checks it before it goes to your Drafts folder. "
                      "It may be there already, so look in Drafts before you make another copy.</p>", one)
        model["queue"]["rows"] = [held] + out
        self.assertNotIn("approved-waiting", home.render_home(model, "unused"))

    def test_routine_matches_stay_out_of_home_without_hiding_human_work(self):
        # Legacy evidence is not a reviewed escalation, even when the match names a request.
        tie = aq.add_draft(self.project, item_id='a' * 64, kind='message_link', agency_id='alpha-pd', request_id='R-1',
                           body='Fictional match subject', evidence={'why': 'Fixture email match'}, source_run_id=RUN)
        model = self.model()
        followup = next(row['id'] for row in model['queue']['rows'] if row['kind'] == 'reminder-no-response')
        self.assertIn(tie['id'], [r['id'] for r in model['queue']['rows']])
        page = home.render_home(model, '')
        section = page.split('<section id="decide">', 1)[1].split('<section id="home-overview">', 1)[0]
        self.assertNotIn(tie['id'], page)
        self.assertNotIn('Review email match', page)
        self.assertIn('6 need your decision', page)
        self.assertIn('href="/approve">Start with the first letter</a>', section)
        self.assertRegex(section, r'(?s)id="(decision-context-\d+)">Reminder: no reply.*?href="/approve\?id='
                         + followup + r'" aria-describedby="\1">Review and approve</a>')
        for destination in ('/packets', '/public-updates'):
            self.assertIn(f'href="{destination}"', section)
        self.assertNotIn('<form', section)

        # Recorded or unverified approvals must not create repeat-approval links or inflate the queue count.
        for row in model['queue']['rows']:
            if row['id'] == followup:
                row['pending_apply'] = 'pending apply: phone_approve'
            if row['kind'] == 'first-request':
                row['approval_unverified'] = True
        page = home.render_home(model, '')
        self.assertNotIn(f'/approve?id={followup}', page)
        # AGE-3184 live census 12-15: one approval left, and its own card already opens it, so no "See all 1
        # approval" link repeats it. Fails if the one card is lost or the repeat comes back.
        section = page.split('<section id="decide">', 1)[1].split('<section id="home-overview">', 1)[0]
        self.assertNotIn('class="approve-all"', section)
        self.assertEqual(section.count('aria-describedby="decision-context-1">Review and approve</a>'), 1)
        self.assertIn('4 need your decision', page)
        self.assertIn("<p>Follow-ups 1 · Public updates 2 · Packets 1</p>", section)  # more than one kind: kept
        # Only the letter left: the count reads "1 needs", and "Follow-ups 1" no longer repeats the one card.
        model['public']['lines'], model['packets']['rows'] = [], []
        page = home.render_home(model, '')
        section = page.split('<section id="decide">', 1)[1].split('<section id="home-overview">', 1)[0]
        self.assertIn('<p role="status">1 needs your decision · ', page)
        self.assertNotIn("Follow-ups 1", page)
        self.assertEqual(section.count('<li><h3>'), 1)
        self.assertIn('<p>Waiting 2 days</p><a class="decision-action"', section)
        # An approval with no card of its own (a kind Home does not card) keeps the link to the list.
        rows = home.decision_rows(model, model['now'].date())
        with mock.patch.object(home, 'decision_rows', return_value=[r for r in rows if r['source'] != 'queue']):
            page = home.render_home(model, '')
        self.assertIn('href="/approve">Open the letter</a>', page)

    def test_approval_state_is_said_in_plain_words_and_only_a_wait_reaches_the_top(self):
        # AGE-3184: the approval check reads as Settings says it, in System under More detail. Only "your approvals
        # wait" changes what G should expect, so only that state is also said above Needs you.
        model = self.model()
        wait = ('<p role="status" class="approval-wait">Your approvals are saved, but they wait until the approval '
                'check works again.</p>')
        for state, on_top in (("ok", False), ("unknown", False), ("unavailable", True)):
            page = home.render_home(dict(model, approval_anchor=state), "")
            self.assertEqual(wait in page, on_top, state)
            self.assertEqual(page.count('id="approval-anchor"'), 1, state)
            if on_top:
                self.assertLess(page.index("<h1>Home</h1>"), page.index(wait))
                self.assertLess(page.index(wait), page.index('<p role="status">6 need your decision'))
        old = {k: v for k, v in model.items() if not k.startswith("approval_anchor")}  # a model without the new fields
        page = home.render_home(old, "")
        self.assertIn("Approvals: Not known. This saved copy does not show whether the approval check works.", page)
        self.assertNotIn("approval-wait", page)  # an old saved copy is not proof that approvals wait
        for word in ("anchor", "export", "DEFERRED", "approvals verify"):
            self.assertNotIn(word, visible_text(page))

    def test_mail_note_tops_home_only_while_an_email_is_off_what_happened(self):
        """AGE-3184 live census 12-17 (390 px): a red "1 email reached What happened more than an hour after it came
        in" stood above the status line and pushed Needs you off the phone screen, though that email was already
        filed. An email not filed yet, or a mail check that failed, stays on top; a late email already filed, or an old
        copy of the mail check, is said once, under the tasks, in the same words."""
        model = self.model()
        page_status = '<p role="status">6 need your decision'
        base = dict(check="agency_mail", total=3, synced_at=None, stale=False, since=None)
        cases = {"waiting": (dict(base, state="warn", unhandled=1, overdue=0, late_intake=0), True),
                 "overdue": (dict(base, state="stop", unhandled=2, overdue=2, late_intake=1), True),
                 "failed": (dict(check="agency_mail", state="stop", unhandled=None, since=None), True),
                 "late, filed": (dict(base, state="warn", unhandled=0, overdue=0, late_intake=1), False),
                 "old copy": (dict(base, state="warn", unhandled=0, overdue=0, late_intake=0, stale=True,
                                   synced_at="2026-11-04T21:30:00+00:00"), False)}
        for name, (check, on_top) in cases.items():
            with self.subTest(name):
                page = home.render_home(dict(model, health={"report": {"checks": [check]}}), "")
                words = mail_coverage.words(check)
                self.assertEqual(page.count(words), 1)
                spot = page.index(words)
                self.assertEqual(spot < page.index(page_status), on_top)
                para = page[page.rindex("<p ", 0, spot):spot]
                if not on_top:  # under the tasks and Agencies past due, never folded under More detail
                    self.assertLess(page.index("</section>", page.index('<section id="decide">')), spot)
                    self.assertLess(spot, page.index('<details id="more">'))
                    # Live 390 px after b130bdda: the filed late email still read red. Nothing to do: a plain note.
                    self.assertEqual(para, '<p role="status"><strong>')
                    # Go-live and Health call banner() without calm: the same late email there stays a warning.
                    self.assertEqual(mail_coverage.banner(check).startswith('<p role="alert"'),
                                     bool(check["late_intake"]))
                elif check["state"] == "stop":
                    self.assertEqual(para, '<p role="alert" class="diag overdue"><strong>')
        clear = home.render_home(dict(model, health={"report": {"checks": [
            dict(base, state="ok", unhandled=0, overdue=0, late_intake=0)]}}), "")
        self.assertNotIn("Every email from an agency", clear)

    # The campaign detail below the changed Home surfaces is pinned byte-for-byte to the synthetic fixture: AGE-894
    # moved the "More detail" opening tag up; AGE-3184 rewrote these sections in plain words (pinned here).
    def test_rest_of_home_is_byte_identical_to_main(self):
        page = home.render_home(self.model(), "")
        detail = page[page.index('<section id="week">'):].replace(
            '<section id="system">', '<details id="more"><summary>More detail</summary>\n<section id="system">', 1)
        detail = SECTION.sub('', detail)
        self.assertEqual(hashlib.sha256(detail.encode()).hexdigest(), HOME_REST_SHA256)
        self.assertTrue(page.index('<section id="decide">') <
                        page.index('<details id="more">') < page.index('<section id="week">') <
                        page.index('<section id="system">'))
        self.assertEqual(page.count('<section id="system">'), 1)

    def test_each_next_step_is_said_once(self):
        """AGE-3184 live census 12-15: Home's Next steps and Where each agency stands both said each agency's next
        step. Where each agency stands now keeps only where it stands for an agency Next steps lists; an agency Next
        steps does not list (past its first 10) keeps its step there."""
        model = self.model()
        page = home.render_home(model, "")
        step = "Review the draft: Ask for missing records."
        self.assertEqual(page.count(step), 1)
        self.assertIn("<p>ALPHA-PD: %s</p>" % step, page.split('<section id="next">')[1].split("</section>")[0])
        standing = page.split('<section id="standing">')[1].split("</section>")[0]
        self.assertIn('ALPHA-PD</a>: <strong class="overdue">Past due</strong> since Oct 6.</li>', standing)
        self.assertEqual([r["key"] for r in home.next_step_rows(model, NOW.date())], ["alpha-pd"])
        alone = home.console_standing.render_standing(model, NOW.date())  # nothing said elsewhere: the step stays
        self.assertIn("since Oct 6. %s</li>" % step, alone)

    def test_layout_labels_and_review_links(self):
        model = self.model()
        rows = home.decision_rows(model, NOW.date())
        page = home.render_home(model, "")
        self.assertIn('<p role="status">6 need your decision · ', page)
        self.assertLess(page.index('6 need your decision'), page.index('<section id="decide">'))
        start = page.index('<details id="more">')
        end = page.rindex('</details>')  # More detail closes last; its sections may fold their own lists (AGE-3184)
        self.assertLess(page.index('<section id="decide">'), start)
        for text in ('id="standing"', 'id="outstanding"', 'Website changes</a>: not known right now', 'Not set up on this console: redactions to sign and findings to review.'):
            self.assertTrue(start < page.index(text) < end, text)
        self.assertIn('<summary>More detail</summary>', page)
        # AGE-894: the three Home sections come first; the older detail sections sit inside More detail.
        self.assertTrue(page.index('id="decide"') < page.index('id="home-overview"') < page.index('id="not-working"')
                        < start < page.index('id="week"') < end)
        self.assertTrue(start < page.index('id="week"') < page.index('id="waiting"') < end)
        self.assertTrue(page.index('id="waiting"') < page.index('id="timeline"') < page.index('id="next"') < end)
        top = page[page.index('<main id="content"'):start]
        self.assertEqual(re.findall(r'<section id="([^"]+)"', top), ['decide', 'home-overview', 'not-working'])
        cards = page.split('<ul class="decision-cards" role="list">', 1)[1].split('</ul>', 1)[0]
        self.assertIn('<h3><a href="/agency?agency=alpha-pd">ALPHA-PD</a></h3>', cards)
        queue = {r['kind']: r for r in rows if r['source'] == 'queue'}
        expected = [('/approve?id=' + queue[kind]['id'], 'Review and approve') for kind in
                    ('reply-extension', 'reminder-no-response', 'first-request')]
        expected += [('/public-updates', 'Review public update')] * 2 + [('/packets', 'Review update packet')]
        self.assertEqual(re.findall(r'<a class="decision-action" href="([^"]+)" aria-describedby="decision-context-\d+">([^<]+)</a>',
                                    cards), expected)
        self.assertEqual({r["link"] for r in rows if r["source"] == "packets"}, {"/packets"})
        self.assertEqual({r["what"] for r in rows if r["source"] == "public"}, {"Public update: Request sent, Nov 4, 2026"})
        self.assertEqual({r["what"] for r in rows if r["source"] == "packets"}, {"Update packet"})

    def test_label_map_unknown_escaping_and_age_ties(self):
        model = self.model()
        template = model["queue"]["rows"][0]
        model["public"]["lines"] = []
        model["packets"]["rows"] = []
        expected = {
            "first-request": "First request", "reminder-no-response": "Reminder: no reply",
            "reminder-promised-date": "Reminder: promised date passed",
            "formal-notice-no-response": "Formal notice: no reply", "appeal-denial": "Reply to a refusal",
            "reply-extension": "Reply to an extension", "fee-reply": "Reply about fees",
            "followup-missing-records": "Ask for missing records", "next-social-post": "Suggested post",
            "next-site-update": "Suggested site update", "next-followup-probe": "Suggested follow-up",
            "<unknown>": "<unknown>",
        }
        model["queue"]["rows"] = [template | {"kind": kind, "id": kind} for kind in reversed(expected)]
        rows = home.decision_rows(model, NOW.date())
        self.assertEqual([r["id"] for r in rows], sorted(expected))
        self.assertEqual({r["kind"]: r["what"] for r in rows}, expected)
        self.assertIn('&lt;unknown&gt;', home.render_home(model, ""))
        self.assertNotIn('<unknown>', home.render_home(model, ""))
        model["queue"]["rows"] += [template | {"id": "undated", "created_at": None}]
        rows = home.decision_rows(model, NOW.date())
        self.assertEqual((rows[-1]["id"], rows[-1]["age_hours"]), ("undated", None))
        for state in ("rejected", "cancelled", "expired"):
            model["queue"]["rows"] = [template | {"status": state}]
            self.assertEqual(home.decision_rows(model, NOW.date()), [])
            page = home.render_home(model, "")
            self.assertIn('Nothing needs your decision', page)
            self.assertNotIn('Requests 0', page)

    def test_decisions_same_hour_are_exact_newest_first(self):
        items = ["a" * 64, "f" * 64]
        if aq.draft_id(items[0], "first-request") > aq.draft_id(items[1], "first-request"):
            items.reverse()  # older draft gets the lexically smaller id, so an id sort would be wrong
        ids = []
        for item, stamp, req in zip(items, ("2026-11-04T23:01:00Z", "2026-11-04T23:59:00Z"), ("R-3", "R-4")):
            with mock.patch.object(aq, "_now", return_value=stamp):
                ids.append(aq.add_draft(self.project, item_id=item, kind="first-request", agency_id="alpha-pd",
                                        request_id=req, body="BODY-SENTINEL-1", evidence={"why": "Recorded request"},
                                        source_run_id=RUN)["id"])
        older, newer = ids
        self.assertLess(older, newer)
        model = self.model()
        rows = [r for r in home.decision_rows(model, NOW.date()) if r["id"] in ids]
        self.assertEqual([r["age_hours"] for r in rows], [0, 0])
        self.assertEqual([r["id"] for r in rows], [newer, older])
        page = home.render_home(model, "")
        # Both have no clock; the Approve queue breaks that tie by oldest creation first.
        self.assertLess(page.index("/approve?id=" + older), page.index("/approve?id=" + newer))

    def test_decisions_cross_source_exact_time_order(self):
        model = self.model()
        stamp = lambda minutes: (NOW - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        template = model["queue"]["rows"][0]
        model["queue"]["rows"] = [
            template | {"id": "q-pending", "created_at": stamp(50)},
            template | {"id": "q-approved", "status": "approved", "revision": 1, "created_at": stamp(10)}]
        model["public"]["lines"] = [dict(model["public"]["lines"][0], id="p-line", proposed_at=NOW.timestamp() - 30 * 60)]
        model["packets"]["rows"] = [dict(model["packets"]["rows"][0], id="p-packet", proposed_at=stamp(40), age_hours=0)]
        rows = home.decision_rows(model, NOW.date())
        self.assertEqual([r["id"] for r in rows], ["p-line", "p-packet", "q-pending"])  # an approved letter has no card
        self.assertEqual([r["source"] for r in rows], ["public", "packets", "queue"])
        self.assertEqual({r["age_hours"] for r in rows}, {0})

    def test_decisions_exact_ties_and_unknown_times(self):
        model = self.model()
        template = model["queue"]["rows"][0]
        line = model["public"]["lines"][0]
        keys = set(home.decision_rows(model, NOW.date())[0])
        model["packets"]["rows"] = []
        same = "2026-11-04T23:00:00Z"
        model["queue"]["rows"] = [
            template | {"id": "b", "created_at": same}, template | {"id": "a", "created_at": same},
            template | {"id": "x-missing", "created_at": None}, template | {"id": "x-bad", "created_at": "not a time"}]
        lines = [dict(line, id=ident, proposed_at=value) for ident, value in (
            ("a", NOW.timestamp() - 3600), ("l-bool", True), ("l-text", same), ("l-nan", float("nan")),
            ("l-inf", float("inf")), ("l-huge", 1e30), ("l-none", None), ("l-zero", 0))]
        expected = [("a", "public"), ("a", "queue"), ("b", "queue"), ("l-zero", "public"), ("l-bool", "public"),
                    ("l-huge", "public"), ("l-inf", "public"), ("l-nan", "public"), ("l-none", "public"),
                    ("l-text", "public"), ("x-bad", "queue"), ("x-missing", "queue")]
        for order in (lines, lines[::-1]):
            model["public"]["lines"] = order
            rows = home.decision_rows(model, NOW.date())
            self.assertEqual([(r["id"], r["source"]) for r in rows], expected)
            self.assertEqual({frozenset(r) for r in rows}, {frozenset(keys)})
            self.assertEqual([r["age_hours"] for r in rows if r["id"].startswith(("l-b", "l-h", "l-i", "l-n", "l-t", "x-"))],
                             [None] * 8)
        home.render_home(model, "")

    def test_decisions_future_times_do_not_collapse_order(self):
        model = self.model()
        stamp = lambda minutes: (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        template = model["queue"]["rows"][0]
        model["public"]["lines"], model["packets"]["rows"] = [], []
        model["queue"]["rows"] = [template | {"id": ident, "created_at": stamp(m)}
                                  for ident, m in (("past", -10), ("far", 60), ("near", 30))]
        before = json.dumps(model["queue"]["rows"], sort_keys=True)
        rows = home.decision_rows(model, NOW.date())
        self.assertEqual([r["id"] for r in rows], ["far", "near", "past"])
        self.assertEqual([r["age_hours"] for r in rows], [0, 0, 0])
        self.assertEqual(json.dumps(model["queue"]["rows"], sort_keys=True), before)
        self.assertNotIn("BODY-SENTINEL", home.render_home(model, ""))

    def test_sends_revision_matching_next_kinds_and_unknown_outcome(self):
        model = self.model()
        approved = dict(model["queue"]["rows"][0], status="approved", revision=2)
        model["queue"]["rows"].append(approved | {"id": "approved"})
        for kind in home.NEXT:
            model["queue"]["rows"].append(approved | {"id": kind, "kind": kind, "status": "pending"})
        for state, revision, count in (("sent", 2, 0), ("failed", 2, 0), ("unknown", 1, 0), ("unknown", 2, 1), ("attempt", 2, 1)):
            with self.subTest(state=state, revision=revision):
                model["sends"]["rows"] = [{"queue_id": "approved", "revision": revision, "state": state}]
                cards = [r for r in home.decision_rows(model, NOW.date()) if r["id"] == "approved"]
                self.assertEqual([(r["kind_group"], r["why"], r["link"]) for r in cards],
                                 [("send", home.UNCLEAR_SEND, "/review?id=approved")] * count)
                # AGE-3184: the warning is on the Home card itself, and never sends G to Sent mail (our sends leave
                # no copy there).
                shown = visible_text(home.render_home(model, ""))
                self.assertEqual("We cannot tell if it went out. Do not send it again until someone checks what happened."
                                 in shown, bool(count))
                self.assertNotIn("Sent mail", shown)
                self.assertNotIn("reconcile", shown)
        model["sends"]["rows"] = []
        rows = home.decision_rows(model, NOW.date())
        self.assertNotIn("approved", [r["id"] for r in rows])  # an approved letter with no result has no card
        for kind, (group, _) in home.NEXT.items():
            row = next(r for r in rows if r["kind"] == kind)
            self.assertEqual((row["kind_group"], row["link"]), (group, "/review?id=" + kind))

    def test_approved_letters_in_drafts_are_named_once_as_their_pages_say(self):
        """AGE-3184 census 12-17: three approved letters sat in G's Drafts folder, each page said "Approved, not sent. A
        copy went to your Drafts folder.", and Home said only "Nothing needs your decision"."""
        from campaign_tool.records import console_review as review, mail_drafts as md

        model = self.model()
        base = dict(model["queue"]["rows"][0], kind="reply-extension", status="approved", revision=2)

        class Source:
            def __init__(self, results=(), placements=(), error=None):
                self.results, self.placements, self.error = list(results), list(placements), error

            def send_results(self):
                return self.results

            def mail_drafts(self):
                if self.error:
                    raise self.error
                return self.placements

        def place(state="placed", revision=2, **extra):
            return {"queue_id": "approved", "revision": revision, "state": state, "at": "2026-11-04T20:00:00Z", **extra}

        sent = {"at": "2026-11-04T21:00:00Z"}
        cases = [  # (row changes, send results, copies in Drafts, listed on Home)
            ({}, [], [place()], True),
            ({}, [], [place("found_existing")], True),
            ({}, [], [place(revision=1)], False),  # only an older text's copy: this one is not in Drafts
            ({}, [], [place(sent_from_mail=sent)], False),
            ({}, [], [place("failed", code="mailbox_unavailable")], False),
            ({}, [], [], False),
            ({}, [{"queue_id": "approved", "revision": 2, "state": "attempt"}], [place()], False),
            ({}, [{"queue_id": "approved", "revision": 1, "state": "sent"}], [place()], False),
            ({"status": "pending"}, [], [place()], False),
            ({"approval_unverified": "anchor"}, [], [place()], False),
            ({"kind": "next-site-update"}, [], [place()], False),
            ({"kind": "message_link"}, [], [place()], False),
        ]
        for changes, results, placements, listed in cases:
            with self.subTest(changes=changes, results=results, placements=placements):
                row = base | {"id": "approved"} | changes
                model["queue"]["rows"] = [row]
                source = Source(results, placements)
                state = home.in_drafts_model(model, source)
                self.assertEqual([r["id"] for r in state["rows"]], ["approved"] if listed else [])
                # The letter's own page says it waits in Drafts exactly when Home lists it (a message link's page has
                # its own status line, LINK_STATUS).
                if row["status"] == "approved" and not row.get("approval_unverified") and row["kind"] != "message_link":
                    unsent, delivery = review.delivery_context(source, row)
                    status = review.approval_status(row, source, None if unsent else delivery)
                    self.assertEqual(status.startswith("Approved, not sent. A copy went to your Drafts folder."), listed)
                page = home.render_home(dict(model, in_drafts=state), "")
                self.assertEqual('id="to-send"' in page, listed)
        model["queue"]["rows"] = [base | {"id": "approved"}, base | {"id": "second", "agency_id": "beta-pd"}]
        # One letter in Drafts beside one already sent from mail, in both orders: only the one in Drafts is listed.
        for order in (1, -1):
            mixed = Source([], [place(), place(sent_from_mail=sent) | {"queue_id": "second"}][::order])
            self.assertEqual([r["id"] for r in home.in_drafts_model(dict(model, queue=dict(
                model["queue"], rows=model["queue"]["rows"][::order])), mixed)["rows"]], ["approved"])
        source = Source([], [place(), place() | {"queue_id": "second"}])
        model["in_drafts"] = home.in_drafts_model(model, source)
        model["public"]["lines"] = model["packets"]["rows"] = []
        page = home.render_home(model, "")
        section = re.search(r'<section id="to-send">.*?</section>', page, re.S)[0]
        self.assertEqual(visible_text(section).split(), (
            "Check your Drafts folder 2 approved letters may still be in your Drafts folder. Send any that are "
            "still there from your email. ALPHA-PD Beta pd").split())
        self.assertEqual(re.findall(r'href="([^"]+)"', section), ["/review?id=approved", "/review?id=second"])
        self.assertLess(page.index('id="to-send"'), page.index('id="decide"'))
        self.assertEqual(banned_words(section), [])
        # A letter to send is something to do: never "Nothing needs you" beside it.
        self.assertIn("<p>Nothing to approve.</p>", page)
        self.assertNotIn("All caught up", page)
        # A turned-down letter still in Drafts could be sent by mistake (live 12-29: one Morro Bay draft): it is named,
        # never as approved, and Home does not say nothing needs him.
        both = model["queue"]["rows"]
        model["queue"]["rows"] = [base | {"id": "approved", "status": "rejected", "revision": 4}]
        model["in_drafts"] = home.in_drafts_model(model, Source([], [place()]))
        page = home.render_home(model, "")
        section = re.search(r'<section id="to-send">.*?</section>', page, re.S)[0]
        self.assertEqual(visible_text(section).split(), (
            "Check your Drafts folder 1 turned-down letter may still be in your Drafts folder. Do not send it; delete "
            "it there. ALPHA-PD").split())
        self.assertEqual(banned_words(section), [])
        self.assertNotIn("All caught up", page)
        # An approved letter whose copy was removed from Drafts is not sent: with nothing else to show, Home still
        # names it, never "All caught up" (#2787 release review).
        model["queue"]["rows"] = [base | {"id": "approved"}]
        model["in_drafts"] = home.in_drafts_model(model, Source([], [place(left_drafts=True)]))
        self.assertEqual(model["in_drafts"]["rows"], [])
        page = home.render_home(model, "")
        section = re.search(r'<section id="to-send">.*?</section>', page, re.S)[0]
        self.assertEqual(visible_text(section).split(), (
            "Approved, not sent 1 approved letter is no longer in your Drafts folder and is not recorded as sent. "
            "ALPHA-PD").split())
        self.assertEqual(re.findall(r'href="([^"]+)"', section), ["/review?id=approved"])
        self.assertEqual(banned_words(section), [])
        self.assertNotIn("All caught up", page)
        model["queue"]["rows"] = both
        # #2576 RETURN: G may have sent it from his mail app since the last mail check, and with no readable mail history
        # sent_from_mail (the real producer) leaves the copy unmarked. The letter is still named, but the words never
        # say it is in Drafts now, nor tell G to send it without looking: only one still there is sent.
        model["queue"]["rows"] = model["queue"]["rows"][:1]
        unseen = md.sent_from_mail(self.project, [place(message_id="<synthetic@example.test>")])
        self.assertNotIn("sent_from_mail", unseen[0])
        model["in_drafts"] = home.in_drafts_model(model, Source([], unseen))
        shown = visible_text(home.render_home(model, ""))
        self.assertIn("1 approved letter may still be in your Drafts folder. If it is, send it from your email.", shown)
        # AGE-3184 live census 12-18 (1366 px and 390 px): the box read 22 words ("We put 1 approved letter in your
        # Drafts folder and have not seen it sent. If it is still there, ...") above the letters to approve. Same
        # facts, fewer words; still never a claim that it is in Drafts now.
        for claim in ("is in your Drafts", "are in your Drafts", "Drafts folder. Send", "Ready to send", "We put"):
            self.assertNotIn(claim, shown)
        # Copies that cannot be read: say so, never "nothing to send".
        model["in_drafts"] = home.in_drafts_model(model, Source(error=md.MailDraftError("mail_drafts_invalid")))
        self.assertEqual(model["in_drafts"]["state"], "unavailable")
        self.assertIn("We cannot tell which approved letters we put in your Drafts folder.", home.render_home(model, ""))

    def test_a_decision_comes_before_letters_already_approved(self):
        # AGE-3184 live 390 px after f268d369: "Check your Drafts folder" and its three office links filled the phone
        # screen above "Needs you", and the one letter to approve started under the bottom bar. Contract: with a
        # decision card on Home, "Needs you" comes first and the Drafts-folder box and the box of letters approved
        # here follow it, before "Agencies past due"; with nothing to decide they stay on top (test above). Fails if
        # either box is above the decision, is lost, or is said twice.
        from campaign_tool.records import console_page_approve as cpa
        model = self.model()
        ready = next(r for r in model["queue"]["rows"] if r["id"] in model["ready_mail"])
        saved = dict(ready, id="s" * 64, agency_id="beta-pd", pending_apply=sorted(cpa.RECORDED)[0])
        model["queue"]["rows"] = [ready, saved]
        model["in_drafts"] = {"state": "ok", "rows": [dict(ready, id="d" * 64, status="approved")]}
        page = home.render_home(model, "")
        decide, overview = page.index('id="decide"'), page.index('id="home-overview"')
        self.assertIn('class="decision-cards"', page)
        for box in ('id="to-send"', 'class="approved-waiting"'):
            with self.subTest(box=box):
                self.assertEqual(page.count(box), 1)
                self.assertLess(decide, page.index(box))
                self.assertLess(page.index(box), overview)
        self.assertLess(page.index('/approve?id=%s' % ready["id"]), page.index('id="to-send"'))
        # Nearest allowed: the same boxes with nothing to decide stay above the decide section.
        model["queue"]["rows"] = [saved]
        model["public"]["lines"] = model["packets"]["rows"] = []
        page = home.render_home(model, "")
        self.assertNotIn('class="decision-cards"', page)
        for box in ('id="to-send"', 'class="approved-waiting"'):
            with self.subTest(nothing_to_decide=box):
                self.assertEqual(page.count(box), 1)
                self.assertLess(page.index(box), page.index('id="decide"'))

    def test_pending_exact_keys_readonly_and_legacy_status(self):
        path = self.project / pp.JOURNAL
        before = path.read_bytes()
        legacy = pp.status(self.project, NOW.timestamp())
        rows = pp.pending(self.project, NOW.timestamp())
        self.assertEqual(set(rows[0]), set("id revision status kind agency_key request_id source title proposed_at age_hours expires_at hours_to_expiry approved_at signed_by".split()))
        self.assertEqual((rows[0]["request_id"], rows[0]["source"], rows[0]["age_hours"], rows[0]["hours_to_expiry"]), ("R-1", "fixture", 312, 24))
        self.assertEqual((rows[0]["proposed_at"], rows[0]["expires_at"]), ("2026-10-23T00:00:00Z", "2026-11-06T00:00:00Z"))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(pp.status(self.project, NOW.timestamp()), legacy)
        self.assertEqual(set(legacy["packets"][0]), set("id revision status kind agency_key title".split()))
        self.assertEqual(pp.propose(self.project, self.packet, now=NOW.timestamp())["result"], "duplicate")
        self.assertEqual(len(pp.pending(self.project, NOW.timestamp())), 1)
        self.assertEqual(pp.pending(self.project, NOW.timestamp() + 2 * 86400), [])
        with pp._Locked(self.project) as lock:
            lock.append("approved", NOW.timestamp(), id=rows[0]["id"], revision=0, principal="synthetic", signature="fixture")
        approved = pp.pending(self.project, NOW.timestamp())[0]
        self.assertEqual((approved["status"], approved["signed_by"], approved["approved_at"]),
                         ("approved", "synthetic", "2026-11-05T00:00:00Z"))
        self.assertFalse(any(r["source"] == "packets" for r in home.decision_rows(self.model(), NOW.date())))
        for state in ("rejected", "cancelled", "written"):
            path.write_bytes(before)
            with pp._Locked(self.project) as lock:
                if state == "written":
                    lock.append("approved", NOW.timestamp(), id=rows[0]["id"], revision=0, principal="synthetic", signature="fixture")
                lock.append(state, NOW.timestamp(), id=rows[0]["id"], revision=0, file="fixture", file_sha256="a" * 64)
            self.assertEqual(pp.pending(self.project, NOW.timestamp()), [])
        path.write_bytes(before)
        pp.propose(self.project, self.packet | {"title": "New revision"}, now=NOW.timestamp())
        with pp._Locked(self.project) as lock:
            lock.append("approved", NOW.timestamp(), id=rows[0]["id"], revision=0, principal="stale", signature="fixture")
        self.assertEqual([(r["revision"], r["status"]) for r in pp.pending(self.project, NOW.timestamp())], [(1, "proposed")])

    def test_missing_invalid_and_independent_sources(self):
        path = self.project / pp.JOURNAL
        path.unlink()
        self.assertEqual(pp.pending(self.project), [])
        self.assertEqual(pp.status(self.project), {"switch": "OFF", "packets": []})
        self.assertFalse(path.exists())
        page = home.render_home(self.model(), "")
        self.assertIn("No packets pending", page)
        self.assertNotIn("packets: unavailable", page)
        path.write_bytes(b"not-json\n")
        with self.assertRaisesRegex(pp.PacketError, "journal_invalid"):
            pp.pending(self.project)
        self.assertIn("update packets: unavailable", home.render_home(self.model(), ""))
        for source in ("timeline", "queue", "public", "packets", "sends"):
            model = self.model()
            model[source] = {"state": "unavailable", "code": "synthetic_bad"}
            page = home.render_home(model, "")
            self.assertIn(plain([source])[0] + ": unavailable", page)
            self.assertIn("Needs you", page)
        with mock.patch.object(mail_send, "results", side_effect=OSError):
            self.assertEqual(self.model()["sends"]["state"], "unavailable")
        (self.project / "approvals" / mail_send.RESULTS).write_bytes(b"invalid\n")
        self.assertEqual(self.model()["sends"]["state"], "unavailable")
        (self.project / pu.JOURNAL).write_bytes(b"invalid\n")
        self.assertEqual(self.model()["public"]["state"], "unavailable")
        (self.project / "approvals" / "queue.jsonl").write_bytes(b"invalid\n")
        self.assertEqual(self.model()["queue"]["state"], "unavailable")
        timeline = self.project / "run-outputs" / RUN / "outcomes/timeline.json"
        doc = json.loads(timeline.read_text())
        doc["run_id"] = "stale"
        put(timeline, doc)
        model = self.model()
        self.assertEqual(model["timeline"]["code"], "run_mismatch")
        self.assertTrue(all(r["overdue_days"] is None for r in home.decision_rows(model, NOW.date())))


class UnknownCounts(unittest.TestCase):
    """DFGL-13: a source that cannot be read is named in a banner and its counts print as unknown, never 0."""
    setUp, model = Home.setUp, Home.model

    # The overview must link to the entire queue and distinguish a verified zero from a partial count.
    # AGE-894: it is now "Agencies past due": one read-only card per agency past due (one tap to its timeline).
    # AGE-3184: the same "Past due" words as the Agencies page and the waiting list, never upper case.
    def test_overview_counts_and_read_only_destinations(self):
        model = self.model()

        def overview():
            page = home.render_home(model, '')
            start, end = page.index('<section id="home-overview"'), page.index('<section id="decide">')
            overview = page[start:page.index('</section>', start)]
            self.assertLess(end, start)
            self.assertNotIn('<form', overview)
            return overview, page

        html, page = overview()
        self.assertEqual(re.findall(r'href="([^"]+)"', html), ['/agency?agency=alpha-pd', '/board?filter=overdue'])
        self.assertIn('<h2>Agencies past due</h2>', html)
        # AGE-3184 live census 12-15: "Past due" once per card, and no "1 request" line for a single request
        self.assertIn('<strong>ALPHA-PD</strong><span class="overdue">30 days past due</span></a>', html)
        self.assertNotIn('1 request past due', html)
        self.assertEqual(html.count('Past due'), 0)
        self.assertIn('not a legal finding', html)
        self.assertIn('>See the request past due<', html)  # AGE-3184: never "See all 1 request"
        self.assertNotIn('OVERDUE', page)
        self.assertIn('6 need your decision', page)
        model['waiting']['rows'] = []
        model['queue']['rows'] = model['public']['lines'] = model['packets']['rows'] = []
        html, page = overview()
        self.assertEqual(re.findall(r'href="([^"]+)"', html), [])  # AGE-3184: no link to an empty list
        self.assertIn('No agency is past due on our records.', html)
        self.assertNotIn('See all', html)
        self.assertIn('All caught up. Nothing needs you.', page)
        model['received'] = model['packets'] = {'state': 'unavailable'}
        html, page = overview()
        self.assertEqual(re.findall(r'href="([^"]+)"', html), [])
        self.assertIn('Not known which agencies are past due: some request information could not be loaded.', html)
        self.assertNotIn('No agency is past due', html)
        self.assertIn('We cannot tell what needs your decision', page)
        self.assertNotIn('All caught up', page)

    def test_a_letter_that_waits_to_go_out_is_listed_and_home_is_not_all_caught_up(self):
        model = self.model()
        row = next(r for r in model['queue']['rows'] if r['status'] == 'pending')
        view = {'state': 'waiting', 'words': 'Goes out at 3:42 PM. If', 'short': 'Goes out at 3:42 PM', 'choices': False}
        model['public']['lines'] = model['packets']['rows'] = []
        model['queue']['rows'] = [dict(row, kind='correspondence-draft', letter=view)]
        page = home.render_home(model, '')
        self.assertIn('</a>: Goes out at 3:42 PM</li>', page)
        self.assertIn('<p>Nothing to approve.</p>', page)
        self.assertNotIn('All caught up', page)

    def test_overdue_agencies_group_requests_most_overdue_first_and_escape(self):
        model = self.model()
        row = model['waiting']['rows'][0]
        model['waiting']['rows'] = [
            row | {'agency_key': 'b/<pd>', 'agency': '<Beta>', 'request_id': 'B-1', 'overdue': True, 'days': 40},
            row | {'agency_key': 'b/<pd>', 'agency': '<Beta>', 'request_id': 'B-2', 'overdue': True, 'days': 3},
            row | {'agency_key': 'alpha-pd', 'agency': 'ALPHA-PD', 'request_id': 'A-1', 'overdue': True, 'days': None},
            row | {'agency_key': 'delta', 'agency': 'Delta', 'request_id': 'D-1', 'overdue': True, 'days': 1},
            row | {'agency_key': 'gamma', 'agency': 'Gamma', 'request_id': 'G-1', 'overdue': False, 'days': None}]
        html = home.render_overview(4, model['waiting'])
        self.assertEqual(re.findall(r'href="([^"]+)"', html),
                         ['/agency?agency=b%2F%3Cpd%3E', '/agency?agency=alpha-pd', '/agency?agency=delta',
                          '/board?filter=overdue'])
        self.assertIn('<strong>&lt;Beta&gt;</strong><span class="overdue">40 days past due</span>'
                      '<span class="muted">2 requests</span></a>', html)
        self.assertIn('<strong>ALPHA-PD</strong><span class="overdue">Past due</span></a>', html)  # days not known
        self.assertIn('<strong>Delta</strong><span class="overdue">1 day past due</span></a>', html)  # not "1 days"
        self.assertNotIn('1 request past due', html)
        self.assertNotIn('Gamma', html)
        self.assertNotIn('<Beta>', html)

    def test_drafts_to_review_count_and_three_home_sections(self):
        page = home.render_home(self.model(), '')
        decide = page.split('<section id="decide">', 1)[1].split('</section>', 1)[0]
        # AGE-3184 census 12-16: "2 drafts to review" over "See all 2 approvals": one list, two names, the count twice.
        # Contract: the count names letters as the Approve page does, the button says what it opens and carries no
        # second count, and the first card is the letter the button opens (the Approve page's first).
        self.assertIn('<p class="drafts-count"><strong>3</strong> letters to approve</p>', decide)
        self.assertLess(decide.index('letters to approve'), decide.index('>Start with the first letter</a>'))
        for old in ('drafts to review', 'See all', 'approvals<'):
            self.assertNotIn(old, decide)
        model = self.model()
        first = console_page_approve.pending(model['queue']['rows'], model, model['now'].date())[0]['id']
        cards = page.split('<section id="decide">', 1)[1]
        self.assertRegex(cards, r'(?s)^(?:(?!/approve\?id=).)*/approve\?id=%s"' % re.escape(first))
        model['queue']['rows'] = []
        empty = home.render_home(model, '')
        self.assertNotIn('to approve', empty)  # nothing to approve is never "0 letters to approve"
        self.assertNotIn('class="approve-all"', empty)
        model['queue'] = {'state': 'unavailable', 'code': 'synthetic_bad'}
        self.assertNotIn('to approve', home.render_home(model, ''))  # unknown, never a 0 count
        # No go-live evidence on this console: Not working yet says unknown, never "all working".
        section = page.split('<section id="not-working">', 1)[1].split('</section>', 1)[0]
        self.assertIn('which steps are not working yet. This does not mean that everything works.', section)
        self.assertNotIn('are working', section)

    def test_complete_fixture_has_no_banner_and_known_counts(self):
        page = home.render_home(self.model(), '')
        self.assertNotIn('Some information could not be loaded', page)
        self.assertNotIn('We cannot tell what needs your decision', page)
        self.assertRegex(page, r'<p role="status">\d+ need your decision')
        self.assertIn('waiting on agencies (', page)

    def test_missing_received_items_banner_and_no_zero_waiting(self):
        (self.project / "run-outputs" / RUN / "outcomes/received-items.json").unlink()
        page = home.render_home(self.model(), '')
        self.assertIn('<div role="status" class="diag">Some information could not be loaded: received documents. '
                      'Counts that depend on it show as unknown.</div>', page)
        self.assertIn('cannot tell what is waiting on agencies', page)
        self.assertNotRegex(page, r'\b0 waiting')
        self.assertNotIn('No requests waiting on agencies', page)
        self.assertNotRegex(page, r'\d+ waiting on agencies \(')
        # a request list that is empty because the source is missing is "not known", not "none"
        timeline = self.project / "run-outputs" / RUN / "outcomes/timeline.json"
        put(timeline, json.loads(timeline.read_text()) | {"requests": []})
        page = home.render_home(self.model(), '')
        self.assertIn('Not known: the list of records received could not be loaded.', page)
        self.assertNotIn('No requests waiting on agencies', page)

    def test_unreadable_decision_source_makes_decision_count_unknown(self):
        for source in ("queue", "public", "packets", "sends"):
            model = self.model()
            model[source] = {"state": "unavailable", "code": "synthetic_bad"}
            page = home.render_home(model, '')
            self.assertIn('We cannot tell what needs your decision', page, source)
            self.assertNotRegex(page, r'\b0 need your decision')
            self.assertIn('Some information could not be loaded: ', page)


class Week(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        self.enterContext(cal.with_settings(self.project))

    def model(self):
        cal.put(self.project / cal.fc.SETTINGS_FILE, cal.settings_doc(**{'alpha-pd': 'off'}))
        return home.load(**exported(self, self.project, RUN, NOW))

    def test_week_window_basis_links_duplicates_and_empty(self):
        rows = [cal.row("alpha-pd", "R-" + str(day), cal.clock(due=(NOW + timedelta(days=day)).date().isoformat(),
                    base_due=(NOW + timedelta(days=day)).date().isoformat(), extended_due=None)) for day in (-1, 0, 3, 7, 9)]
        cal.build(self.project, rows + [rows[2]])
        model = self.model()
        week = model["calendar"]["rows"]
        self.assertEqual([e["request"] for e in week], ["R-0", "R-3", "R-7"])
        page = home.render_home(model, "")
        section = page.split('<section id="week">')[1].split('</section>')[0]
        self.assertIn('3 due in the next 7 days', page)
        self.assertIn('Sun, Nov 8 · ALPHA-PD · Answer due · request %d · not yet checked against the law'
                      % home.console_calendar._request_numbers(model)[('alpha-pd', 'R-3')], section)
        self.assertEqual(section.count('/calendar?month=2026-11'), 3)
        for day in ('Wed, Nov 4', 'Sat, Nov 14'):  # the day before today and the day after the window
            self.assertNotIn(day, section)
        self.assertEqual(banned_words(section), [])  # no request codes, date labels or law-package names
        # AGE-3184: Home says its legal note once, under Agencies past due, even when only due dates are shown.
        self.assertNotIn('legal finding', section)
        self.assertEqual(page.count('legal finding'), 1)
        overview = page.split('<section id="home-overview">')[1].split('</section>')[0]
        self.assertIn('<p class="muted legal-note">%s</p>' % home.LEGAL_NOTE, overview)
        cal.build(self.project, [])
        page = home.render_home(self.model(), "")
        self.assertIn('Nothing due in the next 7 days.', page)
        self.assertNotIn('legal finding', page)  # nothing dated on the page, so no note

    def test_week_warns_when_open_request_has_no_parseable_due_date(self):
        for due, closed, state, expected in (
                ('not-a-date', False, 'running', 1),
                ('', False, 'running', 1),
                ('2026-12-01', False, 'running', 0),
                ('not-a-date', True, 'running', 0),
                ('not-a-date', False, 'determined', 0)):
            with self.subTest(due=due, closed=closed, state=state):
                cal.build(self.project, [cal.row('alpha-pd', 'R-invalid',
                    cal.clock(due=due, base_due=None, extended_due=None, state=state),
                    status='closed' if closed else 'open')])
                model = self.model()
                self.assertEqual(model['calendar']['no_clock'], expected)
                page = home.render_home(model, '')
                # AGE-3184 census 12-16: "no usable due date" in plain words, said once (top of Home, not again in
                # Next 7 days).
                self.assertEqual(page.count('We cannot work out when 1 open request is due'), int(bool(expected)))
                self.assertNotIn('usable', page)
                self.assertEqual('Nothing due in the next 7 days.' in page, not expected)
                self.assertEqual('Nothing dated in the next 7 days.</p>' in page, bool(expected))
        from campaign_tool.records import console_calendar
        self.assertEqual(console_calendar.no_due_words(2), 'We cannot work out when 2 open requests are due')

    def test_week_cap_and_order(self):
        cal.build(self.project, [cal.row('alpha-pd', 'R-%02d' % n, cal.clock(due='2026-11-08',
            base_due='2026-11-08', extended_due=None)) for n in range(25)], links=[cal.link('2026-11-08')])
        model = self.model()
        week = model['calendar']['rows']
        self.assertEqual(len(week), 26)
        self.assertEqual([(e['date'], e['kind']) for e in week], sorted((e['date'], e['kind']) for e in week))
        self.assertEqual(week[0]['kind'], 'link_expiry')
        section = home.render_home(model, '').split('<section id="week">')[1].split('</section>')[0]
        self.assertEqual(section.count('<li>'), 20)
        self.assertNotIn('R-', section)
        self.assertIn('26 due in the next 7 days', home.render_home(model, ''))

    def test_week_failure_is_independent_and_escaped(self):
        (self.project / "run-outputs" / RUN).mkdir(parents=True)  # no export without its run
        for result in (RuntimeError('private detail'), {'state': 'unavailable', 'code': '<bad>'}):
            kwargs = {'side_effect': result} if isinstance(result, Exception) else {'return_value': result}
            with mock.patch.object(home.console_calendar, 'load', **kwargs):
                page = home.render_home(self.model(), '')
            code = 'calendar_unreadable' if isinstance(result, Exception) else '&lt;bad&gt;'
            self.assertIn(unavailable_note('Calendar', code.replace('&lt;', '<').replace('&gt;', '>')).replace('<', '&lt;').replace('>', '&gt;'), page)
            self.assertIn('Needs you', page)
            self.assertIn('More detail', page)
            self.assertNotIn('private detail', page)
            self.assertNotIn('Nothing due in the next 7 days.', page)
            self.assertIn('cannot tell what is due in the next 7 days', page)
        with mock.patch.object(home.console_calendar, 'entries', side_effect=ValueError('bad')):
            self.assertEqual(self.model()['calendar']['state'], 'unavailable')

    def test_week_meetings_cancelled_stale_and_month_boundary(self):
        cal.build(self.project, [])
        meetings = self.project / 'campaign'
        day = '2026-12-01'
        meeting = {'id': 'm1', 'body': '<Council>', 'agenda_item': '<ALPR>', 'starts_at': day,
                   'status': 'cancelled', 'stale': True}
        cal.put(meetings / 'kit/meetings.json', {'schema_version': 1, 'meetings': [meeting, meeting]})
        model = home.load(**exported(self, self.project, RUN, datetime(2026, 11, 28, tzinfo=timezone.utc)), meetings_dir=meetings)
        self.assertEqual(len(model['calendar']['rows']), 1)
        page = home.render_home(model, '')
        self.assertIn('/calendar?month=2026-12', page)
        self.assertIn('Tue, Dec 1 · &lt;Council&gt; · Meeting. The meeting list may be out of date. Cancelled. '
                      'Time not known. Check the official agenda.', page)
        cal.build(self.project, [cal.row('alpha-pd', 'R-stale')])
        path = self.project / 'run-outputs' / RUN / 'outcomes/timeline.json'
        doc = json.loads(path.read_text())
        doc['run_id'] = 'stale'
        cal.put(path, doc)
        self.assertEqual(self.model()['calendar']['rows'], [])


class Waiting(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        build(self.project)
        put_received(self.project)
        self.path = self.project / 'run-outputs' / RUN / 'outcomes/timeline.json'
        self.doc = json.loads(self.path.read_text())
        self.template = self.doc['requests'][1]

    def request(self, ident, due='2026-11-09', owner='agency', overdue=None, **extra):
        return self.template | {'request_id': ident, 'ledger_request_id': 'L-' + ident,
            'clocks': {'due': due, 'basis': 'submission_proxy'},
            'next_action': {'owner': owner, 'action': 'wait'}, 'closed': False,
            'events': [{'type': 'sent', 'date': '2026-10-01', 'source': {'kind': 'outbox_receipt'}}],
            'overdue_marks': [] if overdue is None else [{'kind': 'statutory_date_passed',
                'label': 'past due', 'date': overdue, 'basis': 'recorded_receipt'}], **extra}

    def page(self, requests):
        put(self.path, self.doc | {'requests': requests})
        model = home.load(**exported(self, self.project, RUN, NOW))
        return model, home.render_home(model, '')

    def test_a_passed_promised_date_is_named_and_the_met_answer_date_left_out(self):
        # AGE-3184 census 12-15: a row read "Past due 29 days, since Nov 17 / Answer was due Aug 10, 2026" when only the
        # date the agency gave had passed, so the answer due date read as a contradiction. Contract: such a row says
        # the past-due day is the date they promised and leaves the passed answer due date out. Nearest allowed: a missed
        # legal deadline keeps its row as before, and a promise row whose answer is due later keeps that date.
        promise = [{'kind': 'promised_date_passed', 'label': 'promised date passed', 'date': '2026-10-27',
                    'basis': 'recorded_receipt'}]
        unsure = promise + [{'kind': 'unknown', 'label': 'x', 'date': None, 'basis': None}]
        model, page = self.page([self.request('promise', due='2026-10-03', overdue_marks=promise),
                                 self.request('late', due='2026-10-20', overdue='2026-10-20'),
                                 self.request('later', due='2026-11-20', overdue_marks=promise),
                                 self.request('unsure', due='2026-10-02', overdue_marks=unsure)])
        section = visible_text(page.split('<section id="waiting">')[1].split('</section>')[0])
        self.assertEqual(section.count('Past due 9 days, since Oct 27, the date they promised'), 2, section)
        self.assertNotIn('Oct 3', section)
        self.assertIn('Answer was due Oct 2, 2026', section)  # a due date marked not known keeps the date we have
        self.assertIn('Past due 16 days, since Oct 20 ', section)
        self.assertNotIn('Oct 20, the date they promised', section)
        self.assertIn('Answer due Nov 20, 2026', section)
        self.assertEqual(banned_words(section), [])

    def test_legal_note_when_the_only_dates_are_later_than_this_week(self):
        """#2454 review: one request due in 30 days, nothing past due and nothing in the next 7 days. Waiting on agencies
        and Latest from each agency still show a date, so Home says its legal note once. With no due date at all, none."""
        model, _ = self.page([self.request('later', due='2026-12-05')])
        model['calendar'] = dict(model['calendar'], rows=[])  # the fixture's download-link day is in this week
        page = home.render_home(model, '')
        self.assertNotIn('class="overdue"', page)
        self.assertIn('Answer due in 30 days', page.split('<section id="waiting">')[1].split('</section>')[0])
        self.assertEqual(page.count(home.LEGAL_NOTE), 1)
        self.assertEqual(page.count('legal finding'), 1)
        model, _ = self.page([self.request('undated', due=None)])
        model['calendar'] = dict(model['calendar'], rows=[])
        page = home.render_home(model, '')
        self.assertIn('Answer due date not known', page)
        self.assertNotIn('legal finding', page)

    def test_order_dates_basis_counts_and_exclusions(self):
        requests = [self.request('unknown', due=None), self.request('future'),
            self.request('recent', overdue='2026-11-03'),
            self.request('oldest', owner='coordinator', overdue='2026-10-20'),
            self.request('ours', owner='G'), self.request('closed', closed=True, overdue='2026-10-01'),
            self.request('sooner', due='2026-11-06')]
        model, page = self.page(requests)
        self.assertEqual([r['request_id'] for r in model['waiting']['rows']],
                         ['oldest', 'recent', 'sooner', 'future', 'unknown'])
        section = page.split('<section id="waiting">')[1].split('</section>')[0]
        for text in ('<span class="overdue">Past due 16 days, since Oct 20</span>', 'Past due 2 days, since Nov 3',
                     'Sent Oct 1, 2026', 'Answer due Nov 9, 2026<', 'Answer due in 4 days',
                     'Answer due date not known', 'href="/agency?agency=alpha-pd"',
                     '<p>Every due date above is an estimate.</p>'):  # every date here is an estimate: said once
            self.assertIn(text, section)
        self.assertNotIn('(an estimate)', section)
        self.assertNotIn('legal finding', section)  # said once for Home, under Agencies past due
        self.assertEqual(page.count(home.LEGAL_NOTE), 1)
        self.assertIn(home.PAST_DUE_NOTE, home.render_waiting(model['waiting'], NOW.date()))  # another caller keeps it
        # Nearest case: the waiting list cannot be read and nothing is due this week, but Where each agency stands
        # still shows past-due agencies, so Home still says the note once.
        model['waiting'] = {'state': 'unavailable', 'code': 'received_unreadable', 'rows': []}
        model['calendar'] = dict(model['calendar'], rows=[])
        unread = home.render_home(model, '')
        self.assertIn('class="overdue">Past due</strong>', unread.split('<section id="standing">')[1])
        self.assertEqual(unread.count(home.LEGAL_NOTE), 1)
        self.assertEqual(unread.count('legal finding'), 1)
        self.assertEqual(section.count('<li>'), 5)  # G's own request and the closed one are not waiting on an agency
        self.assertEqual(banned_words(section), [])
        self.assertIn('· 5 waiting on agencies (2 past due)', page)

    def test_cap_duplicate_and_empty(self):
        requests = [self.request('R-%02d' % n) for n in range(45)]
        model, page = self.page(requests + [requests[0]])
        self.assertEqual(len(model['waiting']['rows']), 45)
        section = page.split('<section id="waiting">')[1].split('</section>')[0]
        self.assertEqual(section.count('<li>'), 40)
        self.assertIn('href="/board?filter=waiting">5 more on the Agencies page</a>', section)
        self.assertIn('45 waiting on agencies, none past due', page)
        self.assertIn('No requests waiting on agencies.', self.page([])[1])

    def test_first_line_says_counts_in_words(self):
        # AGE-3184 live census 12-15: Home's first line read "2 need your decision · 0 due in the next 7 days · 7
        # waiting on agencies (7 past due)", and with nothing loaded "unknown need your decision". Fails if a zero,
        # "unknown" or a past-due count equal to the whole list comes back. Nearest allowed: a mixed list keeps
        # "(N past due)"; a count that could not be read never becomes a number or "nothing".
        def first_line(page):
            return page.split('<h1>Home</h1>', 1)[1].split('<p role="status">', 1)[1].split('</p>', 1)[0]
        cases = (
            ([self.request('a', overdue='2026-10-20'), self.request('b', overdue='2026-11-03')],
             ' · 2 waiting on agencies, all past due'),
            ([self.request('a', overdue='2026-10-20')], ' · 1 waiting on agencies, past due'),
            ([self.request('a', overdue='2026-10-20'), self.request('b')], ' · 2 waiting on agencies (1 past due)'),
            ([self.request('a'), self.request('b')], ' · 2 waiting on agencies, none past due'),
            ([], ' · nothing waiting on agencies'))
        for requests, ending in cases:
            line = first_line(self.page(requests)[1])
            self.assertTrue(line.endswith(ending), (line, ending))
            self.assertNotRegex(line, r'\b0 |unknown')
        model = self.page([self.request('a')])[0]
        model['calendar'] = dict(model['calendar'], rows=[], no_clock=0, missing=[])
        line = first_line(home.render_home(model, ''))
        self.assertIn(' · nothing due in the next 7 days · ', line)
        self.assertNotRegex(line, r'\b0 ')
        self.assertEqual(home._status_line('0', '0', 0, 0),
                         'Nothing needs your decision · nothing due in the next 7 days · nothing waiting on agencies')
        self.assertEqual(home._status_line('unknown', 'unknown', None, 0),
                         'We cannot tell what needs your decision · cannot tell what is due in the next 7 days · '
                         'cannot tell what is waiting on agencies')
        self.assertEqual(home._status_line('1', '3', 1, 4),
                         '1 needs your decision · 3 due in the next 7 days · 4 waiting on agencies (1 past due)')

    def test_failure_stale_and_unusable_dates(self):
        base = home.co.load(**exported(self, self.project, RUN, NOW))
        for failure in (OSError('private detail'), ValueError('private detail')):
            with mock.patch.object(home.co, 'load', return_value=dict(base)), mock.patch.object(home.cb, 'load', side_effect=failure):
                page = home.render_home(home.load(**exported(self, self.project, RUN, NOW)), '')
            self.assertIn('Waiting on agencies: unavailable. The list of agencies could not be read.', page)
            self.assertIn('cannot tell what is waiting on agencies', page)
            self.assertNotIn('private detail', page)
        for mutate, code in (({'run_id': 'stale'}, 'run_mismatch'), ({'requests': None}, 'shape_invalid')):
            put(self.path, self.doc | mutate)
            page = home.render_home(home.load(**exported(self, self.project, RUN, NOW)), '')
            self.assertIn(unavailable_note('Waiting on agencies', code), page)
            self.assertNotIn('0 waiting on agencies', page)
        row = self.request('<request>', due='bad', agency='<Agency>', agency_key='alpha/<pd>',
            events=[{'type': 'sent', 'date': '2026-09-01', 'superseded': True},
                    {'type': 'draft', 'date': '2026-10-02', 'draft_status': 'cancelled'},
                    {'type': 'draft', 'date': '2026-10-03', 'draft_status': 'expired'}])
        model, page = self.page([row])
        section = page.split('<section id="waiting">')[1].split('</section>')[0]
        self.assertIsNone(model['waiting']['rows'][0]['asked'])
        for text in ('Answer due date not known', '&lt;Agency&gt;', '/agency?agency=alpha%2F%3Cpd%3E'):
            self.assertIn(text, section)
        self.assertNotIn('Sent date not known', section)  # AGE-3184: an unknown send day is left out
        self.assertNotIn('<Agency>', section)
        self.assertNotIn('request&gt;', section)  # the reference itself is never shown
        self.assertNotIn('2026-09-01', section)




    def test_timeline_latest_three_grouping_labels_and_escaping(self):
        events = [{'type': 'production', 'date': '2026-10-%02d' % n} for n in range(1, 6)]
        events += [{'type': 'denial', 'date': '2026-11-04', 'superseded': True}]
        events += [{'type': 'draft', 'date': '2026-11-03', 'draft_status': s} for s in ('cancelled', 'expired')]
        alpha = self.request('a', events=events)
        beta = self.request('b', agency_key='beta-pd', agency='<Beta>',
                            events=[{'type': 'acknowledged', 'date': '2026-11-01'}])
        empty = self.request('c', agency_key='empty/pd', agency='Empty', events=[], due=None)
        model, page = self.page([alpha, beta, empty, alpha])
        rows = home.timeline_rows(model, NOW.date())
        self.assertEqual([r['key'] for r in rows], ['beta-pd', 'alpha-pd', 'empty/pd'])
        self.assertEqual([e['date'] for e in rows[1]['events']], ['2026-10-05', '2026-10-04', '2026-10-03'])
        section = page.split('<section id="timeline">')[1].split('</section>')[0]
        for text in ('<strong>&lt;Beta&gt;</strong>', 'Nov 1: They confirmed they got it', 'Nothing recorded yet',
                     'Next: Nov 9, Answer due (not yet checked against the law)',
                     'Oct 5: Records arrived; Oct 4: Records arrived; Oct 3: Records arrived', '/agency?agency=empty%2Fpd'):
            self.assertIn(text, section)
        # each office's name is the link to its page; "Full timeline" is not said on every line (AGE-3184 census 12-16)
        self.assertEqual(re.findall(r'<p class="named"><a href="(/agency\?agency=[^"]*)"><strong>([^<]*)</strong></a>\. ', section),
                         [('/agency?agency=beta-pd', '&lt;Beta&gt;'), ('/agency?agency=alpha-pd', 'ALPHA-PD'),
                          ('/agency?agency=empty%2Fpd', 'Empty')])
        self.assertNotIn('Full timeline', section)
        # a row with no next date says nothing about it (AGE-3184), where it used to say "Next: not known"
        self.assertIn('<a href="/agency?agency=empty%2Fpd"><strong>Empty</strong></a>. Nothing recorded yet.</p>', section)
        for text in ('They refused', 'Draft', 'Oct 2', '<Beta>', 'not known'):
            self.assertNotIn(text, section)
        self.assertEqual(banned_words(section), [])
        model['deadlines'] = {('alpha-pd', 'a'): {'determination_due': {
            'date': '2026-11-09', 'label': 'COMPUTED', 'package': 'us-ca sha256:' + 'a' * 64}}}
        self.assertIn('Answer due (worked out from the law)', home.render_progress(model, NOW.date()))
        alpha['events'] += [{'type': 'promised date', 'date': '2026-10-05', 'new_dates': ['2026-11-07']}]
        model, _ = self.page([alpha])
        self.assertIn('Next: Nov 7, Date they gave us', home.render_progress(model, NOW.date()))
        alpha['closed'] = True
        model, _ = self.page([alpha])
        self.assertNotIn('Next:', home.render_progress(model, NOW.date()))
        alpha['closed'] = False
        alpha['events'] = [e for e in alpha['events'] if e['type'] != 'promised date']
        alpha['clocks'] = {'due': '2026-11-09', 'basis': 'submission_proxy', 'state': 'determined'}
        model, _ = self.page([alpha])
        self.assertNotIn('Next:', home.render_progress(model, NOW.date()))

    def test_timeline_and_action_caps(self):
        requests = [self.request('r-%02d' % n, agency_key='agency-%02d' % n,
                    agency='Agency %02d' % n, next_action={'owner': 'coordinator', 'action': 'Review reply'})
                    for n in range(35)]
        model, page = self.page(requests)
        self.assertEqual(len(re.findall(r'<p class="named"><a href="/agency\?agency=[^"]*"><strong>',
                                        page.split('<section id="timeline">')[1].split('</section>')[0])), 30)
        self.assertEqual(page.split('<section id="next">')[1].split('</section>')[0].count('<p>'), 10)
        model['queue']['rows'] = [{'id': 'synthetic', 'revision': 1, 'kind': 'next-site-update', 'status': 'pending'}]
        section = home.render_progress(model, NOW.date()).split('<section id="next">')[1]
        self.assertEqual(section.count('<p>'), 10)
        self.assertEqual(section.count("The team records the agency&#x27;s reply."), 9)
        self.assertNotIn('Review reply', section)  # the timeline's own wording stays off Home
        self.assertIn('1 suggested draft waiting', section)

    def test_next_owners_drafts_dedup_status_and_empty(self):
        rows = [self.request('ours', next_action={'owner': 'G', 'action': '<Review reply>'}),
                self.request('theirs', agency_key='beta-pd', agency='Beta', next_action={'owner': 'agency', 'action': 'Respond'}),
                self.request('coordinator', agency_key='gamma-pd', agency='Gamma',
                             next_action={'owner': 'coordinator', 'action': 'Review records'})]
        model, _ = self.page(rows)
        template = {'id': 'synthetic', 'revision': 2, 'kind': 'next-followup-probe', 'status': 'pending'}
        model['queue']['rows'] = [template, template] + [template | {'id': s, 'status': s}
            for s in ('cancelled', 'expired', 'rejected', 'superseded', 'approved')]
        section = home.render_progress(model, NOW.date()).split('<section id="next">')[1]
        for text in ('ALPHA-PD: Open the agency to see the next step.', 'Gamma: The team records the agency&#x27;s reply.',
                     '/next-steps', '1 suggested draft waiting'):
            self.assertIn(text, section)
        for text in ('Respond', '<Review reply>', 'Review reply', 'Review records', 'No next steps recorded.'):
            self.assertNotIn(text, section)
        model, page = self.page([])
        self.assertIn('No next steps recorded.', page)
        self.assertIn('No agency events recorded.', page)

    # AGE-3184 live census 12-15 01:50 (GET only): Home's More detail printed "Dec 8: Something arrived from them" three
    # times in a row for one office, "Next: not known." on 13 of 14 lines, the timeline's own next-action wording
    # ("resolve missing or conflicting scope, identity or dates") and a draft-kind code ("send the approved
    # correspondence-draft draft yourself"). Fails if any of those comes back.
    def test_latest_repeats_are_said_once_with_a_count(self):
        same = [{'type': 'received', 'date': '2026-11-03'} | {'n': n} for n in range(3)]
        alpha = self.request('a', events=same + [{'type': 'acknowledged', 'date': '2026-10-01'}], due=None)
        model, _ = self.page([alpha])
        line = home.render_progress(model, NOW.date()).split('<section id="next">')[0]
        self.assertIn('Nov 3: Something arrived from them, 3 times; Oct 1: They confirmed they got it.', line)
        self.assertEqual(line.count('Something arrived from them'), 1)
        self.assertNotIn('Next:', line)
        self.assertEqual(banned_words(line), [])

    def test_latest_events_whose_date_cannot_be_read_never_join(self):
        # RETURN #2466 (sibling of the Agency page): "bad-one" and "bad-two" both read "Date not known" and joined.
        for dates in (('bad-one', 'bad-two'), ('bad-one', 'bad-one'), (None, None), ('2026-13-40', None)):
            with self.subTest(dates=dates):
                events = [{'type': 'received', 'date': d} for d in dates]
                line = home._latest_words(events, NOW.date())
                self.assertNotIn('times', line)
                self.assertEqual(line.count('Date not known: Something arrived from them'), 2)
        same = [{'type': 'received', 'date': '2026-11-03'}] * 2
        self.assertIn('Nov 3: Something arrived from them, 2 times', home._latest_words(same, NOW.date()))
        # Through Home's own render, with a real day next to an unreadable one, in both orders: never joined.
        good, bad = {'type': 'received', 'date': '2026-11-03'}, {'type': 'received', 'date': 'bad-one'}
        for events in ([good, bad, dict(bad, date='bad-two')], [bad, dict(bad, date='bad-two'), good]):
            with self.subTest(events=[e['date'] for e in events]):
                model, _ = self.page([self.request('a', events=events, due=None)])
                line = home.render_progress(model, NOW.date()).split('<section id="next">')[0]
                self.assertNotIn('times', line)
                self.assertEqual(line.count('Date not known: Something arrived from them'), 2)
                self.assertEqual(line.count('Nov 3: Something arrived from them'), 1)

    def test_next_steps_use_the_agencies_page_words_never_codes(self):
        rows = [self.request('a', next_action={'owner': 'G', 'action': 'send the approved correspondence-draft draft '
                                                                         'yourself (sending stays with you)'}),
                self.request('b', agency_key='beta-pd', agency='Beta', next_action={
                    'owner': 'coordinator', 'action': 'resolve missing or conflicting scope, identity or dates'}),
                self.request('c', agency_key='gamma-pd', agency='Gamma', next_action={
                    'owner': 'G', 'action': 'approve, edit or reject the pending correspondence-draft draft'})]
        model, _ = self.page(rows)
        section = home.render_progress(model, NOW.date()).split('<section id="next">')[1]
        for text in ('ALPHA-PD: Send the approved letter from your own email.',
                     'Beta: The team checks the request, agency and dates.', 'Gamma: Review the draft: Letter.'):
            self.assertIn(text, section)
        self.assertNotIn('correspondence', section)
        self.assertNotIn('resolve missing', section)
        self.assertEqual(banned_words(section), [])

    def test_a_draft_kind_is_never_shown_as_its_code(self):
        self.assertEqual(home._kind_words('correspondence-draft'), 'Letter')
        self.assertEqual(home._kind_words('first-request'), 'First request')
        self.assertEqual(home._kind_words('brand-new-kind'), home.console_layout.words('brand-new-kind'))
        self.assertNotIn('-', home._kind_words('brand-new-kind'))
        self.assertEqual(home._kind_words(None), 'Draft')

    def test_progress_unavailable_stale_and_independent_sources(self):
        for patch, code in (({'run_id': 'stale'}, 'run_mismatch'), ({'requests': None}, 'shape_invalid')):
            put(self.path, self.doc | patch)
            page = home.render_home(home.load(**exported(self, self.project, RUN, NOW)), '')
            section = page.split('<section id="timeline">')[1].split('</section>')[0]
            self.assertEqual(section.count('<p'), 1)
            self.assertIn(unavailable_note('Timeline', code), section)
            self.assertIn('Needs you', page)
            self.assertIn('Next steps: not known until the list of requests loads.', page)
            self.assertNotIn('No next steps recorded.', page)
        model, _ = self.page([self.request('r')])
        model['queue'] = {'state': 'unavailable', 'code': '<bad>'}
        page = home.render_progress(model, NOW.date())
        self.assertIn('<p class="named"><a href="/agency?agency=', page)  # the timeline still shows, its office names linked
        self.assertIn('Suggested drafts: unavailable. It could not be read. Ask the team to check it.', page)
        self.assertNotIn('&lt;bad&gt;', page)  # an unknown code is never shown in the words
        self.assertNotIn('No next steps recorded.', page)


class Routes(panel.ServerCase):
    def test_home_and_reject_return(self):
        get = lambda path: self.http.send("GET", path, headers={"Content-Length": None, "Content-Type": None})
        status, _, page = get("/")
        self.assertEqual(status, 200)
        self.assertIn("Needs you", page)
        section = SECTION.search(page)[0]
        self.assertEqual(re.findall(r'<a href="([^"]*)">', section), ["/runs", "/drafts?state=pending"])
        self.assertEqual(re.findall(r"</a>: ([^<]*)</li>", section), ["unknown", "1"])
        link = "/approve?id=" + self.draft_row["id"]
        self.assertRegex(page, r'<a class="decision-action" href="' + re.escape(link)
                         + r'" aria-describedby="decision-context-\d+">Review and approve</a>')
        self.assertEqual(get(link)[0], 200)
        status, headers, _ = self.http.post("/approvals/reject", {"csrf_token": self.tok, "id": self.draft_row["id"], "reason": "not needed"})
        self.assertEqual((status, headers["location"]), (303, "/"))
        self.assertEqual(self.server.saved(), [("reject", self.draft_row["id"], 0, "operator-1", "not needed")])
        self.assertEqual(self.server.apply(), ["APPLIED"])
        self.assertIn("Nothing needs your decision", get("/")[2])
        self.assertIn('Drafts not decided</a>: 0</li>', get("/")[2])
        self.assertNotIn("Follow-ups 0", get("/")[2])
        (self.project / pp.JOURNAL).write_bytes(b"invalid\n")
        self.assertEqual(get("/")[0], 200)
        self.assertIn("update packets: unavailable", get("/")[2])


class Reminders(unittest.TestCase):
    setUp, request, page = Waiting.setUp, Waiting.request, Waiting.page

    def test_reminder_column_integration_and_plain_why(self):
        from campaign_tool.records import followup_clock as fc
        from tests.records.reviewed_mail import reviewed_mail
        from tests.records.test_followup_clock import row, doc
        reviewed_mail(self, self.project)
        self.enterContext(cal.with_settings(self.project))
        requests = [self.request(s, due="2026-10-01", overdue="2026-10-01")
                    for s in ("drafted", "approved", "rejected", "off", "wait")]
        register = [row("alpha-pd", s, due="2026-10-01") for s in ("drafted", "approved", "rejected")]
        register += [row("off-pd", "off", due="2026-10-01"), row("wait-pd", "wait", due="2026-11-04")]
        requests[3]["agency_key"], requests[4]["agency_key"] = "off-pd", "wait-pd"
        put(self.project / 'run-outputs' / RUN / fc.REGISTER_NAME, doc(register, "2026-11-05"))
        settings = {"schema": fc.SETTINGS_SCHEMA, "default": {"autonomy": "draft"},
                    "agencies": {"off-pd": {"autonomy": "off"}, "wait-pd": {"silence_after_days": 3}}}
        cal.put(self.project / fc.SETTINGS_FILE, settings)
        ids = {}
        for s in ("drafted", "approved", "rejected"):
            q = aq.add_draft(self.project, item_id=fc.item_id("alpha-pd", s, "determination", "2026-10-01"),
                kind=fc.REMINDERS[0], agency_id="alpha-pd", request_id=s, body="Synthetic reminder",
                evidence={"clock_kind": "determination", "clock_date": "2026-10-01"}, source_run_id=RUN)
            ids[s] = q["id"]
            if s == "rejected":
                aq.reject(self.project, q["id"], "G", "not needed")
        model, initial_page = self.page(requests)
        self.assertEqual(model["waiting"]["reminders"]["off_agencies"], ["off-pd"])  # from Settings, for Home's once-line
        self.assertIn('Reminder draft ready - <a href="/review?id=' + ids['drafted'], initial_page)
        model['deadlines'] = {('alpha-pd', 'drafted'): {'determination_due': {
            'date': '2026-10-01', 'label': 'COMPUTED', 'package': 'us-ca sha256:' + 'a' * 64}}}
        page = home.render_home(model, '')
        self.assertIn('No reply since Oct 1, 2026. Due date: worked out from the law.<', page)
        self.assertEqual(page.count('legal finding'), 1)  # AGE-3184: once for Home, not again on the card
        self.assertNotIn('COMPUTED', visible_text(page))  # AGE-3184: the date's label code stays out of G's words
        model['deadlines'] = {}
        # Synthetic projection of an already-approved queue row; no approval operation occurs here.
        queue = [q | {"status": "approved"} if q["id"] == ids["approved"] else q for q in model["queue"]["rows"]]
        model["waiting"]["reminders"]["rows"] = fc.reminder_status(doc(register), fc.load_settings(self.project), queue, as_of="2026-11-05")
        page = home.render_home(model, '')
        section = page.split('<section id="waiting">')[1].split('</section>')[0]
        for text in ('Reminder draft ready - <a href="/review?id=' + ids['drafted'] + '">Review</a>',
                     '<br>Reminder approved.', '<br>Reminder turned down.',
                     '<br>Reminders are off for this agency (see Settings).', '<br>Reminder due Nov 8.'):
            self.assertIn(text, section)
        self.assertEqual(banned_words(section), [])
        self.assertIn('No reply since Oct 1, 2026. Due date: not yet checked against the law.<', page)
        self.assertEqual(page.count('legal finding'), 1)
        self.assertNotIn('UNVERIFIED', visible_text(page))
        template = next(q for q in model["queue"]["rows"] if q["id"] == ids["drafted"])
        for kind in (*fc.REMINDERS, fc.NOTICE):
            model["queue"]["rows"] = [template | {"kind": kind, "evidence": {"clock_kind": "promised", "clock_date": "<date>"}}]
            page = home.render_home(model, '')
            # An unreadable date is shown as given (escaped); a promised date reads as a date on record.
            self.assertIn('No reply since &lt;date&gt;. Due date: a date we have on record.', page)
            self.assertNotIn('DATED', visible_text(page))
        before = sorted((str(p), p.read_bytes()) for p in self.project.rglob('*') if p.is_file())
        home.load(**exported(self, self.project, RUN, NOW))
        self.assertEqual(sorted((str(p), p.read_bytes()) for p in self.project.rglob('*') if p.is_file()), before)
        with mock.patch.object(fc, 'reminder_status', side_effect=ValueError('private detail')):
            page = home.render_home(home.load(**exported(self, self.project, RUN, NOW)), '')
        self.assertIn('Reminder status not known for these agencies.', page)  # said once for every row (AGE-3184)
        self.assertEqual(page.count('Reminder status not known'), 1)
        self.assertNotIn('private detail', page)

    def test_reminder_column_distinguishes_confirmed_and_unknown_reply_status(self):
        from campaign_tool.records import followup_clock as fc
        from tests.records.test_followup_clock import row, doc
        self.enterContext(cal.with_settings(self.project))
        requests = [self.request(s, due="2026-10-01", overdue="2026-10-01") for s in ("held", "unsure", "plain")]
        register = [row("alpha-pd", s, due="2026-10-01") for s in ("held", "unsure", "plain")]
        register[0]["answer_arrived"] = {"state": "arrived_unrecorded", "first_arrival": "2026-10-05T10:00:00Z", "occurrence_ids": ["o"]}
        register[1]["answer_arrived"] = {"state": "unknown", "first_arrival": None, "occurrence_ids": []}
        register[1]["issues"] = ["arrival_unresolved"]
        put(self.project / 'run-outputs' / RUN / fc.REGISTER_NAME, doc(register, "2026-11-05"))
        cal.put(self.project / fc.SETTINGS_FILE, {"schema": fc.SETTINGS_SCHEMA, "default": {"autonomy": "draft"}})
        model, page = self.page(requests)
        section = page.split('<section id="waiting">')[1].split('</section>')[0]
        self.assertEqual(section.count('A reply arrived. Record it first.'), 1)
        self.assertEqual(section.count('Not clear whether they replied. Check the email first.'), 1)
        self.assertNotIn('needs a check before a reminder', section)
        self.assertEqual(section.count('/review?id='), 0)


class PlainWordsOnHome(unittest.TestCase):
    """AGE-3184 copy check for Home, More detail included: the served page over the shared synthetic board fixture has
    no internal term, code, request reference or run id outside the collapsed technical boxes."""

    def test_home_uses_plain_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            build(project)
            (status, page), = served(project, ["/"]).values()
        self.assertEqual(status, 200)
        self.assertIn('<details id="more">', page)  # the detail sections are part of what is checked
        for section in ('id="week"', 'id="waiting"', 'id="timeline"', 'id="system"'):
            self.assertIn(section, page)
        self.assertEqual(banned_words(page), [])

    def test_every_reminder_status_reads_in_plain_words(self):
        from campaign_tool.records import followup_clock as fc
        reasons = ["No reminder draft queued", "Request closed", "Reminders are off for this agency (see Settings)",
                   "Reminder due 2026-11-08", "Request needs checking before a reminder can be drafted", "Draft ready",
                   "Approved", "Rejected", fc.RECORD_FIRST, fc.CHECK_REPLY_STATUS, fc.TIE_PENDING,
                   fc.TIE_EVIDENCE_UNAVAILABLE, fc.TRACKER_ALIAS]
        row = {"agency_key": "alpha-pd", "agency": "ALPHA-PD", "request_id": "R-1", "overdue": False, "days": None,
               "since": None, "asked": None, "due_day": None, "basis": None}
        reminders = {"state": "ok", "rows": [{"agency_key": "alpha-pd", "request_id": "R-1", "state": None, "reason": r}
                                             for r in reasons]}
        section = home.render_waiting({"state": "ok", "rows": [row], "reminders": reminders}, NOW.date())
        self.assertEqual(section.count("<br>"), len(reasons))  # no dates known, so no dates line; one per status
        self.assertIn("<br>No reminder drafted yet.", section)
        self.assertIn("<br>Reminder due Nov 8.", section)
        self.assertEqual(banned_words(section), [])
        self.assertNotIn("request 1", section)  # without the agency page's numbering no number is guessed

    def test_waiting_rows_say_each_thing_once(self):
        # AGE-3184 live 12-15: "Past due 127 days, since Aug 10 / Sent date not known · Answer was due Aug 10, 2026
        # (an estimate) / Reminders are off for this agency (see Settings)." on all 7 rows. Fails if the unknown send
        # day, the repeated due day or the per-row reminder line comes back. Nearest allowed: a different due day,
        # a known send day, and a mix of reminder lines keep their words on each row.
        from datetime import date
        off = "Reminders are off for this agency (see Settings)"

        def row(n, since, due, basis="submission_proxy", asked=None):
            return {"agency_key": "a%d" % n, "agency": "Agency %d" % n, "request_id": "R-%d" % n, "overdue": True,
                    "days": (NOW.date() - since).days, "since": since, "asked": asked, "due_day": due, "basis": basis}

        aug, nov = date(2026, 8, 10), date(2026, 10, 17)
        rows = [row(1, aug, aug), row(2, aug, aug, basis="recorded_receipt"), row(3, nov, aug, asked=date(2026, 7, 1))]

        def waiting(reasons):
            reminders = {"state": "ok", "rows": [{"agency_key": r["agency_key"], "request_id": r["request_id"],
                                                  "state": None, "reason": why} for r, why in zip(rows, reasons)]}
            return visible_text(home.render_waiting({"state": "ok", "rows": rows, "reminders": reminders}, NOW.date()))

        text = waiting([off] * 3)
        self.assertNotIn("Sent date not known", text)
        self.assertEqual(text.count("Aug 10"), 3)  # rows 1-2 once each (past-due line); row 3 since Oct 17, due Aug 10
        self.assertIn("Agency 1 · Past due 87 days, since Aug 10 Due date: an estimate", text)
        self.assertIn("Agency 2 · Past due 87 days, since Aug 10 Agency 3", text)  # a dated due day adds nothing
        self.assertIn("Sent Jul 1, 2026 · Answer was due Aug 10, 2026 (an estimate)", text)
        self.assertNotIn("for this agency", text)
        self.assertEqual(text.count("Reminders are off for all of these agencies (see Settings)."), 1)
        # Review RETURN 8bb834cc: a past-due day from an earlier year keeps its year once the repeated due day goes.
        old = date(2025, 8, 10)
        last_year = visible_text(home.render_waiting({"state": "ok", "rows": [row(4, old, old)],
                                                      "reminders": {"state": "ok", "rows": []}}, NOW.date()))
        self.assertIn("since Aug 10, 2025 Due date: an estimate", last_year)
        self.assertEqual(last_year.count("Aug 10"), 1)
        mixed = waiting([off, off, "Reminder due 2026-11-08"])
        self.assertEqual(mixed.count("Reminders are off for this agency (see Settings)."), 2)
        self.assertIn("Reminder due Nov 8.", mixed)
        self.assertNotIn("all of these", mixed)
        unknown = visible_text(home.render_waiting({"state": "ok", "rows": rows, "reminders": {"state": "unavailable"}},
                                                   NOW.date()))
        self.assertEqual(unknown.count("Reminder status not known"), 1)
        self.assertIn("Reminder status not known for these agencies.", unknown)
        one = home.render_waiting({"state": "ok", "rows": rows[:1], "reminders": {"state": "unavailable"}}, NOW.date())
        self.assertIn("<br>Reminder status not known.</li>", one)  # one row keeps its own line
        self.assertEqual(banned_words(text), [])

    def test_reminders_off_said_once_when_a_row_has_no_reminder_line(self):
        # AGE-3184 census 12-15: "Reminders are off for this agency (see Settings)." under 6 of 7 rows; the 7th (a
        # promised date) had no reminder line. Fails if the line stays on each row when Settings has reminders off
        # for the 7th agency too. Nearest allowed: that agency on, or an older model with no Settings list, keeps
        # the line on each row, and a row with another line keeps it.
        from datetime import date
        off = "Reminders are off for this agency (see Settings)"
        aug = date(2026, 8, 10)
        rows = [{"agency_key": "a%d" % n, "agency": "Agency %d" % n, "request_id": "R-%d" % n, "overdue": True,
                 "days": (NOW.date() - aug).days, "since": aug, "asked": None, "due_day": aug, "basis": "submission_proxy"}
                for n in (1, 2, 3)]

        def waiting(reasons, **extra):
            reminders = {"state": "ok", "rows": [{"agency_key": r["agency_key"], "request_id": r["request_id"],
                                                  "state": None, "reason": why}
                                                 for r, why in zip(rows, reasons) if why], **extra}
            return visible_text(home.render_waiting({"state": "ok", "rows": rows, "reminders": reminders}, NOW.date()))

        text = waiting([off, off, None], off_agencies=["a1", "a2", "a3"])
        self.assertNotIn("for this agency", text)
        self.assertEqual(text.count("Reminders are off for all of these agencies (see Settings)."), 1)
        self.assertEqual(banned_words(text), [])
        first = waiting([None, off, off], off_agencies=["a1", "a2", "a3"])  # the row with no line first: same
        self.assertNotIn("for this agency", first)
        self.assertEqual(first.count("Reminders are off for all of these agencies (see Settings)."), 1)
        self.assertEqual(waiting([None, off, off], off_agencies=["a2", "a3"]).count("for this agency"), 2)
        for case in (waiting([off, off, None], off_agencies=["a1", "a2"]), waiting([off, off, None])):
            self.assertEqual(case.count("Reminders are off for this agency (see Settings)."), 2)
            self.assertNotIn("all of these", case)
        mixed = waiting([off, "Reminder due 2026-11-08", None], off_agencies=["a1", "a2", "a3"])
        self.assertEqual(mixed.count("Reminders are off for this agency (see Settings)."), 1)
        self.assertNotIn("all of these", mixed)
        lone = waiting([off, None, None], off_agencies=["a1", "a2", "a3"])
        self.assertEqual(lone.count("Reminders are off for this agency (see Settings)."), 1)  # one line stays put

    def test_waiting_list_says_once_how_every_due_date_was_set(self):
        # AGE-3184 live census 12-15: "Due date: an estimate" under 6 of 7 rows and "(an estimate)" on the 7th. When
        # every due date shown was set the same known way it is said once under the list. Nearest allowed: a mix
        # (an estimate and a date on record, or a way not known) and a single row keep it on each row.
        from datetime import date

        def row(n, since, due, basis="submission_proxy"):
            return {"agency_key": "a%d" % n, "agency": "Agency %d" % n, "request_id": "R-%d" % n,
                    "overdue": since is not None, "days": (NOW.date() - since).days if since else None,
                    "since": since, "asked": None, "due_day": due, "basis": basis}

        def waiting(rows):
            return visible_text(home.render_waiting({"state": "ok", "rows": rows,
                                                     "reminders": {"state": "ok", "rows": []}}, NOW.date()))

        aug, nov = date(2026, 8, 10), date(2026, 10, 17)
        same = [row(1, aug, aug), row(2, aug, aug), row(3, nov, aug), row(4, None, None)]
        for order in (same, same[::-1]):
            with self.subTest(first=order[0]["agency"]):
                text = waiting(order)
                self.assertEqual(text.count("estimate"), 1)
                self.assertIn("Every due date above is an estimate.", text)
                self.assertNotIn("Due date:", text)
                self.assertIn("since Oct 17 Answer was due Aug 10, 2026 Agency", text.replace("Agency 4", "Agency"))
                self.assertIn("Answer due date not known", text)  # a row with no due date is unchanged
                self.assertEqual(banned_words(text), [])
        for basis in ("recorded_receipt", "unknown_basis"):
            for flip in (False, True):
                with self.subTest(mixed=basis, flip=flip):
                    pair = [row(1, aug, aug), row(2, aug, aug, basis=basis)]
                    text = waiting(pair[::-1] if flip else pair)
                    self.assertNotIn("Every due date", text)
                    self.assertEqual(text.count("Due date: an estimate"), 1)
        alone = waiting([row(1, aug, aug)])
        self.assertIn("Due date: an estimate", alone)
        self.assertNotIn("Every due date", alone)
        law = waiting([row(1, aug, aug, basis="unknown_basis"), row(2, aug, aug, basis="unknown_basis")])
        self.assertEqual(law.count("Due date: how this date was set is not known"), 2)  # not said as "Every ..."

    def test_system_links_the_optional_pages_only_when_they_are_set_up(self):
        model = {"queue": {"state": "unavailable"}, "approval_anchor": "ok"}
        both = home.render_system(dict(model, redactions_configured=True, findings_configured=True))
        self.assertIn('<li><a href="/redactions">Redactions to sign</a></li><li><a href="/findings/review">'
                      'Findings to review</a></li>', both)
        self.assertNotIn("Not set up", both)
        self.assertIn("Approvals: Working. Each one is checked before it is used.", both)
        one = home.render_system(dict(model, redactions_configured=True))
        self.assertIn("<li>Not set up on this console: findings to review.</li>", one)
        self.assertNotIn('href="/findings/review"', one)


class RefusalNext(unittest.TestCase):
    setUp, model = Home.setUp, Home.model
    def test_counts_source_link_zero_and_engine_label(self):
        from campaign_tool.records import denial_log
        from tests.records.test_denial_log import fixtures, queue
        states, doc = fixtures()
        entries = denial_log.entries(states, doc, [queue()])
        with mock.patch.object(home.cb.denial_log, "load", return_value={"state": "available", "entries": entries}):
            model = self.model()
        page = home.render_home(model, '')
        section = page.split('<section id="next">')[1].split('</section>')[0]
        self.assertIn('href="/board">2 refusals with no reply drafted</a>', section)
        template = model["queue"]["rows"][0]
        model["queue"]["rows"] = [template | {"kind": "followup-playbook"}]
        self.assertEqual(next(r for r in home.decision_rows(model, NOW.date()) if r["source"] == "queue")["what"], "Reply to a refusal")
        for refusals in ({"state": "available", "entries": []}, {"state": "unavailable", "code": "stale"}):
            model["refusals"] = refusals
            self.assertNotIn('refusals with no reply drafted', home.render_home(model, ''))


class SystemSection(Panel):
    """Run and draft counts stay independent after the removal of the other rows."""

    def test_system_section_reports_independent_sources(self):
        target = self.tmp / "runtime" / "target"
        archives = target / "reports"
        archives.mkdir(parents=True)
        self.up(as_of="2026-11-12", run_report_path=str(target / "run-report.json"))
        report = make_report(0, "ok")
        path = archives / (report["run_id"] + ".json")
        path.write_text(json.dumps(report))
        self.make_export()
        pending = re.findall(r'<li data-state="pending">', self.get("/drafts?state=pending"))
        self.assertGreater(len(pending), 0)
        section = SECTION.search(self.get("/"))[0]
        self.assertIn('/run?id=' + report["run_id"], section)
        self.assertIn(f'Drafts not decided</a>: {len(pending)}</li>', section)
        # AGE-3184 census 12-17: never "waiting for a decision" for drafts Home's top line may say need none
        self.assertNotIn("waiting for a decision", self.get("/"))
        self.make_export(RUN2, self.drop_queue)
        section = SECTION.search(self.get("/"))[0]
        self.assertIn('/run?id=' + report["run_id"], section)
        self.assertIn('Drafts not decided</a>: unknown</li>', section)
        path.unlink()
        self.assertIn('<a href="/runs">Last update</a>: unknown', SECTION.search(self.get("/"))[0])
