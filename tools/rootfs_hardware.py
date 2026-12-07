#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Validate and install hardware payloads staged at their runtime paths."""
import argparse
import os
import shutil
from pathlib import Path, PurePosixPath


SENSOR_ROOT = 'usr/share/qcom/sm8250/xiaomi/psyche'
SENSOR_SUBDIR = f'{SENSOR_ROOT}/sensors'
PAS_ROOT = 'lib/firmware/qcom/sm8250/xiaomi/psyche'
ATH_ROOT = 'lib/firmware/ath11k/QCA6390/hw2.0'
CIRRUS_ROOT = 'lib/firmware/cirrus'
SENSOR_PROGRAMS = ('usr/bin/hexagonrpcd', 'usr/lib/libhexagonrpc.so.0.5', 'usr/lib/libssc.so.2')
PAS_FILES = tuple(f'{PAS_ROOT}/{name}.mbn' for name in ('adsp', 'slpi', 'a650_zap', 'venus'))
AUDIO_FILES = tuple(f'{CIRRUS_ROOT}/cs35l41-dsp1-spk-prot-xiaomi-psyche-{amp}.{ext}'
                    for amp in ('spk', 'rcv') for ext in ('bin', 'wmfw'))
REQUIRED_FILES = (*SENSOR_PROGRAMS, *PAS_FILES, *AUDIO_FILES,
                  f'{ATH_ROOT}/board.bin', f'{ATH_ROOT}/amss.bin', f'{ATH_ROOT}/m3.bin',
                  'lib/firmware/qcom/a650_sqe.fw', 'lib/firmware/qcom/a650_gmu.bin',
                  'lib/firmware/qcom/sdx55m/sbl1.mbn',
                  'lib/firmware/qca/htbtfw20.tlv', 'lib/firmware/qca/htnv20.bin',
                  f'{SENSOR_SUBDIR}/sns_reg.conf', f'{SENSOR_SUBDIR}/persist/registry/sns_reg_version')
REQUIRED_DIRS = (f'{SENSOR_SUBDIR}/config', f'{SENSOR_SUBDIR}/persist/registry/registry')
FILES = frozenset((*REQUIRED_FILES, *(f'{PAS_ROOT}/{name}.jsn' for name in ('adspr', 'adspua', 'slpir', 'slpius'))))
TREES = tuple(PurePosixPath(path) for path in (*REQUIRED_DIRS, 'vendor/etc/sensors', 'mnt/vendor/persist/sensors',
             'usr/local/share/psyche-audio-calib', 'usr/local/share/psyche-wifi-calib'))
ANCESTORS = {parent for path in (*map(PurePosixPath, FILES), *TREES) for parent in path.parents}


def scan(source):
    """List every entry below the hardware root without hiding scan failures.

    Path.rglob silently drops a subtree whose directory cannot be read, so an
    unreadable sensor directory could pass validation and produce an
    incomplete overlay. Walk with os.scandir so the error surfaces.
    """
    entries = []
    pending = [source]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as listing:
            children = sorted(listing, key=lambda child: child.name)
        for child in children:
            path = Path(child.path)
            if child.is_symlink():
                raise ValueError(f'Symlink not allowed in hardware root: {path.relative_to(source)}')
            entries.append(path)
            if child.is_dir(follow_symlinks=False):
                pending.append(path)
    return sorted(entries)


def check(source):
    if source.is_symlink() or not source.is_dir():
        raise ValueError('Hardware root must be a directory, not a symlink')
    entries = scan(source)
    for entry in entries:
        rel = entry.relative_to(source)
        subtree = any(rel.is_relative_to(tree) for tree in TREES)
        if entry.is_dir() and (subtree or rel in ANCESTORS):
            continue
        if entry.is_file() and (str(rel) in FILES or (subtree and rel not in TREES)):
            continue
        raise ValueError(f'Unexpected path in hardware root: {rel}')
    for name in REQUIRED_FILES:
        entry = source / name
        if not entry.is_file() or not entry.stat().st_size:
            raise ValueError(f'Missing or empty hardware payload: {name}')
    for name in REQUIRED_DIRS:
        if not (source / name).is_dir() or not any((source / name).iterdir()):
            raise ValueError(f'Missing or empty sensor directory: {name}')
    return entries


def install(source, dest):
    entries = check(source)
    if not dest.is_dir() or dest.is_symlink():
        raise ValueError('Expected a rootfs staging directory')
    dest = dest.resolve()
    for entry in entries:
        rel = entry.relative_to(source)
        target = dest / rel
        if not target.parent.resolve().is_relative_to(dest):
            raise ValueError(f'Unsafe rootfs destination: {rel}')
        if target.is_symlink():
            if not entry.is_file() or str(rel) not in SENSOR_PROGRAMS:
                raise ValueError(f'Unsafe rootfs destination: {rel}')
            # A package may install a SONAME symlink. Never follow it when overriding the payload.
            target.unlink()
        if entry.is_dir():
            target.mkdir(exist_ok=True)
        else:
            shutil.copyfile(entry, target)
            target.chmod(0o755 if str(rel) in SENSOR_PROGRAMS else 0o644)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('list', 'check', 'install'))
    parser.add_argument('source', nargs='?', type=Path)
    parser.add_argument('dest', nargs='?', type=Path)
    args = parser.parse_args()
    try:
        if args.command == 'list':
            print(*REQUIRED_FILES, *(name + '/' for name in REQUIRED_DIRS), sep='\n')
        elif args.command == 'check' and args.source is not None and args.dest is None:
            check(args.source)
        elif args.command == 'install' and args.source is not None and args.dest is not None:
            install(args.source, args.dest)
        else:
            parser.error('use list, check SOURCE, or install SOURCE DEST')
    except (OSError, ValueError) as exc:
        parser.exit(1, f'[FAIL] {exc}\n')


if __name__ == '__main__':
    main()
