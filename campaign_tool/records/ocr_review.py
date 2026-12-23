"""Private OCR human-review queue; canonical extraction evidence is read-only."""
import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path

from .run_stages import LedgerBusy, ledger_ro

BINDING = ('original_sha256', 'page_no', 'confidence', 'derivative_sha256')
FIELDS = set(BINDING) | {'schema', 'decision', 'reviewer_label', 'reviewed_at', 'prev_line_sha256'}
LABEL = re.compile(r'^[a-z][a-z0-9_-]{0,31}$')
SHA = re.compile(r'^[0-9a-f]{64}$')
# AGE-2698: pages G let a model check (G 12-10 card A: "let a model check the pages; it confirms only clear matches and sends
# me any doubtful page"). Pinned by a reviewed change, never added at run time: scope -> the exact (original, page) pairs. A
# model may only confirm these; its mark carries MODEL_LABEL, never a person's role label.
MODEL_LABEL = 'model-checked-g1210'
# Originals by sha256 (document hashes, not credentials): SLO County PW ENC20250333_ISSUED.pdf and its amended copy.
_ISSUED = '15306c7d93411cbb29227cff07b76952beaf62bf4d576dd623492b7d39da4b4f'  # pragma: allowlist secret
_AMENDED = '5663c66eb3a705461f2192737c2307aa51d25f59786bc51dc8c18f593b79b050'  # pragma: allowlist secret
# Originals by sha256 (document hashes, not credentials) -> pages: the Paso Robles PD 26-310 production.
_PASO_26_310 = {
    '04cd493ae4b83b5ee362107f3656870899a3d39292d75fccc3e095012aa8c2ed': (1, 2, 3),  # pragma: allowlist secret
    '05f7ade2ef8f7c97e399dc910789a074a106d175a4bdca2b4f4bb4533ae6313f': (1, 2, 3),  # pragma: allowlist secret
    '0f0717c484be30fb8f35c49f68c7297cc646ae3721cf7b14362dcbc996de9602': (1, 2, 3),  # pragma: allowlist secret
    '1660f7103ae465af37502743ce29370f4445e11b219cf594f41557cb15e5728b': (1, 2, 3),  # pragma: allowlist secret
    '1e9c355411617df05dcde09e1a18fb187bfa60a238a474309a651de356305dc2': (1, 2, 3),  # pragma: allowlist secret
    '29331b600e8952b3ab5e168091339bb0212f79f5135142de45e5c72e70dfe348': (1, 2, 3),  # pragma: allowlist secret
    '3e175908d18dfb7272b01c2e83583980d75b113bef6d76f317c3a9f33e484a6d': (1, 2, 3),  # pragma: allowlist secret
    '415fbda8589bf23018d2fe9bc456e848e28297048fca7ec10b0bd392d5c508ed': (1, 2, 3),  # pragma: allowlist secret
    '43a8ff001642eeaa205615dd6955bb360ff1e2985df2927cd882198c63c8c84d': (1, 2, 3),  # pragma: allowlist secret
    '62bd9ff95a8a2d78915f1dbd9e8849233bf899ce521c1794a8e7a8f1c7fda5bd': (1, 2, 3),  # pragma: allowlist secret
    '681ff89de4615393c6a777a5cd8e3a414c7870f017e1145b90e31b73071edb92': (1, 2, 3),  # pragma: allowlist secret
    '68f8e6b489f53430759aabea0003f54d7a66a4f3af6f8bfaa24b75c5ae8c9a1f': (1, 2, 3),  # pragma: allowlist secret
    '743023c111016315b52bb32204ce524bdc0b33a92158d4db5581073ba7c67267': (1, 2, 3),  # pragma: allowlist secret
    '82ad55dde54e3169d54a356e19f0f8c1e8db9ef2c3915d4eee016cfe6c795873': (1, 2, 3),  # pragma: allowlist secret
    '8980833da1ea0fef28b225489e3c5a4685e119905b7c4d11378a188c65a3c460': (1, 2, 3),  # pragma: allowlist secret
    '8c8382a15c3ae38e6b9ade624be72defe7d7542f1d6dcf068ea28d01614e3372': (1, 2, 3),  # pragma: allowlist secret
    'a879b1ce7718d3636911cdc114d99d088edc398f3e20d9b2a4737870ad3434f2': (1, 2, 3),  # pragma: allowlist secret
    'af4fd3542fd83feec371587c567c7e0b5b52d76de68a997a8ceb9810e1029f23': (1, 2, 3),  # pragma: allowlist secret
    'b77d7d6c9e54067d6e1878f4eff9dfebbc46fe0a3059f2e8c292f0f02708f87f': (1, 2, 3),  # pragma: allowlist secret
    'd70f753081355a070bb328bb505cc125ea5687a96d2cdd3225afaee080cfb074': (1,),  # pragma: allowlist secret
    'd7eca1a10d85b0d3e9128ecae67e2cdf14f95b717fbb82f6307930df503e9b78': (1, 2, 3),  # pragma: allowlist secret
    'e61fa88f88391b1c3e217d5c0d051a73172d468f3e137c76eed61359c7566751': (1, 2, 3),  # pragma: allowlist secret
    'ec6036476aa8ef83ea93392915fe2d08149fb6eee6fd12972fa438796e8dd7c3': (1, 2, 3),  # pragma: allowlist secret
    'ed4c96e57a72febcfe294e2f8c3cfc9e985b59432da156a02b2280b757f56717': (1, 2, 3),  # pragma: allowlist secret
    'f5ba1c64ab01f59f9720aec8d70bc8b14e815897e1318822363c0ae81793e964': (1, 2, 3),  # pragma: allowlist secret
}
MODEL_CHECK_SCOPES = {
    'AGE-2698': frozenset([(_ISSUED, p) for p in (1, 10, 27, 31, 32, 34, 36)]
                          + [(_AMENDED, p) for p in (1, 2, 9, 26, 31, 32, 34, 36)]),
    # G 12-10 08:1x (AGE-2698): "Yes: the same model check for the 73 Paso Robles pages too" - the Paso Robles PD 26-310
    # production pages listed for G in reports/pilot/deflock/G-OCR-PASO-26-310.md.
    'AGE-2698-PASO': frozenset((sha, p) for sha, pages in _PASO_26_310.items() for p in pages),
    # G 12-21 18:23 (AGE-893): "SCANS YES" - the same model check for the scanned pages of five released documents, up to
    # 347 pages. Four are pinned whole; of the fifth (57 pages) only the first 9 fit under that number.
    'AGE-893-SCANS': frozenset((sha, p) for sha, pages in {
        '176c11d1f31da0ea94940b2e7b57ef521f58bba36f685d7a1c4da7a30a3f3f00': 36,  # pragma: allowlist secret
        '38cf5c9b85125afdd59e4276aa7f1303f4917924d64df23084ae892631b379e6': 134,  # pragma: allowlist secret
        '82d9819e3f128c7e732abb8007b36a6fa451e8d24b26fd045663e7c319ea8842': 102,  # pragma: allowlist secret
        '8e7a1b9303e9a37e30c5c252872d1f58b37a6601610529692fb490c9ca7141c0': 66,  # pragma: allowlist secret
        'c26d2d6c25fe36ea689d7ef922a0f3333469ebd4f02257ae94a31cba4aec2b29': 9,  # pragma: allowlist secret
    }.items() for p in range(1, pages + 1)),
}
# G said yes to a check of these pages, not to a model correction of their text (AGE-2758 covers the 12-10 pages only).
CHECK_ONLY_SCOPES = frozenset({'AGE-893-SCANS'})


