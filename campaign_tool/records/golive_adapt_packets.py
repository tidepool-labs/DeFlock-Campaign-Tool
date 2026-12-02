"""Derive stage-17 live evidence from a copied public-packets journal plus copied staging release files (read-only,
structural): a written packet counts only while its exact approved bytes are the current staging release."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone

from . import golive_evidence, public_packets, run_stages

CODE = "PACKETS_EVIDENCE_BAD_INPUT"
_NAME = public_packets.JOURNAL  # fixed source name: a copied file's own name or path is never echoed
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_EVENTS = {"switch", "packet", "approved", "rejected", "cancelled", "written"}
_MAX_STAGING = 1 << 20  # current.json and manifests are small JSON objects


def _canon(value):  # the journal writer's exact line encoding
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _int(value):
    return type(value) is int


def _utc(stamp):
    if not isinstance(stamp, str) or not _STAMP.fullmatch(stamp):
        raise ValueError("invalid time")
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _text(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit


def _reason_ok(reason):  # public_packets.decide: optional, 1..500 printable characters, not only spaces
    return reason is None or (_text(reason, 500) and reason.strip() != "" and all(ord(c) >= 32 and ord(c) != 127
                                                                                  for c in reason))


def _transition_ok(event, state):
    """Check one non-packet line against what public_packets writes. ``state`` maps id -> [revision, status].

    fold() silently skips a line it cannot place (unknown id, stale revision, wrong status) and reads the fields of a
    line it does place without checking them, so every line must be one the writer could have appended here.
    """
    kind = event["event"]
    if kind == "switch":  # enable(): on + principal + round + signature; turn_off(): off + actor-shaped principal + round
        on = event.get("state") == "on"
        return ((on or event.get("state") == "off") and _int(event.get("round")) and event["round"] >= 0
                and (_text(event.get("principal"), 256) if on else isinstance(event.get("principal"), str)
                     and public_packets.ACTOR.fullmatch(event["principal"]) is not None)
                and (not on or _text(event.get("signature"), 16384)))
    ident, rev = event.get("id"), event.get("revision")
    if not (isinstance(ident, str) and ident in state and _int(rev) and rev == state[ident][0]):
        return False  # a transition names the current revision of a packet proposed earlier in this journal
    status = state[ident][1]
    if kind == "approved":
        ok = status == "proposed" and _text(event.get("principal"), 256) and _text(event.get("signature"), 16384)
    elif kind == "written":
        ok = (status == "approved" and _text(event.get("file"), 512) and isinstance(event.get("file_sha256"), str)
              and public_packets.SHA.fullmatch(event["file_sha256"]) is not None)
    else:  # rejected / cancelled
        ok = (status in ("proposed", "approved") and isinstance(event.get("actor"), str)
              and public_packets.ACTOR.fullmatch(event["actor"]) is not None and _reason_ok(event.get("reason")))
    state[ident][1] = kind
    return bool(ok)


def _events(raw):
    if not raw or not raw.endswith(b"\n") or len(raw) > public_packets.MAX_JOURNAL:
        raise ValueError("invalid journal")
    events, state = [], {}
    for seq, line in enumerate(raw.split(b"\n")[:-1]):
        try:
            event = json.loads(line.decode("utf-8"), parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            canonical = isinstance(event, dict) and _canon(event).encode() == line
        except (ValueError, UnicodeError, RecursionError):
            raise ValueError("invalid journal line") from None
        # Appended lines are canonical, so any reformatted or hand-edited line is refused.
        if (not canonical or event.get("schema") != public_packets.SCHEMA or event.get("seq") != seq
                or not isinstance(event.get("event"), str) or event["event"] not in _EVENTS
                or not _int(event.get("ts"))):
            raise ValueError("invalid journal line")
        try:
            at = datetime.fromtimestamp(event["ts"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OverflowError, OSError, ValueError):
            raise ValueError("invalid journal line") from None
        if event.get("at") != at:
            raise ValueError("invalid journal line")
        if event["event"] == "packet":
            packet, ident = event.get("packet"), event.get("id")
            if (not isinstance(packet, dict) or not _int(event.get("revision")) or event["revision"] < 0
                    or event.get("digest") != hashlib.sha256(_canon(packet).encode()).hexdigest()):
                raise ValueError("invalid packet event")
            try:
                if ident != public_packets.packet_id(packet):
                    raise ValueError("invalid packet event")
            except (KeyError, TypeError):
                raise ValueError("invalid packet event") from None
            if event["revision"] != (state[ident][0] + 1 if ident in state else 0):  # the writer numbers in order
                raise ValueError("invalid packet event")
            state[ident] = [event["revision"], "proposed"]
        elif not _transition_ok(event, state):
            raise ValueError("invalid journal line")
        events.append(event)
    return events


def _written(events):
    """Return the site-change file digests of the journal's current written, signed packets."""
    try:
        rows = public_packets.fold(events)
    except (KeyError, TypeError, ValueError):
        raise ValueError("invalid journal") from None
    digests = set()
    for row in rows.values():
        signed = (row.get("signed_by"), row.get("signature"))
        if (row["status"] == "written" and all(isinstance(x, str) and x for x in signed)
                and isinstance(row.get("file"), str) and row["file"]
                and isinstance(row.get("file_sha256"), str)
                and public_packets.SHA.fullmatch(row["file_sha256"])):
            digests.add(row["file_sha256"])
    return digests


