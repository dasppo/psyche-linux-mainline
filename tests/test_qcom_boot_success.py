# SPDX-License-Identifier: GPL-3.0-only
import base64
import contextlib
import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import zlib


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "qcom_boot_success", ROOT / "tools/qcom_boot_success.py")
boot_success = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(boot_success)


def synthetic_disk(sector, attributes=None, entry_size=128, count=128):
    """Build independent GPT metadata with distinguishable padding and payload."""
    total_sectors = 256
    table_bytes = count * entry_size
    table_sectors = (table_bytes + sector - 1) // sector
    first = 2 + table_sectors
    last = total_sectors - table_sectors - 2
    if attributes is None:
        attributes = (2 << 48) | (1 << 50) | (5 << 51) | (1 << 60) | 0x25
    entries = bytearray(table_sectors * sector)
    for index, label in enumerate(("system_a", "system_b")):
        offset = index * entry_size
        entries[offset:offset + 16] = bytes([index + 1]) * 16
        entries[offset + 16:offset + 32] = bytes([index + 3]) * 16
        struct.pack_into("<QQQ", entries, offset + 32,
                         first + index * 16, first + index * 16 + 7, attributes)
        encoded = label.encode("utf-16-le")
        entries[offset + 56:offset + 56 + len(encoded)] = encoded
    table_crc = zlib.crc32(entries[:table_bytes])
    image = bytearray(b"\xa7" * (total_sectors * sector))
    image[:sector] = b"\x5d" * sector
    image[446:510] = bytes(64)
    image[450] = 0xEE
    struct.pack_into("<II", image, 454, 1, total_sectors - 1)
    image[510:512] = b"\x55\xaa"
    for primary in (True, False):
        lba = 1 if primary else total_sectors - 1
        alternate = total_sectors - 1 if primary else 1
        table_lba = 2 if primary else total_sectors - 1 - table_sectors
        header = bytearray(sector)
        header[92:] = bytes([0x61 if primary else 0x62]) * (sector - 92)
        struct.pack_into("<8sIIIIQQQQ16sQIII", header, 0,
                         b"EFI PART", 0x10000, 92, 0, 0, lba, alternate,
                         first, last, b"\x09" * 16, table_lba, count, entry_size, table_crc)
        struct.pack_into("<I", header, 16, zlib.crc32(header[:92]))
        image[lba * sector:(lba + 1) * sector] = header
        start = table_lba * sector
        image[start:start + len(entries)] = entries
        image[start + table_bytes:start + len(entries)] = (
            bytes([0x71 if primary else 0x72]) * (len(entries) - table_bytes))
    return bytes(image)


def expected_success(image, sector, selected=1):
    """Calculate the complete expected image without the implementation helpers."""
    result = bytearray(image)
    for header_offset in (sector, len(image) - sector):
        table_lba, count, size = struct.unpack_from("<QII", result, header_offset + 72)
        table_offset = table_lba * sector
        attributes_offset = table_offset + selected * size + 48
        attributes = struct.unpack_from("<Q", result, attributes_offset)[0]
        struct.pack_into("<Q", result, attributes_offset, attributes | (1 << 54))
        table_crc = zlib.crc32(result[table_offset:table_offset + count * size])
        struct.pack_into("<I", result, header_offset + 88, table_crc)
        struct.pack_into("<I", result, header_offset + 16, 0)
        length = struct.unpack_from("<I", result, header_offset + 12)[0]
        struct.pack_into("<I", result, header_offset + 16,
                         zlib.crc32(result[header_offset:header_offset + length]))
    return bytes(result)


def repair_crcs(image, sector):
    for header_offset in (sector, len(image) - sector):
        table_lba, count, size = struct.unpack_from("<QII", image, header_offset + 72)
        start = table_lba * sector
        struct.pack_into("<I", image, header_offset + 88,
                         zlib.crc32(image[start:start + count * size]))
        struct.pack_into("<I", image, header_offset + 16, 0)
        length = struct.unpack_from("<I", image, header_offset + 12)[0]
        struct.pack_into("<I", image, header_offset + 16,
                         zlib.crc32(image[header_offset:header_offset + length]))


def valid_copy(image, sector, header_offset):
    header = bytearray(image[header_offset:header_offset + sector])
    length, expected_crc = struct.unpack_from("<II", header, 12)
    struct.pack_into("<I", header, 16, 0)
    if zlib.crc32(header[:length]) != expected_crc:
        return False
    table_lba, count, size, table_crc = struct.unpack_from("<QIII", header, 72)
    start = table_lba * sector
    return zlib.crc32(image[start:start + count * size]) == table_crc


