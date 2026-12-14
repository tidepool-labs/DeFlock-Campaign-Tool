"""Static checks for the pinned OCR container recipe (no Docker, no network)."""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RECIPE = ROOT / "container" / "flock-ocr"
_SPEC = importlib.util.spec_from_file_location("flock_ocr_preflight", RECIPE / "preflight.py")
preflight = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(preflight)
DOCKERFILE = (RECIPE / "Dockerfile").read_text()
LOCK = (RECIPE / "requirements.lock").read_text()

REQUIRED_APT = {"tesseract-ocr", "tesseract-ocr-eng", "poppler-utils", "qpdf", "ocrmypdf"}


def apt_install_specs():
    match = re.search(r"apt-get install -y --no-install-recommends(.*?)&& apt-mark hold", DOCKERFILE, re.S)
    if match is None:
        raise AssertionError("apt-get install block not found")
    return [token for token in match.group(1).replace("\\", " ").split() if token]


def pins(path):
    found = {}
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "==" in line:
            name, version = line.split()[0].split("==")
            found[name.lower().replace("_", "-")] = version
    return found


class FlockOcrContainerRecipeTests(unittest.TestCase):
    def test_every_apt_package_is_pinned_exactly(self):
        specs = apt_install_specs()
        self.assertTrue(specs)
        names = set()
        for spec in specs:
            self.assertRegex(spec, r"^[a-z0-9][a-z0-9.+-]*=[0-9][A-Za-z0-9.+:~-]*$", spec)
            names.add(spec.split("=", 1)[0])
        self.assertLessEqual(REQUIRED_APT, names)
        self.assertEqual(len(names), len(specs), "duplicate apt package")

    def test_qpdf_cli_and_library_share_a_version(self):
        versions = dict(spec.split("=", 1) for spec in apt_install_specs())
        self.assertEqual(versions["qpdf"], versions["libqpdf29"])

    def test_python_lock_is_hashed_and_matches_repository_pins(self):
        entries = re.findall(r"^([A-Za-z0-9_.-]+)==(\S+) \\\n\s+--hash=sha256:([0-9a-f]{64})$", LOCK, re.M)
        requirement_lines = [line for line in LOCK.splitlines() if "==" in line and not line.startswith("#")]
        self.assertEqual(len(entries), len(requirement_lines))
        locked = {name.lower().replace("_", "-"): version for name, version, _ in entries}
        runner = pins(ROOT / "requirements-runner.txt")
        self.assertEqual(locked, runner)
        # The optional intake parser must not retain the old PDF reader when the
        # runner, test environment and OCR image move to a fixed release.
        self.assertEqual(pins(ROOT / "requirements-records-parsers.txt")["pypdf"], locked["pypdf"])
        self.assertGreaterEqual(tuple(map(int, locked["pypdf"].split("."))), (6, 21, 4))
        records = pins(ROOT / "requirements-records-test.txt")
        for name, version in locked.items():
            self.assertEqual(records.get(name), version, name)

    def test_image_decoder_pins_agree_and_exclude_advisory_releases(self):
        # Intake opens untrusted image originals with Pillow. Releases before
        # 13.0.0 carry decoder advisories (for example GHSA-8g5g-8vmr-9782).
        parser = pins(ROOT / "requirements-records-parsers.txt")["pillow"]
        self.assertEqual(pins(ROOT / "requirements-records-test.txt")["pillow"], parser)
        self.assertGreaterEqual(tuple(map(int, parser.split("."))), (13, 0, 0))

    def test_build_is_fail_closed_and_bound_to_inputs(self):
        self.assertRegex(DOCKERFILE, r"(?m)^ARG BASE_IMAGE$")  # no default base
        self.assertIn("FROM ${BASE_IMAGE}", DOCKERFILE)
        for argument in ("ENGINE_COMMIT", "WHEEL_SHA256"):
            self.assertRegex(DOCKERFILE, rf"(?m)^ARG {argument}$")
        self.assertIn("sha256sum -c -", DOCKERFILE)
        self.assertIn("--require-hashes --only-binary=:all:", DOCKERFILE)
        self.assertIn("pip install --force-reinstall --no-deps --no-index", DOCKERFILE)
        self.assertIn('r["commit"]==sys.argv[1]', DOCKERFILE)
        for smoke in ("ocrmypdf --version", "pdftotext -v", "qpdf --version",
                      "campaign_tool.records.extract.ocr --doctor"):
            self.assertIn(smoke, DOCKERFILE)

    def test_recipe_does_not_change_runtime_identity_or_carry_secrets(self):
        for directive in ("USER", "ENTRYPOINT", "CMD", "VOLUME", "EXPOSE"):
            self.assertNotRegex(DOCKERFILE, rf"(?m)^{directive}\b", directive)
        self.assertNotRegex(DOCKERFILE, r"(?im)^(ENV|ARG)\s+\S*(TOKEN|SECRET|PASSWORD|KEY)\b")
        self.assertNotRegex(DOCKERFILE, r"(?m)^ADD\b")
        self.assertNotIn("curl", DOCKERFILE)
        self.assertNotIn("wget", DOCKERFILE)

    def test_dockerignore_denies_by_default(self):
        lines = (RECIPE / ".dockerignore").read_text().splitlines()
        rules = [line.strip() for line in lines if line.strip() and not line.startswith("#")]
        self.assertEqual(rules[0], "*")
        self.assertNotIn("!dist/", rules)
        self.assertNotIn("!dist", rules)

    def test_copy_is_narrowed_to_the_wheel_and_dist_is_checked(self):
        self.assertNotRegex(DOCKERFILE, r"(?m)^COPY dist/\s")
        self.assertIn("COPY dist/deflock_campaign_tool-*-py3-none-any.whl /opt/campaign-tool/dist/", DOCKERFILE)
        self.assertIn('test "$(find . -mindepth 1 | wc -l)" -eq 1', DOCKERFILE)
        self.assertIn("-type f -name 'deflock_campaign_tool-*-py3-none-any.whl'", DOCKERFILE)

    def test_base_image_must_be_immutable_in_dockerfile(self):
        self.assertRegex(DOCKERFILE, r"(?ms)^FROM \$\{BASE_IMAGE\}\nARG BASE_IMAGE$")
        match = re.search(r"\"\$\{BASE_IMAGE\}\" \| grep -Eqx '([^']+)'", DOCKERFILE)
        self.assertIsNotNone(match)
        regex = re.compile(match.group(1))
        for good in ("sha256:" + "a" * 64, "example/base@sha256:" + "0" * 64,
                     "registry.example:5000/base:1@sha256:" + "f" * 64):
            self.assertTrue(regex.fullmatch(good), good)
        for bad in MUTABLE_REFS:
            self.assertFalse(regex.fullmatch(bad), bad)


