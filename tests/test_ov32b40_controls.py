# SPDX-License-Identifier: GPL-3.0-only
"""Check OV32B40 timing controls without a sensor or a compiler."""

from pathlib import Path
import re
import unittest


SOURCE = (Path(__file__).resolve().parents[1] /
          "kernel/drivers/media-i2c/ov32b40.c").read_text()
C_SOURCE = re.sub(r"/\*.*?\*/|//[^\n]*", "", SOURCE, flags=re.S)


def body(name):
    match = re.search(r"\b" + name + r"\s*\([^;{}]*\)\s*\{", C_SOURCE)
    if match is None:
        raise AssertionError(f"Missing function {name}")
    start, depth = match.end(), 1
    for end in range(start, len(C_SOURCE)):
        depth += (C_SOURCE[end] == "{") - (C_SOURCE[end] == "}")
        if not depth:
            return re.sub(r"\s+", " ", C_SOURCE[start:end]).strip()
    raise AssertionError(f"Unclosed function {name}")


def constant(name):
    match = re.search(r"^#define\s+" + name + r"\s+(0x[\da-fA-F]+|\d+)\s*$",
                      C_SOURCE, flags=re.M)
    if match is None:
        raise AssertionError(f"Missing numeric constant {name}")
    return int(match[1], 0)


def mode_value(name):
    mode = re.search(r"supported_mode\s*=\s*\{([^}]+)\}", C_SOURCE)
    if mode is None:
        raise AssertionError("Missing supported mode")
    match = re.search(r"\." + name + r"\s*=\s*(\d+)\s*,", mode[1])
    if match is None:
        raise AssertionError(f"Missing numeric mode field {name}")
    return int(match[1])


def creation(control):
    for arguments in re.findall(r"v4l2_ctrl_new_std\(([^()]*)\)",
                                body("ov32b40_probe")):
        arguments = [item.strip() for item in arguments.split(",")]
        if arguments[2] == control:
            return arguments[3:]
    raise AssertionError(f"Missing control {control}")


def evaluate(expression, **values):
    # Evaluate only numeric timing expressions extracted from the C source.
    values.update({"supported_mode.height": mode_value("height"),
                   "supported_mode.vblank": mode_value("vblank")})
    for name in re.findall(r"\bSENSOR_\w+\b", expression):
        values[name] = constant(name)
    for name, value in sorted(values.items(), key=lambda item: -len(item[0])):
        expression = expression.replace(name, str(value))
    if not re.fullmatch(r"[\d\s+()\-]+", expression):
        raise AssertionError(f"Unexpected timing expression {expression}")
    return eval(expression, {"__builtins__": {}}, {})


