#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Restore the package-declared SUID/SGID modes inside a staged rootfs.

Cross-architecture assembly installs aarch64 packages with ``apk add
--no-scripts`` while running as the unprivileged build user. apk then neither
applies the package ownership nor keeps the SUID/SGID bits recorded in the
package payload, so helpers such as ``dbus-daemon-launch-helper`` land as plain
root-owned files. The staging shell already normalises ownership with
``chown -R 0:0`` under fakeroot; this tool replays the special modes and groups
declared by the installed packages after that pass, so service activation,
authentication and session helpers stay usable on the target.
"""

import argparse
import os
import stat
from pathlib import Path
from typing import NamedTuple


class SpecialMode(NamedTuple):
    path: str
    mode: int
    owner: str
    group: str
    required: bool


SPECIAL_MODES = (
    # dbus-daemon drops to messagebus and needs this setuid-root helper to
    # autostart system services such as org.freedesktop.UPower.
    SpecialMode("usr/libexec/dbus-daemon-launch-helper", 0o4750, "root", "messagebus", True),
    # Polkit authentication for the desktop agent and for pkexec.
    SpecialMode("usr/bin/pkexec", 0o4755, "root", "root", True),
    SpecialMode("usr/lib/polkit-1/polkit-agent-helper-1", 0o4755, "root", "root", True),
    # PAM password checks performed for unprivileged callers.
    SpecialMode("usr/sbin/unix_chkpwd", 0o2755, "root", "shadow", True),
    # Account tools shipped by shadow when the profile installs it.
    SpecialMode("usr/bin/chage", 0o4755, "root", "root", False),
    SpecialMode("usr/bin/chfn", 0o4755, "root", "root", False),
    SpecialMode("usr/bin/chsh", 0o4755, "root", "root", False),
    SpecialMode("usr/bin/gpasswd", 0o4755, "root", "root", False),
    SpecialMode("usr/bin/passwd", 0o4755, "root", "root", False),
    # X11 wrapper used when a session falls back to Xorg, and the FUSE helper.
    SpecialMode("usr/libexec/Xorg.wrap", 0o4555, "root", "root", False),
    SpecialMode("usr/bin/fusermount3", 0o4755, "root", "root", False),
)


def account_ids(path):
    ids = {}
    for line in path.read_text().splitlines():
        fields = line.split(":")
        if len(fields) >= 3 and fields[0] and fields[2].isdigit():
            ids[fields[0]] = int(fields[2])
    return ids


def plan(root):
    """Return (spec, target, uid, gid) for every helper the rootfs carries."""
    users = account_ids(root / "etc/passwd")
    groups = account_ids(root / "etc/group")
    planned = []
    for spec in SPECIAL_MODES:
        target = root / spec.path
        if target.is_symlink() or not target.exists():
            # A missing optional helper means the profile does not install its
            # package; never chmod through a symlink such as a busybox applet.
            if spec.required:
                raise ValueError(f"Required helper is missing: /{spec.path}")
            continue
        if not target.is_file():
            raise ValueError(f"Helper is not a regular file: /{spec.path}")
        if not target.resolve().is_relative_to(root):
            raise ValueError(f"Helper escapes the staged rootfs: /{spec.path}")
        if spec.owner not in users:
            raise ValueError(f"Unknown owner {spec.owner!r} for /{spec.path}")
        if spec.group not in groups:
            raise ValueError(f"Unknown group {spec.group!r} for /{spec.path}")
        planned.append((spec, target, users[spec.owner], groups[spec.group]))
    return planned


def apply(target, mode, uid, gid):
    # chown first: a privileged chown clears the SUID/SGID bits on Linux.
    os.chown(target, uid, gid)
    os.chmod(target, mode)
    current = target.stat()
    actual = (current.st_uid, current.st_gid, stat.S_IMODE(current.st_mode))
    if actual != (uid, gid, mode):
        raise ValueError(
            f"Special mode is not effective: {target} has {actual[2]:04o} {actual[0]}:{actual[1]}, "
            f"expected {mode:04o} {uid}:{gid}")


def restore(root):
    planned = plan(root)
    for spec, target, uid, gid in planned:
        apply(target, spec.mode, uid, gid)
        print(f"[PASS] Special mode {spec.mode:04o} {spec.owner}:{spec.group} /{spec.path}")
    return planned


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rootfs", type=Path)
    arg = parser.parse_args().rootfs
    root = arg.resolve()
    if (arg.is_symlink() or root.name != "rootfs" or not root.parent.name.startswith(".rootfs.")
            or root.parent.stat().st_mode & 0o077 or not (root / "etc/apk").is_dir()):
        parser.error("expected a rootfs inside a protected staging directory")
    restore(root)
