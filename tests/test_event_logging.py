# SPDX-License-Identifier: GPL-3.0-only
import os
from pathlib import Path
import socket
import struct
import subprocess
import time
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
DAEMON = ROOT / 'nura_pmaports/rootfs/events/usr/local/sbin/psyche-eventd'
sys.path.insert(0, str(ROOT / 'tools'))


def load_script(path, name):
    module = types.ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    exec(compile(path.read_text(), str(path), 'exec'), module.__dict__)
    return module


class EventLogging(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.events = load_script(DAEMON, 'eventd_test')
        cls.keyd = load_script(ROOT / 'nura_pmaports/rootfs/input/usr/local/sbin/psyche-keyd',
                               'event_keyd_test')

    def test_key_notifications_are_observational_and_ignore_repeats(self):
        daemon = self.keyd.KeyDaemon(dict(self.keyd.DEFAULT_CONFIG))
        device = self.keyd.InputDevice(Path('/dev/input/event0'), 'GPIO Buttons', 115, 17)
        with mock.patch.object(self.keyd, 'emit_hardware_key') as emit, \
             mock.patch.object(daemon, '_volume_event') as volume:
            daemon._handle(device, (1.0, 1, 115, 1))
            daemon._handle(device, (1.2, 1, 115, 2))
            daemon._handle(device, (1.3, 1, 115, 0))
            daemon._handle(device, (1.4, 1, 30, 1))
            self.assertEqual(emit.call_args_list, [mock.call(115, 1), mock.call(115, 0)])
            self.assertEqual(volume.call_count, 3)

    def test_power_notifications_run_before_display_or_power_action(self):
        daemon = self.keyd.KeyDaemon(dict(self.keyd.DEFAULT_CONFIG))
        device = self.keyd.InputDevice(Path('/dev/input/event0'), 'pm8941_pwrkey', 116, 17)
        calls = []
        with mock.patch.object(self.keyd, 'emit_hardware_key', side_effect=lambda *args: calls.append('event')), \
             mock.patch.object(daemon, '_power_event', side_effect=lambda *args: calls.append('action')):
            daemon._handle(device, (1.0, 1, 116, 1))
            self.assertEqual(calls, ['event', 'action'])

    def test_key_socket_is_nonblocking_and_optional(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'keys.sock')
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
                receiver.bind(path)
                receiver.settimeout(0.5)
                self.keyd.emit_hardware_key(116, 1, path)
                self.assertEqual(receiver.recv(64), b'116 1')
            self.keyd.emit_hardware_key(116, 0, path)
        with mock.patch.object(self.keyd.socket, 'socket') as factory:
            factory.return_value.__enter__.return_value.sendto.side_effect = BlockingIOError()
            self.keyd.emit_hardware_key(115, 1)
            factory.return_value.__enter__.return_value.setblocking.assert_called_once_with(False)

    def test_key_parser_accepts_only_hardware_keys(self):
        self.assertEqual(self.events.key_message(b'115 1'), 'VolumeUp pressed')
        self.assertEqual(self.events.key_message(b'114 0'), 'VolumeDown released')
        self.assertEqual(self.events.key_message(b'116 1'), 'Power pressed')
        for payload in (b'115 2', b'30 1', b'116 -1', b'116 1\x1b[2J', b'password', b'116 1 extra'):
            self.assertIsNone(self.events.key_message(payload))

    def test_touch_reports_contact_edges_not_motion_or_duplicate_btn_touch(self):
        touch = self.events.TouchState()
        messages = []
        def event(kind, code, value):
            messages.extend(touch.feed(kind, code, value))
        event(3, 47, 0)
        event(3, 57, 7)
        event(1, 330, 1)
        event(0, 0, 0)
        for position in range(100):
            event(3, 53, position)
            event(3, 54, position)
            event(0, 0, 0)
        event(3, 47, 1)
        event(3, 57, 8)
        event(0, 0, 0)
        event(3, 57, -1)
        event(0, 0, 0)
        event(3, 47, 0)
        event(3, 57, -1)
        event(1, 330, 0)
        event(0, 0, 0)
        self.assertEqual(messages, ['Touch down', 'Touch up (max contacts=2)'])

    def test_touch_dropped_sync_needs_snapshot_before_resuming(self):
        touch = self.events.TouchState()
        touch.feed(3, 57, 1)
        touch.feed(0, 0, 0)
        touch.feed(0, 3, 0)
        self.assertEqual(touch.feed(3, 57, -1), [])
        self.assertEqual(touch.feed(0, 0, 0), [])
        self.assertTrue(touch.needs_resync)
        touch.resync(0, {})
        touch.feed(3, 57, 3)
        self.assertEqual(touch.feed(0, 0, 0), ['Touch down'])

    def test_usb_detects_devices_and_phone_cable_without_serials_or_interfaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            usb, udc = root / 'usb', root / 'udc'
            usb.mkdir(); udc.mkdir()
            monitor = self.events.UsbMonitor(usb, udc)
            self.assertEqual(monitor.scan(), [])
            device = usb / '1-2'
            device.mkdir()
            (device / 'idVendor').write_text('1234\n')
            (device / 'idProduct').write_text('5678\n')
            (device / 'product').write_text('USB keyboard\x1b[2J\n')
            (device / 'serial').write_text('must-not-appear')
            (usb / '1-2:1.0').mkdir()
            lines = monitor.scan()
            self.assertEqual(len(lines), 1)
            self.assertIn('connected 1-2 1234:5678', lines[0])
            self.assertNotIn('must-not-appear', lines[0])
            self.assertEqual(monitor.scan(), [])
            for path in device.iterdir():
                path.unlink()
            device.rmdir()
            self.assertIn('disconnected 1-2 1234:5678', monitor.scan()[0])
            controller = udc / 'controller'
            controller.mkdir()
            state = controller / 'state'
            state.write_text('not attached\n')
            self.assertEqual(monitor.scan(), [])
            state.write_text('configured\n')
            self.assertEqual(monitor.scan(), ['USB cable connected'])
            state.write_text('suspended\n')
            self.assertEqual(monitor.scan(), [])
            state.write_text('not attached\n')
            self.assertEqual(monitor.scan(), ['USB cable disconnected'])

    def test_usb_uevent_handles_short_lived_device_and_ignores_other_events(self):
        monitor = self.events.UsbMonitor(Path('/nonexistent'), Path('/nonexistent'))
        def message(action, subsystem='usb', devtype='usb_device'):
            return (f'{action}@/devices/usb1/1-2\0ACTION={action}\0SUBSYSTEM={subsystem}\0'
                    f'DEVTYPE={devtype}\0DEVPATH=/devices/usb1/1-2\0PRODUCT=1234/5678/100\0').encode()
        self.assertEqual(monitor.uevent(message('add')), ['connected 1-2 1234:5678'])
        self.assertEqual(monitor.uevent(message('remove')), ['disconnected 1-2 1234:5678'])
        self.assertEqual(monitor.uevent(message('add', devtype='usb_interface')), [])
        self.assertEqual(monitor.uevent(message('add', subsystem='block')), [])

    def test_only_active_phone_text_console_receives_safe_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            active = Path(tmp) / 'active'
            active.write_text('tty2\n')
            console = self.events.ConsoleMirror(active=active)
            with mock.patch.object(self.events.os, 'open') as opened:
                console.write('12:00:00 [KEY] Power pressed')
                opened.assert_not_called()
            active.write_text('tty1\n')
            with mock.patch.object(self.events.os, 'open', return_value=17), \
                 mock.patch.object(self.events.os, 'close'), \
                 mock.patch.object(self.events.fcntl, 'ioctl', return_value=struct.pack('i', 0)), \
                 mock.patch.object(self.events.os, 'write') as written:
                console.write('12:00:00 [KEY] Power pressed')
                self.assertIn(b'[KEY] Power pressed', written.call_args.args[1])
            with mock.patch.object(self.events.os, 'open', return_value=17), \
                 mock.patch.object(self.events.os, 'close'), \
                 mock.patch.object(self.events.fcntl, 'ioctl', return_value=struct.pack('i', 1)), \
                 mock.patch.object(self.events.os, 'write') as written:
                console.write('not a text console')
                written.assert_not_called()

    def test_output_is_bounded_rotated_and_escapes_terminal_controls(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'events.log'
            mirror = mock.Mock()
            sink = self.events.EventSink(path, mirror, max_bytes=1024)
            try:
                sink.emit('USB', 'bad\x1b[2J\r\nname')
                text = path.read_text()
                self.assertNotIn('\x1b', text)
                self.assertEqual(text.count('\n'), 1)
                for _ in range(40):
                    sink.emit('TOUCH', 'x' * 10000)
                self.assertLessEqual(path.stat().st_size, 2048)
                self.assertLessEqual(path.with_suffix('.log.1').stat().st_size, 2048)
                self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            finally:
                sink.close()

    def test_touch_device_opens_read_only_without_exclusive_grab(self):
        with mock.patch.object(self.events.os, 'open', return_value=17) as opened, \
             mock.patch.object(self.events, 'touch_snapshot', return_value=(0, {})):
            device = self.events.TouchDevice(Path('/dev/input/event2'))
            opened.assert_called_once_with(Path('/dev/input/event2'), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        with mock.patch.object(self.events.os, 'close'):
            device.close()
        self.assertNotIn('EVIOCGRAB', DAEMON.read_text())


    def test_viewer_reads_selected_log_and_validates_line_count(self):
        viewer = ROOT / 'nura_pmaports/rootfs/events/usr/local/bin/psyche-events'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'events with spaces.log'
            path.write_text('12:00:00 [USB] connected\n12:00:01 [KEY] Power pressed\n')
            result = subprocess.run([str(viewer), '--once', '-n', '1', '--log-file', str(path)],
                                    check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, '12:00:01 [KEY] Power pressed\n')
            result = subprocess.run([str(viewer), '-n', '-1'], capture_output=True)
            self.assertEqual(result.returncode, 2)

    def test_daemon_receives_real_datagrams_and_stops_cleanly_with_synthetic_devices(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('usb', 'udc', 'input'):
                (root / name).mkdir()
            code = """
import pathlib, socket, sys, types
source, directory = sys.argv[1:]
m = types.ModuleType('isolated_eventd')
exec(compile(pathlib.Path(source).read_text(), source, 'exec'), m.__dict__)
root = pathlib.Path(directory)
m.INPUT_SYSFS = root / 'input'
original_usb = m.UsbMonitor
m.UsbMonitor = lambda: original_usb(root / 'usb', root / 'udc')
original_socket = socket.socket
def fixture_socket(family, *args, **kwargs):
    if family == socket.AF_NETLINK:
        raise OSError('fixture has no kernel notifications')
    return original_socket(family, *args, **kwargs)
socket.socket = fixture_socket
m.run(root / 'runtime', False)
"""
            process = subprocess.Popen([sys.executable, '-c', code, str(DAEMON), str(root)],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                path = root / 'runtime/keys.sock'
                deadline = time.monotonic() + 3
                while not path.exists() and time.monotonic() < deadline and process.poll() is None:
                    time.sleep(0.01)
                self.assertTrue(path.exists())
                self.keyd.emit_hardware_key(115, 1, str(path))
                self.keyd.emit_hardware_key(115, 0, str(path))
                log = root / 'runtime/events.log'
                while time.monotonic() < deadline:
                    if log.exists() and 'VolumeUp released' in log.read_text():
                        break
                    time.sleep(0.01)
                self.assertIn('[KEY] VolumeUp pressed', log.read_text())
                self.assertIn('[KEY] VolumeUp released', log.read_text())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                process.terminate()
                out, err = process.communicate(timeout=3)
                self.assertEqual(process.returncode, 0, err.decode())
                self.assertEqual(out, b'')
                self.assertEqual(err, b'')
                self.assertFalse(path.exists())
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=3)


class EventInstall(unittest.TestCase):
    def test_overlay_install_is_idempotent_and_preserves_existing_services(self):
        from install_event_logging import FILES, install
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'etc/runlevels/default').mkdir(parents=True)
            (root / 'etc/runlevels/default/sddm').symlink_to('/etc/init.d/sddm')
            (root / 'var/cache/rc').mkdir(parents=True)
            (root / 'var/cache/rc/deptree').write_text('stale')
            install(root)
            install(root)
            self.assertEqual(os.readlink(root / 'etc/runlevels/default/psyche-eventd'), '/etc/init.d/psyche-eventd')
            self.assertEqual(os.readlink(root / 'etc/runlevels/default/sddm'), '/etc/init.d/sddm')
            self.assertFalse((root / 'var/cache/rc/deptree').exists())
            for path, mode in FILES.items():
                self.assertEqual((root / path).stat().st_mode & 0o777, mode)

    def test_installer_refuses_destination_escape(self):
        from install_event_logging import install
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'rootfs'
            root.mkdir()
            (root / 'etc').symlink_to(Path(tmp))
            with self.assertRaises(ValueError):
                install(root)

    def test_installer_refuses_symlinked_dependency_cache_directory(self):
        from install_event_logging import install
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'rootfs'
            outside = Path(tmp) / 'outside'
            outside.mkdir()
            (outside / 'deptree').write_text('keep')
            (root / 'var/cache').mkdir(parents=True)
            (root / 'var/cache/rc').symlink_to(outside)
            with self.assertRaises(ValueError):
                install(root)
            self.assertEqual((outside / 'deptree').read_text(), 'keep')

    def test_installer_refuses_deptree_symlink(self):
        from install_event_logging import install
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'rootfs'
            (root / 'var/cache/rc').mkdir(parents=True)
            (root / 'var/cache/rc/deptree').symlink_to('/tmp/outside')
            with self.assertRaises(ValueError):
                install(root)


if __name__ == '__main__':
    unittest.main()
