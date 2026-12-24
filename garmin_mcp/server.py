"""Garmin MCP server — exposes the Garmin Connect Personal API as coaching tools.

Run as a subprocess via stdio transport; do not add any print() calls here
as stdout is reserved for the MCP protocol.

The agent truncates long tool results, so lists are returned as compact
{"columns": [...], "rows": [[...]]} tables, and owner, social and location
fields are never passed on.
"""
import concurrent.futures
import json
import logging
import statistics
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from mcp.server.fastmcp import FastMCP

from garmin_mcp.fit import LapsUnavailable, read_laps
from garmin_mcp.garmin_client import GarminClient
from weather import fetch_weather

# Send logs to stderr only — stdout is the MCP protocol channel
logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

mcp = FastMCP("garmin-coach")
_client: GarminClient | None = None

_PAGE_SIZE = 100

# Fewer days than this say too little about what is normal for the athlete
_MIN_DAYS_FOR_TYPICAL = 5

# summaryDTO fields kept by get_activity, beyond those handled by name
_ACTIVITY_KEEP = {
    "startTimeLocal", "elevationGain", "elevationLoss", "calories",
    "averageHR", "maxHR", "averageRunCadence", "maxRunCadence",
    "averagePower", "normalizedPower", "strideLength",
    "groundContactTime", "verticalOscillation", "verticalRatio",
    "trainingEffect", "anaerobicTrainingEffect", "trainingEffectLabel",
    "activityTrainingLoad", "recoveryHeartRate",
    "beginPotentialStamina", "endPotentialStamina",
    "directWorkoutFeel", "directWorkoutComplianceScore",
    "averageTemperature",
}

_FASTEST_SPLITS = {
    "fastestSplit_400": "400m",
    "fastestSplit_1000": "1km",
    "fastestSplit_1609": "1 mile",
    "fastestSplit_5000": "5km",
    "fastestSplit_10000": "10km",
    "fastestSplit_21098": "half marathon",
    "fastestSplit_42195": "marathon",
}


def get_client() -> GarminClient:
    global _client
    if _client is None:
        _client = GarminClient()
    return _client


def _round(value):
    return round(value, 1) if isinstance(value, float) else value


def _pace(speed: float | None) -> str | None:
    """Convert m/s to min/km, e.g. 3.0 -> '5:33'."""
    if not speed:
        return None
    seconds = round(1000 / speed)
    return f"{seconds // 60}:{seconds % 60:02d}"


def _compact(record: dict) -> dict:
    return {k: _round(v) for k, v in record.items() if v is not None}


def _table(records: list[dict]) -> dict:
    """Turn uniform dicts into a table, dropping columns that are always empty."""
    columns = [
        c for c in (records[0] if records else {})
        if any(r[c] is not None for r in records)
    ]
    return {
        "columns": columns,
        "rows": [[_round(r[c]) for c in columns] for r in records],
    }


def _dump(data) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def _date_range(
    start_date: str | None, end_date: str | None, default_days: int, max_days: int
) -> tuple[str, str]:
    """Fill in missing dates and enforce the endpoint's range limit (inclusive days)."""
    end = date.fromisoformat(end_date) if end_date else date.today()
    start = (
        date.fromisoformat(start_date)
        if start_date
        else end - timedelta(days=default_days - 1)
    )
    if start > end:
        raise ValueError("start_date must not be after end_date")
    if (end - start).days >= max_days:
        raise ValueError(f"Date range is too long: the maximum is {max_days} days")
    return start.isoformat(), end.isoformat()


def _daily_result(
    records: list[dict], start: str, end: str, what: str, typical: tuple[str, ...] = ()
) -> str:
    """Build a dated table. Columns named in typical also get their median, so the
    athlete's norm is computed here rather than estimated by the model."""
    if not records:
        return _dump({
            "start_date": start,
            "end_date": end,
            "note": f"No {what} recorded in this period. The watch may not have been "
                    "worn, or may not support it. Do not infer values.",
        })
    result = _table(sorted(records, key=lambda r: r["date"] or ""))
    medians = {}
    for column in typical:
        values = [r[column] for r in records if r[column] is not None]
        if len(values) >= _MIN_DAYS_FOR_TYPICAL:
            medians[column] = _round(float(statistics.median(values)))
    if medians:
        result["typical_for_athlete"] = medians
    return _dump(result)