SHA = "0123456789abcdef" * 4
WHEEL = "deflock_campaign_tool-0.1.0-py3-none-any.whl"
MUTABLE_REFS = ("example/base:latest", "example/base", "example/base:20260912",
                "sha256:" + "a" * 63, "sha256:" + "A" * 64, "example/base@sha256:abc",
                "example/base:tag@sha256:" + "g" * 64, "")


def _make_context(root, extras=(), wheel_bytes=b"synthetic wheel"):
    """Synthetic build context: the recipe's real .dockerignore plus fake files."""
    root = Path(root)
    (root / ".dockerignore").write_text((RECIPE / ".dockerignore").read_text())
    (root / "Dockerfile").write_text("synthetic\n")
    (root / "requirements.lock").write_text("synthetic\n")
    (root / "dist").mkdir()
    (root / "dist" / WHEEL).write_bytes(wheel_bytes)
    for rel in extras:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic extra\n")
    return root


class FlockOcrBuildContextTests(unittest.TestCase):
    """Behavioral checks of the .dockerignore semantics (Docker's matcher, ported)."""

    EXTRAS = ("dist/private.txt", "dist/nested/receipt.json",
              "dist/deflock_campaign_tool-9.9.9-py3-none-any.whl/hidden.txt",
              "requirements.lock.bak", "notes/receipt.json", ".git/config", ".env")

    def sent(self, root, ignore_text=None):
        root = Path(root)
        if ignore_text is not None:
            (root / ".dockerignore").write_text(ignore_text)
        return preflight.context_files(root, preflight.read_dockerignore(root / ".dockerignore"))

    def test_matcher_reproduces_the_reviewed_parent_dir_leak(self):
        old = "*\n!requirements.lock\n!dist/\n!dist/deflock_campaign_tool-*-py3-none-any.whl\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_context(tmp, extras=self.EXTRAS[:2])
            sent = self.sent(root, old)
        self.assertIn("dist/private.txt", sent)
        self.assertIn("dist/nested/receipt.json", sent)

    def test_context_sends_only_lock_and_top_level_wheels(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_context(tmp, extras=self.EXTRAS)
            self.assertEqual(self.sent(root), ["dist/" + WHEEL, "requirements.lock"])

    def test_extra_wheel_reaches_context_but_preflight_rejects_it(self):
        extra = "dist/deflock_campaign_tool-0.2.0-py3-none-any.whl"
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_context(tmp, extras=(extra,))
            self.assertIn(extra, self.sent(root))  # Dockerfile count check is the backstop
            with self.assertRaisesRegex(preflight.PreflightError, "exactly one engine wheel"):
                preflight.check_context(root, SHA)

    def test_preflight_rejects_any_extra_under_dist(self):
        for extra in self.EXTRAS[:3]:
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as tmp:
                root = _make_context(tmp, extras=(extra,))
                with self.assertRaises(preflight.PreflightError):
                    preflight.check_context(root, SHA)

    def test_preflight_accepts_clean_context_and_checks_hash(self):
        data = b"synthetic wheel"
        good = hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_context(tmp, extras=self.EXTRAS[3:], wheel_bytes=data)
            self.assertEqual(preflight.check_context(root, good), ["dist/" + WHEEL, "requirements.lock"])
            with self.assertRaisesRegex(preflight.PreflightError, "sha256"):
                preflight.check_context(root, SHA)

    def test_preflight_rejects_mutable_base_refs(self):
        preflight.validate_base_image("sha256:" + "a" * 64)
        preflight.validate_base_image("example/base@sha256:" + "0" * 64)
        for bad in MUTABLE_REFS:
            with self.subTest(ref=bad), self.assertRaises(preflight.PreflightError):
                preflight.validate_base_image(bad)

    def test_preflight_main_fails_closed_on_tag_without_docker(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = preflight.main(["--base-image", "example/base:latest", "--engine-commit", "a" * 40,
                                   "--wheel-sha256", SHA, "--skip-docker"])
        self.assertEqual(code, 1)
        self.assertIn("not a tag", err.getvalue())

    def test_build_command_never_pulls(self):
        args = argparse.Namespace(base_image="sha256:" + "a" * 64, engine_commit="a" * 40,
                                  wheel_sha256=SHA, engine_manifest_sha256=SHA, tag="t")
        command = preflight.build_command(args)
        self.assertIn("--pull=false", command)
        self.assertNotIn("--pull", [c for c in command if c != "--pull=false"])
        self.assertIn(f"ENGINE_MANIFEST_SHA256={SHA}", command)

    def test_preflight_requires_the_pinned_engine_commit(self):
        args = argparse.Namespace(engine_commit="a" * 40)
        with self.assertRaisesRegex(preflight.PreflightError, "pins.json"):
            preflight.check_pins(args)
        args = argparse.Namespace(engine_commit=PINS["engine"]["commit"])
        preflight.check_pins(args)
        self.assertEqual(args.engine_manifest_sha256, PINS["engine"]["manifest_sha256"])


PINS = json.loads((RECIPE / "pins.json").read_text())
_BW_SPEC = importlib.util.spec_from_file_location("flock_ocr_build_wheel", RECIPE / "build_wheel.py")
build_wheel = importlib.util.module_from_spec(_BW_SPEC)
_BW_SPEC.loader.exec_module(build_wheel)
_VF_SPEC = importlib.util.spec_from_file_location("flock_ocr_verify", RECIPE / "verify.py")
verify = importlib.util.module_from_spec(_VF_SPEC)
_VF_SPEC.loader.exec_module(verify)


class FlockOcrPinsTests(unittest.TestCase):
    def test_pins_are_concrete(self):
        engine = PINS["engine"]
        self.assertRegex(engine["commit"], r"^[0-9a-f]{40}$")
        self.assertRegex(engine["tree"], r"^[0-9a-f]{40}$")
        for key in ("manifest_sha256", "dependency_lock_sha256"):
            self.assertRegex(engine[key], r"^[0-9a-f]{64}$")
        self.assertIsInstance(engine["commit_time_epoch"], int)
        for requirement in PINS["wheel_build"]["requirements"]:
            self.assertRegex(requirement, r"^[a-z]+==\d+(\.\d+)+$")
        for value in PINS["apt"].values():
            self.assertNotIn(value.lower(), ("latest", "", "*"))

    def test_dockerfile_apt_pins_equal_pins_json(self):
        self.assertEqual(dict(spec.split("=", 1) for spec in apt_install_specs()), PINS["apt"])

    def test_ghostscript_pin_excludes_dla_4914_1_releases(self):
        # DLA-4914-1 fixed four Ghostscript CVEs (for example the crafted-PDF
        # JPEG 2000 heap overflow CVE-2026-39919) in 10.0.0~dfsg-11+deb12u9.
        version = PINS["apt"]["ghostscript"]
        self.assertRegex(version, r"^10\.0\.0~dfsg-11\+deb12u\d+$")
        self.assertGreaterEqual(int(version.rsplit("deb12u", 1)[1]), 9)

    def test_wheel_build_tools_match_repository_build_pins(self):
        self.assertEqual(sorted(PINS["wheel_build"]["requirements"]),
                         sorted(f"{n}=={v}" for n, v in pins(ROOT / "requirements-build.txt").items()))

    def test_engine_version_matches_package_and_lock_digest_is_reproducible_locally(self):
        from campaign_tool import __version__
        engine = PINS["engine"]
        self.assertEqual(engine["wheel_filename"], f"deflock_campaign_tool-{engine['package_version']}-py3-none-any.whl")
        self.assertEqual(__version__, engine["package_version"])
        # The image builds engine.commit, not HEAD. Its historical lock must stay
        # pinned even when this branch adds test dependencies (such as Pillow).
        # Keep the exact historical bytes available in shallow/offline checkouts.
        lock = (ROOT / "tests/fixtures/flock-ocr-pinned-requirements.txt").read_bytes()
        self.assertEqual(hashlib.sha256(lock).hexdigest(), engine["dependency_lock_sha256"])
        probe = subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", f"{engine['commit']}^{{commit}}"],
                               capture_output=True, check=False)
        if probe.returncode == 0:
            committed_lock = subprocess.check_output(
                ["git", "-C", str(ROOT), "show", f"{engine['commit']}:requirements-records-test.txt"])
            self.assertEqual(lock, committed_lock)

    def test_package_file_count_equals_committed_package_files_at_pinned_commit(self):
        # build_wheel.check_wheel compares len(manifest.package_files) with this pin, so a
        # miscounted pin (173 was the wheel member count, not the inventory) fails every build.
        from campaign_tool.records.release_manifest import GENERATED
        commit = PINS["engine"]["commit"]
        probe = subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", f"{commit}^{{commit}}"],
                               capture_output=True, check=False)
        if probe.returncode != 0:
            self.skipTest("pinned engine commit is not in this clone (shallow checkout)")
        listing = subprocess.run(["git", "-C", str(ROOT), "ls-tree", "-r", "--name-only", commit, "campaign_tool"],
                                 capture_output=True, text=True, check=True).stdout.splitlines()
        inventory = [path for path in listing
                     if "__pycache__" not in path.split("/") and not path.endswith((".pyc", ".pyo"))
                     and path.split("/", 1)[1] not in GENERATED]
        self.assertTrue(inventory)
        self.assertEqual(PINS["engine"]["package_file_count"], len(inventory))

    def test_expected_versions_cover_every_requested_tool(self):
        commands = {command.split()[0] for command in PINS["expected_versions"]}
        self.assertLessEqual({"ocrmypdf", "pdftotext", "qpdf", "tesseract"}, commands)
        for command, expected in PINS["expected_versions"].items():
            upstream = expected.split()[-1]
            package = {"ocrmypdf": "ocrmypdf", "pdftotext": "poppler-utils", "pdftoppm": "poppler-utils",
                       "qpdf": "qpdf", "tesseract": "tesseract-ocr"}[command.split()[0]]
            self.assertTrue(PINS["apt"][package].split(":")[-1].startswith(upstream), command)


