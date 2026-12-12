"""
AccessWay FastAPI application — MVP 0.3.

Request pipeline:
    collector -> Evidence extraction -> scoring -> PlaceReport -> product response

The HTTP layer orchestrates data collection and presentation only. Accessibility
logic remains in app.engine so it stays deterministic and independently testable.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from datetime import datetime, timezone
from enum import Enum
from functools import wraps
from pathlib import Path
from typing import List

import aiohttp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.collector import (
    CATEGORY_TO_OSM, AmbiguousLocation, GeocodingNotConfigured, _category_from_tags,
    fetch_raw_places, fetch_single_place, geocode_address, geocode_candidates,
)
from app.engine import build_provenance, extract_evidence, score
from app.models import AddressSearchResponse, GeocodedLocation, PlaceReport

API_VERSION = "0.3.0"
CITY = os.getenv("ACCESSWAY_CITY", "")
DEBUG = os.getenv("ACCESSWAY_DEBUG", "false").lower() == "true"

logging.basicConfig(level=logging.DEBUG if DEBUG else logging.INFO)
logger = logging.getLogger(__name__)

Category = Enum("Category", {name: name for name in ["all", *CATEGORY_TO_OSM]}, type=str)
STATIC_DIR = Path(__file__).resolve().parent / "static"
API_REQUEST_BUDGET_SECONDS = 60  # Leave headroom under the frontend's 65 seconds.
GEOCODING_DISABLED_MESSAGE = "Поиск по адресу не настроен. Выберите точку на карте или используйте геолокацию."


def _overpass_error(exc: Exception) -> HTTPException:
    if isinstance(exc, asyncio.TimeoutError):
        return HTTPException(504, "Сервис данных карты не успел ответить. Уменьшите радиус поиска или попробуйте позже.")
    if isinstance(exc, aiohttp.ClientResponseError) and exc.status == 429:
        return HTTPException(503, "Сервис данных карты перегружен. Подождите немного перед новым запросом.")
    return HTTPException(502, "Не удалось загрузить данные OpenStreetMap. Попробуйте ещё раз позже.")


def _geocoding_error(exc):
    if isinstance(exc, asyncio.TimeoutError):
        return HTTPException(504, "Поиск адреса не успел завершиться. Попробуйте позже.")
    if isinstance(exc, aiohttp.ClientResponseError) and exc.status == 429:
        return HTTPException(503, "Сервис поиска адресов перегружен. Повторите запрос позже.")
    return HTTPException(502, "Поиск адреса временно недоступен. Используйте геолокацию или попробуйте позже.")


def _within_request_budget(endpoint):
    @wraps(endpoint)
    async def bounded(*args, **kwargs):
        try:
            async with asyncio.timeout(API_REQUEST_BUDGET_SECONDS):
                return await endpoint(*args, **kwargs)
        except asyncio.TimeoutError as exc:
            raise HTTPException(504, "Время ожидания истекло. Уменьшите радиус поиска или попробуйте позже.") from exc
    return bounded


class AreaSearchResponse(BaseModel):
    results: List[PlaceReport]
    total: int


app = FastAPI(
    title="AccessWay API",
    description=(
        "Evidence-based accessibility intelligence for urban places. "
        "The API explains what is known, what is uncertain, and how confident "
        "the current accessibility assessment is."
    ),
    version=API_VERSION,
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in os.getenv("ACCESSWAY_CORS_ORIGINS", "*").split(",")],
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["*"],
)

# The frontend may be supplied separately; API-only installations still import.
app.mount("/static", StaticFiles(directory=STATIC_DIR, check_dir=False), name="static")


@app.get("/", include_in_schema=False)
async def index():
    page = STATIC_DIR / "index.html"
    if not page.is_file():
        raise HTTPException(status_code=404, detail="Frontend index.html is not installed.")
    return FileResponse(page)


@app.get("/api/v1/config", tags=["system"])
async def config():
    return {
        "tile_url": os.getenv(
            "ACCESSWAY_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
        ),
        "tile_attribution": os.getenv(
            "ACCESSWAY_TILE_ATTRIBUTION",
            '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
        ),
    }


@app.get("/demo", include_in_schema=False)
def demo_page():
    return FileResponse(STATIC_DIR / "demo.html")


@app.get("/api/v1/demo", tags=["demo"])
def demo_reports():
    snapshot = json.loads(Path(__file__).with_name("demo_pokrovka.json").read_text(encoding="utf-8"))
    extracted = datetime.fromisoformat(snapshot["extracted_at"])
    results = []
    for row in snapshot["objects"]:
        tags = row["tags"]
        results.append(_build_report({
            **row, "category": _category_from_tags(tags), "name": tags.get("name:ru") or tags["name"],
            "timestamp": datetime.fromisoformat(row["timestamp"]) if row.get("timestamp") else None,
            "collected_at": extracted,
        }))
    return {"snapshot_at": snapshot["snapshot_at"], "results": results}


def _build_report(raw: dict) -> PlaceReport:
    evidence = extract_evidence(
        tags=raw["tags"],
        osm_last_edit=raw.get("timestamp"),
        source_id=f"{raw.get('osm_type', 'node')}/{raw['id']}",
        collected_at=raw.get("collected_at"),
    )
    scoring = score(evidence, category=raw.get("category", "unknown"))
    provenance = build_provenance(evidence, osm_last_edit=raw.get("timestamp"))
    if raw.get("collected_at"):
        provenance.collected_at = raw["collected_at"]

    return PlaceReport(
        name=raw["name"],
        category=raw.get("category", "unknown"),
        lat=raw["lat"],
        lon=raw["lon"],
        osm_id=raw["id"],
        osm_type=raw.get("osm_type", "node"),
        same_feature_osm_ids=raw.get("same_feature_osm_ids", []),
        evidence=evidence,
        scoring=scoring,
        provenance=provenance,
    )


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in metres using the haversine formula."""
    earth_radius_m = 6_371_000
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(d_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    )
    a = min(1.0, max(0.0, a))
    return 2 * earth_radius_m * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _rank_reports(reports: List[PlaceReport], lat: float, lon: float) -> List[PlaceReport]:
    """Rank by accessibility assessment, confidence, then distance."""
    verdict_order = {
        "likely_accessible": 0,
        "partially_accessible": 1,
        "risky": 2,
        "unknown": 3,
        "unlikely_accessible": 4,
    }
    confidence_order = {"high": 0, "medium": 1, "low": 2, "none": 3}

    return sorted(
        reports,
        key=lambda report: (
            verdict_order.get(report.scoring.verdict, 99),
            confidence_order.get(report.scoring.confidence, 99),
            _distance_m(lat, lon, report.lat, report.lon),
        ),
    )


