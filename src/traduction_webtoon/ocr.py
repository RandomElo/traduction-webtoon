"""Reconnaissance du texte en local (Tesseract, puis le modèle de vision d'Ollama)."""

from __future__ import annotations

import base64
import contextlib
import contextvars
import io
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

import cv2
import httpx
import numpy as np
from PIL import Image, ImageOps

from . import config
from .translate_lines import parse_numbered_lines

log = logging.getLogger(__name__)

# Une page = souvent plusieurs tesseract en parallèle : chacun reste sur un seul cœur (sinon les
# fils OpenMP se disputent le processeur).
os.environ.setdefault("OMP_THREAD_LIMIT", "1")  # aussi la limite de Tesseract lui-même

# Lecture jugée fiable : on s'arrête à la première variante de l'image qui l'atteint.
GOOD_CONF = 88
# En dessous, la lecture de Tesseract est douteuse : le modèle de vision (si présent) la reprend.
VISION_BELOW = 78
SURE_CONF = 92  # au-dessus, un chiffre ou une barre dans la lecture ne la rend pas douteuse
WEAK_WORD = 60  # un mot long en dessous : probablement une lettre mal lue (« ADSSIBLE »)
VISION_TIMEOUT = 90  # secondes, + 15 par image : le chargement à froid du modèle en fait partie
VISION_PREFERRED = ("gemma3", "qwen2.5vl", "llama3.2-vision", "llava", "minicpm-v", "mistral-small3")


class OcrError(Exception):
    pass


def use_bundled_tesseract() -> None:
    """Dans l'application empaquetée, Tesseract est livré avec elle."""
    root = Path(getattr(sys, "_MEIPASS", "")) / "tesseract"
    if not getattr(sys, "frozen", False) or not root.is_dir():
        return
    import pytesseract

    name = "tesseract.exe" if os.name == "nt" else "tesseract"
    pytesseract.pytesseract.tesseract_cmd = str(root / name)
    os.environ["TESSDATA_PREFIX"] = str(root / "tessdata")


_manga_lock = threading.Lock()  # chargement unique et une lecture à la fois (PyTorch)


@lru_cache(maxsize=1)
def _manga_ocr():
    from manga_ocr import MangaOcr

    return MangaOcr()


def has_manga_ocr() -> bool:
    from importlib.util import find_spec

    return find_spec("manga_ocr") is not None


_langs_cache: list[str] = []


def tesseract_languages() -> list[str]:
    """Langues de Tesseract : `tesseract --list-langs` n'est lancé qu'une fois par processus
    (un résultat vide, Tesseract absent, n'est pas gardé : il peut être installé ensuite)."""
    if _langs_cache:
        return list(_langs_cache)
    import pytesseract

    try:
        found = pytesseract.get_languages(config="")
    except (pytesseract.TesseractNotFoundError, pytesseract.TesseractError):
        return []
    _langs_cache[:] = found
    return list(found)


class Reading(str):
    """Texte lu, avec la confiance moyenne de Tesseract (0-100, -1 si inconnue) et la méthode."""

    conf: float = -1.0
    method: str = ""
    weak: int = 0  # mots d'au moins 4 lettres lus avec peu de confiance
    doubtful: bool = False  # lecture à faire confirmer par le modèle de vision (`refine`)


def _reading(text: str, conf: float, method: str) -> Reading:
    out = Reading(text)
    out.conf, out.method = conf, method
    return out


