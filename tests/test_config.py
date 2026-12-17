from pathlib import Path
import unittest

from tanker_watch.config import ConfigurationError, Settings, parse_source


class ConfigTests(unittest.TestCase):
    def test_numeric_source_becomes_camera_index(self) -> None:
        self.assertEqual(parse_source("0"), 0)
        self.assertEqual(parse_source(" rtsp://camera/live "), "rtsp://camera/live")

    def test_minimal_dry_run_configuration(self) -> None:
        settings = Settings.from_mapping({}, require_camera=False, require_telegram=False)
        self.assertIsNone(settings.camera_source)
        self.assertEqual(settings.events_dir, Path("events"))
        self.assertEqual((settings.camera_width, settings.camera_height), (1280, 720))
        self.assertEqual(settings.camera_fourcc, "MJPG")
        self.assertEqual(settings.camera_rotation, 0)
        self.assertTrue(settings.camera_bypass_proxy)
        self.assertEqual(settings.camera_outage_notification_cooldown_seconds, 600.0)
        self.assertEqual(settings.telegram_owner_username, "")
        self.assertTrue(settings.dashboard_enabled)
        self.assertEqual(settings.dashboard_port, 8765)
        self.assertEqual(settings.error_notification_cooldown_seconds, 60.0)
        self.assertEqual(settings.notification_cooldown_seconds, 600.0)
        self.assertTrue(settings.second_stage_enabled)
        self.assertFalse(settings.require_orange_tank)
        self.assertEqual(settings.min_orange_ratio, 0.02)
        self.assertIn(
            "long fuel tanker semi truck with cylindrical tank trailer",
            settings.target_classes,
        )

    def test_owner_username_is_normalized_and_validated(self) -> None:
        settings = Settings.from_mapping(
            {"TELEGRAM_OWNER_USERNAME": "@example_owner"},
            require_camera=False,
            require_telegram=False,
        )
        self.assertEqual(settings.telegram_owner_username, "example_owner")

        with self.assertRaisesRegex(ConfigurationError, "TELEGRAM_OWNER_USERNAME"):
            Settings.from_mapping(
                {"TELEGRAM_OWNER_USERNAME": "bad user"},
                require_camera=False,
                require_telegram=False,
            )

    def test_telegram_requires_token_and_access_hash(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "TELEGRAM_BOT_TOKEN"):
            Settings.from_mapping({}, require_camera=False, require_telegram=True)

    def test_target_must_exist_in_detection_classes(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "TARGET_CLASSES"):
            Settings.from_mapping(
                {"DETECTION_CLASSES": "bus", "TARGET_CLASSES": "fuel tanker truck"},
                require_camera=False,
                require_telegram=False,
            )

    def test_roi_is_validated(self) -> None:
        settings = Settings.from_mapping(
            {"ROI": "0.1,0.2,0.9,1"},
            require_camera=False,
            require_telegram=False,
        )
        self.assertEqual(settings.roi, (0.1, 0.2, 0.9, 1.0))

        with self.assertRaisesRegex(ConfigurationError, "ROI"):
            Settings.from_mapping(
                {"ROI": "0.8,0,0.2,1"},
                require_camera=False,
                require_telegram=False,
            )

    def test_camera_capture_settings_are_validated(self) -> None:
        settings = Settings.from_mapping(
            {"CAMERA_WIDTH": "1920", "CAMERA_HEIGHT": "1080", "CAMERA_FOURCC": "mjpg"},
            require_camera=False,
            require_telegram=False,
        )
        self.assertEqual((settings.camera_width, settings.camera_height), (1920, 1080))
        self.assertEqual(settings.camera_fourcc, "MJPG")

        with self.assertRaisesRegex(ConfigurationError, "CAMERA_FOURCC"):
            Settings.from_mapping(
                {"CAMERA_FOURCC": "MJPEG"},
                require_camera=False,
                require_telegram=False,
            )

        with self.assertRaisesRegex(ConfigurationError, "CAMERA_ROTATION"):
            Settings.from_mapping(
                {"CAMERA_ROTATION": "45"},
                require_camera=False,
                require_telegram=False,
            )

        with self.assertRaisesRegex(ConfigurationError, "DASHBOARD_ENABLED"):
            Settings.from_mapping(
                {"DASHBOARD_ENABLED": "sometimes"},
                require_camera=False,
                require_telegram=False,
            )

    def test_error_notification_cooldown_is_validated(self) -> None:
        settings = Settings.from_mapping(
            {"ERROR_NOTIFICATION_COOLDOWN_SECONDS": "15"},
            require_camera=False,
            require_telegram=False,
        )
        self.assertEqual(settings.error_notification_cooldown_seconds, 15.0)

        with self.assertRaisesRegex(ConfigurationError, "time intervals"):
            Settings.from_mapping(
                {"ERROR_NOTIFICATION_COOLDOWN_SECONDS": "-1"},
                require_camera=False,
                require_telegram=False,
            )

    def test_orange_tank_settings_are_validated(self) -> None:
        settings = Settings.from_mapping(
            {"REQUIRE_ORANGE_TANK": "true", "MIN_ORANGE_RATIO": "0.04"},
            require_camera=False,
            require_telegram=False,
        )
        self.assertTrue(settings.require_orange_tank)
        self.assertEqual(settings.min_orange_ratio, 0.04)

        with self.assertRaisesRegex(ConfigurationError, "MIN_ORANGE_RATIO"):
            Settings.from_mapping(
                {"MIN_ORANGE_RATIO": "1.1"},
                require_camera=False,
                require_telegram=False,
            )

if __name__ == "__main__":
    unittest.main()
