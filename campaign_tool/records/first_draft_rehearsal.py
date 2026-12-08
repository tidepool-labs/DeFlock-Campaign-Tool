"""Offline first-draft rehearsal. Run this file directly with python -I -B.

--engine is a clean checkout of --expect-engine, not the checkout containing
this driver. --project-copy is a quiescent, operator-staged 0700 copy with the
standard sandbox marker. Only the selected register, ledger and approval
queue are read; all writes are in a fresh disposable sandbox. No result is
live evidence. A stop or replay never resumes an old sandbox.
"""
import argparse
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


class Refused(Exception):
    pass


def require(ok, code):
    if not ok:
        raise Refused(code)


def bind(engine, expected):
    def git(*args):
        return subprocess.run(['git', '--no-optional-locks', '-C', str(engine), *args], check=True, capture_output=True,
                              text=True, timeout=15).stdout.strip()
    require(re.fullmatch(r'[0-9a-f]{40}', expected), 'PIN_INVALID')
    try:
        require(Path(git('rev-parse', '--show-toplevel')) == engine, 'NOT_ENGINE_ROOT')
        require(git('rev-parse', 'HEAD') == expected, 'PIN_MISMATCH')
        require(not git('status', '--porcelain', '--untracked-files=all'), 'ENGINE_DIRTY')
    except (OSError, subprocess.SubprocessError):
        raise Refused('ENGINE_UNAVAILABLE') from None


def probe(fc):
    day = '2030-02-01'
    pairs = [('ag1', 'R-1', 'r1'), ('tracker:alias', 'R-1', None), ('ag2', 'R-2', 'r2')]
    rows = [dict(agency_key=a, agency=a, request_id=r, ledger_request_id=i, status='open',
                 deadline={'state': 'past_due_reminder', 'due': '2030-01-12'}, answer_arrived={'state': 'none'})
            for a, r, i in pairs]
    settings = {'default': {'autonomy': 'draft', 'notice_after_days': 10, 'silence_after_days': 0}, 'agencies': {}}
    held = []
    found, _ = fc._plan({'requests': rows, 'as_of': day}, settings, [], day, frozenset({('ag2', 'r2')}), held)
    require([(r['agency_key'], r['request_id']) for r in found] == [('ag1', 'R-1')]
            and {h['reason'] for h in held} == {fc.TRACKER_ALIAS, fc.TIE_PENDING}, 'PIN_PLANNER_GUARD_FAILED')


def plan(project, run_id):
    from campaign_tool.records import approval_queue as aq, followup_clock as fc

    register = fc.read_register(project, run_id)
    settings, waiting = fc.load_settings(project), fc.tie_candidates(project)
    if register is None or settings['invalid'] or waiting is None:
        raise Refused('PLAN_INPUT_UNAVAILABLE')
    queue, held = aq.load_queue(project), []
    found, _ = fc._plan(register, settings, queue, register['as_of'], waiting, held)
    existing = {r['id']: r['status'] for r in queue}
    classified = [(aq.draft_id(c['item_id'], c['kind']), c) for c in found]
    fresh = [(ident, c) for ident, c in classified if ident not in existing]
    return fresh, [existing[ident] for ident, _ in classified if ident in existing], held


class FakeMailbox:
    """Only the four IMAP calls used by the Drafts placer; no transport."""
    def __init__(self):
        self.messages = []

    def select(self, folder):
        require(folder.strip('"') == 'Drafts', 'WRONG_FAKE_FOLDER')
        return 'OK', [b'1']

    def uid(self, command, unused, field, header, value):
        require((command, field, header) == ('SEARCH', 'HEADER', 'Message-ID'), 'UNEXPECTED_FAKE_CALL')
        return 'OK', [b'1' if any(value.strip('"').encode() in m for m in self.messages) else b'']

    def append(self, folder, flags, date, raw):
        self.select(folder)
        self.messages.append(raw)
        return 'OK', [b'done']

    def logout(self):
        return 'BYE', []


