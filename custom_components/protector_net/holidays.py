"""Holiday actions: multiple user groups in ONE holiday, never APG writes.

Contributed as a custom build ("Holiday Actions 0.2.7.3") and merged in 0.2.9
so it survives updates. Field names and the per-group field format
(holiday_group_<entry_id>_<group_id>) are unchanged, so existing automations
keep working.

Changes on merge:
  * Lists (groups, time zones, holidays) are scoped to the entry's partition.
  * Update Panels after create/delete (update_panels: false to skip).
  * Choices refresh on the integration's 15-minute sync.
  * delete_holiday also accepts name + date instead of holiday_id.
"""
from __future__ import annotations

import asyncio
from datetime import date
import logging
import re

import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_set_service_schema

from . import api
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
def POSITIVE_ID(value):
    """Never truncate floats or treat booleans as access-control record IDs."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise vol.Invalid("ID must be a positive integer")
    if isinstance(value, str) and not value.isdecimal():
        raise vol.Invalid("ID must be a positive integer")
    number = int(value)
    if number < 1:
        raise vol.Invalid("ID must be a positive integer")
    return number

PAIR = vol.Schema({vol.Required("Id"): POSITIVE_ID,
                   vol.Required("TimeZoneId"): POSITIVE_ID})
GROUP_FIELD = re.compile(r"^holiday_group_([A-Za-z0-9]+)_([1-9][0-9]*)$")
CREATE_SCHEMA = vol.Schema({
    vol.Required("name"): vol.All(cv.string, vol.Length(min=1, max=60)),
    vol.Required("date"): cv.string,
    vol.Optional("config_entry_id"): cv.string,
    vol.Optional("update_panels", default=True): cv.boolean,
    vol.Optional("user_group_id"): POSITIVE_ID,
    vol.Optional("user_group_ids"): vol.All([POSITIVE_ID], vol.Length(min=1)),
    vol.Optional("time_zone_id"): POSITIVE_ID,
    vol.Optional("user_groups"): vol.All([PAIR], vol.Length(min=1)),
    vol.Optional("prevent_duplicates", default=True): cv.boolean,
    vol.Match(GROUP_FIELD): POSITIVE_ID,
})
ENTRY_SCHEMA = vol.Schema({vol.Optional("config_entry_id"): cv.string})


def _require_delete_target(data):
    if data.get("holiday_id") is None and not (data.get("name") and data.get("date")):
        raise vol.Invalid("Provide holiday_id, or name and date")
    return data


DELETE_SCHEMA = vol.All(ENTRY_SCHEMA.extend({
    vol.Optional("holiday_id"): POSITIVE_ID,
    vol.Optional("name"): cv.string,
    vol.Optional("date"): cv.string,
    vol.Optional("update_panels", default=True): cv.boolean,
}), _require_delete_target)


def entries(hass):
    return {key: value for key, value in hass.data.get(DOMAIN, {}).items()
            if isinstance(value, dict) and "base_url" in value}


def resolve_entry(hass, requested=None):
    available = entries(hass)
    if requested in available:
        return requested
    if requested:
        raise ServiceValidationError("The selected Protector.Net instance is not loaded")
    if len(available) != 1:
        raise ServiceValidationError("Select a loaded Protector.Net instance")
    return next(iter(available))


async def read_all(hass, entry_id, endpoint):
    """Read all pages of this entry's partition. Errors and malformed/repeated
    pages fail closed."""
    cfg = hass.data[DOMAIN][entry_id]
    partition = cfg.get("partition_id")
    rows, seen = [], set()
    for page in range(1, 1001):
        response = await api._request_with_reauth(
            hass, entry_id, "GET", f"{cfg['base_url']}/api/{endpoint}",
            params={"PageNumber": page, "PerPage": 100, "PartitionId": partition}, timeout=15)
        body = response.json()
        batch = body if isinstance(body, list) else body.get("Results") if isinstance(body, dict) else None
        if not isinstance(batch, list):
            raise ValueError(f"{endpoint} did not return a list")
        if not batch:
            return rows
        for row in batch:
            if not isinstance(row, dict) or row.get("Id") is None:
                raise ValueError(f"Invalid record in {endpoint}")
            row_id = str(row["Id"])
            if row_id in seen:
                raise ValueError(f"Repeated records while paging {endpoint}")
            seen.add(row_id)
            # Belt and braces: some list endpoints ignore PartitionId.
            if partition is not None and row.get("PartitionId") not in (None, partition):
                continue
            rows.append(row)
        # A bare array is unpaged. For paged responses, request the next page
        # even when short: servers may cap PerPage below our requested size.
        if isinstance(body, list):
            return rows
        total = body.get("TotalRecords", body.get("Total", body.get("TotalCount")))
        if isinstance(total, int) and len(seen) >= total:
            return rows
    raise ValueError(f"Too many pages in {endpoint}; refusing an incomplete list")


async def options(hass, entry_id):
    groups, zones = await asyncio.gather(
        read_all(hass, entry_id, "UserHolidayGroups"),
        # A holiday's groups take *User Holiday* Time Zones — not the regular
        # User Time Zones (the server rejects those: "No User Holiday TimeZone
        # Found for id").
        read_all(hass, entry_id, "UserHolidayTimeZones"))
    def named(rows):
        return sorted([{"Id": int(r["Id"]), "Name": str(r.get("Name") or r["Id"])}
                       for r in rows], key=lambda r: (r["Name"].casefold(), r["Id"]))
    return {"user_groups": named(groups), "time_zones": named(zones)}


def selected_rows(data):
    """Optional dropdown presence means its checkbox was selected."""
    return [(match[1], int(match[2]), value) for key, value in data.items()
            if (match := GROUP_FIELD.fullmatch(key))]


def resolve_call_entry(hass, data):
    selected_entries = {row[0] for row in selected_rows(data)}
    requested = data.get("config_entry_id")
    if len(selected_entries) > 1 or (requested and selected_entries - {requested}):
        raise ServiceValidationError("Select Holiday Groups from one Protector.Net instance")
    return resolve_entry(hass, requested or next(iter(selected_entries), None))


def normalize_groups(data, entry_id=None):
    """Exactly one input style; no silently ignored selections/default access."""
    rows = selected_rows(data)
    if rows:
        if any(k in data for k in ("user_groups", "user_group_ids", "user_group_id", "time_zone_id")):
            raise ServiceValidationError("Use the group checkboxes OR the legacy inputs, not both")
        if len({r[0] for r in rows}) != 1 or (entry_id and any(r[0] != entry_id for r in rows)):
            raise ServiceValidationError("Select Holiday Groups from the chosen Protector.Net instance")
        pairs = [{"Id": group, "TimeZoneId": zone} for _, group, zone in rows]
    elif "user_groups" in data:
        if any(k in data for k in ("user_group_ids", "user_group_id", "time_zone_id")):
            raise ServiceValidationError("Use user_groups OR the shared Time Zone fields, not both")
        pairs = data["user_groups"]
    else:
        if "user_group_ids" in data and "user_group_id" in data:
            raise ServiceValidationError("Use user_group_ids OR user_group_id")
        if not any(k in data for k in ("user_group_ids", "user_group_id", "time_zone_id")):
            raise ServiceValidationError("Check at least one User Holiday Group and choose its Time Zone")
        # Retain partial defaults only for explicitly supplied legacy inputs.
        ids = data.get("user_group_ids", [data.get("user_group_id", 1)])
        pairs = [{"Id": g, "TimeZoneId": data.get("time_zone_id", 1)} for g in ids]
    result = {}
    for row in pairs:
        group_id, zone_id = int(row["Id"]), int(row["TimeZoneId"])
        if group_id < 1 or zone_id < 1:
            raise ServiceValidationError("Group and Time Zone IDs must be positive")
        if group_id in result and result[group_id] != zone_id:
            raise ServiceValidationError("A User Holiday Group can have only one Time Zone per holiday")
        result[group_id] = zone_id
    if not result:
        raise ServiceValidationError("Select at least one User Holiday Group")
    return [{"Id": g, "TimeZoneId": z} for g, z in result.items()]


async def create(hass, entry_id, data):
    name = data["name"].strip()
    if not name or len(name) > 60:
        raise ServiceValidationError("Holiday name must contain 1–60 characters")
    if any(c in name for c in '?#$%^&*@!<>+=\\/;\"~'):
        raise ServiceValidationError("Holiday name contains a character rejected by Protector.Net")
    try:
        day = date.fromisoformat(data["date"]).isoformat()
    except (ValueError, TypeError):
        raise ServiceValidationError("Holiday date must be YYYY-MM-DD") from None
    pairs = normalize_groups(data, entry_id)
    cfg = hass.data[DOMAIN][entry_id]
    # Serialize duplicate-check + write for this HA instance. Other external
    # clients are not locked; we only return unambiguously identified new IDs.
    async with cfg.setdefault("holiday_write_lock", asyncio.Lock()):
        live = await options(hass, entry_id)
        groups = {r["Id"] for r in live["user_groups"]}
        zones = {r["Id"] for r in live["time_zones"]}
        if any(p["Id"] not in groups or p["TimeZoneId"] not in zones for p in pairs):
            raise ServiceValidationError("A selected group or Time Zone no longer exists; refresh the choices")
        existing = await read_all(hass, entry_id, "holidays")
        def matches(row):
            return (str(row.get("InitialDate") or "")[:10] == day and
                    str(row.get("Name") or "").strip().casefold() == name.casefold())
        duplicate = next((r for r in existing if matches(r)), None)
        if duplicate is not None and data.get("prevent_duplicates", True):
            return {"success": True, "created": False, "duplicate": True,
                    "id": duplicate["Id"], "name": name, "date": day,
                    "message": "Matching name/date exists. No groups or Time Zones were changed."}
        payload = {"Name": name, "InitialDate": day, "DoorGroups": [],
                   "FloorGroups": [], "IOGroups": [], "UserGroups": pairs}
        response = await api._request_with_reauth(
            hass, entry_id, "POST", f"{cfg['base_url']}/api/holidays",
            json=payload, timeout=15)
        # A successful write must never be retried just because response JSON
        # or subsequent lookup failed. Id=0 is a known Hartmann acknowledgement.
        try:
            ack = response.json()
        except ValueError:
            ack = {}
        holiday_id = ack.get("Id") if isinstance(ack, dict) else None
        if not isinstance(holiday_id, int) or holiday_id <= 0:
            holiday_id = None
            before = {str(r["Id"]) for r in existing}
            try:
                for _ in range(3):
                    await asyncio.sleep(0.5)
                    fresh = await read_all(hass, entry_id, "holidays")
                    candidates = [r for r in fresh if matches(r) and str(r["Id"]) not in before]
                    if len(candidates) == 1:
                        holiday_id = candidates[0]["Id"]
                        break
                    if len(candidates) > 1:
                        break
            except Exception:
                _LOGGER.warning("Holiday created but record ID lookup failed")
        result = {"success": True, "created": True, "duplicate": False,
                  "id": holiday_id, "name": name, "date": day,
                  "user_groups": pairs, "acknowledgement": ack}
        if len(pairs) == 1:
            result.update(user_group_id=pairs[0]["Id"], time_zone_id=pairs[0]["TimeZoneId"])
        if holiday_id is None:
            result["warning"] = "Created, but ID could not be resolved. Check Protector.Net; do not blindly retry."
        if data.get("update_panels", True):
            await api.request_update_panels(hass, entry_id)
        return result


def describe(hass):
    """Native action rows: optional checkbox plus one named dropdown per group.

    Stable instance/group IDs keep saved actions valid after a name change.
    Sections are visual only; their field keys remain flat in action data.
    """
    available = entries(hass)
    fields = {
        "name": {"name": "Holiday Name", "required": True, "selector": {"text": {}}},
        "date": {"name": "Date", "required": True, "selector": {"date": {}}},
    }
    for entry_id, cfg in available.items():
        catalog = cfg.get("holiday_catalog")
        if not catalog:
            continue
        zones = [{"value": str(r["Id"]), "label": f'{r["Name"]} (ID {r["Id"]})'}
                 for r in catalog["time_zones"]]
        title = "User Groups"
        if len(available) > 1:
            entry = hass.config_entries.async_get_entry(entry_id)
            title += f" — {entry.title if entry else entry_id} ({entry_id})"
        fields[f"holiday_groups_{entry_id}"] = {
            "name": title, "collapsed": False, "fields": {
                f"holiday_group_{entry_id}_{row['Id']}": {
                    "name": row["Name"], "required": False,
                    "description": f"Allow Time Zone for User Holiday Group ID {row['Id']}. Check to include this group.",
                    "selector": {"select": {"mode": "dropdown", "options": zones}},
                } for row in catalog["user_groups"]
            },
        }
    fields.update({
        "prevent_duplicates": {"name": "Prevent Duplicates", "default": True, "selector": {"boolean": {}}},
        "update_panels": {"name": "Update Panels", "description": "Push the holiday to the panels right away.", "default": True, "selector": {"boolean": {}}},
        "config_entry_id": {"name": "Protector.Net Instance", "selector": {"config_entry": {"integration": DOMAIN}}},
        "legacy_inputs": {"name": "Legacy / YAML inputs", "collapsed": True, "fields": {
            "user_group_ids": {"name": "User Holiday Group IDs", "description": "Groups sharing time_zone_id. Leave empty when using group checkboxes.", "selector": {"object": {}}},
            "time_zone_id": {"name": "Shared Allow Time Zone ID", "selector": {"number": {"min": 1, "mode": "box"}}},
            "user_groups": {"name": "User Groups and Time Zones", "description": "Alternative list of {Id, TimeZoneId} pairs. Leave empty when using group checkboxes.", "selector": {"object": {}}},
            "user_group_id": {"name": "User Holiday Group ID", "selector": {"number": {"min": 1, "mode": "box"}}},
        }},
    })
    async_set_service_schema(hass, DOMAIN, "create_holiday", {
        "name": "Create Holiday", "description": "Check each User Holiday Group and choose its Allow Time Zone to create one holiday. If groups are missing, run Get Holiday Options and reload the browser.", "fields": fields})


async def refresh(hass, entry_id):
    try:
        catalog = await options(hass, entry_id)
        if entry_id in entries(hass):
            hass.data[DOMAIN][entry_id]["holiday_catalog"] = catalog
            describe(hass)
        return catalog
    except Exception:
        _LOGGER.debug("Could not load holiday choices; run Get Holiday Options to retry")
        raise


async def setup(hass):
    async def handle_create(call):
        return await create(hass, resolve_call_entry(hass, call.data), call.data)

    async def handle_options(call):
        entry_id = resolve_entry(hass, call.data.get("config_entry_id"))
        return {"success": True, "config_entry_id": entry_id, **await refresh(hass, entry_id)}

    async def handle_delete(call):
        entry_id = resolve_entry(hass, call.data.get("config_entry_id"))
        cfg = hass.data[DOMAIN][entry_id]
        holiday_id = call.data.get("holiday_id")
        async with cfg.setdefault("holiday_write_lock", asyncio.Lock()):
            if holiday_id is None:
                try:
                    day = date.fromisoformat(call.data["date"]).isoformat()
                except (ValueError, TypeError):
                    raise ServiceValidationError("Holiday date must be YYYY-MM-DD") from None
                name = call.data["name"].strip().casefold()
                found = [r for r in await read_all(hass, entry_id, "holidays")
                         if str(r.get("InitialDate") or "")[:10] == day
                         and str(r.get("Name") or "").strip().casefold() == name]
                if not found:
                    return {"success": False, "error": "No holiday with that name and date"}
                if len(found) > 1:
                    raise ServiceValidationError(
                        "More than one holiday has that name and date; delete by holiday_id")
                holiday_id = found[0]["Id"]
            response = await api._request_with_reauth(
                hass, entry_id, "DELETE", f"{cfg['base_url']}/api/holidays/{holiday_id}", timeout=15)
            try:
                ack = response.json()
            except ValueError:
                ack = {}
        if call.data.get("update_panels", True):
            await api.request_update_panels(hass, entry_id)
        return {"success": True, "id": holiday_id, "acknowledgement": ack}

    hass.services.async_register(DOMAIN, "create_holiday", handle_create,
        schema=CREATE_SCHEMA, supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "delete_holiday", handle_delete,
        schema=DELETE_SCHEMA, supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "get_holiday_options", handle_options,
        schema=ENTRY_SCHEMA, supports_response=SupportsResponse.ONLY)
    describe(hass)
