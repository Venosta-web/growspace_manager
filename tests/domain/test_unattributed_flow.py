"""Unattributed Flow: what a meter reads outside its own Metering Windows (#906).

ADR-0064 item 10 and ADR-0058 item 4. Plain values only: readings and window
edges go in, litres per local day come out.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.growspace_manager.domain.flow_meter import FlowMeterMetadata
from custom_components.growspace_manager.domain.metering_window import MeterReading
from custom_components.growspace_manager.domain.unattributed_flow import (
    DAYS_KEPT,
    MeterDay,
    MeterFlowWatch,
    UnattributedFlow,
)
from custom_components.growspace_manager.models.flow_meter import FlowMeter

T0 = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)
DAY = date(2026, 11, 28)
CUMULATIVE_L = FlowMeterMetadata("cumulative_total", "L")
CUMULATIVE_GAL = FlowMeterMetadata("cumulative_total", "gal")
RATE_L_MIN = FlowMeterMetadata("rate", "L/min")
METER = "sensor.supply_total"


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _litres(*steps: tuple[tuple[date, float], ...]) -> float:
    return sum(liters for step in steps for _, liters in step)


class TestCumulative:
    def test_the_first_reading_is_a_baseline_and_counts_nothing(self) -> None:
        watch, flow = MeterFlowWatch().read(MeterReading(T0, 100.0), CUMULATIVE_L, UTC)

        assert _litres(flow) == 0
        assert watch.last == 100.0

    def test_a_rise_outside_every_window_is_unattributed(self) -> None:
        watch, _ = MeterFlowWatch().read(MeterReading(T0, 100.0), CUMULATIVE_L, UTC)
        watch, flow = watch.read(MeterReading(_at(60), 100.4), CUMULATIVE_L, UTC)

        assert flow == ((DAY, pytest.approx(0.4)),)

    def test_a_reading_inside_a_window_of_its_own_is_the_windows(self) -> None:
        watch, _ = MeterFlowWatch().read(MeterReading(T0, 100.0), CUMULATIVE_L, UTC)
        watch, _ = watch.window_opened(_at(10), UTC)
        # The delta from the last reading before the window is the window's,
        # exactly as the Metering Window counts it.
        watch, inside = watch.read(MeterReading(_at(20), 100.3), CUMULATIVE_L, UTC)
        watch, _ = watch.window_closed(_at(90), UTC)
        watch, after = watch.read(MeterReading(_at(120), 100.35), CUMULATIVE_L, UTC)

        assert _litres(inside) == 0
        assert after == ((DAY, pytest.approx(0.05)),)

    def test_a_decrease_is_a_reset_that_counts_from_zero(self) -> None:
        watch, _ = MeterFlowWatch().read(MeterReading(T0, 100.0), CUMULATIVE_L, UTC)
        watch, flow = watch.read(MeterReading(_at(60), 0.2), CUMULATIVE_L, UTC)

        assert flow == ((DAY, pytest.approx(0.2)),)

    def test_the_unit_is_converted_to_litres(self) -> None:
        watch, _ = MeterFlowWatch().read(MeterReading(T0, 10.0), CUMULATIVE_GAL, UTC)
        watch, flow = watch.read(MeterReading(_at(60), 11.0), CUMULATIVE_GAL, UTC)

        assert _litres(flow) == pytest.approx(3.785, abs=1e-3)

    def test_an_unusable_reading_breaks_the_chain_and_nothing_is_guessed(
        self,
    ) -> None:
        watch, _ = MeterFlowWatch().read(MeterReading(T0, 100.0), CUMULATIVE_L, UTC)
        watch, gone = watch.read(MeterReading(_at(30), None), CUMULATIVE_L, UTC)
        # Whatever flowed while it could not be read is not counted: the next
        # usable reading is a fresh baseline.
        watch, back = watch.read(MeterReading(_at(60), 107.0), CUMULATIVE_L, UTC)
        watch, then = watch.read(MeterReading(_at(90), 107.5), CUMULATIVE_L, UTC)

        assert _litres(gone, back) == 0
        assert then == ((DAY, pytest.approx(0.5)),)

    def test_a_meter_that_no_longer_classifies_reads_nothing(self) -> None:
        watch, _ = MeterFlowWatch().read(MeterReading(T0, 100.0), CUMULATIVE_L, UTC)
        watch, flow = watch.read(MeterReading(_at(60), 101.0), None, UTC)

        assert _litres(flow) == 0
        assert watch.last is None

    def test_a_change_of_kind_starts_a_fresh_baseline(self) -> None:
        watch, _ = MeterFlowWatch().read(MeterReading(T0, 100.0), CUMULATIVE_L, UTC)
        watch, flow = watch.read(MeterReading(_at(60), 6.0), RATE_L_MIN, UTC)

        assert _litres(flow) == 0
        assert watch.kind == "rate"

    def test_the_rise_belongs_to_the_local_day_of_the_reading_that_shows_it(
        self,
    ) -> None:
        berlin = ZoneInfo("Europe/Berlin")
        # 22:59 UTC is 23:59 in Berlin; 23:01 UTC is the next local day.
        before = datetime(2026, 11, 28, 22, 59, tzinfo=UTC)
        watch, _ = MeterFlowWatch().read(
            MeterReading(before, 5.0), CUMULATIVE_L, berlin
        )
        watch, flow = watch.read(
            MeterReading(before + timedelta(minutes=2), 6.0), CUMULATIVE_L, berlin
        )

        assert flow == ((date(2026, 11, 29), pytest.approx(1.0)),)

    def test_advancing_marks_the_day_watched_without_inventing_flow(self) -> None:
        watch, _ = MeterFlowWatch().read(MeterReading(T0, 100.0), CUMULATIVE_L, UTC)
        watch, flow = watch.advanced(_at(600), UTC)

        assert flow == ((DAY, 0.0),)

    def test_advancing_inside_a_window_records_nothing(self) -> None:
        watch, _ = MeterFlowWatch().read(MeterReading(T0, 100.0), CUMULATIVE_L, UTC)
        watch, _ = watch.window_opened(_at(10), UTC)

        assert watch.advanced(_at(20), UTC)[1] == ()

    def test_advancing_without_a_usable_reading_records_nothing(self) -> None:
        assert MeterFlowWatch().advanced(T0, UTC)[1] == ()


class TestRate:
    def _flowing(self, lpm: float = 6.0) -> MeterFlowWatch:
        watch, _ = MeterFlowWatch().read(MeterReading(T0, lpm), RATE_L_MIN, UTC)
        return watch

    def test_a_held_rate_is_integrated_until_the_next_reading(self) -> None:
        # 6 L/min held for 30 s is 3 L.
        _, flow = self._flowing().read(MeterReading(_at(30), 0.0), RATE_L_MIN, UTC)

        assert flow == ((DAY, pytest.approx(3.0)),)

    def test_advancing_integrates_up_to_now(self) -> None:
        watch, first = self._flowing().advanced(_at(60), UTC)
        _, second = watch.advanced(_at(120), UTC)

        assert _litres(first) == pytest.approx(6.0)
        assert _litres(second) == pytest.approx(6.0)

    def test_the_time_inside_a_window_of_its_own_is_left_out(self) -> None:
        watch, before = self._flowing().window_opened(_at(10), UTC)
        watch, inside = watch.read(MeterReading(_at(40), 12.0), RATE_L_MIN, UTC)
        watch, closing = watch.window_closed(_at(70), UTC)
        watch, after = watch.read(MeterReading(_at(80), 0.0), RATE_L_MIN, UTC)

        assert _litres(before) == pytest.approx(1.0)
        assert _litres(inside, closing) == 0
        # 12 L/min held from the window's end for 10 s is 2 L.
        assert _litres(after) == pytest.approx(2.0)

    def test_an_unusable_reading_ends_the_held_rate_there(self) -> None:
        watch, flow = self._flowing().read(MeterReading(_at(30), None), RATE_L_MIN, UTC)
        _, later = watch.advanced(_at(600), UTC)

        assert _litres(flow) == pytest.approx(3.0)
        assert later == ()

    def test_a_negative_rate_counts_as_none(self) -> None:
        _, flow = self._flowing(-6.0).advanced(_at(60), UTC)

        assert _litres(flow) == 0

    def test_a_held_rate_is_split_at_local_midnight(self) -> None:
        before = datetime(2026, 11, 28, 23, 59, 30, tzinfo=UTC)
        watch, _ = MeterFlowWatch().read(MeterReading(before, 6.0), RATE_L_MIN, UTC)
        _, flow = watch.advanced(before + timedelta(seconds=60), UTC)

        assert flow == (
            (date(2026, 11, 28), pytest.approx(3.0)),
            (date(2026, 11, 29), pytest.approx(3.0)),
        )

    def test_windows_nest_so_one_closing_leaves_the_other_open(self) -> None:
        watch, _ = self._flowing().window_opened(_at(0), UTC)
        watch, _ = watch.window_opened(_at(0), UTC)
        watch, _ = watch.window_closed(_at(10), UTC)

        assert watch.advanced(_at(20), UTC)[1] == ()
        watch, _ = watch.window_closed(_at(20), UTC)
        assert _litres(watch.advanced(_at(30), UTC)[1]) == pytest.approx(1.0)

    def test_a_close_with_no_window_open_is_ignored(self) -> None:
        watch, _ = self._flowing().window_closed(_at(10), UTC)

        assert watch.windows == 0


class TestRecord:
    def test_increments_add_up_per_meter_and_day(self) -> None:
        record = (
            UnattributedFlow()
            .added(METER, ((DAY, 0.25), (DAY, 0.5)))
            .added("sensor.zone", ((DAY, 1.0),))
            .added(METER, ((DAY + timedelta(days=1), 0.0),))
        )

        assert record.days == (
            MeterDay(METER, DAY, 0.75),
            MeterDay(METER, DAY + timedelta(days=1), 0.0),
            MeterDay("sensor.zone", DAY, 1.0),
        )

    def test_nothing_added_is_the_same_record(self) -> None:
        record = UnattributedFlow().added(METER, ((DAY, 1.0),))

        assert record.added(METER, ()) is record

    def test_it_keeps_seven_days(self) -> None:
        today = DAY
        record = UnattributedFlow().added(
            METER,
            tuple((today - timedelta(days=back), 1.0) for back in range(10)),
        )

        kept = record.kept(today)

        assert DAYS_KEPT == 7
        assert [day.day for day in kept.days] == [
            today - timedelta(days=back) for back in range(6, -1, -1)
        ]

    def test_the_view_is_per_configured_meter_oldest_day_first(self) -> None:
        record = (
            UnattributedFlow()
            .added(METER, ((DAY, 0.12345), (DAY - timedelta(days=1), 2.0)))
            .added("sensor.removed", ((DAY, 9.0),))
            .added(METER, ((DAY - timedelta(days=8), 5.0),))
        )
        meters = [
            FlowMeter(METER, "supply"),
            FlowMeter("sensor.zone_total", "default"),
        ]

        assert record.view(meters, DAY) == [
            {
                "entity_id": METER,
                "placement": "supply",
                "days": [
                    {"date": "2026-11-27", "unattributed_l": 2.0},
                    {"date": "2026-11-28", "unattributed_l": 0.123},
                ],
            },
            {"entity_id": "sensor.zone_total", "placement": "default", "days": []},
        ]

    def test_it_round_trips_its_durable_form(self) -> None:
        record = UnattributedFlow().added(METER, ((DAY, 0.4),))

        assert record.as_dict() == {
            "days": [{"entity_id": METER, "date": "2026-11-28", "unattributed_l": 0.4}]
        }
        assert UnattributedFlow.from_dict(record.as_dict()) == record

    @pytest.mark.parametrize(
        "stored",
        [
            [],
            {"days": {}},
            {"days": [[]]},
            {"days": [{"entity_id": "", "date": "2026-11-28", "unattributed_l": 1}]},
            {"days": [{"entity_id": METER, "date": 7, "unattributed_l": 1}]},
            {"days": [{"entity_id": METER, "date": "x", "unattributed_l": 1}]},
            {
                "days": [
                    {"entity_id": METER, "date": "2026-11-28", "unattributed_l": -1}
                ]
            },
            {
                "days": [
                    {"entity_id": METER, "date": "2026-11-28", "unattributed_l": True}
                ]
            },
            {
                "days": [
                    {"entity_id": METER, "date": "2026-11-28", "unattributed_l": 1.0},
                    {"entity_id": METER, "date": "2026-11-28", "unattributed_l": 2.0},
                ]
            },
        ],
    )
    def test_it_refuses_a_record_that_is_not_whole(self, stored: object) -> None:
        with pytest.raises((TypeError, ValueError)):
            UnattributedFlow.from_dict(stored)
