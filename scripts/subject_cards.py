#!/usr/bin/env python3
"""Ограниченный сбор карточек судов субъектов."""

import logging
import shutil
import time
from pathlib import Path

from sqlalchemy import Connection, create_engine

from harvester.cards import collect_cards, pending_cards
from harvester.config import Settings
from harvester.directories import courts
from harvester.http import AlreadyHarvesting, claim_harvest_lock

MIN_FREE = 10 * 1024**3
BATCH = 75
RUN_SECONDS = 15 * 60
CURSOR = Path("/var/lib/sudrf/subject-cards-last")


def choose_court(connection: Connection, cursor: Path = CURSOR) -> str | None:
    eligible = sorted(
        court.domain for court in courts() if court.level == "subject" and not court.has_captcha
    )
    last = cursor.read_text(encoding="utf-8").strip() if cursor.exists() else ""
    ordered = [domain for domain in eligible if domain > last] + [
        domain for domain in eligible if domain <= last
    ]
    for domain in ordered:
        if pending_cards(connection, domain, 1, with_act=True):
            cursor.parent.mkdir(parents=True, exist_ok=True)
            # Переходим к следующему суду даже после ошибки запроса.
            pending = cursor.with_suffix(".pending")
            pending.write_text(domain, encoding="utf-8")
            pending.replace(cursor)
            return domain
    return None


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    settings = Settings()
    if shutil.disk_usage(settings.raw_root).free < MIN_FREE:
        logging.warning("Недостаточно места для сбора карточек")
        return 0
    try:
        claim_harvest_lock(settings)
    except AlreadyHarvesting:
        logging.info("Сбор ГАС уже идёт")
        return 75
    engine = create_engine(settings.database_url)
    try:
        with engine.connect() as connection:
            domain = choose_court(connection)
        if domain:
            result = collect_cards(
                domain,
                settings=settings,
                limit=BATCH,
                with_act=True,
                until=time.monotonic() + RUN_SECONDS,
            )
            logging.info(
                "%s: %s карточек, %s текстов, ошибок %s",
                domain,
                result.cards,
                result.texts,
                result.failed,
            )
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
