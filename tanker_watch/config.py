from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
import os
import re


class ConfigurationError(ValueError):
    """Raised when an environment setting is absent or invalid."""


def parse_source(value: str) -> str | int:
    value = value.strip()
    if not value:
        raise ConfigurationError("CAMERA_URL is empty")
    if value.isdecimal():
        return int(value)
    return value


def _as_float(values: Mapping[str, str], name: str, default: float) -> float:
    raw = values.get(name, str(default)).strip()
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number, got {raw!r}") from exc


def _as_int(values: Mapping[str, str], name: str, default: int) -> int:
    raw = values.get(name, str(default)).strip()
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer, got {raw!r}") from exc


def _as_bool(values: Mapping[str, str], name: str, default: bool) -> bool:
    raw = values.get(name, "true" if default else "false").strip().casefold()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(f"{name} must be true or false, got {raw!r}")


def _as_csv(values: Mapping[str, str], name: str, default: str) -> tuple[str, ...]:
    items = tuple(item.strip() for item in values.get(name, default).split(",") if item.strip())
    if not items:
        raise ConfigurationError(f"{name} must contain at least one item")
    return items


def _as_roi(values: Mapping[str, str]) -> tuple[float, float, float, float] | None:
    raw = values.get("ROI", "").strip()
    if not raw:
        return None
    try:
        roi = tuple(float(part.strip()) for part in raw.split(","))
    except ValueError as exc:
        raise ConfigurationError("ROI must have the form x1,y1,x2,y2") from exc
    if len(roi) != 4:
        raise ConfigurationError("ROI must contain exactly four numbers")
    x1, y1, x2, y2 = roi
    if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1):
        raise ConfigurationError("ROI coordinates must satisfy 0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1")
    return x1, y1, x2, y2


