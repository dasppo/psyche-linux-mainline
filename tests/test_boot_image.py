# SPDX-License-Identifier: GPL-3.0-only
"""Pin the v2 boot image layout written by tools/boot_image.py.

The packer replaces the distribution ``mkbootimg``, so its byte layout is
checked here without depending on any Android host tool: field offsets, page
padding, the sha1 image id and the split command line. A readback through the
upstream ``unpack_bootimg`` runs as well when that tool is installed.
"""
from __future__ import annotations

import hashlib
import importlib.util
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/boot_image.py"

SPEC = importlib.util.spec_from_file_location("boot_image", SCRIPT)
boot_image = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(boot_image)

MAGIC = b"ANDROID!"
HEADER_SIZE = 1660
PAGE = 4096
KERNEL = bytes(range(256)) * 20          # 5120 bytes, not page aligned
RAMDISK = b"\x1f\x8b\x08\x00" + b"r" * 600
DTB = b"\xd0\x0d\xfe\xed" + b"d" * 325
CMDLINE = ("console=ttyMSM0,115200n8 console=tty0 loglevel=7 "
           "modprobe.blacklist=mhi_pci_generic")


def fields(image: bytes) -> dict:
    """Read the v2 header with explicit offsets instead of one packed format."""
    def u32(offset):
        return struct.unpack_from("<I", image, offset)[0]

    def u64(offset):
        return struct.unpack_from("<Q", image, offset)[0]

    return {
        "magic": image[:8],
        "kernel_size": u32(8),
        "kernel_addr": u32(12),
        "ramdisk_size": u32(16),
        "ramdisk_addr": u32(20),
        "second_size": u32(24),
        "second_addr": u32(28),
        "tags_addr": u32(32),
        "page_size": u32(36),
        "header_version": u32(40),
        "os_version": u32(44),
        "name": image[48:64],
        "cmdline": image[64:576],
        "id": image[576:608],
        "extra_cmdline": image[608:1632],
        "recovery_dtbo_size": u32(1632),
        "recovery_dtbo_offset": u64(1636),
        "header_size": u32(1644),
        "dtb_size": u32(1648),
        "dtb_addr": u64(1652),
    }


class HeaderLayout(unittest.TestCase):
    def setUp(self):
        self.image, self.image_id = boot_image.build(KERNEL, RAMDISK, DTB, CMDLINE)

    def test_header_fields_match_the_requested_addresses(self):
        header = fields(self.image)
        self.assertEqual(header["magic"], MAGIC)
        self.assertEqual(header["kernel_size"], len(KERNEL))
        self.assertEqual(header["kernel_addr"], 0x00008000)
        self.assertEqual(header["ramdisk_size"], len(RAMDISK))
        self.assertEqual(header["ramdisk_addr"], 0x01000000)
        self.assertEqual(header["second_size"], 0)
        self.assertEqual(header["second_addr"], 0)
        self.assertEqual(header["tags_addr"], 0x00000100)
        self.assertEqual(header["page_size"], PAGE)
        self.assertEqual(header["header_version"], 2)
        self.assertEqual(header["os_version"], 0)
        self.assertEqual(header["name"], bytes(16))
        self.assertEqual(header["header_size"], HEADER_SIZE)
        self.assertEqual(header["dtb_size"], len(DTB))
        self.assertEqual(header["dtb_addr"], 0x01F00000)
        self.assertEqual(header["recovery_dtbo_size"], 0)
        self.assertEqual(header["recovery_dtbo_offset"], 0)

    def test_sections_follow_the_header_on_page_boundaries(self):
        self.assertEqual(len(self.image) % PAGE, 0)
        offset = PAGE
        for payload in (KERNEL, RAMDISK, DTB):
            self.assertEqual(self.image[offset:offset + len(payload)], payload)
            pad = -len(payload) % PAGE
            self.assertEqual(self.image[offset + len(payload):offset + len(payload) + pad],
                             bytes(pad))
            offset += len(payload) + pad
        self.assertEqual(offset, len(self.image))

    def test_image_id_hashes_each_section_and_its_size(self):
        digest = hashlib.sha1()
        for payload in (KERNEL, RAMDISK, b"", b"", DTB):
            digest.update(payload)
            digest.update(struct.pack("<I", len(payload)))
        self.assertEqual(self.image_id, digest.digest())
        # The header stores the 20-byte digest in a 32-byte field.
        self.assertEqual(fields(self.image)["id"], self.image_id + bytes(12))

    def test_cmdline_is_split_at_the_header_field(self):
        header = fields(self.image)
        encoded = CMDLINE.encode() + b"\x00"
        self.assertEqual(header["cmdline"], (encoded[:511] + b"\x00").ljust(512, b"\x00"))
        self.assertEqual(header["extra_cmdline"], encoded[511:].ljust(1024, b"\x00"))

    def test_long_cmdline_moves_the_tail_into_the_extra_field(self):
        cmdline = "console=ttyMSM0 " + "k" * 900
        image, _ = boot_image.build(KERNEL, RAMDISK, DTB, cmdline)
        header = fields(image)
        self.assertEqual(header["cmdline"],
                         ((cmdline.encode() + b"\x00")[:511] + b"\x00").ljust(512, b"\x00"))
        self.assertTrue(header["extra_cmdline"].startswith(b"k" * 100))

    def test_oversized_cmdline_is_rejected(self):
        with self.assertRaises(ValueError):
            boot_image.build(KERNEL, RAMDISK, DTB, "c" * (512 + 1024))

    def test_empty_payloads_are_rejected(self):
        for name, args in (("kernel", (b"", RAMDISK, DTB)),
                           ("dtb", (KERNEL, RAMDISK, b""))):
            with self.subTest(name=name), self.assertRaises(ValueError):
                boot_image.build(*args, CMDLINE)

    def test_unsupported_page_size_is_rejected(self):
        with self.assertRaises(ValueError):
            boot_image.build(KERNEL, RAMDISK, DTB, CMDLINE, page_size=1000)