def correction_pages(scope):
    """The pages of ``scope`` whose text a model may correct."""
    return frozenset() if scope in CHECK_ONLY_SCOPES else MODEL_CHECK_SCOPES.get(scope, frozenset())


# AGE-2758: G 12-10 09:5x card A: "Let the model correct the scanned text from the page image; a second model double-checks;
# recorded as model-corrected with your OK" - for the same pinned pages (MODEL_CHECK_SCOPES). A correction never edits the
# OCR text or reviews.jsonl: it is one line of its own chain next to it, bound to the page like a review, and the analysis
# reads the corrected text for that page instead. An engine without this code ignores the file, so the page stays held.
CORRECTIONS = 'corrections.jsonl'
CORRECTED_LABEL = 'model-corrected (G-authorized 12-10)'
CORRECTION_FIELDS = set(BINDING) | {'schema', 'scope', 'corrected_text', 'corrected_sha256', 'corrector_model',
                                    'verifier_model', 'recorded_at', 'prev_line_sha256'}
MODEL_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$')
PAGE_MARK = re.compile(r'^\s*\[\[PAGE\b', re.M)  # the analysis text's page separator may never come from a model
MAX_CORRECTED = 20000


class ChainBroken(ValueError):
    def __init__(self):
        super().__init__('ocr_review_chain_broken')


