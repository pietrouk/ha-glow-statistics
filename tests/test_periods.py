"""Sensors for yesterday, the last 30 days and last month."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from homeassistant.components.recorder.statistics import list_statistic_ids
from homeassistant.components.sensor import ATTR_STATE_CLASS
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.recorder import get_instance
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.glow_statistics.api import GlowResource
from custom_components.glow_statistics.periods import (
    LAST_30_DAYS,
    LAST_MONTH,
    PERIODS,
    YESTERDAY,
    PeriodTotals,
    period_days,
    uk_midnight,
)

from .conftest import ELEC, EXPORT, GAS, utc
from .test_export_override import OVERRIDE
from .test_panel import overview
from .test_statistics import settle, setup_integration

ELEC_SENSOR = "sensor.glow_statistics_electricity_"
EXPORT_SENSOR = "sensor.glow_statistics_electricity_export_"


def value(hass: HomeAssistant, entity_id: str) -> float | str:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state if state.state in ("unknown", "unavailable") else float(state.state)


@pytest.mark.parametrize(
    ("today", "yesterday", "first_of_30", "month"),
    [
        (date(2026, 7, 15), date(2026, 7, 14), date(2026, 6, 15), (date(2026, 6, 1), date(2026, 6, 30))),
        # The first of the month, and of the year.
        (date(2027, 1, 1), date(2026, 12, 31), date(2026, 12, 2), (date(2026, 12, 1), date(2026, 12, 31))),
        # Last month is shorter than this one; the 30 days start before it.
        (date(2027, 3, 1), date(2027, 2, 28), date(2027, 1, 30), (date(2027, 2, 1), date(2027, 2, 28))),
        (date(2028, 3, 31), date(2028, 3, 30), date(2028, 3, 1), (date(2028, 2, 1), date(2028, 2, 29))),
    ],
)
def test_period_days(today: date, yesterday: date, first_of_30: date, month: tuple[date, date]) -> None:
    assert period_days(YESTERDAY, today) == (yesterday, yesterday)
    assert period_days(LAST_30_DAYS, today) == (first_of_30, yesterday)
    assert period_days(LAST_MONTH, today) == month


async def test_sensors_match_the_overview(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client
) -> None:
    await setup_integration(hass, config_entry)
    assert value(hass, ELEC_SENSOR + "consumption_yesterday") == 12.0
    assert value(hass, ELEC_SENSOR + "cost_yesterday") == 3.44
    assert value(hass, ELEC_SENSOR + "consumption_last_30_days") == 360.0
    assert value(hass, ELEC_SENSOR + "cost_last_30_days") == 103.2
    assert value(hass, ELEC_SENSOR + "consumption_last_month") == 359.5
    assert value(hass, ELEC_SENSOR + "cost_last_month") == 102.58
    meters = {m["key"]: m for m in (await overview(hass, hass_ws_client))["meters"]}
    for key in ("electricity", "gas"):
        for period in PERIODS:
            shown = meters[key][period]
            for kind, field in (("consumption", "kwh"), ("cost", "cost")):
                state = hass.states.get(f"sensor.glow_statistics_{key}_{kind}_{period}")
                assert float(state.state) == shown[field]
                assert state.attributes["last_day"] == shown.get("last", shown.get("day"))
                assert state.attributes["complete"] is shown["complete"]

    cost = hass.states.get(ELEC_SENSOR + "cost_last_month")
    assert cost.name == "Glow Statistics Electricity Cost last month"
    assert cost.attributes["unit_of_measurement"] == "GBP"
    assert cost.attributes["device_class"] == "monetary"
    assert cost.attributes["first_day"] == "2026-06-01"
    assert cost.attributes["last_day"] == "2026-06-30"
    assert cost.attributes["days_with_readings"] == 30
    energy = hass.states.get(ELEC_SENSOR + "consumption_last_month")
    assert energy.attributes["unit_of_measurement"] == "kWh"
    assert energy.attributes["device_class"] == "energy"


async def test_no_statistics_of_totals_that_go_down(hass: HomeAssistant, summer_data, config_entry) -> None:
    """A state class would offer them to the Energy dashboard, which would count every change."""
    await setup_integration(hass, config_entry)
    listed = await get_instance(hass).async_add_executor_job(list_statistic_ids, hass)
    for period in PERIODS:
        for kind in ("consumption", "cost"):
            entity_id = f"{ELEC_SENSOR}{kind}_{period}"
            assert ATTR_STATE_CLASS not in hass.states.get(entity_id).attributes
            assert entity_id not in {s["statistic_id"] for s in listed}


async def test_late_readings_are_added(hass: HomeAssistant, summer_data, config_entry, freezer) -> None:
    """Yesterday grows, and is complete, once the rest of it arrives."""
    late = {t: v for t, v in summer_data.slots[ELEC].items() if t >= utc(2026, 7, 14, 6)}
    for slot in late:
        del summer_data.slots[ELEC][slot]
    await setup_integration(hass, config_entry)
    state = hass.states.get(ELEC_SENSOR + "consumption_yesterday")
    assert float(state.state) == 3.5  # 00:00 to 07:00 UK time
    assert state.attributes["complete"] is False
    assert hass.states.get(ELEC_SENSOR + "consumption_last_30_days").attributes["complete"] is False
    assert hass.states.get(ELEC_SENSOR + "consumption_last_month").attributes["complete"] is True
    assert hass.states.get("sensor.glow_statistics_gas_consumption_yesterday").attributes["complete"] is True

    summer_data.slots[ELEC].update(late)
    freezer.tick(timedelta(hours=1))
    await config_entry.runtime_data.async_refresh()
    await settle(hass)
    state = hass.states.get(ELEC_SENSOR + "consumption_yesterday")
    assert float(state.state) == 12.0
    assert state.attributes["complete"] is True
    assert value(hass, ELEC_SENSOR + "consumption_last_30_days") == 360.0


async def test_new_day_and_new_month(hass: HomeAssistant, fake_glow, config_entry, freezer) -> None:
    """At UK midnight every period moves on, before Glow is asked again."""
    freezer.move_to("2026-07-31 22:50:00+00:00")
    fake_glow.fill(ELEC, utc(2026, 6, 1), utc(2026, 7, 30, 23), 0.25)
    fake_glow.fill(ELEC, utc(2026, 7, 30, 23), utc(2026, 7, 31, 21), 0.5)
    await setup_integration(hass, config_entry)
    assert value(hass, ELEC_SENSOR + "consumption_yesterday") == 12.0
    assert value(hass, ELEC_SENSOR + "consumption_last_month") == 359.5

    fake_glow.reading_calls.clear()
    freezer.move_to("2026-07-31 23:00:00+00:00")
    async_fire_time_changed(hass)
    await settle(hass)
    assert not fake_glow.reading_calls
    state = hass.states.get(ELEC_SENSOR + "consumption_yesterday")
    assert state.attributes["last_day"] == "2026-07-31"
    assert float(state.state) == 22.0
    assert state.attributes["complete"] is False
    state = hass.states.get(ELEC_SENSOR + "consumption_last_month")
    assert (state.attributes["first_day"], state.attributes["last_day"]) == ("2026-07-01", "2026-07-31")
    assert float(state.state) == 30 * 12.0 + 22.0
    assert state.attributes["complete"] is False


async def test_kept_while_glow_is_down(hass: HomeAssistant, summer_data, config_entry) -> None:
    """They come from Home Assistant's own statistics, also right after a restart."""
    await setup_integration(hass, config_entry)
    summer_data.failing_resources = {ELEC, GAS}
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    assert value(hass, ELEC_SENSOR + "consumption_last_30_days") == 360.0
    state = hass.states.get(ELEC_SENSOR + "consumption_last_month")
    assert float(state.state) == 359.5
    assert state.attributes["complete"] is True


