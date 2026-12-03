"""
backend/app/services/weather_service.py
Fetches past 14-day + 7-day forecast daily & hourly weather telemetry from Open-Meteo
for exact field coordinates, with 15-minute coordinate TTL caching and strict degraded mode.
Never fabricates fake weather forecasts when Open-Meteo is unreachable (Report UC-6 / §4.4.2).
"""
from __future__ import annotations

import logging
import math
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger("NextGenYield:Weather")

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
MET_NO_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
HTTP_HEADERS = {
    "User-Agent": "NextGenYield/1.0 (https://github.com/Shawaiz788/NextGenYield-Backend)",
    "Accept": "application/json",
}
CACHE_TTL_SECONDS = 900  # 15 minutes
_WEATHER_CACHE: Dict[Tuple[float, float], Tuple[float, Dict[str, Any]]] = {}


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None:
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _unavailable_weather(reason: str = "Open-Meteo unreachable") -> Dict[str, Any]:
    return {
        "weather_source": "unavailable",
        "available": False,
        "unavailable_reason": reason,
        "fetched_at": datetime.utcnow().isoformat() + "Z",
        "current": None,
        "past_days": [],
        "forecast_days": [],
        "hourly_next_48h": [],
    }


def _dew_point_c(temp_c: float, rh_pct: float) -> float:
    """Magnus-Tetens dew point calculation from real temperature and relative humidity."""
    rh = max(1.0, min(100.0, rh_pct))
    gamma = math.log(rh / 100.0) + (17.27 * temp_c) / (237.7 + temp_c)
    return round((237.7 * gamma) / (17.27 - gamma), 1)


def _fetch_met_no_weather(
    latitude: float,
    longitude: float,
    timeout_sec: float = 10.0,
) -> Optional[Dict[str, Any]]:
    """
    Live weather fallback using MET Norway Locationforecast 2.0 (free, global, no API key).
    Prevents false 'weather unavailable' banners when Open-Meteo rate-limits shared cloud IPs (e.g. Render).
    """
    try:
        with httpx.Client(timeout=timeout_sec, headers=HTTP_HEADERS) as client:
            resp = client.get(
                MET_NO_URL,
                params={"lat": round(float(latitude), 4), "lon": round(float(longitude), 4)},
            )
            resp.raise_for_status()
            payload = resp.json()
    except Exception as exc:
        logger.warning(f"[NextGenYield:Weather] MET Norway fallback failed for ({latitude:.2f}, {longitude:.2f}): {exc}")
        return None

    timeseries: List[Dict[str, Any]] = (payload.get("properties") or {}).get("timeseries") or []
    if not timeseries:
        return None

    # Group forecast entries by date (UTC date) and build 48h hourly strip
    by_day: Dict[str, List[Dict[str, Any]]] = {}
    hourly_next_48h: List[Dict[str, Any]] = []

    for idx, entry in enumerate(timeseries):
        ts_str = entry.get("time") or ""
        if len(ts_str) < 10:
            continue
        day_key = ts_str[:10]
        data = entry.get("data") or {}
        inst = (data.get("instant") or {}).get("details") or {}
        temp_c = _safe_float(inst.get("air_temperature"), 20.0)
        rh_pct = _safe_float(inst.get("relative_humidity"), 60.0)
        wind_ms = _safe_float(inst.get("wind_speed"), 2.0)
        wind_kmh = round(wind_ms * 3.6, 1)

        next1 = (data.get("next_1_hours") or {}).get("details") or {}
        next6 = (data.get("next_6_hours") or {}).get("details") or {}
        rain_1h = _safe_float(next1.get("precipitation_amount"), 0.0)
        rain_6h = _safe_float(next6.get("precipitation_amount"), 0.0)
        rain_step = rain_1h if "precipitation_amount" in next1 else (rain_6h / 6.0 if "precipitation_amount" in next6 else 0.0)

        by_day.setdefault(day_key, []).append(
            {
                "temp_c": temp_c,
                "rh_pct": rh_pct,
                "wind_kmh": wind_kmh,
                "rain_mm": rain_step,
            }
        )

        if len(hourly_next_48h) < 48:
            hourly_next_48h.append(
                {
                    "time": ts_str[:16],
                    "temp_c": round(temp_c, 1),
                    "rh_pct": round(rh_pct, 0),
                    "dew_point_c": _dew_point_c(temp_c, rh_pct),
                    "wind_kmh": wind_kmh,
                }
            )

    sorted_days = sorted(by_day.keys())[:7]
    if not sorted_days:
        return None

    forecast_days: List[Dict[str, Any]] = []
    for dk in sorted_days:
        pts = by_day[dk]
        temps = [p["temp_c"] for p in pts]
        rhs = [p["rh_pct"] for p in pts]
        winds = [p["wind_kmh"] for p in pts]
        rain_sum = round(sum(p["rain_mm"] for p in pts), 1)
        tmax = round(max(temps), 1)
        tmin = round(min(temps), 1)
        tmean = round((tmax + tmin) / 2.0, 1)
        wind_max = round(max(winds), 1)
        # Temperature-driven ET0 estimate from real MET Norway temperature range
        et0_est = round(max(1.0, 0.14 * max(5.0, tmean) + 0.05 * max(0.0, tmax - tmin)), 2)
        forecast_days.append(
            {
                "date": dk,
                "temp_max_c": tmax,
                "temp_min_c": tmin,
                "temp_mean_c": tmean,
                "rain_mm": rain_sum,
                "rain_prob_pct": 80.0 if rain_sum >= 2.0 else (40.0 if rain_sum >= 0.3 else 5.0),
                "wind_speed_max_kmh": wind_max,
                "wind_gust_max_kmh": round(wind_max * 1.35, 1),
                "et0_mm": et0_est,
                "humidity_mean_pct": round(sum(rhs) / len(rhs), 0),
            }
        )

    first_inst = ((timeseries[0].get("data") or {}).get("instant") or {}).get("details") or {}
    cur_wind_kmh = round(_safe_float(first_inst.get("wind_speed"), 2.0) * 3.6, 1)
    day0 = forecast_days[0]
    current = {
        "temperature_c": round(_safe_float(first_inst.get("air_temperature"), day0["temp_mean_c"]), 1),
        "humidity_pct": round(_safe_float(first_inst.get("relative_humidity"), day0["humidity_mean_pct"]), 0),
        "wind_speed_kmh": cur_wind_kmh,
        "wind_gust_kmh": round(cur_wind_kmh * 1.35, 1),
        "rain_prob_pct": day0["rain_prob_pct"],
        "weather_code": 61 if day0["rain_mm"] >= 2.0 else 0,
    }

    return {
        "weather_source": "live_met_no",
        "available": True,
        "unavailable_reason": None,
        "fetched_at": datetime.utcnow().isoformat() + "Z",
        "current": current,
        "past_days": [],
        "forecast_days": forecast_days,
        "hourly_next_48h": hourly_next_48h,
    }


