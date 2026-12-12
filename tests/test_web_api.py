"""Mocked HTTP-boundary tests: no external services or extra test dependencies."""

import asyncio
import copy
import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from urllib.parse import urlencode

import aiohttp
import pytest
from fastapi.staticfiles import StaticFiles

from app import collector, main


async def get(path, **params):
    """Exercise routing, validation and serialization through the ASGI interface."""
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    await main.app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": urlencode(params).encode(), "headers": [],
        "server": ("test", 80), "client": ("127.0.0.1", 1),
    }, receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    headers = dict(start["headers"])
    payload = json.loads(body) if b"application/json" in headers.get(b"content-type", b"") else body.decode()
    return start["status"], payload


def location(osm_id=1, **extra):
    return {"lat": "55.75", "lon": "37.61", "osm_type": "node",
            "osm_id": osm_id, "display_name": f"Location {osm_id}", **extra}


@pytest.mark.asyncio
async def test_local_demo_uses_snapshot_and_normal_scoring(upstream):
    snapshot = json.loads(main.Path(main.__file__).with_name("demo_pokrovka.json").read_text("utf-8"))
    status, page = await get("/demo")
    assert status == 200 and 'data-mode="demo"' in page and "leaflet" not in page.lower()
    status, data = await get("/api/v1/demo")
    assert status == 200 and data["snapshot_at"] == snapshot["snapshot_at"]
    assert 5 <= len(data["results"]) == len(snapshot["objects"]) <= 15
    for obj, report in zip(snapshot["objects"], data["results"], strict=True):
        source_id = f"{obj['osm_type']}/{obj['id']}"
        assert (report["osm_type"], report["osm_id"]) == (obj["osm_type"], obj["id"])
        assert main._distance_m(*snapshot["center"], report["lat"], report["lon"]) <= 650
        assert datetime.fromisoformat(report["provenance"]["osm_last_edit"]) == datetime.fromisoformat(obj["timestamp"])
        collected = datetime.fromisoformat(snapshot["extracted_at"])
        assert datetime.fromisoformat(report["provenance"]["collected_at"]) == collected
        items = main.extract_evidence(obj["tags"], datetime.fromisoformat(obj["timestamp"]), source_id, collected)
        assert report["scoring"] == main.score(items, category=report["category"]).model_dump()
    assert (await get("/api/v1/demo"))[1] == data
    assert upstream.calls == []


def element(osm_id=1, osm_type="node", tags=None):
    return {
        "id": osm_id, "type": osm_type,
        **({"lat": 55.75, "lon": 37.61} if osm_type == "node"
           else {"center": {"lat": 55.75, "lon": 37.61}}),
        "tags": {"amenity": "pharmacy"} if tags is None else tags,
        "timestamp": "2026-01-01T00:00:00Z",
    }


@pytest.fixture
def upstream(monkeypatch):
    state = SimpleNamespace(
        now=100.0, calls=[], active=0, max_active=0,
        locations=[location()], elements=[element()], remark=None, failure=None,
        outcomes=[],
    )
    monkeypatch.setenv("ACCESSWAY_NOMINATIM_URL", "https://geocoder.example/search")
    monkeypatch.setenv("ACCESSWAY_OVERPASS_URL", "https://overpass.example/interpreter")
    monkeypatch.setenv("ACCESSWAY_USER_AGENT", "AccessWay-test/contact@example.com")
    monkeypatch.setattr(collector, "_nominatim", collector._CachedService(interval=1.1))
    monkeypatch.setattr(collector, "_overpass", collector._CachedService(interval=2.0))
    monkeypatch.setattr(collector, "monotonic", lambda: state.now)

    async def sleep(delay):
        state.now += delay
        await asyncio.sleep(0)

    monkeypatch.setattr(collector, "sleep", sleep)

    class Response:
        def __init__(self, method, url, params, headers):
            state.calls.append({"method": method, "url": url, "params": params,
                                "headers": headers, "start": state.now})
            self.method = method

        async def __aenter__(self):
            state.active += 1
            state.max_active = max(state.max_active, state.active)
            return self

        async def __aexit__(self, *args):
            state.active -= 1

        def raise_for_status(self):
            if state.outcomes:
                outcome = state.outcomes.pop(0)
                if outcome is not None:
                    raise outcome
            if state.failure:
                raise state.failure

        async def json(self):
            await asyncio.sleep(0)  # Allow concurrent tasks to contend for the lock.
            if self.method == "GET":
                return copy.deepcopy(state.locations)
            result = {"elements": copy.deepcopy(state.elements)}
            if state.remark:
                result["remark"] = state.remark
            return result

    class Session:
        def __init__(self, *, timeout, headers):
            self.headers = headers

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def get(self, url, *, params):
            return Response("GET", url, params, self.headers)

        def post(self, url, *, data):
            return Response("POST", url, data, self.headers)

    monkeypatch.setattr(collector.aiohttp, "ClientSession", Session)
    return state


