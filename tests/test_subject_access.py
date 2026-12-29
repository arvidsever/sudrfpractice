"""Проверка результата разового запроса публичного раздела суда."""

from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from scripts.subject_access import probe

from harvester.directories import ZAPORIZHZHIA
from harvester.http import Response


@pytest.mark.parametrize(
    ("status", "body", "headers", "expected"),
    [
        (403, "refusal", {}, "HTTP 403, отказ ГАС типа B"),
        (
            302,
            "",
            {"location": "https://esia.gosuslugi.ru/login?secret=value"},
            "HTTP 302, перенаправление на ЕСИА",
        ),
        (302, "", {"location": "https://example.test/?secret=value"}, "HTTP 302, перенаправление"),
        (200, "<html>Главная страница</html>", {}, "HTTP 200, unknown"),
        (200, "<table id='tablcont'></table>", {}, "HTTP 200, таблица без счётчика"),
        (200, "listing", {}, "HTTP 200, распознана таблица дел"),
        (
            200,
            '<form id="calformH"><input name="name" value="sud_delo"><input name="H_date"></form>',
            {},
            "HTTP 200, распознана форма расписания",
        ),
        (
            200,
            '<form id="calformH"><input name="name" value="sud_delo">'
            '<input name="H_date"></form>Информация временно недоступна',
            {},
            "HTTP 200, throttled",
        ),
        (302, "", {"location": "https://[broken"}, "HTTP 302, перенаправление"),
        (503, "ошибка", {}, "HTTP 503, unknown"),
    ],
)
def test_probe_uses_one_request_and_reports_safe_result(status, body, headers, expected):
    if body == "refusal":
        body = (Path(__file__).parent / "fixtures" / "zpr_search_refused.html").read_text()
        content = body.encode("utf-8")
    elif body == "listing":
        body = (Path(__file__).parent / "fixtures" / "samara_vnkod_listing.html").read_text()
        content = body.encode("cp1251")
    else:
        content = body.encode("cp1251")
    url = f"https://{ZAPORIZHZHIA}/modules.php?name=sud_delo"
    client = MagicMock()
    client.get_once.return_value = Response(
        url=url, status_code=status, content=content, headers=headers
    )

    assert probe(client, ZAPORIZHZHIA) == expected
    client.get_once.assert_called_once_with(url)


def test_main_waits_on_both_sides_of_one_request(monkeypatch):
    from scripts import subject_access

    settings = subject_access.Settings().model_copy(update={"min_delay_seconds": 3.0})
    client = MagicMock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    client.get_once.return_value = Response(
        url=f"https://{ZAPORIZHZHIA}/modules.php?name=sud_delo",
        status_code=403,
        content=b"",
    )
    monkeypatch.setattr(subject_access, "Settings", lambda: settings)
    monkeypatch.setattr(subject_access, "CourtClient", lambda *a, **k: client)
    lock, sleep = Mock(), Mock()
    monkeypatch.setattr(subject_access, "claim_harvest_lock", lock)
    monkeypatch.setattr(subject_access.time, "sleep", sleep)
    assert subject_access.main() == 0
    lock.assert_called_once()
    assert sleep.call_count == 2
    client.get_once.assert_called_once()
