import logging

from traduction_webtoon import logs


def test_secrets_are_masked_and_errors_filtered(tmp_path):
    logs.setup(tmp_path)
    log = logging.getLogger("traduction_webtoon.test")
    log.info("lien http://192.168.1.2:8737/?token=SECRET1&x=1 et sk-ant-api03-SECRET2")
    log.debug("Cookie: traduction_webtoon_token=SECRET3")
    try:
        raise ValueError("boum api_key=SECRET4")
    except ValueError:
        log.exception("raté")
    text = logs.tail(tmp_path)
    assert "SECRET" not in text and "token=***" in text and "x=1" in text
    errors = logs.tail(tmp_path, errors_only=True)
    assert "raté" in errors and "ValueError" in errors and "lien" not in errors
    logs.setup(None)
