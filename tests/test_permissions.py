"""Until when Glow may read each meter: sensors, and an alert in Repairs before it runs out."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.glow_statistics.api import GlowConsent, GlowResource
from custom_components.glow_statistics.coordinator import current_consents

from .conftest import EXPORT, GAS, utc
from .test_panel import overview
from .test_statistics import settle, setup_integration

ELEC_SENSOR = "sensor.glow_statistics_electricity_permission_valid_until"
GAS_SENSOR = "sensor.glow_statistics_gas_permission_valid_until"
FAR = utc(2027, 7, 9, 22, 59, 59)


def alerts(hass: HomeAssistant, entry) -> dict[str, ir.IssueEntry]:
    """Active Repairs issues, by kind and fuel ("ending_gas")."""
    return {
        issue_id.removeprefix("permission_").removesuffix(f"_{entry.entry_id}"): issue
        for (domain, issue_id), issue in ir.async_get(hass).issues.items()
        if domain == "glow_statistics" and issue.active
    }


def until(hass: HomeAssistant, entity_id: str) -> datetime:
    return datetime.fromisoformat(hass.states.get(entity_id).state)


async def next_check(hass: HomeAssistant, entry, freezer, when: str) -> None:
    freezer.move_to(when)
    await entry.runtime_data.async_refresh()
    await settle(hass)


async def test_sensors(hass: HomeAssistant, summer_data, config_entry, freezer) -> None:
    summer_data.consents = [GlowConsent("mpan", True, FAR), GlowConsent("mprn", True, utc(2027, 1, 1))]
    await setup_integration(hass, config_entry)
    assert until(hass, ELEC_SENSOR) == FAR
    assert until(hass, GAS_SENSOR) == utc(2027, 1, 1)
    state = hass.states.get(ELEC_SENSOR)
    assert state.attributes["device_class"] == "timestamp"
    assert state.attributes["friendly_name"] == "Glow Statistics Electricity Permission valid until"
    assert alerts(hass, config_entry) == {}

    # The date still holds while Glow can't be reached.
    summer_data.connection_error = True
    freezer.tick(timedelta(hours=2))
    await config_entry.runtime_data.async_refresh()
    await settle(hass)
    assert hass.states.get("sensor.glow_statistics_gas_latest_reading").state == "unavailable"
    assert until(hass, GAS_SENSOR) == utc(2027, 1, 1)


async def test_unknown_without_a_date(hass: HomeAssistant, summer_data, config_entry) -> None:
    summer_data.consents = [GlowConsent("mpan", True, None)]
    await setup_integration(hass, config_entry)
    assert hass.states.get(ELEC_SENSOR).state == "unknown"
    assert hass.states.get(GAS_SENSOR).state == "unknown"
    assert alerts(hass, config_entry) == {}


async def test_alert_before_and_after_the_end(
    hass: HomeAssistant, summer_data, config_entry, freezer
) -> None:
    """Nothing 31 days ahead, a warning from 30 days, an error once it ended, gone when renewed."""
    ends = utc(2026, 8, 15, 12)
    summer_data.consents = [GlowConsent("mpan", True, FAR), GlowConsent("mprn", True, ends)]
    await setup_integration(hass, config_entry)  # 15 July: 31 days left
    assert alerts(hass, config_entry) == {}

    await next_check(hass, config_entry, freezer, "2026-07-17 10:20:00+00:00")
    found = alerts(hass, config_entry)
    assert set(found) == {"ending_gas"}
    assert found["ending_gas"].severity is ir.IssueSeverity.WARNING
    assert found["ending_gas"].translation_placeholders == {"fuel": "gas", "date": "15 Aug 2026"}

    # Ignored in Repairs: it stays ignored after a restart of the integration.
    ir.async_ignore_issue(hass, "glow_statistics", f"permission_ending_gas_{config_entry.entry_id}", True)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    assert alerts(hass, config_entry)["ending_gas"].dismissed_version is not None

    # Ended, and Glow no longer calls it verified: a new alert, although the first was ignored.
    summer_data.consents = [GlowConsent("mpan", True, FAR), GlowConsent("mprn", False, ends)]
    await next_check(hass, config_entry, freezer, "2026-08-16 10:20:00+00:00")
    found = alerts(hass, config_entry)
    assert set(found) == {"ended_gas"}
    assert found["ended_gas"].severity is ir.IssueSeverity.ERROR
    assert found["ended_gas"].dismissed_version is None
    assert until(hass, GAS_SENSOR) == ends

    summer_data.consents.append(GlowConsent("mprn", True, FAR))
    await next_check(hass, config_entry, freezer, "2026-08-17 11:20:00+00:00")
    assert alerts(hass, config_entry) == {}
    assert until(hass, GAS_SENSOR) == FAR


async def test_alert_goes_with_the_integration(hass: HomeAssistant, summer_data, config_entry) -> None:
    summer_data.consents = [GlowConsent("mpan", True, utc(2026, 7, 20))]
    await setup_integration(hass, config_entry)
    assert set(alerts(hass, config_entry)) == {"ending_electricity"}
    await hass.config_entries.async_set_disabled_by(config_entry.entry_id, ConfigEntryDisabler.USER)
    await settle(hass)
    assert alerts(hass, config_entry) == {}
    await hass.config_entries.async_set_disabled_by(config_entry.entry_id, None)
    await settle(hass)
    assert set(alerts(hass, config_entry)) == {"ending_electricity"}
    await hass.config_entries.async_remove(config_entry.entry_id)
    await settle(hass)
    assert alerts(hass, config_entry) == {}


async def test_no_alert_for_a_fuel_that_is_switched_off(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client
) -> None:
    summer_data.consents = [GlowConsent("mpan", True, FAR), GlowConsent("mprn", False, utc(2026, 7, 1))]
    await setup_integration(hass, config_entry)
    assert set(alerts(hass, config_entry)) == {"ended_gas"}
    hass.config_entries.async_update_entry(config_entry, options={"excluded_meters": [GAS]})
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    assert alerts(hass, config_entry) == {}
    assert hass.states.get(GAS_SENSOR) is None
    permissions = (await overview(hass, hass_ws_client))["connection"]["permissions"]
    assert [p["fuel"] for p in permissions] == ["electricity"]


async def test_one_sensor_per_permission(hass: HomeAssistant, summer_data, config_entry) -> None:
    """Export is read under the electricity permission, and a second gas meter shares gas's."""
    summer_data.resources += [
        GlowResource(EXPORT, "electricity.export", "export", "kWh", "ve-1", "Home"),
        GlowResource("res-gas-2", "gas.consumption", "gas", "kWh", "ve-2", "Old"),
    ]

    def sensors() -> set[str]:
        entries = er.async_entries_for_config_entry(er.async_get(hass), config_entry.entry_id)
        return {e.entity_id for e in entries if e.unique_id.endswith("_permission_until")}

    await setup_integration(hass, config_entry)
    assert sensors() == {ELEC_SENSOR, GAS_SENSOR}
    # It moves to the second gas meter while the first is switched off, and back.
    for excluded, expected in (
        ([GAS], {ELEC_SENSOR, "sensor.glow_statistics_gas_2_permission_valid_until"}),
        ([], {ELEC_SENSOR, GAS_SENSOR}),
    ):
        hass.config_entries.async_update_entry(config_entry, options={"excluded_meters": excluded})
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await settle(hass)
        assert sensors() == expected


@pytest.mark.parametrize(
    ("consents", "expected"),
    [
        # A current permission wins over old records, whatever the order.
        ([("mprn", False, utc(2026, 1, 1)), ("mprn", True, FAR)], FAR),
        ([("mprn", True, FAR), ("mprn", False, utc(2026, 1, 1))], FAR),
        # Only old records: the newest says when it ended.
        ([("mprn", False, utc(2025, 1, 1)), ("mprn", False, utc(2026, 1, 1))], utc(2026, 1, 1)),
        # Never given.
        ([("mprn", False, None)], None),
    ],
)
def test_which_permission_counts(consents, expected) -> None:
    found = current_consents([GlowConsent(*c) for c in consents], utc(2026, 7, 15))
    assert (found["gas"].valid_until if "gas" in found else None) == expected
