"""Mise en page du texte français dans les bulles."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import pyphen
from PIL import Image, ImageDraw, ImageFont

from .lazy import LazyModule
from .models import Block

np = LazyModule("numpy")

FONT = Path(__file__).parent / "fonts" / "ComicNeue-Bold.ttf"
NBSP = "\u00a0"
_dico = pyphen.Pyphen(lang="fr_FR")


def french_typography(text: str) -> str:
    text = " ".join(text.replace("...", "…").split())
    # Espace insécable avant la ponctuation double, sans couper les « ?! ».
    text = re.sub(r"(?<=[^\s?!;:])\s*([?!;:]+)", NBSP + r"\1", text)
    text = re.sub(r"\s+([?!;:])", NBSP + r"\1", text)
    text = re.sub(r"«\s*", "«" + NBSP, text)
    return re.sub(r"\s*»", NBSP + "»", text)


@lru_cache(maxsize=256)
def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def _split_word(word: str, font, width: float) -> tuple[str, str] | None:
    """Coupe un mot à la syllabe pour que le début tienne dans `width`."""
    for head, tail in _dico.iterate(word):
        head = head if head.endswith("-") else head + "-"
        if font.getlength(head) <= width:
            return head, tail
    return None


def _wrap(words: list[str], font, widths: list[float], hyphenate: bool) -> list[str] | None:
    words = list(words)
    lines = []
    for width in widths:
        line = ""
        while words:
            candidate = f"{line} {words[0]}" if line else words[0]
            if font.getlength(candidate) <= width:
                line = candidate
                words.pop(0)
                continue
            if hyphenate:
                room = width - (font.getlength(line + " ") if line else 0)
                parts = _split_word(words[0], font, room)
                if parts:
                    line = f"{line} {parts[0]}" if line else parts[0]
                    words[0] = parts[1]
            break
        lines.append(line)
        if not words:
            return lines
    return None


def _span(area: np.ndarray, top: int, bottom: int, cx: int) -> tuple[int, int]:
    """Largeur libre autour de cx, commune à toutes les rangées [top, bottom[."""
    if top < 0 or bottom > area.shape[0]:
        return cx, cx
    free = area[top:bottom].all(axis=0)
    if not free[cx]:
        return cx, cx
    left = np.flatnonzero(~free[:cx])
    right = np.flatnonzero(~free[cx:])
    return (
        int(left[-1]) + 1 if left.size else 0,
        cx + int(right[0]) if right.size else area.shape[1],
    )


def _layout(words, size, font_path, area, cx, cy, hyphenate):
    font = _font(font_path, size)
    line_h = round(size * 1.1)
    for n in range(1, int(area.any(axis=1).sum()) // line_h + 1):
        top = round(cy - n * line_h / 2)
        spans = [_span(area, top + i * line_h, top + (i + 1) * line_h, cx) for i in range(n)]
        # Texte centré sur cx : la largeur utile est le double du côté le plus court.
        widths = [2 * min(cx - a, b - cx) for a, b in spans]
        lines = _wrap(words, font, widths, hyphenate)
        if lines is not None:
            return font, [
                (line, cx - font.getlength(line) / 2, top + i * line_h)
                for i, line in enumerate(lines)
            ]
    return None


def _best(words, font_path, area, cx, cy, low, high, hyphenate):
    for size in range(high, low - 1, -1):
        result = _layout(words, size, font_path, area, cx, cy, hyphenate)
        if result:
            return size, result
    return 0, None


def _area(
    block: Block, region: np.ndarray | None, shape, shared: bool = False
) -> tuple[np.ndarray, int, int]:
    h, w = shape
    if region is not None:
        import cv2

        margin = max(2, round(min(max(h, w), 1.5 * w) / 250))
        area = cv2.erode(region, np.ones((2 * margin + 1,) * 2, np.uint8)) > 0
        if area.any():
            ys, xs = np.nonzero(area)
            cx, cy = (int(xs.min()) + int(xs.max())) // 2, (int(ys.min()) + int(ys.max())) // 2
            if shared:  # part d'un ballon à plusieurs textes : on garde la place du texte d'origine
                bx, by = (block.bbox[0] + block.bbox[2]) // 2, (block.bbox[1] + block.bbox[3]) // 2
                if area[by, bx]:
                    return area, bx, by
            if area[cy, cx]:
                return area, cx, cy
    x0, y0, x1, y1 = block.bbox
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    # Le japonais vertical est étroit : le français a besoin de largeur.
    half_w = int(max(x1 - x0, 0.8 * (y1 - y0), 0.12 * w) / 2)
    half_h = int(max(y1 - y0, 0.04 * min(h, 1.5 * w)) * 0.6)
    area = np.zeros((h, w), bool)
    area[max(0, cy - half_h) : min(h, cy + half_h), max(0, cx - half_w) : min(w, cx + half_w)] = True
    return area, cx, cy


def typeset(
    image: Image.Image,
    blocks: list[Block],
    regions: dict[int, np.ndarray | None],
    font_path: str | None = None,
    uppercase: bool = True,
    shared: set[int] | None = None,
    light_ink: set[int] | None = None,
) -> Image.Image:
    out = image.copy()
    draw = ImageDraw.Draw(out)
    path = str(font_path or FONT)
    w, h = out.size
    # Ni minuscule sur une bande dessinée large, ni énorme sur une longue bande de webtoon.
    ref = min(max(h, w), round(w * 1.5))
    low = max(9, round(ref * 0.010))
    high = max(low, round(ref * 0.028))
    gray = np.array(out.convert("L"))
    for block in blocks:
        block.overflow = False
        if block.skip or not block.translation.strip():
            continue
        x0, y0, x1, y1 = block.bbox
        patch = gray[max(0, y0) : max(0, y1), max(0, x0) : max(0, x1)]
        # Texte d'origine clair (fenêtre de système, bulle sombre) : texte blanc cerné de noir.
        # Sans information sur l'original : d'après la luminosité du fond.
        dark = block.id in light_ink if light_ink is not None else (
            patch.size > 0 and float(np.median(patch)) < 110)
        fill, outline = ("white", "black") if dark else ("black", "white")
        text = french_typography(block.translation)
        words = (text.upper() if uppercase else text).split(" ")
        region = regions.get(block.id)
        area, cx, cy = _area(block, region, (h, w), block.id in (shared or ()))
        if block.font_size:
            size, result = _best(words, path, area, cx, cy, block.font_size, block.font_size, True)
        else:
            size, result = _best(words, path, area, cx, cy, low, high, False)
            if size < low * 1.5:  # trop petit : on accepte les césures
                h_size, h_result = _best(words, path, area, cx, cy, low, high, True)
                if h_size > size:
                    size, result = h_size, h_result
        if result is None:
            block.overflow = True
            size = block.font_size or low
            font = _font(path, size)
            width = max(block.bbox[2] - block.bbox[0], w * 0.2)
            lines = _wrap(words, font, [width] * len(words), True) or words
            top = cy - len(lines) * size * 0.55
            result = font, [
                (line, cx - font.getlength(line) / 2, top + i * size * 1.1)
                for i, line in enumerate(lines)
            ]
        font, lines = result
        stroke = 0 if region is not None and not dark else max(2, size // 8)
        for line, x, y in lines:
            draw.text((x, y), line, font=font, fill=fill,
                      stroke_width=stroke, stroke_fill=outline)
    return out
