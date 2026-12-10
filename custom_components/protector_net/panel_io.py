"""Panel I/O: Hartmann Aux inputs and Aux outputs in Home Assistant.

Added in 0.2.9. Everything here is opt-in (options[KEY_IO_ENABLED]); with the
feature off nothing is discovered, no entities exist and the websocket is not
asked to subscribe to anything new.

Scope: only Aux inputs and Aux outputs. That is exactly what Hartmann's own
Override Inputs / Override Outputs menus offer — `/api/Inputs` and
`/api/Outputs` return nothing else. Door strikes, openers, exit buttons and
door contacts are driven by the door controls and stay out.

Pieces:
  * IOManager (one per config entry): discovery from /api/Panels +
    /api/Panels/{id}/Inputs + /api/Panels/{id}/Relays, the selection rules
    (ticked + auto-added), live state from the websocket, overrides with
    HA-side timers, restore after a panel cold start, and HA-managed I/O
    schedules (Input / Output Time Zones written by HA).
  * IOSensor: one read-only binary_sensor per tracked I/O, under a per-panel
    device. Control is only through the services, on purpose — a stray
    "turn off all switches" must never drop mag holders or fire a siren.
  * Services: override_io, resume_io, set_io_schedule_mode.

State conventions:
  * Output: on = relay active (websocket ``status`` != 0, or OUTPUT_STATE ON).
  * Input:  on = input active (websocket ``enabled``, XOR IsInverted under the
    integration-wide INVERSION_CONVENTION, same as door contacts).
  * Input ``allowed``: Odyssey reports it (/api/Inputs/{id}/Status). Protector.Net
    has no endpoint for it, so HA works it out: an active HA override decides
    it, else the input's Hartmann schedule at the current time, else (no
    schedule) allowed. Overrides made in Hartmann and holidays are invisible
    to that calculation; ``allowed_source`` says where the value came from.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

import voluptuous as vol

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import api
from .compat import async_via_hub
from .const import (
    DOMAIN,
    INVERSION_CONVENTION,
    IO_INPUT_USAGES,
    IO_OUTPUT_USAGES,
    KEY_IO_AUTO_ADD,
    KEY_IO_ENABLED,
    KEY_IO_MANAGER,
    KEY_IO_SELECTED,
    KEY_MANAGED_IO,
    SIGNAL_IO_FRAME,
    SIGNAL_IO_STATE,
    SIGNAL_IO_UPDATED,
    SIGNAL_PANEL_STARTED,
    SIGNAL_PANEL_STATE,
    SIGNAL_PANELS_ONLINE,
)

_LOGGER = logging.getLogger(f"{DOMAIN}.io")

STORE_VERSION = 1
KIND_IN = "in"
KIND_OUT = "out"

# Hartmann's factory names: "Input 1-3", "Output 1-2", TDM "Output 3".
_DEFAULT_NAME_RE = re.compile(r"^\s*(input|output)\s*\d+(\s*-\s*\d+)?\s*$", re.IGNORECASE)
_UNIQUE_RE = re.compile(r"_io_(in|out)_(\d+)\|(.+)$")

# Consecutive successful syncs that must report an I/O as gone / no longer Aux
# before its entity is removed. Offline panels and server errors never count.
REMOVE_AFTER_CHECKS = 2

# Wait after a panel reports STARTED before restoring overrides, so the
# panel's own post-boot state frames land first.
RESTORE_SETTLE_SECONDS = 5.0

# Odyssey input-status poll (only for tracked inputs, only on Odyssey).
INPUT_STATUS_POLL = timedelta(seconds=60)
# Re-evaluate schedule-derived `allowed` once a minute.
ALLOWED_TICK = timedelta(seconds=60)

OUTPUT_OVERRIDE = {"on": "Activate", "off": "Deactivate", "toggle": "Toggle"}
INPUT_OVERRIDE = {"on": "Allowed", "off": "NotAllowed"}

# Panel model -> I/O config write endpoint. Models without one (POE-TDM and
# older door panels use the ODM format, which has no schedule field; elevator
# panels have no I/O) get sensors and overrides but no managed schedules.
def io_write_endpoint(model: str) -> Optional[str]:
    m = (model or "").upper()
    if "TDM" in m or "ELEVATOR" in m:
        return None
    if m.startswith("PRS"):
        return "PRSIO"
    if "IO" in m:
        return "IO"
    return None


def io_key(kind: str, io_id: int) -> str:
    return f"{kind}:{int(io_id)}"


def parse_key(key: str) -> tuple[str, int]:
    kind, _, raw = str(key).partition(":")
    return kind, int(raw)


def is_named(name: str) -> bool:
    return bool(name) and not _DEFAULT_NAME_RE.match(name)


def _results(data: Any) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        res = data.get("Results")
        if isinstance(res, list):
            return res
        res = data.get("Result")
        if isinstance(res, list):
            return res
    raise ValueError("unexpected response shape")


# ============================================================================
# REST helpers (all raise on failure — callers decide what a failure means)
# ============================================================================

async def _get(hass, entry_id: str, path: str, params: Optional[dict] = None) -> Any:
    cfg = hass.data[DOMAIN][entry_id]
    resp = await api._request_with_reauth(
        hass, entry_id, "GET", f"{cfg['base_url']}{path}", params=params, timeout=15
    )
    return resp.json()


async def _send(hass, entry_id: str, method: str, path: str, body: Any = None) -> Any:
    cfg = hass.data[DOMAIN][entry_id]
    resp = await api._request_with_reauth(
        hass, entry_id, method, f"{cfg['base_url']}{path}", json=body, timeout=20
    )
    try:
        return resp.json() if resp.content else {}
    except ValueError:
        return {}


async def fetch_panels(hass, entry_id: str) -> list[dict]:
    cfg = hass.data[DOMAIN][entry_id]
    data = await _get(hass, entry_id, "/api/Panels",
                      {"PartitionId": cfg["partition_id"], "PageNumber": 1, "PerPage": 500})
    return _results(data)


async def fetch_panel_io(hass, entry_id: str, panel_id: int) -> tuple[list[dict], list[dict]]:
    inputs = _results(await _get(hass, entry_id, f"/api/Panels/{int(panel_id)}/Inputs"))
    relays = _results(await _get(hass, entry_id, f"/api/Panels/{int(panel_id)}/Relays"))
    return inputs, relays


async def fetch_time_zone(hass, entry_id: str, kind: str, tz_id: int) -> Optional[dict]:
    path = "InputTimeZones" if kind == KIND_IN else "OutputTimeZones"
    data = await _get(hass, entry_id, f"/api/{path}/{int(tz_id)}")
    if isinstance(data, dict):
        return data.get("Result") if isinstance(data.get("Result"), dict) else data
    return None


async def list_time_zones(hass, entry_id: str, kind: str) -> list[dict]:
    cfg = hass.data[DOMAIN][entry_id]
    path = "InputTimeZones" if kind == KIND_IN else "OutputTimeZones"
    data = await _get(hass, entry_id, f"/api/{path}",
                      {"PartitionId": cfg["partition_id"], "PageNumber": 1, "PerPage": 500})
    return _results(data)


# ============================================================================
# Manager
# ============================================================================

class IOManager:
    """Per-entry panel I/O state and behaviour."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.entry_id = entry.entry_id
        self._store = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.io")
        # decided:    keys that were on the Panel I/O page when it was last saved
        #             (the user ticked or unticked them; never auto-added).
        # auto_added: keys added automatically because they have a name.
        self._data: dict[str, Any] = {"decided": [], "auto_added": [], "overrides": {}}
        self._lock = asyncio.Lock()          # discovery
        self._cmd_lock = asyncio.Lock()      # overrides / schedule writes

        self.items: dict[str, dict] = {}      # key -> item (all Aux I/O found)
        self.panels: dict[int, dict] = {}     # panel_id -> {name, mac, model}
        self.doors: dict[tuple[int, int], dict] = {}  # (panel_id, index) -> door
        self.synced = False

        self._index: dict[tuple[str, str, int], str] = {}  # (mac, kind, idx) -> key
        self.live: dict[str, Any] = {}        # key -> raw live value
        self.live_ts: dict[str, str] = {}
        self.odyssey_allowed: dict[str, bool] = {}
        self._odyssey_status: Optional[bool] = None  # None = not probed
        self._tz_cache: dict[tuple[str, int], dict] = {}

        self.offline_panel_ids: set[int] = set()
        self.offline_macs: set[str] = set()

        self._missing: dict[str, int] = {}    # key -> consecutive "gone" syncs
        self._timers: dict[str, Callable[[], None]] = {}
        self._add_entities: Optional[Callable[[list[str]], None]] = None
        self._entity_keys: set[str] = set()
        self._unsubs: list[Callable[[], None]] = []

    # ---------------- options / persistence ----------------

    @property
    def enabled(self) -> bool:
        return bool(self.entry.options.get(KEY_IO_ENABLED, False))

    @property
    def auto_add(self) -> bool:
        return bool(self.entry.options.get(KEY_IO_AUTO_ADD, True))

    @property
    def managed(self) -> dict[str, dict]:
        return {str(k): dict(v) for k, v in (self.entry.options.get(KEY_MANAGED_IO) or {}).items()}

    def selected_keys(self) -> set[str]:
        """What the user wants tracked (independent of what currently exists)."""
        chosen = set(self.entry.options.get(KEY_IO_SELECTED) or [])
        chosen |= set(self._data.get("auto_added") or [])
        return chosen

    def tracked_keys(self) -> set[str]:
        """Selected keys that exist as Aux I/O (plus ones pending removal)."""
        sel = self.selected_keys()
        return {k for k in sel if k in self.items or k in self._missing}

    async def async_load(self) -> None:
        try:
            data = await self._store.async_load()
        except Exception as e:
            _LOGGER.warning("[%s] Could not load I/O store: %s", self.entry_id, e)
            data = None
        if isinstance(data, dict):
            self._data.update(data)
        self._data.setdefault("overrides", {})

    async def _async_save(self) -> None:
        try:
            await self._store.async_save(self._data)
        except Exception as e:
            _LOGGER.warning("[%s] Could not save I/O store: %s", self.entry_id, e)

    async def async_remove_store(self) -> None:
        try:
            await self._store.async_remove()
        except Exception:
            pass

    async def async_selection_saved(self, all_keys: list[str]) -> None:
        """Called after the Panel I/O options page is submitted: the ticked set
        in options is now authoritative, so forget auto-added keys and mark
        everything that was on the page as decided (never auto-added)."""
        self._data["auto_added"] = []
        self._data["decided"] = sorted(set(self._data.get("decided") or []) | set(all_keys))
        await self._async_save()

    # ---------------- lifecycle ----------------

    @callback
    def async_start(self) -> None:
        """Wire signals. Discovery itself runs from the entry's sync tasks."""
        if not self.enabled:
            return
        hass, eid = self.hass, self.entry_id
        self._unsubs += [
            async_dispatcher_connect(hass, f"{SIGNAL_IO_FRAME}_{eid}", self._on_frame),
            async_dispatcher_connect(hass, f"{SIGNAL_PANEL_STATE}_{eid}", self._on_panel_state),
            async_dispatcher_connect(hass, f"{SIGNAL_PANELS_ONLINE}_{eid}", self._on_panels_online),
            async_dispatcher_connect(hass, f"{SIGNAL_PANEL_STARTED}_{eid}", self._on_panel_started),
            async_track_time_interval(hass, self._tick_allowed, ALLOWED_TICK),
            async_track_time_interval(hass, self._poll_input_status, INPUT_STATUS_POLL),
        ]
        self._resume_saved_timers()

    @callback
    def async_stop(self) -> None:
        for u in self._unsubs:
            try:
                u()
            except Exception:
                pass
        self._unsubs.clear()
        for cancel in self._timers.values():
            try:
                cancel()
            except Exception:
                pass
        self._timers.clear()

    @callback
    def register_platform(self, add_keys: Callable[[list[str]], None]) -> None:
        self._add_entities = add_keys
        self._push_new_entities()

    @callback
    def _push_new_entities(self) -> None:
        if not self._add_entities:
            return
        new = sorted(k for k in self.tracked_keys() if k not in self._entity_keys and k in self.items)
        if new:
            self._entity_keys.update(new)
            self._add_entities(new)

    # ---------------- discovery / sync ----------------

    async def async_sync(self, *, force: bool = False) -> dict[str, Any]:
        """Re-read panels and their I/O. Safe to call any time; never raises.
        `force` runs it with the feature off (integration-removal cleanup)."""
        if not self.enabled and not force:
            return {"enabled": False}
        async with self._lock:
            summary: dict[str, Any] = {"added": [], "removed": [], "failed_panels": []}
            try:
                panels = await fetch_panels(self.hass, self.entry_id)
            except Exception as e:
                _LOGGER.debug("[%s] I/O sync: panel list failed: %s", self.entry_id, e)
                return {"error": str(e)}
            try:
                doors = await api.get_all_doors(self.hass, self.entry_id)
            except Exception:
                doors = []

            new_items: dict[str, dict] = {}
            seen_ok_panels: set[int] = set()
            new_panels: dict[int, dict] = {}
            for p in panels:
                try:
                    pid = int(p.get("Id"))
                except (TypeError, ValueError):
                    continue
                new_panels[pid] = {
                    "name": str(p.get("Name") or f"Panel {pid}").strip(),
                    "mac": str(p.get("PanelMacAddress") or "").strip(),
                    "model": str(p.get("PanelModel") or ""),
                }
                try:
                    inputs, relays = await fetch_panel_io(self.hass, self.entry_id, pid)
                except Exception as e:
                    summary["failed_panels"].append(pid)
                    _LOGGER.debug("[%s] I/O sync: panel %s I/O fetch failed: %s", self.entry_id, pid, e)
                    continue
                seen_ok_panels.add(pid)
                for kind, rows, usages, ukey in (
                    (KIND_IN, inputs, IO_INPUT_USAGES, "InputUsage"),
                    (KIND_OUT, relays, IO_OUTPUT_USAGES, "RelayUsage"),
                ):
                    for r in rows:
                        if str(r.get(ukey) or "") not in usages:
                            continue
                        try:
                            rid, idx = int(r["Id"]), int(r["IndexOnPanel"])
                        except (KeyError, TypeError, ValueError):
                            continue
                        key = io_key(kind, rid)
                        new_items[key] = {
                            "key": key, "kind": kind, "id": rid, "index": idx,
                            "name": str(r.get("Name") or key).strip(),
                            "function": str(r.get(ukey)),
                            "panel_id": pid,
                            "door_index": r.get("DoorIndex"),
                            "tz_id": r.get("TimeZoneId"),
                            "has_tz_field": "TimeZoneId" in r,
                            "inverted": bool(r.get("IsInverted")) if kind == KIND_IN else None,
                            "normally_closed": bool(r.get("IsNormallyClosed")) if kind == KIND_OUT else None,
                        }

            # Panels whose I/O couldn't be read keep their previous items.
            for key, it in self.items.items():
                if it["panel_id"] not in seen_ok_panels and key not in new_items:
                    new_items[key] = it

            # Removal bookkeeping: only for panels read successfully.
            tracked_before = self.tracked_keys() | set(self._entity_keys)
            for key in tracked_before:
                if key in new_items:
                    self._missing.pop(key, None)
                    continue
                old = self.items.get(key)
                pid = old["panel_id"] if old else None
                if pid is not None and pid not in seen_ok_panels and pid in new_panels:
                    continue  # panel unreadable this round: no verdict
                self._missing[key] = self._missing.get(key, 0) + 1
                if old:
                    new_items[key] = old  # keep showing it until removal is confirmed
                if self._missing[key] >= REMOVE_AFTER_CHECKS:
                    summary["removed"].append(key)

            # Auto-add named I/O the user hasn't decided on: newly enabled
            # ones, and existing ones that got a name in Hartmann since.
            decided = set(self._data.get("decided") or [])
            first_run = not decided and self.entry.options.get(KEY_IO_SELECTED) is None
            auto = set(self._data.get("auto_added") or [])
            chosen = set(self.entry.options.get(KEY_IO_SELECTED) or [])
            for key, it in new_items.items():
                if key in decided or key in auto or key in chosen or key in self._missing:
                    continue
                if (first_run or self.auto_add) and is_named(it["name"]):
                    auto.add(key)
                    summary["added"].append(key)
            self._data["auto_added"] = sorted(auto)

            self.items = new_items
            self.panels = new_panels
            self.doors = {}
            for d in doors or []:
                try:
                    self.doors[(int(d["ParentPanelId"]), int(d["IndexOnPanel"]))] = {
                        "id": int(d["Id"]), "name": str(d.get("Name") or ""),
                    }
                except (KeyError, TypeError, ValueError):
                    continue
            self._rebuild_index()
            await self._refresh_time_zones()

            for key in summary["removed"]:
                await self._remove_entity(key)
            await self._async_save()
            self.synced = True

            self.async_purge_entities()
            self._push_new_entities()
            await self._ensure_ws_subscription()
            async_dispatcher_send(self.hass, f"{SIGNAL_IO_UPDATED}_{self.entry_id}")
            if summary["added"] or summary["removed"]:
                _LOGGER.info("[%s] Panel I/O sync: added=%s removed=%s",
                             self.entry_id, summary["added"], summary["removed"])
            return summary

    @callback
    def _rebuild_index(self) -> None:
        idx: dict[tuple[str, str, int], str] = {}
        for key, it in self.items.items():
            mac = (self.panels.get(it["panel_id"]) or {}).get("mac")
            if mac:
                idx[(mac, it["kind"], it["index"])] = key
        self._index = idx

    async def _refresh_time_zones(self) -> None:
        """Cache the schedules used by tracked inputs (for `allowed`) and the
        names of every schedule a tracked I/O points at."""
        wanted: set[tuple[str, int]] = set()
        for key in self.tracked_keys():
            it = self.items.get(key)
            if it and it.get("tz_id"):
                wanted.add((it["kind"], int(it["tz_id"])))
        cache: dict[tuple[str, int], dict] = {}
        for kind, tz in wanted:
            try:
                data = await fetch_time_zone(self.hass, self.entry_id, kind, tz)
                if data:
                    cache[(kind, tz)] = data
            except Exception as e:
                if (kind, tz) in self._tz_cache:
                    cache[(kind, tz)] = self._tz_cache[(kind, tz)]
                _LOGGER.debug("[%s] Time zone %s/%s fetch failed: %s", self.entry_id, kind, tz, e)
        self._tz_cache = cache

    async def _remove_entity(self, key: str) -> None:
        reg = er.async_get(self.hass)
        it = self.items.get(key) or {}
        uid = self.unique_id(key)
        ent_id = reg.async_get_entity_id("binary_sensor", DOMAIN, uid)
        if ent_id:
            reg.async_remove(ent_id)
            _LOGGER.info("[%s] Removed I/O entity %s (%s): no longer an Aux I/O in Hartmann",
                         self.entry_id, ent_id, it.get("name"))
        self._entity_keys.discard(key)
        self._missing.pop(key, None)
        self.items.pop(key, None)
        auto = set(self._data.get("auto_added") or [])
        auto.discard(key)
        self._data["auto_added"] = sorted(auto)
        decided = set(self._data.get("decided") or [])
        decided.discard(key)  # if it comes back as Aux it counts as new again
        self._data["decided"] = sorted(decided)
        self._data["overrides"].pop(key, None)
        cancel = self._timers.pop(key, None)
        if cancel:
            cancel()

    @callback
    def async_purge_entities(self, *, remove_all: bool = False) -> list[str]:
        """Remove registry entries (and emptied panel devices) for I/O that are
        no longer selected — or all of them when the feature is off."""
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        keep = set() if remove_all else self.selected_keys()
        removed, devices = [], set()
        for ent in er.async_entries_for_config_entry(ent_reg, self.entry_id):
            m = _UNIQUE_RE.search(ent.unique_id or "")
            if not m or ent.platform != DOMAIN:
                continue
            key = io_key(m.group(1), int(m.group(2)))
            if key in keep:
                continue
            if ent.device_id:
                devices.add(ent.device_id)
            ent_reg.async_remove(ent.entity_id)
            self._entity_keys.discard(key)
            removed.append(ent.entity_id)
        for dev_id in devices:
            if not er.async_entries_for_device(ent_reg, dev_id, include_disabled_entities=True):
                dev = dev_reg.async_get(dev_id)
                if dev and any(i[1].startswith("panel:") for i in dev.identifiers):
                    dev_reg.async_update_device(dev_id, remove_config_entry_id=self.entry_id)
        if removed:
            _LOGGER.info("[%s] Removed panel I/O entities no longer selected: %s", self.entry_id, removed)
        return removed

    async def _ensure_ws_subscription(self) -> None:
        hub = (self.hass.data.get(DOMAIN, {}).get(self.entry_id) or {}).get("hub")
        if hub is None:
            return
        macs = sorted({(self.panels.get(self.items[k]["panel_id"]) or {}).get("mac")
                       for k in self.tracked_keys() if k in self.items} - {None, ""})
        try:
            await hub.async_ensure_subscribed(macs)
        except Exception as e:
            _LOGGER.debug("[%s] I/O websocket subscribe failed: %s", self.entry_id, e)

    def subscription_macs(self) -> set[str]:
        if not self.enabled:
            return set()
        return {(self.panels.get(self.items[k]["panel_id"]) or {}).get("mac")
                for k in self.tracked_keys() if k in self.items} - {None, ""}

    # ---------------- identity helpers ----------------

    def unique_id(self, key: str) -> str:
        kind, rid = parse_key(key)
        host = self.hass.data[DOMAIN][self.entry_id]["host"]
        return f"{DOMAIN}_{host}_io_{kind}_{rid}|{self.entry_id}"

    def panel_identifier(self, panel_id: int) -> str:
        host = self.hass.data[DOMAIN][self.entry_id]["host"]
        return f"panel:{host}:{int(panel_id)}|{self.entry_id}"

    def associated_door(self, key: str) -> tuple[Optional[str], Optional[str]]:
        it = self.items.get(key)
        if not it or it.get("door_index") is None:
            return None, None
        try:
            door = self.doors.get((int(it["panel_id"]), int(it["door_index"])))
        except (TypeError, ValueError):
            door = None
        if not door:
            return None, None
        host = self.hass.data[DOMAIN][self.entry_id]["host"]
        uid = f"{DOMAIN}_{host}_door_{door['id']}_contact|{self.entry_id}"
        ent = er.async_get(self.hass).async_get_entity_id("binary_sensor", DOMAIN, uid)
        return door["name"], ent

    def panel_online(self, key: str) -> bool:
        it = self.items.get(key)
        if not it:
            return False
        p = self.panels.get(it["panel_id"]) or {}
        if it["panel_id"] in self.offline_panel_ids:
            return False
        return p.get("mac") not in self.offline_macs

    # ---------------- live state ----------------

    @callback
    def _on_frame(self, msg: dict) -> None:
        """Websocket status frame or I/O notification (from ws.py)."""
        key: Optional[str] = None
        value: Any = None
        if msg.get("source") == "status":
            key = self._index.get((msg.get("mac"), msg.get("kind"), msg.get("index")))
            value = msg.get("value")
        elif msg.get("source") == "notification":
            kind = KIND_OUT if msg.get("source_type") == "Output" else KIND_IN
            try:
                key = io_key(kind, int(msg.get("source_id")))
            except (TypeError, ValueError):
                return
            sv = str(msg.get("state") or "").strip().upper()
            if sv in ("ON", "OFF"):
                value = 1 if sv == "ON" else 0
            else:
                _LOGGER.debug("[%s] I/O notification %s: %s", self.entry_id, key, msg)
                return
        if not key or key not in self.items:
            return
        try:
            value = int(value)
        except (TypeError, ValueError):
            return
        if self.live.get(key) != value:
            self.live_ts[key] = dt_util.utcnow().isoformat(timespec="seconds")
        self.live[key] = value
        self._notify(key)

    @callback
    def _on_panel_state(self, msg: dict) -> None:
        state = str(msg.get("state") or "").upper()
        try:
            pid = int(msg.get("panel_id"))
        except (TypeError, ValueError):
            return
        if state.startswith("OFFLINE"):
            self.offline_panel_ids.add(pid)
        elif state.startswith("ONLINE") or state.startswith("STARTED"):
            self.offline_panel_ids.discard(pid)
        else:
            return
        self._notify_panel(pid)

    @callback
    def _on_panels_online(self, msg: dict) -> None:
        """PanelsOnline poll (every 60s, from the Panels Online sensor)."""
        before = {k: self.panel_online(k) for k in self._entity_keys}
        self.offline_macs = {str(m) for m in (msg.get("offline") or [])}
        online = {str(m) for m in (msg.get("online") or [])}
        for pid, p in self.panels.items():
            if p.get("mac") in online:
                self.offline_panel_ids.discard(pid)
        for key, was in before.items():
            if self.panel_online(key) != was:
                self._notify(key)

    @callback
    def _notify(self, key: str) -> None:
        async_dispatcher_send(self.hass, f"{SIGNAL_IO_STATE}_{self.entry_id}_{key}")

    @callback
    def _notify_panel(self, pid: int) -> None:
        for key, it in self.items.items():
            if it["panel_id"] == pid:
                self._notify(key)

    def is_on(self, key: str) -> Optional[bool]:
        it = self.items.get(key)
        raw = self.live.get(key)
        if it is None or raw is None:
            return None
        if it["kind"] == KIND_OUT:
            return raw != 0
        if INVERSION_CONVENTION == "preapplied":
            return bool(raw)
        return bool(raw) ^ bool(it.get("inverted"))

    def override(self, key: str) -> Optional[dict]:
        ov = (self._data.get("overrides") or {}).get(key)
        if not ov:
            return None
        ends = ov.get("ends_at")
        if ends:
            end = dt_util.parse_datetime(ends)
            if end is not None and end <= dt_util.utcnow():
                return None
        return ov

    def allowed(self, key: str) -> tuple[Optional[bool], str]:
        it = self.items.get(key)
        if not it or it["kind"] != KIND_IN:
            return None, "n/a"
        ov = self.override(key)
        if ov and ov.get("mode") in ("on", "off"):
            return ov["mode"] == "on", "ha_override"
        if key in self.odyssey_allowed:
            return self.odyssey_allowed[key], "hartmann"
        tz = it.get("tz_id")
        if not tz:
            return True, "no_schedule"
        data = self._tz_cache.get((KIND_IN, int(tz)))
        if not data:
            return None, "schedule"
        return _evaluate_spans(data.get("TimeSpans") or [], dt_util.now()), "schedule"

    def schedule_name(self, key: str) -> Optional[str]:
        it = self.items.get(key)
        if not it or not it.get("tz_id"):
            return None
        data = self._tz_cache.get((it["kind"], int(it["tz_id"])))
        return (data or {}).get("Name") or f"#{it['tz_id']}"

    @callback
    def _tick_allowed(self, _now=None) -> None:
        for key in list(self._entity_keys):
            it = self.items.get(key)
            if it and it["kind"] == KIND_IN and it.get("tz_id"):
                self._notify(key)

    async def _poll_input_status(self, _now=None) -> None:
        """Odyssey only: read the real allowed state of tracked inputs."""
        if self._odyssey_status is False:
            return
        keys = [k for k in self._entity_keys if k.startswith(KIND_IN + ":") and k in self.items]
        for key in keys:
            _, rid = parse_key(key)
            try:
                data = await _get(self.hass, self.entry_id, f"/api/Inputs/{rid}/Status")
            except Exception as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in (404, 405) and self._odyssey_status is None:
                    self._odyssey_status = False  # Protector.Net: no such endpoint
                    return
                continue
            allowed = _parse_allowed(data)
            if allowed is None:
                if self._odyssey_status is None:
                    _LOGGER.info(
                        "[%s] Input status format not recognised; `allowed` stays "
                        "calculated. Raw response: %s", self.entry_id, str(data)[:400],
                    )
                    self._odyssey_status = False
                return
            self._odyssey_status = True
            if self.odyssey_allowed.get(key) != allowed:
                self.odyssey_allowed[key] = allowed
                self._notify(key)

    # ---------------- overrides ----------------

    async def async_fresh_check(self, keys: list[str]) -> tuple[list[str], list[dict]]:
        """Re-read the affected panels and keep only keys that are still Aux."""
        ok, rejected = [], []
        by_panel: dict[int, list[str]] = {}
        for key in keys:
            it = self.items.get(key)
            if not it:
                rejected.append({"key": key, "error": "unknown I/O"})
                continue
            by_panel.setdefault(it["panel_id"], []).append(key)
        for pid, pkeys in by_panel.items():
            try:
                inputs, relays = await fetch_panel_io(self.hass, self.entry_id, pid)
            except Exception as e:
                rejected += [{"key": k, "error": f"could not verify I/O: {e}"} for k in pkeys]
                continue
            live_usage = {io_key(KIND_IN, int(r["Id"])): str(r.get("InputUsage") or "")
                          for r in inputs if "Id" in r}
            live_usage.update({io_key(KIND_OUT, int(r["Id"])): str(r.get("RelayUsage") or "")
                               for r in relays if "Id" in r})
            for k in pkeys:
                usage = live_usage.get(k, "")
                allowed = IO_INPUT_USAGES if k.startswith(KIND_IN) else IO_OUTPUT_USAGES
                if usage in allowed:
                    ok.append(k)
                else:
                    rejected.append({"key": k, "error": f"no longer an Aux I/O in Hartmann ({usage or 'missing'})"})
        return ok, rejected

    async def async_override(self, keys: list[str], mode: str, ends_at: Optional[datetime]) -> dict:
        async with self._cmd_lock:
            ok_keys, rejected = await self.async_fresh_check(keys)
            if mode == "toggle":
                bad = [k for k in ok_keys if k.startswith(KIND_IN)]
                rejected += [{"key": k, "error": "toggle is for outputs only"} for k in bad]
                ok_keys = [k for k in ok_keys if k not in bad]
            if not ok_keys:
                return {"success": False, "rejected": rejected}

            # Intent before command (same rule as doors).
            now = dt_util.utcnow()
            for key in ok_keys:
                target = mode
                if mode == "toggle":
                    cur = self.is_on(key)
                    target = None if cur is None else ("off" if cur else "on")
                self._data["overrides"][key] = {
                    "mode": target,
                    "since": now.isoformat(),
                    "ends_at": dt_util.as_utc(ends_at).isoformat() if ends_at else None,
                }
            await self._async_save()

            outs = [parse_key(k)[1] for k in ok_keys if k.startswith(KIND_OUT)]
            ins = [parse_key(k)[1] for k in ok_keys if k.startswith(KIND_IN)]
            sent_ok = True
            errors = []
            if outs:
                try:
                    await _send(self.hass, self.entry_id, "POST", "/api/PanelCommands/OverrideRelay",
                                {"OverrideType": OUTPUT_OVERRIDE[mode], "RelayIds": outs})
                except Exception as e:
                    sent_ok = False
                    errors.append(f"outputs: {e}")
            if ins:
                try:
                    await _send(self.hass, self.entry_id, "POST", "/api/PanelCommands/OverrideInput",
                                {"OverrideType": INPUT_OVERRIDE[mode], "InputIds": ins})
                except Exception as e:
                    sent_ok = False
                    errors.append(f"inputs: {e}")

            for key in ok_keys:
                self._schedule_timer(key)
                self._notify(key)
            out = {"success": sent_ok, "applied": ok_keys}
            if rejected:
                out["rejected"] = rejected
            if errors:
                out["error"] = "; ".join(errors)
            return out

    async def async_resume(self, keys: list[str], to: str = "schedule", *, verified: bool = False) -> dict:
        async with self._cmd_lock:
            if verified:
                ok_keys, rejected = list(keys), []
            else:
                ok_keys, rejected = await self.async_fresh_check(keys)
            if not ok_keys:
                return {"success": False, "rejected": rejected}
            for key in ok_keys:
                self._data["overrides"].pop(key, None)
                cancel = self._timers.pop(key, None)
                if cancel:
                    cancel()
            await self._async_save()
            outs = [parse_key(k)[1] for k in ok_keys if k.startswith(KIND_OUT)]
            ins = [parse_key(k)[1] for k in ok_keys if k.startswith(KIND_IN)]
            errors = []
            if outs:
                token = "ResumeLastState" if to == "last_state" else "ResumeLastSchedule"
                try:
                    await _send(self.hass, self.entry_id, "POST", "/api/PanelCommands/OverrideRelay",
                                {"OverrideType": token, "RelayIds": outs})
                except Exception as e:
                    errors.append(f"outputs: {e}")
            if ins:
                try:
                    await _send(self.hass, self.entry_id, "POST", "/api/PanelCommands/OverrideInput",
                                {"OverrideType": "Resume", "InputIds": ins})
                except Exception as e:
                    errors.append(f"inputs: {e}")
            for key in ok_keys:
                self.odyssey_allowed.pop(key, None)
                self._notify(key)
            out = {"success": not errors, "resumed": ok_keys}
            if rejected:
                out["rejected"] = rejected
            if errors:
                out["error"] = "; ".join(errors)
            return out

    # ---------------- timers ----------------

    @callback
    def _schedule_timer(self, key: str) -> None:
        cancel = self._timers.pop(key, None)
        if cancel:
            cancel()
        ov = (self._data.get("overrides") or {}).get(key) or {}
        ends = ov.get("ends_at")
        if not ends:
            return
        end = dt_util.parse_datetime(ends)
        if end is None:
            return
        delay = max(0.0, (end - dt_util.utcnow()).total_seconds())

        async def _fire(_now=None) -> None:
            self._timers.pop(key, None)
            await self._timer_end(key, ends)

        self._timers[key] = async_call_later(self.hass, delay, _fire)

    @callback
    def _resume_saved_timers(self) -> None:
        """After an HA restart: re-arm timers; ones that ended while HA was
        down fire immediately (late, but they still resume)."""
        for key in list((self._data.get("overrides") or {}).keys()):
            self._schedule_timer(key)

    async def _timer_end(self, key: str, ends_at: str) -> None:
        ov = (self._data.get("overrides") or {}).get(key)
        if not ov or ov.get("ends_at") != ends_at:
            return  # superseded by a newer override or a resume
        # Someone changed it in Hartmann meanwhile? Then leave their change alone.
        target = ov.get("mode")
        changed = False
        if key.startswith(KIND_OUT):
            cur = self.is_on(key)
            changed = cur is not None and target in ("on", "off") and cur != (target == "on")
        elif key in self.odyssey_allowed and target in ("on", "off"):
            changed = self.odyssey_allowed[key] != (target == "on")
        if changed:
            _LOGGER.info("[%s] %s was changed outside HA during its timed override; "
                         "not resuming", self.entry_id, key)
            self._data["overrides"].pop(key, None)
            await self._async_save()
            self._notify(key)
            return
        res = await self.async_resume([key], "schedule", verified=True)
        if not res.get("success"):
            _LOGGER.warning("[%s] Timed override end: resume of %s failed: %s",
                            self.entry_id, key, res.get("error"))

    # ---------------- restore after panel restart ----------------

    async def _on_panel_started(self, payload: dict | None = None) -> None:
        info = payload or {}
        try:
            pid = int(info.get("panel_id")) if info.get("panel_id") is not None else None
        except (TypeError, ValueError):
            pid = None
        await asyncio.sleep(RESTORE_SETTLE_SECONDS)
        todo: dict[str, list[str]] = {}
        for key, ov in list((self._data.get("overrides") or {}).items()):
            it = self.items.get(key)
            if not it or (pid is not None and it["panel_id"] != pid):
                continue
            if not self.override(key):
                continue  # expired; its timer resumes it
            mode = ov.get("mode")
            if mode not in ("on", "off"):
                continue
            if key.startswith(KIND_OUT):
                cur = self.is_on(key)
                if cur is not None and cur == (mode == "on"):
                    continue
            todo.setdefault(mode, []).append(key)
        for mode, keys in todo.items():
            outs = [parse_key(k)[1] for k in keys if k.startswith(KIND_OUT)]
            ins = [parse_key(k)[1] for k in keys if k.startswith(KIND_IN)]
            _LOGGER.info("[%s] Restoring I/O override %s on %s after panel restart",
                         self.entry_id, mode, keys)
            try:
                if outs:
                    await _send(self.hass, self.entry_id, "POST", "/api/PanelCommands/OverrideRelay",
                                {"OverrideType": OUTPUT_OVERRIDE[mode], "RelayIds": outs})
                if ins:
                    await _send(self.hass, self.entry_id, "POST", "/api/PanelCommands/OverrideInput",
                                {"OverrideType": INPUT_OVERRIDE[mode], "InputIds": ins})
            except Exception as e:
                _LOGGER.warning("[%s] I/O override restore failed: %s", self.entry_id, e)

    # ---------------- HA-managed I/O schedules ----------------

    def schedule_supported(self, key: str) -> bool:
        it = self.items.get(key)
        if not it or not it.get("has_tz_field"):
            return False
        model = (self.panels.get(it["panel_id"]) or {}).get("model", "")
        return io_write_endpoint(model) is not None

    async def _set_io_time_zone(self, key: str, tz_id: Optional[int]) -> bool:
        """Point one I/O at a schedule. Hartmann only offers a whole-panel I/O
        save, so: read the panel's I/O, change this one TimeZoneId, save, read
        back and verify nothing else moved. On a mismatch, put the original
        back and fail."""
        it = self.items.get(key)
        if not it:
            return False
        panel = self.panels.get(it["panel_id"]) or {}
        endpoint = io_write_endpoint(panel.get("model", ""))
        if not endpoint:
            return False
        pid = it["panel_id"]
        inputs, relays = await fetch_panel_io(self.hass, self.entry_id, pid)
        original = json.loads(json.dumps({"Relays": relays, "Inputs": inputs}))
        rows = inputs if it["kind"] == KIND_IN else relays
        target = next((r for r in rows if int(r.get("Id", -1)) == it["id"]), None)
        if target is None:
            return False
        target["TimeZoneId"] = int(tz_id) if tz_id else None
        await _send(self.hass, self.entry_id, "PUT", f"/api/Panels/{pid}/{endpoint}",
                    {"Relays": relays, "Inputs": inputs})
        v_inputs, v_relays = await fetch_panel_io(self.hass, self.entry_id, pid)
        expected = {"Relays": relays, "Inputs": inputs}
        problems = _diff_io(expected, {"Relays": v_relays, "Inputs": v_inputs})
        if problems:
            _LOGGER.error(
                "[%s] I/O schedule save on panel %s did not verify (%s); restoring the "
                "panel's previous I/O settings", self.entry_id, pid, problems[:5],
            )
            try:
                await _send(self.hass, self.entry_id, "PUT", f"/api/Panels/{pid}/{endpoint}", original)
            except Exception as e:
                _LOGGER.error("[%s] Restoring panel %s I/O settings failed: %s", self.entry_id, pid, e)
            return False
        it["tz_id"] = int(tz_id) if tz_id else None
        return True

    async def _create_tz(self, key: str, mode: str) -> Optional[dict]:
        it = self.items[key]
        kind = it["kind"]
        path = "InputTimeZones" if kind == KIND_IN else "OutputTimeZones"
        name = f"HA[{self.entry_id[:8]}] {it['name']}"[:60]
        desc = f"protector_net:{self.entry_id}:io:{key}"
        body = {
            "PartitionIds": [int(self.hass.data[DOMAIN][self.entry_id]["partition_id"])],
            "Name": name, "Description": desc,
            "TimeSpans": _full_week(kind, mode),
        }
        res = await _send(self.hass, self.entry_id, "POST", f"/api/{path}", body)
        tz_id = res.get("Id") if isinstance(res, dict) else None
        if not tz_id:
            await asyncio.sleep(0.5)
            for tz in await list_time_zones(self.hass, self.entry_id, kind):
                if str(tz.get("Name") or "") == name and str(tz.get("Description") or "") == desc:
                    tz_id = tz.get("Id")
                    break
        if not tz_id:
            return None
        return {"ha_tz_id": int(tz_id), "ha_tz_name": name}

    async def _delete_tz(self, kind: str, tz_id: int) -> bool:
        path = "InputTimeZones" if kind == KIND_IN else "OutputTimeZones"
        try:
            await _send(self.hass, self.entry_id, "DELETE", f"/api/{path}/{int(tz_id)}")
            return True
        except Exception as e:
            _LOGGER.warning("[%s] Could not delete HA %s %s: %s", self.entry_id, path, tz_id, e)
            return False

    async def async_reconcile_managed(self, desired_managed: list[str], desired_active: list[str]) -> dict:
        """Same lifecycle as managed doors: provision (create HA schedule),
        activate (point the I/O at it), deactivate, unprovision (delete)."""
        current = self.managed
        dm, da = set(desired_managed), set(desired_active) & set(desired_managed)
        summary: dict[str, Any] = {"provisioned": [], "activated": [], "deactivated": [],
                                   "unprovisioned": [], "failed": []}
        dirty = False
        async with self._cmd_lock:
            for key, info in list(current.items()):
                if info.get("active") and key not in da:
                    try:
                        ok = await self._set_io_time_zone(key, info.get("original_tz_id"))
                    except Exception as e:
                        ok = False
                        _LOGGER.error("[%s] Deactivate %s failed: %s", self.entry_id, key, e)
                    if ok:
                        info["active"] = False
                        summary["deactivated"].append(key)
                        dirty = True
                    else:
                        summary["failed"].append({"key": key, "op": "deactivate"})
            for key, info in list(current.items()):
                if key in dm or info.get("active"):
                    continue
                kind, _ = parse_key(key)
                await self._delete_tz(kind, int(info["ha_tz_id"]))
                current.pop(key)
                summary["unprovisioned"].append(key)
            for key in sorted(dm - set(current)):
                if not self.schedule_supported(key):
                    summary["failed"].append({"key": key, "op": "provision", "error": "not supported on this panel"})
                    continue
                it = self.items[key]
                if it["kind"] == KIND_OUT:
                    mode = "on" if self.is_on(key) else "off"
                else:
                    mode = "on"
                try:
                    made = await self._create_tz(key, mode)
                except Exception as e:
                    made = None
                    _LOGGER.error("[%s] Provision %s failed: %s", self.entry_id, key, e)
                if not made:
                    summary["failed"].append({"key": key, "op": "provision"})
                    continue
                current[key] = {**made, "original_tz_id": it.get("tz_id"),
                                "active": False, "current_mode": mode}
                summary["provisioned"].append(key)
            for key in sorted(da):
                info = current.get(key)
                if not info or info.get("active"):
                    continue
                try:
                    ok = await self._set_io_time_zone(key, info["ha_tz_id"])
                except Exception as e:
                    ok = False
                    _LOGGER.error("[%s] Activate %s failed: %s", self.entry_id, key, e)
                if ok:
                    info["active"] = True
                    summary["activated"].append(key)
                    dirty = True
                else:
                    summary["failed"].append({"key": key, "op": "activate"})
        if dirty:
            try:
                await api.request_update_panels(self.hass, self.entry_id)
            except Exception as e:
                _LOGGER.warning("[%s] Update Panels after I/O schedule change failed: %s", self.entry_id, e)
        summary["managed_io"] = current
        return summary

    async def async_set_schedule_mode(self, keys: list[str], mode: str) -> dict:
        managed = self.managed
        results, changed_active, any_change = [], False, False
        async with self._cmd_lock:
            for key in keys:
                info = managed.get(key)
                if not info:
                    results.append({"key": key, "success": False,
                                    "error": "not HA-managed (Configure → I/O Time Zones)"})
                    continue
                if info.get("current_mode") == mode:
                    results.append({"key": key, "success": True, "changed": False})
                    continue
                kind, _ = parse_key(key)
                path = "InputTimeZones" if kind == KIND_IN else "OutputTimeZones"
                try:
                    await _send(self.hass, self.entry_id, "PUT",
                                f"/api/{path}/{int(info['ha_tz_id'])}/TimeSpans",
                                {"Id": int(info["ha_tz_id"]), "TimeSpans": _full_week(kind, mode)})
                except Exception as e:
                    results.append({"key": key, "success": False, "error": str(e)})
                    continue
                info["current_mode"] = mode
                # Keep the cached schedule in step so `allowed` updates now.
                tz_key = (kind, int(info["ha_tz_id"]))
                self._tz_cache[tz_key] = {**(self._tz_cache.get(tz_key) or {}),
                                          "Name": info.get("ha_tz_name"),
                                          "TimeSpans": _full_week(kind, mode)}
                any_change = True
                changed_active |= bool(info.get("active"))
                results.append({"key": key, "success": True, "changed": True,
                                "active": bool(info.get("active"))})
        if any_change:
            opts = dict(self.entry.options)
            opts[KEY_MANAGED_IO] = managed
            self.hass.config_entries.async_update_entry(self.entry, options=opts)
        if changed_active:
            await api.request_update_panels(self.hass, self.entry_id)
        for key in keys:
            self._notify(key)
        return {"success": all(r.get("success") for r in results), "results": results}

    async def async_cleanup_managed(self) -> None:
        """Integration removal: put every I/O back and delete HA schedules."""
        for key, info in self.managed.items():
            kind, _ = parse_key(key)
            try:
                if info.get("active"):
                    if key not in self.items:
                        await self.async_sync(force=True)
                    await self._set_io_time_zone(key, info.get("original_tz_id"))
                await self._delete_tz(kind, int(info["ha_tz_id"]))
            except Exception as e:
                _LOGGER.warning("[%s] I/O schedule cleanup for %s: %s", self.entry_id, key, e)


