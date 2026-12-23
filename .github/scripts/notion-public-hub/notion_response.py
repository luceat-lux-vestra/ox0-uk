"""Pure normalization of reviewed Notion REST response shapes.

No HTTP, credentials, SDK, runtime transport, workspace or source access.
A public_url observation is not evidence of full sharing/ACL state.
Supplied pages/cursors must be captured independently by an authorized
read layer; this module never follows a returned next_url.
"""
from dataclasses import dataclass
from urllib.parse import urlsplit
import re

import hub_projection as h

MAX_PAGES = 20
MAX_PAGE_ITEMS = 100
MAX_CURSOR = 2048
DEFAULT_ANNOTATIONS = {
    "bold": False, "italic": False, "strikethrough": False,
    "underline": False, "code": False, "color": "default",
}
TEXT_TYPES = {"title", "rich_text"}
KNOWN_COLORS = {"default", "gray", "brown", "orange", "yellow", "green",
                "blue", "purple", "pink", "red"}


@dataclass(frozen=True)
class PropertyPage:
    cursor: str | None
    response: dict


@dataclass(frozen=True)
class NormalizedPage:
    page_id: str
    database_id: str
    source_id: str
    properties: dict
    public_url: str | None
    archived: bool
    in_trash: bool
    children_empty_verified: bool
    complete_properties_verified: bool


def validate_target(target):
    h.require(isinstance(target, dict) and set(target) ==
              {"landing_id", "database_id", "source_id", "schema", "properties"},
              "invalid reviewed target")
    ids = [h.uuid_text(target[k]) for k in ("landing_id", "database_id", "source_id")]
    h.require(len(set(ids)) == 3, "ambiguous target ancestry")
    schema, props = target["schema"], target["properties"]
    h.require(schema in (h.PROJECT_SCHEMA, h.PUBLICATION_SCHEMA)
              and isinstance(props, dict) and set(props) == set(schema)
              and all(isinstance(i, str) and h.TOKEN.fullmatch(i) for i in props.values())
              and len(set(props.values())) == len(props), "invalid reviewed property schema")
    return schema, props


def validate_options(target, approved_options):
    schema, _ = validate_target(target)
    expected_fields = {k for k, t in schema.items() if t in {"select", "multi_select"}}
    h.require(isinstance(approved_options, dict) and set(approved_options) == expected_fields,
              "missing reviewed option schema")
    for field, options in approved_options.items():
        h.require(isinstance(options, dict) and len(options) <= 100, "invalid option inventory")
        seen = set()
        for ident, meta in options.items():
            h.require(isinstance(ident, str) and h.TOKEN.fullmatch(ident)
                      and isinstance(meta, dict) and set(meta) == {"id", "name", "color"}
                      and meta.get("id") == ident and isinstance(meta.get("color"), str)
                      and meta["color"] in KNOWN_COLORS, "invalid reviewed option metadata")
            name = h.public_text(meta["name"], max_len=100)
            h.require(name.casefold() not in seen, "ambiguous reviewed option names")
            seen.add(name.casefold())
        names = {x["name"] for x in options.values()}
        if field == "Source":
            h.require(names == h.SOURCES, "unexpected source options")
        elif field == "Kind":
            h.require(names == (h.PROJECT_KINDS if schema == h.PROJECT_SCHEMA else h.PUBLICATION_KINDS),
                      "unexpected kind options")
    return approved_options


def options_from_source(target, raw_source):
    """Extract exact option IDs/names/colors from a separately reviewed source."""
    schema, props = validate_target(target)
    h.require(isinstance(raw_source, dict) and raw_source.get("object") == "data_source"
              and raw_source.get("id") == target["source_id"] and raw_source.get("in_trash") is False
              and raw_source.get("parent") == {"type": "database_id", "database_id": target["database_id"]},
              "unverified catalog source")
    raw = raw_source.get("properties")
    h.require(isinstance(raw, dict) and set(raw) == set(schema), "unexpected source schema")
    options = {}
    for name, typ in schema.items():
        prop = raw[name]
        h.require(isinstance(prop, dict) and prop.get("id") == props[name]
                  and prop.get("type") == typ and prop.get("name", name) == name,
                  "source property identity changed")
        if typ not in ("select", "multi_select"):
            continue
        body = prop.get(typ)
        h.require(isinstance(body, dict) and isinstance(body.get("options"), list)
                  and len(body["options"]) <= 100, "invalid source options")
        entries = {}
        for option in body["options"]:
            h.require(isinstance(option, dict) and isinstance(option.get("id"), str)
                      and option["id"] not in entries, "duplicate source option")
            entries[option["id"]] = {k: option.get(k) for k in ("id", "name", "color")}
        options[name] = entries
    return validate_options(target, options)


