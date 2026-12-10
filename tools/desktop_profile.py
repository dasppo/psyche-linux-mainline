#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Validate and describe the supported desktop rootfs profiles."""
import argparse
import json
import os
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROFILE_ROOT = ROOT / "nura_pmaports/rootfs/desktops"
DEFAULT_DESKTOP = "kde"


def _sddm_daemon_account():
    """SDDM runs as uid 105 with the video group so it can own the seat."""
    return {
        "user": "sddm",
        "uid": 105,
        "group": "sddm",
        "gid": 105,
        "primary_group": "video",
        "primary_gid": 27,
        "home": "/var/lib/sddm",
        "shell": "/sbin/nologin",
    }


PROFILES = {
    # A distribution whose session wiring is not implemented yet delivers this
    # profile instead of a desktop it cannot start. It is not selectable on its
    # own: the registry decides which distributions wire which desktop.
    "console": {
        "label": "Console",
        "session": None,
        "display_manager": None,
        "service": None,
        "rootfs_size": "4608M",
        "daemon_account": None,
    },
    "kde": {
        "label": "KDE Plasma",
        "session": "plasma.desktop",
        "display_manager": "sddm",
        "service": "sddm",
        "rootfs_size": "4608M",
        "daemon_account": _sddm_daemon_account(),
    },
    # Plasma Mobile is the same plasma-workspace/KWin session as kde, with the
    # phone shell substituted by startplasmamobile. It keeps SDDM so the two
    # KDE profiles share one display-manager contract.
    "plasma-mobile": {
        "label": "KDE Plasma Mobile",
        "session": "plasma-mobile.desktop",
        "display_manager": "sddm",
        "service": "sddm",
        "rootfs_size": "4608M",
        "daemon_account": _sddm_daemon_account(),
    },
    "xfce": {
        "label": "Xfce",
        "session": "xfce.desktop",
        "display_manager": "lightdm",
        "service": "lightdm",
        "rootfs_size": "3584M",
        "daemon_account": {
            "user": "lightdm",
            "uid": 106,
            "group": "lightdm",
            "gid": 106,
            "primary_group": "lightdm",
            "primary_gid": 106,
            "home": "/var/lib/lightdm",
            "shell": "/bin/false",
        },
    },
    "gnome": {
        "label": "GNOME",
        "session": "gnome.desktop",
        "display_manager": "gdm",
        "service": "gdm",
        "rootfs_size": "4608M",
        "daemon_account": {
            "user": "gdm",
            "uid": 32,
            "group": "gdm",
            "gid": 32,
            "primary_group": "gdm",
            "primary_gid": 32,
            "home": "/var/lib/gdm",
            "shell": "/sbin/nologin",
        },
    },
}
PACKAGE_RE = re.compile(r"[a-z0-9][a-z0-9+_.-]*")
SERVICE_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")


def _lines(path):
    return [line.strip() for line in path.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def validate(name):
    if name not in PROFILES:
        raise ValueError(f"unsupported desktop {name!r}; choose from {', '.join(PROFILES)}")
    if name == "console":
        return profile_data(name)
    directory = PROFILE_ROOT / name
    packages = _lines(directory / "packages.txt")
    services = _lines(directory / "services.txt")
    if not packages or len(packages) != len(set(packages)):
        raise ValueError(f"{name}: package list is empty or contains duplicates")
    if not services or len(services) != len(set(services)):
        raise ValueError(f"{name}: service list is empty or contains duplicates")
    for package in packages:
        if not PACKAGE_RE.fullmatch(package):
            raise ValueError(f"{name}: invalid package name {package!r}")
    for service in services:
        if not SERVICE_RE.fullmatch(service):
            raise ValueError(f"{name}: invalid service name {service!r}")
    profile = profile_data(name)
    if profile["service"] not in services:
        raise ValueError(f"{name}: display manager service is missing from services.txt")
    account = daemon_account(name)
    if not account["user"] or not account["group"] or not account["primary_group"]:
        raise ValueError(f"{name}: display manager account is incomplete")
    if not account["home"].startswith("/var/lib/"):
        raise ValueError(f"{name}: display manager home must be under /var/lib")
    for field in ("uid", "gid", "primary_gid"):
        if not isinstance(account[field], int) or not 0 < account[field] < 1000:
            raise ValueError(f"{name}: invalid daemon account {field}")
    return profile


def profile_data(name):
    if name not in PROFILES:
        raise ValueError(f"unsupported desktop {name!r}; choose from {', '.join(PROFILES)}")
    return {"desktop": name, **PROFILES[name]}


def daemon_account(name):
    if name not in PROFILES:
        raise ValueError(f"unsupported desktop {name!r}; choose from {', '.join(PROFILES)}")
    account = PROFILES[name]["daemon_account"]
    if account is None:
        raise ValueError(f"{name}: the console profile has no display manager account")
    return dict(account)


def packages(name):
    validate(name)
    if name == "console":
        return []
    return _lines(PROFILE_ROOT / name / "packages.txt")


def services(name):
    validate(name)
    if name == "console":
        return []
    return _lines(PROFILE_ROOT / name / "services.txt")


def write_document(output, document):
    """Write the document without following a symlink at the output path."""
    if output.is_symlink():
        raise ValueError(f"Manifest output must not be a symlink: {output}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(output, flags, 0o644), "w") as file:
        file.write(document)


def manifest(name):
    profile = validate(name)
    return {
        "schema": 1,
        "desktop": name,
        "label": profile["label"],
        "session": profile["session"],
        "display_manager": profile["display_manager"],
        "service": profile["service"],
        "rootfs_size": profile["rootfs_size"],
        "daemon_account": daemon_account(name) if PROFILES[name]["daemon_account"] else None,
        "packages": packages(name),
        "services": services(name),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "packages", "services", "property", "account", "manifest"))
    parser.add_argument("desktop", choices=tuple(PROFILES))
    parser.add_argument("argument", nargs="?")
    args = parser.parse_args()
    try:
        if args.command == "validate":
            if args.argument is not None:
                parser.error("validate takes only DESKTOP")
            profile = validate(args.desktop)
            print(f"[PASS] Desktop profile: {profile['label']} ({args.desktop})")
        elif args.command == "packages":
            if args.argument is not None:
                parser.error("packages takes only DESKTOP")
            print("\n".join(packages(args.desktop)))
        elif args.command == "services":
            if args.argument is not None:
                parser.error("services takes only DESKTOP")
            print("\n".join(services(args.desktop)))
        elif args.command == "property":
            allowed = {"rootfs_size", "session", "display_manager", "service"}
            if args.argument not in allowed:
                parser.error("property requires one of: rootfs_size, session, display_manager, service")
            print(profile_data(args.desktop)[args.argument])
        elif args.command == "account":
            if args.argument is not None:
                parser.error("account takes only DESKTOP")
            print(json.dumps(daemon_account(args.desktop), sort_keys=True))
        else:
            if not args.argument:
                parser.error("manifest requires OUTPUT")
            output = Path(args.argument)
            output.parent.mkdir(parents=True, exist_ok=True)
            write_document(output,
                           json.dumps(manifest(args.desktop), indent=2, sort_keys=True) + "\n")
            print(output)
    except (OSError, ValueError) as error:
        parser.exit(1, f"[FAIL] {error}\n")


if __name__ == "__main__":
    main()
