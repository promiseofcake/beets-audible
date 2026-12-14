import datetime
import os
import pathlib
import re
from contextlib import suppress
from contextvars import ContextVar
from http.client import HTTPException
from tempfile import NamedTemporaryFile
from xml.etree.ElementTree import ParseError

import mediafile
import yaml
from beets import importer, ui, util
from beets.autotag.distance import distance
from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.metadata_plugins import MetadataSourcePlugin
from beets.util import PromptChoice, get_most_common_tags
from beets.util.color import colorize
from beets.util.units import human_seconds_short
from natsort import os_sorted

from .api import (
    AUDIBLE_REGIONS,
    AUDNEX_UPDATE_MODES,
    get_audible_album_region,
    get_audible_album_url,
    get_book_info,
    make_request,
    search_audible,
)
from .goodreads import get_original_date

lookup_region: ContextVar[str | None] = ContextVar("audible_lookup_region", default=None)


class LocalTrackInfo(TrackInfo):
    """A track whose title, length and order come from the imported files."""


class AudiobookAlbumInfo(AlbumInfo):
    """Audiobook candidate with a display-only runtime."""

    IGNORED_FIELDS = AlbumInfo.IGNORED_FIELDS | {"total_duration"}


class AsinAlbumInfo(AudiobookAlbumInfo):
    """An ASIN lookup that did not have local files available for chapter alignment."""


