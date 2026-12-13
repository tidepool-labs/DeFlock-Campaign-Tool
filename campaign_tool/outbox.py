"""Transactional outbox: the only code that may send a records request.

The outbox keeps a local SQLite journal (``outbox.sqlite``, mode 0600) with
one row per intended send. Rows move proposed -> approved -> sending ->
sent | failed. The idempotency key is ``sha256(kind + request_id +
scope_version)`` for requests/legacy follow-ups. New follow-ups append a
versioned, approved intent identity; replay never becomes another send.
Safeguards, all enforced in
:meth:`Outbox.send`:

* nothing sends unless the row is ``approved`` AND its stored approval
  evidence still verifies for this exact draft (see :mod:`campaign_tool.approval`):
  an owner's SSH signature checked against the root-owned trust file, or, inside
  the hosted gateway only, the gateway's attested frame. A typed name, or a row
  edited to 'approved' in SQLite, never sends;
* one send per agency per UTC day;
* the request's fee cap must be within the campaign cap;
* a send that ended in an ambiguous state (``sending`` with no provider
  receipt, e.g. a crash or timeout after SMTP DATA) blocks every later send
  for that request until :meth:`Outbox.reconcile` resolves it.

Transports: ``send_email`` (smtplib with STARTTLS; Message-ID minted here)
and ``file_muckrock`` (MuckRock API v2 ``POST /foia/``; HTTP 402 becomes
``blocked: no_credits``). Both take their credentials as arguments and
never read them from the environment. Workspace executors in a later phase
mirror this journal; the CLI below is for an organizer's own machine.

Usage:
    python3 -m campaign_tool.outbox propose|payload|approve|send|reconcile|list ...
"""
import argparse
import datetime as dt
import email.utils
import hashlib
import json
import os
import smtplib
import ssl
import sqlite3
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlsplit

from campaign_tool import approval
from campaign_tool.direct_http import direct_urlopen, read_direct

STATES = ("proposed", "approved", "sending", "sent", "failed", "blocked")
KINDS = ("send_request", "send_followup")
CHANNELS = ("email", "muckrock")
DAILY_AGENCY_CAP = 1
MAX_FEE_CENTS = 9223372036854775807  # largest SQLite signed INTEGER
SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
  idempotency_key TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  request_id TEXT NOT NULL,
  agency_id TEXT NOT NULL,
  scope_version INTEGER NOT NULL,
  channel TEXT NOT NULL,
  draft_json TEXT NOT NULL,
  fee_cap_cents INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL,
  approved_by TEXT,
  approved_at TEXT,
  approval_evidence TEXT,
  sending_at TEXT,
  sent_at TEXT,
  provider_receipt TEXT,
  error TEXT,
  resolved_by TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_agency_day ON outbox(agency_id, sent_at);