def _is_dark_background(gray: np.ndarray) -> bool:
    """Texte clair sur fond sombre : le fond est ce qui borde le cadre."""
    h, w = gray.shape
    t = max(1, min(h, w) // 12)
    border = np.concatenate([gray[:t].ravel(), gray[-t:].ravel(),
                             gray[:, :t].ravel(), gray[:, -t:].ravel()])
    return float(np.median(border)) < 110


def _variants(crop: Image.Image) -> list[tuple[str, np.ndarray]]:
    """Images à essayer, la polarité la plus probable d'abord : niveaux de gris, binarisation de
    Otsu et adaptative, chacune dans les deux polarités (texte clair sur fond sombre compris)."""
    rgb = np.array(crop.convert("RGB"))
    h, w = rgb.shape[:2]
    scale = max(2, min(4, round(900 / max(w, 1))))
    rgb = cv2.resize(rgb, (w * scale, h * scale), interpolation=cv2.INTER_CUBIC)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    # Texte coloré (rouge, jaune) : le canal le plus contrasté sépare mieux que le gris moyen.
    channel = max(cv2.split(rgb), key=lambda c: float(c.std()))
    dark = _is_dark_background(gray)
    out: list[tuple[str, np.ndarray]] = []
    for name, base in (("gris", gray), ("canal", channel)):
        if name == "canal" and abs(float(channel.std()) - float(gray.std())) < 6:
            continue
        # Fond sombre : on inverse pour obtenir du texte noir sur fond clair (ce que Tesseract lit
        # le mieux) ; l'autre polarité est essayée ensuite.
        first = 255 - base if dark else base
        for pol, img in (("", first), ("inv-", 255 - first)):
            blur = cv2.GaussianBlur(img, (3, 3), 0)
            otsu = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
            block = max(31, (min(img.shape) // 3) | 1)
            adaptive = cv2.adaptiveThreshold(
                blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, block, 12)
            out += [(f"{name}-{pol}gris", img), (f"{name}-{pol}otsu", otsu),
                    (f"{name}-{pol}adapt", adaptive)]
    return out


def _tesseract(image: np.ndarray, code: str, psm: int) -> tuple[str, float, int, int]:
    """(texte, confiance moyenne pondérée par la longueur des mots, lettres reconnues, mots longs
    peu sûrs)."""
    import pytesseract

    padded = cv2.copyMakeBorder(image, 24, 24, 24, 24, cv2.BORDER_CONSTANT, value=255)
    data = pytesseract.image_to_data(
        Image.fromarray(padded), lang=code, config=f"--psm {psm}", output_type=pytesseract.Output.DICT)
    lines: dict[tuple, list[str]] = {}
    weight = total = letters = weak = 0
    for word, conf, block, par, line in zip(
        data["text"], data["conf"], data["block_num"], data["par_num"], data["line_num"], strict=True
    ):
        word = word.strip()
        if not word or float(conf) < 0:
            continue
        lines.setdefault((block, par, line), []).append(word)
        n = sum(c.isalnum() for c in word)
        weight += float(conf) * n
        total += n
        letters += n
        if n >= 4 and float(conf) < WEAK_WORD:
            weak += 1
    text = " ".join(" ".join(words) for words in lines.values())
    return text, (weight / total if total else 0.0), letters, weak


def _read_tesseract(crop: Image.Image, code: str, vertical: bool) -> Reading:
    if vertical:
        text, conf, _, _ = _tesseract(np.array(crop.convert("L").resize(
            (crop.width * 2, crop.height * 2), Image.LANCZOS)), code, 5)
        return _reading("".join(text.split()), conf, "tesseract")
    best: tuple[float, str, float, str, int] | None = None
    single_line = crop.width > 6 * crop.height
    for name, image in _variants(crop):
        text, conf, letters, weak = _tesseract(image, code, 7 if single_line else 6)
        # Plus de lettres reconnues avec confiance : le texte le plus complet et le plus sûr gagne.
        score = conf * min(letters, 40) ** 0.5
        if best is None or score > best[0]:
            best = (score, text, conf, name, weak)
        if conf >= GOOD_CONF and letters >= 2 and not weak:
            break
    assert best is not None
    text = re.sub(r"\s+", " ", best[1].replace("-\n", "")).strip()
    log.debug("Tesseract %s : %.0f %% %r", best[3], best[2], text)
    out = _reading(text, best[2], f"tesseract/{best[3]}")
    out.weak = best[4]
    return out


# Les variantes sont essayées jusqu'à une lecture fiable : l'anglais en a besoin (polices
# stylisées), pas le japonais vertical.


def _vision_model(transport=None) -> str | None:
    """Modèle multimodal d'Ollama, ou None (Ollama absent, aucun modèle de vision, ou désactivé).

    Même liste installée que la traduction (translate.ollama_tags). Le modèle de traduction est
    réutilisé quand il sait lire les images : un seul modèle en mémoire, aucun rechargement."""
    if os.environ.get("TRADUCTION_WEBTOON_VISION_OCR", "1") == "0":
        return None
    now = time.monotonic()
    cached = _vision_cache.get("model")
    if cached and now - cached[0] < 30 and transport is None:
        return cached[1]
    from . import translate

    found = None
    models = translate.ollama_tags(transport)
    if models is not None:
        names = [m["name"] for m in models]
        if wanted := os.environ.get("TRADUCTION_WEBTOON_VISION_MODEL"):
            found = wanted if wanted in names else None
        else:
            main = translate.ollama_model(transport)
            if main and main in names and main.startswith(VISION_PREFERRED):
                found = main
            else:
                for prefix in VISION_PREFERRED:
                    found = next((n for n in names if n.startswith(prefix)), None)
                    if found:
                        break
    if transport is None:
        _vision_cache["model"] = (now, found)
    return found


_vision_cache: dict[str, tuple[float, str | None]] = {}

VISION_PROMPT = (
    "Transcribe exactly the text written in this comic bubble image, in reading order. "
    "Answer with the text only: no quotes, no comment, no translation. Keep the original "
    "capitalisation and punctuation. If there is no readable text, answer NONE."
)
VISION_BATCH_PROMPT = (
    "Each of the {n} images is one comic bubble, numbered 1 to {n} in the order given. For each "
    "one, transcribe exactly the text written in it, in reading order, keeping the original "
    "capitalisation and punctuation. No translation, no comment. Answer with exactly one line per "
    "image, in the form `number|text` (for example `1|HELLO THERE`); leave the text empty when "
    "nothing is readable."
)
VISION_BATCH_MAX = 6  # images par requête : 256 jetons chacune, la fenêtre de contexte est de 4096
_NONE_RE = re.compile(r"^\W*none\W*$", re.IGNORECASE)


def _vision_image(crop: Image.Image) -> str:
    img = crop.convert("RGB")
    if max(img.size) < 384:
        k = 384 / max(img.size)
        img = img.resize((round(img.width * k), round(img.height * k)), Image.LANCZOS)
    img.thumbnail((896, 896))
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=1)
    return base64.b64encode(buf.getvalue()).decode()


def _vision_chat(model: str, prompt: str, images: list[str], transport, num_predict: int,
                 schema: dict | None = None) -> str:
    from . import translate

    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt, "images": images}],
        "stream": False,
        "keep_alive": config.ollama_keep_alive(),
        # Même num_ctx que la traduction : sinon Ollama recharge le modèle à chaque changement.
        "options": translate.ollama_options(temperature=0, num_predict=num_predict),
    }
    if schema:
        body["format"] = schema
    return translate.ollama_chat(body, transport, timeout=VISION_TIMEOUT + 15 * len(images))