def _synthetic_wheel(root, manifest, name=None):
    wheel = Path(root) / (name or PINS["engine"]["wheel_filename"])
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(build_wheel.MANIFEST_MEMBER, json.dumps(manifest))
    return wheel


class FlockOcrBuildWheelTests(unittest.TestCase):
    """Synthetic manifests only; no build, network or real wheel."""

    def manifest(self, files=None):
        count = PINS["engine"]["package_file_count"]
        return {"commit": PINS["engine"]["commit"], "source_dirty": False,
                "package_files": files or {f"f{i}": SHA for i in range(count)}}

    def test_check_wheel_rejects_manifest_that_differs_from_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            wheel = _synthetic_wheel(tmp, self.manifest())
            with self.assertRaisesRegex(build_wheel.BuildError, "manifest_sha256"):
                build_wheel.check_wheel(wheel, PINS)

    def test_check_wheel_accepts_manifest_bound_by_pin(self):
        manifest = self.manifest()
        local = json.loads(json.dumps(PINS))
        local["engine"]["manifest_sha256"] = build_wheel.canonical_sha256(manifest)
        with tempfile.TemporaryDirectory() as tmp:
            wheel = _synthetic_wheel(tmp, manifest)
            self.assertEqual(build_wheel.check_wheel(wheel, local), hashlib.sha256(wheel.read_bytes()).hexdigest())

    def test_check_wheel_rejects_dirty_wrong_commit_or_name(self):
        local = json.loads(json.dumps(PINS))
        for change in ({"source_dirty": True}, {"commit": "b" * 40}):
            manifest = {**self.manifest(), **change}
            local["engine"]["manifest_sha256"] = build_wheel.canonical_sha256(manifest)
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaisesRegex(build_wheel.BuildError, "clean build"):
                    build_wheel.check_wheel(_synthetic_wheel(tmp, manifest), local)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(build_wheel.BuildError, "wheel name"):
                build_wheel.check_wheel(_synthetic_wheel(tmp, self.manifest(), "other.whl"), PINS)

    def test_build_python_must_carry_pinned_tools(self):
        def fake(versions):
            return lambda *a, **k: argparse.Namespace(returncode=0, stdout=json.dumps(versions), stderr="")
        good = dict(r.split("==") for r in PINS["wheel_build"]["requirements"])
        self.assertEqual(build_wheel.check_build_python("py", PINS, run=fake(good)), good)
        with self.assertRaisesRegex(build_wheel.BuildError, "setuptools"):
            build_wheel.check_build_python("py", PINS, run=fake({**good, "setuptools": "68.1.2"}))


def _parser_packages():
    return [{"name": name, "version": version} for name, version in pins(ROOT / "requirements-runner.txt").items()]


