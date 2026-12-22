"""AGE-3184: Documents and Policy comparison name each agency by its own name from the fact sheets, never by its key.

Live census 12-15 01:50: /comparison and /documents headed agencies "Arroyogrande", "Slo sheriff", "Calpoly" (the
key read as words) while /facts, from the same run, named them "City of Arroyo Grande / Arroyo Grande Police
Department". Believable bugs: a page goes back to the key; another agency's name is used; an unreadable fact-sheet
file breaks the page instead of falling back to the old wording; the export and live consoles name agencies
differently.
"""
import http.client
import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from campaign_tool.records import console_page_facts as facts
from tests.records import test_console_board as tcb, test_console_comparison as tcc, test_console_documents as tcd
from tests.records import test_console_facts as tcf
from tests.records.export_console import console_for, serve_export
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_runs import fetch
from tests.records.test_console_snapshot import RUN, Panel


def named(agency, name):
    sheet = tcf.sheet(agency)
    sheet["agency"] = name
    return sheet


class Helper(unittest.TestCase):
    def test_a_name_wins_and_a_missing_one_keeps_the_old_words(self):
        names = {"slo-sheriff": "San Luis Obispo County Sheriff"}
        self.assertEqual(facts.agency_name("slo-sheriff", names), "San Luis Obispo County Sheriff")
        self.assertEqual(facts.agency_name("calpoly", names), "Calpoly")  # not in the sheets: the old wording
        self.assertEqual(facts.agency_name("calpoly", None), "Calpoly")

    def test_unreadable_or_missing_sheets_give_no_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(facts.agency_names(tmp, RUN), {})
            out = Path(tmp) / "run-outputs" / RUN
            out.mkdir(parents=True)
            (out / "agency-factsheets.json").write_text("{not json")
            self.assertEqual(facts.agency_names(tmp, RUN), {})
            (out / "agency-factsheets.json").write_text(json.dumps(tcf.doc(run=RUN, agencies=[
                named("alpha-pd", "Alpha Police Department"), named("beta-so", "  ")])))
            self.assertEqual(facts.agency_names(tmp, RUN), {"alpha-pd": "Alpha Police Department"})  # blank left out
            (out / "agency-factsheets.json").write_text(json.dumps(tcf.doc(run=RUN + "-2", agencies=[
                named("alpha-pd", "Alpha Police Department")])))
            self.assertEqual(facts.agency_names(tmp, RUN), {})  # another run's sheets are not this run's names


class Documents(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        tcb.build(self.project)
        tcd.build(self.project)
        self.sheets = self.project / "run-outputs" / tcd.RUN / "agency-factsheets.json"

    def get(self, path):
        server = serve_export(self.project, tcd.RUN, actor="op", system=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)) as conn:
                conn.request("GET", path)
                r = conn.getresponse()
                return r.status, r.read().decode()
        finally:
            server.shutdown()
            server.server_close()

    def test_each_office_is_headed_by_its_own_name(self):
        self.sheets.write_text(json.dumps(tcf.doc(run=tcd.RUN, agencies=[
            named("alpha-pd", "Alpha Police Department"), named("beta-so", "Beta County Sheriff")])))
        status, page = self.get("/documents")
        self.assertEqual(status, 200)
        self.assertIn("<summary><strong>Alpha Police Department</strong> · 1&nbsp;document", page)
        self.assertIn("<summary><strong>Beta County Sheriff</strong> · 1&nbsp;document", page)
        self.assertNotIn("Alpha pd", visible_text(page))
        self.assertNotIn("Beta so", visible_text(page))
        self.assertEqual(banned_words(page), [])
        status, one = self.get("/documents?agency=beta-so")
        self.assertIn("<strong>Beta County Sheriff</strong>", one)
        self.assertNotIn("Alpha Police Department", one)  # never another office's name

    def test_offices_are_listed_in_the_order_of_their_names(self):
        # AGE-3184 census 12-17 (throwaway copy, GET only): offices came in key order, so "City of Arroyo Grande"
        # (arroyogrande) sat before "Atascadero Police Department" and "City of Grover Beach" after "County Public
        # Works". Contract: offices in name order (case ignored), whatever the key order. Fails if the page keeps the
        # key order or an office drops out.
        for alpha, beta in (("Zeta Police Department", "beta County Sheriff"), ("Alpha Police Department", "Zeta Sheriff")):
            with self.subTest(alpha=alpha):
                self.sheets.write_text(json.dumps(tcf.doc(run=tcd.RUN, agencies=[
                    named("alpha-pd", alpha), named("beta-so", beta)])))
                status, page = self.get("/documents")
                self.assertEqual(status, 200)
                heads = [page.index("<summary><strong>%s</strong>" % name) for name in (alpha, beta)]
                self.assertEqual(heads[0] < heads[1], alpha.casefold() < beta.casefold())
        status, page = self.get("/documents")  # the fixture's download link names no office
        self.assertGreater(page.index("<strong>Not linked to an office</strong>"),
                           page.index("<strong>Zeta Sheriff</strong>"))  # material linked to no office stays last

    def test_without_readable_sheets_the_page_keeps_the_old_words(self):
        timeline = self.project / "run-outputs" / tcd.RUN / "outcomes" / "timeline.json"
        timeline.write_text("{not json")  # no request list either: nothing else names the office
        status, page = self.get("/documents")  # no fact sheets in this run
        self.assertEqual(status, 200)
        self.assertIn("<summary><strong>Alpha pd</strong> · 1&nbsp;document", page)
        self.sheets.write_text("{not json")
        status, page = self.get("/documents")
        self.assertEqual(status, 200)
        self.assertIn("<summary><strong>Alpha pd</strong> · 1&nbsp;document", page)


