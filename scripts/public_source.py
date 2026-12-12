"""Public web source contract: editorial text, URL admission and bounded transport."""
from http.client import HTTPException
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, build_opener

import curation_core as core
import curation_http as transport
import validate_site as vs
from marketplace import update_url_allowed


def english_title(value, limit):
    if not isinstance(value, str):
        return None
    title = " ".join(value.split())
    if (not title or len(title) > limit or not vs.public_text_allowed(title) or
            not vs.public_display_allowed(title)):
        return None
    if any(unicodedata.category(c) in {"Cc", "Cf"} or c in "<>" for c in title):
        return None
    letters = [c for c in title if c.isalpha()]
    if not letters:
        return None
    return title


def editorial_text_allowed(value, limit):
    """Policy and projected editorial strings must already be normalized."""
    return isinstance(value, str) and english_title(value, limit) == value


def publication_language(value, allowed):
    """Bound the accepted application subset of language tags."""
    if not (isinstance(value, str) and len(value) <= 63 and
            re.fullmatch(r"[A-Za-z]{2}(?:-[A-Za-z0-9]{1,8})*", value) is not None):
        return False
    primary, *subtags = value.lower().split("-")
    if primary not in allowed:
        return False
    # Extensions require a unique non-x singleton and one or more 2–8
    # character subtags. Private use consumes the remaining 1–8 character
    # subtags, including single-character values.
    used = set()
    for index, subtag in enumerate(subtags):
        if len(subtag) != 1:
            continue
        if subtag == "x":
            return index + 1 < len(subtags)
        if (subtag in used or index + 1 == len(subtags) or
                len(subtags[index + 1]) == 1):
            return False
        used.add(subtag)
    return True


# HTTP request-target interoperability bound, below native worker argv limits.
MAX_PUBLIC_URL_BYTES = 8192


def public_url(value, host, *, root=False):
    try:
        if (not isinstance(value, str) or len(value) > MAX_PUBLIC_URL_BYTES or
                not value.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in value)):
            return None
        u = urlsplit(value)
        path = unquote(u.path, errors="strict")
        valid = (value.startswith("https://") and vs.navigation_allowed(value) and
                 u.scheme == "https" and u.netloc == host and
                 "?" not in value and "#" not in value and
                 not u.query and not u.fragment and u.path.startswith("/") and
                 vs.public_text_allowed(value) and vs.public_text_allowed(path) and
                 (root or u.path != "/") and "%" not in path and
                 not any(c in path for c in "\\<>\r\n\t?#") and
                 not any(part in {".", ".."} for part in path.split("/")) and
                 not any(ord(c) < 32 or ord(c) == 127 for c in path))
        return value if valid else None
    except (ValueError, TypeError, UnicodeError, AttributeError):
        return None


def request_public(opener, url, host, limit, accept, timeout, *, live=False):
    """Worker-side bounded HTTP request; no redirects or credentials."""
    headers = {"User-Agent": "ox0-public-curation", "Accept": accept}
    if live:
        headers.update({"User-Agent": "ox0-public-verification",
                        "Cache-Control": "no-cache", "Accept-Encoding": "identity"})
    try:
        with opener.open(Request(url, headers=headers), timeout=timeout) as response:
            core.need(response.geturl() == url, "publication redirect rejected")
            core.need(response.status == 200 and "Content-Range" not in response.headers,
                      "public source requires full HTTP 200 response")
            if live:
                codings = response.headers.get_all("Content-Encoding") or []
                core.need(not codings or all(part.strip().lower() == "identity"
                          for coding in codings for part in coding.split(",")),
                          "live verification requires identity content encoding")
            return transport.read_bounded(response, limit)
    except HTTPError as exc:
        code = exc.code
        exc.close()
        raise core.CollectionError("public source HTTP " + str(code) + ": " + host + urlsplit(url).path) from None
    except (URLError, OSError, TimeoutError, HTTPException):
        raise core.CollectionError("public source transport unavailable: " + host + urlsplit(url).path) from None


def run_public_worker(command, timeout, limit):
    """Stop slow requests even during DNS, header or body reads."""
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        # subprocess.run kills and reaps the worker before raising.
        raise core.CollectionError("public source deadline exceeded") from None
    except OSError:
        raise core.CollectionError("public source worker unavailable") from None
    if result.returncode == 2:
        raise core.CollectionError(result.stderr.decode("utf-8", errors="replace")[:512])
    core.need(result.returncode == 0, "public source worker failed")
    core.need(len(result.stdout) <= limit, "response too large")
    return result.stdout


def fetch_live_file(name, limit, timeout):
    """Read only a canonical public artifact under the shared hard request deadline."""
    core.need(name in vs.PUBLIC and timeout > 0, "invalid live verification request")
    url = vs.CANONICAL + ("" if name == "index.html" else name)
    return run_public_worker([sys.executable, str(Path(__file__).resolve()), url,
                              urlsplit(url).netloc, str(limit), "*/*", str(timeout), "live"],
                             timeout, limit)


class FeedClient:
    def __init__(self, p):
        self.timeout = p["collection"]["timeout_seconds"]
        self.marketplace = p["advanced"]["portfolio"]["marketplace"]

    def get(self, url, host, limit, accept, *, timeout=None):
        timeout = self.timeout if timeout is None else min(self.timeout, timeout)
        core.need(timeout > 0, "public source deadline exceeded")
        core.need(isinstance(url, str) and len(url) <= MAX_PUBLIC_URL_BYTES and url.isascii() and
                  (public_url(url, host) or (host == self.marketplace["host"] and
                   update_url_allowed(url, self.marketplace))), "invalid publication source URL")
        return run_public_worker([sys.executable, str(Path(__file__).resolve()), url, host,
                                  str(limit), accept, str(timeout)], timeout, limit)


if __name__ == "__main__":
    # Only the validated, public request arguments cross the worker boundary.
    url, host, limit, accept, timeout, *mode = sys.argv[1:]
    try:
        core.need(mode in ([], ["live"]), "invalid public worker mode")
        data = request_public(build_opener(transport.NoRedirect()), url, host,
                              int(limit), accept, float(timeout), live=bool(mode))
    except core.CollectionError as exc:
        sys.stderr.buffer.write(str(exc).encode("utf-8"))
        raise SystemExit(2) from None
    sys.stdout.buffer.write(data)
