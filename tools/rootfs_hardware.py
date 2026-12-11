#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Validate and install hardware payloads staged at their runtime paths."""
import argparse
import os
import shutil
from pathlib import Path, PurePosixPath

from install_dpkg_desktop import rootfs_path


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

    def readlink(path):
        candidate = dest / path.lstrip('/')
        return candidate.readlink().as_posix() if candidate.is_symlink() else None

    for entry in entries:
        rel = entry.relative_to(source)
        try:
            parent = dest / rootfs_path('/' + rel.parent.as_posix(), readlink).lstrip('/')
            target = parent / rel.name
            if entry.is_dir():
                # Resolve absolute as well as relative directory links inside
                # the image root, never against the builder's filesystem.
                if target.is_symlink():
                    target = dest / rootfs_path('/' + rel.as_posix(), readlink).lstrip('/')
                    if not target.is_dir():
                        raise ValueError('Missing linked rootfs directory')
                target.mkdir(exist_ok=True)
            else:
                if target.is_symlink():
                    if str(rel) not in SENSOR_PROGRAMS:
                        raise ValueError('Unexpected rootfs file link')
                    # Replace a package SONAME link rather than its target.
                    target.unlink()
                # A configured base may already assign writable sensor state to
                # its service account. Refresh bytes without resetting that mode
                # or ownership; new payload files still use the safe defaults.
                writable_state = any(rel.is_relative_to(PurePosixPath(tree)) for tree in (
                    f'{SENSOR_SUBDIR}/persist', 'mnt/vendor/persist/sensors'))
                mode = (target.stat().st_mode & 0o777 if writable_state and target.is_file()
                        else 0o755 if str(rel) in SENSOR_PROGRAMS else 0o644)
                shutil.copyfile(entry, target)
                target.chmod(mode)
        except ValueError as exc:
            raise ValueError(f'Unsafe rootfs destination: {rel}') from exc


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
