"""Synthetic engine -> signed queue -> fake mailbox acceptance. No external IO."""
import contextlib
import csv
import io
import json
import os
from datetime import datetime, timezone
from unittest import mock

from campaign_tool.records import approval_queue as aq, case_builder, console_home
from campaign_tool.records import draft_templates, followup_advisories, followup_clock as fc, followup_engine as fe, followup_route as fr
from campaign_tool.records import mail_drafts as md
from campaign_tool.records.outcomes import response_items, timeline
from tests.records.test_case_builder import DAY, ask, items, request
from tests.records.test_mail_drafts import Base, DOC, EML, received_items


class EngineTests(Base):
    def fixture(self, run="r1", closed=False, data=None, received=None):
        out = self.project / "run-outputs" / run / "outcomes"
        out.mkdir(parents=True, exist_ok=True)
        req = request(closed)
        data = data or items(ask(1, "ALPR search logs", "missing"), ask(2, "Vendor agreement", "answered"))
        docs = {"timeline.json": {"schema": timeline.SCHEMA, "run_id": run, "as_of": DAY, "requests": [req]},
                "response-items.json": {"schema": "records-response-items-v1", "run_id": run, "requests": [data]},
                "received-items.json": {"schema": received_items.SCHEMA, "run_id": run,
                                        "items": [self.source()] if received is None else received}}
        for name, doc in docs.items():
            (out / name).write_text(json.dumps(doc))
        (out.parent / "CURRENT-REQUEST-REGISTER.json").write_text(json.dumps(
            {"schema": "records-request-register-v1", "as_of": DAY, "requests": [req]}))
        return out

    def source(self, **kwargs):
        return dict({"agency_id": "alpha-pd", "request_id": "OLD-1", "received_at": DAY + "T12:00:00Z",
                     "item_id": received_items.item_id(DOC)}, **kwargs)

    def settings(self, autonomy="draft"):
        path = self.project / fc.SETTINGS_FILE
        path.write_text(json.dumps({"schema": fc.SETTINGS_SCHEMA, "default": {"autonomy": autonomy}}))
        path.chmod(0o600)

    def snapshot(self):
        # SQLite's existing mode=ro thread reader can create transient WAL sidecars.
        return {str(p): p.read_bytes() for p in self.project.rglob("*")
                if p.is_file() and not p.name.endswith(("-wal", "-shm"))}

    def queued(self):
        return aq.load_queue(self.project)

    def clean_approve(self, row):
        aq.edit(self.project, row["id"], "operator", "Please supply the outstanding ALPR search logs.\n")
        return self.approve(row["id"])

    def test_dry_apply_evidence_home_age_and_residue_gate(self):
        self.build_ledger()
        self.settings()
        self.fixture()
        # Existing queue bytes, not only an absent queue, must be preserved by dry run.
        aq.add_draft(self.project, item_id="unrelated", kind="first-request", agency_id="beta-pd",
                     request_id="B-1", body="Draft", evidence={}, source_run_id="r1")
        before = self.snapshot()
        self.assertEqual(fe.run(self.project, "r1")["would_queue"], 1)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(fe.run(self.project, "r1", apply=True)["queued"], 1)
        row = next(r for r in self.queued() if r["kind"] == fe.KIND)
        self.assertEqual(row["status"], "pending")
        ev = row["evidence"]
        self.assertEqual(set(ev), {"source", "pattern", "extra_patterns", "asks_for", "covered", "state", "flags",
                                   "vehicle", "thread_item_id", "thread_basis", "planned_send_date", "date_basis",
                                   "draft_status", "lint_hits", "unfilled"})
        self.assertEqual((ev["source"], ev["pattern"], ev["vehicle"], ev["thread_item_id"]),
                         ("followup_engine", "partial_production", "reply_in_thread", received_items.item_id(DOC)))
        self.assertEqual(ev["planned_send_date"], DAY)
        self.assertGreater(ev["unfilled"], 0)
        model = {"now": datetime(2027, 1, 1, tzinfo=timezone.utc), "queue": {"rows": [row]},
                 "sends": {"rows": []}, "public": {"lines": []}, "packets": {"rows": []},
                 "timeline": {"doc": {"requests": []}}}
        home = console_home.decision_rows(model, model["now"].date())
        self.assertEqual(home[0]["kind_group"], "follow-up")
        self.assertIsInstance(home[0]["age_hours"], int)
        self.approve(row["id"])
        self.assertEqual(self.place()["failed"], 1)
        self.assertEqual(md.placements(self.project)[0]["code"], "body_has_draft_residue")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(draft_templates.FOLLOWUP_KINDS,
                         ("reminder-no-response", "reminder-promised-date", "formal-notice-no-response"))
        self.assertIn(fe.KIND, timeline.FOLLOW_UP_KINDS)

    def test_reply_threads_to_latest_source_end_to_end(self):
        self.build_ledger(eml_headers="From: clerk@agency.example.test\r\nReply-To: records@agency.example.test\r\n"
                          "Message-ID: <src-1@agency.example.test>\r\nSubject: Records\r\n"
                          "References: <old@agency.example.test>\r\n\r\nbody\r\n")
        self.settings()
        self.fixture(received=[self.source(received_at="2026-11-01T12:00:00Z", item_id="a" * 64), self.source()])
        fe.run(self.project, "r1", apply=True)
        row, = self.queued()
        self.assertEqual(row["evidence"]["thread_item_id"], received_items.item_id(DOC))
        self.clean_approve(row)
        self.assertEqual(self.place()["placed"], 1)
        msg = self.parsed()
        self.assertEqual(msg["To"], "records@agency.example.test")
        self.assertEqual(msg["In-Reply-To"], "<src-1@agency.example.test>")
        self.assertTrue(str(msg["References"]).endswith("<src-1@agency.example.test>"))
        self.assertEqual(msg["Subject"], "Re: Records")
        self.assertTrue(md.placements(self.project)[0]["threaded"])

    def test_bound_duplicate_public_reference_routes_both_to_review_and_queues_unrelated(self):
        self.build_ledger()
        self.settings()
        out = self.fixture()
        source = out.parent / fc.REGISTER_NAME
        register = json.loads(source.read_text())
        good, = register["requests"]
        duplicates = [dict(good, request_id="shared", ledger_request_id=ref, asked=f"Scope {ref}")
                      for ref in ("ledger-a", "ledger-b")]
        register["requests"] = [duplicates[0], good, duplicates[1]]
        source.write_text(json.dumps(register))
        report = timeline.build_timeline(register, None, [], [], [], run_id="r1")
        (out / "timeline.json").write_text(json.dumps(report))
        ratings = json.loads((out / "response-items.json").read_text())
        rated, = ratings["requests"]
        ratings["requests"] += [dict(rated, request_id="shared", ledger_request_id=r["ledger_request_id"])
                               for r in duplicates]
        (out / "response-items.json").write_text(json.dumps(ratings))

        routes = fr.route_run(self.project, "r1")
        self.assertEqual([(r["request_id"], r["handled_by"], r["asks_for"]) for r in routes],
                         [("shared", "manual", []), (good["request_id"], "engine", [1]), ("shared", "manual", [])])
        states = fe.fs.classify_run(self.project, "r1")["requests"]
        for i in (0, 2):
            self.assertEqual((routes[i]["reason"], routes[i]["covered"]), ("request_identity_ambiguous", []))
            self.assertEqual((states[i]["state"], states[i]["open_items"], states[i]["evidence"]),
                             ("unknown", [], {"events": [], "item_numbers": []}))
        result = fe.run(self.project, "r1", apply=True)
        self.assertEqual((result["queued"], result["manual_reasons"]), (1, {"request_identity_ambiguous": 2}))
        self.assertEqual([r["request_id"] for r in self.queued()], [good["request_id"]])

        bad_reports = [{k: v for k, v in report.items() if k != "register_sha256"},
                       dict(report, requests=report["requests"][:-1]),
                       dict(report, requests=report["requests"] + report["requests"][:1])]
        for bad in bad_reports:
            (out / "timeline.json").write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "followup_state_duplicate_or_invalid_request"):
                fr.route_run(self.project, "r1")

    def test_reply_source_excludes_explicitly_sent_filings(self):
        self.settings()
        incoming = self.source(received_at="2030-01-12T18:00:00Z")
        sent = self.source(received_at="2030-01-17T18:00:00Z", item_id="b" * 64,
                           filing={"kind": "sent", "basis": "placed_sent"})
        route = dict(vehicle="reply_in_thread", agency_key="alpha-pd", request_id="OLD-1")
        for name, sources in (("incoming", [incoming]), ("mixed", [incoming, sent]),
                              ("undated sent", [dict(sent, received_at=None), incoming]), ("sent only", [sent])):
            with self.subTest(name=name), mock.patch.object(md, "find_thread", return_value=({}, None)) as find:
                self.fixture(received=sources)
                before = self.snapshot()
                ident, basis, reason = fe._thread(self.project, route, sources)
                result = fe.run(self.project, "r1")
                if name == "sent only":
                    self.assertEqual((ident, basis, reason), (None, None, "no_source_message"))
                    self.assertEqual(result["manual_reasons"], {"no_source_message": 1})
                    self.assertEqual(result["provenance_unresolved"], 1)
                    self.assertEqual(result["would_queue"], 0)
                    find.assert_not_called()
                else:
                    self.assertEqual((ident, reason), (incoming["item_id"], None))
                    self.assertTrue(basis.endswith(incoming["received_at"]))
                    self.assertEqual(result["would_queue"], 1)
                    self.assertEqual(find.call_args_list, [mock.call(self.project, incoming["item_id"])] * 2)
                self.assertEqual(result["queued"], 0)
                self.assertEqual(self.snapshot(), before)

    def paired_fixture(self, sources, *, timeline_ref="ledger-1", ratings_ref="ledger-1", bound=True,
                       extra_rating=False):
        data = items(ask(1, "ALPR search logs", "missing"), ask(2, "Vendor agreement", "answered"))
        if ratings_ref is not None:
            data["ledger_request_id"] = ratings_ref
        out = self.fixture(data=data, received=sources)
        path = out.parent / fc.REGISTER_NAME
        register = json.loads(path.read_text())
        register["requests"][0]["ledger_request_id"] = "ledger-1"
        path.write_text(json.dumps(register))
        path = out / "timeline.json"
        report = json.loads(path.read_text())
        report["requests"][0]["ledger_request_id"] = timeline_ref
        if bound:
            report["register_sha256"] = timeline.register_sha256(register)
        path.write_text(json.dumps(report))
        if extra_rating:
            path = out / "response-items.json"
            report = json.loads(path.read_text())
            report["requests"].append(dict(data, request_id="OTHER"))
            path.write_text(json.dumps(report))

    def test_reply_selects_latest_incoming_under_either_verified_reference(self):
        self.settings()
        public, ledger = self.source(), self.source(request_id="ledger-1")
        older = self.source(received_at=DAY + "T11:00:00Z", item_id="a" * 64)
        sent = self.source(request_id="ledger-1", received_at=DAY + "T13:00:00Z", filing={"kind": "sent"})
        cases = (
            ("public", [public], "lookup_stub"),
            ("ledger", [ledger], "lookup_stub"),
            ("mixed", [ledger, older, sent], "lookup_stub"),
            ("other agency", [dict(ledger, agency_id="beta-pd")], "no_source_message"),
            ("unrelated", [dict(ledger, request_id="OTHER")], "no_source_message"),
            ("mixed tie", [public, dict(ledger, item_id="b" * 64)], "ambiguous_source_message"),
            ("mixed undated", [public, dict(ledger, received_at=None)], "source_message_date_invalid"),
        )
        for name, sources, reason in cases:
            with self.subTest(name=name), mock.patch.object(md, "find_thread", return_value=(None, "lookup_stub")) as find:
                self.paired_fixture(sources)
                result = fe.run(self.project, "r1")
                self.assertEqual((result["queued"], result["would_queue"], result["manual_reasons"]), (0, 0, {reason: 1}))
                calls = [mock.call(self.project, public["item_id"])] if reason == "lookup_stub" else []
                self.assertEqual(find.call_args_list, calls)

    def test_reply_does_not_expand_an_unproved_or_conflicting_pair(self):
        self.settings()
        public, ledger = self.source(), self.source(request_id="ledger-1")
        cases = (
            ("missing rating alias", [ledger], {"ratings_ref": None}, "no_source_message"),
            ("unbound pair", [ledger], {"bound": False}, "no_source_message"),
            ("rating disagrees", [public, ledger], {"ratings_ref": "other"}, "request_identity_ambiguous"),
            ("both disagree with register", [public, ledger], {"timeline_ref": "other", "ratings_ref": "other"},
             "request_identity_ambiguous"),
            ("rating claims alias twice", [public, ledger], {"extra_rating": True}, "request_identity_ambiguous"),
        )
        for name, sources, options, reason in cases:
            with self.subTest(name=name), mock.patch.object(md, "find_thread") as find:
                self.paired_fixture(sources, **options)
                result = fe.run(self.project, "r1")
                self.assertEqual((result["queued"], result["would_queue"], result["manual_reasons"]), (0, 0, {reason: 1}))
                find.assert_not_called()

    def two_messages(self):
        self.build_ledger(eml_headers="From: old@agency.example.test\r\n"
                          "Message-ID: <old@agency.example.test>\r\n\r\nold\r\n")
        digest = "a" * 64
        blob = self.root / "blobs" / digest
        blob.write_text("From: new@agency.example.test\r\nReply-To: records@agency.example.test\r\n"
                        "Message-ID: <new@agency.example.test>\r\nSubject: New records\r\n"
                        "References: <ancestor@agency.example.test>\r\n\r\nnew\r\n")
        with md.store.ledger(self.ledger) as con:
            con.execute("INSERT INTO originals(sha256,bytes,mime_detected,first_seen_at,role,scope,"
                        "preservation_status,provenance_json,storage_path) VALUES(?,?,?,?,?,?,?,?,?)",
                        (digest, blob.stat().st_size, "message/rfc822", DAY, "agency_original", "in_scope",
                         "verified", "{}", str(blob)))
            con.execute("INSERT INTO occurrences VALUES('o3',?,'mail','new',NULL,NULL,'t','{}')", (digest,))
            con.execute("INSERT INTO mail_messages VALUES('msg-2','acct','INBOX',1,2,?,?,?,?,'x')",
                        ("<new@agency.example.test>", digest, "{}", DAY))
            con.commit()
        return [self.source(received_at=DAY + "T12:00:00Z"),
                self.source(received_at=DAY + "T12:00:00.500000Z", item_id=received_items.item_id(digest))]

    def test_latest_source_fractional_second_end_to_end(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                self.tearDown_project()
                sources = self.two_messages()
                self.settings()
                self.fixture(received=sources[::-1] if reverse else sources)
                before = self.snapshot()
                self.assertEqual(fe.run(self.project, "r1")["would_queue"], 1)
                self.assertEqual(before, self.snapshot())
                self.assertEqual(fe.run(self.project, "r1", apply=True)["queued"], 1)
                row, = self.queued()
                self.assertEqual(row["evidence"]["thread_item_id"], sources[1]["item_id"])
                self.assertTrue(row["evidence"]["thread_basis"].endswith(sources[1]["received_at"]))
                self.clean_approve(row)
                self.assertEqual(self.place()["placed"], 1)
                msg = self.parsed()
                self.assertEqual(msg["To"], "records@agency.example.test")
                self.assertEqual(msg["In-Reply-To"], "<new@agency.example.test>")
                self.assertEqual(msg["References"], "<ancestor@agency.example.test> <new@agency.example.test>")

    def test_equal_instants_are_ambiguous_across_spellings(self):
        self.build_ledger()
        self.settings()
        for spelling in (DAY + "T12:00:00.000000Z", DAY + "T13:00:00+01:00"):
            sources = [self.source(), self.source(received_at=spelling, item_id="a" * 64)]
            for rows in (sources, sources[::-1], [sources[0], sources[0]]):
                with self.subTest(spelling=spelling, rows=rows):
                    self.fixture(received=rows)
                    before = self.snapshot()
                    result = fe.run(self.project, "r1", apply=True)
                    self.assertEqual(result["manual_reasons"], {"ambiguous_source_message": 1})
                    self.assertEqual(result["queued"], 0)
                    self.assertEqual(before, self.snapshot())
        earlier = self.source(received_at=DAY + "T11:00:00Z", item_id="a" * 64)
        self.fixture(received=[earlier, earlier, self.source()])
        self.assertEqual(fe.run(self.project, "r1", apply=True)["queued"], 1)

    def test_invalid_matching_receipt_is_manual_not_older_fallback(self):
        self.build_ledger()
        self.settings()
        aq.add_draft(self.project, item_id="unrelated", kind="first-request", agency_id="beta-pd",
                     request_id="B-1", body="Draft", evidence={}, source_run_id="r1")
        invalid = ["", 123, True, [], {}, DAY, DAY + "T12:00:00", "bad", "x" * 65,
                   "0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"]
        for value in invalid:
            for reverse in (False, True):
                with self.subTest(value=value, reverse=reverse):
                    rows = [self.source(), self.source(received_at=value, item_id="a" * 64)]
                    self.fixture(received=rows[::-1] if reverse else rows)
                    before = self.snapshot()
                    result = fe.run(self.project, "r1", apply=True)
                    self.assertEqual(result["manual_reasons"], {"source_message_date_invalid": 1})
                    self.assertEqual(result["queued"], 0)
                    self.assertEqual(before, self.snapshot())
        self.fixture(received=[self.source(), self.source(agency_id="beta-pd", received_at="bad"),
                               self.source(request_id="OTHER", received_at=123),
                               self.source(request_id="OTHER", received_at=None)])
        self.assertEqual(fe.run(self.project, "r1")["would_queue"], 1)
        undated = self.source(received_at=None, item_id="a" * 64)
        missing_date = {k: v for k, v in undated.items() if k != "received_at"}
        for source in (missing_date, undated):
            self.fixture(received=[source])
            before = self.snapshot()
            self.assertEqual(fe.run(self.project, "r1", apply=True)["manual_reasons"], {"no_source_message": 1})
            self.assertEqual(before, self.snapshot())
            # Dropping an undated match would make the preview claim the dated receipt was latest.
            with self.subTest(date_present="received_at" in source):
                self.fixture(received=[self.source(), source])
                before = self.snapshot()
                result = fe.run(self.project, "r1")
                self.assertEqual(before, self.snapshot())
                self.assertEqual(result["would_queue"], 0)
                self.assertEqual(result["provenance_unresolved"], 1)
                self.assertEqual(result["manual_reasons"], {"source_message_date_invalid": 1})
                self.assertEqual(result["manual"], [{"agency_id": "alpha-pd", "request_id": "OLD-1",
                                                    "reason": "source_message_date_invalid", "unreconciled": []}])

    def test_instant_selection_is_campaign_local_and_replay_safe(self):
        sources_a = self.two_messages()
        self.settings()
        # Keep an already signed older draft: selection must not rewrite its binding.
        self.fixture(received=sources_a[:1])
        fe.run(self.project, "r1", apply=True)
        old, = self.queued()
        self.clean_approve(old)
        old = self.queued()[0]
        self.fixture(received=sources_a)
        self.assertEqual(fe.run(self.project, "r1", apply=True)["queued"], 1)
        self.assertEqual(self.queued()[0], old)
        project_a, ledger_a = self.project, self.ledger
        before_a = self.snapshot()
        self.tearDown_project()
        sources_b = self.two_messages()
        sources_b[0]["received_at"] = DAY + "T13:00:00+00:00"
        self.settings()
        self.fixture(received=sources_b)
        self.assertEqual(fe.run(self.project, "r1", apply=True)["queued"], 1)
        row_b, = self.queued()
        self.assertEqual(row_b["evidence"]["thread_item_id"], sources_b[0]["item_id"])
        self.clean_approve(row_b)
        before_b = self.snapshot()
        self.assertEqual(fe.run(self.project, "r1", apply=True)["duplicate"], 1)
        self.assertEqual(before_b, self.snapshot())
        self.project, self.ledger = project_a, ledger_a
        self.assertEqual(fe.run(self.project, "r1", apply=True)["duplicate"], 1)
        self.assertEqual(before_a, self.snapshot())
        self.assertEqual(self.queued()[0], old)
        self.assertEqual(self.queued()[1]["evidence"]["thread_item_id"], sources_a[1]["item_id"])

    def test_new_request_does_not_parse_receipts(self):
        self.settings()
        self.fixture(closed=True, received=[self.source(received_at="bad")])
        with mock.patch.object(fe, "_receipt_instant", side_effect=AssertionError("must not parse")), \
                mock.patch.object(md, "find_thread", side_effect=AssertionError("must not lookup")):
            self.assertEqual(fe.run(self.project, "r1", apply=True)["queued"], 1)
        row, = self.queued()
        self.assertIsNone(row["evidence"]["thread_item_id"])

    def test_new_request_never_looks_up_thread(self):
        self.settings()
        self.fixture(closed=True)
        with mock.patch.object(md, "find_thread", side_effect=AssertionError("must not lookup")):
            fe.run(self.project, "r1", apply=True)
            row, = self.queued()
            self.assertIsNone(row["evidence"]["thread_item_id"])
            self.assertEqual(row["evidence"]["thread_basis"], "new request: no thread; recipient filled by G")
            self.clean_approve(row)
            self.assertEqual(self.place()["placed"], 1)
        msg = self.parsed()
        for header in ("To", "In-Reply-To", "References"):
            self.assertIsNone(msg[header])
        self.assertEqual(msg["Subject"], "Records request OLD-1 follow-up")
        row, = md.placements(self.project)
        self.assertEqual((row["threaded"], row["thread_reason"]), (False, "new_request"))

    def test_unresolved_provenance_never_queues(self):
        for name in ("no_source_message", "ambiguous_source_message", "eml_missing", "message_id_missing", "thread_not_found"):
            with self.subTest(name=name):
                self.tearDown_project()
                self.settings()
                self.build_ledger(store_file=name != "eml_missing", link=name != "thread_not_found",
                                  eml_headers="From: a@b.example.test\r\n\r\n" if name == "message_id_missing" else None)
                sources = [] if name == "no_source_message" else [self.source()]
                if name == "ambiguous_source_message":
                    sources.append(self.source(item_id="a" * 64))
                self.fixture(received=sources)
                out = fe.run(self.project, "r1", apply=True)
                self.assertEqual(out["provenance_unresolved"], 1)
                self.assertEqual(out["manual_reasons"], {name: 1})
                self.assertEqual(out["manual"][0]["reason"], name)
                self.assertEqual(self.queued(), [])

    def test_idempotent_across_runs_rejections_and_changed_state_or_source(self):
        self.build_ledger()
        self.settings()
        self.fixture()
        fe.run(self.project, "r1", apply=True)
        out = self.fixture("r2")
        doc = json.loads((out / "timeline.json").read_text())
        doc["requests"][0]["events"].append({"type": "draft", "date": DAY,
                                              "source": {"draft_id": self.queued()[0]["id"]}})
        (out / "timeline.json").write_text(json.dumps(doc))
        with mock.patch.object(aq, "add_draft", side_effect=AssertionError("duplicate add")):
            self.assertEqual(fe.run(self.project, "r2", apply=True)["duplicate"], 1)
        row, = self.queued()
        self.assertEqual(row["source_run_id"], "r1")
        aq.reject(self.project, row["id"], "operator", "stale letter")
        self.assertEqual(fe.run(self.project, "r2", apply=True)["duplicate"], 1)
        self.fixture("r3", closed=True)
        self.assertEqual(fe.run(self.project, "r3", apply=True)["queued"], 1)
        self.fixture("r4", data=items(ask(1, "ALPR search logs", "missing"), ask(2, "Vendor agreement", "answered"),
                                     ask(3, "Audits", "missing")))
        self.assertEqual(fe.run(self.project, "r4", apply=True)["queued"], 1)
        self.fixture("r5", received=[self.source(item_id=received_items.item_id(EML))])
        self.assertEqual(fe.run(self.project, "r5", apply=True)["queued"], 1)
        self.assertEqual(len(self.queued()), 4)

    def test_a_letter_that_another_run_queued_meanwhile_is_a_duplicate(self):
        """Right after this run has read the queue, and right before it adds; with the same and with other evidence."""
        self.build_ledger()
        self.settings()
        for number, (where, name) in enumerate(((fr, "same_run_denials"), (case_builder, "build"), (aq, "add_draft"))):
            for limits in ([], ["another run said more"]):
                with self.subTest(name, limits=limits):
                    self.fixture()
                    (self.project / "approvals/queue.jsonl").unlink(missing_ok=True)
                    real, seen = getattr(where, name), []

                    def between(*args, **kwargs):
                        if not seen:
                            seen.append(1)
                            with mock.patch.object(followup_advisories, "notes", return_value=limits):
                                seen.append(fe.run(self.project, "r1", apply=True))
                            seen.append((self.project / "approvals/queue.jsonl").read_bytes())
                        return real(*args, **kwargs)
                    with mock.patch.object(where, name, between):
                        late = fe.run(self.project, "r1", apply=True)
                    self.assertEqual([(s["queued"], s["duplicate"]) for s in (seen[1], late)], [(1, 0), (0, 1)])
                    self.assertEqual((self.project / "approvals/queue.jsonl").read_bytes(), seen[2])

    def test_autonomy_off_and_other_handlers(self):
        self.fixture(closed=True)
        self.assertEqual(fe.run(self.project, "r1", apply=True)["autonomy_off"], 1)
        self.settings("off")
        self.assertEqual(fe.run(self.project, "r1", apply=True)["autonomy_off"], 1)
        self.settings()
        base = {"agency_key": "alpha-pd", "request_id": "OLD-1", "pattern": "silence", "unreconciled": []}
        routes = [dict(base, handled_by=h, reason=reason, unreconciled=ids) for h, reason, ids in
                  [("followup_clock", "silence", []), ("received_items", "covered", []),
                   ("manual", "coverage_unreconciled", ["q1"]), ("manual", "coverage_table_invalid", [])]]
        with mock.patch.object(fe.followup_route, "route_run", return_value=routes):
            out = fe.run(self.project, "r1", apply=True)
        self.assertEqual(out["by_handled_by"], {"followup_clock": 1, "received_items": 1, "manual": 2})
        self.assertEqual(out["manual_reasons"], {"coverage_unreconciled": 1, "coverage_table_invalid": 1})
        self.assertEqual(out["manual"][0]["unreconciled"], ["q1"])
        self.assertEqual(self.queued(), [])

    def test_prior_pending_or_produced_asks_not_queued(self):
        """Prior-ask suppression must not create an empty request."""
        self.settings()
        self.fixture(closed=True)
        path = self.project / "agency-asks" / "alpha-pd.tsv"
        path.parent.mkdir()
        for state in ("pending", "produced"):
            with self.subTest(state=state), path.open("w", newline="") as stream:
                writer = csv.DictWriter(stream, case_builder.ASK_COLUMNS, delimiter="\t")
                writer.writeheader()
                writer.writerow({"item_text": "ALPR search logs", "state": state})
            self.assertEqual(fe.run(self.project, "r1", apply=True)["no_open_asks"], 1)
        self.assertEqual(self.queued(), [])

    def test_cancelled_or_expired_coverers_do_not_hide_residual_asks(self):
        self.build_ledger()
        self.settings()
        self.fixture(data=items(dict(ask(1, "ALPR search logs", "withheld"), evidence=[{"item_id": "i1"}])))
        for status in ("cancelled", "expired"):
            row = {"id": "old", "agency_id": "alpha-pd", "request_id": "OLD-1", "kind": "appeal-denial",
                   "status": status, "evidence": {"item_id": "i1"}}
            with self.subTest(status=status), mock.patch.object(aq, "load_queue", return_value=[row]):
                self.assertEqual(fe.run(self.project, "r1")["would_queue"], 1)

    def test_stale_artifacts_and_unknown_vehicle_fail_without_writes(self):
        self.settings()
        out = self.fixture(closed=True)
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "as_of_stale"):
            fe.run(self.project, "r1", apply=True, as_of="2026-11-07")
        self.assertEqual(before, self.snapshot())
        for filename in ("timeline.json", "response-items.json", "received-items.json"):
            original = (out / filename).read_text()
            doc = json.loads(original)
            doc["run_id"] = "stale"
            (out / filename).write_text(json.dumps(doc))
            with self.subTest(file=filename), self.assertRaises(ValueError):
                fe.run(self.project, "r1", apply=True)
            self.assertEqual(self.queued(), [])
            (out / filename).write_text(original)
        with self.assertRaisesRegex(ValueError, "vehicle_unknown"):
            fe._thread(self.project, {"vehicle": "unknown"}, [])

    def test_every_refused_input_keeps_its_word_and_no_letter_is_written(self):
        self.settings()
        out = self.fixture(closed=True)
        paths = {"timeline": out / "timeline.json", "ratings": out / "response-items.json", "received": out / "received-items.json",
                 "register": out.parent / fc.REGISTER_NAME}
        good = {name: path.read_text() for name, path in paths.items()}
        twice = {"requests": json.loads(good["timeline"])["requests"] * 2}
        gone, linked = None, "a second link"
        cases = (  # input, what is wrong with it, the word of the engine, the word of the route (None: it goes on)
            ("timeline", gone, FileNotFoundError, FileNotFoundError),
            ("timeline", {"run_id": "old"}, "followup_state_timeline", "followup_state_timeline"),
            ("timeline", {"as_of": "bad"}, "followup_state_timeline", "followup_state_timeline"),
            ("timeline", {"as_of": DAY + "T00:00:00Z"}, "followup_route_register", "followup_route_register"),
            ("timeline", twice, "followup_state_duplicate_or_invalid_request", "followup_state_duplicate_or_invalid_request"),
            ("ratings", gone, FileNotFoundError, None),
            ("ratings", {"run_id": "old"}, "followup_state_ratings", "followup_state_ratings"),
            ("ratings", {"schema": "old"}, "followup_state_ratings", "followup_state_ratings"),
            ("ratings", linked, "response_items_input_file", "response_items_input_file"),
            ("ratings", "{", "response_items_input_json", "response_items_input_json"),
            ("ratings", '{"a": 1, "a": 2}', "response_items_duplicate_key", "response_items_duplicate_key"),
            ("register", gone, "followup_route_register", "followup_route_register"),
            ("register", {"as_of": "2026-01-01"}, "followup_state_invalid_input", "followup_state_invalid_input"),
            ("register", {"schema": "old"}, "register_shape", "register_shape"),
            ("register", {"extra": float("nan")}, "register_json", "register_json"),
            ("register", linked, "response_items_input_file", "response_items_input_file"),
            ("received", {"run_id": "old"}, "followup_engine_received_stale", None),
            ("received", {"schema": "old"}, "followup_engine_received_stale", None),
            ("received", "{", "response_items_input_json", None))

        def check(run, word):
            if word is None:
                return self.assertEqual(len(run()), 1)
            with self.assertRaises(word if isinstance(word, type) else ValueError) as caught:
                run()
            if isinstance(word, str):
                self.assertEqual(str(caught.exception), word)
        engine = lambda: fe.run(self.project, "r1", apply=True)  # noqa: E731
        route = lambda: fe.followup_route.route_run(self.project, "r1")  # noqa: E731
        for name, wrong, engine_word, route_word in cases:
            path = paths[name]
            if wrong is gone:
                path.unlink()
            elif wrong is linked:
                os.link(path, out / "second")
            else:
                path.write_text(wrong if isinstance(wrong, str) else json.dumps({**json.loads(good[name]), **wrong}))
            with self.subTest(name, wrong=wrong):
                check(engine, engine_word)
                check(route, route_word)
                self.assertFalse((self.project / "approvals").exists())
            (out / "second").unlink(missing_ok=True)
            path.write_text(good[name])
        with mock.patch.object(fc, "MAX_REGISTER", 10):  # the clock's limit is the smaller one
            check(engine, "input_size")
            check(route, "input_size")
        with mock.patch.object(response_items, "MAX_INPUT_BYTES", 10):
            check(engine, "response_items_input_file")
        real = fe.followup_route.route_run

        def late(*args, **kwargs):  # ratings of another run turn up after the classifier saw none
            rows = real(*args, **kwargs)
            paths["ratings"].write_text(good["ratings"].replace('"r1"', '"old"'))
            return rows
        paths["ratings"].unlink()
        with mock.patch.object(fe.followup_route, "route_run", late):
            check(engine, "followup_engine_ratings_stale")
        paths["ratings"].write_text(good["ratings"])
        self.assertFalse((self.project / "approvals").exists())
        paths["received"].unlink()  # no received file is no refusal
        self.assertEqual(engine()["queued"], 1)
        queue = self.project / "approvals" / "queue.jsonl"
        whole = queue.read_bytes()
        queue.write_bytes(whole[:-1])
        with self.assertRaises(aq.ApprovalQueueError) as caught:
            engine()
        self.assertEqual((caught.exception.code, queue.read_bytes()), ("queue_invalid", whole[:-1]))

    def test_cli_summary_no_bodies_default_read_only(self):
        self.settings()
        self.fixture(closed=True)
        before = self.snapshot()
        output = io.StringIO()
        with mock.patch("sys.argv", ["followup-engine", "--project", str(self.project), "--run-id", "r1"]), contextlib.redirect_stdout(output):
            self.assertEqual(fe.main(), 0)
        self.assertEqual(json.loads(output.getvalue())["would_queue"], 1)
        self.assertNotIn("ALPR search logs", output.getvalue())
        self.assertEqual(before, self.snapshot())

    def test_advisories_stored_in_evidence_body_unchanged_and_not_rewritten(self):
        from campaign_tool.records import followup_drafter
        mixed = "The agency secretly shared data. Please respond under §6253."
        real = followup_drafter.draft
        plain = {}

        def draft(*args, **kwargs):
            out = real(*args, **kwargs)
            plain.setdefault("body", out["body"])
            return dict(out, body=out["body"] + "\n" + mixed)
        self.build_ledger()
        self.settings()
        self.fixture()
        before = self.snapshot()
        with mock.patch.object(fe.followup_drafter, "draft", draft):
            self.assertEqual(fe.run(self.project, "r1")["would_queue"], 1)
            self.assertEqual(before, self.snapshot())  # dry run writes nothing
            self.assertEqual(fe.run(self.project, "r1", apply=True)["queued"], 1)
        row, = self.queued()
        self.assertEqual(row["body"], plain["body"] + "\n" + mixed)
        self.assertEqual(row["status"], "pending")
        limits = row["evidence"]["limits"]
        self.assertTrue("(intent)" in limits[0] and "former_cpra_citation" in limits[-1], limits)
        with mock.patch.object(fe.followup_drafter, "draft", lambda *a, **k: dict(real(*a, **k), body="Please send the logs.")):
            again = fe.run(self.project, "r1", apply=True)
        self.assertEqual((again["queued"], again["duplicate"]), (0, 1))
        self.assertEqual(self.queued(), [row])

    def test_clean_letter_adds_no_limits_key(self):
        self.build_ledger()
        self.settings()
        self.fixture()
        fe.run(self.project, "r1", apply=True)
        row, = self.queued()
        self.assertNotIn("limits", row["evidence"])
