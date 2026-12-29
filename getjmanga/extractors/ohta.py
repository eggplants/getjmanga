"""Ohta Web Comic (太田出版): work pages on the publisher's site, episodes on YONDEMILL or in the publisher's Bibi.

The publisher's site has no episode pages of its own. A work page at
`https://webcomic.ohtabooks.com/<slug>/` lists its episodes, numbered --
oldest first once the work is over, newest first while it runs -- and a free
one opens in one of two readers; an expired one has no link at all (or
points at a shop).

An `openBook('<id>')` button opens
`https://www.yondemill.jp/contents/<id>?view=1` in a new window. Reading the
content is `viewers/yondemill.py`'s: the content page, the `?view=1` stub that
opens the SpeedBinb reader, the pages. A paid book opens on its free trial
pages only, and `metadata["shop_url"]` then names the shop. Signing in to
YONDEMILL sits behind reCAPTCHA, so there is no `login()`.

A link to `https://www.ohtabooks.com/viewer/open/?book=<name>.epub` opens
Bibi, an EPUB reader, on `/viewer/bookshelf/<name>.epub`: a fixed-layout
EPUB, one page image per spine document, nothing scrambled. Bibi reads the
zip a range at a time -- the directory at its end, then the files it shows --
and so does `RangedFile`, so an episode is read without downloading the book
and a page costs one request. Neither the reader nor the book names the work
page, so it is guessed from the book's name (`<slug>-<episode>_<revision>.epub`)
and taken only when it lists the book.
"""

from __future__ import annotations

import os
import posixpath
import re
import zipfile
from dataclasses import dataclass
from http import HTTPStatus
from io import BytesIO
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urljoin, urlparse
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup
from bs4.element import Tag
from PIL import Image

from getjmanga.errors import NotAnEpisodePageError, UnsupportedUrlError
from getjmanga.extractor import Episode, Extractor, Page, neighbours, numbered, ordinal, published_on
from getjmanga.viewers import yondemill
from getjmanga.viewers.speedbinb import split_title
from getjmanga.viewers.yondemill import CONTENT_HOST, Content, content_url

if TYPE_CHECKING:
    from collections.abc import Callable

    from httpx2 import Client, Response

#: Where the publisher's work pages are.
WORK_HOST = "webcomic.ohtabooks.com"
#: Where the publisher's own reader is.
VIEWER_HOST = "www.ohtabooks.com"
#: Where the reader's preset (`presets/default.js`: `"bookshelf": "../../bookshelf"`) keeps its books.
BOOKSHELF = f"https://{VIEWER_HOST}/viewer/bookshelf/"
# A work page: one path segment, but not the archive listing.
_WORK_PATH = re.compile(r"^/(?!list/?$)(?P<slug>[\w.-]+)/?$")
# The `openBook('<id>')` handler the work page opens an episode with.
_OPEN_BOOK = re.compile(r"openBook\(\s*['\"](?P<id>\d+)['\"]\s*\)")
# The reader, which `?book=` opens on a file of its bookshelf.
_VIEWER_PATH = re.compile(r"^/viewer/open/(?:index\.html)?$")
# A file on the bookshelf.
_BOOK = re.compile(r"^[\w.-]+\.epub$")
# The way the bookshelf names an episode: `<work slug>-<episode>_<revision>.epub`.
_BOOK_OF_WORK = re.compile(r"^(?P<slug>[\w.-]+)-\d+(?:_\w+)?\.epub$")
# The elements an EPUB's package document describes the book with.
_DC = "{http://purl.org/dc/elements/1.1/}"
# The attribute an SVG `<image>` names its file with.
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
# How much of the end of a book the first request asks for: the zip's directory and, the
# way these books are packed, the package and page documents written just before it.
_TAIL = 1 << 17


@dataclass(frozen=True)
class Work:
    """What a work page on the publisher's site says."""

    #: The work page URL.
    url: str
    #: `h2.contentTitle`: the work's title.
    title: str
    #: The listed episodes, oldest first, deduplicated: episode URL -> episode title.
    episodes: dict[str, str]


@dataclass(frozen=True)
class Book:
    """What an EPUB says about itself."""

    #: `dc:title`: `"<work>　<episode>"`.
    title: str
    #: Every `dc:creator`, in order.
    creators: tuple[str, ...]
    #: `dc:publisher`.
    publisher: str
    #: `dc:date`: when the episode came out.
    date: str
    #: The page images in spine order: the file in the archive, its width, its height.
    pages: tuple[tuple[str, int, int], ...]


