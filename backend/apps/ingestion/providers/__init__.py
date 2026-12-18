"""
Provider registry for Viaggio ingestion framework (P2-F2).
"""

from apps.ingestion.providers.osm import OSMProvider
from apps.ingestion.providers.overture import OvertureProvider

PROVIDERS = {
    "OSM": OSMProvider,
    "OVERTURE": OvertureProvider,
}
