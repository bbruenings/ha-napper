"""Tests for Napper night waking services."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.napper import services as napper_services
from custom_components.napper.const import (
    CONF_USER_ID,
    DOMAIN,
    LOG_CATEGORY_NAP,
    LOG_CATEGORY_NIGHT_WAKING,
)


class _FakeServiceRegistry:
    """Minimal service registry stub for unit testing service handlers."""

    def __init__(self) -> None:
        self.handlers: dict[tuple[str, str], dict] = {}

    def async_register(
        self, domain, service, handler, schema=None, supports_response=None
    ) -> None:
        self.handlers[(domain, service)] = {
            "handler": handler,
            "schema": schema,
            "supports_response": supports_response,
        }

    def has_service(self, domain, service) -> bool:
        return (domain, service) in self.handlers

    def async_remove(self, domain, service) -> None:
        self.handlers.pop((domain, service), None)

    async def call(self, service: str, data: dict) -> dict:
        entry = self.handlers[(DOMAIN, service)]
        validated = entry["schema"](data) if entry["schema"] else data
        return await entry["handler"](SimpleNamespace(data=validated))


def _make_setup(initial_logs: list[dict] | None = None):
    hass = SimpleNamespace(services=_FakeServiceRegistry())
    coordinator = SimpleNamespace(
        baby_id="baby-123",
        _token="token-abc",
        entry=SimpleNamespace(data={CONF_USER_ID: "user-1"}),
        data={"all_logs": list(initial_logs)} if initial_logs is not None else None,
        async_request_refresh=AsyncMock(),
    )
    return hass, coordinator


class TestNightWakingServices:
    """Tests for log_night_waking_start, log_night_waking_end and log_night_waking."""

    async def test_log_night_waking_start_opens_entry(self):
        hass, coordinator = _make_setup([])
        await napper_services.async_register_services(hass, coordinator)

        with patch.object(
            napper_services, "_make_api_request", new=AsyncMock(return_value={})
        ) as mock_req:
            res = await hass.services.call(
                "log_night_waking_start",
                {
                    "timestamp": "2026-12-04T02:20:00.000-03:00",
                    "comment": "Crying in crib",
                },
            )

        assert res["success"] is True
        assert res["log_id"].startswith("LOG_")
        assert res["log_id"].endswith("_NIGHT_WAKING")

        mock_req.assert_awaited_once()
        _, _, method, endpoint, payload = mock_req.await_args.args
        assert method == "PUT"
        assert endpoint == "/logs/baby-123"
        assert payload["id"] == res["log_id"]
        assert payload["category"] == LOG_CATEGORY_NIGHT_WAKING
        assert payload["start"] == "2026-12-04T02:20:00.000-03:00"
        assert payload["end"] == "2026-12-04T02:20:00.000-03:00"
        assert payload["isOpen"] is True
        assert payload["comment"] == "Crying in crib"
        assert payload["createdByUserId"] == "user-1"
        assert payload["skipped"] is False
        coordinator.async_request_refresh.assert_awaited_once()

    async def test_log_night_waking_end_closes_current_open_entry(self):
        open_log = {
            "id": "LOG_abc_NIGHT_WAKING",
            "category": LOG_CATEGORY_NIGHT_WAKING,
            "start": "2026-12-04T02:20:00.000-03:00",
            "end": "2026-12-04T02:20:00.000-03:00",
            "isOpen": True,
            "comment": "Fussy",
            "createdByUserId": "user-1",
            "skipped": False,
        }
        hass, coordinator = _make_setup([open_log])
        await napper_services.async_register_services(hass, coordinator)

        with patch.object(
            napper_services, "_make_api_request", new=AsyncMock(return_value={})
        ) as mock_req:
            res = await hass.services.call(
                "log_night_waking_end",
                {
                    "timestamp": "2026-12-04T02:55:00.000-03:00",
                    "comment": "Back asleep",
                },
            )

        assert res == {"log_id": "LOG_abc_NIGHT_WAKING", "success": True}
        mock_req.assert_awaited_once()
        _, _, method, endpoint, payload = mock_req.await_args.args
        assert method == "PUT"
        assert endpoint == "/logs/baby-123"
        assert payload["id"] == "LOG_abc_NIGHT_WAKING"
        assert payload["start"] == "2026-12-04T02:20:00.000-03:00"
        assert payload["end"] == "2026-12-04T02:55:00.000-03:00"
        assert payload["isOpen"] is False
        assert payload["comment"] == "Fussy - Back asleep"
        coordinator.async_request_refresh.assert_awaited_once()

    async def test_log_night_waking_end_with_explicit_id(self):
        open_log = {
            "id": "LOG_explicit_NIGHT_WAKING",
            "category": LOG_CATEGORY_NIGHT_WAKING,
            "start": "2026-12-04T01:00:00.000-03:00",
            "end": "2026-12-04T01:00:00.000-03:00",
            "isOpen": True,
            "comment": "",
        }
        hass, coordinator = _make_setup([open_log])
        await napper_services.async_register_services(hass, coordinator)

        with patch.object(
            napper_services, "_make_api_request", new=AsyncMock(return_value={})
        ) as mock_req:
            res = await hass.services.call(
                "log_night_waking_end",
                {
                    "log_id": "LOG_explicit_NIGHT_WAKING",
                    "timestamp": "2026-12-04T01:30:00.000-03:00",
                    "comment": "Rocked back to sleep",
                },
            )

        assert res == {"log_id": "LOG_explicit_NIGHT_WAKING", "success": True}
        payload = mock_req.await_args.args[4]
        assert payload["isOpen"] is False
        assert payload["comment"] == "Rocked back to sleep"

    async def test_log_night_waking_end_raises_when_none_open(self):
        hass, coordinator = _make_setup([])
        await napper_services.async_register_services(hass, coordinator)

        with patch.object(
            napper_services, "_make_api_request", new=AsyncMock(return_value={})
        ) as mock_req:
            with pytest.raises(HomeAssistantError, match="No matching night waking"):
                await hass.services.call("log_night_waking_end", {})

        mock_req.assert_not_awaited()

    async def test_log_night_waking_end_rejects_wrong_category(self):
        nap_log = {
            "id": "LOG_nap_1",
            "category": LOG_CATEGORY_NAP,
            "isOpen": True,
        }
        hass, coordinator = _make_setup([nap_log])
        await napper_services.async_register_services(hass, coordinator)

        with patch.object(
            napper_services, "_make_api_request", new=AsyncMock(return_value={})
        ) as mock_req:
            with pytest.raises(HomeAssistantError, match="not a NIGHT_WAKING"):
                await hass.services.call(
                    "log_night_waking_end", {"log_id": "LOG_nap_1"}
                )

        mock_req.assert_not_awaited()

    async def test_log_night_waking_completed_span(self):
        hass, coordinator = _make_setup([])
        await napper_services.async_register_services(hass, coordinator)

        with patch.object(
            napper_services, "_make_api_request", new=AsyncMock(return_value={})
        ) as mock_req:
            res = await hass.services.call(
                "log_night_waking",
                {
                    "start": "2026-12-03T23:58:00.000-03:00",
                    "end": "2026-12-04T02:10:00.000-03:00",
                    "comment": "Auto logged",
                },
            )

        assert res["success"] is True
        assert res["log_id"].endswith("_NIGHT_WAKING")
        payload = mock_req.await_args.args[4]
        assert payload["category"] == LOG_CATEGORY_NIGHT_WAKING
        assert payload["start"] == "2026-12-03T23:58:00.000-03:00"
        assert payload["end"] == "2026-12-04T02:10:00.000-03:00"
        assert payload["isOpen"] is False
        assert payload["comment"] == "Auto logged"
        coordinator.async_request_refresh.assert_awaited_once()

    async def test_log_night_waking_rejects_end_before_start(self):
        hass, coordinator = _make_setup([])
        await napper_services.async_register_services(hass, coordinator)

        with patch.object(
            napper_services, "_make_api_request", new=AsyncMock(return_value={})
        ) as mock_req:
            with pytest.raises(HomeAssistantError, match="cannot be earlier"):
                await hass.services.call(
                    "log_night_waking",
                    {
                        "start": "2026-12-04T02:10:00.000-03:00",
                        "end": "2026-12-04T01:50:00.000-03:00",
                    },
                )

        mock_req.assert_not_awaited()

    async def test_unregister_removes_night_waking_services(self):
        hass, coordinator = _make_setup([])
        await napper_services.async_register_services(hass, coordinator)
        for name in (
            "log_night_waking_start",
            "log_night_waking_end",
            "log_night_waking",
        ):
            assert hass.services.has_service(DOMAIN, name)

        await napper_services.async_unregister_services(hass)
        for name in napper_services.SERVICE_NAMES:
            assert not hass.services.has_service(DOMAIN, name)
