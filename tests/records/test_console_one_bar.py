"""One bottom bar on every console page, and each menu name is the heading it opens (AGE-3184; G 12-12: fewest
taps, plain words, one job per page).

Contract: Home, Approve, Past requests, error pages and every other page share the same header and bar (Home,
Agencies, Approve, Findings, System), marking at most the page G is on; each System menu link is named by the heading
of the page it opens. The believable bug: Home and Approve keep the older bar (Requests, Messages, More), so the menu
changes under G's thumb between pages, or a menu name ("Drafts and next steps", "Oversight") is not what the page
says when it opens.
"""
import re
import tempfile
import unittest
from pathlib import Path

from campaign_tool.records import console_layout as layout
from tests.records.test_console_board import build
from tests.records.test_console_copy import served, visible_text
from tests.records.test_console_layout import Markup

ROUTES = ("/", "/approve", "/asks", "/board", "/timeline", "/calendar", "/settings", "/next-steps", "/oversight",
          "/packets", "/changes", "/findings/review", "/ocr-review", "/documents", "/dashboard", "/nope")
CURRENT = {"/": ["/"], "/approve": ["/approve"], "/board": ["/board"], "/timeline": ["/timeline"], "/nope": []}


def bar(page):
    start = page.index('<nav aria-label="Sections" class="tabs">')
    return page[start:page.index("</nav>", start) + len("</nav>")]


def h1(page):
    found = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
    return visible_text(found.group(1)).strip() if found else ""


class OneBar(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            build(project)
            cls.pages = served(project, ROUTES)
            menu = Markup(bar(cls.pages["/board"][1])).links
            cls.opened = served(project, [u for u in menu if u not in cls.pages])
        cls.opened.update(cls.pages)

    def test_every_page_has_the_same_bar_and_marks_only_itself(self):
        same = bar(self.pages["/board"][1]).replace(' aria-current="page"', "")
        self.assertIn("System</summary>", same)
        for path, (_status, page) in self.pages.items():
            with self.subTest(path=path):
                self.assertIn(layout.TASK_STYLE, page)
                self.assertEqual(bar(page).replace(' aria-current="page"', ""), same)
                current = Markup(bar(page)).current
                self.assertLessEqual(len(current), 1)
                if path in CURRENT:
                    self.assertEqual(current, CURRENT[path])
        self.assertEqual(self.pages["/nope"][0], 404)

    def test_each_menu_name_is_the_heading_it_opens(self):
        names = re.findall(r'<a href="([^"#]+)"[^>]*>(?:<svg.*?</svg>)?([^<]+)</a>', bar(self.pages["/board"][1]))
        self.assertGreaterEqual(len(names), 20)
        for url, name in names:
            with self.subTest(url=url, name=name):
                status, page = self.opened[url]
                self.assertEqual(status, 200)
                self.assertIn(name.lower(), "home" if url == "/" else h1(page).lower())

    def test_no_page_named_means_nothing_marked(self):
        for task in (True, False):
            with self.subTest(task=task):
                self.assertEqual(Markup(layout.nav(None, task=task)).current, [])
                self.assertEqual(Markup(layout.nav("Calendar", task=task)).current, ["/calendar"])
        self.assertEqual(Markup(layout.nav("Timeline", task=True)).current, ["/timeline"])  # a page's own label
        self.assertEqual(Markup(layout.nav("What happened", task=True)).current, ["/timeline"])  # or its menu name
        page = layout.shell("t", "<h1>t</h1>")
        self.assertIn(layout.TASK_STYLE, page)
        self.assertIn(layout.nav(task=True), page)


if __name__ == "__main__":
    unittest.main()
