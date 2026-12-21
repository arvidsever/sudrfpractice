"""Снимок охвата текстов для поиска по судам кассации и апелляции."""

from sqlalchemy import Connection, Engine, create_engine, func, select
from sqlalchemy.dialects.postgresql import insert

from .config import settings
from .db.schema import act, act_text, case, search_coverage
from .directories import courts

TEXT_LEVELS = ("cassation", "appeal")


def count_coverage(connection: Connection):
    """В обоих счётчиках одинаковые суды, иначе тексты субъектов завышают долю."""
    domains = [c.domain for c in courts() if c.level in TEXT_LEVELS]
    return connection.execute(
        select(func.count(), func.count(act_text.c.act_id))
        .select_from(
            act.join(case, case.c.id == act.c.case_pk).outerjoin(
                act_text, act_text.c.act_id == act.c.id
            )
        )
        .where(case.c.court_domain.in_(domains))
    ).one()


def get_counts(connection: Connection):
    """До первого заполнения считаем точно. Сбой таймера оставляет прошлый снимок."""
    row = connection.execute(
        select(search_coverage.c.acts, search_coverage.c.texts).where(search_coverage.c.id == 1)
    ).first()
    return row if row is not None else count_coverage(connection)


def refresh(engine: Engine) -> tuple[int, int]:
    with engine.begin() as connection:
        acts, texts = count_coverage(connection)
        statement = insert(search_coverage).values(
            id=1, acts=acts, texts=texts, updated_at=func.now()
        )
        connection.execute(
            statement.on_conflict_do_update(
                index_elements=[search_coverage.c.id],
                set_={"acts": acts, "texts": texts, "updated_at": func.now()},
            )
        )
    return acts, texts


if __name__ == "__main__":
    print(*refresh(create_engine(settings.database_url)))
