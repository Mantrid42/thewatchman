# Reference reporting in the fork

The starting point is upstream 0.8.6 at `e0bf248`. The local changes from 0.8.4 affected the coordinator, parser, report sender and file button. Keep the integration domain, config entry identity and entity unique IDs unchanged.

## Filtering and configuration

- [Issue #348](https://github.com/dummylabs/thewatchman/issues/348) concerns ignored entity states. Keep upstream's check against canonical states before presentation formatting. When upgrading an older entry to minor version 6, convert the saved `disabled` exclusion to `registry_disabled`. Upstream also converts ignored item and file strings to lists and exposes the existing 500 KiB file limit as an option.
- Either an entity label or an owning device label can match the existing ignored labels. The device registry listener requests a refresh for monitored devices and is removed on unload.
- Only suppress an entity or action if every occurrence has a known automation owner that is registry-disabled or off. A script, dashboard or unresolved reference keeps the item visible.
- Bare trigger and condition selectors are excluded at their own scalar value. Children, templates, keys and targets remain searchable. Only the matching Lovelace storage envelope key is skipped.
- Literal `scene.create` IDs are indexed by source file for both action and service syntax. The read query filters out those definitions and matching scene references. Deleting a declaration restores references even in cached files. No template is evaluated.

## Reports

The file button requests `force_parsing: true` and `create_file: true`. Normal `watchman.report` calls retain incremental scanning. A forced request waits for an incremental scan and then runs a full scan. Concurrent callers can share a running full scan. The deprecated `parse_config` parameter retains upstream behaviour.

The file-ready notification uses `watchman_report_file_ready`. Both `persistent_notification.create` and `notify.persistent_notification` use one native notification with the supplied ID or `watchman_report`. Other notification actions keep their chunk settings.

An illustrative location column for one missing entity follows.

```text
📊 Power → Solar → Generation
   .storage/lovelace.power:8
💤 Evening (off)
   automations.yaml:6,7
🤖 Morning
   automations.yaml:15
📜 Restore lounge
   scripts.yaml:5
```

The service returns the original file and line fields plus context where known. The sensor keeps its compact file and line string to limit recorder growth. Group identifiers represent positions within the parsed document and can change after edits. Each group has sorted, unique line numbers.

For dashboards the hub reads Home Assistant's loaded dashboard configuration when available. Otherwise the parser and renderer use the YAML title, filename, view path or view number. Nested cards inherit the nearest title. Names on entity rows do not replace the heading. Custom card structures outside recognised card containers may retain the enclosing title. Separately included files cannot always be attributed to their enclosing dashboard or automation.

## Cache and maintenance

Schema 11 adds nullable JSON text in `found_items.location` for structural position and dashboard fields. Automation IDs retain their existing meaning. The standard SQLite version check rebuilds the disposable index once on upgrade. Scanning, parsing and database writes run together in an executor. The CLI retains its original seven-column result and shares the scene filter for cached reads.

After a restart, wait for the initial scan and use **Create Report File**. Check ignored states and labels in the integration options. For unexpectedly absent large files, check the log and **Enforce max file size limit**. A forced scan still respects exclusions and this limit.

Run `uv run pytest -q` on Linux. Regression coverage includes the location, cache, reference filter, migration and fresh report tests. Review the table and database snapshots when merging later upstream changes.
