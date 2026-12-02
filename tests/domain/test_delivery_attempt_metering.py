"""Metered evidence on a Delivery Attempt, and the cap raise (ADR-0055 item 8, ADR-0064)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from custom_components.growspace_manager.domain.delivery_attempt import (
    AttemptTrigger,
    DeliveryAttempt,
    MeterAbsence,
    MeterEvidence,
    TriggerEvidence,
    dispensed_volume,
)

ON = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)
TODAY = date(2026, 11, 28)
ZONE_METER = MeterEvidence("sensor.zone_total", "cumulative_total", "L")
SUPPLY_METER = MeterEvidence("sensor.supply_rate", "rate", "L/min")


def _actuated(**overrides: Any) -> DeliveryAttempt:
    """A 60 s shot at 10 ml/s planned, so it is charged 0.6 L at confirm-ON."""
    fields: dict[str, Any] = {
        "attempt_id": "a1",
        "growspace_id": "gs1",
        "output": "switch.pump",
        "trigger": AttemptTrigger.SCHEDULE,
        "trigger_evidence": TriggerEvidence(slot="09:00:00"),
        "planned_s": 60,
        "flow_rate_ml_per_sec": 10.0,
        "requested_at": ON - timedelta(seconds=3),
    }
    fields.update(overrides)
    return (
        DeliveryAttempt.requested(**fields)
        .commanded(ON - timedelta(seconds=2))
        .confirmed_on(ON, TODAY)
    )


def _completed(**overrides: Any) -> DeliveryAttempt:
    return (
        _actuated(**overrides)
        .closed(off_commanded_at=ON + timedelta(seconds=60))
        .read_back_off(ON + timedelta(seconds=61))
    )


class TestMetered:
    def test_a_reading_is_metered_evidence(self) -> None:
        attempt = _completed().metered(ZONE_METER, 0.62)

        assert attempt.metered_l == 0.62
        assert attempt.meter == ZONE_METER
        assert attempt.evidence == "metered"
        assert attempt.departure == "within"

    def test_short_and_over_are_judged_against_the_estimate(self) -> None:
        assert _completed().metered(ZONE_METER, 0.45).departure == "short"
        assert _completed().metered(ZONE_METER, 0.75).departure == "over"

    def test_an_absent_reading_leaves_the_attempt_estimated(self) -> None:
        stale = MeterEvidence(
            "sensor.zone_total", "cumulative_total", "L", absence=MeterAbsence.STALE
        )

        attempt = _completed().metered(stale, None)

        assert attempt.metered_l is None
        assert attempt.meter == stale
        assert attempt.evidence == "estimated"
        assert attempt.departure is None
        assert attempt.charged_l == pytest.approx(0.6)

    def test_the_supply_reading_is_kept_beside_the_zone_meters(self) -> None:
        attempt = _completed().metered(
            ZONE_METER, 0.6, supply_meter=SUPPLY_METER, supply_metered_l=0.7
        )

        assert attempt.metered_l == 0.6
        assert attempt.supply_metered_l == 0.7
        assert attempt.supply_meter == SUPPLY_METER

    def test_an_aborted_shot_is_metered_too(self) -> None:
        aborted = (
            _actuated()
            .closed(off_commanded_at=ON + timedelta(seconds=20), abort_cause="cancel")
            .read_back_off(ON + timedelta(seconds=21))
        )

        assert aborted.metered(ZONE_METER, 0.2).departure == "within"


class TestCapRaise:
    def test_a_meter_raises_the_charge_to_what_it_read(self) -> None:
        attempt = _completed().metered(ZONE_METER, 2.5)

        assert attempt.charged_l == 2.5
        assert dispensed_volume([attempt], TODAY).liters == 2.5

    def test_the_raise_is_unbounded(self) -> None:
        assert _completed().metered(ZONE_METER, 600.0).charged_l == 600.0

    def test_a_meter_never_lowers_the_charge(self) -> None:
        attempt = _completed().metered(ZONE_METER, 0.1)

        assert attempt.charged_l == pytest.approx(0.6)

    def test_the_supply_reading_does_not_raise_the_charge(self) -> None:
        attempt = _completed().metered(
            ZONE_METER, 0.6, supply_meter=SUPPLY_METER, supply_metered_l=5.0
        )

        assert attempt.charged_l == pytest.approx(0.6)


class TestRefusals:
    @pytest.mark.parametrize(
        "attempt",
        [
            pytest.param(_actuated(), id="still open"),
            pytest.param(
                _actuated().interrupted(ON + timedelta(minutes=5)), id="interrupted"
            ),
            pytest.param(
                DeliveryAttempt.requested(
                    attempt_id="d1",
                    growspace_id="gs1",
                    output="switch.drain",
                    trigger=AttemptTrigger.DRAIN,
                    planned_s=30,
                    flow_rate_ml_per_sec=None,
                    requested_at=ON,
                )
                .commanded(ON)
                .confirmed_on(ON, TODAY)
                .closed(off_commanded_at=ON + timedelta(seconds=30)),
                id="drain",
            ),
            pytest.param(
                DeliveryAttempt.requested(
                    attempt_id="n1",
                    growspace_id="gs1",
                    output="switch.pump",
                    trigger=AttemptTrigger.SCHEDULE,
                    planned_s=30,
                    flow_rate_ml_per_sec=10,
                    requested_at=ON,
                )
                .commanded(ON)
                .unconfirmed(off_commanded_at=ON, reason="on_unconfirmed"),
                id="not delivered",
            ),
        ],
    )
    def test_only_a_delivered_shot_is_metered(self, attempt: DeliveryAttempt) -> None:
        with pytest.raises(ValueError, match="delivered shot"):
            attempt.metered(ZONE_METER, 0.6)

    def test_an_attempt_is_metered_once(self) -> None:
        with pytest.raises(ValueError, match="once"):
            _completed().metered(ZONE_METER, 0.6).metered(ZONE_METER, 0.6)

    @pytest.mark.parametrize(
        ("meter", "liters"),
        [
            (ZONE_METER, None),
            (
                MeterEvidence(
                    "sensor.zone_total",
                    "cumulative_total",
                    "L",
                    absence=MeterAbsence.STALE,
                ),
                0.6,
            ),
            (ZONE_METER, -0.1),
            (ZONE_METER, float("nan")),
        ],
    )
    def test_litres_and_an_absence_exclude_each_other(
        self, meter: MeterEvidence, liters: float | None
    ) -> None:
        with pytest.raises(ValueError, match="litres or an absence"):
            _completed().metered(meter, liters)

    def test_the_supply_reading_follows_the_same_rule(self) -> None:
        with pytest.raises(ValueError, match="litres or an absence"):
            _completed().metered(
                ZONE_METER, 0.6, supply_meter=SUPPLY_METER, supply_metered_l=None
            )

    def test_supply_litres_need_a_supply_meter(self) -> None:
        with pytest.raises(ValueError, match="supply meter"):
            _completed().metered(ZONE_METER, 0.6, supply_metered_l=0.7)

    @pytest.mark.parametrize(
        "fields",
        [
            {
                "entity_id": "switch.pump",
                "kind": "rate",
                "unit": "L/min",
                "absence": None,
            },
            {"entity_id": "sensor.m", "kind": "pulses", "unit": "L", "absence": None},
            {"entity_id": "sensor.m", "kind": "rate", "unit": "", "absence": None},
            {"entity_id": "sensor.m", "kind": None, "unit": "L", "absence": None},
            {
                "entity_id": "sensor.m",
                "kind": "rate",
                "unit": "L/min",
                "absence": "gone",
            },
            {"entity_id": "sensor.m", "kind": "rate", "unit": "L/min"},
        ],
    )
    def test_meter_evidence_is_whole(self, fields: dict[str, Any]) -> None:
        with pytest.raises(ValueError, match="meter evidence"):
            MeterEvidence.from_dict(fields)

    def test_an_unclassified_meter_is_only_ever_unavailable(self) -> None:
        unclassified = MeterEvidence(
            "sensor.m", None, None, absence=MeterAbsence.UNAVAILABLE
        )

        assert MeterEvidence.from_dict(unclassified.as_dict()) == unclassified
        with pytest.raises(ValueError, match="meter evidence"):
            MeterEvidence("sensor.m", None, None, absence=MeterAbsence.STALE)
        with pytest.raises(ValueError, match="meter evidence"):
            MeterEvidence("sensor.m", None, None)


class TestWireForm:
    def test_a_metered_attempt_round_trips(self) -> None:
        attempt = _completed().metered(
            ZONE_METER, 2.5, supply_meter=SUPPLY_METER, supply_metered_l=2.7
        )

        wire = attempt.as_dict()

        assert wire["metered_l"] == 2.5
        assert wire["supply_metered_l"] == 2.7
        assert wire["meter"] == {
            "entity_id": "sensor.zone_total",
            "kind": "cumulative_total",
            "unit": "L",
            "absence": None,
        }
        assert wire["supply_meter"]["entity_id"] == "sensor.supply_rate"
        assert wire["evidence"] == "metered"
        assert wire["departure"] == "over"
        assert wire["charged_l"] == 2.5
        assert DeliveryAttempt.from_dict(wire) == attempt

    def test_an_absent_reading_round_trips(self) -> None:
        unavailable = MeterEvidence(
            "sensor.zone_total",
            "cumulative_total",
            "L",
            absence=MeterAbsence.UNAVAILABLE,
        )
        attempt = _completed().metered(unavailable, None)

        wire = attempt.as_dict()

        assert wire["metered_l"] is None
        assert wire["meter"]["absence"] == "meter_unavailable"
        assert wire["evidence"] == "estimated"
        assert wire["departure"] is None
        assert DeliveryAttempt.from_dict(wire) == attempt

    def test_an_unmetered_attempt_carries_null_metering(self) -> None:
        wire = _completed().as_dict()

        assert wire["metered_l"] is None
        assert wire["supply_metered_l"] is None
        assert wire["meter"] is None
        assert wire["supply_meter"] is None
        assert wire["departure"] is None

    def test_a_row_written_before_metering_still_reads(self) -> None:
        wire = _completed().as_dict()
        for key in (
            "metered_l",
            "supply_metered_l",
            "meter",
            "supply_meter",
            "departure",
        ):
            del wire[key]

        assert DeliveryAttempt.from_dict(wire) == _completed()

    @pytest.mark.parametrize(
        "edit",
        [
            pytest.param({"metered_l": 1.0}, id="litres without a meter"),
            pytest.param({"supply_metered_l": 1.0}, id="supply litres without a meter"),
            pytest.param({"metered_l": "1.0"}, id="litres not a number"),
            pytest.param({"meter": "sensor.zone_total"}, id="meter not an object"),
            pytest.param(
                {"meter": ZONE_METER.as_dict()}, id="a meter without its litres"
            ),
            pytest.param(
                {
                    "meter": ZONE_METER.as_dict(),
                    "metered_l": 0.7,
                    "supply_meter": SUPPLY_METER.as_dict(),
                },
                id="a supply meter without its litres",
            ),
            pytest.param(
                {
                    "supply_meter": SUPPLY_METER.as_dict(),
                    "supply_metered_l": 0.7,
                },
                id="a supply meter without the attempt's own",
            ),
            pytest.param(
                {"meter": ZONE_METER.as_dict(), "metered_l": 9.0},
                id="charged less than metered",
            ),
        ],
    )
    def test_a_record_that_disagrees_with_itself_is_refused(
        self, edit: dict[str, Any]
    ) -> None:
        wire = {**_completed().as_dict(), **edit}

        with pytest.raises((TypeError, ValueError)):
            DeliveryAttempt.from_dict(wire)

    def test_metering_on_an_open_attempt_is_refused(self) -> None:
        wire = {
            **_actuated().as_dict(),
            "meter": ZONE_METER.as_dict(),
            "metered_l": 0.6,
        }

        with pytest.raises(ValueError, match="delivered shot"):
            DeliveryAttempt.from_dict(wire)
