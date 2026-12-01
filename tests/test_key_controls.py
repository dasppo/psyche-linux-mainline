# SPDX-License-Identifier: GPL-3.0-only
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
KEYD = ROOT / "nura_pmaports/rootfs/input/usr/local/sbin/psyche-keyd"


def load_keyd():
    import sys
    import types

    name = "psyche_keyd_test"
    module = types.ModuleType(name)
    module.__file__ = str(KEYD)
    sys.modules[name] = module
    exec(compile(KEYD.read_text(), str(KEYD), "exec"), module.__dict__)
    return module.__dict__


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
        keyd["shutil"].which = lambda name: "/usr/bin/kscreen-doctor" if name == "kscreen-doctor" else None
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
        keyd["shutil"].which = lambda name: "/usr/bin/loginctl"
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

    def test_session_switch_toggles_service_and_virtual_terminals(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state = base / "state"
            state.mkdir()
            bindir = base / "bin"
            bindir.mkdir()
            rc_service = bindir / "rc-service"
            rc_service.write_text(
                "#!/bin/sh\n"
                "case \"$1 $2\" in\n"
                "  \"sddm status\") [ -f \"$FAKE_STATE/running\" ] ;;\n"
                "  \"sddm start\") : > \"$FAKE_STATE/running\"; printf 'start\\n' >> \"$FAKE_STATE/log\" ;;\n"
                "  \"sddm stop\") rm -f \"$FAKE_STATE/running\"; printf 'stop\\n' >> \"$FAKE_STATE/log\" ;;\n"
                "  *) exit 2 ;;\n"
                "esac\n"
            )
            desktop_conf = base / "psyche-desktop.conf"
            desktop_conf.write_text("desktop=kde\nsession=plasma.desktop\ndisplay_manager=sddm\nservice=sddm\n")
            chvt = bindir / "chvt"
            chvt.write_text(
                "#!/bin/sh\n"
                "printf 'chvt %s\\n' \"$1\" >> \"$FAKE_STATE/log\"\n"
            )
            rc_service.chmod(0o755)
            chvt.chmod(0o755)
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin", FAKE_STATE=str(state),
                       PSYCHE_DESKTOP_CONFIG=str(desktop_conf))
            switch = ROOT / "nura_pmaports/rootfs/input/usr/local/sbin/psyche-session-switch"

            subprocess.run([str(switch), "toggle"], env=env, check=True)
            self.assertTrue((state / "running").exists())
            subprocess.run([str(switch), "toggle"], env=env, check=True)
            self.assertFalse((state / "running").exists())
            self.assertEqual((state / "log").read_text().splitlines(),
                             ["chvt 2", "start", "chvt 2", "stop", "chvt 1"])

    def test_key_daemon_is_installed_and_enabled(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        service = (ROOT / "nura_pmaports/rootfs/input/etc/init.d/psyche-keyd").read_text()
        switch = (ROOT / "nura_pmaports/rootfs/input/usr/local/sbin/psyche-session-switch").read_text()
        keyd = KEYD.read_text()
        self.assertIn("psyche-keyd", build)
        self.assertIn("psyche-session-switch", build)
        self.assertIn("desktop_profile.py", build)
        self.assertIn("enable_svc default", build)
        self.assertIn("command_background=true", service)
        self.assertIn('pidfile="/run/psyche-keyd.pid"', service)
        self.assertIn("rc-service", switch)
        self.assertIn("chvt", switch)
        self.assertIn('SERVICE=$(sed -n \'s/^service=//p\'', switch)
        self.assertIn("mode_switch_command", keyd)
        subprocess.run(["sh", "-n", str(ROOT / "nura_pmaports/rootfs/input/usr/local/sbin/psyche-session-switch")], check=True)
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


if __name__ == "__main__":
    unittest.main()
