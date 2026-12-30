"""Классификация ответа портала — защита от тихого недосбора.

Главный риск проекта в том, что платформа отвечает `200 OK` на любой
некорректный запрос (§5 грамматики). Кривой запрос и честная пустота
**неотличимы по тексту**: оба дают `div#error` с «Данных по запросу
не обнаружено» и не дают таблицы. Поэтому:

* для типовой формы нужна `table#tablcont`, для VNKOD — `#resultTable table.law-case-table`;
* «Информация временно недоступна» — отдельный вердикт и повод остановиться,
  а не считать, что дел нет. Придержали ли нас или лежит модуль суда,
  по странице не различить: разметка одна и та же;
* `NO_DATA` — заведомо неоднозначный вердикт, а не «дел нет». Разрешает
  его лишь контрольный запрос с заведомо непустым окном;
* число разобранных строк сверяется со счётчиком «Всего по запросу найдено».

Молчаливое «ничего не нашлось» здесь считается подозрением, а не фактом:
недосбор не проявляется как ошибка и иначе его нечем поймать.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from selectolax.parser import HTMLParser

_COUNTER_RE = re.compile(r"Всего по запросу найдено\s*[—-]\s*(\d+)")
_RANGE_RE = re.compile(r"На странице записи с\s*(\d+)\s+по\s*(\d+)", re.DOTALL)

_CAPTCHA_MARKER = "проверочный код"
_NO_DATA_MARKER = "Данных по запросу не обнаружено"
_THROTTLED_MARKER = "Информация временно недоступна"


class Verdict(Enum):
    """Во что портал разрешил превратить ответ."""

    #: Есть таблица выдачи — единственное состояние, из которого можно разбирать дела.
    LISTING = "listing"
    #: Есть текст «Данных по запросу не обнаружено». Честная пустота ИЛИ кривой
    #: запрос — различить нечем, см. §5. Всегда требует подтверждения.
    NO_DATA = "no_data"
    #: Суд с капчей не получил пары `captcha`+`captchaid` либо она не подошла.
    #: Отсутствующий код сервер трактует как неверный и говорит об этом прямо.
    CAPTCHA_GATE = "captcha_gate"
    #: «Информация временно недоступна». Не ошибка запроса и не пустота:
    #: продолжать обход нельзя, надо отступить.
    #:
    #: Чем это вызвано — по странице НЕ видно. Платформа отдаёт одну и ту же
    #: разметку и когда придерживает адрес за частые запросы (2 КСОЮ 19.08,
    #: фикстура `ksoyu_temporarily_unavailable`), и когда у суда не работает
    #: сам модуль делопроизводства (3 КСОЮ, картотека `g3`: три захода
    #: 19.08 дали ответ до байта одинаковый, при том что остальные три
    #: картотеки того же суда в тот же день отвечали выдачей). Отступать
    #: надо в обоих случаях, но «суд нас придержал» — это прочтение,
    #: а не факт со страницы.
    THROTTLED = "throttled"
    #: Портал выводит служебную диагностику вместо дел.
    PORTAL_ERROR = "portal_error"
    #: Форма сообщает, что не понимает параметры запроса картотеки.
    INVALID_QUERY_FORMAT = "invalid_query_format"
    #: Служебная страница ГАС с отказом типа B при HTTP 403.
    REQUEST_REFUSED_B = "request_refused_b"
    #: Отсутствие или ошибка идентификатора не доказывают неверное прочтение кода.
    CAPTCHA_UNCONFIRMED = "captcha_unconfirmed"
    #: Ответ вообще не похож ни на одно из известных состояний — новая вёрстка,
    #: страница WAF, ошибка платформы. Разбирать нельзя, нужна новая фикстура.
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class PageState:
    verdict: Verdict
    #: Счётчик «Всего по запросу найдено — N». None, если выдачи нет.
    total: int | None = None
    #: Диапазон записей на странице («с 1 по 25») — для сверки пагинации.
    shown_range: tuple[int, int] | None = None
    #: Размер страницы определяется формой выдачи.
    page_size: int = 25

    @property
    def is_listing(self) -> bool:
        return self.verdict is Verdict.LISTING

    @property
    def needs_confirmation(self) -> bool:
        """Пустая выдача подозрительна, пока её не подтвердил контрольный запрос."""
        return self.verdict is Verdict.NO_DATA


def classify(html: str, *, vnkod: bool = False, http_status: int | None = None) -> PageState:
    """Определить состояние страницы перечня."""
    tree = HTMLParser(html)

    if http_status == 403 and (
        "Данный запрос некорректен, просьба изменить параметры запроса (B)"
        in " ".join(tree.text(separator=" ").split())
    ):
        return PageState(verdict=Verdict.REQUEST_REFUSED_B)

    # Диагностика БД может быть вставлена внутрь неполной таблицы выдачи.
    if "pg_query():" in html and "pg_fetch_assoc()" in html:
        warnings = [node.next for node in tree.css("b") if node.text(strip=True) == "Warning"]
        warning_texts = [" ".join(node.text().split()) for node in warnings if node is not None]
        if any(text.startswith(": pg_query():") for text in warning_texts) and any(
            text.startswith(": pg_fetch_assoc() expects parameter 1 to be resource, boolean given")
            for text in warning_texts
        ):
            return PageState(verdict=Verdict.PORTAL_ERROR)

    if vnkod:
        empty = tree.css_first("#search_results h4")
        if (
            empty is not None
            and empty.text(strip=True) == "Данных по запросу не найдено."
            and tree.css_first("#resultTable table.law-case-table") is None
        ):
            return PageState(verdict=Verdict.NO_DATA, page_size=20)

    if vnkod and tree.css_first("#resultTable table.law-case-table") is not None:
        counter = tree.css_first("#search_results .lawcase-count")
        text = counter.text(separator=" ", strip=True) if counter is not None else ""
        total_match = _COUNTER_RE.search(text)
        range_match = _RANGE_RE.search(text)
        return PageState(
            verdict=Verdict.LISTING,
            total=int(total_match.group(1)) if total_match else None,
            shown_range=(
                (int(range_match.group(1)), int(range_match.group(2))) if range_match else None
            ),
            page_size=20,
        )

    if tree.css_first("table#tablcont") is not None:
        total_match = _COUNTER_RE.search(html)
        range_match = _RANGE_RE.search(html)
        return PageState(
            verdict=Verdict.LISTING,
            total=int(total_match.group(1)) if total_match else None,
            shown_range=(
                (int(range_match.group(1)), int(range_match.group(2))) if range_match else None
            ),
        )

    error = tree.css_first("#error")
    error_text = error.text() if error is not None else ""

    if _THROTTLED_MARKER in html:
        return PageState(verdict=Verdict.THROTTLED)
    if (
        "Неверный идентификатор проверочного кода или данные отсутствуют" in error_text
        or "Проверочный код отсутствует или повреждён" in error_text
    ):
        return PageState(verdict=Verdict.CAPTCHA_UNCONFIRMED)
    if (
        "pg_connect(): Unable to connect" in html
        or "====<br><b>QUERY:</b> select" in html
        or "FATAL ERROR LEVEL " in html
    ):
        return PageState(verdict=Verdict.PORTAL_ERROR)
    if _CAPTCHA_MARKER in error_text or _CAPTCHA_MARKER in html:
        return PageState(verdict=Verdict.CAPTCHA_GATE)
    if _NO_DATA_MARKER in error_text or _NO_DATA_MARKER in html:
        return PageState(verdict=Verdict.NO_DATA)
    content = tree.css_first("#content")
    if content is not None and " ".join(content.text(separator=" ").split()) == (
        "НЕВЕРНЫЙ ФОРМАТ ЗАПРОСА!"
    ):
        return PageState(verdict=Verdict.INVALID_QUERY_FORMAT)
    return PageState(verdict=Verdict.UNKNOWN)


class CompletenessError(RuntimeError):
    """Разобрано не столько строк, сколько обещал счётчик."""


def check_page_completeness(state: PageState, parsed_rows: int, page: int) -> None:
    """Сверить число разобранных строк с обещанием счётчика.

    Без этой сверки страница с изменившейся вёрсткой выглядит как страница
    с меньшим числом дел, и корпус недосчитается молча.
    """
    if not state.is_listing:
        raise CompletenessError(f"страница {page}: не выдача ({state.verdict.value})")
    if state.total is None:
        raise CompletenessError(f"страница {page}: есть таблица, но нет счётчика")

    expected = min(state.page_size, max(0, state.total - state.page_size * (page - 1)))
    if parsed_rows != expected:
        raise CompletenessError(
            f"страница {page}: разобрано {parsed_rows} строк, ожидалось {expected} "
            f"(всего по счётчику {state.total})"
        )
    if state.page_size == 20:
        start = state.page_size * (page - 1) + 1
        if expected <= 0 or state.shown_range != (start, start + expected - 1):
            raise CompletenessError(f"страница {page}: не совпадает диапазон записей")


_KIND_RE = re.compile(r"дела\s*-\s*(\w+)")


def listing_kind(html: str) -> str | None:
    """Какое ПРОИЗВОДСТВО портал считает показанным: «кассация», «апелляция»…

    Прямой признак подмены: с коротким `delo_id` (`5`, `4`) выдача приходит
    с тем же счётчиком и тем же набором дел, но озаглавлена «апелляция»,
    и колонка «Судебные акты» остаётся пустой.
    См. docs/delo-id-and-act-links.md.
    """
    match = _KIND_RE.search(html)
    return match.group(1).lower() if match else None


def suspect_wrong_delo_id(rows_with_links: int, total_rows: int) -> bool:
    """Полная страница без единой ссылки под осью публикации.

    Под этой осью ссылка обязана быть у КАЖДОЙ строки: дело попадает
    в выборку именно потому, что акт уже опубликован. Ни одной ссылки —
    значит запрос ушёл с `delo_id`, при котором портал считает выдачу
    апелляционной и колонку с актами не наполняет.

    Молчаливо собрать такой корпус — худший исход: счётчик сойдётся,
    реквизиты будут верны, а тексты окажутся недостижимы.
    """
    return total_rows > 0 and rows_with_links == 0
