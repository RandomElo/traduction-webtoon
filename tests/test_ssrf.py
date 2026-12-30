"""Garde contre le DNS rebinding : résolution unique, connexion à l'adresse vérifiée."""

import socket
import threading
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from traduction_webtoon import fetch, guard_proxy
from traduction_webtoon.fetch import FetchError

PUBLIC = "93.184.215.14"


def answer(address):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]


def test_rebinding_is_refused_before_connecting(monkeypatch):
    replies = iter([PUBLIC, "127.0.0.1"])  # public au contrôle, local à la connexion
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: answer(next(replies)))
    connected = []
    monkeypatch.setattr(
        fetch.httpx.HTTPTransport, "handle_request", lambda self, req: connected.append(req)
    )
    with pytest.raises(fetch.FetchError, match="privée"):
        fetch.load_page("http://rebind.example/")
    assert not connected


def test_transport_connects_to_checked_address(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: answer(PUBLIC))
    seen = []
    monkeypatch.setattr(
        fetch.httpx.HTTPTransport, "handle_request", lambda self, req: seen.append(req)
    )
    request = fetch.httpx.Request("GET", "https://site.example/a.png")
    fetch.PinnedTransport().handle_request(request)
    assert seen[0].url.host == PUBLIC
    assert seen[0].headers["host"] == "site.example"
    assert seen[0].extensions["sni_hostname"] == "site.example"


@pytest.mark.parametrize("proxy", [None, "http://proxy.example:3128"])
def test_resolution_failure_is_refused(monkeypatch, proxy):
    def fail(*args, **kwargs):
        raise socket.gaierror("introuvable")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    if proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy)
    with pytest.raises(fetch.FetchError, match="introuvable"):
        fetch.check_url("https://nowhere.example/")


class Hello(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@pytest.fixture
def local_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Hello))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()


def talk(proxy: str, payload: bytes) -> bytes:
    host, port = proxy.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as conn:
        conn.sendall(payload)
        data = b""
        while chunk := conn.recv(4096):
            data += chunk
    return data


def test_guard_proxy_refuses_loopback(local_server):
    with guard_proxy.running() as proxy:
        get = f"GET http://127.0.0.1:{local_server}/ HTTP/1.1\r\nHost: x\r\n\r\n".encode()
        assert b"403" in talk(proxy, get).split(b"\r\n")[0]
        connect = f"CONNECT localhost:{local_server} HTTP/1.1\r\n\r\n".encode()
        assert b"403" in talk(proxy, connect).split(b"\r\n")[0]


def test_guard_proxy_forwards_when_validation_allows(monkeypatch, local_server):
    monkeypatch.setattr(guard_proxy, "resolve_public", lambda host, port=None: "127.0.0.1")
    with guard_proxy.running() as proxy:
        get = f"GET http://allowed.example:{local_server}/ HTTP/1.1\r\nHost: x\r\n\r\n".encode()
        assert talk(proxy, get).endswith(b"ok")


def test_redirect_without_destination_is_a_clear_refusal():
    transport = httpx.MockTransport(lambda request: httpx.Response(302))
    with httpx.Client(transport=transport) as client, pytest.raises(FetchError, match="sans destination"):
        fetch.http_get(client, "https://example.org/a", True)


def test_behind_a_user_proxy_the_tunnel_targets_the_checked_address(monkeypatch):
    received = []
    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen()

    def proxy():
        conn, _ = upstream.accept()
        with conn:
            received.append(conn.recv(4096))
            conn.sendall(b"HTTP/1.1 200 ok\r\n\r\n")
            received.append(conn.recv(4096))

    thread = threading.Thread(target=proxy, daemon=True)
    thread.start()
    real = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda host, *a, **k: answer(PUBLIC) if host == "site.test" else real(host, *a, **k))
    with guard_proxy.running(f"http://u:p@127.0.0.1:{upstream.getsockname()[1]}") as address, \
            socket.create_connection(("127.0.0.1", int(address.rsplit(":", 1)[1]))) as client:
        client.sendall(b"CONNECT site.test:443 HTTP/1.1\r\n\r\n")
        assert b"200" in client.recv(100)
        client.sendall(b"bonjour")
        thread.join(5)
    upstream.close()
    assert received[0].startswith(f"CONNECT {PUBLIC}:443 ".encode())
    assert b"Proxy-Authorization: Basic dTpw" in received[0] and received[1] == b"bonjour"
