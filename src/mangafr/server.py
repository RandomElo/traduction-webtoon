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
from functools import partial
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image

from . import browser, logs
from .crawler import Fetcher, find_series
from .fetch import FetchError
from .jobs import Worker
from .library import Library, write_json
from .models import Page
from .pipeline import render
from .translate import claude_available, ollama_model

WEB = Path(__file__).parent / "web"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/archivo.ttf": ("archivo.ttf", "font/ttf"),
}
MAX_BODY = 1024 * 1024
COOKIE = "mangafr_token"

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
    def __init__(self, root: Path, port: int = 8737, make_fetcher=None, detector="auto"):
        make_fetcher = make_fetcher or partial(Fetcher, profile=root / "browser")
        self.root = root
        self.library = Library(root)
        self.make_fetcher = make_fetcher
        self.worker = Worker(self.library, make_fetcher, detector)
        self.config_path = root / "config.json"
        self.config = {"token": secrets.token_urlsafe(32), "lan": False, "api_key": ""}
        if self.config_path.is_file():
            self.config.update(json.loads(self.config_path.read_text("utf-8")))
        self.save_config()
        if self.config["api_key"]:
            os.environ.setdefault("ANTHROPIC_API_KEY", self.config["api_key"])
        self.server = self._serve("127.0.0.1", port)
        self.port = self.server.server_address[1]
        self.lan_server: ThreadingHTTPServer | None = None
        self.lan_address: str | None = None
        self.set_lan(self.config["lan"])

    def save_config(self) -> None:
        write_json(self.config_path, self.config)
        if os.name != "nt":
            self.config_path.chmod(0o600)

    def _serve(self, host: str, port: int) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer((host, port), Handler)
        server.app = self
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def set_lan(self, enabled: bool) -> None:
        self.config["lan"] = enabled
        self.save_config()
        if enabled and not self.lan_server and (ip := lan_ip()):
            self.lan_server, self.lan_address = self._serve(ip, self.port), ip
        elif not enabled and self.lan_server:
            server, self.lan_server, self.lan_address = self.lan_server, None, None
            threading.Thread(target=lambda: (server.shutdown(), server.server_close())).start()

    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?token={self.config['token']}"

    def state(self, local: bool) -> dict:
        settings = {
            "claude": claude_available(),
            "ollama": ollama_model(),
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
            "captcha": browser.waiting_url,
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


class Handler(BaseHTTPRequestHandler):
    server_version = "mangafr"

    def log_message(self, fmt, *args) -> None:
        # Jamais la ligne de requête : elle peut contenir le jeton.
        log.debug("%s %s %s", self.client_address[0], self.command, urlparse(self.path).path)

    @property
    def app(self) -> App:
        return self.server.app

    def _send(self, status, body: bytes = b"", ctype="application/json", headers=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status=HTTPStatus.OK):
        self._send(status, json.dumps(data, ensure_ascii=False).encode())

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
            cookie = f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000"
            self._send(HTTPStatus.SEE_OTHER, headers=[("Location", "/"), ("Set-Cookie", cookie)])
            return False
        try:
            jar = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            jar = SimpleCookie()
        if COOKIE in jar and self._valid(jar[COOKIE].value):
            return True
        log.warning("Accès refusé à %s", self.client_address[0])
        time.sleep(0.3)  # freine les essais de jetons
        self._json({"error": "Accès refusé : ouvrez le lien fourni par l'application"}, 401)
        return False

    def _is_local(self) -> bool:
        return self.client_address[0] == "127.0.0.1"

    def _crash(self) -> None:
        log.exception("Erreur sur %s", urlparse(self.path).path)
        self._json({"error": "Erreur interne : consultez le journal"}, 500)

    def do_GET(self):
        if not self._check():
            return
        path = urlparse(self.path).path
        lib = self.app.library
        try:
            if path in STATIC:
                name, ctype = STATIC[path]
                self._send(200, (WEB / name).read_bytes(), ctype)
            elif m := re.fullmatch(r"/cover/([a-z0-9-]+)", path):
                self._send(200, lib.cover(m[1]), "image/jpeg")
            elif path in ("/api/logs", "/logs.txt"):
                if not self._is_local():
                    return self._json({"error": "Le journal se lit depuis le PC"}, 403)
                query = parse_qs(urlparse(self.path).query)
                if path == "/api/logs":
                    errors = query.get("errors") == ["1"]
                    self._json({"text": logs.tail(self.app.root, errors_only=errors),
                                "path": str(logs.log_file(self.app.root))})
                else:
                    self._send(
                        200, logs.tail(self.app.root, lines=20000).encode(),
                        "text/plain; charset=utf-8",
                        [("Content-Disposition", 'attachment; filename="mangafr.log"')],
                    )
            elif path == "/api/state":
                self._json(self.app.state(self._is_local()))
            elif m := re.fullmatch(r"/api/chapter/([a-z0-9-]+)/(\d{4})", path):
                pages = []
                for n in lib.pages(*m.groups()):
                    page = Page.load(lib.page_dir(*m.groups(), n) / "page.json")
                    blocks = [
                        {"id": b.id, "source": b.source_text, "text": b.translation}
                        for b in page.blocks
                    ]
                    with Image.open(lib.page_dir(*m.groups(), n) / "final.png") as img:
                        width, height = img.size
                    pages.append({"n": n, "w": width, "h": height, "blocks": blocks})
                self._json({"pages": pages})
            elif m := re.fullmatch(r"/img/([a-z0-9-]+)/(\d{4})/(\d{1,3})", path):
                sid, cid, n = m.groups()
                image = lib.page_dir(sid, cid, int(n)) / "final.png"
                self._send(200, image.read_bytes(), "image/png")
            elif m := re.fullmatch(r"/cbz/([a-z0-9-]+)/(\d{4})", path):
                name = f"{m[1]}-{m[2]}.cbz"
                self._send(
                    200, lib.cbz(*m.groups()), "application/vnd.comicbook+zip",
                    [("Content-Disposition", f'attachment; filename="{name}"')],
                )
            else:
                self._json({"error": "Introuvable"}, 404)
        except (KeyError, FileNotFoundError):
            self._json({"error": "Introuvable"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass  # le navigateur a fermé la connexion
        except Exception:  # noqa: BLE001 - journalisée puis signalée
            self._crash()

    def do_POST(self):
        if not self._check():
            return
        # Un en-tête personnalisé empêche un autre site web d'envoyer des ordres.
        if self.headers.get("X-Mangafr") != "1":
            return self._json({"error": "Requête refusée"}, 403)
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= MAX_BODY:
                return self._json({"error": "Requête trop grande"}, 413)
            data = json.loads(self.rfile.read(length) or b"{}")
            self._json(self._post(urlparse(self.path).path, data))
        except FetchError as exc:
            log.warning("%s : %s", urlparse(self.path).path, exc)
            self._json({"error": str(exc)}, 400)
        except (KeyError, FileNotFoundError):
            self._json({"error": "Introuvable"}, 404)
        except (ValueError, TypeError, AttributeError):
            log.warning("Requête invalide", exc_info=True)
            self._json({"error": "Requête invalide"}, 400)
        except Exception:  # noqa: BLE001 - journalisée puis signalée
            self._crash()

    def _post(self, path: str, data: dict) -> dict:
        app, lib = self.app, self.app.library
        if path == "/api/preview":
            fetcher = app.make_fetcher()
            try:
                title, chapters = find_series(
                    fetcher, data["url"], data.get("selector") or None, bool(data.get("browser"))
                )
            finally:
                fetcher.close()
            return {"title": title, "chapters": [vars(c) for c in chapters]}
        if path == "/api/series":
            if data.get("confirm") is not True:
                raise FetchError("Confirmez que la licence autorise la traduction")
            if data["lang"] not in ("ja", "en", "ko"):
                raise ValueError("lang")
            if data["translator"] not in ("auto", "claude", "ollama", "local", "google"):
                raise ValueError("translator")
            sid = lib.add(
                data["url"], str(data["title"]), data["lang"], data["translator"], data["chapters"]
            )
            lib.update(
                sid,
                image_selector=str(data.get("image_selector") or "") or None,
                browser=bool(data.get("browser")),
            )
            app.worker.wake.set()
            return {"id": sid}
        if m := re.fullmatch(r"/api/series/([a-z0-9-]+)/(pause|resume|delete)", path):
            sid, action = m.groups()
            if action == "delete":
                lib.delete(sid)
                return {}
            series = lib.get(sid)
            series.update(paused=action == "pause", error="")
            if action == "resume":
                for chapter in series["chapters"]:
                    if chapter["status"] == "failed":
                        chapter["status"] = "pending"
            lib.save(series)
            app.worker.wake.set()
            return {}
        if m := re.fullmatch(r"/api/page/([a-z0-9-]+)/(\d{4})/(\d{1,3})", path):
            folder = lib.page_dir(m[1], m[2], int(m[3]))
            page = Page.load(folder / "page.json")
            for block in page.blocks:
                if str(block.id) in data["texts"]:
                    block.translation = str(data["texts"][str(block.id)])[:2000]
                    block.skip = False
            page.save(folder / "page.json")
            render(folder)
            (folder / "clean.png").unlink(missing_ok=True)
            return {}
        if path == "/api/settings":
            if not self._is_local():
                raise FetchError("Les réglages se changent depuis le PC")
            if "api_key" in data:
                app.config["api_key"] = str(data["api_key"]).strip()
                if app.config["api_key"]:
                    os.environ["ANTHROPIC_API_KEY"] = app.config["api_key"]
                else:
                    os.environ.pop("ANTHROPIC_API_KEY", None)
                app.save_config()
            if "lan" in data:
                app.set_lan(bool(data["lan"]))
            return {}
        raise KeyError(path)
