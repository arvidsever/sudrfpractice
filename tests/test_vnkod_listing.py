from pathlib import Path

import pytest

from harvester.guards import CompletenessError, Verdict, classify
from harvester.parse.listing import parse_listing

FIXTURES = Path(__file__).parent / "fixtures"
DOMAIN = "oblsud.sam.sudrf.ru"


@pytest.fixture
def listing():
    return (FIXTURES / "samara_vnkod_listing.html").read_text()


def parse(html):
    return parse_listing(html, court_domain=DOMAIN, cartoteka_id="g2s", vnkod=True)


def test_vintage_listing_counters_and_links(listing):
    assert classify(listing).verdict is Verdict.UNKNOWN
    state = classify(listing, vnkod=True)
    assert (state.verdict, state.total, state.shown_range, state.page_size) == (
        Verdict.LISTING,
        2,
        (1, 2),
        20,
    )
    page = parse(listing)
    assert len(page.rows) == 2
    assert page.rows[0].case_id == "101"
    assert page.rows[0].case_uid == "11111111-1111-1111-1111-111111111111"
    assert page.rows[0].act_links[0].number is None
    assert page.rows[0].act_links[0].text_number == 1
    assert page.rows[1].act_links == []


def test_vintage_empty_needs_confirmation():
    html = (FIXTURES / "samara_vnkod_empty.html").read_text()
    state = classify(html, vnkod=True)
    assert state.verdict is Verdict.NO_DATA
    assert state.needs_confirmation
    assert classify(html).verdict is Verdict.UNKNOWN
    assert (
        classify(html.replace("не найдено.", "не найдено!"), vnkod=True).verdict is Verdict.UNKNOWN
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.replace("по <b>2</b>", "по <b>3</b>"),
        lambda s: s.replace("Всего по запросу найдено", "Число записей"),
        lambda s: s.replace("Информация по делу", "Другое"),
        lambda s: s.replace("_deloId=1540005", "_deloId=42", 1),
        lambda s: s.replace("_new=5", "_new=0", 1),
        lambda s: s.replace("_doc=1", "_doc=9999999999", 1),
        lambda s: s.replace("_doc=1", "_doc=0", 1),
        lambda s: s.replace("_id=101&amp;_uid=111", "_id=999&amp;_uid=111", 1),
    ],
)
def test_vintage_rejects_unverified_pages(listing, change):
    with pytest.raises((CompletenessError, ValueError)):
        parse(change(listing))