@pytest.mark.asyncio
async def test_location_candidates_and_ambiguous_address_never_fetch_places(upstream):
    upstream.locations = [location(1), location(2, osm_type="relation")]
    status, candidates = await get("/api/v1/search/locations", query="Springfield")
    assert status == 200
    assert len(candidates) == 2
    assert candidates[0]["lat"] == 55.75
    assert set(candidates[0]) == {"lat", "lon", "display_name", "osm_type", "osm_id"}
    status, body = await get("/api/v1/search/address", query="Springfield")
    assert status == 409
    assert body["detail"]["candidates"] == candidates
    assert len(upstream.calls) == 1  # Shared geocoding cache; no Overpass request.
    with pytest.raises(collector.AmbiguousLocation):
        await collector.geocode_address("Springfield")


@pytest.mark.asyncio
async def test_candidates_cap_deduplication_and_invalid_coordinates(upstream):
    upstream.locations = [location(lat="bad"), location(lat="nan"), location(lat="91"),
                          location(osm_type="invalid"), location(1), location(1)]
    upstream.locations += [location(i) for i in range(2, 12)]
    result = await collector.geocode_candidates("  Main Street  ")
    assert [item["osm_id"] for item in result] == list(range(1, 9))
    assert upstream.calls[0]["params"]["limit"] == 8
    assert upstream.calls[0]["params"]["q"] == "Main Street"
    assert upstream.calls[0]["url"] == "https://geocoder.example/search"
    assert upstream.calls[0]["headers"]["User-Agent"] == "AccessWay-test/contact@example.com"


@pytest.mark.asyncio
async def test_no_geocoding_provider_requires_explicit_configuration(upstream, monkeypatch):
    for configured in (None, "", "   "):
        if configured is None:
            monkeypatch.delenv("ACCESSWAY_NOMINATIM_URL", raising=False)
        else:
            monkeypatch.setenv("ACCESSWAY_NOMINATIM_URL", configured)
        for endpoint in ("locations", "address"):
            status, body = await get(f"/api/v1/search/{endpoint}", query="Moscow")
            assert status == 503
            assert "Поиск по адресу не настроен" in body["detail"]
            assert "Выберите точку на карте" in body["detail"]
    assert upstream.calls == []
    status, body = await get("/api/v1/search/area", lat=55.75, lon=37.61)
    assert status == 200 and body["total"] == 1


@pytest.mark.asyncio
async def test_empty_and_unique_address_keep_legacy_contract(upstream):
    upstream.locations = []
    assert await get("/api/v1/search/locations", query="Missing") == (200, [])
    assert (await get("/api/v1/search/address", query="Missing"))[0] == 404
    upstream.locations = [location()]
    status, body = await get("/api/v1/search/address", query="Unique", limit=1)
    assert status == 200
    assert set(body) == {"query", "location", "results"}
    assert body["query"] == "Unique" and len(body["results"]) == 1
    assert body["location"]["osm_id"] == 1
    assert body["results"][0]["category"] == "pharmacy"


