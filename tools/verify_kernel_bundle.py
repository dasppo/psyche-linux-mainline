#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Verify public kernel bundle integrity and the one supported ABI."""
import argparse
import hashlib
import re
import struct
import subprocess
from pathlib import Path

from check_kernel_config import settings

ROOT = Path(__file__).resolve().parents[1]
F2FS = "fs/f2fs/f2fs.ko"
MODULES = (
    F2FS, "sound/soc/qcom/snd-soc-sm8250.ko", "sound/soc/codecs/snd-soc-cs35l41-i2c.ko",
    "drivers/usb/typec/mux/fsa4480.ko", "drivers/soc/qcom/qcom_pd_mapper.ko",
    "drivers/net/wireless/ath/ath11k/ath11k_pci.ko", "drivers/input/misc/aw8697.ko",
    "drivers/power/supply/qcom_pm8150b_charger.ko", "drivers/bus/mhi/host/mhi_pci_generic.ko",
    "drivers/media/platform/qcom/camss/qcom-camss.ko",
    *(f"drivers/media/i2c/{name}.ko" for name in ("imx766", "ov13b10", "ov32b40", "s5k5e9")),
)
TOP = {".config", "Image", "kernel.release", "reboot-bootloader", "sm8250-xiaomi-psyche.dtb", "source.commit"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def vermagic(config, release):
    """Rebuild the ABI string the kernel stamps into every module.

    include/linux/vermagic.h emits release, SMP, the preemption flavour,
    mod_unload, modversions and the arch token (asm/vermagic.h: aarch64).
    Comparing only the release let a module built with a different
    preemption or modversions setting pass as long as the version matched.
    """
    tokens = [release]
    if config.get("CONFIG_SMP") == "y":
        tokens.append("SMP")
    if config.get("CONFIG_PREEMPT_RT") == "y":
        tokens.append("preempt_rt")
    elif config.get("CONFIG_PREEMPT_BUILD") == "y":
        tokens.append("preempt")
    if config.get("CONFIG_MODULE_UNLOAD") == "y":
        tokens.append("mod_unload")
    if config.get("CONFIG_MODVERSIONS") == "y":
        tokens.append("modversions")
    tokens.append("aarch64")
    return " ".join(tokens)


def check_module_abi(name, magic, expected):
    """Reject a module whose full ABI string differs from the bundle config."""
    if magic != expected:
        raise ValueError(f"Module ABI mismatch: {name}: {magic!r} != {expected!r}")


def digest(content):
    return hashlib.sha256(content).hexdigest()


def file_digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def verify_manifest(bundle):
    for path in bundle.rglob("*"):
        require(not path.is_symlink() and (path.is_dir() or path.is_file()), f"Unexpected bundle entry: {path}")
    manifest = bundle / "SHA256SUMS"
    expected = {}
    for line in manifest.read_text().splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  \./([a-zA-Z0-9_.+/=-]+)", line)
        require(match, "Malformed SHA256SUMS entry")
        checksum, name = match.groups()
        require(not ({"", ".", ".."} & set(name.split("/"))) and name not in expected, f"Invalid manifest path: {name}")
        expected[name] = checksum
    files = {str(path.relative_to(bundle)) for path in bundle.rglob("*") if path.is_file()} - {"SHA256SUMS"}
    require(files == expected.keys(), "Bundle does not match manifest file list")
    require({path.name for path in bundle.iterdir()} == TOP | {"SHA256SUMS", "modules"}, "Unexpected top-level bundle layout")
    for name, checksum in expected.items():
        require(file_digest(bundle / name) == checksum, f"Checksum mismatch: {name}")
    return file_digest(manifest)


def audit(bundle, extra_config=None):
    build_id = verify_manifest(bundle)
    release = (bundle / "kernel.release").read_text().strip()
    require(release == "7.2.0-psyche", f"Unexpected kernel release: {release}")
    require(re.fullmatch(r"[0-9a-f]{40}\n", (bundle / "source.commit").read_text()), "Invalid source commit")
    config = settings(bundle / ".config")
    expected = settings(ROOT / "kernel/configs/psyche.fragment")
    if extra_config:
        expected.update(settings(extra_config))
    for key, value in expected.items():
        require(config.get(key, "n") == value, f"Bundle .config mismatch: {key}")
    with (bundle / "Image").open("rb") as image:
        image.seek(0x38)
        require(image.read(4) == b"ARM\x64", "Expected an uncompressed ARM64 Image")
    with (bundle / "reboot-bootloader").open("rb") as elf:
        header = elf.read(20)
        require(header.startswith(b"\x7fELF\x02\x01") and len(header) == 20
                and struct.unpack_from("<H", header, 18)[0] == 183, "Expected an ARM64 rescue helper")
    base = bundle / "modules/lib/modules"
    require({path.name for path in base.iterdir()} == {release}, "Expected one installed module release")
    modules = base / release
    require((modules / "modules.dep").stat().st_size > 0, "Missing module dependency index")
    expected_abi = vermagic(config, release)
    for name in MODULES:
        path = modules / "kernel" / name
        magic = subprocess.check_output(["modinfo", "-F", "vermagic", path], text=True).strip()
        check_module_abi(name, magic, expected_abi)
    deps = subprocess.check_output(["modinfo", "-F", "depends", modules / "kernel" / F2FS], text=True).strip()
    require(not deps, f"Initramfs F2FS must not require extra modules: {deps}")
    print(f"[PASS] Kernel bundle {release}: compiled Board ABI, {len(MODULES)} module checks, ID {build_id}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--extra-config", type=Path)
    args = parser.parse_args()
    try:
        audit(args.bundle, args.extra_config)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"[FAIL] {exc}\n")


if __name__ == "__main__":
    main()
