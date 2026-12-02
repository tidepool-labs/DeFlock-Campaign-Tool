"""Read back this attempt's unit rehearsals only. Never clears a gate or runs a unit."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys

from . import golive_evidence, golive_gate, rehearsal_receipt

DRIVERS = {
    '3': ('rehearse_arrival', ('render_units', 'write_stamp', 'consume', 'run_report', 'batch_two',
                              'coordination_quiet', 'arrival_after_coordination')),
    '18': ('rehearse_monitoring', ('render_units', 'healthy', 'stale_run', 'failed_outputs', 'recovered',
                                  'mail_poll_stale', 'mail_poll_recovered')),
}


def check(evidence, arrival, monitoring, engine, since, now):
    """Compare a bounded receipt snapshot to its latest validated rehearsal record.

    The caller supplies the independently pinned engine and the real beginning of
    this attempt. Matching unsigned local evidence does not establish attendance.
    """
    if not re.fullmatch('[a-f0-9]{40}', engine):
        raise ValueError('expected full engine pin')
    start = rehearsal_receipt._timestamp(since)
    rows = golive_evidence.load(evidence)
    for stage, path in [('3', arrival), ('18', monitoring)]:
        data = golive_gate._read_input(path)
        if data is None:
            raise ValueError(f'{stage}: receipt unreadable')
        receipt = json.loads(data.raw.decode('utf-8'), object_pairs_hook=golive_evidence._unique_object)
        ok, _ = rehearsal_receipt.qualify(receipt, now=now, target_engine=engine, max_age_days=7)
        module, steps = DRIVERS[stage]
        if (not ok or not receipt['qualified'] or receipt['result'] != 'pass' or receipt['codes']
                or receipt['module'] != module or receipt['stages'] != [stage]
                or tuple(step['name'] for step in receipt['steps']) != steps
                or any(not step['outputs'] for step in receipt['steps'])):
            raise ValueError(f'{stage}: not a complete matching rehearsal')
        row = golive_evidence.latest(rows, stage, 'rehearsal')
        if (row is None or row['actor'] != 'rehearsal' or row['result'] != 'pass' or row['codes']
                or row['engine'] != engine or row['source'] != dict(schema=rehearsal_receipt.SCHEMA,
                                                                    sha256=data.sha256, name=Path(path).name)):
            raise ValueError(f'{stage}: latest rehearsal does not match receipt')
        if not (start <= rehearsal_receipt._timestamp(receipt['started_at'])
                <= rehearsal_receipt._timestamp(receipt['finished_at'])
                <= rehearsal_receipt._timestamp(row['recorded_at']) <= now):
            raise ValueError(f'{stage}: outside attempt or inconsistent clocks')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ('evidence', 'arrival', 'monitoring', 'engine', 'since'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args(argv)
    try:
        check(**vars(args), now=datetime.now(timezone.utc))
    except (OSError, ValueError, RecursionError) as exc:
        print('NOT_MATCHED:', exc, file=sys.stderr)
        return 1
    print('REHEARSALS_MATCH 3 18')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
