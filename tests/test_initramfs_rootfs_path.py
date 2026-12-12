# SPDX-License-Identifier: GPL-3.0-only
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
INIT = (ROOT / 'kernel/initramfs/init').read_text()
RUNTIME = 'resolve_rootfs_image() {' + INIT.split('resolve_rootfs_image() {', 1)[1].split('\n}\n', 1)[0] + '\n}\n'
BUILD = (ROOT / 'tools/build_mainline_initramfs.sh').read_text()
VALIDATOR = 'validate_rootfs_path() {' + BUILD.split('validate_rootfs_path() {', 1)[1].split('\n}\n', 1)[0] + '\n}\n'
SHELLS = [('/bin/sh',)]
if shutil.which('bash'):
    SHELLS.append((shutil.which('bash'),))
if shutil.which('busybox'):
    SHELLS.append((shutil.which('busybox'), 'ash'))

class RootfsSelection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.userdata = self.root / 'userdata'
        self.userdata.mkdir()
        self.config = self.root / 'path'

    def runtime(self, shell, content, setup=None):
        if content is not None:
            self.config.write_bytes(content)
        if setup:
            setup()
        return subprocess.run([*shell, '-c', RUNTIME + '\nresolve_rootfs_image "$CONFIG" "$USERDATA" && printf "%s\\n" "$ROOTFS_IMG"'],
            env={**os.environ, 'LC_ALL': 'C', 'CONFIG': str(self.config), 'USERDATA': str(self.userdata)},
            capture_output=True, text=True, timeout=5)

    def test_default_and_explicit_paths(self):
        for shell in SHELLS:
            for content, expected in [(None, '/nura/psyche/psyche-rootfs.img'),
                    (b'/linux/debian.img\n', '/linux/debian.img'),
                    (b'/linux/debian.img', '/linux/debian.img'),
                    (b'/linux/my desktop.img\n', '/linux/my desktop.img')]:
                with self.subTest(shell=shell, content=content):
                    self.config.unlink(missing_ok=True)
                    result = self.runtime(shell, content)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), str(self.userdata) + expected)

    def test_invalid_records_and_control_bytes(self):
        cases = [b'', b'\n', b'/\n', b'relative.img\n', b'//debian.img\n', b'/a//b\n',
                 b'/a/../b\n', b'/a/./b\n', b'/a/\n', b'/a\n/b\n', b'/a\n\n']
        cases += [b'/a' + bytes([byte]) + b'b\n' for byte in [*range(32), 127]]
        for shell in SHELLS:
            for content in cases:
                with self.subTest(shell=shell, content=content):
                    result = self.runtime(shell, content)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, '')

    def test_config_and_userdata_links_are_rejected(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                target = self.root / 'actual'
                target.write_text('/valid.img\n')
                self.config.unlink(missing_ok=True)
                self.config.symlink_to(target)
                self.assertNotEqual(self.runtime(shell, None).returncode, 0)
                self.config.unlink()
                self.config.mkdir()
                self.assertNotEqual(self.runtime(shell, None).returncode, 0)
                self.config.rmdir()

        userdata_target = self.userdata
        image = userdata_target / 'valid.img'
        image.write_bytes(b'synthetic rootfs')
        self.userdata = self.root / 'userdata-link'
        self.userdata.symlink_to(userdata_target, target_is_directory=True)
        for shell in SHELLS:
            with self.subTest(shell=shell, userdata='symlink'):
                result = self.runtime(shell, b'/valid.img\n')
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')
        self.assertEqual(image.read_bytes(), b'synthetic rootfs')

    def test_symlinks_at_every_path_component_are_rejected(self):
        for shell in SHELLS:
            for level in ('parent', 'final'):
                with self.subTest(shell=shell, level=level):
                    nested = self.userdata / 'nested'
                    outside = self.root / 'outside'
                    outside.mkdir(exist_ok=True)
                    if level == 'parent':
                        nested.symlink_to(outside, target_is_directory=True)
                    else:
                        nested.mkdir()
                        (nested / 'debian.img').symlink_to(outside / 'escape.img')
                    self.assertNotEqual(self.runtime(shell, b'/nested/debian.img\n').returncode, 0)
                    if nested.is_symlink():
                        nested.unlink()
                    else:
                        (nested / 'debian.img').unlink()
                        nested.rmdir()

    def test_builder_and_runtime_agree_on_lexical_paths(self):
        for value in ['/linux/debian.img', '/with space/file.img', '', '/', 'relative',
                      '//a', '/a//b', '/a/../b', '/a/./b', '/a/', '/a\nb', '/a\tb', '/a\x7fb']:
            with self.subTest(value=value):
                built = subprocess.run(['bash', '-c', VALIDATOR + '\nvalidate_rootfs_path "$VALUE"'],
                    env={**os.environ, 'LC_ALL': 'C', 'VALUE': value}, capture_output=True, timeout=5)
                runtime = self.runtime(('/bin/sh',), value.encode() + b'\n')
                self.assertEqual(built.returncode == 0, runtime.returncode == 0)

    def test_busybox_od_is_staged(self):
        applets = BUILD.split('applets=(', 1)[1].split(')', 1)[0].split()
        self.assertIn('od', applets)

if __name__ == '__main__':
    unittest.main()
