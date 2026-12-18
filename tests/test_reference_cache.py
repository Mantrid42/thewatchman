"""Inspect actual YAML, storage and incremental database reads."""

import os
from pathlib import Path
from unittest.mock import patch

from custom_components.watchman.utils import parser_core
import pytest


@pytest.mark.parametrize("syntax", ["service", "action"])
async def test_scene_lifetime(tmp_path: Path, syntax: str) -> None:
    """Removing a definition must expose references in untouched dashboards."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    dashboard = storage / "lovelace.power"
    dashboard.write_text("""{
      "version": 1, "key": "lovelace.power",
      "data": {"config": {"views": [{"cards": [
        {"entities": ["scene.previous", "scene.missing", "light.is_real"]},
        {"tap_action": {"action": "perform-action", "perform_action": "light.missing"}}
      ]}]}}
    }""")
    source = tmp_path / "automation.yaml"
    source.write_text(f"""- {syntax}: scene.create
  data:
    scene_id: previous
    snapshot_entities: [climate.lounge]
- action: scene.create
  data:
    scene_id: "{{{{ states('sensor.dynamic') }}}}"
""")
    db = str(tmp_path / "test.db")
    parser = parser_core.WatchmanParser(db)
    await parser.async_parse(
        str(tmp_path),
        [],
        custom_domains=["scene", "light", "sensor", "climate", "lovelace"],
    )
    assert {row[0] for row in parser.get_found_items()} == {
        "scene.create",
        "scene.missing",
        "climate.lounge",
        "sensor.dynamic",
        "light.is_real",
        "light.missing",
    }
    parser = parser_core.WatchmanParser(db)
    with patch.object(
        parser_core, "process_file_sync", wraps=parser_core.process_file_sync
    ) as process:
        await parser.async_parse(str(tmp_path), [])
        process.assert_not_called()
        source.unlink()
        await parser.async_parse(str(tmp_path), [])
        process.assert_not_called()
    assert "scene.previous" in {row[0] for row in parser.get_found_items("entity")}


async def test_force_and_selectors(tmp_path: Path) -> None:
    """Keep targets, nested lists, templates and real actions."""
    path = tmp_path / "automations.yaml"
    path.write_text("""triggers:
  - trigger: light.turned_on
    target: {entity_id: light.is_on}
conditions:
  - condition: timer.is_idle
    target: {entity_id: timer.real}
  - condition: and
    conditions:
      - condition: climate.future_selector
      - condition: "{{ is_state('sensor.real', 'on') }}"
actions:
  - action: light.gone
""")
    parser = parser_core.WatchmanParser(str(tmp_path / "test.db"))
    await parser.async_parse(str(tmp_path), [])
    path.write_text("entity_id: sensor.changed")
    os.utime(path, (1, 1))
    await parser.async_parse(str(tmp_path), [])
    assert {row[0] for row in parser.get_found_items()} == {
        "light.is_on",
        "timer.real",
        "sensor.real",
        "light.gone",
    }
    await parser.async_parse(str(tmp_path), [], ignore_mtime=True)
    assert [row[0] for row in parser.get_found_items()] == ["sensor.changed"]
