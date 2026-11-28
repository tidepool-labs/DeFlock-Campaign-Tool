"""Offline review receipts for finding drafts (self-asserted reviewer names unless SSH-signed).

A receipt is bound to the hash of the draft without its publication fields, so moving a draft
through states keeps it bound while any edit to the reviewed fields makes it stale. Signed receipts
verify against the organizer-held private/reviewers.allowed_signers (never approval.py or /etc/deflock)."""
import contextlib
import errno
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

from . import content, finding_updates, publication_gate
from .content import FINDING_KEYS
from .evidence import PREFIX, _ledger_hashes, _object_present
from .review import (CLASSIFICATIONS, EDIT_MARKER, ROLES, _who, content_hash, counted_before_retirement,
                     declared_interest_agencies, review_blockers, role_active_on)
from .sources_cmd import PREFIX as HEX_PREFIX, _known_agencies, _library

PUBLICATION_FIELDS = ("state", "published_at", "updated_at", "corrections", "updates")  # DF0022-06: updates stay outside the reviewed hash
DECISIONS = ("approve", "reject", "changes_requested")
MAX_DRAFT_BYTES = 1024 * 1024
MAX_RECEIPTS_BYTES = 4 * 1024 * 1024
REPLY_ASKS = Path("private") / "reply-asks.json"  # DF1125-04: the private record of the day each agency was asked
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
MAX_ROSTER_BYTES, MAX_REVIEWERS = 256 * 1024, 200
ROSTER_KEYS, REVIEWER_KEYS = frozenset(("schema_version", "reviewers")), frozenset(("name", "roles", "added_on"))
MAX_INTERESTS, MAX_INTEREST_NOTE = 20, 200  # DF0022-05: private declared agency interests of a rostered reviewer
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
SIGN_NAMESPACE, MAX_KEY_BYTES, MAX_SIGNATURE_BYTES = "deflock-finding-review", 1024, 8192
_KEY, _PRINCIPAL = re.compile(r"(ssh-ed25519|ecdsa-sha2-nistp256) [A-Za-z0-9+/]+={0,3}"), re.compile(r"[A-Za-z0-9._-]+")
# Receipt binding (DF-APPROVAL-BIND): each campaign holds a random id in private/campaign-id.json; every new
# receipt and signing payload carries it, and only receipts carrying this campaign's id approve here.
CAMPAIGN_ID_KEYS, _CAMPAIGN_ID, MAX_CAMPAIGN_ID_BYTES = (frozenset(("schema_version", "campaign_id", "created_at")),
                                                         re.compile(r"cmp_[0-9a-f]{32}"), 4096)


def reviewed_view(draft):
    return {k: v for k, v in draft.items() if k not in PUBLICATION_FIELDS}


def reviewed_hash(draft):
    return content_hash(reviewed_view(draft))


def _no_constant(name):
    raise ValueError(name)


class _PathError(ValueError):
    """A refusal whose text is only a path and a fixed reason, never file content: `finding status` shows these
    verbatim and withholds every other ValueError text (an unknown key, for one, quotes the file)."""


def _read_json(path, limit, what, raw=False):
    """Parse one regular, non-symlink file (``raw``: return its UTF-8 text); errors name the path, never its content."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if os.path.islink(path):
            raise _PathError(f"{path}: {what} is a symlink; refusing to follow it") from None
        raise _PathError(f"{path}: cannot open {what} ({exc.strerror})") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):  # checked before fdopen, which refuses a directory itself
        os.close(fd)
        raise _PathError(f"{path}: {what} is not a regular file")
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise _PathError(f"{path}: {what} is larger than {limit} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _PathError(f"{path}: {what} is not UTF-8") from None
    if raw:
        return text
    try:
        return json.loads(text, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise _PathError(f"{path}: {what} is not valid JSON") from None


def load_draft(path):
    draft = _read_json(path, MAX_DRAFT_BYTES, "draft")
    if not isinstance(draft, dict):
        raise _PathError(f"{path}: draft must be a JSON object")
    unknown = sorted(set(draft) - FINDING_KEYS)
    if unknown:
        raise ValueError(f"{path}: unknown key {unknown[0]!r}")
    if not isinstance(draft.get("id"), str) or not _ID.fullmatch(draft["id"]):
        raise _PathError(f"{path}: key 'id' must match [A-Za-z0-9_-]{{1,64}}")
    return draft


def _receipts_path(root, draft):
    for folder in (root / "private", root / "private" / "reviews"):
        if os.path.lexists(folder) and (os.path.islink(folder) or not os.path.isdir(folder)):
            raise _PathError(f"{folder}: must be a real directory, not a symlink or a file")
    return root / "private" / "reviews" / (draft["id"] + ".json")


def _load_receipts(path):
    if not os.path.lexists(path):
        return []
    receipts = _read_json(path, MAX_RECEIPTS_BYTES, "receipt file")
    if not isinstance(receipts, list):
        raise _PathError(f"{path}: receipt file must be a JSON list")
    return receipts


@contextlib.contextmanager
def _locked(folder, name=".lock"):
    """Hold an exclusive lock on a stable lock file (private/reviews/.lock for receipts,
    private/.publish.lock for publication; never replaced, so every writer locks the same inode)
    for the whole read/check/append/replace transaction."""
    path = folder / name
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        if os.path.islink(path):
            raise ValueError(f"{path}: lock file is a symlink; refusing to follow it") from None
        raise ValueError(f"{path}: cannot open lock file ({exc.strerror})") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path}: lock file is not a regular file")
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:  # Windows: msvcrt.LK_LOCK gives up after about 10 s of contention, so keep retrying
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    break
                except OSError as exc:
                    if exc.errno != errno.EDEADLOCK:
                        raise
        yield
    finally:
        os.close(fd)  # closing the descriptor releases either lock kind


def _text(name, value, limit):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"--{name} must not be empty")
    if len(value) > limit:
        raise ValueError(f"--{name} is longer than {limit} characters")
    if any(unicodedata.category(ch) == "Cc" for ch in value):
        raise ValueError(f"--{name} contains control characters")
    try:  # e.g. undecodable command-line bytes: the private log could never store it
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"--{name} is not valid UTF-8 text; nothing was written") from None
    return value.strip()


def receipt_payload(id_, content_sha256, role, decision, reviewer, rationale, campaign_id=None):
    """The exact bytes a reviewer signs: canonical JSON, no timestamp (signable before reviewed_at exists).
    ``campaign_id`` is always given for new receipts; None rebuilds the pre-binding payload of a receipt that
    `finding bind-receipts` stamped, whose signature (if any) was made before binding existed."""
    bound = {} if campaign_id is None else {"campaign_id": campaign_id}
    return json.dumps({"id": id_, "content_sha256": content_sha256, "role": role, "decision": decision,
                       "reviewer": reviewer, "rationale": rationale, "namespace": SIGN_NAMESPACE, **bound},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def campaign_id(root):
    """This campaign's receipt-binding id (read-only), or None before private/campaign-id.json exists."""
    _real_dir(root / "private")
    path = root / "private" / "campaign-id.json"
    if not os.path.lexists(path):
        return None
    document = _read_json(path, MAX_CAMPAIGN_ID_BYTES, "campaign id file")
    if (not isinstance(document, dict) or set(document) != CAMPAIGN_ID_KEYS or type(document["schema_version"]) is not int
            or document["schema_version"] != 1 or not isinstance(document["campaign_id"], str)
            or not _CAMPAIGN_ID.fullmatch(document["campaign_id"]) or not isinstance(document["created_at"], str)):
        raise _PathError(f"{path}: campaign id file must hold schema_version 1, campaign_id cmp_<32 hex> and created_at")
    return document["campaign_id"]


