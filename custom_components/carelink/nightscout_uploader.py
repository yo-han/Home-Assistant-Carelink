import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
from datetime import datetime, timedelta

import aiofiles
import httpx

from .api import UTC, redacted_exception
from .const import (
    CARELINK_CODE_MAP,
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


class NightscoutUploader:
    """Nightscout Uploader library"""

    def __init__(
        self, nightscout_url, nightscout_secret, config_path=None, entry_id=None
    ):

        # Nightscout info
        self.__nightscout_url = nightscout_url.lower().rstrip("/")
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
    def _compute_fingerprint(entry, data_type):
        """Compute a SHA-256 fingerprint for deduplication.

        Returns None for data types that should always be uploaded (devicestatus).
        """
        if data_type == "devicestatus":
            return None

        if data_type == "treatments":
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
            _LOGGER.warning("Failed to load dedup state, starting fresh: %s", error)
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
            _LOGGER.warning("Failed to save dedup state: %s", error)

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
        client = await self.async_client()
        response = await client.get(
            url,
            headers=headers,
            params=params,
            follow_redirects=True,
            timeout=30,
        )
        return response

    async def post_async(self, url, headers, data=None, params=None):
        """Perform an async post request."""
        client = await self.async_client()
        response = await client.post(
            url,
            headers=headers,
            params=params,
            data=data,
            follow_redirects=True,
            timeout=30,
        )
        return response

    def __get_carbs(self, input_insulin, input_meal):
        result = {}
        for marker in input_insulin:
            for entry in marker.items():
                for meal in input_meal:
                    if entry[0] in meal:
                        result[entry[0]] = {"insulin": entry[1], "carb": meal[entry[0]]}
        return result

    def __get_dict_values(self, input, key, value):
        result = []
        for marker in input:
            markerDict = {}
            if (
                key in marker
                and marker["data"]
                and marker["data"]["dataValues"]
                and value in marker["data"]["dataValues"]
            ):
                markerDict[marker[key]] = marker["data"]["dataValues"][value]
                result.append(markerDict)
        return result

    def __traverse(self, value, key=None):
        if isinstance(value, dict):
            for k, v in value.items():
                yield from self.__traverse(v, k)
        else:
            yield key, value

    def __get_treatments(self, input, key, value):
        result = []
        for marker in input:
            markerDict = {}
            isType = False
            for k, v in self.__traverse(marker):
                if key == k and v == value:
                    isType = True
                    break
            if isType:
                for entry in marker.items():
                    markerDict[entry[0]] = entry[1]
                result.append(markerDict)
        return result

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

    async def __setDeviceStatus(self, rawdata, tz):
        printdbg("__setDeviceStatus()")
        try:
            data = self.__getDeviceStatus(rawdata, tz)
        except Exception as error:
            _LOGGER.debug(
                "Nightscout API: __setDeviceStatus() failed",
                exc_info=redacted_exception(error),
            )
            data = []
        return await self.__set_data(self.__nightscout_url, data, "devicestatus")

    async def __setSGS(self, rawdata, tz, last_sg_trend=None):
        printdbg("__setSGS()")
        try:
            data = self.__getSGS(rawdata, tz, last_sg_trend)
        except Exception as error:
            _LOGGER.debug(
                "Nightscout API: __setSGS() failed", exc_info=redacted_exception(error)
            )
            data = []
        return await self.__set_data(self.__nightscout_url, data, "entries")

    async def __setBasal(self, rawdata, tz):
        printdbg("__setBasal()")
        try:
            data = self.__getBasal(rawdata, tz)
        except Exception as error:
            _LOGGER.debug(
                "Nightscout API: __setBasal() failed",
                exc_info=redacted_exception(error),
            )
            data = []
        return await self.__set_data(self.__nightscout_url, data, "treatments")

    async def __setBolus(self, rawdata, tz):
        printdbg("__setBolus()")
        try:
            data = self.__getBolus(rawdata, tz)
        except Exception as error:
            _LOGGER.debug(
                "Nightscout API: __setBolus() failed",
                exc_info=redacted_exception(error),
            )
            data = []
        return await self.__set_data(self.__nightscout_url, data, "treatments")

    async def __setAutoBolus(self, rawdata, tz):
        printdbg("__setAutoBolus()")
        try:
            data = self.__getAutoBolus(rawdata, tz)
        except Exception as error:
            _LOGGER.debug(
                "Nightscout API: __setAutoBolus() failed",
                exc_info=redacted_exception(error),
            )
            data = []
        return await self.__set_data(self.__nightscout_url, data, "treatments")

    async def __setAlarms(self, rawdata, tz):
        printdbg("__setAlarms()")
        try:
            data = self.__getAlarms(rawdata, tz)
        except Exception as error:
            _LOGGER.debug(
                "Nightscout API: __setAlarms() failed",
                exc_info=redacted_exception(error),
            )
            data = []
        return await self.__set_data(self.__nightscout_url, data, "treatments")

    async def __setMsgs(self, rawdata, tz):
        printdbg("__setMsgs()")
        try:
            data = self.__getMsgs(rawdata, tz)
        except Exception as error:
            _LOGGER.debug(
                "Nightscout API: __setMsgs() failed", exc_info=redacted_exception(error)
            )
            data = []
        return await self.__set_data(self.__nightscout_url, data, "treatments")

    async def __setAlerts(self, rawdata, tz):
        printdbg("__setAlerts()")
        try:
            data = self.__getAlerts(rawdata, tz)
        except Exception as error:
            _LOGGER.debug(
                "Nightscout API: __setAlerts() failed",
                exc_info=redacted_exception(error),
            )
            data = []
        return await self.__set_data(self.__nightscout_url, data, "treatments")

    async def __set_data(self, host, data, data_type):
        printdbg("__set_data()")
        if len(data) == 0:
            return False
        success = True
        url = f"{host}/api/v1/{data_type}"
        skipped = 0
        uploaded = 0
        try:
            for entry in data:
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
        printdbg(f"__set_data() {data_type}: uploaded={uploaded}, skipped={skipped}")
        return success

    def __getMsgs(self, rawdata, tz):
        msgs = self.__get_treatments(
            rawdata.get("clearedNotifications", []), "type", "MESSAGE"
        )
        return self.__getMsgEntries(msgs, tz)

    def __getAlarms(self, rawdata, tz):
        alarms = self.__get_treatments(
            rawdata.get("clearedNotifications", []), "type", "ALARM"
        )
        return self.__getMsgEntries(alarms, tz)

    def __getAlerts(self, rawdata, tz):
        alerts = self.__get_treatments(
            rawdata.get("clearedNotifications", []), "type", "ALERT"
        )
        return self.__getMsgEntries(alerts, tz)

    def __getMsgEntries(self, raw, tz):
        result = []
        for msg in raw:
            date, date_string = self.__getDataStringFromIso(msg["dateTime"], tz)
            # Handle both numeric and string faultId values (Simplera sensor uses strings)
            fault_id = msg.get("faultId")
            try:
                message_id = (
                    CARELINK_CODE_MAP.get(int(fault_id), "Unknown")
                    if fault_id is not None
                    else "Unknown"
                )
            except (ValueError, TypeError):
                message_id = str(fault_id) if fault_id else "Unknown"

            if (
                "additionalInfo" in msg
                and "sg" in msg["additionalInfo"]
                and int(msg["additionalInfo"]["sg"]) < 400
            ):
                result.append(
                    {
                        "timestamp": date,
                        "enteredBy": NS_USER_AGENT,
                        "created_at": date_string,
                        "eventType": "Note",
                        "glucoseType": "sensor",
                        "glucose": float(msg["additionalInfo"]["sg"]),
                        "notes": self.__getNote(message_id),
                    }
                )
            else:
                result.append(
                    {
                        "timestamp": date,
                        "enteredBy": NS_USER_AGENT,
                        "created_at": date_string,
                        "eventType": "Note",
                        "notes": self.__getNote(message_id),
                    }
                )
        return result

    def __getNote(self, msg):
        return msg.replace("BC_SID_", "").replace("BC_MESSAGE_", "")

    def __getBolus(self, raw, tz):
        meal = self.__get_treatments(raw, "type", "MEAL")
        meal_carbs = self.__get_dict_values(meal, "timestamp", "amount")
        insulin = self.__get_treatments(raw, "type", "INSULIN")
        recomm = self.__get_treatments(insulin, "activationType", "RECOMMENDED")
        recomm_insulin = self.__get_dict_values(
            recomm, "timestamp", "deliveredFastAmount"
        )
        bolus_carbs = self.__get_carbs(recomm_insulin, meal_carbs)
        return self.__getMealEntries(bolus_carbs, tz)

    def __getAutoBolus(self, raw, tz):
        insulin = self.__get_treatments(raw, "type", "INSULIN")
        autocorr = self.__get_treatments(insulin, "activationType", "AUTOCORRECTION")
        return self.__getAutoBolusEntries(autocorr, tz)

    def __getBasal(self, raw, tz):
        basal = self.__get_treatments(raw, "type", "AUTO_BASAL_DELIVERY")
        return self.__getBasalEntries(basal, tz)

    def __getSGS(self, raw, tz, last_sg_trend=None):
        sgs = self.__get_treatments(raw, "sensorState", "NO_ERROR_MESSAGE")
        return self.__getSGSEntries(sgs, tz, last_sg_trend)

    def __getBasalEntries(self, raw, tz):
        result = []
        for basal in raw:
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

    def __getAutoBolusEntries(self, raw, tz):
        result = []
        for corr in raw:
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

    def __getMealEntries(self, meals, tz):
        result = []
        for time, info in meals.items():
            date, date_string = self.__getDataStringFromIso(time, tz)
            result.append(
                {
                    "timestamp": date,
                    "enteredBy": NS_USER_AGENT,
                    "created_at": date_string,
                    "eventType": "Meal",
                    "glucoseType": "sensor",
                    "carbs": info["carb"],
                    "insulin": info["insulin"],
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

    def __getDeviceStatus(self, rawdata, tz):
        pump = {
            "battery": {
                "status": rawdata["conduitBatteryStatus"],
                "voltage": rawdata["conduitBatteryLevel"],
            },
            "status": {
                "status": rawdata["systemStatusMessage"],
                "suspended": rawdata["pumpSuspended"],
            },
        }
        reservoir = rawdata.get("reservoirRemainingUnits")
        if reservoir is not None:
            pump["reservoir"] = reservoir

        status = {
            "device": rawdata["medicalDeviceInformation"]["modelNumber"],
            "pump": pump,
        }
        active_insulin = rawdata.get("activeInsulin") or {}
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
        if measured_at is None:
            return [status]

        status["created_at"] = measured_at.isoformat()
        raw_amount = active_insulin.get("amount")
        if raw_amount is None:
            return [status]
        try:
            amount = float(raw_amount)
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("Invalid CareLink active insulin amount")
            return [status]
        if not math.isfinite(amount) or amount < 0:
            return [status]

        iob = {"bolusiob": amount}
        # Nightscout uses the device status time to determine IOB freshness.
        if iob_measured_at is not None and iob_measured_at < measured_at:
            return [
                status,
                {
                    "device": status["device"],
                    "created_at": iob_measured_at.isoformat(),
                    "pump": {"iob": iob},
                },
            ]
        pump["iob"] = iob
        return [status]

    def __parseDeviceStatusTime(self, timestamp, tz):
        try:
            if isinstance(timestamp, (int, float)) and timestamp > 0:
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
                "Unsupported CareLink glucose trend %r; sending NOT COMPUTABLE",
                trend,
            )
            return "NOT COMPUTABLE"
        return direction

    def __getSGSEntries(self, sgs, tz, last_sg_trend=None):
        result = []
        ordered_sgs = sorted(
            sgs,
            key=lambda sg: self.__getTimestampFromIso(sg["timestamp"]),
        )
        latest_sg = next(
            (sg for sg in reversed(ordered_sgs) if float(sg["sg"]) > 0),
            None,
        )

        for count, sg in enumerate(ordered_sgs):
            if count:
                trend, delta = self.__ns_trend(sg, ordered_sgs[count - 1])
            else:
                trend, delta = "null", "null"
            if sg is latest_sg:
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

    async def __slice_recent_data_for_transmission(self, recent_data, tz):
        # Sending device status
        response = await self.__setDeviceStatus(recent_data, tz)
        if response:
            printdbg("sending device status was ok")
        # Sending all SGS
        sgs = recent_data.get("sgs")
        if sgs is not None:
            response = await self.__setSGS(sgs, tz, recent_data.get("lastSGTrend"))
            if response:
                printdbg("sending SGS entries was ok")
        else:
            printdbg("No SGS data available, skipping upload")
        # Sending Basal, Bolus, Auto Bolus (markers block)
        markers = recent_data.get("markers")
        if markers is not None:
            response = await self.__setBasal(markers, tz)
            if response:
                printdbg("sending basal was ok")
            response = await self.__setBolus(markers, tz)
            if response:
                printdbg("sending meal bolus was ok")
            response = await self.__setAutoBolus(markers, tz)
            if response:
                printdbg("sending auto bolus was ok")
        else:
            printdbg("No markers data available, skipping basal/bolus upload")
        # Sending Notifications (notificationHistory block)
        notification_history = recent_data.get("notificationHistory")
        if notification_history is not None:
            response = await self.__setAlarms(notification_history, tz)
            if response:
                printdbg("sending alarm notifications was ok")
            response = await self.__setMsgs(notification_history, tz)
            if response:
                printdbg("sending message notifications was ok")
            response = await self.__setAlerts(notification_history, tz)
            if response:
                printdbg("sending alert notifications was ok")
        else:
            printdbg("No notification history available, skipping notifications upload")

    # Periodic upload to Nightscout
    async def send_recent_data(self, recent_data, timezone):
        printdbg("__send_recent_data()")
        await self._load_dedup_state()
        self._purge_old_fingerprints()
        await self.__slice_recent_data_for_transmission(recent_data, timezone)
        await self._save_dedup_state()

    async def __test_server_connection(self):
        url = f"{self.__nightscout_url}/api/v1/devicestatus.json"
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
