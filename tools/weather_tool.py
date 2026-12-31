"""Weather tool for the voice agent.

Uses Open-Meteo (no API key) for geocoding + current/forecast weather.
The agent uses this to give friendly, practical weather context for the
caller location and the business location around appointment times.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx


_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"


def _code_to_description(code: int) -> str:
    mapping = {
        0: "clear sky",
        1: "mostly clear",
        2: "partly cloudy",
        3: "overcast",
        45: "foggy",
        48: "foggy with rime",
        51: "light drizzle",
        53: "drizzle",
        55: "heavy drizzle",
        56: "light freezing drizzle",
        57: "freezing drizzle",
        61: "light rain",
        63: "rain",
        65: "heavy rain",
        66: "light freezing rain",
        67: "heavy freezing rain",
        71: "light snow",
        73: "snow",
        75: "heavy snow",
        77: "snow grains",
        80: "light rain showers",
        81: "rain showers",
        82: "heavy rain showers",
        85: "light snow showers",
        86: "heavy snow showers",
        95: "thunderstorm",
        96: "thunderstorm with hail",
        99: "thunderstorm with heavy hail",
    }
    return mapping.get(code, "changing weather")


def _is_bad_weather(code: int) -> bool:
    # Fog, drizzle/rain, freezing rain, snow, showers, thunderstorms.
    return code >= 45


async def get_weather_for_city(city: str, when_iso_utc: str | None = None) -> dict[str, Any]:
    """Get weather for a city, optionally near a specific UTC time."""
    city = (city or "").strip()
    if not city:
        return {"ok": False, "message": "City is required."}

    async with httpx.AsyncClient(timeout=15.0) as c:
        geo = await c.get(
            _GEOCODE_URL,
            params={"name": city, "count": 1, "language": "en", "format": "json"},
        )
        geo.raise_for_status()
        results = (geo.json() or {}).get("results") or []
        if not results:
            return {"ok": False, "message": f"I could not find weather for {city}."}
        place = results[0]
        lat = place["latitude"]
        lon = place["longitude"]
        resolved_name = place.get("name") or city
        country = place.get("country") or ""
        admin1 = place.get("admin1") or ""
        tz_name = place.get("timezone") or "UTC"

        fx = await c.get(
            _FORECAST_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,weather_code,precipitation,wind_speed_10m",
                "hourly": "temperature_2m,weather_code,precipitation_probability,precipitation",
                "forecast_days": 7,
                "timezone": tz_name,
            },
        )
        fx.raise_for_status()
        data = fx.json() or {}

    current = data.get("current") or {}
    current_code = int(current.get("weather_code", 0) or 0)
    current_desc = _code_to_description(current_code)

    result: dict[str, Any] = {
        "ok": True,
        "city": resolved_name,
        "region": admin1,
        "country": country,
        "timezone": data.get("timezone") or tz_name,
        "current": {
            "time": current.get("time"),
            "temperature_c": current.get("temperature_2m"),
            "description": current_desc,
            "weather_code": current_code,
            "is_bad_weather": _is_bad_weather(current_code),
            "precipitation_mm": current.get("precipitation"),
            "wind_kmh": current.get("wind_speed_10m"),
        },
    }

    # If a target time was provided, find nearest hourly forecast in location timezone.
    if when_iso_utc:
        try:
            target_utc = datetime.fromisoformat(when_iso_utc.replace("Z", "+00:00")).astimezone(timezone.utc)
            loc_tz = ZoneInfo(tz_name)
            target_local = target_utc.astimezone(loc_tz).replace(tzinfo=None)
            hourly = data.get("hourly") or {}
            times = hourly.get("time") or []
            codes = hourly.get("weather_code") or []
            temps = hourly.get("temperature_2m") or []
            probs = hourly.get("precipitation_probability") or []
            prec = hourly.get("precipitation") or []
            best = None
            for i, t in enumerate(times):
                try:
                    lt = datetime.fromisoformat(str(t))
                    diff = abs((lt - target_local).total_seconds())
                except Exception:
                    continue
                if best is None or diff < best[0]:
                    best = (diff, i)
            if best and best[0] <= 3 * 3600:
                i = best[1]
                code = int(codes[i] or 0)
                result["at_time"] = {
                    "time_local": times[i],
                    "temperature_c": temps[i] if i < len(temps) else None,
                    "description": _code_to_description(code),
                    "weather_code": code,
                    "is_bad_weather": _is_bad_weather(code),
                    "precipitation_probability_percent": probs[i] if i < len(probs) else None,
                    "precipitation_mm": prec[i] if i < len(prec) else None,
                }
        except Exception:
            pass

    c = result["current"]
    summary = f"Current weather in {resolved_name}"
    if country:
        summary += f", {country}"
    summary += f": {c['description']}, {c['temperature_c']} degrees Celsius."
    at = result.get("at_time")
    if at:
        summary += f" Around the scheduled time: {at['description']}"
        if at.get('temperature_c') is not None:
            summary += f", {at['temperature_c']} degrees Celsius"
        if at.get('precipitation_probability_percent') is not None:
            summary += f", chance of rain {at['precipitation_probability_percent']} percent"
        summary += "."
    result["summary"] = summary
    return result