def _object(raw):
    if not isinstance(raw, bytes) or not raw or len(raw) > _MAX_STAGING:
        raise ValueError("invalid staging copy")
    try:
        value = json.loads(raw.decode("utf-8"), parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("invalid staging copy") from None
    if not isinstance(value, dict):
        raise ValueError("invalid staging copy")
    return value


def _sha(value):
    return isinstance(value, str) and public_packets.SHA.fullmatch(value) is not None


def _staged(written, current_raw, release_raw, proposal_raw, observed_at):
    """Bind a written packet to the staging release that is current now; raise ValueError otherwise.

    ``written`` alone only means a site-change input file exists. Stage 17 is the exact approved bytes at the staging
    destination, so the copied staging ``current.json``, that release's ``manifest.json`` and the private proposal
    manifest must agree: publisher authority for the same bytes, a publish/correct release that is still current (a
    rollback or withdrawal refuses), and the proposal's site-change digest equal to a written packet's file digest.
    """
    current, release, proposal = _object(current_raw), _object(release_raw), _object(proposal_raw)
    if current.get("schema") != "records-staging-current-v1" or not isinstance(current.get("proposals"), dict):
        raise ValueError("invalid staging current")
    withdrawn = current.get("withdrawn", {})
    if not isinstance(withdrawn, dict):
        raise ValueError("invalid staging current")
    ident, version, digest = release.get("proposal_id"), release.get("version"), release.get("content_sha256")
    authority = release.get("authority")
    if (release.get("schema") != "records-staging-release-v2" or release.get("action") not in ("publish", "correct")
            or not _text(ident, 256) or not _text(version, 256) or not _sha(digest) or not isinstance(authority, dict)
            or authority.get("approved_content_sha256") != digest):
        raise ValueError("release is not an approved publication")
    stamp = release.get("published_at")
    try:
        published = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
    except ValueError:
        published = None
    if published is None or published.utcoffset() is None or published > observed_at:
        raise ValueError("invalid release time")
    if ident in withdrawn:
        raise ValueError("withdrawn")
    live = current["proposals"].get(ident)
    if not isinstance(live, dict) or live.get("version") != version or live.get("content_sha256") != digest:
        raise ValueError("release is not current")
    if authority.get("manifest_sha256") != hashlib.sha256(proposal_raw).hexdigest():
        raise ValueError("proposal manifest differs from the release authority")
    site_digest = proposal.get("site_change_sha256")
    if (proposal.get("synthetic_rehearsal") is not None or not _sha(site_digest)
            or site_digest not in written):
        raise ValueError("release is not for a written packet")
    return published


def records(raw, observed_at, current, release, proposal):
    """Return one stage-17 row for journal + staging copies, or raise ValueError (never echoing their content).

    ``current``, ``release`` and ``proposal`` are the copied bytes of the staging ``current.json``, the current
    release ``manifest.json`` and the private ``proposals/private/<id>.manifest.json``. Structural only: signatures
    are not re-verified against any trust anchor here and the site-change and staged content files are not opened.
    A row records that the copies say a written packet's exact approved bytes are the current staging release.
    """
    if not isinstance(raw, bytes) or not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
        raise ValueError("invalid input")
    events = _events(raw)
    if max(e["ts"] for e in events) > observed_at.timestamp():
        raise ValueError("future journal event")
    written = _written(events)
    if not written:
        raise ValueError("no written packet")
    published = _staged(written, current, release, proposal, observed_at)
    recorded = max(_utc(events[-1]["at"]), published.astimezone(timezone.utc).replace(microsecond=0))
    row = {
        "schema": "records-golive-evidence-v1", "stage": "17", "kind": "live", "result": "pass",
        "recorded_at": recorded.strftime("%Y-%m-%dT%H:%M:%SZ"), "engine": None, "actor": "operator", "codes": [],
        "source": {"schema": public_packets.SCHEMA, "sha256": hashlib.sha256(raw).hexdigest(), "name": _NAME},
    }
    golive_evidence.validate(row)
    return row


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse would echo the offending argument, possibly a path
        print(CODE, file=sys.stderr)
        raise SystemExit(2)


def _read_copy(path, limit):
    directory = os.path.dirname(os.path.abspath(path))
    if os.path.lexists(os.path.join(directory, run_stages.SANDBOX_MARKER)):
        raise ValueError("rehearsal sandbox")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("copy must be a regular file")
        return source.read(limit + 1)


def main(argv=None):
    parser = _Parser(prog="golive_adapt_packets", description=__doc__, allow_abbrev=False)
    parser.add_argument("journal", help="copied public-packets.jsonl")
    parser.add_argument("--staging-current", required=True, help="copied staging current.json")
    parser.add_argument("--release-manifest", required=True, help="copied releases/<version>/manifest.json")
    parser.add_argument("--proposal-manifest", required=True, help="copied proposals/private/<id>.manifest.json")
    parser.add_argument("--observed-at", required=True, help="UTC time, YYYY-MM-DDTHH:MM:SSZ, not in the future")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        observed = _utc(args.observed_at)
        if observed > datetime.now(timezone.utc):
            raise ValueError("future observation time")
        raw = _read_copy(args.journal, public_packets.MAX_JOURNAL)
        staging = [_read_copy(path, _MAX_STAGING)
                   for path in (args.staging_current, args.release_manifest, args.proposal_manifest)]
        row = records(raw, observed, *staging)
    except (OSError, ValueError, RecursionError):
        print(CODE, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([row]))
    else:
        print(row["stage"], row["kind"], row["result"], row["recorded_at"], row["source"]["schema"], sep="\t")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
