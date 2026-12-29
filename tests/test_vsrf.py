"""ВС РФ: разбор выдачи и обход окнами.

Образцы — настоящие строки выдачи от 03.10.2026: два акта Апелляционной
коллегии и одно производство-«дело» с заменёнными участниками и судьёй.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from harvester.vsrf import listing_page, months, parse_acts, parse_claims

FIXTURES = Path(__file__).parent / "fixtures"


def _page(name: str):
    return listing_page((FIXTURES / name).read_text(encoding="utf-8"))


def test_listing_comes_from_next_data() -> None:
    page = _page("vsrf_acts.html")
    assert page.total == 2
    assert page.last is True


def test_page_without_listing_is_an_error_not_zero() -> None:
    """Сменись устройство сайта, пустая выдача молча стала бы «актов нет»."""
    with pytest.raises(ValueError):
        listing_page("<html><body>Электронная справочная</body></html>")


def test_act_row_is_read_by_labels() -> None:
    first, second = parse_acts(_page("vsrf_acts.html").content)

    assert first.pdf_id == 2566920
    assert first.number == "АПЛ26-207"
    assert first.claim_id == "19-37056469"
    assert first.act_kind == "Определение"
    assert first.act_date == date(2026, 9, 10)
    assert first.instance == "Апелляция"
    assert first.collegium == "Апелляционная коллегия"
    assert first.judge == "Зинченко И.Н."
    assert first.subject.startswith("о признании частично недействующими")
    assert second.number == "АПЛ26-204"


def test_claim_row_carries_what_links_it_to_our_corpus() -> None:
    """УИД и номер дела первой инстанции — ради них выдача «дел» и берётся.
    Двоеточие внутри значения («…Судья: …») подписью не считается."""
    (claim,) = parse_claims(_page("vsrf_claims.html").content)

    assert claim.claim_id == "12-37210385"
    assert claim.number == "85-КГ26-5-К1"
    assert claim.received_date == date(2026, 9, 30)
    assert claim.case_uid == "40RS0011-03-2025-000262-05"
    assert claim.first_case_number == "2-3-235/2025"
    assert claim.first_court.startswith("Козельский районный суд")
    assert "Судья" in claim.first_court
    assert claim.subject == "о признании недействительным пункта договора аренды земельного участка"


def test_months_cover_the_range_without_gaps() -> None:
    windows = list(months(date(2024, 1, 15), date(2024, 3, 10)))
    assert windows == [
        (date(2024, 1, 1), date(2024, 1, 31)),
        (date(2024, 2, 1), date(2024, 2, 29)),
        (date(2024, 3, 1), date(2024, 3, 10)),
    ]


class _Response:
    def __init__(self, text: str, url: str):
        self.text = text
        self.content = text.encode("utf-8")
        self.url = url
        self.status_code = 200


class _Client:
    """Отдаёт одну и ту же выдачу на любой запрос, считая запросы."""

    def __init__(self, text: str):
        self.text = text
        self.asked: list[str] = []

    def get(self, url: str):
        self.asked.append(url)
        return _Response(self.text, url)


def test_window_is_closed_only_when_it_matches_the_counter(db_settings, tmp_path) -> None:
    """Окно, где собрано меньше, чем обещал сайт, остаётся открытым и будет
    пройдено снова. Так же ловится недосбор у КСОЮ: сверкой со счётчиком."""
    from sqlalchemy import create_engine, func, select

    from harvester.db.schema import vsrf_act, vsrf_window
    from harvester.raw import RawStore
    from harvester.vsrf import sweep_listing

    engine = create_engine(db_settings.database_url)
    store = RawStore(tmp_path)
    honest = (FIXTURES / "vsrf_acts.html").read_text(encoding="utf-8")
    short = honest.replace('"totalElements": 2', '"totalElements": 3')

    window = {"start": date(2026, 9, 1), "today": date(2026, 9, 30)}
    sweep_listing("acts", _Client(short), engine, store, **window)
    with engine.connect() as connection:
        assert connection.execute(select(func.count()).select_from(vsrf_window)).scalar_one() == 0
        assert connection.execute(select(func.count()).select_from(vsrf_act)).scalar_one() == 2

    sweep_listing("acts", _Client(honest), engine, store, **window)
    with engine.connect() as connection:
        closed = connection.execute(select(func.count()).select_from(vsrf_window)).scalar_one()
    assert closed == 6, "все шесть видов судопроизводства за сентябрь сошлись со счётчиком"
    engine.dispose()


ECONOMIC_ROW = """
<div class="CaseStyle_case_item__x"><a href="http://kad.arbitr.ru/Kad/Card?number=А40-1%2F2025">
305-ЭС26-1</a><a href="/lk/practice/stor_pdf_ec/2570944">Определение</a><span>10.09.2026</span>
<span>Вид судопроизводства:</span><span>Административное судопроизводство</span>
<span>Судебная коллегия:</span><span>Судебная коллегия по экономическим спорам</span></div>
"""


def test_economic_collegium_is_kept_with_its_arbitration_number(db_settings, tmp_path) -> None:
    """Акты СКЭС идут в выдаче «административных» дел вперемешку с нашими.
    С 18.10.2026 они сохраняются: с пометкой, номером производства ВС и
    номером арбитражного дела из ссылки в КАД, — и входят в сверку."""
    import json

    from sqlalchemy import create_engine, func, select

    from harvester.db.schema import vsrf_act, vsrf_window
    from harvester.raw import RawStore
    from harvester.vsrf import sweep_listing

    ours = _page("vsrf_acts.html").content
    data = {
        "props": {
            "pageProps": {
                "initialItemsData": {
                    "content": ECONOMIC_ROW + ours,
                    "totalElements": 3,
                    "last": True,
                }
            }
        }
    }
    page = f'<script id="__NEXT_DATA__">{json.dumps(data, ensure_ascii=False)}</script>'

    engine = create_engine(db_settings.database_url)
    sweep_listing(
        "acts",
        _Client(page),
        engine,
        RawStore(tmp_path),
        start=date(2026, 9, 1),
        today=date(2026, 9, 30),
    )
    with engine.connect() as connection:
        kept = connection.execute(select(func.count()).select_from(vsrf_act)).scalar_one()
        closed = connection.execute(select(func.count()).select_from(vsrf_window)).scalar_one()
        ec = connection.execute(select(vsrf_act).where(vsrf_act.c.economic)).one()
    engine.dispose()

    assert kept == 3
    assert (ec.pdf_id, ec.number, ec.arbitr_number) == (2570944, "305-ЭС26-1", "А40-1/2025")
    assert closed == 6, "три строки на счётчик три — окно закрыто"

    from harvester.vsrf import pdf_url

    assert pdf_url(2570944, economic=True).endswith("/stor_pdf_ec/2570944")


def test_supreme_court_pages_are_utf8_and_gas_pages_cp1251() -> None:
    """Заголовком кодировку не объявляет ни ГАС, ни ВС. Прочитанная как cp1251,
    выдача ВС превратила номера в «РђРџР›26-18Р”», и у всех «дел» пропали УИД
    и даты — подписи полей не находились."""
    from harvester.http import Response

    word = "Инстанция:"
    vsrf = Response(
        url="https://www.vsrf.ru/lk/practice/claims", status_code=200, content=word.encode("utf-8")
    )
    gas = Response(
        url="https://5kas.sudrf.ru/modules.php", status_code=200, content=word.encode("cp1251")
    )
    assert vsrf.text == word
    assert gas.text == word


def test_long_claim_id_does_not_break_the_sweep(db_settings) -> None:
    """У дисциплинарных дел идентификатор карточки в 38 знаков; колонка
    на 32 уронила сбор «дел» на первой же странице."""
    from sqlalchemy import create_engine, select

    from harvester.db.schema import vsrf_claim
    from harvester.vsrf import ClaimRow, _store_claims

    long_id = "1-10-3F834369BAAB45BFB3E06A8E1E034938"
    engine = create_engine(db_settings.database_url)
    _store_claims(
        engine,
        "DISCIPLINARY_DISPUTE",
        [
            ClaimRow(
                claim_id=long_id,
                economic=False,
                number="ДК26-152",
                received_date=None,
                instance=None,
                case_uid=None,
                first_court=None,
                first_case_number=None,
                subject=None,
            )
        ],
    )
    with engine.connect() as connection:
        stored = connection.execute(select(vsrf_claim.c.claim_id)).scalar_one()
    engine.dispose()
    assert stored == long_id


def test_arbitration_claim_is_counted_but_not_kept() -> None:
    """В выдаче «дел» по КоАП за сентябрь 2026 — 49 арбитражных из 121:
    ссылка в картотеку арбитражных судов вместо карточки ВС. Без них сверка
    со счётчиком не сходилась, и окно не закрывалось."""
    from harvester.vsrf import parse_claims

    row = """<div class="CaseStyle_case_item__x">
        <a href="http://kad.arbitr.ru/Kad/Card?number=А40-252024%2F2022">303-АД26-1</a>
        <span>Дата поступления:</span><span>05.09.2026</span></div>"""
    (claim,) = parse_claims(row)

    assert claim.economic is True
    assert claim.claim_id == "kad:303-АД26-1", "ключ — номер производства ВС, не ссылка"


def test_unstable_paging_is_cured_by_a_narrower_window(db_settings, tmp_path) -> None:
    """Месячная выдача бывает несогласованной: за сентябрь 2026 по КоАП
    три строки пришли дважды, и месячный счётчик их так и считал. Окно,
    которое не сошлось, делится пополам по датам, пока половины не сойдутся."""
    import json
    import re as regex

    from sqlalchemy import create_engine, func, select

    from harvester.db.schema import vsrf_act, vsrf_window
    from harvester.raw import RawStore
    from harvester.vsrf import _items, sweep_listing

    first, second = (
        '<div class="CaseStyle_case_item__' + part
        for part in _page("vsrf_acts.html").content.split('<div class="CaseStyle_case_item__')[1:]
    )

    def page(content: str, total: int) -> str:
        data = {
            "props": {
                "pageProps": {
                    "initialItemsData": {"content": content, "totalElements": total, "last": True}
                }
            }
        }
        return f'<script id="__NEXT_DATA__">{json.dumps(data, ensure_ascii=False)}</script>'

    class Flaky:
        def get(self, url: str):
            start, end = regex.findall(r"actDate(?:From|To)=([\d.]+)", url)
            if "CIVIL" not in url:
                return _Response(page("", 0), url)
            if (start, end) == ("01.09.2026", "30.09.2026"):
                return _Response(page(first + first, 2), url)  # плывущая выдача
            if end == "15.09.2026":
                return _Response(page(first, 1), url)
            return _Response(page(second, 1), url)

    assert len(_items(first + second)) == 2
    engine = create_engine(db_settings.database_url)
    sweep_listing(
        "acts", Flaky(), engine, RawStore(tmp_path), start=date(2026, 9, 1), today=date(2026, 9, 30)
    )
    with engine.connect() as connection:
        kept = connection.execute(select(func.count()).select_from(vsrf_act)).scalar_one()
        civil = connection.execute(
            select(vsrf_window.c.total).where(vsrf_window.c.case_type == "CIVIL")
        ).scalar_one()
    engine.dispose()
    assert kept == 2, "обе строки собраны — по половинам месяца"
    assert civil == 2, "окно закрыто"


def test_one_act_shared_by_two_productions_closes_the_window(db_settings, tmp_path) -> None:
    """Один PDF у двух производств (объединённые дела, январь 2005):
    строки выдачи разные, акт — один. По номеру PDF они склеивались,
    счёт не сходился со счётчиком никогда, и окно делилось до дней."""
    import json

    from sqlalchemy import create_engine, func, select

    from harvester.db.schema import vsrf_act, vsrf_window
    from harvester.raw import RawStore
    from harvester.vsrf import sweep_listing

    first = _page("vsrf_acts.html").content.split('<div class="CaseStyle_case_item__')[1]
    twin = first.replace("/lk/practice/claims/19-37056469", "/lk/practice/claims/19-99999999")
    content = (
        '<div class="CaseStyle_case_item__' + first + '<div class="CaseStyle_case_item__' + twin
    )
    data = {
        "props": {
            "pageProps": {
                "initialItemsData": {"content": content, "totalElements": 2, "last": True}
            }
        }
    }
    page = f'<script id="__NEXT_DATA__">{json.dumps(data, ensure_ascii=False)}</script>'

    engine = create_engine(db_settings.database_url)
    sweep_listing(
        "acts",
        _Client(page),
        engine,
        RawStore(tmp_path),
        start=date(2026, 9, 1),
        today=date(2026, 9, 30),
    )
    with engine.connect() as connection:
        kept = connection.execute(select(func.count()).select_from(vsrf_act)).scalar_one()
        closed = connection.execute(select(func.count()).select_from(vsrf_window)).scalar_one()
    engine.dispose()
    assert kept == 1, "акт один"
    assert closed == 6, "но строк две, и окно сошлось со счётчиком"


def test_empty_shell_after_the_last_page_ends_the_listing(db_settings, tmp_path) -> None:
    """04.10.2026 страница «не последняя», а следующая — оболочка без выдачи.
    Это конец выдачи, а не повод ронять весь прогон: сбор ВС из-за одного
    окна стоял, и тексты не брались вовсе."""
    import json

    from sqlalchemy import create_engine, func, select

    from harvester.db.schema import vsrf_act, vsrf_window
    from harvester.raw import RawStore
    from harvester.vsrf import sweep_listing

    ours = _page("vsrf_acts.html").content
    data = {
        "props": {
            "pageProps": {"initialItemsData": {"content": ours, "totalElements": 2, "last": False}}
        }
    }
    first = f'<script id="__NEXT_DATA__">{json.dumps(data, ensure_ascii=False)}</script>'
    shell = '<script id="__NEXT_DATA__">{"props": {"pageProps": {}}}</script>'

    class Client:
        def get(self, url: str):
            return _Response(shell if "page=1" in url else first, url)

    engine = create_engine(db_settings.database_url)
    sweep_listing(
        "acts",
        Client(),
        engine,
        RawStore(tmp_path),
        start=date(2026, 9, 1),
        today=date(2026, 9, 30),
    )
    with engine.connect() as connection:
        kept = connection.execute(select(func.count()).select_from(vsrf_act)).scalar_one()
        closed = connection.execute(select(func.count()).select_from(vsrf_window)).scalar_one()
    engine.dispose()
    assert kept == 2
    assert closed == 6, "две строки на счётчик два — окна закрыты, прогон не упал"


def test_one_refused_pdf_does_not_block_the_queue(db_settings, tmp_path) -> None:
    """05.10.2026: один PDF отдавал 500 и стоял в очереди первым —
    сбор текстов простоял девять часов."""
    import httpx
    from sqlalchemy import create_engine, insert, select

    from harvester.db.schema import vsrf_act, vsrf_act_text
    from harvester.raw import RawStore
    from harvester.vsrf import fetch_texts

    engine = create_engine(db_settings.database_url)
    with engine.begin() as connection:
        for pdf_id in (1, 2):
            connection.execute(insert(vsrf_act).values(pdf_id=pdf_id, case_type="CIVIL"))

    class Client:
        def get(self, url):
            request = httpx.Request("GET", url)
            if url.endswith("/2"):  # очередь идёт от большего номера
                cause = httpx.HTTPStatusError(
                    "500", request=request, response=httpx.Response(500, request=request)
                )
                raise RuntimeError("не удалось получить ответ") from cause
            return httpx.Response(200, content=b"%PDF-broken", request=request)

    assert fetch_texts(Client(), engine, RawStore(tmp_path)) == 1
    with engine.connect() as connection:
        assert connection.execute(select(vsrf_act_text.c.pdf_id)).scalars().all() == [1]
        assert (
            connection.execute(
                select(vsrf_act.c.pdf_id).where(vsrf_act.c.text_fetched_at.is_(None))
            ).all()
            == []
        )


def test_one_unanswered_window_does_not_end_the_run(db_settings, tmp_path) -> None:
    """08.10.2026: разовые 502 и таймаут дважды роняли весь прогон выдач.
    Одно окно без ответа остаётся открытым; три подряд — сайт лежит."""
    import pytest
    from sqlalchemy import create_engine, func, select

    from harvester.db.schema import vsrf_window
    from harvester.raw import RawStore
    from harvester.vsrf import sweep_listing

    engine = create_engine(db_settings.database_url)
    honest = (FIXTURES / "vsrf_acts.html").read_text(encoding="utf-8")
    window = {"start": date(2026, 9, 1), "today": date(2026, 9, 30)}

    class Flaky(_Client):
        def __init__(self, text: str, failures: int):
            super().__init__(text)
            self.failures = failures

        def get(self, url: str):
            if self.failures:
                self.failures -= 1
                raise RuntimeError(f"{url}: не удалось получить ответ")
            return super().get(url)

    sweep_listing("acts", Flaky(honest, 1), engine, RawStore(tmp_path), **window)
    with engine.connect() as connection:
        closed = connection.execute(select(func.count()).select_from(vsrf_window)).scalar_one()
    assert closed == 5, "одно окно из шести осталось открытым, остальные собраны"

    # Следующий прогон после срока повторной сверки снова проверяет все окна.
    from datetime import UTC, datetime, timedelta

    with engine.begin() as connection:
        connection.execute(
            vsrf_window.update().values(done_at=datetime.now(UTC) - timedelta(days=2))
        )
    with pytest.raises(RuntimeError):
        sweep_listing("acts", Flaky(honest, 3), engine, RawStore(tmp_path), **window)
    engine.dispose()


def test_economic_texts_wait_for_their_date(db_settings, tmp_path) -> None:
    """PDF СКЭС качаются только с ECONOMIC_TEXTS_FROM: все 660 тысяч — сотни
    гигабайт в S3. Реквизиты при этом есть у всех."""
    import httpx
    from sqlalchemy import create_engine, insert

    from harvester.db.schema import vsrf_act
    from harvester.raw import RawStore
    from harvester.vsrf import fetch_texts

    engine = create_engine(db_settings.database_url)
    with engine.begin() as connection:
        connection.execute(
            insert(vsrf_act),
            [
                {
                    "pdf_id": 1,
                    "case_type": "ECONOMIC",
                    "economic": True,
                    "act_date": date(2019, 12, 31),
                },
                {
                    "pdf_id": 2,
                    "case_type": "ECONOMIC",
                    "economic": True,
                    "act_date": date(2026, 9, 1),
                },
                {
                    "pdf_id": 3,
                    "case_type": "CIVIL",
                    "economic": False,
                    "act_date": date(2010, 1, 1),
                },
            ],
        )
    asked = []

    class Client:
        def get(self, url):
            asked.append(url)
            return httpx.Response(200, content=b"not a pdf", request=httpx.Request("GET", url))

    import time

    # Не-PDF не отмечается взятым, и очередь крутится до срока — даём секунду.
    fetch_texts(Client(), engine, RawStore(tmp_path), until=time.monotonic() + 1, chunk=10)
    engine.dispose()
    assert sorted({u.rsplit("/", 2)[-2] + "/" + u.rsplit("/", 1)[-1] for u in asked}) == [
        "stor_pdf/3",
        "stor_pdf_ec/2",
    ]


def test_row_does_not_borrow_fields_from_the_rows_below() -> None:
    """19.10.2026: акт СКЭС без «По иску:» получал предмет следующей строки."""
    item = (
        '<div class="CaseStyle_case_item__x">'
        '<a href="/lk/practice/stor_pdf_ec/1">Определение</a>'
        "<span>Судебная коллегия:</span><span>Судебная коллегия по экономическим спорам</span>"
        "</div>"
        '<div class="CaseStyle_case_item__x">'
        '<a href="/lk/practice/stor_pdf/2">Решение</a>'
        "<span>По иску:</span><span>об оспаривании регламента</span>"
        "</div>"
    )
    economic, other = parse_acts(item)

    assert economic.subject is None
    assert other.subject == "об оспаривании регламента"


def test_reparse_rewrites_rows_from_raw_without_the_site(db_settings, tmp_path) -> None:
    """После правки разбора строки чинятся из сырья, а не новым обходом сайта."""
    import json

    from sqlalchemy import create_engine, select, update

    from harvester.db.schema import vsrf_act
    from harvester.raw import RawStore
    from harvester.vsrf import reparse, sweep_listing

    content = ECONOMIC_ROW + _page("vsrf_acts.html").content
    data = {
        "props": {
            "pageProps": {
                "initialItemsData": {"content": content, "totalElements": 3, "last": True}
            }
        }
    }
    page = f'<script id="__NEXT_DATA__">{json.dumps(data, ensure_ascii=False)}</script>'
    engine = create_engine(db_settings.database_url)
    sweep_listing(
        "acts",
        _Client(page),
        engine,
        RawStore(tmp_path),
        start=date(2026, 9, 1),
        today=date(2026, 9, 30),
    )
    with engine.begin() as connection:
        connection.execute(update(vsrf_act).where(vsrf_act.c.economic).values(subject="чужой"))

    result = reparse(engine, tmp_path, store=None)

    with engine.connect() as connection:
        subject = connection.execute(
            select(vsrf_act.c.subject).where(vsrf_act.c.economic)
        ).scalar_one()
    engine.dispose()
    assert result["unread"] == 0 and result["pages"] > 0
    assert subject is None


def test_network_failure_does_not_end_the_run_and_keeps_the_pdf(db_settings, tmp_path) -> None:
    """22.10.2026: сайт ВС то и дело не принимал соединение, и каждый прогон
    текстов падал на первом же сбое. Сбой сети — не вина файла: PDF не
    метится и берётся снова."""
    import httpx
    from sqlalchemy import create_engine, insert, select

    from harvester.db.schema import vsrf_act, vsrf_act_text
    from harvester.raw import RawStore
    from harvester.vsrf import fetch_texts

    engine = create_engine(db_settings.database_url)
    with engine.begin() as connection:
        for pdf_id in (1, 2):
            connection.execute(insert(vsrf_act).values(pdf_id=pdf_id, case_type="CIVIL"))
    failed_once = set()

    class Client:
        def get(self, url):
            request = httpx.Request("GET", url)
            if url.endswith("/2") and url not in failed_once:
                failed_once.add(url)
                raise RuntimeError("не удалось получить ответ") from httpx.ConnectTimeout("")
            return httpx.Response(200, content=b"%PDF-broken", request=request)

    assert fetch_texts(Client(), engine, RawStore(tmp_path)) == 2
    with engine.connect() as connection:
        assert sorted(connection.execute(select(vsrf_act_text.c.pdf_id)).scalars()) == [1, 2]
    engine.dispose()


@pytest.mark.parametrize("source", ["acts", "claims"])
@pytest.mark.parametrize(
    ("month", "saved_end", "age_hours", "should_check"),
    [
        (1, 31, 1, False),  # исторический месяц
        (1, 30, 1, True),  # граница даже исторического окна отличается
        (5, 31, 23, False),  # завершённый месяц сверили недавно
        (5, 31, 25, True),
        (5, None, None, True),  # окно ещё не закрывалось
        (6, 20, 5, False),  # текущий месяц сверили недавно
        (6, 20, 7, True),
        (6, 19, 1, True),  # окно расширилось с предыдущего запуска
    ],
)
def test_recent_listing_rechecks_only_when_due(
    source, month, saved_end, age_hours, should_check, monkeypatch
):
    """Перезапуск после тайм-аута не перечитывает только что сверенные окна."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from harvester import vsrf

    now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    saved = []
    if saved_end is not None:
        saved.append(
            SimpleNamespace(
                source=source,
                case_type="CIVIL",
                window_from=date(2026, month, 1),
                window_to=date(2026, month, saved_end),
                done_at=now - timedelta(hours=age_hours),
            )
        )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, statement):
            return saved

    class Engine:
        def connect(self):
            return Connection()

    calls = []

    def collect(source, case_type, start, end, *args):
        calls.append((source, case_type, start, end))
        return {}, False

    monkeypatch.setattr(vsrf, "datetime", Clock)
    monkeypatch.setattr(vsrf, "CASE_TYPES", ("CIVIL",))
    monkeypatch.setattr(vsrf, "_closed", collect)
    monkeypatch.setitem(vsrf.SOURCES, source, (None, None, lambda *args: None, None))
    vsrf.sweep_listing(
        source,
        None,
        Engine(),
        None,
        start=date(2026, month, 1),
        today=date(2026, 6, 20),
    )
    checked = any(call[2] == date(2026, month, 1) for call in calls)
    assert checked is should_check


