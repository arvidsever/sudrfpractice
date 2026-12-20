"""Проверяемое хранилище текстов судебных актов."""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import re
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock

import zstandard
from botocore.exceptions import ClientError

from .s3 import S3Store

CACHE_LIMIT = 2 * 1024**3
log = logging.getLogger(__name__)


class TextStore:
    def __init__(self, store=None, cache_dir=None, cache_limit=CACHE_LIMIT):
        self._store = store
        self.cache_dir = Path(
            cache_dir or os.environ.get("HARVESTER_TEXT_CACHE", "~/.cache/sudrfpractice/texts")
        ).expanduser()
        # Ограничиваем каждый каталог отдельно, чтобы на промахе не
        # перечитывать сотни тысяч файлов всего кеша.
        self._shards = max(1, min(256, cache_limit // (8 * 1024**2)))
        self._shard_limit = cache_limit // self._shards
        self._store_lock = Lock()
        self._pool = ThreadPoolExecutor(max_workers=8)

    @property
    def store(self):
        if self._store is None:
            with self._store_lock:
                if self._store is None:
                    self._store = S3Store()
        return self._store

    @staticmethod
    def _key(digest: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("некорректная контрольная сумма")
        return f"texts/v1/{digest[:2]}/{digest}.zst"

    @staticmethod
    def _decode(blob: bytes, digest: str) -> str:
        data = zstandard.ZstdDecompressor().decompress(blob)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("контрольная сумма текста не совпадает")
        return data.decode("utf-8")

    def put_verified(self, text: str) -> str:
        data = text.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        key = self._key(digest)
        try:
            blob = self.store.get_bytes(key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in ("NoSuchKey", "404", "NotFound"):
                raise
            try:
                self.store._client.put_object(
                    Bucket=self.store.bucket,
                    Key=key,
                    Body=zstandard.ZstdCompressor().compress(data),
                    IfNoneMatch="*",
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") not in ("PreconditionFailed", "412"):
                    raise
            blob = self.store.get_bytes(key)
        self._decode(blob, digest)
        return digest

    def _cached(self, path: Path, digest: str) -> str | None:
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with (path.parent / ".lock").open("a+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    value = self._decode(path.read_bytes(), digest)
                except FileNotFoundError:
                    return None
                except (ValueError, zstandard.ZstdError):
                    path.unlink(missing_ok=True)
                    return None
                os.utime(path, None)
                return value
        except OSError:
            log.debug("кеш текстов недоступен", exc_info=True)
            return None

    def _remember(self, path: Path, blob: bytes) -> None:
        if len(blob) > self._shard_limit:
            return
        try:
            with (path.parent / ".lock").open("a+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if path.exists():
                    os.utime(path, None)
                    return
                with os.scandir(path.parent) as entries:
                    sizes = [
                        (entry.name, entry.stat())
                        for entry in entries
                        if re.fullmatch(r"[0-9a-f]{64}", entry.name)
                    ]
                total = sum(st.st_size for _, st in sizes)
                if total + len(blob) > self._shard_limit:
                    for name, st in sorted(sizes, key=lambda item: item[1].st_mtime_ns):
                        (path.parent / name).unlink()
                        total -= st.st_size
                        if total + len(blob) <= self._shard_limit:
                            break
                pending = path.parent / ".pending"
                try:
                    pending.write_bytes(blob)
                    pending.replace(path)
                finally:
                    pending.unlink(missing_ok=True)
        except OSError:
            log.debug("не удалось записать текст в кеш", exc_info=True)

    def get(self, digest: str) -> str:
        key = self._key(digest)
        shard = int(digest[:2], 16) % self._shards
        path = self.cache_dir / f"{shard:02x}" / digest
        if self._shard_limit > 0 and (cached := self._cached(path, digest)) is not None:
            return cached
        blob = self.store.get_bytes(key)
        value = self._decode(blob, digest)
        if self._shard_limit > 0:
            self._remember(path, blob)
        return value

    def get_many(self, digests: Iterable[str]) -> dict[str, str]:
        unique = list(dict.fromkeys(digests))
        return dict(zip(unique, self._pool.map(self.get, unique), strict=True))


_default_store: TextStore | None = None
_default_lock = Lock()


def text_store() -> TextStore:
    global _default_store
    with _default_lock:
        if _default_store is None:
            _default_store = TextStore()
        return _default_store
