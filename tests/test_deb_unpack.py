#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Script-free .deb unpacking: payload, database entry, no maintainer script."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import deb_unpack  # noqa: E402


CONTROL = """\
Package: demo-tool
Version: 1.2.3-1
Architecture: arm64
Maintainer: Demo <demo@example.invalid>
Installed-Size: 4
Section: utils
Priority: optional
Description: Demo package
 Long description line.
"""

POSTINST = """\
#!/bin/sh
set -e
echo configured
"""


class UnpackTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.work))
        self.rootfs = self.work / "root"
        (self.rootfs / "var/lib/dpkg").mkdir(parents=True)
        (self.rootfs / "var/lib/dpkg/status").write_text("")
        self.deb = self.make_deb("demo-tool", CONTROL, {"usr/bin/demo": "#!/bin/sh\n"},
                                 scripts={"postinst": POSTINST},
                                 conffiles=["etc/demo.conf"])

    def make_deb(self, name, control, payload, scripts=None, conffiles=None):
        build = self.work / f"build-{name}"
        (build / "DEBIAN").mkdir(parents=True)
        # dpkg-deb refuses a control directory that is not group/other readable,
        # and mkdtemp hands out 0700.
        build.chmod(0o755)
        (build / "DEBIAN").chmod(0o755)
        (build / "DEBIAN/control").write_text(control)
        for relative, text in payload.items():
            target = build / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
            target.chmod(0o755)
        for script, text in (scripts or {}).items():
            (build / "DEBIAN" / script).write_text(text)
            (build / "DEBIAN" / script).chmod(0o755)
        if conffiles:
            (build / "DEBIAN/conffiles").write_text("\n".join(f"/{c}" for c in conffiles) + "\n")
            for relative in conffiles:
                (build / relative).parent.mkdir(parents=True, exist_ok=True)
                (build / relative).write_text("key=value\n")
        deb = self.work / f"{name}.deb"
        subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(build), str(deb)],
                       check=True, capture_output=True)
        return deb

    def test_payload_lands_in_the_rootfs(self):
        deb_unpack.unpack(self.rootfs, self.deb)
        self.assertEqual((self.rootfs / "usr/bin/demo").read_text(), "#!/bin/sh\n")

    def test_status_stanza_is_unpacked_and_ordered(self):
        deb_unpack.unpack(self.rootfs, self.deb)
        status = (self.rootfs / "var/lib/dpkg/status").read_text()
        self.assertIn("Package: demo-tool\n", status)
        self.assertIn("Status: install ok unpacked\n", status)
        self.assertIn("Architecture: arm64\n", status)
        # dpkg refuses a stanza whose Package field is not first.
        stanza = status.strip().splitlines()
        self.assertEqual(stanza[0], "Package: demo-tool")

    def test_conffiles_are_recorded(self):
        deb_unpack.unpack(self.rootfs, self.deb)
        status = (self.rootfs / "var/lib/dpkg/status").read_text()
        self.assertIn("Conffiles:", status)
        self.assertIn("/etc/demo.conf newconffile", status)

    def test_maintainer_script_is_kept_for_the_first_boot(self):
        deb_unpack.unpack(self.rootfs, self.deb)
        script = self.rootfs / "var/lib/dpkg/info/demo-tool.postinst"
        self.assertTrue(script.is_file())
        self.assertEqual(script.stat().st_mode & 0o777, 0o755)

    def test_two_archives_append_two_stanzas(self):
        second = self.make_deb("other", CONTROL.replace("demo-tool", "other"),
                               {"usr/bin/other": "#!/bin/sh\n"})
        deb_unpack.unpack(self.rootfs, self.deb)
        deb_unpack.unpack(self.rootfs, second)
        status = (self.rootfs / "var/lib/dpkg/status").read_text()
        self.assertEqual(status.count("Status: install ok unpacked"), 2)

    def test_a_non_dpkg_rootfs_is_refused(self):
        empty = self.work / "empty"
        empty.mkdir()
        with self.assertRaises(ValueError) as caught:
            deb_unpack.unpack(empty, self.deb)
        self.assertIn("not a dpkg rootfs", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
