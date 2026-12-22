"""Fictional captures and genuine fixed validator; no corpus or reviewer grants.

Readonly mount state is simulated in unit fixtures. Separate tests enforce its
failure, and Linux extraction uses the actual bounded native-text parser.
"""
import copy
from email.message import EmailMessage
from email.policy import SMTP
import hashlib
import json
import os
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from campaign_tool.records.intake import local_capture
from campaign_tool.records.ledger import original_resolution as resolution, store, stages
from campaign_tool.records.ledger.occurrence_projection import project_occurrences
from campaign_tool.records.run import Pipeline, root_lock
from tests.records.daily_steps import process
from campaign_tool.records.runner.canonical_mail import CanonicalMailBackend
from campaign_tool.records.runner.canonical_reconciliation import CanonicalOriginalReconciler
from campaign_tool.records.runner.contracts import Folder
from tests.records.mail_fixture import legacy_export
from tests.records import test_ledger_occurrences as projection_fixtures
from contextlib import closing


def fictional_policy(subject, size, *, marker=b"fictional approval"):
    value = {"schema": "approved-local-capture-policy-v1", "inventory_sha256": hashlib.sha256(b"fictional inventory").hexdigest(),
             "approval_sha256": hashlib.sha256(marker).hexdigest(), "originals": {subject: {
             "bytes": size, "role": "original", "scope": "in_scope", "evidence_sha256": hashlib.sha256(b"fictional role/scope evidence").hexdigest()}}}
    raw = local_capture.encoded(value)
    return local_capture.ApprovedCapturePolicy(raw, expected_sha256=local_capture.digest(raw))


class OriginalReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.helper = projection_fixtures.OccurrenceProjectionTests()
        self.helper.setUp()
        self.addCleanup(self.helper.doCleanups)
        self.import_id = self.helper.capture()
        project_occurrences(self.helper.database, self.import_id)
        self.database = self.helper.database
        self.base = self.database.parent.resolve()
        self.sha = self.helper.sha
        self.source = self.base / "fictional.txt"
        self.source.write_bytes(b"synthetic original")
        self.source.chmod(0o400)
        self.pipeline = Pipeline(self.base)
        self.policy = fictional_policy(self.sha, self.source.stat().st_size)
        self.backend = CanonicalOriginalReconciler(self.pipeline.root.sub("mail"), self.pipeline.root.intake,
                                                   self.database, policy=self.policy)
        self.identity = self.pipeline._identity()
        self.identity["run_id"] = "fictional-reconciliation"
        self.backend.start_run(self.identity)

    def readonly(self):
        return patch.object(local_capture.os, "fstatvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY))

    def rows(self, sql, args=()):
        with store.ledger(self.database, readonly=True) as con:
            return [tuple(row) for row in con.execute(sql, args)]

    def enroll(self):
        with self.readonly():
            return self.backend.enroll_local_capture(self.source, original_sha256=self.sha)

    def rewrite(self, payload, *, digest=None):
        """Put another payload text into the settled row, the way only a direct database write can."""
        with store.ledger(self.database) as con:
            con.execute("BEGIN IMMEDIATE")
            trigger = con.execute("SELECT sql FROM sqlite_master WHERE name='original_resolution_update'").fetchone()[0]
            con.execute("DROP TRIGGER original_resolution_update")
            con.execute("UPDATE original_resolutions SET payload_json=?,binding_sha256=coalesce(?,binding_sha256)", (payload, digest))
            con.execute(trigger)  # A missing trigger must not be what refuses the row.
            con.commit()

    def settle_by_mail(self):
        """Turn the settled row into the row the removed mail route wrote: its 13 fields, all of them consistent."""
        with store.ledger(self.database, readonly=True) as con:
            row = con.execute("SELECT * FROM original_resolutions").fetchone()
            payload = json.loads(row["payload_json"])
        payload.update(schema="original_resolution_mail_export_v1", occurrence_kind="attachment", mail_identity_sha256="1" * 64,
                       legacy_binding_sha256="2" * 64, verification_receipt_sha256=payload.pop("capture_receipt_sha256"),
                       occurrence_id=payload.pop("capture_occurrence_id"))
        self.rewrite(store.canonical(payload), digest=resolution.digest(payload))

    def test_row_settled_by_a_mail_policy_is_refused(self):
        self.enroll()
        self.assertEqual(self.pipeline._original(self.sha)["role"], "original")
        self.settle_by_mail()
        for text in (None, '{"schema":"original_resolution_mail_export_v1"}'):
            if text:
                self.rewrite(text)
            with self.subTest(text=text), store.ledger(self.database, readonly=True) as con, \
                    self.assertRaisesRegex(ValueError, "^resolution_policy_invalid$"):
                store.effective_original(con, self.sha)

    def test_unreadable_or_ambiguous_payload_is_refused_with_its_code(self):
        self.enroll()
        good = self.rows("SELECT payload_json FROM original_resolutions")[0][0]
        for text in ("[" * 200000, "{", "", "null", "NaN", good[:-1] + ',"extra":1}', '{"role":"unresolved",' + good[1:]):
            with self.subTest(head=text[:24]):
                self.rewrite(text)
                with store.ledger(self.database, readonly=True) as con, \
                        self.assertRaisesRegex(ValueError, "^original_resolution_payload_mismatch$"):
                    store.effective_original(con, self.sha)
        self.rewrite(good)
        self.assertEqual(self.pipeline._original(self.sha)["role"], "original")

    def refused(self, code, *writes, subject=None):
        """These direct database writes make the reader refuse the row with this code; then they are taken back."""
        with store.ledger(self.database) as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("PRAGMA defer_foreign_keys=ON")
            triggers = con.execute("SELECT name,sql FROM sqlite_master WHERE name='original_resolution_update' "
                                   "OR type='trigger' AND tbl_name='originals'").fetchall()
            for name, _ in triggers:
                con.execute('DROP TRIGGER "' + name + '"')
            for sql, values in writes:
                con.execute(sql, values)
            for _, sql in triggers:
                con.execute(sql)  # A missing trigger must not be what refuses the row.
            with self.assertRaisesRegex(ValueError, "^" + code + "$"):
                store.effective_original(con, subject or self.sha)
            con.rollback()

    def test_reader_refuses_every_changed_payload_field_and_column(self):
        self.enroll()
        second, _, _ = self.secondary(b"synthetic second original")
        with store.ledger(self.database, readonly=True) as con:
            payload = json.loads(con.execute("SELECT payload_json FROM original_resolutions").fetchone()[0])
        blobs, zero = self.backend.output / "blobs", "0" * 64
        wrong, declaration, evidence, policy = ("original_resolution_%s_mismatch" % part for part in ("payload", "declaration", "evidence", "policy"))
        storage, unbound = "original_resolution_storage_binding", "original_resolution_capture_unbound"

        def columns(**values):
            return "UPDATE original_resolutions SET " + ",".join(name + "=?" for name in values), tuple(values.values())

        def text(value, **others):
            return columns(payload_json=store.canonical(value), binding_sha256=resolution.digest(value), **others)
        # The payload alone, its own hash in step with it.
        for field in payload:
            with self.subTest("field missing", field=field):
                self.refused(wrong, text({key: value for key, value in payload.items() if key != field}))
        for code, field, value in (
                (wrong, "extra", 1), (wrong, "schema", "unknown"), (wrong, "original_sha256", zero),
                (policy, "schema", resolution.PORTAL_SCHEMA), (policy, "schema", resolution.DOCUMENT_SCHEMA),
                (declaration, "declaration_sha256", zero), (declaration, "byte_length", 1234), (declaration, "byte_length", True),
                (declaration, "role", "unresolved"), (declaration, "scope", "out_of_scope"),
                (evidence, "policy_sha256", zero), (evidence, "capture_receipt_sha256", zero), (evidence, "capture_occurrence_id", zero),
                (storage, "storage_path", "relative/blobs/" + self.sha), (storage, "storage_path", str(blobs.parent / "other" / self.sha)),
                (storage, "storage_path", str(blobs / zero)), (storage, "storage_path", 7),
                ("local_capture_receipt_path", "storage_path", str(self.base / "elsewhere" / "blobs" / self.sha))):
            with self.subTest("payload", field=field, value=value):
                self.refused(code, text({**payload, field: value}))
        # The column alone.
        for code, column in ((declaration, "binding_sha256"), (declaration, "declaration_sha256"), (evidence, "policy_sha256"),
                             (evidence, "capture_receipt_sha256"), (evidence, "capture_occurrence_id")):
            with self.subTest("column", column=column):
                self.refused(code, columns(**{column: zero}))
        with self.subTest("column", column="original_sha256"):
            self.refused(wrong, columns(original_sha256=second), subject=second)
        with self.subTest("column", column="payload_json"):
            self.refused(wrong, columns(payload_json="{}"))
        # Payload and column changed alike: only the declaration, the capture and the policy themselves can tell.
        for code, field in ((declaration, "declaration_sha256"), ("local_capture_policy_changed", "policy_sha256"),
                            ("original_resolution_capture_receipt_changed", "capture_receipt_sha256"), (unbound, "capture_occurrence_id")):
            with self.subTest("both", field=field):
                self.refused(code, text({**payload, field: zero}, **{field: zero}))
        for schema, own in ((resolution.PORTAL_SCHEMA, resolution._portal_policy()), (resolution.DOCUMENT_SCHEMA, resolution._document_policy())):
            with self.subTest("both", schema=schema):
                self.refused(unbound, text({**payload, "schema": schema, "policy_sha256": own}, policy_sha256=own))
        # The row as it was, the declaration or the capture under it changed.
        for change in ("bytes=bytes+1", "legacy_format='eml'"):
            with self.subTest("original", change=change):
                self.refused(declaration, ("UPDATE originals SET " + change + " WHERE sha256=?", (self.sha,)))
        for code, column, value in ((unbound, "acquisition_method", "captured_legacy_local"), (unbound, "original_sha256", second),
                                    ("local_capture_occurrence_binding", "kind", "mail"), ("local_capture_receipt_binding", "source_ref", "{}"),
                                    ("local_capture_evidence_schema", "evidence", "{}")):
            with self.subTest("capture", column=column):
                self.refused(code, ("UPDATE occurrences SET " + column + "=? WHERE id=?", (value, payload["capture_occurrence_id"])))
        self.assertEqual(self.pipeline._original(self.sha)["role"], "original")

    def test_writer_refuses_an_original_that_is_bound_accepted_or_not_from_the_import(self):
        receipt = ("INSERT INTO receipts(sha256,stage,subject_sha256,reviewer_id,role,verdict,coverage,locators,rationale,model_or_tool,"
                   "input_hashes,created_at_tz,path) VALUES('%s','preserve','%s','synthetic','preserver','pass','{}','[]','synthetic',"
                   "'synthetic','{}','2000-01-01T00:00:00Z','synthetic')" % ("0" * 64, self.sha))
        for code, *writes in (
                ("not_unresolved", "UPDATE originals SET scope='out_of_scope'"), ("not_unresolved", "UPDATE originals SET storage_path='elsewhere'"),
                ("import_evidence_missing", "UPDATE originals SET provenance_json='{}'"),
                ("import_binding_mismatch", "UPDATE legacy_rows SET payload_sha256='wrong' WHERE source_table='docs'"),
                ("requires_unaccepted_original", "UPDATE stage_state SET status='blocked' WHERE stage='extract'"),
                ("requires_unaccepted_original", "DELETE FROM stage_state WHERE stage='extract'"),
                ("requires_unaccepted_original", receipt, "UPDATE stage_state SET receipt_sha256='%s' WHERE stage='preserve'" % ("0" * 64)),
                ("proposal_exists", receipt, "INSERT INTO proposals VALUES('synthetic','A',NULL,'%s','%s','%s',NULL,'none',NULL,NULL)"
                 % ("1" * 64, "2" * 64, "0" * 64))):
            with self.subTest(write=writes[-1][:70]), store.ledger(self.database) as con:
                con.execute("BEGIN IMMEDIATE")
                for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='trigger' "
                                           "AND tbl_name IN ('originals','legacy_rows','stage_state')").fetchall():
                    con.execute('DROP TRIGGER "' + name + '"')
                for sql in writes:
                    con.execute(sql)
                with self.assertRaisesRegex(ValueError, "^original_resolution_" + code + "$"):
                    resolution.append_initial(con, subject=self.sha, policy_sha256=self.policy.sha256, capture_receipt_sha256="1" * 64,
                                              capture_occurrence_id="synthetic", storage_path=str(self.backend.output / "blobs" / self.sha))
                self.assertEqual(con.execute("SELECT count(*) FROM original_resolutions").fetchone()[0], 0)
                con.rollback()

    def test_fresh_insert_without_the_gate_is_refused(self):
        occurrence = self.rows("SELECT id FROM occurrences")[0][0]
        with store.ledger(self.database) as con:
            con.execute("BEGIN IMMEDIATE")
            resolution.ensure_schema(con)
            with self.assertRaisesRegex(sqlite3.OperationalError, "no such function: original_resolution_append_allowed"):
                con.execute("INSERT INTO original_resolutions VALUES(?,?,?,?,?,?,?)",
                            (self.sha, "a" * 64, "b" * 64, "c" * 64, "d" * 64, occurrence, "{}"))
            self.assertEqual(con.execute("SELECT count(*) FROM original_resolutions").fetchone()[0], 0)
            con.rollback()

    def test_gate_cannot_be_used_again_after_an_append(self):
        self.enroll()
        with store.ledger(self.database) as con:
            allowed = "SELECT original_resolution_append_allowed(%s)"
            with self.assertRaisesRegex(sqlite3.OperationalError, "no such function"):
                con.execute(allowed % "1")
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM original_resolutions").fetchone()
            trigger = con.execute("SELECT sql FROM sqlite_master WHERE name='original_resolution_delete'").fetchone()[0]
            con.execute("DROP TRIGGER original_resolution_delete")
            con.execute("DELETE FROM original_resolutions")
            con.execute(trigger)
            # The same row again through the writer, so that this connection is the one that opened the gate.
            self.assertEqual(resolution.append_initial(
                con, subject=self.sha, policy_sha256=row["policy_sha256"], capture_receipt_sha256=row["capture_receipt_sha256"],
                capture_occurrence_id=row["capture_occurrence_id"], storage_path=str(self.backend.output / "blobs" / self.sha)),
                (row["binding_sha256"], False))
            self.assertEqual(con.execute(allowed % ",".join("?" * 7), tuple(row)).fetchone()[0], 0)
            for sql in ("UPDATE original_resolutions SET policy_sha256='wrong'", "DELETE FROM original_resolutions",
                        "INSERT OR REPLACE INTO original_resolutions SELECT * FROM original_resolutions"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.Error):
                    con.execute(sql)
            con.rollback()

    def test_every_resolution_trigger_missing_or_replaced_is_loud(self):
        self.enroll()
        with store.ledger(self.database) as con:
            names = [row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'original_resolution_%'")]
        self.assertEqual(len(names), 6)
        for name in names:
            for replacement in (False, True):
                with self.subTest(name=name, replacement=replacement), store.ledger(self.database) as con:
                    con.execute('BEGIN IMMEDIATE')
                    con.execute('DROP TRIGGER "' + name + '"')
                    if replacement:
                        table = 'ledger_meta' if 'marker' in name else 'original_resolutions'
                        con.execute('CREATE TRIGGER "' + name + '" BEFORE UPDATE ON ' + table + ' BEGIN SELECT 1; END')
                    for check in (resolution.installed, resolution.ensure_schema):
                        with self.assertRaisesRegex(ValueError, '^original_resolution_schema_mismatch$'):
                            check(con)
                    con.rollback()

    def test_schema_marker_without_table_or_table_without_marker_refused(self):
        self.enroll()
        with store.ledger(self.database) as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DROP TRIGGER original_resolution_marker_delete")
            con.execute("DELETE FROM ledger_meta WHERE key=?", (resolution.KEY,))
            with self.assertRaisesRegex(ValueError, "unbound_original_resolution_schema"):
                store.effective_original(con, self.sha)
            con.rollback()
            con.execute("BEGIN IMMEDIATE")
            con.execute("DROP TABLE original_resolutions")
            with self.assertRaisesRegex(ValueError, "unbound_original_resolution_schema"):
                store.effective_original(con, self.sha)
            con.rollback()

    def test_mail_validator_refuses_a_forged_resolution_or_a_declaration(self):
        self.enroll()
        self.backend.accept(self.sha)
        mail = CanonicalMailBackend(self.backend.mail_root, self.backend.output, self.database)
        context = mail._existing_preservation_context(self.sha)
        self.assertTrue(mail._validator(context))
        forged = copy.deepcopy(context)
        forged["preservation_evidence"]["resolution_sha256"] = "0" * 64
        self.assertFalse(mail._validator(forged))
        forged = copy.deepcopy(context)
        declared = self.rows("SELECT id FROM occurrences WHERE acquisition_method LIKE 'captured_legacy_%'")[0][0]
        forged["preservation_evidence"]["occurrence_ids"].append(declared)
        self.assertFalse(mail._validator(forged))

    def test_mail_with_a_settled_original_is_preserved_on_its_resolution(self):
        """The same bytes come by mail after a local capture settled them and before that capture is accepted."""
        settled = self.enroll()
        export = self.base.parent / "saved-mail"
        untouched = {sql: self.rows(sql) for sql in (
            "SELECT * FROM original_resolutions", "SELECT * FROM originals WHERE sha256='%s'" % self.sha, "SELECT * FROM legacy_rows ORDER BY 1,2",
            "SELECT * FROM occurrence_projection_rows ORDER BY 1,2", "SELECT * FROM occurrences WHERE acquisition_method NOT LIKE 'verified_mail_%'")}
        export.mkdir(mode=0o700)
        mail = CanonicalMailBackend(export, self.backend.output, self.database)
        mail.run_identity = self.identity

        def receive(uid):
            message = EmailMessage(policy=SMTP)
            message["Subject"] = "Synthetic delivery %d" % uid
            message.set_content("Synthetic body.\n")
            message.add_attachment(self.source.read_bytes(), maintype="application", subtype="octet-stream", filename="fictional.bin")
            return uid, legacy_export(export, uid=uid, message=(message, message.as_bytes()))[0]

        def preserve(uid, path):
            with root_lock(self.base):
                mail.preserve(path, "fixture-account", Folder("Records", 900), uid)
            with store.ledger(self.database, readonly=True) as con:
                return mail._existing_preservation_context(self.sha), list(con.iterdump())
        first = receive(7)
        context, ledger = preserve(*first)
        evidence = context["preservation_evidence"]
        self.assertEqual(evidence["resolution_sha256"], settled["resolution_sha256"])
        self.assertEqual((len(evidence["occurrence_ids"]), settled["occurrence_id"] in evidence["occurrence_ids"]), (2, True))
        self.assertTrue(mail._validator(context))
        self.assertEqual(self.rows("SELECT stage FROM stage_state WHERE original_sha256=? AND status='done'", (self.sha,)), [("preserve",)])
        self.assertEqual(preserve(*first), (context, ledger))
        later, _ = preserve(*receive(8))
        self.assertEqual(later, context)  # another delivery never enlarges what was accepted
        self.assertTrue(mail._validator(later))
        self.assertEqual({sql: self.rows(sql) for sql in untouched}, untouched)
        self.assertEqual((self.rows("PRAGMA quick_check"), self.rows("PRAGMA foreign_key_check")), ([("ok",)], []))

    def test_initial_resolution_retains_declarations_occurrences_and_stage_history(self):
        declared = self.rows("SELECT * FROM originals")
        occurrences = self.rows("SELECT * FROM occurrences")
        events = self.rows("SELECT * FROM stage_events")
        result = self.enroll()
        self.assertEqual(result["stage_promotions"], 0)
        self.assertFalse(result["semantic_acceptance"])
        self.assertEqual(self.rows("SELECT * FROM originals"), declared)
        self.assertEqual(self.rows("SELECT * FROM occurrences WHERE acquisition_method LIKE 'captured_legacy_%'"), occurrences)
        self.assertEqual(self.rows("SELECT * FROM stage_events"), events)
        self.assertEqual(self.rows("SELECT DISTINCT status FROM stage_state"), [("pending",)])
        self.assertEqual(self.rows("SELECT count(*) FROM receipts"), [(0,)])
        original = self.pipeline._original(self.sha)
        self.assertEqual(original["scope"], "in_scope")
        self.assertEqual(original["role"], "original")
        self.assertEqual(original["resolution_sha256"], result["resolution_sha256"])
        self.assertEqual(original["storage_path"], str(self.pipeline.root.intake / "blobs" / self.sha))
        self.assertEqual(self.rows("PRAGMA user_version"), [(1,)])

    def test_enrollment_replay_no_extra_resolution_occurrence_or_stage(self):
        first = self.enroll()
        with store.ledger(self.database, readonly=True) as con:
            before = list(con.iterdump())
        second = self.enroll()
        self.assertTrue(second["reused"])
        self.assertEqual(second["resolution_sha256"], first["resolution_sha256"])
        with store.ledger(self.database, readonly=True) as con:
            self.assertEqual(list(con.iterdump()), before)

    def test_explicit_fixed_preserver_acceptance_then_exact_replay(self):
        result = self.enroll()
        accepted = self.backend.accept(self.sha)
        self.assertFalse(accepted["test_only"])
        self.assertFalse(accepted["semantic_acceptance"])
        self.assertEqual(self.rows("SELECT stage,status FROM stage_state WHERE stage='preserve'"), [("preserve", "done")])
        self.assertEqual(self.rows("SELECT DISTINCT status FROM stage_state WHERE stage!='preserve'"), [("pending",)])
        with store.ledger(self.database, readonly=True) as con:
            before = list(con.iterdump())
            content = json.loads(bytes(con.execute("SELECT a.payload FROM stage_content h JOIN stage_artifacts a "
                "ON a.sha256=h.content_sha256 WHERE h.stage='preserve'").fetchone()[0]))
        self.assertEqual(content["resolution_sha256"], result["resolution_sha256"])
        self.assertEqual(content["occurrence_ids"], [result["occurrence_id"]])
        self.assertTrue(self.backend.accept(self.sha)["reused"])
        with store.ledger(self.database, readonly=True) as con:
            self.assertEqual(list(con.iterdump()), before)

    def test_no_readonly_bypass_and_no_implicit_acceptance(self):
        with patch.object(local_capture.os, "fstatvfs", return_value=SimpleNamespace(f_flag=0)):
            with self.assertRaisesRegex(ValueError, "readonly_source"):
                self.backend.enroll_local_capture(self.source, original_sha256=self.sha)
        with self.assertRaisesRegex(ValueError, "verified_local_capture_required"):
            self.backend.accept(self.sha)
        self.assertEqual(self.rows("SELECT count(*) FROM receipts"), [(0,)])

    def test_hash_only_and_unknown_policy_inventory_cannot_resolve(self):
        other = fictional_policy("f"*64, self.source.stat().st_size)
        backend = CanonicalOriginalReconciler(self.backend.mail_root, self.backend.output, self.database, policy=other)
        backend.run_identity = self.identity
        with self.readonly(), self.assertRaisesRegex(ValueError, "approved_inventory"):
            backend.enroll_local_capture(self.source, original_sha256=self.sha)
        self.assertEqual(self.rows("SELECT role,scope,storage_path FROM originals"), [("unresolved", "unresolved", None)])

    def test_changed_source_refuses_without_modifying_original_or_stages(self):
        self.source.chmod(0o600)
        self.source.write_bytes(b"different original")
        with self.readonly(), self.assertRaisesRegex(ValueError, "source_changed"):
            self.backend.enroll_local_capture(self.source, original_sha256=self.sha)
        self.assertEqual(self.rows("SELECT count(*) FROM receipts"), [(0,)])
        self.assertEqual(self.rows("SELECT DISTINCT status FROM stage_state"), [("pending",)])

    def test_symlink_and_hardlink_source_refuse(self):
        link = self.base / "linked.txt"
        link.symlink_to(self.source)
        with self.readonly(), self.assertRaises(ValueError):
            self.backend.enroll_local_capture(link, original_sha256=self.sha)
        link.unlink()
        os.link(self.source, link)
        with self.readonly(), self.assertRaisesRegex(ValueError, "unsafe_local_capture_source"):
            self.backend.enroll_local_capture(self.source, original_sha256=self.sha)

    def test_changed_policy_or_capture_cannot_replace_initial_binding(self):
        self.enroll()
        other = fictional_policy(self.sha, self.source.stat().st_size, marker=b"different fictional approval")
        backend = CanonicalOriginalReconciler(self.backend.mail_root, self.backend.output, self.database, policy=other)
        backend.run_identity = self.identity
        with self.readonly(), self.assertRaisesRegex(ValueError, "original_resolution_conflict"):
            backend.enroll_local_capture(self.source, original_sha256=self.sha)
        self.assertEqual(self.rows("SELECT count(*) FROM original_resolutions"), [(1,)])
        self.assertEqual(self.rows("SELECT count(*) FROM occurrences WHERE acquisition_method='verified_local_capture'"), [(1,)])

    def test_resolution_and_original_are_immutable_and_unissued_write_refuses(self):
        self.enroll()
        with store.ledger(self.database) as con:
            for sql in ("UPDATE originals SET scope='in_scope'", "DELETE FROM originals",
                        "UPDATE original_resolutions SET policy_sha256='wrong'", "DELETE FROM original_resolutions",
                        "INSERT OR REPLACE INTO original_resolutions SELECT * FROM original_resolutions"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.Error):
                    con.execute(sql)
                con.rollback()

    def test_missing_capture_or_policy_bytes_blocks_effective_reads_and_acceptance(self):
        result = self.enroll()
        receipt = self.backend.output / "local-capture-receipts" / result["capture_receipt_sha256"]
        receipt.unlink()
        with self.assertRaises(OSError):
            self.pipeline._original(self.sha)
        with self.assertRaises(OSError):
            self.backend.accept(self.sha)
        self.assertEqual(self.rows("SELECT count(*) FROM receipts"), [(0,)])

    def test_bound_declaration_cannot_be_claimed_as_genuine_acquisition(self):
        self.enroll()
        self.backend.accept(self.sha)
        context = self.backend._existing_preservation_context(self.sha)
        declared = self.rows("SELECT id FROM occurrences WHERE acquisition_method LIKE 'captured_legacy_%'")[0][0]
        context["preservation_evidence"]["occurrence_ids"] = [declared]
        self.assertFalse(self.backend._validator(context))

    def test_captured_declaration_tamper_is_not_ignored(self):
        self.enroll()
        with store.ledger(self.database) as con:
            con.execute("UPDATE occurrences SET source_ref='{}' WHERE acquisition_method LIKE 'captured_legacy_%'")
            con.commit()
        with self.assertRaisesRegex(ValueError, "local_capture_domain_validation_failed"):
            self.backend.accept(self.sha)
        self.assertEqual(self.rows("SELECT status FROM stage_state WHERE stage='preserve'"), [("pending",)])

    def test_relabeling_projected_declaration_cannot_evade_validation(self):
        self.enroll()
        with store.ledger(self.database) as con:
            con.execute("UPDATE occurrences SET acquisition_method='fictional-unclassified',source_ref='{}' "
                        "WHERE acquisition_method LIKE 'captured_legacy_%'")
            con.commit()
        with self.assertRaisesRegex(ValueError, "local_capture_domain_validation_failed"):
            self.backend.accept(self.sha)
        self.assertEqual(self.rows("SELECT count(*) FROM receipts"), [(0,)])
        self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE name='stage_claims'"), [])
        self.assertEqual(self.rows("SELECT status FROM stage_state WHERE stage='preserve'"), [("pending",)])

    def test_changed_subject_cannot_hide_owned_projection(self):
        self.enroll()
        other, _, _ = self.secondary(b"fictional alternate subject")
        with store.ledger(self.database) as con:
            con.execute("UPDATE occurrences SET original_sha256=?,acquisition_method='fictional-unclassified' "
                        "WHERE acquisition_method LIKE 'captured_legacy_%'", (other,))
            con.commit()
        with self.assertRaisesRegex(ValueError, "local_capture_domain_validation_failed"):
            self.backend.accept(self.sha)
        self.assertEqual(self.rows("SELECT count(*) FROM receipts"), [(0,)])
        self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE name='stage_claims'"), [])

    def test_synthetic_done_receipt_cannot_return_functional_replay(self):
        enrolled = self.enroll()
        runner = stages.testing_runner(self.database, run_id=self.identity["run_id"], owner="fictional-holder",
            validators={"preserve": self.backend._validator}, version="reconciliation-synthetic-replay",
            engine_version=self.identity["runtime"]["version"], config_sha256=self.identity["config_sha256"])
        evidence = {"schema": "preservation-evidence-v1", "original_sha256": self.sha,
            "byte_length": self.source.stat().st_size, "storage_ref": str(self.backend.output / "blobs" / self.sha),
            "verification_receipt_sha256": enrolled["capture_receipt_sha256"],
            "occurrence_ids": [enrolled["occurrence_id"]], "resolution_sha256": enrolled["resolution_sha256"]}
        head = runner.set_preservation_evidence(self.sha, evidence, author_id="fictional-holder", tier="A")
        claim = runner.claim(self.sha, "preserve", ttl_seconds=300)
        packet = {"schema": "ledger-stage-receipt-v1", "subject_sha256": self.sha, "stage": "preserve",
            "content_sha256": head["content_sha256"], "author_id": "fictional-holder", "tier": "A",
            "reviewer_id": "fictional-holder", "role": "preserver", "verdict": "pass",
            "coverage": {"denominator": {"kind": "bytes", "total": self.source.stat().st_size},
                "covered": self.source.stat().st_size, "scope": "selected"},
            "locators": ["cas:" + self.sha], "rationale": "Explicit synthetic authority regression.",
            "model_or_tool": "fictional-test-only", "created_at_tz": "2026-10-12T00:00:00+00:00",
            "input_hashes": {"original": self.sha}}
        synthetic = runner.promote(self.sha, "preserve", json.dumps(packet).encode(), claim_id=claim["claim_id"])
        self.assertTrue(synthetic["test_only"])
        before = self.rows("SELECT * FROM stage_state")
        with self.assertRaisesRegex(ValueError, "functional_preservation_authority_required"):
            self.backend.accept(self.sha)
        self.assertEqual(self.rows("SELECT * FROM stage_state"), before)

    def test_functional_replay_keeps_test_only_false(self):
        self.enroll()
        first = self.backend.accept(self.sha)
        second = self.backend.accept(self.sha)
        self.assertFalse(second["test_only"])
        self.assertEqual(first["receipt_sha256"], second["receipt_sha256"])

    def test_cached_functional_receipt_requires_current_code_binding(self):
        self.enroll()
        self.backend.accept(self.sha)
        with patch.object(self.backend, "_binding_context", return_value=["fictional-different-code"]):
            with self.assertRaisesRegex(ValueError, "preservation_replay_profile_failed"):
                self.backend.accept(self.sha)

    def test_format_routing_distinguishes_declaration_and_current_capture(self):
        self.enroll()
        self.backend.accept(self.sha)
        self.assertEqual(self.pipeline._form(self.sha, self.pipeline._original(self.sha)), "txt")

    def test_format_routing_refuses_relabelled_projection(self):
        self.enroll()
        self.backend.accept(self.sha)
        with store.ledger(self.database) as con:
            con.execute("UPDATE occurrences SET acquisition_method='verified_local_document_drop' "
                        "WHERE acquisition_method LIKE 'captured_legacy_%'")
            con.commit()
        with self.assertRaises(ValueError):
            self.pipeline._form(self.sha, self.pipeline._original(self.sha))

    def test_effective_original_supports_plain_sqlite_without_mutating_row_factory(self):
        with closing(sqlite3.connect(self.database)) as con, con:
            self.assertIsNone(con.row_factory)
            self.assertEqual(store.effective_original(con, self.sha)["role"], "unresolved")
            self.assertIsNone(con.row_factory)
        result = self.enroll()
        with closing(sqlite3.connect(self.database)) as con, con:
            resolved = store.effective_original(con, self.sha)
            self.assertEqual(resolved["resolution_sha256"], result["resolution_sha256"])
            self.assertEqual(resolved["role"], "original")
            self.assertIsNone(con.row_factory)
            self.assertIsInstance(con.execute("SELECT sha256 FROM originals").fetchone(), tuple)

    def test_shared_root_lock_rejects_concurrent_enrollment(self):
        with root_lock(self.base), self.readonly(), self.assertRaisesRegex(Exception, "root_locked"):
            self.backend.enroll_local_capture(self.source, original_sha256=self.sha)

    def secondary(self, data, *, role="original", scope="in_scope"):
        subject = hashlib.sha256(data).hexdigest()
        with store.ledger(self.database) as con:
            con.execute("INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)", (subject,len(data),None,
                "2000-01-01T00:00:00Z",role,scope,str(self.backend.output/"blobs"/subject),"pending",None,"{}"))
            for stage in store.STAGES:
                con.execute("INSERT INTO stage_state VALUES(?,?,'pending',NULL,?,?,?,?)",
                    (subject,stage,"fictional", "2000-01-01T00:00:00Z",self.identity["run_id"],"fictional candidate"))
            con.commit()
        source = self.base / "secondary.txt"
        source.write_bytes(data); source.chmod(0o400)
        backend = CanonicalOriginalReconciler(self.backend.mail_root,self.backend.output,self.database,
            policy=fictional_policy(subject,len(data)))
        backend.run_identity = self.identity
        return subject,source,backend

    def test_existing_bound_pending_original_uses_capture_without_resolution(self):
        subject,source,backend = self.secondary(b"fictional bound original")
        with self.readonly():
            result = backend.enroll_local_capture(source,original_sha256=subject)
        self.assertIsNone(result["resolution_sha256"])
        self.assertEqual(self.rows("SELECT DISTINCT status FROM stage_state WHERE original_sha256=?",(subject,)),[("pending",)])
        self.assertFalse(backend.accept(subject)["test_only"])
        self.assertEqual(self.rows("SELECT status FROM stage_state WHERE original_sha256=? AND stage='preserve'",(subject,)),[("done",)])

    def test_excluded_scope_cannot_be_converted_by_approved_byte_identity(self):
        subject,source,backend = self.secondary(b"fictional excluded original",scope="out_of_scope")
        with self.readonly(),self.assertRaisesRegex(ValueError,"original_out_of_scope"):
            backend.enroll_local_capture(source,original_sha256=subject)
        self.assertEqual(self.rows("SELECT scope FROM originals WHERE sha256=?",(subject,)),[("out_of_scope",)])
        self.assertEqual(self.rows("SELECT count(*) FROM receipts"),[(0,)])

    def test_cached_unaccepted_content_requires_explicit_reconciliation(self):
        runner = stages.testing_runner(self.database,run_id=self.identity["run_id"],owner="fictional-holder",
            validators={},version="reconciliation-cache-test",engine_version=self.identity["runtime"]["version"],
            config_sha256=self.identity["config_sha256"])
        runner.set_content(self.sha,"preserve",b"synthetic original",author_id="fictional-holder",tier="A")
        with self.readonly(),self.assertRaisesRegex(ValueError,"requires_uncached_original"):
            self.backend.enroll_local_capture(self.source,original_sha256=self.sha)
        self.assertEqual(self.rows("SELECT role,scope,storage_path FROM originals"),[("unresolved","unresolved",None)])
        self.assertEqual(self.rows("SELECT count(*) FROM occurrences WHERE acquisition_method='verified_local_capture'"),[(0,)])

    def test_transaction_failure_retains_no_partial_occurrence_or_binding(self):
        from campaign_tool.records.ledger import original_resolution as resolution
        before = self.rows("SELECT * FROM occurrences")
        with self.readonly(),patch.object(resolution,"append_initial",side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.backend.enroll_local_capture(self.source,original_sha256=self.sha)
        self.assertEqual(self.rows("SELECT * FROM occurrences"),before)
        self.assertEqual(self.rows("SELECT count(*) FROM receipts"),[(0,)])
        self.assertEqual(self.enroll()["stage_promotions"],0)

    @unittest.skipUnless(sys.platform.startswith("linux"), "bounded extraction runtime is Linux")
    def test_resolved_native_text_extracts_through_installed_callback(self):
        enrolled = self.enroll()
        self.backend.accept(self.sha)
        self.backend.finish_run(self.identity, "slice_completed", {"functional_preservation": 1})
        report = process(self.pipeline)
        self.assertEqual(self.rows("SELECT status FROM stage_state WHERE stage='extract'"), [("done",)], report)
        with store.ledger(self.database, readonly=True) as con:
            manifest = json.loads(con.execute("SELECT manifest_json FROM extraction_adapter_imports").fetchone()[0])
        self.assertEqual(manifest["original_resolution_sha256"], enrolled["resolution_sha256"])
        self.assertNotEqual(self.rows("SELECT status FROM stage_state WHERE stage='review'"), [("done",)])
