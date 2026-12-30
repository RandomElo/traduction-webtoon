"""Efface le texte d'origine."""

from __future__ import annotations

from .lazy import LazyModule
from .models import Block

cv2 = LazyModule("cv2")
np = LazyModule("numpy")


def _gradient_fill(out, gray, mask, region, bbox, kernel) -> np.ndarray | None:
    """Fond uni ou dégradé vertical (bulle sombre) : chaque rangée reprend la couleur de son fond.

    Tout ce qui s'écarte du fond dans le bloc est du texte, y compris les halos adoucis que le
    masque neuronal manque (sinon : fantômes du texte d'origine). None si le fond n'est pas
    assez régulier : le remplissage habituel s'applique."""
    h, w = gray.shape
    x0, y0, x1, y1 = bbox
    px, py = 24, max(3, kernel.shape[0])
    wl = (slice(max(0, y0 - py), min(h, y1 + py)), slice(max(0, x0 - px), min(w, x1 + px)))
    part = gray[wl].astype(np.float32)
    near = cv2.dilate(mask, kernel, iterations=2)[wl] > 0
    far = ~near
    if region is not None:
        far &= region[wl] > 0
    if far.sum() < 0.2 * far.size:
        return None
    rows = np.where(far, part, np.nan)
    with np.errstate(all="ignore"):
        background = np.nanmedian(rows, axis=1, keepdims=True)
    if np.isnan(background).mean() > 0.25:
        return None
    background = np.where(np.isnan(background), np.nanmedian(background), background)
    deviation = part - background
    if float(np.std(deviation[far])) > 8:
        return None
    # Seulement le halo autour des lettres : une icône ou un dessin voisin dans le bloc reste.
    halo = cv2.dilate(mask, kernel, iterations=3)[wl] > 0
    ghost = (np.abs(deviation) > 10) & ~far & halo
    text = (mask[wl] > 0) | ghost
    text = cv2.dilate(text.astype(np.uint8), kernel) > 0
    inside = np.zeros_like(text)
    inner = (slice(max(0, y0 - py) - wl[0].start, min(h, y1 + py) - wl[0].start),
             slice(max(0, x0 - 3 * kernel.shape[0]) - wl[1].start,
                   min(w, x1 + 3 * kernel.shape[0]) - wl[1].start))
    inside[inner] = True
    text &= inside
    if region is not None:
        text &= cv2.erode(region, np.ones((3, 3), np.uint8))[wl] > 0
    result = out.copy()
    target = result[wl]
    for c in range(3):
        channel = target[..., c].astype(np.float32)
        with np.errstate(all="ignore"):
            fill = np.nanmedian(np.where(far, channel, np.nan), axis=1, keepdims=True)
        fill = np.where(np.isnan(fill), np.nanmedian(fill), fill)
        target[..., c] = np.where(text, np.broadcast_to(fill, channel.shape), channel).astype(np.uint8)
    return result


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
        if (gradient := _gradient_fill(out, gray, mask, region, block.bbox, kernel)) is not None:
            out = gradient
        elif ring.any() and gray[ring].std() < 18:
            out[mask > 0] = np.median(out[ring], axis=0)
        else:
            out = cv2.inpaint(out, mask, 2 * grow + 2, cv2.INPAINT_TELEA)
    return out
