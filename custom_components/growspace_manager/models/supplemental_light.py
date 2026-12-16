"""Persisted supplemental lighting assignments."""

from dataclasses import dataclass
from enum import StrEnum

from .base import BaseModel


class LightAnchor(StrEnum):
    """Planned main-light transition used by a window endpoint."""

    ON = "lights_on"
    OFF = "lights_off"


@dataclass(frozen=True, slots=True)
class LightWindowEndpoint:
    """Wall-clock minutes before or after a planned transition."""

    anchor: LightAnchor
    offset_minutes: int


@dataclass(frozen=True, slots=True)
class SupplementalLightWindow:
    """One recurring window, placed around one main-light cycle.

    It stays within the cycle unless the growspace allows windows outside it.
    """

    start: LightWindowEndpoint
    end: LightWindowEndpoint


class StageAgeUnit(StrEnum):
    """The unit a Stage Requirement's age bounds are written in."""

    DAYS = "days"
    WEEKS = "weeks"


@dataclass(frozen=True, slots=True)
class StageRequirement:
    """The Current Stage, and optionally its age, every Plant must be in.

    Bounds are inclusive and counted in Current Stage Age: day 0 is the stage's
    Effective Date, and week 1 covers days 1-7.
    """

    stage: str
    unit: StageAgeUnit = StageAgeUnit.DAYS
    min_age: int | None = None
    max_age: int | None = None


@dataclass(frozen=True, slots=True)
class ACInfinityPortOutput:
    """The power control and fixed on-level of an AC Infinity port output.

    The port's Active Mode ``select`` is the light's ``entity_id``; this holds
    the rest of what a direct command needs. ``on_level`` is the port's native
    1-10 intensity, written whenever the port is switched on.
    """

    power_entity: str
    on_level: int


@dataclass(slots=True)
class SupplementalLight(BaseModel):
    """An output assigned to one growspace with its recurring windows.

    ``entity_id`` is a Home Assistant light or switch, or the Active Mode
    ``select`` of an AC Infinity port when ``ac_infinity_port`` is set.
    """

    entity_id: str
    enabled: bool
    windows: list[SupplementalLightWindow]
    stage_requirement: StageRequirement | None = None
    ac_infinity_port: ACInfinityPortOutput | None = None


@dataclass(slots=True)
class ExternalMainLightSchedule(BaseModel):
    """Planned local ``HH:MM`` times of a main light that runs on its own timer."""

    lights_on_time: str
    lights_off_time: str