def text_refusal(text):
    """None when a corrected page text may be recorded, else the refusal code."""
    if (not isinstance(text, str) or not text.strip() or len(text) > MAX_CORRECTED or PAGE_MARK.search(text)
            or '\x00' in text):
        return 'ocr_correction_text_invalid'
    return None


def correction_refusal(text, corrector, verifier):
    """None when a corrected text and its two models may be recorded, else the refusal code."""
    if text_refusal(text):
        return text_refusal(text)
    if not all(isinstance(m, str) and MODEL_NAME.fullmatch(m) for m in (corrector, verifier)):
        return 'ocr_correction_model_invalid'
    if corrector.lower() == verifier.lower():
        return 'ocr_correction_same_model'
    return None


def decode_corrections(raw):
    records, previous = [], None
    try:
        for line in raw.splitlines(keepends=True):
            row = json.loads(line)
            if (set(row) != CORRECTION_FIELDS or canonical(row) != line or row['schema'] != 'ocr-correction-v1'
                    or row['prev_line_sha256'] != previous or not SHA.fullmatch(row['original_sha256'])
                    or type(row['page_no']) is not int or row['page_no'] < 1
                    or (row['original_sha256'], row['page_no']) not in correction_pages(row['scope'])
                    or correction_refusal(row['corrected_text'], row['corrector_model'], row['verifier_model'])
                    or row['corrected_sha256'] != hashlib.sha256(row['corrected_text'].encode()).hexdigest()
                    or (row['confidence'] is not None and type(row['confidence']) not in (int, float))
                    or (row['derivative_sha256'] is not None and not SHA.fullmatch(row['derivative_sha256']))
                    or not row['recorded_at'].endswith('Z')):
                raise ChainBroken()
            datetime.fromisoformat(row['recorded_at'])
            if any(binding(r) == binding(row) for r in records):
                raise ChainBroken()
            records.append(row)
            previous = hashlib.sha256(line).hexdigest()
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ChainBroken() from None
    return records, previous


def read_corrections(reviews):
    """The verified model corrections next to ``reviews`` (``ocr-review-v1/corrections.jsonl``); none when absent."""
    path = Path(reviews).parent / CORRECTIONS
    if path.parent.is_symlink():
        raise ChainBroken()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, 'rb') as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        return decode_corrections(stream.read())[0]


def corrected_text(row, reviews):
    """The model-corrected text bound to this page (same binding as a review), else None."""
    return next((r['corrected_text'] for r in read_corrections(reviews) if binding(r) == binding(row)), None)


