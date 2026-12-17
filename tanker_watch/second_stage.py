from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path

import cv2
import numpy as np
from PIL import Image


LOG = logging.getLogger(__name__)

# The positive names come from the Roboflow "oil tank truck-" dataset.  The
# extra surveillance-camera wording and hard negatives adapt the zero-shot
# verifier to this fixed camera without sending private frames to a cloud API.
POSITIVE_PROMPTS = (
    "a photo of an oil tank car",
    "a photo of a truck tanker",
    "a surveillance camera image of an oil tanker truck",
    "a long fuel tanker semi truck with a cylindrical tank trailer",
)
NEGATIVE_PROMPTS = (
    "a photo of a building facade",
    "a photo of a storefront or commercial building",
    "a photo of a passenger car",
    "a photo of an empty road",
    "a photo of a bus",
    "a photo of a box truck without a tank trailer",
    "a white box delivery truck without a tank",
    "a green garbage collection truck",
    "a refuse truck without a cylindrical tank trailer",
)


@dataclass(frozen=True)
class TankerVerification:
    accepted: bool
    positive_similarity: float
    negative_similarity: float
    margin: float


def _clip_device(configured: str | None, torch_module: object) -> str:
    """Translate Ultralytics' numeric GPU syntax to a PyTorch device."""
    requested = (configured or "").strip().casefold()
    cuda_available = bool(torch_module.cuda.is_available())
    if requested in {"", "auto"}:
        return "cuda:0" if cuda_available else "cpu"
    if requested.isdecimal():
        return f"cuda:{requested}" if cuda_available else "cpu"
    if requested.startswith("cuda") and not cuda_available:
        LOG.warning("CUDA недоступна для второго слоя; используется CPU")
        return "cpu"
    return requested


class ClipTankerVerifier:
    """Independent local image/text verifier for first-stage tanker boxes."""

    def __init__(
        self,
        *,
        model_name: str = "ViT-B/32",
        weights_dir: Path = Path("weights/clip"),
        weights_sha256: str = "",
        device: str | None = None,
        min_positive_similarity: float = 0.24,
        min_margin: float = 0.04,
        crop_padding: float = 0.08,
    ) -> None:
        if weights_sha256:
            from tanker_watch.security import verify_file_sha256

            weights_path = weights_dir / f"{model_name.replace('/', '-')}.pt"
            verify_file_sha256(weights_path, weights_sha256)
        import clip
        import torch

        self._clip = clip
        self._torch = torch
        self.device = _clip_device(device, torch)
        self.min_positive_similarity = min_positive_similarity
        self.min_margin = min_margin
        self.crop_padding = crop_padding
        weights_dir.mkdir(parents=True, exist_ok=True)
        LOG.info("Загрузка локального второго слоя CLIP %s на %s", model_name, self.device)
        self.model, self.preprocess = clip.load(
            model_name,
            device=self.device,
            jit=False,
            download_root=str(weights_dir),
        )
        self.model.eval()
        self._positive_prototype = self._text_prototype(POSITIVE_PROMPTS)
        self._negative_prototype = self._text_prototype(NEGATIVE_PROMPTS)
        LOG.info(
            "Второй слой готов: similarity >= %.3f, margin >= %.3f",
            self.min_positive_similarity,
            self.min_margin,
        )

    def _text_prototype(self, prompts: tuple[str, ...]):
        tokens = self._clip.tokenize(list(prompts)).to(self.device)
        with self._torch.inference_mode():
            features = self.model.encode_text(tokens)
            features = features / features.norm(dim=-1, keepdim=True)
            prototype = features.mean(dim=0, keepdim=True)
            return prototype / prototype.norm(dim=-1, keepdim=True)

    def _crop(
        self,
        frame: np.ndarray,
        box: tuple[int, int, int, int],
    ) -> np.ndarray:
        height, width = frame.shape[:2]
        x1, y1, x2, y2 = box
        pad_x = round((x2 - x1) * self.crop_padding)
        pad_y = round((y2 - y1) * self.crop_padding)
        left, right = max(0, x1 - pad_x), min(width, x2 + pad_x)
        top, bottom = max(0, y1 - pad_y), min(height, y2 + pad_y)
        if right <= left or bottom <= top:
            raise ValueError("Пустая рамка для второго классификатора")
        return frame[top:bottom, left:right]

    def verify(
        self,
        frame: np.ndarray,
        box: tuple[int, int, int, int],
    ) -> TankerVerification:
        crop = self._crop(frame, box)
        rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
        image = self.preprocess(Image.fromarray(rgb)).unsqueeze(0).to(self.device)
        with self._torch.inference_mode():
            features = self.model.encode_image(image)
            features = features / features.norm(dim=-1, keepdim=True)
            positive = float((features @ self._positive_prototype.T).item())
            negative = float((features @ self._negative_prototype.T).item())
        margin = positive - negative
        return TankerVerification(
            accepted=(
                positive >= self.min_positive_similarity
                and margin >= self.min_margin
            ),
            positive_similarity=positive,
            negative_similarity=negative,
            margin=margin,
        )
