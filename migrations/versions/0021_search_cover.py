"""Покрывающие индексы для отбора кандидатов и подсчёта дел СОЮ.

При поиске по тексту GIN даёт идентификаторы актов. Для каждого совпадения
нужны ссылка на дело, суд и дата. Полные строки дел читаем уже для выдачи.
"""

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_act_search_cover", "act (id) INCLUDE (case_pk)"),
    ("ix_case_search_cover", '"case" (id) INCLUDE (court_domain, decision_date)'),
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, target in INDEXES:
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {target}")
            # После прерванного CONCURRENTLY имя уже занято, но индекс не работает.
            if not op.get_context().as_sql:
                valid = (
                    op.get_bind()
                    .exec_driver_sql(
                        f"SELECT indisvalid FROM pg_index WHERE indexrelid = '{name}'::regclass"
                    )
                    .scalar_one()
                )
                if not valid:
                    raise RuntimeError(f"Индекс {name} недействителен, требуется перестроение")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, _ in reversed(INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
