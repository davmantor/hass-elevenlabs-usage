"""ElevenLabs Usage integration for Home Assistant."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    ANALYTICS_API_URL,
    CONF_API_KEY,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    USER_API_URL,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]

type ElevenLabsUsageConfigEntry = ConfigEntry[ElevenLabsUsageCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: ElevenLabsUsageConfigEntry) -> bool:
    """Set up ElevenLabs Usage from a config entry."""
    coordinator = ElevenLabsUsageCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ElevenLabsUsageConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(
    hass: HomeAssistant, entry: ElevenLabsUsageConfigEntry
) -> None:
    """Handle options update."""
    coordinator: ElevenLabsUsageCoordinator = entry.runtime_data
    interval = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
    coordinator.update_interval = timedelta(seconds=interval)


class ElevenLabsUsageCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator to fetch ElevenLabs usage data."""

    config_entry: ElevenLabsUsageConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ElevenLabsUsageConfigEntry) -> None:
        """Initialize the coordinator."""
        interval = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
            config_entry=entry,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch usage data from ElevenLabs API."""
        api_key = self.config_entry.data[CONF_API_KEY]
        headers = {"xi-api-key": api_key}
        session = aiohttp_client.async_get_clientsession(self.hass)

        try:
            async with session.get(
                USER_API_URL,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 401:
                    raise ConfigEntryAuthFailed("ElevenLabs API key is invalid or revoked")
                resp.raise_for_status()
                user_data = await resp.json()

            now = dt_util.now()
            today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            week_start = today_start - timedelta(days=today_start.weekday())
            month_start = today_start.replace(day=1)
            query_start = min(week_start, month_start)

            analytics_raw = await self._fetch_analytics(
                session, headers, query_start, now, interval_seconds=3600
            )

        except ConfigEntryAuthFailed:
            raise
        except aiohttp.ClientError as err:
            raise UpdateFailed(f"Error fetching ElevenLabs data: {err}") from err

        return _build_data(
            user_data,
            analytics_raw,
            today_start=today_start,
            week_start=week_start,
            month_start=month_start,
        )

    async def _fetch_analytics(
        self,
        session: aiohttp.ClientSession,
        headers: dict[str, str],
        start: datetime,
        end: datetime,
        interval_seconds: int = 3600,
    ) -> dict[str, Any]:
        """POST to analytics endpoint for a specific time window."""
        payload = {
            "start_time": int(start.timestamp() * 1000),
            "end_time": int(end.timestamp() * 1000),
            "interval_seconds": interval_seconds,
        }
        async with session.post(
            ANALYTICS_API_URL,
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status == 401:
                raise ConfigEntryAuthFailed("ElevenLabs API key is invalid or revoked")
            resp.raise_for_status()
            return await resp.json()


def _parse_row_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or epoch timestamp (ms or s) into a UTC datetime."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 1e11:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=UTC)
    if isinstance(value, str) and value:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None


def _build_data(
    user_data: dict[str, Any],
    analytics_raw: dict[str, Any],
    *,
    today_start: datetime | None = None,
    week_start: datetime | None = None,
    month_start: datetime | None = None,
) -> dict[str, Any]:
    """Build the flat sensor data dict from /v1/user and a single analytics response."""
    data: dict[str, Any] = {}
    subscription = user_data.get("subscription") or {}

    tier = subscription.get("tier")
    if tier is not None:
        data["subscription_tier"] = tier

    if today_start is not None and week_start is not None and month_start is not None:
        windowed = _aggregate_analytics_windows(
            analytics_raw,
            today_start=today_start,
            week_start=week_start,
            month_start=month_start,
        )
        data["credits_used_today"], data["calls_today"] = windowed["today"]
        data["credits_used_week"], data["calls_week"] = windowed["week"]
        data["credits_used_month"], _ = windowed["month"]
    else:
        credits_total, calls_total = _parse_analytics(analytics_raw)
        data["credits_used_today"] = credits_total
        data["calls_today"] = calls_total
        data["credits_used_week"] = credits_total
        data["calls_week"] = calls_total
        data["credits_used_month"] = credits_total

    char_limit = subscription.get("character_limit")
    char_count = subscription.get("character_count")
    if char_limit is not None:
        data["character_limit"] = char_limit
    if char_count is not None:
        data["characters_used"] = char_count
    if char_limit is not None and char_count is not None:
        data["characters_remaining"] = char_limit - char_count
        if char_limit > 0:
            data["usage_percent"] = round((char_count / char_limit) * 100, 1)

    next_reset_unix = subscription.get("next_character_count_reset_unix")
    if isinstance(next_reset_unix, (int, float)) and not isinstance(next_reset_unix, bool):
        data["next_reset"] = datetime.fromtimestamp(float(next_reset_unix), tz=UTC)

    return data


def _find_analytics_columns(
    raw: dict[str, Any],
) -> tuple[int | None, int | None, int | None]:
    """Locate (timestamp_idx, credits_idx, calls_idx) in an analytics response."""
    columns = raw.get("columns", [])
    column_units = raw.get("column_units", [])

    ts_idx = next(
        (i for i, col in enumerate(columns) if "time" in col.lower() or col.lower() == "date"),
        None,
    )
    credits_idx = next(
        (i for i, unit in enumerate(column_units) if unit == "credits"),
        None,
    )
    calls_idx = next(
        (
            i
            for i, col in enumerate(columns)
            if "count" in col.lower() or "request" in col.lower()
        ),
        None,
    )
    return ts_idx, credits_idx, calls_idx


def _sum_rows(
    rows: list[list[Any]],
    credits_idx: int | None,
    calls_idx: int | None,
) -> tuple[float | None, int | None]:
    """Sum credits and call counts across a list of analytics rows."""
    credits_total: float | None = None
    if credits_idx is not None:
        total = sum(
            row[credits_idx]
            for row in rows
            if credits_idx < len(row) and isinstance(row[credits_idx], (int, float))
        )
        credits_total = round(float(total), 6)

    calls_total: int | None = None
    if calls_idx is not None:
        calls_total = int(
            sum(
                row[calls_idx]
                for row in rows
                if calls_idx < len(row) and isinstance(row[calls_idx], (int, float))
            )
        )

    return credits_total, calls_total


def _aggregate_analytics_windows(
    raw: dict[str, Any],
    *,
    today_start: datetime,
    week_start: datetime,
    month_start: datetime,
) -> dict[str, tuple[float | None, int | None]]:
    """Aggregate a single analytics response into local today/week/month buckets."""
    columns = raw.get("columns", [])
    rows = raw.get("rows", [])

    if not columns:
        return {"today": (None, None), "week": (None, None), "month": (None, None)}

    ts_idx, credits_idx, calls_idx = _find_analytics_columns(raw)
    if credits_idx is None:
        _LOGGER.warning(
            "Analytics response has no 'credits' unit column — credits sensors unavailable. "
            "Columns: %s, Units: %s",
            columns,
            raw.get("column_units", []),
        )
    if calls_idx is None:
        _LOGGER.warning(
            "Analytics response has no count/request column — call count sensors unavailable. "
            "Columns: %s",
            columns,
        )

    today_utc = today_start.astimezone(UTC)
    week_utc = week_start.astimezone(UTC)
    month_utc = month_start.astimezone(UTC)

    today_rows: list[list[Any]] = []
    week_rows: list[list[Any]] = []
    month_rows: list[list[Any]] = []

    for row in rows:
        row_ts = _parse_row_timestamp(row[ts_idx]) if ts_idx is not None and ts_idx < len(row) else None
        if row_ts is None:
            continue
        if row_ts >= today_utc:
            today_rows.append(row)
        if row_ts >= week_utc:
            week_rows.append(row)
        if row_ts >= month_utc:
            month_rows.append(row)

    return {
        "today": _sum_rows(today_rows, credits_idx, calls_idx),
        "week": _sum_rows(week_rows, credits_idx, calls_idx),
        "month": _sum_rows(month_rows, credits_idx, calls_idx),
    }


def _parse_analytics(raw: dict[str, Any]) -> tuple[float | None, int | None]:
    """Parse analytics tabular response into (credits_total, calls_total).

    Returns (0.0, 0) when columns are valid but rows are empty (zero usage).
    Returns (None, None) when columns are missing/empty.
    """
    columns = raw.get("columns", [])
    rows = raw.get("rows", [])

    if not columns:
        return None, None

    _, credits_idx, calls_idx = _find_analytics_columns(raw)

    if credits_idx is None:
        _LOGGER.warning(
            "Analytics response has no 'credits' unit column — credits sensors unavailable. "
            "Columns: %s, Units: %s",
            columns,
            raw.get("column_units", []),
        )
    if calls_idx is None:
        _LOGGER.warning(
            "Analytics response has no count/request column — call count sensors unavailable. "
            "Columns: %s",
            columns,
        )

    return _sum_rows(rows, credits_idx, calls_idx)
