"""Перенос текстов с повторным чтением и отдельной копией каждой партии."""

import argparse
import hashlib
import json
import shutil
from concurrent.futures import ThreadPoolExecutor

import zstandard
from botocore.exceptions import ClientError
from sqlalchemy import bindparam, create_engine, select, update

from .config import settings
from .db.schema import act_text, kad_doc_text, ksrf_decision_text, vsrf_act_text
from .text_store import text_store

TABLES = {t.name: t for t in (ksrf_decision_text, kad_doc_text, vsrf_act_text, act_text)}


def read_pack(store, key):
    blob = store.get_bytes(key)
    if key.rsplit("/", 1)[-1] != hashlib.sha256(blob).hexdigest() + ".zst":
        raise ValueError("Повреждена резервная копия")
    rows = json.loads(zstandard.ZstdDecompressor().decompress(blob))
    for _, digest, body in rows:
        if hashlib.sha256(body.encode()).hexdigest() != digest:
            raise ValueError("Повреждён текст в резервной копии")
    return rows


def protect(store, table, records):
    # Отдельный префикс вне ротации дампов. Артефакт читается независимо
    # от рабочей копии каждого текста, включая проверку привязки к строке.
    content = json.dumps(records, ensure_ascii=False).encode()
    blob = zstandard.ZstdCompressor(level=6).compress(content)
    key = f"recovery/texts/v1/{table}/{hashlib.sha256(blob).hexdigest()}.zst"
    try:
        store._client.put_object(Bucket=store.bucket, Key=key, Body=blob, IfNoneMatch="*")
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in ("PreconditionFailed", "412"):
            raise
    if read_pack(store, key) != records:
        raise ValueError("Ошибка восстановления партии")
    return key


def move(engine, table, store, pool, limit, apply):
    pk = next(iter(table.primary_key))
    after = None
    total = 0
    while limit is None or total < limit:
        if shutil.disk_usage(settings.raw_root.parent).free < 8 * 1024**3:
            raise RuntimeError("На диске меньше 8 ГиБ")
        n = 250 if limit is None else min(250, limit - total)
        query = select(pk, table.c.plain_text).where(table.c.plain_text.is_not(None))
        if after is not None:
            query = query.where(pk > after)
        with engine.connect() as conn:
            rows = conn.execute(query.order_by(pk).limit(n)).all()
        if not rows:
            break
        after = rows[-1][0]
        digests = pool.map(store.put_verified, (row[1] for row in rows))
        records = [[k, d, t] for (k, t), d in zip(rows, digests, strict=True)]
        key = protect(store.store, table.name, records)
        if apply:
            # При конкурирующем обновлении новый текст остаётся в БД.
            stmt = (
                update(table)
                .where(pk == bindparam("row_key"), table.c.plain_text == bindparam("old_body"))
                .values(plain_text=None, text_sha256=bindparam("digest"))
            )
            with engine.begin() as conn:
                result = conn.execute(
                    stmt, [dict(row_key=k, digest=d, old_body=t) for k, d, t in records]
                )
                if result.rowcount != len(records):
                    raise RuntimeError("Состав партии изменился, повторите перенос")
        total += len(records)
        print(table.name, total, key, flush=True)
    return total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--table", choices=TABLES)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    engine = create_engine(settings.database_url)
    store = text_store()
    s3 = store.store
    if s3._client.get_bucket_versioning(Bucket=s3.bucket).get("Status") != "Enabled":
        raise RuntimeError("Не включено версионирование")
    with engine.connect() as lock, ThreadPoolExecutor(max_workers=8) as pool:
        if not lock.exec_driver_sql("select pg_try_advisory_lock(72100419)").scalar():
            print("Перенос уже запущен, второй процесс не нужен")
            return
        lock.commit()
        for name, table in TABLES.items():
            if args.table in (None, name):
                move(engine, table, store, pool, args.limit, args.apply)


if __name__ == "__main__":
    main()