class CommandLine(unittest.TestCase):
    def run_pack(self, output: Path, **overrides):
        command = [sys.executable, str(SCRIPT), "pack",
                   "--kernel", str(self.kernel), "--ramdisk", str(self.ramdisk),
                   "--dtb", str(self.dtb), "--cmdline", CMDLINE,
                   "--output", str(output)]
        for flag, value in overrides.items():
            command += [f"--{flag.replace('_', '-')}", str(value)]
        return subprocess.run(command, capture_output=True, text=True, timeout=60)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.kernel = self.directory / "Image.gz"
        self.ramdisk = self.directory / "ramdisk"
        self.dtb = self.directory / "board.dtb"
        self.kernel.write_bytes(KERNEL)
        self.ramdisk.write_bytes(RAMDISK)
        self.dtb.write_bytes(DTB)
        self.output = self.directory / "boot.img"

    def test_pack_is_deterministic_and_leaves_no_staging_file(self):
        first = self.run_pack(self.output)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("[PASS]", first.stdout)
        self.assertEqual(self.output.read_bytes(), boot_image.build(KERNEL, RAMDISK, DTB, CMDLINE)[0])
        second = self.directory / "boot2.img"
        self.assertEqual(self.run_pack(second).returncode, 0)
        self.assertEqual(self.output.read_bytes(), second.read_bytes())
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()),
                         ["Image.gz", "board.dtb", "boot.img", "boot2.img", "ramdisk"])

    def test_a_rejected_input_keeps_the_previous_image(self):
        self.output.write_bytes(b"previous image")
        empty = self.directory / "empty.dtb"
        empty.write_bytes(b"")
        result = self.run_pack(self.output, dtb=empty)
        self.assertEqual(result.returncode, 1)
        self.assertIn("[FAIL]", result.stderr)
        self.assertEqual(self.output.read_bytes(), b"previous image")

    @unittest.skipUnless(shutil.which("unpack_bootimg"), "unpack_bootimg is required")
    def test_upstream_reader_recovers_every_payload(self):
        result = self.run_pack(self.output)
        self.assertEqual(result.returncode, 0, result.stderr)
        unpacked = self.directory / "unpacked"
        readback = subprocess.run(
            ["unpack_bootimg", "--boot_img", str(self.output), "--out", str(unpacked)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(readback.returncode, 0, readback.stderr)
        self.assertIn("boot image header version: 2", readback.stdout)
        self.assertIn("modprobe.blacklist=mhi_pci_generic", readback.stdout)
        self.assertEqual((unpacked / "kernel").read_bytes(), KERNEL)
        self.assertEqual((unpacked / "ramdisk").read_bytes(), RAMDISK)
        self.assertEqual((unpacked / "dtb").read_bytes(), DTB)


if __name__ == "__main__":
    unittest.main()
