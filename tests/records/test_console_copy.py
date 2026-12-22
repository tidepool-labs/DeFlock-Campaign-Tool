"""G-facing console pages speak plain English (AGE-3184; G 12-12: no jargon, codes, hashes, run ids or internal labels).

Contract: on each page G works from, the text a reader sees outside the "About this data" box has no
internal term, code, hash or run id. The believable bug this catches: a renderer prints a raw stage or kind code
("follow_up_drafted", "followup-missing-records"), a run id, a digest or a word such as "queue" straight from the
data files. Add each page family to PAGES as its plain-English redesign lands. No upper-case words either (shouted_words):
the console's privacy line and status labels read as plain sentences.
"""
import csv
import http.client
import json
import re
import tempfile
import threading
import unittest
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path

from campaign_tool.records import agency_retention
from campaign_tool.records.outcomes import unmatched
from tests.records.export_console import serve_export
from tests.records.test_console_board import RUN, build, put

BANNED = re.compile(
    r"\b(?:queue[sd]?|revisions?|export(?:ed|s)?|snapshots?|tie[sd]?|UTC|run id|sha256|hash(?:es)?|digests?"
    r"|schema|json|payload|token|slug)\b"
    r"|\b[A-Za-z]+_[A-Za-z0-9_]+\b"  # snake_case codes and run ids such as run_1
    r"|\b[a-z]+(?:-[a-z]+){2,}\b"  # kebab-case kinds such as followup-missing-records
    r"|\b(?![0-9]+(?:-[a-z]+)+\b)(?=[\w-]*[0-9])(?=[\w-]*[A-Za-z])[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+\b"  # reference
    # codes such as R-1, L-R-1, EMAIL-20260824-ATASCADERO or R010689-073026 (a plain count such as 30-day is fine)
    r"|\b[0-9a-f]{12,}\b", re.I)  # digests and ids
PAGES = ("/board", "/board?filter=overdue", "/board?filter=waiting", "/board?filter=ours", "/board?filter=closed",
         "/findings", "/findings/review", "/agency?agency=alpha-pd", "/agency?agency=tracker%3Abeta%20sheriff%20%2F%20coroner",
         "/settings", "/calendar",
         # AGE-3184: every other page in the 27-page audit and the menus, so a new page or message with an internal word
         # fails here even when its own tests do not run the copy check.
         "/", "/approve", "/asks", "/automation", "/changes", "/comparison", "/coverage", "/dashboard", "/decisions",
         "/documents", "/drafts", "/facts", "/golive", "/health", "/jobs", "/motion", "/next-steps", "/ocr-review", "/oversight",
         "/packets", "/public-updates", "/redactions", "/runs", "/site-prs", "/stages", "/timeline")
RUN_KINDS = ("clean", "warn", "fail", "mixed", "pending")  # kinds of synthetic run report (test_console_run.make)
# The messages G gets for an incomplete link or an unknown page (AGE-3184 #2354), with their status.
ERROR_PAGES = {"/review": 400, "/document": 400, "/manual-event": 400, "/send": 404, "/phone/enrol": 404}
_VOID = {"br", "input", "meta", "img", "hr", "link", "wbr", "source", "col"}


class _Visible(HTMLParser):
    """Visible text, leaving out styles, scripts and the collapsed boxes kept for debugging: "About this data"
    (run-details) and "Technical details" / "Text to sign" (tech)."""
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


# Upper-case words read as shouting or as internal labels ("OVERDUE", "PRIVATE — REVIEW REQUIRED"). Short
# acronyms (PDF, PD) pass; these longer ones are names G already uses. Agency names are the office's own data,
# not console copy: the synthetic fixture spells them in capitals (test_console_board.row), so they are left out.
SHOUT = re.compile(r"\b(?!(?:CPRA|ALPR|FOIA)\b)[A-Z]{4,}\b")
FIXTURE_NAMES = ("TRACKER:BETA SHERIFF / CORONER", "BETA SHERIFF / CORONER", "ALPHA-PD")


