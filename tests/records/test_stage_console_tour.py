"""Stage console tour: which stage 10-14 exhibit a person can reach by links, with swap and unknown-draft controls."""
import hashlib
import http.client
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path

from campaign_tool.records import approval_queue

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "records" / "stage_console_tour.py"
_spec = importlib.util.spec_from_file_location("stage_console_tour", SCRIPT)
assert _spec is not None and _spec.loader is not None
tour_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tour_mod)

OWN = {"10": "ag-ten", "11": "prop-eleven-0001", "12": "aaaa-twelve-001", "13": "draftthirteen1"}
OWN12_SECOND = "bbbb-twelve-002"


def write(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc))


def fake_project(root, stage, drop=()):
    """One tiny stage project holding only the outputs the tour reads for that stage."""
    project = root / ("p" + stage)
    run = project / "run-outputs" / ("run_" + stage)
    if stage == "10":
        write(run / "comparison.json", {"rows": [{"agency_id": OWN["10"]}]})
        write(run / "agency-factsheets.json", {"facts": [{"quote": "ten  quote\ntext"}]})
    elif stage == "11":
        write(run / "outcomes" / "gap-proposals.json", {"agencies": [{"requests": [{"proposals": [
            {"proposal_id": OWN["11"], "quote": "eleven passage", "question": "eleven question?"}]}]}]})
    elif stage == "12":
        items = [] if "items" in drop else [{"item_id": OWN["12"] + "-long-tail"}, {"item_id": OWN12_SECOND + "-tail"}]
        write(run / "outcomes" / "received-items.json", {"items": items})
        write(run / "outcomes" / "timeline.json", {"requests": [{"request_id": "REQ-12"}]})
    else:
        write(project / "approvals" / "queue.jsonl", json.dumps({"event": "draft", "id": OWN["13"] + "x" * 40}) + "\n")
        (project / "run-outputs" / "run_13").mkdir(parents=True)
    return project


def projects(root, **kw):
    return {s: fake_project(root, s, drop=kw.get("drop", ())) for s in tour_mod.DRIVERS}


def selected(made):
    return {s: tour_mod.select_run(project) for s, project in made.items()}


def fake_consoles(made, runs, sites):
    # A healthy console can answer an expected review route even if it has no exhibit there.
    empty_views = dict.fromkeys(("/comparison", "/facts", "/documents", "/timeline", "/drafts"), "")
    return {s: tour_mod.Console(site(pages, unlisted=empty_views), (approval_queue._project_id(made[s]), runs[s]), "not found")
            for s, pages in sites.items()}


def site(pages, unlisted=None):
    """A fake console: Home links every page in ``pages``; ``unlisted`` pages answer but nothing links to them."""
    unlisted = unlisted or {}

    def fetch(path):
        if path == "/":
            return 200, "".join('<a href="%s">x</a>' % p for p in pages)
        if path in pages:
            return 200, pages[path]
        if path in unlisted:
            return 200, unlisted[path]
        return 404, "not found"
    return fetch


def stage_sites():
    """Synthetic stage views, including a Stage 11 exhibit whose ID is absent from Documents."""
    return {"10": {"/comparison": "<p>ag-ten</p>", "/facts": "<p>ten quote text</p>"},
            "11": {"/documents": "<p>eleven passage</p><p>eleven question?</p>"},
            "12": {"/documents": "<p>aaaa-twelve-001 bbbb-twelve-002</p>", "/timeline": "<p>REQ-12</p>"},
            "13": {"/drafts": "<p>draftthirteen1</p>"}}


