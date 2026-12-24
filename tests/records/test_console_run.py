"""GET /run?id=: one run explained in plain words, and the code table that explains it (DFCON17-03). Synthetic reports only."""
import ast
import json
import re
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path

from campaign_tool.records import console_codes, console_page_run as page, mail_adoption, original_store, run_stages
from campaign_tool.records import console_page_runs as runs_page, run_report
from campaign_tool.records.intake import mail_delta
from campaign_tool.records.run_orchestrator import notify_reason_code
from tests.records.export_console import serve_export
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_runs import fetch
from tests.records.test_pipeline_health import report_for

BASE = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
# Literals in run_stages.py that match the code grammar but are not stage, needs-G or outcome codes.
ALLOWED = {"RECORDS_RUN_TRIGGER": "name of an environment variable the stage reads"}
IDS = [report_for(BASE + timedelta(hours=i), seq=i)["run_id"] for i in range(3)]


def make(i, kind):
    data = report_for(BASE + timedelta(hours=i), "fail" if kind == "fail" else "ok", seq=i,
                      notify_failed=kind in ("notify-unmapped", "notify-failed"))
    data["mode"] = "manual"
    if kind in ("warn", "unmapped"):
        code = "ZZZ_NEW_STAGE_CODE" if kind == "unmapped" else "EXTRACT_BACKLOG_DEFERRED"
        data["stages"][4].update(status="warn", error_code=code, counts={"input": 3, "output": 2, "failed": 0, "skipped": 1})
        data["needs_g"] = [{"code": "EXTRACT_PRESERVE_PENDING", "stage": "extract", "severity": "info", "count": 1},
                           {"code": "ZZZ_NEW_GAP_CODE" if kind == "unmapped" else "AWAITING_OCR", "stage": "extract",
                            "severity": "action", "count": 2}]
        data["new_data"].update(documents=2, pages=7)
        data.update(overall_status="warn", review_required_count=1)
    if kind == "pending":
        data["stages"][7].update(status="skipped", error_code="NOTIFY_PENDING", duration_seconds=None)
    if kind == "silent-skip":  # the schema allows a skipped step with no reason code
        data["stages"][4].update(status="skipped", error_code=None, duration_seconds=None)
    if kind == "notify-unmapped":
        data["stages"][7]["error_code"] = notify_reason_code("fixture transport error")
    if kind in GAPS:
        gapped(data, GAPS[kind])
    if kind == "oldgaps":  # an older engine: the aggregate needs-G items exist but no breakdown was recorded
        data["stages"][2].update(status="warn", error_code="ADOPTION_CODED_GAPS")
        data["needs_g"] = [{"code": "ADOPTION_CODED_GAPS", "stage": "adoption", "severity": "action", "count": 3}]
        data.update(overall_status="warn", review_required_count=1)
    if kind == "unwritable":
        data["stages"][6].update(status="warn", error_code="OUTPUTS_APPROVAL_QUEUE_UNWRITABLE")
        data["needs_g"] = [{"code": "OUTPUTS_APPROVAL_QUEUE_UNWRITABLE", "stage": "outputs", "severity": "action", "count": 1}]
        data.update(overall_status="warn", review_required_count=1)
    return data


def gapped(data, partitions):
    """Record each gap stage's outcomes partition and the matching needs-G totals; adoption warns when it has gaps."""
    for index, name in ((1, "delta"), (2, "adoption")):
        rows = partitions[name]
        data["stages"][index]["outcomes"] = [{"code": code, "count": count} for code, count in rows]
        data["stages"][index]["counts"] = dict(input=sum(count for _, count in rows), output=0, failed=0, skipped=0)
        coded = sum(count for code, count in rows if code[:3] in ("GA_", "GB_"))
        blocking = sum(count for code, count in rows if code[:3] == "GB_")
        for code, count in (("ADOPTION_CODED_GAPS", coded), ("ADOPTION_UNACCEPTED_GAP", blocking)):
            if count:
                data["needs_g"].append({"code": code, "stage": name, "severity": "action", "count": count})
        if name == "adoption" and coded:
            data["stages"][index].update(status="warn", error_code="ADOPTION_CODED_GAPS")
            data.update(overall_status="warn", review_required_count=1)


SHORTCUTS = re.compile(r'<nav aria-label="Affected stages">(.*?)</nav>', re.S)


