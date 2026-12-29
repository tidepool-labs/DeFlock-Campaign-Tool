"""Shared docket, repeated item numbers, late arrivals and the console export boundary."""
import csv
import hashlib
import json
import os
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from campaign_tool.records import approval_queue as aq, ask_ledger as ledger, console_export, console_snapshot
from campaign_tool.records.console_page_asks import beside


def displayed(style, classes, width_px):
    """The ``display`` value that ``style`` gives an element with ``classes`` at ``width_px``, for one-class
    selectors only (the console's own rules for these links): rules apply in order, and a ``@media(min-width:Nrem)``
    block (16 px a rem) only when the width reaches it. Returns None when no such rule sets display."""
    value = None
    for media, body in _blocks(style):
        if media and width_px < float(media) * 16:
            continue
        for selectors, decls in re.findall(r"([^{}]+)\{([^{}]*)\}", body):
            shown = re.search(r"display:([\w-]+)", decls)
            if shown and any(s.strip() in {"." + c for c in classes} for s in selectors.split(",")):
                value = shown.group(1)
    return value


def _blocks(style):
    """(min-width rem or "", rule text) in source order: top-level rules and each @media(min-width) block."""
    out, at = [], 0
    for m in re.finditer(r"@media\(min-width:([\d.]+)rem\)\{", style):
        out.append(("", style[at:m.start()]))
        depth, i = 1, m.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(style[i], 0)
            i += 1
        out.append((m.group(1), style[m.end():i - 1]))
        at = i
    out.append(("", style[at:]))
    return out


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)


def pin_model(dest, project, now):
    tag = hashlib.sha256((dest / console_export.MODEL_DIR / ledger.MODEL).read_bytes()).hexdigest()
    return console_snapshot.Pin(dest, "test", aq._project_id(project), "test", now.isoformat(), tag)


EXTENSION = ("When can the first rolling production be sent?", "What written statement supports the extension?",
             "Which records are ready for release?")


def comparison(key, topics="timing", *, cite="NO RECORDS", name="retention", day="2026-03-01"):
    return (f"- [MEETING] `{key}/{day}` | Transcript T9 | Minutes M1 | Staff report R2 | 1\n"
            f"| `{key}#{name}` | {topics} | {day} | transcript | 00:14:25 | Clerk | "
            f"The office removes expired files every week. | UNSUPPORTED | {cite} | "
            "The actual disposal dates are missing. |\n")


def stage_brief(case, *agencies):
    """A real private projection for existing synthetic outputs-stage tests."""
    demo = Ledger()
    case.addCleanup(demo.doCleanups)
    demo.setUp()
    demo.catalog["source_project_id"] = aq._project_id(case.project)
    demo.catalog["agencies"].update({name: name for name in agencies})
    demo.catalog["covered"].extend(agencies)
    demo.catalog["submissions"] = [dict(agency=key, request="A", date="2026-03-01", cite="Docket p.1",
                                       text="1. The current equipment register.") for key in agencies]
    demo.save()
    root = ledger.directory(case.project)
    shutil.copytree(demo.root, root)
    write(case.mail / "SYNC-STATUS.json", demo.sync)
    page = root / "SOURCE-OF-TRUTH.md"
    questions = (*EXTENSION, "Which camera audit logs are missing?", "Which vendor agreement governs fees?",
                 "Which requested window was withheld?", "Was a template or substitute supplied?",
                 "What legal basis supports the itemized estimate?", "Is there confirmation of electronic copies?",
                 "Is a fee waiver or reduction available?")
    topics = ",".join(f"gap-{i}" for i in range(len(questions)))
    page.write_text("".join(f"- `{key}/gap-{i}` {q}\n" for key in agencies for i, q in enumerate(questions))
                    + "".join(comparison(key, topics) for key in agencies))
    page.chmod(0o600)


