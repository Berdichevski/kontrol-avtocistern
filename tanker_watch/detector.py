from __future__ import annotations

from dataclasses import dataclass, field
import logging
import math

import cv2
import numpy as np
from ultralytics import YOLO


LOG = logging.getLogger(__name__)
Polygon = tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class Detection:
    label: str
    confidence: float
    box: tuple[int, int, int, int]
    is_target: bool = True
    orange_ratio: float | None = None
    orange_verified: bool | None = None
    color_check_bypassed: bool = False
    area_ratio: float = 0.0
    aspect_ratio: float = 0.0
    contrast: float = 0.0
    sharpness: float = 0.0
    quality_score: float = 0.0
    secondary_verified: bool | None = None
    secondary_positive_similarity: float | None = None
    secondary_negative_similarity: float | None = None
    secondary_margin: float | None = None


@dataclass(frozen=True)
class CandidateCheck:
    label: str
    confidence: float
    box: tuple[int, int, int, int]
    decision: str
    reason: str
    area_ratio: float = 0.0
    aspect_ratio: float = 0.0
    contrast: float = 0.0
    sharpness: float = 0.0
    quality_score: float = 0.0
    is_target_candidate: bool = False
    secondary_verified: bool | None = None
    secondary_positive_similarity: float | None = None
    secondary_negative_similarity: float | None = None
    secondary_margin: float | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "confidence": round(self.confidence, 4),
            "box": list(self.box),
            "decision": self.decision,
            "reason": self.reason,
            "area_ratio": round(self.area_ratio, 6),
            "aspect_ratio": round(self.aspect_ratio, 3),
            "contrast": round(self.contrast, 1),
            "sharpness": round(self.sharpness, 1),
            "quality_score": round(self.quality_score, 4),
            "is_target_candidate": self.is_target_candidate,
            "secondary_verified": self.secondary_verified,
            "secondary_positive_similarity": (
                round(self.secondary_positive_similarity, 4)
                if self.secondary_positive_similarity is not None
                else None
            ),
            "secondary_negative_similarity": (
                round(self.secondary_negative_similarity, 4)
                if self.secondary_negative_similarity is not None
                else None
            ),
            "secondary_margin": (
                round(self.secondary_margin, 4)
                if self.secondary_margin is not None
                else None
            ),
        }


@dataclass
class FrameMetrics:
    """Bounded per-frame counters explaining what the detector rejected."""

    raw_candidates: int = 0
    accepted: int = 0
    rejected_outside_roi: int = 0
    rejected_invalid_box: int = 0
    rejected_small_area: int = 0
    rejected_target_too_small: int = 0
    rejected_small_dimensions: int = 0
    rejected_target_too_narrow: int = 0
    rejected_aspect_ratio: int = 0
    rejected_not_elongated: int = 0
    rejected_small_low_confidence: int = 0
    rejected_edge_clipped: int = 0
    rejected_low_contrast: int = 0
    rejected_blurry: int = 0
    second_stage_checked: int = 0
    rejected_second_stage: int = 0
    second_stage_errors: int = 0
    suppressed_overlaps: int = 0
    checks: list[CandidateCheck] = field(default_factory=list)

    @property
    def rejected_total(self) -> int:
        return self.raw_candidates - self.accepted

    def as_dict(self) -> dict[str, int]:
        return {
            "raw_candidates": self.raw_candidates,
            "accepted": self.accepted,
            "rejected_total": self.rejected_total,
            "rejected_outside_roi": self.rejected_outside_roi,
            "rejected_invalid_box": self.rejected_invalid_box,
            "rejected_small_area": self.rejected_small_area,
            "rejected_target_too_small": self.rejected_target_too_small,
            "rejected_small_dimensions": self.rejected_small_dimensions,
            "rejected_target_too_narrow": self.rejected_target_too_narrow,
            "rejected_aspect_ratio": self.rejected_aspect_ratio,
            "rejected_not_elongated": self.rejected_not_elongated,
            "rejected_small_low_confidence": self.rejected_small_low_confidence,
            "rejected_edge_clipped": self.rejected_edge_clipped,
            "rejected_low_contrast": self.rejected_low_contrast,
            "rejected_blurry": self.rejected_blurry,
            "second_stage_checked": self.second_stage_checked,
            "rejected_second_stage": self.rejected_second_stage,
            "second_stage_errors": self.second_stage_errors,
            "suppressed_overlaps": self.suppressed_overlaps,
        }


