# SPDX-License-Identifier: GPL-3.0-only
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import desktop_profile
import distro_profile


DEBIAN_FAMILY_ADAPTERS = ["tools/build_mainline_rootfs_dpkg.sh",
                          "tools/audit_dpkg_rootfs.py"]
PACMAN_ADAPTERS = ["tools/build_mainline_rootfs_pacman.sh",
                   "tools/audit_pacman_rootfs.py"]


class DistroRegistry(unittest.TestCase):
    def test_alpine_is_the_default_and_stays_buildable(self):
        self.assertEqual(distro_profile.DEFAULT_DISTRO, "alpine")
        self.assertEqual(tuple(distro_profile.DISTROS),
                         ("alpine", "debian", "ubuntu", "arch"))
        self.assertTrue(distro_profile.buildable("alpine"))
        self.assertEqual(distro_profile.missing_adapters("alpine"), [])

    def test_alpine_keeps_graphical_profiles_and_previews_default_to_console(self):
        self.assertEqual(distro_profile.desktops("alpine"),
                         ["kde", "plasma-mobile", "xfce", "gnome"])
        self.assertEqual(distro_profile.default_desktop("alpine"), "kde")
        self.assertEqual(distro_profile.desktops("debian"), ["console", "kde"])
        self.assertEqual(distro_profile.default_desktop("debian"), "console")
        self.assertEqual(distro_profile.validate_desktop("debian", "kde")["rootfs_size"],
                         "8192M")
        self.assertEqual(distro_profile.desktops("ubuntu"), ["console", "gnome"])
        for name in ("ubuntu", "arch"):
            with self.subTest(distro=name):
                if name == "arch":
                    self.assertEqual(distro_profile.desktops(name), ["console"])
                self.assertEqual(distro_profile.default_desktop(name), "console")
                distro_profile.validate_desktop(name, "console")
                with self.assertRaisesRegex(ValueError, "desktop 'kde' is unavailable"):
                    distro_profile.validate_desktop(name, "kde")

    def test_families_group_the_packaging_model(self):
        self.assertEqual(distro_profile.family("alpine"), "alpine")
        self.assertEqual(distro_profile.family("debian"), "debian")
        self.assertEqual(distro_profile.family("ubuntu"), "debian")
        self.assertEqual(distro_profile.family("arch"), "arch")
        self.assertEqual(distro_profile.family_members("ubuntu"), ["debian", "ubuntu"])
        self.assertEqual(distro_profile.family_members("arch"), ["arch"])

    def test_debian_family_shares_one_adapter_pair(self):
        for key in ("rootfs_builder", "rootfs_auditor"):
            with self.subTest(key=key):
                self.assertEqual(distro_profile.DISTROS["debian"][key],
                                 distro_profile.DISTROS["ubuntu"][key])

    def test_systemd_distributions_share_one_supervision_tree(self):
        systemd = [name for name in distro_profile.DISTROS
                   if distro_profile.DISTROS[name]["init_system"] == "systemd"]
        self.assertEqual(systemd, ["debian", "ubuntu", "arch"])
        self.assertEqual({distro_profile.service_assets(name) for name in systemd},
                         {"services/systemd"})
        self.assertEqual(distro_profile.service_assets("alpine"), "services/openrc")

    def test_family_members_may_not_diverge_on_the_adapter(self):
        broken = dict(distro_profile.DISTROS["ubuntu"],
                      rootfs_auditor="tools/audit_ubuntu_rootfs.py")
        with mock.patch.dict(distro_profile.DISTROS, {"ubuntu": broken}):
            with self.assertRaises(ValueError) as caught:
                distro_profile.validate("ubuntu")
        self.assertIn("disagrees with debian on rootfs_auditor", str(caught.exception))

    def test_init_system_members_may_not_diverge_on_the_assets(self):
        broken = dict(distro_profile.DISTROS["arch"],
                      service_assets="services/systemd-arch")
        with mock.patch.dict(distro_profile.DISTROS, {"arch": broken}):
            with self.assertRaises(ValueError) as caught:
                distro_profile.validate("arch")
        self.assertIn("disagree with debian on service_assets", str(caught.exception))

    def test_every_registered_distribution_validates(self):
        for name in distro_profile.DISTROS:
            with self.subTest(distro=name):
                entry = distro_profile.validate(name)
                self.assertIn(entry["status"], distro_profile.STATUSES)
                self.assertIn(entry["init_system"], distro_profile.INIT_SYSTEMS)
                self.assertIn(entry["package_manager"], distro_profile.PACKAGE_MANAGERS)
                self.assertTrue(entry["desktops"])

    def test_declared_desktops_are_known_profiles(self):
        for name in distro_profile.DISTROS:
            with self.subTest(distro=name):
                declared = set(distro_profile.desktops(name))
                self.assertLessEqual(declared, set(desktop_profile.PROFILES))

    def test_unknown_distribution_is_rejected(self):
        with self.assertRaises(ValueError) as caught:
            distro_profile.validate("fedora")
        self.assertIn("unsupported distribution", str(caught.exception))

    def test_scaffolds_cannot_assemble_and_name_what_is_missing(self):
        # No registered adapter is a scaffold any more, so the state is exercised
        # through a synthetic entry: the registry still has to refuse one, name
        # the missing files and point at the default distribution.
        scaffold = dict(distro_profile.DISTROS["arch"], status="scaffold",
                        rootfs_builder="tools/build_mainline_rootfs_absent.sh",
                        rootfs_auditor="tools/audit_absent_rootfs.py")
        with mock.patch.dict(distro_profile.DISTROS, {"arch": scaffold}):
            self.assertFalse(distro_profile.buildable("arch"))
            self.assertEqual(distro_profile.missing_adapters("arch"),
                             ["tools/build_mainline_rootfs_absent.sh",
                              "tools/audit_absent_rootfs.py"])
            with self.assertRaises(ValueError) as caught:
                distro_profile.require_buildable("arch")
        message = str(caught.exception)
        self.assertIn("scaffold", message)
        self.assertIn("alpine", message)

    def test_supported_distribution_may_not_omit_an_adapter(self):
        broken = dict(distro_profile.DISTROS["alpine"],
                      rootfs_auditor="tools/missing_auditor.py")
        with mock.patch.dict(distro_profile.DISTROS, {"alpine": broken}):
            with self.assertRaises(ValueError) as caught:
                distro_profile.validate("alpine")
        self.assertIn("missing tools/missing_auditor.py", str(caught.exception))

    def test_missing_service_assets_are_rejected(self):
        broken = dict(distro_profile.DISTROS["alpine"],
                      service_assets="services/absent")
        with mock.patch.dict(distro_profile.DISTROS, {"alpine": broken}):
            with self.assertRaises(ValueError) as caught:
                distro_profile.validate("alpine")
        self.assertIn("missing service assets", str(caught.exception))

    def test_missing_usb_service_is_rejected_for_every_status(self):
        for name in distro_profile.DISTROS:
            with self.subTest(distro=name):
                broken = dict(distro_profile.DISTROS[name],
                              usb_service="etc/absent.service")
                with mock.patch.dict(distro_profile.DISTROS, {name: broken}):
                    with self.assertRaises(ValueError) as caught:
                        distro_profile.validate(name)
                self.assertIn("missing USB service", str(caught.exception))


