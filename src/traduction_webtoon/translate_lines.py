"""Réponses d'un modèle en lignes `numéro|texte` (bien plus courtes que du JSON)."""

from __future__ import annotations

import re

LINE_RE = re.compile(r"^\s*[`*]*\s*(\d+)\s*\|\s*(.*?)\s*[`*]*\s*$")


def parse_numbered_lines(text: str) -> dict[int, str]:
    """{numéro: texte}. Une ligne sans numéro prolonge la précédente ; les clôtures ``` sont ignorées."""
    found: dict[int, str] = {}
    last: int | None = None
    for line in text.replace("```", "").splitlines():
        if not line.strip():
            continue
        if m := LINE_RE.match(line):
            last = int(m[1])
            found[last] = m[2].lstrip("| ")  # « 1||texte » : barre en trop
        elif last is not None:
            found[last] = f"{found[last]} {line.strip()}".strip()
    return found
