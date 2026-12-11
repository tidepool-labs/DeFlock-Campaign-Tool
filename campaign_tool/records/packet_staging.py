"""Stage 17 producer: one G-signed update packet becomes a publish proposal, approved and staged (never live).

``publish`` stages only ledger proposals whose privacy clearance is current. A per-document proposal earns that from its
document's privacy stage. A packet proposal (id ``prop_pkt_<packet>_r<revision>``) earns it from the packet itself: the
revision is still approved (or written) and unexpired, ``public_packets.clean`` passes again (privacy patterns, legal
wording, verified citations), and G's SSH signature over that exact revision verifies against the CURRENT trust anchor.
``current`` re-checks all of this inside every ``publish.approve``/``publish.publish`` call, so a revoked key, a newer
revision, a rejection or an edited file stops the next publish. Withdrawal is unchanged and needs no clearance:
``records publish --rollback --root <project>/processing-v1 --proposal <id> --staging <dir>``.

The public bytes are the signed title, text and citation refs; nothing else from the packet or project is copied. Nothing
is sent, deployed or made public: the staging target is a private directory the caller names. Refusals carry codes only.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time

from .. import approval
from . import public_packets as pp
from . import publish
from .ledger import store
from .run import Root

PREFIX = "prop_pkt_"
PROPOSAL = re.compile(r"prop_pkt_([0-9a-f]{16})_r(0|[1-9][0-9]{0,8})")
MANIFEST, PRIVACY, SIGNED = "records-packet-proposal-v1", "records-packet-privacy-v1", "records-packet-approval-v1"
TOOL = "records-packet-staging-v1"
NOT_CURRENT = "packet_clearance_not_current"


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def proposal_id(ident, revision):
    return f"{PREFIX}{ident}_r{revision}"


def render(packet):
    """The public page: the signed title, text and citation refs, nothing else."""
    lines = ["# " + packet["title"], "", packet["text"].rstrip("\n")]
    if packet["citations"]:
        lines += ["", "Sources:", *("- " + cite["ref"] for cite in packet["citations"])]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _signed(project, ident, revision, now):
    """-> (row, packet, principal) for a packet revision G approved and that still verifies. Read-only; PacketError."""
    def use(lock):
        row = pp._get(pp.fold(lock.events()), ident, revision)
        pp._need(row["status"] in ("approved", "written"), "packet_not_approved")
        pp._need(not pp._expired(row, now), "packet_expired")  # written revisions expire too
        packet = pp.clean(row["packet"])
        pp._need(_sha(pp._canon(packet).encode()) == row["digest"], "packet_invalid")
        pp._need(bool(packet["documents"]), "document_required")
        try:
            who = approval.verify(pp._payload(project, row), row["signature"])
        except approval.TrustUnavailable:
            raise pp.PacketError("approval_unavailable") from None
        except approval.ApprovalError:
            raise pp.PacketError("approval_required") from None
        pp._need(who == row["signed_by"], "approval_required")
        return row, packet, who
    return pp._reading(project, True, use, pp._no_packet)


def _bindings(project, row, packet, who):
    """Deterministic proposal files: the same signed revision always yields the same bytes and digests."""
    prop, public = proposal_id(row["id"], row["revision"]), render(packet)
    common = {"proposal_id": prop, "packet_id": row["id"], "revision": row["revision"], "packet_sha256": row["digest"],
              "project_id": pp.project_id(project), "public_content_sha256": _sha(public)}
    signer = {"signed_by": who, "signature_sha256": _sha(row["signature"].encode()), "scope": pp.SCOPE,
              "approved_at": pp._iso(row["approved_ts"])}
    files = {"public": public,
             "manifest": publish.encoded({"schema": MANIFEST, "original_sha256": packet["documents"][0]["sha256"],
                                          **common, **signer}),
             "privacy": publish.encoded({"schema": PRIVACY, **common, "result": "clean",
                                         "checks": ["privacy_patterns", "legal_claims", "verified_citations"]}),
             "approval": publish.encoded({"schema": SIGNED, **common, **signer})}
    return prop, files


def _digests(files):
    return tuple(_sha(files[name]) for name in ("public", "manifest", "privacy", "approval"))


def current(root, proposal, now=None):
    """Raise publish.PublishError unless this packet proposal's clearance still holds (called by publish)."""
    match = PROPOSAL.fullmatch(proposal["id"])
    if match is None:
        raise publish.PublishError(NOT_CURRENT)
    project = str(root.path.parent)  # <project>/processing-v1
    try:
        row, packet, who = _signed(project, match[1], int(match[2]), time.time() if now is None else now)
    except pp.PacketError as error:
        raise publish.PublishError("approval_unavailable" if error.code == "approval_unavailable" else NOT_CURRENT) from None
    _, files = _bindings(project, row, packet, who)
    fields = ("public_content_sha256", "manifest_sha256", "privacy_receipt_sha256", "independent_receipt_sha256")
    publish.require(_digests(files) == tuple(proposal[field] for field in fields), NOT_CURRENT)


