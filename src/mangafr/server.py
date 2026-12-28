"""Petit serveur web local de l'application, protégé par un jeton."""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable, Iterable
from functools import partial
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import browser, logs, progress
from .crawler import Fetcher, find_series
from .fetch import FetchError, check_url
from .jobs import Worker
from .library import Library, write_json
from .models import LANGS, TRANSLATORS, BadRequest, PageDir, require
from .pipeline import edit_page
from .translate import reset_translator_status, translator_status

WEB = Path(__file__).parent / "web"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/archivo.ttf": ("archivo.ttf", "font/ttf"),
}
MAX_BODY = 1024 * 1024
MAX_TEXT_LENGTH = 2000  # une traduction corrigée à la main
TOKEN_BYTES = 32
BAD_TOKEN_DELAY = 0.3  # secondes : freine les essais de jetons
SOCKET_TIMEOUT = 15  # secondes
COOKIE = "mangafr_token"
COOKIE_MAX_AGE = 30 * 24 * 3600  # 30 jours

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
        self.root = root
        self.library = Library(root)
        self.make_fetcher = make_fetcher
        self.worker = Worker(
            self.library, make_fetcher, detector, api_key=lambda: self.config["api_key"]
        )
        self.config_path = root / "config.json"
        self.config: dict[str, Any] = {"token": secrets.token_urlsafe(TOKEN_BYTES), "lan": False, "api_key": ""}
        if self.config_path.is_file():
            self.config.update(json.loads(self.config_path.read_text("utf-8")))
        self.save_config()
        self.server = self._serve("127.0.0.1", port)
        self.port = self.server.server_address[1]
        self.lan_server: ThreadingHTTPServer | None = None
        self.lan_address: str | None = None
        self.set_lan(False)  # le réseau local ne se rallume jamais tout seul

    def save_config(self) -> None:
        write_json(self.config_path, self.config)
        if os.name != "nt":
            self.config_path.chmod(0o600)

    def _serve(self, host: str, port: int) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer((host, port), Handler)
        server.app = self
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def set_lan(self, enabled: bool) -> bool:
        """Active ou coupe l'accès réseau local. Renvoie True si le jeton a changé."""
        rotated = False
        if not enabled and (self.config["lan"] or self.lan_server):
            self.config["token"] = secrets.token_urlsafe(TOKEN_BYTES)  # un jeton volé ne sert plus
            rotated = True
        self.config["lan"] = enabled
        self.save_config()
        if enabled and not self.lan_server and (ip := lan_ip()):
            self.lan_server, self.lan_address = self._serve(ip, self.port), ip
        elif not enabled and self.lan_server:
            server, self.lan_server, self.lan_address = self.lan_server, None, None
            threading.Thread(target=lambda: (server.shutdown(), server.server_close())).start()
        return rotated

    @staticmethod
    def cookie_header(token: str) -> str:
        return f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={COOKIE_MAX_AGE}"

    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?token={self.config['token']}"

    def state(self, local: bool) -> dict[str, Any]:
        claude, ollama = translator_status(self.config["api_key"])
        settings: dict[str, Any] = {
            "claude": claude,
            "ollama": ollama,
            "lan": self.config["lan"],
            "local": local,
        }
        if local and self.lan_address:
            settings["phone_url"] = (
                f"http://{self.lan_address}:{self.port}/?token={self.config['token']}"
            )
        return {
            "series": self.library.list(),
            "settings": settings,
            "captcha": browser.waiting.url,
            "progress": progress.current.snapshot(),
        }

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


CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


