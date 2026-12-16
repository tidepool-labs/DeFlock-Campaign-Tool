"""DFCON17-10: GET /findings lists every finding in every review state; /findings/review and console_findings.load are unchanged.

Owner contracts: (1) the all-findings page shows approved/rejected/deferred/other-held findings that the review page drops, and
never decides, signs or leaks anything; (2) console_findings.load keeps its exact pre-refactor output; (3) an unreadable analysis
view is said, never shown as 'no findings'. Reader states are controlled by replacing finding_review.list_findings per agency
(its real row shape); one test runs the real reader, route and page over the DF2007-06 analysis fixture.
"""
import html
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from campaign_tool.records import console_findings as cf, console_page_findings as page, finding_review as fr
from tests.records.test_console_copy import banned_words
from tests.records.test_console_export import tree_state
from tests.records.test_console_findings import FindingConsole

HOSTILE = "<script>alert(1)</script> & \"quoted\" " + "x" * 300 + " /home/user/secret/path " + "ab" * 32
SHA = "c" * 64
REAL = fr.list_findings
PAYLOAD = "finding-review-v1\nPRIVATE-PAYLOAD-TEXT"


def row(agency, finding, state, hold, claim, **extra):
    base = {"agency": agency, "finding_id": finding, "review_state": state, "reason": None, "hold_code": hold, "f4_verdict": "confirm",
            "topic": "topic of " + finding, "claim": claim, "fact_ids": "F1", "rule_ids": "", "finding_sha256": SHA[:-1] + finding[-1],
            "payload": PAYLOAD, "facts": [{"fact_id": "F1", "source_sha256": "%02d" % int(finding[-1]) * 32, "page": 3, "quote": "SECRET-QUOTE"}]}
    base.update(extra)
    return base


ROWS = {"alpha-pd": [row("alpha-pd", "N1", "unreviewed", "FINDING_UNREVIEWED", "Waiting claim."),
                     row("alpha-pd", "N2", "approved", None, "Approved claim."),
                     row("alpha-pd", "N3", "rejected", "FINDING_REJECTED", "Rejected claim.", reason="PRIVATE-REASON"),
                     row("alpha-pd", "N4", "deferred", "FINDING_REVIEW_DEFERRED", "Deferred claim.")],
        "beta-sheriff": [  # an early-held row carries no topic, claim, facts, hash or payload; one more has malformed optional metadata
            {"agency": "beta-sheriff", "finding_id": "N5", "review_state": "unreviewed", "reason": None,
             "hold_code": "EVIDENCE_SOURCE_UNKNOWN", "f4_verdict": "unavailable"},
            row("beta-sheriff", "N6", "unreviewed", "FINDING_UNREVIEWED", HOSTILE, facts=[{"fact_id": "F9", "source_sha256": "nothex", "page": "x/y"}])]}


def fake_list(root, *, agency=None):
    if isinstance(ROWS.get(agency), Exception):
        raise ROWS[agency]
    return [dict(r) for r in ROWS[agency]]


def old_load(root, list_findings):
    """The pre-refactor console_findings.load, kept verbatim as the independent expectation."""
    try:
        names = sorted(p.parent.name for p in Path(root).glob("agencies/*/review-config.json"))
        rows, broken = [], 0
        for slug in names:
            try:
                rows += list_findings(root, agency=slug)
            except (fr.FindingReviewError, OSError, ValueError, KeyError, TypeError):
                broken += 1
    except (OSError, ValueError):
        return {"state": "unavailable", "code": "finding_inputs_unavailable"}
    if broken and broken == len(names):
        return {"state": "unavailable", "code": "finding_inputs_unavailable"}
    waiting = [r for r in rows if r.get("hold_code") == "FINDING_UNREVIEWED" and r.get("payload") and r.get("finding_sha256")]
    count = lambda state: sum(1 for r in rows if r["review_state"] == state)  # noqa: E731
    return {"state": "ok", "rows": waiting, "rejected": count("rejected"), "deferred": count("deferred"), "broken": broken,
            "other": len(rows) - len(waiting) - count("rejected") - count("deferred")}


