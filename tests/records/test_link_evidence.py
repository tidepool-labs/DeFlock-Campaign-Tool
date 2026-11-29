"""C1: evidence for tying untied messages to requests (records link-evidence). Read-only; links and queues nothing."""
import contextlib
import hashlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from campaign_tool.records import cli
from campaign_tool.records.ledger import store
from campaign_tool.records.outcomes import link_evidence as le

RUN = "run-c1"
SUBJECT_CLEAR = "SECRET-SUBJECT Re: Public Records Request #R24-0117 update"


def sha(label):
    return hashlib.sha256(("FICTIONAL C1 " + label).encode()).hexdigest()


# label -> (sender address, Subject or None, received day)
MESSAGES = {
    "clear": ("noreply@portalco.example", SUBJECT_CLEAR, "2041-03-10"),
    "ambiguous": ("noreply@portalco.example", "Your request has a new message", "2041-03-10"),
    "agency-portal": ("notices@county.recordsdesk.example", "Request status changed", "2041-03-12"),
    "newsletter": ("digest@news.example.org", "Weekly digest", "2041-03-11"),
    "own": ("records@campaign.example", "Fwd: our request", "2041-03-11"),
}
AGENCIES = [("city", "City", "city.portalco.example"), ("county", "County", "county.portalco.example"),
            ("county2", "County Two", "county.recordsdesk.example"), ("state-a", "State A", "parks.st.example")]
REQUESTS = [("req-a", "city", "R24-0117", "2041-03-01"), ("req-b", "city", "R24-0200", "2041-03-05"),
            ("req-c", "county", "C-77", "2041-02-20"), ("req-late", "county", "C-99", "2041-03-20"),
            ("req-g", "county2", "G-1", "2041-03-02"), ("req-s", "state-a", "S-1", "2041-01-01")]


class LinkEvidenceTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        os.chmod(self.root, 0o700)
        self.project = self.root / "project"
        database = self.project / "processing-v1" / "ledger.sqlite"
        store.initialize(database)
        with store.ledger(database) as con:
            for row in AGENCIES:
                con.execute("INSERT INTO agencies VALUES(?,?,?,?)", (row[0], row[1], None, row[2]))
            for rid, agency, ref, day in REQUESTS:
                con.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?)", (rid, agency, ref, day, None, None, None, "open"))
            for n, (label, (sender, subject, day)) in enumerate(MESSAGES.items(), 1):
                digest = sha(label)
                con.execute("INSERT INTO originals(sha256,bytes,mime_detected,role,scope,preservation_status,provenance_json) "
                            "VALUES(?,?,?,?,?,?,?)", (digest, 10, "message/rfc822", "synthetic", "in_scope", "verified", "{}"))
                fields = [["From", "Sender <%s>" % sender]] + ([["Subject", subject]] if subject else [])
                headers = json.dumps({"schema": "verified-eml-headers-v1", "source_original_sha256": digest,
                                      "parser_defects": [], "fields": fields})
                con.execute("INSERT INTO mail_messages VALUES(?,?,?,?,?,?,?,?,?,?)",
                            ("m%d" % n, "acct", "INBOX", 1, n, "<%d@example.test>" % n, digest, headers, day + "T10:00:00Z",
                             "verified"))
            con.commit()
        entries = [{"message_sha256": sha(label), "received_date": day, "sender_domain": sender.rpartition("@")[2],
                    "attachment_count": 0, "candidates": []} for label, (sender, _s, day) in MESSAGES.items()]
        entries.append({"message_sha256": sha("unknown"), "received_date": None, "sender_domain": None,
                        "attachment_count": 0, "candidates": []})
        outcomes = self.project / "run-outputs" / RUN / "outcomes"
        outcomes.mkdir(parents=True, mode=0o700)
        (outcomes / "unmatched-messages.json").write_text(json.dumps(
            {"schema": "records-unmatched-v1", "run_id": RUN, "review_required": True, "messages": entries}))

    def tree(self):
        return {str(p.relative_to(self.project)): p.read_bytes() for p in sorted(self.project.rglob("*")) if p.is_file()}

    def report(self):
        report = le.load(self.project, RUN, ("campaign.example",))
        return report, {m["message_sha256"]: m for m in report["messages"]}

    def test_reference_in_subject_is_one_match_even_from_a_shared_portal(self):
        row = self.report()[1][sha("clear")]
        self.assertEqual((row["sender_kind"], row["verdict"], row["basis"]), ("records_portal", "ONE_MATCH", "reference"))
        self.assertEqual([c["request_id"] for c in row["candidates"]], ["req-a"])
        self.assertEqual(row["candidates"][0]["signals"], ["reference in the subject", "sender is records portal"])

    def test_shared_portal_without_reference_is_several_and_later_requests_are_excluded(self):
        row = self.report()[1][sha("ambiguous")]
        self.assertEqual((row["sender_kind"], row["verdict"], row["basis"]), ("records_portal", "SEVERAL", "records_portal"))
        self.assertEqual([c["request_id"] for c in row["candidates"]], ["req-b", "req-a", "req-c"])  # newest first
        self.assertEqual(row["later_requests_excluded"], 1)  # req-late was submitted after the message
        self.assertFalse(row["not_a_response_candidate"])

    def test_single_agency_portal_sender_is_one_match_by_sender(self):
        row = self.report()[1][sha("agency-portal")]
        self.assertEqual((row["sender_kind"], row["verdict"], row["basis"]), ("agency_portal", "ONE_MATCH", "agency_portal"))
        self.assertEqual([c["request_id"] for c in row["candidates"]], ["req-g"])

    def test_newsletter_own_mailbox_and_unknown_sender_have_no_candidate(self):
        rows = self.report()[1]
        expected = {"newsletter": ("other", True), "own": ("own_mailbox", True), "unknown": ("unknown", False)}
        for label, (kind, decline) in expected.items():
            row = rows[sha(label)]
            self.assertEqual((row["sender_kind"], row["verdict"], row["candidates"], row["not_a_response_candidate"]),
                             (kind, "NONE", [], decline), label)

    def test_counts(self):
        self.assertEqual(self.report()[0]["counts"],
                         {"ONE_MATCH": 2, "SEVERAL": 1, "NONE": 3, "not_a_response_candidate": 2})

    def test_separate_government_domains_never_share_a_site(self):
        hosts = {"state-a": "parks.st.example", "city": "city.portalco.example"}
        self.assertEqual(le.sender_kind("water.st.example", hosts), ("other", []))
        self.assertEqual(le.sender_kind("mail.parks.st.example", hosts), ("agency_portal", ["state-a"]))
        self.assertEqual(le.sender_kind("portalco.example", hosts), ("records_portal", ["city"]))

    def test_reference_matching_ignores_punctuation_only_for_numbered_references(self):
        self.assertTrue(le.references("Request R24 0117? no: R240117 ready", "R24-0117"))
        self.assertFalse(le.references("Request R24-01170 ready", "R24-0117"))
        self.assertFalse(le.references("about the C77 thing", "C-77"))  # too short once punctuation is ignored

    def run_cli(self, *extra):
        err, out = io.StringIO(), io.StringIO()
        argv = ["--project", str(self.project), "--run-id", RUN, *extra]
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            return le.main(argv), out.getvalue(), err.getvalue()

    def test_cli_writes_one_owner_only_file_and_changes_nothing_in_the_project(self):
        before = self.tree()
        target = self.root / "evidence.json"
        code, out, _err = self.run_cli("--out", str(target), "--own-domain", "campaign.example")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["counts"]["ONE_MATCH"], 2)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        written = target.read_text()
        self.assertEqual(json.loads(written)["schema"], "records-link-evidence-v1")
        self.assertNotIn("SECRET-SUBJECT", written)  # the Subject text is never copied
        self.assertEqual(self.tree(), before)  # ledger, queue and links untouched
        self.assertFalse((self.project / "message-links.jsonl").exists())
        code, _out, err = self.run_cli("--out", str(target))
        self.assertEqual((code, err.strip()), (2, "records link-evidence: refused out_exists"))
        self.assertEqual(target.read_text(), written)

    def test_cli_refuses_a_missing_or_foreign_report(self):
        target = self.root / "x.json"
        self.assertIn("link_evidence_source_missing", self.run_cli("--out", str(target), "--run-id", "other")[2])
        source = self.project / "run-outputs" / RUN / "outcomes" / "unmatched-messages.json"
        source.write_text(json.dumps({"schema": "records-unmatched-v1", "run_id": "other", "messages": []}))
        self.assertIn("link_evidence_source_invalid", self.run_cli("--out", str(target))[2])
        self.assertFalse(target.exists())

    def test_registered_as_a_records_command(self):
        self.assertEqual(cli.COMMANDS["link-evidence"], ("outcomes.link_evidence", "main"))


if __name__ == "__main__":
    unittest.main()
