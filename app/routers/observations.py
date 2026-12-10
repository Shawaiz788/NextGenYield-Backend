from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form
from sqlalchemy.orm import Session
from typing import List
import uuid
from app.database import get_db
from app.models.user import User
from app.models.crop_cycle import CropCycle
from app.models.observation import FieldObservation
from app.schemas.observation import ObservationResponse
from app.services.supabase_storage import SupabaseStorageService
from app.core.dependencies import get_current_user

router = APIRouter(prefix="/observations", tags=["Field Observations & Timeline"])

@router.post("/", response_model=ObservationResponse, status_code=status.HTTP_201_CREATED)
async def create_field_observation(
    cycle_id: str = Form(...),
    stage_index: int = Form(...),
    stage_name: str = Form(...),
    confidence: float = Form(...),
    pitch_angle_deg: float = Form(...),
    blur_score: float = Form(...),
    das: int = Form(...),
    image: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Use Case 5 & 7: Crop Canopy Scanning and Timeline Logging (Table 4.5 & 4.7 in F26-201).
    Uploads canopy image to Supabase Storage and records observation record.
    """
    # Verify crop cycle exists
    cycle = db.query(CropCycle).filter(CropCycle.cycle_id == cycle_id).first()
    if not cycle:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Crop cycle not found")

    # Read image contents & upload to Supabase Storage
    image_bytes = await image.read()
    image_uri = SupabaseStorageService.upload_image(
        file_bytes=image_bytes,
        file_name=image.filename or "observation.jpg",
        content_type=image.content_type or "image/jpeg"
    )

    # Clamp numeric & string fields to match PostgreSQL column precision (Numeric(6,2), Numeric(5,2), Numeric(4,1))
    safe_stage_index = max(0, min(5, int(stage_index)))
    safe_stage_name = (stage_name or "unknown").strip()[:30]
    safe_confidence = round(max(0.0, min(100.0, float(confidence))), 2)
    safe_pitch = round(max(0.0, min(90.0, float(pitch_angle_deg))), 1)
    safe_blur = round(max(0.0, min(9999.99, float(blur_score))), 2)
    safe_das = max(0, min(365, int(das)))

    observation_id = f"obs_{uuid.uuid4().hex[:12]}"
    new_obs = FieldObservation(
        observation_id=observation_id,
        cycle_id=cycle_id,
        image_uri=image_uri,
        stage_index=safe_stage_index,
        stage_name=safe_stage_name,
        confidence=safe_confidence,
        pitch_angle_deg=safe_pitch,
        blur_score=safe_blur,
        das=safe_das,
    )
    db.add(new_obs)
    db.commit()
    db.refresh(new_obs)
    return new_obs

@router.get("/cycle/{cycle_id}", response_model=List[ObservationResponse])
def get_cycle_timeline(
    cycle_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Use Case 7: Timeline Tracking (Table 4.7 in F26-201).
    Retrieves chronological ledger of all visual observations logged since sowing.
    Respects the field owner's public/private profile visibility setting.
    """
    cycle = db.query(CropCycle).filter(CropCycle.cycle_id == cycle_id).first()
    if cycle:
        from app.models.field import Field
        from app.models.employee import FarmEmployee, FieldAssignment
        field = db.query(Field).filter(Field.field_id == cycle.field_id).first()
        if field and field.user_id != current_user.user_id:
            has_direct_access = False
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
                        FieldAssignment.field_id == field.field_id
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

    observations = db.query(FieldObservation).filter(
        FieldObservation.cycle_id == cycle_id
    ).order_by(FieldObservation.captured_at.asc()).all()
    return observations

