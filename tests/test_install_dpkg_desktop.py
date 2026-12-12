# SPDX-License-Identifier: GPL-3.0-only
"""Exercise Debian desktop assembly using synthetic files and ownership only."""
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import desktop_profile
import install_dpkg_desktop as desktop


def package_status():
    return "\n".join(
        f"Package: {name}\nStatus: install ok installed\nArchitecture: arm64\nVersion: 1\n"
        for name in desktop_profile.packages("kde", "debian"))


def native_elf(needed=(), interpreter=None, machine=183):
    """Build synthetic ELF64 segments; no target code is executed by these tests."""
    strings = bytearray(b"\0")
    offsets = []
    for name in needed:
        offsets.append(len(strings))
        strings.extend(name.encode("ascii") + b"\0")
    phnum = 2 + (interpreter is not None)
    payload_offset = 64 + 56 * phnum
    address = 0x400000
    dynamic = b"".join(struct.pack("<qQ", tag, value) for tag, value in (
        *((1, offset) for offset in offsets),
        (5, address + payload_offset), (10, len(strings)), (0, 0)))
    dynamic_offset = payload_offset + len(strings)
    interpreter_offset = dynamic_offset + len(dynamic)
    raw_interpreter = interpreter.encode("ascii") + b"\0" if interpreter else b""
    size = interpreter_offset + len(raw_interpreter)
    header = struct.pack("<16sHHIQQQIHHHHHH", b"\x7fELF\x02\x01\x01" + b"\0" * 9,
                         3, machine, 1, 0, 64, 0, 0, 64, 56, phnum, 0, 0, 0)
    segments = [(1, 5, 0, address, address, size, size, 4096),
                (2, 4, dynamic_offset, address + dynamic_offset,
                 address + dynamic_offset, len(dynamic), len(dynamic), 8)]
    if interpreter is not None:
        segments.append((3, 4, interpreter_offset, address + interpreter_offset,
                         address + interpreter_offset, len(raw_interpreter),
                         len(raw_interpreter), 1))
    return (header + b"".join(struct.pack("<IIQQQQQQ", *segment) for segment in segments)
            + strings + dynamic + raw_interpreter)


class AccountInputTests(unittest.TestCase):
    def test_accounts_default_to_locked_passwords(self):
        account = desktop.desktop_account({})
        self.assertEqual((account["user"], account["uid"], account["gid"], account["home"]),
                         ("psyche", 1000, 1000, "/home/psyche"))
        self.assertEqual(account["password"], "!")
        self.assertEqual(desktop.password_field(""), "!")

    def test_custom_identity_uses_generic_environment_inputs(self):
        account = desktop.desktop_account({"PSYCHE_DESKTOP_USER": "tablet",
                                           "PSYCHE_DESKTOP_UID": "1200",
                                           "PSYCHE_DESKTOP_GID": "1300"})
        self.assertEqual(account["home"], "/home/tablet")
        self.assertEqual(account["uid"], 1200)
        self.assertEqual(account["gid"], 1300)
        mtp = desktop.mtp_settings(account)
        self.assertIn("default_uid 1200\n", mtp)
        self.assertIn("default_gid 1300\n", mtp)
        self.assertIn('storage "/home/tablet/MTP"', mtp)
        self.assertNotIn("/home/psyche/", mtp)

    def test_bad_account_names_ids_and_passwords_fail(self):
        for value in ("root", "sddm", "nobody", "../bad", "a:b", "a\nb", "user name"):
            with self.subTest(user=value), self.assertRaises(ValueError):
                desktop.desktop_account({"PSYCHE_DESKTOP_USER": value})
        for variable in ("PSYCHE_DESKTOP_UID", "PSYCHE_DESKTOP_GID"):
            for value in ("0", "999", "60000", "bad"):
                with self.subTest(variable=variable, value=value), self.assertRaises(ValueError):
                    desktop.desktop_account({variable: value})
        for value in ("plaintext", "", "hash:extra", "$6$bad\nroot:hash"):
            if value:
                with self.subTest(password=value), self.assertRaises(ValueError):
                    desktop.password_field(value)
        self.assertEqual(desktop.password_field("$y$j9T$example$synth"),
                         "$y$j9T$example$synth")