class Handler:
    def __init__(self, path, root):
        self.path, self.server, self.pin, self.sent = path, SimpleNamespace(analysis_root=root, decisions_dir=None), None, None

    def _send(self, status, body, **_):
        self.sent = (status, body)

    def _fail(self, status, *_):
        self.sent = (status, "")

    def csrf_token(self):
        raise AssertionError("a read-only page asks for no token")


def get_findings(root, path="/findings"):
    handler = Handler(path, root)
    assert page.serve(handler) is True
    assert handler.sent is not None
    return handler.sent


def get_review(root):
    handler = Handler("/findings/review", root)
    assert cf.serve(handler) is True
    return handler.sent[1]


class AnalysisRoot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)
        for slug in ROWS:
            (Path(self.root) / "agencies" / slug).mkdir(parents=True)
            (Path(self.root) / "agencies" / slug / "review-config.json").write_text("{}")
        patcher = mock.patch.object(fr, "list_findings", fake_list)
        patcher.start()
        self.addCleanup(patcher.stop)


class AllFindings(AnalysisRoot):
    def test_all_findings_includes_every_state_without_changing_review(self):
        before = tree_state(self.root)
        status, body = get_findings(self.root)
        text = html.unescape(body)
        self.assertEqual(status, 200)
        for claim in ("Waiting claim.", "Approved claim.", "Rejected claim.", "Deferred claim.", "<script>alert(1)</script>"):
            self.assertIn(claim, text)
        for want in ("6 findings in every review state", "approved by you: 1", "rejected by you: 1",
                     "on hold: the review record could not be read: 1", "waiting for your review: 3",
                     "held for another reason (EVIDENCE_SOURCE_UNKNOWN): 1", "no hold: 1", "N5", "alpha-pd", "topic of N2",
                     "record 020202020202, page 3", "record unknown, page unknown", "unknown"):
            self.assertIn(want, text)
        self.assertEqual(body.count("review required; not publishable"), 5)  # every row but the approved one
        self.assertEqual(body.count("review complete; publication is a separate approval"), 1)
        self.assertEqual(body.count('<a href="/findings/review">review it</a>'), 2)  # only N1 and N6 are what /findings/review lists
        # The page's one task: open the review page, counting exactly what that page lists (N1, N6), not every held row.
        self.assertEqual(re.findall(r'<section class="task"><h2>([^<]+)</h2><p>([^<]+)</p><a class="task-primary" href="([^"]+)">',
                                    body), [("Next for you", "2 findings wait for your review.", "/findings/review")])
        self.assertEqual(body.count('class="task-primary"'), 1)
        for private in ("PRIVATE-REASON", "PRIVATE-PAYLOAD-TEXT", "SECRET-QUOTE"):
            self.assertNotIn(private, body)
        self.assertEqual(tree_state(self.root), before)  # nothing created, locked or written under the root
        self.assertFalse(os.path.lexists(os.path.join(self.root, ".analysis")))
        review = html.unescape(get_review(self.root))  # the review page still lists only what it did
        self.assertIn("2 findings waiting for your review. Turned down: 1. Cannot be reviewed right now: 1. On hold for "
                      "another reason: 2.", review)
        self.assertIn("Waiting claim.", review)
        for absent in ("Approved claim.", "Rejected claim.", "Deferred claim."):
            self.assertNotIn(absent, review)

    def test_state_filter_narrows_only_rows_with_partial_inputs(self):
        config = Path(self.root) / "agencies/gamma-pd/review-config.json"
        config.parent.mkdir()
        config.write_text("{}")
        with mock.patch.dict(ROWS, {"gamma-pd": OSError("unreadable agency")}):
            unfiltered = get_findings(self.root)[1]
            totals = r'<h2>By (?:review state|hold)</h2><ul>.*?</ul>'
            row_pattern = r'<details><summary>.*?<p>Finding (N\d+) · agency .*?</section></details>'
            original_rows = {m[1]: m[0] for m in re.finditer(row_pattern, unfiltered)}
            for state, ids in (("unreviewed", ["N1", "N5", "N6"]), ("approved", ["N2"]),
                               ("rejected", ["N3"]), ("deferred", ["N4"])):
                with self.subTest(state=state):
                    # Follow the advertised link; catch missing links, ignored filters and held rows dropped as non-reviewable.
                    link = "/findings?state=" + state
                    self.assertIn(f'href="{link}"', unfiltered)
                    status, body = get_findings(self.root, link)
                    self.assertEqual(status, 200)
                    # Retained rows must keep their exact status/copy, citation and review link (or lack of one).
                    self.assertEqual([m[0] for m in re.finditer(row_pattern, body)], [original_rows[f] for f in ids])
                    # Reject totals recomputed from filtered rows or warnings hidden by selection.
                    self.assertEqual(re.findall(totals, body), re.findall(totals, unfiltered))
                    self.assertIn("6 findings in every review state", body)
                    self.assertIn("1 agency review could not be read, so its findings are not listed.", body)
                    self.assertIn("<p>finding_inputs_unavailable</p></details>", body)  # AGE-3184: the code, folded
                    # Reset must clear the query, rather than leaving the user stuck in the selected state.
                    self.assertIn('<a href="/findings">Clear filter</a>', body)
                    self.assertNotIn("<form", body)  # selecting a state must not expose a decision form

    def test_load_after_the_refactor_equals_its_pre_refactor_output(self):
        # Catches load being rewired to anything but the unfiltered loop plus its own filter and counts, or a changed key order.
        doc, old = cf.load(self.root), old_load(self.root, fake_list)
        self.assertEqual(list(doc), list(old))
        self.assertEqual(doc, old)
        self.assertEqual(cf.render_body(doc, None), cf.render_body(old, None))
        self.assertEqual((len(doc["rows"]), doc["rejected"], doc["deferred"], doc["other"], doc["broken"]), (2, 1, 1, 2, 0))
        self.assertEqual([r["finding_id"] for r in cf.load_all(self.root)["rows"]], ["N1", "N2", "N3", "N4", "N5", "N6"])
        with mock.patch.dict(ROWS, {"alpha-pd": fr.FindingReviewError("finding_inputs_unavailable")}):
            self.assertEqual(cf.load(self.root), old_load(self.root, fake_list))  # a broken agency is counted identically
            self.assertEqual(cf.load(self.root)["broken"], 1)

    def test_hostile_text_is_escaped_cut_and_never_leaks_a_hash_or_a_path(self):
        status, body = get_findings(self.root)
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertIn("x" * 163 + " …", body)  # the claim stops at its first 200 characters (37 of them are the markup text before the x run)
        self.assertNotIn("x" * 164, body)
        self.assertNotRegex(body, r"(?i)[0-9a-f]{64}")  # no full hash: not the finding's, not a cited record's, not one inside text
        self.assertNotIn("/home/user", body)
        self.assertNotIn(self.root, body)
        full = {"claim": "see /var/lib/x/y and C:\\Users\\a\\b and " + SHA + " end", "agency": "alpha-pd"}
        self.assertEqual(page._text(full["claim"], 200), "see [path withheld] and [path withheld] and [hash withheld] end")

    def test_nothing_waiting_offers_no_review_button_and_repeated_citations_collapse(self):
        # A held or decided finding must not prompt G to open an empty review page; a page cited by six facts is one line.
        cited = [{"fact_id": "F%d" % n, "source_sha256": "0a" * 32, "page": 1} for n in range(6)]
        with mock.patch.dict(ROWS, {"alpha-pd": [row("alpha-pd", "N2", "approved", None, "Approved claim.", facts=cited)],
                                    "beta-sheriff": ROWS["beta-sheriff"][:1]}):
            body = get_findings(self.root)[1]
        self.assertIn('<section class="task"><h2>Nothing to review</h2><p>No finding waits for your review.</p></section>', body)
        self.assertNotIn('class="task-primary"', body)
        self.assertNotIn("review it", body)
        self.assertIn("Records cited: record 0a0a0a0a0a0a, page 1 (cited 6 times)</p>", body)
        self.assertIn("Based on 1 page of records.", body)
        self.assertEqual(body.count("record 0a0a0a0a0a0a"), 1)

    def test_review_page_opens_one_undecided_finding_and_counts_only_those(self):
        # One decision at a time: the first finding without a saved decision is open; every other one is folded.
        # A finding G already decided is neither counted nor offered first, whatever its position.
        doc = cf.load(self.root)
        self.assertEqual([r["finding_id"] for r in doc["rows"]], ["N1", "N6"])
        keys = {r["finding_id"]: (r["agency"] + ":" + r["finding_id"], r["finding_sha256"]) for r in doc["rows"]}
        task = r'<section class="task"><h2>([^<]+)</h2><p>([^<]+)</p>'
        for decided, open_one in (("N1", "N6"), ("N6", "N1")):
            with self.subTest(decided=decided):
                body = cf.render_body(doc, "token", frozenset({keys[decided]}))
                self.assertEqual(re.findall(task, body), [("Next for you", "1 finding waits for your review.")])
                top = body.split('<details class="later">')[0]  # what is open before any folded finding
                self.assertEqual(top.count('<section class="draft">'), 1 if open_one == "N1" else 0)
                self.assertEqual(body.count('<details class="later">'), 1)
                folded = re.findall(r'<details class="later"><summary>([^<]+)</summary>', body)
                self.assertEqual(len(folded), 1)
                self.assertTrue(folded[0].endswith(" · decision saved"), folded)  # the decided one is the folded one
                self.assertEqual(body.count('action="/findings/review/approve"'), 1)  # only the undecided one has forms
        body = cf.render_body(doc, "token", frozenset(keys.values()))
        self.assertEqual(re.findall(task, body), [("Nothing to review",
                                                    "Your decisions are saved. Nothing else waits for you.")])
        self.assertNotIn("<form", body)
        # Terra RETURN on #2276: with an unreadable agency the same saved decisions never mean nothing else waits
        partial = {**doc, "broken": 1}
        more = " 1 agency could not be read, so findings there may still wait."
        self.assertEqual(re.findall(task, cf.render_body(partial, "token", frozenset(keys.values()))), [(
            "Nothing to review", "Your decisions on the findings we could read are saved." + more)])
        self.assertEqual(re.findall(task, cf.render_body(partial, "token", frozenset({keys["N1"]}))), [(
            "Next for you", "1 finding waits for your review." + more)])
        body = cf.render_body(doc, "token")
        self.assertEqual(re.findall(task, body), [("Next for you", "2 findings wait for your review.")])
        self.assertEqual(re.findall(r'<details class="later"><summary>([^<]+)</summary>', body),
                         ["Beta sheriff: Topic of N6"])

    def test_a_decided_finding_no_longer_counts_as_waiting(self):
        # #2273 RETURN: a finding G already decided (saved, applied at the next tick) has no form on the review page,
        # so it must not be counted or linked as waiting. Mix it with a truly waiting one, in both orders.
        def key(slug, finding):
            return (slug + ":" + finding, SHA[:-1] + finding[-1])

        def served(held=frozenset(), error=None):
            handler = Handler("/findings", self.root)
            handler.pin, handler.server.decisions_dir = object(), "journal-dir"
            with mock.patch.object(cf, "pending", side_effect=error, return_value=held) as pending:
                self.assertTrue(page.serve(handler))
            pending.assert_called_once_with(handler, self.root)
            return handler.sent[1]

        task = r'<section class="task"><h2>([^<]+)</h2><p>([^<]+)</p>'
        for decided, waiting in (("N1", "N6"), ("N6", "N1")):
            with self.subTest(decided=decided):
                slug = {"N1": "alpha-pd", "N6": "beta-sheriff"}
                body = served(frozenset({key(slug[decided], decided)}))
                self.assertEqual(re.findall(task, body), [("Next for you", "1 finding waits for your review.")])
                self.assertEqual(body.count('class="task-primary"'), 1)
                rows = dict((m[1], m[0]) for m in re.finditer(
                    r'<details><summary>.*?<p>Finding (N\d+) · .*?</section></details>', body))
                self.assertIn(page.DECIDED, rows[decided])
                self.assertNotIn("review it", rows[decided])
                self.assertIn('<a href="/findings/review">review it</a>', rows[waiting])
                self.assertNotIn(page.DECIDED, rows[waiting])
        body = served(frozenset({key("alpha-pd", "N1"), key("beta-sheriff", "N6")}))
        self.assertEqual(re.findall(task, body), [("Nothing to review", "No finding waits for your review.")])
        self.assertNotIn('class="task-primary"', body)
        self.assertEqual(body.count(page.DECIDED), 2)
        # A saved decision for an older version of the finding does not hide the current one.
        stale = served(frozenset({("alpha-pd:N1", "f" * 64)}))
        self.assertEqual(re.findall(task, stale), [("Next for you", "2 findings wait for your review.")])
        # Saved decisions that cannot be read: said, and the count is an upper bound, never a guess of zero.
        unknown = served(error=ValueError("finding_pending_unreadable"))
        self.assertEqual(re.findall(task, unknown), [(
            "Next for you", "We could not check which findings you already decided. Up to 2 may wait for your review.")])
        self.assertEqual(unknown.count('class="task-primary"'), 1)
        # A read-only console has no saved decisions to read: the reader is not called and nothing is hidden.
        with mock.patch.object(cf, "pending", side_effect=AssertionError("no journal, no reader")):
            body = get_findings(self.root)[1]
        self.assertEqual(re.findall(task, body), [("Next for you", "2 findings wait for your review.")])