def _clean_vision(text: str) -> str:
    text = " ".join(text.replace("```", "").split()).strip("\"“” ")
    if not any(c.isalnum() for c in text) or _NONE_RE.match(text):
        return ""  # aucun texte (le modèle décrit parfois un dessin par un emoji)
    return text


def read_with_vision(crop: Image.Image, transport=None) -> str | None:
    """Lecture par le modèle multimodal d'Ollama (limitée dans le temps) ; None si indisponible."""
    model = _vision_model(transport)
    if not model:
        return None
    try:
        text = _vision_chat(model, VISION_PROMPT, [_vision_image(crop)], transport, 120)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("Lecture par le modèle de vision (%s) impossible : %s", model, exc)
        return None
    return _clean_vision(text)


BOARD_MAX = 4  # bulles par planche
BOARD_WIDTH = 640
BOARD_MAX_HEIGHT = 1400
BOARD_PROMPT = (
    "This image is a board of {n} comic bubbles stacked from top to bottom, each one under a "
    "grey header bar showing its number, 1 to {n}. For each bubble, transcribe exactly the text "
    "written in it, in reading order, keeping the original capitalisation and punctuation. No "
    "translation, no comment. Answer with exactly one line per bubble, in the form `number|text` "
    "(for example `1|HELLO THERE`); leave the text empty when nothing is readable."
)


