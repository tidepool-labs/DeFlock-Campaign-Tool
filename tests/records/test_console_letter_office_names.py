"""AGE-3184: a letter's office reads by the name the Agencies list gives it, on every page that lists letters.

Census of main 12-16 20:30 (throwaway copy, GET only): Drafts, Home's "On hold" list and a letter's page named a
letter's office by the mail history's short name ("County Sheriff", "Grover Beach", "Cal Poly", "SLO City Police") while
the Agencies list named the same office "San Luis Obispo County Sheriff-Coroner", "City of Grover Beach / Grover Beach
Police Department", ... (9 offices). "County Sheriff" sat right under "Kern County Sheriff" on Home.

Believable bugs: the mail history's own name changed (the draft checks read it); the office key changed, so a draft
moves to another office or its filter breaks; an unreadable name file makes Drafts or Home unavailable; an office
the list does not name loses its name; "Unconfirmed office" replaced by a guess.
"""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import approval_queue as aq, console_oversight, console_page_asks, console_page_facts as facts
from campaign_tool.records import console_page_approve, console_page_drafts as drafts, console_snapshot
from tests.records import test_console_facts as tcf
from tests.records.export_console import serve_export
from tests.records.test_admin_panel import RUN as RUN_LIVE, ServerCase
from tests.records.test_console_asks_list import office
from tests.records.test_console_copy import banned_words
from tests.records.test_console_drafts import Handler, Source, synthetic, table

LIST = {"slo-sheriff": "San Luis Obispo County Sheriff-Coroner"}
RUN = "run_20261217T040450Z_c6d44e91"
OTHER_RUN = "run_20261216T040450Z_c6d44e90"


def history(row, custodian=None):
    agencies = {"slo-sheriff": office("County Sheriff"), "kern-so": office("Kern County Sheriff")}
    return {"healthy": True, "synced": datetime.now(timezone.utc).isoformat(), "agencies": agencies,
            "custodians": custodian or {}, "reviews": {}}


def letters():
    rows = []
    for n, agency in enumerate(("slo-sheriff", "kern-so")):
        rows.append(dict(synthetic()[0], id="%064x" % (n + 1), kind="reply-extension", status="approved",
                         agency_id=agency, evidence={"envelope": {"to": "x@example.test"}}, edit_pending=False))
    return rows


def source_for(rows):
    source = Source(rows)
    data = history(rows[0])
    source.ask_history = lambda: data
    source.send_results = lambda: []
    source.mail_drafts = lambda: []
    return source


class Helper(unittest.TestCase):
    def test_only_the_name_changes_and_only_where_the_list_names_the_office(self):
        offices = {"a": ("slo-sheriff", "County Sheriff"), "b": ("kern-so", "Kern County Sheriff"),
                   "c": ("", "Unconfirmed office"), "d": ("unmatched", None)}
        self.assertEqual(facts.letter_offices(offices, LIST), {
            "a": ("slo-sheriff", "San Luis Obispo County Sheriff-Coroner"), "b": ("kern-so", "Kern County Sheriff"),
            "c": ("", "Unconfirmed office"), "d": ("unmatched", None)})
        self.assertEqual(facts.letter_offices(offices, {}), offices)
        self.assertEqual(facts.letter_offices(offices, None), offices)

    def test_no_run_or_an_unreadable_name_file_gives_no_names(self):
        self.assertEqual(facts.list_names("unused", None), {})
        with mock.patch.object(facts, "agency_names", side_effect=ValueError("bad")):
            self.assertEqual(facts.list_names("unused", RUN), {})

    def test_drafts_read_the_run_fact_sheet_unmocked(self):
        # The real reader end to end: the run's fact-sheet file names the office; another run's file does not.
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run-outputs" / RUN
            out.mkdir(parents=True)
            sheet = tcf.sheet("slo-sheriff")
            sheet["agency"] = LIST["slo-sheriff"]
            (out / "agency-factsheets.json").write_text(json.dumps(tcf.doc(run=RUN, agencies=[sheet])))
            for run_id, shown in ((RUN, LIST["slo-sheriff"]), (OTHER_RUN, "County Sheriff")):
                with self.subTest(run=run_id):
                    handler = Handler("/drafts", source_for(letters()))
                    handler.options.update(project=tmp, run_id=run_id)
                    drafts.serve(handler)
                    self.assertEqual(handler.sent[0], 200)
                    self.assertEqual({r[2] for r in table(handler.sent[1])}, {shown, "Kern County Sheriff"})