@pytest.mark.asyncio
async def test_area_has_no_truncation_and_includes_unknown_accessibility(upstream):
    upstream.elements = [element(i) for i in range(1, 76)]
    upstream.elements += [element(1, "way", {"tourism": "museum"}),
                          element(1, "relation", {"office": "government"})]
    status, body = await get("/api/v1/search/area", lat=55.75, lon=37.61)
    assert status == 200
    assert body["total"] == len(body["results"]) == 77
    assert {p["category"] for p in body["results"]} == {"pharmacy", "museum", "government"}
    assert all(p["scoring"]["verdict"] == "unknown" for p in body["results"])
    assert all(p["scoring"]["evidence_count"] == 0 for p in body["results"])
    query = upstream.calls[0]["params"]["data"]
    assert "wheelchair" not in query
    assert "out meta center;" in query
    assert upstream.calls[0]["url"] == "https://overpass.example/interpreter"
    assert upstream.calls[0]["headers"]["User-Agent"] == "AccessWay-test/contact@example.com"
    assert query.count("nwr(around:") == 7
    for filters in collector.CATEGORY_TO_OSM.values():
        for item in filters:
            pattern = re.search(r'\["' + item['key'] + r'"([=~])"([^"]+)"\]', query)
            assert pattern
            assert (pattern[2] == item['value'] if pattern[1] == '='
                    else re.fullmatch(pattern[2], item['value']))


@pytest.mark.asyncio
async def test_collector_all_categories_and_deduplication(upstream):
    expected = []
    upstream.elements = []
    for category, filters in collector.CATEGORY_TO_OSM.items():
        for item in filters:
            upstream.elements.append(element(len(expected) + 1, tags={item["key"]: item["value"]}))
            expected.append(category)
    upstream.elements += [upstream.elements[0], element(1000, tags={"amenity": "unsupported"})]
    places = await collector.fetch_raw_places(55.75, 37.61, 700, "all")
    assert [p["category"] for p in places] == expected


@pytest.mark.asyncio
async def test_legacy_nearby_limit_and_area_category(upstream):
    upstream.elements = [element(i, tags={"amenity": "cafe"}) for i in range(1, 76)]
    status, body = await get("/api/v1/search/nearby", lat=55.75, lon=37.61, category="cafe", limit=50)
    assert status == 200 and len(body) == 50
    assert isinstance(body, list)
    status, body = await get("/api/v1/search/area", lat=55.75, lon=37.61, category="cafe")
    assert status == 200 and body["total"] == 75
    assert all(p["category"] == "cafe" for p in body["results"])
    assert '"pharmacy"' not in upstream.calls[-1]["params"]["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["area", "nearby", "address"])
@pytest.mark.parametrize("category", ["unsupported", 'cafe"];node(1);out;/*', "cafe\n"])
async def test_category_whitelist_rejects_injection_before_network(upstream, endpoint, category):
    status, _ = await get(f"/api/v1/search/{endpoint}", lat=55.75, lon=37.61,
                          query="Moscow", category=category)
    assert status == 422
    assert upstream.calls == []
    with pytest.raises(ValueError, match="Unsupported category"):
        await collector.fetch_raw_places(55.75, 37.61, 700, category)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint,params", [
    ("locations", {"query": "  "}), ("address", {"query": "a"}),
    ("area", {"lat": 91, "lon": 0}), ("area", {"lat": "nan", "lon": 0}),
    ("area", {"lat": 0, "lon": 181}), ("area", {"lat": 0, "lon": 0, "radius_m": 3001}),
])
async def test_invalid_input_never_reaches_upstream(upstream, endpoint, params):
    assert (await get(f"/api/v1/search/{endpoint}", **params))[0] == 422
    assert upstream.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("osm_type", ["node", "way", "relation"])
async def test_single_osm_full_type_syntax_and_evidence_compatibility(upstream, osm_type):
    upstream.elements = [element(42, osm_type, {"amenity": "cafe", "wheelchair": "yes"})]
    status, body = await get(f"/api/v1/places/osm/{osm_type}/42")
    assert status == 200 and body["osm_type"] == osm_type and body["osm_id"] == 42
    assert body["category"] == "cafe"
    query = upstream.calls[0]["params"]["data"]
    assert f"\n{osm_type}(42);\nout meta center;" in query
    status, body = await get(f"/api/v1/places/osm/{osm_type}/42/evidence")
    assert status == 200 and body["raw_tags"]["wheelchair"] == "yes"
    assert body["evidence"] and len(upstream.calls) == 1


@pytest.mark.asyncio
async def test_osm_missing_and_invalid_type(upstream):
    assert (await get("/api/v1/places/osm/n/42"))[0] == 400
    assert upstream.calls == []
    upstream.elements = []
    assert (await get("/api/v1/places/osm/node/42"))[0] == 404