async def _search_reports(
    lat: float,
    lon: float,
    radius_m: int,
    category: str,
    limit: int | None = None,
) -> List[PlaceReport]:
    try:
        raw_places = await fetch_raw_places(lat, lon, radius_m, category)
    except Exception as exc:
        logger.warning("Overpass fetch failed error=%s", type(exc).__name__)
        raise _overpass_error(exc) from exc

    reports = [_build_report(raw) for raw in raw_places]
    return _rank_reports(reports, lat, lon)[:limit]


def _validate_location_query(query: str) -> str:
    query = query.strip()
    if len(query) < 2:
        raise HTTPException(status_code=422, detail="Введите хотя бы два символа, кроме пробелов.")
    return query


@app.get("/api/v1/search/locations", response_model=List[GeocodedLocation], tags=["search"])
@_within_request_budget
async def search_locations(
    query: str = Query(..., min_length=2, description="Address or place name"),
):
    """Offer candidates; the caller selects coordinates for the area search."""
    query = _validate_location_query(query)
    try:
        return await geocode_candidates(query)
    except GeocodingNotConfigured as exc:
        raise HTTPException(status_code=503, detail=GEOCODING_DISABLED_MESSAGE) from exc
    except Exception as exc:
        logger.warning("Nominatim candidate search failed error=%s", type(exc).__name__)
        raise _geocoding_error(exc) from exc


@app.get("/api/v1/search/area", response_model=AreaSearchResponse, tags=["search"])
@_within_request_budget
async def search_area(
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    radius_m: int = Query(700, ge=50, le=3000),
    category: Category = Query(Category.all, description="Supported place category, or all"),
):
    """Return every fetched supported POI, including unknown accessibility."""
    reports = await _search_reports(lat, lon, radius_m, category.value)
    return AreaSearchResponse(results=reports, total=len(reports))


