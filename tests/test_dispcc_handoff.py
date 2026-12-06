# SPDX-License-Identifier: GPL-3.0-only
"""Check the reset ownership and failure paths at clock provider handoff."""

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DTS = (ROOT / "kernel/dts/sm8250-xiaomi-psyche.dts").read_text()
PATCH = (ROOT / "kernel/patches/0019-clk-qcom-dispcc-release-init-pins.patch").read_text()


def postimage(patch):
    """Collect added and retained source lines from unified diff hunks."""
    lines = []
    in_hunk = False
    for line in patch.splitlines():
        if line.startswith("@@ "):
            in_hunk = True
        elif in_hunk and line.startswith((" ", "+")):
            lines.append(line[1:])
    return "\n".join(lines)


def block(source, marker):
    start = source.index("{", source.index(marker))
    depth = 1
    for end in range(start + 1, len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return source[start + 1:end]
    raise AssertionError(f"Unclosed block: {marker}")


class DispccHandoff(unittest.TestCase):
    def test_clock_and_mdss_use_temporary_reset_ownership(self):
        for node in ("&dispcc {", "&mdss {"):
            body = block(DTS, node)
            self.assertRegex(body, r'pinctrl-names\s*=\s*"init",\s*"default";')
            self.assertRegex(body, r"pinctrl-0\s*=\s*<&panel_reset_init>;")
            self.assertRegex(body, r"pinctrl-1\s*=\s*<>;")
        reset = block(DTS, "panel_reset_init:")
        self.assertIn('pins = "gpio12";', reset)
        self.assertIn('function = "gpio";', reset)
        self.assertIn("output-low;", reset)
        self.assertNotIn("output-high;", reset)

    def test_boards_without_init_keep_their_existing_state_path(self):
        source = postimage(PATCH)
        guard = re.search(
            r'if\s*\(of_property_match_string\(pdev->dev.of_node,\s*'
            r'"pinctrl-names",\s*PINCTRL_STATE_INIT\)\s*>=\s*0\)',
            source,
        )
        self.assertIsNotNone(guard)
        guarded = block(source, guard.group())
        call = "pinctrl_select_default_state(&pdev->dev)"
        self.assertEqual(source.count(call), 1)
        self.assertEqual(guarded.count(call), 1)

    def test_reset_is_released_before_any_provider_is_registered(self):
        source = postimage(PATCH)
        release = source.index("ret = pinctrl_select_default_state(")
        publish = source.index("ret = qcom_cc_really_probe(")
        self.assertLess(release, publish)
        error = block(source[release:publish], "if (ret)")
        self.assertIn("goto out_pm;", error)
        self.assertNotIn("return ", error)

    def test_release_failure_and_provider_result_share_pm_cleanup(self):
        source = postimage(PATCH)
        cleanup = source[source.index("out_pm:"):]
        self.assertRegex(
            cleanup,
            r"out_pm:\s*pm_runtime_put\(&pdev->dev\);\s*return ret;\s*$",
        )
        self.assertEqual(source.count("pm_runtime_put(&pdev->dev)"), 1)
        self.assertNotRegex(source, r"return\s+0;")

    def test_patch_changes_only_the_clock_controller(self):
        self.assertEqual(
            re.findall(r"^\+\+\+ b/(.+)$", PATCH, re.MULTILINE),
            ["drivers/clk/qcom/dispcc-sm8250.c"],
        )
        self.assertIn("+#include <linux/pinctrl/consumer.h>", PATCH)
        self.assertIn("+#include <linux/of.h>", PATCH)


if __name__ == "__main__":
    unittest.main()
