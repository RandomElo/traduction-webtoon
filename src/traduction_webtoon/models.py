"""Structures partagées et lecture/écriture de page.json."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

LANGS = ("ja", "en", "ko")
TRANSLATORS = ("auto", "claude", "ollama", "local", "google")


class BadRequest(ValueError):
    """Requête incomplète ou invalide : réponse HTTP 400 (et non 404)."""


def require(data: object, key: str, allowed: tuple | None = None, kind: type | None = None):
    """Valeur obligatoire d'un corps JSON ; BadRequest si absente, mal typée ou hors liste."""
    if not isinstance(data, dict):
        raise BadRequest("Le corps doit être un objet JSON")
    if key not in data:
        raise BadRequest(f"Champ manquant : {key}")
    value = data[key]
    if kind is not None and not isinstance(value, kind):
        raise BadRequest(f"Champ invalide : {key}")
    if allowed is not None and value not in allowed:
        raise BadRequest(f"Valeur non prise en charge pour {key}")
    return value


@dataclass
class Block:
    id: int
    bbox: list[int]  # [x0, y0, x1, y1] du texte d'origine
    source_text: str = ""
    translation: str = ""
    kind: str = "dialogue"  # dialogue | pensee | narration | onomatopee
    skip: bool = False
    font_size: int | None = None  # taille imposée (correction manuelle)
    overflow: bool = False  # le texte ne tenait pas dans la zone
    conf: float = -1.0  # confiance de la lecture du texte (0-100), -1 si inconnue


FINAL_NAME = "final.png"


@dataclass(frozen=True)
class PageDir:
    """Dossier de travail d'une page : tous les noms de fichiers sont ici, et nulle part ailleurs."""

    root: Path

    @property
    def page_json(self) -> Path:
        return self.root / "page.json"

    @property
    def original(self) -> Path:
        return self.root / "original.png"

    @property
    def mask(self) -> Path:
        return self.root / "mask.png"

    @property
    def clean(self) -> Path:
        return self.root / "clean.png"

    @property
    def debug(self) -> Path:
        return self.root / "debug.png"

    @property
    def final(self) -> Path:
        return self.root / FINAL_NAME

    def has_final(self) -> bool:
        return self.final.is_file()

    def cleanup(self) -> None:
        """Retire les images intermédiaires, inutiles une fois la page terminée."""
        for path in (self.clean, self.debug):
            path.unlink(missing_ok=True)

    def load(self) -> Page:
        return Page.load(self.page_json)


@dataclass
class Page:
    source: str
    source_lang: str
    detector: str = ""
    translator: str = ""
    blocks: list[Block] = field(default_factory=list)
    width: int = 0  # taille de final.png, pour le lecteur (0 : pas encore enregistrée)
    height: int = 0
    credits: bool = False  # page de crédits de scan : copiée telle quelle, sans traduction

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), "utf-8")

    @classmethod
    def load(cls, path: Path) -> Page:
        data = json.loads(path.read_text("utf-8"))
        known = {f.name for f in fields(Block)}
        blocks = [
            Block(**{k: v for k, v in b.items() if k in known}) for b in data.pop("blocks", [])
        ]
        return cls(blocks=blocks, **data)
