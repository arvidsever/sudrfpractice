"""Сборка URL для модуля `sud_delo` — §1 и §4 грамматики перечня.

Собирать строку запроса руками нельзя: половина граблей платформы сидит
именно здесь. Что зафиксировано в этом модуле раз и навсегда:

* **`vnkod` применяем только для подтверждённой старой формы.** Полный набор пустых полей из
  `sudrfscraper` ломает выдачу именно из-за `&vnkod=`: сервер отвечает 200
  и формой поиска. У КСОЮ винтажного VNKOD-интерфейса нет вовсе.
* **Для типовой формы `Submit` обязателен** и уходит уже в cp1251.
* **`new` шлём всегда** — у гражданской и уголовной кассации `new=0`
  тихо отдаёт форму поиска.
* **`delo_id` для перечня берём длинный** (`cartoteka.listing_delo_id`).
  С короткой парой (`delo_id=5`, `delo_id=4`) портал отдаёт тот же счётчик
  и тот же набор дел, но рисует страницу как АПЕЛЛЯЦИОННУЮ и не даёт ссылок
  на тексты актов. Счётчик при этом сходится — недосбор молчит.
* **`srv_num` всегда `1`.** Ротация, которую делают внешние скраперы,
  у КСОЮ бессмысленна: параметр игнорируется, здание у суда одно (§3).
* Лишние пустые поля формы безвредны, но бесполезны — не шлём.
"""

from __future__ import annotations

from datetime import date
from enum import Enum

from .directories import AMUR, SAMARA, VNKOD, Cartoteka, Court
from .directories import cartoteka as find_cartoteka
from .encoding import SUBMIT_VALUE, percent_encode

#: Экземпляр базы суда. У КСОЮ он всегда один — см. §3 грамматики.
SRV_NUM = "1"

#: Записей на странице перечня — константа движка, от параметров не зависит.
PAGE_SIZE = 25


class DateAxis(Enum):
    """Три независимые оси дат. За одно и то же окно они дают РАЗНЫЕ выборки
    (727 / 770 / 530 дел на неделю), это не варианты одного фильтра.

    `PUBLICATION` — ось инкрементального добега: под ней у каждой строки есть
    ссылка на текст акта, потому что дело попадает в выборку именно по факту
    публикации.
    """

    ENTRY = "entry"
    RESULT = "result"
    PUBLICATION = "publication"

    def field_names(self, cartoteka: Cartoteka) -> tuple[str, str]:
        """Имена полей «от» и «до» для этой оси у этой картотеки."""
        if self is DateAxis.ENTRY:
            return (
                f"{cartoteka.delo_table}__ENTRY_DATE1D",
                f"{cartoteka.delo_table}__ENTRY_DATE2D",
            )
        if self is DateAxis.RESULT:
            return (
                f"{cartoteka.delo_table}__RESULT_DATE1D",
                f"{cartoteka.delo_table}__RESULT_DATE2D",
            )
        # У документа префикс свой и короче, чем у дела: G3_DOCUMENT__ при G33_CASE__.
        return (
            f"{cartoteka.doc_prefix}PUBL_DATE1D",
            f"{cartoteka.doc_prefix}PUBL_DATE2D",
        )


def format_date(value: date) -> str:
    """Портал понимает только дд.мм.гггг."""
    return value.strftime("%d.%m.%Y")


def _query(pairs: list[tuple[str, str]]) -> str:
    return "&".join(f"{key}={value}" for key, value in pairs)


def vnkod_params(cartoteka_id: str) -> tuple[str, str]:
    """В апелляции номер производства задаёт _new, а _deloId общий с первой инстанцией."""
    item = find_cartoteka(cartoteka_id)
    return {"g2s": "1540005", "u2s": "1540006"}.get(item.id, item.delo_id), item.new


def vnkod_card_params(domain: str, cartoteka_id: str) -> tuple[str, str]:
    # В Самаре КАС находится в общей гражданской картотеке.
    if domain == SAMARA and cartoteka_id in ("p1s", "p2s"):
        return ("1540005", "0" if cartoteka_id == "p1s" else "5")
    # Амурский суд принимает длинный номер в форме, но возвращает короткий в ссылках.
    if domain == AMUR:
        item = find_cartoteka(cartoteka_id)
        return item.delo_id, item.new
    return vnkod_params(cartoteka_id)


