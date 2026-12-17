from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import TYPE_CHECKING

from tanker_watch import __version__
from tanker_watch.config import ConfigurationError, Settings, parse_source
from tanker_watch.error_alerts import TelegramErrorHandler
from tanker_watch.modes import TEST_MODE, WORK_MODE, profile_for
from tanker_watch.state import PresenceGate


if TYPE_CHECKING:
    import numpy as np

    from tanker_watch.detector import Detection, TankerDetector
    from tanker_watch.telegram import TelegramService


LOG = logging.getLogger(__name__)
TELEGRAM_TOKEN_PATTERN = re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")
SHUTDOWN_REQUEST_PATH = Path("data/shutdown.request")


class SecretRedactingFormatter(logging.Formatter):
    """Remove Telegram bot tokens even from third-party log and traceback text."""

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        return TELEGRAM_TOKEN_PATTERN.sub("<telegram-token-redacted>", rendered)


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    formatter = SecretRedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
    # Connection-pool debug lines include full request paths and add little diagnostic value here.
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Обнаружение бензовозов и уведомления в Telegram")
    parser.add_argument("--source", help="переопределить CAMERA_URL")
    parser.add_argument("--image", type=Path, help="проверить один снимок вместо видеопотока")
    parser.add_argument("--test-telegram", action="store_true", help="проверить бота и уведомить подписчиков")
    parser.add_argument("--bot-only", action="store_true", help="запустить только регистрацию в Telegram")
    parser.add_argument(
        "--generate-access-code",
        action="store_true",
        help="создать новый одноразовый код регистрации",
    )
    parser.add_argument("--dry-run", action="store_true", help="сохранять события локально, не отправлять в Telegram")
    parser.add_argument("--verbose", action="store_true", help="подробный журнал")
    return parser


def make_detector(settings: Settings) -> TankerDetector:
    from tanker_watch.detector import TankerDetector
    from tanker_watch.second_stage import ClipTankerVerifier

    secondary_verifier = (
        ClipTankerVerifier(
            model_name=settings.second_stage_model,
            weights_dir=settings.second_stage_weights_dir,
            weights_sha256=settings.second_stage_weights_sha256,
            device=settings.device,
            min_positive_similarity=settings.second_stage_min_positive_similarity,
            min_margin=settings.second_stage_min_margin,
            crop_padding=settings.second_stage_crop_padding,
        )
        if settings.second_stage_enabled
        else None
    )

    return TankerDetector(
        model_name=settings.model_name,
        model_sha256=settings.model_sha256,
        detection_classes=settings.detection_classes,
        target_classes=settings.target_classes,
        min_confidence=settings.min_confidence,
        require_orange_tank=settings.require_orange_tank,
        min_orange_ratio=settings.min_orange_ratio,
        image_size=settings.image_size,
        device=settings.device,
        min_box_area_ratio=settings.min_box_area_ratio,
        min_box_width_ratio=settings.min_box_width_ratio,
        min_box_height_ratio=settings.min_box_height_ratio,
        min_box_aspect_ratio=settings.min_box_aspect_ratio,
        max_box_aspect_ratio=settings.max_box_aspect_ratio,
        min_target_aspect_ratio=settings.min_target_aspect_ratio,
        min_target_area_ratio=settings.min_target_area_ratio,
        min_target_width_ratio=settings.min_target_width_ratio,
        small_target_area_ratio=settings.small_target_area_ratio,
        small_target_min_confidence=settings.small_target_min_confidence,
        reject_edge_clipped=settings.reject_edge_clipped,
        min_edge_clipped_area_ratio=settings.min_edge_clipped_area_ratio,
        min_crop_contrast=settings.min_crop_contrast,
        min_crop_sharpness=settings.min_crop_sharpness,
        min_roi_box_coverage=settings.min_roi_box_coverage,
        secondary_verifier=secondary_verifier,
        roi=settings.roi,
    )


def compute_device_label(settings: Settings) -> str:
    if (settings.device or "").casefold() == "cpu":
        return "CPU"
    try:
        import torch

        if torch.cuda.is_available():
            index = int(settings.device) if (settings.device or "").isdigit() else 0
            return f"GPU · {torch.cuda.get_device_name(index)}"
    except (ImportError, RuntimeError, ValueError):
        pass
    return settings.device or "автовыбор"


