import asyncio
from collections.abc import Awaitable, Callable, Generator
import contextlib
from dataclasses import dataclass, replace
import datetime
import fnmatch
from functools import partial
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, NotRequired, TypedDict

import yaml

from homeassistant.core import HomeAssistant

from ..const import DB_TIMEOUT
from .logger import _LOGGER
from .parser_const import (
    ACTION_KEYS,
    BUNDLED_IGNORED_ITEMS,
    CONFIG_ENTRY_DOMAINS,
    ESPHOME_ALLOWED_KEYS,
    ESPHOME_PATH_SEGMENT,
    HA_DOMAINS,
    IGNORED_BRANCH_KEYS,
    IGNORED_DIRS,
    IGNORED_VALUE_KEYS,
    JSON_FILE_EXTS,
    MAX_FILE_SIZE,
    PLATFORMS,
    REGEX_ENTITY_BOUNDARY,
    REGEX_ENTITY_SUFFIX,
    REGEX_OPTIONAL_STATES,
    REGEX_STRICT_SERVICE,
    STORAGE_WHITELIST_PATTERNS,
    YAML_FILE_EXTS,
)
from .yaml_loader import LineLoader

_ITEM_COLUMNS = "SELECT fi.entity_id, pf.path, fi.line, fi.item_type, fi.parent_type, fi.parent_alias, fi.parent_id"
_VISIBLE_ITEMS = """
    FROM found_items fi
    JOIN processed_files pf ON fi.file_id = pf.file_id
    WHERE fi.item_type != 'scene_definition'
      AND (fi.item_type != 'entity' OR fi.entity_id NOT IN (
          SELECT entity_id FROM found_items WHERE item_type = 'scene_definition'
      ))
"""


FOUND_ITEMS_QUERY = _ITEM_COLUMNS + _VISIBLE_ITEMS


@dataclass
class ParseResult:
    """Dataclass to hold parse statistics."""

    duration: float
    timestamp: str
    ignored_files_count: int
    processed_files_count: int


@dataclass(frozen=True)
class ParserContext:
    """Immutable context object passed during recursion."""

    is_active: bool = False
    parent_type: str | None = None
    parent_id: str | None = None
    parent_alias: str | None = None
    location: dict[str, str] | None = None


DEFAULT_CONTEXT = ParserContext()


class FoundItem(TypedDict):
    """Structure of an item found by the parser."""

    line: int
    entity_id: str
    item_type: str
    is_key: bool
    key_name: str | None
    is_automation_context: bool
    parent_type: str | None
    parent_id: str | None
    parent_alias: str | None
    location: NotRequired[dict[str, str] | None]

def get_domains(hass: HomeAssistant | None = None) -> list[str]:
    """Return a list of valid domains."""
    platforms = PLATFORMS
    try:
        from homeassistant.const import Platform #noqa: PLC0415, I001
        platforms = [platform.value for platform in Platform]
    except ImportError:
        pass

    extra_domains = []
    if hass:
        with contextlib.suppress(Exception):
            extra_domains = list(hass.services.async_services().keys())

    return sorted(set(platforms + HA_DOMAINS + extra_domains))

_ALL_DOMAINS = get_domains()

def _compile_entity_pattern(domains: list[str]) -> re.Pattern:
    """Compile entity regex from a list of domains (factory method)."""
    domain_part = "|".join(domains)
    pattern = (
        f"{REGEX_ENTITY_BOUNDARY}{REGEX_OPTIONAL_STATES}(({domain_part})"
        f"{REGEX_ENTITY_SUFFIX})"
    )
    return re.compile(pattern, re.IGNORECASE)


# Regex patterns to identify entitites definitions
_ENTITY_PATTERN = _compile_entity_pattern(_ALL_DOMAINS)

# Regex patterns to identify actions (services) definitions
_SERVICE_PATTERN = re.compile(
    r"(?:service|action):\s*([a-z_0-9]+\.[a-z0-9_]+)",
    re.IGNORECASE
)


# Core Logic Functions

def _detect_file_type(filepath: str) -> str:
    path = Path(filepath)
    filename = path.name
    ext = path.suffix.lower()

    # 1. Check for ESPHome path segment (Specific YAML)
    if ESPHOME_PATH_SEGMENT in path.parts:
        # Ensure it is actually a yaml file
        if ext in YAML_FILE_EXTS:
            return "esphome_yaml"

    # 2. Standard YAML files (Prioritize over 'lovelace' prefix)
    if ext in YAML_FILE_EXTS:
        return "yaml"

    # 3. Specific JSON storage whitelist
    for pattern in STORAGE_WHITELIST_PATTERNS:
        if fnmatch.fnmatch(filename, pattern):
            return "json"

    # 4. Standard JSON files
    if ext in JSON_FILE_EXTS:
        return "json"

    return "unknown"

