"""Stable-channel Marketplace metadata, without downloading plugins."""
from urllib.parse import quote
import re
import xml.etree.ElementTree as ET

import focus_curation as fc


def stable_version(data, group, xml_id, max_bytes):
    fc.need(len(data) <= max_bytes and b"\x00" not in data, "invalid Marketplace metadata")
    text = data.decode("utf-8-sig")
    fc.need(not re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.I),
            "unsafe Marketplace XML")
    root = ET.fromstring(text)
    fc.need(root.tag == "metadata" and root.findtext("groupId") == group and
            root.findtext("artifactId") == xml_id, "Marketplace artifact identity mismatch")
    release = root.findtext("versioning/release")
    versions = {x.text for x in root.findall("versioning/versions/version") if x.text}
    fc.need(release and release in versions and not release.endswith("-SNAPSHOT"),
            "Marketplace stable release unavailable")
    fc.need(len(release) <= 100 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]*", release),
            "invalid Marketplace version")
    return release


def collect_marketplace(client, policy, xml_id):
    cfg = policy["advanced"]["portfolio"]["marketplace"]
    fc.need(fc.SLUG.fullmatch(xml_id) and xml_id not in {".", ".."}, "invalid plugin identity")
    # The documented empty/default Maven channel is Stable.
    url = "https://" + cfg["host"] + "/maven/" + cfg["group"].replace(".", "/") + \
          "/" + quote(xml_id, safe="") + "/maven-metadata.xml"
    data = client.get(url, cfg["host"], cfg["max_bytes"], "application/xml, text/xml")
    return {"channel": "JetBrains Marketplace", "version": stable_version(
        data, cfg["group"], xml_id, cfg["max_bytes"]), "evidence_url": url}
