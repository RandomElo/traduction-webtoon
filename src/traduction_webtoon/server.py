"""Petit serveur web local de l'application, protégé par un jeton."""

from __future__ import annotations

import gzip
import hmac
import json
import logging
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict
from functools import lru_cache, partial
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import activity, browser, config, hardware, logs, progress, services, work
from .crawler import Fetcher
from .fetch import FetchError
from .jobs import Worker
from .library import Library, light_variant, write_json
from .models import BadRequest, PageDir
from .ollama import ollama_installed, translator_status

WEB = Path(__file__).parent / "web"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/archivo.ttf": ("archivo.ttf", "font/ttf"),
}
MAX_BODY = 1024 * 1024
RELEASE_WAIT = 30  # secondes d'attente du worker avant un effacement
IMAGE_KINDS = {"final": "final", "original": "original"}  # ?k= d'une page : fichier servi
TOKEN_BYTES = 32
BAD_TOKEN_DELAY = 0.3  # secondes : freine les essais de jetons
SOCKET_TIMEOUT = 15  # secondes
MAX_CONNECTIONS = 64  # connexions traitées en même temps, par adresse d'écoute
GZIP_MIN = 1024  # octets : en dessous, compresser ne rapporte rien
COOKIE = "traduction_webtoon_token"
COOKIE_MAX_AGE = 30 * 24 * 3600  # 30 jours
LAN_COOKIE_MAX_AGE = 3600  # réseau local ouvert : la connexion n'est pas chiffrée

log = logging.getLogger(__name__)


