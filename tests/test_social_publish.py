"""Offline contract for the locked, default-off Instagram publisher."""

import argparse
import io
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from campaign_tool import social_publish as social
from campaign_tool.social_instagram import BROWSERS, build_instagram

NOW = datetime.fromisoformat("2026-10-31T12:15:00-07:00")
DUE = "2026-10-31T12:00:00-07:00"
HANDLE = "cedar-demo"
TEST_KEY = "disposable-fixture"


def jpeg_header(height):
    return b"\xff\xd8\xff\xc0\0\x0b\x08" + height.to_bytes(2, "big") + b"\x04\x38\x01\x01\x11\0\xff\xd9"


class SimulatedCrash(BaseException):
    pass


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="instagram-test-"))
        self.root = Path(self.tmp) / "private"
        self.site = Path(self.tmp) / "site"
        self.site.mkdir()
        self.batch = Path(self.tmp) / "review"
        self.batch.mkdir()
        (self.batch / "index.html").touch()
        for ident in ("cedar", "oak"):
            (self.batch / f"{ident}.txt").write_text(f"Fictional {ident}\n7 trees", encoding="utf-8")
            (self.batch / f"{ident}-alt.txt").write_text("A fictional tree count", encoding="utf-8")
            for fmt, height in social.FORMATS.items():
                (self.batch / f"{ident}-{fmt}.svg").write_text(
                    f'<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="{height}">'
                    f'<foreignObject width="1080" height="{height}"><h1 xmlns="http://www.w3.org/1999/xhtml">7</h1>'
                    '</foreignObject></svg>', encoding="utf-8")
        self.requests = []
        self.published = []
        self.enterContext(patch.object(social, "_fetch", side_effect=self.graph))
        self.break_at = None
        self.failure = None
        self.username = HANDLE
        self.revoked = False
        self.wrong_picture = False
        self.public_requests = []
        self.hold = self.release = None

    def graph(self, request, limit):
        # The real adapter must construct these requests; no sockets are opened.
        address = urlsplit(request.full_url)
        self.assertEqual((address.scheme, address.netloc), ("https", "graph.facebook.com"))
        self.assertEqual(request.get_header("Authorization"), "Bearer " + TEST_KEY)
        self.assertNotIn(TEST_KEY, request.full_url)
        self.assertEqual(limit, social.MAX_JSON)
        form = parse_qs(request.data.decode()) if request.data else {}
        self.assertNotIn(TEST_KEY, str(form))
        path = address.path.removeprefix("/v27.0")
        self.requests.append((request.get_method(), path, parse_qs(address.query), form))
        if self.revoked:
            detail = io.BytesIO(json.dumps({"error": {"code": 190, "message": TEST_KEY}}).encode())
            raise HTTPError(request.full_url, 400, "provider detail", {}, detail)
        if path == self.break_at:
            if self.hold:
                self.hold.set()
                self.assertTrue(self.release.wait(5))
            if self.failure:
                raise self.failure
            return b"not a reply"
        if path == "/me/assigned_instagram_accounts":
            reply = {"data": [{"id": "321", "username": self.username}]}
        elif path == "/321/media":
            fmt = "story" if form.get("media_type") == ["STORIES"] else "feed"
            intent = self.root / "receipts" / f"cedar.{fmt}.intent"
            self.assertTrue(intent.is_file())
            reply = {"id": {"feed": "501", "story": "502"}[fmt]}
        elif path in ("/501", "/502"):
            reply = {"status_code": "FINISHED"}
        elif path == "/321/media_publish":
            container, = form["creation_id"]
            self.published.append(container)
            reply = {"id": {"501": "601", "502": "602"}[container]}
        elif path in ("/601", "/602"):
            reply = {"permalink": "https://www.instagram.com/p" + path + "/", "timestamp": "2026-10-31T19:15:00+0000"}
        else:
            self.fail(f"unexpected Graph path: {path}")
        return json.dumps(reply).encode()

    def public_bytes(self, url):
        self.public_requests.append(url)
        self.assertTrue(url.startswith(social.PUBLIC))
        if self.wrong_picture and len(self.public_requests) % 2 == 0:
            return b"not the reviewed JPEG"
        return (self.site / "campaign/ig" / url.rsplit("/", 1)[-1]).read_bytes()

    def run_action(self, action, instant=NOW, **options):
        args = argparse.Namespace(state_dir=self.root, action=action, **options)
        return social.run(args, now=instant, public_bytes=self.public_bytes, username=HANDLE)

    def connect(self):
        with patch.object(social.getpass, "getpass", return_value=TEST_KEY) as prompt:
            self.assertEqual(self.run_action("connect"), "connected; switch is off")
            prompt.assert_called_once_with("Instagram key: ")
        self.assertEqual(stat.S_IMODE((self.root / "key").stat().st_mode), 0o600)

    def queue(self, *, real=False):
        options = dict(batch=self.batch, first_due=DUE, cards=["cedar=7", "oak=7"])
        if real:
            self.assertEqual(self.run_action("queue", **options), "queued 2 approved card(s)")
        else:
            with (patch.object(social, "_browser", return_value="not invoked"),
                  patch.object(social, "_render_jpeg", side_effect=lambda _browser, _svg, height: jpeg_header(height))):
                self.assertEqual(self.run_action("queue", **options), "queued 2 approved card(s)")
        with self.assertRaisesRegex(social.Stop, "unique IDs|after existing"):
            self.run_action("queue", **options)

    def set_counts(self, value=7, checked="2026-10-31"):
        (self.root / "counts.json").write_text(json.dumps({"cedar": {"value": value, "checked_on": checked}}))

    def prepare(self):
        self.connect()
        self.queue()
        self.set_counts()
        self.assertEqual(self.run_action("stage", site=self.site), "staged 2 JPEG(s); not released")
        (self.root / "ON").touch()
        self.requests.clear()

    def test_full_path_and_second_run(self):
        self.assertEqual(self.run_action("publish"), "off")
        self.assertFalse(self.root.exists())
        self.prepare()
        self.assertEqual(self.run_action("check"), "connected")
        self.assertEqual(self.run_action("publish"), "published and read back")
        self.assertEqual(self.published, ["501", "502"])
        forms = [form for method, path, _, form in self.requests if method == "POST" and path == "/321/media"]
        self.assertEqual(set(forms[0]), {"image_url", "caption", "alt_text"})
        self.assertEqual(forms[0]["caption"], ["Fictional cedar\n7 trees"])
        self.assertEqual(set(forms[1]), {"image_url", "media_type"})
        for fmt, media in (("feed", "601"), ("story", "602")):
            receipt = json.loads((self.root / "receipts" / f"cedar.{fmt}.json").read_bytes())
            self.assertEqual((receipt["media_id"], receipt["permalink"]), (media, f"https://www.instagram.com/p/{media}/"))
            self.assertIn(("GET", f"/{media}", {"fields": ["permalink,timestamp"]}, {}), self.requests)
        paths = list((self.site / "campaign/ig").iterdir())
        self.assertEqual(len(paths), 2)
        for path in paths:
            self.assertEqual(path.stem, social._digest(path.read_bytes()))
        count = len(self.requests)
        self.assertEqual(self.run_action("publish"), "waiting: not due")
        self.assertEqual(len(self.requests), count)
        rows = json.loads((self.root / "queue.json").read_bytes())
        self.assertEqual(rows[1]["due"], "2026-11-02T12:00:00-08:00")  # daylight-saving transition
        self.assertEqual(self.run_action("disconnect"), "disconnected")
        self.assertFalse((self.root / "key").exists())
        with self.assertRaisesRegex(social.Stop, "not connected"):
            self.run_action("publish")
        self.assertEqual(len(self.requests), count)

    def test_a_folder_holding_other_files_is_refused_and_left_alone(self):
        self.root.mkdir(mode=0o700)
        other = self.root / "key"
        other.write_text("someone else's file")
        options = {"connect": {}, "check": {}, "disconnect": {}, "publish": {}, "status": {},
                   "queue": dict(batch=self.batch, first_due=DUE, cards=["cedar=7"]),
                   "stage": dict(site=self.site)}
        marker = self.root / social.MARKER
        elsewhere = Path(self.tmp) / "real-mark"
        elsewhere.write_bytes(social.MARK)
        elsewhere.chmod(0o600)

        def unrelated_file():
            marker.write_text("not ours")
            marker.chmod(0o600)

        for kind, make in (("none", lambda: None), ("directory", lambda: marker.mkdir(mode=0o700)),
                           ("other file", unrelated_file), ("link", lambda: marker.symlink_to(elsewhere))):
            make()
            names = sorted(p.name for p in self.root.iterdir())
            for action, extra in options.items():
                with self.subTest(mark=kind, action=action), patch.object(social.getpass, "getpass", return_value=TEST_KEY):
                    with self.assertRaisesRegex(social.Stop, "new or empty folder"):
                        self.run_action(action, **extra)
            self.assertEqual(sorted(p.name for p in self.root.iterdir()), names)
            self.assertEqual(other.read_text(), "someone else's file")
            if marker.is_dir():
                marker.rmdir()
            else:
                marker.unlink(missing_ok=True)
        self.assertEqual(self.requests, [])
        other.unlink()
        self.connect()  # an empty folder may become the publisher's own
        self.assertEqual(self.run_action("disconnect"), "disconnected")

    def test_default_off_and_unsafe_key_stop_before_any_fetch(self):
        self.root.mkdir(mode=0o700)
        (self.root / social.MARKER).write_bytes(social.MARK)
        (self.root / social.MARKER).chmod(0o600)
        (self.root / "queue.json").write_text("not json")
        self.assertEqual(self.run_action("publish"), "off")
        (self.root / "ON").touch()
        with self.assertRaisesRegex(social.Stop, "not connected"):
            self.run_action("publish")
        key = self.root / "key"
        key.write_text(TEST_KEY)
        key.chmod(0o644)
        with self.assertRaisesRegex(social.Stop, "owner, or mode"):
            self.run_action("publish")
        key.unlink()
        key.symlink_to(self.root / "queue.json")
        with self.assertRaises(OSError):
            self.run_action("publish")
        self.assertEqual(self.requests + self.public_requests, [])

    def test_wrong_account_or_unavailable_hidden_prompt_never_stores_key(self):
        self.username = "different-demo"
        with patch.object(social.getpass, "getpass", return_value=TEST_KEY):
            with self.assertRaisesRegex(social.Stop, "not assigned"):
                self.run_action("connect")
        with patch.object(social.getpass, "getpass", side_effect=social.getpass.GetPassWarning):
            with self.assertRaisesRegex(social.Stop, "hidden prompt"):
                self.run_action("connect")
        self.assertFalse((self.root / "key").exists())

    def test_queue_refuses_wrong_count_without_committing_any_rows(self):
        with (patch.object(social, "_browser", return_value="not invoked"),
              patch.object(social, "_render_jpeg", side_effect=lambda _browser, _svg, height: jpeg_header(height))):
            with self.assertRaisesRegex(social.Stop, "caption count"):
                self.run_action("queue", batch=self.batch, first_due=DUE, cards=["cedar=7", "oak=6"])
            self.assertFalse((self.root / "queue.json").exists())
            (self.batch / "oak.txt").write_text("6 trees")
            with self.assertRaisesRegex(social.Stop, "picture count"):
                self.run_action("queue", batch=self.batch, first_due=DUE, cards=["cedar=7", "oak=6"])
            self.assertFalse((self.root / "queue.json").exists())

    def test_private_picture_text_in_either_format_cannot_be_queued_or_staged(self):
        for fmt, footer in (("feed", "jane.doe@example.invalid"),
                            ("story", "<span>jane.<b>doe</b>@example.invalid</span>")):
            with self.subTest(format=fmt):
                self.root = Path(self.tmp) / f"private-{fmt}"
                path = self.batch / f"cedar-{fmt}.svg"
                original = path.read_text(encoding="utf-8")
                edited = original.replace('</foreignObject>',
                                          f'<footer xmlns="http://www.w3.org/1999/xhtml">{footer}</footer></foreignObject>')
                path.write_text(edited, encoding="utf-8")
                try:
                    with (patch.object(social, "_browser", return_value="not invoked"),
                          patch.object(social, "_render_jpeg", side_effect=lambda _browser, _svg, height: jpeg_header(height)) as render):
                        with self.assertRaisesRegex(social.Stop, "^privacy lint: Instagram picture: email$"):
                            self.run_action("queue", batch=self.batch, first_due=DUE, cards=["cedar=7"])
                        render.assert_not_called()
                    self.assertFalse((self.root / "queue.json").exists())
                    self.assertEqual(self.run_action("stage", site=self.site), "no pending cards")
                    self.assertEqual(list(self.site.iterdir()), [])
                    self.assertEqual(self.requests, [])
                finally:
                    path.write_text(original, encoding="utf-8")

    def test_unrecognized_markup_cannot_render_unlinted_picture_content(self):
        path = self.batch / "cedar-feed.svg"
        original = path.read_text(encoding="utf-8")
        for injected in ('<style>h1::after{content:"unreviewed"}</style>', '<image href="data:image/png;base64,YQ=="/>'):
            with self.subTest(markup=injected):
                path.write_text(original.replace('</svg>', injected + '</svg>'), encoding="utf-8")
                with (patch.object(social, "_browser", return_value="not invoked"),
                      patch.object(social, "_render_jpeg") as render):
                    with self.assertRaisesRegex(social.Stop, "unrecognized reviewed SVG"):
                        self.run_action("queue", batch=self.batch, first_due=DUE, cards=["cedar=7"])
                    render.assert_not_called()
                self.assertFalse((self.root / "queue.json").exists())

    def test_due_recount_and_exact_public_bytes_stop_head_without_skipping(self):
        self.prepare()
        self.assertEqual(self.run_action("publish", datetime.fromisoformat("2026-10-31T11:59:59-07:00")),
                         "waiting: not due")
        (self.root / "counts.json").unlink()
        self.assertIn("recount", self.run_action("publish"))
        for value, checked in ((8, "2026-10-31"), (7, "2026-10-27"), (7, "2026-11-01"), (True, "2026-10-31")):
            self.set_counts(value, checked)
            self.assertIn("recount", self.run_action("publish"))
        self.assertEqual(self.public_requests, [])
        self.set_counts(checked="2026-10-28")  # exactly three Pacific calendar days
        self.wrong_picture = True
        for _ in range(2):
            self.assertEqual(self.run_action("publish"), "waiting: public JPEG missing or different")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.published, [])
        self.assertEqual((self.root / "alerts.log").read_text().splitlines(), [
            "cedar: not due", "cedar: recount missing, stale, or different", "cedar: public JPEG missing or different"])

    def test_timeout_after_intent_stops_every_future_run(self):
        self.prepare()
        self.break_at, self.failure = "/321/media_publish", TimeoutError(TEST_KEY)
        with self.assertRaisesRegex(social.Stop, "^unclear; reconcile before continuing$"):
            self.run_action("publish")
        self.assertTrue((self.root / "receipts/cedar.feed.intent").exists())
        self.assertFalse((self.root / "receipts/cedar.feed.json").exists())
        self.assert_refuses_replay()

    def test_crash_after_remote_publish_before_receipt_stops_story_and_replay(self):
        self.prepare()
        self.break_at, self.failure = "/601", SimulatedCrash()
        with self.assertRaises(SimulatedCrash):
            self.run_action("publish")
        self.assertEqual(self.published, ["501"])
        self.assert_refuses_replay()

    def test_malformed_story_readback_preserves_feed_receipt(self):
        self.prepare()
        self.break_at = "/602"
        with self.assertRaisesRegex(social.Stop, "^unclear"):
            self.run_action("publish")
        self.assertEqual(self.published, ["501", "502"])
        self.assertTrue((self.root / "receipts/cedar.feed.json").is_file())
        self.assertFalse((self.root / "receipts/cedar.story.json").exists())
        self.assert_refuses_replay()

    def assert_refuses_replay(self):
        count = len(self.requests)
        self.assertEqual(self.run_action("status"), "unclear")
        for _ in range(2):
            with self.assertRaisesRegex(social.Stop, "^unclear"):
                self.run_action("publish")
        self.assertEqual(len(self.requests), count)
        self.assertEqual((self.root / "alerts.log").read_text(), "cedar: unclear; reconcile before continuing\n")

    def test_revoked_key_stops_before_the_first_intent(self):
        self.prepare()
        self.revoked = True
        for action in ("publish", "check"):
            with self.assertRaisesRegex(social.Stop, "^key refused; connect again$"):
                self.run_action(action)
        self.assertEqual(self.published, [])
        self.assertFalse((self.root / "receipts").exists())
        self.assertEqual((self.root / "alerts.log").read_text(), "cedar: key refused; connect again\n")

    def test_two_concurrent_runs_cannot_both_reach_meta(self):
        self.prepare()
        self.break_at, self.hold, self.release = "/321/media_publish", threading.Event(), threading.Event()
        result = []

        def first():
            try:
                result.append(self.run_action("publish"))
            except BaseException as exc:
                result.append(exc)

        worker = threading.Thread(target=first)
        worker.start()
        try:
            self.assertTrue(self.hold.wait(5))
            count = len(self.requests)
            with self.assertRaisesRegex(social.Stop, "another social-publish command"):
                self.run_action("publish")
            self.assertEqual(len(self.requests), count)
        finally:
            self.release.set()
            worker.join(5)
        # Fake blocks before accepting media_publish; after releasing it can
        # deliberately return a malformed reply, which must park the queue.
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], social.Stop)
        self.assert_refuses_replay()

    def test_off_cli_creates_no_state_or_network_call(self):
        cmd = [sys.executable, "-B", "-m", "campaign_tool", "social-publish", "--state-dir", str(self.root), "publish"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "off\n", ""))
        self.assertFalse(self.root.exists())

    @unittest.skipUnless(any(map(shutil.which, BROWSERS)), "needs installed Chromium for JPEG rendering")
    def test_render_real_review_batch_as_two_jpegs(self):
        source = Path(self.tmp) / "fictional.json"
        source.write_text(json.dumps({"brand": "Cedar Demo", "site": "cedar.example/proof", "drafts": [
            {"id": "cedar", "kind": "stat", "public_reviewed": True, "label": "Cedar trees", "value": "7",
             "lead": "A fictional tree count", "context": "trees", "source": "Cedar register", "source_date": "2026-10-29",
             "url": "https://cedar.example/proof"}]}))
        # Exercise the actual offline renderer's SVGs, including the foreignObject text.
        build_instagram(Path(self.tmp), source, "approved", now=NOW)
        batch = Path(self.tmp) / "kit/instagram/approved"
        self.run_action("queue", batch=batch, first_due=DUE, cards=["cedar=7"])
        self.run_action("stage", site=self.site)
        row, = json.loads((self.root / "queue.json").read_bytes())
        for fmt, height in social.FORMATS.items():
            path = self.site / "campaign/ig" / (row[fmt] + ".jpg")
            self.assertGreater(len(social._jpeg(path.read_bytes(), height)), 10_000)
        self.assertEqual(self.requests, [])
