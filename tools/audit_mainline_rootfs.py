#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Read back the cumulative ext4 image without mounting or modifying it."""
import argparse
import json
import os
import re
import subprocess
from pathlib import Path
import audit_rootfs_common
import desktop_profile
import install_event_logging
from install_modem_quarantine import AUTOSTART
from rootfs_hardware import AUDIO_FILES, PAS_FILES, SENSOR_PROGRAMS, SENSOR_ROOT
from verify_kernel_bundle import MODULES, file_digest, require


ROOT = Path(__file__).resolve().parents[1]
ROOTFS_PATH = "/nura/psyche/psyche-rootfs.img"
AUDIO_PACKAGES = {
    "alsa-utils", "alsa-ucm-conf", "alsa-lib", "pipewire", "wireplumber",
    "pipewire-alsa", "pipewire-pulse", "pipewire-spa-bluez",
}


def libcamera_overlay_files(libcamera_overlay):
    """Return the regular files of a libcamera overlay.

    A symlinked directory is invisible to ``rglob`` recursion and would drop
    out of a ``p.is_file()`` filter, which once let an overlay with a linked
    IPA directory verify an image that had no IPA module installed.
    """
    overlay = Path(libcamera_overlay)
    usr = overlay / "usr"
    if usr.is_symlink():
        raise ValueError(f"libcamera overlay usr directory is a symlink: {usr}")
    if not usr.is_dir():
        raise ValueError(f"missing libcamera overlay usr directory: {usr}")
    files = []
    for path in sorted(usr.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"libcamera overlay contains symlink: {path}")
        if path.is_file():
            files.append(path)
    return files


POWERDEVILRC = "nura_pmaports/rootfs/desktops/kde/powerdevilrc"
POWER_PROFILES = ("AC", "Battery", "LowBattery")
POWERDEVIL_REQUIRED = {
    ("Display", "DimDisplayWhenIdle"): "false",
    ("Display", "TurnOffDisplayWhenIdle"): "true",
    ("Display", "TurnOffDisplayIdleTimeoutSec"): "300",
    ("Display", "LockBeforeTurnOffDisplay"): "false",
    ("SuspendAndShutdown", "AutoSuspendAction"): "0",
    ("SuspendAndShutdown", "PowerButtonAction"): "0",
}


def parse_powerdevilrc(text):
    """Parse KConfig profile groups into {(profile, group): {key: value}}."""
    groups = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        header = re.fullmatch(r"\[([^\[\]]+)\]\[([^\[\]]+)\]", line)
        if header:
            current = groups.setdefault((header.group(1), header.group(2)), {})
            continue
        if current is not None and "=" in line:
            key, _, value = line.partition("=")
            current[key.strip()] = value.strip()
    return groups


def powerdevil_errors(installed):
    """Compare an installed KConfig file with the verified overlay.

    Compare every power profile with the five-minute display timeout and
    disabled suspend/lock policy; a matching value in another profile does
    not satisfy the requirement.
    """
    expected = parse_powerdevilrc((ROOT / POWERDEVILRC).read_text(encoding="utf-8"))
    actual = parse_powerdevilrc(installed)
    errors = []
    for (profile, group), expected_values in expected.items():
        if (profile, group) not in actual:
            errors.append(f"missing group [{profile}][{group}]")
            continue
        for key, value in expected_values.items():
            if actual[(profile, group)].get(key) != value:
                errors.append(f"[{profile}][{group}] {key}="
                              f"{actual[(profile, group)].get(key, '<missing>')} instead of {value}")
        for key in actual[(profile, group)]:
            if key not in expected_values:
                errors.append(f"[{profile}][{group}] unexpected setting {key}")
    for profile, group in actual:
        if (profile, group) not in expected:
            errors.append(f"unexpected group [{profile}][{group}]")
    for profile in POWER_PROFILES:
        for (group, key), value in POWERDEVIL_REQUIRED.items():
            if actual.get((profile, group), {}).get(key) != value:
                errors.append(f"[{profile}][{group}] {key} must stay {value}")
    return errors


def require_libcamera_ipas(expected_ipas):
    require("ipa_soft_simple.so" in expected_ipas,
            "libcamera overlay does not provide ipa_soft_simple.so")


def special_mode_matches(output, mode, owner=None):
    """Read only unique stat metadata lines, never a symlink's target text."""
    lines = output.splitlines()
    headers = [line for line in lines if line.startswith(b"Inode:")]
    owners = [line for line in lines if line.startswith(b"User:")]
    if len(headers) != 1 or not lines or headers[0] != lines[0] or len(owners) != 1:
        return False
    # debugfs 1.47 prints 04755/02755; older output may omit the leading 0.
    header = re.fullmatch(rb"Inode:\s+[0-9]+\s+Type:\s+regular\s+Mode:\s+0?" +
                          mode.encode() + rb"\s+Flags:\s+0x[0-9a-fA-F]+", headers[0])
    ownership = re.fullmatch(rb"User:\s+([0-9]+)\s+Group:\s+([0-9]+)"
                             rb"(?:\s+Project:\s+[0-9]+)?\s+Size:\s+[0-9]+", owners[0])
    if header is None or ownership is None:
        return False
    return owner is None or tuple(int(value) for value in ownership.groups()) == owner


