"""Verify the discovery metadata Home Assistant loads for CareLink."""

from unittest.mock import MagicMock

from homeassistant.loader import Integration

import custom_components


def test_marketplace_metadata():
    integration = Integration.resolve_from_root(
        MagicMock(), custom_components, "carelink"
    )

    assert integration is not None
    assert integration.domain == "carelink"
    assert integration.config_flow
    assert integration.iot_class == "cloud_polling"
    # Older supported Core versions load the fields without exposing properties.
    assert integration.manifest["categories"] == ["health_wellbeing"]
    assert integration.manifest["connectivity"] == ["cloud", "network"]
    if hasattr(Integration, "categories"):
        assert integration.categories == ["health_wellbeing"]
    if hasattr(Integration, "connectivity"):
        assert integration.connectivity == ["cloud", "network"]
