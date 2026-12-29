"""One CareLink login, with a permanent local number for each selection."""

from collections.abc import Callable, Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry

from .api import patient_key
from .const import PEOPLE

UPLOAD_FIELDS = (
    "nightscout_url",
    "nightscout_api",
    "nightscout_path_confirmed",
)
PERSON_FIELDS = ("patientId", "patient_key", *UPLOAD_FIELDS)


def redirect_check(
    entry: ConfigEntry | None, *, adding_person: bool = False
) -> Callable[[], bool]:
    """Permit redirects only for an unchanged single-person configuration."""
    original = entry.data if entry is not None else None

    def allowed() -> bool:
        # A reconfiguration can finish while the server is responding.
        if adding_person:
            return False
        return entry is None or (entry.data is original and PEOPLE not in entry.data)

    return allowed


def selected_people(config: Mapping[str, Any]) -> dict[str, dict]:
    """Convert the original selection only when the user adds a second person."""
    if PEOPLE in config:
        return config[PEOPLE]
    key = (
        patient_key(config["patientId"])
        if config.get("patientId")
        else config.get("patient_key")
    )
    if not key:
        return {}
    first = {"patient_key": key}
    for field in UPLOAD_FIELDS:
        if field in config:
            first[field] = config[field]
    return {"1": first}


def person_scope(entry_id: str, number: str) -> str:
    """Never reassign the original entity IDs and upload history to a new link."""
    return entry_id if number == "1" else f"{entry_id}_{number}"


def updated_settings(
    config: Mapping[str, Any],
    number: str | None,
    pending: dict,
    *,
    disable_uploads: bool,
) -> dict:
    """Bind the destination and its confirmation to one selection only."""
    data = dict(config)
    if number is not None and (PEOPLE in config or "patient_key" in pending):
        people = dict(selected_people(config))
        for field in PERSON_FIELDS:
            data.pop(field, None)
        person = dict(people.get(number, {}))
        if number not in people:
            data["next_person"] = int(number) + 1
        people[number] = person
        data[PEOPLE] = people
    else:
        person = data
    if disable_uploads or "nightscout_url" in pending:
        for field in UPLOAD_FIELDS:
            person.pop(field, None)
    for field, value in pending.items():
        target = person if field in PERSON_FIELDS else data
        target[field] = value
    return data