def _is_automation(node: dict) -> bool:
    """Check if a node looks like an automation definition."""
    has_trigger = "trigger" in node or "triggers" in node
    has_action = "action" in node or "actions" in node

    if has_trigger and has_action:
        # Avoid false positives for Template configuration files (trigger-based templates)
        # These files have trigger/action but also other keys like binary_sensor, sensor, etc.
        # An automation dict should mostly contain automation keys.
        # Heuristic: If it has keys typical for integrations, it's not an automation.
        forbidden_keys = {'sensor', 'binary_sensor', 'image', 'number', 'select', 'weather', 'button', 'template', 'homeassistant', 'script', 'scene'}
        return not any(k in node for k in forbidden_keys)
    return False

def _is_script(node: dict) -> bool:
    """Check if a node looks like a script definition."""
    return "sequence" in node


def is_template(value: str) -> bool:
    """Check if the string contains Jinja2 or JS template markers.

    Detects markers anywhere in the string to handle inline templates.
    """
    # Fast string search is more efficient than regex for this
    return (
        "{{" in value
        or "{%" in value
        or "{#" in value
        or "[[[" in value
    )


def _scan_string_for_entities(
    content: str,
    results: list[FoundItem],
    line_no: int,
    key_name: str | None,
    context: ParserContext,
    entity_pattern: re.Pattern,
    expected_item_type: str = "entity",
) -> None:
    """Scan a string for entities using various heuristics."""
    matches = list(entity_pattern.finditer(content))
    for match in matches:
        entity_id = match.group(1)

        if _is_part_of_concatenation(content, match):
            continue

        if match.end(1) < len(content) and content[match.end(1)] == "*":
            continue

        if entity_id.endswith("_"):
            continue

        # Word Boundary Check (Heuristic 18)
        end_idx = match.end(1)
        if end_idx < len(content):
            next_char = content[end_idx]
            if next_char in ("-", "{", "["):
                continue
            if next_char == ".":
                if "states." not in match.group(0).lower():
                    continue

        remaining_text = content[match.end(1) :].lstrip()
        if remaining_text.startswith("("):
            continue

        results.append(
            {
                "line": line_no or 0,
                "entity_id": entity_id,
                "item_type": expected_item_type,
                "is_key": False,
                "key_name": key_name,
                "is_automation_context": context.is_active,
                "parent_type": context.parent_type,
                "parent_id": context.parent_id,
                "parent_alias": context.parent_alias,
                "location": context.location,
            }
        )


def _yield_template_lines(content: str) -> Generator[tuple[str, str, int], None, None]:
    """Yields lines from a template with their heuristic type and line offset.

    Yields:
        (line_content, item_type, line_offset_index)
    """
    for i, line in enumerate(content.splitlines()):
        line_stripped = line.strip()
        if not line_stripped:
            continue

        # Reuse is_template to avoid DRY violation
        if is_template(line_stripped):
            yield line_stripped, "entity", i
        elif REGEX_STRICT_SERVICE.match(line_stripped):
            yield line_stripped, "service", i
        else:
            yield line_stripped, "entity", i


def _derive_context(
    node: dict, parent_context: ParserContext, parent_key: str | None = None
) -> ParserContext:
    """Derive the context for a node based on its content and parent key.

    If the node defines an automation or script, return a new context.
    Otherwise, return the parent context.
    """
    if not isinstance(node, dict):
        return parent_context

    # guard: if we are already inside a defined context (Automation or Script),
    # do not allow nested structures (like repeat, choose) to redefine it.
    if parent_context.is_active:
        return parent_context

    c_id = node.get("id")
    c_alias = node.get("alias")

    # Heuristic: use parent key as ID if no explicit ID is present
    # This is common in named scripts: `script_name: { sequence: ... }`
    if not c_id and parent_key and _is_script(node):
        c_id = parent_key

    if _is_automation(node) or (
        "use_blueprint" in node and ("id" in node or "alias" in node)
    ):
        return ParserContext(
            is_active=True,
            parent_type="automation",
            parent_id=str(c_id) if c_id else None,
            parent_alias=str(c_alias) if c_alias else None,
        )

    if _is_script(node):
        return ParserContext(
            is_active=True,
            parent_type="script",
            parent_id=str(c_id) if c_id else None,
            parent_alias=str(c_alias) if c_alias else None,
        )

    return parent_context


def _title(value: Any) -> str:
    """Use only literal scalar names, without evaluating template expressions."""
    if not isinstance(value, str) or is_template(value) or getattr(value, "is_tag", False):
        return ""
    return " ".join(value.split())


def _location_context(
    node: dict, parent: ParserContext, key: str | None, position: str, index: int | None
) -> ParserContext:
    """Track structural identity independently of names, lines and owner IDs."""
    if parent.parent_type == "dashboard":
        location = dict(parent.location or {})
        if key == "views" and index is not None:
            location.update(
                view_title=_title(node.get("title")),
                view_path=_title(node.get("path")),
                view_number=str(index + 1),
            )
        elif key in {"cards", "card", "sections", "badges", "hui_card"}:
            title = _title(node.get("title")) or _title(node.get("name"))
            if title:
                location["card_title"] = title
        else:
            return parent
        return replace(parent, location={**location, "group": position})

    if parent.parent_type or parent.is_active:
        return parent
    if isinstance(node.get("views"), list):
        return ParserContext(
            parent_type="dashboard",
            location={"dashboard_title": _title(node.get("title")), "group": position},
        )

    owner = _derive_context(node, parent, key if index is None else None)
    if owner is not parent:
        return replace(owner, location={"group": position})

    name = _title(node.get("name"))
    if name and isinstance(node.get("entities"), dict):
        owner = ParserContext(parent_type="scene", parent_alias=name, location={"group": position})
    elif name and any(k in node for k in ("state", "value_template")):
        owner = ParserContext(parent_type="template", parent_alias=name, location={"group": position})
    return owner


