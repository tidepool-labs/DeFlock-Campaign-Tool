"""Stage 17 producer: a G-signed packet becomes a staged proposal the stage-17 adapter accepts, and nothing else does.

Synthetic throughout (temporary project, stand-in SSH verifier, real publish API). Each test names the bug it catches.
"""
from datetime import datetime, timezone
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from campaign_tool import approval
from campaign_tool.records import cli, golive_adapt_staging as ga, packet_staging as ps, public_packets as pp, publish
from campaign_tool.records.ledger import store
from campaign_tool.records.run import Pipeline

ORIGINAL = "b" * 64


def fake_verify(data, signature):
    # stand-in verifier: "SIG:<principal>:<hex of exact payload>" proves a signature over those bytes
    if not signature.startswith("SIG:") or signature.split(":")[2] != data.hex():
        raise approval.ApprovalError("bad")
    return signature.split(":")[1]


def finding(text="Example PD issued two encroachment permits for camera poles on 2026-11-03."):
    return {"kind": "finding", "agency_key": "ex-pd", "request_id": "r1", "source": "finding-ex-f01",
            "title": "Camera poles permitted", "text": text, "finding_state": pp.PUBLIC_STATE,
            "documents": [{"sha256": ORIGINAL, "date_received": "2026-11-03"}],
            "citations": [{"ref": "Cal. Gov. Code 7920.000", "verified": True}]}


