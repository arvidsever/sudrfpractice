"""Обход сплошного перечня дел за окно дат.

Порядок обхода прост: страница 1 даёт счётчик, счётчик даёт число страниц,
дальше перебор до исчерпания. Сложность не в обходе, а в том, чтобы
недосбор нельзя было принять за пустой суд.

Поэтому обход устроен так:

* запись в `harvest_run` заводится ДО первого запроса. Прерванный обход
  остаётся в журнале как незакрытый, а не исчезает;
* каждая страница проходит `guards.classify`. Всё, кроме выдачи, —
  остановка с явным статусом, а не «дальше дел нет»;
* число разобранных строк сверяется со счётчиком на каждой странице;
* итог сверяется со счётчиком целиком: `short` в журнале означает, что
  окно надо перечитать.

Сырьё сохраняется до разбора, поэтому доработка парсера не потребует
второго обхода судов.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

from sqlalchemy import create_engine

from .client import open_client
from .config import Settings
from .config import settings as default_settings
from .db import store
from .directories import VNKOD, Cartoteka, Court
from .guards import Verdict, classify, listing_kind, suspect_wrong_delo_id
from .http import CaptchaNotPassed, CourtOnCooldown, OutsideCollectionWindow, Response
from .parse.listing import parse_listing
from .raw import RawStore
from .urls import DateAxis, listing_url, page_count

log = logging.getLogger("harvester.harvest")


@dataclass(slots=True)
class HarvestResult:
    run_id: int
    expected: int | None
    cases: int
    acts: int
    pages: int
    status: str
    note: str | None = None
    failure_http_status: int | None = None
    failure_verdict: Verdict | None = None


def harvest_listing(
    court: Court,
    cartoteka: Cartoteka,
    axis: DateAxis,
    date_from: date,
    date_to: date,
    *,
    settings: Settings | None = None,
    bulk: bool = True,
    max_pages: int | None = None,
) -> HarvestResult:
    """Обойти окно и записать дела в базу.

    `bulk=False` снимает требование ночного окна — только для наблюдаемого
    пилота на несколько страниц. Массовый обход идёт с `bulk=True`.
    """
    settings = settings or default_settings
    raw_store = RawStore(settings.raw_root)
    engine = create_engine(settings.database_url)

    expected: int | None = None
    hidden_links = False
    vnkod = court.domain in VNKOD
    seen_uids: set[str] = set()
    cases = acts = pages_done = 0
    status = "failed"
    note: str | None = None
    failure_http_status: int | None = None
    failure_verdict: Verdict | None = None

    with engine.begin() as connection:
        run_id = store.open_run(
            connection,
            court_domain=court.domain,
            cartoteka_id=cartoteka.id,
            axis=axis.value,
            window_from=date_from,
            window_to=date_to,
        )

    def archive_refusals(responses: tuple[Response, ...], listing_url: str) -> str:
        # Повтор одного HTML не создаёт новый raw_page. В журнале сохраняем
        # каждое вхождение по порядку, включая совпадающие ответы.
        refs = []
        for refused in responses:
            try:
                raw = raw_store.save(
                    refused.content,
                    url=listing_url,
                    court_domain=court.domain,
                    http_status=refused.status_code,
                    content_kind="captcha_refusal",
                )
                with engine.begin() as connection:
                    raw_id = store.save_raw_page(connection, raw)
                refs.append(f"{raw_id}:{raw.path}")
            except Exception:
                # Сбой архива не должен подменять причину остановки обхода.
                log.exception("не удалось сохранить отказ, обход %d", run_id)
                refs.append("ошибка архива")
        return ", ".join(refs)

    try:
        with open_client(court, cartoteka, settings=settings, bulk=bulk) as client:
            page = 1
            total_pages: int | None = None

            while total_pages is None or page <= total_pages:
                url = listing_url(court, cartoteka, axis, date_from, date_to, page=page)
                response = client.get(url) if vnkod else client.get_passing_captcha(url)

                html = response.text
                state = classify(html, vnkod=vnkod, http_status=response.status_code)
                if response.status_code != 200 or state.verdict is not Verdict.LISTING:
                    failure_http_status = response.status_code
                    failure_verdict = state.verdict
                if state.verdict in (Verdict.CAPTCHA_GATE, Verdict.CAPTCHA_UNCONFIRMED):
                    status = "failed"
                    note = f"страница {page}: {state.verdict.value}"
                    note += f", raw_page={archive_refusals((response,), url)}"
                    if state.verdict is Verdict.CAPTCHA_UNCONFIRMED:
                        client.back_off(court.domain, settings.cooldown_seconds, note)
                    log.warning("%s: %s", court.domain, note)
                    break

                record = raw_store.save(
                    response.content,
                    url=url,
                    court_domain=court.domain,
                    http_status=response.status_code,
                    content_kind="listing",
                )

                if state.verdict is Verdict.THROTTLED:
                    status = "throttled"
                    note = (
                        f"страница {page}: суд ответил «Информация временно недоступна». "
                        "Обход остановлен; продолжать после паузы, а не сразу."
                    )
                    log.warning(note)
                    break

                if response.status_code != 200:
                    status = "failed"
                    note = f"страница {page}: HTTP {response.status_code}, {state.verdict.value}"
                    if response.status_code == 403 or state.verdict in (
                        Verdict.PORTAL_ERROR,
                        Verdict.INVALID_QUERY_FORMAT,
                    ):
                        with engine.begin() as connection:
                            raw_id = store.save_raw_page(connection, record)
                        note += f", raw_page={raw_id}:{record.path}"
                    log.warning(note)
                    break

                if state.verdict is Verdict.PORTAL_ERROR:
                    status = "failed"
                    note = f"страница {page}: {state.verdict.value}"
                    client.back_off(court.domain, settings.cooldown_seconds, note)
                    with engine.begin() as connection:
                        raw_id = store.save_raw_page(connection, record)
                    note += f", raw_page={raw_id}:{record.path}"
                    log.warning("%s: %s", court.domain, note)
                    break

                if state.verdict is not Verdict.LISTING:
                    status = "failed"
                    if state.verdict is Verdict.NO_DATA:
                        status = "short" if pages_done else "empty"
                    note = f"страница {page}: {state.verdict.value}"
                    if state.verdict is not Verdict.INVALID_QUERY_FORMAT:
                        note += (
                            ". Пустая выдача неотличима от кривого запроса — "
                            "нужен контрольный запрос с заведомо непустым окном."
                        )
                    if state.verdict in (Verdict.UNKNOWN, Verdict.INVALID_QUERY_FORMAT):
                        with engine.begin() as connection:
                            raw_id = store.save_raw_page(connection, record)
                        note += f", raw_page={raw_id}:{record.path}"
                    log.warning(note)
                    break

                listing = parse_listing(
                    html,
                    court_domain=court.domain,
                    cartoteka_id=cartoteka.id,
                    page=page,
                    state=state,
                    vnkod=vnkod,
                )
                if vnkod:
                    # Старый модуль при чужих полях молча отдаёт всю базу суда.
                    if axis is DateAxis.PUBLICATION and any(
                        not row.act_links for row in listing.rows
                    ):
                        raise ValueError("выдача VNKOD без ссылок на опубликованные акты")
                    if expected is not None and listing.total != expected:
                        raise ValueError("счётчик VNKOD изменился между страницами")
                    for row in listing.rows:
                        if not row.case_uid or row.case_uid in seen_uids:
                            raise ValueError("отсутствующий или повторный идентификатор дела VNKOD")
                        seen_uids.add(row.case_uid)

                if expected is None:
                    kind = listing_kind(html)
                    if axis is DateAxis.PUBLICATION and suspect_wrong_delo_id(
                        sum(1 for row in listing.rows if row.act_links), len(listing.rows)
                    ):
                        log.warning(
                            "%s/%s: под осью публикации нет НИ ОДНОЙ ссылки на текст акта, "
                            "а выдача озаглавлена «%s». Похоже на короткий delo_id: счётчик "
                            "сойдётся, тексты будут недостижимы. "
                            "См. docs/delo-id-and-act-links.md",
                            court.domain,
                            cartoteka.id,
                            kind or "—",
                        )
                        hidden_links = True

                    expected = listing.total
                    total_pages = page_count(expected, state.page_size)
                    if max_pages is not None:
                        total_pages = min(total_pages, max_pages)
                    log.info(
                        "%s/%s: %d дел, %d страниц",
                        court.domain,
                        cartoteka.id,
                        expected,
                        total_pages,
                    )

                with engine.begin() as connection:
                    store.save_raw_page(connection, record)
                    for row in listing.rows:
                        case_pk = store.save_case(
                            connection,
                            row,
                            court_domain=court.domain,
                            cartoteka_id=cartoteka.id,
                        )
                        acts += store.save_acts(connection, case_pk, row)
                        cases += 1

                pages_done = page
                log.info("страница %d/%s: %d дел", page, total_pages, len(listing.rows))
                page += 1

            else:
                # Цикл дошёл до конца без break — обход завершён.
                if (
                    max_pages is not None
                    and expected
                    and pages_done < page_count(expected, state.page_size)
                ):
                    status = "pilot"
                    note = f"пилот: {pages_done} страниц из {page_count(expected, state.page_size)}"
                elif expected is not None and cases == expected:
                    status = "complete"
                    if hidden_links:
                        note = (
                            "реквизиты собраны полностью, но ссылок на тексты нет ни у одного "
                            "дела — вероятно, перечень запрошен с коротким delo_id. "
                            "См. docs/delo-id-and-act-links.md"
                        )
                else:
                    status = "short"
                    note = f"счётчик обещал {expected}, разобрано {cases}"

    except CaptchaNotPassed as exc:
        status = "failed"
        note = f"{type(exc).__name__}: {exc}"
        if exc.responses:
            note += f", страница {page}, raw_page={archive_refusals(exc.responses, url)}"
        log.warning("%s", note)
        raise
    except OutsideCollectionWindow as exc:
        # Собирать было нельзя — это не недосбор. Записанное сюда `failed`
        # заставило бы сверку полноты (этап 5.2) искать причину там, где
        # её нет: окно вернулось в очередь целым и соберётся ночью.
        status = "deferred"
        note = f"{type(exc).__name__}: {exc}"
        log.info("окно отложено: %s", exc)
        raise
    except CourtOnCooldown as exc:
        # Суд попросил отступить. Тот же статус, что и у придержания,
        # пойманного внутри обхода, — причина одна.
        status = "throttled"
        note = f"{type(exc).__name__}: {exc}"
        log.info("окно отложено: %s", exc)
        raise
    except Exception as exc:  # noqa: BLE001 — статус обхода важнее типа ошибки
        status = "failed"
        note = f"{type(exc).__name__}: {exc}"
        log.exception("обход прерван")
        raise
    finally:
        with engine.begin() as connection:
            store.close_run(
                connection,
                run_id,
                expected_count=expected,
                fetched_rows=cases,
                pages_done=pages_done,
                status=status,
                note=note,
            )
        engine.dispose()

    return HarvestResult(
        run_id=run_id,
        expected=expected,
        cases=cases,
        acts=acts,
        pages=pages_done,
        status=status,
        note=note,
        failure_http_status=failure_http_status,
        failure_verdict=failure_verdict,
    )
