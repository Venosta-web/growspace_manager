"""Calibration Confidence: how far a zone's estimated volumes can be believed.

A zone's estimated litres are its measured ON time × its configured flow rate.
A flow meter that sees the zone's shots can check that rate, and
[[Calibration Confidence]] is the verdict (ADR-0064 item 6):

- **Evidence** is ``metered_l / estimated_l`` over the zone's last ten metered
  shots that closed ``completed`` or ``aborted`` with an estimate above the
  0.1 L floor, since the last reset.
- **Verified** is at least five of them with a median within ±15 % of 1;
  **Disputed** is at least five with the median outside it; anything else is
  **Unverified**, the actuator-confirmed baseline every zone without a meter
  stays at. The median, so that one bad reading cannot flip the stage.

**Nothing is stored.** The stage is read off the Delivery Attempt store, so it
decays as the attempts age out of it — and so is the **reset**. Every attempt
records the flow rate it was sized at, the valves it opened and the meter that
read it. The zone's evidence runs back from its newest delivered shot until the
first one delivered under a different flow rate, valve set or meter: that shot
is the last change, and nothing before it counts. Only shots whose supply
confirmed ON were delivered under any setup; one stopped before that may hold
only the valves that had opened, so it is no change. A shot with no meter
recorded was delivered with none, so a meter removed and put back starts
afresh. A restart during a Metering Window's tail leaves the same mark, and
costs the zone its evidence as well: the cautious side, since the zone is then
Unverified, the baseline, until its meter has read enough shots again.

A change undone before any shot was delivered under it leaves no mark, and the
evidence from before it stands: nothing was delivered that it could disagree
with.

**The tank never moves a stage.** Only metered attempts are read here. The tank
cannot attribute to a zone once there are two, and it counts leaks, draws and
evaporation; its evidence goes to the Tank–Pump Disagreement instead.

Everything here is arithmetic over attempts and configuration. It reads no
sensor and touches no ``hass``.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import statistics
from typing import TYPE_CHECKING, Any

from .delivery_attempt import (
    SHORT_OVER_FLOOR_L,
    SHORT_OVER_TOLERANCE,
    AttemptOutcome,
    DeliveryAttempt,
)
from .metering_window import attempt_meters

if TYPE_CHECKING:
    from ..models import Growspace
    from ..models.flow_meter import FlowMeter
    from ..models.irrigation_zone import IrrigationZone

#: How many of the newest metered shots are the evidence.
EVIDENCE_WINDOW = 10
#: How many it takes before the meter's word is taken either way.
EVIDENCE_MINIMUM = 5
#: How far the median may sit from 1 and still be Verified. The attempt
#: tolerance, so a zone is Verified exactly when its typical shot is within.
RATIO_TOLERANCE = SHORT_OVER_TOLERANCE

_EVIDENCE_OUTCOMES = frozenset({AttemptOutcome.COMPLETED, AttemptOutcome.ABORTED})


class ConfidenceStage(StrEnum):
    """How far a zone's estimated volumes can be believed."""

    VERIFIED = "verified"
    DISPUTED = "disputed"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, slots=True)
class ZoneSetup:
    """What a zone's evidence is only valid for: a change to any of it resets it.

    ``meter`` is the instrument that gives the zone's shots their
    ``metered_l`` — its own meter, else the supply's — or ``None``.
    """

    flow_rate_ml_per_sec: float
    valves: frozenset[str]
    meter: str | None

    @classmethod
    def of_zone(cls, zone: IrrigationZone, meters: Iterable[FlowMeter]) -> ZoneSetup:
        """Return the zone's setup as it is configured now."""
        meter, _ = attempt_meters(meters, zone.id)
        return cls(
            flow_rate_ml_per_sec=zone.pump_flow_rate_ml_per_sec,
            valves=frozenset(zone.valves),
            meter=meter.entity_id if meter is not None else None,
        )

    def delivered(self, attempt: DeliveryAttempt) -> bool:
        """Whether ``attempt`` was delivered under this setup."""
        meter = attempt.meter.entity_id if attempt.meter is not None else None
        return (
            attempt.flow_rate_ml_per_sec == self.flow_rate_ml_per_sec
            and frozenset(valve.output for valve in attempt.valves) == self.valves
            and meter == self.meter
        )


@dataclass(frozen=True, slots=True)
class CalibrationConfidence:
    """One zone's stage, and the ratios that decided it, newest first."""

    zone_id: str
    stage: ConfidenceStage
    ratios: tuple[float, ...]
    meter: str | None

    @property
    def evidence_count(self) -> int:
        """How many metered shots the stage was judged on."""
        return len(self.ratios)

    @property
    def median_ratio(self) -> float | None:
        """The median of ``metered_l / estimated_l``, or ``None`` with no evidence."""
        return statistics.median(self.ratios) if self.ratios else None

    def view(self) -> dict[str, Any]:
        """Return the zone's entry in the ``calibration`` block's ``zones``."""
        median = self.median_ratio
        return {
            "zone_id": self.zone_id,
            "stage": self.stage.value,
            "evidence_count": self.evidence_count,
            "median_ratio": round(median, 3) if median is not None else None,
            "meter": self.meter,
        }


def _delivered_at(attempt: DeliveryAttempt) -> datetime:
    return attempt.on_confirmed_at or attempt.requested_at


def zone_confidence(
    attempts: Iterable[DeliveryAttempt], zone_id: str, setup: ZoneSetup
) -> CalibrationConfidence:
    """Judge one zone from the attempts in the store and its setup now."""
    delivered = sorted(
        (
            attempt
            for attempt in attempts
            if attempt.zone_id == zone_id
            and attempt.outcome in _EVIDENCE_OUTCOMES
            and attempt.is_actuated
        ),
        key=_delivered_at,
        reverse=True,
    )
    ratios: list[float] = []
    if setup.meter is not None:
        for attempt in delivered:
            if not setup.delivered(attempt):
                break
            if (
                attempt.metered_l is not None
                and attempt.estimated_l is not None
                and attempt.estimated_l > SHORT_OVER_FLOOR_L
            ):
                ratios.append(attempt.metered_l / attempt.estimated_l)
                if len(ratios) == EVIDENCE_WINDOW:
                    break
    return CalibrationConfidence(
        zone_id=zone_id,
        stage=_stage(ratios),
        ratios=tuple(ratios),
        meter=setup.meter,
    )


def _stage(ratios: Sequence[float]) -> ConfidenceStage:
    if len(ratios) < EVIDENCE_MINIMUM:
        return ConfidenceStage.UNVERIFIED
    if abs(statistics.median(ratios) - 1.0) <= RATIO_TOLERANCE:
        return ConfidenceStage.VERIFIED
    return ConfidenceStage.DISPUTED


def growspace_confidence(
    growspace: Growspace, attempts: Iterable[DeliveryAttempt]
) -> list[CalibrationConfidence]:
    """Judge every zone of ``growspace``, in its zones' order."""
    attempts = tuple(attempts)
    meters = growspace.environment_config.flow_meters
    return [
        zone_confidence(attempts, zone.id, ZoneSetup.of_zone(zone, meters))
        for zone in growspace.irrigation_zones
    ]


def calibration_zones_view(
    growspace: Growspace, attempts: Iterable[DeliveryAttempt]
) -> list[dict[str, Any]]:
    """Return the ``calibration`` block's ``zones``: every zone's stage, in order."""
    return [
        confidence.view() for confidence in growspace_confidence(growspace, attempts)
    ]
