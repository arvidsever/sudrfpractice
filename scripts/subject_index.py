"""Пополнение и ограниченный прогон очереди публикаций судов субъектов."""

import logging
import shutil
import time
from datetime import date, timedelta

from scripts.subject_cards import MIN_FREE
from sqlalchemy import create_engine, func, select

from harvester.config import Settings
from harvester.db.schema import harvest_task
from harvester.directories import harvested_courts
from harvester.http import claim_harvest_lock
from harvester.plan import fill_queue
from harvester.run import run_queue
from harvester.urls import DateAxis


def plan_updates(settings: Settings, domains: list[str], end: date) -> int:
    # Не путать границу плана с полнотой сбора. Незавершённые задания остаются
    # в очереди, даже если уже поставлены следующие месяцы.
    task = harvest_task.c
    boundaries = (
        select(func.max(task.window_to).label("last_day"))
        .where(task.axis == DateAxis.PUBLICATION.value, task.court_domain.in_(domains))
        .group_by(task.court_domain, task.cartoteka_id)
        .subquery()
    )
    engine = create_engine(settings.database_url)
    try:
        with engine.connect() as connection:
            through = connection.scalar(select(func.min(boundaries.c.last_day)))
    finally:
        engine.dispose()

    if through and through >= end:
        return 0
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
    domains = [c.domain for c in harvested_courts() if c.level == "subject" and not c.has_captcha]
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
        settings=settings, only_courts=domains, max_hours=1.25, limit_per_court=8 if added else 16
    )
    logging.info("Суды субъектов: %s", totals)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
