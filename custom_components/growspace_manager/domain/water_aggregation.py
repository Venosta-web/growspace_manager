"""Shared water-use aggregation — the single source of truth (ADR-0017).

Add manual watering to delivery attempts when the growspace is fully metered
or has no qualifying tank. Each attempt contributes its meter reading or its
pump estimate. Otherwise, add tank-derived water and exclude hand watering
reported from the monitored tank.

Source changes follow ADR-0017's one-time switch. Existing attempt entries
stay in the active day and cycle until midnight and reset respectively. The
new source governs writes and tracker inclusion immediately.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from custom_components.growspace_manager.models import Growspace
from homeassistant.util import dt as dt_util

# Source tags written onto WaterUsageData.daily_readings entries.
WATER_SOURCE_MANUAL = "manual"
WATER_SOURCE_PUMP_ESTIMATE = "pump_estimate"
WATER_SOURCE_METERED = "metered"


def _trim_daily_readings(growspace: Growspace) -> None:
    """Keep the newest local days while preserving every report on each day."""
    usage = growspace.water_usage
    daily = usage.daily_readings
    daily.sort(key=lambda reading: reading.get("date", ""))
    dates = sorted(
        {
            reading.get("date", "")
            for reading in daily
            if "pending_attempt_id" not in reading
        }
    )
    if len(dates) > usage.max_daily_readings:
        keep = set(dates[-usage.max_daily_readings :])
        usage.daily_readings = [
            reading
            for reading in daily
            if "pending_attempt_id" in reading or reading.get("date") in keep
        ]


class _TankTracker(Protocol):
    """The slice of TankWaterTracker this helper reads."""

    def get_total_liters_today(self, reference_ts: str | None = None) -> float: ...

    def get_total_liters_since(self, cycle_start_date: str | None = None) -> float: ...


@dataclass(slots=True)
class WaterUseFigures:
    """Aggregate water use for a growspace.

    ``today`` is liters since local midnight; ``cycle`` is liters since
    ``cycle_start_date``. ``source`` names the winning measurement source
    (``"tank_derived"``, ``"metered"``, or ``"measured"`` for the fallback).
    """

    today: float
    cycle: float
    source: str


def record_daily_water(
    growspace: Growspace,
    liters: float,
    *,
    source: str,
    reference_date: str | None = None,
    pending_attempt_id: str | None = None,
) -> None:
    """Write ``liters`` into WaterUsageData, tagged by ``source`` (ADR-0017).

    Bumps ``total_liters`` and merges into today's ``daily_readings`` entry for
    that source (one entry per (date, source) pair so a pump estimate and a
    manual event on the same day stay distinguishable), then enforces the
    rolling window. Shared by the manual watering path and the pump-cycle path.
    """
    if liters < 0 or (
        liters == 0 and pending_attempt_id is None and source != WATER_SOURCE_METERED
    ):
        return
    if reference_date is None:
        reference_date = dt_util.now().date().isoformat()

    usage = growspace.water_usage
    daily = usage.daily_readings
    if pending_attempt_id is not None:
        # Keep the estimate durable without publishing it. A lower settled
        # reading would otherwise look like a reset of the increasing sensor.
        daily.append(
            {
                "date": reference_date,
                "liters": round(liters, 3),
                "source": source,
                "pending_attempt_id": pending_attempt_id,
            }
        )
        _trim_daily_readings(growspace)
        return

    usage.total_liters = round(usage.total_liters + liters, 3)
    for reading in daily:
        if (
            reading.get("date") == reference_date
            and reading.get("source") == source
            and "watering_id" not in reading
            and "pending_attempt_id" not in reading
        ):
            reading["liters"] = round(reading.get("liters", 0.0) + liters, 3)
            break
    else:
        daily.append(
            {"date": reference_date, "liters": round(liters, 3), "source": source}
        )

    _trim_daily_readings(growspace)


def settle_attempt_water(
    growspace: Growspace, attempt_id: str, metered_l: float | None
) -> bool:
    """Replace one pending estimate on its original day, within the same cycle."""
    usage = growspace.water_usage
    for index, reading in enumerate(usage.daily_readings):
        if reading.get("pending_attempt_id") != attempt_id:
            continue
        usage.daily_readings.pop(index)
        record_daily_water(
            growspace,
            float(reading["liters"]) if metered_l is None else metered_l,
            source=WATER_SOURCE_PUMP_ESTIMATE
            if metered_l is None
            else WATER_SOURCE_METERED,
            reference_date=reading["date"],
        )
        return True
    return False


def pending_water_attempt_ids(growspace: Growspace) -> list[str]:
    """Return attempts whose water has not yet been added to the aggregate."""
    return [
        reading["pending_attempt_id"]
        for reading in growspace.water_usage.daily_readings
        if "pending_attempt_id" in reading
    ]


def record_hand_watering(
    growspace: Growspace,
    liters: float,
    *,
    watering_id: str,
    user_id: str | None,
    plant_id: str,
    watered_at: str,
    from_monitored_tank: bool,
    reference_date: str,
) -> None:
    """Preserve each hand-watering report in the existing manual water store."""
    if liters <= 0:
        return
    usage = growspace.water_usage
    usage.total_liters = round(usage.total_liters + liters, 3)
    if from_monitored_tank:
        usage.monitored_tank_liters = round(usage.monitored_tank_liters + liters, 3)
    usage.daily_readings.append(
        {
            "date": reference_date,
            "liters": round(liters, 3),
            "source": WATER_SOURCE_MANUAL,
            "watering_id": watering_id,
            "user_id": user_id,
            "plant_id": plant_id,
            "watered_at": watered_at,
            "from_monitored_tank": from_monitored_tank,
        }
    )
    _trim_daily_readings(growspace)


def is_fully_metered(growspace: Growspace) -> bool:
    """Return whether the supply or every irrigation zone has a flow meter."""
    placements = {meter.placement for meter in growspace.environment_config.flow_meters}
    return bool(placements) and (
        "supply" in placements
        or all(zone.id in placements for zone in growspace.irrigation_zones)
    )


def is_tank_derived_mode(growspace: Growspace) -> bool:
    """Return whether a configured tank can measure water from its level."""
    return any(
        tank.volume_liters is not None
        for tank in growspace.environment_config.irrigation_tanks
    )


def _water_usage_today(
    growspace: Growspace, reference_date: str, *, exclude_monitored_tank: bool = False
) -> float:
    """Sum today's liters across all sources in WaterUsageData.daily_readings."""
    return round(
        sum(
            float(reading.get("liters", 0.0))
            for reading in growspace.water_usage.daily_readings
            if reading.get("date") == reference_date
            and "pending_attempt_id" not in reading
            and not (exclude_monitored_tank and reading.get("from_monitored_tank"))
        ),
        2,
    )


