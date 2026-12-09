"""Trusted preservation of enrolled portal originals under the processing lock."""
import sqlite3
from functools import lru_cache, partial
from uuid import uuid4

from ... import __version__ as engine_version
from ..ledger import stages, store
from .ledger_adapter import ADAPTER_VERSION, occurrence_receipt, verify_cas
from .policy import PortalError
from .store import digest_bytes

TOOL = 'portal-cas-preserver-v1'
OWNER = 'portal-preserver'


def _validate(database, blobs, context):
    original = context['original']
    subject = original['sha256']
    path = blobs / subject
    evidence = context['preservation_evidence']
    if (context['content_kind'] != 'preservation_evidence' or original['storage_path'] != str(path)
            or evidence['storage_ref'] != str(path)):
        return False
    with store.ledger(database, readonly=True) as con:
        for identity in evidence['occurrence_ids']:
            occurrence = con.execute('SELECT * FROM occurrences WHERE id=?', (identity,)).fetchone()
            receipt = occurrence_receipt(occurrence, subject, original['bytes'], path)
            if receipt['id'] != evidence['verification_receipt_sha256']:
                return False
    verify_cas(path, subject, original['bytes'])
    return True


@lru_cache(maxsize=None)
def _install_profile(database, blobs, config):
    adapter_id = TOOL + ':' + config
    profile = 'portal-preserve:' + digest_bytes(store.canonical([config, engine_version]).encode())
    if adapter_id in stages._INSTALLED_VALIDATORS:
        raise PortalError('portal_preserve_registry_conflict')
    stages._INSTALLED_VALIDATORS[adapter_id] = partial(_validate, database, blobs)
    stages.configure_installed_profile(profile, engine_version=engine_version, config_sha256=config,
                                       validators={'preserve': adapter_id})
    return profile


def _preserve(adapter, runner, subject):
    path = adapter.cas / subject
    with store.ledger(adapter.database, readonly=True) as con:
        original = store.effective_original(con, subject)
        # The first enrollment is stable across replays and additional occurrences.
        occurrence = con.execute("SELECT * FROM occurrences WHERE original_sha256=? AND kind='portal' "
                                 "AND acquisition_method=? ORDER BY rowid LIMIT 1", (subject, ADAPTER_VERSION)).fetchone()
        if original is None or occurrence is None:
            raise PortalError('portal_occurrence_unbound')
        receipt = occurrence_receipt(occurrence, subject, original['bytes'], path)
    if original['role'] == original['scope'] == 'unresolved' and original['storage_path'] is None:
        # The preceding engine could ack the same legacy bytes without resolving
        # the original. Reuse its normal verified enrollment path, not a direct write.
        with adapter.queue.lock():
            adapter.record_original(receipt, adapter.queue.objects / subject)
        with store.ledger(adapter.database, readonly=True) as con:
            original = store.effective_original(con, subject)
        if original is None:
            raise PortalError('portal_original_missing')
    size = original['bytes']
    envelope = {'schema': 'preservation-evidence-v1', 'original_sha256': subject, 'byte_length': size,
                'storage_ref': str(path), 'verification_receipt_sha256': receipt['id'],
                'occurrence_ids': [occurrence['id']]}
    if 'resolution_sha256' in original:
        envelope['resolution_sha256'] = original['resolution_sha256']
    registered = runner.set_preservation_evidence(subject, envelope, author_id=OWNER)
    claim = runner.claim(subject, 'preserve')
    packet = {'schema': 'ledger-stage-receipt-v1', 'subject_sha256': subject, 'stage': 'preserve',
              'content_sha256': registered['content_sha256'], 'author_id': OWNER, 'reviewer_id': OWNER,
              'tier': 'A', 'role': 'preserver', 'verdict': 'pass',
              'coverage': {'denominator': {'kind': 'bytes', 'total': size}, 'covered': size, 'scope': 'selected'},
              'locators': ['cas:' + subject], 'rationale': 'CAS hash, length and portal occurrence verified',
              'model_or_tool': TOOL, 'created_at_tz': occurrence['acquired_at'], 'input_hashes': {'original': subject}}
    runner.promote(subject, 'preserve', store.canonical(packet).encode(), claim_id=claim['claim_id'])


def _stored_elsewhere(con, adapter, subject):
    """An original whose own copy lives outside the portal CAS keeps its own preserve route; the portal
    only added an occurrence (ledger_adapter._stored_elsewhere), so this owner never claims it."""
    try:
        original = store.effective_original(con, subject)
    except ValueError:
        return False
    return bool(original) and original['storage_path'] not in (None, str(adapter.cas / subject))


def preserve_pending(adapter):
    """Advance only preserve; leave deliveries committed even when validation fails."""
    database = adapter.database
    with store.ledger(database, readonly=True) as con:
        subjects = [row[0] for row in con.execute(
            "SELECT s.original_sha256 FROM stage_state s WHERE s.stage='preserve' "
            "AND (s.status='pending' OR (s.status='in_progress' AND s.owner=?)) AND "
            "(EXISTS (SELECT 1 FROM occurrences o WHERE o.original_sha256=s.original_sha256 AND o.kind='portal') "
            "OR EXISTS (SELECT 1 FROM portal_items p WHERE p.original_sha256=s.original_sha256)) "
            "ORDER BY s.original_sha256", (OWNER,))]
        subjects = [subject for subject in subjects if not _stored_elsewhere(con, adapter, subject)]
    if not subjects:
        return 0
    # This owner only uses the processing lock. A previous interrupted attempt
    # must not retain a claim that can block the next download.
    stages.recover_abandoned_leases(database, owner=OWNER)
    run_id = 'portal-preserve:' + uuid4().hex
    config = digest_bytes(store.canonical([str(database), str(adapter.cas), ADAPTER_VERSION]).encode())
    with store.ledger(database) as con, con:
        con.execute('INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (run_id, 'stage-runner', store.now(), None, engine_version, None, config, None, 'running', '{}'))
    pending = len(subjects)
    status = 'interrupted'
    try:
        try:
            profile = _install_profile(database, adapter.cas, config)
            runner = stages.installed_runner(database, run_id=run_id, owner=OWNER, profile_id=profile)
        except (PortalError, ValueError, OSError, sqlite3.Error):
            status = 'completed_with_gaps'
            return pending
        for subject in subjects:
            try:
                _preserve(adapter, runner, subject)
            except (PortalError, OSError, ValueError, sqlite3.Error):
                continue
            pending -= 1
        status = 'completed_with_gaps' if pending else 'completed'
    finally:
        stages.recover_abandoned_leases(database, owner=OWNER, run_id=run_id)
        with store.ledger(database) as con, con:
            con.execute('UPDATE runs SET status=?,ended_at=? WHERE run_id=?', (status, store.now(), run_id))
    return pending
