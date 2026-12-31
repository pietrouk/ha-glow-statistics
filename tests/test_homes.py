"""More than one home: separate statistics, devices, settings and alerts, and one page for all."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata, valid_statistic_id
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.glow_statistics.api import GlowConsent, GlowResource, GlowTariff
from custom_components.glow_statistics.const import DOMAIN
from custom_components.glow_statistics.coordinator import build_streams
from custom_components.glow_statistics.diagnostics import async_get_config_entry_diagnostics
from custom_components.glow_statistics.homes import prefix_for

from .conftest import ELEC, GAS, FakeGlow, utc
from .test_panel import messages, panel
from .test_statistics import hourly, settle, setup_integration

ME = "me@example.com"
MUM = "mum@example.com"
OTHER = "other@example.com"
MUM_ELEC = "res-mum-elec"
PLAIN = "glow_statistics:electricity_consumption"
MUMS = "glow_statistics:mums_house_electricity_consumption"
OPTIONS = {"scan_interval": 60, "lookback_days": 10, "backfill_days": 1830, "show_panel": True}


def account(name: str, resource_id: str, per_half_hour: float) -> FakeGlow:
    """A Bright account with one electricity meter."""
    fake = FakeGlow()
    fake.account_id = name
    fake.resources = [GlowResource(resource_id, "electricity.consumption", "e", "kWh", f"ve-{name}", "Home")]
    fake.slots = {resource_id: {}}
    fake.fill(resource_id, utc(2026, 6, 1), utc(2026, 7, 15, 9), per_half_hour)
    fake.tariffs = {resource_id: GlowTariff(unit_rate=10.0, standing_charge=20.0)}
    return fake


@pytest.fixture
def accounts(summer_data: FakeGlow) -> Generator[dict[str, FakeGlow]]:
    """Three Bright accounts, told apart by email address."""
    fakes = {
        ME: summer_data,
        MUM: account("ACC-MUM", MUM_ELEC, 2.0),
        OTHER: account("ACC-OTHER", "res-other-elec", 5.0),
    }

    def client(_session, username: str, _password: str) -> FakeGlow:
        return fakes[username]

    with (
        patch("custom_components.glow_statistics.GlowClient", client),
        patch("custom_components.glow_statistics.config_flow.GlowClient", client),
    ):
        yield fakes


async def add_home(hass: HomeAssistant, username: str, name: str | None = None) -> dict:
    """Add a home like a user does; ``name`` answers the second step."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    login = {"username": username, "password": "secret"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], login)
    if name is not None:
        assert result["step_id"] == "home", result
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"home_name": name})
    await settle(hass)
    return result


@pytest.fixture
async def mum(hass: HomeAssistant, accounts, config_entry) -> MockConfigEntry:
    """Mum's house, added next to the first home (``config_entry``)."""
    await setup_integration(hass, config_entry)
    result = await add_home(hass, MUM, "Mum's house")
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    return result["result"]


async def call(client, command: str, **data) -> dict:
    await client.send_json_auto_id({"type": f"glow_statistics/{command}", **data})
    return await client.receive_json()


async def statistic_names(hass: HomeAssistant) -> dict[str, str]:
    found = await get_instance(hass).async_add_executor_job(get_metadata, hass)
    return {sid: meta["name"] for sid, (_, meta) in found.items() if sid.startswith("glow_statistics:")}


# ------------------------------------------------------------- adding a home


