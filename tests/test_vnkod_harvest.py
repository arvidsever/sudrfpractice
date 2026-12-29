"""Проверка цепочки от запроса перечня до текста акта, без сети."""

from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from sqlalchemy import create_engine, func, select

from harvester import queue
from harvester.cards import collect_cards
from harvester.config import settings
from harvester.db.schema import act, act_text, case, harvest_task, raw_page
from harvester.directories import VNKOD_LISTINGS, cartoteka, court
from harvester.harvest import harvest_listing
from harvester.http import CourtClient, Response
from harvester.plan import fill_queue
from harvester.urls import DateAxis

FIXTURES = Path(__file__).parent / "fixtures"
SAM = "oblsud.sam.sudrf.ru"
WINDOW = date(2026, 12, 21), date(2026, 12, 25)


def page(start, stop):
    html = (FIXTURES / "samara_vnkod_listing.html").read_text()
    head, rest = html.split("<tbody>")
    body, tail = rest.split("</tbody>")
    row = body.split("</tr>")[0] + "</tr>"
    rows = "".join(
        row.replace("101", str(i)).replace("11111111-1111-1111-1111-111111111111", str(UUID(int=i)))
        for i in range(start, stop + 1)
    )
    head = head.replace("<b>2</b>.", "<b>21</b>.", 1).replace(
        "с <b>1</b> по <b>2</b>", f"с <b>{start}</b> по <b>{stop}</b>"
    )
    return head + "<tbody>" + rows + "</tbody>" + tail


def test_vintage_pagination_and_card(db_settings, monkeypatch):
    pages = []

    def get(self, url, **kwargs):
        query = parse_qs(urlsplit(url).query)
        if query["name_op"] == ["case"]:
            assert "_id" in query and "_uid" in query and "_doc" not in query
            html = (
                (FIXTURES / "samara_card_redacted.html")
                .read_text()
                .replace("Первый абзац текста судебного акта.", "Текст судебного акта. " * 15)
            )
        else:
            assert query["case__vnkod"] == query["vnkod"] == ["63OS0000"]
            assert query["document__publ_date1d"] == ["21.12.2026"]
            assert query["document__publ_date2d"] == ["25.12.2026"]
            assert query["_deloId"] == ["1540005"] and query["_new"] == ["5"]
            pages.append(query["_page"][0])
            html = page(1, 20) if pages[-1] == "1" else page(21, 21)
        return Response(url=url, status_code=200, content=html.encode("cp1251"))

    monkeypatch.setattr(CourtClient, "get", get)
    for limit, status in [(1, "pilot"), (None, "complete")]:
        result = harvest_listing(
            court(SAM),
            cartoteka("g2s"),
            DateAxis.PUBLICATION,
            *WINDOW,
            settings=db_settings,
            bulk=False,
            max_pages=limit,
        )
        assert result.status == status
    assert pages == ["1", "1", "2"]
    assert result.cases == result.acts == 21
    cards = collect_cards(SAM, settings=db_settings, limit=1, with_act=True, bulk=False)
    assert cards.cards == cards.texts == 1
    engine = create_engine(db_settings.database_url)
    with engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(case)) == 21
        assert conn.scalar(select(func.count()).select_from(act)) == 21
        assert conn.scalar(select(act.c.text_number).join(act_text)) == 1
    engine.dispose()


def test_vintage_wrong_filter_keeps_window_open(db_settings, monkeypatch):
    html = (FIXTURES / "samara_vnkod_listing.html").read_text()
    monkeypatch.setattr(
        CourtClient,
        "get",
        lambda self, url: Response(url=url, status_code=200, content=html.encode("cp1251")),
    )
    with pytest.raises(ValueError, match="без ссылок"):
        harvest_listing(
            court(SAM),
            cartoteka("g2s"),
            DateAxis.PUBLICATION,
            *WINDOW,
            settings=db_settings,
            bulk=False,
        )


def test_refusal_archived(db_settings, monkeypatch):
    html = (FIXTURES / "zpr_search_refused.html").read_bytes()
    monkeypatch.setattr(
        CourtClient, "get", lambda self, url, **kw: Response(url=url, status_code=403, content=html)
    )
    result = harvest_listing(
        court("oblsud.zpr.sudrf.ru"),
        cartoteka("g2s"),
        DateAxis.PUBLICATION,
        *WINDOW,
        settings=db_settings,
        bulk=False,
    )
    assert result.status == "failed" and result.failure_http_status == 403
    engine = create_engine(db_settings.database_url)
    with engine.connect() as conn:
        row = conn.execute(select(raw_page)).one()
        assert f"raw_page={row.id}:{row.path}" in result.note
        assert row.http_status == 403
    engine.dispose()


def test_old_unverified_tasks_remain_pending(db_settings, monkeypatch):
    monkeypatch.setattr(settings, "harvest_levels", ("subject",))
    n, _ = fill_queue(settings=db_settings, only_courts=[SAM], start=WINDOW[0], end=WINDOW[1])
    assert n == len(VNKOD_LISTINGS[SAM])
    engine = create_engine(db_settings.database_url)
    with engine.begin() as conn:
        conn.execute(
            harvest_task.insert().values(
                court_domain=SAM,
                cartoteka_id="p2s",
                axis="publication",
                window_from=date(2026, 12, 26),
                window_to=date(2026, 12, 28),
            )
        )
    task = queue.claim(engine, courts=[SAM])
    assert task.cartoteka_id in VNKOD_LISTINGS[SAM]
    engine.dispose()


@pytest.mark.parametrize("kind", ["g2s", "p1s"])
def test_amur_uid_only(db_settings, monkeypatch, kind):
    from harvester.directories import AMUR
    from harvester.parse.card import parse_card

    card = (FIXTURES / "amur_card_redacted.html").read_text()
    parsed = parse_card(card)
    assert parsed.lower_court.court == "Районный суд"
    assert parsed.participants[0].name == "Заявитель"
    assert parsed.act_texts == {1: "Текст акта."}

    def get(self, url, **kwargs):
        query = parse_qs(urlsplit(url).query)
        if query["name_op"] == ["case"]:
            assert "_id" not in query and "_uid" in query
            assert query["_deloId"] == [cartoteka(kind).delo_id]
            html = card.replace("Текст акта.", "Текст акта. " * 25)
        else:
            assert query["case__vnkod"] == ["28OS0000"]
            html = (FIXTURES / "amur_vnkod_listing.html").read_text()
            if kind == "p1s":
                html = (
                    html.replace("_deloId=5", "_deloId=41")
                    .replace("_new=5", "_new=0")
                    .replace(
                        "<td>Судебные", "<td>Дата вступления<br>в законную силу</td><td>Судебные"
                    )
                    .replace("<td>Решение</td>\n<td><a", "<td>Решение</td><td></td>\n<td><a")
                )
        return Response(url=url, status_code=200, content=html.encode("cp1251"))

    monkeypatch.setattr(CourtClient, "get", get)
    result = harvest_listing(
        court(AMUR),
        cartoteka(kind),
        DateAxis.PUBLICATION,
        *WINDOW,
        settings=db_settings,
        bulk=False,
    )
    assert result.status == "complete" and result.cases == 1
    cards = collect_cards(AMUR, settings=db_settings, limit=1, with_act=True, bulk=False)
    assert cards.cards == cards.texts == 1
