#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Install the selected hardware event collector into a staged rootfs."""
import argparse
from pathlib import Path
import re
import shutil

ROOT = Path(__file__).resolve().parents[1]
# The collector itself is board userspace and lives in shared/; its OpenRC unit
# is supervision and lives in services/openrc, so both families can reuse the
# payload while each init system keeps its own service definition.
SHARED = ROOT / 'shared/rootfs'
SERVICES = ROOT / 'services/openrc'
FILES = {
    'etc/init.d/psyche-eventd': 0o755,
    'usr/local/sbin/psyche-eventd': 0o755,
    'usr/local/bin/psyche-events': 0o755,
}


def source(path):
    """Return the checkout path a rootfs file is installed from."""
    return (SERVICES if path.startswith('etc/init.d/') else SHARED) / path
SERVICE_LINK = 'etc/runlevels/default/psyche-eventd'
DEPTREE = 'var/cache/rc/deptree'


def install(root):
    root = root.resolve()
    destinations = [root / path for path in FILES]
    destinations.append(root / SERVICE_LINK)
    destinations.append(root / DEPTREE)
    for target in destinations:
        if not target.parent.resolve().is_relative_to(root):
            raise ValueError(f'destination escapes staged rootfs: {target}')
        if target.is_symlink() and target != root / SERVICE_LINK:
            raise ValueError(f'overlay destination is a symlink: {target}')
    for path, mode in FILES.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source(path), target)
        target.chmod(mode)
    link = root / SERVICE_LINK
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        raise ValueError(f'expected a service symlink: {link}')
    link.symlink_to('/etc/init.d/psyche-eventd')
    # The dependency cache is removed so openrc recomputes it; the escape and
    # symlink checks above cover every path component, so this unlink can only
    # ever remove a file inside the staged rootfs.
    deptree = root / DEPTREE
    if deptree.exists():
        deptree.unlink()


def audit(read):
    for path, mode in FILES.items():
        if read('cat', '/' + path) != source(path).read_bytes():
            raise ValueError(f'event logging payload mismatch: {path}')
        if not re.search(fr'Mode:\s+0{mode:o}\b'.encode(), read('stat', '/' + path)):
            raise ValueError(f'event logging permissions mismatch: {path}')
    if b'Fast link dest: "/etc/init.d/psyche-eventd"' not in read('stat', '/' + SERVICE_LINK):
        raise ValueError('event collector is not enabled')
    keyd = 'usr/local/sbin/psyche-keyd'
    if read('cat', '/' + keyd) != (SHARED / keyd).read_bytes():
        raise ValueError('hardware key event sender mismatch')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('rootfs', type=Path)
    args = parser.parse_args()
    if args.rootfs.is_symlink() or args.rootfs.resolve() == Path('/') or not (args.rootfs / 'etc/apk').is_dir():
        parser.error('expected an explicit staged rootfs containing etc/apk')
    install(args.rootfs)