class DistroCommandLine(unittest.TestCase):
    def run_cli(self, *arguments):
        return subprocess.run([sys.executable, str(ROOT / "tools/distro_profile.py"),
                               *arguments], capture_output=True, text=True)

    def test_list_reports_every_distribution_and_its_buildability(self):
        result = self.run_cli("list")
        self.assertEqual(result.returncode, 0, result.stderr)
        listed = {entry["name"]: entry for entry in json.loads(result.stdout)}
        self.assertEqual(set(listed), {"alpine", "debian", "ubuntu", "arch"})
        self.assertTrue(listed["alpine"]["buildable"])
        self.assertEqual(listed["alpine"]["status"], "supported")
        for name in ("debian", "ubuntu"):
            with self.subTest(distro=name):
                self.assertTrue(listed[name]["buildable"])
                self.assertEqual(listed[name]["status"], "preview")
                self.assertEqual(listed[name]["missing_adapters"], [])
                self.assertEqual(listed[name]["init_system"], "systemd")
        with self.subTest(distro="arch"):
            self.assertTrue(listed["arch"]["buildable"])
            self.assertEqual(listed["arch"]["status"], "preview")
            self.assertEqual(listed["arch"]["missing_adapters"], [])
            self.assertEqual(listed["arch"]["init_system"], "systemd")
            self.assertEqual(listed["arch"]["package_manager"], "pacman")

    def test_property_returns_resolved_paths(self):
        for key in ("service_assets", "rootfs_builder", "rootfs_auditor", "usb_service"):
            with self.subTest(key=key):
                result = self.run_cli("property", "alpine", key)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.strip().startswith(str(ROOT)))

    def test_every_registered_distribution_can_be_assembled(self):
        # The registry keeps a scaffold state for future families; none of the
        # four registered targets is one, so every name has to pass the gate.
        for name in distro_profile.DISTROS:
            with self.subTest(distro=name):
                self.assertTrue(distro_profile.buildable(name))
                self.assertEqual(distro_profile.missing_adapters(name), [])
                result = self.run_cli("require-buildable", name)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_preview_assembles_but_states_what_it_does_not_claim(self):
        for name in ("debian", "ubuntu", "arch"):
            with self.subTest(distro=name):
                self.assertTrue(distro_profile.buildable(name))
                self.assertEqual(distro_profile.missing_adapters(name), [])
                result = self.run_cli("require-buildable", name)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("preview", result.stderr)
                # A preview image already installs and audits the shared board
                # userspace, so the note names only what is genuinely missing.
                self.assertIn("sensors and NFC", result.stderr)
                self.assertIn("boot-success services are installed", result.stderr)

    def test_a_preview_adapter_still_has_to_exist(self):
        # The whole family points at the absent assembler: a single member would
        # be rejected by the family-consistency rule instead, which is a
        # different (also correct) failure.
        broken = {name: dict(distro_profile.DISTROS[name],
                             rootfs_builder="tools/build_mainline_rootfs_absent.sh")
                  for name in ("debian", "ubuntu")}
        with mock.patch.dict(distro_profile.DISTROS, broken):
            with self.assertRaises(ValueError) as caught:
                distro_profile.validate("ubuntu")
            self.assertIn("missing tools/build_mainline_rootfs_absent.sh",
                          str(caught.exception))
            self.assertFalse(distro_profile.buildable("ubuntu"))

    def test_validate_reports_the_state_so_a_preview_is_not_mistaken_for_ready(self):
        supported = self.run_cli("validate", "alpine")
        self.assertEqual(supported.returncode, 0, supported.stderr)
        self.assertIn("supported", supported.stdout)
        preview = self.run_cli("validate", "arch")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("preview", preview.stdout)
        self.assertIn("arch/systemd/pacman", preview.stdout)

    def test_unknown_property_fails_instead_of_printing_a_blank_line(self):
        result = self.run_cli("property", "alpine", "nonexistent")
        self.assertEqual(result.returncode, 1)
        self.assertIn("[FAIL]", result.stderr)


