# SPDX-License-Identifier: GPL-3.0-only
"""Exercise paired gain transitions with a stateful synthetic ALSA card."""
import subprocess
import sys
import types
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_key_controls import load_keyd
from test_volume_osd import amixer_text


class PairedVolumeTests(unittest.TestCase):
    def setUp(self):
        self.keyd = load_keyd()
        self.keyd["find_wayland_session"] = lambda: None
        self.keyd["shutil"] = types.SimpleNamespace(
            which=lambda name: None if name == "wpctl" else "/usr/bin/amixer")
        self.keyd["subprocess"] = types.SimpleNamespace(
            run=self.run_amixer, DEVNULL=subprocess.DEVNULL,
            PIPE=subprocess.PIPE, TimeoutExpired=subprocess.TimeoutExpired)
        self.names = ["SPK Digital PCM Volume", "RCV Digital PCM Volume"]
        self.levels = [673, 577]
        self.trace = []
        self.calls = []
        self.counts = Counter()
        self.faults = {}
        self.absent = set()
        self.volume = self.keyd["VolumeController"](5)

    def run_amixer(self, argv, **kwargs):
        self.assertEqual(argv[:3], ["/usr/bin/amixer", "-c", "0"])
        self.assertLessEqual(kwargs["timeout"], 2)
        action = argv[3]
        if action == "controls":
            output = "\n".join(f"numid={i + 1},iface=MIXER,name='{name}'"
                               for i, name in enumerate(self.names) if i not in self.absent)
            return subprocess.CompletedProcess(argv, 0, output, "")
        index = next(i for i, name in enumerate(self.names)
                     if argv[4] == f"iface=MIXER,name='{name}'")
        self.counts[action, index] += 1
        key = (action, index, self.counts[action, index])
        self.calls.append((action, index, int(argv[5]) if action == "cset" else None))
        mode = self.faults.get(key)
        if mode == "timeout":
            raise subprocess.TimeoutExpired(argv, 2)
        if mode == "nonzero":
            return subprocess.CompletedProcess(argv, 1, "", "injected failure")
        if action == "cset":
            self.levels[index] = int(argv[5])
            self.trace.append(tuple(self.levels))
        value = self.levels[index] + (1 if mode == "mismatch" else 0)
        output = "" if mode == "missing" else amixer_text(index + 1, self.names[index], 913, value)
        return subprocess.CompletedProcess(argv, 0, output, "")

    def assert_pair(self, levels):
        speaker, receiver = levels
        self.assertTrue(0 <= speaker <= 673, levels)
        self.assertTrue(0 <= receiver <= 577, levels)
        self.assertTrue(receiver == 0 or speaker - receiver >= 96, levels)

    def test_all_configured_step_sizes_preserve_pair_during_full_travel(self):
        for step in range(1, 21):
            with self.subTest(step=step):
                self.volume = self.keyd["VolumeController"](step)
                self.levels = [673, 577]
                self.trace.clear()
                for direction, end in ((-1, [0, 0]), (1, [673, 577])):
                    for _ in range(700):
                        previous = tuple(self.levels)
                        self.assertTrue(self.volume.adjust(direction))
                        for old, new in zip(previous, self.levels):
                            self.assertGreaterEqual((new - old) * direction, 0)
                        self.assert_pair(self.levels)
                        if self.levels == end:
                            break
                    else:
                        self.fail("volume did not reach its endpoint")
                for pair in self.trace:
                    self.assert_pair(pair)

    def test_ten_decreases_preserve_receiver_attenuation(self):
        for _ in range(10):
            self.assertTrue(self.volume.adjust(-1))
        self.assertEqual(self.levels, [343, 247])

    def test_mute_and_receiver_unmute_boundary(self):
        for speaker in (0, 1, 95, 96, 97, 98):
            for receiver in (0, 1):
                for delta in (-20, -1, 1, 20):
                    target = self.keyd["paired_volume"](speaker, receiver, delta)
                    self.assert_pair(target)
        self.levels = [0, 0]
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(self.levels, [33, 0])
        self.levels = [96, 0]
        self.volume = self.keyd["VolumeController"](1)
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(self.levels, [102, 6])

    def test_inconsistent_levels_lower_receiver_before_raising_speaker(self):
        self.levels = [333, 577]
        self.volume = self.keyd["VolumeController"](20)
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(self.trace, [(333, 237), (467, 237), (467, 371)])
        for pair in self.trace:
            self.assert_pair(pair)

    def test_external_gain_changes_are_normalized_conservatively(self):
        for start in ((0, 577), (673, 0), (913, 913), (400, 400), (500, 450)):
            for direction in (-1, 1):
                with self.subTest(start=start, direction=direction):
                    self.levels = list(start)
                    self.trace.clear()
                    self.assertTrue(self.volume.adjust(direction))
                    self.assert_pair(self.levels)
                    for speaker, receiver in self.trace:
                        self.assertTrue(receiver == 0 or speaker - receiver >= 96)
                    if direction < 0:
                        self.assertTrue(all(new <= old for old, new in zip(start, self.levels)))
        self.levels = [673, 0]
        self.assertTrue(self.volume.adjust(1))
        self.assertEqual(self.levels, [129, 33])

    def test_preflight_failure_never_starts_a_gain_write(self):
        for index in (0, 1):
            for mode in ("nonzero", "timeout", "missing", "mismatch"):
                with self.subTest(index=index, mode=mode):
                    self.setUp()
                    # Mismatched syntax is invalid; 914 is outside the chip's range.
                    if mode == "mismatch":
                        self.levels[index] = 913
                    self.faults["cget", index, 1] = mode
                    self.assertFalse(self.volume.adjust(1))
                    self.assertEqual(self.trace, [])
                    self.assertIsNone(self.volume.percent)
        for index in (0, 1):
            self.setUp()
            self.absent.add(index)
            self.assertFalse(self.volume.adjust(1))
            self.assertEqual(self.calls, [])

    def test_each_failed_write_or_final_read_attempts_both_mutes(self):
        stages = (("cset", 1, 1), ("cset", 0, 1), ("cset", 1, 2),
                  ("cget", 0, 2), ("cget", 1, 2))
        for stage in stages:
            for mode in ("nonzero", "timeout", "missing", "mismatch"):
                with self.subTest(stage=stage, mode=mode):
                    self.setUp()
                    self.levels = [333, 577]
                    self.volume = self.keyd["VolumeController"](20)
                    self.faults[stage] = mode
                    self.assertFalse(self.volume.adjust(1))
                    self.assertIsNone(self.volume.percent)
                    self.assertEqual(self.calls[-2:], [("cset", 1, 0), ("cset", 0, 0)])
                    self.assertEqual(self.levels, [0, 0])

    def test_receiver_mute_failure_still_attempts_speaker_mute(self):
        self.levels = [400, 304]
        self.faults["cset", 0, 1] = "nonzero"
        self.faults["cset", 1, 1] = "timeout"
        with self.assertLogs(level="ERROR") as captured:
            self.assertFalse(self.volume.adjust(1))
        self.assertEqual(self.calls[-2:], [("cset", 1, 0), ("cset", 0, 0)])
        self.assertEqual(self.levels, [0, 304])
        self.assertIn("cannot confirm mute for RCV", "\n".join(captured.output))
        self.assertIsNone(self.volume.percent)


if __name__ == "__main__":
    unittest.main()
