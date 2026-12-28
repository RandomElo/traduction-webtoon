"""Structures partagées et lecture/écriture de page.json."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path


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


@dataclass
class Page:
    source: str
    source_lang: str
    detector: str = ""
    translator: str = ""
    blocks: list[Block] = field(default_factory=list)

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
