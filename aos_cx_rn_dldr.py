#!/usr/bin/env python3
"""Download, compare, and search AOS-CX consolidated release notes from HPE Aruba Networking."""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import os
import posixpath
import re
import select as select_module
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import quote, unquote, urldefrag, urljoin, urlsplit

try:
    from lxml import etree, html
except ImportError:  # pragma: no cover - depends on the local environment
    sys.exit("The lxml package is missing. Install the requirements: python3 -m pip install -r requirements.txt")

try:
    import termios
except ImportError:  # pragma: no cover - Windows uses the numbered prompts
    termios = None

__version__ = "2.1.0"

HOST = "arubanetworking.hpe.com"
PORTAL = f"https://{HOST}/techdocs/aruba-web-portal-ux/"
RN_PATH = "/techdocs/AOS-CX/Consolidated_RNs/"
USER_AGENT = f"aos-cx-rn-dldr/{__version__}"
IMPERSONATE = "chrome"
GENERATOR = "aos-cx-rn-dldr"
DEFAULT_OUTPUT = Path.home() / "Documents" / "AOS-CX-Release-Notes"

BRANCH = re.compile(r"(?:AOS-CX\s+)?(\d{2}\.\d{2})(?:\.[xX]+)?")
BUILD = re.compile(r"(?:AOS-CX\s+)?(\d{2}\.\d{2}\.\d{4})")
VERSION_ARG = re.compile(r"\d{2}\.\d{2}(?:\.\d{4})?")
BUILD_ARG = re.compile(r"\d{2}\.\d{2}\.\d{4}")
PLATFORM_KEY = re.compile(r"[0-9][0-9a-z-]+", re.IGNORECASE)
BUG_ID = re.compile(r"\b\d{4,8}\b")
# Chassis models that HPE publishes under another series' consolidated notes.
PLATFORM_ALIASES = {"6405": "6400", "6410": "6400"}

MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_TOPICS = 150
MAX_DEPTH = 12
# Cached pages older than their TTL are revalidated with If-Modified-Since, so an
# unchanged page costs a bodiless HTTP 304. The catalog, branch and build lists and
# downloaded content are checked on every run; search reuses pages for a day.
TTL_NAVIGATION = 0
TTL_DOWNLOAD = 0
TTL_SEARCH = 24 * 3600
TTL_IMAGE = 30 * 86400
RETRIES = 3
RETRY_STATUS = {429, 500, 502, 503, 504}
REDIRECT_STATUS = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5
DEFAULT_WORKERS = 4

IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/svg+xml", "image/webp"}
DANGEROUS_TAGS = {
    "script", "style", "noscript", "iframe", "object", "embed", "form", "input", "button",
    "video", "audio", "template", "link", "meta", "base", "svg", "math",
}
CONTENT_TAGS = set(
    "article section div span p a img abbr strong b em i u s small code kbd samp var sub sup "
    "h1 h2 h3 h4 h5 h6 pre br hr ul ol li dl dt dd figure figcaption blockquote "
    "table caption colgroup col thead tbody tfoot tr th td address cite q".split()
)
CONTENT_ATTRIBUTES = {
    "id", "title", "lang", "dir", "alt", "colspan", "rowspan", "span", "scope", "start",
}
SECTION_TITLES = {
    "resolved": "Resolved Issues",
    "known": "Known Issues",
    "caveats": "Feature Caveats",
    "enhancements": "Enhancements",
}


class DownloadError(Exception):
    pass


class RetryableError(DownloadError):
    pass


def official_url(base, href, prefix="/techdocs/"):
    url = urlsplit(urljoin(base, (href or "").strip()))
    path = unquote(url.path)
    if (url.scheme != "https" or url.netloc.lower() != HOST
            or "\\" in path or posixpath.normpath(path) != path.rstrip("/")
            or not path.startswith(prefix)):
        raise DownloadError(f"Unexpected HPE source URL: {url.geturl()}")
    return url._replace(path=quote(path, safe="/:@!$&'()*+,;=-._~"), fragment="").geturl()


def version_key(version):
    return tuple(int(part) for part in version.split("."))


def branch_of(version):
    return ".".join(version.split(".")[:2])


def sorted_versions(versions, reverse=True):
    return sorted(versions, key=version_key, reverse=reverse)


def label(element):
    return " ".join(element.text_content().split())


def has_class(name):
    return f"contains(concat(' ', normalize-space(@class), ' '), ' {name} ')"


CHILD_LINKS = f"//*[ {has_class('wh_child_links')} ]//a[@href]"
ARTICLE = f"//*[ {has_class('wh_topic_content')} ]//main/article"