# ============================================================================
# Pure helpers
# ============================================================================

def _full_week(kind: str, mode: str) -> list[dict]:
    token = ("Allowed" if mode == "on" else "NotAllowed") if kind == KIND_IN else ("On" if mode == "on" else "Off")
    days = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
    return [{"DayOfWeek": d, "StartTime": 0, "StopTime": 1439, "Mode": token} for d in days]


def _evaluate_spans(spans: list[dict], now: datetime) -> Optional[bool]:
    """Allowed/NotAllowed at `now` from an Input Time Zone's spans. None if no
    span covers this minute."""
    day = (now.weekday() + 1) % 7  # Python Mon=0 -> Hartmann Sun=0
    names = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]
    minute = now.hour * 60 + now.minute
    for s in spans:
        d = s.get("DayOfWeekVal")
        if d is None:
            try:
                d = names.index(str(s.get("DayOfWeek") or "").lower())
            except ValueError:
                continue
        if int(d) != day:
            continue
        start = s.get("StartMinFromMidnight", s.get("StartTime"))
        stop = s.get("StopMinFromMidnight", s.get("StopTime"))
        try:
            if not (int(start) <= minute <= int(stop)):
                continue
        except (TypeError, ValueError):
            continue
        state = str(s.get("TimeSpanState") or s.get("Mode") or "").replace(" ", "").lower()
        if state in ("allowed", "on"):
            return True
        if state in ("notallowed", "off"):
            return False
    return None