def audit_special_modes(read):
    """Check helper modes in debugfs output with or without an octal prefix."""
    launch_helper = read("stat", "/usr/libexec/dbus-daemon-launch-helper")
    require(special_mode_matches(launch_helper, "4750", owner=(0, 101)),
            "D-Bus launch helper is not setuid root:messagebus")
    for helper, mode in (("/usr/bin/pkexec", "4755"),
                         ("/usr/lib/polkit-1/polkit-agent-helper-1", "4755"),
                         ("/usr/sbin/unix_chkpwd", "2755")):
        require(special_mode_matches(read("stat", helper), mode),
                f"Package-declared special mode is missing: {helper}")


def audit(image, bundle, hardware):
    release = (bundle / "kernel.release").read_text().strip()

    def read(operation, path, allow_missing=False):
        result = subprocess.run(["debugfs", "-R", f"{operation} {path}", str(image)],
                                check=True, capture_output=True)
        # debugfs returns zero even when an inode lookup fails.
        diagnostics = result.stderr.splitlines()[1:]
        if allow_missing and diagnostics and b"File not found by ext2_lookup" in diagnostics[-1]:
            return None
        require(not diagnostics, f"debugfs {operation} failed for {path}: {diagnostics!r}")
        return result.stdout

    # The initramfs boots this image only through /bin/sh and a BusyBox init
    # equality test, so audit exactly that pair here rather than on the device.
    audit_rootfs_common.require_handoff(image)

    def names(path):
        entries = [line.split(b"/")[5].decode() for line in read("ls -p", path).splitlines() if line]
        return set(entries) - {".", ".."}

    modules = f"/lib/modules/{release}"
    origin = bundle / "modules/lib/modules" / release
    require(names("/lib/modules") == {release}, "Unexpected rootfs module release directories")
    require(read("cat", "/etc/psyche-kernel-build-id").decode().strip() == file_digest(bundle / "SHA256SUMS"),
            "Rootfs build ID differs from kernel bundle")
    require(read("cat", f"{modules}/modules.dep") == (origin / "modules.dep").read_bytes(), "Module dependency index mismatch")
    require(not ({"build", "source"} & names(modules)), "Host paths present in the module tree")
    for path in MODULES:
        payload = read("cat", f"{modules}/kernel/{path}")
        require(payload == (origin / "kernel" / path).read_bytes(), f"Module bytes differ from kernel bundle: {path}")

    install_event_logging.audit(read)

    require(read("cat", "/etc/psyche-keyd.conf") ==
            (ROOT / "shared/rootfs/etc/psyche-keyd.conf").read_bytes(),
            "Hardware key and backlight policy differs from shared/")
    for key_daemon in ("/usr/local/sbin/psyche-keyd", "/etc/init.d/psyche-keyd"):
        source = (ROOT / "services/openrc" if key_daemon.startswith("/etc/init.d/")
                  else ROOT / "shared/rootfs")
        require(read("cat", key_daemon) ==
                (source / key_daemon.lstrip("/")).read_bytes(),
                f"Key daemon differs from its source: {key_daemon}")
        require(re.search(rb"Mode:\s+0755\b", read("stat", key_daemon)),
                f"Key daemon is not executable: {key_daemon}")
    require("psyche-keyd" in names("/etc/runlevels/default"), "Key daemon is not enabled")

    for charge_guard in ("/usr/local/sbin/psyche-charge-guard", "/etc/init.d/psyche-charge-guard"):
        source = (ROOT / "services/openrc" if charge_guard.startswith("/etc/init.d/")
                  else ROOT / "shared/rootfs")
        require(read("cat", charge_guard) ==
                (source / charge_guard.lstrip("/")).read_bytes(),
                f"Charge guard differs from its source: {charge_guard}")
        require(re.search(rb"Mode:\s+0755\b", read("stat", charge_guard)),
                f"Charge guard is not executable: {charge_guard}")
    require("psyche-charge-guard" in names("/etc/runlevels/default"),
            "Charge guard is not enabled")

    usb_files = {
        "/usr/local/sbin/psyche-usb-gadget":
            (ROOT / "shared/rootfs/usr/local/sbin/psyche-usb-gadget", b"0755"),
        "/usr/local/sbin/psyche-serial-console":
            (ROOT / "shared/rootfs/usr/local/sbin/psyche-serial-console", b"0755"),
        "/etc/init.d/psyche-usb":
            (ROOT / "services/openrc/etc/init.d/psyche-usb", b"0755"),
        "/etc/umtprd/umtprd.conf":
            (ROOT / "shared/rootfs/etc/umtprd/umtprd.conf", b"0644"),
    }
    for installed, (source, mode) in usb_files.items():
        require(read("cat", installed) == source.read_bytes(),
                f"USB gadget file differs from its overlay: {installed}")
        require(re.search(rb"Mode:\s+" + mode + rb"\b", read("stat", installed)),
                f"USB gadget file has incorrect permissions: {installed}")
    require("psyche-usb" in names("/etc/runlevels/default"),
            "Composite USB gadget service is not enabled")
    # The Alpine package installs the responder as /bin/umtprd, a source build
    # as /usr/bin/umtprd, and a merged-/usr image exposes both names. The
    # service resolves them in that order, so one of them has to exist.
    responder = []
    for path in ("/usr/bin/umtprd", "/bin/umtprd"):
        entry = read("stat", path, allow_missing=True)
        if entry and re.search(rb"Mode:\s+0755\b", entry):
            responder.append(path)
    require(responder,
            "MTP responder is missing: neither /usr/bin/umtprd nor /bin/umtprd is installed")
    usb_conf = read("cat", "/etc/umtprd/umtprd.conf")
    require(b"usb_functionfs_mode 0x1" in usb_conf,
            "MTP responder is not configured for FunctionFS mode")
    # The gadget survives a cable disconnect, so the responder must as well.
    require(b"loop_on_disconnect 1" in usb_conf,
            "MTP responder would exit on the first cable disconnect")
    for storage in (b'storage "/home/psyche/MTP"', b'storage "/home/psyche/Pictures"'):
        require(storage in usb_conf, f"MTP storage is not declared: {storage.decode()}")
    for storage in ("/home/psyche/MTP", "/home/psyche/Pictures"):
        storage_stat = read("stat", storage)
        require(re.search(rb"User:\s+1000\s+Group:\s+1000\b", storage_stat) and
                re.search(rb"Mode:\s+0755\b", storage_stat),
                f"MTP storage is not owned by the desktop user: {storage}")
    root_shadow = next((line.split(":") for line in
                        read("cat", "/etc/shadow").decode().splitlines()
                        if line.startswith("root:")), None)
    require(root_shadow is not None, "Root shadow entry is missing")
    console_hash = os.environ.get("PSYCHE_ROOT_PASSWORD_HASH")
    if console_hash:
        require(root_shadow[1] == console_hash,
                "Root console password differs from the build input")
    else:
        # The console gettys are reachable over USB, so an image that ships a
        # password nobody asked for is a defect, not a convenience.
        require(root_shadow[1] in ("!", "*", "!!"),
                "Root password is set without PSYCHE_ROOT_PASSWORD_HASH")

    # Container runtime. The engine package comes from the APK cache, so this
    # checks the configuration and the data root the image ships, plus the
    # daemon registration that PSYCHE_CONTAINERS=1 promises.
    containers = os.environ.get("PSYCHE_CONTAINERS", "0")
    require(containers in ("0", "1"), "PSYCHE_CONTAINERS must be 0 or 1")
    if containers == "1":
        container_files = {
            "/etc/docker/daemon.json":
                (ROOT / "shared/rootfs/etc/docker/daemon.json", b"0644"),
            "/etc/conf.d/docker":
                (ROOT / "nura_pmaports/rootfs/containers/etc/conf.d/docker", b"0644"),
            "/usr/local/sbin/psyche-containers-check":
                (ROOT / "nura_pmaports/rootfs/containers/usr/local/sbin/"
                        "psyche-containers-check", b"0755"),
            "/etc/local.d/containers.start":
                (ROOT / "nura_pmaports/rootfs/containers/etc/local.d/containers.start", b"0755"),
        }
        for installed, (source, mode) in container_files.items():
            require(read("cat", installed) == source.read_bytes(),
                    f"Container file differs from its overlay: {installed}")
            require(re.search(rb"Mode:\s+" + mode + rb"\b", read("stat", installed)),
                    f"Container file has incorrect permissions: {installed}")
        data_root = read("stat", "/var/lib/docker")
        require(re.search(rb"User:\s+0\s+Group:\s+0\b", data_root) and
                re.search(rb"Mode:\s+0710\b", data_root),
                "Docker data root is not root-owned mode 0710")
        require("docker" in names("/etc/runlevels/default"),
                "Container engine is not enabled although PSYCHE_CONTAINERS=1")
        daemon = read("cat", "/etc/docker/daemon.json")
        require(b'"storage-driver": "overlay2"' in daemon and
                b'"data-root": "/var/lib/docker"' in daemon,
                "Docker daemon configuration does not match the kernel support")
        # Pinning a cgroup driver would break every distribution whose init
        # system differs from the one this image was built for.
        require(b"cgroupdriver" not in daemon,
                "Docker daemon configuration pins a cgroup driver")
    else:
        require(read("stat", "/etc/docker/daemon.json", allow_missing=True) is None,
                "Docker configuration is present without PSYCHE_CONTAINERS=1")

    boot_files = {
        "/usr/local/lib/psyche/qcom_boot_success.py": (ROOT / "tools/qcom_boot_success.py", b"0644"),
        "/usr/local/sbin/psyche-boot-success":
            (ROOT / "shared/rootfs/usr/local/sbin/psyche-boot-success", b"0755"),
        "/etc/init.d/psyche-boot-success":
            (ROOT / "services/openrc/etc/init.d/psyche-boot-success", b"0755"),
        "/usr/local/sbin/reboot-bootloader":
            (ROOT / "shared/rootfs/usr/local/sbin/reboot-bootloader", b"0755"),
        "/usr/local/libexec/psyche-reboot-raw": (bundle / "reboot-bootloader", b"0755"),
    }
    for installed, (source, mode) in boot_files.items():
        require(read("cat", installed) == source.read_bytes(), "Boot confirmation differs from its source")
        require(re.search(rb"Mode:\s+" + mode + rb"\b", read("stat", installed)),
                "Boot confirmation file has incorrect permissions")
    require("psyche-boot-success" in names("/etc/runlevels/default"),
            "Boot confirmation service is not enabled")
    inittab = read("cat", "/etc/inittab").splitlines()
    require(b"::shutdown:/sbin/openrc shutdown" in inittab, "Poweroff shutdown action is missing")
    require(b"ttyGS0::respawn:/usr/local/sbin/psyche-serial-console" in inittab,
            "USB serial console is missing from inittab")
    reboot_actions = [line.split(b":", 3)[3] for line in inittab
                      if line.startswith(b"::reboot:")]
    require(reboot_actions == [b"/sbin/openrc shutdown",
                               b"/usr/local/sbin/reboot-bootloader --finish"],
            "Orderly reboot actions are missing or out of order")

    nfc_tool = "/usr/local/sbin/psyche-nfc"
    require(read("cat", nfc_tool) == (ROOT / "tools/nfc_genl.py").read_bytes(),
            "NFC tool differs from its source")
    require(re.search(rb"Mode:\s+0755\b", read("stat", nfc_tool)),
            "NFC tool is not executable")

    require(read("cat", "/etc/NetworkManager/conf.d/20-wifi-mac.conf") ==
            (ROOT / "nura_pmaports/rootfs/network/20-wifi-mac.conf").read_bytes(),
            "Wi-Fi activation address policy differs from its overlay")

    overlay = ROOT / "nura_pmaports/rootfs/slpi"
    for path in (*SENSOR_PROGRAMS, *PAS_FILES, *AUDIO_FILES):
        payload = read("cat", f"/{path}")
        require(payload == (hardware / path).read_bytes(), f"Hardware payload mismatch: {path}")
        if path in PAS_FILES:
            require(payload.startswith(b"\x7fELF"), f"Invalid PAS firmware: {path}")
    for datum in (overlay / "socinfo").iterdir():
        require(read("cat", f"/{SENSOR_ROOT}/socinfo/{datum.name}") == datum.read_bytes(), f"Socinfo mismatch: {datum.name}")
    for suffix in ("", "/registry"):
        registry = read("stat", f"/{SENSOR_ROOT}/sensors/persist/registry{suffix}")
        require(re.search(rb"User:\s+103\s+Group:\s+103\b", registry) and re.search(rb"Mode:\s+0775\b", registry),
                "SLPI registry is not writable by fastrpc (103:103)")
    installed = set(re.findall(rb"(?m)^P:([^\r\n]+)$", read("cat", "/lib/apk/db/installed").replace(b"\r", b"")))
    packages = {name.decode() for name in installed}
    desktop_manifest = json.loads(read("cat", "/etc/psyche-desktop-profile.json"))
    desktop = desktop_manifest.get("desktop")
    require(desktop in desktop_profile.PROFILES, "Invalid desktop profile manifest")
    expected_manifest = desktop_profile.manifest(desktop)
    require(desktop_manifest == expected_manifest, "Desktop profile manifest does not match repository data")
    desktop_packages = set(expected_manifest["packages"])
    require(desktop_packages <= packages, f"Missing desktop packages: {desktop_packages - packages}")
    require({"polkit-elogind", "polkit-openrc", "iio-sensor-proxy", "iio-sensor-proxy-udev"} <= packages,
            "Sensor and Polkit packages are incomplete")
    desktop_config = read("cat", "/etc/psyche-desktop.conf").decode().splitlines()
    require(f"desktop={desktop}" in desktop_config, "Desktop configuration name mismatch")
    require(f"session={expected_manifest['session']}" in desktop_config, "Desktop session mismatch")
    require(f"service={expected_manifest['service']}" in desktop_config, "Desktop service mismatch")
    require(expected_manifest["service"] in names("/etc/runlevels/default"), "Desktop display manager is not enabled")
    require(expected_manifest["service"] in names("/etc/init.d"), "Desktop display manager init script is missing")
    # build_mainline_rootfs.sh compiles the cache only when the profile ships
    # schema XML, so a profile without any XML must not be failed for a file the
    # build was never asked to create. The check proves presence and readability
    # only: the gvdb header carries no length field at a fixed offset, so a
    # truncated cache is not detected here.
    schema_dir = "/usr/share/glib-2.0/schemas"
    schema_dir_stat = read("stat", schema_dir, allow_missing=True)
    schema_entries = names(schema_dir) if schema_dir_stat is not None else set()
    if any(name.endswith(".gschema.xml") for name in schema_entries):
        schema_cache = f"{schema_dir}/gschemas.compiled"
        require(read("cat", schema_cache).startswith(b"GVariant") and
                re.search(rb"Mode:\s+0644\b", read("stat", schema_cache)),
                "The desktop needs a readable compiled GSettings cache")
    default_services = names("/etc/runlevels/default")
    require({"polkit", "psyche-sensor-init"} <= default_services,
            "Sensor bootstrap is not enabled before the desktop")
    require(read("cat", "/etc/init.d/polkit") ==
            (ROOT / "nura_pmaports/rootfs/sensors/etc/init.d/polkit").read_bytes(),
            "Polkit service differs from the verified override")
    require(read("cat", "/etc/init.d/psyche-sensor-init") ==
            (ROOT / "nura_pmaports/rootfs/sensors/etc/init.d/psyche-sensor-init").read_bytes(),
            "Sensor bootstrap differs from the verified override")
    require(read("cat", "/etc/udev/rules.d/99-psyche-sensor.rules") ==
            (ROOT / "nura_pmaports/rootfs/sensors/usr/lib/udev/rules.d/99-psyche-sensor.rules").read_bytes(),
            "Sensor udev override differs from the verified input")
    read("stat", "/usr/local/sbin/psyche-session-switch")
    passwd = read("cat", "/etc/passwd").decode().splitlines()
    desktop_home = "/".join(("", "home", "psyche"))
    entry = next((line.rsplit(":", 2) for line in passwd if line.startswith("psyche:")), None)
    require(entry is not None and entry[1] == desktop_home and entry[2] == "/bin/sh",
            "Desktop user is missing")
    groups = read("cat", "/etc/group").decode().splitlines()
    for group in ("wheel", "seat", "plugdev", "video", "audio", "input", "render"):
        entry = next((line for line in groups if line.startswith(f"{group}:")), None)
        require(entry is not None and "psyche" in entry.rsplit(":", 1)[1].split(","),
                f"Desktop user is missing group {group}")
    if expected_manifest["display_manager"] == "sddm":
        autologin = read("cat", "/etc/sddm.conf.d/10-psyche.conf")
        require(f"Session={expected_manifest['session']}".encode() in autologin and b"User=psyche" in autologin,
                "SDDM autologin configuration mismatch")
        require(read("cat", "/etc/init.d/sddm") ==
                (ROOT / "nura_pmaports/rootfs/desktops/kde/sddm.initd").read_bytes(),
                "SDDM OpenRC service differs from the verified override")
        require("plasma-keyboard" in packages, "KDE virtual keyboard package is missing")
        require(read("cat", "/usr/share/applications/org.kde.plasma.keyboard.desktop").find(
                    b"X-KDE-Wayland-VirtualKeyboard=true") >= 0,
                "Plasma Keyboard Wayland input-method registration is missing")
        kwinrc = read("cat", "/etc/xdg/kwinrc")
        require(b"InputMethod=/usr/share/applications/org.kde.plasma.keyboard.desktop" in kwinrc and
                b"VirtualKeyboardEnabled=true" in kwinrc and b"DoubleTapWakeup=false" in kwinrc,
                "KWin virtual-keyboard backend configuration is missing")
        read("stat", "/usr/bin/plasma-keyboard")
        read("stat", "/usr/bin/kscreen-doctor")
        powerdevilrc = read("cat", "/etc/xdg/powerdevilrc").decode("utf-8", "replace")
        errors = powerdevil_errors(powerdevilrc)
        require(not errors, "KDE power management policy: " + "; ".join(errors))
        lockerrc = read("cat", "/etc/xdg/kscreenlockerrc")
        require(b"Autolock=false" in lockerrc and b"Lock=false" in lockerrc and
                b"LockOnResume=false" in lockerrc and b"LockOnStart=false" in lockerrc,
                "KDE automatic screen lock is not disabled")
        require(b"KWIN_IM_SHOW_ALWAYS=1" in read(
                    "cat", "/etc/xdg/plasma-workspace/env/10-psyche-virtual-keyboard.sh"),
                "KWin virtual keyboard is not forced on for text input")
        kwin_output = json.loads(read("cat", "/etc/xdg/kwinoutputconfig.json"))
        outputs = next((item.get("data", []) for item in kwin_output
                        if item.get("name") == "outputs"), [])
        require(any(output.get("connectorName") == "DSI-1" and
                    output.get("autoRotation") == "Always" for output in outputs),
                "KDE DSI-1 automatic rotation policy is not Always")
        require({"krdp", "xdg-desktop-portal-kde", "gsettings-desktop-schemas"} <= packages,
                "KRDP portal packages are missing")
        for path in ("/usr/bin/krdpserver",
                     "/usr/bin/gdbus",
                     "/usr/bin/winpr-hash3",
                     "/usr/libexec/xdg-permission-store",
                     "/usr/local/libexec/psyche-krdp-server",
                     "/usr/local/lib/psyche-krdp/rdp-compat.so",
                     "/usr/local/bin/psyche-remote-desktop-info",
                     "/etc/xdg/autostart/psyche-krdp.desktop",
                     "/usr/share/applications/org.kde.krdp-server.desktop",
                     "/etc/psyche-krdp/krdp.crt",
                     "/etc/psyche-krdp/krdp.key",
                     "/etc/psyche-krdp/krdp.fingerprint"):
            read("stat", path)
        krdp_server = read("cat", "/usr/local/libexec/psyche-krdp-server")
        require(b"krdpserver --address" in krdp_server and
                b"address=${PSYCHE_KRDP_ADDRESS:-0.0.0.0}" in krdp_server and
                b"/dev/urandom" in krdp_server,
                "KRDP runtime configuration mismatch")
        require(krdp_server == (ROOT / "nura_pmaports/rootfs/desktops/kde/remote-desktop" /
                                "psyche-krdp-server").read_bytes(), "KRDP launcher differs from its overlay")
        rdp_compat_shim = read("cat", "/usr/local/lib/psyche-krdp/rdp-compat.so")
        require(rdp_compat_shim.startswith(b"\x7fELF") and
                rdp_compat_shim[18:20] == b"\xb7\x00" and
                re.search(rb"Mode:\s+0755\b", read(
                    "stat", "/usr/local/lib/psyche-krdp/rdp-compat.so")),
                "The AArch64 KRDP H.264 compatibility helper is missing")
        require(b"winpr-hash3 -u" in krdp_server and
                b"PSYCHE_KRDP_SAM_FILE=$sam_file" in krdp_server and
                b"LD_PRELOAD=$rdp_compat_shim" in krdp_server,
                "KRDP NLA/SAM runtime configuration mismatch")
        require(read("cat", "/etc/xdg/autostart/psyche-krdp.desktop").find(
                    b"Exec=/usr/local/libexec/psyche-krdp-server") >= 0 and
                b"zkde_screencast_unstable_v1" in read(
                    "cat", "/etc/xdg/autostart/psyche-krdp.desktop"),
                "KRDP autostart entry mismatch")
        for secret in ("password", "sam"):
            require(read("stat", f"{desktop_home}/.config/psyche-krdp/{secret}",
                         allow_missing=True) is None,
                    f"A remote-desktop {secret} file was baked into the image")
        if desktop == "plasma-mobile":
            session_entry = read("cat", "/usr/share/wayland-sessions/plasma-mobile.desktop")
            require(b"DesktopNames=KDE" in session_entry and
                    b"/usr/bin/startplasmamobile" in session_entry,
                    "Plasma Mobile Wayland session entry is missing or belongs to another desktop")
            read("stat", "/usr/bin/startplasmamobile")
            require("plasma-desktop-meta" not in packages and "tinydm" not in packages,
                    "The Plasma Mobile image must not install the desktop meta package or tinydm")
    elif expected_manifest["display_manager"] == "lightdm":
        autologin = read("cat", "/etc/lightdm/lightdm.conf.d/10-psyche.conf")
        require(b"autologin-user=psyche" in autologin and
                f"autologin-session={expected_manifest['session'].removesuffix('.desktop')}".encode() in autologin,
                "LightDM autologin configuration mismatch")
    else:
        autologin = read("cat", "/etc/gdm/custom.conf")
        require(b"AutomaticLogin=psyche" in autologin and
                f"DefaultSession={expected_manifest['session'].removesuffix('.desktop')}".encode() in autologin,
                "GDM autologin configuration mismatch")
    account = expected_manifest["daemon_account"]
    passwd_entry = next((line for line in read("cat", "/etc/passwd").decode().splitlines()
                         if line.startswith(f"{account['user']}:")), None)
    require(passwd_entry is not None, "Display manager account is missing")
    passwd_fields = passwd_entry.split(":")
    require(int(passwd_fields[2]) == account["uid"] and int(passwd_fields[3]) == account["primary_gid"] and
            passwd_fields[5] == account["home"] and passwd_fields[6] == account["shell"],
            "Display manager passwd entry mismatch")
    group_entry = next((line for line in read("cat", "/etc/group").decode().splitlines()
                        if line.startswith(f"{account['group']}:")), None)
    require(group_entry is not None and int(group_entry.split(":")[2]) == account["gid"],
            "Display manager group is missing or has the wrong GID")
    require(any(int(line.split(":")[2]) == account["primary_gid"] for line in
                read("cat", "/etc/group").decode().splitlines() if line.count(":") >= 2),
            "Display manager primary group is missing")
    require(any(line.startswith(f"{account['user']}:") for line in
                read("cat", "/etc/shadow").decode().splitlines()),
            "Display manager shadow entry is missing")
    require(read("stat", account["home"]), "Display manager state directory is missing")
    polkitd = next((line.split(":") for line in passwd if line.startswith("polkitd:")), None)
    require(polkitd is not None and polkitd[2:4] == ["108", "108"] and
            polkitd[5:7] == ["/var/empty", "/sbin/nologin"],
            "Polkit daemon account mismatch")
    polkit_group = next((line for line in groups if line.startswith("polkitd:")), None)
    require(polkit_group is not None and polkit_group.split(":")[2] == "108",
            "Polkit daemon group is missing or has the wrong GID")
    require(any(line.startswith("polkitd:") for line in
                read("cat", "/etc/shadow").decode().splitlines()),
            "Polkit daemon shadow entry is missing")
    rules = read("stat", "/etc/polkit-1/rules.d")
    require(re.search(rb"User:\s+0\s+Group:\s+108\b", rules) and
            re.search(rb"Mode:\s+0750\b", rules),
            "Polkit rules directory ownership or mode mismatch")
    audit_special_modes(read)
    require(AUDIO_PACKAGES <= packages, f"Missing audio packages: {AUDIO_PACKAGES - packages}")
    require(read("cat", "/etc/wireplumber/wireplumber.conf.d/51-psyche-soft-mixer.conf") ==
            (ROOT / "nura_pmaports/audio/51-psyche-soft-mixer.conf").read_bytes(),
            "Board software mixer policy differs from its source")
    require(read("cat", "/etc/wireplumber/wireplumber.conf.d/52-psyche-speaker-format.conf") ==
            (ROOT / "nura_pmaports/audio/52-psyche-speaker-format.conf").read_bytes(),
            "Board speaker format policy differs from its source")
    for plugin in ("libspa-bluez5.so", "libspa-codec-bluez5-sbc.so", "libspa-codec-bluez5-hfp-cvsd.so"):
        payload = read("cat", f"/usr/lib/spa-0.2/bluez5/{plugin}")
        require(payload.startswith(b"\x7fELF\x02\x01") and payload[18:20] == b"\xb7\x00",
                f"Expected an ARM64 Bluetooth audio plugin: {plugin}")
    modem_packages = {line.split("=", 1)[0] for line in
                      (ROOT / "nura_pmaports/rootfs/modem/packages.txt").read_text().splitlines()
                      if line and not line.startswith("#")}
    cached_lists = ["nura_pmaports/rootfs/modem/cached-packages.txt"]
    if containers == "1":
        cached_lists.append("nura_pmaports/rootfs/containers/cached-packages.txt")
    cached_packages = set()
    for relative in cached_lists:
        for line in (ROOT / relative).read_text().splitlines():
            if line and not line.startswith("#"):
                match = re.fullmatch(r"(.+)-[0-9][^/]*\.apk", line)
                require(match, f"Malformed cached package name: {line}")
                cached_packages.add(match.group(1))
    require(modem_packages <= packages, f"Missing modem packages: {modem_packages - packages}")
    require(cached_packages <= packages, f"Missing cached packages: {cached_packages - packages}")
    for path in ("/usr/bin/rmtfs", "/usr/bin/81voltd", "/usr/bin/q6voiced",
                 "/usr/libexec/msm-modem-uim-selection", "/usr/libexec/msm-modem-wwan-port",
                 "/usr/bin/mmcli", "/usr/bin/qmicli", "/usr/bin/qrtr-lookup"):
        read("stat", path)
    cameras = set((ROOT / "nura_pmaports/rootfs/camera-packages.txt").read_text().splitlines())
    require(cameras <= packages, f"Missing camera packages: {cameras - packages}")
    camera_rule = "/etc/udev/rules.d/70-psyche-camera-dma.rules"
    require(read("cat", camera_rule) ==
            (ROOT / "nura_pmaports/rootfs/camera/usr/lib/udev/rules.d/70-psyche-camera-dma.rules").read_bytes(),
            "Camera DMA heap access policy differs from its overlay")
    camera_rule_stat = read("stat", camera_rule)
    require(re.search(rb"Mode:\s+0644\b", camera_rule_stat) and
            re.search(rb"User:\s+0\s+Group:\s+0\b", camera_rule_stat),
            "Camera DMA heap rule ownership or mode mismatch")
    camera_entry = "/usr/local/bin/qcam"
    require(read("cat", camera_entry) ==
            (ROOT / "nura_pmaports/rootfs/camera/usr/local/bin/qcam").read_bytes(),
            "Camera entry differs from its overlay")
    camera_entry_stat = read("stat", camera_entry)
    require(re.search(rb"Mode:\s+0755\b", camera_entry_stat) and
            re.search(rb"User:\s+0\s+Group:\s+0\b", camera_entry_stat),
            "Camera entry ownership or mode mismatch")
    qcam_binary = os.environ.get("PSYCHE_QCAM_BINARY")
    libcamera_overlay = os.environ.get("PSYCHE_LIBCAMERA_OVERLAY")
    if libcamera_overlay:
        try:
            overlay_files = libcamera_overlay_files(libcamera_overlay)
        except ValueError as error:
            raise SystemExit(f"[BLOCKER] {error}")
        expected_ipas = set()
        for path in overlay_files:
            rel = "/" + str(path.relative_to(Path(libcamera_overlay)))
            if rel == "/usr/bin/qcam" and qcam_binary:
                continue
            if rel.startswith("/usr/lib/libcamera/ipa/"):
                expected_ipas.add(Path(rel).name)
            require(read("cat", rel) == path.read_bytes(),
                    f"libcamera overlay file mismatch: {rel}")
            file_stat = read("stat", rel)
            mode_expect = rb"Mode:\s+0644\b" if rel.endswith(".sign") else rb"Mode:\s+0755\b"
            require(re.search(mode_expect, file_stat) and
                    re.search(rb"User:\s+0\s+Group:\s+0\b", file_stat),
                    f"libcamera overlay ownership or mode mismatch: {rel}")
        require_libcamera_ipas(expected_ipas)
        require(set(names("/usr/lib/libcamera/ipa")) == expected_ipas,
                "Unexpected or missing IPA modules alongside libcamera overlay")
    if qcam_binary:
        require(read("cat", "/usr/bin/qcam") == Path(qcam_binary).read_bytes(),
                "qcam differs from the supplied executable")
        qcam_stat = read("stat", "/usr/bin/qcam")
        require(re.search(rb"Mode:\s+0755\b", qcam_stat) and
                re.search(rb"User:\s+0\s+Group:\s+0\b", qcam_stat),
                "qcam ownership or mode mismatch")
    ucm = "/usr/share/alsa/ucm2"
    for name in ("psyche.conf", "HiFi.conf"):
        path = f"Xiaomi/psyche/{name}"
        require(read("cat", f"{ucm}/{path}") == (ROOT / "nura_pmaports/audio/ucm2" / path).read_bytes(),
                f"Safe audio UCM payload mismatch: {name}")
    require(b'Fast link dest: "../../Xiaomi/psyche/psyche.conf"' in
            read("stat", f"{ucm}/conf.d/sm8250/Xiaomi-12X-psyche.conf"), "UCM board link mismatch")
    autoload = read("cat", "/etc/modules").decode().splitlines()
    require({"qrtr", "qrtr_smd", "qcom_pd_mapper"} <= set(autoload) and "mhi_pci_generic" not in autoload,
            "Incorrect ADSP/MHI module startup list")
    print(f"[PASS] Rootfs: {release}, {expected_manifest['label']} desktop, {len(MODULES)} exact module payloads, audio, four-camera userspace, SLPI registry")

    for level in names("/etc/runlevels"):
        require(not (AUTOSTART & {name.lower() for name in names(f"/etc/runlevels/{level}")}), f"Modem service auto-starts at {level}")
    service = "org.freedesktop.ModemManager1.service"
    require(read("stat", f"/usr/share/dbus-1/system-services/{service}", allow_missing=True) is None,
            "ModemManager D-Bus activation is enabled")
    require(read("cat", f"/etc/psyche-modem/{service}.disabled"), "Missing quarantined ModemManager service")
    blacklist = read("cat", "/etc/modprobe.d/psyche-modem-quarantine.conf").splitlines()
    require(b"blacklist mhi_pci_generic" in blacklist, "Modem MHI module is not blacklisted")
    policy = json.loads(read("cat", "/etc/psyche-modem/policy.json"))
    require(all(policy.get(key) is False for key in ("mhi_autoload", "modemmanager_autostart", "ims_autostart")),
            "Default-off policy does not match the build")
    require(policy["rootfs_image"] == ROOTFS_PATH, "Incorrect rootfs path")
    require(b"managed=0" in read("cat", "/etc/NetworkManager/conf.d/80-psyche-modem-no-autoconnect.conf").splitlines(),
            "NetworkManager must leave WWAN unmanaged")
    print("[PASS] Rootfs: MHI autoload, ModemManager OpenRC/D-Bus activation and WWAN autoconnect are disabled")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("hardware", type=Path)
    args = parser.parse_args()
    try:
        audit(args.image, args.bundle, args.hardware)
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        parser.exit(1, f"[FAIL] {error}\n")


if __name__ == "__main__":
    main()
