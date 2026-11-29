#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Assemble and verify the single pair, without compiling, mounting, or flashing.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
[[ $# == 2 && -n $2 && ${2##*/} != . && ${2##*/} != .. ]] || {
    echo 'usage: assemble_mainline.sh BUNDLE NEW_OUTPUT_DIRECTORY' >&2
    exit 2
}
bundle=$(realpath -- "$1")
parent=$(realpath -e -- "$(dirname -- "$2")")
[[ -d "$parent" && -O "$parent" && $(stat -c %a -- "$parent") == 700 ]] || {
    echo '[FAIL] The output parent must be owned by the builder and have mode 0700.' >&2
    exit 1
}
final="$parent/$(basename -- "$2")"
[[ ! -e "$final" && ! -L "$final" ]] || { echo "[FAIL] Output already exists: $final" >&2; exit 1; }
work=$(mktemp -d "$parent/.assemble.XXXXXX")
trap 'rm -rf -- "$work"' EXIT

if [[ -n "${EXTRA_CONFIG:-}" ]]; then
    python3 "$root/tools/verify_kernel_bundle.py" --extra-config "$EXTRA_CONFIG" "$bundle"
else
    python3 "$root/tools/verify_kernel_bundle.py" "$bundle"
fi
python3 "$root/tools/audit_mainline_dtb.py" "$bundle/sm8250-xiaomi-psyche.dtb"
bash "$root/tools/build_mainline_initramfs.sh" "$bundle" "$work"
bash "$root/tools/pack_mainline_boot.sh" "$bundle" "$work"
bash "$root/tools/build_mainline_rootfs.sh" "$bundle" "$work"
rm -f -- "$work/psyche-initramfs.cpio.gz"
install -m 0600 "$bundle/source.commit" "$work/"
sha256sum "$bundle/SHA256SUMS" | cut -d' ' -f1 > "$work/kernel-bundle.id"
(cd "$work" && sha256sum psyche-boot-v2.img psyche-rootfs.img > SHA256SUMS && sha256sum -c SHA256SUMS)
mv -T --no-clobber -- "$work" "$final"
[[ ! -e "$work" ]]
printf '[OK] Verified boot/rootfs pair: %s\n' "$final"
