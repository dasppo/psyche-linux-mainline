# SPDX-License-Identifier: GPL-3.0-only
"""Check sensor mount metadata source contracts without devices or a compiler."""

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
SENSORS = {
    "imx766": ("imx766_init_controls", "imx766", "ctrl_hdlr"),
    "ov32b40": ("ov32b40_probe", "s", "&s->ctrl_handler"),
    "s5k5e9": ("s5k5e9_probe", "s", "&s->ctrl_handler"),
}


def body(source, name):
    match = re.search(r"^static (?:int|void) " + re.escape(name) +
                      r"\([^;{}]*\)\s*\{(.*?)^\}", source, re.M | re.S)
    if match is None:
        raise AssertionError(f"Missing function {name}")
    return re.sub(r"\s+", " ", match[1]).strip()


class SensorMountPropertiesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sources = {}
        for sensor in SENSORS:
            source = (ROOT / "kernel/drivers/media-i2c" / f"{sensor}.c").read_text()
            cls.sources[sensor] = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)

    def test_camera_mount_rotations(self):
        dts = (ROOT / "kernel/dts/sm8250-xiaomi-psyche.dts").read_text()
        mounts = {
            "sony,imx766": (1, 270),
            "ovti,ov13b10": (1, 270),
            "samsung,s5k5e9": (1, 270),
            "ovti,ov32b40": (0, 90),
        }
        for compatible, (orientation, rotation) in mounts.items():
            with self.subTest(compatible=compatible):
                match = re.search(
                    r'compatible = "' + re.escape(compatible) +
                    r'";(.*?)(?=\n\t\tport \{)', dts, re.S)
                self.assertIsNotNone(match)
                self.assertRegex(match[1], f"orientation = <{orientation}>;")
                self.assertRegex(match[1], f"rotation = <{rotation}>;")

    def test_properties_come_from_the_sensor_firmware_node(self):
        for sensor, (function, device, handler) in SENSORS.items():
            with self.subTest(sensor=sensor):
                creation = body(self.sources[sensor], function)
                self.assertIn("struct v4l2_fwnode_device_properties props;", creation)
                self.assertEqual(creation.count("v4l2_fwnode_device_parse("), 1)
                self.assertEqual(creation.count("v4l2_ctrl_new_fwnode_properties("), 1)
                self.assertIn(f"v4l2_fwnode_device_parse({device}->dev, &props)", creation)
                self.assertIn(f"v4l2_ctrl_new_fwnode_properties({handler}, "
                              f"&{sensor}_ctrl_ops, &props)", creation)
                self.assertNotRegex(creation, r"props\.(?:orientation|rotation)\s*=")

    def test_existing_controls_are_created_before_mount_controls(self):
        expected = ["EXPOSURE", "ANALOGUE_GAIN", "VBLANK", "PIXEL_RATE",
                    "LINK_FREQ", "HBLANK"]
        for sensor, (function, device, handler) in SENSORS.items():
            with self.subTest(sensor=sensor):
                creation = body(self.sources[sensor], function)
                parse = creation.index("ret = v4l2_fwnode_device_parse(")
                add = creation.index("ret = v4l2_ctrl_new_fwnode_properties(")
                publish = creation.index(f"{device}->sd.ctrl_handler = {handler};")
                self.assertEqual(re.findall(r"V4L2_CID_(\w+)", creation), expected)
                self.assertLess(creation.index("V4L2_CID_HBLANK"), parse)
                error = "ctrl_hdlr->error" if sensor == "imx766" else "s->ctrl_handler.error"
                self.assertLess(creation.index(f"if ({error})"), parse)
                self.assertLess(parse, add)
                self.assertLess(add, publish)
                for control in ("link_freq_ctrl", "hblank_ctrl"):
                    self.assertIn(f"{device}->{control}->flags |= "
                                  "V4L2_CTRL_FLAG_READ_ONLY;", creation)
        creation = body(self.sources["imx766"], "imx766_init_controls")
        self.assertLess(creation.index("v4l2_ctrl_new_fwnode_properties("),
                        creation.index("v4l2_ctrl_cluster(2, &imx766->exp_ctrl);"))

    def test_handler_initialization_failure_returns_before_adding_controls(self):
        for sensor, (function, device, handler) in SENSORS.items():
            with self.subTest(sensor=sensor):
                creation = body(self.sources[sensor], function)
                failure = "return ret;" if sensor == "imx766" else "goto err_power;"
                self.assertIn(f"ret = v4l2_ctrl_handler_init({handler}, 8); "
                              f"if (ret) {failure}", creation)
                lock = f"{device}->ctrl_handler.lock" if sensor != "imx766" else "ctrl_hdlr->lock"
                self.assertLess(creation.index(f"{lock} = &{device}->mutex;"),
                                creation.index("v4l2_ctrl_new_std("))

    def test_both_mount_api_errors_free_the_handler_and_preserve_errno(self):
        for sensor, (function, device, handler) in SENSORS.items():
            with self.subTest(sensor=sensor):
                creation = body(self.sources[sensor], function)
                for call in (f"v4l2_fwnode_device_parse({device}->dev, &props)",
                             f"v4l2_ctrl_new_fwnode_properties({handler}, "
                             f"&{sensor}_ctrl_ops, &props)"):
                    self.assertIn(f"ret = {call}; if (ret) goto err_ctrl;", creation)
                cleanup = f"err_ctrl: v4l2_ctrl_handler_free({handler}); "
                if sensor != "imx766":
                    cleanup += (f"err_power: {sensor}_power_off(s->dev); "
                                "err_mutex: mutex_destroy(&s->mutex); ")
                self.assertTrue(creation.endswith(cleanup + "return ret;"))
                self.assertLess(creation.index("return 0;"), creation.index("err_ctrl:"))

    def test_imx766_metadata_failure_unwinds_probe_power_and_mutex(self):
        probe = body(self.sources["imx766"], "imx766_probe")
        self.assertIn("ret = imx766_init_controls(imx766); "
                      "if (ret) goto err_power_off;", probe)
        self.assertTrue(probe.endswith(
            "err_power_off: imx766_power_off(imx766->dev); "
            "err_mutex: mutex_destroy(&imx766->mutex); return ret;"))


if __name__ == "__main__":
    unittest.main()
