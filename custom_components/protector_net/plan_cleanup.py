"""Remove duplicate action plans left behind by an old lookup bug.

Before 0.2.9, a failed action-plan lookup looked the same as "no plan exists",
so the integration created another "HA Door Log" (or "<name> (Home Assistant)")
plan every time the lookup failed — and every websocket reconnect re-ran it. A
failure between creating a plan and writing its contents also left empty
shells. One site had 52 of them in a single partition.

The lookup is fixed in api.py. This module removes what was already created.

What it deletes, per config entry, in that entry's own partition only:
  * System plans named exactly "HA Door Log" whose contents are exactly what
    the integration writes, or empty — except the one the integration uses.
  * System plans named "<name> (Home Assistant)" whose contents match the
    copy the integration uses, or are empty — except that copy.

Never deleted: the plan in use, any plan an action trigger points to, any plan
another plan runs (ExecuteActionPlan), and anything whose contents differ.

It runs once automatically per entry (first start on 0.2.9) and can be run by
hand with the `cleanup_duplicate_plans` service, which previews by default.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import api
from .const import DOMAIN

_LOGGER = logging.getLogger(f"{DOMAIN}.plan_cleanup")

LOG_PLAN_NAME = "HA Door Log"
CLONE_MARKER = " (Home Assistant)"
LOG_PLAN_CONTENTS = {
    "InitVar": {},
    "Action": {
        "_Type": "Log",
        "Parameters": {"Level": 1, "Message": "@{Session.App} unlocked @{Session.Door}"},
        "Fail": None,
        "Always": None,
        "Then": None,
    },
}
SERVICE_CLEANUP = "cleanup_duplicate_plans"


def _contents(raw: Any) -> Any:
    """Parsed plan contents; None for empty."""
    if raw in (None, "", "null"):
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return ("unparsed", str(raw))


async def _plan_contents(hass, entry_id: str, plan: dict) -> Any:
    if "Contents" in plan:
        return _contents(plan.get("Contents"))
    detail = await api.get_action_plan_detail(hass, entry_id, int(plan["Id"]))
    res = detail.get("Result", detail) if isinstance(detail, dict) else {}
    return _contents((res or {}).get("Contents"))


async def _referenced_ids(hass, entry_id: str, plans_contents: dict[int, Any]) -> set[int]:
    cfg = hass.data[DOMAIN][entry_id]
    triggers: list = []
    per_page = 100  # servers reject large page sizes (PerPage=1000 -> HTTP 400)
    for page in range(1, 101):
        resp = await api._request_with_reauth(
            hass, entry_id, "GET", f"{cfg['base_url']}/api/Triggers",
            params={"PageNumber": page, "PerPage": per_page}, timeout=15,
        )
        data = resp.json()
        batch = data.get("Results") if isinstance(data, dict) else data
        if not isinstance(batch, list):
            raise ValueError("Triggers response has no list")
        triggers += batch
        total = data.get("TotalRecords") if isinstance(data, dict) else None
        if len(batch) < per_page or (isinstance(total, int) and len(triggers) >= total):
            break
    else:
        raise ValueError("Too many trigger pages; refusing an incomplete list")
    refs = {int(t["ActionPlanId"]) for t in triggers if t.get("ActionPlanId") is not None}
    for contents in plans_contents.values():
        if contents is None:
            continue
        for m in re.finditer(r'"ActionPlanId"\s*:\s*(\d+)', json.dumps(contents)):
            refs.add(int(m.group(1)))
    return refs


async def find_duplicates(hass: HomeAssistant, entry_id: str) -> dict[str, Any]:
    """Work out what would be deleted. Raises if anything can't be read —
    an incomplete picture must never lead to a delete."""
    cfg = hass.data[DOMAIN][entry_id]
    partition = cfg["partition_id"]
    all_plans = await api.get_action_plans(hass, entry_id, raise_on_error=True)
    # References are checked across every plan in the partition (any type)
    # plus every action trigger; only this partition's System plans are
    # candidates for deletion.
    contents = {int(p["Id"]): await _plan_contents(hass, entry_id, p) for p in all_plans}
    refs = await _referenced_ids(hass, entry_id, contents)
    plans = [p for p in all_plans if p.get("PartitionId") == partition and p.get("PlanType") == "System"]

    keep: list[dict] = []
    delete: list[dict] = []
    skipped: list[dict] = []

    def _decide(group: list[dict], keep_plan: dict, template: Any) -> None:
        keep.append({"id": keep_plan["Id"], "name": keep_plan.get("Name")})
        for p in group:
            if p is keep_plan:
                continue
            pid = int(p["Id"])
            c = contents.get(pid)
            entry = {"id": pid, "name": p.get("Name")}
            if pid in refs:
                skipped.append({**entry, "reason": "used by a trigger or another plan"})
            elif c is None or c == template:
                delete.append({**entry, "empty": c is None})
            else:
                skipped.append({**entry, "reason": "contents differ"})

    # HA Door Log
    logs = [p for p in plans if p.get("Name") == LOG_PLAN_NAME]
    if logs:
        in_use = cfg.get("ha_log_plan_id")
        keep_plan = next((p for p in logs if p.get("Id") == in_use), None)
        if keep_plan is None:
            keep_plan = next((p for p in logs if contents.get(int(p["Id"])) == LOG_PLAN_CONTENTS), logs[0])
        _decide(logs, keep_plan, LOG_PLAN_CONTENTS)

    # "<name> (Home Assistant)" copies
    clones: dict[str, list[dict]] = {}
    for p in plans:
        name = str(p.get("Name") or "")
        if name.endswith(CLONE_MARKER):
            clones.setdefault(name, []).append(p)
    for group in clones.values():
        if len(group) < 2:
            continue
        keep_plan = next((p for p in group if contents.get(int(p["Id"])) is not None), group[0])
        _decide(group, keep_plan, contents.get(int(keep_plan["Id"])))

    return {"keep": keep, "delete": delete, "skipped": skipped}


async def run_cleanup(hass: HomeAssistant, entry_id: str, *, preview: bool) -> dict[str, Any]:
    found = await find_duplicates(hass, entry_id)
    if preview or not found["delete"]:
        return {"preview": preview, **found, "deleted": []}
    cfg = hass.data[DOMAIN][entry_id]
    deleted, failed = [], []
    for item in found["delete"]:
        try:
            await api._request_with_reauth(
                hass, entry_id, "DELETE", f"{cfg['base_url']}/api/ActionPlans/{item['id']}", timeout=15,
            )
            deleted.append(item)
        except Exception as e:
            failed.append({**item, "error": str(e)})
    _LOGGER.info(
        "[%s] Duplicate action plan cleanup: deleted %d (%s), kept %s, failed %d",
        entry_id, len(deleted), [d["id"] for d in deleted],
        [k["id"] for k in found["keep"]], len(failed),
    )
    return {"preview": False, **found, "deleted": deleted, "failed": failed}


async def auto_run_once(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """First start on 0.2.9: clean up once. Marked done only when it completes
    without errors, so a server outage just means it tries again next start."""
    store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.plan_cleanup")
    try:
        state = await store.async_load() or {}
    except Exception:
        state = {}
    if state.get("done"):
        return
    try:
        res = await run_cleanup(hass, entry.entry_id, preview=False)
    except Exception as e:
        _LOGGER.debug("[%s] Duplicate plan cleanup postponed: %s", entry.entry_id, e)
        return
    if res.get("failed"):
        return
    await store.async_save({
        "done": True,
        "at": dt_util.utcnow().isoformat(),
        "deleted": [d["id"] for d in res.get("deleted", [])],
    })


async def async_remove_store(hass: HomeAssistant, entry_id: str) -> None:
    try:
        await Store(hass, 1, f"{DOMAIN}.{entry_id}.plan_cleanup").async_remove()
    except Exception:
        pass


async def async_setup_services(hass: HomeAssistant) -> None:
    async def handle(call: ServiceCall) -> dict[str, Any]:
        preview = call.data.get("preview", True)
        wanted = call.data.get("config_entry_id")
        results = []
        for entry_id, cfg in list((hass.data.get(DOMAIN) or {}).items()):
            if not isinstance(cfg, dict) or "base_url" not in cfg:
                continue
            if wanted and entry_id != wanted:
                continue
            entry = hass.config_entries.async_get_entry(entry_id)
            try:
                res = await run_cleanup(hass, entry_id, preview=preview)
            except Exception as e:
                res = {"error": f"not run: {e}"}
            results.append({"entry_id": entry_id, "title": entry.title if entry else entry_id, **res})
        return {"preview": preview, "results": results}

    hass.services.async_register(
        DOMAIN, SERVICE_CLEANUP, handle,
        schema=vol.Schema({
            vol.Optional("preview", default=True): cv.boolean,
            vol.Optional("config_entry_id"): cv.string,
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )
