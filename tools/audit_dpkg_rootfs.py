#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Read back a Debian-family ext4 image without mounting or modifying it.

The board contract is the same one the Alpine auditor checks: the exact kernel
module payload, the composite gadget helper, the MTP responder and its config,
and a locked root account. What differs is the supervision model, so this
auditor checks systemd units and their enablement symlinks instead of OpenRC
runlevels, and it refuses Alpine leftovers rather than tolerating them.
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

import distro_profile
from verify_kernel_bundle import MODULES, file_digest, require


ROOT = Path(__file__).resolve().parents[1]
SHARED = ROOT / "shared/rootfs"
UNITS = ("psyche-usb-prepare.service", "umtprd.service", "psyche-usb-bind.service")
# Board userspace installed from shared/: the same payload the Alpine image
# carries, supervised here by units instead of OpenRC scripts.
BOARD_FILES = ("usr/local/sbin/psyche-keyd", "usr/local/sbin/psyche-session-switch",
               "usr/local/sbin/psyche-charge-guard", "usr/local/sbin/psyche-eventd",
               "usr/local/sbin/psyche-boot-success", "usr/local/sbin/reboot-bootloader",
               "usr/local/bin/psyche-events")
BOARD_UNITS = ("psyche-eventd.service", "psyche-keyd.service",
               "psyche-charge-guard.service", "psyche-boot-success.service")
FIRST_BOOT = "psyche-dpkg-configure.service"


def read_image(image, operation, path, allow_missing=False):
    """Run one debugfs command and return its stdout bytes."""
    result = subprocess.run(["debugfs", "-R", f"{operation} {path}", str(image)],
                            check=True, capture_output=True)
    diagnostics = result.stderr.splitlines()[1:]
    if allow_missing and diagnostics and b"File not found by ext2_lookup" in diagnostics[-1]:
        return None
    require(not diagnostics, f"debugfs {operation} failed for {path}: {diagnostics!r}")
    return result.stdout


def names(image, path):
    entries = [line.split(b"/")[5].decode()
               for line in read_image(image, "ls -p", path).splitlines() if line]
    return set(entries) - {".", ".."}


def stat_mode(image, path, allow_missing=False):
    """Return (mode, uid, gid) for a path, or None when it is absent."""
    output = read_image(image, "stat", path, allow_missing=allow_missing)
    if output is None:
        require(allow_missing, f"Missing path: {path}")
        return None
    header = next((line for line in output.splitlines() if line.startswith(b"Inode:")), b"")
    owner = next((line for line in output.splitlines() if line.startswith(b"User:")), b"")
    mode = re.search(rb"Mode:\s+0?([0-7]+)", header)
    ids = re.search(rb"User:\s+([0-9]+)\s+Group:\s+([0-9]+)", owner)
    require(mode is not None and ids is not None, f"cannot read stat for {path}")
    return int(mode.group(1), 8), int(ids.group(1)), int(ids.group(2))


def link_target(image, path):
    """Return the target of a symlink, or None when the path is not one."""
    output = read_image(image, "stat", path, allow_missing=True)
    if output is None:
        return None
    match = re.search(rb"Fast link dest:\s*(.+)", output)
    # debugfs quotes a target that contains a path separator.
    return match.group(1).decode().strip().strip('"') if match else None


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