@pytest.mark.asyncio
async def test_partial_overpass_results_are_errors_and_never_cached(upstream):
    upstream.remark = "runtime error: Query timed out with partial results"
    for path, params in [
        ("/api/v1/search/area", {"lat": 55.75, "lon": 37.61}),
        ("/api/v1/search/nearby", {"lat": 55.75, "lon": 37.61}),
        ("/api/v1/places/osm/node/1", {}),
        ("/api/v1/places/osm/node/1/evidence", {}),
    ]:
        assert (await get(path, **params))[0] == 502
    assert not collector._overpass.cache
    upstream.remark = None
    status, body = await get("/api/v1/search/area", lat=55.75, lon=37.61)
    assert status == 200 and body["total"] == 1
    assert len(upstream.calls) == 5


@pytest.mark.asyncio
async def test_upstream_failures_return_502_and_can_be_retried(upstream):
    upstream.failure = aiohttp.ClientError("upstream unavailable")
    assert (await get("/api/v1/search/locations", query="Moscow"))[0] == 502
    assert (await get("/api/v1/search/address", query="Moscow"))[0] == 502
    upstream.failure = None
    assert (await get("/api/v1/search/locations", query="Moscow"))[0] == 200
    assert len(upstream.calls) == 3
    assert all(b["start"] - a["start"] >= 1.1 - 1e-9
               for a, b in zip(upstream.calls, upstream.calls[1:]))


@pytest.mark.asyncio
async def test_nominatim_serializes_and_coalesces_concurrent_requests(upstream):
    await asyncio.gather(*(collector.geocode_candidates(q) for q in ["One", "Two", "One", "Three"]))
    assert len(upstream.calls) == 3
    assert upstream.max_active == 1
    assert all(b["start"] - a["start"] >= 1.1 - 1e-9
               for a, b in zip(upstream.calls, upstream.calls[1:]))


@pytest.mark.asyncio
async def test_overpass_serializes_area_and_single_fetches_with_cache(upstream):
    await asyncio.gather(
        collector.fetch_raw_places(55.75, 37.61, 700, "all"),
        collector.fetch_single_place("node", 1),
        collector.fetch_raw_places(55.75, 37.61, 700, "all"),
    )
    assert len(upstream.calls) == 1 and upstream.max_active == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("service_name", ["_nominatim", "_overpass"])
async def test_cache_is_bounded_expires_and_does_not_share_mutable_values(upstream, service_name):
    service = getattr(collector, service_name)
    service.max_entries = 2
    service.ttl = 10
    overpass = service_name == "_overpass"

    async def request(key):
        return await service.request("https://test.example", {"q": key}, overpass=overpass)

    first = await request("first")
    first.clear()
    assert await request("first")  # Cache did not inherit caller's mutation.
    await request("second")
    await request("third")
    assert len(service.cache) == 2 and len(upstream.calls) == 3
    await request("first")  # Oldest entry was evicted.
    assert len(upstream.calls) == 4
    upstream.now += 11
    await request("first")
    assert len(upstream.calls) == 5 and len(service.cache) == 1


@pytest.mark.asyncio
async def test_config_defaults_and_environment(monkeypatch):
    monkeypatch.delenv("ACCESSWAY_TILE_URL", raising=False)
    monkeypatch.delenv("ACCESSWAY_TILE_ATTRIBUTION", raising=False)
    status, body = await get("/api/v1/config")
    assert status == 200
    assert body["tile_url"] == "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    assert 'href="https://www.openstreetmap.org/copyright"' in body["tile_attribution"]
    monkeypatch.setenv("ACCESSWAY_TILE_URL", "https://tiles.example/{z}/{x}/{y}.png")
    monkeypatch.setenv("ACCESSWAY_TILE_ATTRIBUTION", "Custom provider")
    assert (await get("/api/v1/config"))[1] == {
        "tile_url": "https://tiles.example/{z}/{x}/{y}.png", "tile_attribution": "Custom provider",
    }


