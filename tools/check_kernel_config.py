#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Fail if Kconfig changes or drops a cumulative board requirement."""
import argparse
import re
from pathlib import Path


def settings(path):
    result = {}
    for line in path.read_text().splitlines():
        if match := re.fullmatch(r'(CONFIG_[A-Z0-9_]+)=(.+)', line):
            result[match[1]] = match[2]
        elif match := re.fullmatch(r'# (CONFIG_[A-Z0-9_]+) is not set', line):
            result[match[1]] = 'n'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fragment', type=Path)
    parser.add_argument('effective', type=Path)
    parser.add_argument('--override', type=Path)
    args = parser.parse_args()
    desired = settings(args.fragment)
    if args.override:
        desired.update(settings(args.override))
    actual = settings(args.effective)
    if not desired or not actual:
        parser.error('empty configuration')
    errors = False
    for key, value in desired.items():
        got = actual.get(key)
        if got == value or (value == 'n' and got is None):
            continue
        print(f'[FAIL] {key} expected {value}, effective {got or "absent"}')
        errors = True
    if not errors:
        print(f'[PASS] Resolved Kconfig: {len(desired)} mainline settings satisfied.')
    return errors


if __name__ == '__main__':
    raise SystemExit(main())
