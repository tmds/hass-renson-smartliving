from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from unittest.mock import Mock

import pytest
from homeassistant.components.cover import CoverEntityFeature
from homeassistant.exceptions import HomeAssistantError

import custom_components.renson_smartliving.cover as cover_module
from custom_components.renson_smartliving.coordinator import OpenMoticsCoordinator
from custom_components.renson_smartliving.cover import OpenMoticsCover
from tests.fixtures import make_naming


def make_cover(coordinator: OpenMoticsCoordinator) -> OpenMoticsCover:
    cover = OpenMoticsCover(
        coordinator=coordinator,
        naming=make_naming("cover", unique_id="test_cover", name="Blinds"),
        shutter_id=0,
    )
    # Attach enough of the entity machinery for async_write_ha_state to work.
    cover.hass = coordinator.hass
    cover.entity_id = "cover.blinds"
    return cover


def deliver(
    coordinator: OpenMoticsCoordinator,
    cover: OpenMoticsCover,
    state: str,
    position: int | None,
) -> None:
    """Simulate a gateway SHUTTER_CHANGE and feed it to the cover's handler.

    In tests the entity is not added to hass, so the dispatcher subscription
    that normally invokes ``_handle_om_event`` is not wired; call it directly.
    """
    coordinator._shutter_states[0] = {
        "state": state,
        "position": position,
        "updated_at": time.monotonic(),
    }
    coordinator._signal_entity("SHUTTER_CHANGE", 0)
    cover._handle_om_event()


async def wait_stop(cover: OpenMoticsCover) -> None:
    """Await the scheduled stop task, tolerating cancellation by a ride-end."""
    task = cover._stop_task
    if task is not None:
        with suppress(asyncio.CancelledError):
            await task


async def test_position_mapping_boundaries(coordinator: OpenMoticsCoordinator) -> None:
    """OM 0=open -> HA 100, OM 99=closed -> HA 0, OM 50 -> midpoint."""
    cover = make_cover(coordinator)

    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    assert cover.current_cover_position == 100
    assert cover.is_closed is False

    coordinator._shutter_states[0] = {"state": "DOWN", "position": 99}
    assert cover.current_cover_position == 0
    assert cover.is_closed is True

    coordinator._shutter_states[0] = {"state": "STOPPED", "position": 50}
    pos = cover.current_cover_position
    assert 49 <= pos <= 51

    coordinator._shutter_states[0] = {"state": "STOPPED", "position": None}
    assert cover.current_cover_position is None
    assert cover.is_closed is None


async def test_position_not_at_end_without_gateway_confirmation(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A clamped end position with state STOPPED is not reported as the end."""
    cover = make_cover(coordinator)

    coordinator._shutter_states[0] = {"state": "STOPPED", "position": 0}
    assert cover.current_cover_position == 99

    coordinator._shutter_states[0] = {"state": "STOPPED", "position": 99}
    assert cover.current_cover_position == 1
    assert cover.is_closed is False

    coordinator._shutter_states[0] = {"state": "GOING_DOWN", "position": 0}
    assert cover.current_cover_position == 99


async def test_current_position_estimated_while_moving(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """While moving, the position is estimated from elapsed travel time."""
    cover = make_cover(coordinator)
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 10.0, "timer_down": 10.0}
    ]
    # Going down from OM 0, started 5 s ago over a 10 s timer -> ~OM 49.5.
    coordinator._shutter_states[0] = {
        "state": "GOING_DOWN",
        "position": 0,
        "updated_at": time.monotonic() - 5.0,
    }
    pos = cover.current_cover_position
    assert pos is not None and 48 <= pos <= 52


async def test_position_ticker_animates_while_moving(
    coordinator: OpenMoticsCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A moving state starts a ticker that re-renders; rest cancels it.

    The gateway pushes no mid-ride updates, so without this the slider would
    freeze on the pre-ride estimate until the ride ends. Applies to motion from
    any source (here a bare GOING_DOWN with no ride of ours in flight).
    """
    monkeypatch.setattr(cover_module, "_POSITION_TICK_S", 0.01)
    cover = make_cover(coordinator)
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 10.0, "timer_down": 10.0}
    ]
    renders = Mock()
    monkeypatch.setattr(cover, "async_write_ha_state", renders)

    # Someone else starts the shutter moving: the ticker begins animating.
    deliver(coordinator, cover, "GOING_DOWN", 0)
    assert cover._position_ticker is not None
    await asyncio.sleep(0.05)
    assert renders.call_count >= 2

    # Coming to rest cancels the ticker and stops further re-renders.
    deliver(coordinator, cover, "STOPPED", 30)
    await asyncio.sleep(0.03)
    assert cover._position_ticker is None
    settled = renders.call_count
    await asyncio.sleep(0.03)
    assert renders.call_count == settled


