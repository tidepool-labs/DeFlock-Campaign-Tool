"""Synthetic saved mail for tests: one message and the export files and receipt that `records adopt-mail` reads.

No live mailbox, private record or network.
"""
from email.message import EmailMessage
from email.policy import SMTP
import hashlib
import json
import os
from pathlib import Path

from campaign_tool.records import mail_adoption
from campaign_tool.records.intake import eml_export, mail_delta
from campaign_tool.records.original_store import Store
from campaign_tool.records.run import Pipeline

PDFS = {letter: ("%PDF-1.4\nSynthetic document " + letter + "\n%%EOF\n").encode()
        for letter in "ABCDEFGHI"}


PLATE, OFFICER, PHONE = "7ABC123", "Deputy Marcus Quill", "805-555-0147"
POLICY = f"""FICTIONAL TRAINING MATERIAL - NOT A REAL AGENCY POLICY

Automated License Plate Reader Usage and Privacy Policy, version demo-2
Effective March 1, 2025.

1. Purpose. ALPR data may be used only for authorized purposes: locating stolen
vehicles and vehicles associated with an active investigation.

2. Authorized users. Access is limited to sworn personnel who have completed
training, for example {OFFICER}, reachable at {PHONE}.

3. Retention. ALPR detections that are not connected to an investigation are
retained for 90 days and then purged automatically. Example detection {PLATE}.

4. Sharing. Detections may be shared with other law enforcement agencies in
California. Out-of-state agencies and federal agencies may request a search
through the vendor's nationwide network; the requesting agency records the reason.

5. Audit. The system keeps an audit log of each query, including the user,
date, time and stated purpose. Supervisors review the audit log quarterly.
"""


def synthetic_email(body="Attached is the ALPR usage and privacy policy responsive to your request.\n",
                    attachment=POLICY.encode(), filename="alpr-policy.txt", message_id="<r42@agency.example.invalid>"):
    message = EmailMessage()
    message["From"] = "records@agency.example.invalid"
    message["To"] = "requests@campaign.example.invalid"
    message["Subject"] = "Response to records request 2026-0042"
    message["Date"] = "Tue, 15 Sep 2026 10:00:00 -0700"
    message["Message-ID"] = message_id
    message.set_content(body)
    if attachment is not None:
        message.add_attachment(attachment, maintype="text", subtype="plain", filename=filename)
    return message.as_bytes(policy=SMTP)


def synthetic_message(body=None, html=None):
    msg = EmailMessage()
    msg["From"] = "records@agency.example.invalid"
    msg["To"] = "organizer@campaign.example.invalid"
    msg["Subject"] = "Synthetic collection delivery"
    msg["Message-ID"] = "<fixture-bridge@agency.example.invalid>"
    msg.set_content(body if body is not None else "Seven collections follow.\n")
    if html is not None:
        msg.add_alternative(html, subtype="html")
    msg.add_attachment(PDFS["A"], maintype="application", subtype="pdf", filename="A.pdf")
    for i, part in enumerate(msg.walk()):
        if part.is_multipart():
            part.set_boundary("synthetic-bridge-boundary-" + str(i))
    return msg, msg.as_bytes(policy=SMTP)


def open_store(export, root):
    """The step that saves mail, with an open run in a new and empty project at ``root``."""
    Pipeline(root)
    step = Store(export, root / "intake", root / "ledger.sqlite")
    step.start_run(mail_adoption._identity(None))
    return step


def private_dirs(root, relative):
    """Create each fixture directory below root as 0700, whatever the umask.

    Path.mkdir(parents=True, mode=...) applies mode only to the leaf; the
    intermediate directories follow the ambient umask (0755 under 0022), which
    the private-component snapshot guard rightly refuses.
    """
    current = Path(root)
    for part in Path(relative).parts:
        current = current / part
        try:
            current.mkdir(mode=0o700)
        except FileExistsError:
            continue
        os.chmod(current, 0o700)


def legacy_export(root, *, body=None, html=None, uid=41, validity=900, folder="Records", message=None):
    """Independent legacy-shape fixture: CAS paths and integer walk indexes.

    ``message`` is (parsed message, its exact bytes) for a test that brings its own mail.
    """
    msg, raw = message or synthetic_message(body, html)

    def blob(data):
        sha = hashlib.sha256(data).hexdigest()
        path = Path("objects") / sha[:2] / sha
        private_dirs(root, path.parent)
        eml_export._ensure_private(root / path, data)
        return {"path": str(path), "sha256": sha, "bytes": len(data)}

    attached = []
    for index, part in enumerate(msg.walk()):
        if part.get_filename():
            item = blob(part.get_payload(decode=True))
            item.update(part=index, filename=mail_delta.safe_filename(part.get_filename()),
                        original_filename=part.get_filename(), content_type=part.get_content_type())
            attached.append(item)
    receipt = {"complete": True, "account_id": "fixture-account", "folder": folder,
               "uidvalidity": validity, "uid": uid, "bytes": len(raw),
               "internaldate": "2026-01-02T03:04:05Z", "original_eml": blob(raw), "attachments": attached}
    key = hashlib.sha256(json.dumps([receipt[k] for k in ("account_id", "folder", "uidvalidity", "uid")]).encode()).hexdigest()
    path = root / "receipts" / (key + ".json")
    private_dirs(root, "receipts")
    eml_export._ensure_private(path, (json.dumps(receipt, sort_keys=True) + "\n").encode())
    return path, receipt
