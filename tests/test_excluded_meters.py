"""Meters switched off in the settings: not imported, not counted, and nobody else is renumbered."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.glow_statistics.api import GlowResource
from custom_components.glow_statistics.diagnostics import async_get_config_entry_diagnostics
from custom_components.glow_statistics.settings import SettingsError, check_options

from .conftest import ELEC, GAS, FakeGlow, utc
from .test_panel import messages, overview
from .test_statistics import hourly, settle, setup_integration

GHOST = "res-ghost"
OPTIONS = {"scan_interval": 60, "lookback_days": 10, "backfill_days": 1830, "show_panel": True}


@pytest.fixture
def ghost(summer_data: FakeGlow) -> FakeGlow:
    """A second gas meter that Glow lists before the real one and that only ever reads zero."""
    summer_data.resources.insert(0, GlowResource(GHOST, "gas.consumption", "gas", "kWh", "ve-0", "Old"))
    summer_data.slots[GHOST] = {}
    summer_data.fill(GHOST, utc(2026, 6, 1), utc(2026, 7, 15, 9), 0.0)
    summer_data.fill(GHOST, utc(2026, 6, 1), utc(2026, 6, 1, 1), 0.1)
    summer_data.tariffs[GHOST] = summer_data.tariffs[GAS]
    return summer_data


async def send(client, message: dict) -> dict:
    await client.send_json_auto_id(message)
    return await client.receive_json()


async def switch_off(hass: HomeAssistant, client, *resource_ids: str) -> dict:
    options = {**OPTIONS, "excluded_meters": list(resource_ids)}
    response = await send(client, {"type": "glow_statistics/save_settings", "options": options})
    await settle(hass)
    return response


def devices(hass: HomeAssistant, entry) -> set[str]:
    found = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return {d.name for d in found}


async def test_ghost_meter_is_left_out(
    hass: HomeAssistant, ghost, config_entry, hass_ws_client, freezer
) -> None:
    await setup_integration(hass, config_entry)
    client = await hass_ws_client(hass)

    # The ghost is "Gas" and the real meter "Gas (2)"; its standing charge is counted.
    before = {m["title"]: m for m in (await overview(hass, hass_ws_client))["meters"]}
    assert before["Gas"]["last_30_days"]["cost"] == pytest.approx(30 * 0.30)
    settings = (await send(client, {"type": "glow_statistics/settings"}))["result"]
    assert settings["options"]["excluded_meters"] == []
    assert [(m["id"], m["title"], m["statistic_id"]) for m in settings["meters"]] == [
        (ELEC, "Electricity", "glow_statistics:electricity_consumption"),
        (GHOST, "Gas", "glow_statistics:gas_consumption"),
        (GAS, "Gas (2)", "glow_statistics:gas_consumption_2"),
    ]
    assert settings["meters"][2]["latest"] == "2026-07-15T09:00:00+00:00"
    real = await hourly(hass, "glow_statistics:gas_consumption_2")

    response = await switch_off(hass, client, GHOST)
    assert response["success"], response
    assert response["result"]["reloading"] is True
    assert config_entry.options["excluded_meters"] == [GHOST]
    lines = messages(config_entry)
    assert "Settings changed on this page: gas switched off." in lines
    assert (
        "Started: logged in to Bright and found electricity and gas (2). Switched off in Settings: gas."
        in lines
    )

    # Gone from the Overview and the devices; the real meter keeps its name and statistics.
    after = {m["title"]: m for m in (await overview(hass, hass_ws_client))["meters"]}
    assert set(after) == {"Electricity", "Gas (2)"}
    assert after["Gas (2)"]["last_30_days"] == before["Gas (2)"]["last_30_days"]
    assert devices(hass, config_entry) == {"Glow Statistics Electricity", "Glow Statistics Gas (2)"}
    assert hass.states.get("sensor.glow_statistics_gas_consumption_today") is None
    assert await hourly(hass, "glow_statistics:gas_consumption_2") == real

    # Glow isn't asked about it any more, and it is still listed in the settings.
    ghost.reading_calls.clear()
    ghost.catchups.clear()
    await config_entry.runtime_data.async_refresh()
    await settle(hass)
    assert GAS in {rid for rid, _, _ in ghost.reading_calls}
    assert GHOST not in {rid for rid, _, _ in ghost.reading_calls}
    assert GHOST not in ghost.catchups
    settings = (await send(client, {"type": "glow_statistics/settings"}))["result"]
    assert [m["id"] for m in settings["meters"]] == [ELEC, GHOST, GAS]

    diag = await async_get_config_entry_diagnostics(hass, config_entry)
    assert GHOST not in str(diag)
    assert diag["excluded"] == ["gas"]

    response = await switch_off(hass, client)  # none: switched on again
    assert response["success"], response
    assert "Settings changed on this page: gas switched on." in messages(config_entry)
    assert "Glow Statistics Gas" in devices(hass, config_entry)


async def test_switched_on_again(hass: HomeAssistant, ghost, config_entry, hass_ws_client, freezer) -> None:
    """The gap is filled, also when it is longer than the look-back, and entity IDs come back."""
    await setup_integration(hass, config_entry)
    client = await hass_ws_client(hass)
    registry = er.async_get(hass)
    registry.async_update_entity(
        "sensor.glow_statistics_gas_2_consumption_today", new_entity_id="sensor.my_gas_today"
    )
    await switch_off(hass, client, GAS)
    assert registry.async_get("sensor.my_gas_today") is None

    freezer.move_to("2026-08-10 10:20:00+00:00")
    ghost.fill(ELEC, utc(2026, 7, 15, 9), utc(2026, 8, 10, 9), 0.25)
    ghost.fill(GAS, utc(2026, 7, 15, 9), utc(2026, 8, 10, 9), 1.0)
    hass.config_entries.async_update_entry(config_entry, options={**OPTIONS, "excluded_meters": []})
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    rows = await hourly(hass, "glow_statistics:gas_consumption_2")
    first, last = min(rows), max(rows)
    assert last == utc(2026, 8, 10, 8)
    assert len(rows) == (last - first).total_seconds() / 3600 + 1
    assert rows[last] == pytest.approx(2.0 * len(rows))
    assert registry.async_get("sensor.my_gas_today") is not None


async def test_every_meter_cannot_be_switched_off(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client
) -> None:
    await setup_integration(hass, config_entry)
    client = await hass_ws_client(hass)
    response = await switch_off(hass, client, ELEC, GAS)
    assert not response["success"]
    assert response["error"]["message"] == "Keep at least one meter switched on."
    assert config_entry.options == {}


async def test_only_the_switched_off_meter_is_left(hass: HomeAssistant, summer_data, config_entry) -> None:
    """Glow stops listing the other meter: the page says why nothing is imported."""
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(config_entry, options={"excluded_meters": [GAS]})
    summer_data.resources = [r for r in summer_data.resources if r.resource_id == GAS]
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await settle(hass)
    assert "Started: logged in to Bright, but every meter is switched off in Settings." in messages(
        config_entry
    )


def test_check_options() -> None:
    assert check_options(OPTIONS)["excluded_meters"] == []
    # Not running, so the account's meters aren't known: the choice is kept as it is.
    assert check_options({**OPTIONS, "excluded_meters": ["b", "a", "b"]})["excluded_meters"] == ["a", "b"]
    for bad in ("a", [1], {"a": 1}):
        with pytest.raises(SettingsError, match="The list of meters could not be read"):
            check_options({**OPTIONS, "excluded_meters": bad})
