"""Unattributed Flow: water a meter read outside every Metering Window of its own.

A supply or zone meter may read flow when none of the attempts it meters is
running: a leak, a siphon, mains pressure behind a master valve, or a person at
the pump (ADR-0064 item 10, ADR-0058 item 4). Its cause and destination are
unknown, so it is kept as a figure and nothing more. It is a daily per-meter
``unattributed_l`` in the growspace's delivery store, kept 7 days like the
attempts; it is never in Dispensed Volume or Aggregate Water Use, never alerted
on and never a gate. A supply found ON with no attempt is an Unexpected On,
whatever its meter reads meanwhile.

The arithmetic is the exact complement of the Metering Window's:

- A **cumulative** meter's delta between two consecutive readings belongs to
  the later reading. When that reading arrives inside a window of the meter's
  own the delta is the window's, which is how the window counts it from the
  last reading before it; otherwise it is unattributed. A decrease is a reset
  that counts from zero.
- A **rate** meter's reading is held until the next one, and the time it is
  held outside every window of its own is integrated. A negative rate counts as
  none.

A meter's own windows are those of the Delivery Attempts it reads: every
attempt for the supply meter, its zone's for a zone meter. So a zone meter that
reads flow while another zone's attempt runs reads unattributed flow, which is a
valve letting by. Two consequences follow from the window opening at ON
confirmed: water a fast meter reports between the ON command and its
confirmation is unattributed, and so is an attempt's whole water when a slow
cumulative meter reports it only after the window closed, the attempt then
being ``meter_stale``.

**Nothing is guessed.** The first reading is only a baseline. An unusable
reading — ``unavailable``, ``unknown``, anything that is not a number, or a
meter that no longer classifies — ends the chain, a rate being held up to it,
and the next usable reading is a fresh baseline: whatever flowed while the
meter could not be read is not counted. A change of kind is a fresh baseline
too.

A local day appears in the record once the meter has been read on it outside a
window, even at 0 L, so a watched day with no flow and a day nobody could read
are different answers.

Everything here is arithmetic over values the shell hands in. It reads no
sensor and touches no ``hass``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, tzinfo
import math
from typing import Any, Literal

from ..models.flow_meter import FlowMeter
from .flow_meter import FlowMeterMetadata
from .metering_window import MeterReading

__all__ = ["DAYS_KEPT", "DayFlow", "MeterDay", "MeterFlowWatch", "UnattributedFlow"]

#: How many local days are kept, today included, like the attempts' 7 days.
DAYS_KEPT = 7

#: Litres read outside every window of a meter's own on one local day.
type DayFlow = tuple[date, float]

_CUMULATIVE = "cumulative_total"


@dataclass(frozen=True, slots=True)
class MeterFlowWatch:
    """One meter as it is read, and how many windows of its own are open.

    ``last`` is the last usable reading in litres (cumulative) or litres per
    second (rate), ``None`` when there is no baseline. ``since`` is when a rate
    has been integrated up to, and a cumulative meter's last reading.
    """

    kind: Literal["cumulative_total", "rate"] | None = None
    last: float | None = None
    since: datetime | None = None
    windows: int = 0

    @property
    def in_window(self) -> bool:
        """Whether a Metering Window of this meter's own is open."""
        return self.windows > 0

    def read(
        self, reading: MeterReading, meta: FlowMeterMetadata | None, tz: tzinfo
    ) -> tuple[MeterFlowWatch, tuple[DayFlow, ...]]:
        """Take one report, and return what it shows outside every window."""
        if meta is None or reading.value is None:
            watch, flow = (
                self.advanced(reading.at, tz)
                if self.kind != _CUMULATIVE
                else (self, ())
            )
            return replace(watch, kind=None, last=None, since=None), flow
        value = meta.convert(reading.value)
        if self.last is None or meta.kind != self.kind:
            fresh = replace(self, kind=meta.kind, last=value, since=reading.at)
            return fresh, (() if self.in_window else ((_day(reading.at, tz), 0.0),))
        if meta.kind == _CUMULATIVE:
            delta = value - self.last if value >= self.last else value
            moved = replace(self, last=value, since=reading.at)
            return moved, (() if self.in_window else ((_day(reading.at, tz), delta),))
        watch, flow = self.advanced(reading.at, tz)
        return replace(watch, last=value), flow

    def advanced(
        self, at: datetime, tz: tzinfo
    ) -> tuple[MeterFlowWatch, tuple[DayFlow, ...]]:
        """Bring the meter up to ``at`` with no new report.

        A rate is integrated as held; a cumulative meter has nothing new to
        count, but its day is marked watched.
        """
        if self.last is None or self.since is None or at <= self.since:
            return self, ()
        if self.kind == _CUMULATIVE:
            return self, (() if self.in_window else ((_day(at, tz), 0.0),))
        moved = replace(self, since=at)
        if self.in_window:
            return moved, ()
        rate = max(0.0, self.last)
        return moved, tuple(
            (day, rate * seconds) for day, seconds in _by_day(self.since, at, tz)
        )

    def window_opened(
        self, at: datetime, tz: tzinfo
    ) -> tuple[MeterFlowWatch, tuple[DayFlow, ...]]:
        """Open a Metering Window of the meter's own at ``at``."""
        watch, flow = self.advanced(at, tz)
        return replace(watch, windows=watch.windows + 1), flow

    def window_closed(
        self, at: datetime, tz: tzinfo
    ) -> tuple[MeterFlowWatch, tuple[DayFlow, ...]]:
        """Close one of its windows at ``at``; the time inside it was the window's."""
        if not self.in_window:
            return self, ()
        watch, flow = self.advanced(at, tz)
        return replace(watch, windows=watch.windows - 1), flow


