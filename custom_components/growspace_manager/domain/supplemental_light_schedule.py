"""Resolve supplemental windows on the same local clock as the main lights."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from typing import TYPE_CHECKING

from ..models.supplemental_light import (
    ExternalMainLightSchedule,
    LightAnchor,
    LightWindowEndpoint,
    SupplementalLightWindow,
)

if TYPE_CHECKING:
    from ..models import Growspace

DAY_MINUTES = 24 * 60


@dataclass(frozen=True, slots=True)
class MainLightCycle:
    """One main-light cycle every window endpoint resolves against."""

    start_minute: int
    duration_minutes: int


def external_cycle(schedule: ExternalMainLightSchedule) -> MainLightCycle | None:
    """Span planned lights-on to the next planned lights-off, across midnight."""

    def minute_of_day(value: str) -> int:
        clock = time.fromisoformat(value)
        return clock.hour * 60 + clock.minute

    start = minute_of_day(schedule.lights_on_time)
    duration = (minute_of_day(schedule.lights_off_time) - start) % DAY_MINUTES
    return MainLightCycle(start, duration) if duration else None


def main_light_managed(growspace: Growspace) -> bool:
    """Whether Growspace Manager drives the main light, and so plans its times."""
    env = growspace.environment_config
    return env.growlight_config.enabled and bool(
        env.growlight_entities or env.growlight_ac_infinity_devices
    )


def _is_clock(value: str) -> bool:
    try:
        time.fromisoformat(value)
    except ValueError:
        return False
    return True


def planned_main_lights_on(growspace: Growspace) -> str | None:
    """Return planned main lights-on, from whichever plan anchors the windows."""
    if main_light_managed(growspace):
        planned = growspace.light_cycle.lights_on_time
    elif schedule := growspace.external_main_light_schedule:
        planned = schedule.lights_on_time
    else:
        return None
    return planned if _is_clock(planned) else None


def planned_steering_lights_on(growspace: Growspace) -> str | None:
    """Return the planned lights-on crop steering must follow, or ``None``.

    Outside the main-light cycle a light sensor reports Supplemental Lights
    too, so a detected transition no longer means the main light came on.
    """
    if not growspace.supplemental_outside_cycle_allowed:
        return None
    return planned_main_lights_on(growspace)


@dataclass(frozen=True, slots=True, order=True)
class LightPeriod:
    """Half-open interval in minutes from the start of the main cycle."""

    start: int
    end: int

    def resolve(self, main_start: int) -> dict[str, str]:
        """Display the endpoints as local HH:MM clock times."""

        def clock_time(offset: int) -> str:
            hour, minute = divmod((main_start + offset) % DAY_MINUTES, 60)
            return f"{hour:02d}:{minute:02d}"

        return {"start": clock_time(self.start), "end": clock_time(self.end)}


def resolve_windows(
    windows: list[SupplementalLightWindow],
    duration: int,
    *,
    allow_outside: bool = False,
) -> tuple[list[LightPeriod], list[str]]:
    """Return the union of valid windows and explain each skipped window.

    With ``allow_outside`` a window may also use the dark period on either side
    of the cycle, from the previous lights-off to the next lights-on.
    """

    def offset(endpoint: LightWindowEndpoint) -> int:
        anchor = duration if endpoint.anchor == LightAnchor.OFF else 0
        return anchor + endpoint.offset_minutes

    valid: list[LightPeriod] = []
    reasons: list[str] = []
    for index, window in enumerate(windows, start=1):
        start, end = offset(window.start), offset(window.end)
        if start >= end:
            reasons.append(f"Window {index} must end after it starts.")
        elif not allow_outside and (start < 0 or end > duration):
            reasons.append(f"Window {index} is outside the planned main-light cycle.")
        elif start < duration - DAY_MINUTES:
            reasons.append(
                f"Window {index} reaches into the previous main-light cycle."
            )
        elif end > DAY_MINUTES:
            reasons.append(f"Window {index} reaches into the next main-light cycle.")
        elif end - start > DAY_MINUTES:
            reasons.append(f"Window {index} must not be longer than a day.")
        else:
            valid.append(LightPeriod(start, end))

    return _union(valid), reasons


def _union(valid: list[LightPeriod]) -> list[LightPeriod]:
    """Merge periods that overlap or touch, in order."""
    periods: list[LightPeriod] = []
    for period in sorted(valid):
        if periods and period.start <= periods[-1].end:
            previous = periods.pop()
            period = LightPeriod(previous.start, max(previous.end, period.end))
        periods.append(period)
    return periods


def current_or_next_period(
    periods: list[LightPeriod], elapsed: int
) -> tuple[LightPeriod | None, bool]:
    """Find the active period or next start, on yesterday's, today's or tomorrow's cycle.

    The neighbouring cycles matter because an outside-cycle window belongs to
    one cycle and runs while the clock still counts from the one before it, and
    can touch a window of that other cycle.
    """
    recurring = _union(
        [
            LightPeriod(period.start + shift, period.end + shift)
            for period in periods
            for shift in (-DAY_MINUTES, 0, DAY_MINUTES)
        ]
    )
    for period in recurring:
        if elapsed < period.end:
            return period, elapsed >= period.start
    return None, False
