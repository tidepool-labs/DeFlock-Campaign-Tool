"""CI set-up sets aside an apt source file only when it lists nothing but packages.microsoft.com."""
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "tools/ci_skip_unused_apt_sources.sh"
MICROSOFT = "https://packages.microsoft.com/ubuntu/26.04/prod"
UBUNTU = "http://archive.ubuntu.com/ubuntu"
SOURCES = {
    # set aside: every live address is on packages.microsoft.com (one-line and deb822 formats)
    "microsoft-prod.list": f"deb [arch=amd64 signed-by=/usr/share/keyrings/microsoft-prod.gpg] {MICROSOFT} resolute main\n",
    "azure-cli.sources": "Types: deb\nURIs: https://packages.microsoft.com/repos/azure-cli/\nSuites: resolute\n"
                         "Components: main\nSigned-By: /usr/share/keyrings/microsoft.gpg\n",
    "old-archive.list": f"# deb {UBUNTU} resolute main\ndeb {MICROSOFT} resolute main\n",
    # kept: the Ubuntu archive, or any address this script does not know
    "ubuntu.sources": "Types: deb\nURIs: mirror+file:/etc/apt/apt-mirrors.txt\nSuites: resolute resolute-updates\n"
                      "Components: main universe\nSigned-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n",
    "mixed.list": f"deb {MICROSOFT} resolute main\ndeb {UBUNTU} resolute main\n",
    "mixed.sources": f"Types: deb\nURIs: {UBUNTU} {MICROSOFT}\nSuites: resolute\nComponents: main\n",
    "lookalike.list": "deb https://packages.microsoft.com.example.org/ubuntu resolute main\n",
    "switched-off.list": f"# deb {MICROSOFT} resolute main\n",
}
SET_ASIDE = {"microsoft-prod.list", "azure-cli.sources", "old-archive.list"}


class UnusedAptSources(unittest.TestCase):
    def test_only_files_that_list_nothing_but_the_microsoft_host_are_set_aside(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in SOURCES.items():
                Path(tmp, name).write_text(text, encoding="utf-8")
            Path(tmp, "notes.txt").write_text(f"deb {MICROSOFT} resolute main\n", encoding="utf-8")  # apt never reads it
            for attempt in ("first run", "second run changes nothing"):
                with self.subTest(attempt):
                    subprocess.run(["bash", str(SCRIPT), tmp], check=True, capture_output=True, text=True, timeout=60)
                    expected = {name + ".disabled" if name in SET_ASIDE else name: text for name, text in SOURCES.items()}
                    expected["notes.txt"] = f"deb {MICROSOFT} resolute main\n"
                    self.assertEqual({path.name: path.read_text(encoding="utf-8") for path in Path(tmp).iterdir()}, expected)

    def test_a_missing_directory_argument_is_refused(self):
        done = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=60)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("usage:", done.stderr)

    def test_every_workflow_that_updates_apt_sets_the_source_aside_first(self):
        # The script only helps where a workflow calls it before its first update; a new apt step must do the same.
        call = "sudo bash tools/ci_skip_unused_apt_sources.sh /etc/apt/sources.list.d"
        found = []
        for path in sorted((SCRIPT.parents[1] / ".github/workflows").glob("*.yml")):
            text = path.read_text(encoding="utf-8")
            if "apt-get update" in text:
                found.append(path.name)
                self.assertIn(call, text, path.name)
                self.assertLess(text.index(call), text.index("apt-get update"), path.name)
        self.assertTrue(found, "no workflow updates apt any more: retire the script and this module")


if __name__ == "__main__":
    unittest.main()
