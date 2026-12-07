#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Mark one active Qualcomm GPT partition successful after caller health checks.

Only bit 54 and the resulting GPT CRC fields change. The caller supplies a
whole disk and must establish that the selected partition was actually booted.
Regular files are supported for offline tests with an explicit sector size.

The backup directory holds a journal containing the complete original PMBR
sector, both header sectors and both sector-rounded entry arrays. Reuse that
directory after an interruption. Recovery requires an intact original or
updated GPT copy and rejects changes outside the journaled transition. If the
bootloader has only decreased the selected partition's retry count in both
valid copies, the journal is durably rebased before starting a new transition.
Recovery finishes an incomplete primary first when the backup is the only
intact copy. Otherwise the backup is updated first. Each intact copy is synced
before the other copy can change. The backup parent directory must exist.

Return values and CLI output contain only a generic status. The journal itself
contains raw disk metadata and must be kept private.
"""

import argparse
import base64
import binascii
import errno
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import struct
import sys
import zlib


HEADER = struct.Struct("<8sIIIIQQQQ16sQIII")
SUCCESSFUL = 1 << 54
ACTIVE = 1 << 50
UNBOOTABLE = 1 << 55
RETRY_MASK = 7 << 51
BLKSSZGET = 0x1268
BLKGETSIZE64 = 0x80001272 | (struct.calcsize("P") << 16)
JOURNAL = "journal.json"
REGIONS = ("pmbr", "primary_header", "primary_table",
           "backup_table", "backup_header")
OPEN_FLAGS = os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_exact(fd, length, offset):
    parts = []
    while length:
        part = os.pread(fd, min(length, 1024 * 1024), offset)
        if not part:
            raise OSError(errno.EIO, "Incomplete metadata read")
        parts.append(part)
        length -= len(part)
        offset += len(part)
    return b"".join(parts)


def write_all(fd, content, offset=0):
    remaining = memoryview(content)
    while remaining:
        written = os.pwrite(fd, remaining, offset)
        if written <= 0 or written > len(remaining):
            raise OSError(errno.EIO, "Incomplete metadata write")
        offset += written
        remaining = remaining[written:]


def disk_geometry(fd, sector_size):
    info = os.fstat(fd)
    if stat.S_ISBLK(info.st_mode):
        require(sector_size is None, "Sector override is only for regular files")
        sector_size = struct.unpack("=I", fcntl.ioctl(fd, BLKSSZGET, bytes(4)))[0]
        size = struct.unpack("=Q", fcntl.ioctl(fd, BLKGETSIZE64, bytes(8)))[0]
        identity = {"kind": "block", "device": info.st_rdev}
    else:
        require(stat.S_ISREG(info.st_mode), "Expected a block device or regular file")
        require(type(sector_size) is int, "Regular files need an explicit sector size")
        size = info.st_size
        identity = {"kind": "file", "device": info.st_dev, "inode": info.st_ino}
    require(512 <= sector_size <= 65536 and sector_size & (sector_size - 1) == 0,
            "Invalid logical sector size")
    require(6 * sector_size <= size <= (1 << 63) - 1 and size % sector_size == 0,
            "Invalid disk size")
    return {"sector_size": sector_size, "size": size, "identity": identity}


def parse_header(raw, geometry, primary):
    sector = geometry["sector_size"]
    last_lba = geometry["size"] // sector - 1
    require(len(raw) == sector, "Invalid GPT header length")
    (signature, revision, length, crc, reserved, current, alternate, first, last,
     guid, table_lba, count, entry_size, table_crc) = HEADER.unpack_from(raw)
    require(signature == b"EFI PART" and revision == 0x10000, "Unsupported GPT header")
    require(HEADER.size <= length <= sector and reserved == 0, "Invalid GPT header size")
    checked = bytearray(raw[:length])
    struct.pack_into("<I", checked, 16, 0)
    require(zlib.crc32(checked) == crc, "GPT header CRC mismatch")
    expected_current, expected_alternate = (1, last_lba) if primary else (last_lba, 1)
    require((current, alternate) == (expected_current, expected_alternate),
            "Invalid GPT header LBA links")
    require(guid != bytes(16) and 2 <= first <= last < last_lba, "Invalid GPT identity or range")
    require(count > 0 and entry_size >= 128 and entry_size & (entry_size - 1) == 0,
            "Invalid GPT entry geometry")
    # Python arithmetic does not wrap. Check the complete rounded array against
    # the disk before using these untrusted values for reads or allocations.
    table_bytes = count * entry_size
    table_sectors = (table_bytes + sector - 1) // sector
    require(2 <= table_lba and table_lba + table_sectors <= last_lba,
            "GPT entry array outside disk")
    if primary:
        require(table_lba + table_sectors <= first, "Primary GPT overlaps usable space")
    else:
        require(table_lba > last, "Backup GPT overlaps usable space")
    return {"first": first, "last": last, "guid": guid, "count": count,
            "entry_size": entry_size, "table_bytes": table_bytes,
            "table_length": table_sectors * sector, "table_offset": table_lba * sector,
            "table_crc": table_crc, "header_length": length}


def validate_copy(regions, geometry, primary):
    prefix = "primary" if primary else "backup"
    header = parse_header(regions[prefix + "_header"], geometry, primary)
    table = regions[prefix + "_table"]
    require(len(table) == header["table_length"], "Invalid GPT entry array length")
    require(zlib.crc32(table[:header["table_bytes"]]) == header["table_crc"],
            "GPT entry array CRC mismatch")
    return header


def validate_snapshot(regions, geometry, label):
    require(set(regions) == set(REGIONS), "Incomplete GPT snapshot")
    require(len(regions["pmbr"]) == geometry["sector_size"], "Invalid PMBR length")
    primary = validate_copy(regions, geometry, True)
    backup = validate_copy(regions, geometry, False)
    common = ("first", "last", "guid", "count", "entry_size",
              "table_crc", "header_length")
    require(all(primary[key] == backup[key] for key in common), "GPT headers disagree")
    header_length = primary["header_length"]
    require(regions["primary_header"][92:header_length] ==
            regions["backup_header"][92:header_length], "GPT header extensions disagree")
    entries = regions["primary_table"][:primary["table_bytes"]]
    require(entries == regions["backup_table"][:backup["table_bytes"]],
            "GPT entry arrays disagree")

    matches = []
    guids = set()
    ranges = []
    for offset in range(0, len(entries), primary["entry_size"]):
        entry = entries[offset:offset + primary["entry_size"]]
        if entry[:16] == bytes(16):
            continue
        guid = entry[16:32]
        require(guid != bytes(16) and guid not in guids, "Invalid or duplicate partition GUID")
        guids.add(guid)
        first, last, attributes = struct.unpack_from("<QQQ", entry, 32)
        require(primary["first"] <= first <= last <= primary["last"],
                "Partition outside usable range")
        ranges.append((first, last))
        name = entry[56:128].decode("utf-16-le").split("\0", 1)[0]
        if name == label:
            matches.append((offset + 48, attributes))
    ranges.sort()
    require(all(left[1] < right[0] for left, right in zip(ranges, ranges[1:])),
            "Overlapping GPT partitions")
    require(len(matches) == 1, "Partition label must select exactly one used entry")
    offset, attributes = matches[0]
    require((attributes >> 48) & 3 and attributes & ACTIVE and not attributes & UNBOOTABLE,
            "Selected partition is not active and bootable")
    offsets = {"pmbr": 0, "primary_header": geometry["sector_size"],
               "primary_table": primary["table_offset"],
               "backup_table": backup["table_offset"],
               "backup_header": geometry["size"] - geometry["sector_size"]}
    return offsets, offset, attributes


def read_snapshot(fd, geometry):
    sector = geometry["sector_size"]
    regions = {"pmbr": read_exact(fd, sector, 0),
               "primary_header": read_exact(fd, sector, sector),
               "backup_header": read_exact(fd, sector, geometry["size"] - sector)}
    for prefix, primary in (("primary", True), ("backup", False)):
        header = parse_header(regions[prefix + "_header"], geometry, primary)
        regions[prefix + "_table"] = read_exact(fd, header["table_length"], header["table_offset"])
    return regions


def rewritten_snapshot(before, attribute_offset, attributes):
    """Write one partition's attributes into both GPT copies and fix both checksums."""
    after = dict(before)
    for prefix in ("primary", "backup"):
        table = bytearray(before[prefix + "_table"])
        struct.pack_into("<Q", table, attribute_offset, attributes)
        header = bytearray(before[prefix + "_header"])
        count, entry_size = struct.unpack_from("<II", header, 80)
        struct.pack_into("<I", header, 88, zlib.crc32(table[:count * entry_size]))
        struct.pack_into("<I", header, 16, 0)
        length = struct.unpack_from("<I", header, 12)[0]
        struct.pack_into("<I", header, 16, zlib.crc32(header[:length]))
        after[prefix + "_table"] = bytes(table)
        after[prefix + "_header"] = bytes(header)
    return after


