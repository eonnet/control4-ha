"""Read-only TIDAL browsing through the media service's Navigator screens.

The TIDAL media service answers Navigator requests with OnDataToUI
``RESPONSE {NAVID, SEQ, DATA}`` messages that every Director WebSocket
subscriber receives. Observed on an EA-3 (2026-12-10):

* ``Browse`` with ``id``, ``itemType``, ``screenId``, ``tabId`` and
  ``screenDepth`` (the DataCommand of Snap One's MSP sample driver) returned
  the same lists the Control4 app shows, e.g. "Playlists Created By Me" for
  ``users/<uid>/playlists`` (ListScreen) and an album's tracks (CollectionScreen).
* List screens reply ``{"List": {"item": [...]}}``; collection screens add a
  ``Collection`` header. Items carry ``title``, ``id``, ``itemType`` and
  artwork; links have ``isLink`` and the ``SelectItem`` default action.
* The app's tabs: Library, TIDAL Masters, What's New, Rising, Discovery,
  Playlists and Genres (plus Settings, which is not browsed here).
* Search: the app asked ``Browse`` with only ``id`` ``search/<filter>``,
  ``filter`` and ``search`` (echoed in the track results' header); the same
  three args returned 225 tracks for "Big Head Todd" (2026-12-10 16:28).
  The artists/albums/playlists filters follow the app's result groups.

Albums and playlists are played with the driver's own SelectAlbum and
SelectPlaylist programming commands. Tracks are listed but cannot be played:
how the app starts a single track (PlayNow/PlayNext) is still unknown.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING, Any
from uuid import UUID

from .events import _media_text, _validated_media_image_url

if TYPE_CHECKING:
    from .commands import DeviceCommandClient
    from .events import NormalizedEvent

# Tab ID, screen ID and label as the Control4 app's tab list reported them.
TIDAL_BROWSE_TABS: tuple[tuple[str, str, str], ...] = (
    ("Library", "LibraryScreen", "Library"),
    ("Masters", "MastersScreen", "TIDAL Masters"),
    ("WhatsNew", "WhatsNewScreen", "What's New"),
    ("Rising", "RisingScreen", "Rising"),
    ("Discovery", "DiscoveryScreen", "Discovery"),
    ("Playlists", "PlaylistsScreen", "Playlists"),
    ("Genres", "GenresScreen", "Genres"),
)
# Item types that open another screen, and the screen the app opened for each.
TIDAL_BROWSE_LINK_SCREENS = {
    "link": "ListScreen",
    "linkalbums": "ListScreen",
    "linkeps": "ListScreen",
    "linkcompilations": "ListScreen",
    "genre": "ListScreen",
    "artist": "CollectionScreen",
}
TIDAL_BROWSE_PLAYABLE_TYPES = frozenset({"playlist", "album"})
# Shown for reference only.
TIDAL_BROWSE_TRACK_TYPE = "track"
# Search filter and label, in the app's result order.
TIDAL_SEARCH_FILTERS: tuple[tuple[str, str], ...] = (
    ("artists", "Artists"),
    ("albums", "Albums"),
    ("playlists", "Playlists"),
    ("tracks", "Songs"),
)
MAX_TIDAL_SEARCH_LENGTH = 60
TIDAL_BROWSE_TIMEOUT = 10.0
MAX_TIDAL_BROWSE_ITEMS = 500
MAX_TIDAL_BROWSE_DEPTH = 12
_ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9/_.-]{0,199}")


@dataclass(frozen=True)
class TidalBrowseItem:
    """One entry of a TIDAL screen that can be opened or played."""

    title: str
    subtitle: str | None
    item_id: str
    item_type: str
    image_url: str | None

    @property
    def can_expand(self) -> bool:
        return self.item_type in TIDAL_BROWSE_LINK_SCREENS

    @property
    def can_play(self) -> bool:
        return self.item_type in TIDAL_BROWSE_PLAYABLE_TYPES


def valid_tidal_browse_id(item_type: str, item_id: Any) -> str | None:
    """Return the item ID as text when it fits its type, otherwise None."""
    if type(item_id) is int:
        item_id = str(item_id) if 0 < item_id <= 2147483647 else None
    if not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id):
        return None
    if item_type == "playlist":
        try:
            return str(UUID(item_id))
        except ValueError:
            return None
    if item_type in ("album", TIDAL_BROWSE_TRACK_TYPE):
        return item_id if item_id.isdecimal() and len(item_id) <= 10 else None
    if item_type in TIDAL_BROWSE_LINK_SCREENS:
        return item_id
    return None


def valid_tidal_search(words: Any) -> str | None:
    """Return trimmed search words that fit one request, otherwise None."""
    if not isinstance(words, str):
        return None
    words = " ".join(words.split())
    if not 0 < len(words) <= MAX_TIDAL_SEARCH_LENGTH or not words.isprintable():
        return None
    return words


def _browse_title(value: Any) -> str | None:
    # Titles such as "2099" arrive as JSON numbers.
    if type(value) is int:
        value = str(value)
    return _media_text(value)


def tidal_browse_items(data: Any) -> tuple[TidalBrowseItem, ...] | None:
    """Parse a Browse reply's list; None when the reply carries no list."""
    if not isinstance(data, Mapping) or not isinstance(data.get("List"), Mapping):
        return None
    items = data["List"].get("item", [])
    if isinstance(items, Mapping):
        items = [items]
    if not isinstance(items, list):
        return None
    result: list[TidalBrowseItem] = []
    for item in items[:MAX_TIDAL_BROWSE_ITEMS]:
        if not isinstance(item, Mapping):
            continue
        title = _browse_title(item.get("title"))
        item_type = item.get("itemType")
        if title is None or not isinstance(item_type, str):
            continue
        item_id = valid_tidal_browse_id(item_type, item.get("id"))
        if item_id is None:
            continue
        result.append(
            TidalBrowseItem(
                title=title,
                # Track items name their artist instead of a subtitle.
                subtitle=_media_text(item.get("subtitle")) or _media_text(item.get("artist")),
                item_id=item_id,
                item_type=item_type,
                image_url=_browse_image_url(item.get("image")),
            )
        )
    return tuple(result)


