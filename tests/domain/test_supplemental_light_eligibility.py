"""Gate a Supplemental Light on every Plant's Current Stage and its age (#961)."""

from datetime import date, timedelta

import pytest

from custom_components.growspace_manager.domain.supplemental_light_eligibility import (
    ineligibility,
    requirement_problem,
)
from custom_components.growspace_manager.models import Plant
from custom_components.growspace_manager.models.supplemental_light import (
    StageAgeUnit,
    StageRequirement,
)

TODAY = date(2026, 3, 20)


def _plant(*stints: tuple[str, int], position: int = 1, strain: str = "") -> Plant:
    """A Plant whose stints started the given number of days before TODAY."""
    starts = [
        (stage, (TODAY - timedelta(days=ago)).isoformat()) for stage, ago in stints
    ]
    history = [
        {"stage": stage, "start": start, "end": next_start}
        for (stage, start), (_, next_start) in zip(
            starts, [*starts[1:], ("", None)], strict=True
        )
    ]
    plant = Plant(
        plant_id=f"plant-{position}",
        growspace_id="tent",
        col=position,
        stage=stints[-1][0],
        stage_history=history,
    )
    for stage, start in starts:
        setattr(plant, f"{stage}_start", start)
    plant.genetics.strain_name = strain
    return plant


def _flower(day: int, position: int = 1) -> Plant:
    return _plant(("veg", day + 30), ("flower", day), position=position)


def test_every_plant_must_be_in_the_required_stage() -> None:
    """One vegging Plant among flowering ones keeps the light off, and is named."""
    requirement = StageRequirement(stage="flower")
    plants = [
        _flower(10),
        _plant(("veg", 12), position=2, strain="Gelato"),
        _flower(3, position=3),
    ]
    reason = ineligibility(requirement, plants, observed_on=TODAY)
    assert reason == "Gelato at row 1, col 2 is in veg; this light requires flower."
    assert ineligibility(requirement, [plants[0], plants[2]], observed_on=TODAY) is None


@pytest.mark.parametrize(
    ("day", "eligible"), [(6, False), (7, True), (21, True), (22, False)]
)
def test_day_bounds_are_inclusive(day: int, eligible: bool) -> None:
    """Both day bounds admit the day they name."""
    requirement = StageRequirement(stage="flower", min_age=7, max_age=21)
    reason = ineligibility(requirement, [_flower(day)], observed_on=TODAY)
    if eligible:
        assert reason is None
    else:
        assert reason == (
            f"Plant at row 1, col 1 is on flower day {day}; "
            "this light requires flower days 7–21."
        )


@pytest.mark.parametrize(
    ("day", "eligible"),
    [(0, False), (1, True), (7, True), (8, True), (14, True), (15, False)],
)
def test_week_one_covers_days_one_to_seven(day: int, eligible: bool) -> None:
    """Day 0 is week 0; weeks 1–2 admit days 1 through 14."""
    requirement = StageRequirement(
        stage="flower", unit=StageAgeUnit.WEEKS, min_age=1, max_age=2
    )
    reason = ineligibility(requirement, [_flower(day)], observed_on=TODAY)
    assert (reason is None) is eligible
    if not eligible:
        assert "this light requires flower weeks 1–2." in reason
        assert f"flower week {0 if day == 0 else 3}" in reason


def test_an_empty_growspace_is_ineligible() -> None:
    """Nobody to light means no light, whatever the requirement allows."""
    reason = ineligibility(StageRequirement(stage="veg"), [], observed_on=TODAY)
    assert reason == "The growspace has no live plants; this light requires veg."


def test_stage_re_entry_starts_a_new_count() -> None:
    """After a Reveg the veg age counts from the re-entry, not the first veg stint."""
    revegged = _plant(("veg", 60), ("flower", 20), ("veg", 3))
    requirement = StageRequirement(stage="veg", min_age=10)
    assert ineligibility(requirement, [revegged], observed_on=TODAY) == (
        "Plant at row 1, col 1 is on veg day 3; this light requires veg from day 10."
    )
    assert (
        ineligibility(requirement, [revegged], observed_on=TODAY + timedelta(days=7))
        is None
    )


def test_an_upper_bound_alone_and_further_offenders_are_counted() -> None:
    """The first offender is named and the rest are counted."""
    requirement = StageRequirement(stage="flower", unit=StageAgeUnit.WEEKS, max_age=3)
    plants = [_flower(30), _flower(40, position=2), _flower(5, position=3)]
    assert ineligibility(requirement, plants, observed_on=TODAY) == (
        "Plant at row 1, col 1 is in flower week 5, and 1 more plant does not qualify; "
        "this light requires flower up to week 3."
    )


def test_a_plant_with_untrusted_history_is_ineligible() -> None:
    """Unknown Stage fails closed rather than satisfying any requirement."""
    broken = _flower(10)
    broken.stage_history = [{"stage": "flower", "start": "not a date", "end": None}]
    reason = ineligibility(
        StageRequirement(stage="flower"), [broken], observed_on=TODAY
    )
    assert reason == (
        "Plant at row 1, col 1 is in an unknown stage; this light requires flower."
    )


def test_requirement_problem_rejects_inverted_bounds() -> None:
    """A lower bound above the upper bound can never be satisfied."""
    assert requirement_problem(StageRequirement(stage="veg", min_age=5, max_age=4)) == (
        "The minimum stage age must not exceed the maximum."
    )
    assert (
        requirement_problem(StageRequirement(stage="veg", min_age=4, max_age=4)) is None
    )


def test_harvested_plants_neither_gate_nor_satisfy_the_light() -> None:
    """Dry and cure Plants are not live: they are ignored, never counted."""
    drying = _plant(("flower", 60), ("dry", 3), position=2)
    requirement = StageRequirement(stage="flower")
    assert ineligibility(requirement, [_flower(10), drying], observed_on=TODAY) is None
    assert ineligibility(requirement, [drying], observed_on=TODAY) == (
        "The growspace has no live plants; this light requires flower."
    )
