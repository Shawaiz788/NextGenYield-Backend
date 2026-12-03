"""
backend/app/services/decision_engine.py
Pure, deterministic, declarative agronomic rule evaluator (Report §4.4.4).
Evaluates versioned rules from wheat_punjab_v1.json with explicit as_of_date,
GDD + monotonic ViT-B/14 stage fusion, FAO-56 water balance, 4-tier conflict precedence,
brand-mapped sequential fertilizer calculation, and full sourced/heuristic traceability.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

from app.services.fertilizer_calculator import calculate_fertilizer_plan
from app.services.ruleset_loader import (
    load_ruleset,
    normalize_fertilizer_type,
    normalize_soil_fertility,
    normalize_soil_texture,
    normalize_sowing_method,
    normalize_variety,
)
from app.services.window_optimizer import (
    WEEKDAY_NAMES_EN,
    WEEKDAY_NAMES_UR,
    compute_climate_indices,
    compute_water_balance,
    optimize_7day_windows,
)

# Punjab Rabi monthly mean daily temperature (°C, base 0°C GDD fallback for days prior to Open-Meteo 14d window)
_PUNJAB_MONTHLY_MEAN_T = {
    10: 25.0,
    11: 19.5,
    12: 14.0,
    1: 12.5,
    2: 15.5,
    3: 21.0,
    4: 27.5,
    5: 32.0,
}


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _estimate_cumulative_gdd(
    sowing_date: date,
    as_of_date: date,
    weather: Dict[str, Any],
    explicit_gdd_override: Optional[float] = None,
) -> Tuple[float, bool]:
    """
    Compute cumulative Growing Degree Days (Base 0°C) from sowing_date to as_of_date.
    Uses actual Open-Meteo past_days mean temperatures where available, and monthly
    Punjab Rabi averages for earlier cycle days (transparently flagged via gdd_partial_estimate).
    """
    if explicit_gdd_override is not None:
        return round(max(0.0, float(explicit_gdd_override)), 1), False

    das = max(0, (as_of_date - sowing_date).days)
    if das == 0:
        return 0.0, False

    past_map: Dict[str, float] = {}
    for d in (weather.get("past_days") or []):
        if d.get("date") and d.get("temp_mean_c") is not None:
            past_map[d["date"]] = max(0.0, float(d["temp_mean_c"]))

    total_gdd = 0.0
    used_climatology = False
    for offset in range(das):
        day_d = date.fromordinal(sowing_date.toordinal() + offset)
        d_str = day_d.isoformat()
        if d_str in past_map:
            total_gdd += past_map[d_str]
        else:
            used_climatology = True
            total_gdd += _PUNJAB_MONTHLY_MEAN_T.get(day_d.month, 18.0)

    return round(total_gdd, 1), used_climatology


def _stage_from_das(das: int, stage_profiles: List[Dict[str, Any]]) -> int:
    """Map Days After Sowing (DAS) directly to stage index 0..5 using ruleset das_min/das_max."""
    for sp in stage_profiles:
        if das <= int(sp["das_max"]):
            return int(sp["stage_index"])
    return 5


def _stage_from_gdd(
    gdd: float,
    variety_profile: Dict[str, Any],
    stage_profiles: List[Dict[str, Any]],
    *,
    das: Optional[int] = None,
    used_climatology: bool = False,
) -> int:
    """
    Map cumulative GDD (base 0°C) scaled by cultivar thermal maturity to stage index 0..5.
    When full-season observed weather is unavailable (used_climatology=True), anchor to the
    biological DAS stage table so early-November warm climatology never jumps a Day-26 crop
    ahead into Jointing.
    """
    if used_climatology and das is not None:
        return _stage_from_das(das, stage_profiles)
    scale = float(variety_profile.get("gdd_maturity", 1600)) / 1600.0
    scaled_gdd = gdd / max(0.75, scale)
    for sp in stage_profiles:
        if scaled_gdd < float(sp["gdd_max"]):
            return int(sp["stage_index"])
    return 5


def _fuse_growth_stage(
    *,
    gdd_stage: int,
    explicit_stage_override: Optional[int],
    latest_observation: Optional[Dict[str, Any]],
    last_accepted_stage: Optional[int],
    as_of_date: date,
    policy: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Monotonic Stage Fusion Policy (accounts for 66.74% smartphone accuracy in Report §6.2.3):
      - If explicit_stage_override is provided (What-If Simulator), accept directly.
      - Otherwise accept latest ViT-B/14 observation iff:
          confidence >= min_confidence (0.70)
          AND age_days <= max_age_days (14)
          AND abs(vision_stage - gdd_stage) <= max_stage_delta_from_gdd (1)
          AND vision_stage >= last_accepted_stage (no backward stage regression)
      - Otherwise fall back deterministically to gdd_stage and prompt a canopy rescan.
    """
    if explicit_stage_override is not None:
        clamped = max(0, min(5, int(explicit_stage_override)))
        return {
            "effective_stage_index": clamped,
            "gdd_expected_stage": gdd_stage,
            "stage_source": "simulation_override",
            "rescan_prompted": False,
            "phenology_drift": abs(clamped - gdd_stage) >= 1,
            "fusion_note_en": f"Simulated at Stage {clamped} (GDD expected Stage {gdd_stage}).",
            "fusion_note_ur": f"سمیولیشن مرحلہ {clamped} (GDD متوقع مرحلہ {gdd_stage})۔",
        }

    if not latest_observation:
        return {
            "effective_stage_index": gdd_stage,
            "gdd_expected_stage": gdd_stage,
            "stage_source": "gdd_calendar",
            "rescan_prompted": True,
            "phenology_drift": False,
            "fusion_note_en": "No canopy scan logged yet — using GDD-based stage estimate. Scan canopy for visual confirmation.",
            "fusion_note_ur": "ابھی تک فصل کی تصویر اسکین نہیں ہوئی — GDD کے مطابق مرحلہ دکھایا جا رہا ہے۔ تصدیق کے لیے اسکین کریں۔",
        }

    vis_stage = max(0, min(5, int(latest_observation["stage_index"])))
    raw_conf = float(latest_observation.get("confidence", 0.0))
    # Normalize if stored as percentage (e.g., 94.2 vs 0.942)
    conf = raw_conf / 100.0 if raw_conf > 1.0 else raw_conf

    captured_at = latest_observation.get("captured_at")
    if isinstance(captured_at, datetime):
        age_days = max(0, (as_of_date - captured_at.date()).days)
    elif isinstance(captured_at, date):
        age_days = max(0, (as_of_date - captured_at).days)
    elif isinstance(captured_at, str):
        try:
            age_days = max(0, (as_of_date - date.fromisoformat(captured_at[:10])).days)
        except ValueError:
            age_days = 0
    else:
        age_days = 0

    min_conf = float(policy["min_confidence"])
    max_age = int(policy["max_age_days"])
    max_delta = int(policy["max_stage_delta_from_gdd"])
    no_regress = bool(policy["monotonic_no_regression"])

    reasons: List[str] = []
    if conf < min_conf:
        reasons.append(f"low vision confidence ({int(conf * 100)}% < {int(min_conf * 100)}%)")
    if age_days > max_age:
        reasons.append(f"scan is {age_days} days old (> {max_age}d)")
    if abs(vis_stage - gdd_stage) > max_delta:
        reasons.append(f"vision stage ({vis_stage}) diverges >{max_delta} stage from GDD expectation ({gdd_stage})")
    if no_regress and last_accepted_stage is not None and vis_stage < last_accepted_stage:
        reasons.append(f"backward regression ({vis_stage} < prior {last_accepted_stage}) rejected")

    if reasons:
        eff = max(gdd_stage, last_accepted_stage or 0) if no_regress else gdd_stage
        return {
            "effective_stage_index": eff,
            "gdd_expected_stage": gdd_stage,
            "stage_source": "gdd_calendar",
            "rescan_prompted": True,
            "phenology_drift": abs(vis_stage - gdd_stage) >= 1,
            "fusion_note_en": f"Using GDD stage ({eff}) because latest scan was held back: {'; '.join(reasons)}. Please take a fresh canopy photo.",
            "fusion_note_ur": f"تازہ اسکین درکار ہے ({'; '.join(reasons)}) — فی الحال GDD مرحلہ ({eff}) استعمال کیا جا رہا ہے۔",
        }

    drift = abs(vis_stage - gdd_stage) == 1
    return {
        "effective_stage_index": vis_stage,
        "gdd_expected_stage": gdd_stage,
        "stage_source": "vision_ai",
        "rescan_prompted": False,
        "phenology_drift": drift,
        "fusion_note_en": (
            f"Confirmed via FoMo4Wheat Vision AI ({int(conf * 100)}% confidence, {age_days}d ago)"
            + (" — slight thermal pace shift vs. GDD noted." if drift else ".")
        ),
        "fusion_note_ur": f"ویژن AI اسکین سے تصدیق شدہ ({int(conf * 100)}% اعتماد)۔",
    }


