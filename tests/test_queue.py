"""Очередь заданий: захват, отметка, возврат после обрыва.

Главное свойство — возобновляемость. Прогон прерывают: Ctrl+C, обрыв связи,
перезагрузка. После любого из них следующий запуск обязан продолжить с того
же окна, не начав сначала и не потеряв окно молча.
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import create_engine, select

from harvester import queue as task_queue
from harvester.db.schema import harvest_task
from harvester.plan import fill_queue

WINDOW = (date(2026, 1, 1), date(2026, 3, 31))


def _engine(db_settings):
    return create_engine(db_settings.database_url)


def _seed(db_settings, courts=("5kas.sudrf.ru",), cartoteki=("g3",)):
    fill_queue(
        settings=db_settings,
        start=WINDOW[0],
        end=WINDOW[1],
        only_courts=list(courts),
        only_cartoteki=list(cartoteki),
    )
    return _engine(db_settings)


def test_claim_marks_running_and_counts_attempts(db_settings) -> None:
    """`running` ставится СРАЗУ, а не после успеха: прерванный прогон
    обязан оставить видимый след, а не исчезнуть."""
    engine = _seed(db_settings)
    task = task_queue.claim(engine)

    assert task is not None
    assert task.attempts == 1

    with engine.connect() as connection:
        status = connection.execute(
            select(harvest_task.c.status).where(harvest_task.c.id == task.id)
        ).scalar_one()
    engine.dispose()
    assert status == "running"


def test_two_claims_never_collide(db_settings) -> None:
    """Два процесса могут работать одновременно — одно окно дважды
    не достанется."""
    engine = _seed(db_settings)
    first, second = task_queue.claim(engine), task_queue.claim(engine)
    engine.dispose()

    assert first is not None and second is not None
    assert first.id != second.id


def test_newest_windows_go_first(db_settings) -> None:
    """Свежая практика нужнее старой, поэтому очередь идёт от новых окон."""
    engine = _seed(db_settings)
    task = task_queue.claim(engine)
    engine.dispose()
    assert task.window_from == date(2026, 3, 1)


def test_interrupted_run_returns_to_the_queue(db_settings) -> None:
    """`running` живёт только пока живёт прогон. Без уборки очередь
    медленно опустела бы в никуда."""
    engine = _seed(db_settings)
    task_queue.claim(engine)
    task_queue.claim(engine)

    released = task_queue.release_stale(engine)
    assert released == 2

    with engine.connect() as connection:
        statuses = set(connection.execute(select(harvest_task.c.status)).scalars())
    engine.dispose()
    assert statuses == {"pending"}


def test_hopeless_window_stops_being_taken(db_settings) -> None:
    """Окно, падающее раз за разом, не должно крутиться в очереди вечно."""
    engine = _seed(db_settings, cartoteki=("g3",))
    for _ in range(task_queue.MAX_ATTEMPTS):
        task = task_queue.claim(engine, courts=["5kas.sudrf.ru"])
        task_queue.complete(engine, task, status="failed", error="проверка")

    # Взять можно только два оставшихся окна, а не это.
    seen = set()
    while (task := task_queue.claim(engine, courts=["5kas.sudrf.ru"])) is not None:
        seen.add(task.window_from)
    engine.dispose()
    assert date(2026, 3, 1) not in seen


def test_done_window_is_not_taken_again(db_settings) -> None:
    engine = _seed(db_settings)
    task = task_queue.claim(engine)
    task_queue.complete(engine, task, status="done", cases_found=42)

    remaining = []
    while (nxt := task_queue.claim(engine)) is not None:
        remaining.append(nxt.id)
    engine.dispose()
    assert task.id not in remaining


def test_end_of_night_returns_the_window_untouched(db_settings, monkeypatch) -> None:
    """Ночное окно кончилось — это не сбой окна.

    Без отдельной обработки прогон на рассвете сжёг бы попытки у десятков
    окон подряд, и часть из них выбыла бы из очереди навсегда.
    """
    from sqlalchemy import create_engine, select

    from harvester import run as run_module
    from harvester.db.schema import harvest_task
    from harvester.http import OutsideCollectionWindow

    fill_queue(
        settings=db_settings,
        start=WINDOW[0],
        end=WINDOW[1],
        only_courts=["5kas.sudrf.ru"],
        only_cartoteki=["g3"],
    )

    def dawn(*args, **kwargs):
        raise OutsideCollectionWindow("массовый обход разрешён только с 1:00 до 7:00")

    monkeypatch.setattr(run_module, "harvest_listing", dawn)
    run_module.run_queue(settings=db_settings, only_courts=["5kas.sudrf.ru"])

    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        rows = list(connection.execute(select(harvest_task.c.status, harvest_task.c.attempts)))
    engine.dispose()

    assert {row.status for row in rows} == {"pending"}, "окно должно вернуться в очередь"
    assert {row.attempts for row in rows} == {0}, (
        "нетронутым — значит и попытка возвращается: её списал `claim` "
        "до первого запроса, а запроса не было"
    )


def test_court_on_cooldown_does_not_spend_an_attempt(db_settings, monkeypatch) -> None:
    """Суд попросил отступить — окно тут ни при чём.

    `claim` списывает попытку до первого запроса. Если её не вернуть,
    несколько придержаний подряд выведут окно из очереди насовсем,
    и оно не попадёт ни в один счётчик неудач.
    """
    from sqlalchemy import create_engine, select

    from harvester import run as run_module
    from harvester.db.schema import harvest_task
    from harvester.http import CourtOnCooldown

    fill_queue(
        settings=db_settings,
        start=WINDOW[0],
        end=WINDOW[1],
        only_courts=["5kas.sudrf.ru"],
        only_cartoteki=["g3"],
    )

    def asked_to_back_off(*args, **kwargs):
        raise CourtOnCooldown("суд на паузе до 03:20")

    monkeypatch.setattr(run_module, "harvest_listing", asked_to_back_off)
    run_module.run_queue(settings=db_settings, only_courts=["5kas.sudrf.ru"])

    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        rows = list(connection.execute(select(harvest_task.c.status, harvest_task.c.attempts)))
    engine.dispose()

    spent = [row for row in rows if row.attempts > 0]
    assert not spent, "придержание не тратит попытку"
    assert "throttled" in {row.status for row in rows}


def test_thread_waits_out_the_pause_instead_of_leaving() -> None:
    """Суд на паузе — причина подождать, а не разойтись по домам.

    Пока прогон был ночным, уход был безобиден: процесс всё равно умирал
    к утру. Круглосуточный процесс живёт сутками, и 20.08.2026 из этого
    вышло, что к семи утра из десяти судов работал один, а у девяти
    оставалось по шестьсот несобранных окон.
    """
    import threading
    import time

    from harvester.http import _COOLDOWNS, wait_out_cooldown

    domain = "5kas.sudrf.ru"
    stop = threading.Event()
    _COOLDOWNS[domain] = time.monotonic() + 0.3
    try:
        started = time.monotonic()
        assert wait_out_cooldown(domain, stop) is True, "дождавшись паузы, поток работает дальше"
        assert time.monotonic() - started >= 0.3, "вернулся раньше, чем кончилась пауза"
    finally:
        _COOLDOWNS.pop(domain, None)


def test_waiting_thread_still_obeys_the_stop_signal() -> None:
    """Ожидание не должно пережить остановку прогона."""
    import threading
    import time

    from harvester.http import _COOLDOWNS, wait_out_cooldown

    domain = "9kas.sudrf.ru"
    stop = threading.Event()
    stop.set()
    _COOLDOWNS[domain] = time.monotonic() + 3600
    try:
        assert wait_out_cooldown(domain, stop) is False
    finally:
        _COOLDOWNS.pop(domain, None)


def test_interrupted_run_keeps_the_attempt(db_settings) -> None:
    """Перезапуск прогона не должен списывать попытку у окон в работе:
    иначе три перезапуска выводят их из очереди навсегда."""
    engine = _seed(db_settings)
    task_queue.claim(engine)
    task_queue.release_stale(engine)

    with engine.connect() as connection:
        attempts = set(connection.execute(select(harvest_task.c.attempts)).scalars())
    engine.dispose()
    assert attempts == {0}


def test_database_refusal_does_not_spend_the_attempt(monkeypatch, db_settings) -> None:
    """16.10.2026: отказ базы в подключении списал все попытки у 5 700 окон."""
    import threading

    from sqlalchemy.exc import OperationalError

    from harvester import run as run_module

    engine = _seed(db_settings)
    stop = threading.Event()

    def refuse(*args, **kwargs):
        stop.set()
        raise OperationalError("SELECT 1", {}, Exception("remaining connection slots"))

    monkeypatch.setattr(run_module, "harvest_listing", refuse)
    run_module._work_one_court(
        engine, "5kas.sudrf.ru", run_module.RunTotals(), db_settings, True, None, stop
    )

    with engine.connect() as connection:
        rows = set(connection.execute(select(harvest_task.c.status, harvest_task.c.attempts)))
    engine.dispose()
    assert rows == {("pending", 0)}


@pytest.mark.parametrize(
    ("code", "pages", "status", "defer", "expected"),
    [
        (200, 0, "failed", True, 2),
        (403, 1, "failed", True, 1),
        (403, 0, "failed", True, 1),
        (403, 0, "failed", False, 3),
        (200, 1, "failed", True, 3),
        (200, 0, "throttled", True, 1),
        (200, 0, "throttled", False, 1),
        (200, 0, "failed", False, 3),
    ],
)
def test_queue_defers_unavailable_subject(monkeypatch, code, pages, status, defer, expected):
    import threading
    from types import SimpleNamespace
    from unittest.mock import Mock

    from harvester import run as runner
    from harvester.guards import Verdict
    from harvester.harvest import HarvestResult

    task = SimpleNamespace(
        court_domain="test",
        cartoteka_id="g",
        axis="publication",
        window_from=date(2026, 1, 1),
        window_to=date(2026, 1, 2),
    )
    result = HarvestResult(
        1,
        None,
        0,
        0,
        pages,
        status,
        failure_http_status=code,
        failure_verdict=Verdict.THROTTLED if status == "throttled" else Verdict.UNKNOWN,
    )
    claim, complete = Mock(return_value=task), Mock()
    monkeypatch.setattr(runner.task_queue, "claim", claim)
    monkeypatch.setattr(runner.task_queue, "complete", complete)
    monkeypatch.setattr(runner, "cooldown_left", lambda domain: 0)
    monkeypatch.setattr(runner, "wait_out_cooldown", lambda *args: True)
    monkeypatch.setattr(runner, "find_court", lambda domain: domain)
    monkeypatch.setattr(runner, "find_cartoteka", lambda code: code)
    monkeypatch.setattr(runner, "harvest_listing", lambda *args, **kwargs: result)
    runner._work_one_court(
        None,
        "test",
        runner.RunTotals(),
        None,
        True,
        3,
        threading.Event(),
        defer_unavailable=defer,
    )
    assert claim.call_count == complete.call_count == expected
    assert all(
        call.kwargs["refund"] == (status == "throttled" or (defer and code == 403))
        for call in complete.call_args_list
    )
    assert all(call.kwargs["status"] == status for call in complete.call_args_list)


def test_throttled_result_waits_for_cooldown_without_spending_attempt(monkeypatch):
    import threading
    from types import SimpleNamespace
    from unittest.mock import Mock

    from harvester import run as runner
    from harvester.harvest import HarvestResult

    task = SimpleNamespace(
        court_domain="test",
        cartoteka_id="g",
        axis="publication",
        window_from=date(2026, 1, 1),
        window_to=date(2026, 1, 2),
    )
    result = HarvestResult(1, None, 2, 1, 1, "throttled", note="пауза")
    claim = Mock(side_effect=[task, None])
    complete = Mock()
    wait = Mock(return_value=True)
    monkeypatch.setattr(runner.task_queue, "claim", claim)
    monkeypatch.setattr(runner.task_queue, "complete", complete)
    monkeypatch.setattr(runner, "cooldown_left", lambda domain: 10)
    monkeypatch.setattr(runner, "wait_out_cooldown", wait)
    monkeypatch.setattr(runner, "find_court", lambda domain: domain)
    monkeypatch.setattr(runner, "find_cartoteka", lambda code: code)
    monkeypatch.setattr(runner, "harvest_listing", lambda *args, **kwargs: result)
    totals = runner.RunTotals()

    runner._work_one_court(None, "test", totals, None, True, None, threading.Event())

    assert wait.call_count == 2
    complete.assert_called_once_with(
        None, task, status="throttled", cases_found=2, run_id=1, error="пауза", refund=True
    )
    assert (totals.windows, totals.cases, totals.acts, totals.throttled) == (1, 2, 1, 1)


@pytest.mark.parametrize("defer", [True, False])
def test_portal_error_defers_subject_without_spending_attempt(monkeypatch, defer):
    import threading
    from types import SimpleNamespace
    from unittest.mock import Mock

    from harvester import run as runner
    from harvester.guards import Verdict
    from harvester.harvest import HarvestResult

    task = SimpleNamespace(
        court_domain="test",
        cartoteka_id="g",
        axis="publication",
        window_from=date(2026, 1, 1),
        window_to=date(2026, 1, 2),
    )
    result = HarvestResult(
        1, None, 0, 0, 0, "failed", failure_http_status=200, failure_verdict=Verdict.PORTAL_ERROR
    )
    claim, complete = Mock(return_value=task), Mock()
    monkeypatch.setattr(runner.task_queue, "claim", claim)
    monkeypatch.setattr(runner.task_queue, "complete", complete)
    monkeypatch.setattr(runner, "cooldown_left", lambda domain: 0)
    monkeypatch.setattr(runner, "wait_out_cooldown", lambda *args: True)
    monkeypatch.setattr(runner, "find_court", lambda domain: domain)
    monkeypatch.setattr(runner, "find_cartoteka", lambda code: code)
    monkeypatch.setattr(runner, "harvest_listing", lambda *args, **kwargs: result)
    totals = runner.RunTotals()

    runner._work_one_court(
        None, "test", totals, None, True, 3, threading.Event(), defer_unavailable=defer
    )

    count = 1 if defer else 3
    assert claim.call_count == complete.call_count == count
    assert all(call.kwargs["refund"] is defer for call in complete.call_args_list)
    assert (totals.windows, totals.failed) == (count, count)


def test_invalid_query_format_does_not_defer_entire_court(monkeypatch):
    import threading
    from types import SimpleNamespace
    from unittest.mock import Mock

    from harvester import run as runner
    from harvester.guards import Verdict
    from harvester.harvest import HarvestResult

    task = SimpleNamespace(
        court_domain="test",
        cartoteka_id="g",
        axis="publication",
        window_from=date(2026, 1, 1),
        window_to=date(2026, 1, 2),
    )
    result = HarvestResult(
        1,
        None,
        0,
        0,
        0,
        "failed",
        failure_http_status=200,
        failure_verdict=Verdict.INVALID_QUERY_FORMAT,
    )
    claim, complete = Mock(return_value=task), Mock()
    monkeypatch.setattr(runner.task_queue, "claim", claim)
    monkeypatch.setattr(runner.task_queue, "complete", complete)
    monkeypatch.setattr(runner, "cooldown_left", lambda domain: 0)
    monkeypatch.setattr(runner, "wait_out_cooldown", lambda *args: True)
    monkeypatch.setattr(runner, "find_court", lambda domain: domain)
    monkeypatch.setattr(runner, "find_cartoteka", lambda code: code)
    monkeypatch.setattr(runner, "harvest_listing", lambda *args, **kwargs: result)
    runner._work_one_court(
        None,
        "test",
        runner.RunTotals(),
        None,
        True,
        3,
        threading.Event(),
        defer_unavailable=True,
    )
    assert claim.call_count == complete.call_count == 3
    assert all(not call.kwargs["refund"] for call in complete.call_args_list)
