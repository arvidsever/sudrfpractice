"""Разовая проверка открытых карточек ВС ЛНР. Не изменяет очередь и базу."""

import argparse
import logging
import time
from datetime import date

from selectolax.parser import HTMLParser

from harvester.cards import MIN_PLAUSIBLE_LENGTH
from harvester.config import Settings
from harvester.guards import Verdict, classify
from harvester.http import CourtClient, claim_harvest_lock
from harvester.parse.card import parse_card
from harvester.parse.schedule import DOMAIN, parse_schedule
from harvester.urls import format_date


def check_day(client: CourtClient, day: date) -> dict[str, int]:
    """По одному делу из каждого раздела. Пустая выборка не доказывает отсутствия актов."""
    url = f"https://{DOMAIN}/modules.php?name=sud_delo&srv_num=1&H_date={format_date(day)}"
    response = client.get_once(url)
    if response.status_code != 200:
        raise ValueError(f"расписание: HTTP {response.status_code}")
    rows = parse_schedule(response.text, day)
    # Ссылки могут появиться раньше, чем мы распознаем вкладку в карточке.
    # Чужие адреса из последней ячейки не открываем.
    table = HTMLParser(response.text)
    cells = table.css("#content table#tablcont tr > td:nth-child(8)")
    linked = {i for i, cell in enumerate(cells[1:]) if cell.css_first("a[href]")}
    checked = set()
    texts = decisions = 0
    for i in sorted(range(len(rows)), key=lambda index: index not in linked):
        kind, row = rows[i]
        if kind in checked:
            continue
        if not row.card_url:
            raise ValueError("нет ссылки на карточку")
        response = client.get_once(row.card_url)
        if response.status_code != 200:
            raise ValueError(f"карточка: HTTP {response.status_code}")
        html = response.text
        state = classify(html)
        if state.verdict != Verdict.LISTING or HTMLParser(html).css_first('input[name="captcha"]'):
            raise ValueError(f"карточка недоступна ({state.verdict.value})")
        card = parse_card(html)
        if not (card.receipt_date or card.case_uid):
            raise ValueError("реквизиты карточки не распознаны")
        checked.add(kind)
        decisions += bool(card.decision_date and card.result)
        texts += sum(len(body.strip()) >= MIN_PLAUSIBLE_LENGTH for body in card.act_texts.values())
    return dict(
        cases=len(rows), linked=len(linked), cards=len(checked), decisions=decisions, texts=texts
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=date.fromisoformat, help="Дата заседаний в формате ГГГГ-ММ-ДД")
    args = parser.parse_args()
    settings = Settings().model_copy(update={"source_addresses": []})
    logging.basicConfig(level=logging.INFO)
    claim_harvest_lock(settings, wait=True)
    time.sleep(settings.min_delay_seconds)
    try:
        with CourtClient(settings, bulk=False) as client:
            print(check_day(client, args.day))
    finally:
        time.sleep(settings.min_delay_seconds)


if __name__ == "__main__":
    main()
