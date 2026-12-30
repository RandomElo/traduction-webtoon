"""Contrôle de chaque requête d'une page : jamais vers le réseau local."""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

from .. import config, guard_proxy
from ..fetch import check_url
from .capture import _keep

if TYPE_CHECKING:
    from playwright.sync_api import Route

log = logging.getLogger("traduction_webtoon.browser")


MAX_RELAY_BYTES = 60 * 1024 * 1024  # une réponse plus grosse n'est pas relayée à la page
MAX_REDIRECTS = 6  # redirections suivies (et vérifiées une à une) pour une requête de la page
FETCH_TIMEOUT_MS = 30_000  # une requête relayée par le garde



def _guard(route: Route, allow_private: bool, images: dict[str, bytes]) -> None:
    request = route.request
    try:
        if request.resource_type in ("media", "font"):
            return route.abort()
        url = request.url
        for _ in range(MAX_REDIRECTS):
            check_url(url, allow_private)
            response = route.fetch(url=url, max_redirects=0, timeout=FETCH_TIMEOUT_MS)
            location = response.headers.get("location")
            if not (300 <= response.status < 400 and location):
                break
            url = urljoin(url, location)
        else:
            return route.abort()
        body = response.body()
        if len(body) > MAX_RELAY_BYTES:
            log.debug("Réponse trop volumineuse refusée : %s", request.url)
            return route.abort()
        if request.resource_type == "image" and response.status == 200:
            _keep(images, request.url, body)
        route.fulfill(response=response)
    except Exception as exc:  # noqa: BLE001 - adresse refusée, réseau coupé ou page fermée
        log.debug("Requête de la page abandonnée %s : %s", request.url,
                  str(exc).split("\n")[0])
        try:
            route.abort()
        except Exception:  # noqa: BLE001, S110
            pass

@contextlib.contextmanager
def _guard_proxy(allow_private: bool):
    """Proxy de garde pour tout le trafic du navigateur, sauf en mode privé voulu.

    Avec un proxy utilisateur (http), le garde se place devant lui : la vérification reste faite."""
    if allow_private:
        yield None
        return
    upstream = config.https_proxy()
    if upstream and "://" not in upstream:
        upstream = f"http://{upstream}"
    if upstream and not upstream.startswith("http://"):
        log.warning("Proxy non http : le navigateur le joint directement, sans contrôle d'adresse.")
        yield None
        return
    with guard_proxy.running(upstream) as address:
        yield address

def _watch(context: Any, allow_private: bool, images: dict[str, bytes], visible: bool) -> None:
    """Pose les vérifications de chaque requête de la page (et refuse les WebSocket)."""
    if visible:

        def check(route: Route) -> None:
            try:
                check_url(route.request.url, allow_private)
                route.continue_()
            except Exception:  # noqa: BLE001 - adresse refusée
                route.abort()

        context.route("**/*", check)
    else:
        context.route("**/*", lambda route: _guard(route, allow_private, images))
    context.route_web_socket("**/*", lambda socket: socket.close())
