"""The old all-in-one page /dashboard is gone (AGE-7758; retired in AGE-3184, G 12-12: one job per page).

Contract: its address opens Home, for a saved link and for a form of it that is still open in a browser; a decision
made in such a form is saved as always. No menu and no page links it. The believable bug: the address answers "Not
found", or the open form's decision is refused because the page it wants to go back to is gone.
"""
from campaign_tool.records import console_layout as layout
from tests.records.test_admin_panel import ServerCase


class RetiredDashboard(ServerCase):
    def get(self, path):
        return self.http.send("GET", path, headers={"Content-Length": None, "Content-Type": None})

    def test_a_saved_link_opens_home(self):
        before = self.server.kept()
        for path in ("/dashboard", "/dashboard?id=x"):
            status, headers, page = self.get(path)
            self.assertEqual((status, headers["location"], page), (303, "/", ""), path)
        self.assertEqual(self.get("/dashboard/")[0], 404)
        self.assertEqual(self.http.send("GET", "/dashboard", host="evil.invalid")[0], 403)
        self.assertEqual(self.server.kept(), before)

    def test_an_open_form_of_it_is_saved_and_ends_at_home(self):
        ident = self.draft_row["id"]
        form = {"csrf_token": self.tok, "id": ident, "return": "/dashboard"}
        signature = "-----BEGIN SSH SIGNATURE-----"
        for route, action, fields, value in (
                ("/approvals/edit", "edit", {"body": "New words.", "expected_revision": "0"}, "New words."),
                ("/approvals/approve", "approve", {"body": self.row()["body"], "expected_revision": "0", "signature": signature}, signature),
                ("/approvals/reject", "reject", {"reason": "not needed"}, "not needed")):
            with self.subTest(route=route):
                self.server = self.start()  # each form on a console of its own: a saved edit holds back an approval
                status, headers, _ = self.http.post(route, {**form, "csrf_token": self.tok, **fields})
                self.assertEqual((status, headers["location"]), (303, "/dashboard"))
                self.assertEqual(self.server.saved(), [(action, ident, 0, "operator-1", value)])
                self.assertEqual(self.get(headers["location"])[1]["location"], "/")

    def test_menu_and_error_page_no_longer_link_it(self):
        self.assertNotIn("/dashboard", [url for _, url in layout.LINKS + layout.TASK_LINKS + layout.more_links()])
        for path in ("/", "/settings", "/next-steps", "/nope"):
            with self.subTest(path=path):
                self.assertNotIn('href="/dashboard"', self.get(path)[2])
        self.assertIn('<a href="/">Back to Home</a></p>', self.get("/nope")[2])
