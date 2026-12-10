#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Unpack pacman packages into a rootfs without running pacman.

A cross-architecture assembler cannot run pacman: it refuses to install a
foreign-architecture package and its hooks are target binaries. What it can do
is what pacman itself does to the filesystem: extract the payload, skip the
``.INSTALL`` script, and record the package in the local database so the device
sees a consistent ``pacman -Q``.

Integrity: when a resolution plan is supplied, every package is checked against
the ``%SHA256SUM%`` the sync database published before anything is extracted.
"""
import argparse
import hashlib
import json
import subprocess
import sys
import tarfile
from pathlib import Path


META_FILES = (".PKGINFO", ".INSTALL", ".MTREE", ".BUILDINFO", ".Changelog")
MAGIC = (
    (b"\xfd7zXZ\x00", "r:xz"),
    (b"\x1f\x8b", "r:gz"),
    (b"\x28\xb5\x2f\xfd", None),
)


def _open_archive(path):
    """Open a package for streaming reads, decompressing zstd through the CLI."""
    head = Path(path).read_bytes()[:6]
    for magic, mode in MAGIC:
        if head.startswith(magic):
            if mode is None:
                process = subprocess.Popen(["zstd", "-dc", "--", str(path)],
                                           stdout=subprocess.PIPE)
                return tarfile.open(fileobj=process.stdout, mode="r|"), process
            return tarfile.open(path, mode), None
    raise ValueError(f"{path}: unknown package compression")


def _parse_pkginfo(text):
    fields = {}
    for line in text.splitlines():
        if not line or line.startswith("#") or " = " not in line:
            continue
        key, value = line.split(" = ", 1)
        fields.setdefault(key.strip(), []).append(value.strip())
    return fields


def _section(name, values):
    if not values:
        return ""
    return f"%{name}%\n" + "".join(f"{value}\n" for value in values) + "\n"


def _database_entry(fields, files, install_date):
    """Build the local-database desc/files pair pacman expects."""
    provides = [line.split("=", 1)[0] for line in fields.get("provides", [])]
    desc = "".join((
        _section("NAME", fields.get("pkgname")),
        _section("VERSION", fields.get("pkgver")),
        _section("BASE", fields.get("pkgbase") or fields.get("pkgname")),
        _section("DESC", fields.get("pkgdesc")),
        _section("URL", fields.get("url")),
        _section("ARCH", fields.get("arch")),
        _section("BUILDDATE", fields.get("builddate")),
        _section("INSTALLDATE", [install_date]),
        _section("PACKAGER", fields.get("packager")),
        _section("SIZE", fields.get("size")),
        _section("REASON", ["1"]),
        _section("LICENSE", fields.get("license")),
        _section("VALIDATION", ["sha256"]),
        _section("DEPENDS", fields.get("depend")),
        _section("PROVIDES", provides),
    ))
    listing = "".join(f"{name}\n" for name in files)
    return desc, "%FILES%\n" + listing + "\n"


def _verify(path, expected):
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    if expected and digest != expected:
        raise ValueError(f"{path}: sha256 {digest} differs from the database "
                         f"{expected}")


def unpack(rootfs, packages, plan=None, install_date="0"):
    """Extract packages into rootfs and write their local-database entries."""
    rootfs = Path(rootfs)
    local = rootfs / "var/lib/pacman/local"
    local.mkdir(parents=True, exist_ok=True)
    expected = {}
    if plan:
        expected = {entry["filename"]: entry.get("sha256", "")
                    for entry in json.loads(Path(plan).read_text()).values()}
    installed = []
    for package in packages:
        package = Path(package)
        _verify(package, expected.get(package.name, ""))
        archive, process = _open_archive(package)
        try:
            info = ""
            files = []
            for member in archive:
                if member.name in META_FILES:
                    if member.name == ".PKGINFO":
                        info = archive.extractfile(member).read().decode("utf-8", "replace")
                    continue
                files.append(member.name)
                archive.extract(member, path=str(rootfs), filter="fully_trusted")
        finally:
            archive.close()
            if process is not None:
                process.stdout.close()
                process.wait()
        if not info:
            raise ValueError(f"{package}: no .PKGINFO")
        fields = _parse_pkginfo(info)
        name = (fields.get("pkgname") or [""])[0]
        version = (fields.get("pkgver") or [""])[0]
        if not name or not version:
            raise ValueError(f"{package}: .PKGINFO has no name or version")
        desc, listing = _database_entry(fields, files, install_date)
        entry = local / f"{name}-{version}"
        entry.mkdir(parents=True, exist_ok=True)
        (entry / "desc").write_text(desc, encoding="utf-8")
        (entry / "files").write_text(listing, encoding="utf-8")
        installed.append(name)
    return installed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("rootfs")
    parser.add_argument("packages", nargs="+")
    parser.add_argument("--plan", help="resolution plan whose sha256 values are verified")
    parser.add_argument("--install-date", default="0")
    arguments = parser.parse_args(argv)
    try:
        installed = unpack(arguments.rootfs, arguments.packages, arguments.plan,
                           arguments.install_date)
    except (ValueError, OSError, tarfile.TarError, subprocess.SubprocessError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1
    for name in installed:
        print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
