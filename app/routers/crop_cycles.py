from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from datetime import timedelta, datetime
from typing import List
import uuid
from app.database import get_db
from app.models.user import User
from app.models.field import Field
from app.models.crop_cycle import CropCycle
from app.models.schedule import FertilizerSchedule, IrrigationSchedule
from app.models.employee import FarmEmployee, FieldAssignment
from app.schemas.crop_cycle import (
    StartCropCycleRequest,
    CropCycleResponse,
    FertilizerScheduleResponse,
    IrrigationScheduleResponse,
)
from app.services.agronomic_engine import generate_default_schedules
from app.services.ruleset_loader import load_ruleset, normalize_fertilizer_type, normalize_variety
from app.core.dependencies import get_current_user

router = APIRouter(prefix="/crop-cycles", tags=["Crop Cycles & Management"])

@router.post("/start", response_model=CropCycleResponse, status_code=status.HTTP_201_CREATED)
def start_crop_cycle(
    req: StartCropCycleRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Use Case 4: Starting a Crop Cycle (Table 4.4 in F26-201).
    Activates an unstarted field by recording seed variety, seed provider, fertilizer brand,
    sowing technique, and sowing date, automatically generating the 140-day crop schedules.
    """
    field = db.query(Field).filter(Field.field_id == req.field_id).first()
    if not field:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Field not found")

    if field.user_id != current_user.user_id:
        from app.routers.employees import phone_variants
        emp = db.query(FarmEmployee).filter(
            ((FarmEmployee.employee_user_id == current_user.user_id) |
             (FarmEmployee.employee_phone.in_(phone_variants(current_user.phone_number)))),
            FarmEmployee.owner_id == field.user_id,
            FarmEmployee.status == "active",
        ).first()
        can_edit = False
        if emp:
            if emp.access_all_fields and emp.role == "manager":
                can_edit = True
            else:
                assignment = db.query(FieldAssignment).filter(
                    FieldAssignment.employee_record_id == emp.employee_record_id,
                    FieldAssignment.field_id == field.field_id,
                ).first()
                can_edit = bool(assignment and assignment.can_edit_schedule)
        if not emp or not can_edit:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission to start crop cycle denied")

    cycle_id = f"cyc_{uuid.uuid4().hex[:12]}"
    rs = load_ruleset()
    variety_key = normalize_variety(req.wheat_variety)
    maturity_days = int(rs["variety_profiles"][variety_key]["maturity_days"])
    target_harvest = req.target_harvest_date or (req.sowing_date + timedelta(days=maturity_days))
    fert_type_norm = normalize_fertilizer_type(req.fertilizer_type, req.fertilizer_company)

    # Persist optional soil & water profile updates onto real Field columns (Table 4.11)
    if req.soil_texture is not None:
        field.soil_texture = req.soil_texture
    if req.soil_fertility is not None:
        field.soil_fertility = req.soil_fertility
    if req.is_saline is not None:
        field.is_saline = bool(req.is_saline)
    if req.water_source is not None:
        field.water_source = req.water_source
    if req.warabandi_weekday is not None:
        field.warabandi_weekday = req.warabandi_weekday

    new_cycle = CropCycle(
        cycle_id=cycle_id,
        field_id=field.field_id,
        wheat_variety=req.wheat_variety,
        seed_company=req.seed_company,
        fertilizer_company=req.fertilizer_company,
        fertilizer_type=fert_type_norm,
        sowing_method=req.sowing_method,
        sowing_date=req.sowing_date,
        target_harvest_date=target_harvest,
        is_active=True,
    )
    db.add(new_cycle)

    field.current_cycle_id = cycle_id

    fert_list, irrig_list = generate_default_schedules(
        cycle_id,
        req.sowing_date,
        soil_texture=field.soil_texture or "Clay Loam",
        soil_fertility=field.soil_fertility or "medium",
        is_saline=bool(field.is_saline),
        wheat_variety=req.wheat_variety,
        fertilizer_company=req.fertilizer_company,
        fertilizer_type=fert_type_norm,
        sowing_method=req.sowing_method,
        water_source=field.water_source or "Canal Water / Tube Well",
        area_acres=float(field.area_acres or 1.0),
    )
    for fert in fert_list:
        db.add(fert)
    for irrig in irrig_list:
        db.add(irrig)

    db.commit()
    db.refresh(new_cycle)

    return CropCycleResponse(
        cycle_id=new_cycle.cycle_id,
        field_id=new_cycle.field_id,
        wheat_variety=new_cycle.wheat_variety,
        seed_company=new_cycle.seed_company,
        fertilizer_company=new_cycle.fertilizer_company,
        fertilizer_type=new_cycle.fertilizer_type,
        sowing_method=new_cycle.sowing_method,
        sowing_date=new_cycle.sowing_date,
        target_harvest_date=new_cycle.target_harvest_date,
        is_active=new_cycle.is_active,
        created_at=new_cycle.created_at,
        fertilizer_schedules=[FertilizerScheduleResponse.model_validate(f) for f in fert_list],
        irrigation_schedules=[IrrigationScheduleResponse.model_validate(i) for i in irrig_list],
    )

@router.get("/field/{field_id}/active", response_model=CropCycleResponse)
def get_active_crop_cycle_for_field(
    field_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Fetch the currently active crop cycle for a specific field,
    including all generated fertilizer and irrigation schedule milestones.
    Returns 404 if the field does not exist or has no active cycle.
    """
    field = db.query(Field).filter(Field.field_id == field_id).first()
    if not field:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Field with ID '{field_id}' not found"
        )

    # Allow owner, active delegated employee, OR any farmer when the field owner's profile is public.
    has_direct_access = (field.user_id == current_user.user_id)
    if not has_direct_access:
        from app.routers.employees import phone_variants
        emp = db.query(FarmEmployee).filter(
            ((FarmEmployee.employee_user_id == current_user.user_id) |
             (FarmEmployee.employee_phone.in_(phone_variants(current_user.phone_number)))),
            FarmEmployee.owner_id == field.user_id,
            FarmEmployee.status == "active",
        ).first()
        if emp:
            if emp.access_all_fields:
                has_direct_access = True
            else:
                assignment = db.query(FieldAssignment).filter(
                    FieldAssignment.employee_record_id == emp.employee_record_id,
                    FieldAssignment.field_id == field_id
                ).first()
                if assignment:
                    has_direct_access = True

    if not has_direct_access:
        owner = db.query(User).filter(User.user_id == field.user_id).first()
        owner_is_public = bool(getattr(owner, "is_profile_public", True)) if owner else True
        if not owner_is_public:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This farmer's profile is private. Field history is hidden."
            )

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
            detail=f"No active crop cycle found for field '{field_id}'"
        )

    ferts = (
        db.query(FertilizerSchedule)
        .filter(FertilizerSchedule.cycle_id == cycle.cycle_id)
        .order_by(FertilizerSchedule.split_number.asc())
        .all()
    )
    irrigs = (
        db.query(IrrigationSchedule)
        .filter(IrrigationSchedule.cycle_id == cycle.cycle_id)
        .order_by(IrrigationSchedule.target_das.asc())
        .all()
    )

    return CropCycleResponse(
        cycle_id=cycle.cycle_id,
        field_id=cycle.field_id,
        wheat_variety=cycle.wheat_variety,
        seed_company=cycle.seed_company,
        fertilizer_company=cycle.fertilizer_company,
        fertilizer_type=cycle.fertilizer_type,
        sowing_method=cycle.sowing_method,
        sowing_date=cycle.sowing_date,
        target_harvest_date=cycle.target_harvest_date,
        is_active=cycle.is_active,
        created_at=cycle.created_at,
        fertilizer_schedules=[FertilizerScheduleResponse.model_validate(f) for f in ferts],
        irrigation_schedules=[IrrigationScheduleResponse.model_validate(i) for i in irrigs],
    )