def _parse_allowed(data: Any) -> Optional[bool]:
    """Best-effort read of Odyssey's /api/Inputs/{id}/Status (its schema is
    undocumented). Returns None when no allowed-like field is present."""
    if isinstance(data, dict) and isinstance(data.get("Result"), dict):
        data = data["Result"]
    if not isinstance(data, dict):
        return None
    for k, v in data.items():
        lk = k.lower()
        if "allow" in lk:
            if isinstance(v, bool):
                return ("not" not in lk) == v
            sv = str(v).replace(" ", "").lower()
            if sv in ("allowed", "true", "1"):
                return True
            if sv in ("notallowed", "false", "0"):
                return False
        if isinstance(v, str) and v.replace(" ", "").lower() in ("allowed", "notallowed"):
            return v.replace(" ", "").lower() == "allowed"
    return None


def _diff_io(expected: dict, actual: dict) -> list[str]:
    """Compare a saved panel I/O config against what the server reads back.
    Only fields that came back in both are compared."""
    problems = []
    for group in ("Inputs", "Relays"):
        exp = {r.get("Id"): r for r in expected.get(group) or []}
        act = {r.get("Id"): r for r in actual.get(group) or []}
        if set(exp) != set(act):
            problems.append(f"{group}: row set changed")
            continue
        for rid, row in exp.items():
            got = act[rid]
            for field, val in row.items():
                if field in got and got[field] != val and not (val in (None, 0) and got[field] in (None, 0)):
                    problems.append(f"{group}[{rid}].{field}: {val!r} -> {got[field]!r}")
    return problems


