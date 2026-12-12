"""Synthetic OSM XML and a rollback-only integration test on disposable PostGIS."""
from collections import Counter
import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

from app.db_models import sync_database_url
from ingest import import_file, read_places


@pytest.fixture
def snapshot(tmp_path):
    path = tmp_path / "synthetic.osm"
    path.write_text("""<osm version="0.6">
      <node id="1" version="3" lat="1" lon="2"><tag k="amenity" v="cafe"/>
        <tag k="entrance" v="main"/><tag k="step_count" v="0"/>
        <tag k="ramp" v="yes"/></node>
      <node id="2" lat="1" lon="3"/><node id="3" lat="2" lon="3"/>
      <way id="1" version="2"><nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="1"/>
        <tag k="amenity" v="museum"/><tag k="ramp:wheelchair" v="no"/></way>
      <way id="2"><nd ref="1"/><nd ref="2"/><tag k="leisure" v="track"/></way>
      <relation id="1" version="4"><member type="way" ref="1" role="outer"/>
        <tag k="type" v="multipolygon"/><tag k="leisure" v="park"/></relation>
      <relation id="2"><member type="node" ref="1" role="label"/>
        <tag k="type" v="site"/><tag k="tourism" v="museum"/></relation>
      <relation id="3"><tag k="type" v="site"/><tag k="tourism" v="museum"/></relation>
      </osm>""", encoding="utf-8")
    return path


def test_osm_geometry_and_scoped_flags(snapshot):
    skipped = Counter()
    rows = {(r["osm_type"], r["id"]): r for r in read_places(snapshot, skipped)}
    assert len(rows) == 5
    assert rows["node", 1]["geom"].startswith("POINT")
    assert rows["node", 1]["step_free"] is True and rows["node", 1]["has_ramp"] is None
    assert rows["way", 1]["geom"].startswith("MULTIPOLYGON")
    assert rows["way", 1]["step_free"] is None and rows["way", 1]["has_ramp"] is False
    assert rows["way", 2]["geom"].startswith("LINESTRING")
    assert rows["relation", 1]["geom"].startswith("MULTIPOLYGON")
    assert rows["relation", 2]["geom"] == rows["node", 1]["geom"]
    assert skipped["relation_without_geometry"] == 1
    assert not skipped["unassembled_area"]


def test_postgis_migration_and_repeat_import(snapshot):
    url = os.getenv("ACCESSWAY_TEST_POSTGIS_URL")
    if not url:
        pytest.skip("Set ACCESSWAY_TEST_POSTGIS_URL to a disposable PostGIS database")
    engine = sa.create_engine(sync_database_url(url))
    with engine.connect() as conn, conn.begin() as tx:
        schema = "accessway_qa_" + uuid4().hex
        conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
        conn.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = conn
        cfg.attributes["version_table_schema"] = schema
        command.upgrade(cfg, "df76c60e99cd")
        conn.exec_driver_sql("INSERT INTO places (id, name) VALUES (1, 'original')")
        command.upgrade(cfg, "head")
        # A reversible schema change before any typed data is written.
        command.downgrade(cfg, "df76c60e99cd")
        command.upgrade(cfg, "head")
        for _ in range(2):
            assert import_file(conn, snapshot)[0] == 5
            assert conn.exec_driver_sql("SELECT count(*) FROM places").scalar_one() == 6
        assert conn.exec_driver_sql("SELECT name FROM places WHERE osm_type='legacy'").scalar_one() == "original"
        typed = conn.exec_driver_sql("""SELECT osm_type, ST_SRID(geom), osm_version
                                      FROM places WHERE id=1 AND osm_type <> 'legacy'""").all()
        assert set(typed) == {("node", 4326, 3), ("way", 4326, 2), ("relation", 4326, 4)}
        assert conn.exec_driver_sql("""SELECT ST_Equals(geom, ST_SetSRID(ST_Point(2, 1),4326))
                                       FROM places WHERE osm_type='node'""").scalar_one()
        assert conn.exec_driver_sql("""SELECT bool_and(ST_Covers(
            ST_GeomFromText('POLYGON((2 1,3 1,3 2,2 1))',4326), geom))
            FROM places WHERE osm_type IN ('relation','way')""").scalar_one()
        snapshot.write_text(snapshot.read_text().replace('version="3"', 'version="2"')
                            .replace('v="cafe"', 'v="bank"'))
        import_file(conn, snapshot)
        assert conn.exec_driver_sql("SELECT category FROM places WHERE osm_type='node'").scalar_one() == "cafe"
        with pytest.raises(sa.exc.DBAPIError, match="Cannot downgrade"):
            with conn.begin_nested():
                command.downgrade(cfg, "df76c60e99cd")
        assert conn.exec_driver_sql("SELECT count(*) FROM places").scalar_one() == 6
        tx.rollback()


def test_import_conflicting_step_counts_leave_step_free_unknown(snapshot):
    snapshot.write_text(snapshot.read_text().replace('<tag k="step_count" v="0"/>',
                        '<tag k="step_count" v="0"/><tag k="entrance:step_count" v="3"/>'))
    node = next(row for row in read_places(snapshot, Counter()) if row["osm_type"] == "node")
    assert node["step_free"] is None
