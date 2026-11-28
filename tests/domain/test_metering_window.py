"""The Metering Window and the litres a flow meter reads in it (ADR-0064 items 3-4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.growspace_manager.domain.flow_meter import FlowMeterMetadata
from custom_components.growspace_manager.domain.metering_window import (
    METERING_TAIL,
    MeterAbsence,
    MeteringWindow,
    MeterReading,
    MeterVerdict,
    attempt_meters,
    departure,
    metered_liters,
)
from custom_components.growspace_manager.models.flow_meter import FlowMeter

ON = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)
OFF = ON + timedelta(seconds=60)
CUMULATIVE_L = FlowMeterMetadata("cumulative_total", "L")
RATE_L_MIN = FlowMeterMetadata("rate", "L/min")


def _at(seconds: float) -> datetime:
    return ON + timedelta(seconds=seconds)


def _window(next_on_commanded_at: datetime | None = None) -> MeteringWindow:
    return MeteringWindow.of(
        on_confirmed_at=ON,
        off_confirmed_at=OFF,
        next_on_commanded_at=next_on_commanded_at,
    )


def _r(seconds: float, value: float | None) -> MeterReading:
    return MeterReading(_at(seconds), value)


class TestWindow:
    def test_it_runs_from_on_confirmed_to_off_read_back_plus_the_tail(self) -> None:
        window = _window()

        assert window.starts_at == ON
        assert window.off_read_at == OFF
        assert window.ends_at == OFF + METERING_TAIL
        assert timedelta(seconds=60) == METERING_TAIL

    def test_the_next_attempts_on_command_cuts_the_tail_short(self) -> None:
        assert _window(OFF + timedelta(seconds=12)).ends_at == OFF + timedelta(
            seconds=12
        )

    def test_a_later_on_command_leaves_the_whole_tail(self) -> None:
        assert _window(OFF + timedelta(minutes=5)).ends_at == OFF + METERING_TAIL

    def test_the_cut_never_falls_before_off_was_read_back(self) -> None:
        assert _window(OFF - timedelta(seconds=1)).ends_at == OFF

    def test_a_window_without_off_read_back_has_no_end(self) -> None:
        window = MeteringWindow.of(on_confirmed_at=ON, off_confirmed_at=None)

        assert window.off_read_at is None
        assert window.ends_at is None


class TestCumulative:
    def test_it_sums_deltas_from_the_last_reading_before_the_window(self) -> None:
        readings = [_r(-600, 90.0), _r(-30, 100.0), _r(20, 100.4), _r(70, 101.0)]

        verdict = metered_liters(CUMULATIVE_L, readings, _window())

        assert verdict.liters == pytest.approx(1.0)
        assert verdict.absence is None

    def test_a_decrease_is_a_reset_that_counts_from_zero(self) -> None:
        readings = [_r(-30, 100.0), _r(20, 100.5), _r(40, 0.3), _r(70, 0.6)]

        verdict = metered_liters(CUMULATIVE_L, readings, _window())

        assert verdict.liters == pytest.approx(0.5 + 0.3 + 0.3)

    def test_the_unit_is_converted_to_litres(self) -> None:
        gallons = FlowMeterMetadata("cumulative_total", "gal")
        readings = [_r(-30, 10.0), _r(65, 11.0)]

        verdict = metered_liters(gallons, readings, _window())

        assert verdict.liters == pytest.approx(3.785411784)

    def test_readings_after_the_window_are_not_counted(self) -> None:
        readings = [_r(-30, 100.0), _r(65, 101.0), _r(60 + 61, 105.0)]

        assert metered_liters(CUMULATIVE_L, readings, _window()).liters == (
            pytest.approx(1.0)
        )

    def test_a_reading_cut_off_by_the_next_on_command_is_not_counted(self) -> None:
        readings = [_r(-30, 100.0), _r(65, 101.0), _r(75, 102.0)]
        window = _window(OFF + timedelta(seconds=10))

        assert metered_liters(CUMULATIVE_L, readings, window).liters == (
            pytest.approx(1.0)
        )

    def test_no_reading_after_off_was_read_back_is_stale(self) -> None:
        readings = [_r(-30, 100.0), _r(30, 100.6), _r(60, 101.0)]

        verdict = metered_liters(CUMULATIVE_L, readings, _window())

        assert verdict.liters is None
        assert verdict.absence is MeterAbsence.STALE

    def test_a_same_value_report_after_off_is_a_usable_reading(self) -> None:
        readings = [_r(-30, 100.0), _r(30, 101.0), _r(70, 101.0)]

        assert metered_liters(CUMULATIVE_L, readings, _window()).liters == (
            pytest.approx(1.0)
        )


class TestRate:
    def test_each_reading_is_held_until_the_next(self) -> None:
        # 6 L/min from the start, 12 L/min from 30 s, 0 from OFF read back.
        readings = [_r(-300, 6.0), _r(30, 12.0), _r(60, 0.0)]

        verdict = metered_liters(RATE_L_MIN, readings, _window())

        assert verdict.liters == pytest.approx(3.0 + 6.0)
        assert verdict.absence is None

    def test_the_last_reading_is_held_to_the_end_of_the_window(self) -> None:
        readings = [_r(-300, 0.0), _r(0, 6.0), _r(30, 0.0), _r(100, 1.0)]

        verdict = metered_liters(RATE_L_MIN, readings, _window())

        # 3 L in the first 30 s, then 1 L/min for the window's last 20 s.
        assert verdict.liters == pytest.approx(3.0 + 20 / 60)

    def test_a_window_cut_short_integrates_only_to_the_cut(self) -> None:
        readings = [_r(-300, 6.0), _r(60, 6.0)]
        window = _window(OFF + timedelta(seconds=30))

        assert metered_liters(RATE_L_MIN, readings, window).liters == (
            pytest.approx(9.0)
        )

    def test_no_update_inside_the_window_is_stale(self) -> None:
        readings = [_r(-300, 6.0), _r(200, 0.0)]

        verdict = metered_liters(RATE_L_MIN, readings, _window())

        assert verdict.liters is None
        assert verdict.absence is MeterAbsence.STALE


class TestNoUsableReading:
    @pytest.mark.parametrize("meta", [CUMULATIVE_L, RATE_L_MIN])
    def test_unavailable_anywhere_in_the_window(self, meta: FlowMeterMetadata) -> None:
        readings = [_r(-30, 100.0), _r(20, None), _r(70, 101.0)]

        verdict = metered_liters(meta, readings, _window())

        assert verdict.liters is None
        assert verdict.absence is MeterAbsence.UNAVAILABLE

    @pytest.mark.parametrize("meta", [CUMULATIVE_L, RATE_L_MIN])
    def test_unavailable_when_the_window_opens(self, meta: FlowMeterMetadata) -> None:
        readings = [_r(-30, None), _r(20, 100.5), _r(70, 101.0)]

        assert metered_liters(meta, readings, _window()).absence is (
            MeterAbsence.UNAVAILABLE
        )

    @pytest.mark.parametrize("meta", [CUMULATIVE_L, RATE_L_MIN])
    def test_unavailable_before_the_window_does_not_count(
        self, meta: FlowMeterMetadata
    ) -> None:
        readings = [_r(-90, None), _r(-30, 100.0), _r(30, 100.5), _r(70, 101.0)]

        assert metered_liters(meta, readings, _window()).absence is None

    @pytest.mark.parametrize("meta", [CUMULATIVE_L, RATE_L_MIN])
    def test_unavailable_after_the_window_does_not_count(
        self, meta: FlowMeterMetadata
    ) -> None:
        readings = [_r(-30, 100.0), _r(30, 100.5), _r(70, 101.0), _r(200, None)]

        assert metered_liters(meta, readings, _window()).absence is None

    @pytest.mark.parametrize("meta", [CUMULATIVE_L, RATE_L_MIN])
    def test_a_meter_with_no_state_when_the_window_opens(
        self, meta: FlowMeterMetadata
    ) -> None:
        readings = [_r(30, 100.5), _r(70, 101.0)]

        assert metered_liters(meta, readings, _window()).absence is (
            MeterAbsence.UNAVAILABLE
        )

    def test_a_meter_that_cannot_be_classified(self) -> None:
        readings = [_r(-30, 100.0), _r(30, 100.5), _r(70, 101.0)]

        assert metered_liters(None, readings, _window()).absence is (
            MeterAbsence.UNAVAILABLE
        )

    @pytest.mark.parametrize("meta", [CUMULATIVE_L, RATE_L_MIN])
    def test_a_window_without_off_read_back_is_stale(
        self, meta: FlowMeterMetadata
    ) -> None:
        readings = [_r(-30, 100.0), _r(30, 100.5), _r(70, 101.0)]
        window = MeteringWindow.of(on_confirmed_at=ON, off_confirmed_at=None)

        verdict = metered_liters(meta, readings, window)

        assert verdict.liters is None
        assert verdict.absence is MeterAbsence.STALE

    def test_an_unclassified_meter_is_unavailable_even_without_off_read_back(
        self,
    ) -> None:
        window = MeteringWindow.of(on_confirmed_at=ON, off_confirmed_at=None)

        assert metered_liters(None, [_r(-30, 100.0)], window).absence is (
            MeterAbsence.UNAVAILABLE
        )

    def test_unavailable_outranks_stale(self) -> None:
        readings = [_r(-30, 100.0), _r(30, None)]

        assert metered_liters(CUMULATIVE_L, readings, _window()).absence is (
            MeterAbsence.UNAVAILABLE
        )

    def test_readings_out_of_order_are_read_in_order(self) -> None:
        readings = [_r(70, 101.0), _r(-30, 100.0), _r(20, 100.4)]

        assert metered_liters(CUMULATIVE_L, readings, _window()).liters == (
            pytest.approx(1.0)
        )


class TestDeparture:
    @pytest.mark.parametrize(
        ("estimated_l", "metered_l", "expected"),
        [
            (10.0, 10.0, "within"),
            (10.0, 8.5, "within"),
            (10.0, 11.5, "within"),
            (10.0, 8.49, "short"),
            (10.0, 11.51, "over"),
            # Below 0.67 L the 0.1 L floor is wider than 15 %.
            (0.2, 0.11, "within"),
            (0.2, 0.29, "within"),
            (0.2, 0.09, "short"),
            (0.2, 0.31, "over"),
            (0.0, 0.1, "within"),
            (0.0, 0.11, "over"),
        ],
    )
    def test_it_is_fixed_at_15_percent_with_a_tenth_of_a_litre_floor(
        self, estimated_l: float, metered_l: float, expected: str
    ) -> None:
        assert departure(estimated_l, metered_l) == expected

    @pytest.mark.parametrize(
        ("estimated_l", "metered_l"), [(None, 1.0), (1.0, None), (None, None)]
    )
    def test_only_a_metered_estimate_is_judged(
        self, estimated_l: float | None, metered_l: float | None
    ) -> None:
        assert departure(estimated_l, metered_l) is None


class TestAttemptMeters:
    SUPPLY = FlowMeter("sensor.supply_total", "supply")
    ZONE_A = FlowMeter("sensor.zone_a_total", "zone-a")
    ZONE_B = FlowMeter("sensor.zone_b_total", "zone-b")

    def test_the_zone_meter_gives_metered_l_and_the_supply_its_own(self) -> None:
        meters = [self.SUPPLY, self.ZONE_A, self.ZONE_B]

        assert attempt_meters(meters, "zone-a") == (self.ZONE_A, self.SUPPLY)

    def test_a_supply_meter_alone_gives_metered_l(self) -> None:
        assert attempt_meters([self.SUPPLY, self.ZONE_B], "zone-a") == (
            self.SUPPLY,
            None,
        )

    def test_a_zone_meter_alone(self) -> None:
        assert attempt_meters([self.ZONE_A], "zone-a") == (self.ZONE_A, None)

    def test_no_meter_sees_the_attempt(self) -> None:
        assert attempt_meters([self.ZONE_B], "zone-a") == (None, None)
        assert attempt_meters([], "zone-a") == (None, None)

    def test_an_attempt_without_a_zone_is_seen_by_the_supply_only(self) -> None:
        assert attempt_meters([self.SUPPLY, self.ZONE_A], None) == (self.SUPPLY, None)


@pytest.mark.parametrize("fields", [{}, {"liters": 1.0, "absence": MeterAbsence.STALE}])
def test_a_verdict_is_litres_or_an_absence(fields: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="litres or an absence"):
        MeterVerdict(**fields)  # type: ignore[arg-type]
