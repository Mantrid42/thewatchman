"""Check label updates and the ownership of individual references."""

from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.watchman.const import CONF_IGNORED_LABELS
from custom_components.watchman.coordinator import (
    FilterContext,
    WatchmanCoordinator,
    check_single_entity_status,
)
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er


async def test_label_changes(hass: HomeAssistant) -> None:
    """Adding or removing an owning device label refreshes monitored entities."""
    entry = MagicMock()
    entry.data = {CONF_IGNORED_LABELS: ["skip"]}
    unsubscribers = []
    entry.async_on_unload.side_effect = unsubscribers.append
    hub = MagicMock()
    hub.is_monitored_entity.side_effect = {"sensor.test"}.__contains__
    coordinator = WatchmanCoordinator(hass, None, entry, hub, version="test")
    registry = er.async_get(hass)
    entity = registry.async_get_or_create(
        "sensor", "test", "test", suggested_object_id="test"
    )
    ctx = FilterContext(registry, set(), {}, set(), {"skip"}, exclude_disabled=False)
    data = {"locations": {}, "automations": set(), "occurrences": [{}]}

    def included() -> bool:
        return (
            check_single_entity_status(hass, entity.entity_id, data, ctx, "entity")
            is not None
        )

    assert included()
    registry.async_update_entity(entity.entity_id, labels={"skip"})
    assert not included()
    registry.async_update_entity(entity.entity_id, labels=set())
    config = MockConfigEntry(domain="test")
    config.add_to_hass(hass)
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=config.entry_id, identifiers={("test", "1")}
    )
    registry.async_update_entity(entity.entity_id, device_id=device.id)
    await hass.async_block_till_done()
    unsubscribers.clear()
    coordinator.subscribe_to_events(entry)
    with patch.object(
        coordinator, "async_request_refresh", new_callable=AsyncMock
    ) as refresh:
        for labels in [{"skip"}, set()]:
            devices.async_update_device(device.id, labels=labels)
            await hass.async_block_till_done()
            refresh.assert_awaited_once()
            refresh.reset_mock()
            assert included() == (not labels)
        for unsubscribe in unsubscribers:
            unsubscribe()
        devices.async_update_device(device.id, labels={"skip"})
        await hass.async_block_till_done()
        refresh.assert_not_called()
    await coordinator.async_shutdown()


@pytest.mark.parametrize("item_type", ["entity", "action"])
async def test_shared_references(hass: HomeAssistant, item_type: str) -> None:
    """Only positively identified disabled owners justify exclusion."""
    ctx = FilterContext(
        er.async_get(hass),
        {"automation.off"},
        {"42": "automation.off"},
        set(),
        set(),
        exclude_disabled=True,
    )
    refs = [{"context": {"parent_type": "automation", "parent_id": "42"}}]
    data = {"locations": {}, "automations": {"42"}, "occurrences": refs}
    assert check_single_entity_status(hass, "light.gone", data, ctx, item_type) is None
    for kind, owner in [
        ("automation", "enabled"),
        ("automation", None),
        ("dashboard", None),
        ("script", "42"),
        (None, None),
    ]:
        refs.append(
            {"context": {"parent_type": kind, "parent_id": owner} if kind else None}
        )
        assert (
            check_single_entity_status(hass, "light.gone", data, ctx, item_type) == refs
        )
        refs.pop()
