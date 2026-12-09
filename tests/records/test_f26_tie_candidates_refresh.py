"""A later outputs run refreshes only a still-pending ordinary message tie."""
import io
import json
from email import policy
from email.parser import BytesHeaderParser
from unittest.mock import patch

from campaign_tool.records import approval_queue as aq, console_export, run_stages
from campaign_tool.records.ledger import store
from campaign_tool.records.outcomes import unmatched
from tests.records import test_outcome_unmatched as _um


class TieCandidatesRefresh(_um.UnmatchedTests):
    def setUp(self):
        super().setUp()
        with store.ledger(self.database) as con:
            con.execute("DELETE FROM requests WHERE agency_id='caltrans'")
            con.commit()

    def seed(self):
        with store.ledger(self.database) as con:
            for rid, when in (("req-a", "2041-01-01"), ("req-b", "2041-01-05")):
                con.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?)", (rid, "caltrans", rid, when, None, None, None, "open"))
            con.commit()

    def payloads(self):
        return console_export._model_queue(self.project, 0)["link_payloads"]

    def sealed_queue(self, run):
        work = self.project.parent / "export-tree"
        out = self.project.parent / "sealed-console"
        work.mkdir(mode=0o700)
        out.mkdir(mode=0o700)
        console_export.build(self.project, run, work)
        handle = io.BytesIO()
        console_export.write_tar(work, handle)
        handle.seek(0)
        console_export.install(str(out), handle)
        return json.loads((out / "current" / "console-model" / "queue.json").read_text())

    def test_recandidate_revision_makes_the_tie_selectable(self):
        # A frozen queue row can disagree with the fresh unmatched report after ledger import.
        code, out = self.run_outputs()
        self.assertEqual((code, out["draft_queue_counts"]["message_links"]), (0, 1))
        row = self.row()
        ident = row["id"]
        self.assertEqual(row["evidence"]["candidates"], [])
        self.assertEqual(self.payloads(), {ident: {}})
        with self.assertRaises(aq.ApprovalQueueError):
            aq.approval_payload(self.project, ident, choice="req-b")

        self.seed()
        code, out = self.run_outputs("after-seed")
        self.assertEqual(code, 0)
        report = json.loads((self.outcomes("after-seed") / "unmatched-messages.json").read_text())
        (entry,) = report["messages"]
        self.assertEqual([c["request_id"] for c in entry["candidates"]], ["req-b", "req-a"])
        row = self.row()
        self.assertEqual((row["id"], row["status"], row["revision"]), (ident, "pending", 1))
        self.assertEqual(row["actor"], aq.PIPELINE_ACTOR)
        self.assertEqual(row["evidence"]["candidates"], entry["candidates"])
        hist = aq.history(self.project, ident)
        self.assertIn("No candidate request was found", hist["original"]["body"])
        self.assertEqual(([e["revision"] for e in hist["edits"]], hist["changed"]), ([1], True))
        self.assertIn("1. request req-b (agency caltrans)", row["body"])
        self.assertEqual(sorted(self.payloads()[ident]), ["req-a", "req-b"])
        self.assertEqual(sorted(out["draft_queue_counts"]), sorted(run_stages.DRAFT_QUEUE_PRODUCERS))
        self.assertEqual(out["draft_queue_counts"]["message_links"], 0)

        # Identical retry must not append; a client still displaying revision 0 must not approve.
        self.assertEqual(self.run_outputs("replay")[0], 0)
        self.assertEqual(self.row()["revision"], 1)
        sig = self.signer.sign(aq.approval_payload(self.project, ident, choice="req-b"))
        with self.assertRaisesRegex(aq.ApprovalQueueError, "stale_revision"):
            aq.approve(self.project, ident, {"kind": "ssh", "signature": sig}, choice="req-b", expected_revision=0)
        self.assertEqual(self.row()["status"], "pending")
        aq.approve(self.project, ident, {"kind": "ssh", "signature": sig}, choice="req-b", expected_revision=1)
        self.assertEqual(self.row()["status"], "approved")
        self.assertEqual(aq.history(self.project, ident)["revision"], 2)

    def test_replay_preserves_approval_recorded_before_link_write(self):
        # If interrupted after signing but before publishing the link, a replay may
        # still see the untied message. Its signed decision must survive unchanged.
        self.seed()
        self.assertEqual(self.run_outputs()[0], 0)
        ident = self.row()["id"]
        sig = self.signer.sign(aq.approval_payload(self.project, ident, choice="req-b"))
        approved = aq.approve(self.project, ident, {"kind": "ssh", "signature": sig}, choice="req-b")
        with store.ledger(self.database) as con:
            con.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?)",
                        ("req-c", "caltrans", "req-c", "2041-01-07", None, None, None, "open"))
            con.commit()
        self.assertEqual(self.run_outputs("after-approved")[0], 0)
        self.assertEqual(self.row(), approved)

    def test_exact_message_evidence_refreshes_and_seals_only_its_agencys_choices(self):
        # No typed attribution and no useful subject yet; a shared portal is not an agency.
        with store.ledger(self.database) as con:
            con.execute("DELETE FROM joins WHERE original_sha256=?", (self.sha,))
            con.execute("UPDATE agencies SET portal_host='caltrans.example' WHERE id IN ('caltrans', 'other')")
            con.commit()
        self.assertEqual(self.run_outputs()[0], 0)
        ident = self.row()["id"]
        self.assertEqual(self.payloads(), {ident: {}})

        self.seed()
        with store.ledger(self.database) as con:
            headers = json.loads(con.execute("SELECT headers FROM mail_messages WHERE id='m1'").fetchone()[0])
            headers["fields"][1][1] = "Re: [req-a]"
            con.execute("UPDATE mail_messages SET headers=? WHERE id='m1'", (json.dumps(headers),))
            con.commit()
        self.assertEqual(self.run_outputs("evidenced")[0], 0)
        row = self.row()
        self.assertEqual((row["id"], row["status"], row["revision"]), (ident, "pending", 1))
        self.assertEqual([(c["agency_id"], c["request_id"]) for c in row["evidence"]["candidates"]],
                         [("caltrans", "req-a"), ("caltrans", "req-b")])
        # Read-only SQLite snapshots can create WAL coordination sidecars. Compare durable state.
        def durable_tree():
            return {path: state for path, state in self.tree().items() if not path.endswith(("-wal", "-shm"))}

        before = durable_tree()
        model = self.sealed_queue("evidenced")
        self.assertEqual(model["link_payloads"][ident], {
            rid: aq.approval_payload(self.project, ident, choice=rid).decode() for rid in ("req-a", "req-b")})
        self.assertNotIn(ident, model["payloads"])
        with self.assertRaisesRegex(aq.ApprovalQueueError, "message_link_choice"):
            aq.approval_payload(self.project, ident, choice="req-x")
        received = json.loads((self.outcomes("evidenced") / "received-items.json").read_text())
        self.assertIsNone(self.item(received, self.sha)["request_id"])
        self.assertFalse(unmatched.links_path(self.project).exists())
        self.assertEqual(durable_tree(), before)

    def test_header_only_multipart_message_offers_only_an_exact_reference(self):
        # Mirror canonical_mail's bounded header parse; even a valid multipart
        # message has no parsed subparts in this projection.
        parsed = BytesHeaderParser(policy=policy.default).parsebytes(
            b'Subject: Notice for req-a\r\nContent-Type: multipart/mixed; boundary="x"\r\n\r\n')
        # Model the persisted projection from runtimes that record the body-only
        # defect here. Newer Python versions no longer report it in header mode.
        defects = ["MultipartInvariantViolationDefect"]
        fields = [(k, str(v)) for k, v in parsed.items()]
        headers = dict(schema="verified-eml-headers-v1", source_original_sha256=self.sha,
                       parser_defects=defects, fields=fields)
        self.seed()
        with store.ledger(self.database) as con:
            con.execute("DELETE FROM joins WHERE original_sha256=?", (self.sha,))
            con.execute("UPDATE mail_messages SET headers=? WHERE id='m1'", (json.dumps(headers),))
            con.commit()
        self.assertEqual(self.run_outputs()[0], 0)
        row = self.row()
        self.assertEqual(row['status'], 'pending')
        self.assertEqual(set(self.sealed_queue('test-run')['link_payloads'][row['id']]), {'req-a'})
        self.assertFalse(unmatched.links_path(self.project).exists())

        from campaign_tool.records.outcomes.unmatched import _candidates
        with store.ledger(self.database) as con:
            for changes in (
                {'parser_defects': defects + ['MissingHeaderBodySeparatorDefect']},
                {'source_original_sha256': '0' * 64},
                {'fields': fields + [('Subject', 'req-b')]},
                {'fields': [('Subject', 'req-a'), ('Content-Type', 'multipart/mixed')]},
                {'fields': [('Subject', 'req-a and req-b'), fields[1]]},
            ):
                with self.subTest(changes=changes):
                    con.execute("UPDATE mail_messages SET headers=? WHERE id='m1'", (json.dumps({**headers, **changes}),))
                    self.assertEqual(_candidates(con, None, None, self.sha), [])

    def test_second_agency_parent_withdraws_signable_choices_from_pending_attachment(self):
        self.seed()
        with store.ledger(self.database) as con:
            con.execute("DELETE FROM joins WHERE original_sha256=?", (self.sha,))
            con.execute("DELETE FROM mail_messages WHERE id='m1'")
            con.execute("UPDATE agencies SET portal_host=id || '.example' WHERE id IN ('caltrans', 'other')")
            con.commit()

        def parent(mid, sha, agency, subject):
            self.mail(mid, sha, subject, fields=[["From", "clerk@" + agency + ".example"], ["Subject", subject]])
            with store.ledger(self.database) as con:
                con.executemany("INSERT INTO occurrences VALUES(?,?,?,?,?,NULL,'fixture','{}')", [
                    (mid, sha, "mail", mid, None), (mid + "-part", self.sha, "attachment", mid, mid)])
                con.commit()

        def attachment_row():
            return next(r for r in aq.load_queue(self.project)
                        if r["kind"] == "message_link" and r["item_id"] == self.sha)

        parent("mail-a", "a" * 64, "caltrans", "Request update")
        self.assertEqual(self.run_outputs()[0], 0)
        first = attachment_row()
        ident = first["id"]
        self.assertEqual(sorted(self.payloads()[ident]), ["req-a", "req-b"])

        parent("mail-b", "b" * 64, "other", "Re: [req-x]")
        self.assertEqual(self.run_outputs("two-parents")[0], 0)
        row = attachment_row()
        self.assertEqual((row["id"], row["status"], row["revision"]), (ident, "pending", first["revision"] + 1))
        self.assertEqual(row["evidence"]["candidates"], [])
        model = self.sealed_queue("two-parents")
        self.assertEqual(model["link_payloads"][ident], {})
        self.assertNotIn(ident, model["payloads"])
        for rid in ("req-a", "req-b", "req-x"):
            with self.assertRaisesRegex(aq.ApprovalQueueError, "message_link_choice"):
                aq.approval_payload(self.project, ident, choice=rid)
        self.assertFalse(unmatched.links_path(self.project).exists())

    def test_seeded_replay_does_not_recandidate_rejected_tie(self):
        # A queue-level rejection leaves a candidate producer able to replay the item;
        # the terminal-state guard must still win, even with a different candidate set.
        self.assertEqual(self.run_outputs()[0], 0)
        ident = self.row()["id"]
        rejected = aq.reject(self.project, ident, "operator-1", "not a response")
        self.seed()
        with patch.object(aq, "queue_message_links", wraps=aq.queue_message_links) as queue:
            self.assertEqual(self.run_outputs("after-rejection")[0], 0)
        queue.assert_called_once()
        (draft,) = queue.call_args.args[2]
        self.assertTrue(draft["evidence"]["candidates"])
        self.assertEqual(self.row(), rejected)
        self.assertEqual(aq.history(self.project, ident)["edits"], [])


# Reuse the synthetic setup without rerunning inherited tests against a different fixture.
for _name in vars(_um.UnmatchedTests):
    if _name.startswith("test_"):
        setattr(TieCandidatesRefresh, _name, None)
