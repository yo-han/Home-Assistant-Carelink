"""Check the formatted logs, including chained exceptions and debug output."""

import logging
from asyncio import Lock
from datetime import UTC
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.carelink import (
    CLIENT,
    DOMAIN,
    PEOPLE,
    UPLOADER,
    async_unload_entry,
)
from custom_components.carelink.config_flow import validate_input, validate_nightscout
from custom_components.carelink.parser import (
    get_active_notification,
    get_last_marker,
    latest_readings,
)

SAMPLE = "sample-170@example.invalid"


@pytest.mark.parametrize(
    ("parse", "args", "expected", "context"),
    [
        (
            latest_readings,
            ([{"sensorState": "NO_ERROR_MESSAGE", "timestamp": SAMPLE}],),
            [],
            "sg data",
        ),
        (
            get_active_notification,
            ({"GUID": "a"}, {"clearedNotifications": [{"dateTime": SAMPLE}]}),
            {"GUID": "a"},
            "active notification",
        ),
        (
            get_last_marker,
            ("MEAL", [{"type": "MEAL", "timestamp": SAMPLE}]),
            None,
            "MEAL",
        ),
    ],
)
def test_invalid_dates_are_private(parse, args, expected, context, caplog):
    assert parse(*args) == expected
    assert context in caplog.text
    assert "ValueError" in caplog.text
    assert SAMPLE not in caplog.text


async def test_validation_and_unload_errors_are_private(caplog, monkeypatch):
    from custom_components.carelink import config_flow

    client = AsyncMock()
    uploader = AsyncMock()
    client.close.side_effect = RuntimeError(SAMPLE)
    uploader.close.side_effect = RuntimeError(SAMPLE)
    monkeypatch.setattr(config_flow, "create_client", lambda *a, **kw: client)
    monkeypatch.setattr(config_flow, "NightscoutUploader", lambda *a, **kw: uploader)
    hass, entry = MagicMock(), MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    hass.data = {
        DOMAIN: {
            entry.entry_id: {
                CLIENT: client,
                UPLOADER: {"1": uploader},
                PEOPLE: {},
                "session_lock": Lock(),
            }
        }
    }
    await validate_input(hass, {})
    await validate_nightscout("https://example.invalid", "test")
    assert await async_unload_entry(hass, entry)
    assert caplog.text.count("Failed to close") == 4
    assert SAMPLE not in caplog.text


async def test_refresh_failure_is_private(mock_carelink_client, caplog):
    caplog.set_level(logging.DEBUG)
    client = mock_carelink_client
    client.post_async = AsyncMock(return_value=MagicMock(status_code=401, text=SAMPLE))
    assert not await client._CarelinkClient__refresh_token(
        {"token_url": "https://example.invalid"},
        {"refresh_token": "test", "client_id": SAMPLE},
    )
    assert "401" in caplog.text
    assert SAMPLE not in caplog.text


async def test_upload_error_is_private_and_isolated(mock_nightscout_uploader, caplog):
    caplog.set_level(logging.DEBUG)
    uploader = mock_nightscout_uploader
    uploader.post_async = AsyncMock(return_value=MagicMock(status_code=200))
    timestamp = "2026-01-01T00:00:00Z"
    data = {
        "conduitBatteryStatus": "NORMAL",
        "conduitBatteryLevel": 100,
        "systemStatusMessage": "NORMAL",
        "pumpSuspended": False,
        "medicalDeviceInformation": {"modelNumber": "TEST"},
        "markers": [
            {
                "timestamp": timestamp,
                "type": "AUTO_BASAL_DELIVERY",
                "data": {"dataValues": {"bolusAmount": SAMPLE}},
            },
            {
                "timestamp": timestamp,
                "type": "INSULIN",
                "data": {
                    "dataValues": {
                        "activationType": "AUTOCORRECTION",
                        "deliveredFastAmount": 0.3,
                    }
                },
            },
        ],
    }
    assert await uploader.send_recent_data(data, UTC) == "partial_failure"
    assert uploader.post_async.await_count == 2
    assert "Correction Bolus" in uploader.post_async.await_args.kwargs["data"]
    assert "basal" in caplog.text.lower()
    assert "ValueError" in caplog.text
    assert SAMPLE not in caplog.text


async def test_nested_error_keeps_only_the_outer_type(mock_carelink_client, caplog):
    async def fail():
        try:
            raise ValueError(SAMPLE)
        except ValueError as cause:
            error = RuntimeError(SAMPLE)
            error.add_note(SAMPLE)
            raise error from cause

    caplog.set_level(logging.DEBUG)
    mock_carelink_client.close = fail
    hass, entry = MagicMock(), MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    hass.data = {
        DOMAIN: {
            entry.entry_id: {
                CLIENT: mock_carelink_client,
                UPLOADER: {},
                PEOPLE: {},
                "session_lock": Lock(),
            }
        }
    }
    assert await async_unload_entry(hass, entry)
    assert "RuntimeError" in caplog.text
    assert "ValueError" not in caplog.text
    assert SAMPLE not in caplog.text


async def test_upload_state_file_errors_do_not_identify_entry(
    mock_nightscout_uploader, tmp_path, caplog
):
    """Dedup file errors may include a path and an entry ID."""
    uploader = mock_nightscout_uploader
    path = tmp_path / "private-path"
    path.mkdir()
    uploader._dedup_file_path = str(path)
    await uploader._load_dedup_state()
    await uploader._save_dedup_state()
    assert "Failed to load dedup state" in caplog.text
    assert "Failed to save dedup state" in caplog.text
    assert "private-path" not in caplog.text