@pytest.mark.asyncio
async def test_index_and_static_mount(tmp_path, monkeypatch):
    mount = next(route for route in main.app.routes if route.path == "/static")
    assert main.STATIC_DIR == main.Path(main.__file__).resolve().parent / "static"
    assert main.Path(mount.app.directory) == main.STATIC_DIR
    page = "<!doctype html><title>AccessWay</title>"
    (tmp_path / "index.html").write_text(page, encoding="utf-8")
    monkeypatch.setattr(main, "STATIC_DIR", tmp_path)
    monkeypatch.setattr(mount, "app", StaticFiles(directory=tmp_path))
    assert await get("/") == (200, page)
    assert await get("/static/index.html") == (200, page)


@pytest.mark.asyncio
async def test_health_version():
    status, body = await get("/api/v1/health")
    assert status == 200 and body["status"] == "ok" and body["version"] == "0.3.0"


def http_failure(status, headers=None):
    return aiohttp.ClientResponseError(
        SimpleNamespace(real_url="https://overpass.example/interpreter"), (),
        status=status, message="private upstream detail", headers=headers,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [http_failure(502), http_failure(503),
                                     http_failure(504), asyncio.TimeoutError()])
async def test_overpass_retries_once_then_caches_success(upstream, failure):
    upstream.outcomes = [failure, None]
    first = await collector.fetch_single_place("node", 1)
    assert first["id"] == 1
    assert len(upstream.calls) == 2
    assert upstream.calls[1]["start"] - upstream.calls[0]["start"] >= 2
    assert await collector.fetch_single_place("node", 1) == first
    assert len(upstream.calls) == 2
    assert upstream.active == 0 and upstream.max_active == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,status", [(http_failure(502), 502), (http_failure(503), 502),
                                            (http_failure(504), 502), (asyncio.TimeoutError(), 504)])
async def test_overpass_stops_after_second_failure_and_does_not_cache(upstream, failure, status):
    upstream.failure = failure
    code, body = await get("/api/v1/search/area", lat=55.75, lon=37.61)
    assert code == status
    assert "позже" in body["detail"]
    assert "private upstream detail" not in str(body)
    assert len(upstream.calls) == 2 and not collector._overpass.cache
    upstream.failure = None
    assert (await get("/api/v1/search/area", lat=55.75, lon=37.61))[0] == 200
    assert len(upstream.calls) == 3
    assert upstream.calls[2]["start"] - upstream.calls[1]["start"] >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [http_failure(429), http_failure(400), http_failure(500),
                                     aiohttp.ClientConnectionError("connection failed")])
async def test_overpass_does_not_retry_other_failures(upstream, failure):
    upstream.failure = failure
    with pytest.raises(type(failure)):
        await collector.fetch_single_place("node", 1)
    assert len(upstream.calls) == 1 and not collector._overpass.cache


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
async def test_retry_after_cooldown_applies_to_next_upstream_attempt(upstream, status):
    upstream.outcomes = [http_failure(status, {"Retry-After": "12"}), None]
    if status == 429:
        assert (await get("/api/v1/places/osm/node/1"))[0] == 503
        assert len(upstream.calls) == 1
        assert (await get("/api/v1/places/osm/node/1"))[0] == 503
        assert len(upstream.calls) == 1
        upstream.now += collector.OVERPASS_429_COOLDOWN_SECONDS
    assert (await get("/api/v1/places/osm/node/1"))[0] == 200
    assert len(upstream.calls) == 2
    assert upstream.calls[1]["start"] - upstream.calls[0]["start"] == (30 if status == 429 else 12)


@pytest.mark.asyncio
async def test_429_after_transient_failure_stops_retry_and_preserves_cache(upstream):
    await collector.fetch_single_place("node", 1)
    upstream.outcomes = [http_failure(502), http_failure(429, {"Retry-After": "20"})]
    assert (await get("/api/v1/places/osm/node/2"))[0] == 503
    assert len(upstream.calls) == 3
    now = upstream.now
    assert (await get("/api/v1/places/osm/node/1"))[0] == 200
    assert len(upstream.calls) == 3 and upstream.now == now
    assert (await get("/api/v1/places/osm/node/3"))[0] == 503
    upstream.now += collector.OVERPASS_429_COOLDOWN_SECONDS
    upstream.elements = [element(3)]
    await collector.fetch_single_place("node", 3)
    assert upstream.calls[-1]["start"] - now == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [http_failure(503), asyncio.TimeoutError()])
