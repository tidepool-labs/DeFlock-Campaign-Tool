"""Phone fixes for the records console (DFB-10): layout rules, plain error pages, Home never reads "all clear"
when a source is missing, and identical decision rows tell themselves apart. Synthetic data only."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from campaign_tool.records import admin_panel as ap, console_home as home, console_layout as layout, public_updates as pu
from tests.records.export_console import exported
from tests.records.test_console_copy import visible_text
from tests.records.test_console_home import NOW, RUN, fixture


class PhoneLayout(unittest.TestCase):
    def css(self):
        return re.search(r'<style media="\(max-width:699px\)">(.*?)</style>', layout.start("t"), re.S).group(1)

    def test_phone_rules_cover_touch_targets_tables_and_nav(self):
        css = self.css()
        self.assertIn("main a", css)
        self.assertRegex(css, r"main a[^}]*min-height:44px")  # links in the page body, not only the menu
        self.assertRegex(css, r"summary\{min-height:44px")
        self.assertRegex(css, r"\.request-choice\{[^}]*min-height:44px")
        self.assertIn("main table{display:block;overflow-x:auto", css)  # a wide table scrolls itself, not the page
        self.assertIn("th,td{overflow-wrap:break-word}", css)  # columns are not squeezed to one letter
        self.assertIn(".tabs{position:fixed;inset:auto 0 0", css)  # the tabs stay at the bottom on phones
        self.assertIn("overflow-wrap:anywhere", layout.STYLE)  # a long id wraps instead of widening the page

    def test_a_line_led_by_an_office_name_keeps_its_colon_after_the_name(self):
        """AGE-3184 colon-wrap census of main 12-18 (throwaway copy, GET only, 390 px): every body link is its own
        inline box, so a long office name filled the line and the ':' or '.' after it began the next line (Home 18
        lines, What needs attention 16). A .named line lets the name flow as words with the mark after it; padding
        keeps a 44 px tap target. Fails if the rule leaves the shared style, stops being inline, loses its padding, or a
        list of office lines loses the class."""
        from campaign_tool.records import console_oversight as co
        rule = re.search(r"\.named>li>a:first-child,li\.named>a:first-child,p\.named>a:first-child\{([^}]*)\}",
                         layout.STYLE)
        self.assertIsNotNone(rule)
        self.assertIn("display:inline;", rule.group(1))
        self.assertIn("padding-block:.7rem", rule.group(1))  # about 45 px tall at the console's type size
        self.assertIn("margin:0", rule.group(1))  # no phone gap between the name and its ':'
        self.assertIn(layout.STYLE, layout.start("t"))  # every page has it, phone or desktop
        line = '<a href="/approve?id=x">Paso Robles Police Department / City Clerk</a>: waiting 9 hours.'
        self.assertIn('<ul class="lines named"><li>' + line + '</li></ul>',
                      co._fold("Letters to approve", 1, [line], "None.", noun=("letter", "letters")))
        grouped = co._step_once([("Review the draft", '<a href="/agency?agency=a">A</a>', "late"),
                                 ("Review the draft", '<a href="/agency?agency=b">B</a>', "")])
        self.assertEqual(grouped, ['Review the draft<ul class="lines named"><li><a href="/agency?agency=a">A</a>: late'
                                   '</li><li><a href="/agency?agency=b">B</a></li></ul>'])

    def test_every_source_key_has_a_plain_name_and_every_code_a_sentence(self):
        for key in ("timeline", "queue", "received", "links", "proposals", "response", "textstate", "tiers", "aliases"):
            self.assertIn(key, layout.PLAIN)
        self.assertNotIn("textstate", " ".join(layout.plain(["textstate"])))
        self.assertNotIn("odd_code", layout.reason("odd_code"))  # an unknown code is never put in the words
        self.assertNotIn("(missing)", layout.unavailable_note("X", "missing"))


class _Stub:
    def __init__(self):
        self.sent = []

    def _send(self, status, body, **kw):
        self.sent.append((status, body))


class ErrorPages(unittest.TestCase):
    def test_every_refusal_says_what_happened_and_how_to_go_back(self):
        from tests.records.test_console_copy import banned_words

        for status in ap.REASONS:
            stub = _Stub()
            ap._Handler._fail(stub, status)
            body = stub.sent[0][1]
            self.assertIn("<h1>%s</h1>" % ap.REASONS[status], body)
            self.assertIn(ap.DETAIL.get(status, ap.NOTHING), body)
            self.assertIn('href="/"', body)
            self.assertEqual(banned_words(body), [], status)  # AGE-3184: system messages in plain words too

    def test_named_refusals_and_empty_dashboard_field_get_plain_detail(self):
        # AGE-3184 (G 12-12): a refusal that passes its internal code (journal_unavailable, approve_edit_pending, a
        # phone code or one added later) never shows that code as the page heading or in the words G reads; the code
        # stays in a closed Technical details box for debugging. The believable bug: "<h1>journal_unavailable</h1>".
        from tests.records.test_console_copy import banned_words, visible_text

        for code in (*ap.TITLES, "read_only_export", "export_unavailable", "journal_unavailable", "brand_new_code"):
            with self.subTest(code=code):
                stub = _Stub()
                ap._Handler._fail(stub, 503, code)
                body = stub.sent[0][1]
                self.assertIn("<h1>%s</h1>" % ap.TITLES.get(code, ap.REASONS[503]), body)
                if code in ap.DETAIL:
                    self.assertIn(ap.DETAIL[code].replace("'", "&#x27;"), body)
                self.assertNotIn(code, visible_text(body))
                self.assertIn('<summary>Technical details</summary><p>Code: %s</p>' % code, body)
                self.assertEqual(banned_words(body), [])
        stub = type("Refuser", (_Stub,), {"_fail": ap._Handler._fail})()
        ap._Handler._approve_refused(stub, "approve_edit_pending")
        self.assertEqual(stub.sent[0][0], 409)
        self.assertIn("<h1>Your edit is still being applied</h1>", stub.sent[0][1])
        self.assertEqual(banned_words(stub.sent[0][1]), [])
        # Headings passed as words stay exactly as given, with no details box.
        for heading in (ap.ACCESS_REFUSED, ap.SIGN_IN_UNCHECKED, "Saved, not yet confirmed",
                        "Approved. The copy in Drafts is not confirmed yet", "Unknown agency"):
            stub = _Stub()
            ap._Handler._fail(stub, 403, heading)
            self.assertIn("<h1>%s</h1>" % heading, stub.sent[0][1])
            self.assertNotIn("Technical details", stub.sent[0][1])
            self.assertEqual(banned_words(stub.sent[0][1]), [], heading)
        stub = _Stub()
        ap._Handler._fail(stub, 400, detail="%s. %s" % (ap.EMPTY_FIELD["reject"], ap.NOTHING))
        self.assertIn("Say why you are turning it down. Nothing was saved or decided.", stub.sent[0][1])
        for detail in (ap.UNSYNCED_DETAIL, ap.PLACED_UNSYNCED_DETAIL, *ap.EMPTY_FIELD.values()):
            self.assertEqual(banned_words("<p>%s</p>" % detail), [], detail)


class HomeNeverReadsAllClear(unittest.TestCase):
    def test_nothing_loaded_means_unknown_everywhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            project.chmod(0o700)
            (project / "run-outputs" / RUN).mkdir(parents=True)  # no export without its run
            page = home.render_home(home.load(**exported(self, project, RUN, NOW)), "")
        self.assertIn("Some information could not be loaded", page)
        self.assertIn("cannot tell what is due in the next 7 days", page)
        self.assertIn("Next 7 days: not known", page)
        for all_clear in ("Nothing due in the next 7 days", "No requests waiting on agencies", "No agency events recorded"):
            self.assertNotIn(all_clear, page)
        for raw in ("(missing)", "(board_unreadable)", "(no_response_items)", "(timeline)"):
            self.assertNotIn(raw, page)

    def test_identical_status_lines_are_numbered(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            project.chmod(0o700)
            fixture(project)
            page = home.render_home(home.load(**exported(self, project, RUN, NOW)), "")
        self.assertIn("Public update: Request sent, Nov 4, 2026 (item 1 of 2)", page)
        self.assertIn("Public update: Request sent, Nov 4, 2026 (item 2 of 2)", page)
        self.assertNotIn("Reply about fees (item", page)  # a row that is not repeated stays as it was

    def test_repeated_cards_name_the_request_by_its_number_not_its_code(self):
        """AGE-3184: two cards that read the same for one agency say which request each is the way the agency page
        numbers it ("request 2"), never by the reference code ("R-1"). Agency page: R-1 is request 1, R-2 request 2.
        Here: two public updates about requests sent the same day; a request the page cannot number shows none."""
        for refs, want in ((["R-1", "R-2"], {"request 1, ", "request 2, "}), (["R-1", "R-77"], {"request 1, ", ""}),
                           (["R-77", "R-1"], {"request 1, ", ""})):  # an unnumbered request in either order
            with self.subTest(refs=refs), tempfile.TemporaryDirectory() as tmp:
                project = Path(tmp)
                project.chmod(0o700)
                fixture(project)
                journal = project / pu.JOURNAL
                events = [json.loads(line) for line in journal.read_text().splitlines()]
                lines = [e for e in events if e["event"] == "line"]
                for event, ref in zip(lines, refs):
                    event["line"]["request_id"] = ref
                journal.write_text("".join(json.dumps(e) + "\n" for e in events))
                page = home.render_home(home.load(**exported(self, project, RUN, NOW)), "")
            cards = page.split('<ul class="decision-cards" role="list">', 1)[1].split("</ul>", 1)[0]
            named = re.findall(r"Public update: Request sent, Nov 4, 2026 \(((?:request \d, )?)item (\d) of 2\)", cards)
            self.assertEqual({n for n, _ in named}, want)
            self.assertEqual(sorted(i for _, i in named), ["1", "2"])
            self.assertNotRegex(visible_text(cards), r"\bR-\d+\b")

    def test_public_update_card_reads_what_and_when_in_words(self):
        """The card title says what the update reports and its date in words; a template code, an ISO date or an
        unknown event type never reaches it, and a missing or unreadable date reads as not known."""
        self.assertEqual(home._public_what({"type": "sent", "date": "2026-11-04"}), "Public update: Request sent, Nov 4, 2026")
        self.assertEqual(home._public_what({"type": "production", "date": "2026-12-01T08:00:00Z"}),
                         "Public update: Records arrived, Dec 1, 2026")
        self.assertEqual(home._public_what({"type": "odd_code", "date": "soon"}), "Public update, date not known")
        self.assertEqual(home._public_what({"type": ["sent"]}), "Public update, date not known")


if __name__ == "__main__":
    unittest.main()
