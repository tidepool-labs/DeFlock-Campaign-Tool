"""Only the exact approved recipient split and the office's own numbered request may rescue a reminder."""
from unittest import TestCase

from campaign_tool.records import approval_queue as aq, ask_ledger
from campaign_tool.records.outcomes import mail_filing, received_items
from tests.records.test_mail_filing import message

SUBJECT = "Records request #308: outstanding items 3 and 4"
WHEN = "2026-11-10T20:00:00+00:00"
OFFICE = "city-clerk"


def project(*, subject=SUBJECT, sent=None, to="desk@agency.example", body="Please update us on #308.",
            other=None, prior="CL-308", day="2026-10-02", decision=None, status="approved", reviewed=(),
            known=(), verified=True, revision=3):
    letter = message(7, "Sent", subject=sent or subject, To=to)
    sha = letter["eml_sha256"]
    key = mail_filing._key(letter)
    envelope = dict(to="desk@agency.example", subject=subject)
    row = dict(id="a"*64, revision=3, status=status, kind=aq.CORRESPONDENCE, approval_unverified=not verified,
               agency_id="city", request_id="99-4321", body=body, evidence=dict(envelope=envelope))
    place = dict(queue_id=row["id"], revision=revision, state="placed",
                 sent_from_mail=dict(folder="Sent", uid=7, at=WHEN))
    history = [dict(type="sent", cite="Sent:1", request=prior, date=day)]
    if other:
        history.append(dict(type="received", cite="INBOX:2", request=other, date=day))
    history.extend(dict(type="sent", cite="Sent:7", request=ref, date="2026-11-10") for ref in reviewed)
    owner = dict(agency=OFFICE, envelope=ask_ledger.digest(envelope))
    data = dict(active={key: sha}, agencies={OFFICE: dict(name="Clerk", messages=history)},
                non_case=set(), custodians={row["id"]: owner})
    item = dict(original_sha256=sha, item_id=received_items.item_id(sha), kind="other")
    report = {"items": [item]}
    mail_filing.project(report, data=data, queue=[row], placements=[place], messages={key: letter},
                        stamps={key: WHEN}, decisions={sha: decision} if decision else {},
                        registered=set(known), filings=[], signals={})
    return report["mail_filing"]


class TestSplitLetter(TestCase):
    def test_one_number_in_approved_and_sent_reminder_keeps_original_clock(self):
        for subject in (SUBJECT, "Public records PRR #308", "PRA #308", "CPRA #308"):
            with self.subTest(subject=subject):
                result = project(subject=subject)
                self.assertEqual(result["unregistered_sent"], 0)
                case, = result["requests"]
                self.assertEqual((case["agency_id"], case["request_id"], case["submitted_at"]),
                                 (OFFICE, "CL-308", "2026-10-02"))
                self.assertEqual(case["sources"][0]["revision"], 3)

    def test_office_cannot_inherit_another_offices_request_or_guess_from_text(self):
        for changes in (dict(subject="Calendar #308"), dict(subject="Records request #30"),
                        dict(subject="Records request #308B"), dict(subject="Records request #308-1"),
                        dict(subject="Records request #308/1"), dict(body="Status of #308.5."),
                        dict(subject="Records request #308 and #309"), dict(subject="PRR #308 for 23-100"),
                        dict(subject="Case #308 and 309"), dict(body="Follow-up on #309"),
                        dict(body="Follow-up on #308 and #309"), dict(sent="Forwarded request #308"),
                        dict(to="other@agency.example"), dict(other="BC-308"), dict(prior="30-308"),
                        dict(known=[(OFFICE, "DD-308")]), dict(day="2026-11-11"), dict(revision=2),
                        dict(status="pending"), dict(verified=False), dict(reviewed=["CL-308", "CL-309"]),
                        dict(decision={"request_id": "unmatched"})):
            with self.subTest(changes=changes):
                self.assertFalse(project(**changes)["requests"])

    def test_exact_review_for_the_sent_copy_still_takes_precedence(self):
        result = project(reviewed=["CL-290"])
        row, = result["requests"]
        self.assertEqual((row["agency_id"], row["request_id"]), (OFFICE, "CL-290"))
