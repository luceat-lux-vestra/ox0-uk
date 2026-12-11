"""Shared bounded HTTP response framing and redirect policy."""
import re
from urllib.request import HTTPRedirectHandler

from curation_core import need


def read_bounded(response, limit):
    """Reject incomplete fixed-length bodies, including parseable prefixes."""
    lengths = response.headers.get_all("Content-Length", [])
    need(len(lengths) <= 1, "ambiguous response length")
    declared = None
    if lengths:
        value = lengths[0].strip()
        need(re.fullmatch(r"[0-9]{1,20}", value) is not None and
             not response.headers.get("Transfer-Encoding"), "invalid response framing")
        declared = int(value)
        need(declared <= limit, "response too large")
    raw = response.read(limit + 1)
    need(len(raw) <= limit, "response too large")
    need(declared is None or len(raw) == declared, "incomplete response body")
    return raw


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
