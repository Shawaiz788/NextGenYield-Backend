"""
backend/app/services/window_optimizer.py
FAO-56 Spring Wheat interpolated-Kc bucket water balance, hourly leaf-wetness Stripe Rust
& wind-gust lodging indices, Magnus-Tetens VPD, and Warabandi-aware 7-day window scoring.
"""
from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any, Dict, List, Optional

WEEKDAY_NAMES_EN = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
WEEKDAY_NAMES_UR = ["پیر", "منگل", "بدھ", "جمعرات", "جمعہ", "ہفتہ", "اتوار"]


def compute_vpd_kpa(temp_c: float, rh_pct: float) -> float:
    """Magnus-Tetens saturation vapor pressure (kPa) and Vapor Pressure Deficit (VPD)."""
    es = 0.6108 * math.exp((17.27 * temp_c) / (temp_c + 237.3))
    rh_clamped = max(0.0, min(100.0, rh_pct))
    return round(max(0.0, es * (1.0 - rh_clamped / 100.0)), 2)


def interpolate_kc(stage_profile: Dict[str, Any], das: int) -> float:
    """FAO-56 linear Kc interpolation across the stage's DAS span."""
    das_min = float(stage_profile["das_min"])
    das_max = max(das_min + 1.0, float(stage_profile["das_max"]))
    frac = max(0.0, min(1.0, (float(das) - das_min) / (das_max - das_min)))
    kc_start = float(stage_profile["kc_start"])
    kc_end = float(stage_profile["kc_end"])
    return round(kc_start + frac * (kc_end - kc_start), 2)


def compute_water_balance(
    *,
    stage_profile: Dict[str, Any],
    soil_profile: Dict[str, Any],
    sowing_profile: Dict[str, Any],
    is_saline: bool,
    das: int,
    weather: Dict[str, Any],
    last_irrigation_date: Optional[date],
    as_of_date: date,
) -> Dict[str, Any]:
    """
    FAO-56 root-zone soil water balance.
    Resets depletion to 0 mm (Field Capacity) on last_irrigation_date and accumulates
    ETc - effective_rain across past_days. If no completed irrigation is logged yet
    (or weather is unavailable), flags water_balance_active=False so the engine cleanly
    falls back to AARI DAS milestones instead of inventing an initial soil moisture state.
    """
    kc_today = interpolate_kc(stage_profile, das)
    zr_m = float(stage_profile["root_depth_m"])
    taw_mm = round(float(soil_profile["taw_mm_per_m"]) * zr_m, 1)
    water_eff = float(sowing_profile["water_efficiency_factor"])

    weather_avail = bool(weather.get("available"))
    forecast_days = weather.get("forecast_days") or []
    et0_today = float(forecast_days[0]["et0_mm"]) if (weather_avail and forecast_days) else 3.2
    etc_today = round(kc_today * et0_today * water_eff, 2)

    # FAO-56 Table 22 daily ETc adjustment for depletion fraction p
    p_base = float(stage_profile.get("depletion_p_base", 0.55))
    p_adj = round(max(0.10, min(0.80, p_base + 0.04 * (5.0 - etc_today))), 2)
    raw_mm = round(taw_mm * p_adj, 1)

    # Base recommended irrigation depth (mm), adjusted for raised beds & salinity leaching
    base_depth_mm = round(raw_mm * water_eff * (1.15 if is_saline else 1.0), 0)
    recommended_depth_mm = int(max(35, min(75, base_depth_mm)))
    light_depth_mm = int(max(25, round(recommended_depth_mm * 0.6)))

    past_days = weather.get("past_days") or []
    water_balance_active = False
    depletion_mm = 0.0
    days_since_irrig: Optional[int] = None

    if weather_avail and last_irrigation_date is not None and last_irrigation_date <= as_of_date:
        days_since_irrig = (as_of_date - last_irrigation_date).days
        if days_since_irrig <= 21 and len(past_days) > 0:
            water_balance_active = True
            last_str = last_irrigation_date.isoformat()
            # Filter past_days strictly after last_irrigation_date
            relevant = [d for d in past_days if d.get("date", "") > last_str]
            for d in relevant:
                d_etc = kc_today * float(d.get("et0_mm", et0_today)) * water_eff
                d_eff_rain = 0.80 * float(d.get("rain_mm", 0.0))
                depletion_mm = max(0.0, min(taw_mm, depletion_mm + d_etc - d_eff_rain))
            # Include today's ETc - rain
            if forecast_days:
                d0 = forecast_days[0]
                depletion_mm = max(
                    0.0,
                    min(
                        taw_mm,
                        depletion_mm
                        + kc_today * float(d0.get("et0_mm", et0_today)) * water_eff
                        - 0.80 * float(d0.get("rain_mm", 0.0)),
                    ),
                )

    depletion_mm = round(depletion_mm, 1)
    moisture_stress_index = round(min(1.0, depletion_mm / max(1.0, raw_mm)), 2) if water_balance_active else 0.0

    return {
        "water_balance_active": water_balance_active,
        "kc_today": kc_today,
        "et0_mm_day": round(et0_today, 2),
        "etc_mm_day": etc_today,
        "root_depth_m": zr_m,
        "taw_mm": taw_mm,
        "depletion_p_adjusted": p_adj,
        "raw_threshold_mm": raw_mm,
        "soil_depletion_mm": depletion_mm,
        "days_since_last_irrigation": days_since_irrig,
        "moisture_stress_index": moisture_stress_index,
        "recommended_depth_mm": recommended_depth_mm,
        "light_depth_mm": light_depth_mm,
    }


