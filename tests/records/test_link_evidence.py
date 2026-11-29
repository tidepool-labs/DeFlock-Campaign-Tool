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
    "agency-mail": ("clerk@mail.county-two.example.gov", "Your records request", "2041-03-12"),
    "unseeded": ("pra@lakeside.example", "Records request response", "2041-03-12"),
    "freemail-other": ("someone@freemail.example", "Weekly offers", "2041-03-12"),
    "freemail-clerk": ("Hilltop.Clerk@freemail.example", "Re: records", "2041-03-12"),
    "lookalike": ("Hilltop.Cler\u212a@freemail.example", "Re: records", "2041-03-12"),  # KELVIN SIGN lowercases to k
}
# the project's request tracker (fictional): mail addresses only count (web links and address-shaped text inside them
# do not); a domain counts only when it is a government domain, any other contact only as its exact address
TRACKER = ("request_id,agency,agency_contact\n"
           "R24-0117,City,\"Records Desk <records@cityhall.example>; https://news.example.org/contact "
           "https://directory.example/people/digest@news.example.org\"\n"
           "G-1,County Two,\"Clerk, clerk@county-two.example.gov, (555) 010-0000\"\n"
           "L-1,Lakeside Water,pra@lakeside.example\n"
           "H-1,Hilltop,hilltop.clerk@freemail.example\n"
           "S-1,State A,records@campaign.example\n"
           "N-1,Nobody,\n")
# queued by the later RUN_2, then rejected in the console: never listed
REJECTED = ("noreply@portalco.example", "Re: R24-0200", "2041-03-15")
AGENCIES = [("city", "City", "city.portalco.example"), ("county", "County", "county.portalco.example"),
            ("county2", "County Two", "county.recordsdesk.example"),
            ("county3", "County Three", "shared.recordsdesk.example"),
            ("county4", "County Four", "shared.recordsdesk.example"),
            ("school-b", "School B", "beta.schools.example"), ("state-a", "State A", "parks.st.example"),
            ("hilltop", "Hilltop", None)]