def book_name(url: str) -> str | None:
    """The book a reader URL opens.

    Args:
        url: Any URL.

    Returns:
        The `<name>.epub` of `https://www.ohtabooks.com/viewer/open/?book=<name>.epub`,
        or None when `url` is not the reader opened on a book.
    """
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != VIEWER_HOST or _VIEWER_PATH.match(parsed.path) is None:
        return None
    name = parse_qs(parsed.query).get("book", [""])[0]
    return name if _BOOK.match(name) else None


def parse_work(html: str | bytes, url: str) -> Work:
    """Read a work page into a `Work`.

    Args:
        html: The page.
        url: The URL it came from.

    Returns:
        The work's title and its listed episodes, oldest first.

    Raises:
        NotAnEpisodePageError: The page is not a work page.
    """
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.select_one("h2.contentTitle")
    listing = soup.select_one("ul.backnumberList")
    if isinstance(listing, Tag):
        anchors = listing.select("a")
        # The list numbers its rows (`dt.number`, before any `<small>` note), and runs whichever way the numbers do.
        labels = (next(label.stripped_strings, "") for label in listing.select("dt.number"))
        numbers = [number for label in labels if (number := numbered(label))]
        if len(numbers) > 1 and numbers[0] > numbers[-1]:
            anchors.reverse()
    elif isinstance(heading, Tag):
        # Without a list, the header's "latest" and "first" buttons stand in, in that order.
        anchors = soup.select("a")[::-1]
    else:
        msg = f"no work page at {url}."
        raise NotAnEpisodePageError(msg)

    episodes: dict[str, str] = {}
    for anchor in anchors:
        opened = _opened(anchor)
        if opened is None:
            continue
        title = anchor.select_one("div.title")
        episodes.setdefault(opened, title.get_text(strip=True) if isinstance(title, Tag) else "")
    return Work(
        url=url,
        title=heading.get_text(strip=True) if isinstance(heading, Tag) else "",
        episodes=episodes,
    )


class RangedFile:
    """A file on a server as `zipfile` wants one, read a range at a time the way Bibi reads a book.

    The first request asks for the end of the file, where a zip keeps its
    directory. After that, a read of bytes not at hand fetches the whole
    archive member they are in, once `starts` says where the members begin.
    The end and the member fetched last are all that is kept. A server that
    ignores the Range header sends the whole file, which is then all at hand.
    """

    def __init__(self, fetch: Callable[[str], Response]) -> None:
        """Ask for the end of the file.

        Args:
            fetch: Sends the GET for a byte range, given as what follows `bytes=`.
        """
        self._fetch = fetch
        res = fetch(f"-{_TAIL}")
        ranged = res.status_code == HTTPStatus.PARTIAL_CONTENT
        #: The file's length, off `Content-Range: bytes <first>-<last>/<length>`.
        self.size = int(res.headers["content-range"].rpartition("/")[2]) if ranged else len(res.content)
        #: Where each archive member starts, in order, and where the last one ends.
        self.starts: list[int] = []
        self._tail = (self.size - len(res.content), res.content)
        self._last = self._tail
        self._at = 0

    def seekable(self) -> bool:
        """Report that `seek()` works, which `zipfile` asks before it reads a member."""
        return True

    def tell(self) -> int:
        """The position the next `read()` starts at."""
        return self._at

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        """Move to `offset`, counted from the start, the position or the end of the file.

        Args:
            offset: Where to, relative to what `whence` names.
            whence: `os.SEEK_SET`, `os.SEEK_CUR` or `os.SEEK_END`.

        Returns:
            The new position.
        """
        self._at = offset + (0, self._at, self.size)[whence]
        return self._at

    def read(self, size: int = -1) -> bytes:
        """Read from the position on, fetching what is not at hand.

        Args:
            size: How many bytes; all the rest of the file when negative.

        Returns:
            The bytes, fewer than asked for at the end of the file.
        """
        start = self._at
        end = self.size if size < 0 else min(start + size, self.size)
        if start >= end:
            return b""
        self._at = end
        for base, kept in (self._tail, self._last):
            if base <= start and end <= base + len(kept):
                return kept[start - base : end - base]
        stop = next((at for at in self.starts if at >= end), end)
        self._last = (start, self._fetch(f"{start}-{stop - 1}").content)
        return self._last[1][: end - start]