def place_twice(project, row):
    from campaign_tool.records import mail_drafts as md, mail_poll

    fake = FakeMailbox()
    config = {'from_addr': 'rehearsal@example.invalid', 'folder': 'Drafts'}
    exact = {'only_id': row['id'], 'only_revision': row['revision'], 'factory': lambda *_: fake}
    # A fresh fake-placement journal is required; never copy a real placement receipt.
    journal = project / 'approvals' / md.JOURNAL
    with patch.object(mail_poll, '_secret', return_value='fixture'):
        require(md.place(project, config, **exact)['placed'] == 1, 'FAKE_PLACE_FAILED')
        require(md.placements(project)[0]['state'] == 'placed', 'FAKE_RECEIPT_MISSING')
        require(md.place(project, config, **exact)['skipped'] == 1, 'FAKE_REPLAY_NOT_SKIPPED')
        # Restore the pre-receipt state to model an interruption after APPEND but before journal persistence.
        journal.unlink()
        require(md.place(project, config, **exact)['existing'] == 1, 'FAKE_RECOVERY_FAILED')
    require(len(fake.messages) == 1 and md.placements(project)[0]['state'] == 'found_existing', 'FAKE_DUPLICATE')


def seal_and_join(project, run_id, sandbox, row):
    from campaign_tool.records import console_export as ce, golive_followup_join as join

    dest, root, twin = (sandbox / n for n in ('build', 'seal', 'twin'))
    for path in (dest, root, twin):
        path.mkdir(mode=0o700)
    ce.build(project, run_id, dest)

    def seal(target):
        buf = io.BytesIO()
        ce.write_tar(dest, buf)
        buf.seek(0)
        return ce.install(str(target), buf)

    name = seal(root)
    exact = (row['id'], row['revision'])
    require(join.check(root, name, *exact)['code'] is None, 'SEALED_JOIN_FAILED')
    # Make a hash-valid twin containing the same queue id twice. A hash mismatch alone
    # would not exercise the duplicate-row refusal the pin is supposed to provide.
    path = dest / 'console-model' / 'queue.json'
    model = json.loads(path.read_bytes())
    rows = model['rows']
    rows.append(next(r for r in rows if r['id'] == row['id']))
    path.write_text(json.dumps(model), encoding='utf-8')
    manifest = dest / ce.MANIFEST
    data = json.loads(manifest.read_bytes())
    data['files']['console-model/queue.json'] = digest(path)
    manifest.write_text(json.dumps(data), encoding='utf-8')
    try:
        join.check(twin, seal(twin), *exact)
    except join.Unverified as error:
        require(error.code == 'export_rows_invalid', 'TWIN_WRONG_REFUSAL')
    else:
        raise Refused('TWIN_NOT_REFUSED')
    finally:
        # Installed exports are sealed read-only; this is only our temporary tree.
        for target in (root, twin):
            for directory, _, _ in os.walk(target):
                Path(directory).chmod(0o700)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def copy_inputs(source, project, run_id):
    from campaign_tool.records import approval_queue as aq, console_export as ce, followup_clock as fc
    from campaign_tool.records import rehearsal_trust as trust, run_stages

    trust.require_private(trust.sandbox_path(source))
    require(not run_stages.sandbox_refusal(source), 'PROJECT_COPY_MARKER_REQUIRED')
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', run_id), 'RUN_ID_INVALID')
    for suffix in ('-wal', '-shm', '-journal'):
        require(not os.path.lexists(source / (ce.LEDGER + suffix)), 'PROJECT_COPY_NOT_QUIESCENT')
    for rel in (ce.LEDGER, 'approvals/queue.jsonl', f'run-outputs/{run_id}/{fc.REGISTER_NAME}'):
        src = trust.sandbox_path(source / rel)
        if rel == 'approvals/queue.jsonl' and not src.exists():
            continue
        st = src.lstat()
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.geteuid(), 'COPY_INPUT_UNSAFE')
        dst = project / rel
        dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        dst.chmod(0o600)
    aq.load_queue(project)  # refuse an unreadable queue rather than emptying it
    return project / ce.LEDGER


