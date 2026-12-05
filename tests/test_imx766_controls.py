# SPDX-License-Identifier: GPL-3.0-only
"""Exercise IMX766 controls and streaming faults without a sensor or compiler."""

from pathlib import Path
import re
import unittest


SOURCE = (Path(__file__).resolve().parents[1] /
          "kernel/drivers/media-i2c/imx766.c").read_text()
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


def number(expression, **values):
    for name in re.findall(r"\bIMX766_\w+\b", expression):
        match = re.search(r"^#define\s+" + name +
                          r"\s+(0x[\da-fA-F]+|\d+)\s*$", C_SOURCE, re.M)
        if match is None:
            raise AssertionError(f"Missing numeric constant {name}")
        values[name] = int(match[1], 0)
    for name, value in sorted(values.items(), key=lambda item: -len(item[0])):
        expression = expression.replace(name, str(value))
    expression = re.sub(r"\b0x[\da-fA-F]+\b",
                        lambda match: str(int(match[0], 16)), expression)
    expression = expression.replace("&&", " and ")
    if not re.fullmatch(r"(?:[\d\s+()\-<>=!]|and)+", expression):
        raise AssertionError(f"Unsupported numeric expression {expression}")
    return eval(expression, {"__builtins__": {}}, {})


def mode_value(name):
    mode = re.search(r"supported_mode\s*=\s*\{(.*?)\.reg_list", C_SOURCE, re.S)
    if mode is None:
        raise AssertionError("Missing supported mode")
    match = re.search(r"\." + name + r"\s*=\s*([^,]+),", mode[1])
    if match is None:
        raise AssertionError(f"Missing mode field {name}")
    return number(match[1])


def update_registers(blanking, exposure, gain, errors=None):
    """Interpret the update helper's assignments, guards and cleanup jump.

    The input is the C function body. Unknown statements fail the test, so
    changes cannot silently bypass the synthetic I2C failure schedules.
    """
    statements = body("imx766_update_exp_gain").split(";")
    statements = [statement.strip() for statement in statements if statement.strip()]
    labels = {}
    for index, statement in enumerate(statements):
        label = re.match(r"(\w+):\s*(.*)", statement)
        if label:
            labels[label[1]] = index
            statements[index] = label[2]
    values = {"imx766->vblank_ctrl->val": blanking,
              "imx766->vblank": blanking,
              "imx766->cur_mode->height": mode_value("height"),
              "vblank": blanking,
              "exposure": exposure, "gain": gain}
    writes, errors = [], errors or {}
    index = 0
    while index < len(statements):
        statement = statements[index]
        index += 1
        if re.fullmatch(r"(?:u32|int) \w+", statement):
            continue
        guard = re.fullmatch(r"if \(ret\) (return ret|goto \w+)", statement)
        if guard:
            if values["ret"]:
                if guard[1] == "return ret":
                    return values["ret"], writes
                index = labels[guard[1].split()[1]]
            continue
        write = re.fullmatch(r"(?:(\w+) = )?imx766_write_reg\(imx766, (.*)\)",
                             statement)
        if write:
            writes.append(tuple(number(value.strip(), **values)
                                for value in write[2].split(",")))
            if write[1]:
                values[write[1]] = errors.get(len(writes), 0)
            continue
        assignment = re.fullmatch(r"(\w+) = (.*)", statement)
        if assignment:
            values[assignment[1]] = number(assignment[2], **values)
            continue
        result = re.fullmatch(r"return (.*)", statement)
        if result:
            choice = re.fullmatch(r"(\w+) \? (\w+) : (\w+)", result[1])
            expression = result[1]
            if choice:
                expression = choice[2] if values[choice[1]] else choice[3]
            return number(expression, **values), writes
        raise AssertionError(f"Unsupported update statement {statement}")
    raise AssertionError("Update helper did not return")


