"""Entry setup, login file migration and cleanup."""

import json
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
async def test_migration_priority_and_preservation(
    tmp_path, mock_token_data, existing, shared, legacy, expected
):
    target = tmp_path / f"{AUTH_FILE_PREFIX}_sample.json"
    sources = {tmp_path / SHARED_AUTH_FILE: shared, tmp_path / LEGACY_AUTH_FILE: legacy}
    for path, contents in {**sources, target: existing}.items():
        if contents:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({**mock_token_data, "client_id": contents}))

    client = carelink.create_client({}, str(tmp_path), "sample")
    await client._process_token_file(str(target))
    assert (
        json.loads(target.read_text())["client_id"] if target.exists() else None
    ) == expected
    for path, contents in sources.items():
        assert (
            json.loads(path.read_text())["client_id"] if path.exists() else None
        ) == contents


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
    migrate = MagicMock()
    monkeypatch.setattr(carelink, "async_migrate_entity_ids", migrate)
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
        migrate.assert_not_called()
        hass.config_entries.async_forward_entry_setups.assert_not_awaited()
        assert "sample" not in hass.data.get(carelink.DOMAIN, {})
        client.close.assert_awaited_once()
        uploader.close.assert_awaited_once()
        return

    assert await carelink.async_setup_entry(hass, entry)
    migrate.assert_called_once_with(coordinator)
    create.assert_called_once_with(
        "refresh",
        "test",
        "id",
        "secret",
        "mag",
        "selected",
        config_path=str(tmp_path),
        entry_id="sample",
        selected_key=None,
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


@pytest.mark.parametrize("method", ["upload", "manual", "shared"])
async def test_setup_transfers_only_validated_credentials_and_removes_private_files(
    monkeypatch, tmp_path, mock_token_data, method
):
    from homeassistant.core import HomeAssistant

    hass = HomeAssistant(str(tmp_path))
    monkeypatch.setattr(hass, "config_entries", MagicMock())
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = MagicMock(
        entry_id="sample",
        data={
            "login_source": method,
            "login_data": mock_token_data,
            "scan_interval": 60,
        },
    )

    def update(target, *, data):
        target.data = data

    hass.config_entries.async_update_entry.side_effect = update
    monkeypatch.setattr(carelink, "async_migrate_entity_ids", MagicMock())
    coordinator = AsyncMock()
    monkeypatch.setattr(
        carelink, "CarelinkCoordinator", MagicMock(return_value=coordinator)
    )
    files = [
        tmp_path / name
        for name in (
            SHARED_AUTH_FILE,
            LEGACY_AUTH_FILE,
            "carelink_logindata_other.json",
            "carelink_ns_dedup_other.json",
        )
    ]
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("unchanged")
    assert await carelink.async_setup_entry(hass, entry)
    target = tmp_path / "carelink_logindata_sample.json"
    assert json.loads(target.read_text()) == mock_token_data
    assert target.stat().st_mode & 0o077 == 0
    assert entry.data == {"login_source": method, "scan_interval": 60}
    dedup = tmp_path / "carelink_ns_dedup_sample.json"
    dedup.write_text("{}")
    assert await carelink.async_unload_entry(hass, entry)
    assert target.exists() and dedup.exists()
    await carelink.async_remove_entry(hass, entry)
    assert not target.exists() and not dedup.exists()
    assert all(f.read_text() == "unchanged" for f in files)
