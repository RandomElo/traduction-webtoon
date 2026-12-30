"""L'interface ouverte dans un vrai navigateur : chaque écran s'affiche sans erreur JavaScript."""

import pytest
from test_app import app  # noqa: F401 - fixture

pytestmark = pytest.mark.browser


def test_every_screen_loads_without_a_script_or_policy_error(app):  # noqa: F811
    api = pytest.importorskip("playwright.sync_api")
    from traduction_webtoon.browser import BrowserError, launch

    with api.sync_playwright() as playwright:
        try:
            browser = launch(playwright)
        except BrowserError as exc:
            pytest.skip(f"aucun navigateur : {exc}")
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda message: message.type == "error" and errors.append(message.text))
        page.goto(app.local_url())
        for route, title in (("#/add", "Ajouter"), ("#/settings", "Réglages"), ("#/", "Biblio")):
            page.goto(f"http://127.0.0.1:{app.port}/{route}")
            page.wait_for_selector(f"h1:has-text('{title}')")
        page.wait_for_load_state("networkidle")
        browser.close()
    assert errors == []
