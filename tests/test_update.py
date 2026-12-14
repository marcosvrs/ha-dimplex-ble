"""Firmware update entity, the Dimplex sign-in fields and the shared account."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from conftest import ADDRESS, PIN, PROXY, add_settings
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.dimplex_ble import cloud, ota
from custom_components.dimplex_ble.const import (
    CONF_ADDRESS,
    CONF_BOOST_MINUTES,
    CONF_PASSKEY,
    CONF_PROXY_SOURCE,
    CONF_SYNC_CLOCK,
    DOMAIN,
)
from custom_components.dimplex_ble.firmware import ACCOUNT, account
from custom_components.dimplex_ble.protocol import GDID, PRODUCT_CODE, UI_VERSION
from custom_components.dimplex_ble.settings import CONF_REFRESH_TOKEN

pytestmark = pytest.mark.usefixtures("skip_dependencies")

GDID_RAW = bytes.fromhex("3a00c0230401")
FIRMWARE = cloud.Firmware("5.0", "https://blob.example/f.zip")


def heater(fake_bt, gdid: bytes | None = GDID_RAW, *, ep: bytes | None = b"EP4213"):
    proxy = fake_bt.add()
    for address, value in (
        (GDID, gdid),
        (PRODUCT_CODE, ep),
        (UI_VERSION, b"\x01\x01\x07"),
    ):
        if value is not None:
            proxy.services.add(address)
            proxy.values[address] = value
    return proxy


def make_entry(hass, address: str = ADDRESS) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dimplex Heater AM2086",
        unique_id=address.lower(),
        data={CONF_ADDRESS: address, CONF_PROXY_SOURCE: PROXY, CONF_PASSKEY: PIN},
    )
    entry.add_to_hass(hass)
    return entry


async def setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


def entity_id(hass) -> str:
    return er.async_get(hass).async_get_entity_id(
        "update", DOMAIN, f"{ADDRESS.lower()}_firmware"
    )


@pytest.fixture(autouse=True)
def no_confirm_wait(monkeypatch) -> None:
    from custom_components.dimplex_ble import update

    monkeypatch.setattr(update, "CONFIRM_WAIT_S", 0)


@pytest.fixture
def signed_in(hass):
    return add_settings(hass, data={CONF_REFRESH_TOKEN: "R"})


@pytest.fixture
def dimplex(monkeypatch):
    """The Dimplex cloud, as the integration calls it."""
    calls: dict[str, list] = {
        "refresh": [],
        "latest": [],
        "sign_in": [],
        "sessions": [],
        "access": [],
    }

    async def refresh(session, token):
        calls["refresh"].append(token)
        calls["sessions"].append(session)
        return "A", "R2"

    async def latest(session, access, label):
        calls["latest"].append(label)
        calls["sessions"].append(session)
        calls["access"].append(access)
        return FIRMWARE

    async def sign_in(session, email, password):
        calls["sign_in"].append(email)
        return "R"

    calls["sign_in_fn"] = sign_in

    monkeypatch.setattr(cloud, "async_refresh", refresh)
    monkeypatch.setattr(cloud, "async_latest_firmware", latest)
    monkeypatch.setattr(cloud, "async_sign_in", sign_in)
    return calls


async def test_not_signed_in_the_entity_is_unavailable(hass, fake_bt, dimplex) -> None:
    heater(fake_bt)
    await setup(hass, make_entry(hass))

    assert hass.states.get(entity_id(hass)).state == STATE_UNAVAILABLE
    assert dimplex["latest"] == []


@pytest.mark.usefixtures("signed_in")
async def test_signed_in_it_offers_dimplex_latest_firmware(
    hass, fake_bt, dimplex
) -> None:
    heater(fake_bt)
    await setup(hass, make_entry(hass))

    state = hass.states.get(entity_id(hass))
    assert state.attributes["latest_version"] == "5.0"
    # The label is read from the heater: its id (0x2002) and the pairing PIN.
    assert dimplex["latest"] == [cloud.Label("010423C0003A", str(PIN).zfill(6))]


async def test_the_lookup_uses_the_shared_session_and_a_fresh_token(
    hass, fake_bt, dimplex, signed_in
) -> None:
    heater(fake_bt)
    await setup(hass, make_entry(hass))

    assert dimplex["refresh"] == ["R"]
    assert dimplex["access"] == ["A"]
    assert dimplex["sessions"] == [account(hass).session] * 2
    assert signed_in.data[CONF_REFRESH_TOKEN] == "R2"  # Dimplex renewed it


@pytest.mark.parametrize("refused", [False, True])
async def test_stale_refresh_does_not_change_a_new_sign_in(
    hass, signed_in, monkeypatch, refused
) -> None:
    async def stale_refresh(session, token):
        hass.config_entries.async_update_entry(
            signed_in, data={**signed_in.data, CONF_REFRESH_TOKEN: "new-sign-in"}
        )
        if refused:
            raise cloud.AuthError("invalid_grant")
        return "old-access", "old-renewal"

    monkeypatch.setattr(cloud, "async_refresh", stale_refresh)
    with pytest.raises(
        cloud.CloudError, match="^Dimplex sign-in changed during refresh$"
    ):
        await account(hass).async_access_token()

    assert signed_in.data[CONF_REFRESH_TOKEN] == "new-sign-in"
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_an_unchanged_refresh_token_is_not_written_again(
    hass, fake_bt, dimplex, signed_in, monkeypatch
) -> None:
    async def same(session, token):
        return "A", token

    monkeypatch.setattr(cloud, "async_refresh", same)
    heater(fake_bt)
    await setup(hass, make_entry(hass))
    updates: list[object] = []
    monkeypatch.setattr(
        hass.config_entries,
        "async_update_entry",
        lambda entry, **kwargs: updates.append(kwargs),
    )

    assert await account(hass).async_access_token() == "A"
    assert updates == []


@pytest.mark.parametrize("settings", ["none", "no-token"])
async def test_without_a_sign_in_no_token_is_asked_for(hass, dimplex, settings) -> None:
    if settings == "no-token":
        add_settings(hass, data={CONF_REFRESH_TOKEN: None})

    with pytest.raises(cloud.AuthError, match="^Not signed in$"):
        await account(hass).async_access_token()
    assert dimplex["refresh"] == []


async def test_the_account_is_kept_once_under_the_integration(hass) -> None:
    import aiohttp

    shared = account(hass)

    assert account(hass) is shared
    assert hass.data[ACCOUNT] is shared
    # B2C's cookies are sent by hand: the session must not keep any.
    assert isinstance(shared.session.cookie_jar, aiohttp.DummyCookieJar)


async def test_closing_home_assistant_releases_the_shared_session(
    hass, monkeypatch
) -> None:
    from homeassistant.const import EVENT_HOMEASSISTANT_CLOSE

    closed: list[bool] = []

    def detach() -> None:
        closed.append(True)

    shared = account(hass)
    monkeypatch.setattr(shared.session, "detach", detach)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_CLOSE)
    await hass.async_block_till_done()

    assert closed == [True]


@pytest.mark.usefixtures("signed_in")
async def test_an_unread_heater_id_keeps_it_unavailable(hass, fake_bt, dimplex) -> None:
    heater(fake_bt, gdid=bytes(6))
    await setup(hass, make_entry(hass))

    assert hass.states.get(entity_id(hass)).state == STATE_UNAVAILABLE


async def update_entity(hass) -> None:
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "homeassistant", {})
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": entity_id(hass)}, blocking=True
    )


@pytest.mark.usefixtures("signed_in")
async def test_a_failed_check_keeps_the_last_answer(
    hass, fake_bt, dimplex, monkeypatch, caplog
) -> None:
    heater(fake_bt)
    await setup(hass, make_entry(hass))

    async def down(*args):
        raise cloud.CloudError("down")

    monkeypatch.setattr(cloud, "async_latest_firmware", down)
    await update_entity(hass)

    assert hass.states.get(entity_id(hass)).attributes["latest_version"] == "5.0"
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert "Firmware check for Firmware failed: down" in warnings


@pytest.mark.usefixtures("signed_in")
async def test_install_downloads_checks_and_flashes(
    hass, fake_bt, dimplex, monkeypatch
) -> None:
    proxy = heater(fake_bt)
    coordinator = await setup(hass, make_entry(hass))
    image = ota.Image("EP4213", "5.0", b"x")
    flashed = []
    downloads = []

    async def download(session, firmware):
        downloads.append((session, firmware))
        return b"zip"

    def load(zip_bytes, ep):
        assert (zip_bytes, ep) == (b"zip", "EP4213")
        return image

    async def flash(img, progress):
        progress(0.5)
        progress(1.0)
        flashed.append(img)
        proxy.values[UI_VERSION] = b"\x01\x05\x00"  # the heater now runs 5.0

    monkeypatch.setattr(cloud, "async_download", download)
    monkeypatch.setattr(ota, "load_release", load)
    monkeypatch.setattr(coordinator.link, "async_flash", flash)

    await hass.services.async_call(
        "update", "install", {"entity_id": entity_id(hass)}, blocking=True
    )

    assert flashed == [image]
    assert downloads == [(account(hass).session, FIRMWARE)]
    (device,) = dr.async_entries_for_config_entry(
        dr.async_get(hass), coordinator.config_entry.entry_id
    )
    assert device.sw_version.startswith("UI 5.0")  # the device page follows
    state = hass.states.get(entity_id(hass))
    assert state.state == "off"
    assert state.attributes["installed_version"] == "5.0"
    assert state.attributes["in_progress"] is False


@pytest.mark.usefixtures("signed_in")
@pytest.mark.parametrize(("major", "minor"), [(5, 0), (10, 0)])
async def test_install_rejects_an_offer_not_newer_than_the_live_version(
    hass, fake_bt, dimplex, monkeypatch, major, minor
) -> None:
    proxy = heater(fake_bt)
    coordinator = await setup(hass, make_entry(hass))
    update_id = entity_id(hass)
    assert hass.states.get(update_id).attributes["installed_version"] == "1.7"
    proxy.values[UI_VERSION] = bytes((1, major, minor))

    async def unexpected(*args):
        pytest.fail("A non-newer offer must not be downloaded or flashed")

    monkeypatch.setattr(cloud, "async_download", unexpected)
    monkeypatch.setattr(coordinator.link, "async_flash", unexpected)
    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "update", "install", {"entity_id": update_id}, blocking=True
        )

    installed = f"{major}.{minor}"
    assert raised.value.translation_key == "firmware_download_failed"
    assert raised.value.translation_placeholders == {
        "error": f"Dimplex offers 5.0, not newer than installed {installed}"
    }
    state = hass.states.get(update_id)
    assert state.state == "off"
    assert state.attributes["installed_version"] == installed
    assert state.attributes["in_progress"] is False


@pytest.mark.usefixtures("signed_in")
@pytest.mark.parametrize(("explicit", "offered"), [(False, "6.0"), (True, "5.0")])
async def test_install_rejects_a_different_release_than_approved(
    hass, fake_bt, dimplex, monkeypatch, explicit, offered
) -> None:
    heater(fake_bt)
    coordinator = await setup(hass, make_entry(hass))
    update_id = entity_id(hass)

    async def latest(session, access, label):
        return cloud.Firmware(offered, FIRMWARE.url)

    async def unexpected(*args):
        pytest.fail("An unapproved release must not be downloaded or flashed")

    monkeypatch.setattr(cloud, "async_latest_firmware", latest)
    monkeypatch.setattr(cloud, "async_download", unexpected)
    monkeypatch.setattr(coordinator.link, "async_flash", unexpected)
    approved = "4.0" if explicit else "5.0"
    with pytest.raises(HomeAssistantError) as raised:
        if explicit:
            # The service rejects explicit versions for latest-only entities.
            entity = hass.data["entity_components"]["update"].get_entity(update_id)
            await entity.async_install_with_progress(approved, False)
        else:
            await hass.services.async_call(
                "update", "install", {"entity_id": update_id}, blocking=True
            )

    assert raised.value.translation_key == "firmware_download_failed"
    assert raised.value.translation_placeholders == {
        "error": f"The approved version is {approved}, but Dimplex offers {offered}"
    }
    state = hass.states.get(update_id)
    assert state.attributes["installed_version"] == "1.7"
    assert state.attributes["latest_version"] == "5.0"
    assert state.attributes["in_progress"] is False


@pytest.mark.usefixtures("signed_in")
@pytest.mark.parametrize(
    ("installed", "offered"),
    [
        pytest.param("1.7", "5.0.1", id="malformed-offer"),
        pytest.param("1.7.1", "5.0", id="malformed-installed"),
    ],
)
async def test_install_rejects_versions_it_cannot_compare(
    hass, fake_bt, dimplex, monkeypatch, installed, offered
) -> None:
    heater(fake_bt)

    async def latest(session, access, label):
        return cloud.Firmware(offered, FIRMWARE.url)

    monkeypatch.setattr(cloud, "async_latest_firmware", latest)
    coordinator = await setup(hass, make_entry(hass))
    update_id = entity_id(hass)
    state = hass.states.get(update_id)
    assert state.attributes["latest_version"] == offered
    assert state.attributes["installed_version"] == "1.7"

    if installed != "1.7":
        # The BLE decoder always produces two numbers. Inject the malformed
        # version in a fresh snapshot, not in the cached state shown above.
        read_snapshot = coordinator.link.async_snapshot

        async def snapshot(*args):
            data, settings, schedules = await read_snapshot(*args)
            return replace(data, ui_version=installed), settings, schedules

        monkeypatch.setattr(coordinator.link, "async_snapshot", snapshot)

    async def unexpected(*args):
        pytest.fail("An uncomparable version must not be downloaded or flashed")

    monkeypatch.setattr(cloud, "async_download", unexpected)
    monkeypatch.setattr(coordinator.link, "async_flash", unexpected)
    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "update", "install", {"entity_id": update_id}, blocking=True
        )

    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == "firmware_download_failed"
    assert raised.value.translation_placeholders == {
        "error": f"Can't compare installed version {installed} with offer {offered}"
    }
    state = hass.states.get(update_id)
    assert state.attributes["installed_version"] == installed
    assert state.attributes["in_progress"] is False


@pytest.mark.usefixtures("signed_in")
async def test_install_rejects_a_cached_installed_version(
    hass, fake_bt, dimplex, monkeypatch
) -> None:
    from custom_components.dimplex_ble.errors import HeaterUnavailableError

    proxy = heater(fake_bt)
    coordinator = await setup(hass, make_entry(hass))
    proxy.read_error = HeaterUnavailableError("gone")

    async def unexpected(*args):
        pytest.fail("A cached installed version must not authorize an update")

    monkeypatch.setattr(cloud, "async_download", unexpected)
    monkeypatch.setattr(coordinator.link, "async_flash", unexpected)
    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "update", "install", {"entity_id": entity_id(hass)}, blocking=True
        )

    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == "firmware_version_unverified"
    state = hass.states.get(entity_id(hass))
    assert state.attributes["installed_version"] == "1.7"
    assert state.attributes["in_progress"] is False


@pytest.mark.usefixtures("signed_in")
async def test_install_shows_its_progress_in_whole_percent(
    hass, fake_bt, dimplex, monkeypatch
) -> None:
    from homeassistant.const import EVENT_STATE_CHANGED

    proxy = heater(fake_bt)
    coordinator = await setup(hass, make_entry(hass))

    async def download(session, firmware):
        return b"zip"

    async def flash(img, progress):
        for fraction in (0.004, 0.5, 0.505, 1.0):
            progress(fraction)
        proxy.values[UI_VERSION] = b"\x01\x05\x00"

    monkeypatch.setattr(cloud, "async_download", download)
    monkeypatch.setattr(ota, "load_release", lambda z, ep: ota.Image(ep, "5.0", b"x"))
    monkeypatch.setattr(coordinator.link, "async_flash", flash)
    shown: list[tuple[object, object]] = []

    @callback
    def record(event) -> None:
        if event.data["entity_id"] == entity_id(hass):
            attributes = event.data["new_state"].attributes
            step = (attributes.get("in_progress"), attributes.get("update_percentage"))
            if not shown or shown[-1] != step:
                shown.append(step)

    hass.bus.async_listen(EVENT_STATE_CHANGED, record)
    await hass.services.async_call(
        "update", "install", {"entity_id": entity_id(hass)}, blocking=True
    )

    assert shown == [(True, 0), (True, 50), (True, 100), (False, None)]
    entity = hass.data["entity_components"]["update"].get_entity(entity_id(hass))
    assert entity.update_percentage is None


@pytest.mark.usefixtures("signed_in")
@pytest.mark.parametrize("failure", ["download", "flash", "version"])
async def test_install_failures_are_reported(
    hass, fake_bt, dimplex, monkeypatch, failure
) -> None:
    heater(fake_bt)
    coordinator = await setup(hass, make_entry(hass))

    async def download(session, firmware):
        if failure == "download":
            raise cloud.CloudError("403")
        return b"zip"

    async def flash(img, progress):
        raise ota.UpdateError("No reply to row")

    monkeypatch.setattr(cloud, "async_download", download)
    version = "4.0" if failure == "version" else "5.0"
    monkeypatch.setattr(ota, "load_release", lambda z, ep: ota.Image(ep, version, b"x"))
    monkeypatch.setattr(coordinator.link, "async_flash", flash)

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "update",
            "install",
            {"entity_id": entity_id(hass)},
            blocking=True,
        )
    expected = {
        "download": "firmware_download_failed",
        "flash": "firmware_update_failed",
        "version": "firmware_download_failed",
    }[failure]
    assert raised.value.translation_key == expected, raised.value
    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_placeholders == {
        "error": {
            "download": "403",
            "flash": "No reply to row",
            "version": "The download is version 4.0, Dimplex offers 5.0",
        }[failure]
    }
    assert hass.states.get(entity_id(hass)).attributes["in_progress"] is False


@pytest.mark.usefixtures("signed_in")
async def test_install_needs_the_heater_model(hass, fake_bt, dimplex) -> None:
    heater(fake_bt, ep=None)
    await setup(hass, make_entry(hass))  # the heater reports no EP id

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "update", "install", {"entity_id": entity_id(hass)}, blocking=True
        )
    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == "firmware_unknown_heater"


async def test_a_refused_sign_in_starts_reauthentication(
    hass, fake_bt, dimplex, monkeypatch, signed_in
) -> None:
    heater(fake_bt)

    async def refused(session, token):
        raise cloud.AuthError("invalid_grant")

    monkeypatch.setattr(cloud, "async_refresh", refused)
    entry = make_entry(hass)
    # The refused sign-in reloads every heater, possibly while this one is
    # still setting up, so the first setup's result is not asserted.
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    # The heater itself keeps working: only firmware updates need the account.
    assert entry.state is ConfigEntryState.LOADED
    heater_entity = er.async_get(hass).async_get_entity_id(
        "climate", DOMAIN, f"{ADDRESS.lower()}_heater"
    )
    assert hass.states.get(heater_entity).state != STATE_UNAVAILABLE
    assert not account(hass).signed_in
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == ["reauth"]
    assert flows[0]["step_id"] == "reauth_account"
    with pytest.raises(cloud.AuthError):
        await account(hass).async_access_token()


async def test_the_menu_adds_the_dimplex_entry_with_a_sign_in(
    hass, fake_bt, dimplex, monkeypatch
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["heater", "settings"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    signup = result["description_placeholders"]["signup_url"]
    assert signup.startswith(f"{cloud.OAUTH}/authorize?")
    assert "B2C_1A_DimplexToolkitSignupSignin" in signup
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_SYNC_CLOCK: False,
            CONF_BOOST_MINUTES: 45.0,
            "email": "me@x",
            "password": "p",
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_REFRESH_TOKEN: "R"}  # no email, no password
    assert result["options"] == {CONF_SYNC_CLOCK: False, CONF_BOOST_MINUTES: 45}
    assert account(hass).signed_in

    monkeypatch.setattr(
        "homeassistant.components.bluetooth.async_discovered_service_info",
        lambda hass: [],
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["reason"] == "no_heaters_found"  # straight to heaters: no menu


@pytest.mark.parametrize(
    ("error", "user", "expected"),
    [
        (None, {"email": "me@x"}, "incomplete_sign_in"),
        (cloud.AuthError("no"), {"email": "me@x", "password": "p"}, "invalid_auth"),
        (cloud.CloudError("x"), {"email": "me@x", "password": "p"}, "cannot_connect"),
    ],
)
async def test_sign_in_errors(
    hass, fake_bt, dimplex, monkeypatch, error, user, expected
) -> None:
    if error is not None:

        async def fail(session, email, password):
            raise error

        monkeypatch.setattr(cloud, "async_sign_in", fail)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SYNC_CLOCK: True, CONF_BOOST_MINUTES: 60.0, **user}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": expected}


async def test_without_a_sign_in_the_settings_offer_it(hass, fake_bt, dimplex) -> None:
    entry = add_settings(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    shared = {CONF_SYNC_CLOCK: True, CONF_BOOST_MINUTES: 60.0}

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert {str(key) for key in result["data_schema"].schema} >= {"email", "password"}
    assert result["description_placeholders"] == {"signup_url": cloud.SIGNUP_URL}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**shared, "email": "me@x"}
    )
    assert result["errors"] == {"base": "incomplete_sign_in"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**shared, "email": "me@x", "password": "p"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_REFRESH_TOKEN] == "R"
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "email" not in {str(key) for key in result["data_schema"].schema}


@pytest.mark.parametrize("source", ["reauth", "reconfigure"])
async def test_signing_in_again(hass, fake_bt, dimplex, monkeypatch, source) -> None:
    entry = add_settings(hass, data={CONF_REFRESH_TOKEN: None})
    assert await hass.config_entries.async_setup(entry.entry_id)
    result = await (
        entry.start_reauth_flow(hass)
        if source == "reauth"
        else entry.start_reconfigure_flow(hass)
    )
    assert result["step_id"] == "reauth_account"

    async def refused(session, email, password):
        raise cloud.AuthError("no")

    monkeypatch.setattr(cloud, "async_sign_in", refused)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "me@x", "password": "bad"}
    )
    assert result["errors"] == {"base": "invalid_auth"}

    monkeypatch.setattr(cloud, "async_sign_in", dimplex["sign_in_fn"])
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "me@x", "password": "p"}
    )
    await hass.async_block_till_done()

    assert result["reason"] == f"{source}_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "R"


@pytest.mark.parametrize("source", ["reauth", "reconfigure", "options"])
async def test_aborted_sign_in_does_not_save_credentials(
    hass, monkeypatch, source
) -> None:
    entry = add_settings(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    manager = hass.config_entries.flow
    data = {"email": "me@example.com", "password": "test-password"}
    if source == "options":
        manager = hass.config_entries.options
        result = await manager.async_init(entry.entry_id)
        data.update({CONF_SYNC_CLOCK: False, CONF_BOOST_MINUTES: 45.0})
    elif source == "reauth":
        result = await entry.start_reauth_flow(hass)
    else:
        result = await entry.start_reconfigure_flow(hass)

    entered, finish = asyncio.Event(), asyncio.Event()

    async def delayed_sign_in(session, email, password):
        entered.set()
        await finish.wait()
        return "late-token"

    monkeypatch.setattr(cloud, "async_sign_in", delayed_sign_in)
    flow_id = result["flow_id"]
    submit = hass.async_create_task(manager.async_configure(flow_id, data))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
        manager.async_abort(flow_id)
    finally:
        finish.set()

    with pytest.raises(UnknownFlow):
        await asyncio.wait_for(submit, 5)
    await hass.async_block_till_done()
    assert CONF_REFRESH_TOKEN not in entry.data
    assert entry.options == {}


async def test_the_shared_session_outlives_a_heater_reload(hass, fake_bt) -> None:
    """Jarvis 2026-11-25: the session closed with the entry that created it."""
    from homeassistant.const import EVENT_HOMEASSISTANT_CLOSE

    heater(fake_bt)
    entry = make_entry(hass)
    await setup(hass, entry)
    session = account(hass).session

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not session.closed

    hass.bus.async_fire(EVENT_HOMEASSISTANT_CLOSE)
    await hass.async_block_till_done()
    assert session.closed


@pytest.mark.usefixtures("signed_in")
@pytest.mark.parametrize("cached_match", [False, True])
async def test_an_unconfirmed_version_is_reported(
    hass, fake_bt, dimplex, monkeypatch, cached_match
) -> None:
    """Only a live read can confirm the requested firmware version."""
    from custom_components.dimplex_ble import update
    from custom_components.dimplex_ble.errors import HeaterUnavailableError

    proxy = heater(fake_bt)
    coordinator = await setup(hass, make_entry(hass))

    async def download(session, firmware):
        return b"zip"

    async def flash(img, progress):
        if cached_match:
            proxy.values[UI_VERSION] = b"\x01\x05\x00"
            await coordinator.async_refresh()  # A poll before confirmation caches 5.0.
            proxy.read_error = HeaterUnavailableError("gone")

    if cached_match:
        # A single failed poll deliberately leaves the matching cache visible.
        monkeypatch.setattr(update, "CONFIRM_ATTEMPTS", 1)

    monkeypatch.setattr(cloud, "async_download", download)
    monkeypatch.setattr(ota, "load_release", lambda z, ep: ota.Image(ep, "5.0", b"x"))
    monkeypatch.setattr(coordinator.link, "async_flash", flash)

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "update", "install", {"entity_id": entity_id(hass)}, blocking=True
        )
    assert raised.value.translation_key == "firmware_not_confirmed"
    assert raised.value.translation_domain == DOMAIN
    last_seen = "5.0" if cached_match else "1.7"
    assert raised.value.translation_placeholders == {
        "version": "5.0",
        "installed": last_seen,
    }
    state = hass.states.get(entity_id(hass))
    assert state.attributes["installed_version"] == last_seen
    assert state.attributes["in_progress"] is False
