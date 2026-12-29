"""Entry setup, login file migration and cleanup."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components import carelink
from custom_components.carelink.api import (
    AUTH_FILE_PREFIX,
    LEGACY_AUTH_FILE,
    SHARED_AUTH_FILE,
)


@pytest.mark.parametrize(
    ("existing", "shared", "legacy", "expected"),
    [
        ("existing", "shared", "legacy", "existing"),
        (None, "shared", "legacy", "shared"),
        (None, None, "legacy", "legacy"),
        (None, None, None, None),
    ],
)
def test_migration_priority_and_preservation(
    tmp_path, existing, shared, legacy, expected
):
    target = tmp_path / f"{AUTH_FILE_PREFIX}_sample.json"
    sources = {tmp_path / SHARED_AUTH_FILE: shared, tmp_path / LEGACY_AUTH_FILE: legacy}
    for path, contents in {**sources, target: existing}.items():
        if contents:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)

    carelink._migrate_legacy_logindata(str(tmp_path), "sample")
    assert (target.read_text() if target.exists() else None) == expected
    for path, contents in sources.items():
        assert (path.read_text() if path.exists() else None) == contents


@pytest.mark.parametrize("fail_first_refresh", [False, True])
async def test_setup_and_unload(monkeypatch, tmp_path, fail_first_refresh):
    hass, entry = MagicMock(), MagicMock()
    hass.config.path.return_value = str(tmp_path)
    hass.data = {}
    hass.async_add_executor_job = AsyncMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(side_effect=[False, True])
    entry.entry_id = "sample"
    entry.data = {
        "cl_token": "test",
        "cl_refresh_token": "refresh",
        "cl_client_id": "id",
        "cl_client_secret": "secret",
        "cl_mag_identifier": "mag",
        "patientId": "selected",
        "nightscout_url": "https://example.invalid",
        "nightscout_api": "sample",
        "scan_interval": 60,
    }
    client, uploader, coordinator = AsyncMock(), AsyncMock(), AsyncMock()
    create = MagicMock(return_value=client)
    monkeypatch.setattr(carelink, "CarelinkClient", create)
    monkeypatch.setattr(
        carelink, "NightscoutUploader", MagicMock(return_value=uploader)
    )
    monkeypatch.setattr(
        carelink, "CarelinkCoordinator", MagicMock(return_value=coordinator)
    )

    if fail_first_refresh:
        coordinator.async_config_entry_first_refresh.side_effect = TimeoutError
        with pytest.raises(TimeoutError):
            await carelink.async_setup_entry(hass, entry)
        hass.config_entries.async_forward_entry_setups.assert_not_awaited()
        assert "sample" not in hass.data.get(carelink.DOMAIN, {})
        client.close.assert_awaited_once()
        uploader.close.assert_awaited_once()
        return

    assert await carelink.async_setup_entry(hass, entry)
    hass.async_add_executor_job.assert_awaited_once_with(
        carelink._migrate_legacy_logindata, str(tmp_path), "sample"
    )
    create.assert_called_once_with(
        "refresh",
        "test",
        "id",
        "secret",
        "mag",
        "selected",
        config_path=str(tmp_path),
        entry_id="sample",
    )
    coordinator.async_config_entry_first_refresh.assert_awaited_once()
    hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(
        entry, carelink.PLATFORMS
    )
    assert not await carelink.async_unload_entry(hass, entry)
    client.close.assert_not_awaited()
    uploader.close.assert_not_awaited()
    assert await carelink.async_unload_entry(hass, entry)
    assert "sample" not in hass.data[carelink.DOMAIN]
    client.close.assert_awaited_once()
    uploader.close.assert_awaited_once()