async def test_second_home_has_its_own_statistics(hass: HomeAssistant, accounts, config_entry) -> None:
    await setup_integration(hass, config_entry)
    before = config_entry.as_dict()
    plain = await hourly(hass, PLAIN)
    plain_cost = await hourly(hass, "glow_statistics:electricity_cost")
    first_ids = set(await statistic_names(hass))

    result = await add_home(hass, MUM, " Mum's  house ")
    mum = result["result"]
    assert mum.title == "Mum's house (mum@example.com)"
    assert mum.data == {"username": MUM, "password": "secret", "statistic_prefix": "mums_house"}
    assert mum.options == {"home_name": "Mum's house"}
    # Versions without support for homes must refuse it: they would mix the readings.
    assert mum.version == 2
    assert mum.state is ConfigEntryState.LOADED

    # Each has its own readings and prices.
    mums = await hourly(hass, MUMS)
    assert min(mums) == utc(2026, 6, 1)
    assert max(mums) == utc(2026, 7, 15, 8)
    assert mums[max(mums)] == pytest.approx(4.0 * len(mums))
    cost = await hourly(hass, "glow_statistics:mums_house_electricity_cost")
    assert cost[min(cost)] == pytest.approx(4.0 * 0.10)  # 01:00 UK time, so no standing charge yet
    names = await statistic_names(hass)
    assert names[MUMS] == "Mum's house electricity consumption"
    assert names["glow_statistics:mums_house_electricity_cost"] == "Mum's house electricity cost"
    assert set(names) - first_ids == {MUMS, "glow_statistics:mums_house_electricity_cost"}

    # The first home is exactly as it was, also after both check Glow again.
    for entry in (config_entry, mum):
        await entry.runtime_data.async_refresh()
        await settle(hass)
    assert await hourly(hass, PLAIN) == plain
    assert await hourly(hass, "glow_statistics:electricity_cost") == plain_cost
    assert await hourly(hass, MUMS) == mums
    assert names[PLAIN] == "Glow electricity consumption"
    after = config_entry.as_dict()
    assert {k: v for k, v in after.items() if k != "modified_at"} == {
        k: v for k, v in before.items() if k != "modified_at"
    }


async def test_devices_and_links(hass: HomeAssistant, mum, config_entry) -> None:
    registry = dr.async_get(hass)
    links = {
        d.name: d.configuration_url
        for entry in (config_entry, mum)
        for d in dr.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert links == {
        "Glow Statistics Electricity": "homeassistant://glow-statistics",
        "Glow Statistics Gas": "homeassistant://glow-statistics",
        "Mum's house Electricity": f"homeassistant://glow-statistics?home={mum.entry_id}",
    }
    assert float(hass.states.get("sensor.glow_statistics_electricity_unit_rate").state) == 0.245
    assert float(hass.states.get("sensor.mum_s_house_electricity_unit_rate").state) == 0.10


@pytest.mark.parametrize(
    ("name", "error"),
    [
        ("  ", "invalid_name"),
        ("--", "invalid_name"),
        ("x" * 41, "invalid_name"),
        ("mum's HOUSE", "name_taken"),
        ("My home", "name_taken"),  # what the first home is called until it has a name
        ("Mums house", "name_used"),  # another name, but the same statistic IDs
    ],
)
async def test_names_are_checked(hass: HomeAssistant, mum, name: str, error: str) -> None:
    result = await add_home(hass, OTHER, name)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"home_name": error}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"home_name": "Flat 2"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["statistic_prefix"] == "flat_2"
    await settle(hass)


def test_statistic_ids_never_meet() -> None:
    """Every ID is valid, and no two homes share one, whatever they are called."""
    resources = [
        GlowResource(f"{classifier}-{n}", classifier, "", "kWh", f"ve-{n}", None)
        for classifier in ("electricity.consumption", "gas.consumption", "electricity.export")
        for n in range(3)
    ]
    names = ["", "Mum’s house", "2", "Electricity", "Gas", "Electricity export", "12 Acacia Road", "日本"]  # noqa: RUF001
    seen: set[str] = set()
    for name in names:
        prefix = prefix_for(name) if name else ""
        for stream in build_streams(resources, {"export"}, prefix, name):
            for statistic_id in (stream.energy_id, stream.cost_id):
                assert valid_statistic_id(statistic_id), statistic_id
                assert statistic_id not in seen
                seen.add(statistic_id)
    assert len(seen) == len(names) * 9 * 2


# ---------------------------------------------------- deleting and adding again


async def test_first_home_added_again_carries_on(hass: HomeAssistant, accounts, mum, config_entry) -> None:
    plain = await hourly(hass, PLAIN)
    await hass.config_entries.async_remove(config_entry.entry_id)
    await settle(hass)

    # Another account doesn't get the plain IDs, whose statistics are still there.
    other = (await add_home(hass, OTHER, "Flat"))["result"]
    assert other.data["statistic_prefix"] == "flat"
    assert await hourly(hass, PLAIN) == plain

    again = (await add_home(hass, ME, "Home"))["result"]
    assert "statistic_prefix" not in again.data
    assert again.version == 1
    assert again.options == {"home_name": "Home"}
    assert await hourly(hass, PLAIN) == plain


