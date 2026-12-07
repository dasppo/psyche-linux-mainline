# SPDX-License-Identifier: GPL-3.0-only
"""Reject two enabled devicetree nodes driving one pin-controller line."""

import sys
from pathlib import Path
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from audit_mainline_dtb import SHARED_RESET, TLMM, Tree, audit_gpio_claims, gpio_claims


class GpioClaims(unittest.TestCase):
    AMP = "/soc@0/i2c@98c000/speaker-amp@40"
    AMP2 = "/soc@0/i2c@98c000/speaker-amp@42"

    def fixture(self, devices, disabled=()):
        """Build a Tree double from {node: {property: value}} entries."""
        props = {"/": {}, TLMM: {"phandle": (0x3e,)}}
        props.update(devices)
        for path in list(props):
            node = path
            while node != "/":
                node = node.rpartition("/")[0] or "/"
                props.setdefault(node, {})
        children = {}
        for path in props:
            if path != "/":
                parent, _, name = path.rpartition("/")
                children.setdefault(parent or "/", []).append(name)
        tree = Mock(spec_set=Tree)
        tree.props.side_effect = lambda node: list(props.get(node, {}))
        tree.children.side_effect = lambda node: children.get(node, [])
        tree.cells.side_effect = lambda node, prop: props[node][prop]
        tree.text.side_effect = lambda node, prop: props[node][prop]
        tree.enabled.side_effect = lambda node: node not in disabled
        return tree

    def test_two_nodes_on_one_line_are_rejected(self):
        tree = self.fixture({
            self.AMP: {"reset-gpios": (0x3e, 114, 0)},
            "/regulator-cam-ultra-vana": {"gpio": (0x3e, 114, 0)},
        })
        with self.assertRaises(ValueError) as caught:
            audit_gpio_claims(tree)
        self.assertIn("TLMM gpio114 is claimed twice", str(caught.exception))

    def test_the_shared_amplifier_reset_is_accepted(self):
        amp = {"reset-gpios": (0x3e, 114, 0), "compatible": SHARED_RESET}
        tree = self.fixture({self.AMP: dict(amp), self.AMP2: dict(amp)})
        audit_gpio_claims(tree)
        self.assertEqual(gpio_claims(tree), {114: [(self.AMP, "reset-gpios"),
                                                   (self.AMP2, "reset-gpios")]})

    def test_a_disabled_claimant_frees_the_line(self):
        tree = self.fixture({
            "/soc@0/pcie@1c08000": {"perst-gpios": (0x3e, 0x52, 1)},
            "/regulator-cam-ultra-vana": {"gpio": (0x3e, 0x52, 0)},
        }, disabled={"/soc@0/pcie@1c08000"})
        audit_gpio_claims(tree)
        self.assertEqual(gpio_claims(tree), {0x52: [("/regulator-cam-ultra-vana", "gpio")]})

    def test_lines_on_another_controller_are_ignored(self):
        tree = self.fixture({
            "/soc@0/i2c@a8c000/vibrator@5a": {"reset-gpios": (0x43, 130, 1)},
            "/soc@0/pcie@1c00000": {"perst-gpios": (0x3e, 130, 1)},
        })
        self.assertEqual(gpio_claims(tree), {130: [("/soc@0/pcie@1c00000", "perst-gpios")]})

    def test_a_truncated_specifier_is_rejected(self):
        tree = self.fixture({self.AMP: {"reset-gpios": (0x3e, 114)}})
        with self.assertRaises(ValueError) as caught:
            gpio_claims(tree)
        self.assertIn("is not 3 cells", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
