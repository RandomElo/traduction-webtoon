"""Chargement de sources.json (seul endroit où vivent URLs, versions et sommes)."""

import json
import sys
from pathlib import Path


def default_path() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / "sources.json"


def load(path: Path | None = None) -> dict:
    with open(path or default_path(), encoding="utf-8") as f:
        return json.load(f)
