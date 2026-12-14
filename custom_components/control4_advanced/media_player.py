"""Control4 room media controls and validated native browsing."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
import math
from typing import Any
from urllib.parse import quote, unquote

from homeassistant.components.media_player import (
    BrowseError,
    BrowseMedia,
    MediaClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    RepeatMode,
    SearchMedia,
    SearchMediaQuery,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import Control4Runtime
from .entity import Control4Entity
from .source_logos import SOURCE_LOGO_TYPE, source_logo_bytes, source_logo_key
from .transport.commands import UnsupportedCommand
from .transport.events import NormalizedEvent, normalize_rest_variables
from .transport.favorites import RoomTuneInCatalog, TuneInFavorite
from .transport.playlists import RoomTidalCatalog, TidalPlaylist
from .transport.rest import DirectorRestError
from .transport.tidal_browse import (
    MAX_TIDAL_BROWSE_DEPTH,
    TIDAL_BROWSE_LINK_SCREENS,
    TIDAL_BROWSE_TABS,
    TIDAL_BROWSE_TRACK_TYPE,
    TIDAL_SEARCH_FILTERS,
    TidalBrowseItem,
    TidalBrowser,
    valid_tidal_browse_id,
    valid_tidal_search,
)
from .transport.sources import RoomSource
from .transport.tidal_queue import RoomTidalQueue, tidal_queue_update


CONTROL4_ROOT_TYPE = "control4_root"
SOURCE_GROUP_TYPE = MediaType.APPS
SOURCE_TYPE = MediaType.APP
TIDAL_ROOT_TYPE = "control4_tidal"
TIDAL_ACCOUNT_TYPE = "control4_tidal_account"
TUNEIN_ROOT_TYPE = "control4_tunein"
TUNEIN_SOURCE_TYPE = "control4_tunein_source"
TIDAL_QUEUE_ITEM_TYPE = "control4_tidal_queue_item"
TIDAL_BROWSE_TYPE = "control4_tidal_browse"
MAX_TIDAL_BROWSE_TITLES = 2000
# play_media types for the queue item's other actions; the media ID is its entry ID.
TIDAL_QUEUE_ACTION_TYPES = {
    "control4_tidal_queue_remove": "RemoveFromQueue",
    "control4_tidal_track_radio": "TrackRadio",
    "control4_tidal_artist_radio": "ArtistRadio",
}
VOLUME_CONFIRMATION_TIMEOUT = 8.0
TIDAL_UP_NEXT_COUNT = 50


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    runtime: Control4Runtime = entry.runtime_data
    items = runtime.transport.inventory.items
    async_add_entities([
        Control4RoomMediaPlayer(runtime, items[room_id])
        for room_id in sorted(runtime.media_coordinators)
    ])


class Control4RoomMediaPlayer(Control4Entity, MediaPlayerEntity):
    """Expose only commands supported by this room's Director metadata."""

    # The up-next list changes every track; keep it out of the recorder.
    _unrecorded_attributes = frozenset({"control4_up_next"})

    def __init__(self, runtime: Control4Runtime, item: dict) -> None:
        super().__init__(runtime, item)
        self._remove_session = None
        self._pending_volume_level: float | None = None
        self._pending_volume_timer: asyncio.TimerHandle | None = None
        self._volume_request_id = 0
        self._pending_volume_muted: bool | None = None
        self._pending_mute_timer: asyncio.TimerHandle | None = None
        self._mute_request_id = 0
        self._volume_confirmation_task: asyncio.Task[None] | None = None
        self._remembered_media: dict[str, Any] | None = None
        self._tidal_queue = RoomTidalQueue()
        # One GetQueue per stretch of TIDAL playback without a track list.
        self._tidal_queue_requested = False
        self._tidal_queue_task: asyncio.Task[None] | None = None
        # Names of browsed albums and playlists, so a played one is shown by name.
        self._tidal_browse_titles: dict[str, str] = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.runtime.media_entity_ids[self.device_id] = self.entity_id
        coordinator = self.runtime.media_session_coordinator
        if coordinator is not None:
            self._remove_session = coordinator.subscribe(self._on_session_update)

    async def async_will_remove_from_hass(self) -> None:
        queue_task = self._tidal_queue_task
        self._tidal_queue_task = None
        if queue_task is not None:
            queue_task.cancel()
            await asyncio.gather(queue_task, return_exceptions=True)
        confirmation_task = self._volume_confirmation_task
        self._volume_confirmation_task = None
        if confirmation_task is not None:
            confirmation_task.cancel()
            await asyncio.gather(confirmation_task, return_exceptions=True)
        self._clear_pending_volume()
        self._clear_pending_mute()
        if self._remove_session is not None:
            self._remove_session()
            self._remove_session = None
        if self.runtime.media_entity_ids.get(self.device_id) == self.entity_id:
            self.runtime.media_entity_ids.pop(self.device_id, None)
        await super().async_will_remove_from_hass()

    def _on_session_update(self) -> None:
        self.async_write_ha_state()

    async def _on_event(self, event: NormalizedEvent) -> None:
        if (
            event.source == "websocket"
            and event.device_id in self._tidal_source_ids()
            and (update := tidal_queue_update(event.raw)) is not None
            and self.device_id in update.rooms
        ):
            self._tidal_queue = self._tidal_queue.apply(update, datetime.now(UTC))
            self.runtime.tidal_queues[self.device_id] = self._tidal_queue
            self.async_write_ha_state()
        if event.device_id == self.device_id and event.authoritative:
            if self._remembered_media is not None:
                selected_source_id = event.changes.get("selected_source_id")
                if (
                    event.changes.get("is_on") is False
                    or (
                        type(selected_source_id) is int
                        and selected_source_id
                        != self._remembered_media["source_device_id"]
                        and not self._is_digital_media_source_id(
                            selected_source_id
                        )
                        and not self._is_on_screen_source_id(selected_source_id)
                    )
                ):
                    self._remembered_media = None
            if self._pending_volume_level is not None:
                confirmed = event.changes.get("volume_percent")
                if (
                    type(confirmed) in (int, float)
                    and abs(confirmed / 100 - self._pending_volume_level) < 0.005
                ):
                    self._clear_pending_volume()
            if self._pending_volume_muted is not None:
                confirmed_mute = event.changes.get("is_muted")
                if (
                    isinstance(confirmed_mute, bool)
                    and confirmed_mute == self._pending_volume_muted
                ):
                    self._clear_pending_mute()
        await super()._on_event(event)
        self._request_missing_tidal_queue()

    def _request_missing_tidal_queue(self) -> None:
        """Ask for the track list when this room plays TIDAL without one.

        Director sends the list only when a queue loads or Navigator opens Now
        Playing, so after a restart a playing room has none; the reply arrives
        as an ordinary QueueChanged event.
        """
        source = self._display_source() if self._room_is_on() else None
        queue = self._active_tidal_queue()
        if source is None or queue is None or queue.current is not None:
            self._tidal_queue_requested = False
            return
        if self._tidal_queue_requested or self._tidal_queue_task is not None:
            return
        self._tidal_queue_requested = True
        self._tidal_queue_task = asyncio.create_task(
            self._async_request_tidal_queue(source.device_id)
        )

    async def _async_request_tidal_queue(self, source_id: int) -> None:
        try:
            await self.runtime.commands.tidal_get_queue(source_id, self.device_id)
        except Exception:
            # Feedback only: the list also arrives with the next queue load.
            pass
        finally:
            if self._tidal_queue_task is asyncio.current_task():
                self._tidal_queue_task = None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose stable room and allowlisted media IDs to the packaged card."""
        attributes: dict[str, Any] = {"control4_room_id": self.device_id}
        media = self._remembered_media
        if (
            media is None
            and self._room_is_on()
            and (selected := self._display_source()) is not None
        ):
            media = {
                "content_type": str(SOURCE_TYPE),
                "content_id": self._source_id(selected),
                "title": selected.label,
                "source_device_id": selected.device_id,
            }
        if media is not None:
            attributes.update({
                "control4_media_content_type": media["content_type"],
                "control4_media_content_id": media["content_id"],
                "control4_media_title": media["title"],
            })
        if (queue := self._active_tidal_queue()) is not None:
            if queue.shuffle is not None:
                attributes["control4_tidal_shuffle_active"] = queue.shuffle
            if queue.current is not None:
                attributes.update({
                    "control4_queue_position": queue.index + 1,
                    "control4_queue_length": len(queue.items),
                    # The playing song's entry, for its track/artist radio.
                    "control4_queue_entry_id": queue.current.entry_id,
                    # TIDAL's own track ID (the same as TIDAL's apps and API use).
                    "control4_tidal_track_id": queue.current.track_id,
                    "control4_up_next": [
                        {
                            "title": item.title,
                            "artist": item.artist,
                            "duration": item.duration,
                            "image": item.image_url,
                            "entry_id": item.entry_id,
                            "track_id": item.track_id,
                        }
                        for item in queue.up_next(TIDAL_UP_NEXT_COUNT)
                    ],
                })
        return attributes

    def _remember_media(
        self, media_type: MediaType | str, media_id: str, title: str,
        source_device_id: int,
    ) -> None:
        self._remembered_media = {
            "content_type": str(media_type),
            "content_id": media_id,
            "title": title,
            "source_device_id": source_device_id,
        }
        self.async_write_ha_state()

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        features = MediaPlayerEntityFeature(0)
        if self._volume_ready() and self.runtime.commands.supports_room_volume(self.device_id):
            features |= MediaPlayerEntityFeature.VOLUME_SET
        if self._volume_ready() and self.runtime.commands.supports_room_mute(self.device_id):
            features |= MediaPlayerEntityFeature.VOLUME_MUTE
        if self._room_is_on() and self.runtime.commands.supports_room_off(self.device_id):
            features |= MediaPlayerEntityFeature.TURN_OFF
        if self._room_is_on():
            for command, feature in (
                ("SKIP_REV", MediaPlayerEntityFeature.PREVIOUS_TRACK),
                ("PLAY", MediaPlayerEntityFeature.PLAY),
                ("PAUSE", MediaPlayerEntityFeature.PAUSE),
                ("STOP", MediaPlayerEntityFeature.STOP),
                ("SKIP_FWD", MediaPlayerEntityFeature.NEXT_TRACK),
            ):
                if self.runtime.commands.supports_room_transport(self.device_id, command):
                    features |= feature
        if self._grouping_ready():
            features |= MediaPlayerEntityFeature.GROUPING
        if self.shuffle is not None:
            features |= MediaPlayerEntityFeature.SHUFFLE_SET
        if self.repeat is not None:
            features |= MediaPlayerEntityFeature.REPEAT_SET
        if (
            self._playable_sources()
            or self._tidal_catalogs()
            or self._tunein_catalogs()
        ):
            features |= (
                MediaPlayerEntityFeature.BROWSE_MEDIA
                | MediaPlayerEntityFeature.PLAY_MEDIA
            )
        if self._tidal_browser() is not None and self._tidal_catalogs():
            features |= MediaPlayerEntityFeature.SEARCH_MEDIA
        return features

    def _browser_root_id(self) -> str:
        return f"control4_advanced:media:{self.device_id}"

    def _source_group_id(self, experience: str) -> str:
        return f"{self._browser_root_id()}:sources:{experience}"

    def _source_id(self, source: RoomSource) -> str:
        return (
            f"{self._browser_root_id()}:source:"
            f"{source.experience}:{source.device_id}"
        )

    def _logo_thumbnail(self, key: str) -> str:
        return self.get_browse_image_url(SOURCE_LOGO_TYPE, key)

    def _source_thumbnail(self, source: RoomSource) -> str:
        item = self.runtime.transport.inventory.items.get(source.device_id)
        return self._logo_thumbnail(
            source_logo_key(source.name, source.experience, item)
        )

    @staticmethod
    def _source_title(source: RoomSource) -> str:
        """Keep duplicate-name disambiguation without repeating the folder name."""
        return source.label.removeprefix(f"{source.experience.title()}: ")

    def _tidal_catalogs(self) -> tuple[RoomTidalCatalog, ...]:
        return self.runtime.tidal_catalogs.get(self.device_id, ())

    def _tidal_source_ids(self) -> set[int]:
        return {catalog.source_id for catalog in self._tidal_catalogs()}

    def _active_tidal_queue(self) -> RoomTidalQueue | None:
        """The TIDAL queue feedback, only while this room plays its TIDAL source."""
        # Rooms playing TIDAL usually select Control4's Digital Media route;
        # the display source resolves it to the source that is really playing.
        source = self._display_source() if self._room_is_on() else None
        if source is None or source.device_id not in self._tidal_source_ids():
            return None
        queue = self._tidal_queue
        if queue.current is None and queue.queue_id is not None and queue.index is not None:
            # A room joining a group hears only the index; the track list went
            # to the room that started the queue, which reports the same ID.
            # Borrow only the list (and the position while on the same track),
            # so this room keeps following its own index if that room leaves.
            shared = next(
                (
                    other
                    for room_id, other in self.runtime.tidal_queues.items()
                    if room_id != self.device_id
                    and other.queue_id == queue.queue_id
                    and queue.index < len(other.items)
                ),
                None,
            )
            if shared is not None:
                same_track = queue.position is None and shared.index == queue.index
                queue = replace(
                    queue,
                    items=shared.items,
                    position=shared.position if same_track else queue.position,
                    position_at=shared.position_at if same_track else queue.position_at,
                )
        return queue

    @property
    def media_duration(self) -> int | None:
        queue = self._active_tidal_queue()
        current = queue.current if queue is not None else None
        return current.duration if current is not None else None

    @property
    def media_position(self) -> float | None:
        """Estimated from the observed track start; Director reports no position."""
        queue = self._active_tidal_queue()
        duration = self.media_duration
        if queue is None or queue.position is None or duration is None:
            return None
        return min(queue.position, float(duration))

    @property
    def media_position_updated_at(self) -> datetime | None:
        queue = self._active_tidal_queue()
        if queue is None or self.media_position is None:
            return None
        return queue.position_at

    def _tidal_shuffle_ready(self) -> bool:
        # Configured and browsed playlists both start with SelectPlaylist.
        return any(
            self.runtime.commands.supports_tidal_shuffle(catalog.protocol_id)
            for catalog in self._tidal_catalogs()
        )

    @property
    def shuffle(self) -> bool | None:
        """The playing TIDAL queue's shuffle, else the room's choice for the next playlist."""
        queue = self._active_tidal_queue()
        if queue is not None and queue.shuffle is not None:
            return queue.shuffle
        if not self._tidal_shuffle_ready():
            return None
        return self.runtime.tidal_shuffle.get(self.device_id, False)

    async def async_set_shuffle(self, shuffle: bool) -> None:
        """Shuffle the playing TIDAL queue, and remember it for the next playlist."""
        if type(shuffle) is not bool:
            raise UnsupportedCommand("TIDAL shuffle must be true or false")
        queue = self._active_tidal_queue()
        source = self._display_source()
        live = queue is not None and queue.shuffle is not None and source is not None
        if not live and not self._tidal_shuffle_ready():
            raise UnsupportedCommand("TIDAL shuffle is not advertised for this room")
        if self._tidal_shuffle_ready():
            self.runtime.tidal_shuffle[self.device_id] = shuffle
        # ToggleShuffle flips; send it only when the playing queue must change.
        if live and shuffle != queue.shuffle:
            await self.runtime.commands.tidal_toggle_shuffle(source.device_id, self.device_id)
        self.async_write_ha_state()

    @property
    def repeat(self) -> RepeatMode | None:
        """TIDAL repeat for the room's queue, from the app's Repeat button."""
        queue = self._active_tidal_queue()
        if queue is None or queue.repeat is None:
            return None
        return RepeatMode.ALL if queue.repeat else RepeatMode.OFF

    async def async_set_repeat(self, repeat: RepeatMode) -> None:
        """Turn TIDAL repeat on or off; TIDAL offers no single-track repeat."""
        queue = self._active_tidal_queue()
        source = self._display_source()
        if queue is None or queue.repeat is None or source is None:
            raise UnsupportedCommand("TIDAL repeat is not available for this room")
        if repeat == RepeatMode.ONE:
            # TIDAL has no single-track repeat. HA's repeat button steps
            # off -> all -> one -> off, so treat "one" as the next step: off
            # while repeat is on, on while it is off.
            repeat = RepeatMode.OFF if queue.repeat else RepeatMode.ALL
        elif repeat not in (RepeatMode.OFF, RepeatMode.ALL):
            raise HomeAssistantError("TIDAL repeat is only on or off")
        # ToggleRepeat flips; send it only when the state must change.
        if (repeat == RepeatMode.ALL) != queue.repeat:
            await self.runtime.commands.tidal_toggle_repeat(source.device_id, self.device_id)

    def _tidal_root_id(self) -> str:
        return f"control4_advanced:tidal:{self.device_id}"

    def _tidal_account_id(self, catalog: RoomTidalCatalog) -> str:
        return f"{self._tidal_root_id()}:account:{catalog.source_id}"

    def _tidal_playlist_id(
        self, catalog: RoomTidalCatalog, playlist: TidalPlaylist
    ) -> str:
        return (
            f"{self._tidal_root_id()}:playlist:"
            f"{catalog.source_id}:{playlist.playlist_id}"
        )

    def _tidal_browser(self) -> TidalBrowser | None:
        return getattr(self.runtime, "tidal_browser", None)

    def _tidal_browse_id(
        self, catalog: RoomTidalCatalog, tab: str, depth: int,
        item_type: str = "", item_id: str = "",
    ) -> str:
        return (
            f"{self._tidal_root_id()}:browse:{catalog.source_id}:{tab}:{depth}:"
            f"{item_type}:{quote(item_id, safe='')}"
        )

    def _tidal_item_id(self, catalog: RoomTidalCatalog, item: TidalBrowseItem) -> str:
        return (
            f"{self._tidal_root_id()}:item:{catalog.source_id}:"
            f"{item.item_type}:{item.item_id}"
        )

    def _parse_tidal_browse_id(
        self, media_id: str
    ) -> tuple[RoomTidalCatalog, str, int, str | None, str | None] | None:
        """Resolve a browse ID to (catalog, tab, depth, item type, item ID)."""
        prefix = f"{self._tidal_root_id()}:browse:"
        if not media_id.startswith(prefix):
            return None
        parts = media_id[len(prefix):].split(":")
        if len(parts) != 5 or not parts[2].isdecimal() or len(parts[2]) > 2:
            return None
        source, tab, depth, item_type, raw_id = parts
        catalog = next(
            (c for c in self._tidal_catalogs() if str(c.source_id) == source), None
        )
        if (
            catalog is None
            or tab not in {tab_id for tab_id, _, _ in TIDAL_BROWSE_TABS}
            or int(depth) > MAX_TIDAL_BROWSE_DEPTH
        ):
            return None
        if not item_type and not raw_id:
            return catalog, tab, int(depth), None, None
        item_id = unquote(raw_id)
        if (
            item_type not in TIDAL_BROWSE_LINK_SCREENS
            or valid_tidal_browse_id(item_type, item_id) != item_id
        ):
            return None
        return catalog, tab, int(depth), item_type, item_id

    def _tidal_search_id(
        self, catalog: RoomTidalCatalog, search_filter: str = "", words: str = ""
    ) -> str:
        if not search_filter:
            return f"{self._tidal_root_id()}:search:{catalog.source_id}"
        return (
            f"{self._tidal_root_id()}:search:{catalog.source_id}:{search_filter}:"
            f"{quote(words, safe='')}"
        )

    def _parse_tidal_search_id(
        self, media_id: str
    ) -> tuple[RoomTidalCatalog, str | None, str | None] | None:
        """Resolve a search ID to (catalog, filter, words); no filter is the Search folder."""
        prefix = f"{self._tidal_root_id()}:search:"
        if not media_id.startswith(prefix):
            return None
        parts = media_id[len(prefix):].split(":")
        catalog = next(
            (c for c in self._tidal_catalogs() if str(c.source_id) == parts[0]), None
        )
        if catalog is None or len(parts) not in (1, 3):
            return None
        if len(parts) == 1:
            return catalog, None, None
        words = unquote(parts[2])
        if (
            parts[1] not in {name for name, _ in TIDAL_SEARCH_FILTERS}
            or valid_tidal_search(words) != words
        ):
            return None
        return catalog, parts[1], words

    def _tidal_search_groups(
        self, catalog: RoomTidalCatalog, words: str
    ) -> list[BrowseMedia]:
        return [
            BrowseMedia(
                title=label,
                media_class=MediaClass.DIRECTORY,
                media_content_id=self._tidal_search_id(catalog, search_filter, words),
                media_content_type=TIDAL_BROWSE_TYPE,
                can_play=False,
                can_expand=True,
            )
            for search_filter, label in TIDAL_SEARCH_FILTERS
        ]

    def _tidal_search_folder(self, catalog: RoomTidalCatalog) -> BrowseMedia:
        words = getattr(self.runtime, "tidal_search", None)
        return BrowseMedia(
            title=f"Search: {words}" if words else "Search",
            media_class=MediaClass.DIRECTORY,
            media_content_id=self._tidal_search_id(catalog),
            media_content_type=TIDAL_BROWSE_TYPE,
            can_play=False,
            can_expand=True,
            can_search=True,
            children=self._tidal_search_groups(catalog, words) if words else [],
            children_media_class=MediaClass.DIRECTORY,
        )

    async def _async_browse_tidal_search(self, media_id: str) -> BrowseMedia | None:
        """The Search folder (the last words' groups) or one group's first page."""
        parsed = self._parse_tidal_search_id(media_id)
        browser = self._tidal_browser()
        if parsed is None or browser is None:
            return None
        catalog, search_filter, words = parsed
        if search_filter is None:
            return self._tidal_search_folder(catalog)
        try:
            items = await browser.search(catalog.source_id, self.device_id, search_filter, words)
        except (TimeoutError, ValueError, UnsupportedCommand, DirectorRestError):
            raise BrowseError("TIDAL did not answer this search") from None
        label = next(label for name, label in TIDAL_SEARCH_FILTERS if name == search_filter)
        return BrowseMedia(
            title=f"{label}: {words}",
            media_class=MediaClass.DIRECTORY,
            media_content_id=media_id,
            media_content_type=TIDAL_BROWSE_TYPE,
            can_play=False,
            can_expand=True,
            # Results open like the Library tab's screens.
            children=[
                self._tidal_browse_child(catalog, "Library", 1, item)
                for item in items
                if item.can_play or item.can_expand or item.item_type == TIDAL_BROWSE_TRACK_TYPE
            ],
            children_media_class=MediaClass.DIRECTORY,
        )

    async def async_search_media(self, query: SearchMediaQuery) -> SearchMedia:
        """Remember the words for the Search folder and return their result groups."""
        words = valid_tidal_search(query.search_query)
        catalogs = self._tidal_catalogs()
        if words is None or self._tidal_browser() is None or not catalogs:
            raise BrowseError("TIDAL search needs 1 to 60 characters")
        media_id = query.media_content_id or ""
        searched = self._parse_tidal_search_id(media_id)
        catalog = (
            self._catalog_for_media_id(media_id)
            or (searched[0] if searched is not None else None)
            or catalogs[0]
        )
        self.runtime.tidal_search = words
        return SearchMedia(result=self._tidal_search_groups(catalog, words))

    def _parse_tidal_item_id(
        self, media_id: str
    ) -> tuple[RoomTidalCatalog, str, str] | None:
        """Resolve a playable browsed item to (catalog, item type, item ID)."""
        prefix = f"{self._tidal_root_id()}:item:"
        if not media_id.startswith(prefix):
            return None
        parts = media_id[len(prefix):].split(":")
        if len(parts) != 3:
            return None
        source, item_type, item_id = parts
        catalog = next(
            (c for c in self._tidal_catalogs() if str(c.source_id) == source), None
        )
        if (
            catalog is None
            or item_type not in ("playlist", "album")
            or valid_tidal_browse_id(item_type, item_id) != item_id
        ):
            return None
        return catalog, item_type, item_id

    def _tidal_browse_child(
        self, catalog: RoomTidalCatalog, tab: str, depth: int, item: TidalBrowseItem
    ) -> BrowseMedia:
        if item.item_type == TIDAL_BROWSE_TRACK_TYPE:
            return BrowseMedia(
                title=f"{item.title} · {item.subtitle}" if item.subtitle else item.title,
                media_class=MediaClass.TRACK,
                media_content_id=self._tidal_item_id(catalog, item),
                media_content_type=MediaType.TRACK,
                can_play=False,
                can_expand=False,
                thumbnail=item.image_url,
            )
        if item.can_play:
            album = item.item_type == "album"
            media_id = self._tidal_item_id(catalog, item)
            if media_id not in self._tidal_browse_titles:
                while len(self._tidal_browse_titles) >= MAX_TIDAL_BROWSE_TITLES:
                    del self._tidal_browse_titles[next(iter(self._tidal_browse_titles))]
                self._tidal_browse_titles[media_id] = item.title
            return BrowseMedia(
                title=f"{item.title} · {item.subtitle}" if album and item.subtitle else item.title,
                media_class=MediaClass.ALBUM if album else MediaClass.PLAYLIST,
                media_content_id=media_id,
                media_content_type=MediaType.ALBUM if album else MediaType.PLAYLIST,
                can_play=True,
                can_expand=False,
                thumbnail=item.image_url,
            )
        return BrowseMedia(
            title=item.title,
            media_class=MediaClass.DIRECTORY,
            media_content_id=self._tidal_browse_id(
                catalog, tab, depth + 1, item.item_type, item.item_id
            ),
            media_content_type=TIDAL_BROWSE_TYPE,
            can_play=False,
            can_expand=depth < MAX_TIDAL_BROWSE_DEPTH,
            thumbnail=item.image_url,
        )

    async def _async_browse_tidal(self, media_id: str) -> BrowseMedia | None:
        """Open one TIDAL tab or link through the media service's Browse screens."""
        parsed = self._parse_tidal_browse_id(media_id)
        browser = self._tidal_browser()
        if parsed is None or browser is None:
            return None
        catalog, tab, depth, item_type, item_id = parsed
        try:
            items = await browser.browse(
                catalog.source_id, self.device_id, tab=tab, depth=depth,
                item_type=item_type, item_id=item_id,
            )
        except (TimeoutError, ValueError, UnsupportedCommand, DirectorRestError):
            raise BrowseError("TIDAL did not answer for this screen") from None
        title = next(label for tab_id, _, label in TIDAL_BROWSE_TABS if tab_id == tab)
        return BrowseMedia(
            title=title,
            media_class=MediaClass.DIRECTORY,
            media_content_id=media_id,
            media_content_type=TIDAL_BROWSE_TYPE,
            can_play=False,
            can_expand=True,
            children=[
                self._tidal_browse_child(catalog, tab, depth, item)
                for item in items
                if item.can_play or item.can_expand or item.item_type == TIDAL_BROWSE_TRACK_TYPE
            ],
            children_media_class=MediaClass.DIRECTORY,
        )

    def _catalog_for_media_id(self, media_id: str) -> RoomTidalCatalog | None:
        return next(
            (
                catalog
                for catalog in self._tidal_catalogs()
                if self._tidal_account_id(catalog) == media_id
            ),
            None,
        )

    def _playlist_for_media_id(
        self, media_id: str
    ) -> tuple[RoomTidalCatalog, TidalPlaylist] | None:
        for catalog in self._tidal_catalogs():
            for playlist in catalog.playlists:
                if self._tidal_playlist_id(catalog, playlist) == media_id:
                    return catalog, playlist
        return None

    def _tunein_catalogs(self) -> tuple[RoomTuneInCatalog, ...]:
        return self.runtime.tunein_catalogs.get(self.device_id, ())

    def _tunein_root_id(self) -> str:
        return f"control4_advanced:tunein:{self.device_id}"

    def _tunein_source_id(self, catalog: RoomTuneInCatalog) -> str:
        return f"{self._tunein_root_id()}:source:{catalog.source_id}"

    def _tunein_favorite_id(
        self, catalog: RoomTuneInCatalog, favorite: TuneInFavorite
    ) -> str:
        return (
            f"{self._tunein_root_id()}:station:"
            f"{catalog.source_id}:{favorite.item_id}"
        )

    def _tunein_catalog_for_media_id(
        self, media_id: str
    ) -> RoomTuneInCatalog | None:
        return next(
            (
                catalog
                for catalog in self._tunein_catalogs()
                if self._tunein_source_id(catalog) == media_id
            ),
            None,
        )

    def _tunein_favorite_for_media_id(
        self, media_id: str
    ) -> tuple[RoomTuneInCatalog, TuneInFavorite] | None:
        for catalog in self._tunein_catalogs():
            for favorite in catalog.favorites:
                if self._tunein_favorite_id(catalog, favorite) == media_id:
                    return catalog, favorite
        return None

    def _source_group_for_media_id(self, media_id: str) -> str | None:
        return next(
            (
                experience
                for experience in ("watch", "listen")
                if self._source_group_id(experience) == media_id
                and any(
                    source.experience == experience
                    for source in self._playable_sources()
                )
            ),
            None,
        )

    def _source_for_media_id(self, media_id: str) -> RoomSource | None:
        return next(
            (
                source
                for source in self._playable_sources()
                if self._source_id(source) == media_id
            ),
            None,
        )

    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Show validated room sources and configured media favorites."""
        sources = self._playable_sources()
        browsing = self._tidal_browser() is not None
        catalogs = tuple(
            catalog for catalog in self._tidal_catalogs() if catalog.playlists or browsing
        )
        tunein_catalogs = self._tunein_catalogs()
        if not sources and not catalogs and not tunein_catalogs:
            raise BrowseError("No Control4 media is available in this room")

        if media_content_id in (None, self._browser_root_id()):
            children = [
                BrowseMedia(
                    title=experience.title(),
                    media_class=MediaClass.DIRECTORY,
                    media_content_id=self._source_group_id(experience),
                    media_content_type=SOURCE_GROUP_TYPE,
                    can_play=False,
                    can_expand=True,
                    thumbnail=self._logo_thumbnail(experience),
                    children_media_class=MediaClass.APP,
                )
                for experience in ("watch", "listen")
                if any(source.experience == experience for source in sources)
            ]
            if catalogs:
                children.append(
                    BrowseMedia(
                        title="TIDAL",
                        media_class=MediaClass.DIRECTORY,
                        media_content_id=self._tidal_root_id(),
                        media_content_type=TIDAL_ROOT_TYPE,
                        can_play=False,
                        can_expand=True,
                        thumbnail=self._logo_thumbnail("tidal"),
                        children_media_class=MediaClass.DIRECTORY,
                    )
                )
            if tunein_catalogs:
                children.append(
                    BrowseMedia(
                        title="TuneIn",
                        media_class=MediaClass.DIRECTORY,
                        media_content_id=self._tunein_root_id(),
                        media_content_type=TUNEIN_ROOT_TYPE,
                        can_play=False,
                        can_expand=True,
                        thumbnail=self._logo_thumbnail("tunein"),
                        children_media_class=MediaClass.DIRECTORY,
                    )
                )
            return BrowseMedia(
                title="Control4",
                media_class=MediaClass.DIRECTORY,
                media_content_id=self._browser_root_id(),
                media_content_type=CONTROL4_ROOT_TYPE,
                can_play=False,
                can_expand=True,
                children=children,
                children_media_class=MediaClass.DIRECTORY,
            )

        if (tidal_screen := await self._async_browse_tidal(media_content_id)) is not None:
            return tidal_screen
        if (search := await self._async_browse_tidal_search(media_content_id)) is not None:
            return search

        source_group = self._source_group_for_media_id(media_content_id)
        if source_group is not None:
            return BrowseMedia(
                title=source_group.title(),
                media_class=MediaClass.DIRECTORY,
                media_content_id=self._source_group_id(source_group),
                media_content_type=SOURCE_GROUP_TYPE,
                can_play=False,
                can_expand=True,
                children=[
                    BrowseMedia(
                        title=self._source_title(source),
                        media_class=MediaClass.APP,
                        media_content_id=self._source_id(source),
                        media_content_type=SOURCE_TYPE,
                        can_play=True,
                        can_expand=False,
                        thumbnail=self._source_thumbnail(source),
                    )
                    for source in sources
                    if source.experience == source_group
                ],
                children_media_class=MediaClass.APP,
            )

        if media_content_id == self._tidal_root_id() and catalogs:
            return BrowseMedia(
                title="TIDAL",
                media_class=MediaClass.DIRECTORY,
                media_content_id=self._tidal_root_id(),
                media_content_type=TIDAL_ROOT_TYPE,
                can_play=False,
                can_expand=True,
                children=[
                    BrowseMedia(
                        title=catalog.source_name,
                        media_class=MediaClass.DIRECTORY,
                        media_content_id=self._tidal_account_id(catalog),
                        media_content_type=TIDAL_ACCOUNT_TYPE,
                        can_play=False,
                        can_expand=True,
                        thumbnail=self._logo_thumbnail("tidal"),
                        children_media_class=MediaClass.PLAYLIST,
                    )
                    for catalog in catalogs
                ],
                children_media_class=MediaClass.DIRECTORY,
            )

        if media_content_id == self._tunein_root_id() and tunein_catalogs:
            return BrowseMedia(
                title="TuneIn",
                media_class=MediaClass.DIRECTORY,
                media_content_id=self._tunein_root_id(),
                media_content_type=TUNEIN_ROOT_TYPE,
                can_play=False,
                can_expand=True,
                children=[
                    BrowseMedia(
                        title=catalog.source_name,
                        media_class=MediaClass.DIRECTORY,
                        media_content_id=self._tunein_source_id(catalog),
                        media_content_type=TUNEIN_SOURCE_TYPE,
                        can_play=False,
                        can_expand=True,
                        thumbnail=self._logo_thumbnail("tunein"),
                        children_media_class=MediaClass.CHANNEL,
                    )
                    for catalog in tunein_catalogs
                ],
                children_media_class=MediaClass.DIRECTORY,
            )

        tunein_catalog = self._tunein_catalog_for_media_id(media_content_id)
        if tunein_catalog is not None:
            return BrowseMedia(
                title=tunein_catalog.source_name,
                media_class=MediaClass.DIRECTORY,
                media_content_id=self._tunein_source_id(tunein_catalog),
                media_content_type=TUNEIN_SOURCE_TYPE,
                can_play=False,
                can_expand=True,
                children=[
                    BrowseMedia(
                        title=favorite.name,
                        media_class=MediaClass.CHANNEL,
                        media_content_id=self._tunein_favorite_id(
                            tunein_catalog, favorite
                        ),
                        media_content_type=MediaType.CHANNEL,
                        can_play=True,
                        can_expand=False,
                    )
                    for favorite in tunein_catalog.favorites
                ],
                children_media_class=MediaClass.CHANNEL,
            )

        catalog = self._catalog_for_media_id(media_content_id)
        if catalog is None:
            raise BrowseError("Control4 media is not configured for this room")
        return BrowseMedia(
            title=catalog.source_name,
            media_class=MediaClass.DIRECTORY,
            media_content_id=self._tidal_account_id(catalog),
            media_content_type=TIDAL_ACCOUNT_TYPE,
            can_play=False,
            can_expand=True,
            # HA's media browser shows a search box only on folders marked searchable.
            can_search=browsing,
            children=[
                BrowseMedia(
                    title=label,
                    media_class=MediaClass.DIRECTORY,
                    media_content_id=self._tidal_browse_id(catalog, tab_id, 0),
                    media_content_type=TIDAL_BROWSE_TYPE,
                    can_play=False,
                    can_expand=True,
                )
                for tab_id, _, label in (TIDAL_BROWSE_TABS if browsing else ())
            ] + ([self._tidal_search_folder(catalog)] if browsing else []) + [
                BrowseMedia(
                    title=playlist.name,
                    media_class=MediaClass.PLAYLIST,
                    media_content_id=self._tidal_playlist_id(catalog, playlist),
                    media_content_type=MediaType.PLAYLIST,
                    can_play=True,
                    can_expand=False,
                )
                for playlist in catalog.playlists
            ],
            children_media_class=MediaClass.PLAYLIST,
        )

    async def async_get_browse_image(
        self,
        media_content_type: str,
        media_content_id: str,
        media_image_id: str | None = None,
    ) -> tuple[bytes | None, str | None]:
        """Serve only packaged, allowlisted source logos through HA's proxy."""
        if media_content_type != SOURCE_LOGO_TYPE or media_image_id is not None:
            return None, None
        content = await self.hass.async_add_executor_job(
            source_logo_bytes, media_content_id
        )
        return (content, "image/svg+xml") if content is not None else (None, None)

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        """Select an allowlisted source or start a configured TIDAL playlist."""
        if not isinstance(media_id, str):
            raise UnsupportedCommand("Control4 media ID must be text")
        if media_type == TIDAL_QUEUE_ITEM_TYPE:
            await self._async_play_tidal_queue_item(media_id)
            return
        if media_type in TIDAL_QUEUE_ACTION_TYPES:
            await self._async_play_tidal_queue_item(
                media_id, TIDAL_QUEUE_ACTION_TYPES[media_type]
            )
            return
        if (browsed := self._parse_tidal_item_id(media_id)) is not None:
            catalog, item_type, item_id = browsed
            if str(media_type) != item_type:
                raise UnsupportedCommand("TIDAL media type does not match the item")
            await self.runtime.commands.tidal_play_browsed(
                catalog.protocol_id,
                self.device_id,
                item_type,
                item_id,
                shuffle=self.runtime.tidal_shuffle.get(self.device_id, False),
            )
            await self._confirm_media_source(catalog.source_id)
            self._remember_media(
                media_type,
                media_id,
                self._tidal_browse_titles.get(media_id, catalog.source_name),
                catalog.source_id,
            )
            return
        if media_type == MediaType.TRACK and media_id.startswith(f"{self._tidal_root_id()}:item:"):
            # Browsed songs are listed for reference; Control4 never started one on its own.
            raise HomeAssistantError(
                "TIDAL songs can't be started on their own. Play the album or playlist instead."
            )
        if media_type == SOURCE_TYPE:
            source = self._source_for_media_id(media_id)
            if source is None:
                raise UnsupportedCommand("source is not advertised for this room")
            await self._async_select_source(source)
            self._remember_media(media_type, media_id, source.label, source.device_id)
            return
        if media_type == MediaType.CHANNEL:
            resolved_favorite = self._tunein_favorite_for_media_id(media_id)
            if resolved_favorite is None:
                raise UnsupportedCommand(
                    "TuneIn favorite is not configured for this room"
                )
            catalog, favorite = resolved_favorite
            await self.runtime.commands.tunein_favorite(
                catalog.protocol_id, self.device_id, favorite
            )
            await self._confirm_media_source(catalog.source_id)
            self._remember_media(
                media_type, media_id, favorite.name, catalog.source_id
            )
            return
        if media_type != MediaType.PLAYLIST:
            raise UnsupportedCommand("Control4 media type is not supported")
        resolved = self._playlist_for_media_id(media_id)
        if resolved is None:
            raise UnsupportedCommand("TIDAL playlist is not configured for this room")
        catalog, playlist = resolved
        await self.runtime.commands.tidal_playlist(
            catalog.protocol_id,
            self.device_id,
            playlist,
            shuffle=self.runtime.tidal_shuffle.get(self.device_id, False),
        )
        await self._confirm_media_source(catalog.source_id)
        self._remember_media(
            media_type, media_id, playlist.name, catalog.source_id
        )

    async def _async_play_tidal_queue_item(
        self, media_id: str, action: str | None = None
    ) -> None:
        """Jump to, or run another action on, one entry of this room's TIDAL queue."""
        queue = self._active_tidal_queue()
        source = self._display_source()
        entry_id = (
            int(media_id)
            if media_id.isdecimal() and len(media_id) <= 10
            else None
        )
        item = (
            next((item for item in queue.items if item.entry_id == entry_id), None)
            if queue is not None and entry_id is not None
            else None
        )
        if item is None or source is None:
            raise UnsupportedCommand("track is not in this room's TIDAL queue")
        if action is None:
            await self.runtime.commands.tidal_queue_select(
                source.device_id, self.device_id, entry_id
            )
            return
        if None in (item.track_id, item.artist_id, item.album_id):
            raise UnsupportedCommand("TIDAL did not report this track's IDs")
        await self.runtime.commands.tidal_queue_item_action(
            source.device_id,
            self.device_id,
            action,
            entry_id,
            item.track_id,
            item.artist_id,
            item.album_id,
        )

    def _grouping_ready(self) -> bool:
        coordinator = self.runtime.media_session_coordinator
        return (
            coordinator is not None
            and coordinator.ready
            and len(coordinator.room_ids) >= 2
        )

    @property
    def assumed_state(self) -> bool:
        """Show each stateless playback action without inventing media state."""
        return self._room_is_on() and any(
            self.runtime.commands.supports_room_transport(self.device_id, command)
            for command in ("SKIP_REV", "PLAY", "PAUSE", "STOP", "SKIP_FWD")
        )

    def _sources(self) -> tuple[RoomSource, ...]:
        discovered = self.runtime.media_sources.get(self.device_id, ())
        return tuple(
            source for source in discovered
            if self.runtime.commands.supports_room_source(self.device_id, source.experience)
        )

    def _is_digital_media_source_id(self, source_device_id: int) -> bool:
        """Identify Control4's internal grouping endpoint, not a playable source."""
        item = self.runtime.transport.inventory.items.get(source_device_id)
        return bool(
            isinstance(item, dict)
            and item.get("proxy") == "control4_digitalaudio"
            and item.get("filename") == "control4_digitalaudio.c4i"
        )

    def _is_digital_media_source(self, source: RoomSource) -> bool:
        return self._is_digital_media_source_id(source.device_id)

    def _playable_sources(self) -> tuple[RoomSource, ...]:
        """Return user-launchable sources, excluding the grouping endpoint."""
        return tuple(
            source
            for source in self._sources()
            if not self._is_digital_media_source(source)
        )

    def _room_is_on(self) -> bool:
        return self.state_data.get("is_on") is True

    def _volume_ready(self) -> bool:
        bound_id = self.state_data.get("volume_device_id")
        bound = (
            self.runtime.transport.inventory.items.get(bound_id)
            if type(bound_id) is int and bound_id > 0
            else None
        )
        volume = self.state_data.get("volume_percent")
        return (
            bound is not None
            and type(volume) in (int, float)
            and 0 <= volume <= 100
            and isinstance(self.state_data.get("is_muted"), bool)
        )

    def _volume_push_ready(self) -> bool:
        """Return whether the bound device has proven volume push feedback."""
        bound_id = self.state_data.get("volume_device_id")
        bound = (
            self.runtime.transport.inventory.items.get(bound_id)
            if type(bound_id) is int and bound_id > 0
            else None
        )
        return bound is not None and bound.get("proxy") == "aswitch"

    def _schedule_volume_confirmation(self) -> None:
        """Poll room state briefly when the volume binding has no push path."""
        if self._volume_push_ready():
            return
        if self._volume_confirmation_task is not None:
            self._volume_confirmation_task.cancel()
        self._volume_confirmation_task = asyncio.create_task(
            self._confirm_volume_state()
        )

    async def _confirm_volume_state(self) -> None:
        """Re-read Director until the pending volume or mute is confirmed."""
        try:
            for delay in (0.25, 0.5, 1.0, 1.0):
                await asyncio.sleep(delay)
                try:
                    await self.runtime.transport.sync_device(self.device_id)
                except Exception:
                    continue
                if (
                    self._pending_volume_level is None
                    and self._pending_volume_muted is None
                ):
                    return
        finally:
            if self._volume_confirmation_task is asyncio.current_task():
                self._volume_confirmation_task = None

    async def async_set_volume_level(self, volume: float) -> None:
        if not isinstance(volume, (int, float)) or isinstance(volume, bool):
            raise UnsupportedCommand("Home Assistant room volume must be numeric")
        if not math.isfinite(volume) or not 0 <= volume <= 1:
            raise UnsupportedCommand("Home Assistant room volume must be between 0 and 1")
        percent = math.floor(volume * 100 + 0.5)
        self._volume_request_id += 1
        request_id = self._volume_request_id
        self._clear_pending_volume()
        self._pending_volume_level = percent / 100
        self.async_write_ha_state()
        try:
            await self.runtime.commands.room_volume(self.device_id, percent)
        except BaseException:
            if request_id == self._volume_request_id:
                self._clear_pending_volume(write_state=True)
            raise
        if (
            request_id == self._volume_request_id
            and self._pending_volume_level is not None
        ):
            self._pending_volume_timer = asyncio.get_running_loop().call_later(
                VOLUME_CONFIRMATION_TIMEOUT,
                self._expire_pending_volume,
                request_id,
            )
            self._schedule_volume_confirmation()

    def _clear_pending_volume(self, *, write_state: bool = False) -> None:
        if self._pending_volume_timer is not None:
            self._pending_volume_timer.cancel()
            self._pending_volume_timer = None
        had_pending = self._pending_volume_level is not None
        self._pending_volume_level = None
        if write_state and had_pending:
            self.async_write_ha_state()

    def _expire_pending_volume(self, request_id: int) -> None:
        if request_id != self._volume_request_id:
            return
        self._pending_volume_timer = None
        if self._pending_volume_level is None:
            return
        self._pending_volume_level = None
        self.async_write_ha_state()

    async def async_mute_volume(self, mute: bool) -> None:
        if not isinstance(mute, bool):
            raise UnsupportedCommand("Home Assistant room mute must be boolean")
        self._mute_request_id += 1
        request_id = self._mute_request_id
        self._clear_pending_mute()
        self._pending_volume_muted = mute
        self.async_write_ha_state()
        try:
            await self.runtime.commands.room_mute(self.device_id, mute)
        except BaseException:
            if request_id == self._mute_request_id:
                self._clear_pending_mute(write_state=True)
            raise
        if (
            request_id == self._mute_request_id
            and self._pending_volume_muted is not None
        ):
            self._pending_mute_timer = asyncio.get_running_loop().call_later(
                VOLUME_CONFIRMATION_TIMEOUT,
                self._expire_pending_mute,
                request_id,
            )
            self._schedule_volume_confirmation()

    def _clear_pending_mute(self, *, write_state: bool = False) -> None:
        if self._pending_mute_timer is not None:
            self._pending_mute_timer.cancel()
            self._pending_mute_timer = None
        had_pending = self._pending_volume_muted is not None
        self._pending_volume_muted = None
        if write_state and had_pending:
            self.async_write_ha_state()

    def _expire_pending_mute(self, request_id: int) -> None:
        if request_id != self._mute_request_id:
            return
        self._pending_mute_timer = None
        if self._pending_volume_muted is None:
            return
        self._pending_volume_muted = None
        self.async_write_ha_state()

    async def async_media_play(self) -> None:
        await self._async_room_transport("PLAY")

    async def async_media_pause(self) -> None:
        await self._async_room_transport("PAUSE")

    async def async_media_stop(self) -> None:
        await self._async_room_transport("STOP")

    async def async_media_previous_track(self) -> None:
        await self._async_room_transport("SKIP_REV")

    async def async_media_next_track(self) -> None:
        await self._async_room_transport("SKIP_FWD")

    async def _async_room_transport(self, command: str) -> None:
        if (
            not self._room_is_on()
            or not self.runtime.commands.supports_room_transport(self.device_id, command)
        ):
            raise UnsupportedCommand(
                "room playback command is unavailable while the room is off"
            )
        # Control4 supplies no playback-state feedback. Re-read verified room
        # power immediately before sending this stateless command.
        variables = await self.runtime.transport.rest.get_variables(self.device_id)
        live_state = normalize_rest_variables(
            self.device_id, "roomdevice", variables
        ).changes
        if live_state.get("is_on") is not True or not self.runtime.transport.connected:
            raise UnsupportedCommand(
                "room playback command requires a live powered-on room"
            )
        await self.runtime.commands.room_transport(self.device_id, command)
        if command in {"SKIP_REV", "SKIP_FWD"}:
            # Give Director a brief moment to advance its CURRENT MEDIA INFO,
            # then update the visible title without waiting for the fallback.
            await asyncio.sleep(0.5)
            await self.runtime.transport.sync_room_source(self.device_id)

    @property
    def media_title(self) -> str | None:
        value = self.state_data.get("media_title")
        if isinstance(value, str):
            return value
        selected = self._display_source()
        return selected.name if self._room_is_on() and selected is not None else None

    @property
    def media_artist(self) -> str | None:
        value = self.state_data.get("media_artist")
        return value if isinstance(value, str) else None

    @property
    def media_album_name(self) -> str | None:
        value = self.state_data.get("media_album_name")
        return value if isinstance(value, str) else None

    @property
    def media_image_url(self) -> str | None:
        """Return Director artwork, or the selected source's packaged logo."""
        value = self.state_data.get("media_image_url")
        if isinstance(value, str):
            return value
        selected = self._display_source()
        if not self._room_is_on() or selected is None:
            return None
        return self._source_thumbnail(selected)

    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        """Fetch Director artwork or serve the selected source logo directly."""
        if isinstance(self.state_data.get("media_image_url"), str):
            return await super().async_get_media_image()
        selected = self._display_source()
        if not self._room_is_on() or selected is None:
            return None, None
        item = self.runtime.transport.inventory.items.get(selected.device_id)
        content = await self.hass.async_add_executor_job(
            source_logo_bytes,
            source_logo_key(selected.name, selected.experience, item),
        )
        return (content, "image/svg+xml") if content is not None else (None, None)

    @property
    def media_image_remotely_accessible(self) -> bool:
        """Keep the upstream artwork URL behind Home Assistant's proxy."""
        return False

    @property
    def source(self) -> str | None:
        selected = self._display_source()
        return selected.label if selected is not None else None

    def _selected_source(self) -> RoomSource | None:
        selected_id = self.state_data.get("selected_source_id")
        if type(selected_id) is not int or selected_id <= 0:
            return None
        return next(
            (source for source in self._sources() if source.device_id == selected_id),
            None,
        )

    def _is_on_screen_source_id(self, source_device_id: int) -> bool:
        """Identify the controller's own on-screen output, not a playable source."""
        item = self.runtime.transport.inventory.items.get(source_device_id)
        return isinstance(item, dict) and item.get("proxy") == "controller"

    def _display_source(self) -> RoomSource | None:
        """Resolve the source behind Digital Media or the on-screen Navigator.

        Showing Control4's Now Playing screen on a room TV selects the
        controller's own video output while the audio source keeps playing.
        """
        selected = self._selected_source()
        if selected is None:
            selected_id = self.state_data.get("selected_source_id")
            if type(selected_id) is not int or not self._is_on_screen_source_id(
                selected_id
            ):
                return None
        elif not self._is_digital_media_source(selected):
            return selected
        playing_id = self.state_data.get("playing_audio_source_id")
        if type(playing_id) is not int or playing_id <= 0:
            return None
        return next(
            (
                source
                for source in self._playable_sources()
                if source.device_id == playing_id
            ),
            None,
        )

    async def _async_select_source(self, selected: RoomSource) -> None:
        """Select one already resolved, allowlisted browser source."""
        await self.runtime.commands.room_source(self.device_id, selected)
        await self._confirm_media_source(selected.device_id)

    async def _confirm_media_source(self, source_device_id: int) -> None:
        """Wait briefly for Director to expose the selected, powered source."""
        # A command response is not state feedback. Only a REST read may
        # confirm the selected source; retry briefly for Director's settle.
        for delay in (0, 0.25, 0.5, 1.0, 1.0):
            if delay:
                await asyncio.sleep(delay)
            await self.runtime.transport.sync_device(self.device_id)
            if (
                self._room_is_on()
                and self.state_data.get("selected_source_id") == source_device_id
            ):
                break

    @property
    def group_members(self) -> list[str] | None:
        coordinator = self.runtime.media_session_coordinator
        if coordinator is None or not coordinator.ready or not getattr(self, "entity_id", None):
            return None
        return [
            entity_id
            for room_id in coordinator.group_room_ids(self.device_id)
            if (entity_id := self.runtime.media_entity_ids.get(room_id)) is not None
        ]

    async def async_join_players(self, group_members: list[str]) -> None:
        coordinator = self.runtime.media_session_coordinator
        if coordinator is None or not self._grouping_ready():
            raise UnsupportedCommand("Control4 media grouping is unavailable")
        # Home Assistant's group dialog always submits the remaining members
        # through media_player.join before issuing media_player.unjoin for each
        # deselected room. An empty list is therefore a valid preparatory no-op.
        if not group_members:
            return
        if not self._room_is_on() or self._selected_source() is None:
            raise UnsupportedCommand("room must have an active source before grouping")
        entity_rooms = {
            entity_id: room_id
            for room_id, entity_id in self.runtime.media_entity_ids.items()
        }
        if any(
            entity_id not in entity_rooms for entity_id in group_members
        ):
            raise UnsupportedCommand("group members must be Control4 room media players")
        requested = tuple(dict.fromkeys(
            entity_rooms[entity_id]
            for entity_id in group_members
            if entity_rooms[entity_id] != self.device_id
        ))
        if not requested:
            return
        await coordinator.refresh()
        missing = tuple(
            room_id
            for room_id in requested
            if not coordinator.same_group(self.device_id, (room_id,))
        )
        if not missing:
            return
        await self.runtime.commands.add_rooms_to_session(self.device_id, missing)
        for delay in (0.25, 0.5, 1.0, 1.0, 1.0):
            await asyncio.sleep(delay)
            await coordinator.refresh()
            if coordinator.same_group(self.device_id, missing):
                await asyncio.gather(*(
                    self.runtime.transport.sync_room_source(room_id)
                    for room_id in missing
                ))
                return
        raise UnsupportedCommand("Control4 did not confirm the requested media group")

    async def async_unjoin_player(self) -> None:
        coordinator = self.runtime.media_session_coordinator
        if coordinator is None:
            raise UnsupportedCommand("Control4 media grouping is unavailable")
        await coordinator.refresh()
        if len(coordinator.group_room_ids(self.device_id)) <= 1:
            return
        if not self.runtime.commands.supports_room_off(self.device_id):
            raise UnsupportedCommand("room off is required to leave a Control4 session")
        await self.runtime.commands.room_off(self.device_id)
        for delay in (0.25, 0.5, 1.0, 1.0, 1.0):
            await asyncio.sleep(delay)
            await asyncio.gather(
                self.runtime.transport.sync_device(self.device_id),
                coordinator.refresh(),
            )
            if (
                len(coordinator.group_room_ids(self.device_id)) <= 1
                and self.state == MediaPlayerState.OFF
            ):
                return
        raise UnsupportedCommand("Control4 did not confirm that the room left the session")

    async def async_turn_off(self) -> None:
        if not self._room_is_on() or not self.runtime.commands.supports_room_off(self.device_id):
            raise UnsupportedCommand("room off is unavailable for this room state")
        await self.runtime.commands.room_off(self.device_id)
        # The command response is not state feedback; confirm from Director.
        for delay in (0, 0.25, 0.5, 1.0, 1.0):
            if delay:
                await asyncio.sleep(delay)
            await self.runtime.transport.sync_device(self.device_id)
            if self.state == MediaPlayerState.OFF:
                break

    @property
    def state(self) -> MediaPlayerState | None:
        powered = self.state_data.get("is_on")
        if powered is False:
            return MediaPlayerState.OFF
        if powered is not True:
            return None
        selected = self.state_data.get("selected_source_id")
        if type(selected) is not int or selected <= 0:
            return MediaPlayerState.IDLE
        queue = self._active_tidal_queue()
        if queue is not None and queue.playing is False:
            return MediaPlayerState.PAUSED
        return MediaPlayerState.PLAYING

    @property
    def volume_level(self) -> float | None:
        if self._pending_volume_level is not None:
            return self._pending_volume_level
        percent = self.state_data.get("volume_percent")
        if type(percent) in (int, float) and 0 <= percent <= 100:
            return percent / 100
        return None

    @property
    def is_volume_muted(self) -> bool | None:
        if self._pending_volume_muted is not None:
            return self._pending_volume_muted
        muted = self.state_data.get("is_muted")
        return muted if isinstance(muted, bool) else None

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.state is not None
            and (self._volume_ready() or bool(self._playable_sources()))
        )
