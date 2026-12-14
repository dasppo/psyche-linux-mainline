#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Check the compiled Xiaomi 12X device tree against board constraints."""
import argparse
import json
import subprocess
from functools import lru_cache
from pathlib import Path


BASELINE = Path(__file__).resolve().parents[1] / "kernel/dts/psyche-board-layout.json"
SOC = "/soc@0"
RAILS = f"{SOC}/rsc@18200000/regulators-0"
TLMM = f"{SOC}/pinctrl@f100000"
RAMOOPS = (0xB0000000, 0x400000)
GPIO_CELLS = 3
SHARED_RESET = "cirrus,cs35l41"


class Tree:
    def __init__(self, path):
        self.path = path

    @lru_cache(maxsize=None)
    def get(self, kind, node, prop=None):
        option = [kind] if kind.startswith("-") else ["-t", kind]
        command = ["fdtget", *option, self.path, node]
        if prop is not None:
            command.append(prop)
        return subprocess.check_output(command, text=True, stderr=subprocess.PIPE).strip()

    def props(self, node):
        return self.get("-p", node).splitlines()

    def children(self, node):
        return self.get("-l", node).splitlines()

    def cells(self, node, prop):
        return tuple(int(word, 16) for word in self.get("x", node, prop).split())

    def text(self, node, prop):
        return self.get("s", node, prop)

    def enabled(self, node):
        return all("status" not in self.props(path) or self.text(path, "status") in {"ok", "okay"}
                   for path in (node, *(str(p) for p in Path(node).parents)))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def equal(tree, node, prop, expected):
    read = tree.text if isinstance(expected, str) else tree.cells
    actual = read(node, prop)
    require(actual == expected, f"{node}/{prop}: got {actual!r}, expected {expected!r}")


def enabled(tree, *nodes):
    for node in nodes:
        require(tree.enabled(node), f"Disabled node or ancestor: {node}")


def supply(tree, node, prop, rail, vmin, vmax):
    target = f"{RAILS}/{rail}"
    equal(tree, node, f"{prop}-supply", tree.cells(target, "phandle"))
    equal(tree, target, "regulator-min-microvolt", (vmin,))
    equal(tree, target, "regulator-max-microvolt", (vmax,))


def audit_reserved(tree):
    baseline = json.loads(BASELINE.read_text())
    for prop in ("qcom,msm-id", "qcom,board-id"):
        equal(tree, "/", prop, tuple(int(v, 16) for v in baseline[prop]))
    board_ranges = {tuple(int(v, 16) for v in pair) for pair in baseline["reserved-ranges"]}
    require(len(board_ranges) == 22, "Expected 22 board reservation ranges")
    root = "/reserved-memory"
    equal(tree, root, "#address-cells", (2,))
    equal(tree, root, "#size-cells", (2,))
    actual = {}
    for name in tree.children(root):
        path = f"{root}/{name}"
        props = tree.props(path)
        if "reg" not in props or not tree.enabled(path):
            continue
        require("no-map" in props and "reusable" not in props, f"Unsafe reservation: {path}")
        cells = tree.cells(path, "reg")
        require(cells and len(cells) % 4 == 0, f"Malformed reg: {path}")
        for hi, lo, sz_hi, sz_lo in zip(*[iter(cells)] * 4):
            pair = (hi << 32 | lo, sz_hi << 32 | sz_lo)
            require(pair[1] > 0 and pair not in actual, f"Zero or duplicate range: {path}")
            actual[pair] = path
    expected = board_ranges | {RAMOOPS}
    require(expected == actual.keys(), f"Reservation delta: missing={expected - actual.keys()}, extra={actual.keys() - expected}")
    intervals = sorted(actual)
    for (address, size), (following, _) in zip(intervals, intervals[1:]):
        require(address + size <= following, f"Overlapping reservation at {address:#x}")
    require(actual[RAMOOPS] == f"{root}/ramoops@b0000000", "Incorrect ramoops location")
    equal(tree, actual[RAMOOPS], "compatible", "ramoops")
    for prop, size in (("record-size", 0), ("console-size", 0x200000),
                       ("pmsg-size", 0x200000), ("ftrace-size", 0), ("ecc-size", 0)):
        equal(tree, actual[RAMOOPS], prop, (size,))
    if "mem-type" in tree.props(actual[RAMOOPS]):
        equal(tree, actual[RAMOOPS], "mem-type", (0,))
    else:
        require("unbuffered" not in tree.props(actual[RAMOOPS]),
                "ramoops must use the stock write-combined mapping")


