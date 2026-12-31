"""Config and options flows for Glow Statistics.

Every setting is on the Glow Statistics page (``panel.py``); Configure links to it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import GlowAuthError, GlowClient, GlowError
from .const import (
    CONF_HOME_NAME,
    CONF_SHOW_PANEL,
    CONF_STATISTIC_PREFIX,
    DOMAIN,
    FUELS,
    PANEL_URL_PATH,
)
from .homes import (
    PLAIN_VERSION,
    PREFIX_VERSION,
    async_check_name,
    async_get_memory,
    async_new_prefix,
    async_share_show_panel,
    entry_title,
    shows_panel,
)
from .settings import SettingsError

CREDENTIALS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): TextSelector(
            TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
        ),
    }
)

HOME_SCHEMA = vol.Schema({vol.Required(CONF_HOME_NAME): TextSelector()})


async def validate_login(hass, username: str, password: str) -> tuple[str, dict[str, str]]:
    """Log in and check the account has meters; returns (unique id, errors)."""
    client = GlowClient(async_get_clientsession(hass), username, password)
    try:
        await client.authenticate()
        resources = await client.get_resources()
    except GlowAuthError:
        return "", {"base": "invalid_auth"}
    except GlowError:
        return "", {"base": "cannot_connect"}
    if not any(r.classifier in {f.classifier for f in FUELS} for r in resources):
        return "", {"base": "no_meters"}
    return (client.account_id or username).lower(), {}


class GlowStatisticsConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for the Glow / Bright app login and, for every home after the first, a name."""

    VERSION = PREFIX_VERSION

    def __init__(self) -> None:
        self._login: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Credentials step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            unique_id, errors = await validate_login(
                self.hass, user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if not errors:
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                self._login = user_input
                if self._async_current_entries(include_ignore=False):
                    return await self.async_step_home()
                # The only home: the plain statistic IDs, unless this account had a name before.
                known = (await async_get_memory(self.hass)).get(unique_id)
                return self._create_home(known["name"], known["prefix"]) if known else self._create_home()
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(CREDENTIALS_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_home(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Name a further home. Its statistic IDs start with the name, to keep the homes apart."""
        account = self.unique_id or ""
        memory = await async_get_memory(self.hass)
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                name = async_check_name(self.hass, user_input[CONF_HOME_NAME])
                prefix = async_new_prefix(self.hass, memory, account, name)
            except SettingsError as err:
                errors[CONF_HOME_NAME] = err.key
            else:
                return self._create_home(name, prefix)
        elif known := memory.get(account):
            user_input = {CONF_HOME_NAME: known["name"]}
        return self.async_show_form(
            step_id="home",
            data_schema=self.add_suggested_values_to_schema(HOME_SCHEMA, user_input),
            description_placeholders={"username": self._login[CONF_USERNAME]},
            errors=errors,
        )

    def _create_home(self, name: str = "", prefix: str = "") -> ConfigFlowResult:
        """Create the entry. Only what differs from a plain first home is stored."""
        data: dict[str, Any] = dict(self._login)
        options: dict[str, Any] = {}
        if prefix:
            data[CONF_STATISTIC_PREFIX] = prefix
        if name:
            options[CONF_HOME_NAME] = name
        # The page is one for all homes: it stays hidden if it is.
        others = self._async_current_entries(include_ignore=False)
        if others and not any(shows_panel(e) for e in others):
            options[CONF_SHOW_PANEL] = False
        # Older versions can load a plain home, but must refuse one with a prefix (see homes.py).
        self.VERSION = PREFIX_VERSION if prefix else PLAIN_VERSION
        return self.async_create_entry(
            title=entry_title(self._login[CONF_USERNAME], name), data=data, options=options
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start re-authentication."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the new password."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            unique_id, errors = await validate_login(
                self.hass, entry.data[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if not errors:
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
                    )
                }
            ),
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> GlowStatisticsOptionsFlow:
        """Options flow."""
        return GlowStatisticsOptionsFlow()


class GlowStatisticsOptionsFlow(OptionsFlowWithReload):
    """Configure: the settings live on the Glow Statistics page; here only its sidebar switch."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Link to the page, and the switch that brings a hidden page back."""
        if user_input is not None:
            shown = bool(user_input[CONF_SHOW_PANEL])
            async_share_show_panel(self.hass, self.config_entry, shown)
            return self.async_create_entry(data={**self.config_entry.options, CONF_SHOW_PANEL: shown})
        shown = shows_panel(self.config_entry)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({vol.Required(CONF_SHOW_PANEL, default=shown): BooleanSelector()}),
            description_placeholders={"page_url": f"/{PANEL_URL_PATH}"},
        )
