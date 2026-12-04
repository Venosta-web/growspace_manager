"""Golden contract fixture for the growspace ``get_data`` payload."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
import json
from pathlib import Path
from unittest.mock import patch

from freezegun import freeze_time
import pytest

from custom_components.growspace_manager.const import (
    DOMAIN,
    FanRegulationMode,
    IrrigationRecipeKind,
    PlantStage,
    ShotSizingMode,
    SteeringMode,
    SubstrateMediaType,
)
from custom_components.growspace_manager.coordinator import GrowspaceCoordinator
from custom_components.growspace_manager.domain.calibration_confidence import ZoneSetup
from custom_components.growspace_manager.domain.delivery_attempt import (
    AttemptTrigger,
    DeliveryAttempt,
    MeterEvidence,
    ValveReadback,
)
from custom_components.growspace_manager.domain.setup_preset import stamp_modules
from custom_components.growspace_manager.domain.supply_queue import SupplyClaim
from custom_components.growspace_manager.domain.tank_pump_disagreement import (
    DayComparison,
    DayVerdict,
    TankPumpDisagreement,
)
from custom_components.growspace_manager.domain.unattributed_flow import (
    UnattributedFlow,
)
from custom_components.growspace_manager.domain.zone_edit import (
    edited_zones,
    probe_documents,
)
from custom_components.growspace_manager.irrigation_coordinator import (
    IrrigationCoordinator,
)
from custom_components.growspace_manager.models import (
    ACInfinityDevice,
    ACInfinityGrowLight,
    CirculationFanConfig,
    CropSteeringRecipe,
    DrainConfig,
    DrainReading,
    DryingData,
    ECTargetRange,
    EnergyTracking,
    EnvironmentConfig,
    ExhaustFanConfig,
    FlowMeter,
    GrowLightConfig,
    Growspace,
    GrowspaceType,
    HarvestMetrics,
    IrrigationConfig,
    IrrigationProgram,
    IrrigationRecipe,
    IrrigationStrategy,
    IrrigationTank,
    MoistureEntry,
    PhenotypeScore,
    Plant,
    PlantGenetics,
    ProgramSlot,
    RecipeProvenance,
    ScheduleRecipe,
    SensorGroup,
    Subarea,
    SubstrateHistory,
    SubstrateProfile,
    TankWaterHistory,
    VisionCheckupConfig,
    VisionCheckupResult,
    WaterUsageData,
    WeightEntry,
)
from custom_components.growspace_manager.models.irrigation_recipe import AppliedRecipe
from custom_components.growspace_manager.websocket import websocket_get_growspace_data
from homeassistant.core import HomeAssistant
from tests.common import MockConfigEntry
from tests.zones import zoned

FIXTURE_PATH = (
    Path(__file__).parents[1] / "fixtures" / "contract" / "growspace_payload.json"
)
REGENERATION_COMMAND = (
    "../../.venv/bin/pytest tests/contract/test_growspace_payload_contract.py "
    "--regenerate-contract-fixture"
)
GROWSPACE_ID = "contract_growspace"


def _maximal_environment_config(prefix: str) -> EnvironmentConfig:
    """Return an environment config with every optional field populated."""
    temperature = f"sensor.{prefix}_temperature"
    humidity = f"sensor.{prefix}_humidity"
    vpd = f"sensor.{prefix}_vpd"
    light = f"sensor.{prefix}_light"
    tank = f"sensor.{prefix}_tank"
    return EnvironmentConfig(
        temperature_sensor=temperature,
        humidity_sensor=humidity,
        vpd_sensor=vpd,
        co2_sensor=f"sensor.{prefix}_co2",
        # Deliberately decimal and different from the inherited 20–60 default,
        # so the encoded band proves a custom override serializes as custom.
        soil_moisture_min=32.5,
        soil_moisture_max=54.0,
        veg_day_hours=18,
        flower_day_hours=12,
        temperature_sensors=[temperature, f"sensor.{prefix}_temperature_2"],
        humidity_sensors=[humidity, f"sensor.{prefix}_humidity_2"],
        vpd_sensors=[vpd, f"sensor.{prefix}_vpd_2"],
        light_sensors=[light],
        exhaust_fan_entities=[f"fan.{prefix}_exhaust"],
        circulation_fan_entities=[f"fan.{prefix}_circulation"],
        humidifier_entities=[f"humidifier.{prefix}"],
        dehumidifier_entities=[f"humidifier.{prefix}_dehumidifier"],
        growlight_entities=[f"light.{prefix}_growlight"],
        exhaust_fan_ac_infinity_devices=[
            ACInfinityDevice(
                mode_entity=f"select.{prefix}_exhaust_mode",
                speed_entity=f"number.{prefix}_exhaust_speed",
                on_speed=8,
            )
        ],
        circulation_fan_ac_infinity_devices=[
            ACInfinityDevice(
                mode_entity=f"select.{prefix}_circulation_mode",
                speed_entity=f"number.{prefix}_circulation_speed",
                on_speed=7,
            )
        ],
        humidifier_ac_infinity_devices=[
            ACInfinityDevice(
                mode_entity=f"select.{prefix}_humidifier_mode",
                speed_entity=f"number.{prefix}_humidifier_speed",
                on_speed=6,
            )
        ],
        dehumidifier_ac_infinity_devices=[
            ACInfinityDevice(
                mode_entity=f"select.{prefix}_dehumidifier_mode",
                speed_entity=f"number.{prefix}_dehumidifier_speed",
                on_speed=5,
            )
        ],
        growlight_ac_infinity_devices=[
            ACInfinityGrowLight(
                mode_entity=f"select.{prefix}_growlight_mode",
                on_time_entity=f"time.{prefix}_growlight_on",
                off_time_entity=f"time.{prefix}_growlight_off",
                power_entity=f"number.{prefix}_growlight_power",
                sunrise_switch_entity=f"switch.{prefix}_growlight_sunrise",
                sunrise_duration_entity=(f"number.{prefix}_growlight_sunrise_duration"),
            )
        ],
        sensor_coordinates={
            temperature: {"x": 0.25, "y": 0.5, "z": 1.25},
            humidity: {"x": 0.75, "y": 0.5, "z": 1.0},
        },
        sensor_groups=[
            SensorGroup(
                id=f"{prefix}-canopy",
                name="Canopy",
                x=0.5,
                y=0.5,
                z=1.2,
                temperature_sensors=[temperature],
                humidity_sensors=[humidity],
                vpd_sensors=[vpd],
            )
        ],
        camera_entities=[f"camera.{prefix}"],
        lung_room_temp_sensors=[f"sensor.{prefix}_lung_temperature"],
        snapshot_interval_hours=6,
        ph_sensors=[f"sensor.{prefix}_ph"],
        feed_ec_sensors=[f"sensor.{prefix}_feed_ec"],
        runoff_ec_sensors=[f"sensor.{prefix}_runoff_ec"],
        drain_volume_sensors=[f"sensor.{prefix}_drain_volume"],
        flow_meters=[
            FlowMeter(f"sensor.{prefix}_irrigation_flow", "supply"),
            FlowMeter(f"sensor.{prefix}_zone_flow", "default"),
        ],
        power_sensors=[f"sensor.{prefix}_power"],
        energy_sensors=[f"sensor.{prefix}_energy"],
        electricity_cost_per_kwh=0.32,
        dli_target_veg=32.0,
        dli_target_flower=44.0,
        lst_offset=-2.5,
        control_dehumidifier=True,
        dehumidifier_thresholds={"flower": {"target": 52.0, "tolerance": 3.0}},
        control_humidifier=True,
        humidifier_thresholds={"veg": {"target": 68.0, "tolerance": 4.0}},
        minimum_source_air_temperature=17.5,
        stress_threshold=0.65,
        mold_threshold=0.8,
        bayesian_options={"min_probability": 0.75, "observations": 4},
        irrigation_tanks=[
            IrrigationTank(
                sensor_entity=tank,
                name="nutrient_tank",
                warning_level=25.0,
                enable_prediction=True,
                enable_lights_bias=True,
                enable_vpd_weighting=True,
                volume_liters=120.0,
                stale_after_minutes=0,
                last_recorded_level=72.0,
                peak_level=95.0,
                water_history=TankWaterHistory(
                    snapshots=[
                        {
                            "timestamp": "2026-08-11T08:00:00+00:00",
                            "level_pct": 75.0,
                        }
                    ],
                    events=[
                        {
                            "timestamp": "2026-08-11T09:00:00+00:00",
                            "liters": 4.5,
                            "pct_delta": -3.75,
                            "event_type": "consumption",
                        },
                        {
                            "timestamp": "2026-08-10T18:00:00+00:00",
                            "liters": 30.0,
                            "pct_delta": 25.0,
                            "event_type": "refill",
                        },
                    ],
                ),
            )
        ],
        vision_checkup_config=VisionCheckupConfig(
            enabled=True,
            early_check_offset_minutes=45,
            mid_check_hours=5,
            late_check_offset_minutes=30,
            history_limit=20,
        ),
        circulation_fan_config=CirculationFanConfig(
            enabled=True,
            regulation_mode=FanRegulationMode.HUMIDITY,
            min_speed=20,
            max_speed=90,
            humidity_target=62.0,
            humidity_tolerance=4.0,
            temperature_target=25.5,
            temperature_tolerance=1.5,
            vpd_target=1.15,
            vpd_tolerance=0.15,
            critical_temp_low=17.0,
            critical_temp_high=33.0,
            critical_temp_hysteresis=1.5,
            wind_enabled=True,
            wind_period_seconds=90,
            wind_amplitude_pct=15,
            stage_vpd_enabled=True,
            stage_vpd_overrides={"flower": {"day": 1.3, "night": 1.1}},
        ),
        exhaust_fan_config=ExhaustFanConfig(
            enabled=True,
            min_speed=15,
            max_speed=85,
            temperature_target=26.0,
            temperature_tolerance=2.5,
            humidity_target=58.0,
            humidity_tolerance=5.0,
            vpd_target=1.2,
            vpd_tolerance=0.2,
            stage_vpd_enabled=True,
            stage_vpd_overrides={"veg": {"day": 1.0, "night": 0.8}},
            critical_temp_low=16.0,
            critical_temp_high=34.0,
            critical_temp_hysteresis=2.0,
        ),
        growlight_config=GrowLightConfig(
            enabled=True,
            power=80,
            sunrise_enabled=True,
            sunrise_minutes=30,
        ),
        vpd_optimal_overrides={
            "flower": {
                "day": {"low": 1.1, "high": 1.5},
                "night": {"low": 0.8, "high": 1.2},
            }
        },
    )


def _maximal_growspace() -> Growspace:
    """Return a growspace with every optional nested configuration populated."""
    environment_config = _maximal_environment_config("contract")
    # Non-default so the fixture proves the server-resolved crop-steering
    # photoperiod, rather than merely recording the default.
    environment_config.flower_day_hours = 11
    return zoned(
        Growspace(
            id=GROWSPACE_ID,
            name="Contract Growspace",
            dimensions={"width": 240.0, "depth": 120.0, "height": 220.0, "unit": "cm"},
            rows=2,
            plants_per_row=2,
            notification_target="notify.mobile_app_grower",
            setup_preset="coco_crop_steering",
            # Stamped, then hand-edited: the wire carries the edit, not the table.
            setup_modules={**stamp_modules("coco_crop_steering"), "substrate": False},
            created_at="2026-01-01T00:00:00+00:00",
            device_id="contract-growspace-device",
            environment_config=environment_config,
            irrigation_config=IrrigationConfig(
                irrigation_pump_entity="switch.contract_irrigation_pump",
                drain_pump_entity="switch.contract_drain_pump",
                irrigation_duration=45,
                drain_duration=30,
                irrigation_times=[{"time": "06:30", "duration": 45}],
                drain_times=[{"time": "07:00", "duration": 30}],
                veg_day_hours=18,
                pump_flow_rate_ml_per_sec=25.0,
                soil_trigger_percent=42.0,
                daily_volume_cap_liters=18.0,
                max_cycles_per_day=12,
                skip_during_dark=True,
                pause_on_low_tank=True,
                log_to_logbook=True,
                ec_target_ranges=[
                    ECTargetRange(stage="flower", feed_ec_min=1.8, feed_ec_max=2.2)
                ],
                auto_advance_p1_to_p2=True,
                auto_advance_p2_to_p3=True,
                # [[Program Hold]] consent, on rather than at its default so a drop
                # on the way to the card fails here (ADR-0030). The growspace
                # already holds its flower-week-3 slot's recipe, so the payload's
                # progression is a real ``up_to_date`` answer and the fixture never
                # depends on a stamp having fired.
                program_auto_advance=True,
                halt_on_runoff_ec_threshold=2.8,
                active_steering_phase="p2",
                phase_changed_at="2026-08-11T06:00:00+00:00",
            ),
            dehumidifier_config={"mode": "vpd", "minimum_runtime_minutes": 5},
            humidifier_config={"mode": "humidity", "minimum_runtime_minutes": 3},
            growspace_type=GrowspaceType.FLOWER,
            drain_config=DrainConfig(
                enabled=True,
                max_ec_delta=0.6,
                target_runoff_percent=18.0,
                readings=[
                    DrainReading(
                        timestamp="2026-08-11T10:00:00+00:00",
                        feed_ec=2.0,
                        drain_ec=2.4,
                        drain_volume_ml=450.0,
                        feed_volume_ml=2500.0,
                    )
                ],
                max_readings=150,
            ),
            energy_tracking=EnergyTracking(
                cycle_start_kwh=1024.5,
                cycle_start_date="2026-08-01",
                last_kwh_reading=1108.75,
            ),
            water_usage=WaterUsageData(
                total_liters=88.5,
                cycle_start_date="2026-08-01",
                daily_readings=[
                    {
                        "date": "2026-08-11",
                        "liters": 6.25,
                        "source": "manual",
                        "watering_id": "contract-watering",
                        "user_id": "contract-user",
                        "plant_id": "contract-plant",
                        "watered_at": "2026-08-11T08:30:00+00:00",
                        "from_monitored_tank": False,
                    }
                ],
                max_daily_readings=400,
            ),
            vision_checkup_history=[
                VisionCheckupResult(
                    timestamp="2026-08-11T07:00:00+00:00",
                    growspace_id=GROWSPACE_ID,
                    check_type="early",
                    snapshot_paths=["vision/contract-early.jpg"],
                    analysis="Healthy canopy with even growth.",
                    issues_detected=["minor_leaf_curl"],
                    severity="low",
                    recommendations=["Monitor source-air temperature."],
                )
            ],
            subareas=[
                Subarea(
                    id="contract-subarea",
                    name="Propagation Shelf",
                    environment_config=_maximal_environment_config("subarea"),
                    substrate_temperature_sensors=[
                        "sensor.subarea_substrate_temperature"
                    ],
                )
            ],
        ),
        strategy=IrrigationStrategy(
            enabled=True,
            lights_on_time="06:00:00",
            p0_duration_minutes=90,
            p2_stop_before_lights_off_minutes=75,
            target_vwc_percent=58.0,
            maintenance_dryback_percent=3.5,
            p1_shot_duration_seconds=12,
            p1_shot_interval_minutes=20,
            p2_shot_duration_seconds=9,
            p2_shot_interval_minutes=30,
            # [[Skip P2]] on rather than at its default, so the P2 pair above
            # travelling to the card alongside it is what proves the skip
            # bypasses that configuration instead of clearing it.
            skip_p2_after_p1=True,
            auto_light_tracking=True,
            detected_lights_on_time="05:58:00",
            shot_sizing_mode=ShotSizingMode.VOLUME,
            substrate_profile=SubstrateProfile(
                media_type=SubstrateMediaType.ROCKWOOL,
                liters_per_pot=7.5,
            ),
            p1_shot_volume_percent=4.5,
            p2_shot_volume_percent=3.0,
            dynamic_shot_enabled=True,
            dynamic_aggressiveness=1.2,
            dynamic_recovery=0.15,
            dynamic_shot_size_floor=0.6,
            dynamic_interval_ceiling=1.8,
            pore_ec_target_min=2.1,
            pore_ec_target_max=2.8,
            ec_modulation_enabled=True,
            declared_steering_mode=SteeringMode.GENERATIVE,
            # The [[Recipe Stamp]] provenance, populated non-null because both
            # fields are optional and a sparse fixture would not catch one being
            # dropped on the way to the card (ADR-0030). The id names the
            # crop-steering recipe below, whose values equal the setpoints
            # above — so the derived ``applied_recipe_drifted`` in the payload
            # is a real computed answer rather than a placeholder.
            applied_recipe=AppliedRecipe.from_recipe(
                _maximal_recipe_library()["contract-recipe-steering"]
            ),
            recipe_applied_at="2026-08-10T07:15:00+00:00",
            # The [[Irrigation Program]] binding, likewise non-null: it is
            # optional, and a sparse fixture would not catch it being dropped
            # on the way to the card (ADR-0030). It names the program below,
            # whose flower-week-3 slot is the one this growspace's plant
            # resolves to — so the payload's reported slot is a real resolution
            # rather than a placeholder.
            irrigation_program_id="contract-program",
        ),
        substrate_history=SubstrateHistory(
            events=[
                {
                    "event_type": "overnight",
                    "peak_timestamp": "2026-08-10T18:00:00+00:00",
                    "trough_timestamp": "2026-08-11T05:55:00+00:00",
                    "peak_vwc": 61.0,
                    "trough_vwc": 52.0,
                    "dryback": 9.0,
                },
                {
                    "event_type": "in_cycle",
                    "peak_timestamp": "2026-08-11T08:00:00+00:00",
                    "trough_timestamp": "2026-08-11T09:00:00+00:00",
                    "peak_vwc": 59.0,
                    "trough_vwc": 55.0,
                    "dryback": 4.0,
                },
            ],
            pending_overnight_peak=60.0,
            pending_overnight_peak_ts="2026-08-11T10:00:00+00:00",
            pending_overnight_trough=56.0,
            pending_overnight_trough_ts="2026-08-11T11:00:00+00:00",
            pending_incycle_peak=59.0,
            pending_incycle_peak_ts="2026-08-11T10:00:00+00:00",
            pending_incycle_trough=56.0,
            pending_incycle_trough_ts="2026-08-11T11:00:00+00:00",
            lit_period_max=61.0,
            lit_period_max_ts="2026-08-11T09:30:00+00:00",
            current_day="2026-08-11",
            shots_today=4,
            ec_trend_day="2026-08-11",
            ec_day_start_value=2.2,
            ec_day_start_ts="2026-08-11T06:00:00+00:00",
            ec_latest_value=2.5,
            ec_latest_ts="2026-08-11T11:00:00+00:00",
        ),
        soil_moisture_sensor="sensor.contract_soil_moisture",
        substrate_temperature_sensors=["sensor.contract_substrate_temperature"],
        bulk_ec_sensors=["sensor.contract_bulk_ec"],
        pore_ec_sensors=["sensor.contract_pore_ec"],
    )


def _maximal_plant() -> Plant:
    """Return a plant that exercises all optional plant wire fields."""
    return Plant(
        plant_id="contract-plant",
        growspace_id=GROWSPACE_ID,
        genetics=PlantGenetics(
            strain_id=101,
            phenotype_id=202,
            strain_name="Contract Cultivar",
            phenotype_name="Keeper A",
            generation="F2",
        ),
        row=1,
        col=1,
        stage=PlantStage.CURE,
        type="seed",
        device_id="contract-plant-device",
        seedling_start="2026-01-01T00:00:00+00:00",
        mother_start="2026-01-08T00:00:00+00:00",
        clone_start="2026-01-15T00:00:00+00:00",
        veg_start="2026-05-01T00:00:00+00:00",
        flower_start="2026-06-01T00:00:00+00:00",
        dry_start="2026-07-20T00:00:00+00:00",
        cure_start="2026-08-01T00:00:00+00:00",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-08-11",
        source_mother="mother-contract",
        seed_batch_id="batch-contract",
        sex="female",
        last_watered="2026-08-10T09:00:00+00:00",
        last_trained="2026-03-15T09:00:00+00:00",
        last_training_technique="low_stress_training",
        last_ipm="2026-07-01T09:00:00+00:00",
        last_ipm_type="beneficial_insects",
        phi_clearance_date="2026-08-15",
        stage_history=[
            {
                "stage": "seedling",
                "start": "2026-01-01T00:00:00+00:00",
                "end": "2026-02-01T00:00:00+00:00",
            },
            {
                "stage": "veg",
                "start": "2026-02-01T00:00:00+00:00",
                "end": "2026-04-01T00:00:00+00:00",
            },
            {
                "stage": "flower",
                "start": "2026-04-01T00:00:00+00:00",
                "end": "2026-05-01T00:00:00+00:00",
            },
            {
                "stage": "veg",
                "start": "2026-05-01T00:00:00+00:00",
                "end": "2026-06-01T00:00:00+00:00",
            },
            {
                "stage": "flower",
                "start": "2026-06-01T00:00:00+00:00",
                "end": "2026-07-20T00:00:00+00:00",
            },
            {
                "stage": "dry",
                "start": "2026-07-20T00:00:00+00:00",
                "end": "2026-08-01T00:00:00+00:00",
            },
            {
                "stage": "cure",
                "start": "2026-08-01T00:00:00+00:00",
                "end": None,
            },
        ],
        phenotype_score=PhenotypeScore(
            vigor=9,
            internodal_spacing=8,
            terpene_intensity=10,
            resin=9,
            mold_resistance=8,
            yield_potential=9,
            keeper=True,
            notes="Contract phenotype notes",
            updated_at="2026-08-01T12:00:00+00:00",
        ),
        harvest_metrics=HarvestMetrics(
            wet_weight=850.0,
            dry_weight=210.0,
            trim_weight=45.0,
            thc_percentage=24.5,
            cbd_percentage=0.8,
            terpene_profile="citrus, pine",
        ),
        drying_data=DryingData(
            weight_log=[
                WeightEntry(date="2026-07-20", weight_grams=850.0),
                WeightEntry(date="2026-07-25", weight_grams=260.0),
            ],
            moisture_log=[
                MoistureEntry(date="2026-07-24", moisture_percent=14.0),
                MoistureEntry(date="2026-07-25", moisture_percent=11.5),
            ],
            visual_tag="stems_snap",
        ),
    )


def _set_runtime_states(hass: HomeAssistant) -> None:
    """Populate live entity states read by the presentation layer."""
    states = {
        "sensor.contract_temperature": "25.4",
        "sensor.contract_temperature_2": "25.8",
        "sensor.contract_humidity": "58.0",
        "sensor.contract_humidity_2": "60.0",
        "sensor.contract_vpd": "1.25",
        "sensor.contract_vpd_2": "1.35",
        "sensor.contract_light": "on",
        "sensor.contract_soil_moisture": "56.0",
        "sensor.contract_bulk_ec": "2.1",
        "sensor.contract_pore_ec": "2.5",
        "sensor.contract_tank": "72.0",
        "sensor.contract_growspace_tank_depletion_nutrient_tank": "36.5",
        "fan.contract_exhaust": "on",
        "fan.contract_circulation": "on",
        "humidifier.contract": "on",
        "humidifier.contract_dehumidifier": "off",
        "switch.contract_irrigation_pump": "off",
        "switch.contract_drain_pump": "off",
    }
    for entity_id, state in states.items():
        attributes = (
            {"humidity": 52, "current_humidity": 58, "mode": "auto"}
            if entity_id == "humidifier.contract_dehumidifier"
            else {"status": "normal"}
            if "tank_depletion" in entity_id
            else {"unit_of_measurement": "%"}
            if "soil_moisture" in entity_id
            else None
        )
        hass.states.async_set(entity_id, state, attributes)


def _maximal_recipe_library() -> dict[str, IrrigationRecipe]:
    """Return one recipe of each kind, every optional field populated.

    Both kinds are present because the halves are disjoint: a library holding
    only crop-steering recipes would leave the schedule payload shape — and
    the ``null`` half of the other — outside the contract entirely.
    """
    return {
        "contract-recipe-steering": IrrigationRecipe(
            id="contract-recipe-steering",
            name="Flower week 3 — generative",
            kind=IrrigationRecipeKind.CROP_STEERING,
            provenance=RecipeProvenance(
                media_type=SubstrateMediaType.ROCKWOOL,
                liters_per_pot=7.5,
                pump_flow_rate_ml_per_sec=13.5,
                stage=PlantStage.FLOWER.value,
                week=3,
                lights_on_time="06:00:00",
                auto_light_tracking=True,
            ),
            crop_steering=CropSteeringRecipe(
                p0_duration_minutes=90,
                p2_stop_before_lights_off_minutes=75,
                target_vwc_percent=58.0,
                maintenance_dryback_percent=3.5,
                p1_shot_volume_percent=4.5,
                p1_shot_interval_minutes=20,
                p2_shot_volume_percent=3.0,
                p2_shot_interval_minutes=30,
                dynamic_shot_enabled=True,
                dynamic_aggressiveness=1.2,
                dynamic_recovery=0.15,
                dynamic_shot_size_floor=0.6,
                dynamic_interval_ceiling=1.8,
                pore_ec_target_min=2.1,
                pore_ec_target_max=2.8,
                ec_modulation_enabled=True,
            ),
            created_at="2026-08-04T09:00:00+00:00",
        ),
        "contract-recipe-schedule": IrrigationRecipe(
            id="contract-recipe-schedule",
            name="Veg timer",
            kind=IrrigationRecipeKind.SCHEDULE,
            provenance=RecipeProvenance(
                media_type=SubstrateMediaType.COCO,
                liters_per_pot=5.0,
                pump_flow_rate_ml_per_sec=11.0,
                stage=PlantStage.VEG.value,
                week=2,
                drain_times=[{"time": "19:30:00", "duration": 20}],
                drain_duration=20,
                daily_volume_cap_liters=14.0,
                max_cycles_per_day=8,
                skip_during_dark=True,
            ),
            schedule=ScheduleRecipe(
                irrigation_times=[{"time": "07:30:00", "duration": 45}],
                irrigation_duration=45,
            ),
            created_at="2026-08-05T09:00:00+00:00",
        ),
    }


def _maximal_program_library() -> dict[str, IrrigationProgram]:
    """Return one program spanning both stages and both recipe kinds.

    The flower week-3 slot is the one the fixture growspace resolves to; the
    others exist so the payload carries a plan rather than a single row, and
    so a slot referencing the *schedule* recipe proves a program is indifferent
    to which half a recipe holds.
    """
    return {
        "contract-program": IrrigationProgram(
            id="contract-program",
            name="Full run — coco",
            slots=[
                ProgramSlot(stage="veg", week=1, recipe_id="contract-recipe-schedule"),
                ProgramSlot(
                    stage="flower", week=1, recipe_id="contract-recipe-steering"
                ),
                ProgramSlot(
                    stage="flower", week=3, recipe_id="contract-recipe-steering"
                ),
            ],
            created_at="2026-08-06T09:00:00+00:00",
        ),
    }


def _live_plant() -> Plant:
    """Return one live flowering plant, 15 days in — flower week 3.

    The maximal plant above is in cure so that every lifecycle timestamp has a
    value, which means it is not on the irrigation line and
    ``resolve_feed_stage_week`` answers "no live cohort". This second plant
    exists so the fixture's [[Irrigation Program]] resolves to a real slot:
    without it, ``irrigation.program.slot`` and ``.recipe`` would be null and a
    dropped field there would sail through CI (ADR-0030).
    """
    return Plant(
        plant_id="contract-live-plant",
        growspace_id=GROWSPACE_ID,
        row=1,
        col=2,
        stage=PlantStage.FLOWER,
        type="clone",
        veg_start="2026-06-01T00:00:00+00:00",
        flower_start="2026-07-27T00:00:00+00:00",
        created_at="2026-06-01T00:00:00+00:00",
    )


def _raised_disagreement() -> TankPumpDisagreement:
    """Return a raised Tank–Pump Disagreement with every kind of judged day.

    It is about the growspace's one measured tank, so the coordinator keeps it
    rather than starting the comparison afresh.
    """
    return TankPumpDisagreement(
        tanks=("sensor.contract_tank",),
        first_day=date(2026, 8, 5),
        evaluated_through=date(2026, 8, 10),
        raised_on=date(2026, 8, 10),
        days=(
            DayComparison(date(2026, 8, 6), DayVerdict.AGREES, 9.8, 0.0, 9.5),
            DayComparison(date(2026, 8, 7), DayVerdict.NO_ATTEMPT, 1.2, 0.0, 0.0),
            DayComparison(date(2026, 8, 8), DayVerdict.TANK_UNKNOWN, 3.4, 0.0, 8.0),
            DayComparison(date(2026, 8, 9), DayVerdict.DISAGREES, 14.4, 2.0, 8.1),
            DayComparison(date(2026, 8, 10), DayVerdict.DISAGREES, 12.4, 0.0, 8.1),
        ),
    )


def _metered_shots(
    growspace: Growspace, zone_id: str, ratio: float, count: int
) -> list[DeliveryAttempt]:
    """Return ``count`` shots into the zone, each metered at ``ratio`` × its estimate.

    Delivered under the zone's setup as configured, so they are its Calibration
    Confidence evidence.
    """
    zone = next(zone for zone in growspace.irrigation_zones if zone.id == zone_id)
    setup = ZoneSetup.of_zone(zone, growspace.environment_config.flow_meters)
    assert setup.meter is not None
    shots = []
    for index in range(count):
        on = datetime(2026, 8, 10, 6, tzinfo=UTC) + timedelta(hours=index)
        attempt = (
            DeliveryAttempt.requested(
                attempt_id=f"contract-{zone_id}-{index}",
                growspace_id=growspace.id,
                output="switch.contract_irrigation_pump",
                trigger=AttemptTrigger.SCHEDULE,
                planned_s=60.0,
                flow_rate_ml_per_sec=zone.pump_flow_rate_ml_per_sec,
                requested_at=on,
                zone_id=zone_id,
            )
            .commanded(on)
            .confirmed_on(on, on.date())
        )
        attempt = replace(
            attempt, valves=tuple(ValveReadback(v, on, on) for v in zone.valves)
        ).closed(off_commanded_at=on + timedelta(seconds=60))
        assert attempt.estimated_l is not None
        shots.append(
            attempt.metered(
                MeterEvidence(setup.meter, "cumulative_total", "L"),
                attempt.estimated_l * ratio,
            )
        )
    return shots


async def _build_contract_payload(hass: HomeAssistant) -> dict[str, object]:
    """Build the fixture payload through the real ``get_data`` path."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={
            "notification_settings": {
                "criticalCooldownMinutes": 8,
                "warningCooldownMinutes": 45,
                "recoveryCooldownMinutes": 12,
                "escalationDelayMinutes": 20,
                "minStressDurationSeconds": 180,
                "warningPersistenceMinutes": 15,
            },
            "ai_settings": {"ai_auto_alerts": False},
            "timed_notifications": [
                {
                    "id": "contract-notification",
                    "message": "Inspect irrigation runoff",
                    "trigger_type": "flower_start",
                    "day": 14,
                    "growspace_ids": [GROWSPACE_ID],
                }
            ],
        },
    )
    entry.add_to_hass(hass)
    coordinator = GrowspaceCoordinator.build(hass, entry, data={})
    coordinator._data_repository.add_growspace(_maximal_growspace())
    growspace = coordinator.growspaces[GROWSPACE_ID]
    candidate = edited_zones(
        growspace,
        "add",
        {
            "zone_id": "north",
            "name": "North",
            "cells": [[2, 1], [2, 2]],
            "valves": ["switch.contract_north_valve"],
            "default_valves": ["switch.contract_south_valve"],
            "probes": [
                {
                    "entity_id": "sensor.contract_north_moisture",
                    "quantity": "moisture",
                    "role": "control",
                    "cell": [2, 1],
                    "name": "North control",
                }
            ],
        },
    )
    growspace.irrigation_zones = candidate.irrigation_zones
    # A rate of its own, so its shots have estimates for the meter to check.
    next(
        zone for zone in growspace.irrigation_zones if zone.id == "north"
    ).pump_flow_rate_ml_per_sec = 20.0
    growspace.default_zone.probe_cells = {
        probe["entity_id"]: (1, 1) for probe in probe_documents(growspace.default_zone)
    }
    coordinator._data_repository.add_plant(_maximal_plant())
    coordinator._data_repository.add_plant(_live_plant())
    coordinator._recipe_library.load_data(_maximal_recipe_library())
    coordinator._program_library.load_data(_maximal_program_library())
    _set_runtime_states(hass)
    hass.states.async_set(
        "sensor.contract_north_moisture", "43", {"unit_of_measurement": "%"}
    )
    growspace.default_zone.moisture_witness_sensors = ["sensor.contract_witness"]
    growspace.default_zone.probe_cells["sensor.contract_witness"] = (1, 2)
    hass.states.async_set("sensor.contract_witness", "50", {"unit_of_measurement": "%"})
    irrigation = IrrigationCoordinator(hass, entry, GROWSPACE_ID, coordinator)
    _ = irrigation.control_measurement
    irrigation._response_watch.unresponsive_since = datetime(
        2026, 8, 11, 12, tzinfo=UTC
    )
    north = IrrigationCoordinator(
        hass, entry, GROWSPACE_ID, coordinator, zone_id="north", supply=irrigation
    )
    irrigation.register_zone_runtime(north)
    _ = north.control_measurement
    north._response_watch.unresponsive_since = datetime(2026, 8, 11, 12, tzinfo=UTC)
    irrigation._deliveries.calibration = _raised_disagreement()
    # The supply meter read water outside its shots on two days; the zone
    # meter read none it could not attribute, so its days are empty.
    irrigation._deliveries.unattributed_flow = UnattributedFlow().added(
        "sensor.contract_irrigation_flow",
        ((date(2026, 8, 10), 0.84), (date(2026, 8, 11), 0.125)),
    )
    # One zone Verified and one Disputed, so both stages and a numeric median
    # ratio reach the wire.
    irrigation._deliveries.attempts.extend(
        _metered_shots(growspace, growspace.default_zone.id, 1.02, 5)
        + _metered_shots(growspace, "north", 1.3, 6)
    )
    due = datetime(2026, 8, 11, 11, 58, tzinfo=UTC)
    irrigation._serving_claim = SupplyClaim(
        growspace.default_zone.id, due, "steering", 0
    )
    irrigation._supply_queue.claim("north", due, "steering")
    irrigation._supply_queue.claim(growspace.default_zone.id, due, "manual")
    coordinator._subsystem_manager.irrigation_coordinators[GROWSPACE_ID] = irrigation

    frozen_now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    with (
        patch("homeassistant.util.dt.now", return_value=frozen_now),
        patch("homeassistant.util.dt.utcnow", return_value=frozen_now),
    ):
        payload = await websocket_get_growspace_data(
            hass,
            coordinator,
            {
                "id": 1,
                "type": f"{DOMAIN}/get_data",
                "growspace_id": GROWSPACE_ID,
            },
        )
    assert isinstance(payload, dict)
    return payload