async def test_geocoding_does_not_inherit_overpass_retry_policy(upstream, failure):
    upstream.failure = failure
    status, _ = await get("/api/v1/search/locations", query="Москва")
    assert status == (504 if isinstance(failure, asyncio.TimeoutError) else 502)
    assert len(upstream.calls) == 1


@pytest.mark.asyncio
async def test_concurrent_identical_requests_share_successful_retry(upstream):
    upstream.outcomes = [http_failure(503), None]
    results = await asyncio.gather(*(collector.fetch_single_place("node", 1) for _ in range(4)))
    assert all(result == results[0] for result in results)
    assert len(upstream.calls) == 2 and upstream.max_active == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting", ["lock", "cooldown", "network"])
async def test_overpass_budget_cancels_waits_without_retry_or_cached_failure(upstream, monkeypatch, waiting):
    monkeypatch.setattr(collector, "OVERPASS_BUDGET_SECONDS", 0.01)
    entered = asyncio.Event()

    async def blocked_sleep(delay):
        entered.set()
        await asyncio.Event().wait()

    service = collector._overpass
    if waiting == "lock":
        await service.lock.acquire()
    elif waiting == "cooldown":
        service.next_start = upstream.now + 120
        monkeypatch.setattr(collector, "sleep", blocked_sleep)
    else:
        class BlockedSession:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                await blocked_sleep(0)

            async def __aexit__(self, *args):
                pass

        monkeypatch.setattr(collector.aiohttp, "ClientSession", BlockedSession)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(collector.fetch_single_place("node", 1), timeout=1)
        assert upstream.calls == [] and not service.cache
        if waiting != "lock":
            assert entered.is_set() and not service.lock.locked()
    finally:
        if waiting == "lock":
            service.lock.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("path,params,target", [
    ("/api/v1/search/area", {"lat": 55.75, "lon": 37.61}, "fetch_raw_places"),
    ("/api/v1/search/nearby", {"lat": 55.75, "lon": 37.61}, "fetch_raw_places"),
    ("/api/v1/search/locations", {"query": "Москва"}, "geocode_candidates"),
    ("/api/v1/search/address", {"query": "Москва"}, "fetch_raw_places"),
    ("/api/v1/places/osm/node/1", {}, "fetch_single_place"),
    ("/api/v1/places/osm/node/1/evidence", {}, "fetch_single_place"),
])
async def test_api_budget_returns_russian_error_and_cancels_work(upstream, monkeypatch, path, params, target):
    assert main.API_REQUEST_BUDGET_SECONDS < 65
    monkeypatch.setattr(main, "API_REQUEST_BUDGET_SECONDS", 0.01)
    cancelled = asyncio.Event()

    async def blocked(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(main, target, blocked)
    status, body = await asyncio.wait_for(get(path, **params), timeout=1)
    assert status == 504 and "Время ожидания истекло" in body["detail"]
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_caller_cancellation_is_not_retried(upstream):
    upstream.failure = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await collector.fetch_single_place("node", 1)
    assert len(upstream.calls) == 1 and not collector._overpass.cache
    assert not collector._overpass.lock.locked() and upstream.active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "/evidence"])
async def test_nonpositive_osm_ids_rejected_before_network(upstream, suffix):
    status, body = await get(f"/api/v1/places/osm/node/0{suffix}")
    assert status == 400 and "положительным" in body["detail"]
    assert upstream.calls == []


def test_retry_after_http_date_and_invalid_values(upstream):
    service = collector._overpass
    future = datetime.now(timezone.utc) + timedelta(seconds=120)
    service._respect_retry_after({"Retry-After": format_datetime(future, usegmt=True)})
    assert upstream.now + 118 < service.next_start <= upstream.now + 120
    deadline = service.next_start
    for value in ("invalid", "NaN", "inf", "-10", "0", "1", "Wed, 21 Oct 2015 07:28:00 GMT"):
        service._respect_retry_after({"Retry-After": value})
        assert service.next_start == deadline