def _board_groups(crops: list[Image.Image]) -> list[list[int]]:
    """Indices des bulles réunies par planche : au plus BOARD_MAX, et une hauteur raisonnable."""
    groups: list[list[int]] = []
    height = 0
    for i, crop in enumerate(crops):
        h = round(crop.height * min(1.0, BOARD_WIDTH / max(crop.width, 1))) + 24
        if not groups or len(groups[-1]) >= BOARD_MAX or height + h > BOARD_MAX_HEIGHT:
            groups.append([])
            height = 0
        groups[-1].append(i)
        height += h
    return groups


def _vision_board(crops: list[Image.Image]) -> str:
    """Une seule image : les bulles l'une sous l'autre, chacune sous une barre numérotée."""
    from PIL import ImageDraw

    parts = []
    for crop in crops:
        img = crop.convert("RGB")
        k = min(1.0, BOARD_WIDTH / max(img.width, 1))
        if max(img.size) * k < 120:  # petite bulle : agrandie pour rester lisible
            k = 120 / max(img.size)
        parts.append(img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))), Image.LANCZOS))
    width = max(p.width for p in parts)
    board = Image.new("RGB", (width, sum(p.height + 24 for p in parts)), "white")
    draw = ImageDraw.Draw(board)
    y = 0
    for n, part in enumerate(parts, 1):
        draw.rectangle((0, y, width, y + 23), fill=(190, 190, 190))
        draw.text((6, y + 5), f"#{n}", fill="black")
        board.paste(part, (0, y + 24))
        y += part.height + 24
    buf = io.BytesIO()
    board.save(buf, "PNG", compress_level=1)
    return base64.b64encode(buf.getvalue()).decode()


def read_many_with_vision(crops: list[Image.Image], transport=None) -> list[str | None]:
    """Lit plusieurs bulles avec UN appel par planche de 4 (une seule image à encoder au lieu de
    quatre) ; `TRADUCTION_WEBTOON_VISION_BOARD=0` : une image par bulle dans la requête.

    Résultat dans l'ordre des images ; une bulle absente de la réponse est relue seule (repli)."""
    if len(crops) == 1:
        return [read_with_vision(crops[0], transport)]
    model = _vision_model(transport)
    if not model:
        return [None] * len(crops)
    board = os.environ.get("TRADUCTION_WEBTOON_VISION_BOARD", "1") != "0"
    groups = _board_groups(crops) if board else [
        list(range(s, min(s + VISION_BATCH_MAX, len(crops)))) for s in range(0, len(crops), VISION_BATCH_MAX)]
    out: list[str | None] = [None] * len(crops)
    for group in groups:
        chunk = [crops[i] for i in group]
        found: dict[int, str] = {}
        try:
            if board and len(chunk) > 1:
                raw = _vision_chat(model, BOARD_PROMPT.format(n=len(chunk)), [_vision_board(chunk)],
                                   transport, 100 * len(chunk))
            elif len(chunk) > 1:
                raw = _vision_chat(
                    model, VISION_BATCH_PROMPT.format(n=len(chunk)), [_vision_image(c) for c in chunk],
                    transport, 100 * len(chunk))
            else:
                raw = ""
            for n, text in parse_numbered_lines(raw).items():
                if 1 <= n <= len(chunk):
                    found[n] = _clean_vision(text)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            log.warning("Lecture groupée par le modèle de vision (%s) impossible : %s", model, exc)
        for pos, i in enumerate(group):
            out[i] = found.get(pos + 1)
    # Une bulle absente de la réponse est relue seule : pas de perte par rapport à avant.
    return [t if t is not None else read_with_vision(c, transport) for t, c in zip(out, crops, strict=True)]


