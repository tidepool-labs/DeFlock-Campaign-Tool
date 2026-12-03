"""A1 live evidence: a readback of the installed console service, not a socket or an A3 transcript."""
import copy
import hashlib
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from campaign_tool.records import (admin_panel, console_snapshot, golive_adapt_console, golive_adapt_host_console as a1,
                                   golive_evidence, golive_ledger, golive_record)
from campaign_tool.records.rehearse_console import _build_export

ENGINE = "e1" * 20  # low-entropy stand-ins: the credential scan flags real-looking hex
NOW = datetime(2026, 12, 1, 16, tzinfo=timezone.utc)
STAMP = "2026-12-01T15:27:08Z"
INVOCATION = "a1" * 16
A3_PASS = "".join(f"{label} PASS\n" for label in golive_adapt_console.expected_labels()).encode()


def readback(**changes):
    value = {
        "schema": a1.SCHEMA, "observed_at": STAMP, "unit": "records-console.service", "state": "active/running",
        "invocation": INVOCATION, "invocation_after": INVOCATION, "main_pid": 1068305, "main_pid_after": 1068305,
        "nrestarts": 0, "nrestarts_after": 0,
        "argv": ["/usr/bin/python3", "-B", "-m", "campaign_tool.records", "panel", "--export-root", "/e",
                 "--run-id", "auto", "--port", "8781"],
        "cwd": "/w", "revision": ENGINE, "source_clean": True, "source_newer": 0, "port": 8781, "export_root": "/e",
        "listeners": [{"address": "127.0.0.1:8781", "owned": True}],
        "export": {"run_id": "run_20261201T150000Z_06b2826b", "name": "20261201T150018Z-run_20261201T150000Z_06b2826b",
                   "exported_at": "2026-12-01T15:00:17Z"},
        "board": {"status": 200, "csp": True, "marker": True, "sha256": "d" * 64, "bytes": 24033},
    }
    for key, item in changes.items():
        if isinstance(item, dict) and isinstance(value.get(key), dict):
            value[key] = {**value[key], **item}
        else:
            value[key] = item
    return json.dumps(value, sort_keys=True).encode()


def row(raw, result="pass", codes=(), name="host-console.json"):
    return {"schema": "records-golive-evidence-v1", "stage": "A1", "kind": "live", "result": result,
            "recorded_at": STAMP, "engine": None, "actor": "operator", "codes": list(codes),
            "source": {"schema": a1.SCHEMA, "sha256": hashlib.sha256(raw).hexdigest(), "name": name}}


