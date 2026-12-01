# Building

## Kernel bundle

Use a Linux host with GNU make, Python 3.11 or newer, an AArch64 GCC
cross-toolchain (including its libc development files), `curl`, `xz`, `patch`,
`bc`, `bison`, `flex`, libelf and OpenSSL development headers, `dtc`, and `kmod`.
Run these commands from the repository root:

```sh
make preflight
make -j"$(nproc)" kernel-bundle
```

The source archive is verified against the checksum in [kernel/](kernel/).
The bundle in `out/psyche-kernel/` contains the kernel, device tree, modules,
rescue reboot helper and manifest. `BUNDLE` overrides that output location.
Use a fresh `SOURCE_CACHE` after modifying the kernel patches or staging code.
The GitHub Actions `Mainline kernel` workflow can build the same bundle.
To build the opt-in MHI startup diagnostics locally, add the diagnostic
fragment:

```sh
make -j"$(nproc)" kernel-bundle \
  EXTRA_FRAGMENT="$PWD/kernel/configs/psyche-diag.fragment"
```

This enables additional `mhi-diag` messages in the kernel log. The default
production build keeps `CONFIG_MHI_BUS_DEBUG` disabled.

## Desktop selection

The image assembler supports four desktop profiles. The default is `kde`:

| Value | Profile |
| --- | --- |
| `kde` | KDE Plasma from the pinned Alpine 3.24 package set |
| `plasma-mobile` | KDE Plasma Mobile phone shell from the same pinned package set |
| `xfce` | Xfce 4.20 |
| `gnome` | GNOME from the pinned Alpine 3.24 package set |

`plasma-mobile` installs `plasma-mobile` and starts the `plasma-mobile.desktop`
Wayland session, which runs `startplasmamobile` instead of the Plasma desktop
shell. It keeps the SDDM autologin session, KWin, PowerDevil, screen-locker and
remote-desktop assets of `kde`, and replaces `plasma-desktop-meta` rather than
adding the desktop shell on top of it.

Validate a profile without building an image:

```sh
make desktop-profile DESKTOP=kde
```

The `Rootfs profile` GitHub Actions workflow exposes the same `kde`,
`plasma-mobile`, `xfce` and `gnome` choice and uploads the selected public
package/service profile. It does not upload a boot or rootfs image: a deployable
image requires user-supplied firmware, credentials and other inputs that must
remain outside this repository.

## Offline image assembly

Assembly requires GNU `cpio`, `fakeroot`, `e2fsprogs`, `openssh-client`,
`dropbearkey`, `readelf`, the `mkbootimg` and `unpack_bootimg` tools, and Python
bindings for libfdt. Supply the following paths as environment variables:

| Variable | Input |
| --- | --- |
| `PSYCHE_ARM64_SYSROOT` | AArch64 glibc sysroot containing BusyBox, Dropbear and its shared library dependencies. |
| `PSYCHE_AUTHORIZED_KEYS` | OpenSSH-format public keys for access to the images. |
| `PSYCHE_DROPBEAR_HOST_KEY` | Ed25519 host key generated with `dropbearkey -t ed25519`. |
| `PSYCHE_DTBO` | Compatible Android DTBO container with an empty overlay fixup table. |
| `PSYCHE_ALPINE_ROOTFS` | Alpine 3.24 AArch64 minirootfs archive. |
| `PSYCHE_APK_EXECUTABLE` | A host-native `apk.static` that can read the Alpine package indexes. |
| `PSYCHE_APK_CACHE` | Signed AArch64 Alpine package indexes and cached packages. It must also contain the exact APKs listed in `nura_pmaports/rootfs/modem/cached-packages.txt`. `PSYCHE_APK_EXTRA_CACHE` may supply other missing packages. |
| `PSYCHE_SSC_APK` | Compatible libssc APK trusted by the target rootfs. |
| `PSYCHE_HARDWARE_ROOT` | Staged firmware, sensor registry and FastRPC userspace payloads, laid out as they will be installed. Run `python3 tools/rootfs_hardware.py list` for the required paths. |
| `DESKTOP` | Desktop profile: `kde` (default), `plasma-mobile`, `xfce`, or `gnome`. `PSYCHE_DESKTOP` is accepted as an alias. |

The sensor userspace patches are in [nura_pmaports/patches/slpi/](nura_pmaports/patches/slpi/).
[pil_squash.py](tools/pil_squash.py) can combine split Qualcomm firmware into a
single ELF image. Supply inputs you are allowed to use on your device.

```sh
make assembly-preflight
install -d -m 0700 "$HOME/psyche-images"
make assemble BUNDLE="$PWD/out/psyche-kernel" ASSEMBLY_OUTPUT="$HOME/psyche-images/psyche" DESKTOP=kde
make assemble BUNDLE="$PWD/out/psyche-kernel" ASSEMBLY_OUTPUT="$HOME/psyche-images/psyche-xfce" DESKTOP=xfce
```