def stream_sequence(enable, errors=None, put_result=0):
    """Interpret the stream callbacks, stubbing only external operations.

    Assignments, guards, cleanup jumps and returns come from the C source.
    Unsupported statements fail instead of silently skipping an operation.
    """
    errors = errors or {}
    events = []
    references = 0 if enable else 1
    calls = {
        "mutex_lock(&imx766->mutex)": "lock",
        "mutex_unlock(&imx766->mutex)": "unlock",
        "pm_runtime_resume_and_get(imx766->dev)": "resume",
        "pm_runtime_put(imx766->dev)": "put",
        "imx766_write_regs(imx766, imx766_init_regs, "
        "ARRAY_SIZE(imx766_init_regs))": "init",
        "imx766_write_regs(imx766, reg_list->regs, reg_list->num_of_regs)": "mode",
        "__v4l2_ctrl_handler_setup(imx766->sd.ctrl_handler)": "controls",
        "usleep_range(5000, 6000)": "delay",
        "imx766_write_reg(imx766, IMX766_REG_MODE_SELECT, "
        "1, IMX766_MODE_STREAMING)": "stream_on",
        "imx766_write_reg(imx766, IMX766_REG_MODE_SELECT, "
        "1, IMX766_MODE_STANDBY)": "standby",
    }
    helpers = {
        "imx766_start_streaming(imx766)": "imx766_start_streaming",
        "imx766_stop_streaming(imx766)": "imx766_stop_streaming",
    }

    def execute(name):
        nonlocal references
        code = body(name)
        if name == "imx766_set_stream":
            branches = re.fullmatch(r"(.*?)if \(enable\) \{ (.*?) \} "
                                    r"else \{ (.*?) \} (.*)", code)
            if branches is None:
                raise AssertionError("Missing stream enable/disable branches")
            code = branches[1] + (branches[2] if enable else branches[3]) + branches[4]
        # These blocks only log a failure before returning the same error.
        code = re.sub(r"if \(ret\) \{ dev_err\([^;]*\); return ret; \}",
                      "if (ret) return ret;", code)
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
            if statement in ("struct imx766 *imx766 = to_imx766(sd)", "int ret",
                             "const struct imx766_reg_list *reg_list = "
                             "&imx766->cur_mode->reg_list"):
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
            elif expression in helpers:
                value = execute(helpers[expression])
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
                return value
        raise AssertionError(f"Stream helper {name} did not return")

    ret = execute("imx766_set_stream")
    return ret, events, references


class ControlSequence:
    """Apply scalar cluster/range commits to the callback's C arguments.

    Failed callbacks retain pending values. Only the addressed cluster
    refreshes its other members. A range change refreshes exposure alone
    and enters its cluster only when clamping changes the current value.
    """

    def __init__(self, blanking=152, exposure=1600, gain=123):
        self.control = body("imx766_set_ctrl")
        initial = re.search(r"u32 vblank = ([^;]+);", self.control)
        ranges = re.findall(r"__v4l2_ctrl_modify_range\(imx766->exp_ctrl, ([^;]+)\)",
                            self.control)
        if initial is None or len(ranges) != 2:
            raise AssertionError("Missing accepted blanking or exposure range handling")
        self.initial_blanking = initial[1]
        self.range_maximum = ranges[0].split(",")[1].strip()
        self.restore_maximum = ranges[1].split(",")[1].strip()
        self.current = {"vblank": blanking, "exposure": exposure, "gain": gain}
        self.pending = self.current.copy()
        self.maximum = number(self.range_maximum, **self._values("vblank"))
        self.updates = []
        self.errors = iter(())

    def _values(self, name):
        values = {"ctrl->val": self.pending[name],
                  "imx766->cur_mode->height": mode_value("height")}
        for key, field in (("vblank", "vblank_ctrl"),
                           ("exposure", "exp_ctrl"), ("gain", "again_ctrl")):
            values[f"imx766->{field}->val"] = self.pending[key]
            values[f"imx766->{field}->cur.val"] = self.current[key]
        return values

    def set(self, name, value, errors=()):
        self.errors = iter(errors)
        self.pending[name] = value
        return self._set_cluster(name)

    def _set_cluster(self, name):
        members = ("vblank",) if name == "vblank" else ("exposure", "gain")
        for member in members:
            if member != name:
                self.pending[member] = self.current[member]
        if all(self.pending[member] == self.current[member] for member in members):
            return 0
        ret = self._callback(members[0])
        if not ret:
            for member in members:
                self.current[member] = self.pending[member]
        return ret

    def _modify_range(self, maximum):
        self.maximum = maximum
        self.pending["exposure"] = max(number("IMX766_EXPOSURE_MIN"),
                                       min(maximum, self.current["exposure"]))
        if self.pending["exposure"] != self.current["exposure"]:
            return self._set_cluster("exposure")
        return 0

    def _callback(self, name):
        old_maximum = self.maximum
        blanking = number(self.initial_blanking, **self._values(name))
        ret = 0
        if name == "vblank":
            blanking = self.pending[name]
            ret = self._modify_range(number(self.range_maximum, **self._values(name)))
        if not ret:
            label = "VBLANK" if name == "vblank" else "EXPOSURE"
            case = re.search(r"case V4L2_CID_" + label + r": (.*?)break;", self.control)
            call = re.search(r"imx766_update_exp_gain\(imx766, (.*?)\);",
                             case[1] if case else "")
            if call is None:
                raise AssertionError(f"Missing register update for {name}")
            arguments = [number(value.strip(), vblank=blanking, **self._values(name))
                         for value in call[1].split(",")]
            if len(arguments) != 3:
                raise AssertionError("Missing explicit blanking argument")
            exposure, gain, blanking = arguments
            ret, writes = update_registers(blanking, exposure, gain, next(self.errors, {}))
            self.updates.append((name, ret, writes))
        if ret and name == "vblank":
            self._modify_range(number(self.restore_maximum, old_exposure_max=old_maximum))
        return ret