@pytest.mark.asyncio
async def test_long_retry_after_exhausts_budget_without_second_attempt(upstream, monkeypatch):
    monkeypatch.setattr(collector, "OVERPASS_BUDGET_SECONDS", 0.01)
    upstream.outcomes = [http_failure(503, {"Retry-After": "120"}), None]

    async def real_sleep(delay):
        await asyncio.sleep(delay)

    monkeypatch.setattr(collector, "sleep", real_sleep)
    status, body = await asyncio.wait_for(get("/api/v1/places/osm/node/1"), timeout=1)
    assert status == 504 and "не успел ответить" in body["detail"]
    assert len(upstream.calls) == 1
    assert collector._overpass.next_start == upstream.now + 120
    assert not collector._overpass.cache and not collector._overpass.lock.locked()


@pytest.mark.asyncio
async def test_area_object_cache_preserves_collection_and_evidence(upstream):
    upstream.elements = [element(2421978, "relation", {"tourism": "museum", "wheelchair": "no"})]
    area = await collector.fetch_raw_places(55.75, 37.61, 3000, "all")
    stamp = area[0]["collected_at"]
    assert isinstance(stamp, datetime) and stamp.tzinfo is not None
    upstream.now += 10
    single = await collector.fetch_single_place("relation", 2421978)
    for field in ("id", "osm_type", "lat", "lon", "tags", "timestamp", "collected_at", "category"):
        assert single[field] == area[0][field]
    single["tags"].clear()
    again = await collector.fetch_single_place("relation", 2421978)
    assert again["tags"]["wheelchair"] == "no" and again["collected_at"] == stamp
    assert len(upstream.calls) == 1
    upstream.now += collector._overpass.ttl
    await collector.fetch_single_place("relation", 2421978)
    assert len(upstream.calls) == 2  # Object reuse did not refresh the area TTL.


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [None, {"Retry-After": "invalid"}, {"Retry-After": "120"}])
async def test_429_circuit_fails_fast_and_recovers(upstream, headers):
    upstream.outcomes = [http_failure(429, headers), None]
    results = await asyncio.gather(*(collector.fetch_single_place("node", n) for n in range(1, 5)),
                                   return_exceptions=True)
    assert all(isinstance(r, aiohttp.ClientResponseError) and r.status == 429 for r in results)
    assert len(upstream.calls) == 1 and upstream.now == 100
    upstream.now += 120 if headers and headers.get("Retry-After") == "120" else 30
    await collector.fetch_single_place("node", 1)
    assert len(upstream.calls) == 2


@pytest.mark.asyncio
async def test_warm_cache_bypasses_busy_lock_and_cooldown(upstream):
    first = await collector.fetch_single_place("node", 1)
    service = collector._overpass
    service.cooldown_until = upstream.now + 30
    async with service.lock:
        result = await asyncio.wait_for(collector.fetch_single_place("node", 1), 0.1)
    assert result == first and len(upstream.calls) == 1


@pytest.mark.asyncio
async def test_collector_logs_are_sanitized(upstream, caplog):
    caplog.set_level("INFO", logger="app.collector")
    upstream.failure = aiohttp.ClientConnectionError("private upstream detail 55.75 37.61")
    with pytest.raises(aiohttp.ClientConnectionError):
        await collector.fetch_raw_places(55.75, 37.61, 3000, "all")
    assert "stage=http_error" in caplog.text and "id_hash=" in caplog.text
    assert "elapsed_ms=" in caplog.text and "shape=area" in caplog.text
    hashes = re.findall(r"id_hash=([0-9a-f]+)", caplog.text)
    assert hashes and len(set(hashes)) == 1
    for private in ("55.75", "37.61", "private upstream detail", "overpass.example", "contact@example.com"):
        assert private not in caplog.text
    upstream.failure = None
    upstream.remark = "private upstream detail"
    with pytest.raises(ValueError):
        await collector.fetch_single_place("relation", 2421978)
    assert "stage=invalid_or_partial_response" in caplog.text and "stage=parse_error" in caplog.text
    assert "2421978" not in caplog.text and "private upstream detail" not in caplog.text


@pytest.mark.asyncio
async def test_queue_budget_is_logged(upstream, monkeypatch, caplog):
    monkeypatch.setattr(collector, "OVERPASS_BUDGET_SECONDS", 0.01)
    async with collector._overpass.lock:
        with pytest.raises(asyncio.TimeoutError):
            await collector.fetch_single_place("node", 123456)
    assert "stage=budget_timeout" in caplog.text and "shape=single" in caplog.text
    assert "123456" not in caplog.text