class ClassifyTests(unittest.TestCase):
    def exhibit(self, tokens, expect=()):
        return {"label": "x", "tokens": tokens, "expect": expect, "unique": True}

    def test_reached_by_links_present_but_unlinked_and_missing_are_three_different_answers(self):
        # Contract: NAVIGABLE needs a link path from Home. Bug caught: a page that answers for a probed URL no one
        # links to counted as something a person can reach.
        pages = tour_mod.crawl(site({"/a": "<p>seen-id</p>"}, unlisted={"/hidden": "<p>hidden-id</p>"}), wanted=("/hidden",))
        self.assertEqual(tour_mod.classify(self.exhibit(["seen-id"]), pages)["status"], tour_mod.NAVIGABLE)
        self.assertEqual(tour_mod.classify(self.exhibit(["hidden-id"]), pages)["status"], tour_mod.UNLINKED)
        self.assertEqual(tour_mod.classify(self.exhibit(["nowhere-id"]), pages)["status"], tour_mod.MISSING)

    def test_id_only_in_a_link_target_counts_and_script_text_and_error_pages_do_not(self):
        pages = tour_mod.crawl(site({"/a": '<a href="/doc?id=target-id">go</a><script>var s="script-id"</script>'}))
        self.assertEqual(tour_mod.classify(self.exhibit(["target-id"]), pages)["status"], tour_mod.NAVIGABLE)
        for token in ("script-id", "not found"):
            row = tour_mod.classify(self.exhibit([token]), pages)
            self.assertEqual(row["status"], tour_mod.INCONCLUSIVE)  # the linked target returned 404
            self.assertEqual(row["shown_on"], [])

    def test_links_and_ids_inside_script_and_style_are_neither_followed_nor_shown(self):
        # Contract: only real document links are traversed and only visible text is searched. Bug caught: an href-like
        # string inside <script>/<style> became a link to follow and its target counted as displayed.
        asked = []
        body = ('<a href="/real">go</a><script>document.write(\'<a href="/from-script">x</a>\')</script>'
                '<SCRIPT type="x">var u = "<a href=\\"/from-upper\\">y</a>"</SCRIPT><style>a{background:url(href="/from-style")}</style>')
        pages = {"/": body, "/real": "<p>real-id</p>", "/from-script": "<p>script-only-id</p>",
                 "/from-upper": "<p>upper-id</p>", "/from-style": "<p>style-id</p>"}

        def fetch(path):
            asked.append(path)
            return (200, pages[path]) if path in pages else (404, "")
        crawled = tour_mod.crawl(fetch)
        self.assertEqual(sorted(asked), ["/", "/real"])
        self.assertEqual(tour_mod.classify(self.exhibit(["real-id"]), crawled)["status"], tour_mod.NAVIGABLE)
        for hidden in ("script-only-id", "upper-id", "style-id", "/from-script", "/from-upper", "/from-style"):
            self.assertEqual(tour_mod.classify(self.exhibit([hidden]), crawled)["status"], tour_mod.MISSING, hidden)

    def test_all_tokens_must_be_on_the_same_page_and_empty_tokens_never_match(self):
        pages = tour_mod.crawl(site({"/a": "<p>one</p>", "/b": "<p>two</p>"}))
        self.assertEqual(tour_mod.classify(self.exhibit(["one", "two"]), pages)["status"], tour_mod.MISSING)
        self.assertEqual(tour_mod.classify(self.exhibit([]), pages)["status"], tour_mod.MISSING)

    def test_receipt_row_keeps_pages_depth_and_a_token_hash_but_no_page_text(self):
        pages = tour_mod.crawl(site({"/documents": "<p>seen-id secret page text</p>"}))
        row = tour_mod.classify(self.exhibit(["seen-id"], expect=("/documents",)), pages)
        self.assertEqual(row["shown_on"], [{"page": "/documents", "link_depth": 1}])
        self.assertTrue(row["expected_page_shows_it"])
        self.assertNotIn("secret page text", json.dumps(row))
        self.assertNotIn("seen-id", json.dumps(row))

    def test_a_page_beyond_the_limit_makes_missing_and_unlinked_inconclusive(self):
        fetch = site({"/documents": "<p>found-first</p>", "/timeline": "<p>found-late</p>"})
        pages = tour_mod.crawl(fetch, wanted=("/timeline",), limit=2)
        self.assertEqual(tour_mod.classify(self.exhibit(["found-first"]), pages)["status"], "NAVIGABLE")
        self.assertEqual(tour_mod.classify(self.exhibit(["found-late"]), pages)["status"], "INCONCLUSIVE")
        missing = tour_mod.classify(self.exhibit(["not-yet-found"], expect=("/timeline",)), pages)
        self.assertEqual(missing["status"], "INCONCLUSIVE")
        self.assertIsNone(missing["expected_page_shows_it"])

    def test_calendar_month_browsing_is_outside_the_disclosed_stage_scope(self):
        fetch = site({"/calendar?month=2026-12": "calendar text", "/documents?id=one": "document text"})
        walked = tour_mod.crawl(fetch, limit=2)
        self.assertTrue(walked.complete)
        self.assertEqual(set(walked.pages), {"/", "/documents?id=one"})
        self.assertIn("excludes Calendar month browsing", tour_mod.NOTE)

    def test_exact_limit_with_duplicate_links_is_complete(self):
        def fetch(path):
            return 200, '<a href="/documents">one</a><a href="/documents">again</a>' if path == "/" else "docs"

        self.assertTrue(tour_mod.crawl(fetch, limit=2).complete)