class AdaptTests(unittest.TestCase):
    def test_pass_binds_bytes_and_ledger_reads_a1_live(self):
        raw = readback()
        got = a1.records(raw, NOW, engine=ENGINE)
        self.assertEqual(got, row(raw))
        self.assertIsNone(golive_evidence.validate(got))
        a1_row = next(r for r in golive_ledger.build([], [got], NOW) if r["stage"] == "A1")
        self.assertEqual((a1_row["state"], a1_row["live"]["status"]), ("LIVE", "evidence"))
        fail = a1.records(readback(board={"marker": False}), NOW, engine=ENGINE)
        a1_row = next(r for r in golive_ledger.build([], [fail], NOW) if r["stage"] == "A1")
        self.assertEqual(a1_row["state"], "BLOCKED")

    def test_each_wrong_service_fails_with_its_code(self):
        cases = [
            ("HOST_SERVICE_NOT_RUNNING", dict(state="inactive/dead")),
            ("HOST_SERVICE_NOT_RUNNING", dict(state="active/running->activating/auto-restart")),
            ("HOST_SERVICE_NOT_RUNNING", dict(main_pid=0, main_pid_after=0)),
            ("HOST_INVOCATION_CHANGED", dict(invocation_after="b" * 32)),
            ("HOST_INVOCATION_CHANGED", dict(invocation="", invocation_after="")),
            ("HOST_INVOCATION_CHANGED", dict(main_pid_after=7)),
            ("HOST_INVOCATION_CHANGED", dict(nrestarts_after=1)),
            ("HOST_NOT_PANEL", dict(argv=["/usr/bin/python3", "-m", "http.server", "8781"])),
            ("HOST_NOT_PANEL", dict(argv=["/usr/bin/python3", "-m", "campaign_tool.records", "console-check"])),
            ("HOST_REVISION_MISMATCH", dict(revision="7de71f41" + "0" * 32)),
            ("HOST_REVISION_MISMATCH", dict(revision=None)),
            ("HOST_SOURCE_CHANGED", dict(source_clean=False)),
            ("HOST_SOURCE_CHANGED", dict(source_newer=1)),
            ("HOST_NOT_LOOPBACK", dict(listeners=[{"address": "0.0.0.0:8781", "owned": True}])),
            ("HOST_NOT_LOOPBACK", dict(listeners=[{"address": "127.0.0.1:8781", "owned": False}])),
            ("HOST_NOT_LOOPBACK", dict(listeners=[{"address": "127.0.0.1:8781", "owned": True},
                                                  {"address": ":::8781", "owned": True}])),
            ("HOST_NOT_LOOPBACK", dict(listeners=[])),
            ("HOST_NOT_LOOPBACK", dict(port=0)),
            ("HOST_EXPORT_UNAVAILABLE", dict(export=None)),
            ("HOST_BOARD_MISMATCH", dict(board={"status": 503})),
            ("HOST_BOARD_MISMATCH", dict(board={"csp": False})),
            ("HOST_BOARD_MISMATCH", dict(board={"marker": False})),
        ]
        for code, changes in cases:
            with self.subTest(code=code, changes=changes):
                raw = readback(**changes)
                self.assertEqual(a1.records(raw, NOW, engine=ENGINE), row(raw, "fail", [code]))

    def test_first_problem_only(self):
        raw = readback(revision="0" * 40, board={"marker": False})
        self.assertEqual(a1.records(raw, NOW, engine=ENGINE)["codes"], ["HOST_REVISION_MISMATCH"])

    def test_malformed_measurements_are_refused_without_a_row(self):
        for changes in (
            dict(main_pid=True, main_pid_after=True), dict(nrestarts=None, nrestarts_after=None),
            dict(nrestarts=-1, nrestarts_after=-1), dict(source_newer=False), dict(port=8781.0),
            dict(listeners=[{"address": "127.0.0.1:8781", "owned": 1}]),
            dict(export={"run_id": None, "name": None, "exported_at": None}),
            dict(board={"sha256": None}), dict(board={"sha256": "bad"}),
            dict(board={"status": 200.0}), dict(board={"bytes": True}),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                a1.records(readback(**changes), NOW, engine=ENGINE)

    def test_capture_refuses_unmeasured_restart_count(self):
        props = "ActiveState=active\nSubState=running\nMainPID=1\n"
        for restarts in ("", "NRestarts=\n", "NRestarts=-1\n"):
            reply = SimpleNamespace(returncode=0, stdout=props + restarts)
            with self.subTest(restarts=restarts), patch.object(a1.subprocess, "run", return_value=reply):
                with self.assertRaisesRegex(ValueError, "restart count unavailable"):
                    a1._show("records-console.service")

    def test_inconsistent_measurements_cannot_pass(self):
        for changes in (
            dict(port=8782, listeners=[{"address": "127.0.0.1:8782", "owned": True}]),
            dict(export_root=None), dict(export_root="/wrong"), dict(cwd="relative"),
            dict(export={"name": "20261201T150018Z-different-run"}),
            dict(export={"exported_at": "2026-02-30T15:00:17Z"}),
            dict(export={"exported_at": "2026-12-01T15:27:09Z"}),
            dict(board={"bytes": 0}), dict(board={"bytes": 4 * 1024 * 1024 + 1}),
        ):
            with self.subTest(changes=changes):
                self.assertEqual(a1.records(readback(**changes), NOW, engine=ENGINE)["result"], "fail")

    def test_relative_root_uses_recorded_service_working_directory(self):
        argv = json.loads(readback())["argv"]
        argv[6] = "../e"
        raw = readback(argv=argv)
        self.assertEqual(a1.records(raw, NOW, engine=ENGINE), row(raw))

    def test_a3_transcript_and_malformed_input_are_refused(self):
        whole = json.loads(readback())
        extra = dict(whole, note="x")
        missing = {k: v for k, v in whole.items() if k != "board"}
        board_extra = dict(whole, board=dict(whole["board"], extra=1))
        dup = readback()[:-1] + b', "port": 8781}'
        for raw in (A3_PASS, b"", b"[]", readback(schema="records-console-check-v1"), json.dumps(extra).encode(),
                    json.dumps(missing).encode(), json.dumps(board_extra).encode(), dup,
                    readback(observed_at="2026-12-01T15:27:08+00:00"), readback(argv="panel"),
                    b"x" * (a1.MAX_BYTES + 1), b"\xff"):
            with self.subTest(raw=raw[:40]), self.assertRaises(ValueError):
                a1.records(raw, NOW, engine=ENGINE)
        for engine in (None, "93f230f2", ENGINE.upper()):
            with self.subTest(engine=engine), self.assertRaises(ValueError):
                a1.records(readback(), NOW, engine=engine)

    def test_time_bounds(self):
        observed = datetime(2026, 12, 1, 15, 27, 8, tzinfo=timezone.utc)
        self.assertEqual(a1.records(readback(), observed + a1.MAX_AGE, engine=ENGINE)["result"], "pass")
        for now in (observed - timedelta(seconds=1), observed + a1.MAX_AGE + timedelta(seconds=1)):
            with self.subTest(now=now), self.assertRaises(ValueError):
                a1.records(readback(), now, engine=ENGINE)
        with self.assertRaises(ValueError):
            a1.records(readback(), datetime(2026, 12, 1, 16), engine=ENGINE)


class RecorderFilterTests(unittest.TestCase):
    """The existing recorder keeps A1 and A3 apart: --stage selects only the adapter's own stage."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.evidence = self.root / "evidence"
        self.evidence.mkdir(mode=0o700)

    def record(self, rows, stage):
        path = self.root / f"rows-{len(os.listdir(self.root))}.json"
        path.write_text(json.dumps(rows))
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            status = golive_record.main(["live", str(path), "--evidence", str(self.evidence), "--stage", stage])
        return status, sorted(os.listdir(self.evidence)), err.getvalue()

    def test_stage_filter(self):
        now = datetime.now(timezone.utc)
        raw = readback(observed_at=(now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        a1_row = a1.records(raw, now, engine=ENGINE)
        # An A3 pass row carries CONSOLE_LOOPBACK_ONLY, which `golive_record live` refuses outright;
        # use an A3 fail row so the stage filter itself is what keeps it out of A1.
        stale = A3_PASS.replace(b"export PASS", b"export EXPORT_STALE")
        a3_row = golive_adapt_console.records(stale, now - timedelta(minutes=1), now)
        status, names, err = self.record([a3_row], "A1")
        self.assertEqual((status, names), (2, []))
        self.assertIn("stage is not declared", err)
        status, names, _ = self.record([a1_row], "A3")
        self.assertEqual((status, names), (2, []))
        status, names, _ = self.record([a3_row, a1_row], "A1")
        self.assertEqual(status, 0)
        self.assertEqual(len(names), 1)
        self.assertRegex(names[0], r"-A1-live-[0-9a-f]{8}\.json$")
        stored = golive_evidence.load(self.evidence)
        self.assertEqual([(r["stage"], r["result"], r["source"]["schema"]) for r in stored], [("A1", "pass", a1.SCHEMA)])
        status, names, _ = self.record([a1_row], "A1")  # same readback again is a replay
        self.assertEqual((status, len(names)), (2, 1))


class CaptureTests(unittest.TestCase):
    """capture() against a real loopback panel serving a real synthetic export."""

    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))).resolve()
        sandbox = base / "sb"
        sandbox.mkdir(mode=0o700)
        self.export_root, _ = _build_export(sandbox)
        self.now = datetime.now(timezone.utc)
        # The read-only fixture never exercises forms or enrolment; use inert sentinels.
        with patch.object(admin_panel, "secrets", SimpleNamespace(token_urlsafe=lambda _: "fixture-unused",
                                                                 token_bytes=lambda _: b"fixture-unused")):
            self.server = admin_panel.build_server(run_id="auto", actor="rehearsal", port=0,
                                                   export_root=str(self.export_root), system=False)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port
        _, _, _, sockets = a1._process(os.getpid())
        self.argv = ["/usr/bin/python3", "-B", "-m", "campaign_tool.records", "panel", "--export-root",
                     str(self.export_root), "--run-id", "auto", "--port", str(self.port)]
        self.sockets = sockets
        self.unit = "records-console.service"
        self.installed = str(base / "installed")
        self.proof = a1._SOURCE_PREFIX + json.dumps({"root": self.installed, "revision": ENGINE}) + "\n"

    def capture(self, sockets=None, shows=None, *, journal_text=None):
        shows = list(shows or [("active/running", INVOCATION, 4242, 0)] * 2)
        text = self.proof if journal_text is None else journal_text
        with patch.object(a1, "_show", side_effect=shows), \
                patch.object(a1, "_process", return_value=(self.argv, str(self.export_root.parent), 0.0,
                                                          self.sockets if sockets is None else sockets)), \
                patch.object(a1.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=text)) as query, \
                patch.object(a1, "_source", return_value=(ENGINE, True, 0)) as source:
            value = a1.capture(self.unit, now=self.now)
        if text == self.proof:
            source.assert_called_once_with(Path(self.installed), 0.0)
            for field in (f"_SYSTEMD_USER_UNIT={self.unit}", f"_SYSTEMD_INVOCATION_ID={INVOCATION}",
                          "_PID=4242", "_TRANSPORT=stdout"):
                self.assertIn(field, query.call_args.args[0])
        return value

    def adapt(self, value):
        return a1.records(json.dumps(value).encode(), self.now, engine=ENGINE)

    def test_real_panel_passes(self):
        value = self.capture()
        self.assertEqual(value["listeners"], [{"address": f"127.0.0.1:{self.port}", "owned": True}])
        self.assertEqual((value["board"]["status"], value["board"]["csp"], value["board"]["marker"]), (200, True, True))
        self.assertEqual(value["export"]["run_id"], console_snapshot.Pinner(str(self.export_root)).pin().run_id)
        self.assertEqual(self.adapt(value)["result"], "pass")

    def test_service_relative_root_and_native_option_forms(self):
        # Real exported board, but service and capture use different directories.
        self.argv = self.argv[:5] + ["--export-root=" + self.export_root.name, "--run-id", "auto",
                                    "--port", "1", "--port=" + str(self.port)]
        value = self.capture()
        self.assertEqual(value["port"], self.port)
        self.assertEqual(value["export_root"], str(self.export_root))
        self.assertTrue(value["board"]["marker"])
        self.assertEqual(self.adapt(value)["result"], "pass")
        alias = self.export_root.parent / "alias"
        alias.symlink_to(self.export_root, target_is_directory=True)
        self.argv[5] = "--export-root=alias"
        self.assertEqual(self.adapt(self.capture())["codes"], ["HOST_EXPORT_UNAVAILABLE"])

    def test_clean_service_cwd_is_not_source_proof(self):
        # A panel can serve the expected export even though no loaded-package proof exists.
        # The old implementation promoted the clean cwd's revision in that case.
        for text in ("", self.proof * 2, self.proof.replace(ENGINE, "b" * 40)):
            with self.subTest(witness=text):
                self.assertEqual(self.adapt(self.capture(journal_text=text))["codes"], ["HOST_REVISION_MISMATCH"])

    def test_native_default_port(self):
        self.argv = self.argv[:-2]
        self.assertEqual(self.capture()["port"], 8765)

    def test_stale_export_or_foreign_listener_or_restart_fail(self):
        real = console_snapshot.Pinner(str(self.export_root)).pin()
        other_run = "run_20200101T000000Z_00000002"
        stale = real._replace(run_id=other_run, name=real.name[:17] + other_run)
        # Only the capture's own pin is stale; the server keeps serving the real export.
        fake = SimpleNamespace(Pinner=lambda root: SimpleNamespace(pin=lambda: stale),
                               SnapshotError=console_snapshot.SnapshotError)
        with patch.object(a1, "console_snapshot", fake):
            self.assertEqual(self.adapt(self.capture())["codes"], ["HOST_BOARD_MISMATCH"])
        self.assertEqual(self.adapt(self.capture(sockets=set()))["codes"], ["HOST_NOT_LOOPBACK"])
        restarted = [("active/running", INVOCATION, 4242, 0), ("active/running", "c" * 32, 4343, 1)]
        self.assertEqual(self.adapt(self.capture(shows=restarted))["codes"], ["HOST_INVOCATION_CHANGED"])

    def test_nothing_listening(self):
        self.server.shutdown()
        self.server.server_close()
        value = self.capture()
        self.assertEqual((value["listeners"], value["board"]["status"]), ([], 0))
        self.assertEqual(self.adapt(value)["codes"], ["HOST_NOT_LOOPBACK"])


class LoadedSourceTests(unittest.TestCase):
    def test_source_is_selected_from_loaded_panel_not_service_directory(self):
        # Actual origin files in distinct trees; fake only the Git queries, not the provenance check.
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        service = base / "service-cwd"
        files = ("campaign_tool/records/__main__.py", "campaign_tool/records/admin_panel.py")
        for root in (service, base / "installed"):
            for name in files:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
        installed = base / "installed"
        other = "a0" * 20
        panel = SimpleNamespace(origin=str(installed / files[1]))
        entry = SimpleNamespace(name="campaign_tool.records.__main__", origin=str(installed / files[0]))

        def git(root, *args):
            response = {"rev-parse": str(root) if args[1] == "--show-toplevel"
                        else ENGINE if root == service else other,
                        "status": "", "ls-files": "\0".join(files)}
            return SimpleNamespace(stdout=response[args[0]], returncode=0)

        started = datetime.now(timezone.utc).timestamp() + 5
        running = SimpleNamespace(modules={"__main__": SimpleNamespace(__spec__=entry)})
        with patch.object(a1, "sys", running), patch.object(a1, "_git", side_effect=git):
            self.assertEqual(a1._loaded_source(panel, started), {"root": str(installed), "revision": other})
            # Mixing the expected cwd's entry point with the other install must not be attested.
            entry.origin = str(service / files[0])
            self.assertIsNone(a1._loaded_source(panel, started))


class CLITests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch.object(a1, "_now", return_value=NOW):
            status = a1.main(list(args))
        return status, out.getvalue(), err.getvalue()

    def test_adapt_json_and_refusals(self):
        path = self.root / "host-console.json"
        path.write_bytes(readback())
        status, out, _ = self.invoke("adapt", str(path), "--engine", ENGINE, "--json")
        self.assertEqual((status, json.loads(out)), (0, [row(readback())]))
        path.write_bytes(readback(revision="0" * 40))
        status, out, _ = self.invoke("adapt", str(path), "--engine", ENGINE)
        self.assertEqual(status, 2)
        self.assertIn("HOST_REVISION_MISMATCH", out)
        transcript = self.root / "console-check.txt"
        transcript.write_bytes(A3_PASS)
        link = self.root / "link.json"
        link.symlink_to(path)
        for target in (transcript, link, self.root / "missing.json"):
            with self.subTest(target=target.name):
                self.assertEqual(self.invoke("adapt", str(target), "--engine", ENGINE),
                                 (2, "", "HOST_CONSOLE_EVIDENCE_BAD_INPUT\n"))

    def test_capture_prints_readback_only(self):
        fixed = json.loads(readback())
        with patch.object(a1, "capture", return_value=copy.deepcopy(fixed)):
            status, out, _ = self.invoke("capture")
        self.assertEqual((status, json.loads(out)), (0, fixed))
        self.assertEqual(os.listdir(self.root), [])


if __name__ == "__main__":
    unittest.main()
