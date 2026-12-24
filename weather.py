"""Historical weather lookup shared by the Strava and Garmin MCP servers."""
from datetime import datetime

import httpx

_WMO_CODES = {
    0: "Clear sky",
    1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Icy fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Light showers", 81: "Rain showers", 82: "Heavy showers",
    85: "Snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with hail", 99: "Thunderstorm with heavy hail",
}


def fetch_weather(lat: float, lng: float, start_date_local: str) -> dict | None:
    """Query Open-Meteo historical archive for weather at a run's start time/location.

    Returns a compact dict or None if the location is missing or the call fails.
    """
    try:
        # Strava separates date and time with "T"; Garmin's activity list uses a space
        dt = datetime.fromisoformat(start_date_local[:19])
        date_str = dt.strftime("%Y-%m-%d")
        hour = dt.hour

        resp = httpx.get(
            "https://archive-api.open-meteo.com/v1/archive",
            params={
                "latitude": lat,
                "longitude": lng,
                "start_date": date_str,
                "end_date": date_str,
                "hourly": "temperature_2m,relative_humidity_2m,wind_speed_10m,precipitation,weather_code",
                "timezone": "auto",
                "wind_speed_unit": "kmh",
            },
            timeout=10,
        )
        resp.raise_for_status()
        hourly = resp.json().get("hourly", {})

        return {
            "temperature_c": hourly.get("temperature_2m", [None])[hour],
            "humidity_pct": hourly.get("relative_humidity_2m", [None])[hour],
            "wind_speed_kmh": hourly.get("wind_speed_10m", [None])[hour],
            "precipitation_mm": hourly.get("precipitation", [None])[hour],
            "conditions": _WMO_CODES.get(
                (hourly.get("weather_code") or [None])[hour], "Unknown"
            ),
        }
    except Exception:
        return None
