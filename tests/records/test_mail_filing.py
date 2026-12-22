"""Protect the private Sent → request → current reply path with inert synthetic mail."""
import copy
import hashlib
import json
import time
import unittest
from unittest import mock

from campaign_tool.records import approval_queue as aq
from campaign_tool.records import console_board as board, console_page_timeline as page
from campaign_tool.records.outcomes import changes, mail_views, register, timeline
from campaign_tool.records.ledger import store
from campaign_tool.records.outcomes import mail_filing, mail_routing, mail_signals, unmatched
from campaign_tool.records.outcomes import received_items as ri
from tests.records import test_mail_drafts as drafted


def message(n, folder="INBOX", sender="clerk@agency.example", subject="Copy", **extra):
    mid = f"<message{n}@agency.example>"
    sha = hashlib.sha256(mid.encode()).hexdigest()
    head = {"From": sender, "To": "desk@agency.example", "Message-ID": mid, "Subject": subject, **extra}
    raw = dict(schema="verified-eml-headers-v1", fields=list(head.items()), source_original_sha256=sha,
               parser_defects=[])
    return dict(account="acct", folder=folder, uidvalidity=7, uid=n, eml_sha256=sha,
                message_id=mid, headers=json.dumps(raw))


class Filing(drafted.Base):
    def setUp(self):
        super().setUp()
        self.build_ledger(link=False)
        self.draft_row = self.draft()
        self.messages = [message(2, "Sent"), message(3, **{"In-Reply-To": "<message2@agency.example>"}),
                         message(4, "Drafts"), message(5, sender="updates@unrelated.example")]
        self.history = self.project / "mail-history"
        (self.history / "receipts").mkdir(parents=True)
        self.sync = dict(time_utc="2026-11-07T00:00:00Z", success=True, failures=[], in_progress=False, messages=4,
                         folders=[dict(folder=f, uidvalidity=7, messages=c)
                                  for f, c in (("INBOX", 2), ("Sent", 1), ("Drafts", 1))], message_receipts=[])
        self.insert()

    def insert(self):
        with store.ledger(self.ledger) as con:
            for m in self.messages:
                n, sha = m["uid"], m["eml_sha256"]
                con.execute("INSERT INTO originals(sha256,bytes,mime_detected,first_seen_at,role,scope,"
                            "preservation_status,provenance_json) VALUES(?,20,'message/rfc822','2026-11-06T00:00:00Z',"
                            "'agency_original','in_scope','verified','{}')", (sha,))
                con.execute("INSERT INTO occurrences VALUES(?,?,'mail','m',NULL,'2026-11-06T12:00:14Z','mail','{}')",
                            (str(n), sha))
                con.execute("INSERT INTO mail_messages VALUES(?,'acct',?,7,?,?,?,?,NULL,'x')",
                            (str(n), m["folder"], n, m["message_id"], sha, m["headers"]))
                self.sync["message_receipts"].append(dict(folder=m["folder"], uidvalidity=7, uid=n, sha256=sha))
            con.commit()
        (self.history / "SYNC-STATUS.json").write_text(json.dumps(self.sync))

    def receipts(self, placed_id):
        for m in self.messages:
            copy_headers = dict(json.loads(m["headers"])["fields"])
            if m["folder"] == "Drafts":
                copy_headers["Message-ID"] = placed_id
            receipt = dict(self.sync["message_receipts"][m["uid"] - 2], headers=copy_headers,
                           original_eml={"sha256": m["eml_sha256"]},
                           internaldate="06-Nov-2026 12:00:0%d +0000" % m["uid"])
            (self.history / "receipts" / f'{m["uid"]}.json').write_text(json.dumps(receipt))

    def project_run(self):
        with store.ledger(self.ledger, readonly=True) as db:
            return ri.collect(db, self.ledger.parent, None, run_id="sample", mail_project=self.project)

    def test_only_placed_approved_sent_creates_a_case_and_headers_do_not_authorize(self):
        self.receipts("<other@campaign.example>")
        self.assertEqual(self.project_run()["mail_filing"]["requests"], [])
        self.assertEqual(self.place()["placed"], 1)
        self.assertEqual(self.project_run()["mail_filing"]["requests"], [])
        self.receipts(self.parsed()["Message-ID"].strip())
        report = self.project_run()
        self.assertEqual(self.project_run(), report)
        row, = report["mail_filing"]["requests"]
        self.assertEqual((row["agency_id"], row["request_id"], row["submitted_at"]),
                         ("agency-1", "req-1", "2026-11-06"))
        source, = row["sources"]
        self.assertEqual((source["draft_id"], source["revision"]), (self.draft_row["id"], self.draft_row["revision"]))
        self.assertEqual(len(report["mail_filing"]["inbound"]), 2)
        matches = [item for item in report["items"] if "filing" in item]
        self.assertCountEqual([i["filing"]["basis"] for i in matches], ["thread", "placed_sent"])
        self.assertIsNone(next(i for i in matches if i["filing"]["basis"] == "thread")["request_id"])
        self.assertEqual(len(self.fake.messages), 1)
        self.assertEqual(len(aq.load_queue(self.project)), 1)
        with store.ledger(self.ledger, readonly=True) as con:
            for table in ("requests", "joins"):
                self.assertEqual(con.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)
        aq.edit(self.project, self.draft_row["id"], "operator", "now pending")
        self.assertEqual(self.project_run()["mail_filing"]["requests"], [])

    def test_bad_coverage_never_silently_zero_or_partial(self):
        self.sync["messages"] += 1
        (self.history / "SYNC-STATUS.json").write_text(json.dumps(self.sync))
        report = self.project_run()
        self.assertIn("mail_filing_unavailable", report["diagnostics"])
        self.assertEqual(report["mail_filing"], {"error": "filing_unavailable"})
        self.assertFalse(any("filing" in i for i in report["items"]))

    def write_sync(self, **change):
        (self.history / "SYNC-STATUS.json").write_text(json.dumps({**self.sync, **change}))

    def clock(self, **fake):
        """Only the wait for the sync goes by this clock: subprocess polls a slow ssh-keygen with the same time.sleep."""
        return mock.patch.object(mail_filing, "time", mock.Mock(wraps=time, **fake))

    def test_run_during_a_mailbox_sync_waits_for_the_finished_inventory(self):
        from campaign_tool.records import mail_coverage
        self.receipts("<other@campaign.example>")
        settled = self.project_run()
        self.assertEqual(len(settled["mail_filing"]["inbound"]), 2)
        for read, expected in ((self.project_run, settled),
                               (lambda: mail_coverage.model(self.project), mail_coverage.model(self.project))):
            self.write_sync(in_progress=True, success=False)
            waits = []

            def tick(seconds):
                waits.append(seconds)
                if len(waits) == 3:
                    self.write_sync()

            with self.clock(sleep=tick):
                self.assertEqual(read(), expected)
            self.assertEqual(len(waits), 3)

    def test_sync_that_ends_right_after_the_failed_read_is_read_again(self):
        self.receipts("<other@campaign.example>")
        settled = self.project_run()
        self.write_sync(in_progress=True, success=False)
        real = mail_filing.snapshot

        def snapshot(project):
            try:
                return real(project)
            finally:
                self.write_sync()

        with mock.patch.object(mail_filing, "snapshot", snapshot), self.clock(sleep=mock.Mock()):
            self.assertEqual(self.project_run(), settled)

    def test_stuck_or_failed_sync_still_reports_unavailable(self):
        self.receipts("<other@campaign.example>")
        for change, waited in ((dict(in_progress=True, success=False), True), (dict(success=False), False),
                               (dict(failures=["incomplete"]), False)):
            self.write_sync(**change)
            clock = [0.0]

            def tick(seconds):
                clock[0] += seconds

            with self.clock(sleep=tick, monotonic=lambda: clock[0]):
                report = self.project_run()
            self.assertEqual(report["mail_filing"], {"error": "filing_unavailable"})
            self.assertFalse(any("filing" in i for i in report["items"]))
            self.assertEqual(clock[0], mail_filing.SYNC_WAIT if waited else 0)

    def test_latest_hold_beats_typed_and_earlier_link_in_both_orders(self):
        self.receipts("<other@campaign.example>")
        incoming = [self.messages[n]["eml_sha256"] for n in (1, 3)]
        with store.ledger(self.ledger) as con:
            for key in ("old", "current"):
                con.execute("INSERT INTO agencies VALUES(?,?,NULL,NULL)", (key, key))
                con.execute("INSERT INTO requests(id,agency_id,status) VALUES(?,?,'open')", (key, key))
            for n, sha in enumerate(incoming):
                con.execute("INSERT INTO joins VALUES(?,?,'old','old','fixture','{}','typed',NULL)", (str(n), sha))
            con.commit()
        for sha in incoming:
            unmatched.append_link(self.project, sha, "current", "current", "review")

        def change(sha, target):
            current = unmatched.current_link_rows(self.project)[0][sha]
            unmatched.append_link(self.project, sha, "current", target, "review", supersedes=current["line_sha256"])

        for held, filed in (incoming, incoming[::-1]):
            # An operator replaces the link after an earlier caller read the ties but before this projection.
            stale, _ = unmatched.read_links(self.project)
            change(held, "unmatched")
            with store.ledger(self.ledger, readonly=True) as db:
                report = ri.collect(db, self.ledger.parent, None, run_id="test", mail_project=self.project, links=stale)
            data = {i["original_sha256"]: i for i in report["items"]}
            self.assertIsNone(data[held]["request_id"])
            self.assertIsNone(data[held]["agency_id"])
            self.assertIs(data[held]["message_link_held"], True)
            self.assertNotIn("message_link_held", data[filed])
            self.assertNotIn("filing", data[held])
            self.assertEqual(data[filed]["filing"]["request_id"], "current")
            entries = {i["item_id"]: i for i in report["mail_filing"]["inbound"]}
            self.assertEqual(entries[ri.item_id(held)]["basis"], "held")
            self.assertIsNone(entries[ri.item_id(held)]["request_id"])
            self.assertEqual(entries[ri.item_id(filed)]["request_id"], "current")
            change(held, "not_a_response")
            other = self.project_run()
            self.assertNotIn(ri.item_id(held), {i["item_id"] for i in other["mail_filing"]["inbound"]})
            self.assertIsNone(next(i["request_id"] for i in other["items"] if i["original_sha256"] == held))
            change(held, "current")
        self.assertEqual({i["request_id"] for i in self.project_run()["mail_filing"]["inbound"]}, {"current"})



    def publish_run(self, run):
        target = self.project / "run-outputs" / run
        target.mkdir(parents=True, exist_ok=True)
        report = ri.write_run_received_items(self.project, run)
        register.write_for_run(self.project, run, as_of="2026-11-07")
        result = timeline.write_run_timeline(self.project, run)
        current = json.loads((target / "CURRENT-REQUEST-REGISTER.json").read_bytes())
        return report, result, current

    def test_sent_before_first_drafts_poll_keeps_the_verified_placement(self):
        """An app can replace Message-ID and remove the draft between mailbox checks."""
        from unittest import mock
        from campaign_tool.records import console_export, console_snapshot, draft_import, mail_drafts
        from tests.records.test_draft_import import document
        doc = document()
        doc["envelope"].update(to="desk@agency.example", subject="Copy")
        with mock.patch.object(aq, "_now", return_value="2026-11-05T11:45:00Z"):
            ident = aq.add_draft(self.project, **draft_import.validate(doc))["id"]
            approved = self.approve(ident)
        self.config["from_addr"] = "clerk@agency.example"
        self.assertEqual(self.place(only_id=ident)["placed"], 1)
        self.receipts("<unrelated@campaign.example>")
        after, result, current = self.publish_run("fast")
        self.assertEqual(len(current["requests"]), 1)
        case, = after["mail_filing"]["requests"]
        original, = case["sources"]
        self.assertEqual((case["request_id"], case["submitted_at"], original["draft_id"], original["revision"]),
                         ("req-1", "2026-11-06", ident, approved["revision"]))
        self.assertEqual([e["type"] for e in result["requests"][0]["events"]].count("sent"), 1)
        self.assertEqual(self.publish_run("fast"), (after, result, current))
        live = console_snapshot.LiveSource(self.project).mail_drafts()
        self.assertEqual(live, console_export._model_mail_drafts(self.project, None)["rows"])
        self.assertEqual(live[0]["sent_from_mail"]["uid"], 2)
        placement, = mail_drafts.placements(self.project)
        self.assertNotIn("sent_from_mail", placement)
        with mock.patch.object(aq, "load_queue", side_effect=aq.ApprovalQueueError("queue_invalid")):
            self.assertEqual(console_snapshot.LiveSource(self.project).mail_drafts(), [placement])
            self.assertEqual(console_export._model_mail_drafts(self.project, None)["rows"], [placement])
        self.assertEqual(console_snapshot.LiveSource(self.project).mail_drafts(), live)

        def matched(entry=approved, placed=placement):
            found, = mail_drafts.sent_from_mail(self.project, [placed], queue=[entry])
            return found.get("sent_from_mail")

        for change in (dict(status="pending"), dict(approval_unverified=True), dict(body="different"),
                       dict(revision=approved["revision"] + 1), dict(updated_at="2026-11-05T12:01:00Z")):
            self.assertIsNone(matched(entry=dict(approved, **change)))
        for change in (dict(fingerprint="0"*64), dict(state="found_existing"), dict(threaded=True),
                       dict(message_id="<other@campaign.example>"), dict(at="2026-11-07T12:00:00Z")):
            self.assertIsNone(matched(placed=dict(placement, **change)))
        sent_path = self.history / "receipts" / "2.json"
        sent = json.loads(sent_path.read_text())
        for change in ({"To": "other@agency.example"}, {"Subject": "Different"}, {"From": "other@agency.example"},
                       {"Cc": "cc@agency.example"}, {"Bcc": "bcc@agency.example"}):
            sent_path.write_text(json.dumps(dict(sent, headers={**sent["headers"], **change})))
            self.assertIsNone(matched())
        sent_path.write_text(json.dumps(sent))
        self.assertEqual(matched()["uid"], 2)
        # Two Sent candidates, or two distinct verified placements claiming one copy, stay ambiguous.
        second = dict(sent, uid=22, headers={**sent["headers"], "Message-ID": "<another@agency.example>"})
        with mock.patch.object(mail_drafts, "_receipts", return_value=[sent, second]):
            self.assertIsNone(matched())
        sender = self.config["from_addr"]
        other = dict(approved, id="b"*64, body="Another letter")
        raw = mail_drafts.build_message(other, None, sender, now=mail_drafts._stable_date(other, drafted.NOW))
        placed = dict(placement, queue_id=other["id"], fingerprint=mail_drafts.fingerprint(raw),
                      message_id=mail_drafts.message_id(other["id"], other["revision"], sender))
        for rows in ([placement, placed], [placed, placement]):
            pair = mail_drafts.sent_from_mail(self.project, rows, queue=[other, approved])
            self.assertEqual(pair, rows)
        # A confirmed, retained ID takes precedence over recovery from headers alone.
        exact = dict(sent, headers={**sent["headers"], "Message-ID": placement["message_id"]})
        with mock.patch.object(mail_drafts, "_receipts", return_value=[exact]):
            one, two = mail_drafts.sent_from_mail(self.project, [placement, placed], queue=[approved, other])
        self.assertEqual(one["sent_from_mail"]["uid"], 2)
        self.assertNotIn("sent_from_mail", two)
        # An observed, conflicting Drafts copy must take precedence over the reconstruction.
        self.receipts(placement["message_id"])
        draft_path = self.history / "receipts" / "4.json"
        saved = json.loads(draft_path.read_text())
        saved["headers"]["To"] = "other@agency.example"
        draft_path.write_text(json.dumps(saved))
        self.assertIsNone(matched())

    def test_real_placement_rewritten_id_and_missing_match(self):
        self.receipts("<other@campaign.example>")
        before, empty, _ = self.publish_run("before")
        self.assertEqual(empty["requests"], [])
        self.assertEqual(self.place()["placed"], 1)
        self.receipts(self.parsed()["Message-ID"].strip())
        after, result, current = self.publish_run("after")
        self.assertEqual(self.publish_run("after"), (after, result, current))
        self.assertEqual(len(after["mail_filing"]["requests"]), 1)
        row, = current["requests"]
        self.assertEqual((row["agency_key"], row["request_id"], row["submitted_at"], row["deadline"]["base_due"]),
                         ("agency-1", "req-1", "2026-11-06", "2026-11-16"))
        self.assertEqual(row["answer_arrived"]["state"], "arrived_unrecorded")
        request, = result["requests"]
        self.assertCountEqual([e["type"] for e in request["events"]], ["sent", "draft", "received"])
        # AGE-3184 census of main 12-16: the draft that went out is dated the day it was written, so its row never
        # reads as a second send ("Draft sent" two days before "We sent the request").
        draft, = [e for e in request["events"] if e["type"] == "draft"]
        self.assertEqual(draft["draft_status"], "sent")
        self.assertRegex(board.event_words(draft), r"^Draft written, then sent(: |$)")
        # A missing request is not a match to a row whose optional ledger ID is also None.
        no_ref = copy.deepcopy(after["mail_filing"])
        for entry in no_ref["inbound"]:
            entry["request_id"] = None
        self.assertFalse(mail_views.on_timeline(no_ref, result["requests"], []))
        matches = [item for item in after["items"] if "filing" in item]
        self.assertCountEqual([i["filing"]["basis"] for i in matches], ["thread", "placed_sent"])
        self.assertIsNone(next(i for i in matches if i["filing"]["basis"] == "thread")["request_id"])
        unfiled, = result["agency_mail"]["unmatched"]
        self.assertEqual(unfiled["item_id"], ri.item_id(self.messages[3]["eml_sha256"]))
        self.assertIn("1 email from an agency to match to a request", mail_views.unmatched_panel(result))
        model = dict(timeline=dict(state="ok", doc=result), received=dict(state="ok", doc=after))
        self.assertTrue(board._timeline_ok(result))
        broken = copy.deepcopy(result)
        broken["agency_mail"]["unmatched"][0]["received_at"] = []
        self.assertFalse(board._timeline_ok(broken))
        broken["agency_mail"]["unmatched"] = []
        broken["agency_mail"]["history"] = [None]
        self.assertFalse(board._timeline_ok(broken))
        from campaign_tool.records.draft_templates import MESSAGE_LINK
        match = dict(item_id=self.messages[3]["eml_sha256"], id="b"*64, kind=MESSAGE_LINK, status="pending")
        wrong = dict(match, item_id=self.messages[1]["eml_sha256"], id="a"*64)
        for choices in ([match, wrong], [wrong, match]):
            mail = mail_views.inbox(after["mail_filing"], result["requests"], choices)
            panel = mail_views.unmatched_panel({"agency_mail": mail})
            self.assertIn("/review?id=" + match["id"], panel)
            self.assertNotIn(wrong["id"], panel)
        both = [match, dict(match, id="a"*64)]
        mail = mail_views.inbox(after["mail_filing"], result["requests"], both)
        self.assertNotIn("/review?id=", mail_views.unmatched_panel({"agency_mail": mail}))
        self.assertEqual(board._received(model, request), 1)
        self.assertEqual(len(page.rows(model)), 3)
        self.assertEqual(len(changes._received(before)), len(changes._received(after)) + 1)
        self.assertEqual(len(self.fake.messages), 1)
        self.assertEqual(len(aq.load_queue(self.project)), 1)
        with store.ledger(self.ledger, readonly=True) as con:
            for table in ("requests", "joins"):
                self.assertEqual(con.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)

    def test_new_inbox_receipt_after_the_ledger_read_is_visible_in_the_health_count(self):
        from datetime import datetime
        from campaign_tool.records import mail_coverage as health
        self.assertEqual(self.place()["placed"], 1)
        self.receipts(self.parsed()["Message-ID"].strip())
        after, result, _ = self.publish_run("after")
        self.assertTrue(after["mail_coverage_required"])
        self.assertEqual({r["adopted_at"] for r in after["mail_filing"]["inbound"]}, {"2026-11-06T12:00:14Z"})
        at = datetime.fromisoformat("2026-11-07T00:00:01+00:00")
        first = health.check(health.model(self.project), after, result, at)
        self.assertEqual((first["total"], first["unhandled"], first["overdue"]), (2, 1, 1))
        # Add an active receipt without inserting its original into the processing ledger.
        third = message(6, sender="records@other.example")
        self.messages.append(third)
        self.sync["messages"] += 1
        self.sync["folders"][0]["messages"] += 1
        self.sync["message_receipts"].append(dict(folder="INBOX", uidvalidity=7, uid=6, sha256=third["eml_sha256"]))
        (self.history / "SYNC-STATUS.json").write_text(json.dumps(self.sync))
        self.receipts(self.parsed()["Message-ID"].strip())
        result["agency_mail"]["unmatched"] = []
        latest = health.check(health.model(self.project), after, result, at)
        self.assertEqual((latest["total"], latest["unhandled"], latest["overdue"]), (3, 2, 2))
        self.assertEqual(latest["state"], "stop")
        self.sync["success"] = False
        (self.history / "SYNC-STATUS.json").write_text(json.dumps(self.sync))
        self.assertEqual(health.check(health.model(self.project), after, result, at), health.unavailable())

    def test_coverage_failure_on_persisted_timeline(self):
        self.sync["messages"] += 1
        (self.history / "SYNC-STATUS.json").write_text(json.dumps(self.sync))
        report, result, _ = self.publish_run("bad")
        self.assertIn("mail_filing_unavailable", report["diagnostics"])
        self.assertIn("Agency emails cannot be shown", mail_views.unmatched_panel(result))
        self.assertFalse(any("filing" in i for i in report["items"]))

    def test_hold_survives_typed_join_and_attachment_inheritance_on_board(self):
        self.receipts("<other@campaign.example>")
        sha = self.messages[1]["eml_sha256"]
        with store.ledger(self.ledger) as db:
            db.execute("INSERT INTO agencies VALUES('one','One',NULL,NULL)")
            db.execute("INSERT INTO requests(id,agency_id,status,submitted_at) VALUES('r','one','open','2026-11-01')")
            db.execute("UPDATE mail_messages SET received_at='2026-11-06T21:00:00Z' WHERE eml_sha256=?", (sha,))
            db.execute("INSERT INTO joins VALUES('link',?,'one','r','fixture',?,'typed',NULL)",
                       (sha, json.dumps({"source_sha256": sha, "locator": "cover"})))
            db.execute("INSERT INTO occurrences VALUES('page',?,'attachment','p','3',NULL,'t','{}')", (drafted.DOC,))
            db.commit()
        _, _, before = self.publish_run("typed")
        self.assertEqual(before["requests"][0]["answer_arrived"]["state"], "arrived_unrecorded")
        unmatched.append_link(self.project, sha, "one", "unmatched", "review")
        _, result, after = self.publish_run("held")
        self.assertEqual(after["requests"][0]["answer_arrived"]["state"], "none")
        self.assertEqual(after["requests"][0]["arrived"], [])
        self.assertIn(ri.item_id(sha), {r["item_id"] for r in result["agency_mail"]["unmatched"]})
        self.assertEqual(result["requests"][0]["events"], [])

