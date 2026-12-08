# SPDX-License-Identifier: GPL-3.0-only
import os
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

# The module is importable both as ``tests.test_volume_osd`` (repository root on
# sys.path) and as ``test_volume_osd`` (tests directory on sys.path).
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_key_controls import load_keyd


def amixer_text(numid, name, maximum, values):
    """Reproduce amixer's real cget/cset layout, including the channel count."""
    return (f"numid={numid},iface=MIXER,name='{name}'\n"
            f"  ; type=INTEGER,access=rw---R--,values=1,min=0,max={maximum},step=0\n"
            f"  : values={values}\n"
            f"  | dBscale-min=-102.00dB,step=1.00dB,mute=0\n")


def resolve_amixer_control(selector, controls):
    """Resolve the requested ALSA identity against the currently registered card."""
    if selector.startswith("numid="):
        numid = int(selector.removeprefix("numid="))
        return numid if numid in controls else None
    prefix = "iface=MIXER,name='"
    if not selector.startswith(prefix) or not selector.endswith("'"):
        raise ValueError(selector)
    name = selector[len(prefix):-1]
    return next((i for i, (current, _) in controls.items() if current == name), None)


class VolumeParserTests(unittest.TestCase):
    def setUp(self):
        self.keyd = load_keyd()

    def test_amixer_level_ignores_the_channel_count_in_the_type_line(self):
        text = amixer_text(1, "SPK Digital PCM Volume", 913, 640)
        self.assertIn("values=1,min", text)
        self.assertEqual(self.keyd["parse_amixer_values"](text), 640)

    def test_amixer_level_reads_the_first_stereo_value(self):
        text = ("numid=2,iface=MIXER,name='Master Playback Volume'\n"
                "  ; type=INTEGER,access=rw---R--,values=2,min=0,max=63,step=0\n"
                "  : values=63,63\n"
                "  | dBscale-min=-94.50dB,step=1.50dB,mute=0\n")
        self.assertEqual(self.keyd["parse_amixer_values"](text), 63)

    def test_amixer_level_requires_the_dedicated_value_line(self):
        text = "  ; type=INTEGER,access=rw---R--,values=1,min=0,max=913,step=0\n"
        self.assertIsNone(self.keyd["parse_amixer_values"](text))

    def test_wpctl_level_and_mute_readback(self):
        cases = (
            ("Volume: 0.55\n", 55),
            ("Volume: 0.555\n", 56),
            ("Volume: 1.00\n", 100),
            ("Volume: 1.50\n", 100),
            ("Volume: 0.00 [MUTED]\n", 0),
            ("Volume: 0.55 [MUTED]\n", 0),
            ("no default sink\n", None),
            ("Volume: unknown\n", None),
            ("", None),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self.keyd["parse_wpctl_volume"](text), expected)

    def test_amixer_percentage_is_relative_to_the_board_safe_gain(self):
        safe = dict(self.keyd["SAFE_ALSA_CONTROLS"])
        self.assertEqual(self.keyd["scale_volume"](safe["SPK Digital PCM Volume"],
                                                    safe["SPK Digital PCM Volume"], 5),
                         safe["SPK Digital PCM Volume"])

    def test_board_software_mixer_preserves_ucm_hardware_limits(self):
        root = Path(__file__).resolve().parents[1]
        config = (root / "nura_pmaports/audio/51-psyche-soft-mixer.conf").read_text()
        self.assertIn('device.name = "alsa_card.platform-sound"', config)
        self.assertIn("api.alsa.soft-mixer = true", config)
        build = (root / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn('"$root/nura_pmaports/audio/51-psyche-soft-mixer.conf"', build)
        self.assertIn('"$rootfs/etc/wireplumber/wireplumber.conf.d/51-psyche-soft-mixer.conf"', build)


class VolumeFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.keyd = load_keyd()
        self.session = self.keyd["DesktopSession"](
            "desktop", 1000, 1000, (1000,), "/var/empty",
            Path("/run/user/1000"), "wayland-0")
        self.keyd["find_wayland_session"] = lambda: self.session
        self.keyd["shutil"] = types.SimpleNamespace(which=lambda name: f"/usr/bin/{name}")
        self.calls = []
        self.executions = []
        self.feedback = []
        self.keyd["subprocess"] = types.SimpleNamespace(
            run=lambda *args, **kwargs: self.fail("unexpected external command"),
            DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
            TimeoutExpired=subprocess.TimeoutExpired)
        self.keyd["show_volume_osd"] = lambda session, percent: (
            self.feedback.append((session, percent)) or True)
        self.volume = self.keyd["VolumeController"](5)

    def record(self, arguments, kwargs):
        self.calls.append(arguments)
        self.executions.append(kwargs)

    def pipewire_audio(self, readback="Volume: 0.55", set_ok=True, get_ok=True):
        def run(arguments, **kwargs):
            self.record(arguments, kwargs)
            if arguments[1] == "set-volume":
                ok, output = set_ok, ""
            else:
                self.assertEqual(arguments[1], "get-volume")
                ok, output = get_ok, readback
            return subprocess.CompletedProcess(arguments, 0 if ok else 1, output, "")

        self.keyd["subprocess"].run = run

    def alsa_audio(self, values=(100, 80), set_ok=True, readable=True, reported=None):
        self.keyd["find_wayland_session"] = lambda: None
        self.keyd["shutil"] = types.SimpleNamespace(
            which=lambda name: None if name == "wpctl" else f"/usr/bin/{name}")
        controls = [name for name, _ in self.keyd["SAFE_ALSA_CONTROLS"]]
        self.raw_values = list(values)

        def run(arguments, **kwargs):
            self.record(arguments, kwargs)
            action = arguments[3]
            code = 0
            if action == "controls":
                output = "\n".join(
                    f"numid={i},iface=MIXER,name='{name}'"
                    for i, name in enumerate(controls, 1))
            else:
                table = {i: (name, self.raw_values[i - 1])
                         for i, name in enumerate(controls, 1)}
                index = resolve_amixer_control(arguments[4], table) - 1
                if action == "cset":
                    code = 0 if set_ok else 1
                    if set_ok:
                        self.raw_values[index] = int(arguments[5])
                actual = self.raw_values[index] if reported is None or action == "cget" else reported
                output = amixer_text(index + 1, controls[index], 913, actual)
                if action == "cset" and not readable:
                    output = ""
            return subprocess.CompletedProcess(arguments, code, output, "")

        self.keyd["subprocess"] = types.SimpleNamespace(
            run=run, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
            TimeoutExpired=subprocess.TimeoutExpired)

    def test_pipewire_reports_sink_readback(self):
        self.pipewire_audio()
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(self.calls, [
            ["/usr/bin/wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", "5%+"],
            ["/usr/bin/wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"],
        ])
        self.assertEqual(self.feedback, [(self.session, 55)])

    def test_pipewire_decrease_uses_the_down_direction(self):
        self.pipewire_audio()
        self.assertTrue(self.volume.adjust(-1))
        self.assertEqual(self.calls[0], [
            "/usr/bin/wpctl", "set-volume", "-l", "1.0",
            "@DEFAULT_AUDIO_SINK@", "5%-",
        ])
        self.assertEqual(self.feedback, [(self.session, 55)])

    def test_pipewire_uses_desktop_credentials_and_runtime(self):
        self.pipewire_audio()
        self.assertTrue(self.volume.adjust(1))
        for kwargs in self.executions:
            self.assertEqual(kwargs["env"]["XDG_RUNTIME_DIR"], str(self.session.runtime_dir))
            self.assertEqual(kwargs["env"]["LC_ALL"], "C")
            self.assertEqual(kwargs["user"], self.session.uid)
            self.assertEqual(kwargs["group"], self.session.gid)
            self.assertEqual(kwargs["extra_groups"], self.session.groups)

    def test_console_pipewire_uses_the_root_system_runtime(self):
        self.keyd["find_wayland_session"] = lambda: None
        saved = os.environ.pop("XDG_RUNTIME_DIR", None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, "XDG_RUNTIME_DIR", saved)
        self.pipewire_audio()
        self.assertTrue(self.volume.adjust(1))
        self.assertTrue(self.executions)
        for kwargs in self.executions:
            self.assertEqual(kwargs["env"]["XDG_RUNTIME_DIR"], "/run/user/0")
            self.assertEqual(kwargs["env"]["LC_ALL"], "C")
            self.assertNotIn("user", kwargs)
            self.assertNotIn("group", kwargs)

    def test_console_mode_has_no_osd_but_keeps_alsa(self):
        self.keyd["find_wayland_session"] = lambda: None
        self.alsa_audio((640, 549))
        self.assertTrue(self.volume.adjust(-1))
        self.assertEqual(self.raw_values, [607, 511])
        self.assertEqual(self.feedback, [])

    def test_muted_pipewire_reports_muted_osd(self):
        self.pipewire_audio("Volume: 0.55 [MUTED]")
        self.assertTrue(self.volume.adjust(-1))
        self.assertEqual(self.feedback, [(self.session, 0)])

    def test_pipewire_read_failure_does_not_adjust_alsa_or_reuse_old_level(self):
        self.pipewire_audio()
        self.assertTrue(self.volume.adjust(1))
        self.pipewire_audio(get_ok=False)
        self.volume._alsa = lambda: self.fail("successful PipeWire write must not fall back")
        self.assertTrue(self.volume.adjust(-1))
        self.assertEqual(self.feedback, [(self.session, 55)])

    def test_malformed_pipewire_readback_does_not_invent_a_percentage(self):
        self.pipewire_audio("no default sink")
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(self.feedback, [])

    def test_alsa_reports_readback_relative_to_capped_gains(self):
        self.alsa_audio((640, 549))
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(self.raw_values, [673, 577])
        self.assertEqual(self.volume.percent, 100)
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(self.raw_values, [673, 577])
        self.assertEqual(self.volume.percent, 100)
        self.assertEqual(self.feedback, [])

    def test_console_alsa_zero_and_repeat_readback(self):
        self.alsa_audio((10, 10))
        self.assertTrue(self.volume.adjust(-1))
        self.assertEqual(self.raw_values, [0, 0])
        self.assertEqual(self.volume.percent, 0)
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(self.volume.percent, 5)
        self.assertEqual(self.feedback, [])

    def test_alsa_refreshes_control_ids_after_reenumeration(self):
        self.alsa_audio()
        self.assertTrue(self.volume.adjust(1))
        controls = {
            1: ("SPK Analog PCM Volume", 10),
            2: ("RCV Analog PCM Volume", 4),
            3: ("SPK Digital PCM Volume", 300),
            4: ("RCV Digital PCM Volume", 250),
        }
        writes = []

        def run(arguments, **kwargs):
            action = arguments[3]
            if action == "controls":
                output = "\n".join(f"numid={i},iface=MIXER,name='{name}'"
                                   for i, (name, _) in controls.items())
            else:
                numid = resolve_amixer_control(arguments[4], controls)
                name, actual = controls[numid]
                if action == "cset":
                    actual = int(arguments[5])
                    writes.append((numid, name, actual))
                    controls[numid] = (name, actual)
                output = amixer_text(numid, name, 913, actual)
            return subprocess.CompletedProcess(arguments, 0, output, "")

        self.keyd["subprocess"].run = run
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(writes, [(4, "RCV Digital PCM Volume", 204),
                                  (3, "SPK Digital PCM Volume", 333),
                                  (4, "RCV Digital PCM Volume", 237)])

    def test_alsa_keeps_per_control_limits_across_inflight_reenumeration(self):
        for rebuild_after in ("controls", "cget"):
            with self.subTest(rebuild_after=rebuild_after):
                self.alsa_audio()
                controls = {1: ("SPK Digital PCM Volume", 640),
                            2: ("RCV Digital PCM Volume", 549)}
                writes = []
                rebuilt = False

                def run(arguments, **kwargs):
                    nonlocal controls, rebuilt
                    action = arguments[3]
                    if action == "controls":
                        output = "\n".join(f"numid={i},iface=MIXER,name='{name}'"
                                           for i, (name, _) in controls.items())
                    else:
                        numid = resolve_amixer_control(arguments[4], controls)
                        name, actual = controls[numid]
                        if action == "cset":
                            actual = int(arguments[5])
                            controls[numid] = (name, actual)
                            writes.append((name, actual))
                        output = amixer_text(numid, name, 913, actual)
                    if action == rebuild_after and not rebuilt:
                        controls = {1: controls[2], 2: controls[1]}
                        rebuilt = True
                    return subprocess.CompletedProcess(arguments, 0, output, "")

                self.keyd["subprocess"].run = run
                self.assertTrue(self.volume.adjust(1))
                self.assertEqual(writes, [("RCV Digital PCM Volume", 544),
                                          ("SPK Digital PCM Volume", 673),
                                          ("RCV Digital PCM Volume", 577)])

    def test_alsa_does_not_write_reused_id_after_read_and_recovers_next_press(self):
        self.alsa_audio()
        controls = {1: ("SPK Digital PCM Volume", 640),
                    2: ("RCV Digital PCM Volume", 549)}
        removed = False
        writes = []

        def run(arguments, **kwargs):
            nonlocal removed
            action = arguments[3]
            if action == "controls":
                output = "\n".join(f"numid={i},iface=MIXER,name='{name}'"
                                   for i, (name, _) in controls.items())
            else:
                numid = resolve_amixer_control(arguments[4], controls)
                if numid is None:
                    return subprocess.CompletedProcess(arguments, 1, "", "")
                name, actual = controls[numid]
                if action == "cset":
                    actual = int(arguments[5])
                    controls[numid] = (name, actual)
                    writes.append((name, actual))
                output = amixer_text(numid, name, 913, actual)
                if action == "cget" and not removed:
                    controls[1] = ("SPK Analog PCM Volume", 10)
                    removed = True
            return subprocess.CompletedProcess(arguments, 0, output, "")

        self.keyd["subprocess"].run = run
        self.assertFalse(self.volume.adjust(1))
        self.assertIsNone(self.volume.percent)
        self.assertEqual(writes, [("RCV Digital PCM Volume", 544),
                                  ("RCV Digital PCM Volume", 0)])
        controls[3] = ("SPK Digital PCM Volume", 300)
        writes.clear()
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(writes, [("SPK Digital PCM Volume", 129),
                                  ("RCV Digital PCM Volume", 33)])

    def test_alsa_skips_removed_controls_even_when_old_ids_are_reused(self):
        self.alsa_audio()
        self.assertTrue(self.volume.adjust(1))

        def run(arguments, **kwargs):
            self.assertEqual(arguments[3], "controls",
                             "must not access a removed control through its old numid")
            output = ("numid=1,iface=MIXER,name='SPK Analog PCM Volume'\n"
                      "numid=2,iface=MIXER,name='RCV Analog PCM Volume'\n")
            return subprocess.CompletedProcess(arguments, 0, output, "")

        self.keyd["subprocess"].run = run
        self.assertFalse(self.volume.adjust(1))
        self.assertIsNone(self.volume.percent)

    def test_failed_alsa_write_produces_no_success_feedback(self):
        self.alsa_audio(set_ok=False)
        self.assertFalse(self.volume.adjust(1))
        self.assertEqual(self.feedback, [])
        self.assertIsNone(self.volume.percent)

    def test_alsa_mismatched_write_readback_fails_and_mutes(self):
        self.alsa_audio(reported=0)
        self.assertFalse(self.volume.adjust(1))
        self.assertEqual(self.raw_values, [0, 0])
        self.assertIsNone(self.volume.percent)
        self.assertEqual(self.feedback, [])

    def test_alsa_missing_readback_does_not_invent_a_percentage(self):
        self.alsa_audio(readable=False)
        self.volume.percent = 42
        self.assertFalse(self.volume.adjust(1))
        self.assertEqual(self.raw_values, [0, 0])
        self.assertEqual(self.feedback, [])
        self.assertIsNone(self.volume.percent)

    def test_pipewire_failure_falls_back_and_reports_alsa_level(self):
        self.alsa_audio((10, 10))
        alsa_run = self.keyd["subprocess"].run
        self.keyd["shutil"] = types.SimpleNamespace(which=lambda name: f"/usr/bin/{name}")

        def run(arguments, **kwargs):
            if arguments[0].endswith("/wpctl"):
                return subprocess.CompletedProcess(arguments, 1, "", "")
            return alsa_run(arguments, **kwargs)

        self.keyd["subprocess"].run = run
        self.assertTrue(self.volume.adjust(-1))
        self.assertEqual(self.volume.percent, 0)
        self.assertEqual(self.feedback, [])

    def test_desktop_pipewire_failure_never_adjusts_hardware_or_reports_its_scale(self):
        self.pipewire_audio(set_ok=False)
        self.volume._alsa = lambda: self.fail("desktop volume must use the desktop server")
        self.assertFalse(self.volume.adjust(-1))
        self.assertFalse(self.volume.adjust(1))
        self.assertEqual(self.feedback, [])

    def test_missing_wpctl_in_a_desktop_does_not_adjust_hardware(self):
        self.keyd["shutil"] = types.SimpleNamespace(which=lambda name: None)
        self.volume._alsa = lambda: self.fail("missing wpctl must not change hardware gain")
        self.assertFalse(self.volume.adjust(1))
        self.assertEqual(self.feedback, [])

    def test_console_audio_still_works_without_a_desktop(self):
        self.keyd["find_wayland_session"] = lambda: None
        self.alsa_audio()
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(self.feedback, [])

    def test_missing_osd_service_does_not_fail_or_repeat_audio_writes(self):
        self.pipewire_audio()
        self.keyd["show_volume_osd"] = lambda session, percent: (
            self.feedback.append((session, percent)) or False)
        self.assertTrue(self.volume.adjust(1))
        self.assertTrue(self.volume.adjust(-1))
        self.assertEqual(len(self.feedback), 1)
        self.assertEqual(sum(c[1] == "set-volume" for c in self.calls), 2)

    def test_osd_recovers_after_failure_backoff(self):
        self.pipewire_audio()
        self.keyd["show_volume_osd"] = lambda session, percent: False
        self.assertTrue(self.volume.adjust(1))
        deadline = self.volume.osd_retry_after
        self.keyd["time"] = types.SimpleNamespace(monotonic=lambda: deadline + 1)
        self.keyd["show_volume_osd"] = lambda session, percent: (
            self.feedback.append((session, percent)) or True)
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(self.feedback, [(self.session, 55)])


class DesktopOsdTransportTests(unittest.TestCase):
    def setUp(self):
        self.keyd = load_keyd()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.proc = self.root / "proc"
        self.proc.mkdir()
        self.session = self.keyd["DesktopSession"](
            "desktop", os.getuid(), os.getgid(), (os.getgid(),), "/var/empty",
            self.runtime, "wayland-1")

    def process(self, pid, display="wayland-1",
                address="unix:path=/tmp/example-bus", runtime=None):
        process = self.proc / str(pid)
        process.mkdir()
        (process / "comm").write_text("plasmashell\n")
        (process / "environ").write_bytes(
            f"XDG_RUNTIME_DIR={runtime or self.runtime}\0WAYLAND_DISPLAY={display}\0"
            f"DBUS_SESSION_BUS_ADDRESS={address}\0".encode())

    def test_finds_dbus_run_session_bus_from_matching_plasma_process(self):
        self.process(10, display="wayland-0", address="unix:path=/tmp/other-bus")
        self.process(20)
        self.assertEqual(self.keyd["find_session_bus"](self.session, self.proc),
                         "unix:path=/tmp/example-bus")

    def test_does_not_use_bus_from_another_wayland_session(self):
        self.process(10, display="wayland-0")
        self.assertIsNone(self.keyd["find_session_bus"](self.session, self.proc))

    def test_does_not_use_bus_from_another_runtime_directory(self):
        self.process(10, runtime=self.root / "other-runtime")
        self.assertIsNone(self.keyd["find_session_bus"](self.session, self.proc))

    def test_accepts_owned_standard_bus_socket(self):
        channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(channel.close)
        channel.bind(str(self.runtime / "bus"))
        self.assertEqual(self.keyd["find_session_bus"](self.session, self.proc),
                         f"unix:path={self.runtime}/bus")

    def test_session_specific_bus_takes_precedence_over_standard_socket(self):
        channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(channel.close)
        channel.bind(str(self.runtime / "bus"))
        self.process(10)
        self.assertEqual(self.keyd["find_session_bus"](self.session, self.proc),
                         "unix:path=/tmp/example-bus")

    def test_osd_uses_plasma_dbus_interface_and_bounded_timeout(self):
        self.keyd["shutil"] = types.SimpleNamespace(which=lambda name: f"/usr/bin/{name}")
        self.keyd["find_session_bus"] = lambda session: "unix:path=/tmp/example-bus"
        calls = []
        self.keyd["run_desktop_command"] = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or (True, ""))
        self.assertTrue(self.keyd["show_volume_osd"](self.session, 45))
        args, kwargs = calls[0]
        self.assertEqual(args[0], self.session)
        self.assertIn("--type=method_call", args[1])
        self.assertIn("--reply-timeout=300", args[1])
        self.assertIn("--dest=org.kde.plasmashell", args[1])
        self.assertEqual(args[1][-3:], ["/org/kde/osdService",
                         "org.kde.osdService.volumeChanged", "int32:45"])
        self.assertEqual(kwargs["bus_address"], "unix:path=/tmp/example-bus")
        self.assertLessEqual(kwargs["timeout"], 0.5)

    def test_osd_clamps_percent_to_the_interface_range(self):
        self.keyd["shutil"] = types.SimpleNamespace(which=lambda name: f"/usr/bin/{name}")
        self.keyd["find_session_bus"] = lambda session: "unix:path=/tmp/example-bus"
        calls = []
        self.keyd["run_desktop_command"] = lambda *args, **kwargs: (
            calls.append(args[1]) or (True, ""))
        self.keyd["show_volume_osd"](self.session, 130)
        self.keyd["show_volume_osd"](self.session, -7)
        self.assertEqual(calls[0][-1], "int32:100")
        self.assertEqual(calls[1][-1], "int32:0")

    def test_osd_without_a_bus_is_a_soft_failure(self):
        self.keyd["shutil"] = types.SimpleNamespace(which=lambda name: f"/usr/bin/{name}")
        self.keyd["find_session_bus"] = lambda session: None
        self.assertFalse(self.keyd["show_volume_osd"](self.session, 45))

    def test_osd_without_dbus_send_is_a_soft_failure(self):
        self.keyd["shutil"] = types.SimpleNamespace(which=lambda name: None)
        self.keyd["subprocess"] = types.SimpleNamespace(
            run=lambda *args, **kwargs: self.fail("no external command expected"),
            DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
            TimeoutExpired=subprocess.TimeoutExpired)
        self.assertFalse(self.keyd["show_volume_osd"](self.session, 45))

    def test_bus_command_drops_privileges_and_does_not_inherit_root_bus(self):
        calls = []

        def run(arguments, **kwargs):
            calls.append(kwargs)
            return subprocess.CompletedProcess(arguments, 0, "", "")

        self.keyd["subprocess"] = types.SimpleNamespace(
            run=run, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
            TimeoutExpired=subprocess.TimeoutExpired)
        self.assertTrue(self.keyd["run_desktop_command"](
            self.session, ["dbus-send"], bus_address="unix:path=/tmp/example-bus",
            timeout=0.5)[0])
        self.assertEqual(calls[0]["user"], self.session.uid)
        self.assertEqual(calls[0]["group"], self.session.gid)
        self.assertEqual(calls[0]["env"]["DBUS_SESSION_BUS_ADDRESS"],
                         "unix:path=/tmp/example-bus")
        self.assertEqual(calls[0]["env"]["XDG_RUNTIME_DIR"], str(self.runtime))
        self.assertEqual(calls[0]["env"]["LC_ALL"], "C")

    def test_success_output_does_not_include_diagnostic_stderr(self):
        self.keyd["subprocess"] = types.SimpleNamespace(
            run=lambda *args, **kwargs: subprocess.CompletedProcess(
                args, 0, "method return\n", "optional service unavailable\n"),
            DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
            TimeoutExpired=subprocess.TimeoutExpired)
        self.assertEqual(self.keyd["run_desktop_command"](
            self.session, ["dbus-send"]), (True, "method return"))

    def test_osd_timeout_is_a_best_effort_failure(self):
        self.keyd["shutil"] = types.SimpleNamespace(which=lambda name: f"/usr/bin/{name}")
        self.keyd["find_session_bus"] = lambda session: "unix:path=/tmp/example-bus"

        def run(arguments, **kwargs):
            raise subprocess.TimeoutExpired(arguments, kwargs["timeout"])

        self.keyd["subprocess"] = types.SimpleNamespace(
            run=run, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
            TimeoutExpired=subprocess.TimeoutExpired)
        self.assertFalse(self.keyd["show_volume_osd"](self.session, 45))


if __name__ == "__main__":
    unittest.main()
