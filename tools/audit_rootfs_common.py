#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Board contract shared by the systemd-family rootfs auditors.

Every image that boots this board must carry the same payload whatever packages
it is built from: the exact kernel modules, the composite gadget helper, the MTP
responder and its config, the board userspace from ``shared/``, the units that
supervise it, an enabled serial console, a locked root account and no OpenRC
leftovers. Only the package database and its first-boot story differ per family,
so those stay in the family auditor and everything else lives here.
"""
import re
import subprocess
from pathlib import Path

from verify_kernel_bundle import MODULES, file_digest, require
import distro_profile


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
DISPLAY_MANAGER_NAMES = ("sddm", "lightdm", "gdm", "gdm3")
DISPLAY_MANAGER_PATHS = (
    "/etc/systemd/system/display-manager.service",
    "/lib/systemd/system/display-manager.service",
    "/usr/lib/systemd/system/display-manager.service",
    *(f"{directory}/{name}.service"
      for directory in ("/etc/systemd/system", "/lib/systemd/system",
                        "/usr/lib/systemd/system")
      for name in DISPLAY_MANAGER_NAMES),
    *(f"{directory}/{target}.target.wants/{unit}.service"
      for directory in ("/etc/systemd/system", "/lib/systemd/system",
                        "/usr/lib/systemd/system")
      for target in ("graphical", "multi-user")
      for unit in ("display-manager", *DISPLAY_MANAGER_NAMES)),
)
DISPLAY_MANAGER_USERS = frozenset(("sddm", "lightdm", "gdm", "gdm3", "Debian-gdm"))


def console_profile_errors(desktop, present_paths, passwd_text):
    """Report graphical services or accounts that leaked into a console image."""
    if desktop != "console":
        return []
    errors = [f"display-manager path is present: {path}"
              for path in DISPLAY_MANAGER_PATHS if present_paths.get(path, False)]
    users = {line.partition(":")[0] for line in passwd_text.splitlines() if line}
    leaked = sorted(DISPLAY_MANAGER_USERS & users)
    if leaked:
        errors.append("display-manager daemon accounts are present: " + ", ".join(leaked))
    return errors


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


def resolve(image, path, limit=40):
    """Resolve parent and final symlinks using the image's root, not the host."""
    pending = path.split("/")
    parts = []
    followed = 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
            continue
        candidate = "/" + "/".join((*parts, part))
        target = link_target(image, candidate)
        if target is None:
            parts.append(part)
            continue
        followed += 1
        if followed > limit:
            return None
        if target.startswith("/"):
            parts = []
        pending = target.split("/") + pending
    resolved = "/" + "/".join(parts)
    return resolved if read_image(image, "stat", resolved, allow_missing=True) else None


def handoff_error(shell_mode, init_mode, init_path, busybox_present):
    """Why the initramfs cannot hand off to this image, or None when it can.

    The rootfs shell must execute, and /sbin/init must resolve to an executable.
    BusyBox utilities may coexist with systemd; only an init that actually points
    at BusyBox selects the BusyBox handoff branch.
    """
    if shell_mode is None or not shell_mode & 0o111:
        return "rootfs /bin/sh is missing or not executable"
    if init_path is None:
        return "rootfs /sbin/init does not resolve to a file"
    if not init_mode & 0o111:
        return f"rootfs init is not executable: {init_path}"
    if not busybox_present and init_path in ("/bin/busybox", "/usr/bin/busybox"):
        return "rootfs /sbin/init points at a missing /bin/busybox"
    return None


def require_handoff(image):
    """Check the rootfs against what the initramfs needs before switch_root."""
    shell_path = resolve(image, "/bin/sh")
    shell = stat_mode(image, shell_path, allow_missing=True) if shell_path else None
    init_path = resolve(image, "/sbin/init")
    init = stat_mode(image, init_path, allow_missing=True) if init_path else None
    busybox_path = resolve(image, '/bin/busybox')
    busybox = stat_mode(image, busybox_path, allow_missing=True) is not None if busybox_path else False
    error = handoff_error(shell[0] if shell else None, init[0] if init else 0,
                          init_path, busybox)
    require(error is None, error or "")


