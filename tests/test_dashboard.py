import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tanker_watch.dashboard import DashboardServer, DashboardState


class DashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = DashboardState(
            camera_name="Тестовая камера",
            search_classes=("fuel tanker truck", "bus"),
            required_hits=3,
            telegram_ready=True,
            subscribers=1,
        )
        self.server = DashboardServer("127.0.0.1", 0, self.state)
        self.server.start()

    def tearDown(self) -> None:
        self.server.close()

    def test_dashboard_page_and_status_are_available(self) -> None:
        with urlopen(self.server.url, timeout=2) as response:
            html = response.read().decode("utf-8")
        self.assertIn("Детектор бензовозов", html)
        self.assertIn("notifications-toggle", html)
        self.assertIn("mode-test", html)

        self.state.update(decision="Бензовоз не обнаружен", model_ready=True)
        with urlopen(f"{self.server.url}/api/status", timeout=2) as response:
            payload = json.load(response)
        self.assertEqual(payload["decision"], "Бензовоз не обнаружен")
        self.assertTrue(payload["model_ready"])

    def test_published_frame_is_retained(self) -> None:
        self.state.publish_frame(b"jpeg-data", width=1280, height=720)
        version, frame = self.state.wait_for_frame(0, timeout=0.1)
        self.assertEqual(version, 1)
        self.assertEqual(frame, b"jpeg-data")
        self.assertEqual(self.state.snapshot()["width"], 1280)

        self.state.set_notifications_enabled(False)
        self.state.publish_frame(b"next-frame", width=1280, height=720)
        self.assertFalse(self.state.snapshot()["notifications_enabled"])

    def test_notifications_can_be_toggled_from_local_api(self) -> None:
        request = Request(
            f"{self.server.url}/api/notifications",
            data=json.dumps({"enabled": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=2) as response:
            payload = json.load(response)
        self.assertFalse(payload["notifications_enabled"])
        self.assertFalse(self.state.notifications_enabled)

        bad_request = Request(
            f"{self.server.url}/api/notifications",
            data=json.dumps({"enabled": "false"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError):
            urlopen(bad_request, timeout=2)

    def test_roi_polygon_can_be_saved_and_cleared_from_local_api(self) -> None:
        polygon = [[0.1, 0.2], [0.8, 0.1], [0.9, 0.7], [0.3, 0.9]]
        request = Request(
            f"{self.server.url}/api/roi",
            data=json.dumps({"polygon": polygon}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=2) as response:
            payload = json.load(response)
        self.assertEqual(payload["roi_polygon"], polygon)
        self.assertEqual(self.state.snapshot()["roi_polygon"], polygon)

        clear_request = Request(
            f"{self.server.url}/api/roi",
            data=b'{"polygon":null}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(clear_request, timeout=2) as response:
            payload = json.load(response)
        self.assertIsNone(payload["roi_polygon"])

        invalid_request = Request(
            f"{self.server.url}/api/roi",
            data=b'{"polygon":[[0,0],[1,1]]}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError):
            urlopen(invalid_request, timeout=2)

    def test_mode_can_be_switched_from_local_api(self) -> None:
        request = Request(
            f"{self.server.url}/api/mode",
            data=b'{"mode":"test"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=2) as response:
            payload = json.load(response)
        self.assertEqual(payload["mode"], "test")
        self.assertEqual(self.state.mode, "test")

        invalid_request = Request(
            f"{self.server.url}/api/mode",
            data=b'{"mode":"unknown"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError):
            urlopen(invalid_request, timeout=2)

    def test_roi_polygon_is_restored_from_storage(self) -> None:
        polygon = ((0.1, 0.2), (0.8, 0.1), (0.9, 0.7))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "roi.json"
            state = DashboardState(
                camera_name="Тестовая камера",
                search_classes=("fuel tanker truck",),
                required_hits=1,
                telegram_ready=False,
                subscribers=0,
                roi_path=path,
            )
            state.set_roi_polygon(polygon)
            restored = DashboardState(
                camera_name="Тестовая камера",
                search_classes=("fuel tanker truck",),
                required_hits=1,
                telegram_ready=False,
                subscribers=0,
                roi_path=path,
            )
            self.assertEqual(restored.roi_polygon, polygon)


if __name__ == "__main__":
    unittest.main()
