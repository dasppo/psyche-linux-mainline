#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Install passive modem userspace and disable automatic activation."""
import argparse
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
OVERLAY = ROOT / "nura_pmaports/rootfs/modem"
AUTOSTART = {
    "modemmanager", "ofono", "rmtfs", "pd-mapper", "81voltd", "openimsd", "q6voiced",
    "msm-modem-uim-selection", "msm-modem-wwan-port",
}


def contained(root, path):
    target = root / path
    if not target.resolve().is_relative_to(root):
        raise ValueError(f"Path escapes the staged rootfs: {target}")
    return target


def install(root):
    for parent in ("etc", "usr"):
        for source in sorted((OVERLAY / parent).rglob("*")):
            if not source.is_file() or "__pycache__" in source.parts:
                continue
            dest = contained(root, source.relative_to(OVERLAY))
            if dest.is_symlink():
                raise ValueError(f"Refusing overlay symlink destination: {dest}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
    for level in contained(root, "etc/runlevels").iterdir():
        if level.is_symlink() or not level.is_dir():
            raise ValueError(f"Unexpected OpenRC runlevel: {level}")
        for service in level.iterdir():
            if service.name.lower() in AUTOSTART:
                if not service.is_symlink():
                    raise ValueError(f"Unexpected OpenRC service file: {service}")
                service.unlink()
    service = contained(root, "usr/share/dbus-1/system-services/org.freedesktop.ModemManager1.service")
    if service.is_symlink():
        raise ValueError(f"Unexpected D-Bus service symlink: {service}")
    if service.is_file():
        service.rename(contained(root, "etc/psyche-modem/org.freedesktop.ModemManager1.service.disabled"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rootfs", type=Path)
    arg = parser.parse_args().rootfs
    root = arg.resolve()
    if (arg.is_symlink() or root.name != "rootfs" or not root.parent.name.startswith(".rootfs.")
            or root.parent.stat().st_mode & 0o077 or not contained(root, "etc/apk").is_dir()):
        parser.error("expected a rootfs inside a protected staging directory")
    install(root)
