#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Validate a Xiaomi 12X DTB and Android DTBO container without device access.

The Qualcomm bootloader's ufdt path requires /__symbols__ in the base and
/__fixups__ in each overlay. The other path does not use ufdt.
"""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

try:
    import libfdt
except ImportError:  # pragma: no cover
    print("[FAIL] python module 'libfdt' is required", file=sys.stderr)
    raise SystemExit(2)

DTBO_MAGIC = 0xD7B7AB1E
TABLE = struct.Struct(">8I")

EXPECT_MSM_PLATFORM = 0x164      # SM8250
EXPECT_MSM_SOCREV = 0x20001      # v2.1
EXPECT_BOARD_VARIANT = 0x30      # Board type selected by the bootloader.


def props_of(tree: "libfdt.Fdt", node: int) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    pos = tree.first_property_offset(node, quiet=(libfdt.NOTFOUND,))
    while pos >= 0:
        prop = tree.get_property_by_offset(pos)
        if prop.name in out:
            raise ValueError(f"duplicate property {prop.name!r} at node offset {node}")
        out[prop.name] = bytes(prop)
        pos = tree.next_property_offset(pos, quiet=(libfdt.NOTFOUND,))
    return out


def children_of(tree: "libfdt.Fdt", node: int) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    names: set[str] = set()
    pos = tree.first_subnode(node, quiet=(libfdt.NOTFOUND,))
    while pos >= 0:
        name = tree.get_name(pos)
        if name in names:
            raise ValueError(f"duplicate child {name!r} at node offset {node}")
        names.add(name)
        out.append((name, pos))
        pos = tree.next_subnode(pos, quiet=(libfdt.NOTFOUND,))
    return out


def u32s(value: bytes | None) -> tuple[int, ...]:
    """Decode a big-endian cell array, rejecting stray bytes.

    Silently dropping a trailing partial cell used to turn a malformed
    qcom,board-id into a shorter array that still satisfied the checks.
    """
    if not value:
        return ()
    if len(value) % 4:
        raise ValueError(f"{len(value)}-byte cell property is not a whole number of cells")
    return tuple(v for (v,) in struct.iter_unpack(">I", value))


def checked_fdt(data: bytes) -> "libfdt.Fdt":
    """Validate the entire tree against the actual supplied buffer length."""
    if len(data) < 40:
        raise ValueError("FDT is shorter than its header")
    result = libfdt.fdt_check_full(bytearray(data), len(data))
    if result != 0:
        raise libfdt.FdtException(result)
    tree = libfdt.Fdt(data)
    pending = [0]
    while pending:
        node = pending.pop()
        props_of(tree, node)
        pending.extend(offset for _, offset in children_of(tree, node))
    return tree


def describe_dtb(path: Path) -> dict:
    data = path.read_bytes()
    tree = checked_fdt(data)
    root_props = props_of(tree, 0)
    names = [n for n, _ in children_of(tree, 0)]

    memory_nodes = [n for n in names if n == "memory" or n.startswith("memory@")]
    chosen = "chosen" in names
    symbols = "__symbols__" in names
    deltas = "qcom,pmic-id" in root_props

    return {
        "path": path,
        "size": len(data),
        "names": names,
        "msm_id": u32s(root_props.get("qcom,msm-id")),
        "board_id": u32s(root_props.get("qcom,board-id")),
        "pmic_id": u32s(root_props.get("qcom,pmic-id")),
        "pmic_id_size": u32s(root_props.get("qcom,pmic-id-size")),
        "memory_nodes": memory_nodes,
        "chosen": chosen,
        "symbols": symbols,
        "pmic_based_match": deltas,
    }


def check_dtb(path: Path) -> tuple[bool, bool]:
    """Print DTB facts. Return (usable, has_symbols)."""
    try:
        info = describe_dtb(path)
    except (OSError, libfdt.FdtException, ValueError) as error:
        print(f"  [BLOCKER] {path.name}: invalid DTB: {error}")
        return False, False
    usable = True

    print(f"  file        : {path} ({info['size']} bytes)")
    print(f"  qcom,msm-id : {tuple(hex(x) for x in info['msm_id'])}")
    print(f"  qcom,board-id: {tuple(hex(x) for x in info['board_id'])}")
    if info["pmic_based_match"]:
        print(f"  qcom,pmic-id: {tuple(hex(x) for x in info['pmic_id'])} "
              f"(size {info['pmic_id_size'] or 'default 4'}) "
              "-> ABL treats this DTB as DEV_TREE_VERSION_V3")
    else:
        print("  qcom,pmic-id: absent -> ABL treats this DTB as DEV_TREE_VERSION_V2 "
              "and fills pmic matches from BoardPmicTarget()")
    print(f"  /__symbols__: {'present' if info['symbols'] else 'ABSENT'}")
    print(f"  /chosen     : {'present' if info['chosen'] else 'ABSENT'}")
    print(f"  memory node : {info['memory_nodes'] or 'ABSENT'}")

    if len(info["msm_id"]) != 2:
        print("  [BLOCKER] qcom,msm-id is not exactly two cells "
              f"({len(info['msm_id'])} cells); DeviceTreeCompatible() pairs platform "
              "and SoC revision and rejects anything else")
        usable = False
    elif info["msm_id"] != (EXPECT_MSM_PLATFORM, EXPECT_MSM_SOCREV):
        print(f"  [BLOCKER] qcom,msm-id "
              f"{tuple(hex(x) for x in info['msm_id'])} != "
              f"{tuple(hex(x) for x in (EXPECT_MSM_PLATFORM, EXPECT_MSM_SOCREV))}; "
              "DeviceTreeCompatible() drops the blob and the bootloader halts")
        usable = False

    if len(info["board_id"]) != 2:
        print("  [BLOCKER] qcom,board-id is not exactly two cells "
              f"({len(info['board_id'])} cells); the bootloader compares "
              "board type and platform type as one pair")
        usable = False
    elif info["board_id"][0] & 0xFF != EXPECT_BOARD_VARIANT:
        print(f"  [BLOCKER] qcom,board-id variant byte "
              f"{info['board_id'][0] & 0xFF:#x} != platform type "
              f"{EXPECT_BOARD_VARIANT:#x}; platform_dt_absolute_match() rejects it")
        usable = False
    elif info["board_id"][0] >> 8:
        print(f"  [WARN] qcom,board-id board type byte is "
              f"{(info['board_id'][0] >> 8) & 0xFF:#x}; it must match the SMEM board "
              "type or the blob is skipped")

    if not info["chosen"]:
        print("  [BLOCKER] /chosen missing: UpdateDeviceTree() returns EFI_NOT_FOUND")
        usable = False

    if not info["memory_nodes"]:
        print("  [BLOCKER] no memory node at all: UpdateDeviceTree() returns EFI_NOT_FOUND")
        usable = False
    elif "memory" not in info["memory_nodes"]:
        print("  [WARN] the node is "
              f"{info['memory_nodes'][0]}, not bare 'memory'. ABL resolves the literal "
              "path '/memory'; FdtRw.c only prefix-matches 'memory' vs "
              "'memory@<addr>' when EnableNewNodeSearchFuc is built in.")

    return usable, info["symbols"]


def check_dtbo(path: Path, *, require_empty_fixups: bool = False) -> tuple[bool, int, int]:
    """Return (container usable, entry count, entries carrying /__fixups__)."""
    data = path.read_bytes()
    if len(data) < TABLE.size:
        print(f"  {path.name}: {len(data)} bytes -> shorter than a dt_table_header")
        return False, 0, 0
    magic, total, hs, es, count, start, page, version = TABLE.unpack_from(data)
    if magic != DTBO_MAGIC:
        print(f"  {path.name}: magic {magic:#010x} != {DTBO_MAGIC:#010x}")
        print("  -> Not an Android DTBO container; bootloader fallback is not evaluated.")
        return False, 0, 0
    table_end = start + count * es
    if (hs != TABLE.size or es != TABLE.size or version != 0 or count == 0
            or start < hs or table_end > total or total > len(data)):
        print(f"  {path.name}: malformed table header "
              f"(header_size={hs} entry_size={es} version={version})")
        return False, 0, 0

    with_fixups = 0
    for index in range(count):
        size, offset, *_ = TABLE.unpack_from(data, start + index * es)
        if size < 40 or offset < table_end or offset + size > total:
            print(f"  {path.name}: entry {index} has a bad extent")
            return False, count, with_fixups
        try:
            tree = checked_fdt(data[offset:offset + size])
            nodes = dict(children_of(tree, 0))
            fixup_node = nodes.get("__fixups__")
            if require_empty_fixups and fixup_node is not None:
                if props_of(tree, fixup_node) or children_of(tree, fixup_node):
                    raise ValueError("boot assembly requires an empty /__fixups__ table")
        except (libfdt.FdtException, ValueError) as error:
            print(f"  {path.name}: entry {index} has an invalid FDT: {error}")
            return False, count, with_fixups
        if fixup_node is not None:
            with_fixups += 1

    print(f"  {path.name}: {count} entries, {with_fixups} carry /__fixups__")
    return True, count, with_fixups


def check_vendor_boot(path: Path) -> None:
    data = path.read_bytes()
    if data[:8] != b"VNDRBOOT":
        print(f"  {path.name}: not a vendor_boot image")
        return
    # struct vendor_boot_img_hdr_v3, bootimg.h. These fields live near the end
    # of the fixed 2112-byte header, not at the offsets used by boot_img_hdr_v3.
    version, page, kernel_addr, ramdisk_addr, vendor_ramdisk = struct.unpack_from(
        "<5I", data, 8)
    header_size, = struct.unpack_from("<I", data, 2096)
    dtb_size, = struct.unpack_from("<I", data, 2100)
    dtb_addr, = struct.unpack_from("<Q", data, 2104)
    start = page + (vendor_ramdisk + page - 1) // page * page
    print(f"  {path.name}: header v{version} page={page} header_size={header_size} "
          f"vendor_ramdisk={vendor_ramdisk} dtb_size={dtb_size} dtb_addr={dtb_addr:#x}")
    print(f"    load addresses: kernel={kernel_addr:#x} ramdisk={ramdisk_addr:#x}")
    if header_size != 2112:
        print(f"  [WARN] unexpected vendor_boot v3 header size {header_size}")
    if dtb_size == 0:
        print("  [WARN] vendor_boot contains no DTB")
        return
    if start + dtb_size > len(data):
        print("  [WARN] vendor_boot DTB extends past end of file")
        return
    offset, index = start, 0
    while offset + 40 <= start + dtb_size:
        size, = struct.unpack_from(">I", data, offset + 4)
        if size < 40 or offset + size > start + dtb_size:
            print(f"  [WARN] malformed FDT at blob {index}")
            return
        try:
            info = describe_dtb_bytes(data[offset:offset + size])
        except (libfdt.FdtException, ValueError) as error:
            print(f"  [WARN] blob {index}: unreadable identifiers: {error}")
            return
        print(f"    blob {index}: {size} bytes msm-id="
              f"{tuple(hex(x) for x in info['msm_id'])} board-id="
              f"{tuple(hex(x) for x in info['board_id'])} "
              f"pmic-id={'yes' if info['pmic_based_match'] else 'no'} "
              f"__symbols__={'yes' if info['symbols'] else 'no'}")
        offset += size
        index += 1


def describe_dtb_bytes(blob: bytes) -> dict:
    tree = libfdt.Fdt(blob)
    root_props = props_of(tree, 0)
    names = [n for n, _ in children_of(tree, 0)]
    return {
        "msm_id": u32s(root_props.get("qcom,msm-id")),
        "board_id": u32s(root_props.get("qcom,board-id")),
        "pmic_based_match": "qcom,pmic-id" in root_props,
        "symbols": "__symbols__" in names,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dtb", type=Path)
    parser.add_argument("--dtbo", type=Path)
    parser.add_argument("--require-dtbo", action="store_true",
                        help="require a valid Android DTBO with empty fixup tables")
    parser.add_argument("--vendor-boot", type=Path)
    args = parser.parse_args()
    if args.require_dtbo and args.dtbo is None:
        parser.error("--require-dtbo requires --dtbo")
    if not any((args.dtb, args.dtbo, args.vendor_boot)):
        parser.error("give at least one of --dtb/--dtbo/--vendor-boot")
    for label, path in (("--dtb", args.dtb), ("--dtbo", args.dtbo),
                        ("--vendor-boot", args.vendor_boot)):
        if path is not None and not path.is_file():
            parser.error(f"{label} is not a file: {path}")

    usable = True
    has_symbols = False

    if args.dtb:
        print("== mainline DTB ==")
        usable, has_symbols = check_dtb(args.dtb)

    dtbo_usable = None
    entries = fixups = 0
    if args.dtbo:
        print("== dtbo candidate ==")
        dtbo_usable, entries, fixups = check_dtbo(
            args.dtbo, require_empty_fixups=args.require_dtbo)

    if args.vendor_boot:
        print("== vendor_boot blobs ==")
        check_vendor_boot(args.vendor_boot)

    print("== verdict ==")
    if not usable:
        print("[FAIL] ABL aborts before the kernel entry. Fix the [BLOCKER] lines.")
        return 1

    if dtbo_usable is None:
        print("[INFO] dtbo not analysed; branch selection unknown.")
        return 0

    if not dtbo_usable:
        if args.require_dtbo:
            print("[FAIL] DTBO is not a usable overlay image; required for boot assembly.")
            return 1
        print("[INFO] DTBO is not a usable overlay image; this check does not evaluate bootloader fallback.")
        return 0

    print("[INFO] dtbo is a usable overlay image -> ABL branch 2 (ufdt overlay).")
    failures = []
    if not has_symbols:
        failures.append(
            "mainline DTB has no /__symbols__: ufdt_overlay_do_fixups() returns -1 "
            "-> 'ApplyOverlay: ufdt apply overlay failed' -> fastboot")
    if entries and fixups != entries:
        failures.append(
            f"{entries - fixups}/{entries} dtbo entries lack /__fixups__: the same "
            "ufdt_overlay_do_fixups() check fails")
    if failures:
        for item in failures:
            print(f"[FAIL] {item}")
        return 1

    print("[PASS] overlay prerequisites are all present. Verify on device.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
