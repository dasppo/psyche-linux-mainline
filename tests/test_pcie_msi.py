# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the board MSI selector with synthetic phandles and interrupt maps."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from audit_mainline_dtb import SOC, Tree, audit_pcie_msi
from stage_mainline_kernel import BOARD, stage_board_dts

GIC = f"{SOC}/interrupt-controller@17a00000"
SMMU = f"{SOC}/iommu@15000000"
WIFI = f"{SOC}/pcie@1c00000"
RC = f"{SOC}/pcie@1c10000"


def fixture(mbi):
    props = {GIC: {"compatible": "arm,gic-v3", "phandle": (37,), "#interrupt-cells": (3,)},
             SMMU: {"phandle": (14,)}, WIFI: {}, RC: {
                 "iommu-map": (0, 14, 0x1d00, 1, 0x100, 14, 0x1d01, 1),
                 "interrupt-map": tuple(v for pin, spi in enumerate((290, 415, 416, 417), 1)
                                        for v in (0, 0, 0, pin, 37, 0, spi, 4))}}
    if mbi:
        props[GIC].update({"msi-controller": (), "mbi-alias": (0, 0x17a10000), "mbi-ranges": (864, 32)})
        props[RC]["msi-map"] = (0x100, 37, 0x100, 1)
    tree = Mock(spec_set=Tree)
    tree.props.side_effect = lambda path: list(props.get(path, {}))
    tree.text.side_effect = tree.cells.side_effect = lambda path, name: props[path][name]
    tree.enabled.return_value = True
    return tree, props


class Routing(unittest.TestCase):
    def test_selector_is_exact(self):
        for mode, other in (("mbi", "dw"), ("dw", "mbi")):
            tree, _ = fixture(mode == "mbi")
            audit_pcie_msi(tree, mode)
            with self.assertRaises(ValueError):
                audit_pcie_msi(tree, other)

    def test_wrong_alias_vector_numbering_and_routing_are_rejected(self):
        for node, name, val in (
                (GIC, "mbi-alias", (0, 0x17a00000)), (GIC, "mbi-alias", (0, 0x17a10040)),
                (GIC, "mbi-ranges", (832, 32)), (GIC, "mbi-ranges", (864, 64)),
                (GIC, "msi-controller", (1,)), (GIC, "#msi-cells", (2,)),
                (WIFI, "msi-parent", (37,)), (WIFI, "msi-map", (0, 37, 0, 4096)),
                (RC, "msi-map", (0, 37, 0, 4096)), (RC, "msi-map", (256, 14, 256, 1)),
                (RC, "msi-parent", (37,)), (RC, "msi-map-mask", (0,)),
                (RC, "iommu-map-mask", (0,)), (RC, "iommu-map", (0, 14, 0x1d00, 1)),
                (RC, "interrupt-map", ()), (GIC, "phandle", (0,))):
            tree, props = fixture(True)
            props[node][name] = val
            with self.subTest(node=node, name=name, value=val), self.assertRaises(ValueError):
                audit_pcie_msi(tree, "mbi")
        for prop in ("msi-controller", "mbi-alias", "mbi-ranges"):
            tree, props = fixture(True)
            del props[GIC][prop]
            with self.subTest(missing=prop), self.assertRaises(ValueError):
                audit_pcie_msi(tree, "mbi")

    def test_switching_does_not_leak_or_rewrite_stable_sources(self):
        name = f"{BOARD}.dts"
        canonical = (ROOT / "kernel/dts" / name).read_text()
        define = "#define PSYCHE_PCIE2_MBI 1"
        with tempfile.TemporaryDirectory() as tmp:
            qcom = Path(tmp)
            target = qcom / name
            for mode in ("dw", "mbi", "dw"):
                stage_board_dts(qcom, mode)
                actual = target.read_text()
                self.assertEqual(actual.count(define), int(mode == "mbi"))
                self.assertEqual(actual.replace("\n" + define + "\n", ""), canonical)
                stamp = target.stat().st_mtime_ns
                stage_board_dts(qcom, mode)
                self.assertEqual(target.stat().st_mtime_ns, stamp)
            with self.assertRaises(ValueError):
                stage_board_dts(qcom, "other")
            self.assertEqual(target.read_text(), canonical)

    def test_reject_linked_staging_destinations(self):
        for hard in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                qcom = Path(tmp)
                file = qcom / "untouched"
                file.write_text("data")
                target = qcom / f"{BOARD}.dts"
                (target.hardlink_to if hard else target.symlink_to)(file)
                with self.assertRaises(ValueError):
                    stage_board_dts(qcom, "mbi")
                self.assertEqual(file.read_text(), "data")

    def test_only_standalone_dtb_allows_mbi(self):
        env = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "PCIE2_MSI")}
        def check(*args):
            return subprocess.run(["make", "--dry-run", "MAKE=echo", *args], cwd=ROOT, env=env,
                                  capture_output=True, text=True)
        for mode in ("dw", "mbi"):
            result = check("kernel-dtb", f"PCIE2_MSI={mode}")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count(f'--pcie2-msi "{mode}"'), 2)
            self.assertNotIn(" Image modules", result.stdout)
        self.assertEqual(check("kernel-bundle").stdout.count('--pcie2-msi "dw"'), 2)
        for args in (("kernel-bundle", "PCIE2_MSI=mbi"), ("kernel-dtb", "kernel-bundle", "PCIE2_MSI=mbi"),
                     ("kernel-dtb", "PCIE2_MSI=unknown")):
            result = check(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("PCIE2_MSI", result.stderr)
