"""Démarrage du navigateur installé sur le PC."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

from .. import config
from .errors import BrowserError

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Playwright

T = TypeVar("T")


log = logging.getLogger("traduction_webtoon.browser")


# Chrome installé d'abord : c'est le navigateur que les sites protégés voient le plus souvent.
def _candidates() -> list[dict[str, str]]:
    if custom := config.browser_path():
        return [{"executable_path": custom}]
    found = [{"channel": "chrome"}, {"channel": "msedge"}, {}]
    for name in ("chromium", "chromium-browser", "microsoft-edge", "google-chrome"):
        if path := shutil.which(name):
            found.append({"executable_path": path})
    return found

# Un navigateur piloté par un robot se signale (bandeau « automatisé ») : on retire ces marques.
# Mesuré sur un site protégé par Cloudflare : ces deux drapeaux suffisent, alors que forcer la langue,
# le fuseau ou masquer navigator.webdriver le fait bloquer. La vérification reste faite par la personne.
ANTI_AUTOMATION_ARGS = ["--disable-blink-features=AutomationControlled"]

IGNORED_DEFAULT_ARGS = ["--enable-automation"]

def _options(guard: str | None = None) -> dict[str, Any]:
    # Le bac à sable protège le PC des pages visitées ; il est impossible sous le compte root.
    sandbox = not (hasattr(os, "geteuid") and os.geteuid() == 0)
    proxy = config.https_proxy()
    options: dict[str, Any] = {
        "chromium_sandbox": sandbox,
        "ignore_default_args": list(IGNORED_DEFAULT_ARGS),
        "args": list(ANTI_AUTOMATION_ARGS),
    }
    if guard:
        # <-loopback> : Chromium n'évite pas le proxy pour localhost, qui est donc refusé aussi.
        options["proxy"] = {"server": guard, "bypass": "<-loopback>"}
    elif proxy:
        options["proxy"] = {"server": proxy, "bypass": "127.0.0.1,localhost"}
    return options

REAL_CHROME_NAMES = (
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge",
)

CDP_WAIT_SECONDS = 20
CDP_TERMINATE_SECONDS = 5

def _real_chrome_path() -> str | None:
    if custom := config.browser_path():
        return shutil.which(custom)
    for name in REAL_CHROME_NAMES:
        if path := shutil.which(name):
            return path
    return None

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])

def _chrome_command(chrome: str, port: int, profile: str, guard: str | None, url: str) -> list[str]:
    """Chrome lancé comme un programme ordinaire : aucun drapeau d'automatisation, que le port CDP local."""
    command = [
        chrome,
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile}",
    ]
    if guard:
        command += [f"--proxy-server={guard}", "--proxy-bypass-list=<-loopback>"]
    elif proxy := config.https_proxy():
        command += [f"--proxy-server={proxy}", "--proxy-bypass-list=127.0.0.1,localhost"]
    command += ["--no-first-run", "--no-default-browser-check", "--window-size=1280,1000", url]
    return command

def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(CDP_TERMINATE_SECONDS)
    except Exception:  # noqa: BLE001 - ne répond pas : on force
        process.kill()
        with contextlib.suppress(Exception):
            process.wait(CDP_TERMINATE_SECONDS)

class _RealChrome:
    """Contexte Playwright relié à un Chrome ordinaire ; `close()` ferme aussi sa fenêtre."""

    def __init__(self, context: Any, browser: Any, process: subprocess.Popen) -> None:
        self._context, self._browser, self.process = context, browser, process

    def __getattr__(self, name: str) -> Any:
        return getattr(self._context, name)

    def close(self) -> None:
        try:
            with contextlib.suppress(Exception):
                self._browser.close()
        finally:
            _stop_process(self.process)

def _launch_real_chrome(playwright: Playwright, url: str, profile: str, guard: str | None):
    """Démarre le Chrome installé sans drapeau d'automatisation puis s'y relie par CDP.

    Retourne (contexte, page, fermeture), ou None s'il n'y a pas de Chrome ou si le démarrage échoue
    (l'appelant retombe alors sur le lancement par Playwright)."""
    chrome = _real_chrome_path()
    if not chrome:
        return None
    port = _free_port()
    try:
        process = subprocess.Popen(
            _chrome_command(chrome, port, profile, guard, url),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        log.debug("Chrome ne démarre pas : %s", exc)
        return None
    browser = None
    try:
        deadline = time.monotonic() + CDP_WAIT_SECONDS
        while browser is None:
            try:
                browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            except Exception as exc:  # pas encore prêt
                if process.poll() is not None or time.monotonic() > deadline:
                    raise
                log.debug("CDP pas prêt : %s", str(exc).split("\n")[0])
                time.sleep(0.5)
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()
    except BaseException as exc:
        log.debug("Connexion à Chrome impossible : %s", str(exc).split("\n")[0])
        if browser is not None:
            with contextlib.suppress(Exception):
                browser.close()
        _stop_process(process)
        if isinstance(exc, Exception):
            return None
        raise
    real = _RealChrome(context, browser, process)
    return real, page, real.close

def _first_browser(start: Callable[..., T], guard: str | None = None) -> T:
    for candidate in _candidates():
        try:
            started = start(**_options(guard), **candidate)
            log.debug("Navigateur démarré : %s", candidate or "Chromium de Playwright")
            return started
        except Exception as exc:  # noqa: BLE001 - on essaie le navigateur suivant
            log.debug("Navigateur %s indisponible : %s", candidate, str(exc).split("\n")[0])
    raise BrowserError(
        "Ce site a besoin d'un navigateur : installez Google Chrome, Microsoft Edge ou Chromium."
    )

def launch(playwright: Playwright) -> Browser:
    return _first_browser(playwright.chromium.launch)
