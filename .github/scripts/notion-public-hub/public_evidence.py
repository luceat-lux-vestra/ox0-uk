"""Pure deterministic public publication evidence parsing; no clients or I/O.

Input is bounded bytes/text already obtained from independently authorised,
complete anonymous HTTPS source reads. This module never fetches URLs,
traverses redirects, reads repositories or handles credentials.
"""
from dataclasses import dataclass
from datetime import datetime
from public_date_contract import parse_public_iso, parse_public_rss
from html import unescape
from html.entities import html5
from html.parser import HTMLParser
import re
import unicodedata
from urllib.parse import unquote, urlsplit
from public_url_contract import MAX_PUBLIC_URL, encode_public_url
from xml.etree import ElementTree as ET

from seed_plan import Blocked, require

HOSTS = {"Blog": "blog.ox0.uk", "EK": "ek.ox0.uk", "R2A": "r2a.ox0.uk"}
MAX_BYTES = 2_000_000
MAX_HEAD_BYTES = 512_000
MAX_PER_SOURCE = 250
MAX_TITLE = 400
MAX_URL = MAX_PUBLIC_URL
MAX_GUID = 256
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
LANG = re.compile(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*\Z")
OPAQUE_GUID = re.compile(r"(?:[0-9a-f]{24}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z")


@dataclass(frozen=True)
class EvidenceRecord:
    source: str
    canonical_url: str
    title: str
    kind: str
    language: str
    published: str
    revised: str = ""
    topics: tuple = ()
    native_id: str | None = None

    def as_published(self):
        from publication_index import Published
        return Published(
            source=self.source, canonical_url=canonical(self.source, self.canonical_url),
            title=self.title,
            kind=self.kind, language=self.language, published=self.published,
            revised=self.revised, topics=self.topics, native_id=self.native_id,
        )


def bounded_text(raw, limit=MAX_BYTES):
    require(isinstance(raw, (str, bytes)), "invalid public fixture")
    try:
        encoded = raw.encode("utf-8") if isinstance(raw, str) else raw
        require(len(encoded) <= limit, "public fixture over bound")
        return encoded.decode("utf-8-sig", errors="strict")
    except UnicodeError:
        raise Blocked("non-UTF-8 public fixture") from None


def utf8_media_type(value, allowed):
    """Ordinary media type, optionally one explicit UTF-8 charset.

    Evidence does not support ambiguous or additional MIME parameters.
    """
    require(isinstance(value,str),"missing public media declaration")
    match = re.fullmatch(
        r"""([A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+)(?:[ \t\n\f]*;[ \t\n\f]*charset[ \t\n\f]*=[ \t\n\f]*(?:utf-8|"utf-8"|'utf-8'))?""",
        value.strip(" \t\n\f"),flags=re.ASCII | re.IGNORECASE)
    require(match is not None and match[1].lower() in allowed,
            "unsupported/non-UTF-8 public media declaration")
    return match[1].lower()


def metadata_text(value, limit, label):
    require(isinstance(value, str) and value.strip() and len(value) <= limit
            and not any(ord(c) < 32 or ord(c) == 127 for c in value),
            f"invalid public {label}")
    return value.strip()


def canonical(source, url, *, root=False):
    require(source in HOSTS and isinstance(url, str) and 0 < len(url) <= MAX_URL,
            "invalid public source URL")
    require(url == url.strip() and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url),
            "invalid public source URL")
    try:
        p = urlsplit(url)
    except ValueError:
        raise Blocked("invalid public source URL") from None
    require(p.scheme == "https" and p.netloc == HOSTS[source]
            and not p.query and not p.fragment and "?" not in url and "#" not in url
            and p.path.startswith("/") and "\\" not in p.path and "//" not in p.path,
            "noncanonical public source URL")
    # Escapes cannot disguise separators, dot segments, controls or an
    # alternate encoding of an ASCII unreserved character.
    require(not re.search(r"%(?![0-9A-F]{2})", p.path), "invalid URL escape")
    try:
        decoded = unquote(p.path, encoding="utf-8", errors="strict")
    except UnicodeError:
        raise Blocked("invalid URL escape") from None
    # ASCII characters other than encoded space must already appear in
    # their canonical literal path form. Reject encoded delimiters/dots
    # and double encoding. Canonicalise Unicode IRI paths to UTF-8 escapes
    # so equivalent literal/escaped paths cannot become two catalog rows.
    escape_bytes = [int(v, 16) for v in re.findall(r"%([0-9A-F]{2})", p.path)]
    require(all(v == 0x20 or v >= 0x80 for v in escape_bytes)
            and "\\" not in decoded and decoded.count("/") == p.path.count("/")
            and not any(unicodedata.category(c).startswith("C") for c in decoded)
            and not any(s in {".", ".."} for s in decoded.split("/")),
            "ambiguous public source URL")
    require(root or decoded != "/", "non-publication root URL")
    try:
        return encode_public_url(HOSTS[source], decoded)
    except (ValueError, UnicodeError):
        raise Blocked("invalid canonical public source URL") from None


