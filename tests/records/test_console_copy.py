"""G-facing console pages speak plain English (AGE-3184; G 12-12: no jargon, codes, hashes, run ids or internal labels).

Contract: on each page G works from, the text a reader sees outside the "Run details and caveats" box has no
internal term, code, hash or run id. The believable bug this catches: a renderer prints a raw stage or kind code
("follow_up_drafted", "followup-missing-records"), a run id, a digest or a word such as "queue" straight from the
data files. Add each page family to PAGES as its plain-English redesign lands.
"""
import http.client
import re
import tempfile
import threading
import unittest
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path

from campaign_tool.records import admin_panel as ap
from tests.records.test_console_board import RUN, build

BANNED = re.compile(
    r"\b(?:queue[sd]?|revisions?|export(?:ed|s)?|snapshots?|tie[sd]?|UTC|run id|sha256|hash(?:es)?|digests?"
    r"|schema|json|payload|token|slug)\b"
    r"|\b[A-Za-z]+_[A-Za-z0-9_]+\b"  # snake_case codes and run ids such as run_1
    r"|\b[a-z]+(?:-[a-z]+){2,}\b"  # kebab-case kinds such as followup-missing-records
    r"|\b[0-9a-f]{12,}\b", re.I)  # digests and ids
PAGES = ("/board", "/board?filter=overdue", "/board?filter=waiting", "/board?filter=ours", "/board?filter=closed",
         "/findings", "/findings/review")
_VOID = {"br", "input", "meta", "img", "hr", "link", "wbr", "source", "col"}


class _Visible(HTMLParser):
    """Visible text, leaving out styles, scripts and the collapsed boxes kept for debugging: "Run details and
    caveats" (run-details) and "Technical details" / "Text to sign" (tech)."""
    def __init__(self):
        super().__init__()
        self.stack, self.hidden, self.parts = [], 0, []

    def handle_starttag(self, tag, attrs):
        self.parts.append(" ")
        if tag in _VOID:
            return
        hide = tag in ("style", "script", "title") or (
            tag == "details" and bool({"run-details", "tech"} & set((dict(attrs).get("class") or "").split())))
        self.stack.append(hide)
        self.hidden += hide

    def handle_endtag(self, tag):
        if tag not in _VOID and self.stack:
            self.hidden -= self.stack.pop()

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def visible_text(page):
    parser = _Visible()
    parser.feed(page)
    return re.sub(r"\s+", " ", "".join(parser.parts))


def banned_words(page):
    return sorted({m.group(0) for m in BANNED.finditer(visible_text(page))})


class PlainWords(unittest.TestCase):
    def test_checker_flags_internal_words_and_skips_only_the_debug_boxes(self):
        page = ('<style>.a_b{}</style><p>Stage follow_up_drafted, kind followup-missing-records, run run_1, '
                'id %s, in the queue.</p><details class="run-details"><summary>Run details</summary>'
                '<p>Run run_2 sha256</p></details><details class="tech"><summary>Technical details</summary>'
                '<pre>finding-review-v1 %s</pre></details><details><summary>Open</summary><p>run_3</p></details>'
                '<p>Shown again: snapshot</p>' % ("ab" * 32, "cd" * 32))
        self.assertEqual(banned_words(page), sorted(["follow_up_drafted", "followup-missing-records", "run_1",
                                                     "ab" * 32, "queue", "snapshot", "run_3"]))
        self.assertEqual(banned_words("<p>Wait for their answer. Past due · 4 requests. Follow-up sent.</p>"), [])

    def test_g_facing_pages_use_plain_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            build(project)
            server = ap.build_server(project, RUN, actor="op", system=False)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                for path in PAGES:
                    with self.subTest(path=path):
                        with closing(http.client.HTTPConnection("127.0.0.1", server.server_address[1],
                                                                timeout=10)) as conn:
                            conn.request("GET", path)
                            response = conn.getresponse()
                            page = response.read().decode()
                        self.assertEqual(response.status, 200)
                        self.assertEqual(banned_words(page), [])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
