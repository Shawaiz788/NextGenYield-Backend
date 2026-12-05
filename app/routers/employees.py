from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from typing import List
from datetime import datetime
import re
import uuid

from app.database import get_db
from app.models.user import User
from app.models.field import Field
from app.models.employee import FarmEmployee, FieldAssignment
from app.schemas.employee import (
    EmployeeCreateRequest,
    EmployeeResponse,
    AssignFieldsRequest,
    FieldAssignmentResponse,
    EmployeeLookupResponse,
)
from app.schemas.field import FieldResponse
from app.core.dependencies import get_current_user

router = APIRouter(prefix="/employees", tags=["Farm Team & Delegation"])

PAK_PHONE_RE = re.compile(r"^03\d{9}$")


def normalize_pk_phone(raw: str) -> str:
    """Normalize Pakistani mobile numbers to canonical 03XXXXXXXXX format."""
    cleaned = re.sub(r"[\s\-()]+", "", (raw or "").strip())
    if cleaned.startswith("+92") and len(cleaned) == 13:
        cleaned = "0" + cleaned[3:]
    elif cleaned.startswith("92") and len(cleaned) == 12:
        cleaned = "0" + cleaned[2:]
    return cleaned


def phone_variants(raw: str) -> List[str]:
    """Return canonical and +92 variants so DB lookups match regardless of stored format."""
    norm = normalize_pk_phone(raw)
    variants = [norm]
    if norm.startswith("03") and len(norm) == 11:
        variants.append("+92" + norm[1:])
    if raw and raw.strip() not in variants:
        variants.append(raw.strip())
    return variants


def _build_employee_response(emp: FarmEmployee, db: Session) -> EmployeeResponse:
    owner = db.query(User).filter(User.user_id == emp.owner_id).first()
    assignments = db.query(FieldAssignment).filter(
        FieldAssignment.employee_record_id == emp.employee_record_id
    ).all()

    field_assignments: List[FieldAssignmentResponse] = []
    for a in assignments:
        field = db.query(Field).filter(Field.field_id == a.field_id).first()
        field_assignments.append(
            FieldAssignmentResponse(
                assignment_id=a.assignment_id,
                employee_record_id=a.employee_record_id,
                field_id=a.field_id,
                field_name=field.field_name if field else "Field",
                can_scan=a.can_scan,
                can_edit_schedule=a.can_edit_schedule,
                assigned_at=a.assigned_at,
            )
        )

    is_registered = bool(emp.employee_user_id)
    if not is_registered:
        matched_user = db.query(User).filter(
            User.phone_number.in_(phone_variants(emp.employee_phone))
        ).first()
        is_registered = matched_user is not None

    return EmployeeResponse(
        employee_record_id=emp.employee_record_id,
        owner_id=emp.owner_id,
        owner_name=owner.full_name if owner else None,
        owner_phone=owner.phone_number if owner else None,
        owner_district=owner.district if owner else None,
        employee_user_id=emp.employee_user_id,
        employee_name=emp.employee_name,
        employee_phone=emp.employee_phone,
        role=emp.role,
        status=emp.status,
        access_all_fields=emp.access_all_fields,
        invitation_message=emp.invitation_message,
        invited_at=emp.invited_at or emp.created_at,
        responded_at=emp.responded_at,
        created_at=emp.created_at,
        is_registered_user=is_registered,
        assigned_fields=field_assignments,
    )


def _belongs_to_employee(emp: FarmEmployee, current_user: User) -> bool:
    if emp.employee_user_id and emp.employee_user_id == current_user.user_id:
        return True
    return normalize_pk_phone(emp.employee_phone) == normalize_pk_phone(current_user.phone_number)


