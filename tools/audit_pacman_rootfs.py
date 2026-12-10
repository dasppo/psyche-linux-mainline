#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Read back an Arch-family ext4 image without mounting or modifying it.

The board contract is shared with the other systemd images and lives in
``audit_rootfs_common``. What this auditor adds is the pacman story: the local
database must describe every package the assembler unpacked, and no unfinished
transaction may be left behind.
"""
import argparse
import sys
from pathlib import Path

import distro_profile
from audit_rootfs_common import audit_board, names, read_image
from pacman_closure import parse_sections
from verify_kernel_bundle import require


LOCAL = "/var/lib/pacman/local"


def parse_local_entry(entry, text):
    """Return (name, version) for one local-database directory and its desc."""
    sections = parse_sections(text)
    name = (sections.get("NAME") or [""])[0]
    version = (sections.get("VERSION") or [""])[0]
    require(name and version, f"Local database entry is incomplete: {entry}")
    require(entry == f"{name}-{version}",
            f"Local database directory does not match its record: {entry}")
    return name, version


def local_database(image):
    """Return {package: version} from the image's pacman local database."""
    records = {}
    for entry in sorted(names(image, LOCAL)):
        if entry == "ALPM_DB_VERSION":
            continue
        text = read_image(image, "cat", f"{LOCAL}/{entry}/desc", allow_missing=True)
        require(text is not None, f"Local database entry has no desc: {entry}")
        name, version = parse_local_entry(entry, text.decode("utf-8", "replace"))
        records[name] = version
    return records


def audit(image, bundle, distro, containers, root_password_hash, required=(), desktop=None):
    facts = audit_board(image, bundle, distro, containers, root_password_hash, desktop)
    records = local_database(image)
    require(records, "The image has no pacman local database")
    missing = [name for name in required if name not in records]
    require(not missing, "Unpacked packages are absent from the local database: "
            + ", ".join(sorted(missing)))
    require(read_image(image, "cat", f"{LOCAL}/db.lck", allow_missing=True) is None,
            "A pacman transaction lock is left in the image")

    print(f"[PASS] {distro} rootfs: {facts['release']}, {facts['modules']} exact module payloads, "
          f"systemd units enabled, {len(records)} pacman records"
          + (", container engine enabled" if containers else ""))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("image")
    parser.add_argument("bundle")
    parser.add_argument("--distro", required=True, choices=sorted(distro_profile.DISTROS))
    parser.add_argument("--desktop")
    parser.add_argument("--containers", default="0", choices=("0", "1"))
    parser.add_argument("--root-password-hash", default="")
    parser.add_argument("--require", action="append", default=[],
                        help="package that must be in the local database; repeatable")
    arguments = parser.parse_args(argv)
    try:
        audit(Path(arguments.image), Path(arguments.bundle), arguments.distro,
              arguments.containers == "1", arguments.root_password_hash,
              arguments.require, arguments.desktop)
    except (ValueError, OSError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
