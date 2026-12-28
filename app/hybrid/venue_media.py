"""Resolve branch-specific media while importing OSM, outside trip requests."""

import html
import json
import re
from collections import Counter

from .geo import metres


def claim(entity, key):
    statements = [
        s
        for s in entity.get("claims", {}).get(key, [])
        if s.get("rank") != "deprecated"
    ]
    if len(statements) == 1:
        return statements[0].get("mainsnak", {}).get("datavalue", {}).get("value")


def branch_photo(entity, coords):
    point = claim(entity, "P625")
    photo = claim(entity, "P18")
    if not isinstance(point, dict) or not isinstance(photo, str):
        return
    if not re.fullmatch(r"[^|/\\?#]{1,240}\.(?:png|jpe?g|webp)", photo, re.I):
        return
    if (point.get("precision") or 0) > 0.001 or metres(
        coords, (point["latitude"], point["longitude"])
    ) > 75:
        return
    return "File:" + photo


def credit(page):
    images = page.get("imageinfo")
    if not images:
        return
    info = images[0]
    meta = info.get("extmetadata", {})

    def field(key):
        return html.unescape(
            re.sub("<[^>]*>", "", meta.get(key, {}).get("value", ""))
        ).strip()

    license_name = field("LicenseShortName")
    author = field("Artist")
    if (
        not author
        or len(author) > 160
        or not re.fullmatch(r"CC (?:BY|BY-SA) [1-4]\.0|CC0|Public domain", license_name)
    ):
        return
    if field("Restrictions") or field("Attribution"):
        return
    url = info.get("thumburl", "").split("?")[0]
    if not url.startswith(
        (
            "https://thumb.wikimedia.org/wikipedia/commons/",
            "https://upload.wikimedia.org/wikipedia/commons/",
        )
    ):
        return
    license_url = field("LicenseUrl")
    if not license_url.startswith("https://creativecommons.org/"):
        license_url = ""
    return dict(thumb=url, author=author, license=license_name, license_url=license_url)


def enrich(rows, client):
    """Use unique OSM wikidata (never brand:wikidata), then require coordinates and attribution."""
    selected = []
    for index, row in enumerate(rows):
        if row[2] != "meal":
            continue
        tags = json.loads(row[-1])
        q = tags.get("wikidata", "")
        if re.fullmatch(r"Q[1-9]\d*", q):
            selected.append((index, q, tags))
    counts = Counter(q for _, q, _ in selected)
    candidates = [
        (i, q, t) for i, q, t in selected if counts[q] == 1 and rows[i][4] is not None
    ][:40]
    if not candidates:
        return

    def api(host, **params):
        r = client.get(
            "https://" + host + "/w/api.php",
            params=dict(format="json", **params),
            follow_redirects=False,
            timeout=5,
        )
        r.raise_for_status()
        return r.json()

    entities = api(
        "www.wikidata.org",
        action="wbgetentities",
        ids="|".join(q for _, q, _ in candidates),
        props="claims|descriptions",
        languages="ru",
    ).get("entities", {})
    matches = []
    for i, q, tags in candidates:
        entity = entities.get(q, {})
        file = branch_photo(entity, rows[i][4:6])
        if file:
            matches.append((i, file, tags, entity))
    if not matches:
        return
    result = api(
        "commons.wikimedia.org",
        action="query",
        titles="|".join(file for _, file, _, _ in matches),
        prop="imageinfo",
        iiprop="url|extmetadata",
        iiurlwidth=500,
    )
    pages = {
        p["title"].replace("_", " "): p
        for p in result.get("query", {}).get("pages", {}).values()
    }
    for i, file, tags, entity in matches:
        source = credit(pages.get(file.replace("_", " "), {}))
        if source:
            tags["media_credit"] = source
            tags["wikimedia_commons"] = file
            text = entity.get("descriptions", {}).get("ru", {}).get("value", "")
            if text and len(text) > 35:
                tags.setdefault("description:ru", text)
            rows[i] = (*rows[i][:-1], json.dumps(tags, ensure_ascii=False))