@dataclass(frozen=True)
class Settings:
    camera_source: str | int | None
    camera_name: str
    camera_width: int
    camera_height: int
    camera_fourcc: str
    camera_rotation: int
    camera_bypass_proxy: bool
    camera_outage_alert_seconds: float
    camera_outage_notification_cooldown_seconds: float
    dashboard_enabled: bool
    dashboard_host: str
    dashboard_port: int
    dashboard_allowed_networks: tuple[str, ...]
    dashboard_access_token_file: Path
    dashboard_session_hours: float
    check_history_size: int
    check_history_interval_seconds: float
    telegram_bot_token: str
    telegram_owner_username: str
    access_code_hash: str
    subscribers_db: Path
    model_name: str
    model_sha256: str
    detection_classes: tuple[str, ...]
    target_classes: frozenset[str]
    min_confidence: float
    require_orange_tank: bool
    min_orange_ratio: float
    image_size: int
    device: str | None
    sample_interval_seconds: float
    clear_misses: int
    notification_cooldown_seconds: float
    error_notification_cooldown_seconds: float
    reconnect_delay_seconds: float
    min_box_area_ratio: float
    min_box_width_ratio: float
    min_box_height_ratio: float
    min_box_aspect_ratio: float
    max_box_aspect_ratio: float
    min_target_aspect_ratio: float
    min_target_area_ratio: float
    min_target_width_ratio: float
    small_target_area_ratio: float
    small_target_min_confidence: float
    reject_edge_clipped: bool
    min_edge_clipped_area_ratio: float
    min_crop_contrast: float
    min_crop_sharpness: float
    second_stage_enabled: bool
    second_stage_model: str
    second_stage_weights_dir: Path
    second_stage_weights_sha256: str
    second_stage_min_positive_similarity: float
    second_stage_min_margin: float
    second_stage_crop_padding: float
    min_roi_box_coverage: float
    roi: tuple[float, float, float, float] | None
    events_dir: Path
    telegram_timeout_seconds: float

    @classmethod
    def from_env(
        cls,
        *,
        require_camera: bool = True,
        require_telegram: bool = True,
    ) -> "Settings":
        from dotenv import load_dotenv

        # This is a single-purpose local service: its project .env must not be
        # silently shadowed by an unrelated global TELEGRAM_BOT_TOKEN.
        load_dotenv(override=True)
        return cls.from_mapping(
            os.environ,
            require_camera=require_camera,
            require_telegram=require_telegram,
        )

    @classmethod
    def from_mapping(
        cls,
        values: Mapping[str, str],
        *,
        require_camera: bool = True,
        require_telegram: bool = True,
    ) -> "Settings":
        source_raw = values.get("CAMERA_URL", "").strip()
        source = parse_source(source_raw) if source_raw else None
        token = values.get("TELEGRAM_BOT_TOKEN", "").strip()
        owner_username = values.get("TELEGRAM_OWNER_USERNAME", "").strip().removeprefix("@")
        access_code_hash = values.get("ACCESS_CODE_HASH", "").strip()
        model_sha256 = values.get("MODEL_SHA256", "").strip().casefold()
        second_stage_weights_sha256 = (
            values.get("SECOND_STAGE_WEIGHTS_SHA256", "").strip().casefold()
        )

        if require_camera and source is None:
            raise ConfigurationError("CAMERA_URL is required")
        if require_telegram and not token:
            raise ConfigurationError("TELEGRAM_BOT_TOKEN is required")
        if owner_username and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", owner_username) is None:
            raise ConfigurationError("TELEGRAM_OWNER_USERNAME is invalid")
        if access_code_hash:
            from tanker_watch.auth import validate_access_code_hash

            try:
                validate_access_code_hash(access_code_hash)
            except ValueError as exc:
                raise ConfigurationError(f"ACCESS_CODE_HASH is invalid: {exc}") from exc
        for name, digest in (
            ("MODEL_SHA256", model_sha256),
            ("SECOND_STAGE_WEIGHTS_SHA256", second_stage_weights_sha256),
        ):
            if digest and (
                len(digest) != 64
                or any(character not in "0123456789abcdef" for character in digest)
            ):
                raise ConfigurationError(f"{name} must contain exactly 64 hexadecimal characters")

        detection_classes = _as_csv(
            values,
            "DETECTION_CLASSES",
            "long fuel tanker semi truck with cylindrical tank trailer,gasoline delivery tanker truck,oil tanker semi trailer,cargo truck,box truck,bus",
        )
        targets = frozenset(
            item.casefold()
            for item in _as_csv(
                values,
                "TARGET_CLASSES",
                "long fuel tanker semi truck with cylindrical tank trailer,gasoline delivery tanker truck,oil tanker semi trailer",
            )
        )
        available = {item.casefold() for item in detection_classes}
        unknown = targets - available
        if unknown:
            raise ConfigurationError(
                "TARGET_CLASSES must also be present in DETECTION_CLASSES: " + ", ".join(sorted(unknown))
            )

        confidence = _as_float(values, "MIN_CONFIDENCE", 0.25)
        require_orange_tank = _as_bool(values, "REQUIRE_ORANGE_TANK", False)
        min_orange_ratio = _as_float(values, "MIN_ORANGE_RATIO", 0.02)
        sample_interval = _as_float(values, "SAMPLE_INTERVAL_SECONDS", 1.0)
        cooldown = _as_float(values, "NOTIFICATION_COOLDOWN_SECONDS", 600.0)
        error_cooldown = _as_float(values, "ERROR_NOTIFICATION_COOLDOWN_SECONDS", 60.0)
        reconnect_delay = _as_float(values, "RECONNECT_DELAY_SECONDS", 5.0)
        min_area = _as_float(values, "MIN_BOX_AREA_RATIO", 0.003)
        min_width = _as_float(values, "MIN_BOX_WIDTH_RATIO", 0.02)
        min_height = _as_float(values, "MIN_BOX_HEIGHT_RATIO", 0.02)
        min_aspect = _as_float(values, "MIN_BOX_ASPECT_RATIO", 0.2)
        max_aspect = _as_float(values, "MAX_BOX_ASPECT_RATIO", 8.0)
        min_target_aspect = _as_float(values, "MIN_TARGET_ASPECT_RATIO", 1.8)
        min_target_area = _as_float(values, "MIN_TARGET_AREA_RATIO", 0.07)
        min_target_width = _as_float(values, "MIN_TARGET_WIDTH_RATIO", 0.28)
        small_target_area = _as_float(
            values,
            "SMALL_TARGET_AREA_RATIO",
            max(0.01, min_area),
        )
        small_target_confidence = _as_float(
            values,
            "SMALL_TARGET_MIN_CONFIDENCE",
            max(0.5, confidence),
        )
        reject_edge_clipped = _as_bool(values, "REJECT_EDGE_CLIPPED", True)
        min_edge_clipped_area = _as_float(values, "MIN_EDGE_CLIPPED_AREA_RATIO", 0.05)
        min_crop_contrast = _as_float(values, "MIN_CROP_CONTRAST", 8.0)
        min_crop_sharpness = _as_float(values, "MIN_CROP_SHARPNESS", 10.0)
        second_stage_enabled = _as_bool(values, "SECOND_STAGE_ENABLED", True)
        second_stage_min_positive = _as_float(
            values,
            "SECOND_STAGE_MIN_POSITIVE_SIMILARITY",
            0.24,
        )
        second_stage_min_margin = _as_float(values, "SECOND_STAGE_MIN_MARGIN", 0.04)
        second_stage_crop_padding = _as_float(values, "SECOND_STAGE_CROP_PADDING", 0.08)
        min_roi_box_coverage = _as_float(values, "MIN_ROI_BOX_COVERAGE", 0.6)
        telegram_timeout = _as_float(values, "TELEGRAM_TIMEOUT_SECONDS", 20.0)
        image_size = _as_int(values, "IMAGE_SIZE", 640)
        camera_width = _as_int(values, "CAMERA_WIDTH", 1280)
        camera_height = _as_int(values, "CAMERA_HEIGHT", 720)
        camera_fourcc = values.get("CAMERA_FOURCC", "MJPG").strip().upper() or "MJPG"
        camera_rotation = _as_int(values, "CAMERA_ROTATION", 0)
        camera_bypass_proxy = _as_bool(values, "CAMERA_BYPASS_PROXY", True)
        camera_outage_alert = _as_float(values, "CAMERA_OUTAGE_ALERT_SECONDS", 900.0)
        camera_outage_notification_cooldown = _as_float(
            values,
            "CAMERA_OUTAGE_NOTIFICATION_COOLDOWN_SECONDS",
            600.0,
        )
        dashboard_enabled = _as_bool(values, "DASHBOARD_ENABLED", True)
        dashboard_host = values.get("DASHBOARD_HOST", "127.0.0.1").strip() or "127.0.0.1"
        dashboard_port = _as_int(values, "DASHBOARD_PORT", 8765)
        dashboard_allowed_networks = _as_csv(
            values,
            "DASHBOARD_ALLOWED_NETWORKS",
            "127.0.0.1/32,::1/128",
        )
        dashboard_session_hours = _as_float(values, "DASHBOARD_SESSION_HOURS", 12.0)
        check_history_size = _as_int(values, "CHECK_HISTORY_SIZE", 12)
        check_history_interval = _as_float(values, "CHECK_HISTORY_INTERVAL_SECONDS", 0.75)
        clear_misses = _as_int(values, "CLEAR_MISSES", 5)

        if not 0 < confidence <= 1:
            raise ConfigurationError("MIN_CONFIDENCE must be in (0, 1]")
        if not 0 <= min_orange_ratio <= 1:
            raise ConfigurationError("MIN_ORANGE_RATIO must be in [0, 1]")
        if (
            sample_interval <= 0
            or cooldown < 0
            or error_cooldown < 0
            or reconnect_delay <= 0
            or camera_outage_alert <= 0
            or camera_outage_notification_cooldown <= 0
            or telegram_timeout <= 0
            or check_history_interval <= 0
        ):
            raise ConfigurationError("time intervals must be positive (cooldown may be zero)")
        if not 0 <= min_area < 1:
            raise ConfigurationError("MIN_BOX_AREA_RATIO must be in [0, 1)")
        if not all(0 <= value < 1 for value in (min_width, min_height)):
            raise ConfigurationError("MIN_BOX_WIDTH_RATIO and MIN_BOX_HEIGHT_RATIO must be in [0, 1)")
        if min_aspect <= 0 or max_aspect <= min_aspect:
            raise ConfigurationError(
                "MIN_BOX_ASPECT_RATIO must be positive and smaller than MAX_BOX_ASPECT_RATIO"
            )
        if not min_aspect <= min_target_aspect <= max_aspect:
            raise ConfigurationError(
                "MIN_TARGET_ASPECT_RATIO must be between MIN_BOX_ASPECT_RATIO and MAX_BOX_ASPECT_RATIO"
            )
        if not min_area <= min_target_area < 1:
            raise ConfigurationError(
                "MIN_TARGET_AREA_RATIO must be at least MIN_BOX_AREA_RATIO and smaller than 1"
            )
        if not min_width <= min_target_width < 1:
            raise ConfigurationError(
                "MIN_TARGET_WIDTH_RATIO must be at least MIN_BOX_WIDTH_RATIO and smaller than 1"
            )
        if not min_area <= small_target_area < 1:
            raise ConfigurationError(
                "SMALL_TARGET_AREA_RATIO must be at least MIN_BOX_AREA_RATIO and smaller than 1"
            )
        if not confidence <= small_target_confidence <= 1:
            raise ConfigurationError(
                "SMALL_TARGET_MIN_CONFIDENCE must be between MIN_CONFIDENCE and 1"
            )
        if min_crop_contrast < 0 or min_crop_sharpness < 0:
            raise ConfigurationError("MIN_CROP_CONTRAST and MIN_CROP_SHARPNESS cannot be negative")
        if not -1 <= second_stage_min_positive <= 1:
            raise ConfigurationError("SECOND_STAGE_MIN_POSITIVE_SIMILARITY must be in [-1, 1]")
        if not -2 <= second_stage_min_margin <= 2:
            raise ConfigurationError("SECOND_STAGE_MIN_MARGIN must be in [-2, 2]")
        if not 0 <= second_stage_crop_padding <= 0.5:
            raise ConfigurationError("SECOND_STAGE_CROP_PADDING must be in [0, 0.5]")
        if not 0 <= min_edge_clipped_area < 1:
            raise ConfigurationError("MIN_EDGE_CLIPPED_AREA_RATIO must be in [0, 1)")
        if not 0 <= min_roi_box_coverage <= 1:
            raise ConfigurationError("MIN_ROI_BOX_COVERAGE must be in [0, 1]")
        if image_size < 160:
            raise ConfigurationError("IMAGE_SIZE must be at least 160")
        if camera_width < 160 or camera_height < 120:
            raise ConfigurationError("CAMERA_WIDTH and CAMERA_HEIGHT are too small")
        if len(camera_fourcc) != 4:
            raise ConfigurationError("CAMERA_FOURCC must contain exactly four characters")
        if camera_rotation not in {0, 90, 180, 270}:
            raise ConfigurationError("CAMERA_ROTATION must be one of 0, 90, 180, 270 degrees")
        if not 0 <= dashboard_port <= 65535:
            raise ConfigurationError("DASHBOARD_PORT must be between 0 and 65535")
        try:
            from tanker_watch.security import parse_allowed_networks

            parse_allowed_networks(dashboard_allowed_networks)
        except ValueError as exc:
            raise ConfigurationError(f"DASHBOARD_ALLOWED_NETWORKS is invalid: {exc}") from exc
        if not 0 < dashboard_session_hours <= 168:
            raise ConfigurationError("DASHBOARD_SESSION_HOURS must be in (0, 168]")
        if not 1 <= check_history_size <= 100:
            raise ConfigurationError("CHECK_HISTORY_SIZE must be between 1 and 100")
        if clear_misses < 1:
            raise ConfigurationError("CLEAR_MISSES must be at least 1")

        return cls(
            camera_source=source,
            camera_name=values.get("CAMERA_NAME", "Камера").strip() or "Камера",
            camera_width=camera_width,
            camera_height=camera_height,
            camera_fourcc=camera_fourcc,
            camera_rotation=camera_rotation,
            camera_bypass_proxy=camera_bypass_proxy,
            camera_outage_alert_seconds=camera_outage_alert,
            camera_outage_notification_cooldown_seconds=camera_outage_notification_cooldown,
            dashboard_enabled=dashboard_enabled,
            dashboard_host=dashboard_host,
            dashboard_port=dashboard_port,
            dashboard_allowed_networks=dashboard_allowed_networks,
            dashboard_access_token_file=Path(
                values.get(
                    "DASHBOARD_ACCESS_TOKEN_FILE",
                    "data/dashboard_access_token.txt",
                ).strip()
                or "data/dashboard_access_token.txt"
            ),
            dashboard_session_hours=dashboard_session_hours,
            check_history_size=check_history_size,
            check_history_interval_seconds=check_history_interval,
            telegram_bot_token=token,
            telegram_owner_username=owner_username,
            access_code_hash=access_code_hash,
            subscribers_db=Path(
                values.get("SUBSCRIBERS_DB", "data/subscribers.sqlite3").strip()
                or "data/subscribers.sqlite3"
            ),
            model_name=values.get("MODEL_NAME", "yolov8s-worldv2.pt").strip() or "yolov8s-worldv2.pt",
            model_sha256=model_sha256,
            detection_classes=detection_classes,
            target_classes=targets,
            min_confidence=confidence,
            require_orange_tank=require_orange_tank,
            min_orange_ratio=min_orange_ratio,
            image_size=image_size,
            device=values.get("DEVICE", "").strip() or None,
            sample_interval_seconds=sample_interval,
            clear_misses=clear_misses,
            notification_cooldown_seconds=cooldown,
            error_notification_cooldown_seconds=error_cooldown,
            reconnect_delay_seconds=reconnect_delay,
            min_box_area_ratio=min_area,
            min_box_width_ratio=min_width,
            min_box_height_ratio=min_height,
            min_box_aspect_ratio=min_aspect,
            max_box_aspect_ratio=max_aspect,
            min_target_aspect_ratio=min_target_aspect,
            min_target_area_ratio=min_target_area,
            min_target_width_ratio=min_target_width,
            small_target_area_ratio=small_target_area,
            small_target_min_confidence=small_target_confidence,
            reject_edge_clipped=reject_edge_clipped,
            min_edge_clipped_area_ratio=min_edge_clipped_area,
            min_crop_contrast=min_crop_contrast,
            min_crop_sharpness=min_crop_sharpness,
            second_stage_enabled=second_stage_enabled,
            second_stage_model=(
                values.get("SECOND_STAGE_MODEL", "ViT-B/32").strip() or "ViT-B/32"
            ),
            second_stage_weights_dir=Path(
                values.get("SECOND_STAGE_WEIGHTS_DIR", "weights/clip").strip()
                or "weights/clip"
            ),
            second_stage_weights_sha256=second_stage_weights_sha256,
            second_stage_min_positive_similarity=second_stage_min_positive,
            second_stage_min_margin=second_stage_min_margin,
            second_stage_crop_padding=second_stage_crop_padding,
            min_roi_box_coverage=min_roi_box_coverage,
            roi=_as_roi(values),
            events_dir=Path(values.get("EVENTS_DIR", "events").strip() or "events"),
            telegram_timeout_seconds=telegram_timeout,
        )
