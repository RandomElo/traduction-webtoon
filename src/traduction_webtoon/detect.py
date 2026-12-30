"""Détection des blocs de texte et des bulles."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from functools import lru_cache
from pathlib import Path

import httpx

from . import config
from .config import cache_dir
from .lazy import LazyModule

cv2 = LazyModule("cv2")
np = LazyModule("numpy")

CTD_URL = (
    "https://github.com/zyddnys/manga-image-translator/releases/download/"
    "beta-0.3/comictextdetector.pt.onnx"
)
CTD_SHA256 = "1a86ace74961413cbd650002e7bb4dcec4980ffa21b2f19b86933372071d718f"
CTD_SIZE = 1024

Box = list[int]

log = logging.getLogger(__name__)


def model_path() -> Path:
    return cache_dir() / "comictextdetector.pt.onnx"


def fetch_model() -> Path:
    path = model_path()
    if path.is_file():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    digest = hashlib.sha256()
    log.info("Téléchargement du modèle de détection (95 Mo, une seule fois)...")
    with httpx.stream("GET", CTD_URL, follow_redirects=True, timeout=60) as resp:
        resp.raise_for_status()
        with tmp.open("wb") as fh:
            for chunk in resp.iter_bytes():
                digest.update(chunk)
                fh.write(chunk)
    if digest.hexdigest() != CTD_SHA256:
        tmp.unlink()
        raise RuntimeError("Le modèle téléchargé n'a pas l'empreinte attendue")
    tmp.replace(path)
    return path


_session_lock = threading.Lock()


@lru_cache(maxsize=1)
def _cached_session(path: str):
    import onnxruntime as ort

    options = ort.SessionOptions()
    # Plusieurs pages en parallèle partagent le processeur : chaque session n'en prend qu'une part.
    options.intra_op_num_threads = max(1, min(config.cpu_budget(), (os.cpu_count() or 4) // max(1, config.parallel())))
    return ort.InferenceSession(path, sess_options=options, providers=["CPUExecutionProvider"])


def _session():
    # Un seul téléchargement et une seule création même si plusieurs pages démarrent ensemble ;
    # `run` est ensuite réentrant.
    with _session_lock:
        return _cached_session(str(fetch_model()))


def detect_ctd(rgb: np.ndarray) -> tuple[list[Box], np.ndarray]:
    """comic-text-detector : retourne (blocs, masque des pixels de texte)."""
    session = _session()
    h, w = rgb.shape[:2]
    ratio = CTD_SIZE / max(h, w)
    nw, nh = round(w * ratio), round(h * ratio)
    canvas = np.zeros((CTD_SIZE, CTD_SIZE, 3), np.uint8)
    canvas[:nh, :nw] = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_LINEAR)
    tensor = canvas.transpose(2, 0, 1)[None].astype(np.float32) / 255.0
    blk, seg = session.run(["blk", "seg"], {"images": tensor})

    pred = blk[0]
    conf = pred[:, 4] * pred[:, 5:].max(axis=1)
    pred, conf = pred[conf > 0.4], conf[conf > 0.4]
    rects = [[float(cx - bw / 2), float(cy - bh / 2), float(bw), float(bh)]
             for cx, cy, bw, bh in pred[:, :4]]
    keep = cv2.dnn.NMSBoxes(rects, conf.tolist(), 0.4, 0.35) if rects else []
    boxes = []
    for i in np.array(keep).reshape(-1):
        x, y, bw, bh = rects[i]
        box = [
            max(0, int(x / ratio)), max(0, int(y / ratio)),
            min(w, int((x + bw) / ratio)), min(h, int((y + bh) / ratio)),
        ]
        if box[2] - box[0] > 4 and box[3] - box[1] > 4:
            boxes.append(box)
    mask = (seg[0, 0][:nh, :nw] > 0.3).astype(np.uint8) * 255
    return boxes, cv2.resize(mask, (w, h), interpolation=cv2.INTER_NEAREST)


def detect_classical(rgb: np.ndarray) -> tuple[list[Box], np.ndarray]:
    """Sans modèle : cherche des zones blanches fermées contenant de l'encre."""
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    h, w = gray.shape
    white = (gray > 220).astype(np.uint8)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(white, connectivity=4)
    mask = np.zeros((h, w), np.uint8)
    boxes = []
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if not 0.003 * h * w <= area <= 0.2 * h * w or x == 0 or y == 0:
            continue
        if x + bw >= w or y + bh >= h:
            continue
        comp = (labels[y : y + bh, x : x + bw] == i).astype(np.uint8)
        contours, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        outer = max(contours, key=cv2.contourArea)
        filled = cv2.drawContours(np.zeros_like(comp), [outer], -1, 1, cv2.FILLED)
        if area / max(cv2.contourArea(cv2.convexHull(outer)), 1) < 0.6:
            continue
        ink = (filled > 0) & (gray[y : y + bh, x : x + bw] < 140)
        if not 0.01 <= ink.sum() / max(filled.sum(), 1) <= 0.45:
            continue
        ys, xs = np.nonzero(ink)
        boxes.append(
            [int(x + xs.min()), int(y + ys.min()), int(x + xs.max() + 1), int(y + ys.max() + 1)]
        )
        mask[y : y + bh, x : x + bw][ink] = 255
    return boxes, mask