def is_noise(text: str, conf: float = -1.0) -> bool:
    """Lecture sans sens d'une écriture latine (« Re eee ») : à laisser telle quelle."""
    words = re.findall(r"[^\W\d_]+", text)
    letters = sum(len(w) for w in words)
    if letters < 2:
        return True
    repeated = any(len(w) >= 3 and len(set(w.lower())) == 1 for w in words)
    if repeated and letters <= 10:
        return True
    return 0 <= conf < 30 and letters < 15


def _suspicious(reading: Reading) -> bool:
    """Lecture de Tesseract à faire confirmer : peu fiable, ou typique d'un échec."""
    if reading.conf < 0:
        return False
    if reading.conf < VISION_BELOW or is_noise(reading, reading.conf) or reading.weak:
        return True
    words = str(reading).split()
    alpha = sum(1 for w in words if re.search(r"[^\W\d_]{2}", w))
    if reading.conf >= SURE_CONF:  # « SENIOR 15 », « $0 » lus avec assurance : vrais chiffres
        return False
    # Chiffres mêlés aux mots (« T0 », « 10 SUPPORT ») ou signes parasites : lecture douteuse.
    odd = sum(1 for w in words if re.search(r"\d", w)) if alpha >= 2 else 0
    return odd > 0 or bool(re.search(r"[|_{}\\]", str(reading)))


def read_text(crop: Image.Image, lang: str, engine: str = "auto") -> str:
    if engine == "auto":
        engine = "manga-ocr" if lang == "ja" and has_manga_ocr() else "tesseract"
    if engine == "manga-ocr":
        with _manga_lock:
            return _manga_ocr()(crop)

    import pytesseract

    vertical = lang == "ja" and crop.height > crop.width * 1.2
    code = {"ja": "jpn_vert" if vertical else "jpn", "en": "eng", "ko": "kor"}[lang]
    if code not in tesseract_languages():
        raise OcrError(
            f"Tesseract ou ses données « {code} » manquent. Voir le README, section Installation."
        )
    if lang == "ja":
        scale = max(1, min(4, round(600 / max(crop.width, 1))))
        big = crop.convert("L").resize((crop.width * scale, crop.height * scale), Image.LANCZOS)
        big = ImageOps.expand(big, border=20, fill=255)
        text = pytesseract.image_to_string(big, lang=code, config=f"--psm {5 if vertical else 6}")
        return "".join(text.split())
    reading = _read_tesseract(crop, code, False)
    if lang == "en" and _suspicious(reading):
        if _defer_vision.get():
            reading.doubtful = True  # la page entière sera relue en une requête (`refine`)
            return reading
        started = time.monotonic()
        seen = read_with_vision(crop)
        if seen is not None:
            log.info("Lecture douteuse (%s, %.0f %%) %r reprise par le modèle de vision : %r (%.1f s)",
                     reading.method, reading.conf, str(reading), seen, time.monotonic() - started)
        return _after_vision(reading, seen)
    return reading


def _after_vision(reading: Reading, seen: str | None) -> Reading:
    """Lecture retenue une fois la réponse du modèle de vision connue (None : indisponible)."""
    if seen is None:
        return reading
    if seen:
        return _reading(seen, 95.0, "vision")
    if reading.conf < 50:  # le modèle ne voit aucun texte et Tesseract non plus
        return _reading("", reading.conf, "vision")
    return reading


