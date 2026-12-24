"""Recording adapter live rows as go-live evidence (golive_record live)."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

from campaign_tool.records import console_check, golive_adapt_console, golive_evidence, golive_ledger, golive_record


PAST = "2026-01-05T20:30:00Z"


def row(stage, *, result="pass", codes=(), kind="live", actor="pipeline", recorded_at=PAST, name="out.json"):
    return {"schema": "records-golive-evidence-v1", "stage": stage, "kind": kind, "result": result,
            "recorded_at": recorded_at, "engine": None, "actor": actor, "codes": list(codes),
            "source": {"schema": "records-agency-factsheets-v1",
                       "sha256": hashlib.sha256(f"{stage}{name}".encode()).hexdigest(), "name": name}}


class GoLiveRecordLiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd())))
        self.evidence = self.root / "golive-evidence"
        self.evidence.mkdir()

    def save(self, value, name="adapter.json"):
        path = self.root / name
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return path

    def cli(self, path, *args):
        result = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records.golive_record",
                                 "live", str(path), "--evidence", str(self.evidence), *args],
                                capture_output=True, text=True, timeout=10, check=False)
        return result.returncode, result.stdout.splitlines(), result.stderr

    def test_records_every_row_private_and_reader_compatible(self):
        # A multi-stage array is recorded one stage per invocation (--stage); see test_refusals_write_nothing.
        rows = [row("9"), row("10")]
        path = self.save(rows)
        for stage in ("9", "10"):
            status, names, err = self.cli(path, "--stage", stage)
            self.assertEqual((status, len(names), err), (0, 1, ""))
        self.assertEqual(sorted(p.name for p in self.evidence.iterdir()), sorted(golive_evidence._filename(r) for r in rows))
        for path in self.evidence.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(sorted(golive_evidence.load(self.evidence), key=lambda r: r["stage"]),
                         sorted(rows, key=lambda r: r["stage"]))

    def test_stage_selects_one_row_or_refuses(self):
        path = self.save([row("11"), row("12", result="fail", codes=["REGISTER_FILE_REGISTER_RUN"])])
        self.assertEqual(self.cli(path, "--stage", "9"),
                         (2, [], "golive_record: stage is not declared in the live input\n"))
        self.assertEqual(list(self.evidence.iterdir()), [])
        status, names, err = self.cli(path, "--stage", "11")
        self.assertEqual((status, len(names), err), (0, 1, ""))
        self.assertEqual([r["stage"] for r in golive_evidence.load(self.evidence)], ["11"])

    def test_fail_row_written_with_exit_1_and_blocks_the_stage(self):
        status, names, err = self.cli(self.save([row("12", result="fail", codes=["REGISTER_FILE_REGISTER_RUN"])]))
        self.assertEqual((status, len(names), err), (1, 1, ""))
        rows = golive_ledger.build([], golive_evidence.load(self.evidence), datetime.now(timezone.utc))
        stage12, = [r for r in rows if r["stage"] == "12"]
        self.assertEqual((stage12["state"], stage12["live"]["status"]), ("BLOCKED", "missing"))

    def test_replay_is_a_duplicate_refusal(self):
        path = self.save([row("9")])
        self.assertEqual(self.cli(path)[0], 0)
        self.assertEqual(self.cli(path), (2, [], "golive_record: EVIDENCE_DUPLICATE\n"))
        self.assertEqual(len(list(self.evidence.iterdir())), 1)

    def test_live_row_is_proof_only_not_a_go_live(self):
        # Stage 9 has live proof but no rehearsal: LIVE with a gap under Next.
        self.assertEqual(self.cli(self.save([row("9")]))[0], 0)
        rows = golive_ledger.build([], golive_evidence.load(self.evidence), datetime.now(timezone.utc))
        stage9, = [r for r in rows if r["stage"] == "9"]
        self.assertEqual((stage9["state"], stage9["live"]["status"], stage9["next"]), ("LIVE", "evidence", "rehearsal"))

    def test_a3_loopback_limitation_is_not_a_failure(self):
        # The real A3 adapter's pass row always carries CONSOLE_LOOPBACK_ONLY; it records as A3 live proof.
        now = datetime.now(timezone.utc)
        labels = (*(f"GET {path}" for path in (*console_check.PAGES, "/send")), f"POST {console_check.POST_PATH}",
                  "export")
        raw = "".join(f"{label} PASS\n" for label in labels).encode()
        a3 = golive_adapt_console.records(raw, now, now)
        self.assertEqual((a3["result"], a3["codes"]), ("pass", [golive_adapt_console.LOOPBACK_ONLY]))
        self.assertEqual(golive_record.PASS_LIMITATIONS["A3"], {golive_adapt_console.LOOPBACK_ONLY})
        self.assertEqual(self.cli(self.save([a3]))[0], 0)
        rows = golive_ledger.build([], golive_evidence.load(self.evidence), now)
        a3_row, = [r for r in rows if r["stage"] == "A3"]
        self.assertEqual((a3_row["state"], a3_row["live"]["status"]), ("LIVE", "evidence"))

    def test_a_limitation_is_scoped_to_its_stage_and_code(self):
        cases = {
            "A3 with a real failure": [row("A3", codes=["CONSOLE_CHECK_NOT_PASS", "CONSOLE_LOOPBACK_ONLY"])],
            "A3 with another code": [row("A3", codes=["SOMETHING_WRONG"])],
            "another stage with the A3 code": [row("A1", codes=["CONSOLE_LOOPBACK_ONLY"])],
        }
        for label, rows in cases.items():
            with self.subTest(label):
                self.assertEqual(self.cli(self.save(rows)),
                                 (2, [], "golive_record: live input pass row carries failure codes\n"))
                self.assertEqual(list(self.evidence.iterdir()), [])

    def test_refusals_write_nothing(self):
        extra = dict(row("10"), note="x")
        cases = {
            "object": ({"rows": [row("9")]}, "live input must be a non-empty JSON array of evidence rows"),
            "empty": ([], "live input must be a non-empty JSON array of evidence rows"),
            "rehearsal kind": ([row("9"), row("10", kind="rehearsal", actor="rehearsal")],
                               "live input row is not kind live"),
            "gate kind": ([row("9", kind="gate", actor="operator")], "live input row is not kind live"),
            "rehearsal actor": ([row("9", actor="rehearsal")], "live input row has a rehearsal actor"),
            "future": ([row("9"), row("10", recorded_at="2099-01-01T00:00:00Z")], "live input row is future-dated"),
            "pass with codes": ([row("9", codes=["SOMETHING_WRONG"])], "live input pass row carries failure codes"),
            "stage twice": ([row("9"), row("9", name="other.json")], "live input names a stage twice"),
            "two stages without --stage": ([row("9"), row("10")], "--stage is required: live input names stages 9, 10"),
            "fail row for another stage without --stage": ([row("A2"), row("20", result="fail", codes=["APPROVAL_ANCHOR_UNAVAILABLE"])],
                                                           "--stage is required: live input names stages A2, 20"),
            "invalid row after a valid one": ([row("9"), extra], "$: unexpected field"),
            "too many rows": ([row("9", name=f"o{i}.json") for i in range(29)], "live input has more than 28 rows"),
            "not JSON": ("[{", "invalid receipt JSON"),
            "duplicate key": ('[{"stage": "9", "stage": "10"}]', "invalid receipt JSON"),
        }
        for label, (value, message) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.cli(self.save(value)), (2, [], f"golive_record: {message}\n"))
                self.assertEqual(list(self.evidence.iterdir()), [])

    def test_oversized_later_row_refused_before_any_write(self):
        # Both rows pass the schema; the second is over the writer's 64 KiB
        # limit once serialized. Nothing may be written, with or without
        # --stage selecting only the first row.
        big = row("10", name="o" * (golive_evidence._MAX_SIZE + 1))
        golive_evidence.validate(big)
        path = self.save([row("9"), big])
        for args in ((), ("--stage", "9")):
            with self.subTest(args=args):
                self.assertEqual(self.cli(path, *args), (2, [], "golive_record: evidence file exceeds 64 KiB\n"))
                self.assertEqual(list(self.evidence.iterdir()), [])

    def test_symlinked_input_refused(self):
        target = self.save([row("9")])
        link = self.root / "link.json"
        link.symlink_to(target)
        status, names, err = self.cli(link)
        self.assertEqual((status, names), (2, []))
        self.assertTrue(err.startswith("golive_record: "))
        self.assertEqual(list(self.evidence.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
