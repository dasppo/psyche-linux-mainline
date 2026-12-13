#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Plan and safely commit the narrow GNOME user dconf migration.

Only the standard editable user database is accepted. Profiles using system
databases are rejected because their compiled lock tables are outside the
validated input subset. The target setting is updated by :mod:`gnome_dconf`;
every unsupported profile, path type or owner is rejected before the installer
changes the rootfs. Existing Mutter monitor settings are left untouched because
no verified layout seed is part of the Ubuntu base image. The caller must own
an offline staging tree exclusively throughout preflight, apply and audit;
runtime-path checks and snapshot comparisons do not provide a writer lock.
"""
from dataclasses import dataclass
import hashlib
import os
import re
import stat
import sys
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath

import gnome_dconf


SCALING_KEY = gnome_dconf.SCALING_KEY
DB_RELATIVE = (".config", "dconf", "user")
PROFILE = "/etc/dconf/profile/user"
FALLBACK_PROFILES = ("/usr/local/share/dconf/profile/user",
                     "/usr/share/dconf/profile/user")
MAX_PROFILE = 64 * 1024
_COMPONENT = re.compile(r"[A-Za-z0-9_.-]+\Z", re.ASCII)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _ancestors(path):
    parts = PurePosixPath(path).parts
    return tuple("/" + "/".join(parts[1:index]) for index in range(1, len(parts)))


def _check_directory_chain(path, stat_info, link_target, children, owner=None,
                           exact_mode=None, private=False, allow_missing=False):
    """Validate every existing component without accepting an in-root symlink."""
    for current in ("/", *_ancestors(path), path):
        if link_target(current) is not None:
            raise ValueError(f"Refusing a symlink in the GNOME settings path: {current}")
        metadata = stat_info(current)
        if metadata is None:
            _require(allow_missing, f"Missing GNOME settings directory: {current}")
            return False
        _require(children(current) is not None,
                 f"GNOME settings path component is not a directory: {current}")
        if current == path:
            if owner is not None:
                _require(metadata[1:] == owner,
                         f"GNOME settings directory has the wrong owner: {current}")
            if exact_mode is not None:
                _require(metadata[0] == exact_mode,
                         f"GNOME settings directory has the wrong mode: {current}")
            if private:
                _require(metadata[0] & 0o022 == 0,
                         f"GNOME settings directory is writable by another account: {current}")
    return True


def _regular(read, stat_info, link_target, children, path, owner, modes, maximum,
             with_metadata=False):
    """Read verified bytes, optionally retaining the validated metadata snapshot."""
    if link_target(path) is not None:
        raise ValueError(f"Refusing a GNOME settings symlink: {path}")
    metadata = stat_info(path)
    if metadata is None:
        return None
    _require(children(path) is None,
             f"GNOME settings file must be a single-link regular file: {path}")
    _require(metadata[1:] == owner and metadata[0] in modes,
             f"GNOME settings file has the wrong owner or mode: {path}")
    data = read(path)
    _require(data is not None and len(data) <= maximum,
             f"GNOME settings file is missing or too large: {path}")
    return (data, metadata) if with_metadata else data


def _parse_profile(data):
    try:
        text = data.decode("ascii")
    except UnicodeError:
        raise ValueError("The dconf user profile is not plain ASCII") from None
    entries = []
    for line in text.split("\n"):
        if line.endswith("\r"):
            line = line[:-1]
        _require(not any((ord(character) < 0x20 and character != "\t") or
                         ord(character) == 0x7f for character in line),
                 "The dconf user profile contains an unsupported control character")
        value = line.strip(" \t")
        if not value or value.startswith("#"):
            continue
        if value == "user-db:user":
            entries.append(("user", "user"))
        elif value.startswith("system-db:") and _COMPONENT.fullmatch(value[10:]):
            entries.append(("system", value[10:]))
        else:
            raise ValueError("The dconf user profile contains an unsupported database")
    _require(entries and entries[0] == ("user", "user") and
             sum(kind == "user" for kind, _ in entries) == 1 and
             len(entries) <= 32 and
             len({name for kind, name in entries if kind == "system"}) ==
             sum(kind == "system" for kind, _ in entries),
             "The dconf profile must keep one editable user database first")
    _require(not any(kind == "system" for kind, _ in entries),
             "GNOME settings migration refuses system dconf databases")


def _reject_runtime_profiles(stat_info, link_target, children, uid):
    runtime_paths = (
        (f"/run/dconf/user/{uid}", "/run/dconf/user"),
        (f"/run/user/{uid}/dconf/profile", f"/run/user/{uid}/dconf"),
        (f"/run/user/{uid}/dconf/user", f"/run/user/{uid}/dconf"),
    )
    for path, parent in runtime_paths:
        _check_directory_chain(parent, stat_info, link_target, children,
                               allow_missing=True)
        if link_target(path) is not None or stat_info(path) is not None:
            raise ValueError("A runtime dconf profile or mandatory database is present")


def _profile_databases(read, stat_info, link_target, children, uid):
    # Runtime sources precede persistent profiles in dconf's profile selection.
    _reject_runtime_profiles(stat_info, link_target, children, uid)
    for directory in ("/etc", "/etc/dconf", "/etc/dconf/profile"):
        _check_directory_chain(directory, stat_info, link_target, children,
                               owner=(0, 0) if directory == "/etc/dconf/profile" else None,
                               private=True, allow_missing=True)
    data = _regular(read, stat_info, link_target, children, PROFILE, (0, 0),
                    (0o644, 0o640, 0o600), MAX_PROFILE)
    if data is not None:
        _parse_profile(data)
        return ()

    # dconf falls back to XDG_DATA_DIRS when /etc has no profile. Inspect each
    # standard system location so a profile cannot hide in the fallback tree.
    for path in FALLBACK_PROFILES:
        directory = str(PurePosixPath(path).parent)
        _check_directory_chain(directory, stat_info, link_target, children,
                               owner=(0, 0), private=True, allow_missing=True)
        fallback = _regular(read, stat_info, link_target, children, path, (0, 0),
                            (0o644, 0o640, 0o600), MAX_PROFILE)
        if fallback is not None:
            _parse_profile(fallback)
    return ()


def _validate_layout_file(read, stat_info, link_target, children, account):
    home = account["home"]
    config = home + "/.config"
    path = config + "/monitors.xml"
    _check_directory_chain(config, stat_info, link_target, children,
                           owner=(account["uid"], account["gid"]), private=True,
                           allow_missing=True)
    data = _regular(read, stat_info, link_target, children, path,
                    (account["uid"], account["gid"]), (0o600, 0o640, 0o644),
                    1024 * 1024)
    if data is not None:
        metadata = stat_info(path)
        _require(metadata[0] & 0o022 == 0,
                 "The existing Mutter monitor configuration is writable by another account")
        upper = data.upper()
        _require(b"<!DOCTYPE" not in upper and b"<!ENTITY" not in upper,
                 "Mutter monitor configuration must not declare DTDs or entities")
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            raise ValueError("Existing Mutter monitor configuration is not well-formed XML") from None
        _require(root.tag == "monitors" and root.get("version") in ("1", "2") and
                 all(child.tag == "configuration" for child in root),
                 "Existing Mutter monitor configuration has an unsupported document shape")
    return data


@dataclass(frozen=True)
class Plan:
    home: str
    uid: int
    gid: int
    old_database: bytes | None
    old_database_mode: int | None
    new_database: bytes
    backup_name: str | None

    @property
    def changed(self):
        return self.old_database != self.new_database


def _require_supported_home(home):
    _require(isinstance(home, str) and
             re.fullmatch(r"/home/[a-z_][a-z0-9_-]{0,30}", home) is not None,
             "GNOME settings migration requires a /home/<user> directory")


def preflight(read, stat_info, link_target, children, account):
    """Validate an exclusively owned offline tree before any mutation."""
    uid, gid, home = (account[name] for name in ("uid", "gid", "home"))
    _require_supported_home(home)
    config = home + "/.config"
    dconf_directory = config + "/dconf"
    for directory in (home, config):
        _check_directory_chain(directory, stat_info, link_target, children,
                               owner=(uid, gid), private=True, allow_missing=True)
    dconf_exists = _check_directory_chain(
        dconf_directory, stat_info, link_target, children, owner=(uid, gid),
        exact_mode=0o700, private=True, allow_missing=True)
    _profile_databases(read, stat_info, link_target, children, uid)
    old = None
    old_mode = None
    backup_name = None
    if dconf_exists:
        existing = _regular(read, stat_info, link_target, children,
                            home + "/" + "/".join(DB_RELATIVE), (uid, gid),
                            (0o600, 0o644), 8 * 1024 * 1024, with_metadata=True)
        if existing is not None:
            old, metadata = existing
            old_mode = metadata[0]
        if old is None and link_target(home + "/" + "/".join(DB_RELATIVE)) is not None:
            raise ValueError("Refusing a symlink at the dconf user database")
    layout = _validate_layout_file(read, stat_info, link_target, children, account)
    # The XML shape is validated above, but its bytes are deliberately not
    # rewritten: there is no verified monitor-layout seed in the source rootfs,
    # and the user's existing choice must remain authoritative.
    del layout
    new = gnome_dconf.scale_database(old)
    if old is not None and old != new:
        backup_name = "user.backup-" + hashlib.sha256(old).hexdigest()
        backup_path = dconf_directory + "/" + backup_name
        existing = _regular(read, stat_info, link_target, children, backup_path,
                            (uid, gid), (0o600,), 8 * 1024 * 1024)
        _require(existing is None or existing == old,
                 "A hash-named dconf backup already exists with different contents")
    return Plan(home, uid, gid, old, old_mode, new, backup_name)


def _open_directory(root_fd, parts):
    current = os.dup(root_fd)
    try:
        for part in parts:
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=current)
            os.close(current)
            current = following
        return current
    except BaseException:
        os.close(current)
        raise


def _read_at(directory_fd, name, owner, mode, maximum):
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory_fd)
    with os.fdopen(descriptor, "rb") as source:
        metadata = os.fstat(source.fileno())
        _require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1 and
                 (metadata.st_uid, metadata.st_gid) == owner and
                 stat.S_IMODE(metadata.st_mode) == mode and metadata.st_size <= maximum,
                 "A dconf file changed type, owner, mode or link count during commit")
        data = source.read(maximum + 1)
        _require(len(data) <= maximum, "A dconf file grew beyond its supported size")
        return data


def _write_new_at(directory_fd, name, data, owner, mode):
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         mode, dir_fd=directory_fd)
    try:
        os.fchown(descriptor, *owner)
        os.fchmod(descriptor, mode)
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            _require(written > 0, "A dconf file write made no progress")
            view = view[written:]
        os.fsync(descriptor)
        metadata = os.fstat(descriptor)
        _require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1 and
                 (metadata.st_uid, metadata.st_gid) == owner and
                 stat.S_IMODE(metadata.st_mode) == mode,
                 "A newly written dconf file failed metadata verification")
    except BaseException as original_error:
        cleanup_errors = []
        try:
            os.close(descriptor)
        except OSError as error:
            cleanup_errors.append(error)
        try:
            os.unlink(name, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
        except OSError as error:
            cleanup_errors.append(error)
        if hasattr(original_error, "add_note"):
            for error in cleanup_errors:
                original_error.add_note(f"GNOME settings write cleanup also failed: {error}")
        raise
    else:
        os.close(descriptor)


def apply(root, plan):
    """Commit in an exclusively owned offline tree; no live dconf writer is safe."""
    _require_supported_home(plan.home)
    root = Path(root).resolve(strict=True)
    _require(root.is_dir(), "The staged rootfs is not a directory")
    _require((plan.old_database is None and plan.old_database_mode is None) or
             (plan.old_database is not None and plan.old_database_mode in (0o600, 0o644)),
             "The dconf plan has an unsupported original database mode")
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    directory_fd = None
    dconf_fd = None
    temporary = None
    try:
        directory_fd = _open_directory(root_fd, ("home", plan.home.rsplit("/", 1)[1], ".config"))
        try:
            dconf_fd = os.open("dconf", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                               dir_fd=directory_fd)
        except FileNotFoundError:
            os.mkdir("dconf", 0o700, dir_fd=directory_fd)
            dconf_fd = os.open("dconf", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                               dir_fd=directory_fd)
            os.fchown(dconf_fd, plan.uid, plan.gid)
            os.fchmod(dconf_fd, 0o700)
            os.fsync(directory_fd)
        dconf_info = os.fstat(dconf_fd)
        _require(stat.S_ISDIR(dconf_info.st_mode) and
                 (dconf_info.st_uid, dconf_info.st_gid) == (plan.uid, plan.gid) and
                 stat.S_IMODE(dconf_info.st_mode) == 0o700,
                 "The dconf directory changed after preflight")
        try:
            current = _read_at(dconf_fd, "user", (plan.uid, plan.gid), plan.old_database_mode,
                               8 * 1024 * 1024)
        except FileNotFoundError:
            current = None
        _require(current == plan.old_database,
                 "The dconf user database changed after preflight")
        if not plan.changed:
            return
        if plan.backup_name is not None:
            try:
                backup = _read_at(dconf_fd, plan.backup_name, (plan.uid, plan.gid),
                                  0o600, 8 * 1024 * 1024)
            except FileNotFoundError:
                _write_new_at(dconf_fd, plan.backup_name, current,
                              (plan.uid, plan.gid), 0o600)
                os.fsync(dconf_fd)
            else:
                _require(backup == current,
                         "The existing hash-named dconf backup differs from the original")
        temporary = ".user.tmp-" + uuid.uuid4().hex
        _write_new_at(dconf_fd, temporary, plan.new_database,
                      (plan.uid, plan.gid), 0o600)
        if current is None:
            try:
                os.stat("user", dir_fd=dconf_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("A dconf database appeared after preflight")
        else:
            information = os.stat("user", dir_fd=dconf_fd, follow_symlinks=False)
            _require(stat.S_ISREG(information.st_mode) and information.st_nlink == 1 and
                     (information.st_uid, information.st_gid) == (plan.uid, plan.gid) and
                     stat.S_IMODE(information.st_mode) == plan.old_database_mode,
                     "The dconf database changed metadata after preflight")
        try:
            latest = _read_at(dconf_fd, "user", (plan.uid, plan.gid), plan.old_database_mode,
                              8 * 1024 * 1024)
        except FileNotFoundError:
            latest = None
        _require(latest == current,
                 "The dconf user database changed immediately before replacement")
        os.replace(temporary, "user", src_dir_fd=dconf_fd, dst_dir_fd=dconf_fd)
        temporary = None
        os.fsync(dconf_fd)
        result = _read_at(dconf_fd, "user", (plan.uid, plan.gid), 0o600,
                          8 * 1024 * 1024)
        _require(result == plan.new_database,
                 "Atomic dconf replacement failed its content readback")
    finally:
        original_error = sys.exc_info()[1]
        cleanup_errors = []
        if temporary is not None and dconf_fd is not None:
            try:
                os.unlink(temporary, dir_fd=dconf_fd)
            except FileNotFoundError:
                pass
            except OSError as error:
                cleanup_errors.append(error)
        for descriptor in (dconf_fd, directory_fd, root_fd):
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError as error:
                    cleanup_errors.append(error)
        if cleanup_errors:
            if original_error is None:
                raise cleanup_errors[0]
            if hasattr(original_error, "add_note"):
                for error in cleanup_errors:
                    original_error.add_note(f"GNOME settings cleanup also failed: {error}")


def audit(read, stat_info, link_target, children, account):
    """Independently verify owner, editable profile and typed value."""
    uid, gid, home = (account[name] for name in ("uid", "gid", "home"))
    config = home + "/.config"
    _check_directory_chain(config, stat_info, link_target, children,
                           owner=(uid, gid), private=True)
    _check_directory_chain(config + "/dconf", stat_info, link_target, children,
                           owner=(uid, gid), exact_mode=0o700, private=True)
    _profile_databases(read, stat_info, link_target, children, uid)
    database_path = home + "/" + "/".join(DB_RELATIVE)
    data = _regular(read, stat_info, link_target, children, database_path,
                    (uid, gid), (0o600, 0o644), 8 * 1024 * 1024)
    _require(data is not None, "The editable GNOME dconf user database is missing")
    values = gnome_dconf.read_database(data)
    _require(values.get(SCALING_KEY) == "uint32 2",
             "The GNOME interface scale key is not typed uint32 2")
    _validate_layout_file(read, stat_info, link_target, children, account)
    return values
