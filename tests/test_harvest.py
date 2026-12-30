"""Обход окна — на фикстуре, без сети.

Раннер проверяется до того, как он пойдёт в суд: журнал полноты и upsert
должны работать раньше, чем появится первый живой запрос.
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import create_engine, func, select

from harvester.db.schema import act, case, harvest_run, raw_page
from harvester.directories import cartoteka, court
from harvester.harvest import harvest_listing
from harvester.http import Response
from harvester.urls import DateAxis

WINDOW = (date(2026, 6, 1), date(2026, 6, 7))


@pytest.fixture
def offline_client(monkeypatch, listing_acts: str):
    """Подменяет сеть фикстурой. Байты — в cp1251, как их отдаёт суд."""
    payload = listing_acts.encode("cp1251", errors="replace")

    def fake_get(self, url: str, *, arm_back_off: bool = True) -> Response:
        return Response(url=url, status_code=200, content=payload)

    monkeypatch.setattr("harvester.http.CourtClient.get", fake_get)


def _harvest(settings, **kwargs):
    return harvest_listing(
        court("2kas.sudrf.ru"),
        cartoteka("g3"),
        DateAxis.PUBLICATION,
        *WINDOW,
        settings=settings,
        bulk=False,
        **kwargs,
    )


def test_one_page_writes_cases_acts_and_raw(db_settings, offline_client) -> None:
    result = _harvest(db_settings, max_pages=1)

    assert result.expected == 530
    assert result.cases == 25
    assert result.acts == 25
    assert result.pages == 1

    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        assert connection.execute(select(func.count()).select_from(case)).scalar_one() == 25
        assert connection.execute(select(func.count()).select_from(act)).scalar_one() == 25
        assert connection.execute(select(func.count()).select_from(raw_page)).scalar_one() == 1
    engine.dispose()

    assert list(db_settings.raw_root.rglob("*.html.zst"))


def test_incomplete_window_is_recorded_not_hidden(db_settings, offline_client) -> None:
    """Счётчик обещал 530, обошли одну страницу — это `pilot`, а не «готово».

    Молчаливое «собрали 25 дел» здесь было бы худшим исходом: недосбор
    не проявляется как ошибка и ловится только этим журналом.
    """
    result = _harvest(db_settings, max_pages=1)
    assert result.status == "pilot"

    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        row = connection.execute(
            select(
                harvest_run.c.expected_count,
                harvest_run.c.fetched_rows,
                harvest_run.c.status,
                harvest_run.c.finished_at,
            )
        ).one()
    engine.dispose()

    assert row.expected_count == 530
    assert row.fetched_rows == 25
    assert row.status == "pilot"
    assert row.finished_at is not None


def test_second_pass_updates_and_does_not_duplicate(db_settings, offline_client) -> None:
    """Окна будут перечитываться — из-за доработки парсера, обрыва связи
    или нового акта у старого дела. Второй проход обязан обновлять."""
    _harvest(db_settings, max_pages=1)
    _harvest(db_settings, max_pages=1)

    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        assert connection.execute(select(func.count()).select_from(case)).scalar_one() == 25
        assert connection.execute(select(func.count()).select_from(act)).scalar_one() == 25
        assert connection.execute(select(func.count()).select_from(harvest_run)).scalar_one() == 2
    engine.dispose()


def test_dates_and_act_flag_are_stored(db_settings, offline_client) -> None:
    _harvest(db_settings, max_pages=1)

    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        row = connection.execute(
            select(case).where(case.c.case_uid == "3128af6a-aafd-43ab-a873-18c4f46b860e")
        ).one()
    engine.dispose()

    assert row.case_number == "8Г-15211/2026 [88-14715/2026]"
    assert row.receipt_date == date(2026, 4, 28)
    assert row.decision_date == date(2026, 5, 14)
    # 262-ФЗ: признак публикации хранится явно, а не выводится из пустой таблицы.
    assert row.act_published is True


def test_missing_act_link_is_unknown_not_denial(
    db_settings, monkeypatch, listing_appeal_delo_id: str
) -> None:
    """Пустая последняя колонка означает «не знаем», а не «акта нет».

    `false` здесь было бы ложью: колонка бывает пустой и потому, что перечень
    запрошен с коротким `delo_id`. Акт при этом опубликован.
    """
    payload = listing_appeal_delo_id.encode("cp1251", errors="replace")
    monkeypatch.setattr(
        "harvester.http.CourtClient.get",
        lambda self, url, **_: Response(url=url, status_code=200, content=payload),
    )

    _harvest(db_settings, max_pages=1)

    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        published = connection.execute(select(case.c.act_published)).scalars().all()
    engine.dispose()

    assert len(published) == 25
    assert all(value is None for value in published)


def test_act_knowledge_is_not_erased_by_the_other_axis(
    db_settings, monkeypatch, listing_acts: str, listing_appeal_delo_id: str
) -> None:
    """Одно дело приходит по двум осям: по публикации — со ссылкой на текст,
    по поступлению — чаще без неё. Простая замена стирала бы «акт есть»
    на «не знаем» в зависимости от того, какой проход отработал последним.
    """
    uid = "3128af6a-aafd-43ab-a873-18c4f46b860e"

    def serve(html: str) -> None:
        payload = html.encode("cp1251", errors="replace")
        monkeypatch.setattr(
            "harvester.http.CourtClient.get",
            lambda self, url, **_: Response(url=url, status_code=200, content=payload),
        )

    serve(listing_acts)  # ось публикации: ссылки есть
    _harvest(db_settings, max_pages=1)

    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        assert (
            connection.execute(
                select(case.c.act_published).where(case.c.case_uid == uid)
            ).scalar_one()
            is True
        )

    serve(listing_appeal_delo_id)  # тот же набор дел, но без ссылок
    _harvest(db_settings, max_pages=1)

    with engine.connect() as connection:
        after = connection.execute(
            select(case.c.act_published).where(case.c.case_uid == uid)
        ).scalar_one()
    engine.dispose()

    assert after is True, "знание об акте пропало при обходе по другой оси"


def test_deferred_window_is_not_recorded_as_short(db_settings, monkeypatch) -> None:
    """«Собирать было нельзя» и «собралось не всё» — разные записи журнала.

    Журнал полноты — единственный источник ответа на вопрос «что осталось
    перечитать». Дневной запуск `night-run.sh` пишет в него по строке
    на суд; под видом `failed` они заставили бы искать причину недосбора
    там, где обход просто не начинался.
    """
    from harvester.http import OutsideCollectionWindow

    def dawn(self, url: str, **_):
        raise OutsideCollectionWindow("массовый обход разрешён только с 1:00 до 7:00")

    monkeypatch.setattr("harvester.http.CourtClient.get", dawn)

    with pytest.raises(OutsideCollectionWindow):
        _harvest(db_settings)

    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        status = connection.execute(select(harvest_run.c.status)).scalar_one()
    engine.dispose()

    assert status == "deferred", "отложенное окно не недосбор"


def test_http_error_is_not_a_valid_listing(db_settings, monkeypatch, listing_acts):
    monkeypatch.setattr(
        "harvester.http.CourtClient.get",
        lambda self, url, **_: Response(url, 403, listing_acts.encode("cp1251", errors="replace")),
    )
    result = _harvest(db_settings, max_pages=1)
    assert result.status == "failed"
    assert result.cases == 0
    assert "403" in result.note


def test_empty_second_page_is_short(db_settings, monkeypatch, listing_acts, listing_bad_new):
    pages = iter([listing_acts, listing_bad_new])
    monkeypatch.setattr(
        "harvester.http.CourtClient.get",
        lambda self, url, **_: Response(url, 200, next(pages).encode("cp1251", errors="replace")),
    )
    result = _harvest(db_settings)
    assert result.status == "short"
    assert result.cases == 25


@pytest.mark.parametrize(
    ("fixture_name", "verdict"),
    [
        ("ksoyu_krd_ambiguous", "captcha_unconfirmed"),
        ("ksoyu_krd_missing_code", "captcha_unconfirmed"),
        ("ksoyu_jrs_database_error", "portal_error"),
        ("ksoyu_uln_query_output", "portal_error"),
        ("ksoyu_amr_portal_error", "portal_error"),
        ("nvg_database_error_listing", "portal_error"),
    ],
)
def test_portal_diagnostic_stops_collection(db_settings, monkeypatch, fixture_name, verdict):
    from pathlib import Path
    from unittest.mock import Mock

    html = (Path(__file__).parent / "fixtures" / f"{fixture_name}.html").read_text(encoding="utf-8")
    get = Mock(return_value=Response("https://2kas.sudrf.ru/", 200, html.encode("cp1251")))
    pause = Mock()
    monkeypatch.setattr("harvester.http.CourtClient.get", get)
    monkeypatch.setattr("harvester.http.CourtClient.back_off", pause)
    result = _harvest(db_settings)
    assert result.status == "failed"
    assert result.cases == 0
    assert verdict in result.note
    if verdict == "portal_error":
        assert "raw_page=" in result.note
        engine = create_engine(db_settings.database_url)
        with engine.connect() as connection:
            archived = connection.execute(select(raw_page.c.id, raw_page.c.path)).all()
        assert any(f"raw_page={row.id}:{row.path}" in result.note for row in archived)
        engine.dispose()
    get.assert_called_once()
    pause.assert_called_once()
    assert pause.call_args.args[:2] == ("2kas.sudrf.ru", db_settings.cooldown_seconds)
    assert result.note.startswith(pause.call_args.args[2])


def test_invalid_query_format_is_archived_as_failed(db_settings, monkeypatch):
    from pathlib import Path
    from unittest.mock import Mock

    from harvester.guards import Verdict

    html = (Path(__file__).parent / "fixtures" / "chn_invalid_query_format.html").read_text(
        encoding="utf-8"
    )
    get = Mock(return_value=Response("https://2kas.sudrf.ru/", 200, html.encode("cp1251")))
    pause = Mock()
    monkeypatch.setattr("harvester.http.CourtClient.get", get)
    monkeypatch.setattr("harvester.http.CourtClient.back_off", pause)
    result = _harvest(db_settings)
    assert result.status == "failed"
    assert result.failure_verdict is Verdict.INVALID_QUERY_FORMAT
    assert "raw_page=" in result.note
    assert "Пустая выдача" not in result.note
    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        archived = connection.execute(select(raw_page.c.id, raw_page.c.path)).one()
    assert f"raw_page={archived.id}:{archived.path}" in result.note
    engine.dispose()
    pause.assert_not_called()


def test_captcha_refusals_are_saved_and_linked_to_failed_run(
    db_settings, monkeypatch, listing_captcha_gate
):
    import hashlib

    import zstandard

    from harvester.http import CaptchaNotPassed

    payload1 = listing_captcha_gate.encode("cp1251")
    payload2 = payload1 + b"\n<!-- second response -->"
    token_url = "https://2kas.sudrf.ru/modules.php?captcha=12345&captchaid=secret"
    responses = tuple(Response(token_url, 200, p) for p in (payload1, payload2, payload1))
    hashes = [hashlib.sha256(response.content).hexdigest() for response in responses]

    def fail(_self, _url, **_kwargs):
        raise CaptchaNotPassed("отказ", responses=responses)

    monkeypatch.setattr("harvester.http.CourtClient.get_passing_captcha", fail)
    with pytest.raises(CaptchaNotPassed, match="отказ"):
        _harvest(db_settings)

    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        status, note = connection.execute(select(harvest_run.c.status, harvest_run.c.note)).one()
        pages = connection.execute(select(raw_page.c.sha256, raw_page.c.path, raw_page.c.url)).all()
    engine.dispose()

    assert status == "failed"
    position = 0
    for digest in hashes:
        position = note.index(digest, position) + len(digest)
    assert "captcha=" not in note and "captchaid=" not in note
    assert {row.sha256 for row in pages} == set(hashes)
    assert len(pages) == 2
    for row in pages:
        assert "captcha=" not in row.url and "captchaid=" not in row.url
        content = zstandard.ZstdDecompressor().decompress(
            (db_settings.raw_root / row.path).read_bytes()
        )
        assert hashlib.sha256(content).hexdigest() == row.sha256
        assert content in (payload1, payload2)


def test_captcha_gate_response_is_saved_and_linked_to_failed_run(
    db_settings, monkeypatch, listing_captcha_gate
):
    import hashlib

    import zstandard

    payload = listing_captcha_gate.encode("cp1251")
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(
        "harvester.http.CourtClient.get_passing_captcha",
        lambda _self, url, **_kwargs: Response(url, 200, payload),
    )
    result = _harvest(db_settings)
    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        status, note = connection.execute(select(harvest_run.c.status, harvest_run.c.note)).one()
        page = connection.execute(select(raw_page.c.sha256, raw_page.c.path)).one()
    engine.dispose()

    assert result.status == status == "failed"
    assert digest in note
    assert page.sha256 == digest
    assert (
        zstandard.ZstdDecompressor().decompress((db_settings.raw_root / page.path).read_bytes())
        == payload
    )


def test_archive_error_does_not_replace_refusal(db_settings, monkeypatch, listing_captcha_gate):
    from unittest.mock import Mock

    from harvester.http import CaptchaNotPassed

    refusal = Response("https://2kas.sudrf.ru/", 200, listing_captcha_gate.encode("cp1251"))
    failure = CaptchaNotPassed("отказ", responses=(refusal,))
    monkeypatch.setattr("harvester.http.CourtClient.get_passing_captcha", Mock(side_effect=failure))
    monkeypatch.setattr("harvester.harvest.RawStore.save", Mock(side_effect=OSError("disk full")))
    with pytest.raises(CaptchaNotPassed) as caught:
        _harvest(db_settings)
    assert caught.value is failure
    engine = create_engine(db_settings.database_url)
    with engine.connect() as connection:
        status, note = connection.execute(select(harvest_run.c.status, harvest_run.c.note)).one()
    engine.dispose()
    assert status == "failed"
    assert note.startswith("CaptchaNotPassed: отказ")
    assert "ошибка архива" in note
