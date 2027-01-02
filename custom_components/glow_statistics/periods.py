"""Use and cost over whole UK days: yesterday, the last 30 days and last month.

They come from the integration's own long-term statistics, added up by UK day, so late readings
count on the day they belong to. The Overview and the sensors both take them from here.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import TARIFF_TZ
from .coordinator import GlowCoordinator, Stream

_LOGGER = logging.getLogger(__name__)

YESTERDAY = "yesterday"
LAST_30_DAYS = "last_30_days"  # the 30 full days up to yesterday
LAST_MONTH = "last_month"  # the calendar month before this one
PERIODS = (YESTERDAY, LAST_30_DAYS, LAST_MONTH)

# kWh or GBP by statistic ID and UK day; days without readings are missing.
type Daily = dict[str, dict[date, float]]


@dataclass(frozen=True, slots=True)
class Total:
    """One meter's use and cost over a period."""

    first: date
    last: date
    kwh: float | None  # None without readings
    cost: float | None  # None without a price; for export, the money earned
    days: int  # days with readings: fewer than ``length`` with a short history or a gap
    complete: bool  # Glow has readings from after the last day

    @property
    def length(self) -> int:
        """Days in the period."""
        return (self.last - self.first).days + 1


def uk_midnight(day: date) -> datetime:
    """Start of a UK day, in UTC."""
    return datetime.combine(day, datetime.min.time(), TARIFF_TZ).astimezone(UTC)


def period_days(period: str, today: date) -> tuple[date, date]:
    """First and last day of a period, seen from the UK day ``today``."""
    yesterday = today - timedelta(days=1)
    if period == LAST_MONTH:
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last
    return (yesterday - timedelta(days=29) if period == LAST_30_DAYS else yesterday), yesterday


async def async_daily(hass: HomeAssistant, streams: Iterable[Stream], today: date) -> Daily:
    """Each day's use and cost, for the days of every period."""
    ids = {i for s in streams for i in (s.energy_id, s.cost_id) if i}
    if not ids:
        return {}
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        uk_midnight(min(period_days(period, today)[0] for period in PERIODS)),
        uk_midnight(today),
        ids,
        "hour",
        None,
        {"change"},
    )
    out: Daily = {}
    for statistic_id, items in rows.items():
        days: dict[date, float] = defaultdict(float)
        for row in items:
            if row.get("change") is None:
                continue
            days[datetime.fromtimestamp(row["start"], UTC).astimezone(TARIFF_TZ).date()] += row["change"]
        out[statistic_id] = dict(days)
    return out


def period_total(stream: Stream, daily: Daily, period: str, today: date, latest: datetime | None) -> Total:
    """A meter's total; ``latest`` is the end of its newest reading."""
    first, last = period_days(period, today)
    usage = {d: v for d, v in daily.get(stream.energy_id, {}).items() if d >= first}
    costs = daily.get(stream.cost_id, {}) if stream.cost_id else {}
    used = [v for d, v in usage.items() if d <= last]
    cost = [v for d, v in costs.items() if first <= d <= last]
    return Total(
        first=first,
        last=last,
        kwh=round(sum(used), 3) if used else None,
        cost=round(sum(cost), 2) if cost else None,
        days=len(used),
        complete=(latest is not None and latest >= uk_midnight(last + timedelta(days=1)))
        or any(d > last for d in usage),
    )


class PeriodTotals(DataUpdateCoordinator[tuple[date, dict[str, dict[str, Total]]]]):
    """Every meter's totals for the sensors: the UK day they were worked out on, then the totals
    by meter and period. Worked out again after each import and at UK midnight."""

    def __init__(self, history: GlowCoordinator) -> None:
        super().__init__(
            history.hass, _LOGGER, name=f"{history.name}_periods", config_entry=history.config_entry
        )
        self._history = history
        self._waiting = False
        self._lock = asyncio.Lock()

    @callback
    def async_recalculate(self) -> None:
        """Work the totals out again, once for everything that changes until it starts."""
        if self._waiting:
            return
        self._waiting = True
        self._history.config_entry.async_create_background_task(self.hass, self._recalculate(), self.name)

    async def _recalculate(self) -> None:
        async with self._lock:
            self._waiting = False
            await self.async_refresh()

    async def _async_update_data(self) -> tuple[date, dict[str, dict[str, Total]]]:
        # The import hands its rows to the recorder, which may still be writing them.
        await get_instance(self.hass).async_block_till_done()
        today = dt_util.now(TARIFF_TZ).date()
        daily = await async_daily(self.hass, self._history.streams, today)
        found = self._history.data.streams if self._history.data else {}
        totals = {}
        for stream in self._history.streams:
            latest = found[stream.key].last_reading if stream.key in found else None
            totals[stream.key] = {p: period_total(stream, daily, p, today, latest) for p in PERIODS}
        return today, totals
