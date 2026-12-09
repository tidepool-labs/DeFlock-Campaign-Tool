"""AGE-2095: an untied item with no evidence at all offers every ledger request as an open choice (``evidence.any_request``).

The organizer's signature on the one named request stays the only trust. Candidates, vetoes, replacements and the
no-response reminder hold are unchanged. Fictional data only; nothing is sent.
"""
from campaign_tool.records import approval_queue as aq, console_export
from campaign_tool.records.ledger import store
from campaign_tool.records.outcomes import unmatched
from tests.records import test_outcome_unmatched as _um

EVERY = [("caltrans", "req-a"), ("caltrans", "req-b"), ("other", "req-x")]


class OpenChoice(_um.UnmatchedTests):
    def untype(self):
        with store.ledger(self.database) as con:  # no typed agency; the Subject names no request; no portal host
            con.execute("DELETE FROM joins WHERE original_sha256=?", (self.sha,))
            con.commit()

    def payloads(self):
        return console_export._model_queue(self.project, 0)["link_payloads"]

    def test_no_evidence_offers_every_request_and_the_signature_binds_the_one_chosen(self):
        self.untype()
        self.assertEqual(self.run_outputs()[0], 0)
        row = self.row()
        ident = row["id"]
        self.assertEqual(row["evidence"]["candidates"], [])
        self.assertEqual([(c["agency_id"], c["request_id"]) for c in row["evidence"]["any_request"]], EVERY)
        self.assertIn("Nothing links it to a request", row["body"])
        report = (self.outcomes() / "unmatched-messages.json").read_text()
        self.assertNotIn("any_request", report)  # the report schema is unchanged
        self.assertEqual(sorted(self.payloads()[ident]), ["req-a", "req-b", "req-x"])
        payload = aq.approval_payload(self.project, ident, choice="req-x")
        self.assertIn(b"choice: req-x (agency other)", payload)
        with self.assertRaisesRegex(aq.ApprovalQueueError, "message_link_choice"):
            aq.approval_payload(self.project, ident, choice="req-missing")
        aq.approve(self.project, ident, {"kind": "ssh", "signature": self.signer.sign(payload)}, choice="req-x")
        done = self.row()
        self.assertEqual((done["status"], done["approved_choice"]), ("approved", "req-x"))

    def test_a_row_queued_before_the_ledger_had_requests_gains_open_choices_once(self):
        with store.ledger(self.database) as con:
            con.execute("DELETE FROM requests")
            con.commit()
        self.untype()
        self.assertEqual(self.run_outputs()[0], 0)
        first = self.row()
        self.assertNotIn("any_request", first["evidence"])
        self.assertIn("No candidate request was found", first["body"])
        self.assertEqual(self.payloads(), {first["id"]: {}})
        with store.ledger(self.database) as con:
            con.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?)", ("req-x", "other", "req-x", "2041-01-02", None, None, None, "open"))
            con.commit()
        self.assertEqual(self.run_outputs("seeded")[0], 0)
        row = self.row()
        self.assertEqual((row["id"], row["revision"], row["actor"]), (first["id"], 1, aq.PIPELINE_ACTOR))
        self.assertEqual(row["evidence"]["any_request"], [{"request_id": "req-x", "agency_id": "other"}])
        self.assertEqual(sorted(self.payloads()[row["id"]]), ["req-x"])
        self.assertEqual(self.run_outputs("replay")[0], 0)
        self.assertEqual(self.row()["revision"], 1)  # an identical refresh appends nothing

    def test_evidence_or_a_veto_offers_no_open_choice(self):
        self.assertEqual(self.run_outputs()[0], 0)  # typed agency: ordinary candidates only
        row = self.row()
        self.assertEqual([c["request_id"] for c in row["evidence"]["candidates"]], ["req-b", "req-a"])
        self.assertNotIn("any_request", row["evidence"])
        with store.ledger(self.database) as con:
            con.execute("UPDATE agencies SET portal_host='caltrans.example' WHERE id IN ('caltrans', 'other')")
            con.commit()
            # A sender domain registered to two agencies is a veto, not missing evidence.
            self.assertEqual(unmatched._rank(con, None, "caltrans.example", self.sha), ([], False))
            self.assertEqual(unmatched._rank(con, "caltrans", "caltrans.example", self.sha)[1], False)
        received = {"items": [{"original_sha256": self.sha, "received_at": "2041-02-03T10:00:00Z", "agency_id": None,
                               "diagnostics": ["ambiguous_agency_attribution"]}]}
        with store.ledger(self.database) as con:
            (entry,) = unmatched.collect(con, received, run_id="test-run")["messages"]
        self.assertEqual(entry["candidates"], [])
        self.assertNotIn("any_request", entry)  # mixed identity offers nothing at all

    def open_choices(self, sha):
        received = {"items": [{"original_sha256": sha, "received_at": "2041-02-03T10:00:00Z", "agency_id": None,
                               "diagnostics": []}]}
        with store.ledger(self.database) as con:
            (entry,) = unmatched.collect(con, received, run_id="test-run")["messages"]
        self.assertEqual(entry["candidates"], [])
        return entry.get("any_request")

    def test_a_shared_sender_domain_or_a_portal_receipt_vetoes_on_every_rank_path(self):
        # Terra RETURN at 2063cbc6: the multipart-header path skipped the sender-domain and portal checks, and the
        # mail path ignored a portal receipt for the same original. Both are evidence: no open choice for either.
        multipart = {"parser_defects": ["MultipartInvariantViolationDefect"],
                     "fields": [["From", "Clerk <a@mail.shared.example>"], ["Subject", "No reference here"],
                                ["Content-Type", 'multipart/mixed; boundary="x"']]}
        bare, shared, receipt = "6" * 64, "7" * 64, "8" * 64
        self.mail("mbare", bare, "", **dict(multipart, fields=[["From", "a@mail.unknown.example.invalid"]]
                                             + multipart["fields"][1:]))
        self.mail("mshared", shared, "", **multipart)
        self.mail("mreceipt", receipt, "No reference here")  # ordinary headers, unknown sender domain
        self.assertEqual(len(self.open_choices(bare)), 3)  # nothing at all attributes it: the open choice stays
        self.assertEqual(len(self.open_choices(shared)), 3)
        self.assertEqual(len(self.open_choices(receipt)), 3)
        with store.ledger(self.database) as con:
            con.execute("UPDATE agencies SET portal_host='shared.example' WHERE id IN ('caltrans', 'other')")
            con.commit()
        self.assertIsNone(self.open_choices(shared))  # multipart path: a domain registered to two agencies
        self.portal_item(receipt, "a.example")
        self.portal_item(bare, "b.example")
        self.assertIsNone(self.open_choices(receipt))  # mail path: the same original also has a portal receipt
        self.assertIsNone(self.open_choices(bare))  # multipart path: likewise

    def test_open_choices_apply_only_without_candidates_and_never_to_a_replacement(self):
        sha = "a" * 64
        open_choice = [{"request_id": "req-x", "agency_id": "other"}]
        row = {"item_id": sha, "evidence": {"candidates": [], "any_request": open_choice}}
        self.assertEqual(unmatched.choose(row, "req-x"), ("other", "req-x"))
        for evidence in ({"candidates": [{"request_id": "req-a", "agency_id": "caltrans"}], "any_request": open_choice},
                         {"candidates": [], "any_request": open_choice, "supersedes": "b" * 64},
                         {"candidates": [], "any_request": "req-x"},
                         {"candidates": []}):
            with self.subTest(evidence=evidence), self.assertRaisesRegex(ValueError, "message_link_choice"):
                unmatched.choose({"item_id": sha, "evidence": evidence}, "req-x")

    def test_open_choice_signing_text_stays_within_the_export_budget(self):
        self.untype()
        self.assertEqual(self.run_outputs()[0], 0)
        row = self.row()
        whole = console_export._link_payloads(self.project, row, [10 ** 9])
        self.assertEqual(sorted(whole), ["req-a", "req-b", "req-x"])
        size = sum(len(v.encode()) for v in whole.values())
        self.assertEqual(console_export._link_payloads(self.project, row, [size - 1]), {})  # all or nothing per decision
        budget = [size]
        self.assertEqual(console_export._link_payloads(self.project, row, budget), whole)
        self.assertEqual(budget, [0])

    def test_review_page_lists_the_open_choices_with_the_warning(self):
        self.untype()
        self.assertEqual(self.run_outputs()[0], 0)
        server, http = self.server()
        ident = self.row()["id"]
        status, _, page = http.send("GET", "/review?id=" + ident, headers={"Content-Length": None, "Content-Type": None})
        self.assertEqual(status, 200)
        self.assertIn('id="open-choice"', page)
        self.assertEqual(page.count("&amp;choice=req-"), 3)
        self.assertNotIn('id="approval-payload"', page)
