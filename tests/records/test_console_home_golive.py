"""Offline Home go-live contract tests with synthetic report and evidence archives."""
import re
import tempfile
import threading
from pathlib import Path
from unittest import mock

from campaign_tool import approval
from campaign_tool.records import golive_catalog, public_updates
from tests.records.export_console import serve_export
from tests.records.test_admin_panel import AS_OF, Base, Http
from tests.records.test_console_home import RUN, fixture
from tests.records.test_golive_ledger import record, report, set_stage


class HomeGoLiveTests(Base):
    UNAVAILABLE = "Go-live status unavailable."

    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name) / "project"
        self.project.mkdir(mode=0o700)
        fixture(self.project)
        public_updates.init(self.project)  # a readable (OFF) switch: otherwise an export leaves the two public updates out
        self.target = Path(folder.name) / "synthetic-target"
        self.reports = self.target / "reports"
        self.evidence = self.target / "golive-evidence"
        self.reports.mkdir(parents=True)
        self.evidence.mkdir()
        self.client = self.start(self.target / "run-report.json")

    def start(self, report_path):
        server = serve_export(self.project, RUN, actor="operator", as_of=AS_OF, system=False,
                              run_report_path=report_path)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join()))
        return Http(server.server_port)

    def write_live(self, stage):
        return self.write(self.evidence / f"20260102T000000Z-{stage}-live-cccccccc.json", record(stage, "live"))

    def get(self, expected, client=None):
        status, _, page = (client or self.client).send("GET", "/")
        self.assertEqual(status, 200)
        # G 11-29: no build progress on Home (no counts, no Go-live link). G 12-05 (AGE-894): Home names each stage that
        # is not working yet, with its reason and owner, and says unknown when stage status cannot be read.
        self.assertNotIn('of 22', page)
        self.assertNotIn('golive-status', page)
        self.assertNotIn('href="/golive"', page)
        section = re.search(r'<section id="not-working">.*?</section>', page, re.S)[0]
        self.assertEqual('which steps are not working yet' in section, expected == self.UNAVAILABLE)
        if expected != self.UNAVAILABLE:
            code, _, internal = (client or self.client).send("GET", "/golive")
            self.assertEqual(code, 200)
            self.assertIn(expected.split(";", 1)[0], internal)
        return page

    @staticmethod
    def rest(page):
        """Home without its Not working yet section: nothing else reads the go-live inputs. And without the time of the export."""
        return re.sub(r'<section id="not-working">.*?</section>|export \S+, exported \S+', '', page, flags=re.S)

    def test_c1_first_ordered_step_and_pipeline_count(self):
        """C1: The first planned item need not be the first unfinished ledger row."""
        # Counting A1 or choosing the first unfinished row would give the wrong line.
        archive = report()
        set_stage(archive, "sync")
        self.write(self.reports / (archive["run_id"] + ".json"), archive)
        self.write_live("A1")
        page = self.get("1 of 22 pipeline stages live; 0 pipeline stages machine-proven · Next: pipeline — Rehearse offline for stage 7 (Catalogue / adoption).")
        section = re.search(r'<section id="not-working">.*?</section>', page, re.S)[0]
        self.assertNotIn('<strong>Reading incoming email</strong>', section)  # step 2 is live in the report
        self.assertNotIn('<strong>This console</strong>', section)  # A1, a console row, not a pipeline step
        # Plain step names (AGE-3184): no stage number, no ledger label.
        self.assertIn('<strong>Filing documents</strong><span>Next: a practice run.</span>', section)
        self.assertNotIn('Stage ', section)
        self.assertNotIn('Catalogue / adoption', section)

    def test_c1_all_live(self):
        """C1: An empty plan is complete, not unavailable or a missing first item error."""
        for stage in golive_catalog.STAGES:
            self.write_live(stage)
        page = self.get("22 of 22 pipeline stages live; 2 pipeline stages machine-proven · No planned actions.")
        self.assertIn('<section id="not-working"><h2>Everything runs for real</h2></section>', page)
        self.assertNotIn('Not working yet', page)

    def test_c2_missing_or_invalid_inputs(self):
        """C2: Missing or invalid archives change only the Not working yet section, with no error detail."""
        self.write_live("1")
        baseline = self.rest(self.get("1 of 22 pipeline stages live; 1 pipeline stage machine-proven · "
                                      "Next: pipeline — Rehearse offline for stage 2 (Email intake / sync)."))
        with self.subTest(input="unconfigured"):
            self.assertEqual(self.rest(self.get(self.UNAVAILABLE, self.start(None))), baseline)
        for directory in (self.reports, self.evidence):
            with self.subTest(input=directory.name, failure="missing"):
                moved = directory.rename(self.target / "moved")
                self.assertEqual(self.rest(self.get(self.UNAVAILABLE)), baseline)
                moved.rename(directory)
            with self.subTest(input=directory.name, failure="invalid"):
                invalid = self.write(directory / "synthetic-private-detail.json", {"invalid": True})
                page = self.get(self.UNAVAILABLE)
                self.assertEqual(self.rest(page), baseline)
                self.assertNotIn("synthetic-private-detail", page)
                invalid.rename(directory / "ignored.txt")

    def test_narrow_overview_styles_stay_on_home(self):
        """The narrow spacing rule must reach Home, not the shared Go-live layout."""
        media = '@media(max-width:360px)'
        status, _, home_page = self.client.send("GET", "/")
        self.assertEqual(status, 200)
        page_style = re.search(r'<style id="page-style">(.*?)</style>', home_page, re.S)
        self.assertIn(media, page_style[1] if page_style else "")
        status, _, golive_page = self.client.send("GET", "/golive")
        self.assertEqual(status, 200)
        self.assertNotIn(media, golive_page)

    def test_c3_other_system_lines_unchanged(self):
        """C3: The banner leaves the existing System links, counts and order intact."""
        # The whole-page pin uses a bare Home model. Also check the route with go-live enabled.
        with mock.patch.object(approval, "anchor_state", return_value={"state": "ok"}):
            page = self.get(self.UNAVAILABLE, self.start(None))
        self.assertEqual(re.findall(r'<section id="system">.*?</section>', page), [
            '<section id="system"><h2>System</h2><ul>'
            '<li><a href="/runs">Last update</a>: unknown</li>'
            '<li><a href="/drafts?state=pending">Drafts not decided</a>: 3</li>'
            '<li id="approval-anchor">Approvals: Working. Each one is checked before it is used.</li>'
            '<li>Not set up on this console: redactions to sign and findings to review.</li></ul></section>'
        ])
