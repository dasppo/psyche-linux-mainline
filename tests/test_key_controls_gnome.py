# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic GNOME session and Mutter DPMS contracts for the shared key daemon."""

import os
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
KEYD = ROOT / "shared/rootfs/usr/local/sbin/psyche-keyd"


def load_keyd():
    name = "psyche_keyd_gnome_test"
    module = types.ModuleType(name)
    module.__file__ = str(KEYD)
    sys.modules[name] = module
    exec(compile(KEYD.read_text(), str(KEYD), "exec"), module.__dict__)
    return module.__dict__


class GnomeKeyControls(unittest.TestCase):
    def setUp(self):
        self.keyd = load_keyd()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime_root = self.root / "run/user"
        self.proc = self.root / "proc"
        self.runtime_root.mkdir(parents=True)
        self.proc.mkdir()
        self.profile = self.root / "desktop.conf"
        self.profile.write_text("desktop=gnome\n")
        self.keyd["DESKTOP_CONFIG_PATH"] = self.profile
        self.session = self.keyd["DesktopSession"](
            "desktop", 1000, 1000, (1000, 44), "/var/empty",
            self.runtime_root / "1000", "wayland-0", "gnome")
        self.session.runtime_dir.mkdir()
        self.process_owners = {}
        original_stat = Path.stat

        def stat_owned(path, *args, **kwargs):
            metadata = original_stat(path, *args, **kwargs)
            owner = self.process_owners.get(path)
            if (path.name.startswith("wayland-") or path.name == "bus") and path.parent.name.isdigit():
                owner = int(path.parent.name)
            if owner is not None:
                return types.SimpleNamespace(st_uid=owner, st_mode=metadata.st_mode)
            return metadata

        patch = mock.patch.object(Path, "stat", stat_owned)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(self.keyd["pwd"], "getpwuid", side_effect=lambda uid:
                                  types.SimpleNamespace(pw_name=f"user{uid}", pw_gid=uid,
                                                        pw_dir="/var/empty"))
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(self.keyd["os"], "getgrouplist", side_effect=lambda _user, gid: [gid])
        patch.start()
        self.addCleanup(patch.stop)

    def runtime_socket(self, uid, name="wayland-0"):
        runtime = self.runtime_root / str(uid)
        runtime.mkdir(exist_ok=True)
        channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(channel.close)
        channel.bind(str(runtime / name))

    def process(self, pid, uid=1000, compositor="gnome-shell", display="wayland-0",
                runtime=None, address="unix:path=/example/session-bus"):
        process = self.proc / str(pid)
        process.mkdir()
        self.process_owners[process] = uid
        (process / "comm").write_text(compositor + "\n")
        environment = {
            "XDG_RUNTIME_DIR": str(runtime or self.runtime_root / str(uid)),
            "DBUS_SESSION_BUS_ADDRESS": address,
        }
        if display is not None:
            environment["WAYLAND_DISPLAY"] = display
        (process / "environ").write_text("\0".join(f"{key}={value}" for key, value in environment.items()))

    def dpms_commands(self, reply="i 0", *, read_ok=True, write_ok=True):
        self.keyd["find_wayland_session"] = mock.Mock(return_value=self.session)
        self.keyd["find_session_bus"] = mock.Mock(return_value="unix:path=/example/session-bus")
        self.keyd["shutil"] = types.SimpleNamespace(
            which=lambda name: "/usr/bin/busctl" if name == "busctl" else None)
        commands = mock.Mock(side_effect=[(read_ok, reply), (write_ok, "")])
        self.keyd["run_desktop_command"] = commands
        self.keyd["request_session_lock"] = mock.Mock()
        return commands

    def test_profile_selects_gnome_and_preserves_kde_defaults(self):
        for text, expected in (("desktop=gnome\n", "gnome"),
                               ("# desktop=kde\n desktop = gnome \n", "gnome"),
                               ("desktop=kde\n", "kde"),
                               ("session=gnome.desktop\n", "kde"),
                               ("desktop=console\n", "kde")):
            with self.subTest(text=text):
                self.profile.write_text(text)
                self.assertEqual(self.keyd["configured_desktop"](), expected)
        self.assertEqual(self.keyd["configured_desktop"](self.root / "absent"), "kde")

    def test_gnome_session_selection_ignores_gdm_and_kde_users(self):
        self.runtime_socket(100)
        self.runtime_socket(1000)
        self.runtime_socket(1001)
        self.process(10, uid=100)
        self.process(20, uid=1000, compositor="plasmashell")
        self.process(30, uid=1001)
        session = self.keyd["find_wayland_session"](self.runtime_root, self.proc)
        self.assertIsNotNone(session)
        self.assertEqual((session.uid, session.desktop), (1001, "gnome"))

    def test_gnome_compositor_need_not_inherit_its_own_wayland_display(self):
        self.runtime_socket(1000)
        self.process(10, display=None)
        session = self.keyd["find_wayland_session"](self.runtime_root, self.proc)
        self.assertEqual(session, self.keyd["DesktopSession"](
            "user1000", 1000, 1000, (1000,), "/var/empty",
            self.session.runtime_dir, "wayland-0", "gnome"))
        self.assertEqual(self.keyd["find_session_bus"](session, self.proc),
                         "unix:path=/example/session-bus")

    def test_gnome_selection_rejects_a_different_compositor_display(self):
        self.runtime_socket(1000)
        self.process(10, display="wayland-1")
        self.assertIsNone(self.keyd["find_wayland_session"](self.runtime_root, self.proc))

    def test_kde_selection_keeps_existing_socket_discovery(self):
        self.profile.write_text("desktop=kde\n")
        self.runtime_socket(1000)
        session = self.keyd["find_wayland_session"](self.runtime_root, self.proc)
        self.assertEqual((session.uid, session.desktop), (1000, "kde"))

    def test_gnome_bus_ignores_plasma_and_other_users(self):
        self.process(10, compositor="plasmashell", address="unix:path=/example/plasma-bus")
        self.process(20, uid=1001, runtime=self.session.runtime_dir,
                     address="unix:path=/example/other-user-bus")
        self.process(30)
        self.assertEqual(self.keyd["find_session_bus"](self.session, self.proc),
                         "unix:path=/example/session-bus")

    def test_gnome_bus_rejects_wrong_runtime_display_and_transport(self):
        self.process(10, runtime=self.root / "other-runtime")
        self.process(20, display="wayland-1")
        self.process(30, address="tcp:host=example.invalid")
        self.assertIsNone(self.keyd["find_session_bus"](self.session, self.proc))

    def test_gnome_bus_falls_back_to_owned_user_bus_socket(self):
        self.runtime_socket(1000, "bus")
        self.assertEqual(self.keyd["find_session_bus"](self.session, self.proc),
                         f"unix:path={self.session.runtime_dir}/bus")

    def test_gnome_commands_use_session_credentials_and_environment(self):
        runner = mock.Mock(return_value=subprocess.CompletedProcess(["busctl"], 0, "i 0\n", ""))
        self.keyd["subprocess"] = types.SimpleNamespace(
            run=runner, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
            TimeoutExpired=subprocess.TimeoutExpired)
        with mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/example/root-bus",
                                          "XDG_CURRENT_DESKTOP": "KDE"}):
            result = self.keyd["run_desktop_command"](
                self.session, ["busctl", "--user"], bus_address="unix:path=/example/user-bus")
        self.assertEqual(result, (True, "i 0"))
        arguments = runner.call_args.kwargs
        self.assertEqual((arguments["user"], arguments["group"], arguments["extra_groups"]),
                         (1000, 1000, (1000, 44)))
        environment = arguments["env"]
        self.assertEqual(environment["XDG_CURRENT_DESKTOP"], "GNOME")
        self.assertEqual(environment["XDG_RUNTIME_DIR"], str(self.session.runtime_dir))
        self.assertEqual(environment["WAYLAND_DISPLAY"], "wayland-0")
        self.assertEqual(environment["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/example/user-bus")
        self.assertNotIn("QT_QPA_PLATFORM", environment)

    def test_mutter_dpms_reads_state_and_toggles_all_supported_modes(self):
        for mode, target, result in ((0, "3", "off"), (1, "0", "on"),
                                     (2, "0", "on"), (3, "0", "on")):
            with self.subTest(mode=mode):
                commands = self.dpms_commands(f"i {mode}")
                backlight = mock.Mock()
                self.assertEqual(self.keyd["toggle_wayland_dpms"]({}, backlight), result)
                property_args = ["org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
                                 "org.gnome.Mutter.DisplayConfig", "PowerSaveMode"]
                self.assertEqual(commands.call_args_list, [
                    mock.call(self.session, ["/usr/bin/busctl", "--user", "get-property", *property_args],
                              bus_address="unix:path=/example/session-bus", timeout=2),
                    mock.call(self.session, ["/usr/bin/busctl", "--user", "set-property", *property_args,
                                             "i", target],
                              bus_address="unix:path=/example/session-bus", timeout=2),
                ])
                self.assertEqual(backlight.wake.call_count, int(result == "on"))
                self.assertEqual(self.keyd["request_session_lock"].call_count, int(result == "off"))

    def test_mutter_unknown_or_unsupported_state_does_not_write(self):
        for reply in ("i -1", "i 4", "u 0", "i 0 extra", "", "invalid"):
            with self.subTest(reply=reply):
                commands = self.dpms_commands(reply)
                self.assertIsNone(self.keyd["toggle_wayland_dpms"]({}))
                self.assertEqual(commands.call_count, 1)
                self.keyd["request_session_lock"].assert_not_called()

    def test_mutter_read_and_write_failures_allow_hardware_fallback(self):
        for read_ok, write_ok, expected_calls in ((False, True, 1), (True, False, 2)):
            with self.subTest(read_ok=read_ok, write_ok=write_ok):
                commands = self.dpms_commands("i 3", read_ok=read_ok, write_ok=write_ok)
                backlight = mock.Mock()
                self.assertIsNone(self.keyd["toggle_wayland_dpms"]({}, backlight))
                self.assertEqual(commands.call_count, expected_calls)
                backlight.wake.assert_not_called()

    def test_mutter_missing_bus_or_busctl_allows_hardware_fallback(self):
        commands = self.dpms_commands()
        self.keyd["find_session_bus"].return_value = None
        self.assertIsNone(self.keyd["toggle_wayland_dpms"]({}))
        commands.assert_not_called()
        self.keyd["shutil"] = types.SimpleNamespace(which=lambda _name: None)
        self.assertIsNone(self.keyd["toggle_wayland_dpms"]({}))
        commands.assert_not_called()

    def test_mutter_timeout_is_a_failed_desktop_command(self):
        run_desktop_command = self.keyd["run_desktop_command"]
        self.dpms_commands()
        self.keyd["run_desktop_command"] = run_desktop_command
        runner = mock.Mock(side_effect=subprocess.TimeoutExpired(["busctl"], 2))
        self.keyd["subprocess"] = types.SimpleNamespace(
            run=runner, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE,
            TimeoutExpired=subprocess.TimeoutExpired)
        self.assertIsNone(self.keyd["toggle_wayland_dpms"]({}))
        self.assertEqual(runner.call_count, 1)

    def test_mutter_failure_preserves_drm_backlight_and_framebuffer_fallbacks(self):
        for backend in ("drm", "backlight", "framebuffer"):
            with self.subTest(backend=backend):
                self.dpms_commands("i -1")
                tree = self.root / backend
                self.keyd["Path"] = lambda value: tree / str(value).lstrip("/")
                backlight = None
                if backend == "drm":
                    connector = tree / "sys/class/drm/card0-DSI-1"
                    connector.mkdir(parents=True)
                    (connector / "status").write_text("connected\n")
                    (connector / "dpms").write_text("On\n")
                elif backend == "backlight":
                    backlight = mock.Mock()
                    backlight.toggle.return_value = "off"
                else:
                    blank = tree / "sys/class/graphics/fb0/blank"
                    blank.parent.mkdir(parents=True)
                    blank.write_text("0\n")
                self.assertEqual(self.keyd["toggle_display"]({}, backlight), "off")
                if backend == "drm":
                    self.assertEqual((connector / "dpms").read_text().strip().lower(), "off")
                elif backend == "backlight":
                    backlight.toggle.assert_called_once_with()
                else:
                    self.assertEqual(blank.read_text().strip(), "4")

    def test_gnome_volume_still_uses_pipewire_without_plasma_or_shell_osd(self):
        self.keyd["find_wayland_session"] = mock.Mock(return_value=self.session)
        self.keyd["find_session_bus"] = mock.Mock(side_effect=AssertionError("no OSD bus call expected"))
        self.keyd["shutil"] = types.SimpleNamespace(
            which=lambda name: "/usr/bin/wpctl" if name == "wpctl" else None)
        for direction, change in ((1, "5%+"), (-1, "5%-")):
            with self.subTest(direction=direction):
                commands = mock.Mock(side_effect=[(True, ""), (True, "Volume: 0.55")])
                self.keyd["run_desktop_command"] = commands
                volume = self.keyd["VolumeController"](5)
                volume._alsa = mock.Mock(side_effect=AssertionError("no ALSA call expected"))
                self.assertTrue(volume.adjust(direction))
                self.assertEqual(volume.percent, 55)
                self.assertEqual(commands.call_args_list, [
                    mock.call(self.session, ["/usr/bin/wpctl", "set-volume", "-l", "1.0",
                                             "@DEFAULT_AUDIO_SINK@", change], timeout=2, quiet=True),
                    mock.call(self.session, ["/usr/bin/wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"],
                              timeout=2, quiet=True),
                ])
                self.assertFalse(self.keyd["show_volume_osd"](self.session, 55))


if __name__ == "__main__":
    unittest.main()
