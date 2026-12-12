"""Regression examples are synthetic unless loaded from the attributed excerpt."""
import json
from pathlib import Path

import pytest

from app.engine import extract_evidence, score
from app.models import Evidence, ScoringOutput


@pytest.mark.parametrize("tags,key,value", [
    ({"barrier": "gate"}, "barrier_present", "gate"),
    ({"barrier": "bollard"}, "barrier_present", "bollard"),
    ({"capacity:disabled": "2"}, "parking_accessible", 2),
    ({"surface": "asphalt"}, "surface_type", "asphalt"),
    ({"kerb": "lowered"}, "kerb_type", "lowered"),
    ({"door:width": "70 cm"}, "door_width", .7),
    ({"door:width": "700 mm"}, "door_width", .7),
])
def test_typed_claim_is_not_a_place_verdict(tags, key, value):
    items = extract_evidence(tags, source_id="way/123")
    fact = next(e for e in items if e.fact_key == key)
    if isinstance(value, float):
        assert fact.normalized_value == pytest.approx(value)
        assert fact.unit == "m"
    else:
        assert fact.normalized_value == value
    assert fact.source_tag in tags and fact.raw_value == tags[fact.source_tag]
    assert fact.confidence == "low" and fact.scope != "unspecified"
    assert score(items).verdict == "unknown"
    assert score(items).evidence_count == 1
    assert Evidence.model_validate_json(fact.model_dump_json()) == fact


@pytest.mark.parametrize("tags,word", [
    ({"door:width": "0.7"}, "ширину"),
    ({"door:width": "unclear"}, "ширину"),
    ({"wheelchair:description:ru": "Вход со двора, 3 ступени"}, "описание"),
    ({"wheelchair:description": "Steps at rear entrance"}, "описание"),
    ({"wheelchair:description:ru": "Вход со двора, 3 ступени", "door:width": "0.7"}, "ширину"),
    ({"elevator": "no", "level": "2"}, "уровнями"),
    ({"ramp": "yes"}, "пандус"),
    ({"surface": "sand"}, "покрытия"),
])
def test_physical_detail_requires_review(tags, word):
    items = extract_evidence({"wheelchair": "yes", **tags})
    result = score(items, category="museum")
    assert result.verdict == "risky" and result.decision_advice == "verify_first"
    assert result.confidence == "low" and any(word in r for r in result.risks)
    assert score(list(reversed(items)), category="museum") == result
    assert ScoringOutput.model_validate_json(result.model_dump_json()) == result


def test_generic_ramp_and_level_are_not_wheelchair_confirmations():
    items = extract_evidence({"ramp": "yes", "entrance": "level", "highway": "elevator"})
    facts = {e.fact_key: e for e in items}
    assert facts["ramp_present"].present and not facts["entrance_ramp"].present
    assert facts["elevator_present"].source_tag == "highway"
    assert facts["entrance_step_free"].interpreted_value == "unknown"
    assert score(items).verdict == "unknown"


def test_relevant_completeness_is_independent_of_confidence():
    sparse = score(extract_evidence({"wheelchair": "yes"}), category="museum")
    fuller = score(extract_evidence({"wheelchair": "yes", "toilets:wheelchair": "yes"}),
                   category="museum")
    assert 0 < sparse.data_completeness < fuller.data_completeness <= 1
    assert sparse.confidence == fuller.confidence == "low"
    park = score(extract_evidence({}), category="park")
    assert "kerb_type" in park.unknowns and "door_width" not in park.unknowns


def test_local_osm_excerpt_is_replayable_without_network():
    fixture = json.loads((Path(__file__).parent / "fixtures/osm_excerpt.json").read_text("utf-8"))
    assert 10 <= len(fixture["objects"]) <= 20
    for obj in fixture["objects"]:
        items = extract_evidence(obj["tags"], source_id=f"{obj['osm_type']}/{obj['osm_id']}")
        result = score(items)
        assert result.confidence in {"none", "low"}
        assert all(obj["tags"][e.source_tag] == e.raw_value for e in items if e.present)
        if "wheelchair" not in obj["tags"]:
            assert result.verdict == "unknown"


def test_conflicting_door_measurements_are_unresolved_in_both_orders():
    items = extract_evidence({"wheelchair": "yes", "door:width": "0.7"}, source_id="node/1")
    items.extend(e for e in extract_evidence({"door:width": "1.2"}, source_id="way/2") if e.present)
    result = score(items)
    assert result.verdict == "risky" and "door_width" in result.unknowns
    assert score(list(reversed(items))) == result


@pytest.mark.parametrize("extra,tag", [({"highway": "steps"}, "highway"),
                                        ({"entrance:step_count": "3"}, "entrance:step_count")])
def test_mapped_stairs_require_review_even_without_step_count(extra, tag):
    items = extract_evidence({"wheelchair": "yes", **extra})
    assert score(items).verdict == "risky"
    claim = next(e for e in items if e.source_tag == tag)
    assert claim.interpreted_value == "yes"
    if tag == "entrance:step_count":
        assert claim.scope == "entrance" and claim.normalized_value == 3


@pytest.mark.parametrize("tags,scoped", [
    ({"step_count": "0"}, False), ({"entrance": "main"}, False),
    ({"entrance": "no", "step_count": "0"}, False),
    ({"entrance": "main", "step_count": "0"}, True),
    ({"entrance:step_count": "0"}, True),
    ({"entrance:step_count": "0", "step_count": "3"}, False),
    ({"entrance:step_count": "0", "step_count": "?"}, False),
    ({"highway": "steps", "entrance:step_count": "0"}, False),
])
def test_zero_steps_only_describes_a_scoped_uncontested_entrance(tags, scoped):
    items = extract_evidence(tags)
    result = score(items, category="museum", user_needs={"step_free_required": True})
    assert ("entrance_step_free" not in result.unknowns) == scoped
    assert result.verdict != "likely_accessible"
    assert result.evidence_count == len(tags)
    assert result == score(list(reversed(items)), category="museum", user_needs={"step_free_required": True})
    if scoped:
        assert result.confidence == "low"
        assert any("конкретного входа" in risk for risk in result.risks)


@pytest.mark.parametrize("category", ["museum", "cafe", "hospital", "bank", "metro_station"])
def test_missing_indoor_access_details_remain_visible(category):
    result = score(extract_evidence({"wheelchair": "yes"}), category=category)
    assert {"entrance_step_free", "entrance_ramp", "elevator_present"} <= set(result.unknowns)
    assert result.confidence == "low" and result.decision_advice == "verify_first"


def test_lift_unknown_depends_on_floor_context():
    for level, relevant in [("0", False), ("1", True), ("0;1", True)]:
        result = score(extract_evidence({"level": level}), category="cafe")
        assert ("elevator_present" in result.unknowns) == relevant
