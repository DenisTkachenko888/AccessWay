"""
AccessWay Scoring Engine — MVP 0

Two pure functions:
    extract_evidence(tags, osm_element_meta) -> List[Evidence]
    score(evidence, category, user_needs)    -> ScoringOutput

Pure means: no I/O, no database, no external calls.
Same inputs always produce same outputs.
Fully testable without mocking anything.

OSM tag reference used here:
    https://wiki.openstreetmap.org/wiki/Key:wheelchair
    https://wiki.openstreetmap.org/wiki/Key:entrance
    https://wiki.openstreetmap.org/wiki/Key:ramp
    https://wiki.openstreetmap.org/wiki/Key:kerb
    https://wiki.openstreetmap.org/wiki/Key:toilets:wheelchair
    https://wiki.openstreetmap.org/wiki/Key:surface
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Dict, List, Optional

from app.models import DataProvenance, Evidence, Reason, ScoringOutput


# ---------------------------------------------------------------------------
# OSM tag definitions
# Each entry maps a fact_key to one or more OSM tag keys that carry it.
# Keep all matching source tags, including both languages of a description.
# ---------------------------------------------------------------------------

_OSM_TAG_MAP: Dict[str, List[str]] = {
    "wheelchair_access": ["wheelchair"],
    "entrance_step_free": ["entrance"],
    "entrance_ramp": ["ramp:wheelchair"],
    "ramp_present": ["ramp"],
    "kerb_type": ["kerb"],
    "step_count": ["step_count", "entrance:step_count"],
    "stairs_present": ["highway"],
    "accessible_toilet": ["toilets:wheelchair"],
    "surface_type": ["surface"],
    "door_automatic": ["automatic_door"],
    "door_width": ["door:width"],
    "access_description": ["wheelchair:description:ru", "wheelchair:description"],
    "elevator_present": ["elevator", "lift"],
    "floor_level": ["level"],
    "parking_accessible": ["capacity:disabled"],
    "barrier_present": ["barrier"],
}
_SCOPES = {
    "door_width": "door", "door_automatic": "door", "entrance_step_free": "entrance",
    "accessible_toilet": "toilet", "parking_accessible": "parking",
    "entrance_ramp": "ramp", "ramp_present": "ramp", "elevator_present": "elevator",
    "kerb_type": "kerb", "surface_type": "surface", "barrier_present": "barrier",
}
_BARRIERS = {"gate", "bollard", "lift_gate", "chain", "cycle_barrier", "stile",
             "turnstile", "kissing_gate", "block", "wall", "fence", "toll_booth"}

# Display-only age bands, not thresholds for confidence or verification.
_FRESHNESS_THRESHOLDS = [
    (180, "fresh"),
    (365, "recent"),
    (730, "aging"),
    (1095, "stale"),
]


def _as_utc(value: datetime) -> datetime:
    """Treat legacy naive timestamps as UTC, never as machine-local time."""
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _classify_freshness(days: Optional[int]) -> str:
    if days is None or days < 0:
        return "unknown"
    for threshold, label in _FRESHNESS_THRESHOLDS:
        if days <= threshold:
            return label
    return "very_stale"


def parse_count(raw: str):
    value = raw.strip()
    return int(value) if re.fullmatch(r"[0-9]{1,9}", value) else None


def _normalize(fact: str, raw: str):
    value = raw.strip().lower()
    if fact in {"step_count", "parking_accessible"}:
        count = parse_count(raw)
        if count is not None:
            return count
    if fact == "door_width":
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(m|cm|mm|ft|in)?", value)
        if match:
            metres = float(match[1]) * {None: 1, "m": 1, "cm": .01, "mm": .001,
                                         "ft": .3048, "in": .0254}[match[2]]
            if math.isfinite(metres) and metres > 0:
                return metres
        return None
    if fact == "access_description":
        return raw.strip() or None
    if fact == "step_count" or value in {"", "unknown", "fixme"}:
        return None
    return value


def _interpret_osm_value(fact_key: str, raw: Optional[str], tag_key: Optional[str] = None) -> str:
    if raw is None:
        return "unknown"
    value = _normalize(fact_key, raw)
    if fact_key in {"step_count", "parking_accessible"} and isinstance(value, int):
        return "yes" if value else "no"
    if fact_key in {"entrance_step_free", "surface_type", "kerb_type", "door_width",
                    "access_description", "floor_level", "step_count"}:
        return "unknown"
    if fact_key == "barrier_present" and value in _BARRIERS:
        return "yes"
    if fact_key == "stairs_present" and tag_key == "highway" and value == "steps":
        return "yes"
    if fact_key == "elevator_present" and tag_key == "highway" and value == "elevator":
        return "yes"
    if value in {"yes", "no"} or (fact_key in {"wheelchair_access", "accessible_toilet"}
                                  and value == "limited"):
        return value
    return "unknown"


def _signal_confidence(interpreted: str) -> str:
    """
    Determine confidence for a single evidence item.
    Rules:
    - If tag is absent: none
    - Uninterpreted values have no usable confidence.
    - An interpreted OSM claim is unverified: low regardless of source age.
    This describes support for the physical fact, not fidelity of tag copying.
    """
    if interpreted == "unknown":
        return "none"

    return "low"


def extract_evidence(
    tags: Dict[str, str],
    osm_last_edit: Optional[datetime] = None,
    source_id: Optional[str] = None,
    collected_at: Optional[datetime] = None,
) -> List[Evidence]:
    """
    Extract Evidence from raw OSM tags.

    Returns Evidence for every checked fact_key, including absent tags.
    Absent tags produce Evidence with present=False and confidence='none'.
    Absence is data, not nothing.

    Args:
        tags: Raw OSM tag dict from Overpass response
        osm_last_edit: Timestamp of the OSM element's last edit (from metadata)
        source_id: OSM element ID as string
        collected_at: When we fetched this data (defaults to now)
    """
    now = _as_utc(collected_at or datetime.now(timezone.utc))
    freshness_days: Optional[int] = None
    if osm_last_edit:
        osm_last_edit = _as_utc(osm_last_edit)
        delta = now - osm_last_edit
        # Future metadata is invalid/unknown, not evidence of freshness.
        freshness_days = delta.days if delta.total_seconds() >= 0 else None

    evidence_list: List[Evidence] = []
    entrance_type = tags.get("entrance", "").strip().lower()
    mapped_entrance = entrance_type in {
        "yes", "main", "secondary", "service", "exit", "emergency", "home", "shop", "staircase",
    }

    for fact_key, tag_keys in _OSM_TAG_MAP.items():
        matches = [key for key in tag_keys if key in tags]
        if fact_key == "stairs_present" and tags.get("highway") != "steps":
            matches = []
        if fact_key == "elevator_present" and tags.get("highway") == "elevator":
            matches.append("highway")
        if fact_key == "door_width" and "door" in tags and "width" in tags:
            matches.append("width")
        for key in matches or [None]:
            raw = tags[key] if key else None
            value = _normalize(fact_key, raw) if raw is not None else None
            interpreted = _interpret_osm_value(fact_key, raw, key)
            descriptive = fact_key in {"kerb_type", "surface_type", "floor_level",
                                       "door_width", "access_description"} and value is not None
            evidence_list.append(Evidence(
                fact_key=fact_key, source_type="osm", source_id=source_id, source_tag=key,
                source_detail=(f"OSM tag {key}={raw}" if key else
                               f"Tag not found (checked: {', '.join(tag_keys)})"),
                raw_value=raw, normalized_value=value,
                scope=("entrance" if fact_key == "step_count" and entrance_type != "no"
                       and (key == "entrance:step_count" or mapped_entrance)
                       else _SCOPES.get(fact_key, "mapped_element")),
                unit="m" if fact_key == "door_width" and value is not None else None,
                interpreted_value=interpreted, present=raw is not None,
                confidence="low" if descriptive else _signal_confidence(interpreted),
                collected_at=now, observed_at=osm_last_edit, freshness_days=freshness_days,
            ))

    return evidence_list


def build_provenance(
    evidence: List[Evidence],
    osm_last_edit: Optional[datetime] = None,
) -> DataProvenance:
    """Build a DataProvenance record from an evidence list."""
    present_count = sum(1 for e in evidence if e.present)
    absent_count = sum(1 for e in evidence if not e.present)
    ages = [e.freshness_days for e in evidence]
    freshness_days = (
        max(ages) if ages and all(age is not None and age >= 0 for age in ages) else None
    )

    return DataProvenance(
        source_type="osm",
        collected_at=max((_as_utc(e.collected_at) for e in evidence),
                         default=datetime.now(timezone.utc)),
        osm_last_edit=osm_last_edit,
        freshness_label=_classify_freshness(freshness_days),
        evidence_checked=len(evidence),
        evidence_present=present_count,
        evidence_absent=absent_count,
    )


def score(
    evidence: List[Evidence],
    category: str = "unknown",
    user_needs: Optional[Dict] = None,
) -> ScoringOutput:
    """
    Produce a ScoringOutput from a list of Evidence items.

    Confidence is qualitative, not a probability or field verification.
    Low is the ceiling until a verification protocol is implemented. Neither
    Evidence.confidence, source_type, tag counts nor edit dates establish that
    protocol. Medium/high remain reserved, even for nominally official sources.
    Source age is reported separately and does not determine confidence.
    Conflicting interpreted values are retained, never resolved by input order
    or timestamps (an OSM edit is not a new observation of every property).
    Unknowns include any absent/uninterpreted input and unresolved conflicts.
    Evidence count counts distinct present source claims, ignoring collection
    time so fetching the same claim again does not inflate the count.

    This function is pure: no I/O, no side effects.
    """
    if user_needs is None:
        user_needs = {}

    grouped: Dict[str, List[Evidence]] = {}
    for item in evidence:
        grouped.setdefault(item.fact_key, []).append(item)
    values = {
        key: {e.interpreted_value for e in items
              if e.present and e.interpreted_value != "unknown"}
        for key, items in grouped.items()
    }
    conflicts = {key for key, choices in values.items() if len(choices) > 1}
    for key in ("door_width", "step_count", "kerb_type", "surface_type", "parking_accessible"):
        measurements = {e.normalized_value for e in grouped.get(key, [])
                        if e.present and e.normalized_value is not None}
        if len(measurements) > 1:
            conflicts.add(key)
    # Coexisting reports may describe different entrances. This is uncertain
    # applicability, not proof of logical contradiction or no usable entrance.
    entrance_scope_uncertain = bool(
        values.get("entrance_step_free", set())
        & values.get("step_count", set()) & {"yes", "no"}
    )
    # Representatives only select agreed values, not winners between sources.
    by_key = {
        key: next(e for e in items if e.present and e.interpreted_value in values[key])
        for key, items in grouped.items() if len(values[key]) == 1
    }
    present = [e for e in evidence if e.present]
    known = [e for e in present if e.interpreted_value != "unknown"
             or (e.normalized_value is not None and e.confidence != "none")]
    documented = {e.fact_key for e in known}
    # Use the count once, and only for the reported entrance. An unspecified
    # count, conflicting counts or a mapped staircase cannot establish this.
    counts = [e for e in grouped.get("step_count", []) if e.present]
    entrance_counts = {e.interpreted_value for e in counts if e.scope == "entrance"}
    step_values = values.get("entrance_step_free", set())
    scoped_count = (len(entrance_counts) == 1 and "unknown" not in entrance_counts
                    and all(e.interpreted_value != "unknown" for e in counts)
                    and "step_count" not in conflicts and "yes" not in values.get("stairs_present", set()))
    if scoped_count:
        step_values = step_values | ({"yes"} if entrance_counts == {"no"} else {"no"})
        documented.add("entrance_step_free")

    relevant = {"wheelchair_access", "step_count", "door_width", "entrance_step_free", "entrance_ramp"}
    if category == "park":
        relevant = {"wheelchair_access", "surface_type", "kerb_type"}
    elif category in {"cafe", "restaurant", "hospital", "museum", "mall", "library"}:
        relevant.add("accessible_toilet")
    floors = {e.normalized_value for e in present if e.fact_key == "floor_level"}
    if (category == "metro_station" or user_needs.get("level_change_required")
            or (category != "park" and floors != {"0"})):
        relevant.add("elevator_present")
    physical_risks = []

    def tagged(key):
        return any(e.present for e in grouped.get(key, []))

    if values.get("stairs_present") == {"yes"}:
        physical_risks.append("На этом объекте отмечена лестница. Уточните другой вход или способ подъёма.")
    if tagged("door_width"):
        physical_risks.append("Уточните ширину свободного проёма и сравните с шириной вашей коляски. Указанная дверь может ограничивать проезд.")
    if tagged("access_description"):
        physical_risks.append("Прочитайте исходное описание доступа в карточке. В нём могут быть указаны ступени, другой вход или необходимость помощи.")
    if values.get("ramp_present") == {"yes"} and values.get("entrance_ramp") != {"yes"}:
        physical_risks.append("Указан пандус. Его пригодность для коляски требует уточнения.")
    if values.get("entrance_ramp") == {"no"}:
        physical_risks.append("Источник не отмечает пандус как пригодный для коляски.")
    if any(e.normalized_value in {"raised", "rolled", "sand", "mud", "deep_gravel", "cobblestone"}
           for e in present if e.fact_key in {"kerb_type", "surface_type"}):
        physical_risks.append("Уточните, можно ли объехать указанный бордюр или участок покрытия.")
    upper_floor = bool(floors - {None, "0"})
    if upper_floor or user_needs.get("level_change_required"):
        if values.get("elevator_present") != {"yes"}:
            physical_risks.append("Уточните доступ между уровнями. Пригодный лифт или альтернативный вход не подтверждены.")
    unknown_keys = sorted(set(conflicts) | {
        e.fact_key for e in evidence if (not e.present or e not in known)
        and (category == "unknown" or e.present or e.fact_key in relevant)
    } | ({"entrance_step_free"} if entrance_scope_uncertain else set()))
    if scoped_count and not entrance_scope_uncertain and len(step_values) == 1:
        unknown_keys = [key for key in unknown_keys if key != "entrance_step_free"]
    if user_needs.get("step_free_required") and not step_values:
        unknown_keys = sorted(set(unknown_keys) | {"entrance_step_free"})

    def finish(verdict: str, risks: List[str]) -> ScoringOutput:
        """Apply one confidence/advice policy to every verdict branch."""
        risks = list(risks) + physical_risks + conflict_risks
        if scoped_count and entrance_counts == {"no"}:
            risks.append("Ноль ступеней указан для конкретного входа. Уточните, открыт ли он посетителям и подходит ли ширина прохода.")
        requires_steps = user_needs.get("step_free_required", False)
        confidence = "none" if not known else "low"
        if requires_steps and (step_values != {"yes"} or entrance_scope_uncertain):
            risks.append("Step-free entrance is not confirmed. Verify before visiting.")
        if ("yes" in values.get("step_count", set())
                or "no" in step_values or "yes" in values.get("barrier_present", set())):
            risks.append("Sources report steps or a barrier; suitability must be checked.")
        if any(e.freshness_days is None or e.freshness_days < 0 for e in known):
            risks.append("Some source ages are unknown; accessibility has not been verified.")
        if any(_classify_freshness(e.freshness_days) in {"stale", "very_stale"}
               for e in known):
            risks.append("Some source records are over two years old; this describes "
                         "source age, not the date of an accessibility inspection.")
        if any(e.source_type == "osm" for e in known):
            risks.append("An OSM edit date is not confirmation of an accessibility inspection.")
        advice = "verify_first"
        if verdict == "unlikely_accessible":
            advice = "choose_alternative"
        if confidence == "none":
            advice = "do_not_rely"
        # Statements are explicitly attributed to the source, including both
        # sides of a conflict. No source is silently labelled as verified.
        claims = sorted({(e.fact_key, e.source_type, e.source_id or "",
                          e.source_detail, e.raw_value or "", e.interpreted_value if e.interpreted_value != "unknown" else str(e.normalized_value))
                         for e in known})
        reasons = [Reason(
            text=f"Source {source} ({source_id or detail}) reports {key}={value}"
                 f" (raw: {raw}); this is not independent verification.",
            fact_key=key, source_type=source,
        ) for key, source, source_id, detail, raw, value in claims]
        return ScoringOutput(verdict=verdict, confidence=confidence, decision_advice=advice,
                      reasons=reasons, risks=sorted(set(risks)),
                      unknowns=unknown_keys,
                      data_completeness=len((documented - set(unknown_keys)) & relevant) / len(relevant),
                      evidence_count=len({(e.fact_key, e.source_type, e.source_id,
                                           e.source_detail, e.raw_value, e.interpreted_value)
                                          for e in present}))

    conflict_risks = [
        f"Differing source reports for {key}; their applicability is unresolved. Verify before visiting."
        for key in conflicts if key not in {"entrance_step_free", "step_count"}
    ]
    if entrance_scope_uncertain or set(conflicts) & {"entrance_step_free", "step_count"}:
        conflict_risks.append(
            "Entrance and step reports may concern different entrances. "
            "Their relationship is unknown; verify which entrance is usable. "
            "This is a potential risk, not a confirmed contradiction."
        )
    decision_conflicts = conflicts & {"wheelchair_access", "entrance_step_free", "step_count",
                                      "barrier_present", "entrance_ramp", "elevator_present"}
    if decision_conflicts or entrance_scope_uncertain:
        return finish(verdict="risky", risks=[])

    # Preserve the existing verdict hierarchy; finish applies policy uniformly.
    if not known:
        return finish(verdict="unknown", risks=[
            "No interpretable accessibility data is available."
        ])

    wc = by_key.get("wheelchair_access")
    step_count_ev = by_key.get("step_count")
    has_barrier = (
        "no" in step_values
        or (step_count_ev is not None and step_count_ev.interpreted_value == "yes")
        or values.get("barrier_present") == {"yes"}
    )

    if wc and wc.interpreted_value == "no":
        return finish(verdict="unlikely_accessible", risks=[])
    if wc and wc.interpreted_value == "yes":
        if physical_risks or (user_needs.get("step_free_required")
                              and step_values != {"yes"}):
            return finish(verdict="risky", risks=[])
        if has_barrier:
            return finish(verdict="risky", risks=[
                "Accessibility and barrier reports do not identify a usable entrance. "
                "Steps may concern a different entrance; verify access before visiting."
            ])
        risks = []
        if step_values != {"yes"}:
            risks.append("Entrance details are not confirmed.")
        return finish(verdict="likely_accessible", risks=risks)
    if wc and wc.interpreted_value == "limited":
        return finish(verdict="partially_accessible", risks=[
            "The source reports limited accessibility; the exact limitations need verification."
        ])
    return finish(verdict="unknown", risks=[
        "Source reports are insufficient to determine overall wheelchair accessibility."
    ])