CREATE TABLE IF NOT EXISTS outbox_retry_approval (
  event_id INTEGER PRIMARY KEY,
  idempotency_key TEXT NOT NULL,
  prior_approved_by TEXT,
  prior_approved_at TEXT,
  failed_at TEXT NOT NULL,
  prior_error TEXT,
  resolved_by TEXT,
  approved_by TEXT NOT NULL,
  approved_at TEXT NOT NULL,
  recorded_at TEXT NOT NULL
);
"""


class OutboxError(Exception):
    pass


class Blocked(OutboxError):
    """The send was refused by a safeguard; ``reason`` is machine-readable."""

    def __init__(self, reason, detail=""):
        super().__init__(reason + (": " + detail if detail else ""))
        self.reason = reason
        self.detail = detail


class AmbiguousFailure(OutboxError):
    """The transport may or may not have delivered; the journal stays ``sending``."""


def now_iso():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _validated_fee_cents(value, field):
    """Exact integer cents only: no bool, float, string, null, negative or out-of-range value, never converted."""
    if type(value) is not int or not 0 <= value <= MAX_FEE_CENTS:
        raise OutboxError(f"{field} must be an integer between 0 and {MAX_FEE_CENTS}")
    return value


def _fee_cents_arg(text):
    """argparse adapter for --fee-cap-cents: ASCII decimal digits only; the input is never echoed."""
    message = f"campaign fee cap must be an integer between 0 and {MAX_FEE_CENTS}"
    if not text or not text.isascii() or not text.isdigit():
        raise argparse.ArgumentTypeError(message)
    digits = text.lstrip("0") or "0"
    if len(digits) > len(str(MAX_FEE_CENTS)):
        raise argparse.ArgumentTypeError(message)
    value = int(digits)
    if value > MAX_FEE_CENTS:
        raise argparse.ArgumentTypeError(message)
    return value


def idempotency_key(kind, request_id, scope_version, intent_id=""):
    if kind not in KINDS:
        raise ValueError("kind must be one of " + "|".join(KINDS))
    if not isinstance(intent_id, str):
        raise ValueError("invalid follow-up intent")
    identity = f"{kind}\x00{request_id}\x00{int(scope_version)}"
    if intent_id:
        if kind != "send_followup" or not isinstance(intent_id, str) or len(intent_id) > 100 or any(
                c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-" for c in intent_id):
            raise ValueError("invalid follow-up intent")
        identity += "\x00followup-intent-v1\x00" + intent_id
    return hashlib.sha256(identity.encode()).hexdigest()


@dataclass
class RequestDraft:
    """What will be sent, verbatim. ``to`` is a mailbox for email or a MuckRock agency id."""
    request_id: str
    agency_id: str
    scope_version: int
    channel: str
    subject: str
    body: str
    to: str
    from_addr: str = ""
    fee_cap_cents: int = 0
    kind: str = "send_request"
    in_reply_to: str = ""
    extra: dict = field(default_factory=dict)
    intent_id: str = ""
    cc: tuple = field(default_factory=tuple)

    def to_json(self):
        fields = dict(self.__dict__)
        if not self.intent_id:
            fields.pop("intent_id")  # Preserve existing journal bytes for legacy keys.
        if not self.cc:
            fields.pop("cc")  # Preserve existing journal bytes and signatures.
        return json.dumps(fields, sort_keys=True)

    @classmethod
    def from_json(cls, text):
        fields = json.loads(text)
        if "cc" in fields:
            fields["cc"] = tuple(fields["cc"])
        return cls(**fields)


@dataclass
class SmtpSettings:
    host: str
    port: int = 587
    username: str = ""
    password: str = ""
    starttls: bool = True
    timeout: int = 60
    message_id_domain: str = ""


@dataclass
class ProviderReceipt:
    channel: str
    provider_message_id: str
    url: str = ""
    raw: dict = field(default_factory=dict)

    def to_json(self):
        return json.dumps(self.__dict__, sort_keys=True)


def _mint_message_id(domain):
    return email.utils.make_msgid(domain=domain or None)


def send_email(draft, settings, smtp_factory=None):
    """Deliver ``draft`` over SMTP (STARTTLS unless disabled). Returns a ProviderReceipt.

    Raises AmbiguousFailure when the failure happened after the message may
    have been accepted, so the caller keeps the journal row in ``sending``.
    """
    if draft.channel != "email":
        raise ValueError("draft channel is not email")
    if not draft.to or not draft.from_addr:
        raise ValueError("email drafts need to and from_addr")
    message = EmailMessage()
    message["From"] = draft.from_addr
    message["To"] = draft.to
    if draft.cc:
        message["Cc"] = ", ".join(draft.cc)
    message["Subject"] = draft.subject
    message["Date"] = email.utils.formatdate(localtime=False)
    message_id = _mint_message_id(settings.message_id_domain or draft.from_addr.rsplit("@", 1)[-1])
    message["Message-ID"] = message_id
    if draft.in_reply_to:
        message["In-Reply-To"] = draft.in_reply_to
        message["References"] = draft.in_reply_to
    message.set_content(draft.body)
    factory = smtp_factory or (lambda: smtplib.SMTP(settings.host, settings.port, timeout=settings.timeout))
    accepted = False
    in_data = False  # set just before DATA: an error before it cannot have delivered
    try:
        with factory() as smtp:
            smtp.ehlo()
            if settings.starttls:
                # Verified TLS with hostname check: the password and the request body
                # never go to a server presenting an arbitrary certificate.
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            if settings.username:
                smtp.login(settings.username, settings.password)
            in_data = True
            refused = smtp.send_message(message)
            accepted = True
            if refused:
                # send_message returns normally only when at least one recipient
                # was accepted. A nonempty refusal map therefore means partial
                # delivery, not a safe-to-retry rejection of the whole message.
                raise AmbiguousFailure("smtp partial recipient acceptance; reconcile before retry")
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPAuthenticationError, smtplib.SMTPHeloError) as exc:
        raise OutboxError("smtp refused: " + str(exc)) from None
    except (smtplib.SMTPException, OSError) as exc:
        if accepted:
            raise AmbiguousFailure("smtp error after DATA: " + str(exc)) from None
        if not in_data:
            raise OutboxError("smtp connection failed before DATA: " + str(exc)) from None
        raise AmbiguousFailure("smtp error during DATA; delivery unknown: " + str(exc)) from None
    return ProviderReceipt("email", message_id.strip("<>"), raw={"to": draft.to, "subject": draft.subject})


def file_muckrock(draft, token, base_url="https://www.muckrock.com/api_v2", opener=None):
    """POST /foia/ on MuckRock API v2. 402 -> Blocked('no_credits')."""
    if draft.channel != "muckrock":
        raise ValueError("draft channel is not muckrock")
    if not token:
        raise ValueError("MuckRock token required")
    try:
        agency_id = int(draft.to)
    except (TypeError, ValueError):
        raise ValueError("draft.to must be a MuckRock agency id") from None
    try:
        if (not isinstance(base_url, str) or any(ord(c) <= 32 or ord(c) >= 127 for c in base_url)
                or any(c in base_url for c in "\\?#")):
            raise ValueError
        parts = urlsplit(base_url)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.port == 0
                or parts.netloc.endswith(":")):
            raise ValueError
    except ValueError:
        raise ValueError("MuckRock requires a direct HTTPS base URL") from None
    payload = {"agencies": [agency_id], "title": draft.subject, "requested_docs": draft.body}
    request = urllib.request.Request(
        base_url.rstrip("/") + "/foia/",
        data=json.dumps(payload).encode("utf-8"),
        headers={"authorization": "Token " + token, "content-type": "application/json", "accept": "application/json"},
        method="POST")
    open_fn = opener or direct_urlopen
    try:
        with open_fn(request, timeout=60) as response:
            raw_body = read_direct(response)
            try:
                body = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):  # JSONDecodeError is a ValueError
                raise AmbiguousFailure(_MUCKROCK_BAD_ACK) from None
    except urllib.error.HTTPError as exc:
        if exc.code == 402:
            raise Blocked("no_credits", "MuckRock returned 402 Payment Required") from None
        if exc.code in (401, 403):
            raise OutboxError(f"muckrock auth failure {exc.code}") from None
        if 300 <= exc.code < 400 or exc.code >= 500:
            raise AmbiguousFailure(f"muckrock HTTP {exc.code}; filing state unknown") from None
        raise OutboxError(f"muckrock HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise AmbiguousFailure("muckrock unreachable after request: " + str(getattr(exc, "reason", exc))) from None
    first = _muckrock_first_request(body)
    request_id = _muckrock_request_id(first.get("id")) if first is not None else None
    if request_id is None:
        raise AmbiguousFailure(_MUCKROCK_BAD_ACK)
    url = first.get("absolute_url") or first.get("url") or ""
    return ProviderReceipt("muckrock", request_id, url=url, raw={"status": first.get("status")})


_MUCKROCK_BAD_ACK = "muckrock reply had no valid request id; filing state unknown"


def _muckrock_first_request(body):
    """The first request object of a supported reply shape, or None. No fallback from a bad envelope."""
    if not isinstance(body, dict):
        return None
    if "requests" in body:
        items = body["requests"]
        return items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else None
    return body


def _muckrock_request_id(value):
    """Decimal string for a positive int or ASCII-digit string id; None for anything else (never coerced)."""
    if type(value) is int:
        return str(value) if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit() and value.strip("0"):
        return value
    return None


def preview(draft_json):
    """Human-readable text of exactly what would be sent, plus the journal record it is bound to."""
    d = RequestDraft.from_json(draft_json)
    head = [f"Kind: {d.kind}", f"Channel: {d.channel}", f"To: {d.to}", f"From: {d.from_addr}",
            f"Request: {d.request_id}", f"Agency: {d.agency_id}", f"Scope version: {d.scope_version}",
            f"Fee cap (cents): {d.fee_cap_cents}", f"In-Reply-To: {d.in_reply_to}", f"Follow-up intent: {d.intent_id}",
            f"Subject: {d.subject}"]
    if d.cc:
        head.insert(3, f"Cc: {', '.join(d.cc)}")
    return "\n".join(head) + "\n\n" + d.body + "\n--- journal record (draft_json) ---\n" + draft_json + "\n"


class Outbox:
    def __init__(self, path, campaign_fee_cap_cents=0, daily_agency_cap=DAILY_AGENCY_CAP, clock=None, attestor=None):
        # Validate before any directory, chmod or SQLite effect; explicit None is the only unlimited setting.
        if campaign_fee_cap_cents is not None:
            _validated_fee_cents(campaign_fee_cap_cents, "campaign_fee_cap_cents")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        existed = self.path.exists()
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        if "approval_evidence" not in {c[1] for c in self.db.execute("PRAGMA table_info(outbox)")}:
            # Rows approved before DF-2 carry no evidence and therefore stay unsendable.
            self.db.execute("ALTER TABLE outbox ADD COLUMN approval_evidence TEXT")
        if not existed or (os.stat(self.path).st_mode & 0o777) != 0o600:
            os.chmod(self.path, 0o600)
        self.campaign_fee_cap_cents = campaign_fee_cap_cents
        self.daily_agency_cap = int(daily_agency_cap)
        self.clock = clock or now_iso
        # Only the hosted gateway passes an attestor (its signed approval frames); the CLI never does.
        self.attestor = attestor

    def close(self):
        self.db.close()

    # -- journal -------------------------------------------------------------
    def row(self, key):
        r = self.db.execute("SELECT * FROM outbox WHERE idempotency_key = ?", (key,)).fetchone()
        return dict(r) if r else None

    def rows(self, state=None):
        if state:
            cur = self.db.execute("SELECT * FROM outbox WHERE state = ? ORDER BY created_at", (state,))
        else:
            cur = self.db.execute("SELECT * FROM outbox ORDER BY created_at")
        return [dict(r) for r in cur]

    def propose(self, draft):
        """Insert a ``proposed`` row; idempotent on the key (returns the existing row)."""
        if draft.channel not in CHANNELS:
            raise ValueError("channel must be one of " + "|".join(CHANNELS))
        fee = _validated_fee_cents(draft.fee_cap_cents, "fee_cap_cents")  # before any lookup or insert
        key = idempotency_key(draft.kind, draft.request_id, draft.scope_version, draft.intent_id)
        existing = self.row(key)
        if existing:
            return existing
        stamp = self.clock()
        self.db.execute(
            "INSERT INTO outbox (idempotency_key, kind, request_id, agency_id, scope_version, channel, draft_json, fee_cap_cents, state, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,'proposed',?,?)",
            (key, draft.kind, draft.request_id, draft.agency_id, int(draft.scope_version), draft.channel, draft.to_json(), fee, stamp, stamp))
        return self.row(key)

    # -- approval ------------------------------------------------------------
    def _round(self, key):
        return self.db.execute("SELECT count(*) FROM outbox_retry_approval WHERE idempotency_key=?", (key,)).fetchone()[0]

    @staticmethod
    def _retryable(row):
        """A definite failure with no delivery evidence: the only state approve_retry accepts."""
        return row["state"] == "failed" and not (row["provider_receipt"] or row["sending_at"] or row["sent_at"])

    def approval_payload(self, key, round_=None):
        """The exact bytes an owner reads and signs: the full outgoing text plus the journal record.

        By default the round is the one the next approval needs: the next retry round after a
        definite failure, otherwise the current round. A signature over one round never fits another.
        """
        row = self.row(key)
        if not row:
            raise OutboxError("unknown outbox row")
        if round_ is None:
            round_ = self._round(key) + (1 if self._retryable(row) else 0)
        return approval.payload("outbox", key, preview(row["draft_json"]), round_)

    def _verify(self, row, evidence, round_):
        """Return the verified approver for ``evidence`` on this row's exact draft, or raise OutboxError."""
        if not isinstance(evidence, dict):
            raise OutboxError("approval requires signed evidence, not a name")
        try:
            if evidence.get("kind") == "ssh" and set(evidence) == {"kind", "signature"}:
                data = approval.payload("outbox", row["idempotency_key"], preview(row["draft_json"]), round_)
                return approval.verify(data, evidence["signature"])
            if evidence.get("kind") == "gateway" and self.attestor is not None:
                return self.attestor(row, evidence)
        except approval.ApprovalError as exc:
            raise OutboxError(f"approval refused: {exc}") from exc
        raise OutboxError("approval evidence kind not accepted here")

    def approve(self, key, evidence):
        """Approve a proposed row with verified evidence; the approver recorded is the verified principal."""
        row = self.row(key)
        if not row:
            raise OutboxError("unknown outbox row")
        if row["state"] != "proposed":
            raise OutboxError(f"row is {row['state']}, not proposed")
        approved_by = self._verify(row, evidence, self._round(key))
        stamp = self.clock()
        done = self.db.execute("UPDATE outbox SET state='approved', approved_by=?, approved_at=?, approval_evidence=?, "
                               "updated_at=? WHERE idempotency_key=? AND state='proposed' AND draft_json=?",
                               (approved_by, stamp, json.dumps(evidence, sort_keys=True), stamp, key,
                                row["draft_json"])).rowcount
        if done != 1:
            raise OutboxError("row changed while approving")
        return self.row(key)

    def _set(self, key, **fields):
        fields["updated_at"] = self.clock()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE outbox SET {cols} WHERE idempotency_key=?", (*fields.values(), key))

    def approve_retry(self, key, evidence, approved_at=None):
        """A fresh verified approval after a definite failure; never clears uncertainty.

        This does not send. The usual send caps and unresolved-request check remain.
        The evidence must cover the next approval round, so the first approval cannot be replayed.
        """
        approved_at = approved_at or self.clock()
        try:
            if not isinstance(approved_at, str) or len(approved_at) > 40 or not approved_at.endswith("Z"):
                raise ValueError("UTC approval required")
            approval_time = dt.datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise OutboxError("invalid retry approval time") from exc
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.row(key)
            if not row or not self._retryable(row):
                raise OutboxError("retry requires a definite failure without delivery evidence")
            failed = dt.datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00"))
            if approval_time <= failed:
                raise OutboxError("retry approval must follow the failure")
            approved_by = self._verify(row, evidence, self._round(key) + 1)
            stamp = self.clock()
            self.db.execute("INSERT INTO outbox_retry_approval (idempotency_key, prior_approved_by, prior_approved_at, "
                "failed_at, prior_error, resolved_by, approved_by, approved_at, recorded_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (key, row["approved_by"], row["approved_at"], row["updated_at"], row["error"], row["resolved_by"],
                 approved_by, approved_at, stamp))
            self.db.execute("UPDATE outbox SET state='approved', approved_by=?, approved_at=?, approval_evidence=?, "
                "error=NULL, updated_at=? WHERE idempotency_key=? AND state='failed'",
                (approved_by, approved_at, json.dumps(evidence, sort_keys=True), stamp, key))
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        return self.row(key)

    # -- safeguards ----------------------------------------------------------
    def _check(self, row):
        if row["state"] == "sent":
            return "already_sent"
        if row["state"] == "sending":
            raise Blocked("ambiguous_send_unresolved", "a previous attempt is still 'sending'; run reconcile first")
        if row["state"] == "blocked":
            raise Blocked("blocked", row.get("error") or "")
        if row["state"] != "approved" or not row["approved_by"]:
            raise Blocked("not_approved", f"state is {row['state']}")
        try:  # the state field alone is not trusted: the stored evidence must still verify for this text
            evidence = json.loads(row["approval_evidence"] or "null")
            if self._verify(row, evidence, self._round(row["idempotency_key"])) != row["approved_by"]:
                raise OutboxError("approver mismatch")
        except (OutboxError, ValueError) as exc:
            raise Blocked("not_approved", "approval evidence does not verify for this draft") from exc
        # The fee that was signed (draft_json) and the fee the cap reads (SQLite column) must be the
        # same exact integer cents. Nothing is rewritten or repaired; a legacy malformed row stays refused.
        try:
            draft_fee = _validated_fee_cents(RequestDraft.from_json(row["draft_json"]).fee_cap_cents, "fee_cap_cents")
            if _validated_fee_cents(row["fee_cap_cents"], "fee_cap_cents") != draft_fee:
                raise OutboxError("fee mismatch")
        except (OutboxError, TypeError, ValueError):
            raise Blocked("invalid_fee_cap", "stored fee must be valid integer cents matching the approved draft") from None
        unresolved = self.db.execute(
            "SELECT count(*) FROM outbox WHERE request_id=? AND state='sending' AND idempotency_key<>?",
            (row["request_id"], row["idempotency_key"])).fetchone()[0]
        if unresolved:
            raise Blocked("ambiguous_send_unresolved", "another send for this request is unresolved")
        if row["kind"] == "send_followup" and RequestDraft.from_json(row["draft_json"]).intent_id:
            legacy = idempotency_key("send_followup", row["request_id"], row["scope_version"])
            if self.row(legacy):
                raise Blocked("legacy_followup_intent_unresolved", "legacy follow-up has no trustworthy intent mapping; inspect before migration")
        # A cap of 0 (the default) blocks any draft that offers a fee; only an explicit
        # None lifts the gate, so forgetting --fee-cap-cents can never allow a fee.
        if self.campaign_fee_cap_cents is not None and draft_fee > self.campaign_fee_cap_cents:
            raise Blocked("fee_cap_exceeded", f"{draft_fee} > campaign cap {self.campaign_fee_cap_cents}")
        today = self.clock()[:10]
        sent_today = self.db.execute(
            "SELECT count(*) FROM outbox WHERE agency_id=? AND state IN ('sent','sending') AND substr(coalesce(sent_at, sending_at),1,10)=?",
            (row["agency_id"], today)).fetchone()[0]
        if sent_today >= self.daily_agency_cap:
            raise Blocked("daily_agency_cap", f"{sent_today} send(s) to {row['agency_id']} today")
        return None

    # -- send ----------------------------------------------------------------
    def send(self, key, transport):
        """Run ``transport(draft) -> ProviderReceipt`` for an approved row.

        Returns the row. A second call with the same key after success is a
        no-op that returns the sent row. Blocked raises; an ambiguous failure
        leaves the row in ``sending`` and raises AmbiguousFailure.
        """
        # Serialize the safeguards and claim across keys, not only the final row UPDATE.
        # Otherwise concurrent requests can both observe an unused agency/day budget.
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.row(key)
            if not row:
                raise OutboxError("unknown outbox row")
            if self._check(row) == "already_sent":
                self.db.execute("COMMIT")
                return row
            draft = RequestDraft.from_json(row["draft_json"])
            stamp = self.clock()
            claimed = self.db.execute(
                "UPDATE outbox SET state='sending', sending_at=?, error=NULL, updated_at=? WHERE idempotency_key=? AND state='approved'",
                (stamp, stamp, key)).rowcount
            if claimed != 1:
                raise Blocked("ambiguous_send_unresolved", "another send claimed this row first; run reconcile if it did not finish")
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        # The network operation must never hold the SQLite write transaction open.
        try:
            receipt = transport(draft)
        except Blocked as exc:
            self._set(key, state="blocked", error=exc.reason + (": " + exc.detail if exc.detail else ""), sending_at=None)
            raise
        except AmbiguousFailure as exc:
            self._set(key, error="ambiguous: " + str(exc))
            raise
        except OutboxError as exc:
            self._set(key, state="failed", error=str(exc), sending_at=None)
            raise
        except Exception as exc:  # unknown transport state: keep 'sending'
            self._set(key, error="ambiguous: " + repr(exc))
            raise AmbiguousFailure(repr(exc)) from exc
        self._set(key, state="sent", sent_at=self.clock(), provider_receipt=receipt.to_json())
        return self.row(key)

    def reconcile(self, key, outcome, resolved_by, provider_receipt=None):
        """Resolve a ``sending`` row by hand: ``delivered`` -> sent, ``not_delivered`` -> failed."""
        row = self.row(key)
        if not row:
            raise OutboxError("unknown outbox row")
        if row["state"] != "sending":
            raise OutboxError(f"row is {row['state']}, nothing to reconcile")
        if not resolved_by:
            raise OutboxError("reconcile requires an identity")
        if outcome == "delivered":
            self._set(key, state="sent", sent_at=row["sending_at"] or self.clock(), resolved_by=resolved_by,
                      provider_receipt=provider_receipt.to_json() if isinstance(provider_receipt, ProviderReceipt) else (provider_receipt or row["provider_receipt"]))
        elif outcome == "not_delivered":
            self._set(key, state="failed", sending_at=None, resolved_by=resolved_by, error="reconciled as not delivered")
        else:
            raise ValueError("outcome must be delivered|not_delivered")
        return self.row(key)

    def unresolved(self):
        return self.rows("sending")


