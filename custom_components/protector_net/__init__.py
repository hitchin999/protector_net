# custom_components/protector_net/__init__.py

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.dispatcher import async_dispatcher_send, async_dispatcher_connect
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.debounce import Debouncer

from .const import (
    DOMAIN, UI_STATE, KEY_AUTO_ADD_NEW_DOORS,
    KEY_DOOR_CONTACT_MAP, KEY_INPUT_STATE_CACHE, KEY_LAST_DOOR_STATUS,
    KEY_DOOR_CONTACT_STATE_CACHE, KEY_DOOR_HELD_OPEN_THRESHOLDS,
    KEY_UPDATE_PANELS_DEBOUNCER, UPDATE_PANELS_DEBOUNCE_SECONDS,
    UPDATE_PANELS_PUSH_ATTEMPTS,
    SIGNAL_HUB_CONNECTED,
    SIGNAL_PANEL_STARTED,
    KEY_OVERRIDE_INTENT,
    KEY_IO_MANAGER,
    KEY_MANAGED_IO,
    IO_SYNC_MINUTES,
)
from .ws import SignalRClient
from . import api
from .compat import (
    async_ensure_hub_device,
    async_get_device_by_identifier,
)
from .override_intent import OverrideIntentStore
from .panel_io import IOManager
from .services import async_setup_services, async_unload_services

_LOGGER = logging.getLogger(DOMAIN)

# Cadence for the background partition/door name sync.
# Renames are an admin event, not a hot path — hourly is invisible load-wise
# and means HA never lags more than an hour behind a Hartmann rename.
NAME_SYNC_INTERVAL = timedelta(hours=1)

# Panel I/O + holiday-choices sync (renames, function changes, new I/O).
IO_SYNC_INTERVAL = timedelta(minutes=IO_SYNC_MINUTES)

# Delay before the one-time duplicate action plan cleanup, so the button
# platform has resolved the HA Door Log plan in use first.
PLAN_CLEANUP_DELAY = 90

# Platforms we expose
# (Old per-action buttons are going away except Pulse Unlock; new controls live in select/number/switch.)
PLATFORMS: list[str] = ["button", "sensor", "binary_sensor", "select", "number", "switch", "datetime"]


@callback
def _redispatch_cached_door_status(hass: HomeAssistant, entry_id: str) -> None:
    """Replay the last-seen door status for every cached door.

    ws.py caches every door frame in KEY_LAST_DOOR_STATUS as it arrives. This
    replays that cache onto the door-event dispatcher so entities that
    subscribed *after* the WS delivered its state burst — the post-setup case,
    and now also entities added by a reconnect-triggered self-heal backfill —
    are seeded with current state instead of sitting at Unknown until the next
    physical door transition. Reads-only and best-effort.
    """
    try:
        cache = (hass.data.get(DOMAIN, {})
                 .get(entry_id, {})
                 .get(KEY_LAST_DOOR_STATUS) or {})
        if not cache:
            return
        _LOGGER.debug(
            "[%s] Re-dispatching cached state for %d door(s)", entry_id, len(cache),
        )
        for door_id, status in cache.items():
            async_dispatcher_send(
                hass,
                f"{DOMAIN}_door_event_{entry_id}",
                {"door_id": int(door_id), "status": dict(status)},
            )
    except Exception as e:
        _LOGGER.debug("[%s] cached door-status re-dispatch skipped: %s", entry_id, e)


