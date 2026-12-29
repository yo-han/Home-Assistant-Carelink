"""Tests for the Nightscout uploader."""

import json
import os
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import aiofiles
import httpx
import pytest

from custom_components.carelink.nightscout_uploader import (
    NightscoutUploader,
    nightscout_needs_confirmation,
)


def _marker(kind, timestamp, **values):
    return {"type": kind, "timestamp": timestamp, "data": {"dataValues": values}}


@pytest.fixture
def posted_entries(mock_nightscout_uploader):
    """Capture each Nightscout endpoint and JSON body in upload order."""
    entries = []

    async def capture(url, headers, data):
        entries.append((url, json.loads(data)))
        return httpx.Response(200)

    mock_nightscout_uploader.post_async = capture
    return entries


class TestNightscoutUploaderInit:
    """Tests for NightscoutUploader initialization."""

    def test_init(self, mock_nightscout_uploader):
        """Test NightscoutUploader initialization."""
        assert mock_nightscout_uploader is not None
        assert mock_nightscout_uploader._async_client is None

    @pytest.mark.parametrize(
        ("base_path", "expected_path", "pause"),
        [
            ("", "", False),
            ("/Family", "/Family", True),
            ("/family", "/family", False),
            ("/Prefix/GroupA", "/Prefix/GroupA", True),
            ("/group//.", "/group/", False),
            ("/Group//.", "/Group/", True),
            ("/group/%2F", "/group/%2F", True),
        ],
    )
    async def test_api_secret_on_connection_and_uploads(
        self, mock_recent_data, base_path, expected_path, pause
    ):
        """Nightscout 14.2+ accepts the lowercase SHA-512 hex digest of the UTF-8 secret."""
        url = f"HTTPS://EXAMPLE.invalid{base_path}/"
        assert (
            nightscout_needs_confirmation(
                {"nightscout_url": url, "nightscout_api": "example-nightscout-café"}
            )
            is pause
        )
        uploader = NightscoutUploader(url, "example-nightscout-café")
        expected = (
            "59bf70ea4ddfd7a1bbfea481489239be1f98630c176fbb934190b4093a944776"
            "7e9d7d055496e6830b4f6d2c4b99701ed0fbf7f663d922a8afbe5af72725f2df"
        )
        requests = []

        def capture(request):
            requests.append(request)
            return httpx.Response(200, json=[])

        data = {
            **mock_recent_data,
            "conduitBatteryStatus": "NORMAL",
            "systemStatusMessage": "NORMAL",
            "pumpSuspended": False,
            "markers": [
                _marker(
                    "AUTO_BASAL_DELIVERY",
                    mock_recent_data["lastConduitDateTime"],
                    bolusAmount="0.05",
                )
            ],
        }
        async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as client:
            uploader._async_client = client
            assert await uploader.reachServer()
            await uploader.send_recent_data(data, UTC)

        assert {(r.method, r.url.raw_path.decode("ascii")) for r in requests} == {
            ("GET", f"{expected_path}/api/v1/devicestatus.json"),
            ("POST", f"{expected_path}/api/v1/devicestatus"),
            ("POST", f"{expected_path}/api/v1/entries"),
            ("POST", f"{expected_path}/api/v1/treatments"),
        }
        for request in requests:
            assert request.url.host == "example.invalid"
            assert request.headers["API-SECRET"] == expected
            if request.method == "POST":
                assert request.headers["Content-Type"] == "application/json"
        assert requests[-1].content == (
            b'{"enteredBy": "Home Assistant Carelink", "eventType": "Temp Basal", '
            b'"duration": 5, "absolute": 0.6, "rate": 0.6, '
            b'"created_at": "2024-01-15T12:00:00+00:00"}'
        )


class TestNightscoutUploaderClient:
    """Tests for HTTP client management."""

    async def test_async_client_method(self, mock_nightscout_uploader):
        """Test async_client method creates client on first access."""
        client = await mock_nightscout_uploader.async_client()
        assert client is not None
        # Second access should return same client
        assert await mock_nightscout_uploader.async_client() is client

    async def test_close(self, mock_nightscout_uploader):
        """Test closing the HTTP client."""
        # Create client first
        _ = await mock_nightscout_uploader.async_client()
        assert mock_nightscout_uploader._async_client is not None

        # Close it
        await mock_nightscout_uploader.close()
        assert mock_nightscout_uploader._async_client is None

    async def test_close_when_not_initialized(self, mock_nightscout_uploader):
        """Test closing when client was never created."""
        await mock_nightscout_uploader.close()
        assert mock_nightscout_uploader._async_client is None


class TestNightscoutUploaderRequests:
    """Tests for HTTP request methods."""

    async def test_fetch_async(self, mock_nightscout_uploader):
        """Test fetch_async method."""
        mock_response = MagicMock()
        mock_response.status_code = 200

        mock_client = MagicMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_nightscout_uploader._async_client = mock_client

        response = await mock_nightscout_uploader.fetch_async(
            "https://test.com", headers={}
        )

        assert response.status_code == 200
        mock_client.get.assert_called_once()

    async def test_post_async(self, mock_nightscout_uploader):
        """Test post_async method."""
        mock_response = MagicMock()
        mock_response.status_code = 200

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=mock_response)
        mock_nightscout_uploader._async_client = mock_client

        response = await mock_nightscout_uploader.post_async(
            "https://test.com", headers={}, data="{}"
        )

        assert response.status_code == 200
        mock_client.post.assert_called_once()


