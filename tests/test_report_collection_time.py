from datetime import datetime, timezone
from app.main import _build_report


def test_report_keeps_actual_collection_time_on_cache_reuse():
    collected = datetime(2026, 1, 2, tzinfo=timezone.utc)
    report = _build_report(dict(id=7, osm_type="node", name="Place", category="cafe",
                               lat=55, lon=37, tags={"wheelchair": "no"},
                               collected_at=collected))
    assert report.provenance.collected_at == collected
    assert all(e.collected_at == collected for e in report.evidence)
    assert report.scoring.verdict == "unlikely_accessible"