class PacketStagingTests(unittest.TestCase):
    def setUp(self):
        os.umask(0o077)
        tmp = tempfile.TemporaryDirectory(prefix="records-packet-staging-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        os.chmod(self.base, 0o700)
        self.project = self.base / "project"
        self.root = self.project / "processing-v1"
        self.staging = self.base / "staging"
        Pipeline(self.root)
        with store.ledger(self.root / "ledger.sqlite") as con:
            con.execute("INSERT INTO originals(sha256,bytes,first_seen_at,role,scope,storage_path,preservation_status,"
                        "provenance_json) VALUES(?,1,'2026-11-03T00:00:00Z','agency_original','in_scope',NULL,"
                        "'preserved','{}')", (ORIGINAL,))
            con.commit()
        patcher = mock.patch.object(approval, "verify", fake_verify)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = int(time.time())

    def signed(self, packet=None, who="g@example.invalid"):
        got = pp.propose(str(self.project), packet or finding(), now=self.now)
        data = pp.payload(str(self.project), got["id"])
        pp.approve(str(self.project), got["id"], f"SIG:{who}:{data.hex()}", now=self.now)
        return got["id"]

    def proposals(self):
        with closing(sqlite3.connect(self.root / "ledger.sqlite")) as con, con:
            return con.execute("SELECT id,owner_approval FROM proposals").fetchall()

    def test_signed_finding_is_staged_and_counts_for_stage_17(self):
        """Bug: an approved finding packet never reaches publish's staging journal, so stage 17 can never go live."""
        ident = self.signed()
        out = ps.stage(str(self.project), ident, staging=self.staging)
        prop = ps.proposal_id(ident, 0)
        self.assertEqual((out["proposal_id"], out["decision"], out["reused"]), (prop, "approved", False))
        public = ps.render(pp.clean(finding()))
        self.assertEqual(public, b"# Camera poles permitted\n\nExample PD issued two encroachment permits for camera "
                                 b"poles on 2026-11-03.\n\nSources:\n- Cal. Gov. Code 7920.000\n")
        self.assertEqual((self.staging / "content" / (prop + ".md")).read_bytes(), public)
        self.assertEqual(self.proposals(), [(prop, "approved")])
        row, counts = ga.assess(self.root, self.staging, prop, datetime.now(timezone.utc))
        self.assertEqual((row["stage"], row["kind"], row["result"]), ("17", "live", "pass"))
        self.assertEqual(counts["rollback_version"], None)
        again = ps.stage(str(self.project), ident, staging=self.staging)
        self.assertEqual((again["version"], again["reused"]), (out["version"], True))

    def test_unsigned_or_rejected_packet_is_never_proposed(self):
        """Bug: a packet G has not signed (or rejected) becomes a publishable proposal."""
        got = pp.propose(str(self.project), finding(), now=self.now)
        for reject in (True, False):
            with self.assertRaises(pp.PacketError) as caught:
                ps.stage(str(self.project), got["id"], staging=self.staging)
            self.assertEqual(caught.exception.code, "packet_not_approved")
            if reject:
                pp.decide(str(self.project), got["id"], "rejected", "console", now=self.now)
        self.assertEqual(self.proposals(), [])
        self.assertFalse(self.staging.exists())

    def test_revoked_signature_or_new_revision_stops_the_next_publish_but_not_withdrawal(self):
        """Bug: a staged packet proposal keeps its clearance after G's key is revoked or the packet changes."""
        ident = self.signed()
        prop = ps.stage(str(self.project), ident, staging=self.staging)["proposal_id"]
        withdrawn = publish.rollback(self.root, prop, staging=self.staging, reason="synthetic withdrawal")
        self.assertTrue(withdrawn["withdrawn"])
        with mock.patch.object(approval, "verify", side_effect=approval.ApprovalError("revoked")):
            with self.assertRaises(publish.PublishError) as caught:
                publish.publish(self.root, prop, staging=self.staging)
        self.assertEqual(caught.exception.args[0], ps.NOT_CURRENT)
        pp.propose(str(self.project), finding(text="Example PD issued three permits on 2026-11-04."), now=self.now)
        with self.assertRaises(publish.PublishError) as caught:
            publish.publish(self.root, prop, staging=self.staging)
        self.assertEqual(caught.exception.args[0], ps.NOT_CURRENT)
        current = json.loads((self.staging / "current.json").read_bytes())
        self.assertEqual((current["proposals"], list(current["withdrawn"])), ({}, [prop]))

    def written(self):
        ident = self.signed()
        switch = pp.switch_payload(str(self.project))
        pp.enable(str(self.project), f"SIG:g@example.invalid:{switch.hex()}", now=self.now)
        self.assertEqual(pp.write_change(str(self.project), ident, now=self.now)["result"], "written")
        return ident

    def test_expired_written_packet_is_not_staged(self):
        """Bug: a written packet revision stays stageable forever, past its approval expiry."""
        ident = self.written()
        with self.assertRaises(pp.PacketError) as caught:
            ps.stage(str(self.project), ident, staging=self.staging, now=self.now + pp.EXPIRY_SECONDS + 1)
        self.assertEqual(caught.exception.code, "packet_expired")
        self.assertEqual(self.proposals(), [])
        self.assertFalse(self.staging.exists())

    def test_expired_written_packet_is_not_republished(self):
        """Bug: a staged written packet passes the publish-time recheck after its approval expired."""
        later = self.now + pp.EXPIRY_SECONDS + 1
        ident = self.written()
        prop = ps.stage(str(self.project), ident, staging=self.staging)["proposal_id"]
        publish.rollback(self.root, prop, staging=self.staging, reason="synthetic withdrawal")
        with mock.patch.object(ps, "time", mock.Mock(time=mock.Mock(return_value=later))):
            with self.assertRaises(publish.PublishError) as caught:
                publish.publish(self.root, prop, staging=self.staging)
        self.assertEqual(caught.exception.args[0], ps.NOT_CURRENT)

    def test_changed_proposal_file_is_refused_not_overwritten(self):
        """Bug: a re-run silently rebinds an existing proposal to different bytes."""
        ident = self.signed()
        prop = ps.stage(str(self.project), ident, staging=self.staging)["proposal_id"]
        with store.ledger(self.root / "ledger.sqlite") as con:
            con.execute("UPDATE proposals SET owner_approval='none',approved_content_sha256=NULL,"
                        "manifest_sha256=? WHERE id=?", ("0" * 64, prop))
            con.commit()
        with self.assertRaises(publish.PublishError) as caught:
            ps.stage(str(self.project), ident, staging=self.staging)
        self.assertEqual(caught.exception.args[0], "packet_proposal_changed")

    def test_cli_prints_ids_only_and_refuses_with_a_code(self):
        """Bug: the command leaks packet text, or exits 0 on a refusal."""
        self.assertEqual(cli.COMMANDS["packet-stage"], ("packet_staging", "main"))
        ident = self.signed()
        with mock.patch("sys.stdout") as stdout:
            self.assertEqual(ps.main(["--project", str(self.project), "--id", ident, "--staging", str(self.staging)]), 0)
        printed = "".join(call.args[0] for call in stdout.write.call_args_list)
        self.assertNotIn("encroachment", printed)
        self.assertEqual(json.loads(printed)["proposal_id"], ps.proposal_id(ident, 0))
        with mock.patch("sys.stderr") as stderr:
            self.assertEqual(ps.main(["--project", str(self.project), "--id", "0" * 16, "--staging", str(self.staging)]), 1)
        self.assertEqual("".join(call.args[0] for call in stderr.write.call_args_list).strip(), "packet_unknown")


if __name__ == "__main__":
    unittest.main()
