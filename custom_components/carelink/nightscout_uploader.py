import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

import aiofiles
import httpx

from .api import UTC, redacted_exception, same_origin_request
from .const import NightscoutStatus
from .parser import (
    alarm_message,
    insulin_units,
    percentage,
    pump_model,
    valid_glucose_reading,
)

NS_USER_AGENT = "Home Assistant Carelink"
DEDUP_RETENTION_HOURS = 25
DEBUG = False

CARELINK_TREND_TO_NIGHTSCOUT_DIRECTION = {
    "NONE": "Flat",
    "FLAT": "Flat",
    "UP": "SingleUp",
    "UP_DOUBLE": "DoubleUp",
    "UP_TRIPLE": "TripleUp",
    "DOWN": "SingleDown",
    "DOWN_DOUBLE": "DoubleDown",
    "DOWN_TRIPLE": "TripleDown",
}

_LOGGER = logging.getLogger(__name__)


def printdbg(msg):
    """Debug logger/print function"""
    _LOGGER.debug("Nightscout API: %s", msg)

    if DEBUG:
        print(msg)


def _api_url(host, endpoint):
    """Append the endpoint before HTTPX normalizes the complete request path."""
    return f"{host.rstrip('/')}/api/v1/{endpoint}"


def nightscout_needs_confirmation(config):
    """Do not silently change a destination validated with an older client."""
    url = config.get("nightscout_url")
    if not url or not config.get("nightscout_api"):
        return False
    try:
        current = httpx.URL(_api_url(url, "devicestatus.json"))
        previous = httpx.URL(_api_url(url.lower(), "devicestatus.json"))
    except httpx.InvalidURL:
        return True
    return current != previous and config.get("nightscout_path_confirmed") is not True


@dataclass
class _UploadSummary:
    """Track only outcomes for this call, including partial batches."""

    accepted: set[str] = field(default_factory=set)
    failed: bool = False

    @property
    def status(self) -> NightscoutStatus:
        if self.failed:
            if self.accepted:
                return NightscoutStatus.PARTIAL_FAILURE
            return NightscoutStatus.FAILURE
        if self.accepted - {"devicestatus"}:
            return NightscoutStatus.SUCCESS
        return NightscoutStatus.NO_NEW_RECORDS


@dataclass(frozen=True)
class _Notification:
    """Keep local deduplication keys separate from the outgoing note."""

    payload: dict
    fingerprint: str
    previous: str
    renamed: bool


def _alarm_identity(code, message):
    """Keep decimals distinct from integers, ignoring trailing fractional zeros."""
    if type(code) in (int, float, str):
        text = str(code).strip()
        if isinstance(code, float):
            # A JSON number such as 0.000001 can arrive in exponent notation.
            text = format(Decimal(text), "f")
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
            whole, point, fraction = text.partition(".")
            digits = whole.lstrip("0") or "0"
            if point or isinstance(code, float):
                return f"decimal:{digits}.{fraction.rstrip('0')}"
            return f"integer:{digits}"
    return "message:" + message


