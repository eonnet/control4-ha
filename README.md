# Control4 Advanced for Home Assistant

Control4 Advanced is an unofficial custom integration that brings compatible
Control4 lighting, climate, relay, lock, sensor, contact-sensor, and room-media
devices into Home Assistant. It also includes media browsing, multi-room audio
controls, saved group presets, privacy-preserving diagnostics, and five
dashboard cards.

## Requirements

- Home Assistant with HACS, or access to the Home Assistant
  `custom_components` directory.
- A locally reachable Control4 Director.
- A valid Control4 account username and password.
- Compatible devices and actions exposed by the Control4 project.

Media-only Control4 projects are supported. A room can be discovered from
its Watch or Listen sources even when it is off, or from a compatible volume
binding while it is active.

## Installation

### HACS

1. Open **HACS > Integrations**.
2. Open the HACS menu and choose **Custom repositories** if Control4 Advanced
   is not already listed.
3. Add `https://github.com/eonnet/control4-ha` as an **Integration** repository.
4. Search for **Control4 Advanced** and download it.
5. Restart Home Assistant.
6. Open **Settings > Devices & services > Add integration** and select
   **Control4 Advanced**.

### Manual installation

Copy `custom_components/control4_advanced` into Home Assistant's
`custom_components` directory, restart Home Assistant, and add the integration
from **Settings > Devices & services**.

## Configuration

The setup form requests:

- **Director address** — local hostname or IP address without a URL scheme,
  port, or path.
- **Control4 account username**.
- **Control4 account password**.

The Director address uniquely identifies the integration entry. Account
credentials are stored in Home Assistant's config entry.

## Supported devices and entities

| Home Assistant entity | Compatible Control4 device | Available features |
| --- | --- | --- |
| Light | `light_v2` | On, off, and brightness for dimmable devices; on/off control for non-dimmable lights |
| Scene | Control4 Advanced Lighting | Activate existing lighting scenes from dashboards, scripts, and automations |
| Climate | Celsius `thermostatV2` | Heat, Cool, Auto, Off, target temperature, current humidity, fan mode, named presets, hold mode, and humidity status when available |
| Switch | Compatible standard, wireless, and radiant-floor relays | On and off; newly discovered relay entities are disabled by default |
| Lock | Native Control4 Z-Wave locks that advertise both lock and unlock | Lock, unlock, and state reported by Control4 |
| Binary sensor | Window contacts, door contacts, and motion/PIR sensors | Window, door, and motion state |
| Sensor | Control4 Z-Wave sensors and devices using the Zigbee Climate Sensor driver | Battery level, Celsius temperature, relative humidity, and illumination when exposed by the device |
| Media player | Rooms with compatible Watch or Listen sources | Source browsing, metadata, artwork, transport, power-off, volume, mute, and grouping as available |
| Button | Room playback and thermostat humidity actions | Previous, Play, Pause, Stop, Next, and one-percent humidify/dehumidify setpoint adjustments when available |
| Select | Thermostat and media choices | Hold mode, humidity mode, TIDAL account, and TIDAL playlist when available |

Only features available to a specific Control4 device are exposed on its Home
Assistant entity.

## Climate features

- Celsius thermostats with separate heating/cooling setpoints.
- Single-setpoint systems such as compatible GREE configurations.
- Off, Heat, Cool, and Auto modes when available.
- Target-temperature limits supplied by the thermostat.
- Device-specific fan modes.
- Device-specific named presets.
- A companion hold-mode selector when available.
- Current relative humidity on the existing climate entity.
- Director-advertised Off, Humidify, Dehumidify, and Auto humidity modes.
- One-percent humidifier and dehumidifier setpoint controls attached to the
  same Home Assistant thermostat device.
- Current humidity mode, operating state, and both setpoints as climate
  attributes.
- A Control4 schedule attribute when Director exposes schedule data.

Humidity controls appear only when the individual thermostat advertises the
matching Control4 commands. Thermostats with a humidity reading but no control
capability expose only the reading.

## Lighting, relays, and sensors

- Dimmable lights expose brightness and power controls.
- Non-dimmable lights expose power controls only.
- Compatible relay loads appear as switches and are disabled by default so the
  user can explicitly enable the required devices.
- Window, door, and motion/PIR devices appear as read-only binary sensors.
- Control4 common and native security Z-Wave sensors automatically expose
  available battery, temperature, humidity, and illumination readings.
- Numeric readings from a native security sensor are grouped with its matching
  motion/PIR entity. The native security source takes priority when both old
  and new Control4 sensor proxies describe the same PIR, avoiding duplicates.
- Multi-endpoint readings appear as separate Home Assistant sensor entities.
- Devices using the Control4 `zigbee-climate-sensor.c4z` driver expose
  temperature, relative humidity, and battery level. Each reading becomes
  available when the driver reports it as valid.

## Door locks

Compatible native Control4 Z-Wave locks appear as standard Home Assistant lock
entities. The displayed state comes from the lock status reported by Control4.
Control4's relay-based door-lock proxies and lock PIN management are outside the
scope of this platform.

