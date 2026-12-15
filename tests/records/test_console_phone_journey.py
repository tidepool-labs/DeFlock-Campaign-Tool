"""R4-DF-03: the organizer's decisions driven in a real browser at phone width (390 px) against a synthetic export.

The console is started the way the hosted decision page runs (``records panel --export-root DIR --run-id auto
--decisions-dir J``) over a synthetic export. A headless Chrome, sized and touch-emulated as a phone, opens the home
page, taps an approval card to edit or approve, opens Full review to reject, or uses Draft history to exercise the
legacy message-link form without putting it back on Home. Real taps and typing preserve the journal contract across
those routes. Each decision must end as exactly one line of the decision journal and as "pending apply" on the
page; the export and the live project must stay untouched. Until now these decisions were only tested by posting forms
straight to the server, so a missing field, a control off screen or a page wider than the phone went unnoticed.

The browser is driven over the Chrome DevTools Protocol with the standard library only (no Selenium or Playwright
package). Chrome is found on PATH (GitHub's ubuntu runners ship google-chrome) or in DEFLOCK_TEST_CHROME. With no
browser the tests are skipped, unless DEFLOCK_REQUIRE_BROWSER=1 makes that a failure.

The approval signature typed here is placeholder text: the journal never verifies a signature (the next records run
does, see console_journal), so nothing here proves a signature check.

Nothing is intercepted or rewritten: every request is the browser's own, so the console's Origin check sees
exactly what a phone sends.
"""
import base64
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
import unittest
import urllib.request
from collections import deque
from contextlib import suppress
from pathlib import Path

from campaign_tool.records import approval_queue as aq
from campaign_tool.records import console_journal
from campaign_tool.records.outcomes import unmatched
from tests.records.test_console_export import tree_state
from tests.records.test_console_journal import Journal
from tests.records.test_console_model import RUN

WIDTH, HEIGHT = 390, 844
BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome")
SIGNATURE = "-----BEGIN SSH SIGNATURE-----\nU1NIU0lHplaceholderOnlyNotVerifiedHere\n-----END SSH SIGNATURE-----"
TIMEOUT = 30
STARTUP_TIMEOUT = TIMEOUT


def find_browser():
    named = os.environ.get("DEFLOCK_TEST_CHROME")
    if named:
        return named if os.access(named, os.X_OK) else None
    return next(filter(None, map(shutil.which, BROWSERS)), None)

# AGE-3184: a choice saved on the phone, as G reads it (the saved note itself is in Technical details).
SAVED = "Your choice is saved but not used yet. A later records update may use it or turn it down."


class CdpError(Exception):
    pass


def remaining_time(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("CDP deadline expired")
    return remaining


class WebSocket:
    """The least of RFC 6455 that the DevTools endpoint needs: one text message out, one text message in."""

    def __init__(self, host, port, path):
        deadline = time.monotonic() + TIMEOUT
        self.sock = socket.create_connection((host, port), timeout=remaining_time(deadline))
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            request = ("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key)).encode()
            self._send(request, deadline)
            self.buffer = b""
            while b"\r\n\r\n" not in self.buffer:
                self.buffer += self._chunk(deadline)
            head, _, self.buffer = self.buffer.partition(b"\r\n\r\n")
            if b" 101 " not in head.split(b"\r\n")[0]:
                raise CdpError("websocket refused: %r" % head[:80])
        except BaseException:
            self.close()
            raise

    def _send(self, data, deadline):
        self.sock.settimeout(remaining_time(deadline))
        self.sock.sendall(data)

    def _chunk(self, deadline):
        self.sock.settimeout(remaining_time(deadline))
        data = self.sock.recv(65536)
        if not data:
            raise CdpError("browser closed the connection")
        return data

    def _take(self, count, deadline):
        remaining_time(deadline)  # Buffered fragments and pings cannot restart the clock either.
        while len(self.buffer) < count:
            self.buffer += self._chunk(deadline)
        data, self.buffer = self.buffer[:count], self.buffer[count:]
        return data

    def send(self, text, deadline):
        data = text.encode()
        size = len(data)
        head = bytes([0x81])
        if size < 126:
            head += bytes([0x80 | size])
        elif size < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", size)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", size)
        mask = os.urandom(4)
        self._send(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)), deadline)

    def recv(self, deadline):
        message = b""
        while True:
            first, second = self._take(2, deadline)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack(">H", self._take(2, deadline))[0]
            elif size == 127:
                size = struct.unpack(">Q", self._take(8, deadline))[0]
            payload = self._take(size, deadline)  # a server never masks
            opcode = first & 0x0F
            if opcode == 0x8:
                raise CdpError("browser closed the websocket")
            if opcode == 0x9:  # ping: answer with the same payload
                mask = os.urandom(4)
                self._send(bytes([0x8A, 0x80 | len(payload)]) + mask +
                           bytes(b ^ mask[i % 4] for i, b in enumerate(payload)), deadline)
                continue
            if opcode in (0x0, 0x1, 0x2):
                message += payload
                if first & 0x80:
                    return message.decode()

    def close(self):
        self.sock.close()