@router.get("/{cycle_id}", response_model=CropCycleResponse)
def get_cycle_details(
    cycle_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Retrieve active cycle along with its fertilizer and irrigation schedules."""
    cycle = db.query(CropCycle).filter(CropCycle.cycle_id == cycle_id).first()
    if not cycle:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Crop cycle not found")

    field = db.query(Field).filter(Field.field_id == cycle.field_id).first()
    if not field:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Associated field not found")

    if field.user_id != current_user.user_id:
        from app.routers.employees import phone_variants
        emp = db.query(FarmEmployee).filter(
            ((FarmEmployee.employee_user_id == current_user.user_id) |
             (FarmEmployee.employee_phone.in_(phone_variants(current_user.phone_number)))),
            FarmEmployee.owner_id == field.user_id,
            FarmEmployee.status == "active",
        ).first()
        if not emp:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
        if not emp.access_all_fields:
            assignment = db.query(FieldAssignment).filter(
                FieldAssignment.employee_record_id == emp.employee_record_id,
                FieldAssignment.field_id == field.field_id,
            ).first()
            if not assignment:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field not assigned to you")

    ferts = db.query(FertilizerSchedule).filter(FertilizerSchedule.cycle_id == cycle_id).order_by(FertilizerSchedule.split_number).all()
    irrigs = db.query(IrrigationSchedule).filter(IrrigationSchedule.cycle_id == cycle_id).order_by(IrrigationSchedule.target_das).all()

    return CropCycleResponse(
        cycle_id=cycle.cycle_id,
        field_id=cycle.field_id,
        wheat_variety=cycle.wheat_variety,
        seed_company=cycle.seed_company,
        fertilizer_company=cycle.fertilizer_company,
        fertilizer_type=cycle.fertilizer_type,
        sowing_method=cycle.sowing_method,
        sowing_date=cycle.sowing_date,
        target_harvest_date=cycle.target_harvest_date,
        is_active=cycle.is_active,
        created_at=cycle.created_at,
        fertilizer_schedules=[FertilizerScheduleResponse.model_validate(f) for f in ferts],
        irrigation_schedules=[IrrigationScheduleResponse.model_validate(i) for i in irrigs],
    )

@router.put("/fertilizer/{fertilizer_id}/apply", response_model=FertilizerScheduleResponse)
def mark_fertilizer_applied(
    fertilizer_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Farmer confirms fertilizer split has been applied to the field."""
    item = db.query(FertilizerSchedule).filter(FertilizerSchedule.fertilizer_id == fertilizer_id).first()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Fertilizer record not found")

    item.is_applied = True
    item.applied_at = datetime.utcnow()
    db.commit()
    db.refresh(item)
    return item

@router.put("/irrigation/{irrigation_id}/complete", response_model=IrrigationScheduleResponse)
def mark_irrigation_completed(
    irrigation_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Farmer marks irrigation milestone event completed."""
    item = db.query(IrrigationSchedule).filter(IrrigationSchedule.irrigation_id == irrigation_id).first()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Irrigation record not found")

    item.is_completed = True
    item.completed_at = datetime.utcnow()
    db.commit()
    db.refresh(item)
    return item