def compute_climate_indices(
    *,
    weather: Dict[str, Any],
    variety_profile: Dict[str, Any],
    sowing_profile: Dict[str, Any],
    stage_index: int,
    thresholds: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Compute deterministic microclimate & hazard stress indices:
      - Magnus-Tetens VPD (kPa)
      - Hourly Leaf-Wetness Yellow Stripe Rust risk (USDA-ARS 7-18C, RH>=90% or T-Td<=2C, inhibited >25C)
      - Terminal Heat Stress (PARC >30C onset, >35C severe; +2C for Fakhar-e-Bhakkar)
      - Wind-Gust Lodging Risk (wind_gusts_10m_max vs effective gust cutoff)
      - Spray Weather Safety (3-15 km/h wind + inversion check + rain)
    """
    if not weather.get("available"):
        return {
            "weather_available": False,
            "current_temp_c": None,
            "current_rh_pct": None,
            "current_wind_kmh": None,
            "vpd_kpa": None,
            "rain_48h_mm": 0.0,
            "rain_72h_mm": 0.0,
            "max_temp_48h_c": None,
            "max_gust_48h_kmh": 0.0,
            "lodging_block_kmh": round(
                float(thresholds["lodging_wind_gust_block_kmh"]["value"])
                + float(variety_profile.get("lodging_gust_delta_kmh", 0.0))
                + float(sowing_profile.get("lodging_gust_delta_kmh", 0.0)),
                1,
            ),
            "lodging_gust_exceeded": False,
            "lodging_risk_index": 0.0,
            "rust_wet_hours_48h": 0,
            "rust_risk_index": 0.0,
            "heat_stress_index": 0.0,
            "heat_stress_active": False,
            "aphid_weather_favorable": False,
            "spray_today_unsafe": False,
            "spray_unsafe_reason": "",
            "light_rain_incorporation_window": False,
        }

    cur = weather["current"]
    f_days = weather.get("forecast_days") or []
    hourly = weather.get("hourly_next_48h") or []

    cur_temp = float(cur["temperature_c"])
    cur_rh = float(cur["humidity_pct"])
    cur_wind = float(cur["wind_speed_kmh"])
    vpd_kpa = compute_vpd_kpa(cur_temp, cur_rh)

    d48 = f_days[:2] if len(f_days) >= 2 else f_days
    d72 = f_days[:3] if len(f_days) >= 3 else f_days

    rain_48h = round(sum(float(d["rain_mm"]) for d in d48), 1)
    rain_72h = round(sum(float(d["rain_mm"]) for d in d72), 1)
    max_temp_48h = round(max((float(d["temp_max_c"]) for d in d48), default=cur_temp), 1)
    max_gust_48h = round(max((float(d["wind_gust_max_kmh"]) for d in d48), default=float(cur["wind_gust_kmh"])), 1)

    # Effective wind-gust lodging block threshold
    lodging_block_kmh = round(
        float(thresholds["lodging_wind_gust_block_kmh"]["value"])
        + float(variety_profile.get("lodging_gust_delta_kmh", 0.0))
        + float(sowing_profile.get("lodging_gust_delta_kmh", 0.0)),
        1,
    )
    lodging_gust_exceeded = max_gust_48h >= lodging_block_kmh
    lodging_risk_index = (
        round(min(1.0, max(0.0, (max_gust_48h - 10.0) / max(1.0, lodging_block_kmh - 10.0))), 2)
        if stage_index >= 2
        else 0.0
    )

    # Hourly leaf-wetness Yellow Stripe Rust index (USDA-ARS / CIMMYT)
    rust_tmin = float(thresholds["rust_temp_min_c"]["value"])
    rust_tmax = float(thresholds["rust_temp_max_c"]["value"])
    rust_inhibit = float(thresholds["rust_inhibit_temp_c"]["value"])
    rust_rh_lim = float(thresholds["rust_wet_rh_pct"]["value"])
    rust_dew_spread = float(thresholds["rust_dew_spread_c"]["value"])
    rust_min_hrs = float(thresholds["rust_min_wet_hours_alert"]["value"])

    wet_hours = 0
    for h in hourly:
        ht = float(h["temp_c"])
        hrh = float(h["rh_pct"])
        htd = float(h["dew_point_c"])
        if rust_tmin <= ht <= rust_tmax and (hrh >= rust_rh_lim or (ht - htd) <= rust_dew_spread):
            wet_hours += 1

    # Strongly inhibited when daytime temperatures exceed 25.0C (USDA-ARS)
    if max_temp_48h > rust_inhibit:
        raw_rust = 0.0
    else:
        raw_rust = min(1.0, wet_hours / max(1.0, rust_min_hrs * 1.35))
        if wet_hours >= rust_min_hrs:
            raw_rust = max(raw_rust, 0.72)

    rust_mod = float(variety_profile.get("rust_modifier", 1.0))
    # Even resistant cultivars trigger watch under sustained epidemic wetness (>= 10 wet hours)
    rust_risk_index = round(min(1.0, raw_rust * (0.85 if wet_hours >= 10 else max(0.75, rust_mod + 0.30))), 2)
    if wet_hours < 3 or max_temp_48h > rust_inhibit:
        rust_risk_index = 0.0

    # Terminal Heat Stress (PARC / PASTIC)
    heat_onset = float(variety_profile.get("heat_onset_c", 30.0))
    heat_severe = float(variety_profile.get("heat_severe_c", 35.0))
    if max_temp_48h <= heat_onset:
        heat_stress_index = 0.0
    else:
        heat_stress_index = round(min(1.0, (max_temp_48h - heat_onset) / max(1.0, heat_severe - heat_onset)), 2)
        if vpd_kpa > 2.2:
            heat_stress_index = round(min(1.0, heat_stress_index + 0.15), 2)
    heat_stress_active = max_temp_48h > heat_onset

    # Aphid favorable microclimate (18-28C, 50-75% RH)
    aphid_weather_favorable = (18.0 <= cur_temp <= 28.0) and (45.0 <= cur_rh <= 78.0)

    # Spray safety today (Iowa State / Ag Victoria: 3-15 km/h safe band, no rain, <=32C)
    spray_min_wind = float(thresholds["spray_wind_min_kmh"]["value"])
    spray_max_wind = float(thresholds["spray_wind_max_kmh"]["value"])
    spray_max_temp = float(thresholds["spray_temp_max_c"]["value"])
    day0_rain = float(f_days[0]["rain_mm"]) if f_days else 0.0
    day0_tmax = float(f_days[0]["temp_max_c"]) if f_days else cur_temp

    unsafe_reasons: List[str] = []
    if cur_wind > spray_max_wind:
        unsafe_reasons.append(f"wind {cur_wind} km/h > {spray_max_wind:g} km/h drift limit")
    elif cur_wind < spray_min_wind:
        unsafe_reasons.append(f"dead calm {cur_wind} km/h < {spray_min_wind:g} km/h (temperature inversion risk)")
    if day0_rain >= 2.0:
        unsafe_reasons.append(f"{day0_rain} mm rain today (wash-off risk)")
    if day0_tmax > spray_max_temp:
        unsafe_reasons.append(f"high temp {day0_tmax}°C > {spray_max_temp:g}°C evaporation limit")

    light_min = float(thresholds["light_rain_incorporation_min_mm"]["value"])
    light_max = float(thresholds["light_rain_incorporation_max_mm"]["value"])
    light_rain_window = light_min <= rain_48h <= light_max

    return {
        "weather_available": True,
        "current_temp_c": cur_temp,
        "current_rh_pct": cur_rh,
        "current_wind_kmh": cur_wind,
        "vpd_kpa": vpd_kpa,
        "rain_48h_mm": rain_48h,
        "rain_72h_mm": rain_72h,
        "max_temp_48h_c": max_temp_48h,
        "max_gust_48h_kmh": max_gust_48h,
        "lodging_block_kmh": lodging_block_kmh,
        "lodging_gust_exceeded": lodging_gust_exceeded,
        "lodging_risk_index": lodging_risk_index,
        "rust_wet_hours_48h": wet_hours,
        "rust_risk_index": rust_risk_index,
        "heat_stress_index": heat_stress_index,
        "heat_stress_active": heat_stress_active,
        "aphid_weather_favorable": aphid_weather_favorable,
        "spray_today_unsafe": len(unsafe_reasons) > 0,
        "spray_unsafe_reason": "; ".join(unsafe_reasons),
        "light_rain_incorporation_window": light_rain_window,
    }


def optimize_7day_windows(
    *,
    weather: Dict[str, Any],
    stage_index: int,
    soil_profile: Dict[str, Any],
    lodging_block_kmh: float,
    thresholds: Dict[str, Any],
    water_source: Optional[str] = None,
    warabandi_weekday: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Score each of the next 7 forecast days (0-100) for Irrigation, Fertilizer, Spray, and Harvest.
    If weather is unavailable, explicitly disables weather windows (never invents an optimal day).
    """
    if not weather.get("available") or not weather.get("forecast_days"):
        return {
            "weather_windows_available": False,
            "irrigation": None,
            "fertilizer": None,
            "spray": None,
            "harvest": None,
        }

    f_days = weather["forecast_days"]
    rain_irr_lim = float(soil_profile["rain_irrigation_delay_mm"])
    rain_fert_lim = float(soil_profile["rain_leaching_delay_mm"])
    spray_min_w = float(thresholds["spray_wind_min_kmh"]["value"])
    spray_max_w = float(thresholds["spray_wind_max_kmh"]["value"])
    spray_max_t = float(thresholds["spray_temp_max_c"]["value"])
    light_min = float(thresholds["light_rain_incorporation_min_mm"]["value"])
    light_max = float(thresholds["light_rain_incorporation_max_mm"]["value"])
    is_canal = (water_source or "").lower() in ("canal", "canal water", "canal supply")

    def _day_label(d_str: str, idx: int) -> Tuple[str, str, int]:
        dt = date.fromisoformat(d_str)
        wd = dt.weekday()
        if idx == 0:
            return f"Today ({WEEKDAY_NAMES_EN[wd]})", f"آج ({WEEKDAY_NAMES_UR[wd]})", wd
        if idx == 1:
            return f"Tomorrow ({WEEKDAY_NAMES_EN[wd]})", f"کل ({WEEKDAY_NAMES_UR[wd]})", wd
        return f"{WEEKDAY_NAMES_EN[wd]} {dt.day} {dt.strftime('%b')}", f"{WEEKDAY_NAMES_UR[wd]} {dt.day}", wd

    def _score_domain(domain: str) -> Dict[str, Any]:
        days_out: List[Dict[str, Any]] = []
        for idx, d in enumerate(f_days):
            label_en, label_ur, wd = _day_label(d["date"], idx)
            rain = float(d["rain_mm"])
            wind = float(d["wind_speed_max_kmh"])
            gust = float(d["wind_gust_max_kmh"])
            tmax = float(d["temp_max_c"])
            rh = float(d["humidity_mean_pct"])

            feasible = True
            score = 100 - idx * 3  # slight preference for earlier feasible days
            notes: List[str] = []
            is_turn = warabandi_weekday is not None and wd == int(warabandi_weekday)

            if domain == "irrigation":
                if stage_index >= 2 and gust >= lodging_block_kmh:
                    feasible = False
                    score = 5
                    notes.append(f"Gusts {gust} km/h (lodging)")
                elif rain >= rain_irr_lim:
                    feasible = False
                    score = 15
                    notes.append(f"Rain {rain} mm")
                else:
                    if stage_index >= 2 and gust >= 15.0:
                        score -= 25
                        notes.append(f"Breezy gusts {gust} km/h")
                    if rain >= 4.0:
                        score -= 15
                    if is_canal and warabandi_weekday is not None:
                        if is_turn:
                            score = min(100, score + 18)
                            notes.append("Warabandi canal turn")
                        else:
                            score -= 18
                            notes.append("Non-turn day")

            elif domain == "fertilizer":
                if rain >= rain_fert_lim:
                    feasible = False
                    score = 10
                    notes.append(f"Heavy rain {rain} mm (leaching)")
                else:
                    if light_min <= rain <= light_max:
                        score = min(100, score + 12)
                        notes.append(f"Light rain {rain} mm aids incorporation")
                    if is_canal and is_turn:
                        score = min(100, score + 10)
                        notes.append("Matches canal irrigation turn")

            elif domain == "spray":
                if wind > spray_max_w:
                    feasible = False
                    score = 10
                    notes.append(f"Wind {wind} km/h > 15 (drift)")
                elif wind < spray_min_w:
                    feasible = False
                    score = 25
                    notes.append(f"Calm {wind} km/h < 3 (inversion)")
                elif rain >= 2.0:
                    feasible = False
                    score = 15
                    notes.append(f"Rain {rain} mm (wash-off)")
                elif tmax > spray_max_t:
                    feasible = False
                    score = 20
                    notes.append(f"Temp {tmax}°C > 32°C")
                else:
                    score -= int(max(0.0, wind - 8.0) * 2)

            elif domain == "harvest":
                if rain >= 2.0:
                    feasible = False
                    score = 10
                    notes.append(f"Rain {rain} mm")
                elif rh > 78.0:
                    score -= 30
                    notes.append(f"High humidity {int(rh)}%")

            days_out.append(
                {
                    "day_index": idx,
                    "date": d["date"],
                    "label_en": label_en,
                    "label_ur": label_ur,
                    "score": max(0, min(100, int(score))),
                    "feasible": feasible,
                    "is_warabandi_day": is_turn,
                    "rain_mm": rain,
                    "wind_gust_kmh": gust,
                    "note": ", ".join(notes) if notes else "Favorable",
                }
            )

        feasible_days = [x for x in days_out if x["feasible"]]
        if not feasible_days:
            return {
                "window_status": "NO_SAFE_WINDOW_7D",
                "best_day_index": None,
                "best_date": None,
                "best_label_en": "No safe window in next 7 days",
                "best_label_ur": "آئندہ 7 دن میں محفوظ وقت دستیاب نہیں",
                "daily_scores": days_out,
            }

        best = max(feasible_days, key=lambda x: (x["score"], -x["day_index"]))
        status = "OPTIMAL_TODAY" if best["day_index"] == 0 else "WAIT_FOR_BETTER_WINDOW"
        return {
            "window_status": status,
            "best_day_index": best["day_index"],
            "best_date": best["date"],
            "best_label_en": best["label_en"],
            "best_label_ur": best["label_ur"],
            "daily_scores": days_out,
        }

    return {
        "weather_windows_available": True,
        "irrigation": _score_domain("irrigation"),
        "fertilizer": _score_domain("fertilizer"),
        "spray": _score_domain("spray"),
        "harvest": _score_domain("harvest"),
    }
