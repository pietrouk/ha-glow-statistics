"""What the Overview of the Glow Statistics page shows, worked out on the server.

Use and cost over yesterday, the last 30 days and last month come from the long-term statistics
(see periods.py). Today's figures and the prices now are the integration's sensors, which the page
reads straight from Home Assistant's states, so they update as soon as the sensors do.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import CONF_OVERRIDES, DOMAIN, TARIFF_TZ
from .coordinator import GlowConfigEntry, GlowCoordinator, Stream
from .octopus import REGIONS
from .periods import LAST_30_DAYS, LAST_MONTH, YESTERDAY, Daily, Total, async_daily, period_total
from .tariffs import TariffResolver, overrides_for

QUIET_DAYS = 3  # a meter this long without readings shows a note instead of its figures
SUBTITLES = {
    "electricity": "bought from the grid",
    "gas": "gas used",
    "electricity_export": "sold to the grid",
}
SENSOR_KEYS = ("consumption_today", "cost_today", "unit_rate", "standing_charge", "last_reading")


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _iso(when: datetime | None) -> str | None:
    return when.isoformat() if when else None


def _entities(hass: HomeAssistant, entry: GlowConfigEntry, stream: Stream) -> dict[str, str]:
    """The stream's enabled sensors, by kind."""
    registry = er.async_get(hass)
    found: dict[str, str] = {}
    for key in SENSOR_KEYS:
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.unique_id}_{stream.key}_{key}")
        reg = registry.async_get(entity_id) if entity_id else None
        if entity_id and reg is not None and not reg.disabled:
            found[key] = entity_id
    return found


def _period(total: Total) -> dict[str, Any]:
    return {
        "first": total.first.isoformat(),
        "last": total.last.isoformat(),
        "kwh": total.kwh,
        "cost": total.cost,
        "days": total.days,
        "length": total.length,
        "complete": total.complete,
    }


def _meter(
    coordinator: GlowCoordinator,
    stream: Stream,
    entities: dict[str, str],
    daily: Daily,
    today: date,
    now: datetime,
) -> dict[str, Any]:
    data = coordinator.data.streams.get(stream.key) if coordinator.data else None
    failed = coordinator.data.failed.get(stream.key) if coordinator.data else None
    latest = data.last_reading if data else None
    yesterday = period_total(stream, daily, YESTERDAY, today, latest)
    overrides = overrides_for(
        coordinator.config_entry.options.get(CONF_OVERRIDES, []), stream.fuel.tariff_fuel or ""
    )
    resolver = TariffResolver(overrides, [])
    prices_today = resolver.for_day(today)
    override_today = prices_today is not None
    octopus = override.octopus if (override := resolver.override_for(today)) else None
    if latest is None:
        state = "waiting"
    elif now - latest > timedelta(days=QUIET_DAYS):
        state = "quiet"
    elif failed:
        state = "failed"
    else:
        state = "arriving"
    return {
        "key": stream.key,
        "title": stream.title,
        "subtitle": SUBTITLES.get(stream.fuel.key, ""),
        "kind": "export" if stream.fuel.export else stream.fuel.key,
        "entities": entities,
        "latest": _iso(latest),
        "state": state,
        "failed": failed,
        "missing_half_hours": data.missing_half_hours if data else None,
        "yesterday": {
            "day": yesterday.last.isoformat(),
            "kwh": yesterday.kwh,
            "cost": yesterday.cost,
            "complete": yesterday.complete,
        },
        LAST_30_DAYS: _period(period_total(stream, daily, LAST_30_DAYS, today, latest)),
        LAST_MONTH: _period(period_total(stream, daily, LAST_MONTH, today, latest)),
        "price_source": "override"
        if override_today
        else ("glow" if stream.cost_id and stream.fuel.glow_tariff else None),
        # Today's override's Octopus Agile tariff, if it follows one.
        "octopus": {
            "product": octopus.product,
            "region": octopus.region,
            "region_name": REGIONS.get(octopus.region, octopus.region),
        }
        if octopus
        else None,
        # Today's override's time-of-day rates (UK clock time); its unit rate covers the rest.
        "time_rates": [
            {"from": _hhmm(t.start), "to": _hhmm(t.end), "unit_rate": t.unit_rate}
            for t in (prices_today.time_rates if prices_today else ())
        ],
    }


def _connection(coordinator: GlowCoordinator, now: datetime) -> dict[str, Any]:
    error = coordinator.last_error
    permissions = [
        {"fuel": fuel, "verified": consent.verified, "valid_until": _iso(consent.valid_until)}
        for fuel, consent in sorted(coordinator.permissions(now).items())
    ]
    return {
        "busy": coordinator.busy,
        "auth_failed": coordinator.auth_failed,
        "last_attempt": _iso(coordinator.last_attempt),
        "last_success": _iso(coordinator.last_success),
        "last_error": {"when": error[0].isoformat(), "message": error[1]} if error else None,
        "next_check": _iso(coordinator.next_check),
        "interval_minutes": int(coordinator.update_interval.total_seconds() // 60)
        if coordinator.update_interval
        else None,
        "sign_in_until": _iso(coordinator.client.token_expires),
        "permissions": permissions,
        "permissions_checked": _iso(coordinator.consents_checked),
    }


async def async_overview(hass: HomeAssistant, entry: GlowConfigEntry) -> dict[str, Any]:
    """Everything the Overview tab shows for one home."""
    coordinator = entry.runtime_data
    now = dt_util.utcnow()
    today = now.astimezone(TARIFF_TZ).date()
    daily = await async_daily(hass, coordinator.streams, today)
    meters = [
        _meter(coordinator, stream, _entities(hass, entry, stream), daily, today, now)
        for stream in coordinator.streams
    ]
    return {
        "loaded": True,
        "now": now.isoformat(),
        "time_zone": str(TARIFF_TZ),
        "meters": meters,
        "connection": _connection(coordinator, now),
        "activity": coordinator.activity.newest_first(),
    }
