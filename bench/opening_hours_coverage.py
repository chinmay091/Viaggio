"""
How many places list opening hours, and how many of those strings the parser understands.

    docker compose exec bench_api python /bench/opening_hours_coverage.py

Reads every active place's OSM ``opening_hours`` from the benchmark database and runs
apps.places.opening_hours.parse on each distinct string. Writes the totals and the most
common strings it could not parse (bench/results/opening_hours_coverage.json).
"""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import commit_hash, setup_django, write_result  # noqa: E402

setup_django()

from apps.places.models import Place  # noqa: E402
from apps.places.opening_hours import parse  # noqa: E402

active = Place.objects.filter(is_active=True)
total = active.count()
strings = Counter(active.filter(opening_hours__has_key="osm").values_list("opening_hours__osm", flat=True))
with_hours = sum(strings.values())
unparsed = Counter({raw: n for raw, n in strings.items() if parse(raw) is None})
parsed = with_hours - sum(unparsed.values())

result = {
    "commit": commit_hash(),
    "active_places": total,
    "places_with_hours": with_hours,
    "distinct_strings": len(strings),
    "places_parsed": parsed,
    "places_unparsed": with_hours - parsed,
    "parsed_share_of_places_with_hours": round(parsed / with_hours, 4) if with_hours else None,
    "parsed_share_of_all_places": round(parsed / total, 4) if total else None,
    "top_unparsed": [{"opening_hours": raw, "places": n} for raw, n in unparsed.most_common(25)],
}
path = write_result("opening_hours_coverage", result)
print({k: v for k, v in result.items() if k != "top_unparsed"})
for row in result["top_unparsed"][:15]:
    print(f"{row['places']:6d}  {row['opening_hours']}")
print(f"wrote {path}")
