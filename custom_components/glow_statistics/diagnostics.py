"""Diagnostics for Glow Statistics."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import CONF_EXCLUDED, CONF_HOME_NAME, CONF_STATISTIC_PREFIX, DOMAIN
from .coordinator import GlowConfigEntry
from .homes import statistic_prefix

TO_REDACT = {
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_STATISTIC_PREFIX,
    "token",
    "resource_id",
    "ve_id",
    "ve_name",
    "unique_id",
    "title",
}


def _without_home(value: Any, prefix: str) -> Any:
    """The same data with the home's name, which can be an address, taken out of statistic IDs."""
    if isinstance(value, dict):
        return {_without_home(k, prefix): _without_home(v, prefix) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_home(v, prefix) for v in value]
    if isinstance(value, str):
        return value.replace(f"{DOMAIN}:{prefix}_", f"{DOMAIN}:home_")
    return value


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: GlowConfigEntry) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data
    stored = await coordinator.async_stored()
    diagnostics = {
        "entry": async_redact_data(
            {"title": entry.title, "unique_id": entry.unique_id, "data": dict(entry.data)}, TO_REDACT
        ),
        "options": async_redact_data(dict(entry.options), {CONF_EXCLUDED, CONF_HOME_NAME}),
        "excluded": [s.key for s in coordinator.excluded],
        "resources": [async_redact_data(asdict(r), TO_REDACT) for r in coordinator.resources],
        "streams": [
            {"key": s.key, "classifier": s.fuel.classifier, "energy_id": s.energy_id, "cost_id": s.cost_id}
            for s in coordinator.streams
        ],
        "last_update_success": coordinator.last_update_success,
        "last_run": data.last_run.isoformat() if data and data.last_run else None,
        "results": {
            key: {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in asdict(r).items()}
            for key, r in (data.streams.items() if data else [])
        },
        "tariff_history": stored.get("tariff_history", {}),
    }
    prefix = statistic_prefix(entry)
    return _without_home(diagnostics, prefix) if prefix else diagnostics
