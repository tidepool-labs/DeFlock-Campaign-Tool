"""Shared docket, repeated item numbers, late arrivals and the console export boundary."""
import csv
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from campaign_tool.records import approval_queue as aq, ask_ledger as ledger, console_export, console_snapshot
from campaign_tool.records.console_page_asks import beside


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)


class Ledger(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve() / "demo"
        self.history = self.project / "mail-history"
        self.history.mkdir(parents=True)
        self.root = ledger.directory(self.project)
        self.root.mkdir(mode=0o700)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.receipts = [{"folder": f, "uidvalidity": 91, "uid": i, "sha256": c * 64}
                         for f, i, c in (("Sent", 5, "a"), ("Sent", 6, "b"), ("INBOX", 8, "c"))]
        self.sync = dict(time_utc=self.now.isoformat(), success=True, failures=[], in_progress=False,
                         messages=3, message_receipts=self.receipts,
                         folders=[dict(folder=f, uidvalidity=91, messages=n) for f, n in (("Sent", 2), ("INBOX", 1))])
        mail = dict(agency="city", request="A", date="2026-03-10", round="Original",
                    text="Letter\n4. Inspection log\nand photographs\n5) Permit history\n> 8. Never borrow this quote")
        self.catalog = dict(source_project_id=aq._project_id(self.project), agencies={"city": "City", "park": "Park"},
                            covered=["city", "park"], mail={
                                "a" * 64: [mail], "b" * 64: [dict(mail, round="Later", text="(4) Revised permit log")],
                                "c" * 64: [dict(mail, date="2026-03-12", text="Released <plan> & letter")]})
        self.answer = dict(agency="City", request="A", round="Original", subject="Inspection", answer_id="R1",
                           item="4", answer_type="Material supplied", anchor_id="F1", position="2")
        self.unit = dict(agency="City", request="A", record_id="F1", sha256="d" * 64)
        self.csv("MESSAGE-INDEX.csv", [self.receipts[0]])  # the index alone misses both later messages
        self.csv("REQUEST-ANSWERS.csv", [self.answer])
        self.csv("RECEIVED-FILES.csv", [dict(self.unit, title="Inspection register")])
        self.csv("PAGE-LEDGER.csv", [dict(self.unit, page="2", read="yes", facts="internal page fact")])
        self.save()

    def save(self):
        write(self.history / "SYNC-STATUS.json", self.sync)
        write(self.root / "correspondence.json", self.catalog)

    def csv(self, name, rows):
        path = self.root / name
        with path.open("w", newline="", encoding="utf-8") as handle:
            out = csv.DictWriter(handle, fieldnames=ledger.TABLES[name].split())
            out.writeheader()
            out.writerows(rows)
        path.chmod(0o600)

    def test_round_and_unit_identity(self):
        data = ledger.load(self.project)
        asks = data["agencies"]["city"]["asks"]
        self.assertEqual([(a["id"], a["status"]) for a in asks],
                         [("Sent:5#4", "produced"), ("Sent:5#5", "unknown"), ("Sent:6#4", "unknown")])
        self.assertEqual(asks[0]["refs"], ["R1 · F1 p.2"])
        self.assertEqual(asks[0]["text"], "Inspection log\nand photographs")
        self.assertFalse(data["agencies"]["park"]["messages"])
        for changes in [dict(read="no"), dict(sha256="e" * 64), dict(agency="Park"), dict(request="B")]:
            self.csv("PAGE-LEDGER.csv", [{**self.unit, "read": "yes", "page": "2", "facts": "unread", **changes}])
            city = ledger.load(self.project)["agencies"]["city"]
            self.assertEqual(city["asks"][0]["status"], "unknown")
            self.assertFalse(city["held"])
            self.assertTrue(city["gaps"])
        self.csv("PAGE-LEDGER.csv", [dict(self.unit, page="2", read="yes", facts="internal page fact")])
        self.catalog["outcomes"] = {"city": {"Sent:5#4": {"status": "denied", "cite": "INBOX:8"}}}
        self.save()
        self.assertEqual(ledger.load(self.project)["agencies"]["city"]["asks"][0]["status"], "denied")
        self.catalog["mail"]["c" * 64][0]["request"] = "B"
        self.save()
        self.assertEqual(ledger.model(self.project)["state"], "unavailable")

    def test_readback_pin_and_private_export(self):
        dest = self.project.parent / "copy"
        dest.mkdir(mode=0o700)
        console_export.write_model(self.project, dest, self.now.timestamp(), {ledger.MODEL: ledger.model})
        pin = console_snapshot.Pin(dest, "test", aq._project_id(self.project), "test", self.now.isoformat())
        source = console_snapshot.SnapshotSource(pin)
        row = dict(id="item", agency_id="city", request_id="new", revision=0, body="1. Draft <text>")
        page = beside(row, source.ask_history())
        self.assertIn("Released &lt;plan&gt; &amp; letter", page)
        self.assertIn("Inspection log", page)
        self.assertIn("Revised permit log", page)
        self.assertIn("Draft &lt;text&gt;", page)
        self.assertNotIn("internal page fact", json.dumps(source.ask_history()))
        self.assertNotIn("a" * 64, json.dumps(source.ask_history()))
        other = console_snapshot.SnapshotSource(pin._replace(source_project_id="other"))
        self.assertIsNone(other.ask_history())
        self.assertIn("missing", beside(row, other.ask_history()))

    def test_missing_stale_and_new_mail(self):
        data = ledger.load(self.project)
        self.assertEqual(ledger.gaps(data, "park", self.now), [])
        self.assertTrue(ledger.gaps(data, "unlisted", self.now))
        self.assertTrue(ledger.gaps(data, "city", self.now - timedelta(seconds=1)))
        self.assertTrue(ledger.gaps(data, "city", self.now + timedelta(days=1)))
        self.receipts.append(dict(self.receipts[-1], uid=10, sha256="1" * 64))
        self.sync["messages"] += 1
        self.sync["folders"][1]["messages"] += 1
        self.save()
        new = ledger.load(self.project)
        self.assertNotEqual(new["coverage"], data["coverage"])
        self.assertTrue(ledger.gaps(new, "city", self.now))
        self.catalog["mail"]["1" * 64] = [dict(self.catalog["mail"]["c" * 64][0], text="Another release")]
        self.save()
        self.assertEqual(ledger.load(self.project)["agencies"]["city"]["messages"][-1]["text"], "Another release")
        self.csv("MESSAGE-INDEX.csv", [dict(self.receipts[0], uidvalidity=92)])
        self.assertEqual(ledger.model(self.project)["state"], "unavailable")

    def test_no_fallback_on_unsafe_input(self):
        path = self.root / "PAGE-LEDGER.csv"
        os.chmod(path, 0o644)
        self.assertEqual(ledger.model(self.project)["state"], "unavailable")
        path.rename(self.root / "outside")
        path.symlink_to(self.root / "outside")
        self.assertEqual(ledger.model(self.project)["state"], "unavailable")
