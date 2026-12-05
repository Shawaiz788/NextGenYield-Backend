from pydantic import BaseModel, Field, ConfigDict
from typing import Optional, List
from datetime import datetime


class EmployeeCreateRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    employee_name: str = Field(..., min_length=2, max_length=60)
    employee_phone: str = Field(..., min_length=10, max_length=20)
    role: str = Field("farmhand", max_length=30)  # farmhand, operator, agronomist, manager
    access_all_fields: bool = False
    assigned_field_ids: Optional[List[str]] = []
    invitation_message: Optional[str] = Field(None, max_length=300)


class AssignFieldsRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    field_ids: List[str]
    access_all_fields: bool = False


class FieldAssignmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    assignment_id: str
    employee_record_id: str
    field_id: str
    field_name: Optional[str] = None
    can_scan: bool
    can_edit_schedule: bool
    assigned_at: datetime


class EmployeeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    employee_record_id: str
    owner_id: str
    owner_name: Optional[str] = None
    owner_phone: Optional[str] = None
    owner_district: Optional[str] = None
    employee_user_id: Optional[str] = None
    employee_name: str
    employee_phone: str
    role: str
    status: str  # invited, active, rejected, suspended
    access_all_fields: bool
    invitation_message: Optional[str] = None
    invited_at: Optional[datetime] = None
    responded_at: Optional[datetime] = None
    created_at: datetime
    is_registered_user: bool = False
    assigned_fields: Optional[List[FieldAssignmentResponse]] = []


class EmployeeLookupResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    found: bool
    normalized_phone: str
    user_id: Optional[str] = None
    full_name: Optional[str] = None
    district: Optional[str] = None
    role: Optional[str] = None
    is_self: bool = False
    existing_status: Optional[str] = None  # invited, active, rejected, suspended, or None
