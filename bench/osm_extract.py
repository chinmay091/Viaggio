"""
Turn Geofabrik .osm.pbf extracts into the OSM provider's input format: Overpass
JSON, {"elements": [...]}, holding the named points of interest inside a bbox.
Several extracts can be given; an object that sits in two (along a shared border)
is kept once.
Nodes keep their coordinates; ways get "center" = the middle of their bounding
box, as Overpass's "out center" does. Relations are skipped (their geometry
needs member ways resolved); the summary says how many there were.

The ingestion benchmark replays the output through the app's own path:
    manage.py ingest_places --provider osm --fixture <out>

Runs in a throwaway container, nothing to install locally:
    docker run --rm -v "$PWD/bench:/bench" python:3.12-slim sh -c \
      "apt-get update -qq && apt-get install -y -qq libexpat1 && pip install -q osmium==4.0.2 &&
       python /bench/osm_extract.py /bench/data/western-zone-261217.osm.pbf \
       /bench/data/southern-zone-261217.osm.pbf --bbox 60,5,100,40 --out /bench/data/osm_pois.json"
"""

import argparse
import hashlib
import json
import time
from collections import Counter

import osmium

# Same keys as apps.ingestion.providers.osm.POI_KEYS (this script runs without Django).
POI_KEYS = ("amenity", "tourism", "shop", "leisure", "historic", "healthcare", "office", "craft")


def poi_tags(obj) -> dict | None:
    tags = {t.k: t.v for t in obj.tags}
    if tags.get("name") and any(tags.get(k) for k in POI_KEYS):
        return tags
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("pbf", nargs="+")
    parser.add_argument("--bbox", required=True, help="west,south,east,north")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    west, south, east, north = (float(v) for v in args.bbox.split(","))

    def inside(lat: float, lon: float) -> bool:
        return south <= lat <= north and west <= lon <= east

    started = time.time()
    elements, kinds, relations, seen, duplicates = [], Counter(), 0, set(), 0

    def objects():
        for pbf in args.pbf:
            yield from (
                osmium.FileProcessor(pbf)
                .with_locations()                              # node locations for way centers
                .with_filter(osmium.filter.KeyFilter("name"))  # applied after the location index
            )

    for obj in objects():
        tags = poi_tags(obj)
        if tags is None:
            continue
        key = (obj.type_str(), obj.id)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        if obj.is_node():
            if obj.location.valid() and inside(obj.location.lat, obj.location.lon):
                elements.append({"type": "node", "id": obj.id, "lat": round(obj.location.lat, 7),
                                 "lon": round(obj.location.lon, 7), "tags": tags})
                kinds["node"] += 1
        elif obj.is_way():
            locs = [n.location for n in obj.nodes if n.location.valid()]
            if not locs:
                continue
            lat = (min(l.lat for l in locs) + max(l.lat for l in locs)) / 2
            lon = (min(l.lon for l in locs) + max(l.lon for l in locs)) / 2
            if inside(lat, lon):
                elements.append({"type": "way", "id": obj.id,
                                 "center": {"lat": round(lat, 7), "lon": round(lon, 7)}, "tags": tags})
                kinds["way"] += 1
        else:
            relations += 1

    payload = json.dumps({
        "generator": "bench/osm_extract.py from " + ", ".join(p.split("/")[-1] for p in args.pbf) + f", bbox {args.bbox}",
        "osm3s": {"copyright": "The data included in this document is from www.openstreetmap.org. "
                               "The data is made available under ODbL."},
        "elements": elements,
    }, ensure_ascii=False)
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(payload)
    print(json.dumps({
        "out": args.out, "bbox": args.bbox, "elements": len(elements), **kinds,
        "relations_skipped": relations, "cross_file_duplicates": duplicates, "seconds": round(time.time() - started, 1),
        "sha256": hashlib.sha256(payload.encode()).hexdigest(),
    }))


if __name__ == "__main__":
    main()