@app.get("/api/v1/health", tags=["system"])
async def health():
    return {
        "status": "ok",
        "version": API_VERSION,
        "city": CITY,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/v1/search/nearby", response_model=List[PlaceReport], tags=["search"])
@_within_request_budget
async def search_nearby(
    lat: float = Query(..., description="Latitude", ge=-90, le=90),
    lon: float = Query(..., description="Longitude", ge=-180, le=180),
    radius_m: int = Query(500, description="Search radius in metres", ge=50, le=3000),
    category: Category = Query(Category.pharmacy, description="Place category"),
    limit: int = Query(20, description="Maximum results", ge=1, le=50),
):
    """Find nearby places and return explainable accessibility reports."""
    return await _search_reports(lat, lon, radius_m, category.value, limit)


@app.get(
    "/api/v1/search/address",
    response_model=AddressSearchResponse,
    tags=["search"],
)
@_within_request_budget
async def search_by_address(
    query: str = Query(..., min_length=2, description="Address or place name"),
    radius_m: int = Query(700, description="Search radius in metres", ge=50, le=3000),
    category: Category = Query(Category.pharmacy, description="Place category"),
    limit: int = Query(20, ge=1, le=50),
):
    """Geocode an address/place name and search for accessible POIs around it."""
    normalized_query = _validate_location_query(query)
    try:
        location = await geocode_address(normalized_query)
    except GeocodingNotConfigured as exc:
        raise HTTPException(status_code=503, detail=GEOCODING_DISABLED_MESSAGE) from exc
    except AmbiguousLocation as exc:
        raise HTTPException(
            status_code=409,
            detail={"message": "Найдено несколько мест. Выберите нужное из списка.", "candidates": exc.candidates},
        ) from exc
    except Exception as exc:
        logger.warning("Nominatim geocoding failed error=%s", type(exc).__name__)
        raise _geocoding_error(exc) from exc

    if location is None:
        raise HTTPException(status_code=404, detail="Адрес или место не найдено.")

    reports = await _search_reports(
        location["lat"],
        location["lon"],
        radius_m,
        category.value,
        limit,
    )

    return AddressSearchResponse(
        query=query,
        location=location,
        results=reports,
    )


@app.get("/api/v1/places/osm/{osm_type}/{osm_id}", response_model=PlaceReport, tags=["places"])
@_within_request_budget
async def get_place_by_osm_id(osm_type: str, osm_id: int):
    if osm_type not in ("node", "way", "relation"):
        raise HTTPException(status_code=400, detail="Тип объекта должен быть node, way или relation.")
    if not 0 < osm_id <= 2**63 - 1:
        raise HTTPException(status_code=400, detail="Идентификатор объекта должен быть положительным числом.")

    try:
        raw = await fetch_single_place(osm_type, osm_id)
    except Exception as exc:
        logger.warning("Overpass single-element fetch failed error=%s", type(exc).__name__)
        raise _overpass_error(exc) from exc

    if raw is None:
        raise HTTPException(status_code=404, detail=f"Объект OSM {osm_type}/{osm_id} не найден.")

    return _build_report(raw)


@app.get("/api/v1/places/osm/{osm_type}/{osm_id}/evidence", tags=["debug"])
@_within_request_budget
async def get_place_evidence(osm_type: str, osm_id: int):
    if osm_type not in ("node", "way", "relation"):
        raise HTTPException(status_code=400, detail="Тип объекта должен быть node, way или relation.")
    if not 0 < osm_id <= 2**63 - 1:
        raise HTTPException(status_code=400, detail="Идентификатор объекта должен быть положительным числом.")

    try:
        raw = await fetch_single_place(osm_type, osm_id)
    except Exception as exc:
        logger.warning("Overpass evidence fetch failed error=%s", type(exc).__name__)
        raise _overpass_error(exc) from exc

    if raw is None:
        raise HTTPException(status_code=404, detail=f"Объект OSM {osm_type}/{osm_id} не найден.")

    evidence = extract_evidence(
        tags=raw["tags"],
        osm_last_edit=raw.get("timestamp"),
        source_id=f"{raw.get('osm_type', 'node')}/{raw['id']}",
        collected_at=raw.get("collected_at"),
    )

    return {
        "osm_id": osm_id,
        "osm_type": osm_type,
        "name": raw["name"],
        "raw_tags": raw["tags"],
        "timestamp": raw.get("timestamp"),
        "evidence": [item.model_dump() for item in evidence],
    }
