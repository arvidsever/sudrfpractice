"""S3-совместимое хранилище: тонкая обёртка над boto3.

Отдельно от `archive.py` намеренно: там логика «что и куда выгружать»,
и она проверяется тестами без сети; здесь — только разговор с бакетом.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from pathlib import Path

from .config import settings

log = logging.getLogger("harvester.s3")


class S3Store:
    """Клиент бакета. Ключи и секреты — только из окружения."""

    def __init__(
        self,
        bucket: str | None = None,
        endpoint_url: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
    ):
        import boto3

        self.bucket = bucket or settings.s3_bucket
        if not self.bucket:
            raise ValueError("не задан бакет: HARVESTER_S3_BUCKET")

        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url or settings.s3_endpoint_url or None,
            region_name=settings.s3_region or None,
            aws_access_key_id=access_key or settings.s3_access_key or None,
            aws_secret_access_key=secret_key or settings.s3_secret_key or None,
        )

    def list_keys(self, prefix: str) -> Iterator[str]:
        paginator = self._client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                yield item["Key"]

    def put_file(self, key: str, path: Path) -> None:
        self._client.upload_file(str(path), self.bucket, key)

    def put_parts(self, key: str, chunks: Iterable[bytes]) -> int:
        """Опубликовать объект после полного чтения источника и сверить размер."""
        client = self._client
        upload = client.create_multipart_upload(Bucket=self.bucket, Key=key)["UploadId"]
        parts = []
        size = 0
        try:
            for number, chunk in enumerate(chunks, 1):
                if number > 10_000:
                    raise ValueError("дамп превышает предел в 10 000 частей S3")
                result = client.upload_part(
                    Bucket=self.bucket, Key=key, UploadId=upload, PartNumber=number, Body=chunk
                )
                parts.append({"PartNumber": number, "ETag": result["ETag"]})
                size += len(chunk)
            if not parts:
                raise ValueError("пустой дамп")
            client.complete_multipart_upload(
                Bucket=self.bucket, Key=key, UploadId=upload, MultipartUpload={"Parts": parts}
            )
        except BaseException:
            try:
                client.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload)
            except Exception:
                log.exception("не удалось отменить загрузку %s (%s)", key, upload)
            raise

        if client.head_object(Bucket=self.bucket, Key=key)["ContentLength"] != size:
            raise RuntimeError("размер выгруженного дампа не совпадает")
        return size

    def get_file(self, key: str, path: Path) -> None:
        """Забрать объект на диск. Ради этого архив и заводился.

        Бэкап без проверенного восстановления — это надежда, а не копия;
        до 28.08.2026 в коде была только выгрузка.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        self._client.download_file(self.bucket, key, str(path))

    def get_bytes(self, key: str) -> bytes:
        """Объект в память — когда страница нужна для разбора, а не на диске."""
        return self._client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def delete(self, key: str) -> None:
        """Удалить объект. Нужен только для ротации дампов: сырьё
        не удаляется никогда — оно адресуется содержимым и дороже базы."""
        if not key.startswith("dump/"):
            raise ValueError("удаление разрешено только для ротации дампов")
        self._client.delete_object(Bucket=self.bucket, Key=key)