@pytest.mark.parametrize("category", ["all", *collector.CATEGORY_TO_OSM])
def test_grouped_queries_match_only_original_category_values(category):
    query = collector._build_overpass_query(55.75, 37.61, 3000, category)
    filters = ([f for fs in collector.CATEGORY_TO_OSM.values() for f in fs]
               if category == "all" else collector.CATEGORY_TO_OSM[category])
    expected = {(f["key"], f["value"]) for f in filters}
    actual = set()
    for key, operator, value in re.findall(r'\["([^"]+)"([=~])"([^"]+)"\]', query):
        values = value[2:-2].split("|") if operator == "~" else [value]
        actual.update((key, v) for v in values)
        if operator == "~":
            for v in values:
                assert re.fullmatch(value, v)
                assert not re.search(value, "prefix" + v)
                assert not re.search(value, v + ";other")
    assert actual == expected
    assert "out meta center;" in query


@pytest.mark.parametrize("lat,lon,radius", [
    ("0", 0, 100), (0, "0)", 100), (0, 0, "100"), (True, 0, 100),
    (0, 0, 49), (0, 0, 3001), (float("nan"), 0, 100), (0, 181, 100),
])
def test_direct_query_bounds(lat, lon, radius):
    with pytest.raises(ValueError):
        collector._build_overpass_query(lat, lon, radius, "cafe")


@pytest.mark.asyncio
async def test_city_uses_confirmed_locality(upstream, monkeypatch):
    monkeypatch.setenv("ACCESSWAY_CITY", "Казань")
    upstream.locations = [location(1, address={"city": "Казань"}),
                          location(2, address={"city": "Омск"}), location(3)]
    status, result = await get("/api/v1/search/locations", query="Музей")
    assert status == 200 and [item["osm_id"] for item in result] == [1]
    assert upstream.calls[0]["params"]["q"] == "Музей, Казань"


@pytest.mark.asyncio
async def test_bad_single_response_is_not_attached_to_place_or_cached(upstream):
    upstream.elements = [element(2)]
    assert (await get("/api/v1/places/osm/node/1"))[0] == 502
    assert not collector._overpass.cache


@pytest.mark.asyncio
async def test_nominatim_429_shared_cooldown(upstream):
    upstream.outcomes = [http_failure(429, {"Retry-After": "75"})]
    for query in ("Первый", "Второй"):
        assert (await get("/api/v1/search/locations", query=query))[0] == 503
    assert len(upstream.calls) == 1
    upstream.now += 75
    assert (await get("/api/v1/search/locations", query="Второй"))[0] == 200


@pytest.mark.asyncio
async def test_cross_type_duplicate_requires_identity_and_agreeing_tags(upstream):
    tags = {"amenity": "cafe", "name": "Кафе", "wikidata": "Q123"}
    upstream.elements = [element(1, tags=tags), element(2, "way", tags),
                         element(3, "way", {**tags, "wheelchair": "no"}),
                         element(4, "way", {"amenity": "cafe", "name": "Кафе"}),
                         element(5)]
    status, body = await get("/api/v1/search/area", lat=55, lon=37)
    assert status == 200 and body["total"] == 4
    reports = {p["osm_id"]: p for p in body["results"]}
    assert reports[1]["same_feature_osm_ids"] == ["way/2"]
    assert "Без названия" in reports[5]["name"]
    assert reports[3]["scoring"]["decision_advice"] == "choose_alternative"


@pytest.mark.asyncio
async def test_malformed_geocoding_is_not_cached_as_empty(upstream):
    upstream.locations = [{"unexpected": "shape"}]
    assert (await get("/api/v1/search/locations", query="Музей"))[0] == 502
    assert not collector._nominatim.cache
    upstream.locations = [location()]
    assert (await get("/api/v1/search/locations", query="Музей"))[0] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", [True, 1.5, "1.5", 2**63])
async def test_bad_provider_identity_never_selects_another_osm_object(upstream, bad_id):
    upstream.locations = [location(bad_id)]
    status, _ = await get("/api/v1/search/address", query="Тест")
    assert status == 502 and len(upstream.calls) == 1