def require_enabled(image, unit, target="multi-user.target"):
    """Require the enablement link under the unit's installation target."""
    actual = link_target(image, f"/etc/systemd/system/{target}.wants/{unit}")
    require(actual == f"/etc/systemd/system/{unit}",
            f"Unit is not enabled: {unit} ({actual!r})")


def require_shared(image, relative, mode):
    require(read_image(image, "cat", f"/{relative}") == (SHARED / relative).read_bytes(),
            f"Board userspace differs from shared/: {relative}")
    actual = stat_mode(image, f"/{relative}")
    require(actual is not None, f"Missing board userspace file: /{relative}")
    require(actual[0] == mode and actual[1:] == (0, 0),
            f"Wrong mode or owner on /{relative}: {actual!r}")


def audit_console_profile(image, desktop):
    if desktop != "console":
        return
    present = {path: stat_mode(image, path, allow_missing=True) is not None
               for path in DISPLAY_MANAGER_PATHS}
    passwd = read_image(image, "cat", "/etc/passwd").decode("utf-8", "replace")
    errors = console_profile_errors(desktop, present, passwd)
    require(not errors, "Console profile violation: " + "; ".join(errors))


def audit_board(image, bundle, distro, containers, root_password_hash, desktop=None):
    """Check everything that does not depend on the package manager."""
    desktop = desktop or distro_profile.default_desktop(distro)
    distro_profile.validate_desktop(distro, desktop)
    audit_console_profile(image, desktop)
    release = (bundle / "kernel.release").read_text().strip()
    origin = bundle / "modules/lib/modules" / release

    require(read_image(image, "cat", "/etc/psyche-kernel-build-id").decode().strip() ==
            file_digest(bundle / "SHA256SUMS"), "Rootfs build ID differs from kernel bundle")
    require(read_image(image, "cat", "/etc/psyche-distro").decode().strip() == distro,
            f"Rootfs distribution label is not {distro}")

    # The initramfs decides whether this image can boot before it hands off, so
    # the same contract is checked here instead of on the device.
    require_handoff(image)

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
    require_shared(image, "usr/local/sbin/psyche-usb-gadget", 0o755)
    if desktop in ("kde", "gnome") and distro_profile.family(distro) == "debian":
        from install_dpkg_desktop import desktop_account, mtp_settings
        expected_mtp = mtp_settings(desktop_account()).encode()
        require(read_image(image, "cat", "/etc/umtprd/umtprd.conf") == expected_mtp,
                "MTP settings differ from the requested desktop account")
        require(stat_mode(image, "/etc/umtprd/umtprd.conf") == (0o644, 0, 0),
                "MTP settings mode/owner mismatch")
    else:
        require_shared(image, "etc/umtprd/umtprd.conf", 0o644)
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
        require_enabled(image, unit)
    for relative in BOARD_FILES:
        require_shared(image, relative, 0o755)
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
        require_enabled(image, unit)

    # The reboot preparation runs during shutdown, so its installation target
    # differs from the board daemons started at multi-user.target.
    reboot_unit = "psyche-reboot-prepare.service"
    require(read_image(image, "cat", f"/etc/systemd/system/{reboot_unit}") ==
            (ROOT / "services/systemd/etc/systemd/system" / reboot_unit).read_bytes(),
            "Orderly reboot preparation unit differs from services/systemd")
    require_enabled(image, reboot_unit, "reboot.target")

    # Serial terminals need serial-getty's terminal setup, rather than the
    # virtual-console reset and VT handling in getty@. Debian uses that template;
    # other family adapters retain their existing contract.
    serial = distro_profile.family(distro) == "debian"
    template = "serial-getty" if serial else "getty"
    require(link_target(image, f"/etc/systemd/system/getty.target.wants/{template}@ttyGS0.service")
            == f"/usr/lib/systemd/system/{template}@.service",
            f"Serial console unit {template}@ttyGS0.service is not enabled")
    if serial:
        require(stat_mode(image, "/usr/lib/systemd/system/serial-getty@.service") is not None,
                "Serial console template is missing")

    shadow = read_image(image, "cat", "/etc/shadow").decode().splitlines()
    root_line = next((line for line in shadow if line.startswith("root:")), "")
    field = root_line.split(":")[1] if root_line.count(":") >= 1 else ""
    if root_password_hash:
        require(field == root_password_hash,
                "Root shadow password differs from the requested hash")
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

    return {"release": release, "modules": len(MODULES)}