class TestNightscoutUploaderServerConnection:
    """Tests for server connection testing."""

    async def test_reach_server_success(self, mock_nightscout_uploader):
        """Test successful server connection."""
        mock_response = MagicMock()
        mock_response.status_code = 200

        with patch.object(
            mock_nightscout_uploader, "fetch_async", new_callable=AsyncMock
        ) as mock_fetch:
            mock_fetch.return_value = mock_response

            result = await mock_nightscout_uploader.reachServer()

            assert result is True

    async def test_reach_server_failure(self, mock_nightscout_uploader):
        """Test failed server connection."""
        mock_response = MagicMock()
        mock_response.status_code = 401

        with patch.object(
            mock_nightscout_uploader, "fetch_async", new_callable=AsyncMock
        ) as mock_fetch:
            mock_fetch.return_value = mock_response

            result = await mock_nightscout_uploader.reachServer()

            assert result is False


class TestNightscoutDataTransformation:
    """Tests for data transformation methods."""

    @pytest.mark.parametrize(
        "state",
        [
            {},
            {"sensorState": None},
            {"sensorState": "UNKNOWN"},
            {"sensorState": "WARM_UP"},
        ],
    )
    async def test_glucose_uses_its_own_state(
        self, mock_nightscout_uploader, mock_recent_data, posted_entries, state
    ):
        """A different record's status cannot make a measurement eligible."""
        mock_recent_data.update(systemStatusMessage="OK", pumpSuspended=False)
        newest, older = mock_recent_data["sgs"]
        newest.pop("sensorState")
        newest.update(state, previous={"sensorState": "NO_ERROR_MESSAGE"})
        older["previous"] = {"sensorState": "UNKNOWN"}
        mock_recent_data["sgs"].append(None)
        readings = deepcopy(mock_recent_data["sgs"])
        result = await mock_nightscout_uploader.send_recent_data(mock_recent_data, UTC)
        assert result == "success"
        assert [
            (url, body) for url, body in posted_entries if url.endswith("/entries")
        ] == [
            (
                "https://nightscout.example.com/api/v1/entries",
                {
                    "device": "Home Assistant Carelink",
                    "type": "sgv",
                    "sgv": 118.0,
                    "direction": "Flat",
                    "delta": "null",
                    "date": 1705319700000,
                    "dateString": "2024-01-15T11:55:00+00:00",
                    "noise": 1,
                },
            )
        ]
        assert mock_recent_data["sgs"] == readings

        posted_entries.clear()
        newest["sensorState"] = "NO_ERROR_MESSAGE"
        result = await mock_nightscout_uploader.send_recent_data(mock_recent_data, UTC)
        assert result == "success"
        accepted = [body for url, body in posted_entries if url.endswith("/entries")]
        assert [row["sgv"] for row in accepted] == [newest["sg"]]

    @pytest.mark.parametrize(
        "banners", [[], [{"type": "TEMP_TARGET", "timeRemaining": 45}]]
    )
    async def test_send_recent_data_payloads_and_replay(
        self, mock_nightscout_uploader, mock_recent_data, posted_entries, banners
    ):
        """Check all eight upload categories and repeat the same CareLink response."""
        timestamp = "2024-01-15T12:00:00.000Z"
        data = {
            **mock_recent_data,
            "conduitBatteryStatus": "NORMAL",
            "systemStatusMessage": "NORMAL",
            "pumpSuspended": False,
            "pumpBannerState": banners,
            "activeInsulin": {"amount": 2.5, "datetime": timestamp},
            "lastSGTrend": "DOWN",
            "markers": [
                _marker(
                    "INSULIN",
                    timestamp,
                    activationType="AUTOCORRECTION",
                    deliveredFastAmount=0.3,
                ),
                _marker(
                    "INSULIN",
                    timestamp,
                    activationType="RECOMMENDED",
                    deliveredFastAmount=2.1,
                ),
                _marker("MEAL", timestamp, amount=32),
                _marker("AUTO_BASAL_DELIVERY", timestamp, bolusAmount="0.05"),
            ],
            "notificationHistory": {
                "clearedNotifications": [
                    {"type": "ALERT", "dateTime": timestamp, "faultId": "BC_SID_TEST"},
                    {
                        "type": "MESSAGE",
                        "dateTime": timestamp,
                        "faultId": "820",
                        "additionalInfo": {"sg": 400},
                    },
                    {
                        "type": "ALARM",
                        "dateTime": timestamp,
                        "faultId": 817,
                        "additionalInfo": {"sg": 120},
                    },
                ]
            },
        }
        original = deepcopy(data)
        await mock_nightscout_uploader.send_recent_data(data, UTC)
        assert data == original

        base = "https://nightscout.example.com/api/v1/"
        assert [url for url, _ in posted_entries] == [
            base + "devicestatus",
            base + "entries",
            base + "entries",
            *[base + "treatments"] * 6,
        ]
        device = "Home Assistant Carelink"
        created_at = "2024-01-15T12:00:00+00:00"
        treatment = {"enteredBy": device, "created_at": created_at}
        event = {**treatment, "timestamp": 1705320000000}
        note = {**event, "eventType": "Note"}
        sgv = {"device": device, "type": "sgv", "noise": 1}
        assert [body for _, body in posted_entries] == [
            {
                "device": "MMT-1780",
                "created_at": created_at,
                "pump": {
                    "battery": {"percent": 75},
                    "status": {"status": "NORMAL", "suspended": False},
                    "reservoir": 50,
                    "iob": {"bolusiob": 2.5},
                },
            },
            {
                **sgv,
                "sgv": 118.0,
                "direction": "null",
                "delta": "null",
                "date": 1705319700000,
                "dateString": "2024-01-15T11:55:00+00:00",
            },
            {
                **sgv,
                "sgv": 120.0,
                "direction": "SingleDown",
                "delta": 2,
                "date": 1705320000000,
                "dateString": created_at,
            },
            {
                **treatment,
                "eventType": "Temp Basal",
                "duration": 5,
                "absolute": 0.6,
                "rate": 0.6,
            },
            {
                **event,
                "eventType": "Meal",
                "glucoseType": "sensor",
                "carbs": 32,
                "insulin": 2.1,
            },
            {
                **event,
                "device": device,
                "eventType": "Correction Bolus",
                "insulin": 0.3,
            },
            {
                **note,
                "notes": "SG_APPROACH_HIGH_LIMIT_CHECK_BG",
                "glucoseType": "sensor",
                "glucose": 120.0,
            },
            {**note, "notes": "BASAL_STARTED"},
            {**note, "notes": "TEST"},
        ]

        device_status = posted_entries[0]
        posted_entries.clear()
        await mock_nightscout_uploader.send_recent_data(data, UTC)
        assert posted_entries == [device_status]

    async def test_meals_follow_insulin_order_and_keep_last_values(
        self, mock_nightscout_uploader, posted_entries
    ):
        """Match exact timestamps, including duplicates, unmatched markers and zeroes."""
        earlier = "2024-01-15T11:00:00"
        later = "2024-01-15T12:00:00"

        def insulin(time, amount):
            return _marker(
                "INSULIN",
                time,
                activationType="RECOMMENDED",
                deliveredFastAmount=amount,
            )

        markers = [
            _marker("MEAL", earlier, amount=10),
            _marker("MEAL", later, amount=20),
            _marker("MEAL", "2024-01-15T12:00:01", amount=30),
            insulin(later, 1),
            insulin(earlier, 0),
            insulin(later, 2),
            insulin("2024-01-15T12:00:02", 3),
            _marker("MEAL", earlier, amount=0),
        ]
        await mock_nightscout_uploader.send_recent_data(
            {"markers": markers}, ZoneInfo("Europe/Amsterdam")
        )
        assert [
            (body["created_at"], body["carbs"], body["insulin"])
            for _, body in posted_entries
        ] == [
            ("2024-01-15T12:00:00+01:00", 20, 2),
            ("2024-01-15T11:00:00+01:00", 0, 0),
        ]

    async def test_repeated_reading_keeps_first_entry(
        self, mock_nightscout_uploader, posted_entries
    ):
        """Only the final occurrence gets the current trend before deduplication."""
        reading = {
            "sg": 120,
            "timestamp": "2024-01-15T12:00:00Z",
            "sensorState": "NO_ERROR_MESSAGE",
        }
        await mock_nightscout_uploader.send_recent_data(
            {"sgs": [reading, reading], "lastSGTrend": "UP"}, UTC
        )
        [(_, entry)] = posted_entries
        assert entry["direction"] == "null"

    @pytest.mark.parametrize(
        ("pump_level", "phone_level"),
        [(42, 85), (42, 50), (5, 50), (0, 100), (100, 0), (12.5, None)],
    )
    async def test_device_status_uses_only_pump_battery(
        self, mock_nightscout_uploader, posted_entries, pump_level, phone_level
    ):
        """A missing or changing phone battery must not affect pump status."""
        data = {
            "medicalDeviceInformation": {"modelNumber": "MMT-1780"},
            "pumpBatteryLevelPercent": pump_level,
            "systemStatusMessage": "SUSPENDED",
            "pumpSuspended": True,
            "lastConduitDateTime": "2024-01-15T12:00:00Z",
            "reservoirRemainingUnits": 50,
            "activeInsulin": {"amount": 2.5},
        }
        if phone_level is not None:
            data.update(conduitBatteryStatus="NORMAL", conduitBatteryLevel=phone_level)

        await mock_nightscout_uploader.send_recent_data(data, UTC)
        assert posted_entries == [
            (
                "https://nightscout.example.com/api/v1/devicestatus",
                {
                    "device": "MMT-1780",
                    "created_at": "2024-01-15T12:00:00+00:00",
                    "pump": {
                        "battery": {"percent": pump_level},
                        "status": {"status": "SUSPENDED", "suspended": True},
                        "reservoir": 50,
                        "iob": {"bolusiob": 2.5},
                    },
                },
            )
        ]

    @pytest.mark.parametrize(
        "level",
        [
            None,
            False,
            True,
            -1,
            101,
            255,
            "42",
            {},
            float("nan"),
            float("inf"),
            -float("inf"),
        ],
    )
    async def test_invalid_pump_battery_does_not_fall_back_to_phone(
        self, mock_nightscout_uploader, posted_entries, level
    ):
        """A bad percentage leaves the rest of the device status intact."""
        data = {
            "medicalDeviceInformation": {"modelNumber": "MMT-1780"},
            "pumpBatteryLevelPercent": level,
            "conduitBatteryStatus": "NORMAL",
            "conduitBatteryLevel": 85,
            "systemStatusMessage": "NORMAL",
            "pumpSuspended": False,
        }
        await mock_nightscout_uploader.send_recent_data(data, UTC)
        [(_, status)] = posted_entries
        assert status["pump"] == {"status": {"status": "NORMAL", "suspended": False}}

    @pytest.mark.parametrize(
        ("carelink_values", "expected_pump_values"),
        [
            (
                {"reservoirRemainingUnits": 50, "activeInsulin": {"amount": 2.5}},
                {"reservoir": 50, "iob": {"bolusiob": 2.5}},
            ),
            (
                {"reservoirRemainingUnits": 0, "activeInsulin": {"amount": 0}},
                {"reservoir": 0, "iob": {"bolusiob": 0}},
            ),
            (
                {"activeInsulin": {"amount": 2.5}},
                {"iob": {"bolusiob": 2.5}},
            ),
            (
                {"reservoirRemainingUnits": 50, "activeInsulin": None},
                {"reservoir": 50},
            ),
            (
                {"reservoirRemainingUnits": 50, "activeInsulin": {"amount": -1}},
                {"reservoir": 50},
            ),
        ],
    )
    async def test_send_recent_data_uploads_reservoir_and_pump_iob(
        self,
        mock_nightscout_uploader,
        posted_entries,
        carelink_values,
        expected_pump_values,
    ):
        """Send available reservoir and IOB values in their Nightscout fields."""
        recent_data = {
            "medicalDeviceInformation": {"modelNumber": "MMT-1780"},
            "conduitBatteryStatus": "NORMAL",
            "conduitBatteryLevel": 100,
            "systemStatusMessage": "NORMAL",
            "pumpSuspended": False,
            "lastConduitDateTime": "2024-01-15T12:00:00Z",
            **carelink_values,
        }

        await mock_nightscout_uploader.send_recent_data(recent_data, UTC)
        [(url, status)] = posted_entries
        assert url == "https://nightscout.example.com/api/v1/devicestatus"
        pump = status["pump"]
        assert "battery" not in pump
        pump_values = {key: pump[key] for key in ("reservoir", "iob") if key in pump}
        assert pump_values == expected_pump_values

    def test_device_status_utc_on_older_python(self, mock_nightscout_uploader):
        """A Z suffix denotes UTC even on hosts whose ISO parser rejects it."""

        def legacy_fromisoformat(value):
            if value.endswith("Z"):
                raise ValueError("Unsupported ISO suffix")
            return datetime.fromisoformat(value)

        with patch("custom_components.carelink.nightscout_uploader.datetime") as clock:
            clock.fromisoformat.side_effect = legacy_fromisoformat
            measured = (
                mock_nightscout_uploader._NightscoutUploader__parseDeviceStatusTime(
                    "2024-01-15T12:00:00Z", ZoneInfo("Europe/Amsterdam")
                )
            )
        assert measured == datetime(2024, 1, 15, 12, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("carelink_timestamps", "expected_created_at"),
        [
            (
                {"lastMedicalDeviceDataUpdateServerTime": 1705320000000},
                "2024-01-15T12:00:00+00:00",
            ),
            (
                {
                    "activeInsulin": {
                        "amount": 2.5,
                        "datetime": "2024-01-15T13:00:00+01:00",
                    }
                },
                "2024-01-15T12:00:00+00:00",
            ),
            (
                {"lastConduitDateTime": "2024-01-15T13:00:00"},
                "2024-01-15T12:00:00+00:00",
            ),
            ({}, None),
        ],
    )
    async def test_device_status_uses_carelink_measurement_time_on_repeated_polls(
        self,
        mock_nightscout_uploader,
        posted_entries,
        carelink_timestamps,
        expected_created_at,
    ):
        """Keep old measurements dated when uploading the same snapshot again."""
        recent_data = {
            "medicalDeviceInformation": {"modelNumber": "MMT-1780"},
            "conduitBatteryStatus": "NORMAL",
            "conduitBatteryLevel": 100,
            "systemStatusMessage": "NORMAL",
            "pumpSuspended": False,
            "reservoirRemainingUnits": 50,
            "activeInsulin": {"amount": 2.5},
            **carelink_timestamps,
        }

        for _ in range(2):
            await mock_nightscout_uploader.send_recent_data(
                recent_data, ZoneInfo("Europe/Amsterdam")
            )

        assert len(posted_entries) == 2
        expected_iob = {"bolusiob": 2.5} if expected_created_at else None
        for _, status in posted_entries:
            assert status.get("created_at") == expected_created_at
            assert status["pump"]["reservoir"] == 50
            assert status["pump"].get("iob") == expected_iob

    async def test_device_status_preserves_distinct_pump_and_iob_measurement_times(
        self, mock_nightscout_uploader, mock_recent_data, posted_entries
    ):
        """A previous IOB reading retains its age alongside the latest reservoir."""
        mock_recent_data.update(
            {
                "conduitBatteryStatus": "NORMAL",
                "systemStatusMessage": "NORMAL",
                "pumpSuspended": False,
                "lastMedicalDeviceDataUpdateServerTime": 1705320000000,
                "sgs": [],
            }
        )

        await mock_nightscout_uploader.send_recent_data(mock_recent_data, UTC)
        (_, pump_status), (_, iob_status) = posted_entries
        assert pump_status["created_at"] == "2024-01-15T12:00:00+00:00"
        assert pump_status["pump"]["reservoir"] == 50
        assert "iob" not in pump_status["pump"]
        assert iob_status["created_at"] == "2024-01-15T11:30:00+00:00"
        assert iob_status["pump"] == {"iob": {"bolusiob": 2.5}}

    @pytest.mark.parametrize(
        ("present", "past", "direction", "delta"),
        [
            (0, 100, "null", "null"),
            (100, 0, "null", "null"),
            (69, 100, "TripleDown", -31),
            (70, 100, "DoubleDown", -30),
            (80, 100, "DoubleDown", -20),
            (85, 100, "SingleDown", -15),
            (90, 100, "SingleDown", -10),
            (95, 100, "FortyFiveDown", -5),
            (97, 100, "FortyFiveDown", -3),
            (100, 100, "Flat", 0),
            (103, 100, "FortyFiveUp", 3),
            (105, 100, "FortyFiveUp", 5),
            (110, 100, "SingleUp", 10),
            (115, 100, "SingleUp", 15),
            (120, 100, "DoubleUp", 20),
            (130, 100, "DoubleUp", 30),
            (131, 100, "TripleUp", 31),
        ],
    )
    def test_ns_trend(self, mock_nightscout_uploader, present, past, direction, delta):
        """Check historical trend boundaries and missing readings."""
        assert mock_nightscout_uploader._NightscoutUploader__ns_trend(
            {"sg": present}, {"sg": past}
        ) == (direction, delta)

    def test_get_sgs_entries_uses_carelink_trend_for_latest_reading(
        self, mock_nightscout_uploader
    ):
        """Use CareLink's current trend and order historical readings by time."""
        sgs = [
            {
                "timestamp": "2024-01-15T12:00:00.000Z",
                "sg": 100,
                "sensorState": "NO_ERROR_MESSAGE",
            },
            {
                "timestamp": "2024-01-15T11:50:00.000Z",
                "sg": 120,
                "sensorState": "NO_ERROR_MESSAGE",
            },
            {
                "timestamp": "2024-01-15T11:55:00.000Z",
                "sg": 110,
                "sensorState": "NO_ERROR_MESSAGE",
            },
        ]

        entries = mock_nightscout_uploader._sg_entries(sgs, ZoneInfo("UTC"), "UP")

        assert [entry["sgv"] for entry in entries] == [120, 110, 100]
        assert [entry["direction"] for entry in entries] == [
            "null",
            "SingleDown",
            "SingleUp",
        ]
        assert entries[-1]["delta"] == -10

    @pytest.mark.parametrize(
        ("carelink_trend", "expected_direction"),
        [
            ("NONE", "Flat"),
            ("FLAT", "Flat"),
            ("UP", "SingleUp"),
            ("UP_DOUBLE", "DoubleUp"),
            ("UP_TRIPLE", "TripleUp"),
            ("DOWN", "SingleDown"),
            ("DOWN_DOUBLE", "DoubleDown"),
            ("DOWN_TRIPLE", "TripleDown"),
        ],
    )
    def test_get_sgs_entries_maps_carelink_trend(
        self, mock_nightscout_uploader, carelink_trend, expected_direction
    ):
        """Map CareLink trend codes to Nightscout direction values."""
        sgs = [
            {
                "timestamp": "2024-01-15T11:55:00.000Z",
                "sg": 100,
                "sensorState": "NO_ERROR_MESSAGE",
            },
            {
                "timestamp": "2024-01-15T12:00:00.000Z",
                "sg": 110,
                "sensorState": "NO_ERROR_MESSAGE",
            },
        ]

        entries = mock_nightscout_uploader._sg_entries(
            sgs, ZoneInfo("UTC"), carelink_trend
        )

        assert entries[-1]["direction"] == expected_direction

    def test_get_sgs_entries_unknown_carelink_trend_is_not_computable(
        self, mock_nightscout_uploader, caplog
    ):
        """Do not create a directional arrow from an unknown CareLink value."""
        sgs = [
            {
                "timestamp": "2024-01-15T11:55:00.000Z",
                "sg": 100,
                "sensorState": "NO_ERROR_MESSAGE",
            }
        ]

        entries = mock_nightscout_uploader._sg_entries(
            sgs, ZoneInfo("UTC"), "UNRECOGNIZED"
        )

        assert entries[-1]["direction"] == "NOT COMPUTABLE"
        assert "Unsupported CareLink glucose trend" in caplog.text
        assert "UNRECOGNIZED" not in caplog.text

    def test_get_note(self, mock_nightscout_uploader):
        """Test note formatting."""
        result = mock_nightscout_uploader._NightscoutUploader__getNote(
            "BC_SID_TEST_MESSAGE"
        )
        assert result == "TEST_MESSAGE"

        result = mock_nightscout_uploader._NightscoutUploader__getNote(
            "BC_MESSAGE_ANOTHER_TEST"
        )
        assert result == "ANOTHER_TEST"

    def test_get_basal_entries_reports_hourly_rate(self, mock_nightscout_uploader):
        """A 5-minute auto basal amount becomes a Temp Basal rate in U/h."""
        markers = [
            {
                "type": "AUTO_BASAL_DELIVERY",
                "timestamp": "2026-12-14T14:44:48",
                "data": {"dataValues": {"bolusAmount": "0.05000000074505806"}},
            }
        ]

        entries = mock_nightscout_uploader._basal_entries(markers, ZoneInfo("UTC"))

        assert len(entries) == 1
        assert entries[0]["eventType"] == "Temp Basal"
        assert entries[0]["duration"] == 5
        assert entries[0]["rate"] == 0.6
        assert entries[0]["absolute"] == 0.6


