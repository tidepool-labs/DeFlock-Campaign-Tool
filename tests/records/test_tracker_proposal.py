from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from campaign_tool.records import tracker_proposal as tp
from campaign_tool.records import tracker_update_proposals as up
from campaign_tool.records.cli import COMMANDS
from campaign_tool.records.outcomes.register import read_tracker

# Synthetic rows only (invented agencies, ids and dates). A real project's tracker or proposal never belongs in this
# public repository; campaign_tool.records.public_scan refuses both file names.
PROPOSED = Path(__file__).parent / "fixtures" / "tracker_proposal" / "proposed-tracker.csv"
ROW_COUNT = 6


class TrackerProposalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="trk-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def rewrite(self, edit):
        with open(PROPOSED, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        names = list(rows[0])
        edit(rows)
        out = self.tmp / "t.csv"
        with open(out, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, names, lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
        return out

    def test_synthetic_proposal_is_clean(self):
        rows, problems = tp.check_proposal(PROPOSED)
        self.assertEqual(problems, [])
        self.assertEqual(len(rows), ROW_COUNT)

    def test_existing_register_reader_accepts_it(self):
        rows, gaps = read_tracker(PROPOSED)
        self.assertEqual(gaps, [])
        self.assertEqual(len(rows), ROW_COUNT)
        self.assertTrue(all(r["submitted_at"] and r["received_at"] for r in rows))

    def test_every_row_has_receipt_basis_and_source(self):
        rows, _ = tp.check_proposal(PROPOSED)
        for r in rows:
            self.assertIn(r["receipt_basis"], tp.BASES)
            self.assertTrue(r["source_message_ids"] and r["asked_items"])

    def test_missing_column_is_reported(self):
        out = self.tmp / "t.csv"
        shutil.copy(PROPOSED, out)
        out.write_text(out.read_text(encoding="utf-8").replace("receipt_basis", "basis", 1), encoding="utf-8")
        self.assertEqual(tp.check_proposal(out)[1], ["header_missing:receipt_basis"])

    def test_bad_value_is_reported(self):
        rid = tp.check_proposal(PROPOSED)[0][0]["request_id"]
        cases = [
            ("receipt_basis", "guessed", "receipt_basis_invalid"),
            ("submitted_at", "08/24/2026", "submitted_at_not_iso_date"),
            ("status", "overdue", "status_invalid"),
            ("asked_items", "1 [T1] a || 3 [T2] b", "asked_item_number:3!=2"),
            ("source_message_ids", "Sent:9..3", "source_id_malformed:Sent:9..3"),
            ("source_message_ids", "", "source_message_ids_blank"),
        ]
        for col, value, code in cases:
            with self.subTest(code=code):
                out = self.rewrite(lambda rows: rows[0].update({col: value}))
                self.assertIn(rid + ":" + code, tp.check_proposal(out)[1])

    def test_duplicate_request_id_is_reported(self):
        out = self.rewrite(lambda rows: rows[1].update({"request_id": rows[0]["request_id"].upper()}))
        self.assertTrue(any(p.endswith(":request_id_duplicate") for p in tp.check_proposal(out)[1]))

    def test_unresolved_source_id_is_reported_against_index(self):
        index = self.tmp / "index.tsv"
        index.write_text("folder\tuid\nSent\t1\n", encoding="utf-8")
        problems = tp.check_proposal(PROPOSED, tp.load_mail_index(index))[1]
        self.assertTrue(any("source_id_not_in_mail_index:Sent:33" in p for p in problems))

    def test_no_mail_marker_needs_another_source(self):
        out = self.rewrite(lambda rows: rows[0].update({"source_message_ids": tp.NO_MAIL, "non_mail_sources": ""}))
        self.assertTrue(any(p.endswith(":no_mail_source_without_other_source") for p in tp.check_proposal(out)[1]))

    def test_fixture_keeps_every_shape_the_checker_reads(self):
        # The fixture replaced a real 17-row file. If a later edit drops one of these shapes, the checker's
        # handling of it would go untested without any test failing, so the shapes are pinned here.
        rows, _ = tp.check_proposal(PROPOSED)
        ids = [r["source_message_ids"] for r in rows]
        items = " || ".join(r["asked_items"] for r in rows)
        self.assertEqual({r["receipt_basis"] for r in rows}, set(tp.BASES))
        self.assertEqual({r["status"] for r in rows}, set(tp.STATUSES))
        self.assertIn(tp.NO_MAIL, ids)
        self.assertTrue(any(".." in i for i in ids) and any(";" in i for i in ids) and "Sent:33" in ids)
        self.assertEqual({f for i in ids for f, _ in tp.expand_ids(i)[0]}, {"INBOX", "Sent"})
        for marker in ("[T1]", "[T2]", "[T3]", "[T?]", "unnumbered [T?]"):
            self.assertIn(marker, items)
        self.assertTrue(any(r["submitted_at"] != r["agency received date"] for r in rows))
        self.assertTrue(any(not r["non_mail_sources"] for r in rows) and any(not r["related_refs"] for r in rows))
        self.assertTrue(any("," in r["asked_items"] for r in rows))  # quoted cells
        self.assertEqual(len(rows[0]), 18)  # four columns beyond the required fourteen

    def test_cli_exit_codes(self):
        self.assertEqual(tp.main([str(PROPOSED), "--expect-rows", str(ROW_COUNT)]), 0)
        self.assertEqual(tp.main([str(PROPOSED), "--expect-rows", str(ROW_COUNT - 1)]), 1)


COLS = ["request_id", "agency", "scope", "submitted_at", "agency received date", "receipt_basis", "extension",
        "promised_dates", "status", "asked_items", "owner", "next_action", "source_message_ids", "non_mail_sources",
        "determination_at", "production_at"]
ROWS = {  # number -> (extension, determination_at)
    2: ("no", ""), 3: ("no", ""), 4: ("", ""), 5: ("no", ""), 6: ("no", "2026-11-01"), 7: ("no", ""), 8: ("no", ""),
    9: ("no", ""), 10: ("yes", "")}


def item(n, kind, request="L-%d", received="2026-11-10T20:00:00Z", quote="x", deadlines=(), oid=None, agency="ag1"):
    return {"item_id": "i%s-%s" % (n, kind), "agency_id": agency, "request_id": request % n if "%" in (request or "") else request,
            "occurrence_ids": [oid or "o%d" % n], "kind": kind, "received_at": received,
            "kind_basis": {"page": 2, "quote": quote}, "deadlines": list(deadlines)}


class TrackerProposalProducerTests(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.mkdtemp(prefix="trkp-"))
        self.addCleanup(shutil.rmtree, base, True)
        self.project, self.out = base / "project", base / "out"
        (self.project / "run-outputs" / "R" / "outcomes").mkdir(parents=True)
        self.out.mkdir(mode=0o700)  # the publish threat model requires an owner-only parent
        self.dest = self.out / "bundle"

    def run_it(self, items, state="arrived_unrecorded", start="2026-11-01", run="R", blank4=True):
        reqs = [{"agency": "Agency", "agency_key": "ag1", "request_id": "26-%d" % n, "ledger_request_id": "L-%d" % n,
                 "request_date": start if n != 8 else "2026-11-11", "sources": [{"file": "t.csv", "row": n}],
                 "answer_arrived": {"state": state, "occurrence_ids": ["o%d" % n]}} for n in ROWS]
        run_dir = self.project / "run-outputs" / "R"
        (run_dir / "CURRENT-REQUEST-REGISTER.json").write_text(json.dumps(
            {"schema": "records-request-register-v1", "as_of": "2026-11-20", "requests": reqs}), encoding="utf-8")
        (run_dir / "outcomes" / "received-items.json").write_text(json.dumps(
            {"schema": "records-received-item-v1", "run_id": run, "items": items}), encoding="utf-8")
        with open(self.project / "MASTER-REQUEST-TRACKER.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh, lineterminator="\n")
            w.writerow(COLS)
            for n, (ext, det) in {**ROWS, **({} if blank4 else {4: ("no", "")})}.items():
                w.writerow(["26-%d" % n, "Agency", "scope", "2026-11-01", "2026-11-01", "recorded_receipt", ext, "none",
                            "waiting_on_agency", "1 [T1] a", "owner", "next", "INBOX:%d" % n, "", det, ""])
        return up.main(["--project", str(self.project), "--run-id", "R", "--out", str(self.dest)])

    def bundle(self):
        doc = json.loads((self.dest / "proposals.json").read_text(encoding="utf-8"))
        with open(self.dest / "MASTER-REQUEST-TRACKER.proposed.csv", newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        return doc, rows, {(p["request_id"], p["column"]): p for p in doc["proposals"]}

    def test_one_fixture_per_kind_and_checker_passes(self):
        long = "y" * 300
        stated = {"date": "2026-12-04", "date_text": "x", "page": 3, "quote": "by December 4", "confidence": "rule_match", "year_inferred": False}
        self.assertEqual(self.run_it([item(2, "denial"), item(3, "records", quote=long), item(4, "extension"),
                                      item(5, "fee", deadlines=[stated]), item(9, "response"), item(8, "other")]), 0)
        doc, rows, cells = self.bundle()
        by = {r["request_id"]: r for r in rows}
        self.assertEqual(by["26-2"]["determination_at"], "2026-11-10")
        self.assertEqual((by["26-3"]["determination_at"], by["26-3"]["production_at"]), ("2026-11-10", "2026-11-10"))
        self.assertEqual(by["26-4"]["extension"], "yes")
        self.assertEqual((by["26-5"]["promised_at"], by["26-5"]["determination_at"]), ("2026-12-04", ""))
        self.assertEqual((by["26-9"]["determination_at"], by["26-9"]["extension"]), ("", "no"))
        self.assertEqual(by["26-8"]["determination_at"], "")
        self.assertEqual(cells[("26-3", "production_at")]["sources"][0], {"item_id": "i3-records", "kind": "records", "page": 2, "quote": "y" * 200})
        self.assertEqual(cells[("26-5", "promised_at")]["sources"][0]["page"], 3)
        self.assertEqual(tp.check_proposal(self.dest / "MASTER-REQUEST-TRACKER.proposed.csv")[1], [])
        self.assertEqual(doc["conflicts"], [])
        self.assertEqual(oct(os.stat(self.dest).st_mode & 0o777), "0o700")

    def test_extension_mail_part_is_reported_but_never_fills_a_cell(self):
        names = ["request_id", "agency", "extension", "promised_at"]
        tracker = [["26-4", "Agency", "", ""]]
        request = {"request_id": "26-4", "agency": "Agency", "agency_key": "ag1", "ledger_request_id": "L-4",
                   "request_date": "2026-11-01", "sources": [{"row": 2}],
                   "answer_arrived": {"state": "arrived_unrecorded", "occurrence_ids": ["o4"]}}
        register = {"as_of": "2026-11-20", "requests": [request]}
        date = {"date": "2026-11-30", "confidence": "rule_match", "year_inferred": False}
        quote = "Extension; response by November 30. Contact records@example.invalid."
        mail = {"page": None, "part": "1", "quote": quote}
        conflict = {"code": "extension_mail_part_only", "column": "extension", "request_id": "26-4",
                    "row": 2, "item_ids": ["i4-extension"]}

        def derive(citation, **overrides):
            reply = item(4, "extension", deadlines=[{**date, **citation}])
            reply.update(kind_basis=citation, **overrides)
            return up.derive(register, {"items": [reply]}, names.copy(), names.copy(), tracker)

        for label in ("1", "0|2"):
            self.assertEqual(derive({**mail, "part": label}), (tracker, [], [conflict]))
        for malformed in ({"part": 1}, {"part": ""}, {"part": " \u00a0"}, {"part": "1\n2"},
                          {"part": "1\x85"}, {"part": "1" * 257}, {"quote": " "}, {"page": 3},
                          {"page": 0}, {"page": "3"}, {"page": True}):
            with self.subTest(malformed=malformed):
                self.assertEqual(derive({**mail, **malformed}), (tracker, [], []))
        for malformed_page in (0, -1, True, "3"):
            self.assertEqual(derive({"page": malformed_page, "quote": quote}), (tracker, [], []))

        filled, proposals, conflicts = derive({"page": 3, "quote": quote})
        self.assertEqual(filled, [["26-4", "Agency", "yes", "2026-11-30"]])
        self.assertEqual([(p["column"], p["sources"][0]["page"]) for p in proposals],
                         [("extension", 3), ("promised_at", 3)])
        self.assertEqual(conflicts, [])
        self.assertEqual(tracker, [["26-4", "Agency", "", ""]])

        for overrides in ({"occurrence_ids": ["unmatched"]}, {"request_id": "L-99"}):
            self.assertEqual(derive(mail, **overrides), (tracker, [], [{"code": "reply_unmatched",
                                                                     "item_ids": ["i4-extension"]}]))
        request["answer_arrived"]["state"] = "none"
        self.assertEqual(derive(mail)[2][0]["code"], "reply_unmatched")

    def test_filled_cell_kept_and_conflicts_never_applied(self):
        other = item(7, "records", received="2026-11-12T20:00:00Z", oid="o7")
        self.assertEqual(self.run_it([
            item(6, "denial"), item(7, "denial"), other, item(8, "denial"), item(2, "denial", request=None, oid="o2"),
            item(3, "denial", request="L-99", oid="o3", agency="ag1"), item(4, "extension")]), 0)
        doc, rows, cells = self.bundle()
        by = {r["request_id"]: r for r in rows}
        codes = {(c["code"], c.get("request_id")) for c in doc["conflicts"]}
        self.assertEqual(by["26-6"]["determination_at"], "2026-11-01")
        self.assertIn(("filled_cell_differs", "26-6"), codes)
        self.assertEqual(by["26-7"]["determination_at"], "")
        self.assertIn(("replies_differ", "26-7"), codes)
        self.assertEqual(by["26-7"]["production_at"], "2026-11-12")  # an independent cell is still filled
        self.assertIn(("date_before_request_start", "26-8"), codes)
        self.assertEqual(by["26-8"]["determination_at"], "")
        self.assertIn(("reply_without_request_id", None), codes)
        self.assertIn(("reply_unmatched", None), codes)
        self.assertEqual(by["26-4"]["extension"], "yes")

    def test_replies_without_overlapping_occurrence_are_still_reported(self):
        # Contract: a no-id or unmatched reply is a conflict even when its occurrence ids hit no eligible row.
        self.assertEqual(self.run_it([
            item(2, "denial", request=None, oid="zz-none"),
            item(3, "denial", request="L-98", oid="zz-other", agency="ag1"), item(4, "extension")]), 0)
        doc = self.bundle()[0]
        codes = [c["code"] for c in doc["conflicts"]]
        self.assertIn("reply_without_request_id", codes)
        self.assertIn("reply_unmatched", codes)

    def test_only_unrecorded_arrivals_are_eligible_and_failures_leave_no_bundle(self):
        self.assertEqual(self.run_it([item(2, "denial")], state="none", blank4=False), 0)
        self.assertEqual(self.bundle()[0]["proposals"], [])
        self.dest = self.out / "second"  # extension left blank and unproven: the unchanged checker fails closed
        self.assertEqual(self.run_it([item(2, "denial")]), 1)
        self.assertFalse(os.path.lexists(self.dest))
        self.assertEqual(os.listdir(self.out), ["bundle"])

    def test_cli_reports_unapplied_mail_extension_after_checker_refusal(self):
        quote = "Fictional extension. Reply to records@example.invalid by November 30."
        citation = {"page": None, "part": "1", "quote": quote}
        reply = item(4, "extension", deadlines=[dict(citation, date="2026-11-30", confidence="rule_match",
                                                      year_inferred=False)])
        reply["kind_basis"] = citation
        recorded = item(10, "extension")  # this row already has an extension value
        recorded["kind_basis"] = citation
        tracker = self.project / "MASTER-REQUEST-TRACKER.csv"
        before, stdout, stderr = [], io.StringIO(), io.StringIO()
        main = up.main

        def capture(argv):
            before.append(tracker.read_bytes())
            return main(argv)

        with mock.patch.object(up, "main", side_effect=capture), redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(self.run_it([reply, item(2, "denial"), item(3, "denial", request="L-99"), recorded]), 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "tracker_proposals_checker_problems:1\n")
        self.assertEqual(tracker.read_bytes(), before[0])
        self.assertEqual(list(self.dest.iterdir()), [self.dest / up.CONFLICTS_NAME])
        path = self.dest / up.CONFLICTS_NAME
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(path.read_bytes()), {
            "schema": "records-tracker-update-conflicts-v1", "run_id": "R", "private": True,
            "review_required": True, "applicable": False, "applied": False, "proposals": [],
            "conflicts": [
                {"code": "extension_mail_part_only", "column": "extension", "request_id": "26-10",
                 "row": 10, "item_ids": ["i10-extension"]},
                {"code": "extension_mail_part_only", "column": "extension", "request_id": "26-4",
                 "row": 4, "item_ids": ["i4-extension"]},
                {"code": "reply_unmatched", "item_ids": ["i3-denial"]},
            ],
        })

        # An extra, unrelated checker finding leaves no output, even with a valid mail conflict.
        tracker.write_bytes(before[0].replace(b",scope,", b",,", 1))
        invalid_dest = self.out / "invalid"
        self.assertEqual(main(["--project", str(self.project), "--run-id", "R", "--out", str(invalid_dest)]), 1)
        self.assertFalse(invalid_dest.exists())
        self.assertEqual(list(self.out.iterdir()), [self.dest])

    def test_cli_refuses_existing_inside_project_and_wrong_run(self):
        self.assertIn("tracker-proposals", COMMANDS)
        live = (self.project / "MASTER-REQUEST-TRACKER.csv")
        self.run_it([item(2, "denial"), item(4, "extension")])
        before = live.read_bytes()
        self.assertEqual(up.main(["--project", str(self.project), "--run-id", "R", "--out", str(self.dest)]), 1)
        self.assertEqual(up.main(["--project", str(self.project), "--run-id", "R", "--out", str(self.project / "new")]), 1)
        self.assertEqual(up.main(["--project", str(self.project), "--run-id", "Q", "--out", str(self.out / "q")]), 1)
        self.assertEqual(up.main(["--project", str(self.project), "--run-id", "R", "--out", str(self.out / "nope" / "x")]), 1)
        self.assertEqual(live.read_bytes(), before)
        self.assertFalse((self.project / "new").exists())

    def test_duplicate_binding_is_a_conflict_and_fills_neither_row(self):
        self.assertEqual(self.run_it([item(2, "denial"), item(4, "extension")]), 0)
        reg = self.project / "run-outputs" / "R" / "CURRENT-REQUEST-REGISTER.json"
        doc = json.loads(reg.read_text(encoding="utf-8"))
        twin = json.loads(json.dumps(next(r for r in doc["requests"] if r["request_id"] == "26-2")))
        twin["request_id"], twin["sources"] = "26-3", [{"file": "t.csv", "row": 3}]
        for order in (doc["requests"] + [twin], [twin] + doc["requests"]):
            reg.write_text(json.dumps({**doc, "requests": order}), encoding="utf-8")
            self.dest = self.out / ("dup%d" % len(os.listdir(self.out)))
            self.assertEqual(up.main(["--project", str(self.project), "--run-id", "R", "--out", str(self.dest)]), 0)
            result, rows, _ = self.bundle()
            by = {r["request_id"]: r for r in rows}
            self.assertIn("tracker_binding_ambiguous", [c["code"] for c in result["conflicts"]])
            self.assertEqual((by["26-2"]["determination_at"], by["26-3"]["determination_at"]), ("", ""))

    def test_publish_fails_closed_when_staging_is_replaced_by_a_symlink(self):
        files = ((up.CSV_NAME, b"private"), (up.JSON_NAME, b"{}"))
        victim = self.out.parent / "victim"
        victim.mkdir()
        real_open, fired = os.open, []

        def swap(path, flags, *a, **kw):
            if str(path) == up.CSV_NAME and not fired and kw.get("dir_fd") is not None:
                fired.append(1)
                staging = next(self.out.glob(".tmp-proposals-*"))
                os.rename(staging, self.out / "moved")
                os.symlink(victim, staging)
            return real_open(path, flags, *a, **kw)

        with mock.patch.object(up.os, "open", side_effect=swap), mock.patch.object(up.tracker_proposal, "check_proposal", return_value=([], [])):
            with self.assertRaises(up.ProposalError):
                up._publish(self.dest, self.project, files)
        self.assertEqual(os.listdir(victim), [])
        self.assertFalse(os.path.lexists(self.dest))
        self.assertTrue(fired)

    def test_publish_normal_control_writes_files_and_leaves_no_staging(self):
        with mock.patch.object(up.tracker_proposal, "check_proposal", return_value=([], [])):
            up._publish(self.dest, self.project, ((up.CSV_NAME, b"a"), (up.JSON_NAME, b"{}")))
        self.assertEqual(sorted(os.listdir(self.dest)), sorted((up.CSV_NAME, up.JSON_NAME)))
        self.assertEqual(os.listdir(self.out), ["bundle"])

    def test_publish_final_rename_race_never_reports_a_swapped_object(self):
        # The staging name is swapped for a symlink to a victim between the last check and the rename.
        victim = self.out.parent / "victim"
        victim.mkdir()
        (victim / "keep").write_bytes(b"victim")
        real_rename, fired = os.rename, []

        def swap(src, dst, *a, **kw):
            if not fired and str(src).startswith(".tmp-proposals-") and kw.get("src_dir_fd") is not None:
                fired.append(src)
                real_rename(self.out / src, self.out / "moved")
                os.symlink(victim, self.out / src)
            return real_rename(src, dst, *a, **kw)

        with mock.patch.object(up.os, "rename", side_effect=swap), mock.patch.object(up.tracker_proposal, "check_proposal", return_value=([], [])):
            with self.assertRaises(up.ProposalError) as caught:
                up._publish(self.dest, self.project, ((up.CSV_NAME, b"a"), (up.JSON_NAME, b"{}")))
        self.assertTrue(fired)
        self.assertEqual(str(caught.exception), "output_unverified_quarantined")
        self.assertFalse(os.path.lexists(self.dest))  # the final name is not a symlink into the victim
        aside = [n for n in os.listdir(self.out) if n.startswith(".unverified-proposals-")]
        self.assertEqual(len(aside), 1)
        self.assertEqual(os.readlink(self.out / aside[0]), str(victim))  # moved aside, nothing deleted
        self.assertEqual(os.listdir(victim), ["keep"])
        self.assertEqual(sorted(os.listdir(self.out / "moved")), sorted((up.CSV_NAME, up.JSON_NAME)))

    def test_publish_refuses_a_parent_others_could_write_or_we_do_not_own(self):
        files = ((up.CSV_NAME, b"a"), (up.JSON_NAME, b"{}"))
        os.chmod(self.out, 0o775)
        with mock.patch.object(up.tracker_proposal, "check_proposal", return_value=([], [])) as checker:
            with self.assertRaises(up.ProposalError) as caught:
                up._publish(self.dest, self.project, files)
            self.assertEqual(str(caught.exception), "output_parent_not_private")
            os.chmod(self.out, 0o700)
            with mock.patch.object(up.os, "geteuid", return_value=os.geteuid() + 1):
                with self.assertRaises(up.ProposalError) as caught:
                    up._publish(self.dest, self.project, files)
            self.assertEqual(str(caught.exception), "output_parent_not_private")
        checker.assert_not_called()
        self.assertEqual(os.listdir(self.out), [])

    def test_publish_control_real_checker_bundle_bytes_unchanged(self):
        self.assertEqual(self.run_it([item(2, "denial"), item(4, "extension")]), 0)
        csv_bytes, json_bytes, _ = up.build(str(self.project), "R")
        self.assertEqual((self.dest / up.CSV_NAME).read_bytes(), csv_bytes)
        self.assertEqual((self.dest / up.JSON_NAME).read_bytes(), json_bytes)
        self.assertFalse(os.path.islink(self.dest))
        self.assertEqual(os.listdir(self.out), ["bundle"])


if __name__ == "__main__":
    unittest.main()
