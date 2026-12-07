import pytest

from beetsplug import audible

PRODUCTS = {
    "products": [
        {"asin": "BOOK", "release_date": "2020-01-01", "content_type": "Product"},
        {"asin": "POD", "release_date": "2020-01-01", "content_type": "Podcast"},
        {"asin": "FUTURE", "release_date": "2999-01-01", "content_type": "Product"},
    ]
}


@pytest.fixture(scope="module")
def _instance():
    # The constructor registers MediaFile fields, which can only happen once per process.
    return audible.Audible()


@pytest.fixture
def plugin(_instance):
    saved = {k: _instance.config[k].get() for k in ("audnex_update", "exclude_content_types")}
    yield _instance
    for k, v in saved.items():
        _instance.config[k] = v


def looked_up(plugin, monkeypatch):
    asins = []
    monkeypatch.setattr(audible, "search_audible", lambda q, r: PRODUCTS)
    monkeypatch.setattr(plugin, "get_album_info", lambda asin, region: asins.append(asin) or asin)
    plugin.get_albums("query", "us")
    return asins


def mode_used(plugin, monkeypatch):
    seen = []

    def fake(asin, region, update_mode):
        seen.append(update_mode)
        raise RuntimeError("stop")

    monkeypatch.setattr(audible, "get_book_info", fake)
    plugin.album_for_id("B1")
    return seen


def test_podcasts_excluded_by_default(plugin, monkeypatch):
    assert looked_up(plugin, monkeypatch) == ["BOOK"]


def test_exclusion_can_be_disabled(plugin, monkeypatch):
    plugin.config["exclude_content_types"] = []
    assert looked_up(plugin, monkeypatch) == ["BOOK", "POD"]


def test_audnex_update_defaults_to_never(plugin, monkeypatch):
    assert mode_used(plugin, monkeypatch) == ["never"]


def test_audnex_update_mode_is_passed_through(plugin, monkeypatch):
    plugin.config["audnex_update"] = "fallback"
    assert mode_used(plugin, monkeypatch) == ["fallback"]
