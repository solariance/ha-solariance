"""The history backfill (0.5): the production sensor's past, sent once, newest
first, 50 days per request; what stops it, what lets it go on, and how an
entry from before 0.5 is asked."""
from __future__ import annotations

import itertools
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.solariance import history, repairs, upload
from custom_components.solariance.api import SolarianceApiClient
from custom_components.solariance.const import (
    API_BASE,
    CONF_API_TOKEN,
    CONF_SCAN_INTERVAL,
    CONF_SYSTEM_ID,
    CONF_UPLOAD_HISTORY,
    CONF_UPLOAD_SENSOR,
    DOMAIN,
)
from custom_components.solariance.coordinator import token_scope_issue_id
from custom_components.solariance.diagnostics import async_get_config_entry_diagnostics

from .conftest import NOW, SYSTEM_ID, TOKEN, envelope, make_payload

UPLOAD_URL = f"{API_BASE}/measured/production/upload"
SENSOR = "sensor.pv_energy"
ENTRY_ID = "historyentry0001"
KEY = history.storage_key(ENTRY_ID)
HOUR = datetime(2026, 7, 1, 8, 0, tzinfo=UTC)            # the last full hour at NOW (08:07 UTC)
OLDEST = HOUR - timedelta(days=400) + timedelta(hours=2)
OK = envelope({"totals": {"stored": 2, "rejected": 0}})
READONLY = {"code": 403, "message": "read-only",
            "data": {"reason": "token_scope", "permission": "ReadOnly", "needed": "Upload"}}


def period_rows(spans=None, empty_before=None):
    """A stand-in for upload.async_period_rows: two hours per span (its first
    and its last), none in a span that ends at or before `empty_before`. The
    spans asked for are collected in `spans`."""
    async def rows(_hass, _sensor, start, end):
        if spans is not None:
            spans.append((start, end))
        if empty_before is not None and end <= empty_before:
            return []
        return [{"start": start.timestamp(), "change": 1.5},
                {"start": (end - timedelta(hours=1)).timestamp(), "change": 0.25}]
    return rows


def uploads(aioclient_mock):
    """The first hour of every upload request, in the order they were sent."""
    return [c[2]["series"][0]["values"][0][0] for c in aioclient_mock.mock_calls
            if c[0] == "POST" and str(c[1]) == UPLOAD_URL]


def backfill(hass):
    client = SolarianceApiClient(async_get_clientsession(hass), TOKEN)
    return history.HistoryBackfill(hass, client, entry_id=ENTRY_ID, title="Roof",
                                   system_id=SYSTEM_ID, sensor=SENSOR)


def answer(aioclient_mock, **response):
    aioclient_mock.clear_requests()
    aioclient_mock.post(UPLOAD_URL, **(response or {"json": OK}))


# ─── The spans ──────────────────────────────────────────────────────────────

def test_the_spans_are_fifty_days_back_to_the_oldest_hour_solariance_takes():
    now = NOW.astimezone(UTC)
    assert history.span(HOUR, now) == (HOUR - timedelta(days=50), HOUR)
    last_end = HOUR - timedelta(days=350)
    assert history.span(last_end, now) == (OLDEST, last_end), "the last one is cut"
    assert history.span(OLDEST, now) is None
    # An hour later the window has moved: the same end is already outside.
    assert history.span(OLDEST + timedelta(minutes=30), now + timedelta(hours=1)) is None


def test_the_stored_state_reads_back_and_another_sensor_starts_anew():
    state = history.HistoryState(sensor=SENSOR, started_utc=HOUR, next_end_utc=HOUR - timedelta(days=50),
                                 outcome="running", requests=1, hours_sent=1200, stored=1100,
                                 rejected=3, skipped=1, tries=2)
    assert history.HistoryState.from_dict(state.as_dict(), SENSOR) == state
    for stored in (None, "x", {}, state.as_dict() | {"sensor": "sensor.other"}):
        assert history.HistoryState.from_dict(stored, SENSOR) == history.HistoryState(sensor=SENSOR)
    odd = history.HistoryState.from_dict(
        {"sensor": SENSOR, "next_end_utc": "nonsense", "requests": -4, "stored": True, "outcome": 7},
        SENSOR)
    assert odd == history.HistoryState(sensor=SENSOR)


