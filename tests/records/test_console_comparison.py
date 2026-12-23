"""GET /comparison over a synthetic comparison.json (DF1117L-01). The rows come from the real comparison.compare()."""
import ast
import copy
import json
import re
import threading
import unittest
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_layout as layout, console_page_comparison as page
from campaign_tool.records.outcomes import comparison as cmp
from tests.records.export_console import serve_export
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_runs import fetch
from tests.records.test_console_snapshot import RUN, Panel
from tests.records.test_outcome_comparison import fixture, request_row

ALLOW = {  # internal CPRA ValueError literals; public output collapses them to receipt_calendar_extension_or_determination_unresolved
    "receipt_or_calendar_unresolved", "calendar_coverage_or_request_date_unresolved", "holiday_calendar_unresolved",
    "calendar_coverage_insufficient", "calendar_roll_bound", "extension_status_unresolved", "extension_unqualified",
    "determination_date_inconsistent", "determination_status_unresolved"}
MESA, HARBOR = "synthetic-mesa-pd", "synthetic-harbor-pd"


def doc(agencies=None, status="fact_sheets_supplied", run=RUN):
    report = cmp.compare(fixture() if agencies is None else agencies, run_id=run, as_of="2026-04-30")
    return {**report, "input_status": status, "inventory_gaps": [], "inventory_complete": True, "input_sha256": None}


def main_html(html):
    # the feature content; Run details also holds the data-age line and pin footer, which name the source (export or live)
    body = re.search(r"<h1>Policy comparison</h1>.*?(?=</main>)", html, re.S)[0]
    return re.sub(r'<div class="data-age"[^>]*>.*?</div>|<footer class="muted">.*?</footer>', "", body, flags=re.S)


def flat(html):
    """The page with the no-wrap spans around each count removed, so a count line reads as one string."""
    return html.replace('<span class="nw">', "").replace("</span>", "")


