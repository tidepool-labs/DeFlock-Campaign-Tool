"""Manual-event form acceptance: synthetic project, real loopback HTTP and journal."""
import http.client
import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from campaign_tool.records import console_board as cb
from campaign_tool.records import console_manual_events as cm
from campaign_tool.records.outcomes import timeline as tl
from tests.records.export_console import console_for, serve_export
from tests.records.test_console_copy import banned_words, visible_text

RUN = "run_1"


class Inputs(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.fields = {}
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("type") == "hidden":
            self.fields[attrs["name"]] = attrs["value"]


def setup(project, agency="agency-one", request="REF-1"):
    run = project / "run-outputs" / RUN
    run.mkdir(parents=True)
    register = {"as_of": "2026-11-05", "requests": [
        {"agency": agency, "agency_key": agency, "request_id": request,
         "ledger_request_id": request, "deadline": {}, "status": "open", "issues": []}]}
    (run / "CURRENT-REQUEST-REGISTER.json").write_text(json.dumps(register))
    tl.write_run_timeline(project, RUN)


class ManualEvents(unittest.TestCase):
    on_project = ("test_three", "test_corr", "test_dup", "test_exp", "test_inv", "test_ref", "test_uns")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        setup(self.project)
        self.journal = self.project / "manual-events.jsonl"
        options = {}
        if console_for(self) is serve_export:  # it takes a note only with a folder for notes
            options["manual_events_dir"] = self.project / "notes"
            options["manual_events_dir"].mkdir(mode=0o700)
            self.journal = options["manual_events_dir"] / "manual-events.jsonl"
        self.server = console_for(self)(self.project, RUN, actor="Operator <one>", system=False, **options)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.origin = "http://127.0.0.1:%d" % self.server.server_port

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, method, path, fields=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            body = urllib.parse.urlencode(fields) if fields is not None else None
            headers = {"Origin": self.origin, "Content-Type": "application/x-www-form-urlencoded", **(headers or {})}
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, response.read().decode(), dict(response.getheaders())
        finally:
            connection.close()

    def form(self):
        status, page, _ = self.request("GET", "/manual-event?agency=agency-one&request=REF-1")
        self.assertEqual(status, 200)
        fields = Inputs(page).fields
        return fields | {"type": "portal check", "date": "2026-11-05", "summary": "Portal checked <private>", "corrects": ""}

    def test_three_types_append_actor_and_immediate_timeline_no_rewrite(self):
        previous = b""
        for kind in cm.TYPES:
            fields = self.form() | {"type": kind}
            status, _, headers = self.request("POST", "/manual-event", fields)
            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], "/agency?agency=agency-one")
            raw = self.journal.read_bytes()
            self.assertTrue(raw.startswith(previous))
            previous = raw
        events = tl.read_manual_events(self.journal)
        self.assertEqual([e["type"] for e in events], list(cm.TYPES))
        self.assertTrue(all(e["actor"] == "Operator <one>" for e in events))
        status, page, _ = self.request("GET", "/agency?agency=agency-one")
        self.assertEqual(status, 200)
        self.assertIn("Portal checked &lt;private&gt;", page)
        self.assertIn("by Operator &lt;one&gt;", page)
        self.assertIn("hand note", page)
        notes = [e for e in cb.load(self.project, RUN)["timeline"]["doc"]["requests"][0]["events"] if e["type"] == "hand note"]
        self.assertIsNone(cb._last_contact({"events": notes}, date(2026, 11, 5)))
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.project / "approvals" / "queue.jsonl").exists())
        self.assertFalse((self.project / "processing-v1").exists())

    def test_cancel_and_unknown_target_write_nothing(self):
        register = self.project / "run-outputs" / RUN / "CURRENT-REQUEST-REGISTER.json"
        doc = json.loads(register.read_text())
        other = "agency-two <North> & West"
        doc["requests"].append(doc["requests"][0] | {"agency": other, "agency_key": other})
        register.write_text(json.dumps(doc))

        # Looking up visible context by request alone could label both forms with the first agency. The second
        # agency is in the register but not yet in the timeline the agency page reads, so it has no number there.
        first_label = '<p class="for"><strong>Agency one</strong> · Not sent yet</p>'
        second_label = '<p class="for"><strong>agency-two &lt;North&gt; &amp; West</strong> · One of their requests</p>'
        for agency, expected, opposite in (
            ("agency-one", first_label, second_label), (other, second_label, first_label),
        ):
            with self.subTest(agency=agency):
                status, page, _ = self.request("GET", "/manual-event?" + urllib.parse.urlencode({
                    "agency": agency, "request": "REF-1",
                }))
                self.assertEqual(status, 200)
                self.assertIn("<p>Saved as Operator &lt;one&gt;: the name this console was started with", page)
                self.assertIn(expected, page)
                self.assertNotIn(opposite, page)
                self.assertNotIn(f"<p>Agency {other}</p>", page)
                self.assertIn("ticket", Inputs(page).fields)
                back = "/agency?" + urllib.parse.urlencode({"agency": agency})
                self.assertIn(f'<a href="{back}">Cancel</a>', page)
        self.assertFalse(self.journal.exists())  # Cancel is navigation, not a mutation.
        self.request("GET", "/agency?agency=agency-one")
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.request("GET", "/manual-event?agency=other&request=REF-1")[0], 404)
        self.assertFalse(self.journal.exists())

    def test_form_reads_in_plain_words_with_one_save_button_and_never_a_raw_key(self):
        """AGE-3184: the form says what it is for and who it is about; the agency key, attribution and the field that
        replaces an earlier note are folded. A digest-like register name falls back to the key in words."""
        register = self.project / "run-outputs" / RUN / "CURRENT-REQUEST-REGISTER.json"
        doc = json.loads(register.read_text())
        for name, shown in (("Alpha Police Department", "Alpha Police Department"), ("ab" * 32, "Agency one")):
            doc["requests"][0]["agency"] = name
            register.write_text(json.dumps(doc))
            with self.subTest(name=name):
                status, page, _ = self.request("GET", "/manual-event?agency=agency-one&request=REF-1")
                self.assertEqual(status, 200)
                text = visible_text(page)
                self.assertEqual(text[text.index("Add a call or note " + cm.PURPOSE):].strip(), (
                    "Add a call or note " + cm.PURPOSE + " " + shown + " · Not sent yet What happened "
                    "Phone call Checked the records portal Other note When What was said or found Save note Cancel"))
                self.assertEqual(banned_words(page), [])
                self.assertEqual(page.count('class="task-primary"'), 1)
                self.assertEqual(page.count("<button"), 1)
                for kind in cm.TYPES:  # the saved value stays the journal's type; only the label is in words
                    self.assertIn('<option value="%s">%s</option>' % (kind, cm.KIND_WORDS[kind]), page)
                self.assertIn('<input name="corrects" maxlength="128">', page)
        self.assertFalse(self.journal.exists())

    def test_form_names_the_request_as_the_agency_page_does_never_by_its_code(self):
        """AGE-3184: the form names the request by its number on the agency page and the day it was sent. The code
        stays in the folded details box. If the agency page's history cannot be read, the form still opens."""
        register = self.project / "run-outputs" / RUN / "CURRENT-REQUEST-REGISTER.json"
        doc = json.loads(register.read_text())
        first, second = doc["requests"][0], doc["requests"][0] | {"request_id": "REF-2", "ledger_request_id": "REF-2"}
        sent = [{"idempotency_key": "k2", "kind": "send_request", "request_id": "REF-2", "agency_id": "agency-one",
                 "sent_at": "2026-08-24T17:00:00+00:00", "state": "sent", "message_id": None}]
        # Both register orders: the number follows the agency page, not the position in the link or the register.
        for rows, numbers in (([first, second], {"REF-1": 1, "REF-2": 2}), ([second, first], {"REF-1": 2, "REF-2": 1})):
            register.write_text(json.dumps(doc | {"requests": rows}))
            with patch.object(tl, "read_outbox_receipts", return_value=sent):
                tl.write_run_timeline(self.project, RUN)
            status, agency_page, _ = self.request("GET", "/agency?agency=agency-one")
            self.assertEqual(status, 200)
            for request, sent_words in (("REF-1", "Not sent yet"), ("REF-2", "Sent Aug 24, 2026")):
                with self.subTest(order=[r["request_id"] for r in rows], request=request):
                    status, page, _ = self.request("GET", "/manual-event?agency=agency-one&request=" + request)
                    self.assertEqual(status, 200)
                    number = "Request %d" % numbers[request]
                    self.assertIn('<p class="for"><strong>Agency one</strong> · %s · %s</p>' % (number, sent_words), page)
                    if request == "REF-2":  # a known sent day stays under the title
                        self.assertIn('<section aria-label="%s"><p class="muted">%s.' % (number, sent_words),
                                      agency_page)
                    else:  # the title already says "Not sent yet"; the box does not repeat it
                        self.assertIn('<summary>%s · %s<span>' % (number, sent_words), agency_page)
                        self.assertIn('<section aria-label="%s">\n<dl>' % number, agency_page)
                    self.assertIn("<p>Agency agency-one; request %s.</p>" % request, page)  # the code, folded
                    self.assertEqual(banned_words(page), [])
        (self.project / "run-outputs" / RUN / "outcomes" / "timeline.json").write_text("{not json")
        status, page, _ = self.request("GET", "/manual-event?agency=agency-one&request=REF-2")
        self.assertEqual(status, 200)
        self.assertIn('<p class="for"><strong>Agency one</strong> · One of their requests</p>', page)
        self.assertIn('<button class="task-primary">Save note</button>', page)
        self.assertEqual(banned_words(page), [])
        with patch.object(cb, "load", side_effect=ValueError("campaign_config_invalid")):  # any other source fails
            status, page, _ = self.request("GET", "/manual-event?agency=agency-one&request=REF-2")
        self.assertEqual(status, 200)
        self.assertIn('<p class="for"><strong>Agency one</strong> · One of their requests</p>', page)
        self.assertFalse(self.journal.exists())

    def test_an_only_request_and_an_undated_send_read_as_the_agency_page_titles_them(self):
        """AGE-3184 census of main 68cbf4f6 (12-18, throwaway copy, GET only): the Highway Patrol's note form said
        "California Highway Patrol · Request 1 · Sent date not known", while its agency page titles its only request
        "Request sent" (no number for an only request; dated from the request date on our list). Contract: an office's
        only request is named without a number, and a send with no known day reads as the agency page's title for it
        ("Request sent" when the clock starts at the date on our list, "Sent, date not known" when it starts at a
        recorded receipt), whichever order another office's request is in. Nearest allowed: an unsent request still
        reads "Not sent yet"; two requests keep their numbers (the test above)."""
        register = self.project / "run-outputs" / RUN / "CURRENT-REQUEST-REGISTER.json"
        doc = json.loads(register.read_text())
        own = doc["requests"][0]
        late = {"state": "past_due_reminder", "base_due": "2026-10-20", "extended_due": "2026-11-03",
                "due": "2026-10-20", "recorded_due": None, "determination_at": None, "extension_recorded": False}
        other = own | {"agency": "agency-two", "agency_key": "agency-two", "request_id": "REF-9",
                       "ledger_request_id": "REF-9", "deadline": late | {"basis": "submission_proxy"}}
        for deadline, words in (({}, "Not sent yet"), (late | {"basis": "submission_proxy"}, "Request sent"),
                                (late | {"basis": "recorded_receipt"}, "Sent, date not known")):
            for rows in (([own | {"deadline": deadline}, other]), ([other, own | {"deadline": deadline}])):
                with self.subTest(words=words, first=rows[0]["agency_key"]):
                    register.write_text(json.dumps(doc | {"requests": rows}))
                    tl.write_run_timeline(self.project, RUN)
                    status, agency_page, _ = self.request("GET", "/agency?agency=agency-one")
                    self.assertEqual(status, 200)
                    self.assertIn("<summary>%s<span>" % words, agency_page)  # the agency page's own title
                    status, page, _ = self.request("GET", "/manual-event?agency=agency-one&request=REF-1")
                    self.assertEqual(status, 200)
                    self.assertIn('<p class="for"><strong>Agency one</strong> · %s</p>' % words, page)
                    self.assertNotIn("Request 1", visible_text(page))
                    self.assertNotIn("Sent date not known", page)
                    self.assertIn("<p>Agency agency-one; request REF-1.</p>", page)  # the code stays folded
                    self.assertEqual(banned_words(page), [])
        self.assertFalse(self.journal.exists())

    def test_an_office_named_two_ways_reads_as_its_agency_page_heading(self):
        """AGE-3184 census of main 68cbf4f6 (12-18, throwaway copy, GET only): the list names Grover Beach's first
        request "City of Grover Beach / Grover Beach Police Department" and its second "Grover Beach". The agency page
        is headed with the first name; the note form for the second request said "Grover Beach". Contract: both
        forms use the agency page heading, in either register order. Nearest allowed: another office keeps its own
        name, and a request this office does not have still gets no form."""
        register = self.project / "run-outputs" / RUN / "CURRENT-REQUEST-REGISTER.json"
        doc = json.loads(register.read_text())
        long = doc["requests"][0] | {"agency": "City of One / One Police Department"}
        short = doc["requests"][0] | {"agency": "One", "request_id": "REF-2", "ledger_request_id": "REF-2"}
        other = doc["requests"][0] | {"agency": "Office two", "agency_key": "agency-two", "request_id": "REF-9",
                                      "ledger_request_id": "REF-9"}
        for rows in ([long, short, other], [other, short, long]):
            register.write_text(json.dumps(doc | {"requests": rows}))
            tl.write_run_timeline(self.project, RUN)
            heading = rows[0 if rows[0] is not other else 1]["agency"]
            status, agency_page, _ = self.request("GET", "/agency?agency=agency-one")
            self.assertEqual(status, 200)
            self.assertIn("<h1>%s</h1>" % heading, agency_page)
            for request in ("REF-1", "REF-2"):
                with self.subTest(first=heading, request=request):
                    status, page, _ = self.request("GET", "/manual-event?agency=agency-one&request=" + request)
                    self.assertEqual(status, 200)
                    self.assertIn('<p class="for"><strong>%s</strong> · Request ' % heading, page)
            status, page, _ = self.request("GET", "/manual-event?agency=agency-two&request=REF-9")
            self.assertEqual(status, 200)
            self.assertIn('<p class="for"><strong>Office two</strong> · Not sent yet</p>', page)
            self.assertEqual(self.request("GET", "/manual-event?agency=agency-two&request=REF-2")[0], 404)
        self.assertFalse(self.journal.exists())

    def test_duplicate_retry_is_idempotent_and_changed_retry_conflicts(self):
        fields = self.form()
        self.assertEqual(self.request("POST", "/manual-event", fields)[0], 303)
        original = self.journal.read_bytes()
        self.assertEqual(self.request("POST", "/manual-event", fields)[0], 303)
        self.assertEqual(self.journal.read_bytes(), original)
        self.assertEqual(self.request("POST", "/manual-event", fields | {"summary": "changed"})[0], 409)
        self.assertEqual(self.journal.read_bytes(), original)

    def test_corrections_append_and_preserve_original(self):
        first = self.form()
        self.assertEqual(self.request("POST", "/manual-event", first)[0], 303)
        original = self.journal.read_bytes()
        correction = self.form() | {"corrects": first["id"], "summary": "Corrected note"}
        self.assertEqual(self.request("POST", "/manual-event", correction)[0], 303)
        self.assertTrue(self.journal.read_bytes().startswith(original))
        page = cb.render_agency(cb.load(self.project, RUN), "agency-one")
        self.assertIn("Portal checked &lt;private&gt; (replaced by a correction)", page)  # the original stays, marked
        self.assertIn("Corrected note", page)
        self.assertEqual(self.request("POST", "/manual-event", self.form() | {"corrects": "absent"})[0], 409)

    def test_expired_stale_and_tampered_forms_refuse_without_append(self):
        fields = self.form()
        with patch.object(cm.time, "time", return_value=cm.time.time() + cm.TTL + 2):
            self.assertEqual(self.request("POST", "/manual-event", fields)[0], 410)
        self.assertEqual(self.request("POST", "/manual-event", fields | {"ticket": fields["ticket"] + "x"})[0], 403)
        self.assertEqual(self.request("POST", "/manual-event", fields | {"ticket": fields["ticket"] + "é"})[0], 403)
        payload = fields["ticket"].rpartition(".")[0]
        forged = payload + "." + cm._sign(payload, fields["csrf_token"])
        self.assertEqual(self.request("POST", "/manual-event", fields | {"ticket": forged})[0], 403)
        register = self.project / "run-outputs" / RUN / "CURRENT-REQUEST-REGISTER.json"
        register.write_text(register.read_text() + "\n")
        self.assertEqual(self.request("POST", "/manual-event", fields)[0], 409)
        self.assertFalse(self.journal.exists())

    def test_invalid_fields_and_existing_http_guards(self):
        fields = self.form()
        cases = [({"csrf_token": "wrong"}, 403), ({"actor": "spoof"}, 400),
                 ({"date": "2026-02-30"}, 400), ({"date": "2026-11-05extra"}, 400),
                 ({"type": "sent"}, 400), ({"summary": " "}, 400),
                 ({"summary": "x" * 2001}, 400), ({"summary": "line\nbreak"}, 400)]
        for changes, expected in cases:
            with self.subTest(changes=changes):
                self.assertEqual(self.request("POST", "/manual-event", fields | changes)[0], expected)
        for headers in ({"Origin": "http://evil.test"}, {"Host": "evil.test"}):
            self.assertEqual(self.request("POST", "/manual-event", fields, headers)[0], 403)
        self.assertEqual(self.request("DELETE", "/manual-event")[0], 405)
        self.assertFalse(self.journal.exists())

    def test_unsafe_or_corrupt_journal_refuses_and_preserves_bytes(self):
        fields = self.form()
        for raw in (b'{"partial":', b'{}\n'):
            self.journal.write_bytes(raw)
            os.chmod(self.journal, 0o600)
            self.assertEqual(self.request("POST", "/manual-event", fields)[0], 503)
            self.assertEqual(self.journal.read_bytes(), raw)
        self.journal.unlink()
        target = self.project / "untouched"
        target.write_bytes(b"unchanged")
        self.journal.symlink_to(target)
        self.assertEqual(self.request("POST", "/manual-event", fields)[0], 503)
        self.assertEqual(target.read_bytes(), b"unchanged")

    def test_refresh_failure_retry_never_duplicates_durable_event(self):
        fields = self.form()
        with patch.object(tl, "write_run_timeline", side_effect=OSError("unavailable")):
            self.assertEqual(self.request("POST", "/manual-event", fields)[0], 503)
        self.assertEqual(len(tl.read_manual_events(self.journal)), 1)
        self.assertEqual(self.request("POST", "/manual-event", fields)[0], 303)
        self.assertEqual(len(tl.read_manual_events(self.journal)), 1)


if __name__ == "__main__":
    unittest.main()
