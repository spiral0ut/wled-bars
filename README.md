# WLED Strip Gauges

Progress bars and status gauges on a WLED strip, set up visually inside Home Assistant.

Drag across a picture of your strip to place a bar, point it at a sensor, timer or finish time, and style it with a live animated preview. No YAML, and no WLED segments to prepare.

> **Status: early build (0.10.1).** In use on real hardware. Tests cover the render engine, frame logic and editor. The Home Assistant entity tests use stubs. See [Testing](#testing).

## What a bar can do

| Area | Options |
|---|---|
| **Position** | Any LED range, either direction (drag backwards for a reversed bar). Fill from the beginning, the end, the centre outwards, or both ends inwards. |
| **Source** | A numeric entity or attribute with min/max · a `timer.*` helper · "finishes at" timestamp sensors (washer, dryer, oven, printer ETA) · a daily time window (day progress) · distance to a place · a media player's playback position · one value as a share of another (solar against house use) · a countdown to a calendar event or date · manual, driven by services. Any source can be reversed to drain instead of fill. |
| **Colours** | One colour · gradient along the bar (fixed, or stretched over the lit part) · hard colour zones · whole bar recolours with the value (great for temperature) · rainbow. Unlimited colour stops, presets. |
| **Tip** | 1–20 LEDs at the leading edge: steady, blink, smooth pulse or strobe, adjustable speed, own colour or a tint of the bar, on the last lit LEDs or just ahead, optional comet fade. |
| **Begin / end markers** | Always-on LEDs at each end showing where the bar starts and stops, with their own colour, brightness and effect. |
| **Unlit part & scale** | Off, a dim ghost of the bar, or a fixed colour; scale marks every 10/20/25/50 %. |
| **Markers & peak** | Pin fixed values or other entities onto the bar (thermostat setpoint on a temperature bar). Peak-hold dot. |
| **Motion** | Breathe, flow towards the tip, scanner sweep ("charging"), shimmer. Smooth sub-LED leading edge and glide between values. |
| **Alerts** | Rules such as "fill ≥ 90 % → red, blink, whole bar" or "entity is `error` → strobe". Later rules win. |
| **Finished / offline** | Flash, pulse, rainbow or sparkle at 100 %, then stay or hide. Hide or warn when the source is unavailable. |
| **Visibility** | Only while another entity is in given states; hide at 0 %; hide when idle. |
| **Device** | Master switch and brightness entities, night dimming (schedule or entity), several bars per strip (later bars win where they overlap), several WLED devices. |

## Install

Already using **WLED Bars**? Update it in HACS and restart Home Assistant. Your saved bars, layouts, dashboard cards, and `wled_bars.*` actions carry over.

1. Copy `custom_components/wled_bars` into your Home Assistant `config/custom_components/` folder or, with HACS: **HACS → ⋮ → Custom repositories**, add `https://github.com/spiral0ut/wled-bars` with type *Integration*, then download **WLED Strip Gauges**.
2. Restart Home Assistant.
3. **Settings → Devices & services → Add integration → WLED Strip Gauges**, enter the WLED IP address. WLED devices on the network are also discovered automatically.
4. Open **WLED Strip Gauges** in the sidebar.

If a strip later gets a new IP address, open the device under **Settings → Devices & services → WLED Strip Gauges**, choose **⋮ → Reconfigure** and enter the new address. Its bars and settings are kept.

Requires Home Assistant 2024.8 or newer and WLED 0.13 or newer.

## Using it

- **Strip overview.** Each bar has a coloured line beneath its LEDs, labelled with its name and direction. Overlapping lines or names stack in card order. Click or tap a line or name to edit that bar, even when it is switched off or waiting for its schedule. The placement editor stacks the other bars’ names the same way while you drag the selected range.
- **Named layouts.** Choose *Manage layouts*, name a layout, tick the bars it should enable, and order them from back to front. Choose it under *Active layout* or activate its scene in a Home Assistant dashboard or automation. Layouts share each bar’s sensor, appearance and schedule. Bars added after a layout was saved switch off when that layout is activated. Changing the active switches or order by hand shows *Custom arrangement*. Renaming a layout keeps its scene entity ID.
- **Physical strip map.** Choose *Physical map* for a live view arranged by WLED segment. Select an LED or a numbered endpoint to open *Inspect LED*. Under *Arrange runs* you can name, split, move, rotate and flip straight runs to match the installation. Drag a run or enter its horizontal and vertical position. The map uses physical LED numbers across the whole device. In JSON mode, a mapped LED on the selected linear segment also shows its segment-relative number. Choose *Use WLED segments* and save to return to the automatic map.
- **Show bars underneath.** Open the upper bar’s *Unfilled LEDs* extra and choose *Show bars underneath*. Its empty LEDs reveal the next bar in the stack. Filled LEDs, scale marks, lit tips and whole-bar alerts still take priority. For example, a short red progress bar can run over a full blue background bar.
- **Inspect LED.** In the strip overview, turn on *Inspect LED* and tap a dot or enter its number. The inspector shows the colour WLED Strip Gauges sends, which bar supplies it, and why other bars at that position are covered, passing through or hidden. A live draft, identify flash or notification flash appears when it takes over. For ordinary linear JSON segments the inspector gives both the segment LED and its physical strip number.
- **Saving across tabs.** Undo applies to the strip where the edit was made. Independent changes are combined. If two editors change the same field differently, the second editor keeps its draft and asks you to review the saved version.
- **Three basics, then add-ons:** every bar starts with just *Where on the strip*, *What it shows* and *Colour*. Everything else (flashing tip, begin & end markers, scale marks, target markers, motion, alerts, finish celebration, show-only-when…) is an add-on you attach from the *Add extras* tray and can remove again. Templates come with the add-ons that suit them already attached.
- **Range:** for a sensor, set the reading that means an empty bar and the reading that means a full bar; the editor tells you what the current reading lights up, and the preview follows the live value until you drag *Simulate*.
- **Tailored to the preset:** each template only shows what applies to it. A temperature gauge gets a draggable cold-to-hot scale with Room / Outdoor / Fridge / Freezer presets and no "finished" options; a countdown only offers timers.
- **Show only when…:** build conditions visually: drag a block on a 24-hour bar, pick days of the week, or tie the bar to an entity's state or a number. Combine with *all* or *any*. Duplicate a bar and give each copy its own times to show different bars on the same LEDs through the day.
- **Through the day:** the bar list shows a 24-hour timeline with one row per bar. Drag a block to change when a bar shows, drag its ends to resize it, or drag across an empty row to give that bar hours. Stripes mark the times when a bar further down the list shares its LEDs and is drawn on top.
- **Why isn't it showing?** each bar card says what the bar is doing right now: *Showing*, *Hidden until 18:00*, *Hidden: Printer is idle*, *Covered by Battery*, *Hidden: source unavailable*. A hidden bar is drawn faintly so you can still see what it looks like.
- **Undo:** the editor has Undo and Redo in the top bar (Ctrl/Cmd+Z). Deleting a bar or changing its hours on the timeline shows an *Undo* button for a few seconds.
- **Colours:** the gradient is the control. Click it to add a colour, drag a dot to move it, click a dot to change its colour, drag it off the bar to remove it.
- **Long strips:** the strip picker has LED numbers and a zoom, so a bar can be placed to the exact LED on a strip of a few hundred.
- **Phones:** bars reorder by dragging the grip with a finger, the preview shrinks to the essentials as you scroll, and Save stays in the top bar.
- **Order:** drag a bar card by its grip to reorder. Where bars share LEDs, the one further down the list is drawn on top.
- **Preset defaults:** the *Preset defaults* button (top of the bar list) chooses which add-ons each preset starts with. It applies to every strip and only affects new bars.
- **Distance to a place:** fills as a person, a device tracker or a distance sensor gets closer to a zone (home by default). The length of the bar is a set distance, the distance between two zones you pick (for example work to home), or wherever the trip starts.
- **Media playback:** fills as a song, show or film plays on a media player and hides when nothing with a known length is playing.
- **Solar vs. house use:** pick the solar production sensor and the house consumption sensor; a full bar means solar covers everything the house is using. W and kW can be mixed. The same source ("one value as a share of another") works for any two numbers.
- **Countdown to an event:** pick a calendar (its next event is used) or a sensor holding a date or time, such as a bin collection day, and how many hours or days before it the bar starts filling.
- **Notification flash:** the `wled_bars.flash` action briefly takes over a bar's LEDs, part of a strip or whole strips, then hands them back. *Device settings* has a button to try it.
- **Create a bar:** pick a template (print progress, temperature gauge, battery, countdown, finishes-at, day progress, level meter, distance, media playback, solar vs. house use, event countdown, blank), then drag across the strip to place it. Afterwards drag the middle to move it or either white end to resize; only *Flip direction* changes which way it fills.
- **Preview:** the bar at the top of the editor is drawn by the same engine that drives the LEDs. Drag *Simulate*, press *Play*, or use *Test completion* / *Unavailable*.
- **Show on strip:** mirrors the draft onto the real LEDs while you edit. *Flash these LEDs* blinks the chosen range so you can find it on the wall.
- **Copy to another strip:** with more than one strip, each bar card has *Copy to…*. The copy keeps its LEDs when they fit on the other strip and is otherwise fitted to that strip's length; if the name is taken there it gets a number.
- **Save and load:** *Device settings → Backup* saves a strip's bars and settings to a file and loads one again, on the same strip or another. Loading shows what is in the file first, adds to or replaces the bars there, and can be undone straight afterwards.
- **Names:** the editor says so when two bars on a strip share a name, because automations that use the name could not tell them apart.
- **Dashboard card:** add the *WLED Strip Gauges* card to any dashboard (see [Dashboard card](#dashboard-card)).

### Two ways of sending frames (Device settings)

| | Per-LED JSON (default) | Realtime DDP |
|---|---|---|
| Frame rate | about 5 fps | 25 fps and up |
| Rest of the strip | keeps WLED's own effect on LEDs no bar uses | goes dark while any bar is showing |
| When no bar shows | LEDs are handed back to WLED | WLED resumes by itself after ~2.5 s |
| Best for | status bars sharing an ambient strip | a strip dedicated to bars, smooth pulses |

With JSON, LED numbers count from the start of the chosen WLED segment; use a segment without grouping or spacing. Loading a preset or changing the effect in WLED wipes the bars; they are drawn again within about five seconds. DDP needs "Receive UDP realtime" enabled in WLED (the default).

### Entities

Each WLED device gets a **Bars** switch, a **Bars brightness** number and a **Showing** sensor. Each bar also gets:

| Entity | What it is |
|---|---|
| `switch.<device>_bars_<bar>` | Turns that bar on or off |
| `sensor.<device>_bars_<bar>_fill` | How full the bar is, in whole percent (unknown while it has nothing to show); attributes `showing`, `status`, `value`, `text` ("64 %", "72.4 °F", "2 h 5 min left", "in 3 d"), `color` (what it looks like on the strip now), `first_led`, `last_led` |
| `number.<device>_bars_<bar>_value` | For bars driven by an automation: sets the bar's value |

The **Showing** sensor (`sensor.<device>_bars_showing`) describes what is on the strip right now, for other displays. Its state is one compact line an ESPHome text sensor can read, one entry per visible bar: `name|first LED|last LED|percent|colour`, joined with `;`, for example `Print|0|27|64|00c8ff;Temp|59|32|47|ffd000`. It stays within 255 characters by shortening names and, if it must, leaving out the last bars. The `bars` attribute holds the same bars as a list (with `id` and `text`) for dashboards and templates.

Entities follow the bar: they are created when a bar is added, renamed with it (the entity id stays the same) and removed when it is deleted.

### Services

| Service | Data | Use |
|---|---|---|
| `wled_bars.start_timer` | `bar`, `duration` | Run a countdown on a *manual* bar |
| `wled_bars.stop_timer` | `bar` | Stop it |
| `wled_bars.set_value` | `bar`, `value` | Set a *manual* bar's value (in its min/max units) |
| `wled_bars.set_enabled` | `bar`, `enabled` | Turn one bar on or off |
| `wled_bars.flash` | optional `bar` or `device`, `color`, `effect`, `duration`, `start`, `end` | Notification flash; see below |

`bar` is the bar's name (or id). If bars on different strips share a name, add `device: <strip name>` to say which one; a name that still matches more than one bar is refused with an explanation rather than guessed.

A timer started with `start_timer` and a value set with `set_value` (or the bar's number entity) are kept across a Home Assistant restart: a countdown carries on from where it should be by then.

#### Notification flash

```yaml
action: wled_bars.flash
data:
  color: [255, 0, 0]     # or "#ff0000"
  effect: pulse          # flash, pulse, strobe, sparkle, rainbow or solid
  duration: 5            # seconds, up to 120
  bar: Print progress    # optional: only this bar's LEDs
```

Leave out `bar` to flash a whole strip: `device: Desk strip` picks one, and with neither every strip flashes. `start` and `end` limit it to an LED range. The flash is drawn over whatever the bars are showing and follows the strip's brightness and night dimming; it does nothing while the device's **Bars** switch is off.

## Dashboard card

After an update, the card and the editor tell you if the browser is still running the previous version (or Home Assistant has not been restarted yet) instead of quietly showing the old one.

Add the **WLED Strip Gauges** card from the dashboard's card picker. It shows the strip as it is right now, and one row per bar with its colour, what it is doing in plain words (*Showing*, *Hidden until 22:00*, *Switched off*…) and how full it is. Point at a row to mark that bar's LEDs on the strip; a hidden bar is sketched faintly in its place.

While the strip's **Bars** switch is off, the card shows a dimmed preview of what would be displayed if it were on, and each row says *Would show* or why it would stay hidden.

Everything is set in the card's visual editor, or in YAML:

```yaml
type: custom:wled-bars-card
entry_id: <strip>        # or device: "Desk strip"; blank = the first strip
title: Desk strip        # blank = the strip's name
controls: true           # false = read-only: no switches
brightness: false        # true adds a brightness slider (needs controls)
strip: true              # the picture of the strip
bars: true               # the list of bars
preview: true            # while bars are off, show what would be displayed
hide_inactive: false     # true lists only bars that are showing
```

With `controls` on, the card has a switch for all bars and one per bar; these do the same as the switch entities, and work for users who are not administrators.

## How it compares

Built after reading three existing projects:

- **WLED Task Map** – visual editor and a basic fill effect, but blink runs on a fixed 1 Hz timer and a bar is one colour blend with no tip, caps, markers or time sources.
- **WLED Context Effects** – more effect types, but each is configured through config-flow forms and YAML, with no visual preview.
- **WLED Live View Proxy** – a WebSocket bridge and live-view card; the bar logic is left to your own automations.

WLED Strip Gauges borrows Task Map's per-LED JSON approach (so it coexists with normal WLED use), adds a realtime transport for smooth animation, and puts one render engine behind both the LEDs and the editor preview so what you design is what you get.

## Project layout

```
custom_components/wled_bars/
  engine.py            pure render engine (no Home Assistant imports)
  manager.py           sources, visibility, smoothing, frame loop, transports
  wled.py              WLED JSON API + DDP client
  websocket.py         API used by the panel and card
  frontend/engine.js   line-for-line mirror of engine.py for the preview
  frontend/wled-bars.js  sidebar editor panel + dashboard card
demo/index.html        the editor running against a fake Home Assistant
tests/                 engine tests, Python/JS parity, manager vs. fake WLED
```

## Testing

`node --test tests/strip-labels.mjs tests/config-edits.mjs tests/led-inspect.mjs tests/arrangements.mjs` checks strip labels at desktop and phone widths, editing from multiple panels, LED ownership, layout imports and map coordinates.

```bash
python3 tests/test_engine.py
```

Checks fill, direction, caps, tip, colours, rules and markers, then renders 600 random bars in both the Python and JavaScript engines and requires identical frames (needs `node`).

```bash
python3 tests/test_manager.py
```

Runs the manager against a fake WLED device: range-compressed JSON output, sending only changed LEDs, releasing the segment, repainting after WLED wiped the LEDs, a blinking tip, a manual timer through completion and across a restart, a timer entity, DDP packets, strip preview, and waking on the minute for timed bars. Needs `aiohttp`; Home Assistant itself is stubbed.

Both run on GitHub for every push, together with Home Assistant's and HACS's own checks of the integration (`.github/workflows/validate.yml`).

```bash
python3 -m http.server 8765
```

Then open `http://localhost:8765/demo/` to try the editor without Home Assistant.

## Not done yet

- Native WLED matrix addressing and translations beyond English.
