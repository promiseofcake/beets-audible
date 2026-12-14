from datetime import date
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from beets import config, importer, metadata_plugins
from beets.autotag.distance import Distance
from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.autotag.match import AlbumMatch
from beets.library import Item

from beetsplug import api, audible

PRODUCTS = {
    "products": [
        {"asin": "BOOK", "release_date": "2020-01-01", "content_type": "Product"},
        {"asin": "POD", "release_date": "2020-01-01", "content_type": "Podcast"},
        {"asin": "FUTURE", "release_date": "2999-01-01", "content_type": "Product"},
    ]
}
BOOK = {
    "asin": "BOOK",
    "authors": [{"name": "An Author"}],
    "description": "A book",
    "formatType": "unabridged",
    "image": "https://example.com/cover.jpg",
    "language": "english",
    "narrators": [{"name": "A Narrator"}],
    "publisherName": "Publisher",
    "releaseDate": "2020-01-01",
    "runtimeLengthMin": 1,
    "summary": "A book",
    "title": "Book",
    "region": "us",
}


@pytest.fixture(scope="module")
def _instance():
    # The constructor registers MediaFile fields, which can only happen once per process.
    return audible.Audible()


@pytest.fixture
def plugin(_instance):
    saved = {
        k: _instance.config[k].get()
        for k in ("audnex_update", "exclude_content_types", "goodreads_apikey", "match_chapters")
    }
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


def test_region_switch_retries_configured_asin_in_selected_region(plugin, monkeypatch):
    item = Item(path=b"/Book/chapter2.m4b", album="Book")
    task = importer.ImportTask(None, [], [item])
    session = SimpleNamespace(config={"search_ids": SimpleNamespace(as_str_seq=lambda: ["BOOK"])})
    regions = []

    def get_album_info(asin, region):
        regions.append(region)
        return AlbumInfo(album="Book", album_id=asin, tracks=[TrackInfo(title="Chapter", index=1)])

    monkeypatch.setattr(plugin, "get_album_info", get_album_info)
    monkeypatch.setattr(metadata_plugins, "albums_for_ids", lambda ids: map(plugin.album_for_id, ids))
    monkeypatch.setattr(audible.ui, "input_", lambda prompt: "uk")

    (choice,) = plugin.before_choose_candidate_event(session, task)
    choice.callback(session, task)
    assert task.candidates[0].info.album_id == "BOOK"
    assert item["region"] == "uk"

    plugin.album_for_id("BOOK")
    assert regions == ["uk", plugin.config["region"].get()]


@pytest.mark.parametrize("has_chapters", [True, False])
def test_folder_search_and_local_track_order(plugin, monkeypatch, has_chapters):
    def search(query, region):
        assert query == "Book"
        return PRODUCTS

    def get_audnex(path, region, update_mode):
        if path == "/books/BOOK":
            return {**BOOK, "runtimeLengthMin": 641}
        assert path == "/books/BOOK/chapters"
        if not has_chapters:
            raise HTTPError(path, 404, "Not Found", {}, None)
        return {
            "asin": "BOOK",
            "brandIntroDurationMs": 0,
            "brandOutroDurationMs": 0,
            "runtimeLengthMs": 60_000,
            "runtimeLengthSec": 60,
            "isAccurate": True,
            "chapters": [{"title": "From Audible", "lengthMs": 60_000, "startOffsetMs": 0, "startOffsetSec": 0}],
        }

    monkeypatch.setattr(audible, "search_audible", search)
    monkeypatch.setattr(api, "get_audnex", get_audnex)
    later = Item(path=b"/Book/chapter10.m4b", title="Part", track=1, length=30.0)
    earlier = Item(path=b"/Book/chapter2.m4b", title="Part", track=2, length=30.0)

    (info,) = plugin.candidates([later, earlier], None, None, False)
    assert info.total_duration == "10:41:00"
    # Beets' initial assignment can favor stale embedded track numbers.
    match = AlbumMatch(None, info, {later: info.tracks[0], earlier: info.tracks[1]})
    match.apply_metadata()
    assert (earlier.track, later.track) == (1, 2)
    assert earlier.albumartist == "An Author"
    assert earlier.composers == ["A Narrator"]
    assert earlier.title == "Part"

    (single_file_info,) = plugin.candidates([earlier], "", "", False)
    if has_chapters:
        assert single_file_info.tracks[0].title == "From Audible"
    else:
        assert single_file_info.tracks[0].title == "Part"
        # ID lookups don't know about the files yet, so alignment happens after the initial match.
        monkeypatch.setattr(metadata_plugins, "albums_for_ids", lambda ids: map(plugin.album_for_id, ids))
        task = importer.ImportTask(None, [], [later, earlier])
        task.lookup_candidates(["BOOK"])
        (direct_match,) = task.candidates
        assert direct_match.info.total_duration == "10:41:00"
        assert direct_match.mapping[earlier].index == 1
        assert direct_match.mapping[later].index == 2
        assert not direct_match.extra_items


def test_yaml_candidate_displays_local_runtime_without_writing_it(plugin):
    metadata = {
        "title": "Local Book",
        "releaseDate": date(2020, 1, 1),
        "authors": ["An Author"],
        "narrators": ["A Narrator"],
        "description": "Description",
        "genres": [],
        "publisher": "Publisher",
    }
    first = Item(path=b"/Book/1.m4b", length=3600)
    second = Item(path=b"/Book/2.m4b", length=125)
    info = plugin.get_album_from_yaml_metadata(metadata, [first, second])
    match = AlbumMatch(Distance(), info, {first: info.tracks[0], second: info.tracks[1]})
    fields = config["match"]["album_disambig_fields"]
    previous_fields = fields.get()
    fields.set(["total_duration"])
    try:
        assert match.disambig_string == "1:02:05"
    finally:
        fields.set(previous_fields)
    assert "total_duration" not in info.item_data
    assert "total_duration" not in match.merged_pairs[0][1]


