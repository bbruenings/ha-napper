"""Tests for the write services against an in-memory Napper API.

The fake server reproduces what the real API was seen doing: one WOKE_UP and
one BED_TIME log per day, and 409 for a second open nap.
"""

from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.napper import services
from custom_components.napper.coordinator import NapperDataUpdateCoordinator
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

DAY = "2026-10-01T"
TZ = ":00.000+02:00"


def log(log_id, category, start, end=None, is_open=False, **extra):
    """Build a log the way the API returns it."""
    return {
        "id": log_id,
        "category": category,
        "start": start,
        "end": end or start,
        "isOpen": is_open,
        "comment": "",
        "createdAt": start,
        **extra,
    }


WAKE = log(f"LOG_{DAY[:10]}_WOKE_UP", "WOKE_UP", f"{DAY}05:30{TZ}")
NAP = log("nap-1", "NAP", f"{DAY}07:00{TZ}", f"{DAY}08:15{TZ}", feedback="GOOD")
OPEN_NAP = log("nap-2", "NAP", f"{DAY}10:00{TZ}", is_open=True)


class FakeNapper:
    """Minimal stateful Napper API."""

    def __init__(self, *logs):
        self.logs = {item["id"]: dict(item) for item in logs}
        self.requests = []
        self.fail_put = None

    async def put(self, request):
        data = await request.json()
        self.requests.append("PUT")
        if self.fail_put:
            return web.Response(status=self.fail_put)
        category = data["category"]
        if category in ("WOKE_UP", "BED_TIME"):
            data["id"] = f"LOG_{data['start'][:10]}_{category}"
        if data["isOpen"] and any(
            item["isOpen"] and item["id"] != data["id"] for item in self.logs.values()
        ):
            return web.Response(status=409)
        self.logs[data["id"]] = data
        return web.Response(text="{}")

    async def delete(self, request):
        self.requests.append("DELETE")
        if self.logs.pop(request.match_info["log_id"], None) is None:
            return web.Response(status=404)
        return web.Response(text="{}")


@pytest.fixture
async def napper(monkeypatch):
    """Return a factory that wires the services to a fake Napper API."""
    servers = []

    async def start(*logs):
        api = FakeNapper(*logs)
        app = web.Application()
        app.router.add_put("/logs/{baby}", api.put)
        app.router.add_delete("/logs/{baby}/{log_id}", api.delete)
        server = TestServer(app)
        await server.start_server()
        servers.append(server)
        monkeypatch.setattr(services, "API_BASE_URL", str(server.make_url("")).rstrip("/"))

        coordinator = object.__new__(NapperDataUpdateCoordinator)
        coordinator.baby_id = "baby-1"
        coordinator._token = "token"
        coordinator.entry = SimpleNamespace(data={"user_id": "user-1"})
        coordinator.data = None
        coordinator.last_update_success = True

        async def refresh():
            coordinator.data = coordinator._parse_api_response(
                {"logs": [dict(item) for item in api.logs.values()], "scheduleItems": []}
            )

        async def debounced_refresh():
            """Within its cooldown, Home Assistant only schedules the refresh."""

        coordinator.async_refresh = refresh
        coordinator.async_request_refresh = debounced_refresh
        await refresh()

        registered = {}
        hass = SimpleNamespace(
            services=SimpleNamespace(
                async_register=lambda domain, name, handler, **kwargs: registered.__setitem__(
                    name, (handler, kwargs["schema"])
                )
            )
        )
        await services.async_register_services(hass, coordinator)

        async def call(name, **data):
            handler, schema = registered[name]
            return await handler(SimpleNamespace(data=schema(data)))

        return SimpleNamespace(api=api, call=call, coordinator=coordinator)

    yield start
    for server in servers:
        await server.close()


async def test_update_log_changes_a_closed_nap_in_place(napper):
    env = await napper(WAKE, NAP)
    await env.call(
        "update_log", log_id="nap-1", start=f"{DAY}07:05{TZ}", end=f"{DAY}08:20{TZ}"
    )
    assert env.api.logs["nap-1"] == {
        **NAP, "start": f"{DAY}07:05{TZ}", "end": f"{DAY}08:20{TZ}",
    }
    assert env.api.logs[WAKE["id"]] == WAKE
    assert env.api.requests == ["PUT"]


async def test_update_log_keeps_an_open_nap_open(napper):
    env = await napper(OPEN_NAP)
    await env.call("update_log", log_id="nap-2", start=f"{DAY}09:50{TZ}")
    assert env.api.logs["nap-2"]["isOpen"] is True
    assert env.api.logs["nap-2"]["start"] == f"{DAY}09:50{TZ}"


async def test_update_log_edits_a_nap_while_another_one_is_open(napper):
    env = await napper(NAP, OPEN_NAP)
    await env.call("update_log", log_id="nap-1", end=f"{DAY}08:10{TZ}")
    assert env.api.logs["nap-1"]["end"] == f"{DAY}08:10{TZ}"


async def test_update_log_finds_a_log_missing_from_the_cache(napper):
    env = await napper(WAKE)
    env.api.logs["nap-1"] = dict(NAP)
    await env.call("update_log", log_id="nap-1", end=f"{DAY}08:20{TZ}")
    assert env.api.logs["nap-1"]["end"] == f"{DAY}08:20{TZ}"