def updated_snapshot(before, attribute_offset, attributes):
    return rewritten_snapshot(before, attribute_offset, attributes | SUCCESSFUL)


def adopted_retry_snapshot(before, current, attribute_offset):
    """Rebuild the journal snapshot with the retry count the bootloader now reports.

    The bootloader decrements the retry count of a slot it boots while the slot has
    no success flag, so a journal that survived a power loss no longer matches the
    disk. Return the snapshot expected after that decrement when the retry count is
    the only difference, and None when anything else changed.
    """
    journal = [struct.unpack_from("<Q", before[prefix + "_table"], attribute_offset)[0]
               for prefix in ("primary", "backup")]
    live = [struct.unpack_from("<Q", current[prefix + "_table"], attribute_offset)[0]
            for prefix in ("primary", "backup")]
    if (journal[0] != journal[1] or live[0] != live[1] or
            (journal[0] ^ live[0]) & ~RETRY_MASK or
            (live[0] & RETRY_MASK) >= (journal[0] & RETRY_MASK)):
        return None
    return rewritten_snapshot(before, attribute_offset, live[0])


def journal_content(geometry, label, snapshot):
    journal = {"version": 1, "geometry": geometry, "label": label,
               "regions": {name: base64.b64encode(snapshot[name]).decode("ascii")
                           for name in REGIONS}}
    return (json.dumps(journal, sort_keys=True) + "\n").encode("ascii")