@dataclass(frozen=True)
class ConfirmationMetrics:
    """Quality and spatial consistency of a candidate across two frames."""

    first: Detection
    second: Detection
    mean_confidence: float
    iou: float
    center_shift_ratio: float
    area_similarity: float
    aspect_similarity: float
    quality_score: float
    accepted: bool
    reason: str


def is_monochrome_frame(frame: np.ndarray, saturation_percentile_limit: float = 18.0) -> bool:
    """Detect the near-grayscale output produced by a camera's IR night mode."""
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    saturation = hsv[:, :, 1]
    return float(np.percentile(saturation, 90)) <= saturation_percentile_limit


def orange_pixel_ratio(frame: np.ndarray, box: tuple[int, int, int, int]) -> float:
    """Return the share of orange pixels inside a clamped detection box."""
    height, width = frame.shape[:2]
    x1, y1, x2, y2 = box
    x1, x2 = max(0, min(width, x1)), max(0, min(width, x2))
    y1, y2 = max(0, min(height, y1)), max(0, min(height, y2))
    if x2 <= x1 or y2 <= y1:
        return 0.0
    crop = frame[y1:y2, x1:x2]
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    # Broad, recall-oriented range: red-orange through yellow-orange, including
    # moderately dark paint under shadows and compressed surveillance video.
    mask = cv2.inRange(hsv, (3, 60, 40), (30, 255, 255))
    return float(np.count_nonzero(mask)) / max(1, mask.size)


def box_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    intersection = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    if not intersection:
        return 0.0
    area_a = max(0, ax2 - ax1) * max(0, ay2 - ay1)
    area_b = max(0, bx2 - bx1) * max(0, by2 - by1)
    return intersection / max(1, area_a + area_b - intersection)


def _iou(a: Detection, b: Detection) -> float:
    return box_iou(a.box, b.box)


def crop_visual_quality(
    frame: np.ndarray,
    box: tuple[int, int, int, int],
) -> tuple[float, float]:
    """Return grayscale contrast and Laplacian sharpness for a clamped crop."""
    height, width = frame.shape[:2]
    x1, y1, x2, y2 = box
    x1, x2 = max(0, min(width, x1)), max(0, min(width, x2))
    y1, y2 = max(0, min(height, y1)), max(0, min(height, y2))
    if x2 <= x1 or y2 <= y1:
        return 0.0, 0.0
    gray = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    contrast = float(np.std(gray))
    sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    return contrast, sharpness