def _fake_container(overrides=None):
    """Synthetic command responses for a correctly built image."""
    engine = PINS["engine"]
    table = {cmd: (0, expected + " (synthetic)\n", "") for cmd, expected in PINS["expected_versions"].items()}
    table["pdftotext -v"] = (0, "", PINS["expected_versions"]["pdftotext -v"] + "\nCopyright\n")
    table["dpkg-query"] = (0, "".join(f"{n}={v}\n" for n, v in PINS["apt"].items()), "")
    table["apt-mark showhold"] = (0, "\n".join(PINS["apt"]) + "\n", "")
    table["find"] = (0, "".join("Name: " + row["name"] + "\n" for row in _parser_packages()), "")
    table["list"] = (0, json.dumps(_parser_packages()), "")
    table["cat /opt/campaign-tool/ENGINE_COMMIT"] = (0, engine["commit"] + "\n", "")
    table["version"] = (0, json.dumps({"installation_kind": "installed_wheel", "commit": engine["commit"],
                                       "source_dirty": False, "manifest_sha256": engine["manifest_sha256"],
                                       "dependency_lock_sha256": engine["dependency_lock_sha256"],
                                       "package_version": engine["package_version"]}), "")
    table["--doctor"] = (0, json.dumps({"ready": True, "missing": [], "version_unverified": []}), "")
    table.update(overrides or {})

    def run(argv):
        joined = " ".join(argv)
        for key in ("dpkg-query", "find", "list", "version", "--doctor"):
            if key in argv:
                return table[key]
        return table.get(joined, (127, "", "not found"))
    return run


class FlockOcrVerifyTests(unittest.TestCase):
    def run_verify(self, overrides=None):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = verify.main([], run=_fake_container(overrides))
        return code, out.getvalue()

    def test_verify_passes_for_pinned_image(self):
        code, out = self.run_verify()
        self.assertEqual(code, 0, out)
        self.assertNotIn("FAIL", out)

    def test_parser_inventory_is_local_and_reports_only_reviewed_versions(self):
        packages = _parser_packages() + [{"name": "other-package", "version": "unrelated-marker"}]
        for row in packages:
            if row["name"] == "et-xmlfile":
                row["name"] = "ET._XMLFILE"
        fake = _fake_container({"list": (0, json.dumps(packages), "")})
        calls = []

        def run(argv):
            if "pip" in argv:
                calls.append(argv)
            return fake(argv)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(verify.main([], run=run), 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "/opt/campaign-tool/venv/bin/python")
        self.assertLessEqual({"-I", "-B", "-m", "pip", "list", "--local", "--no-index", "--isolated",
                              "--no-cache-dir", "--exclude-editable", "--format=json"}, set(calls[0]))
        for row in _parser_packages():
            self.assertIn(f"PASS  parser {row['name']}: {row['version']}", out.getvalue())
        self.assertNotIn("unrelated-marker", out.getvalue())

    def test_real_metadata_finds_duplicate_installs_before_pip_deduplication(self):
        # Pip still reports a single approved version in every case.
        fake = _fake_container()
        for target in _parser_packages():
            for first in (True, False):
                with self.subTest(package=target["name"], conflicting_first=first), tempfile.TemporaryDirectory() as tmp:
                    lib = Path(tmp) / "lib"
                    site = lib / "python3.11" / "site-packages"

                    def add(name, version):
                        directory = site / f"{name.replace('-', '_')}-{version}.dist-info"
                        directory.mkdir(parents=True)
                        (directory / "METADATA").write_text(
                            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\nName: example in prose\n"
                        )

                    def run(argv):
                        if argv[0] != "find":
                            return fake(argv)
                        self.assertEqual(argv[1], "/opt/campaign-tool/venv/lib")
                        result = subprocess.run(["find", str(lib), *argv[2:]], capture_output=True, text=True, timeout=10)
                        return result.returncode, result.stdout, result.stderr

                    def accepted():
                        return all(ok for _, ok, _ in verify.parser_checks(run))

                    if first:
                        add(target["name"].upper(), "0.0.1")
                    for row in _parser_packages():
                        add(row["name"], row["version"])
                    if not first:
                        self.assertTrue(accepted())
                        add(target["name"].upper(), "0.0.1")
                    self.assertFalse(accepted())

    def test_metadata_inventory_failure_or_missing_name_cannot_pass(self):
        for response in ((1, "private-marker", ""), (0, "", ""), (0, "private-marker", "")):
            with self.subTest(response=response[0]):
                code, out = self.run_verify({"find": response})
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL  parser inventory", out)
                self.assertNotIn("private-marker", out)

    def test_green_engine_and_doctor_cannot_mask_parser_drift(self):
        for entry in _parser_packages():
            for variant in ("missing", "mismatch", "duplicate"):
                with self.subTest(package=entry["name"], variant=variant):
                    rows = _parser_packages()
                    if variant == "missing":
                        rows.remove(entry)
                    elif variant == "mismatch":
                        rows[rows.index(entry)]["version"] = "6.10.0" if entry["name"] == "pypdf" else "0.0"
                    else:
                        rows.append(dict(entry, name=entry["name"].upper().replace("-", "_")))
                    for order in (rows, rows[::-1]):
                        code, out = self.run_verify({"list": (0, json.dumps(order), "")})
                        self.assertEqual(code, 1, out)
                        self.assertIn("FAIL  parser", out)
                        self.assertNotIn(f"PASS  parser {entry['name']}:", out)
                        if variant != "duplicate":
                            self.assertEqual(out.count("PASS  parser "), len(_parser_packages()) - 1)
                        self.assertIn("PASS  ocr --doctor ready", out)
                        self.assertIn("PASS  records version dependency_lock_sha256", out)

    def test_unavailable_parser_metadata_fails_without_echoing_tool_output(self):
        for response in [(1, json.dumps(_parser_packages()), "private-marker"), (0, "private-marker", ""),
                         (0, "{}", ""), (0, "[null]", ""), (0, '[{"name":"pypdf","version":42}]', "")]:
            with self.subTest(result=response[0]):
                code, out = self.run_verify({"list": response})
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL  parser", out)
                self.assertNotIn("private-marker", out)

    def test_timed_out_package_readback_cannot_pass(self):
        fake = _fake_container()

        def run(argv):
            if "pip" in argv:
                raise subprocess.TimeoutExpired("private-marker", 60)
            return fake(argv)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(verify.main([], run=run), 1)
        self.assertIn("FAIL  parser inventory", out.getvalue())
        self.assertNotIn("private-marker", out.getvalue())

    def test_incomplete_or_ambiguous_parser_lock_never_passes(self):
        with tempfile.TemporaryDirectory() as temp, unittest.mock.patch.object(verify, "RECIPE", Path(temp)):
            shutil.copyfile(RECIPE / "pins.json", Path(temp) / "pins.json")
            path = Path(temp) / "requirements.lock"
            for lock in [None, "", "# no entries", LOCK + "\ninvalid\n", LOCK + LOCK,
                         LOCK[LOCK.index("openpyxl=="):], LOCK.replace("--hash=sha256:", "--hash=missing:")]:
                if lock is not None:
                    path.write_text(lock)
                code, out = self.run_verify()
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL  parser lock", out)

    def test_verify_fails_on_any_drift(self):
        engine = PINS["engine"]
        cases = {
            "qpdf --version": (0, "qpdf version 11.9.1\n", ""),
            "ocrmypdf --version": (127, "", "not found"),
            "dpkg-query": (0, "qpdf=11.3.0-1\n", ""),
            "apt-mark showhold": (0, "qpdf\n", ""),
            "cat /opt/campaign-tool/ENGINE_COMMIT": (0, "b" * 40, ""),
            "version": (0, json.dumps({"installation_kind": "source_checkout", "commit": engine["commit"]}), ""),
            "--doctor": (2, json.dumps({"ready": False, "missing": ["qpdf"], "version_unverified": []}), ""),
        }
        for key, response in cases.items():
            with self.subTest(drift=key):
                code, out = self.run_verify({key: response})
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL", out)

    def test_image_mode_runs_without_network(self):
        calls = []
        original = verify.subprocess.run
        verify.subprocess.run = lambda command, **kw: calls.append(command) or argparse.Namespace(
            returncode=0, stdout="", stderr="")
        try:
            verify.docker_runner(image="sha256:" + "a" * 64)(["qpdf", "--version"])
        finally:
            verify.subprocess.run = original
        self.assertEqual(calls[0][:6], ["docker", "run", "--rm", "--network", "none", "--entrypoint"])


