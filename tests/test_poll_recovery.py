"""Exercise poller recovery with scripted HTTP responses and no Garmin traffic."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.garmin_livetrack.binary_sensor import GarminAnyActiveBinarySensor
from custom_components.garmin_livetrack.client import GarminFetchResult, GarminLiveTrackClient
from custom_components.garmin_livetrack.const import EVENT_POINT_RECEIVED, EVENT_SESSION_ENDED
from custom_components.garmin_livetrack.coordinator import GarminLiveTrackManager, LiveTrackSessionCoordinator
from custom_components.garmin_livetrack.diagnostics import async_get_config_entry_diagnostics
from custom_components.garmin_livetrack.models import (
    LiveTrackSession, LiveTrackStatus, stable_session_hash,
)
from custom_components.garmin_livetrack.sensor import GarminActiveCountSensor, GarminUserStatusSensor

META = {"sessionId": "abc", "userDisplayName": "Runner", "postTrackPointFrequency": 10}


def response(data=None):
    ctx = MagicMock()
    resp = ctx.__aenter__.return_value
    resp.status = 200
    resp.text = AsyncMock(return_value="")
    resp.json = AsyncMock(return_value=data)
    return ctx


def point(when):
    return {"dateTime": when.isoformat(), "position": {"lat": 55.67, "lon": 12.56}, "distance": 123}


def success(when):
    return [response(), response(META), response(), response([point(when)])]


@pytest.fixture
async def coord(hass):
    client = GarminLiveTrackClient(None, session=MagicMock())
    store = SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock())
    manager = GarminLiveTrackManager(hass, client, store, {
        "update_profile": "adaptive", "expose_debug_attributes": True,
    })
    await manager.async_setup()
    identity = client.parse_livetrack_identity("https://livetrack.garmin.com/session/abc/token/test")
    session = LiveTrackSession(
        identity, None, None, None, None, None, datetime.now(UTC), None, None, None, 0,
        LiveTrackStatus.DISCOVERED,
    )
    coordinator = LiveTrackSessionCoordinator(manager, session)
    manager.sessions["abc"] = coordinator
    yield coordinator
    await manager.async_unload()


@pytest.mark.parametrize(("stage", "error"), [
    (0, "page_request_error"), (1, "session_request_error"),
    (2, "page_request_error"), (3, "trackpoints_request_error"),
])
async def test_poll_loop_survives_timeout_and_retries(coord, hass, monkeypatch, stage, error):
    now = datetime.now(UTC)
    failed = success(now)[:stage + 1]
    failed[-1].__aenter__.side_effect = TimeoutError()
    if stage >= 2:
        failed.extend([response(), response(META)])  # Legacy fallback has no points.
    get = coord.manager.client.session.get
    get.side_effect = [*success(now - timedelta(minutes=1)), *failed, *success(now)]
    await coord.async_first_fetch()
    original = coord.session.last_point
    last_success = coord.session.last_success

    # Pause the real loop between polls so no wall-clock retry delay is required.
    paused, resume = asyncio.Event(), asyncio.Event()

    async def wait():
        paused.set()
        await resume.wait()
        resume.clear()

    monkeypatch.setattr(coord, "_wait_for_next_poll", wait)
    await coord.async_start()
    await asyncio.wait_for(paused.wait(), 2)
    assert not coord._task.done()
    assert coord.manager.last_error == error
    assert coord.backoff_until == coord.session.last_fetch + timedelta(seconds=30)
    assert coord.session.status == LiveTrackStatus.ACTIVE
    assert coord.session.trackpoint_count == 1
    assert coord.session.last_point is original
    assert coord.session.last_success == last_success
    assert coord.manager.shape_change_count == 0
    assert get.call_count == 4 + len(failed)
    await coord.manager.async_refresh_all()
    assert get.call_count == 4 + len(failed)
    assert coord.session.last_point is original

    coord.backoff_until = now
    paused.clear()
    resume.set()
    await asyncio.wait_for(paused.wait(), 2)
    assert coord.session.last_point.timestamp == now
    assert coord.session.trackpoint_count == 2
    assert coord.backoff_until is None
    assert coord.consecutive_http_failures == 0
    assert not coord._task.done()
    assert sum(e["event_type"] == EVENT_POINT_RECEIVED for e in hass.bus.fired) == 2


@pytest.mark.parametrize("profile", ["adaptive", "conservative"])
async def test_repeated_point_timeouts_expire_even_with_replayed_fallback(coord, hass, profile):
    coord.manager.options["update_profile"] = profile
    now = datetime.now(UTC)
    old = now - timedelta(minutes=20)
    replay = dict(META, trackPoints=[point(old)])
    failed = [response(), response(replay)]
    if profile == "adaptive":
        failed.extend([response(), TimeoutError(), response(), response(replay)])
        initial = success(old)
    else:
        failed.append(TimeoutError())
        initial = [response(), response(META), response([point(old)])]
    get = coord.manager.client.session.get
    get.side_effect = initial + failed * 3
    await coord._refresh_once()
    last_success = coord.session.last_success
    for delay in (30, 60, 120):
        coord.backoff_until = now
        await coord._refresh_once()
        assert coord.session.last_success == last_success
        assert coord.session.status == LiveTrackStatus.ACTIVE
        assert coord.session.last_point.timestamp == old
        assert coord.backoff_until == coord.session.last_fetch + timedelta(seconds=delay)
    assert coord.manager.shape_change_count == 0
    assert not coord.manager.shape_change_suspected
    calls = get.call_count
    await coord._handle_backoff_window(last_success + timedelta(minutes=15))
    assert get.call_count == calls
    assert coord.session.status == LiveTrackStatus.STALE
    assert coord.session.end_reason == "fetch_stale"
    assert not coord.manager.sessions
    assert sum(e["event_type"] == EVENT_SESSION_ENDED for e in hass.bus.fired) == 1


async def test_timeout_before_first_success_is_bounded(coord):
    coord.session.first_seen -= timedelta(hours=2)  # Restored after a restart.
    coord.manager.client.fetch_session = AsyncMock(side_effect=TimeoutError())
    await coord._refresh_once()
    assert coord.session.status == LiveTrackStatus.WAITING_FOR_TRACKPOINT
    assert coord.session.last_success is None
    assert coord.manager.last_error == "session_request_error"
    await coord._handle_backoff_window(coord.session.last_fetch + timedelta(minutes=16))
    assert coord.session.end_reason == "fetch_stale"
    assert coord.manager.shape_change_count == 0


async def test_missing_session_without_transport_error_still_reports_anomaly(coord):
    coord.manager.client.session.get.side_effect = [response(), response({})]
    await coord._refresh_once()
    assert coord.manager.last_error == "missing_session"
    assert coord.manager.shape_change_count == 1


async def test_manual_stop_wins_over_pending_refresh(coord):
    started, release = asyncio.Event(), asyncio.Event()

    async def pending():
        started.set()
        await release.wait()
        return GarminFetchResult(ok=True, session=META)

    coord._fetch_runtime_state = pending
    refresh = asyncio.create_task(coord.manager.async_refresh_session(session_id="abc"))
    await asyncio.wait_for(started.wait(), 2)
    await coord.manager.async_stop_session("abc")
    release.set()
    await asyncio.wait_for(refresh, 2)
    assert coord.manager.ended_sessions["abc"].status == LiveTrackStatus.STOPPED
    assert coord._task is None
    assert not coord.manager.sessions


async def test_manual_recovery_respects_backoff_and_does_not_restart_stopped_session(coord):
    coord.manager.client.session.get.side_effect = RuntimeError("unexpected failure")
    await coord.async_start()
    await asyncio.wait_for(coord._task, 2)
    coord.backoff_until = datetime.now(UTC) + timedelta(minutes=2)
    await coord.manager.async_refresh_session(session_id="abc")
    assert not coord._task.done()
    assert coord.manager.client.session.get.call_count == 1
    await coord.manager.async_stop_session("abc")
    assert not await coord.manager.async_refresh_session(session_id="abc")
    assert coord._task.done()


@pytest.mark.parametrize("action", ["by_hash", "all", "ended"])
async def test_manual_refresh_recovers_failed_task_once_unless_finalized(coord, action):
    now = datetime.now(UTC)
    next_point = point(now)
    if action == "ended":
        next_point["eventTypes"] = ["END"]
    get = coord.manager.client.session.get
    get.side_effect = [RuntimeError("unexpected failure"), response(), response(META),
                       response(), response([next_point])]
    await coord.async_start()
    failed = coord._task
    await asyncio.wait_for(failed, 2)
    assert coord.session.status == LiveTrackStatus.GARMIN_ERROR
    assert GarminActiveCountSensor(coord.manager).native_value == 0
    assert not GarminAnyActiveBinarySensor(coord.manager).is_on
    if action == "all":
        assert await coord.manager.async_refresh_all() == 1
    else:
        assert await coord.manager.async_refresh_session(session_id_hash=stable_session_hash("abc"))
    await asyncio.sleep(0)
    assert get.call_count == 5
    if action == "ended":
        assert coord.session.status == LiveTrackStatus.ENDED
        assert coord._task is failed
        assert not coord.manager.sessions
    else:
        assert coord.session.status == LiveTrackStatus.ACTIVE
        assert coord._task is not failed and not coord._task.done()
        assert GarminUserStatusSensor(coord.manager, "runner").extra_state_attributes["poll_task_alive"]
        running = coord._task
        get.side_effect = [response(), response(META)]
        assert await coord.manager.async_refresh_session(session_id="abc")
        assert coord._task is running


async def test_counts_partition_sessions_and_exclude_terminal_states(coord):
    manager = coord.manager
    for status, points in [
        (LiveTrackStatus.ACTIVE, 1), (LiveTrackStatus.WAITING_FOR_TRACKPOINT, 0),
        (LiveTrackStatus.FETCHING, 0), (LiveTrackStatus.FETCHING, 3),
        (LiveTrackStatus.ENDING, 4), (LiveTrackStatus.GARMIN_ERROR, 2),
        (LiveTrackStatus.STALE, 1), (LiveTrackStatus.ENDED, 1),
    ]:
        sid = str(len(manager.sessions))
        session = replace(coord.session, identity=replace(coord.session.identity, session_id=sid),
                          status=status, trackpoint_count=points)
        manager.sessions[sid] = LiveTrackSessionCoordinator(manager, session)
    sensor = GarminActiveCountSensor(manager)
    binary = GarminAnyActiveBinarySensor(manager)
    assert binary.is_on
    attrs = binary.extra_state_attributes
    assert sensor.native_value == attrs["active_count"] == len(attrs["active_summaries"]) == 5
    assert sensor.extra_state_attributes == {"tracking_count": 3, "waiting_count": 2}
    assert attrs["tracking_count"] == 3 and attrs["waiting_count"] == 2
    entry = SimpleNamespace(runtime_data=SimpleNamespace(manager=manager))
    diagnostics = await async_get_config_entry_diagnostics(manager.hass, entry)
    assert diagnostics["active_session_count"] == 5
