"""The Metering Window, and the litres a flow meter reads in it (ADR-0064).

A Delivery Attempt's meter is read over its **Metering Window**: from supply
ON confirmed to OFF read back, plus a tail of up to 60 s that catches line
drain-down and meters that report late, such as OpenSprinkler's end-of-run
total. The next attempt's ON command cuts the tail short.

A cumulative meter is read as the sum of the deltas between consecutive
readings, starting from the last reading before the window, a decrease being a
reset that counts from zero (``total_increasing``). A rate meter is integrated
with each reading held until the next. When there is no usable reading the
litres are **absent, never guessed**, and the absence is named.

Short and over answer only whether an attempt departed from its own estimate;
:func:`departure` lives beside the attempt it judges.

This module is pure: readings come in as values, and it touches no ``hass``.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..models.flow_meter import FlowMeter
from .delivery_attempt import MeterAbsence, departure
from .flow_meter import FlowMeterMetadata

__all__ = [
    "METERING_TAIL",
    "MeterAbsence",
    "MeterReading",
    "MeterVerdict",
    "MeteringWindow",
    "attempt_meters",
    "departure",
    "metered_liters",
]

#: How long after OFF is read back a meter may still report the shot.
METERING_TAIL = timedelta(seconds=60)

SUPPLY_PLACEMENT = "supply"


@dataclass(frozen=True, slots=True)
class MeterReading:
    """One state a meter reported; ``value`` is ``None`` when it was not a number.

    ``unavailable``, ``unknown`` and anything else that does not parse are all
    ``None``: none of them is a reading.
    """

    at: datetime
    value: float | None


@dataclass(frozen=True, slots=True)
class MeteringWindow:
    """When a meter's readings belong to one attempt.

    ``ends_at`` is ``None`` when OFF was never read back: the window never
    closed, so nothing a meter reports can be attributed to the attempt.
    """

    starts_at: datetime
    off_read_at: datetime | None
    ends_at: datetime | None

    @classmethod
    def of(
        cls,
        *,
        on_confirmed_at: datetime,
        off_confirmed_at: datetime | None,
        next_on_commanded_at: datetime | None = None,
    ) -> MeteringWindow:
        """Return the window, its tail cut at the next attempt's ON command."""
        if off_confirmed_at is None:
            return cls(on_confirmed_at, None, None)
        ends_at = off_confirmed_at + METERING_TAIL
        if next_on_commanded_at is not None:
            ends_at = max(off_confirmed_at, min(ends_at, next_on_commanded_at))
        return cls(on_confirmed_at, off_confirmed_at, ends_at)


@dataclass(frozen=True, slots=True)
class MeterVerdict:
    """The litres one meter read over a window, or why it read none."""

    liters: float | None = None
    absence: MeterAbsence | None = None

    def __post_init__(self) -> None:
        """Exactly one of litres and an absence."""
        if (self.liters is None) == (self.absence is None):
            raise ValueError("a meter verdict is litres or an absence, not both")


def metered_liters(
    meta: FlowMeterMetadata | None,
    readings: Iterable[MeterReading],
    window: MeteringWindow,
) -> MeterVerdict:
    """Read the litres a meter saw over ``window``, or name why it saw none.

    ``meta`` is ``None`` when the meter could not be classified when the window
    opened, which makes every reading of it unusable. ``readings`` may include
    any before and after the window; only the one in effect when it opens and
    those inside it count.
    """
    if meta is None:
        return MeterVerdict(absence=MeterAbsence.UNAVAILABLE)
    if window.ends_at is None or window.off_read_at is None:
        return MeterVerdict(absence=MeterAbsence.STALE)
    ordered = sorted(readings, key=lambda reading: reading.at)
    in_effect = None
    inside: list[MeterReading] = []
    for reading in ordered:
        if reading.at <= window.starts_at:
            in_effect = reading
        elif reading.at <= window.ends_at:
            inside.append(reading)
    if in_effect is None or any(
        reading.value is None for reading in (in_effect, *inside)
    ):
        return MeterVerdict(absence=MeterAbsence.UNAVAILABLE)
    if meta.kind == "cumulative_total":
        return _cumulative(meta, in_effect, inside, window.off_read_at)
    return _rate(meta, in_effect, inside, window.starts_at, window.ends_at)


def _cumulative(
    meta: FlowMeterMetadata,
    in_effect: MeterReading,
    inside: Sequence[MeterReading],
    off_read_at: datetime,
) -> MeterVerdict:
    if not any(reading.at > off_read_at for reading in inside):
        return MeterVerdict(absence=MeterAbsence.STALE)
    total = 0.0
    previous = _value(in_effect)
    for reading in inside:
        value = _value(reading)
        total += value - previous if value >= previous else value
        previous = value
    return MeterVerdict(liters=meta.convert(total))


def _rate(
    meta: FlowMeterMetadata,
    in_effect: MeterReading,
    inside: Sequence[MeterReading],
    starts_at: datetime,
    ends_at: datetime,
) -> MeterVerdict:
    if not inside:
        return MeterVerdict(absence=MeterAbsence.STALE)
    total = 0.0
    held, since = _value(in_effect), starts_at
    for reading in inside:
        total += meta.convert(held) * (reading.at - since).total_seconds()
        held, since = _value(reading), reading.at
    total += meta.convert(held) * (ends_at - since).total_seconds()
    return MeterVerdict(liters=total)


def _value(reading: MeterReading) -> float:
    # An unusable reading was refused before any arithmetic is done.
    return reading.value or 0.0


def attempt_meters(
    meters: Iterable[FlowMeter], zone_id: str | None
) -> tuple[FlowMeter | None, FlowMeter | None]:
    """Return the meter that gives an attempt its ``metered_l``, and the supply's.

    The zone meter sits nearer the emitters, so when both see an attempt it
    gives ``metered_l`` and the supply meter's reading is kept beside it. A
    supply meter alone gives ``metered_l``; only one attempt is ever open on a
    supply (ADR-0058).
    """
    supply = zone = None
    for meter in meters:
        if meter.placement == SUPPLY_PLACEMENT:
            supply = meter
        elif zone_id is not None and meter.placement == zone_id:
            zone = meter
    if zone is not None:
        return zone, supply
    return supply, None