def parse_xml(raw):
    text = bounded_text(raw)
    # XML 1.0 excludes NUL. Reject it before declaration validation or
    # parser input, even when strict UTF-8 decoding itself accepts it.
    require("\x00" not in text, "invalid public XML character")
    # UTF-8 only; DTD/entity declarations forbidden before ElementTree.
    require(not re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.I),
            "unsafe XML declaration")
    # Decode once under the bounded UTF-8 contract, then preserve the
    # agreement of that contract with any explicit XML declaration.
    # ElementTree must still validate the complete declaration syntax.
    if re.match(r"<\?xml[ \t\r\n]", text):
        end = text.find("?>")
        require(end != -1, "invalid public XML declaration")
        declaration = text[:end]
        encoding = re.search(r"""[ \t\r\n]encoding[ \t\r\n]*=[ \t\r\n]*(['"])([^'"]+)\1""",
                             declaration)
        if encoding:
            require(encoding[2].lower() == "utf-8", "non-UTF-8 public XML declaration")
    try:
        return ET.fromstring(text.encode("utf-8"), parser=ET.XMLParser(encoding="utf-8"))
    except (ET.ParseError, ValueError):
        raise Blocked("invalid public XML") from None


def single_text(parent, tag, label, limit):
    matches = parent.findall(tag)
    require(len(matches) == 1 and not list(matches[0]), f"ambiguous public {label}")
    return metadata_text(matches[0].text, limit, label), matches[0]


def parse_sitemap(source, raw, *, index=False):
    """Read only direct sitemap namespace entries, never image/video locs."""
    require(source in HOSTS, "invalid public source")
    root = parse_xml(raw)
    outer, inner = ("sitemapindex", "sitemap") if index else ("urlset", "url")
    require(root.tag == SITEMAP_NS + outer, "unexpected sitemap root")
    entries = list(root)
    require(len(entries) <= MAX_PER_SOURCE, "sitemap over bound")
    urls = []
    for node in entries:
        require(node.tag == SITEMAP_NS + inner, "unexpected direct sitemap entry")
        loc, _ = single_text(node, SITEMAP_NS + "loc", "sitemap loc", MAX_URL)
        # Index loc URLs must be same-host exact XML index paths.
        u = canonical(source, loc, root=not index)
        if index:
            require(urlsplit(u).path.endswith(".xml"), "non-XML sitemap index entry")
        urls.append(u)
    require(len(set(urls)) == len(urls), "duplicate sitemap URL")
    return tuple(urls)