class WrappedNumbering(unittest.TestCase):
    def history(self, text, first="1"):
        agency = dict(name="Fable Bay", messages=[], asks=[], gaps=[])
        item = dict(text=text, request="FB-17", date="2030-01-03", round=1)
        answers = {(agency["name"], item["request"], 1, first): [("produced", "Synthetic index 1")]}
        ledger._message(agency, item, "Sent:5", "sent", answers)
        return agency

    def test_inline_next_number_is_ambiguous_on_every_continuation(self):
        for text in ("1. Audit logs for the full year 2. Sharing agreements",
                     "1. Audit logs\nfor the full year 2. Sharing agreements",
                     "1. Audit logs for the\nfull year 2. Sharing agreements",
                     "1. Audit logs\nfor the full\nyear 2. Sharing agreements",
                     "1. Audit logs for the full year 2.\nSharing agreements",
                     "4. Audit logs for the\r\nfull year 5) Sharing agreements"):
            with self.subTest(text=text):
                history = self.history(text, first=text[0])
                self.assertEqual(history["asks"], [])
                self.assertEqual(history["gaps"], ["Sent:5 · ambiguous numbering"])
                self.assertEqual(history["messages"][0]["text"], text)

    def test_dates_and_line_start_items_keep_their_own_status(self):
        for first_text in ("Audit logs from January 2. Include earlier amendments.\nAnd indexes.",
                           "Audit logs from\nJanuary 2. Include earlier amendments.",
                           "Audit logs from January 2.\nInclude earlier amendments."):
            with self.subTest(first_text=first_text):
                history = self.history(f"1. {first_text}\n2. Sharing agreements\n> 3. Prior quoted item")
                self.assertEqual(history["gaps"], [])
                self.assertEqual(
                    [(a["id"], a["number"], a["text"], a["status"], a["refs"]) for a in history["asks"]],
                    [("Sent:5#1", "1", first_text, "produced", ["Synthetic index 1"]),
                     ("Sent:5#2", "2", "Sharing agreements", "unknown", [])])


