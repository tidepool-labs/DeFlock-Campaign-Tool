"""AGE-2087: every agency letter is signed with the campaign sign-off (campaign.json `signoff`, else `display_name`),
never a name slot. The neutral default carries no SLO text; the SLO campaign sets `"signoff": "DeFlockSLO"`."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from campaign_tool.records import approval_queue as aq, campaign_config, draft_import, draft_templates as dt
from tests.records.test_approval_drafts import finding, item, received
from tests.records.test_draft_import import document

NAME_SLOT = re.compile(r"\[(?:your name|name|signature|sign-off|"
                       r"EDIT ME: (?:name|signature|sign-off|requester[^\]]*))\]", re.IGNORECASE)
DEADLINE = {"date_text": "November 30", "date": "2026-11-30", "page": 1, "quote": "We will respond by November 30."}
ITEMS = {"reply-extension": item(1, "extension", deadlines=[DEADLINE]), "appeal-denial": item(2, "denial"),
         "fee-reply": item(3, "fee"), "followup-missing-records": item(4, "response", [finding(40)])}


def letter(body):
    """The text G signs: everything before the reviewer footer."""
    return body.split("\n---\n")[0]


class RendererSignoff(unittest.TestCase):
    def test_every_reply_kind_is_signed_with_the_default_or_given_signoff(self):
        self.assertEqual(dt.SIGNOFF, campaign_config.DEFAULT_DISPLAY_NAME)
        for kind, source in ITEMS.items():
            with self.subTest(kind=kind):
                rendered = dt.render(source)
                assert rendered is not None
                got, body, _ = rendered
                self.assertEqual(got, kind)
                self.assertTrue(letter(body).rstrip("\n").endswith("Thank you,\n\n" + dt.SIGNOFF), kind)
                self.assertIsNone(NAME_SLOT.search(body))
                other = dt.render(source, signoff="DeFlockSLO")
                assert other is not None
                self.assertEqual(other[1], body.replace("\n\n%s\n" % dt.SIGNOFF, "\n\nDeFlockSLO\n"))

    def test_every_no_response_kind_is_signed(self):
        for kind in dt.FOLLOWUP_KINDS:
            for signature, expected in ((None, dt.SIGNOFF), ("Cedar Civic", "Cedar Civic")):
                with self.subTest(kind=kind, signature=signature):
                    body = dt.render_followup(
                        kind, agency="Agency A", request_id="req-1", asked="", request_date="2030-01-01",
                        clock_kind="determination", clock_date="2030-01-12", deadline={}, limits=[],
                        as_of="2030-02-01", signature=signature, reminder_date="2030-01-20")
                    self.assertTrue(body.endswith(f"Thank you,\n\n{expected}\n"))
                    self.assertIsNone(NAME_SLOT.search(body))


class CampaignSetting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "project"
        self.root.mkdir(mode=0o700)

    def config(self, **fields):
        (self.root / "campaign.json").write_text(json.dumps({"schema_version": 1, **fields}), encoding="utf-8")

    def test_default_override_and_invalid(self):
        self.assertEqual(campaign_config.load(self.root).signoff, "Records project")  # no file: neutral, no SLO text
        self.config()
        self.assertEqual(campaign_config.load(self.root).signoff, "Records project")
        self.config(display_name="Cedar Civic Records")
        self.assertEqual(campaign_config.load(self.root).signoff, "Cedar Civic Records")  # project-init writes this
        self.config(display_name="Cedar Civic Records", signoff="DeFlockSLO")
        self.assertEqual(campaign_config.load(self.root).signoff, "DeFlockSLO")
        for bad in ("", " Cedar", "a\nb", "x" * 81, 7, None):
            with self.subTest(signoff=bad):
                self.config(signoff=bad)
                with self.assertRaisesRegex(ValueError, "^campaign_config_invalid$"):
                    campaign_config.load(self.root)

    def queue(self):
        path = self.root / "received-run-1.json"
        path.write_text(json.dumps(received(list(ITEMS.values()))), encoding="utf-8")
        return aq.queue_received_items(self.root, "run-1", path)

    def test_reply_queue_signs_with_the_campaign_setting(self):
        self.config(signoff="Cedar Civic")
        self.assertEqual(self.queue()["created"], 4)
        rows = aq.load_queue(self.root)
        self.assertEqual(sorted(r["kind"] for r in rows), sorted(ITEMS))
        for row in rows:
            self.assertIn("Thank you,\n\nCedar Civic\n", row["body"])
            self.assertIsNone(NAME_SLOT.search(row["body"]))

    def test_invalid_campaign_config_refuses_before_any_queue_write(self):
        self.config(signoff="")
        with self.assertRaises(aq.ApprovalQueueError) as ctx:
            self.queue()
        self.assertEqual(ctx.exception.args[0], "campaign_config_invalid")
        self.assertFalse((self.root / "approvals").exists())


class ImportRefusesNameSlot(unittest.TestCase):
    def test_placeholder_sign_offs_are_refused_and_a_signed_body_is_not(self):
        signed = dict(document(), body="Hello,\n\nPlease supply the records.\n\nThank you,\n\nDeFlockSLO\n")
        self.assertEqual(draft_import.validate(signed)["body"], signed["body"])
        for slot in ("[Your name]", "[YOUR NAME]", "[name]", "[EDIT ME: name]", "[EDIT ME: signature]",
                     "[EDIT ME: sign-off]"):
            with self.subTest(slot=slot):
                with self.assertRaises(aq.ApprovalQueueError) as ctx:
                    draft_import.validate(dict(signed, body=signed["body"].replace("DeFlockSLO", slot)))
                self.assertEqual(ctx.exception.args[0], "input_signoff")
        other_slot = dict(signed, body="To: [EDIT ME: recipient and contact]\n" + signed["body"])
        self.assertEqual(draft_import.validate(other_slot)["body"], other_slot["body"])


if __name__ == "__main__":
    unittest.main()
