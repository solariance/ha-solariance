"""The history backfill's statistics read against Home Assistant's real
recorder: hourly long-term statistics from months ago, as kWh per hour."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.solariance import history, upload

ENTITY = "sensor.pv_energy"
NOW = datetime(2026, 7, 1, 8, 7, tzinfo=UTC)
FIRST = datetime(2025, 9, 1, 0, 0, tzinfo=UTC)       # the sensor's first hour, 303 days ago


@pytest.fixture
async def mock_recorder_before_hass(async_test_recorder) -> None:
    """The recorder's database comes before Home Assistant (phcc's rule)."""


async def _import(hass, readings, unit="kWh"):
    """`readings`: (hour start, what the meter has counted since Home
    Assistant first saw it, at the end of that hour): the `sum` the recorder
    keeps, which starts near zero whatever the meter shows."""
    metadata = {"has_sum": True, "mean_type": StatisticMeanType.NONE, "name": None,
                "source": "recorder", "statistic_id": ENTITY, "unit_class": "energy",
                "unit_of_measurement": unit}
    async_import_statistics(hass, metadata, [{"start": start, "state": total, "sum": total}
                                             for start, total in readings])
    await async_wait_recording_done(hass)


async def test_hours_from_months_ago_read_as_kwh_per_hour(recorder_mock, hass):
    await _import(hass, [(FIRST, 0.5), (FIRST + timedelta(hours=1), 2.0),
                         (FIRST + timedelta(hours=2), 2.0), (FIRST + timedelta(hours=3), 4.25),
                         (FIRST + timedelta(days=200), 1000.0),
                         (FIRST + timedelta(days=200, hours=1), 1002.0)])
    spans, end = [], NOW.replace(minute=0)
    while (bounds := history.span(end, NOW)) is not None:
        spans.append(bounds)
        end = bounds[0]
    values = []
    for start, end in spans:
        values += upload.hourly_values(await upload.async_period_rows(hass, ENTITY, start, end))
    values.sort()
    # The first hour's change is what the recorder had counted by its end.
    # The hour after a gap carries everything the meter counted in the gap
    # (here 200 days without statistics): sent as it is, like the hourly
    # upload sends it, and for Solariance to judge (above 150 % of the
    # system's size it is refused as implausible).
    assert values == [["2025-09-01T00:00:00Z", 0.5], ["2025-09-01T01:00:00Z", 1.5],
                      ["2025-09-01T02:00:00Z", 0.0], ["2025-09-01T03:00:00Z", 2.25],
                      ["2026-03-20T00:00:00Z", 995.75], ["2026-03-20T01:00:00Z", 2.0]]


async def test_a_meter_in_wh_is_read_in_kwh(recorder_mock, hass):
    await _import(hass, [(FIRST, 500.0), (FIRST + timedelta(hours=1), 2000.0)], unit="Wh")
    rows = await upload.async_period_rows(hass, ENTITY, FIRST - timedelta(days=1),
                                          FIRST + timedelta(days=1))
    assert upload.hourly_values(rows)[-1] == ["2025-09-01T01:00:00Z", 1.5]


async def test_a_sensor_without_statistics_reads_as_nothing(recorder_mock, hass):
    assert await upload.async_period_rows(hass, ENTITY, FIRST, NOW) == []