@dataclass(frozen=True, slots=True)
class MeterDay:
    """One meter's Unattributed Flow on one local day."""

    entity_id: str
    day: date
    liters: float

    def as_dict(self) -> dict[str, Any]:
        """Return the durable form."""
        return {
            "entity_id": self.entity_id,
            "date": self.day.isoformat(),
            "unattributed_l": self.liters,
        }

    @classmethod
    def from_dict(cls, value: Any) -> MeterDay:
        """Refuse a day that is not the shape it was written in."""
        if not isinstance(value, Mapping):
            raise TypeError("an Unattributed Flow day is not an object")
        entity_id, day, liters = (
            value.get("entity_id"),
            value.get("date"),
            value.get("unattributed_l"),
        )
        if not isinstance(entity_id, str) or not entity_id:
            raise ValueError("an Unattributed Flow day names no meter")
        if not isinstance(day, str):
            raise TypeError("an Unattributed Flow day has no date")
        if (
            not isinstance(liters, int | float)
            or isinstance(liters, bool)
            or not math.isfinite(liters)
            or liters < 0
        ):
            raise ValueError("an Unattributed Flow day has an invalid figure")
        return cls(entity_id, date.fromisoformat(day), float(liters))


@dataclass(frozen=True, slots=True)
class UnattributedFlow:
    """Every meter's Unattributed Flow per local day, ordered by meter and day."""

    days: tuple[MeterDay, ...] = ()

    def added(self, entity_id: str, flow: Iterable[DayFlow]) -> UnattributedFlow:
        """Add a meter's litres to the days they were read on."""
        flow = tuple(flow)
        if not flow:
            return self
        totals = {(day.entity_id, day.day): day.liters for day in self.days}
        for day, liters in flow:
            key = (entity_id, day)
            totals[key] = totals.get(key, 0.0) + liters
        return UnattributedFlow(
            tuple(
                MeterDay(meter, day, liters)
                for (meter, day), liters in sorted(totals.items())
            )
        )

    def kept(self, today: date) -> UnattributedFlow:
        """Drop the days older than the 7 kept, today included."""
        oldest = _oldest_kept(today)
        if all(day.day >= oldest for day in self.days):
            return self
        return UnattributedFlow(tuple(day for day in self.days if day.day >= oldest))

    def view(self, meters: Sequence[FlowMeter], today: date) -> list[dict[str, Any]]:
        """Return ``calibration.unattributed_flow``: each configured meter's days."""
        oldest = _oldest_kept(today)
        return [
            {
                "entity_id": meter.entity_id,
                "placement": meter.placement,
                "days": [
                    {
                        "date": day.day.isoformat(),
                        "unattributed_l": round(day.liters, 3),
                    }
                    for day in self.days
                    if day.entity_id == meter.entity_id and oldest <= day.day <= today
                ],
            }
            for meter in meters
        ]

    def as_dict(self) -> dict[str, Any]:
        """Return the durable form."""
        return {"days": [day.as_dict() for day in self.days]}

    @classmethod
    def from_dict(cls, value: Any) -> UnattributedFlow:
        """Refuse a record that is not whole."""
        if not isinstance(value, Mapping) or not isinstance(value.get("days"), list):
            raise TypeError("Unattributed Flow is not a list of days")
        days = [MeterDay.from_dict(day) for day in value["days"]]
        if len({(day.entity_id, day.day) for day in days}) != len(days):
            raise ValueError("an Unattributed Flow day is recorded twice")
        return cls(tuple(sorted(days, key=lambda day: (day.entity_id, day.day))))


def _oldest_kept(today: date) -> date:
    return today - timedelta(days=DAYS_KEPT - 1)


def _day(at: datetime, tz: tzinfo) -> date:
    return at.astimezone(tz).date()


def _by_day(start: datetime, end: datetime, tz: tzinfo) -> list[tuple[date, float]]:
    """Split ``[start, end)`` at local midnights into seconds per local day."""
    pieces = []
    while start < end:
        local = start.astimezone(tz)
        midnight = datetime.combine(
            local.date() + timedelta(days=1), datetime.min.time(), tzinfo=tz
        )
        until = min(end, midnight)
        pieces.append((local.date(), (until - start).total_seconds()))
        start = until
    return pieces
