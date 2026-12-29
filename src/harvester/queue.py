"""Очередь заданий: взять следующее окно, выполнить, отметить.

Пока обход запускался руками, «что уже собрано» жило в голове. Очередь
переносит это в базу, и от неё требуется ровно одно свойство —
**возобновляемость**. Прогон убивают, сеть рвётся, суд просит отступить;
после любого из этого следующий запуск обязан продолжить с того же места,
а не начать сначала и не пропустить окно молча.

Отсюда два решения:

* задание захватывается атомарно, через `FOR UPDATE SKIP LOCKED`. Два
  процесса могут работать одновременно и не возьмут одно окно дважды;
* захваченное задание помечается `running` сразу, а не после успеха.
  Прерванный прогон оставляет видимый след, а не исчезает.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

from sqlalchemy import Engine, func, text, update

from .db.schema import harvest_task
from .directories import VNKOD_LISTINGS

log = logging.getLogger("harvester.queue")

#: После скольких неудач окно больше не берётся автоматически.
MAX_ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class Task:
    id: int
    court_domain: str
    cartoteka_id: str
    axis: str
    window_from: date
    window_to: date
    attempts: int


def claim(engine: Engine, *, courts: list[str] | None = None):
    """Захватить следующее незакрытое окно. `None` — брать нечего."""
    conditions = ["status IN ('pending', 'failed', 'throttled')", "attempts < :max_attempts"]
    params: dict[str, object] = {"max_attempts": MAX_ATTEMPTS}

    if courts:
        conditions.append("court_domain = ANY(:courts)")
        params["courts"] = list(courts)
    # Старые задания по неподтверждённым картотекам сохраняем до проверки формы.
    for index, (domain, kinds) in enumerate(VNKOD_LISTINGS.items()):
        if courts and domain not in courts:
            continue
        conditions.append(f"(court_domain <> :domain{index} OR cartoteka_id = ANY(:kinds{index}))")
        params[f"domain{index}"] = domain
        params[f"kinds{index}"] = list(kinds)
    statement = text(
        f"""
        UPDATE harvest_task SET status = 'running', attempts = attempts + 1,
                                updated_at = now()
        WHERE id = (
            SELECT id FROM harvest_task
            WHERE {" AND ".join(conditions)}
            ORDER BY window_from DESC, id
            FOR UPDATE SKIP LOCKED
            LIMIT 1
        )
        RETURNING id, court_domain, cartoteka_id, axis, window_from, window_to, attempts
        """
    )

    with engine.begin() as connection:
        row = connection.execute(statement, params).one_or_none()
    return None if row is None else Task(*row)


def complete(
    engine: Engine,
    task: Task,
    *,
    status: str,
    cases_found: int | None = None,
    run_id: int | None = None,
    error: str | None = None,
    refund: bool = False,
) -> None:
    """Отметить окно. `refund` возвращает вместе с окном и попытку.

    Попытка тратится в `claim`, до первого запроса. Если окно вернули
    не потому, что оно не собралось, а потому что собирать было нельзя —
    кончилось ночное окно, суд на паузе, — попытка не потрачена ни на
    что. Без возврата каждый рассвет списывал бы по попытке у окна на
    суд, а три дневных запуска `night-run.sh` подряд вывели бы десять
    окон из очереди навсегда: `claim` берёт только `attempts < 3`,
    и выбывшие не попадают ни в один счётчик неудач.
    """
    values: dict[str, object] = {
        "status": status,
        "cases_found": cases_found,
        "run_id": run_id,
        "last_error": error,
        "updated_at": func.now(),
    }
    if refund:
        values["attempts"] = func.greatest(harvest_task.c.attempts - 1, 0)

    with engine.begin() as connection:
        connection.execute(
            update(harvest_task).where(harvest_task.c.id == task.id).values(**values)
        )


def release_stale(engine: Engine) -> int:
    """Вернуть в очередь окна, помеченные `running` прошлым прогоном.

    Процесс, помеченный `running`, живёт только пока живёт прогон. Если
    его убили, задание останется висеть — и без этой уборки очередь
    медленно опустеет в никуда.
    """
    with engine.begin() as connection:
        result = connection.execute(
            update(harvest_task)
            .where(harvest_task.c.status == "running")
            # Обрыв прогона — не вина окна: попытку, списанную `claim`, возвращаем.
            .values(
                status="pending",
                attempts=func.greatest(harvest_task.c.attempts - 1, 0),
                updated_at=func.now(),
            )
        )
    return result.rowcount
