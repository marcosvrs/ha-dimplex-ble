"""The stopped-responding repair, against stateful fakes.

A link the proxy leaked keeps the heater connected to the proxy: the heater
stops advertising and every poll fails until the proxy restarts. After five
minutes of failed polls Home Assistant shows a repair that asks for a proxy
restart; the next successful poll removes it.
"""

from __future__ import annotations

import dataclasses
import logging
import time

import pytest
from fakes.heater import ADDRESS, FakeHeater
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from steps import given_paired_heater, given_proxy, when_time_passes

from custom_components.dimplex_ble import async_remove_entry
from custom_components.dimplex_ble.const import DOMAIN
from custom_components.dimplex_ble.stall import FAILING_SINCE

pytestmark = pytest.mark.usefixtures("skip_dependencies")


def stall_repair(hass) -> ir.IssueEntry | None:
    [entry] = hass.config_entries.async_entries(DOMAIN)
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"heater_stalled_{entry.entry_id}"
    )


async def when_polls_pass(hass, freezer, polls: int) -> None:
    for _ in range(polls):
        await when_time_passes(hass, freezer, seconds=61)


async def given_a_leaked_link(hass, fake_bt):
    """A paired heater whose link the proxy leaked; the proxy cannot drop it."""
    proxy = given_proxy(fake_bt, force_disconnect=False)
    heater = FakeHeater(ADDRESS)
    await given_paired_heater(hass, fake_bt, proxy, heater)
    proxy.leak_link(heater.address)
    return proxy, heater


async def test_a_stalled_heater_raises_a_repair_without_assuming_the_cause(
    hass, fake_bt, freezer, caplog
) -> None:
    caplog.set_level(logging.WARNING, "custom_components.dimplex_ble")
    proxy, _ = await given_a_leaked_link(hass, fake_bt)

    await when_polls_pass(hass, freezer, 5)  # 4 minutes after the first failure
    assert stall_repair(hass) is None

    await when_polls_pass(hass, freezer, 2)
    repair = stall_repair(hass)
    assert repair is not None
    assert repair.translation_key == "heater_stalled"
    assert repair.severity is ir.IssueSeverity.WARNING
    assert not repair.is_fixable
    assert repair.translation_placeholders == {
        "name": "Dimplex Heater AM6532",
        "proxy": proxy.source,
    }
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and r.name.startswith("custom_components")
    ]
    assert len(warnings) == 1
    assert "check proxy" in warnings[0].getMessage()


async def test_given_the_repair_when_the_proxy_restarts_then_the_next_poll_removes_it(
    hass, fake_bt, freezer, caplog
) -> None:
    proxy, _ = await given_a_leaked_link(hass, fake_bt)
    await when_polls_pass(hass, freezer, 7)
    assert stall_repair(hass) is not None
    caplog.set_level(logging.INFO, "custom_components.dimplex_ble")

    proxy.restart()
    await when_polls_pass(hass, freezer, 1)

    assert stall_repair(hass) is None
    assert any(
        r.getMessage() == "Dimplex Heater AM6532 answers again; repair cleared"
        for r in caplog.records
    )


async def test_given_failed_polls_when_one_poll_succeeds_then_the_5_minutes_start_again(
    hass, fake_bt, freezer
) -> None:
    proxy, heater = await given_a_leaked_link(hass, fake_bt)
    await when_polls_pass(hass, freezer, 4)

    proxy.restart()
    await when_polls_pass(hass, freezer, 1)
    proxy.leak_link(heater.address)
    await when_polls_pass(hass, freezer, 5)

    assert stall_repair(hass) is None


async def test_given_the_proxy_offline_when_polls_fail_then_no_repair_until_5_minutes_after_it_is_back(
    hass, fake_bt, freezer
) -> None:
    proxy, _ = await given_a_leaked_link(hass, fake_bt)
    proxy.runtime.available = False  # Home Assistant shows the proxy unavailable

    await when_polls_pass(hass, freezer, 10)
    assert stall_repair(hass) is None

    proxy.runtime.available = True
    await when_polls_pass(hass, freezer, 5)
    assert stall_repair(hass) is None
    await when_polls_pass(hass, freezer, 1)
    assert stall_repair(hass) is not None


