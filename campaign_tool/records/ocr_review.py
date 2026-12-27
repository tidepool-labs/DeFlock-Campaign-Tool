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
    # G 12-26 (AGE-893), "Yes, check the pages": the scanned pages of released documents still held for four
    # agencies (SLO City Parking 52, Cal Poly 47, Grover Beach 60, Morro Bay 63); a second model corrects the
    # doubtful ones, as on 12-10. Pinned page by page.
    'AGE-893-PAGES': frozenset((sha, p) for sha, pages in {
        '0151b7ac129213efe0c216ff815bae874d1f2380ee16ec01a5e0671be3ca203f': (2, 3, 5, 7, 8, 10, 11, 13, 15, 17, 18, 20),  # pragma: allowlist secret
        '0498d7705c64299fbeab5741a5e6e066987c940f69d9d881f996c1127770b44c': (3, 4),  # pragma: allowlist secret
        '0adcce596f74021546d09aa164282ebfb3f0f4de9211e6a5f9738c9a559f24c3': (1, 2, 3),  # pragma: allowlist secret
        '0e4345e3b91e11102509d1e7f8d769306197718656e80fdfe7167a92ac973c80': (1, 2, 3, 4),  # pragma: allowlist secret
        '176c11d1f31da0ea94940b2e7b57ef521f58bba36f685d7a1c4da7a30a3f3f00': (25,),  # pragma: allowlist secret
        '19d8cc81796d1de9902853f883ae54711555b9f825ff243291eda187e48626db': (97, 111, 118, 125, 127, 128, 129, 133, 143, 151, 180),  # pragma: allowlist secret
        '1d019dd230806692e54f78d5b4986d91448e15ca725436abbaaad723e5920416': (1,),  # pragma: allowlist secret
        '1ee46d18d7910b59cbe8836c8a1c017f50e34822804ea8466bf2275d28d6e86b': (2,),  # pragma: allowlist secret
        '233d7e0fdad98754d23ae3cf6ebb61d2c1ef25e82db809c9e91210ea12424f46': (2,),  # pragma: allowlist secret
        '23e459a66d9b8523ad3346020dfbc91ff09d6ab24f1f58a406777453495f6d0e': (1, 2, 3, 4, 5),  # pragma: allowlist secret
        '25704d048933df63ab9f1f35aa156eee4b633b754b673baaca28822485ca434f': (2,),  # pragma: allowlist secret
        '32eb86674cd58db7e60f4e96dfde265d60220dfa12b1ac75067dd08b39ef1bb7': (1, 2, 3),  # pragma: allowlist secret
        '3993ffea97737d2482e4558d45775fd31b97cc13bbb2db323cdb80686151ba84': (3, 4, 6),  # pragma: allowlist secret
        '430c713f43f4bebce0e40c67c8235a1dc38558db2c7e3decfbd5216aca63df43': (1,),  # pragma: allowlist secret
        '4fdcc4ea2a8daca7edefda0130b21d15b9da62a2be9ff319990582434fa6231f': (1,),  # pragma: allowlist secret
        '50383238ff57b84a440134111ecfbdee8155320a58b98a13d4c24ed5cc8f8fc4': (3, 4, 7),  # pragma: allowlist secret
        '566968742083bd150b703e2c655b8fc3153dc461b819d73d04122310676b5e36': (3, 4, 6),  # pragma: allowlist secret
        '5a00fcb5eca6fcb011d2a90e05a5cdcb1a80fa369ab5f2115c46ebeb417f5f2d': (29, 56, 77, 94),  # pragma: allowlist secret
        '5e9700f1359bf03898ef6ba284b758b1de74cff640483da10c7b75a86c610b6f': (1, 2, 3, 4),  # pragma: allowlist secret
        '63bbaa09c9952ee67acc089cd4eb3fd1e54b6e2e378f40448c66a2fcd29e90c2': (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25),  # pragma: allowlist secret
        '64a290d07b8448c54410bab167fb04e446ca4a6f55878978cf67a5ef91b3a6cd': (2,),  # pragma: allowlist secret
        '6db05d91607ebfd7fd951aadba1be795026cfb815dd51220ed314afc7a268c64': (1,),  # pragma: allowlist secret
        '6f5b1a533aea40c625936a7a5d7a3906c31f544aa261e82d50e9282cbfcc7213': (1,),  # pragma: allowlist secret
        '7388d41e95e72d191e92a7d8cd73e04ce18c0f231b7327d989ebb10a8c511e08': (2,),  # pragma: allowlist secret
        '78b5e263af32a471206603fad48d6efae7bfa3affa5893f711d7932a1fba59dc': (1, 2, 3),  # pragma: allowlist secret
        '7c66a8a1c7d890a75731844b83a2f6bfc5a7ad241ba2074ad4357cc10db5f537': (1,),  # pragma: allowlist secret
        '81a87feffcb0e7bc3bc6f3ac0df0d8c954e9fb904ebfde9141b7d4e81419a2d8': (1, 2, 3),  # pragma: allowlist secret
        '82d9819e3f128c7e732abb8007b36a6fa451e8d24b26fd045663e7c319ea8842': (36, 37, 46, 51, 53, 54, 55, 57, 58, 59, 60, 70, 71, 72, 74, 75, 78, 80, 86, 87, 92, 94),  # pragma: allowlist secret
        '8359de4bf2f0ca632a7e564ed4e5f1c2d2c1367d492bf39016a722bf8e2a8430': (1,),  # pragma: allowlist secret
        '8e7a1b9303e9a37e30c5c252872d1f58b37a6601610529692fb490c9ca7141c0': (6, 22, 23, 24, 25, 27, 28, 37, 39, 41, 43, 44, 45, 47, 48, 49, 55, 56, 57),  # pragma: allowlist secret
        '8ec991d63e0689a9377ab998bbf9db3ed96a20c1cf518ed76170d56e97b3a429': (1, 2, 3),  # pragma: allowlist secret
        '901d6e40272bcc1a7e0f9439313ffb772a5c4801ad817e65b4ba19f75d9a7d77': (3, 4, 6),  # pragma: allowlist secret
        '9397337087b5c51590d13e435290d4e85d8f75474b71707cdac94670432562fb': (1, 2, 3, 4, 5, 6),  # pragma: allowlist secret
        '9744b8bfd18300fe088f21c5b9956ab46f96b3600c09818a4295bf62e4cea160': (3, 4, 6),  # pragma: allowlist secret
        '9ac67b1ec9930b6c771d8e179017bb3f90f07a678a5d133f0245696f4e5d1098': (1,),  # pragma: allowlist secret
        '9dd0893230cd6e77bfa6f84e26a2ca6af8a4e8846b7f3ba721d66cac2515bb5a': (2, 3, 4, 5, 6, 7),  # pragma: allowlist secret
        '9fe0b1a0e80a2d5ff0d86ba39eaa255aecc775f54d16ce4bbd37fc5928b6fe41': (1,),  # pragma: allowlist secret
        'a0e258fd4cf7bdf81c2a3b906af26bb637b2e4199db19079864b584e6e944a9c': (1, 2),  # pragma: allowlist secret
        'a2e8b54288d65b11c2cb42edeccea4a9d70c0ea2a00b51bc2c0df11bdef7e577': (3, 4, 6),  # pragma: allowlist secret
        'a637dc5c48dca66add42d3e310c33f39b248f34137713ecd765f494f0c9650cf': (1, 2, 3),  # pragma: allowlist secret
        'a8cc4ad7f8bae45d59babe205d944da5796e1cfa61dae433ddedf8768d1a5f6c': (1, 2, 3, 4),  # pragma: allowlist secret
        'a941a9ff7caa832b86793e3e48b6e6003ebbaefde8e92068a4c11f7f939fcbed': (1, 2, 3),  # pragma: allowlist secret
        'af9e2b058e90d6b65d022700bd8d93c98844438f40ef10a28c54900a89881902': (1, 2),  # pragma: allowlist secret
        'b447130fca2ef73ead6ebb4afaab534c7e5890afad2aa9eb6363b41f57ad47b6': (3, 4, 6),  # pragma: allowlist secret
        'ba001c9b53760235d7eb34cf10b262ddc8e253120d2545fbd38065ec89b811c1': (2,),  # pragma: allowlist secret
        'bb2753d4a3e5f2c523a4dc23b45401525e6fa0489f605172693fdcd1ff82122b': (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 25, 26, 28, 59, 62, 73, 137, 145, 159),  # pragma: allowlist secret
        'c26d2d6c25fe36ea689d7ef922a0f3333469ebd4f02257ae94a31cba4aec2b29': (10,),  # pragma: allowlist secret
        'c2ad208711ba62afeb236e58bc052cf33aac16e331d4ecb81f8b7c349e27cdf6': (3, 4, 6),  # pragma: allowlist secret
        'c6382b37d24d1a6dfb8bc68147ae515af6ac9a8384205fa01884a19d543186ad': (1,),  # pragma: allowlist secret
        'd5a69a092d75049485d98dd7cf8b5b1bb2ced23098bcefe00b0000c1cd426da1': (1,),  # pragma: allowlist secret
        'd6bc700b3f11937bb8c69741be8512ae22de6349feb5c04130bc7f563f4bdfe4': (5,),  # pragma: allowlist secret
        'dae4068df72221b8a7f8649cf45a5d0cfc2c784d31c2f7b62df0a1a627434b70': (1,),  # pragma: allowlist secret
        'e47a5778ff16bd0ddde476e5fb19657b374755fbf389dd953609993cc28598c5': (1,),  # pragma: allowlist secret
        'e8e4113d6c0b28815847098f8c35f0afebbe27cfc887aa2af4c1148c6fbd2b25': (1, 2, 3, 4, 5),  # pragma: allowlist secret
        'eeab686de80bbb7dbf22607d18f5c3b41704984635fb47d29dffdde3f43152b2': (2, 3),  # pragma: allowlist secret
        'f1899c69f30ec963e20e0fae218d5ee6b5675cf93f3e1266a3487595acbca0e0': (2,),  # pragma: allowlist secret
    }.items() for p in pages),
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
