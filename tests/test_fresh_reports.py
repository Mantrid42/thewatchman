"""Regression tests for service scans and replacement notifications."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, call, patch

from custom_components.watchman.button import WatchmanReportButton
from custom_components.watchman.coordinator import WatchmanCoordinator
from custom_components.watchman.utils import report
import pytest

from homeassistant.core import HomeAssistant


async def test_forced_scan_waits(hass: HomeAssistant) -> None:
    """A forced report arriving during incremental work waits for a full scan."""
    coordinator = WatchmanCoordinator(
        hass, None, MagicMock(), MagicMock(), version="test"
    )
    started = asyncio.Event()
    release = asyncio.Event()
    scans = []

    async def scan(*, ignore_mtime: bool) -> None:
        scans.append(ignore_mtime)
        started.set()
        await release.wait()

    with patch.object(coordinator, "_execute_parse", side_effect=scan):
        initial = hass.async_create_task(coordinator.async_force_parse())
        await started.wait()
        forced = hass.async_create_task(
            coordinator.async_force_parse(ignore_mtime=True)
        )
        await asyncio.sleep(0)
        assert not forced.done()
        release.set()
        await asyncio.gather(initial, forced)
        assert scans == [False, True]
    await coordinator.async_shutdown()


async def test_file_button() -> None:
    """Request fresh file contents and reuse the file-ready ID."""
    hass = MagicMock()
    send = hass.services.async_call = AsyncMock()
    button = WatchmanReportButton(hass, MagicMock())
    with patch(
        "custom_components.watchman.button.get_config", return_value="example.txt"
    ):
        await button.async_press()
    assert send.await_args_list[0].args[2] == {
        "create_file": True,
        "force_parsing": True,
    }
    assert (
        send.await_args_list[1].args[2]["notification_id"]
        == "watchman_report_file_ready"
    )


@pytest.mark.parametrize(
    ("action", "payload", "expected"),
    [
        ("persistent_notification.create", {"notification_id": "custom"}, "custom"),
        (
            "notify.persistent_notification",
            {"data": {"notification_id": "nested"}},
            "nested",
        ),
        ("notify.persistent_notification", {}, "watchman_report"),
        ("notify.mobile", {}, None),
    ],
)
async def test_replacement(action: str, payload: dict, expected: str | None) -> None:
    """Only persistent notifications are combined and assigned an ID."""
    hass = MagicMock()
    send = hass.services.async_call = AsyncMock()

    async def chunks(*_args: object, chunk_size: int, **_kwargs: object) -> list[str]:
        return ["first", "last"] if chunk_size else ["firstlast"]

    with (
        patch.object(report, "is_action", return_value=True),
        patch.object(report, "report", side_effect=chunks),
    ):
        await report.async_report_to_notification(hass, action, payload, 2, {})
    if expected:
        send.assert_awaited_once_with(
            "persistent_notification",
            "create",
            {
                "notification_id": expected,
                "message": "firstlast",
            },
            blocking=True,
        )
    else:
        assert send.await_args_list == [
            call("notify", "mobile", {"message": part}, blocking=True)
            for part in ("first", "last")
        ]
        assert "notification_id" not in send.await_args.args[2]
