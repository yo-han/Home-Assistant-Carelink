"""Translate a CareLink patient response into Home Assistant sensor values."""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timedelta
from heapq import nlargest
from zoneinfo import ZoneInfo

from homeassistant.const import MAX_LENGTH_STATE_STATE
from homeassistant.util import dt as dt_util
from homeassistant.util.dt import DEFAULT_TIME_ZONE

from . import const
from .api import redacted_exception

_LOGGER = logging.getLogger(__name__)

# The NGP family also includes other pumps. See "Battery triggers" in README.md.
_MINIMED_780G_MODELS = (
    "MMT-1884",
    "MMT-1884XCF",
    "MMT-1884XCU",
    "MMT-1884XCY",
    "MMT-1885",
    "MMT-1885XCE",
    "MMT-1885XCF",
    "MMT-1885XCY",
    "MMT-1886",
    "MMT-1886XCE",
    "MMT-1886XCF",
    "MMT-1886XCY",
)

# Other types in CareLinkJavaClient's PumpBannerState.java (see PR #158).
# An unrecognised banner cannot confirm that exercise mode is off.
_OTHER_PUMP_BANNERS = {
    "DUAL_BOLUS",
    "SQUARE_BOLUS",
    "LOAD_RESERVOIR",
    "SUSPENDED_ON_LOW",
    "SUSPENDED_BEFORE_LOW",
    "DELIVERY_SUSPEND",
    "BG_REQUIRED",
    "PROCESSING_BG",
    "WAIT_TO_ENTER_BG",
    "TEMP_BASAL",
    "NO_DELIVERY",
    "CALIBRATION_REQUIRED",
}

_FIELDS = {
    const.SENSOR_KEY_SENSOR_DURATION_HOURS: "sensorDurationHours",
    const.SENSOR_KEY_SENSOR_DURATION_MINUTES: "sensorDurationMinutes",
    const.SENSOR_KEY_TIME_TO_NEXT_CALIB_HOURS: "timeToNextCalibHours",
    const.SENSOR_KEY_BELOW_HYPO_LIMIT: "belowHypoLimit",
    const.SENSOR_KEY_ABOVE_HYPER_LIMIT: "aboveHyperLimit",
    const.SENSOR_KEY_TIME_IN_RANGE: "timeInRange",
    const.SENSOR_KEY_MAX_AUTO_BASAL_RATE: "maxAutoBasalRate",
    const.SENSOR_KEY_SG_BELOW_LIMIT: "sgBelowLimit",
    const.PUMP_SUSPENDED: "pumpSuspended",
    const.BINARY_SENSOR_KEY_PUMP_COMM_STATE: "pumpCommunicationState",
    const.BINARY_SENSOR_KEY_SENSOR_COMM_STATE: "gstCommunicationState",
    const.BINARY_SENSOR_KEY_CONDUIT_IN_RANGE: "conduitInRange",
    const.BINARY_SENSOR_KEY_CONDUIT_PUMP_IN_RANGE: "conduitMedicalDeviceInRange",
    const.BINARY_SENSOR_KEY_CONDUIT_SENSOR_IN_RANGE: "conduitSensorInRange",
    const.DEVICE_PUMP_SERIAL: "conduitSerialNumber",
    const.SENSOR_KEY_APP_MODEL_TYPE: "appModelType",
}

_DEVICE_FIELDS = {
    const.SENSOR_KEY_MEDICAL_DEVICE_MANUFACTURER: "manufacturer",
    const.SENSOR_KEY_MEDICAL_DEVICE_HARDWARE_REVISION: "hardwareRevision",
    const.SENSOR_KEY_MEDICAL_DEVICE_FIRMWARE_REVISION: "firmwareRevision",
    const.SENSOR_KEY_MEDICAL_DEVICE_SYSTEM_ID: "systemId",
}

_MARKERS = {
    "MEAL": (
        const.SENSOR_KEY_LAST_MEAL_MARKER,
        const.SENSOR_KEY_LAST_MEAL_MARKER_ATTRS,
    ),
    "INSULIN": (
        const.SENSOR_KEY_LAST_INSULIN_MARKER,
        const.SENSOR_KEY_LAST_INSULIN_MARKER_ATTRS,
    ),
    "AUTO_BASAL_DELIVERY": (
        const.SENSOR_KEY_LAST_AUTO_BASAL_DELIVERY_MARKER,
        const.SENSOR_KEY_LAST_AUTO_BASAL_DELIVERY_MARKER_ATTRS,
    ),
    "AUTO_MODE_STATUS": (
        const.SENSOR_KEY_LAST_AUTO_MODE_STATUS_MARKER,
        const.SENSOR_KEY_LAST_AUTO_MODE_STATUS_MARKER_ATTRS,
    ),
    "LOW_GLUCOSE_SUSPENDED": (
        const.SENSOR_KEY_LAST_LOW_GLUCOSE_SUSPENDED_MARKER,
        const.SENSOR_KEY_LAST_LOW_GLUCOSE_SUSPENDED_MARKER_ATTRS,
    ),
}