class TourTests(unittest.TestCase):
    def run_tour(self, sites, *, drop=(), crawl_limit=tour_mod.PAGE_LIMIT):
        with tempfile.TemporaryDirectory() as tmp:
            made = projects(Path(tmp), drop=drop)
            runs = selected(made)
            return tour_mod.tour(made, fake_consoles(made, runs, sites), runs, crawl_limit=crawl_limit)

    def sites(self, **per_stage):
        base = stage_sites()
        base.update(per_stage)
        return base

    def status(self, receipt, stage, label_part):
        return [e["status"] for e in receipt["stages"][stage]["exhibits"] if label_part in e["exhibit"]][0]

    def test_unknown_stage_11_proposal_id_stays_missing_and_is_reported_not_failed(self):
        # Contract: a missing view is a finding, never an invented page. Bug caught: the proposal id matching a
        # generic page, or a missing view turning the whole tour into a failure.
        receipt = self.run_tour(self.sites())
        self.assertEqual(self.status(receipt, "11", "proposal id"), tour_mod.MISSING)
        self.assertEqual(self.status(receipt, "13", "draft id"), tour_mod.NAVIGABLE)
        self.assertEqual(self.status(receipt, "14", "draft id"), tour_mod.NAVIGABLE)
        self.assertEqual(receipt["controls"]["own_id_present"], {"11: gap proposal: its own proposal id": "ABSENT"})
        self.assertEqual((receipt["result"], receipt["failed"]), ("PASS", []))
        self.assertTrue(all(r["human_finding"] is None for r in receipt["stages"].values()))

    def test_swapped_run_cannot_pass(self):
        # Bug caught: another stage's console (or the stage 12 run served as stage 10) satisfying this stage.
        receipt = self.run_tour(self.sites(**{"10": {**stage_sites()["10"], "/documents": "<p>aaaa-twelve-001 bbbb-twelve-002</p>"}}))
        control = receipt["controls"]["swap_into_stage_10"]
        self.assertEqual(control["result"], "FAIL")
        self.assertEqual(control["foreign_unique_ids_shown"], [["12", "received item: its own item id"]])
        self.assertEqual(self.status(receipt, "12", "item id"), tour_mod.NAVIGABLE)
        self.assertEqual((receipt["result"], receipt["failed"]), ("FAIL", ["swap_into_stage_10"]))

    def test_swapping_stage_10_and_11_cannot_pass_with_no_visible_foreign_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            made = projects(Path(tmp))
            # Same run ID, different source projects. Neither serves a stage-exclusive ID.
            (made["10"] / "run-outputs/run_10").rename(made["10"] / "run-outputs/run_11")
            runs = selected(made)
            self.assertEqual(runs["10"], runs["11"])
            consoles = fake_consoles(made, runs, self.sites())
            consoles["10"], consoles["11"] = consoles["11"], consoles["10"]
            receipt = tour_mod.tour(made, consoles, runs)
        for stage in ("10", "11"):
            self.assertEqual(receipt["controls"]["swap_into_stage_" + stage], {
                "result": "FAIL", "export_identity": "MISMATCH", "foreign_unique_ids_shown": []})
        self.assertEqual(receipt["failed"], ["swap_into_stage_10", "swap_into_stage_11"])

    def test_unavailable_identity_or_wrong_run_cannot_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            made = projects(Path(tmp))
            runs = selected(made)
            consoles = fake_consoles(made, runs, self.sites())
            good = consoles["10"]
            for identity, result in ((None, "INCONCLUSIVE"), ((good.identity[0], "run_wrong"), "FAIL")):
                consoles["10"] = good._replace(identity=identity)
                receipt = tour_mod.tour(made, consoles, runs)
                self.assertEqual(receipt["result"], result)
                self.assertEqual(receipt["controls"]["swap_into_stage_10"]["result"], result)
                self.assertEqual(self.status(receipt, "10", "comparison rows"), "INCONCLUSIVE")

    def test_incomplete_tour_cannot_certify_no_swap_or_a_missing_view(self):
        receipt = self.run_tour(self.sites(**{"11": {"/first": "no proposal", "/documents": OWN["11"]}}),
                                crawl_limit=2)
        self.assertEqual(receipt["result"], "INCONCLUSIVE")
        self.assertIn("swap_into_stage_11", receipt["inconclusive"])
        self.assertFalse(receipt["stages"]["11"]["crawl_complete"])
        self.assertEqual(self.status(receipt, "11", "proposal id"), "INCONCLUSIVE")
        self.assertIn("incomplete crawl", tour_mod.render(receipt))

    def test_failed_home_link_or_direct_probe_cannot_certify_absence_or_no_swap(self):
        # An exhausted queue is not coverage if a review page failed or the connection broke.
        with tempfile.TemporaryDirectory() as tmp:
            made = projects(Path(tmp))
            runs = selected(made)
            consoles = fake_consoles(made, runs, self.sites())
            healthy = consoles["11"].fetch
            failures = (("/", 503), ("/documents", 403), ("/timeline", 503),
                        ("/timeline", TimeoutError), ("/documents", http.client.IncompleteRead))
            for path, error in failures:
                with self.subTest(path=path, error=error):
                    def fetch(target):
                        if target != path:
                            return healthy(target)
                        if error is TimeoutError:
                            raise TimeoutError()
                        if error is http.client.IncompleteRead:
                            raise http.client.IncompleteRead(b"partial reply")
                        return error, OWN["11"]

                    consoles["11"] = consoles["11"]._replace(fetch=fetch)
                    receipt = tour_mod.tour(made, consoles, runs)
                    self.assertEqual(receipt["result"], "INCONCLUSIVE")
                    self.assertFalse(receipt["stages"]["11"]["crawl_complete"])
                    self.assertEqual(self.status(receipt, "11", "proposal id"), "INCONCLUSIVE")
                    self.assertEqual(receipt["controls"]["swap_into_stage_11"]["result"], "INCONCLUSIVE")
                    self.assertEqual(receipt["controls"]["swap_into_stage_12"]["result"], "PASS")
                    if path == "/timeline":  # positive evidence on a reached page survives an unrelated failure
                        self.assertEqual(self.status(receipt, "11", "question"), "NAVIGABLE")

    def test_reached_dynamic_query_and_path_values_are_not_serialized(self):
        marker = "synthetic-private-id-tail"
        sites = self.sites(**{"12": {
            **stage_sites()["12"],
            "/documents?id=" + marker: "<p>aaaa-twelve-001 bbbb-twelve-002</p>",
            "/documents/" + marker: "<p>aaaa-twelve-001 bbbb-twelve-002</p>",
        }})
        receipt = self.run_tour(sites)
        self.assertEqual(self.status(receipt, "12", "item id"), tour_mod.NAVIGABLE)
        row = next(e for e in receipt["stages"]["12"]["exhibits"] if "item id" in e["exhibit"])
        self.assertIn({"page": "other console page", "link_depth": 1}, row["shown_on"])
        self.assertNotIn(marker, json.dumps(receipt))
        self.assertNotIn(marker, tour_mod.render(receipt))

    def test_a_foreign_id_leaks_even_when_only_one_of_several_is_shown_or_they_are_on_separate_pages(self):
        # Contract: one foreign unique id on any reachable page fails the swap control. Bug caught: the control asked
        # for ALL of a foreign stage's ids on ONE page, so a partial or split leak passed.
        one = {**stage_sites()["10"], "/documents": "<p>bbbb-twelve-002</p>"}
        split = {**stage_sites()["10"], "/documents": "<p>aaaa-twelve-001</p>", "/other": "<p>bbbb-twelve-002</p>"}
        for leak in (one, split):
            receipt = self.run_tour(self.sites(**{"10": leak}))
            self.assertEqual(receipt["controls"]["swap_into_stage_10"]["result"], "FAIL")
            self.assertEqual((receipt["result"], receipt["failed"]), ("FAIL", ["swap_into_stage_10"]))

    def test_own_id_present_needs_only_one_own_id_shown(self):
        sites = self.sites(**{"12": {"/documents": "<p>bbbb-twelve-002</p>", "/timeline": "<p>REQ-12</p>"}})
        receipt = self.run_tour(sites)
        self.assertEqual(receipt["controls"]["own_id_present"], {"11: gap proposal: its own proposal id": "ABSENT"})
        self.assertEqual(self.status(receipt, "12", "item id"), tour_mod.MISSING)

    def test_unknown_draft_must_not_open_any_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            made = projects(Path(tmp))
            runs = selected(made)
            consoles = fake_consoles(made, runs, stage_sites())
            good = consoles["13"].fetch
            # Require an actual rejection; a disconnected probe must not pass or abort the receipt.
            cases = ((200, "<p>draftthirteen1</p>", "FAIL"), (404, "<p>draftthirteen1</p>", "FAIL"),
                     (503, "unavailable", "FAIL"), (404, "not found", "PASS"),
                     (409, "not found", "INCONCLUSIVE"), (None, "", "INCONCLUSIVE"))
            for status, body, result in cases:
                with self.subTest(status=status, result=result):
                    def fetch(path):
                        if not path.startswith("/review"):
                            return good(path)
                        if status is None:
                            raise http.client.RemoteDisconnected("no response")
                        return status, body

                    consoles["13"] = consoles["13"]._replace(fetch=fetch)
                    receipt = tour_mod.tour(made, consoles, runs)
                    self.assertEqual(receipt["controls"]["unknown_draft_review"]["result"], result)
                    self.assertEqual(receipt["controls"]["swap_into_stage_13"]["result"], "PASS")
                    self.assertEqual(receipt["result"], result)
                    if result == "FAIL":
                        self.assertIn("unknown_draft_review", receipt["failed"])

    def test_unknown_draft_cannot_certify_unrecognized_rejection_bodies(self):
        # A 404 can include draft content without exposing any of the sampled IDs.
        with tempfile.TemporaryDirectory() as tmp:
            made = projects(Path(tmp))
            drafts = [{"event": "draft", "id": str(i) * 64,
                       "snapshot": {"body": f"Synthetic rehearsal message {i}."}} for i in range(1, 5)]
            write(made["13"] / "approvals/queue.jsonl", "".join(json.dumps(d) + "\n" for d in drafts))
            runs = selected(made)
            consoles = fake_consoles(made, runs, stage_sites())
            good = consoles["13"].fetch
            for label, body in (("body without ID", drafts[0]["snapshot"]["body"]),
                                ("fourth draft", drafts[3]["id"]),
                                ("hidden addition", "not found<!--" + drafts[3]["snapshot"]["body"] + "-->"),
                                ("unrecognized", "Different error page")):
                with self.subTest(label=label):
                    def fetch(path):
                        return (404, body) if path == "/review?id=" + tour_mod.UNKNOWN_DRAFT else good(path)

                    consoles["13"] = consoles["13"]._replace(fetch=fetch)
                    receipt = tour_mod.tour(made, consoles, runs)
                    control = receipt["controls"]["unknown_draft_review"]
                    self.assertEqual(control["result"], "INCONCLUSIVE")
                    self.assertIsNone(control["shows_any_draft"])
                    self.assertEqual(receipt["result"], "INCONCLUSIVE")
                    self.assertNotIn(body, json.dumps(receipt) + tour_mod.render(receipt))

    def test_a_stage_output_with_nothing_to_look_for_is_refused(self):
        # Bug caught: an exhibit with no tokens reading as shown everywhere (or nowhere) without saying so.
        with self.assertRaises(tour_mod.Refused) as ctx:
            self.run_tour(self.sites(), drop=("items",))
        self.assertEqual(str(ctx.exception), "STAGE_OUTPUT_EMPTY")

    def test_receipt_names_the_run_and_the_digest_of_every_source_file(self):
        receipt = self.run_tour(self.sites())
        info = receipt["stages"]["12"]
        self.assertEqual(info["run"], "run_12")
        self.assertEqual([s["file"] for s in info["sources"]], ["outcomes/received-items.json", "outcomes/timeline.json"])
        self.assertTrue(all(len(s["sha256"]) == 64 for s in info["sources"]))
        text = tour_mod.render({**receipt, "engine": "e" * 40, "dirty": False})
        self.assertIn("Human finding: ______", text)
        self.assertNotIn("accepted", text.lower())


