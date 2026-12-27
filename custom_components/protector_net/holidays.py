"""Holiday actions for user and door groups. No access plan group writes.

Door fields use door_holiday_group_<entry_id>_<group_id> and a separate
set of time zones. YAML callers can also pass door_groups directly.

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
DOOR_FIELD = re.compile(r"^door_holiday_group_([A-Za-z0-9]+)_([1-9][0-9]*)$")
DOOR_GROUPS = "DoorHolidayGroups/ByPrivilege/Manage_Holidays"
DOOR_ZONES = "DoorHolidayTimeZones/ByPrivilege/Manage_Holidays"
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
    vol.Match(DOOR_FIELD): POSITIVE_ID,
    vol.Optional("door_groups"): vol.All([PAIR], vol.Length(min=1)),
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
    door_list = endpoint in (DOOR_GROUPS, DOOR_ZONES)
    if door_list and partition is None:
        raise ValueError("No partition selected for door holidays")
    rows, seen = [], set()
    expected = None
    for page in range(1, 1001):
        response = await api._request_with_reauth(
            hass, entry_id, "GET", f"{cfg['base_url']}/api/{endpoint}",
            params={"PageNumber": page, "PerPage": 100, "PartitionId": partition}, timeout=15)
        body = response.json()
        batch = body if isinstance(body, list) else body.get("Results") if isinstance(body, dict) else None
        if not isinstance(batch, list):
            raise ValueError(f"{endpoint} did not return a list")
        if isinstance(body, dict):
            total = body.get("TotalRecords", body.get("Total", body.get("TotalCount")))
            if isinstance(total, int):
                expected = total
        if not batch:
            # An empty page is the end of the list. The total can be higher when
            # the server filters rows by partition but counts every partition.
            if expected is not None and len(seen) < expected:
                _LOGGER.debug("%s: read %s rows, server total is %s",
                              endpoint, len(seen), expected)
            return rows
        for row in batch:
            if not isinstance(row, dict) or row.get("Id") is None:
                raise ValueError(f"Invalid record in {endpoint}")
            row_id = str(row["Id"])
            if row_id in seen:
                raise ValueError(f"Repeated records while paging {endpoint}")
            seen.add(row_id)
            # Belt and braces: some list endpoints ignore PartitionId.
            if door_list and row.get("PartitionId") is None:
                raise ValueError(f"Missing partition in {endpoint}")
            if (partition is not None and row.get("PartitionId") is not None
                    and str(row["PartitionId"]) != str(partition)):
                continue
            rows.append(row)
        # A bare array is unpaged. For paged responses, request the next page
        # even when short: servers may cap PerPage below our requested size.
        if isinstance(body, list):
            return rows
        if expected is not None and len(seen) >= expected:
            return rows
    raise ValueError(f"Too many pages in {endpoint}; refusing an incomplete list")


def _named(rows):
    """Show active records only. Keep IDs stable even after a rename."""
    return sorted(
        [{"Id": POSITIVE_ID(r["Id"]), "Name": str(r.get("Name") or r["Id"])}
         for r in rows if r.get("DeletedOn") is None],
        key=lambda r: (r["Name"].casefold(), r["Id"]),
    )


async def _catalog(hass, entry_id, kind):
    if kind == "door":
        endpoints = (DOOR_GROUPS, DOOR_ZONES)
        keys = ("door_groups", "door_time_zones")
    else:
        endpoints = ("UserHolidayGroups", "UserHolidayTimeZones")
        keys = ("user_groups", "time_zones")  # original response keys
    groups, zones = await asyncio.gather(
        *(read_all(hass, entry_id, endpoint) for endpoint in endpoints)
    )
    return {keys[0]: _named(groups), keys[1]: _named(zones)}


async def options(hass, entry_id):
    """Discover independently, so missing door privileges do not hide user rows."""
    catalog = {"user_groups": [], "time_zones": [],
               "door_groups": [], "door_time_zones": []}
    unavailable = []
    kinds = ("user", "door")
    results = await asyncio.gather(
        *(_catalog(hass, entry_id, kind) for kind in kinds), return_exceptions=True
    )
    for kind, result in zip(kinds, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            unavailable.append(kind)
            _LOGGER.debug("Unable to refresh %s holiday options (%s)",
                          kind, type(result).__name__)
        else:
            catalog.update(result)
    if unavailable:
        catalog["unavailable"] = unavailable
        catalog["warning"] = (
            f"Could not read {' and '.join(unavailable)} holiday options. "
            "Check the account's Manage Holidays permission and partition, then refresh."
        )
    return catalog


def selected_rows(data, pattern=GROUP_FIELD):
    """Optional dropdown presence means its checkbox was selected."""
    return [(match[1], int(match[2]), value) for key, value in data.items()
            if (match := pattern.fullmatch(key))]


def resolve_call_entry(hass, data):
    selected_entries = {r[0] for pattern in (GROUP_FIELD, DOOR_FIELD)
                        for r in selected_rows(data, pattern)}
    requested = data.get("config_entry_id")
    if len(selected_entries) > 1 or (requested and selected_entries - {requested}):
        raise ServiceValidationError("Select Holiday Groups from one Protector.Net instance")
    return resolve_entry(hass, requested or next(iter(selected_entries), None))


def normalize_groups(data, entry_id=None):
    """Preserve all existing user field formats, including user-only defaults."""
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
        has_ids = "user_group_ids" in data or "user_group_id" in data
        if not has_ids and "time_zone_id" not in data:
            return []
        if (selected_rows(data, DOOR_FIELD) or "door_groups" in data) and (
                not has_ids or "time_zone_id" not in data):
            raise ServiceValidationError(
                "With door groups, specify both user group IDs and the user time_zone_id "
                "or leave both empty."
            )
        # Retain partial defaults only for existing user-only calls.
        ids = data.get("user_group_ids", [data.get("user_group_id", 1)])
        pairs = [{"Id": g, "TimeZoneId": data.get("time_zone_id", 1)} for g in ids]
    return _unique_pairs(pairs, "User")


def normalize_doors(data, entry_id):
    """A door always needs an explicit time zone. Never default to a door mode."""
    rows = selected_rows(data, DOOR_FIELD)
    if rows and "door_groups" in data:
        raise ServiceValidationError("Use door group checkboxes or door_groups, not both")
    if any(entry != entry_id for entry, _, _ in rows):
        raise ServiceValidationError("Choose Door Holiday Groups from the selected instance")
    if rows:
        return _unique_pairs([{"Id": g, "TimeZoneId": z} for _, g, z in rows], "Door")
    if "door_groups" in data:
        return _unique_pairs(data["door_groups"], "Door")
    return []


def _unique_pairs(pairs, kind):
    result = {}
    for row in pairs:
        group_id, zone_id = int(row["Id"]), int(row["TimeZoneId"])
        if group_id < 1 or zone_id < 1:
            raise ServiceValidationError("Group and Time Zone IDs must be positive")
        if group_id in result and result[group_id] != zone_id:
            raise ServiceValidationError(f"A {kind} Holiday Group can have only one Time Zone per holiday")
        result[group_id] = zone_id
    if not result:
        raise ServiceValidationError(f"Select at least one {kind} Holiday Group")
    return [{"Id": g, "TimeZoneId": z} for g, z in result.items()]


async def _validate_selection(hass, entry_id, kind, pairs):
    """Do not trust cached choices or reuse IDs across catalogs."""
    try:
        live = await _catalog(hass, entry_id, kind)
    except Exception as err:
        raise ServiceValidationError(
            f"Could not verify {kind} holiday options. No holiday was sent. "
            "Check Manage Holidays permissions and run Get Holiday Options."
        ) from err
    groups = {r["Id"] for r in live[f"{kind}_groups"]}
    zones = {r["Id"] for r in live["door_time_zones" if kind == "door" else "time_zones"]}
    for pair in pairs:
        if pair["Id"] not in groups or pair["TimeZoneId"] not in zones:
            raise ServiceValidationError(
                f"Invalid {kind} holiday group {pair['Id']} or time zone "
                f"{pair['TimeZoneId']}. Refresh the choices and check the partition."
            )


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
    doors = normalize_doors(data, entry_id)
    if not pairs and not doors:
        raise ServiceValidationError("Select at least one User or Door Holiday Group and its Time Zone")
    cfg = hass.data[DOMAIN][entry_id]
    # Serialize duplicate-check + write for this HA instance. Other external
    # clients are not locked; we only return unambiguously identified new IDs.
    async with cfg.setdefault("holiday_write_lock", asyncio.Lock()):
        if pairs:
            await _validate_selection(hass, entry_id, "user", pairs)
        if doors:
            await _validate_selection(hass, entry_id, "door", doors)
        existing = await read_all(hass, entry_id, "holidays")
        def matches(row):
            return (str(row.get("InitialDate") or "")[:10] == day and
                    str(row.get("Name") or "").strip().casefold() == name.casefold())
        duplicate = next((r for r in existing if matches(r)), None)
        if duplicate is not None and data.get("prevent_duplicates", True):
            return {"success": True, "created": False, "duplicate": True,
                    "id": duplicate["Id"], "name": name, "date": day,
                    "message": "Matching name/date exists. No groups or Time Zones were changed."}
        payload = {"Name": name, "InitialDate": day, "DoorGroups": doors,
                   "FloorGroups": [], "IOGroups": [], "UserGroups": pairs}
        if doors:
            payload["WillReoccur"] = False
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
        if doors:
            result["door_groups"] = doors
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
        suffix = ""
        if len(available) > 1:
            entry = hass.config_entries.async_get_entry(entry_id)
            suffix = f" — {entry.title if entry else entry_id} ({entry_id})"
        for kind, prefix, zone_key in (
            ("user", "holiday_group", "time_zones"),
            ("door", "door_holiday_group", "door_time_zones"),
        ):
            groups = catalog.get(f"{kind}_groups", [])
            zones = [{"value": str(r["Id"]), "label": f'{r["Name"]} (ID {r["Id"]})'}
                     for r in catalog.get(zone_key, [])]
            if not groups or not zones:
                continue
            label = kind.title()
            fields[f"{prefix}s_{entry_id}"] = {
                "name": f"{label} Groups{suffix}", "collapsed": False,
                "fields": {
                    f"{prefix}_{entry_id}_{row['Id']}": {
                        "name": row["Name"], "required": False,
                        "description": (
                            f"{label} Holiday Group ID {row['Id']}. "
                            f"Check to include and select a {label} Holiday Time Zone."
                        ),
                        "selector": {"select": {"mode": "dropdown", "options": zones}},
                    } for row in groups
                },
            }
    fields.update({
        "prevent_duplicates": {"name": "Prevent Duplicates", "default": True, "selector": {"boolean": {}}},
        "update_panels": {"name": "Update Panels", "description": "Push the holiday to the panels right away.", "default": True, "selector": {"boolean": {}}},
        "config_entry_id": {"name": "Protector.Net Instance", "selector": {"config_entry": {"integration": DOMAIN}}},
        "legacy_inputs": {"name": "Legacy / YAML inputs", "collapsed": True, "fields": {
            "door_groups": {"name": "Door Groups and Time Zones", "description": "List of {Id, TimeZoneId} pairs. Leave empty when using door checkboxes.", "selector": {"object": {}}},
            "user_group_ids": {"name": "User Holiday Group IDs", "description": "Groups sharing time_zone_id. Leave empty when using group checkboxes.", "selector": {"object": {}}},
            "time_zone_id": {"name": "Shared Allow Time Zone ID", "selector": {"number": {"min": 1, "mode": "box"}}},
            "user_groups": {"name": "User Groups and Time Zones", "description": "Alternative list of {Id, TimeZoneId} pairs. Leave empty when using group checkboxes.", "selector": {"object": {}}},
            "user_group_id": {"name": "User Holiday Group ID", "selector": {"number": {"min": 1, "mode": "box"}}},
        }},
    })
    async_set_service_schema(hass, DOMAIN, "create_holiday", {
        "name": "Create Holiday", "description": "Choose user groups, door groups, or both. Select a holiday time zone for each checked group. If groups are missing, run Get Holiday Options and reload the browser.", "fields": fields})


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
        catalog = await refresh(hass, entry_id)
        return {"success": not catalog.get("unavailable"), "config_entry_id": entry_id, **catalog}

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