def configure_compute_runtime(settings: Settings) -> None:
    """Reserve CPU capacity for camera I/O and the dashboard on CPU-only hosts."""
    try:
        import cv2
        import torch

        requested = (settings.device or "").casefold()
        uses_cpu = requested == "cpu" or not torch.cuda.is_available()
        if not uses_cpu:
            return
        logical_cpus = os.cpu_count() or 2
        torch_threads = max(1, min(4, logical_cpus - 1))
        torch.set_num_threads(torch_threads)
        try:
            torch.set_num_interop_threads(1)
        except RuntimeError:
            # PyTorch only permits this setting before parallel work begins.
            pass
        cv2.setNumThreads(1)
        LOG.info("CPU-профиль: %d потока(ов) PyTorch, один поток OpenCV", torch_threads)
    except ImportError:
        return


def encode_jpeg(frame: np.ndarray) -> bytes:
    import cv2

    ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
        raise RuntimeError("Не удалось закодировать кадр в JPEG")
    return encoded.tobytes()


def candidate_crop(
    frame: np.ndarray,
    box: tuple[int, int, int, int],
    padding_ratio: float = 0.08,
    max_side: int = 480,
) -> np.ndarray | None:
    """Create a small analysis crop without retaining the full camera frame."""
    height, width = frame.shape[:2]
    x1, y1, x2, y2 = box
    box_width, box_height = max(0, x2 - x1), max(0, y2 - y1)
    padding_x = max(4, round(box_width * padding_ratio))
    padding_y = max(4, round(box_height * padding_ratio))
    left, right = max(0, x1 - padding_x), min(width, x2 + padding_x)
    top, bottom = max(0, y1 - padding_y), min(height, y2 + padding_y)
    if right <= left or bottom <= top:
        return None
    crop = frame[top:bottom, left:right]
    longest_side = max(crop.shape[:2])
    if longest_side > max_side:
        import cv2

        scale = max_side / longest_side
        crop = cv2.resize(
            crop,
            (max(1, round(crop.shape[1] * scale)), max(1, round(crop.shape[0] * scale))),
            interpolation=cv2.INTER_AREA,
        )
    return crop


def event_caption(settings: Settings, detections: list[Detection], mode: str = WORK_MODE) -> str:
    timestamp = datetime.now().astimezone().strftime("%d.%m.%Y %H:%M:%S")
    headline = (
        "🚦Тестовый режим: обнаружен легковой автомобиль"
        if mode == TEST_MODE
        else "🚨Обнаружен бензовоз или подходящий грузовик"
    )
    return f"{headline}\nВремя: {timestamp}"


def save_event(settings: Settings, jpeg: bytes, prefix: str = "tanker") -> Path:
    settings.events_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
    path = settings.events_dir / f"{prefix}_{timestamp}.jpg"
    path.write_bytes(jpeg)
    return path


def read_image(path: Path) -> np.ndarray:
    import cv2
    import numpy as np

    # imdecode handles Cyrillic Windows paths more reliably than cv2.imread.
    try:
        data = np.fromfile(path, dtype=np.uint8)
    except OSError as exc:
        raise RuntimeError(f"Не удалось прочитать файл {path}: {exc}") from exc
    frame = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if frame is None:
        raise RuntimeError(f"Файл не является читаемым изображением: {path}")
    return frame


def handle_detection(
    settings: Settings,
    detector: TankerDetector,
    notifier: TelegramService | None,
    frame: np.ndarray,
    detections: list[Detection],
    *,
    prefix: str = "tanker",
    mode: str = WORK_MODE,
) -> Path | None:
    annotated = detector.annotate(frame, detections)
    jpeg = encode_jpeg(annotated)
    if notifier is not None:
        raw_jpeg = encode_jpeg(frame)
        recipients = notifier.send_photos(jpeg, raw_jpeg, event_caption(settings, detections, mode))
        LOG.info(
            "Уведомление (разметка + raw) отправлено получателям: %d; локальные копии не создавались",
            recipients,
        )
        return None
    path = save_event(settings, jpeg, prefix=prefix)
    LOG.info("Dry-run: кадр сохранён без отправки: %s", path)
    return path


