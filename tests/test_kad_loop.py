"""Ротация этапов КАД сохраняет общий лимит и обслуживает очередь PDF."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

from harvester.http import DailyCapReached

spec = importlib.util.spec_from_file_location(
    "kad_loop", Path(__file__).resolve().parents[1] / "scripts" / "kad_loop.py"
)
kad_loop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kad_loop)


def test_cycle_runs_independent_stages_with_shared_pause(monkeypatch):
    calls = []
    sleeps = []
    settings = SimpleNamespace(cooldown_seconds=1800)
    monkeypatch.setattr(kad_loop.kad, "sweep", lambda **kw: calls.append(kw))
    monkeypatch.setattr(kad_loop, "cooldown_left", lambda host: 0)
    monkeypatch.setattr(kad_loop.time, "sleep", sleeps.append)
    kad_loop.run_cycle(settings)

    assert [call["only"] for call in calls] == ["texts", "search", "docs"]
    assert [call["max_hours"] for call in calls] == [2.5, 1, 2.5]
    assert all(call["settings"] is settings for call in calls)
    assert sleeps == [6, 6, 3 * 3600]


def test_failure_and_daily_cap_do_not_starve_following_stage(monkeypatch):
    stages = []
    sleeps = []

    def sweep(**kw):
        stages.append(kw["only"])
        if kw["only"] == "texts":
            raise DailyCapReached("лимит")
        if kw["only"] == "search":
            raise RuntimeError("ошибка")

    monkeypatch.setattr(kad_loop.kad, "sweep", sweep)
    monkeypatch.setattr(kad_loop, "cooldown_left", lambda host: 2000)
    monkeypatch.setattr(kad_loop, "seconds_until_tomorrow", lambda: 4000)
    monkeypatch.setattr(kad_loop.time, "sleep", sleeps.append)
    kad_loop.run_cycle(SimpleNamespace(cooldown_seconds=3000))

    assert stages == ["texts", "search", "docs"]
    assert sleeps == [4000, 3000, 3 * 3600]


def test_stop_propagates_through_stage(monkeypatch):
    def sweep(**kw):
        kad_loop._stop(None, None)

    monkeypatch.setattr(kad_loop.kad, "sweep", sweep)
    import pytest

    with pytest.raises(SystemExit):
        kad_loop.run_cycle(SimpleNamespace(cooldown_seconds=1800))


def test_card_failure_closes_session_and_next_cycle_downloads_texts(monkeypatch, tmp_path):
    from harvester.config import Settings
    from harvester.http import CourtOnCooldown

    events = []
    sleeps = []

    def session(settings):
        return SimpleNamespace(close=lambda: events.append("closed"))

    def docs(*args, **kwargs):
        events.append("docs")
        raise CourtOnCooldown("тайм-аут карточки")

    kad = kad_loop.kad
    monkeypatch.setattr(kad, "KadSession", session)
    monkeypatch.setattr(kad, "fetch_texts", lambda *a, **kw: events.append("texts"))
    monkeypatch.setattr(kad, "sweep_search", lambda *a, **kw: events.append("search"))
    monkeypatch.setattr(kad, "fetch_docs", docs)
    monkeypatch.setattr(kad_loop.time, "sleep", sleeps.append)
    monkeypatch.setattr(kad_loop, "cooldown_left", lambda host: 0)
    settings = Settings(database_url="sqlite://", raw_root=tmp_path, cooldown_seconds=14400)
    kad_loop.run_cycle(settings)
    kad_loop.run_cycle(settings)

    assert events == ["texts", "closed", "search", "closed", "docs", "closed"] * 2
    assert sleeps == [6, 6, 14400] * 2
