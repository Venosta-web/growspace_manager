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
    """One recurring window within the main photoperiod."""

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


@dataclass(slots=True)
class SupplementalLight(BaseModel):
    """An output assigned to one growspace with its recurring windows."""

    entity_id: str
    enabled: bool
    windows: list[SupplementalLightWindow]
    stage_requirement: StageRequirement | None = None


@dataclass(slots=True)
class ExternalMainLightSchedule(BaseModel):
    """Planned local ``HH:MM`` times of a main light that runs on its own timer."""

    lights_on_time: str
    lights_off_time: str