def _is_part_of_concatenation(text: str, match: re.Match) -> bool:
    start, end = match.span(1)

    pre_quote = None
    pre_quote_idx = -1
    for i in range(start - 1, -1, -1):
        char = text[i]
        if char.isspace():
            continue
        if char in ["'", '"']:
            pre_quote = char
            pre_quote_idx = i
            break
        break

    if not pre_quote:
        return False

    post_quote = None
    post_quote_idx = -1
    for i in range(end, len(text)):
        char = text[i]
        if char.isspace():
            continue
        if char == pre_quote:
            post_quote = char
            post_quote_idx = i
            break
        break

    if not post_quote:
        return False

    # Check left of pre_quote
    for i in range(pre_quote_idx - 1, -1, -1):
        char = text[i]
        if char.isspace():
            continue
        if char in ['+', '~', '%']:
            return True
        break

    # Check right of post_quote
    for i in range(post_quote_idx + 1, len(text)):
        char = text[i]
        if char.isspace():
            continue
        if char in ['+', '~', '%']:
            return True
        if char == '.' and text[i:].startswith(".format"):
             return True
        break

    return False

def _sanitize_jinja_comments(text: str) -> str:
    """Replace Jinja comments with newlines to preserve line numbers."""
    def repl(match):
        return "\n" * match.group(0).count("\n")

    # We use non-greedy matching .*? inside {# ... #}
    # DOTALL flag is needed so . matches newlines
    return re.sub(r"{#.*?#}", repl, text, flags=re.DOTALL)


def _index_scene(data: dict, results: list[FoundItem]) -> None:
    """Keep declarations in the index without exposing them as references."""
    # Index literal scene declarations alongside their source file. Resolve
    # them at read time so unchanged files retain their original references.
    if data.get("action", data.get("service")) == "scene.create":
        payload = data.get("data") or data.get("data_template")
        scene_id = payload.get("scene_id") if isinstance(payload, dict) else None
        if (
            isinstance(scene_id, str)
            and not getattr(scene_id, "is_tag", False)
            and re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", scene_id)
        ):
            results.append({
                "line": getattr(scene_id, "line", 0),
                "entity_id": f"scene.{scene_id}",
                "item_type": "scene_definition",
                "is_key": False,
                "key_name": "scene_id",
                "is_automation_context": False,
                "parent_type": None,
                "parent_id": None,
                "parent_alias": None,
            })


