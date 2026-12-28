"""Tests for the Nightscout uploader."""

import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import aiofiles
import httpx
import pytest

from custom_components.carelink.nightscout_uploader import NightscoutUploader


class TestNightscoutUploaderInit:
    """Tests for NightscoutUploader initialization."""

    def test_init(self, mock_nightscout_uploader):
        """Test NightscoutUploader initialization."""
        assert mock_nightscout_uploader is not None
        assert mock_nightscout_uploader._async_client is None

    def test_init_url_normalization(self):
        """Test URL normalization (lowercase, trailing slash removal)."""
        uploader = NightscoutUploader(
            nightscout_url="HTTPS://NIGHTSCOUT.EXAMPLE.COM/",
            nightscout_secret="secret",
        )
        # URL should be lowercased and trailing slash removed
        assert (
            str(uploader._NightscoutUploader__nightscout_url)
            == "https://nightscout.example.com"
        )

    async def test_api_secret_on_connection_and_uploads(self, mock_recent_data):
        """Nightscout 14.2+ accepts the lowercase SHA-512 hex digest of the UTF-8 secret."""
        uploader = NightscoutUploader(
            "https://example.invalid", "example-nightscout-café"
        )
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
                {
                    "type": "AUTO_BASAL_DELIVERY",
                    "timestamp": mock_recent_data["lastConduitDateTime"],
                    "data": {"dataValues": {"bolusAmount": "0.05"}},
                }
            ],
        }
        async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as client:
            uploader._async_client = client
            assert await uploader.reachServer()
            await uploader.send_recent_data(data, UTC)

        assert {(r.method, r.url.path) for r in requests} == {
            ("GET", "/api/v1/devicestatus.json"),
            ("POST", "/api/v1/devicestatus"),
            ("POST", "/api/v1/entries"),
            ("POST", "/api/v1/treatments"),
        }
        for request in requests:
            assert request.headers["API-SECRET"] == expected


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
        self, mock_nightscout_uploader, carelink_values, expected_pump_values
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

        with patch.object(
            mock_nightscout_uploader,
            "post_async",
            new_callable=AsyncMock,
            return_value=MagicMock(status_code=200),
        ) as post:
            await mock_nightscout_uploader.send_recent_data(
                recent_data, ZoneInfo("UTC")
            )

        post.assert_awaited_once()
        args, kwargs = post.await_args
        assert args == ("https://nightscout.example.com/api/v1/devicestatus",)
        pump = json.loads(kwargs["data"])["pump"]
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
        self, mock_nightscout_uploader, carelink_timestamps, expected_created_at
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

        with patch.object(
            mock_nightscout_uploader,
            "post_async",
            new_callable=AsyncMock,
            return_value=MagicMock(status_code=200),
        ) as post:
            for _ in range(2):
                await mock_nightscout_uploader.send_recent_data(
                    recent_data, ZoneInfo("Europe/Amsterdam")
                )

        assert post.await_count == 2
        expected_iob = {"bolusiob": 2.5} if expected_created_at else None
        for request in post.await_args_list:
            status = json.loads(request.kwargs["data"])
            assert status.get("created_at") == expected_created_at
            assert status["pump"]["reservoir"] == 50
            assert status["pump"].get("iob") == expected_iob

    async def test_device_status_preserves_distinct_pump_and_iob_measurement_times(
        self, mock_nightscout_uploader, mock_recent_data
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

        with patch.object(
            mock_nightscout_uploader,
            "post_async",
            new_callable=AsyncMock,
            return_value=MagicMock(status_code=200),
        ) as post:
            await mock_nightscout_uploader.send_recent_data(
                mock_recent_data, ZoneInfo("UTC")
            )

        pump_status, iob_status = [
            json.loads(request.kwargs["data"]) for request in post.await_args_list
        ]
        assert pump_status["created_at"] == "2024-01-15T12:00:00+00:00"
        assert pump_status["pump"]["reservoir"] == 50
        assert "iob" not in pump_status["pump"]
        assert iob_status["created_at"] == "2024-01-15T11:30:00+00:00"
        assert iob_status["pump"] == {"iob": {"bolusiob": 2.5}}

    def test_ns_trend_flat(self, mock_nightscout_uploader):
        """Test trend calculation for flat glucose."""
        present = {"sg": 100}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        assert trend == "Flat"
        assert delta == 0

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

        entries = mock_nightscout_uploader._NightscoutUploader__getSGSEntries(
            sgs, ZoneInfo("UTC"), "UP"
        )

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

        entries = mock_nightscout_uploader._NightscoutUploader__getSGSEntries(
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

        entries = mock_nightscout_uploader._NightscoutUploader__getSGSEntries(
            sgs, ZoneInfo("UTC"), "UNRECOGNIZED"
        )

        assert entries[-1]["direction"] == "NOT COMPUTABLE"
        assert "Unsupported CareLink glucose trend" in caplog.text

    async def test_slice_recent_data_passes_carelink_trend_to_sgs(
        self, mock_nightscout_uploader
    ):
        """Forward the raw CareLink trend to the SGV transformation."""
        sgs = [{"timestamp": "2024-01-15T12:00:00.000Z", "sg": 100}]
        timezone = ZoneInfo("UTC")

        with (
            patch.object(
                mock_nightscout_uploader,
                "_NightscoutUploader__setDeviceStatus",
                new_callable=AsyncMock,
            ),
            patch.object(
                mock_nightscout_uploader,
                "_NightscoutUploader__setSGS",
                new_callable=AsyncMock,
            ) as set_sgs,
        ):
            await mock_nightscout_uploader._NightscoutUploader__slice_recent_data_for_transmission(
                {"sgs": sgs, "lastSGTrend": "DOWN"},
                timezone,
            )

        set_sgs.assert_awaited_once_with(sgs, timezone, "DOWN")

    def test_ns_trend_single_up(self, mock_nightscout_uploader):
        """Test trend calculation for slight increase."""
        present = {"sg": 110}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        assert trend == "SingleUp"
        assert delta == 10

    def test_ns_trend_single_down(self, mock_nightscout_uploader):
        """Test trend calculation for slight decrease."""
        present = {"sg": 90}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        assert trend == "SingleDown"
        assert delta == -10

    def test_ns_trend_double_up(self, mock_nightscout_uploader):
        """Test trend calculation for rapid increase."""
        present = {"sg": 120}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        assert trend == "DoubleUp"
        assert delta == 20

    def test_ns_trend_double_down(self, mock_nightscout_uploader):
        """Test trend calculation for rapid decrease."""
        present = {"sg": 80}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        assert trend == "DoubleDown"
        assert delta == -20

    def test_ns_trend_zero_values(self, mock_nightscout_uploader):
        """Test trend calculation with zero glucose values."""
        present = {"sg": 0}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        assert trend == "null"
        assert delta == "null"

    # Boundary tests for trend thresholds
    def test_ns_trend_triple_up(self, mock_nightscout_uploader):
        """Test trend for delta > 30 (TripleUp)."""
        present = {"sg": 131}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        assert trend == "TripleUp"
        assert delta == 31

    def test_ns_trend_triple_down(self, mock_nightscout_uploader):
        """Test trend for delta < -30 (TripleDown)."""
        present = {"sg": 69}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        assert trend == "TripleDown"
        assert delta == -31

    def test_ns_trend_boundary_double_up_at_30(self, mock_nightscout_uploader):
        """Test trend at boundary delta=30 (should be DoubleUp, not TripleUp)."""
        present = {"sg": 130}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        # delta=30 is NOT > 30, so should be DoubleUp (delta > 15)
        assert trend == "DoubleUp"
        assert delta == 30

    def test_ns_trend_boundary_double_down_at_minus_30(self, mock_nightscout_uploader):
        """Test trend at boundary delta=-30 (should be DoubleDown, not TripleDown)."""
        present = {"sg": 70}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        # delta=-30 is NOT < -30, so should be DoubleDown (delta < -15)
        assert trend == "DoubleDown"
        assert delta == -30

    def test_ns_trend_boundary_single_up_at_15(self, mock_nightscout_uploader):
        """Test trend at boundary delta=15 (should be SingleUp, not DoubleUp)."""
        present = {"sg": 115}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        # delta=15 is NOT > 15, so should be SingleUp (delta > 5)
        assert trend == "SingleUp"
        assert delta == 15

    def test_ns_trend_boundary_single_down_at_minus_15(self, mock_nightscout_uploader):
        """Test trend at boundary delta=-15 (should be SingleDown, not DoubleDown)."""
        present = {"sg": 85}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        # delta=-15 is NOT < -15, so should be SingleDown (delta < -5)
        assert trend == "SingleDown"
        assert delta == -15

    def test_ns_trend_forty_five_up(self, mock_nightscout_uploader):
        """Test trend for small positive delta (FortyFiveUp)."""
        present = {"sg": 103}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        # delta=3 is > 0 but not > 5, so FortyFiveUp
        assert trend == "FortyFiveUp"
        assert delta == 3

    def test_ns_trend_forty_five_down(self, mock_nightscout_uploader):
        """Test trend for small negative delta (FortyFiveDown)."""
        present = {"sg": 97}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        # delta=-3 is < 0 but not < -5, so FortyFiveDown
        assert trend == "FortyFiveDown"
        assert delta == -3

    def test_ns_trend_boundary_forty_five_up_at_5(self, mock_nightscout_uploader):
        """Test trend at boundary delta=5 (should be FortyFiveUp, not SingleUp)."""
        present = {"sg": 105}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        # delta=5 is NOT > 5, so should be FortyFiveUp (delta > 0)
        assert trend == "FortyFiveUp"
        assert delta == 5

    def test_ns_trend_boundary_forty_five_down_at_minus_5(
        self, mock_nightscout_uploader
    ):
        """Test trend at boundary delta=-5 (should be FortyFiveDown, not SingleDown)."""
        present = {"sg": 95}
        past = {"sg": 100}

        trend, delta = mock_nightscout_uploader._NightscoutUploader__ns_trend(
            present, past
        )

        # delta=-5 is NOT < -5, so should be FortyFiveDown (delta < 0)
        assert trend == "FortyFiveDown"
        assert delta == -5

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

        entries = mock_nightscout_uploader._NightscoutUploader__getBasalEntries(
            markers, ZoneInfo("UTC")
        )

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
