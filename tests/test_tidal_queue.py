from __future__ import annotations

from datetime import UTC, datetime, timedelta
import unittest

from custom_components.control4_advanced.transport.tidal_queue import (
    RoomTidalQueue,
    TidalQueueItem,
    tidal_queue_update,
)

T0 = datetime(2026, 12, 9, 18, 52, 19, tzinfo=UTC)


def event(name, args, rooms=22):
    return {
        "evtName": "OnDataToUI",
        "iddevice": 1417,
        "data": {"EVENT": {"ROOMS": rooms, "NAME": name, "ARGS": args}},
        "time": 1796842339,
    }


def track(title, duration, image="abcd"):
    return {
        "title": title,
        "artist": "Band",
        "album": "Live",
        "duration": duration,
        "actions_list": "QueueSelect RemoveFromQueue",
        "image_list": [
            {"width": 80, "height": 80, "$t": f"http://resources.tidal.com/images/{image}/80x80.jpg"},
            {"width": 320, "height": 320, "$t": f"http://resources.tidal.com/images/{image}/320x320.jpg"},
            {"width": 640, "height": 640, "$t": f"http://resources.tidal.com/images/{image}/640x640.jpg"},
        ],
    }


def queue(index, tracks=None):
    args = {"NowPlaying": {"shuffle_on": False, "can_shuffle": False}, "NowPlayingIndex": index}
    if tracks is not None:
        args["List"] = {"item": tracks}
    return event("QueueChanged", args)


def dashboard(items, queue_id=10012):
    return event("DashboardChanged", {"QueueId": queue_id, "Items": items})


class TidalQueueEventTests(unittest.TestCase):
    def test_queue_list_is_decoded_in_play_order(self) -> None:
        update = tidal_queue_update(queue(0, [
            track("First Song", "3:10"),
            track("Second Song", "1:02:03", image="ef01"),
            {"title": "", "duration": "3:00"},
            "not a track",
            track("Bad Length", "3:75"),
            dict(track("x", "2:00"), title=1999),
        ]))
        self.assertEqual(update.rooms, frozenset({22}))
        self.assertEqual(update.index, 0)
        self.assertEqual(update.items, (
            TidalQueueItem("First Song", "Band", "Live", 190,
                           "http://resources.tidal.com/images/abcd/320x320.jpg"),
            TidalQueueItem("Second Song", "Band", "Live", 3723,
                           "http://resources.tidal.com/images/ef01/320x320.jpg"),
            # Unreadable entries keep their place so NowPlayingIndex stays right.
            TidalQueueItem(None, None, None, 180, None),
            TidalQueueItem(None, None, None, None, None),
            TidalQueueItem("Bad Length", "Band", "Live", None,
                           "http://resources.tidal.com/images/abcd/320x320.jpg"),
            # Numeric titles arrive as JSON numbers.
            TidalQueueItem("1999", "Band", "Live", 120,
                           "http://resources.tidal.com/images/abcd/320x320.jpg"),
        ))

    def test_queue_entry_ids_are_kept_when_valid(self) -> None:
        items = [dict(track("A", "3:00"), idInQ=725), dict(track("B", "3:00"), idInQ="726"),
                 dict(track("C", "3:00"), idInQ=0), dict(track("D", "3:00"), idInQ=True)]
        update = tidal_queue_update(queue(0, items))
        self.assertEqual([item.entry_id for item in update.items], [725, None, None, None])

    def test_track_artist_and_album_ids_are_kept_when_valid(self) -> None:
        items = [dict(track("A", "3:00"), id=329604, artistId=6890, albumId=329592),
                 dict(track("B", "3:00"), id="329604", artistId=0, albumId=False)]
        update = tidal_queue_update(queue(0, items))
        self.assertEqual([(i.track_id, i.artist_id, i.album_id) for i in update.items],
                         [(329604, 6890, 329592), (None, None, None)])

    def test_index_only_queue_event_keeps_the_list_unknown(self) -> None:
        update = tidal_queue_update(queue(9))
        self.assertEqual(update.index, 9)
        self.assertIsNone(update.items)
        self.assertIsNone(tidal_queue_update(queue(-1)).index)

    def test_dashboard_buttons_report_transport_and_shuffle(self) -> None:
        playing = tidal_queue_update(dashboard("ShuffleOff SkipRev Pause SkipFwd RepeatOn"))
        self.assertEqual(
            (playing.queue_id, playing.playing, playing.shuffle, playing.repeat),
            (10012, True, True, False),
        )
        paused = tidal_queue_update(dashboard("ShuffleOn SkipRev Play SkipFwd RepeatOff"))
        self.assertEqual((paused.playing, paused.shuffle, paused.repeat), (False, False, True))
        unknown = tidal_queue_update(dashboard("SkipRev SkipFwd", queue_id="x"))
        self.assertEqual(
            (unknown.queue_id, unknown.playing, unknown.shuffle, unknown.repeat),
            (None, None, None, None),
        )

    def test_rooms_and_unrelated_events(self) -> None:
        self.assertEqual(
            tidal_queue_update(event("QueueChanged", {"NowPlayingIndex": 1}, rooms="22, 23")).rooms,
            frozenset({22, 23}),
        )
        self.assertEqual(
            tidal_queue_update(event("QueueChanged", {"NowPlayingIndex": 1}, rooms=[22, "x"])).rooms,
            frozenset({22}),
        )
        for raw in (
            event("ProgressChanged", {"offset": 0, "length": 0, "canSeek": False}),
            event("QueueChanged", {"NowPlayingIndex": 1}, rooms=None),
            {"evtName": "OnVariableChanged", "data": {}},
            {"evtName": "OnDataToUI", "data": {"RESPONSE": {"DATA": ""}}},
            None,
        ):
            self.assertIsNone(tidal_queue_update(raw))


