import unittest
import os
from unittest.mock import Mock, patch

import cv2
import numpy as np

from tanker_watch.config import Settings
from tanker_watch.video import (
    CameraOutageGate,
    _configure_ffmpeg_capture_options,
    capture_backend_for,
    capture_open_parameters,
    resolve_capture_source,
    rotate_frame,
    safe_source_name,
)


class VideoTests(unittest.TestCase):
    def test_camera_outage_requires_fifteen_continuous_minutes_by_default(self) -> None:
        settings = Settings.from_mapping({}, require_camera=False, require_telegram=False)
        gate = CameraOutageGate(settings.camera_outage_alert_seconds, now=0.0)

        self.assertFalse(gate.should_alert(899.0))
        self.assertIsNone(gate.note_frame(899.0))
        self.assertFalse(gate.should_alert(1798.0))
        self.assertTrue(gate.should_alert(1799.0))
        self.assertEqual(gate.note_frame(1800.0), 901.0)
        self.assertIsNone(gate.note_frame(1801.0))

    def test_camera_outage_alerts_are_limited_to_ten_minutes(self) -> None:
        gate = CameraOutageGate(30.0, 600.0, now=0.0)

        self.assertFalse(gate.should_alert(29.0))
        self.assertTrue(gate.should_alert(31.0))
        self.assertFalse(gate.should_alert(630.9))
        self.assertTrue(gate.should_alert(631.0))

    def test_camera_recovery_is_reported_once_after_an_alert(self) -> None:
        gate = CameraOutageGate(30.0, 600.0, now=0.0)

        self.assertTrue(gate.should_alert(31.0))
        self.assertEqual(gate.note_frame(40.0), 40.0)
        self.assertIsNone(gate.note_frame(41.0))

    def test_windows_webcam_uses_directshow(self) -> None:
        self.assertEqual(capture_backend_for(0, "win32"), cv2.CAP_DSHOW)

    def test_network_stream_uses_ffmpeg_backend(self) -> None:
        self.assertEqual(capture_backend_for("rtsp://camera/live", "win32"), cv2.CAP_FFMPEG)
        self.assertEqual(capture_backend_for("https://camera/live.m3u8", "linux"), cv2.CAP_FFMPEG)
        self.assertIsNone(capture_backend_for(0, "linux"))

    def test_network_capture_has_open_and_read_timeouts(self) -> None:
        self.assertEqual(
            capture_open_parameters("https://camera/live.m3u8"),
            [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC,
                10_000,
                cv2.CAP_PROP_READ_TIMEOUT_MSEC,
                10_000,
            ],
        )
        self.assertEqual(capture_open_parameters(0), [])

    def test_safe_source_name_hides_credentials(self) -> None:
        source = "rtsp://admin:secret@192.0.2.10:554/live?channel=1"
        self.assertEqual(safe_source_name(source), "rtsp://192.0.2.10:554/live?channel=1")

    def test_shared_page_resolves_current_hls_source(self) -> None:
        page_url = "https://video.example/main/getvideo/private-id"
        response = Mock()
        response.text = (
            '<video><source src="https://stream.example/encrypted/GetStream" '
            'type="application/x-mpegURL"></video>'
        )
        response.status_code = 200
        response.headers = {}
        response.iter_content.return_value = [response.text.encode("utf-8")]
        session = Mock()
        session.get.return_value = response
        public_address = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patch("tanker_watch.video.requests.Session", return_value=session), patch(
            "tanker_watch.video.socket.getaddrinfo",
            return_value=public_address,
        ):
            resolved = resolve_capture_source(page_url)

        self.assertEqual(resolved, "https://stream.example/encrypted/GetStream#stream.m3u8")
        session.get.assert_called_once_with(
            page_url,
            timeout=15.0,
            allow_redirects=False,
            headers={"User-Agent": "TankerWatch"},
            stream=True,
        )

    def test_shared_page_is_redacted_in_logs(self) -> None:
        source = "https://video.example/main/getvideo/private-id"
        self.assertEqual(
            safe_source_name(source),
            "https://video.example/main/getvideo/<private-link>",
        )

    def test_direct_stream_does_not_make_web_request(self) -> None:
        source = "rtsp://camera/live"
        with patch("tanker_watch.video.requests.get") as get:
            self.assertEqual(resolve_capture_source(source), source)
        get.assert_not_called()

    def test_ffmpeg_hls_bypass_overrides_inherited_proxy(self) -> None:
        inherited = "http_proxy;http://proxy.local:8080|custom_option;kept"
        with patch.dict(
            os.environ,
            {"OPENCV_FFMPEG_CAPTURE_OPTIONS": inherited},
            clear=False,
        ):
            _configure_ffmpeg_capture_options(
                "https://stream.example/live.m3u8",
                bypass_proxy=True,
            )
            options = os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"].split("|")

        self.assertIn("http_proxy;direct://", options)
        self.assertNotIn("http_proxy;http://proxy.local:8080", options)
        self.assertIn("custom_option;kept", options)
        self.assertIn("live_start_index;-1", options)
        self.assertIn("seg_max_retry;3", options)
        self.assertIn("http_persistent;0", options)
        self.assertIn("http_multiple;0", options)
        self.assertIn("reconnect_on_http_error;4xx,5xx", options)

    def test_ffmpeg_keeps_proxy_when_bypass_is_disabled(self) -> None:
        inherited = "http_proxy;http://proxy.local:8080"
        with patch.dict(
            os.environ,
            {"OPENCV_FFMPEG_CAPTURE_OPTIONS": inherited},
            clear=False,
        ):
            _configure_ffmpeg_capture_options(
                "https://stream.example/live.m3u8",
                bypass_proxy=False,
            )
            options = os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"].split("|")

        self.assertIn(inherited, options)
        self.assertNotIn("http_proxy;direct://", options)

    def test_rotate_frame_left(self) -> None:
        frame = np.arange(6, dtype=np.uint8).reshape(2, 3)
        rotated = rotate_frame(frame, 90)
        np.testing.assert_array_equal(rotated, np.array([[2, 5], [1, 4], [0, 3]], dtype=np.uint8))

    def test_rotation_rejects_unsupported_angle(self) -> None:
        with self.assertRaises(ValueError):
            rotate_frame(np.zeros((2, 2), dtype=np.uint8), 45)


if __name__ == "__main__":
    unittest.main()