def bound_corrections(db, reviews, keys):
    """{(original_sha256, page_no): correction row} for the waiting pages among ``keys`` that page_use_allowed reads as
    model_corrected: a verified correction binds the current page and no person's review does. The review and
    correction files are read only when a key is a waiting page; a broken chain raises."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='page_state'").fetchone():
        return {}  # an older ledger without page rows has nothing waiting
    waiting = [p for p in pages(db) if (p['original_sha256'], p['page_no']) in keys]
    if not waiting:
        return {}
    reviewed = {binding(r) for r in read_reviews(reviews)}
    fixes = {binding(r): r for r in read_corrections(reviews)}
    return {(p['original_sha256'], p['page_no']): fixes[binding(p)] for p in waiting
            if binding(p) in fixes and binding(p) not in reviewed}


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def binding(row):
    return tuple(row[k] for k in BINDING)


def decode(raw):
    records, previous = [], None
    try:
        for line in raw.splitlines(keepends=True):
            row = json.loads(line)
            if (set(row) != FIELDS or canonical(row) != line or row['schema'] != 'ocr-review-v1'
                    or row['prev_line_sha256'] != previous or not SHA.fullmatch(row['original_sha256'])
                    or type(row['page_no']) is not int or row['page_no'] < 1
                    or row['decision'] not in ('confirmed', 'rejected')
                    or not LABEL.fullmatch(row['reviewer_label'])
                    or (row['confidence'] is not None and type(row['confidence']) not in (int, float))
                    or (row['derivative_sha256'] is not None and not SHA.fullmatch(row['derivative_sha256']))
                    or not row['reviewed_at'].endswith('Z')):
                raise ChainBroken()
            datetime.fromisoformat(row['reviewed_at'])
            if any(binding(r) == binding(row) for r in records):
                raise ChainBroken()
            records.append(row)
            previous = hashlib.sha256(line).hexdigest()
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ChainBroken() from None
    return records, previous


def read_reviews(path):
    path = Path(path)
    if path.parent.is_symlink():
        raise ChainBroken()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, 'rb') as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        return decode(stream.read())[0]


def bucket(confidence):
    return 'spot_check' if confidence is not None and confidence >= 80 else 'hold'


def pages(db):
    return [dict(zip(BINDING, row)) for row in db.execute(
        'SELECT original_sha256,page_no,confidence,derivative_sha256 '
        'FROM page_state WHERE needs_visual_review=1 ORDER BY original_sha256,page_no')]


NATIVE_METHODS = ('legacy-intake:pdf', 'pypdf')  # the parser read the file's own text


def scanned(db):
    """The originals with a page that OCR read. Every PDF page carries the mark needs_visual_review; only its method says
    how it was read. A page OCR skipped keeps the file's own text; a method we do not know counts as OCR."""
    return {sha for sha, method, reason in db.execute('SELECT original_sha256,method,reason FROM page_state')
            if method not in NATIVE_METHODS and reason != 'ocr_skipped_machine_text'}


def pending(db, reviews):
    reviewed = {binding(r) for r in read_reviews(reviews)} | {binding(r) for r in read_corrections(reviews)}
    return [r for r in pages(db) if binding(r) not in reviewed]


def page_use_allowed(row, reviews):
    matched = next((r for r in read_reviews(reviews) if binding(r) == binding(row)), None)
    if matched:
        return (False, 'review_rejected') if matched['decision'] == 'rejected' else (True, 'review_confirmed')
    if corrected_text(row, reviews) is not None:
        return True, 'model_corrected'
    if bucket(row['confidence']) == 'spot_check':
        return True, 'read_with_flag'
    return False, 'review_required_lt80'