class Handler(BaseHTTPRequestHandler):
    server_version = "mangafr"
    new_cookie: str | None = None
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
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Frame-Options", "DENY")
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
            return True
        log.warning("Accès refusé à %s", self.client_address[0])
        time.sleep(BAD_TOKEN_DELAY)
        self._json({"error": "Accès refusé : ouvrez le lien fourni par l'application"}, 401)
        return False

    def _is_local(self) -> bool:
        return self.client_address[0] == "127.0.0.1"

    def _crash(self) -> None:
        log.exception("Erreur sur %s", urlparse(self.path).path)
        self._json({"error": "Erreur interne : consultez le journal"}, 500)

    def _route(self, routes: list[tuple[re.Pattern[str], str]], path: str, *args: Any) -> Any:
        for pattern, name in routes:
            if match := pattern.fullmatch(path):
                return getattr(self, name)(match, *args)
        raise KeyError(path)

    def do_GET(self) -> None:
        if not self._check():
            return
        try:
            self._route(GET_ROUTES, urlparse(self.path).path)
        except (KeyError, FileNotFoundError):
            self._json({"error": "Introuvable"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass  # le navigateur a fermé la connexion
        except Exception:  # noqa: BLE001 - journalisée puis signalée
            self._crash()

    def _get_static(self, m: re.Match[str]) -> None:
        name, ctype = STATIC[m[0]]
        self._send(200, (WEB / name).read_bytes(), ctype)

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
                [("Content-Disposition", 'attachment; filename="mangafr.log"')],
            )

    def _get_state(self, m: re.Match[str]) -> None:
        self._json(self.app.state(self._is_local()))

    def _get_chapter(self, m: re.Match[str]) -> None:
        self._json({"pages": self.app.library.chapter_pages(m[1], m[2])})

    def _get_image(self, m: re.Match[str]) -> None:
        image = PageDir(self.app.library.page_dir(m[1], m[2], int(m[3]))).final
        self._send(200, image.read_bytes(), "image/png")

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
        if self.headers.get("X-Mangafr") != "1":
            self._json({"error": "Requête refusée"}, 403)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= MAX_BODY:
                self._json({"error": "Requête trop grande"}, 413)
                return
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise BadRequest("Le corps doit être un objet JSON")
            self.new_cookie = None
            result = self._route(POST_ROUTES, urlparse(self.path).path, data)
            headers = [("Set-Cookie", self.new_cookie)] if self.new_cookie else []
            self._json(result, headers=headers)
        except FetchError as exc:
            log.warning("%s : %s", urlparse(self.path).path, exc)
            self._json({"error": str(exc)}, 400)
        except BadRequest as exc:
            self._json({"error": str(exc)}, 400)
        except (KeyError, FileNotFoundError):
            self._json({"error": "Introuvable"}, 404)
        except (ValueError, TypeError, AttributeError):
            log.warning("Requête invalide", exc_info=True)
            self._json({"error": "Requête invalide"}, 400)
        except Exception:  # noqa: BLE001 - journalisée puis signalée
            self._crash()

    def _post_preview(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        url = require(data, "url", kind=str)
        progress.current.start(url)
        fetcher = self.app.make_fetcher()
        try:
            title, chapters = find_series(
                fetcher, url, data.get("selector") or None, bool(data.get("browser"))
            )
        except FetchError as exc:
            progress.current.fail(str(exc), exc.status)
            raise
        except Exception:
            progress.current.fail("Erreur interne : consultez le journal")
            raise
        finally:
            fetcher.close()
        progress.current.finish()
        return {"title": title, "chapters": [vars(c) for c in chapters]}

    def _check_series_urls(self, url: str, chapters: list[Any]) -> None:
        """Refuse tout de suite une adresse privée (un contrôle par site, pas par chapitre)."""
        fetcher = self.app.make_fetcher()
        try:
            allow_private = fetcher.allow_private
        finally:
            fetcher.close()
        urls = [url]
        for chapter in chapters:
            if not isinstance(chapter, dict) or not isinstance(chapter.get("url"), str):
                raise BadRequest("Chapitre invalide")
            urls.append(chapter["url"])
        for one_per_site in {urlparse(u).hostname or u: u for u in urls}.values():
            check_url(one_per_site, allow_private)

    def _post_series(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        app, lib = self.app, self.app.library
        if data.get("confirm") is not True:
            raise FetchError("Confirmez que la licence autorise la traduction")
        url = require(data, "url", kind=str)
        title = str(require(data, "title"))
        lang = require(data, "lang", LANGS)
        translator = require(data, "translator", TRANSLATORS)
        chapters = require(data, "chapters", kind=list)
        self._check_series_urls(url, chapters)
        with lib.lock:
            sid = lib.add(url, title, lang, translator, chapters)
            lib.update(
                sid,
                image_selector=str(data.get("image_selector") or "") or None,
                browser=bool(data.get("browser")),
            )
        app.worker.wake.set()
        return {"id": sid}

    def _post_series_action(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        sid, action = m[1], m[2]
        if action == "delete":
            self.app.library.delete(sid)
        else:
            self.app.library.set_paused(sid, action == "pause")
            self.app.worker.wake.set()
        return {}

    def _post_page(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        texts = require(data, "texts", kind=dict)
        folder = self.app.library.page_dir(m[1], m[2], int(m[3]))
        edit_page(folder, texts, MAX_TEXT_LENGTH)
        return {}

    def _post_settings(self, m: re.Match[str], data: dict[str, Any]) -> dict[str, Any]:
        app = self.app
        if not self._is_local():
            raise FetchError("Les réglages se changent depuis le PC")
        if "api_key" in data:
            app.config["api_key"] = str(data["api_key"]).strip()
            reset_translator_status()
            app.save_config()
        if "lan" in data and app.set_lan(bool(data["lan"])):
            # Le navigateur du PC garde l'accès avec le nouveau jeton.
            self.new_cookie = app.cookie_header(app.config["token"])
        return {}


_ID = r"([a-z0-9-]+)"
GET_ROUTES = [
    (re.compile("|".join(re.escape(path) for path in STATIC)), "_get_static"),
    (re.compile(rf"/cover/{_ID}"), "_get_cover"),
    (re.compile(r"/api/logs|/logs\.txt"), "_get_logs"),
    (re.compile(r"/api/state"), "_get_state"),
    (re.compile(rf"/api/chapter/{_ID}/(\d{{4}})"), "_get_chapter"),
    (re.compile(rf"/img/{_ID}/(\d{{4}})/(\d{{1,3}})"), "_get_image"),
    (re.compile(rf"/cbz/{_ID}/(\d{{4}})"), "_get_cbz"),
]
POST_ROUTES = [
    (re.compile(r"/api/preview"), "_post_preview"),
    (re.compile(r"/api/series"), "_post_series"),
    (re.compile(rf"/api/series/{_ID}/(pause|resume|delete)"), "_post_series_action"),
    (re.compile(rf"/api/page/{_ID}/(\d{{4}})/(\d{{1,3}})"), "_post_page"),
    (re.compile(r"/api/settings"), "_post_settings"),
]
