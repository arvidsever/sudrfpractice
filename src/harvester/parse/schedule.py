"""Разбор публичного расписания Верховного суда ЛНР."""

import re
from datetime import date
from urllib.parse import parse_qs, urljoin, urlsplit
from uuid import UUID

from selectolax.parser import HTMLParser

from ..guards import Verdict, classify
from ..models import CaseRow

DOMAIN = "vs.lnr.sudrf.ru"
_HEADERS = [
    "№ п/п",
    "Номер дела",
    "Время слушания",
    "Место проведения (Зал судебного заседания)",
    "Информация по делу",
    "Судья",
    "Результат слушания",
    "Судебные акты",
]
_GROUPS = {
    "Производство по материалам": ("materials", "1610001", "0"),
    "Уголовные дела - апелляция": ("u2s", "4", "4"),
    "Уголовные дела - первая инстанция": ("u1s", "1540006", "0"),
    "Гражданские дела - апелляция": ("g2s", "5", "5"),
    "Административные дела (КАC РФ) - первая инстанция": ("p1s", "41", "0"),
    "Административные дела (КАC РФ) - апелляция": ("p2s", "42", "0"),
    "Дела об административных правонарушениях - жалобы на постановления": ("adm1s", "1502001", "0"),
}


def _text(node):
    return " ".join(node.text(separator=" ", strip=True).split())


def parse_schedule(html: str, day: date) -> list[tuple[str, CaseRow]]:
    """Проверить дату и структуру расписания до сохранения дел."""
    state = classify(html)
    if state.verdict not in (Verdict.LISTING, Verdict.UNKNOWN):
        raise ValueError(f"ответ не является расписанием: {state.verdict.value}")
    tree = HTMLParser(html)
    if tree.css_first('input[name="captcha"]') is not None:
        raise ValueError("форма содержит проверочный код")
    form_date = tree.css('#calformH input[name="H_date"]')
    expected_date = day.strftime("%d.%m.%Y")
    if len(form_date) != 1 or form_date[0].attributes.get("value") != expected_date:
        raise ValueError("не совпадает дата формы")
    titles = tree.css("#content > div.title")
    if len(titles) != 1:
        raise ValueError("нет заголовка расписания")
    title = _text(titles[0])
    tables = tree.css("#content table#tablcont")
    if re.match(rf"^На {re.escape(expected_date)} дел не назначено(?:\s|$)", title):
        if tables:
            raise ValueError("пустое расписание содержит таблицу")
        return []
    if not re.match(
        rf"^Список дел, назначенных к слушанию на {re.escape(expected_date)}(?:\s|$)", title
    ):
        raise ValueError("не совпадает заголовок расписания")
    if state.verdict is not Verdict.LISTING or len(tables) != 1:
        raise ValueError("таблица расписания не найдена")
    rows = tables[0].css("tr")
    if not rows or [_text(c) for c in rows[0].css("td")] != _HEADERS:
        raise ValueError("неизвестные столбцы расписания")
    result = []
    group = None
    seen = set()
    for row in rows[1:]:
        cells = row.css("td")
        if len(cells) == 1 and cells[0].attributes.get("colspan") == "8":
            group = _GROUPS.get(_text(cells[0]))
            if group is None:
                raise ValueError("неизвестный раздел расписания")
            continue
        if len(cells) != 8 or group is None:
            raise ValueError("неизвестная строка расписания")
        if _text(cells[0]) != f"{len(result) + 1}.":
            raise ValueError("нарушен порядок строк расписания")
        anchors = cells[1].css("a[href]")
        if len(anchors) != 1 or not _text(anchors[0]):
            raise ValueError("нет ссылки на дело")
        url = urlsplit(urljoin(f"https://{DOMAIN}/", anchors[0].attributes["href"]))
        query = parse_qs(url.query, keep_blank_values=True)
        kind, delo_id, new = group
        link_new = query.get("new", ["0"])
        if link_new == [""]:
            link_new = ["0"]
        if (
            url.scheme != "https"
            or url.netloc != DOMAIN
            or url.path != "/modules.php"
            or url.fragment
            or query.get("name") != ["sud_delo"]
            or query.get("name_op") != ["case"]
            or query.get("delo_id") != [delo_id]
            or link_new != [new]
            or query.get("srv_num") != ["1"]
            or len(query.get("case_id", [])) != 1
            or not re.fullmatch(r"[0-9]+", query["case_id"][0])
            or len(query.get("case_uid", [])) != 1
        ):
            raise ValueError("неверная ссылка на карточку")
        try:
            uid = str(UUID(query["case_uid"][0]))
        except ValueError as exc:
            raise ValueError("неверный идентификатор дела") from exc
        if uid in seen:
            raise ValueError("повтор идентификатора дела")
        seen.add(uid)
        result.append(
            (
                kind,
                CaseRow(
                    case_number=_text(anchors[0]),
                    case_id=query["case_id"][0],
                    case_uid=uid,
                    card_url=url.geturl(),
                ),
            )
        )
    if not result:
        raise ValueError("таблица расписания не содержит дел")
    return result
