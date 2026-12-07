# SPDX-License-Identifier: GPL-3.0-only
"""Exercise staging with synthetic, overlapping unified patches."""

import difflib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import stage_mainline_kernel as staging


SHARED = "source/shared.txt"
SETTLED = "source/settled.txt"
BASE = "".join(f"line_{index:02d}\n" for index in range(24))
FIRST = BASE.replace("line_08\n", "first value\n")
SECOND = FIRST.replace("line_09\n", "changed context\nextra context\n")
FINAL = SECOND.replace("first value\n", "final value\n")
STATES = (
    {SHARED: BASE, SETTLED: "original companion\n"},
    {SHARED: FIRST, SETTLED: "staged companion\n"},
    {SHARED: SECOND, SETTLED: "staged companion\n"},
    {SHARED: FINAL, SETTLED: "staged companion\n"},
)


class StagePatchStack(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "linux"
        self.kernel = self.root / "kernel"
        kernel_patch = mock.patch.object(staging, "KERNEL", self.kernel)
        kernel_patch.start()
        self.addCleanup(kernel_patch.stop)
        self.install_stack(STATES)
        self.write_state(STATES[0])

        # Minimal source anchors for the normal stage() entry point.
        configs = {
            "gpu/drm/panel": "menu \"Panels\"\nendmenu\n",
            "input/touchscreen": "if INPUT\nendif\n",
            "power/supply": "if POWER_SUPPLY\nendif # POWER_SUPPLY\n",
            "input/misc": "if INPUT\nendif\n",
            "media/i2c": 'if VIDEO_DEV\n\nendif\n\nmenu "Flash devices"\n',
        }
        for directory, config in configs.items():
            self.write(self.source / "drivers" / directory / "Kconfig", config)
            self.write(self.source / "drivers" / directory / "Makefile", "# objects\n")
        for name in ("panel-xiaomi-psyche-csot-l3a.c", "touchscreen-st-fts5-spi.c",
                     "charger-qcom-pm8150b.c", "haptics-aw8697.c",
                     "media-i2c/imx766.c", "media-i2c/ov32b40.c", "media-i2c/s5k5e9.c"):
            self.write(self.kernel / "drivers" / name, "/* synthetic driver */\n")
        self.write(self.source / "Documentation/devicetree/bindings/arm/qcom.yaml",
                   "              - xiaomi,pipa\n          - const: qcom,sm8250\n")
        self.write(self.source / "Documentation/devicetree/bindings/input/awinic,aw86927.yaml",
                   "      - const: awinic,aw86927\n")
        self.write(self.source / "drivers/gpu/drm/msm/disp/dpu1/dpu_encoder.c",
                   "\t\tif (topology->num_intf >= 2 || dpu_kms->catalog->dsc_count >= 2)\n")
        self.write(self.kernel / "dts" / f"{staging.BOARD}.dts", "/* synthetic board */\n")
        self.write(self.source / "arch/arm64/boot/dts/qcom/Makefile", "# device trees\n")

    @staticmethod
    def write(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def install_stack(self, states):
        names = []
        for index, (before, after) in enumerate(zip(states, states[1:]), 1):
            name = f"{index:04d}-synthetic.patch"
            diff = []
            for path in sorted(before.keys() | after.keys()):
                diff.extend(difflib.unified_diff(
                    before.get(path, "").splitlines(keepends=True),
                    after.get(path, "").splitlines(keepends=True),
                    fromfile=f"a/{path}" if path in before else "/dev/null",
                    tofile=f"b/{path}" if path in after else "/dev/null"))
            self.write(self.kernel / "patches" / name, "".join(diff))
            names.append(name)
        patches = mock.patch.object(staging, "PATCHES", tuple(names))
        patches.start()
        self.addCleanup(patches.stop)
        self.states = states

    def write_state(self, state):
        paths = set().union(*(entry.keys() for entry in self.states))
        for name in paths:
            path = self.source / name
            if name in state:
                self.write(path, state[name])
            elif path.exists():
                path.unlink()

    def snapshot(self):
        return {str(path.relative_to(self.source)):
                (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode)
                for path in self.source.rglob("*") if path.is_file()}

    def run_stage(self):
        with redirect_stdout(io.StringIO()):
            staging.stage(self.source)

    def assert_rejected_without_writes(self):
        before = self.snapshot()
        with self.assertRaises((ValueError, subprocess.CalledProcessError)):
            self.run_stage()
        self.assertEqual(self.snapshot(), before)

    def test_fixture_requires_reversing_later_patches_first(self):
        self.write_state(STATES[-1])
        result = subprocess.run(
            ["patch", "-d", str(self.source), "-p1", "--fuzz=0", "--force",
             "--reverse", "--dry-run", "-i", str(self.kernel / "patches" / staging.PATCHES[0])],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertNotEqual(result.returncode, 0)

    def test_stage_accepts_every_applied_prefix(self):
        for prefix, state in enumerate(STATES):
            with self.subTest(prefix=prefix):
                self.write_state(state)
                self.run_stage()
                for name, content in STATES[-1].items():
                    self.assertEqual((self.source / name).read_text(), content)

    def test_repeat_stage_preserves_all_file_contents_modes_and_mtimes(self):
        self.run_stage()
        for path in self.source.rglob("*"):
            if path.is_file():
                os.utime(path, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
        before = self.snapshot()
        self.run_stage()
        self.run_stage()
        self.assertEqual(self.snapshot(), before)

    def test_completing_prefix_preserves_unchanged_file_mtime(self):
        self.write_state(STATES[1])
        path = self.source / SETTLED
        os.utime(path, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
        before = path.stat().st_mtime_ns
        self.run_stage()
        self.assertEqual(path.stat().st_mtime_ns, before)
        self.assertEqual((self.source / SHARED).read_text(), FINAL)

    def test_incompatible_edit_is_rejected_in_pristine_and_complete_trees(self):
        for prefix in (0, len(STATES) - 1):
            with self.subTest(prefix=prefix):
                state = dict(STATES[prefix])
                state[SHARED] = state[SHARED].replace("line_07", "incompatible context")
                self.write_state(state)
                self.assert_rejected_without_writes()

    def test_failed_later_patch_does_not_apply_an_earlier_patch(self):
        patch = self.kernel / "patches" / staging.PATCHES[-1]
        patch.write_text(patch.read_text().replace("changed context", "missing context"))
        self.assert_rejected_without_writes()

    def test_partially_applied_multifile_patch_is_rejected(self):
        state = dict(STATES[0])
        state[SHARED] = FIRST
        self.write_state(state)
        self.assert_rejected_without_writes()

    def test_applied_suffix_without_prefix_is_rejected(self):
        base = {SHARED: BASE, SETTLED: "original companion\n"}
        first = {SHARED: FIRST, SETTLED: "original companion\n"}
        final = {SHARED: FIRST, SETTLED: "staged companion\n"}
        self.install_stack((base, first, final))
        self.write_state({SHARED: BASE, SETTLED: "staged companion\n"})
        self.assert_rejected_without_writes()

    def test_context_requiring_fuzz_is_rejected(self):
        state = dict(STATES[0])
        state[SHARED] = BASE.replace("line_05", "different leading context")
        self.write_state(state)
        result = subprocess.run(
            ["patch", "-d", str(self.source), "-p1", "--fuzz=1", "--force",
             "--forward", "--dry-run", "-i", str(self.kernel / "patches" / staging.PATCHES[0])],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_rejected_without_writes()

    def test_unrelated_edits_and_exact_context_offsets_are_preserved(self):
        for prefix, state in enumerate(STATES):
            with self.subTest(prefix=prefix):
                modified = dict(state)
                modified[SHARED] = "local prologue\n" + state[SHARED] + "local epilogue\n"
                self.write_state(modified)
                self.run_stage()
                self.assertEqual((self.source / SHARED).read_text(),
                                 "local prologue\n" + FINAL + "local epilogue\n")

    def test_added_and_deleted_files_in_overlapping_stack(self):
        added = "source/added.txt"
        deleted = "source/deleted.txt"
        states = (
            {SHARED: BASE, deleted: "obsolete file\n"},
            {SHARED: FIRST, deleted: "obsolete file\n", added: BASE},
            {SHARED: SECOND, added: FIRST},
            {SHARED: FINAL, added: FINAL},
        )
        self.install_stack(states)
        for prefix, state in enumerate(states):
            with self.subTest(prefix=prefix):
                self.write_state(state)
                self.run_stage()
                self.assertFalse((self.source / deleted).exists())
                self.assertEqual((self.source / added).read_text(), FINAL)
                before = self.snapshot()
                self.run_stage()
                self.assertEqual(self.snapshot(), before)

    def test_net_zero_stack_preserves_original_mtime(self):
        self.install_stack(({SHARED: BASE}, {SHARED: FIRST}, {SHARED: BASE}))
        path = self.source / SHARED
        before = path.stat().st_mtime_ns
        self.run_stage()
        self.assertEqual(path.read_text(), BASE)
        self.assertEqual(path.stat().st_mtime_ns, before)

    def test_malformed_patch_is_rejected_without_writes(self):
        patch = self.kernel / "patches" / staging.PATCHES[-1]
        patch.write_text(patch.read_text().rsplit("\n", 3)[0] + "\n")
        self.assert_rejected_without_writes()

    def test_patch_paths_cannot_escape_the_source_tree(self):
        patch = self.kernel / "patches" / staging.PATCHES[0]
        original = patch.read_text()
        for name in ("../outside.txt", "/absolute.txt"):
            with self.subTest(name=name):
                patch.write_text(original.replace(SHARED, name))
                self.assert_rejected_without_writes()

    def test_symlink_targets_are_rejected_without_writes(self):
        path = self.source / SHARED
        outside = self.root / "outside.txt"
        self.write(outside, BASE)
        path.unlink()
        path.symlink_to(outside)
        self.assert_rejected_without_writes()
        self.assertTrue(path.is_symlink())
        self.assertEqual(outside.read_text(), BASE)

    def test_empty_patch_stack_keeps_stage_entry_point_usable(self):
        with mock.patch.object(staging, "PATCHES", ()):
            self.run_stage()
            before = self.snapshot()
            self.run_stage()
            self.assertEqual(self.snapshot(), before)

    def test_second_file_copy_failure_rolls_back_and_allows_retry(self):
        original_sync = staging.sync_file
        attempted = []

        def fail_second_copy(source, dest):
            attempted.append(dest)
            if len(attempted) == 2:
                dest.write_text("interrupted copy\n")
                dest.chmod(0o600)
                raise OSError("injected second file copy failure")
            original_sync(source, dest)

        before = self.snapshot()
        with mock.patch.object(staging, "sync_file", side_effect=fail_second_copy):
            with self.assertRaisesRegex(OSError, "injected second file copy failure"):
                self.run_stage()
        self.assertEqual(len(attempted), 2)
        self.assertEqual(self.snapshot(), before)
        self.run_stage()
        self.assertEqual((self.source / SHARED).read_text(), FINAL)

    def test_copy_failure_removes_a_file_created_during_sync(self):
        added = "source/added.txt"
        self.install_stack(({SHARED: BASE}, {SHARED: FIRST, added: BASE}))
        original_sync = staging.sync_file

        def fail_after_creation(source, dest):
            if dest == self.source / SHARED:
                raise OSError("injected copy failure after creation")
            original_sync(source, dest)

        before = self.snapshot()
        with mock.patch.object(staging, "sync_file", side_effect=fail_after_creation):
            with self.assertRaisesRegex(OSError, "injected copy failure after creation"):
                self.run_stage()
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.source / added).exists())
        self.run_stage()
        self.assertEqual((self.source / added).read_text(), BASE)

    def test_unlink_failure_rolls_back_an_earlier_copy_and_allows_retry(self):
        deleted = "source/z-deleted.txt"
        self.install_stack(({SHARED: BASE, deleted: "obsolete file\n"}, {SHARED: FIRST}))
        self.write_state(self.states[0])
        original_unlink = Path.unlink

        def fail_unlink(path, *args, **kwargs):
            if path == self.source / deleted:
                raise OSError("injected unlink failure")
            return original_unlink(path, *args, **kwargs)

        before = self.snapshot()
        with mock.patch.object(Path, "unlink", autospec=True, side_effect=fail_unlink):
            with self.assertRaisesRegex(OSError, "injected unlink failure"):
                self.run_stage()
        self.assertEqual(self.snapshot(), before)
        self.run_stage()
        self.assertFalse((self.source / deleted).exists())
        self.assertEqual((self.source / SHARED).read_text(), FIRST)

    def test_copy_failure_restores_a_file_deleted_during_sync(self):
        deleted = "source/a-deleted.txt"
        self.install_stack(({SHARED: BASE, deleted: "obsolete file\n"}, {SHARED: FIRST}))
        self.write_state(self.states[0])
        before = self.snapshot()
        with mock.patch.object(staging, "sync_file", side_effect=OSError("injected copy failure")):
            with self.assertRaisesRegex(OSError, "injected copy failure"):
                self.run_stage()
        self.assertEqual(self.snapshot(), before)
        self.run_stage()
        self.assertFalse((self.source / deleted).exists())

    def test_incomplete_rollback_is_reported_and_other_files_are_restored(self):
        original_sync = staging.sync_file
        original_copy = staging.shutil.copy2

        def fail_copy(source, dest):
            if dest == self.source / SHARED:
                dest.write_text("interrupted copy\n")
                raise OSError("injected sync failure")
            original_sync(source, dest)

        def fail_rollback(source, dest):
            if dest == self.source / SHARED and "original" in source.parts:
                raise OSError("injected rollback failure")
            return original_copy(source, dest)

        before = self.snapshot()
        with mock.patch.object(staging, "sync_file", side_effect=fail_copy), \
                mock.patch.object(staging.shutil, "copy2", side_effect=fail_rollback):
            with self.assertRaisesRegex(OSError, "rollback was incomplete"):
                self.run_stage()
        self.assertEqual(self.snapshot()[SETTLED], before[SETTLED])
        self.assertEqual((self.source / SHARED).read_text(), "interrupted copy\n")


class SyncFileSafety(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.source = self.directory / "source.bin"
        self.source.write_bytes(b"staged\n")

    def test_copy_updates_a_regular_destination(self):
        destination = self.directory / "dest.bin"
        destination.write_bytes(b"stale\n")
        staging.sync_file(self.source, destination)
        self.assertEqual(destination.read_bytes(), b"staged\n")

    def test_symlinked_destination_is_refused(self):
        outside = self.directory / "outside" / "target.bin"
        outside.parent.mkdir()
        outside.write_bytes(b"keep\n")
        destination = self.directory / "dest.bin"
        destination.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "refusing to stage through the symlink"):
            staging.sync_file(self.source, destination)
        self.assertEqual(outside.read_bytes(), b"keep\n")
        self.assertTrue(destination.is_symlink())


if __name__ == "__main__":
    unittest.main()
