"""Дамп базы в хранилище.

База не бесплатна, хоть сырьё и дороже: переразбор 2,7 миллиона страниц —
это часы, а когда появятся эмбеддинги, восстановление будет стоить недели
счёта. Но и дампов не должно копиться без счёта: они несут ФИО и занимают
место, за которое платят помегабайтно.
"""

from __future__ import annotations

import io
import subprocess
from datetime import date

import pytest

from harvester.dump import _connection_uri, _database_name, make_dump
from harvester.s3 import S3Store


class _Bucket:
    """Бакет в памяти: кладём, перечисляем, удаляем."""

    def __init__(self, keys: list[str] | None = None):
        self.keys = list(keys or [])
        self.deleted: list[str] = []
        self.dumped: list[str] = []

    def list_keys(self, prefix: str):
        return [k for k in self.keys if k.startswith(prefix)]

    def put_parts(self, key: str, chunks) -> int:
        contents = b"".join(chunks)
        if key not in self.keys:
            self.keys.append(key)
        self.dumped.append(key)
        return len(contents)

    def delete(self, key: str) -> None:
        self.keys.remove(key)
        self.deleted.append(key)


@pytest.fixture
def no_pg_dump(monkeypatch):
    """Подменяет pg_dump: тест про логику ротации, а не про Postgres."""

    class Process:
        code = 0

        def __init__(self, command, *, stdout):
            assert "-Fc" in command
            assert "-f" not in command
            assert stdout == subprocess.PIPE
            self.stdout = io.BytesIO(b"dump")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stdout.close()

        def wait(self):
            return self.code

        poll = wait

    monkeypatch.setattr("harvester.dump.subprocess.Popen", Process)
    return Process


def test_todays_dump_is_not_taken_twice(no_pg_dump) -> None:
    """Задание выгрузки будится каждые шесть часов, а дамп нужен раз в сутки.
    Проверка «сегодняшний уже есть» и делает частые побудки безопасными."""
    bucket = _Bucket(["dump/praktika-2026-08-20.dump"])

    assert make_dump(bucket, today=date(2026, 8, 20)) is None
    assert bucket.dumped == []


def test_force_takes_it_anyway(no_pg_dump) -> None:
    bucket = _Bucket(["dump/praktika-2026-08-20.dump"])

    assert make_dump(bucket, today=date(2026, 8, 20), force=True) is not None


def test_only_the_freshest_are_kept(no_pg_dump) -> None:
    """Держим по счёту, а не по возрасту.

    «Удалять старше недели» после недельного простоя оставило бы ноль
    копий — ровно тогда, когда они и нужны.
    """
    old = [f"dump/praktika-2026-08-{day:02d}.dump" for day in range(10, 19)]
    bucket = _Bucket(old)

    make_dump(bucket, today=date(2026, 8, 20), keep=3)

    assert sorted(bucket.list_keys("dump/")) == [
        "dump/praktika-2026-08-17.dump",
        "dump/praktika-2026-08-18.dump",
        "dump/praktika-2026-08-20.dump",
    ]


def test_raw_is_never_touched(no_pg_dump) -> None:
    """Ротация трогает только дампы: сырьё не удаляется никогда."""
    bucket = _Bucket(
        ["raw/aa/bb.html.zst"] + [f"dump/praktika-2026-08-{d:02d}.dump" for d in range(10, 19)]
    )

    make_dump(bucket, today=date(2026, 8, 20), keep=1)

    assert "raw/aa/bb.html.zst" in bucket.keys
    assert all(key.startswith("dump/") for key in bucket.deleted)


def test_database_name_survives_the_url() -> None:
    assert _database_name("postgresql+psycopg://localhost:5432/praktika") == "praktika"
    assert _database_name("postgresql+psycopg://u:p@host/praktika?sslmode=require") == "praktika"


def test_socket_url_does_not_dump_the_wrong_database() -> None:
    """Адрес через unix-сокет прежняя нарезка читала как базу «postgresql».

    Последний слэш там внутри параметра `?host=/var/run/postgresql`, а не
    перед именем базы. Дамп снимался не с той базы — молча и каждые шесть
    часов, пока сервер не начал ими заниматься по-настоящему.
    """
    socket_url = "postgresql+psycopg://sudrf@/praktika?host=/var/run/postgresql"

    assert _database_name(socket_url) == "praktika"
    assert socket_url.rsplit("/", 1)[-1] == "postgresql", "ради этого и заменили нарезку"

    # pg_dump получает адрес целиком, а не одно имя: подключение может
    # не совпасть с тем, что libpq угадает по умолчанию.
    # Слэши в параметре приезжают процентами — libpq их и ждёт в URI.
    assert (
        _connection_uri(socket_url) == "postgresql://sudrf@/praktika?host=%2Fvar%2Frun%2Fpostgresql"
    )


class _MultipartBucket(_Bucket):
    put_parts = S3Store.put_parts

    def __init__(self, *, reported_size=4):
        super().__init__(["dump/praktika-2026-08-19.dump"])
        self.bucket = "private"
        self._client = self
        self.reported_size = reported_size
        self.calls = []

    def create_multipart_upload(self, **kwargs):
        self.calls.append("create")
        return {"UploadId": "upload"}

    def upload_part(self, *, Body, PartNumber, **kwargs):
        self.calls.append(("part", PartNumber, Body))
        return {"ETag": f"etag-{PartNumber}"}

    def complete_multipart_upload(self, *, Key, MultipartUpload, **kwargs):
        self.calls.append("complete")
        assert MultipartUpload["Parts"] == [
            {"PartNumber": 1, "ETag": "etag-1"},
            {"PartNumber": 2, "ETag": "etag-2"},
        ]
        self.keys.append(Key)

    def abort_multipart_upload(self, **kwargs):
        self.calls.append("abort")

    def head_object(self, **kwargs):
        self.calls.append("head")
        return {"ContentLength": self.reported_size}


@pytest.mark.parametrize("exit_code,reported_size", [(0, 4), (1, 4), (0, 3)])
def test_streamed_dump_publishes_only_on_success_and_verifies_before_pruning(
    no_pg_dump, monkeypatch, exit_code, reported_size
) -> None:
    monkeypatch.setattr("harvester.dump._PART_SIZE", 3)
    no_pg_dump.code = exit_code
    bucket = _MultipartBucket(reported_size=reported_size)
    day = date(2026, 8, 20)
    parts = ["create", ("part", 1, b"dum"), ("part", 2, b"p")]
    if exit_code:
        with pytest.raises(subprocess.CalledProcessError) as error:
            make_dump(bucket, today=day, keep=1)
        assert error.value.cmd == ["pg_dump"]
        assert bucket.calls == [*parts, "abort"]
        assert bucket.keys == ["dump/praktika-2026-08-19.dump"]
        assert bucket.deleted == []
    elif reported_size != 4:
        with pytest.raises(RuntimeError, match="размер"):
            make_dump(bucket, today=day, keep=1)
        assert bucket.calls == [*parts, "complete", "head"]
        assert bucket.deleted == []
    else:
        assert make_dump(bucket, today=day, keep=1) == "dump/praktika-2026-08-20.dump"
        assert bucket.calls == [*parts, "complete", "head"]
        assert bucket.deleted == ["dump/praktika-2026-08-19.dump"]
