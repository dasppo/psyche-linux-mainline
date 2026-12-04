# SPDX-License-Identifier: GPL-3.0-only
"""Check OV32B40 controls and streaming faults without a sensor or compiler."""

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


def stream_sequence(enable, errors=None, put_result=0):
    """Interpret the stream callback, stubbing only external operations.

    Assignments, guards, cleanup jumps and returns come from the C source.
    Unsupported statements fail instead of silently skipping an operation.
    """
    errors = errors or {}
    events = []
    references = 0 if enable else 1
    calls = {
        "mutex_lock(&s->mutex)": "lock",
        "mutex_unlock(&s->mutex)": "unlock",
        "pm_runtime_resume_and_get(s->dev)": "resume",
        "pm_runtime_put(s->dev)": "put",
        "ov32b40_write_regs(s, ov32b40_init_regs, "
        "ARRAY_SIZE(ov32b40_init_regs))": "init",
        "usleep_range(2000, 3000)": "delay",
        "ov32b40_write_regs(s, s->cur_mode->regs, s->cur_mode->num_regs)": "mode",
        "__v4l2_ctrl_handler_setup(s->sd.ctrl_handler)": "controls",
        "ov32b40_write_reg(s, SENSOR_REG_MODE_SELECT, 1, SENSOR_MODE_STREAMING)": "stream_on",
        "ov32b40_write_reg(s, SENSOR_REG_MODE_SELECT, 1, SENSOR_MODE_STANDBY)": "standby",
    }
    code = body("ov32b40_set_stream")
    branches = re.fullmatch(r"(.*?)if \(enable\) \{ (.*?) \} "
                            r"else \{ (.*?) \} (.*)", code)
    if branches is None:
        raise AssertionError("Missing stream enable/disable branches")
    code = branches[1] + (branches[2] if enable else branches[3]) + branches[4]
    statements = [item.strip() for item in code.split(";") if item.strip()]
    labels = {}
    for index, statement in enumerate(statements):
        label = re.match(r"(\w+):\s*(.*)", statement)
        if label:
            labels[label[1]] = index
            statements[index] = label[2]
    values = {}
    index = 0
    while index < len(statements):
        statement = statements[index]
        index += 1
        if statement == "struct ov32b40 *s = to_ov32b40(sd)":
            continue
        guard = re.fullmatch(r"if \(ret\) (.*)", statement)
        if guard:
            if not values["ret"]:
                continue
            statement = guard[1]
        jump = re.fullmatch(r"goto (\w+)", statement)
        if jump:
            index = labels[jump[1]]
            continue
        assignment = re.fullmatch(r"(?:int )?ret = (.*)", statement)
        result = re.fullmatch(r"return (.*)", statement)
        operation = assignment or result
        expression = operation[1] if operation else statement
        if expression == "ret":
            value = values["ret"]
        elif re.fullmatch(r"-?\d+", expression):
            value = int(expression)
        elif expression in calls:
            event = calls[expression]
            events.append(event)
            value = put_result if event == "put" else errors.get(event, 0)
            if event == "resume" and value == 0:
                references += 1
            elif event == "put":
                references -= 1
        else:
            raise AssertionError(f"Unsupported stream statement {statement}")
        if assignment:
            values["ret"] = value
        elif result:
            return value, events, references
    raise AssertionError("Stream callback did not return")


