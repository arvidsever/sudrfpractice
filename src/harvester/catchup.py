"""Инкрементальный добег: забрать то, что опубликовано на днях.

Ось публикации выбрана для этого не случайно. Акт публикуется много позже
рассмотрения — иногда на месяцы, — поэтому окно по дате поступления или
рассмотрения пришлось бы каждый раз перечитывать целиком, чтобы поймать
дозревшие тексты. Окно по дате ПУБЛИКАЦИИ ловит ровно то, что появилось,
и ничего лишнего.

Отсюда и размер работы: за сутки по всем судам публикуется несколько сотен
актов, то есть добег стоит десятки запросов, а не сотни тысяч. Его место —
ежедневное расписание, а не ручной запуск.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import create_engine, func, select

from .config import Settings
from .config import settings as default_settings
from .db.schema import harvest_run
from .directories import cartoteki_for, harvested_courts
from .harvest import harvest_listing
from .http import CourtOnCooldown
from .urls import DateAxis

log = logging.getLogger("harvester.catchup")

#: С запасом назад: портал иногда публикует задним числом, и окно строго
#: «за вчера» такие акты потеряло бы молча.
DEFAULT_LOOKBACK_DAYS = 3


@dataclass
class CatchupResult:
    windows: int = 0
    cases: int = 0
    acts: int = 0
    skipped: int = 0
    failed: int = 0
    problems: list[str] = field(default_factory=list)


def publication_progress(settings: Settings, end: date, days: int) -> dict[tuple[str, str], date]:
    """Последняя полная граница регулярного окна по каждой картотеке."""
    engine = create_engine(settings.database_url)
    try:
        # Узкий разовый запрос не подтверждает полноту обычного добега.
        # Старые границы не превращают ежедневный обход в повторный сбор архива.
        query = (
            select(
                harvest_run.c.court_domain,
                harvest_run.c.cartoteka_id,
                func.max(harvest_run.c.window_to),
            )
            .where(
                harvest_run.c.axis == DateAxis.PUBLICATION.value,
                harvest_run.c.status == "complete",
                harvest_run.c.window_to.between(end - timedelta(days=31), end),
                harvest_run.c.window_to - harvest_run.c.window_from >= days,
            )
            .group_by(harvest_run.c.court_domain, harvest_run.c.cartoteka_id)
        )
        with engine.connect() as connection:
            rows = connection.execute(query)
            return {(court, cartoteka): last for court, cartoteka, last in rows}
    finally:
        engine.dispose()


def publication_gaps(settings: Settings, domain: str, since: date, end: date) -> dict[str, date]:
    """Последний непроверенный день в каждой картотеке, даже между полными окнами."""
    run = harvest_run.c
    query = (
        select(run.cartoteka_id, run.window_from, run.window_to)
        .where(
            run.court_domain == domain,
            run.axis == DateAxis.PUBLICATION.value,
            run.status == "complete",
            run.window_to >= since,
            run.window_from <= end,
        )
        .order_by(run.window_to.desc())
    )
    engine = create_engine(settings.database_url)
    gaps: dict[str, date] = {}
    try:
        with engine.connect() as connection:
            for key, start, finish in connection.execute(query):
                day = gaps.get(key, end)
                if start <= day <= finish:
                    gaps[key] = start - timedelta(days=1)
    finally:
        engine.dispose()
    return {key: day for key, day in gaps.items() if day >= since}


def catchup(
    *,
    settings: Settings | None = None,
    days: int = DEFAULT_LOOKBACK_DAYS,
    today: date | None = None,
    only_courts: list[str] | None = None,
    bulk: bool = True,
    resume: bool = False,
    repair_since: date | None = None,
) -> CatchupResult:
    """Обойти окно последних `days` дней по оси публикации."""
    settings = settings or default_settings
    end = today or date.today()
    start = end - timedelta(days=days)
    result = CatchupResult()
    completed = publication_progress(settings, end, days) if resume or repair_since else {}

    log.info("добег за %s — %s", start, end)

    for court in harvested_courts():
        if only_courts is not None and court.domain not in only_courts:
            continue
        gaps = publication_gaps(settings, court.domain, repair_since, end) if repair_since else {}
        # Сначала свежие публикации. Вечером для уже проверенных картотек
        # остаётся по одному старому пропуску, с соседним днём для контроля.
        pairs = cartoteki_for(court)
        for cartoteka in sorted(pairs, key=lambda c: completed.get((court.domain, c.id)) == end):
            last = completed.get((court.domain, cartoteka.id))
            window_end = end
            window_start = min(start, last) if last else start
            if last == end:
                gap = gaps.get(cartoteka.id)
                if not gap or not repair_since:
                    continue
                window_end = min(end, gap + timedelta(days=1))
                window_start = max(repair_since, window_end - timedelta(days=days))
                log.info(
                    "%s/%s: проверка пропуска %s — %s",
                    court.domain,
                    cartoteka.id,
                    window_start,
                    window_end,
                )
            try:
                run = harvest_listing(
                    court,
                    cartoteka,
                    DateAxis.PUBLICATION,
                    window_start,
                    window_end,
                    settings=settings,
                    bulk=bulk,
                )
            except CourtOnCooldown as exc:
                # Суд на паузе: добег вернётся завтра, окно с запасом
                # назад его всё равно поймает.
                result.skipped += 1
                log.info("%s: пропуск — %s", court.domain, exc)
                break
            except Exception as exc:  # noqa: BLE001 — одна картотека не роняет добег
                result.failed += 1
                result.problems.append(f"{court.domain}/{cartoteka.id}: {exc}")
                log.exception("%s/%s: добег не удался", court.domain, cartoteka.id)
                continue

            result.windows += 1
            result.cases += run.cases
            result.acts += run.acts
            if run.status not in ("complete", "empty"):
                result.problems.append(f"{court.domain}/{cartoteka.id}: {run.status}")
            if run.status == "throttled":
                result.skipped += 1
                log.info("%s: суд попросил паузу", court.domain)
                break

    return result