def _weather(lat, lng, start_local) -> dict | None:
    if lat is None or lng is None or not start_local:
        return None
    return fetch_weather(lat, lng, start_local)


@mcp.tool()
def get_athlete() -> str:
    """Get the athlete's measurement preference (metric/imperial), time zone,
    available training days, preferred long-run days, and latest weight in the
    past year, if recorded."""
    client = get_client()
    settings = client.get_user_settings() or {}
    today = date.today()
    weights = client.get_weights(
        (today - timedelta(days=363)).isoformat(), today.isoformat()
    )
    latest = max(weights or [], key=lambda w: w.get("calendarDate") or "", default={})
    weight = latest.get("weight")
    if weight and weight > 500:
        weight /= 1000  # documented as kilograms, but returned in grams
    return _dump(_compact({
        "measurement_system": settings.get("measurementSystem"),
        "time_zone": settings.get("timeZone"),
        "available_training_days": settings.get("availableTrainingDays"),
        "preferred_long_training_days": settings.get("preferredLongTrainingDays"),
        "weight_kg": weight,
        "weight_date": latest.get("calendarDate"),
    }))


@mcp.tool()
def get_athlete_stats() -> str:
    """Get running totals for the last 28 days and the year to date: number of
    runs, distance (metres), moving time (seconds) and elevation gain (metres).
    Lifetime totals are not available from Garmin."""
    client = get_client()
    today = date.today()
    recent_start = today - timedelta(days=27)
    year_start = today.replace(month=1, day=1)

    runs, offset = [], 0
    while True:
        page = client.list_activities(
            start_date=min(recent_start, year_start).isoformat(),
            end_date=today.isoformat(),
            limit=_PAGE_SIZE,
            start=offset,
            activity_type="running",
        ) or []
        runs.extend(page)
        if len(page) < _PAGE_SIZE:
            break
        offset += _PAGE_SIZE

    def totals(since: date) -> dict:
        subset = [
            r for r in runs if (r.get("startTimeLocal") or "")[:10] >= since.isoformat()
        ]

        def total(*keys):
            # Use the first key present; manual runs may lack movingDuration
            return round(sum(
                next((r[k] for k in keys if r.get(k) is not None), 0) for r in subset
            ))

        return {
            "since": since.isoformat(),
            "count": len(subset),
            "distance_m": total("distance"),
            "moving_time_s": total("movingDuration", "duration"),
            "elevation_gain_m": total("elevationGain"),
        }

    return _dump({
        "last_28_days": totals(recent_start),
        "year_to_date": totals(year_start),
    })


@mcp.tool()
def get_athlete_zones() -> str:
    """Get the athlete's heart rate zones: the lowest bpm of each zone 1-5, plus the
    max and resting heart rate they are based on. May include one set per sport."""
    keep = (
        "sport", "trainingMethod", "zone1Floor", "zone2Floor", "zone3Floor",
        "zone4Floor", "zone5Floor", "maxHeartRateUsed", "restingHeartRateUsed",
        "lactateThresholdHeartRateUsed",
    )
    zones = get_client().get_heart_rate_zones() or []
    return _dump([_compact({k: z.get(k) for k in keep}) for z in zones])


