"""Verified public Marketplace metadata. No plugin downloads or credentials."""
from datetime import datetime, timezone
import json
import re
from urllib.parse import quote, urlsplit

import focus_curation as fc


def update_url_allowed(url, cfg):
    u = urlsplit(url)
    return (u.scheme == "https" and u.netloc == cfg["host"] and
            re.fullmatch(r"/api/plugins/[1-9][0-9]*/updates", u.path) is not None and
            u.query == "channel=&size=" + str(cfg["updates_page_size"]) and
            not u.fragment)


def read_json(client, url, cfg):
    raw = client.get(url, cfg["host"], cfg["max_bytes"], "application/json")
    fc.need(len(raw) <= cfg["max_bytes"], "Marketplace response too large")
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise fc.CollectionError("invalid Marketplace JSON") from None


def project_metadata(data, xml_id, plugin_id):
    fc.need(isinstance(data, dict) and data.get("xmlId") == xml_id and
            type(data.get("id")) is int and data["id"] == plugin_id,
            "Marketplace plugin identity mismatch")
    if data.get("isHidden") is not False or data.get("isBlocked") is not False:
        raise fc.VisibilityError("Marketplace plugin visibility not confirmed")
    downloads = data.get("downloads")
    fc.need(downloads is None or (type(downloads) is int and downloads >= 0),
            "invalid Marketplace download metric")
    return downloads


def stable_update(data, cfg, now):
    fc.need(isinstance(data, list) and len(data) <= cfg["updates_page_size"],
            "invalid Marketplace update list")
    candidates, ids = [], set()
    for row in data:
        fc.need(isinstance(row, dict) and fc.positive(row.get("id")) and row["id"] not in ids,
                "invalid Marketplace update identity")
        ids.add(row["id"])
        fc.need(isinstance(row.get("channel"), str) and
                all(type(row.get(key)) is bool for key in ("approve", "listed", "hidden")),
                "invalid Marketplace update eligibility")
        if (row.get("channel") != "" or row.get("approve") is not True or
                row.get("listed") is not True or row.get("hidden") is not False):
            continue
        version, stamp = row.get("version"), row.get("cdate")
        fc.need(isinstance(version, str) and len(version) <= 100 and
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]*", version) and
                not version.upper().endswith("-SNAPSHOT"), "invalid stable version")
        fc.need(isinstance(stamp, str) and re.fullmatch(r"[0-9]{13}", stamp),
                "invalid Marketplace update timestamp")
        date = datetime.fromtimestamp(int(stamp) / 1000, timezone.utc)
        if date <= now:
            candidates.append((date, row["id"], version))
    return max(candidates, default=None)


def collect_marketplace(client, policy, xml_id, plugin_id, now):
    cfg = policy["advanced"]["portfolio"]["marketplace"]
    fc.need(isinstance(xml_id, str) and fc.SLUG.fullmatch(xml_id) and
            xml_id not in {".", ".."} and fc.positive(plugin_id), "invalid plugin identity")
    origin = "https://" + cfg["host"]
    url = origin + "/api/plugins/intellij/" + quote(xml_id, safe="")
    updates_url = origin + "/api/plugins/" + str(plugin_id) + "/updates?channel=&size=" + str(cfg["updates_page_size"])
    project_metadata(read_json(client, url, cfg), xml_id, plugin_id)
    update = stable_update(read_json(client, updates_url, cfg), cfg, now)
    downloads = project_metadata(read_json(client, url, cfg), xml_id, plugin_id)
    if update is None:
        return None
    date, update_id, version = update
    return {"channel": "JetBrains Marketplace", "version": version,
            "published": date.isoformat(), "update_id": update_id,
            "downloads": downloads, "evidence_url": updates_url,
            "plugin_id": plugin_id, "xml_id": xml_id}
