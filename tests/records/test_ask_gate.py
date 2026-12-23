"""Private synthetic review receipts. These exercises never send, sign for an owner, or place anything."""
from datetime import timedelta
import ast
import contextlib
import inspect
import io
import json
import re
import sys
import unittest
from unittest import mock

from campaign_tool.records import approval_queue as aq, ask_gate as gate, ask_ledger as ledger
from campaign_tool.records import case_builder, console_apply, console_export, console_snapshot
from campaign_tool.records.console_page_asks import assessment, panel
from tests.approval_signing import Signer
from tests.records import test_ask_ledger as fixture
from tests.records.test_console_apply import Apply
from tests.records.test_console_copy import banned_words
from tests.records.test_console_export import unlock
from tests.records.test_console_model import RUN

STRATEGY = """- \x60city/timing\x60 Does the retention schedule match actual removals?
- \x60city@INBOX:8\x60 Plans arrived. | Final inventory unknown. | Ask for the dated register.
- \x60park/timing\x60 Which maintenance dates are missing?
""" + fixture.comparison("city", cite="F1 p.1") + fixture.comparison("park")
BODY = "For January 1 through March 31, 2026, please provide\n1. The signed disposal register for district notebooks."


def gate_notes():
    """Every short note ask_gate can attach to one letter item (_item and screen), read from its source."""
    out = set()
    for fn in ast.parse(inspect.getsource(gate)).body:
        if isinstance(fn, ast.FunctionDef) and fn.name in ("_item", "screen"):
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "append"
                        and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                    out.add(node.args[0].value)
    return out


def claim(ref, number="letter", day="2026-03-01"):
    return dict(source_type="public", source_id="claim:" + ref, locator="item " + number,
                as_of=day, verification="verified")


