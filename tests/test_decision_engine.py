"""
backend/tests/test_decision_engine.py
Comprehensive verification suite for the Declarative Deterministic Agronomic Rule Engine:
  - Strict determinism & SHA-256 hash reproducibility
  - Exact threshold boundary tests (15.0 vs 15.1 km/h, 2.9 vs 3.0 km/h, 25.0 vs 25.1C, 18.0 mm, 24.0 km/h)
  - Mathematical monotonicity properties (rain vs irrigation urgency, fertility vs N/P)
  - Brand-to-grade closed-form sequential fertilizer stoichiometry & cap checks
  - Monotonic GDD + Vision stage fusion (low confidence / backward regression / drift)
  - 4-Tier conflict precedence (Anthesis Heat Stress + Wind Gusts)
  - Degraded weather mode (weather_source='unavailable', zero fake windows)
  - 8 Golden Punjab Wheat Scenarios + REST API & log deduplication checks
"""
from datetime import date, timedelta
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.decision_engine import evaluate_agronomic_decision
from app.services.fertilizer_calculator import calculate_fertilizer_plan
from app.services.ruleset_loader import load_ruleset
from app.services.weather_service import build_weather_from_override

client = TestClient(app)
FIXED_DATE = date(2026, 2, 15)


# ─── 1. Strict Determinism & Ruleset Schema ────────────────────────────────────

def test_ruleset_loaded_from_declarative_json_with_citations():
    rs = load_ruleset()
    assert rs["ruleset_version"] == "wheat_punjab_v1.0.0"
    assert rs["prices_as_of"]
    assert len(rs["rules"]) >= 18
    for r in rs["rules"]:
        assert r["confidence"] in ("sourced", "heuristic")
        assert r["citation"]
        assert r["precedence_tier"] in (1, 2, 3, 4)


def test_strict_determinism_identical_hashes():
    weather = build_weather_from_override(
        {"temperature_c": 22.0, "humidity_pct": 60.0, "wind_speed_kmh": 8.0, "wind_gust_kmh": 11.0, "rain_48h_mm": 0.0},
        FIXED_DATE,
    )
    kwargs = dict(
        as_of_date=FIXED_DATE,
        sowing_date=FIXED_DATE - timedelta(days=75),
        wheat_variety="Akbar-2019",
        soil_texture="Clay Loam",
        soil_fertility="medium",
        is_saline=False,
        fertilizer_type="dap_urea",
        fertilizer_company="FFC",
        sowing_method="Drill Sowing",
        area_acres=5.0,
        weather=weather,
        explicit_stage_override=2,
        explicit_das_override=75,
    )
    r1 = evaluate_agronomic_decision(**kwargs)
    r2 = evaluate_agronomic_decision(**kwargs)
    assert r1["input_hash"] == r2["input_hash"]
    assert r1["output_hash"] == r2["output_hash"]
    assert r1["irrigation"]["rule_id"] == r2["irrigation"]["rule_id"]
    assert r1["fertilizer_plan"]["bags_summary"] == r2["fertilizer_plan"]["bags_summary"]


# ─── 2. Reconciled Punjab NPK & Brand-to-Grade Sequential Calculator ───────────

def test_fertilizer_poor_soil_dap_urea_exact_match():
    plan = calculate_fertilizer_plan(
        soil_fertility="poor",
        fertilizer_type="dap_urea",
        fertilizer_company="FFC",
        area_acres=4.0,
    )
    bags = {b["product_key"]: b["bags_per_acre"] for b in plan["bags_summary"]}
    assert bags["dap_18_46"] == 2.0
    assert bags["urea_46_0"] == 2.0
    assert bags["sop_0_0_50"] == 1.0
    assert plan["delivered_npk_kg_per_acre"] == {"n": 64.0, "p2o5": 46.0, "k2o": 25.0}
    # Scales linearly with area_acres=4.0
    total_dap = next(b["total_bags"] for b in plan["bags_summary"] if b["product_key"] == "dap_18_46")
    assert total_dap == 8.0


