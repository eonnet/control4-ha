from __future__ import annotations

import asyncio
import unittest

from custom_components.control4_advanced.transport.events import NormalizedEvent
from custom_components.control4_advanced.transport.tidal_browse import (
    TidalBrowseItem,
    TidalBrowser,
    tidal_browse_items,
    tidal_browse_reply,
)

PLAYLIST = "21234567-89ab-cdef-0123-456789abcdef"


def reply(sequence, data, navigator_id="control4_advanced"):
    return NormalizedEvent(216, "websocket", "OnDataToUI", {}, "2026-12-10T20:25:23Z", False, {
        "evtName": "OnDataToUI", "iddevice": 216,
        "data": {"RESPONSE": {"NAVID": navigator_id, "SEQ": sequence, "DATA": data}},
    })


class FakeCommands:
    def __init__(self, answer=None):
        self.sequence = 40
        self.sent = []
        self.answer = answer

    def next_tidal_sequence(self):
        self.sequence += 1
        return self.sequence

    async def tidal_browse(self, source_id, room_id, sequence, args):
        self.sent.append((source_id, room_id, sequence, args))
        if self.answer is not None:
            # Director's reply can arrive before the REST call returns.
            await self.browser.on_event(reply(sequence, self.answer))
        return {}


class TidalBrowseParsingTests(unittest.TestCase):
    def test_items_keep_links_playlists_and_albums_with_valid_ids(self) -> None:
        items = tidal_browse_items({"List": {"length": 6, "item": [
            {"title": "Playlists Created By Me", "id": "users/12345678/playlists",
             "default_action": "SelectItem", "isLink": True, "itemType": "link"},
            {"title": "Ann", "id": PLAYLIST, "itemType": "playlist", "subtitle": "TIDAL",
             "image": "http://resources.tidal.com/images/ddc3953c/640x428.jpg"},
            {"title": "Beautiful World", "id": 4076350, "itemType": "album",
             "subtitle": "Big Head Todd and The Monsters"},
            {"title": "Big Head Todd and The Monsters", "id": 15058, "itemType": "artist"},
            {"title": "Jazz", "id": "Jazz", "itemType": "genre",
             "image": "https://example.com/not-tidal.jpg"},
            {"title": "Caroline", "id": 4076352, "itemType": "track",
             "artist": "Big Head Todd and The Monsters", "albumId": 4076350},
            {"title": 2099, "id": 581748082, "itemType": "track", "artist": "Leopold Ross"},
        ]}})
        self.assertEqual(items, (
            TidalBrowseItem("Playlists Created By Me", None, "users/12345678/playlists", "link", None),
            TidalBrowseItem("Ann", "TIDAL", PLAYLIST, "playlist",
                            "https://resources.tidal.com/images/ddc3953c/640x428.jpg"),
            TidalBrowseItem("Beautiful World", "Big Head Todd and The Monsters", "4076350", "album", None),
            TidalBrowseItem("Big Head Todd and The Monsters", None, "15058", "artist", None),
            TidalBrowseItem("Jazz", None, "Jazz", "genre", None),
            TidalBrowseItem("Caroline", "Big Head Todd and The Monsters", "4076352", "track", None),
            # Numeric titles arrive as JSON numbers (2026-12-10).
            TidalBrowseItem("2099", "Leopold Ross", "581748082", "track", None),
        ))
        # Tracks are listed but neither open nor play.
        self.assertEqual([(i.can_expand, i.can_play) for i in items],
                         [(True, False), (False, True), (False, True), (True, False), (True, False),
                          (False, False), (False, False)])

    def test_items_with_bad_ids_or_types_are_dropped(self) -> None:
        items = tidal_browse_items({"List": {"item": [
            {"title": "Bad playlist", "id": "not-a-uuid", "itemType": "playlist"},
            {"title": "Bad album", "id": "4076350x", "itemType": "album"},
            {"title": "Bad track", "id": "track-1", "itemType": "track"},
            {"title": "Video", "id": 1234, "itemType": "video"},
            {"title": "Odd link", "id": "../../etc", "itemType": "link"},
            {"title": "Colon", "id": "users:1", "itemType": "link"},
            {"title": "No type", "id": "x"},
            {"id": "users/1/playlists", "itemType": "link"},
        ]}})
        self.assertEqual(items, ())
        self.assertIsNone(tidal_browse_items({"NextScreen": "ListScreen"}))
        self.assertIsNone(tidal_browse_items(""))

    def test_reply_matches_only_this_navigator(self) -> None:
        self.assertEqual(tidal_browse_reply(reply(7, {"List": {}}).raw, "control4_advanced"),
                         (7, {"List": {}}))
        self.assertIsNone(tidal_browse_reply(reply(7, {}, "app").raw, "control4_advanced"))
        self.assertIsNone(tidal_browse_reply({"evtName": "OnDataToUI", "data": {"EVENT": {}}},
                                             "control4_advanced"))


class TidalBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_browse_sends_the_screen_and_returns_the_matching_reply(self) -> None:
        commands = FakeCommands({"List": {"item": [
            {"title": "Ann", "id": PLAYLIST, "itemType": "playlist"}]}})
        browser = commands.browser = TidalBrowser(commands, "control4_advanced")
        await browser.on_event(reply(41, {"List": {"item": []}}, "someone-else"))

        items = await browser.browse(216, 10, tab="Library", depth=1,
                                     item_type="link", item_id="users/12345678/playlists")
        self.assertEqual([item.title for item in items], ["Ann"])
        self.assertEqual(commands.sent, [(216, 10, 41, (
            ("id", "users/12345678/playlists"), ("itemType", "link"),
            ("screenId", "ListScreen"), ("tabId", "Library"), ("screenDepth", "1"),
        ))])

        await browser.browse(216, 10, tab="Genres", depth=0)
        self.assertEqual(commands.sent[-1][3], (
            ("screenId", "GenresScreen"), ("tabId", "Genres"), ("screenDepth", "0")))
        await browser.browse(216, 10, tab="Library", depth=2, item_type="artist", item_id="15058")
        self.assertIn(("screenId", "CollectionScreen"), commands.sent[-1][3])

    async def test_search_sends_only_the_apps_three_args(self) -> None:
        commands = FakeCommands({"Collection": {"id": "search/tracks"}, "List": {"length": 225, "item": [
            {"title": "Bittersweet", "id": 3241708, "itemType": "track", "artist": "Big Head Todd"}]}})
        browser = commands.browser = TidalBrowser(commands, "control4_advanced")
        items = await browser.search(216, 10, "tracks", "Big Head Todd")
        self.assertEqual([item.title for item in items], ["Bittersweet"])
        self.assertEqual(commands.sent[0][3], (
            ("id", "search/tracks"), ("filter", "tracks"), ("search", "Big Head Todd")))
        for search_filter, words in (("videos", "x"), ("tracks", ""), ("tracks", " padded"),
                                     ("tracks", "x" * 61), ("tracks", "a\tb")):
            with self.assertRaises(ValueError):
                await browser.search(216, 10, search_filter, words)
        self.assertEqual(len(commands.sent), 1)

    async def test_browse_times_out_and_refuses_unknown_screens(self) -> None:
        commands = FakeCommands()
        browser = commands.browser = TidalBrowser(commands, "control4_advanced")
        with self.assertRaises(TimeoutError):
            await browser.browse(216, 10, tab="Library", depth=0, timeout=0.01)
        # A late reply for a request that timed out is ignored.
        await browser.on_event(reply(41, {"List": {"item": []}}))

        for kwargs in ({"tab": "Settings", "depth": 0},
                       {"tab": "Library", "depth": 99},
                       {"tab": "Library", "depth": 1, "item_type": "album", "item_id": "4076350"},
                       {"tab": "Library", "depth": 1, "item_type": "link", "item_id": "a:b"}):
            with self.assertRaises(ValueError):
                await browser.browse(216, 10, **kwargs)
        self.assertEqual(len(commands.sent), 1)

        commands.answer = {"NextScreen": "ListScreen"}
        with self.assertRaises(ValueError):
            await browser.browse(216, 10, tab="Library", depth=0)


if __name__ == "__main__":
    unittest.main()
