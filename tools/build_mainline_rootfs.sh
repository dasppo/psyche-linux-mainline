#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Assemble a Nura/Alpine rootfs with a selectable desktop offline. Only the
# standalone RDP compatibility helper is compiled.
set -euo pipefail
umask 022

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
overlays="$root/nura_pmaports/rootfs"
# Distro-agnostic board userspace lives in shared/ so every distribution
# installs the same gadget and MTP sources instead of forking them.
shared="$root/shared/rootfs"
# Supervision is shared by init system, not by distribution: the OpenRC script
# here is the Alpine member of services/openrc, and services/systemd holds the
# units Debian, Ubuntu and Arch install.
services="$root/services"
desktop=${DESKTOP:-${PSYCHE_DESKTOP:-kde}}
python3 "$root/tools/distro_profile.py" validate-desktop alpine "$desktop" >/dev/null
desktop_session=$(python3 "$root/tools/desktop_profile.py" property "$desktop" session)
desktop_display_manager=$(python3 "$root/tools/desktop_profile.py" property "$desktop" display_manager)
desktop_service=$(python3 "$root/tools/desktop_profile.py" property "$desktop" service)
account_json=$(python3 "$root/tools/desktop_profile.py" account "$desktop")
read -r daemon_user daemon_uid daemon_group daemon_gid daemon_primary_group daemon_primary_gid daemon_home daemon_shell < <(
    python3 -c 'import json, sys; a = json.load(sys.stdin); print(*(a[key] for key in ("user", "uid", "group", "gid", "primary_group", "primary_gid", "home", "shell")))' <<<"$account_json"
)
mapfile -t desktop_packages < <(python3 "$root/tools/desktop_profile.py" packages "$desktop")
mapfile -t desktop_services < <(python3 "$root/tools/desktop_profile.py" services "$desktop")
source "$root/tools/slpi_userspace.sh"
hardware=${PSYCHE_HARDWARE_ROOT:?Set PSYCHE_HARDWARE_ROOT}
authorized_keys=${PSYCHE_AUTHORIZED_KEYS:?Set PSYCHE_AUTHORIZED_KEYS}
minirootfs_tgz=${PSYCHE_ALPINE_ROOTFS:?Set PSYCHE_ALPINE_ROOTFS}
apk_static=${PSYCHE_APK_EXECUTABLE:?Set PSYCHE_APK_EXECUTABLE}
cache_base=${PSYCHE_APK_CACHE:?Set PSYCHE_APK_CACHE}
slpi_ssc_apk=${PSYCHE_SSC_APK:?Set PSYCHE_SSC_APK}
qcam_binary=${PSYCHE_QCAM_BINARY:-}
libcamera_overlay=${PSYCHE_LIBCAMERA_OVERLAY:-}
img_size="${PSYCHE_ROOTFS_SIZE:-$(python3 "$root/tools/desktop_profile.py" property "$desktop" rootfs_size)}"
# Container engine support is opt-in: it needs docker and containerd APKs in
# PSYCHE_APK_CACHE, which cannot be pinned without the signed package inputs.
containers=${PSYCHE_CONTAINERS:-0}
case $containers in
    0|1) ;;
    *) printf '[FAIL] PSYCHE_CONTAINERS must be 0 or 1, not %s\n' "$containers" >&2; exit 2 ;;
