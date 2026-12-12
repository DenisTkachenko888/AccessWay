"""
External data collectors for AccessWay.

Responsibilities:
- fetch raw POI elements from OpenStreetMap through Overpass;
- geocode a human-readable address through Nominatim.

No accessibility scoring or product decisions belong here. Collectors return
raw/normalized source data and leave interpretation to the scoring engine.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import math
import os
import re
from asyncio import sleep
from collections import OrderedDict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import monotonic
from typing import Any, Dict, List, Optional

import aiohttp
from yarl import URL

logger = logging.getLogger(__name__)

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
OVERPASS_BUDGET_SECONDS = 60
OVERPASS_RETRY_STATUSES = {502, 503, 504}
OVERPASS_429_COOLDOWN_SECONDS = 30
_LOG_HASH_KEY = os.urandom(16)
NOMINATIM_USER_AGENT = os.getenv(
    "ACCESSWAY_USER_AGENT",
    "AccessWay/0.3 (accessibility research MVP)",
)


class GeocodingNotConfigured(RuntimeError):
    """An operator must explicitly configure a suitable geocoding provider."""


class AmbiguousLocation(ValueError):
    def __init__(self, candidates: List[Dict[str, Any]]):
        super().__init__("Select a location explicitly before searching nearby places.")
        self.candidates = candidates


class _CachedService:
    """Bounded TTL/LRU cache and one in-flight request per process/service.

    Start spacing applies even after failures. Deploy one API worker per public
    upstream quota, or provide a shared rate-limiting proxy for multiple workers.
    """

    def __init__(self, interval: float, ttl: float = 300, max_entries: int = 128):
        self.interval = interval
        self.ttl = ttl
        self.max_entries = max_entries
        self.lock = asyncio.Lock()
        self.next_start = 0.0
        self.cooldown_until = 0.0
        self.cache: OrderedDict = OrderedDict()

    async def request(self, url: str, params: dict, *, overpass: bool = False):
        # Include lock contention and cooldown in the budget, not just HTTP I/O.
        started = monotonic()
        shape = "area" if "(around:" in params.get("data", "") else "single" if overpass else "geocode"
        request_hash = hashlib.blake2b(repr((url, params)).encode(), key=_LOG_HASH_KEY, digest_size=8).hexdigest()
        try:
            async with asyncio.timeout(OVERPASS_BUDGET_SECONDS):
                return await self._request(url, params, overpass=overpass)
        except (asyncio.TimeoutError, ValueError, aiohttp.ClientError) as exc:
            stage = ("budget_timeout" if isinstance(exc, asyncio.TimeoutError) else
                     "parse_error" if isinstance(exc, ValueError) else "request_error")
            logger.warning("upstream shape=%s id_hash=%s stage=%s http_status=%s elapsed_ms=%.1f",
                           shape, request_hash, stage, getattr(exc, "status", 0),
                           (monotonic() - started) * 1000)
            raise

    async def _request(self, url: str, params: dict, *, overpass: bool):
        headers = {
            "User-Agent": os.getenv("ACCESSWAY_USER_AGENT", NOMINATIM_USER_AGENT),
            "Accept-Language": "ru,en;q=0.8",
        }
        key = (url, tuple(sorted(params.items())), tuple(sorted(headers.items())), overpass)
        started = monotonic()
        request_hash = hashlib.blake2b(repr((url, params)).encode(), key=_LOG_HASH_KEY, digest_size=8).hexdigest()
        query = params.get("data", "")
        shape = "area" if "(around:" in query else "single" if overpass else "geocode"

        def event(stage, status=0):
            logger.info("upstream shape=%s id_hash=%s stage=%s http_status=%s elapsed_ms=%.1f",
                        shape, request_hash, stage, status, (monotonic() - started) * 1000)

        def cached():
            now = monotonic()
            for expired in [k for k, (expiry, _) in self.cache.items() if expiry <= now]:
                del self.cache[expired]
            if key in self.cache:
                self.cache.move_to_end(key)
                event("cache_hit")
                return copy.deepcopy(self.cache[key][1])
            # Reuse complete area evidence without extending its original TTL.
            match = re.search(r"\n(node|way|relation)\((\d+)\);", query) if overpass else None
            if match:
                for cached_key, (_, payload) in reversed(self.cache.items()):
                    if cached_key[0] != url or cached_key[2:] != key[2:]:
                        continue
                    if "(around:" not in dict(cached_key[1]).get("data", ""):
                        continue
                    for element in payload.get("elements", []):
                        if (element.get("type") == match[1] and element.get("id") == int(match[2])
                                and _extract_centroid(element)):
                            event("object_cache_hit")
                            return copy.deepcopy({"elements": [element], "collected_at": payload["collected_at"]})
            return None

        def check_cooldown():
            if self.cooldown_until > monotonic():
                event("cooldown", 429)
                raise aiohttp.ClientResponseError(
                    aiohttp.RequestInfo(URL(url), "POST" if overpass else "GET", {}, URL(url)),
                    (), status=429, message="Upstream cooldown active")

        hit = cached()
        if hit is not None:
            return hit
        check_cooldown()
        event("cache_miss")
        async with self.lock:
            event("lock_acquired")
            hit = cached()
            if hit is not None:
                return hit
            check_cooldown()

            async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT, headers=headers) as session:
                for attempt in range(2 if overpass else 1):
                    delay = self.next_start - monotonic()
                    if delay > 0:
                        await sleep(delay)
                    self.next_start = monotonic() + self.interval
                    try:
                        request = (
                            session.post(url, data=params) if overpass
                            else session.get(url, params=params)
                        )
                        async with request as response:
                            response.raise_for_status()
                            data = await response.json()
                            event("http_complete", getattr(response, "status", 200))
                        break
                    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                        event("http_error", getattr(exc, "status", 0))
                        if isinstance(exc, aiohttp.ClientResponseError):
                            if exc.status == 429 or exc.status in OVERPASS_RETRY_STATUSES:
                                self._respect_retry_after(exc.headers)
                            if exc.status == 429:
                                self.cooldown_until = max(self.next_start, monotonic() + OVERPASS_429_COOLDOWN_SECONDS)
                            retryable = exc.status in OVERPASS_RETRY_STATUSES
                        else:
                            retryable = isinstance(exc, asyncio.TimeoutError)
                        if not overpass or attempt or not retryable:
                            raise
                        # Back off after a failure even if the HTTP attempt was slow.
                        self.next_start = max(self.next_start, monotonic() + self.interval)

            if overpass:
                if not isinstance(data, dict) or data.get("remark"):
                    event("invalid_or_partial_response")
                    raise ValueError("Overpass returned an error or partial result")
                if not isinstance(data.get("elements"), list):
                    event("invalid_response")
                    raise ValueError("Invalid Overpass response")
                for element in data["elements"]:
                    if (not isinstance(element, dict) or type(element.get("id")) is not int
                            or element["id"] <= 0 or element.get("type") not in ("node", "way", "relation")
                            or not isinstance(element.get("center", {}), dict)
                            or not _extract_centroid(element)
                            or not isinstance(element.get("tags", {}), dict)
                            or any(not isinstance(v, str) for v in element.get("tags", {}).values())):
                        raise ValueError("Invalid Overpass element")
                single = re.search(r"\n(node|way|relation)\((\d+)\);", query)
                if single and any(e["type"] != single[1] or e["id"] != int(single[2])
                                  for e in data["elements"]):
                    raise ValueError("Unexpected Overpass identity")
                data["collected_at"] = datetime.now(timezone.utc)
            elif not isinstance(data, list):
                raise ValueError("Invalid Nominatim response")
            else:
                data = _normalize_candidates(data)

            self.cache[key] = (monotonic() + self.ttl, copy.deepcopy(data))
            event("cache_store")
            while len(self.cache) > self.max_entries:
                self.cache.popitem(last=False)
            return data

    def _respect_retry_after(self, headers):
        value = (headers or {}).get("Retry-After")
        if value is None:
            return
        try:
            delay = float(value)
        except (ValueError, TypeError):
            try:
                delay = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                return
        if math.isfinite(delay) and delay > 0:
            self.next_start = max(self.next_start, monotonic() + delay)


_nominatim = _CachedService(interval=1.1)
_overpass = _CachedService(interval=2.0)


async def _fetch_overpass(query: str) -> Dict[str, Any]:
    url = os.getenv("ACCESSWAY_OVERPASS_URL", OVERPASS_URL)
    return await _overpass.request(url, {"data": query}, overpass=True)

# Maps internal category names to their OSM key=value pairs.
# A category can have multiple OSM representations — all are fetched.
CATEGORY_TO_OSM: Dict[str, List[Dict[str, str]]] = {
    "pharmacy":       [{"key": "amenity", "value": "pharmacy"}],
    "cafe":           [{"key": "amenity", "value": "cafe"}],
    "restaurant":     [{"key": "amenity", "value": "restaurant"}],
    "hospital":       [{"key": "amenity", "value": "hospital"}],
    "clinic":         [{"key": "amenity", "value": "clinic"}],
    "museum":         [{"key": "tourism", "value": "museum"}],
    "supermarket":    [{"key": "shop", "value": "supermarket"}],
    "mall":           [{"key": "shop", "value": "mall"}, {"key": "amenity", "value": "marketplace"}],
    "park":           [{"key": "leisure", "value": "park"}],
    "library":        [{"key": "amenity", "value": "library"}],
    "metro_station":  [{"key": "station", "value": "subway"}, {"key": "railway", "value": "station"}],
    "bank":           [{"key": "amenity", "value": "bank"}],
    "post_office":    [{"key": "amenity", "value": "post_office"}],
    "government":     [{"key": "amenity", "value": "townhall"}, {"key": "office", "value": "government"}],
}


def _valid_coords(lat, lon):
    return (type(lat) in {int, float} and -90 <= lat <= 90 and
            type(lon) in {int, float} and -180 <= lon <= 180)


def _build_overpass_query(lat: float, lon: float, radius: int, category: str) -> str:
    """Build an Overpass QL query for POIs around a coordinate."""
    if type(radius) is not int or not 50 <= radius <= 3000:
        raise ValueError("Invalid search radius")
    if not _valid_coords(lat, lon):
        raise ValueError("Invalid coordinates")
    if type(category) is not str or (category != "all" and category not in CATEGORY_TO_OSM):
        raise ValueError("Unsupported category")
    osm_filters = (
        [item for filters in CATEGORY_TO_OSM.values() for item in filters]
        if category == "all" else CATEGORY_TO_OSM[category]
    )

    grouped = {}
    for osm_filter in osm_filters:
        grouped.setdefault(osm_filter["key"], set()).add(osm_filter["value"])
    element_blocks = []
    for key, values in sorted(grouped.items()):
        # All category literals are controlled ASCII identifiers; anchor both ends.
        value = "|".join(sorted(values))
        tag_filter = f'"{key}"="{value}"' if len(values) == 1 else f'"{key}"~"^({value})$"'
        element_blocks.append(f'  nwr(around:{radius},{lat},{lon})[{tag_filter}];')

    elements_str = "\n".join(element_blocks)

    return f"""[out:json][timeout:25];