class TestNightscoutDeduplication:
    """Tests for deduplication logic."""

    def test_fingerprint_same_treatment_is_stable(self):
        """Same treatment data produces the same fingerprint."""
        entry = {
            "eventType": "Meal",
            "created_at": "2024-01-15T12:00:00+01:00",
            "carbs": 45,
            "insulin": 3.5,
        }
        fp1 = NightscoutUploader._compute_fingerprint(entry, "treatments")
        fp2 = NightscoutUploader._compute_fingerprint(entry, "treatments")
        assert fp1 == fp2
        assert len(fp1) == 64  # SHA-256 hex length

    def test_fingerprint_different_treatments(self):
        """Different treatment data produces different fingerprints."""
        entry_a = {
            "eventType": "Meal",
            "created_at": "2024-01-15T12:00:00+01:00",
            "carbs": 45,
            "insulin": 3.5,
        }
        entry_b = {
            "eventType": "Meal",
            "created_at": "2024-01-15T13:00:00+01:00",
            "carbs": 30,
            "insulin": 2.0,
        }
        fp_a = NightscoutUploader._compute_fingerprint(entry_a, "treatments")
        fp_b = NightscoutUploader._compute_fingerprint(entry_b, "treatments")
        assert fp_a != fp_b

    def test_fingerprint_same_entry_is_stable(self):
        """Same SGS entry data produces the same fingerprint."""
        entry = {
            "type": "sgv",
            "dateString": "2024-01-15T12:00:00+01:00",
            "sgv": 120.0,
        }
        fp1 = NightscoutUploader._compute_fingerprint(entry, "entries")
        fp2 = NightscoutUploader._compute_fingerprint(entry, "entries")
        assert fp1 == fp2
        assert len(fp1) == 64

    def test_fingerprint_different_entries(self):
        """Different SGS entry data produces different fingerprints."""
        entry_a = {
            "type": "sgv",
            "dateString": "2024-01-15T12:00:00+01:00",
            "sgv": 120.0,
        }
        entry_b = {
            "type": "sgv",
            "dateString": "2024-01-15T12:05:00+01:00",
            "sgv": 125.0,
        }
        fp_a = NightscoutUploader._compute_fingerprint(entry_a, "entries")
        fp_b = NightscoutUploader._compute_fingerprint(entry_b, "entries")
        assert fp_a != fp_b

    def test_devicestatus_not_deduplicated(self):
        """Devicestatus entries should not produce a fingerprint."""
        entry = {"device": "MMT-1780", "pump": {"battery": {"status": "OK"}}}
        fp = NightscoutUploader._compute_fingerprint(entry, "devicestatus")
        assert fp is None

    async def test_duplicate_entries_not_uploaded(self, mock_nightscout_uploader):
        """POST is only called once per unique entry, duplicates are skipped."""
        mock_response = MagicMock()
        mock_response.status_code = 200

        with patch.object(
            mock_nightscout_uploader, "post_async", new_callable=AsyncMock
        ) as mock_post:
            mock_post.return_value = mock_response

            treatment = {
                "eventType": "Meal",
                "created_at": "2024-01-15T12:00:00+01:00",
                "carbs": 45,
                "insulin": 3.5,
            }

            # First call: should upload
            result = await mock_nightscout_uploader._NightscoutUploader__set_data(
                "https://nightscout.example.com", [treatment], "treatments"
            )
            assert result is True
            assert mock_post.call_count == 1

            # Second call with same data: should skip
            result = await mock_nightscout_uploader._NightscoutUploader__set_data(
                "https://nightscout.example.com", [treatment], "treatments"
            )
            assert result is True
            # Still only 1 call - duplicate was skipped
            assert mock_post.call_count == 1

    async def test_failed_upload_allows_retry(self, mock_nightscout_uploader):
        """If POST fails, the fingerprint is not stored so retry is possible."""
        mock_response_fail = MagicMock()
        mock_response_fail.status_code = 500

        mock_response_ok = MagicMock()
        mock_response_ok.status_code = 200

        treatment = {
            "eventType": "Correction Bolus",
            "created_at": "2024-01-15T14:00:00+01:00",
            "insulin": 1.0,
        }

        with patch.object(
            mock_nightscout_uploader, "post_async", new_callable=AsyncMock
        ) as mock_post:
            # First attempt fails
            mock_post.return_value = mock_response_fail
            result = await mock_nightscout_uploader._NightscoutUploader__set_data(
                "https://nightscout.example.com", [treatment], "treatments"
            )
            assert result is False

            # Fingerprint should NOT be in seen set
            fp = NightscoutUploader._compute_fingerprint(treatment, "treatments")
            assert fp not in mock_nightscout_uploader._seen_fingerprints

            # Retry succeeds
            mock_post.return_value = mock_response_ok
            result = await mock_nightscout_uploader._NightscoutUploader__set_data(
                "https://nightscout.example.com", [treatment], "treatments"
            )
            assert result is True
            assert fp in mock_nightscout_uploader._seen_fingerprints

    async def test_dedup_persists_to_file(self, tmp_path):
        """A new uploader instance reads previously saved dedup state."""
        uploader1 = NightscoutUploader(
            nightscout_url="https://test.com",
            nightscout_secret="secret",
            config_path=str(tmp_path),
            entry_id="persist_test",
        )

        # Simulate a seen fingerprint and save
        uploader1._seen_fingerprints["abc123"] = datetime.now(UTC).isoformat()
        await uploader1._save_dedup_state()

        # New instance should load the saved state
        uploader2 = NightscoutUploader(
            nightscout_url="https://test.com",
            nightscout_secret="secret",
            config_path=str(tmp_path),
            entry_id="persist_test",
        )
        await uploader2._load_dedup_state()
        assert "abc123" in uploader2._seen_fingerprints

    async def test_purge_removes_old_fingerprints(self, mock_nightscout_uploader):
        """Fingerprints older than 25 hours are removed by purge."""
        now = datetime.now(UTC)
        old_ts = (now - timedelta(hours=26)).isoformat()
        recent_ts = (now - timedelta(hours=1)).isoformat()

        mock_nightscout_uploader._seen_fingerprints = {
            "old_fp": old_ts,
            "recent_fp": recent_ts,
        }

        mock_nightscout_uploader._purge_old_fingerprints()

        assert "old_fp" not in mock_nightscout_uploader._seen_fingerprints
        assert "recent_fp" in mock_nightscout_uploader._seen_fingerprints

    def test_unknown_data_type_returns_none(self):
        """Unknown data types should return None (no deduplication)."""
        entry = {"foo": "bar"}
        fp = NightscoutUploader._compute_fingerprint(entry, "unknown_type")
        assert fp is None

    async def test_load_handles_corrupted_json(self, tmp_path):
        """Corrupted JSON in dedup file falls back to empty dict."""
        uploader = NightscoutUploader(
            nightscout_url="https://test.com",
            nightscout_secret="secret",
            config_path=str(tmp_path),
            entry_id="corrupt_test",
        )
        # Write invalid JSON to the dedup file
        dedup_file = os.path.join(str(tmp_path), "carelink_ns_dedup_corrupt_test.json")
        async with aiofiles.open(dedup_file, "w") as f:
            await f.write("{not valid json")

        await uploader._load_dedup_state()

        assert uploader._seen_fingerprints == {}
        assert uploader._dedup_loaded is True

    async def test_load_idempotency(self, tmp_path):
        """Second call to _load_dedup_state does not overwrite in-memory changes."""
        uploader = NightscoutUploader(
            nightscout_url="https://test.com",
            nightscout_secret="secret",
            config_path=str(tmp_path),
            entry_id="idempotent_test",
        )

        # First load (no file exists, starts empty)
        await uploader._load_dedup_state()
        assert uploader._seen_fingerprints == {}

        # Add a fingerprint in memory
        uploader._seen_fingerprints["new_fp"] = datetime.now(UTC).isoformat()

        # Second load should be a no-op (guard by _dedup_loaded)
        await uploader._load_dedup_state()
        assert "new_fp" in uploader._seen_fingerprints


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    "target,allowed",
    [
        ("/local", True),
        ("https://nightscout.example.com:443/local", True),
        ("https://nightscout.example.com:9999/other", False),
        ("https://other.invalid/other", False),
        ("http://nightscout.example.com/other", False),
    ],
)
async def test_redirect_keeps_credential_and_body_on_origin(
    mock_nightscout_uploader, method, status, target, allowed
):
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(status, headers={"location": target})
        return httpx.Response(200)

    uploader = mock_nightscout_uploader
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        uploader._async_client = http
        if method == "GET":
            assert await uploader.reachServer() is allowed
        else:
            assert (
                await uploader._NightscoutUploader__set_data(
                    "https://nightscout.example.com", [{"sgv": 123}], "entries"
                )
                is allowed
            )
    assert len(requests) == (2 if allowed else 1)
    for i, request in enumerate(requests):
        assert request.url.host == "nightscout.example.com"
        assert request.headers["API-SECRET"] == requests[0].headers["API-SECRET"]
        expected = "GET" if i and status in (301, 302, 303) else method
        assert request.method == expected
        assert request.content == (b'{"sgv": 123}' if expected == "POST" else b"")