class ControlSequence:
    """Model scalar V4L2 commits, using the callback's timing expressions.

    Range changes take effect before a dependent exposure callback. Failed
    callbacks leave the accepted value intact. The source checks below bind
    every early exit and the shared cleanup to this failure-order model.
    """

    def __init__(self, blanking=192, exposure=768):
        self.control = body("ov32b40_set_ctrl")
        self.current = {"vblank": blanking, "exposure": exposure, "gain": 16}
        self.pending = self.current.copy()
        self.maximum = mode_value("height") + blanking - constant("SENSOR_EXP_MARGIN")
        saved = re.search(r"s64 old_exposure_max = ([^;]+);", self.control)
        forward = re.search(r"exposure_max = ([^;]+); ret = __v4l2_ctrl_modify_range",
                            self.control)
        restore = re.search(r"out: if \(ret && ctrl->id == V4L2_CID_VBLANK\) "
                            r"__v4l2_ctrl_modify_range\(s->exp_ctrl, s->exp_ctrl->minimum, "
                            r"([^,]+), s->exp_ctrl->step, s->exp_ctrl->default_value\); "
                            r"return ret;$", self.control)
        if saved is None or forward is None or restore is None:
            raise AssertionError("Missing exposure range save or shared rollback")
        self.saved_maximum = saved[1]
        self.forward_maximum = forward[1]
        self.restore_maximum = restore[1]
        self.events = []
        self.references = 0
        self.pm_results = iter(())
        self.write_errors = iter(())

    def set(self, name, value, pm_results=(), write_errors=()):
        self.pm_results = iter(pm_results)
        self.write_errors = iter(write_errors)
        return self._set(name, value)

    def _set(self, name, value):
        if name == "exposure":
            value = max(constant("SENSOR_EXP_MIN"), min(value, self.maximum))
        self.pending[name] = value
        if value == self.current[name]:
            return 0
        ret = self._callback(name)
        if not ret:
            self.current[name] = value
        return ret

    def _modify_range(self, maximum):
        self.events.append(("range", maximum))
        self.maximum = maximum
        return self._set("exposure", self.current["exposure"])

    def _callback(self, name):
        values = {"s->exp_ctrl->maximum": self.maximum,
                  "s->cur_mode->height": mode_value("height"),
                  "ctrl->val": self.pending[name]}
        old_maximum = evaluate(self.saved_maximum, **values)
        ret = 0
        if name == "vblank":
            ret = self._modify_range(evaluate(self.forward_maximum, **values))
        if not ret:
            ret = next(self.pm_results, 1)
            self.events.append(("pm", name, ret))
            if ret > 0:
                self.references += 1
                label = {"vblank": "VBLANK", "exposure": "EXPOSURE",
                         "gain": "ANALOGUE_GAIN"}[name]
                write = re.search(r"case V4L2_CID_" + label +
                                  r": ret = ov32b40_write_reg\(s, ([^;]+)\); break;",
                                  self.control)
                if write is None:
                    raise AssertionError(f"Missing register update for {name}")
                arguments = [evaluate(value.strip(), **values)
                             for value in write[1].split(",")]
                ret = next(self.write_errors, 0)
                self.events.append(("write", name, *arguments, ret))
                self.references -= 1
                self.events.append(("put", name))
        if ret and name == "vblank":
            self._modify_range(evaluate(self.restore_maximum, old_exposure_max=old_maximum))
        return ret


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
                               r"if \(ret\) goto out; \}", control)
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
                                  r"if \(ret <= 0\) goto out; switch \(ctrl->id\)")
        self.assertEqual(control.count("pm_runtime_get_if_in_use("), 1)
        self.assertEqual(control.count("pm_runtime_put("), 1)
        self.assertIn("pm_runtime_put(s->dev); out:", control)
        self.assertEqual(control.count("return ret;"), 1)
        self.assertIn("default: ret = -EINVAL;", control)

    def test_every_failure_restores_the_saved_limit_without_replacing_the_error(self):
        control = body("ov32b40_set_ctrl")
        self.assertIn("s64 old_exposure_max = s->exp_ctrl->maximum;", control)
        saved = control.index("s64 old_exposure_max = s->exp_ctrl->maximum;")
        changed = control.index("ret = __v4l2_ctrl_modify_range(")
        self.assertLess(saved, changed)
        self.assertRegex(control, r"out: if \(ret && ctrl->id == V4L2_CID_VBLANK\) "
                                  r"__v4l2_ctrl_modify_range\(s->exp_ctrl, "
                                  r"s->exp_ctrl->minimum, old_exposure_max, "
                                  r"s->exp_ctrl->step, s->exp_ctrl->default_value\); "
                                  r"return ret;$")

    def test_failed_extension_cannot_enable_exposure_above_the_accepted_frame(self):
        for pm_results, write_errors, error in (((-22,), (), -22),
                                                ((1,), (-5,), -5)):
            with self.subTest(pm_results=pm_results, write_errors=write_errors):
                controls = ControlSequence()
                self.assertEqual(controls.set("vblank", 1000, pm_results, write_errors), error)
                self.assertEqual(controls.current["vblank"], 192)
                self.assertEqual(controls.maximum, 2624)
                self.assertEqual(controls.events[0], ("range", 3432))
                self.assertEqual(controls.events[-1], ("range", 2624))
                self.assertEqual(controls.references, 0)
                self.assertEqual(sum(event[0] == "put" for event in controls.events),
                                 int(pm_results[0] > 0))
                self.assertEqual(controls.set("exposure", 3000), 0)
                self.assertEqual(controls.current["exposure"], 2624)
                self.assertIn(("write", "exposure", 0x3501, 2, 2624, 0), controls.events)

    def test_failed_dependent_exposure_restores_the_range_before_vts_is_attempted(self):
        for pm_results, write_errors, error in (((-22,), (), -22),
                                                ((1,), (-5,), -5)):
            with self.subTest(pm_results=pm_results, write_errors=write_errors):
                controls = ControlSequence(blanking=1000, exposure=3300)
                self.assertEqual(controls.set("vblank", 192, pm_results, write_errors), error)
                self.assertEqual(controls.current["vblank"], 1000)
                self.assertEqual(controls.current["exposure"], 3300)
                self.assertEqual(controls.maximum, 3432)
                expected = [("range", 2624), ("pm", "exposure", pm_results[0])]
                if pm_results[0] > 0:
                    expected += [("write", "exposure", 0x3501, 2, 2624, error),
                                 ("put", "exposure")]
                self.assertEqual(controls.events, expected + [("range", 3432)])
                self.assertEqual(controls.references, 0)

    def test_later_vblank_failure_preserves_the_successful_exposure_clamp(self):
        for pm_results, write_errors, error in (((1, -22), (0,), -22),
                                                ((1, 1), (0, -5), -5)):
            with self.subTest(pm_results=pm_results, write_errors=write_errors):
                controls = ControlSequence(blanking=1000, exposure=3300)
                self.assertEqual(controls.set("vblank", 192, pm_results, write_errors), error)
                self.assertEqual(controls.current["vblank"], 1000)
                self.assertEqual(controls.current["exposure"], 2624)
                self.assertEqual(controls.maximum, 3432)
                self.assertEqual(controls.events[1:4], [("pm", "exposure", 1),
                                                      ("write", "exposure", 0x3501, 2, 2624, 0),
                                                      ("put", "exposure")])
                self.assertEqual(controls.events[-1], ("range", 3432))
                self.assertEqual(controls.references, 0)

    def test_suspended_success_keeps_the_new_range_and_cached_controls(self):
        for previous, requested, exposure in ((192, 1000, 768), (1000, 192, 3300)):
            with self.subTest(previous=previous, requested=requested):
                controls = ControlSequence(previous, exposure)
                self.assertEqual(controls.set("vblank", requested, (0, 0)), 0)
                maximum = 2448 + requested - 16
                self.assertEqual(controls.maximum, maximum)
                self.assertEqual(controls.current["vblank"], requested)
                self.assertEqual(controls.current["exposure"], min(exposure, maximum))
                self.assertFalse(any(event[0] in ("write", "put") for event in controls.events))
                controls.pm_results = iter((1,))
                self.assertEqual(controls._callback("vblank"), 0)
                self.assertIn(("write", "vblank", 0x380e, 2, 2448 + requested, 0),
                              controls.events)
                self.assertEqual(controls.references, 0)

    def test_unrelated_control_errors_do_not_restore_the_exposure_range(self):
        for name, value in (("exposure", 1600), ("gain", 32)):
            with self.subTest(name=name):
                controls = ControlSequence()
                self.assertEqual(controls.set(name, value, (1,), (-5,)), -5)
                self.assertEqual(controls.maximum, 2624)
                self.assertFalse(any(event[0] == "range" for event in controls.events))
                self.assertEqual(controls.references, 0)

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


