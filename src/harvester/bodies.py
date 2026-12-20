"""Полные тексты из строк PostgreSQL и проверенных объектов S3."""

from .text_store import text_store


def resolve_texts(rows) -> list[str]:
    digests = {row.text_sha256 for row in rows if row.plain_text is None}
    remote = text_store().get_many(digests) if digests else {}
    return [
        row.plain_text if row.plain_text is not None else remote[row.text_sha256] for row in rows
    ]
