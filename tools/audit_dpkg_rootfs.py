#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Read back a Debian-family ext4 image without mounting or modifying it.

The board contract is shared with the other systemd-family auditor. Graphical
profiles require a fully configured native package database and validate the
complete Wayland session contract. Console images may defer newly unpacked
packages to the target's first-boot configuration unit.
"""
import argparse
import os
import re
import sys
from pathlib import Path, PurePosixPath

import distro_profile
from audit_rootfs_common import (ROOT, audit_board, link_target, names, read_image,
                                 require_enabled, stat_mode)
from install_dpkg_containers import audit_containers
from install_dpkg_desktop import audit_desktop, desktop_account, rootfs_path
from verify_kernel_bundle import require


FIRST_BOOT = "psyche-dpkg-configure.service"


def parse_status(text):
    """Return [(package, status)] from a dpkg status file."""
    records = []
    for stanza in text.split("\n\n"):
        fields = {}
        for line in stanza.splitlines():
            if ": " in line and not line.startswith(" "):
                key, value = line.split(": ", 1)
                fields[key] = value
        if "Package" in fields:
            records.append((fields["Package"], fields.get("Status", "")))
    return records


class ImageTree:
    """Expose the same root-relative readers used by the staged desktop audit."""
    def __init__(self, image):
        self.image = image
        self.links = {}
        self.paths = {}

    def _link(self, path):
        if path not in self.links:
            self.links[path] = link_target(self.image, path)
        return self.links[path]

    def path(self, path):
        if path not in self.paths:
            self.paths[path] = rootfs_path(path, self._link)
        return self.paths[path]

    def read(self, path):
        return read_image(self.image, "cat", self.path(path), allow_missing=True)

    def stat(self, path):
        return stat_mode(self.image, self.path(path), allow_missing=True)

    def is_file(self, path):
        data = read_image(self.image, "stat", self.path(path), allow_missing=True)
        kind = re.search(rb"Type:\s+(\S+)", data) if data is not None else None
        return kind is not None and kind.group(1) == b"regular"

    def is_single_link_file(self, path):
        data = read_image(self.image, "stat", self.path(path), allow_missing=True)
        if data is None:
            return False
        kind = re.search(rb"Type:\s+(\S+)", data)
        links = re.search(rb"Links:\s+([0-9]+)", data)
        return (kind is not None and kind.group(1) == b"regular" and
                links is not None and int(links.group(1)) == 1)

    def link(self, path):
        parent = self.path(str(PurePosixPath(path).parent))
        return self._link(str(PurePosixPath(parent) / PurePosixPath(path).name))

    def children(self, path):
        resolved = self.path(path)
        data = read_image(self.image, "stat", resolved, allow_missing=True)
        require(data is not None, f"Missing inode during sensor audit: {path}")
        kind = re.search(rb"Type:\s+(\S+)", data)
        require(kind is not None, f"Cannot determine sensor inode type: {path}")
        if kind.group(1) == b"directory":
            return tuple(sorted(names(self.image, resolved)))
        links = re.search(rb"Links:\s+([0-9]+)", data)
        require(kind.group(1) == b"regular" and links is not None and int(links.group(1)) == 1,
                f"Sensor audit refuses special files or hardlinked regular files: {path}")
        return None


def audit(image, bundle, distro, containers, root_password_hash, desktop=None):
    desktop = desktop or distro_profile.default_desktop(distro)
    distro_profile.validate_desktop(distro, desktop)
    facts = audit_board(image, bundle, distro, containers, root_password_hash, desktop)
    status = parse_status(read_image(image, "cat", "/var/lib/dpkg/status").decode())
    require(status, "The image has no dpkg database")
    unfinished = [name for name, state in status
                  if state.split()[-1:] not in (["installed"], ["config-files"], ["not-installed"])]
    if desktop != "console":
        tree = ImageTree(image)
        audit_desktop(tree.read, tree.stat, tree.link, desktop_account(), root_password_hash,
                      tree.children, desktop=desktop, distro=distro)
    elif unfinished:
        require_enabled(image, FIRST_BOOT)
        require(read_image(image, "cat", f"/etc/systemd/system/{FIRST_BOOT}") ==
                (ROOT / "services/systemd/etc/systemd/system" / FIRST_BOOT).read_bytes(),
                f"{FIRST_BOOT} differs from services/systemd")

    if containers:
        tree = ImageTree(image)
        audit_containers(tree, tree.is_file, tree.is_single_link_file)

    print(f"[PASS] {distro} rootfs: {facts['release']}, {facts['modules']} exact module payloads, "
          f"systemd units enabled, {len(status)} dpkg records"
          + (", KDE Plasma Wayland configuration audited" if desktop == "kde" else "")
          + (", Ubuntu GNOME Wayland configuration audited" if desktop == "gnome" else "")
          + (f", {len(unfinished)} pending first-boot configuration" if unfinished else "")
          + (", container engine enabled" if containers else ""))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("image")
    parser.add_argument("bundle")
    parser.add_argument("--distro", required=True, choices=sorted(distro_profile.DISTROS))
    parser.add_argument("--desktop")
    parser.add_argument("--containers", default="0", choices=("0", "1"))
    parser.add_argument("--root-password-hash", default=os.environ.get("PSYCHE_ROOT_PASSWORD_HASH", ""),
                        help="Expected root hash; prefer PSYCHE_ROOT_PASSWORD_HASH to avoid process arguments")
    arguments = parser.parse_args(argv)
    try:
        audit(Path(arguments.image), Path(arguments.bundle), arguments.distro,
              arguments.containers == "1", arguments.root_password_hash, arguments.desktop)
    except (ValueError, OSError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
