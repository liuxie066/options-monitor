"""Seed historical PM metadata without invoking any retired production writer."""
import json
import sqlite3

REFRESH_COLUMNS = (
    "portfolio_refresh_intent_json", "portfolio_refresh_attempted_at_ms",
    "portfolio_refresh_handoff_request_id", "portfolio_refresh_accepted_at_ms",
)


def seed_legacy_refresh(path, *, inbox_id, intent, attempted=None, handoff=None, accepted=None):
    raw = intent if isinstance(intent, str) or intent is None else json.dumps(intent)
    with sqlite3.connect(path) as conn:
        conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
        conn.execute("UPDATE trade_inbox SET " + ",".join(f"{column}=?" for column in REFRESH_COLUMNS)
                     + " WHERE inbox_id=?", (raw, attempted, handoff, accepted, inbox_id))
    return (raw, attempted, handoff, accepted)


def refresh_rows(path):
    with sqlite3.connect(path) as conn:
        return {
            row[0]: row[1:] for row in conn.execute("SELECT inbox_id," + ",".join(REFRESH_COLUMNS) + " FROM trade_inbox")
        }

import pytest


@pytest.fixture
def no_pm_refresh(monkeypatch):
    """Any accidental PM client resolution or real HTTP call fails this trade test."""
    import urllib.request
    from src.application import portfolio_management
    calls = []
    def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        pytest.fail("PM access is retired from trade intake")
    monkeypatch.setattr(portfolio_management, "resolve_portfolio_management_client", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    yield calls
    assert calls == []
