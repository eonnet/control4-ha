"""Push-first Control4 transport with targeted REST synchronization."""

from __future__ import annotations

import asyncio
from bisect import bisect_right
from collections.abc import Awaitable, Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, replace
import logging
import time
from typing import Any

from pyControl4.websocket import C4Websocket

from .events import NormalizedEvent, normalize_rest_variables, normalize_websocket_event
from .proxies import REST_REFRESH_PROXIES, is_zigbee_climate_sensor
from .rest import DirectorRestClient


_LOGGER = logging.getLogger(__name__)
_ZIGBEE_CLIMATE_REFRESH_SECONDS = 60.0
_REST_STATE_READ_INTERVAL = 0.25
_REST_STATE_READ_CONCURRENCY = 4
EventCallback = Callable[[NormalizedEvent], Awaitable[None]]
ConnectionCallback = Callable[[bool], None]


@dataclass
class _DeviceSync:
    """A shared state read, which can be upgraded to a full room refresh."""

    full: bool
    task: asyncio.Task[bool] | None = None
    started: bool = False
    waiters: int = 0


class InventoryCache:
    def __init__(self, rest: DirectorRestClient) -> None:
        self.rest = rest
        self.items: dict[int, dict[str, Any]] = {}

    async def refresh(self) -> None:
        items = await self.rest.get_items()
        result: dict[int, dict[str, Any]] = {}
        for item in items:
            try:
                item_id = int(item["id"])
            except (KeyError, TypeError, ValueError):
                continue
            result[item_id] = item
        self.items = result

    def proxy(self, device_id: int) -> str | None:
        item = self.items.get(device_id)
        value = item.get("proxy") if item else None
        return value if isinstance(value, str) else None


class DeviceStateCache:
    """Merge partial updates and protect newer push fields from stale REST reads."""

    def __init__(self) -> None:
        self._states: dict[int, dict[str, Any]] = {}
        self._field_revisions: dict[tuple[int, str], int] = {}
        self._revision = 0

    @property
    def revision(self) -> int:
        return self._revision

    def snapshot(self, device_id: int) -> dict[str, Any]:
        return deepcopy(self._states.get(device_id, {}))

    def field_revision(self, device_id: int, key: str) -> int:
        """Return the revision of the last accepted update to one field."""
        return self._field_revisions.get((device_id, key), 0)

    def apply(
        self, event: NormalizedEvent, *, only_if_unchanged_since: int | None = None
    ) -> dict[str, Any]:
        if not event.authoritative:
            return {}
        accepted: dict[str, Any] = {}
        for key, value in event.changes.items():
            if (
                only_if_unchanged_since is not None
                and self.field_revision(event.device_id, key) > only_if_unchanged_since
            ):
                continue
            accepted[key] = value
        if accepted:
            self._revision += 1
            state = self._states.setdefault(event.device_id, {})
            state.update(accepted)
            for key in accepted:
                self._field_revisions[(event.device_id, key)] = self._revision
        return accepted


class EventDispatcher:
    def __init__(self) -> None:
        self._subscribers: set[EventCallback] = set()

    def subscribe(self, callback: EventCallback) -> Callable[[], None]:
        self._subscribers.add(callback)
        return lambda: self._subscribers.discard(callback)

    async def publish(self, event: NormalizedEvent) -> None:
        for callback in tuple(self._subscribers):
            try:
                await callback(event)
            except Exception as exc:
                # Callback exceptions must not break the Director subscription.
                _LOGGER.warning("event subscriber failed: %s", type(exc).__name__)