class SourceStates(AnalysisRoot):
    def test_findings_source_states_are_not_empty_success(self):
        self.assertIn("findings: not configured on this console", get_findings(None)[1])
        self.assertNotIn("<table", get_findings(None)[1])
        removed = os.path.join(self.root, "gone")
        status, body = get_findings(removed)  # a configured root that cannot be read is not 'no findings'
        self.assertIn("finding_inputs_unavailable", body)
        self.assertIn("not an empty list", body)
        self.assertNotIn("no findings yet", body)
        self.assertEqual(cf.load_all(removed), {"state": "unavailable", "code": "finding_inputs_unavailable"})
        with mock.patch.object(Path, "glob", side_effect=OSError):  # glob failing is unavailable too
            self.assertEqual(cf.load_all(self.root)["state"], "unavailable")
        with mock.patch.dict(ROWS, {"alpha-pd": fr.FindingReviewError("finding_inputs_unavailable")}):
            partial = html.unescape(get_findings(self.root)[1])  # one broken agency: counted and said, the other still listed
            self.assertIn("1 agency review could not be read", partial)
            self.assertIn("2 findings in every review state", partial)
            with mock.patch.dict(ROWS, {"beta-sheriff": OSError("x")}):
                everything = get_findings(self.root)[1]  # every agency broken: unavailable, not a count of zero
            self.assertIn("finding_inputs_unavailable", everything)
            self.assertNotIn("<table", everything)

    def test_a_valid_root_with_no_agency_files_is_empty_not_unavailable(self):
        empty = tempfile.mkdtemp(dir=self.root)
        self.assertEqual(cf.load_all(empty), {"state": "ok", "rows": [], "broken": 0})
        self.assertIn("There are no findings yet.", get_findings(empty)[1])

    def test_a_real_broken_agency_file_is_unavailable_through_the_real_reader(self):
        with mock.patch.object(fr, "list_findings", REAL), tempfile.TemporaryDirectory() as tmp:  # the genuine reader, an unparsable config
            root = os.path.realpath(tmp)
            config = Path(root) / "agencies" / "alpha-pd" / "review-config.json"
            config.parent.mkdir(parents=True)
            config.write_text("{broken")
            self.assertEqual(cf.load_all(root), {"state": "unavailable", "code": "finding_inputs_unavailable"})
            self.assertIn("finding_inputs_unavailable", get_findings(root)[1])

    def test_no_state_match_is_not_an_unavailable_source(self):
        path = "/findings?state=approved"
        with mock.patch.dict(ROWS, {"alpha-pd": fr.FindingReviewError("finding_inputs_unavailable")}):
            status, body = get_findings(self.root, path)
            # A selection with no readable matches must not hide that other findings exist or that an agency failed.
            self.assertEqual(status, 200)
            self.assertIn("No findings to show here.", body)
            self.assertIn("2 findings in every review state", body)
            self.assertIn("1 agency review could not be read", body)
            self.assertNotIn("<table", body)
            with mock.patch.dict(ROWS, {"beta-sheriff": OSError("unreadable agency")}):
                unavailable = get_findings(self.root, path)[1]
            # A filter must not turn total input failure into a successful zero-match view.
            self.assertIn("not an empty list", unavailable)
            self.assertNotIn("No findings to show here", unavailable)

    def test_invalid_findings_queries_are_refused_before_loading(self):
        # Catch first/last-wins, blank-as-default or accepted foreign parameters, without loading on a bad query.
        with mock.patch.object(cf, "load_all") as load:
            for query in ("state=unknown", "state=", "state", "other=approved", "state=approved&other=1",
                          "state=unreviewed&state=unreviewed"):
                with self.subTest(query=query):
                    self.assertEqual(get_findings(self.root, "/findings?" + query)[0], 400)
            load.assert_not_called()