def _recursive_search(
    data: Any,
    breadcrumbs: list[Any],
    results: list[FoundItem],
    file_type: str = "yaml",
    entity_pattern: re.Pattern = _ENTITY_PATTERN,
    current_context: ParserContext | None = None,
    expected_item_type: str = "entity",
    parent_key: str | None = None,
    position: tuple[int, ...] = (0,),
) -> None:
    """Recursively search for entities and services."""
    current_context = current_context or DEFAULT_CONTEXT
    if isinstance(data, dict):
        index = position[-1] if breadcrumbs and isinstance(breadcrumbs[-1], list) else None
        current_context = _location_context(data, current_context, parent_key, ".".join(map(str, position)), index)

    is_esphome = file_type == "esphome_yaml"

    if isinstance(data, dict):
        _index_scene(data, results)
        for offset, (key, value) in enumerate(data.items()):
            line_no = getattr(key, "line", None)

            # exclude whole branch with key name from IGNORED_BRANCH_KEYS
            if isinstance(key, str) and key.lower() in IGNORED_BRANCH_KEYS:
                continue

            # 1. Check Key (Skip if ESPHome mode)
            if isinstance(key, str) and not is_esphome:
                matches = list(entity_pattern.finditer(key))
                for match in matches:
                    entity_id = match.group(1)

                    if _is_part_of_concatenation(key, match):
                        continue

                    if match.end(1) < len(key) and key[match.end(1)] == "*":
                        continue

                    if entity_id.endswith("_"):
                        continue

                    # Word Boundary Check (Heuristic 18)
                    end_idx = match.end(1)
                    if end_idx < len(key):
                        next_char = key[end_idx]
                        if next_char == "-":
                            continue
                        if next_char == ".":
                            if "states." not in match.group(0).lower():
                                continue

                    remaining_text = key[match.end(1) :].lstrip()
                    if remaining_text.startswith("("):
                        continue

                    results.append(
                        {
                            "line": line_no or 0,
                            "entity_id": entity_id,
                            "item_type": "entity",  # Keys are usually entities
                            "is_key": True,
                            "key_name": key,
                            "is_automation_context": current_context.is_active,
                            "parent_type": current_context.parent_type,
                            "parent_id": current_context.parent_id,
                            "parent_alias": current_context.parent_alias,
                            "location": current_context.location,
                        }
                    )

            # Determine expected type for value
            is_action_key = (
                isinstance(key, str)
                and key.lower() in ACTION_KEYS
            )
            next_type = "service" if is_action_key else "entity"

            _recursive_search(
                value,
                [*breadcrumbs, data],
                results,
                file_type,
                entity_pattern,
                current_context,
                next_type,
                parent_key=key,
                position=(*position, offset),
            )

    elif isinstance(data, list):
        for offset, item in enumerate(data):
            # List items inherit expected_item_type from parent
            # List items inherit parent_key from parent (e.g. entity_id: [item1, item2])
            _recursive_search(
                item,
                [*breadcrumbs, data],
                results,
                file_type,
                entity_pattern,
                current_context,
                expected_item_type,
                parent_key=parent_key,
                position=(*position, offset),
            )

    elif isinstance(data, str):
        # Check Value
        if getattr(data, "is_tag", False):
            return

        line_no = getattr(data, "line", None)
        key_name = parent_key

        # Only a bare selector names an implementation. Lists, templates
        # and surrounding text can still contain real references.
        if (
            key_name in IGNORED_VALUE_KEYS
            and breadcrumbs
            and isinstance(breadcrumbs[-1], dict)
            and re.fullmatch(r"[a-z0-9_]+[.][a-z0-9_]+", data.strip())
        ):
            return

        # Sanitize Jinja comments to avoid false positives inside comments
        # We process a copy so we don't modify the original 'data' object which might have attributes
        processed_data = _sanitize_jinja_comments(data)

        # ESPHome Mode: Only process value if key_name is allowed
        if is_esphome:
            if not key_name or str(key_name).lower() not in ESPHOME_ALLOWED_KEYS:
                return

        # Handle Action Templates
        # Check original 'data' for template markers because 'processed_data' might have had them stripped (e.g. comments)
        # but we still want to process line offsets correctly if it was a template structure.
        if expected_item_type == "service" and is_template(data):
            # Check if this is a block scalar (starts with > or |)
            # If so, the content physically starts on the next line relative to line_no
            is_block_scalar = getattr(data, "style", None) in (">", "|")
            base_offset = 1 if is_block_scalar else 0

            for line, line_type, offset in _yield_template_lines(processed_data):
                # Calculate precise line number
                current_line = (line_no or 0) + offset + base_offset

                if line_type == "service":
                    # Add directly as service
                    results.append(
                        {
                            "line": current_line,
                            "entity_id": line,
                            "item_type": "service",
                            "is_key": False,
                            "key_name": key_name,
                            "is_automation_context": current_context.is_active,
                            "parent_type": current_context.parent_type,
                            "parent_id": current_context.parent_id,
                            "parent_alias": current_context.parent_alias,
                            "location": current_context.location,
                        }
                    )
                else:
                    # Scan for entities within this line
                    _scan_string_for_entities(
                        line,
                        results,
                        current_line,
                        key_name,
                        current_context,
                        entity_pattern,
                    )
            return  # Done processing this string

        # Standard Processing
        # Check for Entities
        _scan_string_for_entities(
            processed_data,
            results,
            line_no or 0,
            key_name,
            current_context,
            entity_pattern,
            expected_item_type,
        )

        # Check for Services (e.g. "service: light.turn_on" inside a string template)
        matches_svc = list(_SERVICE_PATTERN.finditer(processed_data))
        for match in matches_svc:
            service_id = match.group(1)

            results.append(
                {
                    "line": line_no or 0,
                    "entity_id": service_id,
                    "item_type": "service",
                    "is_key": False,
                    "key_name": key_name,
                    "is_automation_context": current_context.is_active,
                    "parent_type": current_context.parent_type,
                    "parent_id": current_context.parent_id,
                    "parent_alias": current_context.parent_alias,
                    "location": current_context.location,
                }
            )


def _parse_config_entries_file(
    data: dict,
    results: list[FoundItem],
    file_type: str,
    entity_pattern: re.Pattern,
) -> None:
    """Parse core.config_entries to extract only relevant domains."""
    if not isinstance(data, dict):
        return

    entries = data.get("data", {}).get("entries", [])
    if not isinstance(entries, list):
        return

    for entry in entries:
        if not isinstance(entry, dict):
            continue

        domain = entry.get("domain")
        if domain not in CONFIG_ENTRY_DOMAINS:
            continue

        # Create Context
        context = ParserContext(
            is_active=True,
            parent_type=f"helper_{domain}",
            parent_alias=entry.get("title") or entry.get("options", {}).get("name"),
            parent_id=entry.get("entry_id"),
        )

        # Recursive Search on this entry only
        _recursive_search(
            entry,
            [],
            results,
            file_type,
            entity_pattern,
            current_context=context,
        )


