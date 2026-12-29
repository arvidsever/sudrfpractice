"""Винтажная карточка Самарского областного суда."""

from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from harvester.cards import _card_request_url
from harvester.parse.card import parse_card

FIXTURE = Path(__file__).parent / "fixtures" / "samara_card_redacted.html"
COURT = SimpleNamespace(domain="oblsud.sam.sudrf.ru")
CARTOTEKA = SimpleNamespace(id="g1s", listing_delo_id="1540005", new="0")
BASE = (
    "https://oblsud.sam.sudrf.ru/modules.php?name=sud_delo&name_op=case"
    "&_id=123&_uid=abc&_deloId=1540005&_caseType=0&_new=0&srv_num=1"
)


def row(url=BASE):
    return SimpleNamespace(card_url=url, case_id="123", case_uid="abc")


def test_samara_card_recognizes_fields_and_document_numbers():
    card = parse_card(FIXTURE.read_text(encoding="utf-8"))
    assert card.case_uid == "63RS0000-01-2026-000001-01"
    assert card.judge == "Иванов И. И."
    assert card.lower_court.court == "Районный суд"
    assert card.participants[0].role == "ИСТЕЦ"
    assert card.hearings[0].event == "Судебное заседание"
    assert card.act_texts == {
        1: "Первый абзац текста судебного акта.\nВторой абзац текста судебного акта.",
        3: "Другой судебный акт.",
    }


def test_samara_card_uses_source_link():
    assert _card_request_url(COURT, CARTOTEKA, row()) == BASE


@pytest.mark.parametrize(
    "url",
    [
        BASE.replace("https://", "http://"),
        BASE.replace("oblsud.sam.sudrf.ru", "evil.example"),
        BASE.replace("oblsud.sam.sudrf.ru", "oblsud.sam.sudrf.ru:443"),
        BASE.replace("oblsud.sam.sudrf.ru", "evil@oblsud.sam.sudrf.ru"),
        BASE.replace("/modules.php", "/other"),
        BASE.replace("_id=123", "_id=456"),
        BASE.replace("_uid=abc", "_uid="),
        BASE.replace("_new=0", "_new=5"),
        BASE.replace("_deloId=1540005", "_deloId=42"),
        BASE + "&_doc=1",
        BASE + "&_id=456",
    ],
)
def test_samara_card_rejects_bad_links(url):
    with pytest.raises(ValueError):
        _card_request_url(COURT, CARTOTEKA, row(url))


def test_modern_card_uses_standard_url():
    court = SimpleNamespace(domain="5kas.sudrf.ru")
    url = _card_request_url(court, CARTOTEKA, row(None))
    assert urlsplit(url).hostname == court.domain
    assert parse_qs(urlsplit(url).query)["case_id"] == ["123"]


@pytest.mark.parametrize(("document", "expected_cards"), [(True, 1), (False, 0)])
def test_collector_uses_samara_link_and_preserves_pending_on_missing_act(
    monkeypatch, tmp_path, document, expected_cards
):
    from unittest.mock import MagicMock, Mock

    from harvester import cards
    from harvester.http import Response

    fixture = FIXTURE.read_text(encoding="utf-8")
    if document:
        fixture = fixture.replace(
            "Первый абзац текста судебного акта.", "Текст судебного акта. " * 20
        )
    else:
        fixture = fixture.replace("Первый абзац текста судебного акта.", "")
        fixture = fixture.replace("Второй абзац текста судебного акта.", "")
        fixture = fixture.replace("Другой судебный акт.", "")
    settings = SimpleNamespace(raw_root=tmp_path, database_url="unused")
    target = SimpleNamespace(
        id=1,
        case_id="123",
        case_uid="abc",
        cartoteka_id="g1s",
        case_number="2-1/2026",
        card_url=BASE,
        act_published=True,
    )
    engine = MagicMock()
    monkeypatch.setattr(cards, "create_engine", lambda _: engine)
    pending = Mock(side_effect=[[target], [] if document else [target]])
    monkeypatch.setattr(cards, "pending_cards", pending)
    monkeypatch.setattr(cards, "find_court", lambda _: COURT)
    monkeypatch.setattr(cards, "find_cartoteka", lambda _: CARTOTEKA)
    client = MagicMock()
    client.get.return_value = Response(url=BASE, status_code=200, content=fixture.encode("cp1251"))
    context = MagicMock()
    context.__enter__.return_value = client
    monkeypatch.setattr(cards, "open_client", lambda *args, **kwargs: context)
    monkeypatch.setattr(cards, "save_raw_page", lambda *args: 1)
    save_card = Mock()
    monkeypatch.setattr(cards, "save_card", save_card)
    monkeypatch.setattr(cards, "act_for_text", lambda *args: 1)
    result = cards.collect_cards(COURT.domain, settings=settings, bulk=False)
    client.get.assert_called_once_with(BASE)
    assert result.cards == expected_cards
    assert result.failed == 1 - expected_cards
    assert result.remaining == 1 - expected_cards
    assert save_card.call_count == expected_cards
    if document:
        assert result.texts == 1