class Review(unittest.TestCase):
    save = fixture.Ledger.save
    csv = fixture.Ledger.csv

    def setUp(self):
        fixture.Ledger.setUp(self)
        self.path = self.root / "SOURCE-OF-TRUTH.md"
        self.path.write_text(STRATEGY, encoding="utf-8")
        self.path.chmod(0o600)
        self.row = aq.add_draft(self.project, item_id="example", agency_id="city", request_id="A",
                                kind=aq.CORRESPONDENCE, source_run_id="example-run", body=BODY, evidence={})
        self.data = ledger.load(self.project)
        self.data["strategy"] = gate.strategy(STRATEGY)
        self.detail = {"number": "1", "custodian": "City", "from": "2026-01-01", "through": "2026-03-31",
                       "question": "timing", "record": "disposal register", "verdict": "NEW",
                       "claims": ["city#retention"]}
        self.make_receipt()

    def make_receipt(self, verdict="SEND"):
        self.packet = gate.packet(self.data, self.row)
        self.receipt = dict(basis=self.packet["basis"], verdict=verdict, review_ref="test-1",
                            drafter=dict(agent="d", model="one"), approver=dict(family="x"),
                            reviewer=dict(agent="r", model="two", family="y"), asks=[self.detail])

    def file(self):
        fixture.write(self.root / "draft-reviews.json", {self.row["id"]: self.receipt})

    def outcome(self):
        return gate.check(self.data, self.row, self.receipt, self.now)["verdict"]

    def test_claim_table_must_be_complete_for_this_office_before_drafting(self):
        from campaign_tool.records import draft_import
        from tests.records.test_draft_import import document
        path = self.project / "letter.json"
        fixture.write(path, dict(document(), agency_id="city"))
        for old, new in (("Transcript T9", "Transcript"), ("Minutes M1", "Minutes pending"),
                         ("Staff report R2", "Missing"), ("| 1\n", "| 2\n"),
                         ("00:14:25", "00:77:25"), ("transcript", "minutes"),
                         ("2026-03-01", "2026-02-30"), ("2026-03-01", "2999-01-01"),
                         ("Clerk", ""), ("The office removes expired files every week.", "TBD"),
                         ("UNSUPPORTED", "PENDING"), ("F1 p.1", "F1 p.9"), ("F1 p.1", "NO RECORDS"),
                         ("The actual disposal dates are missing.", ""), ("city#retention", "park#retention")):
            with self.subTest(old=old, new=new):
                self.path.write_text(STRATEGY.replace(old, new, 1))
                self.data = gate.drafting_data(self.project)
                self.assertTrue(gate.gaps(self.data, "city"))
                self.assertFalse(gate.automatic(self.data, "city", "1. The retention schedule for actual removals."))
                with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_history_incomplete"):
                    draft_import.import_draft(self.project, path, apply=True)
                self.make_receipt()
                self.assertEqual(self.outcome(), "HOLD")
        self.assertEqual(aq.load_queue(self.project), [self.row])
        self.path.write_text(STRATEGY.replace(fixture.comparison("city", cite="F1 p.1"), ""))
        data = gate.drafting_data(self.project)
        self.assertTrue(gate.gaps(data, "city"))
        self.assertFalse(gate.gaps(data, "park"))

    def test_a_letters_page_lists_an_open_question_once(self):
        # AGE-3184 census 12-16: a letter's page listed its open questions twice: as the letter's items, then again
        # word for word in the office history's "Open questions · 3" box. Contract: with the draft check on the page
        # (said), a question it already shows with every claim the box would list is not listed again; the others stay
        # under "Other open questions"; with nothing left there is no box. Elsewhere (no said) the box is unchanged.
        page = (STRATEGY + "- `city/cost` Which invoices document the charges?\n"
                + fixture.comparison("city", "cost", cite="INBOX:8", name="charges", day="2026-03-02"))
        self.path.write_text(page)
        self.data = gate.drafting_data(self.project)
        self.make_receipt()
        self.file()
        model = ledger.model(self.project)
        card = assessment(model, self.row)
        self.assertIn("<strong>Open question</strong> Does the retention schedule match actual removals?</p>", card)
        boxes = r'<details class="open-questions"><summary>([^<]*)</summary>(.*?)</details>'
        alone = re.findall(boxes, panel(model, "city"), re.S)
        self.assertEqual([s for s, _ in alone], ["Open questions · 2"])  # the agency page: unchanged
        self.assertIn("Does the retention schedule match actual removals?", alone[0][1])
        beside = re.findall(boxes, panel(model, "city", jump=False, said=card), re.S)
        self.assertEqual([s for s, _ in beside], ["Other open questions · 1"])
        self.assertIn("Which invoices document the charges?", beside[0][1])
        self.assertIn('data-claim="city#charges"', beside[0][1])
        self.assertNotIn("retention schedule", beside[0][1])
        self.assertEqual(banned_words(beside[0][1]), [])
        # A claim the page does not show keeps the question in the box, so no claim is lost.
        partial = re.sub(r'<p data-claim="city#retention">.*?</p>', "", card)
        self.assertEqual([s for s, _ in re.findall(boxes, panel(model, "city", jump=False, said=partial), re.S)],
                         ["Open questions · 2"])
        # Every open question already shown: no box at all.
        both = card + "<p><strong>Open question</strong> Which invoices document the charges?</p>" + re.search(
            r'<p data-claim="city#charges">.*?</p>', panel(model, "city"), re.S)[0]
        self.assertEqual(re.findall(boxes, panel(model, "city", jump=False, said=both), re.S), [])

    def test_review_must_name_the_claims_for_each_question_without_exporting_the_notes(self):
        page = (STRATEGY + "- `city/cost` Which invoices document the charges?\n"
                + fixture.comparison("city", "cost", cite="INBOX:8", name="charges", day="2026-03-02"))
        self.path.write_text(page)
        self.data = gate.drafting_data(self.project)
        self.make_receipt()
        for refs in (None, "", [], ["park#retention"], ["city#charges"], ["city#unknown"],
                     ["city#retention", "city#retention"], ["city#retention", "city#charges"]):
            with self.subTest(refs=refs), mock.patch.dict(self.detail, claims=refs):
                self.assertEqual(self.outcome(), "FIX")
        self.assertEqual(self.outcome(), "SEND")
        self.file()
        model = ledger.model(self.project)
        self.assertTrue(gate.eligible(model, self.row))
        card = assessment(model, self.row)
        self.assertIn('data-claim="city#retention"', card)
        self.assertNotIn("city#charges", card)
        # AGE-3184: the claim reads in plain words, never by its reference or a raw finding code.
        self.assertIn("Retention: Meeting recording, Mar 1, 2026, 00:14:25 into the recording. Our records do not "
                      "back this up.", card)
        self.assertNotIn("Unsupported", card)
        self.assertEqual(banned_words(card), [])
        self.assertEqual(banned_words(panel(model, "city")), [])
        self.assertIn('data-claim="city#charges"', panel(model, "city"))
        # AGE-3184 live census 12-15: the open questions repeated the letter's items on Approve under "· internal
        # only". They sit in one closed box with their count, claims inside. Fails if the box opens, loses a question
        # or a claim, or the label comes back.
        box = re.search(r'<details class="open-questions"><summary>Open questions · (\d+)</summary>(.*?)</details>',
                        panel(model, "city"), re.S)
        self.assertEqual(int(box[1]), len(model["strategy"]["questions"]["city"]))
        self.assertIn("Which invoices document the charges?", box[2])
        self.assertIn('data-claim="city#charges"', box[2])
        self.assertNotIn("internal only", panel(model, "city"))
        self.assertNotIn("park#retention", panel(model, "city"))
        self.assertNotIn("expired files", json.dumps(model))
        self.assertNotIn("actual disposal dates", json.dumps(model))
        self.assertNotIn("Transcript T9", json.dumps(model))
        self.path.write_text(page.replace("every week", "every business day"))
        self.assertFalse(gate.eligible(ledger.model(self.project), self.row))
        item = model["reviews"][self.row["id"]]["items"][0]
        for refs in ([], ["city#charges"], ["park#retention"]):
            with mock.patch.dict(item, claims=refs):
                self.assertFalse(gate.eligible(model, self.row))
        model["strategy"].pop("claims")
        self.assertFalse(gate.eligible(model, self.row))

    def test_a_claim_named_by_a_code_reads_from_its_source(self):
        # AGE-3184 live census 12-15: a letter's page read "<code>: Meeting recording, <date>, ...". The code
        # names nothing G knows; the line starts with the source instead. A claim named in words keeps its name.
        from campaign_tool.records import console_page_asks as cpa
        page = (STRATEGY + "- `city/cost` Which invoices document the charges?\n"
                + fixture.comparison("city", "cost", cite="INBOX:8", name="SM06", day="2026-03-02"))
        self.path.write_text(page)
        html = panel(ledger.model(self.project), "city")
        self.assertIn('<p data-claim="city#SM06">Meeting recording, Mar 2, 2026, 00:14:25 into the recording. Our '
                      'records do not back this up.</p>', html)
        self.assertIn('<p data-claim="city#retention">Retention: Meeting recording, Mar 1, 2026', html)
        self.assertNotRegex(re.sub(r'data-claim="[^"]*"', "", html), r"(?i)sm06")  # only the hidden reference
        self.assertEqual(banned_words(html), [])
        # Nearest cases: codes in other shapes are dropped too, words (even with a number) are kept; a search too.
        found = {"source": "minutes", "locator": "page 2", "date": "2026-03-01", "finding": "SUPPORTED"}
        # AGE-3184 census 12-16: a two-part code ("MB-C122") read "Mb c122: Meeting recording, ..." on a letter's
        # page, 8 lines in one box. Words with a number ("Project 001", "Camera 2") keep their name.
        for ref, lead in (("city#c-12", ""), ("city#SM6a", ""), ("city#2026", ""), ("city#MB-C122", ""),
                          ("city#MB-C27", ""), ("city#state-approval", "State approval: "),
                          ("city#project-001", "Project 001: "), ("city#retention", "Retention: "),
                          ("city#camera-2", "Camera 2: ")):
            with self.subTest(ref=ref):
                self.assertIn(">%sMinutes, Mar 1, 2026, page 2. Our records back this up.</p>" % lead,
                              cpa._claim(ref, found))
        self.assertIn(">We found no clear claim about this in the meetings we checked, through Mar 5, 2026.</p>",
                      cpa._claim("city/SM07", {"date": "2026-03-05"}))
        self.assertIn(">Timing: we found no clear claim about this in the meetings we checked, through Mar 5, 2026.</p>",
                      cpa._claim("city/timing", {"date": "2026-03-05"}))

    def test_recorded_search_without_a_meeting_claim_stands_in_for_that_question_only(self):
        from campaign_tool.records import draft_import
        from tests.records.test_draft_import import document
        search = ("- [NO MEETING CLAIM] `city/timing` | Searched Council minutes and video 2026-01-01 to 2026-03-05"
                  " | through 2026-03-05 | No speaker described retention or removals.\n")
        page = STRATEGY.replace(fixture.comparison("city", cite="F1 p.1"), "") + search
        self.path.write_text(page)
        self.data = gate.drafting_data(self.project)
        self.assertEqual(gate.gaps(self.data, "city"), [])
        self.assertTrue(gate.automatic(self.data, "city", "1. The retention schedule for actual removals."))
        self.make_receipt()
        for refs in ([], ["city#retention"], ["city/other"], ["park/timing"], ["city/timing", "city/timing"]):
            with self.subTest(refs=refs), mock.patch.dict(self.detail, claims=refs):
                self.assertEqual(self.outcome(), "FIX")
        with mock.patch.dict(self.detail, claims=["city/timing"]):
            self.assertEqual(self.outcome(), "SEND")
            self.row["body"] = BODY + " See city/timing."
            self.make_receipt()
            self.assertEqual(self.outcome(), "FIX")  # The internal reference stays out of the letter.
            self.row["body"] = BODY
        # Each malformed, future or contradicted search holds the office, like a missing claim row.
        for old, new in (("Searched Council", "Council"), ("minutes and video 2026-01-01 to 2026-03-05", "pending"),
                         ("through 2026-03-05", "through 2026-02-30"), ("through 2026-03-05", "2026-03-05"),
                         ("through 2026-03-05", "through 2999-01-01"),
                         ("No speaker described retention or removals.", "Nothing found"),
                         ("`city/timing`", "`city/unlisted`"), (search, search + search),
                         (search, search + fixture.comparison("city", cite="F1 p.1")),
                         # The search names its sources and their dates, ending on the last meeting covered.
                         ("Council minutes and video 2026-01-01 to 2026-03-05", "Council minutes and video"),
                         ("Council minutes and video 2026-01-01 to 2026-03-05", "2026"),
                         ("Council minutes and video 2026-01-01", "Council 2026-01-01"),
                         ("2026-01-01 to 2026-03-05", "2026-04-01 to 2026-03-05"),
                         ("2026-01-01 to 2026-03-05", "2026-01-01 to 2026-02-30"),
                         ("to 2026-03-05 |", "to 2026-03-04 |")):
            with self.subTest(old=old, new=new):
                self.path.write_text(page.replace(old, new, 1))
                self.data = gate.drafting_data(self.project)
                self.assertTrue(gate.gaps(self.data, "city"))
                self.assertFalse(gate.automatic(self.data, "city", "1. The retention schedule for actual removals."))
                self.make_receipt()
                with mock.patch.dict(self.detail, claims=["city/timing"]):
                    self.assertEqual(self.outcome(), "HOLD")
        self.assertFalse(gate.gaps(self.data, "park"))  # Only the contradicted office holds.
        # A search for one question does not stand in for another open question at the same office.
        self.path.write_text(page + "- `city/cost` Which invoices document the charges?\n")
        self.data = gate.drafting_data(self.project)
        self.assertFalse(gate.automatic(self.data, "city", "1. The invoices that document the charges."))
        self.make_receipt()
        with mock.patch.dict(self.detail, question="cost", claims=["city/timing"]):
            self.assertEqual(self.outcome(), "FIX")
        # Import names the search per item, as of the last meeting searched.
        self.path.write_text(page)
        path = self.project / "letter.json"
        doc = dict(document(), agency_id="city")
        ref = claim("city/timing", day="2026-03-05")
        for citations in ([], [claim("city/timing")], [claim("city#retention")], [claim("park/timing", day="2026-03-05")]):
            fixture.write(path, dict(doc, citations=[*doc["citations"], *citations]))
            with self.subTest(citations=citations), self.assertRaisesRegex(aq.ApprovalQueueError, "meeting_claim_required"):
                draft_import.import_draft(self.project, path)
        fixture.write(path, dict(doc, citations=[*doc["citations"], ref]))
        self.assertEqual(draft_import.import_draft(self.project, path)["action"], "would_queue")
        # The export shows the search date, never what was searched or why nothing qualified.
        self.data = gate.drafting_data(self.project)
        self.detail["claims"] = ["city/timing"]
        self.make_receipt()
        self.file()
        model = ledger.model(self.project)
        self.assertEqual(model["strategy"]["searched"]["city"], {"city/timing": {"date": "2026-03-05",
                                                                                 "questions": ["timing"]}})
        self.assertTrue(gate.eligible(model, self.row))
        self.assertNotIn("Council minutes", json.dumps(model))
        self.assertNotIn("No speaker described", json.dumps(model))
        line = ('<p data-claim="city/timing">Timing: we found no clear claim about this in the meetings we checked, '
                'through Mar 5, 2026.</p>')
        for html in (panel(model, "city"), assessment(model, self.row)):
            self.assertIn(line, html)
        # AGE-3184 review: a search where something was said, but too vaguely to qualify, reads the same narrow
        # result. The page never claims that nothing was said.
        self.path.write_text(page.replace("No speaker described retention or removals.",
                                          "Speakers mentioned timing but were too vague to compare."))
        self.data = gate.evaluated(self.project, [])
        self.assertEqual(self.outcome(), "HOLD")  # Same exported search date, different private reason.
        self.make_receipt()
        self.file()
        vague = ledger.model(self.project)
        self.assertTrue(gate.eligible(vague, self.row))
        self.assertEqual(vague["strategy"]["searched"]["city"], model["strategy"]["searched"]["city"])
        for html in (panel(vague, "city"), assessment(vague, self.row)):
            self.assertIn(line, html)
            self.assertNotIn("nothing was said", html.lower())
            self.assertEqual(banned_words(html), [])
        model["strategy"].pop("searched")
        self.assertFalse(gate.eligible(model, self.row))

    def test_marked_meeting_line_that_does_not_parse_holds_its_office_or_the_page(self):
        search = ("- [NO MEETING CLAIM] `city/timing` | Searched Council minutes and video 2026-01-01 to 2026-03-05"
                  " | through 2026-03-05 | No speaker described retention or removals.\n")
        meeting = "- [MEETING] `city/2026-03-02` | Transcript T9 | Minutes M1 | Staff report R2 | 3\n"
        self.assertEqual(gate.gaps(self.data, "city"), [])  # The valid claim row clears city on its own.
        for line in ("  " + search, search.replace("- ", "* ", 1), search.replace("NO MEETING CLAIM", "No Meeting Claim"),
                     "  " + meeting, meeting.replace("[MEETING]", "[ meeting ]")):
            with self.subTest(line=line):
                self.path.write_text(STRATEGY + line)
                self.data = gate.drafting_data(self.project)
                self.assertTrue(gate.gaps(self.data, "city"))
                self.assertFalse(gate.automatic(self.data, "city", "1. The retention schedule for actual removals."))
                self.make_receipt()
                self.assertEqual(self.outcome(), "HOLD")
                self.assertFalse(gate.gaps(self.data, "park"))  # Another office is unaffected.
        # A marked line naming no office invalidates the whole page.
        with self.assertRaises(ValueError):
            gate.strategy(STRATEGY + search.replace("`city/timing`", "city/timing"))

    def test_letter_names_the_vendor_shown_in_this_offices_records(self):
        vigilant = "- [VENDOR] `city` motorola-vigilant | Motorola Solutions (Vigilant) | F1 p.1\n"
        system = BODY.replace("district notebooks", "the %s license plate reader cameras")

        def reading(page, body):
            self.path.write_text(page)
            self.data = gate.drafting_data(self.project)
            self.row["body"] = body
            self.make_receipt()
            review = gate.check(self.data, self.row, self.receipt, self.now)
            return review["verdict"], review.get("vendor")

        self.assertEqual(reading(STRATEGY, BODY), ("SEND", []))  # No description of the system.
        self.assertEqual(reading(STRATEGY, system % "Vigilant")[0], "FIX")
        self.assertIn("Record this office’s plate-reader vendor", reading(STRATEGY, system % "")[1][0])
        for bad in (vigilant.replace("| F1", "| F1 p.1 + F1"), vigilant.replace("Motorola Solutions (Vigilant)", "Flock"),
                    vigilant.replace("motorola-vigilant", "genetec"), vigilant.replace("F1 p.1", "NO RECORDS"),
                    vigilant + vigilant.replace("F1 p.1", "INBOX:8")):
            with self.subTest(bad=bad):
                self.assertEqual(reading(STRATEGY + bad, system % "Vigilant")[0], "FIX")
        page = STRATEGY + vigilant
        for vendor in ("Vigilant", "Motorola Solutions", "DeFlock-reviewed Vigilant"):
            with self.subTest(vendor=vendor):
                self.assertEqual(reading(page, system % vendor), ("SEND", []))
        self.assertEqual(reading(page, system % "Flock Safety"), ("FIX", [
            "The letter names Flock Safety, but our records show Motorola Solutions (Vigilant) for this office."]))
        self.assertEqual(reading(page, system % "Vigilant and Flock")[1], [
            "The letter names Flock, but our records show Motorola Solutions (Vigilant) for this office."])
        self.assertEqual(reading(page, system % "")[1], [
            "Name this office’s plate-reader vendor from our records: Motorola Solutions (Vigilant)."])
        self.assertEqual(reading(page.replace("F1 p.1\n", "F9 p.1\n", 1), system % "Vigilant")[1], [
            "Cite records we hold for this office’s plate-reader vendor."])
        self.assertFalse(gate.automatic(self.data, "city", "1. The Flock retention schedule for actual removals."))
        unknown = STRATEGY + "- [VENDOR] `city` unknown | - | NO RECORDS\n"
        self.assertEqual(reading(unknown, system % ""), ("SEND", []))
        self.assertEqual(reading(unknown, system % "Axon")[1], [
            "The letter names Axon, but our records show no vendor for this office."])
        self.assertEqual(reading(unknown + vigilant, system % "")[0], "FIX")  # Unknown cannot sit beside a vendor.
        self.assertEqual(reading(page + unknown.removeprefix(STRATEGY), system % "Vigilant")[0], "FIX")
        # An office that changed systems records each one. Either name fits; a third vendor does not.
        both = page + "- [VENDOR] `city` flock | Flock Safety | INBOX:8\n"
        for vendor in ("Vigilant", "Flock"):
            with self.subTest(vendor=vendor):
                self.assertEqual(reading(both, system % vendor), ("SEND", []))
        self.assertEqual(reading(both, system % "Axon")[1], [
            "The letter names Axon, but our records show Motorola Solutions (Vigilant) or Flock Safety for this office."])
        self.assertEqual(reading(both, system % "")[1], [
            "Name this office’s plate-reader vendor from our records: Motorola Solutions (Vigilant) or Flock Safety."])
        # A pinned export keeps the vendor name and rechecks the exact letter without the private sources.
        self.path.write_text(page)
        self.data = gate.drafting_data(self.project)
        self.row = aq.add_draft(self.project, item_id="vendor", agency_id="city", request_id="A",
                                kind=aq.CORRESPONDENCE, source_run_id="example-run", body=system % "Vigilant",
                                evidence={})
        self.make_receipt()
        self.file()
        model = ledger.model(self.project)
        self.assertEqual(model["strategy"]["vendors"]["city"], [{"vendor": "motorola-vigilant",
                                                                 "name": "Motorola Solutions (Vigilant)"}])
        self.assertTrue(gate.eligible(model, self.row))
        self.assertIn("Plate-reader vendor in our records · Motorola Solutions (Vigilant)", panel(model, "city"))
        # AGE-3184: an unknown vendor reads "Not known", not "Not shown".
        unknown = dict(model, strategy=dict(model["strategy"], vendors={"city": [{"vendor": "unknown", "name": ""}]}))
        self.assertIn("Plate-reader vendor in our records · Not known</p>", panel(unknown, "city"))
        model["strategy"]["vendors"]["city"][0]["vendor"] = "flock"
        self.assertFalse(gate.eligible(model, self.row))
        model["strategy"].pop("vendors")
        self.assertFalse(gate.eligible(model, self.row))
        self.path.write_text(page.replace("motorola-vigilant | Motorola Solutions (Vigilant)", "axon | Axon"))
        self.data = gate.drafting_data(self.project)
        self.make_receipt()
        self.file()
        card = assessment(ledger.model(self.project), self.row)
        self.assertIn("The letter names Vigilant, but our records show Axon for this office.", card)
        self.assertFalse(gate.eligible(ledger.model(self.project), self.row))

    def test_vendor_source_can_be_another_custodians_record_but_never_an_unheld_one(self):
        from campaign_tool.records import camera_vendor
        body = "1. The Vigilant license plate reader contract."
        page = {"vendors": camera_vendor.index("- [VENDOR] `city` motorola-vigilant | Vigilant | P7 p.2\n")}
        agencies = {"city": dict(held=[], messages=[]), "park": dict(held=[{"cite": "P7 p.2"}], messages=[])}
        self.assertEqual(camera_vendor.problems(dict(strategy=page, agencies=agencies), "city", body), [])
        agencies["park"]["held"] = [{"cite": "P7 p.3"}]
        self.assertEqual(camera_vendor.problems(dict(strategy=page, agencies=agencies), "city", body),
                         ["Cite records we hold for this office’s plate-reader vendor."])
        # An export has no held lists. It keeps the letter check and relies on the export-time source check.
        exported = {"city": dict(messages=[]), "park": dict(messages=[])}
        self.assertEqual(camera_vendor.problems(dict(strategy=page, agencies=exported), "city", body), [])

    def test_another_offices_recorded_vendor_name_is_a_wrong_vendor(self):
        from campaign_tool.records import camera_vendor, draft_import
        from tests.records.test_draft_import import document
        own = "- [VENDOR] `city` other | Genetec AutoVu | F1 p.1\n"
        page = STRATEGY + own + "- [VENDOR] `park` other | Rekor | F1 p.1\n- [VENDOR] `park` other | Genetec | F1 p.1\n"
        system = BODY.replace("district notebooks", "the %s license plate reader cameras")
        self.path.write_text(page)
        self.data = gate.drafting_data(self.project)
        # The office's own name contains another office's name. Only a separate mention counts.
        self.assertEqual(camera_vendor.misnamed(self.data["strategy"], "city", system % "Genetec AutoVu"), [])
        self.assertEqual(camera_vendor.misnamed(self.data["strategy"], "city", system % "Genetec AutoVu and Rekor"),
                         ["Rekor"])
        self.assertEqual(camera_vendor.misnamed(self.data["strategy"], "park", system % "Genetec AutoVu"), [])
        self.assertFalse(gate.automatic(self.data, "city", "1. The Genetec AutoVu and Rekor retention schedule."))
        self.row["body"] = system % "Genetec AutoVu and Rekor"
        self.make_receipt()
        review = gate.check(self.data, self.row, self.receipt, self.now)
        self.assertEqual((review["verdict"], review["vendor"]), ("FIX", [
            "The letter names Rekor, but our records show Genetec AutoVu for this office."]))
        # Import refuses the wrong name and queues the recorded one.
        path = self.project / "draft.json"
        doc = dict(document(), agency_id="city", citations=[*document()["citations"], claim("city#retention")])
        for vendor, action in (("Genetec AutoVu", "would_queue"), ("Genetec AutoVu or Rekor", None)):
            fixture.write(path, dict(doc, body=doc["body"] + "\nFor the %s system." % vendor))
            with self.subTest(vendor=vendor):
                if action:
                    self.assertEqual(draft_import.import_draft(self.project, path)["action"], action)
                else:
                    with self.assertRaisesRegex(aq.ApprovalQueueError, "vendor_mismatch"):
                        draft_import.import_draft(self.project, path)
        # A pinned export has names without sources and still rechecks the exact letter.
        for vendor, ok in (("Genetec AutoVu", True), ("Genetec AutoVu and Rekor", False)):
            self.row = aq.add_draft(self.project, item_id="vendor-" + str(ok), agency_id="city", request_id="A",
                                    kind=aq.CORRESPONDENCE, source_run_id="example-run", body=system % vendor,
                                    evidence={})
            self.make_receipt()
            self.file()
            with self.subTest(vendor=vendor):
                self.assertEqual(gate.eligible(ledger.model(self.project), self.row), ok)

    def test_a_vendor_outside_the_vocabulary_is_still_a_wrong_vendor(self):
        from campaign_tool.records import camera_vendor
        own = "- [VENDOR] `city` flock | Flock Safety | F1 p.1\n- [VENDOR] `park` other | Verkada | F1 p.2\n"
        self.path.write_text(STRATEGY + own)
        self.data = gate.drafting_data(self.project)
        system = BODY.replace("district notebooks", "the %s license plate reader cameras")
        # Second systems seen in public sources: vehicle and street cameras, and query access to LEARN or CLEAR.
        for named, wrong in (("Flock Safety and Verkada", ["Verkada"]), ("Flock and Genetec AutoVu", ["Genetec AutoVu"]),
                             ("Flock and Neology PIPS", ["Neology", "PIPS"]), ("Flock and ELSAG", ["ELSAG"]),
                             ("Flock and OMNIQ or EPIC iO", ["EPIC iO", "OMNIQ"]),
                             ("Flock and LEARN", ["LEARN"]), ("Flock and CLEAR LPR", ["CLEAR LPR"]),
                             ("Flock Safety", []), ("Flock, which deputies learn to clear", [])):
            with self.subTest(named=named):
                self.assertEqual(camera_vendor.misnamed(self.data["strategy"], "city", system % named), wrong)
                if wrong:
                    self.assertFalse(gate.automatic(self.data, "city", system % named))
        self.assertEqual(camera_vendor.misnamed(self.data["strategy"], "park", system % "Verkada"), [])
        self.assertEqual(camera_vendor.problems(self.data, "city", system % "Flock Safety and Verkada"),
                         ["The letter names Verkada, but our records show Flock Safety for this office."])
        # An office with no vendor on record gets the same request to record one first.
        none = dict(self.data, strategy=gate.strategy(STRATEGY))
        self.assertEqual(camera_vendor.problems(none, "city", "1. The Verkada retention schedule."),
                         ["Record this office’s plate-reader vendor and its source before the letter describes the system."])
        # Import refuses the unlisted name and queues the recorded one.
        from campaign_tool.records import draft_import
        from tests.records.test_draft_import import document
        path = self.project / "draft.json"
        doc = dict(document(), agency_id="city", citations=[*document()["citations"], claim("city#retention")])
        for vendor, action in (("Flock Safety", "would_queue"), ("Flock Safety and Genetec", None)):
            fixture.write(path, dict(doc, body=doc["body"] + "\nFor the %s system." % vendor))
            with self.subTest(vendor=vendor):
                if action:
                    self.assertEqual(draft_import.import_draft(self.project, path)["action"], action)
                else:
                    with self.assertRaisesRegex(aq.ApprovalQueueError, "vendor_mismatch"):
                        draft_import.import_draft(self.project, path)

    def test_independence_and_exact_binding(self):
        self.assertEqual(self.outcome(), "SEND")
        for field, value in (("family", " X "), ("model", "One"), ("agent", "d"), ("model", "unknown")):
            with self.subTest(field=field), mock.patch.dict(self.receipt["reviewer"], {field: value}):
                self.assertEqual(self.outcome(), "HOLD")
        for change in ({"review_ref": ""}, {"reviewer": "d"}, {"basis": "other"}, {"asks": []}):
            with mock.patch.dict(self.receipt, change):
                self.assertEqual(self.outcome(), "HOLD")
        for change in ({"body": BODY + "!"}, {"evidence": {"envelope": {"subject": "other"}}},
                       {"status": "approved"}, {"edit_pending": True}, {"approval_unverified": "failed"}):
            with mock.patch.dict(self.row, change):
                self.assertEqual(self.outcome(), "HOLD")
        for verdict in ("FIX", "HOLD"):
            self.make_receipt(verdict)
            self.assertEqual(self.outcome(), verdict)

    def test_saving_the_same_letter_again_keeps_its_reading(self):
        # Live 12-14: G pressed Save on an unchanged letter twice; each new revision voided the reader's receipt.
        with mock.patch.dict(self.row, {"revision": 2}):
            self.assertEqual(self.outcome(), "SEND")
            with mock.patch.dict(self.row, {"body": BODY + "!"}):
                self.assertEqual(self.outcome(), "HOLD")
        # A receipt recorded before this change names its revision; it holds while the bytes it read are unchanged.
        self.receipt["basis"] = gate.basis(self.data, self.row, "city", revision=True)
        self.assertEqual(self.outcome(), "SEND")
        with mock.patch.dict(self.row, {"revision": 2}):
            self.assertEqual(self.outcome(), "SEND")
            with mock.patch.dict(self.row, {"body": BODY + "!"}):
                self.assertEqual(self.outcome(), "HOLD")
        # It never stretches back to a revision before the one it read.
        self.receipt["basis"] = gate.basis(self.data, dict(self.row, revision=2), "city", revision=True)
        self.assertEqual(self.outcome(), "HOLD")

    def test_an_exported_reading_never_clears_a_superseded_revision(self):
        self.data["reviews"] = {self.row["id"]: gate.check(self.data, self.row, self.receipt, self.now)}
        later = dict(self.row, revision=2)
        self.assertEqual(gate.result(self.data, later, self.now)["verdict"], "SEND")
        self.data["strategy"]["superseded"] = [f"{self.row['id']}@r2"]
        self.assertEqual(gate.result(self.data, later, self.now)["verdict"], "HOLD")
        self.assertEqual(gate.check(self.data, later, self.receipt, self.now)["verdict"], "HOLD")

    def test_a_mail_check_that_ends_during_the_export_holds_no_letter(self):
        # AGE-8221, live 12-23 03:05: the check ended 29 s after the export pinned its instant, and every letter read out of date.
        self.file()
        for late, ready in ((timedelta(0), True), (timedelta(hours=1), False)):  # an hour ahead of the clock: held
            with self.subTest(late=late):
                self.sync["time_utc"] = (self.now + late).isoformat()
                self.save()
                dest = self.project.parent / ("export-%d" % ready)
                dest.mkdir(mode=0o700)
                pinned = self.now.timestamp() - 29
                console_export.write_model(self.project, dest, pinned, {ledger.MODEL: ledger.model})
                doc = console_snapshot.SnapshotSource(fixture.pin_model(dest, self.project, self.now)).ask_history()
                self.assertIs(gate.eligible(doc, self.row), ready)

    def test_coverage_must_still_be_current_when_viewed(self):
        self.file()
        dest = self.project.parent / "export"
        dest.mkdir(mode=0o700)
        console_export.write_model(self.project, dest, self.now.timestamp(), {ledger.MODEL: ledger.model})
        pin = fixture.pin_model(dest, self.project, self.now)
        source = console_snapshot.SnapshotSource(pin)
        doc = source.ask_history()
        self.assertTrue(gate.eligible(doc, self.row))
        card = assessment(doc, self.row)
        self.assertNotIn("required details", card)  # AGE-3184: a full item says nothing about its detail count
        self.assertIn("Ready for your review", card.split("<details")[0])
        self.assertNotIn("SEND", card.split("<details")[0])
        self.assertNotIn("test-1", card.split("<details")[0])
        self.assertIn("Independent review test-1", card)
        self.assertNotIn("drafter", json.dumps(doc))
        # The afternoon export can be a few seconds beyond a 13-hour-old midnight poll.
        afternoon = self.now + timedelta(hours=13, seconds=33)
        self.assertEqual(gate.result(doc, self.row, afternoon)["verdict"], "SEND")
        self.assertEqual(gate.result(doc, self.row, self.now + timedelta(hours=26, seconds=1))["verdict"], "HOLD")
        self.assertTrue(gate.eligible(doc, dict(self.row, revision=5)))
        self.assertFalse(gate.eligible(doc, dict(self.row, revision=5, body=BODY + "!")))
        with mock.patch.dict(doc, strategy={k: v for k, v in doc["strategy"].items() if k != "office_sha256"}):
            self.assertFalse(gate.eligible(doc, self.row))
        source.ask_fallback = True
        self.assertFalse(gate.eligible(source.ask_history(), self.row))
        self.assertFalse(gate.eligible(None, self.row))
        self.assertTrue(gate.eligible(None, {"kind": "message_link"}))

    def test_a_letter_the_check_could_not_rate_says_which_case_and_whether_g_must_act(self):
        # Live 12-14 (AGE-4824): every such letter read "Check past messages, item numbers and the independent review
        # of this draft", which told G nothing he could do. Each case now has its own plain sentence.
        self.make_receipt()
        reviewed = dict(self.data, reviews={self.row["id"]: gate.check(self.data, self.row, self.receipt, self.now)})
        self.assertIn("Ready for your review", assessment(reviewed, self.row))
        changed = dict(self.row, body=self.row["body"] + "\n2. The signed maintenance log.")
        cases = (
            (reviewed, dict(self.row, edit_pending=True), "Waiting for a check", "Your edit is saved but not used yet."),
            (reviewed, dict(self.row, edit_pending=True, pending_apply="pending apply: edit_click_approve"),
             "Waiting for a check", "Your edit and approval are saved but not used yet."),
            (reviewed, changed, "Draft on hold", "The letter or the records behind it changed after the independent check."),
            (reviewed, dict(self.row, status="approved"), "Draft on hold",
             "This letter is no longer waiting for your decision."),
            (None, self.row, "Draft on hold", "We could not check this letter against past messages"))
        for data, row, heading, words in cases:
            with self.subTest(words=words):
                card = assessment(data, row)
                self.assertIn("<h2>%s</h2>" % heading, card)
                self.assertIn('<p class="diag">%s' % words, card)
                self.assertNotIn("Check past messages, item numbers", card)
                self.assertEqual(banned_words(card), [])

    def test_an_approval_that_failed_its_check_is_never_called_gs(self):
        # #2384 RETURN: approval_queue marks a recorded approval "untrusted" once verification ran and failed (a forged
        # signature or a key no longer trusted), and "unavailable" when there is nothing to verify against. Only the
        # second is a saved approval waiting; the first must not be called G's.
        from campaign_tool import approval
        from tests.approval_signing import Signer

        self.file()
        signer, other = Signer(), Signer("replacement@example.invalid")
        self.addCleanup(signer.close)
        self.addCleanup(other.close)
        ident = self.row["id"]
        with signer.trust():
            aq.approve(self.project, ident, {"kind": "ssh", "signature": signer.sign(aq.approval_payload(self.project, ident))})
        data = ledger.load(self.project)
        with other.trust():
            row = next(r for r in aq.load_queue(self.project) if r["id"] == ident)
            gate.attach(self.project, data, [row], self.now)
        self.assertEqual(row["approval_unverified"], "untrusted")
        card = assessment(data, row)
        self.assertIn("<h2>Approval not confirmed</h2>", card)
        self.assertIn("we could not confirm it came from you, so it was not used. To approve this letter, edit it first.", card)
        for wrong in ("Your approval is saved", "Nothing for you to do now", "Check past messages, item numbers"):
            self.assertNotIn(wrong, card)
        self.assertEqual(banned_words(card), [])
        # The note after Approve (console_page_approve.receipt) reads the same row the same way.
        from campaign_tool.records.console_page_approve import receipt
        self.assertEqual(receipt(None, row),
                         "An approval is on record, but we could not confirm it came from you, so it was not used.")
        # #2385 RETURN: with verification unavailable a forged record gets the same "unavailable" mark as a genuine one,
        # so neither may read as G's approval. Re-read under the signing key and under a key that never signed it.
        for name, key in (("signing key", signer), ("other key", other)):
            with self.subTest(name), key.trust(), mock.patch.object(
                    approval, "_require_root", side_effect=approval.TrustUnavailable("missing")):
                row = next(r for r in aq.load_queue(self.project) if r["id"] == ident)
                self.assertEqual(row["approval_unverified"], "unavailable")
                card = assessment(data, row)
                self.assertIn("<h2>Approval not checked</h2>", card)
                self.assertIn("An approval is on record, but the system cannot check whether it came from you, so it is "
                              "not used yet.", card)
                for wrong in ("Your approval", "Nothing for you to do now", "could not confirm it came from you"):
                    self.assertNotIn(wrong, card)
                self.assertEqual(receipt(None, row), "An approval is on record, but the system cannot check whether it "
                                                     "came from you, so it is not used yet.")
                self.assertEqual(banned_words(card), [])

    def test_a_check_attach_could_not_read_is_unknown_never_no_review(self):
        # #2384 RETURN: attach leaves no reading when it cannot read the brief or a row's check raises. That proves
        # nothing about an earlier check, so the letter must not read "no independent reader has checked it".
        self.file()
        # Order matters: the second case removes the brief for good.
        cases = {"check raised": lambda: mock.patch.object(gate, "check", side_effect=KeyError("custody")),
                 "unreadable brief": lambda: (self.path.unlink(), contextlib.nullcontext())[1]}
        for name, setup in cases.items():
            with self.subTest(name), setup():
                data = ledger.load(self.project)
                gate.attach(self.project, data, [self.row], self.now)
                self.assertNotIn(self.row["id"], data["reviews"])
                card = assessment(data, self.row)
                self.assertIn("We could not read the independent check of this letter, so it cannot be approved yet.", card)
                for wrong in ("has not checked this letter", "Nothing for you to do now", "Check past messages, item"):
                    self.assertNotIn(wrong, card)
                self.assertEqual(banned_words(card), [])

    def test_follow_up_needs_a_real_outstanding_ask_and_residual_reason(self):
        self.row["body"] = BODY.replace("disposal register", "permit history disposition")
        self.detail.update(record="permit history")
        self.make_receipt()
        self.assertIn("Sent:5#5", self.packet["items"][0]["prior"])
        self.assertEqual(self.outcome(), "FIX")
        self.detail.update(verdict="FOLLOW-UP", prior="Sent:5#5", reason="The release omitted the permit history")
        self.make_receipt()
        self.assertEqual(self.outcome(), "SEND")
        for change in (dict(reason=""), dict(prior="Other#5"), dict(prior="Sent:5#4")):
            with mock.patch.dict(self.detail, change):
                self.make_receipt()
                self.assertEqual(self.outcome(), "FIX")
        self.data["agencies"]["city"]["asks"][1]["status"] = "closed"
        self.make_receipt()
        self.assertEqual(self.outcome(), "HOLD")

    def test_a_new_request_asks_a_closed_question_again_only_with_the_operators_mark(self):
        # AGE-893 (G 12-17 21:07): an office closed a request and said more scope needs a new request. A closed ask
        # still holds every later letter, unless the page marks the question [NEW REQUEST] with a reason and the
        # letter is a different request whose NEW item overlaps only closed asks, with the drafter's reason.
        self.row["body"] = BODY.replace("disposal register", "permit history disposition")
        self.detail.update(record="permit history", reason="The office closed request A and asked for a new request")
        self.data["agencies"]["city"]["asks"][1]["status"] = "closed"
        self.make_receipt()
        self.assertEqual(self.packet["items"][0]["prior"], ["Sent:5#5"])
        self.assertEqual(self.outcome(), "HOLD")  # no mark: unchanged
        marked = STRATEGY.replace("actual removals?", "actual removals? [NEW REQUEST] Request A closed; the office "
                                  "asked for a new request for more scope.")
        self.data["strategy"] = gate.strategy(marked)
        self.assertEqual(self.data["strategy"]["renewals"], {"city": ["timing"]})
        self.make_receipt()
        self.assertEqual(self.outcome(), "HOLD")  # same request A: still held
        self.row["request_id"] = "B"
        self.make_receipt()
        self.assertEqual(self.outcome(), "SEND")
        for change in (dict(reason=""), dict(verdict="FOLLOW-UP", prior="Sent:5#5")):
            with self.subTest(change=change), mock.patch.dict(self.detail, change):
                self.make_receipt()
                self.assertEqual(self.outcome(), "FIX" if change.get("reason") == "" else "HOLD")
        # The mark needs its reason, and a held question is never renewed.
        for page in (STRATEGY.replace("actual removals?", "actual removals? [NEW REQUEST] "),
                     STRATEGY.replace("actual removals?", "actual removals? [NEW REQUEST] [HOLD] Request A closed.")):
            with self.subTest(page=page[:90]):
                self.data["strategy"] = gate.strategy(page)
                self.make_receipt()
                self.assertEqual(self.outcome(), "HOLD")
        self.data["strategy"] = gate.strategy(marked)
        # Mixed letter, both orders: the renewal item is clean, the closed FOLLOW-UP item still holds the letter.
        item = "The signed permit history disposition."
        self.row["body"] = BODY.split("\n")[0] + f"\n1. {item}\n2. {item}"
        follow = dict(self.detail, number="2", verdict="FOLLOW-UP", prior="Sent:5#5")
        for asks in ([dict(self.detail), follow], [dict(follow, number="1"), dict(self.detail, number="2")]):
            with self.subTest(order=[a["verdict"] for a in asks]):
                packet = gate.packet(self.data, self.row)
                self.assertEqual(gate.screen(self.data, self.row, packet, asks), "HOLD")
                clean = [i["number"] for i, a in zip(packet["items"], asks) if a["verdict"] == "NEW"]
                self.assertEqual([i["problems"] for i in packet["items"] if i["number"] in clean], [[]])
        self.row["body"] = BODY.replace("disposal register", "permit history disposition")
        self.data["agencies"]["city"]["asks"][1]["status"] = "unknown"  # an open ask is a follow-up, not a renewal
        self.make_receipt()
        self.assertEqual(self.outcome(), "FIX")

    def test_letter_item_reads_in_plain_words_with_dates_in_words_and_the_earlier_reference_kept_aside(self):
        # AGE-3184: G reads the item's period as dates, the check's notes as sentences, and never the earlier
        # question's filing reference outside the technical box. Clean and failing receipts, both shown.
        self.row["body"] = BODY.replace("disposal register", "permit history disposition")
        self.detail.update(record="permit history", verdict="FOLLOW-UP", prior="Sent:5#5",
                           reason="The release omitted the permit history")
        period = "Give this item a start date and an end date, start first, and use the same dates in the letter."
        cases = ((dict(), "SEND", []),
                 (dict(reason=""), "FIX", ["Say which earlier question this follows and what is still missing."]),
                 (dict(verdict=""), "FIX", ["Mark this item as a new question or a follow-up."]),
                 (dict(**{"from": "soon"}), "FIX", [period]),
                 # Two real dates the letter does not name, and two real dates in the wrong order: the note must
                 # still say what to correct, not only ask for dates the page already shows.
                 (dict(**{"from": "2026-02-01"}), "FIX", [period]),
                 (dict(**{"from": "2026-04-01"}), "FIX", [period]))
        shown = {"soon": "soon", "2026-02-01": "Feb 1, 2026", "2026-04-01": "Apr 1, 2026"}
        for change, verdict, notes in cases:
            with self.subTest(change=change), mock.patch.dict(self.detail, change):
                self.make_receipt()
                self.assertEqual(self.outcome(), verdict)
                data = dict(self.data, reviews={self.row["id"]: gate.check(self.data, self.row, self.receipt, self.now)})
                card = assessment(data, self.row)
                plain = card.split('<details class="tech">')[0] + "".join(
                    part.split("</details>", 1)[1] for part in card.split('<details class="tech">')[1:])
                self.assertIn("<p><strong>Through</strong> Mar 31, 2026</p>", card)
                self.assertIn("<p><strong>From</strong> %s</p>" % shown.get(change.get("from", ""), "Jan 1, 2026"), card)
                self.assertNotIn("2026-03-31", card)
                self.assertIn("Follows up an earlier question.", plain)
                self.assertNotIn("Sent:5#5", plain)
                self.assertIn("Earlier question Sent:5#5", card)
                for note in notes:
                    self.assertIn('<p class="diag">%s</p>' % note, plain)
                for raw in gate_notes():
                    self.assertNotIn(">%s<" % raw, card)
                self.assertNotIn("FOLLOW-UP", plain)
                self.assertEqual(banned_words(card), [])

    def test_letter_item_words_never_show_a_mailbox_reference(self):
        # AGE-3184 census 12-16 (main, throwaway copy, GET only): an item's "Why we ask" named a reply followed by
        # "(INBOX:<number>)". Contract: a reference in brackets (one or several) is dropped, one inside the sentence
        # names the message by its day from the office's messages on record (city: Sent:5 Mar 10, INBOX:8 Mar 12),
        # or "a reply" / "our letter" when it is not on record, the words as written stay in Technical details, and
        # words with no reference get no extra box. Fails if a mailbox code shows outside Technical details or text is
        # lost. AGE-3184 live census 12-17: each reference in the sentence read "a message", so G saw "a message
        # repeated the a message portal link" and "requested in a message item 2 and a message item 2".
        self.row["body"] = BODY.replace("disposal register", "permit history disposition")
        self.detail.update(record="permit history", verdict="FOLLOW-UP", prior="Sent:5#5")
        cases = (("The March 2 reply (INBOX:8) left out the permit history", "The March 2 reply left out the permit "
                  "history"),
                 ("Two replies (INBOX:8, INBOX:9) left it out; see Sent:5#5",
                  "Two replies left it out; see item 5 of our Mar 10 letter"),
                 ("INBOX:9 repeated the INBOX:8 portal link and named no item.",
                  "A reply repeated the Mar 12 reply portal link and named no item."),
                 ("Neither INBOX:8 nor INBOX:9 located the register requested in Sent:5 item 1 and Sent:7 item 1.",
                  "Neither the Mar 12 reply nor a reply located the register requested in item 1 of our Mar 10 letter"
                  " and item 1 of our letter."),
                 ("The INBOX:8 portal link lacks it. Sent:6 asked again.",
                  "The Mar 12 reply portal link lacks it. Our Mar 10 letter asked again."),
                 ("The release omitted the permit history", "The release omitted the permit history"))
        for reason, shown in cases:
            with self.subTest(reason=reason), mock.patch.dict(self.detail, {"reason": reason}):
                self.make_receipt()
                self.assertEqual(self.outcome(), "SEND")
                data = dict(self.data, reviews={self.row["id"]: gate.check(self.data, self.row, self.receipt, self.now)})
                card = assessment(data, self.row)
                plain = card.split('<details class="tech">')[0] + "".join(
                    part.split("</details>", 1)[1] for part in card.split('<details class="tech">')[1:])
                self.assertIn("<p><strong>Why we ask</strong> %s</p>" % shown, plain)
                self.assertNotRegex(plain, r"INBOX|Sent:\d")
                if reason == shown:
                    self.assertNotIn("as written", card)
                else:
                    self.assertIn("<small>Why we ask as written: %s</small>" % reason, card)
                self.assertEqual(banned_words(card), [])

    def test_every_letter_item_note_has_plain_words(self):
        # A note added to ask_gate without words for G fails here, before it reaches the page as a code.
        from campaign_tool.records.console_page_asks import ITEM_PROBLEMS
        notes = gate_notes()
        self.assertGreaterEqual(len(notes), 14)
        self.assertEqual(sorted(notes - set(ITEM_PROBLEMS)), [])
        for words in ITEM_PROBLEMS.values():
            self.assertEqual(banned_words("<p>%s</p>" % words), [])
            self.assertNotRegex(words, r"\b[A-Z]{4,}\b")
            self.assertTrue(words[0].isupper() and words.endswith("."))

    def test_unnumbered_prior_letter_uses_message_citation_and_ignores_quotes(self):
        self.data["agencies"]["city"]["messages"].append(
            dict(type="sent", cite="Sent:12", text="Please provide the signed disposal register for district notebooks."))
        self.make_receipt()
        self.assertIn("Sent:12", self.packet["items"][0]["prior"])
        self.assertEqual(self.outcome(), "FIX")
        self.detail.update(verdict="FOLLOW-UP", prior="Sent:12", reason="The register is still missing")
        self.row["body"] = BODY + " Please identify the remaining gap."
        self.make_receipt()
        self.assertEqual(self.outcome(), "SEND")
        self.data["agencies"]["city"]["messages"][-1]["text"] = "Thank you.\n> " + BODY
        self.make_receipt()
        self.assertNotIn("Sent:12", self.packet["items"][0]["prior"])

    def test_public_comment_stays_visible_and_cannot_hide_a_numbered_request(self):
        def current():
            self.save()
            data = gate.evaluated(self.project, [])
            return data["agencies"]["city"], gate.packet(data, self.row)["items"][0]["prior"]

        entry = self.catalog["mail"]["b" * 64][0]
        entry["text"] = "Public comment on the signed disposal register for district notebooks."
        original, prior = current()
        self.assertIn("Sent:6", prior)
        self.assertIn({"item_text": entry["text"], "state": "unknown"}, case_builder._asks(self.project, "city"))
        entry["context_only"] = True
        office, prior = current()
        self.assertNotIn(entry["text"], [r["item_text"] for r in case_builder._asks(self.project, "city")])
        self.assertNotEqual(original["coverage"], office["coverage"])
        self.assertIn(entry["text"], [m["text"] for m in office["messages"]])
        self.assertNotIn("Sent:6", prior)
        entry["text"] = BODY
        self.assertIn("Sent:6#1", current()[1])

    def test_already_held_scope_and_substantive_second_paragraph(self):
        self.row["body"] += "\n\nAlso include the internal page fact from the inspection register."
        self.make_receipt()
        self.assertIn("F1 p.1", self.packet["items"][0]["held"])
        self.assertEqual(self.outcome(), "FIX")
        self.detail.update(exclude="only later invoices", held=["F1 p.1"])
        self.make_receipt()
        self.assertEqual(self.outcome(), "FIX")
        self.row["body"] = BODY + " Exclude the internal page fact from the inspection register."
        self.detail["exclude"] = "Exclude the internal page fact from the inspection register"
        self.make_receipt()
        self.assertEqual(self.outcome(), "SEND")
        office = self.data["agencies"]["city"]
        office["subjects"].append(dict(cite="R2", text="Inspection register"))
        self.make_receipt()
        self.assertEqual(self.outcome(), "FIX")
        self.detail.update(answers=["R2"])
        self.assertEqual(self.outcome(), "FIX")
        self.detail["reason"] = "The inspection entry does not show when disposal occurred."
        self.assertEqual(self.outcome(), "SEND")
        self.detail["answers"] = ["R3"]
        self.assertEqual(self.outcome(), "FIX")
        self.detail["answers"] = ["R2"]
        office["messages"].append(dict(type="sent", cite="Sent:20", text="Signed disposal register"))
        self.assertEqual(self.outcome(), "FIX")

    def test_shared_custodian_and_report_are_not_a_shared_subject(self):
        pages = [dict(cite="a", text="River Valley grant financial report"),
                 dict(cite="b", text="River Valley network access report")]
        self.assertEqual(gate.matches("River Valley network access report for April", pages,
                                      office_terms=gate.terms("River Valley")), ["b"])

    def test_date_question_custodian_record_and_neutrality(self):
        for change in ({"from": ""}, {"through": "2025-03-31"}, {"from": "2026-02-01"},
                       {"custodian": "Other"}, {"question": "settled"}, {"record": "documents"},
                       {"verdict": "unknown"}, {"record": "a different report"}):
            with self.subTest(change=change), mock.patch.dict(self.detail, change):
                self.make_receipt()
                self.assertEqual(self.outcome(), "FIX")
        for extra in ("We aim to remove the devices.", "Any and all information please."):
            self.row["body"] = BODY + "\n\n" + extra
            self.make_receipt()
            self.assertEqual(self.outcome(), "FIX")

    def test_ambiguous_or_unaccounted_item_blocks(self):
        self.assertEqual(len(ledger.numbered("1. Please refer to item 7. Provide the related log.\n2. Calendar")), 2)
        # A month-day date that ends a sentence is not an inline next item.
        for value in ("5. Log\n6. The contract set identified on August 7. Please provide later amendments.",
                      "1. Log\n2. Calendar from Dec 3. Plan", "1. Log\n2. Calendar since June 3) Plan"):
            with self.subTest(value=value):
                self.assertEqual(len(ledger.numbered(value)), 2)
        for value in ("1. Log\n1. Next", "1. Log\n3. Third", "1. First. 2. Next", "• 1. Item", "1. ",
                      "1. First 2. Next", "1) First 2) Next", "1.First\n2.Second", "I. Log\nII. Amendment", "## 1. Plan",
                      "1. Log\n2. Calendar 3. Plan", "1. Log\n2. Calendar in 2026 3. Plan", "1. Log\n2. Mayor 3. Plan"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ledger.numbered(value)
        self.row["body"] = BODY + "\n2. Inspection log"
        self.make_receipt()
        self.assertEqual(self.outcome(), "HOLD")
        self.row["body"] = BODY.replace("1. ", "")
        self.make_receipt()
        self.assertEqual(self.outcome(), "HOLD")

    def test_each_scope_needs_a_real_range_and_substantive_words_survive_signoff(self):
        for body in ("You wrote January 1, 2026. We met March 31, 2026.\n1. Provide a disposal register.",
                     BODY + "\n\nThank you. Please include the internal page fact from the inspection register.",
                     BODY + "\n\nPlease confirm receipt and send the internal page fact from the inspection register."):
            self.row["body"] = body
            self.make_receipt()
            self.assertEqual(self.outcome(), "FIX")
        for prefix, second, expected in (("", "For January 1 through March 31, 2026, ", "FIX"),
                                         ("For January 1 through March 31, 2026,\n", "", "SEND")):
            self.row["body"] = prefix + "1. Signed disposal register\n2. " + second + "District meeting calendar"
            self.make_receipt()
            self.receipt["asks"].append(dict(self.detail, number="2", record="meeting calendar"))
            self.assertEqual(self.outcome(), expected)
        for a, b in (("Daily search log", "daily search logs"), ("MOU for use", "MOUs addressing use")):
            self.assertEqual(gate.matches(a, [dict(text=b, id="example")]), ["example"])

    def test_short_dates_need_one_unambiguous_year_in_scope(self):
        for header, date, expected in (
                ("For 2026", "January 1 through March 31", "SEND"),
                ("For 2025 and 2026", "January 1 through March 31", "FIX"),
                ("For 2026", "January 1 through March 31, 2025", "FIX"),
                ("", "January 1 through March 31", "FIX")):
            self.row["body"] = f"{header}\n1. Signed disposal register for {date}."
            self.make_receipt()
            self.assertEqual(self.outcome(), expected)
        self.row["body"] = "For the 2026 file set\n1. Signed disposal register for the March 31 release."
        self.detail["from"] = self.detail["through"]
        self.make_receipt()
        self.assertEqual(self.outcome(), "SEND")

    def test_intervening_reply_requires_its_own_lesson(self):
        agency = self.data["agencies"]["city"]
        agency["messages"].extend([dict(type="received", cite="INBOX:9"), dict(type="received", cite="INBOX:10")])
        self.data["strategy"]["lessons"]["city"]["INBOX:10"] = ["Latest", "Open", "Next"]
        self.assertTrue(gate.gaps(self.data, "city"))
        self.data["strategy"]["lessons"]["city"]["INBOX:9"] = ["First", "Open", "Next"]
        self.assertFalse(gate.gaps(self.data, "city"))
        agency["messages"].insert(0, dict(type="received", cite="INBOX:11"))
        self.assertTrue(gate.gaps(self.data, "city"))

    def test_changed_coverage_or_unread_strategy_withholds_approval(self):
        self.file()
        gate.require_clear(self.project, [self.row])
        self.path.unlink()
        with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_review_required"):
            gate.require_clear(self.project, [self.row])
        self.path.write_text(STRATEGY, encoding="utf-8")
        self.path.chmod(0o600)
        self.catalog["mail"]["c" * 64][0]["text"] += " Correction."
        self.save()
        with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_review_required"):
            gate.require_clear(self.project, [self.row])
        self.data["strategy"]["lessons"].clear()
        self.assertEqual(self.outcome(), "HOLD")

    def test_own_strategy_changes_invalidate_the_receipt(self):
        self.file()
        question = "Does the retention schedule match actual removals?"
        for page in (STRATEGY + "- `city@INBOX:10` New reply. | No register yet. | Ask for the dated register.\n",
                     STRATEGY + fixture.comparison("city", cite="F1 p.1", name="second", day="2026-03-02"),
                     STRATEGY.replace(question, "Which dates show when files were removed?"),
                     STRATEGY.replace(question, question + " [HOLD] Await the promised register."),
                     STRATEGY.replace(question, question + " [FIRST-CONTACT EXCEPTION] Confirm the register first."),
                     STRATEGY.replace(question, question + " [FIRST-CONTACT WEEK 2026-03-01] Confirm the register first."),
                     STRATEGY + "- [VENDOR] `city` unknown | - | NO RECORDS\n",
                     STRATEGY + f"- [SUPERSEDED] `{self.row['id']}@r0` Later letter sent.\n"):
            with self.subTest(page=page):
                self.path.write_text(page)
                model = ledger.model(self.project)
                self.assertNotIn("reviewer", model["reviews"][self.row["id"]])
                with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_review_required"):
                    gate.require_clear(self.project, [self.row])
        self.assertEqual(aq.load_queue(self.project), [self.row])

    def test_legacy_whole_page_receipt_is_only_valid_for_unchanged_sources(self):
        subject = {k: self.row[k] for k in ("id", "kind", "agency_id", "request_id", "body", "evidence")}
        self.receipt["basis"] = ledger.digest([self.data["agencies"]["city"]["coverage"],
                                               ledger.digest(STRATEGY), "city", subject])
        self.file()
        model = ledger.model(self.project)
        self.assertTrue(gate.eligible(model, self.row))
        gate.require_clear(self.project, [self.row])
        self.assertFalse(gate.eligible(model, dict(self.row, body=BODY + "!")))
        self.path.write_text(STRATEGY + "\n")
        self.assertFalse(gate.eligible(ledger.model(self.project), self.row))
        with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_review_required"):
            gate.require_clear(self.project, [self.row])

    def test_hold_on_one_question_survives_full_coverage_and_independent_send(self):
        strategy = STRATEGY.replace("Does the retention schedule match actual removals?",
                                    "Which signed disposal register lists district notebooks?")
        sibling = ("- `city/cost` Which quarterly invoices show subscription charges?\n"
                   + fixture.comparison("city", "cost", cite="INBOX:8", name="charges", day="2026-03-02"))
        held = strategy.replace("notebooks?", "notebooks? [HOLD] Await a promised reply.")
        for text in (sibling + held, held + sibling):
            self.path.write_text(text)
            self.data = gate.drafting_data(self.project)
            self.assertEqual(gate.gaps(self.data, "city"), [])
            self.assertTrue(gate.automatic(self.data, "city", "1. Quarterly invoices for subscription charges."))
            self.assertFalse(gate.automatic(self.data, "city", BODY))
            self.make_receipt()
            self.file()
            self.assertEqual(self.outcome(), "HOLD")
            with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_review_required"):
                gate.require_clear(self.project, [self.row])
            model = ledger.model(self.project)
            self.assertIn("question is on hold", assessment(model, self.row))
            html = panel(model, "city")
            self.assertNotIn("Await a promised reply", html)
            self.assertIn("subscription charges?", html.split("Questions on hold")[0])
            self.assertIn("district notebooks?", html.split("Questions on hold")[1])
        self.path.write_text(strategy + sibling)
        self.data = gate.drafting_data(self.project)
        self.assertTrue(gate.automatic(self.data, "city", BODY))
        self.assertEqual(self.outcome(), "HOLD")  # The earlier review has a different strategy.
        self.make_receipt()
        self.file()
        gate.require_clear(self.project, [self.row])

    def test_held_only_office_has_no_drafting_topics(self):
        self.path.write_text(STRATEGY.replace("removals?", "removals? [HOLD]"))
        data = gate.drafting_data(self.project)
        self.assertTrue(gate.gaps(data, "city"))
        self.assertFalse(gate.gaps(data, "park"))
        self.assertFalse(gate.automatic(data, "city", "1. The retention schedule for actual removals."))
        sink = io.StringIO()
        with mock.patch.object(sys, "argv", ["gate", "--project", str(self.project), "--agency", "city"]), \
                mock.patch("sys.stdout", sink):
            gate.main()
        doc = json.loads(sink.getvalue())
        self.assertEqual((doc["questions"], doc["holds"]), ([], ["timing"]))
        with self.assertRaises(ValueError):
            gate.strategy(self.path.read_text() + "- `city/timing` A different open topic?\n")

    def test_held_question_does_not_clear_under_a_different_label(self):
        self.path.write_text(STRATEGY + "- `city/proof` Which signed disposal register lists district notebooks? [HOLD]\n")
        self.data = gate.drafting_data(self.project)
        self.make_receipt()
        self.file()
        self.assertEqual(self.outcome(), "HOLD")
        self.assertFalse(gate.eligible(ledger.model(self.project), self.row))
        with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_review_required"):
            gate.require_clear(self.project, [self.row])
        # Naming a held question is sufficient even without a lexical match.
        self.path.write_text(STRATEGY + "- `city/proof` Which quarterly invoices show subscription charges? [HOLD]\n")
        self.data = gate.drafting_data(self.project)
        self.make_receipt()
        self.assertFalse(self.packet["items"][0]["paused"])
        self.assertEqual(self.outcome(), "SEND")
        self.detail["question"] = "proof"
        self.make_receipt()
        self.assertEqual(self.outcome(), "HOLD")

    def test_partial_receipt_affects_only_its_office_and_unclassified_mail_blocks(self):
        self.file()
        self.receipts.append(dict(self.receipts[-1], uid=12, sha256="e" * 64))
        self.sync["messages"] += 1
        self.sync["folders"][1]["messages"] += 1
        self.save()
        self.assertFalse(gate.eligible(ledger.model(self.project), self.row))
        self.catalog["unresolved"] = {"e" * 64: ["park"]}
        self.save()
        data = ledger.model(self.project)
        self.assertTrue(gate.eligible(data, self.row))
        self.assertTrue(ledger.gaps(data, "park"))
        self.assertFalse(ledger.gaps(data, "city"))

    def test_writer_rechecks_without_touching_history_or_loading_the_queue_under_lock(self):
        claims = {"sub": "example", "email": "reader@example.test", "iat": 123, "token_sha256": "a" * 64}
        def click(body):
            return aq.edit_and_click_approve(self.project, self.row["id"], "Reader", body, claims, expected_revision=0)
        with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_review_required"):
            click(BODY)
        self.file()
        with self.assertRaisesRegex(aq.ApprovalQueueError, "approve_unsaved_text"):
            click(BODY + ".")
        self.assertEqual(aq.load_queue(self.project), [self.row])
        with mock.patch.object(aq, "load_queue", side_effect=AssertionError):
            self.assertEqual(click(BODY)["status"], "approved")
        self.assertEqual(click(BODY)["status"], "approved")  # replay

    def test_review_packet_has_only_local_locators_and_digests(self):
        sink = io.StringIO()
        with mock.patch.object(sys, "argv", ["gate", "--project", str(self.project), "--agency", "city",
                                            "--id", self.row["id"]]), mock.patch("sys.stdout", sink):
            gate.main()
        doc = json.loads(sink.getvalue())
        self.assertEqual(doc["basis"], self.packet["basis"])
        self.assertEqual(doc["verdict"], "HOLD")
        self.assertNotIn("internal page fact", sink.getvalue())
        self.assertNotIn("notebooks", sink.getvalue())

    def test_connected_drafter_requires_coverage_and_strategy_first(self):
        self.assertIn({"item_text": "Inspection log\nand photographs", "state": "produced"},
                      case_builder._asks(self.project, "city"))
        self.path.write_text("- \x60city/timing\x60 Is this still open?\n")
        with self.assertRaisesRegex(case_builder.CaseError, "ask_history_incomplete"):
            case_builder._asks(self.project, "city")  # unassessed reply
        with self.assertRaisesRegex(case_builder.CaseError, "ask_history_incomplete"):
            case_builder._asks(self.project, "park")  # no open question

    def test_new_letter_import_needs_the_current_office_brief(self):
        from campaign_tool.records import draft_import
        from tests.records.test_draft_import import document
        path = self.project / "draft.json"
        doc = dict(document(), agency_id="city")
        ref = claim("city#retention")
        for citations in ([], [claim("park#retention")], [ref, ref], [dict(ref, as_of="2026-03-11")],
                          [dict(ref, locator="item 1")], [dict(ref, verification="unverified")]):
            fixture.write(path, dict(doc, citations=citations))
            with self.subTest(citations=citations), self.assertRaisesRegex(aq.ApprovalQueueError, "meeting_claim_required"):
                draft_import.import_draft(self.project, path, apply=True)
        fixture.write(path, dict(doc, citations=[*doc["citations"], ref]))
        self.assertEqual(draft_import.import_draft(self.project, path)["action"], "would_queue")
        fixture.write(path, dict(doc, citations=[*doc["citations"], ref], body=doc["body"] + "\nFor the Flock system."))
        with self.assertRaisesRegex(aq.ApprovalQueueError, "vendor_mismatch"):
            draft_import.import_draft(self.project, path)
        self.path.write_text(STRATEGY + "- [VENDOR] `city` flock | Flock Safety | F1 p.1\n")
        self.assertEqual(draft_import.import_draft(self.project, path)["action"], "would_queue")
        self.path.write_text("- `park/timing` Which dates are missing?\n")
        with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_history_incomplete"):
            draft_import.import_draft(self.project, path, apply=True)
        self.assertEqual(aq.load_queue(self.project), [self.row])

    def test_new_letter_keeps_private_citations_with_the_right_item_and_reader(self):
        from campaign_tool.records import draft_import
        from tests.records.test_draft_import import document
        path = self.project / "letter.json"
        body = BODY + "\n2. The signed destruction orders for the same period."
        page = STRATEGY + fixture.comparison("city", "timing", name="order", cite="INBOX:8", day="2026-03-02")
        self.path.write_text(page)
        doc = dict(document(), agency_id="city", body=body, citations=[claim("city#retention", "1")])
        fixture.write(path, doc)
        with self.assertRaisesRegex(aq.ApprovalQueueError, "meeting_claim_required"):
            draft_import.import_draft(self.project, path, apply=True)
        doc["citations"].append(claim("city#order", "2", "2026-03-02"))
        fixture.write(path, doc)
        added = draft_import.import_draft(self.project, path, apply=True)
        self.row = next(row for row in aq.load_queue(self.project) if row["id"] == added["id"])
        self.assertEqual(self.row["body"], body)
        self.data = gate.drafting_data(self.project)
        self.make_receipt()
        self.receipt["asks"].append(dict(self.detail, number="2", record="destruction orders"))
        self.assertEqual(self.outcome(), "FIX")
        self.receipt["asks"][1]["claims"] = ["city#order"]
        self.assertEqual(self.outcome(), "SEND")
        self.row["body"] += " See city#order."
        self.assertEqual(self._recheck()["verdict"], "FIX")

    def _first(self, days=7, age=2):
        from tests.records.test_draft_import import document
        end = self.now.date() - timedelta(days=age)
        start = end - timedelta(days=days - 1)
        cycle = end - timedelta(days=364)
        text = (f"1. An existing redacted access or search-log export from {start} through {end}.\n"
                f"2. One completed access audit report from {cycle} through {end}.")
        self.row.update(agency_id="park", body=text, evidence={"envelope": document()["envelope"]})
        page = (STRATEGY + "- `park/use` What does a redacted access or search-log export show?\n"
                "- `park/review` Which completed audit report documents review?\n"
                + fixture.comparison("park", "use,review", name="access", day="2026-03-02")
                + "- [VENDOR] `park` unknown | - | NO RECORDS\n")
        self.path.write_text(page)
        self.data["strategy"] = gate.strategy(page)
        self.make_receipt()
        self.receipt["asks"] = [
            {**self.detail, "question": question, "custodian": "Park", "record": record,
             "number": str(i), "from": str(first), "through": str(end), "claims": ["park#access"]}
            for i, (question, record, first) in enumerate(
                [("use", "search-log export", start), ("review", "audit report", cycle)], 1)]

    def _recheck(self):
        self.receipt["basis"] = gate.packet(self.data, self.row)["basis"]
        return gate.check(self.data, self.row, self.receipt, self.now)

    def test_first_contact_is_office_wide_and_requires_one_verified_desk(self):
        self.assertNotIn("first_contact", self.packet)
        self._first()
        self.assertEqual(self.outcome(), "SEND")
        self.assertFalse(self.packet["first_contact"]["problems"])
        self.assertNotIn("@", json.dumps(self.packet))
        self.data["reviews"] = {self.row["id"]: self._recheck()}
        self.assertTrue(gate.eligible(self.data, self.row))
        self.data["reviews"][self.row["id"]].pop("first_contact")
        self.assertFalse(gate.eligible(self.data, self.row))
        env = self.row["evidence"]["envelope"]
        for envelope in (None, dict(env, thread_item_id="a" * 64), dict(env, to=[env["to"], "a@b.example"]),
                         dict(env, recipient_basis=dict(env["recipient_basis"], checked=False))):
            with self.subTest(envelope=envelope):
                self.row["evidence"] = {"envelope": envelope}
                review = self._recheck()
                self.assertEqual(review["verdict"], "FIX")
                self.data["reviews"][self.row["id"]] = review
                self.assertIn("verified records desk", assessment(self.data, self.row))
        self.row.update(agency_id="city", request_id="unrelated")
        self.assertNotIn("first_contact", gate.packet(self.data, self.row))

    def test_first_contact_needs_both_lead_records_even_with_a_favorable_review(self):
        for source, change in (("existing redacted", "existing unredacted"),
                               ("An existing", "Please create a new"),
                               ("An existing", "Do not redact the existing"),
                               ("An existing", "Do not include an existing"),
                               ("An existing", "Administrative fields only from an existing"),
                               ("access or search-log export", "sharing list entry"),
                               ("completed access audit report", "audit guide"),
                               ("One completed", "One proposed"),
                               ("One completed", "Do not provide a completed")):
            with self.subTest(change=change):
                self._first()
                self.row["body"] = self.row["body"].replace(source, change)
                for item in self.receipt["asks"]:
                    if item["record"] in source:
                        item["record"] = change
                review = self._recheck()
                self.assertFalse(any(i["problems"] for i in review["items"]))
                self.assertTrue(review["first_contact"]["problems"])
                self.assertEqual(review["verdict"], "FIX")
        for days, age in ((8, 1), (7, 0), (7, 42)):
            self._first(days, age)
            self.assertEqual(self.outcome(), "FIX")
        self._first()
        self.row["body"] += "\n3. The sharing list for the same period."
        self.receipt["asks"].append(dict(self.receipt["asks"][1], number="3", record="sharing list"))
        self.assertEqual(self._recheck()["verdict"], "FIX")
        self.assertTrue(gate.check(self.data, self.row, None)["first_contact"]["problems"])

    def test_evening_check_cannot_include_the_unfinished_local_day(self):
        # The same check is December 13 in UTC but still December 12 in the office.
        for stamp in ("2026-12-13T04:22:00.175Z", "2026-12-12T20:22:00.175-08:00"):
            weeks = list(gate.recent_weeks({"synced": stamp}))
            self.assertEqual((str(weeks[0][1]), str(weeks[-1][0])), ("2026-12-11", "2026-11-11"))
            self.assertEqual(len(weeks), 25)

    def test_documented_earlier_week_changes_only_the_log_dates_for_that_question(self):
        # The newest logs may already be public. The note permits one earlier week,
        # not any other period or less careful redaction.
        self._first(age=35)
        start = self.receipt["asks"][0]["from"]
        reason = "Newer logs are already in the public download."
        marker = f" [FIRST-CONTACT WEEK {start}] "
        page = self.path.read_text().replace("show?", "show?" + marker + reason)
        self.assertEqual(self.outcome(), "FIX")
        self.data["strategy"] = gate.strategy(page)
        self.assertEqual(self._recheck()["verdict"], "SEND")
        self.assertEqual(gate.packet(self.data, self.row)["first_contact"], {"problems": [], "exceptions": {"1": ["use"]}})
        self.assertNotIn(reason, json.dumps(self.data["strategy"]))
        self.receipt["asks"][0]["question"] = "review"
        self.assertEqual(self.outcome(), "FIX")
        self.receipt["asks"][0]["question"] = "use"
        for source, replacement in (("redacted", "unredacted"), ("completed", "proposed")):
            with mock.patch.dict(self.row, body=self.row["body"].replace(source, replacement)):
                self.assertEqual(self._recheck()["verdict"], "FIX")
        self.data["strategy"] = gate.strategy(page.replace(reason, ""))
        self.assertEqual(self._recheck()["verdict"], "FIX")
        self._first(age=36)
        self.data["strategy"] = gate.strategy(page)
        self.assertEqual(self._recheck()["verdict"], "FIX")

    def test_first_contact_exception_is_private_specific_and_cannot_override_holds(self):
        self._first()
        self.row.update(body=BODY)
        self.receipt["asks"] = [dict(self.detail, question="register", custodian="Park", claims=["park#register"])]
        question = (STRATEGY + fixture.comparison("park", "register", name="register", day="2026-03-02")
                    + "- `park/register` Which signed disposal register covers district notebooks?")
        marker = " [FIRST-CONTACT EXCEPTION] "
        reason = "The district only maintains the inventory and operates no cameras."
        self.row["evidence"]["why"] = marker + reason
        for text in (question, question + marker, question + marker + "OK",
                     question + "\n- `park/land` Who holds the land agreement?" + marker + reason):
            self.data["strategy"] = gate.strategy(text)
            self.assertEqual(self._recheck()["verdict"], "FIX")
        self.data["strategy"] = gate.strategy(question + marker + reason)
        checked = self._recheck()
        self.assertEqual(checked["verdict"], "SEND")
        self.assertNotIn(reason, json.dumps(checked))
        self.receipt["asks"][0].update(question="timing")
        self.assertEqual(self.outcome(), "FIX")
        self.receipt["asks"][0].update(question="register")
        self.data["strategy"] = gate.strategy(question + marker + reason + " [HOLD]")
        self.assertEqual(self._recheck()["verdict"], "HOLD")

    def test_first_contact_bad_intake_stops_before_queue_write(self):
        from campaign_tool.records import draft_import
        from tests.records.test_draft_import import document
        self._first()
        path = self.project / "draft.json"
        before = aq.load_queue(self.project)
        for body in (BODY, "Please supply the sharing list.", "1. One.\n3. Three.",
                     self.row["body"].replace(self.receipt["asks"][0]["from"], "2014-01-01")):
            fixture.write(path, dict(document(), agency_id="park", body=body))
            with self.assertRaisesRegex(aq.ApprovalQueueError, "first_contact_required"):
                draft_import.import_draft(self.project, path, apply=True)
        self.assertEqual(aq.load_queue(self.project), before)
        citations = [claim("park#access", str(n), "2026-03-02") for n in (1, 2)]
        fixture.write(path, dict(document(), agency_id="park", body=self.row["body"], citations=citations))
        self.assertEqual(draft_import.import_draft(self.project, path)["action"], "would_queue")
        added = draft_import.import_draft(self.project, path, apply=True)
        self.row = next(row for row in aq.load_queue(self.project) if row["id"] == added["id"])
        self._recheck()
        self.file()
        self.assertTrue(gate.eligible(ledger.model(self.project), self.row))
        gate.require_clear(self.project, [self.row])
        self.sync.update(time_utc=(self.now + timedelta(days=31)).isoformat())
        self.save()
        after = gate.evaluated(self.project, [self.row], self.now + timedelta(days=31))
        self.assertEqual(after["reviews"][self.row["id"]]["verdict"], "FIX")

    def test_first_contact_drafter_outputs_a_private_preview_until_desk_is_verified(self):
        from campaign_tool.records import first_request
        from tests.records.test_first_request import SLO_CSV
        self._first()
        self.assertFalse(gate.automatic(self.data, "park", "Which maintenance dates are missing?"))
        args = ["--queue", str(self.project), "--agency", "park", "--agency-name", "Park",
                "--policies", str(SLO_CSV), "--window-start", self.receipt["asks"][0]["from"],
                "--window-end", self.receipt["asks"][0]["through"], "--basis", "local act", "--all-items"]
        before = aq.load_queue(self.project)
        with mock.patch("sys.stdout", io.StringIO()) as output, mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertNotEqual(first_request.main(args), 0)
            self.assertIn("draft-import", err.getvalue())
        self.assertEqual(aq.load_queue(self.project), before)
        body = output.getvalue()
        one, two = ledger.numbered(body)
        self.assertIn("redacted access or search-log export", one["text"])
        self.assertIn("images", one["text"])
        self.assertIn("completed access audit report", two["text"])
        self.assertIn(self.receipt["asks"][1]["from"], two["text"])
        self.assertNotIn("sharing", body)
        self.assertNotIn("every recorded field", body)
        self.assertNotIn("What does", body)
        self.row["body"] = body
        self.assertEqual(self._recheck()["verdict"], "SEND")
        args[9] = str(self.now.date() - timedelta(days=120))
        with mock.patch("sys.stdout", io.StringIO()) as output, mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(first_request.main(args), 2)
            self.assertFalse(output.getvalue())

    def test_incomplete_office_skipped_before_rendering_replies_and_reminders(self):
        from campaign_tool.records import followup_clock as clock
        from tests.records.test_approval_drafts import item, received
        from tests.records.test_followup_clock import doc, row
        self.catalog["covered"] = ["park"]
        self.catalog["submissions"] = [dict(agency="park", request="X", date="2026-03-01",
                                            cite="Docket p.1", text="1. Tree maintenance records")]
        self.save()
        self.path.write_text(STRATEGY + "".join(f"- `park/gap-{i}` {q}\n" for i, q in enumerate(fixture.EXTENSION))
                             + fixture.comparison("park", "gap-0,gap-1,gap-2", name="gap", day="2026-03-02"))
        items = received([item(n, kind="extension", agency=key) for n, key in enumerate(("city", "park", None))])
        with mock.patch.object(aq.draft_templates, "render", wraps=aq.draft_templates.render) as render:
            self.assertEqual(aq._received_summary(self.project, items, "run-1", write=True), (1, 0, 2))
            self.assertEqual(render.call_count, 1)
            self.assertEqual(render.call_args.args[0]["agency_id"], "park")
        run = self.project / "run-outputs" / "run-1"
        run.mkdir(parents=True)
        fixture.write(run / clock.REGISTER_NAME, doc([row(agency="city")]))
        fixture.write(self.project / clock.SETTINGS_FILE,
                      {"schema": clock.SETTINGS_SCHEMA, "agencies": {"city": {"autonomy": "draft"}}})
        with mock.patch.object(clock, "_render", side_effect=AssertionError):
            self.assertEqual(clock.queue_followups(self.project, "run-1")["skipped_history_incomplete"], 1)

    def test_queued_first_request_needs_strategy_before_rendering(self):
        from campaign_tool.records import first_request
        from tests.records.test_first_request import SLO_CSV
        self.path.rename(self.root / "unavailable")
        args = ["--queue", str(self.project), "--agency", "city", "--agency-name", "City",
                "--policies", str(SLO_CSV), "--window-start", "2026-01-01", "--basis", "local act"]
        with mock.patch.object(first_request, "draft", side_effect=AssertionError), mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(first_request.main(args), 2)
            self.assertIn("ask_history_incomplete", err.getvalue())
        self.assertEqual(aq.load_queue(self.project), [self.row])

    def _brief(self, questions, earlier=None):
        topics = ",".join(f"test-{i}" for i in range(len(questions)))
        claims = fixture.comparison("city", topics, cite="F1 p.1", name="test", day="2026-03-02") if topics else ""
        self.path.write_text(STRATEGY + claims + "".join(
            f"- `city/test-{i}` {question}\n" for i, question in enumerate(questions)))
        self.catalog["submissions"] = [] if not earlier else [
            dict(agency="city", request="other", date="2026-04-12", cite="Other docket", text=earlier)]
        self.save()
        data = gate.drafting_data(self.project)
        self.assertEqual(gate.gaps(data, "city"), [])

    def test_first_request_selects_only_new_relevant_items(self):
        from campaign_tool.records import first_request
        from tests.records.test_first_request import SLO_CSV
        args = ["--queue", str(self.project), "--agency", "city", "--agency-name", "City",
                "--policies", str(SLO_CSV), "--window-start", "2026-01-01", "--window-end", "2026-03-31",
                "--basis", "local act"]
        # One relevant item was already produced. A separate prior letter covers the remaining item.
        self.catalog["mail"]["a" * 64][0]["text"] = "4. The data-sharing list (outbound and inbound)."
        self.csv("REQUEST-ANSWERS.csv", [dict(self.answer, subject="Sharing")])
        questions = ["Which native access audit log export records actual use?",
                     "Which outbound and inbound sharing list did the office authorize?"]
        earlier = "1. A native access/search/audit-log export with every recorded field, for the longest period held."
        for purpose, prior in ((questions, earlier), ([], None)):
            self._brief(purpose, prior)
            with mock.patch("sys.stdout", io.StringIO()) as output, mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(first_request.main(args), 2)
                self.assertFalse(output.getvalue())
            self.assertEqual(aq.load_queue(self.project), [self.row])
        self._brief(questions)
        with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(first_request.main(args), 0)
        added, = [r for r in aq.load_queue(self.project) if r["kind"] == "first-request"]
        self.assertEqual(added["evidence"]["items"], ["native_log_export"])
        self.assertIn("2026-01-01 through 2026-03-31", added["body"])
        self.assertNotIn("longest period", added["body"])
        self.assertNotIn(questions[0], added["body"])

    def test_received_reply_checks_each_proposed_question_before_queueing(self):
        from tests.records.test_approval_drafts import item, received
        doc = received([item(kind="extension", agency="city")])
        questions = fixture.EXTENSION
        earlier = "8. Whether there is a written statement of the basis for the extension, and if so a copy of it."

        def run():
            return aq._received_summary(self.project, doc, "run-1", write=True)

        for purpose, prior in ((questions, earlier), (questions[:-1], None)):
            self._brief(purpose, prior)
            self.assertEqual(run(), (0, 0, 1))
            self.assertEqual(aq.load_queue(self.project), [self.row])
        self.catalog["holdings"] = {"city": [dict(text="Written statement of basis for extension", cite="File p.7")]}
        self._brief(questions)
        self.assertEqual(run(), (0, 0, 1))
        del self.catalog["holdings"]
        self._brief(questions)
        self.assertEqual(run(), (1, 0, 0))
        self.assertEqual(run(), (0, 1, 0))

    def test_clock_checks_prior_reminder_and_current_strategy(self):
        from campaign_tool.records import followup_clock as clock
        from tests.records.test_followup_clock import doc, row
        request = row(agency="city", request="B", name="City")
        self.catalog["mail"]["b" * 64][0].update(request="B", date=request["request_date"],
                                                 text="1. " + request["asked"])
        self.csv("REQUEST-ANSWERS.csv", [self.answer, dict(self.answer, request="B", round="Later", item="1",
                 subject=request["asked"], answer_id="R2", answer_type="Response outstanding", anchor_id="", position="")])
        register = doc([request])
        root = self.project / "run-outputs" / "run-1"
        root.mkdir(parents=True)
        fixture.write(root / clock.REGISTER_NAME, register)
        fixture.write(self.project / clock.SETTINGS_FILE,
                      {"schema": clock.SETTINGS_SCHEMA, "agencies": {"city": {"autonomy": "draft"}}})
        plan, = clock.plan(register, clock.load_settings(self.project), [], as_of=register["as_of"])
        body, _ = clock._render(plan, register, "run-1")
        questions = ["What written determination did the custodian send?"]
        for purpose, prior in ((questions, body), ([], None)):
            self._brief(purpose, prior)
            self.assertEqual(clock.queue_followups(self.project, "run-1")["created"], 0)
            self.assertEqual(aq.load_queue(self.project), [self.row])
        self.catalog["holdings"] = {"city": [dict(text=request["asked"], cite="File p.9")]}
        self._brief(questions)
        self.assertEqual(clock.queue_followups(self.project, "run-1")["created"], 0)
        del self.catalog["holdings"]
        self._brief(questions)
        self.assertEqual(clock.queue_followups(self.project, "run-1")["created"], 1)
        self.assertEqual(clock.queue_followups(self.project, "run-1")["existing"], 1)


class CurrentSource(Apply):
    def setUp(self):
        # Exercise real evidence here, independent of downstream fixture verdicts.
        source = Review()
        self.addCleanup(source.doCleanups)
        source.setUp()
        source.file()
        self.source = source
        self.live = source.project
        self.tmp = self.live.parent
        self.pid = aq._project_id(self.live)
        self.root = self.tmp / "root"
        self.j = self.tmp / "journal"
        for p in [self.root, self.j]:
            p.mkdir(mode=0o700)
        self.addCleanup(unlock, self.root)
        run = self.live / "run-outputs" / RUN
        run.mkdir(parents=True)
        (run / "text-state.json").write_text("{}")
        self.signer = Signer()
        self.addCleanup(self.signer.close)
        self.enterContext(self.signer.trust())
        self.pending_id = source.row["id"]
        self.make_export()
        self.up()

    def _review(self):
        self.assertIn("City", self.get("/asks"))
        self.assertIn("Sent:5#4", self.get("/asks?agency=city"))
        ident = self.pending_id
        page = self.get("/review?id=" + ident)
        for phrase in ("Ready for your review", "Draft check · SEND", "Independent review test-1", "Sent:5#4", "INBOX:8",
                       'id="approval-payload"', 'formaction="/approvals/approve"'):
            self.assertIn(phrase, page)
        # AGE-3184 copy check: the letter's checks and the office history beside it read in plain words; the codes
        # above sit only in their closed Technical details and Review details boxes.
        parts = re.findall(r'<section class="asks[^"]*".*?</section>', page, re.S)
        self.assertEqual(len(parts), 2)
        for part in parts:
            self.assertEqual(banned_words(part), [])
        self.assertEqual(banned_words(self.get("/asks?agency=city")), [])
        fields = self.approve_fields(ident)
        signature = self.sign(self.exported("queue.json", ident))
        self.assertEqual(self.decide("/approvals/approve", id=ident, signature=signature, **fields)[0], 303)
        self.assertEqual(self.row(ident)["status"], "pending")

    def test_unchanged_ordinary_signed_decision(self):
        self._review()
        self.assertEqual(self.apply(), ["APPLIED"])
        self.assertEqual(self.row(self.pending_id)["status"], "approved")

    def test_another_offices_reply_lesson_does_not_void_a_reading(self):
        lesson = "- `park@INBOX:12` Response arrived. | Final dates missing. | Ask for the calendar.\n"
        other = f"- [SUPERSEDED] `{'e' * 64}@r0` Different letter.\n"
        for order, page in enumerate((lesson + STRATEGY, other + STRATEGY + lesson)):
            with self.subTest(order=order):
                self.source.path.write_text(page)
                model = ledger.model(self.live)
                self.assertTrue(gate.eligible(model, self.source.row))
                self.assertNotIn("Response arrived", json.dumps(model))
                self.assertEqual(aq.load_queue(self.live), [self.source.row])
        self._refresh()
        self.assertIn('id="approval-payload"', self.get("/approve?id=" + self.pending_id))
        self._review()
        self.assertEqual(self.apply(), ["APPLIED"])
        self.assertEqual(self.row(self.pending_id)["status"], "approved")

    def test_superseded_revision_is_history_even_with_send_and_other_replies(self):
        old, other = [aq.add_draft(self.live, item_id=source, agency_id="city", request_id="A",
                                   kind="reply-extension", source_run_id=RUN, body=BODY, evidence={})
                      for source in ("extension", "separate-reply")]
        self.source.path.write_text(STRATEGY + f"- [SUPERSEDED] `{old['id']}@r0` Later letter sent.\n")
        data = gate.drafting_data(self.live)

        def receipt(row):
            return dict(self.source.receipt, basis=gate.basis(data, row, "city"))

        for row in (self.source.row, old, other, dict(old, revision=1)):
            reading = gate.check(data, row, receipt(row))
            self.assertEqual(reading["verdict"], "HOLD" if row == old else "SEND")
        fixture.write(self.source.root / "draft-reviews.json",
                      {r["id"]: receipt(r) for r in (other, old, self.source.row)})
        saved = aq.load_queue(self.live)
        with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_review_required"):
            gate.require_clear(self.live, [old])
        gate.require_clear(self.live, [other])
        self._refresh()
        page = self.get("/approve")
        self.assertIn("1 of 2", page)
        for first, second in ((other["id"], self.pending_id), (self.pending_id, other["id"])):
            card = self.get("/approve?id=" + first)
            self.assertIn('/approve?id=' + second + '">Skip', card)
            self.assertIn('/review?id=' + first, card)
            self.assertIn('id="approval-payload"', card)
        self.assertNotIn("/approve?id=" + old["id"], page)
        # AGE-4824: the held letter is named on Approve with its reason and a link to it, never offered. AGE-3184
        # census 12-18: when later letters replaced every held draft, the reason is the one line, without a count.
        self.assertIn('<a href="/review?id=%s">' % old["id"], page)
        self.assertIn("A later letter replaced a draft, so there is nothing to do: ", page)
        self.assertNotIn("on hold", page.split('id="content"', 1)[1].split("<details", 1)[0])
        self.get("/approve?id=" + old["id"], 404)
        home = self.get("/")
        self.assertIn("/approve?id=" + other["id"], home)
        self.assertNotIn("/approve?id=" + old["id"], home)
        oversight = self.get("/oversight")
        self.assertIn(other["id"][:12], oversight)
        self.assertNotIn(old["id"][:12], oversight)
        self.assertIn(old["id"], self.get("/drafts?state=pending"))
        page = self.get("/review?id=" + old["id"])
        for phrase in ("Draft check · HOLD", "A later letter replaced this draft", "INBOX:8"):
            self.assertIn(phrase, page)
        # AGE-4824: the status line never says "Waiting for you." over a held letter. AGE-3184 census 12-17: a replaced
        # draft never goes out, so its status line says so and asks nothing ("Not ready to approve yet" read as "wait",
        # and "Keep it in history" as a task); the box below only names the case, so the sentence is said once.
        status = page.split('<p role="status">', 1)[1].split("</p>", 1)[0]
        self.assertEqual(status, "A later letter replaced this draft. Nothing to do.")
        self.assertEqual(page.count("A later letter replaced this draft"), 1)
        self.assertIn("<h2>Replaced by a later letter</h2>", page)
        for phrase in ("Waiting for you.", "Not ready to approve yet", "Draft on hold", "Keep it in history"):
            self.assertNotIn(phrase, page)
        # Approve and Home name it (held_mail), never as something to keep or check. AGE-3184 census 12-18: it is the
        # only held draft, so both say the one replaced line, ending with its link.
        for path in ("/approve", "/"):
            self.assertIn('A later letter replaced a draft, so there is nothing to do: <a href="/review?id=%s">City</a>'
                          '</p>' % old["id"], self.get(path))
        # Live 12-17: with no reading for this revision the gate adds "An independent reader needs to check this draft
        # and its sources." It does not apply to a letter that will not go out: it stays in the closed details only.
        fixture.write(self.source.root / "draft-reviews.json", {r["id"]: receipt(r) for r in (other, self.source.row)})
        self._refresh(RUN + "-unread")
        page = self.get("/review?id=" + old["id"])
        self.assertEqual(page.split('<p role="status">', 1)[1].split("</p>", 1)[0],
                         "A later letter replaced this draft. Nothing to do.")
        box = page.split('<section class="asks ask-gate">', 1)[1].split("</section>", 1)[0]
        self.assertIn("An independent reader needs to check this draft", box.split("<summary>Review details</summary>")[1])
        self.assertNotIn("An independent reader", box.split("<details")[0])
        # Nearest allowed: a letter that is not replaced keeps its own status line (a held one: see the tests below).
        ready = self.get("/review?id=" + other["id"])
        self.assertIn('<p role="status">Waiting for you.', ready)
        self.assertNotIn("Ready for your review", page)
        self.assertNotIn('id="approval-payload"', page)
        self.assertEqual(self.decide("/approvals/approve", id=old["id"], signature="unused")[0], 409)
        self.assertEqual(self.lines(), [])
        self.assertEqual(aq.load_queue(self.live), saved)

    def _refresh(self, run=RUN + "-next"):
        folder = self.live / "run-outputs" / run
        folder.mkdir()
        (folder / "text-state.json").write_text("{}")
        self.make_export(run)

    def test_held_drafts_are_findable_without_an_approval_handoff(self):
        ready = self.get("/approve")
        self.assertIn("1 of 1", ready)
        self.assertNotIn("Nothing to approve", ready)  # nearest allowed: a letter to approve is shown, no such line
        self.source.make_receipt("FIX")
        self.source.file()
        self._refresh()
        # AGE-3184 live 12-17: with every letter on hold Approve read "Approve" then "N drafts are on hold:". It says
        # first that there is nothing to approve, with the held list (the same as Home's) right under it in one box.
        page = self.get("/approve")
        self.assertIn('<section class="task"><h2>Nothing to approve</h2>', page)
        box = page.split('<section class="task">', 1)[1]
        self.assertTrue(box.startswith('<h2>Nothing to approve</h2><section class="held-letters" role="status"><p>1 '
                                       'draft is on hold:</p><ul class="named"><li><a href="/review?id=%s">City</a>' % self.pending_id),
                        box[:300])
        self.assertEqual(banned_words(box.split("</section></section>", 1)[0]), [])
        for path in ("/approve", "/"):
            page = self.get(path)
            self.assertNotIn("All caught up", page)
            self.assertNotIn("/approve?id=" + self.pending_id, page)
            # AGE-4824: the held letter itself, by office, with what it needs: not the list of every undecided draft.
            self.assertIn('<li><a href="/review?id=%s">City</a>: The letter needs changes. Open it to see what to '
                          'fix.</li>' % self.pending_id, page)
        self.assertNotIn("/drafts?state=pending", self.get("/approve"))
        self.get("/approve?id=" + self.pending_id, 404)
        page = self.get("/review?id=" + self.pending_id)
        self.assertIn("Changes needed", page)
        self.assertIn("Draft check · FIX", page)
        self.assertNotIn("Ready for your review", page)
        self.assertEqual(self.lines(), [])

    def test_a_ready_letter_comes_before_its_check_and_a_held_letter_after_its_reason(self):
        # AGE-3184 one journey (persona runs 12-14: the letter "starts below the first screen, after the checks"). The
        # believable bug: the check box left above the letter, or moved under the office's history on a phone, or a
        # held letter's reason pushed below the letter while its status line still says "The reason is just below."
        page = self.get("/review?id=" + self.pending_id)
        letter, check = page.index("<h2>Draft letter</h2>"), page.index("<h2>Ready for your review</h2>")
        self.assertLess(letter, check)
        self.assertLess(check, page.index('id="office-history"'))
        column = page[letter:].split('id="office-history"', 1)[0]
        self.assertIn("Ready for your review", column)  # same column as the letter, so it comes before the history
        self.source.make_receipt("FIX")
        self.source.file()
        self._refresh()
        held = self.get("/review?id=" + self.pending_id)
        self.assertIn("Not ready to approve yet.", held)
        self.assertNotIn("Why not yet", held)  # AGE-3184: a box with its own news keeps its heading
        self.assertLess(held.index("<h2>Changes needed</h2>"), held.index("<h2>Draft letter</h2>"))
        self.assertEqual(held.count("<h2>Changes needed</h2>"), 1)
        self.assertEqual(self.lines(), [])

    def test_who_it_goes_to_follows_a_ready_letter_and_stays_after_the_history_otherwise(self):
        # AGE-3184 one journey (census 12-16): who it goes to sits in the letter's column, right after the check, for a
        # letter ready to approve, so the button (test_review_click_hosted) is not past the office's history. The
        # believable bug: a held letter, or a letter without its history beside it, loses To/Subject or shows it
        # twice. Contract: on the page once in every case; before the history only for the ready letter.
        ready = self.get("/review?id=" + self.pending_id)
        self.assertEqual(ready.count("<p>To: "), 1)
        self.assertLess(ready.index("<h2>Ready for your review</h2>"), ready.index("<p>To: "))
        self.assertLess(ready.index("<p>To: "), ready.index('id="office-history"'))
        with mock.patch.object(console_snapshot.SnapshotSource, "ask_history", return_value=None):
            bare = self.get("/review?id=" + self.pending_id)
        self.assertNotIn('class="ask-pair"', bare)
        self.assertEqual(bare.count("<p>To: "), 1)
        self.source.make_receipt("FIX")
        self.source.file()
        self._refresh()
        held = self.get("/review?id=" + self.pending_id)
        self.assertEqual(held.count("<p>To: "), 1)
        self.assertLess(held.index('id="office-history"'), held.index("<p>To: "))
        self.assertNotIn("Approve this letter</button>", held)
        self.assertEqual(self.lines(), [])

    def test_a_held_letter_shows_its_text_once_with_other_actions_closed(self):
        # AGE-3184 census 12-16: a held letter opened "Review notes and other actions", so its page showed the whole
        # letter a second time in the editor, plus sources, changes and Turn down (2,773 words before G opened
        # anything; a ready letter: 412). Contract: with the letter shown beside its history, the box is closed for a
        # held letter as for a ready one; Edit draft and Turn down stay reachable. Without the history beside it, the
        # box stays open, since the editor is then the only copy of the text.
        ready = self.get("/review?id=" + self.pending_id)
        self.assertIn("<details><summary>Review notes and other actions</summary>", ready)
        self.source.make_receipt("FIX")
        self.source.file()
        self._refresh()
        page = self.get("/review?id=" + self.pending_id)
        self.assertIn("Not ready to approve yet.", page)
        shown, box = page.split("<summary>Review notes and other actions</summary>", 1)
        self.assertTrue(shown.endswith("<details>"), shown[-60:])
        self.assertIn('<a class="draft-editor-link" href="#draft-editor">Edit draft</a>',
                      shown.split("<h2>Draft letter</h2>", 1)[1])
        self.assertNotIn("<textarea", shown)
        self.assertIn('<textarea id="body" name="body"', box)
        self.assertIn('id="draft-editor"', box)
        self.assertIn("Turn down", box)
        with mock.patch.object(console_snapshot.SnapshotSource, "ask_history", return_value=None):
            bare = self.get("/review?id=" + self.pending_id)
        self.assertNotIn('class="ask-pair"', bare)
        self.assertIn("<details open><summary>Review notes and other actions</summary>", bare)
        self.assertEqual(self.lines(), [])

    def test_a_refused_form_opens_the_box_with_its_reason_and_typed_text(self):
        # RETURN #2513: the refusal and the echoed typed text sit inside "Review notes and other actions"; a closed box
        # hid both, so a refused edit looked like no answer and lost what G typed. Contract: any refused form opens the
        # box, for a held letter and a ready one, for an edit and a turn-down; nothing is journaled.
        typed = " \n\t "
        for held in (False, True):
            if held:
                self.source.make_receipt("FIX")
                self.source.file()
                self._refresh()
            for action, field, extra in (("edit", "body", {"expected_revision": "0"}), ("reject", "reason", {})):
                with self.subTest(held=held, action=action):
                    status, _, page = self.decide("/approvals/" + action, id=self.pending_id,
                                                  **{field: typed, "return": "review"}, **extra)
                    self.assertEqual(status, 400)
                    self.assertEqual("Not ready to approve yet." in page, held)
                    shown, box = page.split("<summary>Review notes and other actions</summary>", 1)
                    self.assertTrue(shown.endswith("<details open>"), shown[-60:])
                    self.assertIn('role="alert"', box)
                    if action == "edit":
                        self.assertIn(">\n%s</textarea>" % typed, box)  # what G typed, not the saved letter
            # Nearest allowed result: reloading the page after the refusal closes the box again (no refusal shown).
            again = self.get("/review?id=" + self.pending_id)
            self.assertIn("<details><summary>Review notes and other actions</summary>", again)
            self.assertNotIn('role="alert"', again)
        self.assertEqual(self.lines(), [])

    def test_edit_sits_on_the_letter_once(self):
        # AGE-3184 one journey (G 12-14: "the email i need to read, which i can edit in place"): Edit draft sits on the
        # letter itself, before the office's history, and the page offers it once. The believable bug: a second link
        # left lower down, or the link shown where the letter cannot be edited (a decided letter).
        page = self.get("/review?id=" + self.pending_id)
        self.assertEqual(page.count('href="#draft-editor"'), 1)
        letter = page.split("<h2>Draft letter</h2>", 1)[1].split('id="office-history"', 1)[0]
        self.assertIn('<a class="draft-editor-link" href="#draft-editor">Edit draft</a>', letter)
        self.assertLess(page.index('href="#draft-editor"'), page.index('id="draft-editor"'))
        self.assertIn('<textarea id="body" name="body"', page)
        aq.reject(self.live, self.pending_id, "operator-1", "Not now")
        self._refresh()
        done = self.get("/review?id=" + self.pending_id)
        self.assertIn("<h2>Draft letter</h2>", done)
        self.assertNotIn('href="#draft-editor"', done)
        self.assertEqual(self.lines(), [])

    def test_a_held_letter_says_each_office_problem_once(self):
        # AGE-3184 live census 12-15 17:45: a held letter's page said "Some files still need to be checked." in the
        # draft check (the reason it is held) and again at the top of the office history beside it. Contract: each
        # office problem once on the letter's page, in the check; the office's own page still lists it. Fails if
        # the history repeats a line the check shows, or the office page loses it.
        source = self.source
        source.receipts.append(dict(source.receipts[-1], uid=12, sha256="e" * 64))  # a message not yet sorted
        source.sync["messages"] += 1
        source.sync["folders"][1]["messages"] += 1
        source.save()
        self._refresh()
        page = self.get("/review?id=" + self.pending_id)
        self.assertIn("Not ready to approve yet.", page)
        check, history = page.split('id="office-history"', 1)
        gaps = re.findall(r'<p class="diag">([^<]*)</p>', history)
        shown = re.findall(r'<p class="diag">([^<]*)</p>', check)
        self.assertTrue(shown)
        self.assertEqual([g for g in gaps if g in shown], [])
        office = self.get("/asks?agency=city")
        self.assertTrue(set(re.findall(r'<p class="diag">([^<]*)</p>', office)) & set(shown))
        self.assertEqual(self.lines(), [])

    def test_messages_still_to_check_reads_as_a_sentence(self):
        # AGE-3184 census of main 12-17: Home, Approve and the letter page read "Messages still to check for this
        # office · 4", a label with a count. Contract: every served page says "N message(s) from this office still to
        # check." and never the label; the ledger's own text is unchanged (display only).
        source = self.source
        source.receipts.append(dict(source.receipts[-1], uid=12, sha256="e" * 64))  # a message not yet sorted
        source.sync["messages"] += 1
        source.sync["folders"][1]["messages"] += 1
        source.save()
        self._refresh()
        said = "1 message from this office still to check."
        for path in ("/review?id=" + self.pending_id, "/asks?agency=city", "/approve"):
            page = self.get(path)
            self.assertNotIn("Messages still to check", page, path)
            self.assertNotIn("· 1</p>", page, path)
            self.assertIn(said, page, path)
            if path != "/approve":
                self.assertIn('<p class="diag">%s</p>' % said, page)
        self.assertEqual(self.lines(), [])

    def test_a_held_letter_says_not_ready_once(self):
        # AGE-3184 census of main 12-17: a held letter read "Not ready to approve yet. The reason is just below." and
        # right under it a box headed "Draft on hold": the same news twice, plus a line pointing at the next line.
        # Contract: the status line says "Not ready to approve yet." and the box below is headed "Why not yet", with
        # the reasons unchanged. The check box built without that status line above it (any other caller) keeps
        # "Draft on hold"; a box with other news keeps its own heading ("Changes needed", checked in
        # test_a_ready_letter_comes_before_its_check_and_a_held_letter_after_its_reason).
        source = self.source
        source.receipts.append(dict(source.receipts[-1], uid=12, sha256="e" * 64))  # a message not yet sorted
        source.sync["messages"] += 1
        source.sync["folders"][1]["messages"] += 1
        source.save()
        self._refresh()
        page = self.get("/review?id=" + self.pending_id)
        self.assertEqual(page.split('<p role="status">', 1)[1].split("</p>", 1)[0], "Not ready to approve yet.")
        self.assertEqual(page.count("<h2>Why not yet</h2>"), 1)
        for phrase in ("Draft on hold", "The reason is just below", "Waiting for you."):
            self.assertNotIn(phrase, page)
        box = page.split("<h2>Why not yet</h2>", 1)[1].split("</section>", 1)[0]
        self.assertTrue(re.findall(r'<p class="diag">([^<]*)</p>', box))  # the reasons are still said
        self.assertLess(page.index("<h2>Why not yet</h2>"), page.index("<h2>Draft letter</h2>"))
        self.assertIn("<h2>Draft on hold</h2>", assessment(ledger.model(self.live), self.row(self.pending_id)))
        self.assertEqual(self.lines(), [])

    def test_arrival_between_review_and_apply_never_approves(self):
        self._review()
        source = self.source
        source.receipts.append(dict(source.receipts[-1], uid=12, sha256="e" * 64))
        source.sync["messages"] += 1
        source.sync["folders"][1]["messages"] += 1
        source.save()
        self.assertEqual(self.apply(), ["DEFERRED"])  # AGE-893: held, not refused, and nothing appended
        self.assertEqual(self.row(self.pending_id)["status"], "pending")
        self.assertEqual(console_apply.receipts(self.live), {})
        self.assertEqual(self.apply(), ["DEFERRED"])  # still held: still nothing
        self.assertEqual(self.row(self.pending_id)["status"], "pending")
        source.catalog["mail"]["e" * 64] = []  # the custodian classifies it (a non-case message)
        source.save()
        self.assertEqual(self.apply(), ["APPLIED"])  # G's own decision lands once the check passes
        self.assertEqual(self.row(self.pending_id)["status"], "approved")

    def test_a_held_approve_never_lands_on_changed_text(self):
        """AGE-893: a deferred approve is bound to the text G signed; after an edit it is refused, never applied."""
        self._review()
        source = self.source
        source.receipts.append(dict(source.receipts[-1], uid=12, sha256="e" * 64))
        source.sync["messages"] += 1
        source.sync["folders"][1]["messages"] += 1
        source.save()
        self.assertEqual(self.apply(), ["DEFERRED"])
        aq.edit(self.live, self.pending_id, "other", "A changed letter.", expected_revision=0)
        source.catalog["mail"]["e" * 64] = []
        source.save()
        self.assertEqual(self.apply(), ["SIGNATURE_REFUSED"])
        self.assertEqual(self.row(self.pending_id)["status"], "pending")


class ItemWords(unittest.TestCase):
    """AGE-3184 live 12-15: each item's line read "Item 1 · New question · 1 possible match" over "4 of 4 required
    details". Now the line says what the matches are, and the detail count is not shown: a missing detail is
    named in words as its own problem line. Fails if the count or 'possible match' comes back, or a missing
    detail is no longer named."""

    def card(self, items):
        result = {"verdict": "FIX", "gaps": [], "agency": "city", "items": items}
        with mock.patch.object(gate, "result", return_value=result):
            return assessment({"strategy": {}}, {})

    def item(self, number, refs, problems=(), specificity=4, answers=(), held=()):
        return {"number": number, "verdict": "NEW", "prior": list(refs), "answers": list(answers), "held": list(held),
                "problems": list(problems), "specificity": specificity, "record": "invoices"}

    def test_needs_review_said_once_when_every_item_is_unmarked(self):
        """AGE-3184 census of main 12-16: a held letter's six items each read "Item N · Needs review · Looks like
        ...". Contract: when no item is marked new or follow-up and none has a problem, one line says it above the
        items and each line keeps only its matches; a mix keeps each item's own word; one item keeps its word."""
        def unmarked(number, refs=()):
            return dict(self.item(number, refs), verdict=None)
        card = self.card([unmarked("1", ["a"]), unmarked("2"), unmarked("3", ["a", "b"])])
        self.assertEqual(card.count("Needs review"), 0)
        self.assertEqual(card.count("<p>Every item below still needs review.</p>"), 1)
        self.assertLess(card.index("Every item below"), card.index("<summary>Item 1"))
        self.assertIn("<summary>Item 1 · Looks like 1 earlier question</summary>", card)
        self.assertIn("<summary>Item 2</summary>", card)
        self.assertIn("<summary>Item 3 · Looks like 2 earlier questions</summary>", card)
        self.assertEqual(banned_words(card), [])
        problem = self.item("3", [], ["name a record in this item"])
        for items in ([unmarked("1"), self.item("2", [])], [self.item("2", []), unmarked("1")],
                      [unmarked("1"), unmarked("2"), problem], [problem, unmarked("2"), unmarked("1")],
                      [unmarked("1", ["a"])]):
            with self.subTest(items=[(i["number"], i["verdict"], bool(i["problems"])) for i in items]):
                card = self.card(items)
                self.assertNotIn("Every item below", card)
                self.assertIn("<summary>Item 1 · Needs review", card)

    def test_matches_in_words_and_no_detail_count(self):
        card = self.card([self.item("1", ["a"]), self.item("2", ["a", "b"]),
                          self.item("3", [], ["name a record in this item"], 3)])
        self.assertIn("<summary>Item 1 · New question · Looks like 1 earlier question</summary>", card)
        self.assertIn("<summary>Item 2 · New question · Looks like 2 earlier questions</summary>", card)
        self.assertIn("<summary>Item 3 · Check this item</summary>", card)
        self.assertIn("Name the record you want in this item.", card)
        for gone in ("possible match", "required details", "of 4"):
            self.assertNotIn(gone, card)
        self.assertEqual(banned_words(card), [])

    def test_each_kind_of_match_named(self):
        """AGE-3184 live census 12-15: a first letter's item read "Looks like 1 earlier question or answer" while the
        office history beside it said there were none; the match was a record we already have. Fails if the kinds
        are lumped again."""
        card = self.card([self.item("1", [], held=["r"]), self.item("2", ["a"], answers=["b", "c"]),
                          self.item("3", ["a", "b"], answers=["c"], held=["r", "s"])])
        self.assertIn("<summary>Item 1 · New question · Looks like 1 record we already have</summary>", card)
        self.assertIn("<summary>Item 2 · New question · Looks like 1 earlier question and 2 earlier answers</summary>",
                      card)
        self.assertIn("<summary>Item 3 · New question · Looks like 2 earlier questions, 1 earlier answer and 2 records "
                      "we already have</summary>", card)
        self.assertNotIn("question or answer", card)
        self.assertEqual(banned_words(card), [])

    def test_matched_pages_counted_by_file(self):
        """AGE-3184 census 12-16: a held letter's item read "Looks like ... 223 records we already have"; the matches
        were pages, 200 of them from one file. Contract: pages of files we hold are counted by file; a match that is
        not a page (or pages of different files only) keeps the record count; both orders read the same."""
        pages = ["f1 p.%d" % n for n in range(1, 4)] + ["f2 p.9"]
        for held in (pages, pages[::-1]):
            with self.subTest(first=held[0]):
                card = self.card([self.item("1", [], held=held), self.item("2", ["a"], held=["f1 p.2"]),
                                  self.item("3", [], held=["f1 p.1", "f1 p.2"]), self.item("4", [], held=["f1 p.1", "f2 p.1"])])
                self.assertIn("<summary>Item 1 · New question · Looks like pages from 2 files we already have</summary>",
                              card)
                self.assertIn("<summary>Item 2 · New question · Looks like 1 earlier question and 1 record we already "
                              "have</summary>", card)
                self.assertIn("<summary>Item 3 · New question · Looks like 2 pages of 1 file we already have</summary>",
                              card)
                self.assertIn("<summary>Item 4 · New question · Looks like 2 records we already have</summary>", card)
                self.assertNotIn("4 records", card)
                self.assertEqual(banned_words(card), [])

    def test_a_match_that_is_not_a_page_keeps_the_record_count(self):
        """#2523 RETURN: held "f1 p.1", "f1 p.2" and "invoice" read "pages from 2 files", counting the invoice as a
        file of pages. Contract: if any match is not a page ("<file> p.<n>"), every match counts as one record; the
        same pages without it are still counted by file. Both orders; a page label without a page number is not a
        page either."""
        for held in (["f1 p.1", "f1 p.2", "invoice"], ["invoice", "f1 p.2", "f1 p.1"]):
            with self.subTest(first=held[0]):
                card = self.card([self.item("1", [], held=held), self.item("2", [], held=["f1 p.1", "f1 p.2"]),
                                  self.item("3", [], held=["f1 p.1", "f1 p.x"])])
                self.assertIn("<summary>Item 1 · New question · Looks like 3 records we already have</summary>", card)
                self.assertIn("<summary>Item 2 · New question · Looks like 2 pages of 1 file we already have</summary>",
                              card)
                self.assertIn("<summary>Item 3 · New question · Looks like 2 records we already have</summary>", card)
                self.assertNotIn("files we already have", card)
                self.assertEqual(banned_words(card), [])

    def contact_card(self, office, problems=()):
        result = {"verdict": "SEND", "gaps": [], "agency": "city", "items": [],
                  "first_contact": {"problems": list(problems), "exceptions": {}}}
        data = {"strategy": {}, "agencies": {"city": office}} if office is not None else {"strategy": {}}
        with mock.patch.object(gate, "result", return_value=result):
            return assessment(data, {})

    def test_first_letter_said_once(self):
        """AGE-3184 live census 12-15: the check said "First contact. No earlier messages appear for this office." and
        the office history beside it said "No earlier questions or messages for this office." When the history says
        it, the check does not; first-letter problems keep a heading; with questions on record, or no history to
        show, the check still says it."""
        empty = {"asks": [], "messages": []}
        self.assertNotIn("First", self.contact_card(empty))
        self.assertNotIn("No earlier", self.contact_card(empty))
        held = self.contact_card(empty, ["Use one verified records desk and cite its source."])
        self.assertIn("<h3>First letter to this office</h3><p class=\"diag\">Use one verified records desk", held)
        self.assertNotIn("No earlier", held)
        for office in ({"asks": [{"id": "q"}], "messages": []}, None):
            self.assertIn("<h3>First letter to this office</h3><p>No earlier messages appear for this office.</p>",
                          self.contact_card(office))


class GapWords(unittest.TestCase):
    def test_coded_history_problems_read_as_sentences(self):
        # AGE-3184 census 12-17 (display only): the count label and a mail code with "ambiguous numbering" read as
        # plain sentences; any other problem, or a value that is not text, passes through unchanged.
        from campaign_tool.records.console_page_asks import gap_words
        self.assertEqual(gap_words("Messages still to check for this office · 1"),
                         "1 message from this office still to check.")
        self.assertEqual(gap_words("Messages still to check for this office · 4"),
                         "4 messages from this office still to check.")
        unread = gap_words("Sent:12 · ambiguous numbering")
        self.assertEqual(unread, "We could not read how the items are numbered in one message in this office's history.")
        self.assertEqual(gap_words("Clerk letter ¶3–6 · ambiguous numbering"), unread)  # whose message: not claimed
        self.assertNotIn("our", unread.split())
        self.assertEqual(banned_words(unread), [])
        for other in ("Some files still need to be checked.", "Messages still to check for this office · many", None, 4):
            self.assertEqual(gap_words(other), other)