class CliTests(unittest.TestCase):
    def refuse(self, argv):
        err = StringIO()
        with redirect_stderr(err):
            code = tour_mod.main(argv)
        return code, err.getvalue()

    def test_refuses_an_existing_output_dir_a_wrong_engine_and_a_missing_stage_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "in"
            base.mkdir()
            out = Path(tmp) / "out"
            out.mkdir()
            self.assertEqual(self.refuse([str(base), "--out", str(out)]),
                             (2, "REFUSED OUTPUT_DIR_NOT_NEW_OR_INSIDE_CHECKOUT\n"))
            new = Path(tmp) / "new"
            self.assertEqual(self.refuse([str(base), "--out", str(new), "--expect-engine", "0" * 40]),
                             (2, "REFUSED ENGINE_MISMATCH\n"))
            self.assertEqual(self.refuse([str(base), "--out", str(new)]), (2, "REFUSED STAGE_PROJECT_NOT_UNIQUE_10\n"))
            self.assertFalse(new.exists())

    def test_refuses_an_output_dir_inside_the_checkout(self):
        self.assertEqual(self.refuse([tempfile.gettempdir(), "--out", str(tour_mod.REPO / "tour-out")]),
                         (2, "REFUSED OUTPUT_DIR_NOT_NEW_OR_INSIDE_CHECKOUT\n"))