class IMX766ControlsTests(unittest.TestCase):
    def test_existing_mode_and_initial_control_ranges(self):
        self.assertEqual((mode_value("width"), mode_value("height")), (4096, 3072))
        self.assertEqual((mode_value("vblank"), mode_value("vblank_min")), (152, 152))
        self.assertEqual(mode_value("vblank_max"), 65535 - 3072)
        self.assertEqual(number("IMX766_AGAIN_MIN"), 0)
        self.assertEqual(number("IMX766_AGAIN_MAX"), 16128)
        mode_block = re.search(r"supported_mode\s*=\s*\{(.*?)\.reg_list", C_SOURCE, re.S)
        self.assertIsNotNone(mode_block)
        self.assertRegex(mode_block[1], r"\.code\s*=\s*MEDIA_BUS_FMT_SBGGR10_1X10,")
        init_regs = re.search(r"imx766_init_regs\[\]\s*=\s*\{(.*?)\n\};", C_SOURCE, re.S)
        self.assertIsNotNone(init_regs)
        self.assertRegex(init_regs[1], r"\{\s*0x0101,\s*0x03\s*\}")
        registers = re.search(r"imx766_4096x3072_regs\[\]\s*=\s*\{(.*?)\n\};",
                              C_SOURCE, re.S)
        self.assertIsNotNone(registers)
        registers = {int(address, 16): int(value, 16) for address, value in
                     re.findall(r"\{\s*(0x[\da-f]+),\s*(0x[\da-f]+)\s*\}",
                                registers[1])}
        self.assertEqual((registers[0x0340] << 8) | registers[0x0341], 3224)
        creation = body("imx766_init_controls")
        self.assertIn("u32 lpfr = mode->vblank + mode->height;", creation)
        self.assertRegex(creation, r"V4L2_CID_EXPOSURE, IMX766_EXPOSURE_MIN, "
                                  r"lpfr - IMX766_EXPOSURE_OFFSET, "
                                  r"IMX766_EXPOSURE_STEP, IMX766_EXPOSURE_DEFAULT\)")
        self.assertRegex(creation, r"V4L2_CID_ANALOGUE_GAIN, IMX766_AGAIN_MIN, "
                                  r"IMX766_AGAIN_MAX, IMX766_AGAIN_STEP, "
                                  r"IMX766_AGAIN_DEFAULT\)")
        self.assertRegex(creation, r"V4L2_CID_VBLANK, mode->vblank_min, "
                                  r"mode->vblank_max, 1, mode->vblank\)")
        self.assertRegex(creation, r"V4L2_CID_HBLANK, mode->hblank, "
                                  r"mode->hblank, 1, mode->hblank\)")

    def test_vblank_alone_updates_frame_length_exposure_and_gain(self):
        for blanking in (152, 1000, mode_value("vblank_max"), 152):
            with self.subTest(blanking=blanking):
                controls = ControlSequence(blanking=1000 if blanking == 152 else 152)
                self.assertEqual(controls.set("vblank", blanking), 0)
                writes = controls.updates[-1][2]
                self.assertEqual(writes, [(0x0104, 1, 1), (0x0340, 2, 3072 + blanking),
                                          (0x0202, 2, 1600), (0x0204, 2, 123),
                                          (0x0104, 1, 0)])
                self.assertEqual(controls.current["vblank"], blanking)

    def test_rejected_gain_is_not_replayed_by_an_independent_vblank(self):
        cases = ((152, 1000, 1600), (1000, 152, 1600), (1000, 152, 4000))
        for previous, requested, exposure in cases:
            with self.subTest(previous=previous, requested=requested, exposure=exposure):
                controls = ControlSequence(previous, exposure, 123)
                self.assertEqual(controls.set("gain", 500, ({4: -5},)), -5)
                self.assertEqual(controls.current["gain"], 123)
                self.assertEqual(controls.pending["gain"], 500)
                self.assertEqual(controls.updates[-1][2][-2], (0x0204, 2, 500))
                self.assertEqual(controls.set("vblank", requested), 0)
                accepted_exposure = min(exposure, 3072 + requested - 24)
                self.assertEqual(controls.updates[-1][2][1:4],
                                 [(0x0340, 2, 3072 + requested),
                                  (0x0202, 2, accepted_exposure), (0x0204, 2, 123)])
                self.assertEqual(controls.current, {"vblank": requested,
                                                   "exposure": accepted_exposure,
                                                   "gain": 123})
                self.assertEqual(len(controls.updates), 3 if exposure == 4000 else 2)

    def test_failed_exposure_clamp_restores_its_accepted_value_and_range(self):
        for failed_write in range(1, 6):
            with self.subTest(failed_write=failed_write):
                controls = ControlSequence(1000, 4000, 123)
                self.assertEqual(controls.set("vblank", 152, ({failed_write: -5},)), -5)
                self.assertEqual(controls.maximum, 4048)
                self.assertEqual(controls.current, {"vblank": 1000,
                                                   "exposure": 4000, "gain": 123})
                self.assertEqual(controls.pending["exposure"], 4000)
                self.assertEqual(len(controls.updates), 1)
                self.assertEqual(controls.set("gain", 456), 0)
                self.assertEqual(controls.updates[-1][2][1:4],
                                 [(0x0340, 2, 4072), (0x0202, 2, 4000), (0x0204, 2, 456)])

    def test_failed_vblank_keeps_a_successfully_shortened_exposure(self):
        for failed_write in range(1, 6):
            with self.subTest(failed_write=failed_write):
                controls = ControlSequence(1000, 4000, 123)
                self.assertEqual(controls.set("vblank", 152, ({}, {failed_write: -121})),
                                 -121)
                self.assertEqual(controls.maximum, 4048)
                self.assertEqual(controls.current, {"vblank": 1000,
                                                   "exposure": 3200, "gain": 123})
                self.assertEqual(controls.pending["exposure"], 3200)
                self.assertEqual(len(controls.updates), 2)
                self.assertEqual(controls.updates[0][2][1:4],
                                 [(0x0340, 2, 4072), (0x0202, 2, 3200), (0x0204, 2, 123)])
                self.assertEqual(controls.set("gain", 456), 0)
                self.assertEqual(controls.updates[-1][2][1:4],
                                 [(0x0340, 2, 4072), (0x0202, 2, 3200), (0x0204, 2, 456)])

    def test_range_dependency_updates_before_the_suspended_return(self):
        control = body("imx766_set_ctrl")
        dependency = re.search(r"if \(ctrl->id == V4L2_CID_VBLANK\) \{ "
                               r"vblank = ctrl->val; "
                               r"ret = __v4l2_ctrl_modify_range\(imx766->exp_ctrl, "
                               r"IMX766_EXPOSURE_MIN, (.*?), IMX766_EXPOSURE_STEP, "
                               r"IMX766_EXPOSURE_DEFAULT\); if \(ret\) goto out; \}",
                               control)
        self.assertIsNotNone(dependency)
        self.assertLess(dependency.end(), control.index("pm_runtime_get_if_in_use("))
        for blanking in range(mode_value("vblank_min"), mode_value("vblank_max") + 1):
            maximum = number(dependency[1], **{"ctrl->val": blanking,
                                              "imx766->cur_mode->height": 3072})
            self.assertEqual(maximum, 3072 + blanking - 24)
            self.assertLessEqual(number("IMX766_EXPOSURE_DEFAULT"), maximum)
        self.assertNotRegex(C_SOURCE, r"imx766->vblank\b")

    def test_rejected_vblank_is_not_reused_by_exposure_or_gain(self):
        for committed, rejected in ((152, 1000), (1000, 152), (152, 62463)):
            with self.subTest(committed=committed, rejected=rejected):
                controls = ControlSequence(blanking=committed)
                self.assertEqual(controls.set("vblank", rejected, ({4: -5},)), -5)
                self.assertEqual(controls.current["vblank"], committed)
                self.assertEqual(controls.pending["vblank"], rejected)
                for name, value, gain in (("exposure", 2000, 123), ("gain", 100, 100)):
                    self.assertEqual(controls.set(name, value), 0)
                    self.assertEqual(controls.updates[-1][2][1:4],
                                     [(0x0340, 2, 3072 + committed),
                                      (0x0202, 2, 2000), (0x0204, 2, gain)])

    def test_only_positive_pm_results_acquire_a_reference(self):
        control = body("imx766_set_ctrl")
        guard = re.search(r"ret = pm_runtime_get_if_in_use\(imx766->dev\); "
                          r"if \(([^()]+)\) goto out; switch \(ctrl->id\)", control)
        self.assertIsNotNone(guard)
        for result in (-22, -5, 0, 1, 2):
            with self.subTest(result=result):
                self.assertEqual(bool(number(guard[1], ret=result)), result <= 0)
        self.assertEqual(control.count("pm_runtime_get_if_in_use("), 1)
        self.assertEqual(control.count("pm_runtime_put("), 1)
        self.assertIn("pm_runtime_put(imx766->dev); out:", control)
        self.assertTrue(control.endswith("return ret;"))
        self.assertIn("default: ret = -EINVAL;", control)

    def test_failed_vblank_restores_the_previous_exposure_limit(self):
        control = body("imx766_set_ctrl")
        saved = re.search(r"s64 old_exposure_max = ([^;]+);", control)
        self.assertIsNotNone(saved)
        cleanup = re.search(r"out: if \(([^()]+)\) "
                            r"__v4l2_ctrl_modify_range\(imx766->exp_ctrl, "
                            r"IMX766_EXPOSURE_MIN, (.*?), IMX766_EXPOSURE_STEP, "
                            r"IMX766_EXPOSURE_DEFAULT\); return ret;$", control)
        self.assertIsNotNone(cleanup)
        for result, control_id, restore in ((-5, 1, True), (-22, 1, True),
                                            (0, 1, False), (-5, 2, False)):
            actual = number(cleanup[1], **{"ret": result, "ctrl->id": control_id,
                                           "V4L2_CID_VBLANK": 1})
            self.assertEqual(bool(actual), restore)
        for committed, rejected in ((152, 1000), (1000, 152)):
            with self.subTest(committed=committed, rejected=rejected):
                original_maximum = 3072 + committed - 24
                old_maximum = number(saved[1],
                                     **{"imx766->exp_ctrl->maximum": original_maximum})
                restored = number(cleanup[2], old_exposure_max=old_maximum)
                self.assertEqual(restored, original_maximum)
                self.assertNotEqual(restored, 3072 + rejected - 24)

    def test_group_hold_release_and_every_i2c_failure(self):
        _, success = update_registers(1000, 2000, 500)
        for failed_write in range(1, 6):
            with self.subTest(failed_write=failed_write):
                ret, writes = update_registers(1000, 2000, 500, {failed_write: -5})
                self.assertEqual(ret, -5)
                expected = success[:failed_write]
                if 1 < failed_write < 5:
                    expected.append(success[-1])
                self.assertEqual(writes, expected)
        # A cleanup failure must not hide an earlier register-write failure.
        self.assertEqual(update_registers(1000, 2000, 500, {2: -5, 3: -121})[0], -5)

    def test_control_creation_errors_are_checked_before_clustering(self):
        creation = body("imx766_init_controls")
        error = re.search(r"if \(ctrl_hdlr->error\) \{ "
                          r"v4l2_ctrl_handler_free\(ctrl_hdlr\); "
                          r"return ctrl_hdlr->error; \}", creation)
        self.assertIsNotNone(error)
        cluster_call = "v4l2_ctrl_cluster(2, &imx766->exp_ctrl);"
        self.assertIn(cluster_call, creation)
        cluster = creation.index(cluster_call)
        self.assertGreater(cluster, error.end())
        self.assertLess(cluster, creation.index("imx766->sd.ctrl_handler = ctrl_hdlr;"))
        self.assertRegex(C_SOURCE, r"struct\s+\{\s+struct v4l2_ctrl \*exp_ctrl;\s+"
                                   r"struct v4l2_ctrl \*again_ctrl;\s+\};")
        self.assertIn("ctrl_hdlr->lock = &imx766->mutex;", creation)

    def test_cached_controls_replay_before_stream_on_and_abort_on_error(self):
        stream = body("imx766_start_streaming")
        calls = ["imx766_write_regs(imx766, imx766_init_regs,",
                 "imx766_write_regs(imx766, reg_list->regs,",
                 "__v4l2_ctrl_handler_setup(imx766->sd.ctrl_handler)",
                 "imx766_write_reg(imx766, IMX766_REG_MODE_SELECT,"]
        for call in calls:
            self.assertIn(call, stream)
        offsets = [stream.index(call) for call in calls]
        self.assertEqual(offsets, sorted(offsets))
        self.assertIn("ret = __v4l2_ctrl_handler_setup(imx766->sd.ctrl_handler); "
                      "if (ret) return ret;", stream)
        entry = body("imx766_set_stream")
        self.assertLess(entry.index("mutex_lock(&imx766->mutex)"),
                        entry.index("pm_runtime_resume_and_get(imx766->dev)"))
        self.assertIn("ret = imx766_start_streaming(imx766); if (ret) goto err_power_off;",
                      entry)
        self.assertRegex(entry, r"err_power_off: pm_runtime_put\(imx766->dev\); "
                                r"err_unlock: mutex_unlock\(&imx766->mutex\); return ret;")
        self.assertRegex(C_SOURCE, r"imx766_ctrl_ops\s*=\s*\{\s*\.s_ctrl\s*=\s*imx766_set_ctrl,")
        for blanking, exposure, gain in ((1000, 4000, 500), (152, 1600, 0)):
            ret, writes = update_registers(blanking, exposure, gain)
            self.assertEqual(ret, 0)
            self.assertEqual(writes[1:4], [(0x0340, 2, 3072 + blanking),
                                          (0x0202, 2, exposure), (0x0204, 2, gain)])


class IMX766StreamTests(unittest.TestCase):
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
        self.assertEqual(events, ["lock", "resume", "init", "mode", "controls",
                                  "delay", "stream_on", "unlock"])
        self.assertEqual(references, 1)

    def test_start_failures_return_the_error_and_release_only_held_references(self):
        success = ["lock", "resume", "init", "mode", "controls", "delay", "stream_on"]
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