async def test_direction_to_snaps_end_targets(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Near-end targets resolve to a fixed direction regardless of position."""
    cover = make_cover(coordinator)
    # near the open end -> always up; near the closed end -> always down
    assert cover._direction_to(100, om_current=10.0) is True
    assert cover._direction_to(100, om_current=90.0) is True
    assert cover._direction_to(0, om_current=10.0) is False
    assert cover._direction_to(0, om_current=90.0) is False
    # a mid target steers relative to the current position
    assert cover._direction_to(80, om_current=50.0) is True
    assert cover._direction_to(20, om_current=50.0) is False


async def test_moving_without_timestamp_falls_back_to_reported(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Without an updated_at to measure from, the raw position is used as-is."""
    cover = make_cover(coordinator)
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 10.0, "timer_down": 10.0}
    ]
    # moving, but no timestamp to extrapolate from -> report the raw OM 30
    coordinator._shutter_states[0] = {"state": "GOING_DOWN", "position": 30}
    assert cover.current_cover_position == round((99 - 30) * 100 / 99)


async def test_set_cover_position_unknown_raises(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Without a known position we cannot navigate; the call must raise."""
    cover = make_cover(coordinator)
    coordinator._shutter_states[0] = {"state": "STOPPED", "position": None}
    with pytest.raises(HomeAssistantError):
        await cover.async_set_cover_position(position=50)
    coordinator.client.shutter_up.assert_not_called()
    coordinator.client.shutter_down.assert_not_called()


async def test_set_cover_position_drives_and_ends_at_gateway(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Closing from open: down command, ride ends at the end-stop.

    An end ride is ended by the gateway (UP/DOWN), which disarms our safety
    stop, so we do not send a redundant stop of our own.
    """
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]

    # start fully open (OM 0); target HA 0 = OM 99 (fully closed) -> going down
    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    await cover.async_set_cover_position(position=0)

    deliver(coordinator, cover, "GOING_DOWN", 0)
    deliver(coordinator, cover, "DOWN", 99)
    await wait_stop(cover)

    assert coordinator.client.shutter_down.await_count == 1
    assert coordinator.client.shutter_stop.await_count == 0
    coordinator.client.shutter_up.assert_not_called()
    assert cover._stop_task is None


