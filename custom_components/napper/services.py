"""Services for Napper integration."""

import logging
import uuid
from datetime import datetime
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.typing import ConfigType

from .const import (
    DOMAIN,
    API_BASE_URL,
    CONF_BABY_ID,
    CONF_ID_TOKEN,
    CONF_USER_ID,
    LOG_CATEGORY_NAP,
    LOG_CATEGORY_CHANGED_DIAPER,
    LOG_CATEGORY_SOLIDS,
    LOG_CATEGORY_BED_TIME,
    LOG_CATEGORY_WOKE_UP,
    LOG_CATEGORY_NURSING,
    LOG_CATEGORY_NIGHT_WAKING,
    LOG_CATEGORY_TEMPERATURE,
    LOG_CATEGORY_MEDICINE,
    DIAPER_WET,
    DIAPER_MIXED,
    DIAPER_POOP,
)
from .coordinator import NapperDataUpdateCoordinator
from .api import parse_json_response

_LOGGER = logging.getLogger(__name__)
SERVICE_NAMES = [
    "log_diaper_change",
    "log_solids",
    "log_solid_food",
    "log_sleep_start",
    "log_sleep_end",
    "log_wake_up",
    "log_bedtime",
    "log_nursing",
    "update_log",
    "delete_log",
    "get_logs",
]

# Service schemas
LOG_DIAPER_CHANGE_SCHEMA = vol.Schema({
    vol.Required("diaper_content"): vol.In([DIAPER_WET, DIAPER_MIXED, DIAPER_POOP]),
    vol.Optional("comment", default=""): str,
    vol.Optional("timestamp"): str,
})

LOG_SOLIDS_SCHEMA = vol.Schema({
    vol.Optional("comment", default=""): str,
    vol.Optional("timestamp"): str,
})

LOG_SLEEP_START_SCHEMA = vol.Schema({
    vol.Optional("comment", default=""): str,
    vol.Optional("timestamp"): str,
})

LOG_SLEEP_END_SCHEMA = vol.Schema({
    vol.Optional("log_id"): str,
    vol.Optional("comment", default=""): str,
    vol.Optional("timestamp"): str,
})

LOG_WAKE_UP_SCHEMA = vol.Schema({
    vol.Optional("comment", default=""): str,
    vol.Optional("timestamp"): str,
})

LOG_BEDTIME_SCHEMA = vol.Schema({
    vol.Optional("comment", default=""): str,
    vol.Optional("timestamp"): str,
})

LOG_NURSING_SCHEMA = vol.Schema({
    vol.Optional("comment", default=""): str,
    vol.Optional("timestamp"): str,
})

UPDATE_LOG_SCHEMA = vol.Schema({
    vol.Required("log_id"): str,
    vol.Optional("start"): str,
    vol.Optional("end"): str,
    vol.Optional("comment"): str,
})

DELETE_LOG_SCHEMA = vol.Schema({
    vol.Required("log_id"): str,
})

# Napper keeps a single log of these categories per calendar day and derives
# its ID from the date, so writing one replaces the log already on that day.
ONE_PER_DAY_CATEGORIES = (LOG_CATEGORY_BED_TIME, LOG_CATEGORY_WOKE_UP)

# Fields the server assigns; they must not be copied into a new log.
SERVER_FIELDS = ("createdAt", "updatedAt", "sortKey", "sortKey2")

GET_LOGS_SCHEMA = vol.Schema({
    vol.Optional("category"): str,
})


def _get_current_timestamp(timestamp_str: str | None) -> str:
    """Get current timestamp or use provided one."""
    if timestamp_str:
        return timestamp_str
    
    now = datetime.now().astimezone()
    return now.isoformat(timespec='milliseconds')


