"""Прохождение капчи: перебор прочтений и отступление после отказа."""

from __future__ import annotations

import numpy as np
import pytest

from harvester.captcha.model import ARCH
from harvester.captcha.solve import candidates


class _FakeModel:
    """Модель с заданными вероятностями — чтобы проверять порядок кандидатов,
    а не саму сеть."""


def _probs(rows: list[list[float]]) -> np.ndarray:
    return np.asarray(rows, dtype=np.float32)


@pytest.fixture
def five_heads(monkeypatch):
    """Пять голов: четыре уверенные, пятая сомневается между 7 и 1."""
    probs = np.zeros((ARCH["HEADS"], ARCH["NC"]), dtype=np.float32)
    for head, digit in enumerate([1, 2, 3, 4]):
        probs[head, digit] = 0.99
        probs[head, (digit + 1) % 10] = 0.01
    probs[4, 7] = 0.55
    probs[4, 1] = 0.45

    monkeypatch.setattr("harvester.captcha.solve.probabilities", lambda *a, **k: probs)
    return probs


def test_first_candidate_is_the_argmax(five_heads) -> None:
    result = candidates(_FakeModel(), np.zeros((20, 64), dtype=np.float32))
    assert result[0][0] == "12347"


def test_least_confident_digit_is_swapped_first(five_heads) -> None:
    """Ошибается модель почти всегда в одной цифре, и вероятнее всего —
    в той, где она сомневалась сильнее. Значит её и проверяем второй."""
    result = candidates(_FakeModel(), np.zeros((20, 64), dtype=np.float32))
    assert result[1][0] == "12341"


def test_candidates_are_ordered_and_limited(five_heads) -> None:
    result = candidates(_FakeModel(), np.zeros((20, 64), dtype=np.float32), limit=3)
    assert len(result) == 3
    likelihoods = [likelihood for _, likelihood in result]
    assert likelihoods == sorted(likelihoods, reverse=True)
    assert len({text for text, _ in result}) == 3


def test_cooldown_blocks_further_requests() -> None:
    """После отказа суд не трогаем: продолжать стучаться — это и есть
    накопление блокировки."""
    from harvester.http import CourtClient, CourtOnCooldown

    client = CourtClient(bulk=False)
    try:
        client.back_off("2kas.sudrf.ru", 600, "проверка")
        assert client.cooldown_left("2kas.sudrf.ru") > 500
        with pytest.raises(CourtOnCooldown, match="паузы"):
            client.get("https://2kas.sudrf.ru/modules.php")
        # Другой суд не при чём.
        assert client.cooldown_left("5kas.sudrf.ru") == 0
    finally:
        from harvester.http import _COOLDOWNS

        _COOLDOWNS.clear()
        client.close()


def test_cooldown_is_shared_between_clients() -> None:
    """Клиент создаётся на каждую задачу, а суд один: следующая задача
    не должна начинать с того, чем предыдущая заслужила отказ."""
    from harvester.http import _COOLDOWNS, CourtClient

    first, second = CourtClient(bulk=False), CourtClient(bulk=False)
    try:
        first.back_off("3kas.sudrf.ru", 600, "проверка")
        assert second.cooldown_left("3kas.sudrf.ru") > 500
    finally:
        _COOLDOWNS.clear()
        first.close()
        second.close()


def test_throttle_marker_is_found_in_cp1251_bytes() -> None:
    """Маркер ищется до перекодировки — дешевле и раньше."""
    from harvester.http import _looks_throttled

    assert _looks_throttled("Информация временно недоступна".encode("cp1251"))
    assert not _looks_throttled("Всего по запросу найдено — 530".encode("cp1251"))


def test_throttle_survives_a_new_client() -> None:
    """Клиент создаётся на каждое окно обхода. Если бы дроссель жил
    в экземпляре, соседние окна одного суда стреляли бы подряд без паузы."""
    import time

    from harvester.http import _LAST_REQUEST, CourtClient

    _LAST_REQUEST.clear()
    first = CourtClient(bulk=False)
    try:
        first._throttle("2kas.sudrf.ru")
        stamp = _LAST_REQUEST["2kas.sudrf.ru"]

        second = CourtClient(bulk=False)
        try:
            started = time.monotonic()
            second._throttle("2kas.sudrf.ru")
            waited = time.monotonic() - started
        finally:
            second.close()

        assert waited >= 2.5, "новый клиент обязан дождаться паузы предыдущего"
        assert _LAST_REQUEST["2kas.sudrf.ru"] > stamp
    finally:
        _LAST_REQUEST.clear()
        first.close()


