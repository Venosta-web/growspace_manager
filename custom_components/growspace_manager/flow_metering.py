"""Reading a shot's flow meters over its Metering Window (ADR-0064 item 3).

From the moment the supply confirms ON, every state a meter that sees the
attempt reports is kept, including the one in effect when the window opened:
changed states, and same-value reports too, since a cumulative total reported
again after OFF is the reading that says the shot is over. When the window
closes the readings go to the pure arithmetic in
:mod:`.domain.metering_window` and the attempt is metered with the result.

The readings are only ever in memory. A restart during the tail loses them, and
the attempt then stays estimated with no meter recorded: absent, never guessed.

Every configured meter is also followed all the time, for the water it reads
outside every Metering Window of its own: its Unattributed Flow (ADR-0064 item
10). An attempt's window is its meters' own from the moment it opens until the
attempt is metered, and the arithmetic is :mod:`.domain.unattributed_flow`'s. What it
reads goes to the delivery store as it is read. That too is memory until the
next save, so a restart forgets what a meter read since the last one, and the
first reading after it is only a baseline.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
import logging
import math
from typing import Any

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
from homeassistant.util import dt as dt_util

from .domain.delivery_attempt import DeliveryAttempt, MeterEvidence
from .domain.flow_meter import FlowMeterError, FlowMeterMetadata, classify_flow_meter
from .domain.metering_window import (
    MeteringWindow,
    MeterReading,
    attempt_meters,
    metered_liters,
)
from .domain.unattributed_flow import DayFlow, MeterFlowWatch
from .models.flow_meter import FlowMeter

_LOGGER = logging.getLogger(__name__)


def _reading(state: State, at: datetime) -> MeterReading:
    """A state as a reading; anything that is not a finite number is unusable."""
    try:
        value = float(state.state)
    except ValueError:
        return MeterReading(at, None)
    return MeterReading(at, value if math.isfinite(value) else None)


def _classified(
    entity_id: str, attributes: Mapping[str, Any]
) -> FlowMeterMetadata | None:
    """The meter's kind and unit now, or ``None`` when it no longer classifies."""
    try:
        return classify_flow_meter(entity_id, attributes)
    except FlowMeterError:
        return None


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
            self.meta = _classified(entity_id, state.attributes)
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
    on_stop: Callable[[], None] | None = field(default=None, repr=False)

    @property
    def entity_ids(self) -> tuple[str, ...]:
        """The meters whose own window this is."""
        if self.supply_meter is None:
            return (self.meter.entity_id,)
        return (self.meter.entity_id, self.supply_meter.entity_id)

    def stop(self) -> None:
        """Stop every listener of this window; the window is over."""
        if self.cancel_tail is not None:
            self.cancel_tail()
            self.cancel_tail = None
        self.meter.stop()
        if self.supply_meter is not None:
            self.supply_meter.stop()
        if self.on_stop is not None:
            on_stop, self.on_stop = self.on_stop, None
            on_stop()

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


class UnattributedFlowWatch:
    """Every configured meter, read for the water it sees outside its own windows.

    ``record`` receives each meter's litres per local day as they are read.
    Windows are counted per meter even before it is followed, so a meter
    configured while a shot of its own runs does not count that shot.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        record: Callable[[str, tuple[DayFlow, ...]], None],
    ) -> None:
        """Follow nothing until :meth:`follow` names the meters."""
        self._hass = hass
        self._record = record
        self._meters: dict[str, MeterFlowWatch] = {}
        self._unsubscribe: dict[str, list[Callable[[], None]]] = {}
        self._open: Counter[str] = Counter()

    def follow(self, meters: Iterable[FlowMeter]) -> None:
        """Read exactly ``meters``: start on the new ones, drop the removed ones."""
        wanted = {meter.entity_id for meter in meters}
        for entity_id in set(self._meters) - wanted:
            self._drop(entity_id)
        for entity_id in sorted(wanted - set(self._meters)):
            self._meters[entity_id] = MeterFlowWatch(windows=self._open[entity_id])
            self._unsubscribe[entity_id] = [
                async_track_state_change_event(
                    self._hass, [entity_id], self._on_changed
                ),
                async_track_state_report_event(
                    self._hass, [entity_id], self._on_reported
                ),
            ]
            # Read from now: whatever it reported before nobody was watching,
            # so a held rate is not integrated back across that time.
            state = self._hass.states.get(entity_id)
            if state is not None:
                self._read(entity_id, state, dt_util.utcnow())

    def window_of(self, metering: AttemptMetering) -> None:
        """Open ``metering``'s window for its meters, and close it when it stops.

        Evidence only, on the pump cycle's own path: nothing that goes wrong
        here may reach the attempt whose window it is.
        """
        entity_ids = metering.entity_ids

        def closed() -> None:
            try:
                self._closed(entity_ids, dt_util.utcnow())
            except Exception:
                _LOGGER.exception("Could not close the window of %s", entity_ids)

        try:
            self._opened(entity_ids, metering.on_confirmed_at)
        except Exception:
            _LOGGER.exception("Could not open the window of %s", entity_ids)
            return
        metering.on_stop = closed

    def advance(self, at: datetime) -> None:
        """Bring every meter up to ``at``: a held rate is integrated as it stands."""
        for entity_id in list(self._meters):
            self._apply(entity_id, lambda watch: watch.advanced(at, _tz()))

    def stop(self) -> None:
        """Stop reading every meter."""
        for entity_id in list(self._meters):
            self._drop(entity_id)

    def _opened(self, entity_ids: Iterable[str], at: datetime) -> None:
        for entity_id in entity_ids:
            self._open[entity_id] += 1
            if entity_id in self._meters:
                self._apply(entity_id, lambda watch: watch.window_opened(at, _tz()))

    def _closed(self, entity_ids: Iterable[str], at: datetime) -> None:
        # Called once per window opened, from its metering's stop.
        for entity_id in entity_ids:
            self._open[entity_id] -= 1
            if entity_id in self._meters:
                self._apply(entity_id, lambda watch: watch.window_closed(at, _tz()))

    def _drop(self, entity_id: str) -> None:
        self._meters.pop(entity_id, None)
        for unsubscribe in self._unsubscribe.pop(entity_id, []):
            unsubscribe()

    def _apply(
        self,
        entity_id: str,
        step: Callable[[MeterFlowWatch], tuple[MeterFlowWatch, tuple[DayFlow, ...]]],
    ) -> None:
        watch, flow = step(self._meters[entity_id])
        self._meters[entity_id] = watch
        if flow:
            self._record(entity_id, flow)

    def _read(self, entity_id: str, state: State | None, at: datetime) -> None:
        # Only a followed meter is listened to: dropping one unsubscribes it.
        if state is None:
            reading, meta = MeterReading(at, None), None
        else:
            reading = _reading(state, at)
            meta = _classified(entity_id, state.attributes)
        self._apply(entity_id, lambda watch: watch.read(reading, meta, _tz()))

    @callback
    def _on_changed(self, event: Event[EventStateChangedData]) -> None:
        state = event.data["new_state"]
        self._read(
            event.data["entity_id"],
            state,
            event.time_fired if state is None else state.last_reported,
        )

    @callback
    def _on_reported(self, event: Event[EventStateReportedData]) -> None:
        self._read(
            event.data["entity_id"],
            event.data["new_state"],
            event.data["last_reported"],
        )


def _tz() -> tzinfo:
    return dt_util.get_default_time_zone()
