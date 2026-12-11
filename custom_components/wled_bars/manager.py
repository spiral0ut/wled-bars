"""Per-device manager: turns Home Assistant state into LED frames."""
from __future__ import annotations

import asyncio
import copy
import logging
import math
import re
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import engine
from .arrangements import apply_layout, validate_layouts, validate_map
from .const import DEFAULT_SETTINGS, DOMAIN, SIGNAL_SETTINGS, SIGNAL_STATUS
from .wled import WledClient, WledError

_LOGGER = logging.getLogger(__name__)

BLACK = (0, 0, 0)
UNAVAILABLE = ("unavailable", "unknown", "none", "")
HEALTH_INTERVAL = 30.0
# With per-LED JSON, anything that changes the preset or effect in WLED wipes
# our LEDs without telling us, so what is showing is sent again this often.
REPAINT_INTERVAL = 5.0
PREVIEW_TTL = 20.0


def parse_duration(text: Any) -> float | None:
    """'H:MM:SS' (timer attributes) or plain seconds -> seconds."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    parts = str(text).split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0])
    except ValueError:
        return None


def parse_hhmm(text: Any) -> int | None:
    """'HH:MM' -> minutes since midnight."""
    try:
        hours, minutes = str(text).split(":")[:2]
        return (int(hours) % 24) * 60 + int(minutes) % 60
    except (ValueError, TypeError):
        return None


def in_window(now_min: float, start: int, end: int) -> float | None:
    """Progress 0..1 through a daily window (may cross midnight), else None."""
    if start == end:
        return None
    length = (end - start) % 1440
    elapsed = (now_min - start) % 1440
    if elapsed > length:
        return None
    return elapsed / length


EARTH_RADIUS_M = 6371008.8
UNIT_METRES = {"m": 1.0, "km": 1000.0, "mi": 1609.344, "ft": 0.3048, "yd": 0.9144}


# W and kW (or Wh and kWh) can be compared with each other
UNIT_SCALE = {"w": 1.0, "kw": 1000.0, "mw": 1e6, "wh": 1.0, "kwh": 1000.0, "mwh": 1e6}
FLASH_EFFECTS = ("flash", "pulse", "strobe", "sparkle", "rainbow", "solid")


def ratio_fraction(part: float, whole: float) -> float:
    """How much of `whole` is covered by `part`, 0..1 (solar production against house use)."""
    if whole <= 0:
        return 1.0 if part > 0 else 0.0
    return max(0.0, min(1.0, part / whole))


def flash_pixels(look: dict, count: int, age: float) -> list:
    """Pixels for a notification flash: the celebration effects plus strobe and solid."""
    if look["effect"] == "strobe":
        on = (age % 0.25) < 0.06
        return [engine.hex_to_rgb(look["color"]) if on else BLACK] * count
    return engine._celebrate(look, count, age)  # noqa: SLF001 - same looks as "finished"


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two points, in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def distance_fraction(remaining: float, total: float) -> float:
    """How far along a trip: 0 at `total` away, 1 on arrival."""
    if total <= 0:
        return 1.0 if remaining <= 0 else 0.0
    return engine.clamp(1.0 - remaining / total)


def duration_text(seconds: float) -> str:
    """A length of time the way a small display would show it: "4 h 59 min"."""
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{max(5, int(math.ceil(seconds / 5.0)) * 5)} s"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def number_text(value: float) -> str:
    return ("%.1f" % value).rstrip("0").rstrip(".")


SHOWING_MAX = 255  # Home Assistant states and ESPHome text sensors both stop here


def showing_text(rows: list[dict]) -> str:
    """One line for small displays: name|first LED|last LED|percent|colour;…

    Names are shortened, and bars at the end left out, to stay inside the limit.
    """
    for name_len in (16, 10, 6):
        parts = []
        for row in rows:
            name = re.sub(r"[|;]", " ", str(row["name"])).strip()[:name_len].strip()
            parts.append(f"{name}|{row['start']}|{row['end']}|{row['percent']}|{row['color'] or ''}")
        text = ";".join(parts)
        if len(text) <= SHOWING_MAX:
            return text
    while parts and len(";".join(parts)) > SHOWING_MAX:
        parts.pop()
    return ";".join(parts)


def led_ranges(indices) -> list[list[int]]:
    """Compact ascending, inclusive ranges of LEDs actually painted in a frame."""
    ranges = []
    for idx in sorted(set(indices)):
        if ranges and ranges[-1][1] + 1 == idx:
            ranges[-1][1] = idx
        else:
            ranges.append([idx, idx])
    return ranges


class BarLookupError(LookupError):
    """A service named a bar that does not exist, or a name several bars share."""


def resolve_bar(managers: list, key: str, device: str | None = None):
    """Find the bar a service call means: (manager, runtime).

    `key` is a bar's id or its name; `device` (a strip's name or id) narrows
    the search. A name that several bars share is refused rather than guessed.
    """
    wanted = str(device or "").strip().lower()
    if wanted:
        managers = [m for m in managers if wanted in m.keys()]
        if not managers:
            raise BarLookupError(f"No WLED Strip Gauges device named '{device}'")
    found = [(m, rt) for m in managers for rt in m.find_bars(key)]
    if not found:
        where = f" on '{device}'" if wanted else ""
        raise BarLookupError(f"No WLED bar named or with id '{key}'{where}")
    if len(found) > 1:
        strips = sorted({m.name for m, _ in found})
        if len(strips) > 1:
            hint = f"it is on {', '.join(strips)}: add 'device' to say which strip"
        else:
            hint = f"{len(found)} bars on {strips[0]} have that name: rename one, or use the bar's id"
        raise BarLookupError(f"More than one WLED bar is named '{key}'; {hint}")
    return found[0]


class ConfigConflict(ValueError):
    """The strip changed after the editor read it."""


class BarRuntime:
    """Live state of one bar that is not part of its saved configuration."""

    def __init__(self, bar: dict) -> None:
        self.bar = bar
        self.shown: float | None = None
        self.last_t: float | None = None
        self.peak: float | None = None
        self.peak_at = 0.0
        self.was_full: bool | None = None
        self.complete_since: float | None = None
        self.helper_finished: float | None = None
        self.timer: tuple[datetime, float] | None = None  # (started, seconds)
        self.manual_value: float | None = None
        self.auto_start: tuple[str, datetime] | None = None  # (end state, first seen)
        self.dist_start: float | None = None  # farthest distance seen on this trip (auto scale)
        self.dist_arrived = False
        self.easing = False
        self.total: float | None = None  # length in seconds of a running time-based source
        self.starts_in: float | None = None  # seconds until a time-based source has something to show
        self.color: str | None = None  # the bar's colour on the strip right now, "rrggbb"
        self.color_peak = 0
        self.status: dict = {}


class BarsManager:
    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self.entry = entry
        self.host: str = entry.data["host"]
        self.client = WledClient(async_get_clientsession(hass), self.host)
        self._store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        self.bars: list[dict] = []
        self.settings: dict = copy.deepcopy(DEFAULT_SETTINGS)
        self.runtimes: list[BarRuntime] = []
        self._strip_count: int | None = None
        self._rev = time.time_ns() // 1000  # distinguish sessions after a reload
        self._save_lock = asyncio.Lock()
        self._owned_segment: int | None = None
        self._output_transport = None
        self._unsub_timers: Callable | None = None
        self.segments: list[dict] = []
        self._segments_known = False
        self.name = entry.title
        self.online = False
        self._last_uptime: int | None = None
        self._last_health = 0.0
        self._sent: dict[int, tuple[int, int, int]] = {}
        self._active = False
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._unsub_states: Callable | None = None
        self._listeners: set[Callable[[dict], None]] = set()
        self._preview: tuple[dict, float, float] | None = None  # (bar, frac, expires)
        self._identify: tuple[list[int], float] | None = None  # (leds, until)
        self._flash: tuple[list[int], dict, float, float] | None = None  # (leds, look, started, seconds)
        self._last_frame: dict[int, tuple[int, int, int]] = {}
        self._frame_rev: int | None = None
        self._frame_overlays: list[dict] = []
        self._status_sig: tuple = ()
        self._last_repaint = 0.0

    # ---------- lifecycle ----------

    async def async_start(self) -> None:
        data = await self._store.async_load() or {}
        self._apply(data.get("bars", []), data.get("settings", {}))
        self._restore_manual(data.get("manual"))
        await self._health(force=True)
        self._task = self.entry.async_create_background_task(
            self.hass, self._run(), f"{DOMAIN}_{self.entry.entry_id}"
        )

    async def async_stop(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None
        if self._unsub_timers:
            self._unsub_timers()
            self._unsub_timers = None
        try:
            await self._give_back()
        except WledError as err:
            _LOGGER.warning("Could not release WLED segment on %s: %s", self.host, err)
        self.client.close()

    async def _give_back(self) -> None:
        """Only forget a frozen segment after WLED acknowledges its release."""
        if self._owned_segment is not None:
            await self.client.release(self._owned_segment)
            self._owned_segment = None
        self._sent = {}
        self._active = False

    # ---------- configuration ----------

    def _capacity(self, settings: dict) -> int | None:
        if settings["transport"] == "json" and self._segments_known:
            segment = next((s for s in self.segments if s["id"] == int(settings["segment"])), None)
            return segment["stop"] - segment["start"] if segment else 0
        return self._strip_count

    @property
    def led_count(self) -> int:
        capacity = self._capacity(self.settings)
        return 30 if capacity is None else capacity

    @property
    def revision(self) -> int:
        return self._rev

    def configuration(self) -> dict:
        return {"rev": self._rev, "device": self.describe(), "bars": self.bars, "settings": self.settings}

    @staticmethod
    def _normalize(bars: list) -> list:
        result = []
        ids = set()
        for raw in bars:
            if not isinstance(raw, dict):
                continue
            bar = engine.normalize_bar(raw)
            if not bar["id"] or bar["id"] in ids:
                bar["id"] = uuid.uuid4().hex[:8]
            ids.add(bar["id"])
            result.append(bar)
        return result

    def _apply(self, bars: list, settings: dict) -> None:
        self._install(self._normalize(bars), engine._merge(DEFAULT_SETTINGS, settings))

    def _install(self, bars: list, settings: dict) -> None:
        old = {rt.bar["id"]: rt for rt in self.runtimes}
        self.settings = settings
        self.bars = bars
        self.runtimes = []
        for bar in bars:
            rt = old.get(bar["id"]) or BarRuntime(bar)
            if rt.bar["source"] != bar["source"]:
                rt.helper_finished = None
            rt.bar = bar
            self.runtimes.append(rt)
        self._rev += 1
        self._track_entities()
        self._wake.set()

    async def async_save(self, bars: list | None, settings: dict | None, expected_rev: int | None = None) -> None:
        async with self._save_lock:
            if expected_rev is not None and expected_rev != self._rev:
                raise ConfigConflict("The strip changed while saving. Please try again.")
            await self._save(bars, settings)

    async def async_control(self, settings=None, bar_id=None, enabled=None) -> None:
        """Apply a switch or slider to the latest configuration under the same lock."""
        async with self._save_lock:
            bars = None
            if bar_id is not None and enabled is not None:
                bars = [dict(b, enabled=enabled) if b["id"] == bar_id else b for b in self.bars]
            await self._save(bars, {**self.settings, **settings} if settings else None)

    async def async_activate_layout(self, layout_id: str) -> None:
        """Apply the latest saved layout and persist all its switches in one write."""
        async with self._save_lock:
            layout = next((item for item in self.settings["layouts"] if item["id"] == layout_id), None)
            if layout is None:
                raise ValueError("This layout no longer exists.")
            await self._save(apply_layout(self.bars, layout), {**self.settings, "active_layout": layout_id})

    async def _save(self, bars, settings) -> None:
        if settings is None:
            settings = self.settings
        else:
            # Older clients do not send arrangements with their device settings.
            keep = {key: self.settings[key] for key in ("layouts", "active_layout", "map_runs")}
            settings = engine._merge(DEFAULT_SETTINGS, {**keep, **settings})
            if settings["layouts"] != self.settings["layouts"]:
                validate_layouts(settings["layouts"])
            if settings["map_runs"] is not None and settings["map_runs"] != self.settings["map_runs"]:
                validate_map(settings["map_runs"], self._strip_count)
        if bars is None:
            bars = self.bars
        else:
            capacity = self._capacity(settings)
            existing = {b["id"]: (b["start"], b["end"]) for b in self.bars}
            for raw in bars:
                # Older, out-of-range bars stay editable and do not block unrelated edits.
                if not isinstance(raw, dict):
                    continue
                ends = (raw.get("start", 0), raw.get("end", 29))
                if existing.get(raw.get("id")) == ends:
                    continue
                if any(not isinstance(n, (int, float)) or not math.isfinite(n) or n != int(n)
                       or n < 0 or (capacity is not None and n >= capacity) for n in ends):
                    limit = f"0–{capacity - 1}" if capacity else "the available LED range"
                    raise ValueError(f"{raw.get('name', 'Bar')}: choose whole LED numbers in {limit}.")
            bars = self._normalize(bars)
        if settings["active_layout"]:
            active = next((item for item in settings["layouts"] if item["id"] == settings["active_layout"]), None)
            if active is None or apply_layout(bars, active) != bars:
                settings = {**settings, "active_layout": ""}
        manual = self._stored()["manual"]
        data = {"bars": bars, "settings": settings,
                "manual": {b["id"]: manual[b["id"]] for b in bars if b["id"] in manual}}
        await self._store.async_save(data)
        self._install(bars, settings)
        async_dispatcher_send(self.hass, f"{SIGNAL_SETTINGS}_{self.entry.entry_id}")

    def _stored(self) -> dict:
        """Everything kept across restarts: bars, settings, and what automations set."""
        manual = {}
        for rt in self.runtimes:
            if rt.timer is not None:
                manual[rt.bar["id"]] = {"timer": [rt.timer[0].isoformat(), rt.timer[1]]}
            elif rt.manual_value is not None:
                manual[rt.bar["id"]] = {"value": rt.manual_value}
        return {"bars": self.bars, "settings": self.settings, "manual": manual}

    def _restore_manual(self, manual: Any) -> None:
        """Pick up running timers and set values of manual bars after a restart."""
        if not isinstance(manual, dict):
            return
        for rt in self.runtimes:
            saved = manual.get(rt.bar["id"])
            if not isinstance(saved, dict):
                continue
            try:
                if "timer" in saved:
                    started = datetime.fromisoformat(str(saved["timer"][0]))
                    if started.tzinfo is None:
                        started = started.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
                    rt.timer = (dt_util.as_utc(started), max(1.0, float(saved["timer"][1])))
                elif "value" in saved:
                    rt.manual_value = float(saved["value"])
            except (ValueError, TypeError, IndexError, KeyError):
                continue

    def _manual_changed(self) -> None:
        """A timer or value was set: write it to disk shortly, and redraw now."""
        self._store.async_delay_save(self._stored, 1.0)
        self._wake.set()

    async def async_remove_store(self) -> None:
        await self._store.async_remove()

    def _track_entities(self) -> None:
        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None
        if self._unsub_timers:
            self._unsub_timers()
            self._unsub_timers = None
        if any(b["source"]["type"] == "timer" and b["source"]["entity"] for b in self.bars):
            self._unsub_timers = self.hass.bus.async_listen("timer.finished", self._timer_finished)
        ids: set[str] = set()
        for bar in self.bars:
            src = bar["source"]
            ids.update((src["entity"], src["entity2"], src["end_entity"], src["start_entity"]))
            if src["type"] == "distance":
                ids.update((src["to_zone"], src["from_zone"]))
            ids.add(bar["visibility"]["entity"])
            ids.update(
                str(c.get("entity") or "")
                for c in bar["visibility"]["conditions"]
                if isinstance(c, dict)
            )
            ids.update(m["entity"] for m in bar["markers"])
            ids.update(r["entity"] for r in bar["rules"])
        ids.add(self.settings["night"]["entity"])
        ids.discard("")
        if ids:
            self._unsub_states = async_track_state_change_event(
                self.hass, list(ids), self._on_state
            )

    @callback
    def _timer_finished(self, event) -> None:
        entity = event.data.get("entity_id")
        for rt in self.runtimes:
            source = rt.bar["source"]
            if source["type"] == "timer" and source["entity"] == entity:
                rt.helper_finished = time.monotonic()
                rt.was_full = False
                self._wake.set()

    @callback
    def _on_state(self, event) -> None:
        state = event.data.get("new_state")
        if state is not None and state.state in ("active", "paused"):
            entity = event.data["entity_id"]
            if entity.startswith("timer."):
                for rt in self.runtimes:
                    if rt.bar["source"]["type"] == "timer" and rt.bar["source"]["entity"] == entity:
                        rt.helper_finished = None
        self._wake.set()

    def find_bar(self, key: str) -> BarRuntime | None:
        wanted = str(key).strip().lower()
        for rt in self.runtimes:
            if rt.bar["id"].lower() == wanted or rt.bar["name"].strip().lower() == wanted:
                return rt
        return None

    def find_bars(self, key: str) -> list[BarRuntime]:
        """The bar with this id, otherwise every bar with this name."""
        wanted = str(key).strip().lower()
        by_id = [rt for rt in self.runtimes if rt.bar["id"].lower() == wanted]
        return by_id or [rt for rt in self.runtimes if rt.bar["name"].strip().lower() == wanted]

    def keys(self) -> tuple[str, ...]:
        """What a service's `device` may call this strip (lower case)."""
        return (
            self.entry.entry_id.lower(),
            str(self.entry.title).strip().lower(),
            str(self.name).strip().lower(),
        )

    # ---------- things the UI and services can do ----------

    def start_timer(self, rt: BarRuntime, seconds: float) -> None:
        rt.timer = (dt_util.utcnow(), max(1.0, seconds))
        rt.manual_value = None
        rt.was_full = False
        self._manual_changed()

    def stop_timer(self, rt: BarRuntime) -> None:
        rt.timer = None
        rt.manual_value = None
        self._manual_changed()

    def set_value(self, rt: BarRuntime, value: float) -> None:
        rt.timer = None
        rt.manual_value = value
        self._manual_changed()

    def set_preview(self, bar: dict | None, frac: float) -> None:
        if bar is None:
            self._preview = None
        else:
            self._preview = (engine.normalize_bar(bar), frac, time.monotonic() + PREVIEW_TTL)
        self._wake.set()

    def identify(self, leds: list[int]) -> None:
        self._identify = (leds, time.monotonic() + 3.0)
        self._wake.set()  # the loop may be asleep for a while when nothing is showing

    def flash(self, leds: list[int] | None, color: str, effect: str, seconds: float) -> None:
        """Briefly take over some LEDs (all of them by default) for a notification."""
        if leds is None:
            leds = list(range(self.led_count))
        leds = [i for i in leds if 0 <= i < self.led_count]
        if not leds:
            return
        look = {"effect": effect if effect in FLASH_EFFECTS else "flash", "color": color}
        self._flash = (leds, look, time.monotonic(), max(0.5, min(120.0, seconds)))
        self._wake.set()

    @callback
    def add_listener(self, listener: Callable[[dict], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        listener(self._snapshot())

        @callback
        def remove() -> None:
            self._listeners.discard(listener)

        return remove

    def describe(self) -> dict:
        return {
            "entry_id": self.entry.entry_id,
            "name": self.name,
            "host": self.host,
            "led_count": self.led_count,
            "strip_count": self._strip_count,
            "segments": self.segments,
            "segments_known": self._segments_known,
            "online": self.online,
        }

    def _snapshot(self) -> dict:
        frame = self._last_frame
        leds = "".join(
            "%02x%02x%02x" % frame[i] if i in frame else "000000"
            for i in range(self.led_count)
        )
        return {
            "leds": leds,
            "online": self.online,
            "enabled": bool(self.settings["enabled"]),
            "brightness": self.settings["brightness"],
            "rev": self._rev,  # goes up whenever bars or settings are saved
            "frame_rev": self._frame_rev,
            "overlays": self._frame_overlays,
            "bars": [rt.status for rt in self.runtimes],
        }

    # ---------- device health ----------

    async def _health(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_health < HEALTH_INTERVAL:
            return
        self._last_health = now
        try:
            info = await self.client.info()
        except WledError as err:
            if self.online:
                _LOGGER.warning("WLED at %s is unreachable: %s", self.host, err)
            self.online = False
            return
        uptime = int(info.get("uptime", 0) or 0)
        rebooted = self._last_uptime is not None and uptime < self._last_uptime
        self._last_uptime = uptime
        old_shape = (self._strip_count, self.segments, self._segments_known)
        self._strip_count = int((info.get("leds") or {}).get("count") or self._strip_count or 30)
        self.name = info.get("name") or self.name
        if not self.online or rebooted or not self.segments or self._listeners or self.settings["transport"] == "json":
            try:
                state = await self.client.state()
                self.segments = [
                    {
                        "id": seg.get("id", n),
                        "start": seg.get("start", 0),
                        "stop": seg.get("stop", 0),
                        "name": seg.get("n", ""),
                        "linear": not (seg.get("rev") or seg.get("mi") or seg.get("of")
                                       or seg.get("spc") or seg.get("grp", 1) != 1
                                       or (info.get("leds") or {}).get("matrix")),
                    }
                    for n, seg in enumerate(state.get("seg", []))
                    if isinstance(seg, dict) and seg.get("stop", 0)
                ]
                self._segments_known = True
            except WledError:
                pass
        if old_shape != (self._strip_count, self.segments, self._segments_known):
            if self.settings["transport"] == "json":
                self._sent = {idx: px for idx, px in self._sent.items() if idx < self.led_count}
            self._rev += 1
        if not self.online:
            _LOGGER.info("WLED at %s is reachable", self.host)
        self.online = True
        # Someone may have changed preset/effect (which unfreezes the segment),
        # or the device rebooted: repaint everything on the next frame.
        self._sent = {k: (-1, -1, -1) for k in self._sent}

    # ---------- evaluation ----------

    def _state(self, entity_id: str) -> str | None:
        st = self.hass.states.get(entity_id) if entity_id else None
        return st.state if st else None

    def _number(self, entity_id: str, attribute: str = "") -> float | None:
        st = self.hass.states.get(entity_id) if entity_id else None
        if st is None:
            return None
        raw = st.attributes.get(attribute) if attribute else st.state
        return engine.num(raw, None)

    def _time(self, entity_id: str) -> datetime | None:
        st = self.hass.states.get(entity_id) if entity_id else None
        if st is None or st.state.lower() in UNAVAILABLE:
            return None
        raw = str(st.state)
        if entity_id.startswith("calendar."):
            # a calendar's state is on/off; its next (or current) event is in the attributes
            raw = str(st.attributes.get("start_time") or "")
        parsed = dt_util.parse_datetime(raw)
        if parsed is None:
            try:
                parsed = datetime.fromisoformat(raw.strip())  # also a plain date: midnight
            except ValueError:
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
        return dt_util.as_utc(parsed)

    def _scaled(self, entity_id: str) -> float | None:
        """An entity's number, in base units when its unit is a known power or energy one."""
        st = self.hass.states.get(entity_id) if entity_id else None
        value = engine.num(st.state, None) if st is not None else None
        if value is None:
            return None
        return value * UNIT_SCALE.get(str(st.attributes.get("unit_of_measurement") or "").strip().lower(), 1.0)

    def _place(self, entity_id: str) -> tuple[float, float, float] | None:
        """(latitude, longitude, radius in metres) of a zone, person or tracker."""
        st = self.hass.states.get(entity_id) if entity_id else None
        if st is None:
            return None
        lat = engine.num(st.attributes.get("latitude"), None)
        lon = engine.num(st.attributes.get("longitude"), None)
        if lat is None or lon is None:
            return None
        return (lat, lon, max(0.0, engine.num(st.attributes.get("radius"), 0.0)))

    def _distance(self, rt: BarRuntime) -> tuple[str, float, float | None]:
        """Progress towards a place. Fills as the tracked thing gets closer.

        The tracked entity is either something with a position (person,
        device tracker) or a sensor that already reports a distance. The full
        length of the trip is the distance between two zones, a set distance,
        or the farthest point seen since the bar appeared ("auto").
        """
        src = rt.bar["source"]
        if not src["entity"]:
            return ("idle", 0.0, None)
        st = self.hass.states.get(src["entity"])
        if st is None or st.state.lower() in UNAVAILABLE:
            return ("unavailable", 0.0, None)
        dest = self._place(src["to_zone"] or "zone.home")

        reading = engine.num(st.state, None)
        if reading is not None:
            # a distance sensor: metres if its unit is known, otherwise its own units
            scale = UNIT_METRES.get(str(st.attributes.get("unit_of_measurement") or "").strip().lower())
            remaining = max(0.0, reading) * (scale or 1.0)
        else:
            here = self._place(src["entity"])
            if here is None or dest is None:
                return ("unavailable", 0.0, None)
            scale = 1.0
            remaining = max(0.0, haversine_m(here[0], here[1], dest[0], dest[1]) - dest[2])

        # the unit the set distance is typed in, and the remaining distance is reported in
        unit = UNIT_METRES.get(str(src["dist_unit"]).strip().lower())
        if reading is None:
            factor = unit or UNIT_METRES["km"]
        else:
            factor = (unit if scale is not None else None) or scale or 1.0  # default: the sensor's own unit

        mode = src["dist_mode"]
        total = None
        if mode == "zones" and scale is not None:
            origin = self._place(src["from_zone"])
            if origin is not None and dest is not None:
                total = max(0.0, haversine_m(origin[0], origin[1], dest[0], dest[1]) - dest[2])
        elif mode == "fixed":
            total = max(0.0, engine.num(src["dist_total"], 0.0)) * factor
        if total is None:
            # auto: the trip is as long as the farthest point seen since the bar appeared
            if remaining <= 0:
                rt.dist_arrived = True
            elif rt.dist_arrived:
                rt.dist_arrived = False
                rt.dist_start = None  # a new trip after arriving
            rt.dist_start = max(rt.dist_start or 0.0, remaining)
            total = rt.dist_start

        return ("active", distance_fraction(remaining, total), round(remaining / factor, 2))

    def _source(self, rt: BarRuntime, utc: datetime) -> tuple[str, float, float | None]:
        """Return (state, raw fraction, raw value); state is active|idle|unavailable."""
        bar = rt.bar
        src = bar["source"]
        kind = src["type"]
        rt.total = None
        rt.starts_in = None

        if kind == "entity":
            if not src["entity"]:
                return ("idle", 0.0, None)
            value = self._number(src["entity"], src["attribute"])
            if value is None:
                return ("unavailable", 0.0, None)
            return ("active", engine.value_to_frac(bar, value), value)

        if kind == "timer":
            st = self.hass.states.get(src["entity"]) if src["entity"] else None
            if st is None or st.state.lower() in UNAVAILABLE:
                return ("unavailable" if src["entity"] else "idle", 0.0, None)
            if rt.helper_finished is not None:
                if st.state in ("active", "idle") and time.monotonic() - rt.helper_finished < self._celebration_seconds(bar):
                    return ("active", 1.0, 0.0)
                rt.helper_finished = None
            duration = parse_duration(st.attributes.get("duration"))
            if st.state == "active" and duration:
                finishes = dt_util.parse_datetime(str(st.attributes.get("finishes_at", "")))
                if finishes is None:
                    return ("idle", 0.0, None)
                remaining = (dt_util.as_utc(finishes) - utc).total_seconds()
            elif st.state == "paused" and duration:
                remaining = parse_duration(st.attributes.get("remaining")) or 0.0
            else:
                return ("idle", 0.0, None)
            remaining = max(0.0, min(duration, remaining))
            if st.state == "active":
                rt.total = duration
            return ("active", 1.0 - remaining / duration, remaining)

        if kind == "timestamp":
            end = self._time(src["end_entity"])
            if end is None:
                return ("idle", 0.0, None)
            start = self._time(src["start_entity"])
            if start is None:
                duration = engine.num(src["duration"], 0.0)
                if duration > 0:
                    start = end - timedelta(seconds=duration)
                else:
                    # No start known: count from the moment this end time appeared.
                    key = end.isoformat()
                    if rt.auto_start is None or rt.auto_start[0] != key:
                        rt.auto_start = (key, utc)
                    start = rt.auto_start[1]
            total = (end - start).total_seconds()
            if total <= 0:
                return ("idle", 0.0, None)
            elapsed = (utc - start).total_seconds()
            if elapsed < 0:
                rt.starts_in = -elapsed
                return ("idle", 0.0, None)
            hold = self._celebration_seconds(bar)
            if elapsed > total + hold:
                return ("idle", 0.0, None)
            remaining = max(0.0, total - elapsed)
            rt.total = total
            return ("active", min(1.0, elapsed / total), remaining)

        if kind == "distance":
            return self._distance(rt)

        if kind == "media":
            st = self.hass.states.get(src["entity"]) if src["entity"] else None
            if st is None or st.state.lower() in UNAVAILABLE:
                return ("unavailable" if src["entity"] else "idle", 0.0, None)
            if st.state not in ("playing", "paused"):
                return ("idle", 0.0, None)
            duration = engine.num(st.attributes.get("media_duration"), 0.0)
            position = engine.num(st.attributes.get("media_position"), None)
            if duration <= 0 or position is None:
                return ("idle", 0.0, None)  # live radio and the like have no length
            if st.state == "playing":
                updated = dt_util.parse_datetime(str(st.attributes.get("media_position_updated_at") or ""))
                if updated is not None:
                    if updated.tzinfo is None:
                        updated = updated.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
                    position += (utc - dt_util.as_utc(updated)).total_seconds()
                rt.total = duration
            position = max(0.0, min(duration, position))
            return ("active", position / duration, round(duration - position, 1))

        if kind == "ratio":
            if not src["entity"] or not src["entity2"]:
                return ("idle", 0.0, None)
            part = self._scaled(src["entity"])
            whole = self._scaled(src["entity2"])
            if part is None or whole is None:
                return ("unavailable", 0.0, None)
            frac = ratio_fraction(part, whole)
            return ("active", frac, round(frac * 100.0, 1))

        if kind == "window":
            start_m = parse_hhmm(src["window_start"])
            end_m = parse_hhmm(src["window_end"])
            if start_m is None or end_m is None:
                return ("idle", 0.0, None)
            local = dt_util.as_local(utc)
            now_min = local.hour * 60 + local.minute + local.second / 60.0
            frac = in_window(now_min, start_m, end_m)
            if frac is None:
                return ("idle", 0.0, None)
            rt.total = ((end_m - start_m) % 1440) * 60.0
            return ("active", frac, None)

        # manual: driven by services
        if rt.timer is not None:
            started, seconds = rt.timer
            elapsed = (utc - started).total_seconds()
            if elapsed > seconds + self._celebration_seconds(bar):
                rt.timer = None
                return ("idle", 0.0, None)
            rt.total = seconds
            return ("active", min(1.0, elapsed / seconds), max(0.0, seconds - elapsed))
        if rt.manual_value is not None:
            return ("active", engine.value_to_frac(bar, rt.manual_value), rt.manual_value)
        return ("idle", 0.0, None)

    @staticmethod
    def _celebration_seconds(bar: dict) -> float:
        oc = bar["on_complete"]
        return engine.num(oc["duration"], 0.0) if oc["effect"] != "none" else 0.0

    def _would_hide(self, bar: dict, state: str, frac: float, utc: datetime) -> str | None:
        """Why a bar would stay hidden with the Bars switch on (None = it would show)."""
        vis = bar["visibility"]
        if vis["entity"]:
            current = self._state(vis["entity"])
            allowed = [s.strip().lower() for s in str(vis["states"]).split(",") if s.strip()] or ["on"]
            if current is None or current.lower() not in allowed:
                return "conditions"
        if not self._conditions_ok(vis, utc):
            return "conditions"
        if state == "unavailable":
            return "unavailable" if bar["unavailable"]["mode"] == "hide" else None
        if state == "idle" and vis["hide_when_idle"]:
            return "idle"
        if vis["hide_at_zero"] and frac <= 0.0:
            return "zero"
        return None

    def _evaluate(self, rt: BarRuntime, now: float, utc: datetime, bright: float) -> dict | None:
        """Work out what this bar should show. Returns a render ctx, or None if hidden."""
        bar = rt.bar
        state, raw, value = self._source(rt, utc)
        frac = 1.0 - raw if (state == "active" and bar["source"]["invert"]) else raw
        rt.status = {
            "id": bar["id"],
            "state": state,
            "percent": round(frac * 100.0, 1),
            "value": value,
            "visible": False,
            "text": self._display_text(rt, state, raw, frac, value),
        }

        def hidden(why: str) -> None:
            # "why" lets the editor explain a hidden bar in plain words
            rt.status["why"] = why
            rt.color = None
            rt.color_peak = 0
            rt.shown = None
            rt.easing = False
            return None

        if max(bar["start"], bar["end"]) >= self.led_count:
            return hidden("range")
        if not self.settings["enabled"] or not bar["enabled"]:
            rt.dist_start = None  # an "auto" trip starts over when the bar next appears
            if bar["enabled"]:
                # all bars are switched off: say what this one would do if they were on
                why = self._would_hide(bar, state, frac, utc)
                if why is None:
                    rt.status["would"] = True
                return hidden(why or "disabled")
            return hidden("disabled")

        vis = bar["visibility"]
        if vis["entity"]:
            current = self._state(vis["entity"])
            allowed = [s.strip().lower() for s in str(vis["states"]).split(",") if s.strip()] or ["on"]
            if current is None or current.lower() not in allowed:
                return hidden("conditions")
        if not self._conditions_ok(vis, utc):
            rt.dist_start = None
            return hidden("conditions")

        if state == "unavailable":
            rt.was_full = None
            if bar["unavailable"]["mode"] == "hide":
                return hidden("unavailable")
            rt.status["visible"] = True
            rt.shown = None
            rt.easing = True
            return {"t": now, "unavailable": True, "brightness": bright}

        if state == "idle" and vis["hide_when_idle"]:
            rt.was_full = None
            return hidden("idle")
        if vis["hide_at_zero"] and frac <= 0.0 and rt.helper_finished is None:
            rt.was_full = False
            return hidden("zero")

        # completion: only celebrate when we actually watched it reach 100 %
        full = state == "active" and raw >= 1.0 - 1e-6
        if full and rt.was_full is False and (bar["source"]["type"] != "timer" or rt.helper_finished is not None):
            rt.complete_since = rt.helper_finished if rt.helper_finished is not None else now
        if not full:
            rt.complete_since = None
        rt.was_full = full
        age = now - rt.complete_since if rt.complete_since is not None else None
        celebrating = age is not None and age < self._celebration_seconds(bar)
        if full and bar["on_complete"]["then"] == "hide" and not celebrating:
            return hidden("finished")

        # smoothing
        dt = 0.0 if rt.last_t is None else min(1.0, max(0.0, now - rt.last_t))
        rt.last_t = now
        tau = engine.num(bar["smoothing"], 0.0) / 3.0
        if rt.shown is None or tau <= 0:
            rt.shown = frac
        else:
            rt.shown += (frac - rt.shown) * (1.0 - math.exp(-dt / tau))
            if abs(frac - rt.shown) < 0.0005:
                rt.shown = frac
        rt.easing = rt.shown != frac or celebrating

        # peak hold
        peak = None
        if bar["peak"]["enabled"]:
            if rt.peak is None or rt.shown >= rt.peak:
                rt.peak = rt.shown
                rt.peak_at = now
            elif now - rt.peak_at > engine.num(bar["peak"]["hold"], 5.0):
                rt.peak = max(rt.shown, rt.peak - dt * 0.4)
                rt.easing = rt.easing or rt.peak > rt.shown
            peak = rt.peak

        markers = []
        for marker in bar["markers"]:
            if marker["type"] == "entity":
                mv = self._number(marker["entity"])
            else:
                mv = engine.num(marker["value"], None)
            if mv is None:
                markers.append(None)
                continue
            mf = engine.value_to_frac(bar, mv)
            markers.append(1.0 - mf if bar["source"]["invert"] else mf)

        rt.status["visible"] = True
        return {
            "t": now,
            "frac": rt.shown,
            "brightness": bright,
            "rule": engine.pick_rule(bar, value, frac * 100.0, self._state),
            "markers": markers,
            "peak": peak,
            "complete_age": age,
        }

    def _display_text(self, rt: BarRuntime, state: str, raw: float, frac: float, value) -> str | None:
        """What a display would write next to the bar: "64 %", "2 h 5 min left", "in 3 d"."""
        if state == "unavailable":
            return "Unavailable"
        if state != "active":
            return f"in {duration_text(rt.starts_in)}" if rt.starts_in else None
        src = rt.bar["source"]
        kind = src["type"]
        if kind in ("timer", "timestamp", "media") or (kind == "manual" and rt.timer is not None):
            if value is not None:
                return f"{duration_text(value)} left"
        elif kind == "window" and rt.total:
            return f"{duration_text(rt.total * (1.0 - raw))} left"
        elif kind == "entity" and value is not None and not src["attribute"]:
            st = self.hass.states.get(src["entity"])
            unit = str(getattr(st, "attributes", {}).get("unit_of_measurement") or "").strip()
            if unit and unit != "%":
                return f"{number_text(value)} {unit}"
        return f"{round(frac * 100.0)} %"

    def showing(self) -> list[dict]:
        """The bars on the strip right now, in drawing order."""
        rows = []
        for rt in self.runtimes:
            status = rt.status
            if not status.get("visible"):
                continue
            rows.append(
                {
                    "id": rt.bar["id"],
                    "name": rt.bar["name"],
                    "start": rt.bar["start"],
                    "end": rt.bar["end"],
                    "percent": round(status.get("percent") or 0.0),
                    "color": status.get("color"),
                    "text": status.get("text"),
                }
            )
        return rows

    def _conditions_ok(self, vis: dict, utc: datetime) -> bool:
        """Evaluate the bar's "show only when" conditions (all or any of them)."""
        conds = [c for c in (vis.get("conditions") or []) if isinstance(c, dict)]
        if not conds:
            return True
        local = dt_util.as_local(utc)
        results = (self._condition(c, local) for c in conds)
        return any(results) if vis.get("match") == "any" else all(results)

    def _condition(self, cond: dict, local: datetime) -> bool:
        kind = cond.get("type")
        if kind == "time":
            start = parse_hhmm(cond.get("start"))
            end = parse_hhmm(cond.get("end"))
            now_min = local.hour * 60 + local.minute + local.second / 60.0
            weekday = local.weekday()  # Monday = 0
            inside = True
            if start is not None and end is not None and start != end:
                inside = in_window(now_min, start, end) is not None
                if start > end and now_min < end:
                    weekday = (weekday - 1) % 7  # after midnight: belongs to yesterday's window
            days = cond.get("days")
            if isinstance(days, list) and days and weekday not in days:
                return False
            return inside
        entity = str(cond.get("entity") or "")
        if not entity:
            return True  # half-filled condition: don't hide the bar because of it
        if kind == "state":
            current = self._state(entity)
            allowed = [s.strip().lower() for s in str(cond.get("states") or "").split(",") if s.strip()] or ["on"]
            result = current is not None and current.lower() in allowed
            return not result if cond.get("negate") else result
        if kind == "numeric":
            current = self._number(entity)
            if current is None:
                return False
            return engine.compare(current, str(cond.get("op") or ">="), cond.get("value"))
        return True

    def _brightness(self, utc: datetime) -> float:
        level = engine.clamp(engine.num(self.settings["brightness"], 100.0) / 100.0)
        night = self.settings["night"]
        dim = False
        if night["mode"] == "schedule":
            start_m = parse_hhmm(night["start"])
            end_m = parse_hhmm(night["end"])
            if start_m is not None and end_m is not None:
                local = dt_util.as_local(utc)
                now_min = local.hour * 60 + local.minute + local.second / 60.0
                dim = in_window(now_min, start_m, end_m) is not None
        elif night["mode"] == "entity" and night["entity"]:
            current = self._state(night["entity"])
            dim = current is not None and current.lower() in ("on", "home", "below_horizon", "true")
        if dim:
            level *= engine.clamp(engine.num(night["level"], 20.0) / 100.0)
        return level

    def _next_change(self, utc: datetime) -> float | None:
        """Seconds until the clock alone changes what should show, if it ever does.

        Covers the hours in "show only when", daily windows, night dimming and
        time-based sources waiting for their start, so they switch on time
        instead of at the next routine check.
        """
        minutes: set[int] = set()

        def add(*texts: Any) -> None:
            for text in texts:
                minute = parse_hhmm(text)
                if minute is not None:
                    minutes.add(minute)

        waits = []
        for rt in self.runtimes:
            bar = rt.bar
            if not bar["enabled"]:
                continue
            for cond in bar["visibility"]["conditions"]:
                if isinstance(cond, dict) and cond.get("type") == "time":
                    add(cond.get("start"), cond.get("end"))
                    if cond.get("days"):
                        minutes.add(0)  # the day of the week changes at midnight
            if bar["source"]["type"] == "window":
                add(bar["source"]["window_start"], bar["source"]["window_end"])
            if rt.starts_in is not None:
                waits.append(rt.starts_in)
        night = self.settings["night"]
        if night["mode"] == "schedule":
            add(night["start"], night["end"])

        local = dt_util.as_local(utc)
        seconds = local.hour * 3600 + local.minute * 60 + local.second + local.microsecond / 1e6
        for minute in minutes:
            waits.append((minute * 60 - seconds) % 86400 or 86400)
        # a touch late rather than early, so the check lands on the far side of the boundary
        return min(waits) + 0.05 if waits else None

    # ---------- frame loop ----------

    async def _run(self) -> None:
        # The flag (not just cancellation) ends the loop: a cancel that races
        # with the wake event can be swallowed by wait_for on older Pythons.
        while not self._stopping:
            try:
                interval = await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - never let the loop die
                _LOGGER.exception("WLED Strip Gauges frame loop error")
                interval = 5.0
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    def _fps(self) -> float:
        fps = engine.num(self.settings["fps"], 0.0)
        if fps <= 0:
            fps = 25.0 if self.settings["transport"] == "ddp" else 5.0
        return engine.clamp(fps, 1.0, 60.0)

    async def _tick(self) -> float:
        """Render and push one frame; return seconds until the next one."""
        interval = await self._frame()
        change = self._next_change(dt_util.utcnow())
        return interval if change is None else min(interval, change)

    async def _frame(self) -> float:
        self._wake.clear()
        await self._health()
        now = time.monotonic()
        utc = dt_util.utcnow()
        bright = self._brightness(utc)

        frame: dict[int, tuple[int, int, int]] = {}
        overlays = []
        animated = False
        step = 1.0  # seconds between frames for bars that only creep with time

        preview = self._preview
        if preview and (now > preview[2] or max(preview[0]["start"], preview[0]["end"]) >= self.led_count):
            preview = self._preview = None

        def paint(bar: dict, ctx: dict, status: dict) -> list:
            pixels = engine.render_bar(bar, ctx)
            indices = engine.bar_leds(bar)
            for idx, px in zip(indices, pixels):
                if px is not None and 0 <= idx < self.led_count:
                    frame[idx] = px
            if bar["track"]["mode"] == "transparent":
                status["painted"] = led_ranges(idx for idx, px in zip(indices, pixels) if px is not None)
            return pixels

        for rt in self.runtimes:
            ctx = self._evaluate(rt, now, utc, bright)
            if preview and preview[0]["id"] == rt.bar["id"]:
                rt.status.update(visible=False, why="preview")
                continue  # the draft being edited replaces the saved bar
            if ctx is None:
                continue
            rt.status["color"] = self._bar_color(rt, paint(rt.bar, ctx, rt.status))
            if rt.easing or engine.is_animated(rt.bar):
                animated = True
            if rt.total:
                # a short timer on a long bar needs more than one frame a second
                step = min(step, rt.total / (engine.bar_length(rt.bar) * 4.0))

        if preview:
            pbar, pfrac, _ = preview
            draft = {"name": f"{pbar['name']} (preview)", "preview": pbar["id"],
                     "start": pbar["start"], "end": pbar["end"]}
            overlays.append(draft)
            value = engine.frac_to_value(pbar, 1.0 - pfrac if pbar["source"]["invert"] else pfrac)
            markers = []
            for marker in pbar["markers"]:
                mv = self._number(marker["entity"]) if marker["type"] == "entity" else engine.num(marker["value"], None)
                mf = None if mv is None else engine.value_to_frac(pbar, mv)
                markers.append(1.0 - mf if mf is not None and pbar["source"]["invert"] else mf)
            paint(
                pbar,
                {
                    "t": now,
                    "frac": pfrac,
                    "brightness": bright,
                    "rule": engine.pick_rule(pbar, value, pfrac * 100.0, self._state),
                    "markers": markers,
                },
                draft,
            )
            animated = True

        if self._identify:
            leds, until = self._identify
            if now > until:
                self._identify = None
            else:
                on = int(now * 4) % 2 == 0
                overlays.append({"name": "Identify LEDs", "painted": led_ranges(leds)})
                for idx in leds:
                    if 0 <= idx < self.led_count:
                        frame[idx] = (255, 255, 255) if on else BLACK
                animated = True

        if self._flash:
            leds, look, started, seconds = self._flash
            age = now - started
            if age > seconds or not self.settings["enabled"]:
                self._flash = None
            else:
                overlays.append({"name": "Strip flash", "painted": led_ranges(leds)})
                for idx, px in zip(leds, flash_pixels(look, len(leds), age)):
                    if idx >= self.led_count:
                        continue
                    frame[idx] = tuple(int(round(max(0.0, min(255.0, v * bright)))) for v in px)
                animated = True

        self._last_frame = frame
        self._frame_overlays = overlays
        self._frame_rev = self._rev
        if (
            self._sent
            and self.settings["transport"] == "json"
            and now - self._last_repaint >= REPAINT_INTERVAL
        ):
            self._sent = {k: (-1, -1, -1) for k in self._sent}
        # tell the per-bar entities when something they show has changed
        signature = tuple(
            (
                rt.bar["id"],
                rt.status.get("state"),
                round(rt.status.get("percent") or 0.0),
                rt.status.get("visible"),
                rt.status.get("text"),
                rt.status.get("color"),
            )
            for rt in self.runtimes
        )
        if signature != self._status_sig:
            self._status_sig = signature
            async_dispatcher_send(self.hass, f"{SIGNAL_STATUS}_{self.entry.entry_id}")
        try:
            await self._push(frame)
            if not self.online:
                self._last_health = 0.0  # refresh info soon
        except WledError as err:
            if self.online:
                _LOGGER.warning("Could not update WLED at %s: %s", self.host, err)
            self.online = False
            self._sent = {k: (-1, -1, -1) for k in self._sent}
            self._notify()
            return 10.0

        self._notify()
        if animated:
            return 1.0 / self._fps()
        if frame:
            # time-based bars creep forward; DDP also needs a keep-alive
            return max(step, 1.0 / self._fps())
        return HEALTH_INTERVAL

    @staticmethod
    def _bar_color(rt: BarRuntime, pixels: list) -> str | None:
        """The bar's colour at full strength: its brightest LED, ignoring the dark half of a blink."""
        best = max((px for px in pixels if px is not None), key=max, default=None)
        level = max(best) if best else 0
        if level <= 0:
            return rt.color
        if level < rt.color_peak * 0.6:
            rt.color_peak *= 0.9  # a dimmer frame: wait and see whether it stays dim
            return rt.color
        rt.color_peak = level
        rt.color = "%02x%02x%02x" % tuple(min(255, int(round(v * 255.0 / level))) for v in best[:3])
        return rt.color

    def _notify(self) -> None:
        if not self._listeners:
            return
        snapshot = self._snapshot()
        for listener in list(self._listeners):
            listener(snapshot)

    async def _push(self, frame: dict[int, tuple[int, int, int]]) -> None:
        transport = self.settings["transport"]
        segment = int(self.settings["segment"])
        count = self.led_count
        if self._owned_segment is not None and (transport != "json" or self._owned_segment != segment):
            await self._give_back()
        if transport != self._output_transport:
            self._active = False
            self._output_transport = transport
        power_on = bool(frame) and not self._active and bool(self.settings["auto_power"])

        if transport == "ddp":
            if frame:
                if power_on:
                    await self.client.post_state({"on": True})
                buf = bytearray(count * 3)
                for idx, (r, g, b) in frame.items():
                    buf[idx * 3 : idx * 3 + 3] = bytes((r, g, b))
                self.client.send_ddp(bytes(buf))
            # When nothing is shown we simply stop sending: WLED leaves realtime
            # mode by itself after ~2.5 s and resumes its own effect.
            self._active = bool(frame)
            return

        if not frame:
            if self._owned_segment is not None and self.settings["idle"] == "release":
                await self._give_back()
            elif self._sent:
                await self.client.set_pixels(segment, {i: BLACK for i in self._sent}, False)
                self._sent = {}
            self._active = False
            return

        target = dict(frame)
        for idx in self._sent:
            target.setdefault(idx, BLACK)  # LEDs of a bar that just hid
        changes = {i: c for i, c in target.items() if self._sent.get(i) != c}
        if changes or power_on:
            # A multi-request paint can fail after the first chunk has frozen WLED.
            self._owned_segment = segment
            await self.client.set_pixels(segment, changes, power_on)
            self._sent = target
            if len(changes) == len(target):  # everything was sent, not just what moved
                self._last_repaint = time.monotonic()
        self._active = True