def compute_growspace_water(
    growspace: Growspace,
    trackers: Iterable[_TankTracker],
    *,
    reference_date: str | None = None,
) -> WaterUseFigures:
    """Compute the canonical [[Aggregate Water Use]] for one growspace.

    ``trackers`` are the growspace's cached ``TankWaterTracker`` instances
    (callers pass ``get_all_trackers_for_growspace(...).values()``). They are
    only consulted when the growspace is in Tank-Derived Water Mode.
    """
    if reference_date is None:
        reference_date = dt_util.now().date().isoformat()

    usage = growspace.water_usage
    fully_metered = is_fully_metered(growspace)
    use_tank = not fully_metered and is_tank_derived_mode(growspace)
    tracker_list = list(trackers) if use_tank else []
    if tracker_list:
        usage_today = _water_usage_today(
            growspace, reference_date, exclude_monitored_tank=True
        )
        usage_cycle = round(usage.total_liters - usage.monitored_tank_liters, 2)
        cycle_start = usage.cycle_start_date or None
        tank_today = sum(t.get_total_liters_today() for t in tracker_list)
        tank_cycle = sum(t.get_total_liters_since(cycle_start) for t in tracker_list)
        # Prior attempt writes are retained across a source change, as in ADR-0017.
        return WaterUseFigures(
            today=round(tank_today + usage_today, 2),
            cycle=round(tank_cycle + usage_cycle, 2),
            source="tank_derived",
        )

    return WaterUseFigures(
        today=_water_usage_today(
            growspace, reference_date, exclude_monitored_tank=use_tank
        ),
        cycle=round(
            usage.total_liters - (usage.monitored_tank_liters if use_tank else 0), 2
        ),
        source=WATER_SOURCE_METERED if fully_metered else "measured",
    )
