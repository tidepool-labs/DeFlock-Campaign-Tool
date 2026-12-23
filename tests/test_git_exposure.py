"""init refuses the engine folder. Temporary synthetic folders only; nothing touches the network."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from campaign_tool import cli  # noqa: E402


def snapshot(root):
    out = {}
    for path in sorted(Path(root).rglob("*")):
        st = path.lstat()
        out[str(path)] = (st.st_mode, None if path.is_dir() or path.is_symlink() else path.read_bytes())
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()

class InitRefusalTests(Base):
    def engine(self):
        engine = self.base / "engine"
        engine.mkdir()
        return engine

    def test_init_refuses_engine_root_descendant_and_alias_before_write(self):
        engine = self.engine()
        alias = self.base / "alias"
        alias.symlink_to(engine)
        before = snapshot(self.base)
        with mock.patch.object(cli, "engine_checkout_root", return_value=engine):
            for target in (engine, engine / "a" / "b" / "camp", alias / "camp"):
                with self.assertRaises(ValueError) as caught:
                    cli.refuse_engine_directory(target)
                self.assertIn("outside the engine checkout", str(caught.exception))
                self.assertIsInstance(caught.exception, ValueError)
            cli.refuse_engine_directory(self.base / "engine-sibling")  # prefix lookalike is fine
        self.assertEqual(snapshot(self.base), before)

    def test_cli_init_inside_engine_exits_1_and_writes_nothing(self):
        engine = self.engine()
        before = snapshot(self.base)
        argv = ["init", "--directory", str(engine / "camp"), "--county", "X", "--state", "CA", "--name", "N"]
        with mock.patch.object(cli, "engine_checkout_root", return_value=engine), \
                mock.patch.object(sys, "argv", ["campaign_tool", *argv]), \
                mock.patch.object(sys, "stderr"), self.assertRaises(SystemExit) as caught:
            cli.main()
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(snapshot(self.base), before)

    def test_installed_package_has_no_source_checkout_root(self):
        fake = self.base / "site" / "campaign_tool"
        fake.mkdir(parents=True)
        (fake / "cli.py").write_text("")
        with mock.patch.object(cli, "__file__", str(fake / "cli.py")):
            self.assertIsNone(cli.engine_checkout_root())
        self.assertEqual(cli.engine_checkout_root(), REPO_ROOT)

    def test_an_installed_package_starts_a_campaign(self):
        with mock.patch.object(cli, "engine_checkout_root", return_value=None):
            cli.main(["init", "--directory", str(self.base / "camp"), "--county", "X", "--state", "CA", "--name", "N"])
        self.assertTrue((self.base / "camp" / "campaign.json").is_file())

    def test_resolution_error_refuses_init(self):
        with mock.patch.object(cli, "engine_checkout_root", return_value=self.base), \
                mock.patch.object(Path, "resolve", side_effect=OSError("denied")):
            with self.assertRaises(ValueError):
                cli.refuse_engine_directory(self.base / "x")


class AroundTheWorkTests(Base):
    def init(self, folder):
        return subprocess.run([sys.executable, "-B", "-m", "campaign_tool", "init", "--directory", str(folder), "--name", "N", "--county", "C", "--state", "CA"],
                              cwd=REPO_ROOT, umask=0o022, capture_output=True, text=True, encoding="utf-8")

    def test_init_creates_owner_only_files_whatever_the_umask(self):
        camp = self.base / "camp"
        self.assertEqual(self.init(camp).returncode, 0)
        self.assertEqual([oct(p.stat().st_mode & 0o777) for p in (camp, camp / "campaign.json", camp / "private")], ["0o700", "0o600", "0o700"])

    def test_an_error_hides_control_letters_and_keeps_readable_ones(self):
        (self.base / "file").write_text("")
        done = self.init(self.base / "file" / "C\u00e4dar\x1b[31m")
        self.assertEqual((done.returncode, "C\u00e4dar\\x1b[31m" in done.stderr, "\x1b" in done.stderr), (1, True, False))


if __name__ == "__main__":
    unittest.main()
