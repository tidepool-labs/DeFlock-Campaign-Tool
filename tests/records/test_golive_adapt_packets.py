import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest import mock

from campaign_tool import approval
from campaign_tool.records import golive_adapt_packets as adapter
from campaign_tool.records import golive_evidence, golive_ledger, public_packets as pp, publish, run_stages

T0 = 1_793_000_000
SHA = "a" * 64
CONTENT = "c" * 64
VERSION = "v-" + "1" * 32
PROPOSAL = "prop_example"
PUBLISHED = datetime.fromtimestamp(T0 + 120, timezone.utc).isoformat()  # publish.now() shape
STAGING = ("current.json", "manifest.json", "proposal.manifest.json")
OBSERVED = datetime.fromtimestamp(T0 + 3600, timezone.utc)
OBSERVED_TEXT = OBSERVED.strftime("%Y-%m-%dT%H:%M:%SZ")


def fake_verify(data, signature):
    # stand-in verifier (as in test_public_packets): "SIG:<principal>:<hex of exact payload>"
    if not signature.startswith("SIG:") or signature.split(":")[2] != data.hex():
        raise approval.ApprovalError("bad")
    return signature.split(":")[1]


def doc(**extra):
    return {"kind": "document", "agency_key": "ex-pd", "request_id": "r1", "source": "doc-1", "title": "Policy released",
            "text": "Example PD released its ALPR policy on 2026-11-03.",
            "documents": [{"sha256": SHA, "date_received": "2026-11-03", "redaction_ids": ["red-1"]}], **extra}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()  # mkdtemp roots are private (0700)
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        patcher = mock.patch.object(pp.approval, "verify", fake_verify)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.project = os.path.join(self.root, "p")
        pp.init(self.project)

    def propose(self, now=T0, **extra):
        return pp.propose(self.project, doc(**extra), now=now)["id"]

    def approve(self, ident, now=T0):
        payload = pp.payload(self.project, ident)
        pp.approve(self.project, ident, f"SIG:g@x:{payload.hex()}", now=now)

    def written(self):
        ident = self.propose()
        self.approve(ident)
        payload = pp.switch_payload(self.project)
        pp.enable(self.project, f"SIG:g@x:{payload.hex()}", now=T0)
        pp.write_change(self.project, ident, now=T0 + 60)
        return ident

    def raw(self):
        with open(os.path.join(self.project, pp.JOURNAL), "rb") as stream:
            return stream.read()

    def staging(self, raw=None):
        """Synthetic staging copies for the journal's written packet, shaped exactly as publish.publish writes them:
        current.json, the current publish release manifest and the private proposal manifest it authorizes."""
        try:
            rows = pp.fold(adapter._events(raw if raw is not None else self.raw())).values()
        except ValueError:  # a damaged copy: bind the staging copies to the intact project journal instead
            rows = pp.fold(adapter._events(self.raw())).values()
        digest = next((r["file_sha256"] for r in rows if r["status"] == "written"), SHA)
        proposal = {"original_sha256": SHA, "site_change_sha256": digest}
        release = {"schema": "records-staging-release-v2", "version": VERSION, "proposal_id": PROPOSAL,
                   "action": "publish", "content_sha256": CONTENT, "previous_version": None, "published_at": PUBLISHED,
                   "publisher": "test", "restored_from": None,
                   "authority": {"approved_content_sha256": CONTENT, "manifest_sha256": None,
                                 "privacy_receipt_sha256": SHA, "independent_receipt_sha256": None}}
        current = {"schema": "records-staging-current-v1", "proposals": {PROPOSAL: {
            "version": VERSION, "content_sha256": CONTENT, "previous_version": None, "published_at": PUBLISHED}}}
        return current, release, proposal

    @staticmethod
    def encode(current, release, proposal, bind=True):
        """Bytes as publish writes them; ``bind`` sets the release authority to the proposal manifest's digest."""
        raw_proposal = publish.encoded(proposal)
        if bind:
            release = {**release, "authority": {**release["authority"],
                                                "manifest_sha256": hashlib.sha256(raw_proposal).hexdigest()}}
        return publish.encoded(current), publish.encoded(release), raw_proposal

    def staged(self, raw=None):
        return self.encode(*self.staging(raw))

    def copy(self, raw, name="copy", staged=None):
        directory = os.path.join(self.root, name)
        os.makedirs(directory, mode=0o700)
        path = os.path.join(directory, "public-packets.jsonl")
        for file, data in zip((path, *STAGING), (raw, *(staged or self.staged(raw)))):
            if data is not None:
                with open(os.path.join(directory, file), "wb") as stream:
                    stream.write(data)
        return path

    @staticmethod
    def staging_args(path):
        directory = os.path.dirname(path)
        return [arg for flag, name in zip(("--staging-current", "--release-manifest", "--proposal-manifest"), STAGING)
                for arg in (flag, os.path.join(directory, name))]

    def run_main(self, path, observed=OBSERVED_TEXT, *extra):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = adapter.main([path, *self.staging_args(path), "--observed-at", observed, *extra])
        return status, out.getvalue(), err.getvalue()

    def refused(self, path, observed=OBSERVED_TEXT):
        self.assertEqual(self.run_main(path, observed, "--json"), (2, "", adapter.CODE + "\n"))