class Ledger(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve() / "demo"
        self.history = self.project / "mail-history"
        self.history.mkdir(parents=True)
        self.root = ledger.directory(self.project)
        self.root.mkdir(mode=0o700)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.receipts = [{"folder": f, "uidvalidity": 91, "uid": i, "sha256": c * 64}
                         for f, i, c in (("Sent", 5, "a"), ("Sent", 6, "b"), ("INBOX", 8, "c"))]
        self.sync = dict(time_utc=self.now.isoformat(), success=True, failures=[], in_progress=False,
                         messages=3, message_receipts=self.receipts,
                         folders=[dict(folder=f, uidvalidity=91, messages=n) for f, n in (("Sent", 2), ("INBOX", 1))])
        mail = dict(agency="city", request="A", date="2026-03-10", round="Original",
                    text="Letter\n4. Inspection log\nand photographs\n5) Permit history\n> 8. Never borrow this quote")
        self.catalog = dict(source_project_id=aq._project_id(self.project), agencies={"city": "City", "park": "Park"},
                            covered=["city", "park"], mail={
                                "a" * 64: [mail], "b" * 64: [dict(mail, round="Later", text="(4) Revised permit log")],
                                "c" * 64: [dict(mail, date="2026-03-12", text="Released <plan> & letter")]})
        self.answer = dict(agency="City", request="A", round="Original", subject="Inspection", answer_id="R1",
                           item="4", answer_type="Material supplied", anchor_id="F1", position="1")
        self.unit = dict(agency="City", request="A", record_id="F1", sha256="d" * 64, unit="PDF page")
        self.page = dict(self.unit, page="1", read="yes", facts="internal page fact", pages_in_record="1")
        self.csv("MESSAGE-INDEX.csv", [self.receipts[0]])  # the index alone misses both later messages
        self.csv("REQUEST-ANSWERS.csv", [self.answer])
        self.csv("RECEIVED-FILES.csv", [dict(self.unit, title="Inspection register", count="1")])
        self.csv("PAGE-LEDGER.csv", [self.page])
        self.save()

    def save(self):
        write(self.history / "SYNC-STATUS.json", self.sync)
        write(self.root / "correspondence.json", self.catalog)

    def csv(self, name, rows):
        path = self.root / name
        with path.open("w", newline="", encoding="utf-8") as handle:
            out = csv.DictWriter(handle, fieldnames=ledger.TABLES[name].split())
            out.writeheader()
            out.writerows(rows)
        path.chmod(0o600)

    def test_round_and_unit_identity(self):
        data = ledger.load(self.project)
        asks = data["agencies"]["city"]["asks"]
        self.assertEqual([(a["id"], a["status"]) for a in asks],
                         [("Sent:5#4", "produced"), ("Sent:5#5", "unknown"), ("Sent:6#4", "unknown")])
        self.assertEqual(asks[0]["refs"], ["R1 · F1 p.1"])
        self.assertEqual(asks[0]["text"], "Inspection log\nand photographs")
        self.assertFalse(data["agencies"]["park"]["messages"])
        for changes in [dict(read="no"), dict(sha256="e" * 64), dict(agency="Park"), dict(request="B"),
                        dict(facts=""), dict(pages_in_record="3"), dict(unit="worksheet"), dict(page="0")]:
            self.csv("PAGE-LEDGER.csv", [{**self.page, **changes}])
            city = ledger.load(self.project)["agencies"]["city"]
            self.assertEqual(city["asks"][0]["status"], "unknown")
            self.assertFalse(city["held"])
            self.assertTrue(city["gaps"])
        self.csv("PAGE-LEDGER.csv", [self.page])
        self.catalog["outcomes"] = {"city": {"Sent:5#4": {"status": "denied", "cite": "INBOX:8"}}}
        self.save()
        self.assertEqual(ledger.load(self.project)["agencies"]["city"]["asks"][0]["status"], "denied")
        self.catalog["mail"]["c" * 64][0]["request"] = "B"
        self.save()
        self.assertEqual(ledger.model(self.project)["state"], "unavailable")

    def test_grouped_evidence_cites_every_item_without_imputing_individual_outcomes(self):
        self.catalog["submissions"] = [dict(agency="city", request="A", date="2026-03-01", round="First",
                                            quoted=True, cite="Letter p.2", text="1. Plan\n2. Register")]
        self.save()
        for label, expected in [("Response outstanding", "pending"), ("Material supplied", "unknown")]:
            self.csv("REQUEST-ANSWERS.csv", [dict(self.answer, round="First", item="1–2", answer_type=label)])
            city = ledger.load(self.project)["agencies"]["city"]
            self.assertEqual(city["messages"][0]["type"], "quoted")
            self.assertEqual([(a["status"], a["refs"]) for a in city["asks"][:2]],
                             [(expected, ["R1 · F1 p.1"])] * 2)
            self.assertFalse(city["asks"][2]["refs"])

    def test_restatement_is_searchable_but_never_presented_as_original_wording(self):
        from campaign_tool.records import ask_gate
        from campaign_tool.records.console_page_asks import panel
        item = dict(agency="city", request="B", date="2026-03-01", restated=True,
                    cite="Clerk letter ¶3–6", text="Records about the office\n1. Audit workpapers\n2. Notices")
        self.catalog["submissions"] = [item]
        self.save()
        data = ledger.load(self.project)
        city = data["agencies"]["city"]
        self.assertEqual(city["messages"][0]["type"], "restated")
        self.assertEqual([(a["text"], a["status"]) for a in city["asks"][:2]],
                         [("Audit workpapers", "unknown"), ("Notices", "unknown")])
        self.assertEqual(ask_gate.matches("Audit workpapers", ask_gate.prior_asks(city)), ["Clerk letter ¶3–6#1"])
        self.assertEqual(panel(data, "city").count("Restated by the agency"), 3)
        for change in (dict(quoted=True), dict(restated="yes")):
            self.catalog["submissions"] = [dict(item, **change)]
            self.save()
            with self.assertRaises(ValueError):
                ledger.load(self.project)

    def test_unclear_numbering_is_said_without_claiming_whose_message(self):
        # AGE-3184 RETURN #2588: an "<cite> · ambiguous numbering" gap comes from our Sent mail or from the agency's own
        # quoted or restated letter. Contract: the office history says it in one plain sentence that names neither,
        # never the code; the ledger keeps its gap text. Each source is served through the real ledger and panel.
        from campaign_tool.records.console_page_asks import panel
        said = "We could not read how the items are numbered in one message in this office&#x27;s history."
        restated = dict(agency="city", request="B", date="2026-03-01", restated=True, cite="Clerk letter ¶3–6",
                        text="Records about the office\n1. Audit workpapers\n3. Notices")
        sources = {"sent mail": ("Sent:6", lambda: self.catalog["mail"]["b" * 64][0].update(text="1. Log\n3. Map")),
                   "restated letter": ("Clerk letter ¶3–6", lambda: self.catalog.update(submissions=[restated])),
                   "quoted letter": ("Clerk letter ¶3–6", lambda: self.catalog.update(
                       submissions=[dict(restated, restated=False, quoted=True)]))}
        for name, (cite, change) in sources.items():
            with self.subTest(name):
                self.setUp()
                change()
                self.save()
                data = ledger.load(self.project)
                self.assertIn(cite + " · ambiguous numbering", data["agencies"]["city"]["gaps"])
                page = panel(data, "city")
                self.assertNotIn("our letter", page)
                self.assertEqual(page.count('<p class="diag">%s</p>' % said), 1)

    def test_readback_pin_and_private_export(self):
        dest = self.project.parent / "copy"
        dest.mkdir(mode=0o700)
        console_export.write_model(self.project, dest, self.now.timestamp(), {ledger.MODEL: ledger.model})
        pin = pin_model(dest, self.project, self.now)
        source = console_snapshot.SnapshotSource(pin)
        row = dict(id="item", agency_id="city", request_id="new", revision=0, body="1. Draft <text>")
        page = beside(row, source.ask_history())
        self.assertIn("Released &lt;plan&gt; &amp; letter", page)
        self.assertIn("Inspection log", page)
        self.assertIn("Revised permit log", page)
        self.assertIn("Draft &lt;text&gt;", page)
        # Show the disposition at a glance. Keep the exact source within the
        # same expandable item, out of the labels the reader scans on a phone
        # (AGE-3184: inside each item's closed Technical details box).
        summaries = [part.split("</summary>")[0] for part in page.split("<summary>")[1:]]
        self.assertEqual(summaries.count("Technical details"), 6)
        summaries = [s for s in summaries if s != "Technical details"]
        self.assertEqual(len(summaries), 6)
        self.assertIn("Records provided", summaries[2])
        # AGE-3184: a question with no clear answer says so in plain words, not "Outcome unknown".
        self.assertIn("No clear answer on record", summaries[0])
        self.assertNotIn("Outcome", page)
        self.assertIn("Received", summaries[3])
        for ref in ("Sent:5#4", "R1 · F1 p.1", "INBOX:8"):
            self.assertIn(ref, page)
            self.assertNotIn(ref, "".join(summaries))
        self.assertNotIn("revision", page)
        self.assertNotIn(self.sync["time_utc"], page)
        self.assertNotIn("internal page fact", json.dumps(source.ask_history()))
        self.assertNotIn("a" * 64, json.dumps(source.ask_history()))
        other = console_snapshot.SnapshotSource(pin._replace(source_project_id="other"))
        self.assertIsNone(other.ask_history())
        self.assertIn("missing", beside(row, other.ask_history()))
        self.assertIsNone(console_snapshot.SnapshotSource(pin._replace(ask_digest=None)).ask_history())
        path = dest / console_export.MODEL_DIR / ledger.MODEL
        path.write_bytes(path.read_bytes() + b" ")
        self.assertIsNone(console_snapshot.SnapshotSource(pin).ask_history())

    def test_history_dates_read_as_words(self):
        # AGE-3184 live census 12-15 (GET only): each question and message in an office's history showed its date as
        # 2026-10-06. Both now read "Oct 6, 2026", like the letter's own items.
        from campaign_tool.records.console_page_asks import _date_words, panel
        data = ledger.load(self.project)
        city = data["agencies"]["city"]
        page = panel(data, "city")
        summaries = "".join(part.split("</summary>")[0] for part in page.split("<summary>")[1:])
        dated = city["asks"] + city["messages"]
        self.assertTrue(dated)
        for item in dated:
            self.assertIn(_date_words(item["date"]), summaries)
        self.assertIsNone(re.search(r"\d{4}-\d{2}-\d{2}", summaries), summaries)

    def test_history_shows_the_newest_five_and_folds_the_rest_with_a_count(self):
        # AGE-3184 live census 12-15 06:45: a letter's office history listed 25 questions and 40 messages open, one row
        # each. Contract: the newest five of each stay open, in the same order; the rest sit in one closed box that
        # says how many; six or fewer stay open (a box for one row saves nothing). Believable bug: an item is lost or
        # duplicated, the order changes, or the newest are the ones folded.
        from campaign_tool.records.console_page_asks import panel
        from tests.records.test_console_copy import banned_words
        data = ledger.load(self.project)
        city = data["agencies"]["city"]
        ask, message = city["asks"][0], city["messages"][0]
        city["asks"] = [dict(ask, number=str(n), text="Question %d" % n, date="2026-03-%02d" % n) for n in range(1, 13)]
        city["messages"] = [dict(message, text="Message %d" % n, date="2026-04-%02d" % n) for n in range(1, 9)]
        page = panel(data, "city")
        questions = page.split("Questions we asked · 12</h3>", 1)[1].split('<h3 id="past-messages">', 1)[0]
        messages = page.split("Messages · 8</h3>", 1)[1]
        for part, many, newest, total in ((questions, "questions", "Question", 12), (messages, "messages", "Message", 8)):
            with self.subTest(many):
                self.assertEqual(re.findall(r"<p>%s (\d+)</p>" % newest, part), [str(n) for n in range(total, 0, -1)])
                folded = re.findall(r'<details class="older"><summary>Show (\d+) older %s</summary>' % many, part)
                self.assertEqual(folded, [str(total - 5)])
                open_part = part.split('<details class="older">', 1)[0]
                self.assertEqual(re.findall(r"<p>%s (\d+)</p>" % newest, open_part),
                                 [str(n) for n in range(total, total - 5, -1)])
        self.assertEqual(banned_words(page), [])
        city["asks"], city["messages"] = city["asks"][:6], city["messages"][:6]
        self.assertNotIn('class="older"', panel(data, "city"))  # six or fewer: all open

    def test_phone_link_on_the_letter_names_what_it_opens(self):
        # AGE-4824 persona run: "Read past requests and replies" landed on the questions and the messages needed a
        # second "Jump to messages". Each link now names what it opens, with the count.
        from campaign_tool.records.console_page_asks import beside, panel
        data = ledger.load(self.project)
        city = data["agencies"]["city"]
        count = len(city["messages"])
        self.assertGreater(count, 0)
        row = dict(id="item", agency_id="city", request_id="new", revision=0, body="1. Draft")
        page = beside(row, data)
        letter = page.split('id="office-history"', 1)[0]
        self.assertIn('<a class="ask-link" href="#past-messages">Past messages (%d)</a>' % count, letter)
        self.assertIn('id="past-messages"', page)
        # AGE-3184 live census 12-15: the letter's page offered "Past messages (40)" on the letter and again at the
        # top of the office history. Offered once, on the letter; the office's own page keeps its link.
        self.assertEqual(page.count('href="#past-messages"'), 1, page)
        if city["asks"]:
            self.assertIn('<a href="#past-messages">Past messages (%d)</a>' % count, panel(data, "city"))
        for old in ("Read past requests and replies", "Jump to messages"):
            self.assertNotIn(old, page)
        # One fact changes: no messages on record. The link opens the questions and says how many.
        quiet = dict(data, agencies=dict(data["agencies"], city=dict(city, messages=[])))
        page = beside(row, quiet)
        self.assertIn('<a class="ask-jump" href="#office-history">Past questions (%d)</a>' % len(city["asks"]), page)
        self.assertNotIn("#past-messages", page)

    def test_past_messages_link_shows_on_phone_and_wide_screen(self):
        # AGE-3184 review of #2461: the letter's page keeps one "Past messages" link, on the letter. It carried the
        # class the wide-screen rule hides, so at 1366 px no link to the messages showed, though the history pane
        # beside the letter can hold many questions before them. Contract: at 390 px and at 1366 px the one link is
        # displayed. The page's own style is applied as the browser would for these one-class rules, in order,
        # with the wide-screen block (min-width 58rem = 928 px) applied only at the wide width.
        from campaign_tool.records.console_page_asks import STYLE
        data = ledger.load(self.project)
        city = data["agencies"]["city"]
        self.assertTrue(city["asks"] and city["messages"])  # both kinds, the case the review found
        row = dict(id="item", agency_id="city", request_id="new", revision=0, body="1. Draft")
        links = re.findall(r'<a class="([^"]*)" href="#past-messages">', beside(row, data))
        self.assertEqual(len(links), 1, links)
        for width in (390, 1366):
            self.assertNotEqual(displayed(STYLE, links[0].split(), width), "none", width)
        # The phone-only questions link (no messages on record) still hides beside the history on a wide screen.
        quiet = dict(data, agencies=dict(data["agencies"], city=dict(city, messages=[])))
        links = re.findall(r'<a class="([^"]*)" href="#office-history">', beside(row, quiet))
        self.assertEqual(len(links), 1, links)
        self.assertNotEqual(displayed(STYLE, links[0].split(), 390), "none")
        self.assertEqual(displayed(STYLE, links[0].split(), 1366), "none")

    def test_first_letter_office_history_says_it_once(self):
        # AGE-3184 live census 12-15: a first letter to an office offered "Past questions (0)" (a link to nothing),
        # then "Questions we asked · 0", "No numbered questions in the available history.", "Messages · 0" and "No
        # messages in the available history.". Contract: no link and one line; the open questions stay. Nearest
        # allowed result: an office with questions but no messages keeps its link and its two lists.
        from campaign_tool.records.console_page_asks import beside, panel
        from tests.records.test_console_copy import banned_words
        data = ledger.load(self.project)
        city = data["agencies"]["city"]
        data["strategy"] = {"questions": {"city": {"q-when": "When did the office act?"}}}
        row = dict(id="item", agency_id="city", request_id="new", revision=0, body="1. Draft")
        empty = dict(data, agencies=dict(data["agencies"], city=dict(city, asks=[], messages=[])))
        page = beside(row, empty)
        self.assertNotIn("ask-jump", page)
        self.assertEqual(page.count("<p>No earlier questions or messages for this office.</p>"), 1)
        for old in ("Past questions", "· 0", "available history", "Questions we asked", 'id="past-messages"'):
            self.assertNotIn(old, page)
        folded = panel(data, "city").split('<details class="open-questions">', 1)
        self.assertEqual(len(folded), 2)  # an open question is set above, so its fold is really compared
        self.assertIn("When did the office act?", folded[1])
        self.assertTrue(panel(empty, "city").endswith('<details class="open-questions">' + folded[1]))
        self.assertEqual(banned_words(page), [])
        asks_only = dict(data, agencies=dict(data["agencies"], city=dict(city, messages=[])))
        page = beside(row, asks_only)
        self.assertIn("Past questions (%d)" % len(city["asks"]), page)
        self.assertIn("Questions we asked · %d" % len(city["asks"]), page)
        self.assertIn("<p>No messages in the available history.</p>", page)
        self.assertNotIn("No earlier questions or messages", page)

    def test_missing_or_repeated_file_unit_does_not_clear_a_file(self):
        self.csv("RECEIVED-FILES.csv", [dict(self.unit, title="Inspection register", count="2")])
        one = dict(self.page, pages_in_record="2")
        two = dict(one, page="2")
        for units in ([one], [one, one], [one, two, two], [one, dict(two, page="3")]):
            self.csv("PAGE-LEDGER.csv", units)
            data = ledger.load(self.project)
            self.assertTrue(ledger.gaps(data, "city", self.now))
            self.assertFalse(ledger.gaps(data, "park", self.now))
        self.csv("PAGE-LEDGER.csv", [one, two])
        self.assertFalse(ledger.gaps(ledger.load(self.project), "city", self.now))

    def test_two_actual_sends_with_the_same_content_have_separate_citations(self):
        old = ledger.load(self.project)["agencies"]["city"]
        self.receipts.append(dict(self.receipts[0], uid=7))
        self.sync["messages"] += 1
        self.sync["folders"][0]["messages"] += 1
        self.save()
        city = ledger.load(self.project)["agencies"]["city"]
        self.assertNotEqual(city["coverage"], old["coverage"])
        self.assertEqual([a["id"] for a in city["asks"] if a["number"] == "4"],
                         ["Sent:5#4", "Sent:6#4", "Sent:7#4"])

    def test_missing_stale_and_new_mail(self):
        data = ledger.load(self.project)
        self.assertEqual(ledger.gaps(data, "park", self.now), [])
        self.assertTrue(ledger.gaps(data, "unlisted", self.now))
        self.assertTrue(ledger.gaps(data, "city", self.now - timedelta(seconds=1)))
        self.assertFalse(ledger.gaps(data, "city", self.now + timedelta(hours=26)))
        self.assertTrue(ledger.gaps(data, "city", self.now + timedelta(hours=26, seconds=1)))
        self.receipts.append(dict(self.receipts[-1], uid=10, sha256="1" * 64))
        self.sync["messages"] += 1
        self.sync["folders"][1]["messages"] += 1
        self.save()
        new = ledger.load(self.project)
        self.assertNotEqual(new["coverage"], data["coverage"])
        self.assertTrue(ledger.gaps(new, "city", self.now))
        self.catalog["mail"]["1" * 64] = [dict(self.catalog["mail"]["c" * 64][0], text="Another release")]
        self.save()
        self.assertEqual(ledger.load(self.project)["agencies"]["city"]["messages"][-1]["text"], "Another release")
        self.csv("MESSAGE-INDEX.csv", [dict(self.receipts[0], uidvalidity=92)])
        self.assertEqual(ledger.model(self.project)["state"], "unavailable")

    def test_daily_cutoff_does_not_override_sync_failures_or_a_different_project(self):
        for key, value in (("in_progress", True), ("success", False), ("failures", ["incomplete"]),
                           ("time_utc", None), ("time_utc", self.now.replace(tzinfo=None).isoformat())):
            with self.subTest(key=key):
                write(self.history / "SYNC-STATUS.json", {**self.sync, key: value})
                self.assertTrue(ledger.gaps(ledger.load(self.project), "city", self.now))
        self.catalog["source_project_id"] = "another-project"
        self.save()
        self.assertEqual(ledger.model(self.project)["state"], "unavailable")

    def test_no_fallback_on_unsafe_input(self):
        path = self.root / "PAGE-LEDGER.csv"
        os.chmod(path, 0o644)
        self.assertEqual(ledger.model(self.project)["state"], "unavailable")
        path.rename(self.root / "outside")
        path.symlink_to(self.root / "outside")
        self.assertEqual(ledger.model(self.project)["state"], "unavailable")
