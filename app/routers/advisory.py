import uuid
from datetime import date, timedelta
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.user import User
from app.models.field import Field
from app.models.crop_cycle import CropCycle
from app.models.schedule import FertilizerSchedule, IrrigationSchedule
from app.models.observation import FieldObservation
from app.models.employee import FarmEmployee, FieldAssignment
from app.models.advisory import AgronomicAdvisoryRule, PeerShowcaseField, PeerShowcase, AdvisoryDecisionLog
from app.schemas.advisory import (
    ShowcaseCreateRequest,
    PeerShowcaseResponse,
    AdvisoryRuleResponse,
    DecisionEvaluateRequest,
    AgronomicDecisionResponse,
    DecisionLogSummaryResponse,
)
from app.services.decision_engine import evaluate_agronomic_decision
from app.services.ruleset_loader import load_ruleset
from app.services.weather_service import fetch_field_weather, build_weather_from_override
from app.core.dependencies import get_current_user

router = APIRouter(prefix="/advisory", tags=["Agronomic Advisory & Rules"])


def _verify_field_read_access(field: Field, current_user: User, db: Session) -> None:
    if field.user_id == current_user.user_id:
        return
    from app.routers.employees import phone_variants
    emp = db.query(FarmEmployee).filter(
        ((FarmEmployee.employee_user_id == current_user.user_id) |
         (FarmEmployee.employee_phone.in_(phone_variants(current_user.phone_number)))),
        FarmEmployee.owner_id == field.user_id,
        FarmEmployee.status == "active",
    ).first()
    if not emp:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied to this field")
    if not emp.access_all_fields:
        assigned = db.query(FieldAssignment).filter(
            FieldAssignment.employee_record_id == emp.employee_record_id,
            FieldAssignment.field_id == field.field_id,
        ).first()
        if not assigned:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field not assigned to you")


@router.get("/ruleset")
def get_active_ruleset_metadata():
    """Return active declarative ruleset version, prices_as_of, and precedence tiers (Report §4.4.4)."""
    rs = load_ruleset()
    return {
        "ruleset_version": rs["ruleset_version"],
        "prices_as_of": rs["prices_as_of"],
        "region": rs["region"],
        "crop": rs["crop"],
        "precedence_tiers": rs["precedence_tiers"],
        "rule_count": len(rs["rules"]),
    }


