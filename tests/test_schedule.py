"""Проверка расписания ВС ЛНР без сетевых обращений."""

from datetime import date
from pathlib import Path

import pytest

from harvester.parse.schedule import parse_schedule

DAY = date(2026, 12, 29)


@pytest.fixture
def page():
    return (Path(__file__).parent / "fixtures" / "lnr_schedule.html").read_text()


def test_parse_schedule(page):
    rows = parse_schedule(page, DAY)
    assert [kind for kind, _ in rows] == ["u2s", "u1s"]
    assert rows[0][1].case_number == "22-101/2026"
    assert rows[0][1].case_id == "101"
    assert rows[0][1].case_uid == "11111111-1111-1111-1111-111111111111"
    assert rows[1][1].card_url.endswith("delo_id=1540006&new=")
    assert rows[0][1].result is None


def test_empty_schedule():
    html = """<html><body><form id="calformH"><input name="H_date" value="30.12.2026"></form>
    <div id="content"><div class="title">На 30.12.2026 дел не назначено<br>
    <div>Не все категории дел подлежат публикации</div></div></div></body></html>"""
    assert parse_schedule(html, date(2026, 12, 30)) == []
    with pytest.raises(ValueError):
        parse_schedule(html, DAY)


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.replace('value="29.12.2026"', 'value="28.12.2026"'),
        lambda s: s.replace("на 29.12.2026", "на 28.12.2026"),
        lambda s: s.replace("Время слушания", "Иное"),
        lambda s: s.replace("Уголовные дела - апелляция", "Неизвестный раздел"),
        lambda s: s.replace('href="/modules.php?', 'href="https://evil.example/modules.php?', 1),
        lambda s: s.replace("srv_num=1&amp;name_op", "srv_num=2&amp;name_op", 1),
        lambda s: s.replace("delo_id=4&amp;new=4", "delo_id=5&amp;new=4", 1),
        lambda s: s.replace('new=4">', 'new=4&amp;new=4">', 1),
        lambda s: s.replace("11111111-1111-1111-1111-111111111111", "не-идентификатор"),
        lambda s: s.replace(
            "22222222-2222-2222-2222-222222222222", "11111111-1111-1111-1111-111111111111"
        ),
        lambda s: s.replace("<td>1.</td>", "<td>2.</td>"),
        lambda s: s.replace("</form>", '<input name="captcha"></form>'),
    ],
)
def test_rejects_incorrect_schedule(page, change):
    with pytest.raises(ValueError):
        parse_schedule(change(page), DAY)


def test_act_link_does_not_replace_case_url(page):
    html = page.replace(
        "<td>Отложено</td><td></td>",
        '<td>Отложено</td><td><a href="/act">акт</a></td>',
    )
    first = parse_schedule(html, DAY)[0][1]
    assert "name_op=case" in first.card_url
    assert not first.act_links


def test_materials_are_identified(page):
    html = page.replace("Уголовные дела - первая инстанция", "Производство по материалам").replace(
        "delo_id=1540006", "delo_id=1610001"
    )
    assert parse_schedule(html, DAY)[1][0] == "materials"