def classify_sitemap(source, urls, *, r2a_routes=None):
    """Select known article routes without content copying or title guessing.

    R2A has no public route taxonomy established: supply an explicit reviewed
    mapping of *every* exact canonical path to article/navigation. Do not use
    an inferred wildcard or access its private source tree.
    """
    require(source in HOSTS and isinstance(urls, (tuple, list)) and len(urls) <= MAX_PER_SOURCE,
            "invalid source sitemap inventory")
    normalized = tuple(canonical(source, u, root=True) for u in urls)
    require(len(set(normalized)) == len(normalized), "duplicate sitemap URL")
    paths = tuple(urlsplit(u).path for u in normalized)
    if source == "R2A":
        require(isinstance(r2a_routes, dict) and set(r2a_routes) == set(paths)
                and set(r2a_routes.values()) <= {"article", "navigation"},
                "incomplete/ambiguous R2A route classification")
        require(r2a_routes.get("/", "navigation") == "navigation",
                "R2A root is navigation")
        return tuple(u for u, p in zip(normalized, paths) if r2a_routes[p] == "article")
    require(r2a_routes is None, "unexpected route classification")
    articles = []
    for u, path in zip(normalized, paths):
        parts = tuple(p for p in path.split("/") if p)
        if source == "Blog":
            # The dedicated posts sitemap is the authority. Ghost may
            # publish root-level locale-specific slugs; never derive locale
            # from path. Reject known navigation routes rather than infer a
            # post from the generic root index.
            known_nav = {"ko", "en", "rss", "index", "index.html", "robots.txt",
                         "sitemap.xml", "sitemap-posts.xml", "sitemap-pages.xml"}
            require(parts and (len(parts) != 1 or parts[0].casefold() not in known_nav)
                    and parts[0].casefold() not in {"tag", "tags", "author", "authors", "page", "content"}
                    and parts[-1].casefold() not in {"rss", "index", "index.html"},
                    "unexpected Blog posts sitemap route")
            articles.append(u)
            continue
        if not parts or parts[0] in {"tags", "categories"}:
            continue
        require(parts[0] in {"concepts", "patterns", "systems"},
                "unexpected EK sitemap route")
        if len(parts) == 1 or parts[-1].casefold() in {"readme", "readme.html", "index", "index.html"}:
            continue
        articles.append(u)
    return tuple(articles)


def iso_utc(value):
    try:
        return parse_public_iso(value).isoformat().replace("+00:00", "Z")
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise Blocked("invalid public ISO date") from None


def rss_utc(value):
    try:
        return parse_public_rss(value).isoformat().replace("+00:00", "Z")
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise Blocked("invalid public RSS date") from None


def _parse_blog_rss(raw, locale, authoritative_urls, *, verified_guids=None):
    """Read direct RSS item metadata restricted to authorised posts sitemap.

    GUID uniqueness/format alone is not proof of persistent native identity.
    Only explicitly verified URL→opaque ID evidence can opt into native IDs;
    default uses the reviewed private canonical-URL registry.
    """
    require(locale in {"ko", "en"}, "invalid Blog locale")
    authority = classify_sitemap("Blog", authoritative_urls)
    expected = set(authority)
    root = parse_xml(raw)
    require(root.tag == "rss" and root.get("version") == "2.0", "unexpected RSS root")
    channels = root.findall("channel")
    require(len(channels) == 1, "ambiguous RSS channel")
    nodes = channels[0].findall("item")
    require(len(nodes) <= MAX_PER_SOURCE, "RSS over bound")
    require(verified_guids is None or isinstance(verified_guids, dict),
            "invalid persistent GUID evidence")
    verified_guids = verified_guids or {}
    require(set(verified_guids) <= expected, "GUID evidence outside source scope")
    records, urls, guid_values = [], set(), set()
    for item in nodes:
        link, _ = single_text(item, "link", "RSS link", MAX_URL)
        title, _ = single_text(item, "title", "RSS title", MAX_TITLE)
        date, _ = single_text(item, "pubDate", "RSS date", 128)
        guid, guid_node = single_text(item, "guid", "RSS GUID", MAX_GUID)
        u = canonical("Blog", link)
        require(u in expected and u not in urls and guid not in guid_values,
                "unexpected/duplicate RSS item or GUID")
        urls.add(u)
        guid_values.add(guid)
        identity = None
        if u in verified_guids:
            require(verified_guids[u] == guid and guid_node.get("isPermaLink") == "false"
                    and bool(OPAQUE_GUID.fullmatch(guid)), "unverified persistent RSS GUID")
            identity = guid
        records.append(EvidenceRecord("Blog", u, title, "Article", locale,
                                      rss_utc(date), native_id=identity))
    return tuple(records), guid_values


def parse_blog_rss(raw, locale, authoritative_urls, *, verified_guids=None):
    """Feed is bounded enrichment; do not assume exhaustive locale inventory."""
    records, _ = _parse_blog_rss(raw, locale, authoritative_urls,
                                 verified_guids=verified_guids)
    require(not verified_guids or set(verified_guids) <= {r.canonical_url for r in records},
            "verified GUID absent from feed")
    return records