def test_silent_form_is_treated_as_a_gate(monkeypatch) -> None:
    """С истёкшим токеном платформа тихо отдаёт форму поиска вместо выдачи.

    Ни таблицы, ни блока ошибки, ни фразы «проверочный код», по которой
    ворота опознаются, — вердикт `unknown`. 20.08.2026 на этом умерло
    больше тысячи окон, все на первой странице и все у капчевых судов:
    решатель не звали, потому что ворот никто не увидел.
    """
    from harvester.guards import Verdict, classify

    form = "<html><body><div class='col col_content'>СУДЕБНОЕ ДЕЛОПРОИЗВОДСТВО</div></body></html>"
    assert classify(form).verdict is Verdict.UNKNOWN, "фикстура должна быть неопознанной"


def test_captcha_is_the_image_next_to_its_field_not_the_first_on_the_page() -> None:
    """03.10.2026 Апелляционный военный суд встроил в страницу рекламные
    баннеры картинками, до и после формы. Решатель брал первую картинку
    на странице и пытался прочитать баннер мессенджера: «не PNG»."""
    from harvester.captcha.gate import extract_challenge

    banner = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQ=="
    captcha = "data: image/png;base64, iVBORw0KGgoAAAANSUhEUgAAAGQ="
    html = f"""
        <div><img src="{banner}"></div>
        <table><tr><td>
            <img src="{captcha}" style="border: 1px solid #4a739d;">
            <input name="captchaid" type="hidden" value="u6evv74uroigip8jsa6v8cue75">
        </td></tr></table>
        <div><img src="{banner}"></div>
    """

    challenge = extract_challenge(html)

    assert challenge is not None
    assert challenge.png.startswith(b"\x89PNG"), "взят баннер, а не капча"
    assert challenge.captchaid == "u6evv74uroigip8jsa6v8cue75"


@pytest.mark.parametrize(
    ("response_kind", "status", "confirmed"),
    [
        ("unknown", 200, False),
        ("no_data", 200, False),
        ("throttled", 200, False),
        ("listing", 503, False),
        ("no_counter", 200, False),
        ("listing", 200, True),
    ],
)
def test_only_counted_http_200_listing_confirms_token(
    monkeypatch,
    listing_captcha_gate,
    listing_bad_new,
    temporarily_unavailable,
    listing_acts,
    response_kind,
    status,
    confirmed,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from harvester.http import CourtClient, Response

    url = "https://3kas.sudrf.ru/modules.php"
    html = {
        "unknown": "<html><body>Служебная страница</body></html>",
        "no_counter": '<table id="tablcont"></table>',
        "no_data": listing_bad_new,
        "throttled": temporarily_unavailable,
        "listing": listing_acts,
    }[response_kind]
    challenge = SimpleNamespace(captchaid="fixture", png=b"png")
    solver = Mock()
    solver.cached.return_value = None
    solver.read.return_value = [("12345", 1.0)]
    monkeypatch.setattr("harvester.captcha.gate.extract_challenge", lambda _: challenge)
    client = CourtClient(captcha=solver, captcha_form_url=lambda _: url)
    client.get = Mock(
        side_effect=[
            Response(url, 200, listing_captcha_gate.encode("cp1251", errors="replace")),
            Response(url, 200, b"<html></html>"),
            Response(url, status, html.encode("cp1251", errors="replace")),
        ]
    )
    try:
        response = client.get_passing_captcha(url)
        assert response.status_code == status
        if confirmed:
            solver.accept.assert_called_once_with("3kas.sudrf.ru", challenge, "12345")
        else:
            solver.accept.assert_not_called()
        assert client.get.call_count == 3
    finally:
        client.close()


def test_refusal_propagates_only_error_pages(monkeypatch, listing_captcha_gate):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from harvester.http import CaptchaNotPassed, CourtClient, Response

    url = "https://2kas.sudrf.ru/modules.php"
    payload = listing_captcha_gate.encode("cp1251")
    solver = Mock()
    solver.cached.return_value = None
    solver.read.return_value = [("12345", 1.0)]
    monkeypatch.setattr(
        "harvester.captcha.gate.extract_challenge", lambda _: SimpleNamespace(captchaid="fixture")
    )
    with CourtClient(captcha=solver, captcha_form_url=lambda _: url) as client:
        client.back_off = Mock()
        client.get = Mock(
            side_effect=[
                Response(url, 200, payload),
                Response(url, 200, b"form"),
                Response(url + "?captcha=12345", 200, payload, headers={"test": "secret"}),
            ]
        )
        with pytest.raises(CaptchaNotPassed) as caught:
            client.get_passing_captcha(url)
        assert caught.value.responses == (Response(url, 200, payload),)
        client.back_off.assert_called_once()
        solver.accept.assert_not_called()