async def test_set_cover_position_partial_stops_early(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A partial goto stops after the computed pulse, not the full timer."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]

    # target HA 50 = OM 50: pulse is ~half the travel timer
    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    loop = asyncio.get_running_loop()
    start = loop.time()
    await cover.async_set_cover_position(position=50)
    deliver(coordinator, cover, "GOING_DOWN", 0)

    await wait_stop(cover)
    assert loop.time() - start < 0.3
    assert coordinator.client.shutter_down.await_count == 1
    assert coordinator.client.shutter_stop.await_count == 1


async def test_removal_stops_pending_pulse(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Teardown mid-pulse stops the shutter so it can't run on to an end."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]

    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    await cover.async_set_cover_position(position=50)
    deliver(coordinator, cover, "GOING_DOWN", 0)
    assert cover._stop_on_remove is True

    await cover.async_will_remove_from_hass()

    assert coordinator.client.shutter_stop.await_count == 1
    assert cover._stop_task is None


async def test_removal_leaves_end_ride_for_gateway(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Teardown during an end ride does not stop it; the gateway finishes it."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]

    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    await cover.async_set_cover_position(position=0)
    deliver(coordinator, cover, "GOING_DOWN", 0)
    assert cover._stop_on_remove is False

    await cover.async_will_remove_from_hass()

    assert coordinator.client.shutter_stop.await_count == 0
    assert cover._stop_task is None


async def test_set_cover_position_opens_upwards(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Opening from closed: up command, ride ends at the end-stop."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]

    # start closed (OM 99); target HA 100 = OM 0 (fully open) -> going up
    coordinator._shutter_states[0] = {"state": "DOWN", "position": 99}
    await cover.async_set_cover_position(position=100)

    deliver(coordinator, cover, "GOING_UP", 99)
    deliver(coordinator, cover, "UP", 0)
    await wait_stop(cover)

    assert coordinator.client.shutter_up.await_count == 1
    assert coordinator.client.shutter_stop.await_count == 0
    coordinator.client.shutter_down.assert_not_called()


async def test_set_cover_position_snaps_near_end_to_end(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A near-end target rides into the end-stop, not a timed pulse."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 5.0, "timer_down": 5.0}
    ]

    # HA 99 -> OM 1 -> snapped to OM 0 (fully open)
    coordinator._shutter_states[0] = {"state": "STOPPED", "position": 50}
    loop = asyncio.get_running_loop()
    start = loop.time()
    await cover.async_set_cover_position(position=99)

    deliver(coordinator, cover, "GOING_UP", 50)
    deliver(coordinator, cover, "UP", 0)
    await wait_stop(cover)

    # a timed pulse to OM 1 would have taken ~2.5 s; the end ride is ended by
    # the gateway, so we return immediately
    assert loop.time() - start < 1.0
    assert coordinator.client.shutter_up.await_count == 1
    assert coordinator.client.shutter_stop.await_count == 0


async def test_set_cover_position_noop_when_at_target(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Setting the position the shutter is already at must not move it."""
    cover = make_cover(coordinator)
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 24, "timer_down": 23}
    ]
    # OM 50 displays as HA 49
    coordinator._shutter_states[0] = {"state": "STOPPED", "position": 50}
    await cover.async_set_cover_position(position=49)

    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    await cover.async_set_cover_position(position=100)

    coordinator.client.shutter_up.assert_not_called()
    coordinator.client.shutter_down.assert_not_called()
    coordinator.client.shutter_stop.assert_not_called()
    assert cover._stop_task is None


async def test_set_cover_position_rides_unconfirmed_end(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A clamped end position without gateway confirmation must be rideable.

    Reporting the raw position would leave the user stuck at the slider
    maximum with no way to move the shutter further up.
    """
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]

    coordinator._shutter_states[0] = {"state": "STOPPED", "position": 0}
    await cover.async_set_cover_position(position=100)

    deliver(coordinator, cover, "GOING_UP", 0)
    deliver(coordinator, cover, "UP", 0)
    await wait_stop(cover)

    assert coordinator.client.shutter_up.await_count == 1


async def test_set_cover_position_disarmed_when_ride_ends(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A STOPPED mid-travel (end-stop or wall switch) ends the request.

    The shutter is already stopped, so no redundant stop is sent and the
    scheduled stop is disarmed.
    """
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 5.0, "timer_down": 5.0}
    ]

    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    await cover.async_set_cover_position(position=0)

    deliver(coordinator, cover, "GOING_DOWN", 0)
    deliver(coordinator, cover, "STOPPED", 20)
    await wait_stop(cover)

    assert coordinator.client.shutter_stop.await_count == 0
    assert cover._stop_task is None


async def test_reversal_stops_first_then_steers_from_reported_position(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A reversal stops the shutter, then steers from the gateway's position.

    Phase 1 issues a stop and sends no direction command. Once the gateway
    reports the ride stopped, phase 2 steers toward the target from the
    reported position.
    """
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]

    # moving down around OM 30; request HA 80 (OM ~20) -> upward reversal
    coordinator._shutter_states[0] = {
        "state": "GOING_DOWN",
        "position": 30,
        "updated_at": time.monotonic(),
    }
    await cover.async_set_cover_position(position=80)

    # phase 1: stopped, no direction yet
    assert coordinator.client.shutter_stop.await_count == 1
    assert coordinator.client.shutter_up.await_count == 0
    assert cover._reversal_target == 80
    assert cover._stop_task is None

    # the gateway reports the stop with its recomputed position
    deliver(coordinator, cover, "STOPPED", 32)
    await asyncio.sleep(0.01)  # let the phase-2 task run

    # phase 2: steer up from OM 32 toward OM 20
    assert coordinator.client.shutter_up.await_count == 1
    assert cover._stop_task is not None
    assert cover._reversal_target is None

    deliver(coordinator, cover, "GOING_UP", 32)
    await wait_stop(cover)
    # phase-1 stop + phase-2 pulse stop
    assert coordinator.client.shutter_stop.await_count == 2


async def test_reversal_stop_event_during_command_is_caught(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A STOPPED that arrives while shutter_stop is still awaiting is not missed.

    The gateway can push the STOPPED over the WebSocket before the stop's HTTP
    call returns, so the reversal must be armed before the command is issued.
    """
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]
    coordinator._shutter_states[0] = {
        "state": "GOING_DOWN",
        "position": 30,
        "updated_at": time.monotonic(),
    }

    async def stop_and_emit(_shutter_id: int) -> None:
        # the gateway reports the stop before the HTTP call returns
        deliver(coordinator, cover, "STOPPED", 32)

    coordinator.client.shutter_stop.side_effect = stop_and_emit

    await cover.async_set_cover_position(position=80)
    await asyncio.sleep(0.01)  # let the phase-2 task run

    # phase 2 steered despite the early STOPPED
    assert coordinator.client.shutter_up.await_count == 1
    assert cover._reversal_target is None
    await wait_stop(cover)


async def test_reversal_abandoned_when_stop_confirmation_too_late(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """If the stop is not confirmed before the deadline, the reversal is dropped."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]

    coordinator._shutter_states[0] = {
        "state": "GOING_DOWN",
        "position": 30,
        "updated_at": time.monotonic(),
    }
    await cover.async_set_cover_position(position=80)
    assert cover._reversal_target == 80

    # the deadline has passed by the time the (late) STOPPED arrives
    cover._reversal_deadline = time.monotonic() - 1
    deliver(coordinator, cover, "STOPPED", 32)
    await asyncio.sleep(0.01)

    assert cover._reversal_target is None
    # we only ever issued the stop; we never steered blindly
    assert coordinator.client.shutter_stop.await_count == 1
    assert coordinator.client.shutter_up.await_count == 0


async def test_takeover_by_external_reversal_abandons(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """When someone reverses our ride, we abandon it.

    The ride now belongs to whoever reversed it, so the scheduled stop is
    disarmed and we do not send our own stop.
    """
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 5.0, "timer_down": 5.0}
    ]

    # fresh ride from rest (managed rides always start stopped)
    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    await cover.async_set_cover_position(position=50)

    deliver(coordinator, cover, "GOING_DOWN", 0)
    # a wall switch reverses the ride: the gateway stops it first, then goes up
    deliver(coordinator, cover, "STOPPED", 20)
    await wait_stop(cover)

    assert cover._stop_task is None
    assert coordinator.client.shutter_stop.await_count == 0


async def test_new_request_supersedes_pending_stop(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A second request invalidates the first request's scheduled stop."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]

    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    await cover.async_set_cover_position(position=50)
    first_task = cover._stop_task
    assert first_task is not None

    # a second request supersedes the first
    await cover.async_set_cover_position(position=60)
    assert cover._stop_task is not first_task

    await wait_stop(cover)
    with suppress(asyncio.CancelledError):
        await first_task
    assert first_task.done()
    # only the surviving (second) request's stop fired; the first was disarmed
    assert coordinator.client.shutter_stop.await_count == 1


async def test_stop_cover_cancels_request(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """async_stop_cover cancels a pending request and sends stop."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [{"id": 0, "name": "screen", "timer_down": 23}]
    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    await cover.async_set_cover_position(position=0)
    assert cover._stop_task is not None

    await cover.async_stop_cover()
    assert cover._stop_task is None
    assert coordinator.client.shutter_stop.await_count >= 1


async def test_open_cover_cancels_request(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Opening cancels a pending request's scheduled stop."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 5.0, "timer_down": 5.0}
    ]

    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    await cover.async_set_cover_position(position=50)
    assert cover._stop_task is not None

    await cover.async_open_cover()
    assert cover._stop_task is None
    assert coordinator.client.shutter_up.await_count == 1


async def test_cover_advertises_set_position(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """The cover must advertise SET_POSITION or HA hides the position slider."""
    cover = make_cover(coordinator)
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 24, "timer_down": 23}
    ]
    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    assert cover.supported_features & CoverEntityFeature.SET_POSITION


async def test_cover_hides_set_position_without_known_position(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """HA hides the slider while the gateway reports no position."""
    cover = make_cover(coordinator)
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 24, "timer_down": 23}
    ]
    coordinator._shutter_states[0] = {"state": "STOPPED", "position": None}
    # SET_POSITION is gated by HA on current_cover_position being known
    assert cover.current_cover_position is None


async def test_cover_without_timers_hides_set_position(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Without travel timers the gateway cannot track position either."""
    cover = make_cover(coordinator)
    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    for shutters in (
        [],
        [{"id": 0, "name": "screen"}],
        [{"id": 0, "name": "screen", "timer_up": 24, "timer_down": 255}],
        [{"id": 0, "name": "screen", "timer_up": None, "timer_down": 23}],
    ):
        coordinator.shutters = shutters
        assert not cover.supported_features & CoverEntityFeature.SET_POSITION


async def test_set_cover_position_aborts_without_timer(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A goto must not drive the shutter when the travel timer is missing."""
    cover = make_cover(coordinator)
    coordinator.shutters = [{"id": 0, "name": "screen"}]
    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    await cover.async_set_cover_position(position=0)
    coordinator.client.shutter_up.assert_not_called()
    coordinator.client.shutter_down.assert_not_called()
    coordinator.client.shutter_stop.assert_not_called()
    assert cover._stop_task is None


async def test_close_cover_cancels_request(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Closing cancels a pending request's scheduled stop."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 5.0, "timer_down": 5.0}
    ]

    # ride upward so the goto uses shutter_up; close then uses shutter_down
    coordinator._shutter_states[0] = {"state": "DOWN", "position": 99}
    await cover.async_set_cover_position(position=50)
    assert cover._stop_task is not None
    assert coordinator.client.shutter_up.await_count == 1

    await cover.async_close_cover()
    assert cover._stop_task is None
    assert coordinator.client.shutter_down.await_count == 1


async def test_set_cover_position_noop_at_confirmed_closed_end(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Targeting the closed end while the gateway confirms DOWN must not move."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 5.0, "timer_down": 5.0}
    ]
    coordinator._shutter_states[0] = {"state": "DOWN", "position": 99}
    await cover.async_set_cover_position(position=0)

    coordinator.client.shutter_up.assert_not_called()
    coordinator.client.shutter_down.assert_not_called()
    coordinator.client.shutter_stop.assert_not_called()
    assert cover._stop_task is None


async def test_start_ride_aborts_when_command_fails(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A failed direction command leaves no scheduled stop armed."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 5.0, "timer_down": 5.0}
    ]
    coordinator.client.shutter_down.side_effect = RuntimeError("boom")

    coordinator._shutter_states[0] = {"state": "UP", "position": 0}
    await cover.async_set_cover_position(position=50)

    assert cover._stop_task is None
    assert cover._stop_on_remove is False
    coordinator.client.shutter_stop.assert_not_called()


async def test_reversal_stop_failure_clears_target(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """If the pre-reversal stop fails, the pending reversal is abandoned."""
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]
    coordinator.client.shutter_stop.side_effect = RuntimeError("boom")

    coordinator._shutter_states[0] = {
        "state": "GOING_DOWN",
        "position": 30,
        "updated_at": time.monotonic(),
    }
    await cover.async_set_cover_position(position=80)

    assert cover._reversal_target is None
    coordinator.client.shutter_up.assert_not_called()


async def test_reversal_to_end_drives_into_end(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A reversal toward an end snaps to that end and rides into it.

    Exercises the end-snap direction decision taken before the stop completes.
    """
    cover = make_cover(coordinator)
    coordinator.connected = True
    coordinator.shutters = [
        {"id": 0, "name": "screen", "timer_up": 0.3, "timer_down": 0.3}
    ]

    # moving up around OM 30; request HA 0 (fully closed) -> downward reversal
    coordinator._shutter_states[0] = {
        "state": "GOING_UP",
        "position": 30,
        "updated_at": time.monotonic(),
    }
    await cover.async_set_cover_position(position=0)
    assert cover._reversal_target == 0
    assert coordinator.client.shutter_stop.await_count == 1

    deliver(coordinator, cover, "STOPPED", 28)
    await asyncio.sleep(0.01)  # let the phase-2 task run

    # phase 2 rides down into the closed end (gateway ends it, no safety stop)
    assert coordinator.client.shutter_down.await_count == 1
    deliver(coordinator, cover, "GOING_DOWN", 28)
    deliver(coordinator, cover, "DOWN", 99)
    await wait_stop(cover)
    assert coordinator.client.shutter_stop.await_count == 1
