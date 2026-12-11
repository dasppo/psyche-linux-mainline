#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Build and verify the header-v2 boot image without compiling the kernel.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
[[ $# == 2 && -n "$2" && ${2##*/} != . && ${2##*/} != .. ]] || {
    echo 'usage: build_mainline_boot_image.sh BUNDLE NEW_OUTPUT_DIRECTORY' >&2
    exit 2
}
bundle=$(realpath -- "$1")
parent=$(realpath -e -- "$(dirname -- "$2")")
[[ -d "$parent" && -O "$parent" ]] || {
    echo '[FAIL] The output parent must exist and be owned by the builder.' >&2
    exit 1
}
final="$parent/$(basename -- "$2")"
[[ ! -e "$final" && ! -L "$final" ]] || { echo "[FAIL] Output already exists: $final" >&2; exit 1; }
work=$(mktemp -d "$parent/.boot.XXXXXX")
trap 'rm -rf -- "$work"' EXIT

distro=${DISTRO:-${PSYCHE_DISTRO:-alpine}}
python3 "$root/tools/distro_profile.py" require-buildable "$distro"
default_desktop=$(python3 "$root/tools/distro_profile.py" default-desktop "$distro")
desktop=${DESKTOP:-${PSYCHE_DESKTOP:-$default_desktop}}
python3 "$root/tools/distro_profile.py" validate-desktop "$distro" "$desktop"
if [[ -n "${EXTRA_CONFIG:-}" ]]; then
    python3 "$root/tools/verify_kernel_bundle.py" --extra-config "$EXTRA_CONFIG" "$bundle"
else
    python3 "$root/tools/verify_kernel_bundle.py" "$bundle"
fi
python3 "$root/tools/audit_mainline_dtb.py" "$bundle/sm8250-xiaomi-psyche.dtb"
bash "$root/tools/build_mainline_initramfs.sh" "$bundle" "$work"
bash "$root/tools/pack_mainline_boot.sh" "$bundle" "$work"
rm -f -- "$work/psyche-initramfs.cpio.gz"
install -m 0600 "$bundle/source.commit" "$work/source.commit"
sha256sum "$bundle/SHA256SUMS" | cut -d' ' -f1 > "$work/kernel-bundle.id"
printf '%s\n' "${PSYCHE_USERSPACE_COMMIT:-unknown}" > "$work/userspace.commit"
printf '%s\n' "${PSYCHE_USER_SOURCE_ID:-unknown}" > "$work/userspace.id"
printf '%s\n' "$desktop" > "$work/desktop"
family=$(python3 "$root/tools/distro_profile.py" property "$distro" family)
python3 "$root/tools/desktop_profile.py" --family "$family" manifest "$desktop" "$work/desktop-profile.json" >/dev/null
mv -T --no-clobber -- "$work" "$final"
[[ ! -e "$work" ]]
printf '[OK] Verified boot image: %s\n' "$final"
