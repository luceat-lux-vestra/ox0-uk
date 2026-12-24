"""Shared pure canonical path/output contract for public catalog URLs."""
from string import ascii_letters, digits
from urllib.parse import quote

MAX_PUBLIC_URL = 2000
_SAFE_PATH = "/-._~!$&'()*+,;=:@"
_LITERAL_ASCII = frozenset(ascii_letters + digits + _SAFE_PATH + " ")


def encode_public_url(host, decoded_path):
    # Space can only arrive from a previously validated %20 escape.
    # Other ASCII must already be in canonical literal form; accepting ASCII
    # that quote would escape makes output fail the next canonical read.
    if any(ord(c) < 128 and c not in _LITERAL_ASCII for c in decoded_path):
        raise ValueError("unsupported literal ASCII in public path")
    path = quote(decoded_path, safe=_SAFE_PATH).rstrip("/") or "/"
    result = f"https://{host}{path}"
    if len(result) > MAX_PUBLIC_URL:
        raise ValueError("encoded public URL exceeds bound")
    return result