class ConfiguredPackageTests(unittest.TestCase):
    def test_all_native_packages_must_be_fully_configured(self):
        self.assertEqual(desktop.configured_package_errors(package_status()), [])
        for replacement in ("unpacked", "half-configured", "triggers-pending"):
            status = package_status().replace("install ok installed", f"install ok {replacement}", 1)
            with self.subTest(state=replacement):
                self.assertTrue(desktop.configured_package_errors(status))

    def test_foreign_architecture_and_pending_triggers_fail(self):
        status = package_status().replace("Architecture: arm64", "Architecture: amd64", 1)
        self.assertTrue(desktop.configured_package_errors(status))
        for field in ("Triggers-Pending", "Triggers-Awaited"):
            status = package_status().replace("Version: 1", f"Version: 1\n{field}: update", 1)
            with self.subTest(field=field):
                self.assertTrue(desktop.configured_package_errors(status))

    def test_removed_package_stanzas_do_not_require_first_boot(self):
        status = package_status() + ("\nPackage: removed\nStatus: deinstall ok config-files\n"
                                     "Architecture: amd64\nVersion: 1\n")
        self.assertEqual(desktop.configured_package_errors(status), [])

    def test_missing_required_package_or_duplicate_native_record_fails(self):
        status = package_status().replace("Package: sddm\n", "Package: unrelated\n")
        self.assertTrue(desktop.configured_package_errors(status))
        status = package_status() + ("\nPackage: sddm\nStatus: install ok installed\n"
                                     "Architecture: arm64\nVersion: 1\n")
        self.assertTrue(desktop.configured_package_errors(status))


class SyntheticDesktopTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.root.chmod(0o755)
        owners = self.owners = {}

        class OwnedTree(desktop.RootTree):
            def stat(self, path):
                metadata = super().stat(path)
                return ((metadata[0], *owners.get(self.path(path), (0, 0)))
                        if metadata is not None else None)

        self.tree = OwnedTree(self.root)
        for function in ("chown", "lchown"):
            patcher = mock.patch.object(desktop.os, function,
                                        side_effect=lambda path, uid, gid: owners.__setitem__(
                                            Path(path), (uid, gid)))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.put("/usr/lib/os-release", 'ID=debian\nVERSION_CODENAME="trixie"\n')
        self.put("/var/lib/dpkg/status", package_status())
        self.put("/etc/passwd", "root:x:0:0:root:/root:/bin/sh\n"
                 "sddm:x:123:126:SDDM:/var/lib/sddm:/bin/false\n"
                 "fastrpc:x:257:267:FastRPC:/nonexistent:/usr/sbin/nologin\n")
        self.put("/etc/group", "root:x:0:\nsddm:x:126:\nvideo:x:44:\nrender:x:107:\n"
                 "input:x:108:\naudio:x:29:\nshadow:x:42:\nfastrpc:x:267:\n")
        self.put("/etc/shadow", "root:!:20000:0:99999:7:::\nsddm:!:20000:0:99999:7:::\n"
                 "fastrpc:!:20000:0:99999:7:::\n", 0o640)
        self.put("/etc/gshadow", "root:!::\nsddm:!::\nvideo:!::\nrender:!::\n"
                 "input:!::\naudio:!::\nshadow:!::\nfastrpc:!::\n", 0o640)
        for name in ("shadow", "gshadow"):
            self.owners[self.root / "etc" / name] = (0, 42)
        self.put("/usr/share/wayland-sessions/plasma.desktop",
                 "[Desktop Entry]\nType=Application\n"
                 "Exec=/usr/lib/aarch64-linux-gnu/libexec/plasma-dbus-run-session-if-needed "
                 "/usr/bin/startplasma-wayland\n")
        self.put("/usr/share/applications/com.github.maliit.keyboard.desktop",
                 "[Desktop Entry]\nX-KDE-Wayland-VirtualKeyboard=true\n")
        self.put("/etc/pam.d/common-session", "session optional pam_systemd.so\n")
        for name in ("sddm", "sddm-autologin"):
            self.put(f"/etc/pam.d/{name}", "@include common-session\n")
        for path in ("/usr/bin/startplasma-wayland", "/usr/bin/kwin_wayland",
                     "/usr/bin/sddm", "/usr/bin/dash"):
            self.put(path, "#!/bin/sh\nexit 0\n", 0o755)
        for path in ("/usr/lib/aarch64-linux-gnu/security/pam_systemd.so",
                     "/usr/lib/aarch64-linux-gnu/libEGL_mesa.so.0.0.0",
                     "/usr/lib/aarch64-linux-gnu/libgbm.so.1",
                     "/usr/lib/aarch64-linux-gnu/libinput.so.10",
                     "/usr/lib/systemd/system/sddm.service",
                     "/usr/lib/systemd/system/systemd-logind.service",
                     "/usr/lib/systemd/system/graphical.target",
                     "/usr/lib/systemd/system/user@.service",
                     "/usr/lib/systemd/system/user-runtime-dir@.service",
                     "/usr/lib/systemd/system/systemd-user-sessions.service",
                     "/usr/lib/systemd/user/dbus.socket",
                     "/usr/lib/systemd/user/pipewire.service",
                     "/usr/lib/systemd/user/pipewire-pulse.service",
                     "/usr/lib/systemd/user/wireplumber.service",
                     "/usr/share/sddm/themes/breeze/metadata.desktop"):
            self.put(path, "synthetic runtime fixture\n")
        self.link("/bin", "usr/bin")
        self.link("/lib", "usr/lib")
        self.link("/usr/bin/sh", "dash")
        self.link("/etc/os-release", "/usr/lib/os-release")
        self.link("/usr/lib/aarch64-linux-gnu/libEGL_mesa.so.0", "libEGL_mesa.so.0.0.0")
        self.sensor_runtime()

    def sensor_runtime(self):
        libraries = {
            "/usr/lib/aarch64-linux-gnu/libc.so.6": (),
            "/usr/lib/aarch64-linux-gnu/libglib-2.0.so.0": ("libc.so.6",),
            "/usr/lib/libhexagonrpc.so.0.5": ("libc.so.6",),
            "/usr/lib/libssc.so.2": ("libhexagonrpc.so.0", "libglib-2.0.so.0"),
        }
        for path, needed in libraries.items():
            self.put(path, native_elf(needed))
        for name in ("libhexagonrpc.so", "libhexagonrpc.so.0"):
            self.link("/usr/lib/" + name, "libhexagonrpc.so.0.5")
        self.link("/usr/lib/libssc.so", "libssc.so.2")
        self.put("/usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1", native_elf(), 0o755)
        self.link("/usr/lib/ld-linux-aarch64.so.1", "aarch64-linux-gnu/ld-linux-aarch64.so.1")
        programs = ("/usr/bin/python3.13", "/usr/bin/systemctl", "/usr/bin/gdbus",
                    "/usr/bin/qrtr-lookup", "/usr/bin/hexagonrpcd", "/usr/bin/qrtr-ns",
                    "/usr/libexec/iio-sensor-proxy", "/usr/lib/polkit-1/polkitd",
                    "/usr/bin/dbus-daemon")
        for path in programs:
            needed = ("libssc.so.2",) if path.endswith("iio-sensor-proxy") else ("libc.so.6",)
            self.put(path, native_elf(needed, "/lib/ld-linux-aarch64.so.1"), 0o755)
        self.link("/usr/bin/python3", "python3.13")
        modules = (
            "os.py", "stat.py", "posixpath.py", "genericpath.py", "abc.py", "io.py",
            "_collections_abc.py", "_weakrefset.py", "_sitebuiltins.py", "site.py",
            "subprocess.py", "selectors.py", "signal.py", "threading.py", "locale.py",
            "contextlib.py", "types.py", "warnings.py", "functools.py", "operator.py",
            "reprlib.py", "enum.py", "copyreg.py", "weakref.py", "keyword.py", "codecs.py",
            "encodings/__init__.py", "encodings/aliases.py", "encodings/utf_8.py",
            "collections/__init__.py", "collections/abc.py", "re/__init__.py",
            "re/_compiler.py", "re/_parser.py", "re/_constants.py", "re/_casefix.py")
        for module in modules:
            self.put("/usr/lib/python3.13/" + module, "# Synthetic Python runtime module.\n")
        for module in ("_posixsubprocess", "fcntl", "select", "math"):
            self.put("/usr/lib/python3.13/lib-dynload/" + module +
                     ".cpython-313-aarch64-linux-gnu.so", native_elf(("libc.so.6",)))
        for unit, program in (
                ("iio-sensor-proxy.service", "/usr/libexec/iio-sensor-proxy"),
                ("polkit.service", "/usr/lib/polkit-1/polkitd"),
                ("qrtr-ns.service", "/usr/bin/qrtr-ns"),
                ("dbus.service", "/usr/bin/dbus-daemon")):
            self.put("/usr/lib/systemd/system/" + unit,
                     "[Unit]\nDescription=Synthetic sensor prerequisite\n"
                     f"[Service]\nExecStart={program}\n")
        for path in ("persist/registry/registry/example.json", "registry/example.json"):
            self.put(desktop.SENSOR_ROOT + "/" + path, '{"synthetic": true}\n')
        self.put(desktop.SENSOR_ROOT + "/persist/registry/sns_reg_version", "1\n")

    def fixture_path(self, path):
        file = self.root / path.lstrip("/")
        missing = [parent for parent in file.parents if not parent.exists()]
        file.parent.mkdir(parents=True, exist_ok=True)
        for parent in missing:
            parent.chmod(0o755)
        return file

    def put(self, path, data, mode=0o644):
        file = self.fixture_path(path)
        file.write_bytes(data.encode() if isinstance(data, str) else data)
        file.chmod(mode)

    def link(self, path, target):
        self.fixture_path(path).symlink_to(target)

    def install(self, environment=None, profile="kde"):
        with mock.patch.object(desktop, "RootTree", return_value=self.tree):
            desktop.install(self.root, profile, environment or {})

    def audit(self, environment=None):
        environment = environment or {}
        desktop.audit_desktop(self.tree.read, self.tree.stat, self.tree.link,
                              desktop.desktop_account(environment),
                              environment.get("PSYCHE_ROOT_PASSWORD_HASH", ""), self.tree.children)

    def test_install_and_audit_keep_dynamic_daemon_ids_and_locked_accounts(self):
        self.install()
        self.audit()
        self.assertEqual(self.tree.stat("/var/lib/sddm"), (0o750, 123, 126))
        self.assertEqual(self.tree.stat("/home/psyche/.config/plasma-workspace/env"),
                         (0o755, 1000, 1000))
        self.assertEqual(self.tree.stat("/etc/shadow"), (0o640, 0, 42))
        self.assertEqual(self.tree.stat("/etc/gshadow"), (0o640, 0, 42))
        shadow = desktop.account_records(self.tree.read("/etc/shadow").decode(), 9)
        self.assertEqual(shadow["root"][1], "!")
        self.assertEqual(shadow["psyche"][1], "!")
        self.assertIn(b"DisplayServer=wayland\n", self.tree.read("/etc/sddm.conf"))
        self.assertIn(b"Session=plasma.desktop\n", self.tree.read("/etc/sddm.conf"))
        self.assertEqual(self.tree.link("/etc/systemd/system/display-manager.service"),
                         "/usr/lib/systemd/system/sddm.service")

    def test_custom_user_and_hashes_are_installed_and_checked_exactly(self):
        environment = {"PSYCHE_DESKTOP_USER": "tablet", "PSYCHE_DESKTOP_UID": "1200",
                       "PSYCHE_DESKTOP_GID": "1300", "PSYCHE_DESKTOP_PASSWORD_HASH": "$6$user$synth",
                       "PSYCHE_ROOT_PASSWORD_HASH": "$6$root$synth"}
        self.install(environment)
        self.audit(environment)
        self.assertEqual(self.tree.stat("/home/tablet/Pictures"), (0o755, 1200, 1300))
        self.assertIn(b"User=tablet\n", self.tree.read("/etc/sddm.conf"))
        self.assertIn(b"default_uid 1200\n", self.tree.read("/etc/umtprd/umtprd.conf"))
        self.assertIn(b"default_gid 1300\n", self.tree.read("/etc/umtprd/umtprd.conf"))
        changed = dict(environment, PSYCHE_ROOT_PASSWORD_HASH="$6$other$synth")
        with self.assertRaisesRegex(ValueError, "root shadow password"):
            self.audit(changed)
        changed = dict(environment, PSYCHE_DESKTOP_PASSWORD_HASH="$6$other$synth")
        with self.assertRaisesRegex(ValueError, "tablet shadow password"):
            self.audit(changed)

    def test_console_also_writes_the_requested_root_password(self):
        self.install({"PSYCHE_ROOT_PASSWORD_HASH": "$6$root$synth"}, "console")
        self.assertIn(b"root:$6$root$synth:", self.tree.read("/etc/shadow"))
        self.assertNotIn(b"psyche:", self.tree.read("/etc/passwd"))
        self.install({}, "console")
        self.assertIn(b"root:!:", self.tree.read("/etc/shadow"))

    def test_reinstall_is_idempotent_for_users_and_groups(self):
        self.install()
        expected = [self.tree.read(path) for path in ("/etc/passwd", "/etc/group", "/etc/gshadow")]
        self.install()
        self.assertEqual(expected, [self.tree.read(path) for path in
                                    ("/etc/passwd", "/etc/group", "/etc/gshadow")])
        self.audit()

    def test_migrated_user_settings_and_private_modes_survive_reinstall(self):
        self.install()
        path = "/home/psyche/.config/powerdevilrc"
        self.tree.write(path, "[AC][DPMSControl]\nidleTime=300\n", 0o600, (1000, 1000))
        self.tree.directory("/home/psyche", 0o700, (1000, 1000))
        self.install()
        self.assertEqual(self.tree.read(path), b"[AC][DPMSControl]\nidleTime=300\n")
        self.assertEqual(self.tree.stat(path), (0o600, 1000, 1000))
        self.assertEqual(self.tree.stat("/home/psyche"), (0o700, 1000, 1000))
        self.audit()
        self.tree.write(path, "custom settings\n", 0o666, (1000, 1000))
        with self.assertRaisesRegex(ValueError, "mode/owner"):
            self.audit()

    def test_desktop_audit_rejects_missing_pam_mesa_and_audio_runtime(self):
        self.install()
        for path in ("/etc/pam.d/common-session", "/usr/lib/aarch64-linux-gnu/libgbm.so.1",
                     "/usr/lib/systemd/user/pipewire.service",
                     "/usr/share/wayland-sessions/plasma.desktop"):
            file = self.tree.path(path)
            original = file.read_bytes()
            file.write_bytes(b"invalid\n")
            if path.endswith((".so.1", ".service")):
                parked = file.with_name(file.name + ".test-backup")
                file.rename(parked)
                with self.subTest(path=path), self.assertRaises(ValueError):
                    self.audit()
                parked.rename(file)
            else:
                with self.subTest(path=path), self.assertRaises(ValueError):
                    self.audit()
            file.write_bytes(original)

    def test_sensor_state_uses_dynamic_fastrpc_ids_and_preserves_payload(self):
        path = desktop.SENSOR_ROOT + "/persist/registry/registry/example.json"
        file = self.tree.path(path)
        payload = file.read_bytes()
        file.chmod(0o400)
        self.install()
        self.audit()
        self.assertEqual(file.read_bytes(), payload)
        self.assertEqual(self.tree.stat(path), (0o600, 257, 267))
        for root in desktop.SENSOR_STATE:
            self.assertEqual(self.tree.stat(root), (0o755, 257, 267))
        self.assertEqual(self.tree.stat(desktop.SENSOR_HELPER), (0o755, 0, 0))

    def test_sensor_audit_rejects_missing_python_and_native_dependencies(self):
        self.install()
        paths = {
            "/usr/lib/python3.13/subprocess.py": "Missing/unreadable Python sensor module",
            "/usr/lib/python3.13/lib-dynload/select.cpython-313-aarch64-linux-gnu.so":
                "Missing Python native sensor module",
            "/usr/lib/aarch64-linux-gnu/libc.so.6": "Unresolved native sensor dependency",
        }
        for path, message in paths.items():
            with self.subTest(path=path):
                file = self.tree.path(path)
                parked = file.with_name(file.name + ".test-backup")
                file.rename(parked)
                try:
                    with self.assertRaisesRegex(ValueError, message):
                        self.audit()
                finally:
                    parked.rename(file)

    def test_sensor_audit_rejects_foreign_and_truncated_native_programs(self):
        self.install()
        for data, message in (
                (native_elf(("libc.so.6",), "/lib/ld-linux-aarch64.so.1", machine=62),
                 "native ELF64 little-endian AArch64"),
                (b"truncated", "Missing/truncated sensor ELF")):
            with self.subTest(message=message):
                self.put("/usr/bin/python3.13", data, 0o755)
                with self.assertRaisesRegex(ValueError, message):
                    self.audit()

    def test_sensor_audit_rejects_conflicting_external_library_candidates(self):
        self.install()
        self.put("/usr/lib/aarch64-linux-gnu/libssc.so.2", native_elf(("libc.so.6",)))
        with self.assertRaisesRegex(ValueError, "Sensor library candidates disagree"):
            self.audit()

    def test_sensor_udev_checks_earlier_final_permissions(self):
        path = "/etc/udev/rules.d/00-before-fastrpc.rules"
        self.put(path, 'KERNEL=="fastrpc-*", GROUP="root", MODE="0600"\n')
        self.install()
        self.audit()
        self.put(path, 'KERNEL=="fastrpc-*", GROUP:="root", MODE:="0600"\n')
        with self.assertRaisesRegex(ValueError, "Earlier udev final permission assignment"):
            self.audit()

    def test_sensor_state_symlinks_fail_before_account_writes(self):
        before = self.tree.read("/etc/passwd")
        self.link(desktop.SENSOR_ROOT + "/persist/registry/redirect", "/etc/passwd")
        with self.assertRaisesRegex(ValueError, "Sensor state must not contain symlinks"):
            self.install()
        self.assertEqual(self.tree.read("/etc/passwd"), before)

    def test_sensor_runtime_directories_must_be_traversable_by_fastrpc(self):
        self.tree.path("/usr/libexec").chmod(0o700)
        with self.assertRaisesRegex(ValueError, "Sensor runtime directory is not traversable"):
            self.install()

    def test_sensor_audit_rejects_changed_recovery_policy(self):
        self.install()
        self.audit()
        path = "/etc/systemd/system/iio-sensor-proxy.service.d/90-psyche-recovery.conf"
        file = self.tree.path(path)
        original = file.read_bytes()
        for setting, changed in ((b"Restart=always", b"Restart=on-failure"),
                                 (b"Restart=always", b"Restart=no"),
                                 (b"RestartSec=5", b"RestartSec=0"),
                                 (b"StartLimitIntervalSec=60", b"StartLimitIntervalSec=0"),
                                 (b"StartLimitBurst=3", b"StartLimitBurst=0")):
            with self.subTest(setting=setting):
                self.assertIn(setting, original)
                file.write_bytes(original.replace(setting, changed))
                with self.assertRaisesRegex(ValueError, "Unmodelled sensor service drop-in directive"):
                    self.audit()
        file.write_bytes(original)
        self.audit()

    def test_sensor_prerequisite_cannot_replace_the_loader_environment(self):
        self.put("/usr/lib/systemd/system/iio-sensor-proxy.service",
                 "[Service]\nExecStart=/usr/libexec/iio-sensor-proxy\n"
                 "Environment=LD_LIBRARY_PATH=/custom\n")
        with self.assertRaisesRegex(ValueError, "Sensor loader/command environment"):
            self.install()

    def test_desktop_audit_rejects_settings_permissions_and_firstboot_escape(self):
        self.install()
        file = self.tree.path("/etc/sddm.conf")
        original = file.read_bytes()
        file.write_bytes(original.replace(b"DisplayServer=wayland", b"DisplayServer=x11"))
        with self.assertRaisesRegex(ValueError, "settings differ"):
            self.audit()
        file.write_bytes(original)
        self.owners[self.root / "var/lib/sddm"] = (105, 27)
        with self.assertRaisesRegex(ValueError, "SDDM home"):
            self.audit()
        self.owners[self.root / "var/lib/sddm"] = (123, 126)
        self.put("/etc/systemd/system/psyche-dpkg-configure.service", "[Service]\n")
        with self.assertRaisesRegex(ValueError, "first boot"):
            self.audit()

    def test_installer_rejects_wrong_distro_and_unconfigured_package(self):
        self.put("/usr/lib/os-release", "ID=ubuntu\nVERSION_CODENAME=noble\n")
        with self.assertRaisesRegex(ValueError, "Debian Trixie"):
            self.install()
        self.put("/usr/lib/os-release", "ID=debian\nVERSION_CODENAME=trixie\n")
        self.put("/var/lib/dpkg/status", package_status().replace("install ok installed",
                                                               "install ok unpacked", 1))
        with self.assertRaisesRegex(ValueError, "fully configured"):
            self.install()

    def test_root_relative_links_cannot_escape_or_loop(self):
        self.assertEqual(self.tree.path("/etc/os-release"), self.root / "usr/lib/os-release")
        self.assertEqual(self.tree.path("/lib/aarch64-linux-gnu/libEGL_mesa.so.0"),
                         self.root / "usr/lib/aarch64-linux-gnu/libEGL_mesa.so.0.0.0")
        self.link("/loop", "/loop")
        with self.assertRaisesRegex(ValueError, "symlink loop"):
            self.tree.path("/loop/file")
        with self.assertRaisesRegex(ValueError, "escapes its root"):
            self.tree.path("/../../outside")

    def test_user_home_symlinks_are_rejected_before_account_changes(self):
        self.link("/home/psyche", "/root")
        before = self.tree.read("/etc/passwd")
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            self.install()
        self.assertEqual(before, self.tree.read("/etc/passwd"))

    def test_personal_settings_symlinks_are_rejected_before_account_changes(self):
        self.link("/home/psyche/.config/powerdevilrc", "/etc/passwd")
        before = self.tree.read("/etc/passwd")
        with self.assertRaisesRegex(ValueError, "settings must not be a symlink"):
            self.install()
        self.assertEqual(before, self.tree.read("/etc/passwd"))


if __name__ == "__main__":
    unittest.main()