class Phone:
    """One headless Chrome with one tab sized and touch-emulated as a 390 px phone."""

    def __init__(self, binary):
        self.profile = None
        self.process = None
        self.ws = None
        self.counter = 0
        self.events = []
        # Leave room for Chrome's per-process directory and SingletonSocket
        # under the 107-byte Unix-domain socket path limit.
        for root in (tempfile.gettempdir(), os.environ.get("TMP"), "/tmp"):
            if root:
                short_root = os.path.realpath(root)
                if (len(os.fsencode(short_root)) <= 60 and os.path.isdir(short_root)
                        and os.access(short_root, os.W_OK | os.X_OK)):
                    break
        else:
            raise CdpError("no writable temporary directory short enough for Chrome's SingletonSocket")
        for attempt in (1, 2):
            started = time.monotonic()
            profile = self.profile = tempfile.mkdtemp(prefix="dfp-", dir=short_root)
            stderr_path = Path(profile) / "chrome.stderr"
            try:
                with stderr_path.open("wb") as stderr:
                    process = self.process = subprocess.Popen(
                        [binary, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                         "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                         "--disable-background-networking", "--password-store=basic", "--remote-debugging-port=0",
                         "--user-data-dir=" + profile, "about:blank"],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr, start_new_session=True,
                        env=dict(os.environ, TMPDIR=short_root))
                port = self._debug_port(process, Path(profile) / "DevToolsActivePort", started + STARTUP_TIMEOUT)
                if port is not None:
                    self._connect(port)
                    return
                if attempt == 2:
                    raise CdpError("the browser never opened its debugging port")
            except (CdpError, OSError) as exc:
                elapsed = time.monotonic() - started
                try:
                    with stderr_path.open(encoding="utf-8", errors="replace") as stderr:
                        tail = "".join(deque(stderr, maxlen=20)).rstrip()
                except OSError as error:
                    tail = f"(unavailable: {error})"
                finally:
                    self.close()
                raise CdpError(f"{exc} (attempt {attempt}/2, elapsed {elapsed:.2f}s)\n"
                               f"Chrome stderr (last 20 lines):\n{tail or '(empty)'}") from exc
            except BaseException:
                self.close()
                raise
            self.close()  # Only a port deadline can reach the next launch.

    def _connect(self, port):
        with urllib.request.urlopen("http://127.0.0.1:%d/json/list" % port, timeout=TIMEOUT) as response:
            page = next(t for t in json.load(response) if t["type"] == "page")
        self.ws = WebSocket("127.0.0.1", port, "/devtools/page/" + page["id"])
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("Emulation.setDeviceMetricsOverride", width=WIDTH, height=HEIGHT, deviceScaleFactor=3, mobile=True)
        self.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=1)

    @staticmethod
    def _debug_port(process, marker, deadline):
        while True:
            try:
                lines = marker.read_text().splitlines()
                if len(lines) >= 2:
                    return int(lines[0])
            except (OSError, ValueError):
                pass
            if process.poll() is not None:
                raise CdpError("the browser exited at start (code %s)" % process.returncode)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(0.05, remaining))

    def close(self):
        try:
            if self.ws is not None:
                self.ws.close()
                self.ws = None
        finally:
            try:
                if self.process is not None:
                    process, self.process = self.process, None
                    deadline = time.monotonic() + 20
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGTERM)
                    with suppress(subprocess.TimeoutExpired):
                        process.wait(10)
                    # Chrome can leave children behind even if its leader already exited.
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    try:
                        process.wait(max(0, deadline - time.monotonic()))
                    except subprocess.TimeoutExpired as exc:
                        raise CdpError("Chrome did not exit after SIGKILL (20s cleanup budget)") from exc
            finally:
                if self.profile is not None:
                    shutil.rmtree(self.profile)
                    self.profile = None

    def call(self, method, **params):
        deadline = time.monotonic() + TIMEOUT
        ws = self.ws
        if ws is None:
            raise CdpError("CDP websocket is not connected")
        mine = self._next_id()
        try:
            ws.send(json.dumps({"id": mine, "method": method, "params": params}), deadline)
            while True:
                remaining_time(deadline)
                message = json.loads(ws.recv(deadline))
                remaining_time(deadline)
                if message.get("id") == mine:
                    if "error" in message:
                        raise CdpError("%s: %s" % (method, message["error"]))
                    return message["result"]
                if "method" in message:
                    self.events.append(message["method"])
        except TimeoutError as exc:
            raise CdpError(f"{method}: timed out waiting for CDP ({TIMEOUT}s deadline)") from exc

    def _next_id(self):
        self.counter += 1
        return self.counter

    def js(self, expression):
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in result:
            raise CdpError("script failed: %s" % json.dumps(result["exceptionDetails"])[:300])
        return result["result"].get("value")

    def wait_for(self, expression, what):
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            try:
                if self.js(expression):
                    return
            except CdpError as exc:
                # A tap can replace the execution context during this poll. Retry
                # only that navigation race, still under the original deadline.
                if not str(exc).startswith("Runtime.evaluate:") or "Inspected target navigated or closed" not in str(exc):
                    raise
            time.sleep(0.05)
        raise CdpError("timed out waiting for " + what)

    def open(self, url):
        self.call("Page.navigate", url=url)
        self.settled()

    def settled(self):
        """The page now showing is a fresh, completely loaded document (not the one a tap started from)."""
        self.wait_for("document.readyState === 'complete' && !window.__old", "the page to load")

    def tap(self, target, *, settle=False):
        """A real touch at the middle of the control. It must be on screen and hit-testable there: whatever is
        really at that point has to be the control (or inside it), or the tap would land on something else."""
        box = self.js("""(() => {
            const el = (%s);
            if (!el) return null;
            el.scrollIntoView({block: 'center', inline: 'center'});
            const r = el.getBoundingClientRect();
            const x = r.left + r.width / 2, y = r.top + r.height / 2;
            const hit = document.elementFromPoint(x, y);
            return {x: x, y: y, w: r.width, h: r.height, inside: x >= 0 && y >= 0 && x < innerWidth && y < innerHeight,
                    hit: !!hit && (hit === el || el.contains(hit) || hit.contains(el))};
        })()""" % target)
        if box is None:
            raise CdpError("no such control: " + target)
        if not (box["inside"] and box["hit"]):
            raise CdpError("control cannot be tapped at %d px wide: %s %r" % (WIDTH, target, box))
        if settle:
            self.js("window.__old = true")
        point = [{"x": box["x"], "y": box["y"], "id": 1}]
        self.call("Input.dispatchTouchEvent", type="touchStart", touchPoints=point)
        self.call("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
        if settle:
            self.settled()
        return box

    def type_into(self, target, text):
        """Tap the field (focus by touch), clear what it holds and type the text as the keyboard would insert it."""
        self.tap(target)
        if not self.js("(%s) === document.activeElement" % target):
            raise CdpError("the tap did not focus the field: " + target)
        self.js("(%s).select()" % target)
        self.call("Input.insertText", text=text)

    def text(self):
        return self.js("document.body.innerText")


def by_label(text):
    """The control a person would find by its visible label (a label's text, whole or leading)."""
    return ("[...document.querySelectorAll('label')].filter(l => l.textContent.trim().startsWith(%s))"
            ".map(l => l.control)[0]" % json.dumps(text))


def link_choice(value):
    return "document.querySelector('a.request-choice[href$=' + JSON.stringify('choice=' + encodeURIComponent(%s)) + ']')" % json.dumps(value)


def submit_of(action):
    return "document.querySelector('button[formaction=\"%s\"], form[action=\"%s\"] button[type=submit]:not([formaction])')" % (action, action)


def link_to(path):
    return "document.querySelector('a[href=\"%s\"]')" % path


class PhoneJourney(Journal):
    """Synthetic export with three pending drafts and one received message to tie, served in journal mode."""

    def setUp(self):
        super().setUp()
        binary = find_browser()
        if binary is None:
            if os.environ.get("DEFLOCK_REQUIRE_BROWSER") == "1":
                self.fail("DEFLOCK_REQUIRE_BROWSER=1 but no Chrome or Chromium was found")
            self.skipTest("no Chrome or Chromium on PATH (set DEFLOCK_TEST_CHROME)")
        self.reject_id, self.edit_id, self.approve_id = (self.draft(n, "Please extend %d." % n) for n in (11, 12, 13))
        self.tie_id = self.message_link()
        self.make_export()
        self.up()
        self.root_before, self.live_before = tree_state(self.root), tree_state(self.live)
        self.base = "http://127.0.0.1:%d" % self.server.server_port
        # Registered after the server's own cleanup, so it runs first: the browser's idle keep-alive connections
        # must be gone before the server is closed or closing waits for them.
        self.phone = Phone(binary)
        self.addCleanup(self.phone.close)

    def draft(self, n, body):
        aq.add_draft(self.live, item_id="%064x" % n, kind="reply-extension", agency_id="caltrans", request_id="req-%d" % n,
                     body=body, evidence={"source": "test"}, source_run_id=RUN)
        return aq.draft_id("%064x" % n, "reply-extension")

    def message_link(self):
        sha = "ab" * 32
        options = [{"request_id": "req-b", "agency_id": "caltrans"}, {"request_id": "req-a", "agency_id": "caltrans"}]
        aq.queue_message_links(self.live, RUN, [unmatched._draft(
            {"message_sha256": sha, "received_date": "2026-11-09", "sender_domain": "caltrans.example",
             "attachment_count": 1, "candidates": options, "agency_id": "caltrans"})])
        return aq.draft_id(sha, "message_link")

    # ---- what every phone step checks -------------------------------------------------------------------------

    def fits(self, where):
        width = self.phone.js("({view: innerWidth, page: document.documentElement.scrollWidth, "
                              "meta: !!document.querySelector('meta[name=viewport]')})")
        self.assertEqual(width["view"], WIDTH, where)
        self.assertTrue(width["meta"], where + ": no viewport meta tag")
        self.assertLessEqual(width["page"], WIDTH, "%s: the page is wider than the phone (%s px)" % (where, width["page"]))

    def at(self, path):
        self.assertEqual(self.phone.js("location.pathname + location.search"), path)
        self.fits(path.split('?')[0])

    def open_home(self):
        self.phone.open(self.base + "/")
        self.at("/")

    def start_at(self, item_id):
        """An approval card must reach that exact draft, not the first item in the queue."""
        self.open_home()
        path = "/approve?id=" + item_id
        self.phone.tap(link_to(path), settle=True)
        self.at(path)

    def entries(self):
        return self.lines()

    def only_new_entry(self, count_before, **expected):
        entries = self.entries()
        self.assertEqual(len(entries), count_before + 1, entries)
        entry = entries[-1]
        for key, value in expected.items():
            self.assertEqual(entry[key], value, key)
        self.assertEqual((entry["schema"], entry["actor"], entry["source_project_id"], entry["export_run_id"]),
                         (console_journal.SCHEMA, "operator", self.pid, RUN))
        return entry

    def nothing_else_changed(self):
        self.assertEqual(tree_state(self.root), self.root_before, "the export changed")
        self.assertEqual(tree_state(self.live), self.live_before, "the live project changed")

    # ---- the four decisions -----------------------------------------------------------------------------------

    def test_reject_with_a_reason(self):
        self.start_at(self.reject_id)
        path = "/review?id=" + self.reject_id
        self.phone.tap(link_to(path), settle=True)
        self.at(path)
        before = self.entries()
        self.phone.type_into(by_label("Why not?"), "   ")  # spaces pass the phone's own check, not the server's
        self.phone.tap(submit_of("/approvals/reject"), settle=True)
        self.assertEqual(self.entries(), before)
        self.assertIn("Say why you are turning it down", self.phone.text())
        self.fits("refused reject")
        self.phone.type_into(by_label("Why not?"), "Not our request: wrong agency")
        self.phone.tap(submit_of("/approvals/reject"), settle=True)
        entry = self.only_new_entry(len(before), action="reject", target_id=self.reject_id, route="/approvals/reject",
                                    value="Not our request: wrong agency", revision_seen=0)
        self.assertNotIn("choice", entry)
        self.assertEqual(self.phone.js("location.pathname + location.search"), "/review?id=" + self.reject_id)
        self.assertIn(SAVED, self.phone.text())
        self.fits("after reject")
        self.nothing_else_changed()

    def test_edit_the_draft_text(self):
        self.start_at(self.edit_id)
        before = self.entries()
        self.assertEqual(before, [])
        new_text = "Please extend the deadline by ten days.\nThank you."
        self.phone.type_into(by_label("Draft text"), new_text)
        self.phone.tap(submit_of("/approvals/edit"), settle=True)
        entry = self.only_new_entry(0, action="edit", target_id=self.edit_id, route="/approvals/edit", value=new_text,
                                    revision_seen=0)
        self.assertNotIn("choice", entry)
        self.assertIn(SAVED, self.phone.text())
        self.fits("after edit")
        self.nothing_else_changed()

    def test_tie_a_message_to_a_request(self):
        self.open_home()
        path = "/review?id=" + self.tie_id
        # The legacy form remains reachable, but routine matches are no longer Home decisions.
        for hidden in (path, "/approve?id=" + self.tie_id):
            self.assertIsNone(self.phone.js(link_to(hidden)))
        self.phone.tap("document.querySelector('.tabs .more > summary')")
        self.phone.tap(link_to("/drafts"), settle=True)
        self.at("/drafts")
        self.phone.tap(link_to(path), settle=True)
        self.at(path)
        page = self.phone.text()
        self.assertIn("Which request does this message answer?", page)
        before = self.entries()
        labels = self.phone.js("Array.from(document.querySelectorAll('a.request-choice'), link => {"
                               "const rect = link.getBoundingClientRect();"
                               "return {height: rect.height, width: rect.width};})")
        self.assertEqual(len(labels), 2)
        for rect in labels:
            self.assertGreaterEqual(rect['height'], 44, 'request choice link is too short to tap')
            self.assertGreaterEqual(rect['width'], 44, 'request choice link is too narrow to tap')
        self.assertIsNone(self.phone.js("document.getElementById('approval-payload')"), "signable text before a selection")
        self.phone.tap(link_choice("req-b"), settle=True)  # step two: the exact text for this one request
        self.assertIn("choice: req-b (agency caltrans)",
                      self.phone.js("document.getElementById('approval-payload').textContent"))
        self.phone.type_into(by_label("Your signature"), SIGNATURE)
        self.phone.tap(submit_of("/approvals/approve"), settle=True)
        entry = self.only_new_entry(len(before), action="approve", target_id=self.tie_id, route="/approvals/approve",
                                    value=SIGNATURE, revision_seen=0, choice="req-b")
        self.assertEqual(entry["choice"], "req-b")
        self.assertIn(SAVED, self.phone.text())
        self.fits("after tie")
        self.nothing_else_changed()

    def test_approve_with_a_signature(self):
        self.start_at(self.approve_id)
        before = self.entries()
        self.phone.type_into(by_label("Your signature"), SIGNATURE)
        self.phone.tap(submit_of("/approvals/approve"), settle=True)
        entry = self.only_new_entry(len(before), action="approve", target_id=self.approve_id, route="/approvals/approve",
                                    value=SIGNATURE, revision_seen=0)
        self.assertNotIn("choice", entry)
        # AGE-3184 one journey: the approved letter goes away; Approve says it is saved and shows the next letter.
        self.assertEqual(self.phone.js("location.pathname + location.search"), "/approve?done=" + self.approve_id)
        self.assertIn("Your approval is saved. The system has not checked it yet", self.phone.text())
        self.assertIn("Open the letter you just approved", self.phone.text())
        self.fits("after approve")
        self.nothing_else_changed()


if __name__ == "__main__":
    unittest.main()