class WrittenPacketTests(Base):
    def test_c1_c2_written_signed_packet_is_stage_17_live(self):
        """C1/C2 (a): a journal built by the module's own writers yields the pass row the ledger reads as stage 17 live.
        Bug caught: wrong stage/kind/actor/source schema, or hashing something other than the copied bytes."""
        self.written()
        raw = self.raw()
        row = adapter.records(raw, OBSERVED, *self.staged())
        self.assertEqual(row, {
            "schema": "records-golive-evidence-v1", "stage": "17", "kind": "live", "result": "pass",
            "recorded_at": "2026-10-26T07:35:20Z", "engine": None, "actor": "operator", "codes": [],
            "source": {"schema": "records-public-packets-v1", "sha256": hashlib.sha256(raw).hexdigest(),
                       "name": "public-packets.jsonl"}})
        # recorded at the later of the last journal event (T0+60) and the staging release (T0+120)
        self.assertEqual(datetime.fromtimestamp(T0 + 120, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), row["recorded_at"])
        golive_evidence.validate(row)
        stage = next(r for r in golive_ledger.build([], [row], OBSERVED) if r["stage"] == "17")
        self.assertEqual((stage["state"], stage["live"]["status"]), ("LIVE", "evidence"))
        status, out, err = self.run_main(self.copy(raw), OBSERVED_TEXT, "--json")
        self.assertEqual((status, json.loads(out), err), (0, [row], ""))

    def test_c2_unwritten_packets_are_refused(self):
        """C2/C3 (b): proposed, approved-only, rejected and cancelled packets are not stage 17 proof.
        Bug caught: treating any approved/proposed packet (or any journal at all) as a written one."""
        self.propose(source="p1")
        approved = self.propose(source="p2")
        self.approve(approved)
        stopped = self.propose(source="p3")
        pp.decide(self.project, stopped, "rejected", "g", now=T0)
        withdrawn = self.propose(source="p4")
        pp.decide(self.project, withdrawn, "cancelled", "g", now=T0)
        self.assertEqual({r["status"] for r in pp.fold(adapter._events(self.raw())).values()},
                         {"proposed", "approved", "rejected", "cancelled"})
        self.refused(self.copy(self.raw()))
        with self.assertRaises(ValueError):
            adapter.records(self.raw(), OBSERVED, *self.staged())

    def test_c2_superseded_written_revision_is_refused(self):
        """C2: a later revision of a written packet voids it; its old written event must not count.
        Bug caught: scanning raw `written` events instead of folding the journal."""
        self.written()
        pp.propose(self.project, doc(text="Example PD released an updated ALPR policy on 2026-11-04."), now=T0 + 90)
        self.refused(self.copy(self.raw()))

    def test_c2_future_event_is_refused_and_older_one_passes(self):
        """C2: recorded time must not be in the future; the same journal passes once observed-at has caught up.
        Bug caught: no future check, or comparing against the real clock only (a forged observed-at hides it)."""
        self.written()
        path = self.copy(self.raw())
        early = datetime.fromtimestamp(T0 + 59, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.refused(path, early)
        self.assertEqual(self.run_main(path, OBSERVED_TEXT)[0], 0)
        self.refused(path, "2999-01-01T00:00:00Z")
        self.refused(path, "yesterday")


class RefusalTests(Base):
    def test_c3_sandbox_marker_is_refused_and_control_passes(self):
        """C3 (c): a journal copied beside the rehearsal marker is refused; the identical bytes elsewhere pass.
        Bug caught: rehearsal sandbox journals counted as live evidence."""
        self.written()
        raw = self.raw()
        path = self.copy(raw, "sandbox")
        self.assertEqual(self.run_main(path)[0], 0)
        with open(os.path.join(os.path.dirname(path), run_stages.SANDBOX_MARKER), "w"):
            pass
        self.refused(path)

    def test_c3_tampered_or_gapped_journal_is_refused(self):
        """C3 (d): any edited, reformatted, gapped or truncated journal is refused.
        Bug caught: trusting lines without the schema/seq/digest check, so a forged `written` line passes."""
        self.written()
        raw = self.raw()
        lines = raw.split(b"\n")[:-1]
        by_event = {json.loads(line)["event"]: i for i, line in enumerate(lines)}

        def edit(index, **changes):
            event = json.loads(lines[index])
            event.update(changes)
            return lines[:index] + [adapter._canon(event).encode()] + lines[index + 1:]

        def packet_text(index):
            event = json.loads(lines[index])
            event["packet"]["text"] = "Example PD released nothing."
            return lines[:index] + [adapter._canon(event).encode()] + lines[index + 1:]

        cases = {
            "gap in seq": lines[:by_event["approved"]] + lines[by_event["approved"] + 1:],
            "duplicate seq": lines + [lines[-1]],
            "edited packet text": packet_text(by_event["packet"]),
            "wrong schema": edit(by_event["packet"], schema="records-public-packets-v2"),
            "bad file hash": edit(by_event["written"], file_sha256="G" * 64),
            "missing file hash": edit(by_event["written"], file_sha256=None),
            "empty signature": edit(by_event["approved"], signature=""),
            "wrong time label": edit(by_event["written"], at="2026-10-26T06:14:21Z"),
            "unknown event": edit(by_event["written"], event="deployed"),
            "list-typed event": edit(by_event["written"], event=[]),
            "dict-typed event": edit(by_event["written"], event={}),
            "list-typed file": edit(by_event["written"], file=[]),
            "dict-typed signature": edit(by_event["approved"], signature={}),
            "list-typed id": edit(by_event["approved"], id=[]),
            "reformatted line": lines[:1] + [lines[1].replace(b":", b": ", 1)] + lines[2:],
            "not json": lines[:-1] + [b"{nope"],
        }
        for label, edited in cases.items():
            with self.subTest(label):
                self.refused(self.copy(b"\n".join(edited) + b"\n", "t-" + label.replace(" ", "-")))
        for label, damaged in {"no newline": raw[:-1], "empty": b"", "blank line": raw + b"\n"}.items():
            with self.subTest(label):
                self.refused(self.copy(damaged, "t-" + label.replace(" ", "-")))

    def test_c3_malformed_or_unplaceable_events_are_refused(self):
        """C3: fold() skips any line it cannot place and reads placed lines unchecked, so a bug trusting it turns a
        damaged copy (a canonical `approved` line with no id/revision/principal/signature appended to a written
        journal, an orphan or stale transition, a transition out of order) into stage 17 live evidence."""
        ident = self.written()
        raw = self.raw()
        lines = raw.split(b"\n")[:-1]
        signature = next(json.loads(line) for line in lines if json.loads(line)["event"] == "approved")["signature"]
        gone = object()
        ts = T0 + 120

        def append(**fields):
            base = {"schema": pp.SCHEMA, "seq": len(lines), "ts": ts, "event": "rejected", "id": ident, "revision": 0,
                    "actor": "g", "at": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
            event = {k: v for k, v in {**base, **fields}.items() if v is not gone}
            return raw + adapter._canon(event).encode() + b"\n"

        # controls: a well-formed later switch-off line, and an intact journal, are still stage 17 live
        self.assertEqual(adapter.records(raw, OBSERVED, *self.staged())["result"], "pass")
        off = append(event="switch", state="off", principal="g", round=1, id=gone, revision=gone, actor=gone)
        self.assertEqual(adapter.records(off, OBSERVED, *self.staged())["result"], "pass")
        bare = append(event="approved", id=gone, revision=gone, actor=gone)
        self.assertEqual(pp.fold(json.loads(line) for line in bare.split(b"\n")[:-1])[ident]["status"], "written")
        cases = {
            "approved with no id/revision/principal/signature": bare,
            "approved again after written": append(event="approved", actor=gone, principal="g@x", signature=signature),
            "approved without signature": append(event="approved", actor=gone, principal="g@x"),
            "rejected after written": append(),
            "rejected missing revision": append(revision=gone), "rejected stale revision": append(revision=1),
            "rejected orphan id": append(id="0" * 16), "rejected bool revision": append(revision=True),
            "rejected bad actor": append(actor="../x"), "rejected blank reason": append(reason="   "),
            "written twice": append(event="written", actor=gone, file="site-changes/x.json", file_sha256=SHA),
            "written orphan": append(event="written", actor=gone, id="0" * 16, file="x.json", file_sha256=SHA),
            "switch bad state": append(event="switch", state="maybe", principal="g", round=1, id=gone, revision=gone,
                                       actor=gone),
            "switch on unsigned": append(event="switch", state="on", principal="g@x", round=1, id=gone, revision=gone,
                                         actor=gone),
            "switch without round": append(event="switch", state="off", principal="g", id=gone, revision=gone,
                                           actor=gone),
            "packet revision skipped": append(event="packet", revision=5, actor=gone, packet=doc(),
                                              digest=hashlib.sha256(adapter._canon(doc()).encode()).hexdigest()),
        }
        for label, data in cases.items():
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    adapter.records(data, OBSERVED, *self.staged())
                self.refused(self.copy(data, "m-" + label.replace(" ", "-").replace("/", "-")))

    def test_c3_c4_refusal_echoes_nothing_and_writes_nothing(self):
        """C3/C4: refusals print only the one code, even for odd paths and arguments; the input is never modified.
        Bug caught: echoing a path/journal text from OSError, argparse or ValueError messages."""
        self.written()
        secret = os.path.join(self.root, "secret-agency-name")
        before = self.raw()
        real = self.copy(before, "real")
        args = self.staging_args(real)
        self.assertEqual(self.run_main(real)[0], 0)  # control: these staging copies pass with the intact journal
        cases = [[secret, *args, "--observed-at", OBSERVED_TEXT],
                 [self.copy(b"{secret-text\n", "junk"), *args, "--observed-at", OBSERVED_TEXT],
                 [secret + "/x", "--bogus-" + secret], [real, *args, "--observed-at"], [],
                 [real, *args[:3], secret, *args[4:], "--observed-at", OBSERVED_TEXT]]
        os.symlink(real, os.path.join(self.root, "link.jsonl"))
        cases.append([os.path.join(self.root, "link.jsonl"), *args, "--observed-at", OBSERVED_TEXT])
        cases.append([os.path.dirname(real), *args, "--observed-at", OBSERVED_TEXT])
        for argv in cases:
            with self.subTest(argv=len(argv)):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    try:
                        status = adapter.main(argv)
                    except SystemExit as exc:
                        status = exc.code
                self.assertEqual((status, out.getvalue(), err.getvalue()), (2, "", adapter.CODE + "\n"))
        self.assertEqual(self.raw(), before)

    def test_c4_read_only_never_signs_approves_or_writes(self):
        """C4: running the adapter leaves the copy and its directory untouched and never calls the approval layer.
        Bug caught: reusing pp.status/approve/write_change (which lock, sign or write) instead of a pure fold."""
        self.written()
        path = self.copy(self.raw(), "ro")
        def state():
            with open(path, "rb") as stream:
                return stream.read(), sorted(os.listdir(os.path.dirname(path)))
        before = state()
        with mock.patch.object(pp.approval, "verify", side_effect=AssertionError("approval used")), \
                mock.patch.object(pp, "_Locked", side_effect=AssertionError("project opened")):
            self.assertEqual(self.run_main(path)[0], 0)
        self.assertEqual(state(), before)


class StagingTests(Base):
    """WP-17-1: a written packet is stage 17 only while its exact approved bytes are the current staging release."""

    def setUp(self):
        super().setUp()
        self.written()

    def assert_staging_refused(self, current, release, proposal, bind=True, label="s"):
        staged = self.encode(current, release, proposal, bind)
        with self.assertRaises(ValueError):
            adapter.records(self.raw(), OBSERVED, *staged)
        self.refused(self.copy(self.raw(), label, staged))

    def test_withdrawn_or_rolled_back_release_is_refused(self):
        """Withdrawal: after publish.rollback, current.json drops the proposal and lists it under `withdrawn`, and the
        newest release manifest is a rollback with no content. Bug caught: a staged-then-WITHDRAWN packet still
        yielding a stage-17 pass row because only the packet journal was read (the #1996 C4c gap)."""
        current, release, proposal = self.staging()
        self.assertEqual(self.run_main(self.copy(self.raw(), "control"))[0], 0)
        gone = {**current, "proposals": {}, "withdrawn": {PROPOSAL: {"version": "v-" + "2" * 32,
                                                                    "rolled_back_from": VERSION, "reason": "x"}}}
        self.assert_staging_refused(gone, release, proposal, label="withdrawn")
        both = {**current, "withdrawn": gone["withdrawn"]}  # listed live and withdrawn at once: still refused
        self.assert_staging_refused(both, release, proposal, label="both")
        rollback = {**release, "version": "v-" + "2" * 32, "action": "rollback", "content_sha256": None,
                    "previous_version": VERSION}
        self.assert_staging_refused(gone, rollback, proposal, label="rollback")
        # a rollback that restores earlier content is not the approved publication either (action, not fields)
        restored = {**release, "action": "rollback", "restored_from": "v-" + "0" * 32}
        self.assert_staging_refused(current, restored, proposal, label="restored")

    def test_release_that_is_not_current_is_refused(self):
        """A superseded or foreign release: current.json names a different version or content for the proposal, or a
        different proposal altogether. Bug caught: accepting any historical publish manifest from releases/."""
        current, release, proposal = self.staging()
        entry = current["proposals"][PROPOSAL]
        cases = {"later version": {PROPOSAL: {**entry, "version": "v-" + "3" * 32}},
                 "other content": {PROPOSAL: {**entry, "content_sha256": "d" * 64}},
                 "other proposal": {"prop_other": entry}, "empty": {}}
        for label, proposals in cases.items():
            with self.subTest(label):
                self.assert_staging_refused({**current, "proposals": proposals}, release, proposal,
                                            label="nc-" + label.replace(" ", "-"))

    def test_wrong_digest_is_refused(self):
        """Wrong digest: the release authority approved other bytes, the release authorizes another proposal manifest,
        or the proposal's site-change digest is not the written packet's file digest. Bug caught: binding by id only."""
        current, release, proposal = self.staging()
        authority = release["authority"]
        self.assert_staging_refused(current, {**release, "authority": {**authority, "approved_content_sha256": "d" * 64}},
                                    proposal, label="approved")
        self.assert_staging_refused(current, release, proposal, bind=False, label="unbound")
        self.assert_staging_refused(current, release, {**proposal, "site_change_sha256": "e" * 64}, label="site")
        self.assert_staging_refused(current, release, {k: v for k, v in proposal.items() if k != "site_change_sha256"},
                                    label="nosite")
        staged = list(self.staged())
        staged[2] = staged[2] + b" "  # same JSON, other bytes: the authority binds the exact manifest bytes
        with self.assertRaises(ValueError):
            adapter.records(self.raw(), OBSERVED, *staged)

    def test_proposal_digest_is_validated_before_lookup(self):
        """An invalid digest must be refused before reaching the packet digest index."""
        current, release, proposal = self.staging()
        written = mock.MagicMock()
        written.__contains__.return_value = False
        for value in ("not-a-digest", "", 0, None):
            with self.subTest(value=value):
                written.reset_mock()
                bad_proposal = {**proposal, "site_change_sha256": value}
                with self.assertRaises(ValueError):
                    adapter._staged(written, *self.encode(current, release, bad_proposal), OBSERVED)
                written.__contains__.assert_not_called()
                self.assert_staging_refused(current, release, bad_proposal, label=f"format-{value}")

    def test_absent_or_malformed_staging_is_refused(self):
        """Absent stage: a missing staging copy, a release that is not publish/correct, an unknown schema, a synthetic
        rehearsal manifest, or a release time that is naive or after observed-at. Bug caught: defaulting when absent."""
        current, release, proposal = self.staging()
        for index, name in enumerate(STAGING):
            with self.subTest(missing=name):
                staged = list(self.staged())
                staged[index] = None  # type: ignore[call-overload]  # copy() skips writing a None member
                self.refused(self.copy(self.raw(), "absent-" + name, staged))
                staged[index] = b""
                with self.assertRaises(ValueError):
                    adapter.records(self.raw(), OBSERVED, *staged)
        late = datetime.fromtimestamp(T0 + 3601, timezone.utc).isoformat()
        cases = {
            "approve-only action": (current, {**release, "action": "approve"}, proposal),
            "release schema": (current, {**release, "schema": "records-staging-release-v1"}, proposal),
            "current schema": ({**current, "schema": "records-staging-current-v2"}, release, proposal),
            "synthetic rehearsal": (current, release, {**proposal, "synthetic_rehearsal": True}),
            "naive time": (current, {**release, "published_at": PUBLISHED[:-6]}, proposal),
            "future time": (current, {**release, "published_at": late}, proposal),
            "no authority": (current, {k: v for k, v in release.items() if k != "authority"}, proposal, False),
        }
        for label, parts in cases.items():
            with self.subTest(label):
                self.assert_staging_refused(*parts, label="bad-" + label.replace(" ", "-"))
        for label, data in {"list": b"[]", "not json": b"{nope", "nan": b'{"x": NaN}'}.items():
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    adapter.records(self.raw(), OBSERVED, data, *self.staged()[1:])

    def test_sandbox_marker_beside_a_staging_copy_is_refused(self):
        """A staging copy taken from a rehearsal sandbox (marker beside it) is refused like a sandbox journal."""
        path = self.copy(self.raw(), "marked")
        self.assertEqual(self.run_main(path)[0], 0)
        elsewhere = os.path.join(self.root, "marked-staging")
        os.makedirs(elsewhere, mode=0o700)
        args = self.staging_args(path)
        moved = os.path.join(elsewhere, STAGING[1])
        os.rename(args[3], moved)
        with open(os.path.join(elsewhere, run_stages.SANDBOX_MARKER), "w"):
            pass
        argv = [path, *args[:3], moved, *args[4:], "--observed-at", OBSERVED_TEXT, "--json"]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = adapter.main(argv)
        self.assertEqual((status, out.getvalue(), err.getvalue()), (2, "", adapter.CODE + "\n"))


class RealStagingTests(unittest.TestCase):
    """The real publisher's own files (offline stage-17 rehearsal driver): staged passes, withdrawn refuses."""

    def test_real_publish_then_rollback(self):
        """Approved-packet positive then withdrawal on files written by publish.publish/rollback themselves.
        The rehearsal marks its proposal manifest `synthetic_rehearsal`; that marked manifest is refused, so the
        positive drops only that marker before publish (the authority then binds the unmarked bytes)."""
        from pathlib import Path
        from campaign_tool.records import rehearse_packets as driver
        temp = self.enterContext(tempfile.TemporaryDirectory())
        sandbox = Path(temp).resolve() / "s17"
        sandbox.mkdir(mode=0o700)
        original = driver._json

        def unmarked(path, value):
            if str(path).endswith(".manifest.json"):
                value = {k: v for k, v in value.items() if k != "synthetic_rehearsal"}
            return original(path, value)

        r = driver._Rehearsal(sandbox)
        r.propose()
        with mock.patch.object(driver, "_json", unmarked):
            r.approve_signed()
        r.stage_release()
        r.staged_files()
        journal = (r.project / pp.JOURNAL).read_bytes()
        proposal = (r.root / "proposals/private" / (r.proposal + ".manifest.json")).read_bytes()
        release = r._release_manifest(r.release["version"]).read_bytes()
        staged = (r.site / "current.json").read_bytes()
        now = datetime.now(timezone.utc)
        row = adapter.records(journal, now, staged, release, proposal)
        self.assertEqual((row["stage"], row["kind"], row["result"]), ("17", "live", "pass"))
        r.rollback()
        r.verify_rollback()
        withdrawn = (r.site / "current.json").read_bytes()
        rolled = r._release_manifest(r.rolled["version"]).read_bytes()
        for label, files in {"withdrawn current": (withdrawn, release, proposal),
                             "rollback manifest": (withdrawn, rolled, proposal),
                             "rollback manifest, old current": (staged, rolled, proposal)}.items():
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    adapter.records(journal, datetime.now(timezone.utc), *files)
        marked = json.loads(proposal)
        marked["synthetic_rehearsal"] = True
        with self.assertRaises(ValueError):
            adapter.records(journal, now, staged, release, publish.encoded(marked))


if __name__ == "__main__":
    unittest.main()