class Control4Transport:
    """Coordinate inventory, state, WebSocket delivery, and slow REST repair.

    The caller owns the REST client's aiohttp session and must call stop()
    before closing it. Only tracked item IDs are synchronized or subscribed.
    """

    def __init__(
        self,
        rest: DirectorRestClient,
        tracked_ids: Iterable[int],
        *,
        reconciliation_seconds: float | None = None,
        websocket_factory: Callable[..., C4Websocket] = C4Websocket,
    ) -> None:
        self.rest = rest
        # Room coordinators can attach their subscriptions after this
        # connection is ready on projects with no standalone devices.
        self.tracked_ids = set(int(item_id) for item_id in tracked_ids)
        if reconciliation_seconds is not None and reconciliation_seconds <= 0:
            raise ValueError("reconciliation_seconds must be positive")
        self.reconciliation_seconds = reconciliation_seconds
        self.websocket_factory = websocket_factory
        self.inventory = InventoryCache(rest)
        self.state = DeviceStateCache()
        self.events = EventDispatcher()
        self._connection_subscribers: set[ConnectionCallback] = set()
        self._reported_connected = False
        self._websocket: C4Websocket | None = None
        self._run_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._connect_event = asyncio.Event()
        self._disconnect_event = asyncio.Event()
        self._ready_event = asyncio.Event()
        self._connected = False
        self._ever_connected = False
        self._sync_lock = asyncio.Lock()
        self._read_slots = asyncio.Semaphore(_REST_STATE_READ_CONCURRENCY)
        self._read_rate_lock = asyncio.Lock()
        self._next_read_at = 0.0
        self._device_read_locks: dict[int, asyncio.Lock] = {}
        self._device_syncs: dict[int, _DeviceSync] = {}
        self._sync_tasks: set[asyncio.Task[bool]] = set()

    @property
    def connected(self) -> bool:
        return self._connected and self._socket_active()

    def subscribe_connection(self, callback: ConnectionCallback) -> Callable[[], None]:
        self._connection_subscribers.add(callback)
        return lambda: self._connection_subscribers.discard(callback)

    def _report_connection(self, connected: bool) -> None:
        if self._reported_connected == connected:
            return
        self._reported_connected = connected
        for callback in tuple(self._connection_subscribers):
            try:
                callback(connected)
            except Exception as exc:
                _LOGGER.warning("connection subscriber failed: %s", type(exc).__name__)

    def _socket_active(self) -> bool:
        if self._websocket is None:
            return False
        socket = getattr(self._websocket, "_sio", None)
        if not getattr(socket, "connected", False):
            return False
        handlers = getattr(socket, "namespace_handlers", {})
        return any(
            getattr(handler, "uri", None) == "/api/v1/items/datatoui"
            and getattr(handler, "connected", False)
            and bool(getattr(handler, "subscription_id", None))
            for handler in handlers.values()
        )

    async def start(self, *, ready_timeout: float = 30.0) -> None:
        if self._run_task is not None:
            raise RuntimeError("transport is already started")
        # Upstream Socket.IO debug logs can include JWT headers and raw events.
        for name in ("pyControl4.websocket", "socketio_v4", "engineio_v3"):
            logging.getLogger(name).setLevel(logging.CRITICAL)
        await self.inventory.refresh()
        unknown = self.tracked_ids - self.inventory.items.keys()
        if unknown:
            raise ValueError(f"tracked IDs are absent from REST inventory: {sorted(unknown)}")
        self._stop_event.clear()
        self._ready_event.clear()
        self._run_task = asyncio.create_task(self._run(), name="control4-transport")
        try:
            # Keep the connection timeout budget available on large projects
            # even when the initial snapshot is deliberately paced.
            await asyncio.wait_for(
                self._ready_event.wait(),
                timeout=ready_timeout + len(self.tracked_ids) * _REST_STATE_READ_INTERVAL,
            )
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        self._stop_event.set()
        if self._websocket is not None:
            try:
                await self._websocket.sio_disconnect()
            except Exception as exc:
                _LOGGER.warning("WebSocket disconnect failed: %s", type(exc).__name__)
        task = self._run_task
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        reads = tuple(self._sync_tasks)
        for read in reads:
            read.cancel()
        await asyncio.gather(*reads, return_exceptions=True)
        self._device_syncs.clear()
        self._device_read_locks.clear()
        self._run_task = None
        self._websocket = None
        self._connected = False
        self._ready_event.clear()
        self._report_connection(False)

    async def sync_all(self, *, reason: str = "reconciliation") -> None:
        """Read tracked REST variables without overwriting newer push fields."""
        del reason  # useful to callers; intentionally never logged with payloads
        await self._sync_devices(self.tracked_ids)

    async def _sync_devices(self, device_ids: Iterable[int]) -> None:
        async with self._sync_lock:
            remaining = iter(sorted(set(device_ids)))

            async def sync_worker() -> None:
                for device_id in remaining:
                    if self._stop_event.is_set():
                        return
                    if device_id in self.tracked_ids:
                        await self.sync_device(device_id)

            async with asyncio.TaskGroup() as group:
                for _ in range(_REST_STATE_READ_CONCURRENCY):
                    group.create_task(sync_worker())

    async def sync_device(self, device_id: int, *, fresh: bool = True) -> bool:
        """Refresh a tracked item and report whether the cache accepted any fields."""
        if device_id not in self.tracked_ids:
            raise ValueError("item is not tracked")
        return await self._request_sync(device_id, full=True, fresh=fresh)

    async def sync_room_source(self, room_id: int, *, fresh: bool = True) -> None:
        """Reconcile source, power, and volume binding from one room read.

        Volume and mute remain push-triggered while the binding is stable.
        When it changes, the same REST snapshot re-syncs those values so an
        off/on cycle cannot leave them stale after the binding is restored.
        """
        if room_id not in self.tracked_ids or self.inventory.proxy(room_id) != "roomdevice":
            raise ValueError("room is not tracked")
        await self._request_sync(room_id, full=False, fresh=fresh)

    async def _request_sync(self, device_id: int, *, full: bool, fresh: bool) -> bool:
        if self._stop_event.is_set() or device_id not in self.tracked_ids:
            return False
        pending = self._device_syncs.get(device_id)
        # A command or change notification arriving during a read needs a
        # subsequent snapshot. All requests waiting for that next read share it.
        if (
            pending is None
            or pending.task is None
            or pending.task.done()
            or (fresh and pending.started)
        ):
            pending = _DeviceSync(full=full)
            pending.task = asyncio.create_task(self._perform_sync(device_id, pending))
            self._device_syncs[device_id] = pending
            self._sync_tasks.add(pending.task)
            pending.task.add_done_callback(self._sync_tasks.discard)
        elif full:
            pending.full = True

        task = pending.task
        pending.waiters += 1
        try:
            return await asyncio.shield(task)
        finally:
            pending.waiters -= 1
            if not pending.waiters and not task.done():
                task.cancel()
                if self._device_syncs.get(device_id) is pending:
                    self._device_syncs.pop(device_id)

    async def _perform_sync(self, device_id: int, pending: _DeviceSync) -> bool:
        lock = self._device_read_locks.setdefault(device_id, asyncio.Lock())
        try:
            async with lock, self._read_slots:
                async with self._read_rate_lock:
                    while (remaining := self._next_read_at - time.perf_counter()) > 0:
                        await asyncio.sleep(remaining)
                    if self._stop_event.is_set() or device_id not in self.tracked_ids:
                        return False
                    pending.started = True
                    baseline = self.state.revision
                    self._next_read_at = time.perf_counter() + _REST_STATE_READ_INTERVAL
                try:
                    variables = await self.rest.get_variables(device_id)
                except Exception as exc:
                    _LOGGER.warning("REST state sync failed for %s: %s", device_id, type(exc).__name__)
                    return False
                if self._stop_event.is_set() or device_id not in self.tracked_ids:
                    return False
                event = normalize_rest_variables(
                    device_id,
                    self.inventory.proxy(device_id),
                    variables,
                    zigbee_climate=is_zigbee_climate_sensor(
                        self.inventory.items.get(device_id, {})
                    ),
                )
                if not pending.full:
                    event = replace(event, changes=self._room_source_changes(event))
                accepted = self.state.apply(event, only_if_unchanged_since=baseline)
        finally:
            if self._device_syncs.get(device_id) is pending:
                self._device_syncs.pop(device_id)

        if pending.full or accepted:
            await self.events.publish(
                replace(event, changes=accepted, authoritative=bool(accepted))
            )
        return bool(accepted)

    def _room_source_changes(self, snapshot: NormalizedEvent) -> dict[str, Any]:
        current = self.state.snapshot(snapshot.device_id)
        changes = {}
        for key in (
            "selected_source_id", "playing_audio_source_id", "is_on",
            "media_title", "media_artist", "media_album_name", "media_image_url",
        ):
            if key in snapshot.changes and snapshot.changes[key] != current.get(key):
                changes[key] = snapshot.changes[key]
        binding = snapshot.changes.get("volume_device_id")
        if type(binding) is int and binding != current.get("volume_device_id"):
            changes["volume_device_id"] = binding
            for key in ("volume_percent", "is_muted"):
                if key in snapshot.changes:
                    changes[key] = snapshot.changes[key]
        return changes

    async def track_device(self, device_id: int, *, sync: bool = True) -> None:
        """Start routing a newly bound inventory item without reconnecting.

        pyControl4 callback registration is local: Director sends the global
        datatoui stream, and this callback selects messages by iddevice.
        """
        if type(device_id) is not int or device_id not in self.inventory.items:
            raise ValueError("item is absent from REST inventory")
        if device_id in self.tracked_ids:
            return
        self.tracked_ids.add(device_id)
        if self._websocket is not None:
            self._websocket.add_item_callback(device_id, self._on_websocket_event)
        if sync:
            await self.sync_device(device_id)

    async def untrack_device(self, device_id: int) -> None:
        """Stop routing an item that was added only for temporary observation."""
        if type(device_id) is not int:
            raise ValueError("item ID must be an integer")
        if device_id not in self.tracked_ids:
            return
        self.tracked_ids.remove(device_id)
        if self._websocket is not None:
            self._websocket.remove_item_callback(
                device_id, self._on_websocket_event
            )

    async def _on_connect(self) -> None:
        self._connected = True
        self._connect_event.set()

    async def _on_disconnect(self) -> None:
        self._connected = False
        self._report_connection(False)
        self._disconnect_event.set()

    async def _on_websocket_event(self, routed_device_id: int, raw: Any) -> None:
        try:
            proxy = self.inventory.proxy(routed_device_id)
            event = normalize_websocket_event(raw, proxy)
            if event is None or event.device_id not in self.tracked_ids:
                return
            if event.device_id != routed_device_id:
                _LOGGER.warning("Control4 WebSocket event route mismatch; ignoring")
                return
            # Use push as a read trigger for drivers with REST-backed metrics.
            if event.event_type in {"OnDataToUI", "OnVariableChanged"} and (
                proxy in REST_REFRESH_PROXIES
                or is_zigbee_climate_sensor(self.inventory.items[routed_device_id])
            ):
                await self.sync_device(routed_device_id)
                return
            self.state.apply(event)
            await self.events.publish(event)
        except Exception as exc:
            # pyControl4 logs callback exception text, so never let one escape.
            _LOGGER.warning("WebSocket event processing failed: %s", type(exc).__name__)

    async def _run(self) -> None:
        delay = 1.0
        try:
            while not self._stop_event.is_set():
                self._connect_event.clear()
                self._disconnect_event.clear()
                try:
                    token = await self.rest.token_provider.get_token()
                    self._websocket = self.websocket_factory(
                        self.rest.host,
                        self.rest.session,
                        self._on_connect,
                        self._on_disconnect,
                    )
                    for device_id in tuple(self.tracked_ids):
                        self._websocket.add_item_callback(device_id, self._on_websocket_event)
                    await self._websocket.sio_connect(token.value)
                    if not self._connected:
                        await asyncio.wait_for(self._connect_event.wait(), timeout=20)
                    await self._wait_for_subscription()
                    await self.sync_all(reason="initial" if not self._ever_connected else "reconnect")
                    if not self.connected:
                        raise ConnectionError("Director disconnected during initial sync")
                    self._ever_connected = True
                    self._report_connection(True)
                    self._ready_event.set()
                    delay = 1.0
                    await self._watch_connection(token.expires_at)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _LOGGER.warning("Control4 connection failed: %s", type(exc).__name__)
                finally:
                    if self._websocket is not None:
                        try:
                            await self._websocket.sio_disconnect()
                        except Exception as exc:
                            _LOGGER.warning("WebSocket cleanup failed: %s", type(exc).__name__)
                        self._websocket = None
                    self._connected = False
                    self._report_connection(False)
                if not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
                    delay = min(delay * 2, 30.0)
        finally:
            self._connected = False
            self._report_connection(False)

    async def _reconcile_periodically(self, interval: float, *, zigbee_climate: bool) -> None:
        """Repair one device per slot, without replaying missed slots in a burst."""
        last_slot = time.monotonic()
        last_device_id: int | None = None
        while self.connected and not self._stop_event.is_set():
            device_ids = sorted(
                device_id for device_id in self.tracked_ids
                if is_zigbee_climate_sensor(self.inventory.items[device_id]) == zigbee_climate
            )
            if not device_ids:
                await asyncio.sleep(min(interval, 1.0))
                last_slot = time.monotonic()
                last_device_id = None
                continue
            spacing = interval / len(device_ids)
            index = (
                bisect_right(device_ids, last_device_id) % len(device_ids)
                if last_device_id is not None else 0
            )
            device_id = device_ids[index]
            await asyncio.sleep(max(0.0, last_slot + spacing - time.monotonic()))
            if not self.connected or self._stop_event.is_set():
                return
            last_slot = time.monotonic()
            last_device_id = device_id
            try:
                await self._request_sync(device_id, full=True, fresh=False)
            except Exception as exc:
                _LOGGER.warning("Control4 periodic state sync failed: %s", type(exc).__name__)

    async def _watch_connection(self, token_expires_at: float) -> None:
        refresh_at = token_expires_at - 300
        while not self._stop_event.is_set():
            # Some Zigbee climate drivers do not notify Navigator on changes.
            periodic = [asyncio.create_task(self._reconcile_periodically(
                _ZIGBEE_CLIMATE_REFRESH_SECONDS, zigbee_climate=True
            ))]
            if self.reconciliation_seconds is not None:
                periodic.append(asyncio.create_task(self._reconcile_periodically(
                    self.reconciliation_seconds, zigbee_climate=False
                )))
            try:
                while not self._stop_event.is_set():
                    now = time.monotonic()
                    if now >= refresh_at:
                        return
                    if not self._socket_active() and not self._disconnect_event.is_set():
                        self._report_connection(False)
                        return  # Rebuild if upstream omitted its disconnect callback.
                    try:
                        await asyncio.wait_for(
                            self._disconnect_event.wait(),
                            timeout=min(1.0, refresh_at - now),
                        )
                    except asyncio.TimeoutError:
                        continue
                    self._disconnect_event.clear()
                    break
            finally:
                for task in periodic:
                    task.cancel()
                await asyncio.gather(*periodic, return_exceptions=True)

            if self._stop_event.is_set():
                return
            if not self._connected:
                self._connect_event.clear()
                if not self._connected:
                    timeout = min(30.0, refresh_at - time.monotonic())
                    if timeout <= 0:
                        return
                    try:
                        await asyncio.wait_for(self._connect_event.wait(), timeout)
                    except asyncio.TimeoutError:
                        return
            await self._wait_for_subscription()
            await self.sync_all(reason="reconnect")
            if not self.connected:
                return
            self._report_connection(True)

    async def _wait_for_subscription(self, timeout: float = 15.0) -> None:
        """Wait for Director's subscription ID, not just Socket.IO connect.

        pyControl4 2.0.2 does not expose this readiness state publicly. Its
        registered namespace sets connected/subscription_id after the
        datatoui GET succeeds and startSubscription has been emitted.
        """
        if self._websocket is None:
            raise RuntimeError("WebSocket was not created")
        socket = getattr(self._websocket, "_sio", None)
        handlers = getattr(socket, "namespace_handlers", {})
        namespace = next(
            (
                handler
                for handler in handlers.values()
                if getattr(handler, "uri", None) == "/api/v1/items/datatoui"
            ),
            None,
        )
        if namespace is None:
            raise RuntimeError("pyControl4 datatoui namespace is unavailable")
        deadline = time.monotonic() + timeout
        while not self._stop_event.is_set():
            if getattr(namespace, "connected", False) and getattr(namespace, "subscription_id", None):
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("Director subscription did not become ready")
            await asyncio.sleep(0.05)