def _parse_content(content: str, file_type: str, filepath: str | None = None, logger: logging.Logger | None = None, entity_pattern: re.Pattern = _ENTITY_PATTERN) -> list[FoundItem]:
    """Parses YAML/JSON content and extracts entities.

    Returns a list of FoundItem dictionaries.
    """
    if file_type == 'unknown':
        return []

    try:
        # JSON is valid YAML 1.2
        data = yaml.load(content, Loader=LineLoader)
    except yaml.YAMLError as e:
        if logger:
            logger.error(f"Error parsing content in {filepath or 'unknown'}: {e}")
        return []
    except Exception as e:
        if logger:
             logger.error(f"Critical error parsing content in {filepath or 'unknown'}: {e}")
        return []

    results: list[FoundItem] = []
    if data:
        # Check for core.config_entries
        if filepath and filepath.endswith("core.config_entries"):
            _parse_config_entries_file(data, results, file_type, entity_pattern)
        else:
            if filepath and isinstance(data, dict) and "version" in data and "data" in data:
                path = Path(filepath)
                if path.parent.name == ".storage" and path.name.startswith("lovelace") and data.get("key") == path.name:
                    del data["key"]
            _recursive_search(data, [], results, file_type, entity_pattern)

    # Deduplication
    unique_results: list[FoundItem] = []
    seen = set()
    for item in results:
        signature = (
            item["entity_id"],
            item["line"],
            item["item_type"],
            item["parent_id"],
            item["parent_type"],
            (item.get("location") or {}).get("group"),
        )

        if signature in seen:
            continue

        seen.add(signature)
        unique_results.append(item)

    return unique_results

def process_file_sync(filepath: str, entity_pattern: re.Pattern = _ENTITY_PATTERN) -> tuple[int, list[FoundItem], str]:
    """Process a single file synchronously.

    This function is intended to be run in an executor.
    Returns a tuple of (count, items, detected_file_type).
    """
    file_type = _detect_file_type(filepath)

    if file_type == 'unknown':
        return 0, [], 'unknown'

    try:
        path = Path(filepath)
        content = path.read_text(encoding="utf-8")
        # Call the engine
        items = _parse_content(content, file_type, filepath, _LOGGER, entity_pattern)

        return len(items), items, file_type

    except Exception as e:
        _LOGGER.error(f"Critical error processing {filepath}: {e}")
        return 0, [], file_type


async def default_async_executor(func: Callable, *args: Any) -> Any:
    """Default executor that runs the synchronous function in a thread."""
    return await asyncio.to_thread(func, *args)


def _is_file_ignored(path_obj: Path, cwd: Path, ignored_patterns: list[str]) -> bool:
    """Check if file path matches any ignored pattern."""
    abs_path_str = str(path_obj)
    try:
        rel_path_cwd = str(path_obj.relative_to(cwd))
    except ValueError:
        rel_path_cwd = abs_path_str

    for pattern in ignored_patterns:
        if fnmatch.fnmatch(abs_path_str, pattern) or fnmatch.fnmatch(
            rel_path_cwd, pattern
        ):
            _LOGGER.debug(f"Parser: file {abs_path_str} skipped due to ignored pattern")
            return True
    return False


def _scan_files_sync(root_path: str, ignored_patterns: list[str], enforce_file_size: bool = True) -> tuple[list[dict[str, Any]], int]:
    """Scan files syncronously using os.walk (blocking).

    Executed as a single job in the executor.
    """
    scanned_files = []
    ignored_count = 0
    cwd = Path.cwd()

    # 1. Main recursive scan (os.walk)
    for root, dirs, files in os.walk(root_path, topdown=True):
        # Prune ignored directories
        # Remove ignored dirs and hidden dirs from traversal
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".")]

        root_path_obj = Path(root)
        for file in files:
            abs_path_obj = root_path_obj / file
            # Extension check
            if abs_path_obj.suffix.lower() not in YAML_FILE_EXTS:
                continue

            if _is_file_ignored(abs_path_obj, cwd, ignored_patterns):
                ignored_count += 1
                continue

            # Stat
            try:
                stat_res = abs_path_obj.stat()
                if enforce_file_size and stat_res.st_size > MAX_FILE_SIZE:
                    _LOGGER.warning(f"Parser: file {abs_path_obj} skipped due to size ({stat_res.st_size} > {MAX_FILE_SIZE}).")
                    _LOGGER.warning('Switch off "Enforce max file size limit" in the integration options to parse large files.')
                    ignored_count += 1
                    continue

                scanned_files.append(
                    {
                        "path": str(abs_path_obj),
                        "mtime": stat_res.st_mtime,
                        "size": stat_res.st_size,
                    }
                )
            except OSError as e:
                if abs_path_obj.is_symlink():
                    _LOGGER.warning(f"Skipping broken symlink: {abs_path_obj}")
                else:
                    _LOGGER.error(f"Error accessing file {abs_path_obj}: {e}")

    # 2. Targeted scan of .storage
    storage_path_obj = Path(root_path) / ".storage"
    if storage_path_obj.is_dir():
        for file_path_obj in storage_path_obj.iterdir():
            if not file_path_obj.is_file():
                continue

            filename = file_path_obj.name

            is_whitelisted = False
            for pattern in STORAGE_WHITELIST_PATTERNS:
                if fnmatch.fnmatch(filename, pattern):
                    is_whitelisted = True
                    break

            if is_whitelisted:
                if _is_file_ignored(file_path_obj, cwd, ignored_patterns):
                    ignored_count += 1
                    continue

                try:
                    stat_res = file_path_obj.stat()
                    if enforce_file_size and stat_res.st_size > MAX_FILE_SIZE:
                        _LOGGER.warning(f"Parser: file {abs_path_obj} skipped due to size ({stat_res.st_size} > {MAX_FILE_SIZE}).")
                        _LOGGER.warning('Switch off "Enforce max file size limit" in the integration options to parse large files.')
                        ignored_count += 1
                        continue

                    scanned_files.append(
                        {
                            "path": str(file_path_obj),
                            "mtime": stat_res.st_mtime,
                            "size": stat_res.st_size,
                        }
                    )
                except OSError as e:
                    _LOGGER.error(f"Error accessing file {file_path_obj}: {e}")

    return scanned_files, ignored_count