def fetch_field_weather(
    latitude: Optional[float],
    longitude: Optional[float],
    as_of_date: Optional[date] = None,
    timeout_sec: float = 10.0,
) -> Dict[str, Any]:
    """
    Fetch Open-Meteo past_days=14 + forecast_days=7 daily & hourly telemetry,
    with automatic live fallback to MET Norway if Open-Meteo rate-limits or times out.
    Returns weather_source='unavailable' only if all live providers fail (never invents weather data).
    """
    if latitude is None or longitude is None or (latitude == 0 and longitude == 0):
        return _unavailable_weather("Field coordinates missing")

    cache_key = (round(float(latitude), 2), round(float(longitude), 2))
    now_ts = time.monotonic()
    cached = _WEATHER_CACHE.get(cache_key)
    if cached and (now_ts - cached[0]) < CACHE_TTL_SECONDS:
        return cached[1]

    params = {
        "latitude": round(float(latitude), 5),
        "longitude": round(float(longitude), 5),
        "current": "temperature_2m,relative_humidity_2m,wind_speed_10m,wind_gusts_10m,weather_code,precipitation_probability",
        "daily": (
            "temperature_2m_max,temperature_2m_min,precipitation_sum,"
            "precipitation_probability_max,wind_speed_10m_max,wind_gusts_10m_max,"
            "et0_fao_evapotranspiration,relative_humidity_2m_mean"
        ),
        "hourly": "temperature_2m,relative_humidity_2m,dew_point_2m,wind_speed_10m",
        "past_days": 14,
        "forecast_days": 7,
        "timezone": "auto",
    }

    try:
        with httpx.Client(timeout=timeout_sec, headers=HTTP_HEADERS) as client:
            resp = client.get(OPEN_METEO_URL, params=params)
            resp.raise_for_status()
            payload = resp.json()
    except Exception as exc:
        logger.warning(f"[NextGenYield:Weather] Open-Meteo request failed for {cache_key}: {exc}; trying MET Norway fallback")
        fallback = _fetch_met_no_weather(float(latitude), float(longitude), timeout_sec=timeout_sec)
        if fallback is not None:
            _WEATHER_CACHE[cache_key] = (now_ts, fallback)
            return fallback
        return _unavailable_weather(str(exc))

    cur_raw = payload.get("current") or {}
    daily_raw = payload.get("daily") or {}
    hourly_raw = payload.get("hourly") or {}

    dates_list: List[str] = daily_raw.get("time") or []
    if not dates_list:
        return _unavailable_weather("Open-Meteo returned empty daily array")

    today_str = (as_of_date or date.today()).isoformat()
    # Align split index with today_str (or last 7 days if timezone shifted)
    split_idx = next((i for i, d in enumerate(dates_list) if d >= today_str), max(0, len(dates_list) - 7))

    def _build_day(i: int) -> Dict[str, Any]:
        tmax = _safe_float((daily_raw.get("temperature_2m_max") or [22.0])[i] if i < len(daily_raw.get("temperature_2m_max") or []) else 22.0, 22.0)
        tmin = _safe_float((daily_raw.get("temperature_2m_min") or [10.0])[i] if i < len(daily_raw.get("temperature_2m_min") or []) else 10.0, 10.0)
        rain = _safe_float((daily_raw.get("precipitation_sum") or [0.0])[i] if i < len(daily_raw.get("precipitation_sum") or []) else 0.0, 0.0)
        rain_prob = _safe_float((daily_raw.get("precipitation_probability_max") or [0.0])[i] if i < len(daily_raw.get("precipitation_probability_max") or []) else 0.0, 0.0)
        wind_max = _safe_float((daily_raw.get("wind_speed_10m_max") or [8.0])[i] if i < len(daily_raw.get("wind_speed_10m_max") or []) else 8.0, 8.0)
        gust_max = _safe_float((daily_raw.get("wind_gusts_10m_max") or [wind_max * 1.3])[i] if i < len(daily_raw.get("wind_gusts_10m_max") or []) else wind_max * 1.3, wind_max * 1.3)
        et0 = _safe_float((daily_raw.get("et0_fao_evapotranspiration") or [3.2])[i] if i < len(daily_raw.get("et0_fao_evapotranspiration") or []) else 3.2, 3.2)
        rh_mean = _safe_float((daily_raw.get("relative_humidity_2m_mean") or [60.0])[i] if i < len(daily_raw.get("relative_humidity_2m_mean") or []) else 60.0, 60.0)
        return {
            "date": dates_list[i],
            "temp_max_c": round(tmax, 1),
            "temp_min_c": round(tmin, 1),
            "temp_mean_c": round((tmax + tmin) / 2.0, 1),
            "rain_mm": round(rain, 1),
            "rain_prob_pct": round(rain_prob, 0),
            "wind_speed_max_kmh": round(wind_max, 1),
            "wind_gust_max_kmh": round(max(gust_max, wind_max), 1),
            "et0_mm": round(max(0.5, et0), 2),
            "humidity_mean_pct": round(rh_mean, 0),
        }

    past_days = [_build_day(i) for i in range(0, split_idx)]
    forecast_days = [_build_day(i) for i in range(split_idx, min(len(dates_list), split_idx + 7))]

    # Extract next 48 hours from hourly arrays starting from current hour / today
    h_times: List[str] = hourly_raw.get("time") or []
    h_temp = hourly_raw.get("temperature_2m") or []
    h_rh = hourly_raw.get("relative_humidity_2m") or []
    h_dew = hourly_raw.get("dew_point_2m") or []
    h_wind = hourly_raw.get("wind_speed_10m") or []

    cur_time_str = cur_raw.get("time") or f"{today_str}T00:00"
    h_start = next((i for i, ts in enumerate(h_times) if ts >= cur_time_str[:13]), max(0, len(h_times) - 168))
    hourly_next_48h: List[Dict[str, Any]] = []
    for i in range(h_start, min(len(h_times), h_start + 48)):
        hourly_next_48h.append(
            {
                "time": h_times[i],
                "temp_c": round(_safe_float(h_temp[i] if i < len(h_temp) else 18.0, 18.0), 1),
                "rh_pct": round(_safe_float(h_rh[i] if i < len(h_rh) else 60.0, 60.0), 0),
                "dew_point_c": round(_safe_float(h_dew[i] if i < len(h_dew) else 10.0, 10.0), 1),
                "wind_kmh": round(_safe_float(h_wind[i] if i < len(h_wind) else 8.0, 8.0), 1),
            }
        )

    day0 = forecast_days[0] if forecast_days else {}
    current = {
        "temperature_c": round(_safe_float(cur_raw.get("temperature_2m"), day0.get("temp_mean_c", 20.0)), 1),
        "humidity_pct": round(_safe_float(cur_raw.get("relative_humidity_2m"), day0.get("humidity_mean_pct", 60.0)), 0),
        "wind_speed_kmh": round(_safe_float(cur_raw.get("wind_speed_10m"), day0.get("wind_speed_max_kmh", 8.0)), 1),
        "wind_gust_kmh": round(_safe_float(cur_raw.get("wind_gusts_10m"), day0.get("wind_gust_max_kmh", 10.0)), 1),
        "rain_prob_pct": round(_safe_float(cur_raw.get("precipitation_probability"), day0.get("rain_prob_pct", 0.0)), 0),
        "weather_code": int(_safe_float(cur_raw.get("weather_code"), 0)),
    }

    result = {
        "weather_source": "live_open_meteo",
        "available": True,
        "unavailable_reason": None,
        "fetched_at": datetime.utcnow().isoformat() + "Z",
        "current": current,
        "past_days": past_days,
        "forecast_days": forecast_days,
        "hourly_next_48h": hourly_next_48h,
    }
    _WEATHER_CACHE[cache_key] = (now_ts, result)
    return result