def _parse_log_time(value: str) -> datetime:
    """Parse an ISO 8601 service argument, treating naive times as local."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
    except ValueError as err:
        raise ServiceValidationError(f"Invalid ISO 8601 timestamp: {value}") from err


def _find_log(logs: list[dict], log_id: str) -> dict | None:
    """Return the log with this ID, or the open nap for "current"."""
    for log in logs:
        if log_id == "current":
            if log.get("category") == LOG_CATEGORY_NAP and log.get("isOpen", False):
                return log
        elif log.get("id") == log_id:
            return log
    return None


async def _fetch_logs(coordinator: NapperDataUpdateCoordinator) -> list[dict]:
    """Return the logs as they are now, not as the last poll saw them.

    async_request_refresh is debounced by Home Assistant for 10 seconds, so a
    log written moments ago would be missing from the cached data.
    """
    await coordinator.async_refresh()
    if not coordinator.last_update_success or not coordinator.data:
        raise HomeAssistantError("Could not read the current logs from Napper")
    return coordinator.data.get("all_logs", [])


def _generate_log_id(category: str) -> str:
    """Generate a unique log ID."""
    unique_id = str(uuid.uuid4())
    return f"LOG_{unique_id}_{category}"


async def _make_api_request(
    hass: HomeAssistant,
    coordinator: NapperDataUpdateCoordinator,
    method: str,
    endpoint: str,
    data: dict | None = None,
) -> dict:
    """Make an API request to Napper."""
    session = aiohttp.ClientSession()
    try:
        url = f"{API_BASE_URL}{endpoint}"
        headers = {
            "Authorization": f"Bearer {coordinator._token}",
            "Content-Type": "application/json",
        }
        
        _LOGGER.debug("Making %s request to %s", method, url)
        
        if method == "GET":
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as response:
                response.raise_for_status()
                return await parse_json_response(response)
        elif method == "PUT":
            async with session.put(url, headers=headers, json=data, timeout=aiohttp.ClientTimeout(total=10)) as response:
                response.raise_for_status()
                return await parse_json_response(response)
        elif method == "DELETE":
            async with session.delete(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as response:
                response.raise_for_status()
                return await parse_json_response(response)
        else:
            raise ValueError(f"Unsupported HTTP method: {method}")
            
    except TimeoutError as err:
        _LOGGER.error("API request timed out: %s %s", method, endpoint)
        raise HomeAssistantError("Napper did not respond in time") from err
    except aiohttp.ClientResponseError as err:
        if method == "DELETE" and err.status == 404:
            # Already gone, which is what the caller asked for.
            return {}
        _LOGGER.error("API request failed: %s", err)
        if err.status == 409:
            raise HomeAssistantError(
                "Napper rejected the log because of a conflict; "
                "another nap may still be open"
            ) from err
        raise HomeAssistantError(f"API request failed: {err}") from err
    except aiohttp.ClientError as err:
        _LOGGER.error("API request failed: %s", err)
        raise HomeAssistantError(f"API request failed: {err}") from err
    finally:
        await session.close()


async def async_register_services(hass: HomeAssistant, coordinator: NapperDataUpdateCoordinator) -> None:
    """Register Napper services."""
    
    async def log_diaper_change(call: ServiceCall) -> ServiceResponse:
        """Log a diaper change."""
        diaper_content = call.data.get("diaper_content", DIAPER_WET)
        comment = call.data.get("comment", "")
        timestamp = _get_current_timestamp(call.data.get("timestamp"))
        
        user_id = coordinator.entry.data.get(CONF_USER_ID, "")
        log_id = _generate_log_id(LOG_CATEGORY_CHANGED_DIAPER)
        
        payload = {
            "id": log_id,
            "start": timestamp,
            "end": timestamp,
            "category": LOG_CATEGORY_CHANGED_DIAPER,
            "diaperContent": diaper_content,
            "comment": comment,
            "isOpen": False,
            "createdByUserId": user_id,
            "skipped": False,
        }
        
        result = await _make_api_request(
            hass, coordinator, "PUT", f"/logs/{coordinator.baby_id}", payload
        )
        
        # Force a refresh of the coordinator
        await coordinator.async_refresh()
        
        return {"log_id": log_id, "success": True}
    
    async def log_solids(call: ServiceCall) -> ServiceResponse:
        """Log solid food feeding."""
        comment = call.data.get("comment", "")
        timestamp = _get_current_timestamp(call.data.get("timestamp"))
        
        user_id = coordinator.entry.data.get(CONF_USER_ID, "")
        log_id = _generate_log_id(LOG_CATEGORY_SOLIDS)
        
        payload = {
            "id": log_id,
            "start": timestamp,
            "end": timestamp,
            "category": LOG_CATEGORY_SOLIDS,
            "comment": comment,
            "isOpen": False,
            "createdByUserId": user_id,
            "skipped": False,
        }
        
        result = await _make_api_request(
            hass, coordinator, "PUT", f"/logs/{coordinator.baby_id}", payload
        )
        
        await coordinator.async_refresh()
        
        return {"log_id": log_id, "success": True}
    
    async def log_sleep_start(call: ServiceCall) -> ServiceResponse:
        """Log sleep/nap start."""
        comment = call.data.get("comment", "")
        timestamp = _get_current_timestamp(call.data.get("timestamp"))
        
        user_id = coordinator.entry.data.get(CONF_USER_ID, "")
        log_id = _generate_log_id(LOG_CATEGORY_NAP)
        
        payload = {
            "id": log_id,
            "start": timestamp,
            "end": timestamp,
            "category": LOG_CATEGORY_NAP,
            "comment": comment,
            "isOpen": True,  # Sleep is ongoing
            "createdByUserId": user_id,
            "skipped": False,
        }
        
        result = await _make_api_request(
            hass, coordinator, "PUT", f"/logs/{coordinator.baby_id}", payload
        )
        
        await coordinator.async_refresh()
        
        return {"log_id": log_id, "success": True}
    
    async def log_sleep_end(call: ServiceCall) -> ServiceResponse:
        """Log sleep/nap end by updating existing nap log."""
        log_id = call.data.get("log_id")
        comment = call.data.get("comment", "")
        timestamp = _get_current_timestamp(call.data.get("timestamp"))
        
        user_id = coordinator.entry.data.get(CONF_USER_ID, "")
        
        # If log_id is provided, update the existing nap log to close it.
        # Never fall back to a WOKE_UP log: it would replace the real one.
        if log_id:
            nap_log = _find_log(await _fetch_logs(coordinator), log_id)
            if nap_log is None:
                raise ServiceValidationError(f"No open nap log found with id {log_id}")
            if nap_log.get("category") != LOG_CATEGORY_NAP or not nap_log.get("isOpen", False):
                raise ServiceValidationError(
                    f"Log {log_id} is not an open nap; use update_log to change it"
                )
            
            payload = {
                **nap_log,
                "end": timestamp,
                "isOpen": False,
                "comment": (nap_log.get("comment") or "") + (" - " + comment if comment else ""),
            }
            
            await _make_api_request(
                hass, coordinator, "PUT", f"/logs/{coordinator.baby_id}", payload
            )
            
            await coordinator.async_refresh()
            
            return {"log_id": nap_log.get("id"), "success": True, "action": "closed_nap"}
        
        # If no log_id is provided, create a WOKE_UP entry
        woke_up_id = _generate_log_id(LOG_CATEGORY_WOKE_UP)
        
        payload = {
            "id": woke_up_id,
            "start": timestamp,
            "end": timestamp,
            "category": LOG_CATEGORY_WOKE_UP,
            "comment": comment,
            "isOpen": False,
            "createdByUserId": user_id,
            "skipped": False,
        }
        
        result = await _make_api_request(
            hass, coordinator, "PUT", f"/logs/{coordinator.baby_id}", payload
        )
        
        await coordinator.async_refresh()
        
        return {"log_id": woke_up_id, "success": True, "action": "created_wake_up"}
    
    async def log_wake_up(call: ServiceCall) -> ServiceResponse:
        """Log wake up event."""
        comment = call.data.get("comment", "")
        timestamp = _get_current_timestamp(call.data.get("timestamp"))
        
        user_id = coordinator.entry.data.get(CONF_USER_ID, "")
        log_id = _generate_log_id(LOG_CATEGORY_WOKE_UP)
        
        payload = {
            "id": log_id,
            "start": timestamp,
            "end": timestamp,
            "category": LOG_CATEGORY_WOKE_UP,
            "comment": comment,
            "isOpen": False,
            "createdByUserId": user_id,
            "skipped": False,
        }
        
        result = await _make_api_request(
            hass, coordinator, "PUT", f"/logs/{coordinator.baby_id}", payload
        )
        
        await coordinator.async_refresh()
        
        return {"log_id": log_id, "success": True}
    
    async def log_bedtime(call: ServiceCall) -> ServiceResponse:
        """Log bedtime."""
        comment = call.data.get("comment", "")
        timestamp = _get_current_timestamp(call.data.get("timestamp"))
        
        user_id = coordinator.entry.data.get(CONF_USER_ID, "")
        log_id = _generate_log_id(LOG_CATEGORY_BED_TIME)
        
        payload = {
            "id": log_id,
            "start": timestamp,
            "end": timestamp,
            "category": LOG_CATEGORY_BED_TIME,
            "comment": comment,
            "isOpen": False,
            "createdByUserId": user_id,
            "skipped": False,
        }
        
        result = await _make_api_request(
            hass, coordinator, "PUT", f"/logs/{coordinator.baby_id}", payload
        )
        
        await coordinator.async_refresh()
        
        return {"log_id": log_id, "success": True}
    
    async def log_nursing(call: ServiceCall) -> ServiceResponse:
        """Log nursing session."""
        comment = call.data.get("comment", "")
        timestamp = _get_current_timestamp(call.data.get("timestamp"))
        
        user_id = coordinator.entry.data.get(CONF_USER_ID, "")
        log_id = _generate_log_id(LOG_CATEGORY_NURSING)
        
        payload = {
            "id": log_id,
            "start": timestamp,
            "end": timestamp,
            "category": LOG_CATEGORY_NURSING,
            "comment": comment,
            "isOpen": False,
            "createdByUserId": user_id,
            "skipped": False,
        }
        
        result = await _make_api_request(
            hass, coordinator, "PUT", f"/logs/{coordinator.baby_id}", payload
        )
        
        await coordinator.async_refresh()
        
        return {"log_id": log_id, "success": True}
    
    async def update_log(call: ServiceCall) -> ServiceResponse:
        """Change an existing log without deleting it first."""
        log_id = call.data["log_id"]
        start = call.data.get("start")
        end = call.data.get("end")
        comment = call.data.get("comment")
        
        if start is None and end is None and comment is None:
            raise ServiceValidationError("Provide start, end or comment to change")
        for value in (start, end):
            if value is not None:
                _parse_log_time(value)
        
        logs = await _fetch_logs(coordinator)
        log = _find_log(logs, log_id)
        if log is None:
            raise ServiceValidationError(f"No log found with id {log_id}")
        
        category = log.get("category")
        payload = {**log}
        if comment is not None:
            payload["comment"] = comment
        
        if category == LOG_CATEGORY_NAP and not log.get("isOpen", False):
            payload["start"] = start or log["start"]
            payload["end"] = end or log.get("end") or payload["start"]
            if _parse_log_time(payload["end"]) < _parse_log_time(payload["start"]):
                raise ServiceValidationError("A nap cannot end before it starts")
        else:
            if end is not None:
                raise ServiceValidationError("Only a finished nap has an end time to change")
            if start is not None:
                # Open naps and point-in-time logs carry their start as end.
                payload["start"] = payload["end"] = start
        
        moved_day = (
            category in ONE_PER_DAY_CATEGORIES
            and payload["start"][:10] != log["start"][:10]
        )
        if moved_day:
            if any(
                other.get("category") == category
                and other["start"][:10] == payload["start"][:10]
                for other in logs
            ):
                raise ServiceValidationError(
                    f"There is already a {category} log on {payload['start'][:10]}"
                )
            payload = {k: v for k, v in payload.items() if k not in SERVER_FIELDS}
            payload["id"] = _generate_log_id(category)
        
        await _make_api_request(
            hass, coordinator, "PUT", f"/logs/{coordinator.baby_id}", payload
        )
        if moved_day:
            # Delete last, so a failure can never lose the log.
            await _make_api_request(
                hass, coordinator, "DELETE", f"/logs/{coordinator.baby_id}/{log_id}"
            )
        
        await coordinator.async_refresh()
        
        return {"success": True}
    
    async def delete_log(call: ServiceCall) -> ServiceResponse:
        """Delete a log entry."""
        log_id = call.data.get("log_id")
        
        result = await _make_api_request(
            hass, coordinator, "DELETE", f"/logs/{coordinator.baby_id}/{log_id}"
        )
        
        await coordinator.async_refresh()
        
        return {"success": True}
    
    async def get_logs(call: ServiceCall) -> ServiceResponse:
        """Get all logs, optionally filtered by category."""
        category = call.data.get("category")
        
        if not coordinator.data:
            await coordinator.async_refresh()
        
        all_logs = coordinator.data.get("all_logs", []) if coordinator.data else []
        
        if category:
            filtered_logs = [log for log in all_logs if log.get("category") == category]
        else:
            filtered_logs = all_logs
        
        return {"logs": filtered_logs, "count": len(filtered_logs)}
    
    # Register services
    hass.services.async_register(
        DOMAIN,
        "log_diaper_change",
        log_diaper_change,
        schema=LOG_DIAPER_CHANGE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    
    hass.services.async_register(
        DOMAIN,
        "log_solids",
        log_solids,
        schema=LOG_SOLIDS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    
    # Alias for log_solids
    hass.services.async_register(
        DOMAIN,
        "log_solid_food",
        log_solids,
        schema=LOG_SOLIDS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    
    hass.services.async_register(
        DOMAIN,
        "log_sleep_start",
        log_sleep_start,
        schema=LOG_SLEEP_START_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    
    hass.services.async_register(
        DOMAIN,
        "log_sleep_end",
        log_sleep_end,
        schema=LOG_SLEEP_END_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    
    hass.services.async_register(
        DOMAIN,
        "log_wake_up",
        log_wake_up,
        schema=LOG_WAKE_UP_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    
    hass.services.async_register(
        DOMAIN,
        "log_bedtime",
        log_bedtime,
        schema=LOG_BEDTIME_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    
    hass.services.async_register(
        DOMAIN,
        "log_nursing",
        log_nursing,
        schema=LOG_NURSING_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    
    hass.services.async_register(
        DOMAIN,
        "update_log",
        update_log,
        schema=UPDATE_LOG_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    
    hass.services.async_register(
        DOMAIN,
        "delete_log",
        delete_log,
        schema=DELETE_LOG_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    
    hass.services.async_register(
        DOMAIN,
        "get_logs",
        get_logs,
        schema=GET_LOGS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )


async def async_unregister_services(hass: HomeAssistant) -> None:
    """Unregister Napper services."""
    for service_name in SERVICE_NAMES:
        if hass.services.has_service(DOMAIN, service_name):
            hass.services.async_remove(DOMAIN, service_name)
            _LOGGER.debug("Unregistered service: %s.%s", DOMAIN, service_name)