def read_book(archive: zipfile.ZipFile) -> Book:
    """Read what an EPUB says about itself, and the image each document of its spine shows.

    Args:
        archive: The EPUB.

    Returns:
        The package document's title, creators, publisher and date, and the
        page images in reading order. A spine document that shows no image
        is left out.

    Raises:
        NotAnEpisodePageError: The archive lacks one of the files an EPUB is read by.
    """
    rootfile = _xml(archive, "META-INF/container.xml").find(".//{*}rootfile")
    package_path = rootfile.get("full-path", "") if rootfile is not None else ""
    package = _xml(archive, package_path)
    documents = {item.get("id"): _beside(package_path, item.get("href", "")) for item in package.iterfind(".//{*}item")}
    pages: list[tuple[str, int, int]] = []
    for itemref in package.iterfind(".//{*}itemref"):
        document = documents.get(itemref.get("idref"))
        if document is None:
            continue
        # A fixed-layout page: an SVG `<image xlink:href>` or a plain `<img src>`, as wide and tall as the page.
        shown = _xml(archive, document)
        image = shown.find(".//{*}image")
        if image is None:
            image = shown.find(".//{*}img")
        if image is None:
            continue
        href = image.get(_XLINK_HREF) or image.get("href") or image.get("src")
        if href:
            pages.append((_beside(document, href), _pixels(image.get("width")), _pixels(image.get("height"))))
    return Book(
        title=package.findtext(f".//{_DC}title", "").strip(),
        creators=tuple(creator.text.strip() for creator in package.iterfind(f".//{_DC}creator") if creator.text),
        publisher=package.findtext(f".//{_DC}publisher", "").strip(),
        date=package.findtext(f".//{_DC}date", "").strip(),
        pages=tuple(pages),
    )