def gpio_claims(tree):
    """Map every pin-controller line to the enabled nodes that request it."""
    (tlmm, *_) = tree.cells(TLMM, "phandle")
    claims = {}

    def visit(node):
        for name in tree.children(node):
            path = f"{node}/{name}" if node != "/" else f"/{name}"
            if tree.enabled(path):
                for prop in tree.props(path):
                    if prop != "gpio" and not prop.endswith("-gpios"):
                        continue
                    cells = tree.cells(path, prop)
                    require(len(cells) % GPIO_CELLS == 0,
                            f"{path}/{prop}: GPIO specifier is not {GPIO_CELLS} cells")
                    for start in range(0, len(cells), GPIO_CELLS):
                        controller, line, _flags = cells[start:start + GPIO_CELLS]
                        if controller == tlmm:
                            claims.setdefault(line, []).append((path, prop))
            visit(path)

    visit("/")
    return claims


def audit_gpio_claims(tree):
    for line, users in sorted(gpio_claims(tree).items()):
        shared = all(prop == "reset-gpios" and tree.text(path, "compatible") == SHARED_RESET
                     for path, prop in users)
        require(len(users) == 1 or shared,
                f"TLMM gpio{line} is claimed twice: "
                + ", ".join(f"{path}/{prop}" for path, prop in users))


def audit_display_handoff(tree):
    mdss = f"{SOC}/display-subsystem@ae00000"
    tlmm = f"{SOC}/pinctrl@f100000"
    reset = f"{tlmm}/panel-reset-init-state"
    panel = f"{mdss}/dsi@ae94000/panel@0"
    equal(tree, mdss, "pinctrl-names", "init default")
    equal(tree, mdss, "pinctrl-0", tree.cells(reset, "phandle"))
    equal(tree, mdss, "pinctrl-1", ())
    equal(tree, reset, "pins", "gpio12")
    equal(tree, reset, "function", "gpio")
    equal(tree, reset, "drive-strength", (8,))
    require({"output-low", "bias-disable"} <= set(tree.props(reset)),
            "Panel reset must be asserted before MDSS probe")
    require(not {"output-high", "input-enable", "output-disable"} & set(tree.props(reset)),
            "Panel reset init state must keep driving low")
    equal(tree, panel, "reset-gpios", (*tree.cells(tlmm, "phandle"), 12, 1))


def audit_platform(tree):
    audit_display_handoff(tree)
    uart = tree.text("/aliases", "serial0")
    require(uart.endswith("/serial@a90000"), "serial0 must use UART12")
    equal(tree, "/chosen", "stdout-path", "serial0:115200n8")
    require("framebuffer@9c000000" not in tree.children("/chosen"), "SimpleFB competes with the DRM panel")
    usb = f"{SOC}/usb@a6f8800"
    dwc3 = f"{usb}/usb@a600000"
    usbphy = f"{SOC}/phy@88e3000"
    ufshc = f"{SOC}/ufshc@1d84000"
    ufsphy = f"{SOC}/phy@1d87000"
    dsi = f"{SOC}/display-subsystem@ae00000/dsi@ae94000"
    pm8150b = f"{SOC}/spmi@c440000/pmic@2"
    fuel = f"{SOC}/geniqup@8c0000/i2c@884000/fuel-gauge@55"
    enabled(tree, uart, dwc3, usbphy, ufshc, ufsphy, f"{dsi}/panel@0", fuel,
            f"{SOC}/display-subsystem@ae00000/phy@ae94400", f"{pm8150b}/typec@1500",
            f"{pm8150b}/usb-vbus-regulator@1100", f"{pm8150b}/charger@1000")
    equal(tree, f"{dsi}/panel@0", "compatible", "xiaomi,psyche-csot-l3a-dsc")
    equal(tree, fuel, "compatible", "ti,bq27z561")
    equal(tree, dwc3, "dr_mode", "otg")
    equal(tree, dwc3, "maximum-speed", "high-speed")
    equal(tree, dwc3, "phy-names", "usb2-phy")
    equal(tree, dwc3, "phys", tree.cells(usbphy, "phandle"))
    require("qcom,select-utmi-as-pipe-clk" in tree.props(usb), "USB must select UTMI")
    for spec in ((usbphy, "vdda-pll", "ldo5", 880000, 880000), (usbphy, "vdda18", "ldo12", 1800000, 1800000),
                 (usbphy, "vdda33", "ldo2", 3072000, 3072000), (ufshc, "vcc", "ldo17", 2496000, 3008000),
                 (ufshc, "vccq", "ldo6", 1200000, 1200000), (ufshc, "vccq2", "smps4", 1800000, 1920000),
                 (ufsphy, "vdda-phy", "ldo5", 880000, 880000), (ufsphy, "vdda-pll", "ldo9", 1200000, 1200000)):
        supply(tree, *spec)
    for prop in ("voltage-max-design-microvolt", "constant-charge-voltage-max-microvolt"):
        equal(tree, "/battery", prop, (4480000,))