esac
if [[ $# == 1 && $1 == --preflight ]]; then
    preflight=1
elif [[ $# == 2 ]]; then
    preflight=0
    bundle=$1
    output=$2
    image="$output/psyche-rootfs.img"
    release=$(<"$bundle/kernel.release")
    build_id=$(sha256sum "$bundle/SHA256SUMS" | cut -d' ' -f1)
else
    echo 'usage: [DESKTOP=kde|plasma-mobile|xfce|gnome] build_mainline_rootfs.sh --preflight | BUNDLE OUTPUT' >&2
    exit 2
fi

require_file() { [[ -s "$1" ]] || { printf '[FAIL] Missing input: %s\n' "$1" >&2; exit 1; }; }
# Refuse a staging destination whose real parent is outside the staging tree,
# for example when a tarball or overlay entry is a symlink to a host directory.
stage_inside() {
    python3 - "$rootfs" "$1" <<'PYSTAGE'
import os
import sys

root = os.path.realpath(sys.argv[1])
parent = os.path.realpath(os.path.dirname(sys.argv[2]))
if os.path.commonpath([root, parent]) != root:
    sys.exit(f"Staging path escapes {root}: {sys.argv[2]}")
PYSTAGE
}
require_file "$authorized_keys"
require_file "$minirootfs_tgz"
require_file "$slpi_ssc_apk"
for rel in \
    usr/local/sbin/psyche-usb-gadget \
    usr/local/sbin/psyche-serial-console \
    etc/umtprd/umtprd.conf; do
    require_file "$shared/$rel"
done
require_file "$services/openrc/etc/init.d/psyche-usb"
if [[ $containers == 1 ]]; then
    require_file "$shared/etc/docker/daemon.json"
    for rel in \
        etc/conf.d/docker \
        etc/local.d/containers.start \
        usr/local/sbin/psyche-containers-check; do
        require_file "$overlays/containers/$rel"
    done
fi
if [[ -n $libcamera_overlay ]]; then
    [[ -d $libcamera_overlay/usr && ! -L $libcamera_overlay && ! -L $libcamera_overlay/usr ]] || {
        printf '[FAIL] Missing libcamera overlay usr tree: %s\n' "$libcamera_overlay" >&2
        exit 1
    }
    for rel in \
        usr/lib/libcamera.so.0.7.1 \
        usr/lib/libcamera-base.so.0.7.1 \
        usr/lib/libcamera/ipa/ipa_soft_simple.so \
        usr/lib/libcamera/ipa/ipa_soft_simple.so.sign \
        usr/bin/qcam; do
        require_file "$libcamera_overlay/$rel"
    done
    python3 - "$libcamera_overlay" <<'PYLIBCAM'
from pathlib import Path
import sys

overlay = Path(sys.argv[1]) / "usr"
# Files the runtime loads as code. Checking them by name instead of by magic
# keeps a stray text file (an HTML error page saved as libcamera.so, say) from
# passing as "not an ELF, therefore not a foreign ELF".
ELF_PAYLOADS = {
    "lib/libcamera.so.0.7.1",
    "lib/libcamera-base.so.0.7.1",
    "lib/libcamera/ipa/ipa_soft_simple.so",
    "bin/qcam",
}
# rglob() descends a symlinked directory but never reports it, so filter
# after the walk instead of while collecting regular files.
for path in sorted(overlay.rglob("*")):
    if path.is_symlink():
        raise SystemExit(f"libcamera overlay contains symlink: {path}")
    if not path.is_file():
        continue
    rel = path.relative_to(overlay).as_posix()
    data = path.read_bytes()
    if rel.endswith(".sign"):
        if not data:
            raise SystemExit(f"libcamera overlay signature is empty: {path}")
        continue
    if rel not in ELF_PAYLOADS and ".so" not in Path(rel).name:
        continue
    if len(data) < 20 or data[:7] != b"\x7fELF\x02\x01\x01" or data[18:20] != b"\xb7\x00":
        raise SystemExit(f"libcamera overlay file is not AArch64: {path}")
PYLIBCAM
fi
if [[ -n $qcam_binary ]]; then
    require_file "$qcam_binary"
    python3 - "$qcam_binary" <<'PYQCAM'
from pathlib import Path
import sys

data = Path(sys.argv[1]).read_bytes()
if (len(data) < 64 or data[:7] != b"\x7fELF\x02\x01\x01"
        or data[16:18] not in (b"\x02\x00", b"\x03\x00")
        or data[18:20] != b"\xb7\x00"):
    raise SystemExit("qcam input is not an AArch64 ELF executable")
PYQCAM
fi
[[ -x "$apk_static" && -d "$cache_base" ]]
python3 "$root/tools/rootfs_hardware.py" check "$hardware"

work=$(mktemp -d "${output:-${TMPDIR:-/tmp}}/.rootfs.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
rootfs="$work/rootfs"

# The pinned KPipeWire labels otherwise valid software streams as H.264 Level
# 6.2, and FreeRDP 3.33 defaults to Extended Security while KRDP 6.6 disables
# NLA. Compile one dependency-free compatibility helper during image assembly;
# the preflight path checks its source instead.
rdp_compat_shim=
if [[ $desktop_display_manager == sddm ]]; then
    require_file "$overlays/desktops/kde/remote-desktop/rdp-compat-shim.c"
    if (( ! preflight )); then
        cross_cc="${CROSS_COMPILE:-aarch64-linux-gnu-}gcc"
        command -v "$cross_cc" >/dev/null || {
            printf '[FAIL] Missing cross compiler: %s\n' "$cross_cc" >&2
            exit 1
        }
        rdp_compat_shim="$work/rdp-compat.so"
        "$cross_cc" -Os -s -shared -fPIC -nostdlib -fno-stack-protector \
            -Wl,-z,now -Wl,-z,relro \
            -o "$rdp_compat_shim" "$overlays/desktops/kde/remote-desktop/rdp-compat-shim.c"
        python3 - "$rdp_compat_shim" <<'PYELF'
from pathlib import Path
import sys
data = Path(sys.argv[1]).read_bytes()
if data[:4] != b"\x7fELF" or data[18:20] != b"\xb7\x00":
    raise SystemExit("RDP compatibility helper is not an AArch64 ELF shared object")
PYELF
    fi
fi
cache="$work/apk"
mkdir -p "$rootfs" "$cache"
tar --no-same-owner -xzf "$minirootfs_tgz" -C "$rootfs" --exclude='./dev/*' --exclude='dev/*'
mkdir -p "$rootfs"/{dev,proc,sys,run,tmp,mnt/userdata,var/empty,etc/runlevels/{sysinit,boot,default,shutdown},etc/local.d,etc/udev/rules.d,usr/local/sbin}
mkdir -p "$rootfs"/lib/firmware/{qcom/sm8250/xiaomi/psyche,ath11k/QCA6390/hw2.0,qca,cirrus}
mkdir -p "$rootfs"/usr/local/share/psyche-audio-calib
mkdir -p "$rootfs"/usr/share/alsa/ucm2/{Xiaomi/psyche,conf.d/sm8250}
mkdir -p "$rootfs"/etc/NetworkManager/conf.d "$rootfs"/usr/local/share/psyche-wifi-calib
mkdir -p "$rootfs"/vendor/etc "$rootfs"/mnt/vendor/persist
chmod 1777 "$rootfs/tmp"
chmod 0755 "$rootfs/var/empty"

stage_inside "$rootfs/etc/resolv.conf"
rm -f -- "$rootfs/etc/resolv.conf"
printf '# Managed by NetworkManager at runtime.\n' > "$rootfs/etc/resolv.conf"
install -m 0644 "$overlays/apk-repositories" "$rootfs/etc/apk/repositories"

for cache_source in "$cache_base" "${PSYCHE_APK_EXTRA_CACHE:-}"; do
    [[ -n "$cache_source" ]] || continue
    [[ -d "$cache_source" ]] || { printf '[FAIL] Missing signed APK cache: %s\n' "$cache_source" >&2; exit 1; }
    # The first cache supplies the indexes and wins on duplicate filenames.
    cache_source=$(realpath -- "$cache_source")
    for cached in "$cache_source"/*; do
        [[ -f "$cached" ]] || continue
        name=${cached##*/}
        [[ -e "$cache/$name" ]] || ln -s -- "$cached" "$cache/$name"
    done
done
mapfile -t packages < "$overlays/camera-packages.txt"
mapfile -t -O "${#packages[@]}" packages < <(grep -vE '^(#|$)' "$overlays/modem/packages.txt")
mapfile -t -O "${#packages[@]}" packages < <(printf '%s\n' "${desktop_packages[@]}")
cached_lists=("$overlays/modem/cached-packages.txt")
if [[ $containers == 1 ]]; then
    cached_lists+=("$overlays/containers/cached-packages.txt")
fi
cached_packages=()
missing_cached=()
for cached_list in "${cached_lists[@]}"; do
    while IFS= read -r name; do
        [[ -n "$name" && "$name" != \#* ]] || continue
        [[ "$name" == "${name##*/}" && "$name" != . && "$name" != .. ]] || {
            printf '[FAIL] Invalid cached package name: %s\n' "$name" >&2
            exit 1
        }
        if [[ -s "$cache_base/$name" ]]; then
            cached_packages+=("$cache_base/$name")
        else
            missing_cached+=("$name")
        fi
    done < "$cached_list"
done
# Report the whole gap at once: collecting one missing file per run turns a
# cache top-up into a guessing game.
if (( ${#missing_cached[@]} )); then
    printf '[FAIL] %d cached package(s) missing from %s:\n' \
        "${#missing_cached[@]}" "$cache_base" >&2
    printf '  %s\n' "${missing_cached[@]}" >&2
    exit 1
fi
apk=("$apk_static" --no-network --arch aarch64 --root "$rootfs" --keys-dir "$rootfs/etc/apk/keys" --cache-dir "$cache")
apk_args=(add --no-scripts
    openrc openssh-server openssh-sftp-server openssh-client \
    e2fsprogs util-linux iproute2 ca-certificates tzdata bash chrony curl kmod \
    eudev libdrm-tests mesa-dri-gallium mesa-vulkan-freedreno vulkan-loader mesa-egl mesa-gles \
    kmscube vulkan-tools v4l-utils evtest \
    seatd seatd-openrc font-dejavu \
    usbutils i2c-tools upower pciutils \
    dbus dbus-openrc polkit-elogind polkit-openrc iw wireless-regdb wpa_supplicant wpa_supplicant-openrc \
    networkmanager networkmanager-wifi networkmanager-bluetooth networkmanager-cli networkmanager-openrc \
    bluez bluez-openrc bluez-btmgmt \
    qrtr tqftpserv tqftpserv-openrc hexagonrpcd hexagonrpcd-openrc hexagonrpcd-udev \
    "$slpi_ssc_apk" sscregistrygen iio-sensor-proxy iio-sensor-proxy-openrc iio-sensor-proxy-udev \
    alsa-utils alsa-ucm-conf alsa-lib pipewire wireplumber pipewire-alsa pipewire-pulse pipewire-spa-bluez \
    libnfc libnfc-tools linuxconsoletools python3 "${packages[@]}" "${cached_packages[@]}")
if [[ $containers == 1 ]]; then
    # Listed explicitly so the audit can assert each one is installed; apk would
    # otherwise pull engine, CLI, containerd, runc and tini in as dependencies.
    apk_args+=(docker docker-engine docker-cli docker-cli-buildx docker-cli-compose docker-openrc \
        containerd runc tini-static iptables)
fi
"${apk[@]}" "${apk_args[@]}"
# Validate that the selected overlay can also be installed into the package tree.
python3 "$root/tools/rootfs_hardware.py" install "$hardware" "$rootfs"
configure_slpi_userspace "$rootfs" "$overlays/slpi"

# Record the selected desktop and configure an autologin session. The display
# manager owns seat allocation and the session's lifecycle.
stage_inside "$rootfs/etc/psyche-desktop-profile.json"
python3 "$root/tools/desktop_profile.py" manifest "$desktop" \
    "$rootfs/etc/psyche-desktop-profile.json" >/dev/null
cat > "$rootfs/etc/psyche-desktop.conf" <<DESKTOPCONF
desktop=$desktop
session=$desktop_session
display_manager=$desktop_display_manager
service=$desktop_service
DESKTOPCONF
install -d -m 0755 "$rootfs/etc/conf.d"
stage_inside "$rootfs/etc/conf.d/$desktop_service"
conf="$rootfs/etc/conf.d/$desktop_service"
touch "$conf"
grep -q '^rc_need=' "$conf" || printf 'rc_need="elogind"\n' >> "$conf"

# apk --no-scripts skips GLib's trigger. Every GTK-based profile resolves
# GSettings through the compiled cache, and the KDE portal reads it during
# D-Bus activation, so compile it for whichever profile ships schema XML.
schema_dir="$rootfs/usr/share/glib-2.0/schemas"
# The build directory is a caller-supplied path, so it may contain glob
# characters: `compgen -G` (or a bare `*` glob) would read a `[` in the path as
# a bracket expression and silently skip the compile. find() receives the
# directory literally and only its -name pattern is a glob.
schema_xml=$(find "$schema_dir" -maxdepth 1 -type f -name '*.gschema.xml' -print -quit 2>/dev/null || true)
if [ -n "$schema_xml" ]; then
    glib-compile-schemas --strict "$schema_dir"
    chmod 0644 "$schema_dir/gschemas.compiled"
fi

case "$desktop_display_manager" in
    sddm)
        # kde and plasma-mobile run the same plasma-workspace/KWin session; the
        # session file only selects the shell startplasma-wayland loads. Both
        # profiles therefore share these verified KWin, PowerDevil,
        # screen-locker and KRDP assets.
        install -D -m 0755 "$overlays/desktops/kde/sddm.initd" \
            "$rootfs/etc/init.d/sddm"
        install -D -m 0644 "$overlays/desktops/kde/kwinrc" \
            "$rootfs/etc/xdg/kwinrc"
        install -D -m 0644 "$overlays/desktops/kde/powerdevilrc" \
            "$rootfs/etc/xdg/powerdevilrc"
        install -D -m 0644 "$overlays/desktops/kde/kscreenlockerrc" \
            "$rootfs/etc/xdg/kscreenlockerrc"
        install -D -m 0644 "$overlays/desktops/kde/plasma-workspace-env/10-psyche-virtual-keyboard.sh" \
            "$rootfs/etc/xdg/plasma-workspace/env/10-psyche-virtual-keyboard.sh"
        install -D -m 0644 "$overlays/desktops/kde/kwinoutputconfig.json" \
            "$rootfs/etc/xdg/kwinoutputconfig.json"
        install -D -m 0755 "$overlays/desktops/kde/remote-desktop/psyche-krdp-server" \
            "$rootfs/usr/local/libexec/psyche-krdp-server"
        if (( ! preflight )); then
            install -D -m 0755 "$rdp_compat_shim" \
                "$rootfs/usr/local/lib/psyche-krdp/rdp-compat.so"
        fi
        install -D -m 0755 "$overlays/desktops/kde/remote-desktop/psyche-remote-desktop-info" \
            "$rootfs/usr/local/bin/psyche-remote-desktop-info"
        install -D -m 0644 "$overlays/desktops/kde/remote-desktop/psyche-krdp.desktop" \
            "$rootfs/etc/xdg/autostart/psyche-krdp.desktop"
        install -D -m 0644 "$overlays/desktops/kde/remote-desktop/psyche-krdp.desktop" \
            "$rootfs/usr/share/applications/org.kde.krdp-server.desktop"
        install -d -m 0700 "$rootfs/etc/psyche-krdp"
        openssl req -x509 -newkey rsa:2048 -sha256 -nodes -days 3650 \
            -subj '/CN=psyche-remote' \
            -keyout "$rootfs/etc/psyche-krdp/krdp.key" \
            -out "$rootfs/etc/psyche-krdp/krdp.crt" >/dev/null 2>&1
        chmod 0600 "$rootfs/etc/psyche-krdp/krdp.key" "$rootfs/etc/psyche-krdp/krdp.crt"
        openssl x509 -in "$rootfs/etc/psyche-krdp/krdp.crt" -noout -fingerprint -sha256 |
            sed 's/^.*=//' > "$rootfs/etc/psyche-krdp/krdp.fingerprint"
        chmod 0600 "$rootfs/etc/psyche-krdp/krdp.fingerprint"
        install -d -m 0755 "$rootfs/etc/sddm.conf.d"
        cat > "$rootfs/etc/sddm.conf.d/10-psyche.conf" <<SDDMCONF
[Autologin]
User=psyche
Session=$desktop_session
Relogin=false

[General]
HaltCommand=/sbin/poweroff
RebootCommand=/sbin/reboot
Numlock=none

[Users]
MinimumUid=1000
SDDMCONF
        ;;
    lightdm)
        install -d -m 0755 "$rootfs/etc/lightdm/lightdm.conf.d"
        cat > "$rootfs/etc/lightdm/lightdm.conf.d/10-psyche.conf" <<LIGHTDMCONF
[Seat:*]
autologin-user=psyche
autologin-user-timeout=0
autologin-session=${desktop_session%.desktop}
greeter-session=lightdm-gtk-greeter
user-session=${desktop_session%.desktop}
LIGHTDMCONF
        ;;
    gdm)
        install -d -m 0755 "$rootfs/etc/gdm"
        cat > "$rootfs/etc/gdm/custom.conf" <<GDMCONF
[daemon]
AutomaticLoginEnable=True
AutomaticLogin=psyche
DefaultSession=${desktop_session%.desktop}
WaylandEnable=true
TimedLoginEnable=false
GDMCONF
        ;;
    *)
        printf '[FAIL] Unsupported display manager: %s\n' "$desktop_display_manager" >&2
        exit 1
        ;;
esac

# SLPI sensors need one FastRPC service restart after Sensor Core finishes its
# own registry initialization. The one-shot service also starts the sensor
# proxy before the display manager so KWin can claim orientation at session
# startup.
install -D -m 0755 "$overlays/sensors/etc/init.d/polkit" \
    "$rootfs/etc/init.d/polkit"
install -D -m 0755 "$overlays/sensors/etc/init.d/psyche-sensor-init" \
    "$rootfs/etc/init.d/psyche-sensor-init"
install -D -m 0644 "$overlays/sensors/usr/lib/udev/rules.d/99-psyche-sensor.rules" \
    "$rootfs/etc/udev/rules.d/99-psyche-sensor.rules"
install -D -m 0644 "$overlays/camera/usr/lib/udev/rules.d/70-psyche-camera-dma.rules" \
    "$rootfs/etc/udev/rules.d/70-psyche-camera-dma.rules"
install -D -m 0755 "$overlays/camera/usr/local/bin/qcam" \
    "$rootfs/usr/local/bin/qcam"
if [[ -n $libcamera_overlay ]]; then
    # Drop stock IPA modules whose signing key differs from the overlaid libcamera.
    rm -f -- "$rootfs"/usr/lib/libcamera/ipa/ipa*.so*
    # A process substitution would hide a failed find and install nothing.
    # Keep the listing under $work so the EXIT trap removes it on any failure.
    listing="$work/libcamera-overlay.list"
    if ! find "$libcamera_overlay/usr" -type f -print0 > "$listing"; then
        printf '[FAIL] Cannot list the libcamera overlay: %s\n' "$libcamera_overlay/usr" >&2
        exit 1
    fi
    while IFS= read -r -d '' file; do
        rel=${file#"$libcamera_overlay/"}
        install -D -m "$([[ $rel == *.sign ]] && echo 0644 || echo 0755)" "$file" "$rootfs/$rel"
    done < "$listing"
    rm -f -- "$listing"
fi
if [[ -n $qcam_binary ]]; then
    install -m 0755 "$qcam_binary" "$rootfs/usr/bin/qcam"
fi

# Three-button policy daemon. It owns the built-in power and volume devices so
# the display manager and the daemon cannot apply the same key action twice.
install -D -m 0755 "$shared/usr/local/sbin/psyche-keyd" \
    "$rootfs/usr/local/sbin/psyche-keyd"
install -D -m 0755 "$shared/usr/local/sbin/psyche-session-switch" \
    "$rootfs/usr/local/sbin/psyche-session-switch"
install -D -m 0755 "$services/openrc/etc/init.d/psyche-keyd" \
    "$rootfs/etc/init.d/psyche-keyd"
install -D -m 0644 "$shared/etc/psyche-keyd.conf" \
    "$rootfs/etc/psyche-keyd.conf"

install -D -m 0644 "$root/tools/qcom_boot_success.py" \
    "$rootfs/usr/local/lib/psyche/qcom_boot_success.py"
install -D -m 0755 "$shared/usr/local/sbin/psyche-boot-success" \
    "$rootfs/usr/local/sbin/psyche-boot-success"
install -D -m 0755 "$services/openrc/etc/init.d/psyche-boot-success" \
    "$rootfs/etc/init.d/psyche-boot-success"
install -D -m 0755 "$shared/usr/local/sbin/reboot-bootloader" \
    "$rootfs/usr/local/sbin/reboot-bootloader"
if [[ -n ${PSYCHE_BOOT_SUCCESS_CONFIG:-} ]]; then
    require_file "$PSYCHE_BOOT_SUCCESS_CONFIG"
    install -D -m 0600 "$PSYCHE_BOOT_SUCCESS_CONFIG" "$rootfs/etc/psyche-boot-success.json"
fi
ln -sfn /etc/init.d/psyche-boot-success "$rootfs/etc/runlevels/default/psyche-boot-success"

python3 "$root/tools/install_event_logging.py" "$rootfs"

# The installed service's mtime supplies the first offline clock reference.
install -D -m 0755 "$root/nura_pmaports/device/testing/device-xiaomi-psyche/90-psyche-rtc-sanity.sh" \
    "$rootfs/etc/init.d/psyche-rtc-sanity"
ln -sfn /etc/init.d/psyche-rtc-sanity "$rootfs/etc/runlevels/boot/psyche-rtc-sanity"
rm -f -- "$rootfs/etc/local.d/90-psyche-rtc-sanity.start"

if (( preflight )); then
    printf '[PASS] Hardware payload and signed APK installation (offline)\n'
    exit 0
fi
test ! -e "$rootfs/lib/modules"
cp -a -- "$bundle/modules/lib/modules" "$rootfs/lib/"
install -D -m 0755 "$bundle/reboot-bootloader" "$rootfs/usr/local/libexec/psyche-reboot-raw"
printf '%s\n' "$build_id" > "$rootfs/etc/psyche-kernel-build-id"

install -m 0644 "$root/nura_pmaports/audio/ucm2/Xiaomi/psyche/"{psyche,HiFi}.conf \
    "$rootfs/usr/share/alsa/ucm2/Xiaomi/psyche/"
ln -sfn '../../Xiaomi/psyche/psyche.conf' "$rootfs/usr/share/alsa/ucm2/conf.d/sm8250/Xiaomi-12X-psyche.conf"
install -D -m 0644 "$root/nura_pmaports/audio/51-psyche-soft-mixer.conf" \
    "$rootfs/etc/wireplumber/wireplumber.conf.d/51-psyche-soft-mixer.conf"
install -D -m 0644 "$root/nura_pmaports/audio/52-psyche-speaker-format.conf" \
    "$rootfs/etc/wireplumber/wireplumber.conf.d/52-psyche-speaker-format.conf"

# Point FastRPC at the board's writable sensor registry.
install -d -m 0755 "$rootfs/etc/conf.d"
stage_inside "$rootfs/etc/conf.d/hexagonrpcd-sdsp"
cat > "$rootfs/etc/conf.d/hexagonrpcd-sdsp" <<'HEXCONF'
hexagonrpcd_fw_dir="/usr/share/qcom/sm8250/xiaomi/psyche"
HEXCONF

desktop_services_env="${desktop_services[*]}"
FAKEROOTDONTTRYCHOWN=1 fakeroot env \
    ROOT_DIR="$root" \
    ROOTFS="$rootfs" \
    AUTHORIZED_KEYS="$authorized_keys" \
    OUT_IMG="$image" \
    IMG_SIZE="$img_size" \
    DESKTOP_SERVICES="$desktop_services_env" \
    DAEMON_USER="$daemon_user" \
    DAEMON_UID="$daemon_uid" \
    DAEMON_GROUP="$daemon_group" \
    DAEMON_GID="$daemon_gid" \
    DAEMON_PRIMARY_GROUP="$daemon_primary_group" \
    DAEMON_PRIMARY_GID="$daemon_primary_gid" \
    DAEMON_HOME="$daemon_home" \
    DAEMON_SHELL="$daemon_shell" \
    ROOT_PASSWORD_HASH="${PSYCHE_ROOT_PASSWORD_HASH:-}" \
    CONTAINERS="$containers" \
    bash -euo pipefail <<'EOF'
# The heredoc runs under `set -u` with only the variables passed above, so
# every path it needs has to be derived from ROOT_DIR here.
overlays="$ROOT_DIR/nura_pmaports/rootfs"
shared="$ROOT_DIR/shared/rootfs"
services="$ROOT_DIR/services"

chown -R 0:0 "$ROOTFS"
chmod 1777 "$ROOTFS/tmp"
chmod 0755 "$ROOTFS/var/empty"
chmod 0640 "$ROOTFS/etc/shadow" 2>/dev/null || true

for u in "sshd:22:/var/empty" "messagebus:101:/dev/null" "fastrpc:103:/var/lib/fastrpc" "chrony:123:/var/lib/chrony"; do
    IFS=: read -r name uid home <<< "$u"
    grep -q "^${name}:" "$ROOTFS/etc/group" || printf '%s:x:%s:\n' "$name" "$uid" >> "$ROOTFS/etc/group"
    grep -q "^${name}:" "$ROOTFS/etc/passwd" || printf '%s:x:%s:%s:%s:%s:/sbin/nologin\n' "$name" "$uid" "$uid" "$name" "$home" >> "$ROOTFS/etc/passwd"
    grep -q "^${name}:" "$ROOTFS/etc/shadow" || printf '%s:!:19000:0:99999:7:::\n' "$name" >> "$ROOTFS/etc/shadow"
done
grep -q "^seat:" "$ROOTFS/etc/group" || printf 'seat:x:102:root\n' >> "$ROOTFS/etc/group"
grep -q "^plugdev:" "$ROOTFS/etc/group" || printf 'plugdev:x:104:root\n' >> "$ROOTFS/etc/group"
grep -q '^video:' "$ROOTFS/etc/group" || printf 'video:x:27:root\n' >> "$ROOTFS/etc/group"
grep -q '^audio:' "$ROOTFS/etc/group" || printf 'audio:x:18:root\n' >> "$ROOTFS/etc/group"
grep -q '^input:' "$ROOTFS/etc/group" || printf 'input:x:23:root\n' >> "$ROOTFS/etc/group"
grep -q '^render:' "$ROOTFS/etc/group" || printf 'render:x:107:root\n' >> "$ROOTFS/etc/group"

# APK pre-install scripts are skipped for cross-architecture assembly. Polkit
# needs the account declared by polkit-common's pre-install script before dbus
# starts, and its rules directory must be readable by that account. Keep the
# service account deterministic so repeated rootfs builds have stable ownership.
polkitd_uid=108
polkitd_gid=108
existing_uid=$(awk -F: '$1 == "polkitd" { print $3 }' "$ROOTFS/etc/passwd")
existing_gid=$(awk -F: '$1 == "polkitd" { print $3 }' "$ROOTFS/etc/group")
if [[ -n "$existing_uid" && "$existing_uid" != "$polkitd_uid" ]]; then
    printf '[FAIL] Polkit UID mismatch: polkitd=%s expected=%s\n' \
        "$existing_uid" "$polkitd_uid" >&2
    exit 1
fi
if [[ -n "$existing_gid" && "$existing_gid" != "$polkitd_gid" ]]; then
    printf '[FAIL] Polkit GID mismatch: polkitd=%s expected=%s\n' \
        "$existing_gid" "$polkitd_gid" >&2
    exit 1
fi
if awk -F: -v id="$polkitd_uid" -v name=polkitd \
    '$3 == id && $1 != name { found = 1 } END { exit !found }' "$ROOTFS/etc/passwd"; then
    printf '[FAIL] Polkit UID collision: polkitd (%s)\n' "$polkitd_uid" >&2
    exit 1
fi
if awk -F: -v id="$polkitd_gid" -v name=polkitd \
    '$3 == id && $1 != name { found = 1 } END { exit !found }' "$ROOTFS/etc/group"; then
    printf '[FAIL] Polkit GID collision: polkitd (%s)\n' "$polkitd_gid" >&2
    exit 1
fi
grep -q '^polkitd:' "$ROOTFS/etc/group" || \
    printf 'polkitd:x:%s:\n' "$polkitd_gid" >> "$ROOTFS/etc/group"
grep -q '^polkitd:' "$ROOTFS/etc/passwd" || \
    printf 'polkitd:x:%s:%s:Polkit daemon:/var/empty:/sbin/nologin\n' \
        "$polkitd_uid" "$polkitd_gid" >> "$ROOTFS/etc/passwd"
grep -q '^polkitd:' "$ROOTFS/etc/shadow" || \
    printf 'polkitd:!:19000:0:99999:7:::\n' >> "$ROOTFS/etc/shadow"
mkdir -p "$ROOTFS/var/lib/polkit-1"
chown "$polkitd_uid:$polkitd_gid" "$ROOTFS/var/lib/polkit-1"
chmod 0700 "$ROOTFS/var/lib/polkit-1"
if [ -d "$ROOTFS/etc/polkit-1/rules.d" ]; then
    chown "0:$polkitd_gid" "$ROOTFS/etc/polkit-1/rules.d"
    chmod 0750 "$ROOTFS/etc/polkit-1/rules.d"
fi

# APK package scripts are skipped because the target packages are aarch64 while
# assembly runs on the host. Recreate the display manager account declared by
# the upstream package pre-install script and reject any ID collision.
if awk -F: -v id="$DAEMON_UID" -v name="$DAEMON_USER" \
    '$3 == id && $1 != name { found = 1 } END { exit !found }' "$ROOTFS/etc/passwd"; then
    printf '[FAIL] Display manager UID collision: %s (%s)\n' "$DAEMON_USER" "$DAEMON_UID" >&2
    exit 1
fi
if awk -F: -v id="$DAEMON_GID" -v name="$DAEMON_GROUP" \
    '$3 == id && $1 != name { found = 1 } END { exit !found }' "$ROOTFS/etc/group"; then
    printf '[FAIL] Display manager GID collision: %s (%s)\n' "$DAEMON_GROUP" "$DAEMON_GID" >&2
    exit 1
fi
grep -q "^${DAEMON_GROUP}:" "$ROOTFS/etc/group" || \
    printf '%s:x:%s:\n' "$DAEMON_GROUP" "$DAEMON_GID" >> "$ROOTFS/etc/group"
grep -q "^${DAEMON_USER}:" "$ROOTFS/etc/passwd" || \
    printf '%s:x:%s:%s:%s:%s:%s\n' "$DAEMON_USER" "$DAEMON_UID" "$DAEMON_PRIMARY_GID" "$DAEMON_USER" "$DAEMON_HOME" "$DAEMON_SHELL" >> "$ROOTFS/etc/passwd"
grep -q "^${DAEMON_USER}:" "$ROOTFS/etc/shadow" || \
    printf '%s:!:19000:0:99999:7:::\n' "$DAEMON_USER" >> "$ROOTFS/etc/shadow"
mkdir -p "$ROOTFS$DAEMON_HOME"
chown "$DAEMON_UID:$DAEMON_PRIMARY_GID" "$ROOTFS$DAEMON_HOME"
chmod 0755 "$ROOTFS$DAEMON_HOME"

# Autologin uses a normal desktop user while root remains available on tty1
# and through the project's existing key-only SSH policy.
desktop_home_path="/home/psyche"
desktop_home="$ROOTFS$desktop_home_path"
grep -q '^psyche:' "$ROOTFS/etc/group" || printf 'psyche:x:1000:\n' >> "$ROOTFS/etc/group"
grep -q '^psyche:' "$ROOTFS/etc/passwd" || \
    printf 'psyche:x:1000:1000:Desktop user:%s:/bin/sh\n' "$desktop_home_path" >> "$ROOTFS/etc/passwd"
grep -q '^psyche:' "$ROOTFS/etc/shadow" || \
    printf 'psyche:!:19000:0:99999:7:::\n' >> "$ROOTFS/etc/shadow"
for group in wheel seat plugdev video audio input render; do
    if ! awk -F: -v group="$group" -v user=psyche '
        $1 == group { split($4, members, ","); for (i in members) if (members[i] == user) found=1 }
        END { exit !found }
    ' "$ROOTFS/etc/group"; then
        sed -i "/^${group}:/ s/$/,psyche/" "$ROOTFS/etc/group"
    fi
done
mkdir -p "$desktop_home" "$ROOTFS/var/lib/fastrpc" "$ROOTFS/var/lib/chrony" "$ROOTFS/var/log/chrony" "$ROOTFS/run/dbus"
if [ -d "$ROOTFS/etc/psyche-krdp" ]; then
    # Only the KDE profile creates this directory; the other desktops must not
    # fail the ownership stage over a path they never install.
    chown -R 1000:1000 "$ROOTFS/etc/psyche-krdp"
fi
if [ -d "$ROOTFS/etc/skel" ]; then cp -a "$ROOTFS/etc/skel/." "$desktop_home/"; fi
chown -R 1000:1000 "$desktop_home"
# MTP exposes exactly these two directories, so the file browser never reaches
# ~/.ssh, application credentials or the rest of the desktop user's state.
mkdir -p "$desktop_home/MTP" "$desktop_home/Pictures"
chown 1000:1000 "$desktop_home/MTP" "$desktop_home/Pictures"
chmod 0755 "$desktop_home/MTP" "$desktop_home/Pictures"

# Every console getty (tty1, ttyMSM0 and the USB CDC ACM port) authenticates
# against /etc/shadow, and both shipped accounts start locked, so a console
# cannot log in until a credential exists. PSYCHE_ROOT_PASSWORD_HASH is the only
# password that ever reaches the image; without it the field stays locked and
# the consoles remain unusable by design.
if [ -n "${ROOT_PASSWORD_HASH:-}" ]; then
    python3 - "$ROOTFS/etc/shadow" "$ROOT_PASSWORD_HASH" <<'PYROOTPW'
import sys
from pathlib import Path

path, digest = Path(sys.argv[1]), sys.argv[2]
if not digest.startswith("$") or ":" in digest or "\n" in digest:
    raise SystemExit("PSYCHE_ROOT_PASSWORD_HASH is not a crypt(3) hash")
lines = path.read_text().splitlines()
for index, line in enumerate(lines):
    fields = line.split(":")
    if fields[0] == "root":
        fields[1] = digest
        lines[index] = ":".join(fields)
        break
else:
    raise SystemExit("no root entry in /etc/shadow")
path.write_text("\n".join(lines) + "\n")
PYROOTPW
fi
chown 103:103 "$ROOTFS/var/lib/fastrpc"
chown -R 103:103 "$ROOTFS/usr/share/qcom/sm8250/xiaomi/psyche/sensors/persist"
chown 123:123 "$ROOTFS/var/lib/chrony" "$ROOTFS/var/log/chrony"

printf 'xiaomi-psyche\n' > "$ROOTFS/etc/hostname"
# ARM boards carry no DMI chassis record, so desktop software and elogind only
# see the handset form factor through machine-info. Keep it equal to the DTS
# chassis-type.
printf 'CHASSIS=handset\n' > "$ROOTFS/etc/machine-info"
cat > "$ROOTFS/etc/hosts" <<'HOSTS'
127.0.0.1	localhost xiaomi-psyche
::1		localhost xiaomi-psyche
HOSTS

cat > "$ROOTFS/etc/fstab" <<'FSTAB'
/dev/root	/		ext4	rw,noatime	0 1
tmpfs		/tmp		tmpfs	nodev,nosuid	0 0
FSTAB

cat > "$ROOTFS/etc/inittab" <<'INITTAB'
::sysinit:/sbin/openrc sysinit
::sysinit:/sbin/openrc boot
::wait:/sbin/openrc default
tty1::respawn:/sbin/getty 38400 tty1
ttyMSM0::respawn:/sbin/getty -L 115200 ttyMSM0 vt100
# The CDC ACM port only exists after psyche-usb binds the composite gadget, so
# the wrapper waits for it instead of letting init throttle a failing getty.
ttyGS0::respawn:/usr/local/sbin/psyche-serial-console
::ctrlaltdel:/sbin/reboot
::shutdown:/sbin/openrc shutdown
::reboot:/sbin/openrc shutdown
::reboot:/usr/local/sbin/reboot-bootloader --finish
INITTAB

mkdir -p "$ROOTFS/etc/network"
cat > "$ROOTFS/etc/network/interfaces" <<'NET'
auto lo
iface lo inet loopback

auto usb0
iface usb0 inet static
	address 172.16.42.1
	netmask 255.255.255.0
NET

# Keep NetworkManager off the USB RNDIS interface (172.16.42.1)
cat > "$ROOTFS/etc/NetworkManager/conf.d/10-unmanaged-usb0.conf" <<'NMCONF'
[keyfile]
unmanaged-devices=interface-name:usb0
NMCONF

install -D -m 0644 "$overlays/network/20-wifi-mac.conf" \
    "$ROOTFS/etc/NetworkManager/conf.d/20-wifi-mac.conf"

cat > "$ROOTFS/etc/udev/rules.d/90-psyche-usb0.rules" <<'UDEVUSB'
ACTION=="add|change", SUBSYSTEM=="net", KERNEL=="usb0", RUN+="/sbin/ip addr replace 172.16.42.1/24 dev usb0", RUN+="/sbin/ip link set usb0 up"
UDEVUSB

# Composite USB gadget: the RNDIS network above, a CDC ACM console and the
# FunctionFS MTP responder. The initramfs binds an RNDIS-only gadget so a broken
# rootfs keeps its rescue network; psyche-usb replaces that gadget once the
# rootfs is up and restores it when any new function cannot be brought up.
install -D -m 0755 "$shared/usr/local/sbin/psyche-usb-gadget" \
    "$ROOTFS/usr/local/sbin/psyche-usb-gadget"
install -D -m 0755 "$shared/usr/local/sbin/psyche-serial-console" \
    "$ROOTFS/usr/local/sbin/psyche-serial-console"
install -D -m 0644 "$shared/etc/umtprd/umtprd.conf" \
    "$ROOTFS/etc/umtprd/umtprd.conf"
# Only the supervisor is distribution specific; Alpine uses this OpenRC script
# and the Debian adapter installs the equivalent systemd units.
install -D -m 0755 "$services/openrc/etc/init.d/psyche-usb" \
    "$ROOTFS/etc/init.d/psyche-usb"

# Container runtime. The engine itself comes from PSYCHE_APK_CACHE; this only
# installs the daemon configuration and the boot-time prerequisite check, and
# creates the data root the daemon expects to own.
if [[ $CONTAINERS == 1 ]]; then
    # The daemon configuration is distribution independent: the cgroup driver
    # is auto-detected, so the same file serves OpenRC and systemd images.
    install -D -m 0644 "$shared/etc/docker/daemon.json" \
        "$ROOTFS/etc/docker/daemon.json"
    install -D -m 0644 "$overlays/containers/etc/conf.d/docker" \
        "$ROOTFS/etc/conf.d/docker"
    install -D -m 0755 "$overlays/containers/usr/local/sbin/psyche-containers-check" \
        "$ROOTFS/usr/local/sbin/psyche-containers-check"
    install -D -m 0755 "$overlays/containers/etc/local.d/containers.start" \
        "$ROOTFS/etc/local.d/containers.start"
    install -d -m 0710 -o 0 -g 0 "$ROOTFS/var/lib/docker"
fi

cat > "$ROOTFS/etc/udev/rules.d/10-fastrpc.rules" <<'UDEVRPC'
KERNEL=="fastrpc-*", GROUP="fastrpc", MODE="0660"
UDEVRPC

if [[ -f "$ROOTFS/etc/init.d/wpa_supplicant" ]]; then
    sed -i 's/yesno "{wpa_supplicant_dbus}"/yesno "${wpa_supplicant_dbus}"/' "$ROOTFS/etc/init.d/wpa_supplicant"
fi
cat > "$ROOTFS/etc/conf.d/wpa_supplicant" <<'WPACONF'
wpa_supplicant_dbus="yes"
wpa_supplicant_args="-u"
WPACONF

mkdir -p "$ROOTFS/root/.ssh" "$ROOTFS/etc/ssh"
chmod 0700 "$ROOTFS/root" "$ROOTFS/root/.ssh"
install -m 0600 "$AUTHORIZED_KEYS" "$ROOTFS/root/.ssh/authorized_keys"
for t in ed25519 ecdsa rsa; do
    if [[ ! -f "$ROOTFS/etc/ssh/ssh_host_${t}_key" ]]; then
        ssh-keygen -q -t "$t" -N '' -f "$ROOTFS/etc/ssh/ssh_host_${t}_key"
    fi
done
if [ ! -s "$ROOTFS/etc/machine-id" ]; then
    sha256sum "$ROOTFS/etc/ssh/ssh_host_ed25519_key.pub" | cut -c1-32 > "$ROOTFS/etc/machine-id"
fi
cat > "$ROOTFS/etc/ssh/sshd_config" <<'SSHD'
Port 22
PermitRootLogin prohibit-password
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthorizedKeysFile .ssh/authorized_keys
Subsystem sftp /usr/lib/ssh/sftp-server
SSHD

cat > "$ROOTFS/etc/modules" <<'MODS'
qcom-iris
qrtr
qrtr_smd
qcom_pd_mapper
MODS

install -D -m 0755 "$shared/usr/local/sbin/psyche-charge-guard" \
    "$ROOTFS/usr/local/sbin/psyche-charge-guard"
install -D -m 0755 "$ROOT_DIR/tools/nfc_genl.py" "$ROOTFS/usr/local/sbin/psyche-nfc"

install -D -m 0755 "$services/openrc/etc/init.d/psyche-charge-guard" \
    "$ROOTFS/etc/init.d/psyche-charge-guard"

cat > "$ROOTFS/etc/local.d/05-psyche-partlabels.start" <<'PARTLBL'
#!/bin/sh
mkdir -p /dev/disk/by-partlabel
for u in /sys/class/block/*/uevent; do
    [ -r "$u" ] || continue
    part=$(awk -F= '/^PARTNAME=/{print $2}' "$u")
    dev=$(awk -F= '/^DEVNAME=/{print $2}' "$u")
    if [ -n "$part" ] && [ -n "$dev" ] && [ -b "/dev/$dev" ]; then
        ln -sf "../../$dev" "/dev/disk/by-partlabel/$part"
    fi
done
PARTLBL
chmod 0755 "$ROOTFS/etc/local.d/05-psyche-partlabels.start"

cat > "$ROOTFS/etc/local.d/10-psyche-firstboot.start" <<'FIRSTBOOT'
#!/bin/sh
if [ ! -f /etc/.psyche-firstboot-done ]; then
    # The marker used to be written even when the bundle regeneration failed,
    # which left curl and ssh without a CA store and no second attempt.
    if command -v update-ca-certificates >/dev/null 2>&1; then
        update-ca-certificates >/dev/null 2>&1 && touch /etc/.psyche-firstboot-done
    else
        touch /etc/.psyche-firstboot-done
    fi
fi
FIRSTBOOT
chmod 0755 "$ROOTFS/etc/local.d/10-psyche-firstboot.start"

# Persistent deterministic local Bluetooth BD_ADDR for QCA6390 via btmgmt
cat > "$ROOTFS/etc/local.d/20-psyche-bt-mac.start" <<'BTMAC'
#!/bin/sh
PATH=/usr/sbin:/usr/bin:/sbin:/bin
if command -v btmgmt >/dev/null 2>&1; then
    seed=$( { cat /etc/machine-id 2>/dev/null || cat /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null || cat /etc/hostname 2>/dev/null; } | sha256sum | cut -d' ' -f1 )
    b1=$(printf '%s' "$seed" | cut -c1-2)
    b2=$(printf '%s' "$seed" | cut -c3-4)
    b3=$(printf '%s' "$seed" | cut -c5-6)
    b4=$(printf '%s' "$seed" | cut -c7-8)
    b5=$(printf '%s' "$seed" | cut -c9-10)
    mac="02:${b1}:${b2}:${b3}:${b4}:${b5}"
    i=0
    while [ "$i" -lt 20 ]; do
        if btmgmt --index 0 info >/dev/null 2>&1; then
            break
        fi
        i=$((i + 1))
        sleep 0.5
    done
    btmgmt --index 0 power off >/dev/null 2>&1 || true
    btmgmt --index 0 public-addr "$mac" >/dev/null 2>&1 || true
    btmgmt --index 0 power on >/dev/null 2>&1 || true
fi
BTMAC
chmod 0755 "$ROOTFS/etc/local.d/20-psyche-bt-mac.start"

printf 'Xiaomi 12X (psyche / SM8250-AC) - Nura/Alpine Mainline Linux 7.2\n' > "$ROOTFS/etc/motd"

enable_svc() {
    local lvl=$1 svc=$2
    if [[ -e "$ROOTFS/etc/init.d/$svc" ]]; then
        ln -sf "/etc/init.d/$svc" "$ROOTFS/etc/runlevels/$lvl/$svc"
    fi
}
for s in devfs dmesg udev udev-trigger hwdrivers; do enable_svc sysinit "$s"; done
for s in modules sysctl hostname bootmisc syslog; do enable_svc boot "$s"; done
for s in local networking sshd chronyd dbus polkit seatd psyche-keyd psyche-charge-guard psyche-usb bluetooth tqftpserv hexagonrpcd-sdsp psyche-sensor-init wpa_supplicant networkmanager; do enable_svc default "$s"; done
if [[ $CONTAINERS == 1 ]]; then
    if [[ -e "$ROOTFS/etc/init.d/docker" ]]; then
        enable_svc default docker
    else
        printf '[FAIL] PSYCHE_CONTAINERS=1 but the docker service is not installed;' \
            'add docker and containerd to PSYCHE_APK_CACHE\n' >&2
        exit 1
    fi
fi
read -r -a desktop_services <<< "$DESKTOP_SERVICES"
for s in "${desktop_services[@]}"; do
    if [[ ! -e "$ROOTFS/etc/init.d/$s" ]]; then
        printf '[FAIL] Desktop service is missing: %s\n' "$s" >&2
        exit 1
    fi
    enable_svc default "$s"
done
for s in mount-ro killprocs savecache; do enable_svc shutdown "$s"; done

python3 "$ROOT_DIR/tools/install_modem_quarantine.py" "$ROOTFS"
# Running apk as an ordinary user drops the SUID/SGID bits recorded in the
# package payload and skips package ownership, and the ownership pass above
# normalises every owner to root. Replay the package-declared special modes as
# the final staging step so D-Bus activation, Polkit and PAM helpers work.
python3 "$ROOT_DIR/tools/restore_rootfs_special_modes.py" "$ROOTFS"
mkfs.ext4 -q -F -b 4096 -L nura-psyche -d "$ROOTFS" "$OUT_IMG" "$IMG_SIZE"
EOF

# Record what the image was assembled from. The signed indexes decide which
# package versions apk may pick and the minirootfs supplies everything the
# overlays do not, so both are named here for a later build to compare against.
input_arguments=(--input "base=$minirootfs_tgz")
# The first cache wins on duplicate file names, so an index the extra cache only
# holds as an older copy of the same name was not the one apk read.
declare -A recorded_indexes=()
for cache_source in "$cache_base" "${PSYCHE_APK_EXTRA_CACHE:-}"; do
    [[ -n $cache_source && -d $cache_source ]] || continue
    for index_file in "$cache_source"/APKINDEX.*.tar.gz; do
        [[ -f $index_file ]] || continue
        index_name=${index_file##*/}
        [[ -z ${recorded_indexes[$index_name]:-} ]] || continue
        recorded_indexes[$index_name]=1
        input_arguments+=(--input "index=$index_file")
    done
done
python3 "$root/tools/build_inputs.py" --output "$output" --family alpine \
    --distro "${DISTRO:-alpine}" "${input_arguments[@]}" >/dev/null

e2fsck -fn "$image"
python3 "$root/tools/audit_mainline_rootfs.py" "$image" "$bundle" "$hardware"
chmod 0600 "$image"
