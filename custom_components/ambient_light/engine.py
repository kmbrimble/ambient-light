"""The ambient engine: one shared clock, one sender per light, context-keyed pause/release."""

from __future__ import annotations

import asyncio
import colorsys
import logging
import random
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from .colour import (
    BrightnessFade,
    ColourClock,
    Settings,
    Rgb,
    brightness_255,
    hue_to_rgb_float,
    min_rainbow_lap,
    rgb_to_hs_v,
)
from .const import (
    BLENDS,
    CONF_BLEND,
    CONF_FOLLOWER_SETTINGS,
    CONF_FOLLOWER_RATE_CAP,
    CONF_FOLLOWERS,
    CONF_MODE,
    CONF_OFFSET,
    CONF_PRIMARY,
    CONF_PRIMARY_RATE_CAP,
    CONF_SCALE,
    DEFAULTS,
    LIVE_OPTIONS,
    SCALE_MAX,
    SCALE_MIN,
    MODE_RAINBOW,
    MODES,
    RATE_CAP_DEFAULT,
    RATE_CAP_MAX,
    RATE_CAP_MIN,
    SLOW_PLATFORMS,
)

RATE_WINDOW = 60.0
_LOGGER = logging.getLogger(__name__)

EWMA_ALPHA = 0.3
MIN_RATE = 0.2
WARN_INTERVAL = 600.0
CONTEXT_MEMORY = 512
INFO_INTERVAL = 600.0
# After a light returns from unavailable/unknown its first reports are its own (stale) state, not a human's:
# for this long a colour/brightness deviation WITHOUT a user/parent context is ignored and we keep re-sending.
RECOVERY_GRACE = 8.0
# An empty-context change counts as someone else only if it moves this far from what we last sent.
# Anything smaller is rounding or an echo (tuya_local rewrites state from the device's own report).
# Colour is compared hue-agnostically (hue is unstable at low saturation): the largest difference on any
# channel of the two colours scaled to full value. 12 degrees of hue at full saturation moves the fastest
# channel by 12 x 255/60 = 51, so saturated colours keep the old 12 degree tolerance.
COLOUR_TOLERANCE = 12.0 * 255.0 / 60.0
BRIGHTNESS_TOLERANCE = 0.15 * 255
# A device behind a flaky link reports the last command that got through, not the latest: an empty-context
# report matching anything we sent in this window is a stale echo, not a person.
ECHO_HISTORY = 60.0
# Releases with these rules and NO user/parent context are "unexplained" and may be taken back automatically.
TAKEBACK_RULES = ("colour_deviation", "brightness_deviation", "colour_mode")


# Colour modes the engine never sends: a follower reporting one was changed by something else.
NON_COLOUR_MODES = {"color_temp", "white", "brightness", "onoff"}


def _gone(state) -> bool:
    """True for None, unavailable and unknown: a light that is not really there."""
    return state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)


def _has_origin(ctx) -> bool:
    """True if the context was started by a user or by another service call."""
    return bool(ctx.user_id or ctx.parent_id)


def _chroma_bright(data) -> tuple[Rgb | None, float, float | None]:
    """(colour at full value, value 0-1, brightness 0-255) from service data or state attributes.

    The colour is hs_color if present, else rgb_color, scaled so its largest channel is 255. The value is
    the largest channel of rgb_color / 255 (1 when only hs is given): a light that reports raw rgb and one
    that folds the dimming into brightness then give the same ``brightness x value``. None where absent.
    """
    hs = data.get("hs_color")
    rgb = data.get("rgb_color")
    colour: Rgb | None = None
    if hs:
        colour = tuple(c * 255.0 for c in colorsys.hsv_to_rgb(float(hs[0]) / 360.0, float(hs[1]) / 100.0, 1.0))
    elif rgb and max(rgb) > 0:
        top = float(max(rgb))
        colour = tuple(c * 255.0 / top for c in rgb)
    value = max(rgb) / 255.0 if rgb and max(rgb) > 0 else 1.0
    b = data.get("brightness")
    return colour, value, (float(b) if b is not None else None)


def _colour_diff(a: Rgb, b: Rgb) -> float:
    return max(abs(x - y) for x, y in zip(a, b))


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 1)


def rate_cap_for(hass: HomeAssistant, entity_id: str) -> float:
    """Default command-rate cap for an entity, from its platform."""
    entry = er.async_get(hass).async_get(entity_id)
    if entry is not None:
        return SLOW_PLATFORMS.get(entry.platform, RATE_CAP_DEFAULT)
    return RATE_CAP_DEFAULT


def resolve_cap(hass: HomeAssistant, entity_id: str, configured: Any) -> float:
    """The command-rate cap for an entity: the configured value (clamped to range), else the platform default."""
    try:
        value = float(configured)
    except (TypeError, ValueError):
        return rate_cap_for(hass, entity_id)
    return min(RATE_CAP_MAX, max(RATE_CAP_MIN, value))


def clamp_scale(value: Any) -> float:
    """A stored follower ``scale`` (a ratio; 1.0 = same as the primary) limited to the allowed range."""
    try:
        return min(SCALE_MAX, max(SCALE_MIN, float(value)))
    except (TypeError, ValueError):
        return 1.0


def follower_scales(options: dict[str, Any]) -> dict[str, float]:
    """Follower entity -> scale from an options mapping (missing = 1.0, so legacy entries read as 100 %)."""
    fsettings = options.get(CONF_FOLLOWER_SETTINGS) or {}
    return {e: clamp_scale((fsettings.get(e) or {}).get(CONF_SCALE, 1.0)) for e in options.get(CONF_FOLLOWERS, [])}