def sequence_caption(
    settings: Settings,
    snapshots: list[tuple[np.ndarray, list[Detection]]],
    mode: str,
) -> str:
    latest_detections = snapshots[-1][1]
    confidences = [
        max(item.confidence for item in detections)
        for _, detections in snapshots
    ]
    confidence_chain = " → ".join(f"{value:.0%}" for value in confidences)
    confidence_label = "Уверенность" if len(confidences) == 1 else "Уверенность по кадрам"
    return (
        event_caption(settings, latest_detections, mode)
        + f"\n{confidence_label}: {confidence_chain}"
    )


def handle_detection_sequence(
    settings: Settings,
    detector: TankerDetector,
    notifier: TelegramService | None,
    snapshots: list[tuple[np.ndarray, list[Detection]]],
    *,
    prefix: str = "tanker",
    mode: str = WORK_MODE,
    persist: bool = False,
) -> list[Path]:
    if not snapshots:
        raise ValueError("Для уведомления нужен хотя бы один кадр")
    frame_pairs: list[tuple[bytes, bytes]] = []
    paths: list[Path] = []
    for index, (frame, detections) in enumerate(snapshots, start=1):
        annotated_jpeg = encode_jpeg(detector.annotate(frame, detections))
        raw_jpeg = encode_jpeg(frame)
        frame_pairs.append((annotated_jpeg, raw_jpeg))
    if notifier is not None:
        recipients = notifier.send_frame_pairs(
            frame_pairs,
            sequence_caption(settings, snapshots, mode),
        )
        LOG.info(
            "Уведомление из %d кадров (%d фото) отправлено получателям: %d; локальные копии не создавались",
            len(snapshots),
            len(frame_pairs) * 2,
            recipients,
        )
    elif persist:
        for index, (annotated_jpeg, _) in enumerate(frame_pairs, start=1):
            paths.append(save_event(settings, annotated_jpeg, prefix=f"{prefix}-{index}"))
        LOG.info("Кадры события сохранены без отправки: %s", ", ".join(str(path) for path in paths))
    else:
        LOG.info("Уведомления выключены; кадры события отброшены без сохранения")
    return paths


def run_single_image(settings: Settings, image_path: Path, dry_run: bool) -> int:
    detector = make_detector(settings)
    frame = read_image(image_path)
    detections = detector.detect(frame)
    if not detections:
        LOG.info("Бензовоз на снимке не обнаружен")
        return 0
    notifier = None
    if not dry_run:
        from tanker_watch.telegram import TelegramService

        notifier = TelegramService(
            settings.telegram_bot_token,
            settings.access_code_hash,
            settings.subscribers_db,
            settings.telegram_timeout_seconds,
            owner_username=settings.telegram_owner_username,
        )
    path = handle_detection(settings, detector, notifier, frame, detections, prefix="check")
    LOG.info("Найдено объектов: %d; результат: %s", len(detections), path)
    return 0


def service_shutdown_message(reason: str, occurred_at: datetime | None = None) -> str:
    """Build the concise operational notification sent when monitoring exits."""
    timestamp = occurred_at or datetime.now().astimezone()
    return (
        "🛑 Сервис завершил работу\n"
        f"Время: {timestamp.strftime('%d.%m.%Y %H:%M:%S')}\n"
        f"Причина: {reason}"
    )


def consume_shutdown_request(path: Path = SHUTDOWN_REQUEST_PATH) -> bool:
    """Consume the local one-shot request used for graceful service restarts."""
    if not path.is_file():
        return False
    try:
        path.unlink()
    except OSError:
        LOG.exception("Не удалось удалить сигнал мягкой остановки: %s", path)
    return True


def service_health_message(status: dict[str, object] | None) -> str:
    """Format the live status returned by the Telegram /health command."""
    current = status or {}
    camera_online = bool(current.get("camera_online"))
    model_ready = bool(current.get("model_ready"))
    healthy = camera_online and model_ready
    version = str(current.get("app_version") or __version__)
    last_frame = current.get("last_frame_at")
    if isinstance(last_frame, str) and last_frame:
        try:
            last_frame = datetime.fromisoformat(last_frame).astimezone().strftime(
                "%d.%m.%Y %H:%M:%S"
            )
        except ValueError:
            pass
    lines = [
        "✅ Сервис работает" if healthy else "⚠️ Сервис ещё не готов",
        f"Версия: {version}",
        f"Камера: {'онлайн' if camera_online else 'нет сигнала'}",
        f"Модель: {'готова' if model_ready else 'не готова'}",
    ]
    compute_device = current.get("compute_device")
    if compute_device:
        lines.append(f"Вычисления: {compute_device}")
    if last_frame:
        lines.append(f"Последний кадр: {last_frame}")
    error = current.get("error")
    if error:
        lines.append(f"Ошибка: {str(error)[:160]}")
    return "\n".join(lines)


