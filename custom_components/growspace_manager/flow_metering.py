"""Reading a shot's flow meters over its Metering Window (ADR-0064 item 3).

From the moment the supply confirms ON, every state a meter that sees the
attempt reports is kept, including the one in effect when the window opened:
changed states, and same-value reports too, since a cumulative total reported
again after OFF is the reading that says the shot is over. When the window
closes the readings go to the pure arithmetic in
:mod:`.domain.metering_window` and the attempt is metered with the result.

The readings are only ever in memory. A restart during the tail loses them, and
the attempt then stays estimated with no meter recorded: absent, never guessed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
import math

from homeassistant.core import (
    Event,
    EventStateChangedData,
    EventStateReportedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
)

from .domain.delivery_attempt import DeliveryAttempt, MeterEvidence
from .domain.flow_meter import FlowMeterError, FlowMeterMetadata, classify_flow_meter
from .domain.metering_window import (
    MeteringWindow,
    MeterReading,
    attempt_meters,
    metered_liters,
)
from .models.flow_meter import FlowMeter


def _reading(state: State, at: datetime) -> MeterReading:
    """A state as a reading; anything that is not a finite number is unusable."""
    try:
        value = float(state.state)
    except ValueError:
        return MeterReading(at, None)
    return MeterReading(at, value if math.isfinite(value) else None)


class MeterRecorder:
    """Every reading of one meter from the moment a window opened."""

    def __init__(self, hass: HomeAssistant, entity_id: str) -> None:
        """Keep the state in effect now, then listen for every report after it.

        The meter is classified from its metadata now, as the shot starts: a
        meter that no longer classifies reads nothing usable for this shot.
        """
        self.entity_id = entity_id
        self.readings: list[MeterReading] = []
        state = hass.states.get(entity_id)
        self.meta: FlowMeterMetadata | None = None
        if state is not None:
            self.readings.append(_reading(state, state.last_reported))
            try:
                self.meta = classify_flow_meter(entity_id, state.attributes)
            except FlowMeterError:
                self.meta = None
        self._unsubscribe: list[Callable[[], None]] = [
            async_track_state_change_event(hass, [entity_id], self._on_changed),
            async_track_state_report_event(hass, [entity_id], self._on_reported),
        ]

    @callback
    def _on_changed(self, event: Event[EventStateChangedData]) -> None:
        state = event.data["new_state"]
        if state is None:
            self.readings.append(MeterReading(event.time_fired, None))
            return
        self.readings.append(_reading(state, state.last_reported))

    @callback
    def _on_reported(self, event: Event[EventStateReportedData]) -> None:
        self.readings.append(
            _reading(event.data["new_state"], event.data["last_reported"])
        )

    def stop(self) -> None:
        """Stop listening; the readings kept so far stay."""
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []

    def evidence(self, window: MeteringWindow) -> tuple[MeterEvidence, float | None]:
        """Return what this meter read over ``window``, and the meter that read it."""
        verdict = metered_liters(self.meta, self.readings, window)
        return (
            MeterEvidence(
                self.entity_id,
                self.meta.kind if self.meta else None,
                self.meta.unit if self.meta else None,
                verdict.absence,
            ),
            verdict.liters,
        )


@dataclass
class AttemptMetering:
    """The meters reading one attempt, from its ON confirmed until it is metered.

    ``meter`` gives the attempt its ``metered_l``; ``supply_meter`` is the
    supply's, kept beside a zone meter's reading.
    """

    attempt_id: str
    on_confirmed_at: datetime
    meter: MeterRecorder
    supply_meter: MeterRecorder | None = None
    cancel_tail: Callable[[], None] | None = field(default=None, repr=False)

    def stop(self) -> None:
        """Stop every listener of this window."""
        if self.cancel_tail is not None:
            self.cancel_tail()
            self.cancel_tail = None
        self.meter.stop()
        if self.supply_meter is not None:
            self.supply_meter.stop()

    def metered(
        self, attempt: DeliveryAttempt, next_on_commanded_at: datetime | None = None
    ) -> DeliveryAttempt:
        """Return the closed ``attempt`` with what its meters read in its window."""
        window = MeteringWindow.of(
            on_confirmed_at=self.on_confirmed_at,
            off_confirmed_at=attempt.off_confirmed_at,
            next_on_commanded_at=next_on_commanded_at,
        )
        meter, liters = self.meter.evidence(window)
        supply_meter = supply_liters = None
        if self.supply_meter is not None:
            supply_meter, supply_liters = self.supply_meter.evidence(window)
        return attempt.metered(
            meter,
            liters,
            supply_meter=supply_meter,
            supply_metered_l=supply_liters,
        )


def start_metering(
    hass: HomeAssistant, meters: Iterable[FlowMeter], attempt: DeliveryAttempt
) -> AttemptMetering | None:
    """Open the Metering Window of an actuated shot, or ``None`` when no meter sees it."""
    if attempt.on_confirmed_at is None or not attempt.charges:
        return None
    meter, supply = attempt_meters(meters, attempt.zone_id)
    if meter is None:
        return None
    return AttemptMetering(
        attempt_id=attempt.attempt_id,
        on_confirmed_at=attempt.on_confirmed_at,
        meter=MeterRecorder(hass, meter.entity_id),
        supply_meter=None if supply is None else MeterRecorder(hass, supply.entity_id),
    )