async def test_before_the_first_import(hass: HomeAssistant, fake_glow, config_entry) -> None:
    await setup_integration(hass, config_entry)
    state = hass.states.get(ELEC_SENSOR + "consumption_yesterday")
    assert state.state == "unknown"
    assert state.attributes["days_with_readings"] == 0


async def test_export(hass: HomeAssistant, summer_data, config_entry) -> None:
    """Export has kWh only, and earnings once an override prices it."""
    summer_data.resources.append(
        GlowResource(EXPORT, "electricity.export", "export", "kWh", "ve-1", "Home"),
    )
    summer_data.fill(EXPORT, utc(2026, 6, 1), utc(2026, 7, 15, 9), 0.1)
    await setup_integration(hass, config_entry)
    assert value(hass, EXPORT_SENSOR + "yesterday") == pytest.approx(4.8)
    assert value(hass, EXPORT_SENSOR + "last_30_days") == pytest.approx(144.0)
    assert hass.states.get(EXPORT_SENSOR + "earnings_last_30_days") is None

    hass.config_entries.async_update_entry(config_entry, options={"tariff_overrides": [OVERRIDE]})
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    assert value(hass, EXPORT_SENSOR + "earnings_yesterday") == pytest.approx(0.72)
    assert value(hass, EXPORT_SENSOR + "earnings_last_30_days") == pytest.approx(14 * 0.72)
    # The override starts after last month.
    assert value(hass, EXPORT_SENSOR + "earnings_last_month") == 0
    names = {e.entity_id: e.original_name for e in er.async_get(hass).entities.values()}
    assert names[EXPORT_SENSOR + "last_month"] == "Last month"
    assert names[EXPORT_SENSOR + "earnings_last_month"] == "Earnings last month"


async def test_changes_while_reading_are_not_missed(hass: HomeAssistant, summer_data, config_entry) -> None:
    """Many changes at once are one recalculation; one during a recalculation gets its own."""
    await setup_integration(hass, config_entry)
    totals = PeriodTotals(config_entry.runtime_data)
    runs = 0
    reading, go_on = asyncio.Event(), asyncio.Event()
    original = totals._async_update_data

    async def slow():
        nonlocal runs
        runs += 1
        reading.set()
        await go_on.wait()
        return await original()

    with patch.object(totals, "_async_update_data", slow):
        for _ in range(3):
            totals.async_recalculate()
        await reading.wait()
        assert runs == 1
        for _ in range(3):
            totals.async_recalculate()
        go_on.set()
        await settle(hass)
    assert runs == 2
    assert totals.data[0] == date(2026, 7, 15)
    assert uk_midnight(totals.data[0]) == utc(2026, 7, 14, 23)