def run(source, run_id, agency, emit=print, *, thankyou_queue_only=False):
    from campaign_tool.records import approval_queue as aq, followup_clock as fc, rehearse_anchor as anchor
    from campaign_tool.records import rehearsal_trust as trust, run_stages

    signature = 'Fictional Rehearsal Desk'
    with tempfile.TemporaryDirectory(prefix='first-draft-') as tmp:
        sandbox = Path(tmp)
        project = sandbox / 'project'
        project.mkdir(mode=0o700)
        ledger = copy_inputs(source, project, run_id)
        before = digest(ledger)
        try:
            anchor._write_private(project / fc.SETTINGS_FILE, json.dumps({'schema': fc.SETTINGS_SCHEMA,
                                  'default': {} if thankyou_queue_only else {'signature': signature},
                                  'agencies': {agency: {'autonomy': 'draft'}}}))
            fresh, existing, _ = plan(project, run_id)
            if not fresh and existing:
                raise Refused('ALREADY_PENDING' if existing == ['pending'] else 'ALREADY_QUEUED')
            require(len(fresh) == 1 and not existing, 'EXPECTED_ONE_NEW_CANDIDATE')
            ident, candidate = fresh[0]
            require((candidate['agency_key'], candidate['kind'], candidate['clock_kind']) ==
                    (agency, 'reminder-no-response', 'determination'), 'WRONG_CANDIDATE')
            emit('r2 OK new=1')
            first = fc.queue_followups(project, run_id)
            row = next((r for r in aq.load_queue(project) if r['id'] == ident), None)
            if row is None or row['status'] != 'pending' or (first['created'], first['existing']) != (1, 0):
                raise Refused('QUEUE_CREATE_FAILED')
            if thankyou_queue_only:
                from campaign_tool.records import campaign_config, draft_residue
                expected = dict(revision=0, source_run_id=run_id, agency_id=agency, request_id=candidate['request_id'],
                                item_id=candidate['item_id'], kind=candidate['kind'])
                require(all(row.get(k) == v for k, v in expected.items()) and
                        all(row['evidence'].get(k) == candidate[k] for k in ('clock_kind', 'clock_date')),
                        'QUEUE_ORIGIN_MISMATCH')
                # AGE-2087: a no-name reminder is signed with the campaign sign-off (DeFlockSLO by default)
                signoff = campaign_config.load(project).signoff
                ending_ok = (row['body'].rstrip().splitlines()[-3:] == ['Thank you,', '', signoff]
                             and not draft_residue.codes(row['body']))
            else:
                ending_ok = signature in row['body'].splitlines()
            require(ending_ok
                    and not any(w in row['body'].casefold() for w in ('violat', 'unlawful', 'penalt', 'lawsuit', 'sue')),
                    'DRAFT_TEXT_CHECK_FAILED')
            queued = digest(project / 'approvals' / 'queue.jsonl')
            replay = fc.queue_followups(project, run_id)
            require((replay['created'], replay['existing']) == (0, 1)
                    and digest(project / 'approvals' / 'queue.jsonl') == queued, 'QUEUE_REPLAY_CHANGED')
            if thankyou_queue_only:
                require(digest(ledger) == before, 'LEDGER_CHANGED')
                emit('half-A OK THANKYOU pending revision=0; replay unchanged; not placed')
                return
            emit('r3 OK created=1 then created=0 existing=1')
            anchor._write_private(sandbox / run_stages.SANDBOX_MARKER, '{"sandbox_marker_version":1}\n')
            signers, = anchor.make_signer(sandbox)
            signed = anchor._ssh(sandbox, '-Y', 'sign', '-n', 'deflock-approval', '-f', str(sandbox / 'trusted'),
                                 data=aq.approval_payload(project, ident)).decode('ascii')
            with trust.sandbox_anchor(sandbox, signers):
                approved = aq.approve(project, ident, {'kind': 'ssh', 'signature': signed})
                place_twice(project, approved)
                emit('r4 OK placed -> skipped; interrupted receipt -> found_existing')
                seal_and_join(project, run_id, sandbox, approved)
        finally:
            require(digest(ledger) == before, 'LEDGER_CHANGED')
        emit('r5 OK sealed join PASS; twin refused; ledger SHA-256 unchanged')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('engine', 'expect-engine', 'project-copy', 'run-id', 'agency'):
        parser.add_argument('--' + arg, required=True)
    parser.add_argument('--thankyou-queue-only', action='store_true',
                        help='Rehearse a no-name reminder on the copy; stop before signing or fake placement.')
    args = parser.parse_args(argv)
    engine = Path(args.engine).resolve()
    try:
        bind(engine, args.expect_engine)
        sys.path.insert(0, str(engine))
        from campaign_tool.records import followup_clock as fc
        require(Path(fc.__file__).resolve().is_relative_to(engine), 'WRONG_ENGINE_IMPORT')
        probe(fc)
    except (Refused, ImportError, AttributeError, TypeError) as error:
        print('r1 REFUSED ' + (str(error) if isinstance(error, Refused) else 'ENGINE_PROBE_FAILED'))
        return 2
    print('r1 OK engine=' + args.expect_engine)
    try:
        run(Path(args.project_copy).absolute(), args.run_id, args.agency, thankyou_queue_only=args.thankyou_queue_only)
    except Exception as error:
        print('REHEARSAL REFUSED ' + (str(error) if isinstance(error, Refused) else type(error).__name__))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
