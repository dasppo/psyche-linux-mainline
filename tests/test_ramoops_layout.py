# SPDX-License-Identifier: GPL-3.0-only
import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from audit_mainline_dtb import BASELINE, RAMOOPS, Tree, audit_reserved


class RamoopsLayout(unittest.TestCase):
    def setUp(self):
        baseline = json.loads(BASELINE.read_text())
        self.node = "/reserved-memory/ramoops@b0000000"
        self.properties = {
            "/": {name: tuple(int(value, 16) for value in baseline[name])
                  for name in ("qcom,msm-id", "qcom,board-id")},
            "/reserved-memory": {"#address-cells": (2,), "#size-cells": (2,)},
            self.node: {
                "reg": (0, RAMOOPS[0], 0, RAMOOPS[1]),
                "no-map": (),
                "compatible": "ramoops",
                "record-size": (0,),
                "console-size": (0x200000,),
                "pmsg-size": (0x200000,),
                "ftrace-size": (0,),
                "ecc-size": (0,),
            },
        }
        for address, size in baseline["reserved-ranges"]:
            self.properties[f"/reserved-memory/reserved@{int(address, 16):x}"] = {
                "reg": (0, int(address, 16), 0, int(size, 16)), "no-map": (),
            }
        self.tree = Mock(spec_set=Tree)
        self.tree.children.return_value = [
            name.rsplit("/", 1)[1] for name in self.properties
            if name.startswith("/reserved-memory/")
        ]
        self.tree.props.side_effect = lambda node: self.properties[node].keys()
        self.tree.cells.side_effect = lambda node, prop: self.properties[node][prop]
        self.tree.text.side_effect = self.tree.cells.side_effect
        self.tree.enabled.return_value = True

    def test_matching_console_and_pmsg_zones_are_accepted(self):
        audit_reserved(self.tree)
        self.properties[self.node]["mem-type"] = (0,)
        audit_reserved(self.tree)
        self.properties[self.node]["unbuffered"] = ()
        audit_reserved(self.tree)

    def test_zone_changes_that_move_or_reencode_the_console_are_rejected(self):
        incompatible = {
            "record-size": (0x1000,),
            "console-size": (0x100000,),
            "pmsg-size": (0x20000,),
            "ftrace-size": (0x20000,),
            "ecc-size": (16,),
            "mem-type": (1,),
            "unbuffered": (),
        }
        for name, value in incompatible.items():
            with self.subTest(property=name):
                original = self.properties[self.node].copy()
                self.properties[self.node][name] = value
                with self.assertRaises(ValueError):
                    audit_reserved(self.tree)
                self.properties[self.node] = original

    def test_board_source_matches_the_reader_layout(self):
        source = (ROOT / "kernel/dts/sm8250-xiaomi-psyche.dts").read_text()
        body = re.search(r"ramoops@b0000000\s*\{([^}]+)\}", source).group(1)
        for name in ("record-size", "console-size", "pmsg-size", "ftrace-size", "ecc-size"):
            with self.subTest(property=name):
                match = re.search(re.escape(name) + r"\s*=\s*<([^>]+)>", body)
                cells = tuple(int(word, 0) for word in match.group(1).split())
                self.assertEqual(cells, self.properties[self.node][name])


if __name__ == "__main__":
    unittest.main()
