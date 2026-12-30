"""КАД: разбор выдачи, отбор актов, окна поиска и документы — без сети."""

from __future__ import annotations

import errno
import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, func, select

from harvester.kad import (
    CardNotFound,
    CardServerError,
    _ms_date,
    fetch_docs,
    parse_search,
    sweep_search,
    wanted,
)

ROW = """
<tr><td class="num"><div class="b-container"><div class="civil" title="{day} 0:00:00">
<span>{day}</span></div><a href="https://kad.arbitr.ru/Card/{case_id}" class="num_case">
 {number} </a></div></td><td class="court"><div class="b-container">
<div class="judge" title="Иванова А. А.">Иванова А. А.</div></div></td>
<td class="plaintiff">Петров Пётр Петрович, ИНН 000000000000</td></tr>
"""


def page(total: int, rows: list[tuple[str, str, str]]) -> str:
    body = "".join(ROW.format(case_id=c, number=n, day=d) for c, n, d in rows)
    return f'<table>{body}</table><input type="hidden" id="documentsTotalCount" value="{total}" />'


def uid(i: int) -> str:
    return f"{i:08d}-0000-0000-0000-000000000000"


def test_search_row_keeps_case_but_not_sides() -> None:
    rows, total = parse_search(page(1, [(uid(1), "СИП-918/2026", "30.09.2026")]))
    assert total == 1
    row = rows[0]
    assert (row.case_id, row.number, row.case_kind) == (uid(1), "СИП-918/2026", "civil")
    assert row.registration_date == date(2026, 9, 30) and row.judge == "Иванова А. А."
    assert "Петров" not in repr(row), "стороны с ИНН не берём"


def test_fragment_without_table_wrapper_is_parsed() -> None:
    """КАД отдаёт содержимое таблицы без обёртки <table> — строки всё равно берём."""
    html = (Path(__file__).parent / "fixtures" / "kad_search_fragment.html").read_text("utf-8")
    assert "<table" not in html, "фикстура — именно фрагмент, а не полная страница"
    rows, total = parse_search(html)
    assert (total, len(rows)) == (3, 3)
    assert rows[0].number == "А56-153/2023" and rows[0].judge == "Виноградова Л. В."
    assert rows[0].registration_date == date(2023, 1, 3)


def test_ms_date_parses_both_formats() -> None:
    iso = _ms_date("2026-10-06T12:42:52")
    assert iso is not None and iso.year == 2026 and iso.month == 10
    ms = _ms_date("/Date(1767225600000)/")
    assert ms is not None and ms.tzinfo is not None
    assert _ms_date(None) is None
    assert _ms_date("garbage") is None


def test_only_final_acts_and_useful_rulings_are_wanted() -> None:
    assert wanted("Решения и постановления", "Постановление суда кассационной инстанции", "a.pdf")
    assert wanted("Определение", "О прекращении производства по делу", "a.pdf")
    assert not wanted("Определение", "О принятии кассационной жалобы к производству", "a.pdf")
    assert not wanted("Определение", "Об оставлении искового заявления без движения", "a.pdf")
    assert not wanted(
        "Прочие судебные документы", "Резолютивная часть решения суда первой инстанции", "a.pdf"
    )
    assert not wanted("Решения и постановления", "Решение суда первой инстанции", ""), "нет файла"