# ─── The walk ───────────────────────────────────────────────────────────────

async def test_the_walk_sends_eight_requests_newest_first_and_is_then_done(
        hass, hass_storage, aioclient_mock, caplog):
    caplog.set_level(logging.INFO)
    walk, spans, now = backfill(hass), [], NOW.astimezone(UTC)
    await walk.async_load()
    answer(aioclient_mock)
    with patch.object(history, "async_period_rows", period_rows(spans)):
        for request in range(1, 9):
            assert await walk.async_send_next(now) is True
            assert walk.state.requests == request and walk.state.outcome == "running"
            assert hass_storage[KEY]["data"]["next_end_utc"] == walk.state.next_end_utc.isoformat()
        assert await walk.async_send_next(now) is False
        assert await walk.async_send_next(now) is False, "a finished walk does nothing"
    assert spans[0] == (HOUR - timedelta(days=50), HOUR) and spans[-1][0] == OLDEST
    assert all(earlier[0] == later[1] for earlier, later in itertools.pairwise(spans))
    sent = uploads(aioclient_mock)
    assert len(sent) == 8 and sent == sorted(sent, reverse=True)
    assert sent[0] == "2026-05-12T08:00:00Z" and sent[-1] == "2025-05-27T10:00:00Z"
    payload = aioclient_mock.mock_calls[0][2]
    assert (payload["source"], payload["unit"], payload["interval_minutes"]) == ("ha_sensor", "kWh", 60)
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == f"Bearer {TOKEN}"
    state = walk.state
    assert state.done and (state.outcome, state.hours_sent, state.stored) == ("done", 16, 16)
    assert hass_storage[KEY]["data"]["finished_utc"] == now.isoformat()
    assert "sending up to 400 days" in caplog.text
    assert "done. 16 hours sent in 8 requests, 16 new to Solariance, 0 refused" in caplog.text


async def test_spans_without_statistics_cost_no_request(hass, hass_storage, aioclient_mock):
    """A sensor that is 60 days old: two requests, then the rest of the 400
    days is read and found empty in the same run."""
    walk, spans, now = backfill(hass), [], NOW.astimezone(UTC)
    await walk.async_load()
    answer(aioclient_mock)
    with patch.object(history, "async_period_rows",
                      period_rows(spans, empty_before=HOUR - timedelta(days=100))):
        assert await walk.async_send_next(now) is True
        assert await walk.async_send_next(now) is True
        assert await walk.async_send_next(now) is False
    assert len(uploads(aioclient_mock)) == 2 and len(spans) == 8
    assert walk.state.done and walk.state.requests == 2


async def test_a_sensor_without_any_statistics_is_done_without_a_request(hass, hass_storage, aioclient_mock):
    walk = backfill(hass)
    await walk.async_load()
    answer(aioclient_mock)
    with patch.object(history, "async_period_rows", AsyncMock(return_value=[])):
        assert await walk.async_send_next(NOW.astimezone(UTC)) is False
    assert walk.state.done and aioclient_mock.call_count == 0


async def test_a_refusal_stops_the_walk_where_it_stands(hass, hass_storage, aioclient_mock, caplog):
    walk, now = backfill(hass), NOW.astimezone(UTC)
    await walk.async_load()
    with patch.object(history, "async_period_rows", period_rows()):
        answer(aioclient_mock)
        assert await walk.async_send_next(now) is True
        stands = walk.state.next_end_utc
        for response, outcome, reason in (
                ({"status": 403, "json": READONLY}, "refused", "token_scope"),
                ({"status": 403, "json": {"code": 403, "data": None}}, "refused", "token_scope"),
                ({"status": 403, "json": {"code": 403, "data": {"reason": "feature_required"}}},
                 "refused", "feature_required"),
                ({"status": 429, "headers": {"Retry-After": "120"}}, "rate_limited", None),
                ({"status": 401}, "auth", None),
                ({"status": 502}, "failed", "SolarianceConnectionError")):
            caplog.clear()
            before = (walk.state.outcome, walk.state.reason)
            answer(aioclient_mock, **response)
            assert await walk.async_send_next(now) is False, response
            assert (walk.state.outcome, walk.state.reason) == (outcome, reason)
            assert walk.state.next_end_utc == stands and not walk.state.done
            assert hass_storage[KEY]["data"]["outcome"] == outcome
            # Logged once per change: an older API's 403 without a reason reads as the same refusal.
            logged = "It goes on after the next hourly upload that Solariance answers." in caplog.text
            assert logged is ((outcome, reason) != before), response
        # The same outcome again is not logged again.
        caplog.clear()
        assert await walk.async_send_next(now) is False
        assert "history upload" not in caplog.text
        # Answered again: the same span is sent, and the walk goes on.
        answer(aioclient_mock)
        assert await walk.async_send_next(now) is True
    assert uploads(aioclient_mock) == [(stands - timedelta(days=50)).strftime("%Y-%m-%dT%H:%M:%SZ")]
    assert walk.state.requests == 2 and walk.state.outcome == "running"


