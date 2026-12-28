"""Efface le texte d'origine."""

from __future__ import annotations

import cv2
import numpy as np

from .models import Block


def erase(
    rgb: np.ndarray,
    text_mask: np.ndarray,
    blocks: list[Block],
    regions: dict[int, np.ndarray | None],
) -> np.ndarray:
    out = rgb.copy()
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    h, w = gray.shape
    grow = max(1, round(min(max(h, w), 1.5 * w) / 700))
    kernel = np.ones((2 * grow + 1, 2 * grow + 1), np.uint8)
    for block in blocks:
        if block.skip or not block.translation.strip():
            continue
        x0, y0, x1, y1 = block.bbox
        pad = 3 * grow
        sl = (slice(max(0, y0 - pad), min(h, y1 + pad)), slice(max(0, x0 - pad), min(w, x1 + pad)))
        mask = np.zeros((h, w), np.uint8)
        mask[sl] = text_mask[sl]
        region = regions.get(block.id)
        if region is not None:
            # Dans une bulle, tout ce qui est sombre dans le bloc est du texte.
            inner = cv2.erode(region, kernel, iterations=2)
            mask[sl] |= ((gray[sl] < 170) & (inner[sl] > 0)).astype(np.uint8) * 255
        if not mask.any():
            continue
        mask = cv2.dilate(mask, kernel)
        if region is not None:
            mask &= cv2.erode(region, np.ones((3, 3), np.uint8))
        ring = (cv2.dilate(mask, kernel, iterations=2) > 0) & (mask == 0)
        if region is not None:
            ring &= region > 0
        if ring.any() and gray[ring].std() < 18:
            out[mask > 0] = np.median(out[ring], axis=0)
        else:
            out = cv2.inpaint(out, mask, 2 * grow + 2, cv2.INPAINT_TELEA)
    return out
