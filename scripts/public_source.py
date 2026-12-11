"""Public web source contract: editorial text, URL admission and bounded transport."""
from http.client import HTTPException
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
            not vs.public_characters_allowed(title)):
        return None
    if any(unicodedata.category(c) in {"Cc", "Cf"} or c in "<>" for c in title):
        return None
    letters = [c for c in title if c.isalpha()]
    if not letters or any("LATIN" not in unicodedata.name(c, "") for c in letters):
        return None
    return title


def editorial_text_allowed(value, limit):
    """Policy and projected editorial strings must already be normalized."""
    return isinstance(value, str) and english_title(value, limit) == value


def public_url(value, host, *, root=False):
    try:
        if not isinstance(value, str) or any(ord(c) <= 32 or ord(c) == 127 for c in value):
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


class FeedClient:
    def __init__(self, p):
        self.timeout = p["collection"]["timeout_seconds"]
        self.marketplace = p["advanced"]["portfolio"]["marketplace"]
        self.opener = build_opener(transport.NoRedirect())

    def get(self, url, host, limit, accept):
        core.need(public_url(url, host) or (host == self.marketplace["host"] and
                update_url_allowed(url, self.marketplace)), "invalid publication source URL")
        try:
            with self.opener.open(Request(url, headers={"User-Agent": "ox0-public-curation",
                                                        "Accept": accept}),
                                  timeout=self.timeout) as response:
                core.need(response.geturl() == url, "publication redirect rejected")
                data = transport.read_bounded(response, limit)
                return data
        except HTTPError as exc:
            code = exc.code
            exc.close()
            raise core.CollectionError("public source HTTP " + str(code) + ": " + host + urlsplit(url).path) from None
        except (URLError, OSError, TimeoutError, HTTPException):
            raise core.CollectionError("public source transport unavailable: " + host + urlsplit(url).path) from None