@router.get("/", response_model=List[EmployeeResponse])
def list_employees(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all employees and pending/declined invitations managed by the farm owner."""
    employees = (
        db.query(FarmEmployee)
        .filter(FarmEmployee.owner_id == current_user.user_id)
        .order_by(FarmEmployee.created_at.desc())
        .all()
    )
    return [_build_employee_response(emp, db) for emp in employees]


@router.get("/lookup", response_model=EmployeeLookupResponse)
def lookup_employee_by_phone(
    phone: str = Query(..., description="Pakistani mobile number to look up (03XXXXXXXXX or +923XXXXXXXXX)"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Check if a Pakistani phone number belongs to a registered NextGenYield user before sending an invite."""
    norm_phone = normalize_pk_phone(phone)
    if not PAK_PHONE_RE.match(norm_phone):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid Pakistani mobile number. Use 03XXXXXXXXX or +923XXXXXXXXX.",
        )

    is_self = normalize_pk_phone(current_user.phone_number) == norm_phone
    variants = phone_variants(norm_phone)

    existing_emp = (
        db.query(FarmEmployee)
        .filter(
            FarmEmployee.owner_id == current_user.user_id,
            FarmEmployee.employee_phone.in_(variants),
        )
        .first()
    )

    matched_user = db.query(User).filter(User.phone_number.in_(variants)).first()
    if matched_user:
        return EmployeeLookupResponse(
            found=True,
            normalized_phone=norm_phone,
            user_id=matched_user.user_id,
            full_name=matched_user.full_name,
            district=matched_user.district,
            role=matched_user.role,
            is_self=is_self,
            existing_status=existing_emp.status if existing_emp else None,
        )

    return EmployeeLookupResponse(
        found=False,
        normalized_phone=norm_phone,
        is_self=is_self,
        existing_status=existing_emp.status if existing_emp else None,
    )