class OV32B40ControlsTests(unittest.TestCase):
    def test_default_timing_matches_the_existing_mode_registers(self):
        self.assertEqual((mode_value("width"), mode_value("height")), (3264, 2448))
        self.assertEqual(mode_value("vblank"), 192)
        registers = re.search(r"ov32b40_3264x2448_regs\[\]\s*=\s*\{(.*?)\n\};",
                              C_SOURCE, flags=re.S)
        self.assertIsNotNone(registers)
        registers = {int(address, 16): int(value, 16) for address, value in
                     re.findall(r"\{\s*(0x[\da-f]+),\s*(0x[\da-f]+)\s*\}",
                                registers[1])}
        self.assertEqual((registers[0x3808] << 8) | registers[0x3809], 3264)
        self.assertEqual((registers[0x380a] << 8) | registers[0x380b], 2448)
        self.assertEqual((registers[0x380e] << 8) | registers[0x380f],
                         mode_value("height") + mode_value("vblank"))
        self.assertEqual(registers[0x3840], 0)

    def test_vblank_range_has_a_supported_writable_frame_length(self):
        minimum, maximum, step, default = creation("V4L2_CID_VBLANK")
        self.assertEqual([evaluate(value) for value in (minimum, maximum, step, default)],
                         [192, 0x7fff - 2448, 1, 192])
        self.assertEqual(constant("SENSOR_VTS_MAX"), 0x7fff)
        self.assertNotRegex(body("ov32b40_probe"),
                            r"vblank_ctrl->flags\s*\|=\s*V4L2_CTRL_FLAG_READ_ONLY")

    def test_vblank_writes_total_lines_as_a_big_endian_word(self):
        control = body("ov32b40_set_ctrl")
        match = re.search(r"case V4L2_CID_VBLANK: ret = ov32b40_write_reg"
                          r"\(s, SENSOR_REG_VTS, 2, ([^;]+)\); break;", control)
        self.assertIsNotNone(match, "VBLANK must program the sensor and return write errors")
        self.assertEqual(constant("SENSOR_REG_VTS"), 0x380e)
        minimum, maximum, step, _ = map(evaluate, creation("V4L2_CID_VBLANK"))
        for blanking in range(minimum, maximum + 1, step):
            frame_length = evaluate(match[1], **{"s->cur_mode->height": 2448,
                                                "ctrl->val": blanking})
            self.assertEqual(frame_length, 2448 + blanking)
            self.assertLessEqual(frame_length, 0x7fff)
        write = body("ov32b40_write_reg")
        self.assertIn("put_unaligned_be16(reg, buf);", write)
        self.assertIn("put_unaligned_be32(val << (8 * (4 - len)), buf + 2);", write)
        self.assertIn("i2c_master_send(client, buf, len + 2)", write)
        self.assertIn("return ret == len + 2 ? 0 : -EIO;", write)

    def test_exposure_range_changes_before_the_suspended_return(self):
        control = body("ov32b40_set_ctrl")
        dependency = re.search(r"if \(ctrl->id == V4L2_CID_VBLANK\) \{ "
                               r"exposure_max = ([^;]+); "
                               r"ret = __v4l2_ctrl_modify_range\(s->exp_ctrl, "
                               r"s->exp_ctrl->minimum, exposure_max, s->exp_ctrl->step, "
                               r"s->exp_ctrl->default_value\); "
                               r"if \(ret\) return ret; \}", control)
        self.assertIsNotNone(dependency)
        pm = control.index("ret = pm_runtime_get_if_in_use(s->dev);")
        self.assertLess(dependency.end(), pm)
        self.assertNotIn("ov32b40_write_reg(", control[:pm])
        for blanking, maximum in ((192, 2624), (1000, 3432), (30319, 32751), (192, 2624)):
            with self.subTest(blanking=blanking):
                self.assertEqual(evaluate(dependency[1], **{"s->cur_mode->height": 2448,
                                                            "ctrl->val": blanking}), maximum)

    def test_initial_and_dynamic_exposure_use_the_same_margin(self):
        minimum, maximum, step, default = creation("V4L2_CID_EXPOSURE")
        self.assertEqual([evaluate(value) for value in (minimum, maximum, step, default)],
                         [4, 2624, 1, 768])
        self.assertIn("SENSOR_EXP_MARGIN", maximum)
        self.assertEqual(constant("SENSOR_EXP_MARGIN"), 16)
        self.assertIn("case V4L2_CID_EXPOSURE: ret = ov32b40_write_reg"
                      "(s, SENSOR_REG_EXP, 2, ctrl->val); break;",
                      body("ov32b40_set_ctrl"))
        self.assertEqual(constant("SENSOR_REG_EXP"), 0x3501)

    def test_pm_errors_do_not_access_registers_or_drop_an_unheld_reference(self):
        control = body("ov32b40_set_ctrl")
        self.assertRegex(control, r"ret = pm_runtime_get_if_in_use\(s->dev\); "
                                  r"if \(ret <= 0\) return ret; switch \(ctrl->id\)")
        self.assertEqual(control.count("pm_runtime_get_if_in_use("), 1)
        self.assertEqual(control.count("pm_runtime_put("), 1)
        self.assertTrue(control.endswith("pm_runtime_put(s->dev); return ret;"))
        self.assertIn("default: ret = -EINVAL;", control)

    def test_cached_controls_are_replayed_before_enabling_the_stream(self):
        stream = body("ov32b40_set_stream")
        sequence = ["mutex_lock(&s->mutex)", "pm_runtime_resume_and_get(s->dev)",
                    "ov32b40_write_regs(s, s->cur_mode->regs, s->cur_mode->num_regs)",
                    "__v4l2_ctrl_handler_setup(s->sd.ctrl_handler)",
                    "ov32b40_write_reg(s, SENSOR_REG_MODE_SELECT, 1, SENSOR_MODE_STREAMING)"]
        offsets = [stream.index(call) for call in sequence]
        self.assertEqual(offsets, sorted(offsets))
        self.assertIn("ret = __v4l2_ctrl_handler_setup(s->sd.ctrl_handler); "
                      "if (ret) goto err_pm;", stream)
        self.assertIn("s->ctrl_handler.lock = &s->mutex;", body("ov32b40_probe"))
        self.assertRegex(C_SOURCE, r"ov32b40_ctrl_ops\s*=\s*\{\s*"
                                   r"\.s_ctrl\s*=\s*ov32b40_set_ctrl,")


if __name__ == "__main__":
    unittest.main()
