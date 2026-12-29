"""Identify CareLink features from one person's reports, without caching readings."""

from datetime import datetime, timedelta

from homeassistant.util import dt as dt_util

from . import const

FEATURE_SUPPORT = "feature_support"
RESET_STATUS = "reset_status"
SENSOR_ONLY = "sensor_only"

_PUMP_ONLY = (
    const.SENSOR_KEY_PUMP_BATTERY_LEVEL,
    const.BINARY_SENSOR_KEY_PUMP_COMM_STATE,
    const.BINARY_SENSOR_KEY_CONDUIT_PUMP_IN_RANGE,
    const.PUMP_SUSPENDED,
    const.TEMP_TARGET,
)
_FLAGS = (
    *(description.key for description in const.CONNECTIVITY_SENSORS),
    const.PUMP_SUSPENDED,
    const.TEMP_TARGET,
)
_OPTIONAL_BATTERIES = (
    const.SENSOR_KEY_CONDUIT_BATTERY_LEVEL,
    const.SENSOR_KEY_SENSOR_BATTERY_LEVEL,
)
BATTERIES = (const.SENSOR_KEY_PUMP_BATTERY_LEVEL, *_OPTIONAL_BATTERIES)


def _sensor_only(raw: dict) -> bool:
    """Guardian alone identifies a standalone sensor only without model conflicts."""
    device = raw.get("medicalDeviceInformation")
    return (
        raw.get("medicalDeviceFamily") == "GUARDIAN"
        and (
            device is None
            or (isinstance(device, dict) and device.get("modelNumber") in (None, ""))
        )
        and raw.get("pumpModelNumber") in (None, "")
    )


def sensor_type(raw: dict) -> str | None:
    cgm = raw.get("cgmInfo")
    kind = cgm.get("sensorType") if isinstance(cgm, dict) else None
    return kind if isinstance(kind, str) else None


def _device_combination(raw: dict, data: dict) -> dict[str, str] | None:
    """Distinguish a generic report from contradictory device evidence."""
    family = raw.get("medicalDeviceFamily")
    model = data[const.DEVICE_PUMP_MODEL]
    device = raw.get("medicalDeviceInformation", {})
    if not data.get(SENSOR_ONLY) and (
        family == "GUARDIAN"
        or not isinstance(device, dict)
        or (model is None and ("modelNumber" in device or "pumpModelNumber" in raw))
    ):
        return None
    fields = {"family": family, "model": model, "sensor": sensor_type(raw)}
    # A model alone identifies a pump. A report without either field cannot
    # establish a switch to or from a standalone sensor.
    if data.get(SENSOR_ONLY):
        fields["kind"] = "standalone"
    elif model is not None:
        fields["kind"] = "pump"
    return {k: v for k, v in fields.items() if isinstance(v, str) and v}


class FeatureTracker:
    """Keep positive evidence only for the current combination on this coordinator."""

    def __init__(self) -> None:
        self._source: dict[str, str] = {}
        self._ambiguous = False
        self._latest: datetime | None = None
        self._previous_device_update: datetime | None = None
        self._observed: set[str] = set()

    def _update_source(self, source: dict[str, str] | None) -> bool:
        """Only a confirmed switch can exclude a delayed alarm from the last device."""
        reset = self._ambiguous or source is None
        self._ambiguous = source is None
        if source is not None:
            if any(
                self._source.get(key, value) != value for key, value in source.items()
            ):
                self._previous_device_update = self._latest
                self._source.clear()
                reset = True
            # Keep identifying fields across partial reports for comparison only.
            self._source.update(source)
        if reset:
            self._observed.clear()
        return reset

    def observe(self, data: dict, raw: dict) -> None:
        """Publish support separately from missing, false or zero values."""
        # Apply this once, after any post-upload target recalculation.
        if _sensor_only(raw):
            data[SENSOR_ONLY] = True
            data.update(dict.fromkeys((*_PUMP_ONLY, const.TEMP_TARGET_REMAINING)))

        update = data.get(const.SENSOR_KEY_UPDATE_TIMESTAMP)
        now = dt_util.utcnow()
        if update is None or now - update >= const.DATA_STALE_AFTER:
            return  # Live entities are already unavailable.
        if update > now or (self._latest is not None and update < self._latest):
            # Native HA threshold and state triggers see the values directly.
            for key in (*_FLAGS, *BATTERIES, const.TEMP_TARGET_REMAINING):
                if key in data:
                    data[key] = None
            return

        if self._update_source(_device_combination(raw, data)):
            data[RESET_STATUS] = True
        self._latest = update

        observed = self._observed
        observed.update(key for key in _FLAGS if isinstance(data.get(key), bool))
        if data.get(const.SENSOR_KEY_PUMP_BATTERY_LEVEL) is not None:
            observed.add(const.SENSOR_KEY_PUMP_BATTERY_LEVEL)
        self._observe_alarm(data, now)
        data[f"{const.SENSOR_KEY_MEDICAL_DEVICE_MODEL_NUMBER}_attributes"] = {
            FEATURE_SUPPORT: self._support(data, raw)
        }

    def _observe_alarm(self, data: dict, now: datetime) -> None:
        alarm = data.get(const.SENSOR_KEY_LAST_ALARM)
        if (
            alarm
            and self._previous_device_update
            and alarm < self._previous_device_update
        ):
            # Keep historical timestamps visible without replaying a previous alarm.
            data.pop(const.NOTIFICATION_ACTIVE, None)
        elif alarm and timedelta(0) <= now - alarm < const.DATA_STALE_AFTER:
            self._observed.add(const.SENSOR_KEY_LAST_ALARM)
            guid = data[const.SENSOR_KEY_LAST_ALARM_ATTRS].get("GUID")
            if (
                isinstance(guid, str)
                and guid.strip()
                and data.get(const.NOTIFICATION_ACTIVE) is not None
            ):
                self._observed.add(const.SENSOR_KEY_ACTIVE_NOTIFICATION)

    def _support(self, data: dict, raw: dict) -> dict[str, str]:
        support = {
            key: "supported" if key in self._observed else "undetermined"
            for key in (
                *_FLAGS,
                const.SENSOR_KEY_PUMP_BATTERY_LEVEL,
                const.SENSOR_KEY_LAST_ALARM,
                const.SENSOR_KEY_ACTIVE_NOTIFICATION,
            )
        }
        # The parser keeps an empty key for a confirmed battery with no level.
        for key in _OPTIONAL_BATTERIES:
            support[key] = "supported" if key in data else "undetermined"
        if sensor_type(raw) == "DISPOSABLE":
            support[const.SENSOR_KEY_SENSOR_BATTERY_LEVEL] = "unsupported"
        if data.get(SENSOR_ONLY):
            support.update(dict.fromkeys(_PUMP_ONLY, "unsupported"))
        return support