class Routing(unittest.TestCase):
    case = ("city", "31-100")

    def test_unlisted_portal_numbers_keep_their_arrival_times_and_only_their_own_choices(self):
        # Two notices a second apart, with an older menu that cannot offer the new number.
        first = dict(item_id="a"*64, received_at="2026-06-01T03:00:04Z", basis="unregistered_reference",
                     decision="d"*64)
        other = dict(first, item_id="b"*64, received_at="2026-05-31T20:00:05-07:00", decision=None)
        unknown = dict(other, item_id="c"*64, received_at=None, basis="From private agency text")
        for rows in ([other, unknown, first], [first, unknown, other]):
            panel = mail_views.unmatched_panel({"agency_mail": {"unmatched": rows}})
            self.assertIn("3 emails from agencies to match to a request", panel)
            self.assertIn("If no request fits", panel)
            self.assertNotIn("Review this match", panel)
            self.assertNotIn(unknown["basis"], panel)
            self.assertIn("Time not known", panel)
            self.assertEqual(panel.count("It gives a request number we do not know."), 2)
            self.assertIn("letter in Sent", panel)
            self.assertEqual(panel.count("/review?id="), 1)
            # Two emails in the same minute are told apart by the second; no message id is shown (AGE-3184).
            before = panel.index("May 31, 2026 at 8:00:04 PM")
            after = panel.index("May 31, 2026 at 8:00:05 PM")
            self.assertNotIn("a"*12, panel)
            self.assertIn("/review?id=" + first["decision"], panel[before:after])
            self.assertNotIn("b"*12, panel)
            self.assertIn("Find it in your inbox.", panel[after:])

    def test_unmatched_emails_read_in_plain_words_without_message_ids(self):
        """Live 12-18 (AGE-3184): What happened listed "Message 38dfa46ad8af" and "Unrecognized number." under
        "Unmatched agency mail (2)". Each email is now named by when it arrived (to the minute unless two share one),
        with no message id, and the sent-mail note is in sentences."""
        from tests.records.test_console_copy import banned_words, shouted_words
        one = dict(item_id="38dfa46ad8af" + "0"*52, received_at="2026-12-18T22:06:10Z",
                   basis="unregistered_reference", decision="d"*64)
        two = dict(one, item_id="15a0c60fe387" + "0"*52, received_at="2026-12-18T22:07:15Z", basis="thread",
                   decision=None)
        for rows in ([one, two], [two, one]):
            panel = mail_views.unmatched_panel({"agency_mail": {"unmatched": rows, "unregistered_sent": 1,
                                                                "inactive_crosswalks": 2}})
            self.assertEqual((banned_words(panel), shouted_words(panel)), ([], []))
            self.assertNotIn("Message ", panel)
            self.assertIn("<h2>2 emails from agencies to match to a request</h2>", panel)
            self.assertIn("<strong>Dec 18, 2026 at 2:06 PM</strong><br>It gives a request number we do not know. "
                          '<a href="/review?id=' + "d"*64, panel)
            self.assertIn("<strong>Dec 18, 2026 at 2:07 PM</strong><br>Read the email. Find it in your inbox.", panel)
            self.assertLess(panel.index("2:06 PM"), panel.index("2:07 PM"))
            self.assertIn("<p>1 letter you sent is not linked to a request we know. 2 portal entries are not linked "
                          "to the email they came from.</p>", panel)
        alone = mail_views.unmatched_panel({"agency_mail": {"unmatched": [one], "inactive_crosswalks": 1}})
        self.assertIn("<h2>1 email from an agency to match to a request</h2>", alone)
        self.assertIn("<p>1 portal entry is not linked to the email it came from.</p>", alone)
        self.assertNotIn("letter you sent", alone)
        self.assertEqual(banned_words(mail_views.unmatched_panel({"agency_mail": {"error": "x"}})), [])

    def test_unmatched_emails_that_read_the_same_time_offer_no_choice(self):
        """RETURN 188f5891 + e5ae7553: two emails in the same second, or two with no known time, cannot be told apart
        in the inbox once the message id is gone, and list order is internal. They share one row with no choice link,
        so G cannot choose a request for the wrong email. Fails if any such email gets a link or a number."""
        import re
        from tests.records.test_console_copy import banned_words
        same = dict(item_id="1"*64, received_at="2026-12-18T22:06:10Z", basis="thread", decision="d"*64)
        twin = dict(same, item_id="2"*64, decision="e"*64)
        lone = dict(same, item_id="3"*64, received_at="2026-12-18T22:09:00Z", decision="c"*64)
        blank = dict(same, item_id="4"*64, received_at=None, decision="f"*64)
        blank2 = dict(blank, item_id="5"*64, decision=None)
        for rows in ([same, twin, lone, blank, blank2], [blank2, lone, twin, blank, same]):
            panel = mail_views.unmatched_panel({"agency_mail": {"unmatched": rows}})
            items = re.findall(r"<li>(.*?)</li>", panel)
            heads = [re.search(r"<strong>(.*?)</strong>", item)[1] for item in items]
            self.assertEqual(heads, ["Time not known", "Dec 18, 2026 at 2:06:10 PM", "Dec 18, 2026 at 2:09 PM"])
            self.assertIn("5 emails from agencies to match", panel)
            for item in items[:2]:
                self.assertIn("2 emails show this time, so this page cannot tell them apart.", item)
                self.assertNotIn("href=", item)
            for decision in ("d", "e", "f"):
                self.assertNotIn("/review?id=" + decision*64, panel)
            self.assertIn('href="/review?id=' + "c"*64, items[2])  # an email that reads apart keeps its choice
            self.assertNotIn(" of 2", panel)
            self.assertEqual(banned_words(panel), [])

    def test_reminder_keeps_first_clock_and_automatic_dates_do_not_become_promises(self):
        original = {self.case: dict(ledger_id="first", submitted_at="2026-01-13", sources=[])}
        records = copy.deepcopy(original)
        mail = dict(agency_id="city", agency="City", request_id="first", submitted_at="2026-05-15",
                    received_at=None, sources=[])
        mail_views.add_requests(records, {"mail_filing": {"requests": [mail]}})
        self.assertEqual(records, original)
        item = dict(item_id="e"*64, kind="other", agency_id="city", request_id="first",
                    deadlines=[{"date": "2026-05-21"}], filing=dict(agency_id="city", request_id="first",
                    kind="auto_reply", at="2026-05-16T06:58:00Z", basis="reviewed"))
        row = dict(agency_key="city", ledger_request_id="first", request_id="31-100")
        report = timeline.build_timeline(dict(as_of="2026-05-16", requests=[row]), {"items": [item]}, [], [], [],
                                        run_id="run")
        event, = report["requests"][0]["events"]
        self.assertEqual((event["mail_kind"], event["date"]), ("auto_reply", "2026-05-15"))
        self.assertNotIn("promised", event["summary"])

    def test_sent_followup_keeps_the_submission_date_and_is_the_last_contact(self):
        from datetime import date
        row = dict(agency_key="city", request_id="31-100", submitted_at="2026-01-04")
        sent = dict(item_id="e"*64, kind="other", agency_id="city", request_id="31-100",
                    filing=dict(agency_id="city", request_id="31-100", kind="sent", at="2026-05-16T06:58:00Z",
                                basis="placed_sent", draft_id="b"*64, revision=2))
        doc = timeline.build_timeline(dict(as_of="2026-05-16", requests=[row]), {"items":[sent]},
                                      [], [], [], run_id="run")
        record, = doc["requests"]
        self.assertEqual(board._sent(record), date(2026, 1, 4))
        self.assertEqual(board._last_contact(record, date(2026, 5, 16)), 1)
        self.assertEqual([e["type"] for e in record["events"]], ["sent", "our follow-up sent"])

    def test_number_change_and_duplicate_are_held_to_both_receipts_and_an_office(self):
        fact = dict(sent="letter", receipt="ack", request_id="31-100", duplicate_id="31-101")
        earlier = ("city", "30-456")
        ack = dict(sent=False, stamp="2026-05-02T00:00:00Z", day="2026-05-01", blocked=False,
                   reviewed={self.case}, headers={"subject": "Request #31-100"})
        messages = {"letter": dict(sent=True, stamp="2026-05-01T00:00:00Z"), "ack": ack,
                    "duplicate": dict(sent=False, reviewed={("city", "31-101")}, headers={"subject": "Case 31-101"})}
        links = {"letter": earlier}
        self.assertEqual(mail_filing._portal([fact], messages, links),
                         ({"letter": self.case}, {("city", "31-101"): self.case}, {self.case: "2026-05-01"}))
        for change in (dict(reviewed={("other", "31-100")}), dict(headers={"subject": "31-100 and 31-101"}),
                       dict(stamp="2025-01-01T00:00:00Z"), dict(blocked=True)):
            with self.assertRaises(ValueError):
                mail_filing._portal([fact], dict(messages, ack=dict(ack, **change)), links)
        for order in ([fact, dict(fact, request_id="31-101")], [dict(fact, request_id="31-101"), fact]):
            with self.assertRaises(ValueError):
                mail_filing._portal(order, messages, links)

    def test_preserved_id_does_not_override_the_approved_destination(self):
        r = dict(kind=aq.CORRESPONDENCE, evidence={"envelope": {"to": ["a@city.example", "b@city.example"]}})
        self.assertTrue(mail_filing._same_recipient(r, {"to": "B@CITY.example, a@city.example"}))
        for head in ({}, {"to": "b@city.example"}, {"to": "someone@else.example"}):
            self.assertFalse(mail_filing._same_recipient(r, head))

    @staticmethod
    def mail(n, *args, **kw):
        raw = message(n, *args, **kw)
        return dict(account=raw["account"], sha=raw["eml_sha256"], sent=raw["folder"] == "Sent",
                    headers=mail_routing.headers(raw), reviewed=set())

    def test_parent_request_and_domain_disagree_or_share(self):
        other = "city", "31-101"
        for choices in ((self.case, other), (other, self.case)):
            ix = mail_routing.Index(choices)
            ix.remember(self.mail(2, "Sent"), self.case)
            ix.remember(self.mail(3, "Sent"), other)
            self.assertEqual(ix.resolve(self.mail(4, References="<message2@agency.example>")), (self.case, "thread"))
            self.assertEqual(ix.resolve(self.mail(4, subject="File 31-101")), (other, "request_reference"))
            self.assertIsNone(ix.resolve(self.mail(4))[0])
            self.assertIsNone(ix.resolve(self.mail(4, subject="31-101", References="<message2@agency.example>"))[0])
            self.assertIsNone(ix.resolve(self.mail(4, subject="31-100 and 31-999"))[0])
            ix.remember(dict(self.mail(2, "Sent"), sha="duplicate"), other)
            self.assertEqual(ix.resolve(self.mail(4, References="<message2@agency.example>"))[1], "ambiguous_parent")
        ix = mail_routing.Index([self.case])
        ix.remember(self.mail(2, "Sent"), self.case)
        self.assertEqual(ix.resolve(self.mail(3)), (self.case, "unique_office"))
        self.assertIsNone(ix.resolve(self.mail(3, sender="desk@gmail.com"))[0])
        self.assertIsNone(ix.resolve(self.mail(3, sender="a@agency.example, b@agency.example"))[0])

    def test_portals_are_tenant_scoped_and_need_a_known_number(self):
        notice = "Hill Town public records request #31-100"
        case = ("other-office", "P998877-010125")
        ix = mail_routing.Index([self.case, case])
        first = self.mail(2, sender="notify@nextrequest.com", subject=notice)
        second = self.mail(3, sender="notify@mycusthelp.net", subject="Record P998877-010125")
        self.assertIsNone(ix.resolve(first)[0])
        ix.portals([(first, self.case), (second, case)])
        self.assertEqual(ix.resolve(first), (self.case, "portal_reference"))
        self.assertEqual(ix.resolve(second), (case, "portal_reference"))
        for sender, title in (("notify@nextrequest.com", notice.replace("Hill", "Beach")),
                              ("notify@mycusthelp.net", notice), ("alias@mycusthelp.net", "Record P998877-010125")):
            self.assertIsNone(ix.resolve(self.mail(4, sender=sender, subject=title))[0])

    def test_headers_must_agree_and_be_unique(self):
        good = message(1)
        for edit in ("duplicate", "digest", "defect", "mid"):
            bad = json.loads(good["headers"])
            if edit == "duplicate":
                bad["fields"].append(bad["fields"][0])
            elif edit == "digest":
                bad["source_original_sha256"] = "0" * 64
            elif edit == "defect":
                bad["parser_defects"] = ["UnknownDefect"]
            else:
                bad["fields"][2][1] = "<other@agency.example>"
            self.assertFalse(mail_routing.headers(dict(good, headers=json.dumps(bad))))

    def test_signals_are_current_and_never_promises_or_closure(self):
        text = dict(status="We are checking the status of your request",
                    deflection="All this information is available on our department website.",
                    submission="Records request #31-100 has been submitted.",
                    acknowledgement="Your request was received.",
                    records="See attached records responsive to your request.",
                    duplicate_closed="Closed as a duplicate.")
        for kind, sentence in text.items():
            hint = mail_signals.signal([dict(part="1", text=sentence)])
            self.assertEqual(mail_signals.classify({"kind": "other"}, {}, hint), kind)
            self.assertIsNone(mail_signals.signal([dict(part="1", text="> " + sentence)]))
            self.assertIsNone(mail_signals.signal([dict(page=1, text=sentence)]))
        hint = mail_signals.signal([dict(part="1", text=text["status"] + "\n" + text["deflection"])])
        self.assertIsNone(hint)
        self.assertEqual(mail_signals.classify({"kind": "other"}, {"auto-submitted": "auto-replied"}, None),
                         "auto_reply")
