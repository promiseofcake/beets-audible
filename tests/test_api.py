import json
from urllib.error import HTTPError

import pytest

from beetsplug import api


@pytest.fixture
def requests(monkeypatch):
    """Records requested URLs; URLs matching any predicate in ``fail`` raise HTTP 500."""
    calls = []
    fail = []

    def fake_make_request(url):
        calls.append(url)
        if any(f(url) for f in fail):
            raise HTTPError(url, 500, "Internal Server Error", {}, None)
        return json.dumps({"url": url}).encode()

    monkeypatch.setattr(api, "make_request", fake_make_request)
    return calls, fail


def test_audnex_url_without_update():
    assert api.audnex_url("/books/B1", "uk", update=False) == "https://api.audnex.us/books/B1?region=uk"


def test_audnex_url_with_update():
    assert api.audnex_url("/books/B1", "us", update=True) == "https://api.audnex.us/books/B1?region=us&update=1"


def test_never_uses_cached_data(requests):
    calls, _ = requests
    api.get_audnex("/books/B1", "us", "never")
    assert calls == ["https://api.audnex.us/books/B1?region=us"]


def test_never_does_not_retry_with_update(requests):
    calls, fail = requests
    fail.append(lambda url: True)
    with pytest.raises(HTTPError):
        api.get_audnex("/books/B1", "us", "never")
    assert len(calls) == 1


def test_always_forces_update(requests):
    calls, _ = requests
    api.get_audnex("/books/B1", "us", "always")
    assert calls == ["https://api.audnex.us/books/B1?region=us&update=1"]


def test_fallback_uses_cache_when_it_works(requests):
    calls, _ = requests
    api.get_audnex("/books/B1", "us", "fallback")
    assert calls == ["https://api.audnex.us/books/B1?region=us"]


def test_fallback_refreshes_when_cache_fails(requests):
    calls, fail = requests
    fail.append(lambda url: "update=1" not in url)
    result = api.get_audnex("/books/B1", "us", "fallback")
    assert calls == [
        "https://api.audnex.us/books/B1?region=us",
        "https://api.audnex.us/books/B1?region=us&update=1",
    ]
    assert result["url"].endswith("update=1")


def test_invalid_mode_rejected(requests):
    with pytest.raises(ValueError, match="audnex update mode"):
        api.get_audnex("/books/B1", "us", "sometimes")