@freeze_time("2026-08-11 12:00:00", tz_offset=0)
@pytest.mark.asyncio
async def test_growspace_payload_contract(
    hass: HomeAssistant, pytestconfig: pytest.Config
) -> None:
    """Keep the real ``get_data`` payload in sync with the golden fixture."""
    payload = json.loads(json.dumps(await _build_contract_payload(hass)))

    supply = payload["irrigation"]["supply"]
    assert supply["open_zone_id"] == "default"
    assert [claim["source"] for claim in supply["claims"]] == ["manual", "steering"]
    assert all(
        claim["due_at"] == "2026-08-11T11:58:00+00:00" for claim in supply["claims"]
    )
    zones = payload["irrigation"]["zones"]
    assert len(zones) == 2
    for zone in zones:
        assert zone["cells"] and zone["valves"] and zone["probes"]
        assert zone["active_steering_phase"] in {"p1", "p2", "p3"}
        if zone["id"] == "north":
            assert zone["control_measurement"]["probe"]["role"] == "control"
            assert zone["witness_substitution"] is None
            assert zone["vwc"] is None
            assert zone["degraded_control"] == {
                "cause": "probe_unresponsive",
                "since": "2026-08-11T12:00:00+00:00",
            }
        else:
            assert zone["control_measurement"]["probe"]["role"] == "witness"
            assert (
                zone["control_measurement"]["substitute_for"]
                == "sensor.contract_soil_moisture"
            )
            assert zone["witness_substitution"] == {
                "entity_id": "sensor.contract_witness",
                "offset": 6.0,
                "since": "2026-08-11T12:00:00+00:00",
            }
            assert zone["vwc"] == 56.0
            assert zone["degraded_control"] is None
        assert zone["state"] in {"ready", "running", "inhibited"}
        assert "substrate" in zone and "score" in zone["substrate"]
        assert all(
            probe["cell"] and probe["role"] and probe["health"]
            for probe in zone["probes"]
        )

    assert payload["environment"]["flow_meters"] == [
        {"entity_id": "sensor.contract_irrigation_flow", "placement": "supply"},
        {"entity_id": "sensor.contract_zone_flow", "placement": "default"},
    ]
    assert "irrigation_flow_sensors" not in payload["environment"]
    assert payload["calibration"]["unattributed_flow"] == [
        {
            "entity_id": "sensor.contract_irrigation_flow",
            "placement": "supply",
            "days": [
                {"date": "2026-08-10", "unattributed_l": 0.84},
                {"date": "2026-08-11", "unattributed_l": 0.125},
            ],
        },
        {"entity_id": "sensor.contract_zone_flow", "placement": "default", "days": []},
    ]

    if pytestconfig.getoption("regenerate_contract_fixture"):
        FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE_PATH.write_text(
            f"{json.dumps(payload, indent=2, sort_keys=True)}\n", encoding="utf-8"
        )

    assert FIXTURE_PATH.exists(), (
        "Growspace contract fixture is missing. Regenerate it with: "
        f"{REGENERATION_COMMAND}"
    )
    assert payload == json.loads(FIXTURE_PATH.read_text(encoding="utf-8")), (
        "Growspace payload changed. Review the contract diff, then regenerate with: "
        f"{REGENERATION_COMMAND}"
    )
