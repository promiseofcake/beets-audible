import json
import logging
from io import BytesIO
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


def test_transient_failures_use_timeout_and_backoff(monkeypatch):
    timeouts = []
    delays = []

    def urlopen(req, *, timeout):
        timeouts.append(timeout)
        if len(timeouts) < 3:
            raise TimeoutError("Request timed out")
        return BytesIO(b"response")

    monkeypatch.setattr(api.request, "urlopen", urlopen)
    monkeypatch.setattr(api, "sleep", delays.append)
    assert api.make_request("https://example.com/resource") == b"response"
    assert timeouts == [api.REQUEST_TIMEOUT] * 3
    assert delays == [2, 4]


@pytest.mark.parametrize(("retry_after", "delay"), [("not a date", 2), ("10", 10), ("9999", api.MAX_RETRY_DELAY)])
def test_rate_limit_delay_is_bounded(monkeypatch, retry_after, delay):
    delays = []

    def urlopen(req, *, timeout):
        if not delays:
            raise HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": retry_after}, None)
        return BytesIO(b"response")

    monkeypatch.setattr(api.request, "urlopen", urlopen)
    monkeypatch.setattr(api, "sleep", delays.append)
    assert api.make_request("https://example.com/resource") == b"response"
    assert delays == [delay]


def test_permanent_http_error_is_not_retried_or_logged_with_query(monkeypatch, caplog):
    delays = []

    def urlopen(req, *, timeout):
        raise HTTPError(req.full_url, 404, "The URL contains key=secret", {}, None)

    monkeypatch.setattr(api.request, "urlopen", urlopen)
    monkeypatch.setattr(api, "sleep", delays.append)
    with caplog.at_level(logging.DEBUG, logger=api.__name__), pytest.raises(HTTPError):
        api.make_request("https://example.com/resource?key=secret")

    assert not delays
    assert "example.com/resource" in caplog.text
    assert "secret" not in caplog.text