def test_sweep_reserves_time_for_each_stage(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from harvester import kad
    from harvester.config import Settings

    deadlines = {}

    def record(name):
        def run(*args, until):
            deadlines[name] = until
            return 1

        return run

    monkeypatch.setattr(kad, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(kad, "KadSession", lambda _: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(kad, "sweep_search", record("search"))
    monkeypatch.setattr(kad, "fetch_docs", record("docs"))
    monkeypatch.setattr(kad, "fetch_texts", record("texts"))
    settings = Settings(database_url="sqlite://", raw_root=tmp_path)

    assert kad.sweep(settings=settings, max_hours=6) == {"search": 1, "docs": 1, "texts": 1}
    assert deadlines == {"search": 7300.0, "docs": 14500.0, "texts": 21700.0}

    for stage in ("search", "docs", "texts"):
        deadlines.clear()
        kad.sweep(settings=settings, max_hours=6, only=stage)
        assert deadlines == {stage: 21700.0}


def test_texts_retry_only_next_sweep_when_pdf_or_text_is_missing(monkeypatch, tmp_path) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from harvester import kad, vsrf
    from harvester.db.schema import kad_case, kad_doc, kad_doc_text
    from harvester.raw import RawStore

    case_id = uid(1)
    engine = create_engine("sqlite://")
    for table in (kad_case, kad_doc, kad_doc_text):
        table.create(engine)
    documents = {"missing": None, "broken": b"broken", "empty": b"empty", "good": b"good"}
    with engine.begin() as connection:
        connection.execute(
            kad_case.insert().values(case_id=case_id, number="СИП-1/2026", court_tag="SIP")
        )
        connection.execute(
            kad_doc.insert(),
            [
                {
                    "doc_id": doc_id,
                    "case_id": case_id,
                    "instance_id": uid(2),
                    "court_tag": "SIP",
                    "wanted": True,
                    "publish_date": datetime(2026, 1, day, tzinfo=UTC),
                    "file_name": "act.pdf",
                }
                for day, doc_id in zip(range(4, 0, -1), documents, strict=True)
            ],
        )

    requested = []

    def pdf(case_id, doc_id, file_name):
        requested.append(doc_id)
        return documents[doc_id]

    def pdf_text(body, *, layout):
        if body == b"broken":
            raise ValueError("битый PDF")
        if body == b"empty":
            return " \n"
        return "Текст судебного акта"

    monkeypatch.setattr(kad, "_save_raw", lambda *args: None)
    monkeypatch.setattr(vsrf, "pdf_text", pdf_text)
    session = SimpleNamespace(pdf=pdf)
    store = RawStore(tmp_path)

    assert kad.fetch_texts(session, engine, store) == 1
    assert requested == ["missing", "broken", "empty", "good"]
    with engine.connect() as connection:
        rows = connection.execute(select(kad_doc.c.doc_id, kad_doc.c.text_fetched_at))
        fetched = dict(rows.all())
        assert fetched["missing"] is fetched["broken"] is fetched["empty"] is None
        assert fetched["good"] is not None
        text = connection.execute(select(kad_doc_text.c.doc_id, kad_doc_text.c.plain_text)).one()
        assert text == ("good", "Текст судебного акта")

    documents["missing"] = b"good"
    requested.clear()
    assert kad.fetch_texts(session, engine, store) == 1
    assert requested == ["missing", "broken", "empty"]
    engine.dispose()


class _Response:
    def __init__(self, text: str):
        self.text, self.content, self.url, self.status_code = text, text.encode(), "u", 200


class FakeSession:
    """Выдача: 1 500 дел за месяц — больше потолка, и окно делится."""

    def __init__(self, cases: dict[date, int]):
        self.cases = cases  # день регистрации → сколько дел
        self.asked = 0

    def search(self, court, start, end, page_number=1):
        self.asked += 1
        days = [d for d in sorted(self.cases) if start <= d <= end]
        rows = [
            (uid(d.toordinal() * 1000 + i), f"А40-{i}/2026", f"{d:%d.%m.%Y}")
            for d in days
            for i in range(self.cases[d])
        ]
        chunk = rows[(page_number - 1) * 25 : page_number * 25]
        return _Response(page(len(rows), chunk) if court == "FASMO" else page(0, []))


def test_window_over_the_cap_is_split_and_closed(db_settings, tmp_path) -> None:
    from harvester.db.schema import kad_case, kad_window
    from harvester.raw import RawStore

    engine = create_engine(db_settings.database_url)
    session = FakeSession({date(2026, 1, 5): 700, date(2026, 1, 25): 800})
    sweep_search(
        session, engine, RawStore(tmp_path), start=date(2026, 1, 1), today=date(2026, 1, 31)
    )
    with engine.connect() as connection:
        cases = connection.execute(select(func.count()).select_from(kad_case)).scalar_one()
        window = connection.execute(
            select(kad_window).where(kad_window.c.court_tag == "FASMO")
        ).one()
    engine.dispose()
    assert cases == 1500
    assert (window.window_from, window.total) == (date(2026, 1, 1), 1500)


def test_documents_of_our_instances_only(db_settings) -> None:
    from harvester.db.schema import kad_case, kad_doc

    engine = create_engine(db_settings.database_url)
    with engine.begin() as connection:
        connection.execute(
            kad_case.insert().values(case_id=uid(1), number="А40-1/2025", court_tag="FASMO")
        )

    instances = [
        {"Id": "first", "InstanceLevel": 1, "Court": {"Tag": "MSK"}},
        {"Id": "cass", "InstanceLevel": 3, "Court": {"Tag": "FASMO"}},
    ]
    docs = {
        "Result": {
            "PagesCount": 1,
            "Items": [
                {
                    "Id": "d1",
                    "IsAct": True,
                    "DocumentTypeName": "Определение",
                    "ContentTypes": ["О принятии кассационной жалобы к производству"],
                    "FileName": "a.pdf",
                    "PublishDate": "/Date(1767225600000)/",
                },
                {
                    "Id": "d2",
                    "IsAct": True,
                    "DocumentTypeName": "Решения и постановления",
                    "ContentTypes": ["Постановление суда кассационной инстанции"],
                    "FinishInstance": 1,
                    "FileName": "b.pdf",
                    "PublishDate": "/Date(1770000000000)/",
                },
                {"Id": "d3", "IsAct": False, "DocumentTypeName": "Кассационная жалоба"},
            ],
        }
    }

    class Session:
        asked: list[str] = []

        def card_instances(self, case_id):
            return instances

        def docs(self, instance_id, case_id, page_number=1):
            self.asked.append(instance_id)
            return _Response(json.dumps(docs))

    session = Session()
    assert fetch_docs(session, engine) == 2
    assert session.asked == ["cass"], "первая инстанция — не наш суд"
    with engine.connect() as connection:
        rows = {r.doc_id: r for r in connection.execute(select(kad_doc))}
    engine.dispose()
    assert set(rows) == {"d1", "d2"}
    assert rows["d2"].wanted and rows["d2"].finish_instance and not rows["d1"].wanted
    assert rows["d2"].publish_date.year == 2026
    assert fetch_docs(session, engine) == 0, "документы взяты, а инстанция закончилась"


def test_documents_without_id_are_skipped(db_settings) -> None:
    """Акты без идентификатора (пустой `Id`) не ломают вставку
    дублированием ключа и не попадают в базу."""
    from harvester.db.schema import kad_case, kad_doc

    engine = create_engine(db_settings.database_url)
    with engine.begin() as connection:
        connection.execute(
            kad_case.insert().values(case_id=uid(2), number="А40-2/2025", court_tag="FASMO")
        )

    instances = [{"Id": "cass", "InstanceLevel": 3, "Court": {"Tag": "FASMO"}}]
    docs = {
        "Result": {
            "PagesCount": 1,
            "Items": [
                {
                    "Id": "",
                    "IsAct": True,
                    "DocumentTypeName": "Определение",
                    "ContentTypes": ["О принятии"],
                    "FileName": None,
                },
                {
                    "Id": "",
                    "IsAct": True,
                    "DocumentTypeName": "Определение",
                    "ContentTypes": ["О назначении"],
                    "FileName": None,
                },
                {
                    "Id": "d1",
                    "IsAct": True,
                    "DocumentTypeName": "Решения и постановления",
                    "ContentTypes": ["Постановление"],
                    "FileName": "b.pdf",
                    "PublishDate": "/Date(1770000000000)/",
                    "FinishInstance": 1,
                },
            ],
        }
    }

    class Session:
        def card_instances(self, case_id):
            return instances

        def docs(self, instance_id, case_id, page_number=1):
            return _Response(json.dumps(docs))

    session = Session()
    assert fetch_docs(session, engine) == 1
    with engine.connect() as connection:
        rows = [r.doc_id for r in connection.execute(select(kad_doc))]
    engine.dispose()
    assert rows == ["d1"]


def test_card_404_is_distinguished_from_block_and_other_statuses(monkeypatch) -> None:
    from types import SimpleNamespace

    import httpx
    import pytest

    from harvester.http import CourtOnCooldown
    from harvester.kad import HOST, CardNotFound, KadSession

    class HttpClient:
        def __init__(self, **kwargs):
            self.response = responses.pop(0)

        def get(self, url):
            return self.response

        def close(self):
            pass

    responses = [
        SimpleNamespace(status_code=404, text="Not Found"),
        SimpleNamespace(status_code=500, text="Internal Server Error", headers={}),
        SimpleNamespace(
            status_code=500, text="Internal Server Error", headers={"Retry-After": "10"}
        ),
        SimpleNamespace(
            status_code=500, text="Internal Server Error", headers={"Retry-After": "600"}
        ),
        SimpleNamespace(status_code=404, text="Доступ заблокирован"),
        SimpleNamespace(status_code=451, text="Доступ заблокирован"),
        SimpleNamespace(status_code=429, text="Too Many Requests", headers={"Retry-After": "600"}),
    ]
    monkeypatch.setattr(httpx, "Client", HttpClient)
    session = object.__new__(KadSession)
    session._jar = httpx.Cookies()
    backoffs = []
    session.client = SimpleNamespace(
        _throttle=lambda host: None,
        _requests_today={},
        _rotate=lambda: None,
        cooldown_left=lambda host: 0,
        back_off=lambda *args: backoffs.append(args),
        settings=SimpleNamespace(
            source_addresses=(),
            request_timeout_seconds=1,
            daily_request_cap=10,
            cooldown_seconds=60,
        ),
    )

    with pytest.raises(CardNotFound):
        session.card_instances(uid(1))
    with pytest.raises(CardServerError):
        session.card_instances(uid(1))
    with pytest.raises(CourtOnCooldown):
        session.card_instances(uid(1))
    with pytest.raises(CourtOnCooldown):
        session.card_instances(uid(1))
    for _ in range(2):
        with pytest.raises(RuntimeError) as error:
            session.card_instances(uid(1))
        assert not isinstance(error.value, CardNotFound)
    with pytest.raises(CourtOnCooldown):
        session.card_instances(uid(1))
    assert backoffs == [
        (HOST, 60, "HTTP 500 Retry-After"),
        (HOST, 600, "HTTP 500 Retry-After"),
        (HOST, 600, "HTTP 429"),
    ]


def test_browser_and_card_count_share_cooldown_and_daily_cap() -> None:
    from types import SimpleNamespace

    import httpx
    import pytest

    from harvester.http import CourtOnCooldown, DailyCapReached
    from harvester.kad import KadSession

    session = object.__new__(KadSession)
    session._jar = httpx.Cookies()
    state = {"cooldown": 1}
    session.client = SimpleNamespace(
        cooldown_left=lambda host: state["cooldown"],
        _throttle=lambda host: None,
        _requests_today={},
        settings=SimpleNamespace(daily_request_cap=1),
    )
    with pytest.raises(CourtOnCooldown):
        session._count()
    state["cooldown"] = 0
    session._count()
    with pytest.raises(DailyCapReached):
        session.card_instances(uid(1))


def test_pdf_retry_after_stops_next_stage_requests() -> None:
    import time
    from types import SimpleNamespace

    import pytest

    from harvester.http import CourtOnCooldown
    from harvester.kad import KadSession

    session = object.__new__(KadSession)
    session._playwright_timeout = TimeoutError
    session._refreshed = time.monotonic()
    pause = {}
    session.client = SimpleNamespace(
        settings=SimpleNamespace(cooldown_seconds=60, daily_request_cap=10),
        _requests_today={},
        _throttle=lambda host: None,
        cooldown_left=lambda host: pause.get(host, 0),
        back_off=lambda host, seconds, reason: pause.update({host: seconds}),
    )
    response = SimpleNamespace(status=429, headers={"retry-after": "600"})
    route = SimpleNamespace(fetch=lambda: response, fulfill=lambda **kwargs: None)
    session._page = SimpleNamespace(goto=lambda *a, **kw: session._capture_pdf(route))
    with pytest.raises(CourtOnCooldown):
        session.pdf(uid(1), uid(2), "act.pdf")
    assert pause == {"kad.arbitr.ru": 600}
    with pytest.raises(CourtOnCooldown):
        session.card_instances(uid(3))


def test_pdf_timeout_aborts_route_and_retries_with_throttle(monkeypatch) -> None:
    import time
    from types import SimpleNamespace

    from harvester import kad

    class Timeout(Exception):
        pass

    session = object.__new__(kad.KadSession)
    session._playwright_timeout = Timeout
    session._refreshed = time.monotonic()
    counts, sleeps, aborted, fulfilled = [], [], [], []
    session.client = SimpleNamespace(
        settings=SimpleNamespace(daily_request_cap=10),
        _requests_today={},
        _throttle=lambda host: counts.append(host),
        cooldown_left=lambda host: 0,
    )
    monkeypatch.setattr(kad.time, "sleep", sleeps.append)

    def goto(*args, **kwargs):
        def fetch():
            if len(counts) < 3:
                raise Timeout("fetch timed out")
            return SimpleNamespace(status=200, body=lambda: b"%PDF recovered")

        session._capture_pdf(
            SimpleNamespace(
                fetch=fetch,
                abort=lambda: aborted.append(True),
                fulfill=lambda **kw: fulfilled.append(kw),
            )
        )

    session._page = SimpleNamespace(goto=goto, wait_for_timeout=lambda ms: None)
    assert session.pdf(uid(1), uid(2), "act.pdf") == b"%PDF recovered"
    assert len(counts) == 3
    assert sleeps == [30, 60]
    assert len(aborted) == 2 and len(fulfilled) == 1
    assert sum(session.client._requests_today.values()) == 3


def test_pdf_timeout_on_last_wait_is_retried(monkeypatch) -> None:
    import time
    from types import SimpleNamespace

    import pytest

    from harvester import kad

    class Timeout(Exception):
        pass

    session = object.__new__(kad.KadSession)
    session._playwright_timeout = Timeout
    session._refreshed = time.monotonic()
    session.client = SimpleNamespace(
        settings=SimpleNamespace(daily_request_cap=10),
        _requests_today={},
        _throttle=lambda host: None,
        cooldown_left=lambda host: 0,
    )
    monkeypatch.setattr(kad.time, "sleep", lambda seconds: None)
    waits = []

    def wait(ms):
        waits.append(ms)
        if len(waits) % 30 == 0:

            def fetch():
                raise Timeout("fetch timed out")

            session._capture_pdf(SimpleNamespace(fetch=fetch, abort=lambda: None))

    session._page = SimpleNamespace(goto=lambda *a, **kw: None, wait_for_timeout=wait)
    with pytest.raises(kad.PdfTimeout):
        session.pdf(uid(1), uid(2), "act.pdf")
    assert len(waits) == 90
    assert sum(session.client._requests_today.values()) == 3


def test_pdf_timeout_exhaustion_stops_after_three_consecutive_documents(tmp_path) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import pytest

    from harvester import kad
    from harvester.db.schema import kad_case, kad_doc, kad_doc_text
    from harvester.http import CourtOnCooldown
    from harvester.raw import RawStore

    engine = create_engine("sqlite://")
    for table in (kad_case, kad_doc, kad_doc_text):
        table.create(engine)
    with engine.begin() as connection:
        connection.execute(
            kad_case.insert().values(case_id=uid(1), number="А40-1/2026", court_tag="FASMO")
        )
        connection.execute(
            kad_doc.insert(),
            [
                dict(
                    doc_id=str(i),
                    case_id=uid(1),
                    instance_id=uid(2),
                    court_tag="FASMO",
                    wanted=True,
                    publish_date=datetime(2026, 1, 10 - i, tzinfo=UTC),
                    file_name="act.pdf",
                )
                for i in range(6)
            ],
        )
    requested, pauses = [], []
    session = SimpleNamespace(
        client=SimpleNamespace(
            settings=SimpleNamespace(cooldown_seconds=600),
            back_off=lambda *args: pauses.append(args),
        )
    )

    def pdf(case_id, doc_id, file_name):
        requested.append(doc_id)
        if doc_id != "1":
            raise kad.PdfTimeout(doc_id)
        return None

    session.pdf = pdf
    with pytest.raises(CourtOnCooldown):
        kad.fetch_texts(session, engine, RawStore(tmp_path))
    assert requested == ["0", "1", "2", "3", "4"]
    assert pauses == [(kad.HOST, 600, "тайм-ауты PDF")]
    with engine.connect() as connection:
        assert all(row.text_fetched_at is None for row in connection.execute(select(kad_doc)))
    engine.dispose()


def _kad_docs_sqlite(case_count: int):
    from harvester.db.schema import kad_case, kad_doc

    engine = create_engine("sqlite://")
    kad_case.create(engine)
    kad_doc.create(engine)
    with engine.begin() as connection:
        connection.execute(
            kad_case.insert(),
            [
                {
                    "case_id": uid(i),
                    "number": f"А40-{i}/2026",
                    "court_tag": "FASMO",
                    "registration_date": date(2026, 1, case_count - i + 1),
                }
                for i in range(1, case_count + 1)
            ],
        )
    return engine


def _wrapped_connection_reset():
    import httpcore

    error = httpx.ReadError("[Errno 104] Connection reset by peer")
    error.__cause__ = httpcore.ReadError("[Errno 104] Connection reset by peer")
    error.__cause__.__cause__ = ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")
    return error


def _httpcore_connection_reset(kind):
    import httpcore

    core_error = getattr(httpcore, kind)(ConnectionResetError(errno.ECONNRESET, "reset"))
    error = getattr(httpx, kind)(str(core_error))
    error.__cause__ = core_error
    return error


def _unrelated_error_during_reset():
    error = RuntimeError("unrelated error")
    error.__context__ = ConnectionResetError(errno.ECONNRESET, "reset")
    return error


@pytest.mark.parametrize(
    "error",
    [
        CardNotFound("404"),
        CardServerError("500"),
        httpx.ReadTimeout("timeout"),
        ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        _wrapped_connection_reset(),
        _httpcore_connection_reset("ConnectError"),
        _httpcore_connection_reset("ReadError"),
    ],
)
def test_one_missing_card_does_not_block_later_cases_and_is_retryable(error) -> None:
    from types import SimpleNamespace

    from harvester.db.schema import kad_case

    engine = _kad_docs_sqlite(2)
    backoffs = []

    class Session:
        def __init__(self, results):
            self.results = results
            self.asked = []
            self.client = SimpleNamespace(
                settings=SimpleNamespace(cooldown_seconds=60),
                back_off=lambda *args: backoffs.append(args),
            )

        def card_instances(self, case_id):
            self.asked.append(case_id)
            result = self.results[case_id]
            if isinstance(result, Exception):
                raise result
            return result

    missing, available = uid(1), uid(2)
    session = Session({missing: error, available: []})
    assert fetch_docs(session, engine, chunk=1) == 0
    assert session.asked == [missing, available]
    assert backoffs == []
    with engine.connect() as connection:
        fetched_at = dict(
            connection.execute(select(kad_case.c.case_id, kad_case.c.docs_fetched_at)).all()
        )
    assert fetched_at[missing] is None
    assert fetched_at[available] is not None

    retry = Session({missing: []})
    assert fetch_docs(retry, engine, chunk=1) == 0
    assert retry.asked == [missing]
    engine.dispose()
    assert not backoffs


@pytest.mark.parametrize("mixed", [False, True])
def test_three_consecutive_card_failures_back_off_across_chunks_and_reset_on_success(mixed) -> None:
    from types import SimpleNamespace

    from harvester.http import CourtOnCooldown
    from harvester.kad import HOST

    engine = _kad_docs_sqlite(5)
    backoffs = []
    case_ids = [uid(i) for i in range(1, 6)]

    class Session:
        client = SimpleNamespace(
            settings=SimpleNamespace(cooldown_seconds=60),
            back_off=lambda *args: backoffs.append(args),
        )

        def __init__(self):
            self.asked = []

        def card_instances(self, case_id):
            self.asked.append(case_id)
            if case_id != case_ids[1]:
                if mixed and case_id == case_ids[3]:
                    raise CardServerError("500")
                if mixed and case_id == case_ids[4]:
                    raise _httpcore_connection_reset("ConnectError")
                raise CardNotFound("404")
            return []

    session = Session()
    with pytest.raises(CourtOnCooldown):
        fetch_docs(session, engine, chunk=1)

    assert session.asked == case_ids
    assert backoffs == [(HOST, 60, "КАД не отдал карточку")]
    engine.dispose()


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("[Errno 111] Connection refused"),
        httpx.ReadError("unrelated connection error"),
        httpx.ConnectError("[Errno 104] Connection reset by peer"),
        RuntimeError("[Errno 104] Connection reset by peer"),
        _unrelated_error_during_reset(),
    ],
)
def test_other_card_errors_still_back_off(error) -> None:
    from types import SimpleNamespace

    from harvester.http import CourtOnCooldown
    from harvester.kad import HOST

    engine = _kad_docs_sqlite(2)
    backoffs = []

    class Session:
        client = SimpleNamespace(
            settings=SimpleNamespace(cooldown_seconds=60),
            back_off=lambda *args: backoffs.append(args),
        )

        def card_instances(self, case_id):
            raise error

    with pytest.raises(CourtOnCooldown):
        fetch_docs(Session(), engine, chunk=1)
    assert backoffs == [(HOST, 60, "КАД не отдал карточку")]
    engine.dispose()


def test_refresh_timeout_retries_once_and_stops_outer_search(monkeypatch) -> None:
    from types import SimpleNamespace

    import pytest

    from harvester import kad

    class Timeout(Exception):
        pass

    session = object.__new__(kad.KadSession)
    session._playwright_timeout = Timeout
    counts, sleeps = [], []
    session._count = lambda: counts.append(1)
    session.client = SimpleNamespace(
        settings=SimpleNamespace(cooldown_seconds=60), back_off=lambda *args: None
    )
    session._page = SimpleNamespace(
        wait_for_timeout=lambda ms: sleeps.append(ms),
        goto=lambda *a, **kw: (_ for _ in ()).throw(Timeout()),
        content=lambda: "",
        on=lambda *a: None,
        remove_listener=lambda *a: None,
    )
    monkeypatch.setattr(kad.time, "sleep", sleeps.append)
    session.search = lambda *args: session.refresh()
    with pytest.raises(kad.CourtOnCooldown):
        kad._search_with_retry(session, "court", None, None)
    assert len(counts) == 2
    assert sleeps == [30000]


def test_refresh_denial_yields_without_retry(monkeypatch) -> None:
    from types import SimpleNamespace

    import pytest

    from harvester import kad
    from harvester.http import CourtOnCooldown

    session = object.__new__(kad.KadSession)
    session._playwright_timeout = TimeoutError
    counts, backoffs, sleeps = [], [], []
    session._count = lambda: counts.append(1)
    session.client = SimpleNamespace(
        settings=SimpleNamespace(cooldown_seconds=60),
        back_off=lambda *args: backoffs.append(args),
    )
    session._page = SimpleNamespace(
        goto=lambda *a, **kw: SimpleNamespace(status=429, headers={"retry-after": "600"}),
        on=lambda *a: None,
        remove_listener=lambda *a: None,
    )
    monkeypatch.setattr(kad.time, "sleep", sleeps.append)
    with pytest.raises(CourtOnCooldown):
        session.refresh()
    assert counts == [1]
    assert backoffs == [(kad.HOST, 600, "HTTP 429")]
    assert sleeps == []


def test_refresh_fill_timeout_then_success(monkeypatch) -> None:
    from types import SimpleNamespace

    from harvester import kad

    class Timeout(Exception):
        pass

    session = object.__new__(kad.KadSession)
    session._playwright_timeout = Timeout
    counts, waits, fills = [], [], []
    session._count = lambda: counts.append(1)

    def fill(*args):
        fills.append(1)
        if len(fills) == 1:
            raise Timeout()

    session._page = SimpleNamespace(
        on=lambda *a: None,
        remove_listener=lambda *a: None,
        goto=lambda *a, **kw: SimpleNamespace(status=200),
        content=lambda: "",
        wait_for_timeout=waits.append,
        click=lambda *a, **kw: None,
        mouse=SimpleNamespace(move=lambda *a, **kw: None),
        evaluate=lambda *a: None,
        fill=fill,
    )
    session._ctx = SimpleNamespace(
        cookies=lambda *a: [{"name": "wasm", "value": "ok", "domain": "kad.arbitr.ru", "path": "/"}]
    )
    session._jar = SimpleNamespace(clear=lambda: None, set=lambda *a, **kw: None)
    session.refresh()
    assert len(counts) == 2
    assert len(fills) == 2
    assert waits == [8000, 30000, 8000]


@pytest.mark.parametrize("kind", ["search", "docs", "card"])
def test_kad_503_retries_are_limited_and_throttled(monkeypatch, kind) -> None:
    from types import SimpleNamespace

    from harvester import kad

    responses = [httpx.Response(503), httpx.Response(503), httpx.Response(200)]
    waits, calls, counts = [], [], []
    session = object.__new__(kad.KadSession)
    session._refreshed = float("inf")
    session._jar = httpx.Cookies()
    settings = SimpleNamespace(
        source_addresses=(), request_timeout_seconds=1, daily_request_cap=100, cooldown_seconds=1800
    )

    def request(method, url, **kwargs):
        calls.append((method, kwargs))
        return responses.pop(0)

    session.client = SimpleNamespace(
        settings=settings,
        request=request,
        _rotate=lambda: None,
        cooldown_left=lambda host: 0,
        back_off=lambda *args: pytest.fail(str(args)),
    )
    session._count = lambda: counts.append(1)
    monkeypatch.setattr(kad.time, "sleep", waits.append)

    class Client:
        def __init__(self, **kwargs):
            pass

        def get(self, url):
            return request("GET", url)

        def close(self):
            pass

    monkeypatch.setattr(httpx, "Client", Client)
    if kind == "search":
        session.search("SIP", date(2026, 1, 1), date(2026, 1, 2))
    elif kind == "docs":
        session.docs(uid(1), uid(2))
    else:
        session.card_instances(uid(1))
    assert len(calls) == 3
    assert waits == [30, 60]
    if kind == "card":
        assert counts == [1, 1, 1]
    else:
        assert all(kwargs["return_503"] for _, kwargs in calls)


def test_kad_503_exhaustion_and_retry_after_start_shared_cooldown(monkeypatch) -> None:
    from types import SimpleNamespace

    from harvester import kad
    from harvester.http import CourtOnCooldown

    session = object.__new__(kad.KadSession)
    backoffs, waits = [], []
    session.client = SimpleNamespace(
        cooldown_left=lambda host: 0,
        settings=SimpleNamespace(cooldown_seconds=1800),
        back_off=lambda *args: backoffs.append(args),
    )
    monkeypatch.setattr(kad.time, "sleep", waits.append)
    calls = []

    def unavailable():
        calls.append(1)
        return httpx.Response(503)

    with pytest.raises(CourtOnCooldown):
        session._retry_503(unavailable)
    assert len(calls) == 3
    assert waits == [30, 60]
    assert backoffs == [(kad.HOST, 1800, "HTTP 503")]

    waits.clear()
    backoffs.clear()
    with pytest.raises(CourtOnCooldown):
        session._retry_503(lambda: httpx.Response(503, headers={"Retry-After": "3600"}))
    assert waits == []
    assert backoffs == [(kad.HOST, 3600, "HTTP 503")]


def test_court_client_surfaces_503_once_with_headers_and_counts_each_attempt(monkeypatch) -> None:
    from harvester import kad
    from harvester.config import Settings
    from harvester.http import CourtClient, DailyCapReached

    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503, headers={"Retry-After": "1"}, request=request)

    settings = Settings(daily_request_cap=2)
    client = CourtClient(
        settings, bulk=False, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    client._requests_today = {}
    client._cooldown_until = {}
    monkeypatch.setattr(client, "_throttle", lambda host: None)
    monkeypatch.setattr(kad.time, "sleep", lambda delay: None)
    session = object.__new__(kad.KadSession)
    session.client = client
    session._refreshed = float("inf")

    with pytest.raises(DailyCapReached):
        session.docs(uid(1), uid(2))
    assert len(calls) == 2
    client.close()


def test_recent_windows_all_courts_before_oldest_recounts(db_settings, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from harvester import kad
    from harvester.db.schema import kad_window
    from harvester.raw import RawStore

    monkeypatch.setattr(kad, "COURTS", ("FASMO", "SIP"))
    engine = create_engine(db_settings.database_url)
    with engine.begin() as conn:
        for court, age in (("FASMO", 8), ("SIP", 9)):
            conn.execute(
                kad_window.insert().values(
                    court_tag=court,
                    window_from=date(2026, 1, 1),
                    window_to=date(2026, 1, 31),
                    total=0,
                    done_at=datetime.now(UTC) - timedelta(days=age),
                )
            )
        conn.execute(
            kad_window.insert().values(
                court_tag="SIP", window_from=date(2026, 2, 1), window_to=date(2026, 2, 27), total=0
            )
        )

    calls = []

    class Tracked(FakeSession):
        def search(self, court, start, end, page_number=1):
            calls.append((court, start.month))
            return super().search(court, start, end, page_number)

    session = Tracked({date(2026, 2, 5): 1})
    store = RawStore(tmp_path)
    args = dict(start=date(2026, 1, 1), today=date(2026, 2, 28))
    assert sweep_search(session, engine, store, **args) == 1
    assert set(calls[:2]) == {("SIP", 2), ("FASMO", 2)}
    assert calls[2:] == [("SIP", 1), ("FASMO", 1)]
    calls.clear()
    assert sweep_search(session, engine, store, **args) == 0
    assert not calls
    engine.dispose()


def test_search_prioritizes_new_windows_and_alternates_recent_and_archive(monkeypatch):
    from contextlib import nullcontext
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from sqlalchemy.sql import Select

    from harvester import kad

    today = date(2026, 12, 27)
    month_ends = {
        date(2026, 12, 1): today,
        date(2026, 11, 1): date(2026, 11, 30),
        date(2025, 2, 1): date(2025, 2, 28),
        date(2025, 1, 1): date(2025, 1, 31),
        date(2025, 3, 1): date(2025, 3, 31),
        date(2024, 12, 1): date(2024, 12, 31),
        date(2024, 11, 1): date(2024, 11, 30),
    }
    now = datetime.now(UTC)
    known = [
        SimpleNamespace(
            court_tag="SIP",
            window_from=day,
            window_to=date(2026, 11, 29) if day == date(2026, 11, 1) else month_ends[day],
            total=0,
            done_at=now - timedelta(days=age),
        )
        for day, age in {
            date(2026, 11, 1): 0,
            date(2025, 2, 1): 11,
            date(2025, 1, 1): 8,
            date(2025, 3, 1): 9,
            date(2024, 12, 1): 9,
            date(2024, 11, 1): 10,
        }.items()
    ]
    connection = SimpleNamespace(
        execute=lambda statement: known if isinstance(statement, Select) else None
    )
    engine = SimpleNamespace(
        connect=lambda: nullcontext(connection), begin=lambda: nullcontext(connection)
    )

    calls = []
    monkeypatch.setattr(kad, "COURTS", ("SIP",))
    monkeypatch.setattr(kad, "months", lambda start, end: month_ends.items())

    def recount(session, court, start, end):
        calls.append(start)
        return _Response(page(0, []))

    monkeypatch.setattr(kad, "_search_with_retry", recount)
    monkeypatch.setattr(kad, "_save_raw", lambda *args: None)

    def close_window(session, engine, store, court, start, end, response):
        calls.append(start)
        return {}, 0, True

    monkeypatch.setattr(kad, "_closed", close_window)
    monkeypatch.setattr(kad, "_store_cases", lambda *args: 0)
    assert sweep_search(None, engine, None, today=today) == 0
    assert calls == [
        date(2026, 12, 1),
        date(2026, 11, 1),
        date(2025, 2, 1),
        date(2024, 11, 1),
        date(2025, 3, 1),
        date(2024, 12, 1),
        date(2025, 1, 1),
    ]


def test_recount_interval_depends_on_registration_month(monkeypatch):
    from contextlib import nullcontext
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from sqlalchemy.sql import Select

    from harvester import kad

    today = date(2026, 12, 27)
    now = datetime.now(UTC)
    ages = {
        date(2026, 11, 1): 2,
        date(2025, 1, 1): 4,
        date(2024, 12, 1): 4,
        date(2024, 11, 1): 8,
    }
    known = [
        SimpleNamespace(
            court_tag="SIP",
            window_from=day,
            window_to=day,
            total=0,
            done_at=now - timedelta(days=age),
        )
        for day, age in ages.items()
    ]
    connection = SimpleNamespace(
        execute=lambda statement: known if isinstance(statement, Select) else None
    )
    engine = SimpleNamespace(
        connect=lambda: nullcontext(connection), begin=lambda: nullcontext(connection)
    )
    calls = []
    monkeypatch.setattr(kad, "COURTS", ("SIP",))
    monkeypatch.setattr(kad, "months", lambda start, end: ((day, day) for day in ages))
    monkeypatch.setattr(
        kad,
        "_search_with_retry",
        lambda session, court, start, end: calls.append(start) or _Response(page(0, [])),
    )
    monkeypatch.setattr(kad, "_save_raw", lambda *args: None)
    assert sweep_search(None, engine, None, today=today) == 0
    assert calls == [date(2025, 1, 1), date(2024, 11, 1)]


def test_changed_window_reuses_first_page_and_counts_only_inserted(
    db_settings, tmp_path, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from harvester import kad
    from harvester.db.schema import kad_window
    from harvester.raw import RawStore

    monkeypatch.setattr(kad, "COURTS", ("FASMO",))
    engine = create_engine(db_settings.database_url)
    session = FakeSession({date(2026, 1, 5): 1})
    store = RawStore(tmp_path)
    args = dict(start=date(2026, 1, 1), today=date(2026, 1, 31))
    assert sweep_search(session, engine, store, **args) == 1
    with engine.begin() as conn:
        conn.execute(
            kad_window.update().values(total=0, done_at=datetime.now(UTC) - timedelta(days=8))
        )
    before = session.asked
    assert sweep_search(session, engine, store, **args) == 0
    assert session.asked - before == 1
    engine.dispose()


def test_failed_window_fetch_does_not_split(db_settings, tmp_path, monkeypatch):
    from harvester import kad
    from harvester.raw import RawStore

    monkeypatch.setattr(kad, "COURTS", ("FASMO",))
    monkeypatch.setattr(kad.time, "sleep", lambda _: None)
    engine = create_engine(db_settings.database_url)

    class Unavailable:
        calls = 0

        def search(self, *args):
            self.calls += 1
            raise TimeoutError("offline")

    session = Unavailable()
    assert (
        sweep_search(
            session, engine, RawStore(tmp_path), start=date(2026, 1, 1), today=date(2026, 1, 31)
        )
        == 0
    )
    assert session.calls == len(kad._TRANSIENT_BACKOFF) + 1
    engine.dispose()


def _refresh_http_session(outcomes):
    """Браузер повторяет только навигации и сохраняет полученные ответы."""
    from types import SimpleNamespace

    from harvester import kad

    class BrowserError(Exception):
        pass

    class BrowserTimeout(BrowserError):
        pass

    session = object.__new__(kad.KadSession)
    session._playwright_error = BrowserError
    session._playwright_timeout = BrowserTimeout
    session._refreshed = float("-inf")
    events, counts, waits, backoffs, urls = [], [], [], [], []
    session._count = lambda: counts.append(1)
    session.client = SimpleNamespace(
        settings=SimpleNamespace(cooldown_seconds=60),
        back_off=lambda *args: backoffs.append(args),
        cooldown_left=lambda _: 0,
    )
    callbacks = []

    def goto(url, **kwargs):
        urls.append(url)
        if "/Document/Pdf/" in url:
            session._pdf_state.pdf = b"PDF"
            return None
        outcome = outcomes.pop(0)
        if isinstance(outcome, tuple):
            response = SimpleNamespace(url=kad.BASE + "/", status=outcome[0], headers=outcome[1])
            callbacks[0](response)
            raise BrowserError("net::ERR_HTTP_RESPONSE_CODE_FAILURE")
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(status=outcome, headers={})

    def form(step, check):
        events.append("form")
        session._refreshed = float("inf")

    session._refresh_form = form
    session._page = SimpleNamespace(
        on=lambda event, callback: callbacks.append(callback),
        remove_listener=lambda event, callback: callbacks.remove(callback),
        goto=goto,
        content=lambda: "",
        wait_for_timeout=waits.append,
    )
    return session, BrowserError, counts, waits, backoffs, urls, events


def test_refresh_http_failure_retries_then_resumes_same_pdf():
    from harvester import kad

    outcomes = [None, 200]
    session, Error, counts, waits, backoffs, urls, events = _refresh_http_session(outcomes)
    outcomes[0] = Error("Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE")
    assert session.pdf("case", "document", "file.pdf") == b"PDF"
    assert counts == [1, 1, 1]
    assert waits == [30000]
    assert backoffs == []
    assert events == ["form"]
    assert urls[-1] == f"{kad.BASE}/Document/Pdf/case/document/file.pdf?isAddStamp=True"


def test_refresh_http_failure_twice_starts_cooldown():
    from harvester import kad

    outcomes = [None, None]
    session, Error, counts, waits, backoffs, urls, events = _refresh_http_session(outcomes)
    outcomes[:] = [Error("net::ERR_HTTP_RESPONSE_CODE_FAILURE")] * 2
    with pytest.raises(kad.CourtOnCooldown):
        session.refresh()
    assert len(counts) == 2
    assert waits == [30000]
    assert len(backoffs) == 1
    assert events == []


@pytest.mark.parametrize("status", [401, 403, 429, 451, 503])
def test_refresh_http_failure_with_refusal_does_not_retry(status):
    from harvester import kad

    session, _, counts, waits, backoffs, _, events = _refresh_http_session(
        [(status, {"retry-after": "600"})]
    )
    with pytest.raises(kad.CourtOnCooldown):
        session.refresh()
    assert counts == [1]
    assert waits == []
    assert backoffs == [(kad.HOST, 600, f"HTTP {status}")]
    assert events == []


def test_refresh_unrelated_browser_error_propagates():
    outcomes = [None]
    session, Error, counts, waits, backoffs, _, _ = _refresh_http_session(outcomes)
    outcomes[0] = Error("browser closed")
    with pytest.raises(Error, match="browser closed"):
        session.refresh()
    assert counts == [1]
    assert waits == []
    assert backoffs == []


def test_refresh_returned_503_retries_before_form():
    session, _, counts, waits, backoffs, _, events = _refresh_http_session([503, 200])
    session.refresh()
    assert counts == [1, 1]
    assert waits == [30000]
    assert backoffs == []
    assert events == ["form"]
