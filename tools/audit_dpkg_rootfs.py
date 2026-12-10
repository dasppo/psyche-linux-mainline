#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Read back a Debian-family ext4 image without mounting or modifying it.

The board contract is the same one the Alpine auditor checks and lives in
``audit_rootfs_common``. What this auditor adds is the dpkg story: packages are
unpacked, never configured, so an image with unfinished packages must carry the
first-boot unit that finishes them on the device.
"""
import argparse
import sys
from pathlib import Path

import distro_profile
from audit_rootfs_common import ROOT, audit_board, read_image, require_enabled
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


def audit(image, bundle, distro, containers, root_password_hash, desktop=None):
    facts = audit_board(image, bundle, distro, containers, root_password_hash, desktop)
    status = parse_status(read_image(image, "cat", "/var/lib/dpkg/status").decode())
    require(status, "The image has no dpkg database")
    unfinished = [name for name, state in status
                  if state.split()[-1:] not in (["installed"],)]
    if unfinished:
        # Packages are unpacked, never configured: their maintainer scripts are
        # the target architecture. The first-boot unit finishes the job on the
        # device, so an image with unpacked packages must carry it.
        require_enabled(image, FIRST_BOOT)
        require(read_image(image, "cat", f"/etc/systemd/system/{FIRST_BOOT}") ==
                (ROOT / "services/systemd/etc/systemd/system" / FIRST_BOOT).read_bytes(),
                f"{FIRST_BOOT} differs from services/systemd")

    print(f"[PASS] {distro} rootfs: {facts['release']}, {facts['modules']} exact module payloads, "
          f"systemd units enabled, {len(status)} dpkg records"
          + (f", {len(unfinished)} pending first-boot configuration" if unfinished else "")
          + (", container engine enabled" if containers else ""))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("image")
    parser.add_argument("bundle")
    parser.add_argument("--distro", required=True, choices=sorted(distro_profile.DISTROS))
    parser.add_argument("--desktop")
    parser.add_argument("--containers", default="0", choices=("0", "1"))
    parser.add_argument("--root-password-hash", default="")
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