@dataclass(eq=False)
class Slot:
    """Per-light sender state."""

    entity_id: str
    primary: bool
    cap: float
    scale: float = 1.0
    offset: float = 0.0
    ewma: float | None = None
    in_flight: bool = False
    last_sent: tuple | None = None
    sent_colour: Rgb | None = None  # colour last sent, scaled to full value
    sent_value: float = 1.0  # its value (max channel / 255) for rgb commands
    sent_bright: float | None = None
    task: asyncio.Task | None = None
    sent: int = 0
    skipped: int = 0
    sent_times: deque = field(default_factory=lambda: deque(maxlen=2000))
    unavailable: bool = False
    grace_until: float = float("-inf")  # clock time until which an empty-context deviation is ignored
    history: deque = field(default_factory=lambda: deque(maxlen=400))  # (time, colour, value, brightness) we sent
    send_failed: bool = False  # a send failed: the next state report opens the grace window
    soft_down: bool = False  # the entity object says available=False while its state still reads on/off
    down_since: float | None = None  # clock time the light dropped out (hard or soft); None while it is there
    release_rule: str | None = None  # why a follower was released
    released_at: float = 0.0
    gate_on_until: float = 0.0
    gate_off_until: float = 0.0
    gate_stop_requested: bool = False
    takeback_ok: bool = False  # the release had no origin context: eligible for the automatic take-back

    @property
    def sent_hue(self) -> float | None:
        """Hue of the colour last sent (for logs and tests; unstable at low saturation)."""
        return None if self.sent_colour is None else rgb_to_hs_v(self.sent_colour)[0]

    @property
    def sent_sat(self) -> float | None:
        return None if self.sent_colour is None else rgb_to_hs_v(self.sent_colour)[1]

    @property
    def rate(self) -> float:
        """Effective steps/s = min(cap, 0.9 / EWMA round trip)."""
        if not self.ewma or self.ewma <= 0:
            return self.cap
        return max(MIN_RATE, min(self.cap, 0.9 / self.ewma))