def resolve_timezone(raw: dict) -> ZoneInfo:
    """Use the same timezone for CareLink sensors and Nightscout uploads."""
    try:
        name = const.MS_TIMEZONE_TO_IANA_MAP.get(
            raw.get("clientTimeZoneName"), DEFAULT_TIME_ZONE
        )
        return ZoneInfo(str(name))
    except Exception as error:
        _LOGGER.error(
            "Cannot set CareLink timezone", exc_info=redacted_exception(error)
        )
        return ZoneInfo("Europe/London")


def convert_date_to_isodate(date: str) -> datetime:
    """Read the CareLink wall time before applying the patient's timezone."""
    date_iso = re.sub(r"\.\d{3}Z$", "+00:00", date)
    return datetime.fromisoformat(date_iso).replace(tzinfo=None)


def valid_glucose_reading(reading: object) -> bool:
    """Require the sample's own status, numeric value and measurement time."""
    if (
        not isinstance(reading, dict)
        or reading.get("sensorState") != "NO_ERROR_MESSAGE"
    ):
        return False
    try:
        timestamp = reading.get("timestamp")
        # fromisoformat accepts a bare date and silently supplies midnight.
        if not isinstance(timestamp, str) or not re.match(
            r"^\d{4}-?\d{2}-?\d{2}[Tt ]\d{2}:?\d{2}", timestamp
        ):
            raise ValueError("Missing glucose measurement time")
        convert_date_to_isodate(timestamp)
        value = reading.get("sg")
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except (TypeError, ValueError, OverflowError) as error:
        _LOGGER.warning("Invalid CareLink sg data (%s)", type(error).__name__)
        return False


def latest_readings(sgs: list) -> list[dict]:
    """Select the two most recent valid readings, newest first."""
    try:
        return nlargest(
            2,
            (sg for sg in sgs if valid_glucose_reading(sg)),
            key=lambda sg: convert_date_to_isodate(sg["timestamp"]),
        )
    except Exception as error:
        _LOGGER.error(
            "CareLink sg data could not be tracked", exc_info=redacted_exception(error)
        )
        return []


def pump_model(raw: dict) -> str | None:
    """Accept either model field alone, or both when they agree exactly."""
    device = raw.get("medicalDeviceInformation", {})
    if not isinstance(device, dict):
        return None
    model = device.get("modelNumber", raw.get("pumpModelNumber"))
    if (
        not isinstance(model, str)
        or not model.strip()
        or not model.isprintable()
        or len(model) > MAX_LENGTH_STATE_STATE
        or raw.get("pumpModelNumber", model) != model
    ):
        return None
    return model


def percentage(value: object) -> int | float | None:
    """Keep real zeroes and reject status codes, booleans and malformed values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if 0 <= value <= 100 else None


def insulin_units(value: object) -> int | float | None:
    """Keep non-negative amounts, including zero and numeric strings."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        amount = float(value)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(amount) or amount < 0:
        return None
    return value if isinstance(value, int) else amount


def _battery_levels(raw: dict, model: str | None) -> dict[str, int | float | None]:
    """Omit unsupported sources. A known source with no reading keeps its key."""
    levels = {
        const.SENSOR_KEY_PUMP_BATTERY_LEVEL: percentage(
            raw.get("pumpBatteryLevelPercent")
        )
    }
    if raw.get("medicalDeviceFamily") != "NGP" or model not in _MINIMED_780G_MODELS:
        return levels
    levels[const.SENSOR_KEY_CONDUIT_BATTERY_LEVEL] = percentage(
        raw.get("conduitBatteryLevel")
    )
    cgm = raw.get("cgmInfo")
    if isinstance(cgm, dict) and cgm.get("sensorType") == "DURABLE":
        levels[const.SENSOR_KEY_SENSOR_BATTERY_LEVEL] = percentage(
            raw.get("gstBatteryLevel")
        )
    return levels


def get_temp_target(
    banners: object, reported: datetime | None, now_utc: datetime
) -> tuple[bool | None, int | None]:
    """Read the current pump banner, adapted from @ultrasecreth's PR #158."""
    if not isinstance(banners, list) or reported is None:
        return None, None
    # CareLink wall times can be ambiguous or nonexistent during a clock change.
    if reported.replace(fold=0).utcoffset() != reported.replace(fold=1).utcoffset():
        return None, None
    age = now_utc - reported
    if age < timedelta(0):
        return None, None

    complete = True
    for banner in banners:
        kind = banner.get("type") if isinstance(banner, dict) else None
        if kind != "TEMP_TARGET":
            if not isinstance(kind, str) or kind not in _OTHER_PUMP_BANNERS:
                complete = False
            continue
        minutes = banner.get("timeRemaining")
        if type(minutes) is not int or minutes < 0:
            return True, None
        # A cached banner cannot extend the target or confirm its cancellation.
        remaining = minutes - age // timedelta(minutes=1)
        if remaining <= 0:
            return None, None
        return True, remaining
    return (False if complete else None), None