@router.post("/", response_model=EmployeeResponse, status_code=status.HTTP_201_CREATED)
def invite_employee(
    req: EmployeeCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Send a farm team invitation to an employee (status='invited').
    The employee must explicitly accept the invitation in their app before gaining access to any fields.
    """
    norm_phone = normalize_pk_phone(req.employee_phone)
    if not PAK_PHONE_RE.match(norm_phone):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Enter a valid Pakistani mobile number (03XXXXXXXXX or +923XXXXXXXXX).",
        )

    if normalize_pk_phone(current_user.phone_number) == norm_phone:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot invite yourself as a farm employee.",
        )

    variants = phone_variants(norm_phone)
    existing_user = db.query(User).filter(User.phone_number.in_(variants)).first()

    # Prevent duplicate active or pending invitations for the same phone under this owner
    existing_emp = (
        db.query(FarmEmployee)
        .filter(
            FarmEmployee.owner_id == current_user.user_id,
            FarmEmployee.employee_phone.in_(variants),
        )
        .first()
    )

    now = datetime.utcnow()
    if existing_emp:
        if existing_emp.status == "active":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This person is already an active member of your farm team.",
            )
        if existing_emp.status == "invited":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An invitation is already pending for this phone number.",
            )
        # Re-invite a previously rejected/suspended record cleanly
        existing_emp.employee_name = req.employee_name.strip()
        existing_emp.employee_phone = norm_phone
        existing_emp.employee_user_id = existing_user.user_id if existing_user else existing_emp.employee_user_id
        existing_emp.role = req.role
        existing_emp.status = "invited"
        existing_emp.access_all_fields = req.access_all_fields
        existing_emp.invitation_message = req.invitation_message.strip() if req.invitation_message else None
        existing_emp.invited_at = now
        existing_emp.responded_at = None
        employee = existing_emp
        db.query(FieldAssignment).filter(
            FieldAssignment.employee_record_id == employee.employee_record_id
        ).delete()
    else:
        emp_id = f"emp_{uuid.uuid4().hex[:8]}"
        employee = FarmEmployee(
            employee_record_id=emp_id,
            owner_id=current_user.user_id,
            employee_user_id=existing_user.user_id if existing_user else None,
            employee_name=req.employee_name.strip(),
            employee_phone=norm_phone,
            role=req.role,
            status="invited",
            access_all_fields=req.access_all_fields,
            invitation_message=req.invitation_message.strip() if req.invitation_message else None,
            invited_at=now,
            responded_at=None,
        )
        db.add(employee)
        db.flush()

    if req.assigned_field_ids and not req.access_all_fields:
        for f_id in req.assigned_field_ids:
            field = db.query(Field).filter(
                Field.field_id == f_id,
                Field.user_id == current_user.user_id,
            ).first()
            if field:
                db.add(
                    FieldAssignment(
                        assignment_id=f"asgn_{uuid.uuid4().hex[:8]}",
                        employee_record_id=employee.employee_record_id,
                        field_id=f_id,
                        can_scan=True,
                        can_edit_schedule=False,
                    )
                )

    db.commit()
    db.refresh(employee)
    return _build_employee_response(employee, db)


@router.post("/{employee_record_id}/resend", response_model=EmployeeResponse)
def resend_invitation(
    employee_record_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Manager resends a pending or previously declined invitation."""
    employee = db.query(FarmEmployee).filter(
        FarmEmployee.employee_record_id == employee_record_id,
        FarmEmployee.owner_id == current_user.user_id,
    ).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee record not found.")
    if employee.status == "active":
        raise HTTPException(status_code=400, detail="Employee has already accepted and is active.")

    employee.status = "invited"
    employee.invited_at = datetime.utcnow()
    employee.responded_at = None
    db.commit()
    db.refresh(employee)
    return _build_employee_response(employee, db)


@router.post("/{employee_record_id}/assign-fields", response_model=EmployeeResponse)
def assign_fields_to_employee(
    employee_record_id: str,
    req: AssignFieldsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update assigned fields for an existing employee or pending invitation."""
    employee = db.query(FarmEmployee).filter(
        FarmEmployee.employee_record_id == employee_record_id,
        FarmEmployee.owner_id == current_user.user_id,
    ).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee record not found.")

    employee.access_all_fields = req.access_all_fields
    db.query(FieldAssignment).filter(
        FieldAssignment.employee_record_id == employee_record_id
    ).delete()

    if not req.access_all_fields:
        for f_id in req.field_ids:
            field = db.query(Field).filter(
                Field.field_id == f_id,
                Field.user_id == current_user.user_id,
            ).first()
            if field:
                db.add(
                    FieldAssignment(
                        assignment_id=f"asgn_{uuid.uuid4().hex[:8]}",
                        employee_record_id=employee_record_id,
                        field_id=f_id,
                        can_scan=True,
                        can_edit_schedule=False,
                    )
                )

    db.commit()
    db.refresh(employee)
    return _build_employee_response(employee, db)


@router.delete("/{employee_record_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_employee(
    employee_record_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Remove an employee from the farm team or cancel/revoke a pending invitation."""
    employee = db.query(FarmEmployee).filter(
        FarmEmployee.employee_record_id == employee_record_id,
        FarmEmployee.owner_id == current_user.user_id,
    ).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found.")

    db.query(FieldAssignment).filter(
        FieldAssignment.employee_record_id == employee_record_id
    ).delete()
    db.delete(employee)
    db.commit()
    return None


# ==============================================================================
# Employee-Side Invitation & Membership Endpoints
# ==============================================================================

@router.get("/invitations", response_model=List[EmployeeResponse])
def get_my_invitations(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Retrieve all farm team invitations and active memberships addressed to the current user.
    Lazily binds employee_user_id for invitations sent before the employee registered.
    """
    variants = phone_variants(current_user.phone_number)
    records = (
        db.query(FarmEmployee)
        .filter(
            (FarmEmployee.employee_user_id == current_user.user_id)
            | (FarmEmployee.employee_phone.in_(variants))
        )
        .order_by(FarmEmployee.created_at.desc())
        .all()
    )

    updated = False
    for rec in records:
        if rec.employee_user_id is None:
            rec.employee_user_id = current_user.user_id
            updated = True
    if updated:
        db.commit()

    return [_build_employee_response(rec, db) for rec in records]


@router.post("/invitations/{employee_record_id}/accept", response_model=EmployeeResponse)
def accept_invitation(
    employee_record_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Accept a pending farm team invitation so delegated fields become accessible."""
    employee = db.query(FarmEmployee).filter(
        FarmEmployee.employee_record_id == employee_record_id
    ).first()
    if not employee or not _belongs_to_employee(employee, current_user):
        raise HTTPException(status_code=404, detail="Invitation not found.")

    if employee.status == "active":
        return _build_employee_response(employee, db)
    if employee.status != "invited":
        raise HTTPException(
            status_code=400,
            detail=f"Cannot accept invitation with current status '{employee.status}'.",
        )

    employee.status = "active"
    employee.employee_user_id = current_user.user_id
    employee.responded_at = datetime.utcnow()
    db.commit()
    db.refresh(employee)
    return _build_employee_response(employee, db)


@router.post("/invitations/{employee_record_id}/reject", response_model=EmployeeResponse)
def reject_invitation(
    employee_record_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Decline a pending farm team invitation. No field access is granted."""
    employee = db.query(FarmEmployee).filter(
        FarmEmployee.employee_record_id == employee_record_id
    ).first()
    if not employee or not _belongs_to_employee(employee, current_user):
        raise HTTPException(status_code=404, detail="Invitation not found.")

    if employee.status != "invited":
        raise HTTPException(
            status_code=400,
            detail=f"Cannot reject invitation with current status '{employee.status}'.",
        )

    employee.status = "rejected"
    employee.employee_user_id = current_user.user_id
    employee.responded_at = datetime.utcnow()
    db.commit()
    db.refresh(employee)
    return _build_employee_response(employee, db)


@router.post("/invitations/{employee_record_id}/leave", status_code=status.HTTP_204_NO_CONTENT)
def leave_farm_team(
    employee_record_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Allow an active employee to voluntarily leave a manager's farm team."""
    employee = db.query(FarmEmployee).filter(
        FarmEmployee.employee_record_id == employee_record_id
    ).first()
    if not employee or not _belongs_to_employee(employee, current_user):
        raise HTTPException(status_code=404, detail="Team membership not found.")

    if employee.status != "active":
        raise HTTPException(
            status_code=400,
            detail="Only active team memberships can be left.",
        )

    db.query(FieldAssignment).filter(
        FieldAssignment.employee_record_id == employee_record_id
    ).delete()
    db.delete(employee)
    db.commit()
    return None


@router.get("/assigned-to-me", response_model=List[FieldResponse])
def get_fields_assigned_to_me(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve all fields delegated to the currently logged in employee (accepted/active memberships only)."""
    variants = phone_variants(current_user.phone_number)
    emp_records = (
        db.query(FarmEmployee)
        .filter(
            (FarmEmployee.employee_user_id == current_user.user_id)
            | (FarmEmployee.employee_phone.in_(variants)),
            FarmEmployee.status == "active",
        )
        .all()
    )

    if not emp_records:
        return []

    assigned_fields = []
    seen_field_ids = set()

    for emp in emp_records:
        if emp.access_all_fields:
            owner_fields = db.query(Field).filter(Field.user_id == emp.owner_id).all()
            for f in owner_fields:
                if f.field_id not in seen_field_ids:
                    seen_field_ids.add(f.field_id)
                    assigned_fields.append(f)
        else:
            assignments = db.query(FieldAssignment).filter(
                FieldAssignment.employee_record_id == emp.employee_record_id
            ).all()
            for a in assignments:
                if a.field_id not in seen_field_ids:
                    f = db.query(Field).filter(Field.field_id == a.field_id).first()
                    if f:
                        seen_field_ids.add(f.field_id)
                        assigned_fields.append(f)

    return assigned_fields