def notify_service_shutdown(
    notifier: TelegramService | None,
    reason: str,
    occurred_at: datetime | None = None,
) -> int:
    """Best-effort shutdown notice to the earliest active subscriber only."""
    if notifier is None:
        return 0
    try:
        sent = notifier.send_message_to_first(
            service_shutdown_message(reason, occurred_at)
        )
        LOG.info("Отбивка об остановке отправлена первому пользователю: %d", sent)
        return sent
    except Exception:
        # Shutdown cleanup must continue even when Telegram is unavailable.
        LOG.exception("Не удалось отправить отбивку об остановке сервиса")
        return 0


def run_monitor(settings: Settings, dry_run: bool) -> int:
    from tanker_watch.dashboard import DashboardServer, DashboardState
    from tanker_watch.hardware import HardwareTemperatureMonitor
    from tanker_watch.second_stage_report import SecondStageReportStore
    from tanker_watch.security import load_or_create_secret
    from tanker_watch.video import CameraOutageGate, LatestFrameReader

    if settings.camera_source is None:
        raise ConfigurationError("CAMERA_URL or --source is required")
    notifier = None
    dashboard = None
    dashboard_state = None
    error_handler = None
    temperature_monitor = HardwareTemperatureMonitor()
    temperature_monitor.start()
    dashboard_access_token = (
        load_or_create_secret(settings.dashboard_access_token_file)
        if settings.dashboard_enabled
        else None
    )
    second_stage_report_store = SecondStageReportStore(
        Path("data/second_stage_report.sqlite3")
    )
    if not dry_run:
        from tanker_watch.telegram import TelegramService

        notifier = TelegramService(
            settings.telegram_bot_token,
            settings.access_code_hash,
            settings.subscribers_db,
            settings.telegram_timeout_seconds,
            health_provider=lambda: service_health_message(
                dashboard_state.snapshot() if dashboard_state is not None else None
            ),
            owner_username=settings.telegram_owner_username,
        )
        notifier.start()
        error_handler = TelegramErrorHandler(
            notifier.send_message_to_first,
            enabled=lambda: (
                dashboard_state.notifications_enabled
                if dashboard_state is not None
                else True
            ),
            camera_name=settings.camera_name,
            cooldown_seconds=settings.error_notification_cooldown_seconds,
        )
        logging.getLogger().addHandler(error_handler)
    subscriber_count = notifier.store.active_count() if notifier is not None else 0
    if settings.dashboard_enabled:
        initial_profile = profile_for(WORK_MODE, settings.detection_classes, settings.target_classes)
        dashboard_state = DashboardState(
            camera_name=settings.camera_name,
            search_classes=initial_profile.detection_classes,
            required_hits=1,
            telegram_ready=notifier.available if notifier is not None else False,
            subscribers=subscriber_count,
            notifications_enabled=not dry_run and notifier is not None,
            roi_path=Path("data/roi_polygon.json"),
            mode=WORK_MODE,
            history_limit=settings.check_history_size,
            second_stage_report_store=second_stage_report_store,
        )
        dashboard_state.update(
            analysis_interval_seconds=settings.sample_interval_seconds,
        )
        if settings.dashboard_enabled:
            dashboard = DashboardServer(
                settings.dashboard_host,
                settings.dashboard_port,
                dashboard_state,
                access_token=dashboard_access_token,
                allowed_networks=settings.dashboard_allowed_networks,
                session_hours=settings.dashboard_session_hours,
                subscriber_store=notifier.store if notifier is not None else None,
            )
            dashboard.start()
    try:
        configure_compute_runtime(settings)
        detector = make_detector(settings)
        if dashboard_state is not None:
            dashboard_state.update(
                model_ready=True,
                decision="Ожидание камеры…",
                compute_device=compute_device_label(settings),
            )
    except Exception:
        LOG.exception("Не удалось инициализировать модель распознавания")
        if dashboard is not None:
            dashboard.close()
        if error_handler is not None:
            logging.getLogger().removeHandler(error_handler)
            error_handler.close()
        if notifier is not None:
            notify_service_shutdown(notifier, "ошибка запуска")
            notifier.close()
        temperature_monitor.close()
        raise
    gate = PresenceGate(
        required_hits=1,
        clear_misses=settings.clear_misses,
        cooldown_seconds=settings.notification_cooldown_seconds,
    )
    last_sequence = 0
    last_processed_at = -float("inf")
    alert_count = 0
    last_notifications_enabled = not dry_run and notifier is not None
    active_mode = WORK_MODE
    applied_roi_polygon = None
    filter_totals: dict[str, int] = {}
    last_history_at = -float("inf")
    last_report_prune_at = time.monotonic()
    outage_gate = CameraOutageGate(
        settings.camera_outage_alert_seconds,
        settings.camera_outage_notification_cooldown_seconds,
        now=time.monotonic(),
    )
    LOG.info("Мониторинг запущен. Для остановки нажмите Ctrl+C")

    shutdown_reason = "штатная остановка"
    try:
        with LatestFrameReader(
            settings.camera_source,
            settings.reconnect_delay_seconds,
            width=settings.camera_width,
            height=settings.camera_height,
            fourcc=settings.camera_fourcc,
            rotation=settings.camera_rotation,
            bypass_proxy=settings.camera_bypass_proxy,
        ) as reader:
            while True:
                if consume_shutdown_request():
                    shutdown_reason = "запрошен перезапуск"
                    LOG.info("Получен локальный запрос на мягкую остановку")
                    break
                sequence, frame = reader.get(after_sequence=last_sequence, timeout=10.0)
                if frame is None:
                    now = time.monotonic()
                    if outage_gate.should_alert(now):
                        LOG.warning(
                            "Нет сигнала камеры более %.0f с; переподключение продолжается",
                            outage_gate.outage_seconds(now),
                        )
                    else:
                        LOG.info("Ожидание свежего кадра от камеры")
                    if dashboard_state is not None:
                        dashboard_state.update(camera_online=False, decision="Нет сигнала камеры", error=True)
                    continue
                last_sequence = sequence
                now = time.monotonic()
                recovered_after = outage_gate.note_frame(now)
                if recovered_after is not None:
                    LOG.info("Сигнал камеры восстановлен после %.0f с", recovered_after)
                    if error_handler is not None:
                        timestamp = datetime.now().astimezone().strftime("%d.%m.%Y %H:%M")
                        error_handler.send_notice(
                            "✅ Подключение к камере восстановлено\n"
                            f"{settings.camera_name} · {timestamp}"
                        )
                if now - last_processed_at < settings.sample_interval_seconds:
                    continue
                if dashboard_state is not None:
                    requested_mode = dashboard_state.mode
                    if requested_mode != active_mode:
                        profile = profile_for(requested_mode, settings.detection_classes, settings.target_classes)
                        detector.set_profile(profile.detection_classes, profile.target_classes)
                        active_mode = requested_mode
                        gate.delivery_failed(now, retry_seconds=0)
                        dashboard_state.update(search_classes=list(profile.detection_classes), mode=active_mode)
                    current_roi_polygon = dashboard_state.roi_polygon
                    if current_roi_polygon != applied_roi_polygon:
                        detector.set_roi_polygon(current_roi_polygon)
                        applied_roi_polygon = current_roi_polygon
                        gate.delivery_failed(now, retry_seconds=0)
                inference_started = time.perf_counter()
                observations = detector.analyze(frame)
                inference_ms = (time.perf_counter() - inference_started) * 1000
                # Count the sampling interval from completed inference. This
                # leaves CPU-only systems time to drain the camera stream.
                last_processed_at = time.monotonic()
                frame_filter_metrics = detector.last_metrics.as_dict()
                report_changed = False
                for check in detector.last_metrics.checks:
                    if (
                        check.secondary_verified is None
                        or check.secondary_positive_similarity is None
                        or check.secondary_negative_similarity is None
                        or check.secondary_margin is None
                    ):
                        continue
                    report_id = second_stage_report_store.record(
                        frame,
                        label=check.label,
                        first_confidence=check.confidence,
                        box=check.box,
                        accepted=check.secondary_verified,
                        positive_similarity=check.secondary_positive_similarity,
                        negative_similarity=check.secondary_negative_similarity,
                        margin=check.secondary_margin,
                    )
                    report_changed = report_changed or report_id is not None
                if now - last_report_prune_at >= 60:
                    second_stage_report_store.prune()
                    last_report_prune_at = now
                if report_changed and dashboard_state is not None:
                    dashboard_state.refresh_second_stage_report(settings.check_history_size)
                for metric_name, metric_value in frame_filter_metrics.items():
                    filter_totals[metric_name] = filter_totals.get(metric_name, 0) + metric_value
                if dashboard_state is not None and detector.last_metrics.checks:
                    visible_checks = [
                        check
                        for check in detector.last_metrics.checks
                        if check.is_target_candidate
                    ]
                    has_target = any(
                        check.decision == "target" for check in visible_checks
                    )
                    history_interval = (
                        min(0.25, settings.check_history_interval_seconds)
                        if has_target
                        else settings.check_history_interval_seconds
                    )
                    if now - last_history_at >= history_interval:
                        priority = {"target": 0, "rejected": 1}
                        history_items: list[tuple[bytes, dict[str, object]]] = []
                        for check in sorted(
                            visible_checks,
                            key=lambda item: (
                                priority.get(item.decision, 3),
                                -item.confidence,
                            ),
                        )[:4]:
                            crop = candidate_crop(frame, check.box)
                            if crop is not None:
                                history_items.append((encode_jpeg(crop), check.as_dict()))
                        if history_items:
                            dashboard_state.record_checks(history_items)
                            last_history_at = now
                notifications_enabled = (
                    dashboard_state.notifications_enabled
                    if dashboard_state is not None
                    else last_notifications_enabled
                )
                if notifications_enabled != last_notifications_enabled:
                    # Re-arm an object that is already visible when the user turns
                    # notifications back on, without waiting for it to leave frame.
                    gate.delivery_failed(now, retry_seconds=0)
                    last_notifications_enabled = notifications_enabled
                detections = [item for item in observations if item.is_target]
                should_alert = gate.observe(bool(detections), now)
                delivery_error: str | None = None
                if should_alert:
                    try:
                        snapshots = [(frame, detections)]
                        if notifications_enabled and notifier is not None:
                            handle_detection_sequence(
                                settings,
                                detector,
                                notifier,
                                snapshots,
                                mode=active_mode,
                            )
                            alert_count += 1
                        else:
                            paths = handle_detection_sequence(
                                settings,
                                detector,
                                None,
                                snapshots,
                                mode=active_mode,
                                persist=dry_run,
                            )
                            if paths:
                                LOG.info("Dry-run: событие сохранено: %s", paths)
                    except Exception:
                        gate.delivery_failed(now)
                        delivery_error = "Ошибка отправки уведомления"
                        LOG.exception("Не удалось доставить событие; повторная попытка будет через 10 секунд")
                elif detections:
                    LOG.debug("Кандидат: %s", ", ".join(f"{d.label} {d.confidence:.0%}" for d in detections))
                if dashboard_state is not None:
                    if delivery_error:
                        decision = delivery_error
                    elif not notifications_enabled:
                        decision = "Уведомления выключены"
                    elif gate.active:
                        decision = (
                            "Легковая машина обнаружена"
                            if active_mode == TEST_MODE
                            else "Бензовоз обнаружен"
                        )
                    elif detections:
                        decision = (
                            "Проверка легковой машины"
                            if active_mode == TEST_MODE
                            else "Проверка кандидата"
                        )
                    else:
                        decision = (
                            "Легковые машины не обнаружены"
                            if active_mode == TEST_MODE
                            else "Бензовоз не обнаружен"
                        )
                    # Auxiliary negative classes improve YOLO-World classification,
                    # but only actual profile targets belong in the operator UI.
                    annotated = detector.annotate(frame, detections)
                    annotated_jpeg = encode_jpeg(annotated)
                    height, width = frame.shape[:2]
                    dashboard_state.publish_frame(
                        annotated_jpeg,
                        **temperature_monitor.snapshot(),
                        camera_online=True,
                        model_ready=True,
                        telegram_ready=notifier.available if notifier is not None else False,
                        subscribers=notifier.store.active_count() if notifier is not None else 0,
                        decision=decision,
                        error=delivery_error,
                        inference_ms=round(inference_ms, 1),
                        width=width,
                        height=height,
                        hit_streak=gate.hit_streak,
                        target_count=len(detections),
                        alert_count=alert_count,
                        objects=[
                            {
                                "label": item.label,
                                "confidence": round(item.confidence, 4),
                                "target": item.is_target,
                                "box": list(item.box),
                                "orange_ratio": (
                                    round(item.orange_ratio, 4)
                                    if item.orange_ratio is not None
                                    else None
                                ),
                                "orange_verified": item.orange_verified,
                                "color_check_bypassed": item.color_check_bypassed,
                                "area_ratio": round(item.area_ratio, 6),
                                "aspect_ratio": round(item.aspect_ratio, 3),
                                "contrast": round(item.contrast, 1),
                                "sharpness": round(item.sharpness, 1),
                                "quality_score": round(item.quality_score, 4),
                                "secondary_verified": item.secondary_verified,
                                "secondary_positive_similarity": (
                                    round(item.secondary_positive_similarity, 4)
                                    if item.secondary_positive_similarity is not None
                                    else None
                                ),
                                "secondary_negative_similarity": (
                                    round(item.secondary_negative_similarity, 4)
                                    if item.secondary_negative_similarity is not None
                                    else None
                                ),
                                "secondary_margin": (
                                    round(item.secondary_margin, 4)
                                    if item.secondary_margin is not None
                                    else None
                                ),
                            }
                            for item in detections
                        ],
                        filter_metrics=frame_filter_metrics,
                        filter_totals=filter_totals,
                        confirmation_metrics=None,
                    )
    except KeyboardInterrupt:
        shutdown_reason = "остановлен вручную"
        raise
    except Exception:
        shutdown_reason = "аварийная остановка"
        LOG.exception("Мониторинг завершён из-за системной ошибки")
        raise
    finally:
        if dashboard is not None:
            dashboard.close()
        if error_handler is not None:
            logging.getLogger().removeHandler(error_handler)
            error_handler.close()
        if notifier is not None:
            notify_service_shutdown(notifier, shutdown_reason)
            notifier.close()
        temperature_monitor.close()