# ============================================================================
# Entity
# ============================================================================

class IOSensor(BinarySensorEntity, RestoreEntity):
    """Read-only state of one Aux input or Aux output."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, mgr: IOManager, key: str) -> None:
        self._mgr = mgr
        self._key = key
        it = mgr.items[key]
        self._kind = it["kind"]
        self._attr_unique_id = mgr.unique_id(key)
        self._attr_name = it["name"]
        self._attr_icon = "mdi:import" if self._kind == KIND_IN else "mdi:export"
        self._restored: Optional[bool] = None

    @property
    def device_info(self):
        it = self._mgr.items.get(self._key) or {}
        p = self._mgr.panels.get(it.get("panel_id")) or {}
        cfg = self.hass.data[DOMAIN][self._mgr.entry_id]
        return {
            "identifiers": {(DOMAIN, self._mgr.panel_identifier(it.get("panel_id", 0)))},
            "manufacturer": "Yoel Goldstein/Vaayer LLC",
            "model": p.get("model") or "Protector.Net Panel",
            "name": p.get("name") or f"Panel {it.get('panel_id')}",
            "configuration_url": cfg.get("base_url"),
            **async_via_hub(self.hass, self._mgr.entry_id),
        }

    @property
    def available(self) -> bool:
        return self._key in self._mgr.items and self._mgr.panel_online(self._key)

    @property
    def is_on(self) -> Optional[bool]:
        val = self._mgr.is_on(self._key)
        return self._restored if val is None else val

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        m, k = self._mgr, self._key
        it = m.items.get(k) or {}
        p = m.panels.get(it.get("panel_id")) or {}
        door_name, door_entity = m.associated_door(k)
        ov = m.override(k)
        managed = m.managed.get(k) or {}
        attrs: dict[str, Any] = {
            "io_type": "input" if self._kind == KIND_IN else "output",
            "hartmann_id": it.get("id"),
            "panel": p.get("name"),
            "panel_mac": p.get("mac"),
            "index_on_panel": it.get("index"),
            "function": it.get("function"),
            "associated_door": door_name,
            "associated_door_entity": door_entity,
            "schedule": m.schedule_name(k),
            "ha_managed_schedule": bool(managed.get("active")),
            "ha_schedule_mode": managed.get("current_mode") if managed else None,
            "override": (ov or {}).get("mode"),
            "override_ends": (ov or {}).get("ends_at"),
            "last_changed": m.live_ts.get(k),
        }
        if self._kind == KIND_IN:
            allowed, source = m.allowed(k)
            attrs["allowed"] = allowed
            attrs["allowed_source"] = source
            attrs["inverted"] = it.get("inverted")
        else:
            attrs["normally_closed"] = it.get("normally_closed")
        return attrs

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last and last.state in ("on", "off"):
            self._restored = last.state == "on"
        self.async_on_remove(async_dispatcher_connect(
            self.hass, f"{SIGNAL_IO_STATE}_{self._mgr.entry_id}_{self._key}", self._refresh))
        self.async_on_remove(async_dispatcher_connect(
            self.hass, f"{SIGNAL_IO_UPDATED}_{self._mgr.entry_id}", self._on_updated))

    @callback
    def _refresh(self) -> None:
        self.async_write_ha_state()

    @callback
    def _on_updated(self) -> None:
        it = self._mgr.items.get(self._key)
        if it and it["name"] != self._attr_name:
            # Renamed in Hartmann: the entity name follows, the entity_id stays.
            self._attr_name = it["name"]
        self._update_device()
        self.async_write_ha_state()

    @callback
    def _update_device(self) -> None:
        if not self.device_entry:
            return
        it = self._mgr.items.get(self._key) or {}
        p = self._mgr.panels.get(it.get("panel_id")) or {}
        name = p.get("name")
        if name and not self.device_entry.name_by_user and self.device_entry.name != name:
            dr.async_get(self.hass).async_update_device(self.device_entry.id, name=name)


@callback
def async_get_manager(hass: HomeAssistant, entry_id: str) -> Optional[IOManager]:
    return (hass.data.get(DOMAIN, {}).get(entry_id) or {}).get(KEY_IO_MANAGER)


async def async_setup_platform_entities(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Called from binary_sensor.async_setup_entry."""
    mgr = async_get_manager(hass, entry.entry_id)
    if mgr is None:
        return
    if not mgr.enabled:
        mgr.async_purge_entities(remove_all=True)  # feature turned off
        return

    @callback
    def _add(keys: list[str]) -> None:
        async_add_entities([IOSensor(mgr, k) for k in keys if k in mgr.items])

    mgr.register_platform(_add)