class Engine:
    """Drives the primary and followers. All time comes from ``clock``."""

    def __init__(
        self,
        hass: HomeAssistant,
        options: dict[str, Any],
        *,
        follower_gates: dict[str, dict[str, str]] | None = None,
        clock: Callable[[], float] | None = None,
        rng: random.Random | None = None,
        run_senders: bool = True,
        create_task: Callable[..., asyncio.Task] | None = None,
    ) -> None:
        self.hass = hass
        self._clock = clock or time.monotonic
        self._run_senders = run_senders
        self._create_task = create_task or (
            lambda coro, name: hass.async_create_background_task(coro, name)
        )
        self.settings = Settings.from_options(options)
        # Options the engine was built from, less the live ones (blend, rate caps): a change to anything
        # else needs a reload.
        self._base_options = self._reload_options(options)
        mode = options.get(CONF_MODE, DEFAULTS[CONF_MODE])
        self.default_mode = mode if mode in MODES else DEFAULTS[CONF_MODE]
        self.colour = ColourClock(self.settings, rng)
        self.bright = BrightnessFade(100.0)

        self.primary_id: str = options[CONF_PRIMARY]
        fsettings = options.get(CONF_FOLLOWER_SETTINGS, {})
        self.slots: dict[str, Slot] = {
            self.primary_id: Slot(
                self.primary_id,
                True,
                resolve_cap(hass, self.primary_id, options.get(CONF_PRIMARY_RATE_CAP)),
            )
        }
        for eid in options.get(CONF_FOLLOWERS, []):
            fs = fsettings.get(eid, {})
            self.slots[eid] = Slot(
                eid,
                False,
                resolve_cap(hass, eid, options.get(CONF_FOLLOWER_RATE_CAP)),
                scale=clamp_scale(fs.get(CONF_SCALE, 1.0)),
                offset=float(fs.get(CONF_OFFSET, 0.0)),
            )
        self.follower_ids = [e for e in self.slots if e != self.primary_id]

        self.follower_gates = {
            eid: requirements for eid, requirements in (follower_gates or {}).items()
            if eid in self.follower_ids
        }
        self._gated_owned: set[str] = set()
        self.on = False
        self.paused = False
        self.mode = self.default_mode
        self.released: set[str] = set()
        self.started = False
        self.primary_unavailable_count = 0
        self.failed_command_count = 0
        self._listeners: list[Callable[[], None]] = []
        self._ctx_ids: deque[str] = deque(maxlen=CONTEXT_MEMORY)
        self._ctx_set: set[str] = set()
        self._unsub: Callable[[], None] | None = None
        self._unsub_gates: Callable[[], None] | None = None
        self._unsub_calls: Callable[[], None] | None = None
        self._last_warn = -WARN_INTERVAL
        self._info_last: dict[tuple[str, str], float] = {}

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` after any change of engine state; returns the unsubscribe function."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def on_change(self) -> None:
        for listener in list(self._listeners):
            listener()

    # ------------------------------------------------------------------
    # Context bookkeeping
    # ------------------------------------------------------------------
    def new_context(self) -> Context:
        """A fresh Context that we remember as ours (before the call is made)."""
        ctx = Context()
        if len(self._ctx_ids) == self._ctx_ids.maxlen:
            self._ctx_set.discard(self._ctx_ids[0])
        self._ctx_ids.append(ctx.id)
        self._ctx_set.add(ctx.id)
        return ctx

    def is_ours(self, ctx: Context | None) -> bool:
        """True if the context (or its parent) was issued by this engine."""
        return ctx is not None and (ctx.id in self._ctx_set or ctx.parent_id in self._ctx_set)

    # ------------------------------------------------------------------
    # Derived values
    # ------------------------------------------------------------------
    @property
    def primary_rate(self) -> float:
        return self.slots[self.primary_id].rate

    @property
    def blend(self) -> str:
        return self.settings.blend

    def set_blend(self, blend: str, notify: bool = True) -> None:
        """Change the blend live. Fades already under way finish as planned; the next one uses it."""
        if blend not in BLENDS:
            raise ValueError(f"unknown blend {blend}")
        if blend != self.settings.blend:
            self.settings.blend = blend
            if notify:
                self.on_change()

    @staticmethod
    def _reload_options(options: dict[str, Any]) -> dict[str, Any]:
        """The options a change of which needs a reload: everything but the live ones and follower scales."""
        out = {k: v for k, v in options.items() if k not in LIVE_OPTIONS}
        if isinstance(out.get(CONF_FOLLOWER_SETTINGS), dict):
            out[CONF_FOLLOWER_SETTINGS] = {
                e: {k: v for k, v in (fs or {}).items() if k != CONF_SCALE}
                for e, fs in out[CONF_FOLLOWER_SETTINGS].items()
            }
        return out

    def options_changed(self, options: dict[str, Any]) -> bool:
        """True if ``options`` differ from the engine's in anything but the live ones (needs a reload)."""
        return self._reload_options(options) != self._base_options

    def apply_options(self, options: dict[str, Any]) -> None:
        """Apply the live options (see ``LIVE_OPTIONS``). Callers have checked ``options_changed`` is False.

        Idempotent: entities call it with the options they are about to store, and the entry's update
        listener calls it again with the stored ones. No colour jumps: a Random/Drift fade keeps the
        duration planned at its pick and the next pick starts from the colour on display; Rainbow advances
        its phase with the old lap before the new one takes over.

        Everything derived from a slot's rate (effective rate, Rainbow minimum lap, the wheel speed cap,
        OKLab fade durations, the sender cadence) reads ``slot.rate``.
        """
        now = self._clock()
        if self.on:
            self.colour.hue_at(now, self.primary_rate)  # advance with the old settings first
        s = self.settings
        new = Settings.from_options(options)
        interval_changed = new.interval != s.interval
        s.interval, s.hue_speed, s.rainbow_lap = new.interval, new.hue_speed, new.rainbow_lap
        s.min_jump, s.max_jump = new.min_jump, new.max_jump
        s.auto_takeback = new.auto_takeback
        if interval_changed and self.on:
            self.colour.reschedule(now)
        self.colour.set_direction(new.rainbow_direction, now, self.primary_rate)
        self.set_blend(new.blend, notify=False)
        mode = options.get(CONF_MODE, DEFAULTS[CONF_MODE])
        if mode in MODES:
            self.set_default_mode(mode, notify=False)
        scales = follower_scales(options)
        for slot in self.slots.values():
            key = CONF_PRIMARY_RATE_CAP if slot.primary else CONF_FOLLOWER_RATE_CAP
            slot.cap = resolve_cap(self.hass, slot.entity_id, options.get(key))
            if not slot.primary and slot.entity_id in scales:
                slot.scale = scales[slot.entity_id]
        self.on_change()

    def set_default_mode(self, mode: str, notify: bool = True) -> None:
        """Set the default mode (what turn_on uses) and, if the light is on, switch the running effect."""
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode}")
        self.default_mode = mode
        if self.on and mode != self.mode:
            self.mode = mode
            self.colour.set_mode(mode, self._clock())
            self._reset_sent()
        if notify:
            self.on_change()

    def rate_caps(self) -> dict[str, float]:
        """The configured (or platform default) command-rate cap per light."""
        return {s.entity_id: s.cap for s in self.slots.values()}

    def readopt_followers(self, only_off: bool = True) -> list[str]:
        """Move released followers back to adopted; returns those moved.

        With ``only_off`` only followers currently ``off`` qualify (unavailable, unknown and on ones are
        left alone); otherwise every released ungated follower qualifies. Gated followers
        must be off to re-adopt, and the sender still checks the gate before sending.
        This does not turn on the virtual light or resume a paused cycle.
        """
        moved = []
        for eid in sorted(self.released):
            if only_off or eid in self.follower_gates:
                state = self.hass.states.get(eid)
                if state is None or state.state != STATE_OFF:
                    continue
            moved.append(eid)
        for eid in moved:
            self.released.discard(eid)
            slot = self.slots[eid]
            slot.last_sent = None  # resend even if the colour has not changed
            slot.sent_colour = slot.sent_bright = None
            slot.history.clear()
        if moved:
            self.on_change()
        return moved

    @property
    def adopted(self) -> list[str]:
        return [
            eid for eid in self.follower_ids
            if eid not in self.released and self._gate_open(eid) is True
        ]

    def _gate_open(self, eid: str) -> bool | None:
        """Whether every required state matches, or None while an input is unknown."""
        requirements = self.follower_gates.get(eid, {})
        matches = True
        for key, expected in requirements.items():
            state = self.hass.states.get(key)
            if _gone(state):
                return None
            matches &= state.state == expected
        return matches

    @callback
    def _gate_changed(self, event: Event) -> None:
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if old is None or new is None or old.state != new.state:
            self.on_change()

    @property
    def brightness_target_pct(self) -> float:
        return self.bright.target

    @property
    def min_lap(self) -> float:
        return min_rainbow_lap(self.settings.max_step, self.primary_rate)

    @property
    def active(self) -> bool:
        return self.started and self.on and not self.paused

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    @callback
    def async_begin(self) -> None:
        """Called once HA has started: subscribe and (if on) begin sending."""
        if self.started:
            return
        self.started = True
        self._unsub = async_track_state_change_event(
            self.hass, list(self.slots), self._handle_state_event
        )
        self._unsub_calls = self.hass.bus.async_listen(EVENT_CALL_SERVICE, self._handle_service_call)
        if self.follower_gates:
            watched = {key for requirements in self.follower_gates.values() for key in requirements}
            self._unsub_gates = async_track_state_change_event(self.hass, watched, self._gate_changed)
        pstate = self.hass.states.get(self.primary_id)
        if _gone(pstate):
            self._set_down(self.slots[self.primary_id])
            self.primary_unavailable_count += 1
        self._sync_tasks()

    async def async_shutdown(self) -> None:
        """Cancel everything (unload)."""
        self.started = False
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._unsub_calls:
            self._unsub_calls()
            self._unsub_calls = None
        if self._unsub_gates:
            self._unsub_gates()
            self._unsub_gates = None
        await self._cancel_tasks()

    def _sync_tasks(self) -> None:
        """Spawn or cancel the sender tasks to match the active flag."""
        for slot in self.slots.values():
            running = slot.task is not None and not slot.task.done()
            gated = slot.entity_id in self.follower_gates
            needed = self.active or (self.started and gated)
            if needed and self._run_senders and not running:
                slot.task = self._create_task(
                    self._sender_loop(slot), f"ambient_light sender {slot.entity_id}"
                )
            elif not needed and running:
                slot.task.cancel()

    async def _cancel_tasks(self, keep_gated: bool = False) -> None:
        slots = [s for s in self.slots.values() if not keep_gated or s.entity_id not in self.follower_gates]
        tasks = [s.task for s in slots if s.task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for slot in slots:
            slot.task = None
            slot.in_flight = False

    def _reset_sent(self) -> None:
        for s in self.slots.values():
            s.last_sent = None
            s.sent_colour = s.sent_bright = None
            s.history.clear()
            s.send_failed = False

    # ------------------------------------------------------------------
    # Commands from the virtual light
    # ------------------------------------------------------------------
    async def async_turn_on(
        self,
        mode: str | None = None,
        brightness_pct: float | None = None,
        transition: float | None = None,
    ) -> None:
        """Start or resume. Clears ``paused``."""
        now = self._clock()
        was_on = self.on
        if mode is not None and mode not in MODES:
            raise ValueError(f"unknown mode {mode}")
        if mode is not None:
            self.default_mode = mode  # one source of truth: the effect chosen is the new default
        if not was_on:
            self.released.intersection_update(self.follower_gates)
            self.mode = mode or self.default_mode
            self.colour.start(self.mode, now, hue=self._last_hue)
            if brightness_pct is not None:
                if transition:
                    self.bright.set_target(1, now, 0)
                    self.bright.set_target(brightness_pct, now, transition)
                else:
                    self.bright.set_target(brightness_pct, now, 0)
        else:
            if mode is not None and mode != self.mode:
                self.mode = mode
                self.colour.set_mode(mode, now)
            if brightness_pct is not None:
                fade = self.settings.brightness_fade if transition is None else transition
                self.bright.set_target(brightness_pct, now, fade)
        self.on = True
        self.paused = False
        self._reset_sent()
        self._sync_tasks()
        self.on_change()

    async def async_turn_off(self) -> None:
        """Stop, switch the primary and adopted followers off, clear paused."""
        self.on = False
        self.paused = False
        self._last_hue = self.colour.hue_at(self._clock(), self.primary_rate)
        # Gated senders finish an in-flight command before switching off, even if
        # the cycle is restarted while the command is outstanding.
        for eid in self._gated_owned:
            self.slots[eid].gate_stop_requested = True
        await self._cancel_tasks(keep_gated=True)
        self._reset_sent()
        if self.started:
            targets = [self.primary_id, *(eid for eid in self.adopted if eid not in self.follower_gates)]
            await asyncio.gather(
                *(self._send_off(eid) for eid in targets),
                *(self.async_tick(self.slots[eid]) for eid in self._gated_owned),
            )
        self.on_change()

    async def _send_off(self, entity_id: str) -> None:
        try:
            await self.hass.services.async_call(
                "light",
                "turn_off",
                {"entity_id": entity_id},
                blocking=True,
                context=self.new_context(),
            )
        except Exception as err:  # noqa: BLE001 - never let one light break turn_off
            self._note_failure(entity_id, err)

    def set_brightness(
        self, pct: float, transition: float | None = None, resume_paused: bool = False
    ) -> None:
        """Update the target; fade if running. Never turns on.

        Resumes a paused cycle only when ``resume_paused`` is set, the light is on and the target changes.
        """
        now = self._clock()
        fade = self.settings.brightness_fade if transition is None else transition
        old = self.bright.target
        if resume_paused and self.on and self.paused and pct != old:
            _LOGGER.warning(
                "Resuming paused cycle: brightness target changed from %.0f%% to %.0f%%", old, pct
            )
            self.bright.set_target(pct, now, fade)
            self.paused = False
            self._reset_sent()
            self._sync_tasks()
            self.on_change()
            return
        if not self.active:
            fade = 0.0
        self.bright.set_target(pct, now, fade)
        self.on_change()

    # ------------------------------------------------------------------
    # Restore
    # ------------------------------------------------------------------
    _last_hue: float | None = None

    def restore_data(self) -> dict[str, Any]:
        hue = self._last_hue
        if self.on:
            hue = self.colour.current(self._clock())
        ungated_owned = {
            eid for eid in self.follower_ids if eid not in self.follower_gates and eid not in self.released
        } if self.on else set()
        return {
            "on": self.on,
            "paused": self.paused,
            "mode": self.mode,
            "brightness_pct": self.bright.target,
            "hue": hue,
            "released": sorted(self.released),
            "owned_followers": sorted(ungated_owned | self._gated_owned),
        }

    def apply_restored(self, data: dict[str, Any]) -> None:
        now = self._clock()
        mode = data.get("mode")
        if mode in MODES:
            self.mode = mode
            if data.get("on"):
                self.default_mode = mode  # one source of truth while running
        pct = data.get("brightness_pct")
        if isinstance(pct, int | float):
            self.bright.set_target(float(pct), now, 0)
        hue = data.get("hue")
        self._last_hue = float(hue) if isinstance(hue, int | float) else None
        self.released = {e for e in data.get("released", []) if e in self.follower_ids}
        self.on = bool(data.get("on"))
        self.paused = bool(data.get("paused")) and self.on
        # Older versions recorded adoption as a running cycle without a release.
        previously_owned = data.get("owned_followers", self.follower_ids if self.on else [])
        self._gated_owned = (set(previously_owned) & self.follower_gates.keys()) - self.released
        if self.on:
            # Colour starts afresh from the restored hue; no fade needed.
            self.colour.start(self.mode, now, hue=self._last_hue)

    # ------------------------------------------------------------------
    # State listeners (pause / release / adopt)
    # ------------------------------------------------------------------
    @callback
    def _handle_state_event(self, event: Event) -> None:
        eid = event.data["entity_id"]
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if eid == self.primary_id:
            self._primary_event(old, new)
        else:
            self._follower_event(eid, old, new)

    @callback
    def _handle_service_call(self, event: Event) -> None:
        """A light service call that is not ours, aimed at the primary or a follower, is a manual change.

        The state write is not enough on its own: an entity keeps ONE context (the last service call to it,
        reused for ~5 s), so our next command, 0.5 s later, can overwrite the user's before the device's
        answer is written, and the state then carries OUR context (see ``is_ours``). The call event always
        carries the caller's own context. Only turn_on for followers: a foreign turn_off is handled by the
        state path, which knows about handing a released follower back.
        """
        data = event.data
        if data.get("domain") != "light" or self.is_ours(event.context):
            return
        service = data.get("service")
        if service not in ("turn_on", "turn_off", "toggle"):
            return
        ids = (data.get("service_data") or {}).get("entity_id")
        ids = [ids] if isinstance(ids, str) else (ids or [])
        if self.primary_id in ids and self.active:
            slot = self.slots[self.primary_id]
            self._log_call("Pausing", self.primary_id, service, event.context, slot)
            self.paused = True
            self._sync_tasks()
            self.on_change()
        if service in ("turn_on", "toggle"):
            for eid in ids:
                if (
                    eid in self.slots and eid != self.primary_id and eid not in self.released
                    and (self.on or eid in self.follower_gates)
                ):
                    self._log_call("Releasing", eid, service, event.context, self.slots[eid])
                    self._mark_released(self.slots[eid], "service_call", False)
                    self.released.add(eid)
                    self.on_change()

    def _log_call(self, action: str, eid: str, service: str, ctx: Context, slot: Slot) -> None:
        _LOGGER.warning(
            "%s %s: rule=service_call light.%s context(user_id=%s parent_id=%s ours=False) sent(hue=%s bright=%s)",
            action, eid, service, ctx.user_id, ctx.parent_id, _r(slot.sent_hue), slot.sent_bright,
        )

    def _primary_event(self, old, new) -> None:
        slot = self.slots[self.primary_id]
        if _gone(new):
            if not slot.unavailable:
                self.primary_unavailable_count += 1
            self._set_down(slot)
            return
        if self._refresh_soft(slot):
            return  # its entity is down: whatever it reports now is not a person
        recovered = slot.unavailable or _gone(old)
        slot.unavailable = False
        if recovered:
            self._resync(slot)
        elif slot.send_failed:
            self._failed_send_resync(slot)
        if not self.active:
            return
        ctx = new.context
        if recovered:
            # Integration-originated recovery (empty context) or our own echo: carry on.
            if self.is_ours(ctx) or not _has_origin(ctx):
                return
            rule = "recovery_with_origin"
        elif new.state == STATE_OFF and old.state != STATE_OFF:
            # While active the engine never turns the primary off, so ANY transition to off is
            # someone else, whatever the context (HA reuses a context for ~5 s after our commands).
            rule = "off"
        elif self.is_ours(ctx):
            return
        elif _has_origin(ctx):
            rule = "origin"
        elif self._in_grace(slot):
            slot.last_sent = None  # just back from unavailable: its report is its own old state; keep re-sending
            return
        else:
            # An empty context is not evidence of a human (device pushes, rounded echoes).
            rule = self._deviation(slot, new)
            if rule is None or self._stale_echo(slot, new, rule):
                return
        self._log_decision("Pausing", self.primary_id, rule, new, slot, old)
        self.paused = True
        self._sync_tasks()
        self.on_change()

    def _follower_event(self, eid: str, old, new) -> None:
        slot = self.slots[eid]
        if _gone(new):
            self._set_down(slot)
            return
        if self._refresh_soft(slot):
            return
        recovered = slot.unavailable or _gone(old)
        slot.unavailable = False
        if recovered:
            self._resync(slot)
        elif slot.send_failed:
            self._failed_send_resync(slot)
        if new.state == STATE_ON:
            slot.gate_on_until = 0.0
        elif new.state == STATE_OFF and (self.is_ours(new.context) or not _has_origin(new.context)):
            if slot.gate_off_until:
                self._finish_gate_off(slot)
                return
            if slot.gate_on_until > self._clock() and old is not None and old.state == STATE_OFF:
                return  # an attribute refresh is not an acknowledgement of a pending turn-on
        if not self.on and eid not in self.follower_gates:
            return
        if eid in self.follower_gates and eid not in self._gated_owned and eid not in self.released:
            if new.state == STATE_ON and not self.is_ours(new.context):
                self._release(eid, "manual_on", new, old)
            return
        # The engine only ever sends hs/rgb: a follower that BECOMES colour-temp/white/brightness-only
        # was changed on the device, whatever the context says.
        mode = new.attributes.get("color_mode")
        if (
            new.state == STATE_ON
            and mode in NON_COLOUR_MODES
            and (old is None or old.attributes.get("color_mode") != mode)
        ):
            self._release(eid, "colour_mode", new, old)
            return
        ctx = new.context
        if self.is_ours(ctx):
            return
        if recovered and not _has_origin(ctx):
            return  # startup / integration re-reporting: adopted stays adopted, released stays released
        if new.state == STATE_OFF and eid in self.released:
            # Hand a released follower back only on a genuine on->off of one that was ALREADY released
            # before this event (or returned from unavailable carrying an origin context: a user's off). An off->off write (a device echo or attribute refresh right after the
            # release) must not re-adopt it, or the next tick would turn it back on.
            if (old is not None and old.state == STATE_ON) or recovered:
                self.released.discard(eid)
                slot.last_sent = None
                self.on_change()
            return
        if _has_origin(ctx):
            self._release(eid, "origin", new, old)
        elif new.state == STATE_OFF:
            self._release(eid, "off", new, old)
        elif self._in_grace(slot):
            slot.last_sent = None  # just back from unavailable: its report is its own old state; keep re-sending
        else:
            rule = self._deviation(slot, new)
            if rule is not None and not self._stale_echo(slot, new, rule):
                self._release(eid, rule, new, old)

    def _resync(self, slot: Slot) -> None:
        """A light is back from unavailable/unknown: it lost our colour. Resend on the next tick and open the grace window."""
        slot.last_sent = None
        slot.sent_colour = slot.sent_bright = None
        slot.grace_until = self._clock() + RECOVERY_GRACE
        slot.send_failed = False
        if slot.down_since is not None:
            # Echo history must cover the whole dropout: freeze the age of what we sent before it.
            gap = self._clock() - slot.down_since
            slot.history = deque(
                ((t + gap, *rest) for t, *rest in slot.history if slot.down_since - t <= ECHO_HISTORY),
                maxlen=slot.history.maxlen,
            )
            if slot.gate_on_until:
                slot.gate_on_until += gap
            slot.down_since = None
        if self.on:
            _LOGGER.info(
                "%s is back from unavailable or a failed send: resyncing (colour re-sent on the next step; deviations without a user context ignored for %.0f s)",
                slot.entity_id, RECOVERY_GRACE,
            )

    def _failed_send_resync(self, slot: Slot) -> None:
        """The first state report after a failed send is the device catching up (or still stale): open the grace window."""
        slot.send_failed = False
        self._resync(slot)

    def _stale_echo(self, slot: Slot, new, rule: str) -> bool:
        """True if an empty-context ``new`` matches a colour (and brightness, if reported) we sent within ECHO_HISTORY.

        The light is lagging: it shows the last command that got through. Resend instead of releasing/pausing.
        A colour we never sent still counts as someone else.
        """
        colour, value, bright = _chroma_bright(new.attributes)
        now = self._clock()
        while slot.history and now - slot.history[0][0] > ECHO_HISTORY:
            slot.history.popleft()
        for _t, h_colour, h_value, h_bright in slot.history:
            if colour is not None and h_colour is not None and _colour_diff(colour, h_colour) > COLOUR_TOLERANCE:
                continue
            if bright is not None and h_bright is not None and abs(bright * value - h_bright * h_value) > BRIGHTNESS_TOLERANCE:
                continue
            slot.last_sent = None  # resend the current colour on the next step
            key = (slot.entity_id, "stale_echo")
            if now - self._info_last.get(key, -INFO_INTERVAL) >= INFO_INTERVAL:
                self._info_last[key] = now
                _LOGGER.info(
                    "%s reported a colour we sent earlier (rule=%s would have fired, hue=%s): stale echo, resending",
                    slot.entity_id, rule, _r(rgb_to_hs_v(colour)[0]) if colour is not None else None,
                )
            return True
        return False

    # -- availability --------------------------------------------------
    def _set_down(self, slot: Slot) -> None:
        """Mark a light as dropped out (hard or soft) and remember when, so the echo history can cover the gap."""
        slot.unavailable = True
        if slot.down_since is None:
            slot.down_since = self._clock()

    def _entity_available(self, entity_id: str) -> bool | None:
        """The live entity's ``available`` flag, from the light EntityComponent; None if it cannot be found.

        A device whose integration stops answering (tuya_local) can stay ``on`` in the state machine while
        its entity object reports ``available=False``: HA then skips every service call to it with a log line
        and no exception. The state never changes, so only the entity object shows it.
        """
        component = self.hass.data.get("light")
        get_entity = getattr(component, "get_entity", None)
        if get_entity is None:
            return None
        try:
            entity = get_entity(entity_id)
        except Exception:  # noqa: BLE001 - never let a lookup break the engine
            return None
        available = getattr(entity, "available", None) if entity is not None else None
        return available if isinstance(available, bool) else None

    def _refresh_soft(self, slot: Slot) -> bool:
        """Track a soft dropout (state on/off but the entity not available). True while the light is down.

        Going down: mark it, count it (primary), log at info once. Coming back: the same recovery as an
        unavailable -> available state change (resync, grace window, echo history kept across the gap).
        """
        available = self._entity_available(slot.entity_id)
        if available is False:
            if not slot.soft_down:
                slot.soft_down = True
                self._set_down(slot)
                if slot.primary:
                    self.primary_unavailable_count += 1
                _LOGGER.info(
                    "%s is not available (its state still reads %s): skipping sends until it is back",
                    slot.entity_id, getattr(self.hass.states.get(slot.entity_id), "state", None),
                )
            return True
        if slot.soft_down:
            slot.soft_down = False
            if not _gone(self.hass.states.get(slot.entity_id)):  # a hard unavailable is the state path's to resolve
                slot.unavailable = False
                _LOGGER.info("%s is available again", slot.entity_id)
                self._resync(slot)
        return False

    def _in_grace(self, slot: Slot) -> bool:
        return self._clock() < slot.grace_until

    def _deviation(self, slot: Slot, new) -> str | None:
        """Rule name if ``new`` moved materially away from what we last sent, else None."""
        colour, value, bright = _chroma_bright(new.attributes)
        if colour is not None and slot.sent_colour is not None:
            if _colour_diff(colour, slot.sent_colour) > COLOUR_TOLERANCE:
                return "colour_deviation"
        if bright is not None and slot.sent_bright is not None:
            if abs(bright * value - slot.sent_bright * slot.sent_value) > BRIGHTNESS_TOLERANCE:
                return "brightness_deviation"
        return None

    def _log_decision(self, action: str, eid: str, rule: str, new, slot: Slot, old=None) -> None:
        """Debug always; WARNING (debug logging resets on restart), at most once per light and rule per 10 min."""
        colour, _value, bright = _chroma_bright(new.attributes)
        hs = rgb_to_hs_v(colour) if colour is not None else (None, None, None)
        ctx = new.context
        msg = (
            "%s %s: rule=%s context(user_id=%s parent_id=%s ours=%s) state=%s "
            "sent(hue=%s sat=%s bright=%s) reported(hue=%s sat=%s bright=%s) old_state=%s"
        )
        args = (
            action, eid, rule, ctx.user_id, ctx.parent_id, self.is_ours(ctx), new.state,
            _r(slot.sent_hue), _r(slot.sent_sat), slot.sent_bright, _r(hs[0]), _r(hs[1]), bright,
            old.state if old is not None else None,
        )
        _LOGGER.debug(msg, *args)
        now = self._clock()
        key = (eid, rule)
        if now - self._info_last.get(key, -INFO_INTERVAL) >= INFO_INTERVAL:
            self._info_last[key] = now
            _LOGGER.warning(msg, *args)

    def _release(self, eid: str, rule: str, new, old=None) -> None:
        if eid not in self.released:
            self._log_decision("Releasing", eid, rule, new, self.slots[eid], old)
            self._mark_released(self.slots[eid], rule, rule in TAKEBACK_RULES and not _has_origin(new.context))
            self.released.add(eid)
            self.on_change()

    def _mark_released(self, slot: Slot, rule: str, takeback_ok: bool) -> None:
        self._gated_owned.discard(slot.entity_id)
        slot.gate_on_until = slot.gate_off_until = 0.0
        slot.gate_stop_requested = False
        slot.release_rule, slot.released_at, slot.takeback_ok = (
            rule, self._clock(), takeback_ok and slot.entity_id not in self.follower_gates
        )

    def _maybe_take_back(self, slot: Slot, state) -> None:
        """Re-adopt a follower released for an unexplained change once the configured minutes have passed.

        Only releases with no user/parent context and a deviation / colour-mode rule qualify (never a service
        call or an off). The light must still be on at that moment; if it is not, the take-back is cancelled.
        """
        minutes = self.settings.auto_takeback
        if minutes <= 0 or not slot.takeback_ok or self._clock() - slot.released_at < minutes * 60.0:
            return
        if state.state != STATE_ON:
            slot.takeback_ok = False
            return
        self.released.discard(slot.entity_id)
        slot.takeback_ok = False
        slot.last_sent = None
        slot.sent_colour = slot.sent_bright = None
        slot.history.clear()
        _LOGGER.warning(
            "Taking %s back after %.0f min: it was released for rule=%s with no user context (auto take-back)",
            slot.entity_id, minutes, slot.release_rule,
        )
        self._resync(slot)
        self.on_change()

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------
    async def _sender_loop(self, slot: Slot) -> None:
        due = self._clock()
        while True:
            await self.async_tick(slot)
            rate = slot.rate
            if slot.entity_id in self.follower_gates and (
                not self.active or self._gate_open(slot.entity_id) is not True
            ):
                rate = min(rate, 1.0)
            due += 1.0 / rate
            delay = due - self._clock()
            if delay < 0:
                due = self._clock()
                delay = 0.0
            await asyncio.sleep(delay)

    async def async_tick_all(self) -> None:
        """One tick for every light, concurrently (test driver)."""
        await asyncio.gather(*(self.async_tick(s) for s in self.slots.values()))

    def build_command(self, slot: Slot, now: float) -> tuple[dict[str, Any], tuple]:
        """Service data and a comparable key for a light at time ``now``."""
        rgb = self.colour.rgb_at(now, self.primary_rate)
        b = brightness_255(self.bright.value_at(now))
        data: dict[str, Any] = {"entity_id": slot.entity_id}
        if slot.primary:
            ints = tuple(round(c) for c in rgb)
            data.update(rgb_color=list(ints), brightness=b)
            return data, (ints, b)
        state = self.hass.states.get(slot.entity_id)
        modes = (state.attributes.get("supported_color_modes") if state else None) or []
        if self.mode == MODE_RAINBOW:
            # Rainbow always rides the wheel; followers may be phase-offset.
            hue = (self.colour.current(now) + slot.offset) % 360.0
            rgb = hue_to_rgb_float(hue)
        if "hs" in modes:
            # Integer hue/saturation: the device reports back exactly what was sent. hs has no value, so
            # the colour's value (below 1 for a mid-blend colour) goes into the brightness instead.
            h, sat, v = rgb_to_hs_v(rgb)
            hs = (round(h) % 360, round(sat))
            b = max(1, min(255, round(b * slot.scale * v)))
            data.update(hs_color=list(hs), brightness=b)
            return data, (hs, b)
        b = max(1, min(255, round(b * slot.scale)))
        ints = tuple(round(c) for c in rgb)
        data.update(rgb_color=list(ints), brightness=b)
        return data, (ints, b)

    def _finish_gate_off(self, slot: Slot) -> None:
        self._gated_owned.discard(slot.entity_id)
        slot.gate_on_until = slot.gate_off_until = 0.0
        slot.gate_stop_requested = False
        slot.last_sent = None
        self.on_change()

    async def _gated_tick_allowed(self, slot: Slot) -> bool:
        eid = slot.entity_id
        state = self.hass.states.get(eid)
        if not self.started or _gone(state) or self._refresh_soft(slot):
            return False
        eligible = self._gate_open(eid) if self.on else False
        if eligible is None:
            return False
        now = self._clock()
        if eid in self._gated_owned and (not eligible or slot.gate_stop_requested or slot.gate_off_until):
            if state.state == STATE_ON and now >= slot.gate_off_until:
                slot.gate_on_until = 0.0
                slot.gate_off_until = now + RECOVERY_GRACE
                slot.in_flight = True
                try:
                    await self._send_off(eid)
                finally:
                    slot.in_flight = False
                state = self.hass.states.get(eid)
            # A late turn-on report must still be followed by a shutdown. Give the device
            # the same acknowledgement window as the engine's colour echo history.
            if (
                state is not None and state.state == STATE_OFF
                and eid in self._gated_owned and now >= slot.gate_on_until
            ):
                self._finish_gate_off(slot)
            return False
        return eligible and (eid in self._gated_owned or state.state == STATE_OFF)

    async def async_tick(self, slot: Slot) -> None:
        """Sample the shared clock and send ONE command, or skip. Never queues."""
        if slot.in_flight:
            slot.skipped += 1
            return
        gated = slot.entity_id in self.follower_gates
        if gated and not await self._gated_tick_allowed(slot):
            return
        if not self.active:
            return
        state = self.hass.states.get(slot.entity_id)
        if state is None or state.state == STATE_UNAVAILABLE:
            self._set_down(slot)  # whatever the events said: its return must count as a recovery
            return
        if self._refresh_soft(slot):
            return
        if not slot.primary and slot.entity_id in self.released:
            self._maybe_take_back(slot, state)
            return
        now = self._clock()
        data, key = self.build_command(slot, now)
        if key == slot.last_sent:
            return
        ctx = self.new_context()
        slot.sent_colour, slot.sent_value, slot.sent_bright = _chroma_bright(data)  # before the await: echoes land during it
        slot.history.append((self._clock(), slot.sent_colour, slot.sent_value, slot.sent_bright))
        while slot.history and self._clock() - slot.history[0][0] > ECHO_HISTORY:
            slot.history.popleft()
        slot.in_flight = True
        if gated:
            self._gated_owned.add(slot.entity_id)
            if state.state == STATE_OFF:
                slot.gate_on_until = float("inf")
        t0 = self._clock()
        try:
            await self.hass.services.async_call(
                "light", "turn_on", data, blocking=True, context=ctx
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            slot.last_sent = None
            slot.send_failed = True  # the next state report opens the grace window
            if _gone(self.hass.states.get(slot.entity_id)):
                self._set_down(slot)  # the send failed because the light dropped out
            self._note_failure(slot.entity_id, err)
        else:
            slot.last_sent = key
            slot.sent += 1
            slot.sent_times.append(self._clock())
            rtt = max(0.0, self._clock() - t0)
            slot.ewma = rtt if slot.ewma is None else EWMA_ALPHA * rtt + (1 - EWMA_ALPHA) * slot.ewma
        finally:
            if slot.gate_on_until == float("inf"):
                # Even a service error can follow a dispatched device command.
                slot.gate_on_until = self._clock() + ECHO_HISTORY
            slot.in_flight = False

    def _note_failure(self, entity_id: str, err: Exception) -> None:
        self.failed_command_count += 1
        _LOGGER.debug("Command to %s failed: %r", entity_id, err)
        now = self._clock()
        if now - self._last_warn >= WARN_INTERVAL:
            self._last_warn = now
            _LOGGER.warning("Command to %s failed (further failures logged at debug): %s", entity_id, err)

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------
    def capacity_rates(self) -> dict[str, float]:
        """Effective steps/s each light can take (min of cap and measured capacity), 0.1 resolution."""
        return {s.entity_id: round(s.rate, 1) for s in self.slots.values()}

    def measure_rates(self) -> dict[str, float]:
        """Commands actually sent per light per second over the last RATE_WINDOW seconds, rounded to 0.1."""
        now = self._clock()
        out: dict[str, float] = {}
        for s in self.slots.values():
            while s.sent_times and now - s.sent_times[0] > RATE_WINDOW:
                s.sent_times.popleft()
            out[s.entity_id] = round(len(s.sent_times) / RATE_WINDOW, 1)
        return out