def read_transition(fd, before, after, offsets):
    current = {}
    for name in REGIONS:
        content = read_exact(fd, len(before[name]), offsets[name])
        require(all(value == old or value == new
                    for value, old, new in zip(content, before[name], after[name])),
                "Disk metadata has an unrelated change")
        current[name] = content
    intact = any(copy_matches(current, state, prefix)
                 for prefix in ("primary", "backup") for state in (before, after))
    require(intact, "Recovery requires one complete valid GPT copy")
    return current


def copy_matches(current, expected, prefix):
    return (current[prefix + "_header"] == expected[prefix + "_header"] and
            current[prefix + "_table"] == expected[prefix + "_table"])


def require_private(info, directory=False):
    correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    require(correct_type and info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0,
            "Backup metadata must be private and owned by the current user")
    require(directory or info.st_nlink == 1, "Journal must not have additional hard links")


def open_directory_path(path):
    """Walk trusted ancestors without following any symbolic link."""
    parts = path.absolute().parts
    require(".." not in parts, "Backup path must not contain parent traversal")
    fd = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY | OPEN_FLAGS)
    trusted_owners = {os.geteuid(), os.fstat(fd).st_uid}
    try:
        for part in parts[1:]:
            info = os.fstat(fd)
            require(info.st_uid in trusted_owners and
                    (info.st_mode & 0o022 == 0 or info.st_mode & stat.S_ISVTX),
                    "Backup ancestor can be replaced by another user")
            child_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | OPEN_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child_fd
        info = os.fstat(fd)
        require(info.st_uid in trusted_owners and
                (info.st_mode & 0o022 == 0 or info.st_mode & stat.S_ISVTX),
                "Backup parent can be replaced by another user")
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_backup_directory(path, create=False):
    try:
        parent_fd = open_directory_path(path.parent)
    except FileNotFoundError:
        if create:
            raise
        return None
    fd = None
    try:
        if create:
            try:
                os.mkdir(path.name, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | OPEN_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            if create:
                raise
            return None
        require_private(os.fstat(fd), directory=True)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if create:
            os.fsync(fd)
            os.fsync(parent_fd)
        return fd
    except BaseException:
        if fd is not None:
            os.close(fd)
        raise
    finally:
        os.close(parent_fd)


def load_journal(directory_fd):
    try:
        fd = os.open(JOURNAL, os.O_RDONLY | OPEN_FLAGS, dir_fd=directory_fd)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        require_private(info)
        content = read_exact(fd, info.st_size, 0)
        journal = json.loads(content)
        require(isinstance(journal, dict) and journal.get("version") == 1, "Invalid journal")
        return journal, content
    finally:
        os.close(fd)


def persist_journal(directory_fd, content, previous=None):
    temporary = ".journal-" + secrets.token_hex(8)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | OPEN_FLAGS,
                 0o600, dir_fd=directory_fd)
    try:
        write_all(fd, content)
        os.fsync(fd)
        current = load_journal(directory_fd)
        if previous is None:
            require(current is None, "Journal already exists")
        else:
            require(current is not None and current[1] == previous, "Journal changed")
        os.rename(temporary, JOURNAL, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        os.close(fd)
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
    os.fsync(directory_fd)


def verify_journal(directory_fd, backup_directory, expected):
    require_private(os.fstat(directory_fd), directory=True)
    fd = os.open(JOURNAL, os.O_RDONLY | OPEN_FLAGS, dir_fd=directory_fd)
    try:
        require_private(os.fstat(fd))
        os.fsync(fd)
        require(os.fstat(fd).st_size == len(expected) and
                read_exact(fd, len(expected), 0) == expected, "Journal readback differs")
    finally:
        os.close(fd)
    os.fsync(directory_fd)
    parent_fd = open_directory_path(backup_directory.parent)
    try:
        linked = os.stat(backup_directory.name, dir_fd=parent_fd, follow_symlinks=False)
        opened = os.fstat(directory_fd)
        require((linked.st_dev, linked.st_ino) == (opened.st_dev, opened.st_ino),
                "Backup directory identity changed")
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def mark_successful(disk: Path, label: str, backup_directory: Path,
                    sector_size: int | None = None, apply=False) -> dict:
    """Validate or apply one success bit, reusing the journal on every retry.

    Status is would_mark_successful, marked_successful or already_successful.
    Invalid metadata raises ValueError. I/O and durability failures raise OSError.
    No disk writes occur unless apply is true.
    """
    require(type(apply) is bool, "Apply must be an explicit boolean")
    require(isinstance(label, str) and label and "\0" not in label and
            len(label.encode("utf-16-le")) <= 72, "Invalid partition label")
    fd = os.open(disk, (os.O_RDWR if apply else os.O_RDONLY) | OPEN_FLAGS)
    directory_fd = None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        geometry = disk_geometry(fd, sector_size)
        directory_fd = open_backup_directory(backup_directory)
        loaded = load_journal(directory_fd) if directory_fd is not None else None
        rebased = False
        if loaded is None:
            before = read_snapshot(fd, geometry)
            offsets, attribute_offset, attributes = validate_snapshot(before, geometry, label)
            if attributes & SUCCESSFUL:
                return {"status": "already_successful"}
            content = journal_content(geometry, label, before)
        else:
            journal, content = loaded
            require(journal.get("geometry") == geometry and journal.get("label") == label,
                    "Journal identity differs")
            try:
                before = {name: base64.b64decode(journal["regions"][name], validate=True)
                          for name in REGIONS}
            except (KeyError, TypeError, binascii.Error) as error:
                raise ValueError("Invalid journal snapshot") from error
            offsets, attribute_offset, attributes = validate_snapshot(before, geometry, label)
            require(not attributes & SUCCESSFUL, "Journal does not describe a transition")
            after = updated_snapshot(before, attribute_offset, attributes)
            try:
                # A partially written success transition must be recovered before
                # considering a new bootloader update; either GPT header may be torn.
                read_transition(fd, before, after, offsets)
            except ValueError:
                live = {name: read_exact(fd, len(before[name]), offsets[name])
                        for name in REGIONS}
                adopted = adopted_retry_snapshot(before, live, attribute_offset)
                if adopted is None or adopted != live:
                    raise
                before, rebased = live, True
                content = journal_content(geometry, label, before)
                offsets, attribute_offset, attributes = validate_snapshot(before, geometry, label)
        after = updated_snapshot(before, attribute_offset, attributes)
        validate_snapshot(after, geometry, label)
        current = read_transition(fd, before, after, offsets)
        if not apply:
            status = "already_successful" if current == after else "would_mark_successful"
            return {"status": status}
        if directory_fd is None:
            directory_fd = open_backup_directory(backup_directory, create=True)
            require(load_journal(directory_fd) is None, "Backup directory changed")
        require(disk_geometry(fd, sector_size) == geometry, "Disk geometry changed")
        # Persist the accepted disk snapshot before publishing a journal that
        # relies on it. A rebase must not discard the old durable baseline
        # while the lower retry count is still only in the disk cache.
        # This also preserves the surviving copy before recovery writes.
        os.fsync(fd)
        current = read_transition(fd, before, after, offsets)
        if rebased:
            persist_journal(directory_fd, content, previous=loaded[1])
        elif loaded is None:
            persist_journal(directory_fd, content)
        verify_journal(directory_fd, backup_directory, content)
        require(disk_geometry(fd, sector_size) == geometry, "Disk geometry changed")
        current = read_transition(fd, before, after, offsets)
        if current == after:
            validate_snapshot(current, geometry, label)
            require(current == after, "GPT readback differs")
            return {"status": "already_successful"}
        order = ("backup", "primary")
        if not any(copy_matches(current, state, "primary") for state in (before, after)):
            # The backup is the sole intact copy. Finish the primary while that
            # backup remains unchanged, then update the backup if necessary.
            order = ("primary", "backup")
        for prefix in order:
            names = (prefix + "_table", prefix + "_header")
            if any(current[name] != after[name] for name in names):
                for name in names:
                    write_all(fd, after[name], offsets[name])
            # Read back a complete, durable copy before the other copy changes.
            os.fsync(fd)
            current = read_transition(fd, before, after, offsets)
            validate_copy(current, geometry, prefix == "primary")
            require(all(current[name] == after[name] for name in names), "GPT readback differs")
        require(current == after, "GPT update incomplete")
        return {"status": "marked_successful"}
    finally:
        if directory_fd is not None:
            os.close(directory_fd)
        os.close(fd)


class StatusArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, '{"status": "error"}\n')


def main(argv=None):
    parser = StatusArgumentParser(prog="qcom_boot_success.py",
                                  description="Mark one active Qualcomm GPT partition successful.")
    parser.add_argument("--disk", type=Path, required=True)
    parser.add_argument("--partition-label", required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--sector-size", type=int)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = mark_successful(args.disk, args.partition_label, args.backup_dir,
                                 args.sector_size, args.apply)
    except (OSError, ValueError, TypeError):
        print(json.dumps({"status": "error"}), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(json.dumps({"status": "interrupted"}), file=sys.stderr)
        return 130
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