async def test_a_read_only_token_raises_the_tokens_repair_issue(hass, hass_storage, aioclient_mock):
    walk = backfill(hass)
    await walk.async_load()
    answer(aioclient_mock, status=403, json=READONLY)
    with patch.object(history, "async_period_rows", period_rows()):
        assert await walk.async_send_next(NOW.astimezone(UTC)) is False
    issue = ir.async_get(hass).async_get_issue(DOMAIN, token_scope_issue_id(ENTRY_ID))
    assert issue is not None and issue.translation_key == "token_scope"
    answer(aioclient_mock, status=403, json={"code": 403, "data": {"reason": "feature_required"}})
    ir.async_delete_issue(hass, DOMAIN, token_scope_issue_id(ENTRY_ID))
    with patch.object(history, "async_period_rows", period_rows()):
        assert await walk.async_send_next(NOW.astimezone(UTC)) is False
    assert not ir.async_get(hass).issues, "the plan's refusal is fixed at solariance.de"


async def test_a_span_refused_as_a_request_three_times_is_left_out(hass, hass_storage, aioclient_mock, caplog):
    walk, now = backfill(hass), NOW.astimezone(UTC)
    await walk.async_load()
    answer(aioclient_mock, status=400, json={"code": 400, "data": {"reason": "invalid_series"}})
    with patch.object(history, "async_period_rows", period_rows()):
        for tries in (1, 2):
            assert await walk.async_send_next(now) is False
            assert (walk.state.outcome, walk.state.reason, walk.state.tries) == (
                "failed", "invalid_series", tries)
            assert walk.state.next_end_utc == HOUR
        assert await walk.async_send_next(now) is True
        assert (walk.state.skipped, walk.state.tries, walk.state.requests) == (1, 0, 0)
        assert walk.state.next_end_utc == HOUR - timedelta(days=50)
        assert "were refused 3 times (invalid_series) and are left out" in caplog.text
        answer(aioclient_mock)
        assert await walk.async_send_next(now) is True
    assert walk.state.requests == 1 and walk.state.skipped == 1


async def test_a_recorder_problem_is_a_failure_not_an_exception(hass, hass_storage, aioclient_mock):
    walk = backfill(hass)
    await walk.async_load()
    with patch.object(history, "async_period_rows", AsyncMock(side_effect=KeyError("recorder"))):
        assert await walk.async_send_next(NOW.astimezone(UTC)) is False
    assert (walk.state.outcome, walk.state.reason) == ("failed", "KeyError")


async def test_a_restart_goes_on_where_it_stopped_and_another_sensor_starts_anew(
        hass, hass_storage, aioclient_mock):
    stands = HOUR - timedelta(days=350)
    stored = history.HistoryState(sensor=SENSOR, started_utc=HOUR, next_end_utc=stands,
                                  outcome="running", requests=7, hours_sent=14, stored=14)
    hass_storage[KEY] = {"version": 1, "minor_version": 1, "key": KEY, "data": stored.as_dict()}
    walk = backfill(hass)
    await walk.async_load()
    assert walk.state == stored
    answer(aioclient_mock)
    with patch.object(history, "async_period_rows", period_rows()):
        assert await walk.async_send_next(NOW.astimezone(UTC)) is True
        assert await walk.async_send_next(NOW.astimezone(UTC)) is False
    assert uploads(aioclient_mock) == ["2025-05-27T10:00:00Z"] and walk.state.requests == 8

    hass_storage[KEY]["data"]["sensor"] = "sensor.old_meter"
    fresh = backfill(hass)
    await fresh.async_load()
    assert fresh.state == history.HistoryState(sensor=SENSOR)
    finished = backfill(hass)
    hass_storage[KEY]["data"] = walk.state.as_dict()
    await finished.async_load()
    finished.async_start()
    assert finished._cancel is None, "a finished walk schedules nothing"