def parse_blog_feeds(ko_raw, en_raw, authoritative_urls, *, verified_guids=None, require_complete=False):
    """Validate locale feed subsets incl global URL/GUID uniqueness.

    Caller reconciles complete sitemap via independent page HEAD evidence.
    If both feeds are known exhaustive, explicitly request union equality.
    """
    authority = classify_sitemap("Blog", authoritative_urls)
    require(type(require_complete) is bool and
            (verified_guids is None or isinstance(verified_guids, dict)),
            "invalid persistent GUID evidence/coverage")
    verified_guids = verified_guids or {}
    require(set(verified_guids) <= set(authority), "GUID evidence outside source scope")
    ko, ko_ids = _parse_blog_rss(ko_raw, "ko", authority, verified_guids=verified_guids)
    en, en_ids = _parse_blog_rss(en_raw, "en", authority, verified_guids=verified_guids)
    ko_urls = {v.canonical_url for v in ko}
    en_urls = {v.canonical_url for v in en}
    require(not ko_ids & en_ids and not ko_urls & en_urls,
            "duplicate URL or GUID across Blog locales")
    present = ko_urls | en_urls
    require(set(verified_guids) <= present, "verified GUID absent from feeds")
    require(not require_complete or present == set(authority),
            "RSS feed union does not match sitemap")
    return ko + en