def test_missing_runtime_does_not_hide_audible_candidate(plugin, monkeypatch):
    book = {key: value for key, value in BOOK.items() if key != "runtimeLengthMin"}
    monkeypatch.setattr(api, "get_audnex", lambda path, region, mode: book if path == "/books/BOOK" else {})

    info = plugin.get_album_info("BOOK", "us")
    assert info.total_duration == "unknown runtime"


@pytest.mark.parametrize(
    ("local_title", "audible_title"),
    [("", "Different Book"), ("(unabridged)", "Different Book"), ("Local Book", ""), ("Local Book", "Different Book")],
)
def test_unrelated_search_candidates_keep_original_chapters(plugin, monkeypatch, local_title, audible_title):
    info = AlbumInfo(
        album=audible_title,
        artist="An Author",
        data_source="Audible",
        is_chapter_data_accurate=True,
        tracks=[TrackInfo(title="Audible Chapter", index=1, length=60)],
    )
    monkeypatch.setattr(plugin, "get_albums", lambda query, region: [info])
    items = [Item(path=b"/Book/1.m4b", title="Part 1"), Item(path=b"/Book/2.m4b", title="Part 2")]

    (candidate,) = plugin.candidates(items, "An Author", local_title, False)
    assert [track.title for track in candidate.tracks] == ["Audible Chapter"]

    distance = Distance()
    match = AlbumMatch(distance, candidate, {items[0]: candidate.tracks[0]}, items[1:])
    assert [track.title for track in match.info.tracks] == ["Audible Chapter"]
    assert match.extra_items == [items[1]]
    assert match.distance is distance


@pytest.mark.parametrize("match_chapters", [True, False])
def test_asin_lookup_respects_match_chapters(plugin, monkeypatch, match_chapters):
    plugin.config["match_chapters"] = match_chapters
    info = AlbumInfo(
        album="Book",
        album_id="BOOK",
        artist="An Author",
        data_source="Audible",
        tracks=[TrackInfo(title="Audible Chapter", index=1, length=60)],
    )
    monkeypatch.setattr(plugin, "get_album_info", lambda asin, region: info)
    monkeypatch.setattr(metadata_plugins, "albums_for_ids", lambda ids: map(plugin.album_for_id, ids))
    item = Item(path=b"/Book/1.m4b", title="Local Chapter", length=60)

    task = importer.ImportTask(None, [], [item])
    task.lookup_candidates(["BOOK"])
    (match,) = task.candidates
    assert match.mapping[item].title == ("Audible Chapter" if match_chapters else "Local Chapter")


def test_bad_search_results_do_not_hide_valid_matches(plugin, monkeypatch):
    products = [{"asin": "FIRST"}, {"asin": "BROKEN"}, None, {}, {"asin": "LAST", "release_date": "unknown"}]

    def get_album_info(asin, region):
        if asin == "BROKEN":
            raise KeyError("summary")
        return AlbumInfo(tracks=[], album_id=asin)

    monkeypatch.setattr(audible, "search_audible", lambda query, region: {"products": products})
    monkeypatch.setattr(plugin, "get_album_info", get_album_info)

    assert [album.album_id for album in plugin.get_albums("book", "us")] == ["FIRST", "LAST"]


def test_goodreads_failure_preserves_audible_release_date(plugin, monkeypatch):
    plugin.config["goodreads_apikey"] = "private"
    monkeypatch.setattr(api, "get_audnex", lambda path, region, mode: BOOK if path == "/books/BOOK" else {})

    def unavailable(url):
        assert "key=private" in url
        raise HTTPError(url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(api, "make_request", unavailable)
    info = plugin.get_album_info("BOOK", "us")
    assert (info.original_year, info.original_month, info.original_day) == (2020, 1, 1)


@pytest.mark.parametrize(
    ("item_fields", "audiobook"),
    [({"albumtype": "album"}, False), ({"albumtype": "audiobook"}, True), ({"albumtypes": ["audiobook"]}, True)],
)
def test_write_event_only_modifies_audiobooks(plugin, item_fields, audiobook):
    item = Item(path=b"/audio/test.M4B", **item_fields)
    original = {"mb_trackid": "track", "mb_albumid": "album", "lyrics": "words", "bpm": 120, "comments": "description"}
    tags = original.copy()
    plugin.on_write(item, item.path, tags)
    if audiobook:
        assert all(tags[field] is None for field in ("mb_trackid", "mb_albumid", "lyrics", "bpm"))
        assert tags["itunes_media_type"] == 2
        assert tags["desc"] == "description"
    else:
        assert tags == original


@pytest.mark.parametrize(
    ("item_fields", "audiobook"),
    [({"albumtype": "album"}, False), ({"albumtype": "audiobook"}, True), ({"albumtypes": ["audiobook"]}, True)],
)
def test_import_writes_sidecars_only_for_audiobooks(plugin, tmp_path, item_fields, audiobook):
    item = Item(path=bytes(tmp_path / "audio.m4b"), comments="Description", composers=["Narrator"], **item_fields)
    task = importer.ImportTask(None, [], [item])
    task.imported_items = lambda: [item]

    plugin.on_import_task_files(task, None)

    if audiobook:
        assert (tmp_path / "desc.txt").read_text() == "Description"
        assert (tmp_path / "reader.txt").read_text() == "Narrator"
    else:
        assert not list(tmp_path.iterdir())
