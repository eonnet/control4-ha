"""Read-only TIDAL queue, transport and shuffle feedback from Director events.

The TIDAL media service broadcasts OnDataToUI ``EVENT`` messages for the rooms
that play it. Observed on a Core controller (2026-12-08/09):

* ``QueueChanged`` carries ``NowPlayingIndex`` and, when a queue loads or the
  Control4 app shows it, the whole ``List`` in play order (shuffled order when
  shuffled). Later messages carry only the index.
* ``DashboardChanged`` lists the transport buttons the app should show:
  ``Pause`` while playing, ``Play`` while paused, ``ShuffleOff`` while shuffled
  and ``ShuffleOn`` while not, ``RepeatOff`` while repeating and ``RepeatOn``
  while not (2026-12-11: ToggleRepeat flipped RepeatOff to RepeatOn; the queue's
  own ``repeat_on`` stayed false throughout), plus the ``QueueId``.
* ``ProgressChanged`` always reported zero offset and length, so playback
  position is estimated from track changes and the queued track durations.
* Each ``List`` item carries ``idInQ``, its queue entry ID, and the default
  action ``QueueSelect``, which jumps the room to that entry. Its
  ``actions_list`` also offers ``RemoveFromQueue``, ``TrackRadio`` and
  ``ArtistRadio``, which take the item's ``idInQ``, ``id`` (TIDAL track),
  ``artistId`` and ``albumId``.

Nothing here sends a command to Director.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
import re
from typing import Any

from .events import _media_text, _validated_media_image_url

MAX_TIDAL_QUEUE_ITEMS = 500
_DURATION = re.compile(r"(?:(\d{1,2}):)?(\d{1,3}):(\d{2})")


@dataclass(frozen=True)
class TidalQueueItem:
    """One validated track from a TIDAL ``QueueChanged`` list."""

    title: str | None
    artist: str | None
    album: str | None
    duration: int | None
    image_url: str | None
    # Director's queue entry ID (idInQ), the argument of the QueueSelect action.
    entry_id: int | None = None
    # TIDAL's track, artist and album IDs, sent with the other item actions.
    track_id: int | None = None
    artist_id: int | None = None
    album_id: int | None = None


@dataclass(frozen=True)
class TidalQueueUpdate:
    """The fields one TIDAL event reported; None means not reported."""

    rooms: frozenset[int]
    queue_id: int | None = None
    index: int | None = None
    items: tuple[TidalQueueItem, ...] | None = None
    playing: bool | None = None
    shuffle: bool | None = None
    repeat: bool | None = None


def _duration_seconds(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    match = _DURATION.fullmatch(value.strip())
    if match is None:
        return None
    hours, minutes, seconds = match.groups()
    if int(seconds) > 59:
        return None
    return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)


def _image_url(item: Mapping[str, Any]) -> str | None:
    images = item.get("image_list")
    if isinstance(images, Mapping):
        images = [images]
    if not isinstance(images, list):
        return None
    sized = [
        (image.get("width"), image.get("$t"))
        for image in images
        if isinstance(image, Mapping)
        and type(image.get("width")) is int
        and isinstance(image.get("$t"), str)
    ]
    # The smallest image of at least 300 px suits an up-next list.
    for _width, url in sorted(sized, key=lambda pair: (pair[0] < 300, pair[0])):
        if validated := _validated_media_image_url(url):
            return validated
    return None


def _queue_items(value: Any) -> tuple[TidalQueueItem, ...] | None:
    if not isinstance(value, Mapping):
        return None
    items = value.get("item")
    if isinstance(items, Mapping):
        items = [items]
    if not isinstance(items, list):
        return None
    result: list[TidalQueueItem] = []
    for item in items[:MAX_TIDAL_QUEUE_ITEMS]:
        # Keep every entry, even an unreadable one, so NowPlayingIndex still
        # points at the right track.
        if not isinstance(item, Mapping):
            item = {}
        title = item.get("title")
        # Titles such as "1999" arrive as JSON numbers.
        if type(title) is int:
            title = str(title)
        result.append(
            TidalQueueItem(
                title=_media_text(title),
                artist=_media_text(item.get("artist")),
                album=_media_text(item.get("album")),
                duration=_duration_seconds(item.get("duration")),
                image_url=_image_url(item),
                entry_id=_positive_id(item.get("idInQ")),
                track_id=_positive_id(item.get("id")),
                artist_id=_positive_id(item.get("artistId")),
                album_id=_positive_id(item.get("albumId")),
            )
        )
    return tuple(result)


def _positive_id(value: Any) -> int | None:
    return value if type(value) is int and 0 < value <= 2147483647 else None


def _rooms(value: Any) -> frozenset[int]:
    if type(value) is int:
        values: list[Any] = [value]
    elif isinstance(value, str):
        values = [part for part in re.split(r"[,\s]+", value) if part]
    elif isinstance(value, list):
        values = value
    else:
        return frozenset()
    rooms: set[int] = set()
    for room in values:
        try:
            room_id = int(room)
        except (TypeError, ValueError):
            continue
        if room_id > 0:
            rooms.add(room_id)
    return frozenset(rooms)


def tidal_queue_update(raw: Any) -> TidalQueueUpdate | None:
    """Decode one observed TIDAL QueueChanged or DashboardChanged event."""
    if not isinstance(raw, Mapping) or raw.get("evtName") != "OnDataToUI":
        return None
    data = raw.get("data")
    event = data.get("EVENT") if isinstance(data, Mapping) else None
    if not isinstance(event, Mapping):
        return None
    args = event.get("ARGS")
    rooms = _rooms(event.get("ROOMS"))
    if not isinstance(args, Mapping) or not rooms:
        return None
    name = event.get("NAME")
    if name == "QueueChanged":
        index = args.get("NowPlayingIndex")
        return TidalQueueUpdate(
            rooms=rooms,
            index=index if type(index) is int and index >= 0 else None,
            items=_queue_items(args.get("List")),
        )
    if name == "DashboardChanged":
        queue_id = args.get("QueueId")
        buttons = args.get("Items")
        tokens = set(buttons.split()) if isinstance(buttons, str) else set()
        return TidalQueueUpdate(
            rooms=rooms,
            queue_id=queue_id if type(queue_id) is int else None,
            playing=True if "Pause" in tokens else False if "Play" in tokens else None,
            shuffle=True if "ShuffleOff" in tokens else False if "ShuffleOn" in tokens else None,
            repeat=True if "RepeatOff" in tokens else False if "RepeatOn" in tokens else None,
        )
    return None


@dataclass(frozen=True)
class RoomTidalQueue:
    """One room's TIDAL queue state with an estimated track position.

    ``position``/``position_at`` follow Home Assistant's media position model:
    the position in seconds at ``position_at``. They stay None until a track
    start is observed, because Director reports no elapsed time.
    """

    queue_id: int | None = None
    index: int | None = None
    items: tuple[TidalQueueItem, ...] = ()
    playing: bool | None = None
    shuffle: bool | None = None
    repeat: bool | None = None
    position: float | None = None
    position_at: datetime | None = None
    new_queue: bool = False

    @property
    def current(self) -> TidalQueueItem | None:
        if self.index is None or not 0 <= self.index < len(self.items):
            return None
        return self.items[self.index]

    def up_next(self, count: int) -> tuple[TidalQueueItem, ...]:
        if self.current is None:
            return ()
        return self.items[self.index + 1 : self.index + 1 + count]

    def _elapsed(self, now: datetime) -> float | None:
        if self.position is None or self.position_at is None:
            return None
        if self.playing is False:
            return self.position
        return self.position + max(0.0, (now - self.position_at).total_seconds())

    def apply(self, update: TidalQueueUpdate, now: datetime) -> RoomTidalQueue:
        """Return the state after one event received at ``now``."""
        state = self
        if update.queue_id is not None and update.queue_id != state.queue_id:
            # A different queue ID means a new queue; its first track starts
            # with the next QueueChanged. The first ID seen proves nothing.
            state = replace(
                state, queue_id=update.queue_id, new_queue=state.queue_id is not None
            )
        if update.shuffle is not None:
            state = replace(state, shuffle=update.shuffle)
        if update.repeat is not None:
            state = replace(state, repeat=update.repeat)
        if update.playing is not None and update.playing != state.playing:
            # Freeze the estimate on pause and restart the clock on resume.
            state = replace(
                state,
                playing=update.playing,
                position=state._elapsed(now),
                position_at=now if state.position is not None else None,
            )
        if update.items is not None or update.index is not None:
            items = update.items if update.items is not None else state.items
            index = update.index if update.index is not None else state.index
            started = index is not None and (
                state.new_queue
                or (state.index is not None and index != state.index)
                or (update.items is not None and not state.items and index == 0)
            )
            state = replace(
                state,
                items=items,
                index=index,
                new_queue=False if index is not None else state.new_queue,
                position=0.0 if started else state.position,
                position_at=now if started else state.position_at,
            )
        return state
