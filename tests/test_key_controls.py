# SPDX-License-Identifier: GPL-3.0-only
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
KEYD = ROOT / "shared/rootfs/usr/local/sbin/psyche-keyd"


def load_keyd():
    import sys
    import types

    name = "psyche_keyd_test"
    module = types.ModuleType(name)
    module.__file__ = str(KEYD)
    sys.modules[name] = module
    exec(compile(KEYD.read_text(), str(KEYD), "exec"), module.__dict__)
    return module.__dict__


def default_runlevel_services(build):
    """Return the service names the build script enables in the default runlevel."""
    for line in build.splitlines():
        line = line.strip()
        if not line.startswith("for s in ") or 'enable_svc default "$s"' not in line:
            continue
        names = line[len("for s in "):].split(";", 1)[0]
        return names.split()
    raise AssertionError("the build script has no default runlevel service loop")


class HardwareKeyContract(unittest.TestCase):
    def test_three_keys_are_wired_and_wake_the_system(self):
        dts = (ROOT / "kernel/dts/sm8250-xiaomi-psyche.dts").read_text()
        self.assertEqual(dts.count("wakeup-source;"), 2)
        self.assertIn("linux,code = <KEY_VOLUMEUP>;", dts)
        self.assertIn("linux,code = <KEY_VOLUMEDOWN>;", dts)
        self.assertIn("linux,code = <KEY_POWER>;", dts)
        self.assertIn("vol_up_n: vol-up-n-state", dts)
        self.assertIn("pinctrl-0 = <&vol_up_n>;", dts)

    def test_key_daemon_duration_and_volume_safety(self):
        keyd = load_keyd()
        self.assertEqual(keyd["classify_power"](1.999, 2000), "short")
        self.assertEqual(keyd["classify_power"](2.000, 2000), "long")
        self.assertEqual(keyd["scale_volume"](673, 673, 5), 673)
        self.assertEqual(keyd["scale_volume"](0, 673, -5), 0)
        self.assertLessEqual(keyd["scale_volume"](600, 673, 5), 673)
        self.assertEqual(keyd["parse_amixer_values"](": values=673,673"), 673)
        self.assertEqual(keyd["parse_amixer_control_id"](
            "numid=1,iface=MIXER,name='SPK Digital PCM Volume'",
            "SPK Digital PCM Volume"), 1)
        config = keyd["parse_config"](
            "long_press_ms=2500\nvolume_step_percent=4\n"
            "power_long_command=/sbin/poweroff\n"
            "session_lock_enabled=0\nsession_lock_command=\n"
            "mode_switch_command=/sbin/mode-switch\n"
        )
        self.assertEqual(config["long_press_ms"], 2500)
        self.assertEqual(config["volume_step_percent"], 4)
        self.assertFalse(config["session_lock_enabled"])
        self.assertEqual(config["mode_switch_command"], "/sbin/mode-switch")

    def test_mode_switch_gesture_order_and_timing(self):
        keyd = load_keyd()
        gesture_type = keyd["ModeSwitchGesture"]
        up = keyd["KEY_VOLUMEUP"]
        down = keyd["KEY_VOLUMEDOWN"]

        gesture = gesture_type()
        for now in (0.0, 1.0, 2.0):
            self.assertEqual(gesture.volume_press(up, now), "progress")
        for now in (3.0, 4.0):
            self.assertEqual(gesture.volume_press(down, now), "progress")
        self.assertEqual(gesture.volume_press(down, 5.0), "armed")
        self.assertTrue(gesture.consume_power(8.0))

        gesture = gesture_type()
        gesture.volume_press(up, 0.0)
        self.assertEqual(gesture.volume_press(up, 1.001), "progress")
        self.assertEqual(gesture.position, 1)

        gesture = gesture_type()
        gesture.volume_press(up, 0.0)
        self.assertEqual(gesture.volume_press(down, 1.0), "reset")
        self.assertEqual(gesture.position, 0)

    def test_backlight_toggle_restores_the_saved_brightness(self):
        keyd = load_keyd()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "backlight"
            device = root / "panel0"
            device.mkdir(parents=True)
            brightness = device / "brightness"
            brightness.write_text("2048\n")
            backlight = keyd["BacklightController"](root)
            self.assertEqual(backlight.toggle(), "off")
            self.assertEqual(brightness.read_text(), "0\n")
            self.assertEqual(backlight.toggle(), "on")
            self.assertEqual(brightness.read_text(), "2048\n")

    def test_backlight_wake_recovers_from_an_externally_zeroed_panel(self):
        keyd = load_keyd()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "backlight"
            device = root / "panel0"
            device.mkdir(parents=True)
            brightness = device / "brightness"
            maximum = device / "max_brightness"
            brightness.write_text("0\n")
            maximum.write_text("2048\n")
            backlight = keyd["BacklightController"](root)
            self.assertEqual(backlight.wake(), "on")
            self.assertEqual(brightness.read_text(), "1024\n")

    def test_backlight_minimum_applies_only_below_the_nonzero_floor(self):
        keyd = load_keyd()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            device = root / "panel0"
            device.mkdir()
            (device / "max_brightness").write_text("4095\n")
            brightness = device / "brightness"
            backlight = keyd["BacklightController"](root, minimum=20)
            for value, expected in ((0, 0), (1, 20), (19, 20), (20, 20),
                                    (21, 21), (656, 656), (4095, 4095)):
                with self.subTest(value=value):
                    brightness.write_text(f"{value}\n")
                    backlight.enforce_minimum(device)
                    self.assertEqual(int(brightness.read_text()), expected)
            (device / "max_brightness").write_text("10\n")
            brightness.write_text("1\n")
            backlight.enforce_minimum(device)
            self.assertEqual(brightness.read_text(), "10\n")

    def test_backlight_floor_preserves_power_blanking_and_saved_toggle(self):
        keyd = load_keyd()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            device = root / "panel0"
            device.mkdir()
            (device / "max_brightness").write_text("4095\n")
            (device / "bl_power").write_text("4\n")
            brightness = device / "brightness"
            brightness.write_text("1\n")
            backlight = keyd["BacklightController"](root, minimum=20)
            backlight.enforce_minimum(device)
            self.assertEqual(brightness.read_text(), "20\n")
            self.assertEqual((device / "bl_power").read_text(), "4\n")
            self.assertEqual(backlight.toggle(), "off")
            backlight.enforce_minimum(device)
            self.assertEqual(brightness.read_text(), "0\n")
            self.assertEqual(backlight.toggle(), "on")
            self.assertEqual(brightness.read_text(), "20\n")

    def test_backlight_sysfs_monitor_applies_startup_and_change_notifications(self):
        keyd = load_keyd()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            device = root / "panel0"
            device.mkdir()
            (device / "max_brightness").write_text("4095\n")
            (device / "actual_brightness").write_text("1\n")
            brightness = device / "brightness"
            brightness.write_text("1\n")
            backlight = keyd["BacklightController"](root, minimum=20)
            try:
                backlight.watch()
                self.assertEqual(brightness.read_text(), "20\n")
                monitors = dict(backlight.monitors)
                self.assertEqual(len(monitors), 1)
                backlight.watch()
                self.assertEqual(backlight.monitors, monitors)
                fd = next(iter(monitors))
                brightness.write_text("3\n")
                backlight.changed(fd)
                self.assertEqual(brightness.read_text(), "20\n")
                (device / "actual_brightness").unlink()
                backlight.watch()
                self.assertEqual(backlight.monitors, {})
                with self.assertRaises(OSError):
                    os.fstat(fd)
            finally:
                for fd in backlight.monitors:
                    os.close(fd)

    def test_keyd_dispatches_backlight_notifications_without_key_events(self):
        keyd = load_keyd()
        config = keyd["parse_config"]("")
        daemon = keyd["KeyDaemon"](config)
        self.assertEqual(daemon.backlight.minimum, 20)
        monitor = mock.Mock()
        monitor.monitors = {123: Path("/sys/class/backlight/panel0/actual_brightness")}
        daemon.backlight = monitor
        daemon.scan = mock.Mock()
        poller = mock.Mock()
        poller.poll.side_effect = [[(123, keyd["select"].POLLPRI | keyd["select"].POLLERR)], KeyboardInterrupt]
        with mock.patch.object(keyd["select"], "poll", return_value=poller):
            with self.assertRaises(KeyboardInterrupt):
                daemon.run()
        monitor.changed.assert_called_once_with(123)
        poller.register.assert_any_call(123, keyd["select"].POLLPRI | keyd["select"].POLLERR)

    def test_backlight_minimum_config_supports_old_files_and_explicit_override(self):
        keyd = load_keyd()
        self.assertEqual(keyd["parse_config"]("volume_step_percent=4\n")["backlight_min_brightness"], 20)
        self.assertEqual(keyd["parse_config"]("backlight_min_brightness=30\n")["backlight_min_brightness"], 30)
        self.assertEqual(keyd["parse_config"]("backlight_min_brightness=-1\n")["backlight_min_brightness"], 0)
        overlay = ROOT / "shared/rootfs/etc/psyche-keyd.conf"
        self.assertEqual(keyd["parse_config"](overlay.read_text())["backlight_min_brightness"], 20)

    def test_backlight_toggle_recovers_a_zero_panel_after_a_restart(self):
        keyd = load_keyd()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            device = root / "panel0"
            device.mkdir()
            (device / "max_brightness").write_text("2048\n")
            brightness = device / "brightness"
            brightness.write_text("0\n")
            # A restarted daemon has lost the level it saved before blanking.
            backlight = keyd["BacklightController"](root, minimum=20)
            self.assertEqual(backlight.toggle(), "on")
            self.assertEqual(brightness.read_text(), "20\n")

    def test_vanished_power_key_cancels_a_pending_long_press(self):
        keyd = load_keyd()
        daemon = keyd["KeyDaemon"](keyd["parse_config"]("power_long_command=/run/long\n"))
        commands = []
        keyd["run_command"] = lambda line, **kwargs: commands.append(line) or True
        read_end, write_end = os.pipe()
        device = keyd["InputDevice"](Path("/dev/input/event0"), "pm8941_pwrkey",
                                     keyd["KEY_POWER"], read_end)
        daemon._power_event(1, 100.0)
        self.assertEqual(daemon.power_started, 100.0)
        daemon._drop(device)
        daemon._run_timers(101.0)
        os.close(write_end)
        self.assertIsNone(daemon.power_started)
        self.assertEqual(commands, [])

    def test_vanished_volume_key_stops_the_pending_repeat(self):
        keyd = load_keyd()
        daemon = keyd["KeyDaemon"](keyd["parse_config"](""))
        calls = []
        daemon.volume.adjust = lambda direction: calls.append(direction) or True
        daemon._volume_event(keyd["KEY_VOLUMEUP"], 1, 0.0)
        self.assertIn(keyd["KEY_VOLUMEUP"], daemon.volume_repeat_at)
        read_end, write_end = os.pipe()
        device = keyd["InputDevice"](Path("/dev/input/event1"), "GPIO Buttons",
                                     keyd["KEY_VOLUMEUP"], read_end)
        daemon._drop(device)
        daemon._run_timers(5.0)
        os.close(write_end)
        self.assertEqual(daemon.volume_repeat_at, {})
        self.assertEqual(calls, [1])

    def test_kernel_event_timestamps_keep_a_late_long_press_long(self):
        keyd = load_keyd()
        daemon = keyd["KeyDaemon"](keyd["parse_config"](
            "power_long_command=/run/long\n"))
        actions = []
        keyd["run_command"] = lambda line, **kwargs: actions.append(line) or True
        keyd["toggle_display"] = lambda config, backlight=None: actions.append("display")
        read_end, write_end = os.pipe()
        device = keyd["InputDevice"](Path("/dev/input/event0"), "pm8941_pwrkey",
                                     keyd["KEY_POWER"], read_end)
        base = time.clock_gettime(time.CLOCK_REALTIME)

        def event(at, value):
            seconds = int(at)
            return keyd["INPUT_EVENT"].pack(
                seconds, int(round((at - seconds) * 1_000_000)),
                keyd["EV_KEY"], keyd["KEY_POWER"], value)

        # Both transitions arrive in one batch, as they do after a blocking
        # PipeWire or D-Bus call: the duration must come from the kernel.
        os.write(write_end, event(base, 1) + event(base + 2.5, 0))
        for item in daemon._read(device):
            daemon._handle(device, item)
        os.write(write_end, event(base + 10.0, 1) + event(base + 10.3, 0))
        for item in daemon._read(device):
            daemon._handle(device, item)
        os.close(read_end)
        os.close(write_end)
        self.assertEqual(actions, ["/run/long", "display"])

    def test_queued_power_release_blocks_the_long_press_timer(self):
        keyd = load_keyd()
        daemon = keyd["KeyDaemon"](keyd["parse_config"](
            "power_long_command=/run/long\n"))
        actions = []
        keyd["run_command"] = lambda line, **kwargs: actions.append(line) or True
        keyd["toggle_display"] = lambda config, backlight=None: actions.append("display")
        power_read, power_write = os.pipe()
        power = keyd["InputDevice"](Path("/dev/input/event0"), "pm8941_pwrkey",
                                    keyd["KEY_POWER"], power_read)
        volume_read, volume_write = os.pipe()
        volume = keyd["InputDevice"](Path("/dev/input/event1"), "GPIO Buttons",
                                     keyd["KEY_VOLUMEUP"], volume_read)
        daemon.devices[power.path] = power
        daemon.devices[volume.path] = volume
        calls = []

        def adjust(direction):
            # A blocking PipeWire call: the power release reaches the kernel
            # queue during it, after the threshold has already passed.
            calls.append(direction)
            if len(calls) == 1:
                os.write(power_write, keyd["INPUT_EVENT"].pack(
                    0, 300000, keyd["EV_KEY"], keyd["KEY_POWER"], 0))
            return True

        daemon.volume.adjust = adjust

        os.write(power_write, keyd["INPUT_EVENT"].pack(
            0, 0, keyd["EV_KEY"], keyd["KEY_POWER"], 1))
        for item in daemon._read(power):
            daemon._handle(power, item)
        os.write(volume_write, keyd["INPUT_EVENT"].pack(
            0, 0, keyd["EV_KEY"], keyd["KEY_VOLUMEUP"], 1))
        for item in daemon._read(volume):
            daemon._handle(volume, item)
        daemon.volume_repeat_at.clear()

        # 2.5 s of wall clock with a 2.0 s threshold, yet the release is queued.
        daemon._run_timers(2.5)
        self.assertEqual(actions, [])
        self.assertFalse(daemon.power_long_sent)
        self.assertEqual(calls, [1])

        for item in daemon._read(power):
            daemon._handle(power, item)
        os.close(power_read)
        os.close(power_write)
        os.close(volume_read)
        os.close(volume_write)
        self.assertEqual(actions, ["display"])

    def test_syn_dropped_forgets_a_press_in_progress(self):
        keyd = load_keyd()
        daemon = keyd["KeyDaemon"](keyd["parse_config"](""))
        read_end, write_end = os.pipe()
        device = keyd["InputDevice"](Path("/dev/input/event0"), "pm8941_pwrkey",
                                     keyd["KEY_POWER"], read_end)
        daemon.power_started = 100.0
        daemon.power_long_sent = False
        os.write(write_end, b"".join([
            keyd["INPUT_EVENT"].pack(0, 0, keyd["EV_KEY"], keyd["KEY_POWER"], 1),
            keyd["INPUT_EVENT"].pack(0, 0, keyd["EV_SYN"], keyd["SYN_DROPPED"], 0),
            keyd["INPUT_EVENT"].pack(int(time.clock_gettime(time.CLOCK_REALTIME)), 0,
                                      keyd["EV_KEY"], keyd["KEY_POWER"], 0),
        ]))
        events = daemon._read(device)
        os.close(read_end)
        os.close(write_end)
        self.assertIsNone(daemon.power_started)
        self.assertEqual([(kind, code, value) for _at, kind, code, value in events],
                         [(keyd["EV_KEY"], keyd["KEY_POWER"], 0)])

    def test_grab_only_closes_the_descriptor_it_opened(self):
        keyd = load_keyd()
        daemon = keyd["KeyDaemon"](keyd["parse_config"](""))
        opened = []
        closed = []
        grabs = []

        def open_device(path, flags):
            opened.append(path)
            return 40 + len(opened)

        def ioctl(fd, request, argument):
            grabs.append((fd, request, argument))
            if fd == 42:
                raise OSError(16, "Device or resource busy")

        with mock.patch.object(keyd["os"], "open", side_effect=open_device), \
                mock.patch.object(keyd["os"], "close", side_effect=closed.append), \
                mock.patch.object(keyd["fcntl"], "ioctl", side_effect=ioctl), \
                mock.patch.object(keyd["logging"], "error"):
            self.assertEqual(daemon._grab(Path("/dev/input/event0"), "first"), 41)
            self.assertIsNone(daemon._grab(Path("/dev/input/event1"), "second"))

        # A failed grab must never close the descriptor of a healthy device.
        self.assertEqual(closed, [42])
        # Pinned to the UAPI rather than to the daemon's own encoder:
        # EVIOCSCLOCKID is _IOW('E', 0xa0, int) = 0x400445a0 and evdev copies
        # sizeof(unsigned int), so an 8-byte request is rejected with EINVAL and
        # the key never gets grabbed.
        self.assertIn((41, 0x400445A0,
                       keyd["struct"].pack("i", keyd["time"].CLOCK_BOOTTIME)), grabs)
        self.assertIn((41, 0x40044590, 1), grabs)

    def test_grab_passes_the_clock_id_request_the_kernel_accepts(self):
        keyd = load_keyd()
        daemon = keyd["KeyDaemon"](keyd["parse_config"](""))
        accepted = []

        def ioctl(fd, request, argument):
            # Mirror evdev: _IOW('E', 0xa0, int) copies sizeof(unsigned int),
            # and any other request or size fails with EINVAL.
            if request == 0x40044590:
                return 0
            if request != 0x400445A0 or len(argument) != 4:
                raise OSError(22, "Invalid argument")
            self.assertEqual(keyd["struct"].unpack("i", argument)[0],
                             keyd["time"].CLOCK_BOOTTIME)
            accepted.append(request)
            return 0

        with mock.patch.object(keyd["os"], "open", return_value=51), \
                mock.patch.object(keyd["fcntl"], "ioctl", side_effect=ioctl), \
                mock.patch.object(keyd["logging"], "error"):
            self.assertEqual(daemon._grab(Path("/dev/input/event0"), "pm8941_pwrkey"), 51)
        self.assertEqual(accepted, [0x400445A0])

    def test_kernel_timestamps_are_used_as_boottime(self):
        keyd = load_keyd()
        daemon = keyd["KeyDaemon"](keyd["parse_config"](""))
        read_end, write_end = os.pipe()
        device = keyd["InputDevice"](Path("/dev/input/event0"), "pm8941_pwrkey",
                                     keyd["KEY_POWER"], read_end)
        os.write(write_end, keyd["INPUT_EVENT"].pack(
            1234, 500000, keyd["EV_KEY"], keyd["KEY_POWER"], 1))
        events = daemon._read(device)
        os.close(read_end)
        os.close(write_end)
        self.assertEqual(events, [(1234.5, keyd["EV_KEY"], keyd["KEY_POWER"], 1)])

    def test_closed_descriptor_is_dropped_before_any_read(self):
        keyd = load_keyd()
        daemon = keyd["KeyDaemon"](keyd["parse_config"](""))
        daemon.scan = mock.Mock()
        read_end, write_end = os.pipe()
        device = keyd["InputDevice"](Path("/dev/input/event0"), "pm8941_pwrkey",
                                     keyd["KEY_POWER"], read_end)
        daemon.devices[device.path] = device
        os.close(read_end)
        os.close(write_end)
        poller = mock.Mock()
        poller.poll.side_effect = [
            [(read_end, keyd["select"].POLLNVAL), (read_end, keyd["select"].POLLIN)],
            KeyboardInterrupt,
        ]
        with mock.patch.object(keyd["select"], "poll", return_value=poller):
            with self.assertRaises(KeyboardInterrupt):
                daemon.run()
        self.assertEqual(daemon.devices, {})

    def test_keyd_uses_kscreen_doctor_to_toggle_and_wake_wayland_dpms(self):
        keyd = load_keyd()
        session = keyd["DesktopSession"](
            "psyche", 1000, 1000, (1000,), "/var/empty",
            Path("/run/user/1000"), "wayland-0")
        calls = []

        def run_desktop_command(_session, arguments):
            calls.append(arguments)
            if arguments[-1] == "show":
                return True, "dpms mode for screen DSI-1: off\n"
            return True, ""

        class Backlight:
            wakes = 0

            def wake(self):
                self.wakes += 1
                return "on"

        backlight = Backlight()
        keyd["shutil"] = mock.Mock(
            which=lambda name: "/usr/bin/kscreen-doctor" if name == "kscreen-doctor" else None)
        keyd["find_wayland_session"] = lambda: session
        keyd["run_desktop_command"] = run_desktop_command
        config = keyd["parse_config"]("session_lock_enabled=0\n")
        self.assertEqual(keyd["toggle_wayland_dpms"](config, backlight), "on")
        self.assertEqual(calls, [
            ["/usr/bin/kscreen-doctor", "--dpms", "show"],
            ["/usr/bin/kscreen-doctor", "--dpms", "on"],
        ])
        self.assertEqual(backlight.wakes, 1)

    def test_disabled_session_lock_skips_loginctl(self):
        keyd = load_keyd()
        calls = []
        keyd["shutil"] = mock.Mock(which=lambda name: "/usr/bin/loginctl")
        keyd["run_command"] = lambda line, **kwargs: calls.append(line) or True
        keyd["request_session_lock"](keyd["parse_config"]("session_lock_enabled=0\n"))
        self.assertEqual(calls, [])

    def test_mode_switch_power_window_requires_power_inside_three_seconds(self):
        keyd = load_keyd()
        gesture_type = keyd["ModeSwitchGesture"]
        up = keyd["KEY_VOLUMEUP"]
        down = keyd["KEY_VOLUMEDOWN"]

        gesture = gesture_type()
        for now in (0.0, 0.5, 1.0):
            gesture.volume_press(up, now)
        for now in (1.5, 2.0):
            gesture.volume_press(down, now)
        self.assertEqual(gesture.volume_press(down, 2.5), "armed")
        self.assertEqual(gesture.expire(5.5001), "power")
        self.assertFalse(gesture.consume_power(5.5002))

        gesture = gesture_type()
        gesture.volume_press(up, 0.0)
        self.assertEqual(gesture.expire(1.0001), "volume")

    def test_key_daemon_runs_mode_switch_only_for_power_inside_window(self):
        keyd = load_keyd()
        config = keyd["parse_config"]("mode_switch_command=/run/mode-switch\n")
        daemon = keyd["KeyDaemon"](config)
        volume_calls = []
        daemon.volume.adjust = lambda direction: volume_calls.append(direction) or True
        actions = []
        keyd["run_command"] = lambda line, **kwargs: actions.append(line) or True
        keyd["toggle_display"] = lambda config, backlight=None: actions.append("display")

        up = keyd["KEY_VOLUMEUP"]
        down = keyd["KEY_VOLUMEDOWN"]
        for now in (0.0, 0.5, 1.0):
            daemon._volume_event(up, 1, now)
        for now in (1.5, 2.0):
            daemon._volume_event(down, 1, now)
        daemon._volume_event(down, 1, 2.5)
        daemon._volume_event(down, 2, 2.75)
        self.assertEqual(volume_calls, [1, 1, 1, -1, -1, -1, -1])
        self.assertEqual(actions, [])
        daemon._power_event(1, 4.0)
        daemon._power_event(0, 4.1)
        self.assertEqual(volume_calls, [1, 1, 1, -1, -1, -1, -1])
        self.assertEqual(actions, ["/run/mode-switch"])

    def test_key_daemon_is_installed_and_enabled(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        service = (ROOT / "services/openrc/etc/init.d/psyche-keyd").read_text()
        switch = (ROOT / "shared/rootfs/usr/local/sbin/psyche-session-switch").read_text()
        keyd = KEYD.read_text()
        self.assertIn("psyche-keyd", build)
        self.assertIn("psyche-session-switch", build)
        self.assertIn("desktop_profile.py", build)
        # enable_svc silently skips a service whose init script is missing, so
        # membership has to be proven from the loop itself, not from a substring
        # somewhere in the build script.
        self.assertIn("psyche-keyd", default_runlevel_services(build))
        self.assertTrue((ROOT / "services/openrc/etc/init.d/psyche-keyd").is_file())
        self.assertIn("command_background=true", service)
        self.assertIn('pidfile="/run/psyche-keyd.pid"', service)
        self.assertIn("rc-service", switch)
        self.assertIn("chvt", switch)
        self.assertIn('SERVICE=$(sed -n \'s/^service=//p\'', switch)
        self.assertIn("mode_switch_command", keyd)
        subprocess.run(["sh", "-n", str(ROOT / "shared/rootfs/usr/local/sbin/psyche-session-switch")], check=True)
        self.assertIn("EVIOCGRAB", keyd)
        self.assertIn("SAFE_ALSA_CONTROLS", keyd)
        self.assertIn("session_lock_command", keyd)
        self.assertIn("session_lock_enabled", keyd)
        self.assertIn("kscreen-doctor", keyd)
        self.assertIn("toggle_wayland_dpms", keyd)
        self.assertIn("cset", keyd)
        self.assertIn("fb0/blank", keyd)
        self.assertNotIn('"sget"', keyd)
        self.assertNotIn('"sset"', keyd)
        self.assertNotIn("shell=True", keyd)

    def test_offline_audit_pins_the_key_daemon_payload_and_runlevel(self):
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn('for key_daemon in ("/usr/local/sbin/psyche-keyd", '
                      '"/etc/init.d/psyche-keyd"):', audit)
        self.assertIn('read("cat", key_daemon)', audit)
        self.assertIn('read("stat", key_daemon)', audit)
        self.assertIn('require("psyche-keyd" in names("/etc/runlevels/default")', audit)


class SessionSwitchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.state.mkdir()
        (self.state / "sessions").mkdir()
        (self.state / "active").write_text("tty1\n")
        bindir = self.base / "bin"
        bindir.mkdir()
        commands = {
            "rc-service": """#!/bin/sh
printf 'rc-service %s\\n' "$*" >> "$FAKE_STATE/manager-log"
case "$1 $2" in
  "sddm status") [ -f "$FAKE_STATE/running" ] ;;
  "sddm start")
    printf 'start\\n' >> "$FAKE_STATE/log"
    [ ! -f "$FAKE_STATE/start-fails" ] || exit 1
    : > "$FAKE_STATE/running"
    if [ -f "$FAKE_STATE/new-session" ]; then
        cp "$FAKE_STATE/new-session" "$FAKE_STATE/sessions/c1"
    fi ;;
  "sddm stop") printf 'stop\\n' >> "$FAKE_STATE/log"; exit 1 ;;
  *) exit 2 ;;
esac
""",
            "systemctl": """#!/bin/sh
printf 'systemctl %s\\n' "$*" >> "$FAKE_STATE/manager-log"
case "$*" in
  "is-active --quiet sddm.service") [ -f "$FAKE_STATE/running" ] ;;
  "start sddm.service")
    printf 'start\\n' >> "$FAKE_STATE/log"
    [ ! -f "$FAKE_STATE/start-fails" ] || exit 1
    : > "$FAKE_STATE/running"
    if [ -f "$FAKE_STATE/new-session" ]; then
        cp "$FAKE_STATE/new-session" "$FAKE_STATE/sessions/c1"
    fi ;;
  "stop sddm.service") printf 'stop\\n' >> "$FAKE_STATE/log"; exit 1 ;;
  *) exit 2 ;;
esac
""",
            "chvt": """#!/bin/sh
printf 'chvt %s\\n' "$1" >> "$FAKE_STATE/log"
printf 'tty%s\\n' "$1" > "$FAKE_STATE/active"
""",
            "sleep": """#!/bin/sh
printf 'wait\\n' >> "$FAKE_STATE/log"
if [ -f "$FAKE_STATE/pending-session" ]; then
    cp "$FAKE_STATE/pending-session" "$FAKE_STATE/sessions/c1"
fi
""",
            "loginctl": """#!/bin/sh
case "$1" in
  list-sessions)
    [ ! -f "$FAKE_STATE/logind-fails" ] || exit 1
    for file in "$FAKE_STATE/sessions/"*; do
        [ -f "$file" ] || continue
        basename "$file"
    done ;;
  show-session) cat "$FAKE_STATE/sessions/$2" ;;
  activate)
    printf 'activate %s\\n' "$2" >> "$FAKE_STATE/log"
    [ ! -f "$FAKE_STATE/activate-fails" ] || exit 1
    vt=$(sed -n 's/^VTNr=//p' "$FAKE_STATE/sessions/$2")
    printf 'tty%s\\n' "$vt" > "$FAKE_STATE/active" ;;
  *) exit 2 ;;
esac
""",
        }
        for name, text in commands.items():
            command = bindir / name
            command.write_text(text)
            command.chmod(0o755)
        config = self.base / "desktop.conf"
        config.write_text("desktop=kde\nservice=sddm\n")
        self.env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin",
                        FAKE_STATE=str(self.state),
                        PSYCHE_DESKTOP_CONFIG=str(config),
                        PSYCHE_ACTIVE_TTY_FILE=str(self.state / "active"),
                        PSYCHE_DESKTOP_WAIT_SECONDS="0")
        for name in ("PSYCHE_DESKTOP_TTY", "PSYCHE_CONSOLE_TTY",
                     "PSYCHE_DESKTOP_SEAT"):
            self.env.pop(name, None)

    @staticmethod
    def properties(vt=7, kind="wayland", role="user", seat="seat0",
                   active="no", state="online"):
        return (f"VTNr={vt}\nType={kind}\nClass={role}\nSeat={seat}\n"
                f"Active={active}\nState={state}\n")

    def session(self, name="c1", **kwargs):
        (self.state / "sessions" / name).write_text(self.properties(**kwargs))

    def switch(self, mode="toggle", check=True):
        switch = ROOT / "shared/rootfs/usr/local/sbin/psyche-session-switch"
        return subprocess.run([str(switch), mode], env=self.env, check=check,
                              capture_output=True, text=True, timeout=5)

    def actions(self):
        log = self.state / "log"
        return log.read_text().splitlines() if log.exists() else []

    def manager_calls(self):
        log = self.state / "manager-log"
        return log.read_text().splitlines() if log.exists() else []

    def configure_init(self, init_system):
        Path(self.env["PSYCHE_DESKTOP_CONFIG"]).write_text(
            f"desktop=kde\nservice=sddm\ninit_system={init_system}\n")

    def test_round_trip_preserves_running_desktop_on_its_actual_vt(self):
        (self.state / "running").touch()
        self.session(active="yes", state="active")
        (self.state / "active").write_text("tty7\n")
        self.switch()
        self.assertEqual((self.state / "active").read_text(), "tty1\n")
        self.assertTrue((self.state / "running").exists())
        self.switch()
        self.assertEqual((self.state / "active").read_text(), "tty7\n")
        self.assertEqual(self.actions(), ["chvt 1", "activate c1"])

    def test_start_discovers_display_manager_vt_instead_of_assuming_tty2(self):
        (self.state / "new-session").write_text(self.properties(vt=9))
        self.switch("desktop")
        self.assertTrue((self.state / "running").exists())
        self.assertEqual((self.state / "active").read_text(), "tty9\n")
        self.assertEqual(self.actions(), ["start", "activate c1"])
        self.assertEqual(self.manager_calls(), ["rc-service sddm status", "rc-service sddm start"])

    def test_explicit_openrc_keeps_the_original_service_commands(self):
        self.configure_init("openrc")
        (self.state / "new-session").write_text(self.properties(vt=9))
        self.switch("desktop")
        self.assertEqual(self.actions(), ["start", "activate c1"])
        self.assertEqual(self.manager_calls(), ["rc-service sddm status", "rc-service sddm start"])

    def test_systemd_checks_and_starts_the_configured_service_unit(self):
        self.configure_init("systemd")
        (self.state / "new-session").write_text(self.properties(vt=9))
        self.switch("desktop")
        self.assertTrue((self.state / "running").exists())
        self.assertEqual((self.state / "active").read_text(), "tty9\n")
        self.assertEqual(self.actions(), ["start", "activate c1"])
        self.assertEqual(self.manager_calls(), ["systemctl is-active --quiet sddm.service",
                                               "systemctl start sddm.service"])

    def test_running_systemd_service_waits_for_session_without_restarting(self):
        self.configure_init("systemd")
        (self.state / "running").touch()
        (self.state / "pending-session").write_text(self.properties(vt=9))
        self.env["PSYCHE_DESKTOP_WAIT_SECONDS"] = "1"
        self.switch("desktop")
        self.assertEqual(self.actions(), ["wait", "activate c1"])
        self.assertEqual(self.manager_calls(), ["systemctl is-active --quiet sddm.service"])

    def test_systemd_start_failure_keeps_console_available(self):
        self.configure_init("systemd")
        (self.state / "start-fails").touch()
        result = self.switch("desktop", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.actions(), ["start", "chvt 1"])
        self.assertEqual(self.manager_calls(), ["systemctl is-active --quiet sddm.service",
                                               "systemctl start sddm.service"])

    def test_systemd_round_trip_preserves_the_graphical_session(self):
        self.configure_init("systemd")
        (self.state / "running").touch()
        self.session(vt=9, active="yes", state="active")
        (self.state / "active").write_text("tty9\n")
        self.switch()
        self.assertEqual((self.state / "active").read_text(), "tty1\n")
        self.switch()
        self.assertEqual((self.state / "active").read_text(), "tty9\n")
        self.assertTrue((self.state / "running").exists())
        self.assertEqual(self.actions(), ["chvt 1", "activate c1"])
        self.assertEqual(self.manager_calls(), [])

    def test_unknown_init_is_rejected_without_service_or_vt_changes(self):
        for init_system in ("sysvinit", "unknown", "systemd extra"):
            with self.subTest(init_system=init_system):
                self.configure_init(init_system)
                result = self.switch("console", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("unsupported init system", result.stderr)
                self.assertEqual(self.actions(), [])
                self.assertEqual(self.manager_calls(), [])

    def test_waits_for_session_registration_after_start(self):
        (self.state / "pending-session").write_text(self.properties(vt=9))
        self.env["PSYCHE_DESKTOP_WAIT_SECONDS"] = "1"
        self.switch("desktop")
        self.assertEqual(self.actions(), ["start", "wait", "activate c1"])

    def test_existing_session_is_reused_when_manager_status_is_stopped(self):
        self.session()
        self.switch("desktop")
        self.assertEqual(self.actions(), ["activate c1"])
        self.assertFalse((self.state / "running").exists())

    def test_toggle_from_wrong_vt_activates_existing_session(self):
        (self.state / "running").touch()
        self.session()
        (self.state / "active").write_text("tty2\n")
        self.switch()
        self.assertEqual(self.actions(), ["activate c1"])

    def test_console_is_idempotent_and_never_stops_the_desktop(self):
        (self.state / "running").touch()
        self.session()
        self.switch("console")
        self.switch("console")
        self.assertTrue((self.state / "running").exists())
        self.assertEqual(self.actions(), ["chvt 1", "chvt 1"])

    def test_ignores_greeter_closing_remote_and_other_seat_sessions(self):
        (self.state / "running").touch()
        self.session("a-greeter", role="greeter")
        self.session("b-closing", state="closing")
        self.session("c-remote", vt=0)
        self.session("d-other-seat", seat="seat1")
        self.session("e-console", kind="tty")
        self.session("f-desktop", vt=8, kind="x11")
        self.switch("desktop")
        self.assertEqual(self.actions(), ["activate f-desktop"])
        self.assertEqual((self.state / "active").read_text(), "tty8\n")

    def test_prefers_active_graphical_session(self):
        (self.state / "running").touch()
        self.session("a-inactive", vt=8)
        self.session("b-active", vt=9, active="yes", state="active")
        self.switch("desktop")
        self.assertEqual(self.actions(), ["activate b-active"])

    def test_no_session_fails_on_console_without_switching_to_unused_vt(self):
        (self.state / "running").touch()
        result = self.switch("desktop", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.actions(), ["chvt 1"])
        self.assertIn("graphical session", result.stderr)

    def test_service_start_failure_keeps_console_available(self):
        (self.state / "start-fails").touch()
        result = self.switch("desktop", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.actions(), ["start", "chvt 1"])

    def test_activation_failure_is_reported_on_console(self):
        (self.state / "running").touch()
        (self.state / "activate-fails").touch()
        self.session()
        result = self.switch("desktop", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.actions(), ["activate c1", "chvt 1"])

    def test_unavailable_session_service_does_not_choose_a_fixed_vt(self):
        (self.state / "running").touch()
        (self.state / "logind-fails").touch()
        result = self.switch("desktop", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.actions(), ["chvt 1"])

    def test_invalid_action_does_not_change_the_display(self):
        result = self.switch("invalid", check=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.actions(), [])


if __name__ == "__main__":
    unittest.main()