def evaluate_confirmation_pair(
    first: Detection,
    second: Detection,
    frame_shape: tuple[int, ...],
    *,
    min_mean_confidence: float,
    min_iou: float,
    max_center_shift_ratio: float,
    min_area_similarity: float,
    min_aspect_similarity: float,
) -> ConfirmationMetrics:
    height, width = frame_shape[:2]
    diagonal = max(1.0, math.hypot(width, height))
    first_center = ((first.box[0] + first.box[2]) / 2, (first.box[1] + first.box[3]) / 2)
    second_center = ((second.box[0] + second.box[2]) / 2, (second.box[1] + second.box[3]) / 2)
    center_shift = math.hypot(
        second_center[0] - first_center[0],
        second_center[1] - first_center[1],
    ) / diagonal
    overlap = box_iou(first.box, second.box)
    first_area = max(1, (first.box[2] - first.box[0]) * (first.box[3] - first.box[1]))
    second_area = max(1, (second.box[2] - second.box[0]) * (second.box[3] - second.box[1]))
    area_similarity = min(first_area, second_area) / max(first_area, second_area)
    first_aspect = max(first.aspect_ratio, 1e-6)
    second_aspect = max(second.aspect_ratio, 1e-6)
    aspect_similarity = min(first_aspect, second_aspect) / max(first_aspect, second_aspect)
    mean_confidence = (first.confidence + second.confidence) / 2
    spatially_consistent = overlap >= min_iou or center_shift <= max_center_shift_ratio

    if mean_confidence < min_mean_confidence:
        accepted, reason = False, "низкая средняя уверенность"
    elif area_similarity < min_area_similarity:
        accepted, reason = False, "слишком сильно изменился размер рамки"
    elif aspect_similarity < min_aspect_similarity:
        accepted, reason = False, "нестабильные пропорции рамки"
    elif not spatially_consistent:
        accepted, reason = False, "рамка перескочила на другой участок кадра"
    else:
        accepted, reason = True, "подтверждено по уверенности, размеру и положению"

    shift_score = max(
        0.0,
        1.0 - center_shift / max(max_center_shift_ratio, 1e-6),
    )
    spatial_score = max(overlap, shift_score)
    quality_score = (mean_confidence + area_similarity + aspect_similarity + spatial_score) / 4
    return ConfirmationMetrics(
        first=first,
        second=second,
        mean_confidence=mean_confidence,
        iou=overlap,
        center_shift_ratio=center_shift,
        area_similarity=area_similarity,
        aspect_similarity=aspect_similarity,
        quality_score=quality_score,
        accepted=accepted,
        reason=reason,
    )


def select_best_confirmation_pair(
    first_detections: list[Detection],
    second_detections: list[Detection],
    frame_shape: tuple[int, ...],
    *,
    min_mean_confidence: float,
    min_iou: float,
    max_center_shift_ratio: float,
    min_area_similarity: float,
    min_aspect_similarity: float,
) -> ConfirmationMetrics | None:
    pairs = [
        evaluate_confirmation_pair(
            first,
            second,
            frame_shape,
            min_mean_confidence=min_mean_confidence,
            min_iou=min_iou,
            max_center_shift_ratio=max_center_shift_ratio,
            min_area_similarity=min_area_similarity,
            min_aspect_similarity=min_aspect_similarity,
        )
        for first in first_detections
        for second in second_detections
    ]
    accepted_pairs = [item for item in pairs if item.accepted]
    return max(accepted_pairs or pairs, key=lambda item: item.quality_score, default=None)


def suppress_overlaps(detections: list[Detection], threshold: float = 0.65) -> list[Detection]:
    """Class-agnostic NMS for synonym prompts that hit the same vehicle."""
    kept: list[Detection] = []
    for candidate in sorted(detections, key=lambda item: item.confidence, reverse=True):
        if all(_iou(candidate, other) < threshold for other in kept):
            kept.append(candidate)
    return kept


