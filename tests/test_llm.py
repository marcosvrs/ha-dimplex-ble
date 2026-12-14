"""Exercise the Dimplex tools through Home Assistant's real Assist API."""

from datetime import datetime, timedelta

import probatio
import pytest
from conftest import ADDRESS
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from test_connection_mode import make_entry, setup
from test_schedule import USER, record, schedule_writes, with_schedules

from custom_components.dimplex_ble.const import (
    CONF_ASSIST_SCHEDULE_WRITES,
    CONF_ASSIST_SETTING_WRITES,
    DOMAIN,
)
from custom_components.dimplex_ble.entity import unique_id
from custom_components.dimplex_ble.protocol import (
    AWAY_MODE,
    CLOCK,
    DISPLAY_UNIT,
    SCHEDULE,
    SETBACK,
    encode_clock,
    gatt_uuid_candidates,
)

pytestmark = pytest.mark.usefixtures("skip_dependencies")


def entity(hass, domain, suffix):
    found = er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, unique_id(ADDRESS, suffix)
    )
    assert found
    return found


async def assist(
    hass, *, api=llm.LLM_API_ASSIST, user_id=None, assistant="conversation"
):
    context = llm.LLMContext(
        platform="test",
        context=Context(user_id=user_id),
        language="en",
        assistant=assistant,
        device_id=None,
    )
    return await llm.async_get_api(hass, api, context)


async def invoke(api, action, entity_id, **kwargs):
    return await api.async_call_tool(
        llm.ToolInput(
            tool_name=f"{DOMAIN}__{action}",
            tool_args={"entity_id": entity_id, **kwargs},
        )
    )


def dimplex_tools(api):
    return {
        tool.name.removeprefix(f"{DOMAIN}__")
        for tool in api.tools
        if tool.integration == DOMAIN
    }


async def dimplex_with_assist(hass, fake_bt, *, heater_now=None, **options):
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "llm", {})
    assert await async_setup_component(hass, "conversation", {})
    proxy = with_schedules(fake_bt.add())
    proxy.services.add(SETBACK)
    proxy.services.add(AWAY_MODE)
    proxy.values[SETBACK] = b"\x00\x0f"
    proxy.values[AWAY_MODE] = bytes((0, 26, 12, 24, 0, 12, 7))
    if heater_now is not None:
        proxy.services.add(CLOCK)
        proxy.values[CLOCK] = encode_clock(heater_now)

    def keep_setting(address, value):
        if address in (SETBACK, DISPLAY_UNIT, AWAY_MODE):
            proxy.values[address] = value

    proxy.on_write = keep_setting
    entry = make_entry(hass, **options)
    coordinator = await setup(hass, entry)
    return proxy, entry, coordinator


