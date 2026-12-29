"""Exercise the setup and reconfiguration forms without network access."""

from unittest.mock import AsyncMock, MagicMock

import pytest
import voluptuous as vol

from custom_components.carelink import CarelinkClient, config_flow


@pytest.fixture
def flow(monkeypatch):
    flow = config_flow.ConfigFlow()
    flow.hass = MagicMock()
    flow.context = {"entry_id": "sample"}
    flow.hass.config_entries.async_get_entry.return_value.data = {
        "cl_token": "saved",
        "patientId": "selected",
        "scan_interval": 90,
    }
    monkeypatch.setattr(CarelinkClient, "login", AsyncMock(return_value=True))
    monkeypatch.setattr(
        config_flow.NightscoutUploader, "reachServer", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(CarelinkClient, "close", AsyncMock())
    monkeypatch.setattr(config_flow.NightscoutUploader, "close", AsyncMock())
    return flow


async def test_initial_form_and_file_based_setup(flow):
    schema = (await flow.async_step_user())["data_schema"]
    assert list(schema.schema) == [
        "cl_token",
        "cl_refresh_token",
        "cl_client_id",
        "cl_client_secret",
        "cl_mag_identifier",
        "patientId",
        "nightscout_url",
        "nightscout_api",
        "scan_interval",
        "reading_delay_minutes",
    ]
    interval = next(field for field in schema.schema if field == "scan_interval")
    assert interval.description["suggested_value"] == 60
    for value in (29, 301):
        with pytest.raises(vol.Invalid):
            schema({"scan_interval": value})
    for value in (30, 300):
        assert schema({"scan_interval": str(value)}) == {
            "scan_interval": value,
            "reading_delay_minutes": 15,
        }
    result = await flow.async_step_user({"scan_interval": 60})
    CarelinkClient.login.assert_awaited_once()
    CarelinkClient.close.assert_awaited_once()
    assert result["title"] == "Carelink"
    assert result["data"]["cl_token"] is None
    assert result["data"]["nightscout_url"] is None
    config_flow.NightscoutUploader.reachServer.assert_not_awaited()


async def test_reconfigure_keeps_hidden_account_and_trims_url(flow, monkeypatch):
    schema = (await flow.async_step_reconfigure())["data_schema"]
    assert list(schema.schema) == [
        "nightscout_url",
        "nightscout_api",
        "scan_interval",
        "reading_delay_minutes",
    ]
    interval = next(field for field in schema.schema if field == "scan_interval")
    assert interval.description["suggested_value"] == 90
    save = MagicMock()
    monkeypatch.setattr(flow, "async_update_reload_and_abort", save)
    await flow.async_step_reconfigure(
        {
            "nightscout_url": "  https://example.invalid/ ",
            "nightscout_api": "sample",
            "scan_interval": 120,
            "reading_delay_minutes": 25,
        }
    )
    config_flow.NightscoutUploader.reachServer.assert_awaited_once()
    assert save.call_args.kwargs["data"] == {
        "cl_token": "saved",
        "patientId": "selected",
        "scan_interval": 120,
        "reading_delay_minutes": 25,
        "nightscout_url": "https://example.invalid/",
        "nightscout_api": "sample",
        "cl_refresh_token": None,
        "cl_client_id": None,
        "cl_client_secret": None,
        "cl_mag_identifier": None,
    }


@pytest.mark.parametrize("step", ["user", "reconfigure"])
async def test_reading_delay_field(flow, step):
    entry = flow.hass.config_entries.async_get_entry.return_value
    entry.data["reading_delay_minutes"] = 25
    schema = (await getattr(flow, f"async_step_{step}")())["data_schema"]
    assert schema({"scan_interval": 60})["reading_delay_minutes"] == (
        15 if step == "user" else 25
    )
    for delay in (1, 1440, "1", "1440"):
        data = schema({"scan_interval": 60, "reading_delay_minutes": delay})
        assert data["reading_delay_minutes"] == int(delay)
    for delay in (0, -1, 1441, 1.9, 1440.9, True, "invalid"):
        with pytest.raises(vol.Invalid):
            schema({"scan_interval": 60, "reading_delay_minutes": delay})


@pytest.mark.parametrize("step", ["user", "reconfigure"])
@pytest.mark.parametrize(
    ("login", "options", "error"),
    [
        (True, {"nightscout_api": "sample"}, "cannot_connect"),
        (True, {"nightscout_url": "https://example.invalid"}, "cannot_connect"),
        (
            True,
            {"nightscout_url": "ftp://example.invalid", "nightscout_api": "sample"},
            "cannot_connect",
        ),
        (
            True,
            {"nightscout_url": "https://", "nightscout_api": "sample"},
            "cannot_connect",
        ),
        (
            True,
            {"nightscout_url": "invalid", "nightscout_api": "sample"},
            "cannot_connect",
        ),
        (False, {}, "invalid_auth"),
        (RuntimeError("private-sample"), {}, "unknown"),
    ],
)
async def test_validation_errors(flow, step, login, options, error, caplog):
    CarelinkClient.login.side_effect = [login]
    result = await getattr(flow, f"async_step_{step}")(
        {"scan_interval": 120, **options}
    )
    assert result["errors"] == {"base": error}
    CarelinkClient.close.assert_awaited_once()
    assert result["step_id"] == step
    assert ("cl_token" in result["data_schema"].schema) == (step == "user")
    assert "private-sample" not in caplog.text
    config_flow.NightscoutUploader.reachServer.assert_not_awaited()


async def test_nightscout_unreachable_closes_both_clients(flow):
    config_flow.NightscoutUploader.reachServer.return_value = False
    result = await flow.async_step_user(
        {
            "nightscout_url": "https://example.invalid",
            "nightscout_api": "sample",
            "scan_interval": 60,
        }
    )
    assert result["errors"] == {"base": "cannot_connect"}
    CarelinkClient.close.assert_awaited_once()
    config_flow.NightscoutUploader.close.assert_awaited_once()
