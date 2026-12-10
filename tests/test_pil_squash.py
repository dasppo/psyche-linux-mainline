# SPDX-License-Identifier: GPL-3.0-only
"""The squashed PIL image must keep the .mdt header the loader parses."""

import struct
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/pil_squash.py"
AARCH64 = 0xB7


def build_mdt(segments, phoff=64):
    """Return an ELF64 .mdt whose program headers describe `segments`."""
    phentsize = 56
    header = bytearray(phoff)
    header[:7] = b"\x7fELF\x02\x01\x01"
    struct.pack_into(
        "<HHIQQQIHHH", header, 16,
        2,              # e_type = ET_EXEC
        AARCH64,        # e_machine
        1,              # e_version
        0,              # e_entry
        phoff,          # e_phoff
        0,              # e_shoff
        0,              # e_flags
        phoff,          # e_ehsize
        phentsize,      # e_phentsize
        len(segments),  # e_phnum
    )
    header.extend(b"\x00" * (phentsize * len(segments)))
    for index, (p_offset, p_filesz) in enumerate(segments):
        struct.pack_into(
            "<IIQQQQQQ", header, phoff + index * phentsize,
            1,              # p_type = PT_LOAD
            5,              # p_flags = R|X
            p_offset,       # p_offset
            p_offset,       # p_vaddr
            p_offset,       # p_paddr
            p_filesz,       # p_filesz
            p_filesz,       # p_memsz
            0x1000,         # p_align
        )
    return bytes(header)


class SquashPil(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def run_tool(self, mdt, out):
        return subprocess.run(
            ["python3", str(SCRIPT), str(mdt), str(out)],
            capture_output=True, text=True, check=False,
        )

    def stage(self, segments, payloads):
        mdt = build_mdt(segments)
        (self.root / "modem.mdt").write_bytes(mdt)
        for index, data in payloads.items():
            (self.root / f"modem.b{index:02d}").write_bytes(data)
        return self.root / "modem.mdt"

    def test_header_and_segments_land_at_their_offsets(self):
        mdt = self.stage([(0x100, 4), (0x200, 3)], {0: b"aaaa", 1: b"bbb"})
        out = self.root / "modem.mbn"
        result = self.run_tool(mdt, out)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[OK]", result.stdout)
        image = out.read_bytes()
        header = mdt.read_bytes()
        self.assertEqual(image[: len(header)], header)
        self.assertEqual(image[0x100:0x104], b"aaaa")
        self.assertEqual(image[0x200:0x203], b"bbb")
        self.assertEqual(len(image), 0x203)

    def test_missing_segment_is_reported(self):
        mdt = self.stage([(0x100, 4)], {})
        result = self.run_tool(mdt, self.root / "modem.mbn")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Missing segment", result.stderr)
        self.assertFalse((self.root / "modem.mbn").exists())

    def test_segment_size_mismatch_is_reported(self):
        mdt = self.stage([(0x100, 4)], {0: b"aa"})
        result = self.run_tool(mdt, self.root / "modem.mbn")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("!= ELF p_filesz 4", result.stderr)
        self.assertFalse((self.root / "modem.mbn").exists())

    def test_overlapping_segments_with_different_data_are_rejected(self):
        mdt = self.stage([(0x100, 4), (0x102, 4)], {0: b"aaaa", 1: b"bbbb"})
        result = self.run_tool(mdt, self.root / "modem.mbn")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("overlaps data ending", result.stderr)
        self.assertFalse((self.root / "modem.mbn").exists())

    def test_hash_table_beyond_the_first_segment_is_dropped(self):
        # slpi.mdt and adsp.mdt are longer than the offset of their first data
        # segment: the tail is a hash table the image does not carry, and the
        # first segment repeats the header block the loader parses.
        mdt = self.stage([(0x00, 0xB0), (0x100, 4)], {1: b"aaaa"})
        header = mdt.read_bytes()
        (self.root / "modem.b00").write_bytes(header)
        with mdt.open("ab") as handle:
            handle.write(b"hash-table")
        out = self.root / "modem.mbn"
        result = self.run_tool(mdt, out)
        self.assertEqual(result.returncode, 0, result.stderr)
        image = out.read_bytes()
        self.assertEqual(len(image), 0x104)
        self.assertEqual(image[: len(header)], header)
        self.assertEqual(image[0x100:0x104], b"aaaa")
        self.assertNotIn(b"hash-table", image)

    def test_header_repeated_by_the_first_segment_is_accepted(self):
        # Real split images ship slpi.b00/adsp.b00 as an exact copy of the .mdt
        # header block, so that overlap has to squash cleanly.
        mdt = self.stage([(0x00, 0xB0), (0x100, 4)], {1: b"aaaa"})
        header = mdt.read_bytes()
        (self.root / "modem.b00").write_bytes(header[:0xB0])
        out = self.root / "modem.mbn"
        result = self.run_tool(mdt, out)
        self.assertEqual(result.returncode, 0, result.stderr)
        image = out.read_bytes()
        self.assertEqual(image[: len(header)], header)
        self.assertEqual(image[0x100:0x104], b"aaaa")

    def test_segment_replacing_the_header_is_rejected(self):
        mdt = self.stage([(0x00, 0xB0)], {0: b"\xff" * 0xB0})
        result = self.run_tool(mdt, self.root / "modem.mbn")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not keep the .mdt header", result.stderr)
        self.assertFalse((self.root / "modem.mbn").exists())

    def test_non_elf_input_is_rejected(self):
        bogus = self.root / "modem.mdt"
        bogus.write_bytes(b"not an elf, but long enough to pass the length check" + b" " * 8)
        result = self.run_tool(bogus, self.root / "modem.mbn")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is not a valid ELF/MDT file", result.stderr)


if __name__ == "__main__":
    unittest.main()
