"""Bibliothèques lourdes chargées au premier usage : l'application s'ouvre plus vite."""

from __future__ import annotations

import importlib
from typing import Any


class LazyModule:
    """Se comporte comme le module `name`, importé seulement à la première lecture."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attribute: str) -> Any:
        return getattr(importlib.import_module(self._name), attribute)