def parallel_map(function, items, workers):
    items = list(items)
    if workers <= 1 or len(items) <= 1:
        return [function(item) for item in items]
    pool = ThreadPoolExecutor(max_workers=min(workers, len(items)))
    try:
        return list(pool.map(function, items))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def write_atomic(path, data, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(data)
        os.chmod(temporary, mode)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


# --------------------------------------------------------------------------- network


def default_cache_dir():
    override = os.environ.get("AOS_CX_RN_CACHE")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "aos-cx-rn-dldr"
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "aos-cx-rn-dldr"
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "aos-cx-rn-dldr"


@dataclass
class CacheEntry:
    body: bytes
    content_type: str
    fetched: float
    last_modified: str = ""


class Cache:
    """Best-effort disk cache keyed by URL; entries keep HPE's Last-Modified for revalidation."""

    def __init__(self, root):
        self.root = Path(root)

    def _paths(self, url):
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        folder = self.root / "pages" / digest[:2]
        return folder / f"{digest}.json", folder / f"{digest}.body"

    def load(self, url):
        meta_path, body_path = self._paths(url)
        try:
            meta = json.loads(meta_path.read_text("utf-8"))
            body = body_path.read_bytes()
            entry = CacheEntry(body, str(meta.get("type", "")), float(meta["fetched"]),
                               str(meta.get("last_modified") or ""))
            valid = meta["url"] == url and meta["sha256"] == hashlib.sha256(body).hexdigest()
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
        return entry if valid else None

    def _write_meta(self, url, body, content_type, last_modified):
        meta = {
            "url": url, "type": content_type, "fetched": time.time(),
            "sha256": hashlib.sha256(body).hexdigest(), "last_modified": last_modified,
        }
        write_atomic(self._paths(url)[0], json.dumps(meta).encode("utf-8"), mode=0o600)

    def store(self, url, body, content_type, last_modified=""):
        try:
            write_atomic(self._paths(url)[1], body, mode=0o600)
            self._write_meta(url, body, content_type, last_modified)
        except OSError:
            pass

    def mark_fresh(self, url, entry):
        """Record that HPE confirmed the cached copy (HTTP 304)."""
        try:
            self._write_meta(url, entry.body, entry.content_type, entry.last_modified)
        except OSError:
            pass


NOT_MODIFIED = object()
HTTP_DATE = re.compile(r"[A-Za-z]{3}, \d{2} [A-Za-z]{3} \d{4} \d{2}:\d{2}:\d{2} GMT")


class HPEClient:
    """Fetches HPE pages with a browser-compatible TLS profile.

    HPE's Akamai front end rejects Python's standard HTTP stack with HTTP 403,
    so requests use curl_cffi's Chrome profile while still sending this tool's
    own User-Agent, as the Go aos-cx-docs-dldr does. Cached pages are
    revalidated with If-Modified-Since; HPE answers 304 when nothing changed.
    """

    def __init__(self, cache=None, offline=False, refresh=False, workers=DEFAULT_WORKERS):
        try:
            from curl_cffi import requests as cffi_requests
        except ImportError as exc:
            raise DownloadError(
                "The curl_cffi package is missing. Install the requirements: "
                "python3 -m pip install -r requirements.txt"
            ) from exc
        self._requests = cffi_requests
        self.cache = cache
        self.offline = offline
        self.refresh = refresh
        self.workers = workers
        self.network_requests = 0  # HTTP requests including retries
        self.downloaded = 0        # pages received in full
        self.not_modified = 0      # pages HPE confirmed unchanged (HTTP 304)
        self.cache_hits = 0        # pages served from the cache without asking HPE
        self.cancelled = False
        self._local = threading.local()
        self._slots = threading.BoundedSemaphore(workers)
        self._lock = threading.Lock()
        self._memo = {}

    def cancel(self):
        self.cancelled = True

    def _session(self):
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._requests.Session(impersonate=IMPERSONATE)
            self._local.session = session
        return session

    def get(self, url, limit=MAX_PAGE_BYTES, ttl=TTL_DOWNLOAD):
        """Return (body, content type); ``ttl`` is how long a cached copy is used without asking HPE."""
        url = official_url(PORTAL, url)
        if self.cancelled:
            raise DownloadError("Cancelled.")
        with self._lock:
            if url in self._memo:
                return self._memo[url]
        entry = self.cache.load(url) if self.cache is not None else None
        fresh = entry is not None and not self.refresh and ttl > 0 and 0 <= time.time() - entry.fetched <= ttl
        if entry is not None and (self.offline or fresh):
            result, counter = (entry.body, entry.content_type), "cache_hits"
        elif self.offline:
            raise DownloadError(f"Not in the local cache (offline mode): {url}")
        else:
            fetched = self._fetch(url, limit, entry.last_modified if entry else "")
            if fetched is NOT_MODIFIED:
                self.cache.mark_fresh(url, entry)
                result, counter = (entry.body, entry.content_type), "not_modified"
            else:
                body, content_type, last_modified = fetched
                if self.cache is not None:
                    self.cache.store(url, body, content_type, last_modified)
                result, counter = (body, content_type), "downloaded"
        with self._lock:
            setattr(self, counter, getattr(self, counter) + 1)
            self._memo[url] = result
        return result

    def _fetch(self, url, limit, last_modified=""):
        delay = 1.0
        for attempt in range(1, RETRIES + 1):
            try:
                with self._slots:
                    with self._lock:
                        self.network_requests += 1
                    return self._fetch_once(url, limit, last_modified)
            except RetryableError as exc:
                if attempt == RETRIES:
                    raise DownloadError(f"{exc} (after {RETRIES} attempts)") from exc
                time.sleep(delay)
                delay *= 2
        raise AssertionError("unreachable")

    def _fetch_once(self, url, limit, last_modified=""):
        """Return (body, content type, Last-Modified), or NOT_MODIFIED after a conditional request."""
        current = url
        headers = {"User-Agent": USER_AGENT}
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        for _ in range(MAX_REDIRECTS + 1):
            try:
                response = self._session().get(
                    current, headers=headers, timeout=30, allow_redirects=False, stream=True,
                )
            except OSError as exc:  # curl_cffi's RequestException derives from OSError
                raise RetryableError(f"Could not fetch {current}: {exc}") from exc
            try:
                status = response.status_code
                if status in REDIRECT_STATUS:
                    location = response.headers.get("location")
                    if not location:
                        raise DownloadError(f"HTTP {status} without a Location header: {current}")
                    current = official_url(current, location)
                    continue
                if status == 304 and last_modified:
                    return NOT_MODIFIED
                if status in RETRY_STATUS:
                    raise RetryableError(f"HTTP {status} from HPE: {current}")
                if status == 403:
                    raise DownloadError(
                        f"HTTP 403 from HPE's CDN for {current}. HPE may have changed its bot "
                        "protection; check that the page opens in a browser and update curl_cffi."
                    )
                if status != 200:
                    raise DownloadError(f"HTTP {status} from HPE: {current}")
                declared = response.headers.get("content-length")
                if declared and declared.isdecimal() and int(declared) > limit:
                    raise DownloadError(f"Response exceeded {limit} bytes: {current}")
                chunks, size = [], 0
                try:
                    for chunk in response.iter_content():
                        size += len(chunk)
                        if size > limit:
                            raise DownloadError(f"Response exceeded {limit} bytes: {current}")
                        chunks.append(chunk)
                except OSError as exc:
                    raise RetryableError(f"Transfer failed for {current}: {exc}") from exc
                content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                modified = (response.headers.get("last-modified") or "").strip()
                return b"".join(chunks), content_type, modified if HTTP_DATE.fullmatch(modified) else ""
            finally:
                response.close()
        raise DownloadError(f"Too many redirects: {url}")

    def json(self, url, ttl=TTL_NAVIGATION):
        data, _ = self.get(url, ttl=ttl)
        try:
            return json.loads(data)
        except (UnicodeError, ValueError) as exc:
            raise DownloadError(f"Expected a JSON catalog at {url}") from exc

    def page(self, url, ttl=TTL_DOWNLOAD):
        data, _ = self.get(url, ttl=ttl)
        try:
            return html.document_fromstring(data)
        except (etree.LxmlError, ValueError) as exc:
            raise DownloadError(f"Expected an HTML document at {url}") from exc


def network_summary(client):
    """One line on what was checked with HPE during this run, or None for test doubles."""
    if not hasattr(client, "not_modified"):
        return None
    if client.offline:
        return f"Offline: {client.cache_hits} page(s) from the local cache."
    checked = client.downloaded + client.not_modified
    text = (f"Checked with HPE: {checked} page(s), {client.not_modified} unchanged (HTTP 304), "
            f"{client.downloaded} downloaded")
    if client.cache_hits:
        text += f"; {client.cache_hits} reused from the local cache"
    return text + "."


# --------------------------------------------------------------------------- catalog


@dataclass(frozen=True)
class Series:
    slug: str
    url: str
    platforms: tuple

    @property
    def scope(self):
        return unquote(urlsplit(self.url).path).rsplit("/", 1)[0] + "/"


def platform_order(key):
    match = re.match(r"\d+", key)
    return (int(match[0]) if match else 0, key)


def series_slug(url):
    parts = unquote(urlsplit(url).path).rstrip("/").split("/")
    folder = parts[-2] if len(parts) >= 2 else "series"
    folder = re.sub(r"\s+Release\s+Notes$", "", folder, flags=re.IGNORECASE)
    return re.sub(r"[^A-Za-z0-9._-]+", "-", folder).strip("-.") or "series"


def series_catalog(client):
    registry = client.json(PORTAL + "models/products.json")
    try:
        entry = next(item for item in registry["products"] if item["id"] == "aoscx")
        product_url = official_url(PORTAL, entry["config"])
        product = client.json(product_url)
        resource = next(item for item in product["resources"] if item["id"] == "release-notes")
        platforms = {
            key.lower(): official_url(product_url, link, RN_PATH)
            for key, link in resource["source"]["map"].items() if PLATFORM_KEY.fullmatch(key)
        }
        if not platforms:
            raise ValueError("empty platform map")
    except (AttributeError, KeyError, StopIteration, TypeError, ValueError) as exc:
        raise DownloadError("HPE's catalog no longer exposes the AOS-CX release-note map.") from exc
    grouped = {}
    for key, url in platforms.items():
        grouped.setdefault(url, []).append(key)
    catalog = {}
    for url, keys in grouped.items():
        series = Series(series_slug(url), url, tuple(sorted(keys, key=platform_order)))
        for key in keys:
            catalog[key] = series
    return catalog


def unique_series(catalog):
    return sorted(set(catalog.values()), key=lambda series: platform_order(series.platforms[0]))


def resolve_platform(name, catalog):
    key = re.sub(r"^(?:aruba[\s-]*)?(?:cx[\s-]*)?", "", name.strip().lower())
    key = PLATFORM_ALIASES.get(key, key)
    if key in catalog:
        return catalog[key]
    for series in unique_series(catalog):
        if key == series.slug.lower() or key in series.slug.lower().split("-"):
            return series
    match = re.fullmatch(r"(\d{4,5})[a-z][a-z0-9]*", key)
    if match and match[1] in catalog:
        return catalog[match[1]]
    raise DownloadError(f"Switch series {name} is not in the HPE catalog. Use --list to see the series.")


def version_links(page, url, pattern, xpath, scope):
    versions = {}
    for link in page.xpath(xpath):
        match = pattern.fullmatch(label(link))
        if match:
            versions[match[1]] = official_url(url, link.get("href"), scope)
    if not versions:
        raise DownloadError(f"No matching release notes were published in the index at {url}")
    return versions


def series_index(client, series):
    page = client.page(series.url, ttl=TTL_NAVIGATION)
    title = " ".join((page.findtext(".//title") or "").split()) or f"AOS-CX {series.slug} Release Notes"
    branches = version_links(page, series.url, BRANCH, "//a[@href]", series.scope)
    return title, branches


def branch_builds(client, series, branch, branch_url):
    page = client.page(branch_url, ttl=TTL_NAVIGATION)
    builds = version_links(page, branch_url, BUILD, CHILD_LINKS, series.scope)
    builds = {key: link for key, link in builds.items() if branch_of(key) == branch}
    if not builds:
        raise DownloadError(f"HPE lists no builds under {series.slug} branch {branch}.")
    return builds


def series_label(catalog_title, series):
    match = re.fullmatch(r"(?:AOS-CX\s+)?(.+?)\s+Release Notes", catalog_title, re.IGNORECASE)
    return match[1] if match else series.slug


# --------------------------------------------------------------------------- topics


@dataclass
class Topic:
    url: str
    title: str
    depth: int
    article: html.HtmlElement
    part: str = ""  # title of the top-level section that contains this topic


def fetch_topic(client, url, scope, ttl=TTL_DOWNLOAD):
    page = client.page(url, ttl=ttl)
    articles = page.xpath(ARTICLE)
    if not articles:
        raise DownloadError(f"Release-note content is missing from {url}")
    article = articles[0]
    headings = article.xpath("./h1 | .//h1")
    if not headings or not label(headings[0]):
        raise DownloadError(f"Release-note title is missing from {url}")
    children = []
    for link in page.xpath(CHILD_LINKS):
        text = label(link)
        if BUILD.fullmatch(text) or BRANCH.fullmatch(text):
            raise DownloadError(f"Unexpected version link inside a build: {url}")
        children.append((text, official_url(url, link.get("href"), scope)))
    return label(headings[0]), article, children


def get_topics(client, entry_url, scope, version, select=None, ttl=TTL_DOWNLOAD):
    """Return a build's topics in publisher order.

    ``select(title)`` limits which top-level sections are fetched; their
    descendants are always fetched. ``ttl`` is the cache age accepted without
    asking HPE.
    """
    nodes = {}
    frontier, depth = [entry_url], 0
    while frontier:
        if depth > MAX_DEPTH or len(nodes) + len(frontier) > MAX_TOPICS:
            raise DownloadError(f"Unexpectedly large topic tree at {entry_url}")
        results = parallel_map(lambda url: fetch_topic(client, url, scope, ttl), frontier, client.workers)
        upcoming = []
        for url, (title, article, children) in zip(frontier, results):
            if depth == 0:
                match = BUILD.fullmatch(title)
                if not match or match[1] != version:
                    raise DownloadError(f"Expected build {version}, found {title} at {url}")
                if select is not None:
                    children = [child for child in children if select(child[0])]
            nodes[url] = (title, article, [child_url for _, child_url in children])
            for _, child_url in children:
                if child_url not in nodes and child_url not in frontier and child_url not in upcoming:
                    upcoming.append(child_url)
        frontier, depth = upcoming, depth + 1

    topics, seen = [], set()

    def walk(url, level, part):
        if url in seen:
            return
        seen.add(url)
        title, article, children = nodes[url]
        part = title if level == 1 else part
        topics.append(Topic(url, title, level, article, part))
        for child_url in children:
            walk(child_url, level + 1, part)

    walk(entry_url, 0, "")
    if select is None and len(topics) == 1 and label(topics[0].article) == topics[0].title:
        raise DownloadError(f"HPE returned an empty release-note build page at {entry_url}")
    return topics


def section_kind(title):
    text = title.lower()
    if "resolved" in text or "fixed" in text:
        return "resolved"
    if "known" in text:
        return "known"
    if "caveat" in text:
        return "caveats"
    if "enhancement" in text:
        return "enhancements"
    return None


# --------------------------------------------------------------------------- issues


@dataclass
class Issue:
    build: str
    section: str
    category: str
    bug_ids: tuple
    description: str
    url: str
    cell: object = field(default=None, repr=False, compare=False)

    @property
    def haystack(self):
        return f"{self.category} {' '.join(self.bug_ids)} {self.description}".lower()

    def as_dict(self, series):
        return {
            "series": series, "build": self.build, "section": SECTION_TITLES.get(self.section, self.section),
            "bug_ids": list(self.bug_ids), "category": self.category,
            "description": self.description, "url": self.url,
        }


def table_headers(table):
    rows = table.xpath("./thead/tr[1]") or table.xpath(".//tr[1]")
    if not rows:
        return []
    return [label(cell).lower() for cell in rows[0].xpath("./th | ./td")]


def table_rows(table):
    rows = table.xpath("./tbody/tr")
    if rows:
        return rows
    rows = table.xpath(".//tr")
    return rows[1:]


def issue_columns(headers):
    """Return (category, bug id, description) column indexes for an issue table, else None.

    Some older HPE builds mislabel the columns ("Category | Bug ID | Status",
    "Category | Summary | Description") while keeping the usual layout.
    """
    if "bug id" in headers:
        key = headers.index("bug id")
        others = [index for index in range(len(headers)) if index != key]
        if not others:
            return None
        desc = headers.index("description") if "description" in headers else others[-1]
        category = headers.index("category") if "category" in headers else None
        return category, key, desc
    if len(headers) == 3 and headers[0] == "category":
        return 0, 1, 2
    return None


def extract_issues(topic, build, section):
    issues = []
    for table in topic.article.iter("table"):
        headers = table_headers(table)
        columns = issue_columns(headers)
        if columns:
            cat_col, key_col, desc_col = columns
        elif headers == ["feature", "description"]:
            key_col, desc_col, cat_col = None, 1, 0
        else:
            continue
        previous_category = ""
        for row in table_rows(table):
            cells = row.xpath("./td | ./th")
            if len(cells) == len(headers) - 1 and cat_col == 0 and previous_category:
                cells = [None] + cells  # category cell spans several rows
            if len(cells) != len(headers):
                continue
            category = label(cells[cat_col]) if cat_col is not None and cells[cat_col] is not None else previous_category
            previous_category = category
            bug_ids = tuple(BUG_ID.findall(label(cells[key_col]))) if key_col is not None else ()
            description = label(cells[desc_col])
            if not description and not bug_ids:
                continue
            issues.append(Issue(build, section, category, bug_ids, description, topic.url, cells[desc_col]))
    return issues


def make_matcher(term, regex=False):
    term = term.strip()
    if not term:
        raise DownloadError("The search term is empty.")
    tokens = term.replace(",", " ").split()
    if all(token.isdecimal() for token in tokens):
        wanted = set(tokens)
        return lambda issue: bool(wanted.intersection(issue.bug_ids))
    if regex:
        try:
            pattern = re.compile(term, re.IGNORECASE)
        except re.error as exc:
            raise DownloadError(f"Invalid regular expression: {exc}") from exc
        return lambda issue: bool(pattern.search(issue.haystack))
    words = [token.lower() for token in tokens]
    return lambda issue: all(word in issue.haystack for word in words)


# --------------------------------------------------------------------------- HTML


def clean_topic(article):
    for element in list(article.iterdescendants()):
        if element.getparent() is None:  # removed with an ancestor
            continue
        if not isinstance(element.tag, str):
            element.drop_tree()  # comments and processing instructions; keeps tail text
        elif element.tag in DANGEROUS_TAGS:
            element.drop_tree()
        elif element.tag not in CONTENT_TAGS:
            if element.get("id"):
                element.tag = "span"
            else:
                element.drop_tag()
    return article


def image_source(client, url, href, warnings):
    try:
        asset_url = official_url(url, href)
        data, mime = client.get(asset_url, limit=MAX_IMAGE_BYTES, ttl=TTL_IMAGE)
        if mime not in IMAGE_TYPES or not data:
            raise DownloadError(f"Unsupported image type {mime}: {asset_url}")
        return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    except DownloadError as exc:
        warnings.add(str(exc))
        return ""


class Document:
    """Sanitises HPE topics and assigns document-unique anchors."""

    def __init__(self, client):
        self.client = client
        self.warnings = set()
        self.topic_ids = {}
        self.used_ids = set()

    def unique_id(self, wanted):
        candidate, number = wanted, 2
        while candidate in self.used_ids:
            candidate, number = f"{wanted}-{number}", number + 1
        self.used_ids.add(candidate)
        return candidate

    def prepare(self, topics, heading_shift=1, anchor_rows=lambda topic: True):
        start = len(self.topic_ids)
        for number, topic in enumerate(topics, start + 1):
            self.topic_ids[topic.url] = self.unique_id(f"topic-{number}")
        fragments = {}
        for topic in topics:
            clean_topic(topic.article)
            for number, element in enumerate(topic.article.iter(), 1):
                publisher_id = element.get("id") or (element.get("name") if element.tag == "a" else None)
                if publisher_id:
                    anchor = self.unique_id(f"{self.topic_ids[topic.url]}-anchor-{number}")
                    fragments.setdefault((topic.url, publisher_id), anchor)
                    element.set("id", anchor)
        for topic in topics:
            for element in topic.article.iter():
                self._rewrite(topic, element, fragments, heading_shift)
            for table in topic.article.iter("table"):
                headers = table_headers(table)
                columns = issue_columns(headers)
                if columns:
                    table.set("class", "issue-table")
                    if anchor_rows(topic):
                        self.anchor_bug_rows(table, columns[1], len(headers))

    def _rewrite(self, topic, element, fragments, heading_shift):
        tag = element.tag
        href = element.get("href") if tag == "a" else None
        src = element.get("src") if tag == "img" else None
        attrs = {key: value for key, value in element.attrib.items() if key in CONTENT_ATTRIBUTES}
        element.attrib.clear()
        element.attrib.update(attrs)
        if href:
            target, fragment = urldefrag(urljoin(topic.url, href))
            anchor = fragments.get((target, unquote(fragment))) if fragment else self.topic_ids.get(target)
            if anchor:
                element.set("href", f"#{anchor}")
            elif urlsplit(target).scheme in {"https", "http", "mailto"}:
                element.set("href", target + (f"#{fragment}" if fragment else ""))
        if src:
            source = image_source(self.client, topic.url, src, self.warnings)
            if source:
                element.set("src", source)
        if re.fullmatch(r"h[1-6]", tag):
            element.tag = f"h{min(6, int(tag[1]) + heading_shift)}"

    def anchor_bug_rows(self, table, bug_col, columns):
        for row in table_rows(table):
            cells = row.xpath("./td | ./th")
            if len(cells) == columns - 1 and bug_col > 0:
                bug_col_here = bug_col - 1  # an earlier cell spans this row
            elif len(cells) == columns:
                bug_col_here = bug_col
            else:
                continue
            if row.get("id"):
                continue
            ids = BUG_ID.findall(label(cells[bug_col_here]))
            if ids:
                row.set("id", self.unique_id(f"bug-{ids[0]}"))


def inner_html(element):
    if element is None:
        return ""
    clone = copy.deepcopy(element)
    for node in clone.iter():
        if isinstance(node.tag, str):
            node.attrib.pop("id", None)
    return escape(clone.text or "") + "".join(html.tostring(child, encoding="unicode") for child in clone)


STYLE = """
:root { color-scheme: light; font-family: system-ui, -apple-system, "Segoe UI", sans-serif; color: #172424; }
body { max-width: 78rem; margin: 0 auto; padding: 2rem; line-height: 1.45; }
a { color: #005b69; overflow-wrap: anywhere; }
header { border-bottom: 3px solid #01a982; padding-bottom: .8rem; }
header p { margin: .3rem 0; }
.meta { color: #4d5c5c; font-size: .9em; }
nav { padding: .8rem 1rem; margin: 1.4rem 0 2rem; background: #ecf5f3; }
nav ul { margin: .45rem 0 .1rem; padding-left: 1.1rem; }
nav li { margin: .2rem 0; }
nav .level-2 { margin-left: 1rem; }
nav .level-3, nav .level-4, nav .level-5 { margin-left: 2rem; font-size: .95em; }
section { margin-top: 1.5rem; }
h1, h2, h3, h4, h5, h6 { line-height: 1.2; break-after: avoid; }
p, pre, li { overflow-wrap: anywhere; }
img { max-width: 100%; height: auto; }
table { border-collapse: collapse; width: 100%; font-size: .92em; margin: .6rem 0 1rem; }
th, td { border: 1px solid #aebfbc; padding: .35em .5em; text-align: left; vertical-align: top; }
th p, td p { margin: .15em 0; }
th { background: #ecf5f3; }
tr:target { background: #fff6cc; }
.issue-table th:first-child { width: 17%; }
.issue-table th:nth-child(2) { width: 10%; }
.merged th:last-child { width: 11%; }
pre { background: #f2f5f5; padding: .7rem; white-space: pre-wrap; }
.note { background: #fff8e1; border-left: 4px solid #f0b400; padding: .5rem .8rem; }
footer { margin-top: 2rem; border-top: 1px solid #aebfbc; padding-top: .6rem; font-size: .9em; }
@media screen and (min-width: 70rem) {
  body.with-toc { display: grid; grid-template-columns: 17rem minmax(0, 1fr); column-gap: 2rem; max-width: 100rem; }
  body.with-toc > header, body.with-toc > footer { grid-column: 1 / -1; }
  body.with-toc > nav { position: sticky; top: 1rem; align-self: start; max-height: calc(100vh - 2rem); overflow: auto; margin-top: 1.5rem; }
}
@page { size: A4; margin: 15mm; @bottom-center { content: counter(page) " / " counter(pages); font-size: 8pt; } }
@media print {
  body { max-width: none; padding: 0; margin: 0; font-size: 9pt; }
  table { table-layout: fixed; }
  th, td { overflow-wrap: anywhere; }
  thead { display: table-header-group; }
  tr { break-inside: avoid; }
  nav { padding: .5rem; }
}
"""


def html_document(title, links, toc_items, main_markup, notes=()):
    generated = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    link_markup = " · ".join(f'<a href="{escape(url)}">{escape(text)}</a>' for text, url in links)
    note_markup = "".join(f'<p class="note">{escape(note)}</p>' for note in notes)
    toc = ""
    if toc_items:
        items = "".join(
            f'<li class="level-{level}"><a href="#{anchor}">{escape(text)}</a></li>'
            for level, anchor, text in toc_items
        )
        toc = f'<nav aria-label="Contents"><strong>Contents</strong><ul>{items}</ul></nav>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="{GENERATOR} {__version__}">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{escape(title)}</title><style>{STYLE}</style></head>
<body class="{'with-toc' if toc else ''}"><header><h1>{escape(title)}</h1>
<p>{link_markup}</p>
<p class="meta">Local copy generated {escape(generated)} by {GENERATOR} {__version__} from HPE Aruba Networking documentation.
Links to other documents open online.</p>{note_markup}</header>
{toc}<main>{main_markup}</main>
<footer>Source content © Hewlett Packard Enterprise Development LP.</footer></body></html>"""


def build_markup(client, topics, label_text, version, catalog_title, index_url):
    document = Document(client)
    document.prepare(topics)
    contents, sections = [], []
    for topic in topics:
        anchor = document.topic_ids[topic.url]
        if topic.depth:
            contents.append((topic.depth, anchor, topic.title))
        markup = html.tostring(topic.article, encoding="unicode", method="html")
        sections.append(f'<section id="{anchor}">{markup}</section>')
    title = f"AOS-CX {version} Release Notes — {label_text}"
    links = [("Original HPE build page", topics[0].url), (catalog_title, index_url)]
    return html_document(title, links, contents, "".join(sections)), document.warnings


def delta_markup(client, series_text, catalog_title, index_url, from_version, to_version, per_build):
    """per_build: list of (version, build_url, topics) in ascending version order."""
    document = Document(client)
    selected = [topic for _, _, topics in per_build for topic in topics if topic.depth]
    # Resolved topics are merged into one table, so only that table gets bug-row anchors.
    document.prepare(selected, heading_shift=2, anchor_rows=lambda topic: section_kind(topic.part) != "resolved")

    merged = {}
    enhancement_parts, known_parts = [], []
    for version, build_url, topics in per_build:
        for topic in topics:
            kind = section_kind(topic.part) if topic.depth else None
            if kind == "resolved":
                for issue in extract_issues(topic, version, kind):
                    key = issue.bug_ids or (issue.category, issue.description)
                    entry = merged.setdefault(key, {"version": version, "issues": [], "builds": {}})
                    if entry["version"] != version:  # a later build lists the fix again: use its wording
                        entry["version"], entry["issues"] = version, []
                    if all(issue.description != known.description for known in entry["issues"]):
                        entry["issues"].append(issue)  # HPE sometimes lists one bug twice in a build
                    entry["builds"].setdefault(version, topic.url)
            elif kind == "enhancements":
                enhancement_parts.append((version, topic))
            elif kind == "known" and version == to_version:
                known_parts.append(topic)

    def unique(values):
        return list(dict.fromkeys(value for value in values if value))

    rows = []
    for entry in sorted(merged.values(), key=lambda item: (item["issues"][0].category.lower(), item["issues"][0].bug_ids)):
        issues = entry["issues"]
        bug_ids = issues[0].bug_ids
        row_id = f' id="{document.unique_id(f"bug-{bug_ids[0]}")}"' if bug_ids else ""
        category = " / ".join(unique(issue.category for issue in issues))
        description = "<hr>".join(inner_html(issue.cell) for issue in issues)
        fixed = ", ".join(f'<a href="{escape(url)}">{escape(version)}</a>' for version, url in entry["builds"].items())
        rows.append(
            f"<tr{row_id}><td>{escape(category)}</td><td>{escape(', '.join(bug_ids))}</td>"
            f"<td>{description}</td><td>{fixed}</td></tr>"
        )
    builds_text = ", ".join(version for version, _, _ in per_build)
    contents = [(1, "summary", "Summary"), (1, "resolved", f"Resolved issues ({len(rows)})")]
    main = [
        '<section id="summary"><h2>Summary</h2>',
        f"<p>Upgrade from <strong>{escape(from_version)}</strong> to <strong>{escape(to_version)}</strong> "
        f"on {escape(series_text)}. Builds included: {escape(builds_text)}.</p><ul>",
        "".join(f'<li><a href="{escape(url)}">{escape(version)} release notes (HPE)</a></li>' for version, url, _ in per_build),
        "</ul></section>",
        f'<section id="resolved"><h2>Resolved issues, {escape(from_version)} → {escape(to_version)}</h2>',
    ]
    if rows:
        main.append(
            '<table class="issue-table merged"><thead><tr><th>Category</th><th>Bug ID</th>'
            f'<th>Description</th><th>Fixed in</th></tr></thead><tbody>{"".join(rows)}</tbody></table>'
        )
    else:
        main.append("<p>No resolved issues are listed for these builds.</p>")
    main.append("</section>")
    if enhancement_parts:
        contents.append((1, "enhancements", "Enhancements"))
        main.append('<section id="enhancements"><h2>Enhancements</h2>')
        for version, topic in enhancement_parts:
            anchor = document.topic_ids[topic.url]
            contents.append((2, anchor, f"{version} — {topic.title}"))
            main.append(f'<section id="{anchor}"><p class="meta">Build {escape(version)}</p>'
                        f'{html.tostring(topic.article, encoding="unicode", method="html")}</section>')
        main.append("</section>")
    if known_parts:
        contents.append((1, "known", f"Known issues in {to_version}"))
        main.append(f'<section id="known"><h2>Known issues in {escape(to_version)}</h2>')
        for topic in known_parts:
            main.append(f'<section id="{document.topic_ids[topic.url]}">'
                        f'{html.tostring(topic.article, encoding="unicode", method="html")}</section>')
        main.append("</section>")
    title = f"AOS-CX upgrade delta {from_version} → {to_version} — {series_text}"
    notes = [
        "Resolved issues are merged from each build's published list. Review the full release notes of "
        f"{to_version} for upgrade restrictions and important information before upgrading."
    ]
    markup = html_document(title, [(catalog_title, index_url)], contents, "".join(main), notes)
    return markup, document.warnings, len(rows)


# --------------------------------------------------------------------------- PDF


def find_chrome(explicit=None):
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return path
        raise DownloadError(f"Chrome executable not found: {explicit}")
    candidates = []
    if os.environ.get("AOS_CX_RN_CHROME"):
        candidates.append(Path(os.environ["AOS_CX_RN_CHROME"]).expanduser())
    if sys.platform == "darwin":
        for app, binary in (("Google Chrome", "Google Chrome"), ("Chromium", "Chromium"),
                            ("Microsoft Edge", "Microsoft Edge")):
            for root in (Path("/Applications"), Path.home() / "Applications"):
                candidates.append(root / f"{app}.app" / "Contents" / "MacOS" / binary)
        sidecars = sorted(
            (Path.home() / "Applications" / "aos-cx-docs-dldr").glob(
                "*/sidecars/chrome-headless-shell-mac-*/chrome-headless-shell"),
            reverse=True,
        )
        candidates.extend(sidecars)
    elif os.name == "nt":
        for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")):
            if base:
                candidates.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
                candidates.append(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def pdf_with_weasyprint(markup):
    from weasyprint import HTML
    from weasyprint.urls import URLFetcher
    fetcher = URLFetcher(allowed_protocols={"data"})
    return HTML(string=markup, url_fetcher=fetcher).write_pdf()


def pdf_with_chrome(markup, chrome):
    with tempfile.TemporaryDirectory(prefix="aos-cx-rn-") as folder:
        source = Path(folder) / "document.html"
        target = Path(folder) / "document.pdf"
        source.write_text(markup, encoding="utf-8")
        command = [
            str(chrome), "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-background-networking", "--disable-sync",
            "--disable-component-update", "--hide-scrollbars", f"--user-data-dir={Path(folder) / 'profile'}",
            "--no-pdf-header-footer", "--print-to-pdf-no-header", f"--print-to-pdf={target}", source.as_uri(),
        ]
        try:
            result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    timeout=300, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DownloadError(f"Chrome PDF rendering failed: {exc}") from exc
        if not target.is_file() or target.stat().st_size == 0:
            detail = result.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no output"]
            raise DownloadError(f"Chrome PDF rendering failed: {detail[0]}")
        return target.read_bytes()


def render_pdf(markup, engine="auto", chrome=None):
    if engine == "auto" and chrome:
        engine = "chrome"
    if engine in {"auto", "weasyprint"}:
        try:
            return pdf_with_weasyprint(markup)
        except (ImportError, OSError) as exc:
            if engine == "weasyprint":
                raise DownloadError("WeasyPrint and its system libraries are not available. See README.md.") from exc
        except Exception as exc:  # WeasyPrint raises assorted rendering errors
            raise DownloadError(f"WeasyPrint PDF rendering failed: {exc}") from exc
    executable = find_chrome(chrome)
    if executable is None:
        raise DownloadError(
            "No PDF engine found. Install Google Chrome, pass --chrome PATH, or install WeasyPrint "
            "(see README.md). You can also open the HTML and use Print → Save as PDF."
        )
    return pdf_with_chrome(markup, executable)


# --------------------------------------------------------------------------- output


def update_index(root):
    index = root / "index.html"
    if index.exists():
        try:
            head = index.read_text("utf-8", errors="replace")[:4096]
        except OSError:
            return None
        if f'name="generator" content="{GENERATOR}' not in head:
            return None
    groups = {}
    for path in root.glob("*/AOS-CX-*"):
        if path.is_file() and path.suffix.lower() in {".html", ".pdf"}:
            groups.setdefault(path.parent.name, []).append(path)

    def file_order(path):
        found = re.findall(r"\d{2}\.\d{2}\.\d{4}", path.name)
        return (version_key(found[-1]) if found else (0,), "delta" in path.name.lower(), path.suffix)

    sections = []
    for folder in sorted(groups, key=platform_order):
        items = "".join(
            f'<li><a href="{quote(folder)}/{quote(path.name)}">{escape(path.name)}</a></li>'
            for path in sorted(groups[folder], key=file_order, reverse=True)
        )
        sections.append(f"<section><h2>{escape(folder)}</h2><ul>{items}</ul></section>")
    body = "".join(sections) or "<p>No release notes have been saved yet.</p>"
    markup = html_document("AOS-CX release notes — local library", [], [], body)
    write_atomic(index, markup.encode("utf-8"))
    return index


def open_file(path):
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", str(path)], check=False)
        elif os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.run(["xdg-open", str(path)], check=False)
    except OSError as exc:
        print(f"Could not open {path}: {exc}", file=sys.stderr)


MANIFEST_NAME = ".aos-cx-rn-dldr.json"
GENERATED_STAMP = re.compile(r"(Local copy generated )[^<]*?( by )")
STATUS_TEXT = {
    "new": "saved",
    "updated": "updated (changed since the last download)",
    "unchanged": "up to date (no changes since the last download)",
}


def pdf_problem(engine="auto", chrome=None):
    """Return why PDFs cannot be rendered, or None; mirrors render_pdf's engine order."""
    if engine == "auto" and chrome:
        engine = "chrome"
    if engine in {"auto", "weasyprint"}:
        try:
            __import__("weasyprint")  # also fails when its system libraries are missing
            return None
        except (ImportError, OSError):
            if engine == "weasyprint":
                return "WeasyPrint and its system libraries are not available. See README.md."
    try:
        if find_chrome(chrome):
            return None
    except DownloadError as exc:
        return str(exc)
    return ("No PDF engine found. Install Google Chrome, pass --chrome PATH, or install WeasyPrint "
            "(see README.md). You can also open the HTML and use Print → Save as PDF.")


def ensure_pdf_engine(args):
    if args.format in {"pdf", "both"}:
        problem = pdf_problem(args.pdf_engine, args.chrome)
        if problem:
            raise DownloadError(problem)


def fingerprint(markup):
    """Content hash that ignores the generation timestamp, so unchanged notes are recognised."""
    stable = GENERATED_STAMP.sub(r"\1\2", markup, count=1)
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()


def load_manifest(folder):
    try:
        data = json.loads((folder / MANIFEST_NAME).read_text("utf-8"))
        if isinstance(data, dict) and isinstance(data.get("documents"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"documents": {}}


def file_digest(path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def download_stem(series, version):
    return f"AOS-CX-{series.slug}-{version}-Release-Notes"


def save_outputs(args, markup, folder, stem, source=""):
    """Write the requested formats unless the library already holds this exact content.

    Returns (status, paths) with status "new", "updated" or "unchanged". Paths
    are printed on stdout in every case so scripts can pick them up.
    """
    target = args.output_dir.expanduser() / folder
    formats = ("html", "pdf") if args.format == "both" else (args.format,)
    digest = fingerprint(markup)
    manifest = load_manifest(target)
    record = manifest["documents"].get(stem)
    same = isinstance(record, dict) and record.get("fingerprint") == digest
    outputs = dict(record.get("outputs") or {}) if same and isinstance(record.get("outputs"), dict) else {}
    paths, written, replaced = [], 0, False
    for extension in formats:
        path = target / f"{stem}.{extension}"
        paths.append(path.resolve())
        if same and outputs.get(extension) and outputs[extension] == file_digest(path):
            continue
        data = markup.encode("utf-8") if extension == "html" else render_pdf(markup, args.pdf_engine, args.chrome)
        replaced = replaced or path.exists()
        write_atomic(path, data)
        outputs[extension] = hashlib.sha256(data).hexdigest()
        written += 1
    if written:
        manifest["generator"] = f"{GENERATOR} {__version__}"
        manifest["documents"][stem] = {
            "fingerprint": digest, "outputs": outputs, "source": source,
            "saved": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        write_atomic(target / MANIFEST_NAME, json.dumps(manifest, indent=1, sort_keys=True).encode("utf-8"))
    for path in paths:
        print(path)
    status = "unchanged" if not written else "updated" if replaced else "new"
    return status, paths


def finish_outputs(args, paths, changed):
    root = args.output_dir.expanduser()
    if paths and not args.no_index and (changed or not (root / "index.html").exists()):
        index = update_index(root)
        if index:
            print(f"Library index: {index.resolve()}", file=sys.stderr)
    if args.open and paths:
        open_file(paths[0])


# --------------------------------------------------------------------------- interaction


class GoBack(Exception):
    """The user asked to return to the previous question."""


@dataclass
class Choice:
    value: object
    label: str
    disabled: str = ""  # why the choice cannot be selected; empty when it can
    hint: str = ""


class SelectModel:
    """Key handling and layout of an arrow-key menu, kept free of terminal I/O."""

    def __init__(self, title, choices, multiple=False, default=None, can_back=False, noun="item"):
        self.title, self.choices, self.multiple = title, list(choices), multiple
        self.can_back, self.noun = can_back, noun
        self.enabled = [index for index, choice in enumerate(self.choices) if not choice.disabled]
        if not self.enabled:
            raise DownloadError(f"{title}: nothing can be selected.")
        wanted = list(default or ()) if multiple else [default]
        self.checked = {index for index in self.enabled if multiple and self.choices[index].value in wanted}
        first = next((index for index in self.enabled if self.choices[index].value in wanted), None)
        self.cursor = self.enabled[0] if first is None else first
        self.offset, self.page, self.message = 0, 10, ""

    def _step(self, direction):
        position = self.enabled.index(self.cursor)
        self.cursor = self.enabled[(position + direction) % len(self.enabled)]

    def _jump(self, target):
        self.cursor = min(self.enabled, key=lambda index: (abs(index - target), index))

    def handle(self, key):
        """Apply one key; return ("accept", value), ("back", None), ("cancel", None) or None."""
        self.message = ""
        if key in {"esc", "ctrl-c", "ctrl-d"}:
            return "cancel", None
        if key == "left":
            if self.can_back:
                return "back", None
            self.message = "This is the first question."
        elif key in {"up", "k"}:
            self._step(-1)
        elif key in {"down", "j", "tab"}:
            self._step(1)
        elif key == "home":
            self.cursor = self.enabled[0]
        elif key == "end":
            self.cursor = self.enabled[-1]
        elif key == "pgup":
            self._jump(self.cursor - self.page)
        elif key == "pgdn":
            self._jump(self.cursor + self.page)
        elif key == " " and self.multiple:
            self.checked ^= {self.cursor}
        elif key == "a" and self.multiple:
            self.checked = set() if self.checked == set(self.enabled) else set(self.enabled)
        elif key in {"enter", "right"}:
            if not self.multiple:
                return "accept", self.choices[self.cursor].value
            if self.checked:
                return "accept", [self.choices[index].value for index in sorted(self.checked)]
            self.message = f"Select at least one {self.noun} (Space toggles, a selects all)."
        return None

    def summary(self):
        if not self.multiple:
            return self.choices[self.cursor].label
        labels = [self.choices[index].label for index in sorted(self.checked)]
        if len(labels) > 4:
            return f"{len(labels)} selected ({labels[0]} ... {labels[-1]})"
        return ", ".join(labels)

    def help(self):
        back = "  Left: back" if self.can_back else ""
        if self.multiple:
            return "Up/Down: move  Space: toggle  a: all  Enter/Right: continue" + back + "  Esc: cancel"
        return "Up/Down: move  Enter/Right: choose" + back + "  Esc: cancel"

    def lines(self, width=80, height=None):
        """Return (style, text) rows that fit in ``height`` terminal lines."""
        rows = [("title", f"? {self.title}")]
        count = len(self.choices)
        available = count if height is None else max(3, height - 2 - bool(self.message))
        size = count if count <= available else max(1, available - 2)
        self.page = max(1, size - 1)
        if self.cursor < self.offset:
            self.offset = self.cursor
        elif self.cursor >= self.offset + size:
            self.offset = self.cursor - size + 1
        self.offset = max(0, min(self.offset, count - size))
        end = self.offset + size
        if self.offset:
            rows.append(("muted", f"  ... {self.offset} earlier choices ..."))
        rows.extend(self._row(index) for index in range(self.offset, end))
        if end < count:
            rows.append(("muted", f"  ... {count - end} later choices ..."))
        if self.message:
            rows.append(("warn", f"  {self.message}"))
        rows.append(("muted", self.help()))
        return rows

    def _row(self, index):
        choice = self.choices[index]
        if choice.disabled:
            return "muted", f"  - {choice.label} (not selectable: {choice.disabled})"
        mark = ("[x] " if index in self.checked else "[ ] ") if self.multiple else ""
        hint = f"  ({choice.hint})" if choice.hint else ""
        if index == self.cursor:
            return "active", f"> {mark}{choice.label}{hint}"
        return "normal", f"  {mark}{choice.label}{hint}"


class TextModel:
    """Key handling of a one-line text question."""

    def __init__(self, title, default="", can_back=False, validate=None):
        self.title, self.value, self.can_back, self.validate = title, default, can_back, validate
        self.message = ""

    def handle(self, key):
        self.message = ""
        if key in {"esc", "ctrl-c", "ctrl-d"}:
            return "cancel", None
        if key == "left":
            if self.can_back:
                return "back", None
            self.message = "This is the first question."
        elif key == "backspace":
            self.value = self.value[:-1]
        elif key == "ctrl-u":
            self.value = ""
        elif key in {"enter", "right"}:
            value = self.value.strip()
            problem = "Type a value first." if not value else self.validate(value) if self.validate else None
            if not problem:
                return "accept", value
            self.message = problem
        elif len(key) == 1 and key.isprintable():
            self.value += key
        return None

    def summary(self):
        return self.value.strip()

    def lines(self, width=80, height=None):
        room = max(10, width - 4)
        shown = self.value if len(self.value) < room else "..." + self.value[-(room - 4):]
        back = "  Left: back" if self.can_back else ""
        rows = [("title", f"? {self.title}"), ("input", f"> {shown}_")]
        if self.message:
            rows.append(("warn", f"  {self.message}"))
        rows.append(("muted", "Type, then Enter/Right: continue  Backspace: delete" + back + "  Esc: cancel"))
        return rows


ESCAPE_KEYS = {
    b"\x1b[A": "up", b"\x1b[B": "down", b"\x1b[C": "right", b"\x1b[D": "left",
    b"\x1bOA": "up", b"\x1bOB": "down", b"\x1bOC": "right", b"\x1bOD": "left",
    b"\x1b[H": "home", b"\x1bOH": "home", b"\x1b[1~": "home", b"\x1b[7~": "home",
    b"\x1b[F": "end", b"\x1bOF": "end", b"\x1b[4~": "end", b"\x1b[8~": "end",
    b"\x1b[5~": "pgup", b"\x1b[6~": "pgdn", b"\x1b[Z": "up",
}
CONTROL_KEYS = {
    b"\r": "enter", b"\n": "enter", b"\x03": "ctrl-c", b"\x04": "ctrl-d",
    b"\x7f": "backspace", b"\x08": "backspace", b"\x15": "ctrl-u", b"\t": "tab",
}


def read_key(fd, timeout=0.05):
    """Read one key press from a terminal in non-canonical mode and name it."""
    first = os.read(fd, 1)
    if not first:
        return "ctrl-d"
    if first == b"\x1b":
        sequence = first
        while len(sequence) < 8 and select_module.select([fd], [], [], timeout)[0]:
            sequence += os.read(fd, 1)
            if len(sequence) == 2 and sequence[1:] not in (b"[", b"O"):
                break
            if len(sequence) >= 3 and (sequence[-1:].isalpha() or sequence[-1:] == b"~"):
                break
        return "esc" if sequence == first else ESCAPE_KEYS.get(sequence, "unknown")
    if first in CONTROL_KEYS:
        return CONTROL_KEYS[first]
    lead = first[0]
    if lead < 0x20:
        return "unknown"
    if lead >= 0xC0:
        data, needed = first, 1 + (lead >= 0xE0) + (lead >= 0xF0)
        while needed and select_module.select([fd], [], [], timeout)[0]:
            data += os.read(fd, 1)
            needed -= 1
        return data.decode("utf-8", "replace")
    return first.decode("latin-1")


class TerminalUI:
    """Arrow-key prompts drawn on stderr, like the Go aos-cx-docs-dldr.

    Answered questions stay on screen as "✔ Question: answer" lines; going
    back erases the last one. Keyboard echo is off while the UI is open so
    stray keys cannot shift the redrawn lines.
    """

    interactive = True
    STYLES = {"title": "1", "active": "1;36", "muted": "2", "warn": "33", "done": "32", "input": "1"}

    def __init__(self, fd=None, out=None):
        self.fd = sys.stdin.fileno() if fd is None else fd
        self.out = out or sys.stderr
        self.color = "NO_COLOR" not in os.environ
        self.answers, self.drawn = [], 0
        self.can_back, self.used, self.prompts = False, False, 0
        self.committed = self.closed = False
        self.original = termios.tcgetattr(self.fd)
        self._mode(raw=False)

    def _mode(self, raw, flush=False):
        attrs = copy.deepcopy(self.original)
        attrs[3] &= ~termios.ECHO
        if raw:
            attrs[3] &= ~(termios.ICANON | termios.ISIG | termios.IEXTEN)
            attrs[0] &= ~(termios.IXON | termios.ICRNL)
            attrs[6][termios.VMIN], attrs[6][termios.VTIME] = 1, 0
        termios.tcsetattr(self.fd, termios.TCSAFLUSH if flush else termios.TCSADRAIN, attrs)

    def _size(self):
        try:
            size = os.get_terminal_size(self.out.fileno())
            return max(20, size.columns), max(8, size.lines)
        except (OSError, ValueError):
            return 80, 24

    def _style(self, style, text):
        code = self.STYLES.get(style)
        return f"\x1b[{code}m{text}\x1b[0m" if code and self.color else text

    def _paint(self, rows):
        width, _ = self._size()
        rows = [("done", f"✔ {answer}") for answer in self.answers] + list(rows)
        parts = [f"\r\x1b[{self.drawn}A" if self.drawn else "\r", "\x1b[J"]
        for style, text in rows:
            if len(text) > width - 1:
                text = text[:max(1, width - 4)] + "..."
            parts.append(self._style(style, text) + "\n")
        self.out.write("".join(parts))
        self.out.flush()
        self.drawn = len(rows)

    def _run(self, model):
        self.used = True
        self._mode(raw=True, flush=True)
        self.out.write("\x1b[?25l")
        try:
            while True:
                width, height = self._size()
                self._paint(model.lines(width - 1, height - len(self.answers) - 1))
                result = model.handle(read_key(self.fd))
                if result:
                    break
        finally:
            self.out.write("\x1b[?25h")
            self._mode(raw=False)
        kind, value = result
        if kind == "cancel":
            self._paint([])
            raise KeyboardInterrupt
        if kind == "back":
            self._paint([])
            raise GoBack
        self.prompts += 1
        self.answers.append(f"{model.title}: {model.summary()}")
        self._paint([])
        return value

    def select(self, title, choices, default=None, multiple=False, back=None, noun="item"):
        can_back = self.can_back if back is None else back
        return self._run(SelectModel(title, choices, multiple, default, can_back, noun))

    def text(self, title, default="", validate=None, back=None):
        can_back = self.can_back if back is None else back
        return self._run(TextModel(title, default, can_back, validate))

    def status(self, text):
        if self.committed:
            print(text, file=self.out)
        else:
            self._paint([("muted", text)])

    def retract(self):
        if self.answers:
            self.answers.pop()
        self._paint([])

    def commit(self):
        """Leave the answers on screen and stop managing them."""
        if self.drawn or self.answers:
            self._paint([])
        self.answers, self.drawn, self.committed = [], 0, True

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.commit()
        finally:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.original)
            self.out.write("\x1b[?25h")
            self.out.flush()


def parse_numbers(text, count):
    numbers = set()
    for part in re.split(r"[,\s]+", text.strip()):
        if not part:
            continue
        match = re.fullmatch(r"(\d{1,4})(?:-(\d{1,4}))?", part)
        if not match:
            return None
        low, high = int(match[1]), int(match[2] or match[1])
        if not 1 <= low <= high <= count:
            return None
        numbers.update(range(low, high + 1))
    return sorted(numbers) or None


class PlainUI:
    """Numbered prompts for terminals without arrow keys (or AOS_CX_RN_PLAIN_MENUS=1)."""

    interactive = True

    def __init__(self, stdin=None, out=None):
        self.inp, self.out = stdin or sys.stdin, out or sys.stderr
        self.can_back, self.used, self.prompts = False, False, 0

    def _ask(self, question, can_back):
        while True:
            self.out.write(question)
            self.out.flush()
            line = self.inp.readline()
            if not line:
                raise EOFError
            answer = line.strip()
            if answer.lower() in {"q", "quit", "exit"}:
                raise KeyboardInterrupt
            if answer.lower() not in {"b", "back"}:
                return answer
            if can_back:
                raise GoBack
            print("This is the first question.", file=self.out)

    def select(self, title, choices, default=None, multiple=False, back=None, noun="item"):
        can_back = self.can_back if back is None else back
        enabled = {number for number, choice in enumerate(choices, 1) if not choice.disabled}
        if not enabled:
            raise DownloadError(f"{title}: nothing can be selected.")
        wanted = list(default or ()) if multiple else [default]
        defaults = [number for number in sorted(enabled) if choices[number - 1].value in wanted]
        self.used = True
        print(title, file=self.out)
        for number, choice in enumerate(choices, 1):
            if choice.disabled:
                print(f"  {number:2}. {choice.label} (not selectable: {choice.disabled})", file=self.out)
            else:
                print(f"  {number:2}. {choice.label}" + (f"  ({choice.hint})" if choice.hint else ""), file=self.out)
        question = ("Numbers, e.g. 1,3-5 or all" if multiple else "Number")
        question += (", b = back" if can_back else "") + ", q = quit"
        question += f" [{','.join(map(str, defaults))}]: " if defaults else ": "
        while True:
            answer = self._ask(question, can_back)
            if not answer and defaults:
                picked = defaults
            elif multiple and answer.lower() == "all":
                picked = sorted(enabled)
            else:
                picked = parse_numbers(answer, len(choices))
            if picked and set(picked) <= enabled and (multiple or len(picked) == 1):
                break
            print(f"Choose {'one or more' if multiple else 'one'} of the selectable numbers.", file=self.out)
        self.prompts += 1
        values = [choices[number - 1].value for number in picked]
        return values if multiple else values[0]

    def text(self, title, default="", validate=None, back=None):
        can_back = self.can_back if back is None else back
        self.used = True
        question = f"{title}" + (f" [{default}]" if default else "") + (" (b = back, q = quit): " if can_back else " (q = quit): ")
        while True:
            answer = self._ask(question, can_back) or default
            problem = "Type a value first." if not answer else validate(answer) if validate else None
            if not problem:
                self.prompts += 1
                return answer
            print(problem, file=self.out)

    def status(self, text):
        print(text, file=self.out)

    def retract(self):
        pass

    def commit(self):
        pass

    def close(self):
        pass


class BatchUI:
    """Non-interactive runs: every missing value is an error."""

    interactive = False

    def __init__(self):
        self.can_back, self.used, self.prompts = False, False, 0

    def select(self, title, *args, **kwargs):
        raise DownloadError(f"{title}: a value is required in non-interactive mode.")

    text = select

    def status(self, text):
        pass

    def retract(self):
        pass

    def commit(self):
        pass

    def close(self):
        pass


def make_ui(interactive):
    if not interactive:
        return BatchUI()
    if (termios is None or os.environ.get("AOS_CX_RN_PLAIN_MENUS") or os.environ.get("TERM") == "dumb"
            or not sys.stderr.isatty()):
        return PlainUI()
    try:
        return TerminalUI()
    except (OSError, termios.error):
        return PlainUI()


def progress(done, total, prefix):
    if sys.stderr.isatty():
        print(f"\r{prefix} {done}/{total}", end="" if done < total else "\n", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- questions


OTHER_BUILD = "\0other"


class Wizard:
    """Asks only for what the command line left open; Left returns to the previous question.

    Earlier answers are kept as defaults when the user goes back, as in the Go
    aos-cx-docs-dldr. In non-interactive runs a missing value is an error.
    """

    def __init__(self, args, client, ui, catalog):
        self.args, self.client, self.ui, self.catalog = args, client, ui, catalog
        self.task = "search" if args.search else "delta" if args.from_version else None
        if self.task is None and (args.platform or args.version or args.all or not ui.interactive):
            self.task = "download"
        self.fixed_task = self.task is not None
        self.term = args.search
        self.series, self.title, self.branches = None, "", {}
        self.branch, self.builds = None, {}
        self.mode, self.picked = None, []
        self.target = self.source = self.scope = None
        self.format = args.format
        self._indexes, self._overviews, self._pdf = {}, {}, None

    def run(self):
        steps = [self.ask_task, self.ask_term, self.ask_series, self.ask_branch, self.ask_builds,
                 self.ask_build_list, self.ask_target, self.ask_source, self.ask_scope, self.ask_format]
        history, position = [], 0
        while position < len(steps):
            self.ui.can_back = bool(history)
            before = self.ui.prompts
            try:
                steps[position]()
            except GoBack:
                position = history.pop()
                self.ui.retract()
                continue
            if self.ui.prompts != before:
                history.append(position)
            position += 1
        self.ui.commit()
        return self

    # -- data

    def index(self, series):
        if series.slug not in self._indexes:
            self.ui.status(f"Checking the {series.slug} release-note index with HPE...")
            self._indexes[series.slug] = series_index(self.client, series)
        return self._indexes[series.slug]

    def overview(self):
        """Builds of every branch of the series; a branch whose page fails maps to its error."""
        slug = self.series.slug
        if slug not in self._overviews:
            branches = sorted_versions(self.branches)
            self.ui.status(f"Checking {len(branches)} branches of {slug} with HPE...")

            def load(branch):
                try:
                    return branch_builds(self.client, self.series, branch, self.branches[branch])
                except DownloadError as exc:
                    return exc

            self._overviews[slug] = dict(zip(branches, parallel_map(load, branches, self.client.workers)))
        return self._overviews[slug]

    def saved_versions(self, versions):
        folder = self.args.output_dir.expanduser() / self.series.slug
        return {version for version in versions if any(
            (folder / f"{download_stem(self.series, version)}.{extension}").is_file() for extension in ("html", "pdf"))}

    # -- questions

    def ask_task(self):
        if self.fixed_task:
            return
        self.task = self.ui.select("Task", [
            Choice("download", "Download release notes (HTML/PDF)"),
            Choice("delta", "Upgrade delta: resolved issues between two builds of one branch"),
            Choice("search", "Search bug IDs or keywords in Resolved/Known Issues"),
        ], default=self.task)

    def ask_term(self):
        if self.task != "search" or self.args.search:
            return
        self.term = self.ui.text("Bug ID(s) or keywords", default=self.term or "", validate=self._term_problem)

    def _term_problem(self, text):
        try:
            make_matcher(text, self.args.regex)
        except DownloadError as exc:
            return str(exc)
        return None

    def ask_series(self):
        if self.args.platform:
            self.series = resolve_platform(self.args.platform, self.catalog)
        else:
            choices = [Choice(series, ", ".join(series.platforms),
                              hint=f"series {series.slug}" if series.slug != series.platforms[0] else "")
                       for series in unique_series(self.catalog)]
            self.series = self.ui.select("Switch series", choices, default=self.series)
        self.title, self.branches = self.index(self.series)

    def ask_branch(self):
        if self.task not in {"download", "delta"}:
            return
        given = self.args.version or self.args.from_version
        if given:
            self.branch = branch_of(given)
            self.builds = branch_builds_checked(self.client, self.series, self.branches, self.branch)
            version = self.args.version
            if version and BUILD_ARG.fullmatch(version) and version not in self.builds:
                raise DownloadError(f"Build {version} is not listed for {self.series.slug}. Use --list --platform "
                                    f"{self.series.platforms[0]} --version {self.branch} to see the builds.")
            return
        if not self.ui.interactive:
            raise DownloadError("Firmware branch: a value is required in non-interactive mode.")
        overview = self.overview()
        choices = []
        for branch in sorted_versions(self.branches):
            found = overview[branch]
            if isinstance(found, DownloadError):
                choices.append(Choice(branch, branch, disabled="HPE's branch page could not be read"))
                continue
            versions = sorted_versions(found)
            hint = f"{len(versions)} build{'s' if len(versions) != 1 else ''}, newest {versions[0]}"
            too_few = "only one build is listed" if self.task == "delta" and len(versions) < 2 else ""
            choices.append(Choice(branch, branch, disabled=too_few, hint=hint))
        self.branch = self.ui.select("Firmware branch", choices, default=self.branch)
        self.builds = overview[self.branch]

    def ask_builds(self):
        if self.task != "download":
            return
        versions = sorted_versions(self.builds)
        if self.args.version and BUILD_ARG.fullmatch(self.args.version):
            self.mode, self.picked = "one", [self.args.version]
        elif self.args.all:
            self.mode, self.picked = "all", versions
        elif not self.ui.interactive:
            self.mode, self.picked = "newest", versions[:1]
            print(f"Using the newest build in {self.branch}: {versions[0]} (add --all for every build)",
                  file=sys.stderr)
        elif len(versions) == 1:
            self.mode, self.picked = "newest", versions
        else:
            saved = self.saved_versions(versions)
            self.mode = self.ui.select("Builds", [
                Choice("newest", f"Newest build: {versions[0]}", hint="in the library" if versions[0] in saved else ""),
                Choice("all", f"All {len(versions)} builds of {self.branch}",
                       hint=f"{len(saved)} already in the library are rechecked" if saved else ""),
                Choice("pick", "Choose builds..."),
            ], default=self.mode)
            if self.mode == "newest":
                self.picked = versions[:1]
            elif self.mode == "all":
                self.picked = versions

    def ask_build_list(self):
        if self.task != "download" or self.mode != "pick":
            return
        versions = sorted_versions(self.builds)
        saved = self.saved_versions(versions)
        choices = [Choice(version, version, hint="in the library" if version in saved else "") for version in versions]
        self.picked = self.ui.select("Select builds", choices, default=[v for v in self.picked if v in self.builds],
                                     multiple=True, noun="build")

    def ask_target(self):
        if self.task != "delta":
            return
        if self.args.version:
            self.target = self.args.version
            return
        versions = sorted_versions(self.builds)
        floor = self.args.from_version
        candidates = [v for v in versions if version_key(v) > version_key(floor)] if floor else versions[:-1]
        if not candidates:
            raise DownloadError(f"No builds newer than {floor or versions[-1]} are listed in branch {self.branch}.")
        self.target = self.ui.select("Target build (upgrade to)", [Choice(v, v) for v in candidates],
                                     default=self.target)

    def ask_source(self):
        if self.task != "delta":
            return
        if self.args.from_version:
            self.source = self.args.from_version
            return
        older = [v for v in sorted_versions(self.builds) if version_key(v) < version_key(self.target)]
        choices = [Choice(v, v) for v in older] + [Choice(OTHER_BUILD, "Other build (type it)...")]
        while True:
            default = self.source if self.source in older else OTHER_BUILD if self.source else None
            value = self.ui.select("Current build (upgrade from)", choices, default=default)
            if value != OTHER_BUILD:
                self.source = value
                return
            self.ui.retract()
            try:
                self.source = self.ui.text("Current build (upgrade from)", default=self.source or "",
                                           validate=self._source_problem, back=True)
                return
            except GoBack:
                continue

    def _source_problem(self, text):
        if not BUILD_ARG.fullmatch(text):
            return "Type a full build such as 10.16.1030."
        if branch_of(text) != self.branch:
            return f"The build must be in branch {self.branch}."
        if version_key(text) >= version_key(self.target):
            return f"The build must be older than {self.target}."
        return None

    def ask_scope(self):
        if self.task != "search":
            return
        if self.args.version or not self.ui.interactive:
            self.scope = self.args.version
            return
        overview = self.overview()
        total = sum(len(found) for found in overview.values() if not isinstance(found, DownloadError))
        choices = [Choice("all", "All branches", hint=f"{total} builds")]
        for branch in sorted_versions(self.branches):
            found = overview[branch]
            if isinstance(found, DownloadError):
                choices.append(Choice(branch, f"Branch {branch}", disabled="HPE's branch page could not be read"))
            else:
                choices.append(Choice(branch, f"Branch {branch}", hint=f"{len(found)} builds"))
        scope = self.ui.select("Search scope", choices, default=self.scope or "all")
        self.scope = None if scope == "all" else scope

    def ask_format(self):
        if self.task not in {"download", "delta"}:
            return
        if self.args.format or not self.ui.used:
            self.format = self.args.format or "html"
            return
        if self._pdf is None:
            self._pdf = pdf_problem(self.args.pdf_engine, self.args.chrome) or ""
        reason = "no PDF engine found; install Chrome or WeasyPrint" if self._pdf else ""
        self.format = self.ui.select("Output format", [
            Choice("html", "HTML", hint="one self-contained file"),
            Choice("pdf", "PDF", disabled=reason),
            Choice("both", "HTML and PDF", disabled=reason),
        ], default=self.format or "html")


# --------------------------------------------------------------------------- commands


def list_series(catalog, as_json):
    series_list = unique_series(catalog)
    if as_json:
        print(json.dumps([{"series": s.slug, "platforms": list(s.platforms), "url": s.url} for s in series_list], indent=2))
        return
    for series in series_list:
        note = f"  (series: {series.slug})" if series.slug != series.platforms[0] else ""
        print(f"{', '.join(series.platforms)}{note}")


def list_versions(args, client, series):
    _, branches = series_index(client, series)
    if not args.version:
        print("\n".join(sorted_versions(branches)))
        return
    builds = branch_builds_checked(client, series, branches, branch_of(args.version))
    if BUILD_ARG.fullmatch(args.version):
        if args.version not in builds:
            raise DownloadError(f"Build {args.version} is not listed for {series.slug}.")
        print(f"{args.version}\t{builds[args.version]}")
    else:
        print("\n".join(sorted_versions(builds)))


def branch_builds_checked(client, series, branches, branch):
    if branch not in branches:
        raise DownloadError(f"Branch {branch} is not listed for {series.slug}. "
                            f"Listed: {', '.join(sorted_versions(branches))}")
    return branch_builds(client, series, branch, branches[branch])


def run_download(args, client, plan):
    series, versions, builds = plan.series, plan.picked, plan.builds
    args.format = plan.format
    ensure_pdf_engine(args)
    label_text = series_label(plan.title, series)
    total = len(versions)

    def prepare(version):
        topics = get_topics(client, builds[version], series.scope, version, ttl=TTL_DOWNLOAD)
        return build_markup(client, topics, label_text, version, plan.title, series.url)

    if total > 1:
        print(f"Downloading {total} builds of {series.slug} {plan.branch} ({versions[0]} ... {versions[-1]}).",
              file=sys.stderr)
    counts = {"new": 0, "updated": 0, "unchanged": 0}
    failures, paths = [], []
    # One build is prepared in the background while the previous one is saved (or rendered to PDF).
    pool = ThreadPoolExecutor(max_workers=1)
    finished = False
    try:
        pending = {0: pool.submit(prepare, versions[0])}
        for number, version in enumerate(versions):
            if number + 1 < total:
                pending[number + 1] = pool.submit(prepare, versions[number + 1])
            prefix = f"[{number + 1}/{total}] {version}" if total > 1 else version
            try:
                markup, warnings = pending.pop(number).result()
                status, saved = save_outputs(args, markup, series.slug, download_stem(series, version), builds[version])
            except DownloadError as exc:
                if total == 1:
                    raise
                failures.append(version)
                print(f"{prefix}: failed: {exc}", file=sys.stderr)
                continue
            counts[status] += 1
            paths.extend(saved)
            print(f"{prefix}: {STATUS_TEXT[status]}", file=sys.stderr)
            for warning in sorted(warnings):
                print(f"Image could not be embedded: {warning}", file=sys.stderr)
        finished = True
    finally:
        if not finished and hasattr(client, "cancel"):
            client.cancel()  # stop the build being prefetched
        pool.shutdown(wait=False, cancel_futures=True)
    finish_outputs(args, paths, counts["new"] + counts["updated"] > 0)
    if total > 1:
        print(f"Done: {counts['new']} new, {counts['updated']} updated, {counts['unchanged']} up to date"
              + (f", {len(failures)} failed." if failures else "."), file=sys.stderr)
    if failures:
        raise DownloadError(f"{len(failures)} of {total} builds failed: {', '.join(failures)}")


def run_delta(args, client, plan):
    series, builds, branch = plan.series, plan.builds, plan.branch
    from_version, to_version = plan.source, plan.target
    if branch_of(from_version) != branch_of(to_version):
        raise DownloadError(
            f"--from {from_version} and --version {to_version} are in different branches. Delta reports "
            "cover one branch; use --search BUG_ID to check a specific fix across branches."
        )
    if version_key(from_version) >= version_key(to_version):
        raise DownloadError(f"--from {from_version} must be older than --version {to_version}.")
    included = [v for v in sorted_versions(builds, reverse=False)
                if version_key(from_version) < version_key(v) <= version_key(to_version)]
    args.format = plan.format
    ensure_pdf_engine(args)

    def fetch(version):
        kinds = {"resolved", "enhancements"} | ({"known"} if version == to_version else set())
        topics = get_topics(client, builds[version], series.scope, version,
                            select=lambda text: section_kind(text) in kinds, ttl=TTL_DOWNLOAD)
        return version, builds[version], topics

    print(f"Collecting {len(included)} build(s) of {branch}: {', '.join(included)}", file=sys.stderr)
    per_build = parallel_map(fetch, included, client.workers)
    markup, warnings, count = delta_markup(client, series_label(plan.title, series), plan.title, series.url,
                                           from_version, to_version, per_build)
    print(f"{count} resolved issue(s) between {from_version} and {to_version}.", file=sys.stderr)
    stem = f"AOS-CX-{series.slug}-{from_version}-to-{to_version}-Delta"
    status, paths = save_outputs(args, markup, series.slug, stem, series.url)
    print(f"Delta {from_version} -> {to_version}: {STATUS_TEXT[status]}", file=sys.stderr)
    for warning in sorted(warnings):
        print(f"Image could not be embedded: {warning}", file=sys.stderr)
    finish_outputs(args, paths, status != "unchanged")


def run_search(args, client, plan):
    matcher = make_matcher(plan.term, args.regex)
    sections = set(args.section or ["resolved", "known"])
    series, branches, version = plan.series, plan.branches, plan.scope
    if version:
        builds = branch_builds_checked(client, series, branches, branch_of(version))
        if BUILD_ARG.fullmatch(version):
            if version not in builds:
                raise DownloadError(f"Build {version} is not listed for {series.slug}.")
            builds = {version: builds[version]}
        targets = builds
    else:
        targets = {}
        for branch, found in plan.overview().items():
            if isinstance(found, DownloadError):
                print(f"Note: branch {branch} was skipped: {found}", file=sys.stderr)
            else:
                targets.update(found)

    done = [0]
    lock = threading.Lock()

    def scan(item):
        build, url = item
        topics = get_topics(client, url, series.scope, build, select=lambda text: section_kind(text) in sections,
                            ttl=TTL_SEARCH)
        present = {section_kind(topic.part) for topic in topics if topic.depth}
        found = [issue for topic in topics if topic.depth and section_kind(topic.part) in sections
                 for issue in extract_issues(topic, build, section_kind(topic.part)) if matcher(issue)]
        with lock:
            done[0] += 1
            progress(done[0], len(targets), "Searching builds")
        return build, found, sections - present

    results = parallel_map(scan, sorted(targets.items(), key=lambda item: version_key(item[0])), client.workers)
    issues = [issue for _, found, _ in results for issue in found]
    issues.sort(key=lambda issue: (version_key(issue.build), issue.section, issue.bug_ids))
    missing = {build: gaps for build, _, gaps in results if gaps}
    if args.json:
        print(json.dumps([issue.as_dict(series.slug) for issue in issues], indent=2, ensure_ascii=False))
    else:
        print_search(issues, plan.term, series, len(targets))
    if missing and not args.json:
        names = ", ".join(sorted_versions(missing, reverse=False))
        print(f"Note: some sections were not published for: {names}", file=sys.stderr)
    if getattr(client, "cache_hits", 0) and not args.refresh:
        print("Search reused pages checked within the last 24 hours; add --refresh to check them all now.",
              file=sys.stderr)


def print_search(issues, term, series, build_count):
    width = max(80, shutil.get_terminal_size((120, 20)).columns)
    print(f"{len(issues)} match(es) for {term!r} in {build_count} build(s) of {series.slug}.")
    if not issues:
        return
    fixed_width = 11 + 10 + 9 + 24
    room = max(20, width - fixed_width - 4)
    print(f"{'Build':<11}{'Section':<10}{'Bug ID':<9}{'Category':<24}Description")
    for issue in issues:
        text = issue.description
        if len(text) > room:
            text = text[:room - 1] + "…"
        category = issue.category if len(issue.category) <= 23 else issue.category[:22] + "…"
        section = {"resolved": "Resolved", "known": "Known", "caveats": "Caveat"}.get(issue.section, issue.section)
        print(f"{issue.build:<11}{section:<10}{','.join(issue.bug_ids) or '-':<9}{category:<24}{text}")
    by_bug = {}
    for issue in issues:
        for bug in issue.bug_ids:
            by_bug.setdefault(bug, {}).setdefault(issue.section, []).append(issue.build)
    if 0 < len(by_bug) <= 10:
        print()
        for bug, sections in by_bug.items():
            parts = [f"{SECTION_TITLES.get(kind, kind).split()[0].lower()} in {', '.join(builds)}"
                     for kind, builds in sections.items()]
            print(f"Bug {bug}: " + "; ".join(parts))


def run(args, client, ui):
    catalog = series_catalog(client)
    if args.list:
        if args.platform:
            list_versions(args, client, resolve_platform(args.platform, catalog))
        else:
            list_series(catalog, args.json)
        return
    source = "loaded from the local cache (offline)" if getattr(client, "offline", False) else "checked with HPE"
    print(f"Catalog {source}: {len(unique_series(catalog))} switch series.", file=sys.stderr)
    try:
        plan = Wizard(args, client, ui, catalog).run()
        if plan.task == "search":
            run_search(args, client, plan)
        elif plan.task == "delta":
            run_delta(args, client, plan)
        else:
            run_download(args, client, plan)
    finally:
        ui.commit()
        summary = network_summary(client)
        if summary:
            print(summary, file=sys.stderr)


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Examples:\n"
               "  %(prog)s                     (menus: arrows move, Enter/Right choose, Left back)\n"
               "  %(prog)s --platform 6400 --version 10.16.1060 --format both\n"
               "  %(prog)s --platform 6400 --version 10.16 --all\n"
               "  %(prog)s --platform 6400 --from 10.16.1030 --version 10.16.1060\n"
               "  %(prog)s --platform 6400 --search 434235\n"
               "  %(prog)s --platform 8360 --version 10.16 --search 'vsx lag'",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--platform", "-p", metavar="SERIES", help="switch series, e.g. 6400, 6300L, 8360, 9300S")
    parser.add_argument("--version", metavar="VERSION", help="firmware branch (10.16) or full build (10.16.1060)")
    parser.add_argument("--all", action="store_true",
                        help="download every build of the --version branch (unchanged files are skipped)")
    parser.add_argument("--from", dest="from_version", metavar="BUILD",
                        help="upgrade delta: resolved issues after BUILD up to --version (same branch)")
    parser.add_argument("--search", metavar="TERM", help="bug ID(s) or keywords to find in Resolved/Known Issues")
    parser.add_argument("--section", action="append", choices=("resolved", "known", "caveats"),
                        help="search sections (repeatable; default: resolved and known)")
    parser.add_argument("--regex", action="store_true", help="treat --search TERM as a regular expression")
    parser.add_argument("--list", action="store_true", help="list series, branches, or builds")
    parser.add_argument("--json", action="store_true", help="JSON output for --list and --search")
    parser.add_argument("--format", choices=("html", "pdf", "both"), help="output format (default: html in scripts)")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT,
                        help=f"library folder (default: {DEFAULT_OUTPUT}); files go to a series subfolder")
    parser.add_argument("--no-index", action="store_true", help="do not update index.html in the output folder")
    parser.add_argument("--open", action="store_true", help="open the saved file when done")
    parser.add_argument("--pdf-engine", choices=("auto", "weasyprint", "chrome"), default="auto",
                        help="PDF renderer (default: WeasyPrint if installed, otherwise Chrome)")
    parser.add_argument("--chrome", metavar="PATH", help="Chrome/Chromium/Edge executable for PDF rendering")
    parser.add_argument("--refresh", action="store_true",
                        help="check every cached page with HPE now, including search pages and images")
    parser.add_argument("--offline", action="store_true", help="use only cached pages; do not contact HPE")
    parser.add_argument("--no-cache", action="store_true", help="do not read or write the page cache")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="parallel requests, 1-8 (default: 4)")
    parser.add_argument("--no-input", action="store_true", help="never prompt; fail when a value is missing")
    parser.add_argument("--tool-version", action="version", version=f"%(prog)s {__version__}")
    return parser


def validate(parser, args):
    for name in ("version", "from_version"):
        value = getattr(args, name)
        if value and not VERSION_ARG.fullmatch(value):
            parser.error(f"--{name.replace('_version', '')} must look like 10.16 or 10.16.1060")
    if args.from_version and not BUILD_ARG.fullmatch(args.from_version):
        parser.error("--from needs a full build such as 10.16.1030")
    if args.from_version and args.version and not BUILD_ARG.fullmatch(args.version):
        parser.error("--from needs --version as a full build such as 10.16.1060")
    if args.all and (args.from_version or args.search or args.list):
        parser.error("--all cannot be combined with --from, --search, or --list")
    if args.all and args.version and BUILD_ARG.fullmatch(args.version):
        parser.error("--all needs --version as a branch such as 10.16, not a single build")
    if args.search and args.from_version:
        parser.error("--search cannot be combined with --from")
    if args.list and (args.search or args.from_version or args.format):
        parser.error("--list cannot be combined with --search, --from, or --format")
    if args.search and args.format:
        parser.error("--search prints results; use --json for machine-readable output")
    if args.json and not (args.list or args.search):
        parser.error("--json works with --list or --search")
    if (args.section or args.regex) and not args.search:
        parser.error("--section and --regex need --search")
    if args.offline and (args.no_cache or args.refresh):
        parser.error("--offline cannot be combined with --no-cache or --refresh")
    if not 1 <= args.workers <= 8:
        parser.error("--workers must be between 1 and 8")


def main(argv=None, client_factory=None, ui=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    validate(parser, args)
    interactive = sys.stdin.isatty() and sys.stdout.isatty() and not args.no_input
    client = None
    try:
        ui = ui or make_ui(interactive)
        try:
            if client_factory is None:
                cache = None if args.no_cache else Cache(default_cache_dir())
                client = HPEClient(cache, offline=args.offline, refresh=args.refresh, workers=args.workers)
            else:
                client = client_factory(args)
            run(args, client, ui)
        finally:
            ui.close()
    except (DownloadError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        if hasattr(client, "cancel"):
            client.cancel()  # stops background fetches at their next request
        print("\nCancelled.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
