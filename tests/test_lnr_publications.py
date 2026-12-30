from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest
from scripts.lnr_publications import check_day

from harvester.http import Response

FIXTURES = Path(__file__).parent / "fixtures"
DAY = date(2026, 12, 29)


def response(html, status=200):
    return Response("https://vs.lnr.sudrf.ru/modules.php", status, html.encode("cp1251"))


def test_lnr_publication_checks_card_body():
    schedule = (FIXTURES / "lnr_schedule.html").read_text()
    schedule = schedule.replace(
        "<td>Отложено</td><td></td>", '<td>Отложено</td><td><a href="/unused">Акт</a></td>'
    )
    card = (FIXTURES / "lnr_card_redacted.html").read_text()
    with_text = card.replace(
        "</body>", '<div id="cont_doc1">' + "Судебный акт. " * 25 + "</div></body>"
    )
    client = Mock()
    client.get_once.side_effect = [response(schedule), response(card), response(with_text)]
    assert check_day(client, DAY) == dict(cases=2, linked=1, cards=2, decisions=2, texts=1)
    assert client.get_once.call_count == 3
    assert all("name_op=case" in call.args[0] for call in client.get_once.call_args_list[1:])


@pytest.mark.parametrize("status", [302, 403, 503])
def test_probe_stops_on_card_failure(status):
    schedule = (FIXTURES / "lnr_schedule.html").read_text()
    client = Mock()
    client.get_once.side_effect = [response(schedule), response("", status)]
    with pytest.raises(ValueError, match=str(status)):
        check_day(client, DAY)
    assert client.get_once.call_count == 2