async def test_device_control_discovers_only_exposed_opted_in_dimplex_tools(
    hass, fake_bt, hass_admin_user
):
    _, entry, _ = await dimplex_with_assist(hass, fake_bt)
    climate = entity(hass, "climate", "heater")
    calendar = entity(hass, "calendar", "schedule_user_timer")
    setting = entity(hass, "number", "setback_temperature")
    firmware = entity(hass, "update", "firmware")
    for target in (climate, calendar, setting, firmware):
        async_expose_entity(hass, "conversation", target, False)
    assert not dimplex_tools(await assist(hass))
    async_expose_entity(hass, "conversation", climate, True)
    async_expose_entity(hass, "conversation", calendar, True)
    api = await assist(hass)
    assert dimplex_tools(api) == {"get_timer_day", "get_heater_status"}
    assert calendar in api.api_prompt
    assert firmware not in api.api_prompt
    current = await invoke(api, "get_heater_status", climate)
    assert (
        current.data["preset_mode"]
        == hass.states.get(climate).attributes["preset_mode"]
    )
    assert not current.error
    async_expose_entity(hass, "conversation", firmware, True)
    api = await assist(hass)
    assert (await invoke(api, "get_heater_status", firmware)).data == {
        "status": "unavailable"
    }
    hass.states.async_set(
        firmware,
        "on",
        {"installed_version": "0.68", "latest_version": "0.69", "in_progress": False},
    )
    assert (await invoke(api, "get_heater_status", firmware)).data == {
        "state": "on",
        "installed_version": "0.68",
        "latest_version": "0.69",
        "in_progress": False,
    }
    assert any(tool.name == "climate__HassClimateSetTemperature" for tool in api.tools)
    assert any(tool.name == "calendar__get_events" for tool in api.tools)

    hass.config_entries.async_update_entry(
        entry,
        options={CONF_ASSIST_SCHEDULE_WRITES: True, CONF_ASSIST_SETTING_WRITES: True},
    )
    assert dimplex_tools(await assist(hass)) == {
        "get_heater_status",
        "get_timer_day",
        "edit_timer_day",
        "set_heater_mode",
    }
    async_expose_entity(hass, "conversation", setting, True)
    api = await assist(hass)
    assert dimplex_tools(api) == {
        "get_heater_status",
        "get_timer_day",
        "edit_timer_day",
        "set_heater_mode",
        "set_heater_setting",
    }
    schemas = {
        tool.name: probatio.to_openapi(
            tool.parameters,
            custom_serializer=api.custom_serializer,
            openapi_version="3.1.0",
        )
        for tool in api.tools
        if tool.integration == DOMAIN
    }
    edit = schemas[f"{DOMAIN}__edit_timer_day"]
    assert set(edit["required"]) == {"entity_id", "day", "revision"}
    assert set(edit["properties"]["add_periods"]["items"]["required"]) == {
        "start",
        "end",
        "temperature_c",
    }
    assert not dimplex_tools(
        await assist(hass, api=llm.LLM_API_HOME_ASSISTANT, user_id=hass_admin_user.id)
    )
    assert not dimplex_tools(await assist(hass, assistant=""))


async def test_edit_day_preserves_unmentioned_periods_and_does_not_change_heating_mode(
    hass, fake_bt
):
    proxy, _, coordinator = await dimplex_with_assist(
        hass, fake_bt, **{CONF_ASSIST_SCHEDULE_WRITES: True}
    )
    timer = entity(hass, "calendar", "schedule_user_timer")
    async_expose_entity(hass, "conversation", timer, True)
    api = await assist(hass)
    before = await invoke(api, "get_timer_day", timer, day="mon")
    assert before.data["status"] == "observed"
    original = before.data["periods"]
    tuesday = await invoke(api, "get_timer_day", timer, day="tue")
    assert tuesday.data["revision"] != before.data["revision"]
    original_mode = coordinator.data.operating_mode_hex
    replacement = {"start": "06:30", "end": "09:00", "temperature_c": 22}
    result = await invoke(
        api,
        "edit_timer_day",
        timer,
        day="mon",
        revision=before.data["revision"],
        remove_starts=["06:30"],
        add_periods=[replacement],
    )
    assert result.data["status"] == "confirmed", result.data
    assert result.data["periods"] == [replacement, *original[1:]]
    assert [payload[:3] for payload in schedule_writes(proxy) if payload[0] == 1] == [
        b"\x01\x03\x00"
    ]
    assert not coordinator.timers.keeper.pending
    assert coordinator.data.operating_mode_hex == original_mode
    assert (await invoke(api, "get_timer_day", timer, day="mon")).data[
        "revision"
    ] == result.data["revision"]
    assert (await invoke(api, "get_timer_day", timer, day="tue")).data == tuesday.data