async def test_given_a_heater_failing_since_start_up_when_setup_retries_for_5_minutes_then_the_repair_appears(
    hass, fake_bt, freezer
) -> None:
    """Every setup retry builds a new coordinator; the failure start survives."""
    proxy = given_proxy(fake_bt, force_disconnect=False)
    heater = FakeHeater(ADDRESS)
    proxy.add_heater(heater)
    proxy.bond_with(heater)
    proxy.leak_link(heater.address)

    await given_paired_heater(hass, fake_bt, proxy, heater, loads=False)
    [entry] = hass.config_entries.async_entries(DOMAIN)
    assert entry.state is ConfigEntryState.SETUP_RETRY

    await when_polls_pass(hass, freezer, 4)
    assert stall_repair(hass) is None
    await when_polls_pass(hass, freezer, 3)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert stall_repair(hass) is not None


async def test_given_a_repair_left_inactive_by_a_restart_when_polls_still_fail_then_it_appears_again(
    hass, fake_bt, freezer
) -> None:
    """The repair is not persistent: after a restart only an inactive record remains."""
    await given_a_leaked_link(hass, fake_bt)
    await when_polls_pass(hass, freezer, 7)
    registry = ir.async_get(hass)
    repair = stall_repair(hass)
    key = (DOMAIN, repair.issue_id)
    registry.issues[key] = dataclasses.replace(repair, active=False)

    await when_polls_pass(hass, freezer, 1)

    assert stall_repair(hass).active


async def test_given_the_repair_when_the_entry_is_removed_then_the_repair_goes_too(
    hass, fake_bt, freezer
) -> None:
    await given_a_leaked_link(hass, fake_bt)
    await when_polls_pass(hass, freezer, 7)
    [entry] = hass.config_entries.async_entries(DOMAIN)
    assert await hass.config_entries.async_unload(entry.entry_id)

    await async_remove_entry(hass, entry)

    assert stall_repair(hass) is None
    assert entry.entry_id not in hass.data[FAILING_SINCE]


async def test_given_a_heater_other_proxies_hear_when_its_proxy_fails_for_5_minutes_then_the_repair_says_to_move_it(
    hass, fake_bt, freezer
) -> None:
    proxy = given_proxy(fake_bt, force_disconnect=False)
    other = given_proxy(fake_bt, "14:C1:9F:22:4C:DA")
    heater = FakeHeater(ADDRESS)
    await given_paired_heater(hass, fake_bt, proxy, heater)
    other.add_heater(heater)
    proxy.sees_heater = False  # out of the pinned proxy's range

    await when_polls_pass(hass, freezer, 7)
    repair = stall_repair(hass)
    assert repair.translation_key == "heater_out_of_reach"
    assert repair.translation_placeholders["proxy"] == proxy.source

    other.sees_heater = False  # now no proxy hears it
    await when_polls_pass(hass, freezer, 1)
    assert stall_repair(hass).translation_key == "heater_stalled"


@pytest.mark.parametrize("pinned_seen", [True, False])
async def test_a_stale_alternative_or_a_fresh_pinned_sighting_does_not_blame_range(
    hass, fake_bt, freezer, pinned_seen
) -> None:
    proxy = given_proxy(fake_bt)
    other = given_proxy(fake_bt, "14:C1:9F:22:4C:DA")
    heater = FakeHeater(ADDRESS)
    await given_paired_heater(hass, fake_bt, proxy, heater)
    other.add_heater(heater)
    if pinned_seen:
        proxy.connect_error = TimeoutError()
    else:
        proxy.sees_heater = False
        other.scanner.sighting_time = time.monotonic() - 120

    await when_polls_pass(hass, freezer, 7)
    assert stall_repair(hass).translation_key == "heater_stalled"

    proxy.sees_heater = False
    other.scanner.sighting_time = None
    await when_polls_pass(hass, freezer, 1)
    assert stall_repair(hass).translation_key == "heater_out_of_reach"


