"""Journal de l'application : un fichier tournant et la console, sans secrets."""

from __future__ import annotations

import logging
import platform
import re
import sys
import threading
import time
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__
from .config import private_dir

ROOT = logging.getLogger("traduction_webtoon")
FORMAT = "%(asctime)s %(levelname)-7s %(name)s [%(threadName)s] %(message)s"
MAX_BYTES, BACKUPS = 2 * 1024 * 1024, 4
SECRETS = [
    # jetons et clés dans les adresses, les en-têtes et les messages d'erreur
    (re.compile(r"sk-ant-[\w-]+"), "sk-ant-***"),
    (
        re.compile(r"(?i)\b(token|traduction_webtoon_token|api_key|apikey|key|sig|signature|auth)=[^&\s;'\"]+"),
        r"\1=***",
    ),
    (re.compile(r"(?i)\b(authorization|x-api-key|cookie)(['\"]?\s*[:=]\s*).+"), r"\1\2***"),
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1***@"),
]


def redact(text: str) -> str:
    for pattern, replacement in SECRETS:
        text = pattern.sub(replacement, text)
    return text


class _Redacted(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def log_file(data_dir: Path) -> Path:
    return data_dir / "logs" / "traduction-webtoon.log"


def setup(data_dir: Path | None = None, verbose: bool = False) -> None:
    """Le fichier reçoit tout ; la console, l'essentiel (tout avec --verbose)."""
    for handler in list(ROOT.handlers):
        ROOT.removeHandler(handler)
        handler.close()
    ROOT.setLevel(logging.DEBUG)
    console = logging.StreamHandler()
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(_Redacted("%(levelname)-7s %(message)s"))
    ROOT.addHandler(console)
    if data_dir is None:
        return
    try:
        path = log_file(data_dir)
        private_dir(data_dir)
        private_dir(path.parent)
        file = RotatingFileHandler(
            path, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8"
        )
    except OSError as exc:
        ROOT.warning("Journal sur disque impossible : %s", exc)
        return
    file.setFormatter(_Redacted(FORMAT))
    ROOT.addHandler(file)
    ROOT.debug(
        "Démarrage de Traduction Webtoon %s, %s, Python %s", __version__, platform.platform(),
        platform.python_version(),
    )


def install_excepthooks() -> None:
    """Toute erreur non prévue finit dans le journal, y compris dans les tâches de fond."""

    def hook(kind, value, trace):
        if not issubclass(kind, KeyboardInterrupt):
            ROOT.critical("Erreur non prévue", exc_info=(kind, value, trace))

    sys.excepthook = hook
    threading.excepthook = lambda a: hook(a.exc_type, a.exc_value, a.exc_traceback)


def tail(data_dir: Path, lines: int = 500, errors_only: bool = False) -> str:
    path = log_file(data_dir)
    if not path.is_file():
        return ""
    with path.open("rb") as fh:
        fh.seek(max(0, path.stat().st_size - 512 * 1024))
        entries = fh.read().decode("utf-8", "replace").splitlines()
    if errors_only:
        kept, keep = [], False
        for line in entries:
            if re.match(r"\d{4}-\d\d-\d\d ", line):
                keep = any(f" {level}" in line[:40] for level in ("WARNING", "ERROR", "CRITICAL"))
            if keep:  # garde aussi la trace qui suit l'erreur
                kept.append(line)
        entries = kept
    return "\n".join(entries[-lines:])


@contextmanager
def timed(logger: logging.Logger, what: str, *args):
    """Journalise la durée d'une étape, réussie ou non."""
    start = time.monotonic()
    try:
        yield
    except BaseException as exc:
        logger.debug(f"{what} : échec après %.1f s (%s)", *args, time.monotonic() - start,
                     type(exc).__name__)
        raise
    logger.debug(f"{what} : %.1f s", *args, time.monotonic() - start)