class OV32B40StreamTests(unittest.TestCase):
    def test_stop_returns_standby_result_and_always_puts_once(self):
        for standby_result in (0, -5, -121):
            for put_result in (0, 1, -22):
                with self.subTest(standby=standby_result, put=put_result):
                    ret, events, references = stream_sequence(
                        False, {"standby": standby_result}, put_result)
                    self.assertEqual(events, ["lock", "standby", "put", "unlock"])
                    self.assertEqual(references, 0)
                    self.assertEqual(ret, standby_result)

    def test_start_success_keeps_its_pm_reference(self):
        ret, events, references = stream_sequence(True)
        self.assertEqual(ret, 0)
        self.assertEqual(events, ["lock", "resume", "init", "delay", "mode",
                                  "controls", "stream_on", "unlock"])
        self.assertEqual(references, 1)

    def test_start_failures_return_the_error_and_release_only_held_references(self):
        success = ["lock", "resume", "init", "delay", "mode", "controls", "stream_on"]
        for stage, error in (("resume", -22), ("init", -5), ("mode", -121),
                             ("controls", -32), ("stream_on", -110)):
            with self.subTest(stage=stage):
                ret, events, references = stream_sequence(True, {stage: error}, -16)
                expected = success[:success.index(stage) + 1]
                if stage != "resume":
                    expected.append("put")
                self.assertEqual(events, expected + ["unlock"])
                self.assertEqual(references, 0)
                self.assertEqual(ret, error)


if __name__ == "__main__":
    unittest.main()
