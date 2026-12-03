from typing import List, Tuple, Optional
from datetime import date
import uuid
from app.models.schedule import FertilizerSchedule, IrrigationSchedule
from app.services.fertilizer_calculator import calculate_fertilizer_plan
from app.services.ruleset_loader import (
    load_ruleset,
    normalize_soil_texture,
    normalize_sowing_method,
)


def generate_default_schedules(
    cycle_id: str,
    sowing_date: date,
    *,
    soil_texture: Optional[str] = "Clay Loam",
    soil_fertility: Optional[str] = "medium",
    is_saline: bool = False,
    wheat_variety: Optional[str] = "Akbar-2019",
    fertilizer_company: Optional[str] = "FFC",
    fertilizer_type: Optional[str] = None,
    sowing_method: Optional[str] = "Drill Sowing",
    water_source: Optional[str] = "Canal Water / Tube Well",
    area_acres: float = 1.0,
) -> Tuple[List[FertilizerSchedule], List[IrrigationSchedule]]:
    """
    Generates deterministic wheat agronomic schedules from the versioned declarative ruleset
    (wheat_punjab_v1.json) & sequential brand-mapped fertilizer calculator.
    Backwards compatible with 2-argument calls: generate_default_schedules(cycle_id, sowing_date).
    """
    rs = load_ruleset()
    soil_key = normalize_soil_texture(soil_texture)
    soil_spec = rs["soil_profiles"][soil_key]
    sowing_key = normalize_sowing_method(sowing_method)

    fert_plan = calculate_fertilizer_plan(
        soil_fertility=soil_fertility or "medium",
        soil_texture=soil_key,
        is_saline=bool(is_saline),
        fertilizer_type=fertilizer_type,
        fertilizer_company=fertilizer_company,
        area_acres=area_acres,
        applied_split_numbers=[1],
        ruleset=rs,
    )

    fertilizers: List[FertilizerSchedule] = []
    for sp in fert_plan["splits"]:
        fertilizers.append(
            FertilizerSchedule(
                fertilizer_id=f"fert_{uuid.uuid4().hex[:12]}",
                cycle_id=cycle_id,
                split_number=int(sp["split_number"]),
                nutrient_type=str(sp["title_en"])[:78],
                target_das=int(sp["target_das"]),
                dose_per_acre=str(sp["dose_per_acre_en"])[:118],
                is_applied=(int(sp["split_number"]) == 1),
                applied_at=None,
            )
        )

    # Soil-adjusted critical irrigation milestones (AARI Faisalabad)
    cri_das = int(soil_spec["cri_das"])
    delta = int(soil_spec["irrigation_interval_delta_days"])
    source_label = (water_source or "Canal Water / Tube Well")[:38]
    bed_suffix = " (Furrow/Bed)" if sowing_key == "bed" else ""

    irrigations = [
        IrrigationSchedule(
            irrigation_id=f"irrig_{uuid.uuid4().hex[:12]}",
            cycle_id=cycle_id,
            event_name=f"1st CRI Irrigation{bed_suffix}"[:78],
            water_source=source_label,
            target_das=cri_das,
            is_completed=False,
        ),
        IrrigationSchedule(
            irrigation_id=f"irrig_{uuid.uuid4().hex[:12]}",
            cycle_id=cycle_id,
            event_name=f"2nd Tillering / Jointing Irrigation{bed_suffix}"[:78],
            water_source=source_label,
            target_das=max(38, 45 + delta),
            is_completed=False,
        ),
        IrrigationSchedule(
            irrigation_id=f"irrig_{uuid.uuid4().hex[:12]}",
            cycle_id=cycle_id,
            event_name=f"3rd Booting / Spike Irrigation{bed_suffix}"[:78],
            water_source=source_label,
            target_das=max(65, 75 + delta),
            is_completed=False,
        ),
        IrrigationSchedule(
            irrigation_id=f"irrig_{uuid.uuid4().hex[:12]}",
            cycle_id=cycle_id,
            event_name="4th Flowering / Anthesis Critical Irrigation"[:78],
            water_source=source_label,
            target_das=95,
            is_completed=False,
        ),
        IrrigationSchedule(
            irrigation_id=f"irrig_{uuid.uuid4().hex[:12]}",
            cycle_id=cycle_id,
            event_name="5th Grain Filling Light Irrigation"[:78],
            water_source=source_label,
            target_das=115,
            is_completed=False,
        ),
    ]

    return fertilizers, irrigations
