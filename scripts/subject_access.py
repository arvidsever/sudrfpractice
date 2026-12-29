"""Ежемесячная проверка публичного раздела судебного делопроизводства."""

import logging
import time
from urllib.parse import urlsplit

import httpx
from selectolax.parser import HTMLParser

from harvester.config import Settings
from harvester.directories import ZAPORIZHZHIA
from harvester.guards import Verdict, classify
from harvester.http import CourtClient, CourtOnCooldown, DailyCapReached, claim_harvest_lock


def probe(client: CourtClient, domain: str) -> str:
    """Вернуть состояние раздела по одному ответу, не сохраняя адрес перенаправления."""
    response = client.get_once(f"https://{domain}/modules.php?name=sud_delo")
    status = response.status_code
    location = next(
        (value for key, value in response.headers.items() if key.lower() == "location"), ""
    )
    if 300 <= status < 400:
        try:
            host = urlsplit(location).hostname or ""
        except ValueError:
            host = ""
        if host.lower() == "esia.gosuslugi.ru":
            return f"HTTP {status}, перенаправление на ЕСИА"
        return f"HTTP {status}, перенаправление"

    state = classify(response.text, vnkod=True, http_status=status)
    verdict = state.verdict
    if verdict is Verdict.REQUEST_REFUSED_B:
        return "HTTP 403, отказ ГАС типа B"
    if status == 200 and verdict is Verdict.LISTING and state.total is not None:
        return "HTTP 200, распознана таблица дел"
    if status == 200 and verdict is Verdict.LISTING:
        return "HTTP 200, таблица без счётчика"
    if status == 200 and verdict is Verdict.UNKNOWN:
        tree = HTMLParser(response.text)
        form = tree.css_first("form#calformH")
        if (
            form
            and form.css_first('input[name="name"][value="sud_delo"]')
            and form.css_first('input[name="H_date"]')
        ):
            return "HTTP 200, распознана форма расписания"
    return f"HTTP {status}, {verdict.value}"


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    settings = Settings().model_copy(update={"source_addresses": ()})
    claim_harvest_lock(settings, wait=True)
    # Дроссель в соседнем процессе не передаёт время последнего запроса.
    time.sleep(settings.min_delay_seconds)
    with CourtClient(settings, bulk=False) as client:
        try:
            result = probe(client, ZAPORIZHZHIA)
        except (httpx.RequestError, CourtOnCooldown, DailyCapReached) as exc:
            logging.warning("%s: проверка не удалась (%s)", ZAPORIZHZHIA, type(exc).__name__)
            return 1
        finally:
            time.sleep(settings.min_delay_seconds)
    logging.info("%s: %s", ZAPORIZHZHIA, result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