def audit_audio_and_peripherals(tree):
    adsp = f"{SOC}/remoteproc@17300000"
    slpi = f"{SOC}/remoteproc@5c00000"
    i2c3 = f"{SOC}/geniqup@9c0000/i2c@98c000"
    enabled(tree, adsp, slpi, "/audio-codec", "/sound", f"{i2c3}/speaker-amp@40", f"{i2c3}/speaker-amp@42",
            f"{SOC}/geniqup@8c0000/i2c@884000/typec-mux@42", f"{SOC}/rxmacro@3200000",
            f"{SOC}/soundwire@3210000", f"{SOC}/txmacro@3220000", f"{SOC}/soundwire@3230000",
            f"{SOC}/codec@3370000", f"{SOC}/pinctrl@33c0000", "/qca6390-pmu", f"{SOC}/pcie@1c00000",
            f"{SOC}/phy@1c06000", f"{SOC}/geniqup@9c0000/serial@998000/bluetooth",
            f"{SOC}/geniqup@9c0000/i2c@984000/nfc@28", f"{SOC}/geniqup@ac0000/i2c@a8c000/vibrator@5a",
            f"{SOC}/geniqup@9c0000/spi@988000/irled@0", f"{SOC}/spmi@c440000/pmic@5/led-controller@d300")
    for proc, name in ((adsp, "adsp"), (slpi, "slpi")):
        equal(tree, proc, "firmware-name", f"qcom/sm8250/xiaomi/psyche/{name}.mbn")
    for direction in ("rx", "tx"):
        enabled(tree, f"/sound/tert-tdm-{direction}-dai-link")
    # Both amplifiers sit behind one shared reset line; the CS35L41 driver treats a
    # busy reset GPIO as a shared one instead of failing the second probe.
    for amp in ("speaker-amp@40", "speaker-amp@42"):
        equal(tree, f"{i2c3}/{amp}", "reset-gpios", (*tree.cells(TLMM, "phandle"), 114, 0))