async def _sync_partition_title_only(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Fast pre-platforms sync: only updates the entry title from Hartmann's
    partition name. One API call, ~1-2s.

    This MUST run before async_forward_entry_setups because the partition
    name is parsed out of entry.title at platform-setup time to populate
    device_info on the hub device. Anything heavier than this single call
    has to wait until after platforms are set up — otherwise the WS client
    (which started in parallel) finishes its initial-state burst and
    dispatches state events with no entities yet listening, leaving every
    sensor at "Unknown" until the next physical transition.
    """
    from homeassistant.helpers import device_registry as dr

    entry_id = entry.entry_id
    cfg = hass.data[DOMAIN][entry_id]
    base_url = cfg.get("base_url", "")
    host = base_url.split("://", 1)[1] if "://" in base_url else base_url

    try:
        part_name = await api.get_partition_name(hass, entry_id)
        if not part_name:
            return
        new_title = f"{host} – {part_name}"
        if entry.title == new_title:
            return
        _LOGGER.info(
            "[%s] Partition renamed in Hartmann: %r → %r",
            entry_id, entry.title, new_title,
        )
        hass.config_entries.async_update_entry(entry, title=new_title)
        # Also patch hub device name on later loads (first load: device
        # doesn't exist yet — platforms create it with the right name).
        try:
            device_reg = dr.async_get(hass)
            hub_ident = (DOMAIN, cfg.get("hub_identifier") or f"hub:{host}|{entry_id}")
            hub_device = async_get_device_by_identifier(hass, hub_ident, entry_id)
            if hub_device and not hub_device.name_by_user:
                new_hub_name = f"Hub Status – {part_name}"
                if hub_device.name != new_hub_name:
                    device_reg.async_update_device(hub_device.id, name=new_hub_name)
        except Exception as e:
            _LOGGER.debug("[%s] Hub device name update skipped: %s", entry_id, e)
    except Exception as e:
        _LOGGER.debug("[%s] partition-name sync skipped: %s", entry_id, e)


async def _sync_names_from_hartmann(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    allow_state_changes: bool = True,
) -> None:
    """Pull current partition + door names from Hartmann and update HA to match.

    Runs on every integration load (deferred start). Best-effort — a failure
    here never blocks setup. Skips devices the user has manually renamed
    (`name_by_user`) so we don't clobber their preferences.

    Why this exists: partition / door names are captured at setup time, so
    renames done in Hartmann afterward never reach HA without this sync.

    The `allow_state_changes` flag controls whether auto-add runs. We pass
    False during initial deferred-start to avoid an options write triggering
    a reload that races with in-flight platform setup; the first hourly tick
    runs with the flag True instead.

    Note: the partition-title rename was extracted into _sync_partition_title_only
    so it can run synchronously before forward_entry_setups (entry.title feeds
    hub device_info). On the hourly tick we still call it here as a redundant
    safety net.
    """
    from homeassistant.helpers import device_registry as dr

    entry_id = entry.entry_id
    cfg = hass.data[DOMAIN][entry_id]
    base_url = cfg.get("base_url", "")
    host = base_url.split("://", 1)[1] if "://" in base_url else base_url

    # --- Partition title (redundant safety net; primary path is the
    #     pre-platform-setup _sync_partition_title_only call). -------------
    await _sync_partition_title_only(hass, entry)

    # --- Door names → device registry -------------------------------------
    # On the first integration load, no door devices exist yet — platforms
    # will create them shortly with the right name straight from the API,
    # so the name-sync loop is a no-op then. On later loads, we patch any drift.
    #
    # This block also handles auto-add: if the user opted into "auto-add new
    # doors" in Door Time Zones options, any doors here that aren't yet in
    # managed_doors get provisioned + activated automatically.
    try:
        doors = await api.get_all_doors(hass, entry_id)
        if not doors:
            return

        # Drop remembered override intent for doors that no longer exist in
        # Hartmann, so a deleted door can't leave a dangling "should be
        # overridden" entry behind.
        intent = (hass.data.get(DOMAIN, {}).get(entry_id, {}) or {}).get(KEY_OVERRIDE_INTENT)
        if intent is not None:
            try:
                await intent.async_prune({int(d["Id"]) for d in doors if "Id" in d})
            except Exception as e:
                _LOGGER.debug("[%s] Override intent prune skipped: %s", entry_id, e)

        device_reg = dr.async_get(hass)
        host_key = cfg.get("host") or host
        renamed = 0

        for d in doors:
            door_id = d.get("Id")
            new_name = d.get("Name")
            if not door_id or not new_name:
                continue

            ident = (DOMAIN, f"door:{host_key}:{door_id}|{entry_id}")
            device = async_get_device_by_identifier(hass, ident, entry_id)
            if device is None:
                continue  # not yet created — first run

            # Don't clobber a name the user explicitly set in HA's UI.
            if device.name_by_user:
                continue

            if device.name != new_name:
                _LOGGER.info(
                    "[%s] Door %s renamed in Hartmann: %r → %r",
                    entry_id, door_id, device.name, new_name,
                )
                device_reg.async_update_device(device.id, name=new_name)
                renamed += 1

        if renamed:
            _LOGGER.debug("[%s] Door name sync updated %d device(s)", entry_id, renamed)

        # --- Auto-add new doors (opt-in) ----------------------------------
        # Compares the live Hartmann door list against the saved managed_doors
        # state. Anything present in Hartmann but not in managed_doors gets
        # provisioned + activated. Doors removed from Hartmann are intentionally
        # NOT touched here — that's a deletion event and deserves explicit
        # handling, not silent unprovisioning.
        #
        # Skipped during initial deferred-start (allow_state_changes=False) to
        # avoid the options write here triggering a reload that races with
        # forward_entry_setups. Runs normally on the hourly periodic sync.
        if allow_state_changes and entry.options.get(KEY_AUTO_ADD_NEW_DOORS, False):
            managed_now = entry.options.get("managed_doors") or {}
            current_managed_ids = {int(k) for k in managed_now.keys()}
            current_active_ids  = {int(k) for k, v in managed_now.items() if v.get("active")}

            live_door_ids: list[int] = []
            live_door_names: dict[int, str] = {}
            for d in doors:
                did = d.get("Id")
                if not did:
                    continue
                try:
                    did_int = int(did)
                except (TypeError, ValueError):
                    continue
                live_door_ids.append(did_int)
                live_door_names[did_int] = str(d.get("Name") or f"Door {did_int}")

            new_door_ids = [d for d in live_door_ids if d not in current_managed_ids]

            if new_door_ids:
                _LOGGER.info(
                    "[%s] Auto-add: %d new door(s) found in Hartmann: %s",
                    entry_id, len(new_door_ids),
                    [live_door_names[d] for d in new_door_ids],
                )

                # Desired state = existing managed/active PLUS the new doors,
                # both managed AND active (the auto-add toggle activates them).
                desired_managed = sorted(current_managed_ids | set(new_door_ids))
                desired_active  = sorted(current_active_ids  | set(new_door_ids))

                from . import managed_schedules
                summary = await managed_schedules.reconcile(
                    hass,
                    entry,
                    desired_managed_door_ids=desired_managed,
                    desired_active_door_ids=desired_active,
                    door_names=live_door_names,
                )
                _LOGGER.info(
                    "[%s] Auto-add reconcile: provisioned=%s activated=%s "
                    "deactivated=%s unprovisioned=%s failed=%s",
                    entry_id,
                    summary.get("provisioned"), summary.get("activated"),
                    summary.get("deactivated"), summary.get("unprovisioned"),
                    summary.get("failed"),
                )

                # Persist the new managed_doors map alongside existing options.
                new_options = dict(entry.options)
                new_options["managed_doors"] = summary.get("managed_doors", {})
                hass.config_entries.async_update_entry(entry, options=new_options)
    except Exception as e:
        _LOGGER.debug("[%s] door-name sync skipped: %s", entry_id, e)

    # --- Door contact map → hass.data ------------------------------------
    # Built fresh on every load and on every hourly sync. The binary_sensor
    # platform reads it on async_added_to_hass to know which (panel_mac,
    # input_idx) corresponds to its door, and ws.py reads it to route Input
    # status frames. A failure here is not fatal — door-contact entities
    # that can't find a mapping just stay Unknown.
    try:
        contact_map = await api.build_door_contact_map(hass, entry_id)
        hass.data[DOMAIN][entry_id][KEY_DOOR_CONTACT_MAP] = contact_map
        # Tell anyone listening (the binary_sensor platform) to re-evaluate.
        async_dispatcher_send(
            hass, f"{DOMAIN}_contact_map_updated_{entry_id}", contact_map,
        )
    except Exception as e:
        _LOGGER.debug("[%s] door-contact map refresh skipped: %s", entry_id, e)

    # --- Per-door held-open thresholds → hass.data -----------------------
    # Same cadence as the contact map: refreshed on load and on the hourly
    # sync. Used by ws.py to start a held-open timer when a door opens.
    # On Protector.Net this is the SOLE source of held-open detection (the
    # server never emits HELD_OPEN over SignalR); on Odyssey it's defensive
    # — the timer gets pre-empted by the real HELD_OPEN notification.
    # Failure here is not fatal: the timer just falls back to a default.
    try:
        thresholds = await api.build_door_held_open_thresholds(hass, entry_id)
        hass.data[DOMAIN][entry_id][KEY_DOOR_HELD_OPEN_THRESHOLDS] = thresholds
    except Exception as e:
        _LOGGER.debug("[%s] held-open thresholds refresh skipped: %s", entry_id, e)


async def _sync_io_and_holidays(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """15-minute sync: panel I/O discovery + holiday choices. Never raises."""
    mgr = (hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}).get(KEY_IO_MANAGER)
    if mgr is not None:
        try:
            await mgr.async_sync()
        except Exception as e:
            _LOGGER.debug("[%s] Panel I/O sync failed: %s", entry.entry_id, e)
    try:
        from . import holidays
        await holidays.refresh(hass, entry.entry_id)
    except Exception:
        pass  # holiday choices are optional; Get Holiday Options retries


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the integration (domain) once."""
    hass.data.setdefault(DOMAIN, {})
    
    # Register services (only once per domain)
    await async_setup_services(hass)

    # 0.2.9: panel I/O, duplicate-plan cleanup and holiday services.
    from . import panel_io, plan_cleanup, holidays
    await panel_io.async_setup_services(hass)
    await plan_cleanup.async_setup_services(hass)
    await holidays.setup(hass)
    
    _LOGGER.debug("async_setup for %s initialized", DOMAIN)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Register a single config entry WITHOUT blocking HA startup."""
    base_url: str = entry.data["base_url"]
    host = base_url.split("://", 1)[1]

    # Persist runtime config for this entry_id (no I/O here)
    data: dict[str, Any] = {
        "base_url": base_url,
        "username": entry.data["username"],
        "password": entry.data["password"],
        "session_cookie": entry.data["session_cookie"],
        "partition_id": entry.data["partition_id"],
        "host": host,
        "hub_identifier": f"hub:{host}|{entry.entry_id}",
        "verify_ssl": bool(entry.options.get("verify_ssl", False)),
        "override_minutes": entry.options.get(
            "override_minutes", entry.data.get("override_minutes")
        ),
        # New: shared, ephemeral per-door UI state used by select/number/switch
        UI_STATE: {},  # {door_id: {"type": str, "mode": str, "minutes": int}}
        # New: cached legend for DoorTimeZoneMode to sync Override Mode select from WS
        "tz_index_to_name": {},   # {int: "Card or Pin", ...} (normalized by us)
        "tz_name_to_index": {},   # {"card or pin": 3, ...}   (normalized key)
        # Door contact discovery: (panel_mac, input_idx) -> {door_id, panel_id, is_inverted, input_name}
        KEY_DOOR_CONTACT_MAP: {},
        # Latest raw `enabled` value seen on each contact-mapped input.
        # Lets a freshly-restored entity skip the "Unknown until next WS
        # transition" gap.
        KEY_INPUT_STATE_CACHE: {},
        # Latest open/closed/held-open state from DOOR_CONTACT_STATE
        # notifications. Some Hartmann panels never emit raw `Input` status
        # frames for the door contact and only report state via
        # notifications; this cache keeps that path's snapshot.
        #   {door_id: {"is_open": bool, "held_open": bool, "ts": str|None}}
        KEY_DOOR_CONTACT_STATE_CACHE: {},
        # Per-door held-open threshold (ms) read from /api/Doors
        # `AllowedHeldOpenTime`. Populated by build_door_held_open_thresholds
        # at deferred-start and on the hourly name-sync. Used by ws.py to
        # synthesize a HELD_OPEN dispatch on Protector.Net (which doesn't
        # emit one natively). Value is None for doors with
        # DisableHeldOpen=true — see KEY_DOOR_HELD_OPEN_THRESHOLDS docstring.
        KEY_DOOR_HELD_OPEN_THRESHOLDS: {},
        # Last-seen merged door status payload per door. Populated by ws.py
        # on every door frame, read by post-setup re-dispatch to defeat the
        # WS-burst-vs-entity-subscribe timing race.
        KEY_LAST_DOOR_STATUS: {},
        # Snapshot of options/data at load time. The update listener compares
        # against these to decide whether an entry update is a real change
        # (reload needed) or just a title rename (no reload — would cause a
        # race with in-flight platform setup).
        "_last_options_seen": dict(entry.options),
        "_last_data_seen": dict(entry.data),
    }
    hass.data[DOMAIN][entry.entry_id] = data

    # Coalesce PanelCommands/UpdateAll pushes. Multiple door mutations in
    # quick succession (the classic case: an automation locks a batch of
    # doors, then ~0.5s later locks one more door in a second service call)
    # used to each fire their own UpdateAll. The second could race the first
    # on the panel and be dropped, leaving that door on its old schedule with
    # no HA error and no panel log. The debouncer collapses a burst into a
    # single push that runs only after the quiet window — i.e. after every
    # DoorTimeZone write has committed. See api.request_update_panels().
    async def _push_panels_coalesced() -> None:
        for attempt in range(1, UPDATE_PANELS_PUSH_ATTEMPTS + 1):
            res = await api.update_panels(hass, entry.entry_id)
            if res.get("success"):
                return
            _LOGGER.warning(
                "[%s] Coalesced Update Panels attempt %d/%d failed: %s",
                entry.entry_id, attempt, UPDATE_PANELS_PUSH_ATTEMPTS,
                res.get("error"),
            )
            if attempt < UPDATE_PANELS_PUSH_ATTEMPTS:
                await asyncio.sleep(float(attempt))
        _LOGGER.error(
            "[%s] Coalesced Update Panels gave up after %d attempts; "
            "panels may be out of sync until the next push",
            entry.entry_id, UPDATE_PANELS_PUSH_ATTEMPTS,
        )

    data[KEY_UPDATE_PANELS_DEBOUNCER] = Debouncer(
        hass,
        _LOGGER,
        cooldown=UPDATE_PANELS_DEBOUNCE_SECONDS,
        immediate=False,
        function=_push_panels_coalesced,
    )

    # Make options changes trigger a reload
    # Per-door override intent: what SHOULD be overridden, so an override a
    # panel forgets on a cold start can be put back. Loaded before platforms
    # so the Restore Override switches can read their position immediately.
    intent = OverrideIntentStore(hass, entry)
    await intent.async_load()
    hass.data[DOMAIN][entry.entry_id][KEY_OVERRIDE_INTENT] = intent

    # Panel I/O (opt-in). Created always so its store is loaded; it does
    # nothing unless the feature is enabled in options.
    io_mgr = IOManager(hass, entry)
    await io_mgr.async_load()
    hass.data[DOMAIN][entry.entry_id][KEY_IO_MANAGER] = io_mgr

    async def _on_panel_started(payload: dict[str, Any] | None = None) -> None:
        info = payload or {}
        await intent.async_reconcile(
            reason=f"panel {info.get('panel_name') or '?'} {info.get('state') or 'restart'}"
        )

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"{SIGNAL_PANEL_STARTED}_{entry.entry_id}", _on_panel_started,
        )
    )

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    async def _deferred_start(_event=None) -> None:
        """Actually start hub + platforms after HA has started."""
        # Cache the DoorTimeZoneMode legend (best effort; we’ll retry later if needed)
        try:
            tz_map = await api.get_door_time_zone_states(hass, entry.entry_id)
            # Normalize names to user-friendly form & lowercase keys for reverse map
            name_by_idx: dict[int, str] = {}
            idx_by_name: dict[str, int] = {}
            for idx, item in tz_map.items():
                raw = str(item.get("name") or "")
                # Normalize common variants produced by servers (“CardOrPin”, “Card Or Pin”, etc.)
                nice = (
                    raw.replace("And", "and")
                       .replace("Or", "or")
                       .replace("Credential", "Credential")
                       .strip()
                )
                # Guard: ensure Unlock capitalization matches our UI
                if nice.lower() == "unlock":
                    nice = "Unlock"
                name_by_idx[int(idx)] = nice
                idx_by_name[nice.lower()] = int(idx)

            hass.data[DOMAIN][entry.entry_id]["tz_index_to_name"] = name_by_idx
            hass.data[DOMAIN][entry.entry_id]["tz_name_to_index"] = idx_by_name
            _LOGGER.debug("[%s] Loaded DoorTimeZoneMode legend: %s", entry.entry_id, name_by_idx)
        except Exception as e:
            _LOGGER.debug("[%s] Could not load DoorTimeZoneMode legend yet: %s", entry.entry_id, e)

        # Start SignalR hub (non-blocking)
        hub = SignalRClient(hass, entry.entry_id)
        hass.data[DOMAIN][entry.entry_id]["hub"] = hub
        hub.async_start()
        _LOGGER.debug("[%s] Hub started for %s", entry.entry_id, host)

        # Self-heal seeding: whenever the WS (re)connects, the door platforms
        # backfill any entities that couldn't be created during a setup-time
        # outage (they listen for the same signal). Give those a moment to be
        # added and subscribe, then replay cached door status so the freshly
        # added entities don't sit at Unknown.
        async def _reseed_on_reconnect(*_args) -> None:
            await asyncio.sleep(2)
            _redispatch_cached_door_status(hass, entry.entry_id)

        entry.async_on_unload(
            async_dispatcher_connect(
                hass, f"{SIGNAL_HUB_CONNECTED}_{entry.entry_id}", _reseed_on_reconnect,
            )
        )

        # Fast partition-title sync only (one API call). The hub device's
        # display name is read from entry.title at platform-setup time, so
        # this needs to happen before forward_entry_setups. Heavier work
        # (door renames, auto-add, contact map) is deferred to after
        # platforms are up so it doesn't delay entity creation past the
        # WS client's initial-state burst.
        await _sync_partition_title_only(hass, entry)

        # Register the hub device before any platform runs. Door devices link
        # to it by registry id (HA >= 2026.8 `via_device_id`), which requires
        # the hub to already exist — and platform setup order doesn't
        # guarantee a hub entity is added first.
        partition_name = (
            entry.title.split("–", 1)[1].strip()
            if entry.title and "–" in entry.title
            else str(entry.data.get("partition_id", "Unknown"))
        )
        hass.data[DOMAIN][entry.entry_id]["partition_name"] = partition_name
        hass.data[DOMAIN][entry.entry_id]["hub_device_id"] = async_ensure_hub_device(
            hass, entry, partition_name, base_url
        )

        io_mgr.async_start()

        # Now set up platforms (these return quickly; our platforms offload I/O)
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        _LOGGER.debug("[%s] Platforms set up: %s", entry.entry_id, ", ".join(PLATFORMS))

        # Heavy post-setup work — door-name sync, contact-map build, and
        # (on hourly ticks) auto-add. Plus a one-shot state re-dispatch that
        # defeats the WS-burst-vs-entity-subscribe timing race: the WS hub
        # caches every door frame in KEY_LAST_DOOR_STATUS as it arrives,
        # and once entities have had a moment to subscribe, we replay those
        # cached states so any entity that came up after the burst still
        # gets seeded. Without this, on Protector.Net (no Odyssey-style REST
        # snapshot fallback), missed-burst entities sit at "Unknown" until
        # someone physically operates the door.
        async def _post_setup_sync() -> None:
            # Give entities a moment to finish async_added_to_hass and
            # register their dispatcher subscriptions. 2s is generous —
            # forward_entry_setups returns once each platform's
            # async_setup_entry resolves, but entities' async_added_to_hass
            # runs as separate tasks scheduled by the platform.
            await asyncio.sleep(2)

            # Re-dispatch cached states. Reads-only — safe to run even if
            # the WS hasn't connected yet (cache will be empty, no-op).
            _redispatch_cached_door_status(hass, entry.entry_id)

            # Now do the actual heavy work: name sync + contact map build.
            await _sync_names_from_hartmann(hass, entry, allow_state_changes=False)

            # Panel I/O discovery and holiday choices.
            await _sync_io_and_holidays(hass, entry)

            # One-time cleanup of duplicate action plans (0.2.9).
            await asyncio.sleep(PLAN_CLEANUP_DELAY)
            from . import plan_cleanup
            await plan_cleanup.auto_run_once(hass, entry)

        hass.async_create_task(_post_setup_sync())

        async def _periodic_io_sync(_now) -> None:
            await _sync_io_and_holidays(hass, entry)

        entry.async_on_unload(
            async_track_time_interval(hass, _periodic_io_sync, IO_SYNC_INTERVAL)
        )

        # Schedule a recurring background sync so renames in Hartmann reach
        # HA without a manual reload. Cadence is intentionally low — names
        # change rarely, and the panels-online poller already runs every 60s,
        # so an hourly call is a rounding error on top of that.
        async def _periodic_name_sync(_now) -> None:
            await _sync_names_from_hartmann(hass, entry, allow_state_changes=True)

        cancel_sync = async_track_time_interval(
            hass, _periodic_name_sync, NAME_SYNC_INTERVAL
        )
        entry.async_on_unload(cancel_sync)

    # If HA already running (entry added later), start immediately; otherwise wait for STARTED.
    if hass.is_running:
        await _deferred_start()
    else:
        # async_listen_once auto-removes the listener when the event fires.
        # Calling unsub() after that point makes HA log a noisy "Unable to
        # remove unknown job listener" warning with a traceback (HA catches
        # the ValueError internally, so we can't swallow it from our side).
        # Track the fire ourselves and skip the unsub call entirely if the
        # listener has already auto-removed itself.
        listener_fired = {"v": False}

        async def _on_started(event) -> None:
            listener_fired["v"] = True
            await _deferred_start(event)

        unsub = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_started)

        @callback
        def _safe_unsub() -> None:
            if listener_fired["v"]:
                return  # already auto-removed by HA — nothing to do
            try:
                unsub()
            except (ValueError, KeyError):
                pass

        entry.async_on_unload(_safe_unsub)

    # Critical: return True right away so HA can finish booting
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a single config entry cleanly."""
    io_mgr = hass.data[DOMAIN].get(entry.entry_id, {}).get(KEY_IO_MANAGER)
    if io_mgr is not None:
        io_mgr.async_stop()

    # Stop the hub first (so WS closes immediately)
    hub: SignalRClient | None = hass.data[DOMAIN].get(entry.entry_id, {}).get("hub")
    if hub:
        await hub.async_stop()
        _LOGGER.debug("[%s] Hub stopped", entry.entry_id)

    # Cancel any pending coalesced Update Panels push so it can't fire after
    # the entry's runtime data has been torn down.
    debouncer = hass.data[DOMAIN].get(entry.entry_id, {}).get(KEY_UPDATE_PANELS_DEBOUNCER)
    if debouncer is not None:
        try:
            if hasattr(debouncer, "async_shutdown"):
                await debouncer.async_shutdown()
            else:  # older HA cores
                debouncer.async_cancel()
        except Exception as e:  # never block unload on cleanup
            _LOGGER.debug("[%s] Update Panels debouncer shutdown: %s", entry.entry_id, e)

    # Unload platforms
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        _LOGGER.debug("[%s] Entry data cleared", entry.entry_id)
        try:
            from . import holidays
            holidays.describe(hass)  # drop this entry's holiday group rows
        except Exception:
            pass
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Called when the integration is being deleted by the user.

    Cleans up Hartmann-side state created by the managed-schedules feature:
    repoints every Active door back to its original DoorTimeZoneId and
    deletes every HA-tagged DoorTimeZone. Best-effort — failures here only
    leave harmless orphans in Hartmann that the user can clean up manually.
    """
    # Drop this entry's stored override intent so a deleted-and-re-added
    # integration doesn't inherit stale "should be overridden" state.
    try:
        await OverrideIntentStore(hass, entry).async_remove()
    except Exception as e:
        _LOGGER.debug("[%s] Could not remove override intent store: %s", entry.entry_id, e)

    # We need the runtime cfg (base_url, partition_id, etc.) to make API
    # calls, which async_unload_entry just popped. Rebuild a minimal one
    # transient cfg for the cleanup pass.
    hass.data.setdefault(DOMAIN, {})
    if entry.entry_id not in hass.data[DOMAIN]:
        hass.data[DOMAIN][entry.entry_id] = {
            "base_url":       entry.data["base_url"],
            "username":       entry.data["username"],
            "password":       entry.data["password"],
            "session_cookie": entry.data["session_cookie"],
            "partition_id":   entry.data["partition_id"],
            "host":           entry.data["base_url"].split("://", 1)[-1],
        }
        transient = True
    else:
        transient = False

    try:
        from . import managed_schedules
        await managed_schedules.cleanup_all(hass, entry)
    except Exception as e:
        _LOGGER.warning("[%s] cleanup_all on remove failed: %s", entry.entry_id, e)

    # Panel I/O: put HA-managed I/O back on their original schedules, delete
    # the HA schedules, and drop the I/O store.
    try:
        io_mgr = IOManager(hass, entry)
        await io_mgr.async_load()
        if entry.options.get(KEY_MANAGED_IO):
            await io_mgr.async_cleanup_managed()
            await api.update_panels(hass, entry.entry_id)
        await io_mgr.async_remove_store()
        from . import plan_cleanup
        await plan_cleanup.async_remove_store(hass, entry.entry_id)
    except Exception as e:
        _LOGGER.warning("[%s] Panel I/O cleanup on remove failed: %s", entry.entry_id, e)
    finally:
        if transient:
            hass.data[DOMAIN].pop(entry.entry_id, None)


def _options_diff_is_runtime_only(old: dict, new: dict) -> bool:
    """Return True if the only differences between old and new options are
    runtime tracking fields that don't require a platform reload.

    Specifically, when set_door_schedule_mode updates the current_mode of
    HA-managed doors, it writes to entry.options to persist the value across
    restarts. That options write triggers our update listener, which would
    otherwise reload the entire entry — destroying and recreating every
    entity and briefly making them all 'unavailable'. None of the platforms
    actually care about the current_mode value, so we suppress the reload.

    Returns True ONLY if every difference is inside managed_doors and
    limited to current_mode keys. Any other change (door added/removed from
    managed set, override_minutes changed, plan_ids changed, etc.) returns
    False so the reload still happens.
    """
    if set(old.keys()) != set(new.keys()):
        return False  # a top-level key was added/removed
    for k in old:
        if old[k] == new[k]:
            continue
        if k not in ("managed_doors", KEY_MANAGED_IO):
            return False  # something other than managed_doors / managed_io changed
        # managed_doors changed: is the change limited to current_mode?
        old_md = old[k] or {}
        new_md = new[k] or {}
        if set(old_md.keys()) != set(new_md.keys()):
            return False  # door added/removed
        for door_id, old_entry in old_md.items():
            new_entry = new_md.get(door_id) or {}
            if old_entry == new_entry:
                continue
            old_keys = set((old_entry or {}).keys())
            new_keys = set(new_entry.keys())
            if old_keys != new_keys:
                return False
            # Compare every key except current_mode
            for fk in old_keys:
                if fk == "current_mode":
                    continue
                if (old_entry or {}).get(fk) != new_entry.get(fk):
                    return False
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload on real options/data changes; skip reloads on:
       - pure title updates (e.g. partition rename in Hartmann)
       - runtime-only options writes (e.g. managed_doors current_mode tracking
         after a set_door_schedule_mode call)

    Both of these used to trigger a full entry reload, which destroys and
    recreates every entity — making them all briefly 'unavailable' in the
    Activity log even though nothing about the entities themselves changed.

    This listener owns *every* reload for the entry, including the ones that
    follow a reconfigure/reauth flow. HA 2026.12 stops auto-reloading on behalf
    of an entry that has an update listener — the listener is expected to do it
    — so the config flow updates the entry and leaves the reload to us.
    """
    cfg = hass.data[DOMAIN].get(entry.entry_id, {})
    last_options = cfg.get("_last_options_seen") or {}
    new_options = dict(entry.options)
    last_data = cfg.get("_last_data_seen") or {}
    new_data = dict(entry.data)

    # Credentials / base_url changed (reconfigure or reauth). Always reload —
    # the API client and WS hub both capture these at setup time.
    if last_data != new_data:
        cfg["_last_data_seen"] = new_data
        cfg["_last_options_seen"] = new_options
        _LOGGER.debug("[%s] Entry data updated; reloading entry", entry.entry_id)
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return

    if last_options == new_options:
        _LOGGER.debug(
            "[%s] Entry update without options change (likely title rename) — skipping reload",
            entry.entry_id,
        )
        return

    if _options_diff_is_runtime_only(last_options, new_options):
        _LOGGER.debug(
            "[%s] Options change is runtime-only (managed_doors current_mode); skipping reload",
            entry.entry_id,
        )
        cfg["_last_options_seen"] = new_options
        return

    cfg["_last_options_seen"] = new_options
    _LOGGER.debug("[%s] Options updated; reloading entry", entry.entry_id)
    hass.config_entries.async_schedule_reload(entry.entry_id)

