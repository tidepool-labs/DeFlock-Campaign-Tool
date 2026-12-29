"""Received-item classification and cited comparison projection (synthetic only)."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from campaign_tool.records import run_stages
from campaign_tool.records.extraction_ledger import ExtractionLedgerAdapter
from campaign_tool.records.ledger import store
from campaign_tool.records.outcomes import gap_proposals as gp, received_items as ri, response_items as rs
from tests.records import test_outcome_factsheets as _fs

FactSheetsTests = _fs.FactSheetsTests
del _fs

CALTRANS = ["Caltrans District 5\nWe have received your public records request.\n"
            "Caltrans is extending the response period. We are extending the determination period.\n"
            "We will respond to your request by November 30."]
ATASCADERO = ["Page %d scanned text, nothing actionable." % n for n in range(1, 26)]
ATASCADERO[2] = "The duplication fee is $12.00 for these pages."
SEARCH_UPDATE = "Our search for responsive records concerning audit logs is ongoing."
POLICY_DELIVERY = "The sharing policy is attached."


class DirectSearchUpdateTests(unittest.TestCase):
    def test_direct_and_acknowledged_updates_reach_item_review(self):
        request = {"agency_key": "a1", "ledger_request_id": "r1", "request_id": "FB-17",
                   "asked": "1. Audit logs\n2. Sharing policy"}
        ack = "We have received your request."
        for prefix in ("", ack + "\n", ack + " "):
            for sep in (" ", "\n"):
                with self.subTest(prefix=repr(prefix), separator=repr(sep)):
                    text = prefix + SEARCH_UPDATE + sep + POLICY_DELIVERY
                    kind, basis, candidates, diagnostics = ri.classify([(4, 1, "p4", text)])
                    quote = text.splitlines()[0] if prefix else SEARCH_UPDATE
                    self.assertEqual((kind, basis, diagnostics), ("response", {"page": 4, "quote": quote}, []))
                    self.assertEqual(candidates[-1]["quote"], SEARCH_UPDATE)
                    item = {"item_id": "a" * 64, "agency_id": "a1", "request_id": "r1",
                            "kind": kind, "kind_basis": basis}
                    report = rs.analyse({"requests": [request]}, {"items": [item]},
                                        {item["item_id"]: [(4, text)]}, run_id="fictional")
                    self.assertTrue(report["review_required"])
                    row, = report["requests"]
                    logs, policy = row["asks"]
                    self.assertEqual((logs["rating"], logs["evidence"]), ("missing", []))
                    self.assertEqual(policy["rating"], "answered")
                    self.assertEqual(policy["evidence"], [{"item_id": item["item_id"], "page": 4,
                                                           "quote": POLICY_DELIVERY}])

    def test_search_history_and_non_assertions_do_not_supply_candidates(self):
        cases = (
            "> " + SEARCH_UPDATE,
            f'“{SEARCH_UPDATE}”',
            "The original reply said: " + SEARCH_UPDATE,
            f"The previous reply said “\n{SEARCH_UPDATE}\n”",
            f"The previous reply said ‘\nIt's an earlier note.\n{SEARCH_UPDATE}\n’",
            f'The previous reply said "\nAn earlier note.\n\n{SEARCH_UPDATE}\n"',
            f"The previous reply stated:\n{SEARCH_UPDATE}",
            f"The previous reply stated:\n\nAn earlier note.\n{SEARCH_UPDATE}",
            f"The previous reply stated:\nAn earlier note.\n\n{SEARCH_UPDATE}",
            f"The previous reply stated:\nAn earlier note.\n\nCurrent update:\n{SEARCH_UPDATE}",
            f"The previous reply stated:\nAn earlier note.\n“Quoted detail.”\n\n{SEARCH_UPDATE}",
            f"The previous reply said\n\n{SEARCH_UPDATE}",
            f"In our earlier response, we wrote:\nAn earlier note.\n\n{SEARCH_UPDATE}",
            f"The previous reply stated:\n“An earlier note.\n\nCurrent update:\n{SEARCH_UPDATE}\n”",
            "Begin forwarded message:\n" + SEARCH_UPDATE,
            "Sharing policy",
            SEARCH_UPDATE.replace("is ongoing", "is not ongoing"),
            SEARCH_UPDATE.replace("is ongoing", "is not ongoing but our policy review is ongoing"),
            SEARCH_UPDATE.replace("is ongoing", "may be ongoing"),
            SEARCH_UPDATE.replace("is ongoing", "is ongoing only if we receive approval"),
            "We cannot say whether\n" + SEARCH_UPDATE,
            f"The previous reply stated: “An earlier note.” We cannot say whether\n{SEARCH_UPDATE}",
            f"The previous reply stated: “An earlier note.” We do not know if\n{SEARCH_UPDATE}",
            f"The previous reply stated: “An earlier question?” We cannot say whether\n{SEARCH_UPDATE}",
            f"The previous reply stated:\n“An earlier note.\nIt ended here.” We do not know if\n{SEARCH_UPDATE}",
            f"We cannot confirm whether “the earlier note is accurate”\n{SEARCH_UPDATE}",
            f"Please do not treat this as an update. The list is attached. {SEARCH_UPDATE}",
            f"It may be premature to conclude. The list is attached. {SEARCH_UPDATE}",
            f"A colleague reported the following update.\n{SEARCH_UPDATE}",
            f"The question was as follows. {SEARCH_UPDATE}",
            f"Attached below\n{SEARCH_UPDATE}",
            f"Refer to the example, e.g. {SEARCH_UPDATE}",
            f"\"An earlier note.\n\n{SEARCH_UPDATE}\n\"",
            f"The following is an excerpt.\n\n«An earlier note.\n\n{SEARCH_UPDATE}\n»",
            SEARCH_UPDATE.removesuffix(".") + "?",
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(ri.classify([(4, 1, "p4", text + "\n" + POLICY_DELIVERY)]),
                                 ("other", {"page": None, "quote": None}, [], []))

    def test_search_quote_spans_units_but_releases_after_closing(self):
        for opening in ("The previous reply “", "The previous reply:\n“", "The previous reply: “"):
            with self.subTest(opening=opening):
                units = [(3, 1, "p3", opening + "\nAn earlier note.\n\n"), (4, 2, "p4", SEARCH_UPDATE + "\n”")]
                self.assertEqual(ri.classify(units), ("other", {"page": None, "quote": None}, [], []))
                units.append((5, 3, "p5", SEARCH_UPDATE))
                kind, basis, candidates, diagnostics = ri.classify(units)
                self.assertEqual((kind, basis, diagnostics), ("response", {"page": 5, "quote": SEARCH_UPDATE}, []))
                self.assertEqual([c["page"] for c in candidates], [5])

    def test_search_context_distinguishes_open_from_finished_prefixes(self):
        for blocked, admitted in (
            ('“An earlier note.', '“An earlier note.”'),
            ('“An earlier note with ‘a detail’', '“An earlier note with ‘a detail’.”'),
            ('“An earlier note with ‘a detail”', '“An earlier note with ‘a detail’.”'),
            ('The previous reply stated:', 'Status update:'),
            ('A colleague said:', 'A colleague sent something else.'),
            ('A colleague said something else.', 'A colleague sent something else.'),
            ('A colleague wrote this message.', 'A colleague sent this message.'),
            ('This responds to your request.\nThe vendor wrote:', 'This responds to your request:'),
            ('According to the vendor,\n\n', 'Further to your previous request,\n\n'),
            ('A colleague said “Hello.”', 'A colleague sent “Hello.”'),
            ('The previous reply: An earlier note.', 'The previous reply: “An earlier note.”'),
            ('A colleague said\n\n', 'City Records Office\n\n'),
            ('You said:\n\n', 'Records update:\n\n'),
            ('The vendor\ntold us this today:', 'The vendor\nsent us this today:'),
            ('A colleague reports:', 'A colleague agrees:'),
            ('A colleague is writing:', 'A colleague is helping:'),
            ('A colleague claims,\n\n', 'For your colleague,\n\n'),
            ('Here is what they state\n\n', 'Here is what they need\n\n'),
            ('Please read this note:', 'Please keep this note:'),
            ('According\nto a colleague:', 'Addressed\nto a colleague:'),
            ('Here is the note as\nfollows\n\n', 'Here is the note as\npromised\n\n'),
            ('The previous\nreply:', 'The revised\nindex:'),
            ('The previous\nreply: An earlier note.', 'The previous\nrequest: an earlier note.'),
            ('A colleague reported an unrelated matter.', 'A colleague raised an unrelated matter.'),
            ('A colleague reported the following update.', 'A colleague raised an unrelated matter.'),
            ('The previous reply stated: “An earlier note.”', 'The previous reply: “An earlier note.”'),
            ('The previous reply:\nAn earlier note.\n“Quoted detail.”',
             'The previous reply:\n“We can not confirm”'),
            ('Begin forwarded message:\nThe enclosure is 12" wide.', 'The enclosure is 12" wide.'),
            ('Labelled "2026', 'Labelled "2026".'),
            ('We cannot say whether', 'We could not locate the index.'),
            ('We cannot confirm whether “the earlier note is accurate”',
             'The previous reply: “We do not know if” Here is our update:'),
            ('The previous reply: “An earlier note.” We cannot say whether',
             'We did not send this: “An earlier note.” Here is the update'),
            ('The previous reply stated: “An earlier note.” We do not know if',
             'No prior response: “An earlier note.” Here is the update'),
        ):
            for intro, expected in ((blocked, "other"), (admitted, "response")):
                for separate in (False, True):
                    with self.subTest(intro=intro, expected=expected, separate=separate):
                        body = SEARCH_UPDATE + "\n" + POLICY_DELIVERY
                        units = ([(3, 1, "p3", intro), (4, 2, "p4", body)] if separate
                                 else [(4, 1, "p4", intro + "\n" + body)])
                        kind, basis, candidates, diagnostics = ri.classify(units)
                        if expected == "response":
                            self.assertEqual((kind, basis, diagnostics), (expected, {"page": 4, "quote": SEARCH_UPDATE}, []))
                            self.assertEqual([(c["page"], c["quote"]) for c in candidates], [(4, SEARCH_UPDATE)])
                        else:
                            self.assertEqual((kind, basis, candidates, diagnostics),
                                             (expected, {"page": None, "quote": None}, [], []))

    def test_search_update_after_a_plain_sentence_or_at_a_new_paragraph(self):
        for prefix in ("The index is attached. ", "The index is attached.\n",
                       "Enclosure index\n\n", "We may need more time.\n\n"):
            with self.subTest(prefix=prefix):
                text = prefix + SEARCH_UPDATE + "\n" + POLICY_DELIVERY
                kind, basis, candidates, diagnostics = ri.classify([(4, 1, "p4", text)])
                self.assertEqual((kind, basis, diagnostics), ("response", {"page": 4, "quote": SEARCH_UPDATE}, []))
                self.assertEqual([c["quote"] for c in candidates], [SEARCH_UPDATE])

    def test_search_update_does_not_override_specific_kinds_or_conflicts(self):
        notices = {"denial": "We deny your request.", "fee": "The duplication fee is $5.",
                   "extension": "We invoke an extension.", "records": "Enclosed are responsive records."}
        for expected, notice in notices.items():
            with self.subTest(kind=expected):
                kind, basis, candidates, diagnostics = ri.classify([(4, 1, "p4", SEARCH_UPDATE + "\n" + notice)])
                self.assertEqual((kind, basis, diagnostics), (expected, {"page": 4, "quote": notice}, []))
                self.assertEqual({c["kind"] for c in candidates}, {"response", expected})
        text = "\n".join((SEARCH_UPDATE, notices["denial"], notices["fee"]))
        kind, basis, _, diagnostics = ri.classify([(4, 1, "p4", text)])
        self.assertEqual((kind, basis, diagnostics),
                         ("other", {"page": None, "quote": None}, ["mixed_kind_candidates"]))

    def test_ambiguous_search_does_not_disable_existing_receipt_cue(self):
        ack = "We have received your request."
        text = f'The earlier reply stated: “An earlier note.\n{SEARCH_UPDATE}\n”\n\n{ack}'
        kind, basis, candidates, diagnostics = ri.classify([(4, 1, "p4", text)])
        self.assertEqual((kind, basis, diagnostics), ("response", {"page": 4, "quote": ack}, []))
        self.assertEqual([c["quote"] for c in candidates], [ack])


class ReceivedItemsTests(unittest.TestCase):
    # Reuse the producer-shaped synthetic document/extraction helpers without their tests.
    private, document, enroll, tree = (FactSheetsTests.private, FactSheetsTests.document,
                                       FactSheetsTests.enroll, FactSheetsTests.tree)

    def setUp(self):
        # Own the workspace parents so cleanup cannot race a parallel test process.
        root = self.enterContext(tempfile.TemporaryDirectory(prefix="received-items-"))
        workspaces = Path(root) / "test-workspaces"
        workspaces.mkdir(mode=0o700)
        self.temp = tempfile.TemporaryDirectory(prefix="received-", dir=workspaces)
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.processing = self.project / "processing-v1"
        self.processing.mkdir(mode=0o700)
        self.database = self.processing / "ledger.sqlite"
        store.initialize(self.database)
        self.evidence = self.processing / "artifacts" / "evidence"
        self.evidence.parent.mkdir(mode=0o700)
        self.adapter = ExtractionLedgerAdapter(database=self.database, evidence_root=self.evidence)
        self.serial = 0
        with store.ledger(self.database) as con:
            con.execute("INSERT INTO runs VALUES('fixture','fixture','2041-01-01',NULL,'fixture',NULL,NULL,NULL,'fixture','{}')")
            for name in ("caltrans", "atascadero", "other"):
                con.execute("INSERT INTO agencies VALUES(?,?,NULL,NULL)", (name, name.title()))
            con.commit()
        portal = self.project / "portal-queue-v1"
        portal.mkdir(mode=0o700)
        with contextlib.closing(sqlite3.connect(portal / "portal.sqlite")) as con, con:
            con.execute("CREATE TABLE portal_items(id TEXT)")

    def collect(self, comparison=None):
        with run_stages.snapshot_ro(self.database) as con:
            return ri.collect(con, self.processing, comparison, run_id="test-run")

    def item(self, report, sha):
        return next(i for i in report["items"] if i["original_sha256"] == sha)

    def mail(self, sha, received_at):
        with store.ledger(self.database) as con:
            con.execute("INSERT INTO mail_messages VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("m-" + sha[:8], "acct", "INBOX", 1, self.serial, "<x@example.test>", sha, "{}",
                         received_at, "verified"))
            con.commit()

    def stage(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = run_stages.main(["outputs", "--project", str(self.project), "--run-id", "test-run"])
        return code, json.loads(stdout.getvalue())

    def artifact(self):
        return self.project / "run-outputs" / "test-run" / "outcomes" / "received-items.json"

    def test_caltrans_and_atascadero_classified_with_quote_page_and_deadline(self):
        cal, _ = self.document(CALTRANS, "caltrans")
        ata, _ = self.document(ATASCADERO, "atascadero")
        self.mail(cal, "2026-11-02T10:00:00-08:00")
        report = self.collect()
        c, a = self.item(report, cal), self.item(report, ata)
        self.assertEqual((c["kind"], c["kind_basis"]["page"], c["agency_id"]), ("extension", 1, "caltrans"))
        self.assertEqual(c["kind_basis"]["quote"], "Caltrans is extending the response period. We are extending the determination period.")
        self.assertIn(c["kind_basis"]["quote"], CALTRANS[0])
        self.assertEqual(c["kit_equivalent"], "extension")
        self.assertEqual([d["date"] for d in c["deadlines"]], ["2026-11-30"])
        self.assertEqual((c["deadlines"][0]["page"], c["deadlines"][0]["year_inferred"]), (1, True))
        self.assertEqual(c["received_at"], "2026-11-02T18:00:00Z")
        self.assertEqual((a["kind"], a["kind_basis"]["page"]), ("fee", 3))
        self.assertEqual(a["deadlines"], [])
        for item in (c, a):
            self.assertTrue(item["review_required"] and not item["legal_conclusion"])
            self.assertEqual(item["decision_source"], "rules")
            self.assertEqual(item["findings"], [])
            self.assertEqual(item["comparison_status"], "unresolved")
        self.assertEqual(c["item_id"], ri.item_id(cal))

    def test_all_kinds_and_non_actions_stay_other(self):
        cases = {"response": "We acknowledge receipt of your request.", "denial": "We deny your request.",
                 "records": "Enclosed are responsive records.", "extension": "We invoke an extension.",
                 "fee": "The estimated duplication cost is $4.00."}
        docs = {k: self.document([v], "other")[0] for k, v in cases.items()}
        title = self.document(["Automated License Plate Reader Policy\nSection 1 text"], "other")[0]
        noise = {name: self.document([text], "other")[0] for name, text in {
            "negated": "We do not deny your request.", "question": "Will you deny your request?",
            "history": "Thanks.\n-----Original Message-----\nWe deny your request.",
            "quoted": "> We deny your request.", "bare": "The vendor annual fee is $27,000 in the contract.",
            "asking": "Please provide the responsive records and waive any fee."}.items()}
        report = self.collect()
        for kind, sha in docs.items():
            self.assertEqual(self.item(report, sha)["kind"], kind)
            basis = self.item(report, sha)["kind_basis"]
            self.assertEqual(basis["page"], 1)
            self.assertEqual(basis["quote"], cases[kind])
        self.assertEqual(self.item(report, title)["kind"], "records")
        for name, sha in noise.items():
            item = self.item(report, sha)
            self.assertEqual((item["kind"], item["kind_basis"]), ("other", {"page": None, "quote": None}), name)

    def test_additional_days_extension_notice_including_a_broken_line(self):
        # Shape of a scanned county notice: the sentence breaks before "additional", and the date follows.
        broken = ["Re: Public Records Act Request - Acknowledgment and Notice of Extension\n"
                  "Pursuant to Government Code section 7922.535(b) and (c)(3), the Office requires an\n"
                  "additional 14 calendar days to make its determination regarding your request.\n"
                  "We anticipate providing our determination on or before October 30, 2026."]
        whole = ["The Department requires an additional 14 calendar days to respond."]
        noise = {"asking": "Please explain why you need an additional 14 calendar days to make its determination?",
                 "negated": "The City does not need an additional 14 days to respond.",
                 "negated_broken": "The Office does not require an\n"
                                   "additional 14 calendar days to make its determination regarding your request.",
                 "negated_before_break": "The Office does not\n"
                                         "require an additional 14 calendar days to respond.",
                 "same_count_unrelated": "The Office requires an additional 14 days of logs for the audit.",
                 "ours": "Please provide the determination required by Government Code section 7922.535.",
                 "other_count": "The Office requires an additional 30 days of logs."}
        b, w = self.document(broken, "other")[0], self.document(whole, "other")[0]
        noisy = {k: self.document([v], "other")[0] for k, v in noise.items()}
        report = self.collect()
        item = self.item(report, b)
        self.assertEqual((item["kind"], item["kind_basis"]["page"]), ("extension", 1))
        self.assertEqual(item["kind_basis"]["quote"],
                         "additional 14 calendar days to make its determination regarding your request.")
        self.assertEqual([d["date"] for d in item["deadlines"]], ["2026-10-30"])
        self.assertEqual(self.item(report, w)["kind"], "extension")
        for name, sha in noisy.items():
            self.assertEqual(self.item(report, sha)["kind"], "other", name)

    def test_mixed_specific_kinds_and_generic_ack_precedence(self):
        mixed = self.document(["We deny your request in part.\nWe deny your request.\nThe duplication fee is $5."], "other")[0]
        ack = self.document(["We have received your request.\nWe invoke an extension."], "other")[0]
        report = self.collect()
        item = self.item(report, mixed)
        self.assertEqual(item["kind"], "other")
        self.assertIn("mixed_kind_candidates", item["diagnostics"])
        self.assertEqual({c["kind"] for c in item["candidates"]}, {"denial", "fee"})
        self.assertEqual(self.item(report, ack)["kind"], "extension")

    def test_unpaginated_and_missing_extraction_preserved_as_other(self):
        unpaged = self.document(["We deny your request."], "other", locator={"line": 1})[0]
        with store.ledger(self.database) as con:  # admitted original with no extraction at all
            con.execute("INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("a" * 64, 1, None, None, "agency_original", "in_scope", "/x", "pending", None, "{}"))
            con.commit()
        report = self.collect()
        item = self.item(report, unpaged)
        self.assertEqual((item["kind"], item["kind_basis"]["page"]), ("other", None))
        self.assertIn("page_locator_unavailable", item["diagnostics"])
        missing = self.item(report, "a" * 64)
        self.assertEqual(missing["kind"], "other")
        self.assertIn("current_extraction_unavailable", missing["diagnostics"])
        self.assertIn("received_at_unavailable", missing["diagnostics"])

    def test_unpaginated_mail_body_is_not_given_an_invented_page(self):
        # Live Caltrans mail shape: one HTML block, locator {"mime","part"}, no page number.
        body = ("<div>Caltrans is exercising its authority under Government Code section 7922.535 "
                "to extend the time. You will receive a response no later than November 30, 2026</div>")
        sha, _ = self.document([body], "caltrans", locator={"mime": "text/html", "part": "1"})
        item = self.item(self.collect(), sha)
        self.assertEqual((item["kind"], item["kind_basis"]), ("other", {"page": None, "quote": None}))
        self.assertIn("page_locator_unavailable", item["diagnostics"])
        self.assertEqual(item["deadlines"], [])

    def test_admission_that_cannot_be_resolved_omits_the_original_unread(self):
        sha, _ = self.document(CALTRANS, "caltrans")
        with patch.object(ri.store, "effective_original", side_effect=ValueError("bad_binding")), \
                patch.object(ri, "_current_units", side_effect=AssertionError("text was read")):
            report = self.collect()
        self.assertEqual(report["items"], [])
        self.assertIn("effective_original_unavailable", report["diagnostics"])

    def test_reply_and_forward_history_never_yields_a_deadline(self):
        history = "Thanks.\n-----Original Message-----\nWe will respond by November 30, 2026."
        self.assertEqual(ri.deadlines([(1, 1, "u1", history)], None), [])
        # The block runs on into later units of the same message.
        spanning = [(1, 1, "u1", "Thanks.\nOn Mon, Nov 2, 2026 at 9:00 AM Clerk <c@example.test> wrote:"),
                    (2, 2, "u2", "We will respond by November 30, 2026.")]
        self.assertEqual(ri.deadlines(spanning, None), [])
        current = [(1, 1, "u1", "We will respond by November 30, 2026.\n-----Original Message-----\n"
                                "We will respond by December 5, 2026.")]
        self.assertEqual([d["date"] for d in ri.deadlines(current, None)], ["2026-11-30"])

    def test_ambiguous_page_evidence_is_refused_not_first_unit(self):
        def unit(uid, text):
            return {"page": 1, "ordinal": 1, "unit_id": uid, "text": text, "text_sha256": "t", "payload_sha256": "p"}
        digest = "b" * 64
        entry = {"source_id": digest, "locator": "page 1"}
        one = {digest: {"units": [unit("u1", "Only line")]}}
        two = {digest: {"units": [unit("u1", "First line"), unit("u2", "Second line")]}}
        self.assertEqual(ri._resolve_evidence(entry, one)[2], "Only line")
        self.assertIsNone(ri._resolve_evidence(entry, two))

    def test_policy_ref_only_from_a_uniquely_established_policy_source(self):
        policy, _ = self.document(["Retention Policy\nRecords are kept 30 days."], "caltrans")
        minutes, _ = self.document(["Council Minutes\nPublic comment was heard."], "caltrans")
        rows = [self.row("caltrans", policy, "page 1", field="retention"),
                self.row("caltrans", minutes, "page 1", field="public_comment"),
                self.row("caltrans", policy, "page 1", field="access_logs"),
                self.row("caltrans", minutes, "page 1", field="safeguards")]
        rows[0]["evidence"].append({"source_id": minutes, "locator": "page 1"})  # two sources: not unique
        rows.append(self.row("caltrans", policy, "page 1", field="audit_process"))
        report = self.collect(self.comparison(rows))
        refs = {f["comparison_ref"]["field"]: f["policy_ref"]
                for i in report["items"] for f in i["findings"]}
        self.assertEqual(refs["audit_process"]["document_sha256"], policy)
        for field in ("public_comment", "access_logs", "safeguards", "retention"):
            self.assertNotIn(field, refs, field)
        for i in report["items"]:
            self.assertIn("policy_source_unestablished", i["diagnostics"])
            self.assertNotEqual(i["comparison_status"], "mapped")
        self.assertIn("policy_source_unestablished", report["diagnostics"])

    def occurrence(self, subject, oid, kind, method):
        with store.ledger(self.database) as con:
            con.execute("INSERT INTO occurrences VALUES(?,?,?,?,?,?,?,?)", (oid, subject, kind, "synthetic", None, None, method, "{}"))
            con.commit()

    def verified_mail(self, subject, internaldate, *, parent=None, tamper=False, elsewhere=False, folder="INBOX",
                      received_at=None):
        """A canonical mail row (received_at NULL unless given) plus its verified occurrence and receipt copy, with the
        occurrence's source_ref naming the row's mailbox the way original_store writes it (AGE-894)."""
        root = self.processing / "intake" / "verification-receipts"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        raw = json.dumps({"internaldate": internaldate, "uid": self.serial}).encode()
        digest = hashlib.sha256(raw).hexdigest()
        path = root / digest
        path.write_bytes(raw + (b" " if tamper else b""))
        os.chmod(path, 0o400)
        evidence = {"receipt_sha256": digest, "verification_receipt_path": str(path) + ("x" if elsewhere else "")}
        oid = "m-" + subject[:8] + ("" if folder == "INBOX" else "-" + folder)
        with store.ledger(self.database) as con:
            if parent is None:
                self.serial += 1
                source = json.dumps({"account": "acct", "folder": folder, "uidvalidity": 1, "uid": self.serial,
                                     "mime_path": None}, sort_keys=True, separators=(",", ":"))
                con.execute("INSERT INTO mail_messages VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (oid, "acct", folder, 1, self.serial, None, subject, "{}", received_at, "verified"))
                con.execute("INSERT INTO occurrences VALUES(?,?,?,?,?,?,?,?)",
                            (oid, subject, "mail", source, None, "2026-12-08T20:00:00+00:00", "verified_mail_export",
                             json.dumps(evidence)))
            else:
                con.execute("INSERT INTO occurrences VALUES(?,?,?,?,?,?,?,?)",
                            ("a-" + subject[:8], subject, "attachment", "synthetic", "m-" + parent[:8],
                             "2026-12-08T20:00:00+00:00", "verified_mail_export", json.dumps(evidence)))
            con.commit()

    def test_imap_internaldate_from_the_verified_receipt_not_the_acquisition_time(self):
        # AGE-894: the live exporter writes IMAP INTERNALDATE, so every canonical mail row has received_at NULL.
        cal, _ = self.document(CALTRANS, "caltrans")
        self.verified_mail(cal, "02-Nov-2026 10:00:00 -0800")
        child, _ = self.document(["Encroachment permit, nothing actionable."], "caltrans")
        self.verified_mail(child, "02-Nov-2026 10:00:00 -0800", parent=cal)
        iso, _ = self.document(["Encroachment permit, page one."], "caltrans")
        self.verified_mail(iso, "2026-11-03T09:30:00Z")
        changed, _ = self.document(["Encroachment permit, changed receipt."], "caltrans")
        self.verified_mail(changed, "02-Nov-2026 10:00:00 -0800", tamper=True)
        moved, _ = self.document(["Encroachment permit, receipt elsewhere."], "caltrans")
        self.verified_mail(moved, "02-Nov-2026 10:00:00 -0800", elsewhere=True)
        undated, _ = self.document(["Encroachment permit, no declared time."], "caltrans")
        self.verified_mail(undated, None)
        report = self.collect()
        got = {s: (self.item(report, s)["received_at"], self.item(report, s)["received_at_source"])
               for s in (cal, child, iso, changed, moved, undated)}
        self.assertEqual(got[cal], ("2026-11-02T18:00:00Z", "mail_received_at"))
        self.assertEqual(got[child], ("2026-11-02T18:00:00Z", "parent_mail_received_at"))
        self.assertEqual(got[iso], ("2026-11-03T09:30:00Z", "mail_received_at"))
        for s in (changed, moved, undated):  # unverifiable or undated: the acquisition time, never a guess
            self.assertEqual(got[s], ("2026-12-08T20:00:00Z", "occurrence_acquired_at"))
        # The stated deadline's year is inferred from the agency's mail time, as for a dated canonical row.
        self.assertEqual([d["date"] for d in self.item(report, cal)["deadlines"]], ["2026-11-30"])
        with store.ledger(self.database) as con:  # the canonical rows are never rewritten
            self.assertEqual({r[0] for r in con.execute("SELECT received_at FROM mail_messages")}, {None})
        # The tie evidence reads the same day (link_evidence.received_day); without the project only canonical rows count.
        from campaign_tool.records.outcomes import link_evidence
        with run_stages.snapshot_ro(self.database) as con:
            times = ri.mail_received_times(con, self.processing)
            self.assertEqual(set(times), {cal, iso})
            self.assertEqual(link_evidence.received_day(con, child, times), "2026-11-02")
            self.assertEqual(link_evidence.received_day(con, child), "2026-12-08")
            self.assertEqual(ri.mail_received_times(con), {})

    def test_an_undated_occurrence_keeps_its_own_receipt_time_beside_a_dated_one(self):
        # AGE-894 review: the same message bytes in two mailbox occurrences. The later one has an ISO canonical time,
        # the earlier one only its IMAP receipt; the earlier verified time still counts, and earliest wins. The dated
        # row's own receipt (another time) is never read in place of its canonical time.
        cal, _ = self.document(CALTRANS, "caltrans")
        self.verified_mail(cal, "04-Nov-2026 09:00:00 +0000", folder="Archive", received_at="2026-11-05T09:00:00Z")
        self.verified_mail(cal, "01-Nov-2026 10:00:00 -0700")
        report = self.collect()
        self.assertEqual((self.item(report, cal)["received_at"], self.item(report, cal)["received_at_source"]),
                         ("2026-11-01T17:00:00Z", "mail_received_at"))
        from campaign_tool.records.outcomes import link_evidence
        with run_stages.snapshot_ro(self.database) as con:
            times = ri.mail_received_times(con, self.processing)
            self.assertEqual(sorted(t.isoformat() for t in times[cal]),
                             ["2026-11-01T17:00:00+00:00", "2026-11-05T09:00:00+00:00"])
            self.assertEqual(link_evidence.received_day(con, cal, times), "2026-11-01")
            self.assertEqual([t.isoformat() for t in ri.mail_received_times(con)[cal]], ["2026-11-05T09:00:00+00:00"])

    def test_release_provenance_from_portal_or_document_drop_never_mail(self):
        # AGE-743: provenance only, from occurrence rows; the classification and every other field are unchanged.
        legacy, _ = self.document(["Encroachment permit, nothing actionable."], "caltrans")
        portal, _ = self.document(["Encroachment permit, nothing actionable.", "Second page."], "caltrans")
        self.occurrence(portal, "p-" + portal[:8], "portal", "portal-wp1-pending-1")
        dropped, _ = self.document(["Encroachment permit, nothing actionable.", "Page two.", "Page three."], "caltrans")
        self.occurrence(dropped, "d-" + dropped[:8], "local", "verified_local_document_drop")
        mailed, _ = self.document(["Encroachment permit, nothing actionable.", "Two.", "Three.", "Four."], "caltrans")
        self.occurrence(mailed, "d-" + mailed[:8], "local", "verified_local_document_drop")
        self.occurrence(mailed, "a-" + mailed[:8], "attachment", "verified_mail_export")
        report = self.collect()
        got = {sha: self.item(report, sha)["release_acquired"] for sha in (legacy, portal, dropped, mailed)}
        self.assertEqual(got, {legacy: False, portal: True, dropped: True, mailed: False})
        self.assertEqual({self.item(report, sha)["kind"] for sha in got}, {"other"})
        self.assertFalse(ri.release_acquired([]))

    def test_inventory_identity_exclusion_and_ambiguous_joins(self):
        kept, _ = self.document(["We deny your request."], "caltrans")
        excluded, _ = self.document(["We deny your request."], "caltrans", scope="out_of_scope")
        both, _ = self.document(["We deny your request."], "caltrans")
        with store.ledger(self.database) as con:
            con.execute("INSERT INTO joins VALUES('second',?,?,?,?,?,?,?)", (both, "atascadero", None, "fixture", "{}", "typed", None))
            con.commit()
        report = self.collect()
        shas = [i["original_sha256"] for i in report["items"]]
        self.assertIn(kept, shas)
        self.assertNotIn(excluded, shas)
        self.assertEqual(len(shas), len(set(shas)))
        item = self.item(report, both)
        self.assertIsNone(item["agency_id"])
        self.assertIn("ambiguous_agency_attribution", item["diagnostics"])
        self.assertEqual(self.item(report, kept)["item_id"], ri.item_id(kept))

    def comparison(self, rows):
        return {"schema": ri.COMPARISON_SCHEMA, "run_id": "test-run", "rows": rows}

    def row(self, agency, source, locator, field="usage_policy_published", status="gap", **extra):
        return {"agency_id": agency, "field": field, "status": status, "reason": "documentary_criterion_discrepancy",
                "expected": "Written policy publicly available.", "needs_attorney_review": True,
                "citation": {"label": "Civ. Code § 1798.90.51(b)", "url": "https://example.test/x", "baseline": "draft"},
                "evidence": [{"source_id": source, "locator": locator}], **extra}

    def test_comparison_projection_exact_rating_and_only_resolvable_rows(self):
        policy, _ = self.document(["Policy Title Line\nWe publish this policy online."], "caltrans")
        other, _ = self.document(["We deny your request."], "atascadero")
        rows = [self.row("caltrans", policy, "page 1"),
                self.row("caltrans", "sha256:" + policy, "page 1", field="retention", status="unknown"),
                self.row("atascadero", policy, "page 1", field="custodian"),      # other agency: never sprayed
                self.row("caltrans", "doc-alias", "section 4"),                   # unresolved alias
                self.row("caltrans", policy, "page 1", field="retention_practice"),  # no separate policy citation
                self.row("caltrans", policy, "page 9", field="safeguards"),       # page not extracted
                self.row("caltrans", policy, "page 1", field="cpra_response_deadline", status="meets")]
        report = self.collect(self.comparison(rows))
        item = self.item(report, policy)
        self.assertEqual({f["comparison_ref"]["field"]: f["rating"] for f in item["findings"]},
                         {"usage_policy_published": "gap", "retention": "unknown", "cpra_response_deadline": "meets"})
        for finding in item["findings"]:
            self.assertEqual((finding["page"], finding["quote"]), (1, "Policy Title Line"))
            self.assertTrue(finding["needs_attorney_review"] and not finding["legal_conclusion"])
            self.assertEqual(finding["law_package_status"], "draft")
            self.assertEqual(finding["rule_ref"]["label"], "Civ. Code § 1798.90.51(b)")
        by_field = {f["comparison_ref"]["field"]: f for f in item["findings"]}
        self.assertEqual(by_field["usage_policy_published"]["policy_ref"]["document_sha256"], policy)
        self.assertIsNone(by_field["cpra_response_deadline"]["policy_ref"])
        self.assertEqual(self.item(report, other)["findings"], [])
        self.assertEqual(item["comparison_status"], "partial")
        self.assertTrue({"comparison_evidence_unresolved", "practice_policy_citation_missing"} <= set(report["diagnostics"]))

    def test_malformed_comparison_rows_keep_output_and_mark_affected_coverage_partial(self):
        cal, _ = self.document(CALTRANS, "caltrans")
        ata, _ = self.document(ATASCADERO, "atascadero")
        cal_row = self.row("caltrans", cal, "page 1", field="cpra_response_deadline")
        ata_row = self.row("atascadero", ata, "page 3", field="cpra_response_deadline")
        cases = (
            ("missing-field", dict(cal_row, field=None, evidence=[]), "mapped"),
            ("cited-null-field", dict(cal_row, field=None), "mapped"),
            ("unhashable-agency", dict(cal_row, agency_id=[]), "partial"),
            ("non-object", None, "partial"),
        )
        for run_id, malformed, other_status in cases:
            with self.subTest(run_id=run_id):
                run_dir = self.project / "run-outputs" / run_id
                run_dir.mkdir(parents=True, mode=0o700)
                source = run_dir / "comparison.json"
                source.write_text(json.dumps(dict(self.comparison([malformed, cal_row, ata_row]), run_id=run_id)))
                source.chmod(0o600)
                report = ri.write_run_received_items(self.project, run_id)
                artifact = run_dir / "outcomes" / "received-items.json"
                self.assertEqual(json.loads(artifact.read_text()), report)
                self.assertEqual(report["diagnostics"].count("comparison_row_invalid"), 1)
                for sha, status, index in ((cal, "partial", 1), (ata, other_status, 2)):
                    item = self.item(report, sha)
                    self.assertEqual(item["comparison_status"], status)
                    self.assertEqual([f["comparison_ref"]["row_index"] for f in item["findings"]], [index])

    def test_stage_artifact_modes_replay_conflict_and_no_coordinator_input(self):
        doc, _ = self.document(CALTRANS, "caltrans")
        (self.processing / "runs").mkdir(mode=0o700)
        (self.processing / "runs" / "extract-test-run.json").write_text(json.dumps(
            {"schema": "records-extract-outcomes-v1", "run_id": "test-run", "documents": []}))
        before = self.tree()
        with patch.object(socket.socket, "connect", side_effect=AssertionError("network")):
            code, result = self.stage()
        self.assertEqual((code, result["status"]), (0, "ok"))
        path = self.artifact()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        report = json.loads(path.read_text())
        self.assertEqual(report["schema"], "records-received-item-v1")
        self.assertEqual(len(report["comparison_sha256"]), 64)
        self.assertEqual(report["items"][0]["original_sha256"], doc)
        self.assertEqual(report["items"][0]["kind"], "extension")
        self.assertTrue(all(f["rating"] == "unknown" for i in report["items"] for f in i["findings"]))
        self.assertEqual(report["items"][0]["comparison_status"], "unresolved")
        self.assertEqual(self.tree(), before)
        inode = path.stat().st_ino
        self.assertEqual(self.stage()[0], 0)
        self.assertEqual(path.stat().st_ino, inode)
        os.chmod(path, 0o600)
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        code, result = self.stage()
        self.assertEqual(code, 1)
        self.assertEqual(result["error_code"], "OUTPUTS_WRITE_FAILED")
        self.assertEqual(path.read_bytes(), original + b" ")

    def test_an_outcome_file_that_is_there_already_is_refused_in_the_words_of_its_writer(self):
        self.document(CALTRANS, "caltrans")
        out = self.artifact().parent
        out.mkdir(parents=True, mode=0o700)
        ri.write_run_received_items(self.project, "test-run")
        (out.parent / "CURRENT-REQUEST-REGISTER.json").write_text(json.dumps({"requests": [
            {"agency_key": "caltrans", "request_id": "S-1", "ledger_request_id": "r1", "asked": "Audit logs"}]}))
        gone, ratings, gaps = "RECEIVED_ITEMS_UNAVAILABLE", "response_items_run_already_exists", "gap_proposals_run_already_exists"
        now = datetime(2026, 11, 5, tzinfo=timezone.utc)
        writers = (  # name, writer, then the word (and the word below it) for: other text, a second link, readable by others, turned up
            ("gap-proposals.json", lambda: gp.write_run_gap_proposals(self.project, "test-run", now=now),
             (gaps, None), (gaps, None), None, None),
            ("response-items.json", lambda: rs.write_run_response_items(self.project, "test-run"),
             (ratings, ratings), (ratings, ratings), (ratings, ratings), (ratings, ratings)),
            ("received-items.json", lambda: ri.write_run_received_items(self.project, "test-run"),
             (gone, "artifact_hash_mismatch"), (gone, "received_items_existing_output"),
             (gone, "private_artifact_bound"), (gone, "received_items_existing_output")))
        real = os.fsync
        for name, write, other_text, second_link, readable, turned_up in writers:
            path, temporary, link = out / name, out / ("." + name + ".tmp"), out / "second"
            path.unlink(missing_ok=True)
            write()
            good = path.read_bytes()

            def refused(word, kept):
                with self.assertRaises(OSError) as caught:
                    write()
                self.assertEqual((str(caught.exception), caught.exception.__cause__ and str(caught.exception.__cause__)), word)
                self.assertEqual(path.read_bytes(), kept)
                self.assertFalse(temporary.exists())
            with self.subTest(name, there="other text"):
                path.write_bytes(good[:-2] + b" \n")
                refused(other_text, good[:-2] + b" \n")
                path.write_bytes(good)
            with self.subTest(name, there="a second link"):
                os.link(path, link)
                refused(second_link, good)
                link.unlink()
            with self.subTest(name, there="readable by others"):
                path.chmod(0o644)
                refused(readable, good) if readable else write()
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

            def sync(fd):  # another writer puts its file in place while ours is being written
                real(fd)
                path.write_bytes(b"theirs")
            with self.subTest(name, there="turned up"), patch.object(os, "fsync", sync):
                path.unlink()
                refused(turned_up, b"theirs") if turned_up else write()
            path.unlink()
            with self.subTest(name, there="a left temporary file"):
                temporary.write_bytes(b"left")
                with self.assertRaises(FileExistsError):
                    write()
                self.assertEqual((path.exists(), temporary.read_bytes()), (False, b"left"))
                temporary.unlink()
            with self.subTest(name, there="a full disk"), patch.object(os, "fsync", side_effect=OSError(28, "full")):
                with self.assertRaises(OSError):
                    write()
                self.assertEqual((path.exists(), temporary.exists()), (False, False))
            write()
            self.assertEqual((path.read_bytes(), stat.S_IMODE(path.stat().st_mode)), (good, 0o600))

    def test_law_package_status_is_loaded_once_and_written_fail_closed(self):
        from campaign_tool import law
        package = law.load_package("us-ca")
        original_disclaimer = (
            "Private documentary screening; REVIEW REQUIRED, not a legal conclusion. The us-ca law "
            "package is draft and unreviewed. A rating is the existing comparison row status and "
            "never a finding of compliance or violation. Not for publication.")
        policy, _ = self.document(["Retention Policy\nRecords are kept 30 days."], "caltrans")
        base = self.project / "law-fixture"
        target = base / "us-ca" / "package.json"
        target.parent.mkdir(parents=True)
        cases = ("reviewed", "draft", "missing", "bogus", None, ["reviewed"], "malformed", "unreadable")
        for index, status in enumerate(cases):
            with self.subTest(status=status):
                fixture = dict(package, status=status, reviewed_by=["Synthetic Reviewer"], reviewed_at="2041-01-01")
                target.write_text("{" if status == "malformed" else json.dumps(fixture))
                if status == "missing":
                    target.unlink()
                run_id = "law-" + str(index)
                run = self.project / "run-outputs" / run_id
                run.mkdir(parents=True)
                comparison = self.comparison([self.row("caltrans", policy, "page 1", field=field)
                                              for field in ("retention", "audit_process")])
                comparison["run_id"] = run_id
                comparison_path = run / "comparison.json"
                comparison_path.write_text(json.dumps(comparison))
                comparison_bytes = comparison_path.read_bytes()
                failure = PermissionError("fixture") if status == "unreadable" else None
                with patch.object(law, "JURISDICTIONS", base), patch.object(
                        law, "load_package", wraps=law.load_package, side_effect=failure) as load:
                    report = ri.write_run_received_items(self.project, run_id)
                load.assert_called_once_with("us-ca")
                self.assertEqual(json.loads((run / "outcomes" / "received-items.json").read_text()), report)
                self.assertEqual(comparison_path.read_bytes(), comparison_bytes)
                expected = status if status in ("draft", "reviewed") else "draft"
                self.assertEqual("law_package_status_unreadable" in report["diagnostics"], status not in ("draft", "reviewed"))
                findings = report["items"][0]["findings"]
                self.assertEqual(len(findings), 2)
                for entry in [report, *findings]:
                    self.assertEqual(entry["law_package_status"], expected)
                    self.assertIs(entry["review_required"], True)
                    self.assertIs(entry["legal_conclusion"], False)
                    if expected == "draft":
                        self.assertEqual(entry["disclaimer"].encode(), original_disclaimer.encode())
                    else:
                        self.assertIn("REVIEW REQUIRED, not a legal conclusion.", entry["disclaimer"])
                        self.assertNotIn("draft and unreviewed", entry["disclaimer"])

    def test_offroot_current_unit_is_an_unread_item_gap_not_a_writer_failure(self):
        offroot, _ = self.document(CALTRANS + ["Retention Policy"], "caltrans")
        normal, _ = self.document([ATASCADERO[2]], "atascadero")
        self.mail(offroot, "2026-11-02T10:00:00-08:00")
        with store.ledger(self.database) as con:
            # The first unit has actionable text; a later off-root unit must discard it too.
            unit = con.execute("SELECT id,derived_path FROM units WHERE original_sha256=? "
                               "AND legacy_ordinal=2", (offroot,)).fetchone()
            expected_path = Path(unit["derived_path"])
            offroot_path = self.project / "retained-units" / expected_path.name
            self.private(offroot_path, expected_path.read_bytes())
            con.execute("UPDATE units SET derived_path=? WHERE id=?", (str(offroot_path), unit["id"]))
            con.commit()
        comparison = self.comparison([
            self.row("caltrans", offroot, "page 1", field="cpra_response_deadline"),
            self.row("atascadero", normal, "page 1", field="cpra_response_deadline")])
        self.private(self.project / "run-outputs" / "test-run" / "comparison.json",
                     json.dumps(comparison).encode())
        before = self.tree()
        read_pinned = ri.read_pinned

        def guarded_read(path, digest, limit):
            self.assertNotIn(Path(path), (offroot_path, expected_path))
            return read_pinned(path, digest, limit)

        with patch.object(ri, "read_pinned", side_effect=guarded_read):
            report = ri.write_run_received_items(self.project, "test-run")
        self.assertEqual(json.loads(self.artifact().read_text()), report)
        self.assertEqual(self.tree(), before)
        item = self.item(report, offroot)
        self.assertEqual(item["extraction_status"], "unavailable")
        self.assertTrue({"current_extraction_unavailable", "payload_outside_project_evidence"}
                        <= set(item["diagnostics"]))
        self.assertEqual(item["kind"], "other")
        self.assertEqual(item["kind_basis"], {"page": None, "quote": None})
        self.assertEqual((item["candidates"], item["deadlines"], item["findings"]), ([], [], []))
        self.assertIsNone(item["ocr_review_status"])
        control = self.item(report, normal)
        self.assertEqual((control["extraction_status"], control["kind"]), ("current", "fee"))
        self.assertEqual(control["kind_basis"], {"page": 1, "quote": ATASCADERO[2]})
        self.assertEqual(len(control["findings"]), 1)
        self.assertEqual(control["findings"][0]["citation"]["document_sha256"], normal)

    def test_corrupt_current_text_is_a_refusal_not_empty_success(self):
        self.document(CALTRANS, "caltrans")
        for payload in self.evidence.iterdir():
            payload.chmod(0o600)
            payload.write_bytes(b"{}")
        with self.assertRaises(ValueError):
            self.collect()
        code, _ = self.stage()
        self.assertEqual(code, 1)
        self.assertFalse(self.artifact().exists())

    def test_stale_comparison_run_refused_and_symlink_output_refused(self):
        self.document(CALTRANS, "caltrans")
        run = self.project / "run-outputs" / "test-run"
        run.mkdir(parents=True, mode=0o700)
        (run / "comparison.json").write_text(json.dumps(self.comparison([]) | {"run_id": "older-run"}))
        with self.assertRaises(OSError):
            ri.write_run_received_items(self.project, "test-run")
        (run / "comparison.json").unlink()
        (run / "outcomes").symlink_to(self.project)
        with self.assertRaises(OSError):
            ri.write_run_received_items(self.project, "test-run")


del FactSheetsTests  # keep the producer test class from being collected here


if __name__ == "__main__":
    unittest.main()
