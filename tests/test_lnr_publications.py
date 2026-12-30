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


def test_monthly_selects_last_tuesday_across_new_year():
    from scripts.lnr_publications import monthly_days

    assert monthly_days(date(2027, 1, 1)) == (date(2026, 11, 17), date(2026, 10, 27))
    assert monthly_days(date(2026, 12, 29)) == (date(2026, 11, 17), date(2026, 10, 27))


def test_monthly_stops_fetching_cards_after_text():
    schedule = (FIXTURES / "lnr_schedule.html").read_text()
    card = (FIXTURES / "lnr_card_redacted.html").read_text()
    with_text = card.replace(
        "</body>", '<div id="cont_doc1">' + "Судебный акт. " * 25 + "</div></body>"
    )
    client = Mock()
    client.get_once.side_effect = [response(schedule), response(with_text)]
    result = check_day(client, DAY, stop_on_text=True)
    assert result["texts"] == 1 and result["cards"] == 1
    assert client.get_once.call_count == 2


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"cases": 0, "linked": 0, "cards": 0, "decisions": 0, "texts": 0}, "нет рассмотренных"),
        (
            {"cases": 1, "linked": 0, "cards": 1, "decisions": 1, "texts": 0},
            "тексты в выборке не найдены",
        ),
        ({"cases": 1, "linked": 1, "cards": 1, "decisions": 0, "texts": 0}, "найдены ссылки"),
        (
            {"cases": 1, "linked": 1, "cards": 1, "decisions": 1, "texts": 1},
            "найден предполагаемый текст",
        ),
    ],
)
def test_monthly_logs_outcome_and_stops_on_text(monkeypatch, caplog, result, expected):
    import sys

    from scripts import lnr_publications as script

    monkeypatch.setattr(sys, "argv", ["lnr_publications", "--monthly"])
    monkeypatch.setattr(script, "claim_harvest_lock", Mock())
    monkeypatch.setattr(script.time, "sleep", Mock())
    context = Mock()
    context.__enter__ = Mock(return_value=Mock())
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(script, "CourtClient", Mock(return_value=context))
    check = Mock(return_value=result)
    monkeypatch.setattr(script, "check_day", check)
    with caplog.at_level("INFO", logger=script.__name__):
        assert script.main() == 0
    assert expected in caplog.text
    assert check.call_count == (1 if result["texts"] else 2)
    assert all(call.kwargs == {"stop_on_text": True} for call in check.call_args_list)


def test_monthly_failure_stops_without_leaking_url(monkeypatch, caplog):
    import sys

    from scripts import lnr_publications as script

    monkeypatch.setattr(sys, "argv", ["lnr_publications", "--monthly"])
    monkeypatch.setattr(script, "claim_harvest_lock", Mock())
    monkeypatch.setattr(script.time, "sleep", Mock())
    context = Mock()
    context.__enter__ = Mock(return_value=Mock())
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(script, "CourtClient", Mock(return_value=context))
    check = Mock(side_effect=RuntimeError("https://court.example/secret"))
    monkeypatch.setattr(script, "check_day", check)
    assert script.main() == 1
    assert check.call_count == 1
    assert "RuntimeError" in caplog.text and "court.example" not in caplog.text


@pytest.mark.parametrize("argv", [[], ["--monthly", "2026-12-29"]])
def test_cli_rejects_missing_or_conflicting_arguments(monkeypatch, argv):
    import sys

    from scripts import lnr_publications as script

    monkeypatch.setattr(sys, "argv", ["lnr_publications", *argv])
    with pytest.raises(SystemExit) as exc:
        script.main()
    assert exc.value.code == 2


def test_manual_cli_preserves_stdout_and_continues_sample(monkeypatch, capsys):
    import sys

    from scripts import lnr_publications as script

    monkeypatch.setattr(sys, "argv", ["lnr_publications", "2026-12-29"])
    monkeypatch.setattr(script, "claim_harvest_lock", Mock())
    monkeypatch.setattr(script.time, "sleep", Mock())
    context = Mock()
    context.__enter__ = Mock(return_value=Mock())
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(script, "CourtClient", Mock(return_value=context))
    result = {"cases": 2, "linked": 1, "cards": 2, "decisions": 2, "texts": 1}
    check = Mock(return_value=result)
    monkeypatch.setattr(script, "check_day", check)
    assert script.main() == 0
    assert capsys.readouterr().out.strip() == str(result)
    assert check.call_args.args[1] == DAY
    assert check.call_args.kwargs == {"stop_on_text": False}
