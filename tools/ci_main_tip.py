#!/usr/bin/env python3
"""Does a 3.11 or 3.13 full leg of a main push still have to run? (AGE-4166)

Main pushes come in bursts and each one started fifteen full legs. Python 3.12 runs on every merge. A 3.11 or 3.13
leg whose commit is no longer main's newest when the leg starts leaves its tests to the newer commit's own run:
that run holds this commit's changes too, and the nightly run keeps all three Pythons.

The leg is skipped only when every fact is known: a first-attempt push run on main, a Python other than 3.12, and a
look-up that returned one full commit id different from this one. Anything else runs the tests, also an unreadable
remote. A re-run always runs: somebody asked for that commit.

What it costs: a break only 3.11 or 3.13 shows is found on the last merge of a burst, not on the one that caused it.
A leg skipped here ends green without having run a test; its notice says so and names the newer commit.

Usage (records.yml, after checkout): LEG_PYTHON=<matrix.python> python3 -B tools/ci_main_tip.py
Writes `superseded=true` to $GITHUB_OUTPUT when the leg is to be skipped, and nothing otherwise.
"""
import os
import re
import subprocess
import sys

COMMIT = re.compile(r'[0-9a-f]{40}')
MAIN = 'refs/heads/main'
EVERY_MERGE = '3.12'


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


def decide(env, look_up=newest_main):
    """-> (skip the leg, reason). The look-up is made only when everything else already allows a skip."""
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
    newest = look_up()
    if newest is None:
        return False, 'main could not be read'
    if newest == own:
        return False, 'this commit is the newest on main'
    return True, f'main moved on to {newest}'


def main():
    skip, reason = decide(os.environ)
    if not skip:
        print(f'The tests run: {reason}.')
        return 0
    python, own = os.environ['LEG_PYTHON'], os.environ['GITHUB_SHA']
    print(f'::notice title=Python {python} not run on this commit::{reason} before this leg started, so the tests of '
          f'{own} on Python {python} are left to that commit\'s own run. This job is green without having run a test.')
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as out:
        out.write('superseded=true\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
