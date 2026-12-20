import hashlib
import multiprocessing
from concurrent.futures import ProcessPoolExecutor

import pytest
import zstandard
from botocore.exceptions import ClientError

from harvester.text_store import TextStore


class Store:
    bucket = "test"

    def __init__(self):
        self.items = {}
        self._client = self

    def get_bytes(self, key):
        if key not in self.items:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return self.items[key]

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch):
        assert IfNoneMatch == "*"
        if Key in self.items:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.items[Key] = Body


def test_verified_roundtrip_and_cache(tmp_path):
    backend = Store()
    store = TextStore(backend, tmp_path, 200)
    digest = store.put_verified("Привет суд")
    assert digest == hashlib.sha256("Привет суд".encode()).hexdigest()
    assert store.get(digest) == "Привет суд"
    backend.items.clear()
    assert store.get_many([digest, digest]) == {digest: "Привет суд"}
    assert sum(p.stat().st_size for p in tmp_path.glob("*/*") if p.name != ".lock") <= 200


def test_corrupt_remote_copy_rejected(tmp_path):
    backend = Store()
    store = TextStore(backend, tmp_path)
    digest = store.put_verified("суд")
    backend.items[store._key(digest)] = b"bad"
    with pytest.raises(zstandard.ZstdError):
        store.get(digest)


def test_lru_limit(tmp_path):
    backend = Store()
    store = TextStore(backend, tmp_path, 30)
    for value in ("hello there", "another text", "third thing"):
        store.get(store.put_verified(value))
    assert sum(p.stat().st_size for p in tmp_path.glob("*/*") if p.name != ".lock") <= 30


def test_unwritable_cache_does_not_hide_remote_text(tmp_path):
    backend = Store()
    blocked = tmp_path / "not_a_directory"
    blocked.write_text("test")
    store = TextStore(backend, blocked)
    digest = store.put_verified("Суд рассматривает дело.")
    assert store.get(digest) == "Суд рассматривает дело."


def test_put_checks_bytes_even_if_digest_already_exists(tmp_path):
    backend = Store()
    store = TextStore(backend, tmp_path)
    digest = store.put_verified("Проверяемый акт")
    backend.items[store._key(digest)] = zstandard.ZstdCompressor().compress(b"another text")
    with pytest.raises(ValueError, match="контрольная сумма"):
        store.put_verified("Проверяемый акт")


def _read_many_from_shared_cache(tmp_path, start):
    store = TextStore(Store(), tmp_path, 200)
    for count in range(10):
        value = f"Определение по делу {start}-{count}"
        assert store.get(store.put_verified(value)) == value


def test_separate_processes_keep_shared_cache_within_limit(tmp_path):
    with ProcessPoolExecutor(2, mp_context=multiprocessing.get_context("spawn")) as workers:
        futures = [
            workers.submit(_read_many_from_shared_cache, tmp_path, start) for start in range(2)
        ]
        for future in futures:
            future.result()
    files = [p for p in tmp_path.glob("*/*") if not p.name.startswith(".")]
    assert files and sum(p.stat().st_size for p in files) <= 200