def listing_url(
    court: Court,
    cartoteka: Cartoteka,
    axis: DateAxis,
    date_from: date,
    date_to: date,
    page: int = 1,
) -> str:
    """URL страницы сплошного перечня дел за окно дат."""
    if page < 1:
        raise ValueError("страницы нумеруются с 1")
    if code := VNKOD.get(court.domain):
        delo_id, new = vnkod_params(cartoteka.id)
        field = {
            DateAxis.PUBLICATION: "document__publ_date",
            DateAxis.ENTRY: "case__entry_date",
            DateAxis.RESULT: "case__result_date",
        }[axis]
        return (
            f"https://{court.domain}/modules.php?name=sud_delo&name_op=r&_page={page}"
            f"&vnkod={code}&srv_num={SRV_NUM}&_deloId={delo_id}&case__case_type=0"
            f"&_new={new}&case__vnkod={code}&case__num_build=1"
            f"&{field}1d={format_date(date_from)}&{field}2d={format_date(date_to)}"
        )
    field_from, field_to = axis.field_names(cartoteka)
    pairs = [
        ("name", "sud_delo"),
        ("srv_num", SRV_NUM),
        ("name_op", "r"),
        ("page", str(page)),
        ("delo_id", cartoteka.listing_delo_id),
        ("case_type", "0"),
        ("new", cartoteka.new),
        ("delo_table", cartoteka.delo_table),
        (field_from, percent_encode(format_date(date_from))),
        (field_to, percent_encode(format_date(date_to))),
        ("Submit", SUBMIT_VALUE),
    ]
    return f"https://{court.domain}/modules.php?{_query(pairs)}"


def search_form_url(court: Court, cartoteka: Cartoteka) -> str:
    """URL формы поиска — единственное место, где портал отдаёт капчу.

    Картинка приходит инлайном (`data:image/png;base64,…`), рядом лежит
    `<input name="captchaid">`. Отдельного запроса за картинкой не нужно.
    """
    pairs = [
        ("name", "sud_delo"),
        ("srv_num", SRV_NUM),
        ("name_op", "sf"),
        ("delo_id", cartoteka.listing_delo_id),
        ("case_type", "0"),
        ("new", cartoteka.new),
    ]
    return f"https://{court.domain}/modules.php?{_query(pairs)}"


def with_captcha(url: str, text: str, captchaid: str) -> str:
    """Дописать решённую пару к запросу."""
    return f"{url}&captcha={percent_encode(text)}&captchaid={percent_encode(captchaid)}"


def whole_cartoteka_url(court: Court, cartoteka: Cartoteka, page: int = 1) -> str:
    """URL перечня БЕЗ фильтра дат — счётчик на нём равен объёму всей картотеки.

    Один такой запрос заменяет оценку по недельному темпу фактом. Для обхода
    он не годится: выбирать 200 тысяч дел страницами по 25 никто не станет,
    нужна нарезка по окнам.
    """
    if page < 1:
        raise ValueError("страницы нумеруются с 1")
    pairs = [
        ("name", "sud_delo"),
        ("srv_num", SRV_NUM),
        ("name_op", "r"),
        ("page", str(page)),
        ("delo_id", cartoteka.listing_delo_id),
        ("case_type", "0"),
        ("new", cartoteka.new),
        ("delo_table", cartoteka.delo_table),
        ("Submit", SUBMIT_VALUE),
    ]
    return f"https://{court.domain}/modules.php?{_query(pairs)}"


def card_url(court: Court, case_id: str, case_uid: str, delo_id: str, new: str) -> str:
    """URL карточки дела. Нужна только там, где важны движение, полный состав
    сторон и реквизиты нижестоящего суда — реквизиты и текст акта берутся
    из строки выдачи одним запросом."""
    pairs = [
        ("name", "sud_delo"),
        ("srv_num", SRV_NUM),
        ("name_op", "case"),
        ("case_id", case_id),
        ("case_uid", case_uid),
        ("new", new),
        ("delo_id", delo_id),
    ]
    return f"https://{court.domain}/modules.php?{_query(pairs)}"


def page_count(total: int, page_size: int = PAGE_SIZE) -> int:
    """Сколько страниц у выборки из `total` дел — контроль полноты обхода."""
    if total < 0:
        raise ValueError("отрицательное число дел")
    return -(-total // page_size)
