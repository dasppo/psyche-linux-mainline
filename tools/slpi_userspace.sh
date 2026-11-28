#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Configure the installed FastRPC and sensor registry payloads.

configure_slpi_userspace() {
    local dest=$1 overlay=$2 sensors="$1/usr/share/qcom/sm8250/xiaomi/psyche/sensors"
    local socinfo="$1/usr/share/qcom/sm8250/xiaomi/psyche/socinfo"
    ln -sfn libhexagonrpc.so.0.5 "$dest/usr/lib/libhexagonrpc.so.0"
    ln -sfn libhexagonrpc.so.0.5 "$dest/usr/lib/libhexagonrpc.so"
    ln -sfn libc.musl-aarch64.so.1 "$dest/lib/libc.so"
    install -d -m 0755 "$socinfo"
    install -m 0644 "$overlay/socinfo/"* "$socinfo/"
    chmod 0775 "$sensors/persist/registry" "$sensors/persist/registry/registry"
    find "$sensors/persist/registry" -type f -exec chmod 0664 {} +
}
