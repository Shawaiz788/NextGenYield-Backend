from sqlalchemy import Column, String, Integer, Numeric, Date, DateTime, Text, JSON, ForeignKey
from datetime import datetime
from app.database import Base

class PeerShowcaseField(Base):
    __tablename__ = "peer_showcase_fields"

    showcase_id = Column(String(50), primary_key=True, index=True)
    field_code = Column(String(20), nullable=False)
    district = Column(String(50), nullable=False)
    wheat_variety = Column(String(50), nullable=False)
    seed_company = Column(String(60), nullable=False)
    fertilizer_company = Column(String(60), nullable=False)
    area_acres = Column(Numeric(6, 2), nullable=False)
    shape_type = Column(String(15), nullable=False)  # square, rectangle, polygon, circle
    yield_maunds_per_acre = Column(Numeric(5, 1), nullable=False)
    yield_kg_sqm = Column(Numeric(5, 2), nullable=False)
    sowing_date = Column(Date, nullable=False)
    harvest_date = Column(Date, nullable=False)
    cycle_event_log = Column(JSON, nullable=False)

class AgronomicAdvisoryRule(Base):
    __tablename__ = "agronomic_advisory_rules"

    rule_id = Column(String(50), primary_key=True, index=True)
    stage_index = Column(Integer, nullable=False, index=True)  # 0 to 5
    stage_name = Column(String(30), nullable=False)
    summary_text_en = Column(Text, nullable=False)
    summary_text_ur = Column(Text, nullable=False)
    irrigation_advice_en = Column(Text, nullable=False)
    irrigation_advice_ur = Column(Text, nullable=False)
    nutrient_advice_en = Column(Text, nullable=False)
    nutrient_advice_ur = Column(Text, nullable=False)
    risk_alerts = Column(JSON, nullable=False)
    audio_script_ur = Column(Text, nullable=False)

class AdvisoryDecisionLog(Base):
    """
    Deduplicated audit trail & telemetry snapshot for live deterministic advisory decisions (Table 4.18).
    Never populated by stateless What-If simulator runs.
    """
    __tablename__ = "advisory_decision_logs"

    log_id = Column(String(50), primary_key=True, index=True)
    field_id = Column(String(50), ForeignKey("fields.field_id", ondelete="CASCADE"), nullable=False, index=True)
    cycle_id = Column(String(50), ForeignKey("crop_cycles.cycle_id", ondelete="SET NULL"), nullable=True, index=True)
    user_id = Column(String(50), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False, index=True)
    ruleset_version = Column(String(30), nullable=False)
    as_of_date = Column(Date, nullable=False, index=True)
    effective_stage_index = Column(Integer, nullable=False)
    stage_source = Column(String(20), nullable=False)
    weather_source = Column(String(25), nullable=False)
    input_hash = Column(String(64), nullable=False, index=True)
    output_hash = Column(String(64), nullable=False)
    input_context = Column(JSON, nullable=False)
    computed_indices = Column(JSON, nullable=False)
    decision_summary = Column(JSON, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

# Alias for consistent naming
PeerShowcase = PeerShowcaseField