# ─── In the entry ───────────────────────────────────────────────────────────

def _entry(options=None):
    return MockConfigEntry(domain=DOMAIN, title="Roof", unique_id=SYSTEM_ID, entry_id=ENTRY_ID,
                           data={CONF_API_TOKEN: TOKEN, CONF_SYSTEM_ID: SYSTEM_ID}, options=options or {})


async def _setup(hass, freezer, aioclient_mock, entry, **response):
    freezer.move_to(NOW)
    aioclient_mock.get(f"{API_BASE}/forecast/power", json=envelope(make_payload()))
    aioclient_mock.post(UPLOAD_URL, **(response or {"json": OK}))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _fire(hass, freezer, moment):
    freezer.move_to(moment)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _diagnostics(hass, entry):
    return (await async_get_config_entry_diagnostics(hass, entry))["upload_history"]


ON = {CONF_SCAN_INTERVAL: 60, CONF_UPLOAD_SENSOR: SENSOR, CONF_UPLOAD_HISTORY: True}


async def test_the_entry_sends_the_past_a_minute_after_setup_then_every_thirty_seconds(
        hass, hass_storage, freezer, aioclient_mock):
    entry = _entry(ON)
    with patch.object(history, "async_period_rows", period_rows()), \
            patch.object(upload, "async_hourly_rows", AsyncMock(return_value=[])):
        await _setup(hass, freezer, aioclient_mock, entry)
        assert uploads(aioclient_mock) == [], "nothing at setup"
        assert (await _diagnostics(hass, entry))["outcome"] is None
        await _fire(hass, freezer, NOW + timedelta(seconds=59))
        assert uploads(aioclient_mock) == []
        await _fire(hass, freezer, NOW + timedelta(seconds=61))
        assert uploads(aioclient_mock) == ["2026-05-12T08:00:00Z"]
        await _fire(hass, freezer, NOW + timedelta(seconds=80))
        assert len(uploads(aioclient_mock)) == 1, "the next one waits 30 seconds"
        moment = NOW + timedelta(seconds=61)
        for _request in range(9):
            moment += timedelta(seconds=31)
            await _fire(hass, freezer, moment)
        assert len(uploads(aioclient_mock)) == 8
        status = await _diagnostics(hass, entry)
        assert (status["outcome"], status["requests"], status["hours_sent"]) == ("done", 8, 16)
        assert status["sensor"] == SENSOR and status["finished_utc"] is not None
        # A reload (a restart) finds the walk finished and sends nothing.
        aioclient_mock.clear_requests()
        aioclient_mock.get(f"{API_BASE}/forecast/power", json=envelope(make_payload()))
        aioclient_mock.post(UPLOAD_URL, json=OK)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await _fire(hass, freezer, moment + timedelta(minutes=5))
        assert uploads(aioclient_mock) == []
        assert (await _diagnostics(hass, entry))["outcome"] == "done"


async def test_an_unloaded_entry_sends_nothing_more(hass, hass_storage, freezer, aioclient_mock):
    entry = _entry(ON)
    with patch.object(history, "async_period_rows", period_rows()), \
            patch.object(upload, "async_hourly_rows", AsyncMock(return_value=[])):
        await _setup(hass, freezer, aioclient_mock, entry)
        await _fire(hass, freezer, NOW + timedelta(seconds=61))
        assert len(uploads(aioclient_mock)) == 1
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        await _fire(hass, freezer, NOW + timedelta(minutes=10))
    assert len(uploads(aioclient_mock)) == 1
    assert hass_storage[KEY]["data"]["requests"] == 1, "where it stood is kept for the next start"