## Lighting scenes

Home Assistant automatically imports available Control4 Advanced Lighting
scenes. Use the standard `scene.turn_on` action to activate a scene with its
Control4 lighting levels and fade settings. Reload the integration after
adding or renaming scenes in Control4.

## Media players

Each compatible Control4 room is exposed as a Home Assistant media player.
Available features can include:

- Browse and start Control4 **Watch** and **Listen** sources.
- Browse and play configured TIDAL playlists and TuneIn favorites.
- Browse and search TIDAL, and follow or act on the TIDAL queue (see below).
- Current title, artist, album, source, and artwork.
- Previous, Play, Pause, Stop, and Next.
- Room power-off.
- Room volume and mute.
- Native multi-room join and leave.
- Individual volume and mute control for each player in a group.
- Relative master group volume.
- Mute all and Unmute all.

Known sources receive packaged logo artwork, including Netflix, Plex, Apple TV,
HBO Max, Xplore TV, Sony, Xiaomi, WiiM, Spotify, YouTube, TIDAL, and TuneIn.
Other sources use generic Watch or Listen artwork.

## TIDAL playlists and TuneIn favorites

Open **Settings > Devices & services > Control4 Advanced > Configure** to use:

- **Retrieve TIDAL playlists** — follow the on-screen instructions and open
  each requested TIDAL playlist screen in the Control4 app.
- **Retrieve TuneIn favorites** — follow the on-screen instructions and open
  each requested TuneIn favorites screen in the Control4 app.
- **Media favorites** — review or manually enter playable items.

Manual TIDAL entries use one line per playlist:

```text
TIDAL source name | Playlist name | Playlist UUID
```

Manual TuneIn entries use one line per favorite:

```text
TuneIn source name | Favorite name | Station/id
```

Items appear only in rooms where the matching source is available.

## TIDAL in each room

These features use the TIDAL driver's own Navigator commands and the queue
events it broadcasts to every room. They were worked out on an EA-3 controller
(December 2026); other driver versions may differ.

### Shuffle and repeat

- **Shuffle**: while a room plays TIDAL, the media player's shuffle control
  shows and changes the playing queue's shuffle, like the Control4 app's
  Shuffle button (`control4_tidal_shuffle_active` shows it too). When the
  driver advertises shuffle for its play commands, the choice also applies to
  the next TIDAL playlist or album started from Home Assistant in that room; it
  resets to off when the integration reloads.
- **Repeat**: the media player's repeat control turns TIDAL repeat on or off
  (`all` or `off`). TIDAL has no single-track repeat, so `one` switches to the
  other state; HA's repeat button keeps toggling. It follows the Control4 app's
  Repeat button, so a change made in either place shows in both.

### Playback feedback and the queue

While a room plays TIDAL, the media player shows:

- **Paused** state, from the driver's Play/Pause button.
- **Track length and an estimated position.** Control4 reports no elapsed
  time, so the position starts when a track change is observed and may drift
  after a pause. It is unknown until the first track change after a restart.