def test_listings_resume_with_next_pair_after_timeout(monkeypatch, tmp_path):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from harvester import vsrf
    from harvester.http import CourtOnCooldown

    class Date(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 27)

    current = SimpleNamespace(window_to=date(2026, 12, 27), done_at=datetime.now(UTC))
    known = {("acts", "CIVIL", date(2026, 12, 1)): current}
    monkeypatch.setattr(vsrf, "date", Date)
    monkeypatch.setattr(vsrf, "CASE_TYPES", ("CIVIL", "ECONOMIC"))
    monkeypatch.setattr(vsrf, "_known_listing_windows", lambda engine: known)
    calls = []

    class Client:
        blocked = False

        def cooldown_left(self, host):
            return 60 if self.blocked else 0

    client = Client()

    def fail(source, kind, start, end, *args):
        calls.append((source, kind, start))
        client.blocked = True
        raise CourtOnCooldown("paused")

    monkeypatch.setattr(vsrf, "_process_window", fail)
    state = tmp_path / "next"
    kwargs = dict(start=date(2026, 11, 1), until=float("inf"), state=state)
    with pytest.raises(CourtOnCooldown):
        vsrf.sweep_listings(client, None, None, result={"acts": 0, "claims": 0}, **kwargs)
    assert calls == [("acts", "ECONOMIC", date(2026, 12, 1))]
    assert state.read_text() == "claims CIVIL"
    client.blocked = False
    with pytest.raises(CourtOnCooldown):
        vsrf.sweep_listings(client, None, None, result={"acts": 0, "claims": 0}, **kwargs)
    assert calls[-1] == ("claims", "CIVIL", date(2026, 12, 1))
    assert state.read_text() == "acts CIVIL"
    with pytest.raises(CourtOnCooldown):
        vsrf.sweep_listings(client, None, None, result={"acts": 0, "claims": 0}, **kwargs)
    assert state.read_text() == "acts CIVIL"


