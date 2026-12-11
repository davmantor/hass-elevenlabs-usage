"""Tests for the ElevenLabs analytics parser and data builder."""

from datetime import datetime, timedelta, timezone, UTC
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Import only the pure functions — avoids needing a running HA instance.
from custom_components.hass_elevenlabs_usage import (  # noqa: E402
    _aggregate_analytics_windows,
    _build_data,
    _parse_analytics,
)


def test_parse_credits_and_calls():
    raw = {
        "columns": ["timestamp", "credits", "request_count"],
        "column_types": ["DateTime", "Float", "Int"],
        "column_units": ["ms", "credits", None],
        "rows": [
            [1748908800000, 0.5, 3],
            [1748995200000, 0.25, 2],
        ],
    }
    credits, calls = _parse_analytics(raw)
    assert credits == 0.75
    assert calls == 5


def test_parse_empty_rows_returns_zero_when_columns_present():
    raw = {
        "columns": ["timestamp", "credits", "request_count"],
        "column_types": ["DateTime", "Float", "Int"],
        "column_units": ["ms", "credits", None],
        "rows": [],
    }
    credits, calls = _parse_analytics(raw)
    assert credits == 0.0
    assert calls == 0


def test_parse_empty_columns_returns_none():
    raw = {"columns": [], "column_units": [], "rows": []}
    credits, calls = _parse_analytics(raw)
    assert credits is None
    assert calls is None


def test_parse_missing_credits_column():
    raw = {
        "columns": ["timestamp", "request_count"],
        "column_types": ["DateTime", "Int"],
        "column_units": ["ms", None],
        "rows": [[1748908800000, 5]],
    }
    credits, calls = _parse_analytics(raw)
    assert credits is None
    assert calls == 5


def test_parse_missing_calls_column():
    raw = {
        "columns": ["timestamp", "credits"],
        "column_types": ["DateTime", "Float"],
        "column_units": ["ms", "credits"],
        "rows": [[1748908800000, 1.5]],
    }
    credits, calls = _parse_analytics(raw)
    assert credits == 1.5
    assert calls is None


def test_parse_single_row():
    raw = {
        "columns": ["timestamp", "credits", "request_count"],
        "column_units": ["ms", "credits", None],
        "rows": [[1748908800000, 0.123456, 1]],
    }
    credits, calls = _parse_analytics(raw)
    assert credits == 0.123456
    assert calls == 1


def test_aggregate_windows_uses_local_timezone_boundaries():
    pst = timezone(timedelta(hours=-8))
    # Friday Dec 11, 2026 in PST
    today_start = datetime(2026, 12, 11, 0, 0, tzinfo=pst)  # 2026-12-11T08:00:00Z
    week_start = datetime(2026, 12, 7, 0, 0, tzinfo=pst)  # Monday Dec 7 PST
    month_start = datetime(2026, 12, 1, 0, 0, tzinfo=pst)  # Dec 1 PST

    raw = {
        "columns": ["timestamp", "total_usage", "total_minutes", "total_cost", "usage_count"],
        "column_units": [None, "credits", "min", "usd", None],
        "rows": [
            ["2026-12-06T02:00:00Z", 7, 0.06, 0.002, 3],  # Dec 5 6 PM PST -> month only
            ["2026-12-09T03:00:00Z", 13, 0.12, 0.004, 2],  # Dec 8 7 PM PST -> week + month
            ["2026-12-11T00:00:00Z", 17, 0.18, 0.006, 2],  # Dec 10 4 PM PST -> week + month (NOT today!)
            ["2026-12-11T09:00:00Z", 3, 0.03, 0.001, 1],  # Dec 11 1 AM PST -> today + week + month
        ],
    }

    windowed = _aggregate_analytics_windows(
        raw, today_start=today_start, week_start=week_start, month_start=month_start
    )
    assert windowed["today"] == (3.0, 1)
    assert windowed["week"] == (33.0, 5)
    assert windowed["month"] == (40.0, 8)


def test_build_data_maps_all_fields():
    pst = timezone(timedelta(hours=-8))
    today_start = datetime(2026, 12, 11, 0, 0, tzinfo=pst)
    week_start = datetime(2026, 12, 7, 0, 0, tzinfo=pst)
    month_start = datetime(2026, 12, 1, 0, 0, tzinfo=pst)

    user_data = {
        "subscription": {
            "tier": "payg",
            "character_count": 45,
            "character_limit": 37472,
            "next_character_count_reset_unix": 1799041621,
        }
    }
    raw = {
        "columns": ["timestamp", "total_usage", "usage_count"],
        "column_units": [None, "credits", None],
        "rows": [
            ["2026-12-06T02:00:00Z", 7, 3],
            ["2026-12-09T03:00:00Z", 13, 2],
            ["2026-12-11T09:00:00Z", 3, 1],
        ],
    }

    data = _build_data(
        user_data,
        raw,
        today_start=today_start,
        week_start=week_start,
        month_start=month_start,
    )
    assert data["subscription_tier"] == "payg"
    assert data["credits_used_today"] == 3.0
    assert data["calls_today"] == 1
    assert data["credits_used_week"] == 16.0
    assert data["calls_week"] == 3
    assert data["credits_used_month"] == 23.0
    assert data["characters_used"] == 45
    assert data["character_limit"] == 37472
    assert data["characters_remaining"] == 37427
    assert data["usage_percent"] == 0.1
    assert data["next_reset"] == datetime.fromtimestamp(1799041621, tz=UTC)


def test_build_data_handles_missing_tier_and_empty_analytics():
    subscription = {}
    empty = {"columns": [], "column_units": [], "rows": []}
    data = _build_data(subscription, empty)
    assert "subscription_tier" not in data
    assert data["credits_used_today"] is None
    assert data["calls_today"] is None
