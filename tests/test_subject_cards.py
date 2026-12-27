from types import SimpleNamespace
from unittest.mock import Mock

from scripts import subject_cards


def test_low_space_prevents_lock_and_collection(monkeypatch):
    monkeypatch.setattr(subject_cards, "Settings", lambda: SimpleNamespace(raw_root="/"))
    monkeypatch.setattr(
        subject_cards.shutil,
        "disk_usage",
        lambda _: SimpleNamespace(free=subject_cards.MIN_FREE - 1),
    )
    lock = Mock()
    monkeypatch.setattr(subject_cards, "claim_harvest_lock", lock)
    assert subject_cards.main() == 0
    lock.assert_not_called()


def test_busy_harvester_stops(monkeypatch):
    monkeypatch.setattr(subject_cards, "Settings", lambda: SimpleNamespace(raw_root="/"))
    monkeypatch.setattr(
        subject_cards.shutil,
        "disk_usage",
        lambda _: SimpleNamespace(free=subject_cards.MIN_FREE),
    )

    def busy(_):
        raise subject_cards.AlreadyHarvesting("busy")

    monkeypatch.setattr(subject_cards, "claim_harvest_lock", busy)
    assert subject_cards.main() == 75


def test_rotation_skips_empty_and_advances_before_fetch(monkeypatch, tmp_path):
    monkeypatch.setattr(
        subject_cards,
        "courts",
        lambda: [
            SimpleNamespace(domain="a", level="subject", has_captcha=False),
            SimpleNamespace(domain="b", level="subject", has_captcha=False),
            SimpleNamespace(domain="c", level="subject", has_captcha=True),
            SimpleNamespace(domain="d", level="subject", has_captcha=False),
            SimpleNamespace(domain="e", level="cassation", has_captcha=False),
        ],
    )
    pending = Mock(side_effect=lambda _, domain, __, **kwargs: [] if domain == "d" else [domain])
    monkeypatch.setattr(subject_cards, "pending_cards", pending)
    cursor = tmp_path / "last"
    assert subject_cards.choose_court(None, cursor) == "a"
    assert cursor.read_text() == "a"
    assert subject_cards.choose_court(None, cursor) == "b"
    assert subject_cards.choose_court(None, cursor) == "a"
    assert [call.args[1] for call in pending.call_args_list] == ["a", "b", "d", "a"]
    assert all(call.args[2] == 1 and call.kwargs["with_act"] for call in pending.call_args_list)


def test_one_batch_uses_regular_collector(monkeypatch):
    context = Mock()
    engine = Mock()
    connection = object()
    context.__enter__ = Mock(return_value=connection)
    context.__exit__ = Mock()
    engine.connect.return_value = context
    settings = SimpleNamespace(raw_root="/", database_url="unused")
    monkeypatch.setattr(subject_cards, "Settings", lambda: settings)
    monkeypatch.setattr(
        subject_cards.shutil,
        "disk_usage",
        lambda _: SimpleNamespace(free=subject_cards.MIN_FREE),
    )
    monkeypatch.setattr(subject_cards, "claim_harvest_lock", Mock())
    monkeypatch.setattr(subject_cards, "create_engine", lambda _: engine)
    choose = Mock(return_value="example.sudrf.ru")
    monkeypatch.setattr(subject_cards, "choose_court", choose)
    collect = Mock(return_value=SimpleNamespace(cards=50, texts=50, failed=0))
    monkeypatch.setattr(subject_cards, "collect_cards", collect)
    monkeypatch.setattr(subject_cards.time, "monotonic", lambda: 10)

    assert subject_cards.main() == 0

    choose.assert_called_once_with(connection)
    collect.assert_called_once_with(
        "example.sudrf.ru",
        settings=settings,
        limit=100,
        with_act=True,
        until=10 + 15 * 60,
    )
    context.__exit__.assert_called_once()
    engine.dispose.assert_called_once()


def test_rotation_includes_confirmed_court_but_skips_unconfirmed(monkeypatch, tmp_path):
    from harvester.directories import court

    monkeypatch.setattr(
        subject_cards,
        "courts",
        lambda: [
            court("kraevoi.krd.sudrf.ru"),
            court("oblsud.mo.sudrf.ru"),
            court("vs.hak.sudrf.ru"),
        ],
    )
    pending = Mock(return_value=[1])
    monkeypatch.setattr(subject_cards, "pending_cards", pending)
    assert subject_cards.choose_court(None, tmp_path / "last") == "oblsud.mo.sudrf.ru"
    pending.assert_called_once_with(None, "oblsud.mo.sudrf.ru", 1, with_act=True)
