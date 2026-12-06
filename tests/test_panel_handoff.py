# SPDX-License-Identifier: GPL-3.0-only
"""Check panel handoff with source audits and a synthetic host C event fixture."""

import ctypes
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from audit_mainline_dtb import SOC, Tree, audit_display_handoff
from stage_mainline_kernel import PATCHES

SOURCE = (ROOT / "kernel/drivers/panel-xiaomi-psyche-csot-l3a.c").read_text()
DTS = (ROOT / "kernel/dts/sm8250-xiaomi-psyche.dts").read_text()


def source_block(pattern):
    """Extract a complete C block; compile driver code, not a Python model."""
    source = re.sub(r"/\*.*?\*/|//[^\n]*", "", SOURCE, flags=re.S)
    match = re.search(pattern + r"\s*\{", source, re.M)
    if match is None:
        raise AssertionError(f"Missing source block: {pattern}")
    depth = 1
    for end in range(match.end(), len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return source[match.start():end + 1]
    raise AssertionError(f"Unclosed source block: {pattern}")


def c_function(name):
    return source_block(r"^static\s+[^;={}]*\b" + re.escape(name) + r"\s*\([^;{}]*\)")


def body(name):
    source = c_function(name).split("{", 1)[1][:-1]
    return re.sub(r"\s+", " ", source).strip()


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

    def test_power_is_available_only_after_successful_preparation(self):
        prepare = body("csot_l3a_prepare")
        self.assertLess(prepare.index("ctx->powered = false;"),
                        prepare.index("regulator_bulk_enable"))
        self.assertLess(prepare.index("ctx->backlight_ready = false;"),
                        prepare.index("regulator_bulk_enable"))
        self.assertGreater(prepare.index("ctx->powered = true;"),
                           prepare.index("mipi_dsi_compression_mode"))
        self.assertGreater(prepare.index("ctx->powered = true;"), prepare.index("msleep(28)"))
        self.assertNotIn("ctx->powered = true;", prepare.split("err_disable:")[1])
        self.assertEqual(SOURCE.count("ctx->powered = true;"), 1)

    def test_callbacks_and_synchronization_are_initialized_before_backlight(self):
        for callback in ("enable", "disable", "unprepare"):
            self.assertRegex(SOURCE, rf"\.{callback}\s*=\s*csot_l3a_{callback},")
        probe = body("csot_l3a_probe")
        for initializer in ("mutex_init(&ctx->lifecycle_lock)",
                            "mutex_init(&ctx->lock)", "spin_lock_init",
                            "INIT_DELAYED_WORK"):
            self.assertLess(probe.index(initializer),
                            probe.index("csot_l3a_create_backlight"))


# The fixture supplies kernel/DSI boundaries and a deterministic workqueue clock.
# Panel state, retry policy and event filtering come only from extracted C code.
HOST_TYPES = r"""
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint64_t u64;
struct mutex { bool held; };
typedef struct { bool held; } spinlock_t;
struct device { int unused; };
struct gpio_desc { int unused; };
struct regulator_bulk_data { int unused; };
struct drm_connector { int unused; };
struct drm_dsc_config { int unused; };
struct drm_dsc_picture_parameter_set { int unused; };
struct mipi_dsi_device {
    struct device dev;
    unsigned long mode_flags;
    void *data;
};
struct backlight_device { struct mipi_dsi_device *data; int brightness, blank; };
struct drm_panel { struct backlight_device *backlight; bool prepared; };
struct work_struct { void (*fn)(struct work_struct *); };
struct delayed_work { struct work_struct work; bool pending; unsigned long due; };
struct mipi_dsi_multi_context { struct mipi_dsi_device *dsi; int accum_err; };
struct mipi_dsi_frame_transfer { u64 epoch, sequence; int status; };
#define container_of(p, type, member) ((type *)((char *)(p) - offsetof(type, member)))
#define to_delayed_work(p) container_of(p, struct delayed_work, work)
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define MIPI_DSI_MODE_LPM 1UL
#define MIPI_DSI_DCS_POWER_MODE_SLEEP 0x10
#define MIPI_DSI_DCS_POWER_MODE_DISPLAY 0x04
#define msecs_to_jiffies(ms) ((unsigned long)(ms))
#define time_before(a, b) ((long)((a) - (b)) < 0)
#define time_after_eq(a, b) (!time_before(a, b))
#define max(a, b) ((a) > (b) ? (a) : (b))
static unsigned long jiffies;
"""

HOST_STUBS = r"""
static struct csot_l3a_panel ctx;
static struct mipi_dsi_device dsi;
static struct backlight_device bl;
static const struct regulator_bulk_data csot_l3a_supplies[3];
static struct {
    int irq_depth, spin_depth, reads, work_runs, restore_failures;
    int power_ret, power_mode, register_ret, on_ret, zero_ret, read_hook;
    int hardware_brightness;
    unsigned long slept;
    bool subscribed;
    void (*notify)(void *, const struct mipi_dsi_frame_transfer *);
    void *data;
    char failure[160];
    struct { const char *kind; unsigned long time; int value; } log[4096];
    unsigned int count;
} env;
static void csot_l3a_backlight_work(struct work_struct *);
static int csot_l3a_bl_update_status(struct backlight_device *);
static void check(bool ok, const char *message)
{
    if (!ok && !env.failure[0])
        snprintf(env.failure, sizeof(env.failure), "%s", message);
}
static void record(const char *kind, int value)
{
    check(env.count < ARRAY_SIZE(env.log), "event log overflow");
    if (env.count < ARRAY_SIZE(env.log)) {
        env.log[env.count].kind = kind;
        env.log[env.count].time = jiffies;
        env.log[env.count++].value = value;
    }
}
static void may_sleep(void)
{
    check(!env.irq_depth && !env.spin_depth, "sleepable operation in IRQ/spinlock context");
}
static void mutex_lock(struct mutex *lock)
{
    may_sleep();
    check(!lock->held, "recursive panel/lifecycle mutex acquisition");
    lock->held = true;
}
static void mutex_unlock(struct mutex *lock)
{
    check(lock->held, "unbalanced mutex release");
    lock->held = false;
}
static void host_spin_lock(spinlock_t *lock)
{
    check(!lock->held, "recursive spinlock acquisition");
    lock->held = true;
    env.spin_depth++;
}
static void host_spin_unlock(spinlock_t *lock)
{
    check(lock->held, "unbalanced spinlock release");
    lock->held = false;
    env.spin_depth--;
}
#define spin_lock_irqsave(lock, flags) do { (flags) = 0; host_spin_lock(lock); } while (0)
#define spin_unlock_irqrestore(lock, flags) do { (void)(flags); host_spin_unlock(lock); } while (0)
static bool schedule_delayed_work(struct delayed_work *work, unsigned long delay)
{
    if (work->pending)
        return false;
    work->pending = true;
    work->due = jiffies + delay;
    return true;
}
static bool mod_delayed_work(void *queue, struct delayed_work *work, unsigned long delay)
{
    bool pending = work->pending;
    work->pending = true;
    work->due = jiffies + delay;
    return pending;
}
#define system_wq NULL
static void emit(u64 epoch, u64 sequence, int status)
{
    struct mipi_dsi_frame_transfer event = { epoch, sequence, status };
    env.irq_depth++;
    if (env.notify)
        env.notify(env.data, &event);
    env.irq_depth--;
}
static int mipi_dsi_register_frame_transfer(struct mipi_dsi_device *dev,
        void (*notify)(void *, const struct mipi_dsi_frame_transfer *), void *data, u64 epoch)
{
    may_sleep();
    check(!ctx.lock.held && !env.spin_depth, "register called with panel/frame lock");
    check(!env.subscribed, "duplicate live subscription");
    record("subscribe", 0);
    env.notify = notify;
    env.data = data;
    if (!env.register_ret)
        env.subscribed = true;
    return env.register_ret;
}
static void mipi_dsi_unregister_frame_transfer(struct mipi_dsi_device *dev, u64 epoch)
{
    may_sleep();
    check(!ctx.lock.held && !env.spin_depth, "unregister called with panel/frame lock");
    check(!ctx.frame_active && !ctx.backlight_ready, "subscription not invalidated before unregister");
    record("unsubscribe", 0);
    /* Emulate an IRQ already in flight when synchronous unregister starts. */
    emit(epoch, ctx.frame.sequence + 1, 0);
    env.subscribed = false;
}
static void cancel_delayed_work_sync(struct delayed_work *work)
{
    may_sleep();
    check(!ctx.lock.held && !env.spin_depth, "cancel work called with panel/frame lock");
    check(!ctx.frame_active && !ctx.backlight_ready, "work cancelled before invalidation");
    check(!env.subscribed, "work cancelled before producer drained");
    record("cancel", 0);
    work->pending = false;
}
static void msleep(unsigned int ms)
{
    may_sleep();
    env.slept += ms;
    jiffies += ms;
}
static void usleep_range(unsigned int lower, unsigned int upper) { msleep(lower / 1000); }
static void log_message(struct device *dev, const char *format, ...) {}
#define dev_info log_message
#define dev_warn log_message
#define dev_err log_message
#define dev_warn_ratelimited log_message
#define dev_err_ratelimited log_message
static void *mipi_dsi_get_drvdata(struct mipi_dsi_device *dev) { return dev->data; }
static void *bl_get_data(struct backlight_device *backlight) { return backlight->data; }
static int backlight_get_brightness(struct backlight_device *backlight)
{
    return backlight->blank ? 0 : backlight->brightness;
}
static int backlight_update_status(struct backlight_device *backlight)
{
    check(!ctx.lock.held && !env.spin_depth, "backlight core called with panel/frame lock");
    return csot_l3a_bl_update_status(backlight);
}
static int mipi_dsi_dcs_set_display_brightness_large(struct mipi_dsi_device *dev, u16 value)
{
    may_sleep();
    record("brightness", value);
    /* A failed write may have partially reached hardware. */
    env.hardware_brightness = value;
    if (value && env.restore_failures) {
        env.restore_failures--;
        return -EIO;
    }
    return value ? 0 : env.zero_ret;
}
static int mipi_dsi_dcs_set_display_on(struct mipi_dsi_device *dev)
{
    may_sleep();
    record("display-on", 0);
    return env.on_ret;
}
static int mipi_dsi_dcs_set_display_off(struct mipi_dsi_device *dev)
{
    may_sleep();
    record("display-off", 0);
    return 0;
}
static int mipi_dsi_dcs_get_power_mode(struct mipi_dsi_device *dev, u8 *pwr)
{
    may_sleep();
    check(dev->mode_flags & MIPI_DSI_MODE_LPM, "power read not in LPM");
    record("power-read", env.power_mode);
    env.reads++;
    int hook = env.read_hook;
    env.read_hook = 0;
    if (hook == 1 || hook == 2)
        emit(ctx.enable_epoch, ctx.frame.sequence + 1, -EIO);
    if (hook == 2 || hook == 3)
        emit(ctx.enable_epoch, ctx.frame.sequence + 1, 0);
    *pwr = env.power_mode;
    return env.power_ret;
}
static void mipi_dsi_dcs_set_display_off_multi(struct mipi_dsi_multi_context *multi)
{
    multi->accum_err = mipi_dsi_dcs_set_display_off(multi->dsi);
}
static void mipi_dsi_msleep(struct mipi_dsi_multi_context *multi, unsigned int ms) { msleep(ms); }
static void mipi_dsi_dcs_enter_sleep_mode_multi(struct mipi_dsi_multi_context *multi)
{
    may_sleep(); record("sleep", 0);
}
static void gpiod_set_value_cansleep(struct gpio_desc *gpio, int value)
{
    may_sleep(); record("reset", value);
}
static int regulator_bulk_enable(unsigned int count, struct regulator_bulk_data *supplies)
{
    may_sleep(); record("power-on", 0); return 0;
}
static int regulator_bulk_disable(unsigned int count, struct regulator_bulk_data *supplies)
{
    may_sleep(); record("power-off", 0); return 0;
}
static int csot_l3a_get_vrefresh(struct csot_l3a_panel *panel) { return 60; }
static int csot_l3a_on(struct csot_l3a_panel *panel, int refresh) { return 0; }
static void drm_dsc_pps_payload_pack(struct drm_dsc_picture_parameter_set *pps,
        struct drm_dsc_config *config) {}
static int mipi_dsi_picture_parameter_set(struct mipi_dsi_device *dev,
        struct drm_dsc_picture_parameter_set *pps) { may_sleep(); return 0; }
static int mipi_dsi_compression_mode(struct mipi_dsi_device *dev, bool enabled) { may_sleep(); return 0; }
static int mipi_dsi_detach(struct mipi_dsi_device *dev)
{
    may_sleep();
    check(!env.subscribed && !ctx.backlight_work.pending, "detach before draining notification/work");
    record("detach", 0); return 0;
}
static void drm_panel_remove(struct drm_panel *panel) { record("remove", 0); }
"""

HOST_API = r"""
void host_reset(unsigned long start)
{
    memset(&ctx, 0, sizeof(ctx));
    memset(&dsi, 0, sizeof(dsi));
    memset(&bl, 0, sizeof(bl));
    memset(&env, 0, sizeof(env));
    jiffies = start;
    ctx.dsi = &dsi;
    dsi.data = &ctx;
    ctx.panel.backlight = &bl;
    ctx.panel.prepared = ctx.powered = true;
    ctx.backlight_work.work.fn = csot_l3a_backlight_work;
    bl.data = &dsi;
    bl.brightness = 2048;
    env.power_mode = 0x14;
}
int host_enable(void) { return csot_l3a_enable(&ctx.panel); }
int host_disable(void) { return csot_l3a_disable(&ctx.panel); }
int host_prepare(void)
{
    ctx.panel.prepared = false;
    int ret = csot_l3a_prepare(&ctx.panel);
    if (!ret) ctx.panel.prepared = true;
    return ret;
}
int host_unprepare(void)
{
    int ret = csot_l3a_unprepare(&ctx.panel);
    ctx.panel.prepared = false;
    return ret;
}
void host_remove(void) { csot_l3a_remove(&dsi); }
void host_cancel(void) { csot_l3a_cancel_backlight(&ctx); }
int host_update(void) { return csot_l3a_bl_update_status(&bl); }
void host_event(u64 epoch, u64 sequence, int status) { emit(epoch, sequence, status); }
void host_advance(unsigned long target)
{
    check(!time_before(target, jiffies), "clock moved backwards");
    unsigned int budget = 1000;
    while (ctx.backlight_work.pending && time_after_eq(target, ctx.backlight_work.due)) {
        check(budget > 0, "workqueue did not become idle");
        if (!budget--) break;
        jiffies = ctx.backlight_work.due;
        ctx.backlight_work.pending = false;
        env.work_runs++;
        ctx.backlight_work.work.fn(&ctx.backlight_work.work);
    }
    jiffies = target;
}
const char *host_failure(void)
{
    check(!ctx.lock.held && !ctx.lifecycle_lock.held && !env.spin_depth,
          "callback returned with a lock held");
    return env.failure;
}
unsigned int host_log_count(void) { return env.count; }
const char *host_log_kind(unsigned int i) { return env.log[i].kind; }
unsigned long host_log_time(unsigned int i) { return env.log[i].time; }
int host_log_value(unsigned int i) { return env.log[i].value; }
u64 host_get(const char *name)
{
#define GET(key, value) if (!strcmp(name, key)) return (u64)(value)
    GET("now", jiffies); GET("due", ctx.backlight_work.due);
    GET("pending", ctx.backlight_work.pending); GET("ready", ctx.backlight_ready);
    GET("active", ctx.frame_active); GET("powered", ctx.powered);
    GET("prepared", ctx.panel.prepared); GET("epoch", ctx.enable_epoch);
    GET("sequence", ctx.frame.sequence); GET("checked", ctx.checked_sequence);
    GET("attempts", ctx.restore_attempts); GET("deadline", ctx.enable_deadline);
    GET("settle", ctx.settle_deadline); GET("next", ctx.next_restore);
    GET("request", bl.brightness); GET("subscribed", env.subscribed);
    GET("reads", env.reads); GET("work_runs", env.work_runs);
    GET("hardware", env.hardware_brightness); GET("slept", env.slept);
    GET("flags", dsi.mode_flags);
#undef GET
    check(false, "unknown observation"); return 0;
}
void host_set(const char *name, int value)
{
#define SET(key, field) if (!strcmp(name, key)) { field = value; return; }
    SET("power_ret", env.power_ret); SET("power_mode", env.power_mode);
    SET("restore_failures", env.restore_failures); SET("register_ret", env.register_ret);
    SET("on_ret", env.on_ret); SET("zero_ret", env.zero_ret);
    SET("read_hook", env.read_hook); SET("request", bl.brightness); SET("blank", bl.blank);
#undef SET
    check(false, "unknown fixture input");
}
"""


class PanelFrameTransfer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("cc")
        if compiler is None:
            raise unittest.SkipTest("host C compiler required for panel event fixture")
        cls.temp = tempfile.TemporaryDirectory(prefix="panel-handoff-")
        cls.addClassCleanup(cls.temp.cleanup)
        directory = Path(cls.temp.name)
        source = directory / "panel.c"
        functions = ("to_csot_l3a", "csot_l3a_reset", "csot_l3a_read_pwr",
                     "csot_l3a_prepare", "csot_l3a_queue_backlight_locked",
                     "csot_l3a_frame_transfer", "csot_l3a_backlight_work",
                     "csot_l3a_cancel_backlight", "csot_l3a_enable",
                     "csot_l3a_disable", "csot_l3a_unprepare",
                     "csot_l3a_bl_update_status", "csot_l3a_remove")
        source.write_text(HOST_TYPES + source_block(r"^struct csot_l3a_panel") + ";\n"
                          + HOST_STUBS + "\n".join(c_function(name) for name in functions)
                          + HOST_API)
        library = directory / "panel.so"
        result = subprocess.run([compiler, "-std=gnu11", "-shared", "-fPIC", "-Wall", "-Werror",
                                 "-Wno-unused-function", "-Wno-unused-parameter", str(source),
                                 "-o", str(library)], capture_output=True, text=True)
        if result.returncode:
            raise AssertionError("host panel fixture did not compile:\n" + result.stderr)
        cls.host = ctypes.CDLL(str(library))
        for name in ("host_failure", "host_log_kind"):
            getattr(cls.host, name).restype = ctypes.c_char_p
        cls.host.host_get.argtypes = [ctypes.c_char_p]
        cls.host.host_get.restype = ctypes.c_uint64
        cls.host.host_set.argtypes = [ctypes.c_char_p, ctypes.c_int]
        cls.host.host_event.argtypes = [ctypes.c_uint64, ctypes.c_uint64, ctypes.c_int]
        cls.host.host_reset.argtypes = cls.host.host_advance.argtypes = [ctypes.c_ulong]
        cls.host.host_log_time.restype = ctypes.c_ulong

    def setUp(self):
        self.host.host_reset(0)

    def tearDown(self):
        self.assertEqual(self.host.host_failure().decode(), "")

    def get(self, name):
        return self.host.host_get(name.encode())

    def configure(self, **values):
        for name, value in values.items():
            self.host.host_set(name.encode(), value)

    def events(self, kind=None):
        events = [(self.host.host_log_kind(i).decode(), self.host.host_log_time(i),
                   self.host.host_log_value(i)) for i in range(self.host.host_log_count())]
        return [event for event in events if kind is None or event[0] == kind]

    def advance(self, timestamp):
        self.host.host_advance(timestamp)

    def frame(self, sequence=1, status=0, epoch=None):
        self.host.host_event(self.get("epoch") if epoch is None else epoch, sequence, status)

    def enable(self):
        self.assertEqual(self.host.host_enable(), 0)

    def test_enable_subscribes_before_display_on_at_zero_brightness_without_waiting(self):
        self.enable()
        events = self.events()
        kinds = [event[0] for event in events]
        self.assertLess(kinds.index("subscribe"), kinds.index("display-on"))
        self.assertLess(kinds.index("brightness"), kinds.index("display-on"))
        self.assertEqual(self.events("brightness"), [("brightness", 0, 0)])
        self.assertEqual((self.get("now"), self.get("slept"), self.get("ready")), (0, 0, 0))
        self.assertEqual((self.get("request"), self.get("reads")), (2048, 0))
        self.advance(2000)
        self.assertEqual((self.get("ready"), self.get("reads"), self.get("work_runs")), (0, 0, 0))

    def test_stale_epoch_zero_and_nonincreasing_sequences_cannot_start_work(self):
        self.enable()
        self.frame(epoch=self.get("epoch") + 1)
        self.assertEqual((self.get("sequence"), self.get("pending")), (0, 0))
        self.frame(sequence=0)
        self.assertEqual((self.get("sequence"), self.get("pending")), (0, 0))
        self.frame(sequence=4, status=-5)
        self.frame(sequence=3)
        self.frame(sequence=4)
        self.advance(100)
        self.assertEqual((self.get("sequence"), self.get("reads"), self.get("pending")), (4, 0, 0))
        self.frame(sequence=5)
        self.frame(sequence=4, status=-5)
        self.advance(149)
        self.assertEqual(self.get("reads"), 0)
        self.advance(150)
        self.assertEqual((self.get("ready"), self.get("reads")), (1, 1))

    def test_only_zero_status_qualifies_as_a_complete_transfer(self):
        for status in (-5, -110, 1):
            with self.subTest(status=status):
                self.host.host_reset(0)
                self.enable()
                self.frame(status=status)
                self.advance(500)
                self.assertEqual((self.get("reads"), self.get("ready")), (0, 0))
                self.frame(sequence=2)
                self.advance(550)
                self.assertEqual(self.get("ready"), 1)
                self.assertEqual(self.host.host_failure().decode(), "")

    def test_irq_callback_never_performs_sleepable_work_or_dsi_io(self):
        self.enable()
        before = self.events()
        self.frame(status=-5)
        self.frame(sequence=2)
        self.assertEqual(self.events(), before)
        self.assertEqual(self.get("slept"), 0)
        self.advance(50)
        self.assertEqual(self.get("ready"), 1)

    def test_continuous_frames_do_not_postpone_the_first_50ms_settle(self):
        self.enable()
        self.frame()
        for now in range(1, 50):
            self.advance(now)
            self.frame(sequence=now + 1)
            self.assertEqual(self.get("due"), 50)
        self.assertEqual(self.get("reads"), 0)
        self.advance(50)
        self.assertEqual(self.events("power-read"), [("power-read", 50, 0x14)])
        self.assertEqual(self.events("brightness")[-1], ("brightness", 50, 2048))

    def test_power_read_requires_success_and_both_sleep_out_and_display_on(self):
        for ret in (0, -5, -61, 1):
            for power in range(256):
                with self.subTest(ret=ret, power=power):
                    self.host.host_reset(0)
                    self.configure(power_ret=ret, power_mode=power)
                    self.enable()
                    self.frame()
                    self.advance(50)
                    ready = ret == 0 and power & 0x14 == 0x14
                    self.assertEqual(bool(self.get("ready")), ready)
                    self.assertEqual(self.get("hardware"), 2048 if ready else 0)
                    self.assertEqual(self.events("display-off"), [])
                    self.assertEqual(self.get("flags"), 0)
                    self.assertEqual(self.host.host_failure().decode(), "")

    def test_active_retries_stop_after_three_checks_and_preserve_te(self):
        self.configure(power_ret=-5)
        self.enable()
        self.frame()
        self.advance(1000)
        self.assertEqual([event[1] for event in self.events("power-read")], [50, 300, 550])
        self.assertEqual((self.get("ready"), self.get("attempts"), self.get("pending")), (0, 3, 0))
        self.assertEqual(self.events("display-off"), [])
        self.configure(power_ret=0)
        self.advance(2000)
        self.assertEqual(self.get("reads"), 3)
        self.frame(sequence=1)
        self.advance(2100)
        self.assertEqual(self.get("reads"), 3)
        self.frame(sequence=2)
        self.advance(2100)
        self.assertEqual((self.get("ready"), self.get("reads")), (1, 4))

    def test_one_second_deadline_disables_active_retries(self):
        self.enable()
        self.configure(power_ret=-5)
        self.advance(900)
        self.frame()
        self.advance(1200)
        self.assertEqual([event[1] for event in self.events("power-read")], [950])
        self.assertEqual((self.get("pending"), self.get("ready")), (0, 0))
        self.configure(power_ret=0)
        self.frame(sequence=2)
        self.advance(1200)
        self.assertEqual(self.get("ready"), 1)

    def test_passive_retries_require_new_frames_and_are_throttled_to_250ms(self):
        self.configure(power_ret=-5)
        self.enable()
        self.frame()
        self.advance(550)
        for now in range(551, 1001):
            self.advance(now)
            self.frame(sequence=now)
        self.advance(1100)
        reads = [event[1] for event in self.events("power-read")]
        self.assertEqual(reads, [50, 300, 550, 800, 1050])
        self.assertTrue(all(right - left >= 250 for left, right in zip(reads, reads[1:])))
        self.advance(2000)
        self.assertEqual(self.get("reads"), 5)
        self.assertEqual(self.get("pending"), 0)

    def test_failed_transfer_while_work_is_pending_restarts_settling_on_recovery(self):
        self.enable()
        self.frame()
        self.advance(20)
        self.frame(sequence=2, status=-5)
        self.advance(40)
        self.frame(sequence=3)
        self.advance(89)
        self.assertEqual((self.get("reads"), self.get("ready")), (0, 0))
        self.advance(90)
        self.assertEqual((self.get("reads"), self.get("ready")), (1, 1))

    def test_error_during_power_read_requires_a_later_success_and_fresh_settling(self):
        for hook in (1, 2):
            with self.subTest(hook=hook):
                self.host.host_reset(0)
                self.enable()
                self.configure(read_hook=hook)
                self.frame()
                self.advance(50)
                self.assertEqual((self.get("ready"), self.get("hardware")), (0, 0))
                self.advance(100)
                self.frame(sequence=4)
                self.advance(299)
                self.assertEqual(self.get("ready"), 0)
                self.advance(300)
                self.assertEqual(self.get("ready"), 1)
                self.assertEqual(self.events("display-off"), [])

    def test_successful_frame_during_read_does_not_restart_settling(self):
        self.enable()
        self.configure(read_hook=3)
        self.frame()
        self.advance(50)
        self.assertEqual((self.get("ready"), self.get("reads")), (1, 1))

    def test_failed_brightness_restore_revokes_ready_and_compensates_with_zero(self):
        self.configure(restore_failures=1)
        self.enable()
        self.frame()
        self.advance(50)
        self.assertEqual((self.get("ready"), self.get("hardware")), (0, 0))
        self.assertEqual([event[2] for event in self.events("brightness")], [0, 2048, 0])
        self.assertEqual(self.get("request"), 2048)
        self.advance(299)
        self.assertEqual(self.get("ready"), 0)
        self.advance(300)
        self.assertEqual((self.get("ready"), self.get("hardware")), (1, 2048))
        self.assertEqual(self.events("display-off"), [])

    def test_failed_user_brightness_update_also_revokes_readiness(self):
        self.enable()
        self.frame()
        self.advance(50)
        self.configure(restore_failures=1, request=321)
        self.assertEqual(self.host.host_update(), -5)
        self.assertEqual((self.get("ready"), self.get("hardware"), self.get("request")), (0, 0, 321))
        self.advance(299)
        self.assertEqual(self.get("ready"), 0)
        self.advance(300)
        self.assertEqual((self.get("ready"), self.get("hardware")), (1, 321))

    def test_brightness_core_applies_current_request_and_blanking_without_mutating_it(self):
        self.enable()
        self.configure(request=777)
        self.assertEqual(self.host.host_update(), 0)
        self.assertEqual((self.get("hardware"), self.get("request")), (0, 777))
        self.configure(blank=1)
        self.frame()
        self.advance(50)
        self.assertEqual((self.get("ready"), self.get("hardware"), self.get("request")), (1, 0, 777))
        self.configure(blank=0, request=321)
        self.assertEqual(self.host.host_update(), 0)
        self.assertEqual((self.get("hardware"), self.get("request")), (321, 321))
        self.assertEqual(self.host.host_unprepare(), 0)
        count = len(self.events("brightness"))
        self.assertEqual(self.host.host_update(), 0)
        self.assertEqual(len(self.events("brightness")), count)

    def test_cancel_invalidates_then_drains_subscription_then_work_without_panel_locks(self):
        for ready in (False, True):
            with self.subTest(ready=ready):
                self.host.host_reset(0)
                self.enable()
                self.frame()
                if ready:
                    self.advance(50)
                previous_sequence = self.get("sequence")
                self.host.host_cancel()
                self.assertEqual([event[0] for event in self.events()][-2:], ["unsubscribe", "cancel"])
                self.assertEqual((self.get("active"), self.get("ready"), self.get("pending")), (0, 0, 0))
                self.assertEqual(self.get("sequence"), previous_sequence)
                count = self.get("reads")
                self.frame(sequence=previous_sequence + 2)
                self.advance(1000)
                self.assertEqual(self.get("reads"), count)
                self.assertEqual(self.host.host_failure().decode(), "")

    def test_lifecycle_reenable_rejects_the_old_epoch_and_drains_before_teardown(self):
        self.enable()
        old_epoch = self.get("epoch")
        self.frame()
        self.advance(50)
        self.assertEqual(self.host.host_disable(), 0)
        kinds = [event[0] for event in self.events()]
        self.assertEqual(kinds[kinds.index("unsubscribe"):], ["unsubscribe", "cancel", "display-off", "sleep"])
        self.assertEqual(self.host.host_unprepare(), 0)
        self.assertEqual(self.host.host_enable(), -5)
        self.assertEqual(self.host.host_prepare(), 0)
        self.enable()
        self.assertNotEqual(self.get("epoch"), old_epoch)
        self.frame(sequence=999, epoch=old_epoch)
        self.assertEqual((self.get("sequence"), self.get("ready")), (0, 0))
        self.frame()
        self.advance(self.get("now") + 50)
        self.assertEqual(self.get("ready"), 1)
        self.host.host_remove()
        self.assertEqual([event[0] for event in self.events()][-4:], ["unsubscribe", "cancel", "detach", "remove"])
        self.assertEqual((self.get("active"), self.get("pending"), self.get("subscribed")), (0, 0, 0))

    def test_enable_failures_leave_no_subscription_or_work(self):
        for failure in ("register_ret", "zero_ret", "on_ret"):
            with self.subTest(failure=failure):
                self.host.host_reset(0)
                self.configure(**{failure: -5})
                self.assertEqual(self.host.host_enable(), -5)
                self.assertEqual((self.get("active"), self.get("ready"), self.get("pending"),
                                  self.get("subscribed")), (0, 0, 0, 0))
                if failure != "on_ret":
                    self.assertEqual(self.events("display-on"), [])
                self.assertEqual(self.host.host_failure().decode(), "")

    def test_settling_and_retry_deadlines_survive_jiffies_wrap(self):
        start = ctypes.c_ulong(-100).value
        self.host.host_reset(start)
        self.configure(power_ret=-5)
        self.enable()
        self.frame()
        self.advance(ctypes.c_ulong(start + 550).value)
        self.assertEqual([event[1] for event in self.events("power-read")],
                         [ctypes.c_ulong(start + offset).value for offset in (50, 300, 550)])
        self.assertEqual((self.get("attempts"), self.get("pending")), (3, 0))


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