async def test_tool_rechecks_entity_exposure_and_config_entry_permission_after_discovery(
    hass, fake_bt, hass_read_only_user
):
    proxy, entry, _ = await dimplex_with_assist(
        hass, fake_bt, **{CONF_ASSIST_SCHEDULE_WRITES: True}
    )
    timer = entity(hass, "calendar", "schedule_user_timer")
    async_expose_entity(hass, "conversation", timer, True)
    api = await assist(hass)
    read = await invoke(api, "get_timer_day", timer, day="mon")
    readonly = await assist(hass, user_id=hass_read_only_user.id)
    assert (await invoke(readonly, "get_timer_day", timer, day="mon")).data[
        "status"
    ] == "observed"
    patch = {
        "day": "mon",
        "revision": read.data["revision"],
        "remove_starts": ["06:30"],
    }
    assert (await invoke(readonly, "edit_timer_day", timer, **patch)).error
    assert (
        await invoke(api, "edit_timer_day", "calendar.a_different_heater", **patch)
    ).error
    foreign = er.async_get(hass).async_get_or_create(
        "calendar",
        "demo",
        unique_id(ADDRESS, "schedule_user_timer"),
        config_entry=entry,
    )
    hass.states.async_set(foreign.entity_id, "off")
    async_expose_entity(hass, "conversation", foreign.entity_id, True)
    assert (await invoke(api, "edit_timer_day", foreign.entity_id, **patch)).error
    async_expose_entity(hass, "conversation", timer, False)
    assert (await invoke(api, "edit_timer_day", timer, **patch)).error
    async_expose_entity(hass, "conversation", timer, True)
    hass.config_entries.async_update_entry(entry, options={})
    assert (await invoke(api, "edit_timer_day", timer, **patch)).error
    unknown = await assist(hass, user_id="missing-user")
    assert (await invoke(unknown, "get_timer_day", timer, day="mon")).error
    hass.states.async_remove(timer)
    assert (await invoke(api, "get_timer_day", timer, day="mon")).error
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert (await invoke(api, "get_timer_day", timer, day="mon")).error
    assert not [payload for payload in schedule_writes(proxy) if payload[0] == 1]


async def test_live_override_is_reported_as_stale_without_losing_other_days(
    hass, fake_bt
):
    proxy, _, coordinator = await dimplex_with_assist(
        hass, fake_bt, **{CONF_ASSIST_SCHEDULE_WRITES: True}
    )
    timer = entity(hass, "calendar", "schedule_user_timer")
    async_expose_entity(hass, "conversation", timer, True)
    api = await assist(hass)
    read = await invoke(api, "get_timer_day", timer, day="mon")
    proxy.schedule[3, 0] = record(3, 0, "061e091e1600" + USER[12:])
    result = await invoke(
        api,
        "edit_timer_day",
        timer,
        day="mon",
        revision=read.data["revision"],
        remove_starts=["06:30"],
    )
    assert result.error and result.data["code"] == "assist_schedule_changed"
    assert (await invoke(api, "get_timer_day", timer, day="mon")).data == {
        "status": "unknown"
    }
    assert (await invoke(api, "get_timer_day", timer, day="tue")).data[
        "status"
    ] == "observed"
    assert not [payload for payload in schedule_writes(proxy) if payload[0] == 1]
    await coordinator.async_refresh()
    refreshed = await invoke(api, "get_timer_day", timer, day="mon")
    assert refreshed.data["periods"][0]["temperature_c"] == 22


async def test_timer_retargeted_during_ble_read_cannot_write(hass, fake_bt):
    proxy, _, _ = await dimplex_with_assist(
        hass, fake_bt, **{CONF_ASSIST_SCHEDULE_WRITES: True}
    )
    timer = entity(hass, "calendar", "schedule_user_timer")
    other = entity(hass, "calendar", "schedule_home_all_day")
    async_expose_entity(hass, "conversation", timer, True)
    registry = er.async_get(hass)
    registry.async_update_entity(other, new_unique_id="retired_programme")
    api = await assist(hass)
    read = await invoke(api, "get_timer_day", timer, day="mon")

    def replace_target(address, payload):
        if address == SCHEDULE and payload == b"\x00\x03\x00":
            registry.async_update_entity(
                timer, new_unique_id=unique_id(ADDRESS, "schedule_home_all_day")
            )

    proxy.on_write = replace_target
    result = await invoke(
        api,
        "edit_timer_day",
        timer,
        day="mon",
        revision=read.data["revision"],
        remove_starts=["06:30"],
    )
    assert result.error and "target changed" in result.data["error"]
    assert not [payload for payload in schedule_writes(proxy) if payload[0] == 1]