class Ohta(Extractor):
    """Fetch episodes from Ohta Web Comic, through YONDEMILL's SpeedBinb reader or the publisher's Bibi.

    An episode URL is a YONDEMILL content URL, or the publisher's reader
    opened on a book; a series URL is a work page on the publisher's site,
    which is also where the episode titles and the order of the episodes come
    from. A work page is fetched once per run, and so is a book's directory.
    """

    NAME = "ohta"
    HOSTS = (WORK_HOST, VIEWER_HOST, CONTENT_HOST, "yondemill.jp")
    #: The site's own; a YONDEMILL content page names its label, and a book its publisher, which win.
    PUBLISHER = "太田出版"
    URL_FORMS = (
        "https://www.yondemill.jp/contents/<id>",
        "https://www.ohtabooks.com/viewer/open/?book=<name>.epub",
        "https://webcomic.ohtabooks.com/<slug>/",
    )

    def __init__(self, session: Client | None = None) -> None:
        """Build an extractor.

        Args:
            session: A session to reuse. A retrying one is made when omitted.
        """
        super().__init__(session)
        # Work page URL -> what it listed, so a work page is read once.
        self._works: dict[str, Work] = {}
        # Book URL -> the EPUB, its directory read, so `image()` asks for the page alone.
        self._archives: dict[str, zipfile.ZipFile] = {}

    @classmethod
    def suitable(cls, url: str) -> bool:
        """Report whether `url` is a YONDEMILL content, the reader opened on a book, or a work page.

        Args:
            url: The URL to check.

        Returns:
            True for `https://www.yondemill.jp/contents/<id>` (also on
            `yondemill.jp`), `https://www.ohtabooks.com/viewer/open/?book=<name>.epub`
            and `https://webcomic.ohtabooks.com/<slug>/`.
        """
        if not super().suitable(url):
            return False
        parsed = urlparse(url)
        if parsed.hostname == WORK_HOST:
            return _WORK_PATH.match(parsed.path) is not None
        if parsed.hostname == VIEWER_HOST:
            return book_name(url) is not None
        return content_url(url) is not None

    @classmethod
    def is_series(cls, url: str) -> bool:
        """Report whether `url` is a work page on the publisher's site.

        Args:
            url: The URL to check.

        Returns:
            True for `https://webcomic.ohtabooks.com/<slug>/`.
        """
        parsed = urlparse(url)
        return parsed.hostname == WORK_HOST and _WORK_PATH.match(parsed.path) is not None

    def series_urls(self, url: str) -> list[str]:
        """List the episodes a work page opens, oldest first.

        Args:
            url: A work page URL.

        Returns:
            One YONDEMILL content URL or reader URL per free episode, oldest first.

        Raises:
            UnsupportedUrlError: The URL is not a work page.
            NotAnEpisodePageError: The page lists no readable episode.
        """
        if _WORK_PATH.match(urlparse(url).path) is None:
            msg = f"{url} is not a work page."
            raise UnsupportedUrlError(msg)
        work = self._work(url)
        if not work.episodes:
            msg = f"the work at {url} lists no readable episode."
            raise NotAnEpisodePageError(msg)
        return list(work.episodes)

    def episode(self, url: str) -> Episode:
        """Read one episode: its titles, its pages and the episodes either side of it.

        Args:
            url: A YONDEMILL content URL, or the publisher's reader opened on a book.

        Returns:
            The episode. `pages` is empty when a YONDEMILL content page does
            not send the browser on to the reader.

        Raises:
            UnsupportedUrlError: The URL is neither.
            NotAnEpisodePageError: YONDEMILL has no such content or the
                bookshelf no such book (404), or the reader does not describe it.
        """
        name = book_name(url)
        if name is not None:
            return self._book_episode(name)
        canonical = content_url(url)
        if canonical is None:
            msg = f"{url} is not an episode page."
            raise UnsupportedUrlError(msg)
        reading = yondemill.read(self, canonical)
        content = reading.content
        content_id = reading.content_id
        work_url = _work_link(content)

        work = self._work_at(work_url) if work_url else None
        series_title, episode_title = _titles(content.title, work, canonical)
        prev_url, next_url, number = _place(work, canonical)
        metadata: dict[str, Any] = {
            "content_id": content_id,
            "title": content.title,
            "author": content.author,
            "label": content.label,
            "work_url": work_url,
            "flags": content.flags,
        }

        opened = reading.opened
        if opened is None:
            # No reader to go to: the content wants a purchase or a login first.
            return Episode(
                url=canonical,
                series_title=series_title,
                episode_title=episode_title,
                prev_url=prev_url,
                next_url=next_url,
                metadata={**metadata, "locked": True},
                writer=content.credit,
                publisher=content.label or self.PUBLISHER,
                number=number,
            )
        return self._dated_by_upload(
            Episode(
                url=canonical,
                series_title=series_title,
                episode_title=episode_title,
                pages=opened.book.pages,
                prev_url=prev_url,
                next_url=next_url,
                metadata={
                    **metadata,
                    "binb_id": opened.binb_id,
                    "contents_server": opened.info.server,
                    "reader_title": opened.info.item.get("Title"),
                    "view_mode": opened.info.item.get("ViewMode"),
                    "shop_url": opened.info.item.get("ShopURL") or None,
                    "address_list": opened.book.body.get("AddressList"),
                },
                writer=content.credit,
                publisher=content.label or self.PUBLISHER,
                number=number,
            )
        )

    def image(self, page: Page, episode: Episode) -> Image.Image:
        """Fetch one page: out of the book it is in, or off YONDEMILL with its tiles put back.

        Args:
            page: The page to fetch.
            episode: The episode the page belongs to.

        Returns:
            The page in reading order, padding gone.
        """
        file = page.extra.get("file")
        if file is None:
            return yondemill.fetch_page(self, page, referer=episode.url)
        return Image.open(BytesIO(self._archive(page.url, episode.url).read(str(file))))

    def _book_episode(self, name: str) -> Episode:
        """Read the episode the reader shows when opened on the book `name`."""
        url = _reader_url(name)
        book_url = BOOKSHELF + name
        book = read_book(self._archive(book_url, url))
        if not book.pages:
            msg = f"the book {url} opens has no page images."
            raise NotAnEpisodePageError(msg)
        work = self._work_listing(url, name)
        series_title, episode_title = _titles(book.title, work, url)
        prev_url, next_url, number = _place(work, url)
        return Episode(
            url=url,
            series_title=series_title,
            episode_title=episode_title,
            pages=tuple(
                Page(url=book_url, width=width, height=height, extra={"file": file})
                for file, width, height in book.pages
            ),
            prev_url=prev_url,
            next_url=next_url,
            metadata={
                "book": name,
                "book_url": book_url,
                "title": book.title,
                "creators": list(book.creators),
                "publisher": book.publisher,
                "date": book.date,
                "work_url": work.url if work is not None else None,
            },
            writer=", ".join(book.creators),
            publisher=book.publisher or self.PUBLISHER,
            published=published_on(book.date),
            number=number,
        )

    def _archive(self, url: str, referer: str) -> zipfile.ZipFile:
        """Open a book on the bookshelf, once per URL: its directory read, its files fetched as they are read."""
        if url not in self._archives:

            def fetch(span: str) -> Response:
                res = self._session.get(
                    url,
                    headers={**self.HEADERS, "Referer": referer, "Range": f"bytes={span}"},
                    timeout=self.IMAGE_TIMEOUT,
                )
                if res.status_code == HTTPStatus.NOT_FOUND:
                    msg = f"{referer} opens no book (HTTP 404)."
                    raise NotAnEpisodePageError(msg)
                res.raise_for_status()
                return res

            remote = RangedFile(fetch)
            try:
                archive = zipfile.ZipFile(remote)
            except zipfile.BadZipFile as error:
                msg = f"{referer} opens no EPUB."
                raise NotAnEpisodePageError(msg) from error
            remote.starts = sorted([*(info.header_offset for info in archive.infolist()), remote.size])
            self._archives[url] = archive
        return self._archives[url]

    def _work(self, url: str) -> Work:
        """Read a work page, once per URL."""
        key = urljoin(url, urlparse(url).path.rstrip("/") + "/")
        if key not in self._works:
            res = self._session.get(key, headers=self.HEADERS, timeout=self.TIMEOUT)
            if res.status_code == HTTPStatus.NOT_FOUND:
                msg = f"{url} is gone (HTTP 404): not a work page."
                raise NotAnEpisodePageError(msg)
            res.raise_for_status()
            self._works[key] = parse_work(res.content, str(res.url or key))
        return self._works[key]

    def _work_at(self, url: str) -> Work | None:
        """The work page at `url`, or None when none is there: a content's link gone stale, a wrong guess."""
        try:
            return self._work(url)
        except NotAnEpisodePageError:
            return None

    def _work_listing(self, url: str, name: str) -> Work | None:
        """The work page that lists the reader URL `url`: one already read, else the one the book's name points at."""
        for work in self._works.values():
            if url in work.episodes:
                return work
        match = _BOOK_OF_WORK.match(name)
        if match is None:
            return None
        work = self._work_at(f"https://{WORK_HOST}/{match['slug']}/")
        return work if work is not None and url in work.episodes else None


