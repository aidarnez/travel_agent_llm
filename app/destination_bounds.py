"""Verified geographic search scopes for cities and compact travel regions."""
import math

from app.route_template_data import distance, norm, valid_coords

_SETTLEMENTS = {"city", "town", "village", "municipality", "borough", "hamlet"}
_REGIONS = {"island", "archipelago", "state", "province", "region", "county", "district", "islet"}
_MAX_REGION_SPAN_KM = 300


def _bbox(row):
    try:
        s, n, w, e = map(float, row["boundingbox"])
        if -90 <= s < n <= 90 and -180 <= w < e <= 180:
            return s, w, n, e
    except (KeyError, TypeError, ValueError):
        pass
    return None


def city_bounds(rows, radius=10):
    """Keep the established settlement scope and radius."""
    for row in rows:
        if row.get("addresstype") not in _SETTLEMENTS or not valid_coords(row):
            continue
        lat, lon = float(row["lat"]), float(row["lon"])
        dy, dx = radius/111, min(1.0, radius/(111*max(0.15, math.cos(math.radians(lat)))))
        south, north, west, east = max(-90,lat-dy), min(90,lat+dy), max(-180,lon-dx), min(180,lon+dx)
        box = _bbox(row)
        if box:
            s, w, n, e = box
            if s < lat < n and w < lon < e and n-s > .008 and e-w > .008:
                south,north,west,east = max(s,south),min(n,north),max(w,west),min(e,east)
        return (south,west,north,east), {"lat":lat,"lon":lon}
    return None


def region_bounds(rows, destination):
    """Accept a named compact island/region with an independent API bounding box.

    Never stretch a city radius or use an unbounded country/continent search.
    """
    query = norm(str(destination).split(",")[0])
    candidates = []
    for row in rows:
        if row.get("addresstype") not in _REGIONS and not (
            row.get("category", row.get("class")) == "place" and row.get("type") in _REGIONS
        ):
            continue
        if not valid_coords(row):
            continue
        aliases = row.get("namedetails") or {}
        names = [row.get("name"), str(row.get("display_name") or "").split(",")[0]]
        if isinstance(aliases, dict):
            names += [alias for key, value in aliases.items()
                      if key == "name" or key.startswith(("name:", "alt_name", "official_name", "short_name"))
                      for alias in str(value).split(";")]
        if not query or query not in {norm(value) for value in names if value}:
            continue
        box = _bbox(row)
        if not box:
            continue
        s, w, n, e = box
        lat, lon = float(row["lat"]), float(row["lon"])
        if not (s <= lat <= n and w <= lon <= e) or n-s < .008 or e-w < .008:
            continue
        # Reject malformed or excessively large extents, especially countries.
        if e-w > 5 or n-s > 5 or distance({"lat": s, "lon": w}, {"lat": n, "lon": e}) > _MAX_REGION_SPAN_KM:
            continue
        candidates.append((box, {"lat": lat, "lon": lon, "scope": "region"}))
    if not candidates:
        return None
    # Province and island may both be returned for the same name. Do not pick
    # between distant homonyms; nearby overlapping extents prefer API order.
    first_box, first_center = candidates[0]
    for box, _center in candidates[1:]:
        if not (first_box[0] <= box[2] and box[0] <= first_box[2]
                and first_box[1] <= box[3] and box[1] <= first_box[3]):
            return None
    return first_box, first_center


def within_destination(row, box, center):
    if not valid_coords(row):
        return False
    lat, lon = float(row["lat"]), float(row["lon"])
    return (box[0] <= lat <= box[2] and box[1] <= lon <= box[3]
            and (center.get("scope") == "region" or distance(row, center) <= 35))