class RequestListNames(unittest.TestCase):
    """AGE-3184 census 12-16: Documents headed offices that have no fact sheet by their key read as words ("Santa
    maria pd") while the Agencies list, from the same run's request list, named them ("Santa Maria Police").
    Believable bugs: the list name beats a fact-sheet name; an office the list names two ways gets one of them
    (a guess); a blank or tracker-prefixed name is shown; another run's or an unreadable list is used."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        tcb.build(self.project)
        tcd.build(self.project)
        out = self.project / "run-outputs" / tcd.RUN
        self.sheets = out / "agency-factsheets.json"
        self.timeline = out / "outcomes" / "timeline.json"
        self.rename({"R-1": "Alpha Police", "R-2": "Alpha Police", "R-3": "Tracker: Beta County Sheriff",
                     "R-4": "  "})

    def rename(self, names, run=None):
        doc = json.loads(self.timeline.read_text())
        for row in doc["requests"]:
            row["agency"] = names.get(row["request_id"], row["agency"])
        if run:
            doc["run_id"] = run
        self.timeline.write_text(json.dumps(doc))

    get = Documents.get  # the same served-page fetch

    def names(self):
        return facts.agency_names(str(self.project), tcd.RUN)

    def test_an_office_without_a_sheet_takes_its_request_list_name(self):
        beta = "tracker:beta sheriff / coroner"
        self.assertEqual(self.names(), {"alpha-pd": "Alpha Police", beta: "Beta County Sheriff"})  # blank row skipped
        self.sheets.write_text(json.dumps(tcf.doc(run=tcd.RUN, agencies=[named("alpha-pd", "Alpha Police Department")])))
        self.assertEqual(self.names(), {"alpha-pd": "Alpha Police Department", beta: "Beta County Sheriff"})  # sheet wins
        self.rename({"R-2": "Alpha Police (old desk)"})
        self.assertEqual(self.names(), {"alpha-pd": "Alpha Police Department", beta: "Beta County Sheriff"})
        self.sheets.unlink()
        # two names on the list: the first request's, as the agency page heading (AGE-3184 census 12-17)
        self.assertEqual(self.names(), {"alpha-pd": "Alpha Police", beta: "Beta County Sheriff"})
        self.rename({"R-1": "Alpha Police (old desk)", "R-2": "Alpha Police"})  # the other order
        self.assertEqual(self.names(), {"alpha-pd": "Alpha Police (old desk)", beta: "Beta County Sheriff"})

    def test_another_runs_or_an_unreadable_list_gives_no_names(self):
        self.rename({}, run=tcd.RUN + "-2")
        self.assertEqual(self.names(), {})
        self.timeline.write_text("{not json")
        self.assertEqual(self.names(), {})

    def test_a_list_name_with_a_hash_or_a_path_is_never_shown(self):
        # RETURN #2535: a request-list name is free text; one holding a full hash or a file path must not reach a
        # heading (the fact-sheet names are redacted, the old fallback was the key). Contract: such a name is not used
        # at all (old wording, never "[removed]"); two names that would redact alike still count as two names.
        digest = "ab" * 32
        for unsafe in ("Alpha Police " + digest, "Alpha Police /home/user/private/file"):
            self.rename({"R-1": unsafe, "R-2": unsafe})
            self.assertNotIn("alpha-pd", self.names())
            self.assertEqual(self.names()["tracker:beta sheriff / coroner"], "Beta County Sheriff")  # a safe name stays
            page = self.get("/documents")[1]
            self.assertIn("<summary><strong>Alpha pd</strong> · 1&nbsp;document", page)
            for bit in (digest, "/home/user/private", "[removed]"):
                self.assertNotIn(bit, page)
        self.rename({"R-1": "Alpha Police " + digest, "R-2": "Alpha Police " + "cd" * 32})
        self.assertNotIn("alpha-pd", self.names())

    def test_documents_heads_the_office_by_the_name_the_agencies_list_shows(self):
        page = self.get("/documents")[1]
        self.assertIn("<summary><strong>Alpha Police</strong> · 1&nbsp;document", page)
        self.assertNotIn("Alpha pd", visible_text(page))
        self.assertIn("<summary><strong>Beta so</strong> · 1&nbsp;document", page)  # not on the list: old words
        self.assertEqual(banned_words(page), [])
        self.rename({"R-2": "Alpha Police (old desk)"})  # two names: the first request's (AGE-3184 census 12-17)
        page = self.get("/documents")[1]
        self.assertIn("<summary><strong>Alpha Police</strong> · 1&nbsp;document", page)
        self.assertNotIn("old desk", visible_text(page))


class Comparison(Panel):
    on_project = "test_each"  # compares the project with its export

    def put(self, name, data):
        path = self.live / "run-outputs" / RUN / name
        path.unlink(missing_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))

    def live_get(self, path):
        if not hasattr(self, "live_server"):
            self.live_server = console_for(self)(str(self.live), RUN, actor="operator", system=False)
            thread = threading.Thread(target=self.live_server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(lambda: (self.live_server.shutdown(), self.live_server.server_close(), thread.join()))
        code, html = fetch(self.live_server, path)
        self.assertEqual(code, 200, (path, html[:300]))
        return html

    def test_each_agency_reads_by_its_own_name_in_the_list_and_its_heading(self):
        self.put("comparison.json", tcc.doc())
        self.put("agency-factsheets.json", tcf.doc(run=RUN, agencies=[
            named(tcc.MESA, "Mesa Police Department"), named(tcc.HARBOR, "Harbor County Sheriff")]))
        page = self.live_get("/comparison")
        for name in ("Mesa Police Department", "Harbor County Sheriff"):
            self.assertIn('<section class="task-list" aria-label="%s"><h2>%s</h2>' % (name, name), page)
            self.assertIn(">%s</a>: " % name, page)
        self.assertIn('href="/comparison?agency=%s"' % tcc.MESA, page)  # the filter link still carries the key
        self.assertNotIn("Synthetic mesa pd", visible_text(page))
        self.assertEqual(banned_words(page), [])
        one = self.live_get("/comparison?agency=" + tcc.HARBOR)
        self.assertIn("<h2>Harbor County Sheriff</h2>", one)
        self.assertNotIn("<h2>Mesa Police Department</h2>", one)
        self.make_export()  # the exported console names them the same way
        self.up()
        exported = self.get("/comparison")
        self.assertIn("<h2>Mesa Police Department</h2>", exported)
        self.assertEqual(tcc.main_html(exported), tcc.main_html(page))

    def test_without_readable_sheets_the_page_keeps_the_old_words(self):
        self.put("comparison.json", tcc.doc())
        self.assertIn("<h2>Synthetic mesa pd</h2>", self.live_get("/comparison"))
        self.put("agency-factsheets.json", "{not json")
        self.assertIn("<h2>Synthetic mesa pd</h2>", self.live_get("/comparison"))


if __name__ == "__main__":
    unittest.main()
