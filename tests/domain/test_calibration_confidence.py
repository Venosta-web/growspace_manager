"""Calibration Confidence: a zone's stage, derived from its attempts (ADR-0064 item 6, #904)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.growspace_manager.domain.calibration_confidence import (
    CalibrationConfidence,
    ConfidenceStage,
    ZoneSetup,
    growspace_confidence,
    zone_confidence,
)
from custom_components.growspace_manager.domain.delivery_attempt import (
    AttemptOutcome,
    AttemptTrigger,
    DeliveryAttempt,
    MeterAbsence,
    MeterEvidence,
    ValveReadback,
)
from custom_components.growspace_manager.models import Growspace
from custom_components.growspace_manager.models.flow_meter import FlowMeter
from custom_components.growspace_manager.models.irrigation_zone import IrrigationZone

START = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)
ZONE = "default"
METER = "sensor.zone_total"
RATE = 10.0
SETUP = ZoneSetup(flow_rate_ml_per_sec=RATE, valves=frozenset(), meter=METER)


def _shot(
    index: int,
    ratio: float = 1.0,
    *,
    zone_id: str | None = ZONE,
    seconds: float = 60.0,
    rate: float = RATE,
    valves: tuple[str, ...] = (),
    meter: str | None = METER,
    abort: bool = False,
    interrupt: bool = False,
    absence: MeterAbsence | None = None,
) -> DeliveryAttempt:
    """The ``index``-th shot, an hour after the last, metered at ``ratio`` × its estimate.

    ``absence`` leaves it unmetered; ``meter=None`` leaves it with no meter at all.
    """
    on = START + timedelta(hours=index)
    attempt = (
        DeliveryAttempt.requested(
            attempt_id=f"shot-{index}",
            growspace_id="gs1",
            output="switch.pump",
            trigger=AttemptTrigger.SCHEDULE,
            planned_s=seconds,
            flow_rate_ml_per_sec=rate,
            requested_at=on - timedelta(seconds=2),
            zone_id=zone_id,
        )
        .commanded(on - timedelta(seconds=1))
        .confirmed_on(on, on.date())
    )
    if valves:
        attempt = replace(
            attempt,
            valves=tuple(
                ValveReadback(valve, on - timedelta(seconds=1), on) for valve in valves
            ),
        )
    if interrupt:
        return attempt.interrupted(on + timedelta(seconds=seconds))
    off = on + timedelta(seconds=seconds)
    attempt = attempt.closed(
        off_commanded_at=off, abort_cause="manual" if abort else None
    ).read_back_off(off + timedelta(seconds=1))
    if meter is None:
        return attempt
    evidence = MeterEvidence(
        meter,
        None if absence is MeterAbsence.UNAVAILABLE else "cumulative_total",
        None if absence is MeterAbsence.UNAVAILABLE else "L",
        absence,
    )
    if absence is not None:
        return attempt.metered(evidence, None)
    assert attempt.estimated_l is not None
    return attempt.metered(evidence, attempt.estimated_l * ratio)


def _confidence(
    attempts: list[DeliveryAttempt], setup: ZoneSetup = SETUP
) -> CalibrationConfidence:
    return zone_confidence(attempts, ZONE, setup)


# ── The stage edges ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("ratios", "stage"),
    [
        ([], ConfidenceStage.UNVERIFIED),
        ([1.0] * 4, ConfidenceStage.UNVERIFIED),
        ([2.0] * 4, ConfidenceStage.UNVERIFIED),
        ([1.0] * 5, ConfidenceStage.VERIFIED),
        ([1.15] * 5, ConfidenceStage.VERIFIED),
        ([0.85] * 5, ConfidenceStage.VERIFIED),
        ([1.16] * 5, ConfidenceStage.DISPUTED),
        ([0.84] * 5, ConfidenceStage.DISPUTED),
        ([1.4] * 10, ConfidenceStage.DISPUTED),
    ],
)
def test_the_stage_edges(ratios: list[float], stage: ConfidenceStage) -> None:
    """Five metered shots decide; within ±15 % of the estimate is Verified."""
    confidence = _confidence([_shot(i, ratio) for i, ratio in enumerate(ratios)])

    assert confidence.stage is stage
    assert confidence.evidence_count == len(ratios)


def test_a_zone_without_a_meter_is_unverified_whatever_its_attempts_say() -> None:
    """Actuator confirmation is the baseline every meter-less zone stays at."""
    confidence = _confidence(
        [_shot(i, meter=None) for i in range(10)],
        ZoneSetup(flow_rate_ml_per_sec=RATE, valves=frozenset(), meter=None),
    )

    assert confidence.stage is ConfidenceStage.UNVERIFIED
    assert confidence.evidence_count == 0
    assert confidence.median_ratio is None


def test_only_the_last_ten_metered_attempts_count() -> None:
    """Older evidence gives way to newer, so a fixed fault clears in ten shots."""
    attempts = [_shot(i, 2.0) for i in range(10)] + [
        _shot(10 + i, 1.0) for i in range(10)
    ]

    confidence = _confidence(attempts)

    assert confidence.evidence_count == 10
    assert confidence.stage is ConfidenceStage.VERIFIED


def test_attempts_are_read_newest_first_whatever_order_they_are_stored_in() -> None:
    attempts = [_shot(10 + i, 1.0) for i in range(10)] + [
        _shot(i, 2.0) for i in range(10)
    ]

    assert _confidence(attempts).stage is ConfidenceStage.VERIFIED


# ── What is evidence ───────────────────────────────────────────────────────


def test_completed_and_aborted_attempts_are_evidence_and_interrupted_ones_are_not() -> (
    None
):
    attempts = [_shot(i, 1.4) for i in range(3)] + [
        _shot(3, 1.4, abort=True),
        _shot(4, 1.4, abort=True),
        _shot(5, interrupt=True),
    ]

    confidence = _confidence(attempts)

    assert confidence.evidence_count == 5
    assert confidence.stage is ConfidenceStage.DISPUTED


def test_an_attempt_with_no_reading_is_not_evidence() -> None:
    """A stale or unavailable meter is absent evidence, never a guessed ratio."""
    attempts = [_shot(i, 1.4) for i in range(4)] + [
        _shot(4, absence=MeterAbsence.STALE),
        _shot(5, absence=MeterAbsence.UNAVAILABLE),
    ]

    confidence = _confidence(attempts)

    assert confidence.evidence_count == 4
    assert confidence.stage is ConfidenceStage.UNVERIFIED


def test_an_attempt_at_or_below_the_floor_is_not_evidence() -> None:
    """A 0.1 L estimate is line-fill and meter resolution, not a flow rate."""
    attempts = [_shot(i, 1.4) for i in range(4)] + [
        _shot(4, 3.0, seconds=10.0),  # exactly 0.1 L estimated
        _shot(5, 3.0, seconds=5.0),
    ]

    assert _confidence(attempts).evidence_count == 4


def test_another_zones_attempts_and_drains_are_not_this_zones_evidence() -> None:
    attempts = [_shot(i, 1.4) for i in range(4)] + [
        _shot(4, 1.4, zone_id="bench"),
        _shot(5, 1.4, zone_id=None),
    ]

    assert _confidence(attempts).evidence_count == 4


# ── The median ─────────────────────────────────────────────────────────────


def test_one_wild_reading_cannot_flip_a_verified_zone() -> None:
    """The median, not the mean, so a glitching meter is one vote among ten."""
    attempts = [_shot(i, 1.0) for i in range(9)] + [_shot(9, 40.0)]

    confidence = _confidence(attempts)

    assert confidence.stage is ConfidenceStage.VERIFIED
    assert confidence.median_ratio == pytest.approx(1.0)


def test_a_minority_of_good_readings_cannot_clear_a_disputed_zone() -> None:
    attempts = [_shot(i, 1.0) for i in range(4)] + [_shot(4 + i, 1.5) for i in range(6)]

    confidence = _confidence(attempts)

    assert confidence.stage is ConfidenceStage.DISPUTED
    assert confidence.median_ratio == pytest.approx(1.5)


def test_the_median_of_an_even_count_is_the_mean_of_the_middle_two() -> None:
    attempts = [_shot(i, ratio) for i, ratio in enumerate([1.0, 1.2, 1.4, 1.6])]

    assert _confidence(attempts).median_ratio == pytest.approx(1.3)


# ── Resets ─────────────────────────────────────────────────────────────────


def test_a_flow_rate_change_resets_the_evidence() -> None:
    """Shots delivered at the old rate say nothing about the new one."""
    attempts = [_shot(i, 1.4, rate=7.0) for i in range(10)] + [
        _shot(10 + i, 1.0) for i in range(3)
    ]

    confidence = _confidence(attempts)

    assert confidence.evidence_count == 3
    assert confidence.stage is ConfidenceStage.UNVERIFIED


def test_a_reset_with_no_attempt_since_leaves_no_evidence() -> None:
    attempts = [_shot(i, 1.4, rate=7.0) for i in range(10)]

    assert _confidence(attempts).evidence_count == 0


def test_a_valve_change_resets_the_evidence() -> None:
    setup = ZoneSetup(
        flow_rate_ml_per_sec=RATE,
        valves=frozenset({"switch.valve_a", "switch.valve_b"}),
        meter=METER,
    )
    attempts = [_shot(i, 1.4, valves=("switch.valve_a",)) for i in range(10)] + [
        _shot(10 + i, 1.4, valves=("switch.valve_b", "switch.valve_a"))
        for i in range(2)
    ]

    assert _confidence(attempts, setup).evidence_count == 2


def test_a_meter_change_resets_the_evidence() -> None:
    attempts = [_shot(i, 1.4, meter="sensor.old_meter") for i in range(10)] + [
        _shot(10, 1.0)
    ]

    assert _confidence(attempts).evidence_count == 1


def test_a_change_older_than_the_last_one_reached_back_to_counts_only_once() -> None:
    """The reset is the newest change: a rate set back does not revive older shots."""
    attempts = (
        [_shot(i, 1.4) for i in range(10)]
        + [_shot(10, 1.4, rate=7.0)]
        + [_shot(11 + i, 1.0) for i in range(2)]
    )

    assert _confidence(attempts).evidence_count == 2


def test_a_shot_no_meter_read_marks_a_meter_change() -> None:
    """Shots delivered with no meter end the evidence: a removed meter put back starts afresh.

    A restart during a Metering Window's tail leaves the same mark and so costs
    the zone its evidence too. That is the cautious side: the zone is
    Unverified, the baseline, until its meter has read five shots again.
    """
    attempts = (
        [_shot(i, 1.4) for i in range(10)]
        + [_shot(10 + i, meter=None) for i in range(3)]
        + [_shot(13 + i, 1.0) for i in range(2)]
    )

    assert _confidence(attempts).evidence_count == 2


def test_a_shot_that_never_opened_is_not_a_change() -> None:
    """An abort before the supply confirmed ON delivered nothing under any setup.

    It may hold only the valves that had opened by then, or none, which must
    not read as a valve change.
    """
    stopped = (
        DeliveryAttempt.requested(
            attempt_id="stopped",
            growspace_id="gs1",
            output="switch.pump",
            trigger=AttemptTrigger.SCHEDULE,
            planned_s=60.0,
            flow_rate_ml_per_sec=RATE,
            requested_at=START + timedelta(hours=10),
            zone_id=ZONE,
        )
        .commanded(START + timedelta(hours=10, seconds=1))
        .unconfirmed(
            off_commanded_at=START + timedelta(hours=10, seconds=2),
            abort_cause="emergency_stop",
        )
    )
    setup = ZoneSetup(
        flow_rate_ml_per_sec=RATE, valves=frozenset({"switch.valve_a"}), meter=METER
    )
    attempts = [_shot(i, 1.0, valves=("switch.valve_a",)) for i in range(6)]

    confidence = _confidence([*attempts, stopped], setup)

    assert stopped.outcome is AttemptOutcome.ABORTED
    assert confidence.evidence_count == 6
    assert confidence.stage is ConfidenceStage.VERIFIED


def test_an_unmetered_shot_still_marks_a_reset() -> None:
    """A delivered shot at the new rate is the reset, metered or not."""
    attempts = [_shot(i, 1.4, rate=7.0) for i in range(10)] + [
        _shot(10, absence=MeterAbsence.STALE)
    ]

    assert _confidence(attempts).evidence_count == 0


# ── The zone's setup, and the view ─────────────────────────────────────────


def test_a_zone_meter_is_the_zones_instrument_over_a_supply_meter() -> None:
    zone = IrrigationZone(id="bench", pump_flow_rate_ml_per_sec=12.0, valves=["v1"])
    meters = [FlowMeter("sensor.supply", "supply"), FlowMeter("sensor.bench", "bench")]

    assert ZoneSetup.of_zone(zone, meters) == ZoneSetup(
        flow_rate_ml_per_sec=12.0, valves=frozenset({"v1"}), meter="sensor.bench"
    )


def test_a_supply_meter_judges_a_zone_without_its_own() -> None:
    zone = IrrigationZone(id="bench")

    assert ZoneSetup.of_zone(zone, [FlowMeter("sensor.supply", "supply")]).meter == (
        "sensor.supply"
    )


def test_a_zone_no_meter_sees_has_no_instrument() -> None:
    zone = IrrigationZone(id="bench")

    assert ZoneSetup.of_zone(zone, [FlowMeter("sensor.other", "other")]).meter is None


def test_every_zone_of_a_growspace_in_order() -> None:
    growspace = Growspace(id="gs1", name="Tent")
    growspace.irrigation_zones = [
        IrrigationZone(id=ZONE, pump_flow_rate_ml_per_sec=RATE),
        IrrigationZone(id="bench", pump_flow_rate_ml_per_sec=RATE),
    ]
    growspace.environment_config.flow_meters = [FlowMeter(METER, ZONE)]

    confidences = growspace_confidence(growspace, [_shot(i, 1.4) for i in range(5)])

    assert [(c.zone_id, c.stage) for c in confidences] == [
        (ZONE, ConfidenceStage.DISPUTED),
        ("bench", ConfidenceStage.UNVERIFIED),
    ]


def test_the_view() -> None:
    confidence = _confidence([_shot(i, ratio) for i, ratio in enumerate([1.4] * 5)])

    assert confidence.view() == {
        "zone_id": ZONE,
        "stage": "disputed",
        "evidence_count": 5,
        "median_ratio": 1.4,
        "meter": METER,
    }


def test_the_view_of_a_zone_with_no_evidence() -> None:
    confidence = _confidence([], ZoneSetup(RATE, frozenset(), None))

    assert confidence.view() == {
        "zone_id": ZONE,
        "stage": "unverified",
        "evidence_count": 0,
        "median_ratio": None,
        "meter": None,
    }
