"""flock_store_check contacts: an agency folder without CONTACT.csv is no error; a CONTACT.csv that is there is always checked."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("_store_check_contacts", Path(__file__).parents[2] / "tools" / "flock_store_check.py")
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)


class ContactsSectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name)
        for slug in ("a", "b"):
            (self.store / "agencies" / slug).mkdir(parents=True)

    def test_missing_contact_files_are_none(self):
        self.assertEqual(check.contacts(self.store), ([], ["none"]))

    def test_header_only_or_linked_contact_file_still_fails(self):
        contact = self.store / "agencies" / "a" / "CONTACT.csv"
        contact.write_text(",".join(check.email_tool.COLS) + "\n")
        self.assertEqual(check.contacts(self.store), (["a: contact: no records row"], []))
        contact.unlink()
        (self.store / "agencies" / "b" / "CONTACT.csv").symlink_to(self.store / "nowhere.csv")
        self.assertEqual(check.contacts(self.store), (["b: contact: CONTACT.csv missing or unreadable"], []))


if __name__ == "__main__":
    unittest.main()