async def test_a_deleted_homes_statistics_are_not_reused(hass: HomeAssistant, accounts, mum) -> None:
    mums = await hourly(hass, MUMS)
    await hass.config_entries.async_remove(mum.entry_id)
    await settle(hass)
    result = await add_home(hass, OTHER, "Mum's house")
    assert result["errors"] == {"home_name": "name_used"}
    assert await hourly(hass, MUMS) == mums


async def test_named_home_comes_back_as_the_only_one(
    hass: HomeAssistant, accounts, mum, config_entry, hass_storage
) -> None:
    for entry in (mum, config_entry):
        await hass.config_entries.async_remove(entry.entry_id)
    await settle(hass)
    again = (await add_home(hass, MUM))["result"]
    assert again.data["statistic_prefix"] == "mums_house"
    assert again.options == {"home_name": "Mum's house"}
    # Accounts are remembered without saying who they are.
    assert "acc-mum" not in str(hass_storage["glow_statistics.homes"])


# ------------------------------------------------------------------ the page


async def test_page_shows_one_home_at_a_time(hass: HomeAssistant, mum, config_entry, hass_ws_client) -> None:
    client = await hass_ws_client(hass)
    homes = [
        {"entry_id": config_entry.entry_id, "name": "My home"},
        {"entry_id": mum.entry_id, "name": "Mum's house"},
    ]
    first = (await call(client, "overview"))["result"]
    assert (first["entry_id"], first["homes"]) == (config_entry.entry_id, homes)
    assert [m["key"] for m in first["meters"]] == ["electricity", "gas"]
    second = (await call(client, "overview", entry_id=mum.entry_id))["result"]
    assert (second["entry_id"], second["homes"]) == (mum.entry_id, homes)
    assert [m["last_30_days"]["kwh"] for m in second["meters"]] == [30 * 96.0]
    assert second["meters"][0]["entities"]["unit_rate"] == "sensor.mum_s_house_electricity_unit_rate"

    settings = (await call(client, "settings", entry_id=mum.entry_id))["result"]
    assert settings["username"] == MUM
    assert settings["home_name"] == "Mum's house"
    assert settings["statistic_prefix"] == "mums_house"
    assert [m["statistic_id"] for m in settings["meters"]] == [MUMS]

    # One that isn't running doesn't hide the other, and can still be chosen.
    await hass.config_entries.async_unload(config_entry.entry_id)
    down = (await call(client, "overview"))["result"]
    assert (down["loaded"], down["entry_id"], down["homes"]) == (False, config_entry.entry_id, homes)
    assert (await call(client, "overview", entry_id=mum.entry_id))["result"]["loaded"] is True

    # Deleted while its page was open: the Overview goes to the one that is left.
    await hass.config_entries.async_remove(config_entry.entry_id)
    left = (await call(client, "overview", entry_id=config_entry.entry_id))["result"]
    assert (left["entry_id"], left["homes"]) == (mum.entry_id, homes[1:])


async def test_settings_go_to_the_chosen_home(hass: HomeAssistant, mum, config_entry, hass_ws_client) -> None:
    client = await hass_ws_client(hass)
    override = {"fuel": "electricity", "start": "2026-07-01", "standing_charge": 1, "unit_rate": 50}
    options = {**OPTIONS, "scan_interval": 90, "tariff_overrides": [override]}
    plain_cost = await hourly(hass, "glow_statistics:electricity_cost")
    mums_cost = await hourly(hass, "glow_statistics:mums_house_electricity_cost")
    response = await call(client, "save_settings", options=options, entry_id=mum.entry_id)
    assert response["success"], response
    await settle(hass)
    assert mum.options["scan_interval"] == 90
    assert mum.options["home_name"] == "Mum's house"
    assert config_entry.options == {}
    assert await hourly(hass, "glow_statistics:electricity_cost") == plain_cost
    assert await hourly(hass, "glow_statistics:mums_house_electricity_cost") != mums_cost

    response = await call(client, "save_account", username=MUM, password="new", entry_id=mum.entry_id)
    assert response["success"], response
    await settle(hass)
    assert (mum.data["password"], config_entry.data["password"]) == ("new", "secret")
    assert mum.data["statistic_prefix"] == "mums_house"
    assert mum.title == "Mum's house (mum@example.com)"
    # Never the other home's login.
    response = await call(client, "save_account", username=ME, password="x", entry_id=mum.entry_id)
    assert response["error"]["code"] == "wrong_account"


