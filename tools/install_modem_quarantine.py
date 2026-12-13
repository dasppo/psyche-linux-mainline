#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Install passive modem tools in an offline rootfs.

Without --distro, use the Alpine/OpenRC assembler's quarantine step. With
--distro, use a private .dpkg.*/root or .pacman.*/root diagnostic tree with
etc/psyche-distro and configured systemd packages. Use an exclusively owned,
unmounted tree with standard service search paths and no modem managers.
The static checks cannot audit arbitrary scripts, generators or future package
changes. The observer needs Python 3 and uses qrtr-lookup for live discovery.
"""
import argparse
from contextlib import ExitStack
import json
import os
import re
import shutil
import stat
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
    """Apply the Alpine assembler's OpenRC quarantine only."""
    if (root.name != "rootfs" or not root.parent.name.startswith(".rootfs.")
            or not all(_directory(root / name) for name in (".", "etc", "etc/apk", "etc/runlevels"))
            or _info(root / "etc/psyche-distro")):
        raise ValueError("Expected an Alpine/OpenRC staging tree")
    for parent in ("etc", "usr"):
        for source in sorted((OVERLAY / parent).rglob("*")):
            if not source.is_file() or "__pycache__" in source.parts:
                continue
            relative = source.relative_to(OVERLAY)
            dest = contained(root, relative)
            if dest.is_symlink():
                raise ValueError(f"Refusing overlay symlink destination: {dest}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
            # The checkout's group permissions depend on the builder's umask.
            if relative.as_posix() in PAYLOAD:
                dest.chmod(PAYLOAD[relative.as_posix()])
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


SYSTEMD_DISTROS = ("debian", "ubuntu", "arch")
POLICY = "etc/psyche-modem/policy.json"
PAYLOAD = {
    "etc/modprobe.d/psyche-modem-quarantine.conf": 0o644,
    "etc/NetworkManager/conf.d/80-psyche-modem-no-autoconnect.conf": 0o644,
    POLICY: 0o644,
    "usr/local/lib/psyche-modem/psyche_modem.py": 0o644,
    "usr/local/sbin/psyche-modem-observe": 0o755,
}
CONFIG_NAMES = {Path(path).name for path in PAYLOAD if path.endswith(".conf")}
CONFLICTS = AUTOSTART | {
    "imsd", "ofonod", "modemmanager1", "qcom-baseband-profile-manager",
    "networkmanager-wwan", "mhi_pci_generic", "psyche-dpkg-configure",
}
MANAGER = re.compile(r"(?<![a-z0-9])(?:" + "|".join(sorted(CONFLICTS)) + r")(?![a-z0-9])", re.I)
PROXY = re.compile(r"\b(?:qmi|mbim)-proxy\b", re.I)


def _check_conflict(value, path, *, activation=False):
    text = re.sub(r"mhi[-_]pci[-_]generic", "mhi_pci_generic", value, flags=re.I)
    if MANAGER.search(text) or (activation and PROXY.search(text)):
        raise ValueError(f"Conflicting modem or startup configuration: {path}")


def _info(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _directory(path):
    info = _info(path)
    if info is None:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Expected a real directory: {path}")
    return True


def _children(directory):
    return directory.iterdir() if _directory(directory) else ()


def _read(path):
    limit = 32 * 1024 * 1024
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        raise ValueError(f"Expected a single-link regular file: {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(info, os.fstat(fd)):
            raise ValueError(f"File changed during inspection: {path}")
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError(f"File changed during inspection: {path}")
        return data


def _check_mounts(root):
    # Include bind mounts, which cannot be identified by st_dev alone.
    base = os.fsencode(root.parent)
    records = Path("/proc/self/mountinfo").read_bytes().splitlines()
    if not records:
        raise ValueError("Missing mount information")
    for line in records:
        fields = line.split()
        if len(fields) < 6:
            raise ValueError("Malformed mount information")
        mount = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), fields[4])
        if mount == base or mount.startswith(base + b"/"):
            raise ValueError("Mounted staging tree")


def _check_runtime(root, directory):
    for entry in _children(directory):
        name = entry.relative_to(root).as_posix()
        mode = entry.lstat().st_mode
        if stat.S_ISDIR(mode) and name != "run/systemd/system":
            _check_runtime(root, entry)
        elif name in ("dev/null", "run/adduser") and stat.S_ISREG(mode):
            continue
        elif name == "run/shm" and stat.S_ISLNK(mode) and os.readlink(entry) == "/dev/shm":
            continue
        else:
            raise ValueError(f"Unexpected runtime entry: {name}")


def _check_tree(root, manager, distro):
    if (root.anchor != "/" or root.name != "root" or ".." in root.parts
            or not re.fullmatch(rf"\.{manager}\.[\w-]+", root.parent.name)):
        raise ValueError(f"Expected .{manager}.*/root staging layout")
    for directory in (*reversed(root.parents), root):
        if not _directory(directory):
            raise ValueError("Missing staging directory")
    parent = root.parent.lstat()
    if (stat.S_IMODE(parent.st_mode) != 0o700 or parent.st_uid != os.geteuid()
            or root.lstat().st_uid != os.geteuid() or root.lstat().st_mode & 0o022):
        raise ValueError("Expected a private staging directory owned by the caller")

    _check_mounts(root)
    for name in ("dev", "run"):
        _check_runtime(root, root / name)
    for name in ("proc", "sys"):
        if any(_children(root / name)):
            raise ValueError(f"Nonempty runtime directory: {name}")
    for name in ("etc", "usr", "usr/lib", "etc/systemd", "etc/systemd/system",
                 "usr/lib/systemd", "usr/lib/systemd/system", "var", "var/lib"):
        if not _directory(root / name):
            raise ValueError(f"Missing systemd staging directory: {name}")
    if _read(root / "etc/psyche-distro") != (distro + "\n").encode():
        raise ValueError("Staged distribution does not match --distro")
    other = "pacman" if manager == "dpkg" else "dpkg"
    for name in ("etc/apk", "etc/runlevels", f"var/lib/{other}"):
        if _info(root / name) is not None:
            raise ValueError(f"Incompatible rootfs entry: {name}")


def _check_packages(root, manager):
    database = root / "var/lib" / manager
    if not _directory(database):
        raise ValueError(f"Missing {manager} database")
    packages = set()
    if manager == "dpkg":
        from deb_closure import parse_index
        records = parse_index(_read(database / "status").decode())
        for name, entries in records.items():
            _check_conflict(name, database)
            for entry in entries:
                status = entry.get("Status", "").split()
                if status[1:] == ["ok", "installed"]:
                    packages.add(name)
                elif status[1:] not in (["ok", "not-installed"], ["ok", "config-files"]):
                    raise ValueError("Incomplete dpkg configuration")
        if any(_children(database / "updates")):
            raise ValueError("Unfinished dpkg transaction")
        lists = [entry for entry in _children(database / "info") if entry.suffix == ".list"]
        if not packages <= {entry.stem.split(":")[0] for entry in lists}:
            raise ValueError("Missing dpkg file lists")
    else:
        from pacman_closure import parse_sections
        if any(_info(path) for path in (database / "db.lck", database / "local/db.lck")
               if _directory(path.parent)):
            raise ValueError("Unfinished pacman transaction")
        lists = []
        for entry in _children(database / "local"):
            if entry.name == "ALPM_DB_VERSION":
                continue
            if not _directory(entry):
                raise ValueError("Missing pacman record")
            record = parse_sections(_read(entry / "desc").decode())
            name, = record.get("NAME", ())
            version, = record.get("VERSION", ())
            if entry.name != f"{name}-{version}":
                raise ValueError("Inconsistent pacman record")
            _check_conflict(name, database)
            packages.add(name)
            lists.append(entry / "files")
    if "systemd" not in packages:
        raise ValueError("Missing configured systemd package")
    for listing in lists:
        for line in _read(listing).decode().splitlines():
            if line.lstrip("./") in PAYLOAD:
                raise ValueError("A package owns a modem overlay destination")


def _scan(root, directory, unit_dirs=(), *, dbus_peer=None):
    for entry in _children(directory):
        if entry.name in CONFIG_NAMES:
            raise ValueError(f"Conflicting quarantine policy: {entry}")
        _check_conflict(entry.name, entry, activation=True)
        mode = entry.lstat().st_mode
        if stat.S_ISDIR(mode):
            _scan(root, entry, unit_dirs)
        elif stat.S_ISLNK(mode):
            target = os.readlink(entry)
            _check_conflict(target, entry, activation=True)
            if target == "/dev/null":
                continue
            # Inspect alias text only. The target directory is scanned separately.
            guest = Path("/") / entry.relative_to(root)
            dest = Path(os.path.normpath(guest.parent / target))
            if (dbus_peer is not None and entry.suffix == ".service"
                    and target == f"../{dbus_peer.name}/{entry.name}"
                    and _directory(dbus_peer) and stat.S_ISREG((dbus_peer / entry.name).lstat().st_mode)):
                continue
            if guest == Path("/etc/modules-load.d/modules.conf") and dest == Path("/etc/modules"):
                continue
            if (guest.parent == Path("/etc/init.d") or re.fullmatch(r"/etc/rc[0-6S]\.d", str(guest.parent))):
                if dest.parent == Path("/etc/init.d"):
                    continue
            if (entry.suffix in (".service", ".target", ".socket", ".timer", ".path",
                                 ".mount", ".automount", ".slice", ".swap")
                    and dest.suffix == entry.suffix and dest.parent in unit_dirs):
                continue
            raise ValueError(f"Unsupported activation symlink: {entry}")
        elif directory == root / "etc/init.d":
            # Legacy SysV scripts can carry non-UTF-8 author comments. Keep
            # scanning their ASCII names and decode command lines strictly.
            data = _read(entry)
            if b"\0" in data:
                raise ValueError(f"Unexpected binary init script: {entry}")
            for line in data.split(b"\n"):
                errors = "surrogateescape" if line.lstrip(b" \t").startswith(b"#") else "strict"
                _check_conflict(line.decode(errors=errors), entry, activation=True)
        else:
            _check_conflict(_read(entry).decode(), entry, activation=True)


def _check_activation(root):
    prefixes = ["etc", "usr/local/lib", "usr/lib"]
    for name in ("usr/local", "usr/local/lib", "usr/local/share", "usr/share", "etc/init.d"):
        _directory(root / name)
    for name, aliases in {"lib": ("usr/lib",), "bin": ("usr/bin",),
                          "sbin": ("usr/sbin", "usr/bin"), "usr/sbin": ("bin", "usr/bin")}.items():
        directory = root / name
        if directory.is_symlink():
            target = Path("/") / Path(name).parent / os.readlink(directory)
            if target not in {Path("/") / alias for alias in aliases}:
                raise ValueError(f"Unexpected merged-usr link: {name}")
        elif name == "lib":
            prefixes.append(name)
        else:
            for entry in _children(directory):
                _check_conflict(entry.name, entry)
    for name in ("usr/bin", "usr/libexec", "usr/local/bin", "usr/local/sbin", "usr/local/libexec"):
        for entry in _children(root / name):
            _check_conflict(entry.name, entry)
    units = [Path("/") / prefix / "systemd" / kind for prefix in prefixes
             for kind in ("system", "user", "system.control", "user.control", "system.attached", "user.attached")]
    for prefix in prefixes:
        _directory(root / prefix)
        _directory(root / prefix / "systemd")
        _directory(root / prefix / "udev")
        for folder in ("modules-load.d", "modprobe.d", "udev/rules.d"):
            _scan(root, root / prefix / folder)
        network = root / prefix / "NetworkManager"
        if _directory(network):
            configs = list(_children(network / "conf.d"))
            if _info(network / "NetworkManager.conf"):
                configs.append(network / "NetworkManager.conf")
            for config in configs:
                if config.suffix == ".conf" and (config.name in CONFIG_NAMES or
                        re.search(rb"wwan|^\s*managed\s*=\s*(?:1|yes|true)", _read(config), re.I | re.M)):
                    raise ValueError(f"Conflicting NetworkManager policy: {config}")
    aliases = units + [Path("/lib/systemd/system"), Path("/lib/systemd/user")]
    for unit in units:
        _scan(root, root / unit.relative_to("/"), aliases)
    for prefix in (*prefixes, "usr/share", "usr/local/share"):
        base = root / prefix / "dbus-1"
        if _directory(base):
            _scan(root, base / "services", dbus_peer=base / "system-services")
            _scan(root, base / "system-services", dbus_peer=base / "services")
            for name in ("system.d", "session.d"):
                _scan(root, base / name)
    if _info(root / "etc/init.d/psyche-usb"):
        raise ValueError("OpenRC gadget service in systemd tree")
    _scan(root, root / "etc/init.d")
    for level in "0123456S":
        _scan(root, root / f"etc/rc{level}.d")
    modules = root / "etc/modules"
    if _info(modules):
        _check_conflict(_read(modules).decode(), modules)


def _payload():
    data = {}
    for name in PAYLOAD:
        source = OVERLAY / name
        for parent in reversed(source.relative_to(ROOT).parents):
            _directory(ROOT / parent)
        data[name] = _read(source)
    # Only share policy flags. Image selection is specific to the assembler.
    policy = json.loads(data[POLICY])
    flags = {key: policy.get(key) for key in ("mhi_autoload", "modemmanager_autostart", "ims_autostart")}
    if any(value is not False for value in flags.values()):
        raise ValueError("Expected default-off modem policy")
    data[POLICY] = (json.dumps(flags, indent=2) + "\n").encode()
    return data


def _publish(root, data, identity):
    """Create only new files, with no symlink traversal even during commit."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    with ExitStack() as opened, ExitStack() as rollback:
        root_fd = os.open("/", flags)
        opened.callback(os.close, root_fd)
        for part in root.parts[1:]:
            root_fd = os.open(part, flags, dir_fd=root_fd)
            opened.callback(os.close, root_fd)
        if not os.path.samestat(identity, os.fstat(root_fd)):
            raise ValueError("Staging tree changed during inspection")
        for name, contents in data.items():
            directory = root_fd
            for part in Path(name).parent.parts:
                try:
                    child = os.open(part, flags, dir_fd=directory)
                except FileNotFoundError:
                    os.mkdir(part, 0o755, dir_fd=directory)
                    rollback.callback(os.rmdir, part, dir_fd=directory)
                    child = os.open(part, flags, dir_fd=directory)
                opened.callback(os.close, child)
                directory = child
            leaf = Path(name).name
            fd = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            rollback.callback(os.unlink, leaf, dir_fd=directory)
            with os.fdopen(fd, "wb") as out:
                out.write(contents)
                out.flush()
                os.fchmod(fd, PAYLOAD[name])
        rollback.pop_all()


def install_systemd(root, distro):
    """Stage a fresh passive overlay without changing any existing file or unit."""
    import distro_profile
    if distro not in SYSTEMD_DISTROS:
        raise ValueError("Expected a supported systemd distribution")
    manager = distro_profile.profile_data(distro)["package_manager"]
    root = Path(root).absolute()
    _check_tree(root, manager, distro)
    identity = root.lstat()
    _check_packages(root, manager)
    _check_activation(root)
    data = _payload()
    for name in data:
        for parent in reversed(Path(name).parents):
            if not _directory(root / parent):
                break
        else:
            if _info(root / name) is not None:
                raise ValueError(f"Existing overlay destination: {name}")
    _publish(root, data, identity)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("rootfs", type=Path)
    parser.add_argument("--distro", choices=SYSTEMD_DISTROS,
                        help="opt into the standalone systemd diagnostic overlay")
    args = parser.parse_args(argv)
    arg = args.rootfs
    try:
        if args.distro:
            install_systemd(arg, args.distro)
            return
        root = arg.resolve()
        if (arg.is_symlink() or root.name != "rootfs" or not root.parent.name.startswith(".rootfs.")
                or root.parent.stat().st_mode & 0o077 or not contained(root, "etc/apk").is_dir()):
            parser.error("expected a rootfs inside a protected staging directory")
        install(root)
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