def _titles(title: str, work: Work | None, url: str) -> tuple[str, str]:
    """The series and episode titles: the work page's when it lists the episode, else the reader's own, split."""
    if work is not None and work.title:
        listed = work.episodes.get(url, "")
        if listed:
            return work.title, listed
        return split_title(title, work.title)
    return split_title(title)


def _place(work: Work | None, url: str) -> tuple[str | None, str | None, int | None]:
    """The episodes the work lists either side of `url`, and where `url` stands among them; None when unlisted."""
    if work is None:
        return None, None, None
    listing = list(work.episodes)
    return (*neighbours(listing, url), ordinal(listing, url))


def _work_link(content: Content) -> str | None:
    """The link back to a work page on the publisher's site the content page carries, or None."""
    for href in content.links:
        parsed = urlparse(href)
        if parsed.hostname == WORK_HOST and _WORK_PATH.match(parsed.path):
            return href
    return None


def _opened(anchor: Tag) -> str | None:
    """The episode a work page's link opens: a YONDEMILL content, a book in the reader, or None for anything else."""
    match = _OPEN_BOOK.search(str(anchor.get("onclick", "")))
    if match is not None:
        return f"https://{CONTENT_HOST}/contents/{match['id']}"
    name = book_name(str(anchor.get("href", "")))
    return _reader_url(name) if name is not None else None


def _reader_url(name: str) -> str:
    """The publisher's reader, opened on the book `name`."""
    return f"https://{VIEWER_HOST}/viewer/open/?book={name}"


def _xml(archive: zipfile.ZipFile, name: str) -> ET.Element:
    """One of the XML files an EPUB is read by, parsed."""
    try:
        return ET.fromstring(archive.read(name))  # noqa: S314 (the publisher's own book)
    except (KeyError, ET.ParseError) as error:
        msg = f"the book is not an EPUB: it has no readable {name or 'package document'}."
        raise NotAnEpisodePageError(msg) from error


def _beside(document: str, href: str) -> str:
    """The file in the archive that `href`, as written in `document`, names."""
    return posixpath.normpath(posixpath.join(posixpath.dirname(document), unquote(href.partition("#")[0])))


def _pixels(value: object) -> int:
    """A width or height attribute in pixels, 0 when it is missing or not a plain number."""
    return int(str(value)) if str(value).isdigit() else 0
