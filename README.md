# psyche-linux-mainline

This project aims to run mainline Linux natively on the Xiaomi 12X (`psyche`). It provides the
[board device tree and kernel configuration](kernel/), [board-facing userspace](shared/),
[distribution adapters](nura_pmaports/) and [image assembly tools](tools/) for a Linux system
on the device.
The offline assembler defaults to KDE Plasma and can also build Plasma Mobile,
Xfce or GNOME rootfs variants; see [BUILDING.md](BUILDING.md#desktop-selection).

Alpine Linux is the supported distribution. Debian, Ubuntu and Arch Linux
adapters are being added alongside it: the kernel bundle and the board-facing
userspace are shared, each distribution family supplies its own package manager
and assembler, and the service supervision is shared per init system. See
[BUILDING.md](BUILDING.md#distributions).

## References and acknowledgements

- [Linux](https://www.kernel.org/) and its Qualcomm SM8250 device-tree contributors, including the maintainers of the Xiaomi `pipa` and `elish` ports.
- [Xiaomi's published kernel sources](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/tree/psyche-r-oss) for board and peripheral reference.
- [Qualcomm CAMSS C-PHY patches](https://codeberg.org/sdm845/linux/commits/branch/b4/qcom-cphy) by David Heidelberg and Petr Hodina.
- [Nura pmaports](https://gitlab.nura.eco/nura/pmaports) and [Alpine Linux](https://www.alpinelinux.org/) for shared mobile Linux packaging and userspace.
- [SteamOSforAlioth](https://github.com/ShouChenICU/SteamOSforAlioth) as a reference for another Xiaomi SM8250 device.
- [hexagonrpc](https://github.com/linux-msm/hexagonrpc) and [libssc](https://codeberg.org/DylanVanAssche/libssc), and their contributors, for Qualcomm sensor services.