class RealConsoleTests(unittest.TestCase):
    def test_real_unknown_draft_rejection_matches_only_the_complete_safe_page(self):
        from tests.records import test_console_documents as tcd
        with tempfile.TemporaryDirectory() as tmp:
            made = projects(Path(tmp))
            made["13"] = Path(tmp) / "export-project"
            tcd.build(made["13"])
            approval_queue.add_draft(made["13"], item_id="1" * 64, kind="reply-extension", agency_id="alpha-pd",
                                     request_id="req-1", body="Synthetic export draft", evidence={}, source_run_id=tcd.RUN)
            runs = selected(made)
            consoles = fake_consoles(made, runs, stage_sites())
            server, handle = tour_mod.serve(made["13"], runs["13"])
            try:
                real = tour_mod.console_view(server)
                status, body = real.fetch("/review?id=" + tour_mod.UNKNOWN_DRAFT)
                self.assertEqual(status, 404)
                self.assertTrue(body and body == real.safe_404)
                # Keep the rest of the crawl synthetic; exercise the real response and a one-comment mutation.
                healthy = consoles["13"].fetch
                for suffix, expected in (("", "PASS"), ("<!--synthetic addition-->", "INCONCLUSIVE")):
                    def fetch(path):
                        return (status, body + suffix) if path == "/review?id=" + tour_mod.UNKNOWN_DRAFT else healthy(path)

                    consoles["13"] = real._replace(fetch=fetch)
                    receipt = tour_mod.tour(made, consoles, runs)
                    self.assertEqual(receipt["controls"]["unknown_draft_review"]["result"], expected)
            finally:
                server.shutdown()
                server.server_close()
                handle.cleanup()

    def test_run_name_order_disagrees_with_mtime_at_the_real_export_boundary(self):
        from tests.records import test_console_documents as tcd
        with tempfile.TemporaryDirectory() as tmp:
            made = projects(Path(tmp))
            project = made["11"]
            tcd.build(project)
            run_dir = project / "run-outputs" / tcd.RUN
            relative = Path("outcomes/gap-proposals.json")
            source = run_dir / relative
            later_name = project / "run-outputs" / "run_zz"
            doc = json.loads(source.read_text())
            doc["run_id"] = later_name.name
            doc["agencies"][0]["requests"][0]["proposals"][0]["question"] = "wrong-run question"
            write(later_name / relative, doc)
            os.utime(later_name, (100, 100))
            os.utime(run_dir, (200, 200))
            os.utime(project / "run-outputs/run_11", (50, 50))
            runs = selected(made)
            consoles = fake_consoles(made, runs, stage_sites())
            server, handle = tour_mod.serve(project, runs["11"])
            try:
                consoles["11"] = tour_mod.console_view(server)
                receipt = tour_mod.tour(made, consoles, runs)
                info = receipt["stages"]["11"]
                self.assertEqual(info["run"], server.pinner.pin().run_id)
                self.assertEqual(info["run"], tcd.RUN)
                self.assertEqual(info["sources"][0]["sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
                review_question = next(e for e in info["exhibits"] if "question" in e["exhibit"])
                self.assertEqual(review_question["status"], "NAVIGABLE")
                self.assertEqual(receipt["controls"]["swap_into_stage_11"]["export_identity"], "MATCH")
            finally:
                server.shutdown()
                server.server_close()
                handle.cleanup()

    def test_real_console_shows_proposal_ids_passages_and_questions_on_documents(self):
        # Contract: the real Documents view makes each sampled proposal reachable. Two IDs with a common prefix
        # must be distinct evidence; displaying only one cannot satisfy the other (or an unknown proposal ID).
        from tests.records import test_console_documents as tcd
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            tcd.build(project)
            path = project / "run-outputs" / tcd.RUN / "outcomes" / "gap-proposals.json"
            doc = json.loads(path.read_text())
            ids = []
            prefix = "a" * 12
            for n, prop in enumerate(doc["agencies"][0]["requests"][0]["proposals"]):
                ident = prefix + format(n, "052x")
                ids.append(ident)
                prop["proposal_id"] = ident
            path.write_text(json.dumps(doc))
            run = tour_mod.select_run(project)
            found, _ = tour_mod.exhibits("11", project, run)
            server, handle = tour_mod.serve(project, run)
            try:
                pages = tour_mod.crawl(tour_mod.make_fetch(server.server_port))
            finally:
                server.shutdown()
                server.server_close()
                handle.cleanup()
        rows = {e["label"]: tour_mod.classify(e, pages) for e in found}
        status = {label: row["status"] for label, row in rows.items()}
        self.assertTrue(pages.complete)
        self.assertEqual(status["gap proposal: the denial passage it cites"], tour_mod.NAVIGABLE)
        self.assertEqual(status["gap proposal: its review question"], tour_mod.NAVIGABLE)
        proposal = "gap proposal: its own proposal id"
        self.assertEqual(status[proposal], tour_mod.NAVIGABLE)
        self.assertIn({"page": "/documents", "link_depth": 1}, rows[proposal]["shown_on"])
        self.assertGreater(len(ids), 1)
        self.assertEqual(next(e["tokens"] for e in found if e["label"] == proposal), ids)
        for ident in ids:
            self.assertNotIn(ident, json.dumps(rows))
        unknown = {"label": proposal, "tokens": [prefix + "f" * 52], "expect": ("/documents",)}
        self.assertEqual(tour_mod.classify(unknown, pages)["status"], tour_mod.MISSING)
        self.assertEqual(run, tcd.RUN)


class DumpTests(unittest.TestCase):
    def test_a_dump_holds_every_page_and_button_on_a_healthy_an_empty_and_a_damaged_copy(self):
        # Contract: two dumps can only show that nothing changed if each holds everything. Bug caught: a page or button
        # that is no longer asked, or a good post that is refused, so that both dumps agree on nothing.
        from tests.records.test_console_routes import GET_PATHS, POST_PATHS
        wanted = {"GET" + path for path in GET_PATHS} | {"POST%s.%s" % (p, kind) for p in POST_PATHS for kind in ("good", "token")}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "dump"
            done = subprocess.run([sys.executable, "-B", str(SCRIPT), "--dump", str(out)], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            for state in ("healthy", "waiting", "absent", "invalid"):
                answers = {path.name: path.read_text() for path in (out / "answers" / state).iterdir()}
                self.assertLessEqual({name.replace("/", "_") for name in wanted if state != "waiting" or name[:3] == "GET"}, set(answers))
                self.assertNotIn("--- looked for, in no copy", "".join(answers.values()))
                for name, text in answers.items() if state == "healthy" else ():
                    saved = text.partition("--- saved\n")[2].partition("--- then")[0]
                    self.assertEqual(saved.count("\n"), name.endswith(".good"), name)
            self.assertIn(" opens  /\n", (out / "measured.txt").read_text())


if __name__ == "__main__":
    unittest.main()