def update_temp_target(data: dict, raw: dict) -> None:
    """Calculate the countdown from the original report at the current time."""
    data[const.TEMP_TARGET], data[const.TEMP_TARGET_REMAINING] = get_temp_target(
        raw.get("pumpBannerState"),
        data.get(const.SENSOR_KEY_UPDATE_TIMESTAMP),
        dt_util.utcnow(),
    )


def _mmol(mgdl: float) -> float:
    return round(mgdl * 0.0555, 2)


def _glucose(raw: dict, timezone: ZoneInfo) -> dict:
    average = raw.get("averageSG")
    data = {
        const.SENSOR_KEY_AVG_GLUCOSE_MGDL: average,
        const.SENSOR_KEY_AVG_GLUCOSE_MMOL: _mmol(average)
        if average is not None
        else None,
    }
    readings = latest_readings(raw.get("sgs", []))
    if readings:
        current = readings[0]
        data[const.SENSOR_KEY_LASTSG_TREND] = raw.get("lastSGTrend")
        data[const.SENSOR_KEY_LASTSG_TIMESTAMP] = convert_date_to_isodate(
            current["timestamp"]
        ).replace(tzinfo=timezone)
        data[const.SENSOR_KEY_LASTSG_MMOL] = _mmol(current["sg"])
        data[const.SENSOR_KEY_LASTSG_MGDL] = current["sg"]
        if len(readings) == 2:
            data[const.SENSOR_KEY_SG_DELTA] = float(current["sg"]) - float(
                readings[1]["sg"]
            )
    return data


def _active_insulin(insulin: dict | None, timezone: ZoneInfo) -> dict:
    if not isinstance(insulin, dict) or not insulin:
        return {
            const.SENSOR_KEY_ACTIVE_INSULIN: None,
            const.SENSOR_KEY_ACTIVE_INSULIN_ATTRS: {},
        }
    amount = insulin_units(insulin.get("amount"))
    if amount is None:
        return {}
    data = {const.SENSOR_KEY_ACTIVE_INSULIN: round(amount, 2)}
    if "datetime" in insulin:
        try:
            measured = convert_date_to_isodate(insulin["datetime"])
        except (TypeError, ValueError, OverflowError):
            return {}
        data[const.SENSOR_KEY_ACTIVE_INSULIN_ATTRS] = {
            "last_update": measured.replace(tzinfo=timezone)
        }
    return data


def _notification_active(last_alarm: dict, notifications: dict) -> bool | None:
    """Distinguish a confirmed active alarm from the sensor's legacy fallback."""
    try:
        cleared = notifications["clearedNotifications"]
        if not cleared:
            return False
        active = True
        for entry in sorted(
            cleared,
            key=lambda item: convert_date_to_isodate(item["dateTime"]),
            reverse=True,
        ):
            reference = entry["referenceGUID"]
            if last_alarm["GUID"] == reference:
                return False
            if not isinstance(reference, str) or not reference.strip():
                active = None
    except Exception as error:
        _LOGGER.error(
            "Cannot parse the active notification", exc_info=redacted_exception(error)
        )
        return None
    return active


def get_active_notification(last_alarm: dict, notifications: dict) -> dict | None:
    """Preserve the existing alarm fallback on incomplete histories."""
    return (
        last_alarm
        if _notification_active(last_alarm, notifications) is not False
        else None
    )


# Only decimal digits identify legacy codes. Numeric-looking strings with
# separators, a sign or an exponent are not descriptive Simplera messages.
_NUMERIC_ALARM = re.compile(r"[\d.,_+eE-]+")


def alarm_message(fault_id: object, *, unknown: str = "UNKNOWN") -> str:
    """Resolve a CareLink faultId without truncating decimal codes to legacy ints."""
    if type(fault_id) is int:
        return const.CARELINK_CODE_MAP.get(fault_id, unknown)
    # Even a float with no fractional part can represent a decimal Flex code.
    if not isinstance(fault_id, str):
        return unknown
    text = fault_id.strip()
    if text.isascii() and text.isdecimal():
        try:
            return const.CARELINK_CODE_MAP.get(int(text), unknown)
        except ValueError:  # Python limits conversion of very long digit strings.
            return unknown
    if not text or _NUMERIC_ALARM.fullmatch(text):
        return unknown
    return text