def export(db, reviews, out):
    reviewed = {binding(r): r['decision'] for r in read_reviews(reviews)}
    reviewed.update({binding(r): 'confirmed' for r in read_corrections(reviews) if binding(r) not in reviewed})
    counts = dict(pending_spot_check=0, pending_hold=0, reviewed_confirmed=0, reviewed_rejected=0)
    rows = []
    for row in pages(db):
        decision = reviewed.get(binding(row))
        counts['reviewed_' + decision if decision else 'pending_' + bucket(row['confidence'])] += 1
        if not decision:
            rows.append(dict(original_sha256=row['original_sha256'], page_no=row['page_no'],
                             bucket=bucket(row['confidence'])))
    payload = dict(schema='ocr-review-queue-v1', counts=counts, rows=rows)
    with os.fdopen(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
        stream.write(canonical(payload))
        stream.flush()
        os.fsync(stream.fileno())


def _append(path, decoder, make_row):
    """Append one canonical chained line to a 0600 file in a 0700 directory, under its lock; ``make_row(records,
    previous)`` builds it from the current chain (it raises to refuse)."""
    path.parent.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if stat.S_IMODE(os.fstat(directory).st_mode) != 0o700:
            raise ValueError('ocr_review_unsafe_directory')
        fd = os.open(path.name, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, 'r+b') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('ocr_review_unsafe_file')
        records, previous = decoder(stream.read())
        stream.write(canonical(make_row(records, previous)))
        stream.flush()
        os.fsync(stream.fileno())


def _now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def mark(db, reviews, sha, page, decision, label):
    if not SHA.fullmatch(sha) or page < 1 or decision not in ('confirmed', 'rejected') or not LABEL.fullmatch(label):
        raise ValueError('ocr_review_invalid_mark')
    # Refuse invalid/nonpending marks before creating any review file.
    candidates = [r for r in pending(db, reviews) if (r['original_sha256'], r['page_no']) == (sha, page)]
    if not candidates:
        raise ValueError('ocr_review_not_pending')

    def row(records, previous):
        if any(binding(r) == binding(candidates[0]) for r in records):
            raise ValueError('ocr_review_not_pending')
        return dict(candidates[0], schema='ocr-review-v1', decision=decision, reviewer_label=label, reviewed_at=_now(),
                    prev_line_sha256=previous)
    _append(reviews, decode, row)


def correct(db, reviews, sha, page, seen, text, corrector, verifier, scope):
    """Record one verified model correction (AGE-2758) for a waiting page G pinned in ``MODEL_CHECK_SCOPES[scope]``. ``seen``
    is the (confidence, derivative_sha256) the corrector was shown; the page must still be exactly that one. The OCR text,
    the ledger and reviews.jsonl are not touched."""
    code = correction_refusal(text, corrector, verifier)
    if code:
        raise ValueError(code)
    if not SHA.fullmatch(sha) or page < 1 or (sha, page) not in correction_pages(scope):
        raise ValueError('ocr_model_unauthorized')
    candidates = [r for r in pending(db, reviews) if (r['original_sha256'], r['page_no']) == (sha, page)]
    if not candidates:
        raise ValueError('ocr_review_not_pending')
    if (candidates[0]['confidence'], candidates[0]['derivative_sha256']) != tuple(seen):
        raise ValueError('ocr_page_changed')

    def row(records, previous):
        if any(binding(r) == binding(candidates[0]) for r in records):
            raise ValueError('ocr_review_not_pending')
        return dict(candidates[0], schema='ocr-correction-v1', scope=scope, corrected_text=text,
                    corrected_sha256=hashlib.sha256(text.encode()).hexdigest(), corrector_model=corrector,
                    verifier_model=verifier, recorded_at=_now(), prev_line_sha256=previous)
    _append(Path(reviews).parent / CORRECTIONS, decode_corrections, row)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    exp = sub.add_parser('export')
    exp.add_argument('--project', required=True, type=Path)
    exp.add_argument('--out', required=True, type=Path)
    marker = sub.add_parser('mark')
    marker.add_argument('--project', required=True, type=Path)
    marker.add_argument('--original-sha256', required=True)
    marker.add_argument('--page', required=True, type=int)
    marker.add_argument('--decision', required=True)
    marker.add_argument('--reviewer-label', required=True)
    args = parser.parse_args(argv)
    project = args.project.resolve()
    reviews = project / 'ocr-review-v1' / 'reviews.jsonl'
    try:
        with ledger_ro(project / 'processing-v1') as db:
            if args.command == 'mark':
                mark(db, reviews, args.original_sha256, args.page, args.decision, args.reviewer_label)
            else:
                out = args.out.resolve()
                if any(out.is_relative_to(project / name) for name in ('processing-v1', 'ocr-review-v1')):
                    raise ValueError('ocr_review_unsafe_output')
                export(db, reviews, out)
    except ChainBroken:
        print('ocr_review_chain_broken')
        return 1
    except (ValueError, OSError, sqlite3.Error, LedgerBusy):
        print('ocr_review_refused')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