def merge_boxes(boxes: list[Box]) -> list[Box]:
    """Réunit les blocs qui se recouvrent (imbriqués, ou vus par deux tranches)."""
    merged: list[Box] = []
    for box in boxes:
        box = list(box)
        while True:
            for other in merged:
                iw = min(box[2], other[2]) - max(box[0], other[0])
                ih = min(box[3], other[3]) - max(box[1], other[1])
                smallest = min((b[2] - b[0]) * (b[3] - b[1]) for b in (box, other))
                if iw > 0 and ih > 0 and iw * ih > 0.3 * smallest:
                    merged.remove(other)
                    box = [min(box[0], other[0]), min(box[1], other[1]),
                           max(box[2], other[2]), max(box[3], other[3])]
                    break
            else:
                break
        merged.append(box)
    return merged


def complete_boxes(boxes: list[Box], mask: np.ndarray) -> list[Box]:
    """Étend chaque bloc aux lettres détectées qui en dépassent."""
    if not boxes:
        return boxes
    h, w = mask.shape
    reach = max(3, round(min(w, 1.5 * h) / 150))  # relie les lettres d'une même ligne
    joined = cv2.dilate(mask, np.ones((reach // 2 * 2 + 1, reach * 2 + 1), np.uint8))
    _, labels, stats, _ = cv2.connectedComponentsWithStats(joined)
    completed = []
    for x0, y0, x1, y1 in boxes:
        limit = 3 * (x1 - x0) * (y1 - y0)
        out = [x0, y0, x1, y1]
        for label in np.unique(labels[y0:y1, x0:x1]):
            if label == 0:
                continue
            x, y, cw, ch, _ = stats[label]
            if cw * ch <= limit:  # au-delà, c'est du dessin ou plusieurs bulles
                out = [min(out[0], int(x) + reach), min(out[1], int(y) + reach // 2),
                       max(out[2], int(x + cw) - reach), max(out[3], int(y + ch) - reach // 2)]
        completed.append(out)
    return completed


def tiled(rgb: np.ndarray, detector) -> tuple[list[Box], np.ndarray]:
    """Découpe les longues bandes (webtoons) en tranches qui se chevauchent."""
    h, w = rgb.shape[:2]
    if h <= 2 * w:
        return detector(rgb)
    height, step = round(1.5 * w), w
    boxes: list[Box] = []
    mask = np.zeros((h, w), np.uint8)
    for top in range(0, h, step):
        top = min(top, h - height)
        found, part = detector(rgb[top : top + height])
        boxes += [[x0, y0 + top, x1, y1 + top] for x0, y0, x1, y1 in found]
        mask[top : top + height] |= part
        if top == h - height:
            break
    return merge_boxes(boxes), mask


def _finish(found: tuple[list[Box], np.ndarray]) -> tuple[list[Box], np.ndarray]:
    boxes, mask = found
    return merge_boxes(complete_boxes(boxes, mask)), mask


def detect(rgb: np.ndarray, name: str = "auto") -> tuple[list[Box], np.ndarray, str]:
    if name in ("auto", "ctd"):
        try:
            return (*_finish(tiled(rgb, detect_ctd)), "ctd")
        except Exception as exc:
            if name == "ctd":
                raise
            log.warning("Détecteur neuronal indisponible, détection simplifiée utilisée",
                        exc_info=exc)
    return (*_finish(tiled(rgb, detect_classical)), "classical")


def reading_order(boxes: list[Box], rtl: bool) -> list[Box]:
    """De haut en bas par bandes, puis de droite à gauche (manga) ou l'inverse."""
    rows: list[list[Box]] = []
    for box in sorted(boxes, key=lambda b: b[1]):
        if rows and box[1] < rows[-1][0][1] + 0.5 * (rows[-1][0][3] - rows[-1][0][1]):
            rows[-1].append(box)
        else:
            rows.append([box])
    return [b for row in rows for b in sorted(row, key=lambda b: b[0], reverse=rtl)]


def bubble_region(gray: np.ndarray, box: Box) -> np.ndarray | None:
    """Masque de la bulle entourant un bloc de texte, ou None (texte sur le dessin)."""
    size = max(box[2] - box[0], box[3] - box[1])
    # La bulle peut être bien plus grande que le texte : on élargit la recherche.
    for pad in (size, 2 * size, 4 * size):
        region, leaks = _region_in_window(gray, box, pad)
        if not leaks:
            return region
    return None


def _region_in_window(gray: np.ndarray, box: Box, pad: int) -> tuple[np.ndarray | None, bool]:
    h, w = gray.shape
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    wx0, wy0 = max(0, x0 - pad), max(0, y0 - pad)
    wx1, wy1 = min(w, x1 + pad), min(h, y1 + pad)
    light = (gray[wy0:wy1, wx0:wx1] > 200).astype(np.uint8)
    # Les lettres forment des trous dans la bulle : remplir le contour extérieur les couvre.
    light = cv2.morphologyEx(light, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(light, connectivity=4)
    if n <= 1:
        return None, False
    inside = labels[y0 - wy0 : y1 - wy0, x0 - wx0 : x1 - wx0]
    label = int(np.bincount(inside[inside > 0], minlength=2).argmax())
    if label == 0:
        return None, False
    x, y, cw, ch, area = stats[label]
    # Une zone qui touche le bord de la fenêtre n'est pas une bulle fermée.
    leaks = (
        (x == 0 and wx0 > 0) or (y == 0 and wy0 > 0)
        or (x + cw == wx1 - wx0 and wx1 < w) or (y + ch == wy1 - wy0 and wy1 < h)
    )
    if leaks:
        return None, True
    if area > 0.25 * h * w or area < 1.1 * bw * bh:
        return None, False
    comp = (labels == label).astype(np.uint8)
    contours, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    region = np.zeros((h, w), np.uint8)
    # Une lettre collée au contour entaille la bulle : une bulle presque convexe est complétée.
    hull = cv2.convexHull(np.vstack(contours))
    if cv2.contourArea(max(contours, key=cv2.contourArea)) > 0.92 * cv2.contourArea(hull):
        contours = [hull]
    cv2.drawContours(region, contours, -1, 255, cv2.FILLED, offset=(wx0, wy0))
    return region, False


def split_shared_regions(
    regions: dict[int, np.ndarray | None], boxes: dict[int, Box]
) -> tuple[dict[int, np.ndarray | None], set[int]]:
    """Une bulle qui contient plusieurs blocs (ballon à deux lobes, deux phrases d'un même
    ballon) est partagée : chaque bloc garde les pixels qui sont plus près de lui que des autres.
    Sans cela, tous les textes se centrent sur le même point et se superposent."""
    groups: dict[int, list[int]] = {}
    for bid, region in regions.items():
        if region is not None:
            groups.setdefault(hash(region.tobytes()), []).append(bid)
    out, shared = dict(regions), set()
    for ids in groups.values():
        if len(ids) < 2:
            continue
        shared.update(ids)
        region = regions[ids[0]]
        ys, xs = np.nonzero(region)
        dist = []
        for bid in ids:
            x0, y0, x1, y1 = boxes[bid]
            dx = np.maximum(np.maximum(x0 - xs, xs - x1), 0)
            dy = np.maximum(np.maximum(y0 - ys, ys - y1), 0)
            dist.append(np.hypot(dx, dy))
        owner = np.argmin(np.stack(dist), axis=0)
        for k, bid in enumerate(ids):
            cell = np.zeros_like(region)
            keep = owner == k
            cell[ys[keep], xs[keep]] = 255
            out[bid] = cell
    return out, shared
