"""Пополнение и ограниченный прогон очереди публикаций судов субъектов."""

import logging
import shutil
import time
from collections import defaultdict
from datetime import date, timedelta

from scripts.subject_cards import MIN_FREE
from sqlalchemy import create_engine, func, select

from harvester.config import Settings
from harvester.db.schema import harvest_task
from harvester.directories import VNKOD_LISTINGS, harvested_courts, subject_enabled
from harvester.http import claim_harvest_lock
from harvester.plan import fill_queue
from harvester.run import run_queue
from harvester.urls import DateAxis


def plan_updates(settings: Settings, domains: list[str], end: date) -> int:
    # Не путать границу плана с полнотой сбора. Незавершённые задания остаются
    # в очереди, даже если уже поставлены следующие месяцы.
    task = harvest_task.c
    boundaries = (
        select(task.court_domain, func.max(task.window_to).label("last_day"))
        .where(task.axis == DateAxis.PUBLICATION.value, task.court_domain.in_(domains))
        .where(
            *(
                (task.court_domain != domain) | task.cartoteka_id.in_(kinds)
                for domain, kinds in VNKOD_LISTINGS.items()
            )
        )
        .group_by(task.court_domain, task.cartoteka_id)
        .subquery()
    )
    engine = create_engine(settings.database_url)
    try:
        with engine.connect() as connection:
            rows = connection.execute(
                select(boundaries.c.court_domain, func.min(boundaries.c.last_day)).group_by(
                    boundaries.c.court_domain
                )
            )
            progress = dict(rows.all())
    finally:
        engine.dispose()

    # Подключение отставшего суда не должно повторно ставить в очередь
    # месяцы, которые другие суды уже обрабатывают в ежедневных окнах.
    groups = defaultdict(list)
    for domain in domains:
        through = progress.get(domain)
        if through is None or through < end:
            groups[through].append(domain)
    return sum(_plan_group(settings, group, through, end) for through, group in groups.items())


def _plan_group(settings: Settings, domains: list[str], through: date | None, end: date) -> int:
    # Свежие публикации ставим отдельно, чтобы длинный перерыв не заставлял
    # начинать с месячного окна. Повторно проверяем две предыдущие даты.
    start = end - timedelta(days=2)
    added = 0
    if through and through < start:
        added, _ = fill_queue(
            settings=settings, only_courts=domains, start=through, end=start - timedelta(days=1)
        )
    fresh, _ = fill_queue(settings=settings, only_courts=domains, start=start, end=end)
    return added + fresh


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    settings = Settings()
    domains = [c.domain for c in harvested_courts() if subject_enabled(c)]
    if not domains:
        raise RuntimeError("Для индекса субъектов нужен уровень subject")
    claim_harvest_lock(settings, wait=True)
    if shutil.disk_usage(settings.raw_root).free < MIN_FREE:
        logging.warning("Недостаточно места для обновления индекса")
        return 0
    # После ожидания замка последний запрос мог только что уйти из другого процесса.
    time.sleep(settings.min_delay_seconds)
    added = plan_updates(settings, domains, date.today() - timedelta(days=1))
    logging.info("Суды субъектов: %d судов, добавлено окон %d", len(domains), added)
    # В первом проходе даём каждому суду очередь на восемь свежих картотек,
    # прежде чем крупные архивы займут оставшееся время.
    totals = run_queue(
        settings=settings,
        only_courts=domains,
        max_hours=1.25,
        limit_per_court=8 if added else 16,
        defer_unavailable=True,
    )
    logging.info("Суды субъектов: %s", totals)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
