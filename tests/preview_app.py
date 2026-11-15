"""Deterministic browser QA only: uvicorn tests.preview_app:app --port 8013.

Never deploy this app: all search data is synthetic. Production is app.main:app.
"""
from datetime import datetime, timezone
from app import main

LOCATIONS = [
    dict(lat=55.75, lon=37.61, display_name="ТЕСТ: адрес в Москве", osm_type="node", osm_id=1),
    dict(lat=59.93, lon=30.31, display_name="ТЕСТ: адрес в Петербурге", osm_type="way", osm_id=2),
]


async def locations(query):
    if query == "пусто":
        return []
    if query == "ошибка":
        raise RuntimeError("Simulated provider outage")
    return LOCATIONS


def raw(index, lat=55.75, lon=37.61):
    return dict(id=index, osm_type="node", lat=lat + index * .001,
                lon=lon + index * .001, category="cafe",
                name=["ТЕСТ: кафе без данных", "ТЕСТ: кафе со ступенями"][index-1],
                tags={} if index == 1 else {"wheelchair": "yes", "step_count": "3", "barrier": "yes"},
                timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc))


async def places(lat, lon, radius, category):
    return [raw(1, lat, lon), raw(2, lat, lon)]


async def single(osm_type, osm_id):
    return raw(2)


main.geocode_candidates = locations
main.fetch_raw_places = places
main.fetch_single_place = single
app = main.app