def _list_pages(pages, expected_type, *, property_id=None, property_type=None):
    """Bound complete caller-supplied pagination; no URL following."""
    h.require(isinstance(pages, (tuple, list)) and 0 < len(pages) <= MAX_PAGES,
              "missing or over-bound response pagination")
    expected = None
    seen = set()
    results = []
    for ix, page in enumerate(pages):
        h.require(type(page) is PropertyPage and page.cursor == expected
                  and page.cursor not in seen, "response cursor chain mismatch")
        seen.add(page.cursor)
        res = page.response
        h.require(isinstance(res, dict) and res.get("object") == "list"
                  and res.get("type") == expected_type and isinstance(res.get(expected_type), dict)
                  and type(res.get("has_more")) is bool and isinstance(res.get("results"), list)
                  and len(res["results"]) <= MAX_PAGE_ITEMS and "next_cursor" in res,
                  "malformed response list")
        status = res.get("request_status")
        if "request_status" in res:
            h.require(isinstance(status, dict) and status.get("type") == "complete"
                      and status.get("incomplete_reason") is None, "incomplete response list")
        if expected_type == "property_item":
            descriptor = res["property_item"]
            h.require(descriptor.get("id") == property_id and descriptor.get("type") == property_type
                      and property_type in descriptor and isinstance(descriptor[property_type], dict),
                      "property list identity mismatch")
            # The descriptor may contain next_url, but it is neither followed
            # nor used to form an endpoint. Cursor is the only accepted continuation.
            h.require("next_url" not in descriptor or descriptor["next_url"] is None
                      or isinstance(descriptor["next_url"], str), "malformed property pagination descriptor")
        results.extend(res["results"])
        h.require(len(results) <= MAX_PAGE_ITEMS, "response item inventory over bound")
        expected = res["next_cursor"]
        if res["has_more"]:
            h.require(ix+1 < len(pages) and isinstance(expected, str) and 0 < len(expected) <= MAX_CURSOR
                      and all(ord(c)>=32 and ord(c)!=127 for c in expected),
                      "incomplete response cursor inventory")
        else:
            h.require(ix+1 == len(pages) and expected is None, "response pagination termination mismatch")
    return results


def _plain_fragments(value):
    h.require(isinstance(value, list) and len(value) <= 100, "invalid plain rich text")
    chunks = []
    for part in value:
        h.require(isinstance(part, dict) and set(part) == {"type","text","annotations","plain_text","href"}
                  and part["type"] == "text" and isinstance(part["text"], dict)
                  and set(part["text"]) == {"content","link"} and part["text"]["link"] is None
                  and part["href"] is None and part["annotations"] == DEFAULT_ANNOTATIONS
                  and all(type(part["annotations"][k]) is bool for k in DEFAULT_ANNOTATIONS if k != "color")
                  and isinstance(part["annotations"]["color"],str),
                  "unexpected rich text link, mention or formatting")
        content = part["text"]["content"]
        h.require(isinstance(content, str) and 0 < len(content) <= 2000
                  and part["plain_text"] == content and all(ord(c)>=32 and ord(c)!=127 for c in content),
                  "inconsistent rich text content")
        chunks.append(content)
    text = "".join(chunks)
    h.require(len(text) <= 2000, "normalized plain text over bound")
    return [{"text": {"content": text}}] if text else []


def _property_list(pages, ident, typ):
    items = _list_pages(pages, "property_item", property_id=ident, property_type=typ)
    values = []
    for item in items:
        h.require(isinstance(item, dict) and set(item) == {"object","id","type",typ}
                  and item["object"] == "property_item" and item["id"] == ident
                  and item["type"] == typ, "unexpected paginated property item")
        values.append(item[typ])
    return _plain_fragments(values)


def _option(value, field, options):
    h.require(isinstance(value, dict) and set(value) == {"id","name","color"}
              and isinstance(value["id"], str) and value["id"] in options[field]
              and value == options[field][value["id"]], "unexpected select option identity/metadata")
    return {"id":value["id"]}


def _date(value):
    if value is None:
        return None
    h.require(isinstance(value, dict) and set(value) == {"start","end","time_zone"}
              and value["end"] is None and value["time_zone"] is None,
              "unexpected public date range/time zone")
    start = h.exact_public_date(value["start"])
    h.require(start is not None, "missing public date start")
    return {"start":start}


