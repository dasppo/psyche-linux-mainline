# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic FDT fixtures exercise the real dtc and libfdt command-line paths."""
import gzip
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
DTC = shutil.which("dtc")
HAS_LIBFDT = importlib.util.find_spec("libfdt") is not None
TABLE = struct.Struct(">8I")
MAGIC = 0xD7B7AB1E
BASE = """/dts-v1/;
/memreserve/ 0x80000000 0x1000;
/ {
    #address-cells = <2>;
    #size-cells = <2>;
    qcom,msm-id = <0x164 0x20001>;
    qcom,board-id = <0x30 0>;
    chosen {};
    memory { device_type = "memory"; reg = <0 0x80000000 0 0x10000000>; };
    test_node {};
    SYMBOLS
};
"""


def corrupt_structure(blob):
    missing_end = bytearray(blob)
    header = struct.unpack_from(">10I", missing_end)
    struct.pack_into(">I", missing_end, header[2] + header[9] - 4, 4)  # FDT_NOP replaces END
    bad_reservation = bytearray(blob)
    struct.pack_into(">I", bad_reservation, 16, len(blob) - 8)
    return bytes(missing_end), bytes(bad_reservation)


class DtcFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def dtb(self, text):
        result = subprocess.run(
            [DTC, "-qqq", "-I", "dts", "-O", "dtb"], input=text.encode(),
            capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return result.stdout

    def run_tool(self, name, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / name), *map(str, args)],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, timeout=5,
        )


