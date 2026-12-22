"""Synthetic saved mail for tests: one message and the export files and receipt that `records adopt-mail` reads.

Imports only what stays when the old mail writer (`records/runner/`) and `export_bridge.py` go, so that a test of kept
behaviour does not need them just to load. No live mailbox, private record or network.
"""
from email.message import EmailMessage
from email.policy import SMTP
import hashlib
import json
import os
from pathlib import Path

from campaign_tool.records.intake import eml_export, mail_delta

PDFS = {letter: ("%PDF-1.4\nSynthetic document " + letter + "\n%%EOF\n").encode()
        for letter in "ABCDEFGHI"}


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
