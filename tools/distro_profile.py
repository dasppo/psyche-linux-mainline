#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Resolve the rootfs distributions the image assembler supports.

The kernel, the board device tree, the boot protocol and the board-facing
userspace in ``shared/`` are distribution independent. What differs between
distributions is split along two axes:

``family``
    The packaging model: image source, package manager, package names, the
    assembler and the auditor. One family is one adapter pair, so a member that
    belongs to an existing family costs a registry entry and no new script.

``init_system``
    The service supervision model. Supervision assets live in ``services/`` and
    are shared by every distribution that uses the same init system, so adding a
    systemd distribution does not fork the USB units.

An adapter is ``supported`` only when its assembler and auditor exist and an
image built by it has been read back end to end. ``preview`` means the adapter
exists and assembles, the shared board userspace and its units are installed and
audited, but the desktop session wiring, the sensors and NFC have not reached
parity with the default distribution yet; asking for it succeeds and prints
exactly that. A ``scaffold`` adapter has published its service contract
but cannot assemble an image at all; asking for it is an error that names what
is missing, never a silent fallback to the default distribution.
"""
import argparse
import json
import re
import sys
from pathlib import Path

import desktop_profile


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DISTRO = "alpine"
# What a preview adapter does not claim. Printed on every use so a preview image
# is never mistaken for one at parity with the deployed distribution.
PREVIEW_NOTE = ("desktop runtime parity, sensors and NFC are not verified for "
                "this family; the charge guard, keyd and boot-success services are "
                "installed and audited")
STATUSES = ("supported", "preview", "scaffold")
INIT_SYSTEMS = ("openrc", "systemd")
PACKAGE_MANAGERS = ("apk", "dpkg", "pacman")
NAME_RE = re.compile(r"[a-z][a-z0-9-]*")
PATH_KEYS = ("service_assets", "rootfs_builder", "rootfs_auditor")
LABEL_RE = re.compile(r"[a-z][a-z0-9-]*")

# Desktop choices are distribution-specific even when adapters are shared.
# Debian KDE accepts a natively configured Trixie base; other previews use console.
DISTROS = {
    "alpine": {
        "label": "Alpine / Nura",
        # The manifest records the product identity, not the registry key, so a
        # manifest written before the registry existed still verifies.
        "manifest_label": "alpine-nura",
        "family": "alpine",
        "status": "supported",
        "init_system": "openrc",
        "package_manager": "apk",
        "service_assets": "services/openrc",
        "rootfs_builder": "tools/build_mainline_rootfs.sh",
        "rootfs_auditor": "tools/audit_mainline_rootfs.py",
        "usb_service": "etc/init.d/psyche-usb",
        "desktops": ("kde", "plasma-mobile", "xfce", "gnome"),
        "default_desktop": "kde",
    },
    "debian": {
        "label": "Debian",
        "manifest_label": "debian",
        "family": "debian",
        "status": "preview",
        "init_system": "systemd",
        "package_manager": "dpkg",
        "service_assets": "services/systemd",
        "rootfs_builder": "tools/build_mainline_rootfs_dpkg.sh",
        "rootfs_auditor": "tools/audit_dpkg_rootfs.py",
        "usb_service": "etc/systemd/system/psyche-usb-bind.service",
        "desktops": ("console", "kde"),
        "default_desktop": "console",
    },
    "ubuntu": {
        "label": "Ubuntu",
        "manifest_label": "ubuntu",
        "family": "debian",
        "status": "preview",
        "init_system": "systemd",
        "package_manager": "dpkg",
        "service_assets": "services/systemd",
        "rootfs_builder": "tools/build_mainline_rootfs_dpkg.sh",
        "rootfs_auditor": "tools/audit_dpkg_rootfs.py",
        "usb_service": "etc/systemd/system/psyche-usb-bind.service",
        "desktops": ("console",),
        "default_desktop": "console",
    },
    "arch": {
        "label": "Arch Linux",
        "manifest_label": "arch",
        "family": "arch",
        "status": "preview",
        "init_system": "systemd",
        "package_manager": "pacman",
        "service_assets": "services/systemd",
        "rootfs_builder": "tools/build_mainline_rootfs_pacman.sh",
        "rootfs_auditor": "tools/audit_pacman_rootfs.py",
        "usb_service": "etc/systemd/system/psyche-usb-bind.service",
        "desktops": ("console",),
        "default_desktop": "console",
    },
}


def _entry(name):
    try:
        return DISTROS[name]
    except KeyError:
        raise ValueError(f"unsupported distribution {name!r}; "
                         f"choose from {', '.join(DISTROS)}") from None


def profile_data(name):
    """Return the registry entry with its paths resolved against the checkout."""
    entry = _entry(name)
    resolved = {key: str(ROOT / value) if key in PATH_KEYS else value
                for key, value in entry.items()}
    resolved["usb_service"] = str(ROOT / entry["service_assets"] / entry["usb_service"])
    return resolved | {"name": name}


def desktops(name):
    return list(_entry(name)["desktops"])


def default_desktop(name):
    return _entry(name)["default_desktop"]


def validate_desktop(distro, desktop):
    """Require a profile the distribution assembler can actually wire."""
    entry = validate(distro)
    if desktop not in entry["desktops"]:
        raise ValueError(f"{distro}: desktop {desktop!r} is unavailable; choose from "
                         f"{', '.join(entry['desktops'])}")
    return desktop_profile.validate(desktop, entry["family"])


def distro_for_manifest_label(label):
    for name, entry in DISTROS.items():
        if entry["manifest_label"] == label:
            return name
    raise ValueError(f"unknown distribution manifest label {label!r}")


def manifest_label(name):
    """Return the distribution identity recorded in a compatibility manifest."""
    return _entry(name)["manifest_label"]


def manifest_labels():
    return [entry["manifest_label"] for entry in DISTROS.values()]


def family(name):
    return _entry(name)["family"]


def service_assets(name):
    return _entry(name)["service_assets"]


def family_members(name):
    """Return every distribution that shares this distribution's family."""
    entry = _entry(name)
    return [other for other, candidate in DISTROS.items()
            if candidate["family"] == entry["family"]]


