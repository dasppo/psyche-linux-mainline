#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Check board configuration, safe audio/charging defaults, and offline tooling."""

import argparse
import re
import sys
from pathlib import Path

DANGEROUS_WRITE_PATTERNS = (
    # fastboot takes global options (-s, -S, --slot) before its subcommand, and a
    # quoted destination is still a destination.
    r"\bfastboot\b[^\n;&|]*(?<![-\w])(flash|erase|format)(?![\w-])\s",
    r"\bdd\b[^\n]*\bof=\s*['\"]?/dev/",
    r"\bmkfs(?:\.[\w.-]+)?\b[^\n]*[\s'\"]/dev/",
)

REQUIRED_CONFIGS = [
    "CONFIG_ARM64_4K_PAGES=y",
    "CONFIG_ARCH_QCOM=y",
    "CONFIG_QCOM_RPMH=y",
    "CONFIG_POWER_RESET_QCOM_PON=y",
    "CONFIG_PSTORE=y",
    "CONFIG_PSTORE_RAM=y",
    "CONFIG_PSTORE_CONSOLE=y",
    "CONFIG_DRM_PANEL_XIAOMI_PSYCHE_CSOT_L3A=y",
    "CONFIG_USB_DWC3_QCOM=y",
    "CONFIG_USB_CONFIGFS_RNDIS=y",
    "CONFIG_USB_CONFIGFS_ACM=y",
    "CONFIG_USB_CONFIGFS_F_FS=y",
    "CONFIG_BLK_DEV_INITRD=y",
    "CONFIG_EXT4_FS=y",
    "CONFIG_BLK_DEV_LOOP=y",
    "CONFIG_F2FS_FS=m",
    # Container runtime. Only the settings a container engine cannot start
    # without are required here; the rest of the block is still verified against
    # the resolved .config, which is where an upstream rename surfaces.
    "CONFIG_NAMESPACES=y",
    "CONFIG_NET_NS=y",
    "CONFIG_PID_NS=y",
    "CONFIG_USER_NS=y",
    "CONFIG_CGROUPS=y",
    "CONFIG_MEMCG=y",
    "CONFIG_CGROUP_PIDS=y",
    "CONFIG_OVERLAY_FS=y",
    "CONFIG_VETH=y",
    "CONFIG_BRIDGE=y",
    "CONFIG_NF_TABLES=y",
    "CONFIG_NETFILTER_XTABLES_LEGACY=y",
    "CONFIG_IP_NF_IPTABLES_LEGACY=y",
    "CONFIG_SECCOMP_FILTER=y",
    "CONFIG_KEYS=y",
    'CONFIG_LOCALVERSION="-psyche"',
]


def logical_lines(text: str):
    """Yield (first line number, command) with shell continuations joined.

    A trailing backslash removes the newline before the shell tokenises, so the
    physical split can hide a device write from a per-line search. Comment
    lines are still comments after a continuation, exactly as in the shell, and
    are dropped here.
    """
    start = None
    parts = []
    comment = False
    for lineno, line in enumerate(text.splitlines(), 1):
        if start is None:
            start = lineno
            comment = line.lstrip().startswith("#")
        stripped = line.rstrip()
        continued = stripped.endswith("\\")
        parts.append(stripped[:-1] if continued else stripped)
        if not continued:
            if not comment:
                yield start, " ".join(parts)
            start = None
            parts = []
    if start is not None and not comment:
        yield start, " ".join(parts)


def check_forbidden_writes(repo_root: Path) -> list[str]:
    errors = []
    compiled = [re.compile(pat, re.IGNORECASE) for pat in DANGEROUS_WRITE_PATTERNS]

    scan_dirs = [repo_root / "tools", repo_root / "shared", repo_root / "services",
                 repo_root / "nura_pmaports", repo_root / "Makefile", repo_root / "kernel/initramfs"]
    files_to_scan = []
    for item in scan_dirs:
        if item.is_file():
            files_to_scan.append(item)
        elif item.is_dir():
            for f in item.rglob("*"):
                if f.is_file() and f.suffix in {".sh", ".py", ""} and f.name != "assert_safety_guard.py":
                    files_to_scan.append(f)

    for f in files_to_scan:
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in logical_lines(text):
            if f.relative_to(repo_root).as_posix() == "kernel/initramfs/init":
                # The runtime splash writes the framebuffer. Remove only this
                # exact destination, so other writes on the same line are checked.
                line = re.sub(r"(^|[ \t])of=/dev/fb0(?=[ \t;&|]|$)", r"\1of=runtime-framebuffer", line)
            for pat in compiled:
                if pat.search(line):
                    errors.append(f"[OFFLINE] {f.relative_to(repo_root)}:{lineno}: direct device write in an offline tool")
    return errors


