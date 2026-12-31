"""More than one home: a config entry per Bright account, each with its own statistics.

The first home has the plain statistic IDs (``glow_statistics:electricity_consumption``). Every
further home gets a name when it is added, and its statistic IDs start with that name
(``glow_statistics:mums_house_electricity_consumption``), so two homes never write to the same
statistic. That start never changes: renaming a home only changes what is shown.
"""

from __future__ import annotations

import hashlib
from typing import Any, TypedDict

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.singleton import singleton
from homeassistant.helpers.storage import Store
from homeassistant.util import slugify

from .const import CONF_HOME_NAME, CONF_SHOW_PANEL, CONF_STATISTIC_PREFIX, DEFAULT_SHOW_PANEL, DOMAIN, NAME
from .settings import SettingsError

MAX_NAME_LENGTH = 40
UNNAMED_HOME = "My home"  # shown for the first home while it has no name
# Config entry versions. Versions before 1.5.0 know nothing about statistic prefixes and would write
# a further home's readings into the first home's statistics, so they must refuse its entry.
PLAIN_VERSION = 1
PREFIX_VERSION = 2


def home_name(entry: ConfigEntry) -> str:
    """The home's name; "" for a first home that was never given one."""
    return entry.options.get(CONF_HOME_NAME, "")


def home_label(entry: ConfigEntry) -> str:
    """The home's name, or what to call it without one."""
    return home_name(entry) or UNNAMED_HOME


def statistic_prefix(entry: ConfigEntry) -> str:
    """What this home's statistic IDs start with; "" for the first home."""
    return entry.data.get(CONF_STATISTIC_PREFIX, "")


def entry_title(username: str, name: str) -> str:
    """The entry's title, which Home Assistant shows when it asks to log in again."""
    return f"{name or NAME} ({username})"


def shows_panel(entry: ConfigEntry) -> bool:
    """Whether the page should be in the sidebar (on unless turned off)."""
    return bool(entry.options.get(CONF_SHOW_PANEL, DEFAULT_SHOW_PANEL))


@callback
def async_homes(hass: HomeAssistant) -> list[ConfigEntry]:
    """The homes in the order they were added. Disabled ones only count if there is nothing else."""
    entries = hass.config_entries.async_entries(DOMAIN, include_ignore=False)
    return [e for e in entries if e.disabled_by is None] or entries


@callback
def async_check_name(hass: HomeAssistant, raw: Any, entry: ConfigEntry | None = None) -> str:
    """A home's name, cleaned up. ``entry`` is the home being renamed, None for a new one."""
    name = " ".join(str(raw or "").split())
    if not name or len(name) > MAX_NAME_LENGTH or not any(c.isalnum() for c in name):
        raise SettingsError(
            CONF_HOME_NAME,
            "invalid_name",
            f"Enter a name with letters or numbers, up to {MAX_NAME_LENGTH} characters.",
        )
    others = [
        e
        for e in hass.config_entries.async_entries(DOMAIN, include_ignore=False)
        if entry is None or e.entry_id != entry.entry_id
    ]
    if name.casefold() in {home_label(e).casefold() for e in others}:
        raise SettingsError(CONF_HOME_NAME, "name_taken", "Another home already has that name.")
    return name


def prefix_for(name: str) -> str:
    """The start of a new home's statistic IDs: "Mum's house" becomes "mums_house"."""
    return slugify(name.replace("'", "").replace("\u2019", ""))


@callback
def async_share_show_panel(hass: HomeAssistant, entry: ConfigEntry, shown: bool) -> None:
    """The page is one for all homes, so showing or hiding it for ``entry`` goes for the others too."""
    for other in hass.config_entries.async_entries(DOMAIN, include_ignore=False):
        if other.entry_id != entry.entry_id and shows_panel(other) != shown:
            hass.config_entries.async_update_entry(other, options={**other.options, CONF_SHOW_PANEL: shown})
            hass.config_entries.async_schedule_reload(other.entry_id)


class KnownHome(TypedDict):
    """What is remembered about an account."""

    prefix: str
    name: str


class HomeMemory:
    """Which statistics belong to which Bright account, also after its home was deleted.

    Home Assistant keeps the statistics of a deleted home. Adding the same account again must carry
    on with them, and another account must never get them. Accounts are kept as a hash.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, KnownHome]] = Store(hass, 1, f"{DOMAIN}.homes")
        self._known: dict[str, KnownHome] = {}

    async def async_load(self) -> None:
        self._known = await self._store.async_load() or {}

    @staticmethod
    def _key(account: str) -> str:
        return hashlib.sha256(account.encode()).hexdigest()[:16]

    def get(self, account: str) -> KnownHome | None:
        """The home this account had before."""
        return self._known.get(self._key(account))

    def is_used(self, prefix: str, account: str) -> bool:
        """Whether another account has statistics with this prefix."""
        key = self._key(account)
        return any(known["prefix"] == prefix for other, known in self._known.items() if other != key)

    async def async_remember(self, entry: ConfigEntry) -> None:
        """Keep a home's prefix and name."""
        if entry.unique_id is None:
            return
        home = KnownHome(prefix=statistic_prefix(entry), name=home_name(entry))
        if self.get(entry.unique_id) != home:
            self._known[self._key(entry.unique_id)] = home
            await self._store.async_save(self._known)


@singleton(f"{DOMAIN}_home_memory", async_=True)
async def async_get_memory(hass: HomeAssistant) -> HomeMemory:
    """The one memory all homes share, loaded once."""
    memory = HomeMemory(hass)
    await memory.async_load()
    return memory


@callback
def async_new_prefix(hass: HomeAssistant, memory: HomeMemory, account: str, name: str) -> str:
    """The statistic prefix for a home that is being added next to others."""
    used = {statistic_prefix(e) for e in hass.config_entries.async_entries(DOMAIN, include_ignore=False)}
    known = memory.get(account)
    if known is not None and known["prefix"] not in used:
        return known["prefix"]  # the same account again: carry on with its statistics
    prefix = prefix_for(name)
    if prefix in used or memory.is_used(prefix, account):
        raise SettingsError(
            CONF_HOME_NAME, "name_used", "There are already statistics of another home under that name."
        )
    return prefix
