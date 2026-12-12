"""Validate the public contract and optionally stage an explicit Pages artifact."""
import argparse
from html.parser import HTMLParser
from pathlib import Path
import re
import shutil
import unicodedata
from urllib.parse import unquote
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ("index.html", "styles.css", "robots.txt", "sitemap.xml")
CANONICAL = "https://ox0.uk/"
REQUIRED_LINKS = {
    "#main", "#projects", "#about", "./",
    "https://ek.ox0.uk/", "https://r2a.ox0.uk/", "https://blog.ox0.uk/",
    "https://github.com/luceat-lux-vestra",
}
FORBIDDEN = ("npm.ox0.uk", "stats.ox0.uk", "syncthing.ox0.uk")
# Explicit output contract, independent of the runtime Unicode database.
# Surrogates are not UTF-8 encodable Unicode scalar values.
DISALLOWED_PUBLIC_CHARACTERS = re.compile(
    r"[\u1100-\u11ff\u302e-\u302f\u3130-\u318f\u3200-\u321e\u3260-\u327f"
    r"\ua960-\ua97f\uac00-\ud7a3\ud7b0-\ud7ff\ud800-\udfff\uffa0-\uffdc]")


def require(condition, message):
    if not condition:
        raise SystemExit(f"FAIL: {message}")


def public_text_allowed(value):
    return not any(host in value.casefold() for host in FORBIDDEN)


def public_characters_allowed(value):
    return DISALLOWED_PUBLIC_CHARACTERS.search(value) is None


def public_display_allowed(value):
    """English display-text subset: Latin letters, punctuation and symbols."""
    return public_characters_allowed(value) and all(
        not c.isalpha() or "LATIN" in unicodedata.name(c, "") for c in value)


DISPLAY_ATTRIBUTES = frozenset({"alt", "title", "aria-label", "aria-description",
                                "placeholder", "label", "value", "summary"})


def navigation_allowed(value):
    return isinstance(value, str) and (value.startswith(("#", "https://")) or value == "./")


def check_public_text(value, context):
    require(public_text_allowed(value), f"operations host in {context}")


class Site(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids = set()
        self.links = set()
        self.canonicals = []
        self.stylesheets = []
        self.h1 = 0
        self.main = 0
        self.text = []

    def handle_data(self, data):
        check_public_text(data, "HTML text")
        self.text.append(data)

    def handle_starttag(self, tag, attrs):
        require(len(attrs) == len({key for key, _ in attrs}),
                f"duplicate attribute on {tag}")
        attrs = dict(attrs)
        for key, value in attrs.items():
            if value is not None:
                check_public_text(unquote(value), f"HTML attribute on {tag}")
                # HTMLParser has decoded character references. All attribute
                # values share the public character contract, including ARIA.
                require(public_characters_allowed(value), f"invalid public attribute characters: {key}")
                display = key in DISPLAY_ATTRIBUTES or (key == "content" and tag == "meta" and
                    (attrs.get("name") in {"description", "author", "keywords", "application-name"} or
                     attrs.get("property") in {"og:title", "og:description", "twitter:title", "twitter:description"}))
                if display:
                    require(public_display_allowed(value), f"invalid public attribute characters: {key}")
        require(tag not in {"script", "iframe", "object", "embed"},
                f"runtime content: {tag}")
        require(not any(key.startswith("on") for key in attrs),
                f"inline event handler on {tag}")
        if "id" in attrs:
            ident = attrs["id"]
            require(ident and ident not in self.ids, f"duplicate or empty id: {ident}")
            self.ids.add(ident)
        if tag == "html":
            require(attrs.get("lang"), "missing document language")
        if tag == "h1":
            self.h1 += 1
        if tag == "main":
            self.main += 1
        if tag == "a":
            href = attrs.get("href") or ""
            require(navigation_allowed(href),
                    f"unsupported navigation: {href}")
            self.links.add(href)
        if tag == "link" and attrs.get("rel") == "canonical":
            self.canonicals.append(attrs.get("href"))
        if tag == "link" and attrs.get("rel") == "stylesheet":
            self.stylesheets.append(attrs.get("href"))


def validate(root=None):
    root = ROOT if root is None else root
    for name in PUBLIC:
        path = root / name
        require(path.is_file() and not path.is_symlink() and path.stat().st_size,
                f"missing, empty or symlinked public file: {name}")
        check_public_text(path.read_text(encoding="utf-8"), name)

    html = (root / "index.html").read_text(encoding="utf-8")
    require(public_characters_allowed(html), "invalid public HTML characters")
    site = Site()
    site.feed(html)
    site.close()
    check_public_text("".join(site.text), "HTML text")
    require(public_display_allowed("".join(site.text)), "invalid public text characters")
    require(site.canonicals == [CANONICAL], "canonical mismatch")
    require(site.stylesheets == ["./styles.css"], "stylesheet contract mismatch")
    require(site.h1 == 1 and site.main == 1, "expected one h1 and one main")
    require(site.links >= REQUIRED_LINKS, f"missing links: {REQUIRED_LINKS - site.links}")
    require(all(link[1:] in site.ids for link in site.links if link.startswith("#")),
            "broken fragment link")
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    xml = (root / "sitemap.xml").read_text(encoding="utf-8")
    # This fixed-format sitemap never needs a DTD or entity declarations.
    require("<!DOCTYPE" not in xml and "<!ENTITY" not in xml, "sitemap DTD or entity declaration")
    sitemap = ET.fromstring(xml)
    require(sitemap.tag == "{" + ns["s"] + "}urlset", "invalid sitemap root")
    require([loc.text for loc in sitemap.findall("./s:url/s:loc", ns)] == [CANONICAL],
            "sitemap mismatch")
    robots = (root / "robots.txt").read_text(encoding="utf-8").splitlines()
    require([line for line in robots if line.startswith("Sitemap:")] ==
            [f"Sitemap: {CANONICAL}sitemap.xml"], "robots sitemap mismatch")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path)
    args = parser.parse_args()
    validate()
    if args.stage:
        # Refuse pre-existing directories rather than accidentally publishing extra files.
        args.stage.mkdir(parents=True, exist_ok=False)
        for name in PUBLIC:
            shutil.copyfile(ROOT / name, args.stage / name)
        require({path.name for path in args.stage.iterdir()} == set(PUBLIC),
                "unexpected artifact contents")
    print("PASS: public site contract")


if __name__ == "__main__":
    main()
