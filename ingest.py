"""Import an OSM snapshot atomically. POINT geometry is a display location."""
import argparse
from collections import Counter
import os

import osmium
from sqlalchemy import create_engine, func, or_
from sqlalchemy.dialects.postgresql import insert

from app.db_models import Place, sync_database_url
from app.engine import parse_count

TARGET_KEYS = ("amenity", "shop", "tourism", "leisure", "healthcare", "office", "station")


def read_places(path, skipped):
    factory = osmium.geom.WKTFactory()
    processor = osmium.FileProcessor(str(path)).with_areas().with_filter(
        osmium.filter.KeyFilter(*TARGET_KEYS))
    pending_areas = set()
    for obj in processor:
        tags = dict(obj.tags)
        kind = obj.type_str()
        identity = obj.id
        try:
            if kind == "n":
                osm_type, wkt = "node", factory.create_point(obj.location)
            elif kind == "w":
                if obj.is_closed() and tags.get("area") != "no":
                    pending_areas.add(("way", identity))
                    continue
                osm_type, wkt = "way", factory.create_linestring(obj.nodes)
            elif kind == "r":
                if tags.get("type") in {"multipolygon", "boundary"}:
                    pending_areas.add(("relation", identity))
                    continue
                labels = [member.ref for member in obj.members
                          if member.type == "n" and member.role == "label"]
                if len(labels) != 1:
                    skipped["relation_without_geometry"] += 1
                    continue
                loc = processor.node_location_storage.get(labels[0])
                osm_type, wkt = "relation", factory.create_point(loc)
            else:
                if tags.get("area") == "no":
                    continue
                osm_type = "way" if obj.from_way() else "relation"
                identity = obj.orig_id()
                pending_areas.discard((osm_type, identity))
                wkt = factory.create_multipolygon(obj)
        except (osmium.InvalidLocationError, RuntimeError, KeyError):
            skipped["incomplete_geometry"] += 1
            continue
        category = next(tags[key] for key in TARGET_KEYS if key in tags)
        counts = [parse_count(tags[key]) for key in ("entrance:step_count", "step_count") if key in tags]
        step_free = None
        if ("entrance:step_count" in tags or tags.get("entrance") not in {None, "", "no"}) and counts:
            interpretations = {None if count is None else count == 0 for count in counts}
            if len(interpretations) == 1 and tags.get("highway") != "steps":
                step_free = interpretations.pop()
        ramp = {"yes": True, "no": False}.get(tags.get("ramp:wheelchair"))
        yield dict(id=identity, osm_type=osm_type, osm_version=obj.version,
                   name=tags.get("name", "")[:255], category=category[:50],
                   geom=wkt, wheelchair=tags.get("wheelchair", "")[:20] or None,
                   step_free=step_free, has_ramp=ramp, tags=tags)
    skipped["unassembled_area"] += len(pending_areas)


def import_file(connection, path):
    table = Place.__table__
    skipped = Counter()
    statement = insert(table)
    statement = statement.on_conflict_do_update(
        index_elements=[table.c.osm_type, table.c.id],
        set_={col.name: statement.excluded[col.name] for col in table.c if not col.primary_key},
        where=or_(table.c.osm_version.is_(None), statement.excluded.osm_version >= table.c.osm_version))
    batch = []
    total = 0
    for row in read_places(path, skipped):
        row["geom"] = func.ST_PointOnSurface(func.ST_GeomFromText(row["geom"], 4326))
        batch.append(row)
        if len(batch) == 500:
            connection.execute(statement.values(batch))
            total += len(batch)
            batch.clear()
    if batch:
        connection.execute(statement.values(batch))
        total += len(batch)
    return total, skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", help="OSM PBF or XML snapshot")
    args = parser.parse_args()
    url = os.environ.get("DATABASE_URL")
    if not url:
        parser.error("Set DATABASE_URL explicitly for import")
    engine = create_engine(sync_database_url(url))
    with engine.begin() as connection:
        total, skipped = import_file(connection, args.snapshot)
    print(f"Обработано объектов: {total}. Пропуски геометрии: {dict(skipped)}")


if __name__ == "__main__":
    main()