def lines(html):
    """One text line per block of the Technical details box (run facts, each stage, new data); parts are joined with ' | '.

    A gap table reads as 'Adoption gaps | Gap | Messages | Disposition ; <row cells joined by |> ; ...' (rows end with ' ;').
    """
    body = SHORTCUTS.sub("", html.split("<summary>Technical details</summary>", 1)[1].split("</details>", 1)[0])
    body = re.sub(r"</(?:h1|h2|p|li|caption)>", " | ", body.replace("\n", " "))
    body = re.sub(r"</t[hd]><t[hd]>", " | ", body).replace("</tr>", " ; ")
    body = re.sub(r"</?section\b[^>]*>|<nav[^>]*>", "\n", body)
    return [re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", "", row))).strip(" |;") for row in body.split("\n") if row.strip()]


NAMES = ("sync", "delta", "adoption", "portal", "extract", "digest_gates", "outputs", "notify")
ZERO = "Counts: input 0, output 0, failed 0, skipped 0."
MISSING = "breakdown not recorded by this engine"
NO_GAPS = "No coded adoption gaps."
ITEM = "%s (%s): needs action, %d"
CODED = "Some emails could not be added to our records. Each one is noted with the reason."
UNACCEPTED = ("An email could not be added for a reason that is not on the list you agreed to accept. Someone still "
              "needs to accept that reason or fix the email.")
TABLE = "Adoption gaps | Gap | Messages | Disposition ; "
# Recorded gap partitions per stage: GA_ accepted, GB_ blocking, GAP_NONE the receipts without a coded gap.
GAPS = {
    "nogaps": {"delta": [], "adoption": [("GAP_NONE", 4)]},
    "mixed": {"delta": [("GB_SOURCE_HASH_MISMATCH", 2), ("GA_UNSUPPORTED_RFC822_PART", 5), ("GB_ORIGINAL_BYTES_CONFLICT", 2),
                        ("GAP_NONE", 4)],
              "adoption": [("GB_OTHER", 1), ("GA_OTHER", 1), ("GB_SOURCE_HASH_MISMATCH", 1),
                           ("GA_ORIGINAL_SCOPE_UNRESOLVED", 2), ("GAP_NONE", 2)]},
    "gapunmapped": {"delta": [], "adoption": [("GB_ZZZ_NEW_GAP_CODE", 2)]},
}


def golden(i, overall="ok", review=0):
    """The expected page of run i when every stage is clean; a test then replaces the lines that differ."""
    head = ("Run %s. Started 2026-03-01 %02d:59:00 PST, "
            "finished 2026-03-01 %02d:00:00 PST (Pacific time). Trigger: manual. Overall: %s. Items to review: %d." % (
                IDS[i], 3 + i, 4 + i, overall, review))
    stages = ["%d. %s: ok | No problem reported. | %s" % (n, name, ZERO) for n, name in enumerate(NAMES, 1)]
    stages[1] += " | " + MISSING  # delta and adoption: the default fixture records no gap breakdown (an older engine)
    stages[2] += " | " + MISSING
    stages[7] += " | The summary notification was sent."
    return [head] + stages + ["New data this run: documents 0, pages 0, extracted units 0, portal releases 0, request status changes 0."]


def pager(html):
    """The visible neighbour links: label -> run id (or /runs)."""
    nav = re.findall(r'<nav aria-label="Neighbouring runs" class="pager">(.*?)</nav>', html, re.S)
    return [(label, href) for href, label in re.findall(r'<a href="([^"]*)">([^<]*)</a>', nav[0])] if len(nav) == 1 else nav


WARN_EXTRACT = ("5. extract: warn | %s | Counts: input 3, output 2, failed 0, skipped 1. | Needs attention: | A document was read, but a "
                "safe copy of the original is not kept yet. (EXTRACT_PRESERVE_PENDING): for information, 1 | %s: needs action, 2")


class RunDetail(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / "t"
        (self.target / "reports").mkdir(parents=True)
        self.path = str(self.target / "run-report.json")

    def put(self, *kinds):
        for i, kind in enumerate(kinds):
            data = make(i, kind)
            (self.target / "reports" / (data["run_id"] + ".json")).write_text(json.dumps(data))

    def get(self, query):
        class Handler:
            sent = None
            options = {"run_report_path": self.path}
            path = "/run" + query

            def _send(self, status, body):
                self.sent = (status, body)

            def _fail(self, status, *_):
                self.sent = (status, "")
        handler = Handler()
        self.assertTrue(page.serve(handler))
        return handler.sent

    def detail(self, i):
        status, html = self.get("?id=" + IDS[i])
        self.assertEqual(status, 200)
        return html

    def lines(self, i):
        return lines(self.detail(i))

    # Owner: the stage-by-stage contract. Fails if a stage is omitted or reordered, a code shows without its
    # sentence, counts/needs-G/new-data/notify are lost, an unmapped code is hidden, or adjacent links are swapped.
    def test_run_detail_projects_clean_warn_fail_and_unknown(self):
        self.put("clean", "warn", "fail")
        clean_html, warn_html, fail_html = (self.detail(i) for i in range(3))
        self.assertEqual(lines(clean_html), golden(0))
        warn = golden(1, "warn", 1)  # extract warned with two needs-G items; new data counted
        warn[5] = WARN_EXTRACT % ("Some documents were left for a later update. (EXTRACT_BACKLOG_DEFERRED)",
                                  "A scanned document is waiting to be read. (AWAITING_OCR)")
        warn[9] = "New data this run: documents 2, pages 7, extracted units 0, portal releases 0, request status changes 0."
        self.assertEqual(lines(warn_html), warn)
        fail = golden(2, "fail")
        fail[1] = "1. sync: fail | The latest mail could not be fetched. (SYNC_FAILED) | " + ZERO
        for n in range(2, 9):
            fail[n] = "%d. %s: skipped | An earlier step failed, so this step was skipped. (UPSTREAM_FAILED) | %s" % (n, NAMES[n - 1], ZERO)
        fail[2] += " | " + MISSING  # delta and adoption: skipped, nothing recorded
        fail[3] += " | " + MISSING
        fail[8] += " | Not sent: An earlier step failed, so this step was skipped. (UPSTREAM_FAILED)"
        self.assertEqual(lines(fail_html), fail)
        self.assertNotIn("was sent", fail[8])
        # Adjacent links: older is run 0, newer is run 2; the oldest and newest runs show only the link that exists.
        self.assertEqual(pager(warn_html), [("Older run", "/run?id=" + IDS[0]), ("Newer run", "/run?id=" + IDS[2]),
                                            ("All runs", "/runs")])
        self.assertEqual(pager(clean_html), [("Newer run", "/run?id=" + IDS[1]), ("All runs", "/runs")])
        self.assertEqual(pager(fail_html), [("Older run", "/run?id=" + IDS[1]), ("All runs", "/runs")])

        self.assertIsNone(SHORTCUTS.search(clean_html))  # no empty navigation on a clean run
        for html, fragment, label, explanation in (
            (warn_html, "stage-5", "5. extract: warn", warn[5]),
            (fail_html, "stage-1", "1. sync: fail", fail[1]),
        ):
            with self.subTest(stage=label):
                nav = list(SHORTCUTS.finditer(html))
                self.assertEqual(len(nav), 1)  # missing or duplicate navigation
                self.assertLess(nav[0].end(), html.index("<section id="))  # no scrolling past the details to reach shortcuts
                self.assertEqual(re.findall(r'<a href="([^"]*)">([^<]*)</a>', nav[0][1]),
                                 [("#" + fragment, label)])  # catches wrong numbers/status and links to OK/skipped stages
                self.assertEqual(html.count(f' id="{fragment}"'), 1)  # broken or ambiguous fragment
                target = re.findall(rf'<section id="{fragment}"><h2>([^<]*)</h2><p>([^<]*)</p>', html)
                self.assertEqual(target, [(label, explanation.split(" | ")[1])])  # jumped to the wrong explanation

    # AGE-3184: the visible page. Fails if a code, run id or stage name shows outside Technical details, a failed or
    # warned step or a needs-you item is dropped, information-only items are pushed at G, steps that worked are listed
    # one by one, or a pending notification reads as sent.
    def test_visible_page_reads_in_plain_words(self):
        self.put("clean", "warn", "fail")
        pages = [self.detail(i) for i in range(3)]
        purpose = "Run details One check for new records: how it went, and anything that needs you. "
        expected = (
            "Mar 1, 3:59 AM · Started by hand · took 1 min Worked. All 8 steps worked. Nothing new came in. "
            "The summary message was sent. Newer run All runs",
            "Mar 1, 4:59 AM · Started by hand · took 1 min Worked, with a warning in reading documents. What happened "
            "Reading documents had a warning. Some documents were left for a later update. The other 7 steps worked. "
            "Needs you A scanned document is waiting to be read. Count: 2. New this time: 2 documents, 7 pages. "
            "The summary message was sent. Older run Newer run All runs",
            "Mar 1, 5:59 AM · Started by hand · took 1 min Failed at fetching mail and files. What happened Fetching mail "
            "and files failed. The latest mail could not be fetched. 7 later steps were skipped because of this. "
            "Nothing new was added. Older run All runs")
        for html, text in zip(pages, expected):
            with self.subTest(text[:14]):
                body = html[html.index("<main"):]
                self.assertEqual(visible_text(body).strip(), purpose + text)
                self.assertEqual(banned_words(html), [])
                self.assertEqual(html.count('class="task-primary"'), 0)  # nothing to decide on this page
        self.put("unmapped", "pending")
        unmapped, pending = (visible_text(self.detail(i)) for i in range(2))
        self.assertIn("Reading documents had a warning. There is no plain description of this yet. The code is under "
                      "Technical details.", unmapped)
        self.assertNotIn("ZZZ_", unmapped)
        self.assertIn("ZZZ_NEW_STAGE_CODE", self.detail(0))  # still there for debugging
        self.assertIn("Sending the summary was skipped. The summary message had not been sent", pending)
        self.assertNotIn("was sent", pending)

    # AGE-3184 review of #2293: a step skipped with no reason code is valid in a run report. Fails if that step is left
    # out of What happened, or the page or its one-line summary says every step worked.
    def test_step_skipped_without_a_reason_is_shown(self):
        data = make(0, "silent-skip")
        run_report.validate_run_report(data)  # a real, valid report, not a malformed one
        self.assertEqual(runs_page.summary(data), "Worked, but reading documents was skipped.")
        self.put("silent-skip")
        text = visible_text(self.detail(0))
        self.assertIn("Worked, but reading documents was skipped. What happened Reading documents was skipped. No reason "
                      "was given. The other 7 steps worked.", text)
        self.assertNotIn("steps worked.", text.replace("The other 7 steps worked.", ""))
        self.assertEqual(runs_page.summary(make(0, "pending")), "Worked, but sending the summary was skipped.")
        data["stages"][6].update(status="warn", error_code="OUTPUTS_APPROVAL_QUEUE_UNWRITABLE")
        self.assertEqual(runs_page.summary(data), "Worked, with a warning in updating lists and pages. "
                                                  "Skipped reading documents.")
        failed = make(1, "fail")  # the same step in a failed run, between steps skipped because of the failure
        failed["stages"][4].update(error_code=None)
        run_report.validate_run_report(failed)
        self.assertEqual(runs_page.summary(failed), "Failed at fetching mail and files. Skipped reading documents.")
        (self.target / "reports" / (failed["run_id"] + ".json")).write_text(json.dumps(failed))
        self.assertIn("Fetching mail and files failed. The latest mail could not be fetched. Reading documents was "
                      "skipped. No reason was given. 6 later steps were skipped because of this.",
                      visible_text(self.detail(1)))

    # A status-only shortcut list strands the reader at the top of the page when an OK stage needs action.
    def test_affected_stage_links_include_action_and_blocking_on_ok_stages(self):
        data = make(0, "warn")  # extract already warns and has an action item
        data["needs_g"] += [
            {"code": "GATE_REVIEW_REQUIRED", "stage": "digest_gates", "severity": "blocking", "count": 1},
            {"code": "PORTAL_RETRY_EXHAUSTED", "stage": "portal", "severity": "info", "count": 1},
            {"code": "ADOPTION_CODED_GAPS", "stage": "adoption", "severity": "action", "count": 2},
            {"code": "ADOPTION_UNACCEPTED_GAP", "stage": "adoption", "severity": "action", "count": 1},
        ]
        (self.target / "reports" / (IDS[0] + ".json")).write_text(json.dumps(data))
        html = self.detail(0)
        needs = visible_text(html.split("<h2>Needs you</h2>", 1)[1].split("</ul>", 1)[0]).strip()
        self.assertEqual(needs, "Urgent: New findings are waiting for a person to review them. Count: 1. "
                         "Review findings A scanned document is waiting to be read. Count: 2. "
                         "%s Count: 2. %s Count: 1." % (CODED, UNACCEPTED))  # urgent first, info-only left out
        self.assertEqual(html.split("<main", 1)[1].count('<a href="/findings/review">Review findings</a>'), 1)
        nav = SHORTCUTS.findall(html)
        self.assertEqual(len(nav), 1)
        expected = [("stage-3", "3. adoption: ok"), ("stage-5", "5. extract: warn"), ("stage-6", "6. digest_gates: ok")]
        self.assertEqual(re.findall(r'<a href="#([^"]*)">([^<]*)</a>', nav[0]), expected)
        for fragment, label in expected:
            with self.subTest(stage=label):
                self.assertEqual(html.count(f' id="{fragment}"'), 1)
                section = html.split(f'<section id="{fragment}">', 1)[1].split("</section>", 1)[0]
                self.assertTrue(section.startswith(f"<h2>{label}</h2>"))
                self.assertIn("Needs attention:", section)

        # Validation rejects zero on disk; exercise the render boundary directly for the count guard.
        clean = make(0, "clean")
        clean["needs_g"] = [{"code": "AWAITING_OCR", "stage": "extract", "severity": "action", "count": 0}]
        self.assertIsNone(SHORTCUTS.search(page.render([clean], 0)))

    # Owner: unmapped codes. Fails if an unmapped notification reason falls through to generic copy, the family fallback
    # shadows a fixed entry or changes other unknown codes, or a notification prefix bypasses unsafe-token refusal.
    def test_unmapped_codes_keep_their_token_and_use_the_appropriate_fallback(self):
        self.put("notify-unmapped", "unmapped", "notify-failed")
        unmapped_notify = "NOTIFY_FIXTURE_TRANSPORT_ERROR: The summary message could not be sent."
        known_notify = "The summary message could not be sent. (NOTIFY_FAILED)"
        for i, explanation in ((0, unmapped_notify), (2, known_notify)):
            with self.subTest(run=i):
                self.assertEqual(self.lines(i)[8], f"8. notify: fail | {explanation} | {ZERO} | Not sent: {explanation}")
        self.assertIn("5. extract: warn | ZZZ_NEW_STAGE_CODE: no description yet | Counts: input 3, output 2, failed 0, skipped 1. | "
                      "Needs attention: | A document was read, but a safe copy of the original is not kept yet. (EXTRACT_PRESERVE_PENDING): "
                      "for information, 1 | ZZZ_NEW_GAP_CODE: no description yet: needs action, 2", self.lines(1))
        for unsafe in ("<script>x</script>", "NOTIFY_<script>x</script>", None):
            with self.subTest(unsafe=unsafe):
                self.assertEqual(console_codes.explain(unsafe), "Unrecognised code: no description yet")

    def gap_page(self, kind, overall="ok", review=0):
        """The page lines of the only run, after proving everything outside the delta and adoption stages is the clean golden."""
        self.put(kind)
        page_lines, base = self.lines(0), golden(0, overall, review)
        self.assertEqual(len(page_lines), len(base))
        for n in (0, 1, 4, 5, 6, 7, 8, 9):
            self.assertEqual(page_lines[n], base[n])
        return page_lines

    def stage(self, n, status, problem, count, *tail):
        return " | ".join(["%d. %s: %s" % (n, NAMES[n - 1], status), problem,
                           "Counts: input %d, output 0, failed 0, skipped 0." % count] + list(tail))

    # Owner: the gap table with no gaps. Fails if a recorded empty or remainder-only partition shows a table row, shows the
    # legacy missing message, or a GAP_NONE remainder is shown as a gap.
    def test_run_detail_gap_breakdown_no_gaps(self):
        got = self.gap_page("nogaps")
        self.assertEqual(got[2], self.stage(2, "ok", "No problem reported.", 0, NO_GAPS))  # recorded zero input
        self.assertEqual(got[3], self.stage(3, "ok", "No problem reported.", 4, NO_GAPS))  # four receipts, none coded
        self.assertNotIn("GAP_NONE", self.get("?id=" + IDS[0])[1])
        self.assertNotIn("<table", self.get("?id=" + IDS[0])[1])

    # Owner: the mixed table. Fails if rows are not sorted by count then code (accepted before blocking on a tie), a disposition
    # is taken from the stage status or current policy, the Other bucket or a remainder is mis-shown, or wire codes leak.
    def test_run_detail_gap_breakdown_mixed_sorted(self):
        got = self.gap_page("mixed", "warn", 1)
        needs = lambda coded, blocking: (ITEM % (CODED, "ADOPTION_CODED_GAPS", coded), ITEM % (UNACCEPTED, "ADOPTION_UNACCEPTED_GAP", blocking))
        row = lambda text, code, count, disposition: "%s (%s) | %d | %s" % (text, code, count, disposition)
        delta = (row("An email attached inside another email could not be added. This does not stop the update.", "UNSUPPORTED_RFC822_PART", 5, "accepted"),
                 row("We already hold this original, but at a different size.", "ORIGINAL_BYTES_CONFLICT", 2, "blocking"),
                 row("A saved file of the email does not match the fingerprint its note gives.", "SOURCE_HASH_MISMATCH", 2, "blocking"))
        adoption = (row("We have not decided yet whether this original belongs to the project. This does not stop the update.", "ORIGINAL_SCOPE_UNRESOLVED", 2, "accepted"),
                    row("Other emails that could not be added are counted here.", "OTHER", 1, "accepted"),
                    row("Other emails that could not be added are counted here.", "OTHER", 1, "blocking"),
                    row("A saved file of the email does not match the fingerprint its note gives.", "SOURCE_HASH_MISMATCH", 1, "blocking"))
        self.assertEqual(got[2], self.stage(2, "ok", "No problem reported.", 13, "Needs attention:", *needs(9, 4), TABLE + " ; ".join(delta)))
        self.assertEqual(got[3], self.stage(3, "warn", CODED + " (ADOPTION_CODED_GAPS)", 7, "Needs attention:", *needs(5, 2),
                                            TABLE + " ; ".join(adoption)))  # delta stays ok: the status never sets a disposition
        html = self.get("?id=" + IDS[0])[1]
        self.assertEqual(html.count("<table"), 2)
        for wire in ("GAP_NONE", "GA_", "GB_"):
            self.assertNotIn(wire, html)

    # Owner: unmapped gap codes. Fails if a safe code missing from the table is dropped or shown without its count/disposition.
    def test_run_detail_gap_breakdown_unmapped(self):
        got = self.gap_page("gapunmapped", "warn", 1)
        self.assertEqual(got[3], self.stage(3, "warn", CODED + " (ADOPTION_CODED_GAPS)", 2, "Needs attention:",
                                            ITEM % (CODED, "ADOPTION_CODED_GAPS", 2), ITEM % (UNACCEPTED, "ADOPTION_UNACCEPTED_GAP", 2),
                                            TABLE + "ZZZ_NEW_GAP_CODE: no description yet | 2 | blocking"))

    # Owner: reports without the field. Fails if an old report (even one with the aggregate needs-G item) shows a table or the
    # no-gaps wording instead of the exact missing wording under both stages.
    def test_run_detail_gap_breakdown_old_report(self):
        got = self.gap_page("oldgaps", "warn", 1)
        self.assertEqual(got[2], self.stage(2, "ok", "No problem reported.", 0, MISSING))
        self.assertEqual(got[3], self.stage(3, "warn", CODED + " (ADOPTION_CODED_GAPS)", 0, "Needs attention:",
                                            ITEM % (CODED, "ADOPTION_CODED_GAPS", 3), MISSING))
        self.assertNotIn("<table", self.get("?id=" + IDS[0])[1])

    # Owner: the outputs queue code. Fails if the new stage code is hidden or shown without its operator sentence.
    def test_unwritable_queue_code_shows_the_operator_sentence(self):
        self.put("unwritable")
        sentence = ("Drafts cannot be saved for your approval because their folder cannot be written to. Someone who looks "
                    "after the system must set the folder up for the records program.")
        got = self.lines(0)[7]
        self.assertIn("7. outputs: warn | %s (OUTPUTS_APPROVAL_QUEUE_UNWRITABLE)" % sentence, got)
        self.assertIn("%s (OUTPUTS_APPROVAL_QUEUE_UNWRITABLE): needs action, 1" % sentence, got)

    # Owner: notify wording. Fails if a pending or skipped notification is described as sent.
    def test_pending_notification_is_not_called_sent(self):
        self.put("pending")
        html = self.detail(0)
        self.assertIsNone(SHORTCUTS.search(html))  # a skipped stage with a code must not enable shortcuts
        notify = lines(html)[8]
        self.assertIn("Not sent yet: The summary message had not been sent yet when this report was written. (NOTIFY_PENDING)", notify)
        self.assertNotIn("was sent.", notify)

    # Owner: the route contract. Fails if a missing, repeated, extra, malformed or path-like id is accepted as a lookup or a
    # file location, an unknown valid id is not 404, or an unreadable history is shown as an unknown run.
    def test_run_id_requires_exact_query_and_lookup(self):
        self.put("clean")
        bad = ("", "?", "?id=", "?id=" + IDS[0] + "&id=" + IDS[0], "?id=" + IDS[0] + "&x=1", "?x=" + IDS[0], "?id=" + IDS[0] + "%0A",
               "?id=" + IDS[0][:-1], "?id=" + IDS[0].upper(), "?id=../reports/" + IDS[0], "?id=%2e%2e%2f" + IDS[0], "?ID=" + IDS[0])
        for query in bad:
            with self.subTest(query):
                self.assertEqual(self.get(query), (400, ""))
        self.assertEqual(self.get("?id=run_20260101T000000Z_deadbeef"), (404, ""))
        self.assertEqual(self.get("?id=" + IDS[0])[0], 200)  # positive control
        (self.target / "reports" / "run_20260101T000000Z_deadbeef.json").write_text("{not json")  # invalid file: still unknown
        self.assertEqual(self.get("?id=run_20260101T000000Z_deadbeef"), (404, ""))
        (self.target / "reports").rename(self.target / "moved")
        status, html = self.get("?id=" + IDS[0])
        self.assertEqual(status, 200)
        self.assertIn("unavailable (reports_missing)", html)
        self.assertNotIn("Older run", html)
        self.assertNotIn("unavailable (reports_missing)", visible_text(html))
        self.assertIn("The update history could not be read, so this run cannot be shown.", html)
        self.path = str(self.target / "other.json")
        self.assertIn("not configured on this console", self.get("?id=" + IDS[0])[1])

    # Owner: registration. Fails if the page is not served by the real panel, or answers an id the engine would not mint.
    def test_page_is_served_by_the_panel(self):
        self.put("clean", "warn")
        (self.target / "run-outputs" / "run_1").mkdir(parents=True)
        live = serve_export(self.target, "run_1", actor="operator", system=False, run_report_path=self.path)
        thread = threading.Thread(target=live.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (live.shutdown(), live.server_close(), thread.join()))
        self.assertEqual(fetch(live, "/run")[0], 400)
        self.assertEqual(fetch(live, "/run?id=run_20260101T000000Z_deadbeef")[0], 404)
        status, html = fetch(live, "/run?id=" + IDS[1])
        self.assertEqual(status, 200)
        self.assertIn("EXTRACT_BACKLOG_DEFERRED", html)


def unexplained(source):
    """Code-shaped string literals anywhere in the module (producer positions: result(), needs() and tables) with no table entry."""
    found = {n.value for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Constant) and isinstance(n.value, str)
             and console_codes.CODE_RE.fullmatch(n.value)}
    return found - set(console_codes.CODES) - set(ALLOWED)


# mail_adoption.py gap-code literals with no sentence on purpose, code -> reason (none: every code it emits has one).
GAP_ALLOWED = {}
# Codes mail_adoption relays from mail_delta (source path, MIME); each needs a sentence.
RELAYED_DELTA = """INVALID_SOURCE_PATH SOURCE_PATH_ESCAPE SOURCE_IS_OUTPUT INVALID_MIME_CONTENT_TYPE INVALID_RELATED_CONTAINER
AMBIGUOUS_RELATED_CONTENT_ID INVALID_RELATED_CONTENT_ID INVALID_RELATED_START MISSING_RELATED_ROOT RELATED_ROOT_TYPE_MISMATCH INVALID_EML
MIME_PART_LIMIT INVALID_MULTIPART_DISPOSITION UNSUPPORTED_ATTACHED_MULTIPART_PART INVALID_MIME_CONTAINER INVALID_LEAF_DISPOSITION
MIME_PAYLOAD_SIZE_LIMIT AMBIGUOUS_INLINE_TEXT_PART AMBIGUOUS_INLINE_BODY_PART SOURCE_SIZE_MISMATCH SOURCE_HASH_MISMATCH
QUARANTINED_HASH QUARANTINED_PATH UNLISTED_MIME_ATTACHMENT MISSING_OR_MISMATCHED_MIME_PART MIME_FILENAME_MISMATCH
EXPORT_FILENAME_MISMATCH MIME_CONTENT_TYPE_MISMATCH INVALID_RECEIPT_SHAPE MAIL_WIRE_RECEIPT_MISMATCH"""


def options(node):
    """The string values an expression can take: literals, either branch of a conditional, and '+' compositions of those."""
    if isinstance(node, ast.Constant):
        return {node.value} if isinstance(node.value, str) else set()
    if isinstance(node, ast.IfExp):
        return options(node.body) | options(node.orelse)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return {a + b for a in options(node.left) for b in options(node.right)}
    return set()  # str(error) and other relayed values: covered by the RELAYED_* lists


def gap_literals(source):
    """Upper-cased gap codes: values returned by binding_conflict/mime_precheck/save_refusal and ACCEPTED_GAP_CODES members."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name in ("binding_conflict", "mime_precheck", "save_refusal"):
            for ret in (n for n in ast.walk(node) if isinstance(n, ast.Return) and n.value is not None):
                found |= options(ret.value)
        elif isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "ACCEPTED_GAP_CODES" for t in node.targets):
            found |= {n.value for n in ast.walk(node.value) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    return {code.upper() for code in found}


class CodeTable(unittest.TestCase):
    # Owner: code coverage drift. Fails if the engine emits a code in run_stages.py that the table cannot explain, or the
    # allow-list hides a code that has a sentence.
    def test_every_run_stages_code_is_explained_or_allowed(self):
        source = Path(run_stages.__file__).read_text(encoding="utf-8")
        self.assertEqual(unexplained(source), set())
        self.assertEqual(set(ALLOWED) & set(console_codes.CODES), set())
        added = source.replace('"OUTPUTS_TIMELINE_UNAVAILABLE"', '"OUTPUTS_BRAND_NEW_UNAVAILABLE"')
        self.assertEqual(unexplained(added), {"OUTPUTS_BRAND_NEW_UNAVAILABLE"})  # the walk sees a new producer literal
        for code, text in console_codes.CODES.items():
            self.assertTrue(console_codes.CODE_RE.fullmatch(code) and text.endswith(".") and code not in text, code)

    # Owner: gap code coverage drift. Fails if mail_adoption.py gains a coded-gap literal (a returned code in binding_conflict or
    # mime_precheck, a composed branch, or an ACCEPTED_GAP_CODES member) with no sentence, or a relayed MIME/source code
    # the adopter can pass through loses its sentence or its producer literal.
    def test_every_mail_adoption_gap_code_is_explained_or_allowed(self):
        source = "\n".join(Path(module.__file__).read_text(encoding="utf-8") for module in (mail_adoption, original_store))
        found = gap_literals(source)
        self.assertLessEqual({"ORIGINAL_SCOPE_UNRESOLVED", "ORIGINAL_SCOPE_NOT_IN_SCOPE", "SOURCE_UNREADABLE", "UNSUPPORTED_RFC822_PART"}, found)
        self.assertEqual(found - set(console_codes.CODES) - set(GAP_ALLOWED), set())
        self.assertEqual(set(GAP_ALLOWED) & set(console_codes.CODES), set())
        for old, new, expected in (('"source_unreadable"', '"source_brand_new"', "SOURCE_BRAND_NEW"),  # a new returned literal
                                   ('"not_in_scope"', '"brand_new_scope"', "ORIGINAL_SCOPE_BRAND_NEW_SCOPE")):  # a new composed branch
            self.assertEqual(gap_literals(source.replace(old, new)) - found, {expected})
        text = Path(mail_delta.__file__).read_text(encoding="utf-8")
        for code in RELAYED_DELTA.split():
            self.assertIn(code, console_codes.CODES)
            self.assertIn('"%s"' % code.lower(), text, code)
        self.assertLessEqual({"RFC822_MISSING_RECEIPT", "RFC822_UNLISTED_RECEIPT", "RFC822_RECEIPT_MISMATCH", "MAIL_HEADER_BOUND",
                              "MAIL_HEADER_IDENTITY_BOUND"}, set(console_codes.CODES))  # what a dry run says of a receipt a save would refuse


if __name__ == "__main__":
    unittest.main()