@pytest.mark.parametrize("status", [301, 302, 303])
@pytest.mark.parametrize("userinfo", ["", "demo:example@"])
async def test_redirect_to_confirmation_does_not_repeat_upload(
    mock_nightscout_uploader, status, userinfo
):
    """Follow a POST with a bodyless GET and deduplicate the next poll."""
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/v1/entries":
            return httpx.Response(status, headers={"location": "/confirm"})
        if request.method != "GET" or request.content:
            return httpx.Response(405)
        if request.url.path == "/confirm":
            return httpx.Response(307, headers={"location": "/done"})
        return httpx.Response(200)

    uploader = mock_nightscout_uploader
    entry = {"type": "sgv", "dateString": "2026-01-02T00:00:00Z", "sgv": 123}
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        uploader._async_client = http
        results = [
            await uploader._NightscoutUploader__set_data(
                f"https://{userinfo}nightscout.example.com", [entry], "entries"
            )
            for _ in range(2)
        ]
    assert calls == [("POST", "/api/v1/entries"), ("GET", "/confirm"), ("GET", "/done")]
    assert results == [True, True]
    assert (
        uploader._compute_fingerprint(entry, "entries") in uploader._seen_fingerprints
    )


@pytest.mark.parametrize(
    "redirect", ["/loop", "//elsewhere.invalid/data", "https://[bad"]
)
async def test_redirect_validation_checks_every_hop(mock_nightscout_uploader, redirect):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            307, headers={"location": "/local" if len(requests) == 1 else redirect}
        )

    uploader = mock_nightscout_uploader
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), max_redirects=2
    ) as http:
        uploader._async_client = http
        assert not await uploader._NightscoutUploader__set_data(
            "https://nightscout.example.com", [{"sgv": 123}], "entries"
        )
    assert all(r.url.host == "nightscout.example.com" for r in requests)
    assert len(requests) == (3 if redirect == "/loop" else 2)


