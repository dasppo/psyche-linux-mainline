#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Collect kernel build outputs and record their checksums.
set -euo pipefail
build=$1 bundle=$2 commit=$3 cc=$4
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
release=$(<"$build/include/config/kernel.release")
[[ "$release" == 7.2.0-psyche && "$commit" =~ ^[0-9a-f]{40}$ ]]
rm -f -- "$bundle/modules/lib/modules/$release/"{build,source}
install -m 0644 "$build/arch/arm64/boot/Image" "$build/.config" "$build/include/config/kernel.release" "$bundle/"
install -m 0644 "$build/arch/arm64/boot/dts/qcom/sm8250-xiaomi-psyche.dtb" "$bundle/"
"$cc" -static -Os -s -Wall -Wextra -Werror "$root/kernel/initramfs/reboot.c" -o "$bundle/reboot-bootloader"
chmod 0755 "$bundle/reboot-bootloader"
printf '%s\n' "$commit" > "$bundle/source.commit"
(
    cd "$bundle"
    find . -type f ! -path ./SHA256SUMS -print0 | LC_ALL=C sort -z | xargs -0 sha256sum
) > "$bundle/SHA256SUMS"