# -- CLI ----------------------------------------------------------------------

def main(argv=None):
    p = argparse.ArgumentParser(description="Local outbox journal for records requests; never sends without an approved row.")
    p.add_argument("--journal", required=True, help="path to outbox.sqlite (private directory)")
    p.add_argument("--fee-cap-cents", type=_fee_cents_arg, default=0, help="largest fee a draft may offer; 0 (default) blocks any fee")
    sub = p.add_subparsers(dest="command", required=True)
    pb = sub.add_parser("payload-batch"); pb.add_argument("--out", required=True)
    pb.add_argument("--agency", action="append")
    ab = sub.add_parser("approve-batch"); ab.add_argument("--dir", required=True)
    pr = sub.add_parser("propose"); pr.add_argument("draft_json", help="file with RequestDraft fields")
    pl = sub.add_parser("payload", help="print the exact text to read and sign (ssh-keygen -Y sign -n deflock-approval)")
    pl.add_argument("key")
    ap = sub.add_parser("approve", help="record a verified owner signature; a typed name is not accepted")
    ap.add_argument("key")
    ap.add_argument("--signature", required=True, help="the .sig file from ssh-keygen -Y sign")
    ar = sub.add_parser("approve-retry", help="after a definite failure: record a verified signature over `payload KEY` "
                        "(which then prints the next retry round); the original approval cannot be replayed")
    ar.add_argument("key")
    ar.add_argument("--signature", required=True, help="the .sig file from ssh-keygen -Y sign")
    se = sub.add_parser("send"); se.add_argument("key")
    se.add_argument("--smtp-host"); se.add_argument("--smtp-port", type=int, default=587)
    se.add_argument("--smtp-user", default=""); se.add_argument("--smtp-password-env", default="OUTBOX_SMTP_PASSWORD")
    se.add_argument("--muckrock-token-env", default="MUCKROCK_TOKEN")
    rc = sub.add_parser("reconcile"); rc.add_argument("key"); rc.add_argument("outcome", choices=["delivered", "not_delivered"]); rc.add_argument("--by", required=True)
    ls = sub.add_parser("list"); ls.add_argument("--state")
    args = p.parse_args(argv)
    box = Outbox(args.journal, campaign_fee_cap_cents=args.fee_cap_cents)
    try:
        if args.command == "propose":
            draft = RequestDraft(**json.loads(Path(args.draft_json).read_text(encoding="utf-8")))
            try:
                row = box.propose(draft)
            except OutboxError as exc:  # only proposal fee validation raises OutboxError here
                print(json.dumps({"state": "refused", "reason": str(exc)}))
                return 2
            print(json.dumps({"idempotency_key": row["idempotency_key"], "state": row["state"]}))
        elif args.command in ("payload-batch", "approve-batch"):
            from campaign_tool import outbox_batch
            try:
                if args.command == "payload-batch":
                    print(json.dumps(outbox_batch.export(box, args.out, args.agency)))
                else:
                    results = outbox_batch.approve_all(box, args.dir)
                    for result in results:
                        print(json.dumps(result))
                    approved = sum(r["state"] == "approved" for r in results)
                    print(json.dumps({"approved": approved, "skipped": len(results) - approved}))
                    return 2 if approved != len(results) else 0
            except OutboxError as exc:
                print(json.dumps({"state": "refused", "reason": str(exc)}))
                return 2
        elif args.command == "payload":
            if not box.row(args.key):
                p.error("unknown key")
            sys.stdout.write(box.approval_payload(args.key).decode("utf-8"))
        elif args.command in ("approve", "approve-retry"):
            evidence = {"kind": "ssh", "signature": Path(args.signature).read_text(encoding="utf-8")}
            try:
                row = (box.approve if args.command == "approve" else box.approve_retry)(args.key, evidence)
            except OutboxError as exc:
                print(json.dumps({"state": "refused", "reason": str(exc)}))
                return 2
            print(json.dumps({"state": row["state"], "approved_by": row["approved_by"]}))
        elif args.command == "send":
            row = box.row(args.key)
            if not row:
                p.error("unknown key")
            if row["channel"] == "email":
                if not args.smtp_host:
                    p.error("--smtp-host required for email")
                settings = SmtpSettings(args.smtp_host, args.smtp_port, args.smtp_user, os.environ.get(args.smtp_password_env, ""))
                transport = lambda draft: send_email(draft, settings)
            else:
                token = os.environ.get(args.muckrock_token_env, "")
                transport = lambda draft: file_muckrock(draft, token)
            try:
                row = box.send(args.key, transport)
                print(json.dumps({"state": row["state"], "provider_receipt": row["provider_receipt"]}))
            except Blocked as exc:
                print(json.dumps({"state": "blocked", "reason": exc.reason}))
                return 2
            except AmbiguousFailure as exc:
                print(json.dumps({"state": "sending", "error": str(exc), "next": "reconcile before any resend"}))
                return 3
        elif args.command == "reconcile":
            print(json.dumps({"state": box.reconcile(args.key, args.outcome, args.by)["state"]}))
        elif args.command == "list":
            for row in box.rows(args.state):
                print(json.dumps({k: row[k] for k in ("idempotency_key", "kind", "request_id", "agency_id", "channel", "state", "sent_at")}))
    finally:
        box.close()
    return 0


if __name__ == "__main__":
    # Run the imported module, not this __main__ copy, so the CLI, Outbox and
    # outbox_batch share one OutboxError class.
    from campaign_tool import outbox as _outbox
    raise SystemExit(_outbox.main())