def _url(value, field, schema, normalized, props, options, extra_hosts):
    h.require(isinstance(value, str), "missing public URL")
    if schema == h.PROJECT_SCHEMA:
        canonical = h.canonical_public_url(value, {"github.com"})
        segments = urlsplit(canonical).path.lstrip("/").split("/")
        h.require(len(segments) == 2 and segments[0] == h.OWNER
                  and h.REPO.fullmatch(segments[1]) and segments[1] not in (".",".."),
                  "unexpected repository URL")
    else:
        source_id = normalized[props["Source"]]["select"]["id"]
        source = options["Source"][source_id]["name"]
        h.require(set(extra_hosts or {}) <= {"Books","Research"}, "unexpected source host authority")
        hosts = {**h.KNOWN_HOSTS, **(extra_hosts or {})}.get(source,set())
        canonical = h.canonical_public_url(value, hosts)
    h.require(canonical == value, "noncanonical public URL response")
    return canonical


def _public_url(value):
    if value is None:
        return None
    try:
        p = urlsplit(value)
        h.require(isinstance(value, str) and 0 < len(value) <= 2000 and p.scheme == "https"
                  and bool(p.hostname) and p.netloc == p.hostname and p.path.startswith("/")
                  and not p.query and not p.fragment and "?" not in value and "#" not in value
                  and not any(c.isspace() or ord(c)<32 or ord(c)==127 for c in value),
                  "invalid public page URL observation")
    except (TypeError, ValueError, AttributeError):
        raise h.Blocked("invalid public page URL observation") from None
    return value


def normalize_page(raw, target, approved_options, *, expected_page_id=None,
                   property_pages=None, children_pages=None,
                   require_complete_properties=False, require_empty_children=False,
                   extra_hosts=None):
    """Normalize documented Page response to minimal reviewed create payload.

    The response may be public/archived/trashed as an *observation*; use
    assert_matches for a private-draft seed readback. Sharing/ACL not proven.
    """
    try:
        schema, props = validate_target(target)
        options = validate_options(target, approved_options)
        h.require(type(require_complete_properties) is bool and type(require_empty_children) is bool,
                  "invalid requested proof scope")
        h.require(isinstance(raw, dict) and raw.get("object") == "page", "invalid page observation")
        page_id = h.uuid_text(raw.get("id"))
        h.require(expected_page_id is None or page_id == h.uuid_text(expected_page_id),
                  "page identity changed")
        parent = raw.get("parent")
        h.require(isinstance(parent, dict) and set(parent) == {"type","data_source_id","database_id"}
                  and parent["type"] == "data_source_id"
                  and h.uuid_text(parent["data_source_id"]) == target["source_id"]
                  and h.uuid_text(parent["database_id"]) == target["database_id"],
                  "unverified page source/database ancestry")
        h.require("public_url" in raw and type(raw.get("is_archived")) is bool
                  and type(raw.get("in_trash")) is bool, "missing page visibility/archive observation")
        public_url = _public_url(raw["public_url"])
        # Do not accept a visible icon/cover/custom content binding on a
        # metadata-only article/project. Provider-generated timestamps,
        # creator IDs and normal app URLs are ignored, not copied.
        h.require(raw.get("icon") is None and raw.get("cover") is None
                  and raw.get("custom_page") is None, "unexpected page content metadata")
        values = raw.get("properties")
        h.require(isinstance(values, dict) and set(values) == set(schema), "unexpected page property schema")
        for field, typ in schema.items():
            entry = values[field]
            h.require(isinstance(entry, dict) and set(entry) == {"id","type",typ}
                      and entry["id"] == props[field] and entry["type"] == typ,
                      "page property identity/type mismatch")
        text_ids = {props[k] for k,t in schema.items() if t in TEXT_TYPES}
        if property_pages is None:
            property_pages = {}
        h.require(isinstance(property_pages, dict) and set(property_pages) <= text_ids,
                  "unexpected property retrieval inventory")
        complete = set(property_pages) == text_ids
        h.require(not require_complete_properties or complete, "missing complete text property retrieval")
        normalized = {}
        for field, typ in schema.items():
            ident, value = props[field], values[field][typ]
            if typ in TEXT_TYPES:
                data = _plain_fragments(value)
                h.require(typ != "title" or bool(data), "empty page title")
                if ident in property_pages:
                    retrieved = _property_list(property_pages[ident], ident, typ)
                    h.require(retrieved == data, "page and property retrieval conflict")
            elif typ == "date":
                data = _date(value)
            elif typ == "select":
                data = _option(value, field, options)
            elif typ == "multi_select":
                h.require(isinstance(value, list) and len(value) <= 100, "invalid multiselect response")
                data = [_option(x, field, options) for x in value]
                h.require(len({x["id"] for x in data}) == len(data), "duplicate multiselect ID")
                data.sort(key=lambda x: options[field][x["id"]]["name"])
            elif typ == "url":
                continue  # validate after source/kind options are known
            else:
                raise h.Blocked("unsupported page property type")
            normalized[ident] = {typ:data}
        for field, typ in schema.items():
            if typ == "url":
                ident = props[field]
                normalized[ident] = {"url": _url(values[field]["url"],field,schema,normalized,props,options,extra_hosts)}
        if schema == h.PUBLICATION_SCHEMA:
            selected_source = options["Source"][normalized[props["Source"]]["select"]["id"]]["name"]
            selected_kind = options["Kind"][normalized[props["Kind"]]["select"]["id"]]["name"]
            h.require(selected_kind in h.SOURCE_KINDS[selected_source], "unexpected publication kind")
            if selected_source in {"Blog","EK","R2A"}:
                h.require(normalized[props["Published"]]["date"] is not None
                          and (selected_source=="Blog" or normalized[props["Revised"]]["date"] is not None),
                          "missing verified publication timestamp")
        empty = False
        if children_pages is not None:
            children = _list_pages(children_pages,"block")
            # Any returned child is sufficient to refute metadata-only
            # create/readback. Never copy or inspect arbitrary child content.
            empty = not children
        h.require(not require_empty_children or empty, "missing verified empty page children")
        return NormalizedPage(page_id,target["database_id"],target["source_id"],
                              normalized,public_url,raw["is_archived"],raw["in_trash"],empty,complete)
    except h.Blocked:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise h.Blocked("invalid page observation; stop") from None


