"""The table of console pages: every page is in it, once, and takes the addresses it took before there was a table."""
import ast
import importlib
import threading
from pathlib import Path
from unittest import mock

from campaign_tool.records import admin_panel as panel, console_layout as layout, console_pages as pages
from tests.records.export_console import serve_export
from tests.records.test_admin_panel import AS_OF, RUN, Base, Http
from tests.records.test_console_export_reads import GET_PATHS
from tests.records.test_console_layout import Markup

# By hand. An address in none of the three takes a query, and nothing else around it.
ALONE = ("/automation", "/jobs", "/settings", "/phone-approve.js", "/changes", "/coverage", "/runs", "/health", "/motion")
URL = ("/", "/board", "/agency", "/calendar", "/calendar.ics", "/documents", "/findings/review", "/holds", "/manual-event",
       "/ocr-review", "/redactions", "/site-prs")
URL_NO_QUERY = ("/packets", "/oversight", "/public-updates")


class Table(Base):
    def test_every_page_module_is_in_the_table(self):
        served = [page.serve for page in pages.PAGES]
        for path in sorted(Path(pages.__file__).parent.glob("*.py")):
            functions = {node.name for node in ast.parse(path.read_bytes()).body if isinstance(node, ast.FunctionDef)}
            if path.stem.startswith("console_page_") or "serve" in functions:
                with self.subTest(module=path.stem):
                    self.assertIn(importlib.import_module("%s.%s" % (pages.__package__, path.stem)).serve, served)

    def test_each_address_and_each_menu_word_is_there_once(self):
        paths, menu = [page.path for page in pages.PAGES], layout.more_links()
        for column in (paths, *zip(*menu)):
            self.assertEqual(len(column), len(set(column)))
        links = [path for _, path in (*layout.LINKS, *layout.TASK_LINKS, *menu)]
        self.assertEqual({*links, *layout.MENU_NAMES, *panel.RETURNS} - set(paths), {"/?view=all"})
        self.assertEqual(pages.find("/?view=all").path, "/")  # Home and direct entry share a registered page

    def test_what_may_stand_around_an_address(self):
        for path in (*GET_PATHS, "/dashboard"):
            url, query = path in URL + URL_NO_QUERY, path not in ALONE + URL_NO_QUERY
            for form, taken in (("%s", True), ("%s?", path not in ALONE), ("%s?x=1", query), ("%s?x=1#f", query),
                                ("%s#f", url), ("%s#f?x=1", url), ("http://h.invalid%s", url), ("\x01%s", url),
                                ("http://h.invalid%s?x=1", url and query), ("%s/x", False), ("%s;v", False),
                                ("%s%%2F", False), ("/%%2f%s", False), ("*%s", False), ("/x/..%s", False), ("?%s", False)):
                with self.subTest(target=form % path):
                    page = pages.find(form % path)
                    self.assertEqual(page and page.path, path if taken else None)
            if path != "/":
                for target in (path + "/", path + "/?x=1", "/" + path, path.upper(), "/%%%02x%s" % (ord(path[1]), path[2:])):
                    self.assertIsNone(pages.find(target), target)

    def test_a_new_page_is_one_row(self):
        def serve(handler):
            handler._send(200, layout.shell("Fixture", "<p>New page</p>", active="Fixture <view> & more"))

        other = mock.Mock()
        rows = (*pages.PAGES, pages.Page("/fixture-first", other, pages.QUERY, "First"),
                pages.Page("/fixture-page", serve, pages.QUERY, "Fixture <view> & more"))
        self.outputs.mkdir(parents=True)
        server = serve_export(self.project, RUN, actor="operator-1", as_of=AS_OF, system=False)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        with server, mock.patch.object(pages, "PAGES", rows):
            thread.start()
            try:
                client = Http(server.server_address[1])
                status, _, html = client.send("GET", "/fixture-page?filter=sample")
                self.assertEqual(status, 200)
                self.assertIn("New page", html)
                self.assertIn("Fixture &lt;view&gt; &amp; more", html)
                self.assertEqual(Markup(html).current, ["/fixture-page"])
                self.assertEqual(Markup(html).links[-2:], ["/fixture-first", "/fixture-page"])
                for path in ("/fixture-pages", "/fixture-page/", "/%66ixture-page"):
                    self.assertEqual(client.send("GET", path)[0], 404)
                before = server.kept()
                self.assertEqual(client.post("/fixture-page", {})[0], 404)
                self.assertEqual(server.kept(), before)
                self.assertEqual(client.send("GET", "/fixture-page", host="example.invalid")[0], 403)
            finally:
                server.shutdown()
                thread.join(5)
        other.assert_not_called()