def lan_ip() -> str | None:
    """Adresse du PC sur le réseau local (aucun paquet n'est envoyé)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("10.255.255.255", 1))
        except OSError:
            return None
        ip = sock.getsockname()[0]
    return None if ip.startswith("127.") else ip


class App:
    def __init__(
        self,
        root: Path,
        port: int = 8737,
        make_fetcher: Callable[[], Fetcher] | None = None,
        detector: str = "auto",
    ):
        make_fetcher = make_fetcher or partial(Fetcher, profile=root / "browser")
        self.root = config.private_dir(root)
        self.library = Library(root)
        self.make_fetcher = make_fetcher
        self.worker = Worker(
            self.library, make_fetcher, detector,
            trial=lambda: (bool(self.config["trial"]), int(self.config["trial_chapter"])),
        )
        self.config_path = root / "config.json"
        self._config_lock = threading.RLock()  # worker et requêtes écrivent les réglages
        self.config: dict[str, Any] = {"token": secrets.token_urlsafe(TOKEN_BYTES), "lan": False,
                                    "trial": True, "trial_chapter": 1}
        self._load_config()
        self.config.pop("trial_page", None)  # ancien réglage (page d'essai) : ignoré
        self.config.pop("api_key", None)  # ancienne clé d'un moteur retiré : jamais gardée
        self._apply_chosen()
        self.worker.on_speed = self.save_speed
        self.save_config()
        self.server = self._serve("127.0.0.1", port)
        self.port = self.server.server_address[1]
        self.lan_server: ThreadingHTTPServer | None = None
        self.lan_address: str | None = None
        self.set_lan(False)  # le réseau local ne se rallume jamais tout seul

    def _load_config(self) -> None:
        """Réglages enregistrés. Un fichier abîmé ou une valeur absurde ne bloque pas le démarrage."""
        if not self.config_path.is_file():
            return
        try:
            saved = json.loads(self.config_path.read_text("utf-8"))
        except (OSError, ValueError):
            log.exception("config.json illisible : réglages par défaut")
            return
        if not isinstance(saved, dict):
            log.warning("config.json illisible : réglages par défaut")
            return
        defaults = dict(self.config)
        self.config.update(saved)
        if not (isinstance(self.config["token"], str) and self.config["token"]):
            self.config["token"] = defaults["token"]
        rank = self.config["trial_chapter"]
        if type(rank) is not int or not 0 <= rank <= services.MAX_TRIAL_CHAPTER:
            self.config["trial_chapter"] = defaults["trial_chapter"]

    def _apply_chosen(self) -> None:
        """Modèle et parallélisme choisis (bouton « Appliquer »), puis vitesse de départ de l'estimation."""
        model, parallel = self.config.get("ollama_model"), self.config.get("parallel")
        config.set_chosen(model if isinstance(model, str) else None,
                          parallel if isinstance(parallel, int) and not isinstance(parallel, bool) else None)
        speed = self.config.get("page_speed_s")
        work.current.default_page_s = float(speed) if isinstance(speed, (int, float)) and speed > 0 \
            else work.DEFAULT_PAGE_S

    def save_speed(self, seconds: float) -> None:
        """Garde la dernière vitesse mesurée (secondes par page) pour estimer le chapitre suivant."""
        with self._config_lock:
            self.config["page_speed_s"] = round(float(seconds), 1)
            self._apply_chosen()
            self.save_config()

    def _queue_eta(self, series: list[dict[str, Any]], current: dict[str, Any] | None) -> tuple[int | None, float, float | None]:
        """(durée de la file en secondes, pages moyennes par chapitre, vitesse connue en s/page)."""
        known = [c["pages"] for s in series for c in s["chapters"] if c.get("pages")]
        avg_pages = sum(known) / len(known) if known else 30.0
        measured = bool(current and current.get("speed_measured"))
        speed = current["page_speed_s"] if measured else self.config.get("page_speed_s")
        trial_on, rank = bool(self.config["trial"]), int(self.config["trial_chapter"])
        active = self.worker.active
        pages_left = 0.0
        for s in series:
            if s.get("paused"):
                continue
            if trial_on:
                target = self.worker.trial_chapter(s, rank)
                todo = [target] if target else []
            else:
                todo = s["chapters"]
            for c in todo:
                if c["status"] in ("pending", "trial") and (s["id"], c["id"]) != active:
                    pages_left += max((c.get("pages") or avg_pages) - (c.get("done") or 0), 0)
        if not speed:
            return None, avg_pages, None
        eta = pages_left * speed + (current["eta_s"] if current and current.get("eta_s") else 0)
        return int(eta), avg_pages, float(speed)

    def apply_settings(self, values: dict[str, Any]) -> None:
        with self._config_lock:
            self.config.update(values)
            self.save_config()
        self.worker.wake.set()

    def choose_hardware(self, chosen: tuple[str, int] | None) -> None:
        with self._config_lock:
            if chosen is None:
                self.config.pop("ollama_model", None)
                self.config.pop("parallel", None)
            else:
                self.config["ollama_model"], self.config["parallel"] = chosen
            self._apply_chosen()
            self.save_config()

    def save_config(self) -> None:
        with self._config_lock:
            write_json(self.config_path, dict(self.config))  # créé en 0600

    def _serve(self, host: str, port: int) -> ThreadingHTTPServer:
        server = BoundedServer((host, port), Handler)
        server.app = self
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def set_lan(self, enabled: bool) -> bool:
        """Active ou coupe l'accès réseau local. Renvoie True si le jeton a changé."""
        was = bool(self.config["lan"] or self.lan_server)
        if enabled and not self.lan_server:
            # Noté activé seulement si le serveur du réseau local a réellement démarré.
            if not (ip := lan_ip()):
                raise BadRequest("Aucun réseau local détecté")
            try:
                self.lan_server, self.lan_address = self._serve(ip, self.port), ip
            except OSError as exc:
                raise BadRequest(f"Réseau local indisponible : {exc}") from exc
        # Jeton neuf à l'ouverture comme à la fermeture : ni le lien du PC déjà dans son
        # historique, ni un jeton vu sur le réseau ne restent valables.
        rotated = enabled != was
        if rotated:
            self.config["token"] = secrets.token_urlsafe(TOKEN_BYTES)
        self.config["lan"] = enabled
        self.save_config()
        if not enabled and self.lan_server:
            server, self.lan_server, self.lan_address = self.lan_server, None, None
            threading.Thread(target=lambda: (server.shutdown(), server.server_close())).start()
        return rotated

    def cookie_header(self, token: str) -> str:
        age = LAN_COOKIE_MAX_AGE if self.config["lan"] else COOKIE_MAX_AGE
        return f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={age}"

    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?token={self.config['token']}"

    def release(self, sid: str, cid: str | None = None) -> bool:
        """Met la série en pause et attend que le worker lâche le chapitre (effacement sûr).

        Renvoie True si la série était déjà en pause ou sans travail en cours."""
        active = self.worker.active
        if not active or active[0] != sid or (cid is not None and active[1] != cid):
            return False
        self.library.set_paused(sid, True)
        deadline = time.monotonic() + RELEASE_WAIT
        while time.monotonic() < deadline:
            if self.worker.active != active:
                return True
            time.sleep(0.2)
        raise BadRequest("Le chapitre est encore en cours : réessayez dans un instant")

    def state(self, local: bool, since: int = 0) -> dict[str, Any]:
        ollama = translator_status()
        settings: dict[str, Any] = {
            "ollama": ollama,
            "lan": self.config["lan"],
            "trial": bool(self.config["trial"]),
            "trial_chapter": int(self.config["trial_chapter"]),
            "local": local,
        }
        if local and self.lan_address:
            settings["phone_url"] = (
                f"http://{self.lan_address}:{self.port}/?token={self.config['token']}"
            )
        series = self.library.list()
        current = work.current.snapshot()
        queue_s, avg_pages, speed = self._queue_eta(series, current)
        settings["page_speed_s"] = speed
        settings["avg_pages"] = round(avg_pages)
        settings["chosen_model"] = self.config.get("ollama_model") or None
        settings["chosen_parallel"] = self.config.get("parallel") or None
        if current and current["state"] in ("paused", "failed") and not any(
            s["id"] == current["series_id"] and s.get("paused") for s in series
        ):
            current = None  # reprise ou série supprimée : plus de pause à montrer
        return {
            "series": series,
            "work": current,
            "eta_queue_s": queue_s,
            "settings": settings,
            "captcha": browser.waiting.url,
            "progress": progress.current.snapshot(),
            "activity": activity.events.since(since),
        }

    def hardware_info(self) -> dict[str, Any]:
        """Matériel, réglages conseillés et état d'installation du modèle conseillé (null : Ollama muet)."""
        installed = ollama_installed()
        hw = hardware.detect()
        rec = hardware.recommend(hw, installed or [])
        ready = None
        if installed is not None and rec.model:
            ready = any(n == rec.model or n.startswith(rec.model + ":") for n in installed)
        return {"hardware": asdict(hw), "text": hardware.describe(hw),
                "recommendation": asdict(rec), "model_installed": ready,
                "applied": {"model": self.config.get("ollama_model") or None,
                            "parallel": self.config.get("parallel") or None}}

    def close(self) -> None:
        self.worker.stopping.set()
        self.worker.wake.set()
        self.set_lan_off()
        self.server.shutdown()
        self.server.server_close()

    def set_lan_off(self) -> None:
        if self.lan_server:
            self.lan_server.shutdown()
            self.lan_server.server_close()
            self.lan_server = None


