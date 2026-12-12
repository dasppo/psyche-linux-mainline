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
# Debian's SDDM maintainer scripts allocate its account dynamically. Never copy
# Alpine's numeric daemon IDs into a dpkg rootfs.
FAMILY_PROFILES = {
    "alpine": PROFILES,
    "debian": {
        "console": PROFILES["console"],
        "kde": {
            "label": "KDE Plasma", "session": "plasma.desktop",
            "display_manager": "sddm", "service": "sddm",
            "rootfs_size": "8192M",
            "daemon_account": {"user": "sddm", "group": "sddm",
                               "home": "/var/lib/sddm", "managed_by": "sddm"},
        },
    },
    "arch": {"console": PROFILES["console"]},
}
# A shared package family can still need distribution-specific session assets.
# Ubuntu's configured GDM package owns the daemon account and allocates its IDs.
DISTRO_PROFILES = {
    "ubuntu": {
        "family": "debian",
        "profiles": {
            "console": PROFILES["console"],
            "gnome": {
                "label": "Ubuntu GNOME", "session": "ubuntu.desktop",
                "display_manager": "gdm3", "service": "gdm",
                "rootfs_size": "8192M",
                "daemon_account": {"user": "gdm", "group": "gdm",
                                   "home": "/var/lib/gdm3", "managed_by": "gdm3"},
            },
        },
    },
}
PACKAGE_RE = re.compile(r"[a-z0-9][a-z0-9+_.-]*")
SERVICE_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")


def _lines(path):
    return [line.strip() for line in path.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def profile_directory(name, family="alpine", distro=None):
    profile_data(name, family, distro)
    directory = PROFILE_ROOT / name
    if name != "console" and distro in DISTRO_PROFILES:
        return directory / distro
    return directory if family == "alpine" else directory / family


def validate(name, family="alpine", distro=None):
    profile = profile_data(name, family, distro)
    if name == "console":
        return profile
    directory = profile_directory(name, family, distro)
    package_list = _lines(directory / "packages.txt")
    service_list = _lines(directory / "services.txt")
    for kind, values, expression in (("package", package_list, PACKAGE_RE),
                                      ("service", service_list, SERVICE_RE)):
        if not values or len(values) != len(set(values)):
            raise ValueError(f"{distro or family}/{name}: {kind} list is empty or contains duplicates")
        for value in values:
            if not expression.fullmatch(value):
                raise ValueError(f"{distro or family}/{name}: invalid {kind} name {value!r}")
    if profile["service"] not in service_list:
        raise ValueError(f"{name}: display manager service is missing from services.txt")
    account = daemon_account(name, family, distro)
    if not account["user"] or not account["group"]:
        raise ValueError(f"{name}: display manager account is incomplete")
    if not account["home"].startswith("/var/lib/"):
        raise ValueError(f"{name}: display manager home must be under /var/lib")
    if family == "alpine":
        if not account["primary_group"]:
            raise ValueError(f"{name}: display manager account is incomplete")
        for field in ("uid", "gid", "primary_gid"):
            if not isinstance(account[field], int) or not 0 < account[field] < 1000:
                raise ValueError(f"{name}: invalid daemon account {field}")
    return profile


def profile_data(name, family="alpine", distro=None):
    if family not in FAMILY_PROFILES:
        raise ValueError(f"unsupported desktop family {family!r}")
    profiles = FAMILY_PROFILES[family]
    if distro is not None:
        if distro not in DISTRO_PROFILES and distro not in FAMILY_PROFILES:
            raise ValueError(f"unsupported desktop distribution {distro!r}")
        expected_family = DISTRO_PROFILES.get(distro, {}).get("family", distro)
        if family != expected_family:
            raise ValueError(f"{distro}: desktop family must be {expected_family}")
    if distro in DISTRO_PROFILES:
        profiles = DISTRO_PROFILES[distro]["profiles"]
    if name not in profiles:
        raise ValueError(f"unsupported desktop {name!r} for {distro or family}; "
                         f"choose from {', '.join(profiles)}")
    return {"desktop": name, **profiles[name]}


def daemon_account(name, family="alpine", distro=None):
    account = profile_data(name, family, distro)["daemon_account"]
    if account is None:
        raise ValueError(f"{name}: the console profile has no display manager account")
    return dict(account)


def packages(name, family="alpine", distro=None):
    validate(name, family, distro)
    return [] if name == "console" else _lines(profile_directory(name, family, distro) / "packages.txt")


def services(name, family="alpine", distro=None):
    validate(name, family, distro)
    return [] if name == "console" else _lines(profile_directory(name, family, distro) / "services.txt")


def write_document(output, document):
    """Write the document without following a symlink at the output path."""
    if output.is_symlink():
        raise ValueError(f"Manifest output must not be a symlink: {output}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(output, flags, 0o644), "w") as file:
        file.write(document)


def manifest(name, family="alpine", distro=None):
    profile = validate(name, family, distro)
    return {
        **({"family": family} if family != "alpine" else {}),
        **({"distro": distro} if distro in DISTRO_PROFILES and name != "console" else {}),
        "schema": 1,
        "desktop": name,
        "label": profile["label"],
        "session": profile["session"],
        "display_manager": profile["display_manager"],
        "service": profile["service"],
        "rootfs_size": profile["rootfs_size"],
        "daemon_account": daemon_account(name, family, distro) if profile["daemon_account"] else None,
        "packages": packages(name, family, distro),
        "services": services(name, family, distro),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "packages", "services", "property", "account", "manifest"))
    parser.add_argument("desktop", choices=tuple(PROFILES))
    parser.add_argument("argument", nargs="?")
    parser.add_argument("--family", choices=tuple(FAMILY_PROFILES))
    parser.add_argument("--distro", choices=("alpine", "debian", "ubuntu", "arch"))
    args = parser.parse_args()
    family = args.family or DISTRO_PROFILES.get(args.distro, {}).get("family", args.distro or "alpine")
    try:
        if args.command == "validate":
            if args.argument is not None:
                parser.error("validate takes only DESKTOP")
            profile = validate(args.desktop, family, args.distro)
            print(f"[PASS] Desktop profile: {profile['label']} ({args.desktop})")
        elif args.command == "packages":
            if args.argument is not None:
                parser.error("packages takes only DESKTOP")
            print("\n".join(packages(args.desktop, family, args.distro)))
        elif args.command == "services":
            if args.argument is not None:
                parser.error("services takes only DESKTOP")
            print("\n".join(services(args.desktop, family, args.distro)))
        elif args.command == "property":
            allowed = {"rootfs_size", "session", "display_manager", "service"}
            if args.argument not in allowed:
                parser.error("property requires one of: rootfs_size, session, display_manager, service")
            print(profile_data(args.desktop, family, args.distro)[args.argument])
        elif args.command == "account":
            if args.argument is not None:
                parser.error("account takes only DESKTOP")
            print(json.dumps(daemon_account(args.desktop, family, args.distro), sort_keys=True))
        else:
            if not args.argument:
                parser.error("manifest requires OUTPUT")
            output = Path(args.argument)
            output.parent.mkdir(parents=True, exist_ok=True)
            write_document(output,
                           json.dumps(manifest(args.desktop, family, args.distro), indent=2, sort_keys=True) + "\n")
            print(output)
    except (OSError, ValueError) as error:
        parser.exit(1, f"[FAIL] {error}\n")


if __name__ == "__main__":
    main()
