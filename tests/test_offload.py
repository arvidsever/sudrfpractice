from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError

from harvester import offload
from harvester.db.schema import act_text
from harvester.text_store import TextStore
from test_search import _seed, _seed_texts
from test_text_store import Store


def test_offload_requires_verified_backup_and_preserves_vector(db_settings, tmp_path, monkeypatch):
    engine = _seed(db_settings)
    _seed_texts(engine)
    backend = Store()
    store = TextStore(backend, tmp_path)
    monkeypatch.setattr(
        offload.shutil, "disk_usage", lambda path: SimpleNamespace(free=20 * 1024**3)
    )
    query = select(act_text).order_by(act_text.c.act_id).limit(1)
    with engine.connect() as conn:
        old = conn.execute(query).one()
    with pytest.raises(DBAPIError), engine.begin() as conn:
        conn.execute(update(act_text).values(plain_text=None, text_sha256="0" * 64))
    with ThreadPoolExecutor(2) as pool:
        real = backend.get_bytes
        backend.get_bytes = lambda k: b"bad" if k.startswith("recovery/") else real(k)
        with pytest.raises(ValueError, match="резервная"):
            offload.move(engine, act_text, store, pool, 1, True)
        with engine.connect() as conn:
            assert conn.execute(query).one() == old
        backend.get_bytes = real
        assert offload.move(engine, act_text, store, pool, 1, True) == 1
    with engine.begin() as conn:
        new = conn.execute(query).one()
        assert new.plain_text is None and store.get(new.text_sha256) == old.plain_text
        pack = next(k for k in backend.items if k.startswith("recovery/"))
        assert offload.read_pack(backend, pack) == [[old.act_id, new.text_sha256, old.plain_text]]
        conn.execute(
            update(act_text)
            .where(act_text.c.act_id == new.act_id)
            .values(plain_text="Правопреемство")
        )
        assert conn.execute(query).one().text_sha256 is None
        assert conn.exec_driver_sql(
            "select tsv @@ plainto_tsquery('russian','правопреемство')"
            " from act_text order by act_id limit 1"
        ).scalar()
    engine.dispose()
