"""The locale a profile keeps for the country of its exit IP."""

import json

import pytest

from chrome_engine.geo import GEO_LOCALE_FILE, exit_ip, remembered_locale


def test_first_locale_is_kept_for_the_country(tmp_path):
    assert remembered_locale(tmp_path, "US", "es-US") == "es-US"
    # Later lookups pick at random again; the profile keeps its first locale.
    assert remembered_locale(tmp_path, "US", "en-US") == "es-US"
    saved = json.loads((tmp_path / GEO_LOCALE_FILE).read_text(encoding="utf-8"))
    assert saved == {"country": "US", "locale": "es-US"}


def test_new_country_replaces_the_locale(tmp_path):
    remembered_locale(tmp_path, "US", "en-US")
    assert remembered_locale(tmp_path, "VN", "vi-VN") == "vi-VN"
    assert remembered_locale(tmp_path, "VN", "en-VN") == "vi-VN"


def test_unknown_country_is_not_remembered(tmp_path):
    assert remembered_locale(tmp_path, None, "en-US") == "en-US"
    assert not (tmp_path / GEO_LOCALE_FILE).exists()


@pytest.mark.parametrize(
    "content",
    ["{broken", "[]", '{"country": "US", "locale": 5}', '{"country": "US", "locale": "x/../y"}'],
)
def test_unusable_file_is_replaced(tmp_path, content):
    (tmp_path / GEO_LOCALE_FILE).write_text(content, encoding="utf-8")
    assert remembered_locale(tmp_path, "US", "en-US") == "en-US"
    assert remembered_locale(tmp_path, "US", "es-US") == "en-US"


@pytest.mark.parametrize("locale", ["en-US", "zh-Hant-TW", "es-419", "fil-PH"])
def test_real_locales_are_reused(tmp_path, locale):
    remembered_locale(tmp_path, "XX", locale)
    assert remembered_locale(tmp_path, "XX", "en-US") == locale


def _fake_services(monkeypatch, answers):
    """requests.get answers from `answers` in order: an exception to raise or an IP."""
    import requests

    asked = []

    class Resp:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    def get(url, **kwargs):
        asked.append(url)
        answer = answers[len(asked) - 1]
        if isinstance(answer, Exception):
            raise answer
        return Resp(answer)

    monkeypatch.setattr(requests, "get", get)
    return asked


def test_a_proxy_that_does_not_answer_fails_after_two_services(monkeypatch):
    import requests
    from camoufox.exceptions import InvalidIP

    asked = _fake_services(monkeypatch, [requests.ReadTimeout()] * 6)
    with pytest.raises(InvalidIP, match="no answer within 15s"):
        exit_ip("http://127.0.0.1:9")
    assert len(asked) == 2


def test_a_service_that_fails_falls_through_to_the_next(monkeypatch):
    import requests

    answers = [requests.ReadTimeout(), requests.ConnectionError(), "not an ip", "203.0.113.7"]
    asked = _fake_services(monkeypatch, answers)
    assert exit_ip("http://127.0.0.1:9") == "203.0.113.7"
    assert len(asked) == 4


def test_same_file_name_as_the_app():
    from src.services.browser import fingerprint

    assert fingerprint.GEO_LOCALE_FILE == GEO_LOCALE_FILE
