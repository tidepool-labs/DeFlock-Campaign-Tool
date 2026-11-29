"""C1: evidence for the pending message-tie decisions (records link-evidence). Read-only; links and queues nothing."""
import contextlib
import hashlib
import io
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from campaign_tool.records import approval_queue, cli
from campaign_tool.records.ledger import store
from campaign_tool.records.outcomes import link_evidence as le
from campaign_tool.records.outcomes import unmatched

RUN_1, RUN_2 = "run-c1-a", "run-c1-b"
SUBJECT_CLEAR = "SECRET-SUBJECT Re: Public Records Request #R24-0117 update"
FICTIONAL_PLATFORMS = (("portalco", re.compile(r"(?:^|\.)portalco\.example$")),)


def sha(label):
    return hashlib.sha256(("FICTIONAL C1 " + label).encode()).hexdigest()


# label -> (sender address, Subject or None, received day); all queued as pending ties by RUN_1
MESSAGES = {
    "clear": ("noreply@portalco.example", SUBJECT_CLEAR, "2041-03-10"),
    "ambiguous": ("noreply@portalco.example", "Your request has a new message", "2041-03-10"),
    "agency-portal": ("notices@county.recordsdesk.example", "Request status changed", "2041-03-12"),
    "shared-host": ("notify.shared.recordsdesk.example", "Request status changed", "2041-03-12"),
    "suffix": ("notices@alpha.schools.example", "Request status changed", "2041-03-12"),
    "longer-ref": ("digest@news.example.org", "Re: R24-0117-02 status", "2041-03-12"),
    "newsletter": ("digest@news.example.org", "Weekly digest", "2041-03-11"),
    "own": ("records@campaign.example", "Fwd: our request", "2041-03-11"),
}
# queued by the later RUN_2, then rejected in the console: never listed
REJECTED = ("noreply@portalco.example", "Re: R24-0200", "2041-03-15")
AGENCIES = [("city", "City", "city.portalco.example"), ("county", "County", "county.portalco.example"),
            ("county2", "County Two", "county.recordsdesk.example"),
            ("county3", "County Three", "shared.recordsdesk.example"),
            ("county4", "County Four", "shared.recordsdesk.example"),
            ("school-b", "School B", "beta.schools.example"), ("state-a", "State A", "parks.st.example")]
REQUESTS = [("req-a", "city", "R24-0117", "2041-03-01"), ("req-b", "city", "R24-0200", "2041-03-05"),
            ("req-c", "county", "C-77", "2041-02-20"), ("req-late", "county", "C-99", "2041-03-20"),
            ("req-g", "county2", "G-1", "2041-03-02"), ("req-h3", "county3", "H-3", "2041-03-02"),
            ("req-h4", "county4", "H-4", "2041-03-03"), ("req-sb", "school-b", "SB-1", "2041-03-01"),
            ("req-s", "state-a", "S-1", "2041-01-01")]


def entry(label, sender, day):
    domain = sender.rpartition("@")[2] if sender else None
    return {"message_sha256": sha(label), "received_date": day, "sender_domain": domain, "attachment_count": 0,
            "candidates": [], "agency_id": None}


class LinkEvidenceTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        os.chmod(self.root, 0o700)
        self.project = self.root / "project"
        self.project.mkdir(mode=0o700)
        patcher = mock.patch.object(le, "PLATFORMS", FICTIONAL_PLATFORMS)
        patcher.start()
        self.addCleanup(patcher.stop)
        database = self.project / "processing-v1" / "ledger.sqlite"
        store.initialize(database)
        mail = dict(MESSAGES, rejected=REJECTED)
        with store.ledger(database) as con:
            for row in AGENCIES:
                con.execute("INSERT INTO agencies VALUES(?,?,?,?)", (row[0], row[1], None, row[2]))
            for rid, agency, ref, day in REQUESTS:
                con.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?)", (rid, agency, ref, day, None, None, None, "open"))
            for n, (label, (sender, subject, day)) in enumerate(mail.items(), 1):
                digest = sha(label)
                con.execute("INSERT INTO originals(sha256,bytes,mime_detected,role,scope,preservation_status,provenance_json) "
                            "VALUES(?,?,?,?,?,?,?)", (digest, 10, "message/rfc822", "synthetic", "in_scope", "verified", "{}"))
                address = sender if "@" in sender else "x@" + sender
                fields = [["From", "Sender <%s>" % address]] + ([["Subject", subject]] if subject else [])
                headers = json.dumps({"schema": "verified-eml-headers-v1", "source_original_sha256": digest,
                                      "parser_defects": [], "fields": fields})
                con.execute("INSERT INTO mail_messages VALUES(?,?,?,?,?,?,?,?,?,?)",
                            ("m%d" % n, "acct", "INBOX", 1, n, "<%d@example.test>" % n, digest, headers, day + "T10:00:00Z",
                             "verified"))
            con.commit()
        run_1 = [entry(label, s if "@" in s else "x@" + s, day) for label, (s, _subject, day) in MESSAGES.items()]
        run_1.append(entry("unknown", None, None))
        run_2 = [entry("rejected", REJECTED[0], REJECTED[2]), entry("clear", MESSAGES["clear"][0], MESSAGES["clear"][2])]
        for run, entries in ((RUN_1, run_1), (RUN_2, run_2)):
            outcomes = self.project / "run-outputs" / run / "outcomes"
            outcomes.mkdir(parents=True, mode=0o700)
            (outcomes / "unmatched-messages.json").write_text(json.dumps(
                {"schema": "records-unmatched-v1", "run_id": run, "review_required": True, "messages": entries}))
            approval_queue.queue_message_links(self.project, run, [unmatched._draft(e) for e in entries])
        rejected = [r for r in approval_queue.load_queue(self.project) if r["item_id"] == sha("rejected")]
        approval_queue.reject(self.project, rejected[0]["id"], "fictional reviewer", "not a response")

    def tree(self):
        return {str(p.relative_to(self.project)): p.read_bytes() for p in sorted(self.project.rglob("*")) if p.is_file()}

    def report(self):
        report = le.load(self.project, ("campaign.example",))
        return report, {m["message_sha256"]: m for m in report["messages"]}

    def test_lists_every_pending_tie_whatever_run_queued_it_and_never_a_decided_one(self):
        report, rows = self.report()
        self.assertEqual(set(rows), {sha(label) for label in [*MESSAGES, "unknown"]})
        self.assertNotIn(sha("rejected"), rows)  # the later run's tie was rejected
        self.assertEqual({r["source_run_id"] for r in rows.values()}, {RUN_1})  # "clear" was queued once, by RUN_1
        self.assertEqual(report["source_run_ids"], [RUN_1])
        pending = {r["id"] for r in approval_queue.load_queue(self.project) if r["status"] == "pending"}
        self.assertEqual({r["decision_id"] for r in rows.values()}, pending)
        self.assertEqual({r["decision"] for r in rows.values()}, {"tie"})

    def test_reference_in_subject_is_one_match_even_from_a_shared_portal(self):
        row = self.report()[1][sha("clear")]
        self.assertEqual((row["sender_kind"], row["verdict"], row["basis"]), ("records_portal", "ONE_MATCH", "reference"))
        self.assertEqual([c["request_id"] for c in row["candidates"]], ["req-a"])
        self.assertEqual(row["candidates"][0]["signals"], ["reference in the subject", "sender is records portal"])

    def test_shared_platform_without_reference_is_several_and_later_requests_are_excluded(self):
        row = self.report()[1][sha("ambiguous")]
        self.assertEqual((row["sender_kind"], row["verdict"], row["basis"]), ("records_portal", "SEVERAL", "records_portal"))
        self.assertEqual([c["request_id"] for c in row["candidates"]], ["req-b", "req-a", "req-c"])  # newest first
        self.assertEqual(row["later_requests_excluded"], 1)  # req-late: the date comes from the queuing run's report
        self.assertFalse(row["not_a_response_candidate"])

    def test_single_agency_portal_sender_is_one_candidate_not_a_match(self):
        row = self.report()[1][sha("agency-portal")]
        self.assertEqual((row["sender_kind"], row["verdict"], row["basis"]), ("agency_portal", "ONE_CANDIDATE", "agency_portal"))
        self.assertEqual([c["request_id"] for c in row["candidates"]], ["req-g"])

    def test_a_portal_host_two_agencies_share_is_shared(self):
        row = self.report()[1][sha("shared-host")]
        self.assertEqual((row["sender_kind"], row["verdict"]), ("records_portal", "SEVERAL"))
        self.assertEqual([c["request_id"] for c in row["candidates"]], ["req-h4", "req-h3"])
        self.assertEqual(le.sender_kind("shared.recordsdesk.example", {"a": "shared.recordsdesk.example",
                                                                       "b": "shared.recordsdesk.example"}),
                         ("records_portal", ["a", "b"]))

    def test_sites_under_one_multi_label_suffix_are_not_grouped(self):
        row = self.report()[1][sha("suffix")]
        self.assertEqual((row["sender_kind"], row["verdict"], row["not_a_response_candidate"]), ("other", "NONE", True))
        hosts = {"state-a": "parks.st.example", "city": "city.portalco.example", "school-b": "beta.schools.example"}
        self.assertEqual(le.sender_kind("water.st.example", hosts), ("other", []))
        self.assertEqual(le.sender_kind("mail.alpha.schools.example", hosts), ("other", []))
        self.assertEqual(le.sender_kind("mail.parks.st.example", hosts), ("agency_portal", ["state-a"]))
        self.assertEqual(le.sender_kind("portalco.example", hosts), ("records_portal", ["city"]))  # a listed platform

    def test_a_longer_reference_is_not_its_prefix(self):
        row = self.report()[1][sha("longer-ref")]
        self.assertEqual((row["verdict"], row["candidates"]), ("NONE", []))
        self.assertFalse(le.references("Re: R24-0117-02 status", "R24-0117"))
        self.assertFalse(le.references("Re: R24-0117/02", "R24-0117"))
        self.assertTrue(le.references("Re: #R24-0117: update", "R24-0117"))
        self.assertTrue(le.references("about R24-0117.", "R24-0117"))
        self.assertTrue(le.references("Request PRR 2041 15 ready", "PRR 2041 15"))
        self.assertFalse(le.references("Request PRR 2041 150 ready", "PRR 2041 15"))

    def test_reference_matching_ignores_punctuation_only_for_numbered_references(self):
        self.assertTrue(le.references("Request R24 0117? no: R240117 ready", "R24-0117"))
        self.assertFalse(le.references("Request R24-01170 ready", "R24-0117"))
        self.assertFalse(le.references("about the C77 thing", "C-77"))  # too short once punctuation is ignored

    def test_a_re_tie_decision_never_offers_the_request_it_replaces(self):
        requests = [("req-a", "city", "R24-0117", "2041-03-01"), ("req-b", "city", "R24-0200", "2041-03-05")]
        row = le.message_evidence({"message_sha256": sha("x"), "received_date": "2041-03-10",
                                   "sender_domain": "city.portalco.example"}, requests, {"city": "city.portalco.example"},
                                  "Re: R24-0117", exclude="req-a")
        self.assertEqual((row["verdict"], [c["request_id"] for c in row["candidates"]]), ("ONE_CANDIDATE", ["req-b"]))

    def test_newsletter_own_mailbox_and_unknown_sender_have_no_candidate(self):
        rows = self.report()[1]
        expected = {"newsletter": ("other", True), "own": ("own_mailbox", True), "unknown": ("unknown", False)}
        for label, (kind, decline) in expected.items():
            row = rows[sha(label)]
            self.assertEqual((row["sender_kind"], row["verdict"], row["candidates"], row["not_a_response_candidate"]),
                             (kind, "NONE", [], decline), label)

    def test_counts(self):
        self.assertEqual(self.report()[0]["counts"],
                         {"ONE_MATCH": 1, "ONE_CANDIDATE": 1, "SEVERAL": 2, "NONE": 5, "not_a_response_candidate": 4})

    def run_cli(self, *extra):
        err, out = io.StringIO(), io.StringIO()
        argv = ["--project", str(self.project), *extra]
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            return le.main(argv), out.getvalue(), err.getvalue()

    def test_cli_writes_one_owner_only_file_and_changes_nothing_in_the_project(self):
        before = self.tree()
        target = self.root / "evidence.json"
        code, out, _err = self.run_cli("--out", str(target), "--own-domain", "campaign.example")
        self.assertEqual(code, 0)
        self.assertEqual((json.loads(out)["counts"]["ONE_MATCH"], json.loads(out)["pending_decisions"]), (1, 9))
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        written = target.read_text()
        self.assertEqual(json.loads(written)["schema"], "records-link-evidence-v1")
        self.assertNotIn("SECRET-SUBJECT", written)  # the Subject text is never copied
        self.assertEqual(self.tree(), before)  # ledger, queue, run reports and links untouched
        self.assertFalse((self.project / "message-links.jsonl").exists())
        code, _out, err = self.run_cli("--out", str(target))
        self.assertEqual((code, err.strip()), (2, "records link-evidence: refused out_exists"))
        self.assertEqual(target.read_text(), written)

    def test_a_missing_queuing_run_report_leaves_the_date_unknown_and_an_unsafe_one_refuses(self):
        source = self.project / "run-outputs" / RUN_1 / "outcomes" / "unmatched-messages.json"
        source.unlink()
        row = self.report()[1][sha("ambiguous")]
        self.assertEqual((row["received_date"], row["later_requests_excluded"]), (None, 0))
        source.symlink_to(self.root / "elsewhere.json")
        target = self.root / "x.json"
        self.assertIn("link_evidence_source_unsafe", self.run_cli("--out", str(target))[2])
        self.assertFalse(target.exists())

    def test_registered_as_a_records_command(self):
        self.assertEqual(cli.COMMANDS["link-evidence"], ("outcomes.link_evidence", "main"))


if __name__ == "__main__":
    unittest.main()