async def test_update_log_moves_start_and_end_of_a_point_event(napper):
    env = await napper(WAKE)
    await env.call("update_log", log_id=WAKE["id"], start=f"{DAY}05:40{TZ}")
    assert list(env.api.logs) == [WAKE["id"]]
    assert env.api.logs[WAKE["id"]]["start"] == f"{DAY}05:40{TZ}"
    assert env.api.logs[WAKE["id"]]["end"] == f"{DAY}05:40{TZ}"


async def test_update_log_moves_a_bedtime_to_another_day(napper):
    bed = log("LOG_2026-10-01_BED_TIME", "BED_TIME", "2026-10-01T00:10:00.000+02:00")
    env = await napper(bed)
    await env.call("update_log", log_id=bed["id"], start="2026-09-30T23:50:00.000+02:00")
    assert list(env.api.logs) == ["LOG_2026-09-30_BED_TIME"]


async def test_update_log_refuses_to_overwrite_the_event_of_another_day(napper):
    other = log("LOG_2026-09-30_WOKE_UP", "WOKE_UP", "2026-09-30T06:00:00.000+02:00")
    env = await napper(WAKE, other)
    with pytest.raises(ServiceValidationError):
        await env.call("update_log", log_id=WAKE["id"], start="2026-09-30T07:00:00.000+02:00")
    assert env.api.logs == {WAKE["id"]: WAKE, other["id"]: other}


async def test_failed_update_keeps_the_original_log(napper):
    env = await napper(NAP)
    env.api.fail_put = 500
    with pytest.raises(HomeAssistantError):
        await env.call("update_log", log_id="nap-1", end=f"{DAY}08:20{TZ}")
    assert env.api.logs["nap-1"] == NAP


@pytest.mark.parametrize(
    "data",
    [
        {"log_id": "missing", "start": f"{DAY}08:00{TZ}"},
        {"log_id": "nap-1"},
        {"log_id": "nap-1", "start": f"{DAY}09:00{TZ}"},
        {"log_id": "nap-1", "start": "not a time"},
        {"log_id": "nap-2", "end": f"{DAY}11:00{TZ}"},
    ],
    ids=["unknown log", "nothing to change", "end before start", "bad time", "end of open nap"],
)
async def test_update_log_rejects_bad_input(napper, data):
    env = await napper(NAP, OPEN_NAP)
    with pytest.raises(ServiceValidationError):
        await env.call("update_log", **data)
    assert env.api.requests == []


async def test_ending_a_nap_right_after_starting_it_closes_that_nap(napper):
    env = await napper(WAKE)
    started = await env.call("log_sleep_start", timestamp=f"{DAY}07:00{TZ}")
    await env.call("log_sleep_end", log_id="current", timestamp=f"{DAY}08:20{TZ}")
    nap = env.api.logs[started["log_id"]]
    assert (nap["isOpen"], nap["end"]) == (False, f"{DAY}08:20{TZ}")
    assert env.api.logs[WAKE["id"]] == WAKE


async def test_ending_without_an_open_nap_leaves_the_wake_up_alone(napper):
    env = await napper(WAKE, NAP)
    with pytest.raises(ServiceValidationError):
        await env.call("log_sleep_end", log_id="current", timestamp=f"{DAY}08:20{TZ}")
    assert env.api.logs == {WAKE["id"]: WAKE, "nap-1": NAP}


async def test_ending_an_ended_nap_does_not_move_its_end(napper):
    env = await napper(NAP)
    with pytest.raises(ServiceValidationError):
        await env.call("log_sleep_end", log_id="nap-1", timestamp=f"{DAY}07:00{TZ}")
    assert env.api.logs["nap-1"] == NAP


async def test_ending_sleep_without_a_log_id_still_logs_a_wake_up(napper):
    env = await napper()
    await env.call("log_sleep_end", timestamp=f"{DAY}05:30{TZ}")
    assert list(env.api.logs) == [WAKE["id"]]


async def test_get_logs_is_current_right_after_a_change(napper):
    env = await napper(WAKE, NAP)
    await env.call("delete_log", log_id="nap-1")
    result = await env.call("get_logs")
    assert [item["id"] for item in result["logs"]] == [WAKE["id"]]


async def test_deleting_a_log_that_is_already_gone_succeeds(napper):
    env = await napper(NAP)
    env.api.logs.clear()
    assert await env.call("delete_log", log_id="nap-1") == {"success": True}
    assert env.coordinator.data["all_logs"] == []


async def test_second_open_nap_reports_the_conflict(napper):
    env = await napper(OPEN_NAP)
    with pytest.raises(HomeAssistantError, match="another nap may still be open"):
        await env.call("log_sleep_start", timestamp=f"{DAY}11:00{TZ}")


async def test_timeout_is_reported_as_a_home_assistant_error(napper, monkeypatch):
    env = await napper(NAP)

    async def slow(_response):
        raise TimeoutError

    monkeypatch.setattr(services, "parse_json_response", slow)
    with pytest.raises(HomeAssistantError, match="did not respond"):
        await env.call("delete_log", log_id="nap-1")
