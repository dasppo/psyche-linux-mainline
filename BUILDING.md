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

The sensor userspace patches are in [nura_pmaports/patches/slpi/](nura_pmaports/patches/slpi/).
[pil_squash.py](tools/pil_squash.py) can combine split Qualcomm firmware into a
single ELF image. Supply inputs you are allowed to use on your device.

```sh
make assembly-preflight
install -d -m 0700 "$HOME/psyche-images"
make assemble BUNDLE="$PWD/out/psyche-kernel" ASSEMBLY_OUTPUT="$HOME/psyche-images/psyche"
```

The output directory must not already exist. Assembly checks the bundle and
reads back the boot and ext4 images without accessing a connected device.

## Hardware keys

The assembled rootfs runs `psyche-keyd`, which owns the built-in power and
volume input devices:

- A short power press toggles DRM DPMS or framebuffer blanking.
- A power hold of `long_press_ms` runs `power_long_command`; the default is an
  orderly `/sbin/poweroff`. Both values are in `/etc/psyche-keyd.conf`.
- Volume Up/Down adjust the PipeWire default sink when available. Without
  PipeWire they fall back to the speaker and earpiece ALSA controls, capped at
  the same safe digital gains as the UCM profile.

The daemon requests a compositor-specific `session_lock_command`, or
`loginctl lock-sessions` when logind is available, before blanking. Without a
session locker, the action is display blanking rather than authenticated screen
locking.