class TankerDetector:
    def __init__(
        self,
        *,
        model_name: str,
        model_sha256: str = "",
        detection_classes: tuple[str, ...],
        target_classes: frozenset[str],
        min_confidence: float,
        image_size: int,
        device: str | None,
        min_box_area_ratio: float,
        roi: tuple[float, float, float, float] | None,
        require_orange_tank: bool = False,
        min_orange_ratio: float = 0.02,
        min_box_width_ratio: float = 0.0,
        min_box_height_ratio: float = 0.0,
        min_box_aspect_ratio: float = 0.0,
        max_box_aspect_ratio: float = float("inf"),
        min_target_aspect_ratio: float = 0.0,
        min_target_area_ratio: float = 0.0,
        min_target_width_ratio: float = 0.0,
        small_target_area_ratio: float = 0.0,
        small_target_min_confidence: float = 0.0,
        reject_edge_clipped: bool = False,
        min_edge_clipped_area_ratio: float = 1.0,
        min_crop_contrast: float = 0.0,
        min_crop_sharpness: float = 0.0,
        min_roi_box_coverage: float = 0.0,
        secondary_verifier: object | None = None,
    ) -> None:
        if model_sha256:
            from pathlib import Path

            from tanker_watch.security import verify_file_sha256

            verify_file_sha256(Path(model_name), model_sha256)
        LOG.info("Загрузка модели %s", model_name)
        self.model = YOLO(model_name)
        self.min_confidence = min_confidence
        self.image_size = image_size
        self.device = device
        self.min_box_area_ratio = min_box_area_ratio
        self.min_box_width_ratio = min_box_width_ratio
        self.min_box_height_ratio = min_box_height_ratio
        self.min_box_aspect_ratio = min_box_aspect_ratio
        self.max_box_aspect_ratio = max_box_aspect_ratio
        self.min_target_aspect_ratio = min_target_aspect_ratio
        self.min_target_area_ratio = min_target_area_ratio
        self.min_target_width_ratio = min_target_width_ratio
        self.small_target_area_ratio = small_target_area_ratio
        self.small_target_min_confidence = small_target_min_confidence
        self.reject_edge_clipped = reject_edge_clipped
        self.min_edge_clipped_area_ratio = min_edge_clipped_area_ratio
        self.min_crop_contrast = min_crop_contrast
        self.min_crop_sharpness = min_crop_sharpness
        self.min_roi_box_coverage = min_roi_box_coverage
        self.secondary_verifier = secondary_verifier
        self.roi = roi
        self.require_orange_tank = require_orange_tank
        self.min_orange_ratio = min_orange_ratio
        self.orange_target_classes = frozenset(item.casefold() for item in target_classes)
        self.elongated_target_classes = self.orange_target_classes
        self.secondary_target_classes = self.orange_target_classes
        self._roi_polygon: Polygon | None = None
        self.last_metrics = FrameMetrics()
        self.set_profile(detection_classes, target_classes)

    def set_profile(self, detection_classes: tuple[str, ...], target_classes: frozenset[str]) -> None:
        """Switch the open-vocabulary prompts without reloading the model."""
        self.detection_classes = tuple(detection_classes)
        self.target_classes = frozenset(item.casefold() for item in target_classes)
        self.model.set_classes(list(self.detection_classes))

    @property
    def roi_polygon(self) -> Polygon | None:
        return self._roi_polygon

    def set_roi_polygon(self, polygon: Polygon | None) -> None:
        """Set a normalized polygon; detections outside it are ignored."""
        if polygon is not None:
            if len(polygon) < 3:
                raise ValueError("ROI polygon must contain at least three points")
            if any(
                len(point) != 2
                or not all(math.isfinite(float(value)) for value in point)
                or not all(0 <= float(value) <= 1 for value in point)
                for point in polygon
            ):
                raise ValueError("ROI polygon points must be finite normalized coordinates")
        self._roi_polygon = polygon

    def _crop(self, frame: np.ndarray) -> tuple[np.ndarray, int, int]:
        if self.roi is None:
            return frame, 0, 0
        height, width = frame.shape[:2]
        x1, y1, x2, y2 = self.roi
        left, top = int(x1 * width), int(y1 * height)
        right, bottom = int(x2 * width), int(y2 * height)
        return frame[top:bottom, left:right], left, top

    def analyze(self, frame: np.ndarray) -> list[Detection]:
        metrics = FrameMetrics()
        self.last_metrics = metrics
        # Keep the complete camera image for inference. Masking a complex ROI before
        # prediction can cut an edge-entering tanker into several short fragments and
        # make the model classify the static building next to it instead. The polygon
        # is still enforced below against every detected box, so objects outside the
        # selected zone are neither accepted nor drawn.
        source = frame
        polygon_points: np.ndarray | None = None
        polygon_mask: np.ndarray | None = None
        if self._roi_polygon is not None:
            height, width = frame.shape[:2]
            polygon_points = np.array(
                [(round(x * width), round(y * height)) for x, y in self._roi_polygon],
                dtype=np.int32,
            )
            polygon_mask = np.zeros((height, width), dtype=np.uint8)
            cv2.fillPoly(polygon_mask, [polygon_points], 255)
        crop, offset_x, offset_y = self._crop(source)
        predict_options: dict[str, object] = {
            "source": crop,
            "conf": self.min_confidence,
            "imgsz": self.image_size,
            "verbose": False,
        }
        if self.device:
            predict_options["device"] = self.device
        result = self.model.predict(**predict_options)[0]
        height, width = frame.shape[:2]
        frame_area = height * width
        monochrome_night_mode = self.require_orange_tank and is_monochrome_frame(frame)
        detections: list[Detection] = []

        if result.boxes is None:
            return detections
        for box in result.boxes:
            metrics.raw_candidates += 1
            class_id = int(box.cls[0].item())
            label = str(result.names[class_id])
            normalized_label = label.casefold()
            is_profile_target = normalized_label in self.target_classes
            confidence = float(box.conf[0].item())
            raw_x1, raw_y1, raw_x2, raw_y2 = (
                int(round(value)) for value in box.xyxy[0].tolist()
            )
            raw_x1, raw_x2 = raw_x1 + offset_x, raw_x2 + offset_x
            raw_y1, raw_y2 = raw_y1 + offset_y, raw_y2 + offset_y
            edge_clipped = (
                raw_x1 <= 0
                or raw_y1 <= 0
                or raw_x2 >= width - 1
                or raw_y2 >= height - 1
            )
            x1, x2 = max(0, min(width, raw_x1)), max(0, min(width, raw_x2))
            y1, y2 = max(0, min(height, raw_y1)), max(0, min(height, raw_y2))
            box_width, box_height = x2 - x1, y2 - y1
            if box_width <= 0 or box_height <= 0:
                metrics.rejected_invalid_box += 1
                metrics.checks.append(
                    CandidateCheck(
                        label,
                        confidence,
                        (x1, y1, x2, y2),
                        "rejected",
                        "некорректная рамка",
                        is_target_candidate=is_profile_target,
                    )
                )
                continue
            area_ratio = box_width * box_height / max(1, frame_area)
            aspect_ratio = box_width / box_height
            contrast = 0.0
            sharpness = 0.0
            secondary_verified: bool | None = None
            secondary_positive_similarity: float | None = None
            secondary_negative_similarity: float | None = None
            secondary_margin: float | None = None

            def reject_check(reason: str) -> None:
                metrics.checks.append(
                    CandidateCheck(
                        label,
                        confidence,
                        (x1, y1, x2, y2),
                        "rejected",
                        reason,
                        area_ratio=area_ratio,
                        aspect_ratio=aspect_ratio,
                        contrast=contrast,
                        sharpness=sharpness,
                        is_target_candidate=is_profile_target,
                        secondary_verified=secondary_verified,
                        secondary_positive_similarity=secondary_positive_similarity,
                        secondary_negative_similarity=secondary_negative_similarity,
                        secondary_margin=secondary_margin,
                    )
                )

            if polygon_points is not None:
                center = ((x1 + x2) / 2, (y1 + y2) / 2)
                if cv2.pointPolygonTest(polygon_points, center, False) < 0:
                    metrics.rejected_outside_roi += 1
                    reject_check("вне зоны определения")
                    continue
                roi_coverage = (
                    float(np.count_nonzero(polygon_mask[y1:y2, x1:x2])) / (box_width * box_height)
                    if polygon_mask is not None
                    else 1.0
                )
                if roi_coverage < self.min_roi_box_coverage:
                    metrics.rejected_outside_roi += 1
                    reject_check("недостаточно рамки внутри зоны")
                    continue
            if area_ratio < self.min_box_area_ratio:
                metrics.rejected_small_area += 1
                reject_check("слишком малая площадь")
                continue
            is_scene_target = is_profile_target and normalized_label in self.elongated_target_classes
            if is_scene_target and area_ratio < self.min_target_area_ratio:
                metrics.rejected_target_too_small += 1
                reject_check("целевая машина слишком мала для этой камеры")
                continue
            width_ratio, height_ratio = box_width / width, box_height / height
            if width_ratio < self.min_box_width_ratio or height_ratio < self.min_box_height_ratio:
                metrics.rejected_small_dimensions += 1
                reject_check("слишком малая ширина или высота")
                continue
            if is_scene_target and width_ratio < self.min_target_width_ratio:
                metrics.rejected_target_too_narrow += 1
                reject_check("целевая машина занимает слишком малую ширину кадра")
                continue
            if not self.min_box_aspect_ratio <= aspect_ratio <= self.max_box_aspect_ratio:
                metrics.rejected_aspect_ratio += 1
                reject_check("аномальные пропорции рамки")
                continue
            if (
                is_scene_target
                and aspect_ratio < self.min_target_aspect_ratio
            ):
                metrics.rejected_not_elongated += 1
                reject_check("цель недостаточно вытянута по горизонтали")
                continue
            if (
                is_profile_target
                and area_ratio < self.small_target_area_ratio
                and confidence < self.small_target_min_confidence
            ):
                metrics.rejected_small_low_confidence += 1
                reject_check("для маленькой цели недостаточно уверенности")
                continue
            if (
                self.reject_edge_clipped
                and edge_clipped
                and area_ratio < self.min_edge_clipped_area_ratio
            ):
                metrics.rejected_edge_clipped += 1
                reject_check("рамка обрезана краем кадра")
                continue
            contrast, sharpness = crop_visual_quality(frame, (x1, y1, x2, y2))
            if contrast < self.min_crop_contrast:
                metrics.rejected_low_contrast += 1
                reject_check("низкий контраст объекта")
                continue
            if sharpness < self.min_crop_sharpness:
                metrics.rejected_blurry += 1
                reject_check("объект слишком размыт")
                continue
            if (
                self.secondary_verifier is not None
                and is_profile_target
                and normalized_label in self.secondary_target_classes
            ):
                metrics.second_stage_checked += 1
                try:
                    verification = self.secondary_verifier.verify(
                        frame,
                        (x1, y1, x2, y2),
                    )
                except Exception:
                    # Preserve recall and service availability if the optional
                    # verifier fails after startup. The first YOLO result remains.
                    metrics.second_stage_errors += 1
                    LOG.exception("Ошибка второго классификатора; кандидат оставлен")
                else:
                    secondary_verified = bool(verification.accepted)
                    secondary_positive_similarity = float(verification.positive_similarity)
                    secondary_negative_similarity = float(verification.negative_similarity)
                    secondary_margin = float(verification.margin)
                    if not secondary_verified:
                        metrics.rejected_second_stage += 1
                        reject_check("второй классификатор не подтвердил бензовоз")
                        continue
            requires_orange = self.require_orange_tank and normalized_label in self.orange_target_classes
            color_check_bypassed = requires_orange and monochrome_night_mode
            orange_ratio = (
                orange_pixel_ratio(frame, (x1, y1, x2, y2))
                if requires_orange and not color_check_bypassed
                else None
            )
            orange_verified = (
                orange_ratio >= self.min_orange_ratio
                if orange_ratio is not None
                else (True if color_check_bypassed else None)
            )
            area_score = min(1.0, area_ratio / max(self.min_box_area_ratio * 4, 0.01))
            contrast_score = min(1.0, contrast / max(self.min_crop_contrast * 4, 32.0))
            sharpness_score = min(1.0, sharpness / max(self.min_crop_sharpness * 5, 50.0))
            quality_score = (
                confidence * 0.55
                + area_score * 0.2
                + contrast_score * 0.1
                + sharpness_score * 0.15
            )
            detections.append(
                Detection(
                    label,
                    confidence,
                    (x1, y1, x2, y2),
                    is_target=is_profile_target and orange_verified is not False,
                    orange_ratio=orange_ratio,
                    orange_verified=orange_verified,
                    color_check_bypassed=color_check_bypassed,
                    area_ratio=area_ratio,
                    aspect_ratio=aspect_ratio,
                    contrast=contrast,
                    sharpness=sharpness,
                    quality_score=quality_score,
                    secondary_verified=secondary_verified,
                    secondary_positive_similarity=secondary_positive_similarity,
                    secondary_negative_similarity=secondary_negative_similarity,
                    secondary_margin=secondary_margin,
                )
            )
        targets = suppress_overlaps([item for item in detections if item.is_target])
        context = suppress_overlaps([item for item in detections if not item.is_target])
        kept = sorted(targets + context, key=lambda item: item.confidence, reverse=True)
        metrics.suppressed_overlaps = len(detections) - len(kept)
        metrics.accepted = len(kept)
        kept_ids = {id(item) for item in kept}
        for detection in detections:
            retained = id(detection) in kept_ids
            is_detection_profile_target = detection.label.casefold() in self.target_classes
            metrics.checks.append(
                CandidateCheck(
                    detection.label,
                    detection.confidence,
                    detection.box,
                    (
                        "target"
                        if retained and detection.is_target
                        else (
                            "rejected"
                            if is_detection_profile_target
                            else ("context" if retained else "rejected")
                        )
                    ),
                    (
                        "цель принята"
                        if retained and detection.is_target
                        else (
                            "цель не прошла дополнительную проверку"
                            if is_detection_profile_target
                            else ("контрольный класс" if retained else "дубликат рамки")
                        )
                    ),
                    area_ratio=detection.area_ratio,
                    aspect_ratio=detection.aspect_ratio,
                    contrast=detection.contrast,
                    sharpness=detection.sharpness,
                    quality_score=detection.quality_score,
                    is_target_candidate=is_detection_profile_target,
                    secondary_verified=detection.secondary_verified,
                    secondary_positive_similarity=detection.secondary_positive_similarity,
                    secondary_negative_similarity=detection.secondary_negative_similarity,
                    secondary_margin=detection.secondary_margin,
                )
            )
        return kept

    def detect(self, frame: np.ndarray) -> list[Detection]:
        return [item for item in self.analyze(frame) if item.is_target]

    def annotate(self, frame: np.ndarray, detections: list[Detection]) -> np.ndarray:
        annotated = frame.copy()
        if self._roi_polygon is not None:
            height, width = frame.shape[:2]
            polygon_points = np.array(
                [(round(x * width), round(y * height)) for x, y in self._roi_polygon],
                dtype=np.int32,
            )
            overlay = annotated.copy()
            cv2.fillPoly(overlay, [polygon_points], (34, 100, 130))
            annotated = cv2.addWeighted(overlay, 0.16, annotated, 0.84, 0)
            cv2.polylines(annotated, [polygon_points], True, (34, 213, 231), 3, cv2.LINE_AA)
        for detection in detections:
            x1, y1, x2, y2 = detection.box
            color = (0, 194, 255) if detection.is_target else (231, 213, 52)
            cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 3)
            label = f"{detection.label} {detection.confidence:.0%}"
            if detection.color_check_bypassed:
                label += " night B/W"
            elif detection.orange_ratio is not None:
                label += f" orange {detection.orange_ratio:.0%}"
            if detection.secondary_margin is not None:
                label += f" CLIP {detection.secondary_margin:+.0%}"
            (text_width, text_height), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.65, 2)
            label_top = max(0, y1 - text_height - 12)
            cv2.rectangle(annotated, (x1, label_top), (x1 + text_width + 10, y1), color, -1)
            cv2.putText(
                annotated,
                label,
                (x1 + 5, max(text_height + 2, y1 - 7)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.65,
                (20, 20, 20),
                2,
                cv2.LINE_AA,
            )
        return annotated
