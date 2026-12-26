#!/usr/bin/env python3
"""Последовательные этапы сбора КАД и отдых после каждого цикла."""

from __future__ import annotations

import logging
import signal
import sys
import time
from datetime import datetime, timedelta
from datetime import time as day_time

from harvester import kad
from harvester.config import Settings
from harvester.http import (
    AlreadyHarvesting,
    CourtOnCooldown,
    DailyCapReached,
    claim_harvest_lock,
    cooldown_left,
)

# При заполненном индексе большая часть поиска — перепроверка архива.
# Сохраняем суммарные шесть часов и отдельное время для каждого этапа.
STAGES = (("texts", 2.5), ("search", 1.0), ("docs", 2.5))
REST_SECONDS = 3 * 3600
log = logging.getLogger(__name__)


def _stop(signum, frame):
    sys.exit(0)


def seconds_until_tomorrow() -> float:
    now = datetime.now()
    tomorrow = datetime.combine(now.date() + timedelta(days=1), day_time.min)
    return max(0.0, tomorrow.timestamp() - now.timestamp())


def run_cycle(settings: Settings) -> None:
    extra_hours = 0.0
    for stage, hours in STAGES:
        if stage == "docs":
            hours += extra_hours
        log.info("КАД: начало этапа %s", stage)
        pause = REST_SECONDS if stage == STAGES[-1][0] else kad.PAUSE_SECONDS
        started = time.monotonic()
        try:
            result = kad.sweep(settings=settings, only=stage, max_hours=hours)
        except DailyCapReached as exc:
            log.warning("КАД: этап %s, дневной предел: %s", stage, exc)
            pause = max(pause, seconds_until_tomorrow())
        except (CourtOnCooldown, kad.Blocked) as exc:
            log.warning("КАД: этап %s приостановлен: %s", stage, exc)
            pause = max(pause, settings.cooldown_seconds)
        except Exception:
            log.exception("КАД: этап %s завершился ошибкой", stage)
            pause = max(pause, settings.cooldown_seconds)
        else:
            if stage == "texts":
                # Передаём время только при штатном завершении, без пауз между этапами.
                extra_hours = max(0.0, hours - (time.monotonic() - started) / 3600)
                log.info("КАД: карточкам передано %.1f мин от PDF", extra_hours * 60)
            log.info("КАД: этап %s завершён: %s", stage, result)
        pause = max(pause, cooldown_left(kad.HOST))
        log.info("КАД: после этапа %s пауза %.0f с", stage, pause)
        time.sleep(pause)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    settings = Settings()
    try:
        claim_harvest_lock(settings, platform="kad")
    except AlreadyHarvesting as exc:
        log.warning("%s", exc)
        return 75
    while True:
        run_cycle(settings)


if __name__ == "__main__":
    sys.exit(main())
