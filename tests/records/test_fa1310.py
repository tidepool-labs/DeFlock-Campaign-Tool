"""FA1310 full-module regressions. All records and policies are synthetic."""
import hashlib
import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.fixtures.fa1310.support import BASE, HOST, URL, Boundary, fresh, modules


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = fresh(tempfile.gettempdir(), "test-")
        self.boundary = Boundary(self.root)
        self.boundary.__enter__()
        self.addCleanup(self.boundary.__exit__, None, None, None)
        self.addCleanup(self.assertEqual, self.boundary.attempts, [])
        (self.Links, self.inventory_notice, self.BodyLinks, self.CollectionInventory,
         self.Scope, self.Queue, self.digest, self.root_lock) = modules()
        self.source = hashlib.sha256(b"FA1310 fictional notice").hexdigest()

    def notice(self, body):
        root = fresh(self.root, "notice-")
        queue = self.Queue(root / "queue")
        self.addCleanup(queue.close)
        with patch.object(queue, "inventory", wraps=queue.inventory) as calls:
            result = self.inventory_notice(queue, body=body, request_id="26-001",
                source_sha256=self.source, known_hosts={HOST})
        return result, [call.args[3] for call in calls.call_args_list], queue

    def discover(self, body):
        root = fresh(self.root, "collection-")
        queue = self.Queue(root / "queue")
        self.addCleanup(queue.close)
        inventory = self.CollectionInventory(queue, self.Scope(frozenset({HOST})))
        preserved = SimpleNamespace(message_id="synthetic-event", receipt_sha256=self.source,
                                    eml_sha256=self.source, attachments=[])
        with self.root_lock(root):
            inventory.register(preserved, {"producer": "synthetic-fa1310", "id": "26-001"})
            inventory.discover(preserved.message_id, [("body-1", body, "text/html")])
            before = list(map(tuple, queue.db.execute("SELECT * FROM export_body_links ORDER BY ordinal")))
            inventory.discover(preserved.message_id, [("body-1", body, "text/html")])
            self.assertEqual(before, list(map(tuple, queue.db.execute("SELECT * FROM export_body_links ORDER BY ordinal"))))
        rows = list(queue.db.execute("SELECT url_private,kind,reason FROM export_body_links ORDER BY ordinal"))
        self.assertEqual(queue.status()["attempts"], 0)
        self.assertEqual(queue.status()["versions"], 0)
        self.assertFalse(inventory.readiness(preserved.message_id)["publication_authorized"])
        return [tuple(row) for row in rows], queue

    def zero(self, body):
        result, calls, queue = self.notice(body)
        self.assertEqual(calls, [], "excluded HTML must not call queue.inventory")
        self.assertEqual(result, {"items": 0})
        self.assertEqual(queue.status()["items"], [])
        rows, queue = self.discover(body)
        self.assertEqual(rows, [])
        self.assertEqual(queue.status()["items"], [])


class Behavior(Fixture):
    def test_visible_identity_entity_and_replay(self):
        second = BASE + "/documents/456"
        body = '<main><a href="' + URL.replace("&", "&amp;") + '">file</a> ' + second + '</main>'
        result, calls, queue = self.notice(body)
        self.assertEqual(result, {"items": 2})
        self.assertEqual(calls, [URL, second])
        snapshot = list(map(tuple, queue.db.execute("SELECT * FROM portal_items ORDER BY id")))
        self.inventory_notice(queue, body=body, request_id="26-001", source_sha256=self.source, known_hosts={HOST})
        self.assertEqual(snapshot, list(map(tuple, queue.db.execute("SELECT * FROM portal_items ORDER BY id"))))
        self.assertEqual(queue.status()["attempts"], 0)
        self.assertEqual(queue.status()["versions"], 0)
        self.assertEqual([r[0] for r in self.discover(body)[0]], [URL, second])

    def test_script_zero(self):
        self.zero('<script>const documentLink = "' + URL + '";</script>')

    def test_style_zero(self):
        self.zero('<style>.file { background: url("' + URL + '"); }</style>')

    def test_parser_context_matrix(self):
        # HTMLParser treats script/style contents as CDATA, even apparent tags.
        for tag in ("script", "style", "ScRiPt", "StYlE"):
            for content in (URL, '</div>' + URL, '<a href="' + URL + '">file</a>',
                            '<style/>' + URL, '<script>' + URL):
                with self.subTest(tag=tag, content=content):
                    self.zero('<' + tag + '>' + content + '</' + tag + '>')
            with self.subTest(unclosed=tag):
                self.zero('<' + tag + '>' + URL + '<a href="' + URL + '">file</a>')
            with self.subTest(self_closing=tag):
                # Actual startendtag callback opens then closes the exclusion.
                self.assertEqual(self.notice('<' + tag + '/>' + URL + '<p>end</p>')[1], [URL])
                self.assertEqual([r[0] for r in self.discover('<' + tag + '/>' + URL + '<p>end</p>')[0]], [URL])
        self.assertEqual(self.notice('</script>' + URL + '<p>end</p>')[1], [URL])

    def test_incremental_callbacks_and_unrelated_endtag(self):
        for cls in (self.Links, self.BodyLinks):
            body = '<ScRiPt>' + URL + '</div><a href="' + URL + '">x</a></sCrIpT>'
            for width in (1, 2, 7, len(body)):
                parser = cls()
                for start in range(0, len(body), width):
                    parser.feed(body[start:start + width])
                # Visible URL tokenization across feed calls is unchanged; this
                # card tests the exclusion boundary, not a streaming URL buffer.
                parser.feed(URL)
                parser.close()
                self.assertEqual(parser.urls, [URL])
            parser = cls()
            parser.handle_starttag("script", [])
            parser.handle_endtag("div")
            parser.handle_starttag("a", [("href", URL)])
            parser.handle_data(URL)
            self.assertEqual(parser.urls, [])
            parser.handle_endtag("script")
            parser.handle_data(URL)
            self.assertEqual(parser.urls, [URL])

    def test_mixed_order_duplicate_href_and_http_exception(self):
        second = BASE + "/documents/456"
        http = "http://" + HOST + "/documents/789"
        body = ('<script>' + BASE + '/documents/999</script>' + URL.replace('&', '&amp;') +
                '<style>' + BASE + '/documents/888</style><a href="' + second + '">file</a>' +
                '<a href="' + BASE + '/documents/777" href="' + BASE + '/documents/666">ambiguous</a> ' + http)
        self.assertEqual(self.notice(body)[1], [URL, second])
        rows, queue = self.discover(body)
        self.assertEqual(rows, [(URL, "document", None), (second, "document", None),
                               ("sha256:" + self.digest(http.encode()), "blocked", "invalid_url")])
        self.assertEqual(len(queue.status()["items"]), 2)
        for tag in ("script", "style"):
            self.assertEqual(self.discover('<' + tag + '>' + http + '</' + tag + '>')[0], [])
        self.assertEqual(self.boundary.attempts, [])


class Isolation(unittest.TestCase):
    def test_shared_process_boundary_is_reversible(self):
        root = fresh(tempfile.gettempdir(), "reversible-")
        before = (dict(os.environ), sys.getprofile(), sys.dont_write_bytecode, tempfile.tempdir, open, subprocess.Popen)
        with Boundary(root):
            modules()
        after = (dict(os.environ), sys.getprofile(), sys.dont_write_bytecode, tempfile.tempdir, open, subprocess.Popen)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