class Comparison(Panel):
    def put(self, data, project=None):
        path = (project or self.live) / "run-outputs" / RUN / "comparison.json"
        path.unlink(missing_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))

    def live_get(self, path, status=200):
        if not hasattr(self, "live_server"):
            self.live_server = serve_export(str(self.live), RUN, actor="operator", system=False)
            thread = threading.Thread(target=self.live_server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(lambda server=self.live_server: (server.shutdown(), server.server_close(), thread.join()))
        code, html = fetch(self.live_server, path)
        self.assertEqual(code, status, (path, html[:300]))
        return html

    # Owner: the page's data boundary. Fails if section order (task, per-agency counts, rows, then the caveats), per-agency
    # counts (taken before the status filter), the CPRA request label, a row's review words, reason text or the
    # leginfo-only external link is lost, or an internal code reaches the visible text (AGE-3184).
    def test_comparison_projects_status_counts_fields_and_cpra_request(self):
        self.put(doc())
        html = flat(self.live_get("/comparison"))
        mesa_line = '<li><a href="/comparison?agency=%s">Synthetic mesa pd</a>: 1 gap, 0 matching, 15 not known</li>' % MESA
        harbor_line = '<li><a href="/comparison?agency=%s">Synthetic harbor pd</a>: 0 gaps, 15 matching, 0 not known</li>' % HARBOR
        positions = [html.index(t) for t in ('<section class="task"><h2>1 gap found</h2><p>At 1 agency.', mesa_line,
                                             harbor_line, "<h2>Synthetic mesa pd</h2>", "<h2>Synthetic harbor pd</h2>",
                                             cmp.DISCLAIMER[:40], "Fact sheets were supplied", "Missing inventory tables: none",
                                             "As of 2026-04-30")]
        self.assertEqual(positions, sorted(positions))  # the agency with a gap comes first
        self.assertIn('<ul class="cmp-agencies named">' + mesa_line, html)  # name, then ":" on the name's line (390 px)
        self.assertEqual(html.count('class="task-primary"'), 1)
        self.assertIn('<a class="task-primary" href="/comparison?status=gap">See the gaps</a>', html)
        mesa = html[html.index("<h2>Synthetic mesa pd</h2>"):html.index("<h2>Synthetic harbor pd</h2>")]
        self.assertLess(mesa.index("Gap found"), mesa.index("Not known"))  # a gap is listed before the unknowns
        self.assertIn("Answer to a records request on time (one of their requests)", html)
        self.assertIn("<p>Request reference synthetic-request-77</p>", html)  # the code, in Technical details only
        self.assertIn("Answer to a records request on time (no request recorded)", html)
        self.assertIn("What they do matches what their own policy requires.", html)
        self.assertIn("(their own policy): <strong", html)
        self.assertEqual(html.count('<details class="cmp-row">'), 31)
        self.assertEqual(html.count(page.REVIEW), 16)  # each gap or match; a not-known check concludes nothing
        self.assertEqual(len(re.findall(r'href="https?://', html)), 31)
        self.assertEqual(len(re.findall(r'<a href="https://leginfo[^"]*" rel="noreferrer">', html)), 31)
        self.assertEqual(banned_words(html), [])
        self.assertIn(layout.TASK_STYLE, html)  # the redesigned page keeps the task shell
        filtered = flat(self.live_get("/comparison?status=gap&agency=" + MESA))
        self.assertIn(": 1 gap, 0 matching, 15 not known</li>", filtered)  # full unknown count survives the status filter
        self.assertNotIn(HARBOR, filtered)
        self.assertEqual(filtered.count(page.REVIEW), 1)
        self.assertNotIn('class="task-primary"', filtered)  # the gaps are already shown
        self.assertIn("No gaps for this agency.", self.live_get("/comparison?agency=" + HARBOR + "&status=gap"))

    # AGE-3184 live census 12-15 01:50 (GET only): with nothing checked yet, /comparison listed 212 "Not known" checks
    # open, 12,422 words. In the All view each agency's not-known checks now sit under one closed "N checks not known
    # yet" line after its gaps and matches; picking "Not known" still lists them open. Fails if an unknown row is
    # outside the fold in the All view, a gap or match is folded, a count is wrong, or the filter view folds them.
    def test_not_known_checks_are_folded_under_one_line_in_the_all_view(self):
        self.put(doc())
        html = flat(self.live_get("/comparison"))
        mesa = html[html.index("<h2>Synthetic mesa pd</h2>"):html.index("<h2>Synthetic harbor pd</h2>")]
        harbor = html[html.index("<h2>Synthetic harbor pd</h2>"):html.index("</section>", html.index("<h2>Synthetic harbor pd</h2>"))]
        fold = '<details class="cmp-unknown"><summary>15 checks not known yet</summary>'
        self.assertEqual(mesa.count(fold), 1)
        before, inside = mesa.split(fold)
        self.assertIn("Gap found", before)  # the gap stays open, ahead of the fold
        self.assertNotIn("Not known", before)
        self.assertEqual(inside.count('<details class="cmp-row">'), 15)
        self.assertEqual(inside.count("Not known"), 15)
        self.assertNotIn('<details class="cmp-unknown">', harbor)  # all matching: nothing to fold
        self.assertEqual(harbor.count('<details class="cmp-row">'), 15)
        self.assertEqual(html.count('<details class="cmp-row">'), 31)  # every check is still on the page
        self.assertEqual(banned_words(html), [])
        listed = flat(self.live_get("/comparison?status=unknown"))
        self.assertNotIn('<details class="cmp-unknown">', listed)  # asked for: listed open
        self.assertEqual(listed.count('<details class="cmp-row">'), 15)
        # an agency with nothing unknown said in words, never "No not known for this agency."
        self.assertIn("<p>Every check for this agency could be made.</p>", listed)
        self.assertNotIn("No not known", listed)
        one = page._rows([r for r in doc()["rows"] if r["agency_id"] == MESA and r["status"] == "unknown"][:1], None)
        self.assertTrue(one.startswith('<details class="cmp-unknown"><summary>1 check not known yet</summary>'))
        nothing = dict(doc(), rows=[dict(r, status="unknown") for r in doc()["rows"]])
        html = flat(page.render({"state": "ok", "report": nothing}))
        self.assertIn("<h2>Nothing checked yet</h2>", html)
        for name, n in (("Synthetic mesa pd", 16), ("Synthetic harbor pd", 15)):  # each agency is one closed line
            self.assertIn('<h2>%s</h2><details class="cmp-unknown"><summary>%d checks not known yet</summary>' % (name, n),
                          html)
        # AGE-3184 live census 12-15 17:45: nothing checked, 14 agency headings each over one closed line, below a box
        # that already says so. The agencies now sit under one closed line, each section kept inside. Fails if an
        # agency heading shows outside it, a section is lost, or a filter view / a single agency folds as well.
        before, fold = html.split('<details class="cmp-all"><summary>See the checks for each agency · 2 agencies</summary>')
        self.assertNotIn('class="task-list"', before)
        self.assertEqual(re.findall(r'<section class="task-list" aria-label="([^"]*)">', fold),
                         ["Synthetic harbor pd", "Synthetic mesa pd"])
        self.assertEqual(fold.count('<details class="cmp-row">'), 31)  # every check is still there
        self.assertEqual(banned_words(html), [])
        harbor_only = dict(nothing, rows=[r for r in nothing["rows"] if r["agency_id"] == HARBOR])
        for view in (page.render({"state": "ok", "report": nothing}, MESA),
                     page.render({"state": "ok", "report": nothing}, None, "unknown"),
                     page.render({"state": "ok", "report": harbor_only})):
            self.assertNotIn('class="cmp-all"', view)
            self.assertIn('class="task-list"', view)
        # One fact changes: one check is known. Each agency is shown open again, with its tally line.
        known = dict(nothing, rows=[dict(nothing["rows"][0], status="meets")] + nothing["rows"][1:])
        self.assertNotIn('class="cmp-all"', page.render({"state": "ok", "report": known}))

    # AGE-3184 census 12-16 (throwaway copy, GET only): nothing checked yet, and /comparison said "Why: We have no
    # checked record for this yet." and "This needs attorney review; not a legal conclusion." 212 times each, once in
    # every check. Now a reason all of an agency's not-known checks share is said once above them, and a not-known
    # check has no attorney line (it concludes nothing). Fails if the shared line is lost or said per check, if checks
    # with different reasons get one line (a wrong reason for some), if a single check loses its own Why, if a gap or
    # match loses its Why or attorney line, or if the reason code leaves Technical details.
    def test_a_reason_every_not_known_check_shares_is_said_once(self):
        nothing = dict(doc(), rows=[dict(r, status="unknown", reason="missing_or_unqualified_evidence")
                                    for r in doc()["rows"]])
        once = '<p class="cmp-why"><strong>Why:</strong> We have no checked record for any of these yet.</p>'
        for view in ({}, {"status": "unknown"}, {"agency": MESA}):
            with self.subTest(view=view):
                html = flat(page.render({"state": "ok", "report": nothing}, view.get("agency"), view.get("status")))
                agencies = 1 if view.get("agency") else 2
                self.assertEqual(html.count(once), agencies)
                self.assertNotIn("<strong>Why:</strong> We have no checked record for this yet.", html)
                self.assertNotIn(page.REVIEW, html)
                self.assertEqual(html.count("; reason %s</p>" % page.reason_text("missing_or_unqualified_evidence")),
                                 html.count('<details class="cmp-row">'))  # each check's reason stays in Technical details
                self.assertEqual(banned_words(html), [])
        mesa = html[html.index("<h2>Synthetic mesa pd</h2>"):]
        self.assertLess(mesa.index(once), mesa.index('<details class="cmp-row">'))  # said before the checks
        # Two reasons in one agency, the odd one first or last: no shared line, each check keeps its own Why
        mesa_rows = [i for i, r in enumerate(nothing["rows"]) if r["agency_id"] == MESA]
        for odd_one in (mesa_rows[0], mesa_rows[-1]):
            rows = [dict(r, reason="missing_redacted_or_unresolved_fact") if i == odd_one else r
                    for i, r in enumerate(nothing["rows"])]
            mixed = flat(page.render({"state": "ok", "report": dict(nothing, rows=rows)}, MESA))
            self.assertNotIn('class="cmp-why"', mixed)
            self.assertEqual(mixed.count("<strong>Why:</strong> We have no checked record for this yet."), 15)
            self.assertEqual(mixed.count("<strong>Why:</strong> %s" % page.REASONS["missing_redacted_or_unresolved_fact"]), 1)
        # One not-known check keeps its own Why
        self.assertIn("<strong>Why:</strong> We have no checked record for this yet.", page._rows(nothing["rows"][:1], None))
        self.assertNotIn('class="cmp-why"', page._rows(nothing["rows"][:1], None))
        # A reason with no plain words is never said once (each check says "No plain description yet")
        odd = [dict(r, reason="not_a_known_reason") for r in nothing["rows"][:3]]
        self.assertNotIn('class="cmp-why"', page._rows(odd, None))
        # Another shared reason with plain words is said once, in its own words
        other = [dict(r, reason="missing_redacted_or_unresolved_fact") for r in nothing["rows"][:3]]
        self.assertIn('<p class="cmp-why"><strong>Why:</strong> The same for each check here: %s</p>'
                      % page.REASONS["missing_redacted_or_unresolved_fact"], page._rows(other, None))
        # Gaps and matches are untouched: each keeps its Why and its attorney line. The fixture's own not-known checks
        # have three reasons, so each keeps its own Why there.
        real = flat(page.render({"state": "ok", "report": doc()}))
        known = sum(1 for r in doc()["rows"] if r["status"] != "unknown")
        self.assertEqual(real.count(page.REVIEW), known)
        self.assertNotIn('class="cmp-why"', real)
        self.assertEqual(real.count("<p><strong>Why:</strong>"), known + 15)

    def test_a_gap_against_their_own_policy_is_never_called_the_law(self):
        # AGE-3184 self-review: a row measured against the agency's own written policy (supplied_policy_*) counts in
        # the gap total, so the purpose names both kinds and the row says which kind it is before it is opened.
        # Fails if the purpose only names the law, or a should-gap reads like a legal requirement.
        self.assertIn("with the law and with the agency's own written policy", page.PURPOSE)
        row = {"field": "retention_practice", "request_id": None, "status": "gap", "expected": "Keep at most 30 days.",
               "reason": "supplied_policy_should_discrepancy", "evidence": [], "observed": None,
               "citation": {"label": "Civ. Code 1798.90.51", "url": "https://example.invalid/"}}
        html = page._row(row)
        self.assertIn("<summary>How long they really keep data (their own policy): <strong class=\"st-gap\">Gap found</strong>",
                      html)
        self.assertIn("Their policy recommends it; it does not require it.", html)
        self.assertNotIn("(their own policy)", page._row(dict(row, reason="documentary_criterion_discrepancy")))

    def test_every_check_has_a_plain_name_and_rule_and_keeps_the_rule_as_written(self):
        # AGE-3184 live 12-14: "The rule: Reconcile cited actual disclosures (not configured network access) to operative
        # policy recipient..." on all 212 rows. Every row the real writer makes gets a plain name and rule; the rule as
        # written stays whole in Technical details. Fails if a field is missing words or the written rule is lost.
        report = doc()
        fields = {r["field"] for r in report["rows"]}
        self.assertLessEqual(set(cmp.CRITERIA) | {"cpra_response_deadline"}, fields)
        self.assertEqual(set(page.FIELDS), set(page.RULES))
        unmapped = [r for r in report["rows"] if r["reason"] == "unmapped_fact_sheet_field"]
        self.assertTrue(unmapped)  # the fixture's extra fact-sheet field (no rule to compare it with)
        for r in report["rows"]:
            with self.subTest(field=r["field"], agency=r["agency_id"]):
                html = page._row(r)
                summary = html[:html.index("</summary>")]
                self.assertIn(page.FIELDS.get(r["field"]) or layout.words(r["field"]), summary)
                rule = page.UNMAPPED[1] if r in unmapped else page.RULES[r["field"]]
                self.assertIn("<p><strong>The rule:</strong> %s</p>" % rule, html)
                tech = html[html.index('<details class="tech">'):]
                self.assertIn("<p>The rule as written: %s</p>" % layout.esc(r["expected"]), tech)
                self.assertNotIn(layout.esc(r["expected"]), html[:html.index('<details class="tech">')])
                self.assertEqual(banned_words(html), [])

    def test_a_rule_worded_differently_is_shown_as_written(self):
        # An older or edited comparison file whose rule wording is not the one the plain words were written for keeps
        # its own words (one row changed, its neighbour unchanged, in both orders).
        rows = [r for r in doc()["rows"] if r["field"] in ("sharing_practice", "custodian")][:2]
        changed = dict(rows[0], expected=rows[0]["expected"] + " Older wording.")
        for pair in ((changed, rows[1]), (rows[1], changed)):
            html = "".join(map(page._row, pair))
            self.assertEqual(html.count("The rule as written:"), 1)
            self.assertIn("<p><strong>The rule:</strong> %s</p>" % layout.esc(changed["expected"]), html)
            self.assertIn("<p><strong>The rule:</strong> %s</p>" % page.RULES[rows[1]["field"]], html)

    def test_plain_rules_are_bound_to_the_wording_they_were_written_for(self):
        # Terra RETURN on #2359: the guard compared a row with the live writer, so a reworded writer criterion and its
        # new report both matched and the old plain rule was shown for a different rule. Each plain rule is now tied
        # to a fixed copy of its wording. (1) Today's writer matches every fixed copy; if this fails, the writer
        # reworded a rule: write new plain words for it. (2) A reworded writer criterion is shown as written.
        self.assertEqual(set(page.WRITTEN), set(page.RULES))
        for r in doc()["rows"]:
            if r["field"] in page.WRITTEN:
                self.assertEqual(r["expected"], page.WRITTEN[r["field"]], r["field"])
        section, _, predicates = cmp.CRITERIA["custodian"]
        with mock.patch.dict(cmp.CRITERIA, {"custodian": (section, "Policy names a new kind of owner.", predicates)}):
            rows = [r for r in doc()["rows"] if r["field"] in ("custodian", "safeguards")]
        for r in rows:
            html = page._row(r)
            if r["field"] == "custodian":
                self.assertIn("<p><strong>The rule:</strong> Policy names a new kind of owner.</p>", html)
                self.assertNotIn(page.RULES["custodian"], html)
                self.assertNotIn("The rule as written:", html)
            else:
                self.assertIn("<p><strong>The rule:</strong> %s</p>" % page.RULES["safeguards"], html)

    def test_the_deadline_rule_says_a_weekend_due_date_moves_to_the_next_working_day(self):
        # Terra RETURN on #2359: received on a Wednesday, the tenth day is a Saturday; the writer moves it to Monday and
        # a Monday answer matches. The plain rule must say so, not promise an answer by the Saturday.
        request = fixture()[0]["requests"][0]
        request.update(received_on="2026-04-08", determination_on="2026-04-20")
        row = request_row(request)
        self.assertEqual((row["due_on"], row["status"]), ("2026-04-20", "meets"))
        html = page._row(row)
        rule = re.search(r"<p><strong>The rule:</strong> (.*?)</p>", html).group(1)
        self.assertEqual(rule, page.RULES["cpra_response_deadline"])
        self.assertIn("When a due date falls on a weekend or holiday, it moves to the next working day.", rule)
        self.assertIn('class="st-meets"', html)
        self.assertEqual(banned_words(html[:html.index('<details class="tech">')]), [])

    def test_no_gaps_found_only_when_something_was_checked(self):
        # All unknown with facts supplied: still "Nothing checked yet", with no reason claimed; one match: "No gaps found".
        unknown = {"a": {"gap": 0, "meets": 0, "unknown": 3}}
        self.assertEqual(page._task(unknown, ["a"], None, None),
                         '<section class="task"><h2>Nothing checked yet</h2><p>None of the 3 checks could be made yet.</p>'
                         '</section>')
        one = {"a": {"gap": 0, "meets": 1, "unknown": 2}}
        self.assertIn("<h2>No gaps found</h2><p>1 check matches, 2 are not known yet.</p>",
                      page._task(one, ["a"], None, None, True))

    # Owner: the missing-input case. Fails if a writer-shaped fact_sheets_missing artifact is shown as empty/unavailable,
    # or a missing artifact is shown as a table.
    def test_comparison_missing_reviewed_input_is_not_a_missing_file(self):
        self.put(doc([{"agency_id": "a-one"}, {"agency_id": "a-two", "requests": [{"request_id": "r1"}]}], "fact_sheets_missing"))
        html = self.live_get("/comparison")
        self.assertIn(page.NO_INPUT, html)
        # Nothing could be checked: never "No gaps found" over an all-unknown list, and the reason is said once, in the box.
        self.assertIn("<h2>Nothing checked yet</h2><p>None of the 30 checks could be made yet, because no checked agency "
                      "facts were supplied.</p>", html)
        self.assertNotIn("No gaps found", html)
        self.assertNotIn('<p role="status">No checked agency facts', html)
        # Nothing known anywhere (AGE-3184 live census 12-15: "0 gaps, 0 matching, 15 not known" for each of 15
        # agencies): no per-agency tally list and no filters, since every filter would show the same; each agency
        # still has its own section. Fails if the list or filters come back, or an agency section is lost.
        self.assertNotIn('class="cmp-agencies', html)  # with or without .named
        self.assertNotIn('<nav class="filters"', html)
        self.assertEqual(re.findall(r'<section class="task-list" aria-label="([^"]*)"><h2>', html), ["A one", "A two"])
        # AGE-3184: served through the real handler, both sit under the one closed line (nothing to do there).
        self.assertIn('<details class="cmp-all"><summary>See the checks for each agency · 2 agencies</summary>'
                      '<section class="task-list" aria-label="A one">', html)
        # A filter in use keeps the list and the way back to All.
        gaps_only = self.live_get("/comparison?status=gap")
        self.assertIn(">A two</a>: 0 gaps, 0 matching, 15 not known</li>", flat(gaps_only))
        self.assertIn('<nav class="filters"', gaps_only)
        # Terra RETURN on #2409: an agency filter alone keeps its list line and the status filters too, and the page
        # still links to the unfiltered comparison. Fails if only the status filter counts as a filter in use.
        one_agency = self.live_get("/comparison?agency=a-two")
        self.assertIn('<a href="/comparison?agency=a-two">A two</a>: 0 gaps, 0 matching, 15 not known</li>',
                      flat(one_agency))
        self.assertIn('<nav class="filters"', one_agency)
        self.assertIn('href="/comparison?agency=a-two&amp;status=gap"', one_agency)
        self.assertIn('href="/comparison"', one_agency)
        self.assertNotIn("Fact sheets were supplied", html)
        (self.live / "run-outputs" / RUN / "comparison.json").unlink()
        missing = self.live_get("/comparison")
        self.assertIn("unavailable: missing", missing)
        self.assertIn("The policy comparison has not been made for this records update yet.", missing)
        self.assertNotIn('class="cmp-row"', missing)
        self.assertEqual(banned_words(missing), [])

    # Owner: the load boundary. Fails if a wrong run/schema, malformed row, symlink, bad JSON or oversize file renders
    # a table or zero counts instead of a fixed code.
    def test_comparison_refuses_run_mismatch_and_unreadable_artifacts(self):
        good = doc()
        bad_row = copy.deepcopy(good)
        bad_row["rows"][0]["status"] = "bogus"
        bad_date = {**good, "as_of": "yesterday"}
        elsewhere = self.tmp / "elsewhere.json"
        elsewhere.write_text(json.dumps(good))
        path = self.live / "run-outputs" / RUN / "comparison.json"
        cases = [("run_mismatch", {**good, "run_id": RUN + "-other"}), ("schema_invalid", {**good, "schema": "x"}), ("shape_invalid", bad_row),
                 ("shape_invalid", bad_date), ("shape_invalid", {**good, "rows": {}}), ("invalid_json", "{not json"),
                 ("invalid_json", '{"schema": NaN}'), ("invalid_json", '{"a": 1, "a": 2}')]
        for code, data in cases:
            with self.subTest(code=code, data=str(data)[:30]):
                self.put(data)
                html = self.live_get("/comparison")
                self.assertIn("unavailable: " + code, html)
                self.assertNotIn('class="cmp-row"', html)
                self.assertNotIn('class="cmp-agencies', html)  # with or without .named
                self.assertNotIn(HARBOR, html)
        path.unlink()
        path.symlink_to(elsewhere)
        html = page.render(page.load_comparison(self.live, RUN))  # an export with a link in it is refused
        self.assertIn("unavailable: unsafe_or_unreadable", html)
        self.assertNotIn(str(elsewhere), html)
        self.put(good)
        with mock.patch.object(page, "MAX_OUTPUT_BYTES", 100):
            self.assertEqual(page.load_comparison(self.live, RUN)["code"], "oversize")
        self.assertEqual(page.load_comparison(self.live, RUN)["state"], "ok")  # control: the same file reads when within the ceiling

    # Owner: the filter boundary. Fails if an unknown, blank, duplicate or extra query value is accepted or echoed.
    def test_comparison_rejects_bad_filters(self):
        self.put(doc())
        for query in ("agency=nobody", "status=BOGUS", "status=", "agency=", "status=gap&status=meets", "agency=" + MESA + "&agency=" + HARBOR,
                      "extra=1", "agency", "status=gap&extra=1", "status=%20gap"):
            with self.subTest(query):
                html = self.live_get("/comparison?" + query, 400)
                self.assertNotIn('class="cmp-row"', html)
                self.assertNotIn('class="cmp-agencies', html)  # with or without .named
                self.assertNotIn("BOGUS", html)
                self.assertNotIn("nobody", html)
        self.put("{not json")
        self.live_get("/comparison?status=BOGUS", 400)  # a bad filter is refused even when the file is unavailable
        self.assertIn("unavailable: invalid_json", self.live_get("/comparison?agency=nobody"))  # membership is unknowable, not fabricated
        self.put(doc())
        self.live_get("/comparison?status=gap&agency=" + MESA)

    # Owner: output escaping. Fails if any file text reaches the page as markup, a nested observed value is rendered, or a
    # non-leginfo citation URL becomes a link.
    def test_comparison_escapes_hostile_text_and_only_links_leginfo(self):
        data = doc()
        data["disclaimer"], data["inventory_gaps"] = "<i>disclaimer</i>", ["<s>gap</s>"]
        mesa, harbor = (next(r for r in data["rows"] if r["agency_id"] == a and r["evidence"]) for a in (MESA, HARBOR))
        harbor["evidence"] = [{"source_id": "<script>alert(1)</script>", "locator": "\"><img src=x>"}]
        harbor.update(expected="<b>expected</b>", observed={"k<b>": "<u>v</u>", "nested": {"deep": "NESTEDSECRET"}, "list": ["NESTEDSECRET"]})
        harbor["citation"] = {"label": "<u>label</u>", "url": "javascript:alert(1)"}
        mesa["reason"] = "<b>evil</b>"
        mesa["citation"]["url"] += "&x=1"  # a leginfo look-alike that is not the producer's exact URL
        self.put(data)
        html = self.live_get("/comparison")
        for raw in ("<script>alert", "<img", "<b>", "<u>", "<i>", "<s>", "NESTEDSECRET", "javascript:"):
            self.assertNotIn(raw, html)
        for escaped in ("&lt;script&gt;alert(1)&lt;/script&gt;", "&lt;b&gt;evil&lt;/b&gt; (no description yet)", "k&lt;b&gt;: &lt;u&gt;v&lt;/u&gt;",
                        "&lt;u&gt;label&lt;/u&gt;", "&lt;i&gt;disclaimer&lt;/i&gt;", "&lt;s&gt;gap&lt;/s&gt;"):
            self.assertIn(escaped, html)
        self.assertEqual(len(re.findall(r'href="https?://', html)), 29)  # 31 rows less the two hostile citations
        self.assertNotIn("&amp;x=1\" rel", html)

    # Owner: reason-code drift. Fails when comparison.py emits a reason literal (default, keyword, row["reason"] or a
    # constructed supplied_policy_* value) that the page neither describes nor an explicit allow-list entry justifies.
    def test_reason_literals_have_text_or_documented_allowlist(self):
        def literals(node):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return [node.value]
            if isinstance(node, ast.IfExp):
                return literals(node.body) + literals(node.orelse)
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                return [a + b for a in literals(node.left) for b in literals(node.right)]
            return ["{modality}"]  # the only computed piece is value["policy_modality"]
        tree = ast.parse(Path(cmp.__file__).read_text())
        found, internal = set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                if node.name == "_row":  # the default of the positional parameter named reason
                    names = [a.arg for a in node.args.args][-len(node.args.defaults):]
                    found.update(literals(node.args.defaults[names.index("reason")]))
                if node.name == "_cpra_row":
                    internal.update(n.args[0].value for n in ast.walk(node) if isinstance(n, ast.Call)
                                    and getattr(n.func, "id", "") == "ValueError" and isinstance(n.args[0], ast.Constant))
            elif isinstance(node, ast.keyword) and node.arg == "reason":
                found.update(literals(node.value))
            elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Subscript) and getattr(t.slice, "value", None) == "reason" for t in node.targets):
                found.update(literals(node.value))
        found = {c.replace("{modality}", m) for c in found for m in ("shall", "should")}
        self.assertTrue({"missing_or_unqualified_evidence", "supplied_policy_should_discrepancy", "determination_still_pending"} <= found, found)
        self.assertEqual(found - set(page.REASONS), set())
        self.assertEqual(internal, ALLOW)  # a new or removed internal literal must be reviewed here
        self.assertEqual(set(page.REASONS) - found, set())  # no stale description
        self.assertIn("zz_new (no description yet)", page.reason_text("zz_new"))

    # Contract: beside each page a check cites stands how that page begins, whatever the check found, and for two checks on
    # one page the same. Fails if only a gap has it, if a page nothing was quoted from gets another page's line, or if the
    # line is shown outside the folds.
    def test_a_cited_page_is_shown_with_its_first_line(self):
        report, sha = doc(), "a" * 64
        cited = {status: next(r for r in report["rows"] if r["status"] == status) for status in page.STATUSES}
        numbers = dict(zip(page.STATUSES, (1, 2, 2)))
        for status, number in numbers.items():
            cited[status]["evidence"] = [{"source_id": "sha256:" + sha, "locator": "page %d" % number},
                                         {"source_id": sha, "locator": "page 9"}]
        self.put(report)
        received = self.live / "run-outputs" / RUN / "outcomes" / "received-items.json"
        received.parent.mkdir()

        def shown(items):
            received.write_text(json.dumps({"schema": "records-received-item-v1", "run_id": RUN, "items": items}))
            html = self.live_get("/comparison")
            self.assertEqual(banned_words(html), [])
            self.assertNotIn("We keep", visible_text(html))
            return sorted(re.findall(r"<p>Sources:<br><code>sha256:%s</code> (page .*?)</p>" % sha, html))
        quoted = [{"page": n, "rating": status, "quote": "We keep <%d>" % n} for status, n in numbers.items()]
        nothing = "<br><code>%s</code> page 9" % sha
        self.assertEqual(shown([{"item_id": "i-a", "original_sha256": sha, "findings": quoted}]),
                         ["page %d, which begins “We keep &lt;%d&gt;”%s" % (n, n, nothing) for n in (1, 2, 2)])
        self.assertEqual(shown([{"item_id": "i-a", "original_sha256": "b" * 64, "findings": quoted}]),
                         ["page %d%s" % (n, nothing) for n in (1, 2, 2)])
        self.assertNotIn("cited pages begin", self.live_get("/comparison"))
        received.write_text("{")  # a list we could not read is not a page nothing was quoted from
        self.assertIn("<p>How the cited pages begin: unavailable (unreadable).</p></details>", self.live_get("/comparison"))

    # Owner: the pinned copy. Fails if the export reads the project's file after install instead of its own.
    def test_export_and_live_comparison_use_same_pinned_artifact(self):
        self.put(doc())
        self.make_export()
        self.up()
        routes = ("/comparison", "/comparison?agency=" + MESA, "/comparison?status=gap", "/comparison?agency=" + HARBOR + "&status=meets")
        pinned = [main_html(self.get(route)) for route in routes]
        self.assertIn('<a href="/comparison" aria-current="page">Policy comparison</a>', self.get("/comparison"))
        self.get("/comparison?status=BOGUS", 400)
        self.put(doc([{"agency_id": "changed-later"}], "fact_sheets_missing"))
        self.assertEqual([main_html(self.get(route)) for route in routes], pinned)
        self.assertIn("<h2>Changed later</h2>", self.live_get("/comparison"))  # the next export has the new file


if __name__ == "__main__":
    unittest.main()
