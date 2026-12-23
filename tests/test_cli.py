"""Newly authored M0 regressions, not recovered historical tests.

All fixtures are synthetic and temporary. Tests exercise the campaign-folder commands.
Run from the repository root: python3 -B tests/test_cli.py -v
"""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from campaign_tool import cli


class StarterCLITests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="synthetic-cli-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root = self.base / "campaign"

    def run_cli(self, command, *arguments, returncode=0, root=None):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "campaign_tool", command,
             "--directory", str(root or self.root), *map(str, arguments)],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(
            result.returncode, returncode,
            f"{command}: stdout={result.stdout!r}; stderr={result.stderr!r}",
        )
        self.assertNotIn("Traceback", result.stderr)
        if returncode == 0:
            self.assertEqual(result.stderr, "")
        return result

    def initialize(self):
        return self.run_cli(
            "init", "--name", "Synthetic Campaign", "--county",
            "Synthetic County", "--state", "ca",
        )

    def config(self):
        return json.loads((self.root / "campaign.json").read_text())

    def write_config(self, config):
        (self.root / "campaign.json").write_text(json.dumps(config))

    def test_init_safe_defaults(self):
        self.initialize()
        self.assertEqual(self.config(), {
            "schema_version": 1, "name": "Synthetic Campaign",
            "county": "Synthetic County", "state": "CA",
        })
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["campaign.json", "private"])

    def test_init_rejects_blank_names_counties_and_invalid_states(self):
        cases = [(field, value) for field in ("name", "county")
                 for value in ("", " ", "\t\n")]
        cases += [("state", value) for value in ("", "C", "CAL", "C1", " CA ")]
        for index, (field, value) in enumerate(cases):
            with self.subTest(field=field, value=value):
                values = {"name": "Synthetic", "county": "Synthetic", "state": "CA"}
                values[field] = value
                root = self.base / f"invalid-{index}"
                result = self.run_cli(
                    "init", "--name", values["name"], "--county", values["county"],
                    "--state", values["state"], root=root, returncode=1,
                )
                expected = ("State must be a two-letter code" if field == "state"
                            else "Missing campaign field: " + field)
                self.assertIn(expected, result.stderr)
                self.assertFalse((root / "campaign.json").exists())
                self.assertFalse((root / "private").exists())

    def test_a_folder_of_the_older_init_still_starts_a_records_project(self):
        self.initialize()
        self.write_config({**self.config(), "country": "US", "jurisdiction_verified": False, "law_package_status": "unreviewed",
                           "external_sends": "disabled", "publication": "manual", "newsletter": {"mode": "not_configured"}})
        project = self.base / "records"
        done = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", "project-init", "--project", str(project), "--campaign-root", str(self.root)],
                              cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, json.loads((project / "campaign.json").read_text())["display_name"]), (0, "Synthetic Campaign"), done.stderr)

    def test_init_refuses_to_overwrite_existing_campaign(self):
        self.initialize()
        original = (self.root / "campaign.json").read_bytes()
        result = self.run_cli(
            "init", "--name", "Replacement", "--county", "Other Synthetic",
            "--state", "NY", returncode=1,
        )
        self.assertIn("Stopped:", result.stderr)
        self.assertEqual((self.root / "campaign.json").read_bytes(), original)

    def test_a_start_loads_no_page_of_the_records_console(self):
        # Every command pays for what its start loads: one import of a console page made each start 2.5 times as long.
        started = subprocess.run([sys.executable, "-B", "-X", "importtime", "-m", "campaign_tool", "init", "--help"],
                                 cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
        loaded = [line.split("|")[-1].strip() for line in started.stderr.splitlines()]
        self.assertIn("campaign_tool.cli", loaded)
        self.assertEqual([name for name in loaded if name.startswith("campaign_tool.records.console_")], [])

    def test_an_old_command_says_it_ended_and_init_names_itself(self):
        for command, text in (("kit", "archive-starter-1221"), ("init", "usage: campaign_tool init [-h]")):
            done = subprocess.run([sys.executable, "-B", "-m", "campaign_tool", command],
                                  cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
            self.assertEqual((done.returncode, text in done.stderr, "archive-starter" in done.stderr), (2, True, command == "kit"))

    def test_config_validation_rejects_malformed_or_missing_fields(self):
        self.initialize()
        original = self.config()
        cases = []
        for field in ("name", "county", "state"):
            missing = dict(original)
            del missing[field]
            cases.append((missing, "Missing campaign field: " + field))
            for value in (None, 7, "", " \t"):
                cases.append(({**original, field: value}, "Missing campaign field: " + field))
        for value in (0, 2, "1", None):
            cases.append(({**original, "schema_version": value}, "Unsupported campaign schema"))
        cases.append(([original], "Unsupported campaign schema"))  # not an object
        for value in ("ca", "C1", "CAL"):
            cases.append(({**original, "state": value}, "Use a two-letter state code"))
        for config, expected in cases:
            with self.subTest(config=config):
                self.write_config(config)
                with self.assertRaisesRegex(ValueError, expected):
                    cli.read_config(self.root)
        (self.root / "campaign.json").write_text("{not valid json")
        with self.assertRaises(ValueError):
            cli.read_config(self.root)


if __name__ == "__main__":
    unittest.main()