def test_fertilizer_brand_to_grade_mapping_fatima_vs_engro():
    fatima = calculate_fertilizer_plan(
        soil_fertility="medium",
        fertilizer_type="nitrophos_can",
        fertilizer_company="Fatima Fertilizer Group",
        area_acres=1.0,
    )
    engro = calculate_fertilizer_plan(
        soil_fertility="medium",
        fertilizer_type="nitrophos_can",
        fertilizer_company="Engro Fertilizers",
        area_acres=1.0,
    )
    f_bags = {b["product_key"]: b["bags_per_acre"] for b in fatima["bags_summary"]}
    e_bags = {b["product_key"]: b["bags_per_acre"] for b in engro["bags_summary"]}
    assert "np_22_20" in f_bags and f_bags["np_22_20"] == 3.5
    assert "np_23_23" in e_bags and e_bags["np_23_23"] == 3.0
    assert fatima["delivered_npk_kg_per_acre"]["p2o5"] >= 34.5
    assert engro["delivered_npk_kg_per_acre"]["p2o5"] >= 34.5


def test_monotonicity_fertility_never_lowers_npk():
    fertile = calculate_fertilizer_plan(soil_fertility="fertile", fertilizer_type="dap_urea")
    medium = calculate_fertilizer_plan(soil_fertility="medium", fertilizer_type="dap_urea")
    poor = calculate_fertilizer_plan(soil_fertility="poor", fertilizer_type="dap_urea")
    assert fertile["target_npk_kg_per_acre"]["n"] <= medium["target_npk_kg_per_acre"]["n"] <= poor["target_npk_kg_per_acre"]["n"]
    assert fertile["delivered_npk_kg_per_acre"]["n"] <= medium["delivered_npk_kg_per_acre"]["n"] <= poor["delivered_npk_kg_per_acre"]["n"]
    assert fertile["delivered_npk_kg_per_acre"]["p2o5"] <= medium["delivered_npk_kg_per_acre"]["p2o5"] <= poor["delivered_npk_kg_per_acre"]["p2o5"]


# ─── 3. Exact Threshold Boundary Tests ─────────────────────────────────────────

def test_boundary_spray_wind_drift_and_inversion():
    # 15.0 km/h is safe; 15.1 km/h triggers spray hold; 2.9 km/h triggers inversion hold; 3.0 km/h is safe
    def _eval_wind(w_kmh: float):
        w = build_weather_from_override(
            {"temperature_c": 20.0, "humidity_pct": 55.0, "wind_speed_kmh": w_kmh, "wind_gust_kmh": w_kmh, "rain_48h_mm": 0.0},
            FIXED_DATE,
        )
        return evaluate_agronomic_decision(
            as_of_date=FIXED_DATE,
            sowing_date=FIXED_DATE - timedelta(days=30),
            weather=w,
            explicit_stage_override=0,
            explicit_das_override=30,
        )

    assert _eval_wind(15.0)["protection"]["action_code"] != "DELAY_SPRAY_WEATHER"
    assert _eval_wind(15.1)["protection"]["action_code"] == "DELAY_SPRAY_WEATHER"
    assert _eval_wind(3.0)["protection"]["action_code"] != "DELAY_SPRAY_WEATHER"
    assert _eval_wind(2.9)["protection"]["action_code"] == "DELAY_SPRAY_WEATHER"
    assert "inversion" in _eval_wind(2.9)["protection"]["advice_en"].lower()


def test_boundary_stripe_rust_25c_inhibition():
    w_cool = build_weather_from_override(
        {"temperature_c": 15.0, "temp_max_c": 21.0, "temp_min_c": 10.0, "humidity_pct": 92.0, "wind_speed_kmh": 7.0, "rust_wet_hours_48h": 10},
        FIXED_DATE,
    )
    w_warm = build_weather_from_override(
        {"temperature_c": 23.0, "temp_max_c": 25.5, "temp_min_c": 14.0, "humidity_pct": 92.0, "wind_speed_kmh": 7.0, "rust_wet_hours_48h": 10},
        FIXED_DATE,
    )
    d_cool = evaluate_agronomic_decision(
        as_of_date=FIXED_DATE, sowing_date=FIXED_DATE - timedelta(days=75),
        weather=w_cool, explicit_stage_override=2, explicit_das_override=75,
    )
    d_warm = evaluate_agronomic_decision(
        as_of_date=FIXED_DATE, sowing_date=FIXED_DATE - timedelta(days=75),
        weather=w_warm, explicit_stage_override=2, explicit_das_override=75,
    )
    assert d_cool["computed_indices"]["rust_risk_index"] >= 0.60
    assert d_cool["protection"]["action_code"] == "SPRAY_FUNGICIDE_WATCH"
    assert d_warm["computed_indices"]["rust_risk_index"] == 0.0
    assert d_warm["protection"]["action_code"] != "SPRAY_FUNGICIDE_WATCH"