_RB_SPEC = importlib.util.spec_from_file_location("flock_ocr_check_runbook", RECIPE / "check_runbook.py")
check_runbook = importlib.util.module_from_spec(_RB_SPEC)
_RB_SPEC.loader.exec_module(check_runbook)
RUNBOOK = json.loads((RECIPE / "runbook.json").read_text())
DOC = (ROOT / "docs" / "RECORDS-OCR-CONTAINER.md").read_text()


class FlockOcrRunbookOrderTests(unittest.TestCase):
    """Synthetic command-order regressions; no lifecycle command is executed."""

    def mutated(self, change):
        plan = json.loads(json.dumps(RUNBOOK))
        change(plan)
        return check_runbook.check(plan)

    @staticmethod
    def move(steps, kind, before_kind):
        step = next(s for s in steps if s["kind"] == kind)
        steps.remove(step)
        steps.insert(next(i for i, s in enumerate(steps) if s["kind"] == before_kind), step)

    def test_reviewed_runbook_passes(self):
        self.assertEqual(check_runbook.check(RUNBOOK), [])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(check_runbook.main([str(RECIPE / "runbook.json")]), 0)
        self.assertIn("runbook: OK", out.getvalue())

    def test_doc_lists_the_same_steps_in_the_same_order(self):
        section = DOC[DOC.index("## Owner runbook"):]
        found = re.findall(r"^\s*\d+\.\s+\[([A-Z0-9-]+)\]", section, re.M)
        self.assertEqual(found, check_runbook.ordered_ids(RUNBOOK))

    def test_doc_requires_wal_safe_owner_preserving_verified_snapshot(self):
        section = DOC[DOC.index("[S1]"):DOC.index("[B1]")]
        for needle in ("--numeric-owner", "-wal", ".backup", "PRAGMA integrity_check",
                       "content manifest", "snapshot_ok", "empty scratch directory"):
            self.assertIn(needle, section)
        quiesce = DOC[DOC.index("[Q1]"):DOC.index("[S1]")]
        self.assertIn("existing owner-controlled pause/lock", quiesce)
        self.assertIn("Do not disable", quiesce)

    def test_snapshot_before_quiescence_is_rejected(self):
        errors = self.mutated(lambda p: self.move(p["main"], "snapshot", "pause_writers"))
        self.assertTrue(any("out of order" in e for e in errors), errors)

    def test_build_or_recreate_before_snapshot_gate_is_rejected(self):
        for kind in ("build", "verify_image", "rename_old", "create_new"):
            with self.subTest(kind=kind):
                errors = self.mutated(lambda p, k=kind: self.move(p["main"], k, "snapshot"))
                self.assertTrue(any("before the snapshot gate" in e for e in errors), errors)

    def test_missing_restore_test_or_gate_is_rejected(self):
        for kind in ("restore_test", "snapshot_gate", "stop_all_mount_users"):
            with self.subTest(kind=kind):
                errors = self.mutated(lambda p, k=kind: p["main"].remove(
                    next(s for s in p["main"] if s["kind"] == k)))
                self.assertTrue(errors)

    def test_reviewed_defect_start_old_before_restore_is_rejected(self):
        errors = self.mutated(lambda p: self.move(p["rollback"]["RB-C"], "start_old", "compare_data"))
        self.assertTrue(any("restores data after a container has started" in e for e in errors), errors)

    def test_start_old_without_validation_is_rejected(self):
        for path in ("RB-A", "RB-B", "RB-C"):
            with self.subTest(path=path):
                errors = self.mutated(lambda p, n=path: p["rollback"][n].remove(
                    next(s for s in p["rollback"][n] if s["kind"] == "validate_data")))
                self.assertTrue(any("validate data" in e for e in errors), errors)

    def test_restore_without_stopping_every_mount_user_is_rejected(self):
        def change(plan):
            plan["rollback"]["RB-C"][0]["kind"] = "confirm_stopped"
        errors = self.mutated(change)
        self.assertTrue(any("stop every mount user first" in e for e in errors), errors)

    def test_failure_before_replacement_exists_restores_old_name(self):
        errors = self.mutated(lambda p: p["rollback"]["RB-B"].remove(
            next(s for s in p["rollback"]["RB-B"] if s["kind"] == "rename_old_back")))
        self.assertTrue(any("rename the old container back" in e for e in errors), errors)
        self.assertEqual([s["on_fail"] for s in RUNBOOK["main"] if s["kind"] in ("rename_old", "create_new")],
                         ["RB-B", "RB-B"])

    def test_writers_reenabled_only_last(self):
        for path in ("RB-A", "RB-B", "RB-C"):
            with self.subTest(path=path):
                errors = self.mutated(lambda p, n=path: self.move(p["rollback"][n], "release_writers", "start_old"))
                self.assertTrue(any("re-enable writers" in e for e in errors), errors)
        errors = self.mutated(lambda p: self.move(p["main"], "release_writers", "start_new"))
        self.assertTrue(errors)

    def test_acceptance_requiesces_all_users_before_current_state_evidence(self):
        steps = RUNBOOK["main"]
        kinds = [step["kind"] for step in steps]
        self.assertLess(kinds.index("start_new"), kinds.index("stop_all_mount_users_again"))
        self.assertLess(kinds.index("stop_all_mount_users_again"), kinds.index("validate_data"))
        self.assertLess(kinds.index("validate_data"), kinds.index("restart_new"))
        self.assertLess(kinds.index("restart_new"), kinds.index("runtime_reverify"))
        self.assertLess(kinds.index("runtime_reverify"), kinds.index("release_writers"))
        section = DOC[DOC.index("### Accept"):DOC.index("### Rollback paths")]
        for needle in ("including the replacement", "ALL users", "integrity_check=ok",
                       "integrity-valid but", "restart", "runtime verification"):
            self.assertIn(needle, section)

    def test_acceptance_runtime_command_targets_real_verifier_and_boundaries_are_clear(self):
        section = DOC[DOC.index("### Accept"):DOC.index("### Rollback paths")]
        self.assertIn("python3 container/flock-ocr/verify.py --container \"$CONTAINER\"", section)
        self.assertNotIn('python3 "$E" verify.py', section)
        self.assertIn("Only the replacement may start at [C3]", DOC)
        self.assertIn("Release other users and writers only\nat [A5]", DOC)
        self.assertIn("any acceptance step [A1]-[A5]", DOC)
        self.assertIn("real work done since\n   [A5]", DOC)

    def test_acceptance_without_renewed_quiescence_or_runtime_reverify_is_rejected(self):
        for kind in ("stop_all_mount_users_again", "runtime_reverify"):
            with self.subTest(kind=kind):
                errors = self.mutated(lambda p, k=kind: p["main"].remove(
                    next(s for s in p["main"] if s["kind"] == k)))
                self.assertTrue(any("acceptance step" in e for e in errors), errors)
        errors = self.mutated(lambda p: self.move(p["main"], "validate_data", "stop_all_mount_users_again"))
        self.assertTrue(any("out of order" in e for e in errors), errors)
        errors = self.mutated(lambda p: self.move(p["main"], "release_writers", "runtime_reverify"))
        self.assertTrue(errors)

    def test_rollback_never_starts_replacement_and_every_step_has_a_path(self):
        errors = self.mutated(lambda p: p["rollback"]["RB-C"].insert(1, {"id": "X", "kind": "start_new"}))
        self.assertTrue(any("never start the replacement" in e for e in errors), errors)
        def drop(plan):
            plan["main"][5]["on_fail"] = "RB-Z"
        self.assertTrue(any("no rollback path" in e for e in self.mutated(drop)))


