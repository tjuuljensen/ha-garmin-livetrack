"""Regression coverage for successful empty incremental LiveTrack fetches."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import aiohttp
import pytest

from custom_components.garmin_livetrack.client import GarminLiveTrackClient
from custom_components.garmin_livetrack.const import EVENT_POINT_RECEIVED
from custom_components.garmin_livetrack.coordinator import (
    GarminLiveTrackManager,
    LiveTrackSessionCoordinator,
)
from custom_components.garmin_livetrack.models import (
    LiveTrackSession,
    LiveTrackSource,
    LiveTrackStatus,
)


URL = "https://livetrack.garmin.com/session/abc/token/test-token"
BEGIN = datetime(2026, 1, 1, tzinfo=UTC)
EMPTY_PAYLOADS = [[], {"trackPoints": []}, {"trackpoints": []}, {"points": []}]


def _response(payload=None, *, status=200, json_error=None):
    response = MagicMock()
    response.status = status
    response.text = AsyncMock(return_value='<meta name="csrf-token" content="test-csrf">')
    response.json = AsyncMock(return_value=payload, side_effect=json_error)
    context = MagicMock()
    context.__aenter__.return_value = response
    return context


def _client(*responses):
    http = MagicMock()
    http.get.side_effect = responses
    client = GarminLiveTrackClient(hass=None, session=http)
    identity = client.parse_livetrack_identity(URL, source=LiveTrackSource.SERVICE)
    return client, identity, http


def _assert_successful_empty(result):
    assert result.ok is True
    assert result.trackpoints == []
    assert result.errors == []
    assert result.api_status == 200
    assert result.source["trackpoints_source"] == "trackpoints_common"


@pytest.mark.parametrize("payload", EMPTY_PAYLOADS)
@pytest.mark.asyncio
async def test_empty_incremental_is_success(payload):
    client, identity, http = _client(_response(), _response(payload))
    result = await client.fetch_trackpoints(identity, begin=BEGIN)
    _assert_successful_empty(result)
    assert http.get.call_count == 2
    query = parse_qs(urlparse(http.get.call_args.args[0]).query)
    assert query["begin"] == ["2026-01-01T00:00:00Z"]


@pytest.mark.parametrize("payload", EMPTY_PAYLOADS)
@pytest.mark.parametrize("begin", [None, "", "  "])
@pytest.mark.asyncio
async def test_empty_without_effective_begin_remains_missing(payload, begin):
    client, identity, http = _client(_response(), _response(payload))
    result = await client.fetch_trackpoints(identity, begin=begin)
    assert result.ok is False
    assert [error.code for error in result.errors] == ["missing_trackpoints"]
    assert result.source["trackpoints_source"] == "none"
    assert "begin" not in parse_qs(urlparse(http.get.call_args.args[0]).query)


@pytest.mark.parametrize(
    "payload",
    [{}, None, False, "", {"unrelated": []}, {"trackPoints": None},
     {"trackPoints": {}}, {"trackPoints": [{}]}, [None],
     {"trackPoints": [], "error": "denied"}, {"data": {"trackPoints": []}}],
)
@pytest.mark.asyncio
async def test_unrecognized_payload_remains_missing(payload):
    client, identity, _ = _client(_response(), _response(payload))
    result = await client.fetch_trackpoints(identity, begin=BEGIN)
    assert result.ok is False
    assert result.trackpoints == []
    assert [error.code for error in result.errors] == ["missing_trackpoints"]
    assert result.source["trackpoints_source"] == "none"


@pytest.mark.parametrize("status", [429, 500, 503])
@pytest.mark.asyncio
async def test_http_failure_is_not_empty_success(status):
    client, identity, _ = _client(_response(), _response([], status=status))
    result = await client.fetch_trackpoints(identity, begin=BEGIN)
    assert result.ok is False
    assert result.api_status == status
    assert "trackpoints_http_error" in {error.code for error in result.errors}


@pytest.mark.asyncio
async def test_invalid_json_and_connection_failure_are_not_empty_success():
    for response, code in [
        (_response(json_error=json.JSONDecodeError("invalid", "<html>", 0)), "malformed_response"),
        (aiohttp.ClientConnectionError("offline"), "trackpoints_request_error"),
    ]:
        client, identity, _ = _client(_response(), response)
        result = await client.fetch_trackpoints(identity, begin=BEGIN)
        assert result.ok is False
        assert code in {error.code for error in result.errors}
        assert result.source["trackpoints_source"] == "none"


@pytest.mark.asyncio
async def test_no_content_is_not_an_explicit_empty_array():
    client, identity, _ = _client(_response(), _response(status=204))
    result = await client.fetch_trackpoints(identity, begin=BEGIN)
    assert result.ok is False
    assert result.api_status == 204
    assert [error.code for error in result.errors] == ["missing_trackpoints"]


@pytest.mark.asyncio
async def test_page_bootstrap_failure_is_not_empty_success():
    client, identity, http = _client(_response(status=503))
    result = await client.fetch_trackpoints(identity, begin=BEGIN)
    assert result.ok is False
    assert "page_http_error" in {error.code for error in result.errors}
    assert http.get.call_count == 1


@pytest.mark.asyncio
async def test_empty_after_successful_csrf_retry():
    client, identity, http = _client(
        _response(), _response(status=403), _response(), _response([]),
    )
    _assert_successful_empty(await client.fetch_trackpoints(identity, begin=BEGIN))
    assert http.get.call_count == 4


@pytest.mark.asyncio
async def test_empty_after_failed_csrf_retry_is_not_success():
    client, identity, http = _client(
        _response(), _response(status=403), _response(), _response([], status=403),
    )
    result = await client.fetch_trackpoints(identity, begin=BEGIN)
    assert result.ok is False
    assert result.api_status == 403
    assert "trackpoints_http_error" in {error.code for error in result.errors}
    assert http.get.call_count == 4


async def _coordinator(hass, client, identity, base):
    store = SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock())
    manager = GarminLiveTrackManager(
        hass, client, store, {"update_profile": "adaptive", "finalization_minutes": 10},
    )
    await manager.async_setup()
    session = LiveTrackSession(
        identity, None, None, None, None, None, base, None, None, None, 0,
        LiveTrackStatus.DISCOVERED,
    )
    coord = LiveTrackSessionCoordinator(manager, session)
    manager.sessions[identity.session_id] = coord
    return coord


def _session_metadata(**extra):
    return {"sessionId": "abc", "userDisplayName": "Runner", "activityType": "running",
            "postTrackPointFrequency": 10, **extra}


def _point(timestamp):
    return {"dateTime": timestamp.isoformat(), "position": {"lat": 55.67, "lon": 12.56},
            "distance": 1000, "duration": 300, "speed": 3.0, "heartRate": 150,
            "altitude": 30, "totalElevationGainMeters": 25, "power": 220, "cadence": 80}


@pytest.mark.parametrize("end_mode", ["metadata", "inactive"])
@pytest.mark.asyncio
async def test_real_client_empty_incremental_preserves_state_and_finalizes(hass, monkeypatch, end_mode):
    # Use a real client and coordinator; script HTTP only. Supply deterministic
    # metadata fetch times without replacing the client's datetime coercion.
    base = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)
    last_metadata = _session_metadata(**(
        {"end": (base + timedelta(seconds=30)).isoformat()} if end_mode == "metadata" else {}
    ))
    client, identity, http = _client(
        _response(), _response(_session_metadata()), _response(), _response([_point(base)]),
        _response(), _response(_session_metadata()),
        _response(), _response(_session_metadata()), _response(), _response([]),
        _response(), _response(last_metadata), _response(), _response({"trackPoints": []}),
    )
    coord = await _coordinator(hass, client, identity, base)
    final_offset = timedelta(seconds=40) if end_mode == "metadata" else timedelta(minutes=60)
    poll_times = iter([base, base + timedelta(seconds=5), base + timedelta(seconds=20), base + final_offset])
    real_fetch_session = client.fetch_session

    async def timed_fetch_session(identity):
        result = await real_fetch_session(identity)
        result.fetched_at = next(poll_times)
        return result

    monkeypatch.setattr(client, "fetch_session", timed_fetch_session)
    legacy = AsyncMock(side_effect=AssertionError("Unexpected legacy fallback"))
    monkeypatch.setattr(client, "fetch_legacy_full", legacy)

    await coord._refresh_once()
    assert coord.session.status == LiveTrackStatus.ACTIVE
    assert coord.session.trackpoint_count == 1
    assert coord.session.last_point.elevation_gain_m == 25
    last = coord._point_to_fetch_payload(coord.session.last_point)
    next_due = base + timedelta(seconds=12)
    assert coord.next_trackpoints_allowed_at == next_due
    assert http.get.call_count == 4

    await coord._refresh_once()  # Not yet due: metadata only.
    assert coord.last_source_branch == "deferred"
    assert http.get.call_count == 6

    await coord._refresh_once()  # Due: real empty incremental response.
    assert coord.session.status == LiveTrackStatus.ACTIVE
    assert coord.session.trackpoint_count == 1
    assert coord._point_to_fetch_payload(coord.session.last_point) == last
    assert coord.session.last_success == base + timedelta(seconds=20)
    assert coord.next_trackpoints_allowed_at == next_due
    assert coord.last_source_branch == "trackpoints_common"
    assert coord.session.errors == []
    assert coord.backoff_until is None
    assert coord.manager.shape_change_count == 0
    assert http.get.call_count == 10
    query = parse_qs(urlparse(http.get.call_args.args[0]).query)
    assert query["begin"] == [base.isoformat().replace("+00:00", "Z")]

    await coord._refresh_once()  # Another empty response; lifecycle still runs.
    assert coord.session.status == LiveTrackStatus.ENDED
    expected_reason = "session_end" if end_mode == "metadata" else "inactive_no_end"
    assert coord.session.end_reason == expected_reason
    assert coord.session.actual_end == base
    assert coord.session.trackpoint_count == 1
    assert coord._point_to_fetch_payload(coord.session.last_point) == last
    assert coord.manager.ended_sessions[identity.session_id] is coord.session
    assert identity.session_id not in coord.manager.sessions
    assert coord.session.errors == []
    assert http.get.call_count == 14
    legacy.assert_not_awaited()
    assert sum(event["event_type"] == EVENT_POINT_RECEIVED for event in hass.bus.fired) == 1


@pytest.mark.parametrize("case", ["initial_empty", "malformed", "transport"])
@pytest.mark.asyncio
async def test_real_client_keeps_legacy_fallback_for_initial_or_failed_fetch(hass, monkeypatch, case):
    base = datetime.now(UTC).replace(microsecond=0)
    response = {
        "initial_empty": _response([]),
        "malformed": _response({"trackPoints": None}),
        "transport": aiohttp.ClientConnectionError("offline"),
    }[case]
    # The legacy metadata payload also contains a point, as supported by normalize_payload.
    client, identity, http = _client(
        _response(), _response(_session_metadata()), _response(), response,
        _response(), _response(_session_metadata(trackPoints=[_point(base)])),
    )
    coord = await _coordinator(hass, client, identity, base)
    if case != "initial_empty":
        coord.session.last_point = coord._to_point(_point(base - timedelta(seconds=20)))
        coord.session.trackpoint_count = 1
    legacy = AsyncMock(wraps=client.fetch_legacy_full)
    monkeypatch.setattr(client, "fetch_legacy_full", legacy)

    await coord._refresh_once()
    legacy.assert_awaited_once_with(identity)
    assert coord.session.status == LiveTrackStatus.ACTIVE
    assert coord.session.trackpoint_count == (1 if case == "initial_empty" else 2)
    assert coord.session.last_point.timestamp == base
    assert "missing_trackpoints" in {error.code for error in coord.session.errors}
    if case == "transport":
        assert "trackpoints_request_error" in {error.code for error in coord.session.errors}
        assert coord.backoff_until is not None
    assert http.get.call_count == 6
