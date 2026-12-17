from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest

from tanker_watch.app import handle_detection_sequence


class _Detector:
    @staticmethod
    def annotate(frame, detections):
        return frame


class _Notifier:
    def __init__(self):
        self.calls = []

    def send_frame_pairs(self, frame_pairs, caption):
        self.calls.append((frame_pairs, caption))
        return 1


class EventStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.detection = SimpleNamespace(
            confidence=0.5,
            label="fuel truck",
            is_target=True,
            orange_ratio=None,
            color_check_bypassed=True,
        )
        self.snapshots = [(object(), [self.detection]), (object(), [self.detection])]

    def settings(self, events_dir: Path):
        return SimpleNamespace(
            events_dir=events_dir,
            camera_name="Тестовая камера",
            confirmation_window_seconds=5,
        )

    def test_telegram_delivery_does_not_create_event_files(self) -> None:
        with TemporaryDirectory() as temp_dir:
            events_dir = Path(temp_dir) / "events"
            notifier = _Notifier()
            with unittest.mock.patch("tanker_watch.app.encode_jpeg", return_value=b"jpeg"):
                paths = handle_detection_sequence(
                    self.settings(events_dir),
                    _Detector(),
                    notifier,
                    self.snapshots,
                )

            self.assertEqual(paths, [])
            self.assertEqual(len(notifier.calls), 1)
            self.assertFalse(events_dir.exists())

    def test_disabled_notifications_discard_frames(self) -> None:
        with TemporaryDirectory() as temp_dir:
            events_dir = Path(temp_dir) / "events"
            with unittest.mock.patch("tanker_watch.app.encode_jpeg", return_value=b"jpeg"):
                paths = handle_detection_sequence(
                    self.settings(events_dir),
                    _Detector(),
                    None,
                    self.snapshots,
                )

            self.assertEqual(paths, [])
            self.assertFalse(events_dir.exists())

    def test_dry_run_can_explicitly_persist_frames(self) -> None:
        with TemporaryDirectory() as temp_dir:
            events_dir = Path(temp_dir) / "events"
            with unittest.mock.patch("tanker_watch.app.encode_jpeg", return_value=b"jpeg"):
                paths = handle_detection_sequence(
                    self.settings(events_dir),
                    _Detector(),
                    None,
                    self.snapshots,
                    persist=True,
                )

            self.assertEqual(len(paths), 2)
            self.assertEqual(len(list(events_dir.glob("*.jpg"))), 2)


if __name__ == "__main__":
    unittest.main()