class Pages(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(facts, "agency_names", return_value=dict(LIST))
        self.names = patcher.start()
        self.addCleanup(patcher.stop)

    def drafts_page(self, rows, run_id):
        handler = Handler("/drafts", source_for(rows))
        handler.options["run_id"] = run_id
        drafts.serve(handler)
        return handler.sent

    def test_drafts_name_the_office_as_the_agencies_list_does(self):
        rows = letters()
        status, page = self.drafts_page(rows, RUN)
        self.assertEqual(status, 200)
        named = {r[6]: r[2] for r in table(page)}
        self.assertEqual(named["/review?id=" + rows[0]["id"]], "San Luis Obispo County Sheriff-Coroner")
        self.assertEqual(named["/review?id=" + rows[1]["id"]], "Kern County Sheriff")  # not on the list: unchanged
        self.assertNotIn(">County Sheriff<", page)
        self.assertEqual(banned_words(page), [])
        self.names.assert_called_with("unused", RUN)
        # no run (an older page or test): the old name, as before
        self.assertIn(">County Sheriff<", self.drafts_page(rows, None)[1])

    def test_keys_and_the_mail_history_are_not_changed(self):
        rows = letters()
        source = source_for(rows)
        before = source.ask_history()["agencies"]["slo-sheriff"]["name"]
        plain = console_oversight._load_queue("unused", source)
        named = console_oversight._load_queue("unused", source, RUN)
        self.assertEqual({k: v[0] for k, v in named["mail_offices"].items()},
                         {k: v[0] for k, v in plain["mail_offices"].items()})
        self.assertEqual(named["mail_offices"][rows[0]["id"]][1], "San Luis Obispo County Sheriff-Coroner")
        self.assertEqual(plain["mail_offices"][rows[0]["id"]][1], "County Sheriff")
        for key in ("rows", "ready_mail", "held_mail"):
            self.assertEqual(named[key], plain[key], key)
        self.assertEqual(source.ask_history()["agencies"]["slo-sheriff"]["name"], before)
        self.assertEqual(rows[0]["agency_id"], "slo-sheriff")
        # the filter still uses the key
        handler = Handler("/drafts?agency=slo-sheriff", source)
        handler.options["run_id"] = RUN
        drafts.serve(handler)
        self.assertEqual([r[2] for r in table(handler.sent[1])], ["San Luis Obispo County Sheriff-Coroner"])

    def test_an_unreadable_name_file_keeps_the_page_and_the_old_name(self):
        self.names.side_effect = OSError("unreadable")
        status, page = self.drafts_page(letters(), RUN)
        self.assertEqual(status, 200)
        self.assertIn(">County Sheriff<", page)

    def test_unconfirmed_office_stays_unconfirmed(self):
        rows = letters()[:1]
        envelope = rows[0]["evidence"]["envelope"]
        source = source_for(rows)
        data = source.ask_history()
        data["custodians"] = {rows[0]["id"]: {"agency": "slo-sheriff", "envelope": "0" * 64}}  # not this envelope
        self.assertTrue(envelope)
        handler = Handler("/drafts", source)
        handler.options["run_id"] = RUN
        drafts.serve(handler)
        self.assertEqual(table(handler.sent[1])[0][2], "Unconfirmed office")

    def test_approve_page_receipt_names_the_office_as_the_list_does(self):
        rows = letters()[:1]
        source = source_for(rows)
        source.mail_drafts = lambda: [dict(queue_id=rows[0]["id"], revision=rows[0]["revision"], state="placed")]
        handler = Handler("/approve?done=" + rows[0]["id"], source)
        handler.options["run_id"] = RUN
        with mock.patch.object(console_page_approve.console_board, "load",
                               return_value={"timeline": {}, "received": {}}):
            console_page_approve.serve(handler)
        self.assertIn("In your Drafts. Send it when ready. (San Luis Obispo County Sheriff-Coroner, at the last check.)",
                      handler.sent[1])

    def test_past_requests_list_and_office_page_use_the_list_name(self):
        data = history(None)

        class AskHandler:
            def __init__(self, path):
                self.path, self.sent = path, None
                self.options = {"source": type("S", (), {"ask_history": staticmethod(lambda: data)}),
                                "project": "unused", "run_id": RUN}

            def _send(self, code, body):
                self.sent = (code, body)

            def _fail(self, code):
                self.sent = (code, "")

        listed = AskHandler("/asks")
        console_page_asks.serve(listed)
        body = listed.sent[1]
        self.assertIn("<strong>San Luis Obispo County Sheriff-Coroner</strong>", body)
        self.assertIn("<strong>Kern County Sheriff</strong>", body)
        self.assertNotIn("<strong>County Sheriff</strong>", body)
        # listed by the name shown: Kern before San Luis Obispo
        self.assertLess(body.index("Kern County Sheriff"), body.index("San Luis Obispo County Sheriff-Coroner"))
        one = AskHandler("/asks?agency=slo-sheriff")
        console_page_asks.serve(one)
        self.assertIn("<h2>San Luis Obispo County Sheriff-Coroner</h2>", one.sent[1])
        self.assertEqual(data["agencies"]["slo-sheriff"]["name"], "County Sheriff")
        self.assertEqual(banned_words(one.sent[1]), [])

    def test_a_letters_history_heading_uses_the_name_it_is_given(self):
        row = dict(letters()[0], status="pending")
        data = history(row)
        for name, heading in ((None, "County Sheriff"), ("San Luis Obispo County Sheriff-Coroner",) * 2):
            with self.subTest(name=name):
                pair = console_page_asks.beside(row, data, name=name)
                self.assertIn("<h2>%s</h2>" % heading, pair)


class LetterPage(ServerCase):
    """The served letter page: its heading and the office history beside the letter."""

    def test_heading_and_history_name_the_office_as_the_list_does(self):
        row = aq.add_draft(self.project, item_id="%064x" % 91, kind="reply-extension", agency_id="alpha-pd",
                           request_id="req-1", body="Please extend.\n", evidence={}, source_run_id=RUN_LIVE)
        data = {"healthy": True, "synced": datetime.now(timezone.utc).isoformat(), "custodians": {}, "reviews": {},
                "agencies": {"alpha-pd": office("Alpha")}}
        for names, shown in (({}, "Alpha"), ({"alpha-pd": "Alpha Police Department"}, "Alpha Police Department")):
            with self.subTest(shown=shown), \
                    mock.patch.object(console_snapshot.SnapshotSource, "ask_history", return_value=data), \
                    mock.patch.object(facts, "agency_names", return_value=names) as called:
                status, _, page = self.http.send("GET", "/review?id=" + row["id"])
                self.assertEqual(status, 200)
                self.assertIn("<h1>Reply to an extension for %s</h1>" % shown, page)
                self.assertIn("<h2>%s</h2>" % shown, page)
                called.assert_called_with(self.server.pinner.good.path, RUN_LIVE)
                self.assertEqual(data["agencies"]["alpha-pd"]["name"], "Alpha")


class BothNames(unittest.TestCase):
    """RETURN #2555: the run's request list and its fact sheet both name the same office, differently. The Agencies
    list shows the request list's name, so every letter page must show that one too (served pages, no name mocks)."""

    def setUp(self):
        from tests.records import test_console_board as tcb
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project, self.run_id = Path(tmp.name), tcb.RUN
        tcb.build(self.project)
        out = self.project / "run-outputs" / self.run_id
        self.timeline = out / "outcomes" / "timeline.json"
        self.rename({"R-1": "Alpha Police", "R-2": "Alpha Police"})
        sheets = [dict(tcf.sheet(key), agency=name) for key, name in (
            ("alpha-pd", "Alpha Police Department"), ("gamma-pd", "Gamma Police Department"))]
        (out / "agency-factsheets.json").write_text(json.dumps(tcf.doc(run=self.run_id, agencies=sheets)))
        self.row = aq.add_draft(self.project, item_id="%064x" % 92, kind="reply-extension", agency_id="alpha-pd",
                                request_id="R-1", body="Please extend.\n", evidence={}, source_run_id=self.run_id)
        self.history = {"healthy": True, "synced": datetime.now(timezone.utc).isoformat(), "custodians": {},
                        "reviews": {}, "agencies": {"alpha-pd": office("Alpha")}}

    def rename(self, names):
        doc = json.loads(self.timeline.read_text())
        for row in doc["requests"]:
            row["agency"] = names.get(row["request_id"], row["agency"])
        self.timeline.write_text(json.dumps(doc))

    def get(self, path):
        import http.client
        import threading
        from contextlib import closing
        server = serve_export(self.project, self.run_id, actor="op", system=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(console_snapshot.SnapshotSource, "ask_history", return_value=self.history), \
                    closing(http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)) as conn:
                conn.request("GET", path)
                response = conn.getresponse()
                return response.status, response.read().decode()
        finally:
            server.shutdown()
            server.server_close()

    def pages(self):
        out = {}
        for path in ("/board", "/drafts", "/review?id=" + self.row["id"]):
            status, out[path] = self.get(path)
            self.assertEqual(status, 200, path)
        return out

    def test_letters_use_the_name_the_agencies_list_shows_not_the_fact_sheet(self):
        from tests.records.test_console_copy import visible_text
        pages = self.pages()
        self.assertIn("<summary>Alpha Police · request 1<", pages["/board"])
        self.assertEqual([r[2] for r in table(pages["/drafts"])], ["Alpha Police"])
        letter = pages["/review?id=" + self.row["id"]]
        self.assertIn("<h1>Reply to an extension for Alpha Police</h1>", letter)
        self.assertIn("<h2>Alpha Police</h2>", letter)
        for path, page in pages.items():
            self.assertNotIn("Alpha Police Department", visible_text(page), path)
        # Documents and the other fact-sheet pages keep their own contract (the sheet's name), unchanged here
        self.assertEqual(facts.agency_names(str(self.project), self.run_id)["alpha-pd"], "Alpha Police Department")
        # an office the request list does not name keeps its fact sheet's name
        self.assertEqual(facts.list_names(str(self.project), self.run_id),
                         {"alpha-pd": "Alpha Police", "gamma-pd": "Gamma Police Department",
                          "tracker:beta sheriff / coroner": "BETA SHERIFF / CORONER"})

    def test_an_office_the_list_names_two_ways_goes_by_its_first_requests_name_everywhere(self):
        # AGE-3184 census 12-17: the request list named one office two ways (request 1 "City of Grover Beach / Grover
        # Beach Police Department", request 2 "Grover Beach"). The Agencies list said "Open City of ..." and "Open
        # Grover Beach" for the same office; What happened, Drafts and the letter said the short name, Home the long
        # one. Contract: every page names it as its agency page heading does, by its first request on the list, in
        # both orders; never the fact sheet's name. Was: Drafts and the letter kept the mail name "Alpha".
        from tests.records.test_console_copy import visible_text
        for first, second in (("Alpha Police", "Town of Alpha"), ("Town of Alpha", "Alpha Police")):
            with self.subTest(first=first):
                self.rename({"R-1": first, "R-2": second})
                self.assertEqual(facts.list_names(str(self.project), self.run_id)["alpha-pd"], first)
                pages = self.pages() | {path: self.get(path)[1] for path in (
                    "/", "/timeline", "/next-steps", "/oversight", "/agency?agency=alpha-pd")}
                self.assertIn("<summary>%s · request 1<" % first, pages["/board"])
                self.assertIn("<summary>%s · request 2<" % first, pages["/board"])
                self.assertEqual([r[2] for r in table(pages["/drafts"])], [first])
                self.assertIn("<h1>Reply to an extension for %s</h1>" % first, pages["/review?id=" + self.row["id"]])
                self.assertIn("<h1>%s</h1>" % first, pages["/agency?agency=alpha-pd"])
                self.assertIn(first, visible_text(pages["/timeline"]))
                for path, page in pages.items():
                    self.assertNotIn(second, visible_text(page), path)
                    self.assertNotIn("Alpha Police Department", visible_text(page), path)


if __name__ == "__main__":
    unittest.main()
