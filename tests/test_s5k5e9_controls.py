# SPDX-License-Identifier: GPL-3.0-only
"""Exercise sensor control registration and actual C callbacks with PM/I/O faults."""
import ctypes
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

DRIVER = Path(__file__).resolve().parents[1] / "kernel/drivers/media-i2c/s5k5e9.c"


def declaration(source, start):
    begin = source.index(start)
    end = source.index("\n};", begin) + len("\n};")
    return source[begin:end]


def function(source, name):
    match = re.search(r"static (?:inline )?(?:int|struct s5k5e9 \*)\s*" + name
                      + r"\([^;{}]+\)\n\{", source)
    if not match:
        raise AssertionError(f"Missing complete function: {name}")
    depth = 1
    for end in range(match.end(), len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return source[match.start():end + 1]
    raise AssertionError(f"Unclosed function: {name}")


TYPES = r"""
#include <assert.h>
#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef int64_t s64;
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define container_of(p, t, m) ((t *)((char *)(p) - offsetof(t, m)))
#define MEDIA_BUS_FMT_SGRBG10_1X10 1
#define V4L2_CID_EXPOSURE 1
#define V4L2_CID_ANALOGUE_GAIN 2
#define V4L2_CID_VBLANK 3
#define V4L2_CID_PIXEL_RATE 4
#define V4L2_CID_LINK_FREQ 5
#define V4L2_CID_HBLANK 6
#define V4L2_CTRL_FLAG_READ_ONLY 4
struct v4l2_ctrl_handler { int error; };
struct v4l2_ctrl {
    int id, val, flags;
    int64_t minimum, maximum, step, def;
    struct v4l2_ctrl_handler *handler;
};
struct v4l2_subdev { struct v4l2_ctrl_handler *ctrl_handler; };
struct mutex { int held; };
struct s5k5e9 {
    void *dev;
    struct v4l2_subdev sd;
    struct v4l2_ctrl_handler ctrl_handler;
    struct v4l2_ctrl *exp_ctrl, *again_ctrl, *vblank_ctrl;
    struct v4l2_ctrl *pclk_ctrl, *link_freq_ctrl, *hblank_ctrl;
    const struct s5k5e9_mode *cur_mode;
    struct mutex mutex;
};
static const int s5k5e9_ctrl_ops;
static struct s5k5e9 sensor;
static struct v4l2_ctrl controls[7];
static int ctrl_pm, stream_pm, failure, alloc_failure, references;
static int events[64], count, last_reg, last_value;
static int record(int stage)
{
    events[count++] = stage;
    return stage == failure ? -EIO : 0;
}
static struct v4l2_ctrl *v4l2_ctrl_new_std(struct v4l2_ctrl_handler *handler,
                                         const void *ops, int id, int64_t minimum,
                                         int64_t maximum, int64_t step, int64_t def)
{
    (void)ops;
    if (id == alloc_failure) handler->error = -ENOMEM;
    if (handler->error) return NULL;
    controls[id] = (struct v4l2_ctrl){.id = id, .val = def, .minimum = minimum,
        .maximum = maximum, .step = step, .def = def, .handler = handler};
    return &controls[id];
}
static struct v4l2_ctrl *v4l2_ctrl_new_int_menu(struct v4l2_ctrl_handler *handler,
                                              const void *ops, int id, int max,
                                              int def, const s64 *menu)
{
    (void)menu;
    return v4l2_ctrl_new_std(handler, ops, id, 0, max, 1, def);
}
static void mutex_lock(struct mutex *lock) { assert(!lock->held); lock->held = 1; }
static void mutex_unlock(struct mutex *lock) { assert(lock->held); lock->held = 0; }
static int pm_runtime_get_if_in_use(void *dev)
{
    (void)dev; record(90);
    if (ctrl_pm > 0) references++;
    return ctrl_pm;
}
static int pm_runtime_resume_and_get(void *dev)
{
    (void)dev; record(10);
    if (!stream_pm) references++;
    return stream_pm;
}
static void pm_runtime_put(void *dev) { (void)dev; record(80); references--; }
static void usleep_range(int minimum, int maximum)
{ (void)minimum; (void)maximum; record(30); }
static int __v4l2_ctrl_handler_setup(struct v4l2_ctrl_handler *handler)
{ (void)handler; return record(50); }
"""
IO = r"""
static int s5k5e9_write_regs(struct s5k5e9 *s, const struct s5k5e9_reg *regs, u32 n)
{
    (void)s; (void)n;
    return record(regs == s5k5e9_init_regs ? 20 : 40);
}
static int s5k5e9_write_reg(struct s5k5e9 *s, u16 reg, u32 len, u32 value)
{
    (void)s; (void)len;
    last_reg = reg; last_value = value;
    if (reg == SENSOR_REG_MODE_SELECT) return record(value ? 60 : 70);
    return record(reg == SENSOR_REG_EXP ? 100 : 110);
}
"""
WRAPPERS = r"""
int reset(int control_pm, int streaming_pm, int fail, int allocation)
{
    struct s5k5e9 *s = &sensor;
    memset(s, 0, sizeof(*s));
    memset(controls, 0, sizeof(controls));
    ctrl_pm = control_pm; stream_pm = streaming_pm;
    failure = fail; alloc_failure = allocation;
    references = count = last_reg = last_value = 0;
    s->cur_mode = &supported_mode;
    s->sd.ctrl_handler = &s->ctrl_handler;
    @REGISTER_CONTROLS@
    return s->ctrl_handler.error;
}
int control(int id, int value)
{
    struct v4l2_ctrl ctrl = {.id = id, .val = value, .handler = &sensor.ctrl_handler};
    return s5k5e9_set_ctrl(&ctrl);
}
int stream(int enable) { return s5k5e9_set_stream(&sensor.sd, enable); }
int state(int index)
{
    switch (index) {
    case 0: return references;
    case 1: return sensor.mutex.held;
    case 2: return count;
    case 3: return last_reg;
    case 4: return last_value;
    default: return -1;
    }
}
int event(int index) { return events[index]; }
int control_field(int id, int field)
{
    switch (field) {
    case 0: return controls[id].minimum;
    case 1: return controls[id].maximum;
    case 2: return controls[id].step;
    case 3: return controls[id].def;
    case 4: return controls[id].flags;
    default: return -1;
    }
}
int timing(int address)
{
    unsigned int i;
    for (i = 0; i + 1 < supported_mode.num_regs; i++)
        if (supported_mode.regs[i].address == address &&
            supported_mode.regs[i + 1].address == address + 1)
            return (supported_mode.regs[i].val << 8) | supported_mode.regs[i + 1].val;
    return -1;
}
"""


def harness(source):
    constants = "\n".join(line for line in source.splitlines()
                           if line.startswith("#define SENSOR_"))
    definitions = [declaration(source, start) for start in (
        "struct s5k5e9_reg {", "struct s5k5e9_mode {",
        "static const struct s5k5e9_reg s5k5e9_init_regs[]",
        "static const struct s5k5e9_reg s5k5e9_2592x1944_regs[]",
        "static const struct s5k5e9_mode supported_mode =")]
    registration = source[source.index("\ts->exp_ctrl = v4l2_ctrl_new_std"):
                          source.index("\tif (s->ctrl_handler.error) {")]
    callbacks = "\n".join(function(source, name) for name in
                           ("to_s5k5e9", "s5k5e9_set_ctrl", "s5k5e9_set_stream"))
    return (TYPES + constants + "\n" + "\n".join(definitions)
            + "\nstatic const s64 link_freq[] = { SENSOR_LINK_FREQ };\n" + IO + callbacks
            + WRAPPERS.replace("@REGISTER_CONTROLS@", registration))


class SensorControlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("cc")
        if not compiler:
            raise RuntimeError("A host C compiler is required for sensor fault tests")
        temporary = tempfile.TemporaryDirectory(prefix="sensor-controls-")
        cls.addClassCleanup(temporary.cleanup)
        source = Path(temporary.name) / "controls.c"
        source.write_text(harness(DRIVER.read_text()))
        library = source.with_suffix(".so")
        subprocess.run([compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-shared",
                        "-fPIC", str(source), "-o", str(library)], check=True,
                       capture_output=True, text=True)
        cls.lib = ctypes.CDLL(str(library))
        for name, count in (("reset", 4), ("control", 2), ("stream", 1),
                            ("state", 1), ("event", 1), ("control_field", 2), ("timing", 1)):
            method = getattr(cls.lib, name)
            method.argtypes = [ctypes.c_int] * count
            method.restype = ctypes.c_int

    def reset(self, control_pm=1, streaming_pm=0, failure=0, allocation=0):
        return self.lib.reset(control_pm, streaming_pm, failure, allocation)

    def setUp(self):
        self.assertEqual(self.reset(), 0)

    def events(self):
        self.assertEqual(self.lib.state(1), 0, "sensor mutex remains held")
        return [self.lib.event(i) for i in range(self.lib.state(2))]

    def test_vblank_is_fixed_and_read_only(self):
        self.assertEqual([self.lib.control_field(3, i) for i in range(4)], [86, 86, 1, 86])
        self.assertTrue(self.lib.control_field(3, 4) & 4)

    def test_vblank_matches_programmed_frame_length_and_image_height(self):
        self.assertEqual(self.lib.timing(0x0340), 2030)
        self.assertEqual(self.lib.timing(0x034e), 1944)
        self.assertEqual(self.lib.control_field(3, 3),
                         self.lib.timing(0x0340) - self.lib.timing(0x034e))

    def test_exposure_range_fits_fixed_frame_length(self):
        self.assertEqual(self.lib.control_field(1, 0), 4)
        self.assertEqual(self.lib.control_field(1, 1), self.lib.timing(0x0340) - 16)
        self.assertEqual(self.lib.control_field(1, 3), 768)

    def test_vblank_allocation_failure_does_not_dereference_null(self):
        self.assertEqual(self.reset(allocation=3), -12)
        self.assertEqual(self.events(), [])

    def test_inactive_or_failed_runtime_get_never_writes_or_puts(self):
        for result in (0, -5, -22):
            with self.subTest(result=result):
                self.reset(control_pm=result)
                self.assertEqual(self.lib.control(1, 100), result)
                self.assertEqual(self.lib.state(0), 0)
                self.assertEqual(self.events(), [90])

    def test_active_controls_write_and_release_one_reference(self):
        for control, address, stage in ((1, 0x0202, 100), (2, 0x0204, 110)):
            with self.subTest(control=control):
                self.reset()
                self.assertEqual(self.lib.control(control, 100), 0)
                self.assertEqual(self.lib.state(0), 0)
                self.assertEqual((self.lib.state(3), self.lib.state(4)), (address, 100))
                self.assertEqual(self.events(), [90, stage, 80])

    def test_control_io_failure_releases_reference(self):
        self.reset(failure=100)
        self.assertEqual(self.lib.control(1, 100), -5)
        self.assertEqual(self.lib.state(0), 0)
        self.assertEqual(self.events(), [90, 100, 80])

    def test_invalid_control_releases_reference_without_io(self):
        self.assertEqual(self.lib.control(999, 0), -22)
        self.assertEqual(self.lib.state(0), 0)
        self.assertEqual(self.events(), [90, 80])

    def test_stream_on_and_off_balance_reference(self):
        self.assertEqual(self.lib.stream(1), 0)
        self.assertEqual(self.lib.state(0), 1)
        self.assertEqual(self.lib.stream(0), 0)
        self.assertEqual(self.lib.state(0), 0)
        self.assertEqual(self.events(), [10, 20, 30, 40, 50, 60, 70, 80])

    def test_stream_runtime_resume_failure_does_not_write_or_put(self):
        self.reset(streaming_pm=-5)
        self.assertEqual(self.lib.stream(1), -5)
        self.assertEqual(self.lib.state(0), 0)
        self.assertEqual(self.events(), [10])

    def test_each_stream_start_failure_unwinds_reference(self):
        stages = [10, 20, 30, 40, 50, 60]
        for failure in (20, 40, 50, 60):
            with self.subTest(failure=failure):
                self.reset(failure=failure)
                self.assertEqual(self.lib.stream(1), -5)
                self.assertEqual(self.lib.state(0), 0)
                self.assertEqual(self.events(), stages[:stages.index(failure) + 1] + [80])

    def test_standby_write_error_is_returned_after_reference_release(self):
        self.reset(failure=70)
        self.assertEqual(self.lib.stream(1), 0)
        self.assertEqual(self.lib.stream(0), -5)
        self.assertEqual(self.lib.state(0), 0)
        self.assertEqual(self.events(), [10, 20, 30, 40, 50, 60, 70, 80])


if __name__ == "__main__":
    unittest.main()