def init_system_members(name):
    """Return every distribution supervised by the same init system."""
    entry = _entry(name)
    return [other for other, candidate in DISTROS.items()
            if candidate["init_system"] == entry["init_system"]]


def missing_adapters(name):
    """Return the adapter files a distribution still has to provide."""
    entry = _entry(name)
    return [rel for rel in (entry["rootfs_builder"], entry["rootfs_auditor"])
            if not (ROOT / rel).is_file()]


def buildable(name):
    entry = _entry(name)
    return entry["status"] in ("supported", "preview") and not missing_adapters(name)


def validate(name):
    """Reject a registry entry that cannot describe a real adapter."""
    entry = _entry(name)
    if not NAME_RE.fullmatch(name):
        raise ValueError(f"{name}: invalid distribution name")
    if entry["status"] not in STATUSES:
        raise ValueError(f"{name}: unknown status {entry['status']!r}")
    if entry["init_system"] not in INIT_SYSTEMS:
        raise ValueError(f"{name}: unknown init system {entry['init_system']!r}")
    if entry["package_manager"] not in PACKAGE_MANAGERS:
        raise ValueError(f"{name}: unknown package manager {entry['package_manager']!r}")
    if not LABEL_RE.fullmatch(entry["manifest_label"]):
        raise ValueError(f"{name}: invalid manifest label {entry['manifest_label']!r}")
    if manifest_labels().count(entry["manifest_label"]) != 1:
        raise ValueError(f"{name}: manifest label {entry['manifest_label']!r} is not unique")
    if not NAME_RE.fullmatch(entry["family"]):
        raise ValueError(f"{name}: invalid family name {entry['family']!r}")
    # One family is one packaging model, so it must not end up with two
    # assemblers or two auditors that cannot be compared.
    for other in family_members(name):
        if other == name:
            continue
        for key in ("rootfs_builder", "rootfs_auditor"):
            if DISTROS[other][key] != entry[key]:
                raise ValueError(f"{name}: family {entry['family']} disagrees with "
                                 f"{other} on {key}")
    # One init system is one supervision model: the assets are shared, so two
    # distributions using the same init system cannot point at different trees.
    for other in init_system_members(name):
        if other == name:
            continue
        if DISTROS[other]["service_assets"] != entry["service_assets"]:
            raise ValueError(f"{name}: {entry['init_system']} distributions disagree with "
                             f"{other} on service_assets")
    assets = ROOT / entry["service_assets"]
    if not assets.is_dir():
        raise ValueError(f"{name}: missing service assets {entry['service_assets']}")
    # Every distribution has to supervise the same gadget, so the service entry
    # point is mandatory even while the assembler is still a scaffold.
    if not (assets / entry["usb_service"]).is_file():
        raise ValueError(f"{name}: missing USB service "
                         f"{entry['service_assets']}/{entry['usb_service']}")
    listed = entry["desktops"]
    if not listed or len(listed) != len(set(listed)):
        raise ValueError(f"{name}: desktop list is empty or contains duplicates")
    unknown = set(listed) - set(desktop_profile.PROFILES)
    if unknown:
        raise ValueError(f"{name}: unknown desktops {', '.join(sorted(unknown))}")
    if entry["default_desktop"] not in listed:
        raise ValueError(f"{name}: default desktop {entry['default_desktop']!r} "
                         "is not in the desktop list")
    if entry["status"] in ("supported", "preview"):
        outstanding = missing_adapters(name)
        if outstanding:
            raise ValueError(f"{name}: supported distribution is missing "
                             f"{', '.join(outstanding)}")
    return entry


