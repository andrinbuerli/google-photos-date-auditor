"""Decide which proposed corrections are safe to apply and build the change plan.

Detection (``comparator``) and the decision to act are deliberately separate: every mismatch with
a well-defined proposal appears in the plan, but only entries marked ``eligible`` are ever applied.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from google_photos_date_auditor.models import AuditResult, CaptureTime, Category, Confidence

PLAN_FORMAT = "google-photos-date-auditor/change-plan"
PLAN_VERSION = 1


class PlanError(ValueError):
    """A change plan file is malformed or inconsistent."""


@dataclass(frozen=True, slots=True)
class EligibilityPolicy:
    """Opt-ins that widen which proposals may be applied automatically.

    WhatsApp proposals need no opt-in of their own: the comparator lowers them to LOW confidence
    when Google's date is before the filename date (Google may hold the real capture date), and
    a photo cannot be received before it was taken, so a later Google date is certainly wrong.

    Attributes:
        include_uncertain: Allow LOW-confidence proposals.
    """

    include_uncertain: bool = False


def decide_eligibility(result: AuditResult, policy: EligibilityPolicy) -> tuple[bool, str | None]:
    """Decide whether a proposed correction may be applied automatically.

    Returns:
        ``(True, None)`` if eligible, else ``(False, reason)``.
    """
    if result.proposed is None:
        return False, "no correction proposed"
    if result.google_time is None:
        return False, "original capture time unknown"
    if not result.dedup_key:
        return False, "Google Photos returned no dedup key, which the update endpoint requires"
    if not result.is_owned:
        return False, "item is not owned by this account (shared or partner media)"
    if result.confidence is not Confidence.HIGH and result.confidence is not Confidence.MEDIUM:
        if not policy.include_uncertain:
            if result.is_whatsapp:
                return False, (
                    "Google's date is earlier than the WhatsApp date and may be the real capture "
                    "date; pass --include-uncertain to allow"
                )
            return False, "low-confidence convention; pass --include-uncertain to allow"
    return True, None


@dataclass(frozen=True, slots=True)
class ChangeEntry:
    """One proposed correction.

    Attributes:
        media_key: Item identifier.
        dedup_key: Identifier the update endpoint needs.
        filename: Item filename.
        url: Google Photos web link.
        original: Capture time observed during the audit; the apply step refuses to write if the
            remote value no longer equals this.
        proposed: Capture time to write.
        difference_seconds: Original minus proposed, in seconds.
        category: Mismatch category.
        convention: Filename convention that produced the proposal.
        confidence: Convention confidence.
        reason: Why the correction is proposed.
        eligible: Whether it may be applied automatically.
        ineligible_reason: Why not, when ``eligible`` is false.
        is_whatsapp: Whether the filename is a WhatsApp name.
    """

    media_key: str
    dedup_key: str
    filename: str
    url: str
    original: CaptureTime
    proposed: CaptureTime
    difference_seconds: float
    category: Category
    convention: str
    confidence: Confidence
    reason: str
    eligible: bool
    ineligible_reason: str | None
    is_whatsapp: bool

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable form."""
        return {
            "media_key": self.media_key,
            "dedup_key": self.dedup_key,
            "filename": self.filename,
            "url": self.url,
            "original": self.original.to_dict(),
            "proposed": self.proposed.to_dict(),
            "difference_seconds": round(self.difference_seconds, 3),
            "category": self.category.value,
            "convention": self.convention,
            "confidence": self.confidence.value,
            "reason": self.reason,
            "eligible": self.eligible,
            "ineligible_reason": self.ineligible_reason,
            "is_whatsapp": self.is_whatsapp,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChangeEntry:
        """Parse :meth:`to_dict` output.

        Raises:
            PlanError: If a field is missing or has the wrong type.
        """
        try:
            entry = cls(
                media_key=_str(data, "media_key"),
                dedup_key=_str(data, "dedup_key"),
                filename=_str(data, "filename"),
                url=_str(data, "url"),
                original=CaptureTime.from_dict(_dict(data, "original")),
                proposed=CaptureTime.from_dict(_dict(data, "proposed")),
                difference_seconds=float(data["difference_seconds"]),
                category=Category(data["category"]),
                convention=_str(data, "convention"),
                confidence=Confidence(data["confidence"]),
                reason=_str(data, "reason"),
                eligible=_bool(data, "eligible"),
                ineligible_reason=data.get("ineligible_reason"),
                is_whatsapp=_bool(data, "is_whatsapp"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, PlanError):
                raise
            raise PlanError(f"invalid plan entry {data.get('media_key')!r}: {exc}") from exc
        return entry


def _str(data: dict[str, Any], key: str) -> str:
    value = data[key]
    if not isinstance(value, str) or not value:
        raise PlanError(f"field {key!r} must be a non-empty string")
    return value


def _bool(data: dict[str, Any], key: str) -> bool:
    value = data[key]
    if not isinstance(value, bool):
        raise PlanError(f"field {key!r} must be true or false")
    return value


def _dict(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data[key]
    if not isinstance(value, dict):
        raise PlanError(f"field {key!r} must be an object")
    return value


@dataclass(frozen=True, slots=True)
class ChangePlan:
    """A deterministic, reviewable list of proposed corrections.

    Attributes:
        account: Google account the audit ran against; apply refuses other accounts.
        settings: Settings the audit used (timezone, tolerance, policy), for the record.
        entries: Corrections sorted by ``media_key``.
    """

    account: str
    settings: dict[str, Any]
    entries: tuple[ChangeEntry, ...] = field(default_factory=tuple)

    def eligible_entries(self) -> tuple[ChangeEntry, ...]:
        """Entries marked eligible, in plan order."""
        return tuple(entry for entry in self.entries if entry.eligible)

    def to_json(self) -> str:
        """Deterministic JSON text: identical inputs produce identical bytes."""
        payload = {
            "format": PLAN_FORMAT,
            "version": PLAN_VERSION,
            "account": self.account,
            "settings": self.settings,
            "entries": [entry.to_dict() for entry in self.entries],
        }
        return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    @classmethod
    def from_json(cls, text: str) -> ChangePlan:
        """Parse and validate a plan.

        Raises:
            PlanError: On invalid JSON, wrong format/version, bad entries or duplicate media keys.
        """
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PlanError(f"change plan is not valid JSON: {exc}") from exc
        if not isinstance(data, dict) or data.get("format") != PLAN_FORMAT:
            raise PlanError("not a google-photos-date-auditor change plan")
        if data.get("version") != PLAN_VERSION:
            raise PlanError(f"unsupported change plan version {data.get('version')!r}")
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, list):
            raise PlanError("change plan 'entries' must be a list")
        entries = tuple(ChangeEntry.from_dict(item) for item in raw_entries)
        keys = [entry.media_key for entry in entries]
        if len(set(keys)) != len(keys):
            raise PlanError("change plan lists the same media key more than once")
        account = data.get("account")
        if not isinstance(account, str):
            raise PlanError("change plan 'account' must be a string")
        settings = data.get("settings")
        if not isinstance(settings, dict):
            raise PlanError("change plan 'settings' must be an object")
        return cls(account=account, settings=settings, entries=entries)


def build_plan(
    results: Iterable[AuditResult],
    policy: EligibilityPolicy,
    account: str,
    settings: dict[str, Any],
) -> ChangePlan:
    """Build a plan from audit results; results without a proposal are skipped.

    Args:
        results: Audit results in any order.
        policy: Eligibility opt-ins.
        account: Account identity the results belong to.
        settings: Settings to record in the plan.
    """
    entries = []
    for result in results:
        if result.proposed is None or result.google_time is None:
            continue
        eligible, why_not = decide_eligibility(result, policy)
        entries.append(
            ChangeEntry(
                media_key=result.media_key,
                dedup_key=result.dedup_key or "",
                filename=result.filename or "",
                url=result.url,
                original=result.google_time,
                proposed=result.proposed,
                difference_seconds=(result.google_time.timestamp_ms - result.proposed.timestamp_ms)
                / 1000,
                category=result.category,
                convention=result.convention or "",
                confidence=result.confidence or Confidence.LOW,
                reason=result.explanation,
                eligible=eligible,
                ineligible_reason=why_not,
                is_whatsapp=result.is_whatsapp,
            )
        )
    entries.sort(key=lambda entry: entry.media_key)
    return ChangePlan(account=account, settings=dict(settings), entries=tuple(entries))
