import json

import pytest

from google_photos_date_auditor.models import AuditResult, CaptureTime, Category, Confidence
from google_photos_date_auditor.planner import (
    ChangePlan,
    EligibilityPolicy,
    PlanError,
    build_plan,
    decide_eligibility,
)

ORIGINAL = CaptureTime(1_764_336_221_000, 3600)
PROPOSED = CaptureTime(1_764_336_000_000, 3600)


def result(
    key: str = "k1",
    *,
    category: Category = Category.DATE_MISMATCH,
    confidence: Confidence = Confidence.HIGH,
    whatsapp: bool = False,
    owned: bool = True,
    proposed: CaptureTime | None = PROPOSED,
    dedup: str | None = "d1",
) -> AuditResult:
    return AuditResult(
        media_key=key,
        dedup_key=dedup,
        filename=f"{key}.jpg",
        url=f"https://photos.google.com/photo/{key}",
        category=category,
        explanation="because",
        convention="camera_img",
        confidence=confidence,
        google_time=ORIGINAL,
        difference_seconds=221.0,
        proposed=proposed,
        is_whatsapp=whatsapp,
        is_owned=owned,
    )


def test_high_confidence_is_eligible() -> None:
    assert decide_eligibility(result(), EligibilityPolicy()) == (True, None)


def test_low_confidence_needs_include_uncertain() -> None:
    low = result(category=Category.LOW_CONFIDENCE, confidence=Confidence.LOW)
    eligible, reason = decide_eligibility(low, EligibilityPolicy())
    assert not eligible
    assert reason is not None and "--include-uncertain" in reason
    assert decide_eligibility(low, EligibilityPolicy(include_uncertain=True)) == (True, None)


def test_whatsapp_with_later_google_date_is_eligible_by_default() -> None:
    # The comparator keeps MEDIUM confidence when Google's date is after the WhatsApp date:
    # a photo cannot be received before it was taken, so Google's date is certainly wrong.
    wa = result(whatsapp=True, confidence=Confidence.MEDIUM)
    assert decide_eligibility(wa, EligibilityPolicy()) == (True, None)


def test_whatsapp_with_earlier_google_date_needs_include_uncertain() -> None:
    # The comparator lowers confidence when Google's date is before the WhatsApp date.
    wa = result(whatsapp=True, confidence=Confidence.LOW, category=Category.LOW_CONFIDENCE)
    eligible, reason = decide_eligibility(wa, EligibilityPolicy())
    assert not eligible
    assert reason is not None and "--include-uncertain" in reason
    assert "WhatsApp" in reason and "earlier" in reason
    assert decide_eligibility(wa, EligibilityPolicy(include_uncertain=True)) == (True, None)


def test_not_owned_never_eligible() -> None:
    policy = EligibilityPolicy(include_uncertain=True)
    eligible, reason = decide_eligibility(result(owned=False), policy)
    assert not eligible and reason is not None and "owned" in reason


def test_missing_dedup_key_never_eligible() -> None:
    assert not decide_eligibility(result(dedup=None), EligibilityPolicy())[0]


def test_build_plan_only_contains_proposals_sorted() -> None:
    results = [
        result("b"),
        result("a"),
        result("m", category=Category.MATCH, proposed=None),
        result("z", category=Category.AMBIGUOUS_TIMEZONE, proposed=None),
    ]
    plan = build_plan(results, EligibilityPolicy(), account="me@example.com", settings={"tz": "X"})
    assert [e.media_key for e in plan.entries] == ["a", "b"]
    entry = plan.entries[0]
    assert entry.original == ORIGINAL and entry.proposed == PROPOSED
    assert entry.difference_seconds == pytest.approx(221.0)
    assert entry.eligible
    assert entry.reason
    assert plan.eligible_entries() == plan.entries


def test_plan_round_trip_and_determinism() -> None:
    results = [result("b", owned=False), result("a")]
    plan = build_plan(results, EligibilityPolicy(), account="me@example.com", settings={"tz": "X"})
    text = plan.to_json()
    again = build_plan(list(reversed(results)), EligibilityPolicy(), "me@example.com", {"tz": "X"})
    assert again.to_json() == text
    loaded = ChangePlan.from_json(text)
    assert loaded == plan
    assert loaded.entries[1].ineligible_reason is not None
    data = json.loads(text)
    assert data["format"] == "google-photos-date-auditor/change-plan"
    for key in [
        "media_key",
        "filename",
        "url",
        "original",
        "proposed",
        "difference_seconds",
        "convention",
        "confidence",
        "reason",
        "eligible",
    ]:
        assert key in data["entries"][0]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(format="other"),
        lambda d: d.update(version=99),
        lambda d: d["entries"][0].pop("proposed"),
        lambda d: d["entries"][0].update(eligible="yes"),
        lambda d: d["entries"].append(dict(d["entries"][0])),  # duplicate media key
    ],
)
def test_plan_validation_errors(mutate) -> None:
    plan = build_plan([result("a")], EligibilityPolicy(), "me@example.com", {})
    data = json.loads(plan.to_json())
    mutate(data)
    with pytest.raises(PlanError):
        ChangePlan.from_json(json.dumps(data))


def test_plan_rejects_invalid_json() -> None:
    with pytest.raises(PlanError):
        ChangePlan.from_json("{not json")