(
{elements_str}
);
out meta center;
"""


def _parse_timestamp(ts: Optional[str]) -> Optional[datetime]:
    """Parse an OSM ISO-8601 timestamp."""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _extract_centroid(element: Dict[str, Any]) -> Optional[Dict[str, float]]:
    """Extract usable coordinates from a node, way, or relation."""
    if element.get("type") == "node":
        lat = element.get("lat")
        lon = element.get("lon")
        if _valid_coords(lat, lon):
            return {"lat": lat, "lon": lon}

    if element.get("type") in ("way", "relation"):
        center = element.get("center", {})
        lat = center.get("lat")
        lon = center.get("lon")
        if _valid_coords(lat, lon):
            return {"lat": lat, "lon": lon}

    return None


async def geocode_candidates(query: str) -> List[Dict[str, Any]]:
    """Return up to eight distinct OSM locations for explicit user selection."""
    url = os.getenv("ACCESSWAY_NOMINATIM_URL", "").strip()
    if not url:
        raise GeocodingNotConfigured(
            "Address search is disabled. Explicitly configure ACCESSWAY_NOMINATIM_URL "
            "for a suitable provider after reviewing its usage policy; public Nominatim "
            "requires informed opt-in. Coordinate search remains available."
        )
    query = query.strip()
    if len(query) < 2:
        raise ValueError("Enter at least two non-whitespace characters")
    city = os.getenv("ACCESSWAY_CITY", "").strip()
    params = {
        "q": f"{query}, {city}" if city else query,
        "format": "jsonv2",
        "limit": 8,
        "addressdetails": 1,
    }
    data = await _nominatim.request(url, params)
    candidates = []
    for item in data:
        if city and city.casefold() not in {
            str(item["address"].get(k, "")).casefold() for k in ("city", "town", "village", "municipality")
        }:
            continue
        candidates.append({key: value for key, value in item.items() if key != "address"})
        candidates[-1]["display_name"] = item["display_name"] or query
    return candidates[:8]


def _normalize_candidates(data):
    candidates = []
    seen = set()
    for item in data:
        try:
            lat, lon = float(item["lat"]), float(item["lon"])
            identifier = item["osm_id"]
            if type(identifier) is not int and not (
                    isinstance(identifier, str) and re.fullmatch(r"[0-9]{1,19}", identifier)):
                continue
            osm_type, osm_id = item["osm_type"], int(identifier)
            if (not isinstance(item.get("address", {}), dict)
                    or not isinstance(item.get("display_name", ""), str)
                    or osm_type not in ("node", "way", "relation") or not 0 < osm_id <= 2**63 - 1
                    or not math.isfinite(lat) or not math.isfinite(lon)
                    or not -90 <= lat <= 90 or not -180 <= lon <= 180):
                continue
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        identity = (osm_type, osm_id)
        if identity in seen:
            continue
        seen.add(identity)
        candidates.append({
            "lat": lat, "lon": lon,
            "display_name": item.get("display_name") or "",
            "address": item.get("address") or {},
            "osm_type": osm_type, "osm_id": osm_id,
        })
    if data and not candidates:
        raise ValueError("Invalid Nominatim candidates")
    return candidates


async def geocode_address(query: str) -> Optional[Dict[str, Any]]:
    """Compatibility helper: never silently choose among ambiguous locations."""
    candidates = await geocode_candidates(query)
    if len(candidates) > 1:
        raise AmbiguousLocation(candidates)
    return candidates[0] if candidates else None


def _category_from_tags(tags: Dict[str, str]) -> str:
    for category, filters in CATEGORY_TO_OSM.items():
        if any(tags.get(item["key"]) == item["value"] for item in filters):
            return category
    return "unknown"


async def fetch_raw_places(
    lat: float,
    lon: float,
    radius: int,
    category: str,
) -> List[Dict[str, Any]]:
    """Fetch and normalize raw OSM POIs around a coordinate."""
    query = _build_overpass_query(lat, lon, radius, category)

    data = await _fetch_overpass(query)

    elements = data.get("elements", [])
    results = []

    seen = set()
    for element in elements:
        coords = _extract_centroid(element)
        if not coords:
            continue

        tags = element.get("tags", {})
        place_category = _category_from_tags(tags) if category == "all" else category
        identity = (element.get("type"), element.get("id"))
        if place_category == "unknown" or identity in seen:
            continue
        seen.add(identity)
        timestamp = _parse_timestamp(element.get("timestamp"))

        name = (
            tags.get("name:ru")
            or tags.get("name")
            or tags.get("name:en")
            or f"Без названия (OSM {element['type']}/{element['id']})"
        )

        results.append({
            "id": element.get("id"),
            "osm_type": element.get("type", "node"),
            "lat": coords["lat"],
            "lon": coords["lon"],
            "tags": tags,
            "timestamp": timestamp,
            "collected_at": data.get("collected_at"),
            "name": name,
            "category": place_category,
        })

    # Only collapse identical records for the same explicitly identified feature.
    unique = []
    features = {}
    for place in results:
        tags = place["tags"]
        feature = (tags.get("wikidata"), place["lat"], place["lon"], tuple(sorted(tags.items())))
        prior = features.get(feature)
        if (re.fullmatch(r"Q[1-9][0-9]*", tags.get("wikidata", ""))
                and prior and prior["osm_type"] != place["osm_type"]):
            prior.setdefault("same_feature_osm_ids", []).append(f"{place['osm_type']}/{place['id']}")
            continue
        features[feature] = place
        unique.append(place)
    return unique


async def fetch_single_place(osm_type: str, osm_id: int) -> Optional[Dict[str, Any]]:
    """Fetch one OSM element by ID and type."""
    if osm_type not in ("node", "way", "relation"):
        raise ValueError("osm_type must be node, way, or relation")
    if type(osm_id) is not int or not 0 < osm_id <= 2**63 - 1:
        raise ValueError("osm_id must be a positive integer")
    query = f"""[out:json][timeout:15];
{osm_type}({osm_id});
out meta center;
"""

    data = await _fetch_overpass(query)

    elements = data.get("elements", [])
    if not elements:
        return None

    element = elements[0]
    coords = _extract_centroid(element)
    if not coords:
        return None

    tags = element.get("tags", {})
    timestamp = _parse_timestamp(element.get("timestamp"))
    name = (
        tags.get("name:ru")
        or tags.get("name")
        or tags.get("name:en")
        or f"OSM {osm_type} {osm_id}"
    )

    category = _category_from_tags(tags)
    if category == "unknown":
        category = (
            tags.get("amenity")
            or tags.get("tourism")
            or tags.get("shop")
            or tags.get("leisure")
            or "unknown"
        )

    return {
        "id": osm_id,
        "osm_type": osm_type,
        "lat": coords["lat"],
        "lon": coords["lon"],
        "tags": tags,
        "timestamp": timestamp,
        "collected_at": data.get("collected_at"),
        "name": name,
        "category": category,
    }
