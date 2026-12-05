# SPDX-License-Identifier: GPL-3.0-only
"""Source contracts for qcam preview and still-image orientation."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / 'nura_pmaports/patches/libcamera/qcam-screen-orientation.patch'


class QcamOrientationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.patch = PATCH.read_text()
        cls.added = '\n'.join(line[1:] for line in cls.patch.splitlines()
                              if line.startswith('+') and not line.startswith('+++'))

    def test_preserves_upstream_license(self):
        self.assertTrue(self.patch.startswith('SPDX-License-Identifier: GPL-2.0-or-later\n'))
        self.assertIn('Upstream qcam copyright: Google Inc.', self.patch)

    def test_uses_negotiated_orientation_and_explicit_front_location(self):
        self.assertIn('viewfinder->setOrientation(config_->orientation,', self.added)
        self.assertIn('location && *location == properties::CameraLocationFront', self.added)
        self.assertNotIn('properties::Rotation', self.added)
        self.assertIn('const Transform residual = target / orientation_;', self.added)

    def test_follows_actual_screen_including_reversed_orientations(self):
        for signal in ('orientationChanged', 'geometryChanged'):
            self.assertIn('&QScreen::' + signal, self.added)
        self.assertIn('QEvent::ScreenChangeInternal', self.added)
        self.assertIn('disconnect(screen_, nullptr, this, nullptr)', self.added)
        self.assertIn('screen_->angleBetween(native, screen_->orientation())', self.added)
        self.assertIn('screen_->nativeOrientation()', self.added)
        self.assertNotIn('screen_->physicalSize()', self.added)
        self.assertNotIn('SensorProxy', self.added)

    def test_accounts_for_opposite_front_optical_axis(self):
        self.assertIn('orientationFromRotation(frontFacing_ ? -angle : angle)', self.added)
        self.assertNotIn('previewMirror', self.added)

    def test_still_owns_pixels_before_the_modal_save_dialog(self):
        self.assertIn('return image_.copy().transformed(imageTransform());', self.added)
        self.assertIn('const QTransform transform = imageTransform();', self.added)
        self.assertNotIn('QImageWriter', self.added)

    def test_swaps_size_hint_and_fits_the_transformed_rectangle(self):
        self.assertIn('transform.mapRect(image_.rect()).size()', self.added)
        self.assertIn('imageSize.scaled(size(), Qt::KeepAspectRatio)', self.added)
        self.assertIn('imageTransform().mapRect(QRect(QPoint(), size)).size()', self.added)
        self.assertIn('painter.fillRect(rect(), palette().window())', self.added)
        self.assertIn('painter.setTransform(transform, true)', self.added)

    def test_qt_matrix_matches_all_eight_documented_transforms(self):
        self.assertIn('QTransform(0, horizontal, vertical, 0, 0, 0)', self.added)
        self.assertIn('QTransform(horizontal, 0, 0, vertical, 0, 0)', self.added)
        # Independent expected corner orders from libcamera's documented
        # HFlip, VFlip, then Transpose convention.
        expected = ['ABCD', 'BADC', 'CDAB', 'DCBA',
                    'ACBD', 'BDAC', 'CADB', 'DBCA']
        corners = [(-1, -1, 'A'), (1, -1, 'B'),
                   (-1, 1, 'C'), (1, 1, 'D')]
        for bits, order in enumerate(expected):
            horizontal = -1 if bits & 1 else 1
            vertical = -1 if bits & 2 else 1
            transformed = []
            for x, y, label in corners:
                if bits & 4:
                    tx, ty = vertical * y, horizontal * x
                else:
                    tx, ty = horizontal * x, vertical * y
                transformed.append((ty, tx, label))
            self.assertEqual(''.join(t[2] for t in sorted(transformed)), order)

    def test_prebuilt_qcam_is_installed_after_apk_and_read_back(self):
        build = (ROOT / 'tools/build_mainline_rootfs.sh').read_text()
        audit = (ROOT / 'tools/audit_mainline_rootfs.py').read_text()
        self.assertIn('qcam_binary=${PSYCHE_QCAM_BINARY:-}', build)
        installation = 'install -m 0755 "$qcam_binary" "$rootfs/usr/bin/qcam"'
        self.assertGreater(build.index(installation), build.index('"${apk[@]}" "${apk_args[@]}"'))
        self.assertIn('os.environ.get("PSYCHE_QCAM_BINARY")', audit)
        self.assertIn('read("cat", "/usr/bin/qcam") == Path(qcam_binary).read_bytes()', audit)
        self.assertIn('qcam ownership or mode mismatch', audit)

    def test_phone_entry_supplies_the_native_display_orientation(self):
        entry = ROOT / 'nura_pmaports/rootfs/camera/usr/local/bin/qcam'
        source = entry.read_text()
        self.assertIn('export QCAM_NATIVE_ORIENTATION=portrait', source)
        self.assertIn('exec /usr/bin/qcam "$@"', source)
        self.assertIn('qEnvironmentVariable("QCAM_NATIVE_ORIENTATION")', self.added)
        self.assertIn('nativeOrientation_ = Qt::PortraitOrientation;', self.added)
        self.assertIn('nativeOrientation_ = Qt::LandscapeOrientation;', self.added)
        build = (ROOT / 'tools/build_mainline_rootfs.sh').read_text()
        audit = (ROOT / 'tools/audit_mainline_rootfs.py').read_text()
        self.assertIn('"$rootfs/usr/local/bin/qcam"', build)
        self.assertIn('camera_entry = "/usr/local/bin/qcam"', audit)
        self.assertIn('Camera entry ownership or mode mismatch', audit)


if __name__ == '__main__':
    unittest.main()
