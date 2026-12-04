"""Decide whether a growspace's Plants admit a Supplemental Light (#961).

A Stage Requirement is shared by all of a light's windows. It is answered by
[[Current Stage Age]] through [[Current Stage Resolution]], so a Plant that
re-enters a stage starts a new count, and a Plant whose history cannot be
trusted reads as Unknown Stage and never qualifies. Every live Plant must
qualify (dry and cure Plants are harvested and ignored), and a growspace with
no live Plant never does: there is nobody to light.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..models.supplemental_light import StageAgeUnit, StageRequirement
from ..utils import days_to_week
from .current_stage import resolve_stage_and_age
from .plant_lifecycle import LifecycleStage
from .plant_metrics import NON_LIVE_STAGES

# Dry and cure Plants are harvested: they are never lit and never gate a light.
REQUIREMENT_STAGES: tuple[LifecycleStage, ...] = (
    LifecycleStage.SEEDLING,
    LifecycleStage.CLONE,
    LifecycleStage.MOTHER,
    LifecycleStage.VEG,
    LifecycleStage.FLOWER,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import date

    from ..models import Plant


def requirement_problem(requirement: StageRequirement) -> str | None:
    """Explain why a requirement can never be satisfied, or return None."""
    if (
        requirement.min_age is not None
        and requirement.max_age is not None
        and requirement.min_age > requirement.max_age
    ):
        return "The minimum stage age must not exceed the maximum."
    return None


def describe_requirement(requirement: StageRequirement) -> str:
    """Render a requirement as the grower wrote it, e.g. ``flower weeks 2–6``."""
    unit = "week" if requirement.unit == StageAgeUnit.WEEKS else "day"
    low, high = requirement.min_age, requirement.max_age
    if low is None and high is None:
        return requirement.stage
    if low is not None and high is not None:
        span = f"{unit} {low}" if low == high else f"{unit}s {low}–{high}"
    elif low is not None:
        span = f"from {unit} {low}"
    else:
        span = f"up to {unit} {high}"
    return f"{requirement.stage} {span}"


def _age_in_unit(requirement: StageRequirement, days: int) -> int:
    return days_to_week(days) if requirement.unit == StageAgeUnit.WEEKS else days


def _label(plant: Plant) -> str:
    name = plant.genetics.strain_name or "Plant"
    return f"{name} at row {plant.row}, col {plant.col}"


def _offence(
    requirement: StageRequirement, plant: Plant, observed_on: date
) -> str | None:
    stage, days = resolve_stage_and_age(plant, observed_on=observed_on)
    if stage == LifecycleStage.UNKNOWN:
        return f"{_label(plant)} is in an unknown stage"
    if stage != requirement.stage:
        return f"{_label(plant)} is in {stage}"
    age = _age_in_unit(requirement, days)
    if (requirement.min_age is None or age >= requirement.min_age) and (
        requirement.max_age is None or age <= requirement.max_age
    ):
        return None
    if requirement.unit == StageAgeUnit.WEEKS:
        return f"{_label(plant)} is in {stage} week {age}"
    return f"{_label(plant)} is on {stage} day {age}"


def ineligibility(
    requirement: StageRequirement, plants: Sequence[Plant], *, observed_on: date
) -> str | None:
    """Explain why ``plants`` do not admit the light on ``observed_on``.

    Returns None when every Plant satisfies the requirement. Otherwise the
    first offending Plant, in grid order, is named and the rest are counted.
    """
    wanted = describe_requirement(requirement)
    plants = [plant for plant in plants if str(plant.stage) not in NON_LIVE_STAGES]
    if not plants:
        return f"The growspace has no live plants; this light requires {wanted}."
    offences = [
        offence
        for plant in sorted(plants, key=lambda plant: (plant.row, plant.col))
        if (offence := _offence(requirement, plant, observed_on)) is not None
    ]
    if not offences:
        return None
    first, more = offences[0], len(offences) - 1
    if more:
        noun = "plant does" if more == 1 else "plants do"
        first += f", and {more} more {noun} not qualify"
    return f"{first}; this light requires {wanted}."