async def test_a_waiting_walk_goes_on_after_an_hourly_upload_that_was_answered(
        hass, hass_storage, freezer, aioclient_mock):
    entry = _entry(ON)
    hourly = AsyncMock(return_value=[{"start": HOUR.timestamp() - 3600, "change": 1.0}])
    with patch.object(history, "async_period_rows", period_rows()), \
            patch.object(upload, "async_hourly_rows", hourly):
        await _setup(hass, freezer, aioclient_mock, entry, status=429, headers={"Retry-After": "600"})
        # The hourly upload of this minute and the walk's first request: both hit the limit.
        await _fire(hass, freezer, NOW + timedelta(seconds=61))
        assert (await _diagnostics(hass, entry))["outcome"] == "rate_limited"
        await _fire(hass, freezer, NOW + timedelta(minutes=30))
        assert (await _diagnostics(hass, entry))["requests"] == 0, "no try of its own while it waits"
        # The next hour's upload is answered: 30 seconds later the walk goes on.
        aioclient_mock.clear_requests()
        aioclient_mock.get(f"{API_BASE}/forecast/power", json=envelope(make_payload()))
        aioclient_mock.post(UPLOAD_URL, json=OK)
        hour = NOW.replace(minute=0) + timedelta(hours=1, minutes=7, seconds=59)
        await _fire(hass, freezer, hour)
        assert entry.runtime_data.upload_state.outcome == "ok"
        assert (await _diagnostics(hass, entry))["requests"] == 0
        await _fire(hass, freezer, hour + timedelta(seconds=31))
        status = await _diagnostics(hass, entry)
        assert (status["outcome"], status["requests"]) == ("running", 1)


async def test_switched_off_nothing_is_sent_and_the_stored_walk_is_removed(
        hass, hass_storage, freezer, aioclient_mock):
    hass_storage[KEY] = {"version": 1, "minor_version": 1, "key": KEY,
                         "data": history.HistoryState(sensor=SENSOR, finished_utc=HOUR).as_dict()}
    entry = _entry(ON | {CONF_UPLOAD_HISTORY: False})
    with patch.object(history, "async_period_rows", period_rows()), \
            patch.object(upload, "async_hourly_rows", AsyncMock(return_value=[])):
        await _setup(hass, freezer, aioclient_mock, entry)
        await _fire(hass, freezer, NOW + timedelta(minutes=5))
    assert uploads(aioclient_mock) == [] and KEY not in hass_storage
    assert await _diagnostics(hass, entry) is None
    assert not ir.async_get(hass).issues


async def test_without_a_sensor_there_is_no_walk_and_no_notice(hass, hass_storage, freezer, aioclient_mock):
    entry = _entry({CONF_SCAN_INTERVAL: 60, CONF_UPLOAD_HISTORY: True})
    await _setup(hass, freezer, aioclient_mock, entry)
    await _fire(hass, freezer, NOW + timedelta(minutes=5))
    assert uploads(aioclient_mock) == [] and await _diagnostics(hass, entry) is None
    assert not ir.async_get(hass).issues


# ─── An entry from before 0.5 ───────────────────────────────────────────────

async def _fix_flow(hass):
    issue_id = history.history_issue_id(ENTRY_ID)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    flow = await repairs.async_create_fix_flow(hass, issue_id, issue.data)
    flow.hass, flow.handler, flow.flow_id, flow.issue_id = hass, DOMAIN, "fix", issue_id
    return flow


async def test_an_entry_that_uploaded_before_is_asked_and_sends_nothing_until_it_answers(
        hass, hass_storage, freezer, aioclient_mock):
    entry = _entry({CONF_SCAN_INTERVAL: 60, CONF_UPLOAD_SENSOR: SENSOR})
    with patch.object(history, "async_period_rows", period_rows()), \
            patch.object(upload, "async_hourly_rows", AsyncMock(return_value=[])):
        await _setup(hass, freezer, aioclient_mock, entry)
        issue = ir.async_get(hass).async_get_issue(DOMAIN, history.history_issue_id(ENTRY_ID))
        assert issue is not None and issue.is_fixable and issue.translation_key == "upload_history"
        assert issue.translation_placeholders == {"title": "Roof", "days": "400"}
        await _fire(hass, freezer, NOW + timedelta(minutes=5))
        assert uploads(aioclient_mock) == [] and await _diagnostics(hass, entry) is None

        flow = await _fix_flow(hass)
        result = await flow.async_step_init()
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "confirm"
        assert result["description_placeholders"] == {"title": "Roof", "days": "400", "sensor": SENSOR}
        assert result["data_schema"]({}) == {CONF_UPLOAD_HISTORY: True}, "ticked by default"
        result = await flow.async_step_confirm({CONF_UPLOAD_HISTORY: True})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == ON, "the other options stay"
        await hass.async_block_till_done()
        assert ir.async_get(hass).async_get_issue(DOMAIN, history.history_issue_id(ENTRY_ID)) is None
        await _fire(hass, freezer, NOW + timedelta(minutes=5, seconds=61))
        assert uploads(aioclient_mock) == ["2026-05-12T08:00:00Z"]