def _receipt(con, kind, subject, digest, path, who, row):
    if con.execute("SELECT 1 FROM receipts WHERE sha256=?", (digest,)).fetchone() is not None:
        return  # content-addressed and immutable: the same signed revision already wrote it
    con.execute("INSERT INTO receipts(sha256,stage,subject_sha256,reviewer_id,role,verdict,coverage,locators,"
                "rationale,model_or_tool,input_hashes,created_at_tz,path) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (digest, "packet-" + kind, subject, "public-packets-lint" if kind == "privacy" else who,
                 "privacy" if kind == "privacy" else "owner", "pass", "{}", "[]",
                 "Packet text passed the public-packet checks" if kind == "privacy" else
                 "Owner SSH signature over the exact packet revision", TOOL,
                 json.dumps({"packet_sha256": row["digest"]}, sort_keys=True), pp._iso(row["approved_ts"]), str(path)))


def stage(project, ident, *, staging, revision=None, now=None):
    """G-approved packet -> proposal (idempotent) -> publish.approve -> publish.publish to ``staging``."""
    now = time.time() if now is None else now
    project = os.path.abspath(project)
    root = Root(os.path.join(project, "processing-v1"))
    row, packet, who = _signed(project, ident, revision, now)
    prop, files = _bindings(project, row, packet, who)
    digests = _digests(files)
    subject = packet["documents"][0]["sha256"]
    private = root.sub("proposals/private")
    paths = {"public": root.sub("proposals/public") / (prop + ".md"), "manifest": private / (prop + ".manifest.json"),
             "privacy": private / (prop + ".privacy.json"), "approval": private / (prop + ".approval.json")}
    with publish._authority(root.path) as authority:
        with store.ledger(authority.ledger) as con:
            con.execute("BEGIN IMMEDIATE")
            try:
                existing = con.execute("SELECT public_content_sha256,manifest_sha256,privacy_receipt_sha256,"
                                       "independent_receipt_sha256 FROM proposals WHERE id=?", (prop,)).fetchone()
                publish.require(existing is None or tuple(existing) == digests, "packet_proposal_changed")
                for name, path in paths.items():
                    publish._write(path, files[name])
                _receipt(con, "privacy", subject, digests[2], paths["privacy"], who, row)
                _receipt(con, "approval", subject, digests[3], paths["approval"], who, row)
                if existing is None:
                    con.execute("INSERT INTO proposals(id,tier,agency_id,public_content_sha256,manifest_sha256,"
                                "privacy_receipt_sha256,independent_receipt_sha256,owner_approval) "
                                "VALUES(?,'A',NULL,?,?,?,?,'none')", (prop, *digests))
                con.commit()
            except BaseException:
                con.rollback()
                raise
    decision = publish.approve(root.path, prop, owner_id=who)
    release = publish.publish(root.path, prop, staging=staging)
    return {"proposal_id": prop, "packet": row["id"], "revision": row["revision"], "decision": decision["decision"],
            "version": release["version"], "content_sha256": release["content_sha256"], "reused": release["reused"]}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="records packet-stage", description=(
        "Stage one G-approved update packet to a private staging directory. Never live; withdraw with "
        "records publish --rollback."), allow_abbrev=False)
    parser.add_argument("--project", required=True, help="the records project (holds public-packets.jsonl)")
    parser.add_argument("--id", required=True, help="the packet id")
    parser.add_argument("--revision", type=int, help="the signed revision (default: the current one)")
    parser.add_argument("--staging", required=True, help="private staging directory (content/, releases/, current.json)")
    args = parser.parse_args(argv)
    try:
        out = stage(args.project, args.id, staging=args.staging, revision=args.revision)
    except pp.PacketError as error:
        print(error.code, file=sys.stderr)
        return 1
    except publish.PublishError as error:
        print(error.args[0], file=sys.stderr)
        return 1
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