# ============================================================================
# Services
# ============================================================================

SERVICE_OVERRIDE_IO = "override_io"
SERVICE_RESUME_IO = "resume_io"
SERVICE_SET_IO_SCHEDULE_MODE = "set_io_schedule_mode"

_ENTITIES = vol.Any(cv.string, vol.All(cv.ensure_list, [cv.string]))

OVERRIDE_IO_SCHEMA = vol.Schema({
    vol.Required("io_entity"): _ENTITIES,
    vol.Required("mode"): vol.In(["on", "off", "toggle"]),
    vol.Optional("until"): cv.string,
    vol.Optional("duration"): cv.positive_time_period,
    vol.Optional("stop_at"): cv.time,
    vol.Optional("stop_day", default="auto"): vol.In(["auto", "today", "tomorrow"]),
})
RESUME_IO_SCHEMA = vol.Schema({
    vol.Required("io_entity"): _ENTITIES,
    vol.Optional("resume_to", default="schedule"): vol.In(["schedule", "last_state"]),
})
SET_IO_SCHEDULE_MODE_SCHEMA = vol.Schema({
    vol.Required("io_entity"): _ENTITIES,
    vol.Required("mode"): vol.In(["on", "off"]),
})


def _resolve_io(hass: HomeAssistant, raw: Any) -> tuple[dict[str, list[str]], list[str]]:
    ids = [raw] if isinstance(raw, str) else list(raw or [])
    reg = er.async_get(hass)
    out: dict[str, list[str]] = {}
    invalid: list[str] = []
    for eid in ids:
        ent = reg.async_get(eid)
        m = _UNIQUE_RE.search(ent.unique_id) if ent and ent.platform == DOMAIN else None
        if not m:
            invalid.append(eid)
            continue
        key = io_key(m.group(1), int(m.group(2)))
        lst = out.setdefault(m.group(3), [])
        if key not in lst:
            lst.append(key)
    return out, invalid