def _alarms(raw: dict, timezone: ZoneInfo) -> dict:
    data = {
        const.SENSOR_KEY_LAST_ALARM: None,
        const.SENSOR_KEY_LAST_ALARM_ATTRS: {},
        const.SENSOR_KEY_ACTIVE_NOTIFICATION: None,
        const.SENSOR_KEY_ACTIVE_NOTIFICATION_ATTRS: {},
    }
    alarm = raw.get("lastAlarm")
    if not alarm or "dateTime" not in alarm:
        return data

    local = convert_date_to_isodate(alarm["dateTime"])
    timestamp = local.replace(tzinfo=timezone)
    fault_id = alarm.get("faultId")
    attributes = {
        **alarm,
        "dateTime": local,
        "messageId": alarm_message(fault_id),
    }
    if type(fault_id) not in (int, float, str) or (
        isinstance(fault_id, float) and not math.isfinite(fault_id)
    ):
        attributes.pop("faultId", None)
    data[const.SENSOR_KEY_LAST_ALARM] = timestamp
    data[const.SENSOR_KEY_LAST_ALARM_ATTRS] = attributes
    history = raw.get("notificationHistory")
    active = _notification_active(attributes, history)
    # An empty history hides the legacy entity but cannot prove a clear.
    if isinstance(history, dict) and history.get("clearedNotifications"):
        data[const.NOTIFICATION_ACTIVE] = active
    if active is not False:
        data[const.SENSOR_KEY_ACTIVE_NOTIFICATION] = timestamp
        data[const.SENSOR_KEY_ACTIVE_NOTIFICATION_ATTRS] = attributes
    return data


def get_last_marker(marker_type: str, markers: list) -> dict | None:
    """Read the latest marker of one type without stripping fields from the response."""
    try:
        latest = max(
            (item for item in markers if item["type"] == marker_type),
            key=lambda item: convert_date_to_isodate(item["timestamp"]),
            default=None,
        )
        if latest is None:
            return None
        return {
            "DATETIME": convert_date_to_isodate(latest["timestamp"]),
            "ATTRS": {
                key: value
                for key, value in latest.items()
                if key not in {"version", "kind", "index", "views"}
            },
        }
    except KeyError:
        _LOGGER.debug("Incomplete CareLink marker of type '%s'", marker_type)
    except Exception as error:
        _LOGGER.error(
            "Cannot parse the marker with type '%s'",
            marker_type,
            exc_info=redacted_exception(error),
        )
    return None


def parse_data(raw: dict, timezone: ZoneInfo) -> dict:
    """Build the sensor snapshot without changing the source response."""
    data = {key: raw.get(field) for key, field in _FIELDS.items()}
    data[const.SENSOR_KEY_CLIENT_TIMEZONE] = raw.get(
        "clientTimeZoneName", DEFAULT_TIME_ZONE
    )
    data[const.DEVICE_PUMP_NAME] = (
        f"{raw.get('firstName', 'Name')} {raw.get('lastName', 'Unvailable')}"
    )
    device = raw.get("medicalDeviceInformation", {})
    if isinstance(device, dict):
        data.update({key: device.get(field) for key, field in _DEVICE_FIELDS.items()})
    model = pump_model(raw)
    data[const.DEVICE_PUMP_MODEL] = model
    data[const.SENSOR_KEY_MEDICAL_DEVICE_MODEL_NUMBER] = model
    data.update(_battery_levels(raw, model))
    data[const.SENSOR_KEY_RESERVOIR_LEVEL] = percentage(
        raw.get("reservoirLevelPercent")
    )
    data[const.SENSOR_KEY_RESERVOIR_AMOUNT] = insulin_units(raw.get("reservoirAmount"))
    data[const.SENSOR_KEY_RESERVOIR_REMAINING_UNITS] = insulin_units(
        raw.get("reservoirRemainingUnits")
    )

    if last_update := raw.get("lastConduitDateTime"):
        data[const.SENSOR_KEY_UPDATE_TIMESTAMP] = convert_date_to_isodate(
            last_update
        ).replace(tzinfo=timezone)
    update_temp_target(data, raw)
    therapy = raw.get("therapyAlgorithmState") or {}
    data[const.SENSOR_KEY_ACTIVE_BASAL_PATTERN] = therapy.get("autoModeShieldState")
    data.update(_glucose(raw, timezone))
    data.update(_active_insulin(raw.get("activeInsulin"), timezone))
    data.update(_alarms(raw, timezone))

    markers = raw.get("markers", [])
    for kind, (key, attrs_key) in _MARKERS.items():
        marker = get_last_marker(kind, markers)
        data[key] = marker["DATETIME"].replace(tzinfo=timezone) if marker else None
        if marker:
            data[attrs_key] = marker["ATTRS"]
    return data
