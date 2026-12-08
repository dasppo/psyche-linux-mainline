# SPDX-License-Identifier: GPL-3.0-only
"""Compile actual TDM callbacks and inject failures around shared clock ownership."""
import ctypes
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

PATCH = Path(__file__).resolve().parents[1] / "kernel/patches/0001-asoc-qcom-sm8250-add-tertiary-tdm.patch"


def postimage(text):
    return "\n".join(line[1:] for line in text.splitlines()
                     if line.startswith(("+", " ")) and not line.startswith("+++"))


def callback(source, name):
    match = re.search(r"static (?:int|void) " + name + r"\([^{}]+\)\n\{", source)
    if not match:
        raise AssertionError(f"Missing complete callback: {name}")
    depth = 1
    for end in range(match.end(), len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return source[match.start():end + 1]
    raise AssertionError(f"Unclosed callback: {name}")


STUBS = r"""
#include <assert.h>
#include <errno.h>
#include <limits.h>
#include <pthread.h>
#include <stdbool.h>
#include <string.h>
#define ENOTSUPP 524
#define TERTIARY_TDM_RX_0 1
#define TERTIARY_TDM_TX_0 2
#define Q6AFE_LPASS_CLK_ID_TER_TDM_IBIT 7
#define CS35L41_CLKID_SCLK 8
#define SNDRV_PCM_STREAM_PLAYBACK 0
#define SND_SOC_CLOCK_IN 1
#define SND_SOC_DAIFMT_BC_FC 1
#define SND_SOC_DAIFMT_NB_NF 2
#define SND_SOC_DAIFMT_DSP_A 4
struct mutex { pthread_mutex_t real; bool held; };
struct sm8250_snd_data { @FIELDS@ };
struct snd_soc_component { int index; };
struct snd_soc_dai { int id; struct snd_soc_component *component; };
struct snd_soc_pcm_runtime {
    void *card, *dev;
    struct snd_soc_dai *cpu;
    struct snd_soc_dai codecs[2];
};
struct snd_pcm_substream { struct snd_soc_pcm_runtime *rtd; };
static struct sm8250_snd_data data;
static struct snd_soc_component components[2] = {{0}, {1}};
static struct snd_soc_dai cpus[3] = {{1, NULL}, {2, NULL}, {3, NULL}};
static struct snd_soc_pcm_runtime runtimes[3];
static struct snd_pcm_substream streams[3];
static int faults[200], events[2048], count, enabled, errors, common_stops;
static bool initialized;
#define dev_err(dev, ...) ((void)(dev), errors++)
#define snd_soc_substream_to_rtd(sub) ((sub)->rtd)
#define snd_soc_card_get_drvdata(card) ((struct sm8250_snd_data *)(card))
#define snd_soc_rtd_to_cpu(rtd, index) ((void)(index), (rtd)->cpu)
#define for_each_rtd_codec_dais(rtd, j, dai) \
    for ((j) = 0; (j) < 2 && ((dai) = &(rtd)->codecs[j]); (j)++)
static void mutex_init(struct mutex *lock)
{
    assert(!pthread_mutex_init(&lock->real, NULL)); lock->held = false;
}
static void mutex_lock(struct mutex *lock)
{
    assert(!pthread_mutex_lock(&lock->real)); assert(!lock->held); lock->held = true;
}
static void mutex_unlock(struct mutex *lock)
{
    assert(lock->held); lock->held = false; assert(!pthread_mutex_unlock(&lock->real));
}
static int record(int stage)
{
    assert(data.tert_tdm_lock.held);
    assert(count < 2048);
    events[count++] = stage;
    return faults[stage];
}
static int snd_soc_dai_set_sysclk(struct snd_soc_dai *dai, int id, int rate, int dir)
{
    int ret;
    if (!dai->component) {
        assert(id == Q6AFE_LPASS_CLK_ID_TER_TDM_IBIT);
        assert(dir == SNDRV_PCM_STREAM_PLAYBACK);
        assert(rate == 0 || rate == 1536000);
        ret = record(rate ? 10 : 11);
        if (!ret) enabled = !!rate;
        return ret;
    }
    assert(id == 0 && rate == 1536000 && dir == SND_SOC_CLOCK_IN);
    return record(102 + dai->component->index * 10);
}
static int snd_soc_component_set_sysclk(struct snd_soc_component *component,
                                       int id, int source, int rate, int dir)
{
    assert(id == CS35L41_CLKID_SCLK && source == 0);
    assert(rate == 1536000 && dir == SND_SOC_CLOCK_IN);
    return record(101 + component->index * 10);
}
static int snd_soc_dai_set_fmt(struct snd_soc_dai *dai, unsigned int fmt)
{
    assert(fmt == (SND_SOC_DAIFMT_BC_FC | SND_SOC_DAIFMT_NB_NF | SND_SOC_DAIFMT_DSP_A));
    return record(100 + dai->component->index * 10);
}
static int qcom_snd_sdw_startup(struct snd_pcm_substream *sub)
{
    (void)sub;
    /* TDM currently returns zero; nonzero faults exercise defensive unwind. */
    return record(190);
}
static void qcom_snd_sdw_shutdown(struct snd_pcm_substream *sub)
{ (void)sub; __sync_fetch_and_add(&common_stops, 1); }
"""
WRAPPERS = r"""
void reset(unsigned int initial_count)
{
    struct sm8250_snd_data *local = &data;
    int i;
    if (initialized) assert(!pthread_mutex_destroy(&data.tert_tdm_lock.real));
    memset(&data, 0, sizeof(data));
    @INITIALIZE_LOCK@
    initialized = true;
    data.tert_tdm_clk_count = initial_count;
    memset(faults, 0, sizeof(faults));
    count = errors = common_stops = 0; enabled = !!initial_count;
    for (i = 0; i < 3; i++) {
        runtimes[i].card = &data; runtimes[i].dev = NULL; runtimes[i].cpu = &cpus[i];
        runtimes[i].codecs[0] = (struct snd_soc_dai){10, &components[0]};
        runtimes[i].codecs[1] = (struct snd_soc_dai){11, &components[1]};
        streams[i].rtd = &runtimes[i];
    }
}
int start(int stream) { return sm8250_tdm_startup(&streams[stream]); }
void stop(int stream) { sm8250_snd_shutdown(&streams[stream]); }
void fault(int stage, int error) { faults[stage] = error; }
unsigned int state(int field)
{
    switch (field) {
    case 0: return data.tert_tdm_clk_count;
    case 1: return enabled;
    case 2: return errors;
    case 3: return data.tert_tdm_lock.held;
    case 4: return count;
    case 5: return common_stops;
    default: return UINT_MAX;
    }
}
int event(int index) { return events[index]; }
struct thread_arg { int stream, result; };
static void *start_thread(void *opaque)
{
    struct thread_arg *arg = opaque;
    arg->result = start(arg->stream);
    return NULL;
}
int parallel_starts(void)
{
    pthread_t threads[16];
    struct thread_arg args[16];
    int i;
    for (i = 0; i < 16; i++) {
        args[i] = (struct thread_arg){i % 2, 0};
        assert(!pthread_create(&threads[i], NULL, start_thread, &args[i]));
    }
    for (i = 0; i < 16; i++) assert(!pthread_join(threads[i], NULL));
    for (i = 0; i < 16; i++) if (args[i].result) return args[i].result;
    return 0;
}
"""


def harness(source):
    fields = re.search(r"unsigned int tert_tdm_clk_count;\n\s*struct mutex tert_tdm_lock;", source)
    initialization = re.search(r"mutex_init\(&data->tert_tdm_lock\);", source)
    rate = re.search(r"#define TDM_BCLK_RATE\s+\d+", source)
    if not all((fields, initialization, rate)):
        raise AssertionError("Missing counter, initialized mutex, or clock definition")
    if not re.search(r"case TERTIARY_TDM_RX_0:\n\s*case TERTIARY_TDM_TX_0:\n"
                     r"\s*return sm8250_tdm_startup\(substream\);", source):
        raise AssertionError("Both TDM directions must return the startup helper result")
    return (rate.group() + "\n" + STUBS.replace("@FIELDS@", fields.group())
            + callback(source, "sm8250_tdm_startup")
            + callback(source, "sm8250_snd_shutdown")
            + WRAPPERS.replace("@INITIALIZE_LOCK@", initialization.group().replace("data->", "local->")))


class TdmStartupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("cc")
        if not compiler:
            raise RuntimeError("A host C compiler is required for TDM fault tests")
        temporary = tempfile.TemporaryDirectory(prefix="tdm-startup-")
        cls.addClassCleanup(temporary.cleanup)
        source = Path(temporary.name) / "tdm.c"
        source.write_text(harness(postimage(PATCH.read_text())))
        library = source.with_suffix(".so")
        subprocess.run([compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-shared",
                        "-fPIC", "-pthread", str(source), "-o", str(library)],
                       check=True, capture_output=True, text=True)
        cls.lib = ctypes.CDLL(str(library))
        for name, count in (("start", 1), ("stop", 1), ("fault", 2),
                            ("state", 1), ("event", 1), ("parallel_starts", 0)):
            method = getattr(cls.lib, name)
            method.argtypes = [ctypes.c_int] * count
            method.restype = ctypes.c_int
        cls.lib.state.restype = ctypes.c_uint
        cls.lib.reset.argtypes = [ctypes.c_uint]
        cls.lib.reset.restype = cls.lib.stop.restype = cls.lib.fault.restype = None

    def setUp(self):
        self.lib.reset(0)

    def events(self):
        self.assertEqual(self.lib.state(3), 0, "TDM mutex remains held")
        return [self.lib.event(i) for i in range(self.lib.state(4))]

    def test_first_stream_acquires_and_last_releases_clock(self):
        self.assertEqual(self.lib.start(0), 0)
        self.assertEqual(self.lib.state(0), 1)
        self.assertEqual(self.events(), [10, 100, 101, 102, 110, 111, 112, 190])
        self.lib.stop(0)
        self.assertEqual((self.lib.state(0), self.lib.state(1)), (0, 0))
        self.assertEqual(self.events()[-1], 11)
        self.assertEqual(self.lib.state(5), 1)

    def test_both_directions_share_one_clock(self):
        self.assertEqual(self.lib.start(0), 0)
        self.assertEqual(self.lib.start(1), 0)
        self.assertEqual(self.lib.state(0), 2)
        self.lib.stop(0)
        self.assertEqual((self.lib.state(0), self.lib.state(1)), (1, 1))
        self.lib.stop(1)
        self.assertEqual((self.lib.state(0), self.lib.state(1)), (0, 0))
        self.assertEqual(self.events().count(10), 1)
        self.assertEqual(self.events().count(11), 1)

    def test_cpu_clock_failure_is_propagated_without_count_or_codec_changes(self):
        for error in (-5, -524):
            with self.subTest(error=error):
                self.lib.reset(0)
                self.lib.fault(10, error)
                self.assertEqual(self.lib.start(0), error)
                self.assertEqual((self.lib.state(0), self.lib.state(1)), (0, 0))
                self.assertEqual(self.events(), [10])

    def test_each_codec_failure_unwinds_first_clock(self):
        stages = [10, 100, 101, 102, 110, 111, 112]
        for stage in stages[1:]:
            with self.subTest(stage=stage):
                self.lib.reset(0)
                self.lib.fault(stage, -22)
                self.assertEqual(self.lib.start(0), -22)
                self.assertEqual((self.lib.state(0), self.lib.state(1)), (0, 0))
                self.assertEqual(self.events(), stages[:stages.index(stage) + 1] + [11])

    def test_additional_stream_failure_preserves_active_clock(self):
        for stage in (100, 101, 102, 110, 111, 112, 190):
            with self.subTest(stage=stage):
                self.lib.reset(0)
                self.assertEqual(self.lib.start(0), 0)
                self.lib.fault(stage, -5)
                self.assertEqual(self.lib.start(1), -5)
                self.assertEqual((self.lib.state(0), self.lib.state(1)), (1, 1))
                self.assertNotIn(11, self.events())
                self.lib.stop(0)
                self.assertEqual((self.lib.state(0), self.lib.state(1)), (0, 0))

    def test_unsupported_codec_operations_remain_accepted(self):
        for stage in (100, 101, 102, 110, 111, 112):
            self.lib.fault(stage, -524)
        self.assertEqual(self.lib.start(0), 0)
        self.assertEqual((self.lib.state(0), self.lib.state(1)), (1, 1))
        self.assertEqual(self.events()[-1], 190)

    def test_common_startup_fault_defensively_unwinds_clock(self):
        self.lib.fault(190, -12)
        self.assertEqual(self.lib.start(0), -12)
        self.assertEqual((self.lib.state(0), self.lib.state(1)), (0, 0))
        self.assertEqual(self.events()[-2:], [190, 11])

    def test_rollback_failure_retains_original_error_and_reports_clock_failure(self):
        self.lib.fault(111, -22)
        self.lib.fault(11, -5)
        self.assertEqual(self.lib.start(0), -22)
        self.assertEqual((self.lib.state(0), self.lib.state(1), self.lib.state(2)), (0, 1, 1))
        self.assertEqual(self.events()[-1], 11)

    def test_failed_start_can_retry_without_phantom_reference(self):
        self.lib.fault(112, -5)
        self.assertEqual(self.lib.start(0), -5)
        self.lib.fault(112, 0)
        self.assertEqual(self.lib.start(1), 0)
        self.lib.stop(1)
        self.assertEqual(self.events().count(10), 2)
        self.assertEqual(self.events().count(11), 2)
        self.assertEqual(self.lib.state(0), 0)

    def test_zero_reference_shutdown_does_not_underflow(self):
        self.lib.stop(0)
        self.lib.stop(1)
        self.assertEqual(self.lib.state(0), 0)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.lib.state(5), 2)

    def test_counter_overflow_rejects_start_without_touching_clock(self):
        self.lib.reset(2**32 - 1)
        self.assertEqual(self.lib.start(0), -75)
        self.assertEqual(self.lib.state(0), 2**32 - 1)
        self.assertEqual(self.events(), [])

    def test_shutdown_clock_failure_is_reported_without_negative_reference(self):
        self.assertEqual(self.lib.start(0), 0)
        self.lib.fault(11, -5)
        self.lib.stop(0)
        self.assertEqual((self.lib.state(0), self.lib.state(1), self.lib.state(2)), (0, 1, 1))
        self.lib.stop(0)
        self.assertEqual(self.events().count(11), 1)

    def test_non_tdm_shutdown_does_not_consume_tdm_reference(self):
        self.assertEqual(self.lib.start(0), 0)
        self.lib.stop(2)
        self.assertEqual((self.lib.state(0), self.lib.state(1)), (1, 1))
        self.assertNotIn(11, self.events())
        self.assertEqual(self.lib.state(5), 1)

    def test_concurrent_starts_commit_one_reference_each(self):
        self.assertEqual(self.lib.parallel_starts(), 0)
        self.assertEqual(self.lib.state(0), 16)
        for index in range(16):
            self.lib.stop(index % 2)
        self.assertEqual((self.lib.state(0), self.lib.state(1)), (0, 0))
        self.assertEqual(self.events().count(10), 1)
        self.assertEqual(self.events().count(11), 1)


if __name__ == "__main__":
    unittest.main()
