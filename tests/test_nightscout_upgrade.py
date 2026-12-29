"""An upgrade alone must never select a new Nightscout destination."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components import carelink
from custom_components.carelink import config_flow
from custom_components.carelink.api import httpx
from custom_components.carelink.const import COORDINATOR, DOMAIN


@pytest.mark.parametrize("final_path", ["/family", "/Family"])
async def test_upgrade_waits_for_confirmed_destination(
    final_path, tmp_path, mock_recent_data, monkeypatch
):
    """Cover both choices with live coordinator polls and two simulated routes."""
    hass = HomeAssistant(str(tmp_path))
    monkeypatch.setattr(hass, "config_entries", MagicMock())
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = MagicMock(entry_id="sample", state=ConfigEntryState.SETUP_IN_PROGRESS)
    hass.config_entries.async_get_entry.return_value = entry
    entry.data = {
        "scan_interval": 60,
        "patientId": "selected",
        "nightscout_url": "https://example.invalid/Family",
        "nightscout_api": "private-example",
    }
    source = AsyncMock()
    source.get_recent_data.return_value = {
        "patientData": {
            **mock_recent_data,
            "clientTimeZoneName": "UTC",
            "conduitBatteryStatus": "NORMAL",
            "systemStatusMessage": "NORMAL",
            "pumpSuspended": False,
        }
    }
    monkeypatch.setattr(carelink, "async_migrate_entity_ids", MagicMock())
    monkeypatch.setattr(carelink, "create_client", lambda *_: source)
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json=[])

    async def session(self):
        if self._async_client is None:
            self._async_client = httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            )
        return self._async_client

    monkeypatch.setattr(carelink.NightscoutUploader, "async_client", session)
    flow = config_flow.ConfigFlow()
    flow.hass = hass
    flow.context = {"entry_id": "sample"}
    save = MagicMock()
    monkeypatch.setattr(flow, "async_update_reload_and_abort", save)
    try:
        assert await carelink.async_setup_entry(hass, entry)
        coord = hass.data[DOMAIN]["sample"][COORDINATOR]
        assert coord.last_update_success
        await coord.async_refresh()
        assert source.get_recent_data.await_count == 2
        assert calls == []
        registry = ir.async_get(hass)
        (issue,) = registry.issues.values()
        assert issue.translation_key == "confirm_nightscout"
        assert not any(
            value in json.dumps(issue.to_json())
            for value in ("example.invalid", "private-example", "Family", "sample")
        )
        await flow.async_step_reconfigure(
            {"scan_interval": 60, "enable_nightscout": True}
        )
        form = await flow.async_step_nightscout({})
        assert form["errors"]["base"] == "confirm_nightscout"
        save.assert_not_called()
        assert calls == []
        await flow.async_step_nightscout(
            {
                "nightscout_url": f"https://example.invalid{final_path}",
                "nightscout_api": "confirmed-example",
            }
        )
        assert calls == [("GET", final_path + "/api/v1/devicestatus.json")]
        assert await carelink.async_unload_entry(hass, entry)
        entry.data = save.call_args.kwargs["data"]
        assert await carelink.async_setup_entry(hass, entry)
        assert not registry.issues
        assert ("POST", final_path + "/api/v1/devicestatus") in calls
        assert ("POST", final_path + "/api/v1/entries") in calls
        assert all(path.startswith(final_path + "/") for _, path in calls)
    finally:
        if hass.data.get(DOMAIN, {}).get("sample"):
            await carelink.async_unload_entry(hass, entry)
        await hass.async_stop(force=True)