class QuartzHead(HTMLParser):
    """Read only head fields; body fields never projected.

    Check explicit encoding declarations in the supplied bounded markup,
    even after head closure. This is not a browser encoding-sniffing parser.
    """
    # This evidence reader accepts an explicit, unambiguous head subset.
    # Conditional/template content is not interpreted as document metadata.
    # HTMLParser is not an HTML5 tokenizer: certify only explicit metadata
    # markup, ordinary comments and the simple HTML5 doctype, not recovery
    # syntax or opaque declarations. Both Blog and Quartz use this subset.
    VOID_HEAD = frozenset({"base", "link", "meta"})
    RAW_HEAD = frozenset({"script", "style"})

    def __init__(self, document):
        super().__init__(convert_charrefs=False)
        # getpos() points to the callback's opening character, with line
        # numbering based on LF. Keep the bounded input to verify exact
        # token delimiters rather than accepting lenient parser callbacks.
        self.document = document
        self.line_starts = [0] + [m.end() for m in re.finditer("\n", document)]
        self.doctype_seen = False
        self.html_seen = False
        self.in_head = self.head_seen = self.head_closed = False
        self.in_title = False
        self.raw_head = None
        self.script_data_tail = ""
        self.language = None
        self.title = []
        self.title_seen = False
        self.meta = {}
        self.canonical = None

    # Every admitted start tag through explicit head closure uses this
    # restricted lexer. It validates raw token and attribute boundaries without
    # trying to recover malformed HTML or implement an HTML5 tree builder.
    HTML_SPACE = frozenset(" \t\n\r\f")
    ATTR_NAME = re.compile(r"[A-Za-z_:][A-Za-z0-9_.:-]*")
    UNQUOTED_VALUE = re.compile(r"""[^ \t\n\r\f"'`=<>\x00]+""")
    CHAR_REF = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6}|[A-Za-z][A-Za-z0-9]*);")

    def _spaces(self, raw, i):
        while i < len(raw) and raw[i] in self.HTML_SPACE:
            i += 1
        return i

    @staticmethod
    def _tag_end(raw, i):
        return ((i == len(raw) - 1 and raw[i] == ">")
                or (i == len(raw) - 2 and raw.startswith("/>", i)))

    def attrs(self, tag, attrs):
        values = dict(attrs)
        require(len(values) == len(attrs), "duplicate HTML metadata attribute")
        raw = self.get_starttag_text()
        match = re.match(r"<([A-Za-z][A-Za-z0-9:-]*)", raw)
        require(match is not None and match[1].lower() == tag,
                "unsupported HTML metadata tag syntax")
        i = match.end()
        literals = {}
        while True:
            after_space = self._spaces(raw, i)
            if self._tag_end(raw, after_space):
                break
            require(after_space > i, "missing HTML metadata attribute separator")
            name = self.ATTR_NAME.match(raw, after_space)
            require(name is not None, "unsupported HTML metadata attribute name")
            key = name[0].lower()
            require(key not in literals, "duplicate HTML metadata attribute")
            i = name.end()
            j = self._spaces(raw, i)
            literal = None
            if j < len(raw) and raw[j] == "=":
                j = self._spaces(raw, j + 1)
                require(j < len(raw), "missing HTML metadata attribute value")
                if raw[j] in {"'", '"'}:
                    end = raw.find(raw[j], j + 1)
                    require(end != -1, "unterminated HTML metadata attribute")
                    literal = raw[j + 1:end]
                    i = end + 1
                else:
                    match = self.UNQUOTED_VALUE.match(raw, j)
                    require(match is not None, "unsupported HTML metadata attribute value")
                    literal = match[0]
                    i = match.end()
            literals[key] = literal
        require(set(literals) == set(values), "ambiguous HTML metadata attribute boundary")
        return values, literals

    def _decode_reference(self, reference):
        # A single shared restricted reference grammar for attributes and
        # title text. Reject unsupported or lossy numeric references before
        # invoking the standard decoder.
        require(self.CHAR_REF.fullmatch(reference) is not None,
                "unsupported HTML metadata character reference")
        if reference.startswith("&#"):
            digits = reference[2:-1]
            number = int(digits[1:], 16) if digits[0] in "xX" else int(digits)
            require(0x20 <= number <= 0x10FFFF and not 0x7F <= number <= 0x9F
                    and not 0xD800 <= number <= 0xDFFF
                    and not 0xFDD0 <= number <= 0xFDEF
                    and (number & 0xFFFF) not in {0xFFFE,0xFFFF},
                    "unsupported HTML metadata numeric reference")
        else:
            require(reference[1:] in html5, "unknown HTML metadata character reference")
        return unescape(reference)

    def _checked_attr(self, values, literals, key):
        raw = literals.get(key)
        if raw is None:
            require(values.get(key) is None, "ambiguous HTML metadata attribute")
            return None
        # HTMLParser's generic unescape is not the HTML5 attribute state.
        # Admit only complete, known semicolon-terminated references, never
        # ambiguous escapes or unescaped ampersands in evidence values.
        i = 0
        while True:
            start = raw.find("&", i)
            if start == -1:
                break
            match = self.CHAR_REF.match(raw, start)
            require(match is not None, "unsupported HTML metadata character reference")
            self._decode_reference(match[0])
            i = match.end()
        decoded = unescape(raw)
        require(decoded == values.get(key) and "\x00" not in raw and "\r" not in raw,
                "ambiguous HTML metadata attribute value")
        return decoded

    def _check_encoding_declaration(self, values, literals):
        # Metadata is already decoded by bounded_text. Accept only ordinary
        # explicit UTF-8 declarations (or no encoding declaration).
        if "charset" in literals:
            charset = self._checked_attr(values, literals, "charset")
            require(charset is not None and charset.lower() == "utf-8",
                    "non-UTF-8 public HTML declaration")
        pragma = self._checked_attr(values, literals, "http-equiv")
        if pragma is not None and pragma.strip(" \t\n\r\f").lower() == "content-type":
            content = self._checked_attr(values, literals, "content")
            utf8_media_type(content, {"text/html"})

    def _offset(self):
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def _ordinary_markup_context(self):
        require(not self.in_title and self.raw_head is None,
                "unsupported markup in HTML text element")

    def handle_comment(self, data):
        if self.head_closed:
            return
        self._ordinary_markup_context()
        offset = self._offset()
        # Only the ordinary, explicitly delimited HTML comment grammar is
        # accepted. Reject parser recovery/bogus comments or ambiguous
        # comment content; HTML5 and HTMLParser recover differently.
        require(self.document.startswith("<!--" + data + "-->", offset)
                and not data.startswith((">", "->"))
                and not any(marker in data for marker in ("<!--", "-->", "--!>"))
                and not data.endswith("<!-") and "\x00" not in data,
                "unsupported HTML comment syntax")

    def handle_decl(self, decl):
        if self.head_closed:
            return
        self._ordinary_markup_context()
        require(not self.html_seen and not self.head_seen and not self.doctype_seen
                and re.fullmatch(r"doctype[ \t\n\r\f]+html[ \t\n\r\f]*",
                                 decl, flags=re.IGNORECASE | re.ASCII) is not None
                and self.document.startswith("<!" + decl + ">", self._offset()),
                "unsupported HTML declaration")
        self.doctype_seen = True

    def unknown_decl(self, data):
        if not self.head_closed:
            raise Blocked("unsupported HTML marked declaration")

    def handle_pi(self, data):
        if not self.head_closed:
            raise Blocked("unsupported HTML processing instruction")

    def handle_starttag(self, tag, attrs):
        if self.head_closed:
            # Encoding declarations can describe the document, not merely
            # the head. Keep the same strict validation for recognized
            # charset/Content-Type meta tags outside it, but never read
            # body metadata into the title, canonical URL or dates.
            if tag == "meta" and any(
                key == "charset" or (key == "http-equiv" and value is not None
                    and value.strip(" \t\n\r\f").lower() == "content-type")
                for key,value in attrs
            ):
                self._check_encoding_declaration(*self.attrs(tag, attrs))
            return
        if tag == "body":
            # Even if a later explicit </head> would otherwise complete
            # parsing, a body starting before closure is ambiguous. After
            # head_closed the early return still ignores valid body content.
            raise Blocked("missing or unclosed HTML head")
        if tag == "html":
            require(not self.html_seen and not self.head_seen, "ambiguous HTML root")
            self.html_seen = True
            values, literals = self.attrs(tag, attrs)
            self.language = self._checked_attr(values, literals, "lang")
        elif tag == "head":
            require(self.html_seen and not self.head_seen, "ambiguous HTML head")
            self.attrs(tag, attrs)
            self.head_seen = self.in_head = True
        elif self.in_head:
            require(not self.in_title and self.raw_head is None, "unexpected HTML head markup")
            require(tag in self.VOID_HEAD or tag in self.RAW_HEAD or tag == "title",
                    "unsupported or implicit HTML head closure")
            values, literals = self.attrs(tag, attrs)
            if tag in self.RAW_HEAD:
                self.raw_head = tag
                self.script_data_tail = ""
                return
            if tag == "title":
                require(not self.title_seen, "duplicate HTML title")
                self.title_seen = self.in_title = True
            elif tag == "link":
                rel = self._checked_attr(values, literals, "rel") or ""
                tokens = re.split(r"[ \t\n\r\f]+", rel)
                if any(re.fullmatch("canonical", token, flags=re.IGNORECASE | re.ASCII)
                       for token in tokens):
                    href = self._checked_attr(values, literals, "href")
                    require(self.canonical is None and bool(href),
                            "duplicate/missing HTML canonical")
                    self.canonical = href
            elif tag == "meta":
                self._check_encoding_declaration(values, literals)
                keys = [v for v in (self._checked_attr(values, literals, k) for k in ("property", "name"))
                        if v in {"og:title", "og:url", "article:published_time", "article:modified_time"}]
                if keys:
                    content = self._checked_attr(values, literals, "content")
                    require(len(keys) == 1 and keys[0] not in self.meta
                            and content is not None,
                            "duplicate/missing HTML metadata")
                    self.meta[keys[0]] = content
        else:
            raise Blocked("unexpected markup before HTML head")

    def handle_startendtag(self, tag, attrs):
        if self.head_closed:
            self.handle_starttag(tag, attrs)
            return
        require(self.in_head and tag in self.VOID_HEAD, "unexpected self-closing HTML head markup")
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.head_closed:
            return
        require(re.compile(r"</" + re.escape(tag) + r"[ \t\n\r\f]*>",
                           flags=re.IGNORECASE | re.ASCII).match(self.document, self._offset()) is not None,
                "unsupported HTML end tag syntax")
        if self.raw_head is not None:
            require(tag == self.raw_head, "ambiguous raw HTML head content")
            self.raw_head = None
            self.script_data_tail = ""
        elif tag == "title":
            require(self.in_title, "ambiguous HTML title")
            self.in_title = False
        elif tag == "head":
            require(self.in_head and not self.in_title, "ambiguous HTML head")
            self.in_head = False
            self.head_closed = True
        else:
            raise Blocked("unexpected HTML head end tag")

    def _handle_reference(self, reference):
        if self.head_closed:
            return
        require(self.raw_head is None and self.document.startswith(reference, self._offset()),
                "unsupported HTML text reference termination")
        decoded = self._decode_reference(reference)
        if self.in_title:
            self.title.append(decoded)
        else:
            require(not decoded.strip(" \t\n\r\f"), "unexpected HTML head text")

    def handle_entityref(self, name):
        self._handle_reference("&" + name + ";")

    def handle_charref(self, name):
        self._handle_reference("&#" + name + ";")

    def handle_data(self, data):
        if self.head_closed:
            return
        if self.raw_head is not None:
            if self.raw_head == "script":
                # HTMLParser uses a raw-text approximation for script.
                # Legacy comment openers enter HTML5 escaped script states
                # that it does not implement; don't certify ambiguous head
                # metadata. Retain the short suffix across callbacks.
                adjacent = self.script_data_tail + data
                require("<!--" not in adjacent, "unsupported HTML script escape state")
                self.script_data_tail = adjacent[-3:]
            return
        if self.in_title:
            # convert_charrefs is disabled, so validated reference callbacks
            # above are the only accepted route for ampersands in title text.
            require("&" not in data and "\x00" not in data and "\r" not in data,
                    "ambiguous HTML title text")
            self.title.append(data)
        else:
            require(not data.strip(" \t\n\r\f"), "unexpected HTML head text")