@router.get("/decision/{field_id}", response_model=AgronomicDecisionResponse)
def get_live_field_decision(
    field_id: str,
    as_of_date: Optional[date] = Query(None, description="Optional explicit date (YYYY-MM-DD) for deterministic replay"),
    observed_aphids_per_tiller: Optional[int] = Query(None, ge=0, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Live context-aware deterministic agronomic decision for an authenticated user's field.
    Fuses ViT-B/14 observations + GDD, FAO-56 water balance, 7-day Open-Meteo weather,
    soil/cultivar/fertilizer-chemistry profiles, and logs deduplicated snapshots.
    """
    field = db.query(Field).filter(Field.field_id == field_id).first()
    if not field:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Field not found")
    _verify_field_read_access(field, current_user, db)

    eval_date = as_of_date or date.today()
    cycle = None
    if field.current_cycle_id:
        cycle = db.query(CropCycle).filter(CropCycle.cycle_id == field.current_cycle_id, CropCycle.is_active == True).first()
    if not cycle:
        cycle = (
            db.query(CropCycle)
            .filter(CropCycle.field_id == field_id, CropCycle.is_active == True)
            .order_by(CropCycle.created_at.desc())
            .first()
        )
    if not cycle:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active crop cycle found for this field. Start a crop cycle first.",
        )

    fert_rows = (
        db.query(FertilizerSchedule)
        .filter(FertilizerSchedule.cycle_id == cycle.cycle_id)
        .order_by(FertilizerSchedule.split_number.asc())
        .all()
    )
    irrig_rows = (
        db.query(IrrigationSchedule)
        .filter(IrrigationSchedule.cycle_id == cycle.cycle_id)
        .order_by(IrrigationSchedule.target_das.asc())
        .all()
    )
    obs_rows = (
        db.query(FieldObservation)
        .filter(FieldObservation.cycle_id == cycle.cycle_id)
        .order_by(FieldObservation.captured_at.desc())
        .all()
    )

    latest_obs = None
    last_accepted_stage = None
    if obs_rows:
        top = obs_rows[0]
        latest_obs = {
            "stage_index": int(top.stage_index),
            "confidence": float(top.confidence),
            "captured_at": top.captured_at,
        }
        if len(obs_rows) > 1:
            last_accepted_stage = max(int(o.stage_index) for o in obs_rows[1:])

    soil_tex = field.soil_texture or (
        (field.boundary_geojson or {}).get("properties", {}).get("soil_texture")
        if isinstance(field.boundary_geojson, dict)
        else None
    ) or "Clay Loam"

    weather = fetch_field_weather(
        float(field.center_latitude) if field.center_latitude is not None else None,
        float(field.center_longitude) if field.center_longitude is not None else None,
        as_of_date=eval_date,
    )

    decision = evaluate_agronomic_decision(
        as_of_date=eval_date,
        sowing_date=cycle.sowing_date,
        wheat_variety=cycle.wheat_variety,
        soil_texture=soil_tex,
        soil_fertility=field.soil_fertility or "medium",
        is_saline=bool(field.is_saline),
        fertilizer_type=cycle.fertilizer_type,
        fertilizer_company=cycle.fertilizer_company,
        sowing_method=cycle.sowing_method,
        area_acres=float(field.area_acres or 1.0),
        water_source=field.water_source or "canal",
        warabandi_weekday=field.warabandi_weekday,
        weather=weather,
        fertilizer_schedules=[
            {
                "split_number": f.split_number,
                "target_das": f.target_das,
                "is_applied": bool(f.is_applied),
                "applied_at": f.applied_at,
            }
            for f in fert_rows
        ],
        irrigation_schedules=[
            {
                "event_name": i.event_name,
                "target_das": i.target_das,
                "is_completed": bool(i.is_completed),
                "completed_at": i.completed_at,
            }
            for i in irrig_rows
        ],
        latest_observation=latest_obs,
        last_accepted_stage=last_accepted_stage,
        observed_aphids_per_tiller=observed_aphids_per_tiller,
    )

    # Deduplicated logging: persist only if no log exists today OR hash changed (Review §3.5)
    try:
        latest_log = (
            db.query(AdvisoryDecisionLog)
            .filter(
                AdvisoryDecisionLog.field_id == field.field_id,
                AdvisoryDecisionLog.as_of_date == eval_date,
            )
            .order_by(AdvisoryDecisionLog.created_at.desc())
            .first()
        )
        should_log = (
            latest_log is None
            or latest_log.input_hash != decision["input_hash"]
            or latest_log.output_hash != decision["output_hash"]
        )
        if should_log:
            log_row = AdvisoryDecisionLog(
                log_id=f"dlog_{uuid.uuid4().hex[:12]}",
                field_id=field.field_id,
                cycle_id=cycle.cycle_id,
                user_id=current_user.user_id,
                ruleset_version=decision["ruleset_version"],
                as_of_date=eval_date,
                effective_stage_index=decision["effective_stage_index"],
                stage_source=decision["stage_fusion"]["stage_source"],
                weather_source=decision["weather_source"],
                input_hash=decision["input_hash"],
                output_hash=decision["output_hash"],
                input_context=decision["input_context"],
                computed_indices=decision["computed_indices"],
                decision_summary={
                    "irrigation": decision["irrigation"]["action_code"],
                    "fertilizer": decision["fertilizer"]["action_code"],
                    "protection": decision["protection"]["action_code"],
                    "harvest": decision["harvest"]["action_code"],
                    "rules_applied": [t["rule_id"] for t in decision["decision_trace"] if t["status"] == "APPLIED"],
                },
            )
            db.add(log_row)
            db.commit()
    except Exception:
        db.rollback()

    return decision


@router.get("/decision/{field_id}/history", response_model=List[DecisionLogSummaryResponse])
def get_field_decision_history(
    field_id: str,
    limit: int = Query(15, ge=1, le=60),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve deduplicated audit history of logged deterministic decisions for a field."""
    field = db.query(Field).filter(Field.field_id == field_id).first()
    if not field:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Field not found")
    _verify_field_read_access(field, current_user, db)

    rows = (
        db.query(AdvisoryDecisionLog)
        .filter(AdvisoryDecisionLog.field_id == field_id)
        .order_by(AdvisoryDecisionLog.created_at.desc())
        .limit(limit)
        .all()
    )
    return rows


@router.post("/evaluate", response_model=AgronomicDecisionResponse)
def evaluate_what_if_scenario(req: DecisionEvaluateRequest):
    """
    Stateless What-If Scenario Simulator endpoint.
    Evaluates any custom stage, soil, variety, fertilizer chemistry, and weather override
    deterministically WITHOUT writing to advisory_decision_logs.
    """
    eval_date = req.as_of_date or date.today()
    if req.sowing_date is not None:
        sow_date = req.sowing_date
        das_override = req.das
    else:
        default_das = req.das if req.das is not None else [24, 52, 76, 95, 116, 138][req.stage_index or 0]
        sow_date = eval_date - timedelta(days=default_das)
        das_override = default_das

    if req.weather_override is not None:
        weather = build_weather_from_override(req.weather_override.model_dump(exclude_none=True), eval_date)
    elif req.latitude is not None and req.longitude is not None:
        weather = fetch_field_weather(req.latitude, req.longitude, as_of_date=eval_date)
    else:
        # Clean neutral sunny baseline for simulator if no weather override or coords provided
        weather = build_weather_from_override(
            {"temperature_c": 21.0, "humidity_pct": 55.0, "wind_speed_kmh": 7.0, "wind_gust_kmh": 10.0, "rain_48h_mm": 0.0},
            eval_date,
        )

    fert_schedules = None
    if req.applied_splits is not None:
        applied_set = set(req.applied_splits)
        fert_schedules = [
            {"split_number": 1, "target_das": 0, "is_applied": 1 in applied_set},
            {"split_number": 2, "target_das": 22, "is_applied": 2 in applied_set},
            {"split_number": 3, "target_das": 52, "is_applied": 3 in applied_set},
        ]

    return evaluate_agronomic_decision(
        as_of_date=eval_date,
        sowing_date=sow_date,
        wheat_variety=req.wheat_variety,
        soil_texture=req.soil_texture,
        soil_fertility=req.soil_fertility,
        is_saline=req.is_saline,
        fertilizer_type=req.fertilizer_type,
        fertilizer_company=req.fertilizer_company,
        sowing_method=req.sowing_method,
        area_acres=req.area_acres,
        water_source=req.water_source,
        warabandi_weekday=req.warabandi_weekday,
        weather=weather,
        fertilizer_schedules=fert_schedules,
        explicit_stage_override=req.stage_index,
        explicit_das_override=das_override,
        observed_aphids_per_tiller=req.observed_aphids_per_tiller,
    )

@router.get("/rules", response_model=List[AdvisoryRuleResponse])
def get_all_advisory_rules(db: Session = Depends(get_db)):
    """
    Use Case 6: Retrieving Agronomic Advisory (Table 4.6 in F26-201).
    Returns deterministic agronomic guidance rules across all 6 phenological wheat stages.
    """
    rules = db.query(AgronomicAdvisoryRule).order_by(AgronomicAdvisoryRule.stage_index.asc()).all()
    return rules

@router.get("/rules/{stage_index}", response_model=AdvisoryRuleResponse)
def get_rule_by_stage(stage_index: int, db: Session = Depends(get_db)):
    """Fetch stage-specific deterministic advisory rule by index (0-5)."""
    rule = db.query(AgronomicAdvisoryRule).filter(
        AgronomicAdvisoryRule.stage_index == stage_index
    ).first()
    if not rule:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No advisory rule defined for stage index {stage_index}"
        )
    return rule

showcase_router = APIRouter(prefix="/showcase", tags=["Peer Showcase & Benchmarks"])

@showcase_router.get("/", response_model=List[PeerShowcaseResponse])
def get_peer_benchmarks(
    limit: int = Query(10, ge=1, le=50, description="Maximum number of top-yielding plots to return"),
    db: Session = Depends(get_db)
):
    """
    Use Case 9: Peer Showcase & Best-Practice Yield Benchmarks (Table 4.9 in F26-201).
    Returns verified top-yielding plots (54-62 Maunds/Acre), capped to Top 10 by default.
    """
    benchmarks = (
        db.query(PeerShowcaseField)
        .order_by(PeerShowcaseField.yield_maunds_per_acre.desc())
        .limit(limit)
        .all()
    )
    return benchmarks

@showcase_router.get("/{showcase_id}", response_model=PeerShowcaseResponse)
def get_showcase_playbook(showcase_id: str, db: Session = Depends(get_db)):
    """Retrieve complete 140-day agronomic playbook for a verified peer field."""
    item = db.query(PeerShowcaseField).filter(PeerShowcaseField.showcase_id == showcase_id).first()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Showcase field not found")
    return item

@showcase_router.post("/", response_model=PeerShowcaseResponse, status_code=status.HTTP_201_CREATED)
def submit_peer_showcase(
    req: ShowcaseCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Use Case 9: Peer Showcase & Best-Practice Yield Benchmarks (Table 4.9 in F26-201).
    Allows authenticated farmers to submit their verified harvest results and agronomic playbooks.
    """
    showcase_id = f"sc_{uuid.uuid4().hex[:10]}"
    
    # Determine region/district
    region_val = req.district or req.region or (current_user.district if hasattr(current_user, "district") and current_user.district else "Punjab")
    region_clean = "".join(ch for ch in region_val if ch.isalnum())
    region_slug = region_clean[:3].upper() if len(region_clean) >= 3 else "GEN"
    field_code = req.field_code or f"PK-{region_slug}-{uuid.uuid4().hex[:4].upper()}"

    # Metric yield calculation:
    # 1 Maund = 40 kg; 1 Acre = 4046.85642 m²
    actual_yield = req.actual_yield_maunds or req.yield_maunds_per_acre or 50.0
    yield_kg_sqm = req.yield_kg_sqm or round((actual_yield * 40.0) / 4046.85642, 2)

    # Harvest date fallback
    harvest_d = req.harvesting_date or req.harvest_date or (req.sowing_date + timedelta(days=140))

    # Format structured cycle_event_log
    event_log: List[Dict[str, Any]] = []
    if req.cycle_event_log:
        event_log = list(req.cycle_event_log)
    elif req.key_tactics:
        if isinstance(req.key_tactics, list):
            for i, item in enumerate(req.key_tactics):
                if isinstance(item, dict):
                    event_log.append(item)
                else:
                    event_log.append({"day": i * 20, "event": str(item)})
        elif isinstance(req.key_tactics, str):
            lines = [line.strip() for line in req.key_tactics.splitlines() if line.strip()]
            for i, line in enumerate(lines):
                event_log.append({"day": i * 20, "event": line})

    # Append submission metadata
    event_log.append({
        "title": req.title or req.field_name or f"{req.wheat_variety} Top Plot",
        "field_name": req.field_name or "",
        "photo_url": req.photo_url or "",
        "submitted_by_user_id": current_user.user_id,
        "submitted_by_name": current_user.full_name,
    })

    new_showcase = PeerShowcase(
        showcase_id=showcase_id,
        field_code=field_code,
        district=region_val,
        wheat_variety=req.wheat_variety,
        seed_company=req.seed_company or "Certified Local Seed",
        fertilizer_company=req.fertilizer_company or "FFC / Engro Standard",
        area_acres=req.area_acres or 1.0,
        shape_type=req.shape_type or "rectangle",
        yield_maunds_per_acre=actual_yield,
        yield_kg_sqm=yield_kg_sqm,
        sowing_date=req.sowing_date,
        harvest_date=harvest_d,
        cycle_event_log=event_log,
    )

    db.add(new_showcase)
    db.commit()
    db.refresh(new_showcase)
    return new_showcase
