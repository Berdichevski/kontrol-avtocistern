from unittest.mock import patch
import unittest

import numpy as np

from tanker_watch.detector import TankerDetector, is_monochrome_frame, orange_pixel_ratio


class _Value:
    def __init__(self, value):
        self.value = value

    def item(self):
        return self.value

    def tolist(self):
        return self.value


class _Box:
    def __init__(self, coordinates, confidence=0.8):
        self.cls = [_Value(0)]
        self.conf = [_Value(confidence)]
        self.xyxy = [_Value(coordinates)]


class _Result:
    names = {0: "box truck"}

    def __init__(self, boxes):
        self.boxes = boxes


class _Model:
    def __init__(self, boxes):
        self.result = _Result(boxes)

    def set_classes(self, _classes):
        return None

    def predict(self, **_options):
        return [self.result]


class DetectorRoiTests(unittest.TestCase):
    def test_orange_ratio_distinguishes_orange_from_gray(self) -> None:
        orange = np.full((20, 20, 3), (0, 140, 255), dtype=np.uint8)
        gray = np.full((20, 20, 3), 100, dtype=np.uint8)
        self.assertGreater(orange_pixel_ratio(orange, (0, 0, 20, 20)), 0.99)
        self.assertEqual(orange_pixel_ratio(gray, (0, 0, 20, 20)), 0.0)

    def test_monochrome_night_mode_is_detected(self) -> None:
        gray = np.full((20, 20, 3), 100, dtype=np.uint8)
        blue = np.full((20, 20, 3), (255, 0, 0), dtype=np.uint8)
        self.assertTrue(is_monochrome_frame(gray))
        self.assertFalse(is_monochrome_frame(blue))

    def test_work_target_requires_configured_orange_share(self) -> None:
        model = _Model([_Box([10, 10, 90, 90])])
        with patch("tanker_watch.detector.YOLO", return_value=model):
            detector = TankerDetector(
                model_name="test.pt",
                detection_classes=("box truck",),
                target_classes=frozenset({"box truck"}),
                min_confidence=0.1,
                image_size=640,
                device=None,
                min_box_area_ratio=0,
                roi=None,
                require_orange_tank=True,
                min_orange_ratio=0.02,
            )

        colored_non_orange = np.full((100, 100, 3), (255, 0, 0), dtype=np.uint8)
        rejected = detector.analyze(colored_non_orange)[0]
        self.assertFalse(rejected.is_target)
        self.assertFalse(rejected.orange_verified)

        orange = colored_non_orange.copy()
        orange[10:90, 10:90] = (0, 140, 255)
        accepted = detector.analyze(orange)[0]
        self.assertTrue(accepted.is_target)
        self.assertTrue(accepted.orange_verified)

        monochrome = np.full((100, 100, 3), 100, dtype=np.uint8)
        night = detector.analyze(monochrome)[0]
        self.assertTrue(night.is_target)
        self.assertTrue(night.orange_verified)
        self.assertTrue(night.color_check_bypassed)

    def test_annotation_does_not_add_timestamp_to_clean_frame(self) -> None:
        model = _Model([])
        with patch("tanker_watch.detector.YOLO", return_value=model):
            detector = TankerDetector(
                model_name="test.pt",
                detection_classes=("box truck",),
                target_classes=frozenset({"box truck"}),
                min_confidence=0.1,
                image_size=640,
                device=None,
                min_box_area_ratio=0,
                roi=None,
            )
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        np.testing.assert_array_equal(detector.annotate(frame, []), frame)

    def test_polygon_filters_outside_detections_before_annotation(self) -> None:
        model = _Model([_Box([20, 20, 40, 40]), _Box([70, 70, 90, 90])])
        with patch("tanker_watch.detector.YOLO", return_value=model):
            detector = TankerDetector(
                model_name="test.pt",
                detection_classes=("box truck",),
                target_classes=frozenset({"box truck"}),
                min_confidence=0.1,
                image_size=640,
                device=None,
                min_box_area_ratio=0,
                roi=None,
            )
        detector.set_roi_polygon(((0.0, 0.0), (0.6, 0.0), (0.6, 0.6), (0.0, 0.6)))
        detections = detector.analyze(np.zeros((100, 100, 3), dtype=np.uint8))
        self.assertEqual(len(detections), 1)
        self.assertEqual(detections[0].box, (20, 20, 40, 40))

    def test_polygon_requires_three_normalized_points(self) -> None:
        model = _Model([])
        with patch("tanker_watch.detector.YOLO", return_value=model):
            detector = TankerDetector(
                model_name="test.pt",
                detection_classes=("box truck",),
                target_classes=frozenset({"box truck"}),
                min_confidence=0.1,
                image_size=640,
                device=None,
                min_box_area_ratio=0,
                roi=None,
            )
        with self.assertRaises(ValueError):
            detector.set_roi_polygon(((0.0, 0.0), (1.0, 1.0)))
        with self.assertRaises(ValueError):
            detector.set_roi_polygon(((0.0, 0.0), (2.0, 0.0), (0.0, 1.0)))


if __name__ == "__main__":
    unittest.main()