_defer_vision: contextvars.ContextVar[bool] = contextvars.ContextVar("defer_vision", default=False)
TESSERACT_THREADS = 4  # plafonné en plus à config.cpu_budget() (cœurs - 2)


_STRONG_RE = re.compile(
    r"discord|patreon|ko-?fi"
    r"|\b(?:translated|translation|typeset(?:ted)?|typesetting|cleaned|cleaning|proofread(?:ing)?|"
    r"redrawn?|edited|raws?|scanlated|uploaded)\s+(?:by|:)|\bjoin\s+(?:our|us|the)\b|\brecruit"
    r"|\bread\s+(?:more\s+)?(?:at|on)\b|\bcredits?\b|\braw\s+provider|\bscanlation",
    re.IGNORECASE)
_URL_RE = re.compile(r"https?://|www\.|\b[\w-]+\.(?:com|net|org|gg|io|me|co|xyz|site|cc)\b", re.IGNORECASE)
_WEAK_RE = re.compile(r"\bscans?\b|\bscanlators?\b", re.IGNORECASE)
CREDITS_MAX_LETTERS = 300
CREDITS_MAX_BLOCKS = 8


def is_credits_page(texts: list[str]) -> bool:
    """Page de crédits ou de publicité d'une équipe de scan : très peu de texte et au moins deux
    marqueurs connus (ou un marqueur sûr avec le mot « scan »). Au moindre doute : False."""
    text = " ".join(" ".join(str(t).split()) for t in texts).strip()
    if not text or len(texts) > CREDITS_MAX_BLOCKS or sum(c.isalpha() for c in text) > CREDITS_MAX_LETTERS:
        return False
    strong = {m.group(0).lower() for m in _STRONG_RE.finditer(text)}
    count = len(strong) + (1 if _URL_RE.search(text) else 0)  # une adresse = un seul marqueur
    return count >= 2 or (count >= 1 and bool(_WEAK_RE.search(text)))


def read_blocks(crops: list[Image.Image], lang: str, engine: str = "auto", gate=None,
                early_stop=None) -> list[str]:
    """Lit toutes les bulles d'une page : Tesseract en parallèle, puis les lectures douteuses
    d'un seul coup par le modèle de vision (au lieu d'une requête par bulle)."""
    token = _defer_vision.set(True)
    try:
        ctx = contextvars.copy_context()
    finally:
        _defer_vision.reset(token)
    if len(crops) > 1 and engine != "manga-ocr" and not (engine == "auto" and lang == "ja"):
        with ThreadPoolExecutor(max(1, min(TESSERACT_THREADS, config.cpu_budget(), len(crops)))) as pool:
            readings = list(pool.map(lambda crop: ctx.copy().run(read_text, crop, lang, engine), crops))
    else:
        readings = [ctx.copy().run(read_text, crop, lang, engine) for crop in crops]
    # `early_stop(lectures)` vrai (page de crédits) : on garde la lecture de Tesseract, sans vision.
    if early_stop is not None and early_stop([str(r) for r in readings]):
        return readings
    doubtful = [i for i, r in enumerate(readings) if getattr(r, "doubtful", False)]
    if doubtful:
        started = time.monotonic()
        # Même verrou que la traduction : une seule page à la fois parle à Ollama.
        with gate if gate is not None else contextlib.nullcontext():
            seen = read_many_with_vision([crops[i] for i in doubtful])
        for i, text in zip(doubtful, seen, strict=True):
            log.info("Lecture douteuse (%s, %.0f %%) %r reprise par le modèle de vision : %r",
                     readings[i].method, readings[i].conf, str(readings[i]), text)
            readings[i] = _after_vision(readings[i], text)
        log.info("%d lecture(s) douteuse(s) relue(s) en %.1f s", len(doubtful), time.monotonic() - started)
    return readings
