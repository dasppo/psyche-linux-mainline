#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Unpack foreign-architecture .debs into a staging rootfs without dpkg.

``dpkg --unpack`` runs a package's pre-installation script, and on a
cross-architecture image that script is a target binary: dpkg then either fails
to chroot or fails to exec it. What an offline assembler actually needs is the
payload, the control metadata and a database entry, so this helper does exactly
those three things and leaves the package in the ``unpacked`` state for the
first-boot unit to configure on the device.

The status stanza is written in dpkg's own field order and includes the
conffiles list, so a later ``dpkg --configure -a`` sees a database it accepts.
"""
import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


# dpkg requires these fields in this order before it will parse a stanza.
LEADING = ("Package", "Status", "Priority", "Section", "Installed-Size",
           "Maintainer", "Architecture", "Multi-Arch", "Source", "Version",
           "Replaces", "Provides", "Depends", "Pre-Depends", "Recommends",
           "Suggests", "Breaks", "Conflicts", "Description")


def control_fields(deb):
    """Return the control fields of a .deb as an ordered dict."""
    result = subprocess.run(["dpkg-deb", "--field", str(deb)], check=True,
                            capture_output=True)
    fields = {}
    current = None
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        if line[:1] in (" ", "\t") and current:
            fields[current] += "\n" + line
        elif ": " in line:
            current, value = line.split(": ", 1)
            fields[current] = value
    return fields


def conffiles(deb):
    """Return the declared conffiles of a .deb."""
    result = subprocess.run(["dpkg-deb", "--info", str(deb), "conffiles"],
                            capture_output=True)
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.decode().splitlines() if line.strip()]


def stanza(deb):
    """Return the status stanza for one archive."""
    fields = control_fields(deb)
    for required in ("Package", "Version", "Architecture"):
        if required not in fields:
            raise ValueError(f"{deb}: control file has no {required} field")
    ordered = {}
    for key in LEADING:
        if key == "Status":
            ordered[key] = "install ok unpacked"
        elif key in fields:
            ordered[key] = fields[key]
    for key, value in fields.items():
        ordered.setdefault(key, value)
    declared = conffiles(deb)
    if declared:
        ordered["Conffiles"] = "\n" + "\n".join(f" {path} newconffile" for path in declared)
    return "".join(f"{key}: {value}\n" for key, value in ordered.items())


def extract_payload(deb, rootfs):
    """Extract the data archive with its own owners and modes.

    ``dpkg-deb --extract`` throws the archive's ownership away because it cannot
    chown as an unprivileged process, which would leave every unpacked package
    owned by root:root in the image. ``--fsys-tarfile`` hands back the data
    archive itself, so extracting it inside the assembler's fakeroot session
    keeps the numeric owners and the setuid/setgid modes.

    ``--keep-directory-symlink`` matters on a merged-/usr rootfs: Debian's
    systemd package ships its units as ``./lib/systemd/...``, and tar would
    otherwise replace the ``/lib -> usr/lib`` symlink with a real directory,
    leaving systemd unable to find its own units.
    """
    archive = subprocess.run(["dpkg-deb", "--fsys-tarfile", str(deb)], check=True,
                             capture_output=True)
    with tempfile.TemporaryFile() as handle:
        handle.write(archive.stdout)
        handle.seek(0)
        subprocess.run(["tar", "-xpf", "-", "-C", str(rootfs), "--numeric-owner",
                        "--delay-directory-restore", "--keep-directory-symlink"],
                       stdin=handle, check=True, capture_output=True)


def unpack(rootfs, deb):
    """Extract one archive's payload and record it in the dpkg database."""
    rootfs = Path(rootfs)
    deb = Path(deb)
    status = rootfs / "var/lib/dpkg/status"
    if not status.is_file():
        raise ValueError(f"{status} does not exist; {rootfs} is not a dpkg rootfs")
    fields = control_fields(deb)
    package = fields["Package"]
    with tempfile.TemporaryDirectory() as work:
        control = Path(work) / "control"
        subprocess.run(["dpkg-deb", "--control", str(deb), str(control)], check=True,
                       capture_output=True)
        info = rootfs / "var/lib/dpkg/info"
        info.mkdir(parents=True, exist_ok=True)
        for entry in sorted(control.iterdir()):
            if entry.name in ("control", "md5sums", "conffiles"):
                continue
            # dpkg stores maintainer scripts as <package>.<script>; keeping them
            # is what lets the first boot configure the package.
            shutil.copy2(entry, info / f"{package}.{entry.name}")
            (info / f"{package}.{entry.name}").chmod(0o755)
        md5sums = control / "md5sums"
        if md5sums.is_file():
            shutil.copy2(md5sums, info / f"{package}.md5sums")
    extract_payload(deb, rootfs)
    with status.open("a") as handle:
        handle.write("\n" + stanza(deb))
    return package


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("rootfs")
    parser.add_argument("debs", nargs="+")
    arguments = parser.parse_args(argv)
    try:
        for deb in arguments.debs:
            print(f"[OK] unpacked {unpack(arguments.rootfs, deb)}")
    except (ValueError, subprocess.CalledProcessError, OSError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
