from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

from scripts import subject_index
from sqlalchemy import create_engine, select

from harvester.config import settings
from harvester.db.schema import harvest_task
from harvester.plan import fill_queue


def test_gap_and_recent_window_are_queued_once(db_settings, monkeypatch):
    monkeypatch.setattr(settings, "harvest_levels", ("subject",))
    domain = next(c.domain for c in subject_index.harvested_courts() if not c.has_captcha)
    domains = [domain]
    fill_queue(
        settings=db_settings, only_courts=domains, start=date(2026, 10, 1), end=date(2026, 10, 16)
    )
    end = date(2026, 12, 25)
    assert subject_index.plan_updates(db_settings, domains, end) == 4 * 8
    assert subject_index.plan_updates(db_settings, domains, end) == 0
    assert subject_index.plan_updates(db_settings, domains, date(2026, 12, 26)) == 8
    engine = create_engine(db_settings.database_url)
    t = harvest_task.c
    with engine.connect() as conn:
        rows = conn.execute(
            select(t.window_from, t.window_to)
            .where(t.cartoteka_id == "g2s")
            .order_by(t.window_from)
        ).all()
    engine.dispose()
    assert rows == [
        (date(2026, 10, 1), date(2026, 10, 16)),
        (date(2026, 10, 16), date(2026, 10, 31)),
        (date(2026, 11, 1), date(2026, 11, 30)),
        (date(2026, 12, 1), date(2026, 12, 22)),
        (date(2026, 12, 23), date(2026, 12, 25)),
        (date(2026, 12, 24), date(2026, 12, 26)),
    ]


def test_index_uses_shared_lock_and_only_eligible_subjects(monkeypatch):
    monkeypatch.setattr(settings, "harvest_levels", ("subject", "appeal"))
    monkeypatch.setattr(subject_index, "Settings", lambda: settings)
    monkeypatch.setattr(subject_index.time, "sleep", Mock())
    lock, plan, run = Mock(), Mock(return_value=10), Mock()
    monkeypatch.setattr(subject_index, "claim_harvest_lock", lock)
    monkeypatch.setattr(subject_index, "plan_updates", plan)
    monkeypatch.setattr(subject_index, "run_queue", run)
    monkeypatch.setattr(
        subject_index.shutil, "disk_usage", lambda _: SimpleNamespace(free=subject_index.MIN_FREE)
    )
    assert subject_index.main() == 0
    lock.assert_called_once_with(settings, wait=True)
    domains = plan.call_args.args[1]
    assert "oblsud.mo.sudrf.ru" in domains
    assert "vs.hak.sudrf.ru" not in domains
    assert set(domains) == {
        c.domain for c in subject_index.harvested_courts() if subject_index.subject_enabled(c)
    }
    run.assert_called_once_with(
        settings=settings,
        only_courts=domains,
        max_hours=1.25,
        limit_per_court=8,
        defer_unavailable=True,
    )
    plan.return_value = 0
    assert subject_index.main() == 0
    assert run.call_args.kwargs["limit_per_court"] == 16
    monkeypatch.setattr(subject_index.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    assert subject_index.main() == 0
    assert plan.call_count == run.call_count == 2


def test_new_court_does_not_repeat_other_courts_archive(db_settings, monkeypatch):
    monkeypatch.setattr(settings, "harvest_levels", ("subject",))
    first, late, new = [c.domain for c in subject_index.harvested_courts()][:3]
    end = date(2026, 12, 25)
    assert subject_index.plan_updates(db_settings, [first], end) == 8
    assert subject_index.plan_updates(db_settings, [late], date(2026, 10, 16)) == 8
    assert subject_index.plan_updates(db_settings, [first, late, new], end) == 4 * 8 + 8
    assert subject_index.plan_updates(db_settings, [first, late, new], end) == 0


def test_amur_plans_only_publications(db_settings, monkeypatch):
    from harvester.directories import AMUR

    monkeypatch.setattr(settings, "harvest_levels", ("subject",))
    end = date(2026, 12, 28)
    assert subject_index.plan_updates(db_settings, [AMUR], end) == 8
    assert subject_index.plan_updates(db_settings, [AMUR], end) == 0
    engine = create_engine(db_settings.database_url)
    t = harvest_task.c
    with engine.connect() as conn:
        rows = conn.execute(select(t.cartoteka_id, t.axis).where(t.court_domain == AMUR)).all()
    engine.dispose()
    assert ("g1s", "publication") in rows
    assert {axis for _, axis in rows} == {"publication"}