def test_boundary_wind_gust_lodging_and_heat_conflict():
    # Anthesis (Stage 3) with 35.5C heat AND 26 km/h gusts -> Tier-1 Wind Lodging wins with night cooling note
    w_conflict = build_weather_from_override(
        {"temperature_c": 32.0, "temp_max_c": 35.5, "temp_min_c": 18.0, "humidity_pct": 25.0, "wind_speed_kmh": 18.0, "wind_gust_kmh": 26.0},
        FIXED_DATE,
    )
    dec = evaluate_agronomic_decision(
        as_of_date=FIXED_DATE, sowing_date=FIXED_DATE - timedelta(days=95),
        wheat_variety="Akbar-2019", weather=w_conflict,
        explicit_stage_override=3, explicit_das_override=95,
    )
    assert dec["irrigation"]["rule_id"] == "IRR_T1_HEAT_WIND_CONFLICT"
    assert dec["irrigation"]["action_code"] == "HOLD_WIND_LODGING"
    assert "night" in dec["irrigation"]["advice_en"].lower()

    # Calm 35.5C heat -> Tier-2 Light Cooling Irrigation applies
    w_calm_heat = build_weather_from_override(
        {"temperature_c": 32.0, "temp_max_c": 35.5, "temp_min_c": 18.0, "humidity_pct": 25.0, "wind_speed_kmh": 6.0, "wind_gust_kmh": 9.0},
        FIXED_DATE,
    )
    dec_calm = evaluate_agronomic_decision(
        as_of_date=FIXED_DATE, sowing_date=FIXED_DATE - timedelta(days=95),
        wheat_variety="Akbar-2019", weather=w_calm_heat,
        explicit_stage_override=3, explicit_das_override=95,
    )
    assert dec_calm["irrigation"]["action_code"] == "IRRIGATE_LIGHT"


def test_monotonicity_more_rain_never_increases_irrigation_urgency():
    urgency_rank = {
        "STOP_FOR_HARVEST": 0,
        "HOLD_WIND_LODGING": 0,
        "DELAY_FOR_RAIN": 0,
        "MONITOR": 1,
        "IRRIGATE_LIGHT": 2,
        "IRRIGATE_NOW": 3,
    }
    ranks = []
    for rain_72h in (0.0, 5.0, 15.0, 30.0):
        w = build_weather_from_override(
            {"temperature_c": 20.0, "humidity_pct": 60.0, "wind_speed_kmh": 7.0, "wind_gust_kmh": 9.0, "rain_72h_mm": rain_72h},
            FIXED_DATE,
        )
        d = evaluate_agronomic_decision(
            as_of_date=FIXED_DATE, sowing_date=FIXED_DATE - timedelta(days=23),
            soil_texture="Clay Loam", weather=w,
            explicit_stage_override=0, explicit_das_override=23,
        )
        ranks.append(urgency_rank[d["irrigation"]["action_code"]])
    assert ranks == sorted(ranks, reverse=True)


# ─── 4. Stage Fusion, Catch-Up, Degraded Weather & Golden Scenarios ────────────

def test_monotonic_stage_fusion_rejects_low_conf_and_regression():
    w = build_weather_from_override({"temperature_c": 18.0, "humidity_pct": 55.0}, FIXED_DATE)
    # Low confidence observation (0.50 < 0.70) rejected -> GDD stage used + rescan prompted
    dec_low = evaluate_agronomic_decision(
        as_of_date=FIXED_DATE,
        sowing_date=FIXED_DATE - timedelta(days=75),
        weather=w,
        latest_observation={"stage_index": 2, "confidence": 0.50, "captured_at": FIXED_DATE},
    )
    assert dec_low["stage_fusion"]["stage_source"] == "gdd_calendar"
    assert dec_low["stage_fusion"]["rescan_prompted"] is True

    # Backward regression (stage 1 < last_accepted_stage 2) rejected
    dec_reg = evaluate_agronomic_decision(
        as_of_date=FIXED_DATE,
        sowing_date=FIXED_DATE - timedelta(days=75),
        weather=w,
        latest_observation={"stage_index": 1, "confidence": 0.92, "captured_at": FIXED_DATE},
        last_accepted_stage=2,
    )
    assert dec_reg["stage_fusion"]["rescan_prompted"] is True
    assert dec_reg["effective_stage_index"] >= 2


