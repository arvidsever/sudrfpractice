"""Поиск по индексу.

Корпус собирается неделями, и поиск по нему работает на середине сбора.
Отсюда главное требование к нему: он не должен выглядеть полнее, чем есть.
«Найдено 12» без оговорки читается как «в природе двенадцать», хотя значит
«двенадцать в собранном на сегодня».
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

from sqlalchemy import create_engine, insert

from harvester.db.schema import case
from harvester.search import Query, run

CASES = [
    # (суд, картотека, номер, дата решения, судья, результат, акт)
    ("5kas.sudrf.ru", "g3", "88-1/2026", date(2026, 6, 1), "Белоусова Ю. К.", "ОТМЕНЕНО", True),
    ("5kas.sudrf.ru", "g3", "88-2/2026", date(2026, 7, 1), "Белоусова Ю. К.", "БЕЗ УДОВЛ.", True),
    ("5kas.sudrf.ru", "u3", "77-3/2026", date(2026, 5, 1), "Иванов И. И.", "БЕЗ УДОВЛ.", False),
    ("2kas.sudrf.ru", "g3", "88-4/2026", date(2026, 8, 1), "Петров П. П.", "ОТМЕНЕНО", None),
    # Нерассмотренное: даты решения нет, и в выдаче оно не должно быть первым.
    ("2kas.sudrf.ru", "g3", "88-5/2026", None, None, None, None),
]


def _seed(db_settings):
    engine = create_engine(db_settings.database_url)
    with engine.begin() as connection:
        for i, (court, cart, number, decided, judge, result, act) in enumerate(CASES):
            connection.execute(
                insert(case).values(
                    court_domain=court,
                    cartoteka_id=cart,
                    case_uid=f"uid-{i}",
                    case_number=number,
                    decision_date=decided,
                    judge=judge,
                    result=result,
                    act_published=act,
                )
            )
    return engine


def test_filters_narrow_together(db_settings) -> None:
    """Фасеты складываются через И: каждый следующий только сужает."""
    engine = _seed(db_settings)

    assert run(engine, Query(courts=("5kas.sudrf.ru",))).total == 3
    assert run(engine, Query(courts=("5kas.sudrf.ru",), cartoteki=("g3",))).total == 2
    assert (
        run(
            engine, Query(courts=("5kas.sudrf.ru",), cartoteki=("g3",), results=("ОТМЕНЕНО",))
        ).total
        == 1
    )
    engine.dispose()


def test_no_act_means_known_absent_not_unchecked(db_settings) -> None:
    """`act_published` трёхзначен, и `null` — это не `false`.

    «Текста нет» и «текст не проверяли» — разные состояния (262-ФЗ,
    этап 5.3). Фильтр, который их смешивает, обещает знание, которого нет.
    """
    engine = _seed(db_settings)

    assert run(engine, Query(with_act=True)).total == 2
    assert run(engine, Query(with_act=False)).total == 1, "только заведомо непубликуемое"
    assert run(engine, Query()).total == len(CASES), "без фильтра — все, включая непроверенные"
    engine.dispose()


def test_result_says_how_much_of_the_corpus_it_covers(db_settings) -> None:
    """Доля собранного — часть ответа, а не украшение."""
    engine = _seed(db_settings)

    found = run(engine, Query(courts=("5kas.sudrf.ru",)))
    assert found.collected_share == 3 / len(CASES)
    engine.dispose()


def test_newest_first_and_undecided_last(db_settings) -> None:
    """Практику ищут от нового к старому. Дела без даты решения — не самые
    свежие, а ещё не рассмотренные, и первыми им быть незачем."""
    engine = _seed(db_settings)

    numbers = [row["case_number"] for row in run(engine, Query()).rows]
    assert numbers[0] == "88-4/2026", "самое свежее решение вперёд"
    assert numbers[-1] == "88-5/2026", "нерассмотренное — в конец"
    engine.dispose()


def test_facets_count_inside_the_filter(db_settings) -> None:
    """Счётчик фасета обязан считать в уже суженной выдаче, иначе он врёт:
    «судья Иванов — 1» рядом с фильтром по гражданским, где его нет."""
    engine = _seed(db_settings)

    found = run(engine, Query(cartoteki=("g3",)), with_facets=True)
    judges = dict(found.facets["судья"])

    assert "Иванов И. И." not in judges, "судья уголовной картотеки в фасете гражданской"
    assert judges["Белоусова Ю. К."] == 2
    engine.dispose()


TEXTS = {
    # номер дела -> текст акта
    "88-1/2026": (
        "Суд кассационной инстанции полагает, что неустойка явно несоразмерна "
        "последствиям нарушения обязательства, в связи с чем подлежит снижению."
    ),
    "88-2/2026": (
        "Доводы о пропуске срока исковой давности отклонены: течение срока "
        "было прервано признанием долга."
    ),
}


def _seed_texts(engine):
    """Положить тексты двум делам. `tsv` считает сама база — колонка
    generated, и в этом весь смысл проверки: индекс и запрос обязаны
    ходить одним словарём."""
    from sqlalchemy import insert, select

    from harvester.db.schema import act, act_text

    with engine.begin() as connection:
        for number, text in TEXTS.items():
            case_pk = connection.execute(
                select(case.c.id).where(case.c.case_number == number)
            ).scalar_one()
            act_id = connection.execute(
                insert(act).values(case_pk=case_pk, text_number=1).returning(act.c.id)
            ).scalar_one()
            connection.execute(insert(act_text).values(act_id=act_id, plain_text=text))


def test_text_search_finds_by_word_form_not_by_substring(db_settings) -> None:
    """Полнотекст ищет словами, а не подстрокой: «несоразмерность»
    в запросе обязана найти «несоразмерна» в тексте. Это и делает русский
    словарь в `tsvector`; на `ilike` такой запрос не нашёл бы ничего."""
    engine = _seed(db_settings)
    _seed_texts(engine)

    found = run(engine, Query(text="несоразмерность неустойки"))

    assert found.total == 1
    assert found.rows[0]["case_number"] == "88-1/2026"
    engine.dispose()


def test_text_search_composes_with_facets(db_settings) -> None:
    """Слова — такое же сужение, как суд или дата, и складываются с ними."""
    engine = _seed(db_settings)
    _seed_texts(engine)

    assert run(engine, Query(text="срок давности")).total == 1
    assert run(engine, Query(text="срок давности", results=("ОТМЕНЕНО",))).total == 0
    engine.dispose()


def test_a_case_with_two_matching_acts_is_found_once(db_settings) -> None:
    """Дело — единица выдачи, акт — нет.

    У дела бывает несколько актов, и соединение вместо `EXISTS` размножило бы
    дело по числу совпавших текстов: «найдено 2» там, где дело одно.
    """
    from sqlalchemy import insert, select

    from harvester.db.schema import act, act_text

    engine = _seed(db_settings)
    _seed_texts(engine)
    with engine.begin() as connection:
        case_pk = connection.execute(
            select(case.c.id).where(case.c.case_number == "88-1/2026")
        ).scalar_one()
        act_id = connection.execute(
            insert(act).values(case_pk=case_pk, text_number=2).returning(act.c.id)
        ).scalar_one()
        connection.execute(
            insert(act_text).values(act_id=act_id, plain_text="Неустойка несоразмерна также.")
        )

    found = run(engine, Query(text="несоразмерна"))

    assert found.total == 1, "дело с двумя совпавшими актами — одно дело"
    assert len(found.rows) == 1
    engine.dispose()


def test_snippet_shows_why_it_matched(db_settings) -> None:
    """Без куска текста выдача не отвечает на вопрос «за что нашлось»."""
    engine = _seed(db_settings)
    _seed_texts(engine)

    row = run(engine, Query(text="несоразмерность")).rows[0]

    assert "«" in row["snippet"], f"совпадение должно быть выделено: {row['snippet']}"
    assert "несоразмерна" in row["snippet"]
    engine.dispose()


def test_texts_share_is_reported_only_when_asked_about_texts(db_settings) -> None:
    """Потолок полнотекста — доля разобранных актов, и он не равен полноте
    индекса. Ссылок на акты 1,6 млн, текстов 375 тысяч: поиск по словам
    видит четверть того, что видит поиск по реквизитам, и молчать об этом
    нельзя. Но и считать лишнего при обычном запросе незачем."""
    engine = _seed(db_settings)
    _seed_texts(engine)

    обычный = run(engine, Query())
    словами = run(engine, Query(text="неустойка"))

    assert обычный.texts_share == 0.0, "при обычном запросе тексты ни при чём"
    assert словами.texts_share == 1.0

    # И обратно: полный счёт корпуса — 2,9 с на 2,75 млн строк, и при
    # поиске по словам он не нужен, потому что потолок задают не дела.
    assert словами.collected_share == 0.0, "лишний счёт корпуса не оплачиваем"
    assert обычный.collected_share > 0
    engine.dispose()


def test_regional_index_does_not_dilute_texts_share(db_settings) -> None:
    """Областные суды начинали собираться без текстов. 09.11.2026 их
    миллион актов стоял в знаменателе, и выдача писала «разобрано 63 %»
    при фактических 99,96 %."""
    from harvester.db.schema import act
    from harvester.directories import courts

    engine = _seed(db_settings)
    _seed_texts(engine)
    regional = next(c.domain for c in courts() if c.level == "subject")
    with engine.begin() as connection:
        case_pk = connection.execute(
            insert(case)
            .values(
                court_domain=regional, cartoteka_id="g2s", case_uid="obl-1", case_number="33-1/2026"
            )
            .returning(case.c.id)
        ).scalar_one()
        connection.execute(insert(act).values(case_pk=case_pk, text_number=1))

    assert run(engine, Query(text="неустойка")).texts_share == 1.0
    engine.dispose()


def test_coverage_snapshot_shared_across_search_processes(db_settings) -> None:
    """Региональный текст не подменяет недостающий кассационный."""
    from sqlalchemy import select

    from harvester.coverage import refresh
    from harvester.db.schema import act, act_text
    from harvester.directories import courts

    engine = _seed(db_settings)
    _seed_texts(engine)
    regional = next(c.domain for c in courts() if c.level == "subject")
    with engine.begin() as conn:
        pk = conn.scalar(
            insert(case)
            .values(court_domain=regional, cartoteka_id="g2s", case_uid="obl", case_number="33-1")
            .returning(case.c.id)
        )
        regional_id = conn.scalar(insert(act).values(case_pk=pk, text_number=1).returning(act.c.id))
        conn.execute(insert(act_text).values(act_id=regional_id, plain_text="иной текст"))
        kas = conn.scalar(select(case.c.id).where(case.c.case_uid == "uid-0"))
        missing = conn.scalar(insert(act).values(case_pk=kas, text_number=2).returning(act.c.id))

    query = Query(text="неустойка")
    before = run(engine, query)
    assert before.texts_share == len(TEXTS) / (len(TEXTS) + 1)
    assert refresh(engine) == (len(TEXTS) + 1, len(TEXTS))
    with engine.begin() as conn:
        conn.execute(insert(act_text).values(act_id=missing, plain_text="иной текст"))

    reader = create_engine(db_settings.database_url)
    after = run(reader, query)
    assert after.texts_share == before.texts_share
    assert after.rows == before.rows
    refresh(engine)
    assert run(reader, query).texts_share == 1.0
    reader.dispose()
    engine.dispose()


def _seed_higher(engine):
    from harvester.db.schema import ksrf_decision, ksrf_decision_text, vsrf_act, vsrf_act_text

    with engine.begin() as connection:
        connection.execute(
            insert(vsrf_act).values(
                pdf_id=1, number="5-КГ26-1-К2", act_date=date(2026, 3, 1), case_type="CIVIL"
            )
        )
        connection.execute(
            insert(vsrf_act_text).values(pdf_id=1, plain_text="Суд снизил неустойку по статье 333.")
        )
        # Акт без текста: PDF ещё не брали. В поиск не попадает, в долю — да.
        connection.execute(insert(vsrf_act).values(pdf_id=2, number="АПЛ26-2", case_type="CIVIL"))
        connection.execute(
            insert(ksrf_decision).values(
                pdf_id=7, number="57-П/2026", kind="П", decision_date=date(2026, 2, 1)
            )
        )
        connection.execute(
            insert(ksrf_decision_text).values(pdf_id=7, plain_text="О соразмерности неустойки.")
        )


def test_higher_courts_answer_the_same_text_query(db_settings) -> None:
    from harvester.search import run_higher, wants_higher

    engine = _seed(db_settings)
    _seed_higher(engine)

    query = Query(text="неустойка")
    assert wants_higher(query) == ("www.vsrf.ru", "www.ksrf.ru")
    supreme = run_higher(engine, query, "www.vsrf.ru")
    assert [r["number"] for r in supreme.rows] == ["5-КГ26-1-К2"]
    assert supreme.rows[0]["url"].endswith("/stor_pdf/1")
    assert "«неустойку»" in supreme.rows[0]["snippet"]
    assert supreme.texts_share == 0.5
    assert run_higher(engine, query, "www.ksrf.ru").total == 1
    assert run_higher(engine, Query(text="алименты"), "www.vsrf.ru").total == 0


def test_higher_courts_stay_out_of_queries_about_facets_they_lack(db_settings) -> None:
    from harvester.search import higher_texts, wants_higher

    engine = _seed(db_settings)
    _seed_higher(engine)

    assert wants_higher(Query(text="неустойка", cartoteki=("g3",))) == ()
    assert wants_higher(Query(courts=("5kas.sudrf.ru",), text="неустойка")) == ()
    assert wants_higher(Query(courts=("www.ksrf.ru",), text="неустойка")) == ("www.ksrf.ru",)
    assert wants_higher(Query()) == ()
    assert [r["court_domain"] for r in higher_texts(engine, "57-П", 5)] == ["www.ksrf.ru"]
    assert higher_texts(engine, "АПЛ26-2", 5) == []


def test_one_case_is_followed_across_instances(db_settings) -> None:
    """Судебный УИД у дела один на все инстанции: по нему кассация
    находит своё производство в ВС, а акт ВС — кассацию под ним."""
    from sqlalchemy import update

    from harvester.db.schema import vsrf_act, vsrf_claim
    from harvester.search import instances, uid_of_supreme_act

    engine = _seed(db_settings)
    uid = "77RS0016-02-2023-023173-37"
    with engine.begin() as connection:
        connection.execute(
            update(case).where(case.c.case_number == "88-1/2026").values(judicial_uid=uid)
        )
        # ВС пишет УИД как придётся — встречается и строчными.
        connection.execute(
            insert(vsrf_claim).values(
                claim_id="c1", number="5-КГ26-1-К2", case_type="CIVIL", case_uid=uid.lower()
            )
        )
        connection.execute(
            insert(vsrf_act).values(
                pdf_id=1, claim_id="c1", case_type="CIVIL", act_kind="Определение"
            )
        )

    assert uid_of_supreme_act(engine, 1) == uid
    lines = instances(engine, uid)
    assert any("5kas.sudrf.ru  88-1/2026" in line for line in lines)
    assert any("www.vsrf.ru  5-КГ26-1-К2" in line for line in lines)
    assert any("stor_pdf/1" in line for line in lines)
    assert instances(engine, "") == []

    rows = {r["case_number"]: r["in_supreme"] for r in run(engine, Query()).rows}
    assert rows["88-1/2026"] is True and rows["88-2/2026"] is False


def test_count_cap_says_at_least_instead_of_counting_everything(db_settings) -> None:
    """Точный счёт по норме на живом корпусе — 8–12 с; потолок отвечает
    «не меньше N» и обязан сказать, что упёрся, а не выдать N за итог."""
    from sqlalchemy import insert, select

    from harvester.db.schema import act, norm_ref

    engine = _seed(db_settings)
    _seed_texts(engine)
    with engine.begin() as connection:
        for act_id in connection.execute(select(act.c.id)).scalars().all():
            connection.execute(
                insert(norm_ref).values(
                    source="act", doc_id=act_id, norms=["ГК:333"], parser_version=1
                )
            )

    query = Query(norms=("ГК:333",))
    assert run(engine, query).total == 2
    exact = run(engine, replace(query, count_cap=5))
    assert (exact.total, exact.capped) == (2, False), "под потолком счёт точный"
    capped = run(engine, replace(query, count_cap=1))
    assert (capped.total, capped.capped) == (1, True)
    # И те же числа, когда есть фильтр по делам и счёт идёт другим путём.
    with_court = replace(query, courts=("5kas.sudrf.ru",))
    assert (run(engine, replace(with_court, count_cap=1)).total, run(engine, with_court).total) == (
        1,
        2,
    )
    engine.dispose()


def test_date_order_pages_through_undecided_tail(db_settings) -> None:
    """Постраничный обход одним порядком: даты по убыванию, потом
    нерассмотренные. Два запроса вместо `NULLS LAST` не должны терять
    и дублировать строки на стыке страниц."""
    engine = _seed(db_settings)

    def numbers(offset: int, limit: int) -> list[str]:
        found = run(engine, Query(limit=limit, offset=offset))
        return [row["case_number"] for row in found.rows]

    whole = numbers(0, 10)
    assert whole[-1] == "88-5/2026"
    for size in (1, 2, 3, 4):
        paged = [n for offset in range(0, len(whole), size) for n in numbers(offset, size)]
        assert paged == whole, size
    engine.dispose()


def test_external_texts_preserve_search_and_headlines(db_settings, monkeypatch) -> None:
    from hashlib import sha256
    from types import SimpleNamespace

    from sqlalchemy import select, update

    from harvester import text_store
    from harvester.db.schema import act_text, ksrf_decision_text, vsrf_act_text
    from harvester.search import higher_texts, run_higher

    engine = _seed(db_settings)
    _seed_texts(engine)
    _seed_higher(engine)
    query = Query(text="неустойка", sort="relevance")
    domains = ("www.vsrf.ru", "www.ksrf.ru")
    local = run(engine, query)
    higher_local = [run_higher(engine, query, domain) for domain in domains]
    bodies = {}
    calls = []

    with engine.begin() as connection:
        for table in (act_text, ksrf_decision_text, vsrf_act_text):
            pk = next(iter(table.primary_key))
            for doc_id, value in connection.execute(select(pk, table.c.plain_text)):
                digest = sha256(value.encode()).hexdigest()
                bodies[digest] = value
                connection.execute(
                    update(table).where(pk == doc_id).values(plain_text=None, text_sha256=digest)
                )

    def get_many(digests):
        calls.append(set(digests))
        return {key: bodies[key] for key in digests}

    monkeypatch.setattr(text_store, "text_store", lambda: SimpleNamespace(get_many=get_many))

    assert run(engine, query) == local
    assert [run_higher(engine, query, domain) for domain in domains] == higher_local
    assert higher_texts(engine, "57-П", 5)[0]["plain_text"] == "О соразмерности неустойки."
    assert len(calls) == 4

    def unavailable(digests):
        raise OSError("проверочный отказ S3")

    monkeypatch.setattr(text_store, "text_store", lambda: SimpleNamespace(get_many=unavailable))
    partial = run(engine, query)
    assert partial.total == local.total
    assert partial.rows[0]["snippet"] is None
    engine.dispose()


def test_relevance_ties_have_stable_window_and_result_order(db_settings, monkeypatch):
    """При равных датах окно определяет ID акта, при равных датах и рангах — ID дела."""

    from harvester import search
    from harvester.db.schema import act, act_text

    monkeypatch.setattr(search, "RANK_WINDOW", 2)
    engine = create_engine(db_settings.database_url)
    with engine.begin() as conn:
        ids = []
        for i in range(3):
            case_id = conn.scalar(
                insert(case)
                .values(
                    court_domain="5kas.sudrf.ru",
                    cartoteka_id="g3",
                    case_uid=f"tie-{i}",
                    case_number=f"88-{i}/2026",
                    decision_date=date(2026, 6, 1),
                )
                .returning(case.c.id)
            )
            ids.append(case_id)
        # Обратный порядок вставки актов делает их id независимыми от id дел.
        for case_id in reversed(ids):
            act_id = conn.scalar(
                insert(act).values(case_pk=case_id, text_number=1).returning(act.c.id)
            )
            conn.execute(insert(act_text).values(act_id=act_id, plain_text="цессия"))

    found = run(engine, Query(text="цессия"))
    assert [row["case_number"] for row in found.rows] == ["88-1/2026", "88-0/2026"]
    engine.dispose()
