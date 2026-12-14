"""Offline HA-shape checks for the read-only room media-player entity."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from enum import IntFlag, StrEnum
import importlib
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from custom_components.control4_advanced.transport.commands import UnsupportedCommand

from custom_components.control4_advanced.transport.events import NormalizedEvent
from custom_components.control4_advanced.transport.favorites import (
    RoomTuneInCatalog,
    TuneInFavorite,
)
from custom_components.control4_advanced.transport.playlists import (
    RoomTidalCatalog,
    TidalPlaylist,
)
from custom_components.control4_advanced.transport.sources import RoomSource


class FakeEntity:
    @property
    def unique_id(self):
        return self._attr_unique_id

    @property
    def name(self):
        return self._attr_name

    async def async_added_to_hass(self):
        pass

    async def async_will_remove_from_hass(self):
        pass

    def async_write_ha_state(self):
        self.writes = getattr(self, "writes", 0) + 1


class FakeMediaPlayerEntity(FakeEntity):
    @property
    def media_image_remotely_accessible(self):
        return False

    def get_browse_image_url(
        self, media_content_type, media_content_id, media_image_id=None
    ):
        suffix = f"?media_image_id={media_image_id}" if media_image_id else ""
        return f"/browse-image/{media_content_type}/{media_content_id}{suffix}"

    async def async_get_media_image(self):
        return b"director artwork", "image/jpeg"


class FakeBrowseError(Exception):
    pass


class FakeBrowseMedia:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class FakeSearchMedia:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class FakeMediaClass(StrEnum):
    ALBUM = "album"
    APP = "app"
    CHANNEL = "channel"
    DIRECTORY = "directory"
    PLAYLIST = "playlist"
    TRACK = "track"


class FakeMediaType(StrEnum):
    ALBUM = "album"
    APP = "app"
    APPS = "apps"
    CHANNEL = "channel"
    PLAYLIST = "playlist"
    TRACK = "track"


class FakeMediaPlayerFeature(IntFlag):
    VOLUME_SET = 1
    VOLUME_MUTE = 2
    PLAY = 4
    SELECT_SOURCE = 8
    TURN_OFF = 16
    PAUSE = 32
    STOP = 64
    PREVIOUS_TRACK = 128
    NEXT_TRACK = 256
    GROUPING = 512
    BROWSE_MEDIA = 1024
    PLAY_MEDIA = 2048
    SHUFFLE_SET = 4096
    REPEAT_SET = 262144
    SEARCH_MEDIA = 4194304


class FakeRepeatMode(StrEnum):
    ALL = "all"
    OFF = "off"
    ONE = "one"


class FakeMediaPlayerState(StrEnum):
    ON = "on"
    OFF = "off"
    PLAYING = "playing"
    PAUSED = "paused"
    IDLE = "idle"


class FakeCommands:
    def __init__(self):
        self.volume_supported = True
        self.mute_supported = True
        self.room_volume = AsyncMock()
        self.room_mute = AsyncMock()
        self.room_source = AsyncMock()
        self.room_off = AsyncMock()
        self.room_transport = AsyncMock()
        self.add_rooms_to_session = AsyncMock()
        self.tidal_playlist = AsyncMock()
        self.tidal_queue_select = AsyncMock()
        self.tidal_queue_item_action = AsyncMock()
        self.tidal_get_queue = AsyncMock()
        self.tidal_toggle_repeat = AsyncMock()
        self.tidal_toggle_shuffle = AsyncMock()
        self.tidal_play_browsed = AsyncMock()
        self.tunein_favorite = AsyncMock()
        self.source_supported = True
        self.off_supported = True
        self.transport_supported = {
            "SKIP_REV", "PLAY", "PAUSE", "STOP", "SKIP_FWD",
        }
        self.tidal_shuffle_protocols = {1416}

    def supports_room_volume(self, device_id):
        return device_id == 22 and self.volume_supported

    def supports_room_mute(self, device_id):
        return device_id == 22 and self.mute_supported

    def supports_room_source(self, device_id, experience):
        return device_id in (22, 23) and experience in ("watch", "listen") and self.source_supported

    def supports_room_off(self, device_id):
        return device_id == 22 and self.off_supported

    def supports_room_transport(self, device_id, command):
        return device_id == 22 and command in self.transport_supported

    def supports_tidal_shuffle(self, protocol_id):
        return protocol_id in self.tidal_shuffle_protocols


class FakeSessionCoordinator:
    def __init__(self, groups):
        self.ready = True
        self.room_ids = frozenset((22, 23))
        self.groups = groups
        self.refresh_count = 0
        self.join_after_refresh = False
        self.unjoin_after_refresh = False

    async def refresh(self):
        self.refresh_count += 1
        if self.join_after_refresh and self.refresh_count >= 2:
            self.groups = {22: (22, 23), 23: (22, 23)}
        if self.unjoin_after_refresh and self.refresh_count >= 2:
            self.groups = {22: (22,), 23: (23,)}

    def group_room_ids(self, room_id):
        return self.groups.get(room_id, (room_id,))

    def same_group(self, leader_room_id, members):
        group = set(self.group_room_ids(leader_room_id))
        return set(members).issubset(group)

    def subscribe(self, callback):
        return lambda: None



def ha_stub_modules():
    names = (
        "homeassistant", "homeassistant.components", "homeassistant.components.media_player",
        "homeassistant.config_entries", "homeassistant.core", "homeassistant.exceptions", "homeassistant.helpers",
        "homeassistant.helpers.device_registry", "homeassistant.helpers.entity",
        "homeassistant.helpers.entity_platform",
    )
    modules = {name: ModuleType(name) for name in names}
    for name in ("homeassistant", "homeassistant.components", "homeassistant.helpers"):
        modules[name].__path__ = []
    media = modules["homeassistant.components.media_player"]
    media.MediaPlayerEntity = FakeMediaPlayerEntity
    media.BrowseError = FakeBrowseError
    media.BrowseMedia = FakeBrowseMedia
    media.MediaClass = FakeMediaClass
    media.MediaPlayerEntityFeature = FakeMediaPlayerFeature
    media.MediaPlayerState = FakeMediaPlayerState
    media.MediaType = FakeMediaType
    media.RepeatMode = FakeRepeatMode
    media.SearchMedia = FakeSearchMedia
    media.SearchMediaQuery = SimpleNamespace
    modules["homeassistant.config_entries"].ConfigEntry = type("ConfigEntry", (), {})
    modules["homeassistant.core"].HomeAssistant = type("HomeAssistant", (), {})
    modules["homeassistant.exceptions"].HomeAssistantError = type("HomeAssistantError", (Exception,), {})
    modules["homeassistant.helpers.device_registry"].DeviceInfo = dict
    modules["homeassistant.helpers.entity"].Entity = FakeEntity
    modules["homeassistant.helpers.entity_platform"].AddConfigEntryEntitiesCallback = object
    return modules


class MediaPlayerUITests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.patcher = patch.dict(sys.modules, ha_stub_modules())
        cls.patcher.start()
        cls.media_player = importlib.import_module("custom_components.control4_advanced.media_player")

    @classmethod
    def tearDownClass(cls):
        for name in (
            "custom_components.control4_advanced.media_player",
            "custom_components.control4_advanced.entity",
        ):
            sys.modules.pop(name, None)
        cls.patcher.stop()

    async def asyncSetUp(self):
        self.state = {22: {"is_on": True, "volume_percent": 41.0,
                           "is_muted": False, "volume_device_id": 623}}
        self.items = {
            22: {"id": 22, "name": "Living", "proxy": "roomdevice",
                 "typeName": "room", "roomName": "Living"},
            623: {"id": 623, "proxy": "aswitch", "typeName": "device"},
            1227: {"id": 1227, "proxy": "tv", "typeName": "device"},
        }
        events = SimpleNamespace(subscribe=lambda callback: lambda: None)
        self.live_variables = [{"varName": "POWER_STATE", "value": 1}]
        self.get_variables = AsyncMock(side_effect=lambda room_id: self.live_variables)
        transport = SimpleNamespace(
            rest=SimpleNamespace(
                host="192.168.0.24", get_variables=self.get_variables
            ),
            inventory=SimpleNamespace(items=self.items),
            state=SimpleNamespace(snapshot=lambda device_id: self.state.get(device_id, {}).copy()),
            events=events,
            subscribe_connection=lambda callback: lambda: None,
            connected=True,
            sync_device=AsyncMock(),
            sync_room_source=AsyncMock(),
        )
        self.commands = FakeCommands()
        self.runtime = SimpleNamespace(transport=transport, commands=self.commands,
                                       media_coordinators={22: object()}, media_sources={},
                                       tidal_catalogs={}, tunein_catalogs={},
                                       media_session_coordinator=None,
                                       media_entity_ids={}, tidal_shuffle={},
                                       tidal_queues={})
        self.entry = SimpleNamespace(runtime_data=self.runtime)

    async def test_room_entity_exposes_settled_rest_state_and_narrow_controls(self):
        entities = []
        await self.media_player.async_setup_entry(None, self.entry, entities.extend)
        self.assertEqual(len(entities), 1)
        entity = entities[0]
        self.assertEqual(entity.unique_id, "192.168.0.24_22")
        self.assertEqual(entity.name, "Living")
        self.assertEqual(entity.device_info["suggested_area"], "Living")
        self.assertEqual(entity.extra_state_attributes, {"control4_room_id": 22})
        self.assertEqual(entity.state, FakeMediaPlayerState.IDLE)
        self.assertEqual(entity.volume_level, 0.41)
        self.assertFalse(entity.is_volume_muted)
        self.assertIsNone(entity.media_title)
        self.assertIsNone(entity.media_artist)
        self.assertIsNone(entity.media_album_name)
        self.assertTrue(entity.available)
        self.assertEqual(entity.supported_features,
                         FakeMediaPlayerFeature.VOLUME_SET | FakeMediaPlayerFeature.VOLUME_MUTE
                         | FakeMediaPlayerFeature.TURN_OFF | FakeMediaPlayerFeature.PLAY
                         | FakeMediaPlayerFeature.PAUSE | FakeMediaPlayerFeature.STOP
                         | FakeMediaPlayerFeature.PREVIOUS_TRACK
                         | FakeMediaPlayerFeature.NEXT_TRACK)
        self.assertTrue(entity.assumed_state)
        self.assertFalse(entity._attr_should_poll)

        self.state[22].update({"volume_percent": 40, "is_muted": True})
        await entity._on_event(NormalizedEvent(22, "rest", "snapshot", {
            "volume_percent": 40, "is_muted": True,
        }, "2026-10-04T00:00:00Z", True, {}))
        self.assertEqual(entity.writes, 1)
        self.assertEqual(entity.volume_level, 0.4)
        self.assertTrue(entity.is_volume_muted)

    async def test_setup_exposes_source_room_without_supported_volume(self):
        self.items[23] = {
            "id": 23, "name": "Bedroom", "proxy": "roomdevice",
            "typeName": "room", "roomName": "Bedroom",
        }
        self.state[23] = {
            "is_on": False, "selected_source_id": 0, "volume_device_id": 0,
        }
        self.runtime.media_coordinators[23] = object()
        self.runtime.media_sources[23] = (
            RoomSource(623, "listen", "Wiim", "AUDIO_SELECTION", "Listen: Wiim"),
        )
        entities = []
        await self.media_player.async_setup_entry(None, self.entry, entities.extend)
        self.assertEqual([entity.device_id for entity in entities], [22, 23])
        bedroom = entities[1]
        self.assertTrue(bedroom.available)
        self.assertEqual(bedroom.state, FakeMediaPlayerState.OFF)
        self.assertFalse(hasattr(bedroom, "source_list"))
        self.assertEqual(
            bedroom.supported_features,
            FakeMediaPlayerFeature.BROWSE_MEDIA
            | FakeMediaPlayerFeature.PLAY_MEDIA,
        )
        self.assertFalse(
            bedroom.supported_features & FakeMediaPlayerFeature.SELECT_SOURCE
        )

    async def test_browse_and_play_configured_tidal_playlists_from_an_off_room(self):
        evening = TidalPlaylist(
            "Miki", "Evening Mix", "01234567-89ab-cdef-0123-456789abcdef"
        )
        acoustic = TidalPlaylist(
            "Juliane", "Acoustic", "11111111-2222-4333-8444-555555555555"
        )
        self.runtime.media_sources[22] = (
            RoomSource(1417, "listen", "Miki", "AUDIO_SELECTION", "Listen: Miki"),
            RoomSource(
                1366, "listen", "Juliane", "AUDIO_SELECTION", "Listen: Juliane"
            ),
        )
        self.runtime.tidal_catalogs[22] = (
            RoomTidalCatalog(22, 1417, 1416, "Miki", (evening,)),
            RoomTidalCatalog(22, 1366, 1365, "Juliane", (acoustic,)),
        )
        self.state[22].update(is_on=False, selected_source_id=0, volume_device_id=0)
        entity = self.media_player.Control4RoomMediaPlayer(
            self.runtime, self.items[22]
        )

        self.assertEqual(entity.state, FakeMediaPlayerState.OFF)
        self.assertTrue(
            entity.supported_features & FakeMediaPlayerFeature.BROWSE_MEDIA
        )
        self.assertTrue(
            entity.supported_features & FakeMediaPlayerFeature.PLAY_MEDIA
        )
        root = await entity.async_browse_media()
        self.assertEqual(root.title, "Control4")
        self.assertEqual(root.media_class, FakeMediaClass.DIRECTORY)
        self.assertEqual([child.title for child in root.children], ["Listen", "TIDAL"])

        tidal = await entity.async_browse_media(
            self.media_player.TIDAL_ROOT_TYPE,
            root.children[1].media_content_id,
        )
        self.assertEqual([child.title for child in tidal.children], ["Miki", "Juliane"])
        self.assertTrue(all(child.can_expand for child in tidal.children))

        account = await entity.async_browse_media(
            self.media_player.TIDAL_ACCOUNT_TYPE,
            tidal.children[0].media_content_id,
        )
        self.assertEqual(account.title, "Miki")
        self.assertEqual([child.title for child in account.children], ["Evening Mix"])
        playlist_item = account.children[0]
        self.assertEqual(playlist_item.media_content_type, FakeMediaType.PLAYLIST)
        self.assertTrue(playlist_item.can_play)

        async def settle_tidal(_room_id):
            self.state[22].update({"is_on": True, "selected_source_id": 1417})

        self.runtime.transport.sync_device.side_effect = settle_tidal
        await entity.async_play_media(
            playlist_item.media_content_type, playlist_item.media_content_id
        )
        self.commands.tidal_playlist.assert_awaited_once_with(
            1416, 22, evening, shuffle=False
        )
        self.runtime.transport.sync_device.assert_awaited_once_with(22)
        self.assertEqual(entity.extra_state_attributes, {
            "control4_room_id": 22,
            "control4_media_content_type": "playlist",
            "control4_media_content_id": playlist_item.media_content_id,
            "control4_media_title": "Evening Mix",
        })

    async def test_tidal_tabs_browse_through_the_media_service_and_play_albums(self):
        from custom_components.control4_advanced.transport.tidal_browse import TidalBrowseItem

        playlist_id = "21234567-89ab-cdef-0123-456789abcdef"
        evening = TidalPlaylist("Miki", "Evening Mix", "01234567-89ab-cdef-0123-456789abcdef")
        self.runtime.tidal_catalogs[22] = (RoomTidalCatalog(22, 1417, 1416, "Miki", (evening,)),)
        browser = SimpleNamespace(browse=AsyncMock(return_value=(
            TidalBrowseItem("Playlists Created By Me", None, "users/12345678/playlists", "link", None),
            TidalBrowseItem("Ann", "TIDAL", playlist_id, "playlist",
                            "https://resources.tidal.com/images/ddc3953c/640x428.jpg"),
            TidalBrowseItem("Sister Sweetly", "Big Head Todd and The Monsters", "3241699", "album", None),
            TidalBrowseItem("Caroline", "Big Head Todd and The Monsters", "4076352", "track", None),
        )))
        self.runtime.tidal_browser = browser
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])

        root = await entity.async_browse_media()
        tidal = await entity.async_browse_media(
            self.media_player.TIDAL_ROOT_TYPE, root.children[-1].media_content_id)
        account = await entity.async_browse_media(
            self.media_player.TIDAL_ACCOUNT_TYPE, tidal.children[0].media_content_id)
        self.assertEqual([child.title for child in account.children], [
            "Library", "TIDAL Masters", "What's New", "Rising", "Discovery", "Playlists",
            "Genres", "Search", "Evening Mix"])
        self.assertTrue(account.can_search)
        library = account.children[0]
        self.assertEqual(library.media_content_id, "control4_advanced:tidal:22:browse:1417:Library:0::")

        screen = await entity.async_browse_media(library.media_content_type, library.media_content_id)
        browser.browse.assert_awaited_with(1417, 22, tab="Library", depth=0,
                                           item_type=None, item_id=None)
        self.assertEqual([child.title for child in screen.children], [
            "Playlists Created By Me", "Ann", "Sister Sweetly · Big Head Todd and The Monsters",
            "Caroline · Big Head Todd and The Monsters"])
        link, playlist, album, track = screen.children
        self.assertEqual((track.media_content_type, track.can_play, track.can_expand),
                         (FakeMediaType.TRACK, False, False))
        self.assertEqual((link.can_expand, link.can_play), (True, False))
        self.assertEqual(link.media_content_id,
                         "control4_advanced:tidal:22:browse:1417:Library:1:link:users%2F12345678%2Fplaylists")
        self.assertEqual((playlist.media_content_type, playlist.thumbnail),
                         (FakeMediaType.PLAYLIST, "https://resources.tidal.com/images/ddc3953c/640x428.jpg"))
        self.assertEqual((album.media_content_type, album.can_play), (FakeMediaType.ALBUM, True))

        await entity.async_browse_media(link.media_content_type, link.media_content_id)
        browser.browse.assert_awaited_with(1417, 22, tab="Library", depth=1,
                                           item_type="link", item_id="users/12345678/playlists")

        # Browsed albums and playlists start with the driver's programming commands.
        async def settle_tidal(_room_id):
            self.state[22].update({"is_on": True, "selected_source_id": 1417})

        self.runtime.transport.sync_device.side_effect = settle_tidal
        await entity.async_play_media(album.media_content_type, album.media_content_id)
        self.commands.tidal_play_browsed.assert_awaited_once_with(
            1416, 22, "album", "3241699", shuffle=False)
        self.assertEqual(entity.extra_state_attributes["control4_media_title"], "Sister Sweetly")
        self.runtime.tidal_shuffle[22] = True
        await entity.async_play_media(playlist.media_content_type, playlist.media_content_id)
        self.commands.tidal_play_browsed.assert_awaited_with(
            1416, 22, "playlist", playlist_id, shuffle=True)

        # Tampered or unknown IDs never reach Control4.
        for media_type, media_id in (
            (FakeMediaType.PLAYLIST, album.media_content_id),
            (FakeMediaType.ALBUM, "control4_advanced:tidal:22:item:9999:album:3241699"),
            (FakeMediaType.ALBUM, "control4_advanced:tidal:22:item:1417:album:32416x9"),
            (FakeMediaType.ALBUM, "control4_advanced:tidal:22:item:1417:track:4076352"),
        ):
            with self.assertRaises(UnsupportedCommand):
                await entity.async_play_media(media_type, media_id)
        # A tapped song gets a plain message instead of an unexpected-error traceback.
        with self.assertRaisesRegex(sys.modules["homeassistant.exceptions"].HomeAssistantError,
                                    "Play the album or playlist"):
            await entity.async_play_media(track.media_content_type, track.media_content_id)
        self.assertEqual(self.commands.tidal_play_browsed.await_count, 2)
        browser.browse.reset_mock()
        for media_id in ("control4_advanced:tidal:22:browse:1417:Settings:0::",
                         "control4_advanced:tidal:22:browse:1417:Library:1:album:3241699",
                         "control4_advanced:tidal:22:browse:1417:Library:1:link:a%3Ab"):
            with self.assertRaises(FakeBrowseError):
                await entity.async_browse_media(self.media_player.TIDAL_BROWSE_TYPE, media_id)
        browser.browse.assert_not_awaited()

        # No answer from TIDAL is a browse error, not a crash.
        browser.browse.side_effect = TimeoutError
        with self.assertRaises(FakeBrowseError):
            await entity.async_browse_media(library.media_content_type, library.media_content_id)

    async def test_tidal_search_folder_shows_the_last_words_groups(self):
        from custom_components.control4_advanced.transport.tidal_browse import TidalBrowseItem

        self.runtime.tidal_catalogs[22] = (RoomTidalCatalog(22, 1417, 1416, "Miki", ()),)
        browser = SimpleNamespace(browse=AsyncMock(), search=AsyncMock(return_value=(
            TidalBrowseItem("Big Head Todd and The Monsters", None, "15058", "artist", None),
            TidalBrowseItem("Beautiful World", "Big Head Todd and The Monsters", "4076350", "album", None),
            TidalBrowseItem("Bittersweet", "Big Head Todd and The Monsters", "3241708", "track", None),
        )))
        self.runtime.tidal_browser = browser
        self.runtime.tidal_search = None
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        self.assertTrue(entity.supported_features & FakeMediaPlayerFeature.SEARCH_MEDIA)

        folder_id = "control4_advanced:tidal:22:search:1417"
        empty = await entity.async_browse_media(self.media_player.TIDAL_BROWSE_TYPE, folder_id)
        self.assertEqual((empty.title, empty.children, empty.can_search), ("Search", [], True))

        # HA's search box sends the folder it was typed in.
        found = await entity.async_search_media(SimpleNamespace(
            search_query="  Big   Head Todd ", media_content_type=self.media_player.TIDAL_BROWSE_TYPE,
            media_content_id=folder_id))
        self.assertEqual(self.runtime.tidal_search, "Big Head Todd")
        self.assertEqual([group.title for group in found.result],
                         ["Artists", "Albums", "Playlists", "Songs"])
        self.assertEqual(found.result[3].media_content_id,
                         "control4_advanced:tidal:22:search:1417:tracks:Big%20Head%20Todd")
        browser.search.assert_not_awaited()

        folder = await entity.async_browse_media(self.media_player.TIDAL_BROWSE_TYPE, folder_id)
        self.assertEqual(folder.title, "Search: Big Head Todd")
        songs = await entity.async_browse_media(
            self.media_player.TIDAL_BROWSE_TYPE, folder.children[3].media_content_id)
        browser.search.assert_awaited_once_with(1417, 22, "tracks", "Big Head Todd")
        self.assertEqual(songs.title, "Songs: Big Head Todd")
        artist, album, track = songs.children
        self.assertEqual(artist.media_content_id,
                         "control4_advanced:tidal:22:browse:1417:Library:2:artist:15058")
        self.assertTrue(album.can_play)
        self.assertFalse(track.can_play)

        for media_id in (folder_id + ":videos:Todd", folder_id + ":tracks:" + "x" * 61,
                         "control4_advanced:tidal:22:search:9999"):
            with self.assertRaises(FakeBrowseError):
                await entity.async_browse_media(self.media_player.TIDAL_BROWSE_TYPE, media_id)
        # Spaces and line breaks fold to single spaces; control characters are refused.
        for words in ("", "  ", "x" * 61, "a\x00b"):
            with self.assertRaises(FakeBrowseError):
                await entity.async_search_media(SimpleNamespace(
                    search_query=words, media_content_type=None, media_content_id=None))
        self.assertEqual(self.runtime.tidal_search, "Big Head Todd")

        browser.search.side_effect = TimeoutError
        with self.assertRaises(FakeBrowseError):
            await entity.async_browse_media(
                self.media_player.TIDAL_BROWSE_TYPE, folder.children[0].media_content_id)

    async def test_tidal_search_uses_the_account_it_was_typed_in(self):
        self.runtime.tidal_catalogs[22] = (
            RoomTidalCatalog(22, 1417, 1416, "Miki", ()),
            RoomTidalCatalog(22, 1517, 1516, "Ann", ()),
        )
        self.runtime.tidal_browser = SimpleNamespace(browse=AsyncMock(), search=AsyncMock())
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        found = await entity.async_search_media(SimpleNamespace(
            search_query="Todd", media_content_type=self.media_player.TIDAL_BROWSE_TYPE,
            media_content_id="control4_advanced:tidal:22:search:1517"))
        self.assertEqual(found.result[0].media_content_id,
                         "control4_advanced:tidal:22:search:1517:artists:Todd")

    async def test_tidal_links_stop_expanding_at_the_depth_limit(self):
        from custom_components.control4_advanced.transport.tidal_browse import (
            MAX_TIDAL_BROWSE_DEPTH, TidalBrowseItem)

        self.runtime.tidal_catalogs[22] = (RoomTidalCatalog(22, 1417, 1416, "Miki", ()),)
        self.runtime.tidal_browser = SimpleNamespace(browse=AsyncMock(return_value=(
            TidalBrowseItem("More", None, "users/12345678/more", "link", None),)))
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        prefix = "control4_advanced:tidal:22:browse:1417:Library:"
        for depth, expands in ((MAX_TIDAL_BROWSE_DEPTH - 1, True), (MAX_TIDAL_BROWSE_DEPTH, False)):
            screen = await entity.async_browse_media(
                self.media_player.TIDAL_BROWSE_TYPE, f"{prefix}{depth}:link:users%2F12345678%2Fx")
            self.assertEqual(screen.children[0].can_expand, expands)

    async def test_tidal_shuffle_is_remembered_for_the_next_playlist(self):
        evening = TidalPlaylist(
            "Miki", "Evening Mix", "01234567-89ab-cdef-0123-456789abcdef"
        )
        self.runtime.tidal_catalogs[22] = (
            RoomTidalCatalog(22, 1417, 1416, "Miki", (evening,)),
        )
        entity = self.media_player.Control4RoomMediaPlayer(
            self.runtime, self.items[22]
        )
        self.assertTrue(
            entity.supported_features & FakeMediaPlayerFeature.SHUFFLE_SET
        )
        self.assertIs(entity.shuffle, False)

        await entity.async_set_shuffle(True)
        self.assertIs(entity.shuffle, True)
        self.assertEqual(self.runtime.tidal_shuffle, {22: True})
        self.commands.tidal_playlist.assert_not_awaited()
        with self.assertRaises(UnsupportedCommand):
            await entity.async_set_shuffle("on")

        await entity.async_play_media(
            FakeMediaType.PLAYLIST,
            "control4_advanced:tidal:22:playlist:1417:"
            "01234567-89ab-cdef-0123-456789abcdef",
        )
        self.commands.tidal_playlist.assert_awaited_once_with(
            1416, 22, evening, shuffle=True
        )

    async def test_tidal_shuffle_needs_advertised_on(self):
        evening = TidalPlaylist(
            "Miki", "Evening Mix", "01234567-89ab-cdef-0123-456789abcdef"
        )
        entity = self.media_player.Control4RoomMediaPlayer(
            self.runtime, self.items[22]
        )
        # Browsed playlists use SelectPlaylist too, so no configured playlist is needed.
        self.runtime.tidal_catalogs[22] = (
            RoomTidalCatalog(22, 1417, 1416, "Miki", ()),
        )
        self.assertTrue(
            entity.supported_features & FakeMediaPlayerFeature.SHUFFLE_SET
        )
        self.runtime.tidal_catalogs[22] = (
            RoomTidalCatalog(22, 1417, 1416, "Miki", (evening,)),
        )
        self.commands.tidal_shuffle_protocols = set()
        self.assertFalse(
            entity.supported_features & FakeMediaPlayerFeature.SHUFFLE_SET
        )
        self.assertIsNone(entity.shuffle)
        with self.assertRaises(UnsupportedCommand):
            await entity.async_set_shuffle(True)
        self.assertEqual(self.runtime.tidal_shuffle, {})

    async def test_tidal_queue_events_add_up_next_position_pause_and_shuffle(self):
        def tidal_event(name, args, rooms=22, device_id=1417):
            return NormalizedEvent(device_id, "websocket", "OnDataToUI", {},
                                   "2026-12-09T18:52:19Z", False, {
                "evtName": "OnDataToUI", "iddevice": device_id,
                "data": {"EVENT": {"ROOMS": rooms, "NAME": name, "ARGS": args}},
            })

        def track(title, duration, entry_id=None):
            item = {"title": title, "artist": "Band", "duration": duration, "image_list": [
                {"width": 320, "height": 320,
                 "$t": f"http://resources.tidal.com/images/{title}/320x320.jpg"}]}
            if entry_id is not None:
                item.update(idInQ=entry_id, id=entry_id * 100, artistId=7, albumId=entry_id * 10)
            return item

        def dashboard(items, queue_id):
            return tidal_event("DashboardChanged", {"QueueId": queue_id, "Items": items})

        self.items[100002] = {
            "id": 100002, "name": "Digital Media", "proxy": "control4_digitalaudio",
            "filename": "control4_digitalaudio.c4i", "typeName": "device",
        }
        self.runtime.media_sources[22] = (
            RoomSource(346, "watch", "Plex", "VIDEO_SELECTION", "Watch: Plex"),
            RoomSource(1417, "listen", "Miki", "AUDIO_SELECTION", "Listen: Miki"),
            RoomSource(100002, "listen", "Digital Media", "DIGITAL_AUDIO_CLIENT",
                       "Listen: Digital Media"),
        )
        self.runtime.tidal_catalogs[22] = (
            RoomTidalCatalog(22, 1417, 1416, "Miki", ()),
        )
        self.state[22].update(is_on=True, selected_source_id=1417)
        entity = self.media_player.Control4RoomMediaPlayer(
            self.runtime, self.items[22]
        )
        self.assertIsNone(entity.media_duration)
        self.assertNotIn("control4_up_next", entity.extra_state_attributes)

        # Playing TIDAL without a track list (as after a restart) asks for it
        # once with GetQueue (observed 2026-12-10); the reply is a QueueChanged.
        await entity._on_event(dashboard("ShuffleOff SkipRev Pause SkipFwd", 1))
        await entity._on_event(dashboard("ShuffleOff SkipRev Pause SkipFwd", 2))
        await asyncio.sleep(0)
        self.commands.tidal_get_queue.assert_awaited_once_with(1417, 22)
        await entity._on_event(tidal_event("QueueChanged", {
            "NowPlayingIndex": 0,
            "List": {"item": [track("One", "3:10", 11), track("Two", "4:00", 12),
                              track("Three", "2:00", 13)]},
        }))
        self.assertEqual(entity.state, FakeMediaPlayerState.PLAYING)
        self.assertEqual(entity.media_duration, 190)
        self.assertEqual(entity.media_position, 0.0)
        self.assertIsNotNone(entity.media_position_updated_at)
        attributes = entity.extra_state_attributes
        self.assertIs(attributes["control4_tidal_shuffle_active"], True)

        # Repeat follows the app's Repeat button; set it only flips when it must.
        self.assertIsNone(entity.repeat)
        self.assertFalse(entity.supported_features & FakeMediaPlayerFeature.REPEAT_SET)
        await entity._on_event(dashboard("ShuffleOff SkipRev Pause SkipFwd RepeatOn", 2))
        self.assertEqual(entity.repeat, FakeRepeatMode.OFF)
        self.assertTrue(entity.supported_features & FakeMediaPlayerFeature.REPEAT_SET)
        await entity.async_set_repeat(FakeRepeatMode.OFF)
        self.commands.tidal_toggle_repeat.assert_not_awaited()
        await entity.async_set_repeat(FakeRepeatMode.ALL)
        self.commands.tidal_toggle_repeat.assert_awaited_once_with(1417, 22)
        with self.assertRaises(sys.modules["homeassistant.exceptions"].HomeAssistantError):
            await entity.async_set_repeat("sometimes")
        await entity._on_event(dashboard("ShuffleOff SkipRev Pause SkipFwd RepeatOff", 2))
        self.assertEqual(entity.repeat, FakeRepeatMode.ALL)
        await entity.async_set_repeat(FakeRepeatMode.ALL)
        self.commands.tidal_toggle_repeat.assert_awaited_once()
        # While TIDAL plays, shuffle is the queue's own and flips it only when it must.
        self.assertIs(entity.shuffle, True)
        self.assertTrue(entity.supported_features & FakeMediaPlayerFeature.SHUFFLE_SET)
        await entity.async_set_shuffle(True)
        self.commands.tidal_toggle_shuffle.assert_not_awaited()
        await entity.async_set_shuffle(False)
        self.commands.tidal_toggle_shuffle.assert_awaited_once_with(1417, 22)
        # HA's repeat button sends "one" after "all": that turns repeat off.
        await entity.async_set_repeat(FakeRepeatMode.ONE)
        self.assertEqual(self.commands.tidal_toggle_repeat.await_count, 2)
        await entity._on_event(dashboard("ShuffleOff SkipRev Pause SkipFwd RepeatOn", 2))
        await entity.async_set_repeat(FakeRepeatMode.ONE)
        self.assertEqual(self.commands.tidal_toggle_repeat.await_count, 3)

        self.assertEqual(
            (attributes["control4_queue_position"], attributes["control4_queue_length"]),
            (1, 3),
        )
        self.assertEqual(attributes["control4_queue_entry_id"], 11)
        self.assertEqual(attributes["control4_tidal_track_id"], 1100)
        self.assertEqual(attributes["control4_up_next"], [
            {"title": "Two", "artist": "Band", "duration": 240,
             "image": "http://resources.tidal.com/images/Two/320x320.jpg", "entry_id": 12,
             "track_id": 1200},
            {"title": "Three", "artist": "Band", "duration": 120,
             "image": "http://resources.tidal.com/images/Three/320x320.jpg", "entry_id": 13,
             "track_id": 1300},
        ])
        await asyncio.sleep(0)
        self.commands.tidal_get_queue.assert_awaited_once()

        # Playing a queued track jumps to its queue entry (observed 2026-12-10);
        # only entries of the room's current TIDAL queue are accepted.
        queue_item = self.media_player.TIDAL_QUEUE_ITEM_TYPE
        await entity.async_play_media(queue_item, "13")
        self.commands.tidal_queue_select.assert_awaited_once_with(1417, 22, 13)
        for media_id in ("14", "x", "-13", "13.0", ""):
            with self.assertRaises(UnsupportedCommand):
                await entity.async_play_media(queue_item, media_id)
        self.commands.tidal_queue_select.assert_awaited_once()

        # The item's other actions send its track, artist and album IDs (observed 2026-12-10).
        for media_type, action in (("control4_tidal_queue_remove", "RemoveFromQueue"),
                                   ("control4_tidal_track_radio", "TrackRadio"),
                                   ("control4_tidal_artist_radio", "ArtistRadio")):
            await entity.async_play_media(media_type, "13")
            self.commands.tidal_queue_item_action.assert_awaited_with(1417, 22, action, 13, 1300, 7, 130)
            with self.assertRaises(UnsupportedCommand):
                await entity.async_play_media(media_type, "14")
        self.assertEqual(self.commands.tidal_queue_item_action.await_count, 3)
        self.commands.tidal_queue_select.assert_awaited_once()

        # Other rooms, other items and unrelated TIDAL events change nothing.
        await entity._on_event(tidal_event("QueueChanged", {"NowPlayingIndex": 2}, rooms=23))
        await entity._on_event(tidal_event("QueueChanged", {"NowPlayingIndex": 2}, device_id=9999))
        await entity._on_event(tidal_event("ProgressChanged", {"offset": 0, "length": 0}))
        self.assertEqual(entity.extra_state_attributes["control4_queue_position"], 1)

        await entity._on_event(dashboard("ShuffleOff SkipRev Play SkipFwd", 2))
        self.assertEqual(entity.state, FakeMediaPlayerState.PAUSED)
        await entity._on_event(tidal_event("QueueChanged", {"NowPlayingIndex": 1}))
        self.assertEqual((entity.media_duration, entity.media_position), (240, 0.0))
        self.assertEqual(
            [item["title"] for item in entity.extra_state_attributes["control4_up_next"]],
            ["Three"],
        )

        # Up next lists at most 50 tracks and stays out of the recorder.
        await entity._on_event(tidal_event("QueueChanged", {
            "NowPlayingIndex": 0,
            "List": {"item": [track(f"T{i}", "3:00") for i in range(60)]},
        }))
        up_next = entity.extra_state_attributes["control4_up_next"]
        self.assertEqual((len(up_next), up_next[0]["title"], up_next[-1]["title"]),
                         (50, "T1", "T50"))
        self.assertIn(
            "control4_up_next",
            self.media_player.Control4RoomMediaPlayer._unrecorded_attributes,
        )
        await entity._on_event(tidal_event("QueueChanged", {
            "NowPlayingIndex": 1,
            "List": {"item": [track("One", "3:10"), track("Two", "4:00"), track("Three", "2:00")]},
        }))

        # A room joining the group hears only the index under a new queue ID;
        # it shows the list of the room that started the queue.
        self.items[23] = {"id": 23, "name": "Garage", "proxy": "roomdevice",
                          "typeName": "room", "roomName": "Garage"}
        self.state[23] = {"is_on": True, "selected_source_id": 1417}
        self.runtime.media_sources[23] = self.runtime.media_sources[22]
        self.runtime.tidal_catalogs[23] = (RoomTidalCatalog(23, 1417, 1416, "Miki", ()),)
        garage = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[23])
        for joined in (
            dashboard("ShuffleOff SkipRev Play SkipFwd", 3),
            tidal_event("QueueChanged", {"NowPlayingIndex": 1}),
        ):
            joined.raw["data"]["EVENT"]["ROOMS"] = "22,23"
            await garage._on_event(joined)
            await entity._on_event(joined)
        self.assertEqual((garage.state, garage.media_duration), (FakeMediaPlayerState.PAUSED, 240))
        self.assertEqual(garage.extra_state_attributes["control4_queue_position"], 2)
        self.assertEqual(entity.extra_state_attributes["control4_queue_position"], 2)
        self.assertEqual(
            (garage.media_position, garage.media_position_updated_at),
            (entity.media_position, entity.media_position_updated_at),
        )

        # If the first room leaves, the joined room follows its own index.
        await garage._on_event(tidal_event("QueueChanged", {"NowPlayingIndex": 2}, rooms=23))
        self.assertEqual(entity.extra_state_attributes["control4_queue_position"], 2)
        self.assertEqual(garage.extra_state_attributes["control4_queue_position"], 3)
        # These test tracks carry no idInQ.
        self.assertIsNone(garage.extra_state_attributes["control4_queue_entry_id"])
        self.assertEqual((garage.media_duration, garage.media_position), (120, 0.0))
        self.assertEqual(garage.extra_state_attributes["control4_up_next"], [])

        # A different queue ID shares nothing.
        self.runtime.tidal_queues[22] = replace(self.runtime.tidal_queues[22], queue_id=4)
        self.assertIsNone(garage.media_duration)

        # TIDAL usually plays through Control4's Digital Media route.
        self.state[22].update(selected_source_id=100002, playing_audio_source_id=1417)
        self.assertEqual(entity.state, FakeMediaPlayerState.PAUSED)
        self.assertEqual(entity.media_duration, 240)
        self.state[22]["playing_audio_source_id"] = 623
        self.assertEqual(entity.state, FakeMediaPlayerState.PLAYING)
        self.assertIsNone(entity.media_duration)

        # Showing Now Playing on the room TV selects the controller's own
        # output (observed 2026-12-09); the audio source keeps playing.
        self.items[12] = {
            "id": 12, "name": "Primary EA-3", "proxy": "controller",
            "filename": "controller.c4i", "typeName": "device",
        }
        self.state[22].update(selected_source_id=12, playing_audio_source_id=1417)
        self.assertEqual(entity.source, "Listen: Miki")
        self.assertEqual(entity.media_duration, 240)
        self.state[22]["playing_audio_source_id"] = 0
        self.assertIsNone(entity.source)
        self.assertIsNone(entity.media_duration)
        self.items[12]["proxy"] = "receiver"
        self.state[22]["playing_audio_source_id"] = 1417
        self.assertIsNone(entity.source)

        # Feedback applies only while the room plays its TIDAL source.
        self.state[22].update(selected_source_id=346, playing_audio_source_id=0)
        with self.assertRaises(UnsupportedCommand):
            await entity.async_play_media(self.media_player.TIDAL_QUEUE_ITEM_TYPE, "13")
        self.assertEqual(entity.state, FakeMediaPlayerState.PLAYING)
        self.assertIsNone(entity.media_duration)
        self.assertIsNone(entity.media_position)
        self.assertNotIn("control4_up_next", entity.extra_state_attributes)
        self.assertNotIn("control4_tidal_shuffle_active", entity.extra_state_attributes)

    async def test_browse_does_not_show_empty_tidal_playlist_folder(self):
        self.runtime.media_sources[22] = (
            RoomSource(1417, "listen", "Miki", "AUDIO_SELECTION", "Listen: Miki"),
        )
        self.runtime.tidal_catalogs[22] = (
            RoomTidalCatalog(22, 1417, 1416, "Miki", ()),
        )
        entity = self.media_player.Control4RoomMediaPlayer(
            self.runtime, self.items[22]
        )
        root = await entity.async_browse_media()
        self.assertEqual([child.title for child in root.children], ["Listen"])

    async def test_browse_and_play_reject_unconfigured_tidal_ids(self):
        playlist = TidalPlaylist(
            "Miki", "Evening Mix", "01234567-89ab-cdef-0123-456789abcdef"
        )
        self.runtime.tidal_catalogs[22] = (
            RoomTidalCatalog(22, 1417, 1416, "Miki", (playlist,)),
        )
        entity = self.media_player.Control4RoomMediaPlayer(
            self.runtime, self.items[22]
        )
        with self.assertRaises(FakeBrowseError):
            await entity.async_browse_media(
                self.media_player.TIDAL_ACCOUNT_TYPE,
                "control4_advanced:tidal:22:account:9999",
            )
        with self.assertRaises(UnsupportedCommand):
            await entity.async_play_media(
                FakeMediaType.PLAYLIST,
                "control4_advanced:tidal:22:playlist:1417:not-configured",
            )
        self.commands.tidal_playlist.assert_not_awaited()

    async def test_browse_and_play_configured_tunein_favorites(self):
        klassik = TuneInFavorite(
            "TuneIn", "Klassik Radio", "Station/s25028"
        )
        rock = TuneInFavorite(
            "TuneIn", "Rock Classics", "Station/s258089"
        )
        self.runtime.tunein_catalogs[22] = (
            RoomTuneInCatalog(
                22, 92, 91, "TuneIn Premium", (klassik, rock)
            ),
        )
        entity = self.media_player.Control4RoomMediaPlayer(
            self.runtime, self.items[22]
        )

        root = await entity.async_browse_media()
        self.assertEqual([child.title for child in root.children], ["TuneIn"])
        tunein = await entity.async_browse_media(
            self.media_player.TUNEIN_ROOT_TYPE,
            root.children[0].media_content_id,
        )
        self.assertEqual([child.title for child in tunein.children], ["TuneIn Premium"])
        source = await entity.async_browse_media(
            self.media_player.TUNEIN_SOURCE_TYPE,
            tunein.children[0].media_content_id,
        )
        self.assertEqual(
            [child.title for child in source.children],
            ["Klassik Radio", "Rock Classics"],
        )
        favorite_item = source.children[0]
        self.assertEqual(favorite_item.media_class, FakeMediaClass.CHANNEL)
        self.assertEqual(favorite_item.media_content_type, FakeMediaType.CHANNEL)
        self.assertTrue(favorite_item.can_play)

        async def settle_tunein(_room_id):
            self.state[22].update({"is_on": True, "selected_source_id": 92})

        self.runtime.transport.sync_device.side_effect = settle_tunein
        await entity.async_play_media(
            favorite_item.media_content_type, favorite_item.media_content_id
        )
        self.commands.tunein_favorite.assert_awaited_once_with(91, 22, klassik)
        self.runtime.transport.sync_device.assert_awaited_once_with(22)
        self.assertEqual(entity.extra_state_attributes, {
            "control4_room_id": 22,
            "control4_media_content_type": "channel",
            "control4_media_content_id": favorite_item.media_content_id,
            "control4_media_title": "Klassik Radio",
        })

        with self.assertRaises(UnsupportedCommand):
            await entity.async_play_media(
                FakeMediaType.CHANNEL,
                "control4_advanced:tunein:22:station:92:Station/s99999",
            )
        self.commands.tunein_favorite.assert_awaited_once()

    async def test_volume_feedback_stays_at_target_until_director_confirms(self):
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        await entity.async_set_volume_level(0.425)
        await entity.async_mute_volume(True)
        self.commands.room_volume.assert_awaited_once_with(22, 43)
        self.commands.room_mute.assert_awaited_once_with(22, True)
        self.assertEqual(entity.volume_level, 0.43)
        self.assertTrue(entity.is_volume_muted)

        self.state[22]["volume_percent"] = 41
        await entity._on_event(NormalizedEvent(22, "rest", "snapshot", {
            "volume_percent": 41,
        }, "2026-10-04T00:00:00Z", True, {}))
        self.assertEqual(entity.volume_level, 0.43)
        self.assertTrue(entity.is_volume_muted)

        self.state[22]["volume_percent"] = 43
        await entity._on_event(NormalizedEvent(22, "rest", "snapshot", {
            "volume_percent": 43,
        }, "2026-10-04T00:00:01Z", True, {}))
        self.assertEqual(entity.volume_level, 0.43)
        self.assertIsNone(entity._pending_volume_level)
        self.assertTrue(entity.is_volume_muted)

        self.state[22]["is_muted"] = True
        await entity._on_event(NormalizedEvent(22, "rest", "snapshot", {
            "is_muted": True,
        }, "2026-10-04T00:00:02Z", True, {}))
        self.assertTrue(entity.is_volume_muted)
        self.assertIsNone(entity._pending_volume_muted)
        for value in (-0.1, 1.1, float("nan"), True):
            with self.assertRaises(UnsupportedCommand):
                await entity.async_set_volume_level(value)
        self.commands.room_volume.assert_awaited_once()

        with self.assertRaises(UnsupportedCommand):
            await entity.async_mute_volume(1)
        self.commands.room_mute.assert_awaited_once()

    async def test_failed_volume_command_restores_confirmed_feedback(self):
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        self.commands.room_volume.side_effect = UnsupportedCommand("failed")
        with self.assertRaises(UnsupportedCommand):
            await entity.async_set_volume_level(0.05)
        self.assertEqual(entity.volume_level, 0.41)
        self.assertIsNone(entity._pending_volume_level)

    async def test_failed_mute_command_restores_confirmed_feedback(self):
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        self.commands.room_mute.side_effect = UnsupportedCommand("failed")
        with self.assertRaises(UnsupportedCommand):
            await entity.async_mute_volume(True)
        self.assertFalse(entity.is_volume_muted)
        self.assertIsNone(entity._pending_volume_muted)

    async def test_room_off_uses_advertised_command_and_rest_confirmation(self):
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])

        async def settle(room_id):
            self.assertEqual(room_id, 22)
            self.assertEqual(entity.state, FakeMediaPlayerState.IDLE)
            self.state[22].update({"is_on": False, "selected_source_id": 0,
                                   "volume_device_id": 0})

        self.runtime.transport.sync_device.side_effect = settle
        await entity.async_turn_off()
        self.commands.room_off.assert_awaited_once_with(22)
        self.runtime.transport.sync_device.assert_awaited_once_with(22)
        self.assertEqual(entity.state, FakeMediaPlayerState.OFF)
        self.assertFalse(entity.supported_features & FakeMediaPlayerFeature.TURN_OFF)

        with self.assertRaises(UnsupportedCommand):
            await entity.async_turn_off()
        self.commands.room_off.assert_awaited_once()

        self.state[22]["is_on"] = True
        self.commands.off_supported = False
        with self.assertRaises(UnsupportedCommand):
            await entity.async_turn_off()
        self.commands.room_off.assert_awaited_once()

    async def test_features_vanish_when_metadata_is_missing(self):
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        self.commands.volume_supported = False
        self.assertEqual(entity.supported_features,
                         FakeMediaPlayerFeature.VOLUME_MUTE | FakeMediaPlayerFeature.TURN_OFF
                         | FakeMediaPlayerFeature.PLAY | FakeMediaPlayerFeature.PAUSE
                         | FakeMediaPlayerFeature.STOP | FakeMediaPlayerFeature.PREVIOUS_TRACK
                         | FakeMediaPlayerFeature.NEXT_TRACK)
        self.commands.mute_supported = False
        self.assertEqual(entity.supported_features,
                         FakeMediaPlayerFeature.TURN_OFF | FakeMediaPlayerFeature.PLAY
                         | FakeMediaPlayerFeature.PAUSE | FakeMediaPlayerFeature.STOP
                         | FakeMediaPlayerFeature.PREVIOUS_TRACK
                         | FakeMediaPlayerFeature.NEXT_TRACK)
        self.commands.off_supported = False
        self.assertEqual(entity.supported_features,
                         FakeMediaPlayerFeature.PLAY | FakeMediaPlayerFeature.PAUSE
                         | FakeMediaPlayerFeature.STOP | FakeMediaPlayerFeature.PREVIOUS_TRACK
                         | FakeMediaPlayerFeature.NEXT_TRACK)
        self.commands.transport_supported.clear()
        self.assertEqual(entity.supported_features, 0)
        self.assertFalse(entity.assumed_state)

    async def test_native_playback_controls_are_stateless_and_live_guarded(self):
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        await entity.async_media_play()
        await entity.async_media_pause()
        await entity.async_media_stop()
        await entity.async_media_previous_track()
        await entity.async_media_next_track()
        self.assertEqual(self.get_variables.await_count, 5)
        self.assertEqual(
            [call.args for call in self.commands.room_transport.await_args_list],
            [
                (22, "PLAY"), (22, "PAUSE"), (22, "STOP"),
                (22, "SKIP_REV"), (22, "SKIP_FWD"),
            ],
        )
        self.assertEqual(entity.state, FakeMediaPlayerState.IDLE)
        self.assertEqual(self.runtime.transport.sync_room_source.await_count, 2)

        self.live_variables = [{"varName": "POWER_STATE", "value": 0}]
        with self.assertRaises(UnsupportedCommand):
            await entity.async_media_play()
        self.assertEqual(self.commands.room_transport.await_count, 5)

        self.state[22]["is_on"] = False
        self.live_variables = [{"varName": "POWER_STATE", "value": 1}]
        self.assertFalse(entity.assumed_state)
        self.assertFalse(
            entity.supported_features
            & (
                FakeMediaPlayerFeature.PLAY
                | FakeMediaPlayerFeature.PAUSE
                | FakeMediaPlayerFeature.STOP
                | FakeMediaPlayerFeature.PREVIOUS_TRACK
                | FakeMediaPlayerFeature.NEXT_TRACK
            )
        )
        with self.assertRaises(UnsupportedCommand):
            await entity.async_media_pause()
        self.assertEqual(self.get_variables.await_count, 6)

    async def test_current_media_labels_and_proxied_artwork_are_exposed(self):
        self.state[22].update({
            "media_title": "Tender Surrender",
            "media_artist": "Steve Vai",
            "media_album_name": "Alien Love Secrets",
            "media_image_url": "https://private.invalid/art",
        })
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        self.assertEqual(entity.media_title, "Tender Surrender")
        self.assertEqual(entity.media_artist, "Steve Vai")
        self.assertEqual(entity.media_album_name, "Alien Love Secrets")
        self.assertEqual(entity.media_image_url, "https://private.invalid/art")
        self.assertFalse(entity.media_image_remotely_accessible)
        self.assertEqual(
            await entity.async_get_media_image(),
            (b"director artwork", "image/jpeg"),
        )

    async def test_selected_source_is_title_fallback_when_media_info_is_empty(self):
        apple_tv = RoomSource(
            509, "watch", "Apple TV", "VIDEO_SELECTION", "Watch: Apple TV"
        )
        self.runtime.media_sources[22] = (apple_tv,)
        self.state[22]["selected_source_id"] = 509
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])

        async def executor(function, *args):
            return function(*args)

        entity.hass = SimpleNamespace(async_add_executor_job=executor)
        self.assertEqual(entity.state, FakeMediaPlayerState.PLAYING)
        self.assertEqual(entity.source, "Watch: Apple TV")
        self.assertEqual(entity.media_title, "Apple TV")
        self.assertIsNone(entity.media_artist)
        self.assertIsNone(entity.media_album_name)
        self.assertEqual(
            entity.media_image_url,
            "/browse-image/control4_source_logo/appletv",
        )
        content, content_type = await entity.async_get_media_image()
        self.assertTrue(content.startswith(b"<svg"))
        self.assertEqual(content_type, "image/svg+xml")

        self.state[22]["media_title"] = "A real programme title"
        self.assertEqual(entity.media_title, "A real programme title")

        self.state[22].update({"is_on": False, "media_title": None})
        self.assertIsNone(entity.media_title)
        self.assertIsNone(entity.media_image_url)
        self.assertEqual(await entity.async_get_media_image(), (None, None))

    async def test_source_browser_is_inventory_discovered_and_rest_confirmed(self):
        plex = RoomSource(346, "watch", "Plex", "RF_MINI_APP", "Watch: Plex")
        wiim = RoomSource(623, "listen", "Wiim", "AUDIO_SELECTION", "Listen: Wiim")
        self.runtime.media_sources[22] = (plex, wiim)
        self.state[22]["selected_source_id"] = 346
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        self.assertEqual(entity.state, FakeMediaPlayerState.PLAYING)
        self.assertFalse(hasattr(entity, "source_list"))
        self.assertEqual(entity.source, "Watch: Plex")
        self.assertEqual(entity.extra_state_attributes, {
            "control4_room_id": 22,
            "control4_media_content_type": "app",
            "control4_media_content_id": "control4_advanced:media:22:source:watch:346",
            "control4_media_title": "Watch: Plex",
        })
        self.assertFalse(
            entity.supported_features & FakeMediaPlayerFeature.SELECT_SOURCE
        )
        self.assertTrue(
            entity.supported_features & FakeMediaPlayerFeature.BROWSE_MEDIA
        )
        self.assertTrue(
            entity.supported_features & FakeMediaPlayerFeature.PLAY_MEDIA
        )

        root = await entity.async_browse_media()
        self.assertEqual([child.title for child in root.children], ["Watch", "Listen"])
        self.assertTrue(root.children[0].thumbnail.endswith("/watch"))
        self.assertTrue(root.children[1].thumbnail.endswith("/listen"))
        watch = await entity.async_browse_media(
            self.media_player.SOURCE_GROUP_TYPE,
            root.children[0].media_content_id,
        )
        listen = await entity.async_browse_media(
            self.media_player.SOURCE_GROUP_TYPE,
            root.children[1].media_content_id,
        )
        self.assertEqual([child.title for child in watch.children], ["Plex"])
        self.assertEqual([child.title for child in listen.children], ["Wiim"])
        self.assertTrue(watch.children[0].thumbnail.endswith("/plex"))
        self.assertTrue(listen.children[0].thumbnail.endswith("/wiim"))
        source_item = listen.children[0]
        self.assertEqual(source_item.media_class, FakeMediaClass.APP)
        self.assertEqual(source_item.media_content_type, self.media_player.SOURCE_TYPE)
        self.assertTrue(source_item.can_play)

        async def settle(_room_id):
            self.state[22]["selected_source_id"] = 623

        self.runtime.transport.sync_device.side_effect = settle
        await entity.async_play_media(
            source_item.media_content_type, source_item.media_content_id
        )
        self.commands.room_source.assert_awaited_once_with(22, wiim)
        self.runtime.transport.sync_device.assert_awaited_once_with(22)
        self.assertEqual(entity.source, "Listen: Wiim")
        self.assertEqual(entity.state, FakeMediaPlayerState.PLAYING)
        self.assertEqual(entity.extra_state_attributes, {
            "control4_room_id": 22,
            "control4_media_content_type": "app",
            "control4_media_content_id": source_item.media_content_id,
            "control4_media_title": "Listen: Wiim",
        })
        self.state[22]["is_on"] = False
        await entity._on_event(NormalizedEvent(22, "rest", "snapshot", {
            "is_on": False,
        }, "2026-10-12T00:00:00Z", True, {}))
        self.assertEqual(entity.extra_state_attributes, {"control4_room_id": 22})
        self.state[22]["is_on"] = True
        with self.assertRaises(UnsupportedCommand):
            await entity.async_play_media(
                self.media_player.SOURCE_TYPE,
                "control4_advanced:media:22:source:listen:9999",
            )
        self.commands.room_source.assert_awaited_once()

        # A room without a bound volume endpoint remains usable for choosing
        # a source that can power it on; unavailable volume controls disappear.
        self.state[22].update({"is_on": False, "volume_device_id": 0})
        self.assertTrue(entity.available)
        self.assertEqual(
            entity.supported_features,
            FakeMediaPlayerFeature.BROWSE_MEDIA
            | FakeMediaPlayerFeature.PLAY_MEDIA,
        )

        self.commands.source_supported = False
        self.assertIsNone(entity.source)
        self.assertEqual(entity.supported_features, 0)
        self.assertFalse(entity.available)

    async def test_source_logo_proxy_serves_only_packaged_assets(self):
        entity = self.media_player.Control4RoomMediaPlayer(
            self.runtime, self.items[22]
        )

        async def executor(function, *args):
            return function(*args)

        entity.hass = SimpleNamespace(async_add_executor_job=executor)
        content, content_type = await entity.async_get_browse_image(
            self.media_player.SOURCE_LOGO_TYPE, "netflix"
        )
        self.assertTrue(content.startswith(b"<svg"))
        self.assertEqual(content_type, "image/svg+xml")
        self.assertEqual(
            await entity.async_get_browse_image(
                self.media_player.SOURCE_LOGO_TYPE, "../../secrets"
            ),
            (None, None),
        )
        self.assertEqual(
            await entity.async_get_browse_image("unrelated", "netflix"),
            (None, None),
        )

    async def test_internal_digital_media_is_not_saved_or_shown_as_a_source(self):
        self.items[100002] = {
            "id": 100002,
            "name": "Digital Media",
            "proxy": "control4_digitalaudio",
            "filename": "control4_digitalaudio.c4i",
            "typeName": "device",
        }
        wiim = RoomSource(
            623, "listen", "Wiim", "AUDIO_SELECTION", "Listen: Wiim"
        )
        digital_media = RoomSource(
            100002,
            "listen",
            "Digital Media",
            "DIGITAL_AUDIO_CLIENT",
            "Listen: Digital Media",
        )
        self.runtime.media_sources[22] = (wiim, digital_media)
        self.state[22]["selected_source_id"] = 100002
        entity = self.media_player.Control4RoomMediaPlayer(
            self.runtime, self.items[22]
        )

        self.assertIsNone(entity.source)
        self.assertEqual(
            entity.extra_state_attributes,
            {"control4_room_id": 22},
        )
        root = await entity.async_browse_media()
        listen = await entity.async_browse_media(
            self.media_player.SOURCE_GROUP_TYPE,
            root.children[0].media_content_id,
        )
        self.assertEqual([child.title for child in listen.children], ["Wiim"])

        self.state[22]["playing_audio_source_id"] = 623
        self.assertEqual(entity.source, "Listen: Wiim")
        self.assertEqual(
            entity.extra_state_attributes["control4_media_title"],
            "Listen: Wiim",
        )

        entity._remember_media(
            self.media_player.SOURCE_TYPE,
            entity._source_id(wiim),
            wiim.label,
            wiim.device_id,
        )
        await entity._on_event(
            NormalizedEvent(
                22,
                "rest",
                "snapshot",
                {"selected_source_id": 100002},
                "2026-10-12T00:00:00Z",
                True,
                {},
            )
        )
        self.assertEqual(
            entity.extra_state_attributes["control4_media_title"],
            "Listen: Wiim",
        )

        # Neither does the TV showing the controller's Now Playing screen.
        self.items[12] = {
            "id": 12, "name": "Primary EA-3", "proxy": "controller",
            "filename": "controller.c4i", "typeName": "device",
        }
        await entity._on_event(
            NormalizedEvent(
                22,
                "rest",
                "snapshot",
                {"selected_source_id": 12},
                "2026-10-12T00:00:01Z",
                True,
                {},
            )
        )
        self.assertIsNotNone(entity._remembered_media)

    async def test_native_join_exposes_confirmed_group_members(self):
        self.items[23] = {
            "id": 23, "name": "Bedroom", "proxy": "roomdevice",
            "typeName": "room", "roomName": "Bedroom",
        }
        apple_tv = RoomSource(
            509, "watch", "Apple TV", "VIDEO_SELECTION", "Watch: Apple TV"
        )
        self.runtime.media_sources.update({22: (apple_tv,), 23: (apple_tv,)})
        self.state[22]["selected_source_id"] = 509
        self.state[23] = {"is_on": False, "selected_source_id": 0}
        coordinator = FakeSessionCoordinator({22: (22,), 23: (23,)})
        coordinator.join_after_refresh = True
        self.runtime.media_session_coordinator = coordinator
        self.runtime.media_entity_ids = {
            22: "media_player.living", 23: "media_player.bedroom",
        }
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        entity.entity_id = "media_player.living"
        self.assertTrue(entity.supported_features & FakeMediaPlayerFeature.GROUPING)
        self.assertEqual(entity.group_members, ["media_player.living"])

        with patch.object(self.media_player.asyncio, "sleep", AsyncMock()):
            await entity.async_join_players(["media_player.bedroom"])
        self.commands.add_rooms_to_session.assert_awaited_once_with(22, (23,))
        self.assertEqual(
            entity.group_members,
            ["media_player.living", "media_player.bedroom"],
        )
        self.runtime.transport.sync_room_source.assert_awaited_once_with(23)

        with self.assertRaises(UnsupportedCommand):
            await entity.async_join_players(["media_player.not_control4"])
        self.commands.add_rooms_to_session.assert_awaited_once()

    async def test_empty_join_is_noop_so_ui_can_continue_with_unjoin(self):
        coordinator = FakeSessionCoordinator({22: (22, 23), 23: (22, 23)})
        self.runtime.media_session_coordinator = coordinator
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        await entity.async_join_players([])
        self.commands.add_rooms_to_session.assert_not_awaited()
        self.commands.room_off.assert_not_awaited()

    async def test_off_room_is_advertised_as_available_group_member(self):
        self.items[23] = {
            "id": 23, "name": "Bedroom", "proxy": "roomdevice",
            "typeName": "room", "roomName": "Bedroom",
        }
        apple_tv = RoomSource(
            509, "watch", "Apple TV", "VIDEO_SELECTION", "Watch: Apple TV"
        )
        self.runtime.media_sources.update({22: (apple_tv,), 23: (apple_tv,)})
        self.state[22]["selected_source_id"] = 509
        self.state[23] = {"is_on": False, "selected_source_id": 0}
        coordinator = FakeSessionCoordinator({22: (22,), 23: (23,)})
        self.runtime.media_session_coordinator = coordinator
        self.runtime.media_entity_ids = {
            22: "media_player.living", 23: "media_player.bedroom",
        }
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[23])
        entity.entity_id = "media_player.bedroom"
        self.assertEqual(entity.state, FakeMediaPlayerState.OFF)
        self.assertTrue(entity.supported_features & FakeMediaPlayerFeature.GROUPING)

    async def test_unjoin_turns_off_only_this_room_and_confirms_session(self):
        self.items[23] = {
            "id": 23, "name": "Bedroom", "proxy": "roomdevice",
            "typeName": "room", "roomName": "Bedroom",
        }
        coordinator = FakeSessionCoordinator({22: (22, 23), 23: (22, 23)})
        coordinator.unjoin_after_refresh = True
        self.runtime.media_session_coordinator = coordinator
        self.runtime.media_entity_ids = {
            22: "media_player.living", 23: "media_player.bedroom",
        }
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        entity.entity_id = "media_player.living"

        async def settle(room_id):
            self.assertEqual(room_id, 22)
            self.state[22].update({"is_on": False, "selected_source_id": 0})

        self.runtime.transport.sync_device.side_effect = settle
        with patch.object(self.media_player.asyncio, "sleep", AsyncMock()):
            await entity.async_unjoin_player()
        self.commands.room_off.assert_awaited_once_with(22)
        self.assertEqual(entity.group_members, ["media_player.living"])
        self.assertEqual(entity.state, FakeMediaPlayerState.OFF)

    async def test_tv_binding_exposes_volume_and_incomplete_state_is_unavailable(self):
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        self.state[22]["volume_device_id"] = 1227
        self.assertTrue(entity.available)
        self.assertTrue(
            entity.supported_features & FakeMediaPlayerFeature.VOLUME_SET
        )
        self.assertTrue(
            entity.supported_features & FakeMediaPlayerFeature.VOLUME_MUTE
        )

        async def settle(room_id):
            self.assertEqual(room_id, 22)
            self.state[22]["volume_percent"] = 25
            await entity._on_event(NormalizedEvent(22, "rest", "snapshot", {
                "volume_percent": 25,
            }, "2026-10-12T00:00:00Z", True, {}))

        self.runtime.transport.sync_device.side_effect = settle
        with patch.object(self.media_player.asyncio, "sleep", AsyncMock()):
            await entity.async_set_volume_level(0.25)
            confirmation_task = entity._volume_confirmation_task
            self.assertIsNotNone(confirmation_task)
            await confirmation_task
        self.commands.room_volume.assert_awaited_once_with(22, 25)
        self.runtime.transport.sync_device.assert_awaited_once_with(22)
        self.assertEqual(entity.volume_level, 0.25)
        self.assertIsNone(entity._pending_volume_level)

        self.state[22]["volume_device_id"] = 623
        self.state[22]["is_on"] = False
        self.assertEqual(entity.state, FakeMediaPlayerState.OFF)
        self.assertTrue(entity.available)
        self.state[22].pop("is_muted")
        self.assertFalse(entity.available)
        self.runtime.transport.connected = False
        self.assertFalse(entity.available)

    async def test_state_follows_power_and_selected_source(self):
        entity = self.media_player.Control4RoomMediaPlayer(self.runtime, self.items[22])
        self.assertEqual(entity.state, FakeMediaPlayerState.IDLE)

        for selected in (94, "94"):
            self.state[22]["selected_source_id"] = selected
            expected = (
                FakeMediaPlayerState.PLAYING
                if type(selected) is int
                else FakeMediaPlayerState.IDLE
            )
            self.assertEqual(entity.state, expected)

        self.state[22].update({"is_on": False, "selected_source_id": 94})
        self.assertEqual(entity.state, FakeMediaPlayerState.OFF)

        self.state[22].pop("is_on")
        self.assertIsNone(entity.state)


if __name__ == "__main__":
    unittest.main()
