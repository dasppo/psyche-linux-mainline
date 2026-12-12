# SPDX-License-Identifier: GPL-3.0-only
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import audit_mainline_rootfs
import desktop_profile


class DesktopProfiles(unittest.TestCase):
    def test_default_and_supported_profiles(self):
        self.assertEqual(desktop_profile.DEFAULT_DESKTOP, "kde")
        self.assertEqual(tuple(desktop_profile.PROFILES),
                         ("console", "kde", "plasma-mobile", "xfce", "gnome"))

    def test_console_profile_has_no_graphical_session_or_account(self):
        manifest = desktop_profile.manifest("console")
        self.assertEqual(manifest["label"], "Console")
        self.assertIsNone(manifest["session"])
        self.assertIsNone(manifest["display_manager"])
        self.assertIsNone(manifest["service"])
        self.assertIsNone(manifest["daemon_account"])
        self.assertEqual(manifest["rootfs_size"], "4608M")
        self.assertEqual(manifest["packages"], [])
        self.assertEqual(manifest["services"], [])
        with self.assertRaisesRegex(ValueError, "no display manager account"):
            desktop_profile.daemon_account("console")

    def test_profiles_are_complete_and_use_expected_display_managers(self):
        expected = {
            "kde": ("plasma-desktop-meta", "sddm", "plasma.desktop"),
            "plasma-mobile": ("plasma-mobile", "sddm", "plasma-mobile.desktop"),
            "xfce": ("xfce4", "lightdm", "xfce.desktop"),
            "gnome": ("gnome", "gdm", "gnome.desktop"),
        }
        for name, (package, manager, session) in expected.items():
            with self.subTest(desktop=name):
                manifest = desktop_profile.manifest(name)
                self.assertIn(package, manifest["packages"])
                self.assertEqual(manifest["display_manager"], manager)
                self.assertEqual(manifest["session"], session)
                self.assertIn(manager, manifest["services"])
                self.assertGreater(int(manifest["rootfs_size"].removesuffix("M")), 2560)
        self.assertIn("plasma-keyboard", desktop_profile.packages("kde"))

    def test_debian_kde_has_native_package_and_daemon_contracts(self):
        manifest = desktop_profile.manifest("kde", "debian")
        self.assertEqual(manifest["family"], "debian")
        self.assertEqual(manifest["session"], "plasma.desktop")
        self.assertEqual(manifest["services"], ["systemd-logind", "sddm"])
        self.assertEqual(manifest["daemon_account"],
                         {"user": "sddm", "group": "sddm", "home": "/var/lib/sddm",
                          "managed_by": "sddm"})
        for package in ("plasma-desktop", "plasma-workspace", "kwin-wayland", "sddm",
                        "sddm-theme-breeze", "libpam-systemd", "dbus-user-session",
                        "maliit-keyboard", "libgl1-mesa-dri", "pipewire-audio"):
            with self.subTest(package=package):
                self.assertIn(package, manifest["packages"])
        for package in ("elogind", "plasma-keyboard", "plasma-desktop-meta",
                        "plasma-workspace-wayland", "libkscreen6"):
            self.assertNotIn(package, manifest["packages"])
        # A Debian request must not alter Alpine's IDs or virtual keyboard package.
        self.assertEqual(desktop_profile.daemon_account("kde")["uid"], 105)
        self.assertIn("plasma-keyboard", desktop_profile.packages("kde"))

    def test_debian_rejects_unimplemented_graphical_profiles(self):
        for name in ("plasma-mobile", "xfce", "gnome"):
            with self.subTest(desktop=name), self.assertRaises(ValueError):
                desktop_profile.validate(name, "debian")

    def test_family_option_selects_the_debian_cli_package_list(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools/desktop_profile.py"),
             "--family", "debian", "packages", "kde"],
            capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), desktop_profile.packages("kde", "debian"))

    def test_manifest_write_refuses_a_symlinked_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "outside.json"
            target.write_text("keep\n")
            link = Path(temporary) / "etc/psyche-desktop-profile.json"
            link.parent.mkdir()
            link.symlink_to(target)
            with self.assertRaises(ValueError):
                desktop_profile.write_document(link, "clobbered\n")
            self.assertEqual(target.read_text(), "keep\n")

    def test_manifest_write_replaces_a_regular_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "profile.json"
            output.write_text("stale\n")
            desktop_profile.write_document(output, "fresh\n")
            self.assertEqual(output.read_text(), "fresh\n")

    def test_manifest_cli_fails_on_a_symlinked_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "outside.json"
            target.write_text("keep\n")
            link = Path(temporary) / "psyche-desktop-profile.json"
            link.symlink_to(target)
            result = subprocess.run(
                [sys.executable, str(ROOT / "tools/desktop_profile.py"),
                 "manifest", "kde", str(link)],
                capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("must not be a symlink", result.stderr)
            self.assertEqual(target.read_text(), "keep\n")

    def test_manifest_is_deterministic_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            first = Path(temporary) / "first.json"
            second = Path(temporary) / "second.json"
            first.write_text(json.dumps(desktop_profile.manifest("kde"), indent=2, sort_keys=True) + "\n")
            second.write_text(json.dumps(desktop_profile.manifest("kde"), indent=2, sort_keys=True) + "\n")
            self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_profiles_create_display_manager_accounts(self):
        expected = {
            "kde": ("sddm", 105, "sddm", 105, "video", 27),
            "plasma-mobile": ("sddm", 105, "sddm", 105, "video", 27),
            "xfce": ("lightdm", 106, "lightdm", 106, "lightdm", 106),
            "gnome": ("gdm", 32, "gdm", 32, "gdm", 32),
        }
        for desktop, values in expected.items():
            with self.subTest(desktop=desktop):
                account = desktop_profile.daemon_account(desktop)
                self.assertEqual((account["user"], account["uid"], account["group"],
                                  account["gid"], account["primary_group"],
                                  account["primary_gid"]), values)
                self.assertEqual(desktop_profile.manifest(desktop)["daemon_account"], account)

    def test_plasma_mobile_replaces_the_desktop_shell_and_keeps_sddm(self):
        packages = desktop_profile.packages("plasma-mobile")
        manifest = desktop_profile.manifest("plasma-mobile")
        self.assertEqual(manifest["label"], "KDE Plasma Mobile")
        self.assertEqual(manifest["session"], "plasma-mobile.desktop")
        self.assertEqual(manifest["display_manager"], "sddm")
        self.assertEqual(manifest["service"], "sddm")
        self.assertEqual(manifest["rootfs_size"], desktop_profile.manifest("kde")["rootfs_size"])
        self.assertEqual(desktop_profile.services("plasma-mobile"), ["elogind", "sddm"])
        for package in ("plasma-mobile", "plasma-keyboard", "polkit-kde-agent-1", "breeze",
                        "kscreen", "libkscreen", "powerdevil", "krdp", "xdg-desktop-portal-kde",
                        "gsettings-desktop-schemas"):
            with self.subTest(package=package):
                self.assertIn(package, packages)
        # The phone shell replaces the desktop shell, and SDDM keeps the seat,
        # so plasma-desktop-meta and the tinydm launcher stay out of the image.
        self.assertNotIn("plasma-desktop-meta", packages)
        self.assertNotIn("tinydm", packages)

    def test_plasma_mobile_session_name_matches_the_packaged_session_file(self):
        session = desktop_profile.profile_data("plasma-mobile")["session"]
        self.assertEqual(session, "plasma-mobile.desktop")
        basename = session.removesuffix(".desktop")
        self.assertEqual(basename, "plasma-mobile")
        self.assertIn(basename, desktop_profile.packages("plasma-mobile"))

    def test_plasma_mobile_daemon_account_is_independent_of_kde(self):
        account = desktop_profile.daemon_account("plasma-mobile")
        self.assertEqual(account, desktop_profile.daemon_account("kde"))
        account["uid"] = 1
        self.assertEqual(desktop_profile.daemon_account("kde")["uid"], 105)
        self.assertEqual(desktop_profile.daemon_account("plasma-mobile")["uid"], 105)

    def test_both_kde_profiles_share_the_verified_kwin_session_assets(self):
        for desktop in ("kde", "plasma-mobile"):
            self.assertEqual(desktop_profile.profile_data(desktop)["display_manager"], "sddm")
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        branch = build.split("    sddm)\n", 1)[1].split("    lightdm)\n", 1)[0]
        for asset in ("desktops/kde/sddm.initd", "desktops/kde/kwinrc",
                      "desktops/kde/powerdevilrc", "desktops/kde/kscreenlockerrc",
                      "desktops/kde/kwinoutputconfig.json",
                      "desktops/kde/plasma-workspace-env/10-psyche-virtual-keyboard.sh",
                      "remote-desktop/psyche-krdp-server",
                      "Session=$desktop_session"):
            with self.subTest(asset=asset):
                self.assertIn(asset, branch)

    def test_audit_verifies_the_plasma_mobile_wayland_session_entry(self):
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn('if desktop == "plasma-mobile":', audit)
        self.assertIn('/usr/share/wayland-sessions/plasma-mobile.desktop', audit)
        self.assertIn('/usr/bin/startplasmamobile', audit)
        self.assertIn('b"DesktopNames=KDE"', audit)

    def test_sddm_service_runs_in_background_without_incorrect_start_post_wait(self):
        service = (ROOT / "nura_pmaports/rootfs/desktops/kde/sddm.initd").read_text()
        self.assertIn("command_background=true", service)
        self.assertIn("pidfile=/run/sddm.pid", service)
        self.assertNotIn("start_post", service)
        self.assertNotIn("ewaitfile", service)

    def test_kde_selects_the_plasma_wayland_virtual_keyboard(self):
        config = (ROOT / "nura_pmaports/rootfs/desktops/kde/kwinrc").read_text()
        self.assertIn("InputMethod=/usr/share/applications/org.kde.plasma.keyboard.desktop", config)
        self.assertIn("VirtualKeyboardEnabled=true", config)
        self.assertIn("DoubleTapWakeup=false", config)
        environment = (ROOT / "nura_pmaports/rootfs/desktops/kde/plasma-workspace-env/10-psyche-virtual-keyboard.sh").read_text()
        self.assertIn("KWIN_IM_SHOW_ALWAYS=1", environment)

    def test_kde_blanks_after_five_minutes_without_suspend_or_lock(self):
        powerdevil = (ROOT / "nura_pmaports/rootfs/desktops/kde/powerdevilrc").read_text()
        locker = (ROOT / "nura_pmaports/rootfs/desktops/kde/kscreenlockerrc").read_text()
        for profile in ("AC", "Battery", "LowBattery"):
            self.assertIn(f"[{profile}][Display]", powerdevil)
            self.assertIn(f"[{profile}][SuspendAndShutdown]", powerdevil)
        for setting in ("DimDisplayWhenIdle=false", "TurnOffDisplayWhenIdle=true",
                        "TurnOffDisplayIdleTimeoutSec=300", "LockBeforeTurnOffDisplay=false",
                        "AutoSuspendAction=0", "PowerButtonAction=0"):
            self.assertIn(setting, powerdevil)
        for setting in ("Autolock=false", "Lock=false", "LockOnResume=false",
                        "LockOnStart=false"):
            self.assertIn(setting, locker)

    def powerdevil(self):
        return (ROOT / "nura_pmaports/rootfs/desktops/kde/powerdevilrc").read_text()

    def test_powerdevil_overlay_matches_its_own_expectation(self):
        self.assertEqual(audit_mainline_rootfs.powerdevil_errors(self.powerdevil()), [])

    def test_powerdevil_audit_checks_each_profile_instead_of_the_whole_file(self):
        mutated = self.powerdevil().replace(
            "[Battery][SuspendAndShutdown]\nAutoSuspendAction=0",
            "[Battery][SuspendAndShutdown]\nAutoSuspendAction=1")
        errors = audit_mainline_rootfs.powerdevil_errors(mutated)
        self.assertIn("[Battery][SuspendAndShutdown] AutoSuspendAction=1 instead of 0", errors)
        self.assertFalse(any("AC" in error for error in errors))

    def test_powerdevil_audit_rejects_a_safe_value_in_the_wrong_profile(self):
        lines = [line for line in self.powerdevil().splitlines()
                 if line != ("AutoSuspendAction=0")]
        errors = audit_mainline_rootfs.powerdevil_errors("\n".join(lines) + "\n")
        for profile in ("AC", "Battery", "LowBattery"):
            self.assertIn(f"[{profile}][SuspendAndShutdown] AutoSuspendAction must stay 0", errors)

    def test_powerdevil_audit_uses_the_last_value_of_a_repeated_group(self):
        mutated = self.powerdevil() + "\n[AC][Display]\nDimDisplayWhenIdle=true\n"
        errors = audit_mainline_rootfs.powerdevil_errors(mutated)
        self.assertIn("[AC][Display] DimDisplayWhenIdle=true instead of false", errors)

    def test_powerdevil_audit_rejects_unknown_groups_and_settings(self):
        mutated = self.powerdevil().replace(
            "[LowBattery][Display]\n",
            "[LowBattery][Display]\nUnknownSetting=1\n").replace(
            "[AC][Display]", "[AC][Brightness]\nDimDisplayIdleTimeoutSec=0")
        errors = audit_mainline_rootfs.powerdevil_errors(mutated)
        self.assertIn("[LowBattery][Display] unexpected setting UnknownSetting", errors)
        self.assertIn("unexpected group [AC][Brightness]", errors)

    def test_rootfs_and_workflow_use_profile_contract(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        assemble = (ROOT / "tools/assemble_mainline.sh").read_text()
        makefile = (ROOT / "Makefile").read_text()
        workflow = (ROOT / ".github/workflows/rootfs-profile.yml").read_text()
        self.assertIn('${DESKTOP:-${PSYCHE_DESKTOP:-kde}}', build)
        self.assertIn('desktop_profile.py" packages', build)
        self.assertIn('desktop_profile.py" services', build)
        self.assertIn('desktop_profile.py" account', build)
        self.assertIn('desktops/kde/sddm.initd', build)
        self.assertIn('desktops/kde/kwinrc', build)
        self.assertIn('desktops/kde/powerdevilrc', build)
        self.assertIn('desktops/kde/kscreenlockerrc', build)
        self.assertIn('desktops/kde/plasma-workspace-env/10-psyche-virtual-keyboard.sh', build)
        self.assertIn('psyche-desktop-profile.json', build)
        self.assertIn('expected_manifest = desktop_profile.manifest', audit)
        self.assertIn('userspace.commit', assemble)
        self.assertIn('desktop-profile.json', assemble)
        self.assertIn('DESKTOP ?= $(or $(PSYCHE_DESKTOP),$(shell $(PYTHON) tools/distro_profile.py default-desktop "$(DISTRO)"))', makefile)
        self.assertIn('default: kde', workflow)
        for name in ("kde", "plasma-mobile", "xfce", "gnome"):
            self.assertIn(f'          - {name}', workflow)


if __name__ == "__main__":
    unittest.main()