_SE_SPEC = importlib.util.spec_from_file_location("flock_ocr_snapshot_evidence", RECIPE / "snapshot_evidence.py")
snapshot_evidence = importlib.util.module_from_spec(_SE_SPEC)
_SE_SPEC.loader.exec_module(snapshot_evidence)

_WAL_FIXTURE = Path(__file__).resolve().with_name("wal_writer_fixture.py")


class FlockOcrSnapshotEvidenceTests(unittest.TestCase):
    """Synthetic WAL regressions for the [S1]-[S3] sequence. No real data."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="flock-ocr-snapshot-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.live = self.tmp / "live"
        self.private = self.tmp / "private"
        (self.live / "state").mkdir(parents=True)
        self.private.mkdir()
        (self.live / "state" / "notes.txt").write_text("synthetic\n")
        os.chmod(self.live / "state" / "notes.txt", 0o640)
        self.db = self.live / "state" / "synthetic.db"
        # A writer commits and exits without closing: committed frames stay in
        # the WAL and both sidecars remain, as after a stop with no checkpoint.
        subprocess.run([sys.executable, "-B", str(_WAL_FIXTURE), str(self.db)], check=True)
        wal = Path(str(self.db) + "-wal")
        self.assertTrue(wal.is_file() and wal.stat().st_size > 0, "fixture must leave WAL frames")
        self.assertTrue(Path(str(self.db) + "-shm").is_file())

    def tar(self, *args):
        if shutil.which("tar") is None:
            self.skipTest("tar not available")
        subprocess.run(["tar", "--numeric-owner", "--acls", "--xattrs", *args], check=True,
                       stderr=subprocess.DEVNULL)

    def test_default_sqlite_backup_on_live_source_is_the_reviewed_hazard(self):
        before = snapshot_evidence.manifest(self.live)
        source = sqlite3.connect(self.db)
        destination = sqlite3.connect(self.private / "unsafe.backup")
        source.backup(destination)
        destination.close()
        source.close()
        changed = snapshot_evidence.compare(before, snapshot_evidence.manifest(self.live))
        if not changed:
            self.skipTest("this SQLite build left the source unchanged")
        self.assertTrue(any(p.startswith("state/synthetic.db") for p in changed), changed)

    def test_sequential_live_member_copy_can_be_integrity_valid_but_lose_wal_commit(self):
        source_root = self.tmp / "interleaving-live"
        copy_root = self.tmp / "interleaving-copy"
        source_root.mkdir()
        copy_root.mkdir()
        db = source_root / "synthetic.db"
        conn = sqlite3.connect(db)
        conn.execute("pragma journal_mode=wal")
        conn.execute("create table rows(value)")
        conn.execute("insert into rows values (1)")
        conn.commit()
        conn.execute("pragma wal_checkpoint(truncate)")
        conn.execute("insert into rows values (2)")
        conn.commit()
        expected = conn.execute("select count(*) from rows").fetchone()[0]
        # Model S1-style raw archive member reads with a writer/checkpoint
        # interleaved after DB bytes but before WAL/SHM bytes are copied.
        shutil.copyfile(db, copy_root / db.name)
        conn.execute("pragma wal_checkpoint(truncate)")
        for suffix in ("-wal", "-shm"):
            shutil.copyfile(Path(str(db) + suffix), copy_root / (db.name + suffix))
        report = snapshot_evidence.sqlite_evidence(copy_root, self.private / "interleaved-evidence", [source_root])
        backup = sqlite3.connect(self.private / "interleaved-evidence" / "synthetic.db.backup")
        try:
            actual = backup.execute("select count(*) from rows").fetchone()[0]
        finally:
            backup.close()
            conn.close()
        self.assertEqual(expected, 2)
        self.assertTrue(report["ok"])
        self.assertEqual(report["databases"]["synthetic.db"]["integrity_check"], ["ok"])
        self.assertEqual(actual, 1, "integrity alone must not certify committed-row preservation")

    def test_runbook_sequence_preserves_live_bytes_and_restores_exactly(self):
        mount = "synthetic-mount"
        # [S1] baseline manifest, raw archive, manifest again: no SQLite opened.
        baseline = snapshot_evidence.manifest(self.live)
        self.assertIn("state/synthetic.db-wal", baseline["entries"])
        self.assertIn("state/synthetic.db-shm", baseline["entries"])
        archive = self.private / f"{mount}.tar"
        self.tar("-cpf", str(archive), "-C", str(self.live), ".")
        self.assertEqual(snapshot_evidence.compare(baseline, snapshot_evidence.manifest(self.live)), [])
        # [S2] SQLite evidence on an isolated, disposable extracted copy only.
        inspect = self.private / "inspect" / mount
        inspect.mkdir(parents=True)
        self.tar("-xpf", str(archive), "-C", str(inspect))
        out = self.private / "sqlite" / mount
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = snapshot_evidence.main(["sqlite-evidence", str(inspect), "--out", str(out),
                                           "--live", str(self.live)])
        self.assertEqual(code, 0, stdout.getvalue())
        report = json.loads(stdout.getvalue())
        self.assertEqual(list(report["databases"]), ["state/synthetic.db"])
        self.assertEqual(report["files_inspected"],
                         sum(e["type"] == "f" for e in baseline["entries"].values()))
        self.assertEqual(report["databases"]["state/synthetic.db"]["integrity_check"], ["ok"])
        backup = sqlite3.connect(out / "state" / "synthetic.db.backup")
        try:
            self.assertEqual(backup.execute("select count(*) from synthetic").fetchone()[0], 42,
                             "backup must include the committed WAL frames")
        finally:
            backup.close()
        # [S3] fresh restore equals the baseline before anything opens it, and
        # the live mount, sidecars included, is still byte-identical.
        restore = self.private / "restore-test" / mount
        restore.mkdir(parents=True)
        self.tar("-xpf", str(archive), "-C", str(restore))
        self.assertEqual(snapshot_evidence.compare(baseline, snapshot_evidence.manifest(restore)), [])
        self.assertEqual(snapshot_evidence.compare(baseline, snapshot_evidence.manifest(self.live)), [])
        self.assertTrue(Path(str(self.db) + "-wal").is_file())
        self.assertTrue(Path(str(self.db) + "-shm").is_file())

    def test_sqlite_evidence_refuses_live_or_overlapping_paths(self):
        for copy_root, out in ((self.live, self.private / "o1"),
                               (self.live / "state", self.private / "o2"),
                               (self.tmp, self.private / "o3"),
                               (self.private, self.live / "out")):
            with self.subTest(copy_root=copy_root.name, out=out.name):
                with self.assertRaises(ValueError):
                    snapshot_evidence.sqlite_evidence(copy_root, out, [self.live])
        with self.assertRaises(ValueError):
            snapshot_evidence.sqlite_evidence(self.private, self.private / "o4", [])
        self.assertFalse((self.live / "out").exists())
        self.assertEqual(sorted(p.name for p in (self.live / "state").iterdir()),
                         ["notes.txt", "synthetic.db", "synthetic.db-shm", "synthetic.db-wal"])

    def test_manifest_detects_content_owner_mode_and_sidecar_changes(self):
        baseline = snapshot_evidence.manifest(self.live)
        self.assertEqual(baseline["entries"]["state/notes.txt"]["mode"], "0640")
        os.chmod(self.live / "state" / "notes.txt", 0o644)
        self.assertEqual(snapshot_evidence.compare(baseline, snapshot_evidence.manifest(self.live)),
                         ["state/notes.txt"])
        os.chmod(self.live / "state" / "notes.txt", 0o640)
        Path(str(self.db) + "-shm").unlink()
        self.assertEqual(snapshot_evidence.compare(baseline, snapshot_evidence.manifest(self.live)),
                         ["state/synthetic.db-shm"])
        edited = json.loads(json.dumps(baseline))
        edited["entries"]["state/notes.txt"]["owner"] = "0:0"
        self.assertEqual(snapshot_evidence.compare(baseline, edited), ["state/notes.txt"])

    def cli(self, *args):
        """Run the real snapshot_evidence.py CLI in a subprocess."""
        return subprocess.run([sys.executable, "-B", str(RECIPE / "snapshot_evidence.py"), *args],
                              capture_output=True, text=True, check=False)

    def test_cli_sqlite_evidence_fails_closed_on_missing_or_non_directory_root(self):
        # Reviewed defect: a nonexistent copy returned exit 0 and ok:true.
        regular = self.private / "regular-file"
        regular.write_text("synthetic\n")
        for root in (self.private / "nonexistent-copy", regular):
            with self.subTest(root=root.name):
                out = self.private / f"out-{root.name}"
                result = self.cli("sqlite-evidence", str(root), "--out", str(out),
                                  "--live", str(self.live))
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertNotIn('"ok": true', result.stdout)
                self.assertIn("FAIL", result.stderr)
                self.assertFalse(out.exists())
        result = self.cli("manifest", str(self.private / "nonexistent-copy"))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")

    def test_cli_database_free_directory_is_a_valid_result(self):
        copy = self.private / "inspect" / "no-db"
        (copy / "nested").mkdir(parents=True)
        (copy / "nested" / "notes.txt").write_text("synthetic\n")
        (copy / "readme.txt").write_text("synthetic\n")
        (copy / "empty").mkdir()
        result = self.cli("sqlite-evidence", str(copy), "--out", str(self.private / "out"),
                          "--live", str(self.live))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report, {"databases": {}, "files_inspected": 2, "ok": True})

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0,
                     "root bypasses permission bits")
    def test_cli_unreadable_directory_or_file_fails_closed(self):
        copy = self.private / "inspect" / "mount"
        (copy / "locked").mkdir(parents=True)
        (copy / "locked" / "hidden.db").write_text("synthetic\n")
        unreadable = copy / "unreadable.bin"
        unreadable.write_text("synthetic\n")
        for target, restore in ((copy / "locked", 0o755), (unreadable, 0o644)):
            with self.subTest(target=target.name):
                os.chmod(target, 0)
                self.addCleanup(os.chmod, target, restore)
                for args in (("sqlite-evidence", str(copy), "--out",
                              str(self.private / f"out-{target.name}"), "--live", str(self.live)),
                             ("manifest", str(copy))):
                    result = self.cli(*args)
                    self.assertEqual(result.returncode, 2, args[0] + result.stdout + result.stderr)
                    self.assertIn("FAIL", result.stderr)
                    self.assertNotIn('"ok": true', result.stdout)
                os.chmod(target, restore)

    def test_enumeration_and_read_errors_propagate_without_permissions(self):
        # Same failure modes injected directly, so the regression also runs as root.
        copy = self.private / "inspect" / "mount"
        (copy / "sub").mkdir(parents=True)
        (copy / "data.bin").write_text("synthetic\n")
        real_walk = os.walk

        def failing_walk(top, onerror=None, **kwargs):
            if onerror is None:
                self.fail("os.walk must be called with an onerror handler")
            onerror(PermissionError(13, "Permission denied", str(copy / "sub")))
            yield from real_walk(top, onerror=onerror, **kwargs)

        with unittest.mock.patch.object(snapshot_evidence.os, "walk", failing_walk):
            for call in (lambda: snapshot_evidence.manifest(copy),
                         lambda: snapshot_evidence.sqlite_evidence(copy, self.private / "o1",
                                                                   [self.live])):
                with self.assertRaises(snapshot_evidence.InspectionError):
                    call()
        real_open = open

        def failing_open(path, *args, **kwargs):
            if Path(path).name == "data.bin":
                raise PermissionError(13, "Permission denied", str(path))
            return real_open(path, *args, **kwargs)

        with unittest.mock.patch("builtins.open", failing_open):
            with self.assertRaises(snapshot_evidence.InspectionError):
                snapshot_evidence.sqlite_evidence(copy, self.private / "o2", [self.live])
            with self.assertRaises(snapshot_evidence.InspectionError):
                snapshot_evidence.manifest(copy)

    def malformed(self, path):
        """A synthetic SQLite file with a deliberately corrupt schema page."""
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        conn.execute("create table rows(value)")
        conn.executemany("insert into rows values (?)", [(n,) for n in range(20)])
        conn.commit()
        conn.close()
        data = bytearray(path.read_bytes())
        data[100] = 0xFF
        path.write_bytes(bytes(data))
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def mutation_copy(self):
        """Isolated copy: one healthy WAL database and two corrupt fixtures."""
        copy = self.private / "inspect" / "mutation"
        shutil.copytree(self.live, copy)
        digest = self.malformed(copy / "fixtures" / "v1" / "db-mutation" / "ledger.sqlite")
        (copy / "fixtures" / "v2" / "db-mutation").mkdir(parents=True)
        shutil.copyfile(copy / "fixtures" / "v1" / "db-mutation" / "ledger.sqlite",
                        copy / "fixtures" / "v2" / "db-mutation" / "ledger.sqlite")
        return copy, digest

    def test_cli_names_every_malformed_database_and_fails_closed_by_default(self):
        copy, _ = self.mutation_copy()
        result = self.cli("sqlite-evidence", str(copy), "--out", str(self.private / "out"),
                          "--live", str(self.live))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        lines = result.stderr.splitlines()
        self.assertEqual(lines, [
            "FAIL SQLite evidence failed for fixtures/v1/db-mutation/ledger.sqlite: database disk image is malformed",
            "FAIL SQLite evidence failed for fixtures/v2/db-mutation/ledger.sqlite: database disk image is malformed"])

    def test_cli_hash_pinned_malformed_databases_are_exempt_from_integrity_only(self):
        copy, digest = self.mutation_copy()
        before = snapshot_evidence.manifest(copy)
        out = self.private / "out"
        pins = ["--accept-malformed", f"fixtures/v1/db-mutation/ledger.sqlite={digest}",
                "--accept-malformed", f"fixtures/v2/db-mutation/ledger.sqlite={digest}"]
        result = self.cli("sqlite-evidence", str(copy), "--out", str(out), "--live", str(self.live), *pins)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertIs(report["ok"], True)
        self.assertEqual(report["files_inspected"], sum(e["type"] == "f" for e in before["entries"].values()))
        for rel in ("fixtures/v1/db-mutation/ledger.sqlite", "fixtures/v2/db-mutation/ledger.sqlite"):
            self.assertEqual(report["databases"][rel], {"accepted_malformed": True, "sha256": digest,
                                                        "integrity_check": None, "ok": True})
            self.assertFalse((out / (rel + ".backup")).exists())
        self.assertEqual(report["databases"]["state/synthetic.db"]["integrity_check"], ["ok"])
        # The pinned files are never opened: their bytes and directories are untouched.
        after = snapshot_evidence.manifest(copy)
        self.assertEqual([p for p in snapshot_evidence.compare(before, after) if p.startswith("fixtures")], [])

    def test_cli_pin_must_match_bytes_path_and_type(self):
        copy, digest = self.mutation_copy()
        v1 = "fixtures/v1/db-mutation/ledger.sqlite"
        v2 = "fixtures/v2/db-mutation/ledger.sqlite"
        cases = {
            "wrong hash": ([f"{v1}={'0' * 64}", f"{v2}={digest}"], "not the pinned"),
            "only one pinned": ([f"{v1}={digest}"], f"SQLite evidence failed for {v2}"),
            "missing path": ([f"{v1}={digest}", f"{v2}={digest}", f"fixtures/absent.sqlite={digest}"],
                             "not found as SQLite files"),
            "not sqlite": ([f"{v1}={digest}", f"{v2}={digest}", f"state/notes.txt={digest}"],
                           "not found as SQLite files"),
            "bad digest": ([f"{v1}={digest.upper()}"], "RELPATH=SHA256"),
            "absolute": ([f"/{v1}={digest}"], "normalized relative path"),
            "dot-dot": ([f"fixtures/../{v1}={digest}"], "normalized relative path"),
            "duplicate": ([f"{v1}={digest}", f"{v1}={digest}"], "more than once"),
        }
        for name, (pins, message) in cases.items():
            with self.subTest(case=name):
                args = [x for pin in pins for x in ("--accept-malformed", pin)]
                result = self.cli("sqlite-evidence", str(copy), "--out", str(self.private / f"out-{name}"),
                                  "--live", str(self.live), *args)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertNotIn('"ok": true', result.stdout)
                self.assertIn(message, result.stderr)
        direct = snapshot_evidence.sqlite_evidence(copy, self.private / "direct", [self.live],
                                                   accepted={v1: digest, v2: digest})
        self.assertIs(direct["ok"], True)
        self.assertEqual(sorted(r for r, i in direct["databases"].items() if i.get("accepted_malformed")),
                         [v1, v2])
        self.assertEqual(snapshot_evidence.parse_accepted([]), {})

    def test_doc_never_points_sqlite_at_a_live_mount(self):
        section = DOC[DOC.index("[S1]"):DOC.index("[B1]")]
        self.assertNotIn("sqlite3 <db>", DOC)
        self.assertIn("Never run `sqlite3`", section)
        self.assertIn("--live <every mount source>", section)
        s1 = section[:section.index("[S2]")]
        self.assertLess(s1.index("baseline.json"), s1.index("-cpf"))
        self.assertNotIn("sqlite-evidence", s1)


if __name__ == "__main__":
    unittest.main()
