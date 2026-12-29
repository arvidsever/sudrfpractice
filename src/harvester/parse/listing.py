"""Разбор страницы сплошного перечня (`name_op=r`) — §4 грамматики.

Опорная точка — ссылка на карточку (`name_op=case`): из её href надёжно
достаются `case_id` и `case_uid` независимо от вёрстки. Привязка остальных
ячеек — позиционная, ровно восемь колонок; смена вёрстки суда потребует
новой фикстуры, поэтому число колонок проверяется явно.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urljoin, urlparse

from selectolax.parser import HTMLParser, Node

from ..directories import AMUR
from ..guards import PageState, Verdict, check_page_completeness, classify
from ..models import ActLink, CaseRow, ListingPage

#: Восемь колонок: № дела, дата поступления, категория/стороны, судья,
#: дата решения, решение, дата вступления в силу, судебные акты.
COLUMN_COUNT = 8

_COL_RECEIPT = 1
_COL_ESSENCE = 2
_COL_JUDGE = 3
_COL_DECISION = 4
_COL_RESULT = 5
_COL_LEGAL_FORCE = 6


def _query_value(url: str, key: str) -> str | None:
    values = parse_qs(urlparse(url).query).get(key)
    return values[0] if values else None


def _cell_text(node: Node) -> str:
    return " ".join(node.text(separator=" ").split())


def _act_links(cell: Node, domain: str) -> list[ActLink]:
    links: list[ActLink] = []
    for anchor in cell.css("a"):
        href = anchor.attributes.get("href") or ""
        if "name_op=doc" not in href:
            continue
        number = _query_value(href, "number")
        if not number:
            continue
        raw_text_number = _query_value(href, "text_number")
        kind = anchor.attributes.get("TITLE") or anchor.attributes.get("title")
        links.append(
            ActLink(
                number=number,
                text_number=int(raw_text_number) if raw_text_number else 1,
                kind=kind or None,
                url=urljoin(f"https://{domain}/", href),
            )
        )
    return links


def parse_row(row: Node, domain: str) -> CaseRow | None:
    cells = row.css("td")
    if len(cells) < COLUMN_COUNT:
        return None

    anchor = None
    for candidate in cells[0].css("a"):
        href = candidate.attributes.get("href") or ""
        if "name_op=case" in href:
            anchor = candidate
            break
    if anchor is None:
        return None

    href = anchor.attributes.get("href") or ""
    number = " ".join(anchor.text().split())
    if not number:
        return None

    return CaseRow(
        case_number=number,
        receipt_date=_cell_text(cells[_COL_RECEIPT]) or None,
        essence=_cell_text(cells[_COL_ESSENCE]) or None,
        judge=_cell_text(cells[_COL_JUDGE]) or None,
        decision_date=_cell_text(cells[_COL_DECISION]) or None,
        result=_cell_text(cells[_COL_RESULT]) or None,
        legal_force_date=_cell_text(cells[_COL_LEGAL_FORCE]) or None,
        case_id=_query_value(href, "case_id"),
        case_uid=_query_value(href, "case_uid"),
        card_url=urljoin(f"https://{domain}/", href),
        act_links=_act_links(cells[COLUMN_COUNT - 1], domain),
    )


def _vnkod_row(row: Node, domain: str, expected: tuple[str, str], columns: int) -> CaseRow | None:
    cells = row.css("td")
    if len(cells) != columns:
        return None
    anchors = cells[0].css("a")
    if len(anchors) != 1:
        return None
    href = anchors[0].attributes.get("href") or ""
    parsed = urlparse(urljoin(f"https://{domain}/", href))
    query = parse_qs(parsed.query, keep_blank_values=True)
    if (
        parsed.scheme != "https"
        or parsed.netloc != domain
        or parsed.path != "/modules.php"
        or parsed.fragment
        or query.get("name") != ["sud_delo"]
        or query.get("name_op") != ["case"]
        or query.get("_deloId") != [expected[0]]
        or query.get("_new") != [expected[1]]
        or "_doc" in query
        or (
            "_id" in query
            if domain == AMUR
            else len(query.get("_id", [])) != 1 or not query["_id"][0]
        )
        or len(query.get("_uid", [])) != 1
        or not query["_uid"][0]
    ):
        return None
    number = _cell_text(anchors[0])
    if not number:
        return None
    links = []
    for anchor in cells[-1].css("a"):
        doc_href = anchor.attributes.get("href") or ""
        doc_url = urlparse(urljoin(f"https://{domain}/", doc_href))
        doc = parse_qs(doc_url.query, keep_blank_values=True)
        if (
            doc_url.scheme != "https"
            or doc_url.netloc != domain
            or doc_url.path != "/modules.php"
            or doc_url.fragment
            or doc.get("name") != ["sud_delo"]
            or doc.get("name_op") != ["case"]
            or doc.get("_id") != query.get("_id")
            or doc.get("_uid") != query["_uid"]
            or doc.get("_deloId") != query["_deloId"]
            or doc.get("_new") != query["_new"]
            or len(doc.get("_doc", [])) != 1
            or not re.fullmatch(r"[1-9][0-9]{0,8}", doc["_doc"][0])
        ):
            raise ValueError("ссылка на акт не соответствует карточке")
        links.append(
            ActLink(
                number=None,
                text_number=int(doc["_doc"][0]),
                kind=anchor.attributes.get("title"),
                url=doc_url.geturl(),
            )
        )
    if len({link.text_number for link in links}) != len(links):
        raise ValueError("повтор номера акта")
    return CaseRow(
        case_number=number,
        receipt_date=_cell_text(cells[_COL_RECEIPT]) or None,
        essence=_cell_text(cells[_COL_ESSENCE]) or None,
        judge=_cell_text(cells[_COL_JUDGE]) or None,
        decision_date=_cell_text(cells[_COL_DECISION]) or None,
        result=_cell_text(cells[_COL_RESULT]) or None,
        legal_force_date=None if columns == 7 else _cell_text(cells[_COL_LEGAL_FORCE]) or None,
        case_id=None if domain == AMUR else query["_id"][0],
        case_uid=query["_uid"][0],
        card_url=parsed.geturl(),
        act_links=links,
    )


def column_titles(html: str) -> list[str]:
    """Заголовки колонок — чтобы заметить смену вёрстки раньше, чем она испортит корпус."""
    table = HTMLParser(html).css_first("table#tablcont")
    if table is None:
        return []
    header = table.css_first("tr")
    if header is None:
        return []
    return [" ".join(cell.text(separator=" ").split()) for cell in header.css("th")]


def parse_listing(
    html: str,
    *,
    court_domain: str,
    cartoteka_id: str,
    page: int = 1,
    state: PageState | None = None,
    vnkod: bool = False,
) -> ListingPage:
    """Разобрать страницу перечня, сверив число строк со счётчиком.

    Всё, кроме `Verdict.LISTING`, — исключение: разбирать не-выдачу нельзя,
    иначе кривой запрос молча превратится в «дел нет».
    """
    state = state or classify(html, vnkod=vnkod)
    if state.verdict is not Verdict.LISTING:
        raise ValueError(f"страница не является выдачей: {state.verdict.value}")

    tree = HTMLParser(html)
    table = tree.css_first("#resultTable table.law-case-table" if vnkod else "table#tablcont")
    if table is None:
        raise ValueError("таблица выдачи не найдена")

    rows: list[CaseRow] = []
    if vnkod:
        from ..urls import vnkod_card_params

        if state.page_size != 20:
            raise ValueError("неверный размер страницы")
        headers = [cell.text(separator=" ", strip=True) for cell in table.css("thead tr td")]
        expected_headers = [
            "Номер дела",
            "Дата поступления",
            "Информация по делу",
            "Судья",
            "Дата решения",
            "Решение",
            "Дата вступления в законную силу",
            "Судебные акты",
        ]
        if court_domain == AMUR and len(headers) == 7:
            expected_headers.pop(_COL_LEGAL_FORCE)
        if headers != expected_headers:
            raise ValueError("неизвестные столбцы перечня")
        nodes = table.css("tbody tr")
        expected = vnkod_card_params(court_domain, cartoteka_id)
    else:
        nodes = table.css("tr")
    for node in nodes:
        parsed = (
            _vnkod_row(node, court_domain, expected, len(headers))
            if vnkod
            else parse_row(node, court_domain)
        )
        if parsed is not None:
            rows.append(parsed)

    check_page_completeness(state, len(rows), page)
    assert state.total is not None  # проверено в check_page_completeness

    return ListingPage(
        court_domain=court_domain,
        cartoteka_id=cartoteka_id,
        page=page,
        total=state.total,
        rows=rows,
    )