class RealConsole(FindingConsole):
    def test_the_real_console_serves_the_waiting_finding_on_both_pages_and_links_it(self):
        self.up_findings()
        review = self.get("/findings/review")
        body = self.get("/findings")
        text = html.unescape(body)
        for want in (self.slug, "N1", self.frow()["claim"], "4 findings in every review state", "waiting for your review: 4",
                     "record %s, page 2" % self.o.digest[:12], "review required; not publishable", 'href="/findings/review"'):
            self.assertIn(want, text)
        self.assertEqual(banned_words(body), [])  # agency keys, topics, record ids and codes stay out of plain view
        self.assertIn('href="/findings"', self.get("/"))  # the registered navigation link
        self.assertNotIn("<form", body)
        self.assertNotIn("<textarea", body)
        self.assertNotIn(self.frow()["finding_sha256"], body)  # neither the hash nor the signing text is shown here
        self.assertNotIn(html.escape(self.frow()["payload"]), body)
        self.assertNotRegex(body, r"(?i)[0-9a-f]{64}")
        self.assertNotIn(str(self.ar), body)
        self.assertIn("1 finding waiting", review)  # the review page is as before
        self.assertEqual(body.count('<a href="/findings/review">review it</a>'), 1)  # only N1 is on it; A1, O1, T1 are held earlier

    def test_after_a_real_approval_the_findings_page_no_longer_asks_for_it(self):
        # #2273 RETURN, end to end: the real POST journals N1's approval; until the next analysis tick applies it, the
        # review page shows no form for N1, so /findings must not send G there for it.
        self.up_findings()
        self.assertIn("1 finding waits for your review.", self.get("/findings"))
        self.assertEqual(self.post("approve", signature=self.sign())[:2], (303, "/findings/review"))
        self.assertNotIn('action="/findings/review/approve"', self.get("/findings/review"))
        body = self.get("/findings")
        self.assertIn('<section class="task"><h2>Nothing to review</h2><p>No finding waits for your review.</p></section>', body)
        self.assertNotIn('class="task-primary"', body)
        self.assertNotIn('<a href="/findings/review">review it</a>', body)
        self.assertEqual(body.count(page.DECIDED), 1)


if __name__ == "__main__":
    unittest.main()