def shouted_words(page, names=FIXTURE_NAMES):
    text = visible_text(page)
    for name in names:
        text = text.replace(name, " ")
    return sorted({m.group(0) for m in SHOUT.finditer(text)})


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
        # Request references as the live board showed them, and the fixture's own shapes (AGE-3184).
        self.assertEqual(banned_words("<p>Request EMAIL-20260824-ATASCADERO and R010689-073026, also L-R-1 and R-2.</p>"),
                         sorted(["EMAIL-20260824-ATASCADERO", "R010689-073026", "L-R-1", "R-2"]))
        self.assertEqual(banned_words("<p>A 30-day hold, a 14-day limit, a follow-up and Sep 20, 2026.</p>"), [])

    def test_shout_check_flags_upper_case_words_but_not_short_acronyms(self):
        page = ('<header><p class="notice">PRIVATE — REVIEW REQUIRED — NOT FOR PUBLICATION</p></header>'
                '<p>OVERDUE 30 days. NOT FOUND.</p><details class="tech"><summary>Technical details</summary>'
                '<p>SOURCE STATEMENT</p></details>')
        self.assertEqual(shouted_words(page), ["FOUND", "OVERDUE", "PRIVATE", "PUBLICATION", "REQUIRED", "REVIEW"])
        self.assertEqual(shouted_words("<p>Read the PDF from Alpha PD under the CPRA about ALPR cameras.</p>"), [])
        self.assertEqual(shouted_words("<p>ALPHA-PD is OVERDUE.</p>"), ["OVERDUE"])  # only the agency name is left out

    def test_g_facing_pages_use_plain_words(self):
        from tests.records.test_console_run import make  # imported here: that module imports this one
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            build(project)
            # Run reports, so the run history and each single-run page (/run?id=, review of #2365) show real rows:
            # a clean run, a warning with work for G, a failure, a mail-gap breakdown and an unsent summary.
            (project / "reports").mkdir()
            runs = []
            for i, kind in enumerate(RUN_KINDS):
                data = make(i, kind)
                put(project / "reports" / (data["run_id"] + ".json"), data)
                runs.append("/run?id=" + data["run_id"])
            pages = served(project, PAGES + tuple(runs), run_report_path=str(project / "run-report.json"))
            for path, (status, page) in pages.items():
                with self.subTest(path=path):
                    self.assertEqual(status, 200)
                    self.assertEqual(banned_words(page), [])
                    self.assertEqual(shouted_words(page), [])
            for path in runs:  # the page really showed that run, not a "could not be read" message
                self.assertIn("All runs", visible_text(pages[path][1]))
            for path, (status, page) in served(project, ERROR_PAGES).items():
                with self.subTest(path=path):
                    self.assertEqual(status, ERROR_PAGES[path])
                    self.assertTrue(visible_text(page).strip())
                    self.assertEqual(banned_words(page), [])
                    self.assertEqual(shouted_words(page), [])

    def test_agency_page_with_refusals_retention_and_matched_emails_uses_plain_words(self):
        # The fuller agency page: a refusal table, a retention table and matched emails with their correction button.
        # Internal codes, digests and the email fingerprints may only sit in the collapsed technical boxes.
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            build(project)
            items = project / "run-outputs" / RUN / "outcomes" / "response-items.json"
            doc = json.loads(items.read_text())
            for n, ask in enumerate(doc["requests"][0]["asks"], 1):
                ask.update(ask_id="ask-%d" % n, rating="withheld", evidence=[{"item_id": "i-%d" % n, "page": n,
                           "quote": "Withheld under Government Code section 9999."}])
            put(items, doc)
            with (project / "agency-retention.csv").open("w", newline="") as stream:
                writer = csv.DictWriter(stream, agency_retention.HEADER)
                writer.writeheader()
                writer.writerow(dict(agency="alpha-pd", system="ALPR", vendor="flock", data_layer="detections",
                                     stated_period="30 days", period_days="30", bound="exact", source_kind="order_form",
                                     quote="Synthetic retention statement.", doc_sha256="a" * 64, page="2",
                                     confidence="high", checked="VERIFIED-ORIGINAL"))
            unmatched.append_link(project, "11" * 32, "alpha-pd", "L-R-1", "t")
            (status, page), = served(project, ["/agency?agency=alpha-pd"]).values()
        self.assertEqual(status, 200)
        for shown in ("<th>The law they cited (we have not checked it)</th>",
                      '<td><a href="/document?id=aaaaaaaaaaaa">Order form, page 2</a></td>',
                      ">Wrong request</button>", "Email 1 is on request 1.", "<td>Request 1</td>",
                      "request reference L-R-1</li>", "Refusal 1: request reference R-1</li>"):
            self.assertIn(shown, page)
        self.assertIn("11" * 6, page)  # the fingerprint is kept for checking, in the technical box only
        self.assertEqual(banned_words(page), [])
        self.assertEqual(shouted_words(page), [])


def served(project, paths, **options):
    """GET each path from the real console over loopback: {path: (status, body)}."""
    server = serve_export(project, RUN, actor="op", system=False, **options)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    out = {}
    try:
        for path in paths:
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)) as conn:
                conn.request("GET", path)
                response = conn.getresponse()
                out[path] = (response.status, response.read().decode())
    finally:
        server.shutdown()
        server.server_close()
    return out


if __name__ == "__main__":
    unittest.main()
