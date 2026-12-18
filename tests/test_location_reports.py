"""Exercise real parser, cache, hub and both report formats."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.watchman.coordinator import WatchmanCoordinator
from custom_components.watchman.hub import WatchmanHub
from custom_components.watchman.utils.report import (
    REPORT_ENTRY_TYPE_ENTITY,
    REPORT_ENTRY_TYPE_SERVICE,
    table_renderer,
    text_renderer,
)
from custom_components.watchman.utils.utils import format_occurrences

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er


async def test_locations(hass: HomeAssistant, tmp_path: Path) -> None:
    """Repeated names, file paths and line numbers do not identify a context."""
    (tmp_path / "automations.yaml").write_text("""- alias: Evening
  id: '42'
  triggers: []
  actions:
    - action: light.absent
      target: {entity_id: sensor.lost}
    - entity_id: sensor.lost
- alias: Evening
  id: '43'
  use_blueprint:
    path: example.yaml
    input: {target: sensor.lost}
- alias: Morning
  triggers: []
  actions: [{entity_id: sensor.lost}]
""")
    (tmp_path / "scripts.yaml").write_text("""restore:
  alias: Restore lounge
  sequence:
    - action: light.absent
      target: {entity_id: sensor.lost}
""")
    (tmp_path / "panel.yaml").write_text("""title: Garage
views:
  - path: lighting
    cards:
      - type: conditional
        card: {type: custom:tile, name: Lamps, entity: sensor.lost}
  - cards: [{type: tile, entity: sensor.lost}]
""")
    storage = tmp_path / ".storage"
    storage.mkdir()
    (storage / "lovelace.power").write_text("""{
  "version": 1, "key": "lovelace.power",
  "data": {"config": {"views": [
    {"title": "Solar", "path": "pv", "sections": [
      {"type": "grid", "cards": [
        {"type": "vertical-stack", "title": "Generation", "cards": [
          {"type": "entities", "entities": [
            {"entity": "sensor.lost", "name": "Wrong label"}
          ]},
          {"type": "horizontal-stack", "cards": [
            {"type": "custom:plot", "title": "Output", "entity": "sensor.lost",
             "tap_action": {"action": "perform-action", "perform_action": "light.absent"}}
          ]}
        ]}
      ]}
    ]},
    {"title": "Usage", "cards": [
      {"title": "Daily", "entity": "sensor.lost"}, {"title": "Daily", "entity": "sensor.lost"}
    ]}
  ]}}
}""")
    hass.data["lovelace"] = SimpleNamespace(
        dashboards={
            "energy-panel": SimpleNamespace(config={"id": "power", "title": "Power"}),
        }
    )
    hub = WatchmanHub(hass, str(tmp_path / "test.db"))
    hass.config.config_dir = str(tmp_path)
    await hub.async_parse([])
    items = await hub.async_get_all_items()
    entities, actions = items["entities"], items["services"]
    refs = entities["sensor.lost"]["occurrences"]
    result = format_occurrences([*reversed(refs), *refs], 0)
    repeated_groups = 2
    assert result.count("🤖 Evening") == repeated_groups
    assert "automations.yaml:6,7" in result
    assert "automations.yaml:12" in result
    assert "Morning\n   automations.yaml:15" in result
    assert "📜 Restore lounge\n   scripts.yaml:5" in result
    assert "📊 Power → Solar → Generation\n   .storage/lovelace.power:8" in result
    assert "Wrong label" not in result
    assert result.count("Power → Usage → Daily") == repeated_groups
    assert "Garage → lighting → Lamps" in result
    assert "Garage → View 2" in result
    assert "Power → Solar → Output" in result
    assert "Power" not in format_occurrences(refs, 0, compact=True)
    generation_line = 8
    context = next(ref["context"] for ref in refs if ref["line"] == generation_line)
    assert context["view_path"] == "pv"
    assert context["dashboard_url"] == "energy-panel"
    assert context["parent_id"] is None

    coordinator = WatchmanCoordinator(hass, None, MagicMock(), hub, version="test")
    with patch("custom_components.watchman.coordinator.get_config", return_value=[]):
        er.async_get(hass).async_get_or_create(
            "automation", "automation", "42", suggested_object_id="evening"
        )
        hass.states.async_set("automation.evening", "off")
        for kind, parsed, key in [
            (REPORT_ENTRY_TYPE_ENTITY, entities, "sensor.lost"),
            (REPORT_ENTRY_TYPE_SERVICE, actions, "light.absent"),
        ]:
            missing = {key: parsed[key]["occurrences"]}
            coordinator.annotate_report(missing)
            for renderer in (text_renderer, table_renderer):
                rendered = renderer(hass, kind, missing, parsed)
                assert "Evening (off)" in rendered
                assert "Restore lounge" in rendered
                assert "Power → Solar → Output" in rendered
    await coordinator.async_shutdown()


def test_wrapped_alias() -> None:
    """Long names and line lists must stay inside the configured width."""
    refs = [
        {
            "path": "scripts.yaml",
            "line": number,
            "context": {"parent_type": "script", "parent_alias": "Restore " * 12},
        }
        for number in (120, 3, 3, 25)
    ]
    width = 24
    result = format_occurrences(refs, width)
    assert all(len(line) == width for line in result.splitlines())
    assert "scripts.yaml:3,25,120" in result