async def test_a_deleted_homes_settings_go_nowhere(
    hass: HomeAssistant, mum, config_entry, hass_ws_client
) -> None:
    client = await hass_ws_client(hass)
    await hass.config_entries.async_remove(mum.entry_id)
    await settle(hass)
    options = {**OPTIONS, "scan_interval": 90}
    for command, data in (
        ("settings", {}),
        ("save_settings", {"options": options}),
        ("save_account", {"username": MUM, "password": "x"}),
        ("save_home", {"name": "Flat"}),
    ):
        response = await call(client, command, entry_id=mum.entry_id, **data)
        assert response["error"]["code"] == "not_found", command
    assert config_entry.options == {}


async def test_rename(hass: HomeAssistant, mum, config_entry, hass_ws_client) -> None:
    client = await hass_ws_client(hass)
    mums = await hourly(hass, MUMS)
    response = await call(client, "save_home", name="mum's house ", entry_id=config_entry.entry_id)
    assert response["error"]["message"] == "Another home already has that name."
    response = await call(client, "save_home", name="Cottage", entry_id=mum.entry_id)
    assert response["result"]["reloading"] is True
    await settle(hass)
    assert mum.title == "Cottage (mum@example.com)"
    assert "This home is now called Cottage." in messages(mum)
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), mum.entry_id)
    assert {d.name for d in devices} == {"Cottage Electricity"}
    # The statistics go on under the same IDs, with the new name.
    names = await statistic_names(hass)
    assert names[MUMS] == "Cottage electricity consumption"
    assert not [sid for sid in names if "cottage" in sid]
    assert await hourly(hass, MUMS) == mums
    # Its old name's statistics are still its own.
    assert (await add_home(hass, OTHER, "Mum's house"))["errors"] == {"home_name": "name_used"}

    # The first home can get a name too, and a title chosen in Home Assistant stays.
    hass.config_entries.async_update_entry(config_entry, title="Glow")
    response = await call(client, "save_home", name="Our place")
    await settle(hass)
    assert config_entry.title == "Glow"
    assert config_entry.options == {"home_name": "Our place"}
    assert (await statistic_names(hass))[PLAIN] == "Our place electricity consumption"
    response = await call(client, "save_home", name="Our place")
    assert response["result"]["reloading"] is False


async def test_only_administrators_rename(
    hass: HomeAssistant, mum, hass_ws_client, hass_read_only_access_token
) -> None:
    client = await hass_ws_client(hass, hass_read_only_access_token)
    response = await call(client, "save_home", name="Mine", entry_id=mum.entry_id)
    assert response["error"]["code"] == "unauthorized"


# --------------------------------------------------------------- the sidebar


async def test_page_stays_until_the_last_home_goes(hass: HomeAssistant, mum, config_entry) -> None:
    await hass.config_entries.async_set_disabled_by(config_entry.entry_id, ConfigEntryDisabler.USER)
    await settle(hass)
    assert panel(hass) is not None
    await hass.config_entries.async_remove(config_entry.entry_id)
    await settle(hass)
    assert panel(hass) is not None
    await hass.config_entries.async_remove(mum.entry_id)
    await settle(hass)
    assert panel(hass) is None


async def test_showing_the_page_goes_for_every_home(
    hass: HomeAssistant, accounts, mum, config_entry, hass_ws_client
) -> None:
    async def configure(entry, shown: bool) -> None:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(result["flow_id"], {"show_panel": shown})
        await settle(hass)

    await configure(mum, False)
    assert config_entry.options == {"show_panel": False}
    assert panel(hass) is None
    # A home added now doesn't bring it back; Configure on any home does.
    other = (await add_home(hass, OTHER, "Flat"))["result"]
    assert panel(hass) is None
    await configure(other, True)
    assert panel(hass) is not None
    assert [e.options["show_panel"] for e in (config_entry, mum, other)] == [True] * 3

    # The page's own switch does the same.
    options = {**OPTIONS, "show_panel": False}
    client = await hass_ws_client(hass)
    assert (await call(client, "save_settings", options=options, entry_id=mum.entry_id))["success"]
    await settle(hass)
    assert panel(hass) is None
    assert [e.options["show_panel"] for e in (config_entry, mum, other)] == [False] * 3


