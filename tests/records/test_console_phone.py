"""Phone fixes for the records console (DFB-10): layout rules, plain error pages, Home never reads "all clear"
when a source is missing, and identical decision rows tell themselves apart. Synthetic data only."""
import re
import tempfile
import unittest
from pathlib import Path

from campaign_tool.records import admin_panel as ap, console_home as home, console_layout as layout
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

    def test_every_source_key_has_a_plain_name_and_every_code_a_sentence(self):
        for key in ("timeline", "queue", "received", "links", "proposals", "response", "textstate", "tiers", "aliases"):
            self.assertIn(key, layout.PLAIN)
        self.assertNotIn("textstate", " ".join(layout.plain(["textstate"])))
        self.assertIn("(odd_code)", layout.reason("odd_code"))  # an unknown code is still named for the operator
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
            page = home.render_home(home.load(project, RUN, now=NOW), "")
        self.assertIn("Some information could not be loaded", page)
        self.assertIn("unknown due in the next 7 days", page)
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
            page = home.render_home(home.load(project, RUN, now=NOW), "")
        self.assertIn("Public status line (L1, 2026-11-04) (item 1 of 2)", page)
        self.assertIn("Public status line (L1, 2026-11-04) (item 2 of 2)", page)
        self.assertNotIn("Reply about fees (item", page)  # a row that is not repeated stays as it was


if __name__ == "__main__":
    unittest.main()
