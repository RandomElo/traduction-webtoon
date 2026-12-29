"""Plan d'installation : ce qu'on propose, avec tailles et cases cochées par défaut."""

from dataclasses import dataclass

from .detect import State
from .hardware import Hardware, choose_tier


@dataclass
class Item:
    id: str  # app, ollama, tesseract, lang:<code>, model
    label: str
    size_mb: float
    checked: bool
    note: str = ""
    url: str | None = None
    sha256: str | None = None
    model: str | None = None

    @property
    def size_text(self) -> str:
        return f"{self.size_mb / 1024:.1f} Go" if self.size_mb >= 1024 else f"{self.size_mb:.0f} Mo"


def build_plan(state: State, hw: Hardware, src: dict) -> tuple[list[Item], dict]:
    """Renvoie (éléments à proposer, niveau choisi). Les éléments déjà présents sont omis."""
    tier = choose_tier(hw, src["tiers"])
    local = tier["local_default"]
    items: list[Item] = []

    a = src["app"]
    if state.app_version != a["version"]:
        verb = "Mettre à jour" if state.app_version else "Installer"
        items.append(Item("app", f"{verb} l'application (version {a['version']})", a["size_mb"], True,
                          url=a["url"], sha256=a["sha256"]))

    off_note = "" if local else "Carte graphique insuffisante : le moteur en ligne reste possible sans cela."
    if not state.ollama:
        o = src["ollama"]
        items.append(Item("ollama", "Ollama (traduction sur votre PC)", o["size_mb"], local, off_note,
                          url=o["url"], sha256=o["sha256"]))

    t = src["tesseract"]
    if not state.tesseract:
        items.append(Item("tesseract", "Tesseract (lecture du texte)", t["size_mb"], True,
                          url=t["url"], sha256=t["sha256"]))
        missing = list(t["languages"])
    else:
        missing = [lang for lang in state.missing_langs() if lang in t["languages"]]
    for lang in missing:
        info = t["languages"][lang]
        items.append(Item(f"lang:{lang}", f"Langue de lecture : {lang}", info["size_mb"], True,
                          url=f"{t['tessdata_base']}/{lang}.traineddata", sha256=info["sha256"]))

    m = src["models"][tier["model"]]
    if m["name"] not in state.ollama_models:
        note = f"Choisi pour votre matériel ({hw.describe()})."
        items.append(Item("model", f"{m['label']} : {m['name']}", m["size_mb"], local, note, model=m["name"]))
    return items, tier


def total_size_mb(items: list[Item], selected: set[str]) -> float:
    return sum(i.size_mb for i in items if i.id in selected)