async def test_the_notice_answered_with_no_stays_away_and_sends_nothing(
        hass, hass_storage, freezer, aioclient_mock):
    entry = _entry({CONF_SCAN_INTERVAL: 60, CONF_UPLOAD_SENSOR: SENSOR})
    with patch.object(history, "async_period_rows", period_rows()), \
            patch.object(upload, "async_hourly_rows", AsyncMock(return_value=[])):
        await _setup(hass, freezer, aioclient_mock, entry)
        flow = await _fix_flow(hass)
        result = await flow.async_step_confirm({CONF_UPLOAD_HISTORY: False})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options[CONF_UPLOAD_HISTORY] is False
        await hass.async_block_till_done()
        assert not ir.async_get(hass).issues
        await _fire(hass, freezer, NOW + timedelta(minutes=10))
    assert uploads(aioclient_mock) == []
    gone = await repairs.async_create_fix_flow(hass, history.history_issue_id("nope"),
                                               {"entry_id": "nope"})
    gone.hass, gone.handler, gone.flow_id = hass, DOMAIN, "fix2"
    assert (await gone.async_step_init())["reason"] == "entry_not_found"


# ─── The options and the removal ────────────────────────────────────────────

async def test_the_options_tick_the_past_by_default_and_store_it_only_with_a_sensor(
        hass, hass_storage, freezer, aioclient_mock):
    entry = _entry()
    with patch.object(history, "async_period_rows", period_rows()), \
            patch.object(upload, "async_hourly_rows", AsyncMock(return_value=[])):
        await _setup(hass, freezer, aioclient_mock, entry)
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["data_schema"]({CONF_SCAN_INTERVAL: "30"})[CONF_UPLOAD_HISTORY] is True
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_SCAN_INTERVAL: "30", CONF_UPLOAD_SENSOR: SENSOR})
        assert entry.options == {CONF_SCAN_INTERVAL: 30, CONF_UPLOAD_SENSOR: SENSOR,
                                 CONF_UPLOAD_HISTORY: True}
        await hass.async_block_till_done()
        assert not ir.async_get(hass).issues, "answered in the options: no notice"
        await _fire(hass, freezer, NOW + timedelta(seconds=61))
        assert len(uploads(aioclient_mock)) == 1 and KEY in hass_storage

        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_SCAN_INTERVAL: "30", CONF_UPLOAD_SENSOR: SENSOR,
                                CONF_UPLOAD_HISTORY: False})
        assert entry.options[CONF_UPLOAD_HISTORY] is False
        await hass.async_block_till_done()
        assert KEY not in hass_storage, "unticked: ticking it again sends the past anew"
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["data_schema"]({CONF_SCAN_INTERVAL: "30"})[CONF_UPLOAD_HISTORY] is False

        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_SCAN_INTERVAL: "60", CONF_UPLOAD_HISTORY: True})
        assert entry.options == {CONF_SCAN_INTERVAL: 60}, "no sensor, no answer stored"
        await hass.async_block_till_done()
        await _fire(hass, freezer, NOW + timedelta(minutes=10))
    assert len(uploads(aioclient_mock)) == 1


async def test_removing_the_entry_removes_the_stored_walk_and_the_notice(
        hass, hass_storage, freezer, aioclient_mock):
    entry = _entry(ON)
    with patch.object(history, "async_period_rows", period_rows()), \
            patch.object(upload, "async_hourly_rows", AsyncMock(return_value=[])):
        await _setup(hass, freezer, aioclient_mock, entry)
        await _fire(hass, freezer, NOW + timedelta(seconds=61))
        assert KEY in hass_storage
        history.async_create_history_issue(hass, ENTRY_ID, "Roof")
        assert await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert KEY not in hass_storage and not ir.async_get(hass).issues
