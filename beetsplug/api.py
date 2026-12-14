import json
import logging
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from time import sleep
from urllib import parse, request
from urllib.error import HTTPError

import tldextract

from .book import Book, BookChapters

log = logging.getLogger(__name__)

AUDIBLE_ENDPOINTS = {
    "au": "https://api.audible.com.au/1.0/catalog/products",
    "ca": "https://api.audible.ca/1.0/catalog/products",
    "de": "https://api.audible.de/1.0/catalog/products",
    "es": "https://api.audible.es/1.0/catalog/products",
    "fr": "https://api.audible.fr/1.0/catalog/products",
    "in": "https://api.audible.in/1.0/catalog/products",
    "it": "https://api.audible.it/1.0/catalog/products",
    "jp": "https://api.audible.co.jp/1.0/catalog/products",
    "us": "https://api.audible.com/1.0/catalog/products",
    "uk": "https://api.audible.co.uk/1.0/catalog/products",
}
AUDIBLE_REGIONS = tuple(AUDIBLE_ENDPOINTS)
extract_domain = tldextract.TLDExtract(suffix_list_urls=())
AUDIBLE_REGIONS_SUFFIXES = {k: extract_domain(v).suffix for k, v in AUDIBLE_ENDPOINTS.items()}
AUDIBLE_SUFFIXES_REGIONS = {v: k for k, v in AUDIBLE_REGIONS_SUFFIXES.items()}
AUDNEX_ENDPOINT = "https://api.audnex.us"
GOODREADS_ENDPOINT = "https://www.goodreads.com/search/index.xml"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_9_3) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/"
    "35.0.1916.47 Safari/537.36"
)
REQUEST_TIMEOUT = 15
REQUEST_ATTEMPTS = 3
MAX_RETRY_DELAY = 30


def search_audible(keywords: str, region: str) -> dict:
    params = {
        "response_groups": "contributors,product_attrs,product_desc,product_extended_attrs,series",
        "num_results": 10,
        "products_sort_by": "Relevance",
        "keywords": keywords,
    }
    query = parse.urlencode(params)
    response = json.loads(make_request(f"{AUDIBLE_ENDPOINTS[region]}?{query}"))
    return response


def search_goodreads(api_key: str, keywords: str) -> ET.Element:
    params = {"key": api_key, "q": keywords}
    query = parse.urlencode(params)
    url = f"{GOODREADS_ENDPOINT}?{query}"
    return ET.fromstring(make_request(url))


AUDNEX_UPDATE_MODES = ("never", "always", "fallback")


def audnex_url(path: str, region: str, update: bool) -> str:
    params = {"region": region}
    if update:
        params["update"] = 1
    return f"{AUDNEX_ENDPOINT}{path}?{parse.urlencode(params)}"


def get_audnex(path: str, region: str, update_mode: str) -> dict:
    """Fetches an Audnex resource according to ``update_mode``.

    ``never`` uses Audnex's cached data, ``always`` asks Audnex to refresh from Audible first
    (``update=1``), and ``fallback`` uses cached data and retries with a refresh only if that fails.
    """
    if update_mode not in AUDNEX_UPDATE_MODES:
        raise ValueError(f"invalid audnex update mode {update_mode!r}, expected one of {AUDNEX_UPDATE_MODES}")
    if update_mode == "always":
        return json.loads(make_request(audnex_url(path, region, update=True)))
    try:
        return json.loads(make_request(audnex_url(path, region, update=False)))
    except HTTPError:
        if update_mode == "never":
            raise
    return json.loads(make_request(audnex_url(path, region, update=True)))


def get_book_info(asin: str, region: str, update_mode: str = "never") -> tuple[Book, BookChapters | None]:
    """Fetch book metadata even when Audnex cannot provide usable chapters."""
    book_response = get_audnex(f"/books/{asin}", region, update_mode)
    book = Book.from_audnex_book(book_response)
    try:
        chapter_response = get_audnex(f"/books/{asin}/chapters", region, update_mode)
        chapters = BookChapters.from_audnex_chapter_info(chapter_response)
    except (OSError, HTTPException, KeyError, TypeError, ValueError):
        log.warning("Could not load Audnex chapters for %s; using local tracks", asin)
        chapters = None
    return book, chapters


def get_audible_album_url(asin: str, region: str) -> str:
    return f"https://www.audible.{AUDIBLE_REGIONS_SUFFIXES[region]}/pd/{asin}"


def get_audible_album_region(url: str) -> str | None:
    suffix = extract_domain(url).suffix
    if suffix in AUDIBLE_SUFFIXES_REGIONS:
        return AUDIBLE_SUFFIXES_REGIONS[suffix]
    else:
        return None


def retry_after_seconds(value: str) -> float:
    """Parse either form of Retry-After; treat invalid values as no hint."""
    try:
        return int(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            return (retry_at - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return 0


def make_request(url: str) -> bytes:
    """Fetch a URL, retrying transient failures with a bounded backoff."""
    parsed_url = parse.urlsplit(url)
    endpoint = f"{parsed_url.hostname}{parsed_url.path}"
    req = request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(REQUEST_ATTEMPTS):
        delay = 2 ** (attempt + 1)
        try:
            with request.urlopen(req, timeout=REQUEST_TIMEOUT) as response:
                return response.read()
        except HTTPError as exc:
            log.debug(
                "Request to %s failed: HTTP %d (attempt %d/%d)", endpoint, exc.code, attempt + 1, REQUEST_ATTEMPTS
            )
            if attempt == REQUEST_ATTEMPTS - 1 or not (exc.code in (408, 429) or 500 <= exc.code < 600):
                raise
            if exc.headers and (retry_after := exc.headers.get("Retry-After")):
                delay = max(delay, retry_after_seconds(retry_after))
            exc.close()
        except (OSError, HTTPException) as exc:
            log.debug(
                "Request to %s failed: %s (attempt %d/%d)", endpoint, type(exc).__name__, attempt + 1, REQUEST_ATTEMPTS
            )
            if attempt == REQUEST_ATTEMPTS - 1:
                raise
        sleep(min(delay, MAX_RETRY_DELAY))
