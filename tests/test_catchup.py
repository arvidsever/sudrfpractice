"""Инкрементальный добег."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from harvester import catchup as catchup_module
from harvester.catchup import DEFAULT_LOOKBACK_DAYS, catchup
from harvester.http import CourtOnCooldown
from harvester.urls import DateAxis


@pytest.fixture
def calls(monkeypatch):
    seen = []

    class _Run:
        status, cases, acts, run_id, note = "complete", 7, 7, 1, None

    def fake(court, cartoteka, axis, start, end, **kwargs):
        seen.append((court.domain, cartoteka.id, axis, start, end))
        return _Run()

    monkeypatch.setattr(catchup_module, "harvest_listing", fake)
    return seen


def test_window_reaches_back_with_a_margin(calls) -> None:
    """Портал публикует и задним числом. Окно строго «за вчера» такие акты
    потеряло бы молча, поэтому запас назад — не перестраховка."""
    catchup(
        days=DEFAULT_LOOKBACK_DAYS,
        today=date(2026, 8, 19),
        only_courts=["5kas.sudrf.ru"],
        bulk=False,
    )

    starts = {start for *_, start, _ in calls}
    ends = {end for *_, end in calls}
    assert starts == {date(2026, 8, 16)}
    assert ends == {date(2026, 8, 19)}


def test_publication_axis_only(calls) -> None:
    """Акт публикуется много позже рассмотрения, поэтому ось поступления
    пришлось бы перечитывать целиком ради дозревших текстов."""
    catchup(days=1, today=date(2026, 8, 19), only_courts=["5kas.sudrf.ru"], bulk=False)
    assert {axis for _, _, axis, _, _ in calls} == {DateAxis.PUBLICATION}


def test_every_cartoteka_of_the_court(calls) -> None:
    catchup(days=1, today=date(2026, 8, 19), only_courts=["5kas.sudrf.ru"], bulk=False)
    assert {cartoteka for _, cartoteka, *_ in calls} == {"g3", "u3", "p3", "adm3"}


def test_paused_court_is_left_alone(monkeypatch) -> None:
    """Суд на паузе пропускается целиком: завтрашний добег с запасом назад
    поймает то же окно."""

    def refuse(court, cartoteka, axis, start, end, **kwargs):
        raise CourtOnCooldown(f"{court.domain}: пауза")

    monkeypatch.setattr(catchup_module, "harvest_listing", refuse)
    result = catchup(
        days=1, today=date(2026, 8, 19), only_courts=["5kas.sudrf.ru", "9kas.sudrf.ru"], bulk=False
    )

    # По одному пропуску на суд, а не по одному на картотеку.
    assert result.skipped == 2
    assert result.windows == 0


def test_one_broken_cartoteka_does_not_stop_the_rest(monkeypatch) -> None:
    calls = []

    class _Run:
        status, cases, acts, run_id, note = "complete", 3, 3, 1, None

    def sometimes(court, cartoteka, axis, start, end, **kwargs):
        calls.append(cartoteka.id)
        if cartoteka.id == "u3":
            raise RuntimeError("вёрстка поменялась")
        return _Run()

    monkeypatch.setattr(catchup_module, "harvest_listing", sometimes)
    result = catchup(days=1, today=date(2026, 8, 19), only_courts=["5kas.sudrf.ru"], bulk=False)

    assert len(calls) == 4
    assert result.failed == 1
    assert result.windows == 3
    assert any("u3" in problem for problem in result.problems)


def test_resume_extends_only_overdue_windows_and_skips_completed_today(monkeypatch, calls) -> None:
    monkeypatch.setattr(
        catchup_module,
        "publication_progress",
        lambda settings, end, days: {
            ("5kas.sudrf.ru", "g3"): date(2026, 8, 1),
            ("5kas.sudrf.ru", "u3"): date(2026, 8, 19),
            ("5kas.sudrf.ru", "p3"): date(2026, 8, 18),
        },
    )
    catchup(days=7, today=date(2026, 8, 19), only_courts=["5kas.sudrf.ru"], resume=True)
    starts = {cartoteka: start for _, cartoteka, _, start, _ in calls}
    assert starts == {
        "g3": date(2026, 8, 1),
        "p3": date(2026, 8, 12),
        "adm3": date(2026, 8, 12),
    }


def test_throttled_result_stops_remaining_cartoteki_of_court(monkeypatch) -> None:
    seen = []

    def throttled(court, cartoteka, axis, start, end, **kwargs):
        seen.append((court.domain, cartoteka.id))
        return SimpleNamespace(status="throttled", cases=0, acts=0)

    monkeypatch.setattr(catchup_module, "harvest_listing", throttled)
    result = catchup(days=1, today=date(2026, 8, 19), only_courts=["5kas.sudrf.ru"])
    assert len(seen) == 1
    assert result.windows == 1
    assert result.skipped == 1
    assert result.problems == [f"{seen[0][0]}/{seen[0][1]}: throttled"]


def test_progress_queries_only_long_recent_complete_publication_windows(monkeypatch) -> None:
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    connection.execute.return_value = [("a.sudrf.ru", "g3", date(2026, 8, 18))]
    monkeypatch.setattr(catchup_module, "create_engine", lambda _: engine)
    result = catchup_module.publication_progress(
        SimpleNamespace(database_url="unused"), date(2026, 8, 19), 7
    )
    assert result == {("a.sudrf.ru", "g3"): date(2026, 8, 18)}
    query = connection.execute.call_args.args[0]
    compiled = query.compile()
    assert set(compiled.params.values()) == {
        "publication",
        "complete",
        date(2026, 7, 19),
        date(2026, 8, 19),
        7,
    }
    assert "harvest_run.window_to - harvest_run.window_from" in str(compiled)
    engine.dispose.assert_called_once()


def test_repair_uses_complete_ranges_and_prioritises_fresh_publications(db_settings, calls):
    from sqlalchemy import create_engine

    from harvester.db.schema import harvest_run

    domain = "5kas.sudrf.ru"
    engine = create_engine(db_settings.database_url)
    with engine.begin() as conn:
        for key, start, end, status in (
            ("u3", 1, 21, "complete"),
            ("u3", 22, 22, "empty"),
            ("u3", 20, 25, "short"),
            ("u3", 23, 30, "complete"),
            ("u3", 24, 30, "complete"),
            ("g3", 1, 14, "complete"),
            ("g3", 28, 30, "complete"),
            ("p3", 1, 22, "complete"),
            ("p3", 20, 30, "complete"),
        ):
            conn.execute(
                harvest_run.insert().values(
                    court_domain=domain,
                    cartoteka_id=key,
                    axis="publication",
                    window_from=date(2026, 9, start),
                    window_to=date(2026, 9, end),
                    status=status,
                )
            )
    engine.dispose()
    catchup(
        settings=db_settings,
        today=date(2026, 9, 30),
        only_courts=[domain],
        days=7,
        repair_since=date(2026, 9, 1),
    )
    assert [(key, start.day, end.day) for _, key, _, start, end in calls] == [
        ("g3", 14, 30),
        ("adm3", 23, 30),
        ("u3", 16, 23),
    ]
