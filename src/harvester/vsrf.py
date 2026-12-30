"""ВС РФ: тексты судебных актов и производства-«дела» (docs/vsrf.md).

Сайт ВС устроен иначе, чем ГАС «Правосудие», и проще:

* выдача лежит прямо в странице, в `<script id="__NEXT_DATA__">`
  (`props.pageProps.initialItemsData` — HTML строк, счётчик и признак
  последней страницы); скрытый `/api/` не нужен, и `robots.txt` его
  как раз закрывает;
* листание — параметр `page` в адресе, с нуля, по 20 строк;
* капчи нет, ответы в UTF-8.

Строки разбираются по подписям полей («Инстанция:», «Уникальный
идентификатор дела:»), а не по CSS-классам: у тех хеш-суффиксы
(`CaseStyle_case_item__dMbr2`), и меняются они при каждой выкладке сайта.

Акты экономической коллегии собираются вместе с другими актами ВС.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from selectolax.parser import HTMLParser, Node
from sqlalchemy import Engine, func, select, update
from sqlalchemy.dialects.postgresql import insert

from .config import Settings
from .config import settings as default_settings
from .db.schema import vsrf_act, vsrf_act_text, vsrf_claim, vsrf_window
from .db.store import save_raw_page
from .raw import RawStore

log = logging.getLogger("harvester.vsrf")

BASE = "https://www.vsrf.ru/lk/practice"
#: В сырье и в счётчиках запросов ВС живёт под этим именем.
DOMAIN = "www.vsrf.ru"

#: Виды судопроизводства. `ECONOMIC` — экономическая коллегия (СКЭС),
#: 511 166 актов на 18.10.2026; ещё около 150 тысяч её актов сайт отдаёт
#: под видом `ADMINISTRATIVE` (главы 24–25 АПК). Выдача берётся вся,
#: тексты СКЭС — только с `ECONOMIC_TEXTS_FROM` (см. `fetch_texts`).
CASE_TYPES = (
    "CIVIL",
    "CRIMINAL",
    "ADMINISTRATIVE",
    "ADMINISTRATIVE_INFRACTION",
    "DISCIPLINARY_DISPUTE",
    "ECONOMIC",
)

#: С какой даты акта качать PDF СКЭС. Замер 23.10.2026: PDF в сырье —
#: в среднем 56 КБ, текст — 3,3 тыс. знаков, так что 2020–2024 (199 тысяч
#: актов) — около 11 ГБ в S3 и 0,7 ГБ текста в базе. С 18.10 по 23.10
#: граница стояла на 2025 годе. Реквизиты собираются за всё время.
ECONOMIC_TEXTS_FROM = date(2020, 1, 1)

#: Откуда начинать окна. Проверено 03.10.2026: раньше актов нет.
START = date(2005, 1, 1)

#: ВС публикует с задержкой, поэтому свежие окна регулярно перепроверяются.
RECHECK_DAYS = 120

MAX_RUN_HOURS = 6.0

_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_DATE = re.compile(r"\b(\d{2})\.(\d{2})\.(\d{4})\b")


# --- разбор ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ListingPage:
    content: str
    total: int | None
    last: bool


def listing_page(html: str) -> ListingPage:
    """Достать выдачу из страницы. Нет выдачи — ошибка, а не «ноль актов»:
    иначе смена устройства сайта молча превратится в пустой корпус."""
    match = _NEXT_DATA.search(html)
    if match is None:
        raise ValueError("в странице нет __NEXT_DATA__ — сайт сменил устройство")
    items = json.loads(match.group(1))["props"]["pageProps"].get("initialItemsData")
    if items is None:
        raise ValueError("в странице нет выдачи (initialItemsData)")
    return ListingPage(
        content=items.get("content") or "",
        total=items.get("totalElements"),
        last=bool(items.get("last")),
    )


def _segments(node: Node) -> list[str]:
    """Текстовые ноды строки — только её собственные. `traverse()` из
    selectolax идёт и по следующим соседям узла: до 19.10.2026 в строку
    попадал текст всех строк ниже, и акт СКЭС без «По иску:» получал
    предмет соседнего административного дела."""
    texts = (" ".join(t.split()) for t in node.text(separator="\x00").split("\x00"))
    return [t for t in texts if t]


#: Подписи, у которых значение бывает в той же текстовой ноде:
#: «Номер дела 1-й инстанции: 2-3-235/2025».
_INLINE = ("Номер дела 1-й инстанции",)


def _fields(segments: list[str]) -> dict[str, str]:
    """Пары «подпись: значение». Подпись — сегмент, оканчивающийся
    двоеточием; значение — следующий. Двоеточие внутри значения
    («…Судья: О.В.Алексеева») подписью не считается."""
    fields: dict[str, str] = {}
    for i, segment in enumerate(segments):
        for label in _INLINE:
            if segment.startswith(label + ":") and segment != label + ":":
                fields.setdefault(label, segment.split(":", 1)[1].strip())
        if segment.endswith(":") and i + 1 < len(segments):
            value = segments[i + 1]
            if not value.endswith(":"):
                fields.setdefault(segment[:-1], value)
    return fields


def _subject(fields: dict[str, str]) -> str | None:
    """Предмет: «По иску:», «По заявлению:», «По жалобе:» — подпись зависит
    от вида дела, а смысл один."""
    for label, value in fields.items():
        if label.startswith("По "):
            return value
    return None


def _date(value: str | None) -> date | None:
    match = _DATE.search(value or "")
    if match is None:
        return None
    day, month, year = (int(x) for x in match.groups())
    return date(year, month, day)


def _items(content: str) -> list[Node]:
    return HTMLParser(content).css('div[class*="case_item__"]')


def _link(node: Node, prefix: str) -> tuple[str, str] | None:
    for anchor in node.css("a[href]"):
        href = anchor.attributes.get("href") or ""
        if href.startswith(prefix):
            return href[len(prefix) :].strip("/"), " ".join(anchor.text().split())
    return None


def _kad_link(item: Node) -> tuple[str, str] | None:
    """Ссылка в КАД у строки СКЭС: (номер арбитражного дела, текст ссылки).
    Номер — из параметра `number` адреса: `…/Kad/Card?number=А40-1%2F2025`."""
    from urllib.parse import parse_qs, urlsplit

    for anchor in item.css("a[href]"):
        href = anchor.attributes.get("href") or ""
        if "kad.arbitr.ru" in href:
            number = parse_qs(urlsplit(href).query).get("number", [None])[0]
            if number:
                return number.strip(), " ".join(anchor.text().split())
    return None


@dataclass(frozen=True, slots=True)
class ActRow:
    pdf_id: int
    #: Экономическая коллегия: PDF в `/stor_pdf_ec/`, вместо карточки ВС —
    #: ссылка в картотеку арбитражных судов. До 18.10.2026 такие строки
    #: только считались при сверке; теперь сохраняются (миграция 0017).
    #: Выдача «административных» дел на девять десятых из них и состоит.
    economic: bool
    number: str | None
    claim_id: str | None
    act_kind: str | None
    act_date: date | None
    instance: str | None
    subject: str | None
    collegium: str | None
    judge: str | None
    #: Номер арбитражного дела из ссылки в КАД — только у СКЭС.
    arbitr_number: str | None = None


def parse_acts(content: str) -> list[ActRow]:
    rows = []
    for item in _items(content):
        pdf = _link(item, "/lk/practice/stor_pdf/")
        economic = pdf is None
        if economic:
            pdf = _link(item, "/lk/practice/stor_pdf_ec/")
        if pdf is None:
            # Акт без файла: искать нечего. Не ошибка — но и не строка корпуса.
            continue
        claim = _link(item, "/lk/practice/claims/")
        kad = None if claim else _kad_link(item)
        segments = _segments(item)
        fields = _fields(segments)
        economic = economic or "экономическим спорам" in (fields.get("Судебная коллегия") or "")
        rows.append(
            ActRow(
                pdf_id=int(pdf[0]),
                economic=economic,
                # У СКЭС карточки ВС нет: номер производства ВС — текст
                # ссылки в КАД, а номер арбитражного дела — в самой ссылке.
                number=claim[1] if claim else (kad[1] if kad else None),
                claim_id=claim[0] if claim else None,
                arbitr_number=kad[0] if kad else None,
                act_kind=pdf[1] or None,
                act_date=next((d for d in map(_date, segments) if d), None),
                instance=fields.get("Инстанция"),
                subject=_subject(fields),
                collegium=fields.get("Судебная коллегия"),
                judge=fields.get("Судья-докладчик"),
            )
        )
    return rows


@dataclass(frozen=True, slots=True)
class ClaimRow:
    claim_id: str
    #: Арбитражное дело: вместо карточки ВС — ссылка в картотеку арбитражных
    #: судов. В выдаче КоАП таких 49 из 121 за сентябрь 2026 (дела по главе 25
    #: АПК). Как и у актов: при сверке считаются, в базу не попадают.
    economic: bool
    number: str | None
    received_date: date | None
    instance: str | None
    case_uid: str | None
    first_court: str | None
    first_case_number: str | None
    subject: str | None


def parse_claims(content: str) -> list[ClaimRow]:
    """Строки выдачи производств. Участников не берём: для связи с нашим
    корпусом нужен УИД, а ФИО — лишние персональные данные."""
    rows = []
    for item in _items(content):
        claim = _link(item, "/lk/practice/claims/")
        economic = claim is None
        if economic:
            claim = _link(item, "http://kad.arbitr.ru/") or _link(item, "https://kad.arbitr.ru/")
            if claim is None:
                continue
            # Ключ — номер производства ВС, а не ссылка: по одному арбитражному
            # делу в ВС бывает несколько производств, и по ссылке они
            # склеились бы (118 из 121 вместо 121).
            claim = ("kad:" + claim[1], claim[1])
        fields = _fields(_segments(item))
        rows.append(
            ClaimRow(
                claim_id=claim[0],
                economic=economic,
                number=claim[1] or None,
                received_date=_date(fields.get("Дата поступления")),
                instance=fields.get("Инстанция"),
                case_uid=fields.get("Уникальный идентификатор дела"),
                first_court=fields.get("Суд 1-й инстанции"),
                first_case_number=fields.get("Номер дела 1-й инстанции"),
                subject=_subject(fields),
            )
        )
    return rows


def pdf_text(content: bytes, *, layout: bool = False) -> str:
    """Текстовый слой PDF. Акты ВС — сканы с распознанным текстом поверх,
    и вынимается он целиком (docs/vsrf.md). Пустая строка — слоя нет:
    это кандидат на распознавание потом, а не «акта нет».

    `layout` — режим pypdf, собирающий слова по координатам на странице.
    Нужен PDF Конституционного Суда: набранный в ширину текст обычный режим
    режет посреди слова («суде й»). У ВС оба режима дают одно и то же,
    поэтому там остаётся прежний — и уже собранные тексты не расходятся
    с новыми.
    """
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    if layout:
        pages = (page.extract_text(extraction_mode="layout") or "" for page in reader.pages)
        # Режим воспроизводит вёрстку пробелами: выключка в ширину даёт
        # по пять пробелов между словами. Вёрстка не нужна, слова — нужны.
        text = "\n".join(" ".join(line.split()) for page in pages for line in page.splitlines())
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
    else:
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    # PostgreSQL не хранит NUL в text, а распознанный слой их иногда несёт.
    return text.replace("\x00", "")


# --- адреса ----------------------------------------------------------------


def _fmt(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def acts_url(case_type: str, start: date, end: date, page: int = 0) -> str:
    url = (
        f"{BASE}/acts?actDateFrom={_fmt(start)}&actDateTo={_fmt(end)}"
        f"&actDateExact=false&caseType={case_type}"
    )
    return url + (f"&page={page}" if page else "")


def claims_url(case_type: str, start: date, end: date, page: int = 0) -> str:
    """Только производства-«дела»: у них есть УИД. Жалобы — миллионы строк
    без УИД и без опубликованных актов, связать их надёжно нельзя."""
    url = (
        f"{BASE}/claims?registerDateExact=off&considerationDateExact=off&numberExact=true"
        f"&registerDateFrom={_fmt(start)}&registerDateTo={_fmt(end)}"
        f"&caseType={case_type}&claimType=CASE"
    )
    return url + (f"&page={page}" if page else "")


def pdf_url(pdf_id: int, economic: bool = False) -> str:
    return f"{BASE}/{'stor_pdf_ec' if economic else 'stor_pdf'}/{pdf_id}"


def months(start: date, end: date):
    current = start.replace(day=1)
    while current <= end:
        following = (current + timedelta(days=32)).replace(day=1)
        yield current, min(following - timedelta(days=1), end)
        current = following


# --- сбор ------------------------------------------------------------------


def _save_raw(engine: Engine, store: RawStore, response, kind: str) -> int:
    record = store.save(
        response.content,
        url=str(response.url),
        court_domain=DOMAIN,
        http_status=response.status_code,
        content_kind=kind,
        extension="pdf" if kind == "vsrf_act_pdf" else "html",
    )
    with engine.begin() as connection:
        return save_raw_page(connection, record)


def _store_acts(engine: Engine, case_type: str, rows: list[ActRow]) -> None:
    # Акт — один на PDF, даже если в выдаче он у двух производств: одна
    # вставка не может обновить одну строку дважды. ponytail: у такого акта
    # остаётся связь с одним производством из двух; отдельная таблица
    # связей — если объединённых дел окажется много.
    rows = list({row.pdf_id: row for row in rows}.values())
    if not rows:
        return
    values = [
        {
            "pdf_id": r.pdf_id,
            "number": r.number,
            "claim_id": r.claim_id,
            "act_kind": r.act_kind,
            "act_date": r.act_date,
            "case_type": case_type,
            "instance": r.instance,
            "subject": r.subject,
            "collegium": r.collegium,
            "judge": r.judge,
            "economic": r.economic,
            "arbitr_number": r.arbitr_number,
        }
        for r in rows
    ]
    statement = insert(vsrf_act).values(values)
    keep = (
        "number",
        "claim_id",
        "act_kind",
        "act_date",
        "instance",
        "subject",
        "collegium",
        "judge",
        "economic",
        "arbitr_number",
    )
    with engine.begin() as connection:
        connection.execute(
            statement.on_conflict_do_update(
                index_elements=["pdf_id"], set_={k: statement.excluded[k] for k in keep}
            )
        )


def _store_claims(engine: Engine, case_type: str, rows: list[ClaimRow]) -> None:
    rows = [row for row in rows if not row.economic]
    if not rows:
        return
    values = [
        {
            "claim_id": r.claim_id,
            "number": r.number,
            "received_date": r.received_date,
            "case_type": case_type,
            "instance": r.instance,
            "case_uid": r.case_uid,
            "first_court": r.first_court,
            "first_case_number": r.first_case_number,
            "subject": r.subject,
        }
        for r in rows
    ]
    statement = insert(vsrf_claim).values(values)
    keep = (
        "number",
        "received_date",
        "instance",
        "case_uid",
        "first_court",
        "first_case_number",
        "subject",
    )
    with engine.begin() as connection:
        connection.execute(
            statement.on_conflict_do_update(
                index_elements=["claim_id"], set_={k: statement.excluded[k] for k in keep}
            )
        )


def reparse(engine: Engine, raw_root, store, *, batch: int = 200) -> dict[str, int]:
    """Переразобрать выдачи из сырья и обновить строки актов и «дел».

    К сайту ВС не ходит. Страницы идут от старых к новым, так что
    последнее слово за свежей выдачей. Нужен после правки разбора
    (19.10.2026: строка подхватывала поля строк ниже).
    """
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import parse_qs, urlsplit

    import zstandard
    from sqlalchemy import text as sql

    from .archive import PREFIX_RAW

    result = {"pages": 0, "unread": 0}

    def load(row):
        local = raw_root / row.path
        try:
            blob = local.read_bytes() if local.exists() else store.get_bytes(PREFIX_RAW + row.path)
            return row, listing_page(zstandard.ZstdDecompressor().decompress(blob).decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 — одна страница не роняет проход
            log.warning("%s: %s", row.url, exc)
            return row, None

    pages = sql(
        "SELECT id, url, path FROM raw_page WHERE content_kind = 'vsrf_listing'"
        " AND id > :after ORDER BY id LIMIT :limit"
    )
    after = 0
    with ThreadPoolExecutor(4) as pool:
        while True:
            with engine.connect() as connection:
                rows = connection.execute(pages, {"after": after, "limit": batch}).all()
            if not rows:
                break
            after = rows[-1].id
            for row, page in pool.map(load, rows):
                if page is None:
                    result["unread"] += 1
                    continue
                url = urlsplit(row.url)
                source = "claims" if "/claims" in url.path else "acts"
                case_type = parse_qs(url.query)["caseType"][0]
                _, parse, store_rows, _ = SOURCES[source]
                store_rows(engine, case_type, parse(page.content))
                result["pages"] += 1
            log.info("переразобрано %d страниц, id до %d", result["pages"], after)
    return result


SOURCES = {
    # Строка выдачи — это пара «акт + производство»: один PDF бывает у двух
    # производств (объединённые дела: «ГКПИ04-1526», январь 2005), и по одному
    # номеру PDF строки склеивались — счёт не сходился никогда, а окно
    # делилось до дней. У экономической коллегии номера PDF свои.
    "acts": (
        acts_url,
        parse_acts,
        _store_acts,
        lambda r: (r.economic, r.pdf_id, r.claim_id),
    ),
    "claims": (claims_url, parse_claims, _store_claims, lambda r: r.claim_id),
}


def _collect(source, case_type, start, end, client, engine, store) -> tuple[dict, int | None]:
    build_url, parse, save, key = SOURCES[source]
    rows: dict = {}
    total = None
    page = 0
    while True:
        try:
            response = client.get(build_url(case_type, start, end, page))
        except RuntimeError:
            if rows:
                save(engine, case_type, list(rows.values()))
            raise
        _save_raw(engine, store, response, "vsrf_listing")
        try:
            listing = listing_page(response.text)
        except ValueError:
            if page == 0:
                raise
            # 04.10.2026: выдача «дел» за сентябрь 2005 на шестой странице
            # сказала «не последняя», а седьмая пришла оболочкой без выдачи.
            # За последней страницей — это конец; недостачу поймает сверка.
            return rows, total
        total = listing.total
        rows.update({key(row): row for row in parse(listing.content)})
        # Кончилась выдача — по признаку сайта или по пустой странице.
        # Наличие строк экономической коллегии не означает конец выдачи.
        if listing.last or not _items(listing.content):
            return rows, total
        page += 1


def _closed(source, case_type, start, end, client, engine, store) -> tuple[dict, bool]:
    """Окно, сверенное со счётчиком; не сошлось — пополам.

    Месячная выдача бывает несогласованной. 03.10.2026 выдача «дел» по КоАП
    за сентябрь обещала 121 строку и отдала 121, но три из них — дважды,
    на разных страницах: уникальных 118. Счётчики половин месяца в сумме
    дали ровно 118 и сошлись. То есть месячный счётчик считал повторы,
    а не терял строки. Плавают ли при этом границы страниц, по одному
    случаю не сказать; деление пополам годится для обоих объяснений.
    """
    rows, total = _collect(source, case_type, start, end, client, engine, store)
    if total is not None and len(rows) == total:
        return rows, True
    if start >= end:
        return rows, False
    middle = start + (end - start) // 2
    args = (client, engine, store)
    left, left_ok = _closed(source, case_type, start, middle, *args)
    right, right_ok = _closed(source, case_type, middle + timedelta(days=1), end, *args)
    return {**rows, **left, **right}, left_ok and right_ok


def _window_due(previous, window_from: date, window_to: date, today: date) -> bool:
    if previous is None or previous.window_to != window_to:
        return True
    if window_to < today - timedelta(days=RECHECK_DAYS):
        return False
    hours = 6 if window_from == today.replace(day=1) else 24
    return previous.done_at < datetime.now(UTC) - timedelta(hours=hours)


def _process_window(source, case_type, window_from, window_to, client, engine, store) -> int:
    rows, ok = _closed(source, case_type, window_from, window_to, client, engine, store)
    SOURCES[source][2](engine, case_type, list(rows.values()))
    if ok:
        statement = insert(vsrf_window).values(
            source=source,
            case_type=case_type,
            window_from=window_from,
            window_to=window_to,
            total=len(rows),
        )
        with engine.begin() as connection:
            connection.execute(
                statement.on_conflict_do_update(
                    index_elements=["source", "case_type", "window_from"],
                    set_={
                        "window_to": statement.excluded.window_to,
                        "total": statement.excluded.total,
                        "done_at": func.now(),
                    },
                )
            )
    else:
        log.warning(
            "%s %s %s: не сошлось со счётчиком, собрано %d — окно не закрыто",
            source,
            case_type,
            window_from,
            len(rows),
        )
    return sum(1 for row in rows.values() if source == "acts" or not row.economic)


def _run_listing_windows(tasks, known, client, engine, store, today, until, result, state=None):
    from .http import CourtOnCooldown, DailyCapReached

    unanswered = 0
    for source, kind, window_from, window_to, next_pair in tasks:
        if until is not None and time.monotonic() > until:
            return
        if not _window_due(known.get((source, kind, window_from)), window_from, window_to, today):
            continue
        if state is not None:
            if client.cooldown_left(DOMAIN) > 0:
                raise CourtOnCooldown(f"{DOMAIN}: ещё пауза")
            state.parent.mkdir(parents=True, exist_ok=True)
            temporary = state.with_suffix(".pending")
            temporary.write_text(" ".join(next_pair), encoding="utf-8")
            temporary.replace(state)
        try:
            result[source] += _process_window(
                source, kind, window_from, window_to, client, engine, store
            )
        except (CourtOnCooldown, DailyCapReached):
            raise
        except ValueError as exc:
            log.warning("%s %s %s: %s — окно не закрыто", source, kind, window_from, exc)
            continue
        except RuntimeError as exc:
            unanswered += 1
            if "не удалось получить ответ" not in str(exc) or unanswered >= 3:
                raise
            log.warning("%s %s %s: %s — окно не закрыто", source, kind, window_from, exc)
            continue
        unanswered = 0


def _known_listing_windows(engine):
    with engine.connect() as connection:
        return {
            (row.source, row.case_type, row.window_from): row
            for row in connection.execute(select(vsrf_window))
        }


def sweep_listing(
    source: str,
    client,
    engine: Engine,
    store: RawStore,
    *,
    start: date = START,
    today: date | None = None,
    until: float | None = None,
) -> int:
    """Пройти окна одного источника и закрыть только сверенные со счётчиком."""
    today = today or date.today()
    known = _known_listing_windows(engine)
    tasks = (
        (source, kind, window_from, window_to, None)
        for kind in CASE_TYPES
        if source == "acts" or kind != "ECONOMIC"
        for window_from, window_to in months(start, today)
    )
    result = {source: 0}
    _run_listing_windows(tasks, known, client, engine, store, today, until, result)
    return result[source]


def sweep_listings(
    client,
    engine: Engine,
    store: RawStore,
    *,
    start: date,
    until: float,
    state: Path,
    result: dict[str, int],
) -> None:
    """Сначала свежие месяцы всех разделов, затем более ранние."""
    pairs = [
        (source, kind)
        for source in ("acts", "claims")
        for kind in CASE_TYPES
        if source == "acts" or kind != "ECONOMIC"
    ]
    try:
        offset = pairs.index(tuple(state.read_text(encoding="utf-8").strip().split(" ")))
    except (OSError, ValueError):
        offset = 0
    ordered = pairs[offset:] + pairs[:offset]
    today = date.today()
    tasks = (
        (
            source,
            kind,
            window_from,
            window_to,
            pairs[(pairs.index((source, kind)) + 1) % len(pairs)],
        )
        for window_from, window_to in reversed(list(months(start, today)))
        for source, kind in ordered
    )
    _run_listing_windows(
        tasks, _known_listing_windows(engine), client, engine, store, today, until, result, state
    )


def fetch_texts(
    client, engine: Engine, store: RawStore, *, until: float | None = None, chunk: int = 200
) -> int:
    """Тексты актов из PDF, от свежего к старому. Очередь — `text_fetched_at
    IS NULL`, поэтому прерванный прогон продолжается сам."""
    import httpx

    fetched = 0
    refused = 0  # подряд: сколько PDF сайт не отдал
    while True:
        with engine.connect() as connection:
            pending = connection.execute(
                select(vsrf_act.c.pdf_id, vsrf_act.c.economic)
                .where(
                    vsrf_act.c.text_fetched_at.is_(None),
                    ~vsrf_act.c.economic | (vsrf_act.c.act_date >= ECONOMIC_TEXTS_FROM),
                )
                .order_by(vsrf_act.c.act_date.desc().nulls_last(), vsrf_act.c.pdf_id.desc())
                .limit(chunk)
            ).all()
        if not pending:
            return fetched
        for pdf_id, economic in pending:
            if until is not None and time.monotonic() > until:
                return fetched
            try:
                response = client.get(pdf_url(pdf_id, economic))
            except RuntimeError as exc:
                # Сайт упорно отвечает 5xx на один PDF. 05.10.2026 акт 2427584
                # отдавал 500, стоял в очереди первым — и девять часов каждый
                # прогон падал на нём, не взяв ни одного текста. Отмечаем
                # «брали» без строки текста: такие находятся запросом
                # `text_fetched_at IS NOT NULL` без пары в `vsrf_act_text`
                # и перепроходятся сбросом отметки. Пять отказов подряд —
                # уже не битый файл, а лежащий сайт: тогда падаем, не метя.
                refused += 1
                if refused >= 5:
                    raise
                if not isinstance(exc.__cause__, httpx.HTTPStatusError):
                    # Сеть, а не файл: 22.10.2026 сайт ВС то и дело не принимал
                    # соединение (ConnectTimeout), и каждый прогон падал на первом
                    # же сбое — за сутки 2 тысячи текстов вместо 20. Не метим:
                    # PDF остаётся в очереди и будет взят снова.
                    log.warning("%s: сайт не ответил (%s) — возьмём позже", pdf_id, exc.__cause__)
                    continue
                log.warning("%s: PDF не отдан (%s) — пропущен", pdf_id, exc.__cause__)
                with engine.begin() as connection:
                    connection.execute(
                        update(vsrf_act)
                        .where(vsrf_act.c.pdf_id == pdf_id)
                        .values(text_fetched_at=datetime.now().astimezone())
                    )
                continue
            refused = 0
            if not response.content.startswith(b"%PDF"):
                # Не PDF — не записываем ни текст, ни отметку: возьмём снова.
                log.warning("%s: вместо PDF пришло %d байт", pdf_id, len(response.content))
                continue
            raw_id = _save_raw(engine, store, response, "vsrf_act_pdf")
            try:
                text = pdf_text(response.content)
            except Exception as exc:  # noqa: BLE001 — один битый PDF не роняет сбор
                log.warning("%s: текст не вынут: %s", pdf_id, exc)
                text = ""
            statement = insert(vsrf_act_text).values(
                pdf_id=pdf_id, raw_page_id=raw_id, plain_text=text
            )
            with engine.begin() as connection:
                connection.execute(
                    statement.on_conflict_do_update(
                        index_elements=["pdf_id"],
                        set_={
                            "plain_text": statement.excluded.plain_text,
                            "raw_page_id": statement.excluded.raw_page_id,
                        },
                    )
                )
                connection.execute(
                    update(vsrf_act)
                    .where(vsrf_act.c.pdf_id == pdf_id)
                    .values(text_fetched_at=datetime.now().astimezone())
                )
            fetched += 1


def sweep(
    *,
    settings: Settings | None = None,
    only: str | None = None,
    start: date = START,
    max_hours: float = MAX_RUN_HOURS,
) -> dict[str, int]:
    """Один прогон: выдача актов, выдача «дел», затем тексты — до срока.

    Выдачи дешёвые (20 строк на запрос) и после первого прохода сводятся
    к перепроверке свежих месяцев; всё оставшееся время уходит на PDF.
    """
    from sqlalchemy import create_engine

    from .http import CourtClient, CourtOnCooldown, DailyCapReached

    settings = settings or default_settings
    engine = create_engine(settings.database_url)
    store = RawStore(settings.raw_root)
    until = time.monotonic() + max_hours * 3600
    result = {"acts": 0, "claims": 0, "texts": 0}

    with CourtClient(settings, bulk=True, keepalive_expiry=75) as client:
        try:
            if only == "listings":
                state = Path(os.environ.get("STATE_DIRECTORY", settings.raw_root))
                sweep_listings(
                    client,
                    engine,
                    store,
                    start=start,
                    until=until,
                    state=state / "vsrf-listings-next",
                    result=result,
                )
            for source in ("acts", "claims"):
                if only in (None, source):
                    result[source] = sweep_listing(
                        source, client, engine, store, start=start, until=until
                    )
            if only in (None, "texts"):
                result["texts"] = fetch_texts(client, engine, store, until=until)
        except CourtOnCooldown as exc:
            # Сайт попросил отойти. Прогон кончается чисто, следующий поднимет таймер.
            log.warning("ВС придержал: %s", exc)
        except DailyCapReached as exc:
            # Предохранитель 20 000 запросов в сутки на хост — штатный конец дня,
            # а не поломка: иначе тревога писала бы о нём каждые сутки.
            log.info("%s", exc)
    engine.dispose()
    return result