The output directory must not already exist. Assembly checks the bundle and
reads back the boot and ext4 images without accessing a connected device.
The selected desktop, session, display manager and package manifest are stored
inside the rootfs as `/etc/psyche-desktop-profile.json`.

Each assembled directory also contains `compatibility.json`, which binds the
kernel bundle, boot image, rootfs image, desktop profile, userspace source ID,
cmdline and hashes. Verify a saved pair later with:

```sh
make release-verify MANIFEST=/path/to/psyche/compatibility.json \
  BUNDLE=/path/to/verified/psyche-kernel
```

## Hardware keys

The assembled rootfs runs `psyche-keyd`, which owns the built-in power and
volume input devices:

- A short power press toggles KWin Wayland DPMS through `kscreen-doctor` when
  available, then falls back to DRM sysfs, backlight, or framebuffer blanking.
- A power hold of `long_press_ms` runs `power_long_command`; the default is an
  orderly `/sbin/poweroff`. Both values are in `/etc/psyche-keyd.conf`.
- Volume Up/Down adjust the PipeWire default sink when available. Without
  PipeWire they fall back to the speaker and earpiece ALSA controls, capped at
  the same safe digital gains as the UCM profile. On KDE Wayland, each
  successful adjustment displays Plasma's volume OSD using the resulting
  level. ALSA percentages are relative to those capped gains; a muted
  PipeWire sink displays the muted icon. Feedback does not change the audio
  routing, unmute the sink or play a sound, and volume controls remain usable
  when the desktop OSD is unavailable.
- Volume Up three times, then Volume Down three times, then Power toggles
  between the command-line console on `tty1` and the graphical session on
  the virtual terminal assigned by the display manager. The graphical session
  keeps running while the console is visible; returning activates that session
  through `loginctl` without restarting the display manager or desktop apps.
  Each volume press must follow the previous one within one second; Power must
  be pressed within three seconds after the last volume press, otherwise the
  sequence is cleared. Volume presses still use the normal volume adjustment
  path; only the final Power confirmation changes the mode.

Session locking is disabled by default with `session_lock_enabled=0`, because
the desktop profile currently has no password-capable lock UI. When enabled,
the daemon requests `session_lock_command` or `loginctl lock-sessions` before
blanking. A KDE image without that verified path also disables automatic idle
blank, suspend and screen lock; a single touch or the Power key remains the
explicit way to toggle the display.

## Windows Remote Desktop

The KDE profile installs KRDP and starts `krdpserver` in the logged-in Plasma
session through the Remote Desktop portal. It listens on port 3389 and accepts TLS connections from
the Windows Remote Desktop client. Local image assembly uses the host OpenSSL
tool to generate a per-image self-signed TLS certificate. The first desktop
session creates a random username/password under the user's private
configuration directory; no password is baked into the image.

Show the connection details from a terminal in the desktop session:

```sh
psyche-remote-desktop-info
```

From SSH running as root, execute that helper as the desktop user so it reads
the correct home directory:

```sh
runuser -u psyche -- psyche-remote-desktop-info
```

On Windows, run `mstsc.exe`, enter the phone's Wi-Fi or USB-RNDIS IPv4 address,
append `:3389` when using the full-address field, and use the reported username
and password. Accept the self-signed certificate only after comparing its
reported SHA-256 fingerprint. The server listens on all interfaces by design;
use a trusted local network, and do not forward port 3389 from the public
internet.

## Hardware event log

The rootfs starts `psyche-eventd` to collect a small set of hardware events:

- USB device connections/disconnections and the phone's USB cable state.
- Power, Volume Up and Volume Down presses/releases, forwarded by `psyche-keyd`.
- Touch contact start/end, including the maximum simultaneous contact count.

Key auto-repeat, touch movement/coordinates, keyboard typing and the general
kernel/syslog stream are omitted. The touch observer does not take exclusive
ownership of the input device. Collection does not change key actions.

When the phone's `tty1` text console is visible, selected events are printed
there automatically. The existing desktop/console key gesture continues to
select that console. The collector does not switch virtual terminals or change
screen power. To view the same events in a terminal on the phone:

```sh
psyche-events                 # Recent events, followed live; Ctrl-C exits
psyche-events --once -n 20     # Most recent 20 events
```

The log is in `/run/psyche-events/events.log`, with a 256 KiB limit and one
rotated copy. It is cleared on reboot. To collect without printing over the
text console, set `eventd_args="--no-console"` in `/etc/conf.d/psyche-eventd` and
run `rc-service psyche-eventd restart`. `rc-service psyche-eventd stop` stops
collection; `rc-update del psyche-eventd default` disables automatic startup.
