# SPDX-License-Identifier: GPL-3.0-only
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from install_modem_quarantine import OVERLAY, install, install_systemd


SCRIPT = ROOT / "tools/install_modem_quarantine.py"
OBSERVER = "usr/local/sbin/psyche-modem-observe"
MODULE = "usr/local/lib/psyche-modem/psyche_modem.py"
BLACKLIST = "etc/modprobe.d/psyche-modem-quarantine.conf"
NETWORK = "etc/NetworkManager/conf.d/80-psyche-modem-no-autoconnect.conf"
POLICY = "etc/psyche-modem/policy.json"


class ModemQuarantine(unittest.TestCase):
    def test_openrc_normalizes_checkout_permissions(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / ".rootfs.test/rootfs"
            for name in ("etc/apk", "etc/runlevels/default"):
                (root / name).mkdir(parents=True)
            overlay = base / "fixture"
            for name in (OBSERVER, MODULE, BLACKLIST, NETWORK, POLICY):
                source = overlay / name
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes((OVERLAY / name).read_bytes())
                source.chmod(0o664)
            with mock.patch("install_modem_quarantine.OVERLAY", overlay):
                install(root)
            for name in (OBSERVER, MODULE, BLACKLIST, NETWORK, POLICY):
                self.assertEqual(stat.S_IMODE((root / name).stat().st_mode),
                                 0o755 if name == OBSERVER else 0o644)
                self.assertEqual((root / name).read_bytes(), (overlay / name).read_bytes())

    def test_deferred_services_do_not_autostart(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / ".rootfs.test" / "rootfs"
            root.mkdir(parents=True)
            (root / "etc/apk").mkdir(parents=True)
            service_dir = root / "etc/runlevels/default"
            service_dir.mkdir(parents=True)
            for name in ("modemmanager", "rmtfs", "81voltd", "q6voiced",
                         "msm-modem-uim-selection", "msm-modem-wwan-port", "sshd"):
                target = root / f"etc/init.d/{name}"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("#!/sbin/openrc-run\n")
                (service_dir / name).symlink_to(f"/etc/init.d/{name}")
            dbus = root / "usr/share/dbus-1/system-services/org.freedesktop.ModemManager1.service"
            dbus.parent.mkdir(parents=True)
            dbus.write_text("[D-BUS Service]\n")
            install(root)
            self.assertEqual({item.name for item in service_dir.iterdir()}, {"sshd"})
            self.assertFalse(dbus.exists())
            self.assertTrue((root / "etc/psyche-modem/org.freedesktop.ModemManager1.service.disabled").is_file())
            self.assertTrue((root / "etc/psyche-modem/policy.json").is_file())


class SystemdQuarantine(unittest.TestCase):
    def fixture(self, distro="debian"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        manager = "pacman" if distro == "arch" else "dpkg"
        stage = Path(tmp.name) / f".{manager}.test"
        stage.mkdir(mode=0o700)
        root = stage / "root"
        root.mkdir(mode=0o755)
        (root / "etc/systemd/system").mkdir(parents=True)
        (root / "usr/lib/systemd/system").mkdir(parents=True)
        (root / "etc/psyche-distro").write_text(distro + "\n")
        if manager == "dpkg":
            db = root / "var/lib/dpkg"
            (db / "info").mkdir(parents=True)
            (db / "status").write_text("Package: systemd\nStatus: install ok installed\n")
            (db / "info/systemd.list").write_text("/usr/lib/systemd/system\n")
        else:
            db = root / "var/lib/pacman/local/systemd-1"
            db.mkdir(parents=True)
            (db / "desc").write_text("%NAME%\nsystemd\n\n%VERSION%\n1\n")
            (db / "files").write_text("%FILES%\nusr/lib/systemd/system/\n")
        return root

    @staticmethod
    def write(root, name, text=""):
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)
        return dest

    @staticmethod
    def snapshot(root):
        return {str(p.relative_to(root)): (p.lstat().st_mode, p.lstat().st_ino,
                os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None)
                for p in root.rglob("*")}

    def rejected(self, root, distro="debian"):
        before = self.snapshot(root)
        with self.assertRaises((OSError, ValueError)):
            install_systemd(root, distro)
        self.assertEqual(before, self.snapshot(root))

    def test_cli_stages_only_passive_payload(self):
        for distro in ("debian", "ubuntu", "arch"):
            with self.subTest(distro=distro):
                root = self.fixture(distro)
                before = self.snapshot(root)
                result = subprocess.run([sys.executable, "-B", SCRIPT, "--distro", distro, root],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                after = self.snapshot(root)
                self.assertEqual(before, {k: after[k] for k in before})
                self.assertEqual({k for k in after.keys() - before.keys() if (root / k).is_file()},
                                 {OBSERVER, MODULE, BLACKLIST, NETWORK, POLICY})
                for name in (OBSERVER, MODULE, BLACKLIST, NETWORK, POLICY):
                    self.assertEqual(stat.S_IMODE((root / name).stat().st_mode),
                                     0o755 if name == OBSERVER else 0o644)
                    if name != POLICY:
                        self.assertEqual((root / name).read_bytes(), (OVERLAY / name).read_bytes())
                self.assertEqual(json.loads((root / POLICY).read_text()), {
                    "mhi_autoload": False, "ims_autostart": False, "modemmanager_autostart": False})
                self.rejected(root, distro)

    def test_cli_preserves_openrc_default_and_requires_explicit_systemd(self):
        root = self.fixture()
        before = self.snapshot(root)
        result = subprocess.run([sys.executable, "-B", SCRIPT, root], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        with self.assertRaises(ValueError):
            install(root)
        self.assertEqual(before, self.snapshot(root))
        stage = root.parent.parent / ".rootfs.test"
        stage.mkdir(mode=0o700)
        alpine = stage / "rootfs"
        (alpine / "etc/apk").mkdir(parents=True)
        (alpine / "etc/runlevels/default").mkdir(parents=True)
        subprocess.run([sys.executable, "-B", SCRIPT, alpine], check=True)
        self.assertEqual((alpine / POLICY).read_bytes(), (OVERLAY / POLICY).read_bytes())

    def test_static_placeholders_merged_usr_and_unrelated_units_survive(self):
        root = self.fixture()
        for name in ("dev/null", "run/adduser", "usr/bin/trimsdata", "usr/libexec/qmi-proxy",
                     "etc/modules", "etc/systemd/system/name.service", "usr/lib/systemd/system/other.service"):
            self.write(root, name)
        for name in ("run/systemd/sessions", "etc/modules-load.d", "etc/systemd/system/multi-user.target.wants"):
            (root / name).mkdir(parents=True)
        (root / "run/shm").symlink_to("/dev/shm")
        (root / "lib").symlink_to("usr/lib")
        self.write(root, "etc/init.d/clock")
        (root / "etc/rc2.d").mkdir()
        (root / "etc/rc2.d/S01clock").symlink_to("../init.d/clock")
        (root / "etc/modules-load.d/modules.conf").symlink_to("../modules")
        wants = root / "etc/systemd/system/multi-user.target.wants"
        (wants / "name.service").symlink_to("../name.service")
        (wants / "other.service").symlink_to("/lib/systemd/system/other.service")
        with (root / "var/lib/dpkg/status").open("a") as out:
            out.write("\nPackage: libqmi-proxy\nStatus: install ok installed\n")
        self.write(root, "var/lib/dpkg/info/libqmi-proxy.list", "/usr/libexec/qmi-proxy\n")
        before = self.snapshot(root)
        with mock.patch("subprocess.Popen", side_effect=AssertionError("unexpected command")):
            install_systemd(root, "debian")
        after = self.snapshot(root)
        self.assertEqual(before, {k: after[k] for k in before})

    def test_rejects_unprotected_mismatched_and_aliased_roots(self):
        root = self.fixture()
        for distro in ("arch", "ubuntu", "alpine", "unknown"):
            self.rejected(root, distro)
        self.rejected(root.parent)
        alias = root.parent.parent / ".dpkg.other"
        alias.symlink_to(root.parent)
        self.rejected(alias / "root")
        root.parent.chmod(0o755)
        self.rejected(root)

    def test_rejects_active_mixed_or_unconfigured_roots(self):
        for path in ("proc/uptime", "run/systemd/private", "run/dbus/system_bus_socket", "sys/kernel/item",
                     "etc/apk/installed", "etc/runlevels/default/other", "etc/init.d/psyche-usb",
                     "var/lib/pacman/local/item", "var/lib/dpkg/updates/0001"):
            with self.subTest(path=path):
                root = self.fixture()
                self.write(root, path)
                self.rejected(root)
        root = self.fixture()
        self.write(root, "var/lib/dpkg/status", "Package: systemd\nStatus: install ok unpacked\n")
        self.rejected(root)

    def test_rejects_nested_mount(self):
        root = self.fixture()
        mounted = os.fsencode(root / "usr/local")
        with mock.patch.object(Path, "read_bytes", return_value=b"1 1 0:1 / " + mounted + b" rw - tmpfs tmpfs rw\n"):
            with self.assertRaisesRegex(ValueError, "Mounted"):
                install_systemd(root, "debian")
        self.assertFalse((root / OBSERVER).exists())

    def test_rejects_managers_units_and_activation_under_other_names(self):
        for path, text in (("usr/sbin/ModemManager", ""), ("usr/bin/imsd", ""),
                           ("usr/local/sbin/qcom-baseband-profile-manager", ""),
                           ("usr/lib/systemd/system/openimsd.service", ""),
                           ("etc/systemd/system/imsd@.service", ""),
                           ("usr/lib/systemd/system/qcom-baseband-profile-manager.service", ""),
                           ("etc/systemd/system/helper.service.d/local.conf", "ExecStart=/usr/sbin/ofonod"),
                           ("usr/local/lib/systemd/system/other.service", "BusName=org.freedesktop.ModemManager1"),
                           ("usr/share/dbus-1/system-services/custom.service", "Name=org.ofono"),
                           ("usr/local/share/dbus-1/system-services/other.service", "Exec=/usr/bin/imsd"),
                           ("etc/dbus-1/system.d/other.conf", '<allow own="org.freedesktop.ModemManager1"/>'),
                           ("etc/init.d/other", "exec /usr/sbin/rmtfs"),
                           ("usr/lib/udev/rules.d/local.rules", 'RUN+="/usr/libexec/qmi-proxy"'),
                           ("etc/modules", "mhi-pci-generic"), ("usr/lib/modules-load.d/other.conf", "mhi_pci_generic")):
            with self.subTest(path=path):
                root = self.fixture()
                self.write(root, path, text)
                self.rejected(root)

    def test_sysv_legacy_comment_still_scans_activation(self):
        root = self.fixture()
        script = self.write(root, "etc/init.d/other")
        header = b"#!/bin/sh\n# F\xfcr example\n"
        for body in (b"exec /usr/sbin/ModemManager\n", b"# \xfc ofonod\n", b"exec /bin/\xfc\n", b"#\x00\n"):
            with self.subTest(body=body):
                script.write_bytes(header + body)
                self.rejected(root)
        script.write_bytes(header + b"exit 0\n")
        install_systemd(root, "debian")
        self.assertEqual(script.read_bytes(), header + b"exit 0\n")

    def test_dbus_sibling_service_alias_is_preserved(self):
        root = self.fixture()
        base = root / "usr/share/dbus-1"
        name = "org.freedesktop.systemd1.service"
        target = self.write(base, "system-services/" + name, "[D-BUS Service]\nName=org.freedesktop.systemd1\n")
        (base / "services").mkdir()
        alias = base / "services" / name
        alias.symlink_to("../system-services/" + name)
        before = self.snapshot(base)
        install_systemd(root, "debian")
        self.assertEqual(before, self.snapshot(base))
        self.assertTrue(target.is_file())

    def test_dbus_alias_cannot_hide_owner_or_leave_checked_directories(self):
        for peer, text in (("system-services", "Name=org.freedesktop.ModemManager1\n"),
                           ("system-services", None), ("other", "Name=org.example.Other\n")):
            with self.subTest(peer=peer, text=text):
                root = self.fixture()
                base = root / "usr/share/dbus-1"
                (base / "services").mkdir(parents=True)
                if text is not None:
                    self.write(base, f"{peer}/other.service", text)
                (base / "services/other.service").symlink_to(f"../{peer}/other.service")
                self.rejected(root)

    def test_rejects_alias_to_manager_or_unchecked_service(self):
        for target in ("/usr/lib/systemd/system/ModemManager.service", "../rmtfs.service", "/opt/other.service"):
            with self.subTest(target=target):
                root = self.fixture()
                (root / "etc/systemd/system/alias.service").symlink_to(target)
                self.rejected(root)

    def test_package_ownership_without_existing_destination(self):
        for distro, listing in (("debian", "var/lib/dpkg/info/systemd.list"),
                                ("arch", "var/lib/pacman/local/systemd-1/files")):
            root = self.fixture(distro)
            self.write(root, listing, ("/" if distro == "debian" else "%FILES%\n") + NETWORK + "\n")
            self.rejected(root, distro)

    def test_refuses_conflicting_network_and_vendor_policy(self):
        for path, text in (("etc/NetworkManager/conf.d/99-local.conf", "[device-all]\nmanaged=true\n"),
                           ("etc/NetworkManager/NetworkManager.conf", "[device-local]\nmatch-device=type:wwan\n"),
                           ("usr/lib/NetworkManager/conf.d/" + Path(NETWORK).name, "custom\n"),
                           ("usr/lib/modprobe.d/" + Path(BLACKLIST).name, "custom\n")):
            with self.subTest(path=path):
                root = self.fixture()
                self.write(root, path, text)
                self.rejected(root)

    def test_rejects_package_only_manager_and_missing_package_lists(self):
        for name in ("modemmanager", "ofono", "extra"):
            with self.subTest(name=name):
                root = self.fixture()
                with (root / "var/lib/dpkg/status").open("a") as status:
                    status.write(f"\nPackage: {name}\nStatus: install ok installed\n")
                if name != "extra":
                    self.write(root, f"var/lib/dpkg/info/{name}.list", "/usr/bin/other\n")
                self.rejected(root)
        root = self.fixture("arch")
        self.write(root, "var/lib/pacman/db.lck")
        self.rejected(root, "arch")

    def test_refuses_existing_settings_and_links_before_any_write(self):
        for name in (OBSERVER, MODULE, BLACKLIST, NETWORK, POLICY):
            with self.subTest(name=name):
                root = self.fixture()
                self.write(root, name, "custom\n")
                self.rejected(root)
        for name in (OBSERVER, "usr/local", "etc/modprobe.d", "etc/NetworkManager", "etc/psyche-modem",
                     "usr/share/dbus-1", "usr/lib/systemd/system/alias.service", "var/lib/dpkg/info/other.list"):
            with self.subTest(name=name):
                root = self.fixture()
                dest = root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                outside = root.parent / "outside"
                outside.mkdir()
                dest.symlink_to(outside)
                self.rejected(root)
                self.assertEqual(list(outside.iterdir()), [])

    def test_rejects_hardlinks_and_special_files(self):
        root = self.fixture()
        outside = self.write(root.parent, "outside", "custom")
        (root / "usr/local/sbin").mkdir(parents=True)
        (root / OBSERVER).hardlink_to(outside)
        self.rejected(root)
        self.assertEqual(outside.read_text(), "custom")
        root = self.fixture()
        os.mkfifo(root / "etc/systemd/system/custom.service")
        self.rejected(root)

    def test_write_failure_removes_only_new_files(self):
        root = self.fixture()
        before = self.snapshot(root)
        with mock.patch("os.fchmod", side_effect=[None, OSError("write failure")]):
            with self.assertRaisesRegex(OSError, "write failure"):
                install_systemd(root, "debian")
        self.assertEqual(before, self.snapshot(root))


if __name__ == "__main__":
    unittest.main()