- Attributes `control4_queue_position`, `control4_queue_length`,
  `control4_queue_entry_id` (the playing track's queue entry),
  `control4_tidal_track_id` (the playing track's TIDAL track ID, the same ID
  TIDAL's apps and API use) and `control4_up_next`: up to 50 upcoming tracks,
  each with `title`, `artist`, `duration`, `image`, `entry_id` and `track_id`.
  `control4_up_next` is not recorded.

The track list arrives when a queue loads or the Control4 app shows it. If a
room is already playing TIDAL when Home Assistant starts, the integration asks
the driver for the list once.

### Queue actions

`media_player.play_media` with a queue entry ID (`entry_id` or
`control4_queue_entry_id`) as `media_content_id`:

media_content_type | Action
--- | ---
`control4_tidal_queue_item` | Jump to that track
`control4_tidal_queue_remove` | Remove it from the queue
`control4_tidal_track_radio` | Replace the queue with its track radio
`control4_tidal_artist_radio` | Replace the queue with its artist radio

### Browse and search

In the media browser, the TIDAL folder for a room lists the Control4 app's
tabs (Library, TIDAL Masters, What's New, Rising, Discovery, Playlists,
Genres), a Search folder and the configured playlists. Albums and playlists
play in that room; artists, genres and links open further lists. Tracks are
listed for reference but cannot be started on their own.

The media browser's search box (and `media_player.search_media`) searches
TIDAL and returns Artists, Albums, Playlists and Songs folders.

### Known limits

- Single tracks from browse or search can't be started: the driver ignored the
  commands tried for this.
- Add to library and Save as playlist from the Control4 app are not available;
  the driver's command names for them aren't visible to the integration.

## Multi-room groups

The custom Control4 group popup is available from all packaged media cards and
from the Group action in the media player's More Info dialog. It provides:

- Room selection with a fixed **Apply** action.
- Separate **Players in this group** and **Available players** sections.
- Individual volume and mute controls under every compatible player.
- Relative master volume for the selected group.
- Mute all and Unmute all.
- Saved group presets.

## Group presets

A group preset can store:

- The group leader.
- All selected rooms.
- The selected playable Watch/Listen source, TIDAL playlist, or TuneIn
  favorite.
- Individual room volume levels.
- Individual room mute states.

Presets can be created, activated, renamed, updated from the current group,
reordered, and deleted in the group popup. They are shared across browsers and
Home Assistant Companion App installations.

Control4's internal **Digital Media** session endpoint is resolved to its
actual playing Listen source when Director supplies it. The internal endpoint
itself is not saved or displayed as a playable source.

Presets can also be activated from automations, scripts, voice assistants, or
NFC tags:

```yaml
action: control4_advanced.activate_group_preset
data:
  name: Whole House
```

The action accepts either the case-insensitive preset `name` or its stable
`preset_id`.

## Dashboard cards

All cards are packaged with the integration and available from the Home
Assistant visual card picker after a restart and browser/app refresh.

### Control4 Thermostat Card

A compact thermostat card with current and target temperature, HVAC modes,
fan, named presets, Control4 hold modes, and available humidifier/
dehumidifier controls. Its **Schedule** tab imports the thermostat's Control4
weekly events and groups them by day when Director exposes the schedule rows.
Run/Hold remains available for thermostats that keep the weekly schedule
internal to Control4.

```yaml
type: custom:control4-thermostat-card
entity: climate.living_ac
```

### Control4 Media Player

A full native-style media card with artwork, title and artist, playback
controls, Browse Media, power, More Info, and the custom Control4 grouping
popup.

```yaml
type: custom:control4-media-player-card
entity: media_player.kitchen
```

### Control4 Remote Card

A room-aware Control4 remote for Watch sources. It shows the active source,
switches between the room's validated Watch activities, and exposes only the
virtual remote commands advertised by Director. The compact mobile layout
includes Home, Menu, Guide, Info, Back, D-pad, volume, channel, playback,
colored keys, room power, and an expandable number pad.

```yaml
type: custom:control4-remote-card
entity: remote.living_remote
```

### Control4 Media Favorites

A compact one-tap launcher that automatically reads the selected room's
Control4 Media Browser. Watch and Listen sources keep their packaged logos,
while retrieved TIDAL playlists and TuneIn favorites appear in their own
sections. Its visual editor can show or hide whole sections or individual
media items. The card uses a two-column vertical tile layout with larger
artwork, two-line titles, and a clear play indicator. Add it through the visual
card picker and select a media player; no media items need to be entered in
YAML.

```yaml
type: custom:control4-media-favorites-card
entity: media_player.kitchen
```

### Control4 Media Group

A compact entry point for group membership, master volume, group mute, and
individual player controls.

```yaml
type: custom:control4-media-group-card
entity: media_player.kitchen
```

### Control4 Media Preset

A compact one-tap preset card showing the saved source, leader, room count, and
activation status. Add it through the visual card picker and select a saved
preset. The card keeps the preset's stable ID if it is later renamed.

```yaml
type: custom:control4-media-preset-card
preset_id: YOUR_PRESET_ID
```

## Integration tools

### Diagnostics

Download integration-wide diagnostics from **Settings > Devices & services >
Control4 Advanced > three-dot menu > Download diagnostics**. Device-specific
diagnostics are also available from each Control4 device page.

The report includes connection health, synchronized and tracked device counts,
entity availability, supported media capabilities, group-session status, and
configured TIDAL, TuneIn, and group-preset counts. Director addresses, account
credentials, device and room names, media titles, artwork URLs, playlist IDs,
station IDs, and raw events are not included.

### Recreate entity IDs

Open **Settings > Devices & services > Control4 Advanced > Configure > Recreate
entity IDs** to preview and apply Home Assistant's current automatic naming
format to every entity in the integration entry.

Entity history is preserved, but dashboards, automations, scripts, and scenes
that use an old entity ID must be updated manually.

### Entity cleanup

Obsolete entities are removed after a successful integration reload when their
Control4 devices are no longer present. Entities owned by other integrations or
other Control4 entries are not changed.

## Current scope

- Climate entities are Celsius-only.
- Humidifier and dehumidifier setpoints use Control4's one-percent increase and
  decrease controls because the Director does not advertise a direct setpoint
  command.
- Remote entities are created for media rooms that advertise supported
  virtual-room commands. Watch activity selection uses the room's validated
  Control4 UI source catalog.
- Relay entities require explicit enabling in Home Assistant.
- TIDAL browsing is limited to configured or retrieved playlists.
- TuneIn browsing is limited to configured or retrieved favorites.
- Unsupported device types and actions are not exposed.

## Updating

After installing an update:

1. Restart Home Assistant.
2. Refresh the browser, or fully close and reopen the Home Assistant Companion
   App so the latest dashboard card module is loaded.

## License

This repository is licensed under the [Apache License 2.0](LICENSE).

Control4 Advanced is an independent project and is not affiliated with or
endorsed by Control4. The packaged Control4 icon and wordmark are copied without
modification from the Home Assistant Brands repository and are used only for
identification.