def check_kernel_config(repo_root: Path) -> list[str]:
    errors = []
    cfg_path = repo_root / "kernel/configs/psyche.fragment"
    if not cfg_path.exists():
        return ["[CONFIG] Missing kernel/configs/psyche.fragment"]

    lines = {line.strip() for line in cfg_path.read_text(encoding="utf-8").splitlines() if line.strip() and not line.strip().startswith("#")}
    for req in REQUIRED_CONFIGS:
        if req not in lines:
            errors.append(f"[CONFIG] Missing required setting: {req}")
    return errors


def check_dts_safety(repo_root: Path) -> list[str]:
    warnings = []
    dts_path = repo_root / "kernel/dts/sm8250-xiaomi-psyche.dts"
    if not dts_path.exists():
        return ["[DTS] Missing kernel/dts/sm8250-xiaomi-psyche.dts"]

    text = dts_path.read_text(encoding="utf-8")
    if "reserved-memory" not in text:
        warnings.append("[DTS] Missing reserved-memory node")
    if "no-map;" not in text:
        warnings.append("[DTS] Missing no-map property")
    if not re.search(r"gpio-reserved-ranges\s*=", text):
        warnings.append("[DTS] Missing gpio-reserved-ranges property")
    return warnings


def check_ucm_audio_safety(repo_root: Path) -> list[str]:
    errors = []
    ucm_path = repo_root / "nura_pmaports/audio/ucm2/Xiaomi/psyche/HiFi.conf"
    if not ucm_path.exists():
        return ["[AUDIO] Missing nura_pmaports/audio/ucm2/Xiaomi/psyche/HiFi.conf"]
    text = ucm_path.read_text(encoding="utf-8")
    for side, digital, analog in (("SPK", 673, 10), ("RCV", 577, 4)):
        for name, value in (("PCM Source", "ASP"), ("DSP1 Preload Switch", 0),
                            ("Digital PCM Volume", digital), ("Analog PCM Volume", analog)):
            pattern = rf"(?m)^\s*cset \"name='{side} {name}' (.+)\"\s*$"
            actual = re.findall(pattern, text)
            expected = [str(value), "0"] if name == "Digital PCM Volume" else [str(value)]
            if actual != expected:
                errors.append(f"[AUDIO] HiFi.conf {side} {name}: {actual} != {expected}")
    return errors


def check_battery_safety(repo_root: Path) -> list[str]:
    errors = []
    text = (repo_root / "kernel/dts/sm8250-xiaomi-psyche.dts").read_text()
    for prop in ("voltage-max-design-microvolt", "constant-charge-voltage-max-microvolt"):
        if re.findall(rf"\b{prop}\s*=\s*<(\d+)>", text) != ["4480000"]:
            errors.append(f"[BATTERY] {prop} does not match the board configuration")
    chg_drv = repo_root / "kernel/drivers/charger-qcom-pm8150b.c"
    if chg_drv.exists():
        drv_text = chg_drv.read_text(encoding="utf-8")
        m = re.search(r"#define\s+SMB5_FLOAT_VOLTAGE_MAX_UV\s+(\d+)", drv_text)
        if not m or int(m.group(1)) > 4480000:
            errors.append("[BATTERY] Charger driver voltage cap does not match the board configuration")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate board configuration and offline tools")
    parser.add_argument("--repo-root", default=Path(__file__).resolve().parents[1], help="project root")
    args = parser.parse_args()
    root = Path(args.repo_root).resolve()

    all_errors = []
    checks = [
        ("Offline tools", check_forbidden_writes),
        ("Kernel configuration", check_kernel_config),
        ("Device tree configuration", check_dts_safety),
        ("Audio configuration", check_ucm_audio_safety),
        ("Charging configuration", check_battery_safety),
    ]

    for title, fn in checks:
        errs = fn(root)
        if errs:
            print(f"[FAIL] {title}:")
            for e in errs:
                print(f"   - {e}")
            all_errors.extend(errs)
        else:
            print(f"[PASS] {title}")

    if all_errors:
        print(f"[FAIL] {len(all_errors)} preflight check errors")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