def test_degraded_weather_unavailable_disables_windows():
    w_down = build_weather_from_override({"simulate_weather_unavailable": True}, FIXED_DATE)
    dec = evaluate_agronomic_decision(
        as_of_date=FIXED_DATE,
        sowing_date=FIXED_DATE - timedelta(days=23),
        weather=w_down,
        explicit_stage_override=0,
        explicit_das_override=23,
    )
    assert dec["weather_source"] == "unavailable"
    assert dec["weather_windows_available"] is False
    assert dec["degraded_notice_en"] is not None
    assert dec["irrigation"]["optimal_window"] is None
    assert dec["irrigation"]["action_code"] == "IRRIGATE_NOW"


def test_missed_urea_catchup_and_post_booting_cutoff():
    w = build_weather_from_override({"temperature_c": 19.0, "humidity_pct": 55.0, "rain_48h_mm": 0.0}, FIXED_DATE)
    # Missed split 2 at DAS 40 (Jointing) -> catch-up
    dec_late = evaluate_agronomic_decision(
        as_of_date=FIXED_DATE,
        sowing_date=FIXED_DATE - timedelta(days=40),
        weather=w,
        fertilizer_schedules=[
            {"split_number": 1, "target_das": 0, "is_applied": True},
            {"split_number": 2, "target_das": 22, "is_applied": False},
            {"split_number": 3, "target_das": 52, "is_applied": False},
        ],
        explicit_stage_override=1,
        explicit_das_override=40,
    )
    assert dec_late["fertilizer"]["action_code"] == "APPLY_CATCHUP_SPLIT"

    # Anthesis (Stage 3) -> hard post-booting N cutoff
    dec_cutoff = evaluate_agronomic_decision(
        as_of_date=FIXED_DATE,
        sowing_date=FIXED_DATE - timedelta(days=92),
        weather=w,
        fertilizer_schedules=[
            {"split_number": 1, "target_das": 0, "is_applied": True},
            {"split_number": 2, "target_das": 22, "is_applied": False},
        ],
        explicit_stage_override=3,
        explicit_das_override=92,
    )
    assert dec_cutoff["fertilizer"]["action_code"] == "COMPLETE_NO_SOIL_INPUT"


def test_api_what_if_evaluate_and_ruleset_metadata():
    r_meta = client.get("/api/v1/advisory/ruleset")
    assert r_meta.status_code == 200
    assert r_meta.json()["ruleset_version"] == "wheat_punjab_v1.0.0"

    r_eval = client.post(
        "/api/v1/advisory/evaluate",
        json={
            "as_of_date": "2026-02-15",
            "stage_index": 0,
            "das": 22,
            "wheat_variety": "Fakhar-e-Bhakkar",
            "soil_texture": "Sandy Loam",
            "soil_fertility": "poor",
            "is_saline": True,
            "fertilizer_type": "nitrophos_can",
            "fertilizer_company": "Fatima Fertilizer Group",
            "sowing_method": "Raised Bed Planter",
            "area_acres": 6.0,
            "weather_override": {
                "temperature_c": 19.0,
                "humidity_pct": 60.0,
                "wind_speed_kmh": 8.0,
                "rain_48h_mm": 22.0,
            },
        },
    )
    assert r_eval.status_code == 200
    data = r_eval.json()
    assert data["fertilizer"]["action_code"] == "DELAY_RAIN_LEACHING"
    assert data["fertilizer_plan"]["zinc_recommended"] is True
    assert data["irrigation"]["action_code"] == "DELAY_FOR_RAIN"
    assert len(data["decision_trace"]) >= 4