def test_collect_saves_rows_before_second_page_failure(monkeypatch):
    from types import SimpleNamespace

    from harvester import vsrf

    saved = []
    row = SimpleNamespace(pdf_id=123)
    monkeypatch.setattr(vsrf, "_save_raw", lambda *args: None)
    monkeypatch.setattr(
        vsrf, "listing_page", lambda text: SimpleNamespace(total=2, content="x", last=False)
    )
    monkeypatch.setattr(vsrf, "_items", lambda content: [1])
    monkeypatch.setitem(
        vsrf.SOURCES,
        "acts",
        (
            lambda *args: "url",
            lambda html: [row],
            lambda engine, kind, rows: saved.extend(rows),
            lambda item: item.pdf_id,
        ),
    )

    class Client:
        calls = 0

        def get(self, url):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("network")
            return _Response("page", url)

    with pytest.raises(RuntimeError, match="network"):
        vsrf._collect("acts", "CIVIL", date(2026, 1, 1), date(2026, 1, 31), Client(), None, None)
    assert saved == [row]


def test_listings_process_recent_month_first_and_keep_counts(monkeypatch, tmp_path):
    from harvester import vsrf
    from harvester.http import CourtOnCooldown

    class Date(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 27)

    class Client:
        def cooldown_left(self, host):
            return 0

    calls = []

    def process(source, kind, start, end, *args):
        calls.append((source, kind, start))
        if len(calls) == 4:
            raise CourtOnCooldown("paused")
        return 2

    monkeypatch.setattr(vsrf, "date", Date)
    monkeypatch.setattr(vsrf, "CASE_TYPES", ("CIVIL", "ECONOMIC"))
    monkeypatch.setattr(vsrf, "_known_listing_windows", lambda engine: {})
    monkeypatch.setattr(vsrf, "_process_window", process)
    result = {"acts": 0, "claims": 0}
    with pytest.raises(CourtOnCooldown):
        vsrf.sweep_listings(
            Client(),
            None,
            None,
            start=date(2026, 11, 1),
            until=float("inf"),
            state=tmp_path / "next",
            result=result,
        )
    assert calls == [
        ("acts", "CIVIL", date(2026, 12, 1)),
        ("acts", "ECONOMIC", date(2026, 12, 1)),
        ("claims", "CIVIL", date(2026, 12, 1)),
        ("acts", "CIVIL", date(2026, 11, 1)),
    ]
    assert result == {"acts": 4, "claims": 2}
