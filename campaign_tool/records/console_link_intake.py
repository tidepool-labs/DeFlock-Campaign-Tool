"""Read-only input check for model review of a message-link proposal batch.

No fallback to the last good export. A matching source is not a model verdict,
proof of a correct choice, or permission to write a decision. A zero-row
checkpoint does not refresh the source of rows in earlier batches.
"""
import argparse
import hashlib
import os
from pathlib import Path

from . import approval_queue as aq, console_export as ce, console_snapshot as cs


class IntakeError(ValueError):
    pass


def require(ok, code):
    if not ok:
        raise IntakeError(code)


def source_receipt(batch, root):
    require(isinstance(batch, dict) and batch.get('schema') == 'deflock-local-link-proposals-v1', 'INVALID_BATCH')
    name, run = batch.get('source_export'), batch.get('run_id')
    if not isinstance(name, str) or not isinstance(run, str) or not ce.NAME.fullmatch(name) or name[17:] != run:
        raise IntakeError('INVALID_EXPORT')
    current = Path(root) / 'current'
    require(os.readlink(current) == 'exports/' + name, 'STALE_BATCH')
    pinner = cs.Pinner(str(root))
    pin, raw = pinner.historical_sealed(name)
    files = aq._strict_load(raw, 'invalid manifest')['files']
    prefix = 'run-outputs/' + run + '/'
    expected = {'console-model/queue.json', prefix + 'CURRENT-REQUEST-REGISTER.json',
                prefix + 'outcomes/received-items.json', prefix + 'outcomes/unmatched-messages.json'}
    hashes = batch.get('source_file_hashes')
    require(isinstance(hashes, dict) and set(hashes) == expected and all(
        isinstance(v, str) and ce.HEX.fullmatch(v) and files.get(k) == v for k, v in hashes.items()), 'INPUTS_CHANGED')
    rows = batch.get('proposals')
    if not isinstance(rows, list) or len(rows) > 50 or not all(isinstance(r, dict) for r in rows):
        raise IntakeError('INVALID_BATCH')
    require(os.readlink(current) == 'exports/' + name, 'EXPORT_CHANGED')
    return {'source_project_id': pin.source_project_id, 'export': name, 'manifest_sha256': hashlib.sha256(raw).hexdigest(),
            'rows_in_this_file': len(rows)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('export_root', type=Path)
    parser.add_argument('batch', type=Path)
    args = parser.parse_args()
    with args.batch.open('rb') as f:
        raw = f.read(4 * 1024 * 1024 + 1)
    try:
        require(len(raw) <= 4 * 1024 * 1024, 'INVALID_BATCH')
        receipt = source_receipt(aq._strict_load(raw, 'invalid batch'), args.export_root)
    except (IntakeError, cs.SnapshotError, ce.ExportError, aq.ApprovalQueueError, OSError) as error:
        parser.exit(2, 'SOURCE REFUSED: ' + (str(error) if isinstance(error, IntakeError) else 'unavailable') + '\n')
    print('SOURCE MATCH ONLY;', receipt['rows_in_this_file'], 'rows in this file; manifest', receipt['manifest_sha256'],
          'batch', hashlib.sha256(raw).hexdigest())


if __name__ == '__main__':
    main()
