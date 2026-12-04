from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from homeassistant.components.cover import (
    ATTR_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

if TYPE_CHECKING:
    from . import OpenMoticsConfigEntry
from .coordinator import (
    EntityNaming,
    OpenMoticsCoordinator,
    signal_config_loaded,
)
from .entity import OpenMoticsEntity, remove_stale_entities

# ---------------------------------------------------------------------------
# Absolute positioning model
#
# The gateway reports a shutter position only when a ride ends and pushes
# nothing while the shutter moves, so absolute positioning is emulated with a
# timed pulse: start the relay, then stop it after a duration computed from the
# configured travel timer (the same linear model the gateway uses to calculate
# the position at ride end).
#
# The gateway does not support moving the shutter to an absolute position, so we
# implement it ourselves with up/down/stop commands and timers.
#
# Calibration: the gateway decays its position_accuracy on every stop short of
# an end, and only a ride that reaches an end restores accuracy to 100.
# Targets near an end are therefore snapped to the end and driven fully into it
# (see _END_SNAP_STEPS) so normal use keeps the gateway calibrated -- a small,
# deliberate overshoot that only ever happens on a user-requested end target,
# never as motion the user did not ask for.
# ---------------------------------------------------------------------------

# Extra seconds added to the travel time for end-rides. End rides are meant to
# be ended by the gateway (master timer / end-stop); this margin keeps our
# fallback stop from firing before the gateway does.
_END_RIDE_SAFETY_MARGIN_S = 5.0
# Targets within this many OM steps of a physical end are snapped to that end
# and driven fully into it instead of being approximated with a timed pulse.
# See the "Calibration" note in the module comment above for why.
_END_SNAP_STEPS = 2
# A reversal first stops the shutter and waits for the gateway's STOPPED, which
# reports the real position to steer from. If that confirmation does not arrive
# within this long the reversal is abandoned: the shutter is already stopped, so
# there is nothing safe to steer by.
_REVERSAL_STOP_TIMEOUT_S = 2.0
# While the shutter moves the gateway pushes no position updates, so we
# re-render on this cadence to animate the estimated position. Purely cosmetic;
# the ticker self-stops as soon as the state is no longer moving.
_POSITION_TICK_S = 0.5

_RESTING_STATES = ("STOPPED", "UP", "DOWN")
_MOVING_STATES = ("GOING_UP", "GOING_DOWN")

_LOGGER = logging.getLogger(__name__)


def _timer_configured(timer: Any) -> bool:
    return timer is not None and timer != 0 and timer != 255


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OpenMoticsConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up OpenMotics covers (shutters)."""
    coordinator = entry.runtime_data.coordinator

    @callback
    def _on_config_loaded() -> None:
        entities = create_entities(coordinator)
        remove_stale_entities(hass, entry, "cover", entities)
        async_add_entities(entities)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, signal_config_loaded(entry.entry_id), _on_config_loaded
        )
    )


def create_entities(
    coordinator: OpenMoticsCoordinator,
) -> list[OpenMoticsCover]:
    """Create cover entities from shutter config."""
    entities: list[OpenMoticsCover] = []
    for shutter in coordinator.shutters:
        if not shutter.get("name"):
            continue
        naming = coordinator.resolve_entity_naming(
            shutter["name"], shutter.get("room"), "cover", shutter["id"], "cover"
        )
        entities.append(
            OpenMoticsCover(
                coordinator=coordinator,
                naming=naming,
                shutter_id=shutter["id"],
                room_id=shutter.get("room"),
            )
        )
    return entities


class OpenMoticsCover(OpenMoticsEntity, CoverEntity):
    """An OpenMotics cover (shutter) entity."""

    _attr_device_class = CoverDeviceClass.SHUTTER

    def __init__(
        self,
        coordinator: OpenMoticsCoordinator,
        naming: EntityNaming,
        shutter_id: int,
        room_id: int | None = None,
    ) -> None:
        super().__init__(coordinator, naming, room_id)
        self._shutter_id = shutter_id
        self._ws_change_type = "SHUTTER_CHANGE"
        self._om_id = shutter_id
        # A monotonic id bumped on every command. The scheduled stop captures
        # the id it was created under and fires only while it is still current;
        # a newer command or a ride-end event supersedes it by bumping the id.
        self._request_id = 0
        # The HA target a reversal is waiting to steer toward once the shutter
        # has stopped; None when no reversal is pending its stop confirmation.
        self._reversal_target: int | None = None
        # Monotonic deadline by which the reversal's stop must be confirmed;
        # checked lazily when an event arrives.
        self._reversal_deadline = 0.0
        # The scheduled stop for the ride in flight; its presence is also the
        # "a ride is in flight" marker the event handler keys off.
        self._stop_task: asyncio.Task[None] | None = None
        # True while a mid-travel pulse is armed whose stop only we will fire, so
        # teardown must issue that stop eagerly (an end ride, by contrast, is left
        # for the gateway to finish). Kept in lockstep with _stop_task: set with
        # it in _start_ride, cleared with it in _run_scheduled_stop and
        # _clear_request.
        self._stop_on_remove = False
        # Task that re-renders the estimated position while the shutter is
        # moving (driven by any source, not just our own rides).
        self._position_ticker: asyncio.Task[None] | None = None

    @property
    def supported_features(self) -> CoverEntityFeature:
        features = super().supported_features
        config = self._shutter_config() or {}
        if not (
            _timer_configured(config.get("timer_up"))
            and _timer_configured(config.get("timer_down"))
        ):
            features &= ~CoverEntityFeature.SET_POSITION
        return features

    @property
    def current_cover_position(self) -> int | None:
        state = self.coordinator.get_shutter_state(self._shutter_id)
        om_position = self._estimate_om_position(state)
        if om_position is None:
            return None
        # The gateway clamps computed positions to 0/99, so a position at an
        # end with a non-confirming state is arithmetic overshoot, not evidence
        # the shutter reached the end. Only report an end when the gateway state
        # confirms it (UP/DOWN).
        shutter_state = str(state.get("state", "")).upper() if state else ""
        # OM: 0=open, 99=closed (100 steps). HA: 100=open, 0=closed (101 values).
        position = round((99 - om_position) * 100 / 99)
        if position >= 100 and shutter_state != "UP":
            position = 99
        elif position <= 0 and shutter_state != "DOWN":
            position = 1
        return position

    @property
    def is_opening(self) -> bool:
        state = self.coordinator.get_shutter_state(self._shutter_id)
        return state is not None and state["state"] == "GOING_UP"

    @property
    def is_closing(self) -> bool:
        state = self.coordinator.get_shutter_state(self._shutter_id)
        return state is not None and state["state"] == "GOING_DOWN"

    @property
    def is_closed(self) -> bool | None:
        pos = self.current_cover_position
        if pos is None:
            return None
        return pos == 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the travel timers used by the position emulation."""
        config = self._shutter_config() or {}
        return {
            "timer_up": config.get("timer_up"),
            "timer_down": config.get("timer_down"),
        }

    async def async_open_cover(self, **kwargs: Any) -> None:
        self._clear_request()
        await self.coordinator.client.shutter_up(self._shutter_id)

    async def async_close_cover(self, **kwargs: Any) -> None:
        self._clear_request()
        await self.coordinator.client.shutter_down(self._shutter_id)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        self._clear_request()
        await self.coordinator.client.shutter_stop(self._shutter_id)

    async def async_will_remove_from_hass(self) -> None:
        await super().async_will_remove_from_hass()
        # A mid-travel pulse is stopped only by our scheduled task; cancelling it
        # on teardown would let the shutter run on to a physical end, overshooting
        # the user's target. Issue that stop now instead. End rides are left for
        # the gateway to finish.
        stop_now = self._stop_on_remove
        self._clear_request()
        self._cancel_position_ticker()
        if stop_now:
            with suppress(Exception):
                await self.coordinator.client.shutter_stop(self._shutter_id)

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Move the shutter to an absolute position (time-based emulation).

        Fire-and-forget. HA: 100 = open, 0 = closed. OM: 0 = open, 99 = closed.
        """
        target = max(0, min(100, int(kwargs[ATTR_POSITION])))
        om_current = self._estimate_om_position()
        if om_current is None:
            raise HomeAssistantError(
                f"Position of {self.entity_id} is unknown; fully open or "
                "close the shutter once to calibrate"
            )

        state = self.coordinator.get_shutter_state(self._shutter_id)
        shutter_state = str(state.get("state", "")).upper() if state else ""

        # A command that drives against the current travel direction reverses an
        # in-flight ride. Rather than trust our time-estimate through the
        # reversal, stop first and wait for the gateway's STOPPED (which reports
        # the real position) before steering, continued in _handle_om_event. A
        # non-reversal ride is started directly below.
        if shutter_state in _MOVING_STATES:
            going_up = self._direction_to(target, om_current)
            is_reversal = (shutter_state == "GOING_UP") != going_up
        else:
            is_reversal = False

        # Supersede any request in flight and start this one.
        self._clear_request()
        self._request_id += 1
        my_id = self._request_id

        if is_reversal:
            self._reversal_target = target
            self._reversal_deadline = time.monotonic() + _REVERSAL_STOP_TIMEOUT_S
            try:
                await self.coordinator.client.shutter_stop(self._shutter_id)
            except Exception:
                _LOGGER.exception(
                    "goto[%s]: failed to stop before reversing, aborting",
                    self._shutter_id,
                )
                if self._request_id == my_id:
                    self._reversal_target = None
            return

        await self._start_ride(target, my_id)

    async def _start_ride(self, target: int, request_id: int) -> None:
        if self._request_id != request_id:
            return
        om_current = self._estimate_om_position()
        if om_current is None:
            return

        om_target = round(99 - target * 99 / 100)
        if om_target <= _END_SNAP_STEPS:
            om_target = 0
        elif om_target >= 99 - _END_SNAP_STEPS:
            om_target = 99

        state = self.coordinator.get_shutter_state(self._shutter_id)
        shutter_state = str(state.get("state", "")).upper() if state else ""

        # No-op only when at rest already at the target.
        if shutter_state in _RESTING_STATES:
            if om_target not in (0, 99) and om_target == round(om_current):
                return
            # An end position is only taken for granted when the gateway state
            # confirms it; a clamped position with state STOPPED can be short of
            # the end, and riding into the end is the only way to reach it.
            if om_target == 0 and shutter_state == "UP":
                return
            if om_target == 99 and shutter_state == "DOWN":
                return

        going_up = om_target == 0 if om_target in (0, 99) else om_target < om_current
        config = self._shutter_config() or {}
        travel = config.get("timer_up" if going_up else "timer_down")
        if not _timer_configured(travel):
            _LOGGER.warning(
                "Shutter %s has no travel timer configured; not moving to "
                "position %s",
                self._shutter_id,
                target,
            )
            return
        travel = float(travel)

        client = self.coordinator.client
        try:
            if going_up:
                await client.shutter_up(self._shutter_id)
            else:
                await client.shutter_down(self._shutter_id)
        except Exception:
            _LOGGER.exception(
                "goto[%s]: failed to start ride, aborting", self._shutter_id
            )
            return

        if om_target in (0, 99):
            delay = travel + _END_RIDE_SAFETY_MARGIN_S
            self._stop_on_remove = False
        else:
            delay = abs(om_target - om_current) / 99 * travel
            self._stop_on_remove = True
        self._stop_task = self.hass.async_create_task(
            self._run_scheduled_stop(request_id, delay)
        )

    def _direction_to(self, target: int, om_current: float) -> bool:
        om_target = round(99 - target * 99 / 100)
        if om_target <= _END_SNAP_STEPS:
            return True
        if om_target >= 99 - _END_SNAP_STEPS:
            return False
        return om_target < om_current

    async def _run_scheduled_stop(self, request_id: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self._request_id != request_id:
            return
        with suppress(Exception):
            await self.coordinator.client.shutter_stop(self._shutter_id)
        if self._request_id == request_id:
            self._stop_task = None
            self._stop_on_remove = False

    def _clear_request(self) -> None:
        """Abandon any in-flight request so its scheduled stop can't fire."""
        self._request_id += 1
        self._reversal_target = None
        self._stop_on_remove = False
        task = self._stop_task
        self._stop_task = None
        if task is not None and not task.done():
            task.cancel()

    @callback
    def _handle_om_event(self, *args: Any) -> None:
        state = self.coordinator.get_shutter_state(self._shutter_id)
        shutter_state = str(state.get("state", "")).upper() if state else ""
        # Animate the estimated position while moving (from any source); stop
        # as soon as the shutter is at rest. super() renders each real event.
        if shutter_state in _MOVING_STATES:
            self._ensure_position_ticker()
        else:
            self._cancel_position_ticker()
        if self._reversal_target is not None:
            # Phase 1 of a reversal: wait for the shutter to come to rest, then
            # steer from the gateway's reported position. If the stop was not
            # confirmed in time, abandon it (the shutter is already stopped).
            if time.monotonic() > self._reversal_deadline:
                _LOGGER.warning(
                    "goto[%s]: no stop confirmation after reversal; abandoning",
                    self._shutter_id,
                )
                self._reversal_target = None
            elif shutter_state in _RESTING_STATES:
                # Snapshot the target and request id now: the phase-2 ride runs
                # as a deferred task, and _start_ride re-checks this id when it
                # actually runs so a command that supersedes us in the meantime
                # cancels it.
                target = self._reversal_target
                request_id = self._request_id
                self._reversal_target = None
                self.hass.async_create_task(
                    self._start_ride(target, request_id)
                )
        elif self._stop_task is not None and shutter_state in _RESTING_STATES:
            # The ride ended (reached an end, was stopped, or someone else took
            # over. Disarm the scheduled stop without sending our own.
            # A managed ride always starts from rest (reversals stop first),
            # so there is no intermediate STOPPED to misread mid-ride.
            self._clear_request()
        super()._handle_om_event(*args)

    def _ensure_position_ticker(self) -> None:
        if self._position_ticker is None or self._position_ticker.done():
            self._position_ticker = self.hass.async_create_task(
                self._run_position_ticker()
            )

    def _cancel_position_ticker(self) -> None:
        task = self._position_ticker
        self._position_ticker = None
        if task is not None and not task.done():
            task.cancel()

    async def _run_position_ticker(self) -> None:
        config = self._shutter_config() or {}
        budget = max(
            (
                float(t)
                for t in (config.get("timer_up"), config.get("timer_down"))
                if _timer_configured(t)
            ),
            default=0.0,
        )
        deadline = time.monotonic() + budget + _END_RIDE_SAFETY_MARGIN_S
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(_POSITION_TICK_S)
                state = self.coordinator.get_shutter_state(self._shutter_id)
                shutter_state = str(state.get("state", "")).upper() if state else ""
                if shutter_state not in _MOVING_STATES:
                    return
                self.async_write_ha_state()
        except asyncio.CancelledError:
            pass

    def _shutter_config(self) -> dict[str, Any] | None:
        for shutter in self.coordinator.shutters:
            if shutter.get("id") == self._shutter_id:
                return shutter
        return None

    def _estimate_om_position(
        self, state: dict[str, Any] | None = None
    ) -> float | None:
        # The caller may pass a state it already fetched to avoid a second lookup.
        if state is None:
            state = self.coordinator.get_shutter_state(self._shutter_id)
        # Position unknown: no state, or the gateway never reported one.
        if state is None or state.get("position") is None:
            return None
        om_position = float(state["position"])
        shutter_state = str(state.get("state", "")).upper()
        # At rest the gateway's reported position is exact.
        if shutter_state not in _MOVING_STATES:
            return om_position
        # Moving: project the last position along the travel direction using the
        # configured timer. Fall back to the reported position if we cannot (no
        # timer configured, or no timestamp to measure elapsed time from).
        going_up = shutter_state == "GOING_UP"
        config = self._shutter_config() or {}
        timer = config.get("timer_up" if going_up else "timer_down")
        if not _timer_configured(timer):
            return om_position
        updated_at = state.get("updated_at")
        if updated_at is None:
            return om_position
        elapsed = max(0.0, time.monotonic() - updated_at)
        delta = elapsed / float(timer) * 99
        # OM 0 = open, 99 = closed: going up moves toward 0, going down toward 99.
        om_position = om_position - delta if going_up else om_position + delta
        return max(0.0, min(99.0, om_position))
