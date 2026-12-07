"""The history backfill (0.5): the production sensor's past, sent once.

WHY. The hourly upload (upload.py) sends what comes from now on, 48 hours at a
time. Home Assistant has kept the sensor's hourly statistics since the sensor
exists; Solariance takes measured production up to 400 days back. So the past
is sent once: what Solariance holds of the roof then starts with its past,
not on the day the upload was switched on, and the calibration has the last
days at once instead of collecting them.

WHAT IS SENT. The same values as the hourly upload (upload.hourly_values: the
`change` of each full hour in kWh, labelled by the hour's start in UTC, source
"ha_sensor"), from the last full hour back to HISTORY_DAYS days ago, newest
first, HISTORY_CHUNK_DAYS days per request. A span without statistics (before
the sensor existed) costs one recorder read and no request. Solariance FILLS
ONLY, so hours it already has are kept, and a walk that starts again stores
nothing twice.

WHEN. The first request HISTORY_START_DELAY after the entry is set up, the
next ones HISTORY_PAUSE apart. Where the walk stands is kept in .storage
(solariance.history.<entry id>), so a restart goes on where it stopped and a
finished walk never runs again. Another sensor starts a new walk. Switched off
in the options (or with no sensor) the stored state is removed, so switching
it on again sends the past anew.

WHEN IT IS REFUSED. Anything but an answer stops the walk until the hourly
upload has been answered again (async_resume): that upload already knows how
long to stay quiet after a 403, raises the token's repair issue and logs why.
The walk only says where it stands (diagnostics: `upload_history`) and logs a
change of its outcome once. A chunk Solariance refuses as a request (a 4xx
that is not the token, the plan or the limit) is tried HISTORY_CHUNK_TRIES
times, then left out, so one bad span cannot hold back the older ones.

EXISTING ENTRIES. An entry that uploaded before 0.5 has no answer stored for
CONF_UPLOAD_HISTORY. It is asked once, by a repair notice with the same
checkbox as the options (repairs.UploadHistoryFlow); nothing of the past is
sent before the answer.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import (
    SolarianceApiClient,
    SolarianceAuthError,
    SolarianceError,
    SolarianceRateLimitError,
    SolarianceRefusedError,
    SolarianceRequestError,
)
from .const import (
    DOMAIN,
    HISTORY_CHUNK_DAYS,
    HISTORY_CHUNK_TRIES,
    HISTORY_DAYS,
    HISTORY_MARGIN,
    HISTORY_PAUSE,
    HISTORY_START_DELAY,
    LOGGER,
)
from .coordinator import async_create_token_scope_issue
from .upload import async_period_rows, hourly_values, payload

STORAGE_VERSION = 1


def storage_key(entry_id: str) -> str:
    return f"{DOMAIN}.history.{entry_id}"


def history_issue_id(entry_id: str) -> str:
    """The repair notice that asks an entry from before 0.5 whether its past
    readings may be sent."""
    return f"upload_history_{entry_id}"


@callback
def async_create_history_issue(hass: HomeAssistant, entry_id: str, title: str) -> None:
    """Ask once: the fix is the options' checkbox (repairs.UploadHistoryFlow).
    Nothing is wrong: the lowest severity there is, and it is raised again at
    every setup until the entry holds an answer."""
    ir.async_create_issue(
        hass, DOMAIN, history_issue_id(entry_id),
        is_fixable=True, is_persistent=False, severity=ir.IssueSeverity.WARNING,
        translation_key="upload_history",
        translation_placeholders={"title": title, "days": str(HISTORY_DAYS)},
        data={"entry_id": entry_id})


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _moment(value: Any) -> datetime | None:
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
    return None if parsed is None or parsed.tzinfo is None else parsed.astimezone(UTC)


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


@dataclass
class HistoryState:
    """Where the walk stands: kept in .storage and shown in diagnostics."""

    sensor: str | None = None
    started_utc: datetime | None = None
    next_end_utc: datetime | None = None     # the end of the next span to send; None: not begun
    finished_utc: datetime | None = None
    last_run_utc: datetime | None = None
    outcome: str | None = None    # running | done | refused | rate_limited | auth | failed
    reason: str | None = None
    requests: int = 0             # answered requests
    hours_sent: int = 0
    stored: int = 0
    rejected: int = 0
    skipped: int = 0              # spans left out after HISTORY_CHUNK_TRIES refusals
    tries: int = 0                # refusals of the span at next_end_utc

    @property
    def done(self) -> bool:
        return self.finished_utc is not None

    def as_dict(self) -> dict[str, Any]:
        return {"sensor": self.sensor, "started_utc": _iso(self.started_utc),
                "next_end_utc": _iso(self.next_end_utc), "finished_utc": _iso(self.finished_utc),
                "last_run_utc": _iso(self.last_run_utc), "outcome": self.outcome,
                "reason": self.reason, "requests": self.requests, "hours_sent": self.hours_sent,
                "stored": self.stored, "rejected": self.rejected, "skipped": self.skipped,
                "tries": self.tries}

    @classmethod
    def from_dict(cls, data: Any, sensor: str) -> HistoryState:
        """What .storage holds for this sensor; a fresh walk for anything else
        (nothing stored, another sensor, a file that does not read)."""
        if not isinstance(data, dict) or data.get("sensor") != sensor:
            return cls(sensor=sensor)
        outcome, reason = data.get("outcome"), data.get("reason")
        return cls(sensor=sensor, started_utc=_moment(data.get("started_utc")),
                   next_end_utc=_moment(data.get("next_end_utc")),
                   finished_utc=_moment(data.get("finished_utc")),
                   last_run_utc=_moment(data.get("last_run_utc")),
                   outcome=outcome if isinstance(outcome, str) else None,
                   reason=reason if isinstance(reason, str) else None,
                   requests=_count(data.get("requests")), hours_sent=_count(data.get("hours_sent")),
                   stored=_count(data.get("stored")), rejected=_count(data.get("rejected")),
                   skipped=_count(data.get("skipped")), tries=_count(data.get("tries")))


def span(next_end: datetime, now: datetime) -> tuple[datetime, datetime] | None:
    """The span to send that ends at `next_end`: HISTORY_CHUNK_DAYS days, cut
    at the oldest hour Solariance still takes at `now`. None: the walk is
    through."""
    hour = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    oldest = hour - timedelta(days=HISTORY_DAYS) + HISTORY_MARGIN
    if next_end <= oldest:
        return None
    return max(next_end - timedelta(days=HISTORY_CHUNK_DAYS), oldest), next_end


async def async_forget(hass: HomeAssistant, entry_id: str) -> None:
    """Remove the stored walk: the entry is gone, or the backfill is off (so
    switching it on again sends the past anew)."""
    await Store(hass, STORAGE_VERSION, storage_key(entry_id)).async_remove()


class HistoryBackfill:
    """One entry's walk through its sensor's past."""

    def __init__(self, hass: HomeAssistant, client: SolarianceApiClient, *, entry_id: str,
                 title: str, system_id: str, sensor: str) -> None:
        self.hass = hass
        self._client = client
        self._entry_id = entry_id
        self._title = title
        self._system_id = system_id
        self._sensor = sensor
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, storage_key(entry_id))
        self._cancel: CALLBACK_TYPE | None = None
        self._running = False
        self._stopped = False
        self.state = HistoryState(sensor=sensor)

    async def async_load(self) -> None:
        """Read where the walk stands; a walk for another sensor starts anew."""
        try:
            stored = await self._store.async_load()
        except Exception:  # noqa: BLE001 -- an unreadable file is a fresh walk, not a failed setup
            LOGGER.warning("%s: the stored history upload state could not be read; starting anew.",
                           self._title)
            stored = None
        self.state = HistoryState.from_dict(stored, self._sensor)

    @callback
    def async_start(self, delay: timedelta = HISTORY_START_DELAY) -> None:
        """Schedule the next request, unless the walk is through, stopped or
        already under way."""
        if self.state.done or self._stopped or self._running or self._cancel is not None:
            return
        self._cancel = async_call_later(self.hass, delay, self._async_step)

    @callback
    def async_resume(self) -> None:
        """The hourly upload was answered: a walk that stopped on a refusal,
        the limit or the network goes on."""
        self.async_start(HISTORY_PAUSE)

    @callback
    def async_stop(self) -> None:
        """The entry unloads: nothing more is scheduled. A request under way
        ends by itself and schedules nothing."""
        self._stopped = True
        if self._cancel is not None:
            self._cancel()
            self._cancel = None

    async def _async_step(self, _now: datetime) -> None:
        self._cancel = None
        if self._running or self._stopped:
            return
        self._running = True
        try:
            advanced = await self.async_send_next(dt_util.utcnow())
        finally:
            self._running = False
        if advanced:
            self.async_start(HISTORY_PAUSE)

    async def async_send_next(self, now: datetime) -> bool:
        """Send the next span that has values. True: it was answered (or left
        out) and the walk may go on; False: the walk is through, or it waits
        for the hourly upload. Never raises."""
        state = self.state
        if state.done:
            return False
        now = now.astimezone(UTC)
        previous = (state.outcome, state.reason)
        state.last_run_utc = now
        if state.next_end_utc is None:
            state.started_utc = now
            state.next_end_utc = now.replace(minute=0, second=0, microsecond=0)
            LOGGER.info("Solariance history upload for %s from %s: sending up to %d days.",
                        self._system_id, self._sensor, HISTORY_DAYS)
        advanced = False
        try:
            while True:
                bounds = span(state.next_end_utc, now)
                if bounds is None:
                    state.finished_utc, state.outcome, state.reason = now, "done", None
                    break
                start, end = bounds
                values = hourly_values(await async_period_rows(self.hass, self._sensor, start, end))
                if not values:
                    # No statistics in this span: no request, and no pause either.
                    state.next_end_utc, state.tries = start, 0
                    continue
                try:
                    answer = await self._client.async_upload_measured(
                        payload(self._system_id, values))
                except SolarianceRequestError as err:
                    state.tries += 1
                    if state.tries < HISTORY_CHUNK_TRIES:
                        state.outcome, state.reason = "failed", err.reason
                        break
                    # Refused as a request every time: leave this span out.
                    state.skipped += 1
                    LOGGER.warning(
                        "Solariance history upload for %s: the hours from %s to %s were refused "
                        "%d times (%s) and are left out.", self._system_id, start.isoformat(),
                        end.isoformat(), state.tries, err.reason or "no reason given")
                else:
                    state.requests += 1
                    state.hours_sent += len(values)
                    state.stored += answer.stored
                    state.rejected += answer.rejected
                state.next_end_utc, state.tries = start, 0
                state.outcome, state.reason = "running", None
                advanced = True
                break
        except SolarianceAuthError:
            state.outcome, state.reason = "auth", None
        except SolarianceRateLimitError:
            state.outcome, state.reason = "rate_limited", None
        except SolarianceRefusedError as err:
            # token_scope (older APIs: no reason): the token may only read.
            state.outcome, state.reason = "refused", err.reason or "token_scope"
            if state.reason == "token_scope":
                async_create_token_scope_issue(self.hass, self._entry_id, self._title)
        except SolarianceError as err:
            state.outcome, state.reason = "failed", type(err).__name__
        except Exception as err:  # noqa: BLE001 -- a recorder problem must not break the entry
            state.outcome, state.reason = "failed", type(err).__name__
        if (state.outcome, state.reason) != previous:
            self._log_change()
        await self._async_save()
        return advanced

    async def _async_save(self) -> None:
        try:
            await self._store.async_save(self.state.as_dict())
        except Exception as err:  # noqa: BLE001 -- the walk goes on; a restart re-sends, fill-only
            LOGGER.warning("%s: the history upload state could not be stored (%s).",
                           self._title, type(err).__name__)

    def _log_change(self) -> None:
        state = self.state
        if state.outcome == "running":
            return
        if state.outcome == "done":
            LOGGER.info(
                "Solariance history upload for %s from %s: done. %d hours sent in %d requests, "
                "%d new to Solariance, %d refused.", self._system_id, self._sensor,
                state.hours_sent, state.requests, state.stored, state.rejected)
            return
        LOGGER.warning(
            "Solariance history upload for %s from %s: %s%s. It goes on after the next hourly "
            "upload that Solariance answers.", self._system_id, self._sensor, state.outcome,
            f" ({state.reason})" if state.reason else "")