class SupervisionContract(unittest.TestCase):
    """The shared layer must be installed by every adapter, not forked."""

    def test_alpine_installs_the_shared_gadget_sources(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        for rel in ("usr/local/sbin/psyche-usb-gadget",
                    "usr/local/sbin/psyche-serial-console",
                    "etc/umtprd/umtprd.conf"):
            with self.subTest(file=rel):
                self.assertIn(f'$shared/{rel}', build)
        self.assertIn('shared="$ROOT_DIR/shared/rootfs"', build)
        self.assertIn('services="$ROOT_DIR/services"', build)

    def test_shared_tree_holds_no_supervision_assets(self):
        shared = ROOT / "shared/rootfs"
        self.assertFalse((shared / "etc/init.d").exists())
        self.assertFalse((shared / "etc/systemd").exists())

    def test_alpine_audit_compares_the_shared_sources(self):
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn('ROOT / "shared/rootfs/usr/local/sbin/psyche-usb-gadget"', audit)
        self.assertIn('ROOT / "shared/rootfs/etc/umtprd/umtprd.conf"', audit)
        self.assertIn('ROOT / "services/openrc/etc/init.d/psyche-usb"', audit)

    def test_systemd_units_supervise_the_same_gadget_helper(self):
        units = ROOT / "services/systemd/etc/systemd/system"
        prepare = (units / "psyche-usb-prepare.service").read_text()
        responder = (units / "umtprd.service").read_text()
        bind = (units / "psyche-usb-bind.service").read_text()
        self.assertIn("ExecStart=/usr/local/sbin/psyche-usb-gadget prepare", prepare)
        self.assertIn("ExecStop=/usr/local/sbin/psyche-usb-gadget remove", prepare)
        self.assertIn("ExecStart=/usr/bin/umtprd", responder)
        self.assertIn("ExecStart=/usr/local/sbin/psyche-usb-gadget bind", bind)
        self.assertIn("ExecStop=/usr/local/sbin/psyche-usb-gadget unbind", bind)
        # FunctionFS must publish descriptors before the controller is bound, so
        # the responder has to sit between prepare and bind.
        self.assertIn("Before=umtprd.service psyche-usb-bind.service", prepare)
        self.assertIn("After=psyche-usb-prepare.service", responder)
        self.assertIn("Before=psyche-usb-bind.service", responder)
        self.assertIn("After=psyche-usb-prepare.service umtprd.service", bind)

    def test_responder_path_is_resolved_instead_of_assumed(self):
        # Alpine installs /bin/umtprd; a merged-/usr image and a source build
        # expose /usr/bin/umtprd. A hard-coded path leaves MTP silently dead on
        # the other layout, so the service resolves the binary and the audit
        # accepts either installation.
        service = (ROOT / "services/openrc/etc/init.d/psyche-usb").read_text()
        self.assertIn("for candidate in /usr/bin/umtprd /bin/umtprd; do", service)
        self.assertIn('--exec "$responder"', service)
        self.assertNotIn("--exec /usr/bin/umtprd", service)
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn('for path in ("/usr/bin/umtprd", "/bin/umtprd"):', audit)
        self.assertIn("MTP responder is missing", audit)

    def test_mtp_responder_survives_a_cable_disconnect(self):
        # The gadget stays bound across an unplug, so a responder that exits on
        # disconnect would leave MTP dead until someone restarted the service.
        conf = (ROOT / "shared/rootfs/etc/umtprd/umtprd.conf").read_text()
        self.assertIn("loop_on_disconnect 1", conf)
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn('b"loop_on_disconnect 1" in usb_conf', audit)

    def test_units_do_not_hard_code_a_host_path(self):
        units = ROOT / "services/systemd/etc/systemd/system"
        for path in units.glob("*.service"):
            with self.subTest(unit=path.name):
                text = path.read_text()
                self.assertIsNone(re.search(r"/(?:home|Users)/", text))
                self.assertNotIn(str(ROOT), text)


if __name__ == "__main__":
    unittest.main()
