from __future__ import annotations

from dataclasses import dataclass


WORK_MODE = "work"
TEST_MODE = "test"


@dataclass(frozen=True)
class DetectionProfile:
    mode: str
    title: str
    detection_classes: tuple[str, ...]
    target_classes: frozenset[str]


TEST_PROFILE = DetectionProfile(
    mode=TEST_MODE,
    title="Тестовый — легковые автомобили",
    detection_classes=("car", "passenger car", "sedan", "hatchback", "SUV", "passenger vehicle", "van", "bus", "truck"),
    target_classes=frozenset({"car", "passenger car", "sedan", "hatchback", "suv", "passenger vehicle", "van"}),
)


def work_profile(detection_classes: tuple[str, ...], target_classes: frozenset[str]) -> DetectionProfile:
    return DetectionProfile(
        mode=WORK_MODE,
        title="Рабочий — бензовозы",
        detection_classes=detection_classes,
        target_classes=target_classes,
    )


def profile_for(mode: str, detection_classes: tuple[str, ...], target_classes: frozenset[str]) -> DetectionProfile:
    if mode == WORK_MODE:
        return work_profile(detection_classes, target_classes)
    if mode == TEST_MODE:
        return TEST_PROFILE
    raise ValueError("mode must be 'work' or 'test'")