def normalize_expected(properties):
    h.require(isinstance(properties, dict), "invalid reviewed page payload")
    out = {}
    for ident, entry in properties.items():
        h.require(isinstance(ident,str) and isinstance(entry,dict) and len(entry)==1,
                  "invalid reviewed page property")
        typ, v = next(iter(entry.items()))
        if typ in TEXT_TYPES:
            h.require(isinstance(v,list) and len(v)<=100, "invalid reviewed plain text")
            chunks=[]
            for x in v:
                h.require(isinstance(x,dict) and set(x)=={"text"}
                          and isinstance(x["text"],dict) and set(x["text"])=={"content"}
                          and isinstance(x["text"]["content"],str)
                          and 0<len(x["text"]["content"])<=2000,
                          "invalid reviewed plain fragment")
                chunks.append(x["text"]["content"])
            joined="".join(chunks)
            h.require(len(joined)<=2000, "reviewed plain text over bound")
            v=[{"text":{"content":joined}}] if joined else []
        elif typ=="date" and v is not None:
            h.require(isinstance(v,dict) and set(v)=={"start"}, "invalid reviewed date")
            start=h.exact_public_date(v["start"])
            h.require(start is not None, "invalid reviewed date")
            v={"start":start}
        elif typ=="multi_select":
            h.require(isinstance(v,list) and len(v)<=100
                      and all(isinstance(x,dict) and set(x)=={"id"} and isinstance(x["id"],str) for x in v),
                      "invalid reviewed multi-select")
            h.require(len({x["id"] for x in v})==len(v), "duplicate reviewed option IDs")
            v=sorted(v,key=lambda x:x["id"])
        out[ident]={typ:v}
    return out


def assert_matches(page, expected_properties, *, require_private=True,
                   require_empty_children=True, require_complete_properties=True):
    """Compare semantic readback; returns no ownership or sharing assertion."""
    h.require(type(page) is NormalizedPage and all(type(v) is bool for v in
              (require_private,require_empty_children,require_complete_properties)),
              "invalid normalized page readback")
    h.require(not page.archived and not page.in_trash, "archived/trashed page readback")
    if require_private:
        h.require(page.public_url is None, "unexpected published page readback")
    h.require(not require_empty_children or page.children_empty_verified,
              "unverified metadata-only page")
    h.require(not require_complete_properties or page.complete_properties_verified,
              "unverified complete property readback")
    h.require(normalize_expected(page.properties)==normalize_expected(expected_properties),
              "page readback differs from reviewed payload")
    return True