def _parse_article_head(source, expected_url, raw, *, require_dates):
    """Verify exact canonical URL and declared public document head metadata."""
    expected = canonical(source, expected_url)
    try:
        document = bounded_text(raw, MAX_HEAD_BYTES)
        doc = QuartzHead(document)
        doc.feed(document)
        doc.close()
    except (ValueError, TypeError, AssertionError):
        raise Blocked("invalid Quartz head") from None
    require(doc.head_closed and doc.title_seen and doc.canonical is not None,
            "incomplete Quartz head")
    require(canonical(source, doc.canonical) == expected, "Quartz canonical drift")
    title = metadata_text("".join(doc.title), MAX_TITLE, "Quartz title")
    if "og:title" in doc.meta:
        require(metadata_text(doc.meta["og:title"], MAX_TITLE, "Quartz og:title") == title,
                "conflicting Quartz title")
    if "og:url" in doc.meta:
        require(canonical(source, doc.meta["og:url"]) == expected, "Quartz og:url drift")
    require(isinstance(doc.language, str) and bool(LANG.fullmatch(doc.language)),
            "invalid Quartz language")
    published = (iso_utc(doc.meta.get("article:published_time"))
                 if require_dates or "article:published_time" in doc.meta else "")
    revised = (iso_utc(doc.meta.get("article:modified_time"))
               if require_dates or "article:modified_time" in doc.meta else "")
    if published and revised:
        require(datetime.fromisoformat(published.replace("Z", "+00:00")) <=
                datetime.fromisoformat(revised.replace("Z", "+00:00")),
                "public revision precedes publication")
    if source == "Blog":
        require(classify_sitemap("Blog", [expected]) == (expected,)
                and doc.language.split("-")[0].lower() in {"ko", "en"},
                "Blog canonical route/language unsupported")
    kind = {"Blog": "Article", "EK": "Knowledge", "R2A": "Research note"}[source]
    return EvidenceRecord(source, expected, title, kind, doc.language, published, revised)


def parse_quartz_head(source, expected_url, raw):
    require(source in {"EK", "R2A"}, "unexpected Quartz source")
    return _parse_article_head(source, expected_url, raw, require_dates=True)


def parse_blog_head(expected_url, raw):
    """Blog article metadata only. Missing dates stay empty, not inferred;
    the caller must reconcile RSS/head or block if required dates absent."""
    return _parse_article_head("Blog", expected_url, raw, require_dates=False)
