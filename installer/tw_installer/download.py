"""Téléchargement : reprise (Range), SHA-256, pause, annulation, HTTPS seulement."""

import hashlib
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

CHUNK = 256 * 1024


class DownloadError(Exception):
    pass


class Cancelled(DownloadError):
    pass


@dataclass
class Progress:
    done: int = 0
    total: int = 0  # 0 = inconnu
    speed: float = 0.0  # octets par seconde
    eta: float | None = None  # secondes


def safe_filename(name: str, default: str = "fichier") -> str:
    """Garde un nom de fichier simple : pas de dossier, pas de caractère douteux."""
    name = unquote(name).replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".")
    return name[:120] or default


def filename_from_url(url: str) -> str:
    return safe_filename(urlparse(url).path)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def format_size(n: float) -> str:
    return f"{n / 1024**3:.1f} Go" if n >= 1024**3 else f"{n / 1024**2:.1f} Mo"


def format_eta(seconds: float | None) -> str:
    if seconds is None:
        return "calcul en cours"
    s = int(seconds)
    if s < 60:
        return f"{max(s, 1)} s"
    if s < 3600:
        return f"{s // 60} min {s % 60:02d} s"
    return f"{s // 3600} h {(s % 3600) // 60:02d} min"


class SpeedMeter:
    """Vitesse lissée sur les 8 dernières secondes, et temps restant."""

    def __init__(self, window: float = 8.0, clock=time.monotonic):
        self.window, self.clock = window, clock
        self.samples: deque[tuple[float, int]] = deque()

    def add(self, done: int) -> None:
        now = self.clock()
        self.samples.append((now, done))
        while len(self.samples) > 2 and now - self.samples[0][0] > self.window:
            self.samples.popleft()

    def speed(self) -> float:
        if len(self.samples) < 2:
            return 0.0
        (t0, d0), (t1, d1) = self.samples[0], self.samples[-1]
        return (d1 - d0) / (t1 - t0) if t1 > t0 else 0.0

    def eta(self, done: int, total: int) -> float | None:
        sp = self.speed()
        if total <= 0 or sp < 1:
            return None
        return max(total - done, 0) / sp


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_loopback_http: bool):
        self.allow = allow_loopback_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl, self.allow)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check_url(url: str, allow_loopback_http: bool = False) -> None:
    p = urlparse(url)
    if p.scheme == "https" and p.hostname:
        return
    if allow_loopback_http and p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost", "::1"):
        return
    raise DownloadError(f"Adresse refusée (HTTPS obligatoire) : {url}")


class Downloader:
    def __init__(self, allow_loopback_http: bool = False, retries: int = 4, timeout: float = 30.0):
        self.allow = allow_loopback_http
        self.retries, self.timeout = retries, timeout
        self.cancel = threading.Event()
        self._run = threading.Event()
        self._run.set()
        self._opener = urllib.request.build_opener(
            _HttpsOnly(allow_loopback_http), urllib.request.HTTPSHandler(context=ssl.create_default_context())
        )

    def pause(self) -> None:
        self._run.clear()

    def resume(self) -> None:
        self._run.set()

    @property
    def paused(self) -> bool:
        return not self._run.is_set()

    def stop(self) -> None:
        self.cancel.set()
        self._run.set()

    def download(self, url: str, dest: Path, sha256: str | None = None, on_progress=None, log=None) -> Path:
        """Télécharge vers dest (via dest.part, reprenable). Renvoie dest."""
        check_url(url, self.allow)
        log = log or (lambda m: None)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        attempt = 0
        while True:
            try:
                self._fetch(url, part, on_progress)
                break
            except Cancelled:
                raise
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                attempt += 1
                if isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500 and e.code != 416:
                    raise DownloadError(f"Le serveur a répondu {e.code} pour {url}") from e
                if attempt > self.retries:
                    raise DownloadError(f"Téléchargement interrompu : {e}") from e
                log(f"Coupure ({e}), reprise dans {attempt * 2} s (essai {attempt}/{self.retries})")
                if self.cancel.wait(attempt * 2):
                    raise Cancelled("annulé") from e
        if sha256:
            if sha256_file(part).lower() != sha256.lower():
                part.unlink(missing_ok=True)
                raise DownloadError(f"Somme SHA-256 incorrecte pour {dest.name}, fichier supprimé")
            log(f"SHA-256 vérifié pour {dest.name}")
        else:
            log(f"Attention : aucune somme SHA-256 connue pour {dest.name}, intégrité non vérifiée")
        part.replace(dest)
        return dest

    def _fetch(self, url: str, part: Path, on_progress) -> None:
        have = part.stat().st_size if part.exists() else 0
        req = urllib.request.Request(url, headers={"User-Agent": "TraductionWebtoon-Installeur"})
        if have:
            req.add_header("Range", f"bytes={have}-")
        try:
            resp = self._opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            if e.code == 416 and have:  # reprise impossible : le morceau gardé n'est pas fiable
                part.unlink(missing_ok=True)
                raise DownloadError(f"Reprise refusée par le serveur pour {url}") from e
            raise
        with resp:
            if resp.status == 206:
                m = re.match(r"bytes (\d+)-\d+/(\d+|\*)", resp.headers.get("Content-Range", ""))
                total = int(m.group(2)) if m and m.group(2) != "*" else 0
                mode = "ab"
            else:  # le serveur renvoie tout : on repart de zéro
                have = 0
                total = int(resp.headers.get("Content-Length") or 0)
                mode = "wb"
            meter = SpeedMeter()
            done = have
            meter.add(done)
            with open(part, mode) as f:
                while True:
                    self._run.wait()
                    if self.cancel.is_set():
                        raise Cancelled("annulé")
                    chunk = resp.read(CHUNK)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    meter.add(done)
                    if on_progress:
                        on_progress(Progress(done, total, meter.speed(), meter.eta(done, total)))
            if total and done < total:
                raise OSError(f"flux coupé à {done}/{total} octets")
