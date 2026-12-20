"""Дамп базы в объектное хранилище.

Сырьё дороже базы, но база не бесплатна: переразбор 2,7 миллиона страниц
из сырья — это часы счёта и заново построенные индексы. А когда появятся
эмбеддинги, восстановление будет стоить и вовсе три недели: столько
считаются векторы.

Устроено так, чтобы задание можно было будить часто, а дамп снимался редко:

* **дамп за сегодня уже в бакете — выходим.** Поэтому шестичасовое
  задание выгрузки может звать эту команду каждый раз, а получится
  раз в сутки;
* **старые дампы удаляются по счёту, а не по возрасту.** «Держим семь
  штук» переживает недельный простой, «удаляем старше недели» — нет
  и оставляет ноль копий.

Персональные данные: в дампе лежат ФИО из строк уголовной кассации
и КоАП (см. `ethics.md`), поэтому место ему только в приватном бакете.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterator
from datetime import date

from .config import Settings
from .config import settings as default_settings

log = logging.getLogger("harvester.dump")

#: Префикс в бакете. Отдельный от `raw/`, потому что и содержимое,
#: и срок жизни у них разные.
PREFIX = "dump/"

#: Сколько дампов держать. Семь — это неделя ежедневных, чего хватает,
#: чтобы заметить порчу данных и откатиться до неё.
KEEP = 7
_PART_SIZE = 16 * 1024 * 1024


def _key(day: date) -> str:
    return f"{PREFIX}praktika-{day:%Y-%m-%d}.dump"


def _database_name(url: str) -> str:
    """Имя базы из строки подключения SQLAlchemy.

    Разбором занимается сам SQLAlchemy, а не `rsplit("/")`: на адресе через
    unix-сокет (`?host=/var/run/postgresql`) последний слэш оказывается
    внутри параметра, и прежняя нарезка возвращала «postgresql». Дамп
    снимался не с той базы — молча, каждые шесть часов, пока сервер
    не начал ими заниматься по-настоящему.
    """
    from sqlalchemy import make_url

    return make_url(url).database or ""


def _connection_uri(url: str) -> str:
    """То же подключение, но в виде, который понимает `pg_dump`.

    Имени базы мало: подключение может быть не тем, каким его угадает
    libpq по умолчанию. Отдаём весь адрес целиком — тогда дамп
    гарантированно снимается оттуда же, куда ходит приложение.
    """
    from sqlalchemy import make_url

    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


def _dump_parts(process: subprocess.Popen[bytes]) -> Iterator[bytes]:
    assert process.stdout is not None
    while chunk := process.stdout.read(_PART_SIZE):
        yield chunk

    # До проверки кода выхода нельзя завершать multipart: даже оборванный
    # pg_dump оставляет в stdout заголовок и часть данных.
    code = process.wait()
    if code != 0:
        # Строка подключения в process.args может содержать пароль.
        raise subprocess.CalledProcessError(code, ["pg_dump"])


def make_dump(
    store,
    *,
    settings: Settings | None = None,
    today: date | None = None,
    keep: int = KEEP,
    force: bool = False,
) -> str | None:
    """Снять дамп и положить в бакет. `None` — сегодняшний уже есть."""
    settings = settings or default_settings
    day = today or date.today()
    key = _key(day)

    if not force and key in set(store.list_keys(PREFIX)):
        log.info("дамп за %s уже в бакете", day)
        return None

    database = _database_name(settings.database_url)
    log.info("снимаю дамп базы %s", database)
    command = ["pg_dump", "-Fc", "-Z6", "-d", _connection_uri(settings.database_url)]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        try:
            size = store.put_parts(key, _dump_parts(process))
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise

    log.info("дамп %.0f МБ сохранён в %s", size / 1024**2, key)
    _prune(store, keep=keep)
    return key


def _prune(store, *, keep: int) -> list[str]:
    """Удалить лишние дампы, оставив `keep` свежайших."""
    keys = sorted(store.list_keys(PREFIX))
    extra = keys[:-keep] if keep > 0 else []
    for key in extra:
        log.info("удаляю старый дамп %s", key)
        store.delete(key)
    return extra