def run_bot_only(settings: Settings) -> int:
    from tanker_watch.telegram import TelegramService

    service = TelegramService(
        settings.telegram_bot_token,
        settings.access_code_hash,
        settings.subscribers_db,
        settings.telegram_timeout_seconds,
        owner_username=settings.telegram_owner_username,
    )
    service.start()
    LOG.info("Регистрация пользователей запущена. Для остановки нажмите Ctrl+C")
    try:
        while True:
            time.sleep(1)
    finally:
        service.close()


def print_new_access_code() -> int:
    from tanker_watch.subscribers import SubscriberStore

    settings = Settings.from_env(require_camera=False, require_telegram=False)
    invitation = SubscriberStore(settings.subscribers_db).create_invitation_code("CLI")
    print(f"Одноразовый код: {invitation['code']}")
    print("Код действует 7 дней и погашается после первой успешной регистрации.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(args.verbose)
    try:
        if args.generate_access_code:
            return print_new_access_code()
        require_camera = (
            args.image is None
            and args.source is None
            and not args.test_telegram
            and not args.bot_only
        )
        settings = Settings.from_env(
            require_camera=require_camera,
            require_telegram=args.test_telegram or args.bot_only or not args.dry_run,
        )
        if args.source:
            settings = replace(settings, camera_source=parse_source(args.source))

        if args.test_telegram:
            from tanker_watch.telegram import TelegramService

            notifier = TelegramService(
                settings.telegram_bot_token,
                settings.access_code_hash,
                settings.subscribers_db,
                settings.telegram_timeout_seconds,
                owner_username=settings.telegram_owner_username,
            )
            identity = notifier.get_me()
            sent = notifier.send_message_to_all(
                f"✅ Связь работает. Камера «{settings.camera_name}» готова к настройке."
            )
            LOG.info(
                "Бот @%s доступен; тестовых сообщений отправлено: %d",
                identity.get("username", "?"),
                sent,
            )
            return 0
        if args.bot_only:
            return run_bot_only(settings)
        if args.image is not None:
            return run_single_image(settings, args.image, args.dry_run)
        return run_monitor(settings, args.dry_run)
    except KeyboardInterrupt:
        LOG.info("Мониторинг остановлен")
        return 0
    except ConfigurationError as exc:
        LOG.error("Ошибка конфигурации: %s", exc)
        return 2
    except Exception:
        LOG.exception("Аварийная остановка")
        return 1


if __name__ == "__main__":
    sys.exit(main())
