"""URL helpers: clean up URLs so the same page is never scanned twice."""

from __future__ import annotations

import posixpath
from urllib.parse import urljoin, urlsplit, urlunsplit

# Links to these files are not web pages, so the crawler skips them.
SKIP_EXTENSIONS = {
    ".pdf", ".zip", ".gz", ".tar", ".rar", ".7z",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".ico", ".bmp",
    ".mp3", ".mp4", ".webm", ".mov", ".avi", ".wav", ".ogg",
    ".css", ".js", ".mjs", ".json", ".xml", ".txt", ".csv",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
}


def normalize(url: str, base: str | None = None) -> str | None:
    """Return a clean, absolute URL, or None if it is not a web page.

    - relative links are resolved against `base`
    - the #fragment is dropped (same page)
    - the host is lowercased
    - a trailing slash is dropped, except for the root "/"
    """
    if base:
        url = urljoin(base, url)
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None

    path = parts.path or "/"
    if posixpath.splitext(path)[1].lower() in SKIP_EXTENSIONS:
        return None
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"

    return urlunsplit((parts.scheme, parts.netloc.lower(), path, parts.query, ""))


def same_origin(a: str, b: str) -> bool:
    """True if both URLs have the same scheme and host (and port)."""
    pa, pb = urlsplit(a), urlsplit(b)
    return (pa.scheme, pa.netloc.lower()) == (pb.scheme, pb.netloc.lower())


def matches_any(url: str, patterns: list[str]) -> bool:
    """True if the URL path contains any of the given text patterns."""
    path = urlsplit(url).path
    return any(p in path for p in patterns)
