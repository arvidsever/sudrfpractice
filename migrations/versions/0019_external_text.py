"""Тексты в S3, поисковые векторы в PostgreSQL."""

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

TABLES = ("act_text", "ksrf_decision_text", "vsrf_act_text", "kad_doc_text")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("""
        CREATE FUNCTION maintain_act_vector() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.plain_text IS NOT NULL THEN
                NEW.tsv := to_tsvector('russian', NEW.plain_text);
                NEW.text_sha256 := NULL;
            ELSIF TG_OP = 'UPDATE' THEN
                IF OLD.plain_text IS NOT NULL AND NEW.text_sha256 IS DISTINCT FROM
                    encode(sha256(convert_to(OLD.plain_text, 'UTF8')), 'hex') THEN
                    RAISE EXCEPTION 'Объект не соответствует исходному тексту';
                END IF;
                IF OLD.plain_text IS NULL AND NEW.text_sha256 IS DISTINCT FROM OLD.text_sha256 THEN
                    RAISE EXCEPTION 'Замена ссылки без исходного текста';
                END IF;
                NEW.tsv := OLD.tsv;
            ELSE
                RAISE EXCEPTION 'Для нового акта нужен исходный текст';
            END IF;
            RETURN NEW;
        END $$;
    """)
    for table in TABLES:
        op.execute(f"""
            ALTER TABLE {table}
                ALTER COLUMN tsv DROP EXPRESSION,
                ALTER COLUMN plain_text DROP NOT NULL,
                ADD COLUMN text_sha256 varchar(64),
                ADD CONSTRAINT {table}_body CHECK (
                    (plain_text IS NOT NULL) <> (text_sha256 IS NOT NULL)
                ) NOT VALID
        """)
        op.execute(f"""
            CREATE TRIGGER maintain_act_vector
            BEFORE INSERT OR UPDATE OF plain_text, text_sha256 ON {table}
            FOR EACH ROW EXECUTE FUNCTION maintain_act_vector()
        """)


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"""
            ALTER TABLE {table} ALTER COLUMN plain_text SET NOT NULL;
            DROP TRIGGER maintain_act_vector ON {table};
            ALTER TABLE {table} DROP COLUMN text_sha256, DROP COLUMN tsv;
            ALTER TABLE {table} ADD COLUMN tsv tsvector
                GENERATED ALWAYS AS (to_tsvector('russian', plain_text)) STORED;
            CREATE INDEX ix_{table}_tsv ON {table} USING gin (tsv);
        """)
    op.execute("DROP FUNCTION maintain_act_vector()")