def require_buildable(name):
    """Fail with the concrete reason an image cannot be assembled."""
    entry = validate(name)
    if entry["status"] == "scaffold":
        raise ValueError(f"{name}: the {entry['init_system']}/{entry['package_manager']} "
                         f"adapter is a scaffold, not a supported build target; "
                         f"assemble {DEFAULT_DISTRO} or finish the adapter first")
    outstanding = missing_adapters(name)
    if outstanding:
        raise ValueError(f"{name}: cannot assemble without {', '.join(outstanding)}")
    if entry["status"] == "preview":
        print(f"[WARN] {name}: preview adapter; {PREVIEW_NOTE}", file=sys.stderr)
    return entry


def summary():
    return [profile_data(name) | {"buildable": buildable(name),
                                  "missing_adapters": missing_adapters(name)}
            for name in DISTROS]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("list", "validate", "require-buildable",
                                            "property", "desktops", "default-desktop",
                                            "validate-desktop", "buildable"))
    parser.add_argument("distro", nargs="?")
    parser.add_argument("key", nargs="?")
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "list":
            print(json.dumps(summary(), indent=2))
            return 0
        if arguments.distro is None:
            parser.error(f"{arguments.command} requires a distribution")
        if arguments.command == "validate":
            entry = validate(arguments.distro)
            # Validation only checks that the entry describes a real adapter.
            # Print the buildability so a scaffold cannot be mistaken for a
            # distribution that is ready to assemble an image.
            if buildable(arguments.distro) and entry["status"] == "supported":
                print(f"[OK] {arguments.distro}: {entry['family']}/"
                      f"{entry['init_system']}/{entry['package_manager']}, supported")
            elif buildable(arguments.distro):
                print(f"[OK] {arguments.distro}: {entry['family']}/"
                      f"{entry['init_system']}/{entry['package_manager']}, preview "
                      f"({PREVIEW_NOTE})")
            else:
                print(f"[OK] {arguments.distro}: {entry['family']}/"
                      f"{entry['init_system']}/{entry['package_manager']}, scaffold "
                      f"(assembler pending: {', '.join(missing_adapters(arguments.distro))})")
        elif arguments.command == "require-buildable":
            require_buildable(arguments.distro)
        elif arguments.command == "buildable":
            return 0 if buildable(arguments.distro) else 1
        elif arguments.command == "desktops":
            print("\n".join(desktops(arguments.distro)))
        elif arguments.command == "default-desktop":
            print(default_desktop(arguments.distro))
        elif arguments.command == "validate-desktop":
            if arguments.key is None:
                parser.error("validate-desktop requires a desktop profile")
            profile = validate_desktop(arguments.distro, arguments.key)
            print(f"[OK] {arguments.distro}: {profile['label']} ({arguments.key})")
        else:
            if arguments.key is None:
                parser.error("property requires a key")
            print(profile_data(arguments.distro)[arguments.key])
    except (KeyError, ValueError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