def _label(mgr: IOManager, key: str) -> str:
    it = mgr.items.get(key) or {}
    p = mgr.panels.get(it.get("panel_id")) or {}
    return f"{p.get('name', '?')} · {it.get('name', key)}"


async def async_setup_services(hass: HomeAssistant) -> None:
    from .services import _resolve_relative_times

    async def _per_entry(call: ServiceCall, fn) -> dict[str, Any]:
        targets, invalid = _resolve_io(hass, call.data["io_entity"])
        results, ok = [], True
        for entry_id, keys in targets.items():
            mgr = async_get_manager(hass, entry_id)
            if mgr is None or not mgr.enabled:
                results.append({"entry_id": entry_id, "success": False, "error": "panel I/O not enabled"})
                ok = False
                continue
            if not mgr.synced:
                await mgr.async_sync()
            res = await fn(mgr, keys)
            ok &= bool(res.get("success"))
            for field in ("applied", "resumed"):
                if field in res:
                    res[field] = [_label(mgr, k) for k in res[field]]
            for r in res.get("rejected", []) + res.get("results", []):
                if "key" in r:
                    r["io"] = _label(mgr, r.pop("key"))
            results.append({"entry_id": entry_id, **res})
        out: dict[str, Any] = {"success": ok and bool(targets), "results": results}
        if invalid:
            out["invalid_entities"] = invalid
        return out

    async def handle_override(call: ServiceCall) -> dict[str, Any]:
        ends_at = None
        if call.data.get("until") or call.data.get("duration") or call.data.get("stop_at") is not None:
            end_data = {k: call.data[k] for k in ("until", "duration", "stop_at", "stop_day") if k in call.data}
            try:
                _start, ends_at = _resolve_relative_times(end_data, stop_key="until")
            except ValueError as e:
                return {"success": False, "error": f"Invalid end time: {e}"}
        mode = call.data["mode"]
        res = await _per_entry(call, lambda mgr, keys: mgr.async_override(keys, mode, ends_at))
        res["mode"] = mode
        res["until"] = ends_at.isoformat() if ends_at else None
        return res

    async def handle_resume(call: ServiceCall) -> dict[str, Any]:
        to = call.data.get("resume_to", "schedule")
        return await _per_entry(call, lambda mgr, keys: mgr.async_resume(keys, to))

    async def handle_schedule(call: ServiceCall) -> dict[str, Any]:
        mode = call.data["mode"]
        return await _per_entry(call, lambda mgr, keys: mgr.async_set_schedule_mode(keys, mode))

    for name, handler, schema in (
        (SERVICE_OVERRIDE_IO, handle_override, OVERRIDE_IO_SCHEMA),
        (SERVICE_RESUME_IO, handle_resume, RESUME_IO_SCHEMA),
        (SERVICE_SET_IO_SCHEDULE_MODE, handle_schedule, SET_IO_SCHEDULE_MODE_SCHEMA),
    ):
        hass.services.async_register(DOMAIN, name, handler, schema=schema,
                                     supports_response=SupportsResponse.OPTIONAL)


def async_unload_services(hass: HomeAssistant) -> None:
    for name in (SERVICE_OVERRIDE_IO, SERVICE_RESUME_IO, SERVICE_SET_IO_SCHEDULE_MODE):
        hass.services.async_remove(DOMAIN, name)
