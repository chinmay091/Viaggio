"""
Which weather cells a city gets: picked by the places' city name, or by the city boundary.

    docker compose exec bench_api python /bench/weather_coverage.py [City ...]

Needs the city's boundary in the benchmark database first:
    docker compose exec -e DJANGO_SECRET_KEY=... bench_api python manage.py load_city --name Mumbai --source nominatim

For each city: the H3 res7 cells (the weather grid) and the places behind them, both ways,
and how the places inside the boundary spell their city. Writes bench/results/weather_coverage.json.
"""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import setup_django, write_result  # noqa: E402

setup_django()

import h3  # noqa: E402

from apps.geo.models import City  # noqa: E402
from apps.places.models import Place  # noqa: E402

cities = sys.argv[1:] or ["Mumbai"]
active = Place.objects.filter(is_active=True, h3_index_res8__gt="")


def cells(queryset) -> set[str]:
    return {h3.cell_to_parent(c, 7) for c in queryset.values_list("h3_index_res8", flat=True).distinct()}


report = []
for name in cities:
    city = City.objects.get(name=name)
    by_name = active.filter(city=name)
    by_boundary = active.filter(location__within=city.boundary)
    name_cells, boundary_cells = cells(by_name), cells(by_boundary)
    spellings = Counter(by_boundary.values_list("city", flat=True))
    row = {
        "city": name,
        "boundary": {"source": city.source, "source_id": city.source_id},
        "by_name": {"places": by_name.count(), "cells": len(name_cells)},
        "by_boundary": {"places": by_boundary.count(), "cells": len(boundary_cells)},
        "cells_in_both": len(name_cells & boundary_cells),
        "cells_only_by_name": len(name_cells - boundary_cells),
        "cells_only_by_boundary": len(boundary_cells - name_cells),
        "places_in_boundary_by_city_value": [
            {"city": value or "(blank)", "places": n} for value, n in spellings.most_common(10)
        ],
        "places_named_but_outside_boundary": by_name.exclude(location__within=city.boundary).count(),
        # Places inside the city whose weather cell is fetched, each way.
        "places_in_boundary_with_weather": {
            "by_name": sum(1 for c in by_boundary.values_list("h3_index_res8", flat=True) if h3.cell_to_parent(c, 7) in name_cells),
            "by_boundary": by_boundary.count(),
        },
    }
    report.append(row)
    print(row)

path = write_result("weather_coverage", {"cities": report})
print(f"wrote {path}")