def adjust_retry_count(image, sector, selected=1, delta=-1, primary_only=False):
    """Spend retry counts the way the bootloader does, then fix both checksums."""
    result = bytearray(image)
    headers = (sector,) if primary_only else (sector, len(image) - sector)
    for header_offset in headers:
        table_lba, count, size = struct.unpack_from("<QII", result, header_offset + 72)
        attributes_offset = table_lba * sector + selected * size + 48
        attributes = struct.unpack_from("<Q", result, attributes_offset)[0]
        retry = (((attributes >> 51) & 7) + delta) & 7
        struct.pack_into("<Q", result, attributes_offset,
                         (attributes & ~(7 << 51)) | (retry << 51))
    repair_crcs(result, sector)
    return bytes(result)


class BootSuccess(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.disk = self.base / "disk.img"
        self.backup = self.base / "backup"
        self.sector = 512
        self.before = synthetic_disk(self.sector)
        self.disk.write_bytes(self.before)
        self.pwrite = os.pwrite
        self.fsync = os.fsync

    def mark(self, apply=True, label="system_b"):
        return boot_success.mark_successful(self.disk, label, self.backup, self.sector, apply)

    def is_disk(self, fd):
        return os.fstat(fd).st_ino == self.disk.stat().st_ino

    def test_minimal_full_image_difference_for_both_sector_sizes(self):
        for sector, entry_size, count in ((512, 128, 128), (4096, 128, 128),
                                          (512, 256, 128), (4096, 128, 129)):
            with self.subTest(sector=sector, entry_size=entry_size, count=count):
                image = synthetic_disk(sector, entry_size=entry_size, count=count)
                name = f"{sector}-{entry_size}-{count}"
                disk = self.base / ("disk-" + name)
                backup = self.base / ("backup-" + name)
                disk.write_bytes(image)
                result = boot_success.mark_successful(disk, "system_b", backup, sector, True)
                self.assertEqual(result, {"status": "marked_successful"})
                self.assertEqual(disk.read_bytes(), expected_success(image, sector))
                journal = json.loads((backup / "journal.json").read_text())
                regions = journal["regions"]
                self.assertEqual(base64.b64decode(regions["pmbr"]), image[:sector])
                self.assertEqual(set(regions), set(boot_success.REGIONS))
                table_length = ((count * entry_size + sector - 1) // sector) * sector
                for prefix, header in (("primary", sector), ("backup", len(image) - sector)):
                    table = struct.unpack_from("<Q", image, header + 72)[0] * sector
                    self.assertEqual(base64.b64decode(regions[prefix + "_header"]),
                                     image[header:header + sector])
                    self.assertEqual(base64.b64decode(regions[prefix + "_table"]),
                                     image[table:table + table_length])
                self.assertEqual((backup / "journal.json").stat().st_mode & 0o777, 0o600)

    def test_dry_run_and_already_successful_do_not_write(self):
        with mock.patch.object(boot_success.os, "pwrite", side_effect=AssertionError("write")):
            self.assertEqual(self.mark(apply=False), {"status": "would_mark_successful"})
            self.assertFalse(self.backup.exists())
            self.disk.write_bytes(expected_success(self.before, self.sector))
            self.assertEqual(self.mark(), {"status": "already_successful"})
            self.assertFalse(self.backup.exists())
        self.assertEqual(self.disk.read_bytes(), expected_success(self.before, self.sector))

    def test_crc_mismatch_missing_duplicate_and_unbootable_refused(self):
        cases = {}
        corrupted = bytearray(self.before)
        corrupted[self.sector + 16] ^= 1
        cases["header crc"] = bytes(corrupted)
        corrupted = bytearray(self.before)
        corrupted[2 * self.sector + 48] ^= 1
        cases["table crc"] = bytes(corrupted)
        corrupted = bytearray(self.before)
        corrupted[2 * self.sector + 48] ^= 1
        repair_crcs(corrupted, self.sector)
        cases["tables disagree"] = bytes(corrupted)
        for name, attributes in (("unbootable", (1 << 48) | (1 << 50) | (1 << 55)),
                                 ("inactive", 1 << 48), ("zero priority", 1 << 50)):
            cases[name] = synthetic_disk(self.sector, attributes)
        duplicate = bytearray(self.before)
        for header in (self.sector, len(duplicate) - self.sector):
            table = struct.unpack_from("<Q", duplicate, header + 72)[0] * self.sector
            duplicate[table + 56:table + 128] = duplicate[table + 128 + 56:table + 256]
        repair_crcs(duplicate, self.sector)
        cases["duplicate label"] = bytes(duplicate)
        for name, image in cases.items():
            with self.subTest(reason=name):
                self.disk.write_bytes(image)
                with self.assertRaises(ValueError):
                    self.mark()
                self.assertEqual(self.disk.read_bytes(), image)
                self.assertFalse(self.backup.exists())
        self.disk.write_bytes(self.before)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.mark(label="absent")

    def test_header_identity_links_and_entry_bounds_refused(self):
        for name in ("guid", "links", "table range", "partition range", "partition guid"):
            with self.subTest(reason=name):
                image = bytearray(self.before)
                if name == "guid":
                    image[self.sector + 56] ^= 1
                elif name == "links":
                    struct.pack_into("<Q", image, self.sector + 32, 20)
                elif name == "table range":
                    struct.pack_into("<Q", image, self.sector + 72, 255)
                else:
                    for header in (self.sector, len(image) - self.sector):
                        table = struct.unpack_from("<Q", image, header + 72)[0] * self.sector
                        if name == "partition range":
                            struct.pack_into("<Q", image, table + 128 + 40, 999)
                        else:
                            image[table + 128 + 16:table + 128 + 32] = bytes(16)
                repair_crcs(image, self.sector)
                self.disk.write_bytes(image)
                with self.assertRaises(ValueError):
                    self.mark()
                self.assertEqual(self.disk.read_bytes(), bytes(image))

    def test_backup_durability_failure_prevents_disk_writes(self):
        for kind in ("file", "directory"):
            with self.subTest(kind=kind):
                self.backup = self.base / ("failed-" + kind)
                def fail(fd):
                    if self.is_disk(fd):
                        return self.fsync(fd)
                    mode = os.fstat(fd).st_mode
                    if ((kind == "file" and stat.S_ISREG(mode)) or
                            (kind == "directory" and stat.S_ISDIR(mode) and
                             (self.backup / "journal.json").exists())):
                        raise OSError(errno.EIO, "simulated sync failure")
                    return self.fsync(fd)
                def guarded_write(fd, data, offset):
                    if self.is_disk(fd):
                        self.fail("Disk write occurred before backup durability")
                    return self.pwrite(fd, data, offset)
                with mock.patch.object(boot_success.os, "fsync", side_effect=fail), \
                        mock.patch.object(boot_success.os, "pwrite", side_effect=guarded_write):
                    with self.assertRaises(OSError):
                        self.mark()
                self.assertEqual(self.disk.read_bytes(), self.before)

    def test_short_writes_are_completed(self):
        def short_write(fd, data, offset):
            return self.pwrite(fd, data[:73], offset)
        with mock.patch.object(boot_success.os, "pwrite", side_effect=short_write):
            self.assertEqual(self.mark(), {"status": "marked_successful"})
        self.assertEqual(self.disk.read_bytes(), expected_success(self.before, self.sector))

    def test_short_reads_are_completed(self):
        pread = os.pread
        def short_read(fd, length, offset):
            return pread(fd, min(length, 97), offset)
        with mock.patch.object(boot_success.os, "pread", side_effect=short_read):
            self.assertEqual(self.mark(), {"status": "marked_successful"})
        self.assertEqual(self.disk.read_bytes(), expected_success(self.before, self.sector))

    def test_zero_write_is_an_error_and_retry_works(self):
        def fail(fd, data, offset):
            if self.is_disk(fd):
                return 0
            return self.pwrite(fd, data, offset)
        with mock.patch.object(boot_success.os, "pwrite", side_effect=fail):
            with self.assertRaises(OSError):
                self.mark()
        self.assertEqual(self.disk.read_bytes(), self.before)
        self.assertEqual(self.mark(), {"status": "marked_successful"})

    def interrupted_update(self, stop):
        primary_header = self.sector
        primary_table = 2 * self.sector
        backup_header = len(self.before) - self.sector
        def fail(fd, data, offset):
            if self.is_disk(fd):
                if stop == "backup header" and offset == backup_header:
                    self.pwrite(fd, data[:18], offset)
                    raise OSError(errno.EIO, "interrupted header")
                if stop == "primary table" and offset == primary_table:
                    raise OSError(errno.EIO, "interrupted table")
                if stop == "primary header" and offset == primary_header:
                    self.pwrite(fd, data[:18], offset)
                    raise OSError(errno.EIO, "interrupted header")
            return self.pwrite(fd, data, offset)
        with mock.patch.object(boot_success.os, "pwrite", side_effect=fail):
            with self.assertRaises(OSError):
                self.mark()

    def test_interrupted_updates_recover_using_same_journal(self):
        for sector in (512, 4096):
            self.sector = sector
            self.before = synthetic_disk(sector)
            for stop in ("backup header", "primary table", "primary header"):
                with self.subTest(sector=sector, stop=stop):
                    self.backup = self.base / (str(sector) + stop)
                    self.disk.write_bytes(self.before)
                    self.interrupted_update(stop)
                    journal = (self.backup / "journal.json").read_bytes()
                    self.assertEqual(self.mark(apply=False), {"status": "would_mark_successful"})
                    self.assertEqual(self.mark(), {"status": "marked_successful"})
                    self.assertEqual(self.disk.read_bytes(), expected_success(self.before, sector))
                    self.assertEqual((self.backup / "journal.json").read_bytes(), journal)
                    with mock.patch.object(boot_success.os, "pwrite", side_effect=AssertionError("write")):
                        self.assertEqual(self.mark(), {"status": "already_successful"})

    def test_invalid_primary_with_old_backup_keeps_a_valid_copy_after_each_write(self):
        for sector in (512, 4096):
            self.sector = sector
            self.before = synthetic_disk(sector)
            expected = expected_success(self.before, sector)
            partial = bytearray(self.before)
            table_length = 128 * 128
            table_start = 2 * sector
            partial[table_start:table_start + table_length] = (
                expected[table_start:table_start + table_length])
            self.assertFalse(valid_copy(partial, sector, sector))
            self.assertTrue(valid_copy(partial, sector, len(partial) - sector))
            for stop_after in range(1, 5):
                with self.subTest(sector=sector, stop_after=stop_after):
                    self.backup = self.base / f"primary-recovery-{sector}-{stop_after}"
                    self.disk.write_bytes(self.before)
                    self.interrupted_update("primary table")
                    self.disk.write_bytes(partial)
                    writes = []
                    def check_write(fd, content, offset):
                        written = self.pwrite(fd, content, offset)
                        if self.is_disk(fd):
                            writes.append(offset)
                            current = self.disk.read_bytes()
                            self.assertTrue(valid_copy(current, sector, sector) or
                                            valid_copy(current, sector, len(current) - sector))
                            if len(writes) == stop_after:
                                raise OSError(errno.EIO, "interrupted recovery")
                        return written
                    with mock.patch.object(boot_success.os, "pwrite", side_effect=check_write):
                        with self.assertRaises(OSError):
                            self.mark()
                    self.assertEqual(writes[0], table_start)
                    self.assertIn(self.mark()["status"],
                                  ("marked_successful", "already_successful"))
                    self.assertEqual(self.disk.read_bytes(), expected)

    def test_unrelated_changes_during_recovery_refused(self):
        self.interrupted_update("primary table")
        interrupted = self.disk.read_bytes()
        for offset in (0, self.sector + 56, 2 * self.sector + 48, len(self.before) - self.sector + 56):
            with self.subTest(offset=offset):
                changed = bytearray(interrupted)
                changed[offset] ^= 0x80
                self.disk.write_bytes(changed)
                with mock.patch.object(boot_success.os, "pwrite", side_effect=AssertionError("write")):
                    with self.assertRaisesRegex(ValueError, "unrelated"):
                        self.mark()
                self.assertEqual(self.disk.read_bytes(), bytes(changed))

    def test_recovery_refuses_two_incomplete_copies(self):
        self.interrupted_update("primary table")
        changed = bytearray(self.disk.read_bytes())
        expected = expected_success(self.before, self.sector)
        for header in (self.sector, len(changed) - self.sector):
            changed[header:header + self.sector] = self.before[header:header + self.sector]
        self.disk.write_bytes(changed)
        self.assertNotEqual(bytes(changed), self.before)
        self.assertNotEqual(bytes(changed), expected)
        # Primary was still untouched, so also interrupt its table to remove the last valid copy.
        changed[2 * self.sector:2 * self.sector + 16384] = expected[2 * self.sector:2 * self.sector + 16384]
        self.disk.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, "one complete"):
            self.mark()

    def test_disk_fsync_error_never_reports_success(self):
        for fail_at in (1, 2, 3):
            with self.subTest(sync=fail_at):
                self.backup = self.base / ("sync-" + str(fail_at))
                self.disk.write_bytes(self.before)
                calls = 0
                def fail(fd):
                    nonlocal calls
                    if self.is_disk(fd):
                        calls += 1
                        if calls == fail_at:
                            raise OSError(errno.EIO, "simulated disk sync failure")
                    return self.fsync(fd)
                with mock.patch.object(boot_success.os, "fsync", side_effect=fail):
                    with self.assertRaises(OSError):
                        self.mark()
                result = self.mark()
                self.assertIn(result["status"], ("marked_successful", "already_successful"))
                self.assertEqual(self.disk.read_bytes(), expected_success(self.before, self.sector))

    def test_retry_syncs_complete_backup_before_primary_write(self):
        self.interrupted_update("primary table")
        interrupted = self.disk.read_bytes()
        def fail_disk_sync(fd):
            if self.is_disk(fd):
                raise OSError(errno.EIO, "simulated disk sync failure")
            return self.fsync(fd)
        with mock.patch.object(boot_success.os, "fsync", side_effect=fail_disk_sync):
            with self.assertRaises(OSError):
                self.mark()
        self.assertEqual(self.disk.read_bytes(), interrupted)
        self.assertEqual(self.mark(), {"status": "marked_successful"})

    def test_change_after_backup_creation_prevents_live_writes(self):
        persist = boot_success.persist_journal
        changed = bytearray(self.before)
        changed[0] ^= 1
        def change_disk(directory_fd, content):
            persist(directory_fd, content)
            self.disk.write_bytes(changed)
        with mock.patch.object(boot_success, "persist_journal", side_effect=change_disk):
            with self.assertRaisesRegex(ValueError, "unrelated"):
                self.mark()
        self.assertEqual(self.disk.read_bytes(), bytes(changed))

    def test_journal_readback_and_identity_changes_refused(self):
        original = boot_success.verify_journal
        def corrupt(directory_fd, directory, expected):
            journal = directory / "journal.json"
            journal.write_bytes(journal.read_bytes() + b" ")
            return original(directory_fd, directory, expected)
        with mock.patch.object(boot_success, "verify_journal", side_effect=corrupt):
            with self.assertRaisesRegex(ValueError, "readback"):
                self.mark()
        self.assertEqual(self.disk.read_bytes(), self.before)
        replacement = self.base / "replacement.img"
        replacement.write_bytes(self.before)
        os.replace(replacement, self.disk)
        with self.assertRaisesRegex(ValueError, "identity"):
            self.mark()

    def test_regular_sector_override_required_and_symlink_refused(self):
        with self.assertRaisesRegex(ValueError, "explicit sector size"):
            boot_success.mark_successful(self.disk, "system_b", self.backup)
        for sector in (0, 513, 1000, 131072):
            with self.subTest(sector=sector):
                with self.assertRaises(ValueError):
                    boot_success.mark_successful(self.disk, "system_b", self.backup, sector)
        link = self.base / "link.img"
        link.symlink_to(self.disk.name)
        with self.assertRaises(OSError):
            boot_success.mark_successful(link, "system_b", self.backup, self.sector, True)

    def test_backup_symlinks_and_unsafe_permissions_refused(self):
        directory = self.base / "private"
        directory.mkdir(mode=0o700)
        alias = self.base / "alias"
        alias.symlink_to(directory.name, target_is_directory=True)
        for backup in (alias, alias / "child"):
            with self.subTest(backup=backup.name):
                self.backup = backup
                with self.assertRaises(OSError):
                    self.mark()
                self.assertEqual(self.disk.read_bytes(), self.before)
        self.backup = directory
        for mode in (0o755, 0o770, 0o777):
            with self.subTest(mode=mode):
                directory.chmod(mode)
                with self.assertRaisesRegex(ValueError, "private"):
                    self.mark()
                self.assertEqual(self.disk.read_bytes(), self.before)
        directory.chmod(0o700)
        unsafe = self.base / "unsafe"
        unsafe.mkdir()
        unsafe.chmod(0o777)
        self.backup = unsafe / "child"
        with self.assertRaisesRegex(ValueError, "replaced"):
            self.mark()

    def test_journal_ownership_links_and_permissions_checked_before_writes(self):
        self.interrupted_update("primary table")
        current = self.disk.read_bytes()
        journal = self.backup / "journal.json"
        journal.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            self.mark()
        journal.chmod(0o600)
        extra_link = self.base / "extra-link"
        os.link(journal, extra_link)
        with self.assertRaisesRegex(ValueError, "hard links"):
            self.mark()
        extra_link.unlink()
        real_journal = self.backup / "saved-journal"
        journal.rename(real_journal)
        journal.symlink_to(real_journal.name)
        with self.assertRaises(OSError):
            self.mark()
        journal.unlink()
        real_journal.rename(journal)
        owner = os.geteuid()
        with mock.patch.object(boot_success.os, "geteuid", return_value=owner + 1):
            with self.assertRaisesRegex(ValueError, "owned"):
                boot_success.require_private(journal.stat())
        self.assertEqual(self.disk.read_bytes(), current)

    def test_published_journal_survives_directory_sync_failure(self):
        def fail(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode) and (self.backup / "journal.json").exists():
                raise OSError(errno.EIO, "interrupted directory sync")
            return self.fsync(fd)
        with mock.patch.object(boot_success.os, "fsync", side_effect=fail):
            with self.assertRaises(OSError):
                self.mark()
        self.assertEqual(self.disk.read_bytes(), self.before)
        self.assertEqual((self.backup / "journal.json").stat().st_nlink, 1)
        self.assertEqual(self.mark(), {"status": "marked_successful"})
        self.assertEqual(self.disk.read_bytes(), expected_success(self.before, self.sector))

    def test_replaced_backup_directory_prevents_live_write(self):
        persist = boot_success.persist_journal
        def replace(directory_fd, content):
            persist(directory_fd, content)
            self.backup.rename(self.base / "saved-backup")
            self.backup.mkdir(mode=0o700)
        with mock.patch.object(boot_success, "persist_journal", side_effect=replace):
            with self.assertRaisesRegex(ValueError, "identity"):
                self.mark()
        self.assertEqual(self.disk.read_bytes(), self.before)

    def test_large_gpt_fields_fail_bounds_before_array_read(self):
        for offset, field_format, value in ((72, "<Q", (1 << 64) - 1),
                                             (80, "<I", (1 << 32) - 1),
                                             (84, "<I", 1 << 31)):
            with self.subTest(field_offset=offset):
                image = bytearray(self.before)
                struct.pack_into(field_format, image, self.sector + offset, value)
                struct.pack_into("<I", image, self.sector + 16, 0)
                struct.pack_into("<I", image, self.sector + 16,
                                 zlib.crc32(image[self.sector:self.sector + 92]))
                self.disk.write_bytes(image)
                reads = boot_success.read_exact
                def bounded_read(fd, length, start):
                    self.assertLessEqual(length, self.sector)
                    return reads(fd, length, start)
                with mock.patch.object(boot_success, "read_exact", side_effect=bounded_read):
                    with self.assertRaisesRegex(ValueError, "outside disk"):
                        self.mark()
                self.assertEqual(self.disk.read_bytes(), bytes(image))

    def test_block_geometry_uses_both_ioctls_and_refuses_override(self):
        info = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=123)
        for sector in (512, 4096):
            with self.subTest(sector=sector):
                values = [struct.pack("=I", sector), struct.pack("=Q", sector * 256)]
                with mock.patch.object(boot_success.os, "fstat", return_value=info), \
                     mock.patch.object(boot_success.fcntl, "ioctl", side_effect=values) as ioctl:
                    geometry = boot_success.disk_geometry(-1, None)
                self.assertEqual(geometry["sector_size"], sector)
                self.assertEqual(geometry["size"], sector * 256)
                self.assertEqual(ioctl.call_args_list, [
                    mock.call(-1, boot_success.BLKSSZGET, bytes(4)),
                    mock.call(-1, boot_success.BLKGETSIZE64, bytes(8)),
                ])
        with mock.patch.object(boot_success.os, "fstat", return_value=info):
            with self.assertRaisesRegex(ValueError, "only for regular files"):
                boot_success.disk_geometry(-1, 512)

    def test_exclusive_disk_lock(self):
        with self.disk.open("rb") as disk:
            boot_success.fcntl.flock(disk.fileno(), boot_success.fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.mark()
        self.assertEqual(self.disk.read_bytes(), self.before)

    def test_cli_status_only_for_success_and_errors(self):
        arguments = ["--disk", str(self.disk), "--partition-label", "system_b",
                     "--backup-dir", str(self.backup), "--sector-size", str(self.sector)]
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(boot_success.main(arguments), 0)
        self.assertEqual(json.loads(output.getvalue()), {"status": "would_mark_successful"})
        self.assertEqual(errors.getvalue(), "")
        self.disk.unlink()
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(boot_success.main(arguments), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(json.loads(errors.getvalue()), {"status": "error"})
        for invalid in ([], arguments + ["--unknown-sensitive-value"]):
            output, errors = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                with self.assertRaises(SystemExit) as error:
                    boot_success.main(invalid)
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(json.loads(errors.getvalue()), {"status": "error"})

    def test_retry_count_decrement_after_interruption_is_adopted(self):
        for sector in (512, 4096):
            for delta in (-1, -5):
                with self.subTest(sector=sector, delta=delta):
                    self.sector = sector
                    self.before = synthetic_disk(sector)
                    self.backup = self.base / f"retry-{sector}-{delta}"
                    self.disk.write_bytes(self.before)
                    self.interrupted_after_journal()
                    journal = (self.backup / "journal.json").read_bytes()
                    # The next boot spends a retry before userspace can try again.
                    spent = adjust_retry_count(self.before, sector, delta=delta)
                    self.disk.write_bytes(spent)
                    with mock.patch.object(boot_success.os, "pwrite",
                                           side_effect=AssertionError("write")):
                        self.assertEqual(self.mark(apply=False),
                                         {"status": "would_mark_successful"})
                    self.assertEqual((self.backup / "journal.json").read_bytes(), journal)
                    self.assertEqual(self.disk.read_bytes(), spent)
                    self.assertEqual(self.mark(), {"status": "marked_successful"})
                    self.assertEqual(self.disk.read_bytes(), expected_success(spent, sector))
                    self.assertNotEqual((self.backup / "journal.json").read_bytes(), journal)
                    with mock.patch.object(boot_success.os, "pwrite",
                                           side_effect=AssertionError("write")):
                        self.assertEqual(self.mark(), {"status": "already_successful"})

    def test_retry_rebase_refuses_any_other_change(self):
        self.interrupted_after_journal()
        journal = (self.backup / "journal.json").read_bytes()
        spent = adjust_retry_count(self.before, self.sector)
        changed_attributes = bytearray(spent)
        for header in (self.sector, len(spent) - self.sector):
            table = struct.unpack_from("<Q", spent, header + 72)[0] * self.sector
            entry = table + 128 + 48
            attributes = struct.unpack_from("<Q", spent, entry)[0]
            struct.pack_into("<Q", changed_attributes, entry, attributes ^ (1 << 60))
        repair_crcs(changed_attributes, self.sector)
        header_change = bytearray(spent)
        header_change[self.sector + 100] ^= 1
        varied = {"attributes": bytes(changed_attributes),
                  "one copy": adjust_retry_count(self.before, self.sector, primary_only=True),
                  "header": bytes(header_change),
                  "increase": adjust_retry_count(self.before, self.sector, delta=1),
                  "other partition": adjust_retry_count(spent, self.sector, selected=0)}
        for stale in ((self.sector,), (len(spent) - self.sector,),
                      (self.sector, len(spent) - self.sector)):
            invalid = bytearray(spent)
            for header in stale:
                invalid[header:header + self.sector] = self.before[header:header + self.sector]
            varied[f"stale CRCs {stale}"] = bytes(invalid)
        for name, change in varied.items():
            with self.subTest(change=name):
                self.assertNotEqual(change, self.before)
                self.disk.write_bytes(change)
                with mock.patch.object(boot_success.os, "pwrite",
                                       side_effect=AssertionError("write")):
                    with self.assertRaisesRegex(ValueError, "unrelated"):
                        self.mark()
                self.assertEqual(self.disk.read_bytes(), change)
                self.assertEqual((self.backup / "journal.json").read_bytes(), journal)

    def test_interruption_during_rebased_transition_recovers(self):
        for sector in (512, 4096):
            for stop in ("backup header", "primary table", "primary header"):
                with self.subTest(sector=sector, stop=stop):
                    self.sector = sector
                    self.before = synthetic_disk(sector)
                    self.backup = self.base / f"rebase-{sector}-{stop}"
                    self.disk.write_bytes(self.before)
                    self.interrupted_update("backup header")
                    # The bootloader repairs the damaged copy from the surviving
                    # old primary, then decrements the selected partition's count.
                    spent = adjust_retry_count(self.before, sector)
                    self.disk.write_bytes(spent)
                    self.interrupted_update(stop)
                    self.assertEqual(self.mark(), {"status": "marked_successful"})
                    self.assertEqual(self.disk.read_bytes(), expected_success(spent, sector))

    def test_repeated_bootloader_repair_and_retry_decrement_recovers(self):
        for sector in (512, 4096):
            with self.subTest(sector=sector):
                self.sector = sector
                self.before = synthetic_disk(sector)
                self.backup = self.base / f"repeated-boot-{sector}"
                self.disk.write_bytes(self.before)
                spent = self.before
                for _ in range(3):
                    self.interrupted_update("backup header")
                    # The old primary survives each interrupted backup update.
                    # The next boot reconstructs both copies and spends a retry.
                    spent = adjust_retry_count(spent, sector)
                    self.disk.write_bytes(spent)
                self.assertEqual(self.mark(), {"status": "marked_successful"})
                self.assertEqual(self.disk.read_bytes(), expected_success(spent, sector))

    def test_power_loss_after_rebase_keeps_a_durable_disk_baseline(self):
        persist = boot_success.persist_journal
        for sector in (512, 4096):
            with self.subTest(sector=sector):
                self.sector = sector
                self.before = synthetic_disk(sector)
                self.backup = self.base / f"power-loss-{sector}"
                self.disk.write_bytes(self.before)
                self.interrupted_after_journal()
                durable = self.before
                self.disk.write_bytes(adjust_retry_count(self.before, sector, delta=-2))

                def sync(fd):
                    nonlocal durable
                    result = self.fsync(fd)
                    if self.is_disk(fd):
                        durable = self.disk.read_bytes()
                    return result

                def power_loss(*args, **kwargs):
                    persist(*args, **kwargs)
                    raise OSError(errno.EIO, "power loss after journal replacement")

                with mock.patch.object(boot_success.os, "fsync", side_effect=sync), \
                        mock.patch.object(boot_success, "persist_journal", side_effect=power_loss):
                    with self.assertRaises(OSError):
                        self.mark()
                # Discard volatile disk bytes, then model the next boot spending
                # another retry. Only a disk fsync may advance the durable image.
                rebooted = adjust_retry_count(durable, sector)
                self.disk.write_bytes(rebooted)
                self.assertEqual(self.mark(), {"status": "marked_successful"})
                self.assertEqual(self.disk.read_bytes(), expected_success(rebooted, sector))

    def test_rebase_disk_sync_failure_preserves_the_previous_journal(self):
        self.interrupted_after_journal()
        journal = (self.backup / "journal.json").read_bytes()
        spent = adjust_retry_count(self.before, self.sector)
        self.disk.write_bytes(spent)

        def fail(fd):
            if self.is_disk(fd):
                raise OSError(errno.EIO, "disk sync failure")
            return self.fsync(fd)

        with mock.patch.object(boot_success.os, "fsync", side_effect=fail):
            with self.assertRaises(OSError):
                self.mark()
        self.assertEqual((self.backup / "journal.json").read_bytes(), journal)
        self.assertEqual(self.disk.read_bytes(), spent)
        self.assertEqual(self.mark(), {"status": "marked_successful"})

    def test_journal_rebase_failures_never_write_disk_and_are_retryable(self):
        rename = os.rename
        for stage in ("write", "file sync", "rename", "directory sync"):
            with self.subTest(stage=stage):
                self.backup = self.base / ("durable-" + stage)
                self.disk.write_bytes(self.before)
                self.interrupted_after_journal()
                spent = adjust_retry_count(self.before, self.sector)
                self.disk.write_bytes(spent)
                journal = (self.backup / "journal.json").read_bytes()
                published = False
                def fail_write(fd, data, offset):
                    if self.is_disk(fd):
                        self.fail("Disk write before journal is durable")
                    if stage == "write":
                        self.pwrite(fd, data[:17], offset)
                        raise OSError(errno.EIO, "journal write failure")
                    return self.pwrite(fd, data, offset)
                def fail_sync(fd):
                    mode = os.fstat(fd).st_mode
                    if ((stage == "file sync" and stat.S_ISREG(mode) and not self.is_disk(fd)) or
                            (stage == "directory sync" and published and stat.S_ISDIR(mode))):
                        raise OSError(errno.EIO, "journal sync failure")
                    return self.fsync(fd)
                def fail_rename(*args, **kwargs):
                    nonlocal published
                    if stage == "rename":
                        raise OSError(errno.EIO, "journal rename failure")
                    rename(*args, **kwargs)
                    published = True
                with mock.patch.object(boot_success.os, "pwrite", side_effect=fail_write), \
                        mock.patch.object(boot_success.os, "fsync", side_effect=fail_sync), \
                        mock.patch.object(boot_success.os, "rename", side_effect=fail_rename):
                    with self.assertRaises(OSError):
                        self.mark()
                self.assertEqual(self.disk.read_bytes(), spent)
                if not published:
                    self.assertEqual((self.backup / "journal.json").read_bytes(), journal)
                self.assertEqual(sorted(path.name for path in self.backup.iterdir()),
                                 ["journal.json"])
                self.assertEqual(self.mark(), {"status": "marked_successful"})
                self.assertEqual(self.disk.read_bytes(), expected_success(spent, self.sector))

    def interrupted_after_journal(self):
        def fail(fd, data, offset):
            if self.is_disk(fd):
                raise OSError(errno.EIO, "power loss")
            return self.pwrite(fd, data, offset)
        with mock.patch.object(boot_success.os, "pwrite", side_effect=fail):
            with self.assertRaises(OSError):
                self.mark()
        self.assertEqual(self.disk.read_bytes(), self.before)


if __name__ == "__main__":
    unittest.main()