class BoundedServer(ThreadingHTTPServer):
    """Un fil par connexion, mais en nombre plafonné : au-delà, la connexion est fermée."""

    max_connections = MAX_CONNECTIONS

    def __init__(self, *args: Any) -> None:
        self.slots = threading.BoundedSemaphore(self.max_connections)
        super().__init__(*args)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            log.warning("Trop de connexions : %s refusé", client_address[0])
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


@lru_cache(maxsize=16)
def _static_bytes(name: str, mtime_ns: int) -> bytes:
    """Fichier de l'interface gardé en mémoire (relu seulement s'il change)."""
    return (WEB / name).read_bytes()


CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


class Handler(BaseHTTPRequestHandler):
    server_version = "traduction-webtoon"
    new_cookie: str | None = None
    session_token: str | None = None  # jeton présenté par la requête, une fois accepté
    # Délai par lecture ou écriture sur la socket : coupe les connexions muettes.
    # Un long téléchargement n'est pas coupé tant que le client continue de lire.
    timeout = SOCKET_TIMEOUT

    def log_message(self, fmt: str, *args: object) -> None:
        # Jamais la ligne de requête : elle peut contenir le jeton.
        command = getattr(self, "command", "-")  # absents si la connexion a expiré en silence
        path = urlparse(getattr(self, "path", "")).path
        log.debug("%s %s %s", self.client_address[0], command, path)

    @property
    def app(self) -> App:
        return self.server.app

    def _send(
        self,
        status: int,
        body: bytes = b"",
        ctype: str = "application/json",
        headers: Iterable[tuple[str, str]] = (),
    ) -> None:
        compressible = ctype.startswith(("text/", "application/json"))
        encoding = None
        if compressible and len(body) >= GZIP_MIN and "gzip" in self.headers.get("Accept-Encoding", ""):
            body, encoding = gzip.compress(body, compresslevel=5, mtime=0), "gzip"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Frame-Options", "DENY")
        headers = list(headers)
        # Chaque requête acceptée prolonge le cookie (1 h sur le réseau local) : pas de refus en
        # pleine lecture. Jamais avec un jeton remplacé entre-temps, ni par-dessus un nouveau.
        token = self.session_token
        if token and self._valid(token) and all(key != "Set-Cookie" for key, _ in headers):
            headers.append(("Set-Cookie", self.app.cookie_header(token)))
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(
        self,
        data: object,
        status: int = HTTPStatus.OK,
        headers: Iterable[tuple[str, str]] = (),
    ) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode(), headers=headers)

    def _valid(self, token: str) -> bool:
        return hmac.compare_digest(token.encode(), self.app.config["token"].encode())

    def _check(self) -> bool:
        """Hôte attendu (anti DNS rebinding) puis jeton."""
        self.session_token = None
        hosts = {f"127.0.0.1:{self.app.port}", f"localhost:{self.app.port}"}
        if self.app.lan_address:
            hosts.add(f"{self.app.lan_address}:{self.app.port}")
        if self.headers.get("Host") not in hosts:
            self._json({"error": "Hôte refusé"}, HTTPStatus.FORBIDDEN)
            return False
        url = urlparse(self.path)
        token = parse_qs(url.query).get("token", [""])[0]
        if url.path == "/" and token and self._valid(token):
            cookie = self.app.cookie_header(token)
            self._send(HTTPStatus.SEE_OTHER, headers=[("Location", "/"), ("Set-Cookie", cookie)])
            return False
        try:
            jar = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            jar = SimpleCookie()
        if COOKIE in jar and self._valid(jar[COOKIE].value):
            self.session_token = jar[COOKIE].value
            return True
        log.warning("Accès refusé à %s", self.client_address[0])
        time.sleep(BAD_TOKEN_DELAY)
        self._json({"error": "Accès refusé : ouvrez le lien fourni par l'application"}, 401)
        return False

    def _is_local(self) -> bool:
        return self.client_address[0] == "127.0.0.1"

    def _require_local(self, message: str) -> bool:
        """Refuse (403) une action réservée au PC."""
        if self._is_local():
            return True
        self._json({"error": message}, 403)
        return False

    def _crash(self) -> None:
        log.exception("Erreur sur %s", urlparse(self.path).path)
        self._json({"error": "Erreur interne : consultez le journal"}, 500)

    def _route(self, routes: list[tuple[re.Pattern[str], str]], path: str, *args: Any) -> Any:
        for pattern, name in routes:
            if match := pattern.fullmatch(path):
                return getattr(self, name)(match, *args)
        raise KeyError(path)

    def _dispatch(self, handle: Callable[[], None]) -> None:
        """Une seule correspondance entre exceptions et réponses, pour GET et POST."""
        path = urlparse(self.path).path
        try:
            handle()
        except FetchError as exc:
            log.warning("%s : %s", path, exc)
            self._json({"error": str(exc)}, 400)
        except BadRequest as exc:
            self._json({"error": str(exc)}, 400)
        except (KeyError, FileNotFoundError):
            self._json({"error": "Introuvable"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass  # le navigateur a fermé la connexion
        except (ValueError, TypeError, AttributeError):
            log.warning("Requête invalide", exc_info=True)
            self._json({"error": "Requête invalide"}, 400)
        except Exception:  # noqa: BLE001 - journalisée puis signalée
            self._crash()

    def do_GET(self) -> None:
        if self._check():
            self._dispatch(lambda: self._route(GET_ROUTES, urlparse(self.path).path))

    def _get_static(self, m: re.Match[str]) -> None:
        name, ctype = STATIC[m[0]]
        self._send(200, _static_bytes(name, (WEB / name).stat().st_mtime_ns), ctype)

    def _get_cover(self, m: re.Match[str]) -> None:
        self._send(200, self.app.library.cover(m[1]), "image/jpeg")

    def _get_logs(self, m: re.Match[str]) -> None:
        if not self._is_local():
            self._json({"error": "Le journal se lit depuis le PC"}, 403)
            return
        root = self.app.root
        if m[0] == "/api/logs":
            errors = parse_qs(urlparse(self.path).query).get("errors") == ["1"]
            self._json({"text": logs.tail(root, errors_only=errors),
                        "path": str(logs.log_file(root))})
        else:
            self._send(
                200, logs.tail(root, lines=20000).encode(), "text/plain; charset=utf-8",
                [("Content-Disposition", 'attachment; filename="traduction-webtoon.log"')],
            )

    def _get_state(self, m: re.Match[str]) -> None:
        raw = parse_qs(urlparse(self.path).query).get("since", ["0"])[0]
        since = int(raw) if raw.isdigit() and len(raw) < 12 else 0
        self._json(self.app.state(self._is_local(), since))

    def _get_chapter(self, m: re.Match[str]) -> None:
        self._json({"pages": self.app.library.chapter_pages(m[1], m[2])})

    def _get_image(self, m: re.Match[str]) -> None:
        query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        kind = query.get("k", ["final"])[0]
        if kind not in IMAGE_KINDS:
            self._json({"error": "Image inconnue"}, 400)
            return
        folder = PageDir(self.app.library.page_dir(m[1], m[2], int(m[3])))
        image = folder.original if kind == "original" else folder.final
        info = image.stat()  # FileNotFoundError -> 404
        ctype, extra = "image/png", []
        if not self._is_local():  # téléphone : image allégée s'il la lit
            extra = [("Vary", "Accept")]
            if "image/webp" in self.headers.get("Accept", "") and (light := light_variant(image)):
                image, ctype = light, "image/webp"
                info = image.stat()
        etag = f'"{info.st_mtime_ns:x}-{info.st_size:x}"'
        # Adresse versionnée (?v=) : l'image ne change pas sous cette adresse, le navigateur la garde.
        control = "private, max-age=31536000, immutable" if "v" in query else "private, no-cache"
        headers = [("ETag", etag), ("Cache-Control", control), *extra]
        if self.headers.get("If-None-Match") == etag:
            self._send(304, headers=headers)
            return
        self._send(200, image.read_bytes(), ctype, headers)

    def _get_cbz(self, m: re.Match[str]) -> None:
        lib = self.app.library
        lib.check_chapter(m[1], m[2])
        self._send(
            200, lib.cbz(m[1], m[2]), "application/vnd.comicbook+zip",
            [("Content-Disposition", f'attachment; filename="{m[1]}-{m[2]}.cbz"')],
        )

    def do_POST(self) -> None:
        if not self._check():
            return
        # Un en-tête personnalisé empêche un autre site web d'envoyer des ordres.
        if self.headers.get("X-Traduction-Webtoon") != "1":
            self._json({"error": "Requête refusée"}, 403)
            return
        self._dispatch(self._answer_post)

    def _answer_post(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        if not 0 <= length <= MAX_BODY:
            self._json({"error": "Requête trop grande"}, 413)
            return
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise BadRequest("Le corps doit être un objet JSON")
        path = urlparse(self.path).path
        if PC_ONLY.fullmatch(path) and not self._require_local("Effacer se fait depuis le PC"):
            return
        self.new_cookie = None
        result = self._route(POST_ROUTES, path, data)
        headers = [("Set-Cookie", self.new_cookie)] if self.new_cookie else []
        self._json(result, headers=headers)

    def _post_preview(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        return services.preview(self.app, data)

    def _post_series(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        return services.add_series(self.app, data)

    def _post_series_action(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        services.series_action(self.app, m[1], m[2])
        return {}

    def _post_chapter_action(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        services.chapter_action(self.app, m[1], m[2], m[3])
        return {}

    def _post_page(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        services.correct_page(self.app, m[1], m[2], int(m[3]), data)
        return {}

    def _post_redo(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        services.redo_page(self.app, m[1], m[2], int(m[3]))
        return {}

    def _get_hardware(self, m: re.Match[str]) -> None:
        self._json(self.app.hardware_info())

    def _post_settings(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        if not self._is_local():
            raise FetchError("Les réglages se changent depuis le PC")
        if services.update_settings(self.app, data):
            # Le navigateur du PC garde l'accès avec le nouveau jeton.
            self.new_cookie = self.app.cookie_header(self.app.config["token"])
        return {}

_ID = r"([a-z0-9-]+)"
# Actions qui effacent : jamais depuis le réseau local.
PC_ONLY = re.compile(rf"/api/series/{_ID}/(delete|reset)|/api/chapter/{_ID}/\d{{4}}/(delete|reset)")
GET_ROUTES = [
    (re.compile("|".join(re.escape(path) for path in STATIC)), "_get_static"),
    (re.compile(rf"/cover/{_ID}"), "_get_cover"),
    (re.compile(r"/api/logs|/logs\.txt"), "_get_logs"),
    (re.compile(r"/api/state"), "_get_state"),
    (re.compile(r"/api/hardware"), "_get_hardware"),
    (re.compile(rf"/api/chapter/{_ID}/(\d{{4}})"), "_get_chapter"),
    (re.compile(rf"/img/{_ID}/(\d{{4}})/(\d{{1,3}})"), "_get_image"),
    (re.compile(rf"/cbz/{_ID}/(\d{{4}})"), "_get_cbz"),
]
POST_ROUTES = [
    (re.compile(r"/api/preview"), "_post_preview"),
    (re.compile(r"/api/series"), "_post_series"),
    (re.compile(rf"/api/series/{_ID}/(pause|resume|delete|reset)"), "_post_series_action"),
    (re.compile(rf"/api/chapter/{_ID}/(\d{{4}})/(reset|delete|retry)"), "_post_chapter_action"),
    (re.compile(rf"/api/page/{_ID}/(\d{{4}})/(\d{{1,3}})"), "_post_page"),
    (re.compile(rf"/api/redo/{_ID}/(\d{{4}})/(\d{{1,3}})"), "_post_redo"),
    (re.compile(r"/api/settings"), "_post_settings"),
]