class Audible(MetadataSourcePlugin):
    data_source = "Audible"

    def __init__(self):
        super().__init__()

        self.config.add(
            {
                "fetch_art": True,
                "match_chapters": True,
                "data_source_mismatch_penalty": 0.0,
                "write_description_file": True,
                "write_reader_file": True,
                "include_narrator_in_artists": True,
                "keep_series_reference_in_title": True,
                "keep_series_reference_in_subtitle": True,
                "goodreads_apikey": None,
                "region": "us",
                "audnex_update": "never",
                "exclude_content_types": ["Podcast"],
            }
        )
        self.config["goodreads_apikey"].redact = True
        # Check that a 'region' value in the config is one of the provided choices
        self.config["region"].as_choice(AUDIBLE_REGIONS)
        self.config["audnex_update"].as_choice(AUDNEX_UPDATE_MODES)
        # Mapping of asin to cover art urls
        self.cover_art_urls = {}
        # stores paths of downloaded cover art to be used during import
        self.cover_art = {}

        self.register_listener("write", self.on_write)
        self.register_listener("import_task_files", self.on_import_task_files)
        self.register_listener("album_matched", self.on_album_matched)
        self.register_listener("before_choose_candidate", self.before_choose_candidate_event)

        if self.config["fetch_art"]:
            self.import_stages = [self.fetch_art]

        # see the following:
        # Beet's internal mapping to tags: https://github.com/beetbox/mediafile/blob/master/mediafile.py
        # Mp3tag's mapping: https://docs.mp3tag.de/mapping/
        # Tag Mapping from the Hydrogenaudio Knowledgebase: https://wiki.hydrogenaud.io/index.php?title=Tag_Mapping
        # List of M4b tags: https://mutagen.readthedocs.io/en/latest/api/mp4.html
        album_sort = mediafile.MediaField(
            mediafile.MP3StorageStyle("TSOA"),
            mediafile.MP4StorageStyle("soal"),
            mediafile.StorageStyle("TSOA"),
            mediafile.ASFStorageStyle("WM/AlbumSortOrder"),
        )
        self.add_media_field("album_sort", album_sort)
        desc = mediafile.MediaField(mediafile.MP4StorageStyle("desc"))
        self.add_media_field("desc", desc)
        itunes_media_type = mediafile.MediaField(
            mediafile.MP4StorageStyle("stik", as_type=int),
        )
        self.add_media_field("itunes_media_type", itunes_media_type)
        show_movement = mediafile.MediaField(
            mediafile.MP4StorageStyle("shwm", as_type=int),
        )
        self.add_media_field("show_movement", show_movement)

        series_name = mediafile.MediaField(
            mediafile.MP3StorageStyle("MVNM"),
            mediafile.MP3DescStorageStyle("SERIES"),
            mediafile.MP4StorageStyle("\xa9mvn"),
            mediafile.MP4StorageStyle("----:com.apple.iTunes:SERIES"),
            mediafile.StorageStyle("MVNM"),
        )
        self.add_media_field("series_name", series_name)
        series_position = mediafile.MediaField(
            mediafile.MP3StorageStyle("MVIN"),
            mediafile.MP3DescStorageStyle("SERIES-PART"),
            # Using the "mvi" tag for M4b wouldn't work when the value can't be converted to an integer
            # For instance, an m4b containing multiple books has series position "1-3"
            # Trying to do so would cause an exception, hence why this is commented out here
            # and handled below separately
            # mediafile.MP4StorageStyle('\xa9mvi'),
            mediafile.MP4StorageStyle("----:com.apple.iTunes:SERIES-PART"),
            mediafile.StorageStyle("MVIN"),
        )
        self.add_media_field("series_position", series_position)
        mvi = mediafile.MediaField(
            mediafile.MP4StorageStyle("\xa9mvi", as_type=int),
        )
        self.add_media_field("mvi", mvi)

        album_url = mediafile.MediaField(
            # disable reading / writing of WOAF for mp3, see https://github.com/Neurrone/beets-audible/issues/71
            # mediafile.MP3StorageStyle("WOAF"),
            mediafile.MP4StorageStyle("----:com.apple.iTunes:WWWAUDIOFILE"),
            mediafile.StorageStyle("WOAF"),
            mediafile.ASFStorageStyle("WM/AudioFileURL"),
        )
        self.add_media_field("album_url", album_url)

        region = mediafile.MediaField()
        self.add_media_field("region", region)

    def candidates(self, items, artist, album, va_likely) -> list[AlbumInfo]:
        """Returns a list of AlbumInfo objects for Audible search results
        matching an album and artist (if not various).
        """
        folder_path = pathlib.Path(os.fsdecode(items[0].path)).parent
        yml_metadata_file_path = folder_path / "metadata.yml"
        if yml_metadata_file_path.is_file():
            self._log.debug("Reading data from metadata.yml")
            try:
                with open(str(yml_metadata_file_path)) as f:
                    data = yaml.load(f, Loader=yaml.SafeLoader)
                    return [self.get_album_from_yaml_metadata(data, items)]
            except Exception:
                self._log.error("Error while reading data from metadata.yml", exc_info=True)
                return []

        search_title = (album or "").strip()
        if not search_title and not artist:
            folder_name = folder_path.name
            self._log.warning(
                f"Files missing album and artist tags. Attempting query based on folder name {folder_name}"
            )
            search_title = folder_name
            query = search_title
        else:
            query = search_title if va_likely and search_title else f"{search_title} {artist or ''}".strip()

        # Strip medium information from query, Things like "CD1" and "disk 1"
        # can also negate an otherwise positive result.
        query = re.sub(r"(?i)\b(CD|disc)\s*\d+", "", query)
        # Strip "(unabridged)" or "(abridged)"
        abridged_indicator = r"(?i)\((unabridged|abridged)\)"
        query = re.sub(abridged_indicator, "", query)

        # The book level region has a higher priority than the config level.
        region = get_item_region(items[0])
        if region is None:
            region = self.config["region"].get()

        self._log.debug(f"Searching Audible for {query} in the '{region}' region")
        albums = self.get_albums(query, region)
        for a in albums:
            is_chapter_data_accurate = a.is_chapter_data_accurate
            punctuation = r"[^\w\s\d]"
            # normalize by removing punctuation, converting to lowercase,
            # as well as changing multiple consecutive spaces in the string to a single space
            normalized_book_title = re.sub(punctuation, "", a.album.strip().lower())
            normalized_book_title = " ".join(normalized_book_title.split())
            normalized_album_name = re.sub(abridged_indicator, "", search_title.strip().lower())
            normalized_album_name = re.sub(punctuation, "", normalized_album_name)

            normalized_album_name = " ".join(normalized_album_name.split())
            self._log.debug(f"Matching album name {normalized_album_name} with book title {normalized_book_title}")
            # account for different length strings
            is_likely_match = bool(normalized_album_name and normalized_book_title) and (
                normalized_album_name in normalized_book_title or normalized_book_title in normalized_album_name
            )
            is_chapterized = len(a.tracks) == len(items)
            # matching doesn't work well if the number of files in the album doesn't match the number of chapters
            # As a workaround, return the same number of tracks as the number of files.
            # This white lie is a workaround but works extraordinarily well
            if (
                self.config["match_chapters"]
                and is_likely_match
                and is_chapterized
                and not isinstance(a.tracks[0], LocalTrackInfo)
                and not is_chapter_data_accurate
            ):
                # Logging this for now because this situation
                # is technically possible (based on the API) but unsure how often it happens
                self._log.warning(f"Chapter data for {a.album} could be inaccurate.")

            chapter_count_from_audible = self.maybe_align_tracks_with_items(a, items, is_likely_match=is_likely_match)
            if chapter_count_from_audible is not None:
                self._log.debug(
                    f"Attempting to match book: album {album} with {len(items)} files"
                    f" to book {a.album} with {chapter_count_from_audible} chapters."
                )
        return albums

    def maybe_align_tracks_with_items(self, album_info, items, *, is_likely_match=True) -> int | None:
        """Override chapter data from Audible with the current file list when needed."""
        if not items or not album_info.tracks:
            return None

        first_track = album_info.tracks[0]
        is_chapterized = len(album_info.tracks) == len(items)
        if isinstance(first_track, LocalTrackInfo):
            # An untitled template stands in for missing chapters until the files are known.
            if is_chapterized and first_track.title is not None:
                return None
        elif not is_likely_match or (self.config["match_chapters"] and is_chapterized):
            return None

        chapter_count_from_audible = len(album_info.tracks)

        common_track_attributes = dict(first_track)
        del common_track_attributes["index"]
        del common_track_attributes["length"]
        del common_track_attributes["title"]

        # Ignore existing track numbers, and instead sort based on file path
        # Use natural sorting instead of lexigraphical to avoid this order:
        # chapter 1, 10, 12, ..., 19, 2, etc
        # This does work correctly when the album has multiple disks
        album_info.tracks = [
            LocalTrackInfo(**common_track_attributes, title=item.title, length=item.length, index=i + 1)
            for i, item in enumerate(sort_items_by_path(items))
        ]
        return chapter_count_from_audible

    def get_album_from_yaml_metadata(self, data, items) -> AlbumInfo:
        """Returns an `AlbumInfo` object by populating it with details from metadata.yml"""
        title = data["title"]
        subtitle = data.get("subtitle")
        release_date = data["releaseDate"]
        series_name = data.get("series")
        series_position = data.get("seriesPosition")
        content_group_description = None
        if series_name:
            if series_position:
                album_sort = f"{series_name} {series_position} - {title}"
                content_group_description = f"{series_name}, Book #{series_position}"
            else:
                album_sort = f"{series_name} - {title}"
        elif subtitle:
            album_sort = f"{title} - {subtitle}"
        else:
            album_sort = title

        authors = ", ".join(data["authors"])
        narrators = ", ".join(data["narrators"])
        authors_and_narrators = ", ".join([authors, narrators])
        artists = authors_and_narrators if self.config["include_narrator_in_artists"] else authors

        description = data["description"]
        genres = data["genres"]

        common_attributes = {
            "artist_id": None,
            "album_sort": album_sort,
            "grouping": content_group_description,
            "genres": genres,
            "series_name": series_name,
            "series_position": series_position,
            "comments": description,
            "data_source": "YAML",
            "subtitle": subtitle,
            "album_url": None,
            "region": None,
        }
        track_attributes = {**common_attributes, "composers": data["narrators"]}

        # populate tracks by using some of the info from the files being imported
        tracks = [
            LocalTrackInfo(
                **track_attributes,
                track_id=None,
                artist=artists,
                index=i + 1,
                length=item.length,
                title=item.title,
                medium=1,
            )
            for i, item in enumerate(sort_items_by_path(items))
        ]

        year = release_date.year
        month = release_date.month
        day = release_date.day
        language = data.get("language", "English")
        publisher = data["publisher"]

        return AudiobookAlbumInfo(
            tracks=tracks,
            album=title,
            album_id=None,
            albumtype="audiobook",
            mediums=1,
            artist=authors,
            year=year,
            month=month,
            day=day,
            original_year=year,
            original_month=month,
            original_day=day,
            language=language,
            label=publisher,
            total_duration=format_runtime(sum(track.length or 0 for track in tracks)),
            **common_attributes,
        )

    def album_for_id(self, album_id) -> AlbumInfo | None:
        """
        Fetches book info by its asin and returns an AlbumInfo object
        or None if the book was not found.
        """
        asin = album_id
        self._log.debug(f"Searching for book {asin}")
        try:
            info = self.get_album_info(asin, lookup_region.get() or self.config["region"].get())
            return AsinAlbumInfo(**info)
        except Exception:
            # TODO: handle errors properly and distinguish between general errors and 404s
            self._log.debug(f"Exception while getting book {asin}", exc_info=True)
            return None

    def get_albums(self, query, region) -> list[AlbumInfo]:
        """Returns a list of AlbumInfo objects for an Audible search query."""

        try:
            products = search_audible(query, region)["products"]
            if not isinstance(products, list):
                raise ValueError("Audible search response has no product list")
        except Exception:
            self._log.warning("Could not connect to Audible API while searching for {0!r}", query, exc_info=True)
            return []

        today = datetime.date.today()
        excluded_types = self.config["exclude_content_types"].as_str_seq()
        albums = []
        for product in products:
            if not isinstance(product, dict) or not isinstance(asin := product.get("asin"), str) or not asin:
                self._log.debug("Skipping Audible search result without an ASIN")
                continue
            if product.get("content_type") in excluded_types:
                self._log.debug("Skipping excluded Audible content type for {}", asin)
                continue
            release_date = product.get("release_date")
            if isinstance(release_date, str):
                with suppress(ValueError):
                    if datetime.date.fromisoformat(release_date[:10]) > today:
                        self._log.debug("Skipping unreleased Audible product {}", asin)
                        continue
            try:
                albums.append(self.get_album_info(asin, region))
            except (OSError, HTTPException, AttributeError, KeyError, TypeError, ValueError):
                self._log.debug("Error while fetching book {} from Audnex", asin, exc_info=True)
        return albums

    def get_album_info(self, asin, region) -> AlbumInfo:
        """Returns an AlbumInfo object for a book given its asin."""

        (book, chapters) = get_book_info(asin, region, self.config["audnex_update"].as_choice(AUDNEX_UPDATE_MODES))

        title = book.title
        subtitle = book.subtitle

        release_date = book.release_date
        series = book.series

        if series:
            series_name = series.name
            series_position = series.position

            title_cruft = f", Book {series_position}"
            if not self.config["keep_series_reference_in_title"] and title.endswith(title_cruft):
                # check if ', Book X' is in title, remove it
                self._log.debug(f"Title contains '{title_cruft}'. Removing it.")
                title = title.removesuffix(title_cruft)

            if series_position:
                album_sort = f"{series_name} {series_position} - {title}"
                content_group_description = f"{series_name}, Book #{series_position}"
            else:
                album_sort = f"{series_name} - {title}"
                content_group_description = None

            # clean up subtitle
            if (
                not self.config["keep_series_reference_in_subtitle"]
                and subtitle
                and series_name.lower() in subtitle.lower()
                and "book" in subtitle.lower()
            ):
                # subtitle contains both the series name and the word "book"
                # so it is likely just "Series, Book X" or "Book X in Series"
                # don't include subtitle
                subtitle = None
                self._log.debug(f"Subtitle of '{subtitle}' is mostly just the series name. Removing it.")

        elif subtitle:
            album_sort = f"{title} - {subtitle}"
        else:
            album_sort = title

        if not series:
            series_name = None
            series_position = None
            content_group_description = None

        authors = ", ".join([a.name for a in book.authors])
        narrators = ", ".join([n.name for n in book.narrators])
        authors_and_narrators = ", ".join([authors, narrators])
        artists = authors_and_narrators if self.config["include_narrator_in_artists"] else authors

        description = book.summary_markdown
        cover_url = book.image_url
        genres = [g.name for g in book.genres]

        album_url = get_audible_album_url(asin, book.region)
        region = book.region

        common_attributes = {
            "artist_id": None,
            "asin": asin,
            "album_sort": album_sort,
            "grouping": content_group_description,
            "genres": genres,
            "series_name": series_name,
            "series_position": series_position,
            "comments": description,
            "data_source": self.data_source,
            "subtitle": subtitle,
            "catalognum": asin,
            "album_url": album_url,
            "region": region,
        }
        track_attributes = {**common_attributes, "composers": [n.name for n in book.narrators]}

        tracks = [
            TrackInfo(
                track_id=None,
                index=i + 1,
                title=c.title,
                medium=1,
                artist=artists,
                length=c.length_ms / 1000,
                **track_attributes,
            )
            for i, c in enumerate(chapters.chapters if chapters else [])
        ]
        if not tracks:
            # Beets needs at least one track to score the initial candidate.
            # The file list supplies the real tracks once the items are known.
            tracks = [LocalTrackInfo(track_id=None, index=1, medium=1, artist=artists, **track_attributes)]
        is_chapter_data_accurate = bool(chapters and chapters.chapters and chapters.is_accurate)
        runtime_seconds = (book.runtime_length_min or 0) * 60
        if not runtime_seconds and chapters:
            runtime_seconds = chapters.runtime_length_sec

        # release_date is in in yyyy-mm-dd format
        year = int(release_date[:4])
        month = int(release_date[5:7])
        day = int(release_date[8:10])

        self.cover_art_urls[asin] = cover_url

        original_year = year
        original_month = month
        original_day = day

        if self.config["goodreads_apikey"]:
            try:
                original_date = get_original_date(self, asin, authors, title)
            except (OSError, HTTPException, ParseError, ValueError):
                # Goodreads is optional. Avoid logging exceptions that may contain the request URL and key.
                self._log.debug("Could not load Goodreads publication date for {}", asin)
            else:
                if original_date.get("year") is not None:
                    original_year = original_date.get("year")
                    original_month = original_date.get("month")
                    original_day = original_date.get("day")

        return AudiobookAlbumInfo(
            tracks=tracks,
            album=title,
            album_id=asin,
            albumtype="audiobook",
            mediums=1,
            artist=authors,
            year=year,
            month=month,
            day=day,
            original_year=original_year,
            original_month=original_month,
            original_day=original_day,
            cover_url=cover_url,
            summary_html=book.summary_html,
            is_chapter_data_accurate=is_chapter_data_accurate,
            language=book.language,
            label=book.publisher,
            total_duration=format_runtime(runtime_seconds),
            **common_attributes,
        )

    def track_for_id(self, track_id: str) -> None:
        self._log.debug("Searching for track {}", track_id)
        return None

    def item_candidates(self, item, artist, title) -> list[TrackInfo]:
        """Returns a list of TrackInfo objects for individual track search.

        Audiobooks are not searched by individual tracks, so this returns an empty list.
        """
        self._log.warning(
            "item_candidates returning empty list since searching for specific tracks in audiobooks doesn't make sense"
        )
        return []

    @staticmethod
    def on_write(item, path, tags) -> None:
        album_type = tags.get("albumtype", item.albumtype)
        album_types = tags.get("albumtypes", item.albumtypes)
        if not is_audiobook(album_type, album_types):
            return

        # Strip unwanted tags that Beets automatically adds
        tags["mb_albumid"] = None
        tags["mb_trackid"] = None
        tags["lyrics"] = None
        tags["bpm"] = None
        if path.lower().endswith(b".m4b"):
            # audiobook media type, see https://exiftool.org/TagNames/QuickTime.html
            tags["desc"] = tags.get("comments")
            tags["itunes_media_type"] = 2
            if tags.get("series_name"):
                tags["show_movement"] = 1
            with suppress(Exception):
                # The "mvi" tag for m4b files only accepts integers
                tags["mvi"] = int(tags.get("series_position"))

    def fetch_art(self, session, task) -> None:
        # Only fetch art for albums
        if task.is_album:
            if task.album.artpath and os.path.isfile(task.album.artpath):
                # Album already has art (probably a re-import); skip it.
                return

            if task.choice_flag not in (importer.Action.APPLY, importer.Action.RETAG):
                return

            cover_url = self.cover_art_urls.get(task.album.asin)
            author = task.album.albumartist
            title = task.album.album
            if not cover_url:
                self._log.debug(f"No cover art found for {title} by {author}.")
                return

            try:
                cover_path = self.fetch_image(cover_url)
                self.cover_art[task] = cover_path
            except Exception:
                self._log.warning(
                    f"Error while downloading cover art for {title} by {author} from {cover_url}", exc_info=True
                )

    def fetch_image(self, url) -> bytes:
        """Downloads an image from a URL and returns a path to the downloaded image."""
        image = make_request(url)
        ext = url[-4:]  # e.g, ".jpg"
        with NamedTemporaryFile(suffix=ext, delete=False) as fh:
            fh.write(image)
        self._log.debug("downloaded art to: {0}", util.displayable_path(fh.name))
        return util.bytestring_path(fh.name)

    def on_import_task_files(self, task, session) -> None:
        self.write_book_description_and_narrator(task.imported_items())
        if self.config["fetch_art"] and task in self.cover_art:
            cover_path = self.cover_art.pop(task)
            task.album.set_art(cover_path, True)
            task.album.store()

    def write_book_description_and_narrator(self, items) -> None:
        """Write audiobook description and narrator sidecar files."""
        if not items:
            return

        item = items[0]
        if not is_audiobook(item.albumtype, item.albumtypes):
            return
        destination = os.path.dirname(item.path)

        if self.config["write_description_file"]:
            description = item.comments
            with open(os.path.join(destination, b"desc.txt"), "w") as f:
                f.write(description)

        if self.config["write_reader_file"]:
            narrator = ", ".join(item.composers or [])
            with open(os.path.join(destination, b"reader.txt"), "w") as f:
                f.write(narrator)

    def on_album_matched(self, match) -> None:
        """Adjust final album matches to align tracks with imported files where needed."""
        if match.info.data_source not in (self.data_source, "YAML"):
            return

        # AlbumMatch carries matched and unmatched items separately; use both so
        # manual ASIN matches can align against the full import task.
        all_items = match.items + match.extra_items
        # Search candidates already made the alignment decision using the title.
        if isinstance(match.info, AsinAlbumInfo):
            self.maybe_align_tracks_with_items(match.info, all_items)

        tracks = match.info.tracks
        if not tracks or not isinstance(tracks[0], LocalTrackInfo) or len(tracks) != len(all_items):
            return

        item_info_pairs = list(zip(sort_items_by_path(all_items), tracks, strict=True))
        match.mapping = dict(item_info_pairs)
        match.extra_items = []
        match.extra_tracks = []
        match.distance = distance(get_most_common_tags(all_items), match.info, item_info_pairs, 0)

    def before_choose_candidate_event(self, session, task) -> list[PromptChoice]:
        return [PromptChoice("n", "regioN switch", self.book_level_region_switch)] if task.is_album else []

    def book_level_region_switch(self, session, task) -> None:
        """Prompts the book level region value"""
        available_region_codes = ", ".join(colorize("text_diff_added", reg) for reg in AUDIBLE_REGIONS)

        # config level region code
        current_config_region_code = self.config["region"].get()

        # book level region code
        book_region_code = get_item_region(task.items[0])
        if book_region_code is None:
            current_book_region_code = "--"
            ui_current_config_region_code = colorize("text_highlight_minor", current_config_region_code)
            ui_current_book_region_code = colorize("text_highlight_minor", current_book_region_code)
        else:
            current_book_region_code = book_region_code
            ui_current_config_region_code = colorize("text_faint", current_config_region_code)
            ui_current_book_region_code = colorize("text_highlight_minor", current_book_region_code)

        message = (
            f"Enter region code "
            f"({available_region_codes}) "
            f"[{ui_current_config_region_code}]"
            f"[{ui_current_book_region_code}]: "
        )

        color_name = "text_highlight_minor"
        region_code = ui.input_(message)

        if region_code in AUDIBLE_REGIONS:
            task.items[0]["region"] = region_code
            if current_book_region_code != region_code:
                color_name = "changed"
                current_book_region_code = region_code

        ui.print_("Current book region code:", colorize(color_name, current_book_region_code))

        token = lookup_region.set(get_item_region(task.items[0]))
        try:
            task.lookup_candidates(session.config["search_ids"].as_str_seq())
        finally:
            lookup_region.reset(token)