async def test_homes_start_together(
    hass: HomeAssistant, accounts, config_entry, hass_storage, caplog
) -> None:
    """At startup Home Assistant sets both up at once: one page, and both are remembered."""
    config_entry.add_to_hass(hass)
    mum = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="acc-mum",
        data={"username": MUM, "password": "secret", "statistic_prefix": "mums_house"},
        options={"home_name": "Mum's house"},
    )
    mum.add_to_hass(hass)

    assert await async_setup_component(hass, DOMAIN, {})
    await settle(hass)
    assert (config_entry.state, mum.state) == (ConfigEntryState.LOADED,) * 2
    assert panel(hass) is not None
    assert "Overwriting panel" not in caplog.text
    remembered = hass_storage["glow_statistics.homes"]["data"].values()
    assert sorted(home["prefix"] for home in remembered) == ["", "mums_house"]
    assert (await hourly(hass, PLAIN))[utc(2026, 6, 1)] == 0.5
    assert (await hourly(hass, MUMS))[utc(2026, 6, 1)] == 4.0


# ---------------------------------------------------- re-import, alerts, privacy


async def test_reimport_one_home_or_all(hass: HomeAssistant, accounts, mum, config_entry) -> None:
    async def reimport(**data) -> set[str]:
        for fake in accounts.values():
            fake.reading_calls.clear()
        await hass.services.async_call(
            DOMAIN, "reimport", {"start_date": "2026-06-10", **data}, blocking=True
        )
        return {rid for fake in accounts.values() for rid, _, _ in fake.reading_calls}

    assert await reimport(config_entry_id=mum.entry_id) == {MUM_ELEC}
    assert MUM_ELEC not in await reimport(config_entry_id=config_entry.entry_id)
    assert {ELEC, GAS, MUM_ELEC} <= await reimport()
    with pytest.raises(ServiceValidationError):
        await reimport(config_entry_id="gone")

    # One home's trouble doesn't stop the other, and the message says whose it is.
    accounts[ME].failing_resources = {ELEC}
    with pytest.raises(HomeAssistantError, match="My home: Glowmarkt API error: electricity"):
        await reimport()
    assert MUM_ELEC in {rid for rid, _, _ in accounts[MUM].reading_calls}


async def test_alerts_say_which_home(hass: HomeAssistant, accounts, config_entry) -> None:
    ends = datetime(2026, 7, 25, 23, 59, 59, tzinfo=UTC)
    for user in (ME, MUM):
        accounts[user].consents = [GlowConsent("mpan", True, ends)]
    await setup_integration(hass, config_entry)
    mum = (await add_home(hass, MUM, "Mum's house"))["result"]
    issues = {i.issue_id: i for i in ir.async_get(hass).issues.values() if i.domain == DOMAIN}
    first = issues[f"permission_ending_electricity_{config_entry.entry_id}"]
    second = issues[f"permission_ending_electricity_{mum.entry_id}"]
    assert first.translation_key == "permission_ending"
    assert first.translation_placeholders == {"fuel": "electricity", "date": "26 Jul 2026"}
    assert second.translation_key == "permission_ending_home"
    assert second.translation_placeholders == {
        "fuel": "electricity",
        "date": "26 Jul 2026",
        "home": "Mum's house",
    }
    await hass.config_entries.async_remove(mum.entry_id)
    await settle(hass)
    left = {i.issue_id for i in ir.async_get(hass).issues.values() if i.domain == DOMAIN}
    assert left == {first.issue_id}


async def test_log_in_again_names_the_home(hass: HomeAssistant, mum) -> None:
    mum.async_start_reauth(hass)
    await hass.async_block_till_done()
    [flow] = mum.async_get_active_flows(hass, {"reauth"})
    assert flow["context"]["title_placeholders"]["name"] == "Mum's house (mum@example.com)"


async def test_diagnostics_hide_the_name(hass: HomeAssistant, mum) -> None:
    diagnostics = await async_get_config_entry_diagnostics(hass, mum)
    text = str(diagnostics).lower()
    assert "mum" not in text
    assert diagnostics["streams"][0]["energy_id"] == "glow_statistics:home_electricity_consumption"
    assert "glow_statistics:home_electricity_cost" in diagnostics["tariff_history"]