REQUESTS = [("req-a", "city", "R24-0117", "2041-03-01"), ("req-b", "city", "R24-0200", "2041-03-05"),
            ("req-c", "county", "C-77", "2041-02-20"), ("req-late", "county", "C-99", "2041-03-20"),
            ("req-g", "county2", "G-1", "2041-03-02"), ("req-h3", "county3", "H-3", "2041-03-02"),
            ("req-h4", "county4", "H-4", "2041-03-03"), ("req-sb", "school-b", "SB-1", "2041-03-01"),
            ("req-s", "state-a", "S-1", "2041-01-01"), ("req-hill", "hilltop", "H-1", "2041-03-01")]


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
        (self.project / le.TRACKER).write_text(TRACKER)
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

    def test_a_reference_in_the_subject_makes_no_match_and_the_subject_is_not_read(self):
        row = self.report()[1][sha("clear")]  # its Subject names req-a's reference exactly
        self.assertEqual((row["sender_kind"], row["verdict"], row["basis"]), ("records_portal", "SEVERAL", "records_portal"))
        self.assertEqual([c["request_id"] for c in row["candidates"]], ["req-b", "req-a", "req-c"])
        self.assertEqual({tuple(c["signals"]) for c in row["candidates"]}, {("sender is records portal",)})
        self.assertNotIn("reference", row["candidates"][0])
        self.assertEqual(self.report()[1][sha("longer-ref")]["verdict"], "NONE")  # a newsletter naming a reference
        self.assertFalse(hasattr(le, "references"))
        before = self.report()[0]
        with mock.patch.object(unmatched, "_subject", side_effect=AssertionError("Subject read")):
            self.assertEqual(self.report()[0], before)
        database = self.project / "processing-v1" / "ledger.sqlite"
        with store.ledger(database) as con:  # the reviewer's case: a distinct stored reference next to a Subject word
            con.execute("UPDATE requests SET external_ref=? WHERE id='req-a'", ("R24-0117\u00e9",))
            con.commit()
        self.assertEqual(self.report()[0], before)

    def test_shared_platform_without_reference_is_several_and_later_requests_are_excluded(self):
        row = self.report()[1][sha("ambiguous")]
        self.assertEqual((row["sender_kind"], row["verdict"], row["basis"]), ("records_portal", "SEVERAL", "records_portal"))
        self.assertEqual([c["request_id"] for c in row["candidates"]], ["req-b", "req-a", "req-c"])  # newest first
        self.assertEqual(row["later_requests_excluded"], 1)  # req-late: the date is the ledger's receipt time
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

    def test_a_re_tie_decision_never_offers_the_request_it_replaces(self):
        requests = [("req-a", "city", "2041-03-01"), ("req-b", "city", "2041-03-05")]
        row = le.message_evidence({"message_sha256": sha("x"), "received_date": "2041-03-10",
                                   "sender_domain": "city.portalco.example"}, requests, {"city": "city.portalco.example"},
                                  exclude="req-a")
        self.assertEqual((row["verdict"], [c["request_id"] for c in row["candidates"]]), ("ONE_CANDIDATE", ["req-b"]))

    def test_newsletter_own_mailbox_and_unknown_sender_have_no_candidate(self):
        rows = self.report()[1]
        expected = {"newsletter": ("other", True), "own": ("own_mailbox", True), "unknown": ("unknown", False)}
        for label, (kind, decline) in expected.items():
            row = rows[sha(label)]
            self.assertEqual((row["sender_kind"], row["verdict"], row["candidates"], row["not_a_response_candidate"]),
                             (kind, "NONE", [], decline), label)

    def test_counts(self):
        report = self.report()[0]
        self.assertEqual(report["counts"], {"ONE_CANDIDATE": 3, "SEVERAL": 3, "NONE": 8, "not_a_response_candidate": 6,
                                            "agency_mail": 3})
        self.assertEqual((report["tracker"], report["contact_domains"], report["contact_addresses"]), ("read", 1, 5))

    def test_a_sender_under_a_government_contact_domain_or_at_a_contact_address_is_agency_mail(self):
        rows = self.report()[1]
        row = rows[sha("agency-mail")]  # County Two lists clerk@county-two.example.gov; the sender is a subdomain of it
        self.assertEqual((row["sender_kind"], row["verdict"], row["basis"]), ("agency_mail", "ONE_CANDIDATE", "agency_mail"))
        self.assertEqual([c["request_id"] for c in row["candidates"]], ["req-g"])
        self.assertEqual(row["candidates"][0]["signals"], ["sender is agency mail"])
        self.assertEqual((row["agency_mail_match"], row["not_a_response_candidate"], row["contact_agencies_not_in_ledger"]),
                         ("government_domain", False, 0))
        row = rows[sha("unseeded")]  # the exact listed address; its agency is not in the ledger yet: not dismissable
        self.assertEqual((row["sender_kind"], row["verdict"], row["candidates"]), ("agency_mail", "NONE", []))
        self.assertEqual((row["agency_mail_match"], row["not_a_response_candidate"], row["contact_agencies_not_in_ledger"]),
                         ("address", False, 1))
        self.assertEqual(rows[sha("own")]["sender_kind"], "own_mailbox")  # the own domain stays the own mailbox

    def test_a_shared_mail_provider_counts_only_the_exact_listed_address(self):
        rows = self.report()[1]
        row = rows[sha("freemail-clerk")]  # Hilltop lists hilltop.clerk@freemail.example (case ignored)
        self.assertEqual((row["sender_kind"], row["verdict"], row["agency_mail_match"]),
                         ("agency_mail", "ONE_CANDIDATE", "address"))
        self.assertEqual([c["request_id"] for c in row["candidates"]], ["req-hill"])
        for label in ("freemail-other", "lookalike"):  # an unrelated sender on that provider; a look-alike address
            row = rows[sha(label)]
            self.assertEqual((row["sender_kind"], row["verdict"], row["candidates"], row["agency_mail_match"],
                              row["not_a_response_candidate"]), ("other", "NONE", [], None, True), label)

    def test_address_shaped_text_inside_a_web_link_is_not_a_contact(self):
        rows = self.report()[1]  # City's cell has a directory link whose path ends in digest@news.example.org
        for label in ("newsletter", "longer-ref"):
            self.assertEqual((rows[sha(label)]["sender_kind"], rows[sha(label)]["verdict"]), ("other", "NONE"), label)
        only_link = le.contact_domains([{"agency": "City", "contact": "https://directory.example/people/digest@news.example.org"}],
                                       {"city": "City"})
        self.assertEqual(only_link, {})
        for cell in ("www.directory.example/p?mail=digest@news.example.org", "see (https://d.example/x/a@news.example.org)",
                     "http://d.example/?to=a@news.example.org; [www.d.example?a@news.example.org]",
                     "https://directory.example/?recipients=staff,digest@news.example.org",
                     "https://directory.example/?q=staff;to=digest@news.example.org",
                     "directory.example?to=digest@news.example.org", "WWW.d.example,digest@news.example.org",
                     "Clerk@Hall.example,https://d.example/x"):  # a word mixing a link and an address: no contact
            self.assertEqual(le.contact_domains([{"agency": "City", "contact": cell}], {"city": "City"}), {}, cell)
        clerk = {"clerk@hall.example": {"agencies": ["city"], "not_in_ledger": 0}}
        for cell in ("mailto:Clerk@Hall.example https://d.example/staff/other@hall.example",
                     "https://d.example/?recipients=staff,other@hall.example, Clerk@Hall.example",
                     "Clerk@Hall.example; https://d.example/?q=staff;to=other@hall.example"):
            self.assertEqual(le.contact_domains([{"agency": "City", "contact": cell}], {"city": "City"}), clerk, cell)

    def test_a_us_locality_domain_is_exact_mailbox_only(self):
        contacts = le.contact_domains([{"agency": "City", "contact": "clerk@independent.pvt.k12.zz.us"},
                                       {"agency": "County", "contact": "d@co.lake.zz.us"}], {"city": "City", "county": "County"})
        self.assertEqual(sorted(contacts), ["clerk@independent.pvt.k12.zz.us", "d@co.lake.zz.us"])
        kind = le.sender_kind
        self.assertEqual(kind("independent.pvt.k12.zz.us", {}, contacts=contacts, mailbox="other@independent.pvt.k12.zz.us"),
                         ("other", []))  # an unlisted mailbox on a private-school .us domain
        self.assertEqual(kind("co.lake.zz.us", {}, contacts=contacts, mailbox="e@co.lake.zz.us"), ("other", []))
        self.assertEqual(kind("independent.pvt.k12.zz.us", {}, contacts=contacts, mailbox="clerk@independent.pvt.k12.zz.us"),
                         ("agency_mail", ["city"]))
        self.assertEqual(kind("co.lake.zz.us", {}, contacts=contacts, mailbox="d@co.lake.zz.us"), ("agency_mail", ["county"]))

    def test_contact_keys_are_addresses_and_only_government_domains_and_a_shared_contact_is_shared(self):
        rows = [{"agency": "City", "contact": "Desk <a@Hall.Example>, b@records.city-a.example.gov."},
                {"agency": "County", "contact": "c@records.city-a.example.gov, d@co.lake.zz.us"},
                {"agency": "Ghost", "contact": "g@ghost.example"},
                {"agency": "Bad", "contact": "x@cit\u00e9.example y@a.b\u00e9 z@ notmail a@b"}, {"contact": "o@orphan.example"}]
        contacts = le.contact_domains(rows, {"city": "City ", "county": "county", "other": None})
        self.assertEqual(contacts, {
            "a@hall.example": {"agencies": ["city"], "not_in_ledger": 0},
            "b@records.city-a.example.gov": {"agencies": ["city"], "not_in_ledger": 0},
            "records.city-a.example.gov": {"agencies": ["city", "county"], "not_in_ledger": 0},
            "c@records.city-a.example.gov": {"agencies": ["county"], "not_in_ledger": 0},
            "d@co.lake.zz.us": {"agencies": ["county"], "not_in_ledger": 0},
            "g@ghost.example": {"agencies": [], "not_in_ledger": 1}})
        hosts = {"city": "city.portalco.example"}
        kind = le.sender_kind
        self.assertEqual(kind("mail.records.city-a.example.gov", hosts, contacts=contacts), ("agency_mail", ["city", "county"]))
        self.assertEqual(kind("records.city-a.example.gov", hosts, contacts=contacts, mailbox="c@records.city-a.example.gov"),
                         ("agency_mail", ["county"]))  # the exact address comes before the shared domain
        self.assertEqual(kind("hall.example", hosts, contacts=contacts), ("other", []))  # not a government domain
        self.assertEqual(kind("hall.example", hosts, contacts=contacts, mailbox="a@hall.example"), ("agency_mail", ["city"]))
        self.assertEqual(kind("hall.example", hosts, contacts=contacts, mailbox="z@hall.example"), ("other", []))
        self.assertEqual(kind("city.portalco.example", hosts, contacts={"city.portalco.example": {
            "agencies": ["county"], "not_in_ledger": 0}}), ("agency_portal", ["city"]))  # a portal host comes first
        self.assertEqual(kind("records.city-a.example.gov.org", hosts, contacts=contacts), ("other", []))

    def test_a_missing_tracker_gives_no_contact_domains_and_a_malformed_one_is_refused(self):
        (self.project / le.TRACKER).unlink()
        report, rows = self.report()
        self.assertEqual((report["tracker"], report["contact_domains"], report["contact_addresses"]), ("missing", 0, 0))
        self.assertEqual((rows[sha("unseeded")]["sender_kind"], rows[sha("unseeded")]["not_a_response_candidate"]),
                         ("other", True))
        (self.project / le.TRACKER).write_text("request_id,agency\nG-1,County Two\n")
        self.assertEqual(self.report()[0]["tracker"], "no_contact_column")
        (self.project / le.TRACKER).write_text("request_id,agency\n")  # header only, no contact column
        self.assertEqual(self.report()[0]["tracker"], "no_contact_column")
        (self.project / le.TRACKER).write_text("request_id,agency,agency_contact\n")  # header only, with the column
        self.assertEqual((self.report()[0]["tracker"], self.report()[0]["contact_addresses"]), ("read", 0))
        (self.project / le.TRACKER).write_text("agency,Agency,agency_contact\nA,B,c@d.example\n")
        before = self.tree()
        target = self.root / "evidence.json"
        code, _out, err = self.run_cli("--out", str(target))
        self.assertEqual((code, err.strip()), (2, "records link-evidence: refused link_evidence_tracker_invalid"))
        self.assertFalse(target.exists())
        self.assertEqual(self.tree(), before)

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
        self.assertEqual((json.loads(out)["counts"]["SEVERAL"], json.loads(out)["pending_decisions"]), (3, 14))
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        written = target.read_text()
        self.assertEqual(json.loads(written)["schema"], "records-link-evidence-v1")
        self.assertNotIn("SECRET-SUBJECT", written)  # the Subject text is never copied
        self.assertEqual(self.tree(), before)  # ledger, queue, run reports and links untouched
        self.assertFalse((self.project / "message-links.jsonl").exists())
        code, _out, err = self.run_cli("--out", str(target))
        self.assertEqual((code, err.strip()), (2, "records link-evidence: refused out_exists"))
        self.assertEqual(target.read_text(), written)

    def test_the_message_date_is_the_ledger_receipt_time_not_a_run_report(self):
        before = self.report()[0]
        for run in (RUN_1, RUN_2):
            (self.project / "run-outputs" / run / "outcomes" / "unmatched-messages.json").unlink()
        report, rows = self.report()
        self.assertEqual(report, before)  # the run reports are not read
        self.assertEqual((rows[sha("ambiguous")]["received_date"], rows[sha("ambiguous")]["later_requests_excluded"]),
                         ("2041-03-10", 1))
        self.assertEqual((rows[sha("unknown")]["received_date"], rows[sha("unknown")]["later_requests_excluded"]),
                         (None, 0))  # no ledger time: unknown, nothing left out by date

    def test_a_re_tie_queued_by_a_later_run_keeps_the_trusted_date(self):
        message = sha("ambiguous")
        unmatched.append_link(self.project, message, "city", "req-b", "fictional reviewer")
        link_hash = unmatched.current_link_rows(self.project)[0][message]["line_sha256"]
        later = "run-c1-c"
        outcomes = self.project / "run-outputs" / later / "outcomes"
        outcomes.mkdir(parents=True, mode=0o700)
        with store.ledger(self.project / "processing-v1" / "ledger.sqlite") as con:
            tied = {"items": [{"request_id": "req-b", "original_sha256": message, "received_at": "2041-03-10"}]}
            run_report = unmatched.collect(con, tied, run_id=later)
        self.assertEqual(run_report["messages"], [])  # the later run's report omits the already-tied message
        (outcomes / "unmatched-messages.json").write_text(json.dumps(run_report))
        decision_id, created = unmatched.queue_relink(self.project, later, message, link_hash)
        self.assertTrue(created)
        before = self.tree()
        row = next(r for r in self.report()[0]["messages"] if r["decision_id"] == decision_id)
        self.assertEqual(self.tree(), before)
        ids = [c["request_id"] for c in row["candidates"]]
        self.assertEqual((row["decision"], row["source_run_id"], row["received_date"]), ("re-tie", later, "2041-03-10"))
        self.assertNotIn("req-b", ids)  # the request it replaces
        self.assertNotIn("req-late", ids)  # submitted after the message
        self.assertEqual(row["later_requests_excluded"], 1)

    def test_received_day_is_the_utc_day_of_a_valid_ledger_time_and_never_guessed(self):
        database = self.project / "processing-v1" / "ledger.sqlite"
        with store.ledger(database) as con:
            self.assertEqual(le.received_day(con, sha("clear")), "2041-03-10")
            self.assertIsNone(le.received_day(con, sha("unknown")))
            con.execute("UPDATE mail_messages SET received_at='2041-03-09T23:30:00-08:00' WHERE eml_sha256=?",
                        (sha("clear"),))
            self.assertEqual(le.received_day(con, sha("clear")), "2041-03-10")  # UTC day, as the register uses
            con.execute("UPDATE mail_messages SET received_at='2041-03-10 10:00' WHERE eml_sha256=?", (sha("clear"),))
            self.assertIsNone(le.received_day(con, sha("clear")))  # a naive time is never guessed

    def test_received_day_falls_back_to_a_unique_parent_then_the_occurrence_time(self):
        with store.ledger(self.project / "processing-v1" / "ledger.sqlite") as con:
            for label in ("attachment", "portal-file"):
                con.execute("INSERT INTO originals(sha256,bytes,mime_detected,role,scope,preservation_status,provenance_json) "
                            "VALUES(?,?,?,?,?,?,?)", (sha(label), 5, "application/pdf", "synthetic", "in_scope", "verified", "{}"))
            con.execute("INSERT INTO occurrences VALUES('o1',?,'mail','m',NULL,NULL,'t','{}')", (sha("newsletter"),))
            con.execute("INSERT INTO occurrences VALUES('o2',?,'attachment','p','o1','2041-04-01T00:00:00Z','t','{}')",
                        (sha("attachment"),))
            con.execute("INSERT INTO occurrences VALUES('o3',?,'portal','q',NULL,'2041-04-02T08:00:00Z','t','{}')",
                        (sha("portal-file"),))
            self.assertEqual(le.received_day(con, sha("attachment")), "2041-03-11")  # its one parent message's day
            self.assertEqual(le.received_day(con, sha("portal-file")), "2041-04-02")  # no mail, no parent: occurrence

    def test_registered_as_a_records_command(self):
        self.assertEqual(cli.COMMANDS["link-evidence"], ("outcomes.link_evidence", "main"))


if __name__ == "__main__":
    unittest.main()
