#!/usr/bin/env python3
"""Does a 3.11 or 3.13 full leg of a main push still have to run? (AGE-4166)

Main pushes come in bursts: one pass of the merge driver merges several pull requests seconds apart, and each push
started fifteen full legs. Python 3.12 runs on every merge. A 3.11 or 3.13 leg whose commit was followed on main
within WINDOW seconds leaves its tests to the last commit of that burst: that commit holds this one's changes too,
its own legs run, and the nightly run keeps all three Pythons.

The first rule here skipped a leg whenever main had moved on by the time the leg started. The 3.13 legs start last,
11 to 44 minutes after the push, so in busy hours the last commit of a burst lost them to the next burst every time
(on the first three pushes with that rule, none ran 3.13). When main moved on is what counts, not when the leg started.

The leg is skipped only when every fact is known: a first-attempt push run on main, a Python other than 3.12, a
look-up that returned one full commit id different from this one, and the commit times of this commit and the next
one on main, at most WINDOW seconds apart. Anything else runs the tests, also an unreadable remote. A re-run always
runs: somebody asked for that commit.

What it costs: a break only 3.11 or 3.13 shows is found on the last merge of a burst, not on the one that caused it.
A leg skipped here ends green without having run a test; its notice says so and names the next commit.

Usage (records.yml, after checkout): LEG_PYTHON=<matrix.python> python3 -B tools/ci_main_tip.py
Writes `superseded=true` to $GITHUB_OUTPUT when the leg is to be skipped, and nothing otherwise.
"""
import os
import re
import subprocess
import sys
import tempfile
import time

COMMIT = re.compile(r'[0-9a-f]{40}')
MAIN = 'refs/heads/main'
EVERY_MERGE = '3.12'
# Of 75 main pushes in 24 hours (2026-12-13/14), 32 were followed within 30 s and none between 30 s and 10 minutes.
WINDOW = 120
# A leg that starts 3 s after its push would read main before the second merge of the same pass has landed.
SETTLE = 30
DEPTH = 40


def newest_main(remote='origin', run=subprocess.run):
    """-> the commit id of main on the remote, or None when the look-up did not return exactly that."""
    try:
        done = run(['git', 'ls-remote', remote, MAIN], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = done.stdout.splitlines()
    if done.returncode != 0 or len(lines) != 1:
        return None
    commit, _, ref = lines[0].partition('\t')
    return commit if ref == MAIN and COMMIT.fullmatch(commit) else None


def next_on_main(own, remote='origin', run=subprocess.run):
    """-> (the commit that followed `own` on main, seconds between their commit times), or None when not known.

    The newest DEPTH commits of main are read without their files into a throwaway repository: the checkout the tests
    run in keeps its one commit.
    """
    try:
        url = run(['git', 'remote', 'get-url', remote], capture_output=True, text=True, timeout=30)
        if url.returncode != 0 or not url.stdout.strip():
            return None
        with tempfile.TemporaryDirectory() as scratch:
            for argv in (['git', 'init', '--quiet', '--bare', scratch],
                         ['git', '-C', scratch, 'fetch', '--quiet', '--no-tags', f'--depth={DEPTH}', '--filter=tree:0',
                          url.stdout.strip(), MAIN],
                         ['git', '-C', scratch, 'log', '--first-parent', f'--max-count={DEPTH}', '--format=%H %ct %P',
                          'FETCH_HEAD']):
                done = run(argv, capture_output=True, text=True, timeout=60)
                if done.returncode != 0:
                    return None
    except (OSError, subprocess.SubprocessError):
        return None
    times, child = {}, None
    for line in done.stdout.splitlines():
        commit, stamp, *parents = line.split(' ')
        if not COMMIT.fullmatch(commit) or not stamp.isdigit():
            return None
        times[commit] = int(stamp)
        if parents[:1] == [own]:
            child = commit
    if child is None or own not in times:
        return None
    return child, times[child] - times[own]


def wait_for_a_second_merge(own, run=subprocess.run, now=time.time, sleep=time.sleep):
    """Sleep until `own` is SETTLE seconds old, at most SETTLE seconds; nothing when its time cannot be read."""
    try:
        done = run(['git', 'log', '-1', '--format=%ct', own], capture_output=True, text=True, timeout=30)
        wait = int(done.stdout.strip()) + SETTLE - now()
    except (OSError, subprocess.SubprocessError, ValueError):
        return
    if done.returncode == 0 and wait > 0:
        sleep(min(wait, SETTLE))


def decide(env, look_up=newest_main, following=next_on_main, settle=wait_for_a_second_merge):
    """-> (skip the leg, reason). Main is waited for and read only when everything else already allows a skip."""
    own = env.get('GITHUB_SHA') or ''
    python = env.get('LEG_PYTHON') or ''
    if env.get('GITHUB_EVENT_NAME') != 'push' or env.get('GITHUB_REF') != MAIN:
        return False, 'not a push to main'
    if env.get('GITHUB_RUN_ATTEMPT') != '1':
        return False, 'a re-run'
    if not re.fullmatch(r'3\.\d+', python) or python == EVERY_MERGE:
        return False, f'Python {python or "(not given)"} runs on every merge'
    if not COMMIT.fullmatch(own):
        return False, 'this commit is not known'
    settle(own)
    newest = look_up()
    if newest is None:
        return False, 'main could not be read'
    if newest == own:
        return False, 'this commit is the newest on main'
    after = following(own)
    if after is None:
        return False, 'main moved on, but when could not be read'
    child, seconds = after
    if not 0 <= seconds <= WINDOW:
        return False, f'main moved on {seconds} s after this commit, later than the {WINDOW} s of one burst'
    return True, f'main moved on to {child} {seconds} s after this commit'


def main():
    skip, reason = decide(os.environ)
    if not skip:
        print(f'The tests run: {reason}.')
        return 0
    python, own = os.environ['LEG_PYTHON'], os.environ['GITHUB_SHA']
    print(f'::notice title=Python {python} not run on this commit::{reason}, so the tests of {own} on Python {python} '
          'are left to the last commit of that burst. This job is green without having run a test.')
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as out:
        out.write('superseded=true\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
