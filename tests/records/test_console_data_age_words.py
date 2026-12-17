"""The data-age strip and page footer speak plain words (AGE-3184; G 12-12: no run ids, "export" or other internal labels).

Contract: the strip under the header says when the records were last updated and, when it matters, that they are out of
date. The exact run and export stay on the page, folded under Technical details, byte for byte (the go-live console
readback looks for that footer line). The believable bug: the strip prints "Data from run run_..., exported ..." or a
footer line with the run and export names in plain view on Home and the error pages.
"""
import json
import re
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from campaign_tool.records import console_data_age as age
from tests.records import test_console_snapshot as snapshots
from tests.records.test_console_copy import banned_words, visible_text

TECH = '<details class="tech"><summary>Technical details</summary>'


class Words(unittest.TestCase):
    def test_how_long_ago_reads_in_words(self):
        for delta, words in ((timedelta(minutes=59), "less than an hour ago"), (timedelta(hours=1), "1 hour ago"),
                             (timedelta(hours=47, minutes=59), "47 hours ago"), (timedelta(hours=48), "2 days ago"),
                             (timedelta(days=9, hours=23), "9 days ago")):
            with self.subTest(delta=delta):
                self.assertEqual(age._ago(delta), words)

    def test_time_is_pacific_with_am_and_pm(self):
        for stamp, words in (("2026-11-10T20:00:00Z", "Nov 10, 12:00 PM"), ("2026-11-10T08:05:00Z", "Nov 10, 12:05 AM"),
                             ("2026-07-04T19:30:00Z", "Jul 4, 12:30 PM"), ("2026-11-11T06:59:00Z", "Nov 10, 10:59 PM")):
            with self.subTest(stamp=stamp):
                self.assertEqual(age._when(datetime.fromisoformat(stamp)), words)

    def test_a_page_ending_on_its_own_fold_takes_the_footer_into_it(self):
        # Draft history (census 12-16) ended on its own Technical details, then the footer's: two folds in a row.
        footer = '<footer class="muted"><p>Run run_1, export e, exported x.</p></footer>'
        own = TECH + "<p>Own.</p></details>"
        nested = '<details class="x"><summary>s</summary>' + own + "</details>"
        for before, merged in (("<section>" + own + "</section>", True), (own + "\n", True),
                               (own + '<p><a href="/">Back</a></p>', False),  # something G reads sits between
                               (nested, False), ('<details class="x"><summary>s</summary></details>', False),
                               (own + '<details class="x"><summary>s</summary></details>', False)):
            with self.subTest(before=before):
                out = age._fold_footer("<main>" + before + footer + "</main>")
                self.assertEqual(out.count("<p>Run run_1, export e, exported x.</p>"), 1)  # the readback line
                self.assertEqual(out.count('<footer class="muted">'), 1)
                self.assertEqual(out.count(TECH), before.count(TECH) + (not merged))
                self.assertEqual(("<p>Own.</p>" + footer + "</details>") in out, merged)

    def test_footer_folds_only_the_panel_footer_at_the_end_of_main(self):
        footer = '<footer class="muted"><p>Run run_1, export e, exported x.</p></footer>'
        self.assertEqual(age._fold_footer("<main>a" + footer + "</main>"),
                         '<main>a<footer class="muted">' + TECH + "<p>Run run_1, export e, exported x.</p></details>"
                         "</footer></main>")
        for body in ("<main>a</main>", '<main><footer class="muted"><p>Other</p></footer></main>',
                     "<main>" + footer + "<p>after</p></main>"):
            with self.subTest(body=body):
                self.assertEqual(age._fold_footer(body), body)


