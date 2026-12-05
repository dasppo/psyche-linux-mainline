# SPDX-License-Identifier: GPL-3.0-only
"""Check panel handoff ordering and power-mode gates without hardware or C builds."""

from pathlib import Path
import re
import sys
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from audit_mainline_dtb import SOC, Tree, audit_display_handoff
from stage_mainline_kernel import PATCHES

SOURCE = (ROOT / "kernel/drivers/panel-xiaomi-psyche-csot-l3a.c").read_text()
DTS = (ROOT / "kernel/dts/sm8250-xiaomi-psyche.dts").read_text()


def body(name):
    source = re.sub(r"/\*.*?\*/|//[^\n]*", "", SOURCE, flags=re.S)
    match = re.search(r"\b" + name + r"\s*\([^;{}]*\)\s*\{", source)
    if match is None:
        raise AssertionError(f"Missing function {name}")
    start, depth = match.end(), 1
    for end in range(start, len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return re.sub(r"\s+", " ", source[start:end]).strip()
    raise AssertionError(f"Unclosed function {name}")


def condition(expression, **values):
    values.update(MIPI_DSI_DCS_POWER_MODE_SLEEP=0x10,
                  MIPI_DSI_DCS_POWER_MODE_DISPLAY=0x04)
    for name, value in values.items():
        expression = re.sub(r"\b" + name + r"\b", str(value), expression)
    expression = expression.replace("&&", " and ").replace("||", " or ")
    expression = re.sub(r"!(?!=)", " not ", expression)
    if re.search(r"\b(?!and\b|or\b|not\b)[A-Za-z_]\w*", expression):
        raise AssertionError(f"Unsupported condition {expression}")
    return bool(eval(expression, {"__builtins__": {}}, {}))


class PanelHandoff(unittest.TestCase):
    def test_initial_reset_is_owned_by_mdss_then_released(self):
        mdss = re.search(r"&mdss\s*\{([^}]+)\}", DTS)[1]
        self.assertRegex(mdss, r'pinctrl-names\s*=\s*"init",\s*"default";')
        self.assertRegex(mdss, r"pinctrl-0\s*=\s*<&panel_reset_init>;")
        self.assertRegex(mdss, r"pinctrl-1\s*=\s*<>;")
        reset = re.search(r"panel_reset_init:\s*[^{}]+\{([^}]+)\}", DTS)[1]
        self.assertIn('pins = "gpio12";', reset)
        self.assertIn('function = "gpio";', reset)
        self.assertIn("output-low;", reset)
        self.assertNotIn("output-high;", reset)
        self.assertIn('devm_gpiod_get(dev, "reset", GPIOD_OUT_HIGH)',
                      body("csot_l3a_probe"))
        self.assertIn("reset-gpios = <&tlmm 12 GPIO_ACTIVE_LOW>;", DTS)

    def test_mdss_releases_temporary_pins_before_child_probe(self):
        name = "0018-drm-msm-mdss-release-init-pins.patch"
        self.assertIn(name, PATCHES)
        patch = (ROOT / "kernel/patches" / name).read_text()
        self.assertIn("+++ b/drivers/gpu/drm/msm/msm_mdss.c", patch)
        added = " ".join(line[1:].strip() for line in patch.splitlines()
                         if line.startswith("+") and not line.startswith("+++"))
        self.assertIn("#include <linux/pinctrl/consumer.h>", added)
        self.assertIn("ret = pinctrl_select_default_state(dev);", added)
        self.assertRegex(added, r'if \(ret\) \{ msm_mdss_destroy\(mdss\); '
                         r'return dev_err_probe\(dev, ret, "[^";]+"\); \}')
        self.assertLess(patch.index("platform_set_drvdata(pdev, mdss)"),
                        patch.index("pinctrl_select_default_state(dev)"))
        self.assertLess(patch.index("pinctrl_select_default_state(dev)"),
                        patch.index("of_platform_populate"))

    def test_prepare_never_exposes_unconfigured_dsc(self):
        init, prepare = body("csot_l3a_on"), body("csot_l3a_prepare")
        brightness = re.findall(r"mipi_dsi_dcs_write_seq_multi\(&dsi_ctx, 0x51, ([^;]+)\);", init)
        self.assertEqual(brightness, ["0x00, 0x00"])
        self.assertNotIn("set_display_on", init + prepare)
        self.assertIn("mipi_dsi_dcs_exit_sleep_mode_multi(&dsi_ctx)", init)
        self.assertLess(prepare.index("csot_l3a_on(ctx, vrefresh)"),
                        prepare.index("mipi_dsi_picture_parameter_set"))
        self.assertLess(prepare.index("mipi_dsi_picture_parameter_set"),
                        prepare.index("mipi_dsi_compression_mode"))
        for operation in ("mipi_dsi_picture_parameter_set", "mipi_dsi_compression_mode"):
            self.assertRegex(prepare, operation + r"\([^;]+; if \(ret < 0\) "
                             r"\{ [^}]*goto err_disable;")
        self.assertIn("gpiod_set_value_cansleep(ctx->reset_gpio, 1); "
                      "regulator_bulk_disable", prepare)

    def test_wake_retry_accepts_sleep_out_while_display_is_off(self):
        prepare = body("csot_l3a_prepare")
        wake = re.search(r"if \((!ret && .*?)\) break;", prepare)
        failure = re.search(r"if \((ret < 0 \|\| .*?)\) \{", prepare)
        self.assertIsNotNone(wake)
        self.assertIsNotNone(failure)
        self.assertIn("attempt < 2", prepare)
        for ret in (0, -5, -61):
            for pwr in range(256):
                with self.subTest(ret=ret, pwr=pwr):
                    awake = ret == 0 and bool(pwr & 0x10)
                    self.assertEqual(condition(wake[1], ret=ret, pwr=pwr), awake)
                    self.assertEqual(condition(failure[1], ret=ret, pwr=pwr), not awake)
        self.assertIn("if (!ret) ret = -EIO; goto err_disable;", prepare)

    def test_power_reads_propagate_errors_and_restore_link_mode(self):
        read = body("csot_l3a_read_pwr")
        self.assertIn("*pwr = 0;", read)
        self.assertIn("ret = mipi_dsi_dcs_get_power_mode(ctx->dsi, pwr);", read)
        self.assertLess(read.index("mode_flags |= MIPI_DSI_MODE_LPM"),
                        read.index("mipi_dsi_dcs_get_power_mode"))
        self.assertLess(read.index("mipi_dsi_dcs_get_power_mode"),
                        read.index("mode_flags = saved_flags"))
        self.assertTrue(read.endswith("return ret;"))

    def test_enable_checks_preparation_and_display_on_before_backlight(self):
        enable = body("csot_l3a_enable")
        self.assertRegex(SOURCE, r"\.enable\s*=\s*csot_l3a_enable,")
        self.assertIn("if (!panel->prepared) return -EIO;", enable)
        self.assertLess(enable.index("if (!panel->prepared)"),
                        enable.index("mipi_dsi_dcs_set_display_on_multi"))
        self.assertEqual(SOURCE.count("mipi_dsi_dcs_set_display_on_multi"), 1)
        self.assertIn("MIPI_DSI_DCS_POWER_MODE_SLEEP | MIPI_DSI_DCS_POWER_MODE_DISPLAY", enable)
        self.assertIn("if ((pwr & expected) != expected)", enable)
        self.assertIn("ret = dsi_ctx.accum_err; if (ret < 0) goto err_display_off;", enable)
        self.assertIn("ret = csot_l3a_read_pwr(ctx, &pwr); if (ret < 0) goto err_display_off;", enable)
        self.assertIn("err_display_off: mipi_dsi_dcs_set_display_off(ctx->dsi); return ret;", enable)
        self.assertNotIn("brightness", enable)
        # MSM starts the first command-mode transfer after bridge enable returns.
        self.assertNotRegex(enable, r"wait.*(?:vblank|commit|completion)")


class DisplayHandoffAudit(unittest.TestCase):
    def setUp(self):
        self.mdss = f"{SOC}/display-subsystem@ae00000"
        self.tlmm = f"{SOC}/pinctrl@f100000"
        self.reset = f"{self.tlmm}/panel-reset-init-state"
        self.panel = f"{self.mdss}/dsi@ae94000/panel@0"
        self.props = {
            self.mdss: {"pinctrl-names": "init default", "pinctrl-0": (2,), "pinctrl-1": ()},
            self.tlmm: {"phandle": (1,)},
            self.reset: {"phandle": (2,), "pins": "gpio12", "function": "gpio",
                         "drive-strength": (8,), "output-low": (), "bias-disable": ()},
            self.panel: {"reset-gpios": (1, 12, 1)},
        }
        self.tree = Mock(spec_set=Tree)
        self.tree.props.side_effect = lambda node: self.props[node].keys()
        self.tree.cells.side_effect = lambda node, prop: self.props[node][prop]
        self.tree.text.side_effect = self.tree.cells.side_effect

    def test_matching_handoff_is_accepted(self):
        audit_display_handoff(self.tree)

    def test_wrong_reset_state_or_retained_parent_claim_is_rejected(self):
        cases = ((self.mdss, "pinctrl-names", "default init"),
                 (self.mdss, "pinctrl-0", (3,)),
                 (self.mdss, "pinctrl-1", (2,)),
                 (self.reset, "pins", "gpio13"),
                 (self.reset, "function", "mdp_vsync"),
                 (self.reset, "output-high", ()),
                 (self.reset, "input-enable", ()),
                 (self.reset, "output-disable", ()),
                 (self.panel, "reset-gpios", (1, 12, 0)))
        for node, prop, value in cases:
            with self.subTest(node=node, prop=prop):
                original = self.props[node].copy()
                self.props[node][prop] = value
                with self.assertRaises(ValueError):
                    audit_display_handoff(self.tree)
                self.props[node] = original
        del self.props[self.reset]["output-low"]
        with self.assertRaises(ValueError):
            audit_display_handoff(self.tree)


if __name__ == "__main__":
    unittest.main()