@pytest.mark.parametrize(
    "patch",
    [
        {"revision": "old"},
        {},
        {"remove_starts": ["00:03"]},
        {"add_periods": [{"start": "06:30", "end": "08:00", "temperature_c": 20}]},
        {"add_periods": [{"start": "7:30", "end": "08:00", "temperature_c": 20}]},
        {"add_periods": [{"start": "07:30", "end": "08:00", "temperature_c": True}]},
    ],
)
async def test_wrong_revision_and_incomplete_edits_never_write(hass, fake_bt, patch):
    proxy, _, _ = await dimplex_with_assist(
        hass, fake_bt, **{CONF_ASSIST_SCHEDULE_WRITES: True}
    )
    timer = entity(hass, "calendar", "schedule_user_timer")
    async_expose_entity(hass, "conversation", timer, True)
    api = await assist(hass)
    read = await invoke(api, "get_timer_day", timer, day="mon")
    result = await invoke(
        api,
        "edit_timer_day",
        timer,
        **({"day": "mon", "revision": read.data["revision"]} | patch),
    )
    assert result.error
    assert not [payload for payload in schedule_writes(proxy) if payload[0] == 1]


async def test_setting_and_mode_tools_use_the_native_entity_service(
    hass, fake_bt, freezer
):
    freezer.move_to("2026-11-25T12:15:20+00:00")
    now = dt_util.now()
    proxy, _, _ = await dimplex_with_assist(
        hass, fake_bt, heater_now=now, **{CONF_ASSIST_SETTING_WRITES: True}
    )
    climate = entity(hass, "climate", "heater")
    setting = entity(hass, "number", "setback_temperature")
    display = entity(hass, "select", "temperature_unit")
    away = entity(hass, "datetime", "away_until")
    for target in (climate, setting, display, away):
        async_expose_entity(hass, "conversation", target, True)
    api = await assist(hass)
    proxy.events.clear()
    assert not (await invoke(api, "set_heater_mode", climate, mode="auto")).error
    assert not (await invoke(api, "set_heater_mode", climate, mode="heat")).error
    assert not (await invoke(api, "set_heater_mode", climate, mode="manual")).error
    assert not (await invoke(api, "set_heater_setting", setting, value=16)).error
    assert not (
        await invoke(api, "set_heater_setting", display, value="fahrenheit")
    ).error
    later = now.replace(second=0, microsecond=0) + timedelta(days=1)
    assert not (
        await invoke(api, "set_heater_setting", away, value=later.isoformat())
    ).error
    setback_uuid = gatt_uuid_candidates(*SETBACK)[0][1]
    display_uuid = gatt_uuid_candidates(*DISPLAY_UNIT)[0][1]
    away_uuid = gatt_uuid_candidates(*AWAY_MODE)[0][1]
    writes = {event[1]: event[2] for event in proxy.events if event[0] == "write"}
    assert writes[setback_uuid] == b"\x00\x10"
    assert writes[display_uuid] == b"\x01"
    assert writes[away_uuid][0] == 1
    away_write = next(
        index
        for index, event in enumerate(proxy.events)
        if event[:2] == ("write", away_uuid)
    )
    assert ("read", away_uuid) in proxy.events[away_write + 1 :]
    assert datetime.fromisoformat(hass.states.get(away).state) == later


@pytest.mark.parametrize("value", [True, "17", float("inf"), 10**400])
async def test_setting_rejects_non_numeric_or_out_of_representation_input(
    hass, fake_bt, value
):
    proxy, _, _ = await dimplex_with_assist(
        hass, fake_bt, **{CONF_ASSIST_SETTING_WRITES: True}
    )
    setting = entity(hass, "number", "setback_temperature")
    async_expose_entity(hass, "conversation", setting, True)
    assert hass.states.get(setting).state == "15.0"
    api = await assist(hass)
    proxy.events.clear()
    assert (await invoke(api, "set_heater_setting", setting, value=value)).error
    assert not proxy.events


async def test_away_requires_an_explicit_offset_and_unavailable_targets_cannot_write(
    hass, fake_bt
):
    proxy, _, _ = await dimplex_with_assist(
        hass, fake_bt, **{CONF_ASSIST_SETTING_WRITES: True}
    )
    away = entity(hass, "datetime", "away_until")
    async_expose_entity(hass, "conversation", away, True)
    api = await assist(hass)
    proxy.events.clear()
    for value in ("tomorrow", "2026-12-15T10:00:00"):
        assert (await invoke(api, "set_heater_setting", away, value=value)).error
    hass.states.async_set(away, "unavailable")
    assert (
        await invoke(api, "set_heater_setting", away, value="2026-12-15T10:00:00+00:00")
    ).error
    assert not proxy.events
