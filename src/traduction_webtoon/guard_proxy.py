"""Petit proxy local qui garde le navigateur hors du réseau local.

Chromium lui confie toutes ses connexions : chaque nom est résolu une seule fois ici, refusé
s'il pointe vers une adresse non publique (DNS rebinding compris), puis la connexion est faite
vers l'adresse vérifiée. Si l'utilisateur a un proxy (HTTPS_PROXY), la connexion passe par lui
avec un tunnel CONNECT vers cette même adresse : il ne résout donc jamais le nom lui-même.
Seulement la bibliothèque standard.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import select
import socket
import socketserver
import threading
from collections.abc import Iterator
from urllib.parse import SplitResult, unquote, urlsplit

from .fetch import FetchError, resolve_public

log = logging.getLogger(__name__)

MAX_CONNECTIONS = 64
MAX_HEAD = 64 * 1024
IDLE_SECONDS = 60
DROPPED = (b"proxy-connection", b"connection", b"keep-alive")


class _Handler(socketserver.BaseRequestHandler):
    server: _Server

    def handle(self) -> None:
        if not self.server.slots.acquire(blocking=False):
            return self._reply(b"503 Service Unavailable")
        try:
            self.request.settimeout(IDLE_SECONDS)
            self._serve()
        except (OSError, ValueError):
            pass
        finally:
            self.server.slots.release()

    def _reply(self, status: bytes) -> None:
        with contextlib.suppress(OSError):
            self.request.sendall(b"HTTP/1.1 " + status + b"\r\nConnection: close\r\n\r\n")

    def _serve(self) -> None:
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.request.recv(8192)
            if not chunk or len(head) > MAX_HEAD:
                return
            head += chunk
        head, _, rest = head.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        method, target, version = lines[0].decode("latin-1").split(" ", 2)
        if method == "CONNECT":
            host, _, port = target.rpartition(":")
            first = b""
        else:
            parts = urlsplit(target)
            if parts.scheme != "http" or not parts.hostname:
                return self._reply(b"400 Bad Request")
            host, port = parts.hostname, str(parts.port or 80)
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            kept = [x for x in lines[1:] if x.split(b":")[0].strip().lower() not in DROPPED]
            first = b"\r\n".join(
                [f"{method} {path} {version}".encode("latin-1"), *kept, b"Connection: close"]
            ) + b"\r\n\r\n" + rest
        try:
            address = resolve_public(host.strip("[]"), int(port))
            upstream = self._connect(address, int(port))
        except FetchError as exc:
            log.warning("Connexion du navigateur refusée vers %s : %s", host, exc)
            return self._reply(b"403 Forbidden")
        except OSError:
            return self._reply(b"502 Bad Gateway")
        with upstream:
            if method == "CONNECT":
                self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                upstream.sendall(first)
            self._pipe(upstream)

    def _connect(self, address: str, port: int) -> socket.socket:
        """Connexion à l'adresse vérifiée, directe ou à travers le proxy de l'utilisateur."""
        parent = self.server.upstream
        if parent is None:
            return socket.create_connection((address, port), timeout=10)
        target = f"[{address}]:{port}" if ":" in address else f"{address}:{port}"
        request = [f"CONNECT {target} HTTP/1.1", f"Host: {target}"]
        if parent.username:
            secret = f"{unquote(parent.username)}:{unquote(parent.password or '')}".encode()
            request.append(f"Proxy-Authorization: Basic {base64.b64encode(secret).decode()}")
        sock = socket.create_connection((parent.hostname, parent.port or 80), timeout=10)
        try:
            sock.sendall(("\r\n".join(request) + "\r\n\r\n").encode("latin-1"))
            answer = b""
            while b"\r\n\r\n" not in answer:  # rien d'autre n'arrive avant qu'on parle
                chunk = sock.recv(4096)
                if not chunk or len(answer) > MAX_HEAD:
                    raise OSError("réponse du proxy incomplète")
                answer += chunk
            if answer.split(b" ", 2)[1:2] != [b"200"]:
                raise OSError(f"le proxy refuse la connexion : {answer.splitlines()[0]!r}")
        except BaseException:
            sock.close()
            raise
        return sock

    def _pipe(self, upstream: socket.socket) -> None:
        pair = {self.request: upstream, upstream: self.request}
        while True:
            ready, _, _ = select.select(list(pair), [], [], IDLE_SECONDS)
            if not ready:
                return
            for source in ready:
                data = source.recv(65536)
                if not data:
                    return
                pair[source].sendall(data)


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, upstream: SplitResult | None = None) -> None:
        self.upstream = upstream
        super().__init__(("127.0.0.1", 0), _Handler)
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)


@contextlib.contextmanager
def running(upstream: str | None = None) -> Iterator[str]:
    """Démarre le proxy le temps du bloc et donne son adresse (http://127.0.0.1:port).

    `upstream` : proxy de l'utilisateur (http://[nom:mot-de-passe@]hôte:port)."""
    server = _Server(urlsplit(upstream) if upstream else None)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