# --- WatchmanParser ---

class WatchmanParser:
    """Parses HA configuration files to extract entities and actions."""

    def __init__(self, db_path: str, executor: Callable[..., Awaitable[Any]] | None = None) -> None:
        self.db_path = db_path
        # default_async_executor is used by parser CLI
        self.executor = executor or default_async_executor

    @contextlib.contextmanager
    def _db_session(self) -> Generator[sqlite3.Connection]:
        """Context manager for database connections."""
        try:
            conn = self._init_db(self.db_path)
            try:
                yield conn
            finally:
                conn.close()
        except sqlite3.DatabaseError as e:
            _LOGGER.error(f"Database error in {self.db_path}: {e}")
            raise

    def _configure_connection(self, conn: sqlite3.Connection) -> None:
        """Apply runtime settings to the connection.

        These operations should not trigger extra i/o writes and
        can be applied each time database is opened"""

        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = TRUNCATE;")
        conn.execute("PRAGMA synchronous = OFF;")

    def _create_fresh_db(self, db_path: str) -> sqlite3.Connection:
        """Create a fresh database with the current schema."""
        from ..const import CURRENT_DB_SCHEMA_VERSION

        conn = sqlite3.connect(db_path, timeout=DB_TIMEOUT)
        try:
            c = conn.cursor()

            # Set pragmas ensuring they are active for creation
            self._configure_connection(conn)

            c.execute(
                """CREATE TABLE IF NOT EXISTS processed_files (
                            file_id INTEGER PRIMARY KEY AUTOINCREMENT,
                            scan_date TEXT,
                            path TEXT UNIQUE,
                            entity_count INTEGER,
                            file_type TEXT
                        )"""
            )

            c.execute(
                """CREATE TABLE IF NOT EXISTS found_items (
                            item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                            file_id INTEGER,
                            line INTEGER,
                            entity_id TEXT,
                            item_type TEXT DEFAULT 'entity',
                            is_key BOOLEAN,
                            key_name TEXT,
                            is_automation_context BOOLEAN,
                            parent_type TEXT,
                            parent_id TEXT,
                            parent_alias TEXT,
                            location TEXT,
                                            FOREIGN KEY(file_id) REFERENCES processed_files(file_id) ON DELETE CASCADE
                                        )"""
            )

            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_found_items_file_id ON found_items(file_id);"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_found_items_item_type ON found_items(item_type);"
            )

            c.execute(
                """CREATE TABLE IF NOT EXISTS scan_config (
                            id INTEGER PRIMARY KEY DEFAULT 1 CHECK(id=1), -- Ensure only one row
                            included_folders TEXT,
                            ignored_files TEXT
                        )"""
            )

            c.execute("INSERT OR IGNORE INTO scan_config (id) VALUES (1)")

            # Set version
            c.execute(f"PRAGMA user_version = {CURRENT_DB_SCHEMA_VERSION}")

            conn.commit()
            return conn
        except Exception:
            conn.close()
            raise

    def _init_db(self, db_path: str) -> sqlite3.Connection:
        """Initialize the database connection, handling creation and migrations."""
        # Ensure directory exists
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        # 1. File Missing -> Fresh Create
        if not path.exists():
            return self._create_fresh_db(db_path)

        from ..const import CURRENT_DB_SCHEMA_VERSION

        conn = None
        try:
            # 2. File Exists -> Check Version
            conn = sqlite3.connect(db_path, timeout=DB_TIMEOUT)
            cursor = conn.cursor()
            cursor.execute("PRAGMA user_version")
            db_version = cursor.fetchone()[0]

            if db_version != CURRENT_DB_SCHEMA_VERSION:
                _LOGGER.info(
                    "Cache DB version mismatch (found %s, expected %s), recreating cache. First parse may take some time.",
                    db_version,
                    CURRENT_DB_SCHEMA_VERSION,
                )
                conn.close()
                path.unlink(missing_ok=True)
                return self._create_fresh_db(db_path)

            # 3. Version Match -> Setup Runtime Pragmas & Return
            self._configure_connection(conn)
            return conn

        except (sqlite3.DatabaseError, Exception) as e:
            _LOGGER.error(f"Database error during init ({e}), recreating cache.")
            # Ensure connection is closed if it was opened
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

            path.unlink(missing_ok=True)
            return self._create_fresh_db(db_path)

    async def async_scan(
        self,
        root_path: str,
        ignored_files: list[str],
        *,
        custom_domains: list[str] | None = None,
        base_path: str | None = None,
        enforce_file_size: bool = True,
        ignore_mtime: bool = False,
    ) -> ParseResult | None:
        """Keep filesystem access, SQLite and parsing on the same worker thread."""
        scan = partial(
            self._scan_sync, root_path, ignored_files,
            custom_domains=custom_domains, base_path=base_path,
            enforce_file_size=enforce_file_size, ignore_mtime=ignore_mtime,
        )
        return await self.executor(scan)

    def _scan_sync(
        self,
        root_path: str,
        ignored_files: list[str],
        *,
        custom_domains: list[str] | None,
        base_path: str | None,
        enforce_file_size: bool,
        ignore_mtime: bool,
    ) -> ParseResult | None:
        """Reconcile the cache and apply the complete scan in one transaction."""
        start_time = time.monotonic()
        try:
            # --- Phase 0: Setup ---
            # Build Entity Pattern
            entity_pattern = (
                _compile_entity_pattern(custom_domains)
                if custom_domains
                else _ENTITY_PATTERN
            )

            # --- Phase 1: Async File Scanning ---
            _LOGGER.debug(
                f"Parser (Scan): Starting scan of {root_path} with ignore patterns: {ignored_files}"
            )
            scan_time = time.monotonic()
            files_scanned, ignored_count = _scan_files_sync(
                root_path, ignored_files, enforce_file_size
            )
            _LOGGER.debug(
                f"Parser (Scan): Found {len(files_scanned)} files in {(time.monotonic() - scan_time):.3f} sec"
            )

            # --- Phase 2: Reconciliation (DB Check) ---
            reconcile_time = time.monotonic()

            # Fetch all previously processed files metadata into memory cache
            processed_cache = {}
            with self._db_session() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT path, scan_date, file_id FROM processed_files")
                processed_cache = {row[0]: (row[1], row[2]) for row in cursor.fetchall()}

            files_to_parse = []
            actual_file_ids = []
            skipped_count = 0
            total_size_to_parse = 0

            for file_data in files_scanned:
                filepath = file_data["path"]
                mtime = file_data["mtime"]
                size = file_data.get("size", 0)

                # Determine path to store in DB
                path_for_db = filepath
                if base_path:
                    with contextlib.suppress(ValueError):
                        path_for_db = os.path.relpath(filepath, base_path)

                scan_date = datetime.datetime.now().isoformat()
                file_id = None
                row = processed_cache.get(path_for_db)
                should_scan = False

                if row:
                    last_scan_str, file_id = row
                    if ignore_mtime:
                        should_scan = True
                    else:
                        try:
                            last_scan_dt = datetime.datetime.fromisoformat(last_scan_str)
                            file_mtime_dt = datetime.datetime.fromtimestamp(mtime)
                            if file_mtime_dt > last_scan_dt:
                                should_scan = True
                        except ValueError:
                            should_scan = True
                else:
                    should_scan = True

                if should_scan:
                    files_to_parse.append(
                        {
                            "path": filepath,
                            "path_for_db": path_for_db,
                            "scan_date": scan_date,
                            "file_id": file_id,
                        }
                    )
                    total_size_to_parse += size
                else:
                    skipped_count += 1
                    actual_file_ids.append(file_id)

            _LOGGER.debug(
                f"Parser (Reconciliation): Identified {len(files_to_parse)} files to parse ({total_size_to_parse} bytes). Skipped {skipped_count}. Took {(time.monotonic() - reconcile_time):.3f} sec"
            )

            # --- Phase 3: Sequential Parsing & Persistence ---
            parse_time = time.monotonic()

            # Open a single DB session for the batch
            with self._db_session() as conn:
                cursor = conn.cursor()

                for _i, file_info in enumerate(files_to_parse):
                    filepath = file_info["path"]
                    path_for_db = file_info["path_for_db"]
                    scan_date = file_info["scan_date"]
                    file_id = file_info["file_id"]

                    count, items, detected_ftype = process_file_sync(filepath, entity_pattern)

                    # Update DB immediately (transaction is still open until we exit context manager)
                    if file_id:
                        cursor.execute(
                            "UPDATE processed_files SET scan_date=?, entity_count=?, file_type=? WHERE file_id=?",
                            (scan_date, count, detected_ftype, file_id),
                        )
                        cursor.execute(
                            "DELETE FROM found_items WHERE file_id=?", (file_id,)
                        )
                    else:
                        cursor.execute(
                            "INSERT INTO processed_files (scan_date, path, entity_count, file_type) VALUES (?, ?, ?, ?)",
                            (scan_date, path_for_db, count, detected_ftype),
                        )
                        file_id = cursor.lastrowid

                    if file_id not in actual_file_ids:
                        actual_file_ids.append(file_id)

                    # Bulk insert items for this file
                    for item in items:
                        # Filter out bundled ignored items
                        is_ignored = False
                        for pattern in BUNDLED_IGNORED_ITEMS:
                            if fnmatch.fnmatch(item["entity_id"], pattern):
                                is_ignored = True
                                break

                        if is_ignored:
                            continue

                        cursor.execute(
                            """INSERT INTO found_items
                                        (file_id, line, entity_id, item_type, is_key, key_name, is_automation_context, parent_type, parent_id, parent_alias, location)
                                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                file_id,
                                item["line"],
                                item["entity_id"],
                                item["item_type"],
                                item["is_key"],
                                item["key_name"],
                                item["is_automation_context"],
                                item["parent_type"],
                                item["parent_id"],
                                item["parent_alias"],
                                json.dumps(item["location"]) if item.get("location") else None,
                            ),
                        )

                # --- Cleanup stale files ---
                if actual_file_ids:
                    placeholders = ",".join("?" * len(actual_file_ids))
                    cursor.execute(
                        f"DELETE FROM processed_files WHERE file_id NOT IN ({placeholders})",
                        actual_file_ids,
                    )
                else:
                    cursor.execute("DELETE FROM processed_files")

                # Commit transaction
                conn.commit()

            # Update last parse stats
            duration = time.monotonic() - start_time
            _LOGGER.debug(
                f"Parser (Parsing): finished in {(time.monotonic() - parse_time):.3f} sec"
            )
            _LOGGER.debug(f"Parser: total scan finished in {duration:.3f} sec, force refresh sensors now.")

            current_timestamp = datetime.datetime.now().isoformat()

            # Return ParseResult instead of writing to DB
            with self._db_session() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM processed_files")
                processed_files_count = cursor.fetchone()[0]

            return ParseResult(
                duration=duration,
                timestamp=current_timestamp,
                ignored_files_count=ignored_count,
                processed_files_count=processed_files_count,
            )

        except sqlite3.OperationalError as e:
            if "locked" in str(e):
                _LOGGER.error(f"Database locked, aborting scan: {e}")
                return None
            raise

    def get_last_parse_info(self) -> dict[str, Any]:
        """Return the duration, timestamp, ignored files count and processed files count of the last successful scan."""
        with self._db_session() as conn:
            cursor = conn.cursor()
            # Note: last_parse_duration and last_parse_timestamp are now dead columns
            # This method should probably be removed in favor of Store, but kept for compatibility
            # if anything still uses it during transition.
            cursor.execute("SELECT id FROM scan_config WHERE id = 1")
            row = cursor.fetchone()

            cursor.execute("SELECT COUNT(*) FROM processed_files")
            processed_files_count = cursor.fetchone()[0]

            if row:
                return {
                    "duration": 0.0,
                    "timestamp": None,
                    "ignored_files_count": 0,
                    "processed_files_count": processed_files_count,
                }
        return {
            "duration": 0.0,
            "timestamp": None,
            "ignored_files_count": 0,
            "processed_files_count": 0,
        }

    def get_processed_files(self) -> list[tuple]:
        """Fetch all processed files from the database."""
        with self._db_session() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT file_id, path, file_type, entity_count, scan_date
                FROM processed_files
                ORDER BY path
            """,)
            return cursor.fetchall()

    def get_found_items(self, item_type: str | None = None, *, include_location: bool = False) -> list[tuple]:
        """Fetch found items from the database.

        Args:
            item_type: 'entity', 'service', or 'all' (default).
            include_location: Append JSON display context for the hub.

        Returns:
            List of tuples: (entity_id, path, line, item_type, parent_type, parent_alias, parent_id)

        """
        query = FOUND_ITEMS_QUERY
        if include_location:
            query = _ITEM_COLUMNS + ", fi.location" + _VISIBLE_ITEMS
        params: tuple[str, ...] = ()
        if item_type and item_type != 'all':
            query += " AND fi.item_type = ?"
            params = (item_type,)

        query += " ORDER BY pf.path, fi.line"

        with self._db_session() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return cursor.fetchall()

    def get_automation_context(self, entity_id: str) -> dict[str, Any]:
        """Get automation/script context for a specific entity or service.

        Returns the first match found.
        """
        with self._db_session() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT is_automation_context, parent_type, parent_alias, parent_id
                FROM found_items
                WHERE entity_id = ? AND item_type != 'scene_definition'
                LIMIT 1
            """, (entity_id,))
            row = cursor.fetchone()

            if row:
                return {
                    "is_automation_context": bool(row[0]),
                    "parent_type": row[1],
                    "parent_alias": row[2],
                    "parent_id": row[3]
                }
            return None

    async def async_parse(
        self,
        root_path: str,
        ignored_files: list[str],
        *,
        ignore_mtime: bool = False,
        custom_domains: list[str] | None = None,
        base_path: str | None = None,
        enforce_file_size: bool = True,
    ) -> ParseResult | None:
        """Parse configuration files (main function).

        Params:
            root_path: where to scan
            ignored_files: file paths which should be ignored during scan
            ignore_mtime (bool): if false, files witch unchanged modification time will be not be parsed
            custom_domains: additional domains provided by customer integrations which should not be ignored by WM, e.g. xiaomi_miio.*
            base_path: root path to make file paths relative in the database

        Returns:
            parse_result (ParseResult): Operational statistics.

        """
        return await self.async_scan(
            root_path,
            ignored_files,
            custom_domains=custom_domains,
            base_path=base_path,
            enforce_file_size=enforce_file_size,
            ignore_mtime=ignore_mtime,
        )