def sort_items_by_path(items):
    """Sort chapter files naturally, decoding Beets paths without losing filesystem bytes."""
    return os_sorted(items, key=lambda item: os.fsdecode(item.path))


def format_runtime(seconds: float | None) -> str:
    """Format an audiobook's runtime for the candidate list."""
    if not seconds or seconds <= 0:
        return "unknown runtime"

    hours, remainder = divmod(int(seconds), 3600)
    minutes_and_seconds = human_seconds_short(remainder)
    return f"{hours}:{minutes_and_seconds.zfill(5)}" if hours else minutes_and_seconds


def is_audiobook(album_type: str, album_types: list[str] | None) -> bool:
    """Recognize both the legacy and list-valued audiobook tags."""
    return album_type == "audiobook" or "audiobook" in (album_types or [])


def get_item_region(item) -> str | None:
    """Get the value of the 'region' field, if it is available, or can be extracted from 'album_url'."""
    available_field_names = item.keys()
    album_url = None
    region = None

    if "album_url" in available_field_names:
        album_url = item["album_url"]

    if "region" in available_field_names:
        region = item["region"]

    # The current value of the 'region' field takes precedence over the value extracted from the 'album_url' field.
    if (region is not None) and (region in AUDIBLE_REGIONS):
        result = region
    elif album_url is not None:
        result = get_audible_album_region(album_url)
    else:
        result = None
    return result