def _ensure_campaign_id(root, now=None):
    """Create private/campaign-id.json once (0600, O_EXCL, never replaced) and return the id."""
    existing = campaign_id(root)
    if existing:
        return existing
    private = root / "private"
    if not os.path.lexists(private):
        private.mkdir(mode=0o700)
        os.chmod(private, 0o700)
    when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    document = {"schema_version": 1, "campaign_id": "cmp_" + secrets.token_hex(16), "created_at": when}
    fd, temporary = tempfile.mkstemp(dir=private, prefix=".campaign-id-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(json.dumps(document, indent=2) + "\n")
            out.flush()
            os.fsync(out.fileno())
        os.chmod(temporary, 0o600)
        try:  # link, not replace: an id, once written, is never overwritten
            os.link(temporary, private / "campaign-id.json")
        except FileExistsError:  # a concurrent writer won: use its id
            return campaign_id(root)
    finally:
        os.unlink(temporary)
    return document["campaign_id"]


def _bound_blockers(root, draft, receipts):
    """review_blockers with this campaign's binding: approvals from no or another campaign never count."""
    return review_blockers(reviewed_view(draft), receipts, campaign_id(root) or "", _load_roster(root))


def _checked(root, draft, role, decision, reviewer, rationale, day):
    if role not in ROLES:
        raise ValueError(f"--role must be one of {sorted(ROLES)}")
    if decision not in DECISIONS:
        raise ValueError(f"--decision must be one of {list(DECISIONS)}")
    reviewer = _text("reviewer", reviewer, 120)
    rationale = _text("rationale", rationale, 2000)
    if _who(reviewer) == _who(draft.get("author")):
        raise ValueError("the author cannot review their own finding")
    entry = _roster_entry(root, role, reviewer, day)
    for agency in declared_interest_agencies(draft, entry):  # DF0022-05: before any id, signature or receipt write
        raise ValueError(f"{reviewer} has declared interest in agency {agency}; receipt refused")
    return reviewer, rationale, entry


def _utc_day(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()


def _roster_entry(root, role, reviewer, day):
    """The reviewer's roster entry (None with no roster); with a roster, refuse an unlisted name, a missing role or
    (DF1109B-14) a role retired on or before ``day``, the UTC day of the new assignment or review."""
    roster = _load_roster(root)
    entry = roster and _rostered(roster, reviewer)
    if roster is not None and (entry is None or role not in entry["roles"]):
        raise ValueError(f"{reviewer} is not " + ("on the reviewer roster" if entry is None
                                                  else f"assigned the {role} role"))
    if entry and not role_active_on(entry, role, day):
        raise ValueError(f"{reviewer}'s {role} role was retired on {entry['retired_on'][role]}; refused (reinstate "
                         "it with finding reviewers add, or ask an active reviewer)")
    return entry


@contextlib.contextmanager
def _roster_then(root, folder):
    """The lock order every rostered writer keeps: private roster lock (only when a roster exists), then ``folder``'s."""
    with _locked(root / "private") if os.path.lexists(_roster_path(root)) else contextlib.nullcontext():
        with _locked(folder):
            yield


def review_payload(root, draft, role, decision, reviewer, rationale, now=None):
    reviewer, rationale, _ = _checked(root, draft, role, decision, reviewer, rationale, _utc_day(now))  # read-only
    bound = campaign_id(root)
    if bound is None:  # nothing to bind a signature to; review-payload never writes
        raise ValueError(f"{root / 'private' / 'campaign-id.json'}: this campaign has no receipt-binding id yet; "
                         "add the reviewer (finding reviewers add) or run `finding bind-receipts --confirm` first")
    return receipt_payload(draft["id"], reviewed_hash(draft), role, decision, reviewer, rationale, bound)


def add_receipt(root, draft, role, decision, reviewer, rationale, now=None, signature=None):
    day = _utc_day(now)
    reviewer, rationale, entry = _checked(root, draft, role, decision, reviewer, rationale, day)
    digest, signed, bound = reviewed_hash(draft), {}, None
    if signature is not None:  # verified before any directory or file is written
        if not entry or "ssh_public_key" not in entry:
            raise ValueError(f"{reviewer} has no ssh_public_key on the roster (finding reviewers add --ssh-key)")
        bound = campaign_id(root)  # a signature can only be over an existing id (review-payload refuses without one)
        signed = {"signature": _read_json(signature, MAX_SIGNATURE_BYTES, "signature", raw=True),
                  "signed_by": principal(entry["name"])}
        if bound is None or not _verifies(root, signed["signed_by"], signed["signature"],
                                          receipt_payload(draft["id"], digest, role, decision, reviewer, rationale,
                                                          bound)):
            raise ValueError(f"{signature}: bad signature for {signed['signed_by']} over this receipt in this "
                             "campaign; nothing written")
    path = _receipts_path(root, draft)  # refuses a symlinked private/ or private/reviews before any write
    if signature is None:
        bound = _ensure_campaign_id(root, now)
    for folder in (root / "private", path.parent):
        folder.mkdir(mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
    with _roster_then(root, path.parent):
        _roster_entry(root, role, reviewer, day)  # the roster as it stands at the write (a retirement may have won)
        receipts = _load_receipts(path)
        if any(isinstance(r, dict) and r.get("content_sha256") == digest and r.get("role") == role
               and r.get("decision") == decision and _who(r.get("reviewer")) == _who(reviewer)
               and r.get("campaign_id") == bound for r in receipts):
            raise ValueError(f"{path}: this receipt is already recorded for the current content")
        when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        receipt = {"content_sha256": digest, "role": role, "decision": decision, "reviewer": reviewer,
                   "rationale": rationale, "reviewed_at": when, "campaign_id": bound, **signed}
        _write_private(path, receipts + [receipt], ".review-")
    return dict(receipt, id=draft["id"], written=str(path))


def principal(name):
    """SSH principal for a roster name: whitespace runs become '_'; only [A-Za-z0-9._-] allowed."""
    value = "_".join(name.split())
    if not _PRINCIPAL.fullmatch(value):
        raise ValueError(f"reviewer name {name!r} cannot be an SSH principal (use letters, digits, '.', '_', '-')")
    return value


def _verifies(root, who, signature, payload):
    """ssh-keygen -Y verify against the campaign allowed-signers file (never the /etc/deflock approval file)."""
    keygen, path = shutil.which("ssh-keygen"), _signers_path(root)
    if keygen is None:
        raise ValueError("ssh-keygen not found; signed receipts need OpenSSH 8.2+")
    if not isinstance(signature, str) or "-----BEGIN SSH SIGNATURE-----" not in signature:
        return False
    with tempfile.TemporaryDirectory(prefix="deflock-review-") as tmp:
        sig = os.path.join(tmp, "receipt.sig")
        with open(sig, "w", encoding="utf-8") as out:
            out.write(signature)
        try:
            return subprocess.run([keygen, "-Y", "verify", "-f", str(path), "-I", who, "-n", SIGN_NAMESPACE, "-s", sig],
                                  input=payload, capture_output=True, timeout=30, check=False).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False


def receipt_trust(root, draft, receipts):
    """This campaign's current-hash receipts: signed only when the signature re-verifies now; others self-asserted.
    A receipt stamped by bind-receipts is verified against its pre-binding payload (the bytes it was signed over)."""
    digest, roster, _ = reviewed_hash(draft), _load_roster(root), _signers_path(root)  # a symlink refuses
    bound = campaign_id(root) or ""
    trust = {"signed": 0, "self_asserted": 0, "bad_signatures": []}
    for r in (r for r in receipts if isinstance(r, dict) and r.get("content_sha256") == digest
              and bound and r.get("campaign_id") == bound):
        good, entry = False, roster and _rostered(roster, r.get("reviewer"))
        with contextlib.suppress(ValueError):  # no usable principal or no ssh-keygen: cannot verify
            good = ("signed_by" in r and bool(entry) and r["signed_by"] == principal(entry["name"])
                    and _verifies(root, r["signed_by"], r.get("signature"), receipt_payload(
                        draft["id"], digest, r.get("role"), r.get("decision"), r.get("reviewer"), r.get("rationale"),
                        None if "campaign_bound" in r else bound)))
        if not good and ("signature" in r or "signed_by" in r):
            trust["bad_signatures"].append({k: r.get(k) for k in ("reviewer", "role", "decision", "reviewed_at")})
        trust["signed" if good else "self_asserted"] += 1
    return trust


def trust_line(trust):
    bad = len(trust["bad_signatures"])
    return (f"Review receipts: {trust['signed']} signed, {trust['self_asserted']} self-asserted"
            + (f", {bad} with a signature that does not verify." if bad else "."))


def _signers_path(root):
    path = root / "private" / "reviewers.allowed_signers"
    if os.path.islink(path) or (os.path.lexists(path) and not os.path.isfile(path)):
        raise ValueError(f"{path}: allowed-signers file must be a regular file, not a symlink")
    return path


def _write_private(path, document, prefix, text=None):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=prefix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(json.dumps(document, indent=2, ensure_ascii=False) + "\n" if text is None else text)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def review_status(root, draft):
    """Read-only: current-content receipts, stale ones, binding counts and the review_blockers list."""
    digest = reviewed_hash(draft)
    roster = _load_roster(root)
    receipts = _load_receipts(_receipts_path(root, draft))
    bound = campaign_id(root)
    current = sum(isinstance(r, dict) and r.get("content_sha256") == digest for r in receipts)
    unbound = sum(isinstance(r, dict) and "campaign_id" not in r for r in receipts)
    foreign = sum(isinstance(r, dict) and "campaign_id" in r and r["campaign_id"] != bound for r in receipts)
    return {"id": draft["id"], "content_sha256": digest, "receipts_for_this_content": current,
            "stale_receipts": len(receipts) - current, "campaign_id": bound, "unbound_receipts": unbound,
            "foreign_campaign_receipts": foreign, **receipt_trust(root, draft, receipts),
            "review_blockers": _bound_blockers(root, draft, receipts),
            **({} if roster is None else {"unrostered_receipts": _unrostered(roster, receipts)}),
            **({"declared_interest": interest} if (interest := _declared_interest(roster, draft, receipts)) else {})}


def _declared_interest(roster, draft, receipts):
    """Every stored receipt (current, stale or foreign) whose rostered reviewer now declares an interest in an agency
    the finding is about; reviewer, role, decision, time and agency ids only, never the note or the rationale."""
    rows = []
    for r in receipts if roster is not None else ():
        agencies = isinstance(r, dict) and declared_interest_agencies(draft, _rostered(roster, r.get("reviewer")))
        if agencies:
            rows.append({**{k: r.get(k) for k in ("reviewer", "role", "decision", "reviewed_at")},
                         "agency_ids": agencies})
    return rows


def _assignments_path(root, draft):
    for folder in (root / "private", root / "private" / "review-assignments"):
        if os.path.lexists(folder) and (os.path.islink(folder) or not os.path.isdir(folder)):
            raise _PathError(f"{folder}: must be a real directory, not a symlink or a file")
    return root / "private" / "review-assignments" / (draft["id"] + ".json")


def _day(value, where):
    try:
        return date.fromisoformat(value if isinstance(value, str) and _DAY.fullmatch(value) else "")
    except ValueError:
        raise ValueError(f"{where} must be a real YYYY-MM-DD date") from None


def load_assignments(root, draft):
    """Read-only ``{role: {reviewer, on, recorded_at}}`` from private/review-assignments/<id>.json ({} if absent)."""
    path = _assignments_path(root, draft)
    if not os.path.lexists(path):
        return {}
    document = _read_json(path, MAX_RECEIPTS_BYTES, "review assignment file")
    if (not isinstance(document, dict) or set(document) != {"schema_version", "assignments"}
            or type(document["schema_version"]) is not int or document["schema_version"] != 1
            or not isinstance(document["assignments"], dict)):
        raise _PathError(f"{path}: review assignment file must hold schema_version 1 and assignments")
    for role, entry in document["assignments"].items():
        if (role not in ROLES or not isinstance(entry, dict) or set(entry) != {"reviewer", "on", "recorded_at"}
                or not isinstance(entry["reviewer"], str) or not isinstance(entry["recorded_at"], str)):
            raise _PathError(f"{path}: each assignment must be a known role with reviewer, on and recorded_at")
        _day(entry["on"], f"{path}: assignment 'on'")
    return document["assignments"]


def assign(root, draft, role, reviewer, on, today=None, replace=False, now=None):
    """Record who was asked to review ``role`` of ``draft`` since ``on`` (private; sends nothing, counts as no review).
    One assignment per (draft, role): the same reviewer again is a no-op, another needs ``replace``."""
    if role not in ROLES:
        raise ValueError(f"--role must be one of {sorted(ROLES)}")
    reviewer = _text("reviewer", reviewer, 120)
    if _who(reviewer) == _who(draft.get("author")):
        raise ValueError("the author cannot review their own finding")
    day = _utc_day(now)
    _roster_entry(root, role, reviewer, day)
    if _day(on, "--on") > (today or date.today()):
        raise ValueError("--on must not be after today")
    path = _assignments_path(root, draft)  # refuses a symlinked private/ or private/review-assignments before any write
    load_assignments(root, draft)  # refuse a bad existing file before any write
    for folder in (root / "private", path.parent):
        folder.mkdir(mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
    with _roster_then(root, path.parent):
        _roster_entry(root, role, reviewer, day)  # the roster as it stands at the write (a retirement may have won)
        assignments = load_assignments(root, draft)
        held = assignments.get(role)
        if held is not None and _who(held["reviewer"]) == _who(reviewer):
            return dict(held, id=draft["id"], role=role, unchanged=True, written=str(path))
        if held is not None and not replace:
            raise ValueError(f"{role} review of {draft['id']} is already assigned to {held['reviewer']} since "
                             f"{held['on']}; use --replace to assign {reviewer} instead")
        when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        entry = {"reviewer": reviewer, "on": on, "recorded_at": when}
        _write_private(path, {"schema_version": 1, "assignments": {**assignments, role: entry}}, ".assign-")
    return dict(entry, id=draft["id"], role=role, unchanged=False, written=str(path))


def assignment_states(root, draft, as_of=None):
    """Read-only ``{role: {state, reviewer?, since?}}`` for all three roles: receipt_recorded when a current-content
    receipt for that role exists (any reviewer) bound to this campaign's id, else assigned (since the assignment
    date), else unassigned. A receipt bound to another campaign, unbound, or read before this campaign has an id
    completes nothing (no id is created here). An assignment is not a review: this feeds no blocker, receipt count
    or publication check. DF1109B-14: a receipt for a role its reviewer has retired completes it only when recorded
    before that day; an open assignment whose reviewer's role is retired on ``as_of`` (default: today, UTC) is
    needs_reassignment, with retired_on (the assignment itself is kept)."""
    digest = reviewed_hash(draft)
    local = campaign_id(root)
    roster = _load_roster(root)
    day = as_of or _utc_day()
    receipts = _load_receipts(_receipts_path(root, draft))
    assigned = load_assignments(root, draft)
    done = {r["role"] for r in receipts if local and isinstance(r, dict) and r.get("content_sha256") == digest
            and r.get("campaign_id") == local and isinstance(r.get("role"), str) and r["role"] in ROLES
            and (roster is None or counted_before_retirement(_rostered(roster, r.get("reviewer")), r["role"],
                                                             r.get("reviewed_at")))}

    def state(role):
        if role in done:
            return {"state": "receipt_recorded"}
        if role not in assigned:
            return {"state": "unassigned"}
        held = {"reviewer": assigned[role]["reviewer"], "since": assigned[role]["on"]}
        entry = roster and _rostered(roster, held["reviewer"])
        if entry and role in entry["roles"] and not role_active_on(entry, role, day):
            return {"state": "needs_reassignment", **held, "retired_on": entry["retired_on"][role]}
        return {"state": "assigned", **held}
    return {role: state(role) for role in sorted(ROLES)}


def bind_receipts(root, confirm=False, now=None):
    """Legacy policy for receipts written before campaign binding (no campaign_id): they approve nothing until the
    organizer binds them here, and every status names them (unbound_legacy_receipt) meanwhile. The dry run (default)
    reads only and lists, per finding, how many receipts are unbound or bound to another campaign. ``confirm``
    stamps every unbound receipt in this campaign's private/reviews/*.json with this campaign's id and a
    campaign_bound marker (all other fields kept), never touches a receipt bound to another campaign, and appends
    one private/reviews/binding-log.jsonl line per file with the sha256 of each receipt as it was before stamping.
    Binding attests that these receipts were granted in this campaign: check the dry run before confirming."""
    folder = root / "private" / "reviews"
    _real_dir(root / "private")
    present = _real_dir(folder)
    bound = _ensure_campaign_id(root, now) if confirm else campaign_id(root)
    when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows, total = [], 0

    def survey():
        for path in sorted(folder.glob("*.json")) if present else []:
            receipts = _load_receipts(path)
            unbound = [r for r in receipts if isinstance(r, dict) and "campaign_id" not in r]
            foreign = sum(isinstance(r, dict) and "campaign_id" in r and r["campaign_id"] != bound for r in receipts)
            if unbound or foreign:
                rows.append({"id": path.stem, "unbound": len(unbound), "foreign": foreign})
            yield path, receipts, unbound

    if not confirm:
        for _ in survey():
            pass
        return {"confirmed": False, "campaign_id": bound, "findings": rows,
                "unbound": sum(row["unbound"] for row in rows)}
    if present:
        with _locked(folder):
            log = folder / "binding-log.jsonl"
            try:  # opened before any receipt is rewritten, so a bad log refuses with nothing changed
                log_fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except OSError as exc:
                raise ValueError(f"{log}: cannot open binding log ({exc.strerror})") from None
            try:
                if not stat.S_ISREG(os.fstat(log_fd).st_mode):
                    raise ValueError(f"{log}: binding log is not a regular file")
                for path, receipts, unbound in list(survey()):
                    if not unbound:
                        continue
                    before = [content_hash(r) for r in unbound]
                    for receipt in unbound:
                        receipt.update(campaign_id=bound, campaign_bound={"by": "bind-receipts", "at": when})
                    _write_private(path, receipts, ".review-")
                    _append(log_fd, {"at": when, "action": "bind", "campaign_id": bound, "id": path.stem,
                                     "bound": len(unbound), "receipt_sha256": before})
                    total += len(unbound)
            finally:
                os.close(log_fd)
    return {"confirmed": True, "campaign_id": bound, "bound": total, "findings": rows}


def _roster_path(root):
    folder = root / "private"
    if os.path.lexists(folder) and (os.path.islink(folder) or not os.path.isdir(folder)):
        raise ValueError(f"{folder}: must be a real directory, not a symlink or a file")
    return folder / "reviewers.json"


def _rostered(roster, name):
    who = _who(name)
    return next((e for e in roster["reviewers"] if who is not None and _who(e["name"]) == who), None)


def _unrostered(roster, receipts):
    """Distinct (reviewer, role) pairs of receipts, current or stale, not rostered for that role."""
    pairs = [{"reviewer": r.get("reviewer"), "role": r.get("role")} for r in receipts if isinstance(r, dict)]
    return [p for i, p in enumerate(pairs) if p not in pairs[:i]
            and ((e := _rostered(roster, p["reviewer"])) is None or p["role"] not in e["roles"])]


def _object(where, document, expected, optional=frozenset()):
    if not isinstance(document, dict):
        raise ValueError(f"{where}: must be a JSON object")
    for key in sorted((set(document) - optional) ^ expected):
        raise ValueError(f"{where}: {'unknown' if key in document else 'missing'} key {key!r}")


def _public_key(value, where):
    if (not isinstance(value, str) or len(value.encode("utf-8")) > MAX_KEY_BYTES
            or any(unicodedata.category(ch) == "Cc" for ch in value.rstrip("\n"))
            or not _KEY.fullmatch(" ".join(value.split()[:2]))):
        raise ValueError(f"{where} must be one ssh-ed25519 or ecdsa-sha2-nistp256 key line of <= {MAX_KEY_BYTES} bytes")
    return " ".join(value.split()[:2])  # the comment is dropped


def _load_roster(root):
    """None when private/reviewers.json does not exist; otherwise the validated roster."""
    path = _roster_path(root)
    if not os.path.lexists(path):
        return None
    return _valid_roster(path, _read_json(path, MAX_ROSTER_BYTES, "reviewer roster"))


def _valid_roster(path, roster):
    _object(path, roster, ROSTER_KEYS)
    if type(roster["schema_version"]) is not int or roster["schema_version"] != 1:
        raise ValueError(f"{path}: key 'schema_version' must be 1")
    if not isinstance(roster["reviewers"], list) or len(roster["reviewers"]) > MAX_REVIEWERS:
        raise ValueError(f"{path}: key 'reviewers' must be a list of at most {MAX_REVIEWERS} entries")
    seen, principals = set(), set()
    for index, entry in enumerate(roster["reviewers"]):
        where = f"{path}: reviewers[{index}]"
        _object(where, entry, REVIEWER_KEYS,
                frozenset(("ssh_public_key", "interest_agencies", "interest_note", "retired_on")))
        who, roles, added = _who(entry["name"]), entry["roles"], entry["added_on"]
        if who is None or who in seen:
            raise ValueError(f"{where}.name is empty or duplicates an earlier reviewer")
        seen.add(who)
        if "ssh_public_key" in entry:
            if _public_key(entry["ssh_public_key"], f"{where}.ssh_public_key") != entry["ssh_public_key"] \
                    or principal(entry["name"]) in principals:
                raise ValueError(f"{where}.ssh_public_key must be a bare key line under a unique principal")
            principals.add(principal(entry["name"]))
        if "interest_agencies" in entry:  # format, duplicates and bounds only: a retired agency keeps its conflict
            _interest_agencies(entry["interest_agencies"], f"{where}.interest_agencies", None, minimum=0)
        if "interest_note" in entry:
            _interest_note(entry["interest_note"], f"{where}.interest_note")
        if not isinstance(roles, list) or not roles or not all(isinstance(r, str) and r in ROLES for r in roles):
            raise ValueError(f"{where}.roles must be a non-empty list of {sorted(ROLES)}")
        try:
            date.fromisoformat(added if isinstance(added, str) and _DATE.fullmatch(added) else "")
        except ValueError:
            raise ValueError(f"{where}.added_on must be a YYYY-MM-DD date") from None
        retired = entry.get("retired_on", {})  # DF1109B-14: {role: YYYY-MM-DD}, each a held role, not before added_on
        if not isinstance(retired, dict) or not all(
                role in roles and isinstance(day, str) and _DAY.fullmatch(day) and day >= added
                for role, day in retired.items()):
            raise ValueError(f"{where}.retired_on must map held roles to YYYY-MM-DD dates not before added_on")
        for day in retired.values():
            _day(day, f"{where}.retired_on")
    return roster


def _interest_agencies(value, where, known, minimum=1):
    """0/1-20 distinct canonical agency ids (no coercion, no deduplication); ``known`` (a set) also requires each to exist."""
    if not isinstance(value, list) or not minimum <= len(value) <= MAX_INTERESTS:
        raise ValueError(f"{where} must be a list of {minimum} to {MAX_INTERESTS} agency ids")
    for index, item in enumerate(value):
        if not isinstance(item, str) or not content.AGENCY_ID.fullmatch(item):
            raise ValueError(f"{where}[{index}] is not a valid agency id")
        if item in value[:index]:
            raise ValueError(f"{where}[{index}] repeats an earlier agency id")
        if known is not None and item not in known:
            raise ValueError(f"{where}[{index}]: unknown agency {item!r}")
    return list(value)


def _interest_note(value, where):
    """1-200 characters, not blank, no control or format characters; kept verbatim (never normalized)."""
    if (not isinstance(value, str) or not value.strip() or len(value) > MAX_INTEREST_NOTE
            or any(unicodedata.category(ch) in ("Cc", "Cf") for ch in value)):
        raise ValueError(f"{where} must be 1 to {MAX_INTEREST_NOTE} characters, not blank, without control characters")
    return value


def _interest_change(entry, agencies, note, clear, known):
    """The prospective interest keys for a reviewer row: {} to leave them, else {key: value or None to drop}.
    Raises before anything is written; ``entry`` is the current row (None for a new reviewer)."""
    if clear and (agencies is not None or note is not None):
        raise ValueError("--clear-interests cannot be combined with --interest-agency or --interest-note")
    if clear:
        return {"interest_agencies": None, "interest_note": None}
    change = {}
    if agencies is not None:
        change["interest_agencies"] = _interest_agencies(list(agencies), "--interest-agency", known)
    if note is not None:
        change["interest_note"] = _interest_note(note, "--interest-note")
        if not (change.get("interest_agencies") or (entry or {}).get("interest_agencies")):
            raise ValueError("--interest-note needs at least one --interest-agency (or an existing declaration)")
    return change


def add_reviewer(root, name, roles, today=None, ssh_key=None, *, interest_agencies=None, interest_note=None,
                 clear_interests=False):
    """Add a reviewer or merge roles into an existing one (roles are never removed; added_on is kept).
    DF0022-05: ``interest_agencies`` replaces the reviewer's declared agencies, ``clear_interests`` drops the
    declaration and its note; neither supplied keeps what is declared. Declarations are private."""
    name = _text("name", name, 120)
    if not roles or any(role not in ROLES for role in roles):
        raise ValueError(f"--role must be one of {sorted(ROLES)}")
    key = None if ssh_key is None else _public_key(_read_json(ssh_key, MAX_KEY_BYTES, "SSH key", raw=True), ssh_key)
    path, signers = _roster_path(root), _signers_path(root)
    known = None if interest_agencies is None or clear_interests else {a["agency_id"] for a in _known_agencies(root)}
    _interest_change(_rostered(_load_roster(root) or {"reviewers": []}, name), interest_agencies, interest_note,
                     clear_interests, known)  # refuse a bad roster or declaration before any write
    path.parent.mkdir(mode=0o700, exist_ok=True)
    os.chmod(path.parent, 0o700)
    with _locked(path.parent):
        roster = _load_roster(root) or {"schema_version": 1, "reviewers": []}
        entry = _rostered(roster, name)
        if entry is None and len(roster["reviewers"]) >= MAX_REVIEWERS:
            raise ValueError(f"{path}: the roster already has {MAX_REVIEWERS} reviewers")
        if entry is None:
            entry = {"name": name, "roles": [], "added_on": str(today or date.today())}
            roster["reviewers"].append(entry)
        entry["roles"] = sorted(set(entry["roles"]) | set(roles))
        reinstated = sorted(set(roles) & set(entry.get("retired_on", {})))  # DF1109B-14: only the named roles
        if reinstated:
            remaining = {k: v for k, v in entry["retired_on"].items() if k not in reinstated}
            if remaining:
                entry["retired_on"] = remaining
            else:
                del entry["retired_on"]  # the legacy shape again
        for field, value in _interest_change(entry, interest_agencies, interest_note, clear_interests, known).items():
            if value is None:
                entry.pop(field, None)
            else:
                entry[field] = value
        if key is not None:
            who = principal(entry["name"])  # before any write
            if any(e is not entry and "ssh_public_key" in e and principal(e["name"]) == who for e in roster["reviewers"]):
                raise ValueError(f"principal {who} already has a key under another roster name")
            entry["ssh_public_key"] = key
        _write_private(path, roster, ".reviewers-")
        _write_private(signers, None, ".signers-", "".join(
            f'{principal(e["name"])} namespaces="{SIGN_NAMESPACE}" {e["ssh_public_key"]}\n'
            for e in roster["reviewers"] if "ssh_public_key" in e))
        _ensure_campaign_id(root)  # after the roster write, so a refusal writes nothing; review-payload needs it
    return dict(_without_note(entry), **({"reinstated": reinstated} if reinstated else {}), written=str(path))


def _retire(roster, name, role, on):
    """Record ``on`` as the cutoff of ``role`` (None: every held role) in ``roster`` (in place); returns the entry,
    the target roles and whether anything changed. Refuses before any change: nothing is removed."""
    entry = _rostered(roster, name)
    if entry is None:
        raise ValueError(f"{name} is not on the reviewer roster; nothing retired")
    if role is not None and role not in entry["roles"]:
        raise ValueError(f"{name} does not hold the {role} role; nothing retired")
    if on < entry["added_on"]:
        raise ValueError(f"--on must not be before {name}'s added_on {entry['added_on']}")
    targets = [role] if role is not None else sorted(entry["roles"])
    stored = dict(entry.get("retired_on", {}))
    for target in targets:  # every target checked before any is changed
        if stored.get(target, on) != on:
            raise ValueError(f"{name}'s {target} role is already retired on {stored[target]}; nothing changed "
                             "(reinstate it with finding reviewers add first to record another day)")
    changed = any(target not in stored for target in targets)
    entry["retired_on"] = {**stored, **{target: on for target in targets}}
    return entry, targets, changed


def retire_reviewer(root, name, on, role=None, now=None):
    """DF1109B-14: retire one role (or all held roles) of a rostered reviewer from ``on`` (inclusive, UTC day).
    The entry, its roles, key, declarations, assignments and every receipt stay; only new assignment and review
    in that role are refused, and approvals recorded before ``on`` still count. Private; sends nothing."""
    name = _text("name", name, 120)
    if role is not None and role not in ROLES:
        raise ValueError(f"--role must be one of {sorted(ROLES)}")
    if _day(on, "--on") > _utc_day(now):
        raise ValueError("--on must not be after today (UTC)")
    path = _roster_path(root)
    if _load_roster(root) is None:
        raise ValueError(f"{path}: there is no reviewer roster; nothing retired")
    _retire(_load_roster(root), name, role, on)  # refuse before taking the lock
    with _locked(path.parent):
        roster = _load_roster(root)
        if roster is None:
            raise ValueError(f"{path}: there is no reviewer roster; nothing retired")
        entry, targets, changed = _retire(roster, name, role, on)
        if changed:
            _valid_roster(path, roster)
            text = json.dumps(roster, indent=2, ensure_ascii=False) + "\n"
            if len(text.encode("utf-8")) > MAX_ROSTER_BYTES:
                raise ValueError(f"{path}: the roster would be larger than {MAX_ROSTER_BYTES} bytes; nothing retired")
            _write_private(path, None, ".reviewers-", text)
    return dict(_without_note(entry), retired=targets, unchanged=not changed, written=str(path))


def _without_note(entry):
    return {k: v for k, v in entry.items() if k != "interest_note"}  # the note stays in the roster file only


def list_reviewers(root):
    roster = _load_roster(root)  # read-only
    return {"roster": "absent" if roster is None else "present",
            "reviewers": [_without_note(e) for e in roster["reviewers"]] if roster else []}


def _real_dir(path):
    """True for a real directory, False when absent; a symlink or a file refuses."""
    if os.path.lexists(path) and (os.path.islink(path) or not os.path.isdir(path)):
        raise _PathError(f"{path}: must be a real directory, not a symlink or a file")
    return os.path.isdir(path)


def _taken(folder, what):
    """(ids, slugs) of every *.json in ``folder``; an unreadable file refuses rather than being skipped."""
    ids, slugs = set(), set()
    for path in sorted(folder.glob("*.json")) if _real_dir(folder) else []:
        document = _read_json(path, MAX_DRAFT_BYTES, what)
        slugs.add(path.stem)
        if isinstance(document, dict):
            ids.add(document.get("id"))
            slugs.add(document.get("slug"))
    return ids, slugs


def cited_problems(root, finding, stored=None):
    """Each cited sha256 must be in content/sources.json, the ledger and private/objects/ (12-hex prefix + code).

    ``stored``: the ledger's object hashes when the caller already holds an in-memory snapshot; the live ledger
    is then not opened (SQLite mode=ro can still create -wal/-shm beside a WAL-mode file)."""
    private = root / "private"
    objects, ledger = private / "objects", private / "ledger.sqlite"
    if private.is_symlink() or objects.is_symlink() or ledger.is_symlink():
        raise ValueError("private/, private/objects and private/ledger.sqlite must not be symlinks")
    library = root / "content" / "sources.json"
    registered = ({entry["sha256"] for entry in content.load_sources(content._read_json(library))}
                  if library.is_file() else set())
    if stored is None:
        stored = _ledger_hashes(ledger) if ledger.is_file() else set()
    problems = []
    for sha in sorted({source["sha256"] for source in finding["sources"]}):
        if sha not in registered:
            problems.append(f"{sha[:PREFIX]} unregistered")
        if sha not in stored:
            problems.append(f"{sha[:PREFIX]} not_ingested")
        elif not _object_present(objects, sha):
            problems.append(f"{sha[:PREFIX]} object_missing")
    return problems


EDIT, DRAFT_ATTEMPTS = "[EDIT ME: ", 5


def _draft_slug(title):
    """Lowercase [a-z0-9-] slug from the title, cut to content.SLUG's 64 characters (within the 80 bound)."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:64].strip("-")
    if not content.SLUG.fullmatch(slug):
        raise ValueError("--title must start its slug with a letter (a-z) so the finding can be published")
    if slug in content.STARTER_SLUGS:
        raise ValueError(f"--title gives the slug {slug!r}, which is reserved for a site page")
    return slug


def _resolve_sources(root, prefixes):
    """Each prefix names exactly one library record (read with sources_cmd's reader: symlink refused, capped)."""
    library, resolved = _library(root)[1] if prefixes else [], []
    for prefix in prefixes:
        if not isinstance(prefix, str) or not HEX_PREFIX.fullmatch(prefix):
            raise ValueError(f"--source {prefix!r}: give 12-64 lowercase hex characters of a library sha256")
        # Count entries, not distinct hashes: two entries sharing one sha256 (say, two fragments of one
        # file) are as ambiguous as two files, so neither title is silently chosen.
        matches = [entry for entry in library if entry["sha256"].startswith(prefix)]
        if len(matches) != 1:
            raise ValueError(f"--source {prefix}: " + ("matches no content/sources.json entry" if not matches
                                                       else f"is ambiguous ({len(matches)} entries match)"))
        sha, title = matches[0]["sha256"], matches[0]["title"]
        if any(source["sha256"] == sha for source in resolved):
            raise ValueError(f"--source {prefix}: names a record already cited by an earlier --source")
        resolved.append({"sha256": sha, "title": title, "locator": EDIT + "page or section]"})
    return resolved


def new_draft(root, agency_id, title, source_prefixes, author=None, now=None):
    """Write a new private/drafts/fnd_<12 hex>.json skeleton (0600, never overwrites); publishes nothing."""
    title = _text("title", title, 200)
    if not content.plain_text(title):
        raise ValueError("--title must be plain text without angle brackets")
    slug = _draft_slug(title)
    if agency_id not in {agency["agency_id"] for agency in _known_agencies(root)}:
        raise ValueError(f"--agency {agency_id!r} is not one of the campaign's agencies")
    sources = _resolve_sources(root, list(source_prefixes or []))
    author = EDIT + "who wrote this finding]" if author is None else _text("author", author, 120)
    return _write_draft(root, _skeleton(title, slug, agency_id, author, sources))


GAP_KINDS = ("denied", "closed")  # the answers that can leave an information gap


def _plain_basis(text):
    """The agency's stated basis as one plain-text line: angle brackets become single guillemets (the finding
    loader refuses < and >), and any run of whitespace or control characters becomes one space."""
    text = text.replace("<", "\u2039").replace(">", "\u203a")
    return " ".join("".join(" " if unicodedata.category(ch).startswith("C") or ch.isspace() else ch
                            for ch in text).split())


def new_gap_draft(root, agency_id, request="main", title=None, author=None, now=None):
    """Write an information_gap draft from a denied or closed request that produced no records (facts only).

    Returns {"id", "written", "blockers"}: ``blockers`` lists the 12-hex prefixes of the request's
    correspondence records that are not in content/sources.json (the draft is written without them).
    """
    from . import kit_track  # local import: kit_track imports kit and law, which findings does not need
    root = Path(root)
    request = kit_track._request(request)
    entry = kit_track.read_sent(root).get(kit_track._key(agency_id, request)) if "#" not in agency_id else None
    if entry is None and request != "main":
        raise ValueError(f"no sent request {agency_id}/{request}; run kit-sent --request {request} first")
    if entry is None:
        raise ValueError(f"no hand-sent request recorded for {agency_id}; run kit-sent first")
    label = kit_track._label(agency_id, request)
    steps = entry["steps"]
    if not all(isinstance(s, dict) and s.get("kind") in kit_track.KINDS and kit_track._day(s.get("on"))
               and kit_track._step_records(s) == s.get("records", []) and kit_track._steps_corr_ok(s)
               for s in steps):
        raise ValueError(f"kit/sent.json unreadable: malformed steps for {label!r}")
    if any(kit_track._step_records(s) for s in steps):
        raise ValueError(f"request {label} produced records; a gap draft needs none (write a regular finding)")
    if not steps or steps[-1]["kind"] not in GAP_KINDS:
        raise ValueError(f"request {label} is still open")
    names = {agency["agency_id"]: agency["name"] for agency in _known_agencies(root)}
    if agency_id not in names:
        raise ValueError(f"--gap {agency_id!r} is not one of the campaign's agencies")
    title = EDIT + f"title] (records request to {names[agency_id]})" if title is None else _text("title", title, 200)
    if not content.plain_text(title):
        raise ValueError("--title must be plain text without angle brackets")
    slug = _draft_slug(title)
    last = steps[-1]
    facts = [f"Request sent {entry['sent_on']} by {entry['channel']}. Agency answer: {last['kind']} on {last['on']}."]
    facts += [f"Stated basis (as written by the agency): {_plain_basis(item['basis'])}"
              for item in kit_track._bases(steps) if isinstance(item["basis"], str) and item["basis"].strip()]
    letters = list(dict.fromkeys([*entry.get("correspondence", []),
                                  *(h for s in steps for h in s.get("correspondence", []))]))
    library = {record["sha256"] for record in _library(root)[1]} if letters else set()
    present = [h for h in letters if h in library]
    missing = [h for h in letters if h not in library]
    try:
        sources = _resolve_sources(root, present)
    except ValueError as exc:
        raise ValueError(str(exc).replace("--source ", "correspondence ")) from None
    draft = _skeleton(title, slug, agency_id, EDIT + "who wrote this finding]" if author is None
                      else _text("author", author, 120), sources)
    draft["classification"], draft["event_date"] = "information_gap", last["on"]
    draft["body_md"] = "\n".join(facts) + "\n\n" + draft["body_md"]
    if missing:
        draft["limitations"].append(EDIT + "add these sources before review: "
                                    + ", ".join(h[:PREFIX] for h in missing) + "]")
    written = _write_draft(root, draft)
    return {**written, "blockers": [h[:PREFIX] for h in missing]}


def _skeleton(title, slug, agency_id, author, sources):
    """The draft every `finding new` form starts from: only the title, slug, agency, author and sources are filled."""
    return {"title": title, "slug": slug, "agency_id": agency_id, "state": "draft", "published_at": None,
            "corrections": [], "author": author,
            "classification": EDIT + "one of " + ", ".join(sorted(CLASSIFICATIONS)) + "]",
            "confidence": EDIT + "one of " + ", ".join(content.CONFIDENCE) + "]",
            "event_date": EDIT + "YYYY-MM-DD of the event the records show]",
            "summary": EDIT + "one or two plain sentences stating what the records show]",
            "body_md": EDIT + "the finding in full, citing each source by its locator]",
            "limitations": [EDIT + "what these records cannot show]"],
            "counterevidence": [EDIT + "records or statements that point the other way, or 'None found.']"],
            "sources": sources}


def _write_draft(root, draft):
    """Write ``draft`` as a new private/drafts/fnd_<12 hex>.json (0600, O_EXCL, never overwrites)."""
    folders = (root / "private", root / "private" / "drafts")
    for folder in folders:
        _real_dir(folder)  # a symlink or a file refuses before anything is written
    for folder in folders:
        if not os.path.lexists(folder):
            folder.mkdir(mode=0o700)
            os.chmod(folder, 0o700)
    for _ in range(DRAFT_ATTEMPTS):
        draft["id"] = "fnd_" + secrets.token_hex(6)
        path = folders[1] / (draft["id"] + ".json")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o600)  # whatever the umask
            out.write(json.dumps(dict(sorted(draft.items())), indent=2, ensure_ascii=False) + "\n")
            out.flush()
            os.fsync(out.fileno())
        return {"id": draft["id"], "written": str(path)}
    raise ValueError(f"{folders[1]}: {DRAFT_ATTEMPTS} generated ids already exist; nothing written")


def _known_for(root, document):
    """DF1952-07: ids of the campaign's agencies when ``document`` uses also_agency_ids, else None (no lookup)."""
    if isinstance(document, dict) and "also_agency_ids" in document:
        return {agency["agency_id"] for agency in _known_agencies(root)}
    return None


def _reply_wait(document, moment):
    """DF1125-04: the reply_by day that a still-pending agency_response makes this publish wait for, else None.
    The publish day is the earlier of the local and the UTC calendar day, so a publish never counts as early as the
    deadline day before both calendars have reached it."""
    response = document.get("agency_response")
    if not isinstance(response, dict) or response.get("status") != "pending":
        return None
    reply_by = content.reply_day(response.get("reply_by"))
    if reply_by is None:  # the loader refuses this first; never read as "no deadline"
        raise ValueError("agency_response.reply_by: must be a real YYYY-MM-DD date; nothing was written")
    day = min(moment.astimezone(timezone.utc).date(), moment.astimezone().date())
    return reply_by if day < reply_by else None


def publish(root, draft_path, approved_by, now=None, before_reply_deadline=None):
    """Write content/findings/<slug>.json as published and log it privately; never builds or deploys.
    A pending agency reply request holds the publish until its reply_by day unless ``before_reply_deadline`` gives
    the reason (1-200 characters), which is logged with the publish."""
    draft = load_draft(draft_path)
    moment = now or datetime.now(timezone.utc)
    if "updates" in draft and draft["updates"] != []:  # DF0022-06: history is outside the reviewed hash, so it cannot ride a first publish
        raise ValueError("updates require an already published finding")
    receipts = _load_receipts(_receipts_path(root, draft))
    blockers = _bound_blockers(root, draft, receipts)
    if blockers:
        raise ValueError(f"review blockers: {blockers}")
    trust = receipt_trust(root, draft, receipts)
    approved_by = _text("approved-by", approved_by, 120)
    if _who(approved_by) == _who(draft.get("author")):
        raise ValueError("the author cannot approve publication of their own finding")
    when = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    document = dict(reviewed_view(draft), state="published", published_at=when, corrections=[])
    finding = content.load_finding(document, str(draft_path), known_agency_ids=_known_for(root, document))
    waits_for, early, asked = _reply_wait(document, moment), None, None
    if before_reply_deadline is not None:
        reason = _text("before-reply-deadline", before_reply_deadline, 200)
        if waits_for is None:
            raise ValueError("--before-reply-deadline is only for a finding whose agency reply deadline has not "
                             "come yet and has no reply recorded; nothing was written")
        early = {"reply_by": str(waits_for), "reason": reason}
    response = document.get("agency_response")
    if isinstance(response, dict) and response.get("status") == "pending":  # a broken record refuses either way
        asked = _reply_ask(root, draft["id"], response, moment.astimezone().date())
    if before_reply_deadline is None and waits_for is not None:
        record = f"the asking record says you asked on {asked}" if asked else "no asking record exists"
        raise ValueError(f"publish refused: the agency was given until {waits_for} to reply and no reply is recorded; "
                         f"{record}. Wait until {waits_for}, record the reply with finding reply, or "
                         "give --before-reply-deadline REASON; nothing was written")
    _fitting(document, f"content/findings/{finding['slug']}.json", "publish", True)  # before any folder, lock or log
    if not _real_dir(root / "content"):
        raise ValueError(f"{root / 'content'}: no content/ directory in this campaign")
    if not _real_dir(root / "private"):
        raise ValueError(f"{root / 'private'}: no private/ directory in this campaign")
    # One campaign-wide lock covers the uniqueness checks, the write and the log entry, so two
    # concurrent publishes cannot both pass the checks before either writes.
    with _locked(root / "private", ".publish.lock"):
        approval = {"artefact_id": draft["id"], "content_hash": reviewed_hash(draft), "approved_by": approved_by,
                    "approved_on": when[:10], "status": "approved"}  # the person at the CLI is the recorded approver
        publication_gate.assert_publishable(draft["id"], reviewed_hash(load_draft(draft_path)), [approval])  # re-read: an edit refuses
        return dict(_publish_locked(root, draft, finding, document, approved_by, when, early), receipt_trust=trust)


def _publish_locked(root, draft, finding, document, approved_by, when, early=None):
    folder = root / "content" / "findings"
    if not _real_dir(folder):
        folder.mkdir()
    target = folder / (finding["slug"] + ".json")
    if os.path.lexists(target):
        raise ValueError(f"content/findings/{target.name} already exists; publish a new slug or use a correction")
    if finding["id"] in _taken(folder, "published finding")[0]:
        raise ValueError(f"id {finding['id']!r} is already published under another slug")
    withdrawn_ids, withdrawn_slugs = withdrawn_names(root)
    if finding["id"] in withdrawn_ids or finding["slug"] in withdrawn_slugs:
        raise ValueError(f"id {finding['id']!r} or slug {finding['slug']!r} was withdrawn and stays taken")
    problems = cited_problems(root, finding)
    if problems:
        raise ValueError(f"cited records not registered and stored: {problems}")
    entry = {"at": when, "action": "publish", "id": finding["id"], "slug": finding["slug"],
             "content_sha256": reviewed_hash(draft), "approved_by": approved_by}
    if early is not None:  # DF1125-04: published before the agency's reply deadline, and why
        entry["before_reply_deadline"] = early
    _write_logged(root, folder, target, document, entry)
    return {"published": finding["slug"], "path": f"content/findings/{target.name}"}


STATUS_ORDER = ("draft", "in_review", "blocked", "ready", "published", "corrected", "pending correction",
                "unreadable", "withdrawn")
_EMPTY_ROW = {"id": None, "slug": None, "state": "unreadable", "receipts_current": 0, "receipts_stale": 0,
              "blockers": [], "published_at": None, "updated_at": None, "corrections": 0}


def _identified(document, path, what):
    if not isinstance(document, dict) or not isinstance(document.get("id"), str) or not _ID.fullmatch(document["id"]):
        raise _PathError(f"{path}: {what} must be a JSON object whose 'id' matches [A-Za-z0-9_-]{{1,64}}")
    return document


def _status_row(root, document, state=None):
    """Counts and blocker names only: never a reviewer name, rationale or correction note."""
    receipts = _load_receipts(_receipts_path(root, document))
    digest = reviewed_hash(document)
    current = sum(isinstance(r, dict) and r.get("content_sha256") == digest for r in receipts)
    blockers = [] if state else _bound_blockers(root, document, receipts)
    if state is None:  # docs/PUBLICATION.md "States" applied to the offline files
        structural = set(blockers) - content.RECEIPT_BLOCKERS - {"unresolved_challenge"}
        state = ("ready" if not blockers else "blocked" if "unresolved_challenge" in blockers
                 or (structural and current) else "in_review" if current else "draft")
    corrections = document.get("corrections")
    text = {k: v if isinstance(v := document.get(k), str) else None for k in ("slug", "published_at", "updated_at")}
    return dict(_EMPTY_ROW, id=document["id"], state=state, receipts_current=current,
                receipts_stale=len(receipts) - current, blockers=blockers, **text,
                corrections=len(corrections) if isinstance(corrections, list) else 0)


def status_rows(root, extra_drafts=(), *, draft_paths=False):
    """Read-only: one row per published or withdrawn finding and per draft (private/drafts/*.json, one level, plus
    ``extra_drafts``). An unreadable file or folder is an ``unreadable`` row naming its path, never a crash or a skip.
    ``draft_paths`` adds ``draft_path`` (the file actually read, whatever its name) to each draft row."""
    rows, found = [], {"published finding": [], "withdrawn finding": []}

    def attempt(path, build, what="file"):
        try:
            return build()
        except _PathError as exc:  # a path and a fixed reason only
            rows.append(dict(_EMPTY_ROW, path=str(path), error=str(exc)))
        except ValueError:  # other texts can quote the file (an unknown key, a field value): withheld
            rows.append(dict(_EMPTY_ROW, path=str(path), error=f"{path}: {what} is not valid "
                             "(reason withheld because it can quote the file; check the file itself)"))

    def files(folder):
        return attempt(folder, lambda: sorted(folder.glob("*.json")) if _real_dir(folder) else []) or []

    for what, folder in (("published finding", root / "content" / "findings"),
                         ("withdrawn finding", root / "private" / "withdrawn")):
        for path in files(folder):
            document = attempt(path, lambda: _identified(_read_json(path, MAX_DRAFT_BYTES, what), path, what), what)
            if document is not None:
                found[what].append((path, document))
    withdrawn_ids, leftovers, live_ids = {d["id"] for _, d in found["withdrawn finding"]}, {}, set()
    for path, document in found["published finding"]:
        if document["id"] in withdrawn_ids:  # withdraw could not unlink it (DF2237-04): withdrawn wins
            leftovers.setdefault(document["id"], []).append(f"content/findings/{path.name}")
            continue
        live_ids.add(document["id"])
        state = "corrected" if isinstance(document.get("corrections"), list) and document["corrections"] else "published"
        rows.extend(attempt(path, lambda: [_status_row(root, document, state)], "published finding") or [])
    for path, document in found["withdrawn finding"]:
        extra = {"leftover": leftovers.pop(document["id"])} if document["id"] in leftovers else {}
        bare = {k: v for k, v in document.items() if k != "withdrawn"}  # receipts bind to the text without it
        rows.extend(attempt(path, lambda: [dict(_status_row(root, bare, "withdrawn"), **extra)], "withdrawn finding")
                    or [])
    seen = set()
    for path in files(root / "private" / "drafts") + list(extra_drafts):
        if os.path.abspath(path) in seen:
            continue
        seen.add(os.path.abspath(path))

        def draft_row():
            row = _status_row(root, load_draft(path))
            row["state"] = ("withdrawn" if row["id"] in withdrawn_ids else
                            "pending correction" if row["id"] in live_ids else row["state"])
            return [dict(row, draft_path=str(path)) if draft_paths else row]
        rows.extend(attempt(path, draft_row, "draft") or [])
    return sorted(rows, key=lambda r: (STATUS_ORDER.index(r["state"]), r["id"] or "", r.get("path", "")))


def status_table(rows):
    def cells(row):
        notes = (row["blockers"] + [f"leftover {p}" for p in row.get("leftover", [])]
                 + ([f"unreadable {row['path']}"] if "path" in row else []))
        receipts = f"{row['receipts_current']}" + (f" (+{row['receipts_stale']} stale)" if row["receipts_stale"] else "")
        return [row["id"] or "-", row["slug"] or "-", row["state"], receipts, ",".join(notes) or "-"]
    table = [["ID", "SLUG", "STATE", "RECEIPTS", "BLOCKERS"]] + [cells(row) for row in rows]
    widths = [max(len(line[i]) for line in table) for i in range(4)]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(line, widths)) + "  " + line[4] for line in table)


def withdrawn_names(root):
    """(ids, slugs) kept taken by private/withdrawn/*.json; an unreadable or non-JSON file is named, never skipped."""
    return _taken(root / "private" / "withdrawn", "withdrawn finding")


def _open_log(root):
    """Open (and check) private/publication-log.jsonl for appending before anything is written."""
    log = root / "private" / "publication-log.jsonl"
    try:
        log_fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise ValueError(f"{log}: cannot open publication log ({exc.strerror})") from None
    if not stat.S_ISREG(os.fstat(log_fd).st_mode):
        os.close(log_fd)
        raise ValueError(f"{log}: publication log is not a regular file")
    os.chmod(log, 0o600)
    return log_fd


def _log_line(entry):
    """The exact bytes one log entry appends; a writer builds them before it writes anything else."""
    return (json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def _append(log_fd, entry):
    os.write(log_fd, entry if isinstance(entry, bytes) else _log_line(entry))
    os.fsync(log_fd)


def _fitting(document, label, operation, sort_keys):
    """RF0844-4: the exact text a finding writer writes, refused when the bounded finding readers (MAX_DRAFT_BYTES of
    UTF-8, final newline included) would refuse it. The error names the path and limit, never finding text or a note."""
    text = json.dumps(document, sort_keys=sort_keys, indent=2, ensure_ascii=False) + "\n"
    if len(text.encode("utf-8")) > MAX_DRAFT_BYTES:
        raise ValueError(f"{label}: {operation} refused: the finding would be larger than {MAX_DRAFT_BYTES} bytes, "
                         "which finding readers refuse; nothing was written")
    return text


def _write_logged(root, folder, target, document, entry):
    """Atomically (re)write ``target`` and append ``entry`` to private/publication-log.jsonl (0600)."""
    data = _fitting(document, f"content/findings/{target.name}", entry["action"], True).encode("utf-8")  # before the log
    line = _log_line(entry)  # DF1125-04: an entry that cannot be logged refuses before the finding is written
    log_fd = _open_log(root)  # a bad log refuses before the finding is written, never leaving an unlogged publish
    try:
        fd, temporary = tempfile.mkstemp(dir=folder, prefix=".publish-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            mask = os.umask(0)
            os.umask(mask)
            os.chmod(temporary, 0o666 & ~mask)
            os.replace(temporary, target)
        finally:
            if os.path.lexists(temporary):
                os.unlink(temporary)
        _append(log_fd, line)
    finally:
        os.close(log_fd)


def _check_date(date, moment, published_at, corrections):
    if not isinstance(date, str) or not _DAY.fullmatch(date):
        raise ValueError(f"--date must be YYYY-MM-DD, got {date!r}")
    try:
        day = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"--date {date!r} is not a real calendar date") from None
    if day > moment.date():
        raise ValueError(f"--date {date} is in the future (today is {moment.date()} UTC)")
    published_day = datetime.fromisoformat(published_at.replace("Z", "+00:00")).date()
    if day < published_day:
        raise ValueError(f"--date {date} is before the publication date {published_day}")
    last = corrections[-1]["date"] if corrections else None
    if last and day < datetime.strptime(last, "%Y-%m-%d").date():
        raise ValueError(f"--date {date} is before the last correction date {last}")
    return date


def correct(root, finding_id, date, note, from_draft=None, now=None, approved_by=None):
    """Append one dated correction to the published finding with ``finding_id``; with ``from_draft``
    its reviewed fields are replaced by the draft's, which must clear the same gate as publish.
    id, slug and published_at never change; each correction is logged. Never builds or deploys.
    ``approved_by`` is the named person who approves this correction; without one the publication gate refuses."""
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    note = _text("note", note, 1000)
    for folder in (root / "content", root / "private"):
        if not _real_dir(folder):
            raise ValueError(f"{folder}: no {folder.name}/ directory in this campaign")
    with _locked(root / "private", ".publish.lock"):
        return _correct_locked(root, finding_id, date, note, from_draft, moment, approved_by)


def _one_published(folder, finding_id):
    """(path, document) of the single content/findings/*.json whose id is ``finding_id``; symlinks refuse."""
    matches = []
    for path in sorted(folder.glob("*.json")) if _real_dir(folder) else []:
        document = _read_json(path, MAX_DRAFT_BYTES, "published finding")
        if isinstance(document, dict) and document.get("id") == finding_id:
            matches.append((path, document))
    if len(matches) != 1:
        raise ValueError(f"id {finding_id!r}: {len(matches)} published findings have it; need exactly one")
    return matches[0]


def _correct_locked(root, finding_id, date, note, from_draft, moment, approved_by=None):
    folder = root / "content" / "findings"
    target, existing = _one_published(folder, finding_id)
    current = content.load_finding(existing, f"content/findings/{target.name}")
    date = _check_date(date, moment, current["published_at"], current["corrections"])
    when = moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    kept = {"state": existing["state"], "published_at": existing["published_at"], "updated_at": when,
            "corrections": list(existing["corrections"]) + [{"date": date, "note": note}]}
    if "updates" in existing:  # DF0022-06: reviewed_view drops the history, so keep it on both paths
        kept["updates"] = list(existing["updates"])
    draft = existing  # the content the approver saw: the published finding, or the reviewed draft below
    if from_draft is None:
        document = dict(reviewed_view(existing), **kept)
    else:
        draft = load_draft(from_draft)
        if draft["id"] != finding_id or draft.get("slug") != current["slug"]:
            raise ValueError(f"{from_draft}: draft id and slug must be {finding_id!r} and {current['slug']!r}")
        if "updates" in draft and draft["updates"] != existing.get("updates", []):  # absent in the draft is ignored
            raise ValueError("update history cannot be replaced by finding correct")
        blockers = _bound_blockers(root, draft, _load_receipts(_receipts_path(root, draft)))
        if blockers:
            raise ValueError(f"review blockers: {blockers}")
        document = dict(reviewed_view(draft), **kept)
    finding = content.load_finding(document, f"content/findings/{target.name}",
                                   known_agency_ids=_known_for(root, document))
    if from_draft is not None:
        problems = cited_problems(root, finding)
        if problems:
            raise ValueError(f"cited records not registered and stored: {problems}")
    seal = lambda doc: publication_gate.content_digest({"date": date, "note": note, "reviewed": reviewed_hash(doc)})  # noqa: E731
    publication_gate.assert_publishable(finding_id, seal(document if from_draft is None else load_draft(from_draft)), [
        {"artefact_id": finding_id, "content_hash": seal(draft), "approved_by": approved_by,
         "approved_on": when[:10], "status": "approved"}])  # the person at the CLI approves this exact correction; a re-read draft edit refuses
    entry = {"at": when, "action": "correct", "id": finding_id, "slug": current["slug"], "date": date,
             "content_sha256": reviewed_hash(document),
             "text_changed": reviewed_hash(document) != reviewed_hash(existing)}
    _write_logged(root, folder, target, document, entry)
    return {"corrected": current["slug"], "corrections": len(kept["corrections"])}


def update(root, finding_id, on, note, now=None, approved_by=None):
    """DF0022-06: append one dated update ``{date, note}`` to the published finding with ``finding_id``: new information
    that does not change what it says. Append-only and offline; it passes the same publication gate as ``correct`` (the
    named ``approved_by`` approves this exact update) and cannot change any reviewed field, so review receipts stay bound.
    The log line omits the note. Never builds or deploys."""
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    for folder in (root / "content", root / "private"):
        if not _real_dir(folder):
            raise ValueError(f"{folder}: no {folder.name}/ directory in this campaign")
    with _locked(root / "private", ".publish.lock"):
        return _update_locked(root, finding_id, on, note, moment, approved_by)


def _update_locked(root, finding_id, on, note, moment, approved_by=None):
    folder = root / "content" / "findings"
    withdrawn_ids, _ = withdrawn_names(root)
    if finding_id in withdrawn_ids:
        raise ValueError(f"id {finding_id!r} was withdrawn; a withdrawn finding takes no update")
    target, existing = _one_published(folder, finding_id)
    label = f"content/findings/{target.name}"
    if existing.get("state") != "published":
        raise ValueError(f"id {finding_id!r}: only a published finding takes an update")
    today = moment.date()
    current = content.load_finding(existing, label, today=today)
    finding_updates.check_update_date(on, current["published_at"], today, "--on")
    finding_updates.validate_update_note(note, "--note")
    when = moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    def prospective(document):  # the file as it would be written, and the seal of this exact operation
        proposed = dict(document, updates=list(document.get("updates", [])) + [{"date": on, "note": note}], updated_at=when)
        return proposed, publication_gate.content_digest({
            "action": "update", "id": finding_id, "on": on, "note": note,
            "existing": publication_gate.content_digest(document), "proposed": publication_gate.content_digest(proposed)})

    proposed, seal = prospective(existing)
    if reviewed_hash(proposed) != reviewed_hash(existing):
        raise ValueError("update cannot change reviewed content; use finding correct")
    finding = content.load_finding(proposed, label, known_agency_ids=_known_for(root, proposed), today=today)
    if len(json.dumps(proposed, sort_keys=True, indent=2, ensure_ascii=False).encode("utf-8")) + 1 > MAX_DRAFT_BYTES:
        raise ValueError(f"{label}: the finding would be larger than {MAX_DRAFT_BYTES} bytes with this update")
    approval = {"artefact_id": finding_id, "content_hash": seal, "approved_by": approved_by,
                "approved_on": when[:10], "status": "approved"}  # the person at the CLI approves this exact update
    again = _one_published(folder, finding_id)[1]  # re-read: a file changed since the first read cannot inherit the approval
    publication_gate.assert_publishable(finding_id, prospective(again)[1], [approval])
    entry = {"at": when, "action": "update", "id": finding_id, "slug": finding["slug"], "date": on,
             "content_sha256": reviewed_hash(proposed), "updates": len(proposed["updates"])}
    _write_logged(root, folder, target, proposed, entry)
    return {"updated": finding["slug"], "updates": len(proposed["updates"])}


def withdraw(root, finding_id, reason, now=None):
    """Move the published finding with ``finding_id`` to private/withdrawn/<slug>.json (dir 0700, file 0600) with
    ``withdrawn: {at, reason}``; its id and slug stay taken. The log line omits the reason. No notice page, no build."""
    reason = _text("reason", reason, 1000)
    when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for folder in (root / "content", root / "private"):
        if not _real_dir(folder):
            raise ValueError(f"{folder}: no {folder.name}/ directory in this campaign")
    with _locked(root / "private", ".publish.lock"):
        return _withdraw_locked(root, finding_id, reason, when)


def _withdraw_locked(root, finding_id, reason, when):
    source, document = _one_published(root / "content" / "findings", finding_id)
    # The filename need not match the slug (load_content accepts both); the slug is what stays reserved.
    slug = content.load_finding(document, f"content/findings/{source.name}")["slug"]
    archived = dict(document, withdrawn={"at": when, "reason": reason})
    text = _fitting(archived, f"private/withdrawn/{slug}.json", "withdraw", False)  # before mkdir, chmod, log or unlink
    folder = root / "private" / "withdrawn"
    if not _real_dir(folder):
        folder.mkdir(mode=0o700)
    os.chmod(folder, 0o700)
    target = folder / f"{slug}.json"
    if os.path.lexists(target):
        raise ValueError(f"private/withdrawn/{target.name} already exists; nothing was moved")
    log_fd = _open_log(root)  # a bad log refuses before anything is written
    try:
        _write_private(target, archived, ".withdraw-", text=text)
        if hasattr(os, "O_DIRECTORY"):  # POSIX: make the new entry durable before the content file goes
            dir_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        try:
            os.unlink(source)
        except OSError as exc:  # never zero copies: keep both, delete nothing, name the leftover
            raise ValueError(f"private/withdrawn/{target.name} was written but the leftover content/findings/"
                             f"{source.name} could not be removed ({exc.strerror}); both copies remain and nothing "
                             f"was deleted or logged. Remove content/findings/{source.name} by hand, then run build") from None
        _append(log_fd, {"at": when, "action": "withdraw", "id": finding_id, "slug": slug})
    finally:
        os.close(log_fd)
    return {"withdrawn": slug, "path": f"private/withdrawn/{target.name}"}


# --- agency right of reply (DF1103-08) -----------------------------------------------------------------------
# Preparing a request for comment is NOT evidence that anyone was asked: the organizer attests the manual ask with
# --asked-on. agency_response stays inside reviewed_view, so every change makes earlier review receipts stale.

_FULL_HEX = re.compile(r"[0-9a-fA-F]{40,}")


def _reply_draft_path(root, draft_path):
    """The absolute DRAFT path, which must lie in this campaign's private/drafts with no symlink on the way."""
    path = Path(os.path.abspath(Path(draft_path).expanduser()))
    for base in dict.fromkeys((Path(os.path.abspath(root)), Path(os.path.realpath(root)))):
        try:
            parts = path.relative_to(base / "private" / "drafts").parts
        except ValueError:
            continue
        walk = base
        for part in ("private", "drafts", *parts):
            walk = walk / part
            if os.path.islink(walk):
                raise _PathError(f"{walk}: is a symlink; refusing to follow it")
        if parts:
            return path
    raise ValueError("DRAFT must be a file inside this campaign's private/drafts folder")


def _reply_context(root, draft_path):
    """(path, draft, agency) of a draft that may take a reply: state draft or ready, agency known to the campaign."""
    path = _reply_draft_path(root, draft_path)
    draft = load_draft(path)
    if draft.get("state") not in ("draft", "ready"):
        raise ValueError("the draft's state must be draft or ready (not published or withdrawn)")
    agency = next((a for a in _known_agencies(root) if a["agency_id"] == draft.get("agency_id")), None)
    if agency is None:
        raise ValueError("the draft's agency_id is not one of the campaign's agencies")
    return path, draft, agency


def _cited_hashes(draft):
    sources = draft.get("sources")
    return {s["sha256"] for s in sources if isinstance(s, dict) and isinstance(s.get("sha256"), str)} \
        if isinstance(sources, list) else set()


def _create_text(path, text):
    """Create ``path`` (0600, O_EXCL, no symlink followed) holding ``text``; never overwrites."""
    if os.path.islink(path):
        raise _PathError(f"{path}: is a symlink; refusing to follow it")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        raise ValueError("reply request already exists; keep the original draft") from None
    except OSError as exc:
        raise ValueError(f"{path}: cannot create the reply request ({exc.strerror})") from None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o600)  # whatever the umask
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        os.unlink(path)
        raise


def _reply_request_text(draft, agency, today, deadline):
    for name in ("title", "summary"):
        value = draft.get(name)
        if not isinstance(value, str) or not value.strip() or EDIT_MARKER.search(value) or _FULL_HEX.search(value):
            raise ValueError(f"the draft {name} must be finished text, without [EDIT ME] markers or full hashes, "
                             "before a request for comment is prepared")
    prefixes = list(dict.fromkeys(sha[:PREFIX] for sha in sorted(_cited_hashes(draft))))
    if any(not content.SHA256.fullmatch(sha) for sha in _cited_hashes(draft)):
        raise ValueError("the draft's sources must each hold a 64-character lowercase sha256")
    cited = "".join(f"- {prefix}\n" for prefix in prefixes) or "- (none cited yet)\n"
    return (f"# Request for comment: {draft['title']}\n\nDraft only. Nothing was sent.\n\n"
            f"Agency: {agency['name']}\nComment requested by: {deadline}\nPrepared on: {today}\n\n"
            f"Finding: {draft['title']}\n\nSummary: {draft['summary']}\n\n"
            f"Records cited (the first {PREFIX} characters of each record's SHA-256 fingerprint):\n{cited}\n"
            f"We may publish the finding summarized above. Before we do, we invite {agency['name']} to comment on it, "
            f"including any correction or added context, by {deadline}. A reply received will be recorded as "
            "written. This is a request for comment only.\n")


def reply_request(root, draft_path, by, today=None):
    """Write the private, never-sent kit/replies/<id>.md asking the draft's agency for comment by ``by`` and store
    ``agency_response: {status: pending, prepared_on, reply_by}`` on the draft. Sends nothing; pending is not 'asked'."""
    root, today = Path(root), today or date.today()
    deadline = content.reply_day(by)
    if deadline is None or deadline < today:
        raise ValueError("--by: invalid date or date order")
    pending = {"status": "pending", "prepared_on": str(today), "reply_by": str(deadline)}
    _reply_draft_path(root, draft_path)
    with _locked(root / "private", ".publish.lock"):
        path, draft, agency = _reply_context(root, draft_path)  # re-read under the lock
        if "agency_response" in draft:
            raise ValueError("reply request already exists; keep the original draft")
        text = _reply_request_text(draft, agency, today, deadline)
        folders = (root / "kit", root / "kit" / "replies")
        for folder in folders:
            _real_dir(folder)  # a symlink or a file refuses before anything is written
        for folder in folders:
            if not os.path.lexists(folder):
                folder.mkdir(mode=0o700)
                os.chmod(folder, 0o700)
        target = folders[1] / (draft["id"] + ".md")
        _create_text(target, text)
        try:
            _write_private(path, dict(sorted({**draft, "agency_response": pending}.items())), ".reply-")
        except (OSError, ValueError):
            raise ValueError("reply request template saved but draft update failed; remove or retain the "
                             "template manually") from None
    return {"id": draft["id"], "status": "pending", "written": str(target)}


def _reply_asks(root, today):
    """DF1125-04: every entry of private/reply-asks.json, validated ({} when the file is absent). A present file that
    is not a regular, valid record refuses as a whole, naming the file, entry and field, never their content. The
    writer's bounds hold for every entry: asked_on is not after ``today`` and not after the entry's reply_by."""
    path = Path(root) / REPLY_ASKS
    if not os.path.lexists(path):
        return {}
    asks = _read_json(path, MAX_DRAFT_BYTES, "asking record")
    if not isinstance(asks, dict) or not all(isinstance(k, str) and _ID.fullmatch(k) for k in asks):
        raise _PathError(f"{path}: asking record must be a JSON object keyed by finding id; nothing was written")
    for finding_id, entry in asks.items():
        if not isinstance(entry, dict) or set(entry) != {"asked_on", "reply_by"}:
            raise _PathError(f"{path}: entry {finding_id} must have exactly asked_on and reply_by; "
                             "nothing was written")
        for field in ("asked_on", "reply_by"):
            if not isinstance(entry[field], str) or content.reply_day(entry[field]) is None:
                raise _PathError(f"{path}: entry {finding_id} field {field} must be a real YYYY-MM-DD date; "
                                 "nothing was written")
        asked = content.reply_day(entry["asked_on"])
        if asked > today:
            raise _PathError(f"{path}: entry {finding_id} field asked_on is after today; nothing was written")
        if asked > content.reply_day(entry["reply_by"]):
            raise _PathError(f"{path}: entry {finding_id} field asked_on is after its reply_by; nothing was written")
    return asks


def _reply_ask(root, finding_id, response, today):
    """DF1125-04: the asked_on day in private/reply-asks.json for this finding, else None. The whole file is validated
    first; an entry whose reply_by is not the draft's, or whose asked_on is before the draft's prepared_on, refuses
    without repeating any date. ``response`` is the draft's pending agency_response."""
    entry = _reply_asks(root, today).get(finding_id)
    if entry is None:
        return None
    path = Path(root) / REPLY_ASKS
    if entry["reply_by"] != response.get("reply_by"):
        raise _PathError(f"{path}: entry {finding_id} field reply_by is not the draft's reply deadline; "
                         "nothing was written")
    prepared = content.reply_day(response.get("prepared_on"))
    if prepared is None or content.reply_day(entry["asked_on"]) < prepared:
        raise _PathError(f"{path}: entry {finding_id} field asked_on is before the request's prepared day; "
                         "nothing was written")
    return entry["asked_on"]


def record_asked(root, draft_path, asked_on, today=None):
    """Record privately the day the organizer really asked the agency (private/reply-asks.json, 0600). The draft is
    never rewritten, so its reviewed content and receipts stay current. Sends nothing."""
    root, today = Path(root), today or date.today()
    asked = content.reply_day(asked_on)
    if asked is None or asked > today:
        raise ValueError("--asked-on: must be a real YYYY-MM-DD date, not after today; nothing was written")
    _reply_draft_path(root, draft_path)
    if not _real_dir(root / "private"):
        raise ValueError(f"{root / 'private'}: no private/ directory in this campaign")
    with _locked(root / "private", ".publish.lock"):
        _, draft, _ = _reply_context(root, draft_path)
        response = draft.get("agency_response")
        if not isinstance(response, dict):
            raise ValueError("prepare a reply request first; nothing was written")
        if response.get("status") != "pending":
            raise ValueError("a reply is already recorded on this draft; nothing was written")
        prepared = content._agency_response(response, "agency_response", _cited_hashes(draft), today)
        if not content.reply_day(prepared["prepared_on"]) <= asked <= content.reply_day(prepared["reply_by"]):
            raise ValueError(f"--asked-on: must be from the request's prepared day ({prepared['prepared_on']}) "
                             f"through its reply deadline ({prepared['reply_by']}); nothing was written")
        before = _reply_ask(root, draft["id"], prepared, today)
        if before == str(asked):
            return {"id": draft["id"], "asked_on": before, "unchanged": True}
        if before is not None:
            raise ValueError(f"an asking record already says you asked on {before}; nothing was written")
        asks = dict(_reply_asks(root, today))  # every entry validated before the file is rewritten
        asks[draft["id"]] = {"asked_on": str(asked), "reply_by": prepared["reply_by"]}
        _write_private(root / REPLY_ASKS, dict(sorted(asks.items())), ".reply-asks-")
    return {"id": draft["id"], "asked_on": str(asked), "reply_by": prepared["reply_by"]}


def record_reply(root, draft_path, status, on, asked_on, text=None, record=None, today=None):
    """Record the agency's reply (or silence) on the prepared draft; only the draft is rewritten, atomically.
    ``asked_on`` attests that the organizer really asked; ``record``: a library prefix of the record received."""
    root, today = Path(root), today or date.today()
    if status not in content.REPLY_STATUSES:
        raise ValueError("--status must be one of: " + ", ".join(content.REPLY_STATUSES))
    when, asked = content.reply_day(on), content.reply_day(asked_on)
    if when is None or when > today:
        raise ValueError("--on: invalid date or date order")
    if asked is None or asked > when:
        raise ValueError("--asked-on: invalid date or date order")
    if record is not None and status != "received":
        raise ValueError("--record is only for --status received")
    _reply_draft_path(root, draft_path)
    with _locked(root / "private", ".publish.lock"):
        path, draft, _ = _reply_context(root, draft_path)
        if "agency_response" not in draft:
            raise ValueError("prepare a reply request first")
        prepared = content._agency_response(draft["agency_response"], "agency_response", _cited_hashes(draft), today)
        if not content.reply_day(prepared["prepared_on"]) <= asked <= content.reply_day(prepared["reply_by"]):
            raise ValueError("--asked-on: invalid date or date order")
        recorded = _reply_ask(root, draft["id"], prepared, today)
        if recorded is not None and recorded != str(asked):
            raise ValueError(f"--asked-on {asked} is not the day in the asking record ({recorded}); "
                             "nothing was written")
        if status == "no_response" and when < content.reply_day(prepared["reply_by"]):
            raise ValueError("no_response requires --on on or after the reply deadline")
        reply = {"status": status, "prepared_on": prepared["prepared_on"], "reply_by": prepared["reply_by"],
                 "asked_on": asked_on, "on": on}
        if text is not None:
            reply["text"] = text
        sources = draft.get("sources")
        if record is not None:
            try:
                [entry] = _resolve_sources(root, [record])
            except ValueError as exc:
                raise ValueError(str(exc).replace("--source ", "--record ")) from None
            problems = cited_problems(root, {"sources": [{"sha256": entry["sha256"]}]})
            if problems:
                raise ValueError(f"--record {record}: the record is not registered and stored: {problems}")
            reply["record_sha256"] = entry["sha256"]
            if not isinstance(sources, list):
                raise ValueError("the draft's sources must be a list")
            if entry["sha256"] not in _cited_hashes(draft):
                sources = sources + [{"sha256": entry["sha256"], "title": entry["title"],
                                      "locator": f"Agency response received {on}"}]
        reply = content._agency_response(reply, "agency_response", _cited_hashes({"sources": sources}), today)
        updated = {**draft, "agency_response": reply, **({"sources": sources} if record is not None else {})}
        _write_private(path, dict(sorted(updated.items())), ".reply-")
    return {"id": draft["id"], "status": status}
