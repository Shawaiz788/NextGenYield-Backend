"""
backend/app/schemas/advisory.py
Pydantic v2 schemas for deterministic advisory rules and peer farmer showcase benchmarks.
"""
from pydantic import BaseModel, Field, ConfigDict, model_validator
from typing import Optional, List, Dict, Any, Union
from datetime import date, datetime

class ShowcaseCreateRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    title: Optional[str] = Field(None, min_length=2, max_length=100, description="Title of the showcase plot")
    field_name: Optional[str] = Field(None, max_length=50, description="Farmer field name or plot identifier")
    field_code: Optional[str] = Field(None, max_length=50, description="Unique field code e.g. PK-FSD-01")
    region: Optional[str] = Field(None, max_length=50, description="District or agricultural zone e.g. Faisalabad")
    district: Optional[str] = Field(None, max_length=50, description="District name")
    wheat_variety: str = Field(..., min_length=2, max_length=50, description="Wheat cultivar name e.g. Akbar-2019, Dilkash-20")
    actual_yield_maunds: Optional[float] = Field(None, gt=0, description="Actual recorded yield in Maunds per Acre")
    yield_maunds_per_acre: Optional[float] = Field(None, gt=0, description="Actual recorded yield in Maunds per Acre")
    yield_kg_sqm: Optional[float] = Field(None, gt=0, description="Calculated yield in kg/m²")
    sowing_date: date = Field(..., description="Date of sowing (YYYY-MM-DD)")
    harvesting_date: Optional[date] = Field(None, description="Date of harvest (YYYY-MM-DD)")
    harvest_date: Optional[date] = Field(None, description="Date of harvest (YYYY-MM-DD)")
    key_tactics: Optional[Union[str, List[str], List[Dict[str, Any]]]] = Field(
        None, description="Key agronomic practices or event playbook"
    )
    cycle_event_log: Optional[List[Dict[str, Any]]] = Field(
        default_factory=list, description="Chronological event log"
    )
    photo_url: Optional[str] = Field(None, description="URL of field canopy photo or harvest verification")
    seed_company: Optional[str] = Field("Punjab Seed Corporation (PSC)", max_length=60, description="Seed company or provider")
    fertilizer_company: Optional[str] = Field("Fauji Fertilizer Company (FFC)", max_length=60, description="Fertilizer provider")
    area_acres: Optional[float] = Field(1.0, gt=0, description="Plot area in acres")
    shape_type: Optional[str] = Field("rectangle", description="Field shape type (square, rectangle, polygon, circle)")

class PeerShowcaseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    showcase_id: str
    field_code: str
    district: str
    wheat_variety: str
    seed_company: str
    fertilizer_company: str
    area_acres: float
    shape_type: str
    yield_maunds_per_acre: float
    yield_kg_sqm: float
    sowing_date: date
    harvest_date: date
    cycle_event_log: List[Dict[str, Any]]

class AdvisoryRuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    rule_id: str
    stage_index: int
    stage_name: str
    summary_text_en: str
    summary_text_ur: str
    irrigation_advice_en: str
    irrigation_advice_ur: str
    nutrient_advice_en: str
    nutrient_advice_ur: str
    risk_alerts: List[Dict[str, Any]]
    audio_script_ur: str
    # Compatibility aliases for mobile clients
    water_recommendation: Optional[str] = None
    critical_nutrient: Optional[str] = None
    primary_action: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def populate_compat_advisory_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if not data.get("water_recommendation"):
                data["water_recommendation"] = data.get("irrigation_advice_en", "")
            if not data.get("critical_nutrient"):
                data["critical_nutrient"] = data.get("nutrient_advice_en", "")
            if not data.get("primary_action"):
                data["primary_action"] = data.get("nutrient_advice_en", "")
        else:
            try:
                water = getattr(data, "irrigation_advice_en", "")
                nutrient = getattr(data, "nutrient_advice_en", "")
                if not getattr(data, "water_recommendation", None):
                    setattr(data, "water_recommendation", water)
                if not getattr(data, "critical_nutrient", None):
                    setattr(data, "critical_nutrient", nutrient)
                if not getattr(data, "primary_action", None):
                    setattr(data, "primary_action", nutrient)
            except Exception:
                pass
        return data


class WeatherOverrideInput(BaseModel):
    """Optional What-If Simulator weather overrides."""
    simulate_weather_unavailable: bool = False
    temperature_c: Optional[float] = Field(None, ge=-10, le=55)
    temp_max_c: Optional[float] = Field(None, ge=-5, le=55)
    temp_min_c: Optional[float] = Field(None, ge=-15, le=45)
    humidity_pct: Optional[float] = Field(None, ge=5, le=100)
    wind_speed_kmh: Optional[float] = Field(None, ge=0, le=120)
    wind_gust_kmh: Optional[float] = Field(None, ge=0, le=160)
    rain_24h_mm: Optional[float] = Field(None, ge=0, le=300)
    rain_48h_mm: Optional[float] = Field(None, ge=0, le=400)
    rain_72h_mm: Optional[float] = Field(None, ge=0, le=500)
    et0_mm: Optional[float] = Field(None, ge=0.5, le=15)
    rust_wet_hours_48h: Optional[int] = Field(None, ge=0, le=48)
    forecast_days: Optional[List[Dict[str, Any]]] = None
    past_days: Optional[List[Dict[str, Any]]] = None


class DecisionEvaluateRequest(BaseModel):
    """Stateless What-If Scenario Simulator request (never persists logs to DB)."""
    as_of_date: Optional[date] = None
    sowing_date: Optional[date] = None
    stage_index: Optional[int] = Field(None, ge=0, le=5)
    das: Optional[int] = Field(None, ge=0, le=180)
    wheat_variety: str = Field("Akbar-2019", max_length=50)
    soil_texture: str = Field("Clay Loam", max_length=25)
    soil_fertility: str = Field("medium", max_length=15)
    is_saline: bool = False
    fertilizer_type: Optional[str] = Field("dap_urea", max_length=30)
    fertilizer_company: Optional[str] = Field("FFC", max_length=60)
    sowing_method: str = Field("Drill Sowing", max_length=30)
    area_acres: float = Field(5.0, gt=0, le=5000)
    water_source: Optional[str] = Field("canal", max_length=30)
    warabandi_weekday: Optional[int] = Field(None, ge=0, le=6)
    applied_splits: Optional[List[int]] = None
    observed_aphids_per_tiller: Optional[int] = Field(None, ge=0, le=500)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    weather_override: Optional[WeatherOverrideInput] = None


class AgronomicDecisionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ruleset_version: str
    as_of_date: str
    effective_stage_index: int
    effective_stage_name_en: str
    effective_stage_name_ur: str
    stage_fusion: Dict[str, Any]
    weather_source: str
    weather_windows_available: bool
    degraded_notice_en: Optional[str] = None
    degraded_notice_ur: Optional[str] = None
    input_context: Dict[str, Any]
    computed_indices: Dict[str, Any]
    irrigation: Dict[str, Any]
    fertilizer: Dict[str, Any]
    protection: Dict[str, Any]
    harvest: Dict[str, Any]
    fertilizer_plan: Dict[str, Any]
    decision_trace: List[Dict[str, Any]]
    audio_script_en: str
    audio_script_ur: str
    input_hash: str
    output_hash: str
    computed_at: str


class DecisionLogSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    log_id: str
    field_id: str
    cycle_id: Optional[str] = None
    ruleset_version: str
    as_of_date: date
    effective_stage_index: int
    stage_source: str
    weather_source: str
    input_hash: str
    output_hash: str
    decision_summary: Dict[str, Any]
    created_at: datetime