def _browse_image_url(value: Any) -> str | None:
    url = _validated_media_image_url(value) if isinstance(value, str) else None
    if url is None or not url.startswith(("http://resources.tidal.com/", "https://resources.tidal.com/")):
        return None
    return "https://" + url.split("://", 1)[1]


def tidal_browse_reply(raw: Any, navigator_id: str) -> tuple[int, Any] | None:
    """Return ``(SEQ, DATA)`` of a media service reply to this Navigator ID."""
    if not isinstance(raw, Mapping) or raw.get("evtName") != "OnDataToUI":
        return None
    data = raw.get("data")
    response = data.get("RESPONSE") if isinstance(data, Mapping) else None
    if not isinstance(response, Mapping) or response.get("NAVID") != navigator_id:
        return None
    sequence = response.get("SEQ")
    if type(sequence) is not int:
        return None
    return sequence, response.get("DATA")


class TidalBrowser:
    """Send Browse requests and match their WebSocket replies by sequence."""

    def __init__(self, commands: DeviceCommandClient, navigator_id: str) -> None:
        self._commands = commands
        self._navigator_id = navigator_id
        self._pending: dict[int, asyncio.Future[Any]] = {}

    async def on_event(self, event: NormalizedEvent) -> None:
        if event.source != "websocket":
            return
        reply = tidal_browse_reply(event.raw, self._navigator_id)
        if reply is None:
            return
        future = self._pending.get(reply[0])
        if future is not None and not future.done():
            future.set_result(reply[1])

    async def browse(
        self,
        source_id: int,
        room_id: int,
        *,
        tab: str,
        depth: int,
        item_type: str | None = None,
        item_id: str | None = None,
        timeout: float = TIDAL_BROWSE_TIMEOUT,
    ) -> tuple[TidalBrowseItem, ...]:
        """Open a tab (no item) or a link item and return the screen's entries."""
        screen = next((screen for tab_id, screen, _ in TIDAL_BROWSE_TABS if tab_id == tab), None)
        if screen is None:
            raise ValueError("TIDAL tab is not supported")
        if type(depth) is not int or not 0 <= depth <= MAX_TIDAL_BROWSE_DEPTH:
            raise ValueError("TIDAL screen depth is out of range")
        args: list[tuple[str, str]] = []
        if item_type is not None or item_id is not None:
            if item_type not in TIDAL_BROWSE_LINK_SCREENS or valid_tidal_browse_id(item_type, item_id) != item_id:
                raise ValueError("TIDAL item cannot be opened")
            screen = TIDAL_BROWSE_LINK_SCREENS[item_type]
            args += [("id", item_id), ("itemType", item_type)]
        args += [("screenId", screen), ("tabId", tab), ("screenDepth", str(depth))]
        return await self._request(source_id, room_id, tuple(args), timeout)

    async def search(
        self,
        source_id: int,
        room_id: int,
        search_filter: str,
        words: str,
        *,
        timeout: float = TIDAL_BROWSE_TIMEOUT,
    ) -> tuple[TidalBrowseItem, ...]:
        """Return the first page of one search result group."""
        if search_filter not in {name for name, _ in TIDAL_SEARCH_FILTERS}:
            raise ValueError("TIDAL search filter is not supported")
        if valid_tidal_search(words) != words:
            raise ValueError("TIDAL search words are not valid")
        args = (("id", f"search/{search_filter}"), ("filter", search_filter), ("search", words))
        return await self._request(source_id, room_id, args, timeout)

    async def _request(
        self,
        source_id: int,
        room_id: int,
        args: tuple[tuple[str, str], ...],
        timeout: float,
    ) -> tuple[TidalBrowseItem, ...]:
        sequence = self._commands.next_tidal_sequence()
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[sequence] = future
        try:
            await self._commands.tidal_browse(source_id, room_id, sequence, args)
            data = await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(sequence, None)
        items = tidal_browse_items(data)
        if items is None:
            raise ValueError("TIDAL returned no list for this screen")
        return items
