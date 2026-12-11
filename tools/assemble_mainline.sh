#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Assemble and verify the single pair. Only the standalone RDP compatibility
# helper is compiled; the script does not mount or flash a device.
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

distro=${DISTRO:-${PSYCHE_DISTRO:-alpine}}
python3 "$root/tools/distro_profile.py" require-buildable "$distro"
default_desktop=$(python3 "$root/tools/distro_profile.py" default-desktop "$distro")
desktop=${DESKTOP:-${PSYCHE_DESKTOP:-$default_desktop}}
python3 "$root/tools/distro_profile.py" validate-desktop "$distro" "$desktop"
# The kernel bundle is distribution independent; the rootfs adapter is not.
# Refuse an unsupported distribution here as well so a direct invocation cannot
# skip the check the Makefile performs, and take the assembler from the registry
# instead of hard-coding one distribution's script.
rootfs_builder=$(python3 "$root/tools/distro_profile.py" property "$distro" rootfs_builder)
[[ -f $rootfs_builder ]] || { echo "[FAIL] Missing rootfs assembler: $rootfs_builder" >&2; exit 1; }
userspace_commit=${PSYCHE_USERSPACE_COMMIT:-}
if [[ -z "$userspace_commit" ]] && git -C "$root" rev-parse --git-dir >/dev/null 2>&1; then
    userspace_commit=$(git -C "$root" rev-parse HEAD)
fi
userspace_id=${PSYCHE_USER_SOURCE_ID:-${userspace_commit:-unknown}}

if [[ -n "${EXTRA_CONFIG:-}" ]]; then
    python3 "$root/tools/verify_kernel_bundle.py" --extra-config "$EXTRA_CONFIG" "$bundle"
else
    python3 "$root/tools/verify_kernel_bundle.py" "$bundle"
fi
python3 "$root/tools/audit_mainline_dtb.py" "$bundle/sm8250-xiaomi-psyche.dtb"
bash "$root/tools/build_mainline_initramfs.sh" "$bundle" "$work"
bash "$root/tools/pack_mainline_boot.sh" "$bundle" "$work"
DISTRO="$distro" DESKTOP="$desktop" bash "$rootfs_builder" "$bundle" "$work"
# Every family adapter records the offline inputs it resolved; without the record
# the pair cannot be compared against a later build, so this is not optional.
[[ -f $work/build-inputs.json ]] || {
    echo '[FAIL] The rootfs assembler did not record its build inputs' >&2; exit 1; }
rm -f -- "$work/psyche-initramfs.cpio.gz"
install -m 0600 "$bundle/source.commit" "$work/"
sha256sum "$bundle/SHA256SUMS" | cut -d' ' -f1 > "$work/kernel-bundle.id"
printf '%s\n' "$userspace_commit" > "$work/userspace.commit"
printf '%s\n' "$userspace_id" > "$work/userspace.id"
printf '%s\n' "$desktop" > "$work/desktop"
family=$(python3 "$root/tools/distro_profile.py" property "$distro" family)
python3 "$root/tools/desktop_profile.py" --family "$family" manifest "$desktop" "$work/desktop-profile.json" >/dev/null
python3 "$root/tools/release_manifest.py" create \
    --bundle "$bundle" \
    --boot "$work/psyche-boot-v2.img" \
    --rootfs "$work/psyche-rootfs.img" \
    --desktop-profile "$work/desktop-profile.json" \
    --userspace-commit "$userspace_commit" \
    --userspace-source-id "$userspace_id" \
    --distro "$distro" \
    --build-inputs "$work/build-inputs.json" \
    --output "$work/compatibility.json" >/dev/null
python3 "$root/tools/release_manifest.py" verify "$work/compatibility.json" --bundle "$bundle"
(cd "$work" && sha256sum psyche-boot-v2.img psyche-rootfs.img compatibility.json \
    desktop-profile.json build-inputs.json userspace.commit userspace.id desktop \
    kernel-bundle.id source.commit > SHA256SUMS \
    && sha256sum -c SHA256SUMS)
mv -T --no-clobber -- "$work" "$final"
[[ ! -e "$work" ]]
printf '[OK] Verified boot/rootfs pair: %s\n' "$final"