def audit_camera_pcie2(tree):
    camss = f"{SOC}/camss@ac6a000"
    cci0 = f"{SOC}/cci@ac4f000"
    cci1 = f"{SOC}/cci@ac50000"
    pmic = f"{SOC}/geniqup@8c0000/i2c@888000/pmic@8"
    rc, phy = f"{SOC}/pcie@1c10000", f"{SOC}/phy@1c16000"
    enabled(tree, camss, pmic, rc, phy)
    equal(tree, camss, "compatible", "qcom,sm8250-camss")
    require("qcom,pm8008" in tree.text(pmic, "compatible").split(), "Missing camera PMIC")
    for bus, device, compat, port in ((f"{cci0}/i2c-bus@0", "camera@10", "sony,imx766", 1),
                                      (f"{cci0}/i2c-bus@1", "camera@2d", "samsung,s5k5e9", 2),
                                      (f"{cci1}/i2c-bus@1", "camera@36", "ovti,ov13b10", 0),
                                      (f"{cci1}/i2c-bus@1", "camera@10", "ovti,ov32b40", 5)):
        sensor = f"{bus}/{device}"
        remote = f"{camss}/ports/port@{port}/endpoint"
        endpoint = f"{sensor}/port/endpoint"
        enabled(tree, endpoint, remote)
        equal(tree, sensor, "compatible", compat)
        equal(tree, sensor, "assigned-clock-rates", (19200000,))
        equal(tree, endpoint, "remote-endpoint", tree.cells(remote, "phandle"))
        equal(tree, remote, "remote-endpoint", tree.cells(endpoint, "phandle"))
        if port == 1:
            equal(tree, endpoint, "bus-type", (1,))
            equal(tree, remote, "bus-type", (1,))
    equal(tree, f"{cci0}/i2c-bus@1/actuator@c", "status", "disabled")
    equal(tree, rc, "linux,pci-domain", (2,))
    equal(tree, rc, "num-lanes", (2,))
    equal(tree, rc, "perst-gpios", (*tree.cells(TLMM, "phandle"), 85, 1))
    equal(tree, rc, "wake-gpios", (*tree.cells(TLMM, "phandle"), 87, 0))
    require(not {"vddpe-3v3-supply", "vdda-supply"}.intersection(tree.props(rc)), "Unexpected PCIe2 endpoint supply")
    for node in (camss, phy):
        supply(tree, node, "vdda-phy", "ldo5", 880000, 880000)
        supply(tree, node, "vdda-pll", "ldo9", 1200000, 1200000)


def audit_pcie_msi(tree, mode):
    """Check endpoint-only routing without changing the Wi-Fi MSI domain."""
    gic = f"{SOC}/interrupt-controller@17a00000"
    smmu = f"{SOC}/iommu@15000000"
    rc = f"{SOC}/pcie@1c10000"
    enabled(tree, gic, smmu, rc)
    equal(tree, gic, "compatible", "arm,gic-v3")
    equal(tree, gic, "#interrupt-cells", (3,))
    require("#msi-cells" not in tree.props(gic), "Unexpected MSI specifier width")
    parent, = tree.cells(gic, "phandle")
    iommu, = tree.cells(smmu, "phandle")
    require(0 < parent < 0xffffffff and 0 < iommu < 0xffffffff and parent != iommu,
            "Invalid GIC or SMMU phandle")
    equal(tree, rc, "iommu-map", (0, iommu, 0x1d00, 1, 0x100, iommu, 0x1d01, 1))
    require("iommu-map-mask" not in tree.props(rc), "Unexpected PCIe2 RID mask")
    equal(tree, rc, "interrupt-map", tuple(cell for pin, spi in enumerate((290, 415, 416, 417), 1)
                                           for cell in (0, 0, 0, pin, parent, 0, spi, 4)))
    for path in ("/", SOC, f"{SOC}/pcie@1c00000", f"{SOC}/pcie@1c08000", rc):
        routing = {"msi-map", "msi-map-mask", "msi-parent"}.intersection(tree.props(path))
        expected = {"msi-map"} if mode == "mbi" and path == rc else set()
        require(routing == expected, f"Unexpected MSI routing on {path}")
    mbi = {"mbi-ranges", "mbi-alias", "msi-controller"}
    if mode == "dw":
        require(mbi.isdisjoint(tree.props(gic)), "Unexpected GIC MBI properties")
        return
    require(mode == "mbi" and mbi.issubset(tree.props(gic)), "Incomplete GIC MBI configuration")
    equal(tree, gic, "msi-controller", ())
    equal(tree, gic, "mbi-alias", (0, 0x17a10000))
    equal(tree, gic, "mbi-ranges", (864, 32))
    equal(tree, rc, "msi-map", (0x100, parent, 0x100, 1))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dtb", type=Path)
    parser.add_argument("--pcie2-msi", choices=("dw", "mbi"), default="dw")
    args = parser.parse_args()
    tree = Tree(args.dtb)
    try:
        for audit in (audit_reserved, audit_gpio_claims, audit_platform,
                      audit_audio_and_peripherals, audit_camera_pcie2):
            audit(tree)
        audit_pcie_msi(tree, args.pcie2_msi)
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"[FAIL] {error.cmd}: {error.stderr.strip()}\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"[FAIL] {error}\n")
    print("[PASS] Xiaomi 12X DTB matches the board configuration")


if __name__ == "__main__":
    main()