async def test_given_failed_polls_when_the_entry_is_disabled_for_a_while_then_that_time_does_not_count(
    hass, fake_bt, freezer
) -> None:
    await given_a_leaked_link(hass, fake_bt)
    [entry] = hass.config_entries.async_entries(DOMAIN)
    await when_polls_pass(hass, freezer, 4)

    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await when_polls_pass(hass, freezer, 10)
    await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    await when_polls_pass(hass, freezer, 2)

    assert stall_repair(hass) is None


async def test_given_the_repair_when_the_heater_asks_for_a_pin_then_it_counts_as_answering(
    hass, fake_bt, freezer, caplog
) -> None:
    proxy, heater = await given_a_leaked_link(hass, fake_bt)
    [entry] = hass.config_entries.async_entries(DOMAIN)
    await when_polls_pass(hass, freezer, 7)
    assert stall_repair(hass) is not None
    caplog.set_level(logging.INFO, "custom_components.dimplex_ble")

    proxy.restart()
    heater.bonded.clear()
    proxy.bonds.discard(heater.address)
    heater.pin = "000001"  # the stored PIN no longer works
    await when_polls_pass(hass, freezer, 1)

    assert entry.entry_id not in hass.data[FAILING_SINCE]
    assert stall_repair(hass) is None
    assert any(
        r.getMessage() == "Dimplex Heater AM6532 answers again; repair cleared"
        for r in caplog.records
    )


async def test_given_the_repair_when_the_proxy_goes_offline_then_the_repair_goes(
    hass, fake_bt, freezer
) -> None:
    proxy, _ = await given_a_leaked_link(hass, fake_bt)
    await when_polls_pass(hass, freezer, 7)
    assert stall_repair(hass) is not None

    proxy.runtime.available = False
    await when_polls_pass(hass, freezer, 1)

    assert stall_repair(hass) is None


async def test_given_a_heater_no_proxy_hears_when_polls_fail_for_5_minutes_then_the_repair_appears(
    hass, fake_bt, freezer
) -> None:
    """Out of range of every proxy, switched off, or a leaked link: one repair."""
    proxy = given_proxy(fake_bt)
    await given_paired_heater(hass, fake_bt, proxy, FakeHeater(ADDRESS))
    proxy.sees_heater = False

    await when_polls_pass(hass, freezer, 7)

    assert stall_repair(hass).translation_key == "heater_stalled"


@pytest.mark.parametrize(
    "unusable", ["passive", "no_responder", "offline", "no_connector"]
)
async def test_given_only_an_unusable_scanner_hears_the_heater_when_polls_fail_then_the_repair_is_the_general_one(
    hass, fake_bt, freezer, unusable
) -> None:
    proxy = given_proxy(fake_bt, force_disconnect=False)
    other = given_proxy(
        fake_bt, "14:C1:9F:22:4C:DA", responder=unusable != "no_responder"
    )
    other.connectable = unusable != "passive"
    other.runtime.available = unusable != "offline"
    if unusable == "no_connector":
        other.scanner.connector = None
    heater = FakeHeater(ADDRESS)
    await given_paired_heater(hass, fake_bt, proxy, heater)
    other.add_heater(heater)
    proxy.sees_heater = False

    await when_polls_pass(hass, freezer, 7)

    assert stall_repair(hass).translation_key == "heater_stalled"


async def test_given_a_proxy_without_the_responder_when_polls_fail_then_no_repair(
    hass, fake_bt, freezer
) -> None:
    """Home Assistant already reports the missing responder on the heater."""
    proxy, _ = await given_a_leaked_link(hass, fake_bt)
    proxy.runtime.services = {}  # the responder package was removed

    await when_polls_pass(hass, freezer, 10)

    assert stall_repair(hass) is None


@pytest.mark.parametrize("missing", ["scanner", "connector", "connectability"])
async def test_given_a_proxy_whose_scanner_cannot_connect_when_polls_fail_then_no_repair(
    hass, fake_bt, freezer, missing
) -> None:
    """API connected, but Home Assistant has no scanner that can connect yet."""
    proxy, _ = await given_a_leaked_link(hass, fake_bt)
    if missing == "scanner":
        proxy.scanner = None
    elif missing == "connector":
        proxy.scanner.connector = None
    else:
        proxy.connectable = False

    await when_polls_pass(hass, freezer, 10)

    assert stall_repair(hass) is None