class NightscoutUploader:
    """Nightscout Uploader library"""

    def __init__(
        self,
        nightscout_url,
        nightscout_secret,
        config_path=None,
        entry_id=None,
        *,
        redirect_allowed=None,
    ):

        # Nightscout info
        self.redirect_allowed = redirect_allowed
        self.__nightscout_url = nightscout_url
        self.__hashedSecret = hashlib.sha512(
            nightscout_secret.encode("utf-8")
        ).hexdigest()
        self.__is_reachable = False

        self._async_client = None
        self.__common_headers = {
            # Common browser headers
            "API-SECRET": self.__hashedSecret,
            "Content-Type": "application/json",
            "User-Agent": NS_USER_AGENT,
            "Accept": "application/json",
        }

        # Deduplication state
        if config_path and entry_id:
            self._dedup_file_path = os.path.join(
                config_path, f"carelink_ns_dedup_{entry_id}.json"
            )
        elif config_path or entry_id:
            _LOGGER.warning(
                "Deduplication disabled: both config_path and entry_id are required, "
                "got config_path=%s, entry_id=%s",
                config_path,
                entry_id,
            )
            self._dedup_file_path = None
        else:
            self._dedup_file_path = None
        self._seen_fingerprints: dict[str, str] = {}
        self._dedup_loaded = False

    async def async_client(self):
        """Return the httpx client."""
        if not self._async_client:
            self._async_client = await asyncio.to_thread(httpx.AsyncClient)

        return self._async_client

    async def close(self):
        """Close the HTTP client."""
        if self._async_client:
            await self._async_client.aclose()
            self._async_client = None

    @staticmethod
    def _compute_fingerprint(entry, data_type, *, alarm_identity=None):
        """Compute a SHA-256 fingerprint for deduplication.

        Returns None for data types that should always be uploaded (devicestatus).
        """
        if data_type == "devicestatus":
            return None

        if alarm_identity is not None:
            key_fields = (
                "alarm",
                entry["created_at"],
                str(entry.get("glucose", "")),
                alarm_identity,
            )
        elif data_type == "treatments":
            key_fields = (
                str(entry.get("eventType", "")),
                str(entry.get("created_at", "")),
                str(entry.get("carbs", "")),
                str(entry.get("insulin", "")),
                str(entry.get("absolute", "")),
                str(entry.get("notes", "")),
                str(entry.get("glucose", "")),
            )
        elif data_type == "entries":
            key_fields = (
                str(entry.get("type", "")),
                str(entry.get("dateString", "")),
                str(entry.get("sgv", "")),
            )
        else:
            return None

        raw = "|".join(key_fields)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    async def _load_dedup_state(self):
        """Load dedup state from disk (once per uploader lifetime)."""
        if self._dedup_loaded or not self._dedup_file_path:
            return
        try:
            async with aiofiles.open(self._dedup_file_path, mode="r") as f:
                self._seen_fingerprints = json.loads(await f.read())
        except FileNotFoundError:
            self._seen_fingerprints = {}
        except (json.JSONDecodeError, OSError) as error:
            _LOGGER.warning(
                "Failed to load dedup state, starting fresh",
                exc_info=redacted_exception(error),
            )
            self._seen_fingerprints = {}
        self._dedup_loaded = True

    async def _save_dedup_state(self):
        """Persist dedup state to disk atomically."""
        if not self._dedup_file_path:
            return
        tmp_path = self._dedup_file_path + ".tmp"
        try:
            async with aiofiles.open(tmp_path, mode="w") as f:
                await f.write(json.dumps(self._seen_fingerprints))
            os.replace(tmp_path, self._dedup_file_path)
        except OSError as error:
            _LOGGER.warning(
                "Failed to save dedup state", exc_info=redacted_exception(error)
            )

    def _purge_old_fingerprints(self):
        """Remove fingerprints older than DEDUP_RETENTION_HOURS."""
        cutoff = datetime.now(UTC) - timedelta(hours=DEDUP_RETENTION_HOURS)
        self._seen_fingerprints = {
            fp: ts
            for fp, ts in self._seen_fingerprints.items()
            if datetime.fromisoformat(ts) > cutoff
        }

    async def fetch_async(self, url, headers, params=None):
        """Perform an async get request."""
        return await same_origin_request(
            await self.async_client(),
            "GET",
            url,
            headers,
            params,
            redirect_allowed=self.redirect_allowed,
        )

    async def post_async(self, url, headers, data=None, params=None):
        """Perform an async post request."""
        return await same_origin_request(
            await self.async_client(),
            "POST",
            url,
            headers,
            params,
            redirect_allowed=self.redirect_allowed,
            content=data,
        )

    @staticmethod
    def _values_by_timestamp(markers, field):
        """Keep the last value for each timestamp in first-seen order."""
        result = {}
        for marker in markers:
            if "timestamp" not in marker or not marker["data"]:
                continue
            values = marker["data"]["dataValues"]
            if values and field in values:
                result[marker["timestamp"]] = values[field]
        return result

    def __traverse(self, value, key=None):
        if isinstance(value, dict):
            for k, v in value.items():
                yield from self.__traverse(v, k)
        else:
            yield key, value

    def _matching(self, records, key, value):
        """CareLink may put the matching field inside a nested dictionary."""
        return [record for record in records if (key, value) in self.__traverse(record)]

    def _insulin_markers(self, markers, activation):
        insulin = self._matching(markers, "type", "INSULIN")
        return self._matching(insulin, "activationType", activation)

    def __getDataStringFromIso(self, time, tz):
        dt = datetime.fromisoformat(time.replace(".000-00:00", ""))
        dt = dt.replace(tzinfo=tz)
        dt = dt.astimezone(tz)
        timestamp = dt.timestamp()
        date = int(timestamp * 1000)
        date_string = dt.isoformat()
        return date, date_string

    @staticmethod
    def __getTimestampFromIso(value, default_tz=UTC):
        # Python 3.9 and 3.10 need a numeric UTC offset.
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(UTC)

    @staticmethod
    def _convert_batch(summary, category, convert, *args):
        """Keep malformed CareLink data from blocking subsequent categories."""
        try:
            return convert(*args)
        except Exception as error:
            summary.failed = True
            _LOGGER.debug(
                "Nightscout API: %s conversion failed",
                category,
                exc_info=redacted_exception(error),
            )
            return []

    async def _upload_batch(
        self, summary: _UploadSummary, category, endpoint, convert, *args
    ):
        entries = self._convert_batch(summary, category, convert, *args)
        if await self.__set_data(
            self.__nightscout_url, entries, endpoint, summary=summary
        ):
            printdbg(f"sending {category} was ok")

    async def __set_data(
        self, host, data, data_type, *, summary: _UploadSummary | None = None
    ):
        printdbg("__set_data()")
        if len(data) == 0:
            return False
        success = True
        url = _api_url(host, data_type)
        skipped = 0
        uploaded = 0
        try:
            for item in data:
                if isinstance(item, _Notification):
                    entry, fingerprint = item.payload, item.fingerprint
                else:
                    entry = item
                    fingerprint = self._compute_fingerprint(entry, data_type)
                if fingerprint and fingerprint in self._seen_fingerprints:
                    skipped += 1
                    continue

                response = await self.post_async(
                    url, headers=self.__common_headers, data=json.dumps(entry)
                )
                if not response.status_code == 200:
                    raise ValueError(
                        "__set_data() session response is not OK "
                        + str(response.status_code)
                    )

                uploaded += 1
                if fingerprint:
                    self._seen_fingerprints[fingerprint] = datetime.now(UTC).isoformat()
        except httpx.TimeoutException as error:
            printdbg(f"__set_data() failed: request timeout - {type(error).__name__}")
            success = False
        except httpx.RequestError as error:
            printdbg(f"__set_data() failed: network error - {type(error).__name__}")
            success = False
        except ValueError as error:
            printdbg(f"__set_data() failed: {type(error).__name__}")
            success = False
        except Exception as error:
            _LOGGER.warning(
                "Nightscout batch failed", exc_info=redacted_exception(error)
            )
            success = False

        if summary is not None:
            if not success:
                summary.failed = True
            if uploaded:
                summary.accepted.add(data_type)
        printdbg(f"__set_data() {data_type}: uploaded={uploaded}, skipped={skipped}")
        return success

    def _previous_note(self, code):
        """Reproduce only the pre-upgrade cache key. Never send this label."""
        if type(code) not in (int, float, str):
            return "Unknown"
        try:
            return self.__getNote(alarm_message(int(code), unknown="Unknown"))
        except (ValueError, OverflowError):
            return self.__getNote(str(code)) if code else "Unknown"

    def _notification_entries(self, history, tz, kind):
        notifications = self._matching(
            history.get("clearedNotifications", []), "type", kind
        )
        result = []
        for msg in notifications:
            date, date_string = self.__getDataStringFromIso(msg["dateTime"], tz)
            code = msg.get("faultId")
            message_id = alarm_message(code, unknown="Unknown")

            entry = {
                "timestamp": date,
                "enteredBy": NS_USER_AGENT,
                "created_at": date_string,
                "eventType": "Note",
            }
            info = msg.get("additionalInfo", {})
            if "sg" in info and int(info["sg"]) < 400:
                entry["glucoseType"] = "sensor"
                entry["glucose"] = float(info["sg"])
            entry["notes"] = self.__getNote(message_id)
            previous = self._previous_note(code)
            result.append(
                _Notification(
                    payload=entry,
                    fingerprint=self._compute_fingerprint(
                        entry,
                        "treatments",
                        alarm_identity=_alarm_identity(code, entry["notes"]),
                    ),
                    previous=self._compute_fingerprint(
                        dict(entry, notes=previous), "treatments"
                    ),
                    renamed=previous != entry["notes"],
                )
            )
        return result

    async def _upload_notifications(self, summary, history, timezone):
        batches = [
            self._convert_batch(
                summary, kind, self._notification_entries, history, timezone, kind
            )
            for kind in ("ALARM", "MESSAGE", "ALERT")
        ]
        # A previous key can refer to either 105 or 105.5. Give the unchanged
        # note first claim across all three kinds, without renewing its age.
        notes = (note for batch in batches for note in batch)
        for note in sorted(notes, key=lambda n: n.renamed):
            saved = self._seen_fingerprints.pop(note.previous, None)
            if saved is not None:
                self._seen_fingerprints.setdefault(note.fingerprint, saved)
        for batch in batches:
            await self.__set_data(
                self.__nightscout_url, batch, "treatments", summary=summary
            )

    def __getNote(self, msg):
        return msg.replace("BC_SID_", "").replace("BC_MESSAGE_", "")

    def _basal_entries(self, markers, tz):
        result = []
        for basal in self._matching(markers, "type", "AUTO_BASAL_DELIVERY"):
            _, date_string = self.__getDataStringFromIso(basal["timestamp"], tz)
            # CareLink reports the units delivered in one 5-minute auto basal step;
            # Nightscout and its clients expect a rate in U/h.
            rate = round(float(basal["data"]["dataValues"]["bolusAmount"]) * 12, 3)
            result.append(
                {
                    "enteredBy": NS_USER_AGENT,
                    "eventType": "Temp Basal",
                    "duration": 5,
                    "absolute": rate,
                    "rate": rate,
                    "created_at": date_string,
                }
            )
        return result

    def _auto_bolus_entries(self, markers, tz):
        result = []
        for corr in self._insulin_markers(markers, "AUTOCORRECTION"):
            date, date_string = self.__getDataStringFromIso(corr["timestamp"], tz)
            result.append(
                {
                    "device": NS_USER_AGENT,
                    "timestamp": date,
                    "enteredBy": NS_USER_AGENT,
                    "created_at": date_string,
                    "eventType": "Correction Bolus",
                    "insulin": corr["data"]["dataValues"]["deliveredFastAmount"],
                }
            )
        return result

    def _meal_entries(self, markers, tz):
        meals = self._matching(markers, "type", "MEAL")
        carbs = self._values_by_timestamp(meals, "amount")
        recommended = self._insulin_markers(markers, "RECOMMENDED")
        insulin = self._values_by_timestamp(recommended, "deliveredFastAmount")

        result = []
        for time, amount in insulin.items():
            if time not in carbs:
                continue
            date, date_string = self.__getDataStringFromIso(time, tz)
            result.append(
                {
                    "timestamp": date,
                    "enteredBy": NS_USER_AGENT,
                    "created_at": date_string,
                    "eventType": "Meal",
                    "glucoseType": "sensor",
                    "carbs": carbs[time],
                    "insulin": amount,
                }
            )
        return result

    def __ns_trend(self, present, past):
        if present["sg"] == 0 or past["sg"] == 0:
            return "null", "null"
        delta = present["sg"] - past["sg"]
        if delta == 0:
            trend = "Flat"
        elif delta < -30:
            trend = "TripleDown"
        elif delta < -15:
            trend = "DoubleDown"
        elif delta < -5:
            trend = "SingleDown"
        elif delta < 0:
            trend = "FortyFiveDown"
        elif delta > 30:
            trend = "TripleUp"
        elif delta > 15:
            trend = "DoubleUp"
        elif delta > 5:
            trend = "SingleUp"
        elif delta > 0:
            trend = "FortyFiveUp"
        else:
            trend = "NOT COMPUTABLE"
        return trend, delta

    def _device_status(self, rawdata, tz):
        model = pump_model(rawdata)
        if model is None:
            # Fail only this batch. Glucose and treatments are independent.
            raise ValueError("Missing or ambiguous pump model")

        pump = {}
        flags = {}
        message = rawdata.get("systemStatusMessage")
        if isinstance(message, str) and message.strip():
            flags["status"] = message
        suspended = rawdata.get("pumpSuspended")
        if isinstance(suspended, bool):
            flags["suspended"] = suspended
        if flags:
            pump["status"] = flags
        percent = percentage(rawdata.get("pumpBatteryLevelPercent"))
        if percent is not None:
            pump["battery"] = {"percent": percent}

        reservoir = insulin_units(rawdata.get("reservoirRemainingUnits"))
        if reservoir is not None:
            pump["reservoir"] = reservoir

        status = {"device": model, "pump": pump}
        active_insulin = rawdata.get("activeInsulin")
        if not isinstance(active_insulin, dict):
            active_insulin = {}
        iob_measured_at = self.__parseDeviceStatusTime(
            active_insulin.get("datetime"), tz
        )
        measured_at = (
            self.__parseDeviceStatusTime(
                rawdata.get("lastMedicalDeviceDataUpdateServerTime"), UTC
            )
            or self.__parseDeviceStatusTime(rawdata.get("lastConduitDateTime"), tz)
            or iob_measured_at
        )
        if measured_at is not None:
            status["created_at"] = measured_at.isoformat()

        amount = insulin_units(active_insulin.get("amount"))
        # A broken measurement time must not inherit the phone's timestamp.
        if (
            amount is None
            or measured_at is None
            or ("datetime" in active_insulin and iob_measured_at is None)
        ):
            if not pump:
                raise ValueError("Missing pump status")
            return [status]

        iob = {"bolusiob": amount}
        # Nightscout uses the device status time to determine IOB freshness.
        if iob_measured_at is not None and iob_measured_at < measured_at:
            earlier = {
                "device": model,
                "created_at": iob_measured_at.isoformat(),
                "pump": {"iob": iob},
            }
            return [status, earlier] if pump else [earlier]
        pump["iob"] = iob
        return [status]

    def __parseDeviceStatusTime(self, timestamp, tz):
        try:
            if type(timestamp) in (int, float) and timestamp > 0:
                return datetime.fromtimestamp(timestamp / 1000, tz=UTC)
            if isinstance(timestamp, str) and timestamp:
                return self.__getTimestampFromIso(timestamp, tz)
        except (ValueError, OverflowError, OSError):
            _LOGGER.warning("Invalid CareLink device status timestamp")
        return None

    def __getCarelinkTrendDirection(self, trend):
        if trend is None or not str(trend).strip():
            return "NOT COMPUTABLE"

        direction = CARELINK_TREND_TO_NIGHTSCOUT_DIRECTION.get(
            str(trend).strip().upper()
        )
        if direction is None:
            _LOGGER.warning(
                "Unsupported CareLink glucose trend, sending NOT COMPUTABLE"
            )
            return "NOT COMPUTABLE"
        return direction

    def _sg_entries(self, raw, tz, last_sg_trend=None):
        result = []
        ordered_sgs = sorted(
            (sg for sg in raw if valid_glucose_reading(sg)),
            key=lambda sg: self.__getTimestampFromIso(sg["timestamp"]),
        )
        latest_index = next(
            (
                index
                for index in reversed(range(len(ordered_sgs)))
                if float(ordered_sgs[index]["sg"]) > 0
            ),
            None,
        )

        for count, sg in enumerate(ordered_sgs):
            if count:
                trend, delta = self.__ns_trend(sg, ordered_sgs[count - 1])
            else:
                trend, delta = "null", "null"
            if count == latest_index:
                trend = self.__getCarelinkTrendDirection(last_sg_trend)
            date, date_string = self.__getDataStringFromIso(sg["timestamp"], tz)
            result.append(
                {
                    "device": NS_USER_AGENT,
                    "direction": trend,
                    "delta": delta,
                    "type": "sgv",
                    "sgv": float(sg["sg"]),
                    "date": date,
                    "dateString": date_string,
                    "noise": 1,
                }
            )
        return result

    async def send_recent_data(self, recent_data, timezone) -> NightscoutStatus:
        """Upload each Nightscout category in order, then persist successful uploads."""
        await self._load_dedup_state()
        self._purge_old_fingerprints()

        summary = _UploadSummary()
        await self._upload_batch(
            summary,
            "device status",
            "devicestatus",
            self._device_status,
            recent_data,
            timezone,
        )

        sgs = recent_data.get("sgs")
        if sgs is not None:
            await self._upload_batch(
                summary,
                "SGS entries",
                "entries",
                self._sg_entries,
                sgs,
                timezone,
                recent_data.get("lastSGTrend"),
            )

        markers = recent_data.get("markers")
        if markers is not None:
            for name, convert in (
                ("basal", self._basal_entries),
                ("meal bolus", self._meal_entries),
                ("auto bolus", self._auto_bolus_entries),
            ):
                await self._upload_batch(
                    summary, name, "treatments", convert, markers, timezone
                )

        history = recent_data.get("notificationHistory")
        if history is not None:
            await self._upload_notifications(summary, history, timezone)

        await self._save_dedup_state()
        return summary.status

    async def __test_server_connection(self):
        url = _api_url(self.__nightscout_url, "devicestatus.json")
        response = await self.fetch_async(url, headers=self.__common_headers, params={})
        if response.status_code == 200:
            self.__is_reachable = True

    # verify connection
    async def reachServer(self):
        """perform reach server check"""
        if not self.__is_reachable:
            await self.__test_server_connection()
        return self.__is_reachable

    def run_in_console(self, data):
        """If running this module directly"""
        print("Sending...")
        asyncio.run(self.reachServer())
        if self.__is_reachable:
            asyncio.run(self.send_recent_data(data))


if __name__ == "__main__":
    test_data = {
        # fill me
    }
    parser = argparse.ArgumentParser(
        description="Simulate upload process to Nightscout with testdata"
    )
    parser.add_argument("-u", "--url", dest="url", help="Nightscout URL")
    parser.add_argument("-s", "--secret", dest="secret", help="Nightscout API Secret")

    args = parser.parse_args()

    if args.url is None:
        raise ValueError("URL is required")

    if args.secret is None:
        raise ValueError("Secret is required")

    TESTAPI = NightscoutUploader(nightscout_url=args.url, nightscout_secret=args.secret)

    TESTAPI.run_in_console(test_data)