def audit(image, bundle, distro, containers, root_password_hash):
    release = (bundle / "kernel.release").read_text().strip()
    origin = bundle / "modules/lib/modules" / release

    require(read_image(image, "cat", "/etc/psyche-kernel-build-id").decode().strip() ==
            file_digest(bundle / "SHA256SUMS"), "Rootfs build ID differs from kernel bundle")
    require(read_image(image, "cat", "/etc/psyche-distro").decode().strip() == distro,
            f"Rootfs distribution label is not {distro}")

    modules = f"/lib/modules/{release}"
    require(names(image, "/lib/modules") == {release}, "Unexpected rootfs module release directories")
    require(read_image(image, "cat", f"{modules}/modules.dep") ==
            (origin / "modules.dep").read_bytes(), "Module dependency index mismatch")
    require(not ({"build", "source"} & names(image, modules)),
            "Host paths present in the module tree")
    for path in MODULES:
        require(read_image(image, "cat", f"{modules}/kernel/{path}") ==
                (origin / "kernel" / path).read_bytes(),
                f"Module bytes differ from kernel bundle: {path}")

    # The gadget helper and the MTP responder are the reason this image exists;
    # a missing or non-executable copy is a contract failure, not a warning.
    for relative, mode in (("usr/local/sbin/psyche-usb-gadget", 0o755),
                           ("etc/umtprd/umtprd.conf", 0o644)):
        source = SHARED / relative
        require(read_image(image, "cat", f"/{relative}") == source.read_bytes(),
                f"Board userspace differs from shared/: {relative}")
        actual = stat_mode(image, f"/{relative}")
        require(actual is not None, f"Missing board userspace file: /{relative}")
        require(actual[0] == mode and actual[1:] == (0, 0),
                f"Wrong mode or owner on /{relative}: {actual!r}")
    responder = stat_mode(image, "/usr/bin/umtprd")
    require(responder is not None, "MTP responder is missing: /usr/bin/umtprd")
    require(responder[0] == 0o755 and responder[1:] == (0, 0),
            f"Wrong mode or owner on /usr/bin/umtprd: {responder!r}")

    # One supervision model: the systemd units replace the OpenRC script, and an
    # image that carries both would run the gadget twice.
    require(stat_mode(image, "/etc/init.d/psyche-usb", allow_missing=True) is None,
            "OpenRC gadget service is present in a systemd image")
    require(stat_mode(image, "/etc/runlevels", allow_missing=True) is None,
            "OpenRC runlevels are present in a systemd image")
    for unit in UNITS:
        require(read_image(image, "cat", f"/etc/systemd/system/{unit}") ==
                (ROOT / "services/systemd/etc/systemd/system" / unit).read_bytes(),
                f"Unit differs from services/systemd: {unit}")
        target = link_target(image, f"/etc/systemd/system/multi-user.target.wants/{unit}")
        require(target == f"/etc/systemd/system/{unit}",
                f"Unit is not enabled: {unit} ({target!r})")
    for relative in BOARD_FILES:
        require(read_image(image, "cat", f"/{relative}") ==
                (SHARED / relative).read_bytes(),
                f"Board userspace differs from shared/: {relative}")
        actual = stat_mode(image, f"/{relative}")
        require(actual is not None and actual[0] == 0o755 and actual[1:] == (0, 0),
                f"Wrong mode or owner on /{relative}: {actual!r}")
    require(read_image(image, "cat", "/etc/psyche-keyd.conf") ==
            (SHARED / "etc/psyche-keyd.conf").read_bytes(),
            "Hardware key policy differs from shared/")
    require(read_image(image, "cat", "/usr/local/lib/psyche/qcom_boot_success.py") ==
            (ROOT / "tools/qcom_boot_success.py").read_bytes(),
            "Boot-success helper differs from tools/")
    for unit in BOARD_UNITS:
        require(read_image(image, "cat", f"/etc/systemd/system/{unit}") ==
                (ROOT / "services/systemd/etc/systemd/system" / unit).read_bytes(),
                f"Unit differs from services/systemd: {unit}")
        target = link_target(image, f"/etc/systemd/system/multi-user.target.wants/{unit}")
        require(target == f"/etc/systemd/system/{unit}",
                f"Board unit is not enabled: {unit} ({target!r})")

    # systemd's own getty template is the serial console on this family: it
    # starts when the gadget creates the tty, so no wrapper process is needed.
    require(link_target(image, "/etc/systemd/system/getty.target.wants/getty@ttyGS0.service")
            == "/usr/lib/systemd/system/getty@.service",
            "Serial console unit getty@ttyGS0.service is not enabled")

    status = parse_status(read_image(image, "cat", "/var/lib/dpkg/status").decode())
    require(status, "The image has no dpkg database")
    unfinished = [name for name, state in status
                  if state.split()[-1:] not in (["installed"],)]
    if unfinished:
        # Packages are unpacked, never configured: their maintainer scripts are
        # the target architecture. The first-boot unit finishes the job on the
        # device, so an image with unpacked packages must carry it.
        target = link_target(image, f"/etc/systemd/system/multi-user.target.wants/{FIRST_BOOT}")
        require(target == f"/etc/systemd/system/{FIRST_BOOT}",
                f"{len(unfinished)} unpacked package(s) but {FIRST_BOOT} is not enabled")
        require(read_image(image, "cat", f"/etc/systemd/system/{FIRST_BOOT}") ==
                (ROOT / "services/systemd/etc/systemd/system" / FIRST_BOOT).read_bytes(),
                f"{FIRST_BOOT} differs from services/systemd")

    shadow = read_image(image, "cat", "/etc/shadow").decode().splitlines()
    root_line = next((line for line in shadow if line.startswith("root:")), "")
    field = root_line.split(":")[1] if root_line.count(":") >= 1 else ""
    if root_password_hash:
        require(field not in ("", "*", "!", "!!"),
                "A root password hash was requested but /etc/shadow keeps root locked")
    else:
        require(field in ("*", "!", "!!"),
                "Root is unlocked without a supplied password hash")
    require(stat_mode(image, "/root/.ssh/authorized_keys") is not None,
            "Authorized keys are missing for the key-only console policy")

    daemon = stat_mode(image, "/etc/docker/daemon.json", allow_missing=True)
    if containers:
        require(read_image(image, "cat", "/etc/docker/daemon.json") ==
                (SHARED / "etc/docker/daemon.json").read_bytes(),
                "Container daemon configuration differs from shared/")
        require(link_target(image, "/etc/systemd/system/multi-user.target.wants/docker.service")
                == "/usr/lib/systemd/system/docker.service",
                "Container engine unit is not enabled")
    else:
        require(daemon is None, "Container configuration is present with containers disabled")

    print(f"[PASS] {distro} rootfs: {release}, {len(MODULES)} exact module payloads, "
          f"systemd units enabled, {len(status)} dpkg records"
          + (f", {len(unfinished)} pending first-boot configuration" if unfinished else "")
          + (", container engine enabled" if containers else ""))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("image")
    parser.add_argument("bundle")
    parser.add_argument("--distro", required=True, choices=sorted(distro_profile.DISTROS))
    parser.add_argument("--containers", default="0", choices=("0", "1"))
    parser.add_argument("--root-password-hash", default="")
    arguments = parser.parse_args(argv)
    try:
        audit(Path(arguments.image), Path(arguments.bundle), arguments.distro,
              arguments.containers == "1", arguments.root_password_hash)
    except (ValueError, OSError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