@mcp.tool()
def list_activities(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    activity_type: Optional[str] = None,
    limit: int = 10,
    start: int = 0,
) -> str:
    """List the athlete's activities, newest first, as a table.

    start_date and end_date are inclusive YYYY-MM-DD dates in local time. Work them
    out from today's date. For the "latest" run, omit both and use a small limit.
    activity_type filters by parent type, e.g. "running" (includes trail and
    treadmill) or "cycling". Use start as an offset for paging.
    Default limit is 10, max 100. Results over about 15 rows may be cut off, so page
    through longer periods, or use get_athlete_stats for totals.

    Distances are metres, times are seconds, pace is min/km, cadence is steps per
    minute. aerobic_te and anaerobic_te are Garmin Training Effect (0-5), and load is
    Garmin's training load. Weather is at the start of the activity. Columns with no
    data at all are left out."""
    activities = get_client().list_activities(
        start_date=start_date,
        end_date=end_date,
        limit=max(1, min(limit, _PAGE_SIZE)),
        start=max(0, start),
        activity_type=activity_type,
    ) or []
    if not activities:
        return _dump({"note": "No activities found for these filters."})

    def row(a: dict) -> dict:
        weather = _weather(
            a.get("startLatitude"), a.get("startLongitude"), a.get("startTimeLocal")
        ) or {}
        return {
            "id": a.get("activityId"),
            "name": a.get("activityName"),
            "type": (a.get("activityType") or {}).get("typeKey"),
            "event": (a.get("eventType") or {}).get("typeKey"),
            "start_local": (a.get("startTimeLocal") or "")[:16],
            "distance_m": round(a.get("distance") or 0),
            "duration_s": round(a.get("duration") or 0),
            "pace": _pace(a.get("averageSpeed")),
            "avg_hr": a.get("averageHR"),
            "max_hr": a.get("maxHR"),
            "cadence": a.get("averageRunningCadenceInStepsPerMinute"),
            "elev_gain_m": a.get("elevationGain"),
            "aerobic_te": a.get("aerobicTrainingEffect"),
            "anaerobic_te": a.get("anaerobicTrainingEffect"),
            "load": a.get("activityTrainingLoad"),
            "temp_c": weather.get("temperature_c"),
            "humidity_pct": weather.get("humidity_pct"),
            "wind_kmh": weather.get("wind_speed_kmh"),
            "conditions": weather.get("conditions"),
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        return _dump(_table(list(pool.map(row, activities))))


@mcp.tool()
def get_activity(activity_id: int) -> str:
    """Get detailed data for one activity by its Garmin ID (from list_activities).

    Includes pace, heart rate, cadence, running dynamics, training effect and load,
    the athlete's own effort and feel ratings, seconds spent in each heart rate zone,
    fastest splits (seconds), weather, and totals per segment type (e.g. all active
    intervals together, all rests together). directWorkoutFeel runs from 0 (very weak)
    to 100 (very strong), and strideLength is in centimetres. Fields the watch did not
    record are left out. Use get_activity_laps for individual laps."""
    client = get_client()
    data = client.get_activity(activity_id) or {}
    summary = data.get("summaryDTO") or {}
    start_local = summary.get("startTimeLocal")
    rpe = summary.get("directWorkoutRpe")

    result = {
        "id": activity_id,
        "name": data.get("activityName"),
        "description": data.get("description"),
        "type": (data.get("activityTypeDTO") or {}).get("typeKey"),
        "event": (data.get("eventTypeDTO") or {}).get("typeKey"),
        "distance_m": summary.get("distance"),
        "duration_s": summary.get("duration"),
        "moving_s": summary.get("movingDuration"),
        "elapsed_s": summary.get("elapsedDuration"),
        "pace": _pace(summary.get("averageSpeed")),
        "best_pace": _pace(summary.get("maxSpeed")),
        # Garmin stores the 1-10 effort rating as 10-100
        "perceived_effort_1_to_10": rpe / 10 if rpe else None,
        **{k: v for k, v in summary.items() if k in _ACTIVITY_KEEP},
    }

    # Zone times and fastest splits only exist in the search response
    if start_local:
        day = start_local[:10]
        matches = client.list_activities(
            start_date=day, end_date=day, limit=_PAGE_SIZE
        ) or []
        found = next((a for a in matches if a.get("activityId") == activity_id), {})
        zones = {
            f"z{i}": round(found[f"hrTimeInZone_{i}"])
            for i in range(1, 6)
            if found.get(f"hrTimeInZone_{i}") is not None
        }
        splits = {
            label: round(found[key])
            for key, label in _FASTEST_SPLITS.items()
            if found.get(key)
        }
        result["hr_zone_seconds"] = zones or None
        result["fastest_splits_s"] = splits or None

    segments = [
        {
            "type": s.get("splitType"),
            "count": s.get("noOfSplits"),
            "distance_m": s.get("distance"),
            "duration_s": s.get("duration"),
            "pace": _pace(s.get("averageSpeed")),
            "avg_hr": s.get("averageHR"),
            "max_hr": s.get("maxHR"),
        }
        for s in data.get("splitSummaries") or []
    ]
    result["segments"] = _table(segments) if segments else None
    result["weather"] = _weather(
        summary.get("startLatitude"), summary.get("startLongitude"), start_local
    )
    return _dump(_compact(result))


@mcp.tool()
def get_activity_laps(activity_id: int) -> str:
    """Get lap-by-lap data for an activity as a table, read from the watch recording.

    Essential for analysing intervals, tempo runs and pacing. Laps follow the watch
    settings: automatic (often every 1 km), manual, or one per workout step, in which
    case intensity marks warmup, active, rest and cooldown laps.
    Distances are metres, times are seconds (excluding pauses), pace is min/km,
    cadence is steps per minute for runs. Activities typed in by hand have no laps.
    Elevation per lap is left out because the raw watch values are unreliable."""
    try:
        laps = read_laps(get_client().download_activity(activity_id))
    except LapsUnavailable as e:
        return _dump({"note": f"Laps unavailable: {e}"})
    except httpx.HTTPStatusError as e:
        if e.response.status_code != 404:
            raise
        return _dump({"note": "Laps unavailable: Garmin has no recording for this activity."})

    def row(number: int, lap: dict) -> dict:
        cadence = lap.get("avg_running_cadence")
        if cadence is not None:
            # FIT counts strides (one leg); double it to get steps per minute
            cadence = round((cadence + (lap.get("avg_fractional_cadence") or 0)) * 2)
        distance, seconds = lap.get("total_distance"), lap.get("total_timer_time")
        return {
            "lap": number,
            "intensity": lap.get("intensity"),
            "distance_m": round(distance) if distance is not None else None,
            "time_s": seconds,
            "pace": _pace(distance / seconds) if distance and seconds else None,
            "avg_hr": lap.get("avg_heart_rate"),
            "max_hr": lap.get("max_heart_rate"),
            "cadence": cadence if cadence is not None else lap.get("avg_cadence"),
        }

    return _dump(_table([row(i, lap) for i, lap in enumerate(laps, 1)]))


@mcp.tool()
def get_sleep(start_date: Optional[str] = None, end_date: Optional[str] = None) -> str:
    """Get nightly sleep as a table: hours asleep, deep/light/REM/awake hours, sleep
    score (0-100), average heart rate and average stress during sleep.

    Dates are inclusive YYYY-MM-DD, and each night is listed under the morning it
    ended. Defaults to the last 7 days; max 31 days per call. Nights when the watch was
    not worn are missing: do not treat them as nights without sleep."""
    start, end = _date_range(start_date, end_date, 7, 31)

    def hours(seconds):
        return round(seconds / 3600, 1) if seconds is not None else None

    rows = [
        {
            "date": n.get("calendarDate"),
            "sleep_h": hours(n.get("sleepTimeSeconds")),
            "deep_h": hours(n.get("deepSleepSeconds")),
            "light_h": hours(n.get("lightSleepSeconds")),
            "rem_h": hours(n.get("remSleepSeconds")),
            "awake_h": hours(n.get("awakeSleepSeconds")),
            "score": ((n.get("sleepScores") or {}).get("overall") or {}).get("value"),
            "avg_hr": n.get("avgHeartRate"),
            "avg_stress": n.get("avgSleepStress"),
        }
        for n in get_client().get_sleep(start, end) or []
        if n.get("sleepTimeSeconds")
    ]
    return _daily_result(rows, start, end, "sleep")


@mcp.tool()
def get_hrv(start_date: Optional[str] = None, end_date: Optional[str] = None) -> str:
    """Get overnight heart rate variability (ms) as a table: last night's average, 7-day
    average, the athlete's balanced baseline range, and Garmin's HRV status.

    Compare the 7-day average with the baseline range rather than reading much into one
    night. Dates are inclusive YYYY-MM-DD. Defaults to the last 14 days; max 31 days
    per call. Many watches do not record HRV."""
    start, end = _date_range(start_date, end_date, 14, 31)
    data = get_client().get_hrv(start, end) or {}
    rows = [
        {
            "date": h.get("calendarDate"),
            "night_avg": h.get("lastNightAvg"),
            "week_avg": h.get("weeklyAvg"),
            "baseline_low": (h.get("baseline") or {}).get("balancedLow"),
            "baseline_high": (h.get("baseline") or {}).get("balancedUpper"),
            "status": h.get("status"),
        }
        for h in data.get("hrvSummaries") or []
    ]
    return _daily_result(rows, start, end, "HRV")


@mcp.tool()
def get_daily_summary(
    start_date: Optional[str] = None, end_date: Optional[str] = None
) -> str:
    """Get daily wellness data as a table: resting heart rate, average stress (0-100),
    Body Battery (Garmin's 0-100 energy estimate: day's high and low, amount charged
    and drained), steps, and active calories. typical_for_athlete holds the median over
    the period: judge single days against it, not against the best days.

    Resting heart rate within about 5 bpm of typical is normal day-to-day variation, not
    a warning sign. Well above typical for several days can mean fatigue or illness. Today's values are partial, and days the watch was not worn are
    missing. Dates are inclusive YYYY-MM-DD.
    Defaults to the last 14 days; max 31 days per call."""
    start, end = _date_range(start_date, end_date, 14, 31)
    data = get_client().get_daily_summaries(start, end) or {}

    def row(d: dict) -> dict:
        battery = d.get("bodyBattery") or {}
        steps = (d.get("movement") or {}).get("steps") or {}
        stress = (d.get("stress") or {}).get("avgLevel")
        return {
            "date": d.get("calendarDate"),
            "resting_hr": (d.get("heartRate") or {}).get("restingValue"),
            "avg_stress": stress if stress is not None and stress >= 0 else None,
            "battery_high": battery.get("maxValue"),
            "battery_low": battery.get("minValue"),
            "battery_charged": battery.get("chargedValue"),
            "battery_drained": battery.get("drainedValue"),
            "steps": steps.get("value"),
            "active_kcal": (d.get("calories") or {}).get("burnedActive"),
        }

    # Skip days the watch was not worn: they only hold placeholder values
    rows = [
        r for r in map(row, data.get("data") or [])
        if any(r[k] is not None for k in ("resting_hr", "avg_stress", "battery_high"))
    ]
    return _daily_result(
        rows, start, end, "daily wellness data",
        typical=("resting_hr", "avg_stress", "battery_high"),
    )


@mcp.tool()
def get_vo2max(
    start_date: Optional[str] = None, end_date: Optional[str] = None
) -> str:
    """Get Garmin's running VO2 max estimates as a table, for tracking fitness over time.

    Only days with a new estimate are listed. Dates are inclusive YYYY-MM-DD. Defaults
    to the last 90 days; max 365 days per call."""
    start, end = _date_range(start_date, end_date, 90, 365)
    rows = [
        {
            "date": m["generic"].get("calendarDate"),
            "vo2max": m["generic"].get("vo2MaxPreciseValue")
            or m["generic"].get("vo2MaxValue"),
        }
        for m in get_client().get_vo2max(start, end) or []
        if m.get("generic")
    ]
    return _daily_result(rows, start, end, "VO2 max estimates")


if __name__ == "__main__":
    mcp.run()