def _eval_condition(cond: Dict[str, Any], facts: Dict[str, Any]) -> bool:
    """Evaluate a single declarative JSON rule condition against computed facts."""
    lhs = facts.get(cond["fact"])
    if "fact_ref" in cond:
        rhs = facts.get(cond["fact_ref"])
    else:
        rhs = cond.get("value")

    op = cond["op"]
    if lhs is None or rhs is None:
        return False
    if op == "==":
        return lhs == rhs
    if op == "!=":
        return lhs != rhs
    if op == ">=":
        return float(lhs) >= float(rhs)
    if op == "<=":
        return float(lhs) <= float(rhs)
    if op == ">":
        return float(lhs) > float(rhs)
    if op == "<":
        return float(lhs) < float(rhs)
    if op == "in":
        return lhs in rhs
    raise ValueError(f"Unsupported rule operator: {op}")


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def evaluate_agronomic_decision(
    *,
    as_of_date: date,
    sowing_date: date,
    wheat_variety: str = "Akbar-2019",
    soil_texture: str = "Clay Loam",
    soil_fertility: str = "medium",
    is_saline: bool = False,
    fertilizer_type: Optional[str] = None,
    fertilizer_company: Optional[str] = "FFC",
    sowing_method: str = "Drill Sowing",
    area_acres: float = 1.0,
    water_source: Optional[str] = "canal",
    warabandi_weekday: Optional[int] = None,
    weather: Dict[str, Any],
    fertilizer_schedules: Optional[List[Dict[str, Any]]] = None,
    irrigation_schedules: Optional[List[Dict[str, Any]]] = None,
    latest_observation: Optional[Dict[str, Any]] = None,
    last_accepted_stage: Optional[int] = None,
    explicit_stage_override: Optional[int] = None,
    explicit_das_override: Optional[int] = None,
    observed_aphids_per_tiller: Optional[int] = None,
    ruleset: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Execute the complete declarative deterministic agronomic decision pipeline.
    Guaranteed reproducible for identical (field_state, weather_snapshot, ruleset_version, as_of_date).
    """
    rs = ruleset or load_ruleset()
    thresholds = rs["thresholds"]

    soil_key = normalize_soil_texture(soil_texture)
    fert_tier = normalize_soil_fertility(soil_fertility)
    variety_key = normalize_variety(wheat_variety)
    sowing_key = normalize_sowing_method(sowing_method)
    fert_type_key = normalize_fertilizer_type(fertilizer_type, fertilizer_company)

    soil_profile = rs["soil_profiles"][soil_key]
    variety_profile = rs["variety_profiles"][variety_key]
    sowing_profile = rs["sowing_method_profiles"][sowing_key]
    stage_profiles = rs["stage_profiles"]

    maturity_days = int(variety_profile["maturity_days"])
    das = int(explicit_das_override) if explicit_das_override is not None else max(0, (as_of_date - sowing_date).days)
    days_to_harvest = max(0, maturity_days - das)

    # 1. GDD + Monotonic Stage Fusion
    gdd_base0, gdd_estimated = _estimate_cumulative_gdd(sowing_date, as_of_date, weather)
    gdd_stage = _stage_from_gdd(
        gdd_base0,
        variety_profile,
        stage_profiles,
        das=das,
        used_climatology=gdd_estimated,
    )
    fusion = _fuse_growth_stage(
        gdd_stage=gdd_stage,
        explicit_stage_override=explicit_stage_override,
        latest_observation=latest_observation,
        last_accepted_stage=last_accepted_stage,
        as_of_date=as_of_date,
        policy=rs["stage_fusion_policy"],
    )
    stage_index = int(fusion["effective_stage_index"])
    stage_profile = stage_profiles[stage_index]

    # 2. Schedule History Inspection
    fert_rows = fertilizer_schedules or []
    irrig_rows = irrigation_schedules or []
    applied_splits = [int(r["split_number"]) for r in fert_rows if r.get("is_applied")]
    if not fert_rows and das > 0:
        # Assume basal split 1 applied at sowing when evaluating stateless What-If after sowing
        applied_splits = [1]

    completed_irrig_dates: List[date] = []
    for ir in irrig_rows:
        if ir.get("is_completed"):
            c_at = ir.get("completed_at")
            if isinstance(c_at, datetime):
                completed_irrig_dates.append(c_at.date())
            elif isinstance(c_at, date):
                completed_irrig_dates.append(c_at)
            elif isinstance(c_at, str):
                try:
                    completed_irrig_dates.append(date.fromisoformat(c_at[:10]))
                except ValueError:
                    pass
    last_irrig_date = max(completed_irrig_dates) if completed_irrig_dates else None

    # 3. Sequential Stoichiometric Fertilizer Plan
    fert_plan = calculate_fertilizer_plan(
        soil_fertility=fert_tier,
        soil_texture=soil_key,
        is_saline=is_saline,
        fertilizer_type=fert_type_key,
        fertilizer_company=fertilizer_company,
        area_acres=area_acres,
        applied_split_numbers=applied_splits,
        ruleset=rs,
    )

    pending_splits = [sp for sp in fert_plan["splits"] if not sp["is_applied"]]
    next_split = pending_splits[0] if pending_splits else fert_plan["splits"][-1]
    next_fert_das = int(next_split["target_das"])
    fert_split_due = bool(
        pending_splits
        and stage_index <= 2
        and (next_fert_das - 5) <= das <= (next_fert_das + 18)
    )
    first_topdress_overdue = bool(
        2 not in applied_splits and das >= int(thresholds["missed_urea_catchup_das"]["value"]) and stage_index <= 2
    )

    # Next pending irrigation milestone
    cri_das = int(soil_profile["cri_das"])
    default_irrig_milestones = [
        {"event_name": "1st CRI Irrigation", "target_das": cri_das, "is_completed": das > cri_das + 12},
        {"event_name": "2nd Tillering/Jointing Irrigation", "target_das": 45 + int(soil_profile["irrigation_interval_delta_days"]), "is_completed": das > 60},
        {"event_name": "3rd Booting Irrigation", "target_das": 75 + int(soil_profile["irrigation_interval_delta_days"]), "is_completed": das > 88},
        {"event_name": "4th Anthesis Critical Irrigation", "target_das": 95, "is_completed": das > 106},
        {"event_name": "5th Grain Filling Light Irrigation", "target_das": 115, "is_completed": das > 125},
    ]
    effective_irrig_rows = irrig_rows if irrig_rows else default_irrig_milestones
    pending_irrigs = [r for r in effective_irrig_rows if not r.get("is_completed")]
    next_irrig = pending_irrigs[0] if pending_irrigs else effective_irrig_rows[-1]
    next_irrig_das = int(next_irrig["target_das"])
    pending_irrigation_due = bool(pending_irrigs and (next_irrig_das - 3) <= das <= (next_irrig_das + 12))
    cri_completed = any(
        ir.get("is_completed") and int(ir.get("target_das", 99)) <= 35 for ir in effective_irrig_rows
    )
    cri_due_now = (not cri_completed) and ((cri_das - 2) <= das <= (cri_das + 8))

    # 4. Biophysical Water Balance & Climate Stress Indices
    wb = compute_water_balance(
        stage_profile=stage_profile,
        soil_profile=soil_profile,
        sowing_profile=sowing_profile,
        is_saline=is_saline,
        das=das,
        weather=weather,
        last_irrigation_date=last_irrig_date,
        as_of_date=as_of_date,
    )
    ci = compute_climate_indices(
        weather=weather,
        variety_profile=variety_profile,
        sowing_profile=sowing_profile,
        stage_index=stage_index,
        thresholds=thresholds,
    )
    windows = optimize_7day_windows(
        weather=weather,
        stage_index=stage_index,
        soil_profile=soil_profile,
        lodging_block_kmh=ci["lodging_block_kmh"],
        thresholds=thresholds,
        water_source=water_source,
        warabandi_weekday=warabandi_weekday,
    )

    # Determine if spraying is currently needed (for Tier-1 spray safety guardrails)
    aphids_val = int(observed_aphids_per_tiller) if observed_aphids_per_tiller is not None else 0
    spray_needed = bool(
        (ci["rust_risk_index"] >= 0.60 and 1 <= stage_index <= 4)
        or aphids_val >= int(thresholds["aphid_etl_per_tiller"]["value"])
        or (stage_index == 0 and 25 <= das <= 45)
    )
    is_harvest_cutoff = stage_index == 5 or days_to_harvest <= int(thresholds["harvest_stop_days_before"]["value"])

    # 5. Build Unified Fact Dictionary for Declarative JSON Rule Evaluator
    facts: Dict[str, Any] = {
        "stage_index": stage_index,
        "das": das,
        "days_to_harvest": days_to_harvest,
        "is_harvest_cutoff": is_harvest_cutoff,
        "weather_available": ci["weather_available"],
        "water_balance_active": wb["water_balance_active"],
        "soil_depletion_mm": wb["soil_depletion_mm"],
        "raw_threshold_mm": wb["raw_threshold_mm"],
        "cri_due_now": cri_due_now,
        "pending_irrigation_due": pending_irrigation_due,
        "lodging_gust_exceeded": ci["lodging_gust_exceeded"],
        "max_gust_48h_kmh": ci["max_gust_48h_kmh"],
        "heat_stress_active": ci["heat_stress_active"],
        "rain_48h_mm": ci["rain_48h_mm"],
        "rain_72h_mm": ci["rain_72h_mm"],
        "soil_rain_irrigation_delay_mm": float(soil_profile["rain_irrigation_delay_mm"]),
        "soil_rain_leaching_delay_mm": float(soil_profile["rain_leaching_delay_mm"]),
        "fertilizer_split_due": fert_split_due,
        "first_topdress_overdue": first_topdress_overdue,
        "light_rain_incorporation_window": ci["light_rain_incorporation_window"],
        "spray_needed": spray_needed,
        "spray_today_unsafe": ci["spray_today_unsafe"],
        "rust_risk_index": ci["rust_risk_index"],
        "observed_aphids_per_tiller": aphids_val,
        "aphid_weather_favorable": ci["aphid_weather_favorable"],
    }

    # Formatting context for EN/UR message templates
    warabandi_note = (
        f"Canal turn: {WEEKDAY_NAMES_EN[int(warabandi_weekday)]}"
        if (warabandi_weekday is not None and (water_source or "").lower() in ("canal", "canal water", "canal supply"))
        else (f"Source: {water_source or 'Canal/Tubewell'}")
    )
    bed_note_en = (
        "Raised Bed note: place urea along furrow shoulders before watering to curb volatilization."
        if sowing_profile.get("volatilization_warning")
        else ""
    )
    bed_note_ur = (
        "بیڈ پلانٹر نوٹ: یوریا کھالیوں کے کنارے ڈال کر فوری پانی دیں تاکہ گیس کا ضیاع نہ ہو۔"
        if sowing_profile.get("volatilization_warning")
        else ""
    )
    salinity_note_en = rs["salinity_profile"]["advisory_en"] if is_saline else ""
    salinity_note_ur = rs["salinity_profile"]["advisory_ur"] if is_saline else ""

    fmt = _SafeFormatDict(
        das=das,
        days_to_harvest=days_to_harvest,
        maturity_days=maturity_days,
        cri_das=cri_das,
        variety_name=variety_profile["display_name"],
        soil_label_en=soil_profile["label_en"],
        soil_label_ur=soil_profile["label_ur"],
        stage_name_en=stage_profile["name_en"],
        stage_name_ur=stage_profile["name_ur"],
        recommended_depth_mm=wb["recommended_depth_mm"],
        light_depth_mm=wb["light_depth_mm"],
        soil_depletion_mm=wb["soil_depletion_mm"],
        raw_threshold_mm=wb["raw_threshold_mm"],
        etc_mm_day=wb["etc_mm_day"],
        kc_today=wb["kc_today"],
        sowing_method_note=sowing_profile["label_en"],
        warabandi_note=warabandi_note,
        max_gust_48h_kmh=ci["max_gust_48h_kmh"],
        lodging_block_kmh=ci["lodging_block_kmh"],
        max_temp_48h_c=ci["max_temp_48h_c"] if ci["max_temp_48h_c"] is not None else "--",
        vpd_kpa=ci["vpd_kpa"] if ci["vpd_kpa"] is not None else "--",
        rain_48h_mm=ci["rain_48h_mm"],
        rain_72h_mm=ci["rain_72h_mm"],
        soil_rain_irrigation_delay_mm=soil_profile["rain_irrigation_delay_mm"],
        soil_rain_leaching_delay_mm=soil_profile["rain_leaching_delay_mm"],
        next_irrigation_name=next_irrig["event_name"],
        next_irrigation_das=next_irrig_das,
        next_fert_split=next_split["split_number"],
        next_fert_summary=next_split["dose_per_acre_en"],
        next_fert_das=next_fert_das,
        salinity_fert_note=salinity_note_en,
        salinity_fert_note_ur=salinity_note_ur,
        bed_volatilization_note=bed_note_en,
        bed_volatilization_note_ur=bed_note_ur,
        rust_wet_hours_48h=ci["rust_wet_hours_48h"],
        rust_risk_pct=int(round(ci["rust_risk_index"] * 100)),
        observed_aphids_per_tiller=aphids_val,
        current_temp_c=ci["current_temp_c"] if ci["current_temp_c"] is not None else "--",
        current_rh_pct=int(ci["current_rh_pct"]) if ci["current_rh_pct"] is not None else "--",
        spray_unsafe_reason=ci["spray_unsafe_reason"],
        weed_pressure_note="elevated weed pressure under broadcasting" if sowing_key == "broadcast" else "standard row inspection",
        best_irrigation_day=(windows["irrigation"]["best_label_en"] if windows["weather_windows_available"] else "next calm dry day"),
        best_fertilizer_day=(windows["fertilizer"]["best_label_en"] if windows["weather_windows_available"] else "paired with irrigation"),
        best_spray_day=(windows["spray"]["best_label_en"] if windows["weather_windows_available"] else "next calm dry morning/afternoon"),
        best_harvest_day=(windows["harvest"]["best_label_en"] if windows["weather_windows_available"] else "dry weather window"),
    )

    # 6. Declarative Rule Evaluation per Domain (Strict 4-Tier Precedence)
    domains = ("irrigation", "fertilizer", "protection", "harvest")
    domain_results: Dict[str, Dict[str, Any]] = {}
    decision_trace: List[Dict[str, Any]] = []

    for dom in domains:
        dom_rules = [r for r in rs["rules"] if r["domain"] == dom]
        matched = [r for r in dom_rules if all(_eval_condition(c, facts) for c in r.get("conditions", []))]
        matched.sort(key=lambda r: (int(r["precedence_tier"]), -int(r["priority"])))
        winner = matched[0]

        win_map = {
            "irrigation": windows.get("irrigation"),
            "fertilizer": windows.get("fertilizer"),
            "protection": windows.get("spray"),
            "harvest": windows.get("harvest"),
        }

        domain_results[dom] = {
            "domain": dom,
            "rule_id": winner["rule_id"],
            "precedence_tier": int(winner["precedence_tier"]),
            "action_code": winner["action_code"],
            "severity": winner["severity"],
            "title_en": winner["title_en"].format_map(fmt).strip(),
            "title_ur": winner["title_ur"].format_map(fmt).strip(),
            "advice_en": " ".join(winner["advice_en"].format_map(fmt).split()),
            "advice_ur": " ".join(winner["advice_ur"].format_map(fmt).split()),
            "citation": winner["citation"],
            "confidence": winner["confidence"],
            "optimal_window": win_map[dom],
        }

        for idx_m, m_rule in enumerate(matched):
            if idx_m > 2:
                break
            decision_trace.append(
                {
                    "rule_id": m_rule["rule_id"],
                    "domain": dom,
                    "precedence_tier": int(m_rule["precedence_tier"]),
                    "tier_label": rs["precedence_tiers"][str(m_rule["precedence_tier"])],
                    "action_code": m_rule["action_code"],
                    "status": "APPLIED" if idx_m == 0 else "OVERRIDDEN_BY_HIGHER_TIER",
                    "confidence": m_rule["confidence"],
                    "citation": m_rule["citation"],
                    "summary_en": m_rule["title_en"].format_map(fmt).strip(),
                    "summary_ur": m_rule["title_ur"].format_map(fmt).strip(),
                }
            )

    # 7. Degraded Mode Disclaimer & Dynamic Bilingual Audio Scripts
    degraded_notice_en = None
    degraded_notice_ur = None
    if not ci["weather_available"]:
        degraded_notice_en = (
            "Live weather couldn't be loaded right now. Showing standard advice for your crop stage."
        )
        degraded_notice_ur = (
            "ابھی تازہ موسم دستیاب نہیں۔ فی الحال آپ کی فصل کے مرحلے کے مطابق عام مشورہ دکھایا جا رہا ہے۔"
        )

    audio_script_en = (
        f"Growth stage: {stage_profile['name_en']} (Day {das}). "
        f"Irrigation: {domain_results['irrigation']['title_en']}. {domain_results['irrigation']['advice_en']} "
        f"Fertilizer: {domain_results['fertilizer']['title_en']}. {domain_results['fertilizer']['advice_en']} "
        f"Crop protection: {domain_results['protection']['title_en']}."
    )
    audio_script_ur = (
        f"فصل کا مرحلہ: {stage_profile['name_ur']} (دن {das})۔ "
        f"آبپاشی: {domain_results['irrigation']['title_ur']}۔ {domain_results['irrigation']['advice_ur']} "
        f"کھاد: {domain_results['fertilizer']['title_ur']}۔ {domain_results['fertilizer']['advice_ur']} "
        f"حفاظت: {domain_results['protection']['title_ur']}۔"
    )

    input_context = {
        "as_of_date": as_of_date.isoformat(),
        "sowing_date": sowing_date.isoformat(),
        "das": das,
        "wheat_variety": variety_profile["display_name"],
        "soil_texture": soil_profile["label_en"],
        "soil_fertility": fert_tier,
        "is_saline": bool(is_saline),
        "fertilizer_type": fert_type_key,
        "fertilizer_company": fertilizer_company or "Standard",
        "sowing_method": sowing_profile["label_en"],
        "area_acres": round(float(area_acres), 2),
        "water_source": water_source or "canal",
        "warabandi_weekday": warabandi_weekday,
        "weather_source": weather.get("weather_source", "unavailable"),
        "observed_aphids_per_tiller": observed_aphids_per_tiller,
    }

    computed_indices = {
        "gdd_base0": gdd_base0,
        "gdd_partial_estimate": gdd_estimated,
        "kc_today": wb["kc_today"],
        "et0_mm_day": wb["et0_mm_day"],
        "etc_mm_day": wb["etc_mm_day"],
        "taw_mm": wb["taw_mm"],
        "raw_threshold_mm": wb["raw_threshold_mm"],
        "soil_depletion_mm": wb["soil_depletion_mm"],
        "water_balance_active": wb["water_balance_active"],
        "moisture_stress_index": wb["moisture_stress_index"],
        "vpd_kpa": ci["vpd_kpa"],
        "rain_48h_mm": ci["rain_48h_mm"],
        "rain_72h_mm": ci["rain_72h_mm"],
        "max_temp_48h_c": ci["max_temp_48h_c"],
        "max_gust_48h_kmh": ci["max_gust_48h_kmh"],
        "lodging_block_kmh": ci["lodging_block_kmh"],
        "lodging_risk_index": ci["lodging_risk_index"],
        "rust_wet_hours_48h": ci["rust_wet_hours_48h"],
        "rust_risk_index": ci["rust_risk_index"],
        "heat_stress_index": ci["heat_stress_index"],
    }

    core_output = {
        "ruleset_version": rs["ruleset_version"],
        "as_of_date": as_of_date.isoformat(),
        "effective_stage_index": stage_index,
        "effective_stage_name_en": stage_profile["name_en"],
        "effective_stage_name_ur": stage_profile["name_ur"],
        "stage_fusion": fusion,
        "weather_source": weather.get("weather_source", "unavailable"),
        "weather_windows_available": windows["weather_windows_available"],
        "degraded_notice_en": degraded_notice_en,
        "degraded_notice_ur": degraded_notice_ur,
        "input_context": input_context,
        "computed_indices": computed_indices,
        "irrigation": domain_results["irrigation"],
        "fertilizer": domain_results["fertilizer"],
        "protection": domain_results["protection"],
        "harvest": domain_results["harvest"],
        "fertilizer_plan": fert_plan,
        "decision_trace": decision_trace,
        "audio_script_en": audio_script_en,
        "audio_script_ur": audio_script_ur,
    }

    input_hash = _sha256_canonical(
        {
            "ruleset_version": rs["ruleset_version"],
            "input_context": input_context,
            "weather_current": weather.get("current"),
            "forecast_days": weather.get("forecast_days"),
            "applied_splits": applied_splits,
            "last_irrig_date": last_irrig_date.isoformat() if last_irrig_date else None,
            "latest_obs_stage": latest_observation.get("stage_index") if latest_observation else None,
            "explicit_stage_override": explicit_stage_override,
        }
    )
    output_hash = _sha256_canonical(
        {
            "stage": stage_index,
            "actions": {k: domain_results[k]["action_code"] for k in domains},
            "rules": {k: domain_results[k]["rule_id"] for k in domains},
            "bags": fert_plan["bags_summary"],
        }
    )

    return {
        **core_output,
        "input_hash": input_hash,
        "output_hash": output_hash,
        "computed_at": datetime.utcnow().isoformat() + "Z",
    }
