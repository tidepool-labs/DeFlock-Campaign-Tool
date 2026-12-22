"""DFGL-07g: the analysis tick turns each PUBLIC-OK finding of a DONE review into a finding packet in the host outbox."""
import contextlib
import copy
import csv
import datetime
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from campaign_tool import approval, law
from campaign_tool.records import analysis_bridge as bridge, ask_gate, finding_review as fr, public_packets as pp
from tests.approval_signing import Signer
from tests.flock import test_review as tr
from tests.records import test_analysis_bridge as tb, test_analysis_tick as tt

REPO, FACTS_TOOL = tt.REPO, tt.REPO / "tools" / "flock_facts.py"
BANNED = "The sample department violated the access law."


def facts_module():
    spec = importlib.util.spec_from_file_location("_packet_test_facts", FACTS_TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BUILT = {}  # (claim, at) -> the last fixture this process built for them (PacketOutboxTests.start)


def read_tree(root):
    """{relative path: (mode, mtime_ns, bytes; None for a directory)}, parents first; None if anything else is in the tree."""
    tree = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            return None
        tree[str(path.relative_to(root))] = (stat.S_IMODE(info.st_mode), info.st_mtime_ns,
                                             None if stat.S_ISDIR(info.st_mode) else path.read_bytes())
    return tree


def write_tree(root, tree):
    """The same files, modes and times again under an empty `root` (the review fingerprints its inputs by size and mtime)."""
    for rel, (_, _, data) in tree.items():
        if data is None:
            (root / rel).mkdir(mode=0o700)
        else:
            with open(os.open(root / rel, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
                handle.write(data)
    for rel, (mode, mtime, _) in reversed(list(tree.items())):
        os.chmod(root / rel, mode)
        os.utime(root / rel, ns=(mtime, mtime))


def plain(case):
    """What a hand-off changes on a fixture object besides files: its counters and the lists of what it ran and printed."""
    return copy.deepcopy({k: v for k, v in vars(case).items()
                          if not k.startswith("_") and isinstance(v, (int, float, str, list, tuple, dict, set))})


def seams():
    """Every attribute of the loaded project modules and of their classes. A fixture built while a caller had one of them
    patched (test_analysis_ocr_flags patches `document`) is only for that caller: a kept build is used again only while
    each attribute is still the same object. Read before the build, so the patches start() makes itself are not in it;
    the modules the hand-off loads on its way are added after it. A value changed in place and a patched
    standard-library name are not seen."""
    owners = [m for name, m in list(sys.modules.items()) if m and name.split(".")[0] in ("campaign_tool", "tests", "tools")]
    owners += [v for m in owners for v in list(vars(m).values()) if isinstance(v, type) and v.__module__ == m.__name__]
    return [(owner, key, value) for owner in owners for key, value in list(vars(owner).items()) if not key.startswith("__")]


def refusal(owner, key, called):
    """What stands in for a function the caller listed as uncalled while a hand-off is built: it notes the call and fails."""
    def refuse(*args, **kwargs):
        called.append("%s.%s" % (owner.__name__, key))
        raise AssertionError("the hand-off called %s.%s, which its caller listed as uncalled" % (owner.__name__, key))
    return refuse


class PacketOutboxTests(unittest.TestCase):
    def start(self, claim=None, at="2026-11-02T18:00:00Z", uncalled=()):
        """A tick fixture whose facts cite the real received document (its sha) and whose fact ids are recomputed for it.

        The hand-off to DONE starts about 45 child processes. The last one this process built for (claim, at) is kept in
        memory with its paths; a later call makes the same directories again and puts the same files, modes and times back
        instead of replaying it. A call replays it when the day or the environment has changed, when a project name is
        patched differently than at that build (see seams), when either directory exists (another fixture is alive) or when
        RECORDS_FRESH_HANDOFF is set. test_analysis_tick owns the hand-off and always replays it.

        Two kinds of names are left out of that comparison, because a build never sees the caller's value of them. The
        approver's names: start() puts its own approver in place before the first build step. And the functions a caller
        lists in `uncalled`, (owner, name) pairs it has replaced for its own project: while a build runs each is replaced
        by one that fails, and a build that called one fails here.

        A start() that fails runs the cleanups it has registered before it raises: a caller registers this fixture's
        cleanups only after start() has returned, so nothing else would remove the key, the trust and the patches.
        """
        for owner, key in uncalled:
            self.assertTrue(callable(vars(owner)[key]), "%s.%s: only a call can be refused, not a value that is read" % (owner.__name__, key))
        try:
            with contextlib.ExitStack() as refusing:  # ends with start(): the caller's own functions are back for its test
                self._start(claim, at, uncalled, refusing)
        except BaseException:
            self.doCleanups()
            raise

    def _start(self, claim, at, uncalled, refusing):
        mark = {"day": (datetime.date.today(), datetime.datetime.now(datetime.timezone.utc).date()), "environ": dict(os.environ),
                "seams": seams()}
        fresh = bool(os.environ.get("RECORDS_FRESH_HANDOFF"))
        kept = None if fresh else BUILT.get((claim, at))
        if kept and (kept["day"] != mark["day"] or kept["environ"] != mark["environ"] or kept["home"].exists() or kept["tmp"].exists()
                     or any(vars(owner).get(key) is not value for owner, key, value in kept["seams"])):
            kept = None
        self.t = tt.AnalysisTickTests("test_command_is_registered_and_lane_off_writes_nothing")
        self.signer = Signer()  # the throwaway human approver of findings; trusted in this process only
        self.addCleanup(self.signer.close)
        trust = self.signer.trust()
        trust.__enter__()
        self.addCleanup(trust.__exit__, None, None, None)
        called = []
        if not kept:
            for owner, key in uncalled:
                refusing.enter_context(patch.object(owner, key, refusal(owner, key, called)))
        # From here to the end of the build these names are start()'s, whatever the caller had there.
        mark["seams"] = [seam for seam in mark["seams"] if vars(seam[0]).get(seam[1]) is seam[2]]
        if kept:
            home, digest = kept["home"], kept["digest"]
            home.mkdir(mode=0o700)
            self.addCleanup(shutil.rmtree, home)
            write_tree(home, kept["fixtures"])
            fixtures = home / "flock"
        else:
            scratch = tempfile.TemporaryDirectory()
            self.addCleanup(scratch.cleanup)
            home = Path(scratch.name)
            fixtures = home / "flock"
            shutil.copytree(tr.FIX, fixtures)
            probe = tb.AnalysisBridgeTests("test_dry_run_writes_nothing_and_the_run_store_is_never_modified")
            probe.setUp()
            digest = probe.document(tb.PAGES, tb.AGY)[0]
            probe.doCleanups()
            module, old = facts_module(), "b" * 64
            with open(fixtures / "compare-facts.csv", newline="") as handle:
                rows = list(csv.DictReader(handle))
            ids = {module.fact_id(r): module.fact_id(dict(r, source_sha256=digest)) for r in rows}
            for path in fixtures.rglob("*"):
                if path.is_file() and path.suffix in (".csv", ".json", ".txt", ".md"):
                    text = path.read_text().replace(old, digest)
                    for was, now in ids.items():
                        text = text.replace(was, now)
                    if claim and path.name == "findings-sample.csv":
                        text = text.replace("The sample search log has no search-purpose field.", claim)
                    path.write_text(text)
        patcher = patch.object(tr, "FIX", fixtures)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.t.doCleanups)  # before the set-up: one that fails half way has cleanups of its own
        with patch.object(tb.AnalysisBridgeTests, "TMP", kept and kept["tmp"]):
            self.t.setUp()
        rows = "request,doc_id,title,sha256,analysis_only\nREQ-101,1,doc.pdf,%s,no\n" % digest
        tr.write_stub(self.t.method, "inventory", "Path(a[1]).mkdir(parents=True, exist_ok=True); (Path(a[1]) / 'INVENTORY.csv').write_text(%r); sys.exit(0)" % rows)
        if at != "2026-11-02T18:00:00Z":
            first = self.t.sync_agency
            self.t.sync_agency = lambda *a, **k: first(*a, at=at, **k)
        self.digest, self.root = digest, self.t.root
        if kept:
            shutil.rmtree(self.t.b.tmp)
            self.t.b.tmp.mkdir(mode=0o700)
            write_tree(self.t.b.tmp, kept["tree"])
            vars(self.t).update(copy.deepcopy(kept["t"]))
            vars(self.t.b).update(copy.deepcopy(kept["b"]))
            self.out = kept["out"]
        else:
            self.out = self.t.handoff()
            self.assertEqual(called, [], "the hand-off called a name its caller listed as uncalled")
            tree, held = read_tree(self.t.b.tmp), read_tree(home)
            known = {id(owner) for owner, _, _ in mark["seams"]}
            mark["seams"] += [seam for seam in seams() if id(seam[0]) not in known]  # modules the hand-off itself loaded
            if tree and held and not fresh:
                BUILT[(claim, at)] = dict(mark, home=home, tmp=self.t.b.tmp, digest=digest, fixtures=held, tree=tree,
                                          t=plain(self.t), b=plain(self.t.b), out=self.out)
        self.store = self.out / "facts" / "store"
        self.facts = self.store / "agencies" / tt.SLUG / "FACTS.csv"
        self.log = self.facts.with_name("FACT-REVIEWS.csv")
        run = self.out / "compare" / "store" / "agencies" / tt.SLUG / "runs" / json.loads(self.t.config().read_text())["review"]["run_date"]
        with open(run / "FINDINGS.csv", newline="") as handle:
            self.cited = {r["finding_id"]: r["fact_ids"] for r in csv.DictReader(handle)}

    def review(self, finding, status="checked", approve=True):
        """A real second-reviewer fact check; a checked fact also gets the human finding approval (DF2007-05) unless approve=False."""
        done = subprocess.run([sys.executable, "-B", str(FACTS_TOOL), "review", "--store", str(self.store), "--agency", tt.SLUG, "--ids",
                               self.cited[finding], "--set", status, "--reviewer", "second-reviewer", "--note", "n",
                               "--date", datetime.date.today().isoformat()], capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, 0, done.stdout)
        if status == "checked" and approve:
            self.approve_finding(finding)

    def sign_finding(self, finding):
        """-> (the exact payload of the current finding, a throwaway-key signature over it)."""
        (row,) = [r for r in fr.list_findings(self.root, agency=tt.SLUG) if r["finding_id"] == finding]
        return row["payload"], self.signer.sign(row["payload"].encode("utf-8"))

    def approve_finding(self, finding):
        os.chmod(self.root / ".analysis", 0o700)  # the journal's parent must be owner-only, as the CLI's umask makes it
        return fr.approve(self.root, tt.SLUG, finding, self.sign_finding(finding)[1])

    def outbox(self):
        folder = self.root / ".analysis" / "packet-outbox"
        return sorted(folder.glob("*.json")) if folder.is_dir() else []

    def tick(self, expect):
        code, out = self.t.tick()
        self.assertEqual(code, 0, out)
        line = next(x for x in out.splitlines() if x.startswith("%s PACKET_" % tt.SLUG))
        self.assertIn(" " + expect, line)
        return line

    def ledger(self):
        return [json.loads(x) for x in (self.root / ".analysis" / "analysis-ledger.jsonl").read_text().splitlines() if '"packet"' in x]

    def test_unreviewed_is_held_then_a_human_check_stages_one_clean_packet_that_survives_the_next_tick(self):
        self.start()
        self.tick("PACKET_ALL_HELD n=0 held=4 EVIDENCE_FACT_UNREVIEWED=4")
        self.assertEqual(self.outbox(), [])
        self.review("N1")
        checked, reviewed = self.facts.read_bytes(), self.log.read_bytes()
        line = self.tick("PACKET_STAGED")
        self.assertIn("n=1 held=3 EVIDENCE_FACT_UNREVIEWED=3", line)
        (path,) = self.outbox()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        body = json.loads(path.read_text())
        self.assertEqual((body["schema"], body["slug"], body["agency_id"]), ("records-analysis-packet-v2", tt.SLUG, tb.AGY))
        self.assertEqual(path.name, "%s-%s.json" % (tt.SLUG, body["key"][:12]))
        (entry,) = body["packets"]
        packet, prov = entry["packet"], entry["provenance"]
        self.assertEqual(pp.clean(packet), packet)  # the real public_packets.clean accepts it unchanged
        self.assertEqual(packet["documents"], [{"sha256": self.digest, "date_received": "2026-11-02", "source_request": "rq1",
                                                "redaction_ids": [], "use_restriction": False}])
        self.assertEqual([c["ref"] for c in packet["citations"]], ["record %s page 2 (%s)" % (self.digest[:12], self.cited["N1"])])
        self.assertTrue(all(c["verified"] is True for c in packet["citations"]))
        self.assertEqual((packet["request_id"], packet["finding_state"], packet["kind"]), ("rq1", "approved for public", "finding"))
        self.assertTrue(packet["text"].endswith("Research draft - not legal advice. The us-ca law package is draft and unreviewed."))
        self.assertEqual((prov["rule_ids"], prov["withheld_rule_ids"]), ([], ["ca-civ-1798.90.52-access-records"]))
        self.assertEqual(prov["documents"][0]["received_at_source"], "mail_received_at")
        self.assertEqual({h["finding_id"] for h in body["held"]}, {"O1", "A1", "T1"})
        self.tick("PACKET_UNCHANGED")
        self.assertEqual(self.outbox(), [path])
        self.assertEqual((self.facts.read_bytes(), self.log.read_bytes()), (checked, reviewed))  # checked state survives the next tick
        with open(self.facts, newline="") as handle:
            self.assertEqual({r["fact_id"]: r["status"] for r in csv.DictReader(handle)}[self.cited["N1"]], "checked")
        blob = "\n".join(self.t.seen) + (self.root / ".analysis" / "analysis-ledger.jsonl").read_text() + json.dumps(body["held"])
        for private in ("search log", "The ALPR vendor", "Twelve outside agencies", packet["text"][:20]):
            self.assertNotIn(private, blob)

    def test_empty_received_at_holds_the_finding_as_date_unavailable(self):
        self.start(at="")
        self.review("N1")
        self.tick("PACKET_ALL_HELD n=0 held=4 EVIDENCE_DATE_UNAVAILABLE=1 EVIDENCE_FACT_UNREVIEWED=3")
        self.assertEqual(self.outbox(), [])

    def test_banned_legal_wording_is_refused_without_rewriting(self):
        self.start(claim=BANNED)
        self.review("N1")
        self.tick("PACKET_ALL_HELD n=0 held=4 EVIDENCE_FACT_UNREVIEWED=3 EVIDENCE_REFUSED legal_claim_wording=1")
        self.assertEqual(self.outbox(), [])

    def test_a_web_address_in_the_claim_is_refused(self):  # AGE-893: it can be a signed download link
        self.start(claim="The sample log is posted at https://records.example.test/log today.")
        self.review("N1", approve=False)
        self.tick("PACKET_ALL_HELD n=0 held=4 EVIDENCE_FACT_UNREVIEWED=3 EVIDENCE_REFUSED privacy_lint=1")
        self.assertEqual(self.outbox(), [])

    def test_an_unfinished_redaction_of_a_cited_record_holds_the_finding(self):  # AGE-893
        self.start()
        self.review("N1")
        self.tick("PACKET_STAGED")
        folder = self.store / "agencies" / tt.SLUG / "redaction" / self.digest
        folder.mkdir(parents=True, mode=0o700)
        for part in (folder, folder.parent, folder.parent.parent, folder.parent.parent.parent, self.store):
            os.chmod(part, 0o700)
        proposal = folder / "PROPOSAL.json"
        body = {"schema_version": 1, "document_id": "synthetic", "source_sha256": self.digest, "redaction_required": True,
                "proposed": [], "not_detected_note": "", "scan_receipt": "c" * 64, "created_at": "2026-10-30T00:00:00Z"}
        proposal.write_text(json.dumps(body))
        proposal.chmod(0o600)
        line = self.tick("PACKET_WITHDRAW_STAGED")
        self.assertIn(" n=0 held=4 EVIDENCE_FACT_UNREVIEWED=3 EVIDENCE_REDACTION_OPEN=1", line)
        (only,) = self.outbox()  # the file staged before the redaction opened is set aside, never imported
        withdraw = json.loads(only.read_text())
        self.assertEqual((withdraw["packets"], withdraw["redaction_open"]), ([], [self.digest]))
        self.tick("PACKET_UNCHANGED")
        folder.rename(folder.with_name("d" * 64))  # an unfinished redaction of a record this finding does not cite
        self.tick("PACKET_STAGED")
        (staged,) = self.outbox()
        self.assertNotIn("redaction_open", json.loads(staged.read_text()))
        # a cited original whose bytes still match and whose proposal says nothing to redact is not held
        original = self.store / "original.txt"
        original.write_text("synthetic original")
        sha = hashlib.sha256(original.read_bytes()).hexdigest()
        folder = folder.with_name(sha)
        folder.mkdir(mode=0o700)
        facts = {"f1": {"source_sha256": sha, "source_path": str(original)}}
        for required, listed in ((False, []), (True, [sha])):
            (folder / "PROPOSAL.json").write_text(json.dumps(dict(body, source_sha256=sha, redaction_required=required)))
            (folder / "PROPOSAL.json").chmod(0o600)
            self.assertEqual(bridge._redaction_open(facts, self.store, tt.SLUG), listed)

    def test_a_raw_status_edit_is_not_a_review(self):
        self.start()
        self.facts.write_text(self.facts.read_text().replace("unreviewed", "checked"))
        self.tick("PACKET_ALL_HELD n=0 held=4 EVIDENCE_REVIEW_STATE_INVALID=4")
        self.assertEqual(self.outbox(), [])

    def test_a_pending_journal_holds_every_finding(self):
        self.start()
        self.review("N1")
        self.facts.with_name(".FACTS-TXN.json").write_text("{}")
        config = json.loads(self.t.config().read_text())
        outcome, _, _, summary, write = bridge._packets(self.root, tt.SLUG, config)
        self.assertEqual((outcome, summary, write), ("PACKET_ALL_HELD", "n=0 held=4 EVIDENCE_REVIEW_TXN_PENDING=4", None))
        self.t.tick()
        self.assertEqual(self.outbox(), [])

    def test_a_newer_run_without_analysis_ready_does_not_hide_the_older_retained_one(self):
        self.start()
        self.review("N1")
        newer = self.root / ".analysis" / "runs" / "run_20261231T000000Z_dddddddd"
        newer.mkdir()
        (newer / "EXPORT.json").write_text(json.dumps({"analysis_ready": "missing"}))
        outcome, _, _, summary, write = bridge._packets(self.root, tt.SLUG, json.loads(self.t.config().read_text()))
        self.assertEqual((outcome, summary), ("PACKET_STAGED", "n=1 held=3 EVIDENCE_FACT_UNREVIEWED=3"))
        (newer / "analysis-ready.json").write_text("{")  # a present but unreadable newer file is still unavailable
        self.assertEqual(bridge._packets(self.root, tt.SLUG, json.loads(self.t.config().read_text()))[0], "PACKET_ALL_HELD")

    def test_provenance_comes_from_the_one_earliest_received_row_of_a_document(self):
        self.start()
        self.review("N1")
        sources = self.out / "inputs" / "SOURCES.csv"
        with open(sources, newline="") as handle:
            rows = list(csv.DictReader(handle))
        later = dict(rows[0], run_id=tb.R2, received_at="2026-11-01T09:00:00Z", received_at_source="fallback_received_at", request_id="rq1")
        with open(sources, "w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows + [later])
        write = bridge._packets(self.root, tt.SLUG, json.loads(self.t.config().read_text()))[4]
        (entry,) = json.loads(write[2])["packets"]
        self.assertEqual(entry["provenance"]["documents"], [{"sha256": self.digest, "run_id": tb.R2, "received_at": "2026-11-01T09:00:00Z",
                                                             "received_at_source": "fallback_received_at"}])
        self.assertEqual(entry["packet"]["documents"][0]["date_received"], "2026-11-01")

    def test_a_dispute_after_staging_holds_the_finding_and_adds_no_file(self):
        self.start()
        self.review("N1")
        self.tick("PACKET_STAGED")
        self.review("N1", "disputed")
        self.tick("PACKET_ALL_HELD n=0 held=4 EVIDENCE_FACT_DISPUTED=1 EVIDENCE_FACT_UNREVIEWED=3")
        self.assertEqual(len(self.outbox()), 1)

    def test_a_reviewed_package_cites_only_its_verified_rules(self):
        self.start()
        for finding in ("N1", "A1"):
            self.review(finding)
        sources = self.out / "inputs" / "SOURCES.csv"  # DF2007-04: the facts cite pages up to 4, so the synced record must have that many pages
        with open(sources, newline="") as handle:
            rows = list(csv.DictReader(handle))
        with open(sources, "w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(dict(r, pages="6") for r in rows)
        base = Path(tempfile.mkdtemp(dir=self.t.b.tmp))
        for verdict, cited in (("verified", ["Civ. Code § 1798.90.52"]), ("likely", [])):
            package = json.loads((REPO / "jurisdictions" / "us-ca" / "package.json").read_text())
            package.update(status="reviewed", reviewed_by=["Synthetic Reviewer"], reviewed_at="2026-11-01")
            for rule in package["rules"]:
                rule["review"] = verdict if rule["rule_id"] == "ca-civ-1798.90.52-access-records" else "verified"
            (base / verdict / "us-ca").mkdir(parents=True)
            (base / verdict / "us-ca" / "package.json").write_text(json.dumps(package))
            ready = next((self.root / ".analysis" / "runs").glob("*/analysis-ready.json"))
            ready.write_text(ready.read_text().replace('"draft"', '"reviewed"'))
            config = json.loads(self.t.config().read_text())
            with patch.object(law, "JURISDICTIONS", base / verdict):
                outcome, _, _, _, write = bridge._packets(self.root, tt.SLUG, config)
            self.assertEqual(outcome, "PACKET_STAGED")
            body = json.loads(write[2])
            by_finding = {e["provenance"]["finding_id"]: e for e in body["packets"]}
            refs = [c["ref"] for c in by_finding["N1"]["packet"]["citations"] if not c["ref"].startswith("record ")]
            self.assertEqual(refs, cited)
            self.assertEqual(by_finding["N1"]["provenance"]["withheld_rule_ids"], [] if cited else ["ca-civ-1798.90.52-access-records"])
            self.assertFalse(by_finding["N1"]["packet"]["text"].endswith("unreviewed."))
            self.assertEqual(by_finding["A1"]["provenance"]["withheld_policy_refs"], ["P-3ee5198a9319#435.6(c)"])
        outcome = bridge._packets(self.root, tt.SLUG, config)[0]  # the package on disk is draft but the retained ready says reviewed
        self.assertEqual(outcome, "PACKET_ALL_HELD")


class Reached(Exception):
    """Raised in place of a hand-off by KeptHandoffTests when a check only needs to know that a start() got that far."""


class KeptHandoffTests(unittest.TestCase):
    """The copy PacketOutboxTests.start keeps: the same build comes back, and a caller with a patch gets its own hand-off.
    And a start() that fails: nothing of the fixture is left for the tests after it."""

    def counting(self, stop=()):
        """-> a list that grows by one per hand-off. No kept build has seen this patch, so the first start() has to build.
        While `stop` holds anything a hand-off is counted and then abandoned (Reached)."""
        calls, real = [], tt.AnalysisTickTests.handoff
        before = dict(BUILT)
        self.addCleanup(lambda: (BUILT.clear(), BUILT.update(before)))  # the builds made under this test's patches end with it
        environ = patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop("RECORDS_FRESH_HANDOFF", None)

        def handoff(case):
            calls.append(1)
            if stop:
                raise Reached()
            return real(case)

        counting = patch.object(tt.AnalysisTickTests, "handoff", handoff)
        counting.start()
        self.addCleanup(counting.stop)
        return calls

    def test_a_second_start_puts_the_same_build_back_and_a_start_under_a_patch_replays(self):
        calls, document = self.counting(), tb.AnalysisBridgeTests.document

        def started():
            fixture = PacketOutboxTests("test_empty_received_at_holds_the_finding_as_date_unavailable")
            self.addCleanup(fixture.doCleanups)
            fixture.start()
            return fixture, {"directory": fixture.t.b.tmp, "review tree": read_tree(fixture.t.b.tmp),
                             "fixture tree": read_tree(Path(tr.FIX).parent), "tick": plain(fixture.t), "bridge": plain(fixture.t.b),
                             "out": fixture.out, "digest": fixture.digest, "cited": fixture.cited}

        first, built = started()
        self.assertEqual(len(calls), 1)
        os.chmod(first.t.config(), 0o600)  # what a test body does to its fixture: a changed file, a new file, one more verb
        first.t.config().write_text("{}")
        (first.root / "added-by-the-test.txt").write_text("x")
        first.t.verbs.append("dirt")
        first.doCleanups()
        second, again = started()
        self.assertEqual(len(calls), 1)  # not replayed
        for name in built:  # the same paths, names, modes, file times and bytes, and the tick's own counters
            self.assertEqual(again[name], built[name], name)
        self.assertIn("%s UNCHANGED DONE" % tt.SLUG, second.t.tick()[1])  # the product reads the copy as the finished review
        second.doCleanups()
        with patch.object(tb.AnalysisBridgeTests, "document", lambda case, *a, **k: document(case, *a, **k)):
            started()
        self.assertEqual(len(calls), 2)  # that build was made without this caller's patch

    def test_a_caller_with_its_own_approver_and_a_listed_function_gets_the_kept_build(self):
        stop, listed = [], [(ask_gate, "evaluated")]
        calls = self.counting(stop)

        def started(**kw):  # as the callers do: the fixture's cleanups are theirs only once start() has returned
            fixture = PacketOutboxTests("test_empty_received_at_holds_the_finding_as_date_unavailable")
            fixture.start(**kw)
            self.addCleanup(fixture.doCleanups)
            return fixture

        @contextlib.contextmanager
        def caller():  # what a console or follow-up test has in place when it starts the fixture, new for each test
            signer = Signer()
            self.addCleanup(signer.close)
            with signer.trust(), patch.object(ask_gate, "evaluated", lambda *a, **k: "the caller's answer"):
                yield ask_gate.evaluated

        with caller() as own:
            first = started(uncalled=listed)
            self.assertIs(ask_gate.evaluated, own)  # the caller's function is back for its test
            built = read_tree(first.t.b.tmp)
            first.doCleanups()
        self.assertEqual(len(calls), 1)

        def asks(case):  # a hand-off that asks the listed function and hides the failure
            with contextlib.suppress(AssertionError):
                ask_gate.evaluated(case.root)

        with caller(), patch.object(tt.AnalysisTickTests, "handoff", asks):
            with self.assertRaisesRegex(AssertionError, "called a name its caller listed as uncalled"):
                started(uncalled=listed)
        with caller(), self.assertRaisesRegex(AssertionError, "only a call can be refused"):
            started(uncalled=[(tr, "FIX")])
        with caller():  # the next test of such a module: another approver, another function
            second = started(uncalled=listed)
            self.assertEqual((len(calls), read_tree(second.t.b.tmp)), (1, built))  # not replayed, and the refused build was not kept
            second.doCleanups()
        stop.append("at the hand-off")
        with caller(), patch.object(tr, "FIX", Path(str(tr.FIX))), self.assertRaises(Reached):
            started(uncalled=listed)  # a build copies the caller's FIX before start() puts its own there: still compared
        self.assertEqual(len(calls), 2)

    def test_a_start_that_fails_in_a_real_caller_leaves_nothing_of_the_fixture_behind(self):
        from tests.records import test_followup_contradictions as caller  # it imports this module, so not at the top
        self.counting()  # no kept build has seen this patch: each start() below has to build
        made, real_set_up = [], tt.AnalysisTickTests.setUp

        def asks(tick):  # a hand-off that asks the listed function and hides the failure: the build is refused
            made.extend([Path(tr.FIX), tick.b.tmp])
            with contextlib.suppress(AssertionError):
                ask_gate.evaluated(tick.root)

        def set_up(tick):  # the tick's set-up fails after it has made its directory and replaced _review
            real_set_up(tick)
            made.append(tick.b.tmp)
            raise Reached()

        def names():
            return [approval.TRUSTED_SIGNERS, approval.SSH_KEYGEN, approval._require_root, tr.FIX, ask_gate.evaluated, bridge._review]

        for where, error, failing in (("the refusal", AssertionError, patch.object(tt.AnalysisTickTests, "handoff", asks)),
                                      ("the tick's set-up", Reached, patch.object(tt.AnalysisTickTests, "setUp", set_up))):
            with self.subTest(fails_at=where):
                made.clear()
                before = names()
                case = caller.ContradictionTests(unittest.defaultTestLoader.getTestCaseNames(caller.ContradictionTests)[0])
                self.addCleanup(case.doCleanups)
                with failing, self.assertRaises(error):
                    case.setUp()  # registers the fixture's cleanups only after start() has returned, which it never does
                self.assertTrue(made, "the failure was not the one placed here")
                made.append(case.o.signer.dir)
                # The caller's own approver is trusted again, and what the failed start() made is gone ...
                self.assertEqual(approval.TRUSTED_SIGNERS, Path(case.signer.signers))
                self.assertEqual([path for path in made if path.exists()], [])
                case.doCleanups()  # ... so the caller's own cleanups, all unittest runs after a failed set-up, are enough
                for was, now in zip(before, names()):
                    self.assertIs(now, was)


if __name__ == "__main__":
    unittest.main()