@pytest.mark.parametrize("userinfo", ["", "demo:example@"])
async def test_redirect_rejects_new_or_changed_userinfo(
    mock_nightscout_uploader, userinfo
):
    """The redirect must not introduce or change the configured identity."""
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            307, headers={"location": "https://new@nightscout.example.com/post"}
        )

    uploader = mock_nightscout_uploader
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        uploader._async_client = http
        assert not await uploader._NightscoutUploader__set_data(
            f"https://{userinfo}nightscout.example.com", [{"sgv": 123}], "entries"
        )
    assert len(requests) == 1


@pytest.fixture
def upload_data(mock_recent_data):
    """Include both readings, a treatment and one device update."""
    return {
        **mock_recent_data,
        "conduitBatteryStatus": "NORMAL",
        "systemStatusMessage": "NORMAL",
        "pumpSuspended": False,
        "activeInsulin": None,
        "markers": [
            _marker("AUTO_BASAL_DELIVERY", "2024-01-15T12:00:00Z", bolusAmount=0.05)
        ],
    }


@pytest.mark.parametrize(
    ("rejected", "expected", "retry"),
    [
        (set(), "success", []),
        ({"devicestatus"}, "partial_failure", []),
        ({118}, "partial_failure", [118, 120]),
        ({120}, "partial_failure", [120]),
        ({"treatments"}, "partial_failure", ["treatments"]),
        ({118, "treatments"}, "partial_failure", [118, 120, "treatments"]),
        ({"devicestatus", 120, "treatments"}, "partial_failure", [120, "treatments"]),
        ({"devicestatus", 118, "treatments"}, "failure", [118, 120, "treatments"]),
    ],
)
async def test_batch_results_and_retries(
    mock_nightscout_uploader, upload_data, rejected, expected, retry, tmp_path
):
    """Use actual requests. A failure only stops the current batch."""
    requests = []

    def respond(request):
        body = json.loads(request.content)
        key = body.get("sgv", request.url.path.split("/")[-1])
        requests.append((key, request))
        return httpx.Response(503 if key in rejected else 200)

    uploader = mock_nightscout_uploader
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        uploader._async_client = http
        assert await uploader.send_recent_data(upload_data, UTC) == expected
        sent = [118] if 118 in rejected else [118, 120]
        assert [key for key, _ in requests] == ["devicestatus", *sent, "treatments"]
        device = requests[0][1]
        assert json.loads(device.content) == {
            "device": "MMT-1780",
            "created_at": "2024-01-15T12:00:00+00:00",
            "pump": {
                "battery": {"percent": 75},
                "status": {"status": "NORMAL", "suspended": False},
                "reservoir": 50,
            },
        }
        # A new uploader must retry exactly the records still outstanding.
        uploader = NightscoutUploader(
            "https://nightscout.example.com",
            "mock_api_secret",
            str(tmp_path),
            "test_entry",
        )
        uploader._async_client = http
        rejected = set()
        requests.clear()
        expected_retry = "success" if retry else "no_new_records"
        assert await uploader.send_recent_data(upload_data, UTC) == expected_retry
        assert [key for key, _ in requests] == ["devicestatus", *retry]
        requests.clear()
        assert await uploader.send_recent_data(upload_data, UTC) == "no_new_records"
        assert [key for key, _ in requests] == ["devicestatus"]
        assert requests[0][1].content == device.content
        rejected = {"devicestatus"}
        requests.clear()
        assert await uploader.send_recent_data(upload_data, UTC) == "failure"
        assert [key for key, _ in requests] == ["devicestatus"]
        [dedup] = tmp_path.iterdir()
        assert dedup.name == "carelink_ns_dedup_test_entry.json"
        fingerprints = json.loads(dedup.read_text())
        assert len(fingerprints) == 3
        for key, timestamp in fingerprints.items():
            assert len(bytes.fromhex(key)) == 32
            assert datetime.fromisoformat(timestamp).tzinfo is UTC


async def test_partial_device_status_without_records(
    mock_nightscout_uploader, upload_data
):
    """The older IOB may require a second, independently failing status POST."""
    upload_data.update(
        sgs=[],
        markers=[],
        activeInsulin={"amount": 1, "datetime": "2024-01-15T11:00:00Z"},
    )
    responses = iter((200, 503, 200, 200))
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(next(responses))

    uploader = mock_nightscout_uploader
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        uploader._async_client = http
        assert await uploader.send_recent_data(upload_data, UTC) == "partial_failure"
        assert await uploader.send_recent_data(upload_data, UTC) == "no_new_records"
        assert [r.url.path for r in requests] == ["/api/v1/devicestatus"] * 4