@unittest.skipUnless(DTC, "dtc is required for FDT integration tests")
class AddSymbols(DtcFixture):
    def convert(self, blob, in_place=False):
        sequence = getattr(self, "conversion_count", 0) + 1
        self.conversion_count = sequence
        source = self.directory / f"input-{sequence}.dtb"
        source.write_bytes(blob)
        target = source if in_place else self.directory / "output" / f"board-{sequence}.dtb"
        result = self.run_tool("add_symbols_node.py", "--in", source, "--out", target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(target.is_file(), "successful conversion must create the requested output")
        return target.read_bytes()

    def test_existing_symbols_are_copied_byte_for_byte(self):
        blob = self.dtb(BASE.replace("SYMBOLS", '__symbols__ { target = "/test_node"; };'))
        self.assertEqual(self.convert(blob), blob)

    def test_existing_symbols_allow_in_place_output(self):
        blob = self.dtb(BASE.replace("SYMBOLS", "__symbols__ {};"))
        self.assertEqual(self.convert(blob, in_place=True), blob)

    def test_added_symbols_change_nothing_else_in_the_tree(self):
        """Byte offsets move, but every other node and property must survive."""
        blob = self.dtb(BASE.replace("SYMBOLS", ""))
        converted = self.convert(blob)

        def lines(data):
            decoded = subprocess.run([DTC, "-qqq", "-I", "dtb", "-O", "dts"], input=data,
                                     capture_output=True, timeout=5)
            self.assertEqual(decoded.returncode, 0, decoded.stderr)
            kept = [line for line in decoded.stdout.decode().splitlines() if line.strip()]
            for index, line in enumerate(kept):
                if line.strip() == "__symbols__ {":
                    del kept[index:index + 2]
                    break
            return kept

        self.assertEqual(lines(converted), lines(blob))

    def test_every_reservation_record_is_kept_in_order(self):
        text = BASE.replace(
            "/memreserve/ 0x80000000 0x1000;",
            "/memreserve/ 0x80000000 0x1000;\n/memreserve/ 0x90000000 0x2000;")
        blob = self.dtb(text.replace("SYMBOLS", ""))
        source = self.directory / "multi.dtb"
        source.write_bytes(blob)
        result = self.run_tool("add_symbols_node.py", "--in", source,
                              "--out", self.directory / "multi-out.dtb")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("2 reservation(s)", result.stdout)
        decoded = subprocess.run(
            [DTC, "-qqq", "-I", "dtb", "-O", "dts"],
            input=(self.directory / "multi-out.dtb").read_bytes(),
            capture_output=True, timeout=5)
        self.assertEqual(decoded.returncode, 0, decoded.stderr)
        self.assertIn(b"/memreserve/\t0x0000000080000000 0x0000000000001000;", decoded.stdout)
        self.assertIn(b"/memreserve/\t0x0000000090000000 0x0000000000002000;", decoded.stdout)

    def test_added_symbols_are_idempotent_and_keep_existing_data(self):
        blob = self.dtb(BASE.replace("SYMBOLS", ""))
        converted = self.convert(blob)
        self.assertNotEqual(converted, blob)
        self.assertEqual(self.convert(converted), converted)
        decoded = subprocess.run(
            [DTC, "-qqq", "-I", "dtb", "-O", "dts"], input=converted,
            capture_output=True, timeout=5,
        )
        self.assertEqual(decoded.returncode, 0, decoded.stderr)
        self.assertIn(b"__symbols__", decoded.stdout)
        self.assertIn(b"test_node", decoded.stdout)
        self.assertIn(b"/memreserve/", decoded.stdout)

    def test_v16_header_is_accepted(self):
        """A v16 blob has no size_dt_struct, so the struct block must be walked."""
        headerless = BASE.replace("SYMBOLS", "")
        result = subprocess.run(
            [DTC, "-qqq", "-V", "16", "-I", "dts", "-O", "dtb"], input=headerless.encode(),
            capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        blob = result.stdout
        self.assertEqual(struct.unpack_from(">I", blob, 20)[0], 16)
        converted = self.convert(blob)
        decoded = subprocess.run(
            [DTC, "-qqq", "-I", "dtb", "-O", "dts"], input=converted,
            capture_output=True, timeout=5,
        )
        self.assertEqual(decoded.returncode, 0, decoded.stderr)
        self.assertIn(b"__symbols__", decoded.stdout)
        self.assertIn(b"/memreserve/", decoded.stdout)

    def test_reservation_map_after_structure_block_is_preserved(self):
        """The map is a terminated record list, not the gap before off_dt_struct."""
        blob = reorder_reservation_map(self.dtb(BASE.replace("SYMBOLS", "")))
        converted = self.convert(blob)
        decoded = subprocess.run(
            [DTC, "-qqq", "-I", "dtb", "-O", "dts"], input=converted,
            capture_output=True, timeout=5,
        )
        self.assertEqual(decoded.returncode, 0, decoded.stderr)
        self.assertIn(b"/memreserve/\t0x0000000080000000 0x0000000000001000;", decoded.stdout)
        self.assertIn(b"__symbols__", decoded.stdout)

    def test_truncated_reservation_map_is_rejected(self):
        blob = bytearray(self.dtb(BASE.replace("SYMBOLS", "")))
        struct.pack_into(">I", blob, 16, 8 * ((len(blob) - 8) // 8))
        result = self.run_tool("add_symbols_node.py", "--in", write_blob(self.directory, bytes(blob)),
                               "--out", self.directory / "rejected.dtb")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not terminated", result.stderr)


def reorder_reservation_map(blob):
    """Move the v17 reservation map behind the strings block without corrupting it."""
    magic, _, off_struct, off_strings, off_rsv, version, last, cpu, size_strings, size_struct = \
        struct.unpack_from(">10I", blob, 0)
    struct_block = blob[off_struct:off_struct + size_struct]
    strings = blob[off_strings:off_strings + size_strings]
    reservations = blob[off_rsv:off_struct]
    position = 40
    new_struct = position
    position += len(struct_block)
    new_strings = position
    position += len(strings)
    position += (8 - position % 8) % 8
    new_rsv = position
    position += len(reservations)
    out = bytearray(position)
    struct.pack_into(">10I", out, 0, magic, position, new_struct, new_strings, new_rsv,
                     version, last, cpu, len(strings), len(struct_block))
    out[new_struct:new_struct + len(struct_block)] = struct_block
    out[new_strings:new_strings + len(strings)] = strings
    out[new_rsv:new_rsv + len(reservations)] = reservations
    return bytes(out)


def write_blob(directory, blob):
    path = directory / "synthetic.dtb"
    path.write_bytes(blob)
    return path


@unittest.skipUnless(DTC and HAS_LIBFDT, "dtc and python libfdt are required")
class ValidateDtbo(DtcFixture):
    def setUp(self):
        super().setUp()
        self.base = self.directory / "board.dtb"
        self.base.write_bytes(self.dtb(BASE.replace("SYMBOLS", "__symbols__ {};")))
        self.overlay = self.dtb("/dts-v1/; / { __fixups__ {}; };")
        self.dtbo = self.directory / "overlay.img"

    def container(self, payload=None, **changes):
        payload = self.overlay if payload is None else payload
        header = dict(magic=MAGIC, total=64 + len(payload), hs=32, es=32,
                      count=1, start=32, page=4096, version=0)
        header.update(changes)
        return TABLE.pack(*header.values()) + TABLE.pack(len(payload), 64, 0, 0, 0, 0, 0, 0) + payload

    def validate(self, blob, strict=True):
        self.dtbo.write_bytes(blob)
        args = ["--dtb", self.base, "--dtbo", self.dtbo]
        if strict:
            args.append("--require-dtbo")
        return self.run_tool("validate_board_boot.py", *args)

    def assert_invalid(self, blob):
        result = self.validate(blob)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_valid_noop_overlay_is_accepted(self):
        result = self.validate(self.container())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[PASS]", result.stdout)

    def test_short_and_non_container_inputs_are_rejected(self):
        for blob in (b"x", bytes(32)):
            with self.subTest(size=len(blob)):
                self.assert_invalid(blob)

    def test_invalid_header_extents_and_empty_table_are_rejected(self):
        for changes in ({"count": 0}, {"start": 0}, {"total": 32},
                        {"total": 1 << 20}, {"start": 1 << 20}):
            with self.subTest(changes=changes):
                self.assert_invalid(self.container(**changes))

    def test_entry_outside_container_is_rejected(self):
        blob = bytearray(self.container())
        struct.pack_into(">I", blob, 36, len(blob) + 1)
        self.assert_invalid(blob)

    def test_malformed_and_truncated_overlay_are_rejected(self):
        for payload in (b"", bytes(40), self.overlay[:-4]):
            with self.subTest(size=len(payload)):
                self.assert_invalid(self.container(payload))

    def test_full_overlay_structure_is_validated(self):
        for payload in corrupt_structure(self.overlay):
            with self.subTest(payload=payload.hex()):
                self.assert_invalid(self.container(payload))

    def test_base_structure_is_validated_without_tracebacks(self):
        good = self.base.read_bytes()
        for payload in (b"x", bytes(40), good[:-4], *corrupt_structure(good)):
            with self.subTest(payload=payload.hex()):
                self.base.write_bytes(payload)
                result = self.validate(self.container())
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("[FAIL]", result.stdout)
                self.assertNotIn("Traceback", result.stderr)

    def test_strict_mode_rejects_nonempty_external_fixups(self):
        payload = self.dtb('''/dts-v1/; / {
            fragment@0 { target=<0xffffffff>; __overlay__ { test_prop=<1>; }; };
            __fixups__ { missing="/fragment@0:target:0"; };
        };''')
        self.assert_invalid(self.container(payload))

    def test_duplicate_fixup_nodes_cannot_hide_external_fixups(self):
        for nodes in (
            '__fixups__ { missing="/fragment@0:target:0"; }; __second__ {};',
            '__fixups__ {}; __second__ { missing="/fragment@0:target:0"; };',
        ):
            with self.subTest(nodes=nodes):
                payload = self.dtb(f"/dts-v1/; / {{ {nodes} }};")
                payload = payload.replace(b"__second__\0", b"__fixups__\0")
                self.assert_invalid(self.container(payload))

    def test_duplicate_names_inside_base_or_overlay_are_rejected(self):
        trees = (
            "__symbols__ { first {}; other {}; };",
            "__symbols__ { first=\"one\"; other=\"two\"; };",
        )
        for source in trees:
            payload = self.dtb(BASE.replace("SYMBOLS", source + " __fixups__ {};"))
            payload = payload.replace(b"other\0", b"first\0")
            with self.subTest(source=source, target="overlay"):
                self.assert_invalid(self.container(payload))
            with self.subTest(source=source, target="base"):
                self.base.write_bytes(payload)
                self.assert_invalid(self.container())
            self.base.write_bytes(self.dtb(BASE.replace("SYMBOLS", "__symbols__ {};")))

    def test_overlay_without_fixups_is_rejected(self):
        self.assert_invalid(self.container(self.dtb("/dts-v1/; / {};")))

    def test_diagnostic_mode_retains_non_container_report(self):
        result = self.validate(b"x", strict=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not a usable overlay image", result.stdout)

    def test_missing_input_files_are_reported_without_a_traceback(self):
        absent = self.directory / "absent.bin"
        for label in ("--dtb", "--dtbo", "--vendor-boot"):
            with self.subTest(option=label):
                result = self.run_tool("validate_board_boot.py", label, absent)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"{label} is not a file", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_strict_mode_requires_dtbo_argument(self):
        result = self.run_tool("validate_board_boot.py", "--dtb", self.base, "--require-dtbo")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("requires --dtbo", result.stderr)


@unittest.skipUnless(DTC, "dtc is required for FDT integration tests")
class AtomicOutput(DtcFixture):
    """A rejected blob must never replace the DTB a build will consume."""

    def test_rejected_result_leaves_the_destination_untouched(self):
        source = self.directory / "source.dtb"
        source.write_bytes(self.dtb(BASE.replace("SYMBOLS", "")))
        destination = self.directory / "board.dtb"
        destination.write_bytes(b"previous-good-blob")
        result = self.run_tool("add_symbols_node.py", "--in", source,
                              "--out", destination, "--dtc", "false")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stderr)
        self.assertEqual(destination.read_bytes(), b"previous-good-blob")
        self.assertEqual(sorted(p.name for p in self.directory.iterdir()),
                         ["board.dtb", "source.dtb"])

    def test_destination_symlink_is_followed_and_kept(self):
        source = self.directory / "source.dtb"
        source.write_bytes(self.dtb(BASE.replace("SYMBOLS", "")))
        target = self.directory / "output" / "board.dtb"
        target.parent.mkdir()
        link = self.directory / "link.dtb"
        link.symlink_to(target)
        result = self.run_tool("add_symbols_node.py", "--in", source, "--out", link)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(link.is_symlink())
        self.assertIn(b"__symbols__", target.read_bytes())
        self.assertEqual(sorted(p.name for p in self.directory.iterdir()),
                         ["link.dtb", "output", "source.dtb"])


@unittest.skipUnless(DTC and HAS_LIBFDT, "dtc and python libfdt are required")
class BoardIdentity(DtcFixture):
    """qcom,msm-id and qcom,board-id decide whether ABL ever reaches the kernel."""

    PARTIAL = [0x00, 0x00, 0x00, 0x30, 0x00, 0x00]

    def board(self, msm_id="<0x164 0x20001>", board_id="<0x30 0>"):
        path = self.directory / "board.dtb"
        path.write_bytes(self.dtb(BASE.replace("SYMBOLS", "").replace(
            "qcom,msm-id = <0x164 0x20001>;", f"qcom,msm-id = {msm_id};").replace(
            "qcom,board-id = <0x30 0>;", f"qcom,board-id = {board_id};")))
        return self.run_tool("validate_board_boot.py", "--dtb", path)

    def test_platform_identity_is_accepted(self):
        result = self.board()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("[BLOCKER]", result.stdout)

    def test_foreign_soc_is_a_blocker(self):
        for msm_id in ("<0x165 0x20001>", "<0x164 0x20000>"):
            with self.subTest(msm_id=msm_id):
                result = self.board(msm_id=msm_id)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("[BLOCKER] qcom,msm-id", result.stdout)

    def test_identifier_cell_counts_must_be_exact(self):
        for msm_id, board_id in (("<0x164 0x20001 0x0>", "<0x30 0>"),
                                 ("<0x164 0x20001>", "<0x30 0 0>"),
                                 ("<0x164>", "<0x30 0>"),
                                 ("<0x164 0x20001>", "<0x30>")):
            with self.subTest(msm_id=msm_id, board_id=board_id):
                result = self.board(msm_id=msm_id, board_id=board_id)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("not exactly two cells", result.stdout)
                self.assertNotIn("Traceback", result.stderr)

    def test_partial_cell_property_is_rejected(self):
        result = self.board(board_id="[" + " ".join(f"{byte:02x}" for byte in self.PARTIAL) + "]")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("not a whole number of cells", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_vendor_boot_reports_an_unreadable_blob_without_crashing(self):
        blob = self.dtb("/dts-v1/; / { qcom,msm-id = <0x164 0x20001>; "
                        "qcom,board-id = [" +
                        " ".join(f"{byte:02x}" for byte in self.PARTIAL) +
                        "]; __symbols__ {}; };")
        page = 4096
        header = bytearray(page)
        header[0:8] = b"VNDRBOOT"
        struct.pack_into("<5I", header, 8, 3, page, 0x10000, 0x20000, 0)
        struct.pack_into("<I", header, 2096, 2112)
        struct.pack_into("<I", header, 2100, len(blob))
        struct.pack_into("<Q", header, 2104, 0x30000)
        path = self.directory / "vendor_boot.img"
        path.write_bytes(bytes(header) + blob)
        result = self.run_tool("validate_board_boot.py", "--vendor-boot", path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[WARN] blob 0", result.stdout)
        self.assertNotIn("Traceback", result.stderr)


PACK_TOOLS = ("bash", "gzip", "cpio", "mkbootimg", "unpack_bootimg")


@unittest.skipUnless(DTC and HAS_LIBFDT and all(shutil.which(tool) for tool in PACK_TOOLS),
                     "boot packing requires dtc, libfdt, cpio and Android boot tools")
class PackBoot(DtcFixture):
    def setUp(self):
        super().setUp()
        self.bundle = self.directory / "bundle"
        self.output = self.directory / "output"
        self.bundle.mkdir()
        self.output.mkdir()
        release = "fixture-release"
        module = b"synthetic F2FS payload\n"
        self.image = bytes(56) + b"ARM\x64" + bytes(4)
        (self.bundle / "Image").write_bytes(self.image)
        (self.bundle / "kernel.release").write_text(release + "\n")
        manifest = b"synthetic bundle checksum manifest\n"
        (self.bundle / "SHA256SUMS").write_bytes(manifest)
        module_path = self.bundle / "modules/lib/modules" / release / "kernel/fs/f2fs/f2fs.ko"
        module_path.parent.mkdir(parents=True)
        module_path.write_bytes(module)
        ramfs = self.directory / "ramfs"
        ramfs.mkdir()
        files = {
            "init": (ROOT / "kernel/initramfs/init").read_bytes(),
            "usr/lib/modules/f2fs.ko": module,
            "etc/psyche-kernel-release": (release + "\n").encode(),
            "etc/psyche-kernel-build-id": (hashlib.sha256(manifest).hexdigest() + "\n").encode(),
        }
        for name, payload in files.items():
            path = ramfs / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        archive = subprocess.run(
            ["cpio", "--null", "-o", "-H", "newc", "--owner=0:0"], cwd=ramfs,
            input=("\0".join(files) + "\0").encode(), capture_output=True, timeout=5,
        )
        self.assertEqual(archive.returncode, 0, archive.stderr)
        self.ramdisk = gzip.compress(archive.stdout, mtime=0)
        (self.output / "psyche-initramfs.cpio.gz").write_bytes(self.ramdisk)
        self.dtbo = self.directory / "overlay.img"
        self.boot = self.output / "psyche-boot-v2.img"

    def container(self, payload):
        return (TABLE.pack(MAGIC, 64 + len(payload), 32, 32, 1, 32, 4096, 0)
                + TABLE.pack(len(payload), 64, 0, 0, 0, 0, 0, 0) + payload)

    def pack(self, symbols, overlay):
        self.base = self.dtb(BASE.replace("SYMBOLS", "__symbols__ {};" if symbols else ""))
        (self.bundle / "sm8250-xiaomi-psyche.dtb").write_bytes(self.base)
        self.dtbo.write_bytes(overlay)
        return subprocess.run(
            ["bash", str(ROOT / "tools/pack_mainline_boot.sh"), str(self.bundle), str(self.output)],
            env={**os.environ, "PSYCHE_DTBO": str(self.dtbo), "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, timeout=15,
        )

    def test_real_packer_accepts_base_with_or_without_symbols(self):
        overlay = self.container(self.dtb("/dts-v1/; / { __fixups__ {}; };"))
        for symbols in (False, True):
            with self.subTest(symbols=symbols):
                result = self.pack(symbols, overlay)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                unpacked = self.directory / f"unpacked-{symbols}"
                result = subprocess.run(
                    ["unpack_bootimg", "--boot_img", str(self.boot), "--out", str(unpacked)],
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("boot image header version: 2", result.stdout)
                self.assertEqual(gzip.decompress((unpacked / "kernel").read_bytes()), self.image)
                self.assertEqual((unpacked / "ramdisk").read_bytes(), self.ramdisk)
                if symbols:
                    self.assertEqual((unpacked / "dtb").read_bytes(), self.base)
                self.assertFalse(list(self.output.glob(".pack.*")))

    def test_second_archive_is_rejected_before_publication(self):
        # cpio -i in the readback stops at the first trailer; the kernel does
        # not, so an appended archive could replace the init just compared.
        extra = self.directory / "extra"
        extra.mkdir()
        (extra / "init").write_bytes(b"#!/bin/sh\nexit 0\n")
        archive = subprocess.run(
            ["cpio", "--null", "-o", "-H", "newc", "--owner=0:0"], cwd=extra,
            input=b"init\0", capture_output=True, timeout=5,
        )
        self.assertEqual(archive.returncode, 0, archive.stderr)
        self.ramdisk = gzip.compress(gzip.decompress(self.ramdisk) + archive.stdout, mtime=0)
        (self.output / "psyche-initramfs.cpio.gz").write_bytes(self.ramdisk)
        result = self.pack(False, self.container(self.dtb("/dts-v1/; / {};")))
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("data after the cpio trailer", result.stderr)
        self.assertFalse(self.boot.exists())

    def test_invalid_dtbo_never_publishes_a_boot_image(self):
        for overlay in (b"x", self.container(self.dtb("/dts-v1/; / {};"))):
            with self.subTest(size=len(overlay)):
                result = self.pack(True, overlay)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("[FAIL]", result.stdout)
                self.assertFalse(self.boot.exists())
                self.assertFalse(list(self.output.glob(".pack.*")))

    def test_invalid_dtbo_preserves_an_existing_boot_image(self):
        previous = b"previous verified boot fixture"
        self.boot.write_bytes(previous)
        result = self.pack(True, b"x")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.boot.read_bytes(), previous)


if __name__ == "__main__":
    unittest.main()