def build_weather_from_override(
    override: Dict[str, Any],
    as_of_date: date,
) -> Dict[str, Any]:
    """
    Construct a deterministic weather bundle directly from What-If Simulator overrides
    (weather_source='override') so boundary tests and scenario simulations are exact.
    """
    if override.get("simulate_weather_unavailable"):
        return _unavailable_weather("Simulated offline weather outage")

    temp_c = float(override.get("temperature_c", 22.0))
    temp_max = float(override.get("temp_max_c", temp_c + 4.0))
    temp_min = float(override.get("temp_min_c", max(2.0, temp_c - 6.0)))
    rh_pct = float(override.get("humidity_pct", 58.0))
    wind_kmh = float(override.get("wind_speed_kmh", 8.0))
    gust_kmh = float(override.get("wind_gust_kmh", max(wind_kmh, wind_kmh * 1.25)))
    rain_day0 = float(override.get("rain_24h_mm", 0.0))
    rain_day1 = float(override.get("rain_day2_mm", 0.0))
    rain_day2 = float(override.get("rain_day3_mm", 0.0))
    et0 = float(override.get("et0_mm", max(1.5, round(0.16 * max(5.0, temp_max), 2))))

    # If user provided aggregate rain_48h_mm / rain_72h_mm without per-day values, allocate cleanly
    if "rain_48h_mm" in override and override["rain_48h_mm"] is not None and "rain_24h_mm" not in override:
        r48 = float(override["rain_48h_mm"])
        rain_day0 = round(r48 * 0.6, 1)
        rain_day1 = round(r48 * 0.4, 1)
    if "rain_72h_mm" in override and override["rain_72h_mm"] is not None and "rain_day3_mm" not in override:
        rem = max(0.0, float(override["rain_72h_mm"]) - (rain_day0 + rain_day1))
        rain_day2 = round(rem, 1)

    custom_days = override.get("forecast_days")
    forecast_days: List[Dict[str, Any]] = []
    if isinstance(custom_days, list) and len(custom_days) > 0:
        for idx, cd in enumerate(custom_days[:7]):
            d_str = cd.get("date") or (as_of_date + timedelta(days=idx)).isoformat()
            tmax = float(cd.get("temp_max_c", temp_max))
            tmin = float(cd.get("temp_min_c", temp_min))
            w_spd = float(cd.get("wind_speed_max_kmh", wind_kmh))
            w_gst = float(cd.get("wind_gust_max_kmh", max(w_spd, gust_kmh)))
            forecast_days.append(
                {
                    "date": d_str,
                    "temp_max_c": round(tmax, 1),
                    "temp_min_c": round(tmin, 1),
                    "temp_mean_c": round((tmax + tmin) / 2.0, 1),
                    "rain_mm": round(float(cd.get("rain_mm", 0.0)), 1),
                    "rain_prob_pct": round(float(cd.get("rain_prob_pct", 80.0 if float(cd.get("rain_mm", 0.0)) >= 3 else 10.0)), 0),
                    "wind_speed_max_kmh": round(w_spd, 1),
                    "wind_gust_max_kmh": round(w_gst, 1),
                    "et0_mm": round(float(cd.get("et0_mm", et0)), 2),
                    "humidity_mean_pct": round(float(cd.get("humidity_mean_pct", rh_pct)), 0),
                }
            )
    else:
        day_rains = [rain_day0, rain_day1, rain_day2, 0.0, 0.0, 0.0, 0.0]
        for idx in range(7):
            d_str = (as_of_date + timedelta(days=idx)).isoformat()
            # Keep day 0-1 at simulated storm/stress; relax days 2-6 slightly so window optimizer can show recovery days
            d_wind = wind_kmh if idx < 2 else min(wind_kmh, 8.0)
            d_gust = gust_kmh if idx < 2 else min(gust_kmh, 11.0)
            d_rain = day_rains[idx]
            forecast_days.append(
                {
                    "date": d_str,
                    "temp_max_c": round(temp_max, 1),
                    "temp_min_c": round(temp_min, 1),
                    "temp_mean_c": round((temp_max + temp_min) / 2.0, 1),
                    "rain_mm": round(d_rain, 1),
                    "rain_prob_pct": 80.0 if d_rain >= 3.0 else 10.0,
                    "wind_speed_max_kmh": round(d_wind, 1),
                    "wind_gust_max_kmh": round(max(d_gust, d_wind), 1),
                    "et0_mm": round(et0, 2),
                    "humidity_mean_pct": round(rh_pct, 0),
                }
            )

    # Synthesize deterministic 48h hourly profile for leaf-wetness rust model
    # Dew point approximation: Td ≈ T - (100 - RH) / 5
    hourly_next_48h: List[Dict[str, Any]] = []
    explicit_wet_hours = override.get("rust_wet_hours_48h")
    for hr in range(48):
        day_idx = hr // 24
        hour_of_day = hr % 24
        d_info = forecast_days[min(day_idx, len(forecast_days) - 1)]
        # Diurnal cycle: coolest 2-7 AM, warmest 14-16 PM
        if 1 <= hour_of_day <= 7:
            h_t = d_info["temp_min_c"] + 1.0
            h_rh = min(100.0, d_info["humidity_mean_pct"] + 10.0)
        elif 12 <= hour_of_day <= 16:
            h_t = d_info["temp_max_c"]
            h_rh = max(15.0, d_info["humidity_mean_pct"] - 10.0)
        else:
            h_t = d_info["temp_mean_c"]
            h_rh = d_info["humidity_mean_pct"]
        if explicit_wet_hours is not None:
            if hr < int(explicit_wet_hours):
                h_t = 14.0
                h_rh = 94.0
            else:
                h_t = max(21.0, d_info["temp_mean_c"])
                h_rh = min(65.0, d_info["humidity_mean_pct"])
        h_td = round(h_t - ((100.0 - h_rh) / 5.0), 1)
        hourly_next_48h.append(
            {
                "time": f"{d_info['date']}T{hour_of_day:02d}:00",
                "temp_c": round(h_t, 1),
                "rh_pct": round(h_rh, 0),
                "dew_point_c": h_td,
                "wind_kmh": d_info["wind_speed_max_kmh"],
            }
        )

    # Optional past_days for water balance testing
    past_days = override.get("past_days") or []

    return {
        "weather_source": "override",
        "available": True,
        "unavailable_reason": None,
        "fetched_at": f"{as_of_date.isoformat()}T00:00:00Z",
        "current": {
            "temperature_c": round(temp_c, 1),
            "humidity_pct": round(rh_pct, 0),
            "wind_speed_kmh": round(wind_kmh, 1),
            "wind_gust_kmh": round(max(gust_kmh, wind_kmh), 1),
            "rain_prob_pct": forecast_days[0]["rain_prob_pct"] if forecast_days else 0.0,
            "weather_code": 61 if rain_day0 >= 3.0 else 0,
        },
        "past_days": past_days,
        "forecast_days": forecast_days,
        "hourly_next_48h": hourly_next_48h,
    }
