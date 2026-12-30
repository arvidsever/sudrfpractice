"""Прогон очереди: берёт окна и обходит их, пока есть что брать.

Один поток на суд. Не ради скорости внутри суда — там всё равно дроссель, —
а потому что суды независимы: пока один держит паузу, остальные работают.

Прогон рассчитан на то, что его прервут. Ctrl+C, обрыв связи, перезагрузка —
после любого из них следующий запуск продолжит с того же окна: незакрытые
задания возвращаются в очередь в начале прогона.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field

from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from . import queue as task_queue
from .config import Settings
from .config import settings as default_settings
from .directories import cartoteka as find_cartoteka
from .directories import court as find_court
from .directories import harvested_courts
from .guards import Verdict
from .harvest import harvest_listing
from .http import (
    CourtOnCooldown,
    DailyCapReached,
    OutsideCollectionWindow,
    cooldown_left,
    wait_out_cooldown,
)
from .urls import DateAxis

log = logging.getLogger("harvester.run")

#: На какие статусы обхода переводится задание.
_TASK_STATUS = {
    "complete": "done",
    "pilot": "done",
    "empty": "empty",
    "short": "failed",
    "throttled": "throttled",
    "failed": "failed",
}


@dataclass
class RunTotals:
    windows: int = 0
    cases: int = 0
    acts: int = 0
    failed: int = 0
    throttled: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(
        self, *, cases: int = 0, acts: int = 0, failed: bool = False, throttled: bool = False
    ) -> None:
        with self.lock:
            self.windows += 1
            self.cases += cases
            self.acts += acts
            self.failed += int(failed)
            self.throttled += int(throttled)


#: Сколько судов обходится одновременно (см. `run_queue`).
PARALLEL_COURTS = 8


def _work_one_court(
    engine,
    domain: str,
    totals: RunTotals,
    settings: Settings,
    bulk: bool,
    limit: int | None,
    stop: threading.Event,
    *,
    yield_on_pause: bool = False,
    defer_unavailable: bool = False,
) -> str | None:
    """Обойти окна суда. `yield_on_pause` — суд на паузе не ждать, а вернуть
    `"paused"`: поток возьмёт другой суд, этот вернётся в конец очереди."""
    done = 0
    unknown_first_pages = 0
    while not stop.is_set() and (limit is None or done < limit):
        if defer_unavailable and cooldown_left(domain) > 0:
            return None
        if yield_on_pause and cooldown_left(domain) > 0:
            return "paused"
        if not wait_out_cooldown(domain, stop):
            return None

        task = task_queue.claim(engine, courts=[domain])
        if task is None:
            return

        try:
            result = harvest_listing(
                find_court(task.court_domain),
                find_cartoteka(task.cartoteka_id),
                DateAxis(task.axis),
                task.window_from,
                task.window_to,
                settings=settings,
                bulk=bulk,
            )
        except OutsideCollectionWindow as exc:
            # Ночное окно кончилось. Это не сбой окна: возвращаем задание
            # нетронутым — вместе с попыткой, которую списал `claim`. Иначе
            # на рассвете прогон сжигал бы попытку у окна на каждый суд,
            # и однажды окно выбыло бы из очереди навсегда.
            task_queue.complete(engine, task, status="pending", refund=True)
            log.info("%s: %s — прогон останавливается до следующей ночи", domain, exc)
            stop.set()
            return
        except DailyCapReached as exc:
            # Потолок на сегодня выбран. Окно не виновато и не пробовано:
            # возвращаем вместе с попыткой и уходим до завтра. Без этой
            # ветки оно попало бы в общий `except` и легло бы как `failed`,
            # а следом за ним и все остальные окна этого суда.
            task_queue.complete(engine, task, status="pending", refund=True)
            log.info("%s: %s — суд отложен до завтра", domain, exc)
            return  # потолок снимет полночь, а её ждёт уже launchd
        except CourtOnCooldown as exc:
            # Не вина окна: суд просто попросил отступить. Возвращаем задание
            # в очередь, не тратя попытку, и ждём — а не уходим насовсем.
            # Пока прогон был ночным, уйти было не жалко: процесс всё равно
            # умирал к утру. Круглосуточный процесс живёт сутками, и суд,
            # раз попросивший паузу, больше не собирался бы никогда:
            # 20.08 из десяти судов к утру работал один.
            task_queue.complete(engine, task, status="throttled", error=str(exc), refund=True)
            totals.add(throttled=True)
            if defer_unavailable:
                return None
            if cooldown_left(domain) <= 0:
                # Пауза не проставлена — ждать нечего и незачем: без этой
                # проверки поток брал бы то же окно по кругу. Статус
                # `throttled` очередь снова выдаёт, так что круг был бы вечным.
                log.info("%s: %s — поток уходит", domain, exc)
                return
            continue
        except OperationalError as exc:
            unknown_first_pages = 0
            # База не дала подключения — окно не виновато. 16.10.2026 отказ
            # «remaining connection slots are reserved» за минуту списал все
            # три попытки у 5 700 окон, и они молча выпали из очереди.
            task_queue.complete(engine, task, status="pending", refund=True)
            log.warning("%s: база недоступна (%s) — окно возвращено", domain, exc.orig)
            stop.wait(30)
            continue
        except Exception as exc:  # noqa: BLE001 — одно окно не должно ронять прогон
            unknown_first_pages = 0
            log.exception(
                "%s %s %s: окно не собралось",
                task.court_domain,
                task.cartoteka_id,
                task.window_from,
            )
            task_queue.complete(engine, task, status="failed", error=f"{type(exc).__name__}: {exc}")
            totals.add(failed=True)
            done += 1
            continue

        defer_access_failure = defer_unavailable and (
            result.failure_http_status == 403 or result.failure_verdict is Verdict.PORTAL_ERROR
        )
        task_queue.complete(
            engine,
            task,
            status=_TASK_STATUS.get(result.status, "failed"),
            cases_found=result.cases,
            run_id=result.run_id,
            error=result.note,
            # Временное ограничение и отказ доступа в индексе относятся
            # ко всему суду, а не к выбранному окну.
            refund=result.status == "throttled" or defer_access_failure,
        )
        totals.add(
            cases=result.cases,
            acts=result.acts,
            failed=result.status in ("short", "failed"),
            throttled=result.status == "throttled",
        )
        done += 1
        if result.status == "throttled" and not defer_unavailable and cooldown_left(domain) <= 0:
            # Без паузы очередь немедленно вернула бы то же окно.
            log.info("%s: суд отложен до следующего прогона", domain)
            return None
        if defer_unavailable:
            if (
                result.status == "failed"
                and result.pages == 0
                and result.failure_http_status == 200
                and result.failure_verdict is Verdict.UNKNOWN
            ):
                unknown_first_pages += 1
            else:
                unknown_first_pages = 0
            if result.status == "throttled" or defer_access_failure or unknown_first_pages >= 2:
                log.info("%s: суд отложен до следующего прогона", domain)
                return None


def run_queue(
    *,
    settings: Settings | None = None,
    only_courts: list[str] | None = None,
    bulk: bool = True,
    limit_per_court: int | None = None,
    max_hours: float = 6.0,
    defer_unavailable: bool = False,
) -> RunTotals:
    """Обойти очередь. Возвращает итоги прогона.

    Срок — как у свода карточек. 03.10.2026 индекс АСОЮ закончился у четырёх
    судов из пяти за несколько часов, а пятый, 4 АСОЮ, не ответил ни разу:
    поток досыпал паузу за паузой, прогон не кончался, держал замок ГАС
    сутки, и свод КСОЮ всё это время стоял. С пределом потоки доводят
    текущее окно и выходят; невзятые окна остаются в очереди.
    """
    settings = settings or default_settings
    engine = create_engine(settings.database_url, pool_size=12, max_overflow=4)

    released = task_queue.release_stale(engine)
    if released:
        log.info("возвращено в очередь после прошлого прогона: %d окон", released)

    domains = [
        c.domain for c in harvested_courts() if only_courts is None or c.domain in only_courts
    ]
    totals, stop = RunTotals(), threading.Event()

    # Суды обходятся не все разом, а по `PARALLEL_COURTS`: у каждого
    # обхода свои подключения к базе, а их у сервера 30 на всех. 16.10.2026
    # прогон 87 судов субъектов открыл 87 потоков и за минуту завалил 5 700
    # окон отказом «remaining connection slots are reserved». Темп от этого
    # не страдает: все суды ГАС делят одну паузу в 1,5 с, и восьми потоков
    # хватает, чтобы держать её занятой, даже когда часть судов тормозит.
    pending = list(domains)
    guard = threading.Lock()

    def worker() -> None:
        while not stop.is_set():
            with guard:
                if not pending:
                    return
                domain = pending.pop(0)
            outcome = _work_one_court(
                engine,
                domain,
                totals,
                settings,
                bulk,
                limit_per_court,
                stop,
                yield_on_pause=True,
                defer_unavailable=defer_unavailable,
            )
            if outcome != "paused":
                continue
            # 18.10.2026: семь потоков из восьми полдня ждали судов на
            # получасовой паузе, работал один. Суд на паузе уходит в конец
            # очереди, поток берёт следующий; ждёт, только если на паузе все.
            with guard:
                pending.append(domain)
                everyone_paused = all(cooldown_left(d) > 0 for d in pending)
            if everyone_paused:
                stop.wait(30)

    threads = [
        threading.Thread(target=worker, name=f"обход-{i}", daemon=True)
        for i in range(min(PARALLEL_COURTS, len(domains)))
    ]

    deadline = threading.Timer(max_hours * 3600, stop.set)
    deadline.daemon = True
    deadline.start()
    for thread in threads:
        thread.start()
    try:
        for thread in threads:
            thread.join()
    except KeyboardInterrupt:  # pragma: no cover — сценарий человека
        log.warning("прерывание: доводим текущие окна и выходим")
        stop.set()
        for thread in threads:
            thread.join(timeout=120)
    finally:
        deadline.cancel()
        engine.dispose()

    return totals