class RoomTidalQueueTests(unittest.TestCase):
    def apply(self, state, raw, seconds=0):
        return state.apply(tidal_queue_update(raw), T0 + timedelta(seconds=seconds))

    def test_new_queue_starts_the_first_track_and_tracks_skips(self) -> None:
        tracks = [track("One", "3:10"), track("Two", "4:00"), track("Three", "2:00")]
        state = RoomTidalQueue()
        state = self.apply(state, dashboard("ShuffleOff SkipRev Pause SkipFwd", queue_id=10011))
        self.assertIsNone(state.position)
        state = self.apply(state, dashboard("ShuffleOff SkipRev Pause SkipFwd", queue_id=10012))
        state = self.apply(state, queue(0, tracks))
        self.assertEqual((state.index, state.current.title), (0, "One"))
        self.assertEqual((state.position, state.position_at), (0.0, T0))
        self.assertEqual([item.title for item in state.up_next(5)], ["Two", "Three"])
        self.assertIs(state.shuffle, True)
        self.assertIsNone(state.repeat)
        state = self.apply(state, dashboard("ShuffleOff SkipRev Pause SkipFwd RepeatOff", queue_id=10012))
        self.assertIs(state.repeat, True)
        # Buttons without a Repeat entry leave it as it was.
        state = self.apply(state, dashboard("ShuffleOff SkipRev Pause SkipFwd", queue_id=10012))
        self.assertIs(state.repeat, True)

        # A repeated index is not a new track.
        state = self.apply(state, queue(0), seconds=3)
        self.assertEqual(state.position_at, T0)
        state = self.apply(state, queue(1), seconds=150)
        self.assertEqual((state.current.title, state.position), ("Two", 0.0))
        self.assertEqual(state.position_at, T0 + timedelta(seconds=150))
        self.assertEqual([item.title for item in state.up_next(5)], ["Three"])

    def test_list_seen_mid_track_has_no_position_until_the_next_track(self) -> None:
        state = self.apply(RoomTidalQueue(), queue(5, [track(f"T{i}", "3:00") for i in range(8)]))
        self.assertEqual(state.current.title, "T5")
        self.assertIsNone(state.position)
        state = self.apply(state, queue(6), seconds=40)
        self.assertEqual((state.position, state.position_at), (0.0, T0 + timedelta(seconds=40)))

    def test_index_without_list_after_restart_has_no_track(self) -> None:
        state = self.apply(RoomTidalQueue(), queue(2))
        self.assertIsNone(state.current)
        self.assertEqual(state.up_next(5), ())
        self.assertIsNone(state.position)

    def test_pause_freezes_and_resume_restarts_the_estimate(self) -> None:
        state = self.apply(RoomTidalQueue(), queue(0, [track("One", "3:10"), track("Two", "3:00")]))
        # The first Pause button only re-anchors the same estimate.
        state = self.apply(state, dashboard("ShuffleOn SkipRev Pause SkipFwd"), seconds=1)
        self.assertEqual((state.position, state.position_at), (1.0, T0 + timedelta(seconds=1)))
        state = self.apply(state, dashboard("ShuffleOn SkipRev Play SkipFwd"), seconds=30)
        self.assertEqual((state.playing, state.position), (False, 30.0))
        state = self.apply(state, dashboard("ShuffleOn SkipRev Pause SkipFwd"), seconds=90)
        self.assertEqual((state.playing, state.position), (True, 30.0))
        self.assertEqual(state.position_at, T0 + timedelta(seconds=90))
        self.assertIs(state.shuffle, False)

        # Skipping while paused starts the next track at zero, still paused.
        state = self.apply(state, dashboard("ShuffleOn SkipRev Play SkipFwd"), seconds=100)
        state = self.apply(state, queue(1), seconds=110)
        self.assertEqual((state.playing, state.position), (False, 0.0))


if __name__ == "__main__":
    unittest.main()
