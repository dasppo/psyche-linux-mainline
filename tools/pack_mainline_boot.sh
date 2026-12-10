#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Assemble a single header-v2 boot and read back its actual payloads.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
bundle=$1
output=$2
ramdisk="$output/psyche-initramfs.cpio.gz"
release=$(<"$bundle/kernel.release")
dtbo=${PSYCHE_DTBO:?Set PSYCHE_DTBO}
work=$(mktemp -d "$output/.pack.XXXXXX")
trap 'rm -rf -- "$work"' EXIT

gzip -n -c "$bundle/Image" > "$work/Image.gz"
python3 "$root/tools/add_symbols_node.py" --in "$bundle/sm8250-xiaomi-psyche.dtb" --out "$work/board.dtb"
cmdline=$(sed -e '/^[[:space:]]*#/d' -e '/^[[:space:]]*$/d' "$root/kernel/configs/cmdline.fragment")
[[ -n "$cmdline" && $(printf '%s\n' "$cmdline" | wc -l) == 1 ]]
name=psyche-boot-v2.img
# tools/boot_image.py writes the same v2 header as mkbootimg; the packaged
# mkbootimg of some distributions cannot run at all because it imports a module
# it does not ship. Readback below still uses the upstream unpack_bootimg.
python3 "$root/tools/boot_image.py" pack --kernel "$work/Image.gz" --ramdisk "$ramdisk" \
    --dtb "$work/board.dtb" --pagesize 4096 --base 0x00000000 --kernel-offset 0x00008000 \
    --ramdisk-offset 0x01000000 --dtb-offset 0x01f00000 --cmdline "$cmdline" \
    --output "$work/$name"
unpack_bootimg --boot_img "$work/$name" --out "$work/unpacked" > "$work/header"
grep -q 'boot image header version: 2' "$work/header"
grep -Fq 'modprobe.blacklist=mhi_pci_generic' "$work/header"
cmp "$work/board.dtb" "$work/unpacked/dtb"
gzip -dc "$work/unpacked/kernel" | cmp "$bundle/Image" -
cmp "$ramdisk" "$work/unpacked/ramdisk"
# The kernel walks past a cpio trailer and unpacks any following archive, while
# `cpio -i` stops at the first one. A second archive could therefore replace a
# file the readback compares, so require exactly one archive and nothing but
# padding after its trailer.
python3 - "$work/unpacked/ramdisk" <<'NEWC'
import gzip
import sys

stream = gzip.decompress(open(sys.argv[1], "rb").read())
offset = 0
while True:
    header = stream[offset:offset + 110]
    if len(header) != 110 or header[:6] != b"070701":
        sys.exit("ramdisk is not a single newc archive")
    fields = [int(header[6 + 8 * i:14 + 8 * i], 16) for i in range(13)]
    name_size, file_size = fields[11], fields[6]
    name = stream[offset + 110:offset + 110 + name_size - 1]
    offset += 110 + name_size
    offset += -offset % 4
    offset += file_size
    offset += -offset % 4
    if name == b"TRAILER!!!":
        break
if offset > len(stream) or any(stream[offset:]):
    sys.exit("ramdisk carries data after the cpio trailer")
NEWC
python3 "$root/tools/validate_board_boot.py" --dtb "$work/unpacked/dtb" --dtbo "$dtbo" --require-dtbo

read_cpio() { gzip -dc "$work/unpacked/ramdisk" | cpio --quiet -i --to-stdout "$1"; }
read_cpio init | cmp "$root/kernel/initramfs/init" -
read_cpio usr/lib/modules/f2fs.ko | cmp "$bundle/modules/lib/modules/$release/kernel/fs/f2fs/f2fs.ko" -
read_cpio etc/psyche-kernel-release | cmp "$bundle/kernel.release" -
read_cpio etc/psyche-kernel-build-id > "$work/id"
sha256sum "$bundle/SHA256SUMS" | cut -d' ' -f1 | cmp "$work/id" -
mv -- "$work/$name" "$output/"
printf '[PASS] Boot v2 readback: ARM64 Image, mainline DTB, rescue and exact F2FS payload\n'
