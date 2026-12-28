"""Build the bundled offline city layers from cached OpenFreeMap PBFs.

Usage: python scripts/build_city_maps.py PATH_TO_TILE_DIR
Requires mapbox-vector-tile 2.x and shapely 2.x. Tile names are z-x-y.pbf.
We use z12 plus a z13 detail inset, all in Web Mercator. See web/maps/LICENSE.md.
"""

import gzip
import json
import sys
from pathlib import Path

import mapbox_vector_tile
from shapely.affinity import affine_transform
from shapely.geometry import box, shape

CITIES = {
    "kzn": (2607, 1280, 5214, 2559),
    "spb": (2393, 1191, 4786, 2382),
    "msk": (2476, 1280, 4952, 2561),
    "klg": (2461, 1305, 4921, 2610),
}
ROADS = {"motorway": 5, "trunk": 5, "primary": 5, "secondary": 4, "tertiary": 4, "minor": 3, "service": 3, "rail": 2}
EXTENT = 4096


def parts(geom):
    if geom.is_empty:
        return
    if hasattr(geom, "geoms"):
        for member in geom.geoms:
            yield from parts(member)
    elif geom.geom_type == "Polygon":
        yield [geom.exterior, *geom.interiors]
    elif geom.geom_type == "LineString":
        yield [geom]


def extract(src, z, x, y, origin, clip):
    file = src / f"{z}-{x}-{y}.pbf"
    layers = mapbox_vector_tile.decode(file.read_bytes(), default_options={"y_coord_down": True})
    scale = 2 ** (12 - z)
    offset = [round((p * scale - base) * EXTENT) for p, base in zip((x, y), origin, strict=False)]
    paths = [[] for _ in range(6)]
    names = []
    for key in ("landcover", "landuse", "park", "water", "transportation", "transportation_name"):
        for feature in layers.get(key, {}).get("features", []):
            p = feature["properties"]
            cls = p.get("class")
            if key == "water":
                idx = 1
            elif key in ("landuse", "landcover", "park"):
                if key != "park" and cls not in ("grass", "wood", "forest", "park", "cemetery", "allotments", "garden"):
                    continue
                idx = 0
            elif cls in ROADS:
                idx = ROADS[cls]
            else:
                continue
            geom = shape(feature["geometry"])
            if not geom.is_valid:
                geom = geom.buffer(0)
            geom = geom.intersection(box(0, 0, EXTENT, EXTENT))
            geom = affine_transform(geom, [scale, 0, 0, scale, *offset])
            if clip is not None:
                geom = geom.difference(clip)
            for part in parts(geom.simplify(1.6)):
                if key == "transportation_name":
                    name = p.get("name:ru") or p.get("name")
                    line = part[0]
                    if name and line.length > 200:
                        mid = line.length / 2
                        names.append(
                            [name, *[round(v) for d in (mid - 40, mid + 40) for v in line.interpolate(d).coords[0]]]
                        )
                else:
                    paths[idx].append(
                        "".join(
                            "M" + " ".join(f"{round(a)},{round(b)}" for a, b in ring.coords) + ("Z" if idx < 2 else "")
                            for ring in part
                        )
                    )
    return ["".join(layer) for layer in paths], names


def build(src, name, center):
    dest = Path("web/maps")
    dest.mkdir(exist_ok=True)
    cx, cy, dx, dy = center
    origin = [cx - 2, cy - 2]
    region = box(*[(v / 2 - o) * EXTENT for v, o in zip([dx - 2, dy - 2, dx + 2, dy + 2], origin * 2, strict=False)])
    data = {"origin": origin, "tiles": []}
    for z, a, b in [(12, cx, cy), (13, dx, dy)]:
        for x in range(a - 2, a + 2):
            for y in range(b - 2, b + 2):
                paths, labels = extract(src, z, x, y, origin, region if z == 12 else None)
                if any(paths):
                    data["tiles"].append([z, x, y, paths, labels])
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    (dest / f"{name}.bin").write_bytes(gzip.compress(raw, mtime=0))
    print(name, len(raw), flush=True)


if __name__ == "__main__":
    for key, center in CITIES.items():
        build(Path(sys.argv[1]), key, center)
