"""The old all-in-one /dashboard is retired (AGE-3184 audit; G 12-12: one job per page, plain words).

Contract: GET /dashboard still answers 200 for old links, forms and records e2e, but G reads only one box with one
button to Home; the old view sits whole under Technical details. The menu and the error page no longer link it, and
the static records panel --render file keeps the old layout. The believable bug: a broken source (an unreadable
approval list) leaks its raw code into the visible page, or the fold drops the forms or the headings records e2e reads.
"""
import re

from campaign_tool.records import admin_panel as ap, console_layout as layout, e2e_proof
from tests.records.test_admin_panel import ServerCase
from tests.records.test_console_copy import banned_words, visible_text

FOLD = '<details class="tech"><summary>Technical details</summary>'
VISIBLE = ("Old overview page This page used to show everything at once. Each part now has its own, simpler page. "
           "Nothing to do here Home shows what needs you. Go to Home")


class RetiredDashboard(ServerCase):
    on_project = ("test_one", "test_an_unreadable", "test_menu")

    def get(self, path):
        return self.http.send("GET", path, headers={"Content-Length": None, "Content-Type": None})

    def main_text(self, page):
        return visible_text(page[page.index("<main"):]).strip()

    def test_one_box_one_button_to_home_and_the_old_view_folded(self):
        status, _, page = self.get("/dashboard")
        self.assertEqual(status, 200)
        self.assertIn(layout.TASK_STYLE, page)
        self.assertEqual(self.main_text(page), VISIBLE)
        self.assertEqual(banned_words(page), [])
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]*)"', page), ["/"])
        # one outer fold; any other is a letter's own details box inside the old view
        self.assertEqual(page.count(FOLD), 1 + ap._dashboard_body(self.load(), "t").count(FOLD))
        fold = page.split(FOLD, 1)[1]
        for _key, path, heading in e2e_proof.PAGES:  # what records e2e reads on this route is still served
            if path == "/dashboard":
                self.assertIn(heading, fold)
        for heading in ("Inbox: mail received", "Stage status and run health", "Records pipeline dashboard"):
            self.assertNotIn(heading, visible_text(page))
        self.assertIn(self.draft_row["id"], fold)
        self.assertEqual(self.form_revision(path="/dashboard"), "0")  # the folded edit form still posts its revision

    def test_an_unreadable_approval_list_stays_inside_the_fold(self):
        self.queue.write_bytes(b"not a queue line\n")
        status, _, page = self.get("/dashboard")
        self.assertEqual(status, 200)
        self.assertEqual(self.main_text(page), VISIBLE)
        self.assertEqual(banned_words(page), [])
        self.assertIn("Decisions are disabled while the queue is unavailable.", page.split(FOLD, 1)[1])
        self.assertNotIn('action="/approvals/edit"', page)

    def test_menu_and_error_page_no_longer_link_it(self):
        self.assertNotIn("/dashboard", [url for _, url in layout.LINKS + layout.TASK_LINKS + layout.more_links()])
        for path in ("/", "/settings", "/next-steps", "/nope"):
            with self.subTest(path=path):
                self.assertNotIn('href="/dashboard"', self.get(path)[2])
        self.assertIn('<a href="/">Back to Home</a></p>', self.get("/nope")[2])

    def test_static_render_keeps_the_old_layout_and_the_same_body(self):
        model = self.load()
        static = ap.render_dashboard(model)
        self.assertIn("<h1>Records pipeline dashboard</h1>", static)
        for word in ("Old overview page", "Go to Home"):
            self.assertNotIn(word, static)
        body = ap._dashboard_body(model, "t")
        self.assertEqual(static.count(FOLD), body.count(FOLD))  # no outer fold, only the letters' own
        self.assertGreaterEqual(body.count(FOLD), 1)  # the fixture's letter has its own box, so the count is tested
        self.assertIn(FOLD + body + "</details>", ap.render_dashboard(model, csrf_token="t", served=True))
        self.assertIn(body, ap.render_dashboard(model, csrf_token="t"))