class Served(snapshots.Panel):
    now = datetime(2026, 11, 11, tzinfo=timezone.utc)

    def stamp(self, value):
        path = self.root / "current" / "EXPORT.json"
        manifest = json.loads(path.read_text())
        manifest["exported_at"] = value
        path.chmod(0o600)
        path.write_text(json.dumps(manifest))
        path.chmod(0o400)

    def parts(self, page):
        strip = re.search(r'</header>(<div class="data-age"[^>]*>.*?</div>)', page)
        footer = re.search(r'<footer class="muted">.*?</footer>', page)
        assert strip is not None and footer is not None, page[-600:]
        return strip.group(1), footer.group(0)

    def test_home_and_error_pages_say_when_in_words_and_fold_the_run(self):
        name = self.make_export()
        self.up(as_of=self.now.date().isoformat())
        marker = "<p>Run %s, export %s, exported %s.</p>" % (snapshots.RUN, name, "2026-11-10T20:00:00Z")
        for stamp, shown in (("2026-11-10T20:00:00Z", "Last updated Nov 10, 12:00 PM (4 hours ago)"),
                             ("2026-11-08T23:00:00Z",
                              "Last updated Nov 8, 3:00 PM (2 days ago) Out of date: more than 13 hours old.")):
            self.stamp(stamp)
            for path, status in (("/", 200), ("/nope", 404)):
                with self.subTest(stamp=stamp, path=path):
                    page = self.get(path, status)
                    strip, footer = self.parts(page)
                    self.assertEqual(visible_text(strip).strip(), shown)
                    self.assertEqual(banned_words(strip + footer), [])
                    self.assertNotIn(snapshots.RUN, visible_text(strip + footer))
                    self.assertTrue(footer.startswith('<footer class="muted">' + TECH), footer)
                    self.assertIn(marker.replace("2026-11-10T20:00:00Z", stamp), footer)  # the readback line, intact
                    self.assertEqual(page.count('<footer class="muted">'), 1)

    def test_a_task_page_keeps_the_run_inside_run_details_once(self):
        # AGE-3184 census 12-16: the box opened "Run run_..., export ..., exported 2026-...Z." in plain view. Contract:
        # the footer moves into the box once and its run and export names fold under Technical details there, the
        # readback line byte for byte; the box's open words carry no run id.
        name = self.make_export()
        self.stamp("2026-11-10T20:00:00Z")
        self.up(as_of=self.now.date().isoformat())
        page = self.get("/board")
        main, details = page.split('<details class="run-details"><summary>About this data</summary>')
        self.assertNotIn('class="data-age"', main)
        self.assertIn("Last updated Nov 10, 12:00 PM (4 hours ago)</div>", details)
        marker = "<p>Run %s, export %s, exported 2026-11-10T20:00:00Z.</p>" % (snapshots.RUN, name)
        # The box has its own Technical details (the date legend), so the footer shares that one fold.
        self.assertIn(TECH + '<footer class="muted">' + marker + "</footer>", details)
        self.assertEqual(details.count(TECH), 1)
        self.assertNotIn(snapshots.RUN, re.sub(r'<details class="tech">.*?</details>', "", details, flags=re.S))
        self.assertEqual(page.count('<footer class="muted">'), 1)
        self.assertEqual(page.count(marker), 1)

    def test_what_needs_attention_has_one_technical_details_fold(self):
        # AGE-3184 census 12-16: What needs attention showed "Technical details", the legal note, then a second
        # "Technical details" for the run and export. Contract: the note comes first and the footer joins the page's
        # own fold, so the page has one, with the readback line in it once. Nearest allowed: the note stays on the
        # page, in plain view.
        name = self.make_export()
        self.stamp("2026-11-10T20:00:00Z")
        self.up(as_of=self.now.date().isoformat())
        page = self.get("/oversight")
        self.assertEqual(page.count(TECH), 1)
        fold = page[page.index(TECH):]
        marker = "<p>Run %s, export %s, exported 2026-11-10T20:00:00Z.</p>" % (snapshots.RUN, name)
        self.assertIn('<footer class="muted">' + marker + "</footer></details>", fold)
        self.assertEqual(page.count(marker), 1)
        note = "Past due and stuck are counted from our own records, not a legal finding."
        self.assertIn(note, page[:page.index(TECH)])

    def test_unreadable_time_never_claims_a_time(self):
        self.make_export()
        self.up(as_of=self.now.date().isoformat())
        for stamp in (None, "nonsense", "2026-11-11T00:00:01Z"):
            with self.subTest(stamp=stamp):
                self.stamp(stamp)
                strip, footer = self.parts(self.get("/nope", 404))
                self.assertEqual(visible_text(strip).strip(), "Last updated: unknown")
                self.assertEqual(banned_words(strip + footer), [])


class Unpinned(unittest.TestCase):
    def test_a_box_with_its_own_fold_takes_the_footer_into_it(self):
        # One Technical details per box (census 12-16: Settings and the research and date pages showed two).
        pin = SimpleNamespace(run_id="run_1", name="e", exported_at="2026-11-10T20:00:00+00:00")
        now = datetime(2026, 11, 11, tzinfo=timezone.utc)
        footer = '<footer class="muted"><p>Run run_1, export e, exported x.</p></footer>'
        box = '<details class="run-details"><summary>About this data</summary><!--run-stamp-->'
        nested = '<details class="x"><summary>s</summary>' + TECH + "<p>deep</p></details></details>"
        for inside, after, merged in (
                ("<p>Words.</p>" + TECH + "<p>Own.</p></details>", "", True),
                ("<p>Words.</p>" + nested + TECH + "<p>Own.</p></details>", "", True),  # the top-level one
                ("<p>Words.</p>", TECH + "<p>Own.</p></details>", False),  # a fold after the box is not the box's
                ("<p>Words.</p>" + nested, "", False)):  # nor is one nested in another fold
            with self.subTest(inside=inside, after=after):
                out = age.insert("<header></header><main>" + box + inside + "</details>" + after + footer + "</main>",
                                 pin=pin, now=now)
                self.assertEqual(out.count("<p>Run run_1, export e, exported x.</p>"), 1)  # the readback line
                self.assertEqual(out.count('<footer class="muted">'), 1)
                self.assertEqual(out.count(TECH), inside.count(TECH) + after.count(TECH) + (not merged))
                self.assertEqual(TECH + footer + "<p>Own.</p></details></details>" in out, merged)
                if not merged:  # the footer's own fold sits at the top of the box, as before
                    self.assertIn("</div>" + '<footer class="muted">' + TECH + "<p>Run run_1", out)

    def test_no_pin_leaves_the_footer_and_live_label_alone(self):
        body = '<header></header><main>x<footer class="muted"><p>Run r</p></footer></main>'
        self.assertEqual(age.insert(body, live=True),
                         '<header></header><div class="data-age" style="grid-column:1/-1;overflow-wrap:anywhere">'
                         'Live project data</div><main>x<footer class="muted"><p>Run r</p></footer></main>')
        pin = SimpleNamespace(run_id="run_1", name="e", exported_at="2026-11-10T20:00:00+00:00")
        out = age.insert(body, pin=pin, now=datetime(2026, 11, 11, tzinfo=timezone.utc))
        self.assertIn("Last updated Nov 10, 12:00 PM (4 hours ago)", out)
        self.assertIn(TECH + "<p>Run r</p></details>", out)
